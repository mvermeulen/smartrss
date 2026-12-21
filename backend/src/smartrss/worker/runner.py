"""Worker execution modes: continuous daemon and cron-friendly one-shot batch mode (§8.3, 1d §6)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import math
import os
import signal
import socket
import time
import uuid
from collections import deque
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TypedDict

import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss.audio.cache import evict_audio_cache
from smartrss.audio.transcriber import TranscriberAdapter
from smartrss.config import Settings, get_settings
from smartrss.db.models import Job
from smartrss.db.schema_version import DEFAULT_SCHEMA_CACHE_SECONDS, SchemaVersionChecker
from smartrss.jobs.locks import (
    LOCK_REAPER,
    LOCK_RUN_ONCE,
    advisory_session_lock,
    try_advisory_xact_lock,
)
from smartrss.jobs.metrics import (
    checkpoint_pipeline_run,
    create_pipeline_run,
    finalize_pipeline_run,
    finalize_pipeline_run_fenced,
    insert_finalized_pipeline_run,
    sweep_orphaned_window_runs,
)
from smartrss.jobs.queue import (
    DEFAULT_LEASE_SECONDS,
    ReapResult,
    claim_next_job,
    complete_job,
    compute_queue_wait_ms,
    enqueue_job,
    fail_job,
    heartbeat_job,
    reap_stale_leases,
    release_job_on_shutdown,
)
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.prompts import ensure_default_prompts
from smartrss.security.safe_http import DomainRateLimiter, SafeHttpClient
from smartrss.worker.llm_slot import (
    LLM_JOB_TYPES,
    LLMCircuitBreaker,
    LLMSlotOnceResult,
    load_effective_llm_config,
    run_llm_daemon_loop,
    run_llm_once_slot,
)
from smartrss.worker.scheduler import dispatch_due_jobs, run_scheduler_tick
from smartrss.worker.stages.cluster_item import handle_reaped_cluster_dead_letter
from smartrss.worker.stages.enrich_item import mark_enrich_item_failed
from smartrss.worker.stages.expire_items import run_expire_items
from smartrss.worker.stages.extract_content import (
    TransientExtractionError,
    mark_extract_content_failed,
    run_extract_content,
)
from smartrss.worker.stages.fetch_audio import (
    handle_fetch_audio_unexpected_error,
    handle_reaped_audio_dead_letter,
    run_fetch_audio,
)
from smartrss.worker.stages.maintenance import run_retention_cleanup
from smartrss.worker.stages.mini_research import (
    handle_reaped_research_dead_letter,
    run_mini_research,
)
from smartrss.worker.stages.poll_feed import (
    PollFeedUnexpectedError,
    record_poll_feed_unexpected_failure,
    run_poll_feed,
)

logger = logging.getLogger(__name__)

IO_JOB_TYPES: tuple[str, ...] = (
    "poll_feed",
    "extract_content",
    "mini_research",
    "fetch_audio",
    "expire_items",
    "retention_cleanup",
)
ALL_1A_JOB_TYPES: tuple[str, ...] = IO_JOB_TYPES
ALL_1D_JOB_TYPES: tuple[str, ...] = IO_JOB_TYPES + LLM_JOB_TYPES
ALL_1E_JOB_TYPES: tuple[str, ...] = ALL_1D_JOB_TYPES

STAGE_TO_JOB_TYPES: dict[str, tuple[str, ...]] = {
    "all": ALL_1E_JOB_TYPES,
    "poll": ("poll_feed",),
    "extract": ("extract_content",),
    "cluster": ("cluster_item",),
    "research": ("mini_research",),
    "audio": ("fetch_audio", "transcribe_audio", "ground_digest_transcript"),
    "enrich": (
        "enrich_item",
        "enrich_digest_entry",
        "refresh_digest_coverage",
        "ground_digest_transcript",
    ),
    "expire": ("expire_items",),
    "maintenance": ("retention_cleanup",),
}

HEARTBEAT_INTERVAL_SECONDS = 30.0
REAPER_INTERVAL_SECONDS = 60.0
EXPIRE_DISPATCH_INTERVAL_SECONDS = 3600.0
SHUTDOWN_GRACE_SECONDS = 30.0
RUN_WINDOW_CHECKPOINT_SECONDS = 60.0
RUN_WINDOW_PENDING_CAP_HOURS = 24
RUN_WINDOW_TASK_STOP_TIMEOUT_SECONDS = 1.5
RUN_WINDOW_TASK_CANCEL_TIMEOUT_SECONDS = 0.5
RUN_WINDOW_PREDRAIN_CHECKPOINT_TIMEOUT_SECONDS = 1.0
RUN_WINDOW_CANCEL_GATHER_TIMEOUT_SECONDS = 2.0
RUN_WINDOW_INFLIGHT_RELEASE_TIMEOUT_SECONDS = 2.0
RUN_WINDOW_SHUTDOWN_FINALIZE_TIMEOUT_SECONDS = 2.0
RUN_WINDOW_TEARDOWN_TIMEOUT_SECONDS = 0.5


def floor_to_window(ts: datetime, window_minutes: int) -> datetime:
    """Floor a timezone-aware timestamp to the aligned UTC window boundary (DW-D01)."""
    if ts.tzinfo is None:
        raise ValueError("ts must be timezone-aware")
    utc = ts.astimezone(UTC)
    minutes_since_midnight = utc.hour * 60 + utc.minute
    floored_minute = (minutes_since_midnight // window_minutes) * window_minutes
    return utc.replace(
        hour=floored_minute // 60,
        minute=floored_minute % 60,
        second=0,
        microsecond=0,
    )


def next_window_end(ts: datetime, window_minutes: int) -> datetime:
    """Return the exclusive UTC upper boundary (> ts) for the window containing ts (DW-D01)."""
    return floor_to_window(ts, window_minutes) + timedelta(minutes=window_minutes)


def max_pending_finalizes(window_minutes: int) -> int:
    """Bounded FIFO cap covering 24h of windows (minimum 3; e.g. 24 at W=60, 288 at W=5, L4)."""
    return max(3, math.ceil((RUN_WINDOW_PENDING_CAP_HOURS * 60) / window_minutes))


@dataclass(slots=True)
class _RunCounters:
    feeds_polled: int = 0
    feeds_not_modified: int = 0
    items_polled: int = 0
    items_extracted: int = 0
    items_clustered: int = 0
    items_researched: int = 0
    items_enriched: int = 0
    total_llm_ms: int = 0
    audio_fetched: int = 0
    audio_transcribed: int = 0
    total_audio_gpu_ms: int = 0
    jobs_failed: int = 0


class _CounterKwargs(TypedDict):
    feeds_polled: int
    feeds_not_modified: int
    items_polled: int
    items_extracted: int
    items_clustered: int
    items_researched: int
    items_enriched: int
    jobs_failed: int
    total_llm_ms: int
    audio_fetched: int
    audio_transcribed: int
    total_audio_gpu_ms: int


def _counter_finalize_kwargs(counters: _RunCounters) -> _CounterKwargs:
    """Single source of truth mapping all _RunCounters fields to pipeline_runs columns."""
    return {
        "feeds_polled": counters.feeds_polled,
        "feeds_not_modified": counters.feeds_not_modified,
        "items_polled": counters.items_polled,
        "items_extracted": counters.items_extracted,
        "items_clustered": counters.items_clustered,
        "items_researched": counters.items_researched,
        "items_enriched": counters.items_enriched,
        "jobs_failed": counters.jobs_failed,
        "total_llm_ms": counters.total_llm_ms,
        "audio_fetched": counters.audio_fetched,
        "audio_transcribed": counters.audio_transcribed,
        "total_audio_gpu_ms": counters.total_audio_gpu_ms,
    }


def format_window_notes(notes: Iterable[str], checkpoint_failures: int = 0) -> str | None:
    """Format sorted, '; '-joined daemon window notes (or None if empty)."""
    parts = {n for n in notes if n}
    if checkpoint_failures > 0:
        parts.add(f"checkpoint_failed={checkpoint_failures}")
    if not parts:
        return None
    return "; ".join(sorted(parts))


def compute_window_status(counters: _RunCounters, notes: Collection[str]) -> str:
    """Determine scheduler_window status at normal rollover per design §5.4."""
    if (
        counters.jobs_failed > 0
        or "llm_breaker_open" in notes
        or "worker_shutdown" in notes
        or "schema_behind" in notes
    ):
        return "partial"
    return "completed"


@dataclass(frozen=True, slots=True)
class _WindowSnapshot:
    snapshot_id: uuid.UUID
    run_id: uuid.UUID | None
    started_at: datetime
    finished_at: datetime
    counters: _RunCounters
    stages: tuple[str, ...]
    notes: frozenset[str]
    checkpoint_failures: int


@dataclass(slots=True)
class _PendingFinalize:
    snapshot: _WindowSnapshot
    failures: int = 0


@dataclass(slots=True)
class _DaemonRunWindow:
    window_minutes: int
    window_started_at: datetime
    window_end: datetime
    run_id: uuid.UUID | None = None
    startup_sweep_done: bool = False
    schema_behind_since: datetime | None = None
    counters: _RunCounters = field(default_factory=_RunCounters)
    stages_seen: set[str] = field(default_factory=set)
    notes: set[str] = field(default_factory=set)
    checkpoint_failures: int = 0
    pending_finalizes: deque[_PendingFinalize] = field(default_factory=deque)

    def has_nonzero_counters(self) -> bool:
        return any(getattr(self.counters, f.name) != 0 for f in dataclasses.fields(_RunCounters))

    def owned_run_ids(self) -> tuple[uuid.UUID, ...]:
        """All pipeline_runs IDs actively owned by this live daemon (current + pending)."""
        ids: list[uuid.UUID] = []
        if self.run_id is not None:
            ids.append(self.run_id)
        for entry in self.pending_finalizes:
            if entry.snapshot.run_id is not None:
                ids.append(entry.snapshot.run_id)
        return tuple(ids)

    def format_notes(self) -> str | None:
        return format_window_notes(self.notes, self.checkpoint_failures)

    def snapshot_and_reset(
        self,
        now: datetime,
        *,
        queue_pending: bool = True,
        snapshot_finished_at: datetime | None = None,
    ) -> _WindowSnapshot:
        """Atomically copy live window state and zero shared containers in place (no await)."""
        copied_values = {
            f.name: getattr(self.counters, f.name) for f in dataclasses.fields(_RunCounters)
        }
        snap = _WindowSnapshot(
            snapshot_id=uuid.uuid4(),
            run_id=self.run_id,
            started_at=self.window_started_at,
            finished_at=snapshot_finished_at if snapshot_finished_at is not None else now,
            counters=_RunCounters(**copied_values),
            stages=tuple(sorted(self.stages_seen)),
            notes=frozenset(self.notes),
            checkpoint_failures=self.checkpoint_failures,
        )
        for f in dataclasses.fields(_RunCounters):
            setattr(self.counters, f.name, 0)
        self.stages_seen.clear()
        self.notes.clear()
        self.checkpoint_failures = 0
        self.run_id = None
        self.window_started_at = now
        self.window_end = next_window_end(now, self.window_minutes)
        if queue_pending:
            cap = max_pending_finalizes(self.window_minutes)
            if len(self.pending_finalizes) >= cap:
                evicted = self.pending_finalizes.popleft()
                logger.warning(
                    "run_window_finalize_dropped",
                    extra={
                        "run_id": str(evicted.snapshot.run_id)
                        if evicted.snapshot.run_id is not None
                        else None,
                        "snapshot_id": str(evicted.snapshot.snapshot_id),
                        "failures": evicted.failures,
                        "cap": cap,
                    },
                )
                self.checkpoint_failures += max(1, evicted.failures)
            self.pending_finalizes.append(_PendingFinalize(snapshot=snap, failures=0))
        return snap


@dataclass(frozen=True, slots=True)
class RunOnceSummary:
    status: str  # "completed" | "partial" | "failed" | "skipped_locked"
    exit_code: int
    run_id: str | None = None
    stages: list[str] | None = None
    duration_ms: int = 0
    feeds_polled: int = 0
    feeds_not_modified: int = 0
    items_ingested: int = 0
    items_polled: int = 0
    items_extracted: int = 0
    items_clustered: int = 0
    items_researched: int = 0
    items_enriched: int = 0
    total_llm_ms: int = 0
    audio_fetched: int = 0
    audio_transcribed: int = 0
    total_audio_gpu_ms: int = 0
    jobs_failed: int = 0
    jobs_deferred: int = 0
    reaped_requeued: int = 0
    reaped_dead_lettered: int = 0
    notes: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def make_worker_id(prefix: str = "worker") -> str:
    return f"{prefix}:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


async def _heartbeat_loop(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    worker_id: str,
    claimed_attempt: int,
    interval_seconds: float = HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> None:
    """Periodically renew job lease; survives transient DB errors until lease is lost (I-02)."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            async with session_factory() as session:
                ok = await heartbeat_job(
                    session,
                    job_id=job_id,
                    worker_id=worker_id,
                    claimed_attempt=claimed_attempt,
                    lease_seconds=lease_seconds,
                )
                await session.commit()
                if not ok:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Heartbeat renewal failed; will retry",
                extra={"job_id": job_id, "worker_id": worker_id},
            )


