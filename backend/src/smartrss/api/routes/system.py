"""System health, pipeline metrics, and dead-letter job management endpoints (§10.1, 1d §7.3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from smartrss.api.deps import (
    get_current_device,
    get_db_session,
    get_engine,
    get_llm_adapter,
    get_transcriber_adapter,
)
from smartrss.api.schemas import (
    AudioBacklogHealthDTO,
    AudioCacheHealthDTO,
    AudioHealthResponse,
    DeadLetterJobResponse,
    DeadLetterListResponse,
    EffectiveAudioConfigEntryDTO,
    EffectiveLLMConfigEntryDTO,
    EmbeddingHealthResponse,
    LLMHealthResponse,
    PipelineRunResponse,
    SystemHealthResponse,
)
from smartrss.audio.cache import get_audio_cache_stats
from smartrss.audio.transcriber import TranscriberAdapter
from smartrss.db.engine import check_db_health
from smartrss.db.models import (
    AppSettings,
    Device,
    Item,
    ItemEmbedding,
    Job,
    PipelineRun,
    SyncState,
)
from smartrss.domain.audio_config import build_effective_audio_config
from smartrss.domain.llm_catalog import (
    DEFAULT_UNKNOWN_KV_MIB_PER_1K,
    compute_coresident_vram_gib,
    estimate_model_fit,
    load_catalog,
    match_catalog_entry,
)
from smartrss.domain.llm_config import (
    build_effective_llm_config_entries,
    detect_gpu_budget_gib,
    resolve_effective_llm_config,
)
from smartrss.jobs.metrics import query_metrics_summary
from smartrss.jobs.queue import (
    ActiveJobCollisionError,
    dismiss_dead_letter_job,
    retry_dead_letter_job,
)
from smartrss.llm.adapter import LLMAdapter

router = APIRouter(prefix="/api/v1/system", tags=["system"])


@router.get("/health", response_model=SystemHealthResponse)
async def system_health(
    request: Request,
    _device: Device = Depends(get_current_device),
    engine: AsyncEngine = Depends(get_engine),
    session: AsyncSession = Depends(get_db_session),
    llm_adapter: LLMAdapter = Depends(get_llm_adapter),
    transcriber_adapter: TranscriberAdapter = Depends(get_transcriber_adapter),
) -> SystemHealthResponse:
    """Strictly read-only system health combining DB state + cached LLM probe (W-01-F2, C6)."""
    db_ok = await check_db_health(engine)
    sync_state = await session.get(SyncState, 1)
    assert sync_state is not None
    settings_row = await session.get(AppSettings, 1)

    q_rows = (
        await session.execute(
            sa.select(Job.job_type, Job.status, sa.func.count()).group_by(Job.job_type, Job.status)
        )
    ).all()
    queue_counts: dict[str, dict[str, int]] = {}
    dead_letter_count = 0
    for job_type, job_status, cnt in q_rows:
        queue_counts.setdefault(job_type, {})[job_status] = int(cnt)
        if job_status == "failed":
            dead_letter_count += int(cnt)

    recent_runs = (
        (
            await session.execute(
                sa.select(PipelineRun).order_by(PipelineRun.started_at.desc()).limit(10)
            )
        )
        .scalars()
        .all()
    )
    adapter_settings = getattr(llm_adapter, "settings", None) or request.app.state.settings
    eff_llm_cfg = resolve_effective_llm_config(
        settings_row,
        adapter_settings,
        server_n_ctx=getattr(llm_adapter, "server_n_ctx", None),
    )
    effective_model = eff_llm_cfg.chat_model
    embed_model_name = (
        adapter_settings.llm_embed_model.strip() if adapter_settings is not None else ""
    )
    embed_is_configured = (
        bool(adapter_settings.embed_configured) if adapter_settings is not None else False
    )

    embed_dimensions: int | None = None
    if embed_model_name:
        dim_row = (
            await session.execute(
                sa.select(ItemEmbedding.dimensions)
                .where(ItemEmbedding.model_name == embed_model_name)
                .order_by(ItemEmbedding.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if dim_row is not None:
            embed_dimensions = int(dim_row)

    # Pass-2 note + X-11: exclude pending reasons and stale outage markers when embeddings disabled
    clustering_enabled = bool(settings_row.clustering_enabled) if settings_row is not None else True
    embed_active = embed_is_configured and clustering_enabled
    counted_reasons: list[str] = []
    if embed_active:
        counted_reasons.append("embed_outage")
        if llm_adapter.configured:
            counted_reasons.append("chat_outage")
    if counted_reasons:
        semantic_pending_count = int(
            (
                await session.execute(
                    sa.select(sa.func.count())
                    .select_from(Item)
                    .where(Item.semantic_pending_reason.in_(counted_reasons))
                )
            ).scalar_one()
        )
    else:
        semantic_pending_count = 0

    # Materialize DB-derived fields and end read-only tx BEFORE outbound LLM/audio probes (H-05, C6)
    cfg = request.app.state.settings
    instance_epoch = sync_state.instance_epoch
    current_seq = sync_state.current_seq
    unavailable_since = settings_row.llm_unavailable_since if settings_row is not None else None
    worker_err = settings_row.llm_last_error if settings_row is not None else None
    embed_unavailable_since = (
        settings_row.embed_unavailable_since
        if (embed_active and settings_row is not None)
        else None
    )
    embed_worker_err = (
        settings_row.embed_last_error if (embed_active and settings_row is not None) else None
    )
    audio_enabled = bool(settings_row.audio_enabled) if settings_row is not None else True
    audio_vad_enabled = bool(settings_row.audio_vad_enabled) if settings_row is not None else True
    transcriber_unavailable_since = (
        settings_row.transcriber_unavailable_since
        if (audio_enabled and settings_row is not None)
        else None
    )
    transcriber_worker_err = (
        settings_row.transcriber_last_error
        if (audio_enabled and settings_row is not None)
        else None
    )
    audio_cache_stats = await get_audio_cache_stats(
        session,
        env_settings=cfg,
        app_settings=settings_row,
    )
    effective_audio_entries, audio_config_warnings = build_effective_audio_config(settings_row, cfg)
    fetch_q = queue_counts.get("fetch_audio", {})
    transcribe_q = queue_counts.get("transcribe_audio", {})
    audio_backlog = AudioBacklogHealthDTO(
        fetch_queued=int(fetch_q.get("queued", 0)),
        fetch_running=int(fetch_q.get("running", 0)),
        transcribe_queued=int(transcribe_q.get("queued", 0)),
        transcribe_running=int(transcribe_q.get("running", 0)),
    )
    recent_run_dtos = [PipelineRunResponse.model_validate(r) for r in recent_runs]
    llm_chat_model_raw = settings_row.llm_chat_model if settings_row is not None else None
    llm_num_ctx_raw = settings_row.llm_num_ctx if settings_row is not None else None
    embed_gib, transcriber_gib = compute_coresident_vram_gib(adapter_settings, settings_row)
    await session.rollback()

    llm_probe = await llm_adapter.check_llm_health(
        force=False,
        model=effective_model,
        num_ctx=eff_llm_cfg.num_ctx,
    )
    embed_probe = await llm_adapter.check_embed_health(force=False)

    # Re-resolve with discovered server_n_ctx from llm_probe so warnings & clamping are exact
    class _AppLLMSettingsSnap:
        llm_chat_model = llm_chat_model_raw
        llm_num_ctx = llm_num_ctx_raw

    catalog = load_catalog()
    eff_llm_cfg = resolve_effective_llm_config(
        _AppLLMSettingsSnap(),
        adapter_settings,
        catalog=catalog,
        server_n_ctx=llm_probe.server_n_ctx,
    )
    gpu_budget_gib, gpu_budget_source = detect_gpu_budget_gib(adapter_settings)
    cat_entry, _ = match_catalog_entry(eff_llm_cfg.chat_model, catalog=catalog)
    llm_fit = estimate_model_fit(
        size_gib=cat_entry.size_gib if cat_entry is not None else None,
        kv_mib_per_1k=(
            cat_entry.kv_mib_per_1k if cat_entry is not None else DEFAULT_UNKNOWN_KV_MIB_PER_1K
        ),
        trained_ctx=(
            cat_entry.trained_ctx if cat_entry is not None else adapter_settings.llm_max_num_ctx
        ),
        num_ctx=eff_llm_cfg.num_ctx,
        gpu_budget_gib=gpu_budget_gib,
        kv_cache_type=adapter_settings.llm_kv_cache_type,
        embed_gib=embed_gib,
        transcriber_gib=transcriber_gib,
        max_num_ctx_ceiling=adapter_settings.llm_max_num_ctx,
        server_n_ctx=llm_probe.server_n_ctx if adapter_settings.llm_runtime == "llamacpp" else None,
        runtime=adapter_settings.llm_runtime,
    )
    effective_llm_entries = [
        EffectiveLLMConfigEntryDTO.model_validate(e.to_dict())
        for e in build_effective_llm_config_entries(
            eff_llm_cfg,
            adapter_settings,
            gpu_budget_gib=gpu_budget_gib,
        )
    ]
    llm_warnings = list(dict.fromkeys([*llm_probe.warnings, *eff_llm_cfg.warnings]))
    if gpu_budget_source == "unconfigured":
        llm_warnings.append(
            "GPU memory budget is unconfigured (no LLM_GPU_BUDGET_GIB and no sysfs VRAM detected); "
            "fit checks report unknown until configured in .env."
        )
    breaker_open = unavailable_since is not None
    combined_error = llm_probe.error or worker_err
    embed_breaker_open = embed_active and embed_unavailable_since is not None
    embed_combined_error = embed_probe.error or embed_worker_err

    audio_warnings = list(audio_config_warnings)
    if audio_cache_stats.below_floor:
        audio_warnings.append(
            f"Audio cache free disk space ({audio_cache_stats.free_bytes} B) is below floor "
            f"({audio_cache_stats.floor_bytes} B)"
        )
    if audio_cache_stats.starred_exceeds_cap:
        audio_warnings.append(
            "Starred cached audio exceeds audio_cache_max_gb; starred files are preserved"
        )
    if audio_enabled:
        t_probe = await transcriber_adapter.check_health(force=False)
        audio_status: Literal["ok", "loading", "unconfigured", "disabled", "unreachable"] = (
            t_probe.status
        )
        audio_checked_at = t_probe.checked_at
        audio_error = t_probe.error or transcriber_worker_err
        audio_engine = t_probe.engine
        audio_model = t_probe.model
        audio_build = t_probe.engine_build or None
        audio_vad_available = t_probe.vad_available
        audio_configured = t_probe.configured
        audio_breaker_open = transcriber_unavailable_since is not None
    else:
        audio_status = "disabled"
        audio_checked_at = datetime.now(UTC)
        audio_error = None
        audio_engine = cfg.transcriber_engine
        audio_model = cfg.transcriber_model
        audio_build = cfg.transcriber_build or None
        audio_vad_available = cfg.transcriber_vad_available
        audio_configured = cfg.transcriber_configured
        audio_breaker_open = False

    return SystemHealthResponse(
        db="ok" if db_ok else "error",
        instance_epoch=instance_epoch,
        current_seq=current_seq,
        queue_counts=queue_counts,
        dead_letter_count=dead_letter_count,
        recent_runs=recent_run_dtos,
        llm=LLMHealthResponse(
            configured=llm_probe.configured,
            runtime=llm_probe.runtime,
            model_name=llm_probe.model_name,
            status=llm_probe.status,
            available_models_count=llm_probe.available_models_count,
            server_n_ctx=llm_probe.server_n_ctx,
            effective_num_ctx=eff_llm_cfg.num_ctx,
            chat_model_source=eff_llm_cfg.chat_model_source,
            num_ctx_source=eff_llm_cfg.num_ctx_source,
            gpu_budget_gib=gpu_budget_gib,
            gpu_budget_source=gpu_budget_source,
            fit_status=llm_fit.fit_status,
            estimated_memory_gib=llm_fit.estimated_memory_gib,
            effective_llm_config=effective_llm_entries,
            unavailable_since=unavailable_since,
            breaker_open=breaker_open,
            checked_at=llm_probe.checked_at,
            error=combined_error,
            warnings=llm_warnings,
        ),
        embedding=EmbeddingHealthResponse(
            configured=embed_probe.configured,
            enabled=embed_probe.enabled,
            runtime=embed_probe.runtime,
            model_name=embed_probe.model_name,
            status=embed_probe.status,
            dimensions=embed_dimensions,
            semantic_pending_count=semantic_pending_count,
            unavailable_since=embed_unavailable_since,
            breaker_open=embed_breaker_open,
            checked_at=embed_probe.checked_at,
            error=embed_combined_error,
            warnings=embed_probe.warnings,
        ),
        audio=AudioHealthResponse(
            enabled=audio_enabled,
            configured=audio_configured,
            runtime=cfg.transcriber_runtime,
            engine=audio_engine,
            model=audio_model,
            engine_build=audio_build,
            vad_enabled=audio_vad_enabled,
            vad_available=audio_vad_available,
            status=audio_status,
            breaker_open=audio_breaker_open,
            unavailable_since=transcriber_unavailable_since,
            checked_at=audio_checked_at,
            error=audio_error,
            warnings=audio_warnings,
            cache=AudioCacheHealthDTO.model_validate(audio_cache_stats),
            backlog=audio_backlog,
            effective_config=[
                EffectiveAudioConfigEntryDTO.model_validate(e) for e in effective_audio_entries
            ],
        ),
    )


@router.get("/metrics")
async def system_metrics(
    window: Literal["24h", "7d", "30d"] = Query(default="24h"),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    return await query_metrics_summary(session, window=window)


@router.get("/jobs/dead-letter", response_model=DeadLetterListResponse)
async def list_dead_letter(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> DeadLetterListResponse:
    total = (
        await session.execute(
            sa.select(sa.func.count()).select_from(Job).where(Job.status == "failed")
        )
    ).scalar_one()

    rows = (
        (
            await session.execute(
                sa.select(Job)
                .where(Job.status == "failed")
                .order_by(Job.finished_at.desc().nullslast(), Job.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    return DeadLetterListResponse(
        jobs=[DeadLetterJobResponse.model_validate(r) for r in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


@router.post("/jobs/{job_id}/retry", response_model=DeadLetterJobResponse)
async def retry_dead_letter(
    job_id: int,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> DeadLetterJobResponse:
    try:
        job = await retry_dead_letter_job(session, job_id)
    except ActiveJobCollisionError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(exc),
                "active_job_id": exc.active_job_id,
            },
        ) from exc

    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dead-letter job not found",
        )

    await session.commit()
    return DeadLetterJobResponse.model_validate(job)


@router.post("/jobs/{job_id}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_dead_letter(
    job_id: int,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    deleted = await dismiss_dead_letter_job(session, job_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dead-letter job not found",
        )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
