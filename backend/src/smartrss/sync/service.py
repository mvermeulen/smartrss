"""Server synchronization service: bootstrap, pull coalescing, and single-tx push engine (§6)."""

from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal, cast

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.audio.transcript_store import load_current_transcript_summaries_batch
from smartrss.config import get_settings
from smartrss.db.models import (
    DEFAULT_AUDIO_POLICY,
    AppSettings,
    Category,
    Cluster,
    ClusterExclusion,
    Feed,
    FeedbackEvent,
    InterestProfile,
    Item,
    ItemEnrichment,
    ItemTag,
    ResearchSource,
    SyncChange,
    SyncMutation,
    SyncState,
    Tag,
)
from smartrss.db.sync_log import SyncEvent, execute_synced, sync_log
from smartrss.domain.audio import (
    AudioPolicyValidationError,
    validate_audio_language,
    validate_audio_mode,
    validate_keep_audio_days,
)
from smartrss.domain.clustering import ENRICHED_STATUSES
from smartrss.domain.digest import VALID_CONTENT_KINDS
from smartrss.domain.feedback import (
    MAX_ACTIVE_FEED_INSTRUCTIONS,
    FeedInstructionsBudgetExceededError,
    validate_feed_instructions_budget,
)
from smartrss.domain.sync_merge import (
    FEED_STATUS_RANK,
    MAX_RAW_SUMMARY_CHARS,
    ItemStarSnapshot,
    ItemStateSnapshot,
    apply_feed_status_transition,
    cap_raw_summary,
    clamp_client_timestamp,
    compute_payload_sha256,
    derive_lead_excerpt,
    merge_feed_field,
    merge_item_starred,
    merge_item_state,
    normalize_utc,
    parse_field_timestamp,
)
from smartrss.feedback.service import (
    build_item_feedback_snapshot_payload,
    load_active_feed_instruction_texts,
    load_active_feed_instructions,
    load_user_feedback_for_items,
    load_winning_vote_event_for_item,
    maybe_record_fetch_pdfs_audit,
    record_audio_policy_audit,
)
from smartrss.jobs.queue import enqueue_job
from smartrss.llm.schema import sanitize_error_summary
from smartrss.sync.schemas import (
    ActiveFeedInstructionDTO,
    DigestCoverageMatchDTO,
    DigestEntryDTO,
    DigestEntryLinkDTO,
    FeedInstructionAddMutation,
    FeedInstructionArchiveMutation,
    FeedSetFieldMutation,
    ItemEnrichmentDTO,
    ItemFeedbackMutation,
    ItemMarkBulkReadMutation,
    ItemSetStarredMutation,
    ItemSetStateMutation,
    ItemTranscriptSummaryDTO,
    ResearchSourceDTO,
    SplitClusterMutation,
    SyncAppSettingsDTO,
    SyncBootstrapResponse,
    SyncCategoryDTO,
    SyncChangeData,
    SyncClusterDTO,
    SyncFeedDTO,
    SyncInterestProfileDTO,
    SyncItemDTO,
    SyncMutationInput,
    SyncPullChange,
    SyncPullResponse,
    SyncPushFeedSnapshot,
    SyncPushItemSnapshot,
    SyncPushRequest,
    SyncPushResponse,
    SyncPushResult,
    UserFeedbackDTO,
)
from smartrss.worker.stages.cluster_item import recompute_cluster_metadata

HYDRATION_CHUNK_SIZE = 500
LOCK_CHUNK_SIZE = 2000
EXTRACTED_EXCERPT_SQL_SLICE = 8192
MAX_PUSH_RETRIES = 3
RETRY_BACKOFF_MIN_S = 0.02
RETRY_BACKOFF_MAX_S = 0.10


class PushTransientError(RuntimeError):
    """Raised when POST /api/v1/sync/push exhausts transient DB retry attempts (503)."""


def _item_hydration_columns() -> tuple[Any, ...]:
    return (
        Item.id,
        Item.feed_id,
        Item.cluster_id,
        Item.raw_url,
        Item.canonical_url,
        Item.title,
        Item.author,
        Item.published_at,
        Item.fetched_at,
        sa.func.left(Item.raw_summary, MAX_RAW_SUMMARY_CHARS + 1).label("raw_summary_slice"),
        sa.func.left(Item.extracted_text, EXTRACTED_EXCERPT_SQL_SLICE).label(
            "extracted_text_slice"
        ),
        Item.extraction_status,
        Item.enclosure_url,
        Item.enclosure_type,
        Item.transcript_status,
        Item.transcript_error,
        Item.state,
        Item.is_starred,
        Item.read_at,
        Item.starred_at,
        Item.expired_at,
        Item.unexpired_at,
        Item.read_state_updated_at,
        Item.starred_updated_at,
        Item.ingest_sync_seq,
        Item.updated_at,
    )


def _row_to_sync_item_dto(
    row: Any,
    *,
    enrichment: ItemEnrichmentDTO | None = None,
    tags: list[str] | None = None,
    research_sources: list[ResearchSourceDTO] | None = None,
    transcript: ItemTranscriptSummaryDTO | None = None,
    user_feedback: UserFeedbackDTO | None = None,
) -> SyncItemDTO:
    capped_summary, truncated = cap_raw_summary(row.raw_summary_slice)
    lead_excerpt = derive_lead_excerpt(
        extracted_text=row.extracted_text_slice if row.extraction_status == "ok" else None,
        raw_summary=row.raw_summary_slice,
    )
    return SyncItemDTO(
        id=row.id,
        feed_id=row.feed_id,
        cluster_id=row.cluster_id,
        raw_url=row.raw_url,
        canonical_url=row.canonical_url,
        title=row.title,
        author=row.author,
        published_at=row.published_at,
        fetched_at=row.fetched_at,
        raw_summary=capped_summary,
        summary_truncated=truncated,
        lead_excerpt=lead_excerpt,
        extraction_status=row.extraction_status,
        enclosure_url=getattr(row, "enclosure_url", None),
        enclosure_type=getattr(row, "enclosure_type", None),
        state=row.state,
        is_starred=row.is_starred,
        read_at=row.read_at,
        starred_at=row.starred_at,
        expired_at=row.expired_at,
        unexpired_at=row.unexpired_at,
        read_state_updated_at=row.read_state_updated_at,
        starred_updated_at=row.starred_updated_at,
        ingest_sync_seq=row.ingest_sync_seq,
        enrichment=enrichment,
        tags=list(tags) if tags is not None else [],
        research_sources=list(research_sources) if research_sources is not None else [],
        transcript=transcript,
        user_feedback=user_feedback,
        updated_at=row.updated_at,
    )


async def _hydrate_transcript_summaries(
    session: AsyncSession,
    rows: Sequence[Any],
) -> dict[uuid.UUID, ItemTranscriptSummaryDTO | None]:
    raw_map = await load_current_transcript_summaries_batch(
        session,
        [
            (
                r.id,
                getattr(r, "enclosure_url", None),
                str(getattr(r, "transcript_status", "none") or "none"),
                getattr(r, "transcript_error", None),
            )
            for r in rows
        ],
    )
    return {
        iid: ItemTranscriptSummaryDTO(**data) if data is not None else None
        for iid, data in raw_map.items()
    }


def _research_source_row_to_dto(row: Any) -> ResearchSourceDTO:
    """Convert a slim ResearchSource projection row to ResearchSourceDTO (omits excerpt)."""
    return ResearchSourceDTO(
        id=row.id,
        source_url=row.source_url,
        source_type=row.source_type,
        title=row.title,
        trigger_reason=row.trigger_reason,
        fetch_status=row.fetch_status,
        page_count=row.page_count,
        content_bytes=row.content_bytes,
        truncated=bool(row.truncated),
        error_message=(sanitize_error_summary(row.error_message) if row.error_message else None),
    )


def build_digest_entry_dtos_from_raw(
    raw_entries: list[dict[str, Any]] | None,
) -> list[DigestEntryDTO] | None:
    """Parse stored item_enrichments.digest_entries JSONB into typed DTOs (pre-hydration)."""
    if raw_entries is None:
        return None
    out: list[DigestEntryDTO] = []
    for idx, raw in enumerate(raw_entries):
        if not isinstance(raw, dict):
            continue
        entry_id = str(raw.get("entry_id") or "").strip()
        headline = str(raw.get("headline") or "").strip()
        if not entry_id or not headline:
            continue
        links_dtos: list[DigestEntryLinkDTO] = []
        for lk in raw.get("links") or ():
            if isinstance(lk, dict) and isinstance(lk.get("url"), str):
                links_dtos.append(
                    DigestEntryLinkDTO(
                        url=str(lk["url"]),
                        canonical_url=str(lk.get("canonical_url") or lk["url"]),
                        domain=str(lk.get("domain") or ""),
                        anchor=str(lk.get("anchor") or ""),
                    )
                )
        also_dtos: list[DigestCoverageMatchDTO] = []
        for m in raw.get("also_in_feeds") or ():
            if not isinstance(m, dict):
                continue
            try:
                m_item_id = uuid.UUID(str(m["item_id"]))
                m_feed_id = uuid.UUID(str(m["feed_id"]))
            except (KeyError, ValueError, TypeError):
                continue
            m_type = "exact_url" if m.get("match_type") == "exact_url" else "embedding"
            sim_val = m.get("similarity")
            also_dtos.append(
                DigestCoverageMatchDTO(
                    item_id=m_item_id,
                    feed_id=m_feed_id,
                    feed_title=str(m.get("feed_title") or ""),
                    item_title=str(m.get("item_title") or ""),
                    match_type=m_type,
                    similarity=float(sim_val) if isinstance(sim_val, (int, float)) else None,
                )
            )
        out.append(
            DigestEntryDTO(
                entry_id=entry_id,
                ordinal=int(raw.get("ordinal", idx)),
                section=raw.get("section") if isinstance(raw.get("section"), str) else None,
                headline=headline,
                source_excerpt=str(raw.get("source_excerpt") or ""),
                gist=raw.get("gist") if isinstance(raw.get("gist"), str) else None,
                relevance_tier=(
                    int(raw["relevance_tier"])
                    if isinstance(raw.get("relevance_tier"), int)
                    and not isinstance(raw.get("relevance_tier"), bool)
                    else None
                ),
                relevance_rationale=(
                    raw.get("relevance_rationale")
                    if isinstance(raw.get("relevance_rationale"), str)
                    else None
                ),
                links=links_dtos,
                timestamp=raw.get("timestamp") if isinstance(raw.get("timestamp"), str) else None,
                timestamp_seconds=(
                    int(raw["timestamp_seconds"])
                    if isinstance(raw.get("timestamp_seconds"), int)
                    and not isinstance(raw.get("timestamp_seconds"), bool)
                    else None
                ),
                sponsored=bool(raw.get("sponsored", False)),
                text_source=str(raw.get("text_source") or "feed_html"),
                gist_source=(
                    raw.get("gist_source") if isinstance(raw.get("gist_source"), str) else None
                ),
                research_context=(
                    raw.get("research_context")
                    if isinstance(raw.get("research_context"), str)
                    else None
                ),
                research_sources=[],
                also_in_feeds=also_dtos,
            )
        )
    return out


