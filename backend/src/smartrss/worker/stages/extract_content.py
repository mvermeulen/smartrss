"""Full-text article fetch & isolated HTML extraction (extract_content, §9.2, 1d §6.2, Y-05)."""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.config import get_settings
from smartrss.db.models import AppSettings, Feed, Item, ItemEmbedding, ItemEnrichment, ItemTag, Tag
from smartrss.db.sync_log import SyncEvent, execute_synced, sync_log
from smartrss.domain.clustering import ENRICHED_STATUSES
from smartrss.domain.digest import build_digest_entries_fts_text
from smartrss.domain.fts_text import strip_html_to_plain_text
from smartrss.domain.url_canon import compute_body_hash, compute_text_hash, extract_url_host
from smartrss.extract.client import extract_html_isolated
from smartrss.extract.runner import (
    MAX_DIGEST_EXTRACTED_LINKS,
    MAX_DIGEST_EXTRACTED_LINKS_BYTES,
    MAX_DIGEST_HTML_BYTES,
)
from smartrss.jobs.locks import advisory_xact_lock
from smartrss.jobs.queue import (
    DEFAULT_CLUSTER_MAX_ATTEMPTS,
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    enqueue_or_mark_rerun,
)
from smartrss.search.fts import rebuild_item_search_vector
from smartrss.security.safe_http import (
    DomainRateLimiter,
    ResponseTooLargeError,
    SafeHttpClient,
    SafeHttpError,
    SSRFBlockedError,
    TooManyRedirectsError,
    UnsupportedEncodingError,
)

logger = logging.getLogger(__name__)

MAX_ARTICLE_BYTES = 5_000_000
MIN_EXTRACTED_CHARS = 100
DEFAULT_BOILERPLATE_WINDOW_HOURS = 72
_BOILERPLATE_LOCK_PREFIX = 0x5352_1000_0000_0000
HTML_MEDIA_TYPES: frozenset[str] = frozenset({"text/html", "application/xhtml+xml"})
_CHARSET_RE = re.compile(r"charset=([^\s;]+)", re.IGNORECASE)


class TransientExtractionError(RuntimeError):
    """Retryable transient HTTP/network failure during article extraction."""


@dataclass(frozen=True, slots=True)
class ExtractContentOutcome:
    metric_status: str  # "ok" | "skipped"
    extraction_status: str
    boilerplate_downgraded_peers: int = 0


@dataclass(frozen=True, slots=True)
class BoilerplateRepairResult:
    """Summary returned by repair_duplicate_extracted_bodies (Y-05)."""

    duplicate_hashes_found: int
    items_downgraded: int
    recluster_enqueued: int


def _boilerplate_lock_key(body_hash: str) -> int:
    """Derive a deterministic positive signed-64-bit advisory lock key for a body hash."""
    return _BOILERPLATE_LOCK_PREFIX | (int(body_hash[:12], 16) & 0x0FFF_FFFF_FFFF)


def _is_html_content_type(content_type: str | None) -> bool:
    if not content_type:
        return True  # Some servers omit Content-Type on HTML pages
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type in HTML_MEDIA_TYPES


def _prepare_html_input(body: bytes, content_type: str | None) -> str | bytes:
    """Decode HTML if HTTP header specifies a valid charset; else pass raw bytes so
    trafilatura can sniff <meta charset> / BOM / encoding directly (I-06)."""
    if content_type:
        match = _CHARSET_RE.search(content_type)
        if match:
            encoding = match.group(1).strip("\"'")
            try:
                return body.decode(encoding, errors="replace")
            except LookupError:
                pass
    return body


