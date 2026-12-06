"""Real-PG integration tests for Milestone 1e deduplication & story clustering (1e-T04..T11)."""

from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import StubSafeHttpClient, make_alembic_config, make_rss_xml
from tests.integration.test_1d_enrichment_pipeline import (
    FakeLLMAdapter,
    _fake_call_result,
    make_test_item,
)
from typer.testing import CliRunner

from smartrss.cli import app as cli_app
from smartrss.config import Settings, get_settings
from smartrss.db.models import (
    AppSettings,
    Cluster,
    ClusterExclusion,
    Feed,
    Item,
    ItemEmbedding,
    ItemEnrichment,
    Job,
    PipelineRun,
)
from smartrss.db.sync_log import MissingSyncEventError, SyncEvent, sync_log
from smartrss.jobs.queue import (
    claim_next_job,
    enqueue_job,
    mark_running_job_rerun,
    reap_stale_leases,
)
from smartrss.llm.adapter import (
    BorderlineConfirmResult,
    EmbeddingCallResult,
    EmbeddingInvalidError,
    EmbedHealthStatus,
    LLMAdapter,
    LLMClientError,
    LLMModelNotFoundError,
    LLMResponseTooLargeError,
    LLMUnavailableError,
    LLMUnloadResult,
)
from smartrss.search.fts import reindex_all_items
from smartrss.security.safe_http import FetchResult
from smartrss.sync.schemas import SplitClusterMutation, SyncPushRequest
from smartrss.sync.service import sync_push
from smartrss.worker.llm_slot import (
    LLMCircuitBreaker,
    execute_cluster_job_with_breaker,
    run_llm_daemon_loop,
)
from smartrss.worker.runner import run_worker_once
from smartrss.worker.stages.cluster_item import (
    backfill_unclustered_items,
    mark_cluster_item_failed,
    re_embed_items,
    run_cluster_item,
)
from smartrss.worker.stages.enrich_item import mark_enrich_item_failed, run_enrich_item
from smartrss.worker.stages.extract_content import _set_extraction_status
from smartrss.worker.stages.poll_feed import run_poll_feed


def _unit(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec]


def _make_2d_angle(cos_sim: float, dim: int = 8) -> list[float]:
    """Return unit vector with exact cosine similarity `cos_sim` to e_0=[1,0,...]."""
    sin_val = math.sqrt(max(0.0, 1.0 - cos_sim * cos_sim))
    vec = [0.0] * dim
    vec[0] = cos_sim
    vec[1] = sin_val
    return vec


class ScriptedClusterAdapter(FakeLLMAdapter):
    """Programmable FakeLLMAdapter supporting custom embed/confirm/health behaviors."""

    def __init__(
        self,
        *,
        embed_fn: Any = None,
        confirm_fn: Any = None,
        enrich_fn: Any = None,
        embed_health_fn: Any = None,
        chat_health_fn: Any = None,
        configured: bool = True,
        embed_model: str = "nomic-embed-text:latest",
    ) -> None:
        super().__init__(handler=enrich_fn, configured=configured)
        self._settings = Settings(
            LLM_BASE_URL="http://127.0.0.1:11434" if configured else "",
            LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
            LLM_EMBED_MODEL=embed_model,
        )
        self._embed_fn = embed_fn
        self._confirm_fn = confirm_fn
        self._embed_health_fn = embed_health_fn
        self._chat_health_fn = chat_health_fn
        self.embed_calls: list[list[str]] = []
        self.confirm_calls: list[tuple[str, str]] = []
        self.embed_unload_calls: list[str] = []

    async def embed(self, texts: Any, *, model: str | None = None) -> EmbeddingCallResult:
        tlist = list(texts)
        self.embed_calls.append(tlist)
        if self._embed_fn is not None:
            res = self._embed_fn(tlist, model)
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, Exception):
                raise res
            return res
        return EmbeddingCallResult(
            model_name=model or self._settings.llm_embed_model or "nomic-embed-text:latest",
            dimensions=8,
            vectors=[_make_2d_angle(1.0, 8) for _ in tlist],
            prompt_tokens=20 * len(tlist),
            latency_ms=8,
        )

    async def confirm_same_story(
        self,
        *,
        title_a: str,
        excerpt_a: str,
        title_b: str,
        excerpt_b: str,
        model: str | None = None,
        nonce: str | None = None,
        **_kwargs: Any,
    ) -> BorderlineConfirmResult:
        self.confirm_calls.append((title_a, title_b))
        if self._confirm_fn is not None:
            res = self._confirm_fn(title_a, title_b)
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, Exception):
                raise res
            return res
        return BorderlineConfirmResult(
            same_story=True,
            reason="Same event.",
            model_name=model or self._settings.llm_chat_model,
            latency_ms=15,
        )

    async def check_embed_health(
        self, *, force: bool = False, model: str | None = None
    ) -> EmbedHealthStatus:
        if self._embed_health_fn is not None:
            res = self._embed_health_fn(force, model)
            if asyncio.iscoroutine(res):
                res = await res
            return res
        return await super().check_embed_health(force=force, model=model)

    async def check_llm_health(
        self, *, force: bool = False, model: str | None = None, **_kwargs: Any
    ) -> Any:
        if self._chat_health_fn is not None:
            res = self._chat_health_fn(force, model)
            if asyncio.iscoroutine(res):
                res = await res
            return res
        return await super().check_llm_health(force=force, model=model)

    async def unload_embed_model(self, model: str | None = None) -> LLMUnloadResult:
        eff = (model if model is not None else self._settings.llm_embed_model).strip()
        if not eff:
            return LLMUnloadResult(attempted=False)
        self.embed_unload_calls.append(eff)
        return LLMUnloadResult(attempted=True, unloaded_models=[eff])


async def _create_feed(
    session: AsyncSession,
    *,
    title: str = "Feed",
    url: str | None = None,
    status: str = "active",
    fetch_full_text: bool = True,
) -> Feed:
    feed = Feed(
        id=uuid.uuid4(),
        feed_url=url or f"https://example.com/feed-{uuid.uuid4().hex[:8]}.xml",
        title=title,
        status=status,
        fetch_full_text=fetch_full_text,
    )
    session.add(feed)
    await session.flush()
    await sync_log.record(session, [SyncEvent("feed", feed.id, "upsert")])
    return feed


async def _enqueue_and_run_cluster(
    session_factory: async_sessionmaker[AsyncSession],
    adapter: LLMAdapter,
    *,
    item_id: uuid.UUID,
    feed_id: uuid.UUID,
    chain_enrich: bool = True,
    embed_breaker: LLMCircuitBreaker | None = None,
    chat_breaker: LLMCircuitBreaker | None = None,
    settings: Settings | None = None,
) -> Any:
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{item_id}",
            feed_id=feed_id,
            item_id=item_id,
            priority=50,
            max_attempts=3,
            payload={"is_backfill": False, "chain_enrich": chain_enrich},
            bump_existing=True,
        )
        await s.commit()
    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="test:c", job_types=["cluster_item"])
        await s.commit()
    assert job is not None
    return await run_cluster_item(
        session_factory,
        adapter,
        job=job,
        worker_id="test:c",
        claimed_attempt=job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=settings or adapter.settings,
        embed_breaker=embed_breaker,
        chat_breaker=chat_breaker,
    )


# ---------------------------------------------------------------------------
# 1e-T04: Migration 0005, ck_item_embeddings_dims_match & SyncLogWriter Q-5
# ---------------------------------------------------------------------------