async def hydrate_digest_coverage_matches(
    session: AsyncSession,
    enrichments_by_item: dict[uuid.UUID, ItemEnrichmentDTO],
) -> None:
    """Batch-hydrate live feed_title & item_title onto DigestEntryDTO.also_in_feeds (HD-07).

    Drops any match whose target item was deleted or whose feed is now `unsubscribed`.
    """
    target_item_ids: set[uuid.UUID] = set()
    for enr in enrichments_by_item.values():
        if not enr.digest_entries:
            continue
        for entry in enr.digest_entries:
            for m in entry.also_in_feeds:
                target_item_ids.add(m.item_id)

    if not target_item_ids:
        return

    live_meta: dict[uuid.UUID, tuple[uuid.UUID, str, str]] = {}
    id_list = sorted(target_item_ids)
    for start in range(0, len(id_list), HYDRATION_CHUNK_SIZE):
        chunk = id_list[start : start + HYDRATION_CHUNK_SIZE]
        rows = (
            await session.execute(
                sa.select(
                    Item.id,
                    Item.feed_id,
                    Item.title.label("item_title"),
                    Feed.title.label("feed_title"),
                    Feed.status.label("feed_status"),
                )
                .join(Feed, Feed.id == Item.feed_id)
                .where(Item.id == sa.any_(sa.cast(chunk, sa.ARRAY(sa.UUID()))))
            )
        ).all()
        for row in rows:
            if row.feed_status != "unsubscribed":
                live_meta[row.id] = (
                    row.feed_id,
                    str(row.feed_title or ""),
                    str(row.item_title or ""),
                )

    for enr in enrichments_by_item.values():
        if not enr.digest_entries:
            continue
        for entry in enr.digest_entries:
            if not entry.also_in_feeds:
                continue
            hydrated: list[DigestCoverageMatchDTO] = []
            for m in entry.also_in_feeds:
                meta = live_meta.get(m.item_id)
                if meta is None:
                    continue
                live_feed_id, live_feed_title, live_item_title = meta
                hydrated.append(
                    DigestCoverageMatchDTO(
                        item_id=m.item_id,
                        feed_id=live_feed_id,
                        feed_title=live_feed_title,
                        item_title=live_item_title,
                        match_type=m.match_type,
                        similarity=m.similarity,
                    )
                )
            entry.also_in_feeds = hydrated


async def _fetch_own_research_sources_chunked(
    session: AsyncSession,
    item_ids: Sequence[uuid.UUID],
) -> tuple[
    dict[uuid.UUID, list[ResearchSourceDTO]], dict[tuple[uuid.UUID, str], list[ResearchSourceDTO]]
]:
    """Fetch slim ResearchSourceDTO lists partitioned by entry_id (HD-01, D3).

    Rows with `entry_id IS NULL` route to SyncItemDTO.research_sources;
    rows with `entry_id IS NOT NULL` route to DigestEntryDTO.research_sources.
    """
    by_item: dict[uuid.UUID, list[ResearchSourceDTO]] = {}
    by_entry: dict[tuple[uuid.UUID, str], list[ResearchSourceDTO]] = {}
    if not item_ids:
        return by_item, by_entry

    unique_ids = list(dict.fromkeys(item_ids))
    for start in range(0, len(unique_ids), HYDRATION_CHUNK_SIZE):
        chunk = unique_ids[start : start + HYDRATION_CHUNK_SIZE]
        rows = (
            await session.execute(
                sa.select(  # research_source_scope: partitioned
                    ResearchSource.id,
                    ResearchSource.item_id,
                    ResearchSource.entry_id,
                    ResearchSource.source_url,
                    ResearchSource.source_type,
                    ResearchSource.title,
                    ResearchSource.trigger_reason,
                    ResearchSource.fetch_status,
                    ResearchSource.page_count,
                    ResearchSource.content_bytes,
                    ResearchSource.truncated,
                    ResearchSource.error_message,
                )
                .where(ResearchSource.item_id == sa.any_(sa.cast(chunk, sa.ARRAY(sa.UUID()))))
                .order_by(
                    ResearchSource.hop_depth.asc(),
                    ResearchSource.created_at.asc(),
                    ResearchSource.id.asc(),
                )
            )
        ).all()
        for row in rows:
            dto = _research_source_row_to_dto(row)
            if row.entry_id is None:
                by_item.setdefault(row.item_id, []).append(dto)
            else:
                by_entry.setdefault((row.item_id, str(row.entry_id)), []).append(dto)
    return by_item, by_entry


async def load_research_sources_for_items(
    session: AsyncSession,
    item_ids: Sequence[uuid.UUID],
    *,
    enrichments_by_item: dict[uuid.UUID, ItemEnrichmentDTO] | None = None,
) -> dict[uuid.UUID, list[ResearchSourceDTO]]:
    """Batch-hydrate item/entry ResearchSourceDTO[] & live coverage titles (F-06, HD-01, HD-07)."""
    if not item_ids:
        return {}

    own_map, entry_map = await _fetch_own_research_sources_chunked(session, item_ids)
    if enrichments_by_item:
        # Hydrate per-entry research_sources strictly from entry_id IS NOT NULL rows (HD-01)
        for iid, enr in enrichments_by_item.items():
            if not enr.digest_entries:
                continue
            for entry in enr.digest_entries:
                entry.research_sources = list(entry_map.get((iid, entry.entry_id), []))
        # Hydrate live feed_title & item_title onto also_in_feeds[] (HD-07)
        await hydrate_digest_coverage_matches(session, enrichments_by_item)

    if not enrichments_by_item:
        return own_map

    # Identify inherited items with zero own item-level rows and resolve their primary sources
    inherited_target_by_item: dict[uuid.UUID, uuid.UUID] = {}
    missing_primary_ids: list[uuid.UUID] = []
    for iid in item_ids:
        if own_map.get(iid):
            continue
        item_enr = enrichments_by_item.get(iid)
        if (
            item_enr is not None
            and item_enr.status == "inherited"
            and item_enr.inherited_from_item_id is not None
        ):
            primary_id = item_enr.inherited_from_item_id
            inherited_target_by_item[iid] = primary_id
            if primary_id not in own_map:
                missing_primary_ids.append(primary_id)

    primary_extra_map: dict[uuid.UUID, list[ResearchSourceDTO]] = {}
    if missing_primary_ids:
        primary_extra_map, _ = await _fetch_own_research_sources_chunked(
            session, missing_primary_ids
        )

    result: dict[uuid.UUID, list[ResearchSourceDTO]] = {
        iid: list(srcs) for iid, srcs in own_map.items()
    }
    for iid, primary_id in inherited_target_by_item.items():
        primary_srcs = own_map.get(primary_id) or primary_extra_map.get(primary_id)
        if primary_srcs:
            result[iid] = list(primary_srcs)
    return result


