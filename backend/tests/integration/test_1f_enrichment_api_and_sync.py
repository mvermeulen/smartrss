"""Real-PG integration tests for 1f enrichment, FTS, sync & API (1f-T07c, T08c, T10–T12)."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.conftest import StubSafeHttpClient, make_rss_xml
from tests.integration.test_1d_enrichment_pipeline import (
    FakeLLMAdapter,
    make_test_item,
)

from smartrss.config import Settings
from smartrss.db.models import (
    Cluster,
    Feed,
    ItemEnrichment,
    Job,
    PromptConfig,
    ResearchSource,
    SyncChange,
)
from smartrss.db.sync_log import MissingSyncEventError, SyncEvent, sync_log
from smartrss.jobs.queue import claim_next_job, enqueue_job
from smartrss.llm.adapter import (
    EnrichmentCallResult,
    LLMCallMetrics,
    LLMConfigOverflowError,
    LLMContextLengthError,
)
from smartrss.llm.prompts import (
    DEFAULT_SYSTEM_REVISION,
    DEFAULT_USER_REVISION,
    ensure_default_prompts,
)
from smartrss.llm.schema import EnrichmentOutput, NormalizedTag
from smartrss.search.fts import reindex_all_items
from smartrss.security.safe_http import DomainRateLimiter, FetchResult
from smartrss.worker.stages.cluster_item import recompute_cluster_metadata
from smartrss.worker.stages.enrich_item import run_enrich_item
from smartrss.worker.stages.extract_content import run_extract_content
from smartrss.worker.stages.mini_research import run_mini_research
from smartrss.worker.stages.poll_feed import run_poll_feed


def _auth_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Host": "localhost:8080",
        "Content-Type": "application/json",
    }


def _make_call_result(out: EnrichmentOutput) -> EnrichmentCallResult:
    return EnrichmentCallResult(
        output=out,
        tags=[NormalizedTag(slug=t, display_name=t) for t in out.tags],
        metrics=LLMCallMetrics(
            model_name="test-model",
            prompt_eval_ms=12,
            generation_ms=34,
            total_latency_ms=46,
            prompt_tokens=200,
            completion_tokens=80,
            parse_retries=0,
        ),
    )


async def _exec_enrich(
    session_factory: async_sessionmaker[AsyncSession],
    adapter: Any,
    job: Job,
    *,
    worker_id: str,
) -> Any:
    return await run_enrich_item(
        session_factory,
        adapter,
        job=job,
        worker_id=worker_id,
        claimed_attempt=job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
    )


async def _create_feed(
    session: AsyncSession,
    *,
    title: str = "Research Feed",
    url: str | None = None,
    research_policy: dict[str, Any] | None = None,
) -> Feed:
    fid = uuid.uuid4()
    feed = Feed(
        id=fid,
        feed_url=url or f"https://feeds.example.com/{fid.hex[:8]}/rss.xml",
        title=title,
        status="active",
        health_state="healthy",
        poll_interval_minutes=60,
        fetch_full_text=True,
        research_policy=research_policy
        or {"enabled": False, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
    )
    session.add(feed)
    await sync_log.record(session, [SyncEvent("feed", feed.id, "upsert")])
    await session.flush()
    return feed


async def _insert_research_source(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    url: str = "https://arxiv.org/pdf/2601.55555.pdf",
    source_type: str = "arxiv",
    title: str = "Attention Scaling Law Paper",
    excerpt: str = "Primary paper proves O(N log N) scaling across 128K tokens with benchmarks.",
    fetch_status: str = "ok",
    page_count: int | None = 14,
    content_bytes: int | None = 123456,
    truncated: bool = False,
    error_message: str | None = None,
) -> ResearchSource:
    now = datetime.now(UTC)
    src = ResearchSource(
        id=uuid.uuid4(),
        item_id=item_id,
        source_url=url,
        canonical_source_url=url,
        source_type=source_type,
        title=title,
        trigger_reason="feed_policy",
        fetch_status=fetch_status,
        hop_depth=1,
        extracted_excerpt=excerpt,
        truncated=truncated,
        page_count=page_count,
        content_bytes=content_bytes,
        error_message=error_message,
        content_fetched_at=now if fetch_status == "ok" else None,
        fetched_at=now,
    )
    session.add(src)
    await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
    await session.flush()
    return src


# ---------------------------------------------------------------------------
# 1f-T07(c): Q-5 Manual Re-enrich reuses existing research_sources without refetching
# ---------------------------------------------------------------------------


async def test_1f_t07c_manual_re_enrich_reuses_existing_research_sources_without_refetch(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T07(c) / Q-5: POST /items/{id}/re-enrich queues enrich_item and reuses sources."""
    client: httpx.AsyncClient = api_env["client"]
    headers = _auth_headers(api_env["token"])

    async with session_factory() as s:
        feed = await _create_feed(
            s,
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
        )
        item = make_test_item(
            feed.id,
            guid="q5-re-enrich",
            url="https://blog.example.com/q5-post",
            title="Blog Commentary on Attention Scaling",
            extracted_text="Blog post discussing the new attention paper in depth. " * 15,
        )
        s.add(item)
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await _insert_research_source(s, item_id=item.id)
        await s.commit()
        item_id = item.id

    resp = await client.post(f"/api/v1/items/{item_id}/re-enrich", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["queued"] is True

    # Verify NO mini_research job was enqueued (only enrich_item)
    async with session_factory() as s:
        jobs = (await s.execute(sa.select(Job).where(Job.item_id == item_id))).scalars().all()
        assert [j.job_type for j in jobs] == ["enrich_item"]

    seen_research_flags: list[bool] = []
    seen_user_msgs: list[str] = []

    class _ResearchCapturingAdapter(FakeLLMAdapter):
        async def enrich(
            self,
            messages: list[dict[str, str]],
            *,
            model: str | None = None,
            estimated_prompt_tokens: int = 0,
            estimated_system_tokens: int = 0,
            include_research_context: bool = False,
            **_kwargs: Any,
        ) -> EnrichmentCallResult:
            seen_research_flags.append(include_research_context)
            seen_user_msgs.append(messages[1]["content"])
            return _make_call_result(
                EnrichmentOutput(
                    tldr="Blog covers new attention scaling results.",
                    takeaways=["O(N log N) scaling at 128K context.", "Verified on H200 cluster."],
                    depth_type="paper-report",
                    relevance_tier=5,
                    relevance_rationale="Directly matches systems interests.",
                    tags=["llm", "attention"],
                    research_context="Primary paper proves O(N log N) scaling across 128K tokens.",
                )
            )

    adapter = _ResearchCapturingAdapter()
    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-q5", job_types=["enrich_item"], lease_seconds=60)
        assert job is not None
        await s.commit()

    outcome = await _exec_enrich(session_factory, adapter, job, worker_id="w-q5")
    assert outcome.metric_status == "ok"
    assert seen_research_flags == [True]
    assert "Attention Scaling Law Paper" in seen_user_msgs[0]

    async with session_factory() as s:
        enr = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr.research_context == "Primary paper proves O(N log N) scaling across 128K tokens."


# ---------------------------------------------------------------------------
# 1f-T08(c): Concurrent mini_research commit during running enrich_item triggers rerun
# ---------------------------------------------------------------------------


async def test_1f_t08c_concurrent_research_commit_triggers_enrich_fingerprint_rerun(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T08(c): Mid-inference research_sources update triggers EnrichInputFingerprint rerun."""
    async with session_factory() as s:
        feed = await _create_feed(s)
        item = make_test_item(
            feed.id,
            guid="fp-drift-1",
            url="https://blog.example.com/fp-drift",
            title="Concurrent Research Test",
            extracted_text="Substantive engineering article content. " * 20,
        )
        s.add(item)
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            feed_id=feed.id,
            item_id=item.id,
            priority=50,
            payload={},
        )
        await s.commit()
        item_id = item.id

    class _MidFlightMutatingAdapter(FakeLLMAdapter):
        async def enrich(
            self,
            messages: list[dict[str, str]],
            *,
            model: str | None = None,
            estimated_prompt_tokens: int = 0,
            estimated_system_tokens: int = 0,
            include_research_context: bool = False,
            **_kwargs: Any,
        ) -> EnrichmentCallResult:
            # Simulate mini_research committing a new ok source while LLM inference is running
            async with session_factory() as s_mid:
                await _insert_research_source(
                    s_mid,
                    item_id=item_id,
                    url="https://arxiv.org/pdf/2601.77777.pdf",
                    title="Fresh Concurrent Paper",
                )
                await s_mid.commit()
            return _make_call_result(
                EnrichmentOutput(
                    tldr="Initial summary without research.",
                    takeaways=["Initial point.", "Second point."],
                    depth_type="deep-dive",
                    relevance_tier=4,
                    relevance_rationale="Good fit.",
                    tags=["systems"],
                    research_context=None,
                )
            )

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-fp", job_types=["enrich_item"], lease_seconds=60)
        assert job is not None
        await s.commit()

    outcome = await _exec_enrich(
        session_factory, _MidFlightMutatingAdapter(), job, worker_id="w-fp"
    )
    assert outcome.metric_status == "ok"

    # A fresh queued enrich_item job MUST be scheduled due to research_sources_fingerprint drift
    async with session_factory() as s:
        queued_jobs = (
            (
                await s.execute(
                    sa.select(Job).where(
                        Job.item_id == item_id,
                        Job.job_type == "enrich_item",
                        Job.status == "queued",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(queued_jobs) == 1


# ---------------------------------------------------------------------------
# 1f-T10(a) DB & 1f-T10(e): Prompt upgrade non-clobbering & Y-10/F-07 overflow sequence
# ---------------------------------------------------------------------------


async def test_1f_t10a_ensure_default_prompts_upgrades_without_clobbering_user_prompt(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T10(a): ensure_default_prompts seeds 1f-v1 without overwriting active origin='user'."""
    async with session_factory() as s:
        # User customized enrichment_user (omitting {{research_sources}})
        active_usr = (
            await s.execute(
                sa.select(PromptConfig).where(
                    PromptConfig.name == "enrichment_user",
                    PromptConfig.is_active.is_(True),
                )
            )
        ).scalar_one()
        active_usr.is_active = False
        await s.flush()
        s.add(
            PromptConfig(
                id=uuid.uuid4(),
                name="enrichment_user",
                version=active_usr.version + 1,
                origin="user",
                default_revision=None,
                template_text="Custom:\n{{article_metadata}}\n{{article_content}}",
                model_override=None,
                is_active=True,
                notes="User custom prompt",
            )
        )
        await s.commit()

    async with session_factory() as s:
        inserted = await ensure_default_prompts(s)
        await s.commit()
        assert inserted == 2

        sys_active = (
            await s.execute(
                sa.select(PromptConfig).where(
                    PromptConfig.name == "enrichment_system",
                    PromptConfig.is_active.is_(True),
                )
            )
        ).scalar_one()
        assert sys_active.origin == "default"
        assert sys_active.default_revision == DEFAULT_SYSTEM_REVISION

        usr_active = (
            await s.execute(
                sa.select(PromptConfig).where(
                    PromptConfig.name == "enrichment_user",
                    PromptConfig.is_active.is_(True),
                )
            )
        ).scalar_one()
        # User customization preserved as active; 1f-v1 seeded inactive alongside it
        assert usr_active.origin == "user"
        usr_1f = (
            await s.execute(
                sa.select(PromptConfig).where(
                    PromptConfig.name == "enrichment_user",
                    PromptConfig.default_revision == DEFAULT_USER_REVISION,
                )
            )
        ).scalar_one()
        assert usr_1f.is_active is False


async def test_1f_t10e_y10_f07_context_overflow_exact_recovery_sequence(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T10(e) / F-07: Exact overflow sequence: Step 1 -> 1b -> Step 2 -> Step 3 -> Step 4."""
    async with session_factory() as s:
        feed = await _create_feed(s)
        item = make_test_item(
            feed.id,
            guid="overflow-seq-1",
            url="https://blog.example.com/overflow-seq",
            title="Very Long Deep Dive Article",
            extracted_text=("UniqueExtractedBodyToken detailed engineering analysis. " * 220),
        )
        item.raw_summary = "<p>Concise RSS summary fallback text for Step 2 verification.</p>"
        s.add(item)
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await _insert_research_source(
            s,
            item_id=item.id,
            title="Large Research PDF",
            excerpt=("UniqueResearchExcerptToken empirical ablation benchmark data. " * 180),
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            feed_id=feed.id,
            item_id=item.id,
            priority=50,
            payload={},
        )
        await s.commit()
        item_id = item.id

    recorded_calls: list[dict[str, Any]] = []

    class _AlwaysOverflowAdapter(FakeLLMAdapter):
        @property
        def effective_num_ctx(self) -> int:
            return 8192

        async def enrich(
            self,
            messages: list[dict[str, str]],
            *,
            model: str | None = None,
            estimated_prompt_tokens: int = 0,
            estimated_system_tokens: int = 0,
            include_research_context: bool = False,
            **_kwargs: Any,
        ) -> EnrichmentCallResult:
            user_msg = messages[1]["content"]
            recorded_calls.append(
                {
                    "include_research_context": include_research_context,
                    "has_extracted_body": "UniqueExtractedBodyToken" in user_msg,
                    "has_research_excerpt": "UniqueResearchExcerptToken" in user_msg,
                    "has_summary": "Concise RSS summary fallback" in user_msg,
                    "user_len": len(user_msg),
                }
            )
            raise LLMContextLengthError(
                "prompt exceeds context window",
                actual_prompt_tokens=9600,
                context_limit_tokens=8192,
            )

    async with session_factory() as s:
        job = await claim_next_job(
            s, worker_id="w-ovf", job_types=["enrich_item"], lease_seconds=60
        )
        assert job is not None
        await s.commit()

    with pytest.raises(LLMConfigOverflowError):
        await _exec_enrich(session_factory, _AlwaysOverflowAdapter(), job, worker_id="w-ovf")

    # Assert 5-attempt sequence: Initial -> Step 1 -> Step 1b -> Step 2 -> Step 3 -> Step 4 raise
    assert len(recorded_calls) == 5, recorded_calls
    # Call 0: initial full article + research
    assert recorded_calls[0]["include_research_context"] is True
    assert recorded_calls[0]["has_extracted_body"] is True
    assert recorded_calls[0]["has_research_excerpt"] is True
    # Call 1 (Step 1): shrunk article + shrunk research
    assert recorded_calls[1]["include_research_context"] is True
    assert recorded_calls[1]["has_extracted_body"] is True
    assert recorded_calls[1]["has_research_excerpt"] is True
    assert recorded_calls[1]["user_len"] < recorded_calls[0]["user_len"]
    # Call 2 (Step 1b): research-free retry BEFORE summary_only (keeps extracted body!)
    assert recorded_calls[2]["include_research_context"] is False
    assert recorded_calls[2]["has_extracted_body"] is True
    assert recorded_calls[2]["has_research_excerpt"] is False
    # Call 3 (Step 2): summary_only (no extracted body, no research)
    assert recorded_calls[3]["include_research_context"] is False
    assert recorded_calls[3]["has_extracted_body"] is False
    assert recorded_calls[3]["has_summary"] is True
    assert recorded_calls[3]["has_research_excerpt"] is False
    # Call 4 (Step 3): metadata_only (no summary, no extracted body, no research)
    assert recorded_calls[4]["include_research_context"] is False
    assert recorded_calls[4]["has_extracted_body"] is False
    assert recorded_calls[4]["has_summary"] is False
    assert recorded_calls[4]["has_research_excerpt"] is False

    # Now verify recovery at Step 1b succeeds with research_context=None and prompt_truncated=True
    step1b_calls = 0

    class _RecoverAtStep1bAdapter(FakeLLMAdapter):
        @property
        def effective_num_ctx(self) -> int:
            return 8192

        async def enrich(
            self,
            messages: list[dict[str, str]],
            *,
            model: str | None = None,
            estimated_prompt_tokens: int = 0,
            estimated_system_tokens: int = 0,
            include_research_context: bool = False,
            **_kwargs: Any,
        ) -> EnrichmentCallResult:
            nonlocal step1b_calls
            step1b_calls += 1
            if include_research_context:
                raise LLMContextLengthError(
                    "prompt exceeds context window",
                    actual_prompt_tokens=9600,
                    context_limit_tokens=8192,
                )
            assert "UniqueExtractedBodyToken" in messages[1]["content"]
            return _make_call_result(
                EnrichmentOutput(
                    tldr="Recovered without research excerpts.",
                    takeaways=["Kept extracted body via Step 1b.", "Dropped research cleanly."],
                    depth_type="deep-dive",
                    relevance_tier=4,
                    relevance_rationale="Strong technical depth.",
                    tags=["systems"],
                    research_context=None,
                )
            )

    outcome = await _exec_enrich(session_factory, _RecoverAtStep1bAdapter(), job, worker_id="w-ovf")
    assert outcome.metric_status == "ok"
    assert step1b_calls == 3  # Initial + Step 1 + Step 1b
    async with session_factory() as s:
        enr = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr.status == "completed"
        assert enr.research_context is None
        assert enr.prompt_truncated is True


# ---------------------------------------------------------------------------
# 1f-T11(a), (a'), (b), (c): Inheritance hydration, F-06 peer sync, D7 FTS, cluster rep
# ---------------------------------------------------------------------------


async def test_1f_t11a_inherited_hydration_peer_sync_and_fts_preservation(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T11(a, a', b, c): Inherited hydration, F-06 peer sync, D7 FTS, cluster rep tiebreaker."""
    client: httpx.AsyncClient = api_env["client"]
    headers = _auth_headers(api_env["token"])

    async with session_factory() as s:
        feed_a = await _create_feed(
            s,
            title="Primary Feed",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
        )
        feed_b = await _create_feed(
            s,
            title="Mirror Feed",
            research_policy={"enabled": False, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
        )
        now_c = datetime.now(UTC)
        cluster = Cluster(
            id=uuid.uuid4(),
            title="Shared Story Cluster",
            item_count=2,
            max_relevance_tier=4,
            first_seen_at=now_c,
            last_seen_at=now_c,
        )
        s.add(cluster)
        await s.flush()

        item_a = make_test_item(
            feed_a.id,
            guid="primary-a",
            url="https://blog.example.com/story-a",
            title="Primary Coverage of Quantum Kernel",
            extracted_text=(
                "Primary article linking to https://docs.example.org/spec-v1 for details. " * 10
            ),
        )
        item_a.cluster_id = cluster.id
        item_a.extracted_links = [
            {
                "url": "https://docs.example.org/spec-v1",
                "anchor_text": "Official Spec",
                "context_snippet": "See the official specification.",
            }
        ]
        item_b = make_test_item(
            feed_b.id,
            guid="dup-b",
            url="https://mirror.example.com/story-b",
            title="Mirror Coverage of Quantum Kernel",
            extracted_text="Mirror article covering the same launch.",
        )
        item_b.cluster_id = cluster.id
        s.add_all([item_a, item_b])
        await s.flush()

        cluster.representative_item_id = item_a.id
        await _insert_research_source(
            s,
            item_id=item_a.id,
            url="https://docs.example.org/spec-v1",
            source_type="html",
            title="ZephyrSpecV1 Monograph",
            excerpt="ZephyrSpecV1 defines deterministic memory ordering.",
        )
        # Primary A completed enrichment with research_context; duplicate B inherited from A
        enr_a = ItemEnrichment(
            id=uuid.uuid4(),
            item_id=item_a.id,
            is_current=True,
            status="completed",
            tldr="Primary TL;DR",
            takeaways=["Takeaway 1"],
            depth_type="deep-dive",
            relevance_tier=4,
            relevance_rationale="Strong match",
            research_context="QuantumSynthesisToken confirms 3x throughput improvement.",
            model_name="test-model",
        )
        enr_b = ItemEnrichment(
            id=uuid.uuid4(),
            item_id=item_b.id,
            is_current=True,
            status="inherited",
            inherited_from_item_id=item_a.id,
            tldr="Primary TL;DR",
            takeaways=["Takeaway 1"],
            depth_type="deep-dive",
            relevance_tier=4,
            relevance_rationale="Strong match",
            research_context="QuantumSynthesisToken confirms 3x throughput improvement.",
            model_name="test-model",
        )
        s.add_all([enr_a, enr_b])
        await sync_log.record(
            s,
            [
                SyncEvent("cluster", cluster.id, "upsert"),
                SyncEvent("item", item_a.id, "upsert"),
                SyncEvent("item", item_b.id, "upsert"),
            ],
        )
        await s.commit()
        aid, bid, cid = item_a.id, item_b.id, cluster.id
        feed_a_url = feed_a.feed_url

    # Reindex all items -> verifies research_context + source titles on BOTH A and B (1f-T11b)
    reindexed = await reindex_all_items(session_factory)
    assert reindexed == 2

    # 1f-T11(a): Inherited B hydrates A's research_sources across all endpoints without duplication
    boot = await client.get("/api/v1/sync/bootstrap", headers=headers)
    assert boot.status_code == 200
    boot_data = boot.json()
    epoch = boot_data["instance_epoch"]
    watermark = boot_data["watermark"]
    items_by_id = {it["id"]: it for it in boot_data["items"]}
    assert len(items_by_id[str(aid)]["research_sources"]) == 1
    assert len(items_by_id[str(bid)]["research_sources"]) == 1
    assert items_by_id[str(bid)]["research_sources"][0]["title"] == "ZephyrSpecV1 Monograph"
    # Verify extracted_excerpt is NEVER exposed in SyncItemDTO
    assert "extracted_excerpt" not in items_by_id[str(bid)]["research_sources"][0]

    # Search by research_context term AND by research_sources.title term finds BOTH A and B!
    search_ctx = await client.get("/api/v1/search?q=QuantumSynthesisToken", headers=headers)
    assert search_ctx.status_code == 200
    found_ids = {r["item"]["id"] for r in search_ctx.json()["results"]}
    assert {str(aid), str(bid)} == found_ids
    for res in search_ctx.json()["results"]:
        assert len(res["item"]["research_sources"]) == 1
        assert "extracted_excerpt" not in res["item"]["research_sources"][0]

    search_src_title = await client.get("/api/v1/search?q=ZephyrSpecV1", headers=headers)
    assert search_src_title.status_code == 200
    assert {r["item"]["id"] for r in search_src_title.json()["results"]} == {str(aid), str(bid)}

    # Cluster detail hydrates research_sources onto both members
    cl_resp = await client.get(f"/api/v1/clusters/{cid}", headers=headers)
    assert cl_resp.status_code == 200
    cl_items = {it["id"]: it for it in cl_resp.json()["items"]}
    assert len(cl_items[str(bid)]["research_sources"]) == 1

    # GET /items/{B}/research-sources reports inherited_from_item_id = A and excerpt_chars
    rs_resp = await client.get(f"/api/v1/items/{bid}/research-sources", headers=headers)
    assert rs_resp.status_code == 200
    rs_body = rs_resp.json()
    assert rs_body["inherited_from_item_id"] == str(aid)
    assert len(rs_body["sources"]) == 1
    assert rs_body["sources"][0]["excerpt_chars"] > 0
    assert "extracted_excerpt" not in rs_body["sources"][0]

    # Verify zero duplicate rows were stored in DB for B
    async with session_factory() as s:
        b_own_count = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(ResearchSource)
                .where(ResearchSource.item_id == bid)
            )
        ).scalar_one()
        assert b_own_count == 0

    # 1f-T11(a'): Re-researching A without enrich_item emits peer B upsert + updates B FTS!
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="mini_research",
            dedupe_key=f"item:{aid}",
            feed_id=feed_a.id,
            item_id=aid,
            priority=10,
            payload={"trigger_reason": "user_request", "force_refetch": True},
        )
        await s.commit()

    def _updated_spec_fetch(url: str, _hdrs: dict[str, str]) -> FetchResult:
        html = (
            "<html><head><title>ZephyrSpecV2 Updated Monograph</title></head>"
            "<body><article><h1>ZephyrSpecV2 Updated Monograph</h1>"
            "<p>" + ("Detailed second revision specification content. " * 25) + "</p>"
            "</article></body></html>"
        ).encode()
        return FetchResult(200, url, None, {"content-type": "text/html"}, html, "text/html")

    async with session_factory() as s:
        mr_job = await claim_next_job(
            s, worker_id="w-f06", job_types=["mini_research"], lease_seconds=60
        )
        assert mr_job is not None
        await s.commit()

    mr_outcome = await run_mini_research(
        session_factory,
        StubSafeHttpClient(_updated_spec_fetch),
        DomainRateLimiter(min_interval_seconds=0.0),
        job=mr_job,
        worker_id="w-f06",
        claimed_attempt=mr_job.attempts,
        queue_wait_ms=0,
    )
    assert mr_outcome.metric_status == "ok"

    # Pull from previous watermark (before enrich_item) -> B MUST have updated source title!
    pull = await client.get(
        f"/api/v1/sync/pull?since_seq={watermark}&epoch={epoch}",
        headers=headers,
    )
    assert pull.status_code == 200
    changes_by_item = {
        c["entity_id"]: c["data"] for c in pull.json()["changes"] if c["entity_type"] == "item"
    }
    assert str(aid) in changes_by_item
    assert str(bid) in changes_by_item
    assert (
        changes_by_item[str(bid)]["research_sources"][0]["title"]
        == "ZephyrSpecV2 Updated Monograph"
    )

    # B's search_vector updated with ZephyrSpecV2 while preserving QuantumSynthesisToken!
    s_v2 = await client.get("/api/v1/search?q=ZephyrSpecV2", headers=headers)
    assert {r["item"]["id"] for r in s_v2.json()["results"]} == {str(aid), str(bid)}
    s_ctx_after = await client.get("/api/v1/search?q=QuantumSynthesisToken", headers=headers)
    assert {r["item"]["id"] for r in s_ctx_after.json()["results"]} == {str(aid), str(bid)}

    # 1f-T11(b): poll_feed and extract_content ALSO preserve research FTS terms!
    rss_xml = make_rss_xml(
        title="Primary Feed",
        entries=[
            {
                "guid": "primary-a",
                "link": "https://blog.example.com/story-a",
                "title": "Primary Coverage of Quantum Kernel (Updated)",
                "summary": "Updated feed summary text.",
            }
        ],
    )
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="poll_feed",
            dedupe_key=f"feed:{feed_a.id}",
            feed_id=feed_a.id,
            priority=50,
            payload={},
        )
        await s.commit()

    async with session_factory() as s:
        poll_job = await claim_next_job(
            s, worker_id="w-fts", job_types=["poll_feed"], lease_seconds=60
        )
        assert poll_job is not None
        await s.commit()

    await run_poll_feed(
        session_factory,
        StubSafeHttpClient(
            lambda u, _h: FetchResult(
                200,
                feed_a_url,
                None,
                {"content-type": "application/rss+xml"},
                rss_xml,
                "application/rss+xml",
            )
        ),
        feed_id=feed_a.id,
    )
    # After poll_feed update, search still matches BOTH research_context and research_sources.title
    s_after_poll_1 = await client.get("/api/v1/search?q=QuantumSynthesisToken", headers=headers)
    assert str(aid) in {r["item"]["id"] for r in s_after_poll_1.json()["results"]}
    s_after_poll_2 = await client.get("/api/v1/search?q=ZephyrSpecV2", headers=headers)
    assert str(aid) in {r["item"]["id"] for r in s_after_poll_2.json()["results"]}

    # Run extract_content on item A and verify FTS preserves research_context & source titles
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="extract_content",
            dedupe_key=f"item:{aid}",
            feed_id=feed_a.id,
            item_id=aid,
            priority=50,
            payload={},
        )
        await s.commit()
    async with session_factory() as s:
        ext_job = await claim_next_job(
            s, worker_id="w-fts", job_types=["extract_content"], lease_seconds=60
        )
        assert ext_job is not None
        await s.commit()

    article_html = (
        "<html><body><article><h1>Primary Coverage of Quantum Kernel</h1>"
        "<p>" + ("Freshly re-extracted article body paragraph. " * 25) + "</p>"
        "</article></body></html>"
    ).encode()
    await run_extract_content(
        session_factory,
        StubSafeHttpClient(
            lambda u, _h: FetchResult(
                200, u, None, {"content-type": "text/html"}, article_html, "text/html"
            )
        ),
        DomainRateLimiter(min_interval_seconds=0.0),
        item_id=aid,
    )
    s_after_ext_1 = await client.get("/api/v1/search?q=QuantumSynthesisToken", headers=headers)
    assert str(aid) in {r["item"]["id"] for r in s_after_ext_1.json()["results"]}
    s_after_ext_2 = await client.get("/api/v1/search?q=ZephyrSpecV2", headers=headers)
    assert str(aid) in {r["item"]["id"] for r in s_after_ext_2.json()["results"]}

    # 1f-T11(c) DB: recompute_cluster_metadata prefers has_research_context=True among equal peers
    async with session_factory() as s:
        # Promote B to completed WITH research_context, clear A's -> B becomes representative
        enr_a_row = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == aid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        enr_b_row = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == bid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        enr_a_row.research_context = None
        enr_b_row.status = "completed"
        enr_b_row.inherited_from_item_id = None
        enr_b_row.research_context = "B has primary synthesis."
        ev = await recompute_cluster_metadata(s, cid, datetime.now(UTC))
        events = [SyncEvent("item", aid, "upsert"), SyncEvent("item", bid, "upsert")]
        if ev is not None:
            events.append(ev)
        await sync_log.record(s, events)
        await s.commit()

        cl_reloaded = await s.get(Cluster, cid)
        assert cl_reloaded is not None
        assert cl_reloaded.representative_item_id == bid


