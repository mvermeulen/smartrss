"""Two-level LLM model/context resolution, sysfs GPU detection & provenance (FR-MOD-02, FR-MOD-03).

Zero network I/O, zero database access. Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from smartrss.config import Settings
from smartrss.domain.llm_catalog import (
    MIN_NUM_CTX,
    CatalogFile,
    ThinkingMode,
    load_catalog,
    match_catalog_entry,
)

LLMConfigSource = Literal[
    "default",
    "env",
    "env_ceiling",
    "app_setting",
    "model_limit",
    "server_limit",
]
GpuBudgetSource = Literal["env", "detected", "unconfigured"]

DEFAULT_SYSFS_DRM_ROOT = Path("/sys/class/drm")
DEFAULT_LLM_CHAT_MODEL = "qwen3.5:35b-a3b-q8_0-ctx256k"
DEFAULT_LLM_NUM_CTX = 8192
MAX_AUDIT_NOTES_CHARS = 500


@dataclass(frozen=True, slots=True)
class EffectiveLLMConfig:
    """Resolved effective chat model, context length, thinking mode & provenance."""

    chat_model: str
    chat_model_source: LLMConfigSource
    num_ctx: int
    num_ctx_source: LLMConfigSource
    requested_num_ctx: int
    max_num_ctx_ceiling: int
    trained_ctx: int | None
    server_n_ctx: int | None
    thinking_mode: ThinkingMode
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EffectiveLLMConfigEntry:
    """Single Level-1 or Level-2 effective LLM setting entry with provenance (FR-MOD-03)."""

    key: str
    value: Any
    default: Any
    min: int | float | None
    max: int | float | None
    ceiling: int | None
    ceiling_env: str | None
    level: Literal[1, 2]
    source: LLMConfigSource

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "default": self.default,
            "min": self.min,
            "max": self.max,
            "ceiling": self.ceiling,
            "ceiling_env": self.ceiling_env,
            "level": self.level,
            "source": self.source,
        }


def sanitize_audit_notes(raw: str | None) -> str:
    """Normalize optional audit notes and enforce the 500-char ceiling (MC-10)."""
    if raw is None:
        return ""
    cleaned = "".join(ch for ch in raw if ch >= " " or ch in ("\n", "\t")).strip()
    if len(cleaned) > MAX_AUDIT_NOTES_CHARS:
        raise ValueError(f"notes must be <= {MAX_AUDIT_NOTES_CHARS} characters")
    return cleaned


def detect_gpu_budget_gib(
    env_settings: Settings,
    *,
    sysfs_root: Path | None = None,
) -> tuple[float | None, GpuBudgetSource]:
    """Resolve host GPU memory budget: env -> largest single DRM card sysfs -> unconfigured.

    Per MC-03 and owner decision 1k-Q4 (MC-03-F1):
    - Reads read-only Linux DRM sysfs (`mem_info_vram_total`) with zero GPU passthrough.
    - Takes the largest single card (never summing across cards, avoiding hybrid iGPU+dGPU bias).
    - On APUs this reflects the BIOS/kernel VRAM carve-out and intentionally excludes GTT spill.
    """
    if env_settings.llm_gpu_budget_gib is not None:
        return round(float(env_settings.llm_gpu_budget_gib), 2), "env"

    root = DEFAULT_SYSFS_DRM_ROOT if sysfs_root is None else sysfs_root
    max_bytes = 0
    try:
        if root.is_dir():
            for path in sorted(root.glob("card*/device/mem_info_vram_total")):
                try:
                    raw = path.read_text(encoding="utf-8").strip()
                    val = int(raw)
                except (OSError, ValueError):
                    continue
                if val > max_bytes:
                    max_bytes = val
    except OSError:
        max_bytes = 0

    if max_bytes > 0:
        gib = round(max_bytes / float(2**30), 2)
        if gib >= 4.0:
            return gib, "detected"

    return None, "unconfigured"


def detect_sysfs_vram_plus_gtt_used_gib(
    *,
    sysfs_root: Path | None = None,
) -> float | None:
    """Read current VRAM + GTT used (GiB) on the largest single AMD DRM card (1l ME-18).

    Selects the card with the largest `mem_info_vram_total` (matching `detect_gpu_budget_gib`)
    and sums `mem_info_vram_used` + optional `mem_info_gtt_used` so small-carve-out APUs
    spilling into GTT are measured alongside dedicated VRAM.
    """
    root = DEFAULT_SYSFS_DRM_ROOT if sysfs_root is None else sysfs_root
    best_device_dir: Path | None = None
    max_total_bytes = 0
    try:
        if not root.is_dir():
            return None
        for path in sorted(root.glob("card*/device/mem_info_vram_total")):
            try:
                val = int(path.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                continue
            if val > max_total_bytes:
                max_total_bytes = val
                best_device_dir = path.parent
    except OSError:
        return None

    if best_device_dir is None:
        return None

    vram_used_path = best_device_dir / "mem_info_vram_used"
    try:
        vram_used = int(vram_used_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None

    gtt_used = 0
    gtt_used_path = best_device_dir / "mem_info_gtt_used"
    try:
        if gtt_used_path.is_file():
            gtt_used = max(0, int(gtt_used_path.read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        gtt_used = 0

    return round(max(0, vram_used + gtt_used) / float(2**30), 3)


def resolve_effective_llm_config(
    app_settings: Any | None,
    env_settings: Settings,
    *,
    catalog: CatalogFile | None = None,
    server_n_ctx: int | None = None,
    model_trained_ctx: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> EffectiveLLMConfig:
    """Resolve effective (chat_model, num_ctx, thinking_mode) with single precedence (1k-D02).

    Precedence: app_settings -> environment -> built-in default, clamped at runtime only if a
    Level-1 ceiling, model trained_ctx, or llama.cpp server_n_ctx is lower than the stored value.
    """
    env_map = os.environ if environ is None else environ
    cat = catalog or load_catalog()
    warnings: list[str] = []

    raw_app_model = (
        getattr(app_settings, "llm_chat_model", None) if app_settings is not None else None
    )
    app_model = (
        raw_app_model.strip() if isinstance(raw_app_model, str) and raw_app_model.strip() else None
    )
    if app_model is not None:
        chat_model = app_model
        chat_model_source: LLMConfigSource = "app_setting"
    else:
        chat_model = env_settings.llm_chat_model.strip()
        env_set = bool(env_map.get("LLM_CHAT_MODEL", "").strip())
        chat_model_source = (
            "env" if (env_set or chat_model != DEFAULT_LLM_CHAT_MODEL) else "default"
        )

    matched_entry, _is_alias = match_catalog_entry(chat_model, catalog=cat)
    eff_trained_ctx = (
        model_trained_ctx
        if (model_trained_ctx is not None and model_trained_ctx >= MIN_NUM_CTX)
        else (matched_entry.trained_ctx if matched_entry is not None else None)
    )

    raw_app_ctx = getattr(app_settings, "llm_num_ctx", None) if app_settings is not None else None
    if (
        isinstance(raw_app_ctx, int)
        and not isinstance(raw_app_ctx, bool)
        and raw_app_ctx >= MIN_NUM_CTX
    ):
        requested_ctx = raw_app_ctx
        ctx_source: LLMConfigSource = "app_setting"
    else:
        requested_ctx = int(env_settings.llm_num_ctx)
        env_ctx_set = bool(env_map.get("LLM_NUM_CTX", "").strip())
        ctx_source = "env" if (env_ctx_set or requested_ctx != DEFAULT_LLM_NUM_CTX) else "default"

    eff_ctx = requested_ctx
    max_ceiling = int(env_settings.llm_max_num_ctx)
    if eff_ctx > max_ceiling:
        warnings.append(
            f"llm_num_ctx ({eff_ctx}) exceeds lowered LLM_MAX_NUM_CTX ({max_ceiling}); "
            f"runtime applies {max_ceiling}"
        )
        eff_ctx = max_ceiling
        ctx_source = "env_ceiling"

    if eff_trained_ctx is not None and eff_ctx > eff_trained_ctx:
        warnings.append(
            f"llm_num_ctx ({eff_ctx}) exceeds model trained_ctx ({eff_trained_ctx}); "
            f"runtime applies {eff_trained_ctx}"
        )
        eff_ctx = eff_trained_ctx
        ctx_source = "model_limit"

    if server_n_ctx is not None and server_n_ctx > 0 and eff_ctx > server_n_ctx:
        warnings.append(
            f"Server per-slot context ({server_n_ctx}) is smaller than llm_num_ctx ({eff_ctx}); "
            f"effective context is clamped to {server_n_ctx}. Start llama-server with "
            f"-c {eff_ctx} -np 1."
        )
        eff_ctx = server_n_ctx
        ctx_source = "server_limit"

    # Thinking mode (MC-11: when thinking suppression is turned off -> "none")
    if not env_settings.llm_disable_thinking:
        thinking_mode: ThinkingMode = "none"
    elif matched_entry is not None:
        thinking_mode = matched_entry.thinking_mode
    elif env_settings.llm_runtime == "llamacpp":
        thinking_mode = "chat_template_kwargs"
    else:
        thinking_mode = "think_false"

    return EffectiveLLMConfig(
        chat_model=chat_model,
        chat_model_source=chat_model_source,
        num_ctx=eff_ctx,
        num_ctx_source=ctx_source,
        requested_num_ctx=requested_ctx,
        max_num_ctx_ceiling=max_ceiling,
        trained_ctx=eff_trained_ctx,
        server_n_ctx=server_n_ctx,
        thinking_mode=thinking_mode,
        warnings=tuple(warnings),
    )


def build_effective_llm_config_entries(
    eff_cfg: EffectiveLLMConfig,
    env_settings: Settings,
    *,
    gpu_budget_gib: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[EffectiveLLMConfigEntry]:
    """Build Level-1 + Level-2 effective LLM configuration entries for Health & Settings UI."""
    env_map = os.environ if environ is None else environ

    def _l1_source(env_key: str, value: Any, default: Any) -> LLMConfigSource:
        if env_key in env_map and env_map[env_key] != "":
            return "env"
        return "env" if value != default else "default"

    entries: list[EffectiveLLMConfigEntry] = [
        EffectiveLLMConfigEntry(
            key="LLM_RUNTIME",
            value=env_settings.llm_runtime,
            default="ollama",
            min=None,
            max=None,
            ceiling=None,
            ceiling_env=None,
            level=1,
            source=_l1_source("LLM_RUNTIME", env_settings.llm_runtime, "ollama"),
        ),
        EffectiveLLMConfigEntry(
            key="LLM_EMBED_MODEL",
            value=env_settings.llm_embed_model,
            default="nomic-embed-text:latest",
            min=None,
            max=None,
            ceiling=None,
            ceiling_env=None,
            level=1,
            source=_l1_source(
                "LLM_EMBED_MODEL", env_settings.llm_embed_model, "nomic-embed-text:latest"
            ),
        ),
        EffectiveLLMConfigEntry(
            key="LLM_MAX_NUM_CTX",
            value=env_settings.llm_max_num_ctx,
            default=65536,
            min=MIN_NUM_CTX,
            max=1_048_576,
            ceiling=None,
            ceiling_env=None,
            level=1,
            source=_l1_source("LLM_MAX_NUM_CTX", env_settings.llm_max_num_ctx, 65536),
        ),
        EffectiveLLMConfigEntry(
            key="LLM_GPU_BUDGET_GIB",
            value=gpu_budget_gib,
            default=None,
            min=4.0,
            max=512.0,
            ceiling=None,
            ceiling_env=None,
            level=1,
            source=_l1_source("LLM_GPU_BUDGET_GIB", env_settings.llm_gpu_budget_gib, None),
        ),
        EffectiveLLMConfigEntry(
            key="LLM_KV_CACHE_TYPE",
            value=env_settings.llm_kv_cache_type,
            default="q8_0",
            min=None,
            max=None,
            ceiling=None,
            ceiling_env=None,
            level=1,
            source=_l1_source("LLM_KV_CACHE_TYPE", env_settings.llm_kv_cache_type, "q8_0"),
        ),
        EffectiveLLMConfigEntry(
            key="LLM_TRANSCRIBER_VRAM_GIB",
            value=env_settings.llm_transcriber_vram_gib,
            default=1.5,
            min=0.0,
            max=32.0,
            ceiling=None,
            ceiling_env=None,
            level=1,
            source=_l1_source(
                "LLM_TRANSCRIBER_VRAM_GIB", env_settings.llm_transcriber_vram_gib, 1.5
            ),
        ),
        EffectiveLLMConfigEntry(
            key="chat_model",
            value=eff_cfg.chat_model,
            default=env_settings.llm_chat_model,
            min=None,
            max=None,
            ceiling=None,
            ceiling_env=None,
            level=2,
            source=eff_cfg.chat_model_source,
        ),
        EffectiveLLMConfigEntry(
            key="num_ctx",
            value=eff_cfg.num_ctx,
            default=env_settings.llm_num_ctx,
            min=MIN_NUM_CTX,
            max=eff_cfg.max_num_ctx_ceiling,
            ceiling=eff_cfg.max_num_ctx_ceiling,
            ceiling_env="LLM_MAX_NUM_CTX",
            level=2,
            source=eff_cfg.num_ctx_source,
        ),
    ]
    return entries
