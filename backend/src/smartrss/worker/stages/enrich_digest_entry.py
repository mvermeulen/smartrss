"""Per-entry Dig Deeper synthesis & "Also in Your Feeds" coverage stages (1h §5.2, §6.3).

Critical core module (>= 90% coverage gate):
- `compute_digest_coverage_matches`: shared Signal 1 (exact canonical URL) + Signal 2
  (batched embedding + pgvector LATERAL scan) matcher with graceful embed-outage degradation.
- `run_enrich_digest_entry`: single compact LLM synthesis for one digest/podcast entry
  (patching ONLY that entry's JSONB dict under Item FOR UPDATE, rewriting podcast gist when
  grounded, rebuilding FTS, fenced job complete, item sync upsert).
- `run_refresh_digest_coverage`: embedding-only post-enrichment coverage refresh (+12h / +48h)
  inside LOCK_LLM_SLOT with diff-gated JSONB update and zero chat LLM calls (HD-03 / Q-5).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.config import get_settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    InterestProfile,
    Item,
    ItemEnrichment,
    ItemTag,
    ItemTranscript,
    Job,
    ResearchSource,
    Tag,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.domain.audio import (
    MIN_TRANSCRIPT_WINDOW_WORDS,
    compute_next_timestamp_map,
    slice_transcript_window,
)
from smartrss.domain.clustering import build_embedding_input, is_dedupable_canonical_url
from smartrss.domain.digest import (
    DIGEST_COVERAGE_LOOKAHEAD_DAYS,
    DIGEST_COVERAGE_LOOKBACK_DAYS,
    DIGEST_EMBED_BATCH_SIZE,
    MAX_ALSO_IN_FEEDS_PER_ENTRY,
    RawCoverageCandidate,
    bound_digest_entries_serialized,
    build_digest_entries_fts_text,
    rank_coverage_matches,
    resolve_digest_coverage_threshold,
)
from smartrss.domain.llm_config import EffectiveLLMConfig, resolve_effective_llm_config
from smartrss.domain.research import compute_research_sources_fingerprint
from smartrss.feedback.service import load_active_feed_instruction_texts
from smartrss.jobs.queue import (
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    complete_job_with_payload,
    enqueue_or_mark_rerun,
    fail_job_with_payload,
)
from smartrss.llm.adapter import (
    EnrichmentParseError,
    LLMAdapter,
    LLMAdapterError,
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
from smartrss.llm.prompts import (
    MIN_RESEARCH_FALLBACK_TOKENS,
    DigestEntryPromptInput,
    PromptConfigOverflowError,
    ResearchSourcePromptInput,
    build_digest_entries_prompt,
    build_digest_entry_research_prompt,
    compute_context_scaled_budgets,
    compute_overflow_retry_research_budget,
)
from smartrss.search.fts import load_research_source_titles_batch, rebuild_item_search_vector

logger = logging.getLogger(__name__)

URL_CHUNK_SIZE = 500
MAX_OVERFLOW_RETRIES = 3


@dataclass(frozen=True, slots=True)
class EnrichDigestEntryOutcome:
    metric_status: str  # "ok" | "skipped" | "failed"
    completed_atomically: bool = True
    lease_lost: bool = False
    rerun_enqueued: bool = False
    model_name: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RefreshDigestCoverageOutcome:
    metric_status: str  # "ok" | "skipped"
    completed_atomically: bool = True
    lease_lost: bool = False
    entries_updated: int = 0
    embed_skipped: bool = False


@dataclass(frozen=True, slots=True)
class GroundDigestTranscriptOutcome:
    metric_status: str  # "ok" | "skipped" | "failed"
    completed_atomically: bool = True
    lease_lost: bool = False
    entries_updated: int = 0
    model_name: str | None = None
    error: str | None = None


def _format_pgvector_literal(vec: Sequence[float]) -> str:
    return "[" + ",".join(f"{float(x):.8f}" for x in vec) + "]"


async def compute_digest_coverage_matches(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter | None,
    *,
    digest_feed_id: uuid.UUID,
    anchor_ts: datetime,
    editorial_entries: Sequence[Mapping[str, Any]],
    clustering_enabled: bool,
    embed_model: str,
    model_thresholds: Mapping[str, Any] | None = None,
    embed_breaker_open: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """Compute normalized `also_in_feeds` matches for editorial digest entries (1h §5.2, HD-07).

    Returns `(matches_by_entry_id, embed_skipped)`.
    Signal 1 (exact canonical URL) always runs with zero embedding cost.
    Signal 2 (batched embedding + pgvector LATERAL scan) runs inside the caller's LOCK_LLM_SLOT
    and degrades gracefully to Signal 1 on any LLMAdapterError without opening the chat breaker.
    """
    if not editorial_entries:
        return {}, False

    lo = anchor_ts - timedelta(days=DIGEST_COVERAGE_LOOKBACK_DAYS)
    hi = anchor_ts + timedelta(days=DIGEST_COVERAGE_LOOKAHEAD_DAYS)

    candidates_by_entry: dict[str, list[RawCoverageCandidate]] = {
        str(e["entry_id"]): [] for e in editorial_entries if e.get("entry_id")
    }

    # --- Signal 1: Exact Canonical URL Match ---
    url_to_entry_ids: dict[str, list[str]] = {}
    for entry in editorial_entries:
        eid = str(entry.get("entry_id") or "")
        if not eid:
            continue
        for link in entry.get("links") or ():
            if not isinstance(link, Mapping):
                continue
            canon = str(link.get("canonical_url") or "").strip()
            if canon and is_dedupable_canonical_url(canon):
                url_to_entry_ids.setdefault(canon, []).append(eid)

    if url_to_entry_ids:
        all_urls = sorted(url_to_entry_ids.keys())
        url_sql = sa.text(
            """
            SELECT i.id AS item_id,
                   i.feed_id AS feed_id,
                   i.canonical_url AS canonical_url,
                   COALESCE(i.published_at, i.fetched_at) AS eff_ts
            FROM items i
            JOIN feeds f ON f.id = i.feed_id
            WHERE i.canonical_url = ANY(CAST(:urls AS text[]))
              AND i.feed_id <> CAST(:digest_feed_id AS uuid)
              AND f.status <> 'unsubscribed'
              AND COALESCE(i.published_at, i.fetched_at) BETWEEN :lo AND :hi
            ORDER BY eff_ts DESC, i.id ASC
            """
        )
        async with session_factory() as session:
            for start in range(0, len(all_urls), URL_CHUNK_SIZE):
                chunk = all_urls[start : start + URL_CHUNK_SIZE]
                rows = (
                    await session.execute(
                        url_sql,
                        {
                            "urls": chunk,
                            "digest_feed_id": digest_feed_id,
                            "lo": lo,
                            "hi": hi,
                        },
                    )
                ).all()
                for row in rows:
                    matched_item_id = str(row.item_id)
                    matched_feed_id = str(row.feed_id)
                    for eid in url_to_entry_ids.get(row.canonical_url, ()):
                        candidates_by_entry.setdefault(eid, []).append(
                            RawCoverageCandidate(
                                item_id=matched_item_id,
                                feed_id=matched_feed_id,
                                match_type="exact_url",
                                similarity=None,
                            )
                        )

    # --- Signal 2: Entry-Length Embedding Match (zero DB tx during embed HTTP call, C1) ---
    signal2_ran = False
    clean_embed_model = (embed_model or "").strip()
    if (
        clustering_enabled
        and clean_embed_model
        and not embed_breaker_open
        and llm_adapter is not None
        and llm_adapter.embed_configured
    ):
        threshold = resolve_digest_coverage_threshold(clean_embed_model, model_thresholds)
        entry_ids_for_embed: list[str] = []
        embed_texts: list[str] = []
        for entry in editorial_entries:
            eid = str(entry.get("entry_id") or "")
            headline = str(entry.get("headline") or "").strip()
            if not eid or not headline:
                continue
            body = str(entry.get("gist") or entry.get("source_excerpt") or "").strip()
            embed_text, _kind, _hash = build_embedding_input(
                headline, body or None, None, clean_embed_model
            )
            entry_ids_for_embed.append(eid)
            embed_texts.append(embed_text)

        if not embed_texts:
            signal2_ran = True
        else:
            all_vectors: list[list[float]] = []
            embed_dims: int | None = None
            try:
                for start in range(0, len(embed_texts), DIGEST_EMBED_BATCH_SIZE):
                    batch_texts = embed_texts[start : start + DIGEST_EMBED_BATCH_SIZE]
                    res = await llm_adapter.embed(batch_texts, model=clean_embed_model)
                    if embed_dims is None:
                        embed_dims = res.dimensions
                    elif res.dimensions != embed_dims:
                        raise LLMAdapterError("Inconsistent embedding dimensions across batches")
                    all_vectors.extend(res.vectors)
            except LLMAdapterError as exc:
                logger.warning(
                    "digest_coverage_embed_skipped",
                    extra={
                        "digest_feed_id": str(digest_feed_id),
                        "embed_model": clean_embed_model,
                        "error": str(exc)[:300],
                    },
                )
            else:
                if embed_dims is not None and len(all_vectors) == len(entry_ids_for_embed):
                    vec_literals = [_format_pgvector_literal(v) for v in all_vectors]
                    lateral_sql = sa.text(
                        """
                        SELECT v.entry_id,
                               m.item_id,
                               m.feed_id,
                               m.sim,
                               m.eff_ts
                        FROM unnest(CAST(:entry_ids AS text[]), CAST(:vecs AS text[]))
                            AS v(entry_id, vec_txt)
                        CROSS JOIN LATERAL (
                            SELECT i.id AS item_id,
                                   i.feed_id AS feed_id,
                                   (1.0 - (ie.embedding <=> CAST(v.vec_txt AS vector)))::float8
                                       AS sim,
                                   COALESCE(i.published_at, i.fetched_at) AS eff_ts
                            FROM item_embeddings ie
                            JOIN items i ON i.id = ie.item_id
                            JOIN feeds f ON f.id = i.feed_id
                            WHERE ie.model_name = :model_name
                              AND ie.dimensions = :dimensions
                              AND i.feed_id <> CAST(:digest_feed_id AS uuid)
                              AND f.status <> 'unsubscribed'
                              AND f.content_kind = 'article'
                              AND COALESCE(i.published_at, i.fetched_at) BETWEEN :lo AND :hi
                              AND (1.0 - (ie.embedding <=> CAST(v.vec_txt AS vector))) >= :threshold
                            ORDER BY ie.embedding <=> CAST(v.vec_txt AS vector) ASC, i.id ASC
                            LIMIT :per_entry_limit
                        ) m
                        """
                    )
                    async with session_factory() as session:
                        sim_rows = (
                            await session.execute(
                                lateral_sql,
                                {
                                    "entry_ids": entry_ids_for_embed,
                                    "vecs": vec_literals,
                                    "model_name": clean_embed_model,
                                    "dimensions": embed_dims,
                                    "digest_feed_id": digest_feed_id,
                                    "lo": lo,
                                    "hi": hi,
                                    "threshold": threshold,
                                    "per_entry_limit": MAX_ALSO_IN_FEEDS_PER_ENTRY * 2,
                                },
                            )
                        ).all()
                        for row in sim_rows:
                            candidates_by_entry.setdefault(str(row.entry_id), []).append(
                                RawCoverageCandidate(
                                    item_id=str(row.item_id),
                                    feed_id=str(row.feed_id),
                                    match_type="embedding",
                                    similarity=float(row.sim),
                                )
                            )
                    signal2_ran = True

    embed_skipped = not signal2_ran

    ranked_by_entry: dict[str, list[dict[str, Any]]] = {}
    for eid, cands in candidates_by_entry.items():
        ranked_by_entry[eid] = rank_coverage_matches(cands, max_matches=MAX_ALSO_IN_FEEDS_PER_ENTRY)
    return ranked_by_entry, embed_skipped


async def run_enrich_digest_entry(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    claimed_attempt: int,
    queue_wait_ms: int,
    run_id: uuid.UUID | None = None,
    on_before_commit_lock: Callable[[], Awaitable[None]] | None = None,
    on_after_item_lock: Callable[[], Awaitable[None]] | None = None,
    effective_llm_config: EffectiveLLMConfig | None = None,
) -> EnrichDigestEntryOutcome:
    """Synthesize per-entry Dig Deeper research_context & podcast grounded_gist (1h §6.3)."""
    started = time.monotonic()
    item_id = job.item_id
    payload = dict(job.payload) if isinstance(job.payload, dict) else {}
    raw_entry_id = payload.get("entry_id")
    entry_id = (
        raw_entry_id.strip() if isinstance(raw_entry_id, str) and raw_entry_id.strip() else ""
    )

    if item_id is None or not entry_id:
        return EnrichDigestEntryOutcome(metric_status="skipped", completed_atomically=False)

    cfg = get_settings()

    # -----------------------------------------------------------------------
    # Step 1 — Short Read Tx (no LLM I/O, no locks held)
    # -----------------------------------------------------------------------
    async with session_factory() as session:
        item_feed = (
            await session.execute(
                sa.select(Item, Feed).join(Feed, Feed.id == Item.feed_id).where(Item.id == item_id)
            )
        ).one_or_none()
        cur_enr = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one_or_none()

        ok_sources: list[ResearchSource] = []
        if item_feed is not None and cur_enr is not None:
            ok_sources = list(
                (
                    await session.execute(
                        sa.select(ResearchSource)
                        .where(
                            ResearchSource.item_id == item_id,
                            ResearchSource.entry_id == entry_id,
                            ResearchSource.fetch_status == "ok",
                        )
                        .order_by(ResearchSource.created_at.asc(), ResearchSource.id.asc())
                    )
                )
                .scalars()
                .all()
            )

        matched_entry: dict[str, Any] | None = None
        if cur_enr is not None and isinstance(cur_enr.digest_entries, list):
            matched_entry = next(
                (
                    dict(e)
                    for e in cur_enr.digest_entries
                    if isinstance(e, dict) and e.get("entry_id") == entry_id
                ),
                None,
            )

        # 1i §6.3: Load optional transcript window for timestamped audio entries
        entry_transcript_window: str | None = None
        if (
            item_feed is not None
            and cur_enr is not None
            and matched_entry is not None
            and matched_entry.get("timestamp_seconds") is not None
            and isinstance(cur_enr.digest_entries, list)
        ):
            cur_tr = (
                await session.execute(
                    sa.select(ItemTranscript).where(
                        ItemTranscript.item_id == item_id,
                        ItemTranscript.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if cur_tr is not None and cur_tr.segments:
                app_s = await session.get(AppSettings, 1)
                pad_s = int(app_s.audio_transcript_window_pad_seconds) if app_s is not None else 10
                max_w = int(app_s.audio_transcript_window_max_words) if app_s is not None else 900
                next_ts_map = compute_next_timestamp_map(cur_enr.digest_entries)
                cand_win = slice_transcript_window(
                    cur_tr.segments,
                    timestamp_seconds=int(matched_entry["timestamp_seconds"]),
                    next_timestamp_seconds=next_ts_map.get(entry_id),
                    pad_seconds=pad_s,
                    max_words=max_w,
                )
                if len(cand_win.split()) >= MIN_TRANSCRIPT_WINDOW_WORDS:
                    entry_transcript_window = cand_win

        skip_reason: str | None = None
        if item_feed is None:
            skip_reason = "item_missing"
        elif item_feed[1].content_kind not in ("digest", "podcast"):
            skip_reason = "not_digest_or_podcast"
        elif cur_enr is None or matched_entry is None:
            skip_reason = "entry_missing"
        elif not ok_sources and not entry_transcript_window:
            skip_reason = "no_ok_sources"

        if skip_reason is not None:
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type="enrich_digest_entry",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=item_feed[1].id if item_feed is not None else job.feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
            )
            await session.commit()
            return EnrichDigestEntryOutcome(metric_status="skipped", lease_lost=not completed)

        assert item_feed is not None and cur_enr is not None and matched_entry is not None
        _item_row, feed_row = item_feed
        content_kind: Literal["digest", "podcast"] = (
            "podcast" if feed_row.content_kind == "podcast" else "digest"
        )
        feed_id = feed_row.id
        feed_title = feed_row.title
        feed_instructions = feed_row.curation_instructions or ""
        active_notes = await load_active_feed_instruction_texts(session, feed_id)

        profile = (
            await session.execute(
                sa.select(InterestProfile)
                .where(InterestProfile.is_active.is_(True))
                .order_by(InterestProfile.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        profile_md = profile.profile_markdown if profile is not None else ""

        app_settings_row = await session.get(AppSettings, 1)
        eff_llm_cfg = (
            effective_llm_config
            if effective_llm_config is not None
            else resolve_effective_llm_config(
                app_settings_row, cfg, server_n_ctx=getattr(llm_adapter, "server_n_ctx", None)
            )
        )
        effective_model = eff_llm_cfg.chat_model
        effective_num_ctx = eff_llm_cfg.num_ctx
        effective_thinking_mode = eff_llm_cfg.thinking_mode

        source_inputs = [
            ResearchSourcePromptInput(
                source_url=s.source_url,
                source_type=s.source_type,
                title=s.title,
                page_count=s.page_count,
                excerpt=s.extracted_excerpt or "",
            )
            for s in ok_sources
            if s.extracted_excerpt and s.extracted_excerpt.strip()
        ]
        step1_sources_fp = compute_research_sources_fingerprint(
            [(s.canonical_source_url, s.fetch_status, s.extracted_excerpt) for s in ok_sources]
        )

    if not source_inputs and not entry_transcript_window:
        async with session_factory() as session:
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type="enrich_digest_entry",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
            )
            await session.commit()
            return EnrichDigestEntryOutcome(metric_status="skipped", lease_lost=not completed)

    # -----------------------------------------------------------------------
    # Step 2 — Single Compact LLM Call with Y-10 Context Overflow Recovery
    # -----------------------------------------------------------------------
    research_budget_override: int | None = None
    call_result = None
    for overflow_attempt in range(MAX_OVERFLOW_RETRIES + 1):
        try:
            built = build_digest_entry_research_prompt(
                content_kind=content_kind,
                feed_title=feed_title,
                feed_curation_instructions=feed_instructions,
                interest_profile_markdown=profile_md,
                active_feed_notes=active_notes,
                entry_section=matched_entry.get("section"),
                entry_headline=str(matched_entry.get("headline") or ""),
                entry_gist=matched_entry.get("gist"),
                entry_source_excerpt=str(matched_entry.get("source_excerpt") or ""),
                entry_timestamp=matched_entry.get("timestamp"),
                research_sources=source_inputs,
                transcript_window=entry_transcript_window,
                effective_num_ctx=effective_num_ctx,
                max_output_tokens=cfg.llm_max_output_tokens,
                research_budget_override=research_budget_override,
            )
        except PromptConfigOverflowError as exc:
            raise LLMConfigOverflowError(str(exc)) from exc

        try:
            call_result = await llm_adapter.synthesize_digest_entry_research(
                built.messages,
                require_grounded_gist=(content_kind == "podcast"),
                model=effective_model,
                num_ctx=effective_num_ctx,
                thinking_mode=effective_thinking_mode,
                estimated_prompt_tokens=built.estimated_prompt_tokens,
                estimated_system_tokens=built.estimated_system_tokens,
            )
            break
        except (
            LLMUnavailableError,
            LLMModelNotFoundError,
            LLMAuthError,
            LLMConfigOverflowError,
            LLMUnconfiguredError,
        ):
            raise
        except (LLMContextLengthError, LLMContextTruncatedError) as exc:
            if overflow_attempt >= MAX_OVERFLOW_RETRIES:
                raise LLMConfigOverflowError(
                    f"Per-entry research prompt still overflows after shrinking: {exc}"
                ) from exc
            next_budget = compute_overflow_retry_research_budget(
                previous_research_budget=built.research_budget_tokens,
                previous_research_estimated_tokens=built.research_estimated_tokens,
                estimated_prompt_tokens=built.estimated_prompt_tokens,
                actual_prompt_tokens=exc.actual_prompt_tokens,
                effective_num_ctx=effective_num_ctx,
                max_output_tokens=cfg.llm_max_output_tokens,
                context_limit_tokens=exc.context_limit_tokens,
            )
            if next_budget < MIN_RESEARCH_FALLBACK_TOKENS:
                if built.research_budget_tokens <= MIN_RESEARCH_FALLBACK_TOKENS:
                    raise LLMConfigOverflowError(
                        f"Per-entry research prompt overflows minimum source budget: {exc}"
                    ) from exc
                next_budget = MIN_RESEARCH_FALLBACK_TOKENS
            research_budget_override = next_budget
            continue
        except (EnrichmentParseError, LLMResponseTooLargeError, LLMClientError) as exc:
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            async with session_factory() as session:
                await fail_job_with_payload(
                    session,
                    job_id=job.id,
                    job_type="enrich_digest_entry",
                    worker_id=worker_id,
                    claimed_attempt=claimed_attempt,
                    max_attempts=job.max_attempts,
                    error=str(exc)[:500],
                    queue_wait_ms=queue_wait_ms,
                    duration_ms=duration_ms,
                    feed_id=feed_id,
                    item_id=item_id,
                    run_id=run_id or job.run_id,
                )
                await session.commit()
            return EnrichDigestEntryOutcome(
                metric_status="failed",
                model_name=effective_model,
                error=str(exc),
            )

    assert call_result is not None
    if on_before_commit_lock is not None:
        await on_before_commit_lock()

    # -----------------------------------------------------------------------
    # Step 3 — Atomic Single-Entry Patch under Item FOR UPDATE (C1, C3, C10, D2, D7)
    # Lock order: items -> item_enrichments -> jobs -> sync_state
    # -----------------------------------------------------------------------
    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    async with session_factory() as session:
        locked_item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if on_after_item_lock is not None:
            await on_after_item_lock()

        if locked_item is None:
            await session.rollback()
            return EnrichDigestEntryOutcome(metric_status="skipped", lease_lost=True)

        # HI-07: Re-check feed.content_kind at commit time so reverting to 'article' mid-flight
        # skips patching instead of rewriting podcast gist / research_context.
        cur_feed_kind = (
            await session.execute(
                sa.select(Feed.content_kind).where(Feed.id == locked_item.feed_id)
            )
        ).scalar_one_or_none()
        if cur_feed_kind not in ("digest", "podcast"):
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type="enrich_digest_entry",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
                model_name=effective_model,
            )
            if not completed:
                await session.rollback()
                return EnrichDigestEntryOutcome(metric_status="skipped", lease_lost=True)
            await session.commit()
            return EnrichDigestEntryOutcome(
                metric_status="skipped",
                completed_atomically=True,
                lease_lost=False,
                model_name=effective_model,
            )

        cur_enr_locked = (
            await session.execute(
                sa.select(ItemEnrichment)
                .where(ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True))
                .with_for_update()
            )
        ).scalar_one_or_none()

        cur_ok_sources = list(
            (
                await session.execute(
                    sa.select(ResearchSource)
                    .where(
                        ResearchSource.item_id == item_id,
                        ResearchSource.entry_id == entry_id,
                        ResearchSource.fetch_status == "ok",
                    )
                    .order_by(ResearchSource.created_at.asc(), ResearchSource.id.asc())
                )
            )
            .scalars()
            .all()
        )
        cur_fp = compute_research_sources_fingerprint(
            [(s.canonical_source_url, s.fetch_status, s.extracted_excerpt) for s in cur_ok_sources]
        )
        if cur_fp != step1_sources_fp:
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type="enrich_digest_entry",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
                model_name=effective_model,
            )
            if not completed:
                await session.rollback()
                return EnrichDigestEntryOutcome(metric_status="skipped", lease_lost=True)
            if cur_ok_sources:
                await enqueue_or_mark_rerun(
                    session,
                    job_type="enrich_digest_entry",
                    dedupe_key=f"item:{item_id}:entry:{entry_id}",
                    feed_id=feed_id,
                    item_id=item_id,
                    run_id=run_id or job.run_id,
                    priority=10,
                    max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                    payload={"entry_id": entry_id, "content_kind": content_kind},
                    bump_existing=True,
                )
            await session.commit()
            return EnrichDigestEntryOutcome(
                metric_status="skipped",
                rerun_enqueued=bool(cur_ok_sources),
                model_name=effective_model,
            )

        patched = False
        updated_entries: list[dict[str, Any]] | None = None
        if cur_enr_locked is not None and isinstance(cur_enr_locked.digest_entries, list):
            cloned = [dict(e) if isinstance(e, dict) else e for e in cur_enr_locked.digest_entries]
            for entry in cloned:
                if isinstance(entry, dict) and entry.get("entry_id") == entry_id:
                    # HI-02 + HI-02-F1: Record research_sources_fp whenever synthesis produces a
                    # non-null research_context. If synthesis returns None, preserve any prior
                    # non-null research_context without advancing research_sources_fp so a future
                    # retry over changed sources still knows the stored context predates cur_fp.
                    if call_result.output.research_context is not None:
                        entry["research_context"] = call_result.output.research_context
                        entry["research_sources_fp"] = cur_fp
                    grounded = call_result.output.grounded_gist
                    if grounded and (
                        cur_feed_kind == "podcast"
                        or entry_transcript_window is not None
                        or not entry.get("gist")
                    ):
                        entry["gist"] = grounded
                        if source_inputs:
                            entry["gist_source"] = "dig_deeper"
                        elif entry_transcript_window is not None:
                            entry["gist_source"] = "transcript"
                            entry["text_source"] = "transcript"
                        else:
                            entry["gist_source"] = "dig_deeper"
                    patched = True
                    break
            if patched:
                updated_entries = bound_digest_entries_serialized(cloned)
                cur_enr_locked.digest_entries = updated_entries
                await session.flush()

        if patched and cur_enr_locked is not None:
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
            src_titles = await load_research_source_titles_batch(session, [item_id])
            await rebuild_item_search_vector(
                session,
                item_id=item_id,
                title=locked_item.title,
                author=locked_item.author,
                raw_summary=locked_item.raw_summary,
                extracted_text=(
                    locked_item.extracted_text if locked_item.extraction_status == "ok" else None
                ),
                tldr=cur_enr_locked.tldr,
                takeaways=list(cur_enr_locked.takeaways or ()),
                tags=tag_slugs,
                research_context=cur_enr_locked.research_context,
                research_source_titles=src_titles.get(item_id, ()),
                digest_entries_text=build_digest_entries_fts_text(updated_entries),
                fts_language=cfg.fts_language,
            )

        completed, post_payload = await complete_job_with_payload(
            session,
            job_id=job.id,
            job_type="enrich_digest_entry",
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            duration_ms=duration_ms,
            metric_status="ok" if patched else "skipped",
            feed_id=feed_id,
            item_id=item_id,
            run_id=run_id or job.run_id,
            model_name=effective_model,
            llm_prompt_ms=call_result.metrics.prompt_eval_ms,
            llm_gen_ms=call_result.metrics.generation_ms,
            prompt_tokens=call_result.metrics.prompt_tokens,
            completion_tokens=call_result.metrics.completion_tokens,
        )
        if not completed:
            await session.rollback()
            return EnrichDigestEntryOutcome(metric_status="skipped", lease_lost=True)

        rerun_enqueued = False
        if post_payload and post_payload.get("rerun_requested"):
            await enqueue_or_mark_rerun(
                session,
                job_type="enrich_digest_entry",
                dedupe_key=f"item:{item_id}:entry:{entry_id}",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
                priority=10,
                max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                payload={"entry_id": entry_id, "content_kind": content_kind},
                bump_existing=True,
            )
            rerun_enqueued = True

        if patched:
            await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])

        await session.commit()

    return EnrichDigestEntryOutcome(
        metric_status="ok" if patched else "skipped",
        completed_atomically=True,
        lease_lost=False,
        rerun_enqueued=rerun_enqueued,
        model_name=effective_model,
    )


async def run_refresh_digest_coverage(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter | None,
    *,
    job: Job,
    worker_id: str,
    claimed_attempt: int,
    queue_wait_ms: int,
    run_id: uuid.UUID | None = None,
    embed_breaker_open: bool = False,
    on_after_item_lock: Callable[[], Awaitable[None]] | None = None,
) -> RefreshDigestCoverageOutcome:
    """Embedding-only +12h/+48h coverage refresh for a digest/podcast item (1h §5.2, HD-03)."""
    started = time.monotonic()
    item_id = job.item_id
    if item_id is None:
        return RefreshDigestCoverageOutcome(metric_status="skipped", completed_atomically=False)

    cfg = get_settings()

    # Step 1 — Short Read Tx
    async with session_factory() as session:
        item_feed = (
            await session.execute(
                sa.select(Item, Feed).join(Feed, Feed.id == Item.feed_id).where(Item.id == item_id)
            )
        ).one_or_none()
        app_settings = await session.get(AppSettings, 1)
        cur_enr = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one_or_none()

        editorial_entries: list[dict[str, Any]] = []
        if cur_enr is not None and isinstance(cur_enr.digest_entries, list):
            editorial_entries = [
                dict(e)
                for e in cur_enr.digest_entries
                if isinstance(e, dict) and not e.get("sponsored") and e.get("entry_id")
            ]

        should_skip = (
            item_feed is None
            or item_feed[1].content_kind not in ("digest", "podcast")
            or item_feed[0].state == "expired"
            or not editorial_entries
        )
        if should_skip:
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type="refresh_digest_coverage",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=item_feed[1].id if item_feed is not None else job.feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
            )
            await session.commit()
            return RefreshDigestCoverageOutcome(
                metric_status="skipped",
                lease_lost=not completed,
            )

        assert item_feed is not None
        item_row, feed_row = item_feed
        feed_id = feed_row.id
        anchor_ts = item_row.published_at or item_row.fetched_at
        clustering_enabled = (
            bool(app_settings.clustering_enabled) if app_settings is not None else True
        )
        model_thresholds = (
            dict(app_settings.digest_coverage_model_thresholds or {})
            if app_settings is not None
            else {}
        )

    # Step 2 — Run shared two-signal matcher (zero DB locks held during embed HTTP call)
    matches_by_entry, embed_skipped = await compute_digest_coverage_matches(
        session_factory,
        llm_adapter,
        digest_feed_id=feed_id,
        anchor_ts=anchor_ts,
        editorial_entries=editorial_entries,
        clustering_enabled=clustering_enabled,
        embed_model=cfg.llm_embed_model,
        model_thresholds=model_thresholds,
        embed_breaker_open=embed_breaker_open,
    )

    # Step 3 — Diff-gated merge under Item FOR UPDATE (C1, C3, C10, D2)
    # Lock order: items -> item_enrichments -> jobs -> sync_state
    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    entries_updated = 0
    async with session_factory() as session:
        locked_item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if on_after_item_lock is not None:
            await on_after_item_lock()

        if locked_item is None:
            await session.rollback()
            return RefreshDigestCoverageOutcome(metric_status="skipped", lease_lost=True)

        cur_enr_locked = (
            await session.execute(
                sa.select(ItemEnrichment)
                .where(ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True))
                .with_for_update()
            )
        ).scalar_one_or_none()

        if cur_enr_locked is not None and isinstance(cur_enr_locked.digest_entries, list):
            cloned = [dict(e) if isinstance(e, dict) else e for e in cur_enr_locked.digest_entries]
            for entry in cloned:
                if not isinstance(entry, dict) or entry.get("sponsored"):
                    continue
                eid = str(entry.get("entry_id") or "")
                if eid not in matches_by_entry:
                    continue
                old_matches = entry.get("also_in_feeds") or []
                new_matches = matches_by_entry[eid]
                if embed_skipped:
                    # HI-01: Preserve stored Signal 2 (embedding) matches whenever Signal 2 did not
                    # run (embed outage, breaker open, or clustering disabled) instead of erasing.
                    merged_cands: list[RawCoverageCandidate] = []
                    for m in new_matches:
                        if isinstance(m, Mapping) and m.get("item_id") and m.get("feed_id"):
                            merged_cands.append(
                                RawCoverageCandidate(
                                    item_id=str(m["item_id"]),
                                    feed_id=str(m["feed_id"]),
                                    match_type=(
                                        "exact_url"
                                        if m.get("match_type") == "exact_url"
                                        else "embedding"
                                    ),
                                    similarity=(
                                        float(m["similarity"])
                                        if m.get("similarity") is not None
                                        else None
                                    ),
                                )
                            )
                    for m in old_matches:
                        if (
                            isinstance(m, Mapping)
                            and m.get("match_type") == "embedding"
                            and m.get("item_id")
                            and m.get("feed_id")
                        ):
                            merged_cands.append(
                                RawCoverageCandidate(
                                    item_id=str(m["item_id"]),
                                    feed_id=str(m["feed_id"]),
                                    match_type="embedding",
                                    similarity=(
                                        float(m["similarity"])
                                        if m.get("similarity") is not None
                                        else None
                                    ),
                                )
                            )
                    new_matches = rank_coverage_matches(
                        merged_cands, max_matches=MAX_ALSO_IN_FEEDS_PER_ENTRY
                    )
                if old_matches != new_matches:
                    entry["also_in_feeds"] = new_matches
                    entries_updated += 1

            if entries_updated > 0:
                cur_enr_locked.digest_entries = bound_digest_entries_serialized(cloned)
                await session.flush()

        completed, _ = await complete_job_with_payload(
            session,
            job_id=job.id,
            job_type="refresh_digest_coverage",
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            duration_ms=duration_ms,
            metric_status="ok",
            feed_id=feed_id,
            item_id=item_id,
            run_id=run_id or job.run_id,
            model_name=cfg.llm_embed_model or None,
        )
        if not completed:
            await session.rollback()
            return RefreshDigestCoverageOutcome(metric_status="skipped", lease_lost=True)

        # Diff-gate sync event: emit item upsert ONLY when also_in_feeds actually changed (D2)
        if entries_updated > 0:
            await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])

        await session.commit()

    return RefreshDigestCoverageOutcome(
        metric_status="ok",
        completed_atomically=True,
        lease_lost=False,
        entries_updated=entries_updated,
        embed_skipped=embed_skipped,
    )


async def run_ground_digest_transcript(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    claimed_attempt: int,
    queue_wait_ms: int,
    run_id: uuid.UUID | None = None,
    on_before_commit_lock: Callable[[], Awaitable[None]] | None = None,
    effective_llm_config: EffectiveLLMConfig | None = None,
) -> GroundDigestTranscriptOutcome:
    """Rewrite timestamped digest entries from current transcript with HD-02 commit fence (ID-09).

    Lock order: items -> item_enrichments -> jobs -> sync_state.
    """
    cfg = get_settings()
    started = time.monotonic()
    item_id = job.item_id
    if item_id is None:
        async with session_factory() as session:
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type="ground_digest_transcript",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=1,
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=None,
                run_id=run_id or job.run_id,
            )
            await session.commit()
        return GroundDigestTranscriptOutcome(metric_status="skipped", lease_lost=not completed)

    # --- Step 1: Short read snapshot (zero locks held during LLM batches, C1) ---
    async with session_factory() as session:
        item_feed = (
            await session.execute(
                sa.select(Item, Feed).join(Feed, Feed.id == Item.feed_id).where(Item.id == item_id)
            )
        ).one_or_none()
        cur_enr = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one_or_none()
        cur_tr = (
            await session.execute(
                sa.select(ItemTranscript).where(
                    ItemTranscript.item_id == item_id,
                    ItemTranscript.is_current.is_(True),
                )
            )
        ).scalar_one_or_none()
        app_s = await session.get(AppSettings, 1)

        skip_reason: str | None = None
        if item_feed is None:
            skip_reason = "item_missing"
        elif item_feed[1].content_kind not in ("digest", "podcast"):
            skip_reason = "not_digest_or_podcast"
        elif cur_enr is None or not isinstance(cur_enr.digest_entries, list):
            skip_reason = "enrichment_missing"
        elif cur_tr is None or not cur_tr.segments:
            skip_reason = "transcript_missing"

        if skip_reason is not None:
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type="ground_digest_transcript",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
                feed_id=item_feed[1].id if item_feed is not None else job.feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
            )
            await session.commit()
            return GroundDigestTranscriptOutcome(metric_status="skipped", lease_lost=not completed)

        assert item_feed is not None and cur_enr is not None and cur_tr is not None
        assert isinstance(cur_enr.digest_entries, list)
        item_row, feed_row = item_feed
        feed_id = feed_row.id
        target_enrichment_id = cur_enr.id
        content_kind: Literal["digest", "podcast"] = (
            "podcast" if feed_row.content_kind == "podcast" else "digest"
        )
        digest_title = item_row.title
        feed_title = feed_row.title
        feed_instructions = feed_row.curation_instructions or ""
        active_notes = await load_active_feed_instruction_texts(session, feed_id)

        pad_s = int(app_s.audio_transcript_window_pad_seconds) if app_s is not None else 10
        max_w = int(app_s.audio_transcript_window_max_words) if app_s is not None else 900
        next_ts_map = compute_next_timestamp_map(cur_enr.digest_entries)

        candidate_entries: list[tuple[str, dict[str, Any], str]] = []
        for raw_e in cur_enr.digest_entries:
            if not isinstance(raw_e, dict):
                continue
            eid = str(raw_e.get("entry_id") or "")
            if not eid or raw_e.get("sponsored"):
                continue
            if raw_e.get("gist_source") == "dig_deeper":
                continue
            ts = raw_e.get("timestamp_seconds")
            if ts is None:
                continue
            win = slice_transcript_window(
                cur_tr.segments,
                timestamp_seconds=int(ts),
                next_timestamp_seconds=next_ts_map.get(eid),
                pad_seconds=pad_s,
                max_words=max_w,
            )
            if len(win.split()) >= MIN_TRANSCRIPT_WINDOW_WORDS:
                candidate_entries.append((eid, dict(raw_e), win))

        profile = (
            await session.execute(
                sa.select(InterestProfile)
                .where(InterestProfile.is_active.is_(True))
                .order_by(InterestProfile.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        profile_md = profile.profile_markdown if profile is not None else ""
        app_settings_row = await session.get(AppSettings, 1)
        eff_llm_cfg = (
            effective_llm_config
            if effective_llm_config is not None
            else resolve_effective_llm_config(
                app_settings_row, cfg, server_n_ctx=getattr(llm_adapter, "server_n_ctx", None)
            )
        )
        effective_model = eff_llm_cfg.chat_model
        effective_num_ctx = eff_llm_cfg.num_ctx
        effective_thinking_mode = eff_llm_cfg.thinking_mode
        ctx_budgets = compute_context_scaled_budgets(
            effective_num_ctx, base_max_output_tokens=cfg.llm_max_output_tokens
        )

    if not candidate_entries:
        async with session_factory() as session:
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type="ground_digest_transcript",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
                model_name=effective_model,
            )
            await session.commit()
        return GroundDigestTranscriptOutcome(
            metric_status="skipped",
            lease_lost=not completed,
            model_name=effective_model,
        )

    # --- Step 2: Batched LLM rewrite (batch size 4, zero DB locks held, X-A4) ---
    rewritten_by_id: dict[str, tuple[str, int, str]] = {}  # eid -> (gist, tier, why)
    total_prompt_ms = 0
    total_gen_ms = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0
    eff_max_out = ctx_budgets.digest_max_output_tokens

    async def _run_batch(batch_items: list[tuple[str, dict[str, Any], str]]) -> None:
        nonlocal total_prompt_ms, total_gen_ms, total_prompt_tokens, total_completion_tokens
        prompt_inputs: list[DigestEntryPromptInput] = []
        bid_to_eid: dict[str, str] = {}
        for idx, (eid, ed, win) in enumerate(batch_items):
            bid = f"E{idx}"
            bid_to_eid[bid] = eid
            domains = tuple(
                str(lk.get("domain") or "")
                for lk in (ed.get("links") or ())
                if isinstance(lk, dict) and lk.get("domain")
            )
            prompt_inputs.append(
                DigestEntryPromptInput(
                    batch_id=bid,
                    section=ed.get("section"),
                    headline=str(ed.get("headline") or ""),
                    source_excerpt=str(ed.get("source_excerpt") or ""),
                    domains=domains,
                    transcript_window=win,
                )
            )
        try:
            built = build_digest_entries_prompt(
                entries=prompt_inputs,
                digest_title=digest_title,
                feed_title=feed_title,
                feed_curation_instructions=feed_instructions,
                interest_profile_markdown=profile_md,
                active_feed_notes=active_notes,
                content_kind=content_kind,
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
                thinking_mode=effective_thinking_mode,
                max_output_tokens=eff_max_out,
                estimated_prompt_tokens=built.estimated_prompt_tokens,
                estimated_system_tokens=built.estimated_system_tokens,
            )
        except (EnrichmentParseError, LLMContextLengthError, LLMContextTruncatedError):
            if len(batch_items) >= 2:
                mid = len(batch_items) // 2
                await _run_batch(batch_items[:mid])
                await _run_batch(batch_items[mid:])
                return
            raise

        total_prompt_ms += int(res.metrics.prompt_eval_ms or 0)
        total_gen_ms += int(res.metrics.generation_ms or 0)
        total_prompt_tokens += int(res.metrics.prompt_tokens or 0)
        total_completion_tokens += int(res.metrics.completion_tokens or 0)
        for out_item in res.output.entries:
            eid_resolved = bid_to_eid.get(out_item.id)
            if eid_resolved:
                rewritten_by_id[eid_resolved] = (out_item.gist, out_item.tier, out_item.why)

    try:
        tr_batch_sz = ctx_budgets.digest_transcript_batch_size
        for start_idx in range(0, len(candidate_entries), tr_batch_sz):
            await _run_batch(candidate_entries[start_idx : start_idx + tr_batch_sz])
    except (
        LLMUnavailableError,
        LLMModelNotFoundError,
        LLMAuthError,
        LLMConfigOverflowError,
        LLMUnconfiguredError,
    ):
        raise
    except (EnrichmentParseError, LLMResponseTooLargeError, LLMClientError) as exc:
        duration_ms = max(1, int((time.monotonic() - started) * 1000))
        async with session_factory() as session:
            await fail_job_with_payload(
                session,
                job_id=job.id,
                job_type="ground_digest_transcript",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=str(exc)[:500],
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
            )
            await session.commit()
        return GroundDigestTranscriptOutcome(
            metric_status="failed",
            model_name=effective_model,
            error=str(exc),
        )

    if on_before_commit_lock is not None:
        await on_before_commit_lock()

    # --- Step 3: Fenced commit under Item FOR UPDATE (ID-09, HD-02, C1, D2, D7) ---
    duration_ms = max(1, int((time.monotonic() - started) * 1000))
    entries_updated = 0
    async with session_factory() as session:
        locked_item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if locked_item is None:
            await session.rollback()
            return GroundDigestTranscriptOutcome(metric_status="skipped", lease_lost=True)

        cur_enr_locked = (
            await session.execute(
                sa.select(ItemEnrichment)
                .where(ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True))
                .with_for_update()
            )
        ).scalar_one_or_none()

        # Commit-time fence (ID-09): skip cleanly if enrichment was replaced mid-flight
        if (
            cur_enr_locked is None
            or cur_enr_locked.id != target_enrichment_id
            or not isinstance(cur_enr_locked.digest_entries, list)
        ):
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type="ground_digest_transcript",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id or job.run_id,
                model_name=effective_model,
            )
            if not completed:
                await session.rollback()
                return GroundDigestTranscriptOutcome(metric_status="skipped", lease_lost=True)
            await session.commit()
            return GroundDigestTranscriptOutcome(
                metric_status="skipped",
                entries_updated=0,
                model_name=effective_model,
            )

        commit_settings = await session.get(AppSettings, 1)
        update_tiers = (
            bool(commit_settings.digest_transcript_tiers) if commit_settings is not None else False
        )

        cloned = [dict(e) if isinstance(e, dict) else e for e in cur_enr_locked.digest_entries]
        for entry in cloned:
            if not isinstance(entry, dict):
                continue
            eid = str(entry.get("entry_id") or "")
            rewritten = rewritten_by_id.get(eid)
            if rewritten is None:
                continue
            # Preserve concurrent per-entry Dig Deeper article-grounded gist & context (ID-09)
            if entry.get("gist_source") == "dig_deeper":
                continue
            new_gist, new_tier, new_why = rewritten
            entry["gist"] = new_gist
            entry["text_source"] = "transcript"
            entry["gist_source"] = "transcript"
            if update_tiers:
                entry["relevance_tier"] = new_tier
                entry["relevance_rationale"] = new_why
            entries_updated += 1

        if entries_updated > 0:
            bounded_entries = bound_digest_entries_serialized(cloned)
            cur_enr_locked.digest_entries = bounded_entries
            await session.flush()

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
            src_titles = await load_research_source_titles_batch(session, [item_id])
            await rebuild_item_search_vector(
                session,
                item_id=item_id,
                title=locked_item.title,
                author=locked_item.author,
                raw_summary=locked_item.raw_summary,
                extracted_text=(
                    locked_item.extracted_text if locked_item.extraction_status == "ok" else None
                ),
                tldr=cur_enr_locked.tldr,
                takeaways=list(cur_enr_locked.takeaways or ()),
                tags=tag_slugs,
                research_context=cur_enr_locked.research_context,
                research_source_titles=src_titles.get(item_id, ()),
                digest_entries_text=build_digest_entries_fts_text(bounded_entries),
                fts_language=cfg.fts_language,
            )

        completed, _ = await complete_job_with_payload(
            session,
            job_id=job.id,
            job_type="ground_digest_transcript",
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            duration_ms=duration_ms,
            metric_status="ok" if entries_updated > 0 else "skipped",
            feed_id=feed_id,
            item_id=item_id,
            run_id=run_id or job.run_id,
            model_name=effective_model,
            llm_prompt_ms=total_prompt_ms or None,
            llm_gen_ms=total_gen_ms or None,
            prompt_tokens=total_prompt_tokens or None,
            completion_tokens=total_completion_tokens or None,
        )
        if not completed:
            await session.rollback()
            return GroundDigestTranscriptOutcome(metric_status="skipped", lease_lost=True)

        if entries_updated > 0:
            await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
        await session.commit()

    return GroundDigestTranscriptOutcome(
        metric_status="ok" if entries_updated > 0 else "skipped",
        completed_atomically=True,
        lease_lost=False,
        entries_updated=entries_updated,
        model_name=effective_model,
    )
