"""Real-PG integration tests for 1g enrichment integration & 1f trial hardening.

Covers 1g-T06, 1g-T17 (DB/log), 1g-T18, and 1g-T19 (backend).
"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss.api.app import create_app
from smartrss.config import Settings
from smartrss.db.models import (
    Cluster,
    Device,
    Feed,
    FeedbackEvent,
    Item,
    ItemEnrichment,
    Job,
    PromptConfig,
    ResearchSource,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.jobs.queue import (
    claim_next_job,
    enqueue_job,
    enqueue_or_merge_research_job,
)
from smartrss.llm.adapter import EnrichmentCallResult, LLMCallMetrics
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_SYSTEM_REVISION,
    compute_feed_instructions_hash,
    ensure_default_prompts,
)
from smartrss.llm.schema import EnrichmentOutput, NormalizedTag
from smartrss.security.auth import generate_bearer_token, hash_secret
from smartrss.security.safe_http import DomainRateLimiter, SafeHttpClient, SSRFPolicy
from smartrss.worker.stages.enrich_item import run_enrich_item
from smartrss.worker.stages.mini_research import run_mini_research

pytestmark = pytest.mark.integration


class _RecordingFakeLLMAdapter:
    """Deterministic fake LLMAdapter recording exact messages sent by enrich_item."""

    def __init__(
        self,
        *,
        tier: int = 4,
        research_context: str | None = "Synthesized primary findings.",
        on_call: Any = None,
    ) -> None:
        self.effective_num_ctx = 8192
        self.calls: list[list[dict[str, str]]] = []
        self._tier = tier
        self._research_context = research_context
        self._on_call = on_call

    async def enrich(
        self,
        messages: list[dict[str, str]],
        *,
        model: str,
        estimated_prompt_tokens: int = 0,
        estimated_system_tokens: int = 0,
        include_research_context: bool = False,
        **_kwargs: Any,
    ) -> EnrichmentCallResult:
        self.calls.append(messages)
        if self._on_call is not None:
            await self._on_call(len(self.calls))
        return EnrichmentCallResult(
            output=EnrichmentOutput(
                tldr="Technical summary of systems findings.",
                takeaways=["Key finding 1", "Key finding 2"],
                tags=["distributed-systems"],
                depth_type="deep-dive",
                relevance_tier=self._tier,
                relevance_rationale="Aligned with feed instructions and calibration.",
                research_context=self._research_context if include_research_context else None,
            ),
            tags=[NormalizedTag(slug="distributed-systems", display_name="Distributed Systems")],
            metrics=LLMCallMetrics(
                model_name=model,
                prompt_eval_ms=10,
                generation_ms=20,
                total_latency_ms=30,
                prompt_tokens=estimated_prompt_tokens or 200,
                completion_tokens=60,
                parse_retries=0,
            ),
        )


async def _seed_prompts(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as s:
        await ensure_default_prompts(s)
        await s.commit()


def _make_client(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    token: str,
) -> AsyncClient:
    settings = Settings(
        database_url="postgresql+psycopg://smartrss:dev-test-only@127.0.0.1:5433/smartrss_test",
        allowed_hosts="testserver,localhost",
        cors_allow_origins="http://localhost:5173",
    )

    async def _fake_resolver(_h: str, _p: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    app = create_app(
        settings=settings,
        engine=db_engine,
        session_factory=session_factory,
        ssrf_policy=SSRFPolicy(resolver=_fake_resolver),
    )
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}", "Host": "testserver"},
    )


async def test_1g_t06_enrichment_notes_calibration_provenance_c1_rerun_and_q2_inheritance(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T06: Notes + calibration provenance (GD-07), C1 mid-flight rerun, Q-2 inheritance &
    refresh
    guard."""
    await _seed_prompts(session_factory)
    now = datetime.now(UTC)
    feed_a = uuid.uuid4()
    feed_b = uuid.uuid4()
    cluster_id = uuid.uuid4()
    rated_item = uuid.uuid4()
    primary_item = uuid.uuid4()
    dup_item = uuid.uuid4()
    shared_url = "https://shared.example.org/storage-engine-deep-dive"

    async with session_factory() as s:
        s.add_all(
            [
                Feed(
                    id=feed_a,
                    feed_url="https://feeda.example.org/rss",
                    title="Feed A",
                    curation_instructions="Focus on storage engines.",
                ),
                Feed(
                    id=feed_b,
                    feed_url="https://feedb.example.org/rss",
                    title="Feed B",
                    curation_instructions="Focus on frontend frameworks.",
                ),
            ]
        )
        await s.flush()
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="feed",
                target_id=feed_a,
                feedback_type="feed_instruction",
                reason_text="Boost WAL and compaction benchmarks",
                effective_ts=now,
                created_at=now,
            )
        )
        s.add_all(
            [
                Item(
                    id=rated_item,
                    feed_id=feed_a,
                    guid="rated-1",
                    raw_url="https://feeda.example.org/rated",
                    canonical_url="https://feeda.example.org/rated",
                    title="Prior Rated Storage Post",
                    raw_summary="Summary.",
                    extraction_status="ok",
                    state="read",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                ),
                Item(
                    id=primary_item,
                    feed_id=feed_a,
                    guid="prim-1",
                    raw_url=shared_url,
                    canonical_url=shared_url,
                    title="LSM Tree Compaction Analysis",
                    raw_summary="LSM summary.",
                    extracted_text="Deep dive into leveled LSM compaction write amplification.",
                    extraction_status="ok",
                    state="unread",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                ),
                Item(
                    id=dup_item,
                    feed_id=feed_b,
                    guid="dup-1",
                    raw_url=shared_url,
                    canonical_url=shared_url,
                    title="LSM Tree Compaction Analysis",
                    raw_summary="LSM summary.",
                    extracted_text="Deep dive into leveled LSM compaction write amplification.",
                    extraction_status="ok",
                    state="unread",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                ),
            ]
        )
        await s.flush()
        s.add(
            Cluster(
                id=cluster_id,
                representative_item_id=primary_item,
                title="LSM Tree Compaction Analysis",
                item_count=2,
                first_seen_at=now,
                last_seen_at=now,
            )
        )
        await s.flush()
        for iid in (primary_item, dup_item):
            it = await s.get(Item, iid)
            assert it is not None
            it.cluster_id = cluster_id

        # Add a thumbs_up vote on rated_item so calibration selects it for primary_item
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="item",
                target_id=rated_item,
                feedback_type="thumbs_up",
                reason_text="Excellent compaction math",
                payload={"relevance_tier": 2},
                effective_ts=now,
                created_at=now,
            )
        )
        await s.flush()
        await sync_log.record(
            s,
            [
                SyncEvent("feed", feed_a, "upsert"),
                SyncEvent("feed", feed_b, "upsert"),
                SyncEvent("cluster", cluster_id, "upsert"),
                SyncEvent("item", rated_item, "upsert"),
                SyncEvent("item", primary_item, "upsert"),
                SyncEvent("item", dup_item, "upsert"),
            ],
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{primary_item}",
            feed_id=feed_a,
            item_id=primary_item,
            priority=50,
        )
        await s.commit()

    # Mid-flight hook: add a second feed note while primary_item's LLM call is in flight -> C1
    # rerun!
    async def _add_note_midflight(call_num: int) -> None:
        if call_num != 1:
            return
        async with session_factory() as s_mid:
            s_mid.add(
                FeedbackEvent(
                    id=uuid.uuid4(),
                    target_type="feed",
                    target_id=feed_a,
                    feedback_type="feed_instruction",
                    reason_text="Added mid-flight note",
                    effective_ts=datetime.now(UTC),
                    created_at=datetime.now(UTC),
                )
            )
            await s_mid.flush()
            await sync_log.record(s_mid, [SyncEvent("feed", feed_a, "upsert")])
            await s_mid.commit()

    fake_llm = _RecordingFakeLLMAdapter(on_call=_add_note_midflight)
    async with session_factory() as s:
        job1 = await claim_next_job(s, worker_id="w1", job_types=["enrich_item"])
        await s.commit()
    assert job1 is not None

    out1 = await run_enrich_item(
        session_factory,
        fake_llm,  # type: ignore[arg-type]
        job=job1,
        worker_id="w1",
        claimed_attempt=job1.attempts,
        queue_wait_ms=0,
        started_monotonic=0.0,
    )
    assert out1.metric_status == "ok"
    assert out1.rerun_enqueued is True  # C1 detected mid-flight note change!
    user_msg = fake_llm.calls[0][1]["content"]
    assert "Focus on storage engines." in user_msg
    assert "- Boost WAL and compaction benchmarks" in user_msg
    assert "Prior Rated Storage Post" in user_msg

    # Verify GD-07 provenance saved on primary ItemEnrichment
    async with session_factory() as s:
        prim_enr = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == primary_item,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one()
        expected_hash = compute_feed_instructions_hash(
            "Focus on storage engines.", ["Boost WAL and compaction benchmarks"]
        )
        assert prim_enr.feed_instructions_hash == expected_hash
        assert prim_enr.calibration_examples_hash is not None
        assert prim_enr.calibration_example_item_ids == [str(rated_item)]

        # Enqueue dup_item (Feed B has DIFFERENT curation_instructions -> Q-2 MUST NOT inherit!)
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{dup_item}",
            feed_id=feed_b,
            item_id=dup_item,
            priority=50,
        )
        await s.commit()

    async with session_factory() as s:
        # Claim dup_item specifically (primary_item also has its C1 rerun queued)
        job_dup = (
            await s.execute(sa.select(Job).where(Job.item_id == dup_item, Job.status == "queued"))
        ).scalar_one()
        job_dup.status = "running"
        job_dup.locked_by = "w2"
        job_dup.attempts = 1
        await s.commit()

    out_dup = await run_enrich_item(
        session_factory,
        fake_llm,  # type: ignore[arg-type]
        job=job_dup,
        worker_id="w2",
        claimed_attempt=1,
        queue_wait_ms=0,
        started_monotonic=0.0,
    )
    assert out_dup.inherited is False  # Q-2 skipped lazy inheritance due to differing instructions!
    assert len(fake_llm.calls) == 2

    # Now test Q-2 inherited-peer refresh guard:
    # Seed a peer already marked inherited from primary_item, then re-enrich primary_item after
    # primary_item's feed notes diverged -> peer MUST NOT be overwritten and gets an independent
    # job!
    peer_item = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Item(
                id=peer_item,
                feed_id=feed_b,
                guid="peer-1",
                raw_url=shared_url,
                canonical_url=shared_url,
                cluster_id=cluster_id,
                title="LSM Tree Compaction Analysis",
                raw_summary="LSM summary.",
                extraction_status="ok",
                state="unread",
                fetched_at=now,
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await s.flush()
        s.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=peer_item,
                is_current=True,
                status="inherited",
                inherited_from_item_id=primary_item,
                tldr="Old inherited TLDR",
                relevance_tier=3,
            )
        )
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", peer_item, "upsert")])
        await s.commit()

    # Run primary_item's queued C1 rerun job
    async with session_factory() as s:
        job_rerun = await claim_next_job(s, worker_id="w3", job_types=["enrich_item"])
        await s.commit()
    assert job_rerun is not None
    assert job_rerun.item_id == primary_item

    await run_enrich_item(
        session_factory,
        fake_llm,  # type: ignore[arg-type]
        job=job_rerun,
        worker_id="w3",
        claimed_attempt=job_rerun.attempts,
        queue_wait_ms=0,
        started_monotonic=0.0,
    )

    async with session_factory() as s:
        peer_enr = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == peer_item,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one()
        # Peer was NOT overwritten with Feed A's instructions; instead got an independent
        # priority-90 job!
        assert peer_enr.tldr == "Old inherited TLDR"
        peer_job = (
            await s.execute(
                sa.select(Job).where(
                    Job.item_id == peer_item,
                    Job.job_type == "enrich_item",
                    Job.status == "queued",
                )
            )
        ).scalar_one_or_none()
        assert peer_job is not None
        assert peer_job.priority == 90
        assert peer_job.payload.get("skip_inheritance") is True


