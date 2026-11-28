"""Dedicated global-concurrency-1 LLM worker slot, circuit breaker & gated run-once (§6.1, §6.3)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss.config import Settings, get_settings
from smartrss.db.models import AppSettings, Job, PromptConfig
from smartrss.db.sync_log import execute_synced
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.jobs.queue import (
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    DEFAULT_LLM_LEASE_SECONDS,
    claim_next_job,
    compute_queue_wait_ms,
    enqueue_job,
    fail_job_with_payload,
    heartbeat_job,
    release_job_on_shutdown,
    release_job_without_attempt,
)
from smartrss.llm.adapter import (
    EnrichmentParseError,
    LLMAdapter,
    LLMAuthError,
    LLMClientError,
    LLMConfigOverflowError,
    LLMContextLengthError,
    LLMContextTruncatedError,
    LLMModelNotFoundError,
    LLMResponseTooLargeError,
    LLMUnavailableError,
    LLMUnconfiguredError,
)
from smartrss.llm.prompts import resolve_effective_model
from smartrss.llm.scheduling import EnrichmentGateDecision, evaluate_enrichment_gate
from smartrss.worker.stages.enrich_item import (
    EnrichContextMetadata,
    mark_enrich_item_failed,
    run_enrich_item,
)

logger = logging.getLogger(__name__)

LLM_JOB_TYPES: tuple[str, ...] = ("enrich_item",)
BREAKER_BACKOFF_SECONDS: tuple[int, ...] = (30, 60, 120, 240, 480, 600)
LLM_HEARTBEAT_INTERVAL_SECONDS = 30.0


class LLMCountersLike(Protocol):
    items_enriched: int
    total_llm_ms: int
    jobs_failed: int


@dataclass(slots=True)
class LLMCircuitBreaker:
    """Process-local LLM slot circuit breaker with half-open & config-error guard (W-01, H-01)."""

    is_open: bool = False
    half_open: bool = False
    reason: str | None = None
    last_error: str | None = None
    consecutive_failures: int = 0
    next_probe_mono: float = 0.0
    last_client_error_sig: tuple[int, str] | None = None
    last_client_error_item_id: uuid.UUID | None = None

    def current_backoff_seconds(self) -> int:
        idx = min(max(0, self.consecutive_failures - 1), len(BREAKER_BACKOFF_SECONDS) - 1)
        return BREAKER_BACKOFF_SECONDS[idx]

    def enter_half_open(self) -> None:
        """Allow one trial enrichment after a passing probe while keeping escalation state."""
        self.is_open = False
        self.half_open = True

    def record_success(self) -> None:
        self.is_open = False
        self.half_open = False
        self.reason = None
        self.last_error = None
        self.consecutive_failures = 0
        self.next_probe_mono = 0.0
        self.last_client_error_sig = None
        self.last_client_error_item_id = None

    def record_outage(self, *, reason: str, error: str, now_mono: float | None = None) -> int:
        now = time.monotonic() if now_mono is None else now_mono
        self.is_open = True
        self.half_open = False
        self.reason = reason
        self.last_error = error[:300]
        self.consecutive_failures += 1
        delay = self.current_backoff_seconds()
        self.next_probe_mono = now + delay
        return delay

    def check_client_error_escalation(
        self,
        *,
        signature: tuple[int, str],
        item_id: uuid.UUID,
    ) -> bool:
        """Return True iff the same normalized 400 repeated on 2 distinct items or in half-open."""
        if self.last_client_error_sig == signature and (
            self.half_open
            or (
                self.last_client_error_item_id is not None
                and self.last_client_error_item_id != item_id
            )
        ):
            return True
        self.last_client_error_sig = signature
        self.last_client_error_item_id = item_id
        return False


@dataclass(frozen=True, slots=True)
class LLMSlotOnceResult:
    """Outcome of the single LLM slot in worker run-once (W-04)."""

    gate_reason: str | None = None
    timed_out: bool = False


async def record_worker_llm_outage(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    error: str,
) -> None:
    """Persist worker-owned llm_unavailable_since / llm_last_error without sync events (W-01-F2)."""
    async with session_factory() as session:
        await execute_synced(
            session,
            sa.update(AppSettings)
            .where(AppSettings.id == 1)
            .values(
                llm_unavailable_since=sa.func.coalesce(
                    AppSettings.llm_unavailable_since, sa.func.now()
                ),
                llm_last_error=error[:300],
            ),
            lambda _res: [],
        )
        await session.commit()


async def clear_worker_llm_outage(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Clear worker-owned outage columns when LLM recovers (W-01-F2)."""
    async with session_factory() as session:
        await execute_synced(
            session,
            sa.update(AppSettings)
            .where(AppSettings.id == 1, AppSettings.llm_unavailable_since.is_not(None))
            .values(llm_unavailable_since=None, llm_last_error=None),
            lambda _res: [],
        )
        await session.commit()


