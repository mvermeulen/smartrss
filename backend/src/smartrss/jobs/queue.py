"""PostgreSQL SKIP LOCKED job queue with dedupe keys, lease fencing, rerun markers & reaper."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.config import get_settings
from smartrss.db.models import Job, StageMetric
from smartrss.domain.backoff import compute_job_retry_delay
from smartrss.jobs.locks import LOCK_REAPER, try_advisory_xact_lock
from smartrss.jobs.metrics import ORPHAN_WINDOW_GRACE_MINUTES, sweep_orphaned_window_runs

logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 120
DEFAULT_LLM_LEASE_SECONDS = 300
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_ENRICH_MAX_ATTEMPTS = 3
DEFAULT_CLUSTER_MAX_ATTEMPTS = 3
DEFAULT_RESEARCH_MAX_ATTEMPTS = 2
LEASE_EXPIRED_ERROR = "lease expired (worker crash/timeout)"


class ActiveJobCollisionError(RuntimeError):
    """Raised when retrying a dead-letter job conflicts with an active queued/running job."""

    def __init__(self, active_job_id: int | None) -> None:
        super().__init__("An active job with the same (job_type, dedupe_key) already exists")
        self.active_job_id = active_job_id


@dataclass(frozen=True, slots=True)
class ReapResult:
    requeued_count: int
    dead_lettered_count: int
    dead_lettered_poll_feeds: tuple[uuid.UUID, ...]
    dead_lettered_extract_items: tuple[uuid.UUID, ...]
    dead_lettered_enrich_items: tuple[uuid.UUID, ...] = ()
    dead_lettered_cluster_items: tuple[uuid.UUID, ...] = ()
    dead_lettered_research_items: tuple[uuid.UUID, ...] = ()
    dead_lettered_audio_items: tuple[tuple[uuid.UUID, str], ...] = ()
    orphaned_runs_swept: int = 0


def _requeue_priority_expr() -> Any:
    """Carry over any higher rerun_priority when returning a job to queued (W-02-F1)."""
    return sa.func.least(
        Job.priority,
        sa.func.coalesce(
            sa.cast(Job.payload["rerun_priority"].astext, sa.Integer()),
            Job.priority,
        ),
    )


def _strip_rerun_payload_expr() -> Any:
    """Promote merged research rerun_* options & strip rerun_* keys on requeue (W-02-F1, F-02)."""
    return sa.text(
        """
        (
            COALESCE(payload, CAST('{}' AS jsonb))
            || CASE
                WHEN payload ? 'rerun_trigger_reason'
                  OR payload ? 'rerun_force_refetch'
                  OR payload ? 'rerun_include_pdfs_override'
                  OR payload ? 'rerun_skip_inheritance'
                  OR payload ? 'rerun_force_enrich'
                THEN jsonb_build_object(
                    'trigger_reason',
                    CASE
                        WHEN payload->>'trigger_reason' = 'user_request'
                          OR payload->>'rerun_trigger_reason' = 'user_request'
                            THEN 'user_request'
                        WHEN payload->>'trigger_reason' = 'feed_policy'
                          OR payload->>'rerun_trigger_reason' = 'feed_policy'
                            THEN 'feed_policy'
                        ELSE COALESCE(
                            payload->>'rerun_trigger_reason',
                            payload->>'trigger_reason',
                            'feed_policy'
                        )
                    END,
                    'force_refetch',
                    COALESCE(CAST(payload->>'force_refetch' AS boolean), false)
                      OR COALESCE(CAST(payload->>'rerun_force_refetch' AS boolean), false),
                    'include_pdfs_override',
                    COALESCE(CAST(payload->>'include_pdfs_override' AS boolean), false)
                      OR COALESCE(CAST(payload->>'rerun_include_pdfs_override' AS boolean), false),
                    'skip_inheritance',
                    COALESCE(CAST(payload->>'skip_inheritance' AS boolean), false)
                      OR COALESCE(CAST(payload->>'rerun_skip_inheritance' AS boolean), false),
                    'force_enrich',
                    COALESCE(CAST(payload->>'force_enrich' AS boolean), false)
                      OR COALESCE(CAST(payload->>'rerun_force_enrich' AS boolean), false)
                )
                ELSE CAST('{}' AS jsonb)
            END
        )
        - 'rerun_requested'
        - 'rerun_priority'
        - 'rerun_trigger_reason'
        - 'rerun_force_refetch'
        - 'rerun_include_pdfs_override'
        - 'rerun_skip_inheritance'
        - 'rerun_force_enrich'
        """
    )


async def enqueue_job(
    session: AsyncSession,
    *,
    job_type: str,
    dedupe_key: str,
    payload: dict[str, Any] | None = None,
    feed_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    priority: int = 50,
    run_after: datetime | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    bump_existing: bool = False,
) -> int | None:
    """Enqueue a deduplicated job. Returns job id if inserted/bumped, else None."""
    effective_run_after: Any = run_after if run_after is not None else sa.func.now()
    stmt = postgresql.insert(Job).values(
        job_type=job_type,
        dedupe_key=dedupe_key,
        payload=payload or {},
        feed_id=feed_id,
        item_id=item_id,
        run_id=run_id,
        priority=priority,
        status="queued",
        max_attempts=max_attempts,
        run_after=effective_run_after,
    )

    if bump_existing:
        stmt = stmt.on_conflict_do_update(
            index_elements=[Job.job_type, Job.dedupe_key],
            index_where=sa.text("status IN ('queued', 'running')"),
            set_={
                "priority": sa.func.least(Job.priority, stmt.excluded.priority),
                "run_after": sa.func.least(Job.run_after, stmt.excluded.run_after),
                "updated_at": sa.func.now(),
            },
            where=Job.status == "queued",
        )
    else:
        stmt = stmt.on_conflict_do_nothing(
            index_elements=[Job.job_type, Job.dedupe_key],
            index_where=sa.text("status IN ('queued', 'running')"),
        )

    result = await session.execute(stmt.returning(Job.id))
    return result.scalar_one_or_none()


async def mark_running_job_rerun(
    session: AsyncSession,
    *,
    job_type: str,
    dedupe_key: str,
    priority: int = 50,
) -> int | None:
    """Mark an active running job with rerun_requested=true and min priority (W-02)."""
    sql = sa.text(
        """
        UPDATE jobs
        SET payload = COALESCE(payload, CAST('{}' AS jsonb)) || jsonb_build_object(
                'rerun_requested', true,
                'rerun_priority', LEAST(
                    COALESCE(CAST(payload->>'rerun_priority' AS int), CAST(:priority AS int)),
                    CAST(:priority AS int)
                )
            ),
            updated_at = now()
        WHERE job_type = :job_type
          AND dedupe_key = :dedupe_key
          AND status = 'running'
        RETURNING id
        """
    )
    result = await session.execute(
        sql,
        {
            "job_type": job_type,
            "dedupe_key": dedupe_key,
            "priority": priority,
        },
    )
    return result.scalar_one_or_none()


async def enqueue_or_mark_rerun(
    session: AsyncSession,
    *,
    job_type: str,
    dedupe_key: str,
    payload: dict[str, Any] | None = None,
    feed_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    priority: int = 50,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    bump_existing: bool = True,
) -> tuple[int | None, int | None]:
    """Enqueue a job or durably mark an active running job for rerun (W-02, C4).

    Returns (enqueued_or_bumped_job_id, after_running_job_id). If the running job finishes
    between enqueue_job and mark_running_job_rerun, retries enqueue_job once.
    """
    job_id = await enqueue_job(
        session,
        job_type=job_type,
        dedupe_key=dedupe_key,
        payload=payload,
        feed_id=feed_id,
        item_id=item_id,
        run_id=run_id,
        priority=priority,
        max_attempts=max_attempts,
        bump_existing=bump_existing,
    )
    if job_id is not None:
        return job_id, None

    running_id = await mark_running_job_rerun(
        session,
        job_type=job_type,
        dedupe_key=dedupe_key,
        priority=priority,
    )
    if running_id is not None:
        return None, running_id

    # Running job finished right between statements; retry enqueue once
    retry_id = await enqueue_job(
        session,
        job_type=job_type,
        dedupe_key=dedupe_key,
        payload=payload,
        feed_id=feed_id,
        item_id=item_id,
        run_id=run_id,
        priority=priority,
        max_attempts=max_attempts,
        bump_existing=bump_existing,
    )
    return retry_id, None


async def _enqueue_or_merge_queued_research(
    session: AsyncSession,
    *,
    dedupe_key: str,
    feed_id: uuid.UUID | None,
    item_id: uuid.UUID,
    run_id: uuid.UUID | None,
    priority: int,
    max_attempts: int,
    trigger_reason: str,
    force_refetch: bool,
    include_pdfs_override: bool,
    is_backfill: bool,
    skip_inheritance: bool,
    force_enrich: bool = False,
    entry_id: str | None = None,
) -> tuple[int | None, bool]:
    """Insert a queued mini_research job or atomically merge options into an existing one (F-02,
    GD-15, 1h §6.1).

    Returns ``(job_id, was_inserted)`` where ``was_inserted`` is True iff PostgreSQL inserted a new
    row (``xmax = 0``) rather than updating an already-queued row via ``ON CONFLICT DO UPDATE``.
    """
    payload: dict[str, Any] = {
        "trigger_reason": trigger_reason,
        "force_refetch": force_refetch,
        "include_pdfs_override": include_pdfs_override,
        "is_backfill": is_backfill,
        "skip_inheritance": skip_inheritance,
        "force_enrich": force_enrich,
    }
    if entry_id is not None:
        payload["entry_id"] = entry_id
    stmt = postgresql.insert(Job).values(
        job_type="mini_research",
        dedupe_key=dedupe_key,
        payload=payload,
        feed_id=feed_id,
        item_id=item_id,
        run_id=run_id,
        priority=priority,
        status="queued",
        max_attempts=max_attempts,
        run_after=sa.func.now(),
    )
    merged_payload_sql = sa.text(
        """
        COALESCE(jobs.payload, CAST('{}' AS jsonb)) || jsonb_build_object(
            'trigger_reason',
            CASE
                WHEN jobs.payload->>'trigger_reason' = 'user_request'
                  OR EXCLUDED.payload->>'trigger_reason' = 'user_request'
                    THEN 'user_request'
                WHEN jobs.payload->>'trigger_reason' = 'feed_policy'
                  OR EXCLUDED.payload->>'trigger_reason' = 'feed_policy'
                    THEN 'feed_policy'
                ELSE COALESCE(
                    EXCLUDED.payload->>'trigger_reason',
                    jobs.payload->>'trigger_reason',
                    'heuristic'
                )
            END,
            'force_refetch',
            COALESCE(CAST(jobs.payload->>'force_refetch' AS boolean), false)
              OR COALESCE(CAST(EXCLUDED.payload->>'force_refetch' AS boolean), false),
            'include_pdfs_override',
            COALESCE(CAST(jobs.payload->>'include_pdfs_override' AS boolean), false)
              OR COALESCE(CAST(EXCLUDED.payload->>'include_pdfs_override' AS boolean), false),
            'skip_inheritance',
            COALESCE(CAST(jobs.payload->>'skip_inheritance' AS boolean), false)
              OR COALESCE(CAST(EXCLUDED.payload->>'skip_inheritance' AS boolean), false),
            'force_enrich',
            COALESCE(CAST(jobs.payload->>'force_enrich' AS boolean), false)
              OR COALESCE(CAST(EXCLUDED.payload->>'force_enrich' AS boolean), false),
            'is_backfill',
            COALESCE(CAST(jobs.payload->>'is_backfill' AS boolean), false)
              AND COALESCE(CAST(EXCLUDED.payload->>'is_backfill' AS boolean), false)
        )
        """
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[Job.job_type, Job.dedupe_key],
        index_where=sa.text("status IN ('queued', 'running')"),
        set_={
            "priority": sa.func.least(Job.priority, stmt.excluded.priority),
            "run_after": sa.func.least(Job.run_after, stmt.excluded.run_after),
            "payload": merged_payload_sql,
            "updated_at": sa.func.now(),
        },
        where=Job.status == "queued",
    )
    result = await session.execute(
        stmt.returning(
            Job.id,
            sa.literal_column("(xmax = 0)", type_=sa.Boolean()).label("was_inserted"),
        )
    )
    row = result.one_or_none()
    if row is None:
        return None, False
    return int(row[0]), bool(row[1])


async def mark_running_research_job_rerun(
    session: AsyncSession,
    *,
    dedupe_key: str,
    priority: int,
    trigger_reason: str,
    force_refetch: bool,
    include_pdfs_override: bool,
    skip_inheritance: bool = False,
    force_enrich: bool = False,
) -> int | None:
    """Atomically record merged rerun_* options on a running mini_research job (F-02, GD-15)."""
    sql = sa.text(
        """
        UPDATE jobs
        SET payload = COALESCE(payload, CAST('{}' AS jsonb)) || jsonb_build_object(
                'rerun_requested', true,
                'rerun_priority', LEAST(
                    COALESCE(CAST(payload->>'rerun_priority' AS int), CAST(:priority AS int)),
                    CAST(:priority AS int)
                ),
                'rerun_trigger_reason',
                CASE
                    WHEN payload->>'rerun_trigger_reason' = 'user_request'
                      OR CAST(:trigger_reason AS text) = 'user_request'
                        THEN 'user_request'
                    WHEN payload->>'rerun_trigger_reason' = 'feed_policy'
                      OR CAST(:trigger_reason AS text) = 'feed_policy'
                        THEN 'feed_policy'
                    ELSE CAST(:trigger_reason AS text)
                END,
                'rerun_force_refetch',
                COALESCE(CAST(payload->>'rerun_force_refetch' AS boolean), false)
                  OR CAST(:force_refetch AS boolean),
                'rerun_include_pdfs_override',
                COALESCE(CAST(payload->>'rerun_include_pdfs_override' AS boolean), false)
                  OR CAST(:include_pdfs_override AS boolean),
                'rerun_skip_inheritance',
                COALESCE(CAST(payload->>'rerun_skip_inheritance' AS boolean), false)
                  OR CAST(:skip_inheritance AS boolean),
                'rerun_force_enrich',
                COALESCE(CAST(payload->>'rerun_force_enrich' AS boolean), false)
                  OR CAST(:force_enrich AS boolean)
            ),
            updated_at = now()
        WHERE job_type = 'mini_research'
          AND dedupe_key = :dedupe_key
          AND status = 'running'
        RETURNING id
        """
    )
    result = await session.execute(
        sql,
        {
            "dedupe_key": dedupe_key,
            "priority": priority,
            "trigger_reason": trigger_reason,
            "force_refetch": force_refetch,
            "include_pdfs_override": include_pdfs_override,
            "skip_inheritance": skip_inheritance,
            "force_enrich": force_enrich,
        },
    )
    return result.scalar_one_or_none()


async def enqueue_or_merge_research_job_detailed(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    feed_id: uuid.UUID | None,
    trigger_reason: str = "feed_policy",
    force_refetch: bool = False,
    include_pdfs_override: bool = False,
    is_backfill: bool = False,
    skip_inheritance: bool = False,
    force_enrich: bool = False,
    entry_id: str | None = None,
    run_id: uuid.UUID | None = None,
    priority: int = 50,
    max_attempts: int = DEFAULT_RESEARCH_MAX_ATTEMPTS,
) -> tuple[int | None, int | None, bool]:
    """Enqueue mini_research or atomically merge options into any active queued/running job
    (F-02, GD-15, L-07, 1h §6.1).

    Returns ``(queued_or_merged_job_id, rerun_marked_running_job_id, was_inserted)``.
    ``was_inserted`` is True only when a brand-new queued row was inserted (not merged into an
    already-queued row).
    """
    dedupe_key = f"item:{item_id}:entry:{entry_id}" if entry_id is not None else f"item:{item_id}"
    queued_id, was_inserted = await _enqueue_or_merge_queued_research(
        session,
        dedupe_key=dedupe_key,
        feed_id=feed_id,
        item_id=item_id,
        run_id=run_id,
        priority=priority,
        max_attempts=max_attempts,
        trigger_reason=trigger_reason,
        force_refetch=force_refetch,
        include_pdfs_override=include_pdfs_override,
        is_backfill=is_backfill,
        skip_inheritance=skip_inheritance,
        force_enrich=force_enrich,
        entry_id=entry_id,
    )
    if queued_id is not None:
        return queued_id, None, was_inserted

    running_id = await mark_running_research_job_rerun(
        session,
        dedupe_key=dedupe_key,
        priority=priority,
        trigger_reason=trigger_reason,
        force_refetch=force_refetch,
        include_pdfs_override=include_pdfs_override,
        skip_inheritance=skip_inheritance,
        force_enrich=force_enrich,
    )
    if running_id is not None:
        return None, running_id, False

    # Running job finished right between statements; retry insert/merge once
    retry_id, retry_inserted = await _enqueue_or_merge_queued_research(
        session,
        dedupe_key=dedupe_key,
        feed_id=feed_id,
        item_id=item_id,
        run_id=run_id,
        priority=priority,
        max_attempts=max_attempts,
        trigger_reason=trigger_reason,
        force_refetch=force_refetch,
        include_pdfs_override=include_pdfs_override,
        is_backfill=is_backfill,
        skip_inheritance=skip_inheritance,
        force_enrich=force_enrich,
        entry_id=entry_id,
    )
    return retry_id, None, retry_inserted


async def enqueue_or_merge_research_job(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    feed_id: uuid.UUID | None,
    trigger_reason: str = "feed_policy",
    force_refetch: bool = False,
    include_pdfs_override: bool = False,
    is_backfill: bool = False,
    skip_inheritance: bool = False,
    force_enrich: bool = False,
    entry_id: str | None = None,
    run_id: uuid.UUID | None = None,
    priority: int = 50,
    max_attempts: int = DEFAULT_RESEARCH_MAX_ATTEMPTS,
) -> tuple[int | None, int | None]:
    """Enqueue mini_research or atomically merge options into any active queued/running job
    (F-02, GD-15, 1h §6.1).

    Returns (queued_or_merged_job_id, rerun_marked_running_job_id).
    """
    queued_id, running_id, _was_inserted = await enqueue_or_merge_research_job_detailed(
        session,
        item_id=item_id,
        feed_id=feed_id,
        trigger_reason=trigger_reason,
        force_refetch=force_refetch,
        include_pdfs_override=include_pdfs_override,
        is_backfill=is_backfill,
        skip_inheritance=skip_inheritance,
        force_enrich=force_enrich,
        entry_id=entry_id,
        run_id=run_id,
        priority=priority,
        max_attempts=max_attempts,
    )
    return queued_id, running_id


async def claim_next_job(
    session: AsyncSession,
    *,
    worker_id: str,
    job_types: Sequence[str],
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    feed_id: uuid.UUID | None = None,
    max_priority: int | None = None,
    job_type_max_priorities: dict[str, int | None] | None = None,
) -> Job | None:
    """Atomically claim the next ready job using FOR UPDATE SKIP LOCKED."""
    if job_type_max_priorities is not None:
        if not job_type_max_priorities:
            return None
        filter_types = list(job_type_max_priorities.keys())
        filter_priorities: list[int | None] = [job_type_max_priorities[jt] for jt in filter_types]
    else:
        if not job_types:
            return None
        filter_types = list(job_types)
        filter_priorities = [max_priority for _ in filter_types]

    sql = sa.text(
        """
        WITH next_job AS (
            SELECT id FROM jobs
            WHERE status = 'queued'
              AND run_after <= now()
              AND EXISTS (
                  SELECT 1
                  FROM unnest(:filter_types, :filter_priorities) AS f(jt, mp)
                  WHERE jobs.job_type = f.jt
                    AND (f.mp IS NULL OR jobs.priority <= f.mp)
              )
              AND (CAST(:feed_id AS uuid) IS NULL OR feed_id = CAST(:feed_id AS uuid))
            ORDER BY priority ASC,
                     CASE WHEN job_type = 'cluster_item' THEN 0 ELSE 1 END ASC,
                     run_after ASC,
                     id ASC
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        )
        UPDATE jobs j
        SET status = 'running',
            locked_by = :worker_id,
            locked_at = now(),
            started_at = now(),
            heartbeat_at = now(),
            lease_expires_at = now() + make_interval(secs => :lease_seconds),
            attempts = attempts + 1,
            updated_at = now()
        FROM next_job
        WHERE j.id = next_job.id
        RETURNING j.id
        """
    ).bindparams(
        sa.bindparam("filter_types", type_=sa.ARRAY(sa.Text())),
        sa.bindparam("filter_priorities", type_=sa.ARRAY(sa.Integer())),
    )
    params: dict[str, Any] = {
        "filter_types": filter_types,
        "filter_priorities": filter_priorities,
        "worker_id": worker_id,
        "lease_seconds": lease_seconds,
        "feed_id": feed_id,
    }

    result = await session.execute(sql, params)
    job_id = result.scalar_one_or_none()
    if job_id is None:
        return None
    job = await session.get(Job, job_id, populate_existing=True)
    return job


async def heartbeat_job(
    session: AsyncSession,
    *,
    job_id: int,
    worker_id: str,
    claimed_attempt: int,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> bool:
    """Renew lease for a running job under the full lease fence. Returns False if lease was lost."""
    result = cast(
        CursorResult[Any],
        await session.execute(
            sa.update(Job)
            .where(
                Job.id == job_id,
                Job.status == "running",
                Job.locked_by == worker_id,
                Job.attempts == claimed_attempt,
            )
            .values(
                heartbeat_at=sa.func.now(),
                lease_expires_at=sa.func.now()
                + sa.func.make_interval(0, 0, 0, 0, 0, 0, lease_seconds),
                updated_at=sa.func.now(),
            )
        ),
    )
    if (result.rowcount or 0) == 0:
        logger.warning(
            "job_lease_lost",
            extra={"job_id": job_id, "worker_id": worker_id, "attempt": claimed_attempt},
        )
        return False
    return True


async def complete_job_with_payload(
    session: AsyncSession,
    *,
    job_id: int,
    job_type: str,
    worker_id: str,
    claimed_attempt: int,
    queue_wait_ms: int,
    duration_ms: int,
    metric_status: str = "ok",
    metric_outcome: str | None = None,
    http_status: int | None = None,
    feed_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    model_name: str | None = None,
    prompt_config_id: uuid.UUID | None = None,
    user_prompt_config_id: uuid.UUID | None = None,
    interest_profile_version: int | None = None,
    prompt_truncated: bool = False,
    llm_prompt_ms: int | None = None,
    llm_gen_ms: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    readiness_lag_ms: int | None = None,
    audio_bytes: int | None = None,
    audio_duration_s: float | None = None,
    audio_realtime_factor: float | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Mark a job done under lease fence, returning (completed, job_payload) & recording metrics."""
    clamped_wait = max(0, queue_wait_ms)
    clamped_duration = max(0, duration_ms)
    row = (
        await session.execute(
            sa.update(Job)
            .where(
                Job.id == job_id,
                Job.status == "running",
                Job.locked_by == worker_id,
                Job.attempts == claimed_attempt,
            )
            .values(
                status="done",
                finished_at=sa.func.now(),
                queue_wait_ms=clamped_wait,
                duration_ms=clamped_duration,
                last_error=None,
                updated_at=sa.func.now(),
            )
            .returning(Job.payload)
        )
    ).one_or_none()
    if row is None:
        logger.warning(
            "job_lease_lost",
            extra={"job_id": job_id, "worker_id": worker_id, "attempt": claimed_attempt},
        )
        return False, None

    session.add(
        StageMetric(
            run_id=run_id,
            job_type=job_type,
            feed_id=feed_id,
            item_id=item_id,
            model_name=model_name,
            prompt_config_id=prompt_config_id,
            user_prompt_config_id=user_prompt_config_id,
            interest_profile_version=interest_profile_version,
            prompt_truncated=prompt_truncated,
            status=metric_status,
            outcome=metric_outcome,
            http_status=http_status,
            queue_wait_ms=clamped_wait,
            duration_ms=clamped_duration,
            llm_prompt_ms=llm_prompt_ms,
            llm_gen_ms=llm_gen_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            readiness_lag_ms=readiness_lag_ms,
            audio_bytes=audio_bytes,
            audio_duration_s=audio_duration_s,
            audio_realtime_factor=audio_realtime_factor,
        )
    )
    payload_dict = dict(row[0]) if isinstance(row[0], dict) else {}
    return True, payload_dict