async def execute_claimed_job(
    session_factory: async_sessionmaker[AsyncSession],
    http_client: SafeHttpClient,
    rate_limiter: DomainRateLimiter,
    *,
    job: Job,
    worker_id: str,
    counters: _RunCounters | None = None,
    heartbeat_interval: float = HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> None:
    """Execute a single claimed I/O job with heartbeat renewal and lease-fenced completion."""
    claimed_attempt = job.attempts
    queue_wait_ms = compute_queue_wait_ms(job)
    started_monotonic = time.monotonic()

    hb_task = asyncio.create_task(
        _heartbeat_loop(
            session_factory,
            job_id=job.id,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            interval_seconds=heartbeat_interval,
            lease_seconds=lease_seconds,
        )
    )

    is_backfill = bool((job.payload or {}).get("is_backfill", False))
    force_enrich = bool((job.payload or {}).get("force_enrich", False))
    try:
        metric_status = "ok"
        metric_outcome: str | None = None
        http_status: int | None = None
        repoll_feed_id: uuid.UUID | None = None
        if job.job_type == "poll_feed":
            assert job.feed_id is not None
            outcome = await run_poll_feed(
                session_factory,
                http_client,
                feed_id=job.feed_id,
                run_id=job.run_id,
            )
            metric_status = outcome.metric_status
            metric_outcome = outcome.outcome
            http_status = outcome.http_status
            if outcome.repoll_needed:
                repoll_feed_id = job.feed_id
            if counters is not None:
                counters.items_polled += outcome.items_ingested
                if outcome.metric_status == "ok":
                    counters.feeds_polled += 1
                if outcome.outcome == "not_modified":
                    counters.feeds_not_modified += 1
        elif job.job_type == "extract_content":
            assert job.item_id is not None
            ext_outcome = await run_extract_content(
                session_factory,
                http_client,
                rate_limiter,
                item_id=job.item_id,
                is_backfill=is_backfill,
                force_enrich=force_enrich,
                run_id=job.run_id,
            )
            metric_status = ext_outcome.metric_status
            if counters is not None and ext_outcome.extraction_status == "ok":
                counters.items_extracted += 1
        elif job.job_type == "mini_research":
            res_outcome = await run_mini_research(
                session_factory,
                http_client,
                rate_limiter,
                job=job,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                run_id=job.run_id,
            )
            if counters is not None and res_outcome.metric_status == "ok":
                counters.items_researched += 1
            if res_outcome.completed_atomically:
                return
            metric_status = res_outcome.metric_status
        elif job.job_type == "fetch_audio":
            audio_outcome = await run_fetch_audio(
                session_factory,
                http_client,
                rate_limiter,
                job,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                run_id=job.run_id,
            )
            if counters is not None:
                if audio_outcome.status in ("ok", "cache_hit"):
                    counters.audio_fetched += 1
                elif audio_outcome.status == "failed":
                    counters.jobs_failed += 1
            return
        elif job.job_type == "expire_items":
            await run_expire_items(session_factory)
        elif job.job_type == "retention_cleanup":
            async with session_factory() as session:
                await run_retention_cleanup(session)
                await session.commit()
            try:
                async with session_factory() as evict_session:
                    await evict_audio_cache(evict_session, env_settings=get_settings())
            except Exception:
                logger.warning(
                    "Audio cache eviction during retention_cleanup failed", exc_info=True
                )
        else:
            raise ValueError(f"Unknown job_type: {job.job_type!r}")

        duration_ms = int((time.monotonic() - started_monotonic) * 1000)
        async with session_factory() as session:
            completed = await complete_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status=metric_status,
                metric_outcome=metric_outcome,
                http_status=http_status,
                feed_id=job.feed_id,
                item_id=job.item_id,
                run_id=job.run_id,
            )
            if completed and repoll_feed_id is not None:
                # I-04: Re-enqueue poll for newly edited feed_url after closing running job
                await enqueue_job(
                    session,
                    job_type="poll_feed",
                    dedupe_key=f"feed:{repoll_feed_id}",
                    feed_id=repoll_feed_id,
                    run_id=job.run_id,
                    priority=10,
                    bump_existing=True,
                )
            await session.commit()
    except asyncio.CancelledError:
        raise
    except TransientExtractionError as exc:
        duration_ms = int((time.monotonic() - started_monotonic) * 1000)
        if counters is not None:
            counters.jobs_failed += 1
        async with session_factory() as session:
            fenced_ok, dead_lettered = await fail_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=str(exc),
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                feed_id=job.feed_id,
                item_id=job.item_id,
                run_id=job.run_id,
            )
            await session.commit()
        if fenced_ok and dead_lettered and job.item_id is not None:
            await mark_extract_content_failed(
                session_factory,
                job.item_id,
                is_backfill=is_backfill,
                force_enrich=force_enrich,
                run_id=job.run_id,
            )
    except Exception as exc:
        logger.exception("Unhandled error in job %s (%s)", job.id, job.job_type)
        duration_ms = int((time.monotonic() - started_monotonic) * 1000)
        if counters is not None:
            counters.jobs_failed += 1
        poll_url: str | None = None
        if isinstance(exc, PollFeedUnexpectedError):
            poll_url = exc.feed_url
            err_str = str(exc)
        else:
            err_str = f"{type(exc).__name__}: {exc}"
        async with session_factory() as session:
            fenced_ok, dead_lettered = await fail_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=err_str,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                feed_id=job.feed_id,
                item_id=job.item_id,
                run_id=job.run_id,
            )
            await session.commit()
        if fenced_ok:
            if job.job_type == "poll_feed" and job.feed_id is not None:
                repoll = await record_poll_feed_unexpected_failure(
                    session_factory, job.feed_id, err_str, expected_feed_url=poll_url
                )
                if repoll:
                    # I-04: feed_url was edited mid-poll; poll the new URL promptly
                    async with session_factory() as session:
                        await enqueue_job(
                            session,
                            job_type="poll_feed",
                            dedupe_key=f"feed:{job.feed_id}",
                            feed_id=job.feed_id,
                            run_id=job.run_id,
                            priority=10,
                            bump_existing=True,
                        )
                        await session.commit()
            elif job.job_type == "extract_content" and dead_lettered and job.item_id is not None:
                await mark_extract_content_failed(
                    session_factory,
                    job.item_id,
                    is_backfill=is_backfill,
                    force_enrich=force_enrich,
                    run_id=job.run_id,
                )
            elif job.job_type == "mini_research" and dead_lettered and job.item_id is not None:
                await handle_reaped_research_dead_letter(
                    session_factory,
                    job.item_id,
                    err_str,
                    dict(job.payload) if isinstance(job.payload, dict) else {},
                )
            elif job.job_type == "fetch_audio" and job.item_id is not None:
                await handle_fetch_audio_unexpected_error(
                    session_factory,
                    job.item_id,
                    err_str,
                    dead_lettered=dead_lettered,
                )
    finally:
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await hb_task


