"""System health, pipeline metrics, and dead-letter job management endpoints (§10.1, 1d §7.3)."""

from __future__ import annotations

from typing import Any, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from smartrss.api.deps import get_current_device, get_db_session, get_engine, get_llm_adapter
from smartrss.api.schemas import (
    DeadLetterJobResponse,
    DeadLetterListResponse,
    EmbeddingHealthResponse,
    LLMHealthResponse,
    PipelineRunResponse,
    SystemHealthResponse,
)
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
from smartrss.jobs.metrics import query_metrics_summary
from smartrss.jobs.queue import (
    ActiveJobCollisionError,
    dismiss_dead_letter_job,
    retry_dead_letter_job,
)
from smartrss.llm.adapter import LLMAdapter
from smartrss.worker.llm_slot import load_effective_model

router = APIRouter(prefix="/api/v1/system", tags=["system"])


@router.get("/health", response_model=SystemHealthResponse)
async def system_health(
    _device: Device = Depends(get_current_device),
    engine: AsyncEngine = Depends(get_engine),
    session: AsyncSession = Depends(get_db_session),
    llm_adapter: LLMAdapter = Depends(get_llm_adapter),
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
    adapter_settings = getattr(llm_adapter, "settings", None)
    effective_model = await load_effective_model(session, adapter_settings)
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

    # Materialize DB-derived fields and end read-only tx BEFORE outbound LLM probes (H-05, C6)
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
    recent_run_dtos = [PipelineRunResponse.model_validate(r) for r in recent_runs]
    await session.rollback()

    llm_probe = await llm_adapter.check_llm_health(force=False, model=effective_model)
    embed_probe = await llm_adapter.check_embed_health(force=False)
    breaker_open = unavailable_since is not None
    combined_error = llm_probe.error or worker_err
    embed_breaker_open = embed_active and embed_unavailable_since is not None
    embed_combined_error = embed_probe.error or embed_worker_err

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
            unavailable_since=unavailable_since,
            breaker_open=breaker_open,
            checked_at=llm_probe.checked_at,
            error=combined_error,
            warnings=llm_probe.warnings,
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