async def complete_job(
    session: AsyncSession,
    *,
    job_id: int,
    job_type: str,
    worker_id: str,
    claimed_attempt: int,
    queue_wait_ms: int,
    duration_ms: int,
    metric_status: str = "ok",
    metric_outcome: str | None = None,
    http_status: int | None = None,
    feed_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    model_name: str | None = None,
    prompt_config_id: uuid.UUID | None = None,
    user_prompt_config_id: uuid.UUID | None = None,
    interest_profile_version: int | None = None,
    prompt_truncated: bool = False,
    llm_prompt_ms: int | None = None,
    llm_gen_ms: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    readiness_lag_ms: int | None = None,
    audio_bytes: int | None = None,
    audio_duration_s: float | None = None,
    audio_realtime_factor: float | None = None,
) -> bool:
    """Mark a job done under lease fence and record stage_metrics only if still lease owner."""
    completed, _ = await complete_job_with_payload(
        session,
        job_id=job_id,
        job_type=job_type,
        worker_id=worker_id,
        claimed_attempt=claimed_attempt,
        queue_wait_ms=queue_wait_ms,
        duration_ms=duration_ms,
        metric_status=metric_status,
        metric_outcome=metric_outcome,
        http_status=http_status,
        feed_id=feed_id,
        item_id=item_id,
        run_id=run_id,
        model_name=model_name,
        prompt_config_id=prompt_config_id,
        user_prompt_config_id=user_prompt_config_id,
        interest_profile_version=interest_profile_version,
        prompt_truncated=prompt_truncated,
        llm_prompt_ms=llm_prompt_ms,
        llm_gen_ms=llm_gen_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        readiness_lag_ms=readiness_lag_ms,
        audio_bytes=audio_bytes,
        audio_duration_s=audio_duration_s,
        audio_realtime_factor=audio_realtime_factor,
    )
    return completed