async def _rebuild_item_fts_preserving_enrichment(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    title: str,
    author: str | None,
    raw_summary: str | None,
    extracted_text: str | None,
) -> None:
    """Rebuild item FTS vector while preserving any existing current enrichment & tags (§7.2)."""
    cur_enr = (
        await session.execute(
            sa.select(
                ItemEnrichment.tldr,
                ItemEnrichment.takeaways,
                ItemEnrichment.research_context,
                ItemEnrichment.digest_entries,
                ItemEnrichment.status,
                ItemEnrichment.inherited_from_item_id,
            ).where(
                ItemEnrichment.item_id == item_id,
                ItemEnrichment.is_current.is_(True),
                ItemEnrichment.status.in_(ENRICHED_STATUSES),
            )
        )
    ).one_or_none()
    tag_slugs = list(
        (
            await session.execute(
                sa.select(Tag.slug)
                .join(ItemTag, ItemTag.tag_id == Tag.id)
                .where(ItemTag.item_id == item_id)
                .order_by(Tag.slug.asc())
            )
        )
        .scalars()
        .all()
    )
    from smartrss.search.fts import load_research_source_titles_batch

    inherited_map = (
        {item_id: cur_enr.inherited_from_item_id}
        if cur_enr is not None
        and cur_enr.status == "inherited"
        and cur_enr.inherited_from_item_id is not None
        else None
    )
    titles_map = await load_research_source_titles_batch(
        session, [item_id], inherited_from_by_item=inherited_map
    )
    await rebuild_item_search_vector(
        session,
        item_id=item_id,
        title=title,
        author=author,
        raw_summary=raw_summary,
        extracted_text=extracted_text,
        tldr=cur_enr.tldr if cur_enr is not None else None,
        takeaways=list(cur_enr.takeaways) if cur_enr is not None and cur_enr.takeaways else (),
        tags=tag_slugs,
        research_context=cur_enr.research_context if cur_enr is not None else None,
        research_source_titles=titles_map.get(item_id, ()),
        digest_entries_text=(
            build_digest_entries_fts_text(cur_enr.digest_entries) if cur_enr is not None else None
        ),
        fts_language=get_settings().fts_language,
    )