async def _hydrate_items_enrichments_and_tags(
    session: AsyncSession,
    item_ids: Sequence[uuid.UUID],
) -> tuple[dict[uuid.UUID, ItemEnrichmentDTO], dict[uuid.UUID, list[str]]]:
    """Chunked 500-ID batch hydration of current enrichments & tags (D1, D5, L3, §7.1)."""
    enr_map: dict[uuid.UUID, ItemEnrichmentDTO] = {}
    tags_map: dict[uuid.UUID, list[str]] = {}
    if not item_ids:
        return enr_map, tags_map

    for start in range(0, len(item_ids), HYDRATION_CHUNK_SIZE):
        chunk = list(item_ids[start : start + HYDRATION_CHUNK_SIZE])
        enr_rows = (
            (
                await session.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == sa.any_(sa.cast(chunk, sa.ARRAY(sa.UUID()))),
                        ItemEnrichment.is_current.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        for enr in enr_rows:
            enr_map[enr.item_id] = ItemEnrichmentDTO(
                status=enr.status,
                inherited_from_item_id=enr.inherited_from_item_id,
                tldr=enr.tldr,
                takeaways=list(enr.takeaways or []),
                depth_type=enr.depth_type,
                relevance_tier=enr.relevance_tier,
                relevance_rationale=enr.relevance_rationale,
                research_context=enr.research_context,
                digest_entries=build_digest_entry_dtos_from_raw(enr.digest_entries),
                digest_teaser_kind=cast(
                    Literal["paid_paywall", "feed_teaser"] | None, enr.digest_teaser_kind
                ),
                model_name=enr.model_name,
                error_summary=(
                    sanitize_error_summary(enr.error_message) if enr.status == "failed" else None
                ),
                calibration_examples_count=len(enr.calibration_example_item_ids or []),
                created_at=enr.created_at,
            )

        tag_rows = (
            await session.execute(
                sa.select(ItemTag.item_id, Tag.slug)
                .join(Tag, Tag.id == ItemTag.tag_id)
                .where(ItemTag.item_id == sa.any_(sa.cast(chunk, sa.ARRAY(sa.UUID()))))
                .order_by(Tag.slug.asc())
            )
        ).all()
        for iid, slug in tag_rows:
            tags_map.setdefault(iid, []).append(slug)

    return enr_map, tags_map


def _feed_to_sync_dto(
    feed: Feed,
    *,
    active_feed_instructions: list[ActiveFeedInstructionDTO] | None = None,
) -> SyncFeedDTO:
    return SyncFeedDTO(
        id=feed.id,
        category_id=feed.category_id,
        feed_url=feed.feed_url,
        site_url=feed.site_url,
        title=feed.title,
        status=feed.status,
        health_state=feed.health_state,
        poll_interval_minutes=feed.poll_interval_minutes,
        consecutive_errors=feed.consecutive_errors,
        last_error=feed.last_error,
        expiration_days_override=feed.expiration_days_override,
        fetch_full_text=feed.fetch_full_text,
        content_kind=cast(Literal["article", "digest", "podcast"], feed.content_kind),
        suggested_content_kind=cast(
            Literal["digest", "podcast"] | None, feed.suggested_content_kind
        ),
        content_kind_suggestion_dismissed=bool(feed.content_kind_suggestion_dismissed),
        research_policy=dict(feed.research_policy or {}),
        curation_instructions=feed.curation_instructions,
        active_feed_instructions=list(active_feed_instructions or []),
        config_version=feed.config_version,
        field_updated_at=dict(feed.field_updated_at or {}),
        updated_at=feed.updated_at,
    )


async def _build_push_item_snapshot(
    session: AsyncSession,
    item: Item,
) -> SyncPushItemSnapshot:
    """Build slim push item snapshot ALWAYS hydrating authoritative user_feedback (1g §4.2)."""
    fb_map = await load_user_feedback_for_items(session, [item.id])
    snap = SyncPushItemSnapshot.model_validate(item)
    snap.user_feedback = fb_map.get(item.id)
    return snap


async def _build_push_feed_snapshot(
    session: AsyncSession,
    feed: Feed,
) -> SyncPushFeedSnapshot:
    """Build slim push feed snapshot ALWAYS hydrating authoritative active_feed_instructions (1g
    §4.2)."""
    instr_map = await load_active_feed_instructions(session, [feed.id])
    snap = SyncPushFeedSnapshot.model_validate(feed)
    snap.active_feed_instructions = list(instr_map.get(feed.id, []))
    return snap


async def load_sync_item_view(
    session: AsyncSession,
    item_id: uuid.UUID,
) -> SyncItemDTO | None:
    """Hydrate a single SyncItemDTO for GET /api/v1/items/{id}/sync-view (1h §8.2, HD-08)."""
    row = (
        await session.execute(sa.select(*_item_hydration_columns()).where(Item.id == item_id))
    ).one_or_none()
    if row is None:
        return None
    enr_map, tags_map = await _hydrate_items_enrichments_and_tags(session, [item_id])
    research_map = await load_research_sources_for_items(
        session, [item_id], enrichments_by_item=enr_map
    )
    feedback_map = await load_user_feedback_for_items(session, [item_id])
    tr_map = await _hydrate_transcript_summaries(session, [row])
    return _row_to_sync_item_dto(
        row,
        enrichment=enr_map.get(item_id),
        tags=tags_map.get(item_id),
        research_sources=research_map.get(item_id),
        transcript=tr_map.get(item_id),
        user_feedback=feedback_map.get(item_id),
    )


async def _begin_repeatable_read_ro(session: AsyncSession) -> None:
    """Start a fresh REPEATABLE READ READ ONLY transaction (clearing any prior auth read tx)."""
    if session.in_transaction():
        await session.rollback()
    await session.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))


async def sync_bootstrap(
    session: AsyncSession,
    *,
    cursor: uuid.UUID | None,
    limit: int,
) -> SyncBootstrapResponse:
    """Execute stateless keyset-paginated bootstrap pinned to Page 1's watermark (§6.2)."""
    await _begin_repeatable_read_ro(session)

    server_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    sync_state = (await session.execute(sa.select(SyncState).where(SyncState.id == 1))).scalar_one()

    working_set_filter = sa.or_(
        Item.state == "unread",
        Item.is_starred.is_(True),
        sa.and_(
            Item.state == "read",
            Item.read_at >= sa.func.now() - sa.text("INTERVAL '14 days'"),
        ),
    )
    item_stmt = sa.select(*_item_hydration_columns()).where(working_set_filter)
    if cursor is not None:
        item_stmt = item_stmt.where(Item.id > cursor)
    item_stmt = item_stmt.order_by(Item.id.asc()).limit(limit + 1)

    raw_items = (await session.execute(item_stmt)).all()
    has_more = len(raw_items) > limit
    page_items = raw_items[:limit]
    next_cursor = page_items[-1].id if has_more else None
    page_item_ids = [r.id for r in page_items]
    enr_map, tags_map = await _hydrate_items_enrichments_and_tags(session, page_item_ids)
    research_map = await load_research_sources_for_items(
        session, page_item_ids, enrichments_by_item=enr_map
    )
    feedback_map = await load_user_feedback_for_items(session, page_item_ids)
    tr_map = await _hydrate_transcript_summaries(session, page_items)
    item_dtos = [
        _row_to_sync_item_dto(
            r,
            enrichment=enr_map.get(r.id),
            tags=tags_map.get(r.id),
            research_sources=research_map.get(r.id),
            transcript=tr_map.get(r.id),
            user_feedback=feedback_map.get(r.id),
        )
        for r in page_items
    ]

    if cursor is not None:
        return SyncBootstrapResponse(
            instance_epoch=sync_state.instance_epoch,
            server_now=server_now,
            watermark=None,
            categories=None,
            feeds=None,
            clusters=None,
            interest_profile=None,
            app_settings=None,
            items=item_dtos,
            next_cursor=next_cursor,
            has_more=has_more,
        )

    cat_rows = (
        (
            await session.execute(
                sa.select(Category)
                .where(Category.deleted_at.is_(None))
                .order_by(Category.sort_order.asc(), Category.id.asc())
            )
        )
        .scalars()
        .all()
    )
    feed_rows = (await session.execute(sa.select(Feed).order_by(Feed.id.asc()))).scalars().all()
    feed_instr_map = await load_active_feed_instructions(session, [f.id for f in feed_rows])
    cluster_rows = (
        (
            await session.execute(
                sa.select(Cluster)
                .where(
                    Cluster.deleted_at.is_(None),
                    Cluster.item_count >= 2,
                    sa.exists(
                        sa.select(sa.literal(1))
                        .select_from(Item)
                        .where(Item.cluster_id == Cluster.id, working_set_filter)
                    ),
                )
                .order_by(Cluster.id.asc())
            )
        )
        .scalars()
        .all()
    )
    settings_row = (
        await session.execute(sa.select(AppSettings).where(AppSettings.id == 1))
    ).scalar_one()
    profile_row = (
        await session.execute(sa.select(InterestProfile).where(InterestProfile.is_active.is_(True)))
    ).scalar_one_or_none()
    profile_dto = (
        SyncInterestProfileDTO.model_validate(profile_row) if profile_row is not None else None
    )

    return SyncBootstrapResponse(
        instance_epoch=sync_state.instance_epoch,
        server_now=server_now,
        watermark=sync_state.current_seq,
        categories=[SyncCategoryDTO.model_validate(c) for c in cat_rows],
        feeds=[
            _feed_to_sync_dto(f, active_feed_instructions=feed_instr_map.get(f.id))
            for f in feed_rows
        ],
        clusters=[SyncClusterDTO.model_validate(c) for c in cluster_rows],
        interest_profile=profile_dto,
        app_settings=SyncAppSettingsDTO.model_validate(settings_row),
        items=item_dtos,
        next_cursor=next_cursor,
        has_more=has_more,
    )


