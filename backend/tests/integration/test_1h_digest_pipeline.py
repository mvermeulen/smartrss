"""Real-PostgreSQL 16 (pgvector) integration tests for Milestone 1h digest/podcast pipeline.

Covers:
- 1h-T01: Partial unique indexes on research_sources (item-level NULL entry_id vs entry-level
  NOT NULL entry_id), item_enrichments.digest_entries JSONB CHECK constraint, app_settings cols.
- 1h-T04: poll_feed audio enclosure extraction/backfill + diff-gated content_kind suggestion.
- 1h-T05 & 1h-T06: enrich_item digest integration, batched per-entry LLM scoring with parse-split
  & Y-10 context overflow halving, separate StageMetric(job_type='enrich_digest_entries') (HD-11),
  C1 fingerprint skip, and barrier-forced commit-time carry_forward_entry_research (HD-02).
- 1h-T07: Two-signal coverage matcher (Signal 1 exact URL + Signal 2 pgvector LATERAL),
  normalized JSONB storage + live title hydration dropping unsubscribed feeds (HD-07),
  +12h/+48h refresh_digest_coverage diff-gating (HD-03), display-only invariant, embed outage.
- 1h-T08: Per-entry Dig Deeper E2E (podcast grounded_gist rewrite + digest research_context +
  concurrent E1/E2 + Z-01 failed refetch preservation + entry dead-letter guard + HD-01 isolation).
- 1h-T09: Barrier-forced real-PG concurrency & lock-order verification (items -> research_sources
  -> jobs) across mini_research entry mode, enrich_digest_entry, and refresh_digest_coverage.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss.db.models import (
    Feed,
    Item,
    ItemEmbedding,
    ItemEnrichment,
    Job,
    ResearchSource,
    StageMetric,
)
from smartrss.db.sync_log import SyncEvent, execute_synced, sync_log
from smartrss.domain.digest import DigestSourceContext, extract_digest_entries
from smartrss.jobs.queue import claim_next_job, enqueue_or_merge_research_job
from smartrss.llm.adapter import (
    DigestBatchCallResult,
    DigestEntryResearchCallResult,
    EmbeddingCallResult,
    EnrichmentCallResult,
    EnrichmentParseError,
    LLMCallMetrics,
    LLMContextLengthError,
    LLMUnavailableError,
)
from smartrss.llm.schema import (
    DigestEntryBatchOutput,
    DigestEntryResearchOutput,
    DigestEntryScoreItem,
    EnrichmentOutput,
    NormalizedTag,
)
from smartrss.security.safe_http import DomainRateLimiter, FetchResult
from smartrss.sync.service import load_sync_item_view
from smartrss.worker.stages.enrich_digest_entry import (
    compute_digest_coverage_matches,
    run_enrich_digest_entry,
    run_refresh_digest_coverage,
)
from smartrss.worker.stages.enrich_item import run_enrich_item
from smartrss.worker.stages.mini_research import (
    handle_reaped_research_dead_letter,
    run_mini_research,
)
from smartrss.worker.stages.poll_feed import (
    maybe_update_feed_content_kind_suggestion,
    run_poll_feed,
)

PUBLISHERS_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "digest" / "publishers"


def _make_metrics(model: str = "qwen3.5:test") -> LLMCallMetrics:
    return LLMCallMetrics(
        model_name=model,
        prompt_eval_ms=120,
        generation_ms=340,
        total_latency_ms=460,
        prompt_tokens=400,
        completion_tokens=110,
        parse_retries=0,
    )


class _StubDigestLLMAdapter:
    """Deterministic LLMAdapter double supporting digest scoring, entry research & embeddings."""

    def __init__(
        self,
        *,
        fail_batch_sizes_parse: set[int] | None = None,
        fail_batch_sizes_overflow: set[int] | None = None,
        embed_fail: bool = False,
        embed_vectors: dict[str, list[float]] | None = None,
        research_context_text: str = "Primary source confirms 3.2x throughput gain on NVMe.",
        grounded_gist_text: str | None = "New NVMe engine cuts p99 latency by 60% in benchmarks.",
        on_score_batch_started: asyncio.Event | None = None,
        score_batch_release: asyncio.Event | None = None,
    ) -> None:
        self.fail_batch_sizes_parse = set(fail_batch_sizes_parse or ())
        self.fail_batch_sizes_overflow = set(fail_batch_sizes_overflow or ())
        self.embed_fail = embed_fail
        self.embed_vectors = embed_vectors or {}
        self.research_context_text = research_context_text
        self.grounded_gist_text = grounded_gist_text
        self.on_score_batch_started = on_score_batch_started
        self.score_batch_release = score_batch_release
        self.scored_batch_sizes: list[int] = []
        self.embed_calls: int = 0
        self.entry_research_calls: int = 0
        self._embed_configured = True
        self.effective_num_ctx: int = 8192
        self.chat_model: str = "qwen3.5:test"
        self.embed_model: str = "nomic-embed-text:latest"

    @property
    def embed_configured(self) -> bool:
        return self._embed_configured

    async def enrich(self, *args: Any, **kwargs: Any) -> EnrichmentCallResult:
        return EnrichmentCallResult(
            output=EnrichmentOutput(
                tldr="Weekly systems digest covering databases, kernels, and compilers.",
                takeaways=[
                    "Key systems engineering advances across storage and networking.",
                    "Practical benchmarks across Linux kernel and PostgreSQL releases.",
                ],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="Directly matches systems engineering profile.",
                tags=["systems", "databases"],
                research_context=None,
            ),
            tags=[
                NormalizedTag(slug="systems", display_name="Systems"),
                NormalizedTag(slug="databases", display_name="Databases"),
            ],
            metrics=_make_metrics(),
        )

    async def score_digest_entries(
        self,
        messages: list[dict[str, str]],
        *,
        expected_ids: list[str] | tuple[str, ...],
        model: str | None = None,
        max_output_tokens: int = 2048,
        **kwargs: Any,
    ) -> DigestBatchCallResult:
        n = len(expected_ids)
        self.scored_batch_sizes.append(n)
        if self.on_score_batch_started is not None:
            self.on_score_batch_started.set()
        if self.score_batch_release is not None:
            await self.score_batch_release.wait()
        if n in self.fail_batch_sizes_overflow:
            self.fail_batch_sizes_overflow.discard(n)
            raise LLMContextLengthError(f"Simulated overflow for batch size {n}")
        if n in self.fail_batch_sizes_parse:
            self.fail_batch_sizes_parse.discard(n)
            raise EnrichmentParseError(f"Simulated parse error for batch size {n}")
        items = [
            DigestEntryScoreItem(
                id=eid,
                gist=f"Concise LLM gist for {eid}.",
                tier=5 if idx == 0 else 3,
                why=f"Tier rationale for {eid}.",
            )
            for idx, eid in enumerate(expected_ids)
        ]
        return DigestBatchCallResult(
            output=DigestEntryBatchOutput(entries=items),
            metrics=_make_metrics(model or "qwen3.5:test"),
        )

    async def synthesize_digest_entry_research(
        self,
        messages: list[dict[str, str]],
        *,
        require_grounded_gist: bool = False,
        model: str | None = None,
        max_output_tokens: int = 1024,
        **kwargs: Any,
    ) -> DigestEntryResearchCallResult:
        self.entry_research_calls += 1
        return DigestEntryResearchCallResult(
            output=DigestEntryResearchOutput(
                research_context=self.research_context_text,
                grounded_gist=self.grounded_gist_text if require_grounded_gist else None,
            ),
            metrics=_make_metrics(model or "qwen3.5:test"),
        )

    async def embed(
        self,
        texts: list[str],
        *,
        model: str | None = None,
    ) -> EmbeddingCallResult:
        self.embed_calls += 1
        if self.embed_fail:
            raise LLMUnavailableError("Simulated embedding endpoint timeout")
        vecs: list[list[float]] = []
        for txt in texts:
            matched: list[float] | None = None
            for needle, vec in self.embed_vectors.items():
                if needle.lower() in txt.lower():
                    matched = vec
                    break
            vecs.append(matched if matched is not None else [0.0, 0.0, 1.0, 0.0])
        return EmbeddingCallResult(
            model_name=model or "nomic-embed-text:latest",
            dimensions=len(vecs[0]) if vecs else 4,
            vectors=vecs,
            prompt_tokens=len(texts) * 20,
            latency_ms=15,
        )


class _FakeHttp:
    def __init__(self, responses: dict[str, tuple[int, str, bytes] | Exception]) -> None:
        self._responses = responses
        self.calls: list[str] = []

    async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
        self.calls.append(url)
        spec = self._responses.get(url)
        if spec is None:
            return FetchResult(
                status_code=404,
                final_url=url,
                permanent_redirect_url=None,
                headers={"content-type": "text/html"},
                body_bytes=b"Not Found",
                content_type="text/html",
            )
        if isinstance(spec, Exception):
            raise spec
        status, ctype, body = spec
        return FetchResult(
            status_code=status,
            final_url=url,
            permanent_redirect_url=None,
            headers={"content-type": ctype},
            body_bytes=body,
            content_type=ctype,
        )


async def _claim(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_types: list[str],
    worker_id: str = "w1",
) -> Job | None:
    async with session_factory() as session, session.begin():
        return await claim_next_job(session, worker_id=worker_id, job_types=job_types)


async def _seed_feed_and_item(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    content_kind: str = "digest",
    feed_title: str = "Weekly Systems Digest",
    feed_url: str | None = None,
    item_url: str = "https://digest.example.net/p/issue-42",
    item_title: str = "Systems Digest #42",
    raw_summary: str | None = None,
    enclosure_url: str | None = None,
    enclosure_type: str | None = None,
    published_at: datetime | None = None,
    feed_status: str = "active",
) -> tuple[uuid.UUID, uuid.UUID]:
    now = published_at or datetime.now(UTC)
    fid = uuid.uuid4()
    iid = uuid.uuid4()
    async with session_factory() as session, session.begin():
        feed = Feed(
            id=fid,
            feed_url=feed_url or f"https://feed-{fid.hex[:8]}.example.net/rss.xml",
            site_url=f"https://feed-{fid.hex[:8]}.example.net",
            title=feed_title,
            status=feed_status,
            content_kind=content_kind,
            health_state="healthy",
            poll_interval_minutes=60,
        )
        item = Item(
            id=iid,
            feed_id=fid,
            guid=f"guid-{iid.hex[:8]}",
            raw_url=item_url,
            canonical_url=item_url,
            title=item_title,
            published_at=now,
            fetched_at=now,
            raw_summary=raw_summary,
            extracted_text="Fallback plain text for digest issue.",
            extraction_status="ok",
            enclosure_url=enclosure_url,
            enclosure_type=enclosure_type,
            state="unread",
            is_starred=False,
            read_state_updated_at=now,
            starred_updated_at=now,
        )
        session.add_all([feed, item])
        await session.flush()
        await sync_log.record(
            session,
            [SyncEvent("feed", fid, "upsert"), SyncEvent("item", iid, "upsert")],
        )
    return fid, iid


# ---------------------------------------------------------------------------
# 1h-T01: Partial unique indexes on research_sources (item-level vs entry-level)
# ---------------------------------------------------------------------------


async def test_1h_t01_partial_unique_indexes_isolate_item_and_entry_research_sources(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1h-T01: ON CONFLICT works separately for item-level and entry-level rows."""
    _fid, iid = await _seed_feed_and_item(session_factory, content_kind="digest")
    url = "https://paper.example.org/raft-2026"

    async with session_factory() as session, session.begin():
        # Upsert item-level row (entry_id IS NULL) twice -> updates same row via partial index
        for title in ("First Title", "Updated Item Title"):
            stmt = pg_insert(ResearchSource).values(
                id=uuid.uuid4(),
                item_id=iid,
                entry_id=None,
                source_url=url,
                canonical_source_url=url,
                source_type="html",
                title=title,
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[ResearchSource.item_id, ResearchSource.canonical_source_url],
                index_where=sa.text("entry_id IS NULL"),
                set_={"title": stmt.excluded.title},
            )
            await execute_synced(session, stmt, lambda _r: [SyncEvent("item", iid, "upsert")])

        # Upsert same URL for entry_id='e1' and 'e2' -> coexists cleanly with item-level row!
        for eid, title in (
            ("e1", "Entry 1 Title"),
            ("e1", "Entry 1 Updated"),
            ("e2", "Entry 2"),
        ):
            stmt = pg_insert(ResearchSource).values(
                id=uuid.uuid4(),
                item_id=iid,
                entry_id=eid,
                source_url=url,
                canonical_source_url=url,
                source_type="html",
                title=title,
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[
                    ResearchSource.item_id,
                    ResearchSource.entry_id,
                    ResearchSource.canonical_source_url,
                ],
                index_where=sa.text("entry_id IS NOT NULL"),
                set_={"title": stmt.excluded.title},
            )
            await execute_synced(session, stmt, lambda _r: [SyncEvent("item", iid, "upsert")])
        await sync_log.record(session, [SyncEvent("item", iid, "upsert")])

    async with session_factory() as session:
        rows = (
            (await session.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
        by_eid = {r.entry_id: r.title for r in rows}
        assert by_eid == {
            None: "Updated Item Title",
            "e1": "Entry 1 Updated",
            "e2": "Entry 2",
        }


# ---------------------------------------------------------------------------
# 1h-T04: poll_feed audio enclosure + off-loop diff-gated content_kind suggestion
# ---------------------------------------------------------------------------


async def test_1h_t04_poll_feed_enclosure_and_diff_gated_suggestion(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1h-T04: poll_feed extracts audio enclosures and maybe_update_feed_content_kind_suggestion."""
    fid = uuid.uuid4()
    feed_url = "https://podfeed.example.net/rss.xml"
    async with session_factory() as session, session.begin():
        session.add(
            Feed(
                id=fid,
                feed_url=feed_url,
                title="Kernel Podcast",
                status="active",
                content_kind="article",
                health_state="healthy",
                poll_interval_minutes=60,
            )
        )
        await session.flush()
        await sync_log.record(session, [SyncEvent("feed", fid, "upsert")])

    podcast_rss = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Kernel Podcast</title>
      <item><title>Ep 1</title><guid>ep1</guid><link>https://podfeed.example.net/ep1</link>
        <enclosure url="https://cdn.pod.example.net/ep1.mp3?sig=abc"
                   type="audio/mpeg" length="999"/>
        <description><![CDATA[<ul>
          <li>00:05:00 <a href="https://a.example.org/1">Topic One</a></li>
          <li>00:15:00 <a href="https://b.example.org/2">Topic Two</a></li>
          <li>00:25:00 <a href="https://c.example.org/3">Topic Three</a></li>
        </ul>]]></description>
      </item>
      <item><title>Ep 2</title><guid>ep2</guid><link>https://podfeed.example.net/ep2</link>
        <enclosure url="https://cdn.pod.example.net/ep2.mp3?sig=def"
                   type="audio/mpeg" length="999"/>
        <description><![CDATA[<ul>
          <li>00:04:00 <a href="https://d.example.org/4">Topic Four</a></li>
          <li>00:14:00 <a href="https://e.example.org/5">Topic Five</a></li>
          <li>00:24:00 <a href="https://f.example.org/6">Topic Six</a></li>
        </ul>]]></description>
      </item>
    </channel></rss>"""

    http = _FakeHttp({feed_url: (200, "application/rss+xml", podcast_rss)})
    outcome = await run_poll_feed(session_factory, http, feed_id=fid)  # type: ignore[arg-type]
    assert outcome.outcome == "fetched"

    async with session_factory() as session:
        items = (
            (await session.execute(sa.select(Item).where(Item.feed_id == fid).order_by(Item.guid)))
            .scalars()
            .all()
        )
        assert len(items) == 2
        assert items[0].enclosure_url == "https://cdn.pod.example.net/ep1.mp3?sig=abc"
        assert items[0].enclosure_type == "audio/mpeg"

    # run_poll_feed already auto-ran maybe_update_feed_content_kind_suggestion -> 'podcast'!
    async with session_factory() as session:
        feed = await session.get(Feed, fid)
        assert feed is not None
        assert feed.suggested_content_kind == "podcast"
        first_updated = feed.updated_at

    # Second run with identical suggestion is a diff-gated no-op (no churn!)
    suggested_again = await maybe_update_feed_content_kind_suggestion(session_factory, fid)
    assert suggested_again is None
    async with session_factory() as session:
        feed = await session.get(Feed, fid)
        assert feed is not None
        assert feed.updated_at == first_updated


# ---------------------------------------------------------------------------
# 1h-T05 & 1h-T06: Digest enrich_item, parse/overflow split, HD-11, HD-02 barrier
# ---------------------------------------------------------------------------


async def test_1h_t05_t06_enrich_digest_parse_split_overflow_hd11_and_hd02_carry_forward(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1h-T05/T06: Parse-split + Y-10 overflow halving + separate HD-11 metric + HD-02 barrier."""
    substack_html = (PUBLISHERS_DIR / "substack_newsletter.html").read_text(encoding="utf-8")
    fid, iid = await _seed_feed_and_item(
        session_factory,
        content_kind="digest",
        item_url="https://newsletter.example.substack.com/p/weekly-42",
        raw_summary=substack_html,
    )
    # Count editorial entries deterministically
    extracted = extract_digest_entries(
        DigestSourceContext(
            content_kind="digest",
            item_url="https://newsletter.example.substack.com/p/weekly-42",
            raw_summary=substack_html,
            extracted_html=None,
            extracted_links=[],
            page_paywall_detected=False,
        )
    )
    editorial_ids = [e.entry_id for e in extracted.entries if not e.sponsored]
    assert len(editorial_ids) >= 3
    first_eid = editorial_ids[0]

    # Enqueue enrich_item job and run with simulated parse failure on full batch (triggers split!)
    async with session_factory() as session, session.begin():
        job = Job(
            job_type="enrich_item",
            dedupe_key=f"item:{iid}",
            feed_id=fid,
            item_id=iid,
            priority=40,
            status="queued",
            payload={"item_id": str(iid), "force": True},
        )
        session.add(job)
    claimed = await _claim(session_factory, job_types=["enrich_item"])
    assert claimed is not None

    stub_llm = _StubDigestLLMAdapter(fail_batch_sizes_overflow={len(editorial_ids)})
    outcome = await run_enrich_item(
        session_factory,
        stub_llm,  # type: ignore[arg-type]
        job=claimed,
        worker_id="w1",
        claimed_attempt=claimed.attempts,
        queue_wait_ms=10,
        started_monotonic=time.monotonic(),
    )
    assert outcome.metric_status == "ok"
    # Overflow on full batch caused halving into sub-batches!
    assert len(editorial_ids) in stub_llm.scored_batch_sizes
    assert len(stub_llm.scored_batch_sizes) >= 3

    async with session_factory() as session:
        enr = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == iid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr.digest_entries is not None
        assert len(enr.digest_entries) == len(extracted.entries)
        scored_first = next(e for e in enr.digest_entries if e["entry_id"] == first_eid)
        assert scored_first["gist"] == "Concise LLM gist for E0."
        assert scored_first["relevance_tier"] in (3, 5)

        # HD-11: separate StageMetric for 'enrich_digest_entries' recorded!
        metrics = (
            (
                await session.execute(
                    sa.select(StageMetric.job_type).where(StageMetric.item_id == iid)
                )
            )
            .scalars()
            .all()
        )
        assert "enrich_item" in metrics
        assert "enrich_digest_entries" in metrics

        # HD-03: +12h and +48h refresh_digest_coverage jobs scheduled!
        ref_jobs = (
            (
                await session.execute(
                    sa.select(Job).where(
                        Job.item_id == iid, Job.job_type == "refresh_digest_coverage"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(ref_jobs) == 2
        assert {int(j.payload.get("pass_number", 0)) for j in ref_jobs} == {1, 2}

    # --- Barrier-forced commit-time carry_forward_entry_research test (HD-02) ---
    # While re-enrich is in-flight BEFORE taking commit lock, a concurrent entry Dig Deeper
    # commits an 'ok' ResearchSource + research_context + grounded gist on `first_eid`!
    async def _concurrent_entry_dig_deeper_commit() -> None:
        # Runs strictly right before enrich_item acquires its commit-time items lock!
        async with session_factory() as s, s.begin():
            enr_row = (
                await s.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == iid, ItemEnrichment.is_current.is_(True)
                    )
                )
            ).scalar_one()
            updated_entries = [dict(e) for e in (enr_row.digest_entries or [])]
            for e in updated_entries:
                if e["entry_id"] == first_eid:
                    e["research_context"] = "Concurrent entry Dig Deeper synthesis!"
                    e["gist"] = "Concurrent grounded gist!"
                    e["gist_source"] = "dig_deeper"
            enr_row.digest_entries = updated_entries
            s.add(
                ResearchSource(
                    id=uuid.uuid4(),
                    item_id=iid,
                    entry_id=first_eid,
                    source_url="https://primary.example.org/concurrent",
                    canonical_source_url="https://primary.example.org/concurrent",
                    source_type="html",
                    title="Concurrent Primary Paper",
                    trigger_reason="user_request",
                    fetch_status="ok",
                    hop_depth=1,
                )
            )
            await sync_log.record(s, [SyncEvent("item", iid, "upsert")])

    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_item",
                dedupe_key=f"item:{iid}:rerun",
                feed_id=fid,
                item_id=iid,
                priority=30,
                status="queued",
                payload={"item_id": str(iid), "force": True},
            )
        )
    claimed_2 = await _claim(session_factory, job_types=["enrich_item"])
    assert claimed_2 is not None

    stub_llm_2 = _StubDigestLLMAdapter()
    outcome_2 = await run_enrich_item(
        session_factory,
        stub_llm_2,  # type: ignore[arg-type]
        job=claimed_2,
        worker_id="w1",
        claimed_attempt=claimed_2.attempts,
        queue_wait_ms=5,
        started_monotonic=time.monotonic(),
        on_before_commit_lock=_concurrent_entry_dig_deeper_commit,
    )
    assert outcome_2.metric_status == "ok"
    # HI-03 / HD-01: Entry-level ResearchSource committed mid-flight MUST NOT change item-level
    # commit-time fingerprint or enqueue a redundant full-item enrich_item rerun!
    assert outcome_2.rerun_enqueued is False
    async with session_factory() as session:
        queued_reruns = (
            (
                await session.execute(
                    sa.select(Job).where(
                        Job.item_id == iid,
                        Job.job_type == "enrich_item",
                        Job.status == "queued",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert queued_reruns == []
        enr_after = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == iid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        carried_entry = next(
            e for e in (enr_after.digest_entries or []) if e["entry_id"] == first_eid
        )
        assert carried_entry["research_context"] == "Concurrent entry Dig Deeper synthesis!"
        assert carried_entry["gist"] == "Concurrent grounded gist!"
        assert carried_entry["gist_source"] == "dig_deeper"


# ---------------------------------------------------------------------------
# 1h-T07: Two-signal coverage, HD-07 live title hydration, HD-03 refresh & embed outage
# ---------------------------------------------------------------------------


async def test_1h_t07_coverage_two_signals_live_titles_hd03_refresh_and_embed_outage(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1h-T07: Exact URL + pgvector LATERAL, HD-07 live titles/unsub, HD-03 refresh & outage."""
    now = datetime.now(UTC)
    target_url = "https://kernel.example.org/io-uring-2026"

    # Seed two subscribed article feeds: Feed A (exact URL) & Feed B (embedding match)
    feed_a, item_a = await _seed_feed_and_item(
        session_factory,
        content_kind="article",
        feed_title="Kernel Weekly Original",
        item_url=target_url,
        item_title="Linux io_uring Zero-Copy Update",
        published_at=now - timedelta(hours=6),
    )
    feed_b, item_b = await _seed_feed_and_item(
        session_factory,
        content_kind="article",
        feed_title="Database Internals Blog",
        item_url="https://dbblog.example.org/wal-group-commit",
        item_title="PostgreSQL WAL Group Commit Scaling",
        published_at=now - timedelta(hours=4),
    )
    # Seed item_embeddings row for item_b
    vec_b = [1.0, 0.0, 0.0, 0.0]
    async with session_factory() as session, session.begin():
        session.add(
            ItemEmbedding(
                item_id=item_b,
                model_name="nomic-embed-text:latest",
                dimensions=4,
                embedding=vec_b,
                input_kind="title_excerpt",
                input_hash="h" * 64,
            )
        )

    # Seed digest item with entry 1 matching target_url and entry 2 matching vec_b semantically
    digest_fid, digest_iid = await _seed_feed_and_item(
        session_factory,
        content_kind="digest",
        feed_title="Systems Roundup",
        item_url="https://roundup.example.net/issue-7",
        published_at=now,
    )
    editorial_entries = [
        {
            "entry_id": "e_url",
            "ordinal": 0,
            "section": "Kernel",
            "headline": "Zero-Copy io_uring Networking",
            "source_excerpt": "New io_uring feature.",
            "gist": "Kernel adds zero-copy send.",
            "relevance_tier": 4,
            "relevance_rationale": "Kernel systems.",
            "links": [
                {
                    "url": target_url,
                    "canonical_url": target_url,
                    "domain": "kernel.example.org",
                    "anchor": "Read",
                }
            ],
            "timestamp": None,
            "timestamp_seconds": None,
            "sponsored": False,
            "text_source": "feed_html",
            "gist_source": "digest_llm",
            "research_context": None,
            "also_in_feeds": [],
        },
        {
            "entry_id": "e_sem",
            "ordinal": 1,
            "section": "Databases",
            "headline": "PostgreSQL WAL Group Commit",
            "source_excerpt": "WAL scaling study.",
            "gist": "Group commit throughput rises.",
            "relevance_tier": 5,
            "relevance_rationale": "Core DB topic.",
            "links": [
                {
                    "url": "https://other.example.org/wal",
                    "canonical_url": "https://other.example.org/wal",
                    "domain": "other.example.org",
                    "anchor": "Blog",
                }
            ],
            "timestamp": None,
            "timestamp_seconds": None,
            "sponsored": False,
            "text_source": "feed_html",
            "gist_source": "digest_llm",
            "research_context": None,
            "also_in_feeds": [],
        },
    ]

    # Test embed outage graceful degradation -> Signal 1 still matches!
    outage_llm = _StubDigestLLMAdapter(embed_fail=True)
    matches_outage, skipped = await compute_digest_coverage_matches(
        session_factory,
        outage_llm,  # type: ignore[arg-type]
        digest_feed_id=digest_fid,
        anchor_ts=now,
        editorial_entries=editorial_entries,
        clustering_enabled=True,
        embed_model="nomic-embed-text:latest",
    )
    assert skipped is True
    assert len(matches_outage["e_url"]) == 1
    assert matches_outage["e_url"][0]["match_type"] == "exact_url"
    assert matches_outage["e_sem"] == []

    # Test both Signal 1 + Signal 2 with working embeddings
    ok_llm = _StubDigestLLMAdapter(embed_vectors={"WAL Group Commit": vec_b})
    matches_ok, skipped_ok = await compute_digest_coverage_matches(
        session_factory,
        ok_llm,  # type: ignore[arg-type]
        digest_feed_id=digest_fid,
        anchor_ts=now,
        editorial_entries=editorial_entries,
        clustering_enabled=True,
        embed_model="nomic-embed-text:latest",
    )
    assert skipped_ok is False
    assert matches_ok["e_url"][0]["item_id"] == str(item_a)
    assert matches_ok["e_sem"][0]["item_id"] == str(item_b)
    assert matches_ok["e_sem"][0]["match_type"] == "embedding"
    # HD-07: stored normalized dict omits denormalized feed_title / item_title!
    assert "feed_title" not in matches_ok["e_url"][0]
    assert "item_title" not in matches_ok["e_url"][0]

    # Persist enrichment + run refresh_digest_coverage (+12h step 0 -> schedules +48h step 1)
    async with session_factory() as session, session.begin():
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=digest_iid,
                is_current=True,
                status="completed",
                tldr="Roundup summary",
                takeaways=["Point 1"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="Good",
                digest_entries=editorial_entries,
            )
        )
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"digest_cov:{digest_iid}:0",
                feed_id=digest_fid,
                item_id=digest_iid,
                priority=60,
                status="queued",
                payload={"item_id": str(digest_iid), "step": 0},
            )
        )
        await sync_log.record(session, [SyncEvent("item", digest_iid, "upsert")])

    cov_job = await _claim(session_factory, job_types=["refresh_digest_coverage"])
    assert cov_job is not None
    cov_out = await run_refresh_digest_coverage(
        session_factory,
        ok_llm,  # type: ignore[arg-type]
        job=cov_job,
        worker_id="w1",
        claimed_attempt=cov_job.attempts,
        queue_wait_ms=5,
    )
    assert cov_out.metric_status == "ok"
    assert cov_out.entries_updated == 2

    # Second identical refresh_digest_coverage is diff-gated -> 0 updates, 0 new sync events!
    async with session_factory() as session, session.begin():
        seq_before = (
            await session.execute(sa.text("SELECT current_seq FROM sync_state WHERE id = 1"))
        ).scalar_one()
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"digest_cov:{digest_iid}:1",
                feed_id=digest_fid,
                item_id=digest_iid,
                priority=60,
                status="queued",
                payload={"item_id": str(digest_iid), "delay_hours": 48},
            )
        )
    cov_job_2 = await _claim(session_factory, job_types=["refresh_digest_coverage"])
    assert cov_job_2 is not None
    cov_out_2 = await run_refresh_digest_coverage(
        session_factory,
        ok_llm,  # type: ignore[arg-type]
        job=cov_job_2,
        worker_id="w1",
        claimed_attempt=cov_job_2.attempts,
        queue_wait_ms=5,
    )
    assert cov_out_2.metric_status == "ok"
    assert cov_out_2.entries_updated == 0
    async with session_factory() as session:
        seq_after = (
            await session.execute(sa.text("SELECT current_seq FROM sync_state WHERE id = 1"))
        ).scalar_one()
        assert seq_after == seq_before

    # Verify HD-07 live title hydration reflects feed rename & drops unsubscribed feed!
    async with session_factory() as session, session.begin():
        fa = await session.get(Feed, feed_a)
        fb = await session.get(Feed, feed_b)
        assert fa is not None and fb is not None
        fa.title = "Kernel Weekly Renamed"
        fb.status = "unsubscribed"
        await sync_log.record(
            session, [SyncEvent("feed", feed_a, "upsert"), SyncEvent("feed", feed_b, "upsert")]
        )

    async with session_factory() as session:
        dto = await load_sync_item_view(session, digest_iid)
        assert dto is not None and dto.enrichment is not None and dto.enrichment.digest_entries
        e_url_dto = next(e for e in dto.enrichment.digest_entries if e.entry_id == "e_url")
        e_sem_dto = next(e for e in dto.enrichment.digest_entries if e.entry_id == "e_sem")
        assert len(e_url_dto.also_in_feeds) == 1
        assert e_url_dto.also_in_feeds[0].feed_title == "Kernel Weekly Renamed"
        assert e_sem_dto.also_in_feeds == []  # Unsubscribed feed dropped live!


