"""Online LLM model discovery, config management, revert & unread re-enrich routes (1k §9.1)."""

from __future__ import annotations

import uuid
from typing import NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session, get_llm_adapter
from smartrss.api.schemas import (
    DiscoveredModelDTO,
    EffectiveLLMConfigEntryDTO,
    EffectiveLLMConfigSummaryDTO,
    FitBreakdownDTO,
    LlmConfigAuditEntryDTO,
    LLMConfigPatchRequest,
    LLMConfigResponse,
    LLMConfigRevertRequest,
    LLMConfigUpdateResponse,
    LLMModelsResponse,
    ModelFitEstimateDTO,
    PromptTokenBudgetsDTO,
    PublicReferenceDTO,
    ReEnrichBulkResponse,
    ReEnrichEstimateResponse,
    ReEnrichUnreadRequest,
    RevertTargetDTO,
    TierPresetDTO,
)
from smartrss.db.models import Device
from smartrss.domain.llm_catalog import ModelFitEstimate
from smartrss.domain.llm_config import EffectiveLLMConfig
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.config_service import (
    LLMConfigConcurrentChangeError,
    LLMConfigConfirmationRequiredError,
    LLMConfigRevertNotFoundError,
    LLMConfigRuntimeUnavailableError,
    LLMConfigValidationError,
    LLMFeedNotFoundError,
    apply_llm_config_change,
    discover_models,
    enqueue_unread_re_enrich,
    estimate_unread_re_enrich,
    get_llm_config_state,
    revert_llm_config_change,
)

router = APIRouter(prefix="/api/v1/llm", tags=["llm"])


def _fit_to_dto(fit: ModelFitEstimate) -> ModelFitEstimateDTO:
    return ModelFitEstimateDTO(
        estimated_memory_gib=fit.estimated_memory_gib,
        gpu_budget_gib=fit.gpu_budget_gib,
        margin_gib=fit.margin_gib,
        fit_status=fit.fit_status,
        max_fitting_num_ctx=fit.max_fitting_num_ctx,
        effective_max_num_ctx=fit.effective_max_num_ctx,
        limiting_factor=fit.limiting_factor,
        breakdown=(
            FitBreakdownDTO(
                weights_gib=fit.breakdown.weights_gib,
                kv_gib=fit.breakdown.kv_gib,
                compute_overhead_gib=fit.breakdown.compute_overhead_gib,
                embed_gib=fit.breakdown.embed_gib,
                transcriber_gib=fit.breakdown.transcriber_gib,
                headroom_gib=fit.breakdown.headroom_gib,
                kv_ctx_used=fit.breakdown.kv_ctx_used,
            )
            if fit.breakdown is not None
            else None
        ),
    )


def _eff_cfg_to_dto(eff: EffectiveLLMConfig) -> EffectiveLLMConfigSummaryDTO:
    return EffectiveLLMConfigSummaryDTO(
        chat_model=eff.chat_model,
        chat_model_source=eff.chat_model_source,
        num_ctx=eff.num_ctx,
        num_ctx_source=eff.num_ctx_source,
        requested_num_ctx=eff.requested_num_ctx,
        max_num_ctx_ceiling=eff.max_num_ctx_ceiling,
        trained_ctx=eff.trained_ctx,
        server_n_ctx=eff.server_n_ctx,
        thinking_mode=eff.thinking_mode,
        warnings=list(eff.warnings),
    )


def _raise_http_for_config_error(exc: Exception) -> NoReturn:
    if isinstance(exc, LLMConfigRuntimeUnavailableError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "runtime_unavailable", "message": str(exc)},
        ) from exc
    if isinstance(exc, LLMConfigValidationError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "validation_error", "message": str(exc)},
        ) from exc
    if isinstance(exc, LLMConfigConfirmationRequiredError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "confirmation_required",
                "message": str(exc),
                "fit_status": exc.fit_status,
                "gpu_budget_source": exc.gpu_budget_source,
                "estimated_memory_gib": exc.estimated_memory_gib,
                "gpu_budget_gib": exc.gpu_budget_gib,
                "margin_gib": exc.margin_gib,
                "max_fitting_num_ctx": exc.max_fitting_num_ctx,
            },
        ) from exc
    if isinstance(exc, LLMConfigConcurrentChangeError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "config_changed", "message": str(exc)},
        ) from exc
    if isinstance(exc, LLMConfigRevertNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "revert_not_found", "message": str(exc)},
        ) from exc
    if isinstance(exc, LLMFeedNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "feed_not_found", "message": str(exc)},
        ) from exc
    raise exc