async def test_1g_t17_tr02_non_clobbering_seed_and_tr03_research_context_omitted_log(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """1g-T17: ensure_default_prompts upgrades to 1g-v1 without clobbering user edits; TR-03 log
    emitted."""
    # Seed 1f-v1 default + user override without deleting migration-seeded 1d-v1 rows,
    # then run ensure_default_prompts -> user prompt stays active
    async with session_factory() as s:
        existing_max = (
            await s.scalar(
                sa.select(sa.func.coalesce(sa.func.max(PromptConfig.version), 0)).where(
                    PromptConfig.name == "enrichment_system"
                )
            )
            or 0
        )
        await s.execute(
            sa.update(PromptConfig)
            .where(PromptConfig.name == "enrichment_system")
            .values(is_active=False)
        )
        await s.flush()
        s.add(
            PromptConfig(
                id=uuid.uuid4(),
                name="enrichment_system",
                version=int(existing_max) + 1,
                origin="default",
                default_revision="1f-v1",
                template_text="Old default",
                is_active=False,
            )
        )
        s.add(
            PromptConfig(
                id=uuid.uuid4(),
                name="enrichment_system",
                version=int(existing_max) + 2,
                origin="user",
                default_revision=None,
                template_text=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
                is_active=True,
                notes="User custom prompt",
            )
        )
        await s.flush()
        inserted = await ensure_default_prompts(s)
        await s.commit()
    assert inserted >= 1

    async with session_factory() as s:
        active_sys = (
            await s.execute(
                sa.select(PromptConfig).where(
                    PromptConfig.name == "enrichment_system",
                    PromptConfig.is_active.is_(True),
                )
            )
        ).scalar_one()
        assert active_sys.origin == "user"  # User prompt NOT clobbered!
        shipped_1g = (
            await s.execute(
                sa.select(PromptConfig).where(
                    PromptConfig.name == "enrichment_system",
                    PromptConfig.default_revision == DEFAULT_SYSTEM_REVISION,
                )
            )
        ).scalar_one()
        assert shipped_1g.is_active is False

    # Now run enrich_item with an ok research_source where model returns research_context=None ->
    # TR-03 log
    now = datetime.now(UTC)
    fid = uuid.uuid4()
    iid = uuid.uuid4()
    async with session_factory() as s:
        s.add(Feed(id=fid, feed_url="https://tr03.example.org/rss", title="TR03 Feed"))
        s.add(
            Item(
                id=iid,
                feed_id=fid,
                guid="tr03-1",
                raw_url="https://tr03.example.org/post",
                canonical_url="https://tr03.example.org/post",
                title="TR03 Item",
                raw_summary="Summary.",
                extraction_status="ok",
                extracted_text="Article body.",
                state="unread",
                fetched_at=now,
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await s.flush()
        s.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                source_url="https://arxiv.org/pdf/2501.00001.pdf",
                canonical_source_url="https://arxiv.org/pdf/2501.00001.pdf",
                source_type="arxiv",
                title="Test Paper",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
                extracted_excerpt="Substantive paper excerpt here.",
                content_fetched_at=now,
                fetched_at=now,
            )
        )
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("feed", fid, "upsert"), SyncEvent("item", iid, "upsert")]
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{iid}",
            feed_id=fid,
            item_id=iid,
            priority=10,
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-tr03", job_types=["enrich_item"])
        await s.commit()
    assert job is not None

    caplog.set_level(logging.INFO)
    fake_null_rc = _RecordingFakeLLMAdapter(research_context=None)
    await run_enrich_item(
        session_factory,
        fake_null_rc,  # type: ignore[arg-type]
        job=job,
        worker_id="w-tr03",
        claimed_attempt=job.attempts,
        queue_wait_ms=0,
        started_monotonic=0.0,
    )
    assert any("enrich_research_context_omitted" in r.message for r in caplog.records)