# ---------------------------------------------------------------------------
# 1h-T08 & 1h-T09: Per-entry Dig Deeper E2E, Z-01, HD-01 & Barrier Lock-Order
# ---------------------------------------------------------------------------


async def test_1h_t08_t09_entry_dig_deeper_podcast_grounded_gist_z01_and_lock_order(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1h-T08 & 1h-T09: Podcast grounded_gist rewrite, Z-01 preservation, HD-01 & SQL lock order."""
    link_1 = "https://paper.example.org/nvme-engine"
    link_2 = "https://blog.example.org/second-story"
    fid, iid = await _seed_feed_and_item(
        session_factory,
        content_kind="podcast",
        feed_title="Systems Podcast",
        item_url="https://pod.example.net/ep-55",
        enclosure_url="https://cdn.pod.example.net/ep-55.mp3",
        enclosure_type="audio/mpeg",
    )
    entries = [
        {
            "entry_id": "ep_e1",
            "ordinal": 0,
            "section": "Chapters",
            "headline": "NVMe Storage Engine",
            "source_excerpt": "00:12:00 Hosts discuss NVMe storage engine.",
            "gist": "Episode briefly mentions NVMe engine.",
            "relevance_tier": 4,
            "relevance_rationale": "Storage systems.",
            "links": [
                {
                    "url": link_1,
                    "canonical_url": link_1,
                    "domain": "paper.example.org",
                    "anchor": "Paper",
                }
            ],
            "timestamp": "00:12:00",
            "timestamp_seconds": 720,
            "sponsored": False,
            "text_source": "feed_html",
            "gist_source": "digest_llm",
            "research_context": None,
            "also_in_feeds": [],
        },
        {
            "entry_id": "ep_e2",
            "ordinal": 1,
            "section": "Chapters",
            "headline": "Second Segment",
            "source_excerpt": "00:25:00 Hosts discuss compilers.",
            "gist": "Compiler optimization segment.",
            "relevance_tier": 3,
            "relevance_rationale": "Compilers.",
            "links": [
                {
                    "url": link_2,
                    "canonical_url": link_2,
                    "domain": "blog.example.org",
                    "anchor": "Post",
                }
            ],
            "timestamp": "00:25:00",
            "timestamp_seconds": 1500,
            "sponsored": False,
            "text_source": "feed_html",
            "gist_source": "digest_llm",
            "research_context": None,
            "also_in_feeds": [],
        },
    ]
    async with session_factory() as session, session.begin():
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                is_current=True,
                status="completed",
                tldr="Podcast episode on storage and compilers.",
                takeaways=["NVMe engine", "Compiler passes"],
                depth_type="discussion",
                relevance_tier=4,
                relevance_rationale="Systems podcast.",
                digest_entries=entries,
            )
        )
        await sync_log.record(session, [SyncEvent("item", iid, "upsert")])

    # Enqueue entry-scoped mini_research for ep_e1 AND ep_e2 concurrently (distinct dedupe_keys!)
    async with session_factory() as session, session.begin():
        j1, _ = await enqueue_or_merge_research_job(
            session,
            item_id=iid,
            feed_id=fid,
            entry_id="ep_e1",
            trigger_reason="user_request",
            force_refetch=True,
            include_pdfs_override=True,
            priority=10,
        )
        j2, _ = await enqueue_or_merge_research_job(
            session,
            item_id=iid,
            feed_id=fid,
            entry_id="ep_e2",
            trigger_reason="user_request",
            force_refetch=True,
            include_pdfs_override=True,
            priority=10,
        )
        assert j1 is not None and j2 is not None
        assert j1 != j2

    # Run mini_research for ep_e1 with SQL lock-order recording (1h-T09)
    page_html = (
        b"<html><head><title>NVMe Engine Benchmarks</title></head>"
        b"<body><article><h1>NVMe Engine Benchmarks</h1>"
        b"<p>Our new NVMe storage engine eliminates page cache copies and cuts p99 read latency "
        b"by 60 percent across 16-core production workloads while sustaining 3.2x throughput.</p>"
        b"</article></body></html>"
    )
    http_ok = _FakeHttp({link_1: (200, "text/html", page_html)})
    claimed_r1 = await _claim(session_factory, job_types=["mini_research"])
    assert claimed_r1 is not None and claimed_r1.payload.get("entry_id") == "ep_e1"

    recorded_sql: list[str] = []

    def _before_cursor_execute(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        recorded_sql.append(statement)

    sa.event.listen(db_engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
    try:
        mr_out = await run_mini_research(
            session_factory,
            http_ok,  # type: ignore[arg-type]
            DomainRateLimiter(),
            job=claimed_r1,
            worker_id="w1",
            claimed_attempt=claimed_r1.attempts,
            queue_wait_ms=5,
        )
    finally:
        sa.event.remove(db_engine.sync_engine, "before_cursor_execute", _before_cursor_execute)

    assert mr_out.metric_status == "ok"
    assert mr_out.sources_ok == 1

    # Assert SQL lock order (1h-T09): items FOR UPDATE -> INSERT research_sources -> jobs!
    lock_item_idx = next(
        (i for i, s in enumerate(recorded_sql) if "FROM items" in s and "FOR UPDATE" in s), -1
    )
    upsert_rs_idx = next(
        (i for i, s in enumerate(recorded_sql) if "INSERT INTO research_sources" in s), -1
    )
    enqueue_job_idx = next((i for i, s in enumerate(recorded_sql) if "INSERT INTO jobs" in s), -1)
    assert 0 <= lock_item_idx < upsert_rs_idx < enqueue_job_idx

    # Run chained priority-10 enrich_digest_entry -> rewrites podcast gist (dig_deeper)!
    ede_job = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert ede_job is not None and ede_job.payload.get("entry_id") == "ep_e1"

    stub_llm = _StubDigestLLMAdapter()
    ede_out = await run_enrich_digest_entry(
        session_factory,
        stub_llm,  # type: ignore[arg-type]
        job=ede_job,
        worker_id="w1",
        claimed_attempt=ede_job.attempts,
        queue_wait_ms=5,
    )
    assert ede_out.metric_status == "ok"

    # Verify HD-01 isolation on load_sync_item_view: item.research_sources is EMPTY while
    # ep_e1.research_sources has the primary source AND ep_e2.research_sources is EMPTY!
    async with session_factory() as session:
        dto = await load_sync_item_view(session, iid)
        assert dto is not None and dto.enrichment is not None and dto.enrichment.digest_entries
        assert dto.research_sources == []
        e1_dto = next(e for e in dto.enrichment.digest_entries if e.entry_id == "ep_e1")
        e2_dto = next(e for e in dto.enrichment.digest_entries if e.entry_id == "ep_e2")
        assert e1_dto.gist == "New NVMe engine cuts p99 latency by 60% in benchmarks."
        assert e1_dto.gist_source == "dig_deeper"
        assert e1_dto.research_context == "Primary source confirms 3.2x throughput gain on NVMe."
        assert len(e1_dto.research_sources) == 1
        assert e2_dto.research_sources == []

    # Z-01 invariant: re-running entry Dig Deeper with HTTP 500 preserves prior 'ok' source!
    async with session_factory() as session, session.begin():
        await enqueue_or_merge_research_job(
            session,
            item_id=iid,
            feed_id=fid,
            entry_id="ep_e1",
            trigger_reason="user_request",
            force_refetch=True,
            include_pdfs_override=True,
            priority=10,
        )
    # Claim ep_e2 first (already queued), then ep_e1 retry
    claimed_r2 = await _claim(session_factory, job_types=["mini_research"])
    assert claimed_r2 is not None
    # Dead-letter guard on entry-scoped job must NOT enqueue item-level enrich_item!
    await handle_reaped_research_dead_letter(
        session_factory,
        item_id=iid,
        error_message="simulated dead letter",
        job_payload=claimed_r2.payload,
    )
    async with session_factory() as session:
        enrich_jobs = (
            (
                await session.execute(
                    sa.select(Job).where(Job.item_id == iid, Job.job_type == "enrich_item")
                )
            )
            .scalars()
            .all()
        )
        assert enrich_jobs == []

    claimed_retry = await _claim(session_factory, job_types=["mini_research"])
    assert claimed_retry is not None and claimed_retry.payload.get("entry_id") == "ep_e1"
    http_500 = _FakeHttp({link_1: (500, "text/html", b"Upstream Error")})
    mr_fail = await run_mini_research(
        session_factory,
        http_500,  # type: ignore[arg-type]
        DomainRateLimiter(),
        job=claimed_retry,
        worker_id="w1",
        claimed_attempt=claimed_retry.attempts,
        queue_wait_ms=5,
    )
    assert mr_fail.sources_ok == 0
    async with session_factory() as session:
        rs = (
            await session.execute(
                sa.select(ResearchSource).where(
                    ResearchSource.item_id == iid, ResearchSource.entry_id == "ep_e1"
                )
            )
        ).scalar_one()
        assert rs.fetch_status == "ok"  # Z-01 preserved!


async def test_1h_t08_enrich_digest_entry_and_refresh_error_and_skip_paths(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1h-T08/T07: Cover enrich_digest_entry overflow retry, errors, skips & refresh skips."""
    # Empty editorial_entries + embed_breaker_open on compute_digest_coverage_matches
    m_empty, sk_empty = await compute_digest_coverage_matches(
        session_factory,
        None,
        digest_feed_id=uuid.uuid4(),
        anchor_ts=datetime.now(UTC),
        editorial_entries=[],
        clustering_enabled=True,
        embed_model="nomic-embed-text:latest",
    )
    assert m_empty == {} and sk_empty is False

    m_brk, sk_brk = await compute_digest_coverage_matches(
        session_factory,
        None,
        digest_feed_id=uuid.uuid4(),
        anchor_ts=datetime.now(UTC),
        editorial_entries=[{"entry_id": "x", "headline": "H", "links": []}],
        clustering_enabled=True,
        embed_model="nomic-embed-text:latest",
        embed_breaker_open=True,
    )
    assert sk_brk is True

    # Seed digest item with entry + ok ResearchSource
    fid, iid = await _seed_feed_and_item(session_factory, content_kind="digest")
    entries = [
        {
            "entry_id": "e_err",
            "ordinal": 0,
            "section": "News",
            "headline": "Overflow Retry Story",
            "source_excerpt": "Short excerpt.",
            "gist": "Old gist",
            "relevance_tier": 4,
            "relevance_rationale": "Good",
            "links": [
                {
                    "url": "https://src.example.org/p",
                    "canonical_url": "https://src.example.org/p",
                    "domain": "src.example.org",
                    "anchor": "Paper",
                }
            ],
            "timestamp": None,
            "timestamp_seconds": None,
            "sponsored": False,
            "text_source": "feed_html",
            "gist_source": "digest_llm",
            "research_context": None,
            "also_in_feeds": [],
        }
    ]
    async with session_factory() as session, session.begin():
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                is_current=True,
                status="completed",
                tldr="T",
                takeaways=["A", "B"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="R",
                digest_entries=entries,
            )
        )
        session.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                entry_id="e_err",
                source_url="https://src.example.org/p",
                canonical_source_url="https://src.example.org/p",
                source_type="html",
                title="Primary Doc",
                extracted_excerpt="Detailed primary benchmark findings.",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
        )
        await sync_log.record(session, [SyncEvent("item", iid, "upsert")])

    # 1. Missing entry_id in payload -> skipped cleanly
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:missing",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid)},
            )
        )
    j_miss = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_miss is not None
    out_miss = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_miss,
        worker_id="w1",
        claimed_attempt=j_miss.attempts,
        queue_wait_ms=1,
    )
    assert out_miss.metric_status == "skipped"

    # 2. Entry absent on enrichment -> skipped cleanly
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:ghost",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "nonexistent"},
            )
        )
    j_ghost = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_ghost is not None
    out_ghost = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_ghost,
        worker_id="w1",
        claimed_attempt=j_ghost.attempts,
        queue_wait_ms=1,
    )
    assert out_ghost.metric_status == "skipped"

    # 3. Context overflow retry once -> succeeds on halved research budget + rerun_requested!
    class _OverflowOnceLLM(_StubDigestLLMAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def synthesize_digest_entry_research(
            self, *args: Any, **kwargs: Any
        ) -> DigestEntryResearchCallResult:
            self.calls += 1
            if self.calls == 1:
                raise LLMContextLengthError("context overflow on first attempt")
            return await super().synthesize_digest_entry_research(*args, **kwargs)

    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:ovf",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_err", "rerun_requested": True},
            )
        )
    j_ovf = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_ovf is not None
    ovf_llm = _OverflowOnceLLM()
    out_ovf = await run_enrich_digest_entry(
        session_factory,
        ovf_llm,  # type: ignore[arg-type]
        job=j_ovf,
        worker_id="w1",
        claimed_attempt=j_ovf.attempts,
        queue_wait_ms=1,
    )
    assert out_ovf.metric_status == "ok"
    assert ovf_llm.calls == 2
    assert out_ovf.rerun_enqueued is True

    # 4. Retryable LLMUnavailableError propagates for llm_slot breaker handling
    class _UnavailLLM(_StubDigestLLMAdapter):
        async def synthesize_digest_entry_research(
            self, *args: Any, **kwargs: Any
        ) -> DigestEntryResearchCallResult:
            raise LLMUnavailableError("ollama down")

    j_unavail = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_unavail is not None
    with pytest.raises(LLMUnavailableError):
        await run_enrich_digest_entry(
            session_factory,
            _UnavailLLM(),  # type: ignore[arg-type]
            job=j_unavail,
            worker_id="w1",
            claimed_attempt=j_unavail.attempts,
            queue_wait_ms=1,
        )
    # Mark j_unavail failed so subsequent jobs with same dedupe_key can enqueue cleanly
    async with session_factory() as session, session.begin():
        await session.execute(sa.update(Job).where(Job.id == j_unavail.id).values(status="failed"))

    # 4b. C1 fingerprint race: if ResearchSource changes mid-flight, commit skips & re-enqueues!
    async def _mutate_source_mid_flight() -> None:
        async with session_factory() as s, s.begin():
            rs_row = (
                await s.execute(
                    sa.select(ResearchSource).where(
                        ResearchSource.item_id == iid, ResearchSource.entry_id == "e_err"
                    )
                )
            ).scalar_one()
            rs_row.extracted_excerpt = "Updated excerpt committed concurrently!"
            await sync_log.record(s, [SyncEvent("item", iid, "upsert")])

    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:race",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_err"},
            )
        )
    j_race = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_race is not None
    out_race = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_race,
        worker_id="w1",
        claimed_attempt=j_race.attempts,
        queue_wait_ms=1,
        on_before_commit_lock=_mutate_source_mid_flight,
    )
    assert out_race.metric_status == "skipped"
    assert out_race.rerun_enqueued is True
    # Drain the re-enqueued job so j_parse claims cleanly next
    j_race_rerun = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_race_rerun is not None
    await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_race_rerun,
        worker_id="w1",
        claimed_attempt=j_race_rerun.attempts,
        queue_wait_ms=1,
    )

    # 5. Non-retryable EnrichmentParseError fails immediately
    class _ParseErrLLM(_StubDigestLLMAdapter):
        async def synthesize_digest_entry_research(
            self, *args: Any, **kwargs: Any
        ) -> DigestEntryResearchCallResult:
            raise EnrichmentParseError("bad json", parse_retries=2, metrics=_make_metrics())

    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:parse",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_err"},
            )
        )
    j_parse = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_parse is not None
    out_parse = await run_enrich_digest_entry(
        session_factory,
        _ParseErrLLM(),  # type: ignore[arg-type]
        job=j_parse,
        worker_id="w1",
        claimed_attempt=j_parse.attempts,
        queue_wait_ms=1,
    )
    assert out_parse.metric_status == "failed"

    # 6. refresh_digest_coverage on article feed -> skipped cleanly
    art_fid, art_iid = await _seed_feed_and_item(session_factory, content_kind="article")
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"ref:{art_iid}:skip",
                feed_id=art_fid,
                item_id=art_iid,
                priority=80,
                status="queued",
                payload={"item_id": str(art_iid), "pass_number": 1},
            )
        )
    j_ref_skip = await _claim(session_factory, job_types=["refresh_digest_coverage"])
    assert j_ref_skip is not None
    out_ref_skip = await run_refresh_digest_coverage(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_ref_skip,
        worker_id="w1",
        claimed_attempt=j_ref_skip.attempts,
        queue_wait_ms=1,
    )
    assert out_ref_skip.metric_status == "skipped"

    # 7. Additional enrich_digest_entry & coverage branches:
    # (a) article feed / missing sources / whitespace-only source excerpt -> skipped
    async with session_factory() as session, session.begin():
        j_art_row = Job(
            job_type="enrich_digest_entry",
            dedupe_key=f"ede:{art_iid}:art",
            feed_id=art_fid,
            item_id=art_iid,
            priority=10,
            status="queued",
            payload={"item_id": str(art_iid), "entry_id": "e_x"},
        )
        session.add(j_art_row)
    j_art = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_art is not None
    out_art = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_art,
        worker_id="w1",
        claimed_attempt=j_art.attempts,
        queue_wait_ms=1,
    )
    assert out_art.metric_status == "skipped"

    # Whitespace-only excerpt on ok ResearchSource -> skipped after Step 1
    ws_fid, ws_iid = await _seed_feed_and_item(session_factory, content_kind="digest")
    async with session_factory() as session, session.begin():
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=ws_iid,
                is_current=True,
                status="completed",
                tldr="WS",
                takeaways=["a"],
                depth_type="news-brief",
                relevance_tier=3,
                relevance_rationale="ok",
                digest_entries=[
                    {
                        "entry_id": "e_ws",
                        "ordinal": 0,
                        "section": "News",
                        "headline": "Whitespace Source Entry",
                        "source_excerpt": "Brief",
                        "gist": "Brief",
                        "relevance_tier": 3,
                        "relevance_rationale": "ok",
                        "links": [],
                        "timestamp": None,
                        "timestamp_seconds": None,
                        "sponsored": False,
                        "text_source": "feed_html",
                        "gist_source": "digest_llm",
                        "research_context": None,
                        "also_in_feeds": [],
                    }
                ],
            )
        )
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{ws_iid}:nosrc",
                feed_id=ws_fid,
                item_id=ws_iid,
                priority=10,
                status="queued",
                payload={"item_id": str(ws_iid), "entry_id": "e_ws"},
            )
        )
        await sync_log.record(session, [SyncEvent("item", ws_iid, "upsert")])
    j_nosrc = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_nosrc is not None
    out_nosrc = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_nosrc,
        worker_id="w1",
        claimed_attempt=j_nosrc.attempts,
        queue_wait_ms=1,
    )
    assert out_nosrc.metric_status == "skipped"

    # Now add a whitespace-only ok source -> hits `if not source_inputs:` branch
    async with session_factory() as session, session.begin():
        session.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=ws_iid,
                entry_id="e_ws",
                source_url="https://ws.example.org/p",
                canonical_source_url="https://ws.example.org/p",
                source_type="html",
                title="Blank",
                extracted_excerpt="    ",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
        )
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{ws_iid}:ws",
                feed_id=ws_fid,
                item_id=ws_iid,
                priority=10,
                status="queued",
                payload={"item_id": str(ws_iid), "entry_id": "e_ws"},
            )
        )
        await sync_log.record(session, [SyncEvent("item", ws_iid, "upsert")])
    j_ws = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_ws is not None
    out_ws = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_ws,
        worker_id="w1",
        claimed_attempt=j_ws.attempts,
        queue_wait_ms=1,
    )
    assert out_ws.metric_status == "skipped"

    # (b) Persistent LLMContextLengthError exceeding MAX_OVERFLOW_RETRIES -> LLMConfigOverflowError
    from smartrss.llm.adapter import LLMConfigOverflowError

    class _AlwaysOverflowLLM(_StubDigestLLMAdapter):
        async def synthesize_digest_entry_research(
            self, *args: Any, **kwargs: Any
        ) -> DigestEntryResearchCallResult:
            raise LLMContextLengthError(
                "always too big", actual_prompt_tokens=60000, context_limit_tokens=8192
            )

    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:always_ovf",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_err"},
            )
        )
    j_always_ovf = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_always_ovf is not None
    with pytest.raises(LLMConfigOverflowError):
        await run_enrich_digest_entry(
            session_factory,
            _AlwaysOverflowLLM(),  # type: ignore[arg-type]
            job=j_always_ovf,
            worker_id="w1",
            claimed_attempt=j_always_ovf.attempts,
            queue_wait_ms=1,
        )
    async with session_factory() as session, session.begin():
        await session.execute(
            sa.update(Job).where(Job.id == j_always_ovf.id).values(status="failed")
        )

    # (c) rerun_requested flag in job payload triggers re-enqueue on commit + lease-loss guard
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:rerun_flag",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_err", "rerun_requested": True},
            )
        )
    j_rr = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_rr is not None
    out_rr = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_rr,
        worker_id="w1",
        claimed_attempt=j_rr.attempts,
        queue_wait_ms=1,
    )
    assert out_rr.metric_status == "ok" and out_rr.rerun_enqueued is True

    # (d) compute_digest_coverage_matches with embed_breaker_open=True and empty entries
    empty_m, empty_skip = await compute_digest_coverage_matches(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        digest_feed_id=fid,
        anchor_ts=datetime.now(UTC),
        editorial_entries=[],
        clustering_enabled=True,
        embed_model="nomic-embed-text:latest",
        model_thresholds={},
    )
    assert empty_m == {} and empty_skip is False

    breaker_m, breaker_skip = await compute_digest_coverage_matches(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        digest_feed_id=fid,
        anchor_ts=datetime.now(UTC),
        editorial_entries=[{"entry_id": "e1", "headline": "Test Headline", "links": []}],
        clustering_enabled=True,
        embed_model="nomic-embed-text:latest",
        model_thresholds={},
        embed_breaker_open=True,
    )
    assert breaker_m == {"e1": []} and breaker_skip is True

    # (e) run_refresh_digest_coverage with item_id=None returns skipped cleanly
    fake_none_job = Job(
        id=999999,
        job_type="refresh_digest_coverage",
        dedupe_key="ref:none",
        feed_id=None,
        item_id=None,
        priority=80,
        status="running",
        payload={},
    )
    out_none = await run_refresh_digest_coverage(
        session_factory,
        None,
        job=fake_none_job,
        worker_id="w1",
        claimed_attempt=1,
        queue_wait_ms=0,
    )
    assert out_none.metric_status == "skipped" and out_none.completed_atomically is False

    # (f) Lease-loss rollback on both enrich_digest_entry and refresh_digest_coverage
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:leaselost",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_err"},
            )
        )
    j_ll = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_ll is not None

    async def _steal_ede_lease() -> None:
        async with session_factory() as s, s.begin():
            await s.execute(
                sa.update(Job).where(Job.id == j_ll.id).values(locked_by="other-worker")
            )

    out_ll = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_ll,
        worker_id="w1",
        claimed_attempt=j_ll.attempts,
        queue_wait_ms=1,
        on_after_item_lock=_steal_ede_lease,
    )
    assert out_ll.lease_lost is True

    # Seed sponsored + extra entry on ws_iid and test lease-loss on refresh_digest_coverage
    async with session_factory() as session, session.begin():
        enr_ws = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == ws_iid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        enr_ws.digest_entries = list(enr_ws.digest_entries or []) + [
            {
                "entry_id": "e_spon",
                "ordinal": 1,
                "section": "Sponsors",
                "headline": "Ad Block",
                "source_excerpt": "Ad",
                "gist": None,
                "relevance_tier": None,
                "relevance_rationale": None,
                "links": [],
                "timestamp": None,
                "timestamp_seconds": None,
                "sponsored": True,
                "text_source": "feed_html",
                "gist_source": None,
                "research_context": None,
                "also_in_feeds": [],
            }
        ]
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"ref:{ws_iid}:leaselost",
                feed_id=ws_fid,
                item_id=ws_iid,
                priority=80,
                status="queued",
                payload={"item_id": str(ws_iid), "pass_number": 1},
            )
        )
        await sync_log.record(session, [SyncEvent("item", ws_iid, "upsert")])

    j_ref_ll = await _claim(session_factory, job_types=["refresh_digest_coverage"])
    assert j_ref_ll is not None

    async def _steal_ref_lease() -> None:
        async with session_factory() as s, s.begin():
            await s.execute(
                sa.update(Job).where(Job.id == j_ref_ll.id).values(locked_by="other-worker")
            )

    out_ref_ll = await run_refresh_digest_coverage(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_ref_ll,
        worker_id="w1",
        claimed_attempt=j_ref_ll.attempts,
        queue_wait_ms=1,
        on_after_item_lock=_steal_ref_lease,
    )
    assert out_ref_ll.lease_lost is True