async def _count_ready_running_and_deferred(
    session: AsyncSession,
    *,
    job_types: Sequence[str],
    worker_prefix: str,
    feed_id: uuid.UUID | None = None,
    gated_job_types: Sequence[str] = (),
) -> tuple[int, int]:
    """Return (ready_or_own_running, deferred_count) scoped to this invocation (I-03, W-04).

    Gated job types (e.g. enrich_item when LLM is unconfigured/paused/busy) are excluded from
    ready_or_own_running and counted as deferred so run-once exits cleanly instead of spinning.
    """
    if not job_types:
        return 0, 0

    gated_set = set(gated_job_types)
    active_types = [jt for jt in job_types if jt not in gated_set]

    base_conds: list[sa.ColumnElement[bool]] = [Job.job_type.in_(job_types)]
    if feed_id is not None:
        base_conds.append(Job.feed_id == feed_id)

    own_like = f"{worker_prefix}:%"

    if active_types:
        ready_or_own_running = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(Job)
                .where(
                    Job.job_type.in_(active_types),
                    *([Job.feed_id == feed_id] if feed_id is not None else []),
                    sa.or_(
                        sa.and_(Job.status == "running", Job.locked_by.like(own_like)),
                        sa.and_(Job.status == "queued", Job.run_after <= sa.func.now()),
                    ),
                )
            )
        ).scalar_one()
    else:
        ready_or_own_running = 0

    deferred_conds: list[sa.ColumnElement[bool]] = [
        sa.and_(Job.status == "queued", Job.run_after > sa.func.now()),
        sa.and_(
            Job.status == "running",
            sa.or_(
                Job.locked_by.is_(None),
                sa.not_(Job.locked_by.like(own_like)),
            ),
        ),
    ]
    if gated_set:
        deferred_conds.append(
            sa.and_(
                Job.job_type.in_(list(gated_set)),
                Job.status == "queued",
                Job.run_after <= sa.func.now(),
            )
        )

    deferred = (
        await session.execute(
            sa.select(sa.func.count()).select_from(Job).where(*base_conds, sa.or_(*deferred_conds))
        )
    ).scalar_one()

    return int(ready_or_own_running), int(deferred)