async def _downgrade_boilerplate_holders(
    session: AsyncSession,
    *,
    locked_items: list[Item],
    now: datetime,
    run_id: uuid.UUID | None = None,
) -> tuple[list[SyncEvent], int, int]:
    """Downgrade locked 'ok' items holding shared boilerplate text to 'fallback_rss' (Y-05).

    Caller MUST already hold FOR UPDATE row locks on locked_items in strict id ASC order.
    Preserves extracted_body_hash (so future items matching the same boilerplate are still caught)
    and never touches cluster_exclusions (user splits survive repair).
    """
    ok_items = [it for it in locked_items if it.extraction_status == "ok"]
    if not ok_items:
        return [], 0, 0

    feed_ids = sorted({it.feed_id for it in ok_items})
    feed_status_rows = (
        await session.execute(sa.select(Feed.id, Feed.status).where(Feed.id.in_(feed_ids)))
    ).all()
    feed_status_by_id = {fid: status for fid, status in feed_status_rows}

    ok_ids = [it.id for it in ok_items]
    enriched_ids = set(
        (
            await session.execute(
                sa.select(ItemEnrichment.item_id).where(
                    ItemEnrichment.item_id.in_(ok_ids),
                    ItemEnrichment.is_current.is_(True),
                    ItemEnrichment.status.in_(ENRICHED_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )

    events: list[SyncEvent] = []
    downgraded_count = 0
    recluster_enqueued = 0

    for item in ok_items:
        fallback_hash = compute_text_hash(item.title, item.raw_summary)

        def _item_upsert_evt(_res: object, _iid: uuid.UUID = item.id) -> list[SyncEvent]:
            return [SyncEvent("item", _iid, "upsert")]

        _, evs = await execute_synced(
            session,
            sa.update(Item)
            .where(Item.id == item.id)
            .values(
                extraction_status="fallback_rss",
                extracted_text=None,
                extracted_html=None,
                page_paywall_detected=False,
                extracted_links=[],
                content_hash=fallback_hash,
                updated_at=now,
            ),
            _item_upsert_evt,
        )
        events.extend(evs)
        downgraded_count += 1

        # Remove stale boilerplate embeddings immediately so no other item matches them
        await session.execute(sa.delete(ItemEmbedding).where(ItemEmbedding.item_id == item.id))

        await _rebuild_item_fts_preserving_enrichment(
            session,
            item_id=item.id,
            title=item.title,
            author=item.author,
            raw_summary=item.raw_summary,
            extracted_text=None,
        )

        feed_status = feed_status_by_id.get(item.feed_id)
        if feed_status == "active" and item.state in ("unread", "read"):
            should_enrich = (item.state == "unread") or (item.id in enriched_ids)
            await enqueue_or_mark_rerun(
                session,
                job_type="cluster_item",
                dedupe_key=f"item:{item.id}",
                feed_id=item.feed_id,
                item_id=item.id,
                run_id=run_id,
                priority=30,
                max_attempts=DEFAULT_CLUSTER_MAX_ATTEMPTS,
                payload={
                    "is_backfill": False,
                    "chain_enrich": should_enrich,
                    "force_enrich": should_enrich,
                    "detach_stale_cluster": True,
                },
                bump_existing=True,
            )
            recluster_enqueued += 1
        elif feed_status == "muted" and item.state == "read":
            await enqueue_or_mark_rerun(
                session,
                job_type="cluster_item",
                dedupe_key=f"item:{item.id}",
                feed_id=item.feed_id,
                item_id=item.id,
                run_id=run_id,
                priority=50,
                max_attempts=DEFAULT_CLUSTER_MAX_ATTEMPTS,
                payload={
                    "is_backfill": False,
                    "chain_enrich": False,
                    "detach_stale_cluster": True,
                },
                bump_existing=True,
            )
            recluster_enqueued += 1

    return events, downgraded_count, recluster_enqueued


async def _set_extraction_status(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    extraction_status: str,
    extracted_text: str | None = None,
    extracted_html: str | None = None,
    page_paywall_detected: bool | None = None,
    extracted_body_hash: str | None = None,
    extracted_links: list[dict[str, str]] | None = None,
    clear_extracted_text: bool = False,
    content_hash: str | None = None,
    is_backfill: bool = False,
    force_enrich: bool = False,
    run_id: uuid.UUID | None = None,
    on_before_enqueue_enrich: object | None = None,
    extra_events: list[SyncEvent] | None = None,
) -> None:
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "extraction_status": extraction_status,
        "updated_at": now,
    }
    if extracted_text is not None:
        values["extracted_text"] = extracted_text
    elif clear_extracted_text:
        values["extracted_text"] = None
    if extracted_html is not None:
        values["extracted_html"] = extracted_html
    elif clear_extracted_text:
        values["extracted_html"] = None
    if page_paywall_detected is not None:
        values["page_paywall_detected"] = page_paywall_detected
    elif clear_extracted_text:
        values["page_paywall_detected"] = False
    if extracted_links is not None:
        values["extracted_links"] = extracted_links
    elif clear_extracted_text:
        values["extracted_links"] = []
    if extracted_body_hash is not None:
        values["extracted_body_hash"] = extracted_body_hash
    if content_hash is not None:
        values["content_hash"] = content_hash

    # Lock order: items (UPDATE lock) -> jobs (enqueue_or_mark_rerun) -> sync_state (W-03)
    _, events = await execute_synced(
        session,
        sa.update(Item).where(Item.id == item_id).values(**values),
        lambda _res: [SyncEvent("item", item_id, "upsert")],
    )
    if extra_events:
        events = [*extra_events, *events]

    item_feed = (
        await session.execute(
            sa.select(
                Item.feed_id,
                Item.state,
                Item.title,
                Item.author,
                Item.raw_summary,
                Feed.status.label("feed_status"),
            )
            .join(Feed, Feed.id == Item.feed_id)
            .where(Item.id == item_id)
        )
    ).one_or_none()

    if item_feed is not None and (
        (extraction_status == "ok" and extracted_text is not None) or clear_extracted_text
    ):
        await _rebuild_item_fts_preserving_enrichment(
            session,
            item_id=item_id,
            title=item_feed.title,
            author=item_feed.author,
            raw_summary=item_feed.raw_summary,
            extracted_text=extracted_text if extraction_status == "ok" else None,
        )

    if callable(on_before_enqueue_enrich):
        await on_before_enqueue_enrich()

    # Chain extract_content -> cluster_item -> enrich_item for active/unread & muted/read (J-02)
    if item_feed is not None and (
        (item_feed.feed_status == "active" and item_feed.state == "unread")
        or (item_feed.feed_status == "muted" and item_feed.state == "read")
    ):
        cluster_payload: dict[str, object] = {"is_backfill": is_backfill, "chain_enrich": True}
        if force_enrich:
            cluster_payload["force_enrich"] = True
        await enqueue_or_mark_rerun(
            session,
            job_type="cluster_item",
            dedupe_key=f"item:{item_id}",
            feed_id=item_feed.feed_id,
            item_id=item_id,
            run_id=run_id,
            priority=30 if force_enrich else (90 if is_backfill else 50),
            max_attempts=DEFAULT_CLUSTER_MAX_ATTEMPTS,
            payload=cluster_payload,
            bump_existing=force_enrich or not is_backfill,
        )
    elif (
        force_enrich
        and item_feed is not None
        and item_feed.feed_status == "active"
        and item_feed.state == "read"
    ):
        # 1h §4.3 (GD-15 parity): reprocess-digest chains priority-30 enrich even for read items
        await enqueue_or_mark_rerun(
            session,
            job_type="enrich_item",
            dedupe_key=f"item:{item_id}",
            feed_id=item_feed.feed_id,
            item_id=item_id,
            run_id=run_id,
            priority=30,
            max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
            payload={"is_backfill": False, "force": True},
            bump_existing=True,
        )

    await sync_log.record(session, events)


async def mark_extract_content_failed(
    session_factory: async_sessionmaker[AsyncSession],
    item_id: uuid.UUID,
    *,
    is_backfill: bool = False,
    force_enrich: bool = False,
    run_id: uuid.UUID | None = None,
) -> None:
    """Final-attempt / reaper dead-letter hook: set extraction_status='failed' & chain enrich."""
    async with session_factory() as session:
        exists = (
            await session.execute(sa.select(Item.id).where(Item.id == item_id))
        ).scalar_one_or_none()
        if exists is None:
            return
        await _set_extraction_status(
            session,
            item_id=item_id,
            extraction_status="failed",
            clear_extracted_text=True,
            is_backfill=is_backfill,
            force_enrich=force_enrich,
            run_id=run_id,
        )
        await session.commit()


async def run_extract_content(
    session_factory: async_sessionmaker[AsyncSession],
    http_client: SafeHttpClient,
    rate_limiter: DomainRateLimiter,
    *,
    item_id: uuid.UUID,
    is_backfill: bool = False,
    force_enrich: bool = False,
    run_id: uuid.UUID | None = None,
) -> ExtractContentOutcome:
    """Execute full-text fetch + isolated HTML extraction for a single item."""
    async with session_factory() as session:
        row = (
            await session.execute(
                sa.select(
                    Item.id,
                    Item.feed_id,
                    Item.raw_url,
                    Item.canonical_url,
                    Item.title,
                    Item.raw_summary,
                    Item.enclosure_url,
                    Item.fetched_at,
                    Feed.fetch_full_text,
                    Feed.content_kind,
                    Feed.status.label("feed_status"),
                    Feed.content_kind_suggestion_dismissed,
                )
                .join(Feed, Feed.id == Item.feed_id)
                .where(Item.id == item_id)
            )
        ).one_or_none()

    if row is None:
        return ExtractContentOutcome(metric_status="skipped", extraction_status="failed")

    if not row.fetch_full_text:
        async with session_factory() as session:
            await _set_extraction_status(
                session,
                item_id=item_id,
                extraction_status="fallback_rss",
                clear_extracted_text=True,
                is_backfill=is_backfill,
                force_enrich=force_enrich,
                run_id=run_id,
            )
            await session.commit()
        return ExtractContentOutcome(metric_status="ok", extraction_status="fallback_rss")

    host = urlsplit(row.raw_url).hostname
    slot = await rate_limiter.acquire_slot(host)
    async with slot:
        try:
            fetch_result = await http_client.fetch(row.raw_url, max_bytes=MAX_ARTICLE_BYTES)
        except (
            SSRFBlockedError,
            UnsupportedEncodingError,
            ResponseTooLargeError,
            TooManyRedirectsError,
        ):
            async with session_factory() as session:
                await _set_extraction_status(
                    session,
                    item_id=item_id,
                    extraction_status="fallback_rss",
                    clear_extracted_text=True,
                    is_backfill=is_backfill,
                    force_enrich=force_enrich,
                    run_id=run_id,
                )
                await session.commit()
            return ExtractContentOutcome(metric_status="ok", extraction_status="fallback_rss")
        except (SafeHttpError, TimeoutError, httpx.HTTPError, OSError) as exc:
            raise TransientExtractionError(f"{type(exc).__name__}: {exc}") from exc

    status_code = fetch_result.status_code
    if 400 <= status_code < 500:
        async with session_factory() as session:
            await _set_extraction_status(
                session,
                item_id=item_id,
                extraction_status="fallback_rss",
                clear_extracted_text=True,
                is_backfill=is_backfill,
                force_enrich=force_enrich,
                run_id=run_id,
            )
            await session.commit()
        return ExtractContentOutcome(metric_status="ok", extraction_status="fallback_rss")

    if status_code >= 500 or status_code < 200 or status_code >= 300:
        raise TransientExtractionError(f"HTTP {status_code} fetching {row.raw_url}")

    if not _is_html_content_type(fetch_result.content_type):
        async with session_factory() as session:
            await _set_extraction_status(
                session,
                item_id=item_id,
                extraction_status="fallback_rss",
                clear_extracted_text=True,
                is_backfill=is_backfill,
                force_enrich=force_enrich,
                run_id=run_id,
            )
            await session.commit()
        return ExtractContentOutcome(metric_status="ok", extraction_status="fallback_rss")

    is_digest_mode = row.content_kind in ("digest", "podcast")
    html_input = _prepare_html_input(fetch_result.body_bytes, fetch_result.content_type)
    if is_digest_mode:
        extracted = await extract_html_isolated(
            url=fetch_result.final_url,
            html=html_input,
            base_url=fetch_result.headers.get("content-location") or fetch_result.final_url,
            extract_links=True,
            max_links=MAX_DIGEST_EXTRACTED_LINKS,
            max_links_bytes=MAX_DIGEST_EXTRACTED_LINKS_BYTES,
            preserve_link_order=True,
            keep_digest_html=True,
            max_digest_html_bytes=MAX_DIGEST_HTML_BYTES,
        )
    else:
        extracted = await extract_html_isolated(
            url=fetch_result.final_url,
            html=html_input,
            base_url=fetch_result.headers.get("content-location") or fetch_result.final_url,
            extract_links=True,
        )

    should_check_link_only_suggestion = False
    async with session_factory() as session:
        if extracted.ok and extracted.text and len(extracted.text.strip()) >= MIN_EXTRACTED_CHARS:
            # 1h §4.3 (HD-04-F1): Short-extraction fallback for digest/podcast feeds preserving
            # page_paywall_detected from raw fetched HTML
            if is_digest_mode:
                raw_plain_len = len(strip_html_to_plain_text(row.raw_summary))
                if raw_plain_len >= 1_000 and len(extracted.text) < int(raw_plain_len * 0.30):
                    fallback_hash = compute_text_hash(row.title, row.raw_summary)
                    await _set_extraction_status(
                        session,
                        item_id=item_id,
                        extraction_status="fallback_rss",
                        clear_extracted_text=True,
                        page_paywall_detected=extracted.page_paywall_detected,
                        content_hash=fallback_hash,
                        is_backfill=is_backfill,
                        force_enrich=force_enrich,
                        run_id=run_id,
                    )
                    await session.commit()
                    return ExtractContentOutcome(
                        metric_status="ok",
                        extraction_status="fallback_rss",
                    )

            body_hash = compute_body_hash(extracted.text)
            if body_hash is not None:
                # Serialize boilerplate detection per body_hash before acquiring any row locks
                await advisory_xact_lock(session, _boilerplate_lock_key(body_hash))
                settings_row = await session.get(AppSettings, 1)
                window_hours = (
                    int(settings_row.cluster_window_hours)
                    if settings_row is not None
                    else DEFAULT_BOILERPLATE_WINDOW_HOURS
                )
                window_delta = timedelta(hours=window_hours)
                current_host = extract_url_host(row.canonical_url)

                candidate_peers = (
                    await session.execute(
                        sa.select(
                            Item.id,
                            Item.feed_id,
                            Item.canonical_url,
                            Item.extraction_status,
                        ).where(
                            Item.extracted_body_hash == body_hash,
                            Item.id != item_id,
                            Item.canonical_url != row.canonical_url,
                            Item.fetched_at >= row.fetched_at - window_delta,
                            Item.fetched_at <= row.fetched_at + window_delta,
                        )
                    )
                ).all()

                matching_peers = [
                    p
                    for p in candidate_peers
                    if p.feed_id == row.feed_id
                    or (
                        current_host is not None
                        and extract_url_host(p.canonical_url) == current_host
                    )
                ]

                if matching_peers:
                    now = datetime.now(UTC)
                    ok_peer_ids = [p.id for p in matching_peers if p.extraction_status == "ok"]
                    # Lock current item + any earlier 'ok' holders in strict id ASC order (C10)
                    all_lock_ids = sorted({item_id, *ok_peer_ids})
                    locked_rows = (
                        (
                            await session.execute(
                                sa.select(Item)
                                .where(Item.id.in_(all_lock_ids))
                                .order_by(Item.id.asc())
                                .with_for_update()
                            )
                        )
                        .scalars()
                        .all()
                    )
                    peer_items = [it for it in locked_rows if it.id != item_id]
                    downgrade_events, downgraded_count, _ = await _downgrade_boilerplate_holders(
                        session,
                        locked_items=peer_items,
                        now=now,
                        run_id=run_id,
                    )
                    logger.warning(
                        "extract_content_boilerplate_detected",
                        extra={
                            "item_id": str(item_id),
                            "feed_id": str(row.feed_id),
                            "body_hash": body_hash[:16],
                            "downgraded_peers": downgraded_count,
                        },
                    )
                    fallback_hash = compute_text_hash(row.title, row.raw_summary)
                    await _set_extraction_status(
                        session,
                        item_id=item_id,
                        extraction_status="fallback_rss",
                        extracted_body_hash=body_hash,
                        clear_extracted_text=True,
                        content_hash=fallback_hash,
                        is_backfill=is_backfill,
                        force_enrich=force_enrich,
                        run_id=run_id,
                        extra_events=downgrade_events,
                    )
                    await session.commit()
                    return ExtractContentOutcome(
                        metric_status="ok",
                        extraction_status="fallback_rss",
                        boilerplate_downgraded_peers=downgraded_count,
                    )

            new_content_hash = compute_text_hash(row.title, extracted.text)
            await _set_extraction_status(
                session,
                item_id=item_id,
                extraction_status="ok",
                extracted_text=extracted.text,
                extracted_html=extracted.sanitized_html if is_digest_mode else None,
                page_paywall_detected=(
                    extracted.page_paywall_detected if is_digest_mode else False
                ),
                extracted_body_hash=body_hash,
                extracted_links=list(extracted.links),
                content_hash=new_content_hash,
                is_backfill=is_backfill,
                force_enrich=force_enrich,
                run_id=run_id,
            )
            await session.commit()
            should_check_link_only_suggestion = (
                row.content_kind == "article"
                and row.feed_status == "active"
                and not row.content_kind_suggestion_dismissed
                and not (row.raw_summary or "").strip()
                and bool(extracted.links)
            )
        else:
            await _set_extraction_status(
                session,
                item_id=item_id,
                extraction_status="fallback_rss",
                clear_extracted_text=True,
                page_paywall_detected=(
                    extracted.page_paywall_detected if is_digest_mode else False
                ),
                is_backfill=is_backfill,
                force_enrich=force_enrich,
                run_id=run_id,
            )
            await session.commit()
            return ExtractContentOutcome(metric_status="ok", extraction_status="fallback_rss")

    if should_check_link_only_suggestion:
        from smartrss.worker.stages.poll_feed import maybe_update_feed_content_kind_suggestion

        await maybe_update_feed_content_kind_suggestion(session_factory, row.feed_id)

    # 1i FR-AUD-03 (ID-10): Parse publisher transcript from fetched page HTML for ALL audio items
    # regardless of content_kind (strict parse-before-lock in try_parse_and_persist_publisher...)
    if row.enclosure_url:
        from smartrss.audio.transcript_store import try_parse_and_persist_publisher_transcript

        page_html_str = (
            html_input.decode("utf-8", errors="replace")
            if isinstance(html_input, bytes)
            else html_input
        )
        try:
            async with session_factory() as pub_session:
                _pub_res, pub_events = await try_parse_and_persist_publisher_transcript(
                    pub_session,
                    item_id=item_id,
                    page_html=page_html_str,
                    fts_language=get_settings().fts_language,
                )
                if pub_events:
                    await sync_log.record(pub_session, pub_events)
                await pub_session.commit()
        except Exception:
            logger.warning(
                "Publisher transcript parse failed during extract_content",
                extra={"item_id": str(item_id)},
                exc_info=True,
            )

    return ExtractContentOutcome(metric_status="ok", extraction_status="ok")


async def repair_duplicate_extracted_bodies(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int | None = None,
) -> BoilerplateRepairResult:
    """Detect and downgrade previously-stored duplicate-body 'ok' items (Y-05 repair).

    Idempotent: downgrades affected items to 'fallback_rss', clears extracted_text and stale
    item_embeddings, rebuilds FTS, emits sync upserts, and enqueues re-clustering + re-enrichment
    while preserving all cluster_exclusions rows (user splits survive repair).
    """
    async with session_factory() as session:
        if window_hours is None:
            settings_row = await session.get(AppSettings, 1)
            eff_window_hours = (
                int(settings_row.cluster_window_hours)
                if settings_row is not None
                else DEFAULT_BOILERPLATE_WINDOW_HOURS
            )
        else:
            eff_window_hours = int(window_hours)

        # Fast indexed scan: only hashes appearing across >=2 canonical URLs with at least one 'ok'
        dup_rows = (
            await session.execute(
                sa.text(
                    """
                    SELECT extracted_body_hash
                    FROM items
                    WHERE extracted_body_hash IS NOT NULL
                    GROUP BY extracted_body_hash
                    HAVING COUNT(DISTINCT canonical_url) >= 2
                       AND BOOL_OR(extraction_status = 'ok')
                    ORDER BY extracted_body_hash ASC
                    """
                )
            )
        ).all()
        dup_hashes: list[str] = [str(r[0]) for r in dup_rows]

    if not dup_hashes:
        return BoilerplateRepairResult(
            duplicate_hashes_found=0,
            items_downgraded=0,
            recluster_enqueued=0,
        )

    window_seconds = eff_window_hours * 3600.0
    total_hashes_matched = 0
    total_downgraded = 0
    total_recluster = 0

    for body_hash in dup_hashes:
        async with session_factory() as session:
            await advisory_xact_lock(session, _boilerplate_lock_key(body_hash))
            group_rows = (
                await session.execute(
                    sa.select(
                        Item.id,
                        Item.feed_id,
                        Item.canonical_url,
                        Item.extraction_status,
                        Item.fetched_at,
                    )
                    .where(Item.extracted_body_hash == body_hash)
                    .order_by(Item.id.asc())
                )
            ).all()

            hosts_by_id = {r.id: extract_url_host(r.canonical_url) for r in group_rows}
            to_downgrade_ids: list[uuid.UUID] = []
            for a in group_rows:
                if a.extraction_status != "ok":
                    continue
                host_a = hosts_by_id[a.id]
                has_peer = any(
                    b.id != a.id
                    and b.canonical_url != a.canonical_url
                    and (
                        b.feed_id == a.feed_id
                        or (host_a is not None and hosts_by_id[b.id] == host_a)
                    )
                    and abs((a.fetched_at - b.fetched_at).total_seconds()) <= window_seconds
                    for b in group_rows
                )
                if has_peer:
                    to_downgrade_ids.append(a.id)

            if not to_downgrade_ids:
                continue

            total_hashes_matched += 1
            locked_items = (
                (
                    await session.execute(
                        sa.select(Item)
                        .where(Item.id.in_(sorted(to_downgrade_ids)))
                        .order_by(Item.id.asc())
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            now = datetime.now(UTC)
            events, downgraded, enqueued = await _downgrade_boilerplate_holders(
                session,
                locked_items=list(locked_items),
                now=now,
            )
            if events:
                await sync_log.record(session, events)
            await session.commit()
            total_downgraded += downgraded
            total_recluster += enqueued

    return BoilerplateRepairResult(
        duplicate_hashes_found=total_hashes_matched,
        items_downgraded=total_downgraded,
        recluster_enqueued=total_recluster,
    )