async def test_1g_t18_tr04_dig_deeper_default_include_pdfs_without_mutating_feed(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T18 / TR-04 Option B: POST /items/{id}/research {} defaults include_pdfs=True; feed
    unchanged."""
    token = generate_bearer_token()
    fid = uuid.uuid4()
    iid = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as s:
        s.add(
            Device(
                id=uuid.uuid4(), name="tr04-dev", platform="ubuntu", token_hash=hash_secret(token)
            )
        )
        s.add(
            Feed(
                id=fid,
                feed_url="https://tr04.example.org/rss",
                title="TR04 Feed",
                research_policy={
                    "enabled": True,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                },
            )
        )
        s.add(
            Item(
                id=iid,
                feed_id=fid,
                guid="tr04-1",
                raw_url="https://tr04.example.org/post",
                canonical_url="https://tr04.example.org/post",
                title="Paper Link Post",
                raw_summary='<a href="https://arxiv.org/pdf/2501.99999.pdf">PDF Paper</a>',
                extraction_status="ok",
                state="unread",
                fetched_at=now,
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("feed", fid, "upsert"), SyncEvent("item", iid, "upsert")]
        )
        await s.commit()

    # 1. Automated feed_policy run respects feed.research_policy.fetch_pdfs=False ->
    # skipped_guardrail
    async with session_factory() as s:
        await enqueue_or_merge_research_job(
            s,
            item_id=iid,
            feed_id=fid,
            trigger_reason="feed_policy",
            include_pdfs_override=False,
        )
        await s.commit()

    async with session_factory() as s:
        auto_job = await claim_next_job(s, worker_id="w-auto", job_types=["mini_research"])
        await s.commit()
    assert auto_job is not None

    async def _fake_resolver(_h: str, _p: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b""))
    async with SafeHttpClient(
        policy=SSRFPolicy(resolver=_fake_resolver), transport=transport
    ) as hc:
        auto_out = await run_mini_research(
            session_factory,
            hc,
            DomainRateLimiter(min_interval_seconds=0.0),
            job=auto_job,
            worker_id="w-auto",
            claimed_attempt=auto_job.attempts,
            queue_wait_ms=0,
        )
    assert auto_out.sources_skipped == 1

    # 2. Explicit Dig Deeper POST /api/v1/items/{id}/research with empty body {} ->
    # include_pdfs_override=True
    async with _make_client(db_engine, session_factory, token) as client:
        r = await client.post(f"/api/v1/items/{iid}/research", json={})
        assert r.status_code == 202

    async with session_factory() as s:
        dig_job = (
            await s.execute(
                sa.select(Job).where(
                    Job.item_id == iid,
                    Job.job_type == "mini_research",
                    Job.status == "queued",
                )
            )
        ).scalar_one()
        assert dig_job.payload["trigger_reason"] == "user_request"
        assert dig_job.payload["include_pdfs_override"] is True
        # Feed's fetch_pdfs setting remains strictly False!
        feed_row = await s.get(Feed, fid)
        assert feed_row is not None
        assert feed_row.research_policy["fetch_pdfs"] is False


async def test_1g_t19_tr05_gd15_research_recent_read_item_and_force_enrich_merge(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T19 (backend): research-recent on read item chains priority-30 enrich + OR-merge
    force_enrich."""
    await _seed_prompts(session_factory)
    token = generate_bearer_token()
    now = datetime.now(UTC)

    async with session_factory() as s:
        s.add(
            Device(
                id=uuid.uuid4(), name="tr05-dev", platform="ubuntu", token_hash=hash_secret(token)
            )
        )
        await s.commit()

    # 1. Create feed with research_policy.enabled=True & seed an already-READ item + an already-OK
    # item
    async with _make_client(db_engine, session_factory, token) as client:
        r_feed = await client.post(
            "/api/v1/feeds",
            json={
                "feed_url": "https://tr05.example.org/rss",
                "title": "Research Feed",
                "research_policy": {
                    "enabled": True,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                },
            },
        )
        assert r_feed.status_code == 201
        fid = uuid.UUID(r_feed.json()["id"])

    read_iid = uuid.uuid4()
    already_ok_iid = uuid.uuid4()
    async with session_factory() as s:
        s.add_all(
            [
                Item(
                    id=read_iid,
                    feed_id=fid,
                    guid="tr05-read",
                    raw_url="https://tr05.example.org/post-read",
                    canonical_url="https://tr05.example.org/post-read",
                    title="Already Read Article",
                    raw_summary=(
                        '<a href="https://research.example.org/report">'
                        "Read full technical report</a>"
                    ),
                    extraction_status="ok",
                    extracted_text="Article body.",
                    state="read",
                    read_at=now,
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                ),
                Item(
                    id=already_ok_iid,
                    feed_id=fid,
                    guid="tr05-ok",
                    raw_url="https://tr05.example.org/post-ok",
                    canonical_url="https://tr05.example.org/post-ok",
                    title="Already Researched Article",
                    raw_summary="Summary.",
                    extraction_status="ok",
                    state="unread",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                ),
            ]
        )
        await s.flush()
        s.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=already_ok_iid,
                source_url="https://research.example.org/existing",
                canonical_source_url="https://research.example.org/existing",
                source_type="html",
                trigger_reason="feed_policy",
                fetch_status="ok",
                hop_depth=1,
                extracted_excerpt="Already fetched.",
                content_fetched_at=now,
                fetched_at=now,
            )
        )
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("item", read_iid, "upsert"), SyncEvent("item", already_ok_iid, "upsert")]
        )
        await s.commit()

    # 2. Call POST /api/v1/feeds/{id}/research-recent -> queues read_iid, skips already_ok_iid
    async with _make_client(db_engine, session_factory, token) as client:
        r_rr = await client.post(
            f"/api/v1/feeds/{fid}/research-recent",
            json={"limit": 10, "include_read": True, "force_refetch": False},
        )
        assert r_rr.status_code == 200
        rr_body = r_rr.json()
        assert rr_body["enqueued_count"] == 1
        assert rr_body["skipped_existing_count"] == 1

    # 3. Execute mini_research on read_iid -> must chain priority-30 enrich_item (force=True)!
    async with session_factory() as s:
        res_job = await claim_next_job(s, worker_id="w-rr", job_types=["mini_research"])
        await s.commit()
    assert res_job is not None
    assert res_job.item_id == read_iid
    assert res_job.payload.get("force_enrich") is True

    async def _fake_resolver(_h: str, _p: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    report_html = (
        b"<html><head><title>Full Report</title></head><body><article>"
        b"<h1>Full Technical Report</h1>"
        b"<p>Detailed benchmark results show 42% lower tail latency across NVMe clusters "
        b"with reproducible methodology and open source harness measurements.</p>"
        b"</article></body></html>"
    )
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, content=report_html)
    )
    async with SafeHttpClient(
        policy=SSRFPolicy(resolver=_fake_resolver), transport=transport
    ) as hc:
        mr_out = await run_mini_research(
            session_factory,
            hc,
            DomainRateLimiter(min_interval_seconds=0.0),
            job=res_job,
            worker_id="w-rr",
            claimed_attempt=res_job.attempts,
            queue_wait_ms=0,
        )
    assert mr_out.sources_ok == 1

    # Verify priority-30 enrich_item was chained and runs cleanly on the already-READ item!
    async with session_factory() as s:
        enr_job = await claim_next_job(s, worker_id="w-enr", job_types=["enrich_item"])
        await s.commit()
    assert enr_job is not None
    assert enr_job.item_id == read_iid
    assert enr_job.priority == 30
    assert enr_job.payload.get("force") is True

    fake_llm = _RecordingFakeLLMAdapter(research_context="Confirmed 42% lower tail latency.")
    enr_out = await run_enrich_item(
        session_factory,
        fake_llm,  # type: ignore[arg-type]
        job=enr_job,
        worker_id="w-enr",
        claimed_attempt=enr_job.attempts,
        queue_wait_ms=0,
        started_monotonic=0.0,
    )
    assert enr_out.metric_status == "ok"
    async with session_factory() as s:
        enr_row = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == read_iid,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one()
        assert enr_row.research_context == "Confirmed 42% lower tail latency."

    # 4. GD-15: Verify enqueue_or_merge_research_job OR-merges force_enrich on BOTH queued & running
    # jobs
    async with session_factory() as s:
        # Queued job: false -> merged with true -> becomes true
        q1, _ = await enqueue_or_merge_research_job(
            s, item_id=already_ok_iid, feed_id=fid, force_enrich=False
        )
        assert q1 is not None
        q2, _ = await enqueue_or_merge_research_job(
            s, item_id=already_ok_iid, feed_id=fid, force_enrich=True
        )
        assert q2 == q1
        await s.flush()
        j_queued = await s.get(Job, q1)
        assert j_queued is not None
        assert j_queued.payload.get("force_enrich") is True

        # Running job: merged with force_enrich=True sets rerun_force_enrich=True
        j_queued.status = "running"
        j_queued.locked_by = "w-merge"
        await s.flush()
        _q3, r3 = await enqueue_or_merge_research_job(
            s, item_id=already_ok_iid, feed_id=fid, force_enrich=True
        )
        assert r3 == q1
        await s.flush()
        s.expire(j_queued)
        j_running = await s.get(Job, q1)
        assert j_running is not None
        assert j_running.payload.get("rerun_force_enrich") is True


