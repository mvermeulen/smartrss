"""Structured LLM enrichment worker stage, dead-letter hook, and upgrade backfill (§6.4, §6.5)."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.config import Settings, get_settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    InterestProfile,
    Item,
    ItemEnrichment,
    ItemTag,
    Job,
    PromptConfig,
    Tag,
)
from smartrss.db.sync_log import SyncEvent, execute_synced, sync_log
from smartrss.jobs.queue import (
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    complete_job_with_payload,
    enqueue_job,
    release_job_without_attempt,
)
from smartrss.llm.adapter import LLMAdapter, LLMCallMetrics, LLMConfigOverflowError
from smartrss.llm.prompts import PromptConfigOverflowError, build_enrichment_prompt
from smartrss.llm.schema import NormalizedTag
from smartrss.search.fts import rebuild_item_search_vector

logger = logging.getLogger(__name__)

BACKFILL_CHUNK_SIZE = 500


@dataclass(frozen=True, slots=True)
class EnrichInputFingerprint:
    """Snapshot of enrichment inputs taken before LLM I/O for stale-read detection (C1, W-02)."""

    entry_hash: str | None
    content_hash: str | None
    extraction_status: str
    feed_curation_instructions: str
    interest_profile_version: int | None
    system_prompt_id: uuid.UUID
    user_prompt_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class EnrichContextMetadata:
    """Provenance metadata resolved during Step 2 read so error paths can log accurate metrics."""

    model_name: str | None = None
    prompt_config_id: uuid.UUID | None = None
    user_prompt_config_id: uuid.UUID | None = None
    interest_profile_version: int | None = None
    prompt_truncated: bool = False


@dataclass(frozen=True, slots=True)
class EnrichItemOutcome:
    """Result of executing a single enrich_item job atomically."""

    metric_status: str  # "ok" | "skipped" | "released"
    completed_atomically: bool = True
    lease_lost: bool = False
    llm_latency_ms: int = 0
    rerun_enqueued: bool = False
    release_reason: str | None = None
    context: EnrichContextMetadata = EnrichContextMetadata()


@dataclass(frozen=True, slots=True)
class BackfillResult:
    """Summary returned by smartrss llm backfill (W-05, Q-5)."""

    eligible_count: int
    enqueued_count: int
    already_active_count: int


async def _load_active_prompts(
    session: AsyncSession,
) -> tuple[PromptConfig | None, PromptConfig | None]:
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
    by_name = {r.name: r for r in rows}
    return by_name.get("enrichment_system"), by_name.get("enrichment_user")


async def _load_active_interest_profile(session: AsyncSession) -> InterestProfile | None:
    return (
        await session.execute(sa.select(InterestProfile).where(InterestProfile.is_active.is_(True)))
    ).scalar_one_or_none()


async def _upsert_tags_and_replace_item_tags(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    tag_pairs: list[NormalizedTag],
) -> list[str]:
    """Upsert tags dictionary (ON CONFLICT DO NOTHING) and atomically replace item_tags."""
    await execute_synced(
        session,
        sa.delete(ItemTag).where(ItemTag.item_id == item_id),
        lambda _res: [SyncEvent("item", item_id, "upsert")],
    )
    if not tag_pairs:
        return []

    tag_values = [
        {"id": uuid.uuid4(), "slug": pair.slug, "display_name": pair.display_name}
        for pair in tag_pairs
    ]
    await session.execute(
        postgresql.insert(Tag).values(tag_values).on_conflict_do_nothing(index_elements=[Tag.slug])
    )
    slugs = [pair.slug for pair in tag_pairs]
    rows = (
        await session.execute(
            sa.select(Tag.id, Tag.slug).where(
                Tag.slug == sa.any_(sa.cast(slugs, sa.ARRAY(sa.Text())))
            )
        )
    ).all()
    id_by_slug = {slug: tid for tid, slug in rows}
    for slug in slugs:
        tid = id_by_slug.get(slug)
        if tid is not None:
            session.add(ItemTag(item_id=item_id, tag_id=tid))
    return slugs


async def run_enrich_item(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    claimed_attempt: int,
    queue_wait_ms: int,
    started_monotonic: float,
    settings: Settings | None = None,
    context_holder: list[EnrichContextMetadata] | None = None,
    on_before_lock_jobs: Callable[[], Awaitable[None]] | None = None,
) -> EnrichItemOutcome:
    """Execute one enrich_item job with short read, lock-free LLM I/O, and atomic write tx.

    Mandatory cross-stage lock order: items (FOR UPDATE) -> jobs -> sync_state (W-03, C10).
    """
    cfg = settings or get_settings()
    assert job.item_id is not None
    item_id = job.item_id
    is_backfill = bool((job.payload or {}).get("is_backfill", False))

    # Step 2: Short read transaction BEFORE LLM I/O (C1)
    async with session_factory() as session:
        item_feed = (
            await session.execute(
                sa.select(Item, Feed).join(Feed, Feed.id == Item.feed_id).where(Item.id == item_id)
            )
        ).one_or_none()
        sys_prompt, usr_prompt = await _load_active_prompts(session)
        profile = await _load_active_interest_profile(session)

    if item_feed is None:
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        async with session_factory() as session:
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=item_id,
                run_id=job.run_id,
            )
            await session.commit()
        return EnrichItemOutcome(
            metric_status="skipped",
            completed_atomically=True,
            lease_lost=not completed,
        )

    item_row, feed_row = item_feed

    # W-06: Missing seeded prompts -> release without consuming an attempt
    if sys_prompt is None or usr_prompt is None:
        async with session_factory() as session:
            await release_job_without_attempt(
                session,
                job_id=job.id,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                run_after_delay_seconds=30,
                error="prompts_not_seeded",
            )
            await session.commit()
        return EnrichItemOutcome(
            metric_status="released",
            completed_atomically=True,
            release_reason="prompts_not_seeded",
        )

    # Q-2, W-20: Background jobs skip non-active feeds (muted/unsubscribed) or non-unread items
    if job.priority >= 50 and (feed_row.status != "active" or item_row.state != "unread"):
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        async with session_factory() as session:
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=item_id,
                run_id=job.run_id,
            )
            await session.commit()
        return EnrichItemOutcome(
            metric_status="skipped",
            completed_atomically=True,
            lease_lost=not completed,
        )

    profile_version = profile.version if profile is not None else None
    profile_md = profile.profile_markdown if profile is not None else ""
    step2_fingerprint = EnrichInputFingerprint(
        entry_hash=item_row.entry_hash,
        content_hash=item_row.content_hash,
        extraction_status=item_row.extraction_status,
        feed_curation_instructions=feed_row.curation_instructions,
        interest_profile_version=profile_version,
        system_prompt_id=sys_prompt.id,
        user_prompt_id=usr_prompt.id,
    )

    # Step 3: Prompt assembly & lock-free LLM HTTP I/O
    try:
        built = build_enrichment_prompt(
            system_template=sys_prompt.template_text,
            user_template=usr_prompt.template_text,
            feed_title=feed_row.title,
            feed_curation_instructions=feed_row.curation_instructions,
            interest_profile_markdown=profile_md,
            item_title=item_row.title,
            item_author=item_row.author,
            item_raw_url=item_row.raw_url,
            item_published_at=item_row.published_at,
            item_extraction_status=item_row.extraction_status,
            item_extracted_text=item_row.extracted_text,
            item_raw_summary=item_row.raw_summary,
            effective_num_ctx=llm_adapter.effective_num_ctx,
            max_output_tokens=cfg.llm_max_output_tokens,
        )
    except PromptConfigOverflowError as exc:
        raise LLMConfigOverflowError(str(exc)) from exc
    effective_model = (
        (sys_prompt.model_override or "").strip()
        or (usr_prompt.model_override or "").strip()
        or cfg.llm_chat_model
    )
    ctx_meta = EnrichContextMetadata(
        model_name=effective_model,
        prompt_config_id=sys_prompt.id,
        user_prompt_config_id=usr_prompt.id,
        interest_profile_version=profile_version,
        prompt_truncated=built.prompt_truncated,
    )
    if context_holder is not None:
        context_holder.clear()
        context_holder.append(ctx_meta)

    call_result = await llm_adapter.enrich(
        built.messages,
        model=effective_model,
        estimated_prompt_tokens=built.estimated_prompt_tokens,
        estimated_system_tokens=built.estimated_system_tokens,
    )
    metrics: LLMCallMetrics = call_result.metrics
    output = call_result.output
    duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))

    # Step 4: Single atomic lease-fenced write transaction (items -> jobs -> sync_state; W-03)
    rerun_enqueued = False
    async with session_factory() as session:
        # Step A: Lock Item FIRST (W-03 / C10)
        locked_item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()

        db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        readiness_lag_ms: int | None = None
        if locked_item is not None and job.priority >= 50 and not is_backfill:
            prior_completed = (
                await session.execute(
                    sa.select(ItemEnrichment.id)
                    .where(
                        ItemEnrichment.item_id == item_id,
                        ItemEnrichment.status == "completed",
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if prior_completed is None:
                readiness_lag_ms = max(
                    0, int((db_now - locked_item.fetched_at).total_seconds() * 1000)
                )

        if on_before_lock_jobs is not None:
            await on_before_lock_jobs()

        # Step B: Lease-fenced complete_job SECOND (C3)
        completed, completed_payload = await complete_job_with_payload(
            session,
            job_id=job.id,
            job_type=job.job_type,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            duration_ms=duration_ms,
            metric_status="ok" if locked_item is not None else "skipped",
            feed_id=job.feed_id,
            item_id=item_id,
            run_id=job.run_id,
            model_name=metrics.model_name,
            prompt_config_id=sys_prompt.id,
            user_prompt_config_id=usr_prompt.id,
            interest_profile_version=profile_version,
            prompt_truncated=built.prompt_truncated,
            llm_prompt_ms=metrics.prompt_eval_ms,
            llm_gen_ms=metrics.generation_ms,
            prompt_tokens=metrics.prompt_tokens,
            completion_tokens=metrics.completion_tokens,
            readiness_lag_ms=readiness_lag_ms,
        )
        if not completed:
            await session.rollback()
            return EnrichItemOutcome(
                metric_status="ok",
                completed_atomically=True,
                lease_lost=True,
                llm_latency_ms=metrics.total_latency_ms,
                context=ctx_meta,
            )

        if locked_item is None:
            await session.commit()
            return EnrichItemOutcome(
                metric_status="skipped",
                completed_atomically=True,
                llm_latency_ms=metrics.total_latency_ms,
                context=ctx_meta,
            )

        # Step C: Persist enrichment, tags, FTS, stale-input rerun check, clear outage & sync_log
        await execute_synced(
            session,
            sa.update(ItemEnrichment)
            .where(ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True))
            .values(is_current=False),
            lambda _res: [SyncEvent("item", item_id, "upsert")],
        )
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=item_id,
                is_current=True,
                status="completed",
                prompt_config_id=sys_prompt.id,
                user_prompt_config_id=usr_prompt.id,
                interest_profile_version=profile_version,
                model_name=metrics.model_name,
                tldr=output.tldr,
                takeaways=list(output.takeaways),
                depth_type=output.depth_type,
                relevance_tier=output.relevance_tier,
                relevance_rationale=output.relevance_rationale,
                research_context=None,
                feed_instructions_hash=built.feed_instructions_hash,
                prompt_truncated=built.prompt_truncated,
                prompt_eval_ms=metrics.prompt_eval_ms,
                generation_ms=metrics.generation_ms,
                latency_ms=metrics.total_latency_ms,
                prompt_tokens=metrics.prompt_tokens,
                completion_tokens=metrics.completion_tokens,
                parse_retries=metrics.parse_retries,
                error_message=None,
            )
        )
        saved_slugs = await _upsert_tags_and_replace_item_tags(
            session, item_id=item_id, tag_pairs=call_result.tags
        )

        await rebuild_item_search_vector(
            session,
            item_id=item_id,
            title=locked_item.title,
            author=locked_item.author,
            raw_summary=locked_item.raw_summary,
            extracted_text=locked_item.extracted_text,
            tldr=output.tldr,
            takeaways=output.takeaways,
            tags=saved_slugs,
            fts_language=cfg.fts_language,
        )

        # Re-check input fingerprint & completed_payload.rerun_requested (W-02, C1)
        cur_feed = await session.get(Feed, locked_item.feed_id)
        cur_sys, cur_usr = await _load_active_prompts(session)
        cur_profile = await _load_active_interest_profile(session)
        fingerprint_changed = (
            locked_item.entry_hash != step2_fingerprint.entry_hash
            or locked_item.content_hash != step2_fingerprint.content_hash
            or locked_item.extraction_status != step2_fingerprint.extraction_status
            or (
                cur_feed is not None
                and cur_feed.curation_instructions != step2_fingerprint.feed_curation_instructions
            )
            or (
                (cur_profile.version if cur_profile is not None else None)
                != step2_fingerprint.interest_profile_version
            )
            or (cur_sys is not None and cur_sys.id != step2_fingerprint.system_prompt_id)
            or (cur_usr is not None and cur_usr.id != step2_fingerprint.user_prompt_id)
        )
        rerun_requested = bool((completed_payload or {}).get("rerun_requested"))
        if fingerprint_changed or rerun_requested:
            raw_rerun_prio = (completed_payload or {}).get("rerun_priority")
            rerun_prio = (
                min(int(raw_rerun_prio), 50)
                if isinstance(raw_rerun_prio, int)
                else (10 if rerun_requested else 50)
            )
            await enqueue_job(
                session,
                job_type="enrich_item",
                dedupe_key=f"item:{item_id}",
                feed_id=locked_item.feed_id,
                item_id=item_id,
                run_id=job.run_id,
                priority=rerun_prio,
                max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                payload={"is_backfill": False},
                bump_existing=True,
            )
            rerun_enqueued = True

        # Clear worker-owned outage markers on success (internal columns, zero sync events)
        await execute_synced(
            session,
            sa.update(AppSettings)
            .where(AppSettings.id == 1, AppSettings.llm_unavailable_since.is_not(None))
            .values(llm_unavailable_since=None, llm_last_error=None),
            lambda _res: [],
        )

        # sync_state locked LAST (items -> jobs -> app_settings -> sync_state; W-03)
        await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
        await session.commit()

    return EnrichItemOutcome(
        metric_status="ok",
        completed_atomically=True,
        llm_latency_ms=metrics.total_latency_ms,
        rerun_enqueued=rerun_enqueued,
        context=ctx_meta,
    )


async def mark_enrich_item_failed(
    session_factory: async_sessionmaker[AsyncSession],
    item_id: uuid.UUID,
    *,
    error_message: str,
    context: EnrichContextMetadata | None = None,
    parse_retries: int = 0,
    metrics: LLMCallMetrics | None = None,
) -> None:
    """Dead-letter hook preserving existing completed enrichment on failed re-enrich (Q-2, W-03)."""
    ctx = context or EnrichContextMetadata()
    async with session_factory() as session:
        # Lock order: items (FOR UPDATE) -> sync_state (W-03)
        locked_item = (
            await session.execute(sa.select(Item.id).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if locked_item is None:
            return

        current_row = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one_or_none()

        preserve_completed = current_row is not None and current_row.status == "completed"
        if not preserve_completed and current_row is not None:
            await execute_synced(
                session,
                sa.update(ItemEnrichment)
                .where(ItemEnrichment.id == current_row.id)
                .values(is_current=False),
                lambda _res: [SyncEvent("item", item_id, "upsert")],
            )

        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=item_id,
                is_current=not preserve_completed,
                status="failed",
                prompt_config_id=ctx.prompt_config_id,
                user_prompt_config_id=ctx.user_prompt_config_id,
                interest_profile_version=ctx.interest_profile_version,
                model_name=(metrics.model_name if metrics is not None else ctx.model_name),
                tldr=None,
                takeaways=[],
                depth_type=None,
                relevance_tier=None,
                relevance_rationale=None,
                research_context=None,
                feed_instructions_hash=None,
                prompt_truncated=ctx.prompt_truncated,
                prompt_eval_ms=(metrics.prompt_eval_ms if metrics is not None else None),
                generation_ms=(metrics.generation_ms if metrics is not None else None),
                latency_ms=(metrics.total_latency_ms if metrics is not None else None),
                prompt_tokens=(metrics.prompt_tokens if metrics is not None else None),
                completion_tokens=(metrics.completion_tokens if metrics is not None else None),
                parse_retries=parse_retries,
                error_message=error_message[:2000],
            )
        )
        await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
        await session.commit()


async def backfill_unenriched_items(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    state: str = "unread",
    since_days: int | None = None,
    limit: int | None = None,
) -> BackfillResult:
    """Idempotently enqueue priority-90 enrichment for unenriched items (W-05, Q-5)."""
    eligible_count = 0
    enqueued_count = 0
    already_active_count = 0
    last_id: uuid.UUID | None = None

    while True:
        remaining = (limit - eligible_count) if limit is not None else BACKFILL_CHUNK_SIZE
        if remaining <= 0:
            break
        chunk_limit = min(BACKFILL_CHUNK_SIZE, remaining)

        async with session_factory() as session:
            db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
            conds: list[Any] = [
                Feed.status == "active",
                Item.extraction_status != "pending",
                sa.not_(
                    sa.exists(
                        sa.select(sa.literal(1))
                        .select_from(ItemEnrichment)
                        .where(
                            ItemEnrichment.item_id == Item.id,
                            ItemEnrichment.is_current.is_(True),
                        )
                    )
                ),
            ]
            if state == "unread":
                conds.append(Item.state == "unread")
            else:
                conds.append(Item.state != "expired")
            if since_days is not None:
                conds.append(Item.fetched_at >= db_now - timedelta(days=since_days))
            if last_id is not None:
                conds.append(Item.id > last_id)

            rows = (
                await session.execute(
                    sa.select(Item.id, Item.feed_id)
                    .join(Feed, Feed.id == Item.feed_id)
                    .where(*conds)
                    .order_by(Item.id.asc())
                    .limit(chunk_limit)
                )
            ).all()

            if not rows:
                break

            for item_id, feed_id in rows:
                eligible_count += 1
                job_id = await enqueue_job(
                    session,
                    job_type="enrich_item",
                    dedupe_key=f"item:{item_id}",
                    feed_id=feed_id,
                    item_id=item_id,
                    priority=90,
                    max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                    payload={"is_backfill": True, "source": "upgrade_backfill"},
                    bump_existing=False,
                )
                if job_id is not None:
                    enqueued_count += 1
                else:
                    already_active_count += 1

            await session.commit()
            last_id = rows[-1][0]

    return BackfillResult(
        eligible_count=eligible_count,
        enqueued_count=enqueued_count,
        already_active_count=already_active_count,
    )