async def sync_pull(
    session: AsyncSession,
    *,
    since_seq: int,
    epoch: uuid.UUID,
    limit: int,
) -> SyncPullResponse:
    """Execute commit-ordered coalesced delta pull inside one REPEATABLE READ snapshot (§6.3)."""
    await _begin_repeatable_read_ro(session)

    server_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    sync_state = (await session.execute(sa.select(SyncState).where(SyncState.id == 1))).scalar_one()

    resync_reason: Literal["epoch_mismatch", "cursor_ahead", "cursor_pruned"] | None = None
    if epoch != sync_state.instance_epoch:
        resync_reason = "epoch_mismatch"
    elif since_seq > sync_state.current_seq:
        resync_reason = "cursor_ahead"
    elif since_seq < sync_state.pruned_through_seq:
        resync_reason = "cursor_pruned"

    if resync_reason is not None:
        return SyncPullResponse(
            resync_required=True,
            resync_reason=resync_reason,
            instance_epoch=sync_state.instance_epoch,
            server_now=server_now,
            watermark=sync_state.current_seq,
            next_seq=sync_state.current_seq,
            has_more=False,
            changes=[],
        )

    raw_rows = (
        await session.execute(
            sa.select(
                SyncChange.seq,
                SyncChange.entity_type,
                SyncChange.entity_id,
                SyncChange.op,
                SyncChange.changed_at,
            )
            .where(
                SyncChange.seq > since_seq,
                SyncChange.seq <= sync_state.current_seq,
            )
            .order_by(SyncChange.seq.asc())
            .limit(limit + 1)
        )
    ).all()

    has_more = len(raw_rows) > limit
    page_rows = raw_rows[:limit]
    if not page_rows:
        return SyncPullResponse(
            resync_required=False,
            resync_reason=None,
            instance_epoch=sync_state.instance_epoch,
            server_now=server_now,
            watermark=sync_state.current_seq,
            next_seq=since_seq,
            has_more=False,
            changes=[],
        )

    next_seq = int(page_rows[-1].seq)

    # Within-page coalescing: keep latest seq per (entity_type, entity_id), ordered by seq ASC
    latest_by_key: dict[tuple[str, uuid.UUID], Any] = {}
    for row in page_rows:
        latest_by_key[(row.entity_type, row.entity_id)] = row
    coalesced_rows = sorted(latest_by_key.values(), key=lambda r: int(r.seq))

    # Group upsert IDs by entity_type for chunked bulk hydration
    upsert_ids: dict[str, list[uuid.UUID]] = {}
    for row in coalesced_rows:
        if row.op == "upsert":
            upsert_ids.setdefault(row.entity_type, []).append(row.entity_id)

    categories_map: dict[uuid.UUID, SyncCategoryDTO] = {}
    for start in range(0, len(upsert_ids.get("category", [])), HYDRATION_CHUNK_SIZE):
        chunk = upsert_ids["category"][start : start + HYDRATION_CHUNK_SIZE]
        cat_rows = (
            (await session.execute(sa.select(Category).where(Category.id.in_(chunk))))
            .scalars()
            .all()
        )
        for c in cat_rows:
            if c.deleted_at is None:
                categories_map[c.id] = SyncCategoryDTO.model_validate(c)

    feeds_map: dict[uuid.UUID, SyncFeedDTO] = {}
    pull_feed_ids = upsert_ids.get("feed", [])
    if pull_feed_ids:
        pull_feed_instr_map = await load_active_feed_instructions(session, pull_feed_ids)
        for start in range(0, len(pull_feed_ids), HYDRATION_CHUNK_SIZE):
            chunk = pull_feed_ids[start : start + HYDRATION_CHUNK_SIZE]
            feed_rows = (
                (await session.execute(sa.select(Feed).where(Feed.id.in_(chunk)))).scalars().all()
            )
            for f in feed_rows:
                feeds_map[f.id] = _feed_to_sync_dto(
                    f, active_feed_instructions=pull_feed_instr_map.get(f.id)
                )

    clusters_map: dict[uuid.UUID, SyncClusterDTO] = {}
    for start in range(0, len(upsert_ids.get("cluster", [])), HYDRATION_CHUNK_SIZE):
        chunk = upsert_ids["cluster"][start : start + HYDRATION_CHUNK_SIZE]
        cluster_rows = (
            (await session.execute(sa.select(Cluster).where(Cluster.id.in_(chunk)))).scalars().all()
        )
        for cl in cluster_rows:
            # Q-5: Only active multi-item clusters (item_count >= 2) are synced; others tombstone
            if cl.deleted_at is None and cl.item_count >= 2:
                clusters_map[cl.id] = SyncClusterDTO.model_validate(cl)

    items_map: dict[uuid.UUID, SyncItemDTO] = {}
    pull_item_ids = upsert_ids.get("item", [])
    if pull_item_ids:
        enr_map, tags_map = await _hydrate_items_enrichments_and_tags(session, pull_item_ids)
        research_map = await load_research_sources_for_items(
            session, pull_item_ids, enrichments_by_item=enr_map
        )
        feedback_map = await load_user_feedback_for_items(session, pull_item_ids)
        for start in range(0, len(pull_item_ids), HYDRATION_CHUNK_SIZE):
            chunk = pull_item_ids[start : start + HYDRATION_CHUNK_SIZE]
            item_rows = (
                await session.execute(
                    sa.select(*_item_hydration_columns()).where(Item.id.in_(chunk))
                )
            ).all()
            tr_chunk_map = await _hydrate_transcript_summaries(session, item_rows)
            for r in item_rows:
                items_map[r.id] = _row_to_sync_item_dto(
                    r,
                    enrichment=enr_map.get(r.id),
                    tags=tags_map.get(r.id),
                    research_sources=research_map.get(r.id),
                    transcript=tr_chunk_map.get(r.id),
                    user_feedback=feedback_map.get(r.id),
                )

    app_settings_dto: SyncAppSettingsDTO | None = None
    if upsert_ids.get("app_settings"):
        settings_row = (
            await session.execute(sa.select(AppSettings).where(AppSettings.id == 1))
        ).scalar_one_or_none()
        if settings_row is not None:
            app_settings_dto = SyncAppSettingsDTO.model_validate(settings_row)

    interest_profile_dto: SyncInterestProfileDTO | None = None
    if upsert_ids.get("interest_profile"):
        profile_row = (
            await session.execute(
                sa.select(InterestProfile).where(InterestProfile.is_active.is_(True))
            )
        ).scalar_one_or_none()
        if profile_row is not None:
            interest_profile_dto = SyncInterestProfileDTO.model_validate(profile_row)

    changes: list[SyncPullChange] = []
    for row in coalesced_rows:
        op: Literal["upsert", "delete"] = "delete" if row.op == "delete" else "upsert"
        data: SyncChangeData = None
        if op == "upsert":
            etype = row.entity_type
            eid = row.entity_id
            if etype == "category":
                data = categories_map.get(eid)
            elif etype == "feed":
                data = feeds_map.get(eid)
            elif etype == "cluster":
                data = clusters_map.get(eid)
            elif etype == "item":
                data = items_map.get(eid)
            elif etype == "app_settings":
                data = app_settings_dto
            elif etype == "interest_profile":
                data = interest_profile_dto
            if data is None:
                op = "delete"

        changes.append(
            SyncPullChange(
                seq=int(row.seq),
                entity_type=row.entity_type,
                entity_id=row.entity_id,
                op=op,
                changed_at=row.changed_at,
                data=data,
            )
        )

    return SyncPullResponse(
        resync_required=False,
        resync_reason=None,
        instance_epoch=sync_state.instance_epoch,
        server_now=server_now,
        watermark=sync_state.current_seq,
        next_seq=next_seq,
        has_more=has_more,
        changes=changes,
    )


def _mutation_payload_sha256(mutation: SyncMutationInput) -> str:
    """Compute canonical payload SHA-256 invariant to TZ offset and UUID case (K-05)."""
    payload = mutation.model_dump(mode="json", exclude={"client_mutation_id"})
    payload["client_timestamp"] = normalize_utc(mutation.client_timestamp).isoformat()
    if isinstance(mutation, ItemMarkBulkReadMutation) and mutation.older_than_ts is not None:
        payload["older_than_ts"] = normalize_utc(mutation.older_than_ts).isoformat()
    elif isinstance(mutation, SplitClusterMutation):
        payload["item_id"] = str(mutation.item_id)
        payload["source_cluster_id"] = str(mutation.source_cluster_id)
    elif isinstance(mutation, ItemFeedbackMutation):
        payload["item_id"] = str(mutation.item_id)
        payload["reason_text"] = mutation.reason_text
        payload["client_seq"] = mutation.client_seq
    elif isinstance(mutation, FeedInstructionAddMutation):
        payload["feed_id"] = str(mutation.feed_id)
        payload["instruction_id"] = str(mutation.instruction_id)
        payload["reason_text"] = mutation.reason_text
    elif isinstance(mutation, FeedInstructionArchiveMutation):
        payload["feed_id"] = str(mutation.feed_id)
        payload["feedback_event_id"] = str(mutation.feedback_event_id)
    elif isinstance(mutation, FeedSetFieldMutation):
        if mutation.field == "category_id" and mutation.value is not None:
            try:
                parsed_uuid = (
                    mutation.value
                    if isinstance(mutation.value, uuid.UUID)
                    else uuid.UUID(str(mutation.value))
                )
                payload["value"] = str(parsed_uuid)
            except (ValueError, TypeError):
                pass
        elif mutation.field == "content_kind" and isinstance(mutation.value, str):
            payload["value"] = mutation.value.strip().lower()
        elif mutation.field == "content_kind_suggestion_dismissed" and isinstance(
            mutation.value, bool
        ):
            payload["value"] = bool(mutation.value)
    return compute_payload_sha256(payload)


def _mutation_entity_meta(mutation: SyncMutationInput) -> tuple[str, uuid.UUID | None]:
    if isinstance(
        mutation,
        (
            ItemSetStateMutation,
            ItemSetStarredMutation,
            SplitClusterMutation,
            ItemFeedbackMutation,
        ),
    ):
        return "item", mutation.item_id
    if isinstance(
        mutation,
        (FeedSetFieldMutation, FeedInstructionAddMutation, FeedInstructionArchiveMutation),
    ):
        return "feed", mutation.feed_id
    if isinstance(mutation, ItemMarkBulkReadMutation):
        if mutation.scope == "feed":
            return "bulk", mutation.feed_id
        if mutation.scope == "category":
            return "bulk", mutation.category_id
        return "bulk", None
    return "bulk", None


def _validate_feed_field_value(
    field: str,
    value: Any,
    active_category_ids: set[uuid.UUID],
) -> tuple[bool, Any, str | None]:
    """Validate feed_set_field value; returns (ok, coerced_value, rejection_reason)."""
    if field == "status":
        if not isinstance(value, str) or value not in FEED_STATUS_RANK:
            return False, None, "invalid_field_value"
        return True, value, None

    if field == "category_id":
        if value is None:
            return True, None, None
        try:
            parsed = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
        except (ValueError, TypeError):
            return False, None, "invalid_field_value"
        if parsed not in active_category_ids:
            return False, None, "category_not_found"
        return True, parsed, None

    if field == "expiration_days_override":
        if value is None:
            return True, None, None
        if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 3650):
            return False, None, "invalid_field_value"
        return True, value, None

    if field in ("research_policy.enabled", "research_policy.fetch_pdfs"):
        if not isinstance(value, bool):
            return False, None, "invalid_field_value"
        return True, value, None

    if field == "content_kind":
        if not isinstance(value, str) or value not in VALID_CONTENT_KINDS:
            return False, None, "invalid_field_value"
        return True, value, None

    if field == "content_kind_suggestion_dismissed":
        if not isinstance(value, bool):
            return False, None, "invalid_field_value"
        return True, value, None

    if field == "audio_policy.mode":
        try:
            return True, validate_audio_mode(value), None
        except AudioPolicyValidationError as exc:
            return False, None, exc.reason

    if field == "audio_policy.language":
        if value is None or (isinstance(value, str) and not value.strip()):
            return True, None, None
        try:
            return True, validate_audio_language(str(value)), None
        except AudioPolicyValidationError as exc:
            return False, None, exc.reason

    if field == "audio_policy.keep_audio_days":
        try:
            ceiling = get_settings().audio_ceiling_max_retention_days
            return True, validate_keep_audio_days(value, ceiling_max_retention_days=ceiling), None
        except AudioPolicyValidationError as exc:
            return False, None, exc.reason

    return False, None, "invalid_field_value"


