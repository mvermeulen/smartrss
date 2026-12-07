"""Blind A/B shadow enrichment stage, scheduler batch enqueue & failure isolation (1l §6.3).

Critical module (>= 90% branch+line coverage gate, 1l §10.1).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.config import Settings, get_settings, redact_secret
from smartrss.db.models import (
    Feed,
    InterestProfile,
    Item,
    ItemEnrichment,
    Job,
    ModelAbTrial,
    PromptConfig,
    ResearchSource,
)
from smartrss.domain.evaluation import EvalResearchSource
from smartrss.domain.llm_catalog import canonical_model_name, load_catalog
from smartrss.domain.llm_config import resolve_effective_llm_config
from smartrss.feedback.service import (
    load_active_feed_instruction_texts,
    load_winning_vote_event_for_item,
)
from smartrss.jobs.queue import (
    DEFAULT_LLM_LEASE_SECONDS,
    complete_job,
    compute_queue_wait_ms,
    enqueue_job,
    fail_job_with_payload,
    heartbeat_job,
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
from smartrss.llm.eval_runner import _call_adapter_with_overflow_recovery
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    CalibrationExamplePromptInput,
    compute_feed_instructions_hash,
)

logger = logging.getLogger(__name__)

SHADOW_ENRICH_JOB_TYPE = "shadow_enrich_item"
SHADOW_ENRICH_PRIORITY = 120
SHADOW_ENRICH_MAX_ATTEMPTS = 2
MAX_SHADOW_CONSECUTIVE_FAILURES = 5
MAX_SHADOW_OUTAGE_RELEASES = 3
SHADOW_OUTAGE_RETRY_DELAY_SECONDS = 60
SHADOW_LOOKBACK_HOURS = 72
SHADOW_CANDIDATE_SCAN_MULTIPLIER = 5
SHADOW_CANDIDATE_SCAN_MAX = 200

PROD_LLM_JOB_TYPES: tuple[str, ...] = (
    "cluster_item",
    "enrich_digest_entry",
    "refresh_digest_coverage",
    "transcribe_audio",
    "ground_digest_transcript",
    "enrich_item",
)

_COUNT_CLAIMABLE_PROD_LLM_SQL = sa.text(
    """
    SELECT COUNT(*)::int
    FROM jobs
    WHERE job_type = ANY(CAST(:prod_llm_types AS text[]))
      AND (status = 'running' OR (status = 'queued' AND run_after <= now()))
    """
)


@dataclass(frozen=True, slots=True)
class ActivePromptState:
    """Snapshot of active prompt_configs and interest_profiles for baseline parity checks."""

    system_prompt_id: uuid.UUID | None
    system_template: str
    user_prompt_id: uuid.UUID | None
    user_template: str
    interest_profile_version: int | None
    interest_profile_markdown: str


async def count_claimable_prod_llm_jobs(session: AsyncSession) -> int:
    """Count running or immediately claimable production LLM jobs (ME-05)."""
    res = await session.execute(
        _COUNT_CLAIMABLE_PROD_LLM_SQL,
        {"prod_llm_types": list(PROD_LLM_JOB_TYPES)},
    )
    return int(res.scalar_one() or 0)


async def load_active_prompt_state(session: AsyncSession) -> ActivePromptState:
    """Load currently active system/user prompt configs and InterestProfile."""
    rows = list(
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
    by_name = {r.name: r for r in rows}
    sys_row = by_name.get("enrichment_system")
    usr_row = by_name.get("enrichment_user")
    ip_row = (
        await session.execute(sa.select(InterestProfile).where(InterestProfile.is_active.is_(True)))
    ).scalar_one_or_none()
    return ActivePromptState(
        system_prompt_id=sys_row.id if sys_row is not None else None,
        system_template=(
            sys_row.template_text if sys_row is not None else DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE
        ),
        user_prompt_id=usr_row.id if usr_row is not None else None,
        user_template=(
            usr_row.template_text if usr_row is not None else DEFAULT_ENRICHMENT_USER_TEMPLATE
        ),
        interest_profile_version=ip_row.version if ip_row is not None else None,
        interest_profile_markdown=ip_row.profile_markdown if ip_row is not None else "",
    )


def baseline_matches_trial_and_prompts(
    baseline: ItemEnrichment,
    *,
    trial: ModelAbTrial,
    active_prompts: ActivePromptState,
    expected_feed_instructions_hash: str | None,
    env_num_ctx: int,
    catalog: Any,
) -> bool:
    """Verify NULL-safe baseline parity against trial and active prompt/feed state (ME-02-F1)."""
    if baseline.status != "completed" or not baseline.is_current or baseline.trial_id is not None:
        return False
    base_canon = canonical_model_name(baseline.model_name, catalog=catalog)
    eff_base_ctx = baseline.num_ctx if baseline.num_ctx is not None else env_num_ctx
    if base_canon != trial.baseline_model or eff_base_ctx != trial.baseline_num_ctx:
        return False
    if baseline.prompt_config_id != active_prompts.system_prompt_id:
        return False
    if baseline.user_prompt_config_id != active_prompts.user_prompt_id:
        return False
    if baseline.interest_profile_version != active_prompts.interest_profile_version:
        return False
    return baseline.feed_instructions_hash == expected_feed_instructions_hash


async def is_shadow_claiming_allowed(
    session: AsyncSession,
    *,
    chat_breaker_open: bool,
    chat_breaker_half_open: bool,
) -> tuple[bool, ModelAbTrial | None]:
    """Check whether LLM slot may claim shadow_enrich_item jobs right now (ME-05, ME-06)."""
    if chat_breaker_open or chat_breaker_half_open:
        return False, None
    trial = (
        await session.execute(sa.select(ModelAbTrial).where(ModelAbTrial.status == "active"))
    ).scalar_one_or_none()
    if trial is None:
        return False, None
    prod_backlog = await count_claimable_prod_llm_jobs(session)
    if prod_backlog >= trial.queue_pause_threshold:
        return False, trial
    return True, trial


async def enqueue_shadow_enrich_batch(
    session: AsyncSession,
    *,
    env_settings: Settings | None = None,
) -> int:
    """Scheduler-tick batch enqueue for active blind A/B trial under FOR UPDATE (ME-14, ME-17)."""
    cfg = env_settings or get_settings()
    trial = (
        await session.execute(
            sa.select(ModelAbTrial).where(ModelAbTrial.status == "active").with_for_update()
        )
    ).scalar_one_or_none()
    if trial is None:
        return 0

    prod_backlog = await count_claimable_prod_llm_jobs(session)
    if prod_backlog >= trial.queue_pause_threshold:
        return 0

    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    utc_day_start = db_now.replace(hour=0, minute=0, second=0, microsecond=0)

    completed_today = int(
        (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(ItemEnrichment)
                .where(
                    ItemEnrichment.trial_id == trial.id,
                    ItemEnrichment.created_at >= utc_day_start,
                )
            )
        ).scalar_one()
        or 0
    )
    active_jobs_count = int(
        (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(Job)
                .where(
                    Job.job_type == SHADOW_ENRICH_JOB_TYPE,
                    Job.status.in_(("queued", "running")),
                    Job.dedupe_key.like(f"shadow:{trial.id}:%"),
                )
            )
        ).scalar_one()
        or 0
    )
    remaining = int(trial.daily_shadow_quota) - (completed_today + active_jobs_count)
    if remaining <= 0:
        return 0

    active_prompts = await load_active_prompt_state(session)
    catalog = load_catalog()
    lookback_cutoff = db_now - timedelta(hours=SHADOW_LOOKBACK_HOURS)

    shadow_alias = sa.orm.aliased(ItemEnrichment)
    has_shadow_row = sa.exists(
        sa.select(sa.literal(1))
        .select_from(shadow_alias)
        .where(
            shadow_alias.trial_id == trial.id,
            shadow_alias.item_id == Item.id,
        )
    )
    has_shadow_job = sa.exists(
        sa.select(sa.literal(1))
        .select_from(Job)
        .where(
            Job.job_type == SHADOW_ENRICH_JOB_TYPE,
            Job.dedupe_key == sa.literal(f"shadow:{trial.id}:") + sa.cast(Item.id, sa.String),
            Job.status.in_(("queued", "running", "failed")),
        )
    )

    # EV-16: Push baseline model + effective num_ctx parity into SQL WHERE so rows enriched by
    # another model cannot fill the scan window and starve eligible items.
    base_model_filter = sa.or_(
        ItemEnrichment.model_name == trial.baseline_model,
        ItemEnrichment.model_name == f"{trial.baseline_model}:latest",
        ItemEnrichment.model_name.like(f"{trial.baseline_model}-ctx%"),
    )

    # NULL-safe equality via IS NOT DISTINCT FROM (ME-02-F1)
    stmt = (
        sa.select(Item, Feed, ItemEnrichment)
        .join(Feed, Feed.id == Item.feed_id)
        .join(
            ItemEnrichment,
            sa.and_(
                ItemEnrichment.item_id == Item.id,
                ItemEnrichment.is_current.is_(True),
                ItemEnrichment.trial_id.is_(None),
            ),
        )
        .where(
            Feed.status == "active",
            Feed.content_kind == "article",
            Item.fetched_at >= lookback_cutoff,
            ItemEnrichment.status == "completed",
            base_model_filter,
            sa.func.coalesce(ItemEnrichment.num_ctx, cfg.llm_num_ctx) == trial.baseline_num_ctx,
            ItemEnrichment.prompt_config_id.is_not_distinct_from(active_prompts.system_prompt_id),
            ItemEnrichment.user_prompt_config_id.is_not_distinct_from(
                active_prompts.user_prompt_id
            ),
            ItemEnrichment.interest_profile_version.is_not_distinct_from(
                active_prompts.interest_profile_version
            ),
            sa.not_(has_shadow_row),
            sa.not_(has_shadow_job),
        )
        .order_by(
            sa.case((Item.state == "unread", 0), else_=1).asc(),
            Item.fetched_at.desc(),
            Item.id.desc(),
        )
        .limit(
            min(SHADOW_CANDIDATE_SCAN_MAX, max(remaining * SHADOW_CANDIDATE_SCAN_MULTIPLIER, 20))
        )
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return 0

    feed_hash_cache: dict[uuid.UUID, str | None] = {}
    enqueued = 0
    for item, feed, enr in rows:
        if enqueued >= remaining:
            break
        if feed.id not in feed_hash_cache:
            active_notes = await load_active_feed_instruction_texts(session, feed.id)
            feed_hash_cache[feed.id] = compute_feed_instructions_hash(
                feed.curation_instructions or "", active_notes
            )
        if not baseline_matches_trial_and_prompts(
            enr,
            trial=trial,
            active_prompts=active_prompts,
            expected_feed_instructions_hash=feed_hash_cache[feed.id],
            env_num_ctx=cfg.llm_num_ctx,
            catalog=catalog,
        ):
            continue

        jid = await enqueue_job(
            session,
            job_type=SHADOW_ENRICH_JOB_TYPE,
            dedupe_key=f"shadow:{trial.id}:{item.id}",
            feed_id=item.feed_id,
            item_id=item.id,
            priority=SHADOW_ENRICH_PRIORITY,
            max_attempts=SHADOW_ENRICH_MAX_ATTEMPTS,
            payload={
                "trial_id": str(trial.id),
                "baseline_enrichment_id": str(enr.id),
            },
            bump_existing=False,
        )
        if jid is not None:
            enqueued += 1

    return enqueued


async def _load_calibration_inputs_by_item_ids(
    session: AsyncSession,
    *,
    item_ids_raw: Sequence[str],
    target_feed_id: uuid.UUID,
) -> list[CalibrationExamplePromptInput]:
    """Reconstruct exact calibration examples used by the baseline enrichment (ME-02)."""
    parsed_ids: list[uuid.UUID] = []
    for raw in item_ids_raw:
        try:
            parsed_ids.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not parsed_ids:
        return []

    rows = (
        await session.execute(
            sa.select(Item, Feed).join(Feed, Feed.id == Item.feed_id).where(Item.id.in_(parsed_ids))
        )
    ).all()
    by_id = {item.id: (item, feed) for item, feed in rows}

    out: list[CalibrationExamplePromptInput] = []
    for cid in parsed_ids:
        pair = by_id.get(cid)
        if pair is None:
            continue
        c_item, c_feed = pair
        vote = await load_winning_vote_event_for_item(session, cid)
        if vote is None or vote.feedback_type not in ("thumbs_up", "thumbs_down"):
            continue
        raw_tier = (vote.payload or {}).get("relevance_tier")
        snap_tier = int(raw_tier) if isinstance(raw_tier, int) and 1 <= raw_tier <= 5 else None
        out.append(
            CalibrationExamplePromptInput(
                item_id=str(cid),
                feed_title=c_feed.title,
                item_title=c_item.title,
                is_same_feed=(c_feed.id == target_feed_id),
                feedback_type=vote.feedback_type,
                reason_text=vote.reason_text,
                snapshot_tier=snap_tier,
            )
        )
    return out


async def run_shadow_enrich_item(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    claimed_attempt: int,
    settings: Settings | None = None,
    before_post_io_hook: Any | None = None,
) -> str:
    """Execute one shadow_enrich_item job with strict D10, C1, C3, C10 isolation (1l §6.3)."""
    cfg = settings or get_settings()
    started_mono = time.monotonic()
    queue_wait_ms = compute_queue_wait_ms(job)

    payload = job.payload or {}
    raw_trial_id = payload.get("trial_id")
    if not raw_trial_id or job.item_id is None:
        async with session_factory() as session:
            await complete_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=job.item_id,
            )
            await session.commit()
        return "skipped_invalid_payload"

    try:
        trial_id = uuid.UUID(str(raw_trial_id))
    except ValueError:
        async with session_factory() as session:
            await complete_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=job.item_id,
            )
            await session.commit()
        return "skipped_invalid_payload"

    item_id = job.item_id
    catalog = load_catalog()

    # Phase 1: Snapshot inputs and verify baseline parity, then close tx before LLM I/O (C1)
    async with session_factory() as session:
        trial = await session.get(ModelAbTrial, trial_id)
        item = await session.get(Item, item_id)
        if trial is None or trial.status != "active" or item is None:
            await complete_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=item_id,
            )
            await session.commit()
            return "skipped_trial_inactive"

        feed = await session.get(Feed, item.feed_id)
        if feed is None or feed.content_kind != "article":
            await complete_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=item_id,
            )
            await session.commit()
            return "skipped_non_article"

        existing_shadow = (
            await session.execute(
                sa.select(ItemEnrichment.id).where(
                    ItemEnrichment.trial_id == trial_id,
                    ItemEnrichment.item_id == item_id,
                )
            )
        ).scalar_one_or_none()
        if existing_shadow is not None:
            await complete_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=item_id,
            )
            await session.commit()
            return "skipped_duplicate"

        baseline = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id,
                    ItemEnrichment.is_current.is_(True),
                    ItemEnrichment.trial_id.is_(None),
                )
            )
        ).scalar_one_or_none()
        active_prompts = await load_active_prompt_state(session)
        active_feed_notes = await load_active_feed_instruction_texts(session, feed.id)
        expected_feed_hash = compute_feed_instructions_hash(
            feed.curation_instructions or "", active_feed_notes
        )

        if baseline is None or not baseline_matches_trial_and_prompts(
            baseline,
            trial=trial,
            active_prompts=active_prompts,
            expected_feed_instructions_hash=expected_feed_hash,
            env_num_ctx=cfg.llm_num_ctx,
            catalog=catalog,
        ):
            await complete_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=item_id,
            )
            await session.commit()
            return "skipped_input_drift"

        # Research sources parity (ME-02)
        research_sources: list[EvalResearchSource] = []
        if baseline.research_context is not None:
            rs_rows = (
                (
                    await session.execute(
                        sa.select(ResearchSource)
                        .where(
                            ResearchSource.item_id == item_id,
                            ResearchSource.entry_id.is_(None),
                            ResearchSource.fetch_status == "ok",
                            ResearchSource.created_at <= baseline.created_at,
                        )
                        .order_by(ResearchSource.created_at.asc(), ResearchSource.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            for rs in rs_rows:
                if rs.extracted_excerpt and rs.extracted_excerpt.strip():
                    research_sources.append(
                        EvalResearchSource(
                            source_url=rs.source_url,
                            source_type=rs.source_type,
                            title=rs.title,
                            page_count=rs.page_count,
                            excerpt=rs.extracted_excerpt,
                        )
                    )

        cal_inputs = await _load_calibration_inputs_by_item_ids(
            session,
            item_ids_raw=list(baseline.calibration_example_item_ids or []),
            target_feed_id=feed.id,
        )

        # Capture detached snapshot values before closing read transaction (C1)
        baseline_id = baseline.id
        candidate_model = trial.candidate_model
        candidate_num_ctx = trial.candidate_num_ctx
        case_snap = SimpleNamespace(
            feed_title=feed.title,
            title=item.title,
            author=item.author,
            raw_url=item.raw_url,
            published_at=item.published_at,
            extraction_status=item.extraction_status,
            extracted_text=item.extracted_text,
            raw_summary=item.raw_summary,
            research_sources=research_sources,
        )
        feed_curation_instructions = feed.curation_instructions or ""
        await session.rollback()

    # Phase 2: Candidate LLM call (no DB tx open, Y-10 overflow recovery)
    server_n_ctx = getattr(llm_adapter, "server_n_ctx", None)
    eff_cand_cfg = resolve_effective_llm_config(
        SimpleNamespace(llm_chat_model=candidate_model, llm_num_ctx=candidate_num_ctx),
        cfg,
        catalog=catalog,
        server_n_ctx=server_n_ctx if isinstance(server_n_ctx, int) else None,
    )
    built, call_res = await _call_adapter_with_overflow_recovery(
        llm_adapter,
        case=case_snap,  # type: ignore[arg-type]
        model_name=candidate_model,
        system_template=active_prompts.system_template,
        user_template=active_prompts.user_template,
        interest_profile_markdown=active_prompts.interest_profile_markdown,
        feed_curation_instructions=feed_curation_instructions,
        active_feed_notes=active_feed_notes,
        calibration_items=cal_inputs,
        max_output_tokens=cfg.llm_max_output_tokens,
        effective_num_ctx=candidate_num_ctx,
        thinking_mode=eff_cand_cfg.thinking_mode,
    )

    if before_post_io_hook is not None:
        await before_post_io_hook()

    duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))

    # Phase 3: Post-I/O re-check & isolated write (lock order: items -> trials -> jobs, C1/C10)
    async with session_factory() as session:
        locked_item = (
            await session.execute(
                sa.select(Item).where(Item.id == item_id).with_for_update(read=True)
            )
        ).scalar_one_or_none()
        locked_trial = (
            await session.execute(
                sa.select(ModelAbTrial).where(ModelAbTrial.id == trial_id).with_for_update()
            )
        ).scalar_one_or_none()
        cur_baseline = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.id == baseline_id,
                    ItemEnrichment.is_current.is_(True),
                    ItemEnrichment.trial_id.is_(None),
                )
            )
        ).scalar_one_or_none()

        if (
            locked_item is None
            or locked_trial is None
            or locked_trial.status != "active"
            or cur_baseline is None
        ):
            await complete_job(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=item_id if locked_item is not None else None,
                model_name=candidate_model,
            )
            await session.commit()
            return "skipped_post_io_drift"

        # Lease-fenced completion FIRST check via complete_job (C3); discard write on lease loss
        completed = await complete_job(
            session,
            job_id=job.id,
            job_type=job.job_type,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            duration_ms=duration_ms,
            metric_status="ok",
            feed_id=job.feed_id,
            item_id=item_id,
            model_name=candidate_model,
            prompt_config_id=active_prompts.system_prompt_id,
            user_prompt_config_id=active_prompts.user_prompt_id,
            interest_profile_version=active_prompts.interest_profile_version,
            prompt_truncated=built.prompt_truncated,
            llm_prompt_ms=call_res.metrics.prompt_eval_ms,
            llm_gen_ms=call_res.metrics.generation_ms,
            prompt_tokens=call_res.metrics.prompt_tokens,
            completion_tokens=call_res.metrics.completion_tokens,
        )
        if not completed:
            await session.rollback()
            return "lease_lost"

        out = call_res.output
        metrics = call_res.metrics
        db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

        # Idempotent ORM insert routed via sync_log._entity_requires_sync
        # (trial_id != None => 0 sync_changes)
        shadow_row = ItemEnrichment(
            id=uuid.uuid4(),
            item_id=item_id,
            is_current=False,
            status="completed",
            prompt_config_id=active_prompts.system_prompt_id,
            user_prompt_config_id=active_prompts.user_prompt_id,
            interest_profile_version=active_prompts.interest_profile_version,
            model_name=candidate_model,
            num_ctx=candidate_num_ctx,
            tldr=out.tldr,
            takeaways=list(out.takeaways),
            depth_type=out.depth_type,
            relevance_tier=out.relevance_tier,
            relevance_rationale=out.relevance_rationale,
            research_context=out.research_context,
            feed_instructions_hash=built.feed_instructions_hash,
            calibration_examples_hash=built.calibration_examples_hash,
            calibration_example_item_ids=list(built.calibration_example_item_ids),
            prompt_truncated=built.prompt_truncated,
            prompt_eval_ms=metrics.prompt_eval_ms,
            generation_ms=metrics.generation_ms,
            latency_ms=metrics.total_latency_ms or duration_ms,
            prompt_tokens=metrics.prompt_tokens,
            completion_tokens=metrics.completion_tokens,
            parse_retries=metrics.parse_retries,
            error_message=None,
            trial_id=trial_id,
            baseline_enrichment_id=baseline_id,
            created_at=db_now,
        )
        try:
            async with session.begin_nested():
                session.add(shadow_row)
                await session.flush()
        except IntegrityError as exc:
            # EV-13: Only swallow duplicate shadow unique-index collisions; re-raise CHECK/FK errors
            orig = getattr(exc, "orig", None)
            pgcode = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
            diag = getattr(orig, "diag", None)
            cname = getattr(diag, "constraint_name", None)
            if pgcode == "23505" or cname == "uq_item_enrichments_trial_item":
                logger.debug(
                    "shadow_enrichment_duplicate_ignored",
                    extra={"trial_id": str(trial_id), "item_id": str(item_id)},
                )
            else:
                logger.warning(
                    "shadow_enrichment_integrity_error",
                    extra={"trial_id": str(trial_id), "item_id": str(item_id), "pgcode": pgcode},
                )
                raise
        if locked_trial.consecutive_failures != 0:
            locked_trial.consecutive_failures = 0
            locked_trial.updated_at = db_now
        await session.commit()
    return "completed"


async def _record_candidate_shadow_failure(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job: Job,
    worker_id: str,
    claimed_attempt: int,
    error_message: str,
    duration_ms: int,
    queue_wait_ms: int,
    settings: Settings,
) -> bool:
    """Increment trial consecutive_failures, auto-pause at 5, and fail job attempt (ME-06, L10)."""
    redacted = redact_secret(error_message, settings.llm_api_key)[:500]
    raw_trial_id = (job.payload or {}).get("trial_id")
    trial_id: uuid.UUID | None = None
    if raw_trial_id:
        with contextlib.suppress(ValueError):
            trial_id = uuid.UUID(str(raw_trial_id))

    auto_paused = False
    async with session_factory() as session:
        if trial_id is not None:
            trial = (
                await session.execute(
                    sa.select(ModelAbTrial).where(ModelAbTrial.id == trial_id).with_for_update()
                )
            ).scalar_one_or_none()
            if trial is not None and trial.status == "active":
                db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
                trial.consecutive_failures = int(trial.consecutive_failures) + 1
                trial.updated_at = db_now
                if trial.consecutive_failures >= MAX_SHADOW_CONSECUTIVE_FAILURES:
                    trial.status = "paused"
                    trial.pause_reason = (
                        f"auto_paused_candidate_failures ({trial.consecutive_failures}): "
                        f"{redacted[:240]}"
                    )
                    auto_paused = True
                    await session.execute(
                        sa.delete(Job).where(
                            Job.job_type == SHADOW_ENRICH_JOB_TYPE,
                            Job.status == "queued",
                            Job.dedupe_key.like(f"shadow:{trial.id}:%"),
                        )
                    )
        await fail_job_with_payload(
            session,
            job_id=job.id,
            job_type=job.job_type,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            max_attempts=job.max_attempts,
            error=redacted,
            queue_wait_ms=queue_wait_ms,
            duration_ms=duration_ms,
            feed_id=job.feed_id,
            item_id=job.item_id,
        )
        await session.commit()
    return auto_paused


async def execute_shadow_enrich_job_with_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    settings: Settings | None = None,
    active_prod_model: str | None = None,
    heartbeat_interval: float = 30.0,
    lease_seconds: int = DEFAULT_LLM_LEASE_SECONDS,
) -> str:
    """Execute shadow_enrich_item with ME-06 / ME-06-F1 failure isolation (prod breaker safe)."""
    cfg = settings or get_settings()
    claimed_attempt = job.attempts
    started_mono = time.monotonic()
    queue_wait_ms = compute_queue_wait_ms(job)
    hb_stop = asyncio.Event()

    async def _heartbeat_loop() -> None:
        while not hb_stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(hb_stop.wait(), timeout=heartbeat_interval)
            if hb_stop.is_set():
                break
            try:
                async with session_factory() as hb_session:
                    await heartbeat_job(
                        hb_session,
                        job_id=job.id,
                        worker_id=worker_id,
                        claimed_attempt=claimed_attempt,
                        lease_seconds=lease_seconds,
                    )
                    await hb_session.commit()
            except Exception:  # noqa: BLE001
                logger.debug("shadow_enrich_heartbeat_failed", exc_info=True)

    hb_task = asyncio.create_task(_heartbeat_loop())
    try:
        return await run_shadow_enrich_item(
            session_factory,
            llm_adapter,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            settings=cfg,
        )
    except (LLMUnavailableError, LLMUnconfiguredError, LLMAuthError) as exc:
        duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))
        probe_model = (active_prod_model or "").strip() or cfg.llm_chat_model
        health = await llm_adapter.check_llm_health(force=True, model=probe_model)
        if health.status in ("unreachable", "unconfigured"):
            # Runtime-wide outage (ME-06-F1): bounded release without touching trial failure count
            outage_releases = int((job.payload or {}).get("outage_releases") or 0) + 1
            redacted = redact_secret(str(exc), cfg.llm_api_key)[:500]
            async with session_factory() as session:
                if outage_releases <= MAX_SHADOW_OUTAGE_RELEASES:
                    await release_job_without_attempt(
                        session,
                        job_id=job.id,
                        worker_id=worker_id,
                        claimed_attempt=claimed_attempt,
                        run_after_delay_seconds=SHADOW_OUTAGE_RETRY_DELAY_SECONDS,
                        error=redacted,
                        payload_merge={"outage_releases": outage_releases},
                    )
                    await session.commit()
                    return "outage_released"

                await fail_job_with_payload(
                    session,
                    job_id=job.id,
                    job_type=job.job_type,
                    worker_id=worker_id,
                    claimed_attempt=claimed_attempt,
                    max_attempts=job.max_attempts,
                    error=(
                        f"Runtime outage release cap ({MAX_SHADOW_OUTAGE_RELEASES}) "
                        f"exceeded: {redacted}"
                    ),
                    queue_wait_ms=queue_wait_ms,
                    duration_ms=duration_ms,
                    feed_id=job.feed_id,
                    item_id=job.item_id,
                )
                await session.commit()
            return "outage_failed"

        # Runtime is healthy -> candidate model hung/timed out (ME-06-F1)
        paused = await _record_candidate_shadow_failure(
            session_factory,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            error_message=f"Candidate timeout/error while runtime healthy: {exc}",
            duration_ms=duration_ms,
            queue_wait_ms=queue_wait_ms,
            settings=cfg,
        )
        return "candidate_auto_paused" if paused else "candidate_failed"
    except (
        LLMModelNotFoundError,
        LLMClientError,
        LLMConfigOverflowError,
        LLMContextLengthError,
        LLMContextTruncatedError,
        LLMResponseTooLargeError,
        EnrichmentParseError,
    ) as exc:
        duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))
        paused = await _record_candidate_shadow_failure(
            session_factory,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            error_message=f"{type(exc).__name__}: {exc}",
            duration_ms=duration_ms,
            queue_wait_ms=queue_wait_ms,
            settings=cfg,
        )
        return "candidate_auto_paused" if paused else "candidate_failed"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        # EV-06: Unexpected errors count as candidate failures so items cannot loop indefinitely
        duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))
        logger.exception("shadow_enrich_unexpected_error", extra={"job_id": str(job.id)})
        paused = await _record_candidate_shadow_failure(
            session_factory,
            job=job,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            error_message=f"Unexpected {type(exc).__name__}: {exc}",
            duration_ms=duration_ms,
            queue_wait_ms=queue_wait_ms,
            settings=cfg,
        )
        return "candidate_auto_paused" if paused else "candidate_failed"
    finally:
        hb_stop.set()
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hb_task