async def load_effective_model(
    session: AsyncSession,
    settings: Settings | None = None,
) -> str:
    """Load active prompts and resolve the single effective enrichment model (H-01-F1)."""
    cfg = settings or get_settings()
    rows = (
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
    by_name = {row.name: row for row in rows}
    return resolve_effective_model(
        by_name.get("enrichment_system"),
        by_name.get("enrichment_user"),
        cfg,
    )


async def check_prompts_seeded(session: AsyncSession) -> bool:
    """Return True iff both active enrichment_system and enrichment_user prompts exist (W-06)."""
    count = (
        await session.execute(
            sa.select(sa.func.count())
            .select_from(PromptConfig)
            .where(
                PromptConfig.is_active.is_(True),
                PromptConfig.name.in_(("enrichment_system", "enrichment_user")),
            )
        )
    ).scalar_one()
    return int(count) == 2


async def load_enrichment_gate(
    session: AsyncSession,
    *,
    is_run_once: bool,
    llm_configured: bool,
) -> EnrichmentGateDecision:
    """Load AppSettings, DB clock, and prompt readiness, then run pure evaluate_enrichment_gate."""
    settings_row = await session.get(AppSettings, 1)
    if settings_row is None:
        return EnrichmentGateDecision(allow_any=False, reason="settings_missing")
    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    prompts_ready = await check_prompts_seeded(session)
    return evaluate_enrichment_gate(
        settings_row,
        now_utc=db_now,
        is_run_once=is_run_once,
        llm_configured=llm_configured,
        prompts_seeded=prompts_ready,
    )


async def _llm_heartbeat_loop(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    worker_id: str,
    claimed_attempt: int,
    interval_seconds: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
) -> None:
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
            logger.exception("LLM heartbeat renewal failed; will retry", extra={"job_id": job_id})


async def _maybe_requeue_rerun_after_dead_letter(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job: Job,
    failed_payload: dict[str, object] | None,
) -> None:
    """If a dead-lettered job had rerun_requested=True (inputs changed mid-run), enqueue 1 rerun."""
    if not failed_payload or not failed_payload.get("rerun_requested") or job.item_id is None:
        return
    raw_prio = failed_payload.get("rerun_priority")
    prio = min(int(raw_prio), 50) if isinstance(raw_prio, int) else 10
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="enrich_item",
            dedupe_key=f"item:{job.item_id}",
            feed_id=job.feed_id,
            item_id=job.item_id,
            run_id=job.run_id,
            priority=prio,
            max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
            payload={"is_backfill": False},
            bump_existing=True,
        )
        await session.commit()