async def _reap_stale_leases_with_handlers(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_window_minutes: int | None = None,
    exclude_window_run_ids: Sequence[uuid.UUID] = (),
) -> ReapResult:
    """Single shared reaper invocation wiring all stage dead-letter callbacks (X-03-F2)."""
    return await reap_stale_leases(
        session_factory,
        on_poll_feed_dead_letter=lambda fid, err: record_poll_feed_unexpected_failure(
            session_factory, fid, err
        ),
        on_extract_dead_letter=lambda iid: mark_extract_content_failed(session_factory, iid),
        on_cluster_dead_letter=partial(handle_reaped_cluster_dead_letter, session_factory),
        on_research_dead_letter=partial(handle_reaped_research_dead_letter, session_factory),
        on_enrich_dead_letter=lambda iid, err: mark_enrich_item_failed(
            session_factory, iid, error_message=err
        ),
        on_audio_dead_letter=partial(handle_reaped_audio_dead_letter, session_factory),
        run_window_minutes=run_window_minutes,
        exclude_window_run_ids=exclude_window_run_ids,
    )


async def run_worker_once(
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    http_client: SafeHttpClient,
    *,
    stage: str = "all",
    feed_id: uuid.UUID | None = None,
    force_poll: bool = False,
    max_duration_seconds: float = 1800.0,
    concurrency: int = 4,
    rate_limiter: DomainRateLimiter | None = None,
    llm_adapter: LLMAdapter | None = None,
    transcriber_adapter: TranscriberAdapter | None = None,
    settings: Settings | None = None,
    install_signals: bool = True,
    schema_checker: SchemaVersionChecker | None = None,
) -> RunOnceSummary:
    """Execute a single cron-friendly batch run under LOCK_RUN_ONCE (§8.3, 1d §6.1, §6.5)."""
    if stage not in STAGE_TO_JOB_TYPES:
        raise ValueError(f"Invalid stage: {stage!r}")

    cfg = settings or get_settings()
    job_types = STAGE_TO_JOB_TYPES[stage]
    io_job_types = tuple(jt for jt in job_types if jt not in LLM_JOB_TYPES)
    include_llm = any(jt in LLM_JOB_TYPES for jt in job_types)

    worker_prefix = make_worker_id("run-once")
    limiter = rate_limiter or DomainRateLimiter()
    owns_adapter = llm_adapter is None
    active_adapter = llm_adapter or LLMAdapter(cfg)
    checker = schema_checker or SchemaVersionChecker()

    try:
        async with advisory_session_lock(engine, LOCK_RUN_ONCE) as acquired:
            if not acquired:
                logger.info("worker_run_once_skipped_locked")
                return RunOnceSummary(status="skipped_locked", exit_code=0, stages=list(job_types))

            schema_status = await checker.check(engine, force=True)
            if schema_status.is_behind:
                return RunOnceSummary(
                    status="failed",
                    exit_code=1,
                    stages=list(job_types),
                    notes=(
                        f"schema_behind: current={list(schema_status.current_revisions)}, "
                        f"expected={list(schema_status.expected_revisions)}"
                    ),
                )

            started = time.monotonic()

            # 1. Always run stale-lease reaper first (also sweeps orphaned daemon windows, DW-Q3)
            reap_res = await _reap_stale_leases_with_handlers(
                session_factory,
                run_window_minutes=cfg.worker_run_window_minutes,
            )

            # 2. Create pipeline_runs row & dispatch due I/O jobs
            async with session_factory() as session:
                run = await create_pipeline_run(session, trigger="cron_cli", stages=job_types)
                run_id = run.id
                if io_job_types:
                    await dispatch_due_jobs(
                        session,
                        job_types=io_job_types,
                        feed_id=feed_id,
                        force_poll=force_poll,
                        run_id=run_id,
                        force_maintenance=(stage == "maintenance"),
                    )
                await session.commit()

            counters = _RunCounters()
            timed_out = False
            cancelled_by_signal = False
            deadline = started + max_duration_seconds
            work_changed = asyncio.Event()
            io_done = asyncio.Event()
            active_io_slots = 0

            async def _io_worker_loop(slot_idx: int) -> None:
                nonlocal timed_out, active_io_slots
                slot_worker_id = f"{worker_prefix}:io:{slot_idx}"
                while True:
                    if time.monotonic() >= deadline:
                        timed_out = True
                        work_changed.set()
                        return

                    async with session_factory() as session:
                        job = await claim_next_job(
                            session,
                            worker_id=slot_worker_id,
                            job_types=io_job_types,
                            feed_id=feed_id,
                        )
                        await session.commit()

                    if job is None:
                        work_changed.clear()
                        async with session_factory() as session:
                            ready_or_own, _ = await _count_ready_running_and_deferred(
                                session,
                                job_types=io_job_types,
                                worker_prefix=worker_prefix,
                                feed_id=feed_id,
                            )
                        if ready_or_own == 0 and active_io_slots == 0:
                            return
                        wait_budget = min(0.5, max(0.05, deadline - time.monotonic()))
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(work_changed.wait(), timeout=wait_budget)
                        continue

                    active_io_slots += 1
                    try:
                        await execute_claimed_job(
                            session_factory,
                            http_client,
                            limiter,
                            job=job,
                            worker_id=slot_worker_id,
                            counters=counters,
                        )
                    except asyncio.CancelledError:
                        async with session_factory() as session:
                            await release_job_on_shutdown(
                                session,
                                job_id=job.id,
                                worker_id=slot_worker_id,
                                claimed_attempt=job.attempts,
                            )
                            await session.commit()
                        raise
                    finally:
                        active_io_slots -= 1
                        work_changed.set()

            io_tasks: list[asyncio.Task[object]] = []
            if io_job_types:
                io_tasks = [
                    asyncio.create_task(_io_worker_loop(i)) for i in range(max(1, concurrency))
                ]
            else:
                io_done.set()

            async def _io_coordinator() -> None:
                if not io_tasks:
                    return
                try:
                    await asyncio.gather(*io_tasks)
                finally:
                    io_done.set()
                    work_changed.set()

            all_tasks: list[asyncio.Task[object]] = []
            io_coord_task: asyncio.Task[object] | None = None
            if io_tasks:
                io_coord_task = asyncio.create_task(_io_coordinator())
                all_tasks.append(io_coord_task)

            llm_job_types = tuple(jt for jt in job_types if jt in LLM_JOB_TYPES)
            llm_task: asyncio.Task[LLMSlotOnceResult] | None = None
            if include_llm:
                llm_task = asyncio.create_task(
                    run_llm_once_slot(
                        engine,
                        session_factory,
                        active_adapter,
                        worker_id=f"{worker_prefix}:llm:0",
                        deadline=deadline,
                        work_changed=work_changed,
                        io_done=io_done,
                        allowed_job_types=llm_job_types,
                        feed_id=feed_id,
                        settings=cfg,
                        transcriber_adapter=transcriber_adapter,
                        counters=counters,
                    )
                )
                all_tasks.append(llm_task)

            loop = asyncio.get_running_loop()
            installed_sigs: list[signal.Signals] = []
            if install_signals:

                def _cancel_workers() -> None:
                    nonlocal cancelled_by_signal
                    cancelled_by_signal = True
                    for task in [*io_tasks, *all_tasks]:
                        task.cancel()

                for sig in (signal.SIGTERM, signal.SIGINT):
                    with contextlib.suppress(NotImplementedError, RuntimeError):
                        loop.add_signal_handler(sig, _cancel_workers)
                        installed_sigs.append(sig)

            llm_gate_reason: str | None = None
            llm_gated_types: tuple[str, ...] = ()
            try:
                remaining = max(0.1, deadline - time.monotonic())
                done, pending = await asyncio.wait(all_tasks, timeout=remaining)
                if pending:
                    timed_out = True
                    for task in [*io_tasks, *pending]:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    if task.cancelled():
                        continue
                    exc = task.exception()
                    if exc is not None:
                        raise exc
                if llm_task is not None and llm_task.done() and not llm_task.cancelled():
                    llm_res = llm_task.result()
                    llm_gate_reason = llm_res.gate_reason
                    llm_gated_types = llm_res.gated_job_types
                    if llm_res.timed_out:
                        timed_out = True
            except Exception as exc:
                fatal_notes = f"Fatal error: {type(exc).__name__}: {exc}"
                async with session_factory() as session:
                    await finalize_pipeline_run(
                        session,
                        run_id=run_id,
                        status="failed",
                        notes=fatal_notes,
                        **_counter_finalize_kwargs(counters),
                    )
                    await session.commit()
                return RunOnceSummary(
                    status="failed",
                    exit_code=1,
                    run_id=str(run_id),
                    stages=list(job_types),
                    duration_ms=int((time.monotonic() - started) * 1000),
                    items_ingested=counters.items_polled,
                    **_counter_finalize_kwargs(counters),
                    reaped_requeued=reap_res.requeued_count,
                    reaped_dead_lettered=reap_res.dead_lettered_count,
                    notes=fatal_notes,
                )
            finally:
                for sig in installed_sigs:
                    loop.remove_signal_handler(sig)

            gated_types: tuple[str, ...] = (
                llm_gated_types
                if llm_gated_types
                else (llm_job_types if llm_gate_reason is not None else ())
            )
            async with session_factory() as session:
                ready_or_own, deferred_count = await _count_ready_running_and_deferred(
                    session,
                    job_types=job_types,
                    worker_prefix=worker_prefix,
                    feed_id=feed_id,
                    gated_job_types=gated_types,
                )
                is_partial = (
                    timed_out
                    or cancelled_by_signal
                    or ready_or_own > 0
                    or counters.jobs_failed > 0
                    or (llm_gate_reason is not None and deferred_count > 0)
                )
                final_status = "partial" if is_partial else "completed"
                notes_parts: list[str] = []
                if llm_gate_reason is not None:
                    notes_parts.append(llm_gate_reason)
                if deferred_count > 0:
                    notes_parts.append(f"jobs_deferred={deferred_count}")
                if timed_out:
                    notes_parts.append("max_duration_reached")
                if cancelled_by_signal:
                    notes_parts.append("cancelled_by_signal")
                notes = "; ".join(notes_parts) if notes_parts else None

                finalized = await finalize_pipeline_run(
                    session,
                    run_id=run_id,
                    status=final_status,
                    notes=notes,
                    **_counter_finalize_kwargs(counters),
                )
                await session.commit()

            return RunOnceSummary(
                status=final_status,
                exit_code=2 if final_status == "partial" else 0,
                run_id=str(run_id),
                stages=list(job_types),
                duration_ms=finalized.duration_ms or 0,
                items_ingested=counters.items_polled,
                **_counter_finalize_kwargs(counters),
                jobs_deferred=deferred_count,
                reaped_requeued=reap_res.requeued_count,
                reaped_dead_lettered=reap_res.dead_lettered_count,
                notes=notes,
            )
    finally:
        if owns_adapter:
            await active_adapter.aclose()


