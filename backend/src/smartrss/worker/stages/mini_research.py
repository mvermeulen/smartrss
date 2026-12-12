"""Bounded, sandboxed mini_research worker stage and chain_research_or_enrich helper (1f §6)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.config import get_settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    Item,
    ItemEnrichment,
    ItemTag,
    Job,
    ResearchSource,
    StageMetric,
    Tag,
)
from smartrss.db.sync_log import SyncEvent, execute_synced, sync_log
from smartrss.domain.clustering import ENRICHED_STATUSES, has_distinct_commentary
from smartrss.domain.digest import build_digest_entries_fts_text
from smartrss.domain.research import (
    ExtractedLink,
    ResearchCandidate,
    TriggerReason,
    classify_arxiv_url_variant,
    compute_per_item_deadline_seconds,
    compute_research_sources_fingerprint,
    compute_source_wall_timeout_seconds,
    discover_candidates,
    discover_entry_candidates,
    discover_hop2_candidate,
    effective_max_hops_for,
    extract_arxiv_paper_id,
    extract_links_from_summary_html,
    sanitize_research_error,
    should_auto_research_async,
)
from smartrss.domain.url_canon import canonicalize_url, compute_body_hash
from smartrss.extract.client import extract_html_isolated, extract_pdf_isolated
from smartrss.jobs.queue import (
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    DEFAULT_RESEARCH_MAX_ATTEMPTS,
    enqueue_or_mark_rerun,
    enqueue_or_merge_research_job,
    release_job_without_attempt,
)
from smartrss.search.fts import load_research_source_titles_batch, rebuild_item_search_vector
from smartrss.security.safe_http import (
    DomainRateLimiter,
    ResponseTooLargeError,
    SafeHttpClient,
    SafeHttpError,
    SSRFBlockedError,
    SSRFFetchTimeoutError,
    TooManyRedirectsError,
    UnsupportedEncodingError,
    UnsupportedMediaTypeError,
    parse_media_type,
)

logger = logging.getLogger(__name__)

RESEARCH_CACHE_DAYS = 7
RESEARCH_TRANSIENT_RETRY_DELAY_SECONDS = 60
RESEARCH_TRANSIENT_MAX_ATTEMPTS = 2
MAX_HTML_EXCERPT_CHARS = 32_000
MAX_SOURCE_TITLE_CHARS = 500
MIN_HOP2_REMAINING_SECONDS = 5.0
MAX_SELF_DUPLICATE_FALLBACKS = 4

ALLOWED_RESEARCH_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/pdf",
        "application/x-pdf",
        "text/html",
        "application/xhtml+xml",
        "text/plain",
    }
)
PDF_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/pdf",
        "application/x-pdf",
        "application/octet-stream",
    }
)
_CHARSET_RE = re.compile(r"charset=([^\s;]+)", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class ResearchInputFingerprint:
    """Snapshot of research inputs taken before Step 2 I/O for stale-read detection (C1)."""

    raw_url: str
    research_enabled: bool
    effective_fetch_pdfs: bool
    effective_max_hops: int
    entry_id: str | None = None


@dataclass(frozen=True, slots=True)
class _CachedSourceSnapshot:
    source_type: str
    title: str | None
    extracted_excerpt: str | None
    truncated: bool
    page_count: int | None
    content_bytes: int | None
    content_fetched_at: datetime


@dataclass(frozen=True, slots=True)
class _FetchedSourceOutcome:
    source_url: str
    canonical_source_url: str
    source_type: str
    title: str | None
    trigger_reason: TriggerReason
    fetch_status: str  # "ok" | "skipped_guardrail" | "failed"
    hop_depth: int
    extracted_excerpt: str | None = None
    truncated: bool = False
    page_count: int | None = None
    content_bytes: int | None = None
    error_message: str | None = None
    preserved_content_fetched_at: datetime | None = None
    is_transient_failure: bool = False
    is_self_duplicate: bool = False
    resolved_canonical_url: str | None = None
    harvested_links: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class MiniResearchOutcome:
    metric_status: str  # "ok" | "skipped" | "failed" | "released"
    completed_atomically: bool = True
    lease_lost: bool = False
    sources_ok: int = 0
    sources_skipped: int = 0
    sources_failed: int = 0
    rerun_enqueued: bool = False
    cache_hits: int = 0


def _extract_charset(content_type: str | None) -> str | None:
    if not content_type:
        return None
    m = _CHARSET_RE.search(content_type)
    if not m:
        return None
    return m.group(1).strip("\"'")


def _clean_plain_excerpt(text: str, *, max_chars: int = MAX_HTML_EXCERPT_CHARS) -> tuple[str, bool]:
    cleaned = _CONTROL_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(cleaned) <= max_chars:
        return cleaned, False
    return cleaned[:max_chars].rstrip(), True


async def primary_satisfies_duplicate_research_policy(
    session: AsyncSession,
    *,
    primary_item_id: uuid.UUID,
    duplicate_feed: Feed,
) -> tuple[bool, bool]:
    """Check whether exact-URL primary A satisfies duplicate B's research policy (F-05).

    Returns (primary_completed_satisfies, primary_active_job_satisfies).
    """
    dup_rp = duplicate_feed.research_policy or {}
    dup_needs_pdf = bool(dup_rp.get("fetch_pdfs", False))

    # 1. Check primary's existing item-level research_sources (HD-01)
    src_rows = (
        await session.execute(
            sa.select(
                ResearchSource.fetch_status,
                ResearchSource.source_type,
                ResearchSource.error_message,
            ).where(
                ResearchSource.item_id == primary_item_id,
                ResearchSource.entry_id.is_(None),
            )
        )
    ).all()
    has_ok = any(r.fetch_status == "ok" for r in src_rows)
    pdf_blocked_by_policy = any(
        r.fetch_status == "skipped_guardrail"
        and r.source_type in ("pdf", "arxiv")
        and r.error_message is not None
        and "pdf fetching is disabled" in r.error_message.lower()
        for r in src_rows
    )
    primary_completed_satisfies = has_ok and (not dup_needs_pdf or not pdf_blocked_by_policy)

    # 2. Check if primary has an active mini_research job whose policy satisfies B
    active_job = (
        await session.execute(
            sa.select(Job.payload, Feed.research_policy)
            .join(Item, Item.id == Job.item_id)
            .join(Feed, Feed.id == Item.feed_id)
            .where(
                Job.job_type == "mini_research",
                Job.dedupe_key == f"item:{primary_item_id}",
                Job.status.in_(("queued", "running")),
            )
            .limit(1)
        )
    ).one_or_none()
    primary_active_satisfies = False
    if active_job is not None:
        job_payload = active_job.payload if isinstance(active_job.payload, dict) else {}
        prim_rp = active_job.research_policy if isinstance(active_job.research_policy, dict) else {}
        prim_fetch_pdfs = bool(prim_rp.get("fetch_pdfs", False)) or bool(
            job_payload.get("include_pdfs_override", False)
        )
        primary_active_satisfies = (not dup_needs_pdf) or prim_fetch_pdfs

    return primary_completed_satisfies, primary_active_satisfies


async def _find_exact_url_primary_in_cluster(
    session: AsyncSession,
    *,
    item: Item,
) -> Item | None:
    if item.cluster_id is None:
        return None
    rows = (
        (
            await session.execute(
                sa.select(Item)
                .where(
                    Item.cluster_id == item.cluster_id,
                    Item.id != item.id,
                    Item.canonical_url == item.canonical_url,
                    Item.feed_id != item.feed_id,
                )
                .order_by(Item.fetched_at.asc(), Item.id.asc())
            )
        )
        .scalars()
        .all()
    )
    for cand in rows:
        if (cand.fetched_at, str(cand.id)) < (item.fetched_at, str(item.id)):
            return cand
    return None


async def chain_research_or_enrich(
    session: AsyncSession,
    *,
    item: Item,
    feed: Feed,
    settings: AppSettings | None = None,
    priority: int = 50,
    run_id: uuid.UUID | None = None,
    is_backfill: bool = False,
    force_enrich: bool = False,
    bump_existing: bool = True,
    extra_enrich_payload: dict[str, Any] | None = None,
    summary_links: Sequence[ExtractedLink] | None = None,
) -> tuple[str, int | None]:
    """Shared routing helper for ALL 4 automated enrichment entry points (1f §5.2, F-04, F-05).

    Routes through mini_research whenever the item qualifies under should_auto_research_async, has
    no existing ok research_sources, and is not covered by a policy-satisfying exact-URL primary.
    Returns (enqueued_job_type, job_id_or_none).
    """
    from smartrss.jobs.queue import enqueue_job

    app_settings = settings or await session.get(AppSettings, 1)
    research_enabled = bool(app_settings.research_enabled) if app_settings is not None else True
    auto_heuristic = (
        bool(app_settings.research_auto_heuristic_enabled) if app_settings is not None else False
    )
    max_hops_cap = int(app_settings.research_max_hops_cap) if app_settings is not None else 1

    # 1h-D04: Never auto-enqueue item-level mini_research for digest/podcast feeds;
    # users trigger per-entry Dig Deeper selectively on individual stories.
    if getattr(feed, "content_kind", "article") in ("digest", "podcast"):
        should_run, trigger_reason = False, None
    else:
        should_run, trigger_reason = await should_auto_research_async(
            item_raw_url=item.raw_url,
            item_canonical_url=item.canonical_url,
            extracted_links=list(item.extracted_links or ()),
            raw_summary=item.raw_summary,
            feed_status=feed.status,
            feed_research_policy=feed.research_policy,
            research_enabled=research_enabled,
            research_auto_heuristic_enabled=auto_heuristic,
            research_max_hops_cap=max_hops_cap,
            summary_links=summary_links,
        )

    skip_inheritance = False
    if should_run and trigger_reason is not None:
        # Skip if item already has ok item-level research_sources (HD-01)
        existing_ok = (
            await session.execute(
                sa.select(ResearchSource.id)
                .where(
                    ResearchSource.item_id == item.id,
                    ResearchSource.entry_id.is_(None),
                    ResearchSource.fetch_status == "ok",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing_ok is not None:
            should_run = False

    if should_run and trigger_reason is not None:
        # Policy-aware exact-URL duplicate skip (F-05)
        primary = await _find_exact_url_primary_in_cluster(session, item=item)
        if primary is not None and not has_distinct_commentary(
            item_raw_summary=item.raw_summary,
            item_content_hash=item.content_hash,
            primary_raw_summary=primary.raw_summary,
            primary_extracted_text=(
                primary.extracted_text if primary.extraction_status == "ok" else None
            ),
            primary_content_hash=primary.content_hash,
        ):
            prim_ok, prim_active = await primary_satisfies_duplicate_research_policy(
                session,
                primary_item_id=primary.id,
                duplicate_feed=feed,
            )
            if prim_ok or prim_active:
                should_run = False
            else:
                # Duplicate's own feed requires research that primary does not satisfy (F-05)
                skip_inheritance = True

    if should_run and trigger_reason is not None:
        res_prio = 30 if force_enrich else (90 if is_backfill else priority)
        if not bump_existing:
            job_id = await enqueue_job(
                session,
                job_type="mini_research",
                dedupe_key=f"item:{item.id}",
                feed_id=item.feed_id,
                item_id=item.id,
                run_id=run_id,
                priority=res_prio,
                max_attempts=DEFAULT_RESEARCH_MAX_ATTEMPTS,
                payload={
                    "trigger_reason": trigger_reason,
                    "force_refetch": False,
                    "include_pdfs_override": False,
                    "is_backfill": is_backfill and not force_enrich,
                    "skip_inheritance": skip_inheritance,
                },
                bump_existing=False,
            )
            return "mini_research", job_id
        enq_id, rerun_id = await enqueue_or_merge_research_job(
            session,
            item_id=item.id,
            feed_id=item.feed_id,
            trigger_reason=trigger_reason,
            force_refetch=False,
            include_pdfs_override=False,
            is_backfill=is_backfill and not force_enrich,
            skip_inheritance=skip_inheritance,
            run_id=run_id,
            priority=res_prio,
            max_attempts=DEFAULT_RESEARCH_MAX_ATTEMPTS,
        )
        return "mini_research", (enq_id or rerun_id)

    enrich_prio = 30 if force_enrich else (90 if is_backfill else priority)
    enrich_payload: dict[str, Any] = {"is_backfill": is_backfill and not force_enrich}
    if extra_enrich_payload:
        enrich_payload.update(extra_enrich_payload)
    if force_enrich:
        enrich_payload["force"] = True
    if not bump_existing:
        job_id = await enqueue_job(
            session,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            feed_id=item.feed_id,
            item_id=item.id,
            run_id=run_id,
            priority=enrich_prio,
            max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
            payload=enrich_payload,
            bump_existing=False,
        )
        return "enrich_item", job_id
    enq_id, rerun_id = await enqueue_or_mark_rerun(
        session,
        job_type="enrich_item",
        dedupe_key=f"item:{item.id}",
        feed_id=item.feed_id,
        item_id=item.id,
        run_id=run_id,
        priority=enrich_prio,
        max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
        payload=enrich_payload,
        bump_existing=force_enrich or (not is_backfill),
    )
    return "enrich_item", (enq_id or rerun_id)


async def _rebuild_item_and_peer_fts(
    session: AsyncSession,
    *,
    locked_items: list[Item],
    fts_language: str,
) -> None:
    """Rebuild search_vector for item and locked inherited peers preserving enrichment/tags (D7)."""
    item_ids = [it.id for it in locked_items]
    enr_rows = (
        (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == sa.any_(sa.cast(item_ids, sa.ARRAY(sa.UUID()))),
                    ItemEnrichment.is_current.is_(True),
                    ItemEnrichment.status.in_(ENRICHED_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    enr_by_item = {e.item_id: e for e in enr_rows}
    tag_rows = (
        await session.execute(
            sa.select(ItemTag.item_id, Tag.slug)
            .join(Tag, Tag.id == ItemTag.tag_id)
            .where(ItemTag.item_id == sa.any_(sa.cast(item_ids, sa.ARRAY(sa.UUID()))))
            .order_by(Tag.slug.asc())
        )
    ).all()
    tags_by_item: dict[uuid.UUID, list[str]] = {}
    for iid, slug in tag_rows:
        tags_by_item.setdefault(iid, []).append(slug)

    inherited_map = {
        iid: enr.inherited_from_item_id
        for iid, enr in enr_by_item.items()
        if enr.status == "inherited" and enr.inherited_from_item_id is not None
    }
    titles_by_item = await load_research_source_titles_batch(
        session, item_ids, inherited_from_by_item=inherited_map
    )

    for it in locked_items:
        enr = enr_by_item.get(it.id)
        await rebuild_item_search_vector(
            session,
            item_id=it.id,
            title=it.title,
            author=it.author,
            raw_summary=it.raw_summary,
            extracted_text=it.extracted_text if it.extraction_status == "ok" else None,
            tldr=enr.tldr if enr is not None else None,
            takeaways=list(enr.takeaways) if enr is not None and enr.takeaways else (),
            tags=tags_by_item.get(it.id, ()),
            research_context=enr.research_context if enr is not None else None,
            research_source_titles=titles_by_item.get(it.id, ()),
            digest_entries_text=(
                build_digest_entries_fts_text(enr.digest_entries) if enr is not None else None
            ),
            fts_language=fts_language,
        )


def _safe_canonicalize(url: str) -> str:
    try:
        return canonicalize_url(url)
    except Exception:
        return url


def _is_self_duplicate_url(
    final_url: str,
    *,
    item_self_urls: frozenset[str],
    item_arxiv_id: str | None,
) -> tuple[bool, str]:
    final_canon = _safe_canonicalize(final_url)
    if final_canon in item_self_urls:
        return True, final_canon
    # AR-03-F2: arXiv-ID self-duplicate rule applies strictly to /abs/ (never /html/ full text).
    if item_arxiv_id is not None and classify_arxiv_url_variant(final_url) == "abs":
        final_arxiv = extract_arxiv_paper_id(final_url)
        if final_arxiv is not None and final_arxiv[0] == item_arxiv_id:
            return True, final_canon
    return False, final_canon


async def _fetch_single_candidate(
    *,
    cand: ResearchCandidate,
    trigger_reason: TriggerReason,
    effective_fetch_pdfs: bool,
    effective_max_hops: int,
    max_pdf_bytes: int,
    max_html_bytes: int,
    max_pdf_pages: int,
    per_source_timeout_s: float,
    pdf_wall_timeout_s: float | None = None,
    stall_timeout_s: float | None = None,
    cached: _CachedSourceSnapshot | None,
    force_refetch: bool,
    http_client: SafeHttpClient,
    rate_limiter: DomainRateLimiter,
    item_self_urls: frozenset[str] = frozenset(),
    item_arxiv_id: str | None = None,
    item_body_hash: str | None = None,
) -> _FetchedSourceOutcome:
    # 1. Policy block for PDF targets when fetch_pdfs is disabled
    if cand.is_pdf_target and not effective_fetch_pdfs:
        return _FetchedSourceOutcome(
            source_url=cand.source_url,
            canonical_source_url=cand.canonical_source_url,
            source_type=cand.source_type,
            title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
            trigger_reason=trigger_reason,
            fetch_status="skipped_guardrail",
            hop_depth=cand.hop_depth,
            error_message=(
                'PDF fetching is disabled for this feed (enable "Fetch PDFs for this feed" '
                "to parse)"
            ),
        )

    # 2. Non-self-renewing 7-day cross-item cache hit (Q-3, F-10, AR-02 self-dup check)
    if cached is not None and not force_refetch:
        if (
            item_body_hash is not None
            and cached.extracted_excerpt
            and compute_body_hash(cached.extracted_excerpt) == item_body_hash
        ):
            return _FetchedSourceOutcome(
                source_url=cand.source_url,
                canonical_source_url=cand.canonical_source_url,
                source_type=cached.source_type,
                title=cached.title or (cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None),
                trigger_reason=trigger_reason,
                fetch_status="skipped_guardrail",
                hop_depth=cand.hop_depth,
                error_message="Duplicate of item content",
                is_self_duplicate=True,
            )
        return _FetchedSourceOutcome(
            source_url=cand.source_url,
            canonical_source_url=cand.canonical_source_url,
            source_type=cached.source_type,
            title=cached.title or (cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None),
            trigger_reason=trigger_reason,
            fetch_status="ok",
            hop_depth=cand.hop_depth,
            extracted_excerpt=cached.extracted_excerpt,
            truncated=cached.truncated,
            page_count=cached.page_count,
            content_bytes=cached.content_bytes,
            preserved_content_fetched_at=cached.content_fetched_at,
        )

    # 3. Fetch via SafeHttpClient + DomainRateLimiter (S2, F-11, F-13)
    host = urlsplit(cand.source_url).hostname
    per_type_caps = {
        "application/pdf": max_pdf_bytes,
        "application/x-pdf": max_pdf_bytes,
        "application/octet-stream": max_pdf_bytes,
        "text/html": max_html_bytes,
        "application/xhtml+xml": max_html_bytes,
        "text/plain": max_html_bytes,
    }
    # L-05: Select wall-clock ceiling by response Content-Type once headers arrive so a PDF
    # served from an ordinary non-.pdf URL (e.g. /download?id=1) gets the full PDF ceiling.
    html_wall = max(1.0, per_source_timeout_s)
    pdf_wall = max(html_wall, pdf_wall_timeout_s) if pdf_wall_timeout_s is not None else html_wall
    per_type_timeouts: dict[str, float] = {
        "application/pdf": pdf_wall if effective_fetch_pdfs else html_wall,
        "application/x-pdf": pdf_wall if effective_fetch_pdfs else html_wall,
        "application/octet-stream": pdf_wall if effective_fetch_pdfs else html_wall,
        "text/html": html_wall,
        "application/xhtml+xml": html_wall,
        "text/plain": html_wall,
    }
    t_fetch_start = time.monotonic()
    slot = await rate_limiter.acquire_slot(host)
    async with slot:
        try:
            fetch_result = await http_client.fetch(
                cand.source_url,
                max_bytes=max(max_pdf_bytes, max_html_bytes),
                total_timeout=html_wall,
                stall_timeout=(
                    max(1.0, min(float(stall_timeout_s), pdf_wall))
                    if stall_timeout_s is not None
                    else None
                ),
                allowed_media_types=ALLOWED_RESEARCH_MEDIA_TYPES,
                max_bytes_by_media_type=per_type_caps,
                total_timeout_by_media_type=per_type_timeouts,
                sniff_pdf_for_octet_stream=effective_fetch_pdfs,
            )
        except (
            SSRFBlockedError,
            UnsupportedMediaTypeError,
            ResponseTooLargeError,
            UnsupportedEncodingError,
            TooManyRedirectsError,
        ) as exc:
            return _FetchedSourceOutcome(
                source_url=cand.source_url,
                canonical_source_url=cand.canonical_source_url,
                source_type=cand.source_type,
                title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
                trigger_reason=trigger_reason,
                fetch_status="skipped_guardrail",
                hop_depth=cand.hop_depth,
                error_message=sanitize_research_error(str(exc)),
            )
        except SSRFFetchTimeoutError as exc:
            return _FetchedSourceOutcome(
                source_url=cand.source_url,
                canonical_source_url=cand.canonical_source_url,
                source_type=cand.source_type,
                title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
                trigger_reason=trigger_reason,
                fetch_status="failed",
                hop_depth=cand.hop_depth,
                error_message=sanitize_research_error(str(exc)),
                is_transient_failure=True,
            )
        except (SafeHttpError, TimeoutError, httpx.HTTPError, OSError) as exc:
            elapsed_err = max(0.0, time.monotonic() - t_fetch_start)
            detail = str(exc).strip()
            if isinstance(exc, TimeoutError) and not detail:
                err_text = f"Download timed out after {elapsed_err:.0f} s"
            elif detail:
                err_text = f"{type(exc).__name__}: {detail}"
            else:
                err_text = f"{type(exc).__name__} after {elapsed_err:.0f} s"
            return _FetchedSourceOutcome(
                source_url=cand.source_url,
                canonical_source_url=cand.canonical_source_url,
                source_type=cand.source_type,
                title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
                trigger_reason=trigger_reason,
                fetch_status="failed",
                hop_depth=cand.hop_depth,
                error_message=sanitize_research_error(err_text),
                is_transient_failure=True,
            )

    status_code = fetch_result.status_code
    if status_code in (401, 402, 403, 451):
        return _FetchedSourceOutcome(
            source_url=cand.source_url,
            canonical_source_url=cand.canonical_source_url,
            source_type=cand.source_type,
            title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
            trigger_reason=trigger_reason,
            fetch_status="skipped_guardrail",
            hop_depth=cand.hop_depth,
            error_message=f"Access restricted (HTTP {status_code})",
        )
    if status_code in (404, 410) or (400 <= status_code < 500 and status_code != 429):
        return _FetchedSourceOutcome(
            source_url=cand.source_url,
            canonical_source_url=cand.canonical_source_url,
            source_type=cand.source_type,
            title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
            trigger_reason=trigger_reason,
            fetch_status="failed",
            hop_depth=cand.hop_depth,
            error_message=f"Source unavailable (HTTP {status_code})",
            is_transient_failure=False,
        )
    if status_code == 429 or status_code >= 500 or status_code < 200 or status_code >= 300:
        return _FetchedSourceOutcome(
            source_url=cand.source_url,
            canonical_source_url=cand.canonical_source_url,
            source_type=cand.source_type,
            title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
            trigger_reason=trigger_reason,
            fetch_status="failed",
            hop_depth=cand.hop_depth,
            error_message=f"Transient HTTP {status_code}",
            is_transient_failure=True,
        )

    body_bytes = fetch_result.body_bytes
    content_bytes = len(body_bytes)
    media_type = parse_media_type(fetch_result.content_type)
    elapsed_fetch = time.monotonic() - t_fetch_start
    source_wall_budget_s = (
        pdf_wall if (media_type in PDF_MEDIA_TYPES and effective_fetch_pdfs) else html_wall
    )
    remaining_parse_timeout = max(2.0, source_wall_budget_s - elapsed_fetch)

    # 3b. AR-02: Post-fetch final-URL self-duplicate check (covers publisher DOIs & redirects)
    is_dup_url, final_canon = _is_self_duplicate_url(
        fetch_result.final_url,
        item_self_urls=item_self_urls,
        item_arxiv_id=item_arxiv_id,
    )
    if media_type not in PDF_MEDIA_TYPES and is_dup_url:
        return _FetchedSourceOutcome(
            source_url=cand.source_url,
            canonical_source_url=cand.canonical_source_url,
            source_type=cand.source_type,
            title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
            trigger_reason=trigger_reason,
            fetch_status="skipped_guardrail",
            hop_depth=cand.hop_depth,
            content_bytes=content_bytes,
            error_message="Duplicate of item page (resolved to item URL)",
            is_self_duplicate=True,
            resolved_canonical_url=final_canon,
        )

    # 4. PDF extraction in isolated subprocess (S1, S5, F-01)
    if media_type in PDF_MEDIA_TYPES:
        if not effective_fetch_pdfs:
            return _FetchedSourceOutcome(
                source_url=cand.source_url,
                canonical_source_url=cand.canonical_source_url,
                source_type="arxiv" if cand.source_type == "arxiv" else "pdf",
                title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
                trigger_reason=trigger_reason,
                fetch_status="skipped_guardrail",
                hop_depth=cand.hop_depth,
                content_bytes=content_bytes,
                error_message=(
                    'PDF fetching is disabled for this feed (enable "Fetch PDFs for this feed" '
                    "to parse)"
                ),
            )
        pdf_res = await extract_pdf_isolated(
            pdf_bytes=body_bytes,
            max_pages=max_pdf_pages,
            timeout_seconds=remaining_parse_timeout,
        )
        # Drop raw bytes immediately after subprocess parse (F-01 memory note)
        del body_bytes
        if pdf_res.ok and pdf_res.excerpt:
            return _FetchedSourceOutcome(
                source_url=cand.source_url,
                canonical_source_url=cand.canonical_source_url,
                source_type="arxiv" if cand.source_type == "arxiv" else "pdf",
                title=(pdf_res.title or cand.anchor_text or None),
                trigger_reason=trigger_reason,
                fetch_status="ok",
                hop_depth=cand.hop_depth,
                extracted_excerpt=pdf_res.excerpt,
                truncated=pdf_res.truncated,
                page_count=pdf_res.page_count,
                content_bytes=content_bytes,
                resolved_canonical_url=final_canon,
            )
        return _FetchedSourceOutcome(
            source_url=cand.source_url,
            canonical_source_url=cand.canonical_source_url,
            source_type="arxiv" if cand.source_type == "arxiv" else "pdf",
            title=(pdf_res.title or cand.anchor_text or None),
            trigger_reason=trigger_reason,
            fetch_status=pdf_res.status
            if pdf_res.status in ("skipped_guardrail", "failed")
            else "failed",
            hop_depth=cand.hop_depth,
            page_count=pdf_res.page_count,
            content_bytes=content_bytes,
            truncated=pdf_res.truncated,
            error_message=sanitize_research_error(pdf_res.error or "PDF extraction failed"),
            resolved_canonical_url=final_canon,
        )

    # 5. Plain text
    if media_type == "text/plain":
        charset = _extract_charset(fetch_result.content_type) or "utf-8"
        try:
            decoded = body_bytes.decode(charset, errors="replace")
        except LookupError:
            decoded = body_bytes.decode("utf-8", errors="replace")
        excerpt, truncated = _clean_plain_excerpt(decoded)
        if not excerpt:
            return _FetchedSourceOutcome(
                source_url=cand.source_url,
                canonical_source_url=cand.canonical_source_url,
                source_type=cand.source_type,
                title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
                trigger_reason=trigger_reason,
                fetch_status="failed",
                hop_depth=cand.hop_depth,
                content_bytes=content_bytes,
                error_message="Empty text/plain response",
                resolved_canonical_url=final_canon,
            )
        if item_body_hash is not None and compute_body_hash(excerpt) == item_body_hash:
            return _FetchedSourceOutcome(
                source_url=cand.source_url,
                canonical_source_url=cand.canonical_source_url,
                source_type=cand.source_type,
                title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
                trigger_reason=trigger_reason,
                fetch_status="skipped_guardrail",
                hop_depth=cand.hop_depth,
                content_bytes=content_bytes,
                error_message="Duplicate of item content",
                is_self_duplicate=True,
                resolved_canonical_url=final_canon,
            )
        return _FetchedSourceOutcome(
            source_url=cand.source_url,
            canonical_source_url=cand.canonical_source_url,
            source_type=cand.source_type,
            title=cand.anchor_text[:MAX_SOURCE_TITLE_CHARS] or None,
            trigger_reason=trigger_reason,
            fetch_status="ok",
            hop_depth=cand.hop_depth,
            extracted_excerpt=excerpt,
            truncated=truncated,
            content_bytes=content_bytes,
            resolved_canonical_url=final_canon,
        )

    # 6. HTML extraction in isolated subprocess (E1: Content-Location + charset forwarded)
    base_url = fetch_result.headers.get("content-location") or fetch_result.final_url
    html_charset = _extract_charset(fetch_result.content_type)
    want_hop2_links = effective_max_hops == 2 and cand.hop_depth == 1
    html_res = await extract_html_isolated(
        url=fetch_result.final_url,
        html=body_bytes,
        base_url=base_url,
        charset=html_charset,
        extract_links=want_hop2_links,
        timeout_seconds=remaining_parse_timeout,
    )
    del body_bytes
    if html_res.ok and html_res.text:
        excerpt, truncated = _clean_plain_excerpt(html_res.text)
        if item_body_hash is not None and compute_body_hash(excerpt) == item_body_hash:
            return _FetchedSourceOutcome(
                source_url=cand.source_url,
                canonical_source_url=cand.canonical_source_url,
                source_type=cand.source_type,
                title=(html_res.title or cand.anchor_text or None),
                trigger_reason=trigger_reason,
                fetch_status="skipped_guardrail",
                hop_depth=cand.hop_depth,
                content_bytes=content_bytes,
                error_message="Duplicate of item content",
                is_self_duplicate=True,
                resolved_canonical_url=final_canon,
            )
        return _FetchedSourceOutcome(
            source_url=cand.source_url,
            canonical_source_url=cand.canonical_source_url,
            source_type=cand.source_type,
            title=(html_res.title or cand.anchor_text or None),
            trigger_reason=trigger_reason,
            fetch_status="ok",
            hop_depth=cand.hop_depth,
            extracted_excerpt=excerpt,
            truncated=truncated,
            content_bytes=content_bytes,
            resolved_canonical_url=final_canon,
            harvested_links=html_res.links,
        )
    return _FetchedSourceOutcome(
        source_url=cand.source_url,
        canonical_source_url=cand.canonical_source_url,
        source_type=cand.source_type,
        title=(html_res.title or cand.anchor_text or None),
        trigger_reason=trigger_reason,
        fetch_status="failed",
        hop_depth=cand.hop_depth,
        content_bytes=content_bytes,
        error_message=sanitize_research_error(html_res.error or "No main HTML content extracted"),
        resolved_canonical_url=final_canon,
    )


async def run_mini_research(
    session_factory: async_sessionmaker[AsyncSession],
    http_client: SafeHttpClient,
    rate_limiter: DomainRateLimiter,
    *,
    job: Job,
    worker_id: str,
    claimed_attempt: int,
    queue_wait_ms: int,
    run_id: uuid.UUID | None = None,
    on_after_step2_io: Callable[[], Awaitable[None]] | None = None,
) -> MiniResearchOutcome:
    """Execute a single mini_research job with 3-step atomic lock-ordered commit (1f §6.2)."""
    started_monotonic = time.monotonic()
    item_id = job.item_id
    if item_id is None:
        return MiniResearchOutcome(metric_status="skipped", completed_atomically=False)

    payload = dict(job.payload) if isinstance(job.payload, dict) else {}
    raw_trigger = str(payload.get("trigger_reason") or "feed_policy")
    trigger_reason: TriggerReason
    if raw_trigger == "heuristic":
        trigger_reason = "heuristic"
    elif raw_trigger == "user_request":
        trigger_reason = "user_request"
    else:
        trigger_reason = "feed_policy"
    force_refetch = bool(payload.get("force_refetch", False))
    include_pdfs_override = bool(payload.get("include_pdfs_override", False))
    is_backfill = bool(payload.get("is_backfill", False))
    payload_skip_inheritance = bool(payload.get("skip_inheritance", False))
    payload_force_enrich = bool(payload.get("force_enrich", False))
    raw_entry_id = payload.get("entry_id")
    entry_id: str | None = raw_entry_id.strip() or None if isinstance(raw_entry_id, str) else None

    # -----------------------------------------------------------------------
    # Step 1 — Short Read Tx (no I/O, no locks held across Step 2)
    # -----------------------------------------------------------------------
    async with session_factory() as session:
        item_feed = (
            await session.execute(
                sa.select(Item, Feed).join(Feed, Feed.id == Item.feed_id).where(Item.id == item_id)
            )
        ).one_or_none()
        app_settings = await session.get(AppSettings, 1)
        if item_feed is None:
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            upd = await session.execute(
                sa.update(Job)
                .where(
                    Job.id == job.id,
                    Job.status == "running",
                    Job.locked_by == worker_id,
                    Job.attempts == claimed_attempt,
                )
                .values(
                    status="done",
                    finished_at=sa.func.now(),
                    queue_wait_ms=queue_wait_ms,
                    duration_ms=duration_ms,
                    updated_at=sa.func.now(),
                )
                .returning(Job.id)
            )
            lost = upd.scalar_one_or_none() is None
            await session.commit()
            return MiniResearchOutcome(
                metric_status="skipped",
                lease_lost=lost,
            )

        item_row, feed_row = item_feed
        research_enabled = bool(app_settings.research_enabled) if app_settings is not None else True
        max_sources = int(app_settings.research_max_sources_per_item) if app_settings else 2
        max_pdf_bytes = (
            (int(app_settings.research_max_pdf_mb) if app_settings else 20) * 1024 * 1024
        )
        max_html_bytes = (
            (int(app_settings.research_max_html_mb) if app_settings else 5) * 1024 * 1024
        )
        max_pdf_pages = int(app_settings.research_max_pdf_pages) if app_settings else 50
        max_hops_cap = int(app_settings.research_max_hops_cap) if app_settings else 1
        timeout_seconds = int(app_settings.research_timeout_seconds) if app_settings else 30

        rp = dict(feed_row.research_policy or {})
        effective_fetch_pdfs = bool(rp.get("fetch_pdfs", False)) or include_pdfs_override
        effective_max_hops = effective_max_hops_for(rp, global_max_hops_cap=max_hops_cap)

        step1_fingerprint = ResearchInputFingerprint(
            raw_url=item_row.raw_url,
            research_enabled=research_enabled,
            effective_fetch_pdfs=effective_fetch_pdfs,
            effective_max_hops=effective_max_hops,
            entry_id=entry_id,
        )

        # In entry mode, load the target digest entry from the current enrichment (1h §6.2)
        entry_links: list[dict[str, Any]] = []
        entry_missing_or_invalid = False
        if entry_id is not None:
            if feed_row.content_kind not in ("digest", "podcast"):
                entry_missing_or_invalid = True
            else:
                cur_enr_entries = (
                    await session.execute(
                        sa.select(ItemEnrichment.digest_entries).where(
                            ItemEnrichment.item_id == item_id,
                            ItemEnrichment.is_current.is_(True),
                        )
                    )
                ).scalar_one_or_none()
                entries_list: list[Any] = (
                    list(cur_enr_entries) if isinstance(cur_enr_entries, list) else []
                )
                matched_entry = next(
                    (
                        e
                        for e in entries_list
                        if isinstance(e, dict) and e.get("entry_id") == entry_id
                    ),
                    None,
                )
                if matched_entry is None:
                    entry_missing_or_invalid = True
                else:
                    raw_links = matched_entry.get("links")
                    if isinstance(raw_links, list):
                        entry_links = [lk for lk in raw_links if isinstance(lk, dict)]

        # Short-circuit if globally disabled or entry-mode target is missing/invalid
        if not research_enabled or entry_missing_or_invalid:
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            # Lock item before jobs (C10)
            await session.execute(sa.select(Item.id).where(Item.id == item_id).with_for_update())
            res = await session.execute(
                sa.update(Job)
                .where(
                    Job.id == job.id,
                    Job.status == "running",
                    Job.locked_by == worker_id,
                    Job.attempts == claimed_attempt,
                )
                .values(
                    status="done",
                    finished_at=sa.func.now(),
                    queue_wait_ms=queue_wait_ms,
                    duration_ms=duration_ms,
                    updated_at=sa.func.now(),
                )
                .returning(Job.id)
            )
            if res.scalar_one_or_none() is None:
                await session.rollback()
                return MiniResearchOutcome(metric_status="skipped", lease_lost=True)
            if (
                entry_id is None
                and feed_row.status == "active"
                and (item_row.state == "unread" or trigger_reason == "user_request")
            ):
                await enqueue_or_mark_rerun(
                    session,
                    job_type="enrich_item",
                    dedupe_key=f"item:{item_id}",
                    feed_id=feed_row.id,
                    item_id=item_id,
                    run_id=run_id or job.run_id,
                    priority=10
                    if trigger_reason == "user_request"
                    else (90 if is_backfill else 50),
                    max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                    payload={"is_backfill": is_backfill},
                    bump_existing=trigger_reason == "user_request" or (not is_backfill),
                )
            session.add(
                StageMetric(
                    run_id=run_id or job.run_id,
                    job_type="mini_research",
                    feed_id=feed_row.id,
                    item_id=item_id,
                    status="skipped",
                    queue_wait_ms=queue_wait_ms,
                    duration_ms=duration_ms,
                )
            )
            await session.commit()
            return MiniResearchOutcome(metric_status="skipped")

        # Snapshot fields needed outside DB tx
        item_raw_url = item_row.raw_url
        item_canonical_url = item_row.canonical_url
        item_extracted_links = list(item_row.extracted_links or ())
        item_raw_summary = item_row.raw_summary
        feed_id = feed_row.id

        # AR-02 / AR-03-F2: Snapshot item identity & normalized body hash for post-fetch self-dup.
        # Only set item_arxiv_id when the item itself is an arXiv /abs/ page.
        item_self_urls = frozenset({item_canonical_url, _safe_canonicalize(item_raw_url)})
        item_arxiv_info = extract_arxiv_paper_id(item_raw_url) or extract_arxiv_paper_id(
            item_canonical_url
        )
        item_arxiv_id = (
            item_arxiv_info[0]
            if (item_arxiv_info is not None and classify_arxiv_url_variant(item_raw_url) == "abs")
            else None
        )
        item_body_hash: str | None = None
        if item_row.extraction_status == "ok" and item_row.extracted_text:
            cleaned_item_text, _ = _clean_plain_excerpt(item_row.extracted_text)
            item_body_hash = compute_body_hash(cleaned_item_text)

        # Check existing fresh ok rows scoped strictly to item-level or this entry_id (HD-01)
        cache_cutoff = sa.func.now() - sa.func.make_interval(0, 0, 0, RESEARCH_CACHE_DAYS)
        existing_fresh_urls: set[str] = set()
        if not force_refetch:
            scope_cond = (
                ResearchSource.entry_id == entry_id
                if entry_id is not None
                else ResearchSource.entry_id.is_(None)
            )
            existing_fresh_urls = set(
                (
                    await session.execute(
                        sa.select(ResearchSource.canonical_source_url).where(
                            ResearchSource.item_id == item_id,
                            scope_cond,
                            ResearchSource.fetch_status == "ok",
                            ResearchSource.content_fetched_at.is_not(None),
                            ResearchSource.content_fetched_at >= cache_cutoff,
                        )
                    )
                )
                .scalars()
                .all()
            )

        # HI-02: Capture pre-fetch ok-source fingerprint in entry mode so a failed re-fetch that
        # preserves prior ok rows (Z-01) does not chain a redundant enrich_digest_entry LLM call.
        pre_entry_ok_fp: str | None = None
        if entry_id is not None:
            pre_entry_ok_rows = (
                await session.execute(
                    sa.select(
                        ResearchSource.canonical_source_url,
                        ResearchSource.fetch_status,
                        ResearchSource.extracted_excerpt,
                    ).where(
                        ResearchSource.item_id == item_id,
                        ResearchSource.entry_id == entry_id,
                        ResearchSource.fetch_status == "ok",
                    )
                )
            ).all()
            pre_entry_ok_fp = compute_research_sources_fingerprint(
                [
                    (r.canonical_source_url, r.fetch_status, r.extracted_excerpt)
                    for r in pre_entry_ok_rows
                ]
            )

        candidate_pool_limit = max_sources + MAX_SELF_DUPLICATE_FALLBACKS
        summary_links: list[ExtractedLink] = []
        if entry_id is not None:
            candidates = discover_entry_candidates(
                entry_links,
                item_canonical_url=item_canonical_url,
                feed_research_policy=rp,
                effective_fetch_pdfs=effective_fetch_pdfs,
                max_sources=candidate_pool_limit,
            )
        else:
            # Parse raw_summary links off the event loop (L3, F-12)
            summary_links = await asyncio.to_thread(
                extract_links_from_summary_html, item_raw_summary, base_url=item_raw_url
            )
            candidates = discover_candidates(
                item_raw_url=item_raw_url,
                item_canonical_url=item_canonical_url,
                extracted_links=item_extracted_links,
                summary_links=summary_links,
                feed_research_policy=rp,
                effective_fetch_pdfs=effective_fetch_pdfs,
                effective_max_hops=effective_max_hops,
                max_sources=candidate_pool_limit,
                trigger_reason=trigger_reason,
            )

        # Look up non-self-renewing 7-day cross-item cache hits (Q-3, F-10, HD-01)
        cache_by_url: dict[str, _CachedSourceSnapshot] = {}
        if not force_refetch and candidates:
            cand_urls = [
                c.canonical_source_url
                for c in candidates
                if c.canonical_source_url not in existing_fresh_urls
            ]
            if cand_urls:
                cache_rows = (
                    (
                        await session.execute(
                            sa.select(ResearchSource)  # research_source_scope: all
                            .where(
                                ResearchSource.canonical_source_url
                                == sa.any_(sa.cast(cand_urls, sa.ARRAY(sa.Text()))),
                                ResearchSource.fetch_status == "ok",
                                ResearchSource.content_fetched_at.is_not(None),
                                ResearchSource.content_fetched_at >= cache_cutoff,
                            )
                            .order_by(
                                ResearchSource.canonical_source_url.asc(),
                                ResearchSource.content_fetched_at.desc(),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for crow in cache_rows:
                    if (
                        crow.canonical_source_url not in cache_by_url
                        and crow.content_fetched_at is not None
                    ):
                        cache_by_url[crow.canonical_source_url] = _CachedSourceSnapshot(
                            source_type=crow.source_type,
                            title=crow.title,
                            extracted_excerpt=crow.extracted_excerpt,
                            truncated=crow.truncated,
                            page_count=crow.page_count,
                            content_bytes=crow.content_bytes,
                            content_fetched_at=crow.content_fetched_at,
                        )

    # -----------------------------------------------------------------------
    # Step 2 — Network Fetch & Subprocess Extraction (No DB Transaction Held)
    # -----------------------------------------------------------------------
    per_item_deadline_s = compute_per_item_deadline_seconds(
        research_timeout_seconds=timeout_seconds,
        research_max_sources_per_item=max_sources,
        max_pdf_bytes=max_pdf_bytes,
        include_pdfs=effective_fetch_pdfs,
    )
    deadline_mono = time.monotonic() + per_item_deadline_s

    # On explicit item-level "Dig Deeper", if no candidates were found and extracted_links empty,
    # perform at most 1 bounded HTML fetch of item_raw_url to harvest outbound links (§4.4)
    if (
        entry_id is None
        and trigger_reason == "user_request"
        and not candidates
        and not item_extracted_links
        and effective_max_hops >= 1
    ):
        remaining = deadline_mono - time.monotonic()
        if remaining >= 3.0:
            host = urlsplit(item_raw_url).hostname
            slot = await rate_limiter.acquire_slot(host)
            async with slot:
                try:
                    page_fetch = await http_client.fetch(
                        item_raw_url,
                        max_bytes=max_html_bytes,
                        total_timeout=min(float(timeout_seconds), remaining),
                        allowed_media_types=frozenset({"text/html", "application/xhtml+xml"}),
                    )
                    if 200 <= page_fetch.status_code < 300:
                        html_res = await extract_html_isolated(
                            url=page_fetch.final_url,
                            html=page_fetch.body_bytes,
                            base_url=page_fetch.headers.get("content-location")
                            or page_fetch.final_url,
                            charset=_extract_charset(page_fetch.content_type),
                            extract_links=True,
                            timeout_seconds=max(
                                2.0, min(float(timeout_seconds), deadline_mono - time.monotonic())
                            ),
                        )
                        if html_res.links:
                            candidates = discover_candidates(
                                item_raw_url=item_raw_url,
                                item_canonical_url=item_canonical_url,
                                extracted_links=html_res.links,
                                summary_links=summary_links,
                                feed_research_policy=rp,
                                effective_fetch_pdfs=effective_fetch_pdfs,
                                effective_max_hops=effective_max_hops,
                                max_sources=candidate_pool_limit,
                                trigger_reason=trigger_reason,
                            )
                except (SafeHttpError, TimeoutError, httpx.HTTPError, OSError):
                    pass

    outcomes: list[_FetchedSourceOutcome] = []
    cache_hits = 0
    consumed_slots = len(existing_fresh_urls)
    visited_urls: set[str] = {item_canonical_url, *existing_fresh_urls}

    for cand in candidates:
        if cand.canonical_source_url in existing_fresh_urls:
            continue
        is_policy_blocked_pdf = cand.is_pdf_target and not effective_fetch_pdfs
        if not is_policy_blocked_pdf and consumed_slots >= max_sources:
            continue
        if cand.hop_depth > 0 and cand.canonical_source_url in visited_urls:
            continue
        remaining = deadline_mono - time.monotonic()
        if remaining < 2.0:
            break
        visited_urls.add(cand.canonical_source_url)
        cached_snap = cache_by_url.get(cand.canonical_source_url)
        html_wall_s = compute_source_wall_timeout_seconds(
            stall_timeout_seconds=timeout_seconds,
            is_pdf=False,
            max_pdf_bytes=max_pdf_bytes,
        )
        pdf_wall_s = compute_source_wall_timeout_seconds(
            stall_timeout_seconds=timeout_seconds,
            is_pdf=True,
            max_pdf_bytes=max_pdf_bytes,
        )
        outcome = await _fetch_single_candidate(
            cand=cand,
            trigger_reason=trigger_reason,
            effective_fetch_pdfs=effective_fetch_pdfs,
            effective_max_hops=effective_max_hops,
            max_pdf_bytes=max_pdf_bytes,
            max_html_bytes=max_html_bytes,
            max_pdf_pages=max_pdf_pages,
            per_source_timeout_s=min(html_wall_s, remaining),
            pdf_wall_timeout_s=min(pdf_wall_s, remaining),
            stall_timeout_s=float(timeout_seconds),
            cached=cached_snap,
            force_refetch=force_refetch,
            http_client=http_client,
            rate_limiter=rate_limiter,
            item_self_urls=item_self_urls,
            item_arxiv_id=item_arxiv_id,
            item_body_hash=item_body_hash,
        )
        if outcome.resolved_canonical_url:
            visited_urls.add(outcome.resolved_canonical_url)
        if (
            cached_snap is not None
            and not force_refetch
            and not is_policy_blocked_pdf
            and outcome.fetch_status == "ok"
        ):
            cache_hits += 1
        outcomes.append(outcome)
        if not is_policy_blocked_pdf and not outcome.is_self_duplicate:
            consumed_slots += 1
        if outcome.fetch_status != "ok":
            logger.info(
                "mini_research_candidate_non_ok",
                extra={
                    "item_id": str(item_id),
                    "canonical_source_url": outcome.canonical_source_url,
                    "source_type": outcome.source_type,
                    "fetch_status": outcome.fetch_status,
                    "reason": outcome.error_message,
                },
            )

    # Hop-2 follow-up (at most 1 Tier-A paper/PDF/arXiv target from a succeeded hop-1 HTML page)
    # Z-03 & AR-02: Policy-blocked PDFs and self-duplicates do not consume fetch slots.
    total_sources_after = consumed_slots
    if (
        effective_max_hops == 2
        and total_sources_after < max_sources
        and (deadline_mono - time.monotonic()) >= MIN_HOP2_REMAINING_SECONDS
    ):
        for hop1 in list(outcomes):
            if (
                hop1.fetch_status == "ok"
                and hop1.hop_depth == 1
                and hop1.source_type in ("html", "repo")
                and hop1.harvested_links
            ):
                hop2_cand = discover_hop2_candidate(
                    hop1_url=hop1.source_url,
                    hop1_links=hop1.harvested_links,
                    feed_research_policy=rp,
                    effective_fetch_pdfs=effective_fetch_pdfs,
                    visited_canonical_urls=visited_urls,
                )
                if hop2_cand is not None:
                    visited_urls.add(hop2_cand.canonical_source_url)
                    remaining = deadline_mono - time.monotonic()
                    if remaining >= MIN_HOP2_REMAINING_SECONDS:
                        hop2_html_wall_s = compute_source_wall_timeout_seconds(
                            stall_timeout_seconds=timeout_seconds,
                            is_pdf=False,
                            max_pdf_bytes=max_pdf_bytes,
                        )
                        hop2_pdf_wall_s = compute_source_wall_timeout_seconds(
                            stall_timeout_seconds=timeout_seconds,
                            is_pdf=True,
                            max_pdf_bytes=max_pdf_bytes,
                        )
                        hop2_out = await _fetch_single_candidate(
                            cand=hop2_cand,
                            trigger_reason=trigger_reason,
                            effective_fetch_pdfs=effective_fetch_pdfs,
                            effective_max_hops=effective_max_hops,
                            max_pdf_bytes=max_pdf_bytes,
                            max_html_bytes=max_html_bytes,
                            max_pdf_pages=max_pdf_pages,
                            per_source_timeout_s=min(hop2_html_wall_s, remaining),
                            pdf_wall_timeout_s=min(hop2_pdf_wall_s, remaining),
                            stall_timeout_s=float(timeout_seconds),
                            cached=None,
                            force_refetch=force_refetch,
                            http_client=http_client,
                            rate_limiter=rate_limiter,
                            item_self_urls=item_self_urls,
                            item_arxiv_id=item_arxiv_id,
                            item_body_hash=item_body_hash,
                        )
                        outcomes.append(hop2_out)
                    break

    if on_after_step2_io is not None:
        await on_after_step2_io()

    # Transient retry decision before Step 3 commit:
    # If ALL fetched candidates failed transiently (zero ok, zero skipped_guardrail) and attempt < 2
    ok_count = sum(1 for o in outcomes if o.fetch_status == "ok")
    skipped_count = sum(1 for o in outcomes if o.fetch_status == "skipped_guardrail")
    failed_count = sum(1 for o in outcomes if o.fetch_status == "failed")
    all_transient_failed = (
        bool(outcomes)
        and ok_count == 0
        and skipped_count == 0
        and all(o.is_transient_failure for o in outcomes)
    )
    if all_transient_failed and claimed_attempt < RESEARCH_TRANSIENT_MAX_ATTEMPTS:
        async with session_factory() as session:
            released = await release_job_without_attempt(
                session,
                job_id=job.id,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                run_after_delay_seconds=RESEARCH_TRANSIENT_RETRY_DELAY_SECONDS,
                error=outcomes[0].error_message or "Transient research fetch error",
                keep_attempt_count=True,
            )
            await session.commit()
        return MiniResearchOutcome(
            metric_status="released",
            lease_lost=not released,
            sources_failed=failed_count,
        )

    # -----------------------------------------------------------------------
    # Step 3 — Short Atomic Commit Tx (items (id ASC) -> research_sources -> jobs -> sync_state)
    # -----------------------------------------------------------------------
    duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
    async with session_factory() as session:
        # Find current inherited peers of item_id with zero own item-level sources (F-06, HD-01)
        # Entry-level Dig Deeper never fans out to inherited peers (digests do not inherit).
        peer_rows: list[uuid.UUID] = []
        if entry_id is None:
            peer_rows = list(
                (
                    await session.execute(
                        sa.select(ItemEnrichment.item_id).where(
                            ItemEnrichment.is_current.is_(True),
                            ItemEnrichment.status == "inherited",
                            ItemEnrichment.inherited_from_item_id == item_id,
                            ~sa.exists(
                                sa.select(sa.literal(1)).where(
                                    ResearchSource.item_id == ItemEnrichment.item_id,
                                    ResearchSource.entry_id.is_(None),
                                )
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
        all_lock_ids = sorted({item_id, *peer_rows})

        locked_items = list(
            (
                await session.execute(
                    sa.select(Item)
                    .where(Item.id == sa.any_(sa.cast(all_lock_ids, sa.ARRAY(sa.UUID()))))
                    .order_by(Item.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        locked_by_id = {it.id: it for it in locked_items}
        locked_item = locked_by_id.get(item_id)
        if locked_item is None:
            await session.rollback()
            return MiniResearchOutcome(metric_status="skipped", lease_lost=True)

        # Unlocked pre-check to fast-abort before upserts if lease was already lost
        pre_job = (
            await session.execute(
                sa.select(Job.status, Job.locked_by, Job.attempts).where(Job.id == job.id)
            )
        ).one_or_none()
        if (
            pre_job is None
            or pre_job.status != "running"
            or pre_job.locked_by != worker_id
            or pre_job.attempts != claimed_attempt
        ):
            await session.rollback()
            return MiniResearchOutcome(metric_status="skipped", lease_lost=True)

        # Plain-read Feed & AppSettings to verify ResearchInputFingerprint (C1)
        cur_feed = await session.get(Feed, locked_item.feed_id)
        cur_settings = await session.get(AppSettings, 1)
        cur_research_enabled = (
            bool(cur_settings.research_enabled) if cur_settings is not None else True
        )
        cur_rp = dict(cur_feed.research_policy or {}) if cur_feed is not None else {}
        cur_effective_fetch_pdfs = bool(cur_rp.get("fetch_pdfs", False)) or include_pdfs_override

        db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

        entry_still_exists = True
        cur_entry_dict: dict[str, Any] | None = None
        if entry_id is not None:
            cur_digest_entries = (
                await session.execute(
                    sa.select(ItemEnrichment.digest_entries).where(
                        ItemEnrichment.item_id == item_id,
                        ItemEnrichment.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none()
            cur_entries_list: list[Any] = (
                list(cur_digest_entries) if isinstance(cur_digest_entries, list) else []
            )
            for e in cur_entries_list:
                if isinstance(e, dict) and e.get("entry_id") == entry_id:
                    cur_entry_dict = e
                    break
            entry_still_exists = cur_entry_dict is not None

        needs_rerun = False
        rows_written = False
        if not cur_research_enabled or (entry_id is not None and not entry_still_exists):
            # Global research flipped OFF or entry vanished mid-flight: discard Step 2 cleanly (C1)
            outcomes_to_persist: list[_FetchedSourceOutcome] = []
        else:
            had_pdf_skip = any(
                o.fetch_status == "skipped_guardrail" and o.source_type in ("pdf", "arxiv")
                for o in outcomes
            )
            if (
                not step1_fingerprint.effective_fetch_pdfs
                and cur_effective_fetch_pdfs
                and had_pdf_skip
            ) or locked_item.raw_url != step1_fingerprint.raw_url:
                needs_rerun = True
                outcomes_to_persist = [o for o in outcomes if o.fetch_status == "ok"]
            else:
                outcomes_to_persist = outcomes

        # Upsert research_sources in canonical_source_url ASC order strictly AFTER items, BEFORE
        # jobs (C10). Z-01: only a successful fetch replaces a previously stored 'ok' source.
        preserved_existing_ok = 0
        written_outcomes: list[_FetchedSourceOutcome] = []
        sorted_outcomes = sorted(outcomes_to_persist, key=lambda o: o.canonical_source_url)
        for out in sorted_outcomes:
            row_content_fetched_at = (
                out.preserved_content_fetched_at
                if out.preserved_content_fetched_at is not None
                else (db_now if out.fetch_status == "ok" else None)
            )
            ins_stmt = postgresql.insert(
                ResearchSource
            ).values(  # research_source_scope: entry_id
                id=uuid.uuid4(),
                item_id=item_id,
                entry_id=entry_id,
                source_url=out.source_url,
                canonical_source_url=out.canonical_source_url,
                source_type=out.source_type,
                title=out.title[:MAX_SOURCE_TITLE_CHARS] if out.title else None,
                trigger_reason=out.trigger_reason,
                fetch_status=out.fetch_status,
                hop_depth=out.hop_depth,
                extracted_excerpt=out.extracted_excerpt,
                truncated=out.truncated,
                page_count=out.page_count,
                content_bytes=out.content_bytes,
                error_message=out.error_message,
                content_fetched_at=row_content_fetched_at,
                fetched_at=db_now,
                created_at=db_now,
                updated_at=db_now,
            )
            upsert_set = {
                "source_url": out.source_url,
                "source_type": out.source_type,
                "title": out.title[:MAX_SOURCE_TITLE_CHARS] if out.title else None,
                "trigger_reason": out.trigger_reason,
                "fetch_status": out.fetch_status,
                "hop_depth": out.hop_depth,
                "extracted_excerpt": out.extracted_excerpt,
                "truncated": out.truncated,
                "page_count": out.page_count,
                "content_bytes": out.content_bytes,
                "error_message": out.error_message,
                "content_fetched_at": row_content_fetched_at,
                "fetched_at": db_now,
                "updated_at": db_now,
            }
            # Z-01: failed/blocked re-fetches never overwrite an existing 'ok' row,
            # except confirmed AR-02 self-duplicates which must be downgraded out of 'ok'.
            upsert_where = (
                None
                if out.is_self_duplicate
                else sa.or_(
                    ins_stmt.excluded.fetch_status == "ok",
                    ResearchSource.fetch_status != "ok",
                )
            )
            # HD-01: PG16 partial unique indexes require explicit index_where matching the index
            if entry_id is None:
                upsert_stmt = ins_stmt.on_conflict_do_update(
                    index_elements=[ResearchSource.item_id, ResearchSource.canonical_source_url],
                    index_where=ResearchSource.entry_id.is_(None),
                    set_=upsert_set,
                    where=upsert_where,
                ).returning(ResearchSource.id)
            else:
                upsert_stmt = ins_stmt.on_conflict_do_update(
                    index_elements=[
                        ResearchSource.item_id,
                        ResearchSource.entry_id,
                        ResearchSource.canonical_source_url,
                    ],
                    index_where=ResearchSource.entry_id.is_not(None),
                    set_=upsert_set,
                    where=upsert_where,
                ).returning(ResearchSource.id)
            _res, evs = await execute_synced(
                session,
                upsert_stmt,
                lambda res: (
                    [SyncEvent("item", item_id, "upsert")]
                    if res.scalar_one_or_none() is not None
                    else []
                ),
            )
            if evs:
                rows_written = True
                written_outcomes.append(out)
            else:
                preserved_existing_ok += 1
                logger.info(
                    "mini_research_preserved_existing_ok_source",
                    extra={
                        "item_id": str(item_id),
                        "canonical_source_url": out.canonical_source_url,
                        "attempted_status": out.fetch_status,
                        "reason": out.error_message,
                    },
                )

        # AR-02 / Dig Deeper cleanup: on force_refetch, remove obsolete research_sources rows no
        # longer in the current selection (always removing obsolete non-ok rows, and removing
        # obsolete ok rows only when this run persisted >= 1 new ok source so Z-01 still holds).
        if (
            force_refetch
            and cur_research_enabled
            and not needs_rerun
            and (entry_id is None or entry_still_exists)
        ):
            keep_urls = sorted({o.canonical_source_url for o in outcomes_to_persist})
            any_new_ok = any(o.fetch_status == "ok" for o in outcomes_to_persist)
            del_preds: list[Any] = [ResearchSource.item_id == item_id]
            if keep_urls:
                del_preds.append(~ResearchSource.canonical_source_url.in_(keep_urls))
            if not any_new_ok:
                del_preds.append(ResearchSource.fetch_status != "ok")
            if entry_id is None:
                del_stmt = (
                    sa.delete(ResearchSource)
                    .where(ResearchSource.entry_id.is_(None), *del_preds)
                    .returning(ResearchSource.id)
                )
            else:
                del_stmt = (
                    sa.delete(ResearchSource)
                    .where(ResearchSource.entry_id == entry_id, *del_preds)
                    .returning(ResearchSource.id)
                )
            _del_res, del_evs = await execute_synced(
                session,
                del_stmt,
                lambda res: [SyncEvent("item", item_id, "upsert")] if res.scalars().all() else [],
            )
            if del_evs:
                rows_written = True

        # Rebuild search_vector for item + locked inherited peers (D7, F-06)
        if rows_written:
            await _rebuild_item_and_peer_fts(
                session,
                locked_items=locked_items,
                fts_language=get_settings().fts_language,
            )

        # Fenced job completion RETURNING post-lock payload (C3, C4, F-02)
        completed_payload = (
            await session.execute(
                sa.update(Job)
                .where(
                    Job.id == job.id,
                    Job.status == "running",
                    Job.locked_by == worker_id,
                    Job.attempts == claimed_attempt,
                )
                .values(
                    status="done",
                    finished_at=db_now,
                    queue_wait_ms=queue_wait_ms,
                    duration_ms=duration_ms,
                    updated_at=db_now,
                )
                .returning(Job.payload)
            )
        ).scalar_one_or_none()
        if completed_payload is None:
            # Concurrent reaper reclaimed lease -> roll back everything cleanly (C2/C3)
            await session.rollback()
            return MiniResearchOutcome(metric_status="skipped", lease_lost=True)

        post_payload = dict(completed_payload) if isinstance(completed_payload, dict) else {}
        rerun_requested = bool(post_payload.get("rerun_requested"))
        rerun_enqueued = False

        # Downstream chaining (jobs lock tier, after fenced job completion)
        if rerun_requested or needs_rerun:
            # Z-02 invariant: a completing user_request always preserves user_request priority-10
            # semantics across any merged automated rerun so it ends with forced P10 enrichment.
            raw_rerun_trigger = str(post_payload.get("rerun_trigger_reason") or trigger_reason)
            if trigger_reason == "user_request" or raw_rerun_trigger == "user_request":
                rerun_trigger = "user_request"
            elif raw_rerun_trigger in ("feed_policy", "heuristic"):
                rerun_trigger = raw_rerun_trigger
            else:
                rerun_trigger = trigger_reason
            rerun_force = bool(post_payload.get("rerun_force_refetch", False)) or (
                force_refetch if not rerun_requested else False
            )
            rerun_include_pdfs = (
                bool(post_payload.get("rerun_include_pdfs_override", False))
                or include_pdfs_override
            )
            rerun_skip_inheritance = payload_skip_inheritance or bool(
                post_payload.get("rerun_skip_inheritance", False)
            )
            rerun_force_enrich = payload_force_enrich or bool(
                post_payload.get("rerun_force_enrich", False)
            )
            raw_rerun_prio = post_payload.get("rerun_priority")
            rerun_prio = (
                int(raw_rerun_prio)
                if isinstance(raw_rerun_prio, int)
                else (10 if rerun_trigger == "user_request" else 50)
            )
            if rerun_trigger == "user_request":
                rerun_prio = min(rerun_prio, 10)
            await enqueue_or_merge_research_job(
                session,
                item_id=item_id,
                feed_id=feed_id,
                trigger_reason=rerun_trigger,
                force_refetch=rerun_force,
                include_pdfs_override=rerun_include_pdfs,
                is_backfill=False,
                skip_inheritance=rerun_skip_inheritance,
                force_enrich=rerun_force_enrich,
                entry_id=entry_id,
                run_id=run_id or job.run_id,
                priority=rerun_prio,
                max_attempts=DEFAULT_RESEARCH_MAX_ATTEMPTS,
            )
            rerun_enqueued = True
        elif entry_id is not None:
            # 1h §6.2 + HI-02 + HI-02-F1: Chain priority-10 enrich_digest_entry whenever the entry
            # has >= 1 ok source and does NOT already have a non-null research_context produced
            # from the current ok-source set. Skips only when sources are unchanged AND a context
            # already exists for them (avoiding wasted LLM calls on 404/410 re-fetches where Z-01
            # kept prior ok rows), while retries after failed synthesis or stale v1 context chain.
            should_chain_entry_enrich = False
            if cur_research_enabled and cur_entry_dict is not None:
                post_entry_ok_rows = (
                    await session.execute(
                        sa.select(
                            ResearchSource.canonical_source_url,
                            ResearchSource.fetch_status,
                            ResearchSource.extracted_excerpt,
                        ).where(
                            ResearchSource.item_id == item_id,
                            ResearchSource.entry_id == entry_id,
                            ResearchSource.fetch_status == "ok",
                        )
                    )
                ).all()
                if post_entry_ok_rows:
                    post_entry_ok_fp = compute_research_sources_fingerprint(
                        [
                            (r.canonical_source_url, r.fetch_status, r.extracted_excerpt)
                            for r in post_entry_ok_rows
                        ]
                    )
                    cur_ctx = cur_entry_dict.get("research_context")
                    has_research_context = isinstance(cur_ctx, str) and bool(cur_ctx.strip())
                    synthesized_fp = cur_entry_dict.get("research_sources_fp")
                    if isinstance(synthesized_fp, str) and synthesized_fp:
                        already_synthesized = (
                            has_research_context and synthesized_fp == post_entry_ok_fp
                        )
                    else:
                        already_synthesized = (
                            has_research_context and post_entry_ok_fp == pre_entry_ok_fp
                        )
                    should_chain_entry_enrich = not already_synthesized
            if should_chain_entry_enrich:
                await enqueue_or_mark_rerun(
                    session,
                    job_type="enrich_digest_entry",
                    dedupe_key=f"item:{item_id}:entry:{entry_id}",
                    feed_id=feed_id,
                    item_id=item_id,
                    run_id=run_id or job.run_id,
                    priority=10,
                    max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                    payload={
                        "entry_id": entry_id,
                        "content_kind": cur_feed.content_kind if cur_feed is not None else "digest",
                    },
                    bump_existing=True,
                )
        elif trigger_reason == "user_request":
            # Coupled to enrich_item.py (priority==10 skips inheritance), + skip_inheritance
            await enqueue_or_mark_rerun(
                session,
                job_type="enrich_item",
                dedupe_key=f"item:{item_id}",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
                priority=10,
                max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                payload={"is_backfill": False, "force": True, "skip_inheritance": True},
                bump_existing=True,
            )
        elif cur_feed is not None and cur_feed.status == "active":
            any_ok_persisted = (
                any(o.fetch_status == "ok" for o in outcomes_to_persist)
                or bool(existing_fresh_urls)
                or preserved_existing_ok > 0
            )
            if payload_force_enrich:
                # GD-15: Research Recent forces priority-30 (< 50) re-enrichment even for read items
                await enqueue_or_mark_rerun(
                    session,
                    job_type="enrich_item",
                    dedupe_key=f"item:{item_id}",
                    feed_id=feed_id,
                    item_id=item_id,
                    run_id=run_id or job.run_id,
                    priority=30,
                    max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                    payload={
                        "is_backfill": False,
                        "force": True,
                        "skip_inheritance": payload_skip_inheritance or any_ok_persisted,
                    },
                    bump_existing=True,
                )
            else:
                await enqueue_or_mark_rerun(
                    session,
                    job_type="enrich_item",
                    dedupe_key=f"item:{item_id}",
                    feed_id=feed_id,
                    item_id=item_id,
                    run_id=run_id or job.run_id,
                    priority=90 if is_backfill else 50,
                    max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                    payload={
                        "is_backfill": is_backfill,
                        "skip_inheritance": payload_skip_inheritance or any_ok_persisted,
                    },
                    bump_existing=not is_backfill,
                )

        # Determine metric_status (E2, Z-01-F1): preserved existing 'ok' rows count as ok
        # and are excluded from persisted_failed / persisted_skipped.
        persisted_ok = (
            sum(1 for o in written_outcomes if o.fetch_status == "ok") + preserved_existing_ok
        )
        persisted_skipped = sum(
            1 for o in written_outcomes if o.fetch_status == "skipped_guardrail"
        )
        persisted_failed = sum(1 for o in written_outcomes if o.fetch_status == "failed")
        if not cur_research_enabled:
            metric_status = "skipped"
        elif persisted_ok > 0:
            metric_status = "ok"
        elif persisted_failed > 0:
            metric_status = "failed"
        else:
            metric_status = "skipped"

        session.add(
            StageMetric(
                run_id=run_id or job.run_id,
                job_type="mini_research",
                feed_id=feed_id,
                item_id=item_id,
                status=metric_status,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
            )
        )

        # Emit item upserts LAST (sync_state strictly after jobs, C10) incl. inherited peers (F-06)
        if rows_written:
            sync_events = [SyncEvent("item", it.id, "upsert") for it in locked_items]
            await sync_log.record(session, sync_events)

        await session.commit()

    return MiniResearchOutcome(
        metric_status=metric_status,
        completed_atomically=True,
        lease_lost=False,
        sources_ok=persisted_ok,
        sources_skipped=persisted_skipped,
        sources_failed=persisted_failed,
        rerun_enqueued=rerun_enqueued,
        cache_hits=cache_hits,
    )


async def handle_reaped_research_dead_letter(
    session_factory: async_sessionmaker[AsyncSession],
    item_id: uuid.UUID,
    error_message: str,
    job_payload: dict[str, Any],
) -> None:
    """Dead-letter / reaper callback for mini_research: always chain enrich_item (C12, X-03-F4).

    1h §6.3 guard: when `entry_id` is set (per-entry Dig Deeper), log and do NOT chain a full-item
    `enrich_item` — the parent digest already holds its current enrichment and prior `ok` entry
    sources remain intact (`D9`/`Z-01`).
    """
    raw_entry_id = job_payload.get("entry_id")
    if isinstance(raw_entry_id, str) and raw_entry_id.strip():
        logger.warning(
            "mini_research_entry_dead_letter",
            extra={
                "item_id": str(item_id),
                "entry_id": raw_entry_id.strip(),
                "error": sanitize_research_error(error_message),
            },
        )
        return

    is_backfill = bool(job_payload.get("is_backfill", False))
    trigger = str(job_payload.get("trigger_reason") or "feed_policy")
    async with session_factory() as session:
        locked_item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if locked_item is None:
            await session.rollback()
            return
        cur_feed = await session.get(Feed, locked_item.feed_id)
        if cur_feed is None:
            await session.rollback()
            return
        if trigger == "user_request" or (
            cur_feed.status == "active" and locked_item.state == "unread"
        ):
            await enqueue_or_mark_rerun(
                session,
                job_type="enrich_item",
                dedupe_key=f"item:{item_id}",
                feed_id=cur_feed.id,
                item_id=item_id,
                priority=10 if trigger == "user_request" else (90 if is_backfill else 50),
                max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                payload={"is_backfill": is_backfill, "force": trigger == "user_request"},
                bump_existing=trigger == "user_request" or (not is_backfill),
            )
        logger.warning(
            "mini_research_dead_letter_chained_enrich",
            extra={"item_id": str(item_id), "error": sanitize_research_error(error_message)},
        )
        await session.commit()