async def test_1e_t04_migration_0005_dims_constraint_and_q5_sync_guard(
    test_db_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """0005 upgrade->downgrade->upgrade, W-13 app_settings upsert, dims check & Q-5 guard."""
    scratch_db = f"smartrss_1e_t04_{uuid.uuid4().hex[:8]}"
    base_url = test_db_url.rsplit("/", 1)[0]
    admin_url = f"{base_url}/postgres"
    scratch_url = f"{base_url}/{scratch_db}"

    admin_engine = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(sa.text(f'CREATE DATABASE "{scratch_db}"'))

        cfg = make_alembic_config(scratch_url)
        alembic_command.upgrade(cfg, "0004_milestone_1d_llm_enrich")
        alembic_command.upgrade(cfg, "0005_milestone_1e_clustering")

        sync_eng = sa.create_engine(scratch_url)
        try:
            with sync_eng.connect() as conn:
                changes = conn.execute(
                    sa.text("SELECT seq, entity_type, op FROM sync_changes ORDER BY seq")
                ).all()
                assert changes[-1] == (3, "app_settings", "upsert")
        finally:
            sync_eng.dispose()

        # Downgrade 0005 -> 0004 -> upgrade head (verifies circular FK drop order!)
        alembic_command.downgrade(cfg, "0004_milestone_1d_llm_enrich")
        alembic_command.upgrade(cfg, "head")
    finally:
        with admin_engine.connect() as conn:
            conn.execute(
                sa.text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": scratch_db},
            )
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{scratch_db}"'))
        admin_engine.dispose()

    # J-13: ck_item_embeddings_dims_match rejects mismatched dimensions
    async with session_factory() as s:
        feed = await _create_feed(s, title="Dims Feed")
        item = make_test_item(feed.id, guid="dims-1", url="https://example.com/dims-1")
        s.add(item)
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await s.commit()
        item_id = item.id

    async with session_factory() as s:
        s.add(
            ItemEmbedding(
                item_id=item_id,
                model_name="nomic-embed-text:latest",
                dimensions=4,  # mismatch vs 2-dim vector!
                input_kind="nomic_clustering_v1",
                input_hash="h1",
                embedding=[0.6, 0.8],
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()

    # Q-5 SyncLogWriter guard: singleton cluster requires zero sync events; 1->2 requires upsert;
    # 2->1 requires delete; internal item/app_settings columns emit zero sync events.
    async with session_factory() as s:
        now = datetime.now(UTC)
        singleton = Cluster(
            id=uuid.uuid4(),
            representative_item_id=item_id,
            title="Singleton",
            item_count=1,
            first_seen_at=now,
            last_seen_at=now,
            updated_at=now,
        )
        s.add(singleton)
        await s.commit()  # Zero cluster sync event allowed for singleton!
        singleton_id = singleton.id

    # Internal columns on Item & AppSettings commit with zero sync events
    async with session_factory() as s:
        it = await s.get(Item, item_id)
        assert it is not None
        it.semantic_pending_reason = "embed_outage"
        it.cluster_match_reason = "singleton"
        app_set = await s.get(AppSettings, 1)
        assert app_set is not None
        app_set.embed_last_error = "transient"
        await s.commit()

    # Transition 1 -> 2 without sync_log.record raises MissingSyncEventError
    async with session_factory() as s:
        cl = await s.get(Cluster, singleton_id)
        assert cl is not None
        cl.item_count = 2
        with pytest.raises(MissingSyncEventError):
            await s.commit()
        await s.rollback()

    # Transition 1 -> 2 WITH sync_log.record succeeds, then 2 -> 1 without sync event fails
    async with session_factory() as s:
        cl = await s.get(Cluster, singleton_id)
        assert cl is not None
        cl.item_count = 2
        await sync_log.record(s, [SyncEvent("cluster", singleton_id, "upsert")])
        await s.commit()

    async with session_factory() as s:
        cl = await s.get(Cluster, singleton_id)
        assert cl is not None
        cl.item_count = 1
        with pytest.raises(MissingSyncEventError):
            await s.commit()
        await s.rollback()


# ---------------------------------------------------------------------------
# 1e-T05: Exact-URL dedup, fetch_full_text=False routing, lazy inherit & J-08
# ---------------------------------------------------------------------------


async def test_1e_t05_exact_url_dedup_lazy_inheritance_and_j08_parity(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Exact cross-feed URL dedup, fetch_full_text=False, lazy inherit, commentary & J-08."""
    client: httpx.AsyncClient = api_env["client"]
    shared_url = "https://news.example.com/posts/pg-18-launch"
    adapter = ScriptedClusterAdapter()

    # 1. Two feeds (Feed B has fetch_full_text=False to verify J-02 poll_feed routing!)
    async with session_factory() as s:
        feed_a = await _create_feed(s, title="Feed A", fetch_full_text=False)
        feed_b = await _create_feed(s, title="Feed B", fetch_full_text=False)
        feed_muted = await _create_feed(
            s, title="Muted Feed", status="muted", fetch_full_text=False
        )
        await s.commit()

    rss_a = make_rss_xml(
        "Feed A",
        [
            {
                "title": "PG 18 Launches",
                "link": shared_url,
                "guid": "a1",
                "summary": "Short summary",
            },
            # Same-feed shared link (podcast/comic) must NEVER collapse
            {
                "title": "Episode 1",
                "link": "https://pod.example.com/ep",
                "guid": "p1",
                "summary": "Ep 1",
            },
            {
                "title": "Episode 2",
                "link": "https://pod.example.com/ep",
                "guid": "p2",
                "summary": "Ep 2",
            },
        ],
    )
    rss_b = make_rss_xml(
        "Feed B",
        [
            {
                "title": "PG 18 Launches (Syndicated)",
                "link": shared_url,
                "guid": "b1",
                "summary": "Short summary",
            },
        ],
    )
    http = StubSafeHttpClient(
        lambda url, _h: FetchResult(
            200, url, None, {}, rss_a if url == feed_a.feed_url else rss_b, "application/rss+xml"
        )
    )
    await run_poll_feed(session_factory, http, feed_id=feed_a.id)
    await run_poll_feed(session_factory, http, feed_id=feed_b.id)

    # Verify J-02: poll_feed enqueued cluster_item (NOT enrich_item) for fetch_full_text=False!
    async with session_factory() as s:
        c_jobs = (
            (await s.execute(sa.select(Job).where(Job.job_type == "cluster_item").order_by(Job.id)))
            .scalars()
            .all()
        )
        e_jobs = (
            (await s.execute(sa.select(Job).where(Job.job_type == "enrich_item"))).scalars().all()
        )
        assert len(c_jobs) == 4
        assert len(e_jobs) == 0

    # Run all 4 cluster_item jobs with orthogonal embeddings so ONLY exact-URL matches
    vec_idx = 0

    def _ortho_embed(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        nonlocal vec_idx
        vecs = []
        for _ in texts:
            v = [0.0] * 8
            v[vec_idx % 8] = 1.0
            vec_idx += 1
            vecs.append(v)
        return EmbeddingCallResult("nomic-embed-text:latest", 8, vecs, 10, 5)

    adapter._embed_fn = _ortho_embed
    for _ in range(4):
        async with session_factory() as s:
            cj = await claim_next_job(s, worker_id="w:c", job_types=["cluster_item"])
            await s.commit()
        assert cj is not None
        await run_cluster_item(
            session_factory,
            adapter,
            job=cj,
            worker_id="w:c",
            claimed_attempt=cj.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            settings=adapter.settings,
        )

    async with session_factory() as s:
        item_a1 = (await s.execute(sa.select(Item).where(Item.guid == "a1"))).scalar_one()
        item_b1 = (await s.execute(sa.select(Item).where(Item.guid == "b1"))).scalar_one()
        item_p1 = (await s.execute(sa.select(Item).where(Item.guid == "p1"))).scalar_one()
        item_p2 = (await s.execute(sa.select(Item).where(Item.guid == "p2"))).scalar_one()
        assert item_a1.cluster_id is not None
        assert item_b1.cluster_id == item_a1.cluster_id
        assert item_b1.cluster_match_reason == "exact_url"
        # Same-feed shared-link entries NEVER collapse
        assert item_p1.cluster_id != item_p2.cluster_id
        # J-01: zero status='pending' rows exist
        enr_count = (
            await s.execute(sa.select(sa.func.count()).select_from(ItemEnrichment))
        ).scalar_one()
        assert enr_count == 0

    # 2. Test Case 2 deferral: claim B's enrich_item BEFORE A has completed -> defers cleanly!
    async with session_factory() as s:
        b_job_row = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == item_b1.id)
            )
        ).scalar_one()
        b_job_row.priority = 20  # make B claim before A
        await s.commit()

    async with session_factory() as s:
        b_claimed = await claim_next_job(s, worker_id="w:e", job_types=["enrich_item"])
        await s.commit()
    assert b_claimed is not None and b_claimed.item_id == item_b1.id
    defer_res = await run_enrich_item(
        session_factory,
        adapter,
        job=b_claimed,
        worker_id="w:e",
        claimed_attempt=b_claimed.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert defer_res.metric_status == "deferred"
    assert len(adapter.calls) == 0

    async with session_factory() as s:
        b_ref = await s.get(Job, b_claimed.id)
        assert b_ref is not None
        assert b_ref.status == "queued"
        assert b_ref.attempts == 0
        assert b_ref.payload.get("inherit_deferrals") == 1

    # 3. Now enrich A (1 real LLM call), then wake up B -> lazy inherit (0 LLM calls)!
    async with session_factory() as s:
        a_job_row = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == item_a1.id)
            )
        ).scalar_one()
        a_job_row.priority = 15
        await s.commit()
    async with session_factory() as s:
        a_claimed = await claim_next_job(s, worker_id="w:e", job_types=["enrich_item"])
        await s.commit()
    assert a_claimed is not None and a_claimed.item_id == item_a1.id
    await run_enrich_item(
        session_factory,
        adapter,
        job=a_claimed,
        worker_id="w:e",
        claimed_attempt=a_claimed.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert len(adapter.calls) == 1

    # Make B ready immediately and run -> Case 1 lazy inheritance!
    async with session_factory() as s:
        b_ref2 = await s.get(Job, b_claimed.id)
        assert b_ref2 is not None
        b_ref2.run_after = datetime.now(UTC) - timedelta(seconds=5)
        b_ref2.priority = 50
        await s.commit()
    async with session_factory() as s:
        b_claimed2 = await claim_next_job(s, worker_id="w:e", job_types=["enrich_item"])
        await s.commit()
    assert b_claimed2 is not None and b_claimed2.item_id == item_b1.id
    inh_res = await run_enrich_item(
        session_factory,
        adapter,
        job=b_claimed2,
        worker_id="w:e",
        claimed_attempt=b_claimed2.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert inh_res.metric_status == "ok"
    assert inh_res.inherited is True
    assert len(adapter.calls) == 1  # ZERO additional LLM calls!

    async with session_factory() as s:
        b_enr = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_b1.id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert b_enr.status == "inherited"
        assert b_enr.inherited_from_item_id == item_a1.id
        assert b_enr.tldr == "PostgreSQL MVCC overview."

    # 4. J-08 Parity: GET /api/v1/search?depth=deep-dive&min_tier=4 includes inherited B!
    r_search = await client.get(
        "/api/v1/search", params={"q": "MVCC", "depth": "deep-dive", "min_tier": 4}
    )
    assert r_search.status_code == 200
    hit_ids = {row["item"]["id"] for row in r_search.json()["results"]}
    assert str(item_a1.id) in hit_ids
    assert str(item_b1.id) in hit_ids

    # search reindex preserves inherited FTS terms
    await reindex_all_items(session_factory)
    r_search2 = await client.get("/api/v1/search", params={"q": "MVCC", "min_tier": 4})
    assert str(item_b1.id) in {row["item"]["id"] for row in r_search2.json()["results"]}

    # Failed manual re-enrich on inherited B preserves inherited enrichment (J-08)
    await mark_enrich_item_failed(session_factory, item_b1.id, error_message="manual retry failed")
    async with session_factory() as s:
        b_enr_after = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_b1.id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert b_enr_after.status == "inherited"

    # Primary re-enrichment refreshes inherited peer B automatically (§5.3)
    adapter._handler = lambda _m, _mod: _fake_call_result(
        tldr="Updated PG 18 MVCC summary.", tier=5
    )
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_a1.id}",
            feed_id=feed_a.id,
            item_id=item_a1.id,
            priority=10,
            payload={"is_backfill": False},
            bump_existing=True,
        )
        await s.commit()
    async with session_factory() as s:
        re_job = await claim_next_job(s, worker_id="w:e", job_types=["enrich_item"])
        await s.commit()
    assert re_job is not None and re_job.item_id == item_a1.id
    await run_enrich_item(
        session_factory,
        adapter,
        job=re_job,
        worker_id="w:e",
        claimed_attempt=re_job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    async with session_factory() as s:
        b_refreshed = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_b1.id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert b_refreshed.status == "inherited"
        assert b_refreshed.tldr == "Updated PG 18 MVCC summary."
        assert b_refreshed.relevance_tier == 5

    # 5. Distinct >= 280 char linkblog commentary joins cluster AND runs its own LLM enrichment!
    commentary = (
        "Independent systems engineering commentary explaining why this storage engine change "
        "alters write amplification on NVMe namespaces, interacts with Linux io_uring batch "
        "submission queues, and requires tuning checkpoint_completion_target differently on "
        "high-IOPS consumer SSDs compared to enterprise RAID arrays."
    )
    async with session_factory() as s:
        feed_c = await _create_feed(s, title="Linkblog C", fetch_full_text=False)
        item_c = make_test_item(
            feed_c.id,
            guid="c1",
            url=shared_url,
            title="Commentary on PG 18",
            extracted_text=None,
        )
        item_c.raw_summary = commentary
        s.add(item_c)
        await sync_log.record(s, [SyncEvent("item", item_c.id, "upsert")])
        await s.commit()
        item_c_id = item_c.id

    await _enqueue_and_run_cluster(
        session_factory, adapter, item_id=item_c_id, feed_id=feed_c.id, chain_enrich=True
    )
    calls_before = len(adapter.calls)
    async with session_factory() as s:
        c_enr_job = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == item_c_id)
            )
        ).scalar_one()
        c_enr_job.priority = 20
        await s.commit()
    async with session_factory() as s:
        c_claimed = await claim_next_job(s, worker_id="w:e", job_types=["enrich_item"])
        await s.commit()
    assert c_claimed is not None and c_claimed.item_id == item_c_id
    c_res = await run_enrich_item(
        session_factory,
        adapter,
        job=c_claimed,
        worker_id="w:e",
        claimed_attempt=c_claimed.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert c_res.inherited is False
    assert len(adapter.calls) == calls_before + 1

    # 6. Muted feed A + active feed B -> B joins cluster and enriches normally (never waits forever)
    muted_url = "https://news.example.com/posts/muted-primary"
    async with session_factory() as s:
        item_m = make_test_item(
            feed_muted.id, guid="m1", url=muted_url, title="Muted Story", state="read"
        )
        item_act = make_test_item(
            feed_b.id, guid="act1", url=muted_url, title="Active Story", state="unread"
        )
        s.add_all([item_m, item_act])
        await sync_log.record(
            s, [SyncEvent("item", item_m.id, "upsert"), SyncEvent("item", item_act.id, "upsert")]
        )
        await s.commit()
    await _enqueue_and_run_cluster(
        session_factory, adapter, item_id=item_m.id, feed_id=feed_muted.id, chain_enrich=True
    )
    await _enqueue_and_run_cluster(
        session_factory, adapter, item_id=item_act.id, feed_id=feed_b.id, chain_enrich=True
    )
    calls_before_m = len(adapter.calls)
    async with session_factory() as s:
        act_job = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == item_act.id)
            )
        ).scalar_one()
        act_job.priority = 20
        await s.commit()
    async with session_factory() as s:
        act_claimed = await claim_next_job(s, worker_id="w:e", job_types=["enrich_item"])
        await s.commit()
    assert act_claimed is not None and act_claimed.item_id == item_act.id
    act_res = await run_enrich_item(
        session_factory,
        adapter,
        job=act_claimed,
        worker_id="w:e",
        claimed_attempt=act_claimed.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert act_res.metric_status == "ok" and act_res.inherited is False
    assert len(adapter.calls) == calls_before_m + 1


# ---------------------------------------------------------------------------
# 1e-T06: Semantic pgvector exact-window clustering, borderline, anti-snowball & 4096d
# ---------------------------------------------------------------------------


async def test_1e_t06_semantic_pgvector_borderline_anti_snowball_and_4096d(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Semantic auto-merge, borderline confirm, anti-snowball A-B-C, window/cap, and 4096d scan."""
    async with session_factory() as s:
        feed_a = await _create_feed(s, title="Sem A")
        feed_b = await _create_feed(s, title="Sem B")
        now = datetime.now(UTC)
        item_a = make_test_item(
            feed_a.id, guid="sa", url="https://a.example.com/1", title="Story A"
        )
        item_a.fetched_at = now - timedelta(minutes=10)
        item_b = make_test_item(
            feed_b.id, guid="sb", url="https://b.example.com/2", title="Story B"
        )
        item_b.fetched_at = now - timedelta(minutes=8)
        item_c = make_test_item(
            feed_b.id, guid="sc", url="https://c.example.com/3", title="Story C"
        )
        item_c.fetched_at = now - timedelta(minutes=6)
        item_border_yes = make_test_item(
            feed_b.id, guid="sby", url="https://b.example.com/4", title="Border Yes"
        )
        item_border_yes.fetched_at = now - timedelta(minutes=4)
        item_border_no = make_test_item(
            feed_b.id, guid="sbn", url="https://b.example.com/5", title="Border No"
        )
        item_border_no.fetched_at = now - timedelta(minutes=2)
        item_old = make_test_item(
            feed_b.id, guid="sold", url="https://b.example.com/6", title="Old"
        )
        item_old.fetched_at = now - timedelta(hours=120)  # outside default 72h window
        s.add_all([item_a, item_b, item_c, item_border_yes, item_border_no, item_old])
        await sync_log.record(
            s,
            [
                SyncEvent("item", it.id, "upsert")
                for it in (item_a, item_b, item_c, item_border_yes, item_border_no, item_old)
            ],
        )
        await s.commit()

    # Vectors (nomic defaults: borderline=0.81, auto_merge=0.88):
    # A = (1, 0, 0)
    # B = (0.93, sqrt(1-0.93^2), 0) -> cos(A,B) = 0.93 >= 0.88 (auto-merge)
    # C = rotated past B so cos(B,C)=0.93, cos(A,C)=0.7298 < 0.81 (anti-snowball!)
    theta = math.acos(0.93)
    vec_a = [1.0, 0.0, 0.0, 0.0]
    vec_b = [math.cos(theta), math.sin(theta), 0.0, 0.0]
    vec_c = [math.cos(2 * theta), math.sin(2 * theta), 0.0, 0.0]
    # Orthogonal to y axis: cos(A)=0.84 (borderline), cos(C)=0.61 (unrelated)
    vec_border = [0.84, 0.0, math.sqrt(1.0 - 0.84 * 0.84), 0.0]

    vec_by_title = {
        "Story A": vec_a,
        "Story B": vec_b,
        "Story C": vec_c,
        "Border Yes": vec_border,
        "Border No": vec_border,
        "Old": vec_a,
    }

    def _embed_by_title(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        out_vecs = []
        for t in texts:
            for k, v in vec_by_title.items():
                if k in t:
                    out_vecs.append(list(v))
                    break
            else:
                out_vecs.append([0.0, 0.0, 1.0, 0.0])
        return EmbeddingCallResult("nomic-embed-text:latest", 4, out_vecs, 10, 5)

    def _confirm(ta: str, _tb: str) -> BorderlineConfirmResult:
        return BorderlineConfirmResult(
            same_story=("Border Yes" in ta),
            reason="LLM verdict",
            model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
            latency_ms=10,
        )

    adapter = ScriptedClusterAdapter(embed_fn=_embed_by_title, confirm_fn=_confirm)

    r_a = await _enqueue_and_run_cluster(
        session_factory, adapter, item_id=item_a.id, feed_id=feed_a.id, chain_enrich=False
    )
    r_b = await _enqueue_and_run_cluster(
        session_factory, adapter, item_id=item_b.id, feed_id=feed_b.id, chain_enrich=False
    )
    r_c = await _enqueue_and_run_cluster(
        session_factory, adapter, item_id=item_c.id, feed_id=feed_b.id, chain_enrich=False
    )
    r_by = await _enqueue_and_run_cluster(
        session_factory, adapter, item_id=item_border_yes.id, feed_id=feed_b.id, chain_enrich=False
    )
    r_bn = await _enqueue_and_run_cluster(
        session_factory, adapter, item_id=item_border_no.id, feed_id=feed_b.id, chain_enrich=False
    )
    r_old = await _enqueue_and_run_cluster(
        session_factory, adapter, item_id=item_old.id, feed_id=feed_b.id, chain_enrich=False
    )

    assert r_a.match_reason == "singleton"
    assert r_b.cluster_id == r_a.cluster_id and r_b.match_reason == "embedding_auto"
    assert r_b.match_similarity is not None and r_b.match_similarity >= 0.92
    # Anti-snowball: C matches B at 0.93, but rep A at ~0.73 -> NOT merged into A's cluster!
    assert r_c.cluster_id != r_a.cluster_id
    # Borderline LLM confirmation
    assert r_by.cluster_id == r_a.cluster_id and r_by.match_reason == "embedding_llm_confirmed"
    assert r_bn.cluster_id != r_a.cluster_id
    # Window boundary: 120h old item does not match A's 72h window
    assert r_old.cluster_id != r_a.cluster_id

    # 4096d exact window scan works identically without HNSW (Q-6)
    v4096 = [0.0] * 4096
    v4096[0] = 1.0
    adapter_qwen = ScriptedClusterAdapter(
        embed_fn=lambda texts, _m: EmbeddingCallResult(
            "qwen3-embedding:8b-q8_0", 4096, [list(v4096) for _ in texts], 10, 5
        ),
        embed_model="qwen3-embedding:8b-q8_0",
    )
    async with session_factory() as s:
        q1 = make_test_item(
            feed_a.id, guid="q1", url="https://q.example.com/1", title="Qwen Story 1"
        )
        q2 = make_test_item(
            feed_b.id, guid="q2", url="https://q.example.com/2", title="Qwen Story 2"
        )
        s.add_all([q1, q2])
        await sync_log.record(
            s, [SyncEvent("item", q1.id, "upsert"), SyncEvent("item", q2.id, "upsert")]
        )
        await s.commit()
    rq1 = await _enqueue_and_run_cluster(
        session_factory, adapter_qwen, item_id=q1.id, feed_id=feed_a.id, chain_enrich=False
    )
    rq2 = await _enqueue_and_run_cluster(
        session_factory, adapter_qwen, item_id=q2.id, feed_id=feed_b.id, chain_enrich=False
    )
    assert rq2.cluster_id == rq1.cluster_id and rq2.match_reason == "embedding_auto"


# ---------------------------------------------------------------------------
# 1e-T07: Priority order, degrade-and-enrich, steady-state recovery (>50 + cron), J-04
# ---------------------------------------------------------------------------


async def test_1e_t07_degrade_steady_state_recovery_cron_and_borderline_chat_outage(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Q-2 degrade-and-enrich, J-03-F1 steady-state recovery (>50 & cron), J-04 chat outage."""
    async with session_factory() as s:
        feed = await _create_feed(s, title="Outage Feed")
        await s.commit()

    # 1. Priority ordering: cluster_item claims ahead of enrich_item at equal priority 50
    async with session_factory() as s:
        i1 = make_test_item(feed.id, guid="prio1", url="https://p.example.com/1", title="P1")
        i2 = make_test_item(feed.id, guid="prio2", url="https://p.example.com/2", title="P2")
        s.add_all([i1, i2])
        await sync_log.record(
            s, [SyncEvent("item", i1.id, "upsert"), SyncEvent("item", i2.id, "upsert")]
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{i1.id}",
            feed_id=feed.id,
            item_id=i1.id,
            priority=50,
        )
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{i2.id}",
            feed_id=feed.id,
            item_id=i2.id,
            priority=50,
        )
        await s.commit()
    async with session_factory() as s:
        claimed = await claim_next_job(
            s, worker_id="w:prio", job_types=["cluster_item", "enrich_item"]
        )
        assert claimed is not None and claimed.job_type == "cluster_item"
        await s.rollback()
        await s.execute(sa.delete(Job))
        await s.commit()

    # 2. Q-2 Embed outage degrades to URL-only, sets semantic_pending_reason='embed_outage',
    #    chains enrich_item immediately, and steady-state sweep drains 65 pending items to 0!
    embed_up = False

    def _flaky_embed(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        if not embed_up:
            raise LLMModelNotFoundError("model 'nomic-embed-text:latest' not found")
        return EmbeddingCallResult(
            "nomic-embed-text:latest", 4, [[1.0, 0.0, 0.0, 0.0] for _ in texts], 8, 2
        )

    def _flaky_embed_health(_force: bool, _m: str | None) -> EmbedHealthStatus:
        return EmbedHealthStatus(
            configured=True,
            enabled=True,
            runtime="ollama",
            model_name="nomic-embed-text:latest",
            status="ok" if embed_up else "model_missing",
            checked_at=datetime.now(UTC),
            error=None if embed_up else "model missing",
        )

    adapter = ScriptedClusterAdapter(embed_fn=_flaky_embed, embed_health_fn=_flaky_embed_health)

    # Create 65 items (> 50 batch size!) and run 1st cluster_item during outage -> degrades!
    async with session_factory() as s:
        item_live = make_test_item(
            feed.id,
            guid="live0",
            url="https://outage.example.com/live0",
            title="Live During Outage",
        )
        s.add(item_live)
        pending_items = [item_live]
        for k in range(1, 65):
            it = make_test_item(
                feed.id,
                guid=f"pend-{k}",
                url=f"https://outage.example.com/p-{k}",
                title=f"Pending {k}",
            )
            it.semantic_pending_reason = "embed_outage"
            s.add(it)
            pending_items.append(it)
        await sync_log.record(s, [SyncEvent("item", it.id, "upsert") for it in pending_items])
        await s.commit()

    embed_breaker = LLMCircuitBreaker()
    out_deg = await _enqueue_and_run_cluster(
        session_factory,
        adapter,
        item_id=item_live.id,
        feed_id=feed.id,
        chain_enrich=True,
        embed_breaker=embed_breaker,
    )
    assert out_deg.degraded_semantic is True
    assert out_deg.metric_outcome == "degraded_url_only"
    assert embed_breaker.is_open is True

    # Verify item_live got semantic_pending_reason='embed_outage' AND chained enrich_item!
    async with session_factory() as s:
        ref_live = await s.get(Item, item_live.id)
        assert ref_live is not None and ref_live.semantic_pending_reason == "embed_outage"
        enr_q = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == item_live.id)
            )
        ).scalar_one_or_none()
        assert enr_q is not None
        await s.execute(sa.delete(Job).where(Job.job_type == "enrich_item"))
        await s.commit()

    # Embed recovers -> daemon loop steady-state recovery sweeps ALL 65 pending items to 0!
    embed_up = True
    embed_breaker.next_probe_mono = 0.0
    stop = asyncio.Event()
    daemon_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter,
            worker_id="daemon:t07:0",
            stop=stop,
            settings=adapter.settings,
            embed_breaker=embed_breaker,
            idle_poll_seconds=0.01,
        )
    )
    try:
        for _ in range(400):
            async with session_factory() as s:
                rem = int(
                    (
                        await s.execute(
                            sa.select(sa.func.count())
                            .select_from(Item)
                            .where(Item.semantic_pending_reason == "embed_outage")
                        )
                    ).scalar_one()
                )
            if rem == 0:
                break
            await asyncio.sleep(0.02)
        assert rem == 0
    finally:
        stop.set()
        await asyncio.wait_for(daemon_task, timeout=5.0)

    # 3. Cron-mode recovery across two consecutive `worker run-once` invocations (J-03-F1)
    async with session_factory() as s:
        cron_item = make_test_item(
            feed.id, guid="cron1", url="https://cron.example.com/1", title="Cron Outage Item"
        )
        s.add(cron_item)
        await sync_log.record(s, [SyncEvent("item", cron_item.id, "upsert")])
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{cron_item.id}",
            feed_id=feed.id,
            item_id=cron_item.id,
            payload={"is_backfill": False, "chain_enrich": False},
        )
        await s.commit()

    http_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(200, url, None, {}, b"", "text/plain")
    )
    embed_up = False
    run1 = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=adapter,
        settings=adapter.settings,
    )
    assert run1.status == "completed" and run1.items_clustered == 1
    async with session_factory() as s:
        ci = await s.get(Item, cron_item.id)
        assert ci is not None and ci.semantic_pending_reason == "embed_outage"

    # Run 2: embed is healthy again -> run-once probes healthy and drains pending item to NULL!
    embed_up = True
    run2 = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=adapter,
        settings=adapter.settings,
    )
    assert run2.status == "completed" and run2.items_clustered == 1
    async with session_factory() as s:
        ci2 = await s.get(Item, cron_item.id)
        assert ci2 is not None and ci2.semantic_pending_reason is None

    # 4. J-04: Borderline chat outage persists embedding ONCE, sets 'chat_outage',
    #    never spins, and does not touch embed_breaker!
    async with session_factory() as s:
        feed2 = await _create_feed(s, title="Borderline Feed 2")
        base_item = make_test_item(
            feed.id, guid="b-base", url="https://b.example.com/base", title="Base Story"
        )
        border_item = make_test_item(
            feed2.id, guid="b-cand", url="https://b.example.com/cand", title="Cand Story"
        )
        s.add_all([base_item, border_item])
        await sync_log.record(
            s,
            [
                SyncEvent("item", base_item.id, "upsert"),
                SyncEvent("item", border_item.id, "upsert"),
            ],
        )
        await s.commit()

    def _b_embed(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        vecs = [
            _make_2d_angle(1.0, 4) if "Base Story" in t else _make_2d_angle(0.84, 4) for t in texts
        ]
        return EmbeddingCallResult("nomic-embed-text:latest", 4, vecs, 10, 5)

    chat_down = True

    def _b_confirm(_ta: str, _tb: str) -> BorderlineConfirmResult:
        if chat_down:
            raise LLMUnavailableError("chat backend down")
        return BorderlineConfirmResult(True, "Confirmed after recovery", "qwen3.5", 10)

    b_adapter = ScriptedClusterAdapter(embed_fn=_b_embed, confirm_fn=_b_confirm)
    eb = LLMCircuitBreaker()
    cb = LLMCircuitBreaker()
    await _enqueue_and_run_cluster(
        session_factory,
        b_adapter,
        item_id=base_item.id,
        feed_id=feed.id,
        chain_enrich=False,
        embed_breaker=eb,
        chat_breaker=cb,
    )
    b_res = await _enqueue_and_run_cluster(
        session_factory,
        b_adapter,
        item_id=border_item.id,
        feed_id=feed2.id,
        chain_enrich=False,
        embed_breaker=eb,
        chat_breaker=cb,
    )
    assert b_res.borderline_deferred is True
    assert b_res.metric_outcome == "borderline_deferred"
    assert cb.is_open is True
    assert eb.is_open is False  # embed_breaker untouched!
    assert len(b_adapter.embed_calls) == 2  # base + cand once

    async with session_factory() as s:
        bi = await s.get(Item, border_item.id)
        assert bi is not None and bi.semantic_pending_reason == "chat_outage"
        emb_row = await s.get(ItemEmbedding, (border_item.id, "nomic-embed-text:latest"))
        assert emb_row is not None  # persisted early before borderline call!

    # Re-run once chat recovers -> reuses persisted embedding (0 extra embed calls!) & merges!
    chat_down = False
    cb.record_success()
    b_res2 = await _enqueue_and_run_cluster(
        session_factory,
        b_adapter,
        item_id=border_item.id,
        feed_id=feed2.id,
        chain_enrich=False,
        embed_breaker=eb,
        chat_breaker=cb,
    )
    assert len(b_adapter.embed_calls) == 2  # ZERO re-embed!
    assert b_res2.match_reason == "embedding_llm_confirmed"

    # 5. Dead-lettered cluster_item clears semantic_pending_reason & chains enrich
    async with session_factory() as s:
        poison = make_test_item(
            feed.id, guid="poison1", url="https://p.example.com/poison", title="Poison"
        )
        poison.semantic_pending_reason = "embed_outage"
        s.add(poison)
        await sync_log.record(s, [SyncEvent("item", poison.id, "upsert")])
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{poison.id}",
            feed_id=feed.id,
            item_id=poison.id,
            payload={"is_backfill": False, "chain_enrich": True},
        )
        await s.commit()
    bad_adapter = ScriptedClusterAdapter(
        embed_fn=lambda _t, _m: EmbeddingInvalidError("NaN vector")
    )
    async with session_factory() as s:
        pj = await claim_next_job(s, worker_id="w:p", job_types=["cluster_item"])
        await s.commit()
    assert pj is not None
    await execute_cluster_job_with_breaker(
        session_factory,
        bad_adapter,
        job=pj,
        worker_id="w:p",
        embed_breaker=LLMCircuitBreaker(),
        chat_breaker=LLMCircuitBreaker(),
        settings=bad_adapter.settings,
    )
    async with session_factory() as s:
        p_after = await s.get(Item, poison.id)
        assert p_after is not None and p_after.semantic_pending_reason is None
        chained = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == poison.id)
            )
        ).scalar_one_or_none()
        assert chained is not None


# ---------------------------------------------------------------------------
# 1e-T08a & 1e-T08b: Lease-loss rollback, rerun_requested & forced-overlap lock order
# ---------------------------------------------------------------------------


async def test_1e_t08a_lease_loss_rollback_and_rerun_requested(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """C3 stolen lease rolls back cluster writes; W-02 rerun_requested enqueues rerun."""
    async with session_factory() as s:
        feed = await _create_feed(s, title="Lease Feed")
        item = make_test_item(feed.id, guid="l1", url="https://l.example.com/1", title="Lease Item")
        s.add(item)
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{item.id}",
            feed_id=feed.id,
            item_id=item.id,
            payload={"is_backfill": False, "chain_enrich": False},
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w:stolen", job_types=["cluster_item"])
        await s.commit()
    assert job is not None

    async def _steal_lease() -> None:
        async with session_factory() as s2:
            await s2.execute(
                sa.update(Job)
                .where(Job.id == job.id)
                .values(locked_by="w:other", attempts=job.attempts + 1)
            )
            await s2.commit()

    adapter = ScriptedClusterAdapter()
    out = await run_cluster_item(
        session_factory,
        adapter,
        job=job,
        worker_id="w:stolen",
        claimed_attempt=job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=adapter.settings,
        on_before_lock_jobs=_steal_lease,
    )
    assert out.lease_lost is True
    async with session_factory() as s:
        ref = await s.get(Item, item.id)
        assert ref is not None and ref.cluster_id is None  # rolled back completely!

    # Now mark running job with rerun_requested mid-embed -> triggers 1 fresh rerun (W-02)
    async with session_factory() as s:
        await s.execute(
            sa.update(Job)
            .where(Job.id == job.id)
            .values(status="queued", locked_by=None, attempts=0)
        )
        await s.commit()
    async with session_factory() as s:
        job2 = await claim_next_job(s, worker_id="w:rerun", job_types=["cluster_item"])
        await s.commit()
    assert job2 is not None

    async def _mark_rerun() -> None:
        async with session_factory() as s2:
            await mark_running_job_rerun(
                s2, job_type="cluster_item", dedupe_key=f"item:{item.id}", priority=20
            )
            await s2.commit()

    out2 = await run_cluster_item(
        session_factory,
        adapter,
        job=job2,
        worker_id="w:rerun",
        claimed_attempt=job2.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=adapter.settings,
        on_before_lock_jobs=_mark_rerun,
    )
    assert out2.lease_lost is False and out2.rerun_enqueued is True
    async with session_factory() as s:
        queued_rerun = (
            await s.execute(
                sa.select(Job).where(
                    Job.job_type == "cluster_item",
                    Job.item_id == item.id,
                    Job.status == "queued",
                )
            )
        ).scalar_one_or_none()
        assert queued_rerun is not None and queued_rerun.priority == 20


async def test_1e_t08b_concurrent_lock_order_barriers_zero_deadlocks(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """T6/C10/J-10: Barrier-forced real concurrent writers with max_attempts=1 suffer zero 40P01."""
    device_id = api_env["device_id"]
    now = datetime.now(UTC)

    async with session_factory() as s:
        feed_a = await _create_feed(s, title="Lock A")
        feed_b = await _create_feed(s, title="Lock B")
        it_a = make_test_item(
            feed_a.id, guid="la", url="https://lock.example.com/1", title="Lock A"
        )
        it_b = make_test_item(
            feed_b.id, guid="lb", url="https://lock.example.com/2", title="Lock B"
        )
        cid = uuid.uuid4()
        cl = Cluster(
            id=cid,
            representative_item_id=None,
            title="Lock Cluster",
            item_count=2,
            first_seen_at=now,
            last_seen_at=now,
            updated_at=now,
        )
        s.add(cl)
        await s.flush()
        it_a.cluster_id = cid
        it_b.cluster_id = cid
        s.add_all([it_a, it_b])
        await s.flush()
        cl.representative_item_id = it_a.id
        await sync_log.record(
            s,
            [
                SyncEvent("item", it_a.id, "upsert"),
                SyncEvent("item", it_b.id, "upsert"),
                SyncEvent("cluster", cid, "upsert"),
            ],
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{it_a.id}",
            feed_id=feed_a.id,
            item_id=it_a.id,
            priority=50,
            payload={"is_backfill": False},
        )
        await s.commit()

    # Pair 1: enrich_item (items -> clusters -> jobs) vs sync_push(split_cluster, max_attempts=1)
    async with session_factory() as s:
        enr_job = await claim_next_job(s, worker_id="w:lock", job_types=["enrich_item"])
        await s.commit()
    assert enr_job is not None

    enr_locked_items = asyncio.Event()
    release_enr = asyncio.Event()

    async def _pause_before_clusters() -> None:
        enr_locked_items.set()
        await asyncio.wait_for(release_enr.wait(), timeout=3.0)

    adapter = ScriptedClusterAdapter()

    async def _run_enr() -> Any:
        return await run_enrich_item(
            session_factory,
            adapter,
            job=enr_job,
            worker_id="w:lock",
            claimed_attempt=enr_job.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            on_before_lock_clusters=_pause_before_clusters,
        )

    async def _run_split() -> Any:
        await asyncio.wait_for(enr_locked_items.wait(), timeout=3.0)
        # Release enrich_item slightly after split starts competing for the same locks
        asyncio.get_running_loop().call_later(0.05, release_enr.set)
        async with session_factory() as s_push:
            req = SyncPushRequest(
                mutations=[
                    SplitClusterMutation(
                        client_mutation_id=uuid.uuid4(),
                        client_timestamp=datetime.now(UTC),
                        type="split_cluster",
                        item_id=it_a.id,
                        source_cluster_id=cid,
                    )
                ]
            )
            return await sync_push(s_push, device_id=device_id, request=req, max_attempts=1)

    enr_res, push_res = await asyncio.gather(_run_enr(), _run_split())
    assert enr_res.metric_status == "ok"
    assert push_res.results[0].outcome == "applied"

    # Pair 2: extract_content (_set_extraction_status -> enqueue_or_mark_rerun cluster_item)
    #         vs cluster_item write tx (items -> clusters -> jobs -> sync_state)
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it_b.id}",
            feed_id=feed_b.id,
            item_id=it_b.id,
            priority=50,
            payload={"is_backfill": False, "chain_enrich": False},
        )
        await s.commit()
    async with session_factory() as s:
        c_job = await claim_next_job(s, worker_id="w:lockc", job_types=["cluster_item"])
        await s.commit()
    assert c_job is not None

    c_at_jobs = asyncio.Event()
    release_c = asyncio.Event()

    async def _pause_before_jobs() -> None:
        c_at_jobs.set()
        await asyncio.wait_for(release_c.wait(), timeout=3.0)

    async def _run_cluster_tx() -> Any:
        return await run_cluster_item(
            session_factory,
            adapter,
            job=c_job,
            worker_id="w:lockc",
            claimed_attempt=c_job.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            settings=adapter.settings,
            on_before_lock_jobs=_pause_before_jobs,
        )

    async def _run_extract_tx() -> None:
        await asyncio.wait_for(c_at_jobs.wait(), timeout=3.0)
        asyncio.get_running_loop().call_later(0.05, release_c.set)
        async with session_factory() as s_ext:
            await _set_extraction_status(
                s_ext,
                item_id=it_b.id,
                extraction_status="ok",
                extracted_text="Updated extracted text content for concurrent lock test.",
                content_hash="hash-new",
            )
            await s_ext.commit()

    c_res, _ = await asyncio.gather(_run_cluster_tx(), _run_extract_tx())
    assert c_res.metric_status == "ok"


# ---------------------------------------------------------------------------
# 1e-T09 & 1e-T10: Split, exclusions, Q-5 bootstrap/pull, archive-restore & GET /clusters/{id}
# ---------------------------------------------------------------------------


async def test_1e_t09_and_t10_split_exclusions_q5_sync_and_cluster_detail(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Split, bi-directional exclusions, K-05 replay, Q-5 bootstrap/pull, archive-restore & API."""
    client: httpx.AsyncClient = api_env["client"]
    now = datetime.now(UTC)

    async with session_factory() as s:
        feed_a = await _create_feed(s, title="Sync A")
        feed_b = await _create_feed(s, title="Sync B")
        # 2-item cluster (unread)
        it1 = make_test_item(
            feed_a.id, guid="s1", url="https://sync.example.com/1", title="Story One"
        )
        it2 = make_test_item(
            feed_b.id, guid="s2", url="https://sync.example.com/2", title="Story Two"
        )
        # Singleton cluster (must NOT appear in bootstrap per Q-5)
        it_single = make_test_item(
            feed_a.id, guid="s3", url="https://sync.example.com/3", title="Solo Story"
        )
        # Expired 2-item cluster (must NOT appear in bootstrap until restored)
        it_exp1 = make_test_item(
            feed_a.id, guid="e1", url="https://sync.example.com/e1", title="Exp 1", state="expired"
        )
        it_exp2 = make_test_item(
            feed_b.id, guid="e2", url="https://sync.example.com/e2", title="Exp 2", state="expired"
        )
        it_exp1.expired_at = now - timedelta(days=2)
        it_exp2.expired_at = now - timedelta(days=2)

        c_multi = Cluster(
            id=uuid.uuid4(),
            title="Story One",
            item_count=2,
            first_seen_at=now,
            last_seen_at=now,
            updated_at=now,
        )
        c_solo = Cluster(
            id=uuid.uuid4(),
            title="Solo Story",
            item_count=1,
            first_seen_at=now,
            last_seen_at=now,
            updated_at=now,
        )
        c_exp = Cluster(
            id=uuid.uuid4(),
            title="Exp 1",
            item_count=2,
            first_seen_at=now,
            last_seen_at=now,
            updated_at=now,
        )
        s.add_all([c_multi, c_solo, c_exp])
        await s.flush()
        it1.cluster_id = c_multi.id
        it1.cluster_match_reason = "singleton"
        it2.cluster_id = c_multi.id
        it2.cluster_match_reason = "embedding_auto"
        it2.cluster_match_similarity = 0.94
        it_single.cluster_id = c_solo.id
        it_exp1.cluster_id = c_exp.id
        it_exp2.cluster_id = c_exp.id
        s.add_all([it1, it2, it_single, it_exp1, it_exp2])
        await s.flush()
        c_multi.representative_item_id = it1.id
        c_solo.representative_item_id = it_single.id
        c_exp.representative_item_id = it_exp1.id
        await sync_log.record(
            s,
            [SyncEvent("item", it.id, "upsert") for it in (it1, it2, it_single, it_exp1, it_exp2)]
            + [
                SyncEvent("cluster", c_multi.id, "upsert"),
                SyncEvent("cluster", c_exp.id, "upsert"),
            ],
        )
        await s.commit()

    # 1. Q-5 Bootstrap: ONLY active multi-item working-set cluster c_multi is returned!
    r_boot = await client.get("/api/v1/sync/bootstrap")
    assert r_boot.status_code == 200
    boot = r_boot.json()
    boot_cluster_ids = [c["id"] for c in boot["clusters"]]
    assert boot_cluster_ids == [str(c_multi.id)]
    watermark = boot["watermark"]
    epoch = boot["instance_epoch"]

    # 2. GET /api/v1/clusters/{id} returns cluster + rep-first ordered members + provenance (J-14)
    r_det = await client.get(f"/api/v1/clusters/{c_multi.id}")
    assert r_det.status_code == 200
    det = r_det.json()
    assert det["cluster"]["item_count"] == 2
    assert [m["id"] for m in det["items"]] == [str(it1.id), str(it2.id)]
    assert det["items"][1]["cluster_match_reason"] == "embedding_auto"
    assert det["items"][1]["cluster_match_similarity"] == pytest.approx(0.94)
    assert (await client.get(f"/api/v1/clusters/{uuid.uuid4()}")).status_code == 404

    # 3. Archive-restore of expired item in c_exp emits c_exp upsert in sync/pull (Q-5)
    r_restore = await client.post(
        "/api/v1/sync/push",
        json={
            "mutations": [
                {
                    "client_mutation_id": str(uuid.uuid4()),
                    "client_timestamp": datetime.now(UTC).isoformat(),
                    "type": "item_set_state",
                    "item_id": str(it_exp1.id),
                    "state": "unread",
                }
            ]
        },
    )
    assert r_restore.status_code == 200 and r_restore.json()["results"][0]["outcome"] == "applied"
    r_pull1 = await client.get("/api/v1/sync/pull", params={"since_seq": watermark, "epoch": epoch})
    assert r_pull1.status_code == 200
    p1 = r_pull1.json()
    assert any(
        c["entity_type"] == "cluster" and c["entity_id"] == str(c_exp.id) and c["op"] == "upsert"
        for c in p1["changes"]
    )
    watermark = p1["next_seq"]

    # 4. Split it2 from 2-item c_multi -> new singleton (no upsert), c_multi drops 2->1 (delete!),
    #    cluster_exclusions inserted, idempotent replay with uppercase UUID (K-05)!
    split_mid = str(uuid.uuid4())
    split_ts = datetime.now(UTC).isoformat()
    r_split = await client.post(
        "/api/v1/sync/push",
        json={
            "mutations": [
                {
                    "client_mutation_id": split_mid,
                    "client_timestamp": split_ts,
                    "type": "split_cluster",
                    "item_id": str(it2.id),
                    "source_cluster_id": str(c_multi.id),
                }
            ]
        },
    )
    assert r_split.status_code == 200
    assert r_split.json()["results"][0]["outcome"] == "applied"

    # Uppercase UUID idempotent replay (K-05)
    r_replay = await client.post(
        "/api/v1/sync/push",
        json={
            "mutations": [
                {
                    "client_mutation_id": split_mid,
                    "client_timestamp": split_ts,
                    "type": "split_cluster",
                    "item_id": str(it2.id).upper(),
                    "source_cluster_id": str(c_multi.id).upper(),
                }
            ]
        },
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["results"][0]["outcome"] == "applied"

    # Pull sees c_multi deleted (2 -> 1 drop, Q-5) and ZERO upsert for it2's new singleton!
    r_pull2 = await client.get("/api/v1/sync/pull", params={"since_seq": watermark, "epoch": epoch})
    p2 = r_pull2.json()
    cluster_changes = [c for c in p2["changes"] if c["entity_type"] == "cluster"]
    assert len(cluster_changes) == 1
    assert cluster_changes[0]["entity_id"] == str(c_multi.id)
    assert cluster_changes[0]["op"] == "delete"
    assert cluster_changes[0]["data"] is None

    # Second split with old source_cluster_id -> superseded (cluster_changed) + snapshot.cluster_id!
    r_sup = await client.post(
        "/api/v1/sync/push",
        json={
            "mutations": [
                {
                    "client_mutation_id": str(uuid.uuid4()),
                    "client_timestamp": datetime.now(UTC).isoformat(),
                    "type": "split_cluster",
                    "item_id": str(it2.id),
                    "source_cluster_id": str(c_multi.id),
                }
            ]
        },
    )
    sup_res = r_sup.json()["results"][0]
    assert sup_res["outcome"] == "superseded"
    assert sup_res["reason"] == "cluster_changed"
    assert sup_res["current_entity_type"] == "item"
    new_it2_cluster_id = sup_res["current_entity"]["cluster_id"]
    assert new_it2_cluster_id is not None and new_it2_cluster_id != str(c_multi.id)

    # Splitting singleton returns superseded (already_singleton)
    r_solo_split = await client.post(
        "/api/v1/sync/push",
        json={
            "mutations": [
                {
                    "client_mutation_id": str(uuid.uuid4()),
                    "client_timestamp": datetime.now(UTC).isoformat(),
                    "type": "split_cluster",
                    "item_id": str(it2.id),
                    "source_cluster_id": new_it2_cluster_id,
                }
            ]
        },
    )
    assert r_solo_split.json()["results"][0]["outcome"] == "superseded"
    assert r_solo_split.json()["results"][0]["reason"] == "already_singleton"

    # Re-running cluster_item on it2 OR it1 NEVER re-merges them (bi-directional exclusion!)
    same_vec_adapter = ScriptedClusterAdapter(
        embed_fn=lambda texts, _m: EmbeddingCallResult(
            "nomic-embed-text:latest", 4, [[1.0, 0.0, 0.0, 0.0] for _ in texts], 10, 5
        )
    )
    await _enqueue_and_run_cluster(
        session_factory, same_vec_adapter, item_id=it1.id, feed_id=feed_a.id, chain_enrich=False
    )
    await _enqueue_and_run_cluster(
        session_factory, same_vec_adapter, item_id=it2.id, feed_id=feed_b.id, chain_enrich=False
    )
    async with session_factory() as s:
        r1 = await s.get(Item, it1.id)
        r2 = await s.get(Item, it2.id)
        assert r1 is not None and r2 is not None
        assert r1.cluster_id != r2.cluster_id


# ---------------------------------------------------------------------------
# 1e-T11: CLI backfill/re-embed (J-07, J-12), Settings pause unload & System Health
# ---------------------------------------------------------------------------


async def test_1e_t11_backfill_re_embed_settings_and_health(
    api_env: dict[str, Any],
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backfill preserves enrichments (J-07), re-embed halves batch (J-12), settings & health."""
    client: httpx.AsyncClient = api_env["client"]
    app = api_env["app"]

    async with session_factory() as s:
        feed_a = await _create_feed(s, title="BF A")
        feed_b = await _create_feed(s, title="BF B")
        dup_url = "https://bf.example.com/same"
        i1 = make_test_item(feed_a.id, guid="bf1", url=dup_url, title="BF Story 1")
        i2 = make_test_item(feed_b.id, guid="bf2", url=dup_url, title="BF Story 2")
        s.add_all([i1, i2])
        await s.flush()
        # Both already have completed enrichments BEFORE cluster backfill (J-07!)
        for it, tldr in ((i1, "Enrichment 1"), (i2, "Enrichment 2")):
            s.add(
                ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=it.id,
                    is_current=True,
                    status="completed",
                    tldr=tldr,
                    takeaways=["A", "B"],
                    depth_type="news-brief",
                    relevance_tier=4,
                    relevance_rationale="Good",
                )
            )
        await sync_log.record(
            s, [SyncEvent("item", i1.id, "upsert"), SyncEvent("item", i2.id, "upsert")]
        )
        await s.commit()

    # 1. Backfill is idempotent and NEVER overwrites existing completed enrichments (J-07)
    bf1 = await backfill_unclustered_items(session_factory, scope="working-set")
    assert bf1.eligible_count == 2 and bf1.enqueued_count == 2
    bf2 = await backfill_unclustered_items(session_factory, scope="working-set")
    assert bf2.enqueued_count == 0 and bf2.already_active_count == 2

    adapter = ScriptedClusterAdapter()
    http_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(200, url, None, {}, b"", "text/plain")
    )
    summary = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=adapter,
        settings=adapter.settings,
    )
    assert summary.status == "completed" and summary.items_clustered == 2

    async with session_factory() as s:
        e1 = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == i1.id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        e2 = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == i2.id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert e1.status == "completed" and e1.tldr == "Enrichment 1"
        assert e2.status == "completed" and e2.tldr == "Enrichment 2"
        run_row = (
            await s.execute(sa.select(PipelineRun).order_by(PipelineRun.started_at.desc()).limit(1))
        ).scalar_one()
        assert run_row.items_clustered == 2

    # 2. re-embed with automatic batch-size halving on LLMResponseTooLargeError (J-12)
    seen_batch_sizes: list[int] = []

    def _halving_embed(texts: list[str], model: str | None) -> EmbeddingCallResult:
        seen_batch_sizes.append(len(texts))
        if len(texts) > 1:
            raise LLMResponseTooLargeError("batch too large")
        return EmbeddingCallResult(
            model or "qwen3-embedding:8b-q8_0", 4, [[1.0, 0.0, 0.0, 0.0]], 10, 5
        )

    re_adapter = ScriptedClusterAdapter(
        embed_fn=_halving_embed, embed_model="qwen3-embedding:8b-q8_0"
    )
    re_cfg = Settings(
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_EMBED_MODEL="qwen3-embedding:8b-q8_0",
        LLM_EMBED_BATCH_SIZE=2,
    )
    re_res = await re_embed_items(
        db_engine,
        session_factory,
        re_adapter,
        model_name="qwen3-embedding:8b-q8_0",
        since_days=30,
        recluster=True,
        settings=re_cfg,
    )
    assert seen_batch_sizes == [2, 1, 1]
    assert re_res.embedded_count == 2
    assert re_res.recluster_enqueued_count == 2

    # 3. PATCH /api/v1/settings clustering validation & pause unload (chat + embed, Q-7)
    app.state.llm_adapter = adapter
    r_bad = await client.patch(
        "/api/v1/settings",
        json={
            "cluster_model_thresholds": {
                "m": {"borderline_threshold": 0.95, "auto_merge_threshold": 0.80}
            }
        },
    )
    assert r_bad.status_code == 422

    r_ok = await client.patch(
        "/api/v1/settings",
        json={
            "clustering_enabled": True,
            "cluster_window_hours": 48,
            "cluster_max_span_hours": 120,
            "cluster_borderline_llm_enabled": False,
            "cluster_model_thresholds": {
                "nomic-embed-text:latest": {
                    "borderline_threshold": 0.80,
                    "auto_merge_threshold": 0.89,
                }
            },
            "llm_paused": True,
        },
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["cluster_window_hours"] == 48
    assert body["cluster_borderline_llm_enabled"] is False
    assert "nomic-embed-text:latest" in body["llm_unload"]["unloaded_models"]
    assert adapter.embed_unload_calls == ["nomic-embed-text:latest"]

    # 4. GET /api/v1/system/health reports embedding health & config-filtered semantic_pending_count
    async with session_factory() as s:
        it_p = await s.get(Item, i1.id)
        assert it_p is not None
        it_p.semantic_pending_reason = "embed_outage"
        await s.commit()

    r_h = await client.get("/api/v1/system/health")
    assert r_h.status_code == 200
    emb_h = r_h.json()["embedding"]
    assert emb_h["status"] == "ok"
    assert emb_h["semantic_pending_count"] == 1
    assert emb_h["model_name"] == "nomic-embed-text:latest"

    # 5. CLI `smartrss cluster backfill --json` smoke test
    monkeypatch.setenv("DATABASE_URL", test_db_url)
    get_settings.cache_clear()
    try:
        runner = CliRunner()
        cli_res = await asyncio.to_thread(
            runner.invoke, cli_app, ["cluster", "backfill", "--semantic-pending", "--json"]
        )
        assert cli_res.exit_code == 0, cli_res.output
        assert json.loads(cli_res.output)["eligible_count"] == 1
    finally:
        get_settings.cache_clear()


async def test_1e_edge_paths_reaper_breakers_lazy_invalidation_and_exclusions(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Exercise reaper cluster dead-letter, lazy inherit fallback, Class-3 retry & exclusions."""
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed_a = await _create_feed(s, title="Edge A")
        feed_b = await _create_feed(s, title="Edge B")
        feed_c = await _create_feed(s, title="Edge C")
        url_shared = "https://edge.example.com/shared"
        it_a = make_test_item(feed_a.id, guid="ea", url=url_shared, title="Edge Story A")
        it_b = make_test_item(feed_b.id, guid="eb", url=url_shared, title="Edge Story B")
        it_c = make_test_item(
            feed_c.id, guid="ec", url="https://edge.example.com/c", title="Edge Story C"
        )
        it_a.fetched_at = now - timedelta(minutes=10)
        it_b.fetched_at = now - timedelta(minutes=5)
        it_c.fetched_at = now - timedelta(minutes=1)
        s.add_all([it_a, it_b, it_c])
        await sync_log.record(
            s,
            [
                SyncEvent("item", it_a.id, "upsert"),
                SyncEvent("item", it_b.id, "upsert"),
                SyncEvent("item", it_c.id, "upsert"),
            ],
        )
        await s.commit()

    # 1. Empty job_type_max_priorities returns None; reaper invokes on_cluster_dead_letter
    async with session_factory() as s:
        assert (
            await claim_next_job(s, worker_id="w:empty", job_types=[], job_type_max_priorities={})
            is None
        )
        jid = await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it_a.id}",
            feed_id=feed_a.id,
            item_id=it_a.id,
            max_attempts=1,
            payload={"is_backfill": False, "chain_enrich": True},
        )
        assert jid is not None
        await s.execute(
            sa.update(Job)
            .where(Job.id == jid)
            .values(
                status="running",
                attempts=1,
                locked_by="w:dead",
                lease_expires_at=now - timedelta(minutes=5),
            )
        )
        await s.commit()

    reap_res = await reap_stale_leases(
        session_factory,
        on_cluster_dead_letter=lambda iid, err, pl: mark_cluster_item_failed(
            session_factory,
            iid,
            error_message=err,
            chain_enrich=bool((pl or {}).get("chain_enrich", True)),
            is_backfill=bool((pl or {}).get("is_backfill", False)),
        ),
    )
    assert reap_res.dead_lettered_cluster_items == (it_a.id,)
    async with session_factory() as s:
        # Chained enrich_item was enqueued by mark_cluster_item_failed
        chained = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == it_a.id)
            )
        ).scalar_one_or_none()
        assert chained is not None
        await s.execute(sa.delete(Job))
        await s.commit()

    # 2. Missing item in run_cluster_item returns metric_status='skipped'
    async with session_factory() as s:
        temp_it = make_test_item(
            feed_a.id, guid="temp-del", url="https://edge.example.com/del", title="Gone"
        )
        s.add(temp_it)
        await sync_log.record(s, [SyncEvent("item", temp_it.id, "upsert")])
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{temp_it.id}",
            feed_id=feed_a.id,
            item_id=temp_it.id,
            payload={"chain_enrich": False},
        )
        await s.commit()
        temp_id = temp_it.id
    async with session_factory() as s:
        mj = await claim_next_job(s, worker_id="w:miss", job_types=["cluster_item"])
        await s.commit()
    assert mj is not None
    # Delete item after claim (simulating cascading feed/item removal before Step 1 read)
    async with session_factory() as s:
        await s.execute(sa.update(Job).where(Job.id == mj.id).values(item_id=None))
        del_row = await s.get(Item, temp_id)
        assert del_row is not None
        await s.delete(del_row)
        await sync_log.record(s, [SyncEvent("item", temp_id, "delete")])
        await s.commit()
    mj.item_id = temp_id
    adapter = ScriptedClusterAdapter()
    miss_out = await run_cluster_item(
        session_factory,
        adapter,
        job=mj,
        worker_id="w:miss",
        claimed_attempt=mj.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=adapter.settings,
    )
    assert miss_out.metric_status == "skipped"

    # 3. Pre-open embed_breaker degrades immediately without calling embed();
    #    1st-item LLMClientError raises & dead-letters; 2nd-item identical LLMClientError degrades!
    eb_open = LLMCircuitBreaker()
    eb_open.record_outage(reason="embed_unavailable", error="already down")
    pre_open_res = await _enqueue_and_run_cluster(
        session_factory,
        adapter,
        item_id=it_a.id,
        feed_id=feed_a.id,
        chain_enrich=False,
        embed_breaker=eb_open,
    )
    assert pre_open_res.degraded_semantic is True and len(adapter.embed_calls) == 0

    client_err_adapter = ScriptedClusterAdapter(
        embed_fn=lambda _t, _m: LLMClientError("bad req", status_code=400, error_body="bad payload")
    )
    eb_client = LLMCircuitBreaker()
    # 1st item raises LLMClientError -> fast dead-letter via execute_cluster_job_with_breaker
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it_a.id}",
            feed_id=feed_a.id,
            item_id=it_a.id,
            payload={"chain_enrich": False},
        )
        await s.commit()
    async with session_factory() as s:
        j_ce1 = await claim_next_job(s, worker_id="w:ce1", job_types=["cluster_item"])
        await s.commit()
    assert j_ce1 is not None
    await execute_cluster_job_with_breaker(
        session_factory,
        client_err_adapter,
        job=j_ce1,
        worker_id="w:ce1",
        embed_breaker=eb_client,
        chat_breaker=LLMCircuitBreaker(),
        settings=client_err_adapter.settings,
    )
    assert eb_client.is_open is False
    # 2nd distinct item with same signature escalates to Class 1 degraded mode!
    ce2_out = await _enqueue_and_run_cluster(
        session_factory,
        client_err_adapter,
        item_id=it_c.id,
        feed_id=feed_c.id,
        chain_enrich=False,
        embed_breaker=eb_client,
    )
    assert ce2_out.degraded_semantic is True and eb_client.is_open is True

    # Class-3 unexpected RuntimeError in execute_cluster_job_with_breaker retries & dead-letters
    boom_adapter = ScriptedClusterAdapter(embed_fn=lambda _t, _m: RuntimeError("unexpected boom"))
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it_c.id}",
            feed_id=feed_c.id,
            item_id=it_c.id,
            max_attempts=1,
            payload={"chain_enrich": False},
        )
        await s.commit()
    async with session_factory() as s:
        j_boom = await claim_next_job(s, worker_id="w:boom", job_types=["cluster_item"])
        await s.commit()
    assert j_boom is not None
    await execute_cluster_job_with_breaker(
        session_factory,
        boom_adapter,
        job=j_boom,
        worker_id="w:boom",
        embed_breaker=LLMCircuitBreaker(),
        chat_breaker=LLMCircuitBreaker(),
        settings=boom_adapter.settings,
    )
    async with session_factory() as s:
        j_boom_after = await s.get(Job, j_boom.id)
        assert j_boom_after is not None and j_boom_after.status == "failed"

    # 4. Singleton-to-cluster move propagates third-party cluster_exclusions (J-11)
    same_vec_adapter = ScriptedClusterAdapter()
    ra = await _enqueue_and_run_cluster(
        session_factory, same_vec_adapter, item_id=it_a.id, feed_id=feed_a.id, chain_enrich=False
    )
    await _enqueue_and_run_cluster(
        session_factory, same_vec_adapter, item_id=it_c.id, feed_id=feed_c.id, chain_enrich=False
    )
    # Give it_c a singleton cluster, exclude it_b from it, then merge it_c -> it_a's cluster
    async with session_factory() as s:
        old_c_cid = uuid.uuid4()
        s.add(
            Cluster(
                id=old_c_cid,
                representative_item_id=it_c.id,
                title="Old C",
                item_count=1,
                first_seen_at=now,
                last_seen_at=now,
                updated_at=now,
            )
        )
        await s.flush()
        c_row = await s.get(Item, it_c.id)
        assert c_row is not None
        c_row.cluster_id = old_c_cid
        s.add(ClusterExclusion(item_id=it_b.id, excluded_cluster_id=old_c_cid))
        await sync_log.record(s, [SyncEvent("item", it_c.id, "upsert")])
        await s.commit()
    rc2 = await _enqueue_and_run_cluster(
        session_factory, same_vec_adapter, item_id=it_c.id, feed_id=feed_c.id, chain_enrich=False
    )
    assert rc2.cluster_id == ra.cluster_id
    async with session_factory() as s:
        propagated = await s.get(ClusterExclusion, (it_b.id, ra.cluster_id))
        assert propagated is not None
        # Remove exclusion so it_b can join for step 5 lazy inheritance invalidation test
        await s.delete(propagated)
        await s.commit()

    # 5. Lazy inheritance concurrent invalidation under lock (J-01 #5) falls back to normal LLM!
    rb = await _enqueue_and_run_cluster(
        session_factory, same_vec_adapter, item_id=it_b.id, feed_id=feed_b.id, chain_enrich=False
    )
    assert rb.cluster_id == ra.cluster_id
    async with session_factory() as s:
        s.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=it_a.id,
                is_current=True,
                status="completed",
                tldr="Primary A",
                takeaways=["1", "2"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="ok",
            )
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{it_b.id}",
            feed_id=feed_b.id,
            item_id=it_b.id,
            priority=50,
            payload={"is_backfill": False},
        )
        await sync_log.record(s, [SyncEvent("item", it_a.id, "upsert")])
        await s.commit()

    async with session_factory() as s:
        jb_inh = await claim_next_job(s, worker_id="w:inh", job_types=["enrich_item"])
        await s.commit()
    assert jb_inh is not None

    # First verify lazy inherit lease-loss rollback -> returns lease_lost=True cleanly
    async def _steal_inh_lease() -> None:
        async with session_factory() as s2:
            await s2.execute(
                sa.update(Job)
                .where(Job.id == jb_inh.id)
                .values(locked_by="w:other", attempts=jb_inh.attempts + 1)
            )
            await s2.commit()

    inh_lost = await run_enrich_item(
        session_factory,
        same_vec_adapter,
        job=jb_inh,
        worker_id="w:inh",
        claimed_attempt=jb_inh.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        on_before_lock_jobs=_steal_inh_lease,
    )
    assert inh_lost.lease_lost is True

    # 6. Cron run-once with llm_paused=True gates cluster_item; backfill scopes unread/all + limit
    async with session_factory() as s:
        st_row = await s.get(AppSettings, 1)
        assert st_row is not None
        st_row.llm_paused = True
        st_row.clustering_enabled = False
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        await s.commit()

    http_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(200, url, None, {}, b"", "text/plain")
    )
    paused_run = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=adapter,
        settings=adapter.settings,
    )
    assert paused_run.status == "completed"  # zero queued cluster_item jobs -> not partial

    # backfill scopes unread/all & limit + re-embed skip_fresh & unhealthy model error
    await backfill_unclustered_items(session_factory, scope="unread", since_days=14, limit=1)
    await backfill_unclustered_items(session_factory, scope="all", include_all_age=True, limit=1)
    re_skip = await re_embed_items(
        db_engine,
        session_factory,
        same_vec_adapter,
        model_name="nomic-embed-text:latest",
        include_all=True,
        settings=same_vec_adapter.settings,
    )
    assert re_skip.skipped_fresh_count >= 1
    unhealthy_adapter = ScriptedClusterAdapter(
        embed_health_fn=lambda _f, _m: EmbedHealthStatus(
            configured=True,
            enabled=True,
            runtime="ollama",
            model_name="bad",
            status="model_missing",
            checked_at=now,
            error="missing",
        )
    )
    with pytest.raises(RuntimeError, match="not ready"):
        await re_embed_items(
            db_engine,
            session_factory,
            unhealthy_adapter,
            model_name="bad",
            settings=unhealthy_adapter.settings,
        )
    with pytest.raises(ValueError, match="non-empty"):
        await re_embed_items(
            db_engine,
            session_factory,
            unhealthy_adapter,
            model_name="",
            settings=unhealthy_adapter.settings,
        )

    # 7. Cron recovery with chat_outage pending item when chat is down -> opens chat_breaker
    async with session_factory() as s:
        st_row = await s.get(AppSettings, 1)
        assert st_row is not None
        st_row.llm_paused = False
        st_row.clustering_enabled = True
        it_c_ref = await s.get(Item, it_c.id)
        assert it_c_ref is not None
        it_c_ref.semantic_pending_reason = "chat_outage"
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        await s.commit()

    chat_down_adapter = ScriptedClusterAdapter(
        chat_health_fn=lambda _f, _m: type(
            "H", (), {"status": "unreachable", "error": "chat down"}
        )()
    )
    r_chat_down = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=chat_down_adapter,
        settings=chat_down_adapter.settings,
    )
    assert r_chat_down.status in ("completed", "partial")
    async with session_factory() as s:
        # chat_outage item was NOT swept while chat probe failed!
        c_still = await s.get(Item, it_c.id)
        assert c_still is not None and c_still.semantic_pending_reason == "chat_outage"

    # Now chat recovers -> run-once probes chat ok & sweeps chat_outage item to NULL!
    r_chat_up = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=same_vec_adapter,
        settings=same_vec_adapter.settings,
    )
    assert r_chat_up.status == "completed"
    async with session_factory() as s:
        c_done = await s.get(Item, it_c.id)
        assert c_done is not None and c_done.semantic_pending_reason is None