async def test_l02_duplicate_inheritance_fallthrough_still_injects_calibration(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """L-02: Duplicate whose inheritance falls through (unenriched primary OR under-lock reject)
    still loads and injects calibration examples when calibration_enabled=TRUE."""
    now = datetime.now(UTC)
    feed_a = uuid.uuid4()
    feed_b = uuid.uuid4()
    cluster_id = uuid.uuid4()
    primary_id = uuid.uuid4()
    dup_no_job_id = uuid.uuid4()
    dup_under_lock_reject_id = uuid.uuid4()
    rated_b_id = uuid.uuid4()
    shared_url = "https://l02.example.org/shared-article"

    async with session_factory() as s:
        s.add_all(
            [
                Feed(id=feed_a, feed_url="https://l02a.example.org/rss", title="L02 Feed A"),
                Feed(id=feed_b, feed_url="https://l02b.example.org/rss", title="L02 Feed B"),
                Cluster(
                    id=cluster_id,
                    representative_item_id=None,
                    title="L02 Shared Story",
                    item_count=3,
                    first_seen_at=now,
                    last_seen_at=now,
                ),
            ]
        )
        await s.flush()
        s.add_all(
            [
                Item(
                    id=primary_id,
                    feed_id=feed_a,
                    guid="l02-prim",
                    raw_url=shared_url,
                    canonical_url=shared_url,
                    cluster_id=cluster_id,
                    title="Primary Unenriched Story",
                    raw_summary="Summary.",
                    extraction_status="ok",
                    extracted_text="Primary article body about consensus protocols.",
                    state="unread",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                ),
                Item(
                    id=dup_no_job_id,
                    feed_id=feed_b,
                    guid="l02-dup-1",
                    raw_url=shared_url,
                    canonical_url=shared_url,
                    cluster_id=cluster_id,
                    title="Duplicate Story (Primary Has No Enrichment Or Job)",
                    raw_summary="Summary.",
                    extraction_status="ok",
                    extracted_text="Duplicate article body about consensus protocols.",
                    state="unread",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                ),
                Item(
                    id=dup_under_lock_reject_id,
                    feed_id=feed_b,
                    guid="l02-dup-2",
                    raw_url=shared_url,
                    canonical_url=shared_url,
                    cluster_id=cluster_id,
                    title="Duplicate Story (Under-Lock Reject)",
                    raw_summary="Summary.",
                    extraction_status="ok",
                    extracted_text="Duplicate article body about consensus protocols.",
                    state="unread",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                ),
                Item(
                    id=rated_b_id,
                    feed_id=feed_b,
                    guid="l02-rated-b",
                    raw_url="https://l02b.example.org/prior-rated",
                    canonical_url="https://l02b.example.org/prior-rated",
                    title="Prior Highly Rated Raft Analysis",
                    raw_summary="Great post.",
                    extraction_status="ok",
                    state="read",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                ),
            ]
        )
        await s.flush()
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="item",
                target_id=rated_b_id,
                feedback_type="thumbs_up",
                reason_text="Clear formal proofs and benchmarks",
                payload={"relevance_tier": 5},
                effective_ts=now,
                created_at=now,
            )
        )
        await s.flush()
        await sync_log.record(
            s,
            [
                SyncEvent("feed", feed_a, "upsert"),
                SyncEvent("feed", feed_b, "upsert"),
                SyncEvent("cluster", cluster_id, "upsert"),
                SyncEvent("item", primary_id, "upsert"),
                SyncEvent("item", dup_no_job_id, "upsert"),
                SyncEvent("item", dup_under_lock_reject_id, "upsert"),
                SyncEvent("item", rated_b_id, "upsert"),
            ],
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{dup_no_job_id}",
            feed_id=feed_b,
            item_id=dup_no_job_id,
            priority=50,
        )
        await s.commit()

    # Path 1: Primary has no enrichment and no active job -> falls through to LLM WITH calibration!
    async with session_factory() as s:
        job1 = await claim_next_job(s, worker_id="w-l02-1", job_types=["enrich_item"])
        await s.commit()
    assert job1 is not None

    fake_llm1 = _RecordingFakeLLMAdapter()
    out1 = await run_enrich_item(
        session_factory,
        fake_llm1,  # type: ignore[arg-type]
        job=job1,
        worker_id="w-l02-1",
        claimed_attempt=job1.attempts,
        queue_wait_ms=0,
        started_monotonic=0.0,
    )
    assert out1.metric_status == "ok"
    assert out1.inherited is False
    assert len(fake_llm1.calls) == 1
    assert "Prior Highly Rated Raft Analysis" in fake_llm1.calls[0][1]["content"]

    async with session_factory() as s:
        enr1 = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == dup_no_job_id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one()
        assert enr1.calibration_example_item_ids == [str(rated_b_id)]
        assert enr1.calibration_examples_hash is not None

    # Path 2: Primary IS completed (hash matches in Step 2), but before under-lock inheritance
    # completes, a feed note is added on Feed B so _try_lazy_inherit_enrichment returns None ->
    # falls through to LLM WITH calibration!
    async with session_factory() as s:
        s.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=primary_id,
                status="completed",
                is_current=True,
                tldr="Primary summary.",
                takeaways=["Point"],
                depth_type="deep-dive",
                relevance_tier=4,
                relevance_rationale="Good.",
                model_name="fake-model",
                feed_instructions_hash=None,
            )
        )
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", primary_id, "upsert")])
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{dup_under_lock_reject_id}",
            feed_id=feed_b,
            item_id=dup_under_lock_reject_id,
            priority=50,
        )
        await s.commit()

    async def _diverge_feed_b_before_inherit() -> None:
        async with session_factory() as s_div:
            s_div.add(
                FeedbackEvent(
                    id=uuid.uuid4(),
                    target_type="feed",
                    target_id=feed_b,
                    feedback_type="feed_instruction",
                    reason_text="Require TLA+ proofs",
                    effective_ts=datetime.now(UTC),
                    created_at=datetime.now(UTC),
                )
            )
            await s_div.flush()
            await sync_log.record(s_div, [SyncEvent("feed", feed_b, "upsert")])
            await s_div.commit()

    async with session_factory() as s:
        job2 = await claim_next_job(s, worker_id="w-l02-2", job_types=["enrich_item"])
        await s.commit()
    assert job2 is not None

    fake_llm2 = _RecordingFakeLLMAdapter()
    out2 = await run_enrich_item(
        session_factory,
        fake_llm2,  # type: ignore[arg-type]
        job=job2,
        worker_id="w-l02-2",
        claimed_attempt=job2.attempts,
        queue_wait_ms=0,
        started_monotonic=0.0,
        on_before_lazy_inherit=_diverge_feed_b_before_inherit,
    )
    assert out2.metric_status == "ok"
    assert out2.inherited is False
    assert len(fake_llm2.calls) == 1
    assert "Prior Highly Rated Raft Analysis" in fake_llm2.calls[0][1]["content"]

    async with session_factory() as s:
        enr2 = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == dup_under_lock_reject_id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one()
        assert enr2.calibration_example_item_ids == [str(rated_b_id)]
        assert enr2.calibration_examples_hash is not None
        await s.commit()


