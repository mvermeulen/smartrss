"""Transactional Level-2 LLM model/context discovery, validation, audit, revert & re-enrich service.

Shared by REST API routes (api/routes/llm.py) and CLI (smartrss llm models|config).
Critical module (>= 90% branch+line coverage gate, 1k §6.4 & §11.1).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.config import Settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    InterestProfile,
    Item,
    ItemEnrichment,
    Job,
    LlmConfigAudit,
    ModelAbTrial,
    PromptConfig,
    StageMetric,
)
from smartrss.db.sync_log import APP_SETTINGS_ENTITY_ID, SyncEvent, sync_log
from smartrss.domain.llm_catalog import (
    DEFAULT_UNKNOWN_KV_MIB_PER_1K,
    MIN_NUM_CTX,
    CatalogFile,
    CatalogModelEntry,
    FitStatus,
    ModelDiscoveryStatus,
    ModelFitEstimate,
    PublicReference,
    ThinkingMode,
    TierPreset,
    canonical_model_name,
    catalog_sort_key,
    compute_coresident_vram_gib,
    estimate_model_fit,
    load_catalog,
    match_catalog_entry,
    select_gpu_tier,
    select_preset_for_budget,
)
from smartrss.domain.llm_config import (
    EffectiveLLMConfig,
    EffectiveLLMConfigEntry,
    GpuBudgetSource,
    build_effective_llm_config_entries,
    detect_gpu_budget_gib,
    resolve_effective_llm_config,
    sanitize_audit_notes,
)
from smartrss.jobs.queue import DEFAULT_ENRICH_MAX_ATTEMPTS, enqueue_job
from smartrss.llm.adapter import (
    InstalledModelsResult,
    InstalledRuntimeModel,
    LLMAdapter,
    LLMAdapterError,
    LLMAuthError,
    LLMUnconfiguredError,
)
from smartrss.llm.profiles import normalize_ollama_model_tag
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    PromptConfigOverflowError,
    PromptTokenBudgets,
    build_enrichment_prompt,
    compute_context_scaled_budgets,
)

ActorType = Literal["api", "cli", "migration"]
DEFAULT_RE_ENRICH_SECONDS_PER_ITEM = 12.0
RE_ENRICH_CHUNK_SIZE = 200


class LLMConfigError(RuntimeError):
    """Base error for transactional LLM config operations."""


class LLMConfigRuntimeUnavailableError(LLMConfigError):
    """Runtime is unconfigured or unreachable during a write/revert validation probe (503)."""


class LLMConfigValidationError(LLMConfigError):
    """Hard rejection (422): uninstalled, embedding, ceiling, or env-budget does_not_fit."""


class LLMConfigConfirmationRequiredError(LLMConfigError):
    """Fit warning requiring explicit confirm_fit=true (409 confirmation_required)."""

    def __init__(
        self,
        message: str,
        *,
        fit_status: FitStatus,
        gpu_budget_source: GpuBudgetSource,
        estimated_memory_gib: float | None,
        gpu_budget_gib: float | None,
        margin_gib: float | None,
        max_fitting_num_ctx: int | None,
    ) -> None:
        super().__init__(message)
        self.fit_status = fit_status
        self.gpu_budget_source = gpu_budget_source
        self.estimated_memory_gib = estimated_memory_gib
        self.gpu_budget_gib = gpu_budget_gib
        self.margin_gib = margin_gib
        self.max_fitting_num_ctx = max_fitting_num_ctx


class LLMConfigConcurrentChangeError(LLMConfigError):
    """AppSettings or audit log changed between Phase-1 snapshot and Phase-2 FOR UPDATE (409)."""


class LLMConfigRevertNotFoundError(LLMConfigError):
    """No prior user-initiated set/revert audit entry exists to revert to (404)."""


class LLMFeedNotFoundError(LLMConfigError):
    """Requested feed_id does not exist (404)."""


@dataclass(frozen=True, slots=True)
class DiscoveredModelView:
    """Single model row returned by GET /api/v1/llm/models and `smartrss llm models`."""

    name: str
    installed: bool
    is_active: bool
    is_variant_alias: bool
    catalog_name: str | None
    family: str | None
    status: ModelDiscoveryStatus
    thinking_mode: ThinkingMode
    size_gib: float | None
    kv_mib_per_1k: float
    kv_estimated: bool
    trained_ctx: int | None
    recommended_for_tiers: tuple[int, ...]
    eval_report: str | None
    public_links: tuple[PublicReference, ...]
    notes: str
    fit: ModelFitEstimate


@dataclass(frozen=True, slots=True)
class DiscoveredModelsPayload:
    """Complete model discovery + fit response."""

    runtime: Literal["ollama", "llamacpp"]
    runtime_status: Literal["ok", "unconfigured", "unreachable"]
    runtime_error: str | None
    checked_at: datetime
    server_n_ctx: int | None
    eval_num_ctx: int
    gpu_budget_gib: float | None
    gpu_budget_source: GpuBudgetSource
    gpu_tier_gib: int | None
    kv_cache_type: Literal["q8_0", "f16"]
    embed_gib: float
    transcriber_gib: float
    recommended_preset: TierPreset | None
    recommended_preset_installed: bool
    effective_config: EffectiveLLMConfig
    collapsed_variants_count: int
    models: list[DiscoveredModelView]


@dataclass(frozen=True, slots=True)
class RevertTargetInfo:
    """Exact target shown on the 1-click Revert button (MC-10)."""

    audit_id: uuid.UUID
    chat_model: str | None
    num_ctx: int | None
    effective_chat_model: str
    effective_num_ctx: int
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class LLMConfigStatePayload:
    """Complete effective LLM config + budgets + revert target + audit history."""

    runtime: Literal["ollama", "llamacpp"]
    effective_config: EffectiveLLMConfig
    raw_chat_model: str | None
    raw_num_ctx: int | None
    entries: list[EffectiveLLMConfigEntry]
    prompt_budgets: PromptTokenBudgets
    gpu_budget_gib: float | None
    gpu_budget_source: GpuBudgetSource
    gpu_tier_gib: int | None
    fit: ModelFitEstimate | None
    can_revert: bool
    revert_target: RevertTargetInfo | None
    recent_audit: list[LlmConfigAudit]


@dataclass(frozen=True, slots=True)
class LLMConfigChangeResult:
    """Result of transactional apply_llm_config_change or revert_llm_config_change."""

    changed: bool
    effective_config: EffectiveLLMConfig
    raw_chat_model: str | None
    raw_num_ctx: int | None
    fit: ModelFitEstimate
    gpu_budget_source: GpuBudgetSource
    prompt_budgets: PromptTokenBudgets
    audit_entry: LlmConfigAudit | None


@dataclass(frozen=True, slots=True)
class ReEnrichEstimateResult:
    """Estimated scope & runtime for optional unread re-enrichment (FR-MOD-05, MC-07)."""

    eligible_count: int
    capped_count: int
    per_item_seconds: float
    estimated_seconds: int
    effective_chat_model: str
    effective_num_ctx: int


@dataclass(frozen=True, slots=True)
class ReEnrichEnqueueResult:
    """Result of explicit priority-90 unread re-enrichment enqueue (FR-MOD-05)."""

    eligible_count: int
    enqueued_count: int
    already_active_count: int
    estimated_seconds: int


def _find_installed_embed_size_gib(
    runtime_models: list[InstalledRuntimeModel],
    embed_model: str,
) -> float | None:
    if not embed_model or not embed_model.strip():
        return None
    norm_embed = normalize_ollama_model_tag(embed_model)
    for m in runtime_models:
        if normalize_ollama_model_tag(m.name) == norm_embed and m.size_bytes is not None:
            return round(m.size_bytes / float(2**30), 2)
    return None


def _match_runtime_model_for_write(
    requested_model: str,
    runtime_models: list[InstalledRuntimeModel],
    *,
    runtime: Literal["ollama", "llamacpp"],
) -> InstalledRuntimeModel | None:
    """Resolve requested_model against installed non-embedding runtime models."""
    cleaned = requested_model.strip()
    if not cleaned:
        return None
    norm_req = normalize_ollama_model_tag(cleaned)

    chat_models = [m for m in runtime_models if not m.is_embedding]
    embed_models = [m for m in runtime_models if m.is_embedding]

    # Explicitly catch selecting an installed embedding model with a clear message
    for em in embed_models:
        if em.name == cleaned or normalize_ollama_model_tag(em.name) == norm_req:
            raise LLMConfigValidationError(
                f"Model '{cleaned}' is an embedding model and cannot be selected as the chat model"
            )

    for m in chat_models:
        if m.name == cleaned or normalize_ollama_model_tag(m.name) == norm_req:
            return m
        if runtime == "llamacpp":
            for alias in m.aliases:
                if alias == cleaned or normalize_ollama_model_tag(alias) == norm_req:
                    return m

    # Single-model llama-server parity with H-01-F2 health probe (MI-02):
    # A single-model llama-server ignores the chat request's model field and serves its sole
    # loaded model (often reported by GGUF/blob path in /v1/models). Treat any non-embedding
    # effective model name as served by that sole model; keep strict matching for multi-model
    # servers and for Ollama.
    if runtime == "llamacpp" and len(chat_models) == 1:
        return chat_models[0]

    return None


def _extract_model_fit_params(
    *,
    runtime_model: InstalledRuntimeModel | None,
    catalog_entry: CatalogModelEntry | None,
    runtime: Literal["ollama", "llamacpp"],
) -> tuple[float | None, float, bool, int | None]:
    """Return (size_gib, kv_mib_per_1k, kv_estimated, trained_ctx) for fit computation."""
    size_gib: float | None
    if runtime == "ollama" and runtime_model is not None and runtime_model.size_bytes is not None:
        size_gib = round(runtime_model.size_bytes / float(2**30), 2)
    elif catalog_entry is not None:
        size_gib = catalog_entry.size_gib
    else:
        size_gib = None

    if catalog_entry is not None:
        kv_mib = catalog_entry.kv_mib_per_1k
        kv_estimated = False
        trained_ctx: int | None = catalog_entry.trained_ctx
    elif runtime_model is not None and runtime_model.kv_mib_per_1k is not None:
        kv_mib = runtime_model.kv_mib_per_1k
        kv_estimated = runtime_model.kv_estimated
        trained_ctx = runtime_model.context_length
    else:
        kv_mib = DEFAULT_UNKNOWN_KV_MIB_PER_1K
        kv_estimated = True
        trained_ctx = runtime_model.context_length if runtime_model is not None else None

    return size_gib, kv_mib, kv_estimated, trained_ctx


def _compute_model_fit_for_env(
    *,
    runtime_model: InstalledRuntimeModel | None,
    catalog_entry: CatalogModelEntry | None,
    num_ctx: int,
    gpu_budget_gib: float | None,
    env_settings: Settings,
    embed_gib: float,
    transcriber_gib: float,
    server_n_ctx: int | None,
) -> tuple[ModelFitEstimate, float | None, float, bool, int | None]:
    size_gib, kv_mib, kv_estimated, trained_ctx = _extract_model_fit_params(
        runtime_model=runtime_model,
        catalog_entry=catalog_entry,
        runtime=env_settings.llm_runtime,
    )
    eff_trained_ctx = (
        trained_ctx
        if (trained_ctx is not None and trained_ctx >= MIN_NUM_CTX)
        else env_settings.llm_max_num_ctx
    )
    fit = estimate_model_fit(
        size_gib=size_gib,
        kv_mib_per_1k=kv_mib,
        trained_ctx=eff_trained_ctx,
        num_ctx=num_ctx,
        gpu_budget_gib=gpu_budget_gib,
        kv_cache_type=env_settings.llm_kv_cache_type,
        embed_gib=embed_gib,
        transcriber_gib=transcriber_gib,
        max_num_ctx_ceiling=env_settings.llm_max_num_ctx,
        server_n_ctx=server_n_ctx if env_settings.llm_runtime == "llamacpp" else None,
        runtime=env_settings.llm_runtime,
    )
    return fit, size_gib, kv_mib, kv_estimated, trained_ctx


def _default_thinking_mode_for_unvetted(env_settings: Settings) -> ThinkingMode:
    if not env_settings.llm_disable_thinking:
        return "none"
    return "chat_template_kwargs" if env_settings.llm_runtime == "llamacpp" else "think_false"


async def discover_models(
    session: AsyncSession,
    llm_adapter: LLMAdapter,
    env_settings: Settings,
    *,
    include_catalog: bool = False,
    num_ctx: int | None = None,
    refresh: bool = False,
    collapse_ctx_variants: bool = True,
    gpu_budget_override: float | None = None,
    sysfs_root: Path | None = None,
) -> DiscoveredModelsPayload:
    """Discover installed chat models, compute GPU fit estimates & tier preset (FR-MOD-02)."""
    if num_ctx is not None and (num_ctx < MIN_NUM_CTX or num_ctx > env_settings.llm_max_num_ctx):
        raise LLMConfigValidationError(
            f"num_ctx ({num_ctx}) must be between {MIN_NUM_CTX} and "
            f"LLM_MAX_NUM_CTX ({env_settings.llm_max_num_ctx})"
        )

    app_row = await session.get(AppSettings, 1)
    snap_chat_model = app_row.llm_chat_model if app_row is not None else None
    snap_num_ctx = app_row.llm_num_ctx if app_row is not None else None
    snap_clustering = app_row.clustering_enabled if app_row is not None else True
    snap_audio = app_row.audio_enabled if app_row is not None else True
    # Release any read transaction before network I/O (C1)
    await session.rollback()

    class _AppSettingsSnap:
        llm_chat_model = snap_chat_model
        llm_num_ctx = snap_num_ctx
        clustering_enabled = snap_clustering
        audio_enabled = snap_audio

    app_settings = _AppSettingsSnap()

    catalog = load_catalog()
    runtime_status: Literal["ok", "unconfigured", "unreachable"] = "ok"
    runtime_error: str | None = None
    snapshot: InstalledModelsResult | None = None

    if not llm_adapter.configured:
        runtime_status = "unconfigured"
    else:
        try:
            snapshot = await llm_adapter.list_installed_models(
                force=refresh,
                allow_show_probes=True,
                respect_refresh_cooldown=refresh,
            )
        except LLMUnconfiguredError:
            runtime_status = "unconfigured"
        except (LLMAdapterError, Exception) as exc:  # noqa: BLE001
            runtime_status = "unreachable"
            runtime_error = str(exc)[:300]

    server_n_ctx = snapshot.server_n_ctx if snapshot is not None else llm_adapter.server_n_ctx
    eff_cfg = resolve_effective_llm_config(
        app_settings,
        env_settings,
        catalog=catalog,
        server_n_ctx=server_n_ctx,
    )
    eval_ctx = num_ctx if num_ctx is not None else eff_cfg.num_ctx

    if gpu_budget_override is not None:
        gpu_budget_gib: float | None = round(float(gpu_budget_override), 2)
        gpu_budget_source: GpuBudgetSource = "env"
    else:
        gpu_budget_gib, gpu_budget_source = detect_gpu_budget_gib(
            env_settings, sysfs_root=sysfs_root
        )

    gpu_tier = select_gpu_tier(gpu_budget_gib)
    preset = select_preset_for_budget(gpu_budget_gib, catalog=catalog)

    runtime_models = snapshot.models if snapshot is not None else []
    installed_embed_size = _find_installed_embed_size_gib(
        runtime_models, env_settings.llm_embed_model
    )
    embed_gib, transcriber_gib = compute_coresident_vram_gib(
        env_settings,
        app_settings,
        installed_embed_size_gib=installed_embed_size,
    )

    chat_runtime_models = [m for m in runtime_models if not m.is_embedding]
    installed_norm_names = {normalize_ollama_model_tag(m.name) for m in chat_runtime_models}
    active_norm = normalize_ollama_model_tag(eff_cfg.chat_model)

    # First pass: match every installed chat model to catalog (if any)
    matched_installed: list[tuple[InstalledRuntimeModel, CatalogModelEntry | None, bool]] = []
    installed_catalog_names: set[str] = set()
    for m in chat_runtime_models:
        entry, is_alias = match_catalog_entry(
            m.name,
            parent_model=m.parent_model,
            aliases=m.aliases,
            catalog=catalog,
        )
        matched_installed.append((m, entry, is_alias))
        if entry is not None:
            installed_catalog_names.add(normalize_ollama_model_tag(entry.name))

    preset_installed = (
        preset is not None
        and normalize_ollama_model_tag(preset.recommended_model) in installed_catalog_names
    )

    installed_views: list[DiscoveredModelView] = []
    collapsed_variants_count = 0
    for m, entry, is_alias in matched_installed:
        is_active = normalize_ollama_model_tag(m.name) == active_norm or (
            env_settings.llm_runtime == "llamacpp"
            and any(normalize_ollama_model_tag(a) == active_norm for a in m.aliases)
        )
        if (
            collapse_ctx_variants
            and is_alias
            and entry is not None
            and not is_active
            and normalize_ollama_model_tag(entry.name) in installed_norm_names
        ):
            collapsed_variants_count += 1
            continue

        fit, size_gib, kv_mib, kv_estimated, trained_ctx = _compute_model_fit_for_env(
            runtime_model=m,
            catalog_entry=entry,
            num_ctx=eval_ctx,
            gpu_budget_gib=gpu_budget_gib,
            env_settings=env_settings,
            embed_gib=embed_gib,
            transcriber_gib=transcriber_gib,
            server_n_ctx=server_n_ctx,
        )
        installed_views.append(
            DiscoveredModelView(
                name=m.name,
                installed=True,
                is_active=is_active,
                is_variant_alias=is_alias,
                catalog_name=entry.name if entry is not None else None,
                family=entry.family if entry is not None else m.family,
                status=entry.status if entry is not None else "unvetted",
                thinking_mode=(
                    entry.thinking_mode
                    if entry is not None
                    else _default_thinking_mode_for_unvetted(env_settings)
                ),
                size_gib=size_gib,
                kv_mib_per_1k=kv_mib,
                kv_estimated=kv_estimated,
                trained_ctx=trained_ctx,
                recommended_for_tiers=(
                    tuple(entry.recommended_for_tiers) if entry is not None else ()
                ),
                eval_report=entry.eval_report if entry is not None else None,
                public_links=tuple(entry.public_links) if entry is not None else (),
                notes=entry.notes if entry is not None else "",
                fit=fit,
            )
        )

    installed_views.sort(
        key=lambda v: catalog_sort_key(
            name=v.name,
            status=v.status,
            recommended_for_tiers=v.recommended_for_tiers,
            current_tier=gpu_tier,
            installed=True,
        )
    )

    not_installed_views: list[DiscoveredModelView] = []
    if include_catalog:
        for entry in catalog.models:
            if normalize_ollama_model_tag(entry.name) in installed_catalog_names:
                continue
            fit, size_gib, kv_mib, kv_estimated, trained_ctx = _compute_model_fit_for_env(
                runtime_model=None,
                catalog_entry=entry,
                num_ctx=eval_ctx,
                gpu_budget_gib=gpu_budget_gib,
                env_settings=env_settings,
                embed_gib=embed_gib,
                transcriber_gib=transcriber_gib,
                server_n_ctx=server_n_ctx,
            )
            not_installed_views.append(
                DiscoveredModelView(
                    name=entry.name,
                    installed=False,
                    is_active=False,
                    is_variant_alias=False,
                    catalog_name=entry.name,
                    family=entry.family,
                    status=entry.status,
                    thinking_mode=entry.thinking_mode,
                    size_gib=size_gib,
                    kv_mib_per_1k=kv_mib,
                    kv_estimated=kv_estimated,
                    trained_ctx=trained_ctx,
                    recommended_for_tiers=tuple(entry.recommended_for_tiers),
                    eval_report=entry.eval_report,
                    public_links=tuple(entry.public_links),
                    notes=entry.notes,
                    fit=fit,
                )
            )
        not_installed_views.sort(
            key=lambda v: catalog_sort_key(
                name=v.name,
                status=v.status,
                recommended_for_tiers=v.recommended_for_tiers,
                current_tier=gpu_tier,
                installed=False,
            )
        )

    return DiscoveredModelsPayload(
        runtime=env_settings.llm_runtime,
        runtime_status=runtime_status,
        runtime_error=runtime_error,
        checked_at=snapshot.checked_at if snapshot is not None else datetime.now(UTC),
        server_n_ctx=server_n_ctx,
        eval_num_ctx=eval_ctx,
        gpu_budget_gib=gpu_budget_gib,
        gpu_budget_source=gpu_budget_source,
        gpu_tier_gib=gpu_tier,
        kv_cache_type=env_settings.llm_kv_cache_type,
        embed_gib=embed_gib,
        transcriber_gib=transcriber_gib,
        recommended_preset=preset,
        recommended_preset_installed=preset_installed,
        effective_config=eff_cfg,
        collapsed_variants_count=collapsed_variants_count,
        models=[*installed_views, *not_installed_views],
    )


async def _snapshot_active_prompt_inputs(
    session: AsyncSession,
) -> tuple[str, str, str]:
    """Read active enrichment_system, enrichment_user, and interest_profile for MI-05 floor."""
    prompt_rows = list(
        (
            await session.execute(
                sa.select(PromptConfig).where(
                    PromptConfig.is_active.is_(True),
                    PromptConfig.name.in_(("enrichment_system", "enrichment_user")),
                )
            )
        )
        .scalars()
        .all()
    )
    by_name = {r.name: r.template_text for r in prompt_rows}
    sys_tmpl = by_name.get("enrichment_system") or DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE
    usr_tmpl = by_name.get("enrichment_user") or DEFAULT_ENRICHMENT_USER_TEMPLATE
    ip_row = (
        await session.execute(sa.select(InterestProfile).where(InterestProfile.is_active.is_(True)))
    ).scalar_one_or_none()
    profile_md = ip_row.profile_markdown if ip_row is not None else ""
    return sys_tmpl, usr_tmpl, profile_md


def _validate_prompt_floor_for_num_ctx(
    *,
    num_ctx: int,
    max_output_tokens: int,
    system_template: str,
    user_template: str,
    interest_profile_markdown: str,
) -> None:
    """Reject num_ctx values too small to assemble the active enrichment prompt (MI-05)."""

    def _can_build(candidate_ctx: int) -> bool:
        try:
            build_enrichment_prompt(
                system_template=system_template,
                user_template=user_template,
                feed_title="Sample Feed",
                feed_curation_instructions="",
                active_feed_notes=(),
                calibration_example_items=(),
                interest_profile_markdown=interest_profile_markdown,
                item_title="Sample Title",
                item_author=None,
                item_raw_url="https://example.com/post",
                item_published_at=None,
                item_extraction_status="fallback_rss",
                item_extracted_text=None,
                item_raw_summary="",
                effective_num_ctx=candidate_ctx,
                max_output_tokens=max_output_tokens,
            )
            return True
        except PromptConfigOverflowError:
            return False

    if _can_build(num_ctx):
        return

    # Binary-search the exact smallest workable num_ctx for the active prompt templates.
    lo = num_ctx + 1
    hi = max(lo, num_ctx * 2)
    while hi < 262_144 and not _can_build(hi):
        lo = hi + 1
        hi *= 2
    if not _can_build(hi):
        raise LLMConfigValidationError(
            f"num_ctx ({num_ctx}) is too small to assemble the active enrichment prompts "
            "and interest profile"
        )
    while lo < hi:
        mid = (lo + hi) // 2
        if _can_build(mid):
            hi = mid
        else:
            lo = mid + 1
    raise LLMConfigValidationError(
        f"num_ctx ({num_ctx}) is too small to assemble the active enrichment prompts "
        f"and interest profile; minimum workable num_ctx is {lo}"
    )


def _match_active_runtime_model(
    effective_model: str,
    runtime_models: list[InstalledRuntimeModel],
    *,
    runtime: Literal["ollama", "llamacpp"],
) -> InstalledRuntimeModel | None:
    """Best-effort lookup of the active chat model in a runtime discovery snapshot (MI-07)."""
    cleaned = effective_model.strip()
    if not cleaned:
        return None
    norm = normalize_ollama_model_tag(cleaned)
    chat_models = [m for m in runtime_models if not m.is_embedding]
    for m in chat_models:
        if m.name == cleaned or normalize_ollama_model_tag(m.name) == norm:
            return m
        if runtime == "llamacpp":
            for alias in m.aliases:
                if alias == cleaned or normalize_ollama_model_tag(alias) == norm:
                    return m
    if runtime == "llamacpp" and len(chat_models) == 1:
        return chat_models[0]
    return None


async def compute_active_llm_fit(
    app_settings: Any | None,
    llm_adapter: LLMAdapter | None,
    env_settings: Settings,
    *,
    server_n_ctx: int | None = None,
    sysfs_root: Path | None = None,
    runtime_snapshot: InstalledModelsResult | None = None,
) -> tuple[EffectiveLLMConfig, ModelFitEstimate, float | None, GpuBudgetSource]:
    """Single source of truth for active LLM config fit across health, config, & models (MI-07)."""
    snapshot = runtime_snapshot
    if (
        snapshot is None
        and llm_adapter is not None
        and getattr(llm_adapter, "configured", False)
        and callable(getattr(llm_adapter, "list_installed_models", None))
    ):
        try:
            snapshot = await llm_adapter.list_installed_models(
                force=False,
                allow_show_probes=True,
                respect_refresh_cooldown=False,
            )
        except Exception:  # noqa: BLE001
            snapshot = None

    eff_server_n_ctx = server_n_ctx
    if eff_server_n_ctx is None and snapshot is not None:
        eff_server_n_ctx = snapshot.server_n_ctx
    if eff_server_n_ctx is None and llm_adapter is not None:
        raw_ctx = getattr(llm_adapter, "server_n_ctx", None)
        if isinstance(raw_ctx, int):
            eff_server_n_ctx = raw_ctx

    catalog = load_catalog()
    prelim_cfg = resolve_effective_llm_config(
        app_settings,
        env_settings,
        catalog=catalog,
        server_n_ctx=eff_server_n_ctx,
    )
    runtime_model = (
        _match_active_runtime_model(
            prelim_cfg.chat_model,
            snapshot.models,
            runtime=env_settings.llm_runtime,
        )
        if snapshot is not None
        else None
    )

    cat_entry: CatalogModelEntry | None = None
    if runtime_model is not None:
        cat_entry, _ = match_catalog_entry(
            runtime_model.name,
            parent_model=runtime_model.parent_model,
            aliases=runtime_model.aliases,
            catalog=catalog,
        )
    if cat_entry is None:
        cat_entry, _ = match_catalog_entry(prelim_cfg.chat_model, catalog=catalog)

    trained_ctx = (
        cat_entry.trained_ctx
        if cat_entry is not None
        else (runtime_model.context_length if runtime_model is not None else None)
    )
    eff_cfg = resolve_effective_llm_config(
        app_settings,
        env_settings,
        catalog=catalog,
        server_n_ctx=eff_server_n_ctx,
        model_trained_ctx=trained_ctx,
    )

    gpu_budget_gib, gpu_budget_source = detect_gpu_budget_gib(env_settings, sysfs_root=sysfs_root)
    installed_embed_size = (
        _find_installed_embed_size_gib(snapshot.models, env_settings.llm_embed_model)
        if snapshot is not None
        else None
    )
    embed_gib, transcriber_gib = compute_coresident_vram_gib(
        env_settings,
        app_settings,
        installed_embed_size_gib=installed_embed_size,
    )
    fit, *_ = _compute_model_fit_for_env(
        runtime_model=runtime_model,
        catalog_entry=cat_entry,
        num_ctx=eff_cfg.num_ctx,
        gpu_budget_gib=gpu_budget_gib,
        env_settings=env_settings,
        embed_gib=embed_gib,
        transcriber_gib=transcriber_gib,
        server_n_ctx=eff_server_n_ctx,
    )
    return eff_cfg, fit, gpu_budget_gib, gpu_budget_source


async def get_llm_config_state(
    session: AsyncSession,
    llm_adapter: LLMAdapter,
    env_settings: Settings,
    *,
    audit_limit: int = 20,
    sysfs_root: Path | None = None,
) -> LLMConfigStatePayload:
    """Read effective LLM config, budgets, GPU fit, revert target, and recent audit log."""
    bounded_limit = max(1, min(50, int(audit_limit)))
    app_settings = await session.get(AppSettings, 1)

    latest_revertable = (
        await session.execute(
            sa.select(LlmConfigAudit)
            .where(LlmConfigAudit.action.in_(("set", "revert")))
            .order_by(LlmConfigAudit.created_at.desc(), LlmConfigAudit.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    recent_audit = list(
        (
            await session.execute(
                sa.select(LlmConfigAudit)
                .order_by(LlmConfigAudit.created_at.desc(), LlmConfigAudit.id.desc())
                .limit(bounded_limit)
            )
        )
        .scalars()
        .all()
    )

    raw_chat_model = app_settings.llm_chat_model if app_settings is not None else None
    raw_num_ctx = app_settings.llm_num_ctx if app_settings is not None else None
    snap_clustering = app_settings.clustering_enabled if app_settings is not None else True
    snap_audio = app_settings.audio_enabled if app_settings is not None else True
    revert_target: RevertTargetInfo | None = None
    if latest_revertable is not None:
        revert_target = RevertTargetInfo(
            audit_id=latest_revertable.id,
            chat_model=latest_revertable.prev_chat_model,
            num_ctx=latest_revertable.prev_num_ctx,
            effective_chat_model=latest_revertable.prev_effective_chat_model,
            effective_num_ctx=latest_revertable.prev_effective_num_ctx,
            recorded_at=latest_revertable.created_at,
        )
    for row in recent_audit:
        session.expunge(row)
    await session.rollback()

    class _AppSnap:
        llm_chat_model = raw_chat_model
        llm_num_ctx = raw_num_ctx
        clustering_enabled = snap_clustering
        audio_enabled = snap_audio

    eff_cfg, fit, gpu_budget_gib, gpu_budget_source = await compute_active_llm_fit(
        _AppSnap(),
        llm_adapter,
        env_settings,
        sysfs_root=sysfs_root,
    )
    gpu_tier = select_gpu_tier(gpu_budget_gib)

    entries = build_effective_llm_config_entries(
        eff_cfg,
        env_settings,
        gpu_budget_gib=gpu_budget_gib,
    )
    budgets = compute_context_scaled_budgets(
        eff_cfg.num_ctx,
        base_max_output_tokens=env_settings.llm_max_output_tokens,
    )

    return LLMConfigStatePayload(
        runtime=env_settings.llm_runtime,
        effective_config=eff_cfg,
        raw_chat_model=raw_chat_model,
        raw_num_ctx=raw_num_ctx,
        entries=entries,
        prompt_budgets=budgets,
        gpu_budget_gib=gpu_budget_gib,
        gpu_budget_source=gpu_budget_source,
        gpu_tier_gib=gpu_tier,
        fit=fit,
        can_revert=revert_target is not None,
        revert_target=revert_target,
        recent_audit=recent_audit,
    )


async def _validate_candidate_against_runtime(
    *,
    target_chat_model: str | None,
    target_num_ctx: int | None,
    app_settings_snapshot: Any,
    llm_adapter: LLMAdapter,
    env_settings: Settings,
    confirm_fit: bool,
    sysfs_root: Path | None,
    prompt_inputs: tuple[str, str, str] | None = None,
) -> tuple[EffectiveLLMConfig, ModelFitEstimate, GpuBudgetSource, CatalogFile]:
    """Phase-1 live validation shared by apply_llm_config_change and revert_llm_config_change."""
    eff_model = (
        target_chat_model.strip()
        if isinstance(target_chat_model, str) and target_chat_model.strip()
        else env_settings.llm_chat_model.strip()
    )
    eff_num_ctx = (
        int(target_num_ctx) if target_num_ctx is not None else int(env_settings.llm_num_ctx)
    )

    if eff_num_ctx < MIN_NUM_CTX:
        raise LLMConfigValidationError(f"num_ctx ({eff_num_ctx}) must be at least {MIN_NUM_CTX}")
    if eff_num_ctx > env_settings.llm_max_num_ctx:
        raise LLMConfigValidationError(
            f"num_ctx ({eff_num_ctx}) exceeds hard ceiling LLM_MAX_NUM_CTX "
            f"({env_settings.llm_max_num_ctx})"
        )
    if prompt_inputs is not None:
        sys_tmpl, usr_tmpl, profile_md = prompt_inputs
        _validate_prompt_floor_for_num_ctx(
            num_ctx=eff_num_ctx,
            max_output_tokens=env_settings.llm_max_output_tokens,
            system_template=sys_tmpl,
            user_template=usr_tmpl,
            interest_profile_markdown=profile_md,
        )

    if not llm_adapter.configured:
        raise LLMConfigRuntimeUnavailableError("LLM runtime is not configured (LLM_BASE_URL empty)")

    try:
        snapshot = await llm_adapter.list_installed_models(
            force=True,
            allow_show_probes=True,
            respect_refresh_cooldown=False,
        )
    except LLMUnconfiguredError as exc:
        raise LLMConfigRuntimeUnavailableError(str(exc)) from exc
    except LLMAuthError as exc:
        raise LLMConfigRuntimeUnavailableError(str(exc)) from exc
    except LLMAdapterError as exc:
        raise LLMConfigRuntimeUnavailableError(f"LLM runtime unreachable: {exc}") from exc

    runtime_model = _match_runtime_model_for_write(
        eff_model,
        snapshot.models,
        runtime=env_settings.llm_runtime,
    )
    if runtime_model is None:
        raise LLMConfigValidationError(
            f"Model '{eff_model}' is not installed on the active {env_settings.llm_runtime} runtime"
        )

    catalog = load_catalog()
    cat_entry, _ = match_catalog_entry(
        runtime_model.name,
        parent_model=runtime_model.parent_model,
        aliases=runtime_model.aliases,
        catalog=catalog,
    )
    if cat_entry is None and env_settings.llm_runtime == "llamacpp":
        cat_entry, _ = match_catalog_entry(eff_model, catalog=catalog)
    trained_ctx = cat_entry.trained_ctx if cat_entry is not None else runtime_model.context_length
    if trained_ctx is not None and eff_num_ctx > trained_ctx:
        raise LLMConfigValidationError(
            f"num_ctx ({eff_num_ctx}) exceeds model trained_ctx ({trained_ctx}) for '{eff_model}'"
        )
    if (
        env_settings.llm_runtime == "llamacpp"
        and snapshot.server_n_ctx is not None
        and eff_num_ctx > snapshot.server_n_ctx
    ):
        raise LLMConfigValidationError(
            f"num_ctx ({eff_num_ctx}) exceeds llama.cpp server_n_ctx ({snapshot.server_n_ctx}); "
            f"restart llama-server with -c {eff_num_ctx} -np 1"
        )

    gpu_budget_gib, gpu_budget_source = detect_gpu_budget_gib(env_settings, sysfs_root=sysfs_root)
    installed_embed_size = _find_installed_embed_size_gib(
        snapshot.models, env_settings.llm_embed_model
    )
    embed_gib, transcriber_gib = compute_coresident_vram_gib(
        env_settings,
        app_settings_snapshot,
        installed_embed_size_gib=installed_embed_size,
    )
    fit, *_ = _compute_model_fit_for_env(
        runtime_model=runtime_model,
        catalog_entry=cat_entry,
        num_ctx=eff_num_ctx,
        gpu_budget_gib=gpu_budget_gib,
        env_settings=env_settings,
        embed_gib=embed_gib,
        transcriber_gib=transcriber_gib,
        server_n_ctx=snapshot.server_n_ctx,
    )

    # Fit enforcement rules (FR-MOD-02, FR-MOD-03, MC-03-F1, 1k-Q2, 1k-Q4):
    if fit.fit_status == "does_not_fit":
        if gpu_budget_source == "env":
            raise LLMConfigValidationError(
                f"Model '{eff_model}' @ {eff_num_ctx} ctx does not fit configured GPU budget "
                f"(estimated {fit.estimated_memory_gib} GiB > {fit.gpu_budget_gib} GiB; "
                f"max_fitting_num_ctx={fit.max_fitting_num_ctx})"
            )
        if not confirm_fit:
            raise LLMConfigConfirmationRequiredError(
                f"Detected GPU budget ({fit.gpu_budget_gib} GiB from sysfs) may be inaccurate; "
                "set LLM_GPU_BUDGET_GIB in .env to enforce hard fit limits.",
                fit_status=fit.fit_status,
                gpu_budget_source=gpu_budget_source,
                estimated_memory_gib=fit.estimated_memory_gib,
                gpu_budget_gib=fit.gpu_budget_gib,
                margin_gib=fit.margin_gib,
                max_fitting_num_ctx=fit.max_fitting_num_ctx,
            )
    elif fit.fit_status in ("tight", "unknown") and not confirm_fit:
        if fit.fit_status == "tight":
            msg = (
                f"Model '{eff_model}' @ {eff_num_ctx} ctx is a tight fit "
                f"(estimated {fit.estimated_memory_gib} GiB vs {fit.gpu_budget_gib} GiB, "
                f"margin {fit.margin_gib} GiB). Pass confirm_fit=true to apply."
            )
        else:
            msg = (
                f"GPU fit is unknown for '{eff_model}' @ {eff_num_ctx} ctx "
                f"(gpu_budget_source={gpu_budget_source}). Pass confirm_fit=true to apply."
            )
        raise LLMConfigConfirmationRequiredError(
            msg,
            fit_status=fit.fit_status,
            gpu_budget_source=gpu_budget_source,
            estimated_memory_gib=fit.estimated_memory_gib,
            gpu_budget_gib=fit.gpu_budget_gib,
            margin_gib=fit.margin_gib,
            max_fitting_num_ctx=fit.max_fitting_num_ctx,
        )

    class _TargetSettingsStub:
        llm_chat_model = target_chat_model
        llm_num_ctx = target_num_ctx

    eff_cfg = resolve_effective_llm_config(
        _TargetSettingsStub(),
        env_settings,
        catalog=catalog,
        server_n_ctx=snapshot.server_n_ctx,
        model_trained_ctx=trained_ctx,
    )
    return eff_cfg, fit, gpu_budget_source, catalog


async def _auto_pause_active_ab_trial_on_config_change(
    session: AsyncSession,
    *,
    prev_eff: EffectiveLLMConfig,
    new_eff: EffectiveLLMConfig,
    catalog: CatalogFile,
    db_now: datetime,
) -> None:
    """Auto-pause any active A/B trial if effective canonical (model, num_ctx) changed (ME-02).

    Called inside Phase-2 DB tx right after updating app_settings (lock order:
    app_settings -> model_ab_trials -> jobs -> sync_state, C10).
    """
    prev_canon = canonical_model_name(prev_eff.chat_model, catalog=catalog)
    new_canon = canonical_model_name(new_eff.chat_model, catalog=catalog)
    if (prev_canon, prev_eff.num_ctx) == (new_canon, new_eff.num_ctx):
        return

    active_trial = (
        await session.execute(
            sa.select(ModelAbTrial).where(ModelAbTrial.status == "active").with_for_update()
        )
    ).scalar_one_or_none()
    if active_trial is None:
        return

    active_trial.status = "paused"
    active_trial.pause_reason = (
        f"auto_paused_config_change: active config changed to {new_canon} @ {new_eff.num_ctx}"
    )
    active_trial.updated_at = db_now
    await session.execute(
        sa.delete(Job).where(
            Job.job_type == "shadow_enrich_item",
            Job.status == "queued",
            Job.dedupe_key.like(f"shadow:{active_trial.id}:%"),
        )
    )


async def _ensure_app_settings_locked(session: AsyncSession) -> AppSettings:
    row = (
        await session.execute(sa.select(AppSettings).where(AppSettings.id == 1).with_for_update())
    ).scalar_one_or_none()
    if row is None:
        session.add(AppSettings(id=1))
        await session.flush()
        row = (
            await session.execute(
                sa.select(AppSettings).where(AppSettings.id == 1).with_for_update()
            )
        ).scalar_one()
    return row


async def apply_llm_config_change(
    session: AsyncSession,
    llm_adapter: LLMAdapter,
    env_settings: Settings,
    *,
    chat_model: str | None = None,
    set_chat_model: bool = False,
    num_ctx: int | None = None,
    set_num_ctx: bool = False,
    confirm_fit: bool = False,
    actor_type: ActorType = "api",
    device_id: uuid.UUID | None = None,
    notes: str = "",
    sysfs_root: Path | None = None,
    before_phase2_hook: Callable[[], Awaitable[None]] | None = None,
) -> LLMConfigChangeResult:
    """Validate and atomically apply a Level-2 chat_model / num_ctx update (1k §6.4, MC-01)."""
    try:
        clean_notes = sanitize_audit_notes(notes)
    except ValueError as exc:
        raise LLMConfigValidationError(str(exc)) from exc

    if set_chat_model and chat_model is not None:
        cleaned_model = chat_model.strip()
        if not cleaned_model or len(cleaned_model) > 200:
            raise LLMConfigValidationError("chat_model must be a non-empty string (<= 200 chars)")
        chat_model = cleaned_model

    if (
        set_num_ctx
        and num_ctx is not None
        and (isinstance(num_ctx, bool) or not isinstance(num_ctx, int))
    ):
        raise LLMConfigValidationError("num_ctx must be an integer")

    # Phase 1: read-only snapshot, close read tx BEFORE network I/O (C1/C6, MC-01)
    snap_row = await session.get(AppSettings, 1)
    snap_chat_model = snap_row.llm_chat_model if snap_row is not None else None
    snap_num_ctx = snap_row.llm_num_ctx if snap_row is not None else None
    snap_clustering = snap_row.clustering_enabled if snap_row is not None else True
    snap_audio = snap_row.audio_enabled if snap_row is not None else True
    prompt_inputs = await _snapshot_active_prompt_inputs(session)
    await session.rollback()

    class _SnapCoRes:
        clustering_enabled = snap_clustering
        audio_enabled = snap_audio

    target_chat_model = chat_model if set_chat_model else snap_chat_model
    target_num_ctx = num_ctx if set_num_ctx else snap_num_ctx
    is_noop = (target_chat_model, target_num_ctx) == (snap_chat_model, snap_num_ctx)

    eff_cfg, fit, gpu_budget_source, catalog = await _validate_candidate_against_runtime(
        target_chat_model=target_chat_model,
        target_num_ctx=target_num_ctx,
        app_settings_snapshot=_SnapCoRes(),
        llm_adapter=llm_adapter,
        env_settings=env_settings,
        confirm_fit=(confirm_fit or is_noop),
        sysfs_root=sysfs_root,
        prompt_inputs=prompt_inputs,
    )

    if before_phase2_hook is not None:
        await before_phase2_hook()

    # Phase 2: atomic DB tx with snapshot fencing (MC-01: app_settings -> audit -> sync_state)
    locked = await _ensure_app_settings_locked(session)
    if (locked.llm_chat_model, locked.llm_num_ctx) != (snap_chat_model, snap_num_ctx):
        await session.rollback()
        raise LLMConfigConcurrentChangeError(
            "LLM settings were modified concurrently; refresh and retry"
        )

    budgets = compute_context_scaled_budgets(
        eff_cfg.num_ctx,
        base_max_output_tokens=env_settings.llm_max_output_tokens,
    )
    if (locked.llm_chat_model, locked.llm_num_ctx) == (target_chat_model, target_num_ctx):
        await session.rollback()
        return LLMConfigChangeResult(
            changed=False,
            effective_config=eff_cfg,
            raw_chat_model=target_chat_model,
            raw_num_ctx=target_num_ctx,
            fit=fit,
            gpu_budget_source=gpu_budget_source,
            prompt_budgets=budgets,
            audit_entry=None,
        )

    prev_raw_model = locked.llm_chat_model
    prev_raw_ctx = locked.llm_num_ctx
    prev_eff = resolve_effective_llm_config(
        locked,
        env_settings,
        catalog=catalog,
        server_n_ctx=eff_cfg.server_n_ctx,
    )
    db_now = (await session.execute(sa.select(sa.func.now()))).scalar_one()

    locked.llm_chat_model = target_chat_model
    locked.llm_num_ctx = target_num_ctx
    locked.updated_at = db_now

    await _auto_pause_active_ab_trial_on_config_change(
        session,
        prev_eff=prev_eff,
        new_eff=eff_cfg,
        catalog=catalog,
        db_now=db_now,
    )

    audit_row = LlmConfigAudit(
        id=uuid.uuid4(),
        created_at=db_now,
        actor_type=actor_type,
        device_id=device_id,
        action="set",
        prev_chat_model=prev_raw_model,
        new_chat_model=target_chat_model,
        prev_num_ctx=prev_raw_ctx,
        new_num_ctx=target_num_ctx,
        prev_effective_chat_model=prev_eff.chat_model,
        new_effective_chat_model=eff_cfg.chat_model,
        prev_effective_num_ctx=prev_eff.num_ctx,
        new_effective_num_ctx=eff_cfg.num_ctx,
        fit_status=fit.fit_status,
        estimated_memory_gib=fit.estimated_memory_gib,
        gpu_budget_gib=fit.gpu_budget_gib,
        reverted_from_audit_id=None,
        notes=clean_notes,
    )
    session.add(audit_row)
    await session.flush()

    await sync_log.record(session, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")])
    await session.commit()
    await session.refresh(audit_row)
    session.expunge(audit_row)
    await session.rollback()

    # Phase 3: post-commit health cache invalidation (C6)
    llm_adapter.invalidate_health_cache()

    return LLMConfigChangeResult(
        changed=True,
        effective_config=eff_cfg,
        raw_chat_model=target_chat_model,
        raw_num_ctx=target_num_ctx,
        fit=fit,
        gpu_budget_source=gpu_budget_source,
        prompt_budgets=budgets,
        audit_entry=audit_row,
    )


async def revert_llm_config_change(
    session: AsyncSession,
    llm_adapter: LLMAdapter,
    env_settings: Settings,
    *,
    confirm_fit: bool = False,
    actor_type: ActorType = "api",
    device_id: uuid.UUID | None = None,
    sysfs_root: Path | None = None,
    before_phase2_hook: Callable[[], Awaitable[None]] | None = None,
) -> LLMConfigChangeResult:
    """Revert to (prev_chat_model, prev_num_ctx) from latest set/revert audit row (MC-10, MC-01)."""
    latest = (
        await session.execute(
            sa.select(LlmConfigAudit)
            .where(LlmConfigAudit.action.in_(("set", "revert")))
            .order_by(LlmConfigAudit.created_at.desc(), LlmConfigAudit.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is None:
        await session.rollback()
        raise LLMConfigRevertNotFoundError(
            "No previous LLM model/context change found to revert to"
        )

    latest_id = latest.id
    target_chat_model = latest.prev_chat_model
    target_num_ctx = latest.prev_num_ctx

    snap_row = await session.get(AppSettings, 1)
    snap_chat_model = snap_row.llm_chat_model if snap_row is not None else None
    snap_num_ctx = snap_row.llm_num_ctx if snap_row is not None else None
    snap_clustering = snap_row.clustering_enabled if snap_row is not None else True
    snap_audio = snap_row.audio_enabled if snap_row is not None else True
    prompt_inputs = await _snapshot_active_prompt_inputs(session)
    await session.rollback()

    class _SnapCoRes:
        clustering_enabled = snap_clustering
        audio_enabled = snap_audio

    eff_cfg, fit, gpu_budget_source, catalog = await _validate_candidate_against_runtime(
        target_chat_model=target_chat_model,
        target_num_ctx=target_num_ctx,
        app_settings_snapshot=_SnapCoRes(),
        llm_adapter=llm_adapter,
        env_settings=env_settings,
        confirm_fit=confirm_fit,
        sysfs_root=sysfs_root,
        prompt_inputs=prompt_inputs,
    )

    if before_phase2_hook is not None:
        await before_phase2_hook()

    # Phase 2: lock app_settings and verify both snapshot & latest set/revert audit ID
    locked = await _ensure_app_settings_locked(session)
    current_latest_id = (
        await session.execute(
            sa.select(LlmConfigAudit.id)
            .where(LlmConfigAudit.action.in_(("set", "revert")))
            .order_by(LlmConfigAudit.created_at.desc(), LlmConfigAudit.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if current_latest_id != latest_id or (locked.llm_chat_model, locked.llm_num_ctx) != (
        snap_chat_model,
        snap_num_ctx,
    ):
        await session.rollback()
        raise LLMConfigConcurrentChangeError(
            "LLM settings changed concurrently before revert completed; refresh and retry"
        )

    prev_raw_model = locked.llm_chat_model
    prev_raw_ctx = locked.llm_num_ctx
    prev_eff = resolve_effective_llm_config(
        locked,
        env_settings,
        catalog=catalog,
        server_n_ctx=eff_cfg.server_n_ctx,
    )
    db_now = (await session.execute(sa.select(sa.func.now()))).scalar_one()

    locked.llm_chat_model = target_chat_model
    locked.llm_num_ctx = target_num_ctx
    locked.updated_at = db_now

    await _auto_pause_active_ab_trial_on_config_change(
        session,
        prev_eff=prev_eff,
        new_eff=eff_cfg,
        catalog=catalog,
        db_now=db_now,
    )

    audit_row = LlmConfigAudit(
        id=uuid.uuid4(),
        created_at=db_now,
        actor_type=actor_type,
        device_id=device_id,
        action="revert",
        prev_chat_model=prev_raw_model,
        new_chat_model=target_chat_model,
        prev_num_ctx=prev_raw_ctx,
        new_num_ctx=target_num_ctx,
        prev_effective_chat_model=prev_eff.chat_model,
        new_effective_chat_model=eff_cfg.chat_model,
        prev_effective_num_ctx=prev_eff.num_ctx,
        new_effective_num_ctx=eff_cfg.num_ctx,
        fit_status=fit.fit_status,
        estimated_memory_gib=fit.estimated_memory_gib,
        gpu_budget_gib=fit.gpu_budget_gib,
        reverted_from_audit_id=latest_id,
        notes="",
    )
    session.add(audit_row)
    await session.flush()

    await sync_log.record(session, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")])
    await session.commit()
    await session.refresh(audit_row)
    session.expunge(audit_row)
    await session.rollback()

    llm_adapter.invalidate_health_cache()

    budgets = compute_context_scaled_budgets(
        eff_cfg.num_ctx,
        base_max_output_tokens=env_settings.llm_max_output_tokens,
    )
    return LLMConfigChangeResult(
        changed=True,
        effective_config=eff_cfg,
        raw_chat_model=target_chat_model,
        raw_num_ctx=target_num_ctx,
        fit=fit,
        gpu_budget_source=gpu_budget_source,
        prompt_budgets=budgets,
        audit_entry=audit_row,
    )


async def _compute_p50_enrich_seconds(session: AsyncSession) -> float:
    cutoff = datetime.now(UTC) - timedelta(days=7)
    p50_ms = (
        await session.execute(
            sa.select(sa.func.percentile_cont(0.5).within_group(StageMetric.duration_ms)).where(
                StageMetric.job_type == "enrich_item",
                StageMetric.status == "ok",
                StageMetric.duration_ms > 0,
                StageMetric.created_at >= cutoff,
            )
        )
    ).scalar_one_or_none()
    if p50_ms is None or float(p50_ms) <= 0.0:
        return DEFAULT_RE_ENRICH_SECONDS_PER_ITEM
    return round(max(0.5, float(p50_ms) / 1000.0), 2)


async def _resolve_re_enrich_effective_config(
    session: AsyncSession,
    env_settings: Settings,
    *,
    llm_adapter: LLMAdapter | None,
    server_n_ctx: int | None,
) -> tuple[EffectiveLLMConfig, CatalogFile]:
    """Resolve effective config for staleness checks including llama.cpp server_n_ctx (MI-06)."""
    app_settings = await session.get(AppSettings, 1)
    raw_chat_model = app_settings.llm_chat_model if app_settings is not None else None
    raw_num_ctx = app_settings.llm_num_ctx if app_settings is not None else None

    eff_server_n_ctx = server_n_ctx
    if eff_server_n_ctx is None and llm_adapter is not None:
        raw_ctx = getattr(llm_adapter, "server_n_ctx", None)
        if isinstance(raw_ctx, int):
            eff_server_n_ctx = raw_ctx
        elif (
            env_settings.llm_runtime == "llamacpp"
            and getattr(llm_adapter, "configured", False)
            and callable(getattr(llm_adapter, "list_installed_models", None))
        ):
            await session.rollback()
            try:
                snap = await llm_adapter.list_installed_models(
                    force=False,
                    allow_show_probes=False,
                    respect_refresh_cooldown=False,
                )
                eff_server_n_ctx = snap.server_n_ctx
            except Exception:  # noqa: BLE001
                eff_server_n_ctx = None

    class _AppSnap:
        llm_chat_model = raw_chat_model
        llm_num_ctx = raw_num_ctx

    catalog = load_catalog()
    eff_cfg = resolve_effective_llm_config(
        _AppSnap(),
        env_settings,
        catalog=catalog,
        server_n_ctx=eff_server_n_ctx,
    )
    return eff_cfg, catalog


async def _count_eligible_unread_items_sql(
    session: AsyncSession,
    env_settings: Settings,
    *,
    feed_id: uuid.UUID | None,
    only_stale_model: bool,
    llm_adapter: LLMAdapter | None = None,
    server_n_ctx: int | None = None,
) -> tuple[int, int, set[str], EffectiveLLMConfig, CatalogFile]:
    """Count eligible unread items via SQL GROUP BY without loading item rows (MI-04, MI-06, MI-13).

    Returns (queueable_eligible_count, already_active_stale_count, fresh_raw_models, eff_cfg,
    catalog). Items that already have an active (queued/running) enrich_item job are separated
    from queueable_eligible_count so repeated 200-item batch clicks advance through the backlog
    and converge to 0 (MI-04).
    """
    if feed_id is not None:
        feed = await session.get(Feed, feed_id)
        if feed is None:
            raise LLMFeedNotFoundError(f"Feed {feed_id} not found")

    eff_cfg, catalog = await _resolve_re_enrich_effective_config(
        session,
        env_settings,
        llm_adapter=llm_adapter,
        server_n_ctx=server_n_ctx,
    )
    cur_canonical = canonical_model_name(eff_cfg.chat_model, catalog=catalog)
    cur_ctx = eff_cfg.num_ctx
    legacy_ctx_default = env_settings.llm_num_ctx

    has_active_job_expr = sa.exists(
        sa.select(sa.literal(1))
        .select_from(Job)
        .where(
            Job.job_type == "enrich_item",
            Job.dedupe_key == sa.literal("item:") + sa.cast(Item.id, sa.String),
            Job.status.in_(("queued", "running")),
        )
    )

    stmt = (
        sa.select(
            ItemEnrichment.status,
            ItemEnrichment.model_name,
            ItemEnrichment.num_ctx,
            has_active_job_expr.label("has_active_job"),
            sa.func.count(),
        )
        .select_from(Item)
        .join(Feed, Feed.id == Item.feed_id)
        .outerjoin(
            ItemEnrichment,
            sa.and_(
                ItemEnrichment.item_id == Item.id,
                ItemEnrichment.is_current.is_(True),
            ),
        )
        .where(Item.state == "unread")
        .group_by(
            ItemEnrichment.status,
            ItemEnrichment.model_name,
            ItemEnrichment.num_ctx,
            has_active_job_expr,
        )
    )
    if feed_id is not None:
        stmt = stmt.where(Item.feed_id == feed_id)
    else:
        stmt = stmt.where(Feed.status == "active")

    grouped_rows = (await session.execute(stmt)).all()
    queueable_count = 0
    already_active_stale = 0
    fresh_raw_model_names: set[str] = set()
    for enr_status, enr_model, enr_ctx, has_active_job, group_cnt in grouped_rows:
        if only_stale_model and enr_status in ("completed", "inherited"):
            row_canonical = canonical_model_name(enr_model, catalog=catalog)
            effective_row_ctx = enr_ctx if enr_ctx is not None else legacy_ctx_default
            if row_canonical == cur_canonical and effective_row_ctx == cur_ctx:
                if isinstance(enr_model, str):
                    fresh_raw_model_names.add(enr_model)
                continue
        if has_active_job:
            already_active_stale += int(group_cnt)
        else:
            queueable_count += int(group_cnt)

    return queueable_count, already_active_stale, fresh_raw_model_names, eff_cfg, catalog


async def estimate_unread_re_enrich(
    session: AsyncSession,
    env_settings: Settings,
    *,
    feed_id: uuid.UUID | None = None,
    limit: int = 200,
    only_stale_model: bool = True,
    llm_adapter: LLMAdapter | None = None,
    server_n_ctx: int | None = None,
) -> ReEnrichEstimateResult:
    """Compute eligible unread re-enrichment count and estimated wall-clock seconds (FR-MOD-05)."""
    bounded_limit = max(1, min(500, int(limit)))
    (
        eligible_count,
        _active_cnt,
        _fresh_models,
        eff_cfg,
        _catalog,
    ) = await _count_eligible_unread_items_sql(
        session,
        env_settings,
        feed_id=feed_id,
        only_stale_model=only_stale_model,
        llm_adapter=llm_adapter,
        server_n_ctx=server_n_ctx,
    )
    per_item_s = await _compute_p50_enrich_seconds(session)
    capped = min(eligible_count, bounded_limit)
    est_seconds = int(round(capped * per_item_s))
    return ReEnrichEstimateResult(
        eligible_count=eligible_count,
        capped_count=capped,
        per_item_seconds=per_item_s,
        estimated_seconds=est_seconds,
        effective_chat_model=eff_cfg.chat_model,
        effective_num_ctx=eff_cfg.num_ctx,
    )


async def enqueue_unread_re_enrich(
    session: AsyncSession,
    env_settings: Settings,
    *,
    feed_id: uuid.UUID | None = None,
    limit: int = 200,
    only_stale_model: bool = True,
    llm_adapter: LLMAdapter | None = None,
    server_n_ctx: int | None = None,
) -> ReEnrichEnqueueResult:
    """Explicitly enqueue priority-90 unread re-enrichment jobs in bounded chunks (FR-MOD-05)."""
    bounded_limit = max(1, min(500, int(limit)))
    (
        queueable_count,
        pre_active_count,
        fresh_raw_models,
        eff_cfg,
        _catalog,
    ) = await _count_eligible_unread_items_sql(
        session,
        env_settings,
        feed_id=feed_id,
        only_stale_model=only_stale_model,
        llm_adapter=llm_adapter,
        server_n_ctx=server_n_ctx,
    )
    per_item_s = await _compute_p50_enrich_seconds(session)

    # Fetch at most bounded_limit eligible items that do not yet have an active enrich_item job
    # so repeated batch clicks advance cleanly through large backlogs (MI-04, MI-13, L3).
    has_active_job_expr = sa.exists(
        sa.select(sa.literal(1))
        .select_from(Job)
        .where(
            Job.job_type == "enrich_item",
            Job.dedupe_key == sa.literal("item:") + sa.cast(Item.id, sa.String),
            Job.status.in_(("queued", "running")),
        )
    )
    stmt = (
        sa.select(Item.id, Item.feed_id)
        .join(Feed, Feed.id == Item.feed_id)
        .outerjoin(
            ItemEnrichment,
            sa.and_(
                ItemEnrichment.item_id == Item.id,
                ItemEnrichment.is_current.is_(True),
            ),
        )
        .where(Item.state == "unread", sa.not_(has_active_job_expr))
        .order_by(Item.fetched_at.desc(), Item.id.desc())
        .limit(bounded_limit)
    )
    if feed_id is not None:
        stmt = stmt.where(Item.feed_id == feed_id)
    else:
        stmt = stmt.where(Feed.status == "active")
    if only_stale_model and fresh_raw_models:
        is_fresh_expr = sa.and_(
            ItemEnrichment.status.in_(("completed", "inherited")),
            ItemEnrichment.model_name.in_(sorted(fresh_raw_models)),
            sa.func.coalesce(ItemEnrichment.num_ctx, env_settings.llm_num_ctx) == eff_cfg.num_ctx,
        )
        # NULL-safe exclusion (MI-04-F1): rows with NULL status or NULL model_name are stale
        # and must not be dropped when `NOT (status IN ... AND model_name IN ...)` yields NULL.
        stmt = stmt.where(
            sa.or_(
                ItemEnrichment.id.is_(None),
                ItemEnrichment.status.is_(None),
                ItemEnrichment.model_name.is_(None),
                sa.not_(is_fresh_expr),
            )
        )

    selected = [(row[0], row[1]) for row in (await session.execute(stmt)).all()]

    enqueued = 0
    already_active = pre_active_count
    for start in range(0, len(selected), RE_ENRICH_CHUNK_SIZE):
        chunk = selected[start : start + RE_ENRICH_CHUNK_SIZE]
        for item_id, item_feed_id in chunk:
            res = await enqueue_job(
                session,
                job_type="enrich_item",
                dedupe_key=f"item:{item_id}",
                feed_id=item_feed_id,
                item_id=item_id,
                priority=90,
                max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                payload={"is_backfill": True, "skip_inheritance": True},
                bump_existing=False,
            )
            if res is not None:
                enqueued += 1
            else:
                already_active += 1
        await session.flush()

    await session.commit()
    return ReEnrichEnqueueResult(
        eligible_count=queueable_count + pre_active_count,
        enqueued_count=enqueued,
        already_active_count=already_active,
        estimated_seconds=int(round(enqueued * per_item_s)),
    )