async def fail_job_with_payload(
    session: AsyncSession,
    *,
    job_id: int,
    job_type: str,
    worker_id: str,
    claimed_attempt: int,
    max_attempts: int,
    error: str,
    queue_wait_ms: int,
    duration_ms: int,
    permanent: bool = False,
    feed_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    model_name: str | None = None,
    prompt_config_id: uuid.UUID | None = None,
    user_prompt_config_id: uuid.UUID | None = None,
    interest_profile_version: int | None = None,
    prompt_truncated: bool = False,
    llm_prompt_ms: int | None = None,
    llm_gen_ms: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
) -> tuple[bool, bool, dict[str, Any] | None]:
    """Fail a job under lease fence (retry or dead-letter).

    Returns (fenced_ok, dead_lettered, payload). On retry requeue, atomically strips
    rerun_requested/rerun_priority and carries over bumped priority (W-02-F1).
    """
    clamped_wait = max(0, queue_wait_ms)
    clamped_duration = max(0, duration_ms)
    dead_lettered = permanent or (claimed_attempt >= max_attempts)
    truncated_err = error[:2000]

    if dead_lettered:
        values: dict[str, Any] = {
            "status": "failed",
            "finished_at": sa.func.now(),
            "queue_wait_ms": clamped_wait,
            "duration_ms": clamped_duration,
            "last_error": truncated_err,
            "updated_at": sa.func.now(),
        }
    else:
        retry_delay_secs = int(compute_job_retry_delay(claimed_attempt).total_seconds())
        values = {
            "status": "queued",
            "locked_by": None,
            "locked_at": None,
            "started_at": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
            "run_after": sa.func.now() + sa.func.make_interval(0, 0, 0, 0, 0, 0, retry_delay_secs),
            "priority": _requeue_priority_expr(),
            "payload": _strip_rerun_payload_expr(),
            "queue_wait_ms": clamped_wait,
            "duration_ms": clamped_duration,
            "last_error": truncated_err,
            "updated_at": sa.func.now(),
        }

    row = (
        await session.execute(
            sa.update(Job)
            .where(
                Job.id == job_id,
                Job.status == "running",
                Job.locked_by == worker_id,
                Job.attempts == claimed_attempt,
            )
            .values(**values)
            .returning(Job.payload)
        )
    ).one_or_none()
    if row is None:
        logger.warning(
            "job_lease_lost",
            extra={"job_id": job_id, "worker_id": worker_id, "attempt": claimed_attempt},
        )
        return False, False, None

    session.add(
        StageMetric(
            run_id=run_id,
            job_type=job_type,
            feed_id=feed_id,
            item_id=item_id,
            model_name=model_name,
            prompt_config_id=prompt_config_id,
            user_prompt_config_id=user_prompt_config_id,
            interest_profile_version=interest_profile_version,
            prompt_truncated=prompt_truncated,
            status="failed",
            queue_wait_ms=clamped_wait,
            duration_ms=clamped_duration,
            llm_prompt_ms=llm_prompt_ms,
            llm_gen_ms=llm_gen_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    )
    payload_dict = dict(row[0]) if isinstance(row[0], dict) else {}
    return True, dead_lettered, payload_dict


async def fail_job(
    session: AsyncSession,
    *,
    job_id: int,
    job_type: str,
    worker_id: str,
    claimed_attempt: int,
    max_attempts: int,
    error: str,
    queue_wait_ms: int,
    duration_ms: int,
    permanent: bool = False,
    feed_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    model_name: str | None = None,
    prompt_config_id: uuid.UUID | None = None,
    user_prompt_config_id: uuid.UUID | None = None,
    interest_profile_version: int | None = None,
    prompt_truncated: bool = False,
    llm_prompt_ms: int | None = None,
    llm_gen_ms: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
) -> tuple[bool, bool]:
    """Fail a job under lease fence (retry or dead-letter). Returns (fenced_ok, dead_lettered)."""
    fenced_ok, dead_lettered, _ = await fail_job_with_payload(
        session,
        job_id=job_id,
        job_type=job_type,
        worker_id=worker_id,
        claimed_attempt=claimed_attempt,
        max_attempts=max_attempts,
        error=error,
        queue_wait_ms=queue_wait_ms,
        duration_ms=duration_ms,
        permanent=permanent,
        feed_id=feed_id,
        item_id=item_id,
        run_id=run_id,
        model_name=model_name,
        prompt_config_id=prompt_config_id,
        user_prompt_config_id=user_prompt_config_id,
        interest_profile_version=interest_profile_version,
        prompt_truncated=prompt_truncated,
        llm_prompt_ms=llm_prompt_ms,
        llm_gen_ms=llm_gen_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
    return fenced_ok, dead_lettered


async def release_job_without_attempt(
    session: AsyncSession,
    *,
    job_id: int,
    worker_id: str,
    claimed_attempt: int,
    run_after_delay_seconds: int = 30,
    error: str | None = None,
    keep_attempt_count: bool = False,
    payload_merge: dict[str, Any] | None = None,
) -> bool:
    """Release a running job back to queued (W-01, Q-4, W-02-F1, 1f F-02, II-01-F4)."""
    delay = max(0, int(run_after_delay_seconds))
    payload_expr: Any = _strip_rerun_payload_expr()
    if payload_merge:
        payload_expr = sa.cast(payload_expr, postgresql.JSONB).op("||")(
            sa.cast(
                sa.bindparam("payload_merge_val", value=payload_merge, type_=postgresql.JSONB),
                postgresql.JSONB,
            )
        )
    values: dict[str, Any] = {
        "status": "queued",
        "locked_by": None,
        "locked_at": None,
        "started_at": None,
        "lease_expires_at": None,
        "heartbeat_at": None,
        "run_after": sa.func.now() + sa.func.make_interval(0, 0, 0, 0, 0, 0, delay),
        "priority": _requeue_priority_expr(),
        "payload": payload_expr,
        "updated_at": sa.func.now(),
    }
    if not keep_attempt_count:
        values["attempts"] = sa.func.greatest(Job.attempts - 1, 0)
    if error is not None:
        values["last_error"] = error[:2000]

    result = cast(
        CursorResult[Any],
        await session.execute(
            sa.update(Job)
            .where(
                Job.id == job_id,
                Job.status == "running",
                Job.locked_by == worker_id,
                Job.attempts == claimed_attempt,
            )
            .values(**values)
        ),
    )
    return (result.rowcount or 0) > 0


async def release_job_on_shutdown(
    session: AsyncSession,
    *,
    job_id: int,
    worker_id: str,
    claimed_attempt: int,
) -> bool:
    """Release an interrupted job back to queued on graceful shutdown under full lease fence."""
    return await release_job_without_attempt(
        session,
        job_id=job_id,
        worker_id=worker_id,
        claimed_attempt=claimed_attempt,
        run_after_delay_seconds=0,
        error=None,
    )


async def defer_job_for_inheritance(
    session: AsyncSession,
    *,
    job_id: int,
    worker_id: str,
    claimed_attempt: int,
    delay_seconds: int = 60,
) -> bool:
    """Defer an enrich_item job waiting for its exact-URL primary without consuming an attempt.

    Increments payload.inherit_deferrals and applies W-02-F1 priority carry-over & rerun-flag strip
    so an intervening manual priority-10 /re-enrich promotes the item to fresh enrichment on wakeup.
    """
    delay = max(1, int(delay_seconds))
    sql = sa.text(
        """
        UPDATE jobs
        SET status = 'queued',
            locked_by = NULL,
            locked_at = NULL,
            started_at = NULL,
            lease_expires_at = NULL,
            heartbeat_at = NULL,
            run_after = now() + make_interval(secs => :delay_seconds),
            attempts = GREATEST(attempts - 1, 0),
            priority = LEAST(
                priority,
                COALESCE(CAST(payload->>'rerun_priority' AS int), priority)
            ),
            payload = (
                COALESCE(payload, CAST('{}' AS jsonb)) - 'rerun_requested' - 'rerun_priority'
            ) || jsonb_build_object(
                    'inherit_deferrals',
                    COALESCE(CAST(payload->>'inherit_deferrals' AS int), 0) + 1
                ),
            updated_at = now()
        WHERE id = :job_id
          AND status = 'running'
          AND locked_by = :worker_id
          AND attempts = :claimed_attempt
        """
    )
    result = cast(
        CursorResult[Any],
        await session.execute(
            sql,
            {
                "job_id": job_id,
                "worker_id": worker_id,
                "claimed_attempt": claimed_attempt,
                "delay_seconds": delay,
            },
        ),
    )
    return (result.rowcount or 0) > 0


async def reap_stale_leases(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    on_poll_feed_dead_letter: Callable[[uuid.UUID, str], Awaitable[object]] | None = None,
    on_extract_dead_letter: Callable[[uuid.UUID], Awaitable[None]] | None = None,
    on_cluster_dead_letter: (
        Callable[[uuid.UUID, str, dict[str, Any]], Awaitable[None]] | None
    ) = None,
    on_research_dead_letter: (
        Callable[[uuid.UUID, str, dict[str, Any]], Awaitable[None]] | None
    ) = None,
    on_enrich_dead_letter: Callable[[uuid.UUID, str], Awaitable[None]] | None = None,
    on_audio_dead_letter: Callable[[uuid.UUID, str, str], Awaitable[None]] | None = None,
    run_window_minutes: int | None = None,
    exclude_window_run_ids: Sequence[uuid.UUID] = (),
) -> ReapResult:
    """Reclaim expired running leases under LOCK_REAPER and invoke stage dead-letter hooks."""
    requeued = 0
    dead_lettered = 0
    orphaned_runs_swept = 0
    effective_window_minutes = (
        run_window_minutes
        if run_window_minutes is not None
        else get_settings().worker_run_window_minutes
    )
    dead_poll_feeds: list[uuid.UUID] = []
    dead_extract_items: list[uuid.UUID] = []
    dead_cluster_items: list[tuple[uuid.UUID, dict[str, Any]]] = []
    dead_research_items: list[tuple[uuid.UUID, dict[str, Any]]] = []
    dead_enrich_items: list[uuid.UUID] = []
    dead_audio_items: list[tuple[uuid.UUID, str]] = []

    async with session_factory() as session:
        locked = await try_advisory_xact_lock(session, LOCK_REAPER)
        if not locked:
            await session.rollback()
            return ReapResult(0, 0, (), (), (), (), ())

        rows = (
            (
                await session.execute(
                    sa.select(Job)
                    .where(Job.status == "running", Job.lease_expires_at < sa.func.now())
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )

        for job in rows:
            if job.attempts < job.max_attempts:
                delay_secs = int(compute_job_retry_delay(job.attempts).total_seconds())
                await session.execute(
                    sa.update(Job)
                    .where(Job.id == job.id)
                    .values(
                        status="queued",
                        locked_by=None,
                        locked_at=None,
                        started_at=None,
                        lease_expires_at=None,
                        heartbeat_at=None,
                        run_after=sa.func.now()
                        + sa.func.make_interval(0, 0, 0, 0, 0, 0, delay_secs),
                        priority=_requeue_priority_expr(),
                        payload=_strip_rerun_payload_expr(),
                        last_error=LEASE_EXPIRED_ERROR,
                        updated_at=sa.func.now(),
                    )
                )
                requeued += 1
            else:
                await session.execute(
                    sa.update(Job)
                    .where(Job.id == job.id)
                    .values(
                        status="failed",
                        finished_at=sa.func.now(),
                        last_error=LEASE_EXPIRED_ERROR,
                        updated_at=sa.func.now(),
                    )
                )
                dead_lettered += 1
                if job.job_type == "poll_feed" and job.feed_id is not None:
                    dead_poll_feeds.append(job.feed_id)
                elif job.job_type == "extract_content" and job.item_id is not None:
                    dead_extract_items.append(job.item_id)
                elif job.job_type == "cluster_item" and job.item_id is not None:
                    dead_cluster_items.append(
                        (job.item_id, dict(job.payload) if isinstance(job.payload, dict) else {})
                    )
                elif job.job_type == "mini_research" and job.item_id is not None:
                    dead_research_items.append(
                        (job.item_id, dict(job.payload) if isinstance(job.payload, dict) else {})
                    )
                elif job.job_type == "enrich_item" and job.item_id is not None:
                    dead_enrich_items.append(job.item_id)
                elif (
                    job.job_type in ("fetch_audio", "transcribe_audio") and job.item_id is not None
                ):
                    dead_audio_items.append((job.item_id, job.job_type))

        try:
            async with session.begin_nested():
                orphaned_runs_swept = await sweep_orphaned_window_runs(
                    session,
                    window_minutes=effective_window_minutes,
                    grace_minutes=ORPHAN_WINDOW_GRACE_MINUTES,
                    exclude_run_ids=exclude_window_run_ids,
                )
        except Exception:
            logger.exception("Orphaned daemon run-window sweep failed; lease reaping preserved")
            orphaned_runs_swept = 0

        await session.commit()

    # Invoke stage dead-letter hooks in fresh transactions
    if on_poll_feed_dead_letter is not None:
        for feed_id in dead_poll_feeds:
            await on_poll_feed_dead_letter(feed_id, LEASE_EXPIRED_ERROR)
    if on_extract_dead_letter is not None:
        for item_id in dead_extract_items:
            await on_extract_dead_letter(item_id)
    if on_cluster_dead_letter is not None:
        handled_cluster_items: set[uuid.UUID] = set()
        for item_id, payload in dead_cluster_items:
            await on_cluster_dead_letter(item_id, LEASE_EXPIRED_ERROR, payload)
            handled_cluster_items.add(item_id)

        # X-03-F4: Idempotent repair sweep for any previously failed cluster_item whose post-commit
        # dead-letter callback was lost to a crash, SIGKILL, or shutdown timeout. Runs lock-free
        # against jobs so each callback preserves strict items -> clusters -> jobs -> sync_state.
        async with session_factory() as repair_session:
            orphan_rows = (
                await repair_session.execute(
                    sa.text(
                        """
                        SELECT DISTINCT ON (j.item_id)
                               j.item_id,
                               j.last_error,
                               j.payload
                        FROM jobs j
                        JOIN items i ON i.id = j.item_id
                        WHERE j.job_type = 'cluster_item'
                          AND j.status = 'failed'
                          AND i.cluster_id IS NULL
                          AND NOT (j.item_id = ANY(CAST(:handled_ids AS uuid[])))
                          AND NOT EXISTS (
                              SELECT 1 FROM jobs j2
                              WHERE j2.job_type = 'cluster_item'
                                AND j2.item_id = j.item_id
                                AND j2.status IN ('queued', 'running')
                          )
                        ORDER BY j.item_id, j.id DESC
                        """
                    ),
                    {"handled_ids": list(handled_cluster_items)},
                )
            ).all()
        for orphan_item_id, orphan_err, orphan_payload in orphan_rows:
            orphan_uid = (
                orphan_item_id
                if isinstance(orphan_item_id, uuid.UUID)
                else uuid.UUID(str(orphan_item_id))
            )
            await on_cluster_dead_letter(
                orphan_uid,
                str(orphan_err) if orphan_err else LEASE_EXPIRED_ERROR,
                dict(orphan_payload) if isinstance(orphan_payload, dict) else {},
            )
    if on_research_dead_letter is not None:
        handled_research_items: set[uuid.UUID] = set()
        for item_id, payload in dead_research_items:
            await on_research_dead_letter(item_id, LEASE_EXPIRED_ERROR, payload)
            handled_research_items.add(item_id)

        # C12 / X-03-F4: Idempotent repair sweep for failed mini_research jobs whose post-commit
        # enrich_item chaining was lost to crash/SIGKILL.
        async with session_factory() as repair_session:
            orphan_res_rows = (
                await repair_session.execute(
                    sa.text(
                        """
                        SELECT DISTINCT ON (j.item_id)
                               j.item_id,
                               j.last_error,
                               j.payload
                        FROM jobs j
                        JOIN items i ON i.id = j.item_id
                        JOIN feeds f ON f.id = i.feed_id
                        WHERE j.job_type = 'mini_research'
                          AND j.status = 'failed'
                          AND j.payload->>'entry_id' IS NULL
                          AND f.status = 'active'
                          AND i.state = 'unread'
                          AND NOT (j.item_id = ANY(CAST(:handled_ids AS uuid[])))
                          AND NOT EXISTS (
                              SELECT 1 FROM item_enrichments ie
                              WHERE ie.item_id = j.item_id AND ie.is_current IS TRUE
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM jobs j2
                              WHERE j2.job_type IN ('mini_research', 'enrich_item')
                                AND j2.item_id = j.item_id
                                AND j2.status IN ('queued', 'running')
                          )
                        ORDER BY j.item_id, j.id DESC
                        """
                    ),
                    {"handled_ids": list(handled_research_items)},
                )
            ).all()
        for orphan_item_id, orphan_err, orphan_payload in orphan_res_rows:
            orphan_uid = (
                orphan_item_id
                if isinstance(orphan_item_id, uuid.UUID)
                else uuid.UUID(str(orphan_item_id))
            )
            await on_research_dead_letter(
                orphan_uid,
                str(orphan_err) if orphan_err else LEASE_EXPIRED_ERROR,
                dict(orphan_payload) if isinstance(orphan_payload, dict) else {},
            )
    if on_enrich_dead_letter is not None:
        for item_id in dead_enrich_items:
            await on_enrich_dead_letter(item_id, LEASE_EXPIRED_ERROR)
    if on_audio_dead_letter is not None:
        for item_id, jtype in dead_audio_items:
            await on_audio_dead_letter(item_id, jtype, LEASE_EXPIRED_ERROR)

    return ReapResult(
        requeued_count=requeued,
        dead_lettered_count=dead_lettered,
        dead_lettered_poll_feeds=tuple(dead_poll_feeds),
        dead_lettered_extract_items=tuple(dead_extract_items),
        dead_lettered_enrich_items=tuple(dead_enrich_items),
        dead_lettered_cluster_items=tuple(iid for iid, _ in dead_cluster_items),
        dead_lettered_research_items=tuple(iid for iid, _ in dead_research_items),
        dead_lettered_audio_items=tuple(dead_audio_items),
        orphaned_runs_swept=orphaned_runs_swept,
    )


async def retry_dead_letter_job(session: AsyncSession, job_id: int) -> Job | None:
    """Requeue a dead-letter job; raises ActiveJobCollisionError if an active duplicate exists."""
    job_meta = (
        await session.execute(
            sa.select(Job.id, Job.job_type, Job.dedupe_key).where(
                Job.id == job_id,
                Job.status == "failed",
            )
        )
    ).one_or_none()
    if job_meta is None:
        return None

    try:
        async with session.begin_nested():
            updated = (
                await session.execute(
                    sa.update(Job)
                    .where(Job.id == job_id, Job.status == "failed")
                    .values(
                        status="queued",
                        attempts=0,
                        run_after=sa.func.now(),
                        locked_by=None,
                        locked_at=None,
                        started_at=None,
                        lease_expires_at=None,
                        heartbeat_at=None,
                        finished_at=None,
                        last_error=None,
                        updated_at=sa.func.now(),
                    )
                    .returning(Job)
                )
            ).scalar_one_or_none()
            await session.flush()
    except IntegrityError as exc:
        active_id = (
            await session.execute(
                sa.select(Job.id).where(
                    Job.job_type == job_meta.job_type,
                    Job.dedupe_key == job_meta.dedupe_key,
                    Job.status.in_(("queued", "running")),
                )
            )
        ).scalar_one_or_none()
        raise ActiveJobCollisionError(active_id) from exc

    return updated


async def dismiss_dead_letter_job(session: AsyncSession, job_id: int) -> bool:
    """Delete an acknowledged dead-letter job."""
    result = cast(
        CursorResult[Any],
        await session.execute(sa.delete(Job).where(Job.id == job_id, Job.status == "failed")),
    )
    return (result.rowcount or 0) > 0


def compute_queue_wait_ms(job: Job, now: datetime | None = None) -> int:
    """Compute non-negative queue wait duration in milliseconds."""
    started = job.started_at or now or datetime.now(UTC)
    delta: timedelta = started - job.run_after
    return max(0, int(delta.total_seconds() * 1000))