async def test_1h_llm_slot_dispatch_and_breaker_for_digest_jobs(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """L7/L8: run_llm_once_slot dispatches enrich_digest_entry & refresh_digest_coverage."""
    import time as _time

    from smartrss.config import Settings
    from smartrss.llm.adapter import (
        LLMAuthError,
        LLMConfigOverflowError,
        LLMHealthStatus,
        LLMModelNotFoundError,
        LLMUnavailableError,
        LLMUnconfiguredError,
    )
    from smartrss.worker.llm_slot import (
        LLMCircuitBreaker,
        execute_enrich_digest_entry_with_breaker,
        execute_refresh_digest_coverage_with_breaker,
        run_llm_once_slot,
    )

    class _Counters:
        items_enriched = 0
        jobs_failed = 0
        items_clustered = 0
        total_llm_ms = 0

    class _HealthySlotLLM(_StubDigestLLMAdapter):
        configured = True

        async def check_llm_health(self, *, force: bool = False, **_kwargs: Any) -> LLMHealthStatus:
            return LLMHealthStatus(
                configured=True,
                runtime="ollama",
                model_name="stub-chat",
                status="ok",
                available_models_count=1,
                available_models=["stub-chat"],
            )

        async def check_embed_health(self, *, force: bool = False) -> LLMHealthStatus:
            return LLMHealthStatus(
                configured=True,
                runtime="ollama",
                model_name="nomic-embed-text:latest",
                status="ok",
                available_models_count=1,
                available_models=["nomic-embed-text:latest"],
            )

    fid, iid = await _seed_feed_and_item(session_factory, content_kind="digest")
    async with session_factory() as session, session.begin():
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                is_current=True,
                status="completed",
                tldr="Slot test",
                takeaways=["A"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="Fit",
                digest_entries=[
                    {
                        "entry_id": "e_slot",
                        "ordinal": 0,
                        "section": "News",
                        "headline": "Slot Entry",
                        "source_excerpt": "Brief",
                        "gist": "Old",
                        "relevance_tier": 4,
                        "relevance_rationale": "Fit",
                        "links": [
                            {
                                "url": "https://slot.example.org/p",
                                "canonical_url": "https://slot.example.org/p",
                                "domain": "slot.example.org",
                                "anchor": "Paper",
                            }
                        ],
                        "timestamp": None,
                        "timestamp_seconds": None,
                        "sponsored": False,
                        "text_source": "feed_html",
                        "gist_source": "digest_llm",
                        "research_context": None,
                        "also_in_feeds": [],
                    }
                ],
            )
        )
        session.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                entry_id="e_slot",
                source_url="https://slot.example.org/p",
                canonical_source_url="https://slot.example.org/p",
                source_type="html",
                title="Slot Paper",
                extracted_excerpt="Primary source excerpt for slot dispatch.",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
        )
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:slot_ok",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_slot"},
            )
        )
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"ref:{iid}:slot_ok",
                feed_id=fid,
                item_id=iid,
                priority=80,
                status="queued",
                payload={"item_id": str(iid), "pass_number": 1},
            )
        )
        await sync_log.record(session, [SyncEvent("item", iid, "upsert")])

    # 1. run_llm_once_slot dispatches both enrich_digest_entry & refresh_digest_coverage cleanly
    counters = _Counters()
    cfg = Settings(
        llm_base_url="http://127.0.0.1:11434",
        llm_chat_model="stub-chat",
        llm_embed_model="nomic-embed-text:latest",
    )
    work_changed = asyncio.Event()
    io_done = asyncio.Event()
    io_done.set()
    slot_res = await run_llm_once_slot(
        db_engine,
        session_factory,
        _HealthySlotLLM(),  # type: ignore[arg-type]
        worker_id="w-slot",
        deadline=_time.monotonic() + 10.0,
        work_changed=work_changed,
        io_done=io_done,
        settings=cfg,
        counters=counters,
    )
    assert slot_res is not None
    assert counters.items_enriched >= 1

    # 2. All 5 slot-level outage errors open chat breaker & release job without consuming attempt
    for exc_obj, expected_reason in (
        (LLMUnconfiguredError("not set"), "llm_unconfigured"),
        (LLMModelNotFoundError("missing"), "model_missing"),
        (LLMAuthError("401"), "auth_failed"),
        (LLMConfigOverflowError("ctx too small"), "config_overflow"),
        (LLMUnavailableError("conn refused"), "llm_unavailable"),
    ):

        class _ErrLLM(_HealthySlotLLM):
            def __init__(self, err: Exception) -> None:
                super().__init__()
                self._err = err

            async def synthesize_digest_entry_research(
                self, *args: Any, **kwargs: Any
            ) -> DigestEntryResearchCallResult:
                raise self._err

        async with session_factory() as session, session.begin():
            session.add(
                Job(
                    job_type="enrich_digest_entry",
                    dedupe_key=f"ede:{iid}:out_{expected_reason}",
                    feed_id=fid,
                    item_id=iid,
                    priority=10,
                    status="queued",
                    payload={"item_id": str(iid), "entry_id": "e_slot"},
                )
            )
        job_out = await _claim(session_factory, job_types=["enrich_digest_entry"])
        assert job_out is not None
        brk = LLMCircuitBreaker()
        reason = await execute_enrich_digest_entry_with_breaker(
            session_factory,
            _ErrLLM(exc_obj),  # type: ignore[arg-type]
            job=job_out,
            worker_id="w1",
            breaker=brk,
            counters=counters,
        )
        assert reason == expected_reason
        assert brk.is_open is True
        async with session_factory() as session, session.begin():
            await session.execute(
                sa.update(Job).where(Job.id == job_out.id).values(status="failed")
            )

    # 3. Unexpected error in enrich_digest_entry & refresh_digest_coverage -> fail_job_with_payload
    class _CrashLLM(_HealthySlotLLM):
        async def synthesize_digest_entry_research(
            self, *args: Any, **kwargs: Any
        ) -> DigestEntryResearchCallResult:
            raise RuntimeError("boom-ede")

    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:crash",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_slot"},
            )
        )
    j_crash = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_crash is not None
    await execute_enrich_digest_entry_with_breaker(
        session_factory,
        _CrashLLM(),  # type: ignore[arg-type]
        job=j_crash,
        worker_id="w1",
        breaker=LLMCircuitBreaker(),
        counters=counters,
    )
    assert counters.jobs_failed >= 1

    # Unexpected exception inside refresh_digest_coverage wrapper
    from unittest.mock import patch as _patch

    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"ref:{iid}:crash",
                feed_id=fid,
                item_id=iid,
                priority=80,
                status="queued",
                payload={"item_id": str(iid), "pass_number": 2},
            )
        )
    j_ref_crash = await _claim(session_factory, job_types=["refresh_digest_coverage"])
    assert j_ref_crash is not None
    prev_failed = counters.jobs_failed
    with _patch(
        "smartrss.worker.llm_slot.run_refresh_digest_coverage",
        side_effect=RuntimeError("boom-refresh"),
    ):
        await execute_refresh_digest_coverage_with_breaker(
            session_factory,
            _HealthySlotLLM(),  # type: ignore[arg-type]
            job=j_ref_crash,
            worker_id="w1",
            embed_breaker=LLMCircuitBreaker(),
            counters=counters,
        )
    assert counters.jobs_failed == prev_failed + 1

    # 4. run_llm_once_slot outage on enrich_digest_entry gates both digest_entry & enrich_item
    class _SlotOutageLLM(_HealthySlotLLM):
        async def synthesize_digest_entry_research(
            self, *args: Any, **kwargs: Any
        ) -> DigestEntryResearchCallResult:
            raise LLMUnavailableError("host down")

    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:slot_outage",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_slot"},
            )
        )
    slot_out = await run_llm_once_slot(
        db_engine,
        session_factory,
        _SlotOutageLLM(),  # type: ignore[arg-type]
        worker_id="w-slot-out",
        deadline=_time.monotonic() + 10.0,
        work_changed=asyncio.Event(),
        io_done=io_done,
        settings=cfg,
        counters=counters,
    )
    assert slot_out.gate_reason is not None and "llm_unavailable" in slot_out.gate_reason

    # 5. run_llm_daemon_loop dispatches enrich_digest_entry & refresh_digest_coverage (L7)
    from smartrss.worker.llm_slot import run_llm_daemon_loop

    stop_ev = asyncio.Event()
    dispatched = [0]

    class _DaemonStopLLM(_HealthySlotLLM):
        async def synthesize_digest_entry_research(
            self, *args: Any, **kwargs: Any
        ) -> DigestEntryResearchCallResult:
            dispatched[0] += 1
            stop_ev.set()
            return await super().synthesize_digest_entry_research(*args, **kwargs)

    async with session_factory() as session, session.begin():
        await session.execute(sa.delete(Job))
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"ede:{iid}:daemon_ok",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_slot"},
            )
        )
    await asyncio.wait_for(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            _DaemonStopLLM(),  # type: ignore[arg-type]
            worker_id="w-daemon",
            stop=stop_ev,
            settings=Settings(
                llm_base_url="http://127.0.0.1:11434",
                llm_chat_model="stub-chat",
                llm_embed_model="",
            ),
            idle_poll_seconds=0.05,
        ),
        timeout=10.0,
    )
    assert dispatched[0] == 1


