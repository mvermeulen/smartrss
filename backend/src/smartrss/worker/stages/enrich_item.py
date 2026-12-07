"""Structured LLM enrichment worker stage, dead-letter hook, and upgrade backfill (§6.4, §6.5)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.config import Settings, get_settings
from smartrss.db.models import (
    AppSettings,
    Cluster,
    Feed,
    InterestProfile,
    Item,
    ItemEnrichment,
    ItemTag,
    ItemTranscript,
    Job,
    PromptConfig,
    ResearchSource,
    StageMetric,
    Tag,
)
from smartrss.db.sync_log import SyncEvent, execute_synced, sync_log
from smartrss.domain.clustering import (
    ENRICHED_STATUSES,
    MAX_INHERIT_DEFERRALS,
    has_distinct_commentary,
    is_dedupable_canonical_url,
)
from smartrss.domain.digest import (
    DIGEST_COVERAGE_REFRESH_DELAYS_HOURS,
    DigestEntryDraft,
    DigestSourceContext,
    TranscriptDigestSource,
    bound_digest_entries_serialized,
    build_digest_entries_fts_text,
    carry_forward_entry_research,
    extract_digest_entries,
)
from smartrss.domain.feedback import select_calibration_examples
from smartrss.domain.fts_text import strip_html_to_plain_text
from smartrss.domain.llm_catalog import ThinkingMode
from smartrss.domain.llm_config import EffectiveLLMConfig, resolve_effective_llm_config
from smartrss.domain.research import (
    compute_research_sources_fingerprint,
    should_auto_research_async,
)
from smartrss.feedback.service import (
    load_active_feed_instruction_texts,
    load_calibration_candidates,
)
from smartrss.jobs.queue import (
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    complete_job_with_payload,
    defer_job_for_inheritance,
    enqueue_job,
    release_job_without_attempt,
)
from smartrss.llm.adapter import (
    EnrichmentCallResult,
    EnrichmentParseError,
    LLMAdapter,
    LLMCallMetrics,
    LLMConfigOverflowError,
    LLMContextLengthError,
    LLMContextTruncatedError,
)
from smartrss.llm.prompts import (
    MIN_ARTICLE_CONTENT_TOKENS,
    MIN_RESEARCH_FALLBACK_TOKENS,
    SUMMARY_FALLBACK_MAX_TOKENS,
    BuiltEnrichmentPrompt,
    CalibrationExamplePromptInput,
    DigestEntryPromptInput,
    PromptConfigOverflowError,
    ResearchSourcePromptInput,
    build_digest_entries_prompt,
    build_enrichment_prompt,
    compute_context_scaled_budgets,
    compute_feed_instructions_hash,
    compute_overflow_retry_article_budget,
    compute_overflow_retry_research_budget,
)
from smartrss.llm.schema import DigestEntryScoreItem, NormalizedTag
from smartrss.search.fts import load_research_source_titles_batch, rebuild_item_search_vector
from smartrss.worker.stages.cluster_item import recompute_cluster_metadata
from smartrss.worker.stages.enrich_digest_entry import compute_digest_coverage_matches

logger = logging.getLogger(__name__)

BACKFILL_CHUNK_SIZE = 500
DIGEST_LLM_BATCH_SIZE = 12


def _hash_extracted_html(extracted_html: str | None, extraction_status: str) -> str | None:
    if extraction_status != "ok" or not extracted_html:
        return None
    return hashlib.sha256(extracted_html.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class _DigestBatchTelemetry:
    """Summed metrics for digest per-entry scoring written to separate stage_metrics (HD-11)."""

    model_name: str
    calls: int = 0
    duration_ms: int = 0
    prompt_eval_ms: int = 0
    generation_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    has_prompt_ms: bool = False
    has_gen_ms: bool = False
    has_prompt_tok: bool = False
    has_comp_tok: bool = False

    def add(self, m: LLMCallMetrics) -> None:
        self.calls += 1
        self.duration_ms += max(0, m.total_latency_ms)
        if m.prompt_eval_ms is not None:
            self.prompt_eval_ms += m.prompt_eval_ms
            self.has_prompt_ms = True
        if m.generation_ms is not None:
            self.generation_ms += m.generation_ms
            self.has_gen_ms = True
        if m.prompt_tokens is not None:
            self.prompt_tokens += m.prompt_tokens
            self.has_prompt_tok = True
        if m.completion_tokens is not None:
            self.completion_tokens += m.completion_tokens
            self.has_comp_tok = True


async def _score_digest_batch_recursive(
    llm_adapter: LLMAdapter,
    drafts: list[DigestEntryDraft],
    *,
    digest_title: str,
    feed_title: str,
    feed_instructions: str,
    active_feed_notes: list[str],
    profile_md: str,
    content_kind: Literal["digest", "podcast"],
    effective_model: str,
    effective_num_ctx: int,
    thinking_mode: ThinkingMode | None = None,
    max_output_tokens: int,
    telemetry: _DigestBatchTelemetry,
    source_excerpt_max_chars: int = 320,
    allow_parse_split: bool = True,
    max_parse_retries: int = 2,
) -> dict[str, DigestEntryScoreItem]:
    """Score editorial digest drafts with parse-split & Y-10 overflow halving (1h §5.1)."""
    if not drafts:
        return {}

    prompt_inputs: list[DigestEntryPromptInput] = []
    batch_id_to_entry_id: dict[str, str] = {}
    for idx, d in enumerate(drafts):
        bid = f"E{idx}"
        batch_id_to_entry_id[bid] = d.entry_id
        prompt_inputs.append(
            DigestEntryPromptInput(
                batch_id=bid,
                section=d.section,
                headline=d.headline,
                source_excerpt=d.source_excerpt,
                domains=tuple(lk.domain for lk in d.links),
                transcript_window=d.transcript_window,
            )
        )

    eff_max_out = min(max(max_output_tokens, 2048), max(256, effective_num_ctx // 2))
    try:
        built = build_digest_entries_prompt(
            entries=prompt_inputs,
            digest_title=digest_title,
            feed_title=feed_title,
            feed_curation_instructions=feed_instructions,
            interest_profile_markdown=profile_md,
            active_feed_notes=active_feed_notes,
            content_kind=content_kind,
            source_excerpt_max_chars=source_excerpt_max_chars,
            effective_num_ctx=effective_num_ctx,
            max_output_tokens=eff_max_out,
        )
    except PromptConfigOverflowError as exc:
        raise LLMConfigOverflowError(str(exc)) from exc

    try:
        res = await llm_adapter.score_digest_entries(
            built.messages,
            expected_ids=built.expected_ids,
            model=effective_model,
            num_ctx=effective_num_ctx,
            thinking_mode=thinking_mode,
            max_output_tokens=eff_max_out,
            max_parse_retries=max_parse_retries,
            estimated_prompt_tokens=built.estimated_prompt_tokens,
            estimated_system_tokens=built.estimated_system_tokens,
        )
        telemetry.add(res.metrics)
        return {batch_id_to_entry_id[item.id]: item for item in res.output.entries}
    except EnrichmentParseError:
        if allow_parse_split and len(drafts) >= 2:
            mid = len(drafts) // 2
            left = await _score_digest_batch_recursive(
                llm_adapter,
                drafts[:mid],
                digest_title=digest_title,
                feed_title=feed_title,
                feed_instructions=feed_instructions,
                active_feed_notes=active_feed_notes,
                profile_md=profile_md,
                content_kind=content_kind,
                effective_model=effective_model,
                effective_num_ctx=effective_num_ctx,
                thinking_mode=thinking_mode,
                max_output_tokens=max_output_tokens,
                telemetry=telemetry,
                source_excerpt_max_chars=source_excerpt_max_chars,
                allow_parse_split=False,
                max_parse_retries=1,
            )
            right = await _score_digest_batch_recursive(
                llm_adapter,
                drafts[mid:],
                digest_title=digest_title,
                feed_title=feed_title,
                feed_instructions=feed_instructions,
                active_feed_notes=active_feed_notes,
                profile_md=profile_md,
                content_kind=content_kind,
                effective_model=effective_model,
                effective_num_ctx=effective_num_ctx,
                thinking_mode=thinking_mode,
                max_output_tokens=max_output_tokens,
                telemetry=telemetry,
                source_excerpt_max_chars=source_excerpt_max_chars,
                allow_parse_split=False,
                max_parse_retries=1,
            )
            return {**left, **right}
        raise
    except (LLMContextLengthError, LLMContextTruncatedError) as exc:
        logger.warning(
            "llm_prompt_token_estimate_drift",
            extra={
                "stage": "enrich_digest_entries",
                "batch_size": len(drafts),
                "source_excerpt_max_chars": source_excerpt_max_chars,
                "estimated_prompt_tokens": built.estimated_prompt_tokens,
                "actual_prompt_tokens": exc.actual_prompt_tokens,
            },
        )
        if len(drafts) >= 2:
            mid = len(drafts) // 2
            left = await _score_digest_batch_recursive(
                llm_adapter,
                drafts[:mid],
                digest_title=digest_title,
                feed_title=feed_title,
                feed_instructions=feed_instructions,
                active_feed_notes=active_feed_notes,
                profile_md=profile_md,
                content_kind=content_kind,
                effective_model=effective_model,
                effective_num_ctx=effective_num_ctx,
                thinking_mode=thinking_mode,
                max_output_tokens=max_output_tokens,
                telemetry=telemetry,
                source_excerpt_max_chars=source_excerpt_max_chars,
                allow_parse_split=allow_parse_split,
                max_parse_retries=max_parse_retries,
            )
            right = await _score_digest_batch_recursive(
                llm_adapter,
                drafts[mid:],
                digest_title=digest_title,
                feed_title=feed_title,
                feed_instructions=feed_instructions,
                active_feed_notes=active_feed_notes,
                profile_md=profile_md,
                content_kind=content_kind,
                effective_model=effective_model,
                effective_num_ctx=effective_num_ctx,
                thinking_mode=thinking_mode,
                max_output_tokens=max_output_tokens,
                telemetry=telemetry,
                source_excerpt_max_chars=source_excerpt_max_chars,
                allow_parse_split=allow_parse_split,
                max_parse_retries=max_parse_retries,
            )
            return {**left, **right}
        if source_excerpt_max_chars > 120:
            next_excerpt = 120
        elif source_excerpt_max_chars > 0:
            next_excerpt = 0
        else:
            raise LLMConfigOverflowError(
                f"Single headline-only digest entry overflows context: {exc}"
            ) from exc
        return await _score_digest_batch_recursive(
            llm_adapter,
            drafts,
            digest_title=digest_title,
            feed_title=feed_title,
            feed_instructions=feed_instructions,
            active_feed_notes=active_feed_notes,
            profile_md=profile_md,
            content_kind=content_kind,
            effective_model=effective_model,
            effective_num_ctx=effective_num_ctx,
            thinking_mode=thinking_mode,
            max_output_tokens=max_output_tokens,
            telemetry=telemetry,
            source_excerpt_max_chars=next_excerpt,
            allow_parse_split=allow_parse_split,
            max_parse_retries=max_parse_retries,
        )


@dataclass(frozen=True, slots=True)
class EnrichInputFingerprint:
    """Snapshot of enrichment inputs before LLM I/O for stale-read detection (C1, W-02, 1g, 1h)."""

    entry_hash: str | None
    content_hash: str | None
    extraction_status: str
    feed_instructions_hash: str | None
    interest_profile_version: int | None
    system_prompt_id: uuid.UUID
    user_prompt_id: uuid.UUID
    research_sources_fingerprint: str = ""
    feed_content_kind: str = "article"
    extracted_html_hash: str | None = None
    page_paywall_detected: bool = False


@dataclass(frozen=True, slots=True)
class EnrichContextMetadata:
    """Provenance metadata resolved during Step 2 read so error paths can log accurate metrics."""

    model_name: str | None = None
    num_ctx: int | None = None
    prompt_config_id: uuid.UUID | None = None
    user_prompt_config_id: uuid.UUID | None = None
    interest_profile_version: int | None = None
    prompt_truncated: bool = False


@dataclass(frozen=True, slots=True)
class EnrichItemOutcome:
    """Result of executing a single enrich_item job atomically."""

    metric_status: str  # "ok" | "skipped" | "released" | "deferred"
    completed_atomically: bool = True
    lease_lost: bool = False
    llm_latency_ms: int = 0
    rerun_enqueued: bool = False
    inherited: bool = False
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


async def _copy_item_tags_from_primary(
    session: AsyncSession,
    *,
    source_item_id: uuid.UUID,
    target_item_id: uuid.UUID,
) -> list[str]:
    """Replace target_item_id's item_tags with a copy of source_item_id's tags."""
    await execute_synced(
        session,
        sa.delete(ItemTag).where(ItemTag.item_id == target_item_id),
        lambda _res: [SyncEvent("item", target_item_id, "upsert")],
    )
    rows = (
        await session.execute(
            sa.select(Tag.id, Tag.slug)
            .join(ItemTag, ItemTag.tag_id == Tag.id)
            .where(ItemTag.item_id == source_item_id)
            .order_by(Tag.slug.asc())
        )
    ).all()
    slugs: list[str] = []
    for tag_id, slug in rows:
        session.add(ItemTag(item_id=target_item_id, tag_id=tag_id))
        slugs.append(slug)
    return slugs


async def _find_inheritance_primary(
    session: AsyncSession,
    *,
    item_row: Item,
) -> tuple[uuid.UUID, bool] | None:
    """Find best exact-URL peer in the same cluster eligible for lazy inheritance (§5.3, J-01).

    Returns (primary_item_id, primary_has_completed_enrichment) or None.
    """
    if item_row.cluster_id is None or not is_dedupable_canonical_url(item_row.canonical_url):
        return None

    rows = (
        await session.execute(
            sa.select(
                Item,
                ItemEnrichment.status.label("enr_status"),
                ItemEnrichment.inherited_from_item_id.label("inherited_from"),
            )
            .outerjoin(
                ItemEnrichment,
                sa.and_(
                    ItemEnrichment.item_id == Item.id,
                    ItemEnrichment.is_current.is_(True),
                ),
            )
            .where(
                Item.cluster_id == item_row.cluster_id,
                Item.id != item_row.id,
                Item.feed_id != item_row.feed_id,
                Item.canonical_url == item_row.canonical_url,
            )
            .order_by(
                sa.case((ItemEnrichment.status == "completed", 1), else_=0).desc(),
                sa.case((ItemEnrichment.inherited_from_item_id.is_(None), 1), else_=0).desc(),
                Item.fetched_at.asc(),
                Item.id.asc(),
            )
        )
    ).all()

    for peer_item, enr_status, inherited_from in rows:
        if has_distinct_commentary(
            item_raw_summary=item_row.raw_summary,
            item_content_hash=item_row.content_hash,
            primary_raw_summary=peer_item.raw_summary,
            primary_extracted_text=(
                peer_item.extracted_text if peer_item.extraction_status == "ok" else None
            ),
            primary_content_hash=peer_item.content_hash,
        ):
            continue

        # Ensure inheritance depth never exceeds 1 by resolving root primary in same cluster
        if inherited_from is not None and inherited_from != item_row.id:
            root_row = (
                await session.execute(
                    sa.select(Item, ItemEnrichment.status.label("enr_status"))
                    .outerjoin(
                        ItemEnrichment,
                        sa.and_(
                            ItemEnrichment.item_id == Item.id,
                            ItemEnrichment.is_current.is_(True),
                        ),
                    )
                    .where(Item.id == inherited_from, Item.cluster_id == item_row.cluster_id)
                )
            ).one_or_none()
            if root_row is not None:
                root_item, root_status = root_row
                if root_status == "completed" or (root_item.fetched_at, root_item.id) < (
                    item_row.fetched_at,
                    item_row.id,
                ):
                    return root_item.id, root_status == "completed"
                continue

        # Prevent mutual deferral cycles: only defer for a strictly earlier (fetched_at, id) peer
        if enr_status == "completed" or (peer_item.fetched_at, peer_item.id) < (
            item_row.fetched_at,
            item_row.id,
        ):
            return peer_item.id, enr_status == "completed"

    return None


async def _try_lazy_inherit_enrichment(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job: Job,
    item_id: uuid.UUID,
    primary_id: uuid.UUID,
    worker_id: str,
    claimed_attempt: int,
    queue_wait_ms: int,
    started_monotonic: float,
    is_backfill: bool,
    cfg: Settings,
    on_before_lock_clusters: Callable[[], Awaitable[None]] | None = None,
    on_before_lock_jobs: Callable[[], Awaitable[None]] | None = None,
) -> EnrichItemOutcome | None:
    """Attempt atomic lazy inheritance from primary_id. Returns None to fall back to LLM."""
    duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
    async with session_factory() as session:
        # Step A1: Lock both items in strict id ASC order (C10)
        pair_ids = sorted({item_id, primary_id})
        locked_items = (
            (
                await session.execute(
                    sa.select(Item)
                    .where(Item.id.in_(pair_ids))
                    .order_by(Item.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        by_id = {it.id: it for it in locked_items}
        locked_b = by_id.get(item_id)
        locked_a = by_id.get(primary_id)

        # Re-verify under lock before taking cluster/job locks (J-01 #5)
        if (
            locked_b is None
            or locked_a is None
            or locked_b.cluster_id is None
            or locked_a.cluster_id != locked_b.cluster_id
        ):
            await session.rollback()
            return None

        primary_enr = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == primary_id,
                    ItemEnrichment.is_current.is_(True),
                    ItemEnrichment.status == "completed",
                )
            )
        ).scalar_one_or_none()
        if primary_enr is None:
            await session.rollback()
            return None

        # Q-2: Re-verify duplicate feed instructions hash matches primary under lock
        dup_feed = await session.get(Feed, locked_b.feed_id)
        dup_notes = await load_active_feed_instruction_texts(session, locked_b.feed_id)
        dup_feed_hash = compute_feed_instructions_hash(
            dup_feed.curation_instructions if dup_feed is not None else "",
            dup_notes,
        )
        if dup_feed_hash != primary_enr.feed_instructions_hash:
            await session.rollback()
            return None

        db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

        if on_before_lock_clusters is not None:
            await on_before_lock_clusters()

        # Step A2: Lock cluster BEFORE jobs (C10, J-10)
        locked_cluster = (
            await session.execute(
                sa.select(Cluster).where(Cluster.id == locked_b.cluster_id).with_for_update()
            )
        ).scalar_one_or_none()

        readiness_lag_ms: int | None = None
        if job.priority >= 50 and not is_backfill:
            prior_enriched = (
                await session.execute(
                    sa.select(ItemEnrichment.id)
                    .where(
                        ItemEnrichment.item_id == item_id,
                        ItemEnrichment.trial_id.is_(None),
                        ItemEnrichment.status.in_(ENRICHED_STATUSES),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if prior_enriched is None:
                readiness_lag_ms = max(
                    0, int((db_now - locked_b.fetched_at).total_seconds() * 1000)
                )

        if on_before_lock_jobs is not None:
            await on_before_lock_jobs()

        # Step B: Lease-fenced complete_job_with_payload
        completed, completed_payload = await complete_job_with_payload(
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
            run_id=job.run_id,
            model_name=primary_enr.model_name,
            prompt_config_id=primary_enr.prompt_config_id,
            user_prompt_config_id=primary_enr.user_prompt_config_id,
            interest_profile_version=primary_enr.interest_profile_version,
            prompt_truncated=primary_enr.prompt_truncated,
            readiness_lag_ms=readiness_lag_ms,
        )
        if not completed:
            await session.rollback()
            return EnrichItemOutcome(
                metric_status="ok",
                completed_atomically=True,
                lease_lost=True,
                llm_latency_ms=0,
                inherited=True,
            )

        # Step C: Persist inherited enrichment, copy tags, rebuild FTS, recompute cluster, sync_log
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
                status="inherited",
                inherited_from_item_id=primary_id,
                prompt_config_id=primary_enr.prompt_config_id,
                user_prompt_config_id=primary_enr.user_prompt_config_id,
                interest_profile_version=primary_enr.interest_profile_version,
                model_name=primary_enr.model_name,
                num_ctx=primary_enr.num_ctx,
                tldr=primary_enr.tldr,
                takeaways=list(primary_enr.takeaways) if primary_enr.takeaways else [],
                depth_type=primary_enr.depth_type,
                relevance_tier=primary_enr.relevance_tier,
                relevance_rationale=primary_enr.relevance_rationale,
                research_context=primary_enr.research_context,
                feed_instructions_hash=primary_enr.feed_instructions_hash,
                calibration_examples_hash=primary_enr.calibration_examples_hash,
                calibration_example_item_ids=list(primary_enr.calibration_example_item_ids or []),
                prompt_truncated=primary_enr.prompt_truncated,
                prompt_eval_ms=0,
                generation_ms=0,
                latency_ms=0,
                prompt_tokens=0,
                completion_tokens=0,
                parse_retries=0,
                error_message=None,
            )
        )
        copied_slugs = await _copy_item_tags_from_primary(
            session, source_item_id=primary_id, target_item_id=item_id
        )
        inh_titles_map = await load_research_source_titles_batch(
            session, [item_id], inherited_from_by_item={item_id: primary_id}
        )
        await rebuild_item_search_vector(
            session,
            item_id=item_id,
            title=locked_b.title,
            author=locked_b.author,
            raw_summary=locked_b.raw_summary,
            extracted_text=(
                locked_b.extracted_text if locked_b.extraction_status == "ok" else None
            ),
            tldr=primary_enr.tldr,
            takeaways=list(primary_enr.takeaways) if primary_enr.takeaways else (),
            tags=copied_slugs,
            research_context=primary_enr.research_context,
            research_source_titles=inh_titles_map.get(item_id, ()),
            fts_language=cfg.fts_language,
        )

        sync_events: list[SyncEvent] = [SyncEvent("item", item_id, "upsert")]
        if locked_cluster is not None:
            await session.flush()
            c_ev = await recompute_cluster_metadata(
                session, locked_cluster.id, db_now, cluster_row=locked_cluster
            )
            if c_ev is not None:
                sync_events.append(c_ev)

        rerun_enqueued = False
        if bool((completed_payload or {}).get("rerun_requested")):
            raw_rerun_prio = (completed_payload or {}).get("rerun_priority")
            rerun_prio = min(int(raw_rerun_prio), 50) if isinstance(raw_rerun_prio, int) else 10
            await enqueue_job(
                session,
                job_type="enrich_item",
                dedupe_key=f"item:{item_id}",
                feed_id=locked_b.feed_id,
                item_id=item_id,
                run_id=job.run_id,
                priority=rerun_prio,
                max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                payload={"is_backfill": False},
                bump_existing=True,
            )
            rerun_enqueued = True

        await sync_log.record(session, sync_events)
        await session.commit()

    return EnrichItemOutcome(
        metric_status="ok",
        completed_atomically=True,
        llm_latency_ms=0,
        rerun_enqueued=rerun_enqueued,
        inherited=True,
        context=EnrichContextMetadata(
            model_name=primary_enr.model_name,
            prompt_config_id=primary_enr.prompt_config_id,
            user_prompt_config_id=primary_enr.user_prompt_config_id,
            interest_profile_version=primary_enr.interest_profile_version,
            prompt_truncated=primary_enr.prompt_truncated,
        ),
    )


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
    on_before_lazy_inherit: Callable[[], Awaitable[None]] | None = None,
    on_before_commit_lock: Callable[[], Awaitable[None]] | None = None,
    on_before_lock_clusters: Callable[[], Awaitable[None]] | None = None,
    on_before_lock_jobs: Callable[[], Awaitable[None]] | None = None,
    embed_breaker_open: bool = False,
    effective_llm_config: EffectiveLLMConfig | None = None,
) -> EnrichItemOutcome:
    """Execute one enrich_item job with lazy inheritance, lock-free LLM I/O, and atomic write tx.

    Mandatory cross-stage lock order: items (id ASC) -> clusters (id ASC) -> jobs -> app_settings
    -> sync_state (C10, W-03, J-10).
    """
    cfg = settings or get_settings()
    assert job.item_id is not None
    item_id = job.item_id
    payload = job.payload or {}
    is_backfill = bool(payload.get("is_backfill", False))
    inherit_deferrals = int(payload.get("inherit_deferrals", 0) or 0)

    # Step 2: Short read transaction BEFORE LLM I/O (C1)
    async with session_factory() as session:
        item_feed = (
            await session.execute(
                sa.select(Item, Feed).join(Feed, Feed.id == Item.feed_id).where(Item.id == item_id)
            )
        ).one_or_none()
        sys_prompt, usr_prompt = await _load_active_prompts(session)
        profile = await _load_active_interest_profile(session)

        item_has_completed = False
        inherit_candidate: tuple[uuid.UUID, bool] | None = None
        primary_has_active_job = False
        ok_research_rows: list[ResearchSource] = []
        active_feed_notes: list[str] = []
        step2_feed_instructions_hash: str | None = None
        calibration_prompt_inputs: list[CalibrationExamplePromptInput] = []
        if item_feed is not None:
            cur_item_row, cur_feed_row = item_feed
            app_settings_row = await session.get(AppSettings, 1)
            active_feed_notes = await load_active_feed_instruction_texts(session, cur_feed_row.id)
            step2_feed_instructions_hash = compute_feed_instructions_hash(
                cur_feed_row.curation_instructions, active_feed_notes
            )
            ok_research_rows = list(
                (
                    await session.execute(
                        sa.select(ResearchSource)
                        .where(
                            ResearchSource.item_id == item_id,
                            ResearchSource.entry_id.is_(None),
                            ResearchSource.fetch_status == "ok",
                        )
                        .order_by(ResearchSource.created_at.asc(), ResearchSource.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            cur_status = (
                await session.execute(
                    sa.select(ItemEnrichment.status).where(
                        ItemEnrichment.item_id == item_id,
                        ItemEnrichment.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none()
            item_has_completed = cur_status == "completed"
            job_payload_dict = dict(job.payload) if isinstance(job.payload, dict) else {}
            skip_inherit_flag = bool(
                job_payload_dict.get("skip_inheritance") or job_payload_dict.get("force")
            )

            # Lazy exact-URL inheritance check (J-01, 1e §5.3, 1f F-05, 1g Q-2, 1h §5.1)
            # Digests and podcasts never inherit enrichment.
            if (
                job.priority != 10
                and cur_feed_row.content_kind == "article"
                and not skip_inherit_flag
                and not ok_research_rows
                and not item_has_completed
                and cur_feed_row.status == "active"
                and cur_item_row.state == "unread"
                and cur_item_row.cluster_id is not None
            ):
                inherit_candidate = await _find_inheritance_primary(session, item_row=cur_item_row)
                if inherit_candidate is not None:
                    primary_id, primary_completed = inherit_candidate
                    # Q-2: Require matching feed_instructions_hash before inheriting
                    primary_feed_hash: str | None = None
                    if primary_completed:
                        primary_feed_hash = (
                            await session.execute(
                                sa.select(ItemEnrichment.feed_instructions_hash).where(
                                    ItemEnrichment.item_id == primary_id,
                                    ItemEnrichment.is_current.is_(True),
                                    ItemEnrichment.status == "completed",
                                )
                            )
                        ).scalar_one_or_none()
                    else:
                        prim_feed_row = (
                            await session.execute(
                                sa.select(Feed)
                                .join(Item, Item.feed_id == Feed.id)
                                .where(Item.id == primary_id)
                            )
                        ).scalar_one_or_none()
                        if prim_feed_row is not None:
                            prim_notes = await load_active_feed_instruction_texts(
                                session, prim_feed_row.id
                            )
                            primary_feed_hash = compute_feed_instructions_hash(
                                prim_feed_row.curation_instructions, prim_notes
                            )
                    if step2_feed_instructions_hash != primary_feed_hash:
                        inherit_candidate = None

                if inherit_candidate is not None:
                    primary_id, primary_completed = inherit_candidate
                    dup_needs_research, _ = await should_auto_research_async(
                        item_raw_url=cur_item_row.raw_url,
                        item_canonical_url=cur_item_row.canonical_url,
                        extracted_links=list(cur_item_row.extracted_links or ()),
                        raw_summary=cur_item_row.raw_summary,
                        feed_status=cur_feed_row.status,
                        feed_research_policy=cur_feed_row.research_policy,
                        research_enabled=(
                            bool(app_settings_row.research_enabled)
                            if app_settings_row is not None
                            else True
                        ),
                        research_auto_heuristic_enabled=(
                            bool(app_settings_row.research_auto_heuristic_enabled)
                            if app_settings_row is not None
                            else False
                        ),
                        research_max_hops_cap=(
                            int(app_settings_row.research_max_hops_cap)
                            if app_settings_row is not None
                            else 1
                        ),
                    )
                    if dup_needs_research:
                        from smartrss.worker.stages.mini_research import (
                            primary_satisfies_duplicate_research_policy,
                        )

                        prim_ok, prim_active = await primary_satisfies_duplicate_research_policy(
                            session,
                            primary_item_id=primary_id,
                            duplicate_feed=cur_feed_row,
                        )
                        if primary_completed and not prim_ok and not prim_active:
                            # Primary's enrichment does not satisfy duplicate's feed policy (F-05)
                            inherit_candidate = None
                        elif not primary_completed and not prim_ok and not prim_active:
                            # Primary is not researching to satisfy duplicate's policy (F-05)
                            inherit_candidate = None
                        elif primary_completed and prim_active:
                            # Primary has mini_research in flight; defer rather than inherit stale
                            inherit_candidate = (primary_id, False)
                            primary_has_active_job = True

                    if inherit_candidate is not None and not inherit_candidate[1]:
                        active_id = (
                            await session.execute(
                                sa.select(Job.id)
                                .where(
                                    Job.job_type.in_(("mini_research", "enrich_item")),
                                    Job.dedupe_key == f"item:{primary_id}",
                                    Job.status.in_(("queued", "running")),
                                )
                                .limit(1)
                            )
                        ).scalar_one_or_none()
                        primary_has_active_job = active_id is not None

            # Capture calibration settings; candidates are loaded right before LLM prompt
            # assembly so fall-throughs from lazy inheritance still receive calibration (L-02).
            cal_enabled = (
                bool(app_settings_row.calibration_enabled) if app_settings_row is not None else True
            )
            cal_max = (
                int(app_settings_row.calibration_max_examples)
                if app_settings_row is not None
                else 6
            )
            clustering_enabled_snap = (
                bool(app_settings_row.clustering_enabled) if app_settings_row is not None else True
            )
            digest_coverage_thresholds_snap = (
                dict(app_settings_row.digest_coverage_model_thresholds or {})
                if app_settings_row is not None
                else {}
            )
            eff_llm_cfg = (
                effective_llm_config
                if effective_llm_config is not None
                else resolve_effective_llm_config(
                    app_settings_row,
                    cfg,
                    server_n_ctx=getattr(llm_adapter, "server_n_ctx", None),
                )
            )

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

    # Execute lazy exact-URL inheritance Cases 1 & 2 before any LLM I/O (J-01, §5.3)
    if inherit_candidate is not None:
        primary_id, primary_completed = inherit_candidate
        if primary_completed:
            if on_before_lazy_inherit is not None:
                await on_before_lazy_inherit()
            inherited_outcome = await _try_lazy_inherit_enrichment(
                session_factory,
                job=job,
                item_id=item_id,
                primary_id=primary_id,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                started_monotonic=started_monotonic,
                is_backfill=is_backfill,
                cfg=cfg,
                on_before_lock_clusters=on_before_lock_clusters,
                on_before_lock_jobs=on_before_lock_jobs,
            )
            if inherited_outcome is not None:
                return inherited_outcome
        elif primary_has_active_job and inherit_deferrals < MAX_INHERIT_DEFERRALS:
            async with session_factory() as session:
                deferred_ok = await defer_job_for_inheritance(
                    session,
                    job_id=job.id,
                    worker_id=worker_id,
                    claimed_attempt=claimed_attempt,
                    delay_seconds=60,
                )
                await session.commit()
            return EnrichItemOutcome(
                metric_status="deferred",
                completed_atomically=True,
                lease_lost=not deferred_ok,
            )

    # L-02: Load calibration examples on every path that actually reaches an LLM call
    # (including lazy-inheritance fall-throughs: unenriched primary, under-lock reject, defer cap).
    if cal_enabled and cal_max > 0:
        async with session_factory() as session:
            cal_pool = await load_calibration_candidates(
                session,
                target_item_id=item_id,
                target_feed_id=feed_row.id,
            )
        selected_cal = select_calibration_examples(
            cal_pool,
            target_feed_id=feed_row.id,
            target_item_id=item_id,
            max_examples=cal_max,
        )
        calibration_prompt_inputs = [
            CalibrationExamplePromptInput(
                item_id=str(c.item_id),
                feed_title=c.feed_title,
                item_title=c.item_title,
                is_same_feed=(c.feed_id == feed_row.id),
                feedback_type=c.feedback_type,
                reason_text=c.reason_text,
                snapshot_tier=c.snapshot_tier,
            )
            for c in selected_cal
        ]

    profile_version = profile.version if profile is not None else None
    profile_md = profile.profile_markdown if profile is not None else ""
    research_prompt_inputs: list[ResearchSourcePromptInput] = [
        ResearchSourcePromptInput(
            source_url=rs.source_url,
            source_type=rs.source_type,
            title=rs.title,
            page_count=rs.page_count,
            excerpt=rs.extracted_excerpt,
        )
        for rs in ok_research_rows
        if rs.extracted_excerpt and rs.extracted_excerpt.strip()
    ]
    step2_research_fp = compute_research_sources_fingerprint(
        [
            (rs.canonical_source_url, rs.fetch_status, rs.extracted_excerpt)
            for rs in ok_research_rows
        ]
    )
    step2_fingerprint = EnrichInputFingerprint(
        entry_hash=item_row.entry_hash,
        content_hash=item_row.content_hash,
        extraction_status=item_row.extraction_status,
        feed_instructions_hash=step2_feed_instructions_hash,
        interest_profile_version=profile_version,
        system_prompt_id=sys_prompt.id,
        user_prompt_id=usr_prompt.id,
        research_sources_fingerprint=step2_research_fp,
        feed_content_kind=feed_row.content_kind,
        extracted_html_hash=_hash_extracted_html(
            item_row.extracted_html, item_row.extraction_status
        ),
        page_paywall_detected=bool(item_row.page_paywall_detected),
    )

    # Step 3: Prompt assembly & lock-free LLM I/O with overflow recovery (Y-10, 1f F-07, 1k §8.2)
    effective_model = eff_llm_cfg.chat_model
    effective_num_ctx = eff_llm_cfg.num_ctx
    effective_thinking_mode = eff_llm_cfg.thinking_mode
    ctx_budgets = compute_context_scaled_budgets(
        effective_num_ctx,
        base_max_output_tokens=cfg.llm_max_output_tokens,
    )

    def _build_prompt(
        *,
        article_budget_override: int | None = None,
        research_budget_override: int | None = None,
        include_research_sources: bool = True,
        summary_only: bool = False,
        force_prompt_truncated: bool = False,
    ) -> BuiltEnrichmentPrompt:
        try:
            want_rc = include_research_sources and not summary_only and bool(research_prompt_inputs)
            eff_max_out = (
                max(cfg.llm_max_output_tokens, 1280)
                if want_rc and effective_num_ctx >= 4096
                else cfg.llm_max_output_tokens
            )
            return build_enrichment_prompt(
                system_template=sys_prompt.template_text,
                user_template=usr_prompt.template_text,
                feed_title=feed_row.title,
                feed_curation_instructions=feed_row.curation_instructions,
                active_feed_notes=active_feed_notes,
                calibration_example_items=calibration_prompt_inputs,
                interest_profile_markdown=profile_md,
                item_title=item_row.title,
                item_author=item_row.author,
                item_raw_url=item_row.raw_url,
                item_published_at=item_row.published_at,
                item_extraction_status=item_row.extraction_status,
                item_extracted_text=item_row.extracted_text,
                item_raw_summary=item_row.raw_summary,
                effective_num_ctx=effective_num_ctx,
                max_output_tokens=eff_max_out,
                article_budget_override=article_budget_override,
                research_sources=research_prompt_inputs,
                research_budget_override=research_budget_override,
                include_research_sources=include_research_sources,
                summary_only=summary_only,
                force_prompt_truncated=force_prompt_truncated,
            )
        except PromptConfigOverflowError as exc:
            raise LLMConfigOverflowError(str(exc)) from exc

    def _update_ctx(prompt_obj: BuiltEnrichmentPrompt) -> EnrichContextMetadata:
        meta = EnrichContextMetadata(
            model_name=effective_model,
            num_ctx=effective_num_ctx,
            prompt_config_id=sys_prompt.id,
            user_prompt_config_id=usr_prompt.id,
            interest_profile_version=profile_version,
            prompt_truncated=prompt_obj.prompt_truncated,
        )
        if context_holder is not None:
            context_holder.clear()
            context_holder.append(meta)
        return meta

    async def _call_enrich(prompt_obj: BuiltEnrichmentPrompt) -> EnrichmentCallResult:
        if prompt_obj.has_research_sources:
            return await llm_adapter.enrich(
                prompt_obj.messages,
                model=effective_model,
                num_ctx=effective_num_ctx,
                thinking_mode=effective_thinking_mode,
                estimated_prompt_tokens=prompt_obj.estimated_prompt_tokens,
                estimated_system_tokens=prompt_obj.estimated_system_tokens,
                include_research_context=True,
            )
        return await llm_adapter.enrich(
            prompt_obj.messages,
            model=effective_model,
            num_ctx=effective_num_ctx,
            thinking_mode=effective_thinking_mode,
            estimated_prompt_tokens=prompt_obj.estimated_prompt_tokens,
            estimated_system_tokens=prompt_obj.estimated_system_tokens,
        )

    built = _build_prompt()
    ctx_meta = _update_ctx(built)

    call_result: EnrichmentCallResult | None = None
    try:
        call_result = await _call_enrich(built)
    except (LLMContextLengthError, LLMContextTruncatedError) as overflow_exc:
        last_overflow: LLMContextLengthError | LLMContextTruncatedError = overflow_exc
        had_initial_research = built.has_research_sources
        retry_budget = compute_overflow_retry_article_budget(
            previous_article_budget=built.article_budget_tokens,
            previous_article_estimated_tokens=built.article_estimated_tokens,
            estimated_prompt_tokens=built.estimated_prompt_tokens,
            actual_prompt_tokens=last_overflow.actual_prompt_tokens,
            effective_num_ctx=effective_num_ctx,
            max_output_tokens=cfg.llm_max_output_tokens,
            context_limit_tokens=last_overflow.context_limit_tokens,
        )
        retry_research_budget = (
            compute_overflow_retry_research_budget(
                previous_research_budget=built.research_budget_tokens,
                previous_research_estimated_tokens=built.research_estimated_tokens,
                estimated_prompt_tokens=built.estimated_prompt_tokens,
                actual_prompt_tokens=last_overflow.actual_prompt_tokens,
                effective_num_ctx=effective_num_ctx,
                max_output_tokens=cfg.llm_max_output_tokens,
                context_limit_tokens=last_overflow.context_limit_tokens,
            )
            if had_initial_research
            else 0
        )
        logger.warning(
            "enrich_prompt_context_overflow_recovering",
            extra={
                "item_id": str(item_id),
                "estimated_prompt_tokens": built.estimated_prompt_tokens,
                "actual_prompt_tokens": last_overflow.actual_prompt_tokens,
                "previous_article_budget": built.article_budget_tokens,
                "retry_article_budget": retry_budget,
                "previous_research_budget": built.research_budget_tokens,
                "retry_research_budget": retry_research_budget,
            },
        )

        # 1. Shrunk article (+ shrunk research when >= MIN_RESEARCH_FALLBACK_TOKENS) retry (F-07)
        if retry_budget >= MIN_ARTICLE_CONTENT_TOKENS and built.article_estimated_tokens > 0:
            use_shrunk_research = (
                had_initial_research and retry_research_budget >= MIN_RESEARCH_FALLBACK_TOKENS
            )
            if not had_initial_research or use_shrunk_research:
                built = _build_prompt(
                    article_budget_override=retry_budget,
                    research_budget_override=retry_research_budget if use_shrunk_research else 0,
                    include_research_sources=use_shrunk_research,
                    force_prompt_truncated=True,
                )
                ctx_meta = _update_ctx(built)
                try:
                    call_result = await _call_enrich(built)
                except (LLMContextLengthError, LLMContextTruncatedError) as retry_exc:
                    last_overflow = retry_exc

        # 1b. Research-free retry (1f F-07: drop research excerpts BEFORE cutting to summary_only)
        if call_result is None and had_initial_research:
            rf_article_budget = max(MIN_ARTICLE_CONTENT_TOKENS, retry_budget)
            built = _build_prompt(
                article_budget_override=rf_article_budget,
                include_research_sources=False,
                force_prompt_truncated=True,
            )
            ctx_meta = _update_ctx(built)
            try:
                call_result = await _call_enrich(built)
            except (LLMContextLengthError, LLMContextTruncatedError) as rf_exc:
                last_overflow = rf_exc

        # 2. Summary-only fallback (title + metadata + stripped RSS summary, no research, Y-10)
        if call_result is None:
            used_extracted = item_row.extraction_status == "ok" and bool(
                item_row.extracted_text and item_row.extracted_text.strip()
            )
            summary_plain = strip_html_to_plain_text(item_row.raw_summary)
            if summary_plain:
                summary_cap = SUMMARY_FALLBACK_MAX_TOKENS
                if not used_extracted and built.article_estimated_tokens > 0:
                    summary_cap = min(
                        SUMMARY_FALLBACK_MAX_TOKENS,
                        max(0, min(retry_budget, built.article_estimated_tokens - 1)),
                    )
                if summary_cap >= 64:
                    built = _build_prompt(
                        summary_only=True,
                        article_budget_override=summary_cap,
                        include_research_sources=False,
                        force_prompt_truncated=True,
                    )
                    ctx_meta = _update_ctx(built)
                    try:
                        call_result = await _call_enrich(built)
                    except (LLMContextLengthError, LLMContextTruncatedError) as sum_exc:
                        last_overflow = sum_exc

        # 3. Metadata-only fallback when summary also overflowed or was absent (Y-10)
        if call_result is None and built.article_estimated_tokens > 0:
            built = _build_prompt(
                summary_only=True,
                article_budget_override=0,
                include_research_sources=False,
                force_prompt_truncated=True,
            )
            ctx_meta = _update_ctx(built)
            try:
                call_result = await _call_enrich(built)
            except (LLMContextLengthError, LLMContextTruncatedError) as meta_exc:
                last_overflow = meta_exc

        # 4. Overflow even with no article content -> fixed prompt sections exceed server context
        if call_result is None:
            raise LLMConfigOverflowError(
                "Fixed prompt sections overflow runtime context even without article content: "
                f"{last_overflow}"
            ) from last_overflow

    metrics: LLMCallMetrics = call_result.metrics
    output = call_result.output

    # Step 3b (1h §5.1): Digest/podcast deterministic entry extraction, batched scoring & coverage
    digest_entries_raw: list[dict[str, Any]] | None = None
    digest_teaser_kind: Literal["paid_paywall", "feed_teaser"] | None = None
    digest_telemetry: _DigestBatchTelemetry | None = None
    digest_editorial_count = 0

    if feed_row.content_kind in ("digest", "podcast"):
        digest_kind: Literal["digest", "podcast"] = (
            "podcast" if feed_row.content_kind == "podcast" else "digest"
        )
        # 1i §6.2 (ID-09): Always load current transcript & audio window settings when present
        cur_tr_segments: list[dict[str, Any]] | None = None
        tr_pad_s = 10
        tr_max_words = 900
        digest_tr_tiers = False
        async with session_factory() as tr_session:
            cur_tr_row = (
                await tr_session.execute(
                    sa.select(ItemTranscript.segments).where(
                        ItemTranscript.item_id == item_id,
                        ItemTranscript.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if isinstance(cur_tr_row, list) and cur_tr_row:
                cur_tr_segments = cur_tr_row
            tr_app_s = await tr_session.get(AppSettings, 1)
            if tr_app_s is not None:
                tr_pad_s = int(tr_app_s.audio_transcript_window_pad_seconds)
                tr_max_words = int(tr_app_s.audio_transcript_window_max_words)
                digest_tr_tiers = bool(tr_app_s.digest_transcript_tiers)

        source_ctx = DigestSourceContext(
            item_url=item_row.raw_url,
            content_kind=digest_kind,
            raw_summary=item_row.raw_summary,
            extracted_html=(
                item_row.extracted_html if item_row.extraction_status == "ok" else None
            ),
            extracted_links=(
                tuple(item_row.extracted_links or ()) if item_row.extraction_status == "ok" else ()
            ),
            page_paywall_detected=bool(item_row.page_paywall_detected),
            enclosure_url=item_row.enclosure_url,
            transcript_segments=cur_tr_segments,
            transcript_window_pad_seconds=tr_pad_s,
            transcript_window_max_words=tr_max_words,
        )
        extraction_res = await asyncio.to_thread(extract_digest_entries, source_ctx)
        digest_teaser_kind = extraction_res.teaser_kind
        drafts = extraction_res.entries

        # Apply TranscriptDigestSource when a current transcript exists (1i §6.1, ID-09)
        transcript_drafts_by_id: dict[str, DigestEntryDraft] = {}
        if cur_tr_segments and drafts:
            enriched_drafts = await asyncio.to_thread(
                TranscriptDigestSource().enrich_entry_text, list(drafts), source_ctx
            )
            transcript_drafts_by_id = {
                ed.entry_id: ed for ed in enriched_drafts if ed.transcript_window is not None
            }

        if not drafts:
            digest_entries_raw = []
        else:
            editorial_drafts = [d for d in drafts if not d.sponsored]
            digest_editorial_count = len(editorial_drafts)
            scores_by_entry_id: dict[str, DigestEntryScoreItem] = {}
            tr_scores_by_entry_id: dict[str, DigestEntryScoreItem] = {}

            if editorial_drafts:
                digest_telemetry = _DigestBatchTelemetry(model_name=effective_model)
                batch_sz = ctx_budgets.digest_batch_size
                tr_batch_sz = ctx_budgets.digest_transcript_batch_size
                digest_max_out = ctx_budgets.digest_max_output_tokens
                if transcript_drafts_by_id and digest_tr_tiers:
                    plain_ed = [
                        d for d in editorial_drafts if d.entry_id not in transcript_drafts_by_id
                    ]
                    tr_ed = [
                        transcript_drafts_by_id[d.entry_id]
                        for d in editorial_drafts
                        if d.entry_id in transcript_drafts_by_id
                    ]
                    for batch_start in range(0, len(plain_ed), batch_sz):
                        scores_by_entry_id.update(
                            await _score_digest_batch_recursive(
                                llm_adapter,
                                plain_ed[batch_start : batch_start + batch_sz],
                                digest_title=item_row.title,
                                feed_title=feed_row.title,
                                feed_instructions=feed_row.curation_instructions or "",
                                active_feed_notes=active_feed_notes,
                                profile_md=profile_md,
                                content_kind=digest_kind,
                                effective_model=effective_model,
                                effective_num_ctx=effective_num_ctx,
                                thinking_mode=effective_thinking_mode,
                                max_output_tokens=digest_max_out,
                                telemetry=digest_telemetry,
                            )
                        )
                    for batch_start in range(0, len(tr_ed), tr_batch_sz):
                        tr_scores_by_entry_id.update(
                            await _score_digest_batch_recursive(
                                llm_adapter,
                                tr_ed[batch_start : batch_start + tr_batch_sz],
                                digest_title=item_row.title,
                                feed_title=feed_row.title,
                                feed_instructions=feed_row.curation_instructions or "",
                                active_feed_notes=active_feed_notes,
                                profile_md=profile_md,
                                content_kind=digest_kind,
                                effective_model=effective_model,
                                effective_num_ctx=effective_num_ctx,
                                thinking_mode=effective_thinking_mode,
                                max_output_tokens=digest_max_out,
                                telemetry=digest_telemetry,
                            )
                        )
                else:
                    for batch_start in range(0, len(editorial_drafts), batch_sz):
                        batch_slice = editorial_drafts[batch_start : batch_start + batch_sz]
                        batch_scores = await _score_digest_batch_recursive(
                            llm_adapter,
                            batch_slice,
                            digest_title=item_row.title,
                            feed_title=feed_row.title,
                            feed_instructions=feed_row.curation_instructions or "",
                            active_feed_notes=active_feed_notes,
                            profile_md=profile_md,
                            content_kind=digest_kind,
                            effective_model=effective_model,
                            effective_num_ctx=effective_num_ctx,
                            thinking_mode=effective_thinking_mode,
                            max_output_tokens=digest_max_out,
                            telemetry=digest_telemetry,
                        )
                        scores_by_entry_id.update(batch_scores)
                    if transcript_drafts_by_id:
                        tr_ed = [
                            transcript_drafts_by_id[d.entry_id]
                            for d in editorial_drafts
                            if d.entry_id in transcript_drafts_by_id
                        ]
                        for batch_start in range(0, len(tr_ed), tr_batch_sz):
                            tr_scores_by_entry_id.update(
                                await _score_digest_batch_recursive(
                                    llm_adapter,
                                    tr_ed[batch_start : batch_start + tr_batch_sz],
                                    digest_title=item_row.title,
                                    feed_title=feed_row.title,
                                    feed_instructions=feed_row.curation_instructions or "",
                                    active_feed_notes=active_feed_notes,
                                    profile_md=profile_md,
                                    content_kind=digest_kind,
                                    effective_model=effective_model,
                                    effective_num_ctx=effective_num_ctx,
                                    thinking_mode=effective_thinking_mode,
                                    max_output_tokens=digest_max_out,
                                    telemetry=digest_telemetry,
                                )
                            )

            # Build canonical JSONB dicts (sponsored entries have null scoring fields)
            assembled_entries: list[dict[str, Any]] = []
            for d in drafts:
                tr_d = transcript_drafts_by_id.get(d.entry_id) if not d.sponsored else None
                tr_score = tr_scores_by_entry_id.get(d.entry_id) if not d.sponsored else None
                hl_score = scores_by_entry_id.get(d.entry_id) if not d.sponsored else None

                if tr_score is not None and tr_d is not None:
                    final_gist: str | None = tr_score.gist
                    final_text_source = "transcript"
                    final_gist_source: str | None = "transcript"
                    if digest_tr_tiers or hl_score is None:
                        final_tier: int | None = tr_score.tier
                        final_why: str | None = tr_score.why
                    else:
                        final_tier = hl_score.tier
                        final_why = hl_score.why
                elif hl_score is not None:
                    final_gist = hl_score.gist
                    final_tier = hl_score.tier
                    final_why = hl_score.why
                    final_text_source = d.text_source
                    final_gist_source = "llm_batch"
                else:
                    final_gist = None
                    final_tier = None
                    final_why = None
                    final_text_source = d.text_source
                    final_gist_source = None

                assembled_entries.append(
                    {
                        "entry_id": d.entry_id,
                        "ordinal": d.ordinal,
                        "section": d.section,
                        "headline": d.headline,
                        "source_excerpt": tr_d.source_excerpt
                        if tr_d is not None
                        else d.source_excerpt,
                        "gist": final_gist,
                        "relevance_tier": final_tier,
                        "relevance_rationale": final_why,
                        "links": [
                            {
                                "url": lk.url,
                                "canonical_url": lk.canonical_url,
                                "domain": lk.domain,
                                "anchor": lk.anchor,
                            }
                            for lk in d.links
                        ],
                        "timestamp": d.timestamp,
                        "timestamp_seconds": d.timestamp_seconds,
                        "sponsored": d.sponsored,
                        "text_source": final_text_source,
                        "gist_source": final_gist_source,
                        "research_context": None,
                        "also_in_feeds": [],
                    }
                )

            # Step 3c: "Also in Your Feeds" two-signal coverage matcher (FR-DIG-06, HD-07)
            editorial_dicts = [e for e in assembled_entries if not e["sponsored"]]
            if editorial_dicts:
                matches_by_entry, _embed_skipped = await compute_digest_coverage_matches(
                    session_factory,
                    llm_adapter,
                    digest_feed_id=feed_row.id,
                    anchor_ts=item_row.published_at or item_row.fetched_at,
                    editorial_entries=editorial_dicts,
                    clustering_enabled=clustering_enabled_snap,
                    embed_model=cfg.llm_embed_model,
                    model_thresholds=digest_coverage_thresholds_snap,
                    embed_breaker_open=embed_breaker_open,
                )
                for entry_dict in assembled_entries:
                    if not entry_dict["sponsored"]:
                        entry_dict["also_in_feeds"] = matches_by_entry.get(
                            entry_dict["entry_id"], []
                        )

            digest_entries_raw = assembled_entries

    if on_before_commit_lock is not None:
        await on_before_commit_lock()

    duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))

    # Step 4: Atomic lease-fenced write tx (items -> clusters -> jobs -> app_settings -> sync_state)
    rerun_enqueued = False
    async with session_factory() as session:
        # Discover existing inherited peers referencing item_id to lock all items in id ASC order
        inherited_peer_ids = list(
            (
                await session.execute(
                    sa.select(ItemEnrichment.item_id).where(
                        ItemEnrichment.inherited_from_item_id == item_id,
                        ItemEnrichment.is_current.is_(True),
                        ItemEnrichment.status == "inherited",
                    )
                )
            )
            .scalars()
            .all()
        )
        all_lock_item_ids = sorted({item_id, *inherited_peer_ids})

        # Step A1: Lock Items FIRST in strict id ASC order (C10, W-03)
        locked_item_rows = (
            (
                await session.execute(
                    sa.select(Item)
                    .where(Item.id.in_(all_lock_item_ids))
                    .order_by(Item.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        locked_items_by_id = {it.id: it for it in locked_item_rows}
        locked_item = locked_items_by_id.get(item_id)

        db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

        if on_before_lock_clusters is not None:
            await on_before_lock_clusters()

        # Step A2: Lock Cluster BEFORE jobs (C10, J-10)
        locked_cluster: Cluster | None = None
        if locked_item is not None and locked_item.cluster_id is not None:
            locked_cluster = (
                await session.execute(
                    sa.select(Cluster).where(Cluster.id == locked_item.cluster_id).with_for_update()
                )
            ).scalar_one_or_none()

        readiness_lag_ms: int | None = None
        if locked_item is not None and job.priority >= 50 and not is_backfill:
            prior_enriched = (
                await session.execute(
                    sa.select(ItemEnrichment.id)
                    .where(
                        ItemEnrichment.item_id == item_id,
                        ItemEnrichment.trial_id.is_(None),
                        ItemEnrichment.status.in_(ENRICHED_STATUSES),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if prior_enriched is None:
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

        # Step C: Persist enrichment, tags, FTS, refresh inherited peers, recompute cluster & sync
        # HD-02: Carry forward per-entry Dig Deeper research_context & podcast grounded gist
        # STRICTLY at commit time under Item FOR UPDATE so concurrent enrich_digest_entry commits
        # during the 20-55s LLM calls are never lost!
        final_digest_entries: list[dict[str, Any]] | None = None
        if digest_entries_raw is not None:
            prev_current_entries = (
                await session.execute(
                    sa.select(ItemEnrichment.digest_entries).where(
                        ItemEnrichment.item_id == item_id,
                        ItemEnrichment.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none()
            ok_entry_ids = set(
                (
                    await session.execute(
                        sa.select(ResearchSource.entry_id)
                        .where(
                            ResearchSource.item_id == item_id,
                            ResearchSource.entry_id.is_not(None),
                            ResearchSource.fetch_status == "ok",
                        )
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            carried = carry_forward_entry_research(
                digest_entries_raw,
                prev_entries=(
                    prev_current_entries if isinstance(prev_current_entries, list) else None
                ),
                ok_entry_ids={eid for eid in ok_entry_ids if isinstance(eid, str)},
            )
            final_digest_entries = bound_digest_entries_serialized(carried)

        await execute_synced(
            session,
            sa.update(ItemEnrichment)
            .where(ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True))
            .values(is_current=False),
            lambda _res: [SyncEvent("item", item_id, "upsert")],
        )
        saved_research_context = output.research_context if built.has_research_sources else None
        if built.has_research_sources and not (
            saved_research_context and saved_research_context.strip()
        ):
            # TR-03 diagnostic log when model omits research_context despite ok sources
            logger.info(
                "enrich_research_context_omitted",
                extra={
                    "item_id": str(item_id),
                    "feed_id": str(locked_item.feed_id),
                    "model_name": metrics.model_name,
                    "ok_source_count": len(research_prompt_inputs),
                    "source_types": [s.source_type for s in research_prompt_inputs],
                    "source_excerpt_chars": sum(len(s.excerpt) for s in research_prompt_inputs),
                    "prompt_truncated": built.prompt_truncated,
                    "fallback_mode": built.fallback_mode,
                },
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
                num_ctx=effective_num_ctx,
                tldr=output.tldr,
                takeaways=list(output.takeaways),
                depth_type=output.depth_type,
                relevance_tier=output.relevance_tier,
                relevance_rationale=output.relevance_rationale,
                research_context=saved_research_context,
                digest_entries=final_digest_entries,
                digest_teaser_kind=digest_teaser_kind,
                feed_instructions_hash=built.feed_instructions_hash,
                calibration_examples_hash=built.calibration_examples_hash,
                calibration_example_item_ids=list(built.calibration_example_item_ids),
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
        # HD-11: Record summed digest entry batch telemetry in its own stage_metrics row
        if digest_telemetry is not None and digest_telemetry.calls > 0:
            session.add(
                StageMetric(
                    run_id=job.run_id,
                    job_type="enrich_digest_entries",
                    feed_id=locked_item.feed_id,
                    item_id=item_id,
                    model_name=digest_telemetry.model_name,
                    prompt_config_id=sys_prompt.id,
                    user_prompt_config_id=usr_prompt.id,
                    interest_profile_version=profile_version,
                    prompt_truncated=False,
                    status="ok",
                    queue_wait_ms=0,
                    duration_ms=digest_telemetry.duration_ms,
                    llm_prompt_ms=(
                        digest_telemetry.prompt_eval_ms if digest_telemetry.has_prompt_ms else None
                    ),
                    llm_gen_ms=(
                        digest_telemetry.generation_ms if digest_telemetry.has_gen_ms else None
                    ),
                    prompt_tokens=(
                        digest_telemetry.prompt_tokens if digest_telemetry.has_prompt_tok else None
                    ),
                    completion_tokens=(
                        digest_telemetry.completion_tokens
                        if digest_telemetry.has_comp_tok
                        else None
                    ),
                )
            )
        saved_slugs = await _upsert_tags_and_replace_item_tags(
            session, item_id=item_id, tag_pairs=call_result.tags
        )
        own_titles_map = await load_research_source_titles_batch(session, [item_id])
        own_source_titles = own_titles_map.get(item_id, ())

        await rebuild_item_search_vector(
            session,
            item_id=item_id,
            title=locked_item.title,
            author=locked_item.author,
            raw_summary=locked_item.raw_summary,
            extracted_text=(
                locked_item.extracted_text if locked_item.extraction_status == "ok" else None
            ),
            tldr=output.tldr,
            takeaways=output.takeaways,
            tags=saved_slugs,
            research_context=saved_research_context,
            research_source_titles=own_source_titles,
            digest_entries_text=build_digest_entries_fts_text(final_digest_entries),
            fts_language=cfg.fts_language,
        )

        sync_events: list[SyncEvent] = [SyncEvent("item", item_id, "upsert")]

        # Refresh already-inherited peers still in the same cluster (1e §5.3, 1g Q-2)
        diverged_peer_jobs: list[tuple[uuid.UUID, uuid.UUID]] = []
        if locked_item.cluster_id is not None and inherited_peer_ids:
            for peer_id in sorted(set(inherited_peer_ids)):
                if peer_id == item_id:
                    continue
                peer_item = locked_items_by_id.get(peer_id)
                if peer_item is None or peer_item.cluster_id != locked_item.cluster_id:
                    continue
                still_inherited = (
                    await session.execute(
                        sa.select(ItemEnrichment.id).where(
                            ItemEnrichment.item_id == peer_id,
                            ItemEnrichment.is_current.is_(True),
                            ItemEnrichment.status == "inherited",
                            ItemEnrichment.inherited_from_item_id == item_id,
                        )
                    )
                ).scalar_one_or_none()
                if still_inherited is None:
                    continue

                # Q-2: Skip refreshing peer if its feed instructions diverged from primary
                peer_feed = await session.get(Feed, peer_item.feed_id)
                peer_notes = await load_active_feed_instruction_texts(session, peer_item.feed_id)
                peer_feed_hash = compute_feed_instructions_hash(
                    peer_feed.curation_instructions if peer_feed is not None else "",
                    peer_notes,
                )
                if peer_feed_hash != built.feed_instructions_hash:
                    if (
                        peer_item.state == "unread"
                        and peer_feed is not None
                        and peer_feed.status == "active"
                    ):
                        diverged_peer_jobs.append((peer_id, peer_item.feed_id))
                    continue

                def _peer_evt(_res: object, _pid: uuid.UUID = peer_id) -> list[SyncEvent]:
                    return [SyncEvent("item", _pid, "upsert")]

                await execute_synced(
                    session,
                    sa.update(ItemEnrichment)
                    .where(ItemEnrichment.item_id == peer_id, ItemEnrichment.is_current.is_(True))
                    .values(is_current=False),
                    _peer_evt,
                )
                session.add(
                    ItemEnrichment(
                        id=uuid.uuid4(),
                        item_id=peer_id,
                        is_current=True,
                        status="inherited",
                        inherited_from_item_id=item_id,
                        prompt_config_id=sys_prompt.id,
                        user_prompt_config_id=usr_prompt.id,
                        interest_profile_version=profile_version,
                        model_name=metrics.model_name,
                        num_ctx=effective_num_ctx,
                        tldr=output.tldr,
                        takeaways=list(output.takeaways),
                        depth_type=output.depth_type,
                        relevance_tier=output.relevance_tier,
                        relevance_rationale=output.relevance_rationale,
                        research_context=saved_research_context,
                        feed_instructions_hash=built.feed_instructions_hash,
                        calibration_examples_hash=built.calibration_examples_hash,
                        calibration_example_item_ids=list(built.calibration_example_item_ids),
                        prompt_truncated=built.prompt_truncated,
                        prompt_eval_ms=0,
                        generation_ms=0,
                        latency_ms=0,
                        prompt_tokens=0,
                        completion_tokens=0,
                        parse_retries=0,
                        error_message=None,
                    )
                )
                peer_slugs = await _upsert_tags_and_replace_item_tags(
                    session, item_id=peer_id, tag_pairs=call_result.tags
                )
                peer_titles_map = await load_research_source_titles_batch(
                    session, [peer_id], inherited_from_by_item={peer_id: item_id}
                )
                await rebuild_item_search_vector(
                    session,
                    item_id=peer_id,
                    title=peer_item.title,
                    author=peer_item.author,
                    raw_summary=peer_item.raw_summary,
                    extracted_text=(
                        peer_item.extracted_text if peer_item.extraction_status == "ok" else None
                    ),
                    tldr=output.tldr,
                    takeaways=output.takeaways,
                    tags=peer_slugs,
                    research_context=saved_research_context,
                    research_source_titles=peer_titles_map.get(peer_id, ()),
                    fts_language=cfg.fts_language,
                )
                sync_events.append(SyncEvent("item", peer_id, "upsert"))

        if locked_cluster is not None:
            await session.flush()
            cluster_ev = await recompute_cluster_metadata(
                session, locked_cluster.id, db_now, cluster_row=locked_cluster
            )
            if cluster_ev is not None:
                sync_events.append(cluster_ev)

        # Enqueue independent enrichment for any diverged inherited peers (jobs tier after clusters)
        for div_peer_id, div_feed_id in diverged_peer_jobs:
            await enqueue_job(
                session,
                job_type="enrich_item",
                dedupe_key=f"item:{div_peer_id}",
                feed_id=div_feed_id,
                item_id=div_peer_id,
                run_id=job.run_id,
                priority=90,
                max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                payload={"is_backfill": False, "skip_inheritance": True},
                bump_existing=False,
            )

        # Re-check input fingerprint & completed_payload.rerun_requested (W-02, C1, 1g §5.3)
        cur_feed = await session.get(Feed, locked_item.feed_id)
        cur_feed_notes = await load_active_feed_instruction_texts(session, locked_item.feed_id)
        cur_feed_instructions_hash = compute_feed_instructions_hash(
            cur_feed.curation_instructions if cur_feed is not None else "",
            cur_feed_notes,
        )
        cur_sys, cur_usr = await _load_active_prompts(session)
        cur_profile = await _load_active_interest_profile(session)
        cur_ok_res = (
            await session.execute(
                sa.select(
                    ResearchSource.canonical_source_url,
                    ResearchSource.fetch_status,
                    ResearchSource.extracted_excerpt,
                ).where(
                    ResearchSource.item_id == item_id,
                    ResearchSource.entry_id.is_(None),
                    ResearchSource.fetch_status == "ok",
                )
            )
        ).all()
        cur_research_fp = compute_research_sources_fingerprint(
            [(r.canonical_source_url, r.fetch_status, r.extracted_excerpt) for r in cur_ok_res]
        )
        cur_feed_kind = cur_feed.content_kind if cur_feed is not None else "article"
        cur_html_hash = _hash_extracted_html(
            locked_item.extracted_html, locked_item.extraction_status
        )
        fingerprint_changed = (
            locked_item.entry_hash != step2_fingerprint.entry_hash
            or locked_item.content_hash != step2_fingerprint.content_hash
            or locked_item.extraction_status != step2_fingerprint.extraction_status
            or cur_feed_instructions_hash != step2_fingerprint.feed_instructions_hash
            or (
                (cur_profile.version if cur_profile is not None else None)
                != step2_fingerprint.interest_profile_version
            )
            or (cur_sys is not None and cur_sys.id != step2_fingerprint.system_prompt_id)
            or (cur_usr is not None and cur_usr.id != step2_fingerprint.user_prompt_id)
            or cur_research_fp != step2_fingerprint.research_sources_fingerprint
            or cur_feed_kind != step2_fingerprint.feed_content_kind
            or cur_html_hash != step2_fingerprint.extracted_html_hash
            or bool(locked_item.page_paywall_detected) != step2_fingerprint.page_paywall_detected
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

        # HD-03 / Q-5: Schedule +12h & +48h embedding-only coverage refresh passes for recent
        # digests/podcasts that have >= 1 editorial entry (jobs lock tier, before sync_state).
        if (
            cur_feed_kind in ("digest", "podcast")
            and digest_editorial_count > 0
            and not rerun_enqueued
        ):
            anchor_ts = locked_item.published_at or locked_item.fetched_at
            if anchor_ts >= db_now - timedelta(hours=48):
                for pass_num, delay_hours in enumerate(
                    DIGEST_COVERAGE_REFRESH_DELAYS_HOURS, start=1
                ):
                    await enqueue_job(
                        session,
                        job_type="refresh_digest_coverage",
                        dedupe_key=f"item:{item_id}:pass:{pass_num}",
                        feed_id=locked_item.feed_id,
                        item_id=item_id,
                        run_id=job.run_id,
                        priority=80,
                        run_after=db_now + timedelta(hours=delay_hours),
                        max_attempts=2,
                        payload={"pass_number": pass_num},
                        bump_existing=False,
                    )

        # Clear worker-owned outage markers on success (internal columns, zero sync events)
        await execute_synced(
            session,
            sa.update(AppSettings)
            .where(AppSettings.id == 1, AppSettings.llm_unavailable_since.is_not(None))
            .values(llm_unavailable_since=None, llm_last_error=None),
            lambda _res: [],
        )

        # sync_state locked LAST (items -> clusters -> jobs -> app_settings -> sync_state; C10)
        await sync_log.record(session, sync_events)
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

        preserve_completed = current_row is not None and current_row.status in ENRICHED_STATUSES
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
                num_ctx=ctx.num_ctx,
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
                    sa.select(Item, Feed)
                    .join(Feed, Feed.id == Item.feed_id)
                    .where(*conds)
                    .order_by(Item.id.asc())
                    .limit(chunk_limit)
                )
            ).all()

            if not rows:
                break

            from smartrss.worker.stages.mini_research import chain_research_or_enrich

            app_settings = await session.get(AppSettings, 1)
            for item_row, feed_row in rows:
                eligible_count += 1
                _jtype, job_id = await chain_research_or_enrich(
                    session,
                    item=item_row,
                    feed=feed_row,
                    settings=app_settings,
                    priority=90,
                    is_backfill=True,
                    force_enrich=False,
                    bump_existing=False,
                    extra_enrich_payload={"source": "upgrade_backfill"},
                )
                if job_id is not None:
                    enqueued_count += 1
                else:
                    already_active_count += 1

            await session.commit()
            last_id = rows[-1][0].id

    return BackfillResult(
        eligible_count=eligible_count,
        enqueued_count=enqueued_count,
        already_active_count=already_active_count,
    )
