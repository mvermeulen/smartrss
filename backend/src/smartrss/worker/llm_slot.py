"""Dedicated global-concurrency-1 LLM worker slot, circuit breaker & gated run-once (§6.1, §6.3)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss.audio.cache import AudioDiskSpaceError
from smartrss.audio.transcriber import (
    AudioDecodeGuardrailError,
    TranscriberAdapter,
    TranscriberAuthError,
    TranscriberBadAudioError,
    TranscriberConfigError,
    TranscriberItemTimeoutError,
    TranscriberServerError,
    TranscriberUnavailableError,
    TranscriberUnconfiguredError,
)
from smartrss.config import Settings, get_settings
from smartrss.db.models import AppSettings, Item, Job, PromptConfig
from smartrss.db.schema_version import SchemaVersionChecker
from smartrss.db.sync_log import execute_synced
from smartrss.domain.llm_config import EffectiveLLMConfig, resolve_effective_llm_config
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.jobs.queue import (
    DEFAULT_CLUSTER_MAX_ATTEMPTS,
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
    EmbeddingInvalidError,
    EnrichmentParseError,
    LLMAdapter,
    LLMAuthError,
    LLMClientError,
    LLMConfigOverflowError,
    LLMContextLengthError,
    LLMModelNotFoundError,
    LLMResponseTooLargeError,
    LLMUnavailableError,
    LLMUnconfiguredError,
)
from smartrss.llm.scheduling import (
    EnrichmentGateDecision,
    evaluate_cluster_gate,
    evaluate_enrichment_gate,
)
from smartrss.worker.stages.cluster_item import (
    SEMANTIC_RECOVERY_BATCH_SIZE,
    clear_worker_embed_outage,
    enqueue_semantic_recovery_chunk,
    mark_cluster_item_failed,
    record_worker_embed_outage,
    run_cluster_item,
)
from smartrss.worker.stages.enrich_digest_entry import (
    run_enrich_digest_entry,
    run_ground_digest_transcript,
    run_refresh_digest_coverage,
)
from smartrss.worker.stages.enrich_item import (
    EnrichContextMetadata,
    mark_enrich_item_failed,
    run_enrich_item,
)
from smartrss.worker.stages.shadow_enrich_item import (
    SHADOW_ENRICH_JOB_TYPE,
    execute_shadow_enrich_job_with_breaker,
    is_shadow_claiming_allowed,
)
from smartrss.worker.stages.transcribe_audio import (
    clear_worker_transcriber_outage,
    mark_transcribe_audio_failed,
    mark_transcribe_audio_queued_after_release,
    record_worker_transcriber_outage,
    run_transcribe_audio,
)

logger = logging.getLogger(__name__)

LLM_JOB_TYPES: tuple[str, ...] = (
    "cluster_item",
    "enrich_digest_entry",
    "refresh_digest_coverage",
    "transcribe_audio",
    "ground_digest_transcript",
    "enrich_item",
    SHADOW_ENRICH_JOB_TYPE,
)
BREAKER_BACKOFF_SECONDS: tuple[int, ...] = (30, 60, 120, 240, 480, 600)
LLM_HEARTBEAT_INTERVAL_SECONDS = 30.0


class LLMCountersLike(Protocol):
    items_clustered: int
    items_enriched: int
    total_llm_ms: int
    audio_transcribed: int
    total_audio_gpu_ms: int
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
    last_server_error_item_id: uuid.UUID | None = None
    on_open: Callable[[], None] | None = None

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
        self.last_server_error_item_id = None

    def reset_for_config_change(self) -> None:
        """Reset probe backoff and 4xx signature when effective LLM config changes (1k-D08)."""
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
        if self.on_open is not None:
            self.on_open()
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
    """Outcome of the single LLM slot in worker run-once (W-04, 1e §6.2)."""

    gate_reason: str | None = None
    timed_out: bool = False
    gated_job_types: tuple[str, ...] = ()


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


async def load_effective_llm_config(
    session: AsyncSession,
    settings: Settings | None = None,
    *,
    server_n_ctx: int | None = None,
) -> EffectiveLLMConfig:
    """Load AppSettings (id=1) and resolve effective Level-1 + Level-2 LLM config (1k §6.2)."""
    cfg = settings or get_settings()
    app_settings = await session.get(AppSettings, 1)
    return resolve_effective_llm_config(
        app_settings,
        cfg,
        server_n_ctx=server_n_ctx,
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


async def load_slot_gates(
    session: AsyncSession,
    *,
    is_run_once: bool,
    llm_configured: bool,
    embed_configured: bool,
    embed_breaker_open: bool,
) -> tuple[EnrichmentGateDecision, EnrichmentGateDecision]:
    """Load AppSettings, DB clock, and prompt readiness, returning (cluster_gate, enrich_gate)."""
    settings_row = await session.get(AppSettings, 1)
    if settings_row is None:
        missing = EnrichmentGateDecision(allow_any=False, reason="settings_missing")
        return missing, missing
    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    cluster_gate = evaluate_cluster_gate(
        settings_row,
        now_utc=db_now,
        is_run_once=is_run_once,
        embed_configured=embed_configured,
        embed_breaker_open=embed_breaker_open,
    )
    enrich_gate = await load_enrichment_gate(
        session,
        is_run_once=is_run_once,
        llm_configured=llm_configured,
    )
    return cluster_gate, enrich_gate


def _compute_eligible_recovery_reasons(
    *,
    embed_configured: bool,
    llm_configured: bool,
    embed_breaker: LLMCircuitBreaker,
    chat_breaker: LLMCircuitBreaker,
    cluster_gate: EnrichmentGateDecision,
    enrich_gate: EnrichmentGateDecision,
) -> list[str]:
    """Compute which semantic_pending_reason values are eligible for steady-state recovery."""
    embed_ok = (
        embed_configured
        and not embed_breaker.is_open
        and cluster_gate.allow_any
        and (cluster_gate.max_priority is None or cluster_gate.max_priority >= 90)
    )
    if not embed_ok:
        return []
    reasons = ["embed_outage"]
    chat_ok = (
        llm_configured
        and not chat_breaker.is_open
        and enrich_gate.allow_any
        and (enrich_gate.max_priority is None or enrich_gate.max_priority >= 90)
    )
    if chat_ok:
        reasons.append("chat_outage")
    return reasons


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
    is_cluster = job.job_type == "cluster_item"
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type=job.job_type,
            dedupe_key=f"item:{job.item_id}",
            feed_id=job.feed_id,
            item_id=job.item_id,
            run_id=job.run_id,
            priority=prio,
            max_attempts=(
                DEFAULT_CLUSTER_MAX_ATTEMPTS if is_cluster else DEFAULT_ENRICH_MAX_ATTEMPTS
            ),
            payload=(
                {
                    "is_backfill": False,
                    "chain_enrich": bool(failed_payload.get("chain_enrich", True)),
                }
                if is_cluster
                else {"is_backfill": False}
            ),
            bump_existing=True,
        )
        await session.commit()


async def execute_cluster_job_with_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    embed_breaker: LLMCircuitBreaker,
    chat_breaker: LLMCircuitBreaker,
    settings: Settings | None = None,
    counters: LLMCountersLike | None = None,
    probe_verified_healthy: bool = False,
    heartbeat_interval: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
    effective_llm_config: EffectiveLLMConfig | None = None,
) -> None:
    """Execute a claimed cluster_item job under dual breakers (1e §6.2, §6.3)."""
    cfg = settings or get_settings()
    claimed_attempt = job.attempts
    queue_wait_ms = compute_queue_wait_ms(job)
    started_monotonic = time.monotonic()
    payload = job.payload or {}
    is_backfill = bool(payload.get("is_backfill", False))
    chain_enrich = bool(payload.get("chain_enrich", True))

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
        outcome = await run_cluster_item(
            session_factory,
            llm_adapter,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            started_monotonic=started_monotonic,
            settings=cfg,
            embed_breaker=embed_breaker,
            chat_breaker=chat_breaker,
            probe_verified_healthy=probe_verified_healthy,
            effective_llm_config=effective_llm_config,
        )
        if outcome.metric_status == "ok" and not outcome.lease_lost and counters is not None:
            counters.items_clustered += 1
            counters.total_llm_ms += outcome.embed_latency_ms
    except asyncio.CancelledError:
        raise
    except (
        EmbeddingInvalidError,
        LLMResponseTooLargeError,
        LLMContextLengthError,
        LLMClientError,
    ) as exc:
        # Class 2: Item-deterministic embedding error -> fast dead-letter & chain enrich
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        if counters is not None:
            counters.jobs_failed += 1
        async with session_factory() as session:
            fenced_ok, dead_lettered, failed_payload = await fail_job_with_payload(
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
                model_name=cfg.llm_embed_model.strip() or None,
            )
            await session.commit()
        if fenced_ok and dead_lettered and job.item_id is not None:
            await mark_cluster_item_failed(
                session_factory,
                job.item_id,
                error_message=str(exc),
                chain_enrich=chain_enrich,
                is_backfill=is_backfill,
                run_id=job.run_id,
            )
            await _maybe_requeue_rerun_after_dead_letter(
                session_factory, job=job, failed_payload=failed_payload
            )
    except Exception as exc:
        # Class 3: Unexpected -> normal retry with max_attempts=3
        logger.exception("Unexpected error in cluster_item job %s", job.id)
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        if counters is not None:
            counters.jobs_failed += 1
        err_str = f"{type(exc).__name__}: {exc}"
        async with session_factory() as session:
            fenced_ok, dead_lettered, failed_payload = await fail_job_with_payload(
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
                model_name=cfg.llm_embed_model.strip() or None,
            )
            await session.commit()
        if fenced_ok and dead_lettered and job.item_id is not None:
            await mark_cluster_item_failed(
                session_factory,
                job.item_id,
                error_message=err_str,
                chain_enrich=chain_enrich,
                is_backfill=is_backfill,
                run_id=job.run_id,
            )
            await _maybe_requeue_rerun_after_dead_letter(
                session_factory, job=job, failed_payload=failed_payload
            )
    finally:
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await hb_task


async def execute_enrich_job_with_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    breaker: LLMCircuitBreaker,
    embed_breaker_open: bool = False,
    settings: Settings | None = None,
    counters: LLMCountersLike | None = None,
    heartbeat_interval: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
    effective_llm_config: EffectiveLLMConfig | None = None,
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
            embed_breaker_open=embed_breaker_open,
            effective_llm_config=effective_llm_config,
        )
        if outcome.metric_status == "ok" and not outcome.lease_lost:
            if not outcome.inherited:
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
    ) as exc:
        # Class 2: Item-deterministic -> permanent=True fast dead-letter in 1 attempt (W-09).
        # Note (Y-10): LLMContextLengthError & LLMContextTruncatedError are recovered inside
        # run_enrich_item (shrink-retry -> summary-only -> metadata-only -> LLMConfigOverflowError).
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


async def execute_enrich_digest_entry_with_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    breaker: LLMCircuitBreaker,
    counters: LLMCountersLike | None = None,
    heartbeat_interval: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
    effective_llm_config: EffectiveLLMConfig | None = None,
) -> str | None:
    """Execute a claimed enrich_digest_entry job under the chat breaker (1h §6.3)."""
    claimed_attempt = job.attempts
    queue_wait_ms = compute_queue_wait_ms(job)
    started_monotonic = time.monotonic()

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
        outcome = await run_enrich_digest_entry(
            session_factory,
            llm_adapter,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            run_id=job.run_id,
            effective_llm_config=effective_llm_config,
        )
        if outcome.metric_status == "ok" and not outcome.lease_lost:
            breaker.record_success()
            await clear_worker_llm_outage(session_factory)
            if counters is not None:
                counters.items_enriched += 1
        elif outcome.metric_status == "failed" and counters is not None:
            counters.jobs_failed += 1
        return None
    except asyncio.CancelledError:
        raise
    except (
        LLMUnconfiguredError,
        LLMUnavailableError,
        LLMModelNotFoundError,
        LLMAuthError,
        LLMConfigOverflowError,
    ) as exc:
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
    except Exception as exc:
        logger.exception("Unexpected error in enrich_digest_entry job %s", job.id)
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        if counters is not None:
            counters.jobs_failed += 1
        async with session_factory() as session:
            await fail_job_with_payload(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=f"{type(exc).__name__}: {exc}",
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                permanent=False,
                feed_id=job.feed_id,
                item_id=job.item_id,
                run_id=job.run_id,
            )
            await session.commit()
        return None
    finally:
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await hb_task


async def execute_refresh_digest_coverage_with_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    embed_breaker: LLMCircuitBreaker,
    counters: LLMCountersLike | None = None,
    heartbeat_interval: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
) -> None:
    """Execute claimed refresh_digest_coverage job (embedding-only, zero chat calls, HD-03)."""
    claimed_attempt = job.attempts
    queue_wait_ms = compute_queue_wait_ms(job)
    started_monotonic = time.monotonic()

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
        await run_refresh_digest_coverage(
            session_factory,
            llm_adapter,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            run_id=job.run_id,
            embed_breaker_open=embed_breaker.is_open,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("Unexpected error in refresh_digest_coverage job %s", job.id)
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        if counters is not None:
            counters.jobs_failed += 1
        async with session_factory() as session:
            await fail_job_with_payload(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=f"{type(exc).__name__}: {exc}",
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                permanent=False,
                feed_id=job.feed_id,
                item_id=job.item_id,
                run_id=job.run_id,
            )
            await session.commit()
    finally:
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await hb_task


async def execute_ground_digest_transcript_with_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    breaker: LLMCircuitBreaker,
    counters: LLMCountersLike | None = None,
    heartbeat_interval: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
    effective_llm_config: EffectiveLLMConfig | None = None,
) -> str | None:
    """Execute claimed ground_digest_transcript job inside LOCK_LLM_SLOT (1i §6.2, ID-04/ID-09)."""
    claimed_attempt = job.attempts
    queue_wait_ms = compute_queue_wait_ms(job)
    started_monotonic = time.monotonic()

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
        outcome = await run_ground_digest_transcript(
            session_factory,
            llm_adapter,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            run_id=job.run_id,
            effective_llm_config=effective_llm_config,
        )
        if outcome.metric_status == "ok":
            breaker.record_success()
            await clear_worker_llm_outage(session_factory)
        elif outcome.metric_status == "failed" and counters is not None:
            counters.jobs_failed += 1
        return None
    except asyncio.CancelledError:
        raise
    except (
        LLMUnconfiguredError,
        LLMUnavailableError,
        LLMModelNotFoundError,
        LLMAuthError,
        LLMConfigOverflowError,
    ) as exc:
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
    except Exception as exc:
        logger.exception("Unexpected error in ground_digest_transcript job %s", job.id)
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        if counters is not None:
            counters.jobs_failed += 1
        async with session_factory() as session:
            await fail_job_with_payload(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=f"{type(exc).__name__}: {exc}",
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                permanent=False,
                feed_id=job.feed_id,
                item_id=job.item_id,
                run_id=job.run_id,
            )
            await session.commit()
        return None
    finally:
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await hb_task


async def execute_transcribe_audio_with_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    transcriber: TranscriberAdapter,
    *,
    job: Job,
    worker_id: str,
    transcriber_breaker: LLMCircuitBreaker,
    settings: Settings | None = None,
    counters: Any | None = None,
    heartbeat_interval: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
) -> str | None:
    """Execute claimed transcribe_audio job with independent transcriber_breaker (ID-01, N-1)."""
    claimed_attempt = job.attempts
    started_monotonic = time.monotonic()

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
        outcome = await run_transcribe_audio(
            session_factory,
            transcriber,
            job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            env_settings=settings,
            run_id=job.run_id,
        )
        if outcome.status == "ok":
            transcriber_breaker.record_success()
            await clear_worker_transcriber_outage(session_factory)
            if counters is not None:
                if hasattr(counters, "audio_transcribed"):
                    counters.audio_transcribed += 1
                if hasattr(counters, "total_audio_gpu_ms"):
                    counters.total_audio_gpu_ms += outcome.duration_ms
        elif outcome.status == "failed" and counters is not None:
            counters.jobs_failed += 1
        return None
    except asyncio.CancelledError:
        if job.item_id is not None:
            with contextlib.suppress(Exception):
                await mark_transcribe_audio_queued_after_release(
                    session_factory, job.item_id, error_reason=None
                )
        raise
    except (
        TranscriberUnconfiguredError,
        TranscriberUnavailableError,
        TranscriberAuthError,
        TranscriberConfigError,
    ) as exc:
        # II-01-F1 / II-01-F4: A poison file that crashes whisper-server (post-upload drop +
        # immediate /health unreachable during systemd RestartSec=5) sets a durable
        # post_upload_drop_seen marker on Job.payload on its first occurrence; if that job
        # triggers a post-upload drop again (even interleaved with other crashing or healthy
        # items, or across worker restarts), attribute it to Class 2 and close the breaker.
        is_post_upload_drop = isinstance(exc, TranscriberUnavailableError) and exc.post_upload_drop
        if is_post_upload_drop and bool((job.payload or {}).get("post_upload_drop_seen")):
            duration_ms = max(1, int((time.monotonic() - started_monotonic) * 1000))
            if counters is not None:
                counters.jobs_failed += 1
            await mark_transcribe_audio_failed(
                session_factory,
                job=job,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                error=str(exc),
                run_id=job.run_id,
                duration_ms=duration_ms,
                permanent=False,
            )
            if transcriber_breaker.half_open or transcriber_breaker.is_open:
                transcriber_breaker.record_success()
                await clear_worker_transcriber_outage(session_factory)
            return None

        if isinstance(exc, TranscriberUnconfiguredError):
            reason = "transcriber_unconfigured"
        elif isinstance(exc, TranscriberAuthError):
            reason = "transcriber_auth_failed"
        elif isinstance(exc, TranscriberConfigError):
            reason = "transcriber_config_error"
        else:
            reason = "transcriber_unavailable"
        delay = transcriber_breaker.record_outage(reason=reason, error=str(exc))
        async with session_factory() as session:
            await release_job_without_attempt(
                session,
                job_id=job.id,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                run_after_delay_seconds=delay,
                error=str(exc),
                payload_merge={"post_upload_drop_seen": True} if is_post_upload_drop else None,
            )
            await session.commit()
        if job.item_id is not None:
            await mark_transcribe_audio_queued_after_release(
                session_factory,
                job.item_id,
                error_reason="Transcriber unavailable; retrying automatically",
            )
        if reason != "transcriber_unconfigured":
            await record_worker_transcriber_outage(session_factory, error=str(exc))
        return reason
    except TranscriberServerError as exc:
        # II-01: Distinguish poison file (Class 2) vs server misconfig (2 distinct items -> Class 1)
        if (
            transcriber_breaker.half_open
            and transcriber_breaker.reason == "transcriber_config_error"
        ):
            err_msg = f"Transcriber config/server error persists: {exc}"
            delay = transcriber_breaker.record_outage(
                reason="transcriber_config_error", error=err_msg
            )
            async with session_factory() as session:
                await release_job_without_attempt(
                    session,
                    job_id=job.id,
                    worker_id=worker_id,
                    claimed_attempt=claimed_attempt,
                    run_after_delay_seconds=delay,
                    error=err_msg,
                )
                await session.commit()
            if job.item_id is not None:
                await mark_transcribe_audio_queued_after_release(
                    session_factory,
                    job.item_id,
                    error_reason="Transcriber configuration error; retrying automatically",
                )
            await record_worker_transcriber_outage(session_factory, error=err_msg)
            return "transcriber_config_error"

        is_same_item_repeat = (
            job.item_id is not None and transcriber_breaker.last_server_error_item_id == job.item_id
        )
        if transcriber_breaker.half_open or is_same_item_repeat:
            # Class 2: attribute to this item, consume attempt, keep breaker closed
            duration_ms = max(1, int((time.monotonic() - started_monotonic) * 1000))
            if counters is not None:
                counters.jobs_failed += 1
            await mark_transcribe_audio_failed(
                session_factory,
                job=job,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                error=str(exc),
                run_id=job.run_id,
                duration_ms=duration_ms,
                permanent=False,
            )
            if transcriber_breaker.half_open:
                transcriber_breaker.record_success()
                await clear_worker_transcriber_outage(session_factory)
            if claimed_attempt >= job.max_attempts:
                transcriber_breaker.last_server_error_item_id = None
            else:
                transcriber_breaker.last_server_error_item_id = job.item_id
            return None

        if transcriber_breaker.last_server_error_item_id is not None and (
            job.item_id is None or transcriber_breaker.last_server_error_item_id != job.item_id
        ):
            # Repeated across 2 distinct items -> Class 1 config/server outage
            err_msg = (
                "Transcriber server error repeated across distinct items "
                f"(check whisper-server / VAD model config): {exc}"
            )
            delay = transcriber_breaker.record_outage(
                reason="transcriber_config_error", error=err_msg
            )
            async with session_factory() as session:
                await release_job_without_attempt(
                    session,
                    job_id=job.id,
                    worker_id=worker_id,
                    claimed_attempt=claimed_attempt,
                    run_after_delay_seconds=delay,
                    error=err_msg,
                )
                await session.commit()
            if job.item_id is not None:
                await mark_transcribe_audio_queued_after_release(
                    session_factory,
                    job.item_id,
                    error_reason="Transcriber configuration error; retrying automatically",
                )
            await record_worker_transcriber_outage(session_factory, error=err_msg)
            return "transcriber_config_error"

        # First 500/post-upload crash since last success: record item_id, release without attempt
        transcriber_breaker.last_server_error_item_id = job.item_id
        async with session_factory() as session:
            await release_job_without_attempt(
                session,
                job_id=job.id,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                run_after_delay_seconds=5,
                error=str(exc),
            )
            await session.commit()
        if job.item_id is not None:
            await mark_transcribe_audio_queued_after_release(
                session_factory,
                job.item_id,
                error_reason="Transcriber error; retrying",
            )
        return None
    except (
        TranscriberItemTimeoutError,
        TranscriberBadAudioError,
        AudioDecodeGuardrailError,
        AudioDiskSpaceError,
    ) as exc:
        # Class 2 item-deterministic failure (N-1: fast-fail on timeout; L10: keep breaker closed)
        duration_ms = max(1, int((time.monotonic() - started_monotonic) * 1000))
        if counters is not None:
            counters.jobs_failed += 1
        await mark_transcribe_audio_failed(
            session_factory,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            error=str(exc),
            run_id=job.run_id,
            duration_ms=duration_ms,
            permanent=True,
        )
        if transcriber_breaker.half_open:
            # Poison-trial guard (L10, ID-01): item failure while healthy keeps breaker closed
            transcriber_breaker.record_success()
            await clear_worker_transcriber_outage(session_factory)
        return None
    except Exception as exc:
        logger.exception("Unexpected error in transcribe_audio job %s", job.id)
        duration_ms = max(1, int((time.monotonic() - started_monotonic) * 1000))
        if counters is not None:
            counters.jobs_failed += 1
        await mark_transcribe_audio_failed(
            session_factory,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            error=f"{type(exc).__name__}: {exc}",
            run_id=job.run_id,
            duration_ms=duration_ms,
            permanent=True,
        )
        return None
    finally:
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await hb_task


async def _sync_slot_llm_config_for_dispatch(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    cfg: Settings,
    *,
    chat_breaker: LLMCircuitBreaker,
    last_seen_llm_config: tuple[str, int] | None,
    pending_unload_model: str | None = None,
) -> tuple[EffectiveLLMConfig, tuple[str, int]]:
    """Re-read effective LLM config under LOCK_LLM_SLOT and unload previous model first (MI-03)."""
    async with session_factory() as session:
        dispatch_cfg = await load_effective_llm_config(
            session, cfg, server_n_ctx=getattr(llm_adapter, "server_n_ctx", None)
        )
    cur_pair = (dispatch_cfg.chat_model, dispatch_cfg.num_ctx)
    unload_targets: list[str] = []
    if pending_unload_model is not None and pending_unload_model != cur_pair[0]:
        unload_targets.append(pending_unload_model)
    if last_seen_llm_config is not None and last_seen_llm_config != cur_pair:
        prev_model, prev_ctx = last_seen_llm_config
        logger.info(
            "llm_config_changed_detected",
            extra={
                "prev_model": prev_model,
                "new_model": cur_pair[0],
                "prev_num_ctx": prev_ctx,
                "new_num_ctx": cur_pair[1],
            },
        )
        chat_breaker.reset_for_config_change()
        llm_adapter.invalidate_health_cache()
        if prev_model != cur_pair[0] and prev_model not in unload_targets:
            unload_targets.append(prev_model)
    if unload_targets:
        await llm_adapter.unload_models(unload_targets)
    return dispatch_cfg, cur_pair


async def _release_claimed_job(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    worker_id: str,
    claimed_attempt: int,
) -> None:
    """Release a claimed job back to ('queued', attempts-1) without consuming an attempt (H-08)."""
    async with session_factory() as session:
        await release_job_on_shutdown(
            session,
            job_id=job_id,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
        )
        await session.commit()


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
    embed_breaker: LLMCircuitBreaker | None = None,
    transcriber_breaker: LLMCircuitBreaker | None = None,
    transcriber_adapter: TranscriberAdapter | None = None,
    idle_poll_seconds: float = 1.0,
    heartbeat_interval_seconds: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
    schema_checker: SchemaVersionChecker | None = None,
    before_claim_hook: Callable[[], Awaitable[None]] | None = None,
    counters: LLMCountersLike | None = None,
    stages_seen: set[str] | None = None,
    notes: set[str] | None = None,
) -> None:
    """Dedicated single-concurrency daemon loop for cluster/enrich/transcribe jobs (1i §5.5)."""
    cfg = settings or get_settings()
    chat_breaker = breaker or LLMCircuitBreaker()
    slot_embed_breaker = embed_breaker or LLMCircuitBreaker()
    slot_transcriber_breaker = transcriber_breaker or LLMCircuitBreaker()
    owns_transcriber = transcriber_adapter is None
    active_transcriber = transcriber_adapter or TranscriberAdapter(cfg)
    checker = schema_checker or SchemaVersionChecker()
    embed_outage_cleared = cfg.embed_configured
    transcriber_outage_cleared = cfg.transcriber_configured
    last_seen_llm_config: tuple[str, int] | None = None
    pending_unload_model: str | None = None
    loaded_shadow_model: str | None = None

    def _note_if_llm_breaker_open() -> None:
        if notes is not None and (chat_breaker.is_open or slot_embed_breaker.is_open):
            notes.add("llm_breaker_open")

    try:
        while not stop.is_set():
            try:
                schema_status = await checker.check(engine)
                if schema_status.is_behind:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
                    continue

                _note_if_llm_breaker_open()

                if not embed_outage_cleared:
                    # X-11: Clear stale worker-owned embed outage marker when embeddings disabled
                    await clear_worker_embed_outage(session_factory)
                    embed_outage_cleared = True

                if not transcriber_outage_cleared:
                    await clear_worker_transcriber_outage(session_factory)
                    transcriber_outage_cleared = True

                # 0. Detect Level-2 LLM config changes for breaker reset & slot-held unload
                async with session_factory() as session:
                    current_eff_cfg = await load_effective_llm_config(
                        session, cfg, server_n_ctx=getattr(llm_adapter, "server_n_ctx", None)
                    )
                cur_pair = (current_eff_cfg.chat_model, current_eff_cfg.num_ctx)
                if last_seen_llm_config is None:
                    last_seen_llm_config = cur_pair
                elif last_seen_llm_config != cur_pair:
                    prev_model, prev_ctx = last_seen_llm_config
                    logger.info(
                        "llm_config_changed_detected",
                        extra={
                            "prev_model": prev_model,
                            "new_model": cur_pair[0],
                            "prev_num_ctx": prev_ctx,
                            "new_num_ctx": cur_pair[1],
                        },
                    )
                    chat_breaker.reset_for_config_change()
                    llm_adapter.invalidate_health_cache()
                    if prev_model != cur_pair[0]:
                        pending_unload_model = prev_model
                    last_seen_llm_config = cur_pair

                now_mono = time.monotonic()

                # 1. Independent breaker probes (embed, chat & transcriber never block each other)
                if slot_embed_breaker.is_open and now_mono >= slot_embed_breaker.next_probe_mono:
                    e_health = await llm_adapter.check_embed_health(force=True)
                    if e_health.status == "ok":
                        slot_embed_breaker.enter_half_open()
                    else:
                        err_msg = e_health.error or f"Embed health status={e_health.status}"
                        slot_embed_breaker.record_outage(reason=e_health.status, error=err_msg)
                        await record_worker_embed_outage(session_factory, error=err_msg)

                if chat_breaker.is_open and now_mono >= chat_breaker.next_probe_mono:
                    c_health = await llm_adapter.check_llm_health(
                        force=True,
                        model=current_eff_cfg.chat_model,
                        num_ctx=current_eff_cfg.num_ctx,
                    )
                    if c_health.status == "ok":
                        chat_breaker.enter_half_open()
                    else:
                        err_msg = c_health.error or f"LLM health status={c_health.status}"
                        chat_breaker.record_outage(reason=c_health.status, error=err_msg)
                        await record_worker_llm_outage(session_factory, error=err_msg)

                if (
                    slot_transcriber_breaker.is_open
                    and now_mono >= slot_transcriber_breaker.next_probe_mono
                ):
                    t_health = await active_transcriber.check_health(force=True)
                    if t_health.status == "ok":
                        slot_transcriber_breaker.enter_half_open()
                    else:
                        err_msg = t_health.error or f"Transcriber health status={t_health.status}"
                        slot_transcriber_breaker.record_outage(
                            reason=t_health.status, error=err_msg
                        )
                        await record_worker_transcriber_outage(session_factory, error=err_msg)

                _note_if_llm_breaker_open()

                # 2. Per-stage gate & claim-filter computation (job_type_max_priorities, J-04, L9)
                async with session_factory() as session:
                    cluster_gate, enrich_gate = await load_slot_gates(
                        session,
                        is_run_once=False,
                        llm_configured=llm_adapter.configured,
                        embed_configured=cfg.embed_configured,
                        embed_breaker_open=slot_embed_breaker.is_open,
                    )
                    app_s = await session.get(AppSettings, 1)
                    audio_enabled = bool(app_s.audio_enabled) if app_s is not None else True
                    shadow_allowed, active_shadow_trial = await is_shadow_claiming_allowed(
                        session,
                        chat_breaker_open=chat_breaker.is_open,
                        chat_breaker_half_open=chat_breaker.half_open,
                    )

                job_type_max_priorities: dict[str, int | None] = {}
                if cluster_gate.allow_any:
                    job_type_max_priorities["cluster_item"] = cluster_gate.max_priority
                    job_type_max_priorities["refresh_digest_coverage"] = cluster_gate.max_priority
                if enrich_gate.allow_any and not chat_breaker.is_open:
                    job_type_max_priorities["enrich_item"] = enrich_gate.max_priority
                    job_type_max_priorities["enrich_digest_entry"] = enrich_gate.max_priority
                    job_type_max_priorities["ground_digest_transcript"] = enrich_gate.max_priority
                    if "refresh_digest_coverage" not in job_type_max_priorities:
                        job_type_max_priorities["refresh_digest_coverage"] = (
                            enrich_gate.max_priority
                        )
                    if shadow_allowed and active_shadow_trial is not None:
                        job_type_max_priorities[SHADOW_ENRICH_JOB_TYPE] = None
                if (
                    audio_enabled
                    and active_transcriber.configured
                    and not slot_transcriber_breaker.is_open
                ):
                    job_type_max_priorities["transcribe_audio"] = None

                if not job_type_max_priorities:
                    wait_s = idle_poll_seconds
                    now_after = time.monotonic()
                    for b in (slot_embed_breaker, chat_breaker, slot_transcriber_breaker):
                        if b.is_open:
                            rem = max(0.05, b.next_probe_mono - now_after)
                            wait_s = min(wait_s, rem)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=wait_s)
                    continue

                eligible_recovery = _compute_eligible_recovery_reasons(
                    embed_configured=cfg.embed_configured,
                    llm_configured=llm_adapter.configured,
                    embed_breaker=slot_embed_breaker,
                    chat_breaker=chat_breaker,
                    cluster_gate=cluster_gate,
                    enrich_gate=enrich_gate,
                )

                if before_claim_hook is not None:
                    await before_claim_hook()

                # 3. Acquire cross-process LOCK_LLM_SLOT per claim+execute cycle (L5, W-17)
                async with advisory_session_lock(engine, LOCK_LLM_SLOT) as locked:
                    if not locked:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
                        continue

                    if pending_unload_model is not None:
                        # Safe slot-held unload BEFORE claiming/running on the new model (MC-05)
                        to_unload = pending_unload_model
                        pending_unload_model = None
                        await llm_adapter.unload_models([to_unload])

                    async with session_factory() as session:
                        job = await claim_next_job(
                            session,
                            worker_id=worker_id,
                            job_types=tuple(job_type_max_priorities.keys()),
                            lease_seconds=lease_seconds,
                            job_type_max_priorities=job_type_max_priorities,
                        )
                        enqueued_recovery = 0
                        if job is None and eligible_recovery:
                            is_trial = slot_embed_breaker.half_open or (
                                chat_breaker.half_open and "chat_outage" in eligible_recovery
                            )
                            enqueued_recovery = await enqueue_semantic_recovery_chunk(
                                session,
                                eligible_reasons=eligible_recovery,
                                limit=1 if is_trial else SEMANTIC_RECOVERY_BATCH_SIZE,
                            )
                            if enqueued_recovery > 0:
                                job = await claim_next_job(
                                    session,
                                    worker_id=worker_id,
                                    job_types=tuple(job_type_max_priorities.keys()),
                                    lease_seconds=lease_seconds,
                                    job_type_max_priorities=job_type_max_priorities,
                                )
                        await session.commit()

                    if job is None:
                        if loaded_shadow_model is not None:
                            await llm_adapter.unload_models([loaded_shadow_model])
                            loaded_shadow_model = None
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
                        continue

                    if in_flight is not None:
                        in_flight[worker_id] = (job.id, job.attempts)
                    if stages_seen is not None and job.job_type != SHADOW_ENRICH_JOB_TYPE:
                        stages_seen.add(job.job_type)
                    keep_in_flight = False
                    try:
                        try:
                            # Re-read under LOCK_LLM_SLOT inside the claim-guarded try so
                            # cancellation or shared-config sync errors release the claimed job
                            # back to ('queued', attempts-1) without consuming an attempt
                            # (MI-03, MI-03-F1, MI-03-F3, MC-05, H-08).
                            (
                                dispatch_eff_cfg,
                                last_seen_llm_config,
                            ) = await _sync_slot_llm_config_for_dispatch(
                                session_factory,
                                llm_adapter,
                                cfg,
                                chat_breaker=chat_breaker,
                                last_seen_llm_config=last_seen_llm_config,
                                pending_unload_model=pending_unload_model,
                            )
                        except Exception:
                            await _release_claimed_job(
                                session_factory,
                                job_id=job.id,
                                worker_id=worker_id,
                                claimed_attempt=job.attempts,
                            )
                            raise
                        pending_unload_model = None
                        if (
                            job.job_type != SHADOW_ENRICH_JOB_TYPE
                            and loaded_shadow_model is not None
                        ):
                            if loaded_shadow_model != dispatch_eff_cfg.chat_model:
                                await llm_adapter.unload_models([loaded_shadow_model])
                            loaded_shadow_model = None
                        if job.job_type == "cluster_item":
                            await execute_cluster_job_with_breaker(
                                session_factory,
                                llm_adapter,
                                job=job,
                                worker_id=worker_id,
                                embed_breaker=slot_embed_breaker,
                                chat_breaker=chat_breaker,
                                settings=cfg,
                                counters=counters,
                                heartbeat_interval=heartbeat_interval_seconds,
                                lease_seconds=lease_seconds,
                                effective_llm_config=dispatch_eff_cfg,
                            )
                        elif job.job_type == "enrich_digest_entry":
                            await execute_enrich_digest_entry_with_breaker(
                                session_factory,
                                llm_adapter,
                                job=job,
                                worker_id=worker_id,
                                breaker=chat_breaker,
                                counters=counters,
                                heartbeat_interval=heartbeat_interval_seconds,
                                lease_seconds=lease_seconds,
                                effective_llm_config=dispatch_eff_cfg,
                            )
                        elif job.job_type == "ground_digest_transcript":
                            await execute_ground_digest_transcript_with_breaker(
                                session_factory,
                                llm_adapter,
                                job=job,
                                worker_id=worker_id,
                                breaker=chat_breaker,
                                counters=counters,
                                heartbeat_interval=heartbeat_interval_seconds,
                                lease_seconds=lease_seconds,
                                effective_llm_config=dispatch_eff_cfg,
                            )
                        elif job.job_type == "transcribe_audio":
                            await execute_transcribe_audio_with_breaker(
                                session_factory,
                                active_transcriber,
                                job=job,
                                worker_id=worker_id,
                                transcriber_breaker=slot_transcriber_breaker,
                                settings=cfg,
                                counters=counters,
                                heartbeat_interval=heartbeat_interval_seconds,
                                lease_seconds=lease_seconds,
                            )
                        elif job.job_type == "refresh_digest_coverage":
                            await execute_refresh_digest_coverage_with_breaker(
                                session_factory,
                                llm_adapter,
                                job=job,
                                worker_id=worker_id,
                                embed_breaker=slot_embed_breaker,
                                counters=counters,
                                heartbeat_interval=heartbeat_interval_seconds,
                                lease_seconds=lease_seconds,
                            )
                        elif job.job_type == SHADOW_ENRICH_JOB_TYPE:
                            # Unload prior model once when entering shadow burst (MC-05, ME-14)
                            if active_shadow_trial is not None:
                                prev_loaded = loaded_shadow_model or dispatch_eff_cfg.chat_model
                                if prev_loaded != active_shadow_trial.candidate_model:
                                    await llm_adapter.unload_models([prev_loaded])
                                loaded_shadow_model = active_shadow_trial.candidate_model
                            await execute_shadow_enrich_job_with_breaker(
                                session_factory,
                                llm_adapter,
                                job=job,
                                worker_id=worker_id,
                                settings=cfg,
                                active_prod_model=dispatch_eff_cfg.chat_model,
                                heartbeat_interval=heartbeat_interval_seconds,
                                lease_seconds=lease_seconds,
                            )
                        else:
                            await execute_enrich_job_with_breaker(
                                session_factory,
                                llm_adapter,
                                job=job,
                                worker_id=worker_id,
                                breaker=chat_breaker,
                                embed_breaker_open=slot_embed_breaker.is_open,
                                settings=cfg,
                                counters=counters,
                                heartbeat_interval=heartbeat_interval_seconds,
                                lease_seconds=lease_seconds,
                                effective_llm_config=dispatch_eff_cfg,
                            )
                        _note_if_llm_breaker_open()
                    except asyncio.CancelledError:
                        # Only cancellation releases a dispatched job without consuming an
                        # attempt; errors escaping a stage executor stay running so the lease
                        # reaper counts the attempt (MI-03-F3, H-08). Keep in_flight intact if
                        # release fails or is interrupted so shutdown fallback releases it (RW-02).
                        keep_in_flight = True
                        await _release_claimed_job(
                            session_factory,
                            job_id=job.id,
                            worker_id=worker_id,
                            claimed_attempt=job.attempts,
                        )
                        keep_in_flight = False
                        raise
                    finally:
                        if in_flight is not None and not keep_in_flight:
                            in_flight.pop(worker_id, None)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Transient error in LLM daemon loop; continuing after backoff (L1)"
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=idle_poll_seconds)
    finally:
        if loaded_shadow_model is not None:
            with contextlib.suppress(Exception):
                await llm_adapter.unload_models([loaded_shadow_model])
            loaded_shadow_model = None
        if owns_transcriber:
            await active_transcriber.aclose()


async def _has_pending_semantic_reasons(
    session: AsyncSession,
    *,
    reasons: Sequence[str],
    feed_id: uuid.UUID | None = None,
) -> set[str]:
    if not reasons:
        return set()
    conds: list[object] = [Item.semantic_pending_reason.in_(list(reasons))]
    if feed_id is not None:
        conds.append(Item.feed_id == feed_id)
    rows = (
        (
            await session.execute(
                sa.select(Item.semantic_pending_reason).distinct().where(*conds)  # type: ignore[arg-type]
            )
        )
        .scalars()
        .all()
    )
    return {str(r) for r in rows if r is not None}


async def run_llm_once_slot(
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    worker_id: str,
    deadline: float,
    work_changed: asyncio.Event,
    io_done: asyncio.Event,
    allowed_job_types: Sequence[str] = LLM_JOB_TYPES,
    feed_id: uuid.UUID | None = None,
    settings: Settings | None = None,
    transcriber_adapter: TranscriberAdapter | None = None,
    counters: LLMCountersLike | None = None,
    heartbeat_interval_seconds: float = LLM_HEARTBEAT_INTERVAL_SECONDS,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
    before_claim_hook: Callable[[], Awaitable[None]] | None = None,
) -> LLMSlotOnceResult:
    """Single concurrency-1 LLM drain slot for worker run-once with independent breakers (1i)."""
    cfg = settings or get_settings()
    allowed_set = {jt for jt in allowed_job_types if jt in LLM_JOB_TYPES}
    if not allowed_set:
        return LLMSlotOnceResult()

    if not cfg.embed_configured:
        # X-11: Clear any stale worker-owned embed outage marker when embeddings are disabled
        await clear_worker_embed_outage(session_factory)
    if not cfg.transcriber_configured:
        await clear_worker_transcriber_outage(session_factory)

    owns_transcriber = transcriber_adapter is None
    active_transcriber = transcriber_adapter or TranscriberAdapter(cfg)

    chat_breaker = LLMCircuitBreaker()
    embed_breaker = LLMCircuitBreaker()
    transcriber_breaker = LLMCircuitBreaker()
    enrich_enabled = "enrich_item" in allowed_set
    digest_entry_enabled = "enrich_digest_entry" in allowed_set
    ground_transcript_enabled = "ground_digest_transcript" in allowed_set
    transcribe_enabled = "transcribe_audio" in allowed_set
    coverage_refresh_enabled = "refresh_digest_coverage" in allowed_set
    cluster_enabled = "cluster_item" in allowed_set
    shadow_enabled = SHADOW_ENRICH_JOB_TYPE in allowed_set
    active_shadow_trial_once: Any = None
    gate_reasons: list[str] = []
    gated_types: set[str] = set()
    embed_health_verified = False
    chat_health_verified = False

    def _record_gate(jtype: str, reason: str | None) -> None:
        gated_types.add(jtype)
        if reason and reason not in gate_reasons:
            gate_reasons.append(reason)

    async def _evaluate_active_filters() -> tuple[
        dict[str, int | None], EnrichmentGateDecision, EnrichmentGateDecision
    ]:
        nonlocal \
            enrich_enabled, \
            digest_entry_enabled, \
            ground_transcript_enabled, \
            transcribe_enabled, \
            active_shadow_trial_once
        async with session_factory() as session:
            c_gate, e_gate = await load_slot_gates(
                session,
                is_run_once=True,
                llm_configured=llm_adapter.configured,
                embed_configured=cfg.embed_configured,
                embed_breaker_open=embed_breaker.is_open,
            )
            app_s = await session.get(AppSettings, 1)
            audio_enabled = bool(app_s.audio_enabled) if app_s is not None else True
            shadow_ok, active_shadow_trial_once = await is_shadow_claiming_allowed(
                session,
                chat_breaker_open=chat_breaker.is_open,
                chat_breaker_half_open=chat_breaker.half_open,
            )
        filters: dict[str, int | None] = {}
        if cluster_enabled:
            if c_gate.allow_any:
                filters["cluster_item"] = c_gate.max_priority
            else:
                _record_gate("cluster_item", c_gate.reason)
        if enrich_enabled:
            if e_gate.allow_any and not chat_breaker.is_open:
                filters["enrich_item"] = e_gate.max_priority
            else:
                enrich_enabled = False
                _record_gate(
                    "enrich_item",
                    chat_breaker.reason if chat_breaker.is_open else e_gate.reason,
                )
        if digest_entry_enabled:
            if e_gate.allow_any and not chat_breaker.is_open:
                filters["enrich_digest_entry"] = e_gate.max_priority
            else:
                digest_entry_enabled = False
                _record_gate(
                    "enrich_digest_entry",
                    chat_breaker.reason if chat_breaker.is_open else e_gate.reason,
                )
        if ground_transcript_enabled:
            if e_gate.allow_any and not chat_breaker.is_open:
                filters["ground_digest_transcript"] = e_gate.max_priority
            else:
                ground_transcript_enabled = False
                _record_gate(
                    "ground_digest_transcript",
                    chat_breaker.reason if chat_breaker.is_open else e_gate.reason,
                )
        if transcribe_enabled:
            if audio_enabled and active_transcriber.configured and not transcriber_breaker.is_open:
                filters["transcribe_audio"] = None
            else:
                transcribe_enabled = False
                t_reason = (
                    transcriber_breaker.reason
                    if transcriber_breaker.is_open
                    else ("audio_disabled" if not audio_enabled else "transcriber_unconfigured")
                )
                _record_gate("transcribe_audio", t_reason)
        if coverage_refresh_enabled:
            if c_gate.allow_any:
                filters["refresh_digest_coverage"] = c_gate.max_priority
            elif e_gate.allow_any:
                filters["refresh_digest_coverage"] = e_gate.max_priority
            else:
                _record_gate("refresh_digest_coverage", c_gate.reason or e_gate.reason)
        if (
            shadow_enabled
            and e_gate.allow_any
            and shadow_ok
            and active_shadow_trial_once is not None
        ):
            filters[SHADOW_ENRICH_JOB_TYPE] = None
        return filters, c_gate, e_gate

    async def _maybe_enqueue_cron_recovery(
        c_gate: EnrichmentGateDecision,
        e_gate: EnrichmentGateDecision,
    ) -> int:
        nonlocal embed_health_verified, chat_health_verified, enrich_enabled
        if not cluster_enabled or not cfg.embed_configured or embed_breaker.is_open:
            return 0
        eligible = _compute_eligible_recovery_reasons(
            embed_configured=cfg.embed_configured,
            llm_configured=llm_adapter.configured,
            embed_breaker=embed_breaker,
            chat_breaker=chat_breaker,
            cluster_gate=c_gate,
            enrich_gate=e_gate,
        )
        if not eligible:
            return 0

        async with session_factory() as session:
            present = await _has_pending_semantic_reasons(
                session, reasons=eligible, feed_id=feed_id
            )
        if not present:
            return 0

        # Probe once before first recovery chunk in this run-once process (J-03-F1)
        if not embed_health_verified:
            e_health = await llm_adapter.check_embed_health(force=True)
            if e_health.status == "ok":
                embed_health_verified = True
            else:
                err_msg = e_health.error or f"Embed health status={e_health.status}"
                embed_breaker.record_outage(reason=e_health.status, error=err_msg)
                await record_worker_embed_outage(session_factory, error=err_msg)
                return 0

        if "chat_outage" in present and not chat_health_verified:
            async with session_factory() as session:
                eff_cfg = await load_effective_llm_config(
                    session, cfg, server_n_ctx=getattr(llm_adapter, "server_n_ctx", None)
                )
            c_health = await llm_adapter.check_llm_health(
                force=True, model=eff_cfg.chat_model, num_ctx=eff_cfg.num_ctx
            )
            if c_health.status == "ok":
                chat_health_verified = True
            else:
                err_msg = c_health.error or f"LLM health status={c_health.status}"
                chat_breaker.record_outage(reason=c_health.status, error=err_msg)
                await record_worker_llm_outage(session_factory, error=err_msg)
                enrich_enabled = False
                _record_gate("enrich_item", c_health.status)

        final_reasons = _compute_eligible_recovery_reasons(
            embed_configured=cfg.embed_configured,
            llm_configured=llm_adapter.configured,
            embed_breaker=embed_breaker,
            chat_breaker=chat_breaker,
            cluster_gate=c_gate,
            enrich_gate=e_gate,
        )
        if not final_reasons:
            return 0

        async with session_factory() as session:
            count = await enqueue_semantic_recovery_chunk(
                session,
                eligible_reasons=final_reasons,
                limit=SEMANTIC_RECOVERY_BATCH_SIZE,
                feed_id=feed_id,
            )
            await session.commit()
        return count

    # Evaluate gates immediately before acquiring LOCK_LLM_SLOT
    loaded_shadow_model_once: str | None = None
    try:
        init_filters, _, _ = await _evaluate_active_filters()
        if not init_filters:
            return LLMSlotOnceResult(
                gate_reason="; ".join(gate_reasons) if gate_reasons else None,
                gated_job_types=tuple(sorted(gated_types)),
            )

        async with advisory_session_lock(engine, LOCK_LLM_SLOT) as locked:
            if not locked:
                return LLMSlotOnceResult(
                    gate_reason="llm_slot_busy",
                    gated_job_types=tuple(sorted(allowed_set)),
                )

            last_seen_llm_config: tuple[str, int] | None = None
            while True:
                if time.monotonic() >= deadline:
                    return LLMSlotOnceResult(
                        gate_reason="; ".join(gate_reasons) if gate_reasons else None,
                        timed_out=True,
                        gated_job_types=tuple(sorted(gated_types)),
                    )

                async with session_factory() as session:
                    cur_eff_cfg = await load_effective_llm_config(
                        session, cfg, server_n_ctx=getattr(llm_adapter, "server_n_ctx", None)
                    )
                cur_pair = (cur_eff_cfg.chat_model, cur_eff_cfg.num_ctx)
                if last_seen_llm_config is None:
                    last_seen_llm_config = cur_pair
                elif last_seen_llm_config != cur_pair:
                    prev_model, prev_ctx = last_seen_llm_config
                    logger.info(
                        "llm_config_changed_detected",
                        extra={
                            "prev_model": prev_model,
                            "new_model": cur_pair[0],
                            "prev_num_ctx": prev_ctx,
                            "new_num_ctx": cur_pair[1],
                        },
                    )
                    chat_breaker.reset_for_config_change()
                    llm_adapter.invalidate_health_cache()
                    if prev_model != cur_pair[0]:
                        await llm_adapter.unload_models([prev_model])
                    last_seen_llm_config = cur_pair

                filters, c_gate, e_gate = await _evaluate_active_filters()
                if not filters:
                    return LLMSlotOnceResult(
                        gate_reason="; ".join(gate_reasons) if gate_reasons else None,
                        gated_job_types=tuple(sorted(gated_types)),
                    )

                if before_claim_hook is not None:
                    await before_claim_hook()

                async with session_factory() as session:
                    job = await claim_next_job(
                        session,
                        worker_id=worker_id,
                        job_types=tuple(filters.keys()),
                        lease_seconds=lease_seconds,
                        feed_id=feed_id,
                        job_type_max_priorities=filters,
                    )
                    await session.commit()

                if job is None:
                    # Sweep next steady-state semantic recovery chunk when queue is clear (J-03-F1)
                    if "cluster_item" in filters:
                        swept = await _maybe_enqueue_cron_recovery(c_gate, e_gate)
                        if swept > 0:
                            continue

                    if io_done.is_set():
                        async with session_factory() as session:
                            job = await claim_next_job(
                                session,
                                worker_id=worker_id,
                                job_types=tuple(filters.keys()),
                                lease_seconds=lease_seconds,
                                feed_id=feed_id,
                                job_type_max_priorities=filters,
                            )
                            await session.commit()
                        if job is None:
                            if "cluster_item" in filters:
                                swept = await _maybe_enqueue_cron_recovery(c_gate, e_gate)
                                if swept > 0:
                                    continue
                            return LLMSlotOnceResult(
                                gate_reason="; ".join(gate_reasons) if gate_reasons else None,
                                gated_job_types=tuple(sorted(gated_types)),
                            )
                    else:
                        work_changed.clear()
                        wait_budget = min(0.5, max(0.05, deadline - time.monotonic()))
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(work_changed.wait(), timeout=wait_budget)
                        continue

                try:
                    try:
                        # Re-read under LOCK_LLM_SLOT inside the claim-guarded try so
                        # cancellation or shared-config sync errors release the claimed job
                        # without consuming an attempt (MI-03, MI-03-F1, MI-03-F3, H-08).
                        (
                            dispatch_eff_cfg,
                            last_seen_llm_config,
                        ) = await _sync_slot_llm_config_for_dispatch(
                            session_factory,
                            llm_adapter,
                            cfg,
                            chat_breaker=chat_breaker,
                            last_seen_llm_config=last_seen_llm_config,
                        )
                    except Exception:
                        await _release_claimed_job(
                            session_factory,
                            job_id=job.id,
                            worker_id=worker_id,
                            claimed_attempt=job.attempts,
                        )
                        raise
                    if (
                        job.job_type != SHADOW_ENRICH_JOB_TYPE
                        and loaded_shadow_model_once is not None
                    ):
                        if loaded_shadow_model_once != dispatch_eff_cfg.chat_model:
                            await llm_adapter.unload_models([loaded_shadow_model_once])
                        loaded_shadow_model_once = None
                    if job.job_type == "cluster_item":
                        await execute_cluster_job_with_breaker(
                            session_factory,
                            llm_adapter,
                            job=job,
                            worker_id=worker_id,
                            embed_breaker=embed_breaker,
                            chat_breaker=chat_breaker,
                            settings=cfg,
                            counters=counters,
                            probe_verified_healthy=embed_health_verified,
                            heartbeat_interval=heartbeat_interval_seconds,
                            lease_seconds=lease_seconds,
                            effective_llm_config=dispatch_eff_cfg,
                        )
                        if not embed_breaker.is_open and cfg.embed_configured:
                            embed_health_verified = True
                        if chat_breaker.is_open and enrich_enabled:
                            enrich_enabled = False
                            _record_gate("enrich_item", chat_breaker.reason)
                        if chat_breaker.is_open and digest_entry_enabled:
                            digest_entry_enabled = False
                            _record_gate("enrich_digest_entry", chat_breaker.reason)
                        if chat_breaker.is_open and ground_transcript_enabled:
                            ground_transcript_enabled = False
                            _record_gate("ground_digest_transcript", chat_breaker.reason)
                    elif job.job_type == "enrich_digest_entry":
                        outage_reason = await execute_enrich_digest_entry_with_breaker(
                            session_factory,
                            llm_adapter,
                            job=job,
                            worker_id=worker_id,
                            breaker=chat_breaker,
                            counters=counters,
                            heartbeat_interval=heartbeat_interval_seconds,
                            lease_seconds=lease_seconds,
                            effective_llm_config=dispatch_eff_cfg,
                        )
                        if outage_reason is not None:
                            digest_entry_enabled = False
                            _record_gate("enrich_digest_entry", outage_reason)
                            if enrich_enabled:
                                enrich_enabled = False
                                _record_gate("enrich_item", outage_reason)
                            if ground_transcript_enabled:
                                ground_transcript_enabled = False
                                _record_gate("ground_digest_transcript", outage_reason)
                        else:
                            chat_health_verified = True
                    elif job.job_type == "ground_digest_transcript":
                        outage_reason = await execute_ground_digest_transcript_with_breaker(
                            session_factory,
                            llm_adapter,
                            job=job,
                            worker_id=worker_id,
                            breaker=chat_breaker,
                            counters=counters,
                            heartbeat_interval=heartbeat_interval_seconds,
                            lease_seconds=lease_seconds,
                            effective_llm_config=dispatch_eff_cfg,
                        )
                        if outage_reason is not None:
                            ground_transcript_enabled = False
                            _record_gate("ground_digest_transcript", outage_reason)
                            if enrich_enabled:
                                enrich_enabled = False
                                _record_gate("enrich_item", outage_reason)
                            if digest_entry_enabled:
                                digest_entry_enabled = False
                                _record_gate("enrich_digest_entry", outage_reason)
                        else:
                            chat_health_verified = True
                    elif job.job_type == "transcribe_audio":
                        t_outage = await execute_transcribe_audio_with_breaker(
                            session_factory,
                            active_transcriber,
                            job=job,
                            worker_id=worker_id,
                            transcriber_breaker=transcriber_breaker,
                            settings=cfg,
                            counters=counters,
                            heartbeat_interval=heartbeat_interval_seconds,
                            lease_seconds=lease_seconds,
                        )
                        if t_outage is not None:
                            transcribe_enabled = False
                            _record_gate("transcribe_audio", t_outage)
                    elif job.job_type == "refresh_digest_coverage":
                        await execute_refresh_digest_coverage_with_breaker(
                            session_factory,
                            llm_adapter,
                            job=job,
                            worker_id=worker_id,
                            embed_breaker=embed_breaker,
                            counters=counters,
                            heartbeat_interval=heartbeat_interval_seconds,
                            lease_seconds=lease_seconds,
                        )
                    elif job.job_type == SHADOW_ENRICH_JOB_TYPE:
                        if active_shadow_trial_once is not None:
                            prev_loaded = loaded_shadow_model_once or dispatch_eff_cfg.chat_model
                            if prev_loaded != active_shadow_trial_once.candidate_model:
                                await llm_adapter.unload_models([prev_loaded])
                            loaded_shadow_model_once = active_shadow_trial_once.candidate_model
                        await execute_shadow_enrich_job_with_breaker(
                            session_factory,
                            llm_adapter,
                            job=job,
                            worker_id=worker_id,
                            settings=cfg,
                            active_prod_model=dispatch_eff_cfg.chat_model,
                            heartbeat_interval=heartbeat_interval_seconds,
                            lease_seconds=lease_seconds,
                        )
                    else:
                        outage_reason = await execute_enrich_job_with_breaker(
                            session_factory,
                            llm_adapter,
                            job=job,
                            worker_id=worker_id,
                            breaker=chat_breaker,
                            embed_breaker_open=embed_breaker.is_open,
                            settings=cfg,
                            counters=counters,
                            heartbeat_interval=heartbeat_interval_seconds,
                            lease_seconds=lease_seconds,
                            effective_llm_config=dispatch_eff_cfg,
                        )
                        if outage_reason is not None:
                            enrich_enabled = False
                            _record_gate("enrich_item", outage_reason)
                            if digest_entry_enabled:
                                digest_entry_enabled = False
                                _record_gate("enrich_digest_entry", outage_reason)
                            if ground_transcript_enabled:
                                ground_transcript_enabled = False
                                _record_gate("ground_digest_transcript", outage_reason)
                        else:
                            chat_health_verified = True
                except asyncio.CancelledError:
                    await _release_claimed_job(
                        session_factory,
                        job_id=job.id,
                        worker_id=worker_id,
                        claimed_attempt=job.attempts,
                    )
                    raise
    finally:
        if loaded_shadow_model_once is not None:
            with contextlib.suppress(Exception):
                await llm_adapter.unload_models([loaded_shadow_model_once])
            loaded_shadow_model_once = None
        if owns_transcriber:
            await active_transcriber.aclose()