async def execute_enrich_job_with_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    breaker: LLMCircuitBreaker,
    settings: Settings | None = None,
    counters: LLMCountersLike | None = None,
    heartbeat_interval: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
) -> str | None:
    """Execute a claimed enrich_item job with 3-class error taxonomy & breaker (W-01, W-09).

    Returns a slot outage reason string if the circuit breaker opened, else None.
    """
    cfg = settings or get_settings()
    claimed_attempt = job.attempts
    queue_wait_ms = compute_queue_wait_ms(job)
    started_monotonic = time.monotonic()
    ctx_holder: list[EnrichContextMetadata] = []

    hb_task = asyncio.create_task(
        _llm_heartbeat_loop(
            session_factory,
            job_id=job.id,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            interval_seconds=heartbeat_interval,
            lease_seconds=lease_seconds,
        )
    )

    try:
        outcome = await run_enrich_item(
            session_factory,
            llm_adapter,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            started_monotonic=started_monotonic,
            settings=cfg,
            context_holder=ctx_holder,
        )
        if outcome.metric_status == "ok" and not outcome.lease_lost:
            breaker.record_success()
            await clear_worker_llm_outage(session_factory)
            if counters is not None:
                counters.items_enriched += 1
                counters.total_llm_ms += outcome.llm_latency_ms
        return outcome.release_reason
    except asyncio.CancelledError:
        raise
    except (
        LLMUnconfiguredError,
        LLMUnavailableError,
        LLMModelNotFoundError,
        LLMAuthError,
        LLMConfigOverflowError,
    ) as exc:
        # Class 1: Slot/runtime/config unavailable -> NEVER consume attempts, NEVER dead-letter
        if isinstance(exc, LLMUnconfiguredError):
            reason = "llm_unconfigured"
        elif isinstance(exc, LLMModelNotFoundError):
            reason = "model_missing"
        elif isinstance(exc, LLMAuthError):
            reason = "auth_failed"
        elif isinstance(exc, LLMConfigOverflowError):
            reason = "config_overflow"
        else:
            reason = "llm_unavailable"

        delay = breaker.record_outage(reason=reason, error=str(exc))
        async with session_factory() as session:
            await release_job_without_attempt(
                session,
                job_id=job.id,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                run_after_delay_seconds=delay,
                error=str(exc),
            )
            await session.commit()
        if reason != "llm_unconfigured":
            await record_worker_llm_outage(session_factory, error=str(exc))
        return reason
    except LLMClientError as exc:
        # W-01-F1: 2nd consecutive distinct item with same normalized 400 -> escalate to Class 1
        assert job.item_id is not None
        if breaker.check_client_error_escalation(signature=exc.signature, item_id=job.item_id):
            delay = breaker.record_outage(reason="client_error", error=str(exc))
            async with session_factory() as session:
                await release_job_without_attempt(
                    session,
                    job_id=job.id,
                    worker_id=worker_id,
                    claimed_attempt=claimed_attempt,
                    run_after_delay_seconds=delay,
                    error=str(exc),
                )
                await session.commit()
            await record_worker_llm_outage(session_factory, error=str(exc))
            return "client_error"

        # Isolated 1st-item non-context 400 -> Class 2 fast dead-letter
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        ctx = ctx_holder[0] if ctx_holder else EnrichContextMetadata()
        if counters is not None:
            counters.jobs_failed += 1
        async with session_factory() as session:
            fenced_ok, dead_lettered, payload = await fail_job_with_payload(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=str(exc),
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                permanent=True,
                feed_id=job.feed_id,
                item_id=job.item_id,
                run_id=job.run_id,
                model_name=ctx.model_name,
                prompt_config_id=ctx.prompt_config_id,
                user_prompt_config_id=ctx.user_prompt_config_id,
                interest_profile_version=ctx.interest_profile_version,
                prompt_truncated=ctx.prompt_truncated,
            )
            await session.commit()
        if fenced_ok and dead_lettered:
            await mark_enrich_item_failed(
                session_factory, job.item_id, error_message=str(exc), context=ctx
            )
            await _maybe_requeue_rerun_after_dead_letter(
                session_factory, job=job, failed_payload=payload
            )
        return None
    except (
        EnrichmentParseError,
        LLMResponseTooLargeError,
        LLMContextLengthError,
        LLMContextTruncatedError,
    ) as exc:
        # Class 2: Item-deterministic -> permanent=True fast dead-letter in 1 attempt (W-09)
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        ctx = ctx_holder[0] if ctx_holder else EnrichContextMetadata()
        err_metrics = exc.metrics if isinstance(exc, EnrichmentParseError) else None
        parse_retries = exc.parse_retries if isinstance(exc, EnrichmentParseError) else 0
        if counters is not None:
            counters.jobs_failed += 1
        async with session_factory() as session:
            fenced_ok, dead_lettered, payload = await fail_job_with_payload(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=str(exc),
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                permanent=True,
                feed_id=job.feed_id,
                item_id=job.item_id,
                run_id=job.run_id,
                model_name=(err_metrics.model_name if err_metrics else ctx.model_name),
                prompt_config_id=ctx.prompt_config_id,
                user_prompt_config_id=ctx.user_prompt_config_id,
                interest_profile_version=ctx.interest_profile_version,
                prompt_truncated=ctx.prompt_truncated,
                llm_prompt_ms=(err_metrics.prompt_eval_ms if err_metrics else None),
                llm_gen_ms=(err_metrics.generation_ms if err_metrics else None),
                prompt_tokens=(err_metrics.prompt_tokens if err_metrics else None),
                completion_tokens=(err_metrics.completion_tokens if err_metrics else None),
            )
            await session.commit()
        if fenced_ok and dead_lettered and job.item_id is not None:
            await mark_enrich_item_failed(
                session_factory,
                job.item_id,
                error_message=str(exc),
                context=ctx,
                parse_retries=parse_retries,
                metrics=err_metrics,
            )
            await _maybe_requeue_rerun_after_dead_letter(
                session_factory, job=job, failed_payload=payload
            )
        return None
    except Exception as exc:
        # Class 3: Unexpected -> normal retry with max_attempts=3 (W-09, W-02-F1)
        logger.exception("Unexpected error in enrich_item job %s", job.id)
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        ctx = ctx_holder[0] if ctx_holder else EnrichContextMetadata()
        if counters is not None:
            counters.jobs_failed += 1
        err_str = f"{type(exc).__name__}: {exc}"
        async with session_factory() as session:
            fenced_ok, dead_lettered, payload = await fail_job_with_payload(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=err_str,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                permanent=False,
                feed_id=job.feed_id,
                item_id=job.item_id,
                run_id=job.run_id,
                model_name=ctx.model_name,
                prompt_config_id=ctx.prompt_config_id,
                user_prompt_config_id=ctx.user_prompt_config_id,
                interest_profile_version=ctx.interest_profile_version,
                prompt_truncated=ctx.prompt_truncated,
            )
            await session.commit()
        if fenced_ok and dead_lettered and job.item_id is not None:
            await mark_enrich_item_failed(
                session_factory, job.item_id, error_message=err_str, context=ctx
            )
            await _maybe_requeue_rerun_after_dead_letter(
                session_factory, job=job, failed_payload=payload
            )
        return None
    finally:
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await hb_task


