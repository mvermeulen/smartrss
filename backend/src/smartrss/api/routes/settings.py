"""Online settings endpoints: GET / PATCH /api/v1/settings (1b + 1d §7.3, Q-7)."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session, get_llm_adapter
from smartrss.api.schemas import (
    AppSettingsResponse,
    AppSettingsUpdateRequest,
    EffectiveAudioConfigEntryDTO,
    LLMUnloadResponse,
)
from smartrss.db.models import AppSettings, Device, PromptConfig
from smartrss.db.sync_log import APP_SETTINGS_ENTITY_ID, SyncEvent, sync_log
from smartrss.domain.audio_config import (
    LEVEL2_SPECS_BY_KEY,
    AudioConfigValidationError,
    build_effective_audio_config,
    validate_level2_audio_setting,
)
from smartrss.llm.adapter import LLMAdapter

router = APIRouter(prefix="/api/v1/settings", tags=["settings"])

_PATCHABLE_FIELDS: tuple[str, ...] = (
    "default_expiration_days",
    "backfill_cap",
    "default_poll_interval_minutes",
    "llm_paused",
    "llm_quiet_hours_enabled",
    "llm_quiet_hours_start",
    "llm_quiet_hours_end",
    "enrichment_schedule_mode",
    "enrichment_cron_expression",
    "enrichment_window_minutes",
    "enrichment_timezone",
    "clustering_enabled",
    "cluster_window_hours",
    "cluster_max_span_hours",
    "cluster_borderline_llm_enabled",
    "cluster_model_thresholds",
    "research_enabled",
    "research_auto_heuristic_enabled",
    "research_max_sources_per_item",
    "research_max_pdf_mb",
    "research_max_html_mb",
    "research_max_pdf_pages",
    "research_max_hops_cap",
    "research_timeout_seconds",
    "calibration_enabled",
    "calibration_max_examples",
    "digest_highlight_tier",
    "digest_coverage_model_thresholds",
    *tuple(LEVEL2_SPECS_BY_KEY.keys()),
)


def _settings_response_with_audio_config(
    row: AppSettings,
    request: Request,
) -> AppSettingsResponse:
    resp = AppSettingsResponse.model_validate(row)
    entries, _warnings = build_effective_audio_config(row, request.app.state.settings)
    resp.effective_audio_config = [EffectiveAudioConfigEntryDTO.model_validate(e) for e in entries]
    return resp


@router.get("", response_model=AppSettingsResponse)
async def get_app_settings(
    request: Request,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> AppSettingsResponse:
    row = await session.get(AppSettings, 1)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="app_settings singleton row is missing",
        )
    return _settings_response_with_audio_config(row, request)


@router.patch("", response_model=AppSettingsResponse)
async def update_app_settings(
    body: AppSettingsUpdateRequest,
    request: Request,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    llm_adapter: LLMAdapter = Depends(get_llm_adapter),
) -> AppSettingsResponse:
    row = (
        await session.execute(sa.select(AppSettings).where(AppSettings.id == 1).with_for_update())
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="app_settings singleton row is missing",
        )

    cfg = request.app.state.settings
    was_paused = row.llm_paused
    changed = False
    for field_name in _PATCHABLE_FIELDS:
        if field_name in body.model_fields_set:
            new_val = getattr(body, field_name)
            if new_val is None:
                continue
            if field_name in LEVEL2_SPECS_BY_KEY:
                try:
                    new_val = validate_level2_audio_setting(field_name, new_val, cfg)
                except AudioConfigValidationError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=str(exc),
                    ) from exc
            if getattr(row, field_name) != new_val:
                setattr(row, field_name, new_val)
                changed = True

    paused_now = (not was_paused) and row.llm_paused
    models_to_unload: list[str | None] = []
    if paused_now:
        models_to_unload.append(cfg.llm_chat_model)
        prompt_overrides = (
            (
                await session.execute(
                    sa.select(PromptConfig.model_override).where(
                        PromptConfig.is_active.is_(True),
                        PromptConfig.model_override.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        models_to_unload.extend(prompt_overrides)

    if changed:
        db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        row.updated_at = db_now
        await session.flush()
        await sync_log.record(
            session, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")]
        )
        await session.commit()

    resp = _settings_response_with_audio_config(row, request)

    # Q-7, C6: Post-commit best-effort Ollama keep_alive=0 unload (chat + embed) outside tx
    if paused_now:
        try:
            chat_unload = await llm_adapter.unload_models(models_to_unload)
            embed_unload = await llm_adapter.unload_embed_model()
            combined_unloaded = list(
                dict.fromkeys([*chat_unload.unloaded_models, *embed_unload.unloaded_models])
            )
            combined_errors = {**chat_unload.errors, **embed_unload.errors}
            resp.llm_unload = LLMUnloadResponse(
                attempted=chat_unload.attempted or embed_unload.attempted,
                unloaded_models=combined_unloaded,
                errors=combined_errors,
            )
        except Exception as exc:
            resp.llm_unload = LLMUnloadResponse(
                attempted=True,
                unloaded_models=[],
                errors={"*": f"{type(exc).__name__}: {exc}"},
            )

    return resp
