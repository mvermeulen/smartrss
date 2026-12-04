"""Durable item_transcripts persistence, publisher-transcript cascade & summary hydration (1i).

Enforces parse-before-lock order (ID-10, L3/C1), non-clobbering local overrides (FR-AUD-03),
D7 FTS rebuilds, and D2 SyncLogWriter emission.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.db.models import (
    AppSettings,
    Feed,
    Item,
    ItemEnrichment,
    ItemTag,
    ItemTranscript,
    Job,
    Tag,
)
from smartrss.db.sync_log import SyncEvent
from smartrss.domain.audio_transcript import ParsedPublisherTranscript, parse_publisher_transcript
from smartrss.domain.clustering import ENRICHED_STATUSES
from smartrss.domain.digest import build_digest_entries_fts_text
from smartrss.search.fts import (
    load_research_source_titles_batch,
    rebuild_item_search_vector,
)


@dataclass(frozen=True, slots=True)
class PublisherTranscriptPersistResult:
    status: str  # "persisted" | "unchanged" | "skipped_local" | "skipped_disabled" | "not_found"
    transcript_id: uuid.UUID | None = None
    word_count: int = 0


def parse_best_publisher_transcript_sync(
    *,
    raw_summary: str | None,
    page_html: str | None,
    min_words: int = 200,
    max_segments: int = 5000,
    max_chars: int = 400_000,
) -> ParsedPublisherTranscript | None:
    """Parse raw_summary and page_html and return whichever yields more valid words (FR-AUD-03)."""
    cand_a = parse_publisher_transcript(
        raw_summary,
        min_words=min_words,
        max_segments=max_segments,
        max_chars=max_chars,
    )
    cand_b = parse_publisher_transcript(
        page_html,
        min_words=min_words,
        max_segments=max_segments,
        max_chars=max_chars,
    )
    if cand_a is None:
        return cand_b
    if cand_b is None:
        return cand_a
    return cand_b if cand_b.word_count > cand_a.word_count else cand_a


async def rebuild_item_fts_preserving_all(
    session: AsyncSession,
    item: Item,
    *,
    transcript_text: str | None,
    fts_language: str = "english",
) -> None:
    """Rebuild items.search_vector preserving enrichment, tags, research, digest & transcript."""
    enr = (
        await session.execute(
            sa.select(ItemEnrichment).where(
                ItemEnrichment.item_id == item.id,
                ItemEnrichment.is_current.is_(True),
            )
        )
    ).scalar_one_or_none()
    is_ok = enr is not None and enr.status in ENRICHED_STATUSES
    tag_slugs = list(
        (
            await session.execute(
                sa.select(Tag.slug)
                .join(ItemTag, ItemTag.tag_id == Tag.id)
                .where(ItemTag.item_id == item.id)
                .order_by(Tag.slug.asc())
            )
        )
        .scalars()
        .all()
    )
    inherited_map = (
        {item.id: enr.inherited_from_item_id}
        if (
            enr is not None and enr.status == "inherited" and enr.inherited_from_item_id is not None
        )
        else None
    )
    src_titles_map = await load_research_source_titles_batch(
        session, [item.id], inherited_from_by_item=inherited_map
    )
    await rebuild_item_search_vector(
        session,
        item_id=item.id,
        title=item.title,
        author=item.author,
        raw_summary=item.raw_summary,
        extracted_text=item.extracted_text if item.extraction_status == "ok" else None,
        tldr=enr.tldr if is_ok and enr is not None else None,
        takeaways=list(enr.takeaways or []) if is_ok and enr is not None else (),
        tags=tag_slugs,
        research_context=enr.research_context if is_ok and enr is not None else None,
        research_source_titles=src_titles_map.get(item.id, ()),
        digest_entries_text=(
            build_digest_entries_fts_text(enr.digest_entries) if is_ok and enr is not None else None
        ),
        transcript_text=transcript_text,
        fts_language=fts_language,
    )


async def persist_parsed_publisher_transcript_under_lock(
    session: AsyncSession,
    *,
    item: Item,
    feed: Feed,
    parsed: ParsedPublisherTranscript | None,
    language: str,
    now: datetime,
    fts_language: str = "english",
    rebuild_fts: bool = True,
) -> tuple[PublisherTranscriptPersistResult, list[SyncEvent]]:
    """Persist a pre-parsed publisher transcript under caller's Item FOR UPDATE lock (ID-10, D2).

    NEVER clobbers an existing `is_current=True` `source='local'` transcript.
    """
    if parsed is None:
        return PublisherTranscriptPersistResult(status="not_found"), []
    if not item.enclosure_url:
        return PublisherTranscriptPersistResult(status="skipped_disabled"), []
    if str((feed.audio_policy or {}).get("mode") or "on_demand") == "off":
        return PublisherTranscriptPersistResult(status="skipped_disabled"), []

    current = (
        await session.execute(
            sa.select(ItemTranscript)
            .where(ItemTranscript.item_id == item.id, ItemTranscript.is_current.is_(True))
            .with_for_update()
        )
    ).scalar_one_or_none()

    if current is not None and current.source == "local":
        return (
            PublisherTranscriptPersistResult(
                status="skipped_local",
                transcript_id=current.id,
                word_count=current.word_count,
            ),
            [],
        )

    new_hash = hashlib.sha256(parsed.text.encode("utf-8")).hexdigest()
    if current is not None and current.source == "publisher":
        old_hash = hashlib.sha256(current.text.encode("utf-8")).hexdigest()
        # II-05: Never version a byte-identical publisher transcript regardless of status
        if old_hash == new_hash:
            return (
                PublisherTranscriptPersistResult(
                    status="unchanged",
                    transcript_id=current.id,
                    word_count=current.word_count,
                ),
                [],
            )
        current.is_current = False
        await session.flush()

    tr = ItemTranscript(
        id=uuid.uuid4(),
        item_id=item.id,
        audio_asset_id=None,
        is_current=True,
        source="publisher",
        engine="publisher",
        model=None,
        engine_build=None,
        vad_enabled=None,
        language=language,
        audio_duration_s=parsed.audio_duration_s,
        transcribe_wall_ms=None,
        word_count=parsed.word_count,
        char_count=parsed.char_count,
        segment_count=parsed.segment_count,
        text=parsed.text,
        segments=parsed.segments,
        quality_flags=parsed.quality_flags,
        created_at=now,
    )
    session.add(tr)

    # II-05: Never overwrite transcript_status while an active audio job owns the transition
    has_active_audio_job = (
        await session.execute(
            sa.select(Job.id)
            .where(
                Job.item_id == item.id,
                Job.job_type.in_(("fetch_audio", "transcribe_audio")),
                Job.status.in_(("queued", "running")),
            )
            .limit(1)
        )
    ).scalar_one_or_none() is not None
    if not has_active_audio_job:
        item.transcript_status = "ready"
        item.transcript_error = None
    item.updated_at = now
    await session.flush()

    if rebuild_fts:
        await rebuild_item_fts_preserving_all(
            session, item, transcript_text=tr.text, fts_language=fts_language
        )

    return (
        PublisherTranscriptPersistResult(
            status="persisted",
            transcript_id=tr.id,
            word_count=tr.word_count,
        ),
        [SyncEvent("item", item.id, "upsert")],
    )


async def try_parse_and_persist_publisher_transcript(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    page_html: str | None = None,
    fts_language: str = "english",
) -> tuple[PublisherTranscriptPersistResult, list[SyncEvent]]:
    """Parse publisher transcript off the event loop BEFORE taking Item FOR UPDATE (ID-10, L3/C1).

    Caller owns `sync_log.record(session, events)` and `session.commit()`.
    """
    snap = (
        await session.execute(
            sa.select(
                Item.id,
                Item.enclosure_url,
                Item.raw_summary,
                Item.extracted_html,
                Feed.audio_policy,
            )
            .join(Feed, Feed.id == Item.feed_id)
            .where(Item.id == item_id)
        )
    ).one_or_none()
    if snap is None or not snap.enclosure_url:
        return PublisherTranscriptPersistResult(status="skipped_disabled"), []
    if str((snap.audio_policy or {}).get("mode") or "on_demand") == "off":
        return PublisherTranscriptPersistResult(status="skipped_disabled"), []

    app_settings = await session.get(AppSettings, 1)
    audio_enabled = bool(app_settings.audio_enabled) if app_settings is not None else True
    prefer_pub = (
        bool(app_settings.audio_prefer_publisher_transcript) if app_settings is not None else True
    )
    if not audio_enabled or not prefer_pub:
        return PublisherTranscriptPersistResult(status="skipped_disabled"), []

    min_words = (
        int(app_settings.audio_publisher_transcript_min_words) if app_settings is not None else 200
    )
    max_segments = (
        int(app_settings.audio_transcript_max_segments) if app_settings is not None else 5000
    )
    max_chars = (
        int(app_settings.audio_transcript_max_chars) if app_settings is not None else 400_000
    )
    default_lang = str(app_settings.audio_default_language) if app_settings is not None else "en"
    eff_lang = str((snap.audio_policy or {}).get("language") or default_lang)

    html_candidate = page_html if page_html is not None else snap.extracted_html
    # Strict parse-before-lock (ID-10, L3/C1)
    parsed = await asyncio.to_thread(
        parse_best_publisher_transcript_sync,
        raw_summary=snap.raw_summary,
        page_html=html_candidate,
        min_words=min_words,
        max_segments=max_segments,
        max_chars=max_chars,
    )
    if parsed is None:
        return PublisherTranscriptPersistResult(status="not_found"), []

    # Re-read under Item FOR UPDATE and verify policy/enclosure did not change concurrently
    item_row = (
        await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
    ).scalar_one_or_none()
    if item_row is None:
        return PublisherTranscriptPersistResult(status="not_found"), []
    feed_row = await session.get(Feed, item_row.feed_id)
    if feed_row is None:
        return PublisherTranscriptPersistResult(status="not_found"), []
    now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

    return await persist_parsed_publisher_transcript_under_lock(
        session,
        item=item_row,
        feed=feed_row,
        parsed=parsed,
        language=eff_lang,
        now=now,
        fts_language=fts_language,
    )


async def load_current_transcript_summaries_batch(
    session: AsyncSession,
    items_info: Sequence[tuple[uuid.UUID, str | None, str, str | None]],
) -> dict[uuid.UUID, dict[str, Any] | None]:
    """Batch-hydrate compact ItemTranscriptSummaryDTO dicts (zero full text/segments, FR-AUD-08).

    `items_info` tuples: `(item_id, enclosure_url, transcript_status, transcript_error)`.
    Returns None for non-audio items with no transcript and status == 'none'.
    """
    if not items_info:
        return {}
    item_ids = [row[0] for row in items_info]
    tr_by_item: dict[uuid.UUID, tuple[str, int, str]] = {}
    for start in range(0, len(item_ids), 500):
        chunk = item_ids[start : start + 500]
        rows = (
            await session.execute(
                sa.select(
                    ItemTranscript.item_id,
                    ItemTranscript.source,
                    ItemTranscript.word_count,
                    ItemTranscript.language,
                ).where(
                    ItemTranscript.item_id == sa.any_(sa.cast(chunk, sa.ARRAY(sa.UUID()))),
                    ItemTranscript.is_current.is_(True),
                )
            )
        ).all()
        for iid, src, wc, lang in rows:
            tr_by_item[iid] = (src, int(wc or 0), lang)

    result: dict[uuid.UUID, dict[str, Any] | None] = {}
    for iid, enclosure_url, status, err in items_info:
        tr = tr_by_item.get(iid)
        if tr is None and enclosure_url is None and status == "none":
            result[iid] = None
            continue
        if tr is not None:
            result[iid] = {
                "has_transcript": True,
                "source": tr[0],
                "word_count": tr[1],
                "language": tr[2],
                "status": status,
                "error_summary": err,
            }
        else:
            result[iid] = {
                "has_transcript": False,
                "source": None,
                "word_count": None,
                "language": None,
                "status": status,
                "error_summary": err,
            }
    return result