# ---------------------------------------------------------------------------
# 1f-T11(d) & (e): F-05 Policy-Safe Inheritance & Active mini_research Deferral
# ---------------------------------------------------------------------------


async def test_1f_t11d_opted_in_duplicate_skips_unresearched_primary_inheritance(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T11(d) / F-05: Opt-in duplicate B skips unresearched primary A inheritance."""
    async with session_factory() as s:
        feed_a = await _create_feed(
            s,
            title="Plain Feed",
            research_policy={"enabled": False, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
        )
        feed_b = await _create_feed(
            s,
            title="PDF Opt-In Feed",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
        )
        now_d = datetime.now(UTC)
        cluster = Cluster(
            id=uuid.uuid4(),
            title="Cluster F05-D",
            item_count=2,
            max_relevance_tier=4,
            first_seen_at=now_d,
            last_seen_at=now_d,
        )
        s.add(cluster)
        await s.flush()

        item_a = make_test_item(
            feed_a.id,
            guid="f05d-a",
            url="https://shared.example.com/f05d-story",
            title="Story A",
            extracted_text="Plain coverage of the paper. " * 15,
        )
        item_a.cluster_id = cluster.id
        item_a.cluster_match_reason = "exact_url"
        item_b = make_test_item(
            feed_b.id,
            guid="f05d-b",
            url="https://shared.example.com/f05d-story",
            title="Story B",
            extracted_text="Coverage linking to the paper. " * 15,
        )
        item_b.cluster_id = cluster.id
        item_b.cluster_match_reason = "exact_url"
        item_b.extracted_links = [
            {
                "url": "https://arxiv.org/pdf/2601.50505.pdf",
                "anchor_text": "Download PDF",
                "context_snippet": "Full paper PDF.",
            }
        ]
        s.add_all([item_a, item_b])
        await s.flush()
        cluster.representative_item_id = item_a.id
        # Primary A completed WITHOUT any research_sources or research_context
        s.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=item_a.id,
                is_current=True,
                status="completed",
                tldr="Unresearched primary summary",
                takeaways=["Point A"],
                depth_type="news-brief",
                relevance_tier=3,
                relevance_rationale="Moderate",
                research_context=None,
                model_name="test-model",
            )
        )
        await sync_log.record(
            s,
            [
                SyncEvent("cluster", cluster.id, "upsert"),
                SyncEvent("item", item_a.id, "upsert"),
                SyncEvent("item", item_b.id, "upsert"),
            ],
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_b.id}",
            feed_id=feed_b.id,
            item_id=item_b.id,
            priority=50,
            payload={},
        )
        await s.commit()
        bid = item_b.id

    llm_calls = 0

    class _CountingAdapter(FakeLLMAdapter):
        async def enrich(
            self,
            messages: list[dict[str, str]],
            *,
            model: str | None = None,
            estimated_prompt_tokens: int = 0,
            estimated_system_tokens: int = 0,
            include_research_context: bool = False,
            **_kwargs: Any,
        ) -> EnrichmentCallResult:
            nonlocal llm_calls
            llm_calls += 1
            return _make_call_result(
                EnrichmentOutput(
                    tldr="B ran its own enrichment.",
                    takeaways=["Own point 1.", "Own point 2."],
                    depth_type="paper-report",
                    relevance_tier=4,
                    relevance_rationale="Strong",
                    tags=["ml"],
                    research_context=None,
                )
            )

    async with session_factory() as s:
        job = await claim_next_job(
            s, worker_id="w-f05d", job_types=["enrich_item"], lease_seconds=60
        )
        assert job is not None
        await s.commit()

    outcome = await _exec_enrich(session_factory, _CountingAdapter(), job, worker_id="w-f05d")
    assert outcome.metric_status == "ok"
    assert llm_calls == 1
    async with session_factory() as s:
        enr_b = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == bid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr_b.status == "completed"
        assert enr_b.inherited_from_item_id is None


async def test_1f_t11e_duplicate_defers_while_primary_mini_research_running_then_inherits(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T11(e) / F-05: Duplicate B defers while A runs mini_research, then inherits (1 LLM)."""
    async with session_factory() as s:
        feed_a = await _create_feed(
            s,
            title="Clustered Research Feed A",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
        )
        feed_b = await _create_feed(
            s,
            title="Clustered Research Feed B",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
        )
        now_e = datetime.now(UTC)
        cluster = Cluster(
            id=uuid.uuid4(),
            title="Cluster F05-E",
            item_count=2,
            first_seen_at=now_e,
            last_seen_at=now_e,
        )
        s.add(cluster)
        await s.flush()

        item_a = make_test_item(
            feed_a.id,
            guid="f05e-a",
            url="https://shared.example.com/f05e-story",
            title="Primary Story A",
            extracted_text="Primary article text. " * 20,
        )
        item_a.fetched_at = now_e - timedelta(minutes=5)
        item_a.cluster_id = cluster.id
        item_a.cluster_match_reason = "exact_url"
        item_a.extracted_links = [
            {
                "url": "https://docs.example.org/f05e-paper",
                "anchor_text": "Paper HTML",
                "context_snippet": "Read the paper.",
            }
        ]
        item_b = make_test_item(
            feed_b.id,
            guid="f05e-b",
            url="https://shared.example.com/f05e-story",
            title="Duplicate Story B",
            extracted_text="Primary article text. " * 20,
        )
        item_b.fetched_at = now_e
        item_b.cluster_id = cluster.id
        item_b.cluster_match_reason = "exact_url"
        s.add_all([item_a, item_b])
        await s.flush()
        cluster.representative_item_id = item_a.id
        await sync_log.record(
            s,
            [
                SyncEvent("cluster", cluster.id, "upsert"),
                SyncEvent("item", item_a.id, "upsert"),
                SyncEvent("item", item_b.id, "upsert"),
            ],
        )
        # Enqueue A's mini_research AND B's enrich_item
        await enqueue_job(
            s,
            job_type="mini_research",
            dedupe_key=f"item:{item_a.id}",
            feed_id=feed_a.id,
            item_id=item_a.id,
            priority=50,
            payload={"trigger_reason": "feed_policy"},
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_b.id}",
            feed_id=feed_b.id,
            item_id=item_b.id,
            priority=50,
            payload={},
        )
        await s.commit()
        aid, bid = item_a.id, item_b.id

    # 1. Claim A's mini_research (now status='running')
    async with session_factory() as s:
        a_mr_job = await claim_next_job(
            s, worker_id="w-a", job_types=["mini_research"], lease_seconds=60
        )
        b_enr_job = await claim_next_job(
            s, worker_id="w-b", job_types=["enrich_item"], lease_seconds=60
        )
        assert a_mr_job is not None and b_enr_job is not None
        await s.commit()

    llm_calls = 0

    class _SingleCallAdapter(FakeLLMAdapter):
        async def enrich(
            self,
            messages: list[dict[str, str]],
            *,
            model: str | None = None,
            estimated_prompt_tokens: int = 0,
            estimated_system_tokens: int = 0,
            include_research_context: bool = False,
            **_kwargs: Any,
        ) -> EnrichmentCallResult:
            nonlocal llm_calls
            llm_calls += 1
            return _make_call_result(
                EnrichmentOutput(
                    tldr="Researched primary summary",
                    takeaways=["Key finding 1.", "Key finding 2."],
                    depth_type="paper-report",
                    relevance_tier=5,
                    relevance_rationale="Primary source verified",
                    tags=["research"],
                    research_context="Paper confirms 4x speedup.",
                )
            )

    adapter = _SingleCallAdapter()

    # 2. Run B's enrich_item while A's mini_research is running -> MUST defer (0 LLM calls)
    b_out1 = await _exec_enrich(session_factory, adapter, b_enr_job, worker_id="w-b")
    assert b_out1.metric_status == "deferred"
    assert llm_calls == 0

    # 3. Complete A's mini_research -> chains A's enrich_item
    def _paper_fetch(url: str, _hdrs: dict[str, str]) -> FetchResult:
        html = (
            "<html><head><title>F05E Primary Paper</title></head>"
            "<body><article><h1>F05E Primary Paper</h1>"
            "<p>" + ("Detailed empirical results showing 4x speedup. " * 25) + "</p>"
            "</article></body></html>"
        ).encode()
        return FetchResult(200, url, None, {"content-type": "text/html"}, html, "text/html")

    a_mr_out = await run_mini_research(
        session_factory,
        StubSafeHttpClient(_paper_fetch),
        DomainRateLimiter(min_interval_seconds=0.0),
        job=a_mr_job,
        worker_id="w-a",
        claimed_attempt=a_mr_job.attempts,
        queue_wait_ms=0,
    )
    assert a_mr_out.metric_status == "ok"

    # 4. Run A's chained enrich_item (1 LLM call)
    async with session_factory() as s:
        a_enr_job = (
            await s.execute(
                sa.select(Job).where(
                    Job.item_id == aid, Job.job_type == "enrich_item", Job.status == "queued"
                )
            )
        ).scalar_one()
        # Claim A's enrich_item (force run_after of B to future or claim A specifically)
        await s.execute(
            sa.update(Job)
            .where(Job.id == a_enr_job.id)
            .values(status="running", locked_by="w-a", attempts=1)
        )
        await s.commit()
        a_enr_job_row = await s.get(Job, a_enr_job.id)
        assert a_enr_job_row is not None

    a_enr_out = await _exec_enrich(session_factory, adapter, a_enr_job_row, worker_id="w-a")
    assert a_enr_out.metric_status == "ok"
    assert llm_calls == 1

    # 5. Run B's deferred enrich_item -> inherits A's researched enrichment (0 extra LLM calls)
    async with session_factory() as s:
        await s.execute(
            sa.update(Job).where(Job.id == b_enr_job.id).values(run_after=sa.func.now())
        )
        await s.commit()
    async with session_factory() as s:
        b_job2 = await claim_next_job(
            s, worker_id="w-b2", job_types=["enrich_item"], lease_seconds=60
        )
        assert b_job2 is not None and b_job2.item_id == bid
        await s.commit()

    b_out2 = await _exec_enrich(session_factory, adapter, b_job2, worker_id="w-b2")
    assert b_out2.inherited is True
    assert llm_calls == 1  # Total 1 LLM call across both A and B!

    async with session_factory() as s:
        enr_b = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == bid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr_b.status == "inherited"
        assert enr_b.inherited_from_item_id == aid
        assert enr_b.research_context == "Paper confirms 4x speedup."


