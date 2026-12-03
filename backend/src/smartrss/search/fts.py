"""PostgreSQL full-text archive search, search_vector maintenance, and reindex (§8, 1d §7.2)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.db.models import Feed, Item, ItemEnrichment, ItemTag, ResearchSource, Tag
from smartrss.db.sync_log import execute_synced
from smartrss.domain.clustering import ENRICHED_STATUSES
from smartrss.domain.digest import build_digest_entries_fts_text
from smartrss.domain.fts_text import (
    MAX_FTS_BODY_CHARS,
    SnippetFragment,
    parse_headline_fragments,
    prepare_headline_input,
    strip_html_to_plain_text,
    validate_fts_language,
)
from smartrss.domain.sync_merge import derive_lead_excerpt
from smartrss.llm.schema import sanitize_error_summary

SEARCH_VECTOR_BATCH_SIZE = 500


class NegationOnlySearchQueryError(ValueError):
    """Raised when a search query has no positive required lexeme (querytree = 'T'; P-13)."""


@dataclass(frozen=True, slots=True)
class SearchVectorInput:
    """Fields required to rebuild items.search_vector (incl. 1d enrichment & 1f research)."""

    item_id: uuid.UUID
    title: str
    author: str | None
    raw_summary: str | None
    extracted_text: str | None
    tldr: str | None = None
    takeaways: Sequence[str] = ()
    tags: Sequence[str] = ()
    research_context: str | None = None
    research_source_titles: Sequence[str] = ()
    digest_entries_text: str | None = None


@dataclass(frozen=True, slots=True)
class SearchResultRow:
    """Single full-text search hit with slim item fields, enrichment, tags, rank, and snippets."""

    id: uuid.UUID
    feed_id: uuid.UUID
    cluster_id: uuid.UUID | None
    raw_url: str
    canonical_url: str
    title: str
    author: str | None
    published_at: datetime | None
    fetched_at: datetime
    lead_excerpt: str | None
    extraction_status: str
    state: str
    is_starred: bool
    read_at: datetime | None
    starred_at: datetime | None
    expired_at: datetime | None
    unexpired_at: datetime | None
    read_state_updated_at: datetime
    starred_updated_at: datetime
    ingest_sync_seq: int
    updated_at: datetime
    rank: float | None
    snippet: list[list[SnippetFragment]]
    enrichment: dict[str, Any] | None = None
    tags: list[str] = field(default_factory=list)
    enclosure_url: str | None = None
    enclosure_type: str | None = None


@dataclass(frozen=True, slots=True)
class SearchPageResult:
    """Paginated archive search result returned by search_items()."""

    query: str | None
    sort: Literal["relevance", "newest"]
    total: int
    limit: int
    offset: int
    results: list[SearchResultRow]


_UPDATE_SEARCH_VECTOR_SQL = sa.text(
    """
    UPDATE items
    SET search_vector =
        setweight(to_tsvector(CAST(:fts_cfg AS regconfig), COALESCE(:title, '')), 'A') ||
        setweight(to_tsvector(CAST(:fts_cfg AS regconfig), COALESCE(:weight_b, '')), 'B') ||
        setweight(to_tsvector(CAST(:fts_cfg AS regconfig), COALESCE(:weight_c, '')), 'C') ||
        setweight(to_tsvector(CAST(:fts_cfg AS regconfig), COALESCE(:body_slice, '')), 'D')
    WHERE id = :item_id
    """
)


def _build_vector_params(entry: SearchVectorInput, fts_cfg: str) -> dict[str, Any]:
    weight_b_parts = [
        p
        for p in (
            entry.author or "",
            " ".join(entry.tags),
            entry.tldr or "",
            entry.research_context or "",
        )
        if p.strip()
    ]
    summary_plain = strip_html_to_plain_text(entry.raw_summary)
    source_titles = " ".join(t for t in entry.research_source_titles if t and t.strip())
    weight_c_parts = [
        p
        for p in (
            " ".join(entry.takeaways),
            source_titles,
            entry.digest_entries_text or "",
            summary_plain,
        )
        if p.strip()
    ]
    return {
        "fts_cfg": fts_cfg,
        "item_id": entry.item_id,
        "title": entry.title or "",
        "weight_b": " ".join(weight_b_parts),
        "weight_c": " ".join(weight_c_parts),
        "body_slice": (entry.extracted_text or "")[:MAX_FTS_BODY_CHARS],
    }


def _build_vector_params_batch(
    entries: Sequence[SearchVectorInput],
    fts_cfg: str,
) -> list[dict[str, Any]]:
    return [_build_vector_params(entry, fts_cfg) for entry in entries]


def _prepare_page_texts(
    rows: Sequence[tuple[str, str | None, str | None]],
    *,
    need_headline: bool,
) -> tuple[list[str], list[str | None]]:
    """Strip HTML and derive headline inputs + lead_excerpts off the event loop (K-03, L3)."""
    headline_inputs: list[str] = []
    lead_excerpts: list[str | None] = []
    for title, raw_summary_slice, extracted_text_slice in rows:
        if need_headline:
            headline_inputs.append(
                prepare_headline_input(
                    title=title,
                    raw_summary=raw_summary_slice,
                    extracted_text=extracted_text_slice,
                )
            )
        lead_excerpts.append(
            derive_lead_excerpt(
                extracted_text=extracted_text_slice,
                raw_summary=raw_summary_slice,
            )
        )
    return headline_inputs, lead_excerpts


def _parse_headlines_batch(
    raw_headlines: Sequence[str | None],
) -> list[list[list[SnippetFragment]]]:
    return [parse_headline_fragments(str(raw or "")) for raw in raw_headlines]


async def rebuild_item_search_vector(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    title: str,
    author: str | None,
    raw_summary: str | None,
    extracted_text: str | None,
    tldr: str | None = None,
    takeaways: Sequence[str] = (),
    tags: Sequence[str] = (),
    research_context: str | None = None,
    research_source_titles: Sequence[str] = (),
    digest_entries_text: str | None = None,
    fts_language: str = "english",
) -> None:
    """Rebuild items.search_vector for a single item without emitting a sync_changes event."""
    fts_cfg = validate_fts_language(fts_language)
    entry = SearchVectorInput(
        item_id=item_id,
        title=title,
        author=author,
        raw_summary=raw_summary,
        extracted_text=extracted_text,
        tldr=tldr,
        takeaways=tuple(takeaways),
        tags=tuple(tags),
        research_context=research_context,
        research_source_titles=tuple(research_source_titles),
        digest_entries_text=digest_entries_text,
    )
    params = await asyncio.to_thread(_build_vector_params, entry, fts_cfg)
    await execute_synced(session, _UPDATE_SEARCH_VECTOR_SQL.bindparams(**params), lambda _res: [])


async def load_research_source_titles_batch(
    session: AsyncSession,
    item_ids: Sequence[uuid.UUID],
    *,
    inherited_from_by_item: dict[uuid.UUID, uuid.UUID] | None = None,
) -> dict[uuid.UUID, list[str]]:
    """Batch-load research_sources.title (hydrating primary titles for inherited peers, D7)."""
    if not item_ids:
        return {}

    own_rows = (
        await session.execute(
            sa.select(ResearchSource.item_id, ResearchSource.title)  # research_source_scope: all
            .where(
                ResearchSource.item_id == sa.any_(sa.cast(list(item_ids), sa.ARRAY(sa.UUID()))),
                ResearchSource.title.is_not(None),
            )
            .order_by(ResearchSource.created_at.asc(), ResearchSource.id.asc())
        )
    ).all()
    titles_map: dict[uuid.UUID, list[str]] = {}
    for iid, title in own_rows:
        if title and title.strip():
            titles_map.setdefault(iid, []).append(title.strip())

    # Hydrate primary source titles for inherited peers that have zero own item-level rows (HD-01)
    if inherited_from_by_item:
        missing_peer_to_primary: dict[uuid.UUID, uuid.UUID] = {
            peer_id: primary_id
            for peer_id, primary_id in inherited_from_by_item.items()
            if peer_id not in titles_map
        }
        if missing_peer_to_primary:
            # Check which peers actually have zero own item-level rows (even untitled ones)
            own_any_ids = set(
                (
                    await session.execute(
                        sa.select(ResearchSource.item_id)
                        .where(
                            ResearchSource.item_id
                            == sa.any_(
                                sa.cast(list(missing_peer_to_primary.keys()), sa.ARRAY(sa.UUID()))
                            ),
                            ResearchSource.entry_id.is_(None),
                        )
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            need_primary = {
                pid: prim for pid, prim in missing_peer_to_primary.items() if pid not in own_any_ids
            }
            if need_primary:
                primary_ids = sorted(set(need_primary.values()))
                prim_rows = (
                    await session.execute(
                        sa.select(ResearchSource.item_id, ResearchSource.title)
                        .where(
                            ResearchSource.item_id
                            == sa.any_(sa.cast(primary_ids, sa.ARRAY(sa.UUID()))),
                            ResearchSource.entry_id.is_(None),
                            ResearchSource.title.is_not(None),
                        )
                        .order_by(ResearchSource.created_at.asc(), ResearchSource.id.asc())
                    )
                ).all()
                prim_titles: dict[uuid.UUID, list[str]] = {}
                for pid, title in prim_rows:
                    if title and title.strip():
                        prim_titles.setdefault(pid, []).append(title.strip())
                for peer_id, prim_id in need_primary.items():
                    if prim_id in prim_titles:
                        titles_map[peer_id] = list(prim_titles[prim_id])

    return titles_map


async def rebuild_items_search_vectors_batch(
    session: AsyncSession,
    entries: Sequence[SearchVectorInput],
    *,
    fts_language: str = "english",
) -> None:
    """Rebuild items.search_vector for a batch of items inside the caller's transaction."""
    if not entries:
        return
    fts_cfg = validate_fts_language(fts_language)
    # Offload CPU-heavy HTML stripping to a worker thread so event loop stays responsive (K-03, L3)
    params_list = await asyncio.to_thread(_build_vector_params_batch, entries, fts_cfg)
    for params in params_list:
        await execute_synced(
            session,
            _UPDATE_SEARCH_VECTOR_SQL.bindparams(**params),
            lambda _res: [],
        )