async def _persist_snapshot_finalized(
    session: AsyncSession,
    snap: _WindowSnapshot,
    *,
    extra_checkpoint_failures: int = 0,
    use_db_now: bool = False,
    forced_status: str | None = None,
    extra_notes: Sequence[str] = (),
) -> None:
    """Persist a finalized daemon run-window snapshot (fenced update or idempotent insert)."""
    merged_notes = snap.notes | set(extra_notes)
    total_cp_fail = snap.checkpoint_failures + extra_checkpoint_failures
    final_notes = format_window_notes(merged_notes, total_cp_fail)
    final_status = forced_status or compute_window_status(snap.counters, merged_notes)
    if snap.run_id is not None:
        updated = await finalize_pipeline_run_fenced(
            session,
            run_id=snap.run_id,
            status=final_status,
            stages=list(snap.stages),
            finished_at=None if use_db_now else snap.finished_at,
            notes=final_notes,
            **_counter_finalize_kwargs(snap.counters),
        )
        if updated is None:
            logger.warning(
                "run_window_already_closed",
                extra={"run_id": str(snap.run_id), "status": final_status},
            )
    else:
        await insert_finalized_pipeline_run(
            session,
            run_id=snap.snapshot_id,
            trigger="scheduler_window",
            status=final_status,
            stages=list(snap.stages),
            started_at=snap.started_at,
            finished_at=snap.finished_at,
            notes=final_notes,
            **_counter_finalize_kwargs(snap.counters),
        )


async def _try_startup_orphan_sweep(
    session: AsyncSession,
    window: _DaemonRunWindow,
) -> bool:
    """Attempt single-daemon startup sweep under non-blocking LOCK_REAPER + SAVEPOINT (Q-B, N-3).

    Returns True iff the lock was acquired AND the sweep succeeded without error.
    """
    locked = await try_advisory_xact_lock(session, LOCK_REAPER)
    if not locked:
        return False
    try:
        async with session.begin_nested():
            await sweep_orphaned_window_runs(
                session,
                sweep_all_running=True,
                exclude_run_ids=window.owned_run_ids(),
            )
        return True
    except Exception:
        logger.exception("Startup daemon run-window orphan sweep failed; will retry on next tick")
        return False


