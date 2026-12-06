#!/usr/bin/env python3
"""Synchronize SmartRSS model catalog.yaml technical metadata from ~/source/2604.

Usage:
  uv run --directory backend python ../scripts/sync_model_catalog.py \
      [--source-dir ~/source/2604] \
      [--catalog backend/src/smartrss/llm/catalog.yaml] \
      [--add <model_name>] [--remove <model_name>] [--check]

Behavior (Milestone 1k, FR-MOD-01):
  - Reads <source-dir>/model_meta.json and <source-dir>/model_tiers.tsv.
  - Recomputes size_gib and q8_0 kv_mib_per_1k using SmartRSS's ported GGUF
    formula (smartrss.domain.llm_catalog.compute_kv_mib_per_1k_from_gguf).
  - Fails loudly (non-zero exit with itemized errors) if any catalog model is
    missing from source data, lacks positive bytes/KV attention metadata/valid
    trained_ctx, or drifts from model_tiers.tsv beyond tolerance.
  - Preserves hand-curated fields (status, status_date, thinking_mode,
    recommended_for_tiers, eval_report, public_links, notes, runtimes).
  - Validates the merged catalog against CatalogFile before writing atomically
    (or verifying sync under --check).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

import yaml

# Allow running directly without installing as editable if PYTHONPATH wasn't set.
REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from smartrss.domain.llm_catalog import (  # noqa: E402
    MIN_NUM_CTX,
    CatalogFile,
    compute_kv_mib_per_1k_from_gguf,
    load_catalog_from_path,
    normalize_ollama_model_tag,
)

SIZE_DRIFT_TOLERANCE_GIB = 0.2
KV_DRIFT_MIN_TOLERANCE_MIB = 2.0
KV_DRIFT_REL_TOLERANCE = 0.05


def _parse_model_tiers_tsv(tsv_path: Path) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for line_no, raw_line in enumerate(tsv_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("model\t"):
            continue
        parts = raw_line.split("\t")
        if len(parts) < 4:
            raise ValueError(f"{tsv_path}:{line_no}: expected at least 4 tab-separated columns")
        name = parts[0].strip()
        try:
            size_gib = float(parts[1])
            kv_mib_per_1k = float(parts[2])
            max_ctx = int(parts[3])
        except ValueError as exc:
            raise ValueError(
                f"{tsv_path}:{line_no}: invalid numeric columns for {name!r}: {exc}"
            ) from exc
        rows[name] = {
            "size_gib": size_gib,
            "kv_mib_per_1k": kv_mib_per_1k,
            "max_ctx": max_ctx,
        }
    return rows


def _infer_family(model_name: str, arch: str) -> str:
    prefix = model_name.split(":", 1)[0].strip().lower()
    if prefix.startswith("qwen3.5"):
        return "qwen3.5"
    if prefix.startswith("qwen3.6"):
        return "qwen3.6"
    if prefix.startswith("qwen3.8"):
        return "qwen3.8"
    if prefix.startswith("qwen4"):
        return "qwen4"
    if prefix.startswith("qwen3"):
        return "qwen3"
    if prefix.startswith("gemma4"):
        return "gemma4"
    if prefix.startswith("glm"):
        return "glm4"
    if prefix.startswith("mistral"):
        return "mistral"
    if prefix.startswith("llama3"):
        return "llama3"
    if prefix.startswith("phi4"):
        return "phi4"
    if prefix.startswith("gpt-oss"):
        return "gpt-oss"
    if prefix.startswith("flint"):
        return "flint"
    if prefix.startswith("ornith"):
        return "ornith"
    if prefix.startswith("nemotron"):
        return "nemotron"
    if prefix.startswith("laguna"):
        return "laguna"
    if prefix.startswith("minimax"):
        return "minimax"
    return arch.strip().lower() or prefix


def sync_catalog_data(
    *,
    source_dir: Path,
    catalog_path: Path,
    add_models: list[str] | None = None,
    remove_models: list[str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Compute merged catalog dict from 2604 source files and existing catalog.

    Returns (merged_dict, errors). When errors is non-empty, callers MUST fail
    loudly and must not write the catalog.
    """
    errors: list[str] = []
    meta_path = source_dir / "model_meta.json"
    tsv_path = source_dir / "model_tiers.tsv"

    if not meta_path.is_file():
        return {}, [f"Missing source file: {meta_path}"]
    if not tsv_path.is_file():
        return {}, [f"Missing source file: {tsv_path}"]
    if not catalog_path.is_file():
        return {}, [f"Missing catalog file: {catalog_path}"]

    try:
        meta_raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {}, [f"Failed to parse {meta_path}: {exc}"]
    if not isinstance(meta_raw, dict):
        return {}, [f"Expected JSON object in {meta_path}"]

    try:
        tiers = _parse_model_tiers_tsv(tsv_path)
    except (OSError, ValueError) as exc:
        return {}, [f"Failed to parse {tsv_path}: {exc}"]

    # Load existing catalog via safe loader first (verifying current schema/YAML safety).
    raw_catalog_text = catalog_path.read_text(encoding="utf-8")
    raw_catalog = yaml.safe_load(raw_catalog_text)
    if not isinstance(raw_catalog, dict):
        return {}, [f"Existing catalog {catalog_path} is not a YAML mapping"]

    existing_models = list(raw_catalog.get("models") or [])
    if remove_models:
        preset_models = {
            normalize_ollama_model_tag(str(p.get("recommended_model", "")))
            for p in (raw_catalog.get("presets") or [])
            if isinstance(p, dict) and p.get("recommended_model")
        }
        remove_norm = {normalize_ollama_model_tag(n) for n in remove_models if n.strip()}
        existing_norm_before = {
            normalize_ollama_model_tag(str(m.get("name", "")))
            for m in existing_models
            if isinstance(m, dict)
        }
        for rem_name in remove_models:
            norm_rem = normalize_ollama_model_tag(rem_name)
            if norm_rem in preset_models:
                errors.append(
                    f"{rem_name.strip()}: cannot remove model referenced by a tier preset"
                )
            elif norm_rem not in existing_norm_before:
                errors.append(f"{rem_name.strip()}: cannot remove model not present in catalog")
        existing_models = [
            m
            for m in existing_models
            if not (
                isinstance(m, dict)
                and normalize_ollama_model_tag(str(m.get("name", ""))) in remove_norm
            )
        ]

    existing_norm_names = {
        normalize_ollama_model_tag(str(m.get("name", "")))
        for m in existing_models
        if isinstance(m, dict)
    }

    today_str = date.today().isoformat()
    for new_name in add_models or []:
        norm_new = normalize_ollama_model_tag(new_name)
        if norm_new in existing_norm_names:
            continue
        meta_entry = meta_raw.get(new_name) or meta_raw.get(norm_new)
        arch = str(meta_entry.get("arch", "")) if isinstance(meta_entry, dict) else ""
        existing_models.append(
            {
                "name": new_name.strip(),
                "family": _infer_family(new_name.strip(), arch),
                "size_gib": 0.0,
                "kv_mib_per_1k": 0.0,
                "trained_ctx": 0,
                "runtimes": ["ollama", "llamacpp"],
                "thinking_mode": "think_false",
                "status": "experimental",
                "status_date": today_str,
                "recommended_for_tiers": [],
                "eval_report": None,
                "public_links": [],
                "notes": "",
            }
        )
        existing_norm_names.add(norm_new)

    merged_models: list[dict[str, Any]] = []
    for entry in existing_models:
        if not isinstance(entry, dict) or not entry.get("name"):
            errors.append("Catalog contains a malformed model entry without a name")
            continue
        name = str(entry["name"]).strip()
        meta_entry = meta_raw.get(name)
        tier_entry = tiers.get(name)
        if meta_entry is None:
            errors.append(f"{name}: missing from model_meta.json")
            continue
        if tier_entry is None:
            errors.append(f"{name}: missing from model_tiers.tsv")
            continue

        raw_bytes = meta_entry.get("bytes")
        if not isinstance(raw_bytes, (int, float)) or isinstance(raw_bytes, bool) or raw_bytes <= 0:
            errors.append(
                f"{name}: missing or non-positive bytes in model_meta.json ({raw_bytes!r})"
            )
            continue
        size_gib = round(float(raw_bytes) / float(2**30), 2)
        if size_gib <= 0.0:
            errors.append(f"{name}: computed size_gib <= 0 ({size_gib})")
            continue

        arch = str(meta_entry.get("arch") or "").strip()
        kv_dict = meta_entry.get("kv")
        if not arch or not isinstance(kv_dict, dict):
            errors.append(f"{name}: missing arch or kv attention metadata in model_meta.json")
            continue
        computed_kv = compute_kv_mib_per_1k_from_gguf(arch, kv_dict)
        if computed_kv is None or computed_kv <= 0.0:
            errors.append(
                f"{name}: failed to compute positive kv_mib_per_1k from GGUF "
                f"metadata (arch={arch!r})"
            )
            continue

        trained_ctx = tier_entry.get("max_ctx")
        if not isinstance(trained_ctx, int) or trained_ctx < MIN_NUM_CTX:
            errors.append(
                f"{name}: missing or invalid trained_ctx ({trained_ctx!r} < {MIN_NUM_CTX})"
            )
            continue

        tsv_size_gib = float(tier_entry["size_gib"])
        if abs(size_gib - tsv_size_gib) > SIZE_DRIFT_TOLERANCE_GIB:
            errors.append(
                f"{name}: size_gib drift vs model_tiers.tsv "
                f"(meta={size_gib:.2f}, tsv={tsv_size_gib:.2f}, tol={SIZE_DRIFT_TOLERANCE_GIB})"
            )
            continue

        tsv_kv = float(tier_entry["kv_mib_per_1k"])
        kv_tol = max(KV_DRIFT_MIN_TOLERANCE_MIB, KV_DRIFT_REL_TOLERANCE * tsv_kv)
        if abs(computed_kv - tsv_kv) > kv_tol:
            errors.append(
                f"{name}: kv_mib_per_1k drift vs model_tiers.tsv "
                f"(computed={computed_kv:.2f}, tsv={tsv_kv:.2f}, tol={kv_tol:.2f})"
            )
            continue

        updated = dict(entry)
        updated["size_gib"] = size_gib
        updated["kv_mib_per_1k"] = computed_kv
        updated["trained_ctx"] = trained_ctx
        merged_models.append(updated)

    if errors:
        return {}, errors

    merged_doc = dict(raw_catalog)
    merged_doc["models"] = merged_models

    try:
        CatalogFile.model_validate(merged_doc)
    except Exception as exc:  # noqa: BLE001
        return {}, [f"Catalog schema validation failed: {exc}"]

    return merged_doc, []