async def _load_batch_enrichment_and_tags(
    session: AsyncSession,
    item_ids: Sequence[uuid.UUID],
) -> tuple[dict[uuid.UUID, dict[str, Any]], dict[uuid.UUID, list[str]]]:
    """Batch-load current ItemEnrichment dicts and sorted tag slugs for a chunk of item IDs."""
    if not item_ids:
        return {}, {}

    enr_rows = (
        (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == sa.any_(sa.cast(list(item_ids), sa.ARRAY(sa.UUID()))),
                    ItemEnrichment.is_current.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    enr_map: dict[uuid.UUID, dict[str, Any]] = {}
    for enr in enr_rows:
        enr_map[enr.item_id] = {
            "status": enr.status,
            "inherited_from_item_id": enr.inherited_from_item_id,
            "tldr": enr.tldr,
            "takeaways": list(enr.takeaways or []),
            "depth_type": enr.depth_type,
            "relevance_tier": enr.relevance_tier,
            "relevance_rationale": enr.relevance_rationale,
            "research_context": enr.research_context,
            "model_name": enr.model_name,
            "error_summary": (
                sanitize_error_summary(enr.error_message) if enr.status == "failed" else None
            ),
            "calibration_examples_count": len(enr.calibration_example_item_ids or []),
            "digest_entries": enr.digest_entries,
            "digest_teaser_kind": enr.digest_teaser_kind,
            "created_at": enr.created_at,
        }

    tag_rows = (
        await session.execute(
            sa.select(ItemTag.item_id, Tag.slug)
            .join(Tag, Tag.id == ItemTag.tag_id)
            .where(ItemTag.item_id == sa.any_(sa.cast(list(item_ids), sa.ARRAY(sa.UUID()))))
            .order_by(Tag.slug.asc())
        )
    ).all()
    tags_map: dict[uuid.UUID, list[str]] = {}
    for iid, slug in tag_rows:
        tags_map.setdefault(iid, []).append(slug)

    return enr_map, tags_map


async def reindex_all_items(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    fts_language: str = "english",
    batch_size: int = SEARCH_VECTOR_BATCH_SIZE,
) -> int:
    """Rebuild items.search_vector across the full archive (with enriched fields) in batches."""
    fts_cfg = validate_fts_language(fts_language)
    total_reindexed = 0
    last_id: uuid.UUID | None = None

    while True:
        async with session_factory() as session:
            stmt = (
                sa.select(
                    Item.id,
                    Item.title,
                    Item.author,
                    Item.raw_summary,
                    Item.extraction_status,
                    sa.func.left(Item.extracted_text, MAX_FTS_BODY_CHARS).label("body_slice"),
                )
                .order_by(Item.id.asc())
                .limit(batch_size)
            )
            if last_id is not None:
                stmt = stmt.where(Item.id > last_id)

            rows = (await session.execute(stmt)).all()
            if not rows:
                break

            batch_ids = [r.id for r in rows]
            enr_map, tags_map = await _load_batch_enrichment_and_tags(session, batch_ids)
            inherited_map: dict[uuid.UUID, uuid.UUID] = {
                iid: enr["inherited_from_item_id"]
                for iid, enr in enr_map.items()
                if enr.get("status") == "inherited"
                and enr.get("inherited_from_item_id") is not None
            }
            src_titles_map = await load_research_source_titles_batch(
                session, batch_ids, inherited_from_by_item=inherited_map
            )

            entries = []
            for r in rows:
                enr = enr_map.get(r.id)
                is_ok = enr is not None and enr.get("status") in ENRICHED_STATUSES
                entries.append(
                    SearchVectorInput(
                        item_id=r.id,
                        title=r.title,
                        author=r.author,
                        raw_summary=r.raw_summary,
                        extracted_text=r.body_slice if r.extraction_status == "ok" else None,
                        tldr=enr["tldr"] if is_ok and enr is not None else None,
                        takeaways=enr["takeaways"] if is_ok and enr is not None else (),
                        tags=tags_map.get(r.id, ()),
                        research_context=enr["research_context"]
                        if is_ok and enr is not None
                        else None,
                        research_source_titles=src_titles_map.get(r.id, ()),
                        digest_entries_text=(
                            build_digest_entries_fts_text(enr.get("digest_entries"))
                            if is_ok and enr is not None
                            else None
                        ),
                    )
                )
            await rebuild_items_search_vectors_batch(session, entries, fts_language=fts_cfg)
            await session.commit()

            total_reindexed += len(rows)
            last_id = rows[-1].id

    return total_reindexed


async def search_items(
    session: AsyncSession,
    *,
    q: str | None = None,
    feed_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    state: Literal["unread", "read", "expired"] | None = None,
    is_starred: bool | None = None,
    tag: str | None = None,
    depth: str | None = None,
    min_tier: int | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    sort: Literal["relevance", "newest"] = "relevance",
    limit: int = 20,
    offset: int = 0,
    fts_language: str = "english",
) -> SearchPageResult:
    """Execute full-archive PostgreSQL FTS with enrichment/tag filters and XSS-safe snippets."""
    fts_cfg = validate_fts_language(fts_language)
    cleaned_q = q.strip() if q is not None and q.strip() else None
    effective_sort: Literal["relevance", "newest"] = "newest" if cleaned_q is None else sort

    if cleaned_q is not None:
        inspect_row = (
            await session.execute(
                sa.text(
                    """
                    WITH parsed AS (
                        SELECT websearch_to_tsquery(CAST(:fts_cfg AS regconfig), :q) AS tsq
                    )
                    SELECT numnode(tsq) AS nn, querytree(tsq) AS qt FROM parsed
                    """
                ),
                {"fts_cfg": fts_cfg, "q": cleaned_q},
            )
        ).one()
        if int(inspect_row.nn) == 0:
            return SearchPageResult(
                query=cleaned_q,
                sort=effective_sort,
                total=0,
                limit=limit,
                offset=offset,
                results=[],
            )
        if inspect_row.qt == "T":
            raise NegationOnlySearchQueryError(
                "Search query must include at least one positive required search term"
            )

    conditions: list[Any] = []
    if feed_id is not None:
        conditions.append(Item.feed_id == feed_id)
    if category_id is not None:
        conditions.append(Feed.category_id == category_id)
    if state is not None:
        conditions.append(Item.state == state)
    if is_starred is not None:
        conditions.append(Item.is_starred.is_(is_starred))
    if tag is not None and tag.strip():
        tag_slug = tag.strip().lower()
        conditions.append(
            sa.exists(
                sa.select(sa.literal(1))
                .select_from(ItemTag)
                .join(Tag, Tag.id == ItemTag.tag_id)
                .where(ItemTag.item_id == Item.id, Tag.slug == tag_slug)
            )
        )
    if depth is not None or min_tier is not None:
        enr_conds: list[Any] = [
            ItemEnrichment.item_id == Item.id,
            ItemEnrichment.is_current.is_(True),
            ItemEnrichment.status.in_(ENRICHED_STATUSES),
        ]
        if depth is not None:
            enr_conds.append(ItemEnrichment.depth_type == depth)
        if min_tier is not None:
            enr_conds.append(ItemEnrichment.relevance_tier >= min_tier)
        conditions.append(
            sa.exists(sa.select(sa.literal(1)).select_from(ItemEnrichment).where(*enr_conds))
        )

    effective_date_col = sa.func.coalesce(Item.published_at, Item.fetched_at)
    if date_from is not None:
        conditions.append(effective_date_col >= date_from)
    if date_to is not None:
        conditions.append(effective_date_col <= date_to)

    tsq_expr: Any = None
    regconfig_expr = sa.text("CAST(:fts_cfg AS regconfig)")
    if cleaned_q is not None:
        tsq_expr = sa.func.websearch_to_tsquery(regconfig_expr, cleaned_q)
        conditions.append(Item.search_vector.op("@@")(tsq_expr))

    count_stmt = sa.select(sa.func.count(Item.id))
    if category_id is not None:
        count_stmt = count_stmt.join(Feed, Feed.id == Item.feed_id)
    if conditions:
        count_stmt = count_stmt.where(*conditions)

    query_params: dict[str, Any] = {"fts_cfg": fts_cfg} if cleaned_q is not None else {}
    total = int((await session.execute(count_stmt, query_params)).scalar_one())
    if total == 0:
        return SearchPageResult(
            query=cleaned_q,
            sort=effective_sort,
            total=0,
            limit=limit,
            offset=offset,
            results=[],
        )

    rank_col: Any = (
        sa.func.ts_rank_cd(Item.search_vector, tsq_expr)
        if cleaned_q is not None
        else sa.literal(None)
    )

    page_stmt = sa.select(
        Item.id,
        Item.feed_id,
        Item.cluster_id,
        Item.raw_url,
        Item.canonical_url,
        Item.title,
        Item.author,
        Item.published_at,
        Item.fetched_at,
        sa.func.left(Item.raw_summary, MAX_FTS_BODY_CHARS).label("raw_summary_slice"),
        sa.func.left(Item.extracted_text, MAX_FTS_BODY_CHARS).label("extracted_text_slice"),
        Item.extraction_status,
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
        Item.enclosure_url,
        Item.enclosure_type,
        rank_col.label("rank"),
    )
    if category_id is not None:
        page_stmt = page_stmt.join(Feed, Feed.id == Item.feed_id)
    if conditions:
        page_stmt = page_stmt.where(*conditions)

    if effective_sort == "relevance" and cleaned_q is not None:
        page_stmt = page_stmt.order_by(
            rank_col.desc(),
            effective_date_col.desc(),
            Item.id.desc(),
        )
    else:
        page_stmt = page_stmt.order_by(effective_date_col.desc(), Item.id.desc())

    page_rows = (await session.execute(page_stmt.limit(limit).offset(offset), query_params)).all()
    enr_map, tags_map = await _load_batch_enrichment_and_tags(session, [r.id for r in page_rows])

    batched_headline_sql = sa.text(
        """
        SELECT u.ord,
               ts_headline(
                   CAST(:fts_cfg AS regconfig),
                   u.plain_text,
                   websearch_to_tsquery(CAST(:fts_cfg AS regconfig), :q),
                   'StartSel=' || chr(2) || ', StopSel=' || chr(3)
                   || ', MaxWords=35, MinWords=15, MaxFragments=2, FragmentDelimiter="'
                   || chr(4) || '"'
               ) AS hl
        FROM unnest(CAST(:texts AS text[])) WITH ORDINALITY AS u(plain_text, ord)
        ORDER BY u.ord ASC
        """
    )

    row_text_inputs = [
        (
            row.title,
            row.raw_summary_slice,
            row.extracted_text_slice if row.extraction_status == "ok" else None,
        )
        for row in page_rows
    ]
    headline_inputs, lead_excerpts = await asyncio.to_thread(
        _prepare_page_texts,
        row_text_inputs,
        need_headline=cleaned_q is not None,
    )

    snippets_by_row: list[list[list[SnippetFragment]]]
    if cleaned_q is not None and headline_inputs:
        hl_rows = (
            await session.execute(
                batched_headline_sql,
                {"fts_cfg": fts_cfg, "texts": headline_inputs, "q": cleaned_q},
            )
        ).all()
        raw_headlines: list[str | None] = [
            str(cast_hl) if cast_hl is not None else None for _ord, cast_hl in hl_rows
        ]
        snippets_by_row = await asyncio.to_thread(_parse_headlines_batch, raw_headlines)
    else:
        snippets_by_row = [[] for _ in page_rows]

    results: list[SearchResultRow] = []
    for row, lead_excerpt, snippet in zip(page_rows, lead_excerpts, snippets_by_row, strict=True):
        results.append(
            SearchResultRow(
                id=row.id,
                feed_id=row.feed_id,
                cluster_id=row.cluster_id,
                raw_url=row.raw_url,
                canonical_url=row.canonical_url,
                title=row.title,
                author=row.author,
                published_at=row.published_at,
                fetched_at=row.fetched_at,
                lead_excerpt=lead_excerpt,
                extraction_status=row.extraction_status,
                state=row.state,
                is_starred=row.is_starred,
                read_at=row.read_at,
                starred_at=row.starred_at,
                expired_at=row.expired_at,
                unexpired_at=row.unexpired_at,
                read_state_updated_at=row.read_state_updated_at,
                starred_updated_at=row.starred_updated_at,
                ingest_sync_seq=row.ingest_sync_seq,
                updated_at=row.updated_at,
                rank=float(row.rank) if row.rank is not None else None,
                snippet=snippet,
                enrichment=enr_map.get(row.id),
                tags=tags_map.get(row.id, []),
                enclosure_url=row.enclosure_url,
                enclosure_type=row.enclosure_type,
            )
        )

    return SearchPageResult(
        query=cleaned_q,
        sort=effective_sort,
        total=total,
        limit=limit,
        offset=offset,
        results=results,
    )