async def run_llm_daemon_loop(
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    worker_id: str,
    stop: asyncio.Event,
    settings: Settings | None = None,
    in_flight: dict[str, tuple[int, int]] | None = None,
    breaker: LLMCircuitBreaker | None = None,
    idle_poll_seconds: float = 1.0,
    heartbeat_interval_seconds: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
) -> None:
    """Dedicated single-concurrency daemon loop for enrich_item with LOCK_LLM_SLOT & breaker."""
    cfg = settings or get_settings()
    slot_breaker = breaker or LLMCircuitBreaker()

    while not stop.is_set():
        try:
            # 1. If circuit breaker is open, wait until backoff expires and probe effective models
            if slot_breaker.is_open:
                remaining = slot_breaker.next_probe_mono - time.monotonic()
                if remaining > 0:
                    wait_s = min(remaining, idle_poll_seconds)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=wait_s)
                    continue
                async with session_factory() as session:
                    effective_model = await load_effective_model(session, cfg)
                health = await llm_adapter.check_llm_health(force=True, model=effective_model)
                if health.status == "ok":
                    # H-01: Half-open trial — keep escalation state & outage timestamp until a
                    # real enrichment succeeds so a chat-only 400/500 never cycles or dead-letters.
                    slot_breaker.enter_half_open()
                else:
                    err_msg = health.error or f"LLM health status={health.status}"
                    slot_breaker.record_outage(reason=health.status, error=err_msg)
                    await record_worker_llm_outage(session_factory, error=err_msg)
                    continue

            # 2. Evaluate pure scheduling gate before claiming
            async with session_factory() as session:
                gate = await load_enrichment_gate(
                    session,
                    is_run_once=False,
                    llm_configured=llm_adapter.configured,
                )
            if not gate.allow_any:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
                continue

            # 3. Acquire cross-process LOCK_LLM_SLOT per claim+execute cycle (L5, W-17)
            async with advisory_session_lock(engine, LOCK_LLM_SLOT) as locked:
                if not locked:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
                    continue

                async with session_factory() as session:
                    job = await claim_next_job(
                        session,
                        worker_id=worker_id,
                        job_types=LLM_JOB_TYPES,
                        lease_seconds=lease_seconds,
                        max_priority=gate.max_priority,
                    )
                    await session.commit()

                if job is None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
                    continue

                if in_flight is not None:
                    in_flight[worker_id] = (job.id, job.attempts)
                try:
                    await execute_enrich_job_with_breaker(
                        session_factory,
                        llm_adapter,
                        job=job,
                        worker_id=worker_id,
                        breaker=slot_breaker,
                        settings=cfg,
                        heartbeat_interval=heartbeat_interval_seconds,
                        lease_seconds=lease_seconds,
                    )
                except asyncio.CancelledError:
                    async with session_factory() as session:
                        await release_job_on_shutdown(
                            session,
                            job_id=job.id,
                            worker_id=worker_id,
                            claimed_attempt=job.attempts,
                        )
                        await session.commit()
                    raise
                finally:
                    if in_flight is not None:
                        in_flight.pop(worker_id, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Transient error in LLM daemon loop; continuing after backoff (L1)")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)


async def run_llm_once_slot(
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    worker_id: str,
    deadline: float,
    work_changed: asyncio.Event,
    io_done: asyncio.Event,
    feed_id: uuid.UUID | None = None,
    settings: Settings | None = None,
    counters: LLMCountersLike | None = None,
    heartbeat_interval_seconds: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
) -> LLMSlotOnceResult:
    """Single concurrency-1 LLM drain slot for worker run-once with gated exit (W-04, Q-6)."""
    cfg = settings or get_settings()
    breaker = LLMCircuitBreaker()

    # Evaluate gate immediately before locking
    async with session_factory() as session:
        gate = await load_enrichment_gate(
            session,
            is_run_once=True,
            llm_configured=llm_adapter.configured,
        )
    if not gate.allow_any:
        return LLMSlotOnceResult(gate_reason=gate.reason)

    async with advisory_session_lock(engine, LOCK_LLM_SLOT) as locked:
        if not locked:
            return LLMSlotOnceResult(gate_reason="llm_slot_busy")

        while True:
            if time.monotonic() >= deadline:
                return LLMSlotOnceResult(timed_out=True)

            async with session_factory() as session:
                gate = await load_enrichment_gate(
                    session,
                    is_run_once=True,
                    llm_configured=llm_adapter.configured,
                )
            if not gate.allow_any:
                return LLMSlotOnceResult(gate_reason=gate.reason)

            async with session_factory() as session:
                job = await claim_next_job(
                    session,
                    worker_id=worker_id,
                    job_types=LLM_JOB_TYPES,
                    lease_seconds=lease_seconds,
                    feed_id=feed_id,
                    max_priority=gate.max_priority,
                )
                await session.commit()

            if job is None:
                if io_done.is_set():
                    # Re-check once after I/O finishes in case extract_content just enqueued
                    async with session_factory() as session:
                        job = await claim_next_job(
                            session,
                            worker_id=worker_id,
                            job_types=LLM_JOB_TYPES,
                            lease_seconds=lease_seconds,
                            feed_id=feed_id,
                            max_priority=gate.max_priority,
                        )
                        await session.commit()
                    if job is None:
                        return LLMSlotOnceResult()
                else:
                    work_changed.clear()
                    wait_budget = min(0.5, max(0.05, deadline - time.monotonic()))
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(work_changed.wait(), timeout=wait_budget)
                    continue

            try:
                outage_reason = await execute_enrich_job_with_breaker(
                    session_factory,
                    llm_adapter,
                    job=job,
                    worker_id=worker_id,
                    breaker=breaker,
                    settings=cfg,
                    counters=counters,
                    heartbeat_interval=heartbeat_interval_seconds,
                    lease_seconds=lease_seconds,
                )
            except asyncio.CancelledError:
                async with session_factory() as session:
                    await release_job_on_shutdown(
                        session,
                        job_id=job.id,
                        worker_id=worker_id,
                        claimed_attempt=job.attempts,
                    )
                    await session.commit()
                raise

            if outage_reason is not None:
                # Breaker opened during run-once -> exit LLM slot immediately as deferred (W-04)
                return LLMSlotOnceResult(gate_reason=outage_reason)