def _extract_sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    if orig is None:
        return None
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return str(code) if code is not None else None


def _is_retryable_push_error(exc: BaseException) -> bool:
    code = _extract_sqlstate(exc)
    if code in ("40P01", "40001"):
        return True
    if code == "23505":
        text = f"{exc} {getattr(exc, 'orig', '')}".lower()
        return "sync_mutations" in text
    return False


def _scoped_bulk_conditions(
    mutation: ItemMarkBulkReadMutation,
    *,
    effective_ts: datetime | None = None,
) -> list[Any]:
    conds: list[Any] = [
        Item.state == "unread",
        Item.ingest_sync_seq <= mutation.up_to_sync_seq,
    ]
    if mutation.scope == "feed":
        conds.append(Item.feed_id == mutation.feed_id)
    elif mutation.scope == "category":
        feed_subq = sa.select(Feed.id).where(Feed.category_id == mutation.category_id)
        conds.append(Item.feed_id.in_(feed_subq))
    if mutation.older_than_ts is not None:
        conds.append(sa.func.coalesce(Item.published_at, Item.fetched_at) < mutation.older_than_ts)
    if effective_ts is not None:
        conds.append(Item.read_state_updated_at <= effective_ts)
    return conds


async def _build_replay_snapshot(
    session: AsyncSession,
    existing: SyncMutation,
    *,
    items_by_id: dict[uuid.UUID, Item],
    feeds_by_id: dict[uuid.UUID, Feed],
) -> tuple[Literal["item", "feed"] | None, SyncPushItemSnapshot | SyncPushFeedSnapshot | None]:
    if existing.outcome == "applied" or existing.entity_id is None:
        return None, None
    if existing.entity_type == "item":
        item = items_by_id.get(existing.entity_id)
        if item is None:
            item = await session.get(Item, existing.entity_id)
        if item is not None:
            return "item", await _build_push_item_snapshot(session, item)
    elif existing.entity_type == "feed":
        feed = feeds_by_id.get(existing.entity_id)
        if feed is None:
            feed = await session.get(Feed, existing.entity_id)
        if feed is not None:
            return "feed", await _build_push_feed_snapshot(session, feed)
    return None, None


