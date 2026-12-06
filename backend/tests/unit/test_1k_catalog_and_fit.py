"""Milestone 1k unit, contract, script & static guard tests (1k-T01..04, 1k-T08, 1k-T13, 1k-T17)."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from smartrss.config import Settings
from smartrss.domain.llm_catalog import (
    DEFAULT_EMBED_GIB,
    DEFAULT_UNKNOWN_KV_MIB_PER_1K,
    GPU_TIER_MIN_GIB,
    MAX_CATALOG_BYTES,
    CatalogFile,
    canonical_model_name,
    catalog_sort_key,
    compute_coresident_vram_gib,
    compute_kv_mib_per_1k_from_gguf,
    estimate_model_fit,
    is_embedding_runtime_model,
    load_catalog,
    load_catalog_from_path,
    match_catalog_entry,
    parse_catalog_yaml_bytes,
    select_gpu_tier,
    select_preset_for_budget,
    strip_ctx_variant_suffix,
)
from smartrss.domain.llm_config import (
    build_effective_llm_config_entries,
    detect_gpu_budget_gib,
    resolve_effective_llm_config,
    sanitize_audit_notes,
)
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.prompts import (
    CalibrationExamplePromptInput,
    ResearchSourcePromptInput,
    build_digest_entry_research_prompt,
    build_enrichment_prompt,
    compute_context_scaled_budgets,
    compute_overflow_retry_article_budget,
    compute_overflow_retry_research_budget,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_SRC = REPO_ROOT / "backend" / "src"
FIXTURES_LLM = REPO_ROOT / "backend" / "tests" / "fixtures" / "llm"
CATALOG_PATH = BACKEND_SRC / "smartrss" / "llm" / "catalog.yaml"


def _load_script_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1k-T01: Catalog YAML safe loader, schema & tier-floor invariants
# ---------------------------------------------------------------------------


def test_1k_t01_catalog_schema_presets_and_invariants(tmp_path: Path) -> None:
    """1k-T01: Checked-in catalog.yaml loads safely and satisfies every cross-field invariant."""
    load_catalog.cache_clear()
    catalog = load_catalog()
    assert catalog.schema_version == 1
    assert len(catalog.models) == 23
    assert {p.tier_gib for p in catalog.presets} == {16, 32, 96}

    # Verify every tier preset fits its range floor (15.0 / 30.0 / 90.0 GiB, MC-02)
    by_tier = {p.tier_gib: p for p in catalog.presets}
    for tier, floor_gib in GPU_TIER_MIN_GIB.items():
        preset = by_tier[tier]
        assert preset.min_budget_gib == floor_gib
        entry, is_alias = match_catalog_entry(preset.recommended_model, catalog=catalog)
        assert entry is not None and not is_alias
        assert entry.status != "retired"
        assert tier in entry.recommended_for_tiers
        fit = estimate_model_fit(
            size_gib=entry.size_gib,
            kv_mib_per_1k=entry.kv_mib_per_1k,
            trained_ctx=entry.trained_ctx,
            num_ctx=preset.recommended_num_ctx,
            gpu_budget_gib=floor_gib,
            embed_gib=DEFAULT_EMBED_GIB,
            transcriber_gib=1.50,
        )
        assert fit.fit_status == "fits"

    # Provisional flags (MC-04)
    assert by_tier[96].provisional is False
    assert by_tier[32].provisional is True
    assert by_tier[16].provisional is True

    # Public links are http(s) only (S4)
    all_links = [lk for m in catalog.models for lk in m.public_links]
    assert len(all_links) >= 2
    for lk in all_links:
        assert lk.url.startswith(("https://", "http://"))

    # Load from explicit path works identically
    from_path = load_catalog_from_path(CATALOG_PATH)
    assert len(from_path.models) == len(catalog.models)

    # Negative schema invariants: size cap, non-mapping, duplicate name, bad URL, bad floor, retired
    with pytest.raises(ValueError, match="byte limit"):
        parse_catalog_yaml_bytes(b"a" * (MAX_CATALOG_BYTES + 1))
    with pytest.raises(ValueError, match="mapping"):
        parse_catalog_yaml_bytes(b"- just\n- a\n- list\n")

    raw = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))

    # Duplicate normalized name
    dup = json.loads(json.dumps(raw))
    dup["models"].append(dict(dup["models"][0]))
    with pytest.raises(ValueError, match="Duplicate"):
        CatalogFile.model_validate(dup)

    # Invalid public link scheme (javascript:)
    bad_url = json.loads(json.dumps(raw))
    bad_url["models"][0]["public_links"] = [
        {"source": "Evil", "url": "javascript:alert(1)", "note": ""}
    ]
    with pytest.raises(ValueError, match="http"):
        CatalogFile.model_validate(bad_url)

    # Wrong preset floor
    bad_floor = json.loads(json.dumps(raw))
    bad_floor["presets"][0]["min_budget_gib"] = 12.0
    with pytest.raises(ValueError, match="min_budget_gib"):
        CatalogFile.model_validate(bad_floor)

    # Preset referencing unknown or retired model
    bad_ref = json.loads(json.dumps(raw))
    bad_ref["presets"][0]["recommended_model"] = "nonexistent:1b"
    with pytest.raises(ValueError, match="unknown model"):
        CatalogFile.model_validate(bad_ref)

    bad_ret = json.loads(json.dumps(raw))
    bad_ret["models"][0]["status"] = "retired"
    with pytest.raises(ValueError, match="retired"):
        CatalogFile.model_validate(bad_ret)

    # Preset model missing tier in recommended_for_tiers
    bad_tier_list = json.loads(json.dumps(raw))
    bad_tier_list["models"][0]["recommended_for_tiers"] = []
    with pytest.raises(ValueError, match="recommended_for_tiers"):
        CatalogFile.model_validate(bad_tier_list)

    # Preset model that does NOT fit its floor (huge 122b on 16 GiB floor)
    bad_fit = json.loads(json.dumps(raw))
    for m in bad_fit["models"]:
        if m["name"] == "qwen3.5:122b":
            m["recommended_for_tiers"] = [16]
    for p in bad_fit["presets"]:
        if p["tier_gib"] == 16:
            p["recommended_model"] = "qwen3.5:122b"
    with pytest.raises(ValueError, match="must classify as 'fits'"):
        CatalogFile.model_validate(bad_fit)

    # Missing tier
    missing_tier = json.loads(json.dumps(raw))
    missing_tier["presets"] = missing_tier["presets"][:2]
    with pytest.raises(ValueError, match="three tiers"):
        CatalogFile.model_validate(missing_tier)


# ---------------------------------------------------------------------------
# 1k-T02: scripts/sync_model_catalog.py happy path & loud failure rules
# ---------------------------------------------------------------------------


def test_1k_t02_sync_model_catalog_happy_and_loud_failures(tmp_path: Path) -> None:
    """1k-T02: sync_model_catalog.py updates technical fields while failing loudly on bad inputs."""
    sync_mod = _load_script_module(
        "sync_model_catalog_mod", REPO_ROOT / "scripts" / "sync_model_catalog.py"
    )
    src_dir = tmp_path / "2604"
    shutil.copytree(FIXTURES_LLM / "2604_sample", src_dir)

    # Build a minimal valid 3-preset catalog matching 2604_sample
    sample_cat = {
        "schema_version": 1,
        "generated_from": {
            "source_repo": "test",
            "kv_cache_type": "q8_0",
            "generated_at": "2026-12-01",
        },
        "presets": [
            {
                "tier_gib": 96,
                "min_budget_gib": 90.0,
                "label": "96 GiB",
                "recommended_model": "qwen3.5:35b-a3b-q8_0",
                "recommended_num_ctx": 8192,
                "provisional": False,
                "notes": "kept",
            },
            {
                "tier_gib": 32,
                "min_budget_gib": 30.0,
                "label": "32 GiB",
                "recommended_model": "qwen3.6:35b",
                "recommended_num_ctx": 8192,
                "provisional": True,
                "notes": "kept",
            },
            {
                "tier_gib": 16,
                "min_budget_gib": 15.0,
                "label": "16 GiB",
                "recommended_model": "qwen3.5:9b",
                "recommended_num_ctx": 8192,
                "provisional": True,
                "notes": "kept",
            },
        ],
        "models": [
            {
                "name": "qwen3.5:35b-a3b-q8_0",
                "family": "qwen3.5",
                "size_gib": 35.0,  # Intentionally stale -> sync should update to 35.21
                "kv_mib_per_1k": 11.0,
                "trained_ctx": 262144,
                "runtimes": ["ollama", "llamacpp"],
                "thinking_mode": "think_false",
                "status": "vetted",
                "status_date": "2026-12-05",
                "recommended_for_tiers": [96],
                "eval_report": "docs/eval.md",
                "public_links": [],
                "notes": "HAND-CURATED-NOTE",
            },
            {
                "name": "qwen3.6:35b",
                "family": "qwen3.6",
                "size_gib": 21.07,
                "kv_mib_per_1k": 10.62,
                "trained_ctx": 262144,
                "runtimes": ["ollama", "llamacpp"],
                "thinking_mode": "think_false",
                "status": "experimental",
                "status_date": "2026-12-05",
                "recommended_for_tiers": [32],
                "eval_report": None,
                "public_links": [],
                "notes": "",
            },
            {
                "name": "qwen3.5:9b",
                "family": "qwen3.5",
                "size_gib": 6.1,
                "kv_mib_per_1k": 17.0,
                "trained_ctx": 262144,
                "runtimes": ["ollama", "llamacpp"],
                "thinking_mode": "think_false",
                "status": "experimental",
                "status_date": "2026-12-05",
                "recommended_for_tiers": [16],
                "eval_report": None,
                "public_links": [],
                "notes": "",
            },
        ],
    }
    cat_path = tmp_path / "catalog.yaml"
    cat_path.write_text(yaml.safe_dump(sample_cat, sort_keys=False), encoding="utf-8")

    # --check fails before sync (stale size_gib 35.0 != 35.21)
    assert sync_mod.main(["--source-dir", str(src_dir), "--catalog", str(cat_path), "--check"]) == 1

    # Sync + --add llama3.2:3b succeeds and preserves hand-curated fields
    assert (
        sync_mod.main(
            [
                "--source-dir",
                str(src_dir),
                "--catalog",
                str(cat_path),
                "--add",
                "llama3.2:3b",
            ]
        )
        == 0
    )
    loaded = load_catalog_from_path(cat_path)
    by_name = {m.name: m for m in loaded.models}
    assert by_name["qwen3.5:35b-a3b-q8_0"].size_gib == 35.21
    assert by_name["qwen3.5:35b-a3b-q8_0"].notes == "HAND-CURATED-NOTE"
    assert by_name["qwen3.5:35b-a3b-q8_0"].status == "vetted"
    assert "llama3.2:3b" in by_name
    assert by_name["llama3.2:3b"].status == "experimental"

    # --check passes after sync
    assert sync_mod.main(["--source-dir", str(src_dir), "--catalog", str(cat_path), "--check"]) == 0

    # Output written by sync_model_catalog.py remains parseable by stdlib preset reader (1k-T13)
    render_mod = _load_script_module(
        "render_env_sync_check", REPO_ROOT / "scripts" / "_render_env.py"
    )
    assert set(render_mod.load_catalog_presets_stdlib(cat_path).keys()) == {16, 32, 96}

    # --remove refuses preset models and absent models, and cleanly removes experimental models
    _, rem_preset_errs = sync_mod.sync_catalog_data(
        source_dir=src_dir, catalog_path=cat_path, remove_models=["qwen3.5:9b"]
    )
    assert any("tier preset" in e for e in rem_preset_errs)
    _, rem_absent_errs = sync_mod.sync_catalog_data(
        source_dir=src_dir, catalog_path=cat_path, remove_models=["not-in-catalog:1b"]
    )
    assert any("not present in catalog" in e for e in rem_absent_errs)
    assert (
        sync_mod.main(
            [
                "--source-dir",
                str(src_dir),
                "--catalog",
                str(cat_path),
                "--remove",
                "llama3.2:3b",
            ]
        )
        == 0
    )
    assert "llama3.2:3b" not in {m.name for m in load_catalog_from_path(cat_path).models}
    assert sync_mod.main(["--source-dir", str(src_dir), "--catalog", str(cat_path), "--check"]) == 0

    # Loud failure 1: missing bytes (0)
    bad_meta_dir = tmp_path / "bad_bytes"
    shutil.copytree(src_dir, bad_meta_dir)
    meta = json.loads((bad_meta_dir / "model_meta.json").read_text(encoding="utf-8"))
    meta["qwen3.5:9b"]["bytes"] = 0
    (bad_meta_dir / "model_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    _, errs = sync_mod.sync_catalog_data(source_dir=bad_meta_dir, catalog_path=cat_path)
    assert any("non-positive bytes" in e for e in errs)

    # Loud failure 2: missing attention headers
    bad_kv_dir = tmp_path / "bad_kv"
    shutil.copytree(src_dir, bad_kv_dir)
    meta = json.loads((bad_kv_dir / "model_meta.json").read_text(encoding="utf-8"))
    meta["qwen3.5:9b"]["kv"] = {}
    (bad_kv_dir / "model_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    _, errs = sync_mod.sync_catalog_data(source_dir=bad_kv_dir, catalog_path=cat_path)
    assert any("kv_mib_per_1k" in e for e in errs)

    # Loud failure 3: mismatched KV vs model_tiers.tsv
    drift_dir = tmp_path / "drift_kv"
    shutil.copytree(src_dir, drift_dir)
    tsv_text = (drift_dir / "model_tiers.tsv").read_text(encoding="utf-8")
    (drift_dir / "model_tiers.tsv").write_text(
        tsv_text.replace("qwen3.5:9b\t6.1\t17\t", "qwen3.5:9b\t6.1\t99\t"),
        encoding="utf-8",
    )
    _, errs = sync_mod.sync_catalog_data(source_dir=drift_dir, catalog_path=cat_path)
    assert any("kv_mib_per_1k drift" in e for e in errs)

    # Loud failure 4: invalid trained_ctx < 2048
    bad_ctx_dir = tmp_path / "bad_ctx"
    shutil.copytree(src_dir, bad_ctx_dir)
    tsv_text = (bad_ctx_dir / "model_tiers.tsv").read_text(encoding="utf-8")
    (bad_ctx_dir / "model_tiers.tsv").write_text(
        tsv_text.replace("qwen3.5:9b\t6.1\t17\t262144", "qwen3.5:9b\t6.1\t17\t512"),
        encoding="utf-8",
    )
    _, errs = sync_mod.sync_catalog_data(source_dir=bad_ctx_dir, catalog_path=cat_path)
    assert any("trained_ctx" in e for e in errs)


# ---------------------------------------------------------------------------
# 1k-T03: Fit formula calibration + held-out X-L3 validation + sysfs detection
# ---------------------------------------------------------------------------


def test_1k_t03_fit_formula_xl3_accuracy_and_sysfs_detection(tmp_path: Path) -> None:
    """1k-T03: Fit formula matches 8 calibration + 5 held-out X-L3 measurements within <= 10%."""
    catalog = load_catalog()
    by_name = {m.name: m for m in catalog.models}

    # Isolated measurements from design §3.3 (embed=0, transcriber=0).
    # Compare estimate_model_fit(..., embed_gib=0, transcriber_gib=0) vs measured
    # Ollama GPU VRAM + 1.5 GiB headroom.
    # mistral-small:24b was removed from catalog.yaml in the 2026-12-06 refresh, so its
    # historical X-L3 calibration parameters are kept inline rather than looked up in catalog.
    historical_removed_specs: dict[str, tuple[float, float, int]] = {
        "mistral-small:24b": (13.35, 85.0, 32768),
    }
    xl3_points: list[tuple[str, int, float]] = [
        # 8 calibration points
        ("qwen3.5:35b-a3b-q8_0", 8192, 36.6),
        ("qwen3.5:35b-a3b-q8_0", 32768, 37.3),
        ("qwen3.5:35b-a3b-q8_0", 65536, 37.9),
        ("qwen4:35b-a3b", 8192, 36.1),
        ("qwen4:35b-a3b", 32768, 36.9),
        ("qwen3.6:35b", 8192, 22.8),
        ("qwen3.5:9b", 8192, 7.6),
        ("mistral-small:24b", 8192, 15.1),
        # 5 held-out points (MC-04) including gemma4:26b 32,020-token prefill & gpt-oss:20b
        ("gemma4:26b", 8192, 18.9),
        ("gemma4:26b", 32768, 20.6),
        ("gemma4:12b", 8192, 9.2),
        ("mistral-small:24b", 32768, 17.5),
        ("gpt-oss:20b", 8192, 14.2),
    ]
    for model_name, num_ctx, measured_gpu_gib in xl3_points:
        if model_name in by_name:
            entry = by_name[model_name]
            size_gib, kv_mib, trained_ctx = (
                entry.size_gib,
                entry.kv_mib_per_1k,
                entry.trained_ctx,
            )
        else:
            size_gib, kv_mib, trained_ctx = historical_removed_specs[model_name]
        fit = estimate_model_fit(
            size_gib=size_gib,
            kv_mib_per_1k=kv_mib,
            trained_ctx=trained_ctx,
            num_ctx=num_ctx,
            gpu_budget_gib=160.0,
            kv_cache_type="q8_0",
            embed_gib=0.0,
            transcriber_gib=0.0,
            max_num_ctx_ceiling=65536,
        )
        assert fit.breakdown is not None and fit.estimated_memory_gib is not None
        # Compare fit.estimated_memory_gib (isolated embed=0, transcriber=0, incl. 1.5 GiB headroom)
        # against measured amd-smi VRAM per design §3.3 (-5.5%..+9.4% across all 13 points)
        rel_err = abs(fit.estimated_memory_gib - measured_gpu_gib) / measured_gpu_gib
        assert rel_err <= 0.10, (
            f"{model_name}@{num_ctx}: predicted={fit.estimated_memory_gib:.2f} vs "
            f"measured={measured_gpu_gib:.2f} (err={rel_err:.3%})"
        )

    # q8_0 vs f16 KV scale
    q8_fit = estimate_model_fit(
        size_gib=13.35,
        kv_mib_per_1k=85.0,
        trained_ctx=32768,
        num_ctx=32768,
        gpu_budget_gib=32.0,
        kv_cache_type="q8_0",
        embed_gib=0.35,
        transcriber_gib=1.5,
    )
    f16_fit = estimate_model_fit(
        size_gib=13.35,
        kv_mib_per_1k=85.0,
        trained_ctx=32768,
        num_ctx=32768,
        gpu_budget_gib=32.0,
        kv_cache_type="f16",
        embed_gib=0.35,
        transcriber_gib=1.5,
    )
    assert q8_fit.breakdown is not None and f16_fit.breakdown is not None
    assert f16_fit.breakdown.kv_gib > q8_fit.breakdown.kv_gib * 1.8

    # fits / tight / does_not_fit / unknown + max_fitting_num_ctx inversion
    tight_fit = estimate_model_fit(
        size_gib=21.07,
        kv_mib_per_1k=11.0,
        trained_ctx=262144,
        num_ctx=8192,
        gpu_budget_gib=26.0,  # est ~25.43 -> margin ~0.57 (< 2.0) -> tight
        embed_gib=0.35,
        transcriber_gib=1.5,
    )
    assert tight_fit.fit_status == "tight"

    no_fit = estimate_model_fit(
        size_gib=75.78,
        kv_mib_per_1k=13.0,
        trained_ctx=262144,
        num_ctx=8192,
        gpu_budget_gib=32.0,
        embed_gib=0.35,
        transcriber_gib=1.5,
    )
    assert no_fit.fit_status == "does_not_fit"
    assert no_fit.max_fitting_num_ctx == 0
    assert no_fit.limiting_factor == "gpu_fit"

    unknown_budget = estimate_model_fit(
        size_gib=6.10,
        kv_mib_per_1k=17.0,
        trained_ctx=262144,
        num_ctx=8192,
        gpu_budget_gib=None,
    )
    assert unknown_budget.fit_status == "unknown"
    assert unknown_budget.margin_gib is None
    assert unknown_budget.max_fitting_num_ctx is None

    # llama.cpp unvetted (size_gib=None) -> unknown + server_n_ctx limiting factor (MC-09)
    llama_unknown = estimate_model_fit(
        size_gib=None,
        kv_mib_per_1k=64.0,
        trained_ctx=131072,
        num_ctx=8192,
        gpu_budget_gib=96.0,
        max_num_ctx_ceiling=65536,
        server_n_ctx=16384,
        runtime="llamacpp",
    )
    assert llama_unknown.fit_status == "unknown"
    assert llama_unknown.estimated_memory_gib is None
    assert llama_unknown.effective_max_num_ctx == 16384
    assert llama_unknown.limiting_factor == "server_n_ctx"

    # llama.cpp catalog model uses server_n_ctx for KV regardless of requested num_ctx (MC-09)
    llama_fit_8k = estimate_model_fit(
        size_gib=13.35,
        kv_mib_per_1k=85.0,
        trained_ctx=32768,
        num_ctx=8192,
        gpu_budget_gib=32.0,
        server_n_ctx=32768,
        runtime="llamacpp",
    )
    llama_fit_32k = estimate_model_fit(
        size_gib=13.35,
        kv_mib_per_1k=85.0,
        trained_ctx=32768,
        num_ctx=32768,
        gpu_budget_gib=32.0,
        server_n_ctx=32768,
        runtime="llamacpp",
    )
    assert llama_fit_8k.estimated_memory_gib == llama_fit_32k.estimated_memory_gib
    assert llama_fit_8k.breakdown is not None and llama_fit_8k.breakdown.kv_ctx_used == 32768

    # Co-resident VRAM: same-host vs remote-host vs disabled toggles
    same_host_cfg = Settings(
        LLM_BASE_URL="http://host.docker.internal:11434",
        LLM_EMBED_BASE_URL="http://127.0.0.1:11434",
        LLM_EMBED_MODEL="nomic-embed-text:latest",
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
        LLM_TRANSCRIBER_VRAM_GIB=1.5,
    )
    emb_g, tr_g = compute_coresident_vram_gib(same_host_cfg, installed_embed_size_gib=0.26)
    assert emb_g == 0.36
    assert tr_g == 1.5

    class _DisabledFlags:
        clustering_enabled = False
        audio_enabled = False

    assert compute_coresident_vram_gib(same_host_cfg, _DisabledFlags()) == (0.0, 0.0)

    remote_cfg = Settings(
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_EMBED_BASE_URL="http://192.168.1.50:11434",
        LLM_EMBED_MODEL="nomic-embed-text:latest",
        TRANSCRIBER_BASE_URL="http://192.168.1.51:8178",
    )
    assert compute_coresident_vram_gib(remote_cfg) == (0.0, 0.0)

    # detect_gpu_budget_gib: multi-card sysfs returns LARGEST single card (not sum, MC-03-F1)
    sysfs = tmp_path / "drm"
    (sysfs / "card0" / "device").mkdir(parents=True)
    (sysfs / "card1" / "device").mkdir(parents=True)
    (sysfs / "card0" / "device" / "mem_info_vram_total").write_text(
        str(4 * 2**30), encoding="utf-8"
    )
    (sysfs / "card1" / "device" / "mem_info_vram_total").write_text(
        str(160 * 2**30), encoding="utf-8"
    )

    cfg_no_env = Settings(LLM_GPU_BUDGET_GIB=None)
    assert detect_gpu_budget_gib(cfg_no_env, sysfs_root=sysfs) == (160.0, "detected")

    # Explicit env overrides sysfs
    cfg_env = Settings(LLM_GPU_BUDGET_GIB=32.0)
    assert detect_gpu_budget_gib(cfg_env, sysfs_root=sysfs) == (32.0, "env")

    # Missing sysfs & no env -> unconfigured
    assert detect_gpu_budget_gib(cfg_no_env, sysfs_root=tmp_path / "empty_drm") == (
        None,
        "unconfigured",
    )

    # Pure config helpers: resolve_effective_llm_config, entries, sanitize_audit_notes
    class _AppRow:
        llm_chat_model = "gemma4:26b"
        llm_num_ctx = 32768

    eff = resolve_effective_llm_config(
        _AppRow(),
        Settings(LLM_MAX_NUM_CTX=16384),
        server_n_ctx=8192,
        environ={},
    )
    assert eff.chat_model == "gemma4:26b"
    assert eff.chat_model_source == "app_setting"
    assert eff.num_ctx == 8192
    assert eff.num_ctx_source == "server_limit"
    assert len(eff.warnings) == 2

    entries = build_effective_llm_config_entries(
        eff, Settings(LLM_MAX_NUM_CTX=16384), gpu_budget_gib=96.0
    )
    assert {e.key for e in entries} >= {"LLM_MAX_NUM_CTX", "chat_model", "num_ctx"}
    assert sanitize_audit_notes("ok\x00note") == "oknote"
    with pytest.raises(ValueError, match="500"):
        sanitize_audit_notes("x" * 501)


# ---------------------------------------------------------------------------
# 1k-T04: Recorded-fixture runtime discovery, alias matching & thinking dispatch
# ---------------------------------------------------------------------------


async def test_1k_t04_ollama_and_llamacpp_discovery_against_recorded_fixtures() -> None:
    """1k-T04: Discovery filters embeddings, matches -ctx*k aliases, caches /api/show & cooldown."""
    tags_payload = json.loads((FIXTURES_LLM / "ollama_tags_live.json").read_text(encoding="utf-8"))
    show_payload = json.loads(
        (FIXTURES_LLM / "ollama_show_unvetted.json").read_text(encoding="utf-8")
    )
    show_calls = 0
    tags_calls = 0

    probed_models: list[str] = []

    def _ollama_handler(req: httpx.Request) -> httpx.Response:
        nonlocal show_calls, tags_calls
        if req.url.path == "/api/tags":
            tags_calls += 1
            return httpx.Response(200, json=tags_payload)
        if req.url.path == "/api/show":
            show_calls += 1
            body = json.loads(req.content.decode("utf-8"))
            probed_models.append(str(body.get("model") or ""))
            if show_calls == 1:
                return httpx.Response(200, json=show_payload)
            return httpx.Response(200, json={"model_info": {}})
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_EMBED_MODEL="nomic-embed-text:latest",
    )
    async with LLMAdapter(cfg, transport=httpx.MockTransport(_ollama_handler)) as adapter:
        snap1 = await adapter.list_installed_models(force=True)
        assert tags_calls == 1
        assert show_calls <= 8  # Bounded MAX_UNVETTED_SHOW_PROBES

        by_name = {m.name: m for m in snap1.models}
        # Embedding models flagged properly
        assert by_name["nomic-embed-text:latest"].is_embedding is True
        assert by_name["qwen3-embedding:8b-q8_0"].is_embedding is True
        # Catalog alias match works for -ctx256k Modelfile variant
        entry, is_alias = match_catalog_entry(
            "qwen3.5:35b-a3b-q8_0-ctx256k",
            parent_model=by_name["qwen3.5:35b-a3b-q8_0-ctx256k"].parent_model,
        )
        assert entry is not None and entry.name == "qwen3.5:35b-a3b-q8_0" and is_alias is True
        assert canonical_model_name("qwen3.5:35b-a3b-q8_0-ctx256k") == "qwen3.5:35b-a3b-q8_0"
        assert strip_ctx_variant_suffix("qwen4:35b-a3b-ctx1m") == "qwen4:35b-a3b"

        # First probed unvetted model gets exact GGUF KV math; models past cap 8 fall back to 64.0
        assert len(probed_models) == 8
        first_probed = by_name[probed_models[0]]
        assert first_probed.kv_estimated is False
        assert first_probed.kv_mib_per_1k == 13.12
        assert first_probed.context_length is not None and first_probed.context_length >= 2048
        assert any(
            m.kv_estimated and m.kv_mib_per_1k == DEFAULT_UNKNOWN_KV_MIB_PER_1K
            for m in snap1.models
        )

        # Immediate ?refresh=true within 5s cooldown returns cached snapshot without
        # re-probing (MC-10).
        snap2 = await adapter.list_installed_models(force=True, respect_refresh_cooldown=True)
        assert tags_calls == 1
        assert len(snap2.models) == len(snap1.models)

        # Invalidate cache + force without cooldown refreshes tags, reusing /api/show LRU cache
        # (first 8 cached models are NOT re-probed; probe budget advances to next uncached models)
        first_batch = set(probed_models)
        adapter.invalidate_health_cache()
        await adapter.list_installed_models(force=True, respect_refresh_cooldown=False)
        assert tags_calls == 2
        second_batch = set(probed_models[8:])
        assert first_batch.isdisjoint(second_batch)

    # Per-model thinking dispatch & isolated 400 fallback (1k-D07, L4)
    seen_chat_bodies: list[dict[str, Any]] = []

    def _think_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/chat":
            body = json.loads(req.content.decode("utf-8"))
            seen_chat_bodies.append(body)
            if body["model"] == "legacy-no-think:7b" and "think" in body:
                return httpx.Response(400, json={"error": "model does not support thinking"})
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "tldr": "ok",
                                "takeaways": ["a", "b"],
                                "tags": ["rust"],
                                "depth_type": "news-brief",
                                "relevance_tier": 3,
                                "relevance_rationale": "ok",
                            }
                        ),
                    },
                    "done": True,
                },
            )
        return httpx.Response(404)

    async with LLMAdapter(cfg, transport=httpx.MockTransport(_think_handler)) as adapter:
        # 1. legacy-no-think gets 400 -> retries without think
        await adapter.enrich(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
            model="legacy-no-think:7b",
            num_ctx=16384,
            thinking_mode="think_false",
        )
        # 2. Switching to qwen3.5 MUST still send think=False and requested num_ctx=32768!
        await adapter.enrich(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
            model="qwen3.5:35b-a3b-q8_0",
            num_ctx=32768,
            thinking_mode="think_false",
        )
        # 3. gpt-oss:20b sends think="low"
        await adapter.enrich(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
            model="gpt-oss:20b",
            num_ctx=8192,
            thinking_mode="think_low",
        )
        assert seen_chat_bodies[0].get("think") is False
        assert "think" not in seen_chat_bodies[1]
        assert seen_chat_bodies[1]["options"]["num_ctx"] == 16384
        assert seen_chat_bodies[2].get("think") is False
        assert seen_chat_bodies[2]["options"]["num_ctx"] == 32768
        assert seen_chat_bodies[3].get("think") == "low"

    # llama.cpp recorded discovery fixture
    llama_models = json.loads((FIXTURES_LLM / "llamacpp_models.json").read_text(encoding="utf-8"))
    llama_props = json.loads((FIXTURES_LLM / "llamacpp_props.json").read_text(encoding="utf-8"))

    def _llama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/v1/models":
            return httpx.Response(200, json=llama_models)
        if req.url.path == "/props":
            return httpx.Response(200, json=llama_props)
        return httpx.Response(404)

    lcfg = Settings(
        LLM_RUNTIME="llamacpp",
        LLM_BASE_URL="http://127.0.0.1:8081",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0",
    )
    async with LLMAdapter(lcfg, transport=httpx.MockTransport(_llama_handler)) as ladapter:
        lsnap = await ladapter.list_installed_models(force=True)
        assert lsnap.server_n_ctx == 8192
        assert len(lsnap.models) == 1
        assert lsnap.models[0].size_bytes is None

    # Sort ordering helper coverage
    order = sorted(
        [
            ("z-unvetted", True, "unvetted", ()),
            ("a-exp", True, "experimental", ()),
            ("b-vetted", True, "vetted", ()),
            ("c-rec", True, "experimental", (96,)),
            ("d-remote", False, "vetted", (96,)),
        ],
        key=lambda t: catalog_sort_key(
            installed=t[1],
            status=t[2],  # type: ignore[arg-type]
            recommended_for_tiers=t[3],
            current_tier=96,
            name=t[0],
        ),
    )
    assert [t[0] for t in order] == ["c-rec", "b-vetted", "a-exp", "z-unvetted", "d-remote"]

    # Additional helper coverage
    assert is_embedding_runtime_model(
        name="custom-embed:latest",
        capabilities=(),
        family=None,
        configured_embed_model="",
    )
    assert compute_kv_mib_per_1k_from_gguf("", {}) is None
    assert compute_kv_mib_per_1k_from_gguf("llama", {"llama.block_count": 0}) is None


# ---------------------------------------------------------------------------
# 1k-T08: Context-scaled prompt budgets regression (FR-MOD-04, MC-06)
# ---------------------------------------------------------------------------


def test_1k_t08_context_scaled_prompt_budgets_and_parity() -> None:
    """1k-T08: Exact 8192 parity, monotonic scaling, caps at 131K+, no max-examples drift."""
    b4 = compute_context_scaled_budgets(4096)
    b8 = compute_context_scaled_budgets(8192)
    b16 = compute_context_scaled_budgets(16384)
    b32 = compute_context_scaled_budgets(32768)
    b64 = compute_context_scaled_budgets(65536)
    b128 = compute_context_scaled_budgets(131072)

    # Exact 8,192 floor parity (1g/1h/1i pinned invariants)
    assert (
        b8.max_article_content_tokens,
        b8.max_research_tokens,
        b8.calibration_budget_tokens,
        b8.digest_batch_size,
        b8.digest_transcript_batch_size,
        b8.digest_max_output_tokens,
    ) == (3800, 2400, 700, 12, 4, 2048)

    assert b4.max_article_content_tokens == 3800
    assert b4.digest_max_output_tokens == 2048

    assert (
        b16.max_article_content_tokens,
        b16.max_research_tokens,
        b16.calibration_budget_tokens,
        b16.digest_batch_size,
        b16.digest_transcript_batch_size,
        b16.digest_max_output_tokens,
    ) == (7600, 4800, 1050, 18, 6, 3072)

    assert (
        b32.max_article_content_tokens,
        b32.max_research_tokens,
        b32.calibration_budget_tokens,
        b32.digest_batch_size,
        b32.digest_transcript_batch_size,
        b32.digest_max_output_tokens,
    ) == (15200, 9600, 1750, 30, 10, 5120)

    assert (
        b64.max_article_content_tokens,
        b64.max_research_tokens,
        b64.calibration_budget_tokens,
        b64.digest_batch_size,
        b64.digest_transcript_batch_size,
        b64.digest_max_output_tokens,
    ) == (30400, 16000, 2100, 36, 16, 6144)

    assert (
        b128.max_article_content_tokens,
        b128.max_research_tokens,
        b128.calibration_budget_tokens,
        b128.digest_batch_size,
        b128.digest_transcript_batch_size,
        b128.digest_max_output_tokens,
    ) == (32000, 16000, 2100, 36, 16, 6144)

    # build_enrichment_prompt uses scaled article/research/calibration budgets &
    # preserves max examples (MC-06).
    long_article = ("Systems engineering deep dive paragraph. " * 2500).strip()
    cal_items = [
        CalibrationExamplePromptInput(
            item_id=f"00000000-0000-0000-0000-00000000000{i}",
            item_title=f"Example {i}",
            feed_title="Test Feed",
            feedback_type="thumbs_up",
            reason_text="Detailed technical reason " * 15,
            snapshot_tier=4,
            is_same_feed=True,
        )
        for i in range(6)
    ]
    p8 = build_enrichment_prompt(
        system_template="You are a curator.",
        user_template="{{calibration_examples}}\n{{article_metadata}}\n{{article_content}}\n{{research_sources}}",
        feed_title="Test Feed",
        feed_curation_instructions="",
        interest_profile_markdown="",
        item_title="Long Deep Dive",
        item_author="Alice",
        item_raw_url="https://example.com/post",
        item_published_at=None,
        item_extraction_status="ok",
        item_extracted_text=long_article,
        item_raw_summary="",
        effective_num_ctx=8192,
        calibration_example_items=cal_items,
    )
    p32 = build_enrichment_prompt(
        system_template="You are a curator.",
        user_template="{{calibration_examples}}\n{{article_metadata}}\n{{article_content}}\n{{research_sources}}",
        feed_title="Test Feed",
        feed_curation_instructions="",
        interest_profile_markdown="",
        item_title="Long Deep Dive",
        item_author="Alice",
        item_raw_url="https://example.com/post",
        item_published_at=None,
        item_extraction_status="ok",
        item_extracted_text=long_article,
        item_raw_summary="",
        effective_num_ctx=32768,
        calibration_example_items=cal_items,
    )
    assert p8.article_budget_tokens == 3800
    assert p32.article_budget_tokens == 15200
    assert (
        len(p32.calibration_example_item_ids) <= 6
    )  # Never exceeds caller's calibration_max_examples

    # Small 4K context + Y-10 overflow recovery work cleanly
    p4 = build_enrichment_prompt(
        system_template="You are a curator.",
        user_template="{{article_metadata}}\n{{article_content}}",
        feed_title="Test Feed",
        feed_curation_instructions="",
        interest_profile_markdown="",
        item_title="Short",
        item_author=None,
        item_raw_url="https://example.com/short",
        item_published_at=None,
        item_extraction_status="ok",
        item_extracted_text=long_article,
        item_raw_summary="",
        effective_num_ctx=4096,
    )
    assert p4.article_budget_tokens < 3800
    shrunk = compute_overflow_retry_article_budget(
        previous_article_budget=p32.article_budget_tokens,
        previous_article_estimated_tokens=p32.article_estimated_tokens,
        estimated_prompt_tokens=p32.estimated_prompt_tokens,
        actual_prompt_tokens=34000,
        effective_num_ctx=32768,
        max_output_tokens=1024,
        context_limit_tokens=32768,
    )
    assert 0 < shrunk < p32.article_budget_tokens

    # build_digest_entry_research_prompt scales research budget at 32K
    big_res = [
        ResearchSourcePromptInput(
            source_url="https://arxiv.org/pdf/2501.00001",
            source_type="pdf",
            title="Big Paper",
            page_count=20,
            excerpt="Paper methodology section. " * 2000,
        )
    ]
    dr8 = build_digest_entry_research_prompt(
        content_kind="digest",
        feed_title="Digest",
        feed_curation_instructions="",
        interest_profile_markdown="",
        entry_section="AI",
        entry_headline="New Paper",
        entry_gist="A new paper.",
        entry_source_excerpt="Short excerpt",
        entry_timestamp=None,
        research_sources=big_res,
        effective_num_ctx=8192,
    )
    dr32 = build_digest_entry_research_prompt(
        content_kind="digest",
        feed_title="Digest",
        feed_curation_instructions="",
        interest_profile_markdown="",
        entry_section="AI",
        entry_headline="New Paper",
        entry_gist="A new paper.",
        entry_source_excerpt="Short excerpt",
        entry_timestamp=None,
        research_sources=big_res,
        effective_num_ctx=32768,
    )
    assert dr8.research_budget_tokens == 2400
    assert dr32.research_budget_tokens == 9600
    shrunk_res = compute_overflow_retry_research_budget(
        previous_research_budget=dr32.research_budget_tokens,
        previous_research_estimated_tokens=dr32.research_estimated_tokens,
        estimated_prompt_tokens=dr32.estimated_prompt_tokens,
        actual_prompt_tokens=34000,
        effective_num_ctx=32768,
        max_output_tokens=1024,
        context_limit_tokens=32768,
    )
    assert shrunk_res < dr32.research_budget_tokens


# ---------------------------------------------------------------------------
# 1k-T13: scripts/_render_env.py GPU detector, stdlib preset reader & setup-server.sh
# ---------------------------------------------------------------------------


def test_1k_t13_render_env_gpu_detection_presets_and_setup_flags(tmp_path: Path) -> None:
    """1k-T13: Host GPU probes, stdlib preset parity, tier floors, and .env generation rules."""
    mod = _load_script_module("render_env_1k_mod", REPO_ROOT / "scripts" / "_render_env.py")

    # 1. Exact parity between stdlib preset parser and yaml.safe_load
    stdlib_presets = mod.load_catalog_presets_stdlib(CATALOG_PATH)
    pydantic_catalog = load_catalog()
    assert set(stdlib_presets.keys()) == {16, 32, 96}
    for p in pydantic_catalog.presets:
        sp = stdlib_presets[p.tier_gib]
        assert sp["recommended_model"] == p.recommended_model
        assert sp["recommended_num_ctx"] == p.recommended_num_ctx
        assert sp["min_budget_gib"] == p.min_budget_gib
        assert sp["provisional"] is p.provisional

    # 2. Tier boundary mapping (MC-02)
    cases = [
        (15.99, 16),
        (31.84, 32),
        (95.5, 96),
        (160.0, 96),
        (11.7, None),
    ]
    for gib, expected_tier in cases:
        assert select_gpu_tier(gib) == expected_tier
        assert mod.select_gpu_tier_stdlib(gib) == expected_tier
        preset = select_preset_for_budget(gib)
        assert (preset.tier_gib if preset else None) == expected_tier

    # 3. Mocked nvidia-smi, amd-smi, rocm-smi, multi-card sysfs, and no-GPU fallback
    class _FakeProc:
        def __init__(self, returncode: int, stdout: str) -> None:
            self.returncode = returncode
            self.stdout = stdout

    gib, src = mod.detect_host_gpu_gib(
        which_fn=lambda cmd: "/usr/bin/nvidia-smi" if cmd == "nvidia-smi" else None,
        run_cmd=lambda *_a, **_kw: _FakeProc(0, "8192\n16376\n"),
    )
    assert (gib, src) == (15.99, "nvidia-smi")

    gib, src = mod.detect_host_gpu_gib(
        which_fn=lambda cmd: "/usr/bin/amd-smi" if cmd == "amd-smi" else None,
        run_cmd=lambda *_a, **_kw: _FakeProc(
            0,
            json.dumps({"gpu_data": [{"vram": {"size": {"value": 163840, "unit": "MB"}}}]}),
        ),
    )
    assert (gib, src) == (160.0, "amd-smi")

    gib, src = mod.detect_host_gpu_gib(
        which_fn=lambda cmd: "/usr/bin/rocm-smi" if cmd == "rocm-smi" else None,
        run_cmd=lambda *_a, **_kw: _FakeProc(
            0,
            json.dumps({"card0": {"VRAM Total Memory (B)": str(int(31.84 * 2**30))}}),
        ),
    )
    assert (gib, src) == (31.84, "rocm-smi")

    sysfs = tmp_path / "drm"
    (sysfs / "card0" / "device").mkdir(parents=True)
    (sysfs / "card1" / "device").mkdir(parents=True)
    (sysfs / "card0" / "device" / "mem_info_vram_total").write_text(
        str(4 * 2**30), encoding="utf-8"
    )
    (sysfs / "card1" / "device" / "mem_info_vram_total").write_text(
        str(32 * 2**30), encoding="utf-8"
    )
    gib, src = mod.detect_host_gpu_gib(
        sysfs_root=sysfs,
        which_fn=lambda _cmd: None,
    )
    assert (gib, src) == (32.0, "sysfs")

    gib, src = mod.detect_host_gpu_gib(
        sysfs_root=tmp_path / "missing_drm",
        which_fn=lambda _cmd: None,
    )
    assert (gib, src) == (None, "none")

    # 4. CLI validate / generate / check-conflicts for --gpu-budget-gib (G-01)
    assert mod.main(["validate", "--gpu-budget-gib", "32"]) == 0
    assert mod.main(["validate", "--gpu-budget-gib", "2.0"]) == 2
    assert mod.main(["validate", "--gpu-budget-gib", "not-a-num"]) == 2

    env_out = tmp_path / ".env"
    assert (
        mod.main(
            [
                "generate",
                "--template",
                str(REPO_ROOT / ".env.example"),
                "--output",
                str(env_out),
                "--gpu-budget-gib",
                "31.84",
                "--llm-chat-model",
                "qwen3.6:35b",
                "--llm-num-ctx",
                "8192",
            ]
        )
        == 0
    )
    parsed = mod.parse_env_file(env_out)
    assert parsed["LLM_GPU_BUDGET_GIB"] == "31.84"
    assert parsed["LLM_CHAT_MODEL"] == "qwen3.6:35b"
    assert parsed["LLM_NUM_CTX"] == "8192"

    # Preserved .env is never overwritten (exit 10) and conflict check catches mismatched budget
    assert (
        mod.main(
            [
                "generate",
                "--template",
                str(REPO_ROOT / ".env.example"),
                "--output",
                str(env_out),
                "--gpu-budget-gib",
                "96",
            ]
        )
        == 10
    )
    assert mod.main(["check-conflicts", "--env-file", str(env_out), "--gpu-budget-gib", "96"]) == 3
    assert (
        mod.main(["check-conflicts", "--env-file", str(env_out), "--gpu-budget-gib", "31.84"]) == 0
    )

    # < 15 GiB generation writes LLM_GPU_BUDGET_GIB only, leaving default LLM_CHAT_MODEL untouched
    env_small = tmp_path / ".env.small"
    assert (
        mod.main(
            [
                "generate",
                "--template",
                str(REPO_ROOT / ".env.example"),
                "--output",
                str(env_small),
                "--gpu-budget-gib",
                "11.7",
            ]
        )
        == 0
    )
    parsed_small = mod.parse_env_file(env_small)
    assert parsed_small["LLM_GPU_BUDGET_GIB"] == "11.7"
    assert parsed_small["LLM_CHAT_MODEL"] == "qwen3.5:35b-a3b-q8_0-ctx256k"

    # setup-server.sh rejects invalid --gpu-budget-gib before touching disk/Docker (G-01)
    bad_setup = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "scripts" / "setup-server.sh"),
            "--non-interactive",
            "--gpu-budget-gib",
            "1.5",
            "--env-file",
            str(tmp_path / "never-created.env"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_setup.returncode == 2
    assert not (tmp_path / "never-created.env").exists()


# ---------------------------------------------------------------------------
# 1k-T17: Static security & retirement guards (NFR-SEC-06, S1, MC-08)
# ---------------------------------------------------------------------------


def test_1k_t17_static_security_guards() -> None:
    """1k-T17: Zero pull/delete/create/copy Ollama routes, yaml.load, or resolve_effective_model."""
    forbidden_patterns = [
        (re.compile(r"/api/(pull|delete|create|copy)\b"), "mutating Ollama runtime endpoint"),
        (re.compile(r"\byaml\.load\s*\("), "unsafe yaml.load() call"),
        (re.compile(r"\bresolve_effective_model\b"), "retired resolve_effective_model symbol"),
    ]
    violations: list[str] = []
    for py_file in sorted(BACKEND_SRC.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        for pat, desc in forbidden_patterns:
            for match in pat.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                violations.append(f"{py_file.relative_to(REPO_ROOT)}:{line_no}: {desc}")
    assert not violations, "Static security guard violations:\n" + "\n".join(violations)


def test_1k_catalog_and_gguf_edge_cases() -> None:
    """Cover GGUF KV edge cases, CatalogFile validators, alias/gguf matching, & embed detection."""
    from smartrss.domain.llm_catalog import (
        CatalogFile,
        CatalogModelEntry,
        TierPreset,
        _normalize_host_group,
        canonical_model_name,
        compute_kv_mib_per_1k_from_gguf,
        is_embedding_runtime_model,
        match_catalog_entry,
    )

    # GGUF KV formula: invalid inputs -> None
    assert compute_kv_mib_per_1k_from_gguf("", {}) is None
    assert compute_kv_mib_per_1k_from_gguf("llama", {"llama.block_count": 0}) is None
    assert (
        compute_kv_mib_per_1k_from_gguf(
            "llama", {"llama.block_count": 4, "llama.attention.head_count": "bad"}
        )
        is None
    )
    assert (
        compute_kv_mib_per_1k_from_gguf(
            "llama",
            {
                "llama.block_count": 4,
                "llama.attention.head_count": [8, 8],
                "llama.attention.head_count_kv": [4, 4, 4, 4],
            },
        )
        is None
    )
    assert (
        compute_kv_mib_per_1k_from_gguf(
            "llama",
            {
                "llama.block_count": 4,
                "llama.attention.head_count": [8, 8, 8, 8],
                "llama.attention.head_count_kv": [0, 0, 0, 0],
            },
        )
        is None
    )
    assert (
        compute_kv_mib_per_1k_from_gguf(
            "llama",
            {
                "llama.block_count": 2,
                "llama.attention.head_count": 8,
                "llama.attention.head_count_kv": 4,
                # Missing key_length AND embedding_length -> None
            },
        )
        is None
    )

    # gemma3 SWA, gpt-oss SWA, MLA, and missing value_length fallback to kl
    gemma3_kv = compute_kv_mib_per_1k_from_gguf(
        "gemma3",
        {
            "gemma3.block_count": 12,
            "gemma3.attention.head_count": 8,
            "gemma3.attention.head_count_kv": 4,
            "gemma3.attention.key_length": 256,
            "gemma3.attention.value_length": 0,  # forces vl = kl fallback
            "gemma3.attention.sliding_window": 1024,
        },
    )
    assert gemma3_kv is not None and gemma3_kv > 0

    gptoss_kv = compute_kv_mib_per_1k_from_gguf(
        "gpt-oss",
        {
            "gpt-oss.block_count": 8,
            "gpt-oss.attention.head_count": [8] * 8,
            "gpt-oss.attention.head_count_kv": [4] * 8,
            "gpt-oss.embedding_length": 1024,
            "gpt-oss.attention.sliding_window": 512,
        },
    )
    assert gptoss_kv is not None and gptoss_kv > 0

    mla_kv = compute_kv_mib_per_1k_from_gguf(
        "deepseek2",
        {
            "deepseek2.block_count": 8,
            "deepseek2.attention.head_count": 16,
            "deepseek2.attention.head_count_kv": 16,
            "deepseek2.attention.key_length_mla": 576,
            "deepseek2.attention.indexer.key_length": 64,
        },
    )
    assert mla_kv is not None and mla_kv > 0

    # match_catalog_entry: empty, aliases, and GGUF basename heuristic
    assert match_catalog_entry("   ") == (None, False)
    m_alias, is_var = match_catalog_entry("custom-alias", aliases=("gemma4:26b",))
    assert m_alias is not None and m_alias.name == "gemma4:26b" and is_var is False
    m_gguf, is_gguf_var = match_catalog_entry("/srv/models/gemma4-26b.gguf")
    assert m_gguf is not None and m_gguf.name == "gemma4:26b" and is_gguf_var is True

    # canonical_model_name & _normalize_host_group
    assert canonical_model_name(None) == ""
    assert canonical_model_name("   ") == ""
    assert canonical_model_name("my-unvetted:7b") == "my-unvetted:7b"
    assert _normalize_host_group("") == ""
    assert _normalize_host_group("not-a-url") == ""

    # is_embedding_runtime_model branches
    assert is_embedding_runtime_model(
        name="my-embed:v1",
        capabilities=(),
        family=None,
        configured_embed_model="my-embed:v1",
    )
    assert is_embedding_runtime_model(
        name="custom-vec:latest",
        capabilities=(),
        family="bert",
        configured_embed_model="nomic-embed-text:latest",
    )
    assert is_embedding_runtime_model(
        name="bge-embed-large:latest",
        capabilities=(),
        family=None,
        configured_embed_model="nomic-embed-text:latest",
    )

    # CatalogFile & CatalogModelEntry & _validate_http_url Pydantic validators
    from datetime import date as dt_date

    from smartrss.domain.llm_catalog import _validate_http_url

    for bad_url in [
        "",
        "https://example.com/has space",
        "https:///no-host",
        "https://user:pass@example.com/x",
    ]:
        with pytest.raises(ValueError):
            _validate_http_url(bad_url)

    with pytest.raises(ValueError, match="must not be empty"):
        CatalogModelEntry(
            name="   ",
            family="test",
            size_gib=1.0,
            kv_mib_per_1k=8.0,
            trained_ctx=8192,
            runtimes=["ollama"],
            thinking_mode="none",
            status="vetted",
            status_date=dt_date(2026, 12, 5),
        )
    with pytest.raises(ValueError, match="runtimes must not contain duplicates"):
        CatalogModelEntry(
            name="test:1b",
            family="test",
            size_gib=1.0,
            kv_mib_per_1k=8.0,
            trained_ctx=8192,
            runtimes=["ollama", "ollama"],
            thinking_mode="none",
            status="vetted",
            status_date=dt_date(2026, 12, 5),
        )
    with pytest.raises(ValueError, match="recommended_for_tiers"):
        CatalogModelEntry(
            name="test:1b",
            family="test",
            size_gib=1.0,
            kv_mib_per_1k=8.0,
            trained_ctx=8192,
            runtimes=["ollama"],
            thinking_mode="none",
            status="vetted",
            status_date=dt_date(2026, 12, 5),
            recommended_for_tiers=[16, 16],
        )

    sample_model = CatalogModelEntry(
        name="test:1b",
        family="test",
        size_gib=1.0,
        kv_mib_per_1k=8.0,
        trained_ctx=8192,
        runtimes=["ollama"],
        thinking_mode="none",
        status="vetted",
        status_date=dt_date(2026, 12, 5),
    )
    sample_preset = TierPreset(
        tier_gib=16,
        min_budget_gib=15.0,
        label="16 GiB",
        recommended_model="test:1b",
        recommended_num_ctx=8192,
        provisional=True,
    )
    with pytest.raises(ValueError):
        CatalogFile(
            schema_version=1,
            source="test",
            updated=dt_date(2026, 12, 5),
            presets=[sample_preset],
            models=[sample_model, sample_model],
        )
    with pytest.raises(ValueError):
        CatalogFile(
            schema_version=1,
            source="test",
            updated=dt_date(2026, 12, 5),
            presets=[sample_preset, sample_preset],
            models=[sample_model],
        )
    with pytest.raises(ValueError):
        CatalogFile(
            schema_version=1,
            source="test",
            updated=dt_date(2026, 12, 5),
            presets=[
                TierPreset(
                    tier_gib=16,
                    min_budget_gib=15.0,
                    label="16 GiB",
                    recommended_model="missing:1b",
                    recommended_num_ctx=8192,
                )
            ],
            models=[sample_model],
        )


async def test_1k_adapter_discovery_errors_and_cache_paths() -> None:
    """Cover adapter list_installed_models Ollama/llamacpp error, cache, & /api/show paths."""
    from smartrss.llm.adapter import (
        MAX_SHOW_META_CACHE_ENTRIES,
        LLMAdapter,
        LLMAuthError,
        LLMUnavailableError,
    )

    # 1. Ollama error paths: 401, 500, invalid JSON
    for status_code, body, exc_cls in [
        (401, b"{}", LLMAuthError),
        (500, b"boom", LLMUnavailableError),
        (200, b"not-json", LLMUnavailableError),
    ]:
        cfg = Settings(LLM_RUNTIME="ollama", LLM_BASE_URL="http://127.0.0.1:11434")
        adapter = LLMAdapter(
            cfg,
            transport=httpx.MockTransport(
                lambda _req, sc=status_code, b=body: httpx.Response(sc, content=b)
            ),
        )
        try:
            with pytest.raises(exc_cls):
                await adapter.list_installed_models(force=True)
        finally:
            await adapter.aclose()

    # 2. Ollama /api/show cache hit, failure fallback, dynamic embedding cap, & LRU eviction
    show_calls = 0
    fail_show = False

    def _ollama_handler(req: httpx.Request) -> httpx.Response:
        nonlocal show_calls
        if req.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        "bad-entry",
                        {"name": ""},
                        {
                            "name": "unvetted-vec:1b",
                            "size": 100 * 2**20,
                            "digest": "sha256:e1",
                            "details": {},
                        },
                        {
                            "name": "unvetted-fail:7b",
                            "size": 4 * 2**30,
                            "digest": "sha256:f1",
                            "details": {},
                        },
                    ]
                },
            )
        if req.url.path == "/api/show":
            show_calls += 1
            payload = json.loads(req.content.decode("utf-8"))
            if fail_show or payload.get("model") == "unvetted-fail:7b":
                return httpx.Response(500, text="show err")
            return httpx.Response(
                200,
                json={
                    "capabilities": ["embedding"],
                    "model_info": {
                        "general.architecture": "llama",
                        "llama.block_count": 4,
                        "llama.attention.head_count": 8,
                        "llama.attention.head_count_kv": 4,
                        "llama.attention.key_length": 64,
                        "llama.context_length": 16384,
                    },
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_HEALTH_CACHE_SECONDS=60,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_ollama_handler))
    try:
        res1 = await adapter.list_installed_models(force=True)
        assert show_calls == 2
        by_name = {m.name: m for m in res1.models}
        assert by_name["unvetted-vec:1b"].is_embedding is True
        assert by_name["unvetted-vec:1b"].context_length == 16384
        assert by_name["unvetted-fail:7b"].kv_estimated is True

        # Non-forced call within TTL returns cached result (0 new calls)
        res_cached = await adapter.list_installed_models(force=False)
        assert res_cached is res1
        assert show_calls == 2

        # Forced call without cooldown reuses /api/show LRU cache (0 new /api/show calls!)
        res2 = await adapter.list_installed_models(force=True, respect_refresh_cooldown=False)
        assert show_calls == 2
        assert {m.name: m.is_embedding for m in res2.models}["unvetted-vec:1b"] is True

        # LRU eviction when cache exceeds MAX_SHOW_META_CACHE_ENTRIES
        for idx in range(MAX_SHOW_META_CACHE_ENTRIES + 4):
            adapter._show_meta_cache[(f"m{idx}", "d")] = (10.0, 8192, False, ())
        fail_show = True
        await adapter._probe_ollama_show_metadata("evict-trigger:1b", "d999")
        assert len(adapter._show_meta_cache) == MAX_SHOW_META_CACHE_ENTRIES
    finally:
        await adapter.aclose()

    # 3. llama.cpp error paths & /props failure fallback to meta.n_ctx
    for h_code, m_code, m_body, exc_cls in [
        (401, 200, b"{}", LLMAuthError),
        (503, 200, b"{}", LLMUnavailableError),
        (200, 403, b"{}", LLMAuthError),
        (200, 500, b"err", LLMUnavailableError),
        (200, 200, b"bad-json", LLMUnavailableError),
    ]:
        lcfg = Settings(LLM_RUNTIME="llamacpp", LLM_BASE_URL="http://127.0.0.1:8081")

        def _lerr(
            req: httpx.Request,
            hc: int = h_code,
            mc: int = m_code,
            mb: bytes = m_body,
        ) -> httpx.Response:
            if req.url.path == "/health":
                return httpx.Response(hc, json={})
            return httpx.Response(mc, content=mb)

        ladapter = LLMAdapter(lcfg, transport=httpx.MockTransport(_lerr))
        try:
            with pytest.raises(exc_cls):
                await ladapter.list_installed_models(force=True)
        finally:
            await ladapter.aclose()

    # llama.cpp /props error falls back cleanly to meta.n_ctx, skips malformed entries
    lcfg_ok = Settings(LLM_RUNTIME="llamacpp", LLM_BASE_URL="http://127.0.0.1:8081")

    def _lfallback(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/props":
            raise httpx.ConnectError("props unavailable")
        if req.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        "bad",
                        {"id": ""},
                        {
                            "id": "/models/gemma4-26b.gguf",
                            "aliases": ["gemma4:26b"],
                            "meta": {"n_ctx": 16384, "n_ctx_train": 131072},
                        },
                    ]
                },
            )
        return httpx.Response(404)

    ladapter_ok = LLMAdapter(lcfg_ok, transport=httpx.MockTransport(_lfallback))
    try:
        lres = await ladapter_ok.list_installed_models(force=True)
        assert lres.server_n_ctx == 16384
        assert len(lres.models) == 1
        assert lres.models[0].context_length == 131072
    finally:
        await ladapter_ok.aclose()


# ---------------------------------------------------------------------------
# MI-12: llama.cpp max_fitting_num_ctx reflects fixed server_n_ctx KV
# ---------------------------------------------------------------------------


def test_mi12_llamacpp_max_fitting_num_ctx_respects_fixed_server_kv() -> None:
    """MI-12: On llama.cpp with server_n_ctx, max_fitting_num_ctx is fixed (never KV-inverted)."""
    # Model fits at server_n_ctx=16384 -> max_fitting_num_ctx == 16384 (not inverted to e.g. 64K)
    fit_ok = estimate_model_fit(
        size_gib=17.44,
        kv_mib_per_1k=96.0,
        trained_ctx=262144,
        num_ctx=8192,
        gpu_budget_gib=96.0,
        kv_cache_type="q8_0",
        embed_gib=0.3,
        transcriber_gib=1.2,
        max_num_ctx_ceiling=65536,
        server_n_ctx=16384,
        runtime="llamacpp",
    )
    assert fit_ok.fit_status == "fits"
    assert fit_ok.max_fitting_num_ctx == 16384
    assert fit_ok.effective_max_num_ctx == 16384
    assert fit_ok.limiting_factor == "server_n_ctx"

    # Model does_not_fit at server_n_ctx=65536 -> max_fitting_num_ctx is None (lowering num_ctx
    # in SmartRSS cannot make llama.cpp fit without restarting llama-server with smaller -c)
    fit_no = estimate_model_fit(
        size_gib=17.44,
        kv_mib_per_1k=96.0,
        trained_ctx=262144,
        num_ctx=4096,
        gpu_budget_gib=16.0,
        kv_cache_type="q8_0",
        embed_gib=0.3,
        transcriber_gib=1.2,
        max_num_ctx_ceiling=65536,
        server_n_ctx=65536,
        runtime="llamacpp",
    )
    assert fit_no.fit_status == "does_not_fit"
    assert fit_no.max_fitting_num_ctx is None
    assert fit_no.effective_max_num_ctx == 0
    assert fit_no.limiting_factor == "gpu_fit"


# ---------------------------------------------------------------------------
# MI-08 & MI-14: setup-server.sh explicit-only LLM_GPU_BUDGET_GIB & pull hint
# ---------------------------------------------------------------------------


def test_mi08_mi14_setup_server_gpu_budget_and_pull_hint(tmp_path: Path) -> None:
    """MI-08 & MI-14: setup writes LLM_GPU_BUDGET_GIB only via explicit act & prints pull hint."""
    import os
    import pty
    import select
    import shutil

    def _prepare_fake_repo(sub: str) -> tuple[Path, Path]:
        repo = tmp_path / sub
        (repo / "scripts").mkdir(parents=True)
        (repo / "backend" / "src" / "smartrss" / "llm").mkdir(parents=True)
        shutil.copy(REPO_ROOT / ".env.example", repo / ".env.example")
        shutil.copy(REPO_ROOT / "scripts" / "setup-server.sh", repo / "scripts" / "setup-server.sh")
        shutil.copy(REPO_ROOT / "scripts" / "_render_env.py", repo / "scripts" / "_render_env.py")
        shutil.copy(
            REPO_ROOT / "backend" / "src" / "smartrss" / "llm" / "catalog.yaml",
            repo / "backend" / "src" / "smartrss" / "llm" / "catalog.yaml",
        )
        # Stub check-prereqs.sh so setup proceeds directly to .env generation
        prereqs = repo / "scripts" / "check-prereqs.sh"
        prereqs.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        prereqs.chmod(0o755)

        fake_bin = repo / "fake_bin"
        fake_bin.mkdir()
        # Fake docker: passes prereqs, stops cleanly right after .env creation at `compose build`
        docker_bin = fake_bin / "docker"
        docker_bin.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "${1:-}" == "volume" && "${2:-}" == "inspect" ]]; then exit 1; fi\n'
            'if [[ "${1:-}" == "compose" && "${2:-}" == "build" ]]; then exit 99; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        docker_bin.chmod(0o755)
        # Fake amd-smi returning 32 GiB (32768 MB) VRAM; shadow nvidia-smi/rocm-smi to fail
        for tool in ("nvidia-smi", "rocm-smi"):
            p = fake_bin / tool
            p.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            p.chmod(0o755)
        amd_bin = fake_bin / "amd-smi"
        amd_bin.write_text(
            '#!/usr/bin/env bash\necho \'[{"vram": {"size": {"value": 32768, "unit": "MB"}}}]\'\n',
            encoding="utf-8",
        )
        amd_bin.chmod(0o755)
        return repo, fake_bin

    def _parse_env(path: Path) -> dict[str, str]:
        out: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
        return out

    tier32 = select_preset_for_budget(32.0)
    assert tier32 is not None
    expected_model = tier32.recommended_model
    expected_ctx = str(tier32.recommended_num_ctx)

    # 1. Fresh --non-interactive with mocked 32 GiB GPU:
    #    LLM_GPU_BUDGET_GIB stays BLANK (MI-14), tier 32 preset IS applied, and pull hint printed!
    repo_ni, bin_ni = _prepare_fake_repo("non_interactive")
    env_ni = dict(os.environ)
    env_ni["PATH"] = f"{bin_ni}:{env_ni.get('PATH', '')}"
    res_ni = subprocess.run(
        [
            "bash",
            str(repo_ni / "scripts" / "setup-server.sh"),
            "--non-interactive",
            "--lan-host",
            "192.168.1.50",
        ],
        capture_output=True,
        text=True,
        env=env_ni,
        check=False,
    )
    assert res_ni.returncode == 99, res_ni.stdout + res_ni.stderr
    parsed_ni = _parse_env(repo_ni / ".env")
    assert parsed_ni["LLM_GPU_BUDGET_GIB"] == ""
    assert parsed_ni["LLM_CHAT_MODEL"] == expected_model
    assert parsed_ni["LLM_NUM_CTX"] == expected_ctx
    assert f"ollama pull {expected_model}" in res_ni.stdout

    # 2. Fresh --non-interactive --gpu-budget-gib 32: explicit flag DOES write LLM_GPU_BUDGET_GIB!
    repo_exp, bin_exp = _prepare_fake_repo("explicit_flag")
    env_exp = dict(os.environ)
    env_exp["PATH"] = f"{bin_exp}:{env_exp.get('PATH', '')}"
    res_exp = subprocess.run(
        [
            "bash",
            str(repo_exp / "scripts" / "setup-server.sh"),
            "--non-interactive",
            "--lan-host",
            "192.168.1.50",
            "--gpu-budget-gib",
            "32",
        ],
        capture_output=True,
        text=True,
        env=env_exp,
        check=False,
    )
    assert res_exp.returncode == 99, res_exp.stdout + res_exp.stderr
    parsed_exp = _parse_env(repo_exp / ".env")
    assert parsed_exp["LLM_GPU_BUDGET_GIB"] == "32"
    assert parsed_exp["LLM_CHAT_MODEL"] == expected_model
    assert f"ollama pull {expected_model}" in res_exp.stdout

    # Helper to drive interactive setup-server.sh over a real PTY
    def _run_interactive_pty(repo: Path, fake_bin: Path, responses: list[str]) -> tuple[int, str]:
        master_fd, slave_fd = pty.openpty()
        env_p = dict(os.environ)
        env_p["PATH"] = f"{fake_bin}:{env_p.get('PATH', '')}"
        proc = subprocess.Popen(
            [
                "bash",
                str(repo / "scripts" / "setup-server.sh"),
                "--lan-host",
                "192.168.1.50",
                "--worker-mode",
                "daemon",
            ],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env_p,
            close_fds=True,
        )
        os.close(slave_fd)
        captured = bytearray()
        resp_idx = 0
        try:
            while True:
                rlist, _, _ = select.select([master_fd], [], [], 0.2)
                if rlist:
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    captured.extend(chunk)
                    text_so_far = captured.decode("utf-8", errors="replace")
                    if resp_idx == 0 and "Save LLM_GPU_BUDGET_GIB=" in text_so_far:
                        os.write(master_fd, (responses[0] + "\n").encode("utf-8"))
                        resp_idx = 1
                    elif resp_idx == 1 and "Use preset?" in text_so_far:
                        os.write(master_fd, (responses[1] + "\n").encode("utf-8"))
                        resp_idx = 2
                if proc.poll() is not None and not rlist:
                    break
        finally:
            os.close(master_fd)
            proc.wait(timeout=10)
        return proc.returncode, captured.decode("utf-8", errors="replace")

    # 3. Interactive "y" to GPU budget prompt (naming value & source) writes LLM_GPU_BUDGET_GIB
    repo_yes, bin_yes = _prepare_fake_repo("interactive_yes")
    rc_yes, out_yes = _run_interactive_pty(repo_yes, bin_yes, ["y", "y"])
    assert rc_yes == 99, out_yes
    assert "32.0 GiB GPU (amd-smi)" in out_yes
    parsed_yes = _parse_env(repo_yes / ".env")
    assert parsed_yes["LLM_GPU_BUDGET_GIB"] == "32"
    assert parsed_yes["LLM_CHAT_MODEL"] == expected_model
    assert f"ollama pull {expected_model}" in out_yes

    # 4. Interactive "n" to GPU budget prompt leaves LLM_GPU_BUDGET_GIB blank while preset applies
    repo_no, bin_no = _prepare_fake_repo("interactive_no")
    rc_no, out_no = _run_interactive_pty(repo_no, bin_no, ["n", "y"])
    assert rc_no == 99, out_no
    parsed_no = _parse_env(repo_no / ".env")
    assert parsed_no["LLM_GPU_BUDGET_GIB"] == ""
    assert parsed_no["LLM_CHAT_MODEL"] == expected_model
    assert f"ollama pull {expected_model}" in out_no