async def test_l07_research_recent_counts_queued_merge_as_already_active(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """L-07 regression: POST /feeds/{id}/research-recent counts ON CONFLICT merges into an
    already-queued job as already_active_count, not enqueued_count."""
    token = generate_bearer_token()
    now = datetime.now(UTC)
    async with session_factory() as s:
        s.add(
            Device(
                id=uuid.uuid4(), name="l07-dev", platform="ubuntu", token_hash=hash_secret(token)
            )
        )
        feed_id = uuid.uuid4()
        item_id = uuid.uuid4()
        s.add(
            Feed(
                id=feed_id,
                feed_url="https://l07-feed.example.com/rss",
                title="L-07 Feed",
                research_policy={
                    "enabled": True,
                    "fetch_pdfs": True,
                    "guidance": "",
                    "max_hops": 1,
                },
            )
        )
        await s.flush()
        s.add(
            Item(
                id=item_id,
                feed_id=feed_id,
                guid="l07-item-1",
                title="L-07 Recent Item",
                raw_url="https://l07-feed.example.com/post-1",
                canonical_url="https://l07-feed.example.com/post-1",
                state="unread",
                fetched_at=now,
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await s.flush()
        await sync_log.record(
            s,
            [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item_id, "upsert")],
        )
        await s.commit()

    async with _make_client(db_engine, session_factory, token) as client:
        resp1 = await client.post(
            f"/api/v1/feeds/{feed_id}/research-recent",
            json={"limit": 10, "include_read": False, "force_refetch": False},
        )
        assert resp1.status_code == 200
        body1 = resp1.json()
        assert body1["enqueued_count"] == 1
        assert body1["already_active_count"] == 0
        assert body1["skipped_existing_count"] == 0

        # Second call while the job is STILL queued (triggers ON CONFLICT DO UPDATE merge)
        resp2 = await client.post(
            f"/api/v1/feeds/{feed_id}/research-recent",
            json={"limit": 10, "include_read": False, "force_refetch": True},
        )
        assert resp2.status_code == 200
        body2 = resp2.json()
        assert body2["enqueued_count"] == 0, (
            f"Merge into an already-queued job must not inflate enqueued_count: {body2}"
        )
        assert body2["already_active_count"] == 1
        assert body2["skipped_existing_count"] == 0