def _normalize_for_compare(doc: dict[str, Any]) -> dict[str, Any]:
    """Compare semantic catalog content ignoring generated_at timestamp differences."""
    validated = CatalogFile.model_validate(doc)
    dumped = validated.model_dump(mode="json")
    gen = dict(dumped.get("generated_from") or {})
    gen.pop("generated_at", None)
    dumped["generated_from"] = gen
    return dumped


class _IndentedSafeDumper(yaml.SafeDumper):
    """SafeDumper that indents sequence items so stdlib preset reader (_render_env.py) parses it."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> Any:
        return super().increase_indent(flow, False)


def _write_atomic_yaml(path: Path, doc: dict[str, Any]) -> None:
    rendered = yaml.dump(
        doc,
        Dumper=_IndentedSafeDumper,
        sort_keys=False,
        allow_unicode=False,
        width=120,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".catalog-", suffix=".yaml.tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync SmartRSS model catalog.yaml technical fields from ~/source/2604"
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=Path.home() / "source" / "2604",
        help="Path to 2604 repo containing model_meta.json and model_tiers.tsv",
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        default=REPO_ROOT / "backend" / "src" / "smartrss" / "llm" / "catalog.yaml",
        help="Path to SmartRSS catalog.yaml",
    )
    parser.add_argument(
        "--add",
        action="append",
        default=[],
        help="Add a model name from 2604 to the catalog with status=experimental",
    )
    parser.add_argument(
        "--remove",
        action="append",
        default=[],
        help="Remove a model name from the catalog (fails if absent or referenced by a preset)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify catalog is valid and in sync without writing",
    )
    args = parser.parse_args(argv)

    source_dir = args.source_dir.expanduser().resolve()
    catalog_path = args.catalog.expanduser().resolve()

    merged_doc, errors = sync_catalog_data(
        source_dir=source_dir,
        catalog_path=catalog_path,
        add_models=args.add,
        remove_models=args.remove,
    )
    if errors:
        print("Catalog sync failed:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    if args.check:
        try:
            current_catalog = load_catalog_from_path(catalog_path)
        except Exception as exc:  # noqa: BLE001
            print(f"Existing catalog failed validation: {exc}", file=sys.stderr)
            return 1
        current_norm = _normalize_for_compare(current_catalog.model_dump(mode="json"))
        merged_norm = _normalize_for_compare(merged_doc)
        if current_norm != merged_norm:
            print(
                f"Catalog {catalog_path} is out of sync with {source_dir}. "
                "Re-run without --check to update.",
                file=sys.stderr,
            )
            return 1
        print(
            f"Catalog OK: {len(merged_doc['models'])} models, "
            f"{len(merged_doc['presets'])} presets in sync with {source_dir}."
        )
        return 0

    gen_from = dict(merged_doc.get("generated_from") or {})
    gen_from["generated_at"] = date.today().isoformat()
    merged_doc["generated_from"] = gen_from
    _write_atomic_yaml(catalog_path, merged_doc)
    print(
        f"Updated {catalog_path} ({len(merged_doc['models'])} models, "
        f"{len(merged_doc['presets'])} presets)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