@router.get("/models", response_model=LLMModelsResponse)
async def list_llm_models(
    request: Request,
    include_catalog: bool = Query(default=False),
    num_ctx: int | None = Query(default=None),
    refresh: bool = Query(default=False),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    llm_adapter: LLMAdapter = Depends(get_llm_adapter),
) -> LLMModelsResponse:
    """List installed chat models with GPU fit estimates and tier preset (FR-MOD-02)."""
    cfg = request.app.state.settings
    try:
        payload = await discover_models(
            session,
            llm_adapter,
            cfg,
            include_catalog=include_catalog,
            num_ctx=num_ctx,
            refresh=refresh,
            collapse_ctx_variants=True,
        )
    except LLMConfigValidationError as exc:
        _raise_http_for_config_error(exc)

    return LLMModelsResponse(
        runtime=payload.runtime,
        runtime_status=payload.runtime_status,
        runtime_error=payload.runtime_error,
        checked_at=payload.checked_at,
        server_n_ctx=payload.server_n_ctx,
        eval_num_ctx=payload.eval_num_ctx,
        gpu_budget_gib=payload.gpu_budget_gib,
        gpu_budget_source=payload.gpu_budget_source,
        gpu_tier_gib=payload.gpu_tier_gib,
        kv_cache_type=payload.kv_cache_type,
        embed_gib=payload.embed_gib,
        transcriber_gib=payload.transcriber_gib,
        recommended_preset=(
            TierPresetDTO.model_validate(payload.recommended_preset)
            if payload.recommended_preset is not None
            else None
        ),
        recommended_preset_installed=payload.recommended_preset_installed,
        effective_config=_eff_cfg_to_dto(payload.effective_config),
        collapsed_variants_count=payload.collapsed_variants_count,
        models=[
            DiscoveredModelDTO(
                name=m.name,
                installed=m.installed,
                is_active=m.is_active,
                is_variant_alias=m.is_variant_alias,
                catalog_name=m.catalog_name,
                family=m.family,
                status=m.status,
                thinking_mode=m.thinking_mode,
                size_gib=m.size_gib,
                kv_mib_per_1k=m.kv_mib_per_1k,
                kv_estimated=m.kv_estimated,
                trained_ctx=m.trained_ctx,
                recommended_for_tiers=list(m.recommended_for_tiers),
                eval_report=m.eval_report,
                public_links=[PublicReferenceDTO.model_validate(lk) for lk in m.public_links],
                notes=m.notes,
                fit=_fit_to_dto(m.fit),
            )
            for m in payload.models
        ],
    )


@router.get("/config", response_model=LLMConfigResponse)
async def get_llm_config(
    request: Request,
    audit_limit: int = Query(default=20, ge=1, le=50),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    llm_adapter: LLMAdapter = Depends(get_llm_adapter),
) -> LLMConfigResponse:
    """Return effective Level-1 + Level-2 LLM config, scaled budgets, revert target & audit log."""
    cfg = request.app.state.settings
    state = await get_llm_config_state(
        session,
        llm_adapter,
        cfg,
        audit_limit=audit_limit,
    )
    return LLMConfigResponse(
        runtime=state.runtime,
        effective_config=_eff_cfg_to_dto(state.effective_config),
        raw_chat_model=state.raw_chat_model,
        raw_num_ctx=state.raw_num_ctx,
        entries=[EffectiveLLMConfigEntryDTO.model_validate(e.to_dict()) for e in state.entries],
        prompt_budgets=PromptTokenBudgetsDTO.model_validate(state.prompt_budgets),
        gpu_budget_gib=state.gpu_budget_gib,
        gpu_budget_source=state.gpu_budget_source,
        gpu_tier_gib=state.gpu_tier_gib,
        fit=_fit_to_dto(state.fit) if state.fit is not None else None,
        can_revert=state.can_revert,
        revert_target=(
            RevertTargetDTO.model_validate(state.revert_target)
            if state.revert_target is not None
            else None
        ),
        recent_audit=[LlmConfigAuditEntryDTO.model_validate(a) for a in state.recent_audit],
    )