async def run_worker_daemon(
    session_factory: async_sessionmaker[AsyncSession],
    http_client: SafeHttpClient,
    *,
    engine: AsyncEngine | None = None,
    concurrency: int = 4,
    poll_interval_seconds: float = 30.0,
    shutdown_event: asyncio.Event | None = None,
    shutdown_grace_seconds: float = SHUTDOWN_GRACE_SECONDS,
    heartbeat_interval_seconds: float = HEARTBEAT_INTERVAL_SECONDS,
    idle_poll_seconds: float = 1.0,
    llm_adapter: LLMAdapter | None = None,
    settings: Settings | None = None,
    schema_checker: SchemaVersionChecker | None = None,
    schema_cache_seconds: float = DEFAULT_SCHEMA_CACHE_SECONDS,
    run_window_checkpoint_seconds: float = RUN_WINDOW_CHECKPOINT_SECONDS,
    reaper_interval_seconds: float = REAPER_INTERVAL_SECONDS,
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    """Run continuous daemon supervisor: scheduler, reaper, run-window, I/O pool + 1 LLM slot."""
    cfg = settings or get_settings()
    stop = shutdown_event or asyncio.Event()
    worker_prefix = make_worker_id("daemon")
    rate_limiter = DomainRateLimiter()
    in_flight: dict[str, tuple[int, int]] = {}  # slot_worker_id -> (job_id, attempt)
    custom_clock = now_fn is not None
    get_now: Callable[[], datetime] = now_fn if now_fn is not None else (lambda: datetime.now(UTC))

    resolved_engine = engine
    if resolved_engine is None:
        bound = session_factory.kw.get("bind")
        if isinstance(bound, AsyncEngine):
            resolved_engine = bound
    if resolved_engine is None:
        raise RuntimeError(
            "run_worker_daemon requires an AsyncEngine via engine= or session_factory bind"
        )

    checker = schema_checker or SchemaVersionChecker(cache_seconds=schema_cache_seconds)
    startup_schema = await checker.check(resolved_engine, force=True)

    # Best-effort prompt seeding on worker startup (skipped when schema is behind, W-06, Y-09)
    if not startup_schema.is_behind:
        try:
            async with session_factory() as session:
                await ensure_default_prompts(session)
                await session.commit()
        except ProgrammingError:
            logger.warning("prompt_seed_skipped_schema_not_ready")
        except Exception:
            logger.exception("Best-effort prompt seeding failed on worker startup")

    owns_adapter = llm_adapter is None
    active_adapter = llm_adapter or LLMAdapter(cfg)
    effective_model = cfg.llm_chat_model
    effective_num_ctx = cfg.llm_num_ctx
    if not startup_schema.is_behind:
        try:
            async with session_factory() as session:
                eff_llm_cfg = await load_effective_llm_config(session, cfg)
                effective_model = eff_llm_cfg.chat_model
                effective_num_ctx = eff_llm_cfg.num_ctx
        except Exception as exc:
            logger.debug("Using default LLM_CHAT_MODEL for startup health check: %s", exc)
    startup_health = await active_adapter.check_llm_health(
        force=True, model=effective_model, num_ctx=effective_num_ctx
    )
    logger.info(
        "llm_startup_health",
        extra={
            "configured": startup_health.configured,
            "runtime": startup_health.runtime,
            "model": startup_health.model_name,
            "status": startup_health.status,
            "error": startup_health.error,
            "warnings": startup_health.warnings,
        },
    )
    embed_startup_health = await active_adapter.check_embed_health(force=True)
    logger.info(
        "embed_startup_health",
        extra={
            "configured": embed_startup_health.configured,
            "enabled": embed_startup_health.enabled,
            "runtime": embed_startup_health.runtime,
            "model": embed_startup_health.model_name,
            "status": embed_startup_health.status,
            "error": embed_startup_health.error,
        },
    )

    # Initialize aligned UTC daemon run window & best-effort startup sweep + open (Q-B, DW-D02)
    start_ts = get_now()
    window = _DaemonRunWindow(
        window_minutes=cfg.worker_run_window_minutes,
        window_started_at=start_ts,
        window_end=next_window_end(start_ts, cfg.worker_run_window_minutes),
        schema_behind_since=start_ts if startup_schema.is_behind else None,
    )

    def _mark_llm_breaker_open() -> None:
        window.notes.add("llm_breaker_open")

    chat_breaker = LLMCircuitBreaker(on_open=_mark_llm_breaker_open)
    embed_breaker = LLMCircuitBreaker(on_open=_mark_llm_breaker_open)

    if not startup_schema.is_behind:
        try:
            async with session_factory() as session:
                swept_ok = await _try_startup_orphan_sweep(session, window)
                initial_run = await create_pipeline_run(
                    session,
                    trigger="scheduler_window",
                    stages=[],
                    started_at=start_ts if custom_clock else None,
                )
                await session.commit()
                # N-1: Update in-memory state inside async with immediately after commit()
                window.run_id = initial_run.id
                if swept_ok:
                    window.startup_sweep_done = True
        except Exception:
            logger.exception("run_window_init_failed")

    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    if shutdown_event is None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, stop.set)
                installed_signals.append(sig)

    async def _scheduler_loop() -> None:
        last_expire_dispatch = 0.0
        while not stop.is_set():
            schema_res = await checker.check(resolved_engine)
            if schema_res.is_behind:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=min(poll_interval_seconds, max(idle_poll_seconds, 0.2)),
                    )
                continue
            now_mono = time.monotonic()
            include_expire = (now_mono - last_expire_dispatch) >= EXPIRE_DISPATCH_INTERVAL_SECONDS
            try:
                async with session_factory() as session:
                    res = await run_scheduler_tick(session, include_hourly_expire=include_expire)
                    await session.commit()
                if res is not None and include_expire:
                    last_expire_dispatch = now_mono
            except Exception:
                logger.exception("Scheduler tick error")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=poll_interval_seconds)

    async def _reaper_loop() -> None:
        while not stop.is_set():
            schema_res = await checker.check(resolved_engine)
            if schema_res.is_behind:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=min(reaper_interval_seconds, max(idle_poll_seconds, 0.2)),
                    )
                continue
            try:
                await _reap_stale_leases_with_handlers(
                    session_factory,
                    run_window_minutes=cfg.worker_run_window_minutes,
                    exclude_window_run_ids=window.owned_run_ids(),
                )
            except Exception:
                logger.exception("Reaper pass error")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=reaper_interval_seconds)

    async def _run_window_loop() -> None:
        """Periodic checkpoint + aligned UTC rollover + FIFO flush loop (DW-D01..DW-D10)."""
        while not stop.is_set():
            try:
                schema_res = await checker.check(resolved_engine)
                if schema_res.is_behind:
                    if window.schema_behind_since is None:
                        window.schema_behind_since = get_now()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            stop.wait(),
                            timeout=min(run_window_checkpoint_seconds, max(idle_poll_seconds, 0.2)),
                        )
                    continue

                now = get_now()
                if window.schema_behind_since is not None:
                    behind_since = window.schema_behind_since
                    window.schema_behind_since = None
                    if (
                        window.run_id is None
                        and not window.stages_seen
                        and not window.has_nonzero_counters()
                    ):
                        # RW-01: Never persist idle schema_behind wait as a completed window;
                        # reset start/end to clear time while carrying checkpoint_failures forward.
                        window.window_started_at = now
                        window.window_end = next_window_end(now, window.window_minutes)
                    else:
                        # RW-01: Runtime schema_behind interrupted an active window.
                        window.notes.add("schema_behind")
                        if now >= window.window_end:
                            effective_end = min(
                                window.window_end,
                                max(window.window_started_at, behind_since),
                            )
                            window.snapshot_and_reset(
                                now,
                                queue_pending=True,
                                snapshot_finished_at=effective_end,
                            )
                            if chat_breaker.is_open or embed_breaker.is_open:
                                window.notes.add("llm_breaker_open")

                if (
                    now < window.window_end
                    and not window.pending_finalizes
                    and window.run_id is not None
                ):
                    wait_s = min(
                        run_window_checkpoint_seconds,
                        max(0.0, (window.window_end - now).total_seconds()),
                    )
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=wait_s)
                    if stop.is_set():
                        break
                    now = get_now()

                # Step A: Rollover capture (zero await, in-place reset, append to FIFO)
                if now >= window.window_end:
                    window.snapshot_and_reset(now, queue_pending=True)
                    if chat_breaker.is_open or embed_breaker.is_open:
                        window.notes.add("llm_breaker_open")

                # Step B: Unified FIFO flush + next-window open
                if window.pending_finalizes:
                    to_flush = list(window.pending_finalizes)
                    is_happy_path = (
                        len(to_flush) == 1
                        and to_flush[0].failures == 0
                        and to_flush[0].snapshot.run_id is not None
                        and "schema_behind" not in to_flush[0].snapshot.notes
                        and not custom_clock
                    )
                    try:
                        async with session_factory() as session:
                            swept_ok = False
                            if not window.startup_sweep_done:
                                swept_ok = await _try_startup_orphan_sweep(session, window)
                            for entry in to_flush:
                                await _persist_snapshot_finalized(
                                    session,
                                    entry.snapshot,
                                    extra_checkpoint_failures=entry.failures,
                                    use_db_now=is_happy_path,
                                )
                            new_run = None
                            if window.run_id is None:
                                new_run = await create_pipeline_run(
                                    session,
                                    trigger="scheduler_window",
                                    stages=sorted(window.stages_seen),
                                    started_at=(
                                        None if is_happy_path else window.window_started_at
                                    ),
                                    notes=window.format_notes(),
                                    **_counter_finalize_kwargs(window.counters),
                                )
                            await session.commit()
                            # N-1: Pop & update state inside async with immediately after commit()
                            for _ in range(len(to_flush)):
                                window.pending_finalizes.popleft()
                            if new_run is not None:
                                window.run_id = new_run.id
                            if swept_ok:
                                window.startup_sweep_done = True
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        for entry in window.pending_finalizes:
                            entry.failures += 1
                        logger.exception(
                            "run_window_finalize_failed",
                            extra={
                                "pending_count": len(window.pending_finalizes),
                                "oldest_failures": (
                                    window.pending_finalizes[0].failures
                                    if window.pending_finalizes
                                    else 0
                                ),
                            },
                        )
                        now_after = get_now()
                        rem = (window.window_end - now_after).total_seconds()
                        retry_wait = (
                            min(run_window_checkpoint_seconds, rem)
                            if rem > 0
                            else run_window_checkpoint_seconds
                        )
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(stop.wait(), timeout=retry_wait)
                    continue

                # Step C: Checkpoint (now < window.window_end and no pending finalizes)
                if window.run_id is None:
                    try:
                        async with session_factory() as session:
                            swept_ok = False
                            if not window.startup_sweep_done:
                                swept_ok = await _try_startup_orphan_sweep(session, window)
                            new_run = await create_pipeline_run(
                                session,
                                trigger="scheduler_window",
                                stages=sorted(window.stages_seen),
                                started_at=window.window_started_at,
                                notes=window.format_notes(),
                                **_counter_finalize_kwargs(window.counters),
                            )
                            await session.commit()
                            window.run_id = new_run.id
                            if swept_ok:
                                window.startup_sweep_done = True
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        window.checkpoint_failures += 1
                        logger.exception("run_window_checkpoint_failed")
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(
                                stop.wait(), timeout=run_window_checkpoint_seconds
                            )
                else:
                    try:
                        async with session_factory() as session:
                            swept_ok = False
                            if not window.startup_sweep_done:
                                swept_ok = await _try_startup_orphan_sweep(session, window)
                            updated = await checkpoint_pipeline_run(
                                session,
                                run_id=window.run_id,
                                stages=sorted(window.stages_seen),
                                notes=window.format_notes(),
                                **_counter_finalize_kwargs(window.counters),
                            )
                            if not updated:
                                lost_id = window.run_id
                                logger.warning(
                                    "run_window_row_lost_reopening",
                                    extra={"lost_run_id": str(lost_id)},
                                )
                                now_reopen = get_now()
                                window.snapshot_and_reset(now_reopen, queue_pending=False)
                                if chat_breaker.is_open or embed_breaker.is_open:
                                    window.notes.add("llm_breaker_open")
                                reopened = await create_pipeline_run(
                                    session,
                                    trigger="scheduler_window",
                                    stages=sorted(window.stages_seen),
                                    started_at=window.window_started_at if custom_clock else None,
                                    notes=window.format_notes(),
                                    **_counter_finalize_kwargs(window.counters),
                                )
                                await session.commit()
                                window.run_id = reopened.id
                                if swept_ok:
                                    window.startup_sweep_done = True
                            else:
                                await session.commit()
                                if swept_ok:
                                    window.startup_sweep_done = True
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        window.checkpoint_failures += 1
                        logger.exception("run_window_checkpoint_failed")
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(
                                stop.wait(), timeout=run_window_checkpoint_seconds
                            )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Transient error in run-window loop; continuing (L1)")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=run_window_checkpoint_seconds)

    async def _io_worker_loop(slot_idx: int) -> None:
        slot_worker_id = f"{worker_prefix}:io:{slot_idx}"
        while not stop.is_set():
            schema_res = await checker.check(resolved_engine)
            if schema_res.is_behind:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
                continue
            job: Job | None = None
            try:
                async with session_factory() as session:
                    job = await claim_next_job(
                        session,
                        worker_id=slot_worker_id,
                        job_types=IO_JOB_TYPES,
                    )
                    await session.commit()
            except Exception:
                logger.exception("Error claiming job")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
                continue

            if job is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
                continue

            in_flight[slot_worker_id] = (job.id, job.attempts)
            window.stages_seen.add(job.job_type)
            keep_in_flight = False
            try:
                await execute_claimed_job(
                    session_factory,
                    http_client,
                    rate_limiter,
                    job=job,
                    worker_id=slot_worker_id,
                    counters=window.counters,
                    heartbeat_interval=heartbeat_interval_seconds,
                )
            except asyncio.CancelledError:
                keep_in_flight = True
                async with session_factory() as session:
                    await release_job_on_shutdown(
                        session,
                        job_id=job.id,
                        worker_id=slot_worker_id,
                        claimed_attempt=job.attempts,
                    )
                    await session.commit()
                keep_in_flight = False
                raise
            except Exception:
                logger.exception(
                    "Transient error executing job %s in slot %s; slot continuing",
                    job.id,
                    slot_worker_id,
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
            finally:
                if not keep_in_flight:
                    in_flight.pop(slot_worker_id, None)

    sched_task = asyncio.create_task(_scheduler_loop())
    reaper_task = asyncio.create_task(_reaper_loop())
    run_window_task = asyncio.create_task(_run_window_loop())
    io_tasks = [asyncio.create_task(_io_worker_loop(i)) for i in range(max(1, concurrency))]
    llm_task = asyncio.create_task(
        run_llm_daemon_loop(
            resolved_engine,
            session_factory,
            active_adapter,
            worker_id=f"{worker_prefix}:llm:0",
            stop=stop,
            settings=cfg,
            in_flight=in_flight,
            breaker=chat_breaker,
            embed_breaker=embed_breaker,
            idle_poll_seconds=idle_poll_seconds,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            schema_checker=checker,
            counters=window.counters,
            stages_seen=window.stages_seen,
            notes=window.notes,
        )
    )
    stop_task = asyncio.create_task(stop.wait())

    async def _pre_drain_checkpoint() -> None:
        if window.run_id is None:
            return
        schema_res = await checker.check(resolved_engine)
        if schema_res.is_behind:
            return
        async with session_factory() as session:
            await checkpoint_pipeline_run(
                session,
                run_id=window.run_id,
                stages=sorted(window.stages_seen),
                notes=window.format_notes(),
                **_counter_finalize_kwargs(window.counters),
            )
            await session.commit()

    async def _release_remaining_in_flight() -> None:
        for slot_worker_id, (job_id, attempt) in list(in_flight.items()):
            try:
                async with session_factory() as session:
                    await release_job_on_shutdown(
                        session,
                        job_id=job_id,
                        worker_id=slot_worker_id,
                        claimed_attempt=attempt,
                    )
                    await session.commit()
            except Exception:
                logger.warning("Failed releasing job %s on shutdown", job_id)

    async def _finalize_on_shutdown(*, crashed: bool) -> None:
        schema_res = await checker.check(resolved_engine)
        if schema_res.is_behind:
            return
        forced_status = "failed" if crashed else "partial"
        shutdown_note = "io_workers_dead" if crashed else "worker_shutdown"
        now_stop = get_now()
        to_flush = list(window.pending_finalizes)
        async with session_factory() as session:
            for entry in to_flush:
                await _persist_snapshot_finalized(
                    session,
                    entry.snapshot,
                    extra_checkpoint_failures=entry.failures,
                    use_db_now=False,
                )
            merged_notes = window.notes | {shutdown_note}
            final_notes = format_window_notes(merged_notes, window.checkpoint_failures)
            if window.run_id is not None:
                updated = await finalize_pipeline_run_fenced(
                    session,
                    run_id=window.run_id,
                    status=forced_status,
                    stages=sorted(window.stages_seen),
                    finished_at=now_stop if custom_clock else None,
                    notes=final_notes,
                    **_counter_finalize_kwargs(window.counters),
                )
                if updated is None:
                    logger.warning(
                        "run_window_already_closed_on_shutdown",
                        extra={"run_id": str(window.run_id)},
                    )
            else:
                await insert_finalized_pipeline_run(
                    session,
                    run_id=uuid.uuid4(),
                    trigger="scheduler_window",
                    status=forced_status,
                    stages=sorted(window.stages_seen),
                    started_at=window.window_started_at,
                    finished_at=now_stop,
                    notes=final_notes,
                    **_counter_finalize_kwargs(window.counters),
                )
            await session.commit()
            # N-1: Clear in-memory pending queue & active ID inside async with after commit()
            for _ in range(len(to_flush)):
                window.pending_finalizes.popleft()
            window.run_id = None

    all_io_dead = False
    try:
        while not stop.is_set():
            wait_set: set[asyncio.Task[object]] = {stop_task}
            alive_io = [t for t in io_tasks if not t.done()]
            if not alive_io:
                all_io_dead = True
                for dead_t in io_tasks:
                    if dead_t.done() and not dead_t.cancelled():
                        dead_exc = dead_t.exception()
                        if dead_exc is not None:
                            logger.error("Daemon I/O worker task exited with error: %r", dead_exc)
                # DW-03: Wake reaper, run-window, and LLM tasks immediately on supervisor crash
                stop.set()
                break
            wait_set.update(alive_io)
            await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)

        logger.info("Worker daemon shutting down (grace=%ss)", shutdown_grace_seconds)
        sched_task.cancel()
        # Step 2: Allow in-flight reaper/window writes <= 1.5 s, cancel & gather <= 0.5 s (DW-07)
        aux_tasks = {reaper_task, run_window_task}
        _aux_done, aux_pending = await asyncio.wait(
            aux_tasks,
            timeout=min(shutdown_grace_seconds, RUN_WINDOW_TASK_STOP_TIMEOUT_SECONDS),
        )
        for aux_task in aux_pending:
            aux_task.cancel()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(sched_task, reaper_task, run_window_task, return_exceptions=True),
                timeout=RUN_WINDOW_TASK_CANCEL_TIMEOUT_SECONDS,
            )

        # Step 3: Pre-drain safety checkpoint (<= 1.0 s, DW-07)
        try:
            await asyncio.wait_for(
                _pre_drain_checkpoint(),
                timeout=RUN_WINDOW_PREDRAIN_CHECKPOINT_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.warning("Pre-drain run-window checkpoint failed or timed out", exc_info=True)

        # Step 4: Drain worker group (<= grace) + bounded cancel gather (<= 2.0 s, DW-07)
        worker_group: list[asyncio.Task[object]] = [*io_tasks, llm_task]
        _done, pending = await asyncio.wait(worker_group, timeout=shutdown_grace_seconds)
        if pending:
            logger.warning(
                "Cancelling %d in-flight worker task(s) after grace timeout", len(pending)
            )
            for task in pending:
                task.cancel()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=RUN_WINDOW_CANCEL_GATHER_TIMEOUT_SECONDS,
                )
    finally:
        stop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_task
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        # Step 5: Bounded overall fallback release of remaining in_flight jobs (<= 2.0 s, DW-07)
        if in_flight:
            try:
                await asyncio.wait_for(
                    _release_remaining_in_flight(),
                    timeout=RUN_WINDOW_INFLIGHT_RELEASE_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                logger.warning(
                    "Timed out releasing %d remaining in-flight job(s) on shutdown",
                    len(in_flight),
                )
        # Step 6: Bounded finalization of pending FIFO + active window (<= 2.0 s, DW-07, note ii)
        try:
            await asyncio.wait_for(
                _finalize_on_shutdown(crashed=all_io_dead),
                timeout=RUN_WINDOW_SHUTDOWN_FINALIZE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "run_window_shutdown_finalize_timed_out",
                extra={
                    "pending_count": len(window.pending_finalizes),
                    "run_id": str(window.run_id) if window.run_id is not None else None,
                },
            )
        except Exception:
            logger.warning("Failed finalizing daemon run window on shutdown", exc_info=True)
        # Step 7: Hard-bounded adapter close (<= 0.5 s, N-2)
        if owns_adapter:
            try:
                await asyncio.wait_for(
                    active_adapter.aclose(), timeout=RUN_WINDOW_TEARDOWN_TIMEOUT_SECONDS
                )
            except Exception:
                logger.warning("Timed out or failed closing LLM adapter on shutdown", exc_info=True)
        logger.info("Worker daemon stopped at %s", datetime.now(UTC).isoformat())

    if all_io_dead:
        raise RuntimeError("All daemon I/O worker tasks exited unexpectedly")