async def _execute_push_once(
    session: AsyncSession,
    *,
    device_id: uuid.UUID,
    request: SyncPushRequest,
) -> SyncPushResponse:
    if session.in_transaction():
        await session.rollback()

    server_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    current_epoch: uuid.UUID = (
        await session.execute(sa.select(SyncState.instance_epoch).where(SyncState.id == 1))
    ).scalar_one()

    mutations = request.mutations
    if not mutations:
        return SyncPushResponse(
            instance_epoch=current_epoch,
            server_now=server_now,
            results=[],
        )

    # Step 2: compute payload hashes and bulk-load existing sync_mutations
    payload_hashes: list[str] = [_mutation_payload_sha256(m) for m in mutations]
    unique_ids = list({m.client_mutation_id for m in mutations})
    existing_mutations: dict[uuid.UUID, SyncMutation] = {}
    for start in range(0, len(unique_ids), HYDRATION_CHUNK_SIZE):
        chunk = unique_ids[start : start + HYDRATION_CHUNK_SIZE]
        rows = (
            (
                await session.execute(
                    sa.select(SyncMutation).where(SyncMutation.client_mutation_id.in_(chunk))
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            existing_mutations[row.client_mutation_id] = row

    # Identify first-seen non-persisted mutations so Step 3 locks only needed targets
    seen_ids_for_plan: set[uuid.UUID] = set()
    to_execute_indices: set[int] = set()
    for idx, m in enumerate(mutations):
        mid = m.client_mutation_id
        if mid in existing_mutations or mid in seen_ids_for_plan:
            continue
        seen_ids_for_plan.add(mid)
        to_execute_indices.add(idx)

    # Step 3: Collect targets and lock in strict 9-level hierarchy (1g §3.3, GD-03):
    # categories -> feeds -> items -> research_sources -> clusters -> feedback_events -> jobs ->
    # app_settings -> sync_state
    cat_ids_to_check: set[uuid.UUID] = set()
    feed_ids_to_lock: set[uuid.UUID] = set()
    explicit_item_ids: set[uuid.UUID] = set()
    cluster_ids_to_lock: set[uuid.UUID] = set()
    scoped_bulk_indices: list[int] = []

    for idx in to_execute_indices:
        m = mutations[idx]
        if isinstance(m, (ItemSetStateMutation, ItemSetStarredMutation, ItemFeedbackMutation)):
            explicit_item_ids.add(m.item_id)
        elif isinstance(m, SplitClusterMutation):
            explicit_item_ids.add(m.item_id)
            cluster_ids_to_lock.add(m.source_cluster_id)
        elif isinstance(m, (FeedInstructionAddMutation, FeedInstructionArchiveMutation)):
            feed_ids_to_lock.add(m.feed_id)
        elif isinstance(m, FeedSetFieldMutation):
            feed_ids_to_lock.add(m.feed_id)
            if m.field == "category_id" and m.value is not None:
                try:
                    cid = m.value if isinstance(m.value, uuid.UUID) else uuid.UUID(str(m.value))
                    cat_ids_to_check.add(cid)
                except (ValueError, TypeError):
                    pass
        elif isinstance(m, ItemMarkBulkReadMutation):
            if m.scope == "items" and m.item_ids is not None:
                explicit_item_ids.update(m.item_ids)
            elif m.epoch == current_epoch:
                if m.scope == "feed" and m.feed_id is not None:
                    feed_ids_to_lock.add(m.feed_id)
                elif m.scope == "category" and m.category_id is not None:
                    cat_ids_to_check.add(m.category_id)
                eff_preview, skew_err = clamp_client_timestamp(m.client_timestamp, server_now)
                if skew_err is None and eff_preview is not None:
                    scoped_bulk_indices.append(idx)

    # 3a. Active categories (id ASC FOR SHARE; blocks concurrent DELETE until push commits; K-01)
    active_category_ids: set[uuid.UUID] = set()
    if cat_ids_to_check:
        sorted_cats = sorted(cat_ids_to_check)
        for start in range(0, len(sorted_cats), HYDRATION_CHUNK_SIZE):
            chunk = sorted_cats[start : start + HYDRATION_CHUNK_SIZE]
            cat_id_rows = (
                (
                    await session.execute(
                        sa.select(Category.id)
                        .where(Category.id.in_(chunk), Category.deleted_at.is_(None))
                        .order_by(Category.id.asc())
                        .with_for_update(read=True)
                    )
                )
                .scalars()
                .all()
            )
            active_category_ids.update(cat_id_rows)

    # 3b. Feeds (id ASC FOR UPDATE)
    feeds_by_id: dict[uuid.UUID, Feed] = {}
    if feed_ids_to_lock:
        sorted_feeds = sorted(feed_ids_to_lock)
        for start in range(0, len(sorted_feeds), HYDRATION_CHUNK_SIZE):
            chunk = sorted_feeds[start : start + HYDRATION_CHUNK_SIZE]
            feed_rows = (
                (
                    await session.execute(
                        sa.select(Feed)
                        .where(Feed.id.in_(chunk))
                        .order_by(Feed.id.asc())
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            for f in feed_rows:
                feeds_by_id[f.id] = f

    # 3c. Items union locked in strict id ASC order (lightweight PK lock if scoped bulk present)
    # Keep each scoped bulk mutation's own pre-locked candidate IDs so the UPDATE never locks
    # rows outside the §5.1 pre-locked set (K-04).
    scoped_candidates_by_idx: dict[int, set[uuid.UUID]] = {}
    scoped_candidate_ids: set[uuid.UUID] = set()
    for idx in scoped_bulk_indices:
        bm = cast(ItemMarkBulkReadMutation, mutations[idx])
        if bm.scope == "feed" and bm.feed_id not in feeds_by_id:
            continue
        if bm.scope == "category" and bm.category_id not in active_category_ids:
            continue
        cand_ids = set(
            (await session.execute(sa.select(Item.id).where(*_scoped_bulk_conditions(bm))))
            .scalars()
            .all()
        )
        scoped_candidates_by_idx[idx] = cand_ids
        scoped_candidate_ids.update(cand_ids)

    all_item_ids_to_lock = sorted(explicit_item_ids | scoped_candidate_ids)
    if scoped_candidate_ids:
        # Lock union of explicit + scoped candidate IDs in strict id ASC order without TOAST bloat
        for start in range(0, len(all_item_ids_to_lock), LOCK_CHUNK_SIZE):
            chunk = all_item_ids_to_lock[start : start + LOCK_CHUNK_SIZE]
            await session.execute(
                sa.text(
                    "SELECT id FROM items WHERE id = ANY(CAST(:ids AS uuid[])) "
                    "ORDER BY id ASC FOR UPDATE"
                ),
                {"ids": chunk},
            )

    items_by_id: dict[uuid.UUID, Item] = {}
    if explicit_item_ids:
        sorted_explicit = sorted(explicit_item_ids)
        for start in range(0, len(sorted_explicit), HYDRATION_CHUNK_SIZE):
            chunk = sorted_explicit[start : start + HYDRATION_CHUNK_SIZE]
            stmt = sa.select(Item).where(Item.id.in_(chunk)).order_by(Item.id.asc())
            if not scoped_candidate_ids:
                stmt = stmt.with_for_update()
            item_rows = (await session.execute(stmt)).scalars().all()
            for it in item_rows:
                items_by_id[it.id] = it

    # 3d. Clusters (id ASC FOR UPDATE) AFTER items, BEFORE jobs & sync_state (C10, 1e §3.5)
    clusters_by_id: dict[uuid.UUID, Cluster] = {}
    if cluster_ids_to_lock:
        sorted_clusters = sorted(cluster_ids_to_lock)
        for start in range(0, len(sorted_clusters), HYDRATION_CHUNK_SIZE):
            chunk = sorted_clusters[start : start + HYDRATION_CHUNK_SIZE]
            c_rows = (
                (
                    await session.execute(
                        sa.select(Cluster)
                        .where(Cluster.id.in_(chunk))
                        .order_by(Cluster.id.asc())
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            for c in c_rows:
                clusters_by_id[c.id] = c

    # Step 4: Process mutations sequentially in request array order
    seen_in_batch: dict[uuid.UUID, tuple[str, SyncPushResult]] = {}
    results: list[SyncPushResult] = []
    staged_mutations: list[dict[str, Any]] = []
    staged_events: list[SyncEvent] = []
    poll_feed_enqueues: list[uuid.UUID] = []

    for idx, mutation in enumerate(mutations):
        mid = mutation.client_mutation_id
        payload_hash = payload_hashes[idx]

        # 4a. Duplicate inside same request array
        if mid in seen_in_batch:
            prev_hash, prev_result = seen_in_batch[mid]
            if prev_hash == payload_hash:
                results.append(prev_result)
            else:
                results.append(
                    SyncPushResult(
                        client_mutation_id=mid,
                        outcome="rejected",
                        reason="mutation_id_conflict",
                    )
                )
            continue

        # 4b. Already persisted in sync_mutations
        persisted = existing_mutations.get(mid)
        if persisted is not None:
            if persisted.device_id != device_id or persisted.payload_sha256 != payload_hash:
                res = SyncPushResult(
                    client_mutation_id=mid,
                    outcome="rejected",
                    reason="mutation_id_conflict",
                )
            else:
                ent_type, ent_snap = await _build_replay_snapshot(
                    session,
                    persisted,
                    items_by_id=items_by_id,
                    feeds_by_id=feeds_by_id,
                )
                res = SyncPushResult(
                    client_mutation_id=mid,
                    outcome=cast(Literal["applied", "superseded", "rejected"], persisted.outcome),
                    reason=persisted.rejection_reason,
                    affected_count=persisted.affected_count,
                    current_entity_type=ent_type,
                    current_entity=ent_snap,
                )
            seen_in_batch[mid] = (payload_hash, res)
            results.append(res)
            continue

        # 4c. New mutation execution
        entity_type, entity_id = _mutation_entity_meta(mutation)
        effective_ts, skew_reason = clamp_client_timestamp(mutation.client_timestamp, server_now)

        if skew_reason is not None or effective_ts is None:
            outcome: Literal["applied", "superseded", "rejected"] = "rejected"
            reason: str | None = "clock_skew"
            affected_count: int | None = None
            eff_to_store = server_now
            cur_type, cur_entity = await _snapshot_for_target(
                session, mutation, items_by_id=items_by_id, feeds_by_id=feeds_by_id
            )
        elif isinstance(mutation, ItemSetStateMutation):
            eff_to_store = effective_ts
            affected_count = None
            item = items_by_id.get(mutation.item_id)
            if item is None:
                outcome = "rejected"
                reason = "entity_not_found"
                cur_type, cur_entity = None, None
            else:
                snap = ItemStateSnapshot(
                    state=item.state,
                    read_at=item.read_at,
                    expired_at=item.expired_at,
                    unexpired_at=item.unexpired_at,
                    read_state_updated_at=item.read_state_updated_at,
                )
                merge_out, next_snap = merge_item_state(
                    snap, new_state=mutation.state, effective_ts=effective_ts
                )
                if merge_out == "applied":
                    was_outside_working_set = item.state == "expired" or (
                        item.state == "read"
                        and (item.read_at is None or item.read_at < server_now - timedelta(days=14))
                    )
                    item.state = next_snap.state
                    item.read_at = next_snap.read_at
                    item.unexpired_at = next_snap.unexpired_at
                    item.read_state_updated_at = next_snap.read_state_updated_at
                    item.updated_at = server_now
                    staged_events.append(SyncEvent("item", item.id, "upsert"))
                    if (
                        was_outside_working_set
                        and next_snap.state == "unread"
                        and item.cluster_id is not None
                    ):
                        cl = clusters_by_id.get(item.cluster_id) or await session.get(
                            Cluster, item.cluster_id
                        )
                        if cl is not None and cl.deleted_at is None and cl.item_count >= 2:
                            staged_events.append(SyncEvent("cluster", cl.id, "upsert"))
                    outcome = "applied"
                    reason = None
                    cur_type, cur_entity = None, None
                else:
                    outcome = "superseded"
                    reason = None
                    cur_type = "item"
                    cur_entity = await _build_push_item_snapshot(session, item)
        elif isinstance(mutation, ItemSetStarredMutation):
            eff_to_store = effective_ts
            affected_count = None
            item = items_by_id.get(mutation.item_id)
            if item is None:
                outcome = "rejected"
                reason = "entity_not_found"
                cur_type, cur_entity = None, None
            else:
                star_snap = ItemStarSnapshot(
                    is_starred=item.is_starred,
                    starred_at=item.starred_at,
                    starred_updated_at=item.starred_updated_at,
                )
                merge_out, next_star = merge_item_starred(
                    star_snap, new_starred=mutation.is_starred, effective_ts=effective_ts
                )
                if merge_out == "applied":
                    was_unstarred = not item.is_starred
                    item.is_starred = next_star.is_starred
                    item.starred_at = next_star.starred_at
                    item.starred_updated_at = next_star.starred_updated_at
                    item.updated_at = server_now
                    staged_events.append(SyncEvent("item", item.id, "upsert"))
                    if was_unstarred and next_star.is_starred and item.cluster_id is not None:
                        cl = clusters_by_id.get(item.cluster_id) or await session.get(
                            Cluster, item.cluster_id
                        )
                        if cl is not None and cl.deleted_at is None and cl.item_count >= 2:
                            staged_events.append(SyncEvent("cluster", cl.id, "upsert"))
                    outcome = "applied"
                    reason = None
                    cur_type, cur_entity = None, None
                else:
                    outcome = "superseded"
                    reason = None
                    cur_type = "item"
                    cur_entity = await _build_push_item_snapshot(session, item)
        elif isinstance(mutation, SplitClusterMutation):
            eff_to_store = effective_ts
            affected_count = None
            item = items_by_id.get(mutation.item_id)
            if item is None:
                outcome = "rejected"
                reason = "entity_not_found"
                cur_type, cur_entity = None, None
            elif item.cluster_id != mutation.source_cluster_id:
                outcome = "superseded"
                reason = "cluster_changed"
                cur_type = "item"
                cur_entity = await _build_push_item_snapshot(session, item)
            else:
                src_cluster = clusters_by_id.get(mutation.source_cluster_id)
                if (
                    src_cluster is None
                    or src_cluster.deleted_at is not None
                    or src_cluster.item_count <= 1
                ):
                    outcome = "superseded"
                    reason = "already_singleton"
                    cur_type = "item"
                    cur_entity = await _build_push_item_snapshot(session, item)
                else:
                    cur_tier = (
                        await session.execute(
                            sa.select(ItemEnrichment.relevance_tier).where(
                                ItemEnrichment.item_id == item.id,
                                ItemEnrichment.is_current.is_(True),
                                ItemEnrichment.status.in_(ENRICHED_STATUSES),
                            )
                        )
                    ).scalar_one_or_none()
                    new_cluster = Cluster(
                        id=uuid.uuid4(),
                        representative_item_id=item.id,
                        title=item.title,
                        max_relevance_tier=cur_tier,
                        first_seen_at=item.fetched_at,
                        last_seen_at=item.fetched_at,
                        item_count=1,
                        updated_at=server_now,
                    )
                    session.add(new_cluster)
                    await session.flush()

                    item.cluster_id = new_cluster.id
                    item.cluster_match_reason = "user_split"
                    item.cluster_match_similarity = None
                    item.cluster_matched_at = server_now
                    item.semantic_pending_reason = None
                    item.updated_at = server_now
                    await session.flush()

                    await session.execute(
                        postgresql.insert(ClusterExclusion)
                        .values(
                            item_id=item.id,
                            excluded_cluster_id=mutation.source_cluster_id,
                        )
                        .on_conflict_do_nothing(
                            index_elements=[
                                ClusterExclusion.item_id,
                                ClusterExclusion.excluded_cluster_id,
                            ]
                        )
                    )

                    # 1e carry-forward (1g §4.5): atomic durable split_cluster audit event
                    session.add(
                        FeedbackEvent(
                            id=uuid.uuid4(),
                            client_mutation_id=mid,
                            device_id=device_id,
                            client_seq=None,
                            target_type="cluster",
                            target_id=mutation.source_cluster_id,
                            feedback_type="split_cluster",
                            reason_text=None,
                            payload={
                                "item_id": str(item.id),
                                "new_cluster_id": str(new_cluster.id),
                                "feed_id": str(item.feed_id),
                            },
                            effective_ts=effective_ts,
                            created_at=server_now,
                        )
                    )
                    await session.flush()

                    src_event = await recompute_cluster_metadata(
                        session,
                        mutation.source_cluster_id,
                        server_now,
                        cluster_row=src_cluster,
                    )
                    staged_events.append(SyncEvent("item", item.id, "upsert"))
                    if src_event is not None:
                        staged_events.append(src_event)
                    outcome = "applied"
                    reason = None
                    cur_type, cur_entity = None, None
        elif isinstance(mutation, ItemFeedbackMutation):
            eff_to_store = effective_ts
            affected_count = None
            item = items_by_id.get(mutation.item_id)
            if item is None:
                outcome = "rejected"
                reason = "entity_not_found"
                cur_type, cur_entity = None, None
            else:
                snap_payload = await build_item_feedback_snapshot_payload(session, item)
                evt_id = uuid.uuid4()
                session.add(
                    FeedbackEvent(
                        id=evt_id,
                        client_mutation_id=mid,
                        device_id=device_id,
                        client_seq=mutation.client_seq,
                        target_type="item",
                        target_id=item.id,
                        feedback_type=mutation.feedback_type,
                        reason_text=mutation.reason_text,
                        payload=snap_payload,
                        effective_ts=effective_ts,
                        created_at=server_now,
                    )
                )
                await session.flush()
                staged_events.append(SyncEvent("item", item.id, "upsert"))
                winner = await load_winning_vote_event_for_item(session, item.id)
                if winner is not None and winner.id == evt_id:
                    outcome = "applied"
                    reason = None
                    cur_type, cur_entity = None, None
                else:
                    outcome = "superseded"
                    reason = None
                    cur_type = "item"
                    cur_entity = await _build_push_item_snapshot(session, item)
        elif isinstance(mutation, FeedInstructionAddMutation):
            eff_to_store = effective_ts
            affected_count = None
            feed = feeds_by_id.get(mutation.feed_id)
            if feed is None:
                outcome = "rejected"
                reason = "entity_not_found"
                cur_type, cur_entity = None, None
            else:
                existing_instr = await session.get(FeedbackEvent, mutation.instruction_id)
                if existing_instr is not None:
                    if (
                        existing_instr.target_type == "feed"
                        and existing_instr.target_id == feed.id
                        and existing_instr.feedback_type == "feed_instruction"
                        and existing_instr.reason_text == mutation.reason_text
                    ):
                        # GD-04: idempotent re-send resolves cleanly BEFORE cap/budget checks
                        outcome = "superseded"
                        reason = None
                    else:
                        outcome = "rejected"
                        reason = "instruction_id_conflict"
                    cur_type = "feed"
                    cur_entity = await _build_push_feed_snapshot(session, feed)
                else:
                    active_notes = await load_active_feed_instruction_texts(session, feed.id)
                    if len(active_notes) >= MAX_ACTIVE_FEED_INSTRUCTIONS:
                        outcome = "rejected"
                        reason = "max_feed_instructions_exceeded"
                        cur_type = "feed"
                        cur_entity = await _build_push_feed_snapshot(session, feed)
                    else:
                        try:
                            validate_feed_instructions_budget(
                                feed.curation_instructions,
                                [*active_notes, mutation.reason_text],
                            )
                        except FeedInstructionsBudgetExceededError:
                            outcome = "rejected"
                            reason = "feed_instructions_budget_exceeded"
                            cur_type = "feed"
                            cur_entity = await _build_push_feed_snapshot(session, feed)
                        else:
                            session.add(
                                FeedbackEvent(
                                    id=mutation.instruction_id,
                                    client_mutation_id=mid,
                                    device_id=device_id,
                                    client_seq=None,
                                    target_type="feed",
                                    target_id=feed.id,
                                    feedback_type="feed_instruction",
                                    reason_text=mutation.reason_text,
                                    payload={"feed_config_version": feed.config_version},
                                    effective_ts=effective_ts,
                                    created_at=server_now,
                                )
                            )
                            await session.flush()
                            staged_events.append(SyncEvent("feed", feed.id, "upsert"))
                            outcome = "applied"
                            reason = None
                            cur_type, cur_entity = None, None
        elif isinstance(mutation, FeedInstructionArchiveMutation):
            eff_to_store = effective_ts
            affected_count = None
            feed = feeds_by_id.get(mutation.feed_id)
            if feed is None:
                outcome = "rejected"
                reason = "entity_not_found"
                cur_type, cur_entity = None, None
            else:
                instr_row = (
                    await session.execute(
                        sa.select(FeedbackEvent)
                        .where(
                            FeedbackEvent.id == mutation.feedback_event_id,
                            FeedbackEvent.target_type == "feed",
                            FeedbackEvent.target_id == feed.id,
                            FeedbackEvent.feedback_type == "feed_instruction",
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if instr_row is None:
                    outcome = "rejected"
                    reason = "entity_not_found"
                    cur_type = "feed"
                    cur_entity = await _build_push_feed_snapshot(session, feed)
                elif instr_row.archived_at is not None:
                    outcome = "superseded"
                    reason = None
                    cur_type = "feed"
                    cur_entity = await _build_push_feed_snapshot(session, feed)
                else:
                    instr_row.archived_at = max(effective_ts, instr_row.created_at)
                    payload_copy = dict(instr_row.payload or {})
                    payload_copy["archived_client_ts"] = effective_ts.isoformat()
                    instr_row.payload = payload_copy
                    await session.flush()
                    staged_events.append(SyncEvent("feed", feed.id, "upsert"))
                    outcome = "applied"
                    reason = None
                    cur_type, cur_entity = None, None
        elif isinstance(mutation, FeedSetFieldMutation):
            eff_to_store = effective_ts
            affected_count = None
            feed = feeds_by_id.get(mutation.feed_id)
            if feed is None:
                outcome = "rejected"
                reason = "entity_not_found"
                cur_type, cur_entity = None, None
            else:
                ok, coerced_val, val_err = _validate_feed_field_value(
                    mutation.field, mutation.value, active_category_ids
                )
                if not ok:
                    outcome = "rejected"
                    reason = val_err
                    cur_type = "feed"
                    cur_entity = await _build_push_feed_snapshot(session, feed)
                else:
                    cur_val = _get_feed_field_value(feed, mutation.field)
                    stored_ts = parse_field_timestamp(
                        feed.field_updated_at, mutation.field, feed.created_at
                    )
                    merge_out, winning_val, winning_ts = merge_feed_field(
                        field=mutation.field,
                        current_value=cur_val,
                        stored_ts=stored_ts,
                        new_value=coerced_val,
                        effective_ts=effective_ts,
                    )
                    if merge_out == "applied":
                        prev_ap = (
                            dict(feed.audio_policy or DEFAULT_AUDIO_POLICY)
                            if mutation.field.startswith("audio_policy.")
                            else None
                        )
                        should_poll = _apply_feed_field_value(
                            feed,
                            field=mutation.field,
                            value=winning_val,
                            ts=winning_ts,
                            server_now=server_now,
                        )
                        if mutation.field == "research_policy.fetch_pdfs":
                            audit_evt = maybe_record_fetch_pdfs_audit(
                                session,
                                feed_id=feed.id,
                                old_value=bool(cur_val),
                                new_value=bool(winning_val),
                                source="sync_push",
                                effective_ts=effective_ts,
                                server_now=server_now,
                                device_id=device_id,
                                client_mutation_id=mid,
                            )
                            if audit_evt is not None:
                                await session.flush()
                        elif mutation.field.startswith("audio_policy.") and prev_ap is not None:
                            new_ap = dict(feed.audio_policy or DEFAULT_AUDIO_POLICY)
                            ap_audit = record_audio_policy_audit(
                                session,
                                feed_id=feed.id,
                                previous_policy=prev_ap,
                                new_policy=new_ap,
                                origin="sync_push",
                                effective_ts=effective_ts,
                                server_now=server_now,
                                device_id=device_id,
                                client_mutation_id=mid,
                                always_record=False,
                            )
                            if ap_audit is not None:
                                await session.flush()
                        if should_poll:
                            poll_feed_enqueues.append(feed.id)
                        staged_events.append(SyncEvent("feed", feed.id, "upsert"))
                        outcome = "applied"
                        reason = None
                        cur_type, cur_entity = None, None
                    else:
                        outcome = "superseded"
                        reason = None
                        cur_type = "feed"
                        cur_entity = await _build_push_feed_snapshot(session, feed)
        else:
            # ItemMarkBulkReadMutation
            eff_to_store = effective_ts
            prelocked_ids: list[uuid.UUID] | None = None
            if mutation.scope != "items":
                prelocked_ids = sorted(scoped_candidates_by_idx.get(idx, set()) | explicit_item_ids)
            outcome, reason, affected_count, cur_type, cur_entity = await _apply_bulk_mark_read(
                session,
                mutation=mutation,
                effective_ts=effective_ts,
                server_now=server_now,
                current_epoch=current_epoch,
                active_category_ids=active_category_ids,
                feeds_by_id=feeds_by_id,
                items_by_id=items_by_id,
                staged_events=staged_events,
                prelocked_candidate_ids=prelocked_ids,
            )

        res = SyncPushResult(
            client_mutation_id=mid,
            outcome=outcome,
            reason=reason,
            affected_count=affected_count,
            current_entity_type=cur_type,
            current_entity=cur_entity,
        )
        seen_in_batch[mid] = (payload_hash, res)
        results.append(res)
        staged_mutations.append(
            {
                "client_mutation_id": mid,
                "device_id": device_id,
                "mutation_type": mutation.type,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "payload_sha256": payload_hash,
                "client_timestamp": mutation.client_timestamp,
                "effective_timestamp": eff_to_store,
                "server_applied_at": server_now,
                "outcome": outcome,
                "rejection_reason": reason,
                "affected_count": affected_count,
            }
        )

    # Flush ORM changes before jobs/sync_mutations/sync_log
    await session.flush()

    # Step 5: Execute staged enqueue_job() calls (jobs lock after items, before sync_state; §5.1)
    for fid in dict.fromkeys(poll_feed_enqueues):
        await enqueue_job(
            session,
            job_type="poll_feed",
            dedupe_key=f"feed:{fid}",
            feed_id=fid,
            priority=10,
            bump_existing=True,
        )

    # Step 6: Bulk-insert staged SyncMutation rows (chunked at 500 for D1 safety)
    for start in range(0, len(staged_mutations), HYDRATION_CHUNK_SIZE):
        await session.execute(
            sa.insert(SyncMutation),
            staged_mutations[start : start + HYDRATION_CHUNK_SIZE],
        )

    # Step 7: Coalesce staged SyncEvents preserving order and call sync_log.record() ONCE
    if staged_events:
        deduped_events = list(dict.fromkeys(staged_events))
        await sync_log.record(session, deduped_events)

    # Step 8: Commit and return SyncPushResponse (no watermark!)
    await session.commit()
    return SyncPushResponse(
        instance_epoch=current_epoch,
        server_now=server_now,
        results=results,
    )


async def _snapshot_for_target(
    session: AsyncSession,
    mutation: SyncMutationInput,
    *,
    items_by_id: dict[uuid.UUID, Item],
    feeds_by_id: dict[uuid.UUID, Feed],
) -> tuple[Literal["item", "feed"] | None, SyncPushItemSnapshot | SyncPushFeedSnapshot | None]:
    if isinstance(
        mutation,
        (
            ItemSetStateMutation,
            ItemSetStarredMutation,
            SplitClusterMutation,
            ItemFeedbackMutation,
        ),
    ):
        item = items_by_id.get(mutation.item_id)
        if item is not None:
            return "item", await _build_push_item_snapshot(session, item)
    elif isinstance(
        mutation,
        (FeedSetFieldMutation, FeedInstructionAddMutation, FeedInstructionArchiveMutation),
    ):
        feed = feeds_by_id.get(mutation.feed_id)
        if feed is not None:
            return "feed", await _build_push_feed_snapshot(session, feed)
    return None, None


def _get_feed_field_value(feed: Feed, field: str) -> Any:
    if field == "status":
        return feed.status
    if field == "category_id":
        return feed.category_id
    if field == "expiration_days_override":
        return feed.expiration_days_override
    rp = feed.research_policy or {}
    if field == "research_policy.enabled":
        return bool(rp.get("enabled", False))
    if field == "research_policy.fetch_pdfs":
        return bool(rp.get("fetch_pdfs", False))
    if field == "content_kind":
        return feed.content_kind
    if field == "content_kind_suggestion_dismissed":
        return bool(feed.content_kind_suggestion_dismissed)
    ap = feed.audio_policy or DEFAULT_AUDIO_POLICY
    if field == "audio_policy.mode":
        return str(ap.get("mode", "on_demand"))
    if field == "audio_policy.language":
        return ap.get("language")
    if field == "audio_policy.keep_audio_days":
        return ap.get("keep_audio_days")
    raise ValueError(f"Unsupported field: {field}")


def _apply_feed_field_value(
    feed: Feed,
    *,
    field: str,
    value: Any,
    ts: datetime,
    server_now: datetime,
) -> bool:
    should_poll = False
    updated_ts = dict(feed.field_updated_at or {})

    if field == "status":
        should_poll = apply_feed_status_transition(feed, str(value), server_now)
    elif field == "category_id":
        feed.category_id = value
    elif field == "expiration_days_override":
        feed.expiration_days_override = value
    elif field in ("research_policy.enabled", "research_policy.fetch_pdfs"):
        subkey = field.split(".", 1)[1]
        rp = dict(feed.research_policy or {})
        rp[subkey] = bool(value)
        feed.research_policy = rp
    elif field == "content_kind":
        prev_kind = feed.content_kind
        new_kind = str(value)
        feed.content_kind = new_kind
        if new_kind != "article":
            feed.suggested_content_kind = None
        elif prev_kind != "article":
            # HD-06: Side-effect LWW merge stamped with the triggering mutation's effective_ts
            dismiss_stored_ts = parse_field_timestamp(
                updated_ts, "content_kind_suggestion_dismissed", feed.created_at
            )
            dismiss_out, dismiss_val, dismiss_ts = merge_feed_field(
                field="content_kind_suggestion_dismissed",
                current_value=bool(feed.content_kind_suggestion_dismissed),
                stored_ts=dismiss_stored_ts,
                new_value=True,
                effective_ts=ts,
            )
            if dismiss_out == "applied":
                feed.content_kind_suggestion_dismissed = bool(dismiss_val)
                updated_ts["content_kind_suggestion_dismissed"] = dismiss_ts.isoformat()
                if feed.content_kind_suggestion_dismissed:
                    feed.suggested_content_kind = None
    elif field == "content_kind_suggestion_dismissed":
        feed.content_kind_suggestion_dismissed = bool(value)
        if feed.content_kind_suggestion_dismissed:
            feed.suggested_content_kind = None
    elif field in ("audio_policy.mode", "audio_policy.language", "audio_policy.keep_audio_days"):
        subkey = field.split(".", 1)[1]
        ap = dict(feed.audio_policy or DEFAULT_AUDIO_POLICY)
        ap[subkey] = value
        feed.audio_policy = ap

    updated_ts[field] = ts.isoformat()
    feed.field_updated_at = updated_ts
    feed.updated_at = server_now
    return should_poll


async def _apply_bulk_mark_read(
    session: AsyncSession,
    *,
    mutation: ItemMarkBulkReadMutation,
    effective_ts: datetime,
    server_now: datetime,
    current_epoch: uuid.UUID,
    active_category_ids: set[uuid.UUID],
    feeds_by_id: dict[uuid.UUID, Feed],
    items_by_id: dict[uuid.UUID, Item],
    staged_events: list[SyncEvent],
    prelocked_candidate_ids: Sequence[uuid.UUID] | None = None,
) -> tuple[
    Literal["applied", "superseded", "rejected"],
    str | None,
    int | None,
    Literal["item", "feed"] | None,
    SyncPushItemSnapshot | SyncPushFeedSnapshot | None,
]:
    if mutation.scope == "items":
        # True per-item LWW over state IN ('unread', 'read'); expired excluded (Q-2, RR-2)
        affected = 0
        for iid in dict.fromkeys(mutation.item_ids or ()):
            item = items_by_id.get(iid)
            if item is None or item.state not in ("unread", "read"):
                continue
            snap = ItemStateSnapshot(
                state=item.state,
                read_at=item.read_at,
                expired_at=item.expired_at,
                unexpired_at=item.unexpired_at,
                read_state_updated_at=item.read_state_updated_at,
            )
            merge_out, next_snap = merge_item_state(
                snap, new_state="read", effective_ts=effective_ts
            )
            if merge_out == "applied":
                item.state = next_snap.state
                item.read_at = next_snap.read_at
                item.unexpired_at = next_snap.unexpired_at
                item.read_state_updated_at = next_snap.read_state_updated_at
                item.updated_at = server_now
                staged_events.append(SyncEvent("item", item.id, "upsert"))
                affected += 1
        return "applied", None, affected, None, None

    # Scoped modes ('all', 'feed', 'category'): epoch guard first (P-11-F1)
    if mutation.epoch != current_epoch:
        return "rejected", "epoch_mismatch", None, None, None

    if mutation.scope == "feed":
        if mutation.feed_id not in feeds_by_id:
            return "rejected", "entity_not_found", None, None, None
    elif mutation.scope == "category" and mutation.category_id not in active_category_ids:
        return "rejected", "category_not_found", None, None, None

    # Flush any prior in-batch ORM mutations so Core UPDATE sees exact current item states
    if items_by_id:
        await session.flush()

    if not prelocked_candidate_ids:
        return "applied", None, 0, None, None

    conditions = _scoped_bulk_conditions(mutation, effective_ts=effective_ts)
    # Restrict UPDATE strictly to the §5.1 pre-locked candidate set (K-04)
    conditions.append(
        sa.text("items.id = ANY(CAST(:prelocked_ids AS uuid[]))").bindparams(
            prelocked_ids=list(prelocked_candidate_ids)
        )
    )

    update_stmt = (
        sa.update(Item)
        .where(*conditions)
        .values(
            state="read",
            read_at=effective_ts,
            read_state_updated_at=effective_ts,
            unexpired_at=None,
            updated_at=server_now,
        )
        .returning(Item.id)
    )
    updated_ids: list[uuid.UUID] = []

    def _collect_bulk_events(res: Any) -> list[SyncEvent]:
        ids = list(res.scalars().all())
        updated_ids.extend(ids)
        return [SyncEvent("item", iid, "upsert") for iid in ids]

    _, bulk_events = await execute_synced(session, update_stmt, _collect_bulk_events)
    staged_events.extend(bulk_events)

    # Keep any overlapping ORM-cached items in sync with the Core SQL UPDATE
    for iid in updated_ids:
        cached = items_by_id.get(iid)
        if cached is not None:
            session.expire(cached)
            refreshed = await session.get(Item, iid)
            if refreshed is not None:
                items_by_id[iid] = refreshed

    return "applied", None, len(updated_ids), None, None


async def sync_push(
    session: AsyncSession,
    *,
    device_id: uuid.UUID,
    request: SyncPushRequest,
    max_attempts: int = MAX_PUSH_RETRIES,
) -> SyncPushResponse:
    """Execute POST /api/v1/sync/push with bounded server-side transient-error retries (§6.7)."""
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await _execute_push_once(session, device_id=device_id, request=request)
        except (OperationalError, IntegrityError, DBAPIError) as exc:
            await session.rollback()
            if not _is_retryable_push_error(exc):
                raise
            last_exc = exc
            if attempt < max_attempts:
                await asyncio.sleep(random.uniform(RETRY_BACKOFF_MIN_S, RETRY_BACKOFF_MAX_S))  # noqa: S311

    raise PushTransientError(
        f"sync/push exhausted {max_attempts} retry attempts after transient DB error: {last_exc}"
    ) from last_exc


def coalesce_sync_events(events: Sequence[SyncEvent]) -> list[SyncEvent]:
    """Deduplicate SyncEvents preserving first-seen order."""
    return list(dict.fromkeys(events))