# ---------------------------------------------------------------------------
# 1f-T12: Sync Surface & REST API Contracts
# ---------------------------------------------------------------------------


async def test_1f_t12_api_contracts_settings_bounds_and_sync_guard(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T12: POST /research, GET /research-sources, PATCH /settings & /feeds, SyncLog guard."""
    client: httpx.AsyncClient = api_env["client"]
    headers = _auth_headers(api_env["token"])

    async with session_factory() as s:
        feed = await _create_feed(s, title="API Contract Feed")
        item = make_test_item(
            feed.id,
            guid="api-t12",
            url="https://blog.example.com/api-t12",
            title="API Contract Item",
        )
        s.add(item)
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await s.commit()
        feed_id, item_id = feed.id, item.id

    # 1. SyncLogWriter guard rejects ResearchSource mutation without parent item upsert
    async with session_factory() as s:
        s.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=item_id,
                source_url="https://example.org/unguarded",
                canonical_source_url="https://example.org/unguarded",
                source_type="html",
                title="Unguarded",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
        )
        with pytest.raises(MissingSyncEventError):
            await s.commit()
        await s.rollback()

    # 2. POST /api/v1/items/{unknown}/research -> 404
    r404 = await client.post(f"/api/v1/items/{uuid.uuid4()}/research", json={}, headers=headers)
    assert r404.status_code == 404

    # 3. POST /api/v1/items/{id}/research -> 202 queued, and rerun_marked when running
    r202 = await client.post(
        f"/api/v1/items/{item_id}/research",
        json={"force_refetch": True, "include_pdfs": True},
        headers=headers,
    )
    assert r202.status_code == 202
    b202 = r202.json()
    assert b202["item_id"] == str(item_id)
    assert b202["status"] == "queued"
    assert b202["force_refetch"] is True
    assert isinstance(b202["job_id"], int)

    # Mark the job running, then POST again -> 202 rerun_marked
    async with session_factory() as s:
        await s.execute(
            sa.update(Job)
            .where(Job.id == b202["job_id"])
            .values(status="running", locked_by="w-test")
        )
        await s.commit()

    r202_rerun = await client.post(
        f"/api/v1/items/{item_id}/research",
        json={"force_refetch": True, "include_pdfs": False},
        headers=headers,
    )
    assert r202_rerun.status_code == 202
    assert r202_rerun.json()["status"] == "rerun_marked"

    # 4. GET /api/v1/items/{unknown}/research-sources -> 404; valid item -> 200
    assert (
        await client.get(f"/api/v1/items/{uuid.uuid4()}/research-sources", headers=headers)
    ).status_code == 404
    r_empty = await client.get(f"/api/v1/items/{item_id}/research-sources", headers=headers)
    assert r_empty.status_code == 200
    assert r_empty.json() == {
        "item_id": str(item_id),
        "inherited_from_item_id": None,
        "sources": [],
    }

    # 5. PATCH /api/v1/settings: disable research_enabled -> POST /research returns 409
    r_disable = await client.patch(
        "/api/v1/settings",
        json={"research_enabled": False},
        headers=headers,
    )
    assert r_disable.status_code == 200
    assert r_disable.json()["research_enabled"] is False

    r409 = await client.post(f"/api/v1/items/{item_id}/research", json={}, headers=headers)
    assert r409.status_code == 409
    assert "disabled" in r409.json()["detail"].lower()

    # Valid bounds update for all 8 research_* settings + sync_changes verification
    r_ok_set = await client.patch(
        "/api/v1/settings",
        json={
            "research_enabled": True,
            "research_auto_heuristic_enabled": True,
            "research_max_sources_per_item": 4,
            "research_max_pdf_mb": 30,
            "research_max_html_mb": 10,
            "research_max_pdf_pages": 80,
            "research_max_hops_cap": 2,
            "research_timeout_seconds": 60,
        },
        headers=headers,
    )
    assert r_ok_set.status_code == 200
    s_json = r_ok_set.json()
    assert s_json["research_auto_heuristic_enabled"] is True
    assert s_json["research_max_sources_per_item"] == 4
    assert s_json["research_max_pdf_mb"] == 30
    assert s_json["research_max_html_mb"] == 10
    assert s_json["research_max_pdf_pages"] == 80
    assert s_json["research_max_hops_cap"] == 2
    assert s_json["research_timeout_seconds"] == 60

    # SyncAppSettingsDTO in bootstrap reflects updated 8 columns
    boot_after = await client.get("/api/v1/sync/bootstrap", headers=headers)
    assert boot_after.status_code == 200
    assert boot_after.json()["app_settings"]["research_max_pdf_pages"] == 80

    # Out-of-range settings rejected with 422
    bad_settings_payloads = [
        {"research_max_sources_per_item": 0},
        {"research_max_sources_per_item": 6},
        {"research_max_pdf_mb": 0},
        {"research_max_pdf_mb": 51},
        {"research_max_html_mb": 0},
        {"research_max_html_mb": 21},
        {"research_max_pdf_pages": 4},
        {"research_max_pdf_pages": 201},
        {"research_max_hops_cap": 0},
        {"research_max_hops_cap": 3},
        {"research_timeout_seconds": 4},
        {"research_timeout_seconds": 121},
    ]
    for bad in bad_settings_payloads:
        r_bad = await client.patch("/api/v1/settings", json=bad, headers=headers)
        assert r_bad.status_code == 422, f"Expected 422 for {bad}, got {r_bad.status_code}"

    # 6. PATCH /api/v1/feeds/{id} validates research_policy
    r_feed_ok = await client.patch(
        f"/api/v1/feeds/{feed_id}",
        json={
            "research_policy": {
                "enabled": True,
                "fetch_pdfs": True,
                "guidance": "Prefer official arXiv PDFs.",
                "max_hops": 2,
            }
        },
        headers=headers,
    )
    assert r_feed_ok.status_code == 200
    assert r_feed_ok.json()["research_policy"]["max_hops"] == 2

    r_feed_bad_hops = await client.patch(
        f"/api/v1/feeds/{feed_id}",
        json={
            "research_policy": {"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 3}
        },
        headers=headers,
    )
    assert r_feed_bad_hops.status_code == 422

    r_feed_bad_guidance = await client.patch(
        f"/api/v1/feeds/{feed_id}",
        json={
            "research_policy": {
                "enabled": True,
                "fetch_pdfs": False,
                "guidance": "x" * 1001,
                "max_hops": 1,
            }
        },
        headers=headers,
    )
    assert r_feed_bad_guidance.status_code == 422

    # Confirm app_settings upsert was emitted in sync_changes
    async with session_factory() as s:
        as_events = (
            (await s.execute(sa.select(SyncChange).where(SyncChange.entity_type == "app_settings")))
            .scalars()
            .all()
        )
        assert len(as_events) >= 2