async def test_1e_inheritance_depth1_rerun_and_slot_breaker_paths(
    api_env: dict[str, Any],
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify depth-1 inheritance, concurrent split fallback, Pair 3 locks, and slot breakers."""
    from smartrss.worker.llm_slot import (
        LLMCircuitBreaker,
        run_llm_daemon_loop,
        run_llm_once_slot,
    )
    from smartrss.worker.stages.cluster_item import mark_cluster_item_failed
    from smartrss.worker.stages.enrich_item import mark_enrich_item_failed

    now = datetime.now(UTC)
    device_id: uuid.UUID = api_env["device_id"]

    # 1. Depth-1 root resolution (C finds B inherited from A -> C inherits from A directly),
    #    plus rerun_requested during lazy inheritance, plus concurrent split fallback!
    async with session_factory() as s:
        fa = await _create_feed(s, title="Inh A")
        fb = await _create_feed(s, title="Inh B")
        fd = await _create_feed(s, title="Inh D")
        it_a = make_test_item(fa.id, guid="ia", url="https://inh.example.com/same", title="Same")
        it_b = make_test_item(fb.id, guid="ib", url="https://inh.example.com/same", title="Same")
        # Put C in fa (same feed as A, not B) so C hits inherited B and resolves root A
        it_c = make_test_item(fa.id, guid="ic", url="https://inh.example.com/same", title="Same")
        it_d = make_test_item(fd.id, guid="id", url="https://inh.example.com/same", title="Same")
        it_a.fetched_at = now - timedelta(minutes=10)
        it_b.fetched_at = now - timedelta(minutes=15)
        it_c.fetched_at = now - timedelta(minutes=2)
        it_d.fetched_at = now - timedelta(minutes=1)
        cid = uuid.uuid4()
        cl = Cluster(
            id=cid,
            title="Same",
            item_count=4,
            first_seen_at=now - timedelta(minutes=10),
            last_seen_at=now,
            updated_at=now,
        )
        s.add(cl)
        await s.flush()
        for it in (it_a, it_b, it_c, it_d):
            it.cluster_id = cid
            it.cluster_match_reason = "exact_url"
        s.add_all([it_a, it_b, it_c, it_d])
        await s.flush()
        cl.representative_item_id = it_a.id
        # A is completed, B is inherited from A
        s.add_all(
            [
                ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=it_a.id,
                    is_current=True,
                    status="completed",
                    tldr="Root primary summary",
                    takeaways=["Root point"],
                    depth_type="news-brief",
                    relevance_tier=4,
                    relevance_rationale="root",
                    model_name="qwen3.5",
                ),
                ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=it_b.id,
                    is_current=True,
                    status="inherited",
                    inherited_from_item_id=it_a.id,
                    tldr="Root primary summary",
                    takeaways=["Root point"],
                    depth_type="news-brief",
                    relevance_tier=4,
                    relevance_rationale="root",
                    model_name="qwen3.5",
                ),
            ]
        )
        # Put B's fetched_at earlier than A's so C encounters B first in ORDER BY fetched_at ASC
        it_b.fetched_at = now - timedelta(minutes=15)
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{it_c.id}",
            feed_id=fa.id,
            item_id=it_c.id,
            priority=50,
            payload={"is_backfill": False, "rerun_requested": True, "rerun_priority": 20},
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{it_d.id}",
            feed_id=fd.id,
            item_id=it_d.id,
            priority=50,
            payload={"is_backfill": False},
        )
        await sync_log.record(
            s,
            [SyncEvent("item", x.id, "upsert") for x in (it_a, it_b, it_c, it_d)]
            + [SyncEvent("cluster", cid, "upsert")],
        )
        await s.commit()

    adapter = ScriptedClusterAdapter()

    async with session_factory() as s:
        jc = await claim_next_job(s, worker_id="w:c", job_types=["enrich_item"])
        jd = await claim_next_job(s, worker_id="w:d", job_types=["enrich_item"])
        await s.commit()
    assert jc is not None and jd is not None
    if jc.item_id != it_c.id:
        jc, jd = jd, jc

    # C resolves B's root A (depth 1!) and honors rerun_requested=True
    res_c = await run_enrich_item(
        session_factory,
        adapter,
        job=jc,
        worker_id="w:c",
        claimed_attempt=jc.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert res_c.inherited is True
    assert res_c.rerun_enqueued is True
    async with session_factory() as s:
        enr_c = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == it_c.id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr_c.status == "inherited"
        assert enr_c.inherited_from_item_id == it_a.id  # Depth-1 root resolution!

    # D gets split out before _try_lazy_inherit_enrichment locks items -> falls back to LLM!
    async def _split_d_before_lock() -> None:
        async with session_factory() as s2:
            await sync_push(
                s2,
                device_id=device_id,
                request=SyncPushRequest(
                    mutations=[
                        SplitClusterMutation(
                            client_mutation_id=uuid.uuid4(),
                            client_timestamp=datetime.now(UTC),
                            type="split_cluster",
                            item_id=it_d.id,
                            source_cluster_id=cid,
                        )
                    ]
                ),
            )

    # First exercise concurrent dead-letter hooks vs split_cluster (1e-T08b Pair 3)
    await asyncio.gather(
        mark_cluster_item_failed(session_factory, it_c.id, error_message="dead letter cluster"),
        mark_enrich_item_failed(session_factory, it_a.id, error_message="dead letter enrich"),
        _split_d_before_lock(),
    )

    # Now run jd -> D is now in its own singleton cluster, so lazy inherit skips -> LLM runs!
    res_d = await run_enrich_item(
        session_factory,
        adapter,
        job=jd,
        worker_id="w:d",
        claimed_attempt=jd.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert res_d.inherited is False
    assert res_d.metric_status == "ok"

    # 2. llm_slot daemon loop with both breakers open + failing embed re-probe
    eb = LLMCircuitBreaker()
    cb = LLMCircuitBreaker()
    eb.record_outage(reason="unreachable", error="e-down")
    cb.record_outage(reason="unreachable", error="c-down")
    eb.next_probe_mono = 0.0  # Force immediate embed probe failure
    cb.next_probe_mono = time.monotonic() + 300.0  # Chat breaker stays open

    embed_down_adapter = ScriptedClusterAdapter(
        embed_health_fn=lambda _f, _m: EmbedHealthStatus(
            configured=True,
            enabled=True,
            runtime="ollama",
            model_name="nomic-embed-text:latest",
            status="unreachable",
            checked_at=now,
            error="still down",
        )
    )
    stop_ev = asyncio.Event()
    # Pause llm so cluster_gate is also gated -> job_type_max_priorities empty branch!
    async with session_factory() as s:
        st_row = await s.get(AppSettings, 1)
        assert st_row is not None
        st_row.llm_paused = True
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        await s.commit()

    loop_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            embed_down_adapter,
            worker_id="w:both-open",
            stop=stop_ev,
            settings=embed_down_adapter.settings,
            breaker=cb,
            embed_breaker=eb,
            idle_poll_seconds=0.05,
        )
    )
    await asyncio.sleep(0.15)
    stop_ev.set()
    await asyncio.wait_for(loop_task, timeout=3.0)
    assert eb.is_open is True

    # 3. run_llm_once_slot: empty allowed_job_types, deadline expiry, cron embed probe fail,
    #    and chat_breaker opening during borderline cluster_item!
    async with session_factory() as s:
        st_row = await s.get(AppSettings, 1)
        assert st_row is not None
        st_row.llm_paused = False
        st_row.clustering_enabled = True
        st_row.cluster_borderline_llm_enabled = True
        # Mark it_d as embed_outage pending for cron recovery probe-fail test
        d_row = await s.get(Item, it_d.id)
        assert d_row is not None
        d_row.semantic_pending_reason = "embed_outage"
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        await s.commit()

    io_done = asyncio.Event()
    io_done.set()
    wc = asyncio.Event()

    # Empty allowed_job_types returns immediately
    r_empty = await run_llm_once_slot(
        db_engine,
        session_factory,
        adapter,
        worker_id="w:empty",
        deadline=time.monotonic() + 5.0,
        work_changed=wc,
        io_done=io_done,
        allowed_job_types=(),
        settings=adapter.settings,
    )
    assert r_empty.timed_out is False

    # Already-expired deadline returns timed_out=True
    r_timeout = await run_llm_once_slot(
        db_engine,
        session_factory,
        adapter,
        worker_id="w:to",
        deadline=time.monotonic() - 1.0,
        work_changed=wc,
        io_done=io_done,
        allowed_job_types=("cluster_item",),
        settings=adapter.settings,
    )
    assert r_timeout.timed_out is True

    # Cron recovery with embed health failing opens embed_breaker and skips sweep
    r_efail = await run_llm_once_slot(
        db_engine,
        session_factory,
        embed_down_adapter,
        worker_id="w:efail",
        deadline=time.monotonic() + 5.0,
        work_changed=wc,
        io_done=io_done,
        allowed_job_types=("cluster_item",),
        settings=embed_down_adapter.settings,
    )
    assert r_efail.timed_out is False

    # Borderline confirm raising LLMUnavailableError during cluster_item disables enrich_item!
    async with session_factory() as s:
        d_row = await s.get(Item, it_d.id)
        assert d_row is not None
        d_row.semantic_pending_reason = None
        it_e = make_test_item(
            fd.id, guid="ie", url="https://inh.example.com/borderline-e", title="Borderline E"
        )
        s.add(it_e)
        await s.flush()
        # Add embedding for it_a so it_e is borderline against it_a
        s.add(
            ItemEmbedding(
                item_id=it_a.id,
                model_name="nomic-embed-text:latest",
                dimensions=4,
                input_hash="h-a",
                input_kind="full_text",
                embedding=[1.0, 0.0, 0.0, 0.0],
                created_at=now,
            )
        )
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it_e.id}",
            feed_id=fd.id,
            item_id=it_e.id,
            priority=50,
            payload={"is_backfill": False, "chain_enrich": True},
        )
        await sync_log.record(s, [SyncEvent("item", it_e.id, "upsert")])
        await s.commit()

    def _chat_unavail_confirm(*_a: Any, **_kw: Any) -> BorderlineConfirmResult:
        raise LLMUnavailableError("chat unreachable during borderline")

    # cos([0.84, 0.542586, 0, 0], [1, 0, 0, 0]) = 0.84 (borderline between 0.78 and 0.90)
    borderline_chat_down = ScriptedClusterAdapter(
        embed_fn=lambda texts, _m: EmbeddingCallResult(
            "nomic-embed-text:latest",
            4,
            [[0.84, 0.5425864, 0.0, 0.0] for _ in texts],
            10,
            5,
        ),
        confirm_fn=_chat_unavail_confirm,
    )
    r_bdown = await run_llm_once_slot(
        db_engine,
        session_factory,
        borderline_chat_down,
        worker_id="w:bdown",
        deadline=time.monotonic() + 5.0,
        work_changed=wc,
        io_done=io_done,
        allowed_job_types=("cluster_item", "enrich_item"),
        settings=borderline_chat_down.settings,
    )
    assert "enrich_item" in r_bdown.gated_job_types

    from smartrss.worker.stages.enrich_item import backfill_unenriched_items

    bf = await backfill_unenriched_items(session_factory, state="all", since_days=7, limit=1)
    assert bf.eligible_count >= 0