async def test_1h_poll_enclosure_backfill_and_extract_short_fallback(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1h §4.2 enclosure backfill on unchanged item & 1h §4.3 short-extraction fallback."""
    from smartrss.worker.stages.extract_content import run_extract_content

    # 1. Enclosure backfill on an existing item whose entry_hash is unchanged (1h §4.2)
    fid = uuid.uuid4()
    async with session_factory() as session, session.begin():
        session.add(
            Feed(
                id=fid,
                feed_url="https://backfill-pod.example.com/rss.xml",
                site_url="https://backfill-pod.example.com",
                title="Backfill Pod",
                status="active",
                health_state="healthy",
                poll_interval_minutes=60,
                content_kind="podcast",
                config_version=1,
            )
        )
        await sync_log.record(session, [SyncEvent("feed", fid, "upsert")])

    rss_no_enc = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <title>Backfill Pod</title><link>https://backfill-pod.example.com</link>
      <item>
        <guid>ep-bf-1</guid>
        <title>Episode 10</title>
        <link>https://backfill-pod.example.com/ep10</link>
        <description><![CDATA[<p>00:05:00 Intro segment</p>]]></description>
      </item>
    </channel></rss>"""
    rss_with_enc = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <title>Backfill Pod</title><link>https://backfill-pod.example.com</link>
      <item>
        <guid>ep-bf-1</guid>
        <title>Episode 10</title>
        <link>https://backfill-pod.example.com/ep10</link>
        <enclosure url="https://cdn.backfill-pod.example.com/ep10.mp3"
                   type="audio/mpeg" length="1234"/>
        <description><![CDATA[<p>00:05:00 Intro segment</p>]]></description>
      </item>
    </channel></rss>"""

    await run_poll_feed(
        session_factory,
        _FakeHttp(
            {
                "https://backfill-pod.example.com/rss.xml": (
                    200,
                    "application/rss+xml",
                    rss_no_enc,
                )
            }
        ),  # type: ignore[arg-type]
        feed_id=fid,
    )
    out_bf = await run_poll_feed(
        session_factory,
        _FakeHttp(
            {
                "https://backfill-pod.example.com/rss.xml": (
                    200,
                    "application/rss+xml",
                    rss_with_enc,
                )
            }
        ),  # type: ignore[arg-type]
        feed_id=fid,
    )
    assert out_bf.items_updated >= 1
    async with session_factory() as session:
        ep = (await session.execute(sa.select(Item).where(Item.feed_id == fid))).scalar_one()
        assert ep.enclosure_url == "https://cdn.backfill-pod.example.com/ep10.mp3"
        assert ep.enclosure_type == "audio/mpeg"

    # Re-polling the identical enclosure is a no-op (poll_feed.py idempotent enclosure check)
    out_bf_dup = await run_poll_feed(
        session_factory,
        _FakeHttp(
            {
                "https://backfill-pod.example.com/rss.xml": (
                    200,
                    "application/rss+xml",
                    rss_with_enc,
                )
            }
        ),  # type: ignore[arg-type]
        feed_id=fid,
    )
    assert out_bf_dup.items_updated == 0

    # Suggestion check on non-article feed is a no-op
    from smartrss.worker.stages.poll_feed import maybe_update_feed_content_kind_suggestion

    assert await maybe_update_feed_content_kind_suggestion(session_factory, feed_id=fid) is None

    # 2. Short-extraction fallback on digest item (raw_plain_len >= 1000 & extracted < 30%)
    dfid, diid = await _seed_feed_and_item(
        session_factory,
        content_kind="digest",
        raw_summary="<p>" + ("Detailed engineering newsletter story sentence. " * 30) + "</p>",
    )
    async with session_factory() as session:
        ditem = await session.get(Item, diid)
        assert ditem is not None
        durl = ditem.canonical_url

    short_page_html = (
        b"<html><body><article>"
        b"<p>Continue reading this post for free</p>"
        b"<p>Short stub teaser text with more than eighty characters to exceed the minimum "
        b"extracted character threshold while staying far under thirty percent of the summary.</p>"
        b"</article></body></html>"
    )
    from smartrss.worker.stages.extract_content import DomainRateLimiter

    out_ext = await run_extract_content(
        session_factory,
        _FakeHttp({durl: (200, "text/html", short_page_html)}),  # type: ignore[arg-type]
        DomainRateLimiter(min_interval_seconds=0.0),
        item_id=diid,
    )
    assert out_ext.extraction_status == "fallback_rss"
    async with session_factory() as session:
        ditem2 = await session.get(Item, diid)
        assert ditem2 is not None
        assert ditem2.extraction_status == "fallback_rss"
        assert ditem2.page_paywall_detected is True
        assert ditem2.extracted_text is None

    # 3. Full-length digest extraction saves extracted_html + extracted_text cleanly (581->600)
    _, diid_ok = await _seed_feed_and_item(
        session_factory,
        content_kind="digest",
        raw_summary="<p>" + ("Short RSS digest preview sentence. " * 35) + "</p>",
    )
    async with session_factory() as session:
        ditem_ok = await session.get(Item, diid_ok)
        assert ditem_ok is not None
        durl_ok = ditem_ok.canonical_url

    full_digest_html = (
        b"<html><body><article><h2>Systems</h2><ul>"
        + (
            b"<li><a href='https://eng.example.org/p'>Distributed Systems Deep Dive</a> - "
            b"Detailed benchmark results covering storage engines, NVMe queues, and consensus.</li>"
            * 12
        )
        + b"</ul></article></body></html>"
    )
    out_ext_ok = await run_extract_content(
        session_factory,
        _FakeHttp({durl_ok: (200, "text/html", full_digest_html)}),  # type: ignore[arg-type]
        DomainRateLimiter(min_interval_seconds=0.0),
        item_id=diid_ok,
    )
    assert out_ext_ok.extraction_status == "ok"
    async with session_factory() as session:
        ditem_ok2 = await session.get(Item, diid_ok)
        assert ditem_ok2 is not None
        assert ditem_ok2.extracted_html is not None
        assert "Distributed Systems Deep Dive" in ditem_ok2.extracted_html


async def test_hi01_refresh_digest_coverage_preserves_embedding_matches_when_signal2_skipped(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """HI-01: Coverage refresh preserves stored embedding matches on embed outage, breaker, or
    clustering_enabled=False, without emitting spurious sync events."""
    from smartrss.db.models import AppSettings
    from smartrss.db.sync_log import APP_SETTINGS_ENTITY_ID

    digest_fid, digest_iid = await _seed_feed_and_item(session_factory, content_kind="digest")
    _feed_a, item_a = await _seed_feed_and_item(session_factory, content_kind="article")
    _feed_b, item_b = await _seed_feed_and_item(session_factory, content_kind="article")
    item_a_url = "https://exact-hi01-only.example.org/story"
    async with session_factory() as session, session.begin():
        item_a_row = await session.get(Item, item_a)
        assert item_a_row is not None
        item_a_row.canonical_url = item_a_url
        item_a_row.raw_url = item_a_url
        await sync_log.record(session, [SyncEvent("item", item_a, "upsert")])
    vec_match = [1.0] + [0.0] * 7
    async with session_factory() as session, session.begin():
        session.add(
            ItemEmbedding(
                item_id=item_b,
                model_name="nomic-embed-text:latest",
                dimensions=8,
                input_kind="title_excerpt",
                input_hash="hi01-h1",
                embedding=vec_match,
            )
        )
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=digest_iid,
                is_current=True,
                status="completed",
                tldr="HI-01 Digest",
                takeaways=["A"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="Fit",
                digest_entries=[
                    {
                        "entry_id": "e_sem",
                        "ordinal": 0,
                        "section": "Systems",
                        "headline": "NVMe Page Cache Splicing in Linux",
                        "source_excerpt": "Direct NVMe splice.",
                        "gist": "Direct NVMe splice.",
                        "relevance_tier": 4,
                        "relevance_rationale": "Fit",
                        "links": [
                            {
                                "url": item_a_url,
                                "canonical_url": item_a_url,
                                "domain": "example.com",
                                "anchor": "Exact Story",
                            }
                        ],
                        "timestamp": None,
                        "timestamp_seconds": None,
                        "sponsored": False,
                        "text_source": "feed_html",
                        "gist_source": "digest_llm",
                        "research_context": None,
                        "also_in_feeds": [],
                    }
                ],
            )
        )
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"hi01:{digest_iid}:pass1",
                feed_id=digest_fid,
                item_id=digest_iid,
                priority=60,
                status="queued",
                payload={"item_id": str(digest_iid), "pass_number": 1},
            )
        )
        await sync_log.record(session, [SyncEvent("item", digest_iid, "upsert")])

    # Pass 1 succeeds and stores the Signal 2 embedding match
    ok_llm = _StubDigestLLMAdapter(embed_vectors={"NVMe": vec_match})
    j1 = await _claim(session_factory, job_types=["refresh_digest_coverage"])
    assert j1 is not None
    out1 = await run_refresh_digest_coverage(
        session_factory,
        ok_llm,  # type: ignore[arg-type]
        job=j1,
        worker_id="w1",
        claimed_attempt=j1.attempts,
        queue_wait_ms=1,
    )
    assert out1.entries_updated == 1 and out1.embed_skipped is False

    async with session_factory() as session:
        seq_after_p1 = (
            await session.execute(sa.text("SELECT current_seq FROM sync_state WHERE id = 1"))
        ).scalar_one()

    # Pass 2a: Embedding runtime outage (embed_fail=True) preserves e_sem's embedding match
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"hi01:{digest_iid}:outage",
                feed_id=digest_fid,
                item_id=digest_iid,
                priority=60,
                status="queued",
                payload={"item_id": str(digest_iid), "pass_number": 2},
            )
        )
    j_out = await _claim(session_factory, job_types=["refresh_digest_coverage"])
    assert j_out is not None
    out_outage = await run_refresh_digest_coverage(
        session_factory,
        _StubDigestLLMAdapter(embed_fail=True),  # type: ignore[arg-type]
        job=j_out,
        worker_id="w1",
        claimed_attempt=j_out.attempts,
        queue_wait_ms=1,
    )
    assert out_outage.embed_skipped is True
    assert out_outage.entries_updated == 0

    # Pass 2b: Open embed circuit breaker preserves e_sem's embedding match
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"hi01:{digest_iid}:breaker",
                feed_id=digest_fid,
                item_id=digest_iid,
                priority=60,
                status="queued",
                payload={"item_id": str(digest_iid), "pass_number": 2},
            )
        )
    j_brk = await _claim(session_factory, job_types=["refresh_digest_coverage"])
    assert j_brk is not None
    out_brk = await run_refresh_digest_coverage(
        session_factory,
        ok_llm,  # type: ignore[arg-type]
        job=j_brk,
        worker_id="w1",
        claimed_attempt=j_brk.attempts,
        queue_wait_ms=1,
        embed_breaker_open=True,
    )
    assert out_brk.embed_skipped is True
    assert out_brk.entries_updated == 0

    # Pass 2c: clustering_enabled=False also preserves stored embedding matches
    async with session_factory() as session, session.begin():
        settings_row = await session.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.clustering_enabled = False
        session.add(
            Job(
                job_type="refresh_digest_coverage",
                dedupe_key=f"hi01:{digest_iid}:disabled",
                feed_id=digest_fid,
                item_id=digest_iid,
                priority=60,
                status="queued",
                payload={"item_id": str(digest_iid), "pass_number": 2},
            )
        )
        await sync_log.record(
            session, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")]
        )
        seq_after_toggle = (
            await session.execute(sa.text("SELECT current_seq FROM sync_state WHERE id = 1"))
        ).scalar_one()
    j_dis = await _claim(session_factory, job_types=["refresh_digest_coverage"])
    assert j_dis is not None
    out_dis = await run_refresh_digest_coverage(
        session_factory,
        ok_llm,  # type: ignore[arg-type]
        job=j_dis,
        worker_id="w1",
        claimed_attempt=j_dis.attempts,
        queue_wait_ms=1,
    )
    assert out_dis.embed_skipped is True
    assert out_dis.entries_updated == 0

    async with session_factory() as session:
        seq_final = (
            await session.execute(sa.text("SELECT current_seq FROM sync_state WHERE id = 1"))
        ).scalar_one()
        assert seq_after_p1 < seq_after_toggle
        assert seq_final == seq_after_toggle
        enr = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == digest_iid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr.digest_entries is not None
        matches = enr.digest_entries[0]["also_in_feeds"]
        assert len(matches) == 2
        assert matches[0]["item_id"] == str(item_a) and matches[0]["match_type"] == "exact_url"
        assert matches[1]["item_id"] == str(item_b) and matches[1]["match_type"] == "embedding"


async def test_hi07_enrich_digest_entry_rechecks_content_kind_at_commit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """HI-07: If feed.content_kind reverts to 'article' mid-flight, Step 3 skips patching."""
    fid, iid = await _seed_feed_and_item(session_factory, content_kind="podcast")
    async with session_factory() as session, session.begin():
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                is_current=True,
                status="completed",
                tldr="Pod",
                takeaways=["A"],
                depth_type="discussion",
                relevance_tier=4,
                relevance_rationale="Fit",
                digest_entries=[
                    {
                        "entry_id": "e_hi07",
                        "ordinal": 0,
                        "section": "Chapters",
                        "headline": "Storage Topic",
                        "source_excerpt": "Original chapter notes.",
                        "gist": "Original podcast gist.",
                        "relevance_tier": 4,
                        "relevance_rationale": "Fit",
                        "links": [
                            {
                                "url": "https://hi07.example.org/p",
                                "canonical_url": "https://hi07.example.org/p",
                                "domain": "hi07.example.org",
                                "anchor": "Paper",
                            }
                        ],
                        "timestamp": "00:05:00",
                        "timestamp_seconds": 300,
                        "sponsored": False,
                        "text_source": "feed_html",
                        "gist_source": "digest_llm",
                        "research_context": None,
                        "also_in_feeds": [],
                    }
                ],
            )
        )
        session.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                entry_id="e_hi07",
                source_url="https://hi07.example.org/p",
                canonical_source_url="https://hi07.example.org/p",
                source_type="html",
                title="HI07 Paper",
                extracted_excerpt="Primary source content.",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
        )
        session.add(
            Job(
                job_type="enrich_digest_entry",
                dedupe_key=f"hi07:{iid}:e_hi07",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={"item_id": str(iid), "entry_id": "e_hi07"},
            )
        )
        await sync_log.record(session, [SyncEvent("item", iid, "upsert")])

    async def _revert_feed_to_article() -> None:
        async with session_factory() as s, s.begin():
            f_row = await s.get(Feed, fid)
            assert f_row is not None
            f_row.content_kind = "article"
            await sync_log.record(s, [SyncEvent("feed", fid, "upsert")])

    job = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert job is not None
    out = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=job,
        worker_id="w1",
        claimed_attempt=job.attempts,
        queue_wait_ms=1,
        on_before_commit_lock=_revert_feed_to_article,
    )
    assert out.metric_status == "skipped"
    assert out.completed_atomically is True
    async with session_factory() as session:
        enr = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == iid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr.digest_entries is not None
        assert enr.digest_entries[0]["gist"] == "Original podcast gist."
        assert enr.digest_entries[0]["gist_source"] == "digest_llm"
        assert enr.digest_entries[0]["research_context"] is None


async def test_hi02_failed_404_refetch_skips_llm_and_preserves_research_context(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """HI-02: Permanent 404 Dig Deeper re-fetch chains 0 enrich_digest_entry jobs; updated ok
    content DOES chain; and null research_context synthesis never blanks an existing context."""
    from smartrss.worker.stages.extract_content import DomainRateLimiter

    fid, iid = await _seed_feed_and_item(session_factory, content_kind="digest")
    src_url = "https://hi02.example.org/benchmark-paper"
    async with session_factory() as session, session.begin():
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                is_current=True,
                status="completed",
                tldr="HI-02 Digest",
                takeaways=["A"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="Fit",
                digest_entries=[
                    {
                        "entry_id": "e_hi02",
                        "ordinal": 0,
                        "section": "Systems",
                        "headline": "NVMe Benchmark Paper",
                        "source_excerpt": "Short blurb.",
                        "gist": "NVMe benchmark gist.",
                        "relevance_tier": 4,
                        "relevance_rationale": "Fit",
                        "links": [
                            {
                                "url": src_url,
                                "canonical_url": src_url,
                                "domain": "hi02.example.org",
                                "anchor": "Read benchmark paper",
                            }
                        ],
                        "timestamp": None,
                        "timestamp_seconds": None,
                        "sponsored": False,
                        "text_source": "feed_html",
                        "gist_source": "digest_llm",
                        "research_context": "Existing high-value primary context.",
                        "also_in_feeds": [],
                    }
                ],
            )
        )
        session.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                entry_id="e_hi02",
                source_url=src_url,
                canonical_source_url=src_url,
                source_type="html",
                title="Original Paper",
                extracted_excerpt="Original verified benchmark excerpt from v1.",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
        )
        session.add(
            Job(
                job_type="mini_research",
                dedupe_key=f"hi02:{iid}:404",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={
                    "trigger_reason": "user_request",
                    "force_refetch": True,
                    "include_pdfs_override": True,
                    "entry_id": "e_hi02",
                },
            )
        )
        await sync_log.record(session, [SyncEvent("item", iid, "upsert")])

    # 1. Permanent HTTP 404 re-fetch -> preserves ok source (Z-01) AND chains 0 enrich_digest_entry
    j_404 = await _claim(session_factory, job_types=["mini_research"])
    assert j_404 is not None
    out_404 = await run_mini_research(
        session_factory,
        _FakeHttp({src_url: (404, "text/html", b"Not Found")}),  # type: ignore[arg-type]
        DomainRateLimiter(min_interval_seconds=0.0),
        job=j_404,
        worker_id="w1",
        claimed_attempt=j_404.attempts,
        queue_wait_ms=1,
    )
    assert out_404.metric_status == "ok"
    async with session_factory() as session:
        queued_ede = (
            (
                await session.execute(
                    sa.select(Job).where(
                        Job.item_id == iid,
                        Job.job_type == "enrich_digest_entry",
                        Job.status == "queued",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert queued_ede == []
        rs_row = (
            await session.execute(
                sa.select(ResearchSource).where(
                    ResearchSource.item_id == iid, ResearchSource.entry_id == "e_hi02"
                )
            )
        ).scalar_one()
        assert rs_row.fetch_status == "ok"
        assert rs_row.extracted_excerpt == "Original verified benchmark excerpt from v1."

    # 2. Positive case: re-fetch returning UPDATED ok content DOES chain enrich_digest_entry!
    updated_html = (
        b"<html><head><title>Updated Paper v2</title></head><body><article>"
        b"<p>Updated benchmark v2 shows 3.5x lower p99 latency on Linux 7.2 io_uring queues "
        b"with zero-copy NVMe page cache splicing across 64 concurrent database worker threads.</p>"
        b"</article></body></html>"
    )
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="mini_research",
                dedupe_key=f"hi02:{iid}:ok_v2",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={
                    "trigger_reason": "user_request",
                    "force_refetch": True,
                    "include_pdfs_override": True,
                    "entry_id": "e_hi02",
                },
            )
        )
    j_v2 = await _claim(session_factory, job_types=["mini_research"])
    assert j_v2 is not None
    out_v2 = await run_mini_research(
        session_factory,
        _FakeHttp({src_url: (200, "text/html", updated_html)}),  # type: ignore[arg-type]
        DomainRateLimiter(min_interval_seconds=0.0),
        job=j_v2,
        worker_id="w1",
        claimed_attempt=j_v2.attempts,
        queue_wait_ms=1,
    )
    assert out_v2.metric_status == "ok"
    chained_ede = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert chained_ede is not None

    # 3. Path B: If LLM returns research_context=None, existing non-null context is preserved!
    class _NullResearchLLM(_StubDigestLLMAdapter):
        async def synthesize_digest_entry_research(
            self, *args: Any, **kwargs: Any
        ) -> DigestEntryResearchCallResult:
            return DigestEntryResearchCallResult(
                output=DigestEntryResearchOutput(research_context=None, grounded_gist=None),
                metrics=_make_metrics(),
            )

    out_null = await run_enrich_digest_entry(
        session_factory,
        _NullResearchLLM(),  # type: ignore[arg-type]
        job=chained_ede,
        worker_id="w1",
        claimed_attempt=chained_ede.attempts,
        queue_wait_ms=1,
    )
    assert out_null.metric_status == "ok"
    async with session_factory() as session:
        enr_final = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == iid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr_final.digest_entries is not None
        assert (
            enr_final.digest_entries[0]["research_context"]
            == "Existing high-value primary context."
        )


async def test_hi02_f1_retry_after_failed_synthesis_and_fingerprint_tracking(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """HI-02-F1: Retrying Dig Deeper after a failed synthesis (with identical HTML) must chain
    enrich_digest_entry; once synthesized, a 404 re-fetch still queues 0; and if v2 synthesis fails
    while v1 context remains, retrying identical v2 still chains because research_sources_fp != v2.
    Also verifies carry_forward_entry_research preserves research_sources_fp."""
    from smartrss.domain.digest import carry_forward_entry_research
    from smartrss.worker.stages.extract_content import DomainRateLimiter

    fid, iid = await _seed_feed_and_item(session_factory, content_kind="digest")
    src_url = "https://hi02f1.example.org/paper"
    v1_html = (
        b"<html><head><title>Paper v1</title></head><body><article>"
        b"<p>Version one benchmark details with 2.1x lower tail latency on io_uring queues "
        b"under mixed read/write database workloads across NVMe namespaces.</p>"
        b"</article></body></html>"
    )
    v2_html = (
        b"<html><head><title>Paper v2</title></head><body><article>"
        b"<p>Version two benchmark errata reports 3.8x speedup after kernel 7.2 patchset "
        b"enabled zero-copy ring buffer submission for concurrent SQLite and Postgres pages.</p>"
        b"</article></body></html>"
    )

    async with session_factory() as session, session.begin():
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                is_current=True,
                status="completed",
                tldr="HI-02-F1 Digest",
                takeaways=["A"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="Fit",
                digest_entries=[
                    {
                        "entry_id": "e_f1",
                        "ordinal": 0,
                        "section": "Systems",
                        "headline": "Storage Errata",
                        "source_excerpt": "Short blurb.",
                        "gist": "Storage errata gist.",
                        "relevance_tier": 4,
                        "relevance_rationale": "Fit",
                        "links": [
                            {
                                "url": src_url,
                                "canonical_url": src_url,
                                "domain": "hi02f1.example.org",
                                "anchor": "Read paper",
                            }
                        ],
                        "timestamp": None,
                        "timestamp_seconds": None,
                        "sponsored": False,
                        "text_source": "feed_html",
                        "gist_source": "digest_llm",
                        "research_context": None,
                        "also_in_feeds": [],
                    }
                ],
            )
        )
        session.add(
            Job(
                job_type="mini_research",
                dedupe_key=f"hi02f1:{iid}:click1",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={
                    "trigger_reason": "user_request",
                    "force_refetch": True,
                    "include_pdfs_override": True,
                    "entry_id": "e_f1",
                },
            )
        )
        await sync_log.record(session, [SyncEvent("item", iid, "upsert")])

    # 1. Click 1: HTTP 200 -> chains one enrich_digest_entry
    j_mr1 = await _claim(session_factory, job_types=["mini_research"])
    assert j_mr1 is not None
    out_mr1 = await run_mini_research(
        session_factory,
        _FakeHttp({src_url: (200, "text/html", v1_html)}),  # type: ignore[arg-type]
        DomainRateLimiter(min_interval_seconds=0.0),
        job=j_mr1,
        worker_id="w1",
        claimed_attempt=j_mr1.attempts,
        queue_wait_ms=1,
    )
    assert out_mr1.metric_status == "ok"
    j_ede1 = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_ede1 is not None

    # 2. Chained enrich_digest_entry FAILS -> research_context stays None
    async with session_factory() as session, session.begin():
        await session.execute(
            sa.update(Job).where(Job.id == j_ede1.id).values(status="failed", last_error="parse")
        )

    # 3. Click 2: force_refetch=True with IDENTICAL v1 HTML -> MUST chain enrich_digest_entry!
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="mini_research",
                dedupe_key=f"hi02f1:{iid}:click2",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={
                    "trigger_reason": "user_request",
                    "force_refetch": True,
                    "include_pdfs_override": True,
                    "entry_id": "e_f1",
                },
            )
        )
    j_mr2 = await _claim(session_factory, job_types=["mini_research"])
    assert j_mr2 is not None
    out_mr2 = await run_mini_research(
        session_factory,
        _FakeHttp({src_url: (200, "text/html", v1_html)}),  # type: ignore[arg-type]
        DomainRateLimiter(min_interval_seconds=0.0),
        job=j_mr2,
        worker_id="w1",
        claimed_attempt=j_mr2.attempts,
        queue_wait_ms=1,
    )
    assert out_mr2.metric_status == "ok"
    j_ede2 = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_ede2 is not None, "HI-02-F1: retry after failed synthesis must queue synthesis"

    # 4. Run j_ede2 to success -> sets research_context + research_sources_fp
    out_ede2 = await run_enrich_digest_entry(
        session_factory,
        _StubDigestLLMAdapter(),  # type: ignore[arg-type]
        job=j_ede2,
        worker_id="w1",
        claimed_attempt=j_ede2.attempts,
        queue_wait_ms=1,
    )
    assert out_ede2.metric_status == "ok"
    async with session_factory() as session:
        enr_v1 = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == iid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr_v1.digest_entries is not None
        fp_v1 = enr_v1.digest_entries[0].get("research_sources_fp")
        assert isinstance(fp_v1, str) and len(fp_v1) > 0
        assert enr_v1.digest_entries[0]["research_context"] is not None

        # Verify carry_forward_entry_research preserves research_sources_fp across re-enrichment
        carried = carry_forward_entry_research(
            [{"entry_id": "e_f1", "research_context": None}],
            prev_entries=enr_v1.digest_entries,
            ok_entry_ids={"e_f1"},
        )
        assert carried[0]["research_sources_fp"] == fp_v1

    # 5. Click 3: permanent 404 re-fetch after successful synthesis -> MUST queue 0 jobs
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="mini_research",
                dedupe_key=f"hi02f1:{iid}:click3_404",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={
                    "trigger_reason": "user_request",
                    "force_refetch": True,
                    "include_pdfs_override": True,
                    "entry_id": "e_f1",
                },
            )
        )
    j_mr3 = await _claim(session_factory, job_types=["mini_research"])
    assert j_mr3 is not None
    out_mr3 = await run_mini_research(
        session_factory,
        _FakeHttp({src_url: (404, "text/html", b"Not Found")}),  # type: ignore[arg-type]
        DomainRateLimiter(min_interval_seconds=0.0),
        job=j_mr3,
        worker_id="w1",
        claimed_attempt=j_mr3.attempts,
        queue_wait_ms=1,
    )
    assert out_mr3.metric_status == "ok"
    assert await _claim(session_factory, job_types=["enrich_digest_entry"]) is None

    # 6. Click 4: updated v2 HTML -> chains; v2 synthesis fails (leaving v1 context + fp_v1);
    #    Click 5: identical v2 HTML -> STILL chains because synthesized_fp (fp_v1) != fp_v2!
    async with session_factory() as session, session.begin():
        session.add(
            Job(
                job_type="mini_research",
                dedupe_key=f"hi02f1:{iid}:click4_v2",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={
                    "trigger_reason": "user_request",
                    "force_refetch": True,
                    "include_pdfs_override": True,
                    "entry_id": "e_f1",
                },
            )
        )
    j_mr4 = await _claim(session_factory, job_types=["mini_research"])
    assert j_mr4 is not None
    await run_mini_research(
        session_factory,
        _FakeHttp({src_url: (200, "text/html", v2_html)}),  # type: ignore[arg-type]
        DomainRateLimiter(min_interval_seconds=0.0),
        job=j_mr4,
        worker_id="w1",
        claimed_attempt=j_mr4.attempts,
        queue_wait_ms=1,
    )
    j_ede_v2_fail = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_ede_v2_fail is not None
    async with session_factory() as session, session.begin():
        await session.execute(
            sa.update(Job).where(Job.id == j_ede_v2_fail.id).values(status="failed")
        )
        session.add(
            Job(
                job_type="mini_research",
                dedupe_key=f"hi02f1:{iid}:click5_v2_retry",
                feed_id=fid,
                item_id=iid,
                priority=10,
                status="queued",
                payload={
                    "trigger_reason": "user_request",
                    "force_refetch": True,
                    "include_pdfs_override": True,
                    "entry_id": "e_f1",
                },
            )
        )
    j_mr5 = await _claim(session_factory, job_types=["mini_research"])
    assert j_mr5 is not None
    await run_mini_research(
        session_factory,
        _FakeHttp({src_url: (200, "text/html", v2_html)}),  # type: ignore[arg-type]
        DomainRateLimiter(min_interval_seconds=0.0),
        job=j_mr5,
        worker_id="w1",
        claimed_attempt=j_mr5.attempts,
        queue_wait_ms=1,
    )
    j_ede_v2_retry = await _claim(session_factory, job_types=["enrich_digest_entry"])
    assert j_ede_v2_retry is not None, (
        "Stale v1 context with research_sources_fp != fp_v2 must chain synthesis on v2 retry"
    )