@router.patch("/config", response_model=LLMConfigUpdateResponse)
async def patch_llm_config(
    body: LLMConfigPatchRequest,
    request: Request,
    device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    llm_adapter: LLMAdapter = Depends(get_llm_adapter),
) -> LLMConfigUpdateResponse:
    """Validate and update Level-2 chat_model and/or num_ctx (FR-MOD-03, NFR-SEC-06)."""
    set_chat_model = "chat_model" in body.model_fields_set
    set_num_ctx = "num_ctx" in body.model_fields_set
    if not set_chat_model and not set_num_ctx:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "validation_error",
                "message": "Provide at least one of chat_model or num_ctx",
            },
        )
    cfg = request.app.state.settings
    try:
        res = await apply_llm_config_change(
            session,
            llm_adapter,
            cfg,
            chat_model=body.chat_model,
            set_chat_model=set_chat_model,
            num_ctx=body.num_ctx,
            set_num_ctx=set_num_ctx,
            confirm_fit=body.confirm_fit,
            actor_type="api",
            device_id=device.id,
            notes=body.notes,
        )
    except Exception as exc:
        _raise_http_for_config_error(exc)

    return LLMConfigUpdateResponse(
        changed=res.changed,
        effective_config=_eff_cfg_to_dto(res.effective_config),
        raw_chat_model=res.raw_chat_model,
        raw_num_ctx=res.raw_num_ctx,
        fit=_fit_to_dto(res.fit),
        gpu_budget_source=res.gpu_budget_source,
        prompt_budgets=PromptTokenBudgetsDTO.model_validate(res.prompt_budgets),
        audit_entry=(
            LlmConfigAuditEntryDTO.model_validate(res.audit_entry)
            if res.audit_entry is not None
            else None
        ),
    )


@router.post("/config/revert", response_model=LLMConfigUpdateResponse)
async def revert_llm_config(
    body: LLMConfigRevertRequest | None = None,
    *,
    request: Request,
    device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    llm_adapter: LLMAdapter = Depends(get_llm_adapter),
) -> LLMConfigUpdateResponse:
    """One-action rollback to previous (chat_model, num_ctx) from latest set/revert audit row."""
    cfg = request.app.state.settings
    req_body = body or LLMConfigRevertRequest()
    try:
        res = await revert_llm_config_change(
            session,
            llm_adapter,
            cfg,
            confirm_fit=req_body.confirm_fit,
            actor_type="api",
            device_id=device.id,
        )
    except Exception as exc:
        _raise_http_for_config_error(exc)

    return LLMConfigUpdateResponse(
        changed=res.changed,
        effective_config=_eff_cfg_to_dto(res.effective_config),
        raw_chat_model=res.raw_chat_model,
        raw_num_ctx=res.raw_num_ctx,
        fit=_fit_to_dto(res.fit),
        gpu_budget_source=res.gpu_budget_source,
        prompt_budgets=PromptTokenBudgetsDTO.model_validate(res.prompt_budgets),
        audit_entry=(
            LlmConfigAuditEntryDTO.model_validate(res.audit_entry)
            if res.audit_entry is not None
            else None
        ),
    )


@router.get("/re-enrich-estimate", response_model=ReEnrichEstimateResponse)
async def get_re_enrich_estimate(
    request: Request,
    feed_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
    only_stale_model: bool = Query(default=True),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ReEnrichEstimateResponse:
    """Estimate eligible unread item count & runtime for optional post-change re-enrichment."""
    cfg = request.app.state.settings
    llm_adapter = request.app.state.llm_adapter
    try:
        res = await estimate_unread_re_enrich(
            session,
            cfg,
            feed_id=feed_id,
            limit=limit,
            only_stale_model=only_stale_model,
            llm_adapter=llm_adapter,
        )
    except Exception as exc:
        _raise_http_for_config_error(exc)

    return ReEnrichEstimateResponse(
        eligible_count=res.eligible_count,
        capped_count=res.capped_count,
        per_item_seconds=res.per_item_seconds,
        estimated_seconds=res.estimated_seconds,
        effective_chat_model=res.effective_chat_model,
        effective_num_ctx=res.effective_num_ctx,
    )


@router.post("/re-enrich-unread", response_model=ReEnrichBulkResponse)
async def post_re_enrich_unread(
    body: ReEnrichUnreadRequest,
    request: Request,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ReEnrichBulkResponse:
    """Explicitly enqueue priority-90 unread re-enrichment (never automatic; FR-MOD-05)."""
    cfg = request.app.state.settings
    llm_adapter = request.app.state.llm_adapter
    try:
        res = await enqueue_unread_re_enrich(
            session,
            cfg,
            feed_id=body.feed_id,
            limit=body.limit,
            only_stale_model=body.only_stale_model,
            llm_adapter=llm_adapter,
        )
    except Exception as exc:
        _raise_http_for_config_error(exc)

    return ReEnrichBulkResponse(
        eligible_count=res.eligible_count,
        enqueued_count=res.enqueued_count,
        already_active_count=res.already_active_count,
        estimated_seconds=res.estimated_seconds,
    )
