"""Pipeline runs & stage_metrics recording and SQL rollup queries (§8, §10.1, 1d §7.3)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.db.models import PipelineRun

MAX_DURATION_MS = 2_147_483_647
ORPHAN_WINDOW_GRACE_MINUTES = 5

WINDOW_INTERVALS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}

WINDOW_DAYS: dict[str, float] = {
    "24h": 1.0,
    "7d": 7.0,
    "30d": 30.0,
}


@dataclass(frozen=True, slots=True)
class StageLatencyRow:
    job_type: str
    total_count: int
    ok_count: int
    not_modified_count: int
    failed_count: int
    skipped_count: int
    failure_rate: float
    avg_duration_ms: float
    p50_duration_ms: float
    p95_duration_ms: float
    max_duration_ms: int
    avg_queue_wait_ms: float


@dataclass(frozen=True, slots=True)
class FeedCostRow:
    feed_id: uuid.UUID
    feed_title: str | None
    total_jobs: int
    failed_jobs: int
    total_duration_ms: int
    avg_duration_ms: float
    llm_duration_ms: int = 0
    daily_gpu_seconds: float = 0.0


def _clamp_duration_ms(raw_ms: float) -> int:
    """Clamp elapsed duration in milliseconds to PostgreSQL INT4 [0, 2_147_483_647] (DW-D04)."""
    if raw_ms <= 0:
        return 0
    if raw_ms >= MAX_DURATION_MS:
        return MAX_DURATION_MS
    return int(raw_ms)


async def create_pipeline_run(
    session: AsyncSession,
    *,
    trigger: str,
    stages: Sequence[str],
    started_at: datetime | None = None,
    feeds_polled: int = 0,
    feeds_not_modified: int = 0,
    items_polled: int = 0,
    items_extracted: int = 0,
    items_clustered: int = 0,
    items_researched: int = 0,
    items_enriched: int = 0,
    jobs_failed: int = 0,
    total_llm_ms: int = 0,
    audio_fetched: int = 0,
    audio_transcribed: int = 0,
    total_audio_gpu_ms: int = 0,
    notes: str | None = None,
) -> PipelineRun:
    """Insert a new running pipeline_runs row (omits started_at for DB now() when None, DW-09)."""
    kwargs: dict[str, Any] = {
        "id": uuid.uuid4(),
        "trigger": trigger,
        "stages": list(stages),
        "status": "running",
        "feeds_polled": feeds_polled,
        "feeds_not_modified": feeds_not_modified,
        "items_polled": items_polled,
        "items_extracted": items_extracted,
        "items_clustered": items_clustered,
        "items_researched": items_researched,
        "items_enriched": items_enriched,
        "jobs_failed": jobs_failed,
        "total_llm_ms": total_llm_ms,
        "audio_fetched": audio_fetched,
        "audio_transcribed": audio_transcribed,
        "total_audio_gpu_ms": total_audio_gpu_ms,
        "notes": notes,
    }
    if started_at is not None:
        kwargs["started_at"] = started_at
    run = PipelineRun(**kwargs)
    session.add(run)
    await session.flush()
    if started_at is None:
        await session.refresh(run, ["started_at"])
    return run


async def checkpoint_pipeline_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    stages: Sequence[str],
    feeds_polled: int = 0,
    feeds_not_modified: int = 0,
    items_polled: int = 0,
    items_extracted: int = 0,
    items_clustered: int = 0,
    items_researched: int = 0,
    items_enriched: int = 0,
    jobs_failed: int = 0,
    total_llm_ms: int = 0,
    audio_fetched: int = 0,
    audio_transcribed: int = 0,
    total_audio_gpu_ms: int = 0,
    notes: str | None = None,
) -> bool:
    """Checkpoint counters, stages, and notes onto a live running row (fenced on running)."""
    result = cast(
        CursorResult[Any],
        await session.execute(
            sa.update(PipelineRun)
            .where(PipelineRun.id == run_id, PipelineRun.status == "running")
            .values(
                stages=list(stages),
                feeds_polled=feeds_polled,
                feeds_not_modified=feeds_not_modified,
                items_polled=items_polled,
                items_extracted=items_extracted,
                items_clustered=items_clustered,
                items_researched=items_researched,
                items_enriched=items_enriched,
                jobs_failed=jobs_failed,
                total_llm_ms=total_llm_ms,
                audio_fetched=audio_fetched,
                audio_transcribed=audio_transcribed,
                total_audio_gpu_ms=total_audio_gpu_ms,
                notes=notes,
            )
        ),
    )
    return (result.rowcount or 0) > 0


async def _update_pipeline_run_finalized(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    status: str,
    require_running: bool,
    stages: Sequence[str] | None = None,
    finished_at: datetime | None = None,
    feeds_polled: int = 0,
    feeds_not_modified: int = 0,
    items_polled: int = 0,
    items_extracted: int = 0,
    items_clustered: int = 0,
    items_researched: int = 0,
    items_enriched: int = 0,
    jobs_failed: int = 0,
    total_llm_ms: int = 0,
    audio_fetched: int = 0,
    audio_transcribed: int = 0,
    total_audio_gpu_ms: int = 0,
    notes: str | None = None,
) -> PipelineRun | None:
    """Shared atomic UPDATE ... RETURNING for finalizing pipeline_runs with INT32 duration clamp."""
    if finished_at is None:
        finished_expr: Any = sa.func.now()
        elapsed_secs_expr: Any = sa.func.extract("epoch", sa.func.now() - PipelineRun.started_at)
    else:
        finished_param = sa.bindparam(
            "finished_at_val", value=finished_at, type_=sa.DateTime(timezone=True)
        )
        finished_expr = finished_param
        elapsed_secs_expr = sa.func.extract("epoch", finished_param - PipelineRun.started_at)

    duration_expr = sa.cast(
        sa.func.least(
            MAX_DURATION_MS,
            sa.func.greatest(0, sa.func.floor(elapsed_secs_expr * 1000)),
        ),
        sa.Integer(),
    )

    values: dict[str, Any] = {
        "status": status,
        "finished_at": finished_expr,
        "duration_ms": duration_expr,
        "feeds_polled": feeds_polled,
        "feeds_not_modified": feeds_not_modified,
        "items_polled": items_polled,
        "items_extracted": items_extracted,
        "items_clustered": items_clustered,
        "items_researched": items_researched,
        "items_enriched": items_enriched,
        "jobs_failed": jobs_failed,
        "total_llm_ms": total_llm_ms,
        "audio_fetched": audio_fetched,
        "audio_transcribed": audio_transcribed,
        "total_audio_gpu_ms": total_audio_gpu_ms,
        "notes": notes,
    }
    if stages is not None:
        values["stages"] = list(stages)

    conds: list[sa.ColumnElement[bool]] = [PipelineRun.id == run_id]
    if require_running:
        conds.append(PipelineRun.status == "running")

    stmt = sa.update(PipelineRun).where(*conds).values(**values).returning(PipelineRun)
    res = await session.execute(
        sa.select(PipelineRun).from_statement(stmt).execution_options(populate_existing=True)
    )
    return res.scalar_one_or_none()


async def finalize_pipeline_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    status: str,
    stages: Sequence[str] | None = None,
    finished_at: datetime | None = None,
    feeds_polled: int = 0,
    feeds_not_modified: int = 0,
    items_polled: int = 0,
    items_extracted: int = 0,
    items_clustered: int = 0,
    items_researched: int = 0,
    items_enriched: int = 0,
    jobs_failed: int = 0,
    total_llm_ms: int = 0,
    audio_fetched: int = 0,
    audio_transcribed: int = 0,
    total_audio_gpu_ms: int = 0,
    notes: str | None = None,
) -> PipelineRun:
    """Finalize a pipeline_runs row (non-Optional contract for cron_cli, DW-10)."""
    run = await _update_pipeline_run_finalized(
        session,
        run_id=run_id,
        status=status,
        require_running=False,
        stages=stages,
        finished_at=finished_at,
        feeds_polled=feeds_polled,
        feeds_not_modified=feeds_not_modified,
        items_polled=items_polled,
        items_extracted=items_extracted,
        items_clustered=items_clustered,
        items_researched=items_researched,
        items_enriched=items_enriched,
        jobs_failed=jobs_failed,
        total_llm_ms=total_llm_ms,
        audio_fetched=audio_fetched,
        audio_transcribed=audio_transcribed,
        total_audio_gpu_ms=total_audio_gpu_ms,
        notes=notes,
    )
    assert run is not None
    return run


async def finalize_pipeline_run_fenced(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    status: str,
    stages: Sequence[str] | None = None,
    finished_at: datetime | None = None,
    feeds_polled: int = 0,
    feeds_not_modified: int = 0,
    items_polled: int = 0,
    items_extracted: int = 0,
    items_clustered: int = 0,
    items_researched: int = 0,
    items_enriched: int = 0,
    jobs_failed: int = 0,
    total_llm_ms: int = 0,
    audio_fetched: int = 0,
    audio_transcribed: int = 0,
    total_audio_gpu_ms: int = 0,
    notes: str | None = None,
) -> PipelineRun | None:
    """Finalize a daemon run window fenced on status='running'; returns None if already closed."""
    return await _update_pipeline_run_finalized(
        session,
        run_id=run_id,
        status=status,
        require_running=True,
        stages=stages,
        finished_at=finished_at,
        feeds_polled=feeds_polled,
        feeds_not_modified=feeds_not_modified,
        items_polled=items_polled,
        items_extracted=items_extracted,
        items_clustered=items_clustered,
        items_researched=items_researched,
        items_enriched=items_enriched,
        jobs_failed=jobs_failed,
        total_llm_ms=total_llm_ms,
        audio_fetched=audio_fetched,
        audio_transcribed=audio_transcribed,
        total_audio_gpu_ms=total_audio_gpu_ms,
        notes=notes,
    )


async def insert_finalized_pipeline_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID | None = None,
    trigger: str,
    status: str,
    stages: Sequence[str],
    started_at: datetime,
    finished_at: datetime,
    feeds_polled: int = 0,
    feeds_not_modified: int = 0,
    items_polled: int = 0,
    items_extracted: int = 0,
    items_clustered: int = 0,
    items_researched: int = 0,
    items_enriched: int = 0,
    jobs_failed: int = 0,
    total_llm_ms: int = 0,
    audio_fetched: int = 0,
    audio_transcribed: int = 0,
    total_audio_gpu_ms: int = 0,
    notes: str | None = None,
) -> PipelineRun | None:
    """Idempotently insert a finalized pipeline_runs row for an unpersisted window (DW-01, N-1)."""
    target_id = run_id or uuid.uuid4()
    duration_ms = _clamp_duration_ms((finished_at - started_at).total_seconds() * 1000)
    stmt = (
        postgresql.insert(PipelineRun)
        .values(
            id=target_id,
            trigger=trigger,
            stages=list(stages),
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            feeds_polled=feeds_polled,
            feeds_not_modified=feeds_not_modified,
            items_polled=items_polled,
            items_extracted=items_extracted,
            items_clustered=items_clustered,
            items_researched=items_researched,
            items_enriched=items_enriched,
            jobs_failed=jobs_failed,
            total_llm_ms=total_llm_ms,
            audio_fetched=audio_fetched,
            audio_transcribed=audio_transcribed,
            total_audio_gpu_ms=total_audio_gpu_ms,
            notes=notes,
        )
        .on_conflict_do_nothing(index_elements=[PipelineRun.id])
        .returning(PipelineRun)
    )
    res = await session.execute(
        sa.select(PipelineRun).from_statement(stmt).execution_options(populate_existing=True)
    )
    return res.scalar_one_or_none()


async def sweep_orphaned_window_runs(
    session: AsyncSession,
    *,
    window_minutes: int = 60,
    grace_minutes: int = ORPHAN_WINDOW_GRACE_MINUTES,
    sweep_all_running: bool = False,
    exclude_run_ids: Sequence[uuid.UUID] = (),
) -> int:
    """Close orphaned running scheduler_window rows as failed/worker_lost (DW-D04, Q-B)."""
    excluded = list(exclude_run_ids)
    if sweep_all_running:
        sql = sa.text(
            """
            UPDATE pipeline_runs
               SET status = 'failed',
                   finished_at = now(),
                   duration_ms = CAST(
                       LEAST(
                           2147483647,
                           GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (now() - started_at)) * 1000))
                       ) AS int
                   ),
                   notes = concat_ws('; ', NULLIF(notes, ''), 'worker_lost')
             WHERE trigger = 'scheduler_window'
               AND status = 'running'
               AND NOT (id = ANY(CAST(:exclude_run_ids AS uuid[])))
            """
        )
        params: dict[str, Any] = {"exclude_run_ids": excluded}
    else:
        sql = sa.text(
            """
            UPDATE pipeline_runs
               SET status = 'failed',
                   finished_at = now(),
                   duration_ms = CAST(
                       LEAST(
                           2147483647,
                           GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (now() - started_at)) * 1000))
                       ) AS int
                   ),
                   notes = concat_ws('; ', NULLIF(notes, ''), 'worker_lost')
             WHERE trigger = 'scheduler_window'
               AND status = 'running'
               AND started_at < now() - make_interval(mins => CAST(:max_age_minutes AS int))
               AND NOT (id = ANY(CAST(:exclude_run_ids AS uuid[])))
            """
        )
        params = {
            "max_age_minutes": window_minutes + grace_minutes,
            "exclude_run_ids": excluded,
        }
    result = cast(CursorResult[Any], await session.execute(sql, params))
    return int(result.rowcount or 0)


async def query_metrics_summary(
    session: AsyncSession,
    *,
    window: str = "24h",
) -> dict[str, Any]:
    """Compute exact SQL p50/p95/avg/max/failure_rate, readiness lag, LLM breakdown & feed cost."""
    if window not in WINDOW_INTERVALS:
        raise ValueError(f"Unsupported metrics window: {window!r}")

    since = datetime.now(UTC) - WINDOW_INTERVALS[window]
    window_days = WINDOW_DAYS[window]

    stage_sql = sa.text(
        """
        SELECT
            job_type,
            COUNT(*)::int AS total_count,
            COUNT(*) FILTER (WHERE status = 'ok')::int AS ok_count,
            COUNT(*) FILTER (WHERE outcome = 'not_modified')::int AS not_modified_count,
            COUNT(*) FILTER (WHERE status = 'failed')::int AS failed_count,
            COUNT(*) FILTER (WHERE status = 'skipped')::int AS skipped_count,
            COALESCE(AVG(duration_ms), 0)::float8 AS avg_duration_ms,
            COALESCE(
                percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms), 0
            )::float8 AS p50_duration_ms,
            COALESCE(
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms), 0
            )::float8 AS p95_duration_ms,
            COALESCE(MAX(duration_ms), 0)::int AS max_duration_ms,
            COALESCE(AVG(queue_wait_ms), 0)::float8 AS avg_queue_wait_ms,
            COALESCE(SUM(audio_bytes), 0)::bigint AS total_audio_bytes,
            COALESCE(SUM(audio_duration_s), 0)::float8 AS total_audio_duration_s,
            AVG(audio_realtime_factor) FILTER (WHERE audio_realtime_factor IS NOT NULL)::float8
                AS avg_realtime_factor
        FROM stage_metrics
        WHERE created_at >= :since
        GROUP BY job_type
        ORDER BY job_type
        """
    )
    stage_rows = (await session.execute(stage_sql, {"since": since})).mappings().all()

    stages = []
    for row in stage_rows:
        total = int(row["total_count"])
        failed = int(row["failed_count"])
        avg_rtf = (
            float(row["avg_realtime_factor"]) if row["avg_realtime_factor"] is not None else None
        )
        avg_speed = round(1.0 / avg_rtf, 2) if avg_rtf is not None and avg_rtf > 0 else None
        stages.append(
            {
                "job_type": row["job_type"],
                "total_count": total,
                "ok_count": int(row["ok_count"]),
                "not_modified_count": int(row["not_modified_count"]),
                "failed_count": failed,
                "skipped_count": int(row["skipped_count"]),
                "failure_rate": round(failed / total, 4) if total > 0 else 0.0,
                "avg_duration_ms": round(float(row["avg_duration_ms"]), 2),
                "p50_duration_ms": round(float(row["p50_duration_ms"]), 2),
                "p95_duration_ms": round(float(row["p95_duration_ms"]), 2),
                "max_duration_ms": int(row["max_duration_ms"]),
                "avg_queue_wait_ms": round(float(row["avg_queue_wait_ms"]), 2),
                "total_audio_bytes": int(row["total_audio_bytes"] or 0),
                "total_audio_duration_s": round(float(row["total_audio_duration_s"] or 0.0), 2),
                "avg_realtime_factor": round(avg_rtf, 4) if avg_rtf is not None else None,
                "avg_speed_x_realtime": avg_speed,
            }
        )

    feed_sql = sa.text(
        """
        SELECT
            sm.feed_id,
            f.title AS feed_title,
            COUNT(*)::int AS total_jobs,
            COUNT(*) FILTER (WHERE sm.status = 'failed')::int AS failed_jobs,
            COALESCE(SUM(sm.duration_ms), 0)::bigint AS total_duration_ms,
            COALESCE(AVG(sm.duration_ms), 0)::float8 AS avg_duration_ms,
            COALESCE(
                SUM(sm.duration_ms) FILTER (
                    WHERE sm.job_type IN (
                        'enrich_item', 'enrich_digest_entry', 'enrich_digest_entries',
                        'ground_digest_transcript'
                    )
                ),
                0
            )::bigint AS llm_duration_ms,
            COALESCE(
                SUM(sm.duration_ms) FILTER (WHERE sm.job_type = 'transcribe_audio'),
                0
            )::bigint AS audio_gpu_duration_ms
        FROM stage_metrics sm
        LEFT JOIN feeds f ON f.id = sm.feed_id
        WHERE sm.created_at >= :since
          AND sm.feed_id IS NOT NULL
        GROUP BY sm.feed_id, f.title
        ORDER BY total_duration_ms DESC
        LIMIT 50
        """
    )
    feed_rows = (await session.execute(feed_sql, {"since": since})).mappings().all()
    per_feed = []
    for row in feed_rows:
        llm_ms = int(row["llm_duration_ms"])
        audio_ms = int(row["audio_gpu_duration_ms"])
        llm_gpu_s = round((llm_ms / 1000.0) / window_days, 2)
        audio_gpu_s = round((audio_ms / 1000.0) / window_days, 2)
        per_feed.append(
            {
                "feed_id": str(row["feed_id"]),
                "feed_title": row["feed_title"],
                "total_jobs": int(row["total_jobs"]),
                "failed_jobs": int(row["failed_jobs"]),
                "total_duration_ms": int(row["total_duration_ms"]),
                "avg_duration_ms": round(float(row["avg_duration_ms"]), 2),
                "llm_duration_ms": llm_ms,
                "audio_gpu_duration_ms": audio_ms,
                "llm_gpu_seconds": llm_gpu_s,
                "audio_gpu_seconds": audio_gpu_s,
                "daily_gpu_seconds": round(llm_gpu_s + audio_gpu_s, 2),
            }
        )

    # First-enrichment non-backfill readiness lag (W-11)
    lag_sql = sa.text(
        """
        SELECT
            COUNT(*)::int AS cnt,
            COALESCE(AVG(readiness_lag_ms), 0)::float8 AS avg_ms,
            COALESCE(
                percentile_cont(0.5) WITHIN GROUP (ORDER BY readiness_lag_ms), 0
            )::float8 AS p50_ms,
            COALESCE(
                percentile_cont(0.95) WITHIN GROUP (ORDER BY readiness_lag_ms), 0
            )::float8 AS p95_ms,
            COALESCE(MAX(readiness_lag_ms), 0)::bigint AS max_ms
        FROM stage_metrics
        WHERE created_at >= :since
          AND job_type = 'enrich_item'
          AND status = 'ok'
          AND readiness_lag_ms IS NOT NULL
        """
    )
    lag_row = (await session.execute(lag_sql, {"since": since})).mappings().one()
    readiness_lag = {
        "count": int(lag_row["cnt"]),
        "avg_ms": round(float(lag_row["avg_ms"]), 2),
        "p50_ms": round(float(lag_row["p50_ms"]), 2),
        "p95_ms": round(float(lag_row["p95_ms"]), 2),
        "max_ms": int(lag_row["max_ms"]),
    }

    # LLM throughput breakdown grouped by (model, system_prompt, user_prompt) (W-10)
    llm_sql = sa.text(
        """
        SELECT
            model_name,
            prompt_config_id,
            user_prompt_config_id,
            COUNT(*)::int AS calls,
            COUNT(*) FILTER (WHERE status = 'ok')::int AS ok_calls,
            COUNT(*) FILTER (WHERE status = 'failed')::int AS failed_calls,
            COUNT(*) FILTER (WHERE prompt_truncated IS TRUE)::int AS truncated_calls,
            COALESCE(AVG(llm_prompt_ms) FILTER (WHERE llm_prompt_ms IS NOT NULL), 0)::float8
                AS avg_prompt_ms,
            COALESCE(AVG(llm_gen_ms) FILTER (WHERE llm_gen_ms IS NOT NULL), 0)::float8
                AS avg_gen_ms,
            COALESCE(SUM(prompt_tokens), 0)::bigint AS total_prompt_tokens,
            COALESCE(SUM(completion_tokens), 0)::bigint AS total_completion_tokens,
            COALESCE(
                SUM(llm_gen_ms) FILTER (WHERE completion_tokens > 0 AND llm_gen_ms > 0), 0
            )::bigint AS sum_gen_ms_for_tps,
            COALESCE(
                SUM(completion_tokens) FILTER (WHERE completion_tokens > 0 AND llm_gen_ms > 0), 0
            )::bigint AS sum_comp_tokens_for_tps
        FROM stage_metrics
        WHERE created_at >= :since
          AND job_type = 'enrich_item'
          AND model_name IS NOT NULL
        GROUP BY model_name, prompt_config_id, user_prompt_config_id
        ORDER BY calls DESC, model_name ASC
        """
    )
    llm_rows = (await session.execute(llm_sql, {"since": since})).mappings().all()

    retry_sql = sa.text(
        """
        SELECT
            model_name,
            prompt_config_id,
            user_prompt_config_id,
            COUNT(*)::int AS total_enrichments,
            COUNT(*) FILTER (WHERE parse_retries > 0)::int AS retried_enrichments
        FROM item_enrichments
        WHERE created_at >= :since
          AND trial_id IS NULL
          AND model_name IS NOT NULL
        GROUP BY model_name, prompt_config_id, user_prompt_config_id
        """
    )
    retry_rows = (await session.execute(retry_sql, {"since": since})).mappings().all()
    retry_rate_map: dict[tuple[str | None, str | None, str | None], float] = {}
    for rr in retry_rows:
        key = (
            rr["model_name"],
            str(rr["prompt_config_id"]) if rr["prompt_config_id"] else None,
            str(rr["user_prompt_config_id"]) if rr["user_prompt_config_id"] else None,
        )
        tot = int(rr["total_enrichments"])
        retried = int(rr["retried_enrichments"])
        retry_rate_map[key] = round(retried / tot, 4) if tot > 0 else 0.0

    llm_breakdown = []
    for row in llm_rows:
        sys_id = str(row["prompt_config_id"]) if row["prompt_config_id"] else None
        usr_id = str(row["user_prompt_config_id"]) if row["user_prompt_config_id"] else None
        sum_gen_ms = int(row["sum_gen_ms_for_tps"])
        sum_comp = int(row["sum_comp_tokens_for_tps"])
        avg_tps = round(sum_comp / (sum_gen_ms / 1000.0), 2) if sum_gen_ms > 0 else None
        llm_breakdown.append(
            {
                "model_name": row["model_name"],
                "prompt_config_id": sys_id,
                "user_prompt_config_id": usr_id,
                "calls": int(row["calls"]),
                "ok_calls": int(row["ok_calls"]),
                "failed_calls": int(row["failed_calls"]),
                "truncated_calls": int(row["truncated_calls"]),
                "avg_prompt_ms": round(float(row["avg_prompt_ms"]), 2),
                "avg_gen_ms": round(float(row["avg_gen_ms"]), 2),
                "avg_tokens_per_sec": avg_tps,
                "total_prompt_tokens": int(row["total_prompt_tokens"]),
                "total_completion_tokens": int(row["total_completion_tokens"]),
                "parse_retry_rate": retry_rate_map.get((row["model_name"], sys_id, usr_id), 0.0),
            }
        )

    return {
        "window": window,
        "since": since.isoformat(),
        "stages": stages,
        "per_feed": per_feed,
        "readiness_lag": readiness_lag,
        "llm_breakdown": llm_breakdown,
    }
