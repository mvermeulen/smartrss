"""Curated chat model catalog, GGUF KV math, alias matching & GPU fit engine (FR-MOD-01, FR-MOD-02).

Zero network I/O, zero database access. Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import importlib.resources
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from smartrss.config import Settings
from smartrss.llm.profiles import LLMRuntimeName, normalize_ollama_model_tag

CatalogStatus = Literal["vetted", "experimental", "retired"]
ModelDiscoveryStatus = Literal["vetted", "experimental", "retired", "unvetted"]
ThinkingMode = Literal[
    "think_false",
    "think_low",
    "chat_template_kwargs",
    "none",
    "always_on",
]
GpuTierGiB = Literal[16, 32, 96]
FitStatus = Literal["fits", "tight", "does_not_fit", "unknown"]
LimitingFactor = Literal["env_ceiling", "trained_ctx", "server_n_ctx", "gpu_fit"]

MAX_CATALOG_BYTES = 262_144  # 256 KiB hard parse cap (S1/S5)
MIN_NUM_CTX = 2048
COMPUTE_OVERHEAD_BASE_GIB = 0.50
COMPUTE_OVERHEAD_WEIGHT_FRAC = 0.02
SYSTEM_HEADROOM_GIB = 1.50
DEFAULT_EMBED_GIB = 0.35
DEFAULT_UNKNOWN_KV_MIB_PER_1K = 64.0
KV_Q8_ELEM_BYTES = 34.0 / 32.0
KV_F16_OVER_Q8_SCALE = 2.0 / KV_Q8_ELEM_BYTES
TIGHT_MARGIN_FLOOR_GIB = 2.0
TIGHT_MARGIN_BUDGET_FRAC = 0.05
GGUF_UBATCH = 512

# Contiguous driver-tolerant GPU tier floors (MC-02, 1k-D10)
GPU_TIER_MIN_GIB: dict[GpuTierGiB, float] = {
    16: 15.0,
    32: 30.0,
    96: 90.0,
}

_LOCAL_HOST_SENTINEL = "__local_host__"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "host.docker.internal", "172.17.0.1"})
_CTX_SUFFIX_RE = re.compile(r"-ctx\d+[km]$", re.IGNORECASE)
_EMBED_FAMILY_NAMES = frozenset({"nomic-bert", "bert", "bge", "mxbai-embed", "arctic"})
_KNOWN_EMBED_GIB: dict[str, float] = {
    "nomic-embed-text:latest": 0.35,
    "qwen3-embedding:8b-q8_0": 7.65,
}
_STATUS_SORT_RANK: dict[str, int] = {
    "vetted": 0,
    "experimental": 1,
    "retired": 2,
    "unvetted": 3,
}


def _validate_http_url(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 2048:
        raise ValueError("URL must be 1..2048 characters")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValueError(f"URL contains control or whitespace characters: {raw!r}")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"URL must use http:// or https:// scheme: {raw!r}")
    if not parsed.hostname:
        raise ValueError(f"URL missing hostname: {raw!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"URL must not contain credentials: {raw!r}")
    return cleaned


class PublicReference(BaseModel):
    """Strictly informational public reference link (FR-MOD-01, S4)."""

    source: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=8, max_length=2048)
    note: str = Field(default="", max_length=240)

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return _validate_http_url(value)


class CatalogModelEntry(BaseModel):
    """Single curated chat model entry in catalog.yaml (FR-MOD-01)."""

    name: str = Field(min_length=1, max_length=200)
    family: str = Field(min_length=1, max_length=64)
    size_gib: float = Field(gt=0.0, le=512.0)
    kv_mib_per_1k: float = Field(gt=0.0, le=4096.0)
    trained_ctx: int = Field(ge=MIN_NUM_CTX, le=2_097_152)
    runtimes: list[LLMRuntimeName] = Field(min_length=1)
    thinking_mode: ThinkingMode
    status: CatalogStatus
    status_date: date
    recommended_for_tiers: list[GpuTierGiB] = Field(default_factory=list)
    eval_report: str | None = Field(default=None, max_length=500)
    public_links: list[PublicReference] = Field(default_factory=list)
    notes: str = Field(default="", max_length=300)

    @field_validator("name", "family")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must not be empty")
        return cleaned

    @field_validator("runtimes")
    @classmethod
    def _unique_runtimes(cls, value: list[LLMRuntimeName]) -> list[LLMRuntimeName]:
        if len(set(value)) != len(value):
            raise ValueError("runtimes must not contain duplicates")
        return value

    @field_validator("recommended_for_tiers")
    @classmethod
    def _unique_tiers(cls, value: list[GpuTierGiB]) -> list[GpuTierGiB]:
        if len(set(value)) != len(value):
            raise ValueError("recommended_for_tiers must not contain duplicates")
        return value


class TierPreset(BaseModel):
    """Recommended model and context preset for a GPU memory tier (FR-MOD-06, MC-02, MC-04)."""

    tier_gib: GpuTierGiB
    min_budget_gib: float = Field(gt=0.0, le=512.0)
    label: str = Field(min_length=1, max_length=120)
    recommended_model: str = Field(min_length=1, max_length=200)
    recommended_num_ctx: int = Field(ge=MIN_NUM_CTX, le=1_048_576)
    provisional: bool = False
    notes: str = Field(default="", max_length=300)


@dataclass(frozen=True, slots=True)
class FitBreakdown:
    """Component-by-component GPU memory breakdown in GiB."""

    weights_gib: float
    kv_gib: float
    compute_overhead_gib: float
    embed_gib: float
    transcriber_gib: float
    headroom_gib: float
    kv_ctx_used: int


@dataclass(frozen=True, slots=True)
class ModelFitEstimate:
    """GPU fit verdict, margin, and effective context limit for one (model, num_ctx)."""

    estimated_memory_gib: float | None
    gpu_budget_gib: float | None
    margin_gib: float | None
    fit_status: FitStatus
    max_fitting_num_ctx: int | None
    effective_max_num_ctx: int
    limiting_factor: LimitingFactor
    breakdown: FitBreakdown | None


def estimate_model_fit(
    *,
    size_gib: float | None,
    kv_mib_per_1k: float,
    trained_ctx: int,
    num_ctx: int,
    gpu_budget_gib: float | None,
    max_num_ctx_ceiling: int = 65536,
    embed_gib: float = 0.0,
    transcriber_gib: float = 0.0,
    kv_cache_type: Literal["q8_0", "f16"] = "q8_0",
    runtime: LLMRuntimeName = "ollama",
    server_n_ctx: int | None = None,
) -> ModelFitEstimate:
    """Estimate total GPU memory and fit classification (FR-MOD-02, X-L3, MC-04, MC-09)."""
    hard_candidates: list[tuple[int, LimitingFactor]] = [
        (max_num_ctx_ceiling, "env_ceiling"),
        (trained_ctx, "trained_ctx"),
    ]
    if server_n_ctx is not None and server_n_ctx > 0:
        hard_candidates.append((server_n_ctx, "server_n_ctx"))

    if size_gib is None or size_gib <= 0.0:
        eff_max, limiting = min(hard_candidates, key=lambda pair: pair[0])
        return ModelFitEstimate(
            estimated_memory_gib=None,
            gpu_budget_gib=gpu_budget_gib,
            margin_gib=None,
            fit_status="unknown",
            max_fitting_num_ctx=None,
            effective_max_num_ctx=eff_max,
            limiting_factor=limiting,
            breakdown=None,
        )

    kv_ctx = (
        server_n_ctx if (runtime == "llamacpp" and server_n_ctx and server_n_ctx > 0) else num_ctx
    )
    kv_scale = 1.0 if kv_cache_type == "q8_0" else KV_F16_OVER_Q8_SCALE
    eff_kv_mib_per_1k = max(0.1, kv_mib_per_1k) * kv_scale
    kv_gib = (eff_kv_mib_per_1k * (kv_ctx / 1024.0)) / 1024.0
    compute_overhead_gib = COMPUTE_OVERHEAD_BASE_GIB + COMPUTE_OVERHEAD_WEIGHT_FRAC * size_gib
    fixed_gib = size_gib + compute_overhead_gib + embed_gib + transcriber_gib + SYSTEM_HEADROOM_GIB
    estimated_memory_gib = round(fixed_gib + kv_gib, 2)

    breakdown = FitBreakdown(
        weights_gib=round(size_gib, 2),
        kv_gib=round(kv_gib, 3),
        compute_overhead_gib=round(compute_overhead_gib, 3),
        embed_gib=round(embed_gib, 2),
        transcriber_gib=round(transcriber_gib, 2),
        headroom_gib=SYSTEM_HEADROOM_GIB,
        kv_ctx_used=kv_ctx,
    )

    if gpu_budget_gib is None:
        eff_max, limiting = min(hard_candidates, key=lambda pair: pair[0])
        return ModelFitEstimate(
            estimated_memory_gib=estimated_memory_gib,
            gpu_budget_gib=None,
            margin_gib=None,
            fit_status="unknown",
            max_fitting_num_ctx=None,
            effective_max_num_ctx=eff_max,
            limiting_factor=limiting,
            breakdown=breakdown,
        )

    margin_gib = round(gpu_budget_gib - estimated_memory_gib, 2)
    tight_threshold = max(TIGHT_MARGIN_FLOOR_GIB, TIGHT_MARGIN_BUDGET_FRAC * gpu_budget_gib)
    if margin_gib >= tight_threshold:
        fit_status: FitStatus = "fits"
    elif margin_gib >= 0.0:
        fit_status = "tight"
    else:
        fit_status = "does_not_fit"

    if runtime == "llamacpp" and server_n_ctx is not None:
        # On llama.cpp KV memory is fixed at server startup (-c server_n_ctx); changing num_ctx
        # in SmartRSS adjusts prompt budgets only and does not alter VRAM (MI-12, MC-09).
        if fit_status == "does_not_fit":
            max_fitting_num_ctx: int | None = None
            eff_max = 0
            limiting = "gpu_fit"
        else:
            max_fitting_num_ctx = min(trained_ctx, server_n_ctx, max_num_ctx_ceiling)
            eff_max, limiting = min(hard_candidates, key=lambda pair: pair[0])
    else:
        avail_kv_gib = gpu_budget_gib - fixed_gib
        if avail_kv_gib <= 0.0:
            max_fitting_num_ctx = 0
        else:
            raw_ctx = int((avail_kv_gib * 1024.0 / eff_kv_mib_per_1k) * 1024.0)
            floored_ctx = (raw_ctx // 1024) * 1024
            max_fitting_num_ctx = 0 if floored_ctx < MIN_NUM_CTX else min(trained_ctx, floored_ctx)

        all_candidates = [*hard_candidates, (max_fitting_num_ctx, "gpu_fit")]
        eff_max, limiting = min(all_candidates, key=lambda pair: pair[0])

    return ModelFitEstimate(
        estimated_memory_gib=estimated_memory_gib,
        gpu_budget_gib=round(gpu_budget_gib, 2),
        margin_gib=margin_gib,
        fit_status=fit_status,
        max_fitting_num_ctx=max_fitting_num_ctx,
        effective_max_num_ctx=eff_max,
        limiting_factor=limiting,
        breakdown=breakdown,
    )


class CatalogFile(BaseModel):
    """Top-level schema for backend/src/smartrss/llm/catalog.yaml (FR-MOD-01, FR-MOD-06)."""

    schema_version: Literal[1]
    generated_from: dict[str, str]
    presets: list[TierPreset]
    models: list[CatalogModelEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_catalog_invariants(self) -> CatalogFile:
        seen_names: set[str] = set()
        by_norm: dict[str, CatalogModelEntry] = {}
        for entry in self.models:
            norm = normalize_ollama_model_tag(entry.name)
            if norm in seen_names:
                raise ValueError(f"Duplicate catalog model entry: {entry.name!r}")
            seen_names.add(norm)
            by_norm[norm] = entry

        preset_tiers = {p.tier_gib for p in self.presets}
        expected_tiers: set[GpuTierGiB] = {16, 32, 96}
        if len(self.presets) != 3 or preset_tiers != expected_tiers:
            raise ValueError("presets must define exactly the three tiers {16, 32, 96}")

        for preset in self.presets:
            expected_floor = GPU_TIER_MIN_GIB[preset.tier_gib]
            if preset.min_budget_gib != expected_floor:
                raise ValueError(
                    f"Preset tier {preset.tier_gib} must have min_budget_gib={expected_floor} "
                    f"(got {preset.min_budget_gib})"
                )
            model = by_norm.get(normalize_ollama_model_tag(preset.recommended_model))
            if model is None:
                raise ValueError(
                    f"Preset tier {preset.tier_gib} references unknown model "
                    f"{preset.recommended_model!r}"
                )
            if model.status == "retired":
                raise ValueError(
                    f"Preset tier {preset.tier_gib} cannot reference retired model {model.name!r}"
                )
            if preset.tier_gib not in model.recommended_for_tiers:
                raise ValueError(
                    f"Preset model {model.name!r} must include {preset.tier_gib} in "
                    "recommended_for_tiers"
                )
            fit = estimate_model_fit(
                size_gib=model.size_gib,
                kv_mib_per_1k=model.kv_mib_per_1k,
                trained_ctx=model.trained_ctx,
                num_ctx=preset.recommended_num_ctx,
                gpu_budget_gib=preset.min_budget_gib,
                embed_gib=DEFAULT_EMBED_GIB,
                transcriber_gib=1.50,
            )
            if fit.fit_status != "fits":
                raise ValueError(
                    f"Preset tier {preset.tier_gib} ({model.name} @ {preset.recommended_num_ctx}) "
                    f"must classify as 'fits' at tier floor {preset.min_budget_gib} GiB "
                    f"(got {fit.fit_status!r}, est={fit.estimated_memory_gib} GiB)"
                )

        return self


def parse_catalog_yaml_bytes(raw_bytes: bytes) -> CatalogFile:
    """Safely parse and validate catalog.yaml bytes under MAX_CATALOG_BYTES cap (S1/S5)."""
    if len(raw_bytes) > MAX_CATALOG_BYTES:
        raise ValueError(f"Model catalog exceeds {MAX_CATALOG_BYTES} byte limit")
    parsed = yaml.safe_load(raw_bytes.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Model catalog YAML root must be a mapping")
    return CatalogFile.model_validate(parsed)


@lru_cache(maxsize=1)
def load_catalog() -> CatalogFile:
    """Load and validate the bundled checked-in catalog.yaml (FR-MOD-01)."""
    resource = importlib.resources.files("smartrss.llm").joinpath("catalog.yaml")
    return parse_catalog_yaml_bytes(resource.read_bytes())


def load_catalog_from_path(path: Path) -> CatalogFile:
    """Load and validate a catalog.yaml file from an explicit filesystem path."""
    return parse_catalog_yaml_bytes(path.read_bytes())


def compute_kv_mib_per_1k_from_gguf(
    arch: str,
    kv: Mapping[str, Any],
    *,
    ctx_sample: int = 65536,
    elem_bytes: float = KV_Q8_ELEM_BYTES,
) -> float | None:
    """Compute q8_0 KV cache MiB per 1,024 tokens from GGUF header metadata (2604 formula).

    Returns None when required attention fields (block_count, head_count) are missing.
    """
    if not arch:
        return None

    def _g(suffix: str, default: Any = None) -> Any:
        return kv.get(f"{arch}.{suffix}", default)

    n = _g("block_count")
    if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
        return None

    hq_raw = _g("attention.head_count")
    if isinstance(hq_raw, list):
        hq = hq_raw
    elif isinstance(hq_raw, int) and not isinstance(hq_raw, bool) and hq_raw > 0:
        hq = [hq_raw] * n
    else:
        return None

    hkv_raw = _g("attention.head_count_kv", hq_raw)
    hkv = list(hkv_raw) if isinstance(hkv_raw, list) else [hkv_raw] * n
    if len(hkv) != n or len(hq) != n:
        return None

    default_interval = 4 if arch in ("qwen3next", "qwen35", "qwen35moe") else None
    interval = _g("full_attention_interval", default_interval)
    if (
        isinstance(interval, int)
        and not isinstance(interval, bool)
        and interval > 0
        and not isinstance(_g("attention.head_count_kv"), list)
    ):
        hkv = [h if (i + 1) % interval == 0 else 0 for i, h in enumerate(hkv)]

    win = _g("attention.sliding_window")
    swa = _g("attention.sliding_window_pattern")
    if isinstance(win, int) and win > 0 and swa is None:
        if arch == "gemma3":
            swa = [(i + 1) % 6 != 0 for i in range(n)]
        elif arch == "gpt-oss":
            swa = [i % 2 == 0 for i in range(n)]
    if not isinstance(swa, list) or not isinstance(win, int) or win <= 0 or win >= ctx_sample:
        swa = [False] * n

    mla = _g("attention.key_length_mla")
    emb_len = _g("embedding_length")
    indexer_kl = _g("attention.indexer.key_length", 0)
    indexer_kl_int = indexer_kl if isinstance(indexer_kl, int) else 0

    total_bytes = 0.0
    for i in range(n):
        hkv_i = hkv[i]
        if not isinstance(hkv_i, int) or hkv_i <= 0:
            continue
        is_swa = bool(swa[i]) if i < len(swa) else False
        tokens = (
            min(ctx_sample, win + GGUF_UBATCH) if (is_swa and isinstance(win, int)) else ctx_sample
        )
        if isinstance(mla, int) and mla > 0:
            elems = mla
        else:
            head_dim = (emb_len // hq[i]) if (isinstance(emb_len, int) and hq[i]) else None
            kl_key = (
                "attention.key_length_swa"
                if (is_swa and _g("attention.key_length_swa"))
                else "attention.key_length"
            )
            vl_key = (
                "attention.value_length_swa"
                if (is_swa and _g("attention.value_length_swa"))
                else "attention.value_length"
            )
            kl = _g(kl_key, head_dim)
            if not isinstance(kl, int) or kl <= 0:
                return None
            vl = _g(vl_key, kl)
            if not isinstance(vl, int) or vl <= 0:
                vl = kl
            elems = hkv_i * (kl + vl)
        elems += indexer_kl_int
        total_bytes += tokens * elems * elem_bytes

    if total_bytes <= 0.0:
        return None
    per_1k_mib = (total_bytes / float(2**20)) / (ctx_sample / 1024.0)
    return round(per_1k_mib, 2)


def select_gpu_tier(gpu_budget_gib: float | None) -> GpuTierGiB | None:
    """Map GPU budget in GiB to a catalog tier using driver-tolerant floors (MC-02, 1k-D10)."""
    if gpu_budget_gib is None or gpu_budget_gib < GPU_TIER_MIN_GIB[16]:
        return None
    if gpu_budget_gib >= GPU_TIER_MIN_GIB[96]:
        return 96
    if gpu_budget_gib >= GPU_TIER_MIN_GIB[32]:
        return 32
    return 16


def select_preset_for_budget(
    gpu_budget_gib: float | None,
    catalog: CatalogFile | None = None,
) -> TierPreset | None:
    """Return the recommended TierPreset for gpu_budget_gib, or None when < 15 GiB / unknown."""
    tier = select_gpu_tier(gpu_budget_gib)
    if tier is None:
        return None
    cat = catalog or load_catalog()
    for preset in cat.presets:
        if preset.tier_gib == tier:
            return preset
    return None  # pragma: no cover


def strip_ctx_variant_suffix(model_name: str) -> str:
    """Strip a trailing '-ctx<N>k' or '-ctx<N>m' suffix from a 2604 Modelfile tag."""
    cleaned = model_name.strip()
    return _CTX_SUFFIX_RE.sub("", cleaned)


def match_catalog_entry(
    model_name: str,
    *,
    parent_model: str | None = None,
    aliases: Sequence[str] = (),
    catalog: CatalogFile | None = None,
) -> tuple[CatalogModelEntry | None, bool]:
    """Match a runtime model name/parent/aliases against catalog.yaml (1k-D06).

    Returns (CatalogModelEntry | None, is_variant_alias).
    """
    cat = catalog or load_catalog()
    by_norm: dict[str, CatalogModelEntry] = {
        normalize_ollama_model_tag(entry.name): entry for entry in cat.models
    }

    cleaned = model_name.strip()
    if not cleaned:
        return None, False

    # 1. Exact / :latest-normalized match on model_name or aliases
    norm = normalize_ollama_model_tag(cleaned)
    if norm in by_norm:
        return by_norm[norm], False
    for alias in aliases:
        alias_norm = normalize_ollama_model_tag(alias)
        if alias_norm in by_norm:
            return by_norm[alias_norm], False

    # 2. Ollama details.parent_model match (e.g. *-ctx256k -> base tag)
    if parent_model and parent_model.strip():
        parent_norm = normalize_ollama_model_tag(parent_model)
        if parent_norm in by_norm:
            return by_norm[parent_norm], True

    # 3. Strip -ctx<N>k / -ctx<N>m suffix (2604 convention)
    stripped = strip_ctx_variant_suffix(cleaned)
    if stripped != cleaned:
        stripped_norm = normalize_ollama_model_tag(stripped)
        if stripped_norm in by_norm:
            return by_norm[stripped_norm], True

    # 4. llama.cpp GGUF path basename heuristic (strip directory + .gguf, lowercase compare)
    if "/" in cleaned or cleaned.lower().endswith(".gguf"):
        stem = Path(cleaned).name
        if stem.lower().endswith(".gguf"):
            stem = stem[:-5]
        stem_low = re.sub(r"[^a-z0-9]+", "", stem.lower())
        for entry in cat.models:
            entry_low = re.sub(r"[^a-z0-9]+", "", entry.name.lower())
            if entry_low and entry_low == stem_low:
                return entry, True

    return None, False


def canonical_model_name(model_name: str | None, catalog: CatalogFile | None = None) -> str:
    """Return catalog-canonical model name (or normalized tag) for staleness comparison (MC-07)."""
    if not model_name or not model_name.strip():
        return ""
    entry, _is_alias = match_catalog_entry(model_name, catalog=catalog)
    if entry is not None:
        return normalize_ollama_model_tag(entry.name)
    return normalize_ollama_model_tag(model_name)


def is_embedding_runtime_model(
    *,
    name: str,
    capabilities: Sequence[str],
    family: str | None,
    configured_embed_model: str,
) -> bool:
    """Return True iff an installed runtime model is an embedding model rather than a chat model."""
    caps_low = {c.strip().lower() for c in capabilities if c and c.strip()}
    if "embedding" in caps_low and "completion" not in caps_low:
        return True
    if configured_embed_model.strip() and normalize_ollama_model_tag(
        name
    ) == normalize_ollama_model_tag(configured_embed_model):
        return True
    if family and family.strip().lower() in _EMBED_FAMILY_NAMES:
        return True
    return not caps_low and "embed" in name.lower()


def _normalize_host_group(url: str) -> str:
    if not url or not url.strip():
        return ""
    host = (urlsplit(url.strip()).hostname or "").strip().lower()
    if not host:
        return ""
    if host in _LOCAL_HOSTS:
        return _LOCAL_HOST_SENTINEL
    return host


def compute_coresident_vram_gib(
    env_settings: Settings,
    app_settings: Any | None = None,
    *,
    installed_embed_size_gib: float | None = None,
) -> tuple[float, float]:
    """Return (embed_gib, transcriber_gib) for co-resident models sharing the chat LLM host."""
    llm_host = _normalize_host_group(env_settings.llm_base_url)

    clustering_enabled = (
        bool(getattr(app_settings, "clustering_enabled", True))
        if app_settings is not None
        else True
    )
    embed_host = _normalize_host_group(env_settings.effective_embed_base_url)
    embed_same_host = (
        env_settings.embed_configured
        and clustering_enabled
        and (not llm_host or embed_host == llm_host)
    )
    if not embed_same_host:
        embed_gib = 0.0
    elif installed_embed_size_gib is not None and installed_embed_size_gib > 0.0:
        embed_gib = round(installed_embed_size_gib + 0.10, 2)
    else:
        norm_emb = normalize_ollama_model_tag(env_settings.llm_embed_model)
        embed_gib = _KNOWN_EMBED_GIB.get(norm_emb, DEFAULT_EMBED_GIB)

    audio_enabled = (
        bool(getattr(app_settings, "audio_enabled", True)) if app_settings is not None else True
    )
    tr_host = _normalize_host_group(env_settings.transcriber_base_url)
    tr_same_host = (
        env_settings.transcriber_configured
        and audio_enabled
        and (not llm_host or tr_host == llm_host)
    )
    transcriber_gib = (
        round(float(env_settings.llm_transcriber_vram_gib), 2) if tr_same_host else 0.0
    )

    return embed_gib, transcriber_gib


def catalog_sort_key(
    *,
    installed: bool,
    status: ModelDiscoveryStatus,
    recommended_for_tiers: Sequence[int],
    current_tier: GpuTierGiB | None,
    name: str,
) -> tuple[int, int, int, str]:
    """Deterministic ordering: installed catalog (tier-rec first) -> unvetted -> remote."""
    is_catalog = status != "unvetted"
    is_rec = current_tier is not None and current_tier in recommended_for_tiers
    if installed and is_catalog:
        group = 0
    elif installed and not is_catalog:
        group = 1
    else:
        group = 2
    rec_rank = 0 if is_rec else 1
    status_rank = _STATUS_SORT_RANK.get(status, 9)
    return (group, rec_rank, status_rank, name.lower())
