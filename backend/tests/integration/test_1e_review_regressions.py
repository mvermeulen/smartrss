"""Real-PG regression tests for Milestone 1e implementation review findings (X-01..X-11)."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from hypothesis import example, given, settings
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import StubSafeHttpClient
from tests.integration.test_1d_enrichment_pipeline import _fake_call_result, make_test_item
from tests.integration.test_1e_clustering_pipeline import (
    ScriptedClusterAdapter,
    _create_feed,
    _make_2d_angle,
)

from smartrss.config import Settings
from smartrss.db.models import (
    AppSettings,
    Cluster,
    ClusterExclusion,
    Item,
    ItemEmbedding,
    ItemEnrichment,
    Job,
    SyncState,
)
from smartrss.db.sync_log import APP_SETTINGS_ENTITY_ID, SyncEvent, sync_log
from smartrss.domain.clustering import (
    ENRICHED_STATUSES,
    ClusterMemberInfo,
    select_cluster_representative,
)
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.jobs.queue import claim_next_job, enqueue_job, reap_stale_leases
from smartrss.llm.adapter import (
    BorderlineConfirmResult,
    EmbeddingCallResult,
    EmbeddingInvalidError,
    EmbedHealthStatus,
    LLMAdapter,
    LLMResponseTooLargeError,
    LLMUnavailableError,
)
from smartrss.security.safe_http import FetchResult
from smartrss.sync.schemas import (
    ItemSetStarredMutation,
    ItemSetStateMutation,
    SplitClusterMutation,
    SyncPushRequest,
)
from smartrss.sync.service import sync_pull, sync_push
from smartrss.worker.llm_slot import (
    LLMCircuitBreaker,
    execute_cluster_job_with_breaker,
    run_llm_daemon_loop,
    run_llm_once_slot,
)
from smartrss.worker.runner import run_worker_daemon, run_worker_once
from smartrss.worker.stages.cluster_item import (
    backfill_unclustered_items,
    handle_reaped_cluster_dead_letter,
    mark_cluster_item_failed,
    re_embed_items,
    run_cluster_item,
)
from smartrss.worker.stages.enrich_item import run_enrich_item
from smartrss.worker.stages.extract_content import _set_extraction_status

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "llm"


async def _seed_and_enqueue_cluster(
    session_factory: async_sessionmaker[AsyncSession],
    feed_id: uuid.UUID,
    *,
    guid: str,
    url: str,
    title: str,
    fetched_at: datetime | None = None,
    chain_enrich: bool = False,
    semantic_pending_reason: str | None = None,
    enqueue: bool = True,
    priority: int = 50,
) -> Item:
    async with session_factory() as s:
        it = make_test_item(feed_id, guid=guid, url=url, title=title)
        if fetched_at is not None:
            it.fetched_at = fetched_at
        it.semantic_pending_reason = semantic_pending_reason
        s.add(it)
        await sync_log.record(s, [SyncEvent("item", it.id, "upsert")])
        if enqueue:
            await enqueue_job(
                s,
                job_type="cluster_item",
                dedupe_key=f"item:{it.id}",
                feed_id=feed_id,
                item_id=it.id,
                priority=priority,
                payload={"is_backfill": False, "chain_enrich": chain_enrich},
            )
        await s.commit()
        return it


# ---------------------------------------------------------------------------
# X-01: Poison item must not wedge embed_breaker or starve semantic recovery
# ---------------------------------------------------------------------------


async def test_x01_poison_item_daemon_and_two_run_once_recovery(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """X-01: Verbatim llama-server 500 -> Class-2; generic poison item -> daemon & 2x run-once."""
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed_a = await _create_feed(s, title="X01 Feed A")
        feed_b = await _create_feed(s, title="X01 Feed B")
        await s.commit()

    # (a) Real LLMAdapter + verbatim llama-server 500 input-too-large fixture -> Class-2 dead-letter
    raw_500 = (FIXTURES_DIR / "llamacpp_embeddings_input_too_large_500.json").read_bytes()
    it_500 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x01-500",
        url="https://x01.example.com/too-large",
        title="Oversized CJK Input",
        fetched_at=now - timedelta(minutes=10),
        chain_enrich=True,
    )
    cfg_500 = Settings(
        LLM_RUNTIME="llamacpp",
        LLM_BASE_URL="http://127.0.0.1:8081",
        LLM_EMBED_RUNTIME="llamacpp",
        LLM_EMBED_BASE_URL="http://127.0.0.1:18092",
        LLM_EMBED_MODEL="nomic-embed-text:latest",
    )
    transport_500 = httpx.MockTransport(
        lambda _req: httpx.Response(
            500, content=raw_500, headers={"Content-Type": "application/json"}
        )
    )
    breaker_500 = LLMCircuitBreaker()
    async with session_factory() as s:
        job_500 = await claim_next_job(s, worker_id="w:x01-500", job_types=["cluster_item"])
        await s.commit()
    assert job_500 is not None
    async with LLMAdapter(cfg_500, embed_transport=transport_500) as real_adapter:
        out_500 = await execute_cluster_job_with_breaker(
            session_factory,
            real_adapter,
            job=job_500,
            worker_id="w:x01-500",
            embed_breaker=breaker_500,
            chat_breaker=LLMCircuitBreaker(),
            settings=cfg_500,
        )
    assert out_500 is None
    assert breaker_500.is_open is False
    async with session_factory() as s:
        ref_500 = await s.get(Item, it_500.id)
        st_row = await s.get(AppSettings, 1)
        assert ref_500 is not None
        assert ref_500.cluster_id is not None  # X-03 singleton assigned on Class-2 dead-letter
        assert ref_500.semantic_pending_reason is None
        assert st_row is not None and st_row.embed_unavailable_since is None
        await s.execute(sa.delete(Job))
        await s.commit()

    # (b) Daemon loop: 1 generic poison item (always raises LLMUnavailableError while embed health
    #     is "ok") FIRST in fetched_at order + 3 healthy embed_outage items -> all reach pending=0!
    poison_d = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x01-daemon-poison",
        url="https://x01.example.com/daemon-poison",
        title="POISON_DAEMON",
        fetched_at=now - timedelta(minutes=9),
        semantic_pending_reason="embed_outage",
        enqueue=False,
    )
    healthy_d1 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x01-daemon-h1",
        url="https://x01.example.com/daemon-h1",
        title="Daemon Healthy Story 1",
        fetched_at=now - timedelta(minutes=8),
        semantic_pending_reason="embed_outage",
        enqueue=False,
    )
    healthy_d2 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_b.id,
        guid="x01-daemon-h2",
        url="https://x01.example.com/daemon-h2",
        title="Daemon Healthy Story 2",
        fetched_at=now - timedelta(minutes=7),
        semantic_pending_reason="embed_outage",
        enqueue=False,
    )
    healthy_d3 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x01-daemon-h3",
        url="https://x01.example.com/daemon-h3",
        title="Daemon Distinct Healthy 3",
        fetched_at=now - timedelta(minutes=6),
        semantic_pending_reason="embed_outage",
        enqueue=False,
    )

    def _daemon_embed(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        vecs: list[list[float]] = []
        for t in texts:
            if "POISON_DAEMON" in t:
                raise LLMUnavailableError("generic 500 poison failure")
            if "Daemon Distinct" in t:
                vecs.append(_make_2d_angle(0.1, 8))
            else:
                vecs.append(_make_2d_angle(1.0, 8))
        return EmbeddingCallResult("nomic-embed-text:latest", 8, vecs, 12, 4)

    def _daemon_health(_force: bool, _model: str | None) -> EmbedHealthStatus:
        return EmbedHealthStatus(
            configured=True,
            enabled=True,
            runtime="ollama",
            model_name="nomic-embed-text:latest",
            status="ok",
            checked_at=datetime.now(UTC),
        )

    monkeypatch.setattr("smartrss.worker.llm_slot.BREAKER_BACKOFF_SECONDS", (0, 0, 0))
    daemon_adapter = ScriptedClusterAdapter(embed_fn=_daemon_embed, embed_health_fn=_daemon_health)
    daemon_breaker = LLMCircuitBreaker()
    stop = asyncio.Event()
    daemon_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            daemon_adapter,
            worker_id="daemon:x01:0",
            stop=stop,
            settings=daemon_adapter.settings,
            embed_breaker=daemon_breaker,
            idle_poll_seconds=0.01,
        )
    )
    try:
        rem = -1
        for _ in range(300):
            async with session_factory() as s:
                rem = int(
                    (
                        await s.execute(
                            sa.select(sa.func.count())
                            .select_from(Item)
                            .where(Item.semantic_pending_reason.is_not(None))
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

    assert daemon_breaker.is_open is False
    async with session_factory() as s:
        p_row = await s.get(Item, poison_d.id)
        h1_row = await s.get(Item, healthy_d1.id)
        h2_row = await s.get(Item, healthy_d2.id)
        h3_row = await s.get(Item, healthy_d3.id)
        st_row = await s.get(AppSettings, 1)
        assert p_row is not None and p_row.cluster_id is not None
        assert p_row.semantic_pending_reason is None
        assert h1_row is not None and h2_row is not None and h3_row is not None
        # Healthy duplicates clustered together despite poison item coming first!
        assert h1_row.cluster_id is not None and h1_row.cluster_id == h2_row.cluster_id
        assert h3_row.cluster_id is not None and h3_row.cluster_id != h1_row.cluster_id
        assert st_row is not None and st_row.embed_unavailable_since is None
        await s.execute(sa.delete(Job))
        await s.commit()

    # (c) Two consecutive `worker run-once` invocations (cron mode) with 1 poison + 2 healthy
    poison_c = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x01-cron-poison",
        url="https://x01.example.com/cron-poison",
        title="POISON_CRON",
        fetched_at=now - timedelta(minutes=5),
        enqueue=True,
    )
    healthy_c1 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x01-cron-h1",
        url="https://x01.example.com/cron-h1",
        title="Cron Healthy Story 1",
        fetched_at=now - timedelta(minutes=4),
        enqueue=True,
    )
    healthy_c2 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_b.id,
        guid="x01-cron-h2",
        url="https://x01.example.com/cron-h2",
        title="Cron Healthy Story 2",
        fetched_at=now - timedelta(minutes=3),
        enqueue=True,
    )

    embed_up = False

    def _cron_embed(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        if not embed_up:
            raise LLMUnavailableError("real embed outage")
        vecs: list[list[float]] = []
        for t in texts:
            if "POISON_CRON" in t:
                raise LLMUnavailableError("persistent poison 500")
            vecs.append(_make_2d_angle(0.0, 8))  # e_1 = [0, 1, 0...] distinct from daemon cluster
        return EmbeddingCallResult("nomic-embed-text:latest", 8, vecs, 10, 4)

    def _cron_health(_force: bool, _model: str | None) -> EmbedHealthStatus:
        return EmbedHealthStatus(
            configured=True,
            enabled=True,
            runtime="ollama",
            model_name="nomic-embed-text:latest",
            status="ok" if embed_up else "unreachable",
            error=None if embed_up else "connection refused",
            checked_at=datetime.now(UTC),
        )

    cron_adapter = ScriptedClusterAdapter(embed_fn=_cron_embed, embed_health_fn=_cron_health)
    http_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(200, url, None, {}, b"", "text/plain")
    )

    # Run 1 during outage: all 3 degrade to URL-only with embed_outage
    r1 = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=cron_adapter,
        settings=cron_adapter.settings,
    )
    assert r1.status == "completed" and r1.items_clustered == 3
    async with session_factory() as s:
        pending_after_r1 = int(
            (
                await s.execute(
                    sa.select(sa.func.count())
                    .select_from(Item)
                    .where(Item.semantic_pending_reason == "embed_outage")
                )
            ).scalar_one()
        )
        assert pending_after_r1 == 3

    # Run 2 after embed recovers: poison fails twice -> skipped cleanly, both healthy cluster!
    embed_up = True
    r2 = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=cron_adapter,
        settings=cron_adapter.settings,
    )
    assert r2.status == "completed" and r2.items_clustered == 3
    async with session_factory() as s:
        pending_after_r2 = int(
            (
                await s.execute(
                    sa.select(sa.func.count())
                    .select_from(Item)
                    .where(Item.semantic_pending_reason.is_not(None))
                )
            ).scalar_one()
        )
        pc = await s.get(Item, poison_c.id)
        hc1 = await s.get(Item, healthy_c1.id)
        hc2 = await s.get(Item, healthy_c2.id)
        st_after = await s.get(AppSettings, 1)
        assert pending_after_r2 == 0
        assert pc is not None and pc.cluster_id is not None
        assert hc1 is not None and hc2 is not None
        assert hc1.cluster_id is not None and hc1.cluster_id == hc2.cluster_id
        assert hc1.cluster_id != pc.cluster_id
        assert st_after is not None and st_after.embed_unavailable_since is None


async def test_x01_f1_endpoint_wide_oom_with_shallow_probe_ok_never_poisons_items(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """X-01-F1: Endpoint-wide embed failure (e.g. Ollama OOM) while /api/tags returns 200
    must NEVER poison items or close embed_breaker; all items stay embed_outage and recover."""
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed = await _create_feed(s, title="X01-F1 OOM Feed")
        await s.commit()

    oom_active = True

    def _oom_embed(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        if oom_active:
            raise LLMUnavailableError(
                'Embedding HTTP 500: {"error":"model requires more system memory (4.2 GiB)"}'
            )
        return EmbeddingCallResult(
            "nomic-embed-text:latest",
            8,
            [_make_2d_angle(0.1 * (i + 1), 8) for i, _ in enumerate(texts)],
            10,
            4,
        )

    def _shallow_ok_health(_force: bool, _model: str | None) -> EmbedHealthStatus:
        return EmbedHealthStatus(
            configured=True,
            enabled=True,
            runtime="ollama",
            model_name="nomic-embed-text:latest",
            status="ok",
            checked_at=datetime.now(UTC),
        )

    oom_adapter = ScriptedClusterAdapter(embed_fn=_oom_embed, embed_health_fn=_shallow_ok_health)
    http_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(200, url, None, {}, b"", "text/plain")
    )

    # (a) run_worker_once --stage cluster with 5 embed_outage items during endpoint-wide OOM
    for i in range(5):
        await _seed_and_enqueue_cluster(
            session_factory,
            feed.id,
            guid=f"x01f1-cron-{i}",
            url=f"https://x01f1.example.com/cron/{i}",
            title=f"X01-F1 Cron Item {i}",
            fetched_at=now - timedelta(minutes=20 - i),
            semantic_pending_reason="embed_outage",
            enqueue=False,
        )

    await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=oom_adapter,
        settings=oom_adapter.settings,
    )
    async with session_factory() as s:
        pending_cron = int(
            (
                await s.execute(
                    sa.select(sa.func.count())
                    .select_from(Item)
                    .where(Item.semantic_pending_reason == "embed_outage")
                )
            ).scalar_one()
        )
        emb_count_cron = int(
            (await s.execute(sa.select(sa.func.count()).select_from(ItemEmbedding))).scalar_one()
        )
        st_cron = await s.get(AppSettings, 1)
        assert pending_cron == 5
        assert emb_count_cron == 0
        assert st_cron is not None and st_cron.embed_unavailable_since is not None

    # Once endpoint recovers, run_worker_once drains all 5 items to 0 with real embeddings!
    oom_active = False
    await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=oom_adapter,
        settings=oom_adapter.settings,
    )
    async with session_factory() as s:
        pending_after_rec = int(
            (
                await s.execute(
                    sa.select(sa.func.count())
                    .select_from(Item)
                    .where(Item.semantic_pending_reason.is_not(None))
                )
            ).scalar_one()
        )
        emb_after_rec = int(
            (await s.execute(sa.select(sa.func.count()).select_from(ItemEmbedding))).scalar_one()
        )
        st_after_rec = await s.get(AppSettings, 1)
        assert pending_after_rec == 0
        assert emb_after_rec == 5
        assert st_after_rec is not None and st_after_rec.embed_unavailable_since is None

    # (b) run_llm_daemon_loop with 4 embed_outage items during endpoint-wide OOM (backoff patched)
    oom_active = True
    oom_adapter.embed_calls.clear()
    daemon_items: list[Item] = []
    for i in range(4):
        daemon_items.append(
            await _seed_and_enqueue_cluster(
                session_factory,
                feed.id,
                guid=f"x01f1-daemon-{i}",
                url=f"https://x01f1.example.com/daemon/{i}",
                title=f"X01-F1 Daemon Item {i}",
                fetched_at=now - timedelta(minutes=10 - i),
                semantic_pending_reason="embed_outage",
                enqueue=False,
            )
        )
    daemon_item_ids = [it.id for it in daemon_items]

    monkeypatch.setattr("smartrss.worker.llm_slot.BREAKER_BACKOFF_SECONDS", (0, 0, 0))
    daemon_breaker = LLMCircuitBreaker()
    stop = asyncio.Event()
    daemon_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            oom_adapter,
            worker_id="daemon:x01f1:0",
            stop=stop,
            settings=oom_adapter.settings,
            embed_breaker=daemon_breaker,
            idle_poll_seconds=0.01,
        )
    )
    try:
        # Let multiple half-open probe+canary cycles execute while endpoint is OOM
        for _ in range(100):
            if len(oom_adapter.embed_calls) >= 6:
                break
            await asyncio.sleep(0.01)
        assert len(oom_adapter.embed_calls) >= 6

        async with session_factory() as s:
            still_pending = int(
                (
                    await s.execute(
                        sa.select(sa.func.count())
                        .select_from(Item)
                        .where(
                            Item.id.in_(daemon_item_ids),
                            Item.semantic_pending_reason == "embed_outage",
                        )
                    )
                ).scalar_one()
            )
            daemon_embs = int(
                (
                    await s.execute(
                        sa.select(sa.func.count())
                        .select_from(ItemEmbedding)
                        .where(ItemEmbedding.item_id.in_(daemon_item_ids))
                    )
                ).scalar_one()
            )
            st_oom = await s.get(AppSettings, 1)
            assert still_pending == 4
            assert daemon_embs == 0
            assert st_oom is not None and st_oom.embed_unavailable_since is not None

        # Now runtime recovers -> daemon drains all 4 items to 0 with real embeddings!
        oom_active = False
        rem = -1
        for _ in range(300):
            async with session_factory() as s:
                rem = int(
                    (
                        await s.execute(
                            sa.select(sa.func.count())
                            .select_from(Item)
                            .where(
                                Item.id.in_(daemon_item_ids),
                                Item.semantic_pending_reason.is_not(None),
                            )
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

    assert daemon_breaker.is_open is False
    async with session_factory() as s:
        daemon_embs_after = int(
            (
                await s.execute(
                    sa.select(sa.func.count())
                    .select_from(ItemEmbedding)
                    .where(ItemEmbedding.item_id.in_(daemon_item_ids))
                )
            ).scalar_one()
        )
        st_final = await s.get(AppSettings, 1)
        assert daemon_embs_after == 4
        assert st_final is not None and st_final.embed_unavailable_since is None


async def test_x01_f2_transient_single_item_500_recovers_via_canary_retry(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """X-01-F2: Transient 1-shot item embed 500 -> canary ok -> immediate retry succeeds and
    semantically clusters the item instead of poisoning it to URL-only."""
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed_a = await _create_feed(s, title="X01-F2 Feed A")
        feed_b = await _create_feed(s, title="X01-F2 Feed B")
        await s.commit()

    it_a = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x01f2-a",
        url="https://x01f2.example.com/story-a",
        title="X01-F2 Story Alpha",
        fetched_at=now - timedelta(minutes=5),
    )
    it_b = await _seed_and_enqueue_cluster(
        session_factory,
        feed_b.id,
        guid="x01f2-b",
        url="https://x01f2.example.com/story-b",
        title="X01-F2 Story Beta",
        fetched_at=now - timedelta(minutes=4),
    )

    beta_attempts = 0
    canary_calls = 0

    def _transient_embed(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        nonlocal beta_attempts, canary_calls
        vecs: list[list[float]] = []
        for t in texts:
            if t == "clustering: ok":
                canary_calls += 1
                vecs.append(_make_2d_angle(0.5, 8))
            elif "X01-F2 Story Beta" in t:
                beta_attempts += 1
                if beta_attempts == 1:
                    raise LLMUnavailableError("transient cold-load 500")
                vecs.append(_make_2d_angle(1.0, 8))
            else:
                vecs.append(_make_2d_angle(1.0, 8))
        return EmbeddingCallResult("nomic-embed-text:latest", 8, vecs, 10, 4)

    adapter = ScriptedClusterAdapter(embed_fn=_transient_embed)

    # First cluster A normally
    async with session_factory() as s:
        job_a = await claim_next_job(s, worker_id="w:x01f2", job_types=["cluster_item"])
        await s.commit()
    assert job_a is not None
    await run_cluster_item(
        session_factory,
        adapter,
        job=job_a,
        worker_id="w:x01f2",
        claimed_attempt=job_a.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=adapter.settings,
    )

    # Now cluster B under verified-healthy / half-open mode: 1st call fails -> canary ok -> retry ok
    async with session_factory() as s:
        job_b = await claim_next_job(s, worker_id="w:x01f2", job_types=["cluster_item"])
        await s.commit()
    assert job_b is not None
    breaker = LLMCircuitBreaker()
    breaker.enter_half_open()
    out_b = await run_cluster_item(
        session_factory,
        adapter,
        job=job_b,
        worker_id="w:x01f2",
        claimed_attempt=job_b.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        embed_breaker=breaker,
        probe_verified_healthy=True,
        settings=adapter.settings,
    )
    assert canary_calls == 1
    assert beta_attempts == 2
    assert out_b.embed_succeeded is True
    assert breaker.is_open is False

    async with session_factory() as s:
        ra = await s.get(Item, it_a.id)
        rb = await s.get(Item, it_b.id)
        emb_b = await s.get(ItemEmbedding, (it_b.id, "nomic-embed-text:latest"))
        assert ra is not None and rb is not None
        assert emb_b is not None
        assert rb.semantic_pending_reason is None
        assert rb.cluster_id == ra.cluster_id
        assert rb.cluster_match_reason == "embedding_auto"


# ---------------------------------------------------------------------------
# X-02: Real-PG Hypothesis property test 1e-T15 exercising production code
# ---------------------------------------------------------------------------


async def test_x02_1e_t15_real_pg_hypothesis_cluster_and_wire_invariants(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1e-T15 (X-02): Real-PG Hypothesis property test over production cluster/enrich/split/sync."""
    device_id: uuid.UUID = api_env["device_id"]

    # Generate randomized multi-item operation sequences via Hypothesis
    scenarios: list[tuple[list[tuple[int, int, int]], list[tuple[str, int, Any]]]] = []

    @settings(max_examples=18, deadline=None)
    @example(
        item_specs=[(0, 1, 0), (1, 2, 0), (0, 0, 0), (1, 0, 0)],
        ops=[
            ("cluster", 0, True),
            ("cluster", 1, True),
            ("enrich", 0, 1),
            ("enrich", 1, 3),
            ("cluster", 2, True),
            ("cluster", 3, True),
            ("enrich", 2, 2),
            ("enrich", 3, 2),
            ("split", 2, None),
        ],
    )
    @given(
        item_specs=st.lists(
            st.tuples(
                st.integers(min_value=0, max_value=1),  # feed_idx (0=active, 1=active/muted)
                st.integers(min_value=0, max_value=2),  # url_group (0=shared, 1..2=distinct)
                st.integers(min_value=0, max_value=1),  # topic_group (0=same vec, 1=orthog vec)
            ),
            min_size=3,
            max_size=5,
        ),
        ops=st.lists(
            st.one_of(
                st.tuples(st.just("cluster"), st.integers(min_value=0, max_value=4), st.booleans()),
                st.tuples(
                    st.just("enrich"),
                    st.integers(min_value=0, max_value=4),
                    st.sampled_from([1, 2, 3]),
                ),
                st.tuples(st.just("split"), st.integers(min_value=0, max_value=4), st.just(None)),
                st.tuples(
                    st.just("set_state"),
                    st.integers(min_value=0, max_value=4),
                    st.sampled_from(["read", "unread"]),
                ),
                st.tuples(
                    st.just("set_star"), st.integers(min_value=0, max_value=4), st.booleans()
                ),
            ),
            min_size=5,
            max_size=12,
        ),
    )
    def _collect(
        item_specs: list[tuple[int, int, int]],
        ops: list[tuple[str, int, Any]],
    ) -> None:
        scenarios.append((item_specs, ops))

    _collect()

    base_now = datetime.now(UTC)
    for sc_idx, (item_specs, ops) in enumerate(scenarios):
        # Reset tables between examples so each example checks clean full-DB + wire invariants
        async with session_factory() as s:
            await s.execute(
                sa.text(
                    "TRUNCATE TABLE sync_changes, sync_mutations, cluster_exclusions, "
                    "item_embeddings, item_enrichments, jobs, items, clusters, feeds "
                    "RESTART IDENTITY CASCADE"
                )
            )
            await s.execute(
                sa.update(SyncState)
                .where(SyncState.id == 1)
                .values(current_seq=0, pruned_through_seq=0)
            )
            feed0 = await _create_feed(s, title=f"Hyp Feed 0 ({sc_idx})")
            feed1 = await _create_feed(s, title=f"Hyp Feed 1 ({sc_idx})")
            if sc_idx % 4 == 3:
                feed1.status = "muted"
            feeds = [feed0, feed1]
            feed_active = {feed0.id: True, feed1.id: feed1.status == "active"}

            items: list[Item] = []
            topic_by_title: dict[str, int] = {}
            tier_by_title: dict[str, int] = {}
            for i, (f_idx, url_grp, topic_grp) in enumerate(item_specs):
                title = f"SC{sc_idx}-Item-{i}"
                url = (
                    f"https://shared.example.com/story-{sc_idx}"
                    if url_grp == 0
                    else f"https://distinct.example.com/sc{sc_idx}/u{url_grp}/i{i}"
                )
                it = make_test_item(
                    feeds[f_idx].id,
                    guid=f"sc{sc_idx}-g{i}",
                    url=url,
                    title=title,
                )
                it.fetched_at = base_now - timedelta(minutes=10 - i)
                s.add(it)
                items.append(it)
                topic_by_title[title] = topic_grp
                tier_by_title[title] = (i % 3) + 1
            await s.flush()
            await sync_log.record(s, [SyncEvent("item", it.id, "upsert") for it in items])
            await s.commit()

        clustered_ids: set[uuid.UUID] = set()
        skipped_enrich_ids: set[uuid.UUID] = set()
        op_tick = 1

        def _embed_for_sc(
            texts: list[str],
            _m: str | None,
            _topics: dict[str, int] = topic_by_title,
        ) -> EmbeddingCallResult:
            vecs: list[list[float]] = []
            for t in texts:
                tg = 0
                for k, v in _topics.items():
                    if k in t:
                        tg = v
                        break
                vecs.append(_make_2d_angle(1.0 if tg == 0 else 0.0, 8))
            return EmbeddingCallResult("nomic-embed-text:latest", 8, vecs, 10, 3)

        def _enrich_for_sc(
            messages: list[dict[str, str]],
            _model: str | None,
            _tiers: dict[str, int] = tier_by_title,
        ) -> Any:
            user_prompt = messages[-1]["content"] if messages else ""
            tier = 2
            for k, v in _tiers.items():
                if k in user_prompt:
                    tier = v
                    break
            return _fake_call_result(tier=tier, tldr=f"Property summary tier={tier}")

        adapter = ScriptedClusterAdapter(embed_fn=_embed_for_sc, enrich_fn=_enrich_for_sc)
        n_items = len(items)

        # Always cluster at least the first two items first, then run randomized ops
        ordered_ops: list[tuple[str, int, Any]] = [
            ("cluster", 0, True),
            ("cluster", 1, True),
            *ops,
        ]
        for op_kind, raw_idx, arg in ordered_ops:
            idx = raw_idx % n_items
            target_item = items[idx]
            op_tick += 1
            ts = base_now + timedelta(seconds=op_tick)

            if op_kind == "cluster":
                async with session_factory() as s:
                    await enqueue_job(
                        s,
                        job_type="cluster_item",
                        dedupe_key=f"item:{target_item.id}",
                        feed_id=target_item.feed_id,
                        item_id=target_item.id,
                        priority=50,
                        payload={"is_backfill": False, "chain_enrich": True},
                    )
                    job = await claim_next_job(s, worker_id="w:hyp", job_types=["cluster_item"])
                    await s.commit()
                if job is not None:
                    eb = LLMCircuitBreaker()
                    if not bool(arg):
                        eb.record_outage(reason="embed_outage", error="simulated")
                    await run_cluster_item(
                        session_factory,
                        adapter,
                        job=job,
                        worker_id="w:hyp",
                        claimed_attempt=job.attempts,
                        queue_wait_ms=0,
                        started_monotonic=time.monotonic(),
                        embed_breaker=eb,
                        settings=adapter.settings,
                    )
                    if job.item_id is not None:
                        async with session_factory() as s_chk:
                            chk = await s_chk.get(Item, job.item_id)
                            if chk is not None and chk.state == "unread":
                                clustered_ids.add(job.item_id)
                                skipped_enrich_ids.discard(job.item_id)

            elif op_kind == "enrich":
                tier_by_title[target_item.title] = int(arg)
                async with session_factory() as s:
                    await enqueue_job(
                        s,
                        job_type="enrich_item",
                        dedupe_key=f"item:{target_item.id}",
                        feed_id=target_item.feed_id,
                        item_id=target_item.id,
                        priority=50,
                        payload={"is_backfill": False},
                    )
                    job = await claim_next_job(s, worker_id="w:hyp", job_types=["enrich_item"])
                    await s.commit()
                if job is not None:
                    enr_out = await run_enrich_item(
                        session_factory,
                        adapter,
                        job=job,
                        worker_id="w:hyp",
                        claimed_attempt=job.attempts,
                        queue_wait_ms=0,
                        started_monotonic=time.monotonic(),
                    )
                    if enr_out.metric_status == "skipped" and job.item_id is not None:
                        skipped_enrich_ids.add(job.item_id)

            elif op_kind == "split":
                async with session_factory() as s:
                    cur = await s.get(Item, target_item.id)
                    if cur is not None and cur.cluster_id is not None:
                        req = SyncPushRequest(
                            mutations=[
                                SplitClusterMutation(
                                    client_mutation_id=uuid.uuid4(),
                                    client_timestamp=ts,
                                    type="split_cluster",
                                    item_id=cur.id,
                                    source_cluster_id=cur.cluster_id,
                                )
                            ]
                        )
                        await sync_push(s, device_id=device_id, request=req)

            elif op_kind == "set_state":
                async with session_factory() as s:
                    req = SyncPushRequest(
                        mutations=[
                            ItemSetStateMutation(
                                client_mutation_id=uuid.uuid4(),
                                client_timestamp=ts,
                                type="item_set_state",
                                item_id=target_item.id,
                                state=str(arg),
                            )
                        ]
                    )
                    await sync_push(s, device_id=device_id, request=req)

            elif op_kind == "set_star":
                async with session_factory() as s:
                    req = SyncPushRequest(
                        mutations=[
                            ItemSetStarredMutation(
                                client_mutation_id=uuid.uuid4(),
                                client_timestamp=ts,
                                type="item_set_starred",
                                item_id=target_item.id,
                                is_starred=bool(arg),
                            )
                        ]
                    )
                    await sync_push(s, device_id=device_id, request=req)

        # Verify ALL 6 production invariants on real PG rows + sync_pull wire replay!
        async with session_factory() as s:
            all_clusters = (
                (await s.execute(sa.select(Cluster).where(Cluster.deleted_at.is_(None))))
                .scalars()
                .all()
            )
            all_items = (await s.execute(sa.select(Item))).scalars().all()
            all_enrs = (
                (
                    await s.execute(
                        sa.select(ItemEnrichment).where(ItemEnrichment.is_current.is_(True))
                    )
                )
                .scalars()
                .all()
            )
            all_excls = (await s.execute(sa.select(ClusterExclusion))).scalars().all()
            active_jobs = (
                (await s.execute(sa.select(Job).where(Job.status.in_(("queued", "running")))))
                .scalars()
                .all()
            )
            sync_state = (
                await s.execute(sa.select(SyncState).where(SyncState.id == 1))
            ).scalar_one()

            items_by_id = {it.id: it for it in all_items}
            enr_by_item = {e.item_id: e for e in all_enrs}
            members_by_cluster: dict[uuid.UUID, list[Item]] = {}
            for it in all_items:
                if it.cluster_id is not None:
                    members_by_cluster.setdefault(it.cluster_id, []).append(it)

            # Invariants 1, 2, 3: item_count, representative_item_id, max_relevance_tier
            live_cluster_ids = {c.id for c in all_clusters}
            for cid in members_by_cluster:
                assert cid in live_cluster_ids
            for cl in all_clusters:
                members = members_by_cluster.get(cl.id, [])
                assert cl.item_count == len(members)
                assert cl.item_count >= 1
                assert cl.representative_item_id in {m.id for m in members}
                member_infos: list[ClusterMemberInfo] = []
                tiers: list[int] = []
                for m in members:
                    e = enr_by_item.get(m.id)
                    tier = (
                        e.relevance_tier
                        if (e is not None and e.status in ENRICHED_STATUSES)
                        else None
                    )
                    if tier is not None:
                        tiers.append(tier)
                    member_infos.append(
                        ClusterMemberInfo(
                            id=m.id,
                            title=m.title,
                            fetched_at=m.fetched_at,
                            relevance_tier=tier,
                            enrichment_status=e.status if e is not None else None,
                            extraction_status=m.extraction_status,
                        )
                    )
                expected_rep = select_cluster_representative(member_infos)
                assert expected_rep is not None
                assert cl.representative_item_id == expected_rep.id
                assert cl.max_relevance_tier == (max(tiers) if tiers else None)

            # Invariant 4: zero items placed in an explicitly excluded cluster
            for ex in all_excls:
                it_ex = items_by_id.get(ex.item_id)
                if it_ex is not None and it_ex.cluster_id is not None:
                    assert it_ex.cluster_id != ex.excluded_cluster_id

            # Invariant 5 (J-01): every active-feed unread unenriched clustered item (not skipped
            # while read under W-20) has an active enrich_item job
            active_enrich_items = {
                j.item_id for j in active_jobs if j.job_type == "enrich_item" and j.item_id
            }
            for it in all_items:
                if (
                    it.id in clustered_ids
                    and it.id not in skipped_enrich_ids
                    and it.state == "unread"
                    and feed_active.get(it.feed_id, False)
                ):
                    e = enr_by_item.get(it.id)
                    if e is None or e.status not in ENRICHED_STATUSES:
                        assert it.id in active_enrich_items

            # Invariant 6 (Q-5): sync_pull wire replay emits ONLY clusters with item_count >= 2
            expected_multi = {
                cl.id: (cl.item_count, cl.representative_item_id)
                for cl in all_clusters
                if cl.item_count >= 2
            }
            epoch = sync_state.instance_epoch

        async with session_factory() as s_pull:
            pull_resp = await sync_pull(
                s_pull,
                since_seq=0,
                epoch=epoch,
                limit=500,
            )
        wire_clusters: dict[uuid.UUID, Any] = {}
        for ch in pull_resp.changes:
            if ch.entity_type == "cluster":
                if ch.op == "upsert":
                    wire_clusters[ch.entity_id] = ch.data
                else:
                    wire_clusters.pop(ch.entity_id, None)

        assert set(wire_clusters.keys()) == set(expected_multi.keys())
        for cid, (exp_count, exp_rep) in expected_multi.items():
            payload = wire_clusters[cid]
            assert payload is not None
            assert payload.item_count == exp_count
            assert payload.representative_item_id == exp_rep


# ---------------------------------------------------------------------------
# X-03: Dead-lettered cluster_item assigns cluster & reaper honors payload
# ---------------------------------------------------------------------------


async def test_x03_dead_letter_assigns_cluster_and_reaper_respects_payload(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """X-03: Dead-lettered cluster_item gets cluster (exact-URL or singleton) & reaper payload."""
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed_a = await _create_feed(s, title="X03 Feed A")
        feed_b = await _create_feed(s, title="X03 Feed B")
        feed_c = await _create_feed(s, title="X03 Feed C")
        await s.commit()

    # (a) Item A fails Class-2 EmbeddingInvalidError -> gets singleton cluster, B joins via URL
    shared_url = "https://x03.example.com/shared-story"
    it_a = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x03-a",
        url=shared_url,
        title="X03 Shared A",
        fetched_at=now - timedelta(minutes=5),
        chain_enrich=True,
    )
    bad_adapter = ScriptedClusterAdapter(
        embed_fn=lambda _t, _m: EmbeddingInvalidError("NaN vector")
    )
    async with session_factory() as s:
        job_a = await claim_next_job(s, worker_id="w:x03", job_types=["cluster_item"])
        await s.commit()
    assert job_a is not None
    out_a = await execute_cluster_job_with_breaker(
        session_factory,
        bad_adapter,
        job=job_a,
        worker_id="w:x03",
        embed_breaker=LLMCircuitBreaker(),
        chat_breaker=LLMCircuitBreaker(),
        settings=bad_adapter.settings,
    )
    assert out_a is None
    async with session_factory() as s:
        ref_a = await s.get(Item, it_a.id)
        assert ref_a is not None and ref_a.cluster_id is not None
        assert ref_a.semantic_pending_reason is None
        cl_a = await s.get(Cluster, ref_a.cluster_id)
        assert cl_a is not None and cl_a.item_count == 1
        # Backfill must NOT re-select item A because cluster_id is already assigned
        bf_res = await backfill_unclustered_items(session_factory)
        assert bf_res.eligible_count == 0 and bf_res.enqueued_count == 0
        await s.commit()

    # Item B with identical canonical URL joins A's cluster via exact_url!
    it_b = await _seed_and_enqueue_cluster(
        session_factory,
        feed_b.id,
        guid="x03-b",
        url=shared_url,
        title="X03 Shared B",
        fetched_at=now - timedelta(minutes=4),
        chain_enrich=False,
    )
    ok_adapter = ScriptedClusterAdapter()
    async with session_factory() as s:
        job_b = await claim_next_job(s, worker_id="w:x03", job_types=["cluster_item"])
        await s.commit()
    assert job_b is not None
    await run_cluster_item(
        session_factory,
        ok_adapter,
        job=job_b,
        worker_id="w:x03",
        claimed_attempt=job_b.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    async with session_factory() as s:
        ref_a2 = await s.get(Item, it_a.id)
        ref_b = await s.get(Item, it_b.id)
        assert ref_a2 is not None and ref_b is not None
        assert ref_b.cluster_id == ref_a2.cluster_id
        assert ref_a2.cluster_id is not None
        cl_ab = await s.get(Cluster, ref_a2.cluster_id)
        assert cl_ab is not None and cl_ab.item_count == 2

    # (b) Dead-lettered exact-URL duplicate Item D joins existing exact-URL cluster (item_count=3)
    it_d = await _seed_and_enqueue_cluster(
        session_factory,
        feed_c.id,
        guid="x03-d",
        url=shared_url,
        title="X03 Shared D",
        fetched_at=now - timedelta(minutes=3),
        enqueue=False,
    )
    await mark_cluster_item_failed(
        session_factory, it_d.id, error_message="forced dead-letter", chain_enrich=False
    )
    async with session_factory() as s:
        ref_d = await s.get(Item, it_d.id)
        assert ref_d is not None and ref_d.cluster_id == ref_a2.cluster_id
        cl_abd = await s.get(Cluster, ref_d.cluster_id)
        assert cl_abd is not None and cl_abd.item_count == 3

    # (c) X-03-F1: Drive stale running cluster_item with payload={"chain_enrich": False,
    #     "is_backfill": True} through production run_worker_once (using runner.py's shared
    #     handle_reaped_cluster_dead_letter callback) -> assigns singleton, ZERO enrich_item!
    async with session_factory() as s:
        it_c = make_test_item(
            feed_a.id,
            guid="x03-reap",
            url="https://x03.example.com/reaped-backfill",
            title="X03 Reaped Backfill",
        )
        s.add(it_c)
        await sync_log.record(s, [SyncEvent("item", it_c.id, "upsert")])
        await s.flush()
        reap_job_id = await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it_c.id}",
            feed_id=feed_a.id,
            item_id=it_c.id,
            priority=90,
            max_attempts=1,
            payload={"chain_enrich": False, "is_backfill": True},
        )
        assert reap_job_id is not None
        await s.execute(
            sa.update(Job)
            .where(Job.id == reap_job_id)
            .values(
                status="running",
                attempts=1,
                locked_by="w:dead",
                lease_expires_at=now - timedelta(minutes=10),
            )
        )
        await s.commit()

    http_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(200, url, None, {}, b"", "text/plain")
    )
    run_reap = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=ok_adapter,
        settings=ok_adapter.settings,
    )
    assert run_reap.status == "completed"
    async with session_factory() as s:
        reaped_job = await s.get(Job, reap_job_id)
        assert reaped_job is not None and reaped_job.status == "failed"
        ref_c = await s.get(Item, it_c.id)
        assert ref_c is not None and ref_c.cluster_id is not None
        enr_for_c = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == it_c.id)
            )
        ).scalar_one_or_none()
        assert enr_for_c is None

    # (d) X-03-F2: Also drive a stale chain_enrich=False lease directly through run_worker_daemon
    #     (exercising _reaper_loop -> _reap_stale_leases_with_handlers)
    async with session_factory() as s:
        it_e = make_test_item(
            feed_a.id,
            guid="x03-reap-daemon",
            url="https://x03.example.com/reaped-daemon",
            title="X03 Reaped Daemon Backfill",
        )
        s.add(it_e)
        await sync_log.record(s, [SyncEvent("item", it_e.id, "upsert")])
        await s.flush()
        daemon_reap_job_id = await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it_e.id}",
            feed_id=feed_a.id,
            item_id=it_e.id,
            priority=90,
            max_attempts=1,
            payload={"chain_enrich": False, "is_backfill": True},
        )
        assert daemon_reap_job_id is not None
        await s.execute(
            sa.update(Job)
            .where(Job.id == daemon_reap_job_id)
            .values(
                status="running",
                attempts=1,
                locked_by="w:dead-daemon",
                lease_expires_at=now - timedelta(minutes=10),
            )
        )
        await s.commit()

    stop_daemon = asyncio.Event()
    daemon_task = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            http_stub,
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=60.0,
            shutdown_event=stop_daemon,
            idle_poll_seconds=0.02,
            llm_adapter=ok_adapter,
            settings=ok_adapter.settings,
        )
    )
    try:
        for _ in range(250):
            async with session_factory() as s:
                dj = await s.get(Job, daemon_reap_job_id)
                ref_e_poll = await s.get(Item, it_e.id)
                if (
                    dj is not None
                    and dj.status == "failed"
                    and ref_e_poll is not None
                    and ref_e_poll.cluster_id is not None
                ):
                    break
            await asyncio.sleep(0.02)
    finally:
        stop_daemon.set()
        await asyncio.wait_for(daemon_task, timeout=5.0)

    async with session_factory() as s:
        dj_final = await s.get(Job, daemon_reap_job_id)
        ref_e = await s.get(Item, it_e.id)
        assert dj_final is not None and dj_final.status == "failed"
        assert ref_e is not None and ref_e.cluster_id is not None
        enr_for_e = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == it_e.id)
            )
        ).scalar_one_or_none()
        assert enr_for_e is None


async def test_x03_f4_graceful_shutdown_waits_for_inflight_reaper_callback(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """X-03-F4 (1): Stopping run_worker_daemon while a delayed dead-letter callback is in flight
    lets the reaper pass finish cleanly so the item gets its cluster and honors chain_enrich."""
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed = await _create_feed(s, title="X03-F4 Shutdown Feed")
        it = make_test_item(
            feed.id,
            guid="x03f4-shutdown",
            url="https://x03f4.example.com/graceful-stop",
            title="X03-F4 Graceful Stop Item",
        )
        s.add(it)
        await sync_log.record(s, [SyncEvent("item", it.id, "upsert")])
        await s.flush()
        reap_job_id = await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it.id}",
            feed_id=feed.id,
            item_id=it.id,
            priority=90,
            max_attempts=1,
            payload={"chain_enrich": False, "is_backfill": True},
        )
        assert reap_job_id is not None
        await s.execute(
            sa.update(Job)
            .where(Job.id == reap_job_id)
            .values(
                status="running",
                attempts=1,
                locked_by="w:dead-shutdown",
                lease_expires_at=now - timedelta(minutes=10),
            )
        )
        await s.commit()

    callback_started = asyncio.Event()

    async def _delayed_callback(
        sf: async_sessionmaker[AsyncSession],
        item_id: uuid.UUID,
        error_message: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        callback_started.set()
        await asyncio.sleep(0.3)
        await handle_reaped_cluster_dead_letter(sf, item_id, error_message, payload)

    monkeypatch.setattr(
        "smartrss.worker.runner.handle_reaped_cluster_dead_letter", _delayed_callback
    )
    ok_adapter = ScriptedClusterAdapter()
    http_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(200, url, None, {}, b"", "text/plain")
    )
    stop_daemon = asyncio.Event()
    daemon_task = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            http_stub,
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=60.0,
            shutdown_event=stop_daemon,
            shutdown_grace_seconds=5.0,
            idle_poll_seconds=0.02,
            llm_adapter=ok_adapter,
            settings=ok_adapter.settings,
        )
    )
    try:
        await asyncio.wait_for(callback_started.wait(), timeout=3.0)
        # Immediately request graceful shutdown while the 300ms callback is still mid-flight!
        stop_daemon.set()
        await asyncio.wait_for(daemon_task, timeout=5.0)
    finally:
        stop_daemon.set()
        if not daemon_task.done():
            daemon_task.cancel()
            await asyncio.gather(daemon_task, return_exceptions=True)

    async with session_factory() as s:
        ref = await s.get(Item, it.id)
        assert ref is not None and ref.cluster_id is not None
        enr_job = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == it.id)
            )
        ).scalar_one_or_none()
        assert enr_job is None


async def test_x03_f4_crash_mid_reap_repairs_on_run_once_and_daemon_restart(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """X-03-F4 (2): Hard crash after reap commits status='failed' (skipping the callback) leaves
    cluster_id=NULL; restarting via run_worker_once OR run_worker_daemon repairs it idempotently
    and honors payload chain_enrich=False."""
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed = await _create_feed(s, title="X03-F4 Crash Feed")
        await s.commit()

    async def _seed_and_crash_reap(guid: str, url: str, title: str) -> tuple[Item, int]:
        async with session_factory() as s:
            it = make_test_item(feed.id, guid=guid, url=url, title=title)
            s.add(it)
            await sync_log.record(s, [SyncEvent("item", it.id, "upsert")])
            await s.flush()
            jid = await enqueue_job(
                s,
                job_type="cluster_item",
                dedupe_key=f"item:{it.id}",
                feed_id=feed.id,
                item_id=it.id,
                priority=90,
                max_attempts=1,
                payload={"chain_enrich": False, "is_backfill": True},
            )
            assert jid is not None
            await s.execute(
                sa.update(Job)
                .where(Job.id == jid)
                .values(
                    status="running",
                    attempts=1,
                    locked_by="w:killed-mid-reap",
                    lease_expires_at=now - timedelta(minutes=10),
                )
            )
            await s.commit()

        async def _crash_callback(_iid: uuid.UUID, _err: str, _pl: dict[str, Any]) -> None:
            raise RuntimeError("simulated SIGKILL immediately after reap commit")

        with pytest.raises(RuntimeError, match="simulated SIGKILL"):
            await reap_stale_leases(session_factory, on_cluster_dead_letter=_crash_callback)

        async with session_factory() as s:
            job_row = await s.get(Job, jid)
            item_row = await s.get(Item, it.id)
            assert job_row is not None and job_row.status == "failed"
            assert item_row is not None and item_row.cluster_id is None
        return it, jid

    ok_adapter = ScriptedClusterAdapter()
    http_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(200, url, None, {}, b"", "text/plain")
    )

    # (a) Crash -> restart via run_worker_once
    it_once, _ = await _seed_and_crash_reap(
        "x03f4-crash-once", "https://x03f4.example.com/crash-once", "X03-F4 Crash Once"
    )
    run_res = await run_worker_once(
        db_engine,
        session_factory,
        http_stub,
        stage="cluster",
        llm_adapter=ok_adapter,
        settings=ok_adapter.settings,
    )
    assert run_res.status == "completed"
    async with session_factory() as s:
        ref_once = await s.get(Item, it_once.id)
        assert ref_once is not None and ref_once.cluster_id is not None
        enr_once = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == it_once.id)
            )
        ).scalar_one_or_none()
        assert enr_once is None

    # (b) Crash -> restart via run_worker_daemon
    it_daemon, _ = await _seed_and_crash_reap(
        "x03f4-crash-daemon", "https://x03f4.example.com/crash-daemon", "X03-F4 Crash Daemon"
    )
    stop_daemon = asyncio.Event()
    daemon_task = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            http_stub,
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=60.0,
            shutdown_event=stop_daemon,
            idle_poll_seconds=0.02,
            llm_adapter=ok_adapter,
            settings=ok_adapter.settings,
        )
    )
    try:
        for _ in range(150):
            async with session_factory() as s:
                ref_d = await s.get(Item, it_daemon.id)
                if ref_d is not None and ref_d.cluster_id is not None:
                    break
            await asyncio.sleep(0.02)
    finally:
        stop_daemon.set()
        await asyncio.wait_for(daemon_task, timeout=5.0)

    async with session_factory() as s:
        ref_daemon = await s.get(Item, it_daemon.id)
        assert ref_daemon is not None and ref_daemon.cluster_id is not None
        enr_daemon = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == it_daemon.id)
            )
        ).scalar_one_or_none()
        assert enr_daemon is None


# ---------------------------------------------------------------------------
# X-04: Under-lock re-verification fallbacks in cluster_item & enrich_item
# ---------------------------------------------------------------------------


async def test_x04_under_lock_reverification_fallbacks(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """X-04: Concurrent exclusion/soft-delete in cluster_item and split/status change in enrich."""
    device_id: uuid.UUID = api_env["device_id"]
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed_a = await _create_feed(s, title="X04 Feed A")
        feed_b = await _create_feed(s, title="X04 Feed B")
        await s.commit()

    # (a1) cluster_item Step-3 re-verification: concurrent ClusterExclusion during lock-free Step 2
    it_a = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x04-a",
        url="https://x04.example.com/race-excl-a",
        title="X04 Story A",
        fetched_at=now - timedelta(minutes=5),
    )
    adapter = ScriptedClusterAdapter()
    async with session_factory() as s:
        job_a = await claim_next_job(s, worker_id="w:x04", job_types=["cluster_item"])
        await s.commit()
    assert job_a is not None
    await run_cluster_item(
        session_factory,
        adapter,
        job=job_a,
        worker_id="w:x04",
        claimed_attempt=job_a.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=adapter.settings,
    )

    it_b = await _seed_and_enqueue_cluster(
        session_factory,
        feed_b.id,
        guid="x04-b",
        url="https://x04.example.com/race-excl-b",
        title="X04 Story B",
        fetched_at=now - timedelta(minutes=4),
    )
    async with session_factory() as s:
        job_b = await claim_next_job(s, worker_id="w:x04", job_types=["cluster_item"])
        ra_for_excl = await s.get(Item, it_a.id)
        assert ra_for_excl is not None and ra_for_excl.cluster_id is not None
        target_cid_excl = ra_for_excl.cluster_id
        await s.commit()
    assert job_b is not None

    async def _embed_and_inject_exclusion(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        # Runs lock-free in Step 2 AFTER Step-2 read tx and BEFORE Step-3 FOR UPDATE tx
        async with session_factory() as s2:
            s2.add(ClusterExclusion(item_id=it_b.id, excluded_cluster_id=target_cid_excl))
            await s2.commit()
        return EmbeddingCallResult(
            "nomic-embed-text:latest", 8, [_make_2d_angle(1.0, 8) for _ in texts], 10, 4
        )

    excl_adapter = ScriptedClusterAdapter(embed_fn=_embed_and_inject_exclusion)
    await run_cluster_item(
        session_factory,
        excl_adapter,
        job=job_b,
        worker_id="w:x04",
        claimed_attempt=job_b.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=excl_adapter.settings,
    )
    async with session_factory() as s:
        ra = await s.get(Item, it_a.id)
        rb = await s.get(Item, it_b.id)
        assert ra is not None and rb is not None
        assert ra.cluster_id is not None and rb.cluster_id is not None
        assert rb.cluster_id != ra.cluster_id  # Rejected excluded target -> fresh singleton!

    # (a2) cluster_item Step-3 re-verification: concurrent soft-delete of target cluster
    soft_url = "https://x04.example.com/race-softdel"
    it_sd_a = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x04-sd-a",
        url=soft_url,
        title="X04 SoftDel A",
        fetched_at=now - timedelta(minutes=5),
    )
    async with session_factory() as s:
        job_sd_a = await claim_next_job(s, worker_id="w:x04", job_types=["cluster_item"])
        await s.commit()
    assert job_sd_a is not None
    await run_cluster_item(
        session_factory,
        adapter,
        job=job_sd_a,
        worker_id="w:x04",
        claimed_attempt=job_sd_a.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=adapter.settings,
    )
    it_sd_b = await _seed_and_enqueue_cluster(
        session_factory,
        feed_b.id,
        guid="x04-sd-b",
        url=soft_url,
        title="X04 SoftDel B",
        fetched_at=now - timedelta(minutes=4),
    )
    async with session_factory() as s:
        job_sd_b = await claim_next_job(s, worker_id="w:x04", job_types=["cluster_item"])
        rsd_a = await s.get(Item, it_sd_a.id)
        assert rsd_a is not None and rsd_a.cluster_id is not None
        target_cid_sd = rsd_a.cluster_id
        await s.commit()
    assert job_sd_b is not None

    async def _soft_delete_target_before_lock_clusters() -> None:
        async with session_factory() as s2:
            cl_sd = await s2.get(Cluster, target_cid_sd)
            assert cl_sd is not None
            cl_sd.deleted_at = datetime.now(UTC)
            await sync_log.record(s2, [SyncEvent("cluster", cl_sd.id, "delete")])
            await s2.commit()

    await run_cluster_item(
        session_factory,
        adapter,
        job=job_sd_b,
        worker_id="w:x04",
        claimed_attempt=job_sd_b.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=adapter.settings,
        on_before_lock_clusters=_soft_delete_target_before_lock_clusters,
    )
    async with session_factory() as s:
        rsd_b = await s.get(Item, it_sd_b.id)
        assert rsd_b is not None and rsd_b.cluster_id is not None
        assert rsd_b.cluster_id != target_cid_sd  # Rejected soft-deleted target -> fresh singleton!

    # (b) enrich_item lazy inheritance Step A1 fallback #1: concurrent split_cluster of primary
    url_inherit_1 = "https://x04.example.com/inherit-split"
    prim_1 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x04-p1",
        url=url_inherit_1,
        title="X04 Primary 1",
        fetched_at=now - timedelta(minutes=3),
    )
    sec_1 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_b.id,
        guid="x04-s1",
        url=url_inherit_1,
        title="X04 Secondary 1",
        fetched_at=now - timedelta(minutes=2),
    )
    for _ in range(2):
        async with session_factory() as s:
            cj = await claim_next_job(s, worker_id="w:x04", job_types=["cluster_item"])
            await s.commit()
        assert cj is not None
        await run_cluster_item(
            session_factory,
            adapter,
            job=cj,
            worker_id="w:x04",
            claimed_attempt=cj.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
        )
    # Mark prim_1 completed enrichment
    async with session_factory() as s:
        p1_ref = await s.get(Item, prim_1.id)
        assert p1_ref is not None and p1_ref.cluster_id is not None
        shared_cid_1 = p1_ref.cluster_id
        s.add(
            ItemEnrichment(
                item_id=prim_1.id,
                is_current=True,
                status="completed",
                relevance_tier=3,
                tldr="Primary summary",
                takeaways=["P1"],
                depth_type="deep-dive",
                relevance_rationale="Primary rationale",
                model_name="qwen3.5",
            )
        )
        await sync_log.record(s, [SyncEvent("item", prim_1.id, "upsert")])
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{sec_1.id}",
            feed_id=feed_b.id,
            item_id=sec_1.id,
            priority=50,
            payload={"is_backfill": False},
        )
        enr_job_1 = await claim_next_job(s, worker_id="w:x04", job_types=["enrich_item"])
        await s.commit()
    assert enr_job_1 is not None

    async def _split_primary_before_inherit() -> None:
        async with session_factory() as s2:
            req = SyncPushRequest(
                mutations=[
                    SplitClusterMutation(
                        client_mutation_id=uuid.uuid4(),
                        client_timestamp=datetime.now(UTC),
                        type="split_cluster",
                        item_id=prim_1.id,
                        source_cluster_id=shared_cid_1,
                    )
                ]
            )
            res = await sync_push(s2, device_id=device_id, request=req)
            assert res.results[0].outcome == "applied"

    out_e1 = await run_enrich_item(
        session_factory,
        adapter,
        job=enr_job_1,
        worker_id="w:x04",
        claimed_attempt=enr_job_1.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        on_before_lazy_inherit=_split_primary_before_inherit,
    )
    assert out_e1.metric_status == "ok"
    async with session_factory() as s:
        e_sec1 = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == sec_1.id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one()
        assert e_sec1.status == "completed"
        assert e_sec1.inherited_from_item_id is None  # Fell back to LLM enrichment!

    # (c) enrich_item lazy inheritance Step A1 fallback #2: primary enrichment no longer completed
    url_inherit_2 = "https://x04.example.com/inherit-status"
    prim_2 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x04-p2",
        url=url_inherit_2,
        title="X04 Primary 2",
        fetched_at=now - timedelta(minutes=1),
    )
    sec_2 = await _seed_and_enqueue_cluster(
        session_factory,
        feed_b.id,
        guid="x04-s2",
        url=url_inherit_2,
        title="X04 Secondary 2",
        fetched_at=now,
    )
    for _ in range(2):
        async with session_factory() as s:
            cj = await claim_next_job(s, worker_id="w:x04", job_types=["cluster_item"])
            await s.commit()
        assert cj is not None
        await run_cluster_item(
            session_factory,
            adapter,
            job=cj,
            worker_id="w:x04",
            claimed_attempt=cj.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
        )
    async with session_factory() as s:
        s.add(
            ItemEnrichment(
                item_id=prim_2.id,
                is_current=True,
                status="completed",
                relevance_tier=3,
                tldr="Primary 2 summary",
                takeaways=["P2"],
                depth_type="deep-dive",
                relevance_rationale="Primary 2 rationale",
                model_name="qwen3.5",
            )
        )
        await sync_log.record(s, [SyncEvent("item", prim_2.id, "upsert")])
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{sec_2.id}",
            feed_id=feed_b.id,
            item_id=sec_2.id,
            priority=50,
            payload={"is_backfill": False},
        )
        enr_job_2 = await claim_next_job(s, worker_id="w:x04", job_types=["enrich_item"])
        await s.commit()
    assert enr_job_2 is not None

    async def _invalidate_primary_enr_before_inherit() -> None:
        async with session_factory() as s2:
            enr_row = (
                await s2.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == prim_2.id,
                        ItemEnrichment.is_current.is_(True),
                    )
                )
            ).scalar_one()
            enr_row.status = "failed"
            await sync_log.record(s2, [SyncEvent("item", prim_2.id, "upsert")])
            await s2.commit()

    out_e2 = await run_enrich_item(
        session_factory,
        adapter,
        job=enr_job_2,
        worker_id="w:x04",
        claimed_attempt=enr_job_2.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        on_before_lazy_inherit=_invalidate_primary_enr_before_inherit,
    )
    assert out_e2.metric_status == "ok"
    async with session_factory() as s:
        e_sec2 = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == sec_2.id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one()
        assert e_sec2.status == "completed"
        assert e_sec2.inherited_from_item_id is None


# ---------------------------------------------------------------------------
# X-06: Missing 1e-T08b concurrent writer lock-order barrier pairs
# ---------------------------------------------------------------------------


async def test_x06_missing_lock_order_writer_pairs_zero_deadlocks(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """X-06: Barrier-forced Pair 3 (sync_push split+restore vs cluster_item) and Pair 4
    (mark_cluster_item_failed vs split_cluster & extract_content) suffer zero 40P01 deadlocks."""
    device_id: uuid.UUID = api_env["device_id"]
    now = datetime.now(UTC)

    async with session_factory() as s:
        feed_a = await _create_feed(s, title="X06 Lock A")
        feed_b = await _create_feed(s, title="X06 Lock B")
        it_a = make_test_item(
            feed_a.id, guid="x06-a", url="https://x06.example.com/shared", title="X06 A"
        )
        it_b = make_test_item(
            feed_b.id, guid="x06-b", url="https://x06.example.com/shared", title="X06 B"
        )
        it_b.state = "expired"
        cid = uuid.uuid4()
        cl = Cluster(
            id=cid,
            representative_item_id=None,
            title="X06 Cluster",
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
            job_type="cluster_item",
            dedupe_key=f"item:{it_a.id}",
            feed_id=feed_a.id,
            item_id=it_a.id,
            priority=50,
            payload={"is_backfill": False, "chain_enrich": True},
        )
        job_c = await claim_next_job(s, worker_id="w:x06", job_types=["cluster_item"])
        await s.commit()
    assert job_c is not None

    # Pair 3: sync_push(split_cluster + archive-restore) vs cluster_item Step-3 write tx
    c_locked_items = asyncio.Event()
    release_c = asyncio.Event()

    async def _pause_c() -> None:
        c_locked_items.set()
        await asyncio.wait_for(release_c.wait(), timeout=3.0)

    adapter = ScriptedClusterAdapter()

    async def _run_c() -> Any:
        return await run_cluster_item(
            session_factory,
            adapter,
            job=job_c,
            worker_id="w:x06",
            claimed_attempt=job_c.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            on_before_lock_clusters=_pause_c,
        )

    async def _run_push_split_and_restore() -> Any:
        await asyncio.wait_for(c_locked_items.wait(), timeout=3.0)
        asyncio.get_running_loop().call_later(0.05, release_c.set)
        async with session_factory() as s_push:
            req = SyncPushRequest(
                mutations=[
                    SplitClusterMutation(
                        client_mutation_id=uuid.uuid4(),
                        client_timestamp=datetime.now(UTC),
                        type="split_cluster",
                        item_id=it_a.id,
                        source_cluster_id=cid,
                    ),
                    ItemSetStateMutation(
                        client_mutation_id=uuid.uuid4(),
                        client_timestamp=datetime.now(UTC),
                        type="item_set_state",
                        item_id=it_b.id,
                        state="unread",
                    ),
                ]
            )
            return await sync_push(s_push, device_id=device_id, request=req, max_attempts=1)

    c_res, push_res = await asyncio.gather(_run_c(), _run_push_split_and_restore())
    assert c_res.metric_status == "ok"
    assert [r.outcome for r in push_res.results] == ["applied", "applied"]

    # Pair 4: mark_cluster_item_failed (items -> clusters -> jobs -> sync_state)
    #         vs sync_push(split_cluster) AND _set_extraction_status(extract_content)
    async with session_factory() as s:
        it_p4a = make_test_item(
            feed_a.id, guid="x06-p4a", url="https://x06.example.com/p4", title="P4 A"
        )
        it_p4b = make_test_item(
            feed_b.id, guid="x06-p4b", url="https://x06.example.com/p4", title="P4 B"
        )
        it_p4c = make_test_item(
            feed_a.id, guid="x06-p4c", url="https://x06.example.com/p4", title="P4 C"
        )
        it_p4c.state = "expired"
        cid_p4 = uuid.uuid4()
        cl_p4 = Cluster(
            id=cid_p4,
            representative_item_id=None,
            title="P4 Cluster",
            item_count=2,
            first_seen_at=now,
            last_seen_at=now,
            updated_at=now,
        )
        s.add(cl_p4)
        await s.flush()
        it_p4a.cluster_id = cid_p4
        it_p4b.cluster_id = cid_p4
        # it_p4c has cluster_id=None so mark_cluster_item_failed joins cid_p4 under lock!
        s.add_all([it_p4a, it_p4b, it_p4c])
        await s.flush()
        cl_p4.representative_item_id = it_p4a.id
        await sync_log.record(
            s,
            [
                SyncEvent("item", it_p4a.id, "upsert"),
                SyncEvent("item", it_p4b.id, "upsert"),
                SyncEvent("item", it_p4c.id, "upsert"),
                SyncEvent("cluster", cid_p4, "upsert"),
            ],
        )
        await s.commit()

    f_locked_items = asyncio.Event()
    release_f = asyncio.Event()

    async def _pause_failed() -> None:
        f_locked_items.set()
        await asyncio.wait_for(release_f.wait(), timeout=3.0)

    async def _run_mark_failed() -> None:
        await mark_cluster_item_failed(
            session_factory,
            it_p4c.id,
            error_message="dead-letter barrier",
            chain_enrich=True,
            on_before_lock_clusters=_pause_failed,
        )

    async def _run_split_and_restore_p4() -> Any:
        # X-06-F1: Competitor locks BOTH it_p4c (Step 3c) AND cid_p4 (Step 3d), so inverting
        # mark_cluster_item_failed (clusters -> barrier -> items) deterministically deadlocks 40P01!
        await asyncio.wait_for(f_locked_items.wait(), timeout=3.0)
        asyncio.get_running_loop().call_later(0.05, release_f.set)
        async with session_factory() as s_push:
            req = SyncPushRequest(
                mutations=[
                    ItemSetStateMutation(
                        client_mutation_id=uuid.uuid4(),
                        client_timestamp=datetime.now(UTC),
                        type="item_set_state",
                        item_id=it_p4c.id,
                        state="unread",
                    ),
                    SplitClusterMutation(
                        client_mutation_id=uuid.uuid4(),
                        client_timestamp=datetime.now(UTC),
                        type="split_cluster",
                        item_id=it_p4a.id,
                        source_cluster_id=cid_p4,
                    ),
                ]
            )
            return await sync_push(s_push, device_id=device_id, request=req, max_attempts=1)

    async def _run_extract_p4() -> None:
        await asyncio.wait_for(f_locked_items.wait(), timeout=3.0)
        async with session_factory() as s_ext:
            await _set_extraction_status(
                s_ext,
                item_id=it_p4c.id,
                extraction_status="ok",
                extracted_text="Extracted full text under concurrent dead-letter.",
                content_hash="abc123",
            )
            await s_ext.commit()

    _, split_p4_res, _ = await asyncio.gather(
        _run_mark_failed(), _run_split_and_restore_p4(), _run_extract_p4()
    )
    assert [r.outcome for r in split_p4_res.results] == ["applied", "applied"]
    async with session_factory() as s:
        ref_p4c = await s.get(Item, it_p4c.id)
        assert ref_p4c is not None and ref_p4c.cluster_id is not None


# ---------------------------------------------------------------------------
# X-09: Re-clustering an item never calls confirm_same_story() against itself
# ---------------------------------------------------------------------------


async def test_x09_recluster_skips_self_borderline_confirm(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """X-09: Re-clustering representative item in its own cluster skips confirm_same_story()."""
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed_a = await _create_feed(s, title="X09 Feed A")
        feed_b = await _create_feed(s, title="X09 Feed B")
        await s.commit()

    it_a = await _seed_and_enqueue_cluster(
        session_factory,
        feed_a.id,
        guid="x09-a",
        url="https://x09.example.com/a",
        title="X09 Alpha",
        fetched_at=now - timedelta(minutes=5),
    )
    it_b = await _seed_and_enqueue_cluster(
        session_factory,
        feed_b.id,
        guid="x09-b",
        url="https://x09.example.com/b",
        title="X09 Beta",
        fetched_at=now - timedelta(minutes=4),
    )

    # First pass: A & B both embed to e_0 (high sim -> merge into 1 cluster)
    # Second pass (re-cluster A): A embeds at borderline cosine 0.84 to B (same cluster!)
    recluster_phase = False

    def _embed_x09(texts: list[str], _m: str | None) -> EmbeddingCallResult:
        vecs = [
            (
                _make_2d_angle(0.84, 8)
                if (recluster_phase and "X09 Alpha" in t)
                else _make_2d_angle(1.0, 8)
            )
            for t in texts
        ]
        return EmbeddingCallResult("nomic-embed-text:latest", 8, vecs, 10, 4)

    adapter = ScriptedClusterAdapter(
        embed_fn=_embed_x09,
        confirm_fn=lambda _a, _b: BorderlineConfirmResult(True, "should not be called", "qwen", 5),
    )

    for _ in range(2):
        async with session_factory() as s:
            cj = await claim_next_job(s, worker_id="w:x09", job_types=["cluster_item"])
            await s.commit()
        assert cj is not None
        await run_cluster_item(
            session_factory,
            adapter,
            job=cj,
            worker_id="w:x09",
            claimed_attempt=cj.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            settings=adapter.settings,
        )

    orig_matched_at = now - timedelta(hours=1)
    async with session_factory() as s:
        ra = await s.get(Item, it_a.id)
        rb = await s.get(Item, it_b.id)
        assert ra is not None and rb is not None
        assert ra.cluster_id is not None and ra.cluster_id == rb.cluster_id
        orig_cid = ra.cluster_id
        # Enqueue re-cluster of A after full-text extraction update
        ra.extracted_text = "Updated full text for Alpha."
        ra.cluster_matched_at = orig_matched_at
        await sync_log.record(s, [SyncEvent("item", it_a.id, "upsert")])
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it_a.id}",
            feed_id=feed_a.id,
            item_id=it_a.id,
            priority=50,
            payload={"is_backfill": False, "chain_enrich": False},
        )
        recluster_job = await claim_next_job(s, worker_id="w:x09", job_types=["cluster_item"])
        await s.commit()
    assert recluster_job is not None

    recluster_phase = True
    adapter.confirm_calls.clear()
    out = await run_cluster_item(
        session_factory,
        adapter,
        job=recluster_job,
        worker_id="w:x09",
        claimed_attempt=recluster_job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=adapter.settings,
    )
    assert adapter.confirm_calls == []
    assert out.cluster_id == orig_cid
    async with session_factory() as s:
        cl = await s.get(Cluster, orig_cid)
        ra_after = await s.get(Item, it_a.id)
        assert cl is not None and cl.item_count == 2
        # X-09-F1 / X-09-F2: Staying in place below auto_merge_threshold preserves provenance + ts!
        assert ra_after is not None
        assert ra_after.cluster_match_reason == "singleton"
        assert ra_after.cluster_match_similarity is None
        assert ra_after.cluster_matched_at == orig_matched_at

    # X-09-F1 / X-09-F2 part 2: Re-clustering a user_split item whose cluster gained a high-sim peer
    # must ALSO preserve cluster_match_reason == "user_split", similarity == None, & matched_at!
    split_matched_at = now - timedelta(hours=2)
    async with session_factory() as s:
        ra_split = await s.get(Item, it_a.id)
        assert ra_split is not None
        ra_split.cluster_match_reason = "user_split"
        ra_split.cluster_match_similarity = None
        ra_split.cluster_matched_at = split_matched_at
        ra_split.extracted_text = "Second update to user-split item."
        await sync_log.record(s, [SyncEvent("item", it_a.id, "upsert")])
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{it_a.id}",
            feed_id=feed_a.id,
            item_id=it_a.id,
            priority=50,
            payload={"is_backfill": False, "chain_enrich": False},
        )
        recluster_split_job = await claim_next_job(s, worker_id="w:x09", job_types=["cluster_item"])
        await s.commit()
    assert recluster_split_job is not None

    recluster_phase = False  # high cosine sim 1.0 >= auto_merge_threshold to sibling B!
    adapter.confirm_calls.clear()
    await run_cluster_item(
        session_factory,
        adapter,
        job=recluster_split_job,
        worker_id="w:x09",
        claimed_attempt=recluster_split_job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=adapter.settings,
    )
    assert adapter.confirm_calls == []
    async with session_factory() as s:
        ra_final = await s.get(Item, it_a.id)
        assert ra_final is not None
        assert ra_final.cluster_id == orig_cid
        assert ra_final.cluster_match_reason == "user_split"
        assert ra_final.cluster_match_similarity is None
        assert ra_final.cluster_matched_at == split_matched_at


# ---------------------------------------------------------------------------
# X-10: Star-restore cluster upsert & re_embed_items edge paths
# ---------------------------------------------------------------------------


async def test_x10_star_restore_cluster_upsert_and_reembed_edge_paths(
    api_env: dict[str, Any],
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """X-10: Star-restore emits cluster upsert; re_embed handles slot timeout and batch-size-1."""
    device_id: uuid.UUID = api_env["device_id"]
    now = datetime.now(UTC)
    async with session_factory() as s:
        feed_a = await _create_feed(s, title="X10 Feed A")
        feed_b = await _create_feed(s, title="X10 Feed B")
        it_a = make_test_item(
            feed_a.id, guid="x10-a", url="https://x10.example.com/1", title="X10 A"
        )
        it_b = make_test_item(
            feed_b.id, guid="x10-b", url="https://x10.example.com/2", title="X10 B"
        )
        it_a.state = "expired"
        cid = uuid.uuid4()
        cl = Cluster(
            id=cid,
            representative_item_id=None,
            title="X10 Cluster",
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
        sync_st = (await s.execute(sa.select(SyncState).where(SyncState.id == 1))).scalar_one()
        seq_before = sync_st.current_seq
        epoch = sync_st.instance_epoch
        await s.commit()

    # (a) Star unstarred item A in 2-item cluster -> emits cluster upsert in sync_pull!
    async with session_factory() as s:
        req = SyncPushRequest(
            mutations=[
                ItemSetStarredMutation(
                    client_mutation_id=uuid.uuid4(),
                    client_timestamp=datetime.now(UTC),
                    type="item_set_starred",
                    item_id=it_a.id,
                    is_starred=True,
                )
            ]
        )
        res = await sync_push(s, device_id=device_id, request=req)
        assert res.results[0].outcome == "applied"
    async with session_factory() as s:
        pull = await sync_pull(s, since_seq=seq_before, epoch=epoch, limit=100)
        cluster_upserts = [
            c for c in pull.changes if c.entity_type == "cluster" and c.op == "upsert"
        ]
        assert any(c.entity_id == cid for c in cluster_upserts)

    # (b) re_embed_items raises TimeoutError when LOCK_LLM_SLOT is held past wait_slot_seconds
    ok_adapter = ScriptedClusterAdapter()
    async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as locked:
        assert locked is True
        with pytest.raises(TimeoutError, match="LOCK_LLM_SLOT"):
            await re_embed_items(
                db_engine,
                session_factory,
                ok_adapter,
                wait_slot_seconds=0.1,
                settings=ok_adapter.settings,
            )

    # (c) re_embed_items with batch_size=1 handles LLMResponseTooLargeError cleanly
    oversize_adapter = ScriptedClusterAdapter(
        embed_fn=lambda _t, _m: LLMResponseTooLargeError("single item too large")
    )
    cfg_bs1 = Settings(
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_EMBED_MODEL="nomic-embed-text:latest",
        LLM_EMBED_BATCH_SIZE=1,
    )
    re_res = await re_embed_items(
        db_engine,
        session_factory,
        oversize_adapter,
        wait_slot_seconds=5.0,
        settings=cfg_bs1,
    )
    assert re_res.failed_count >= 2
    assert re_res.embedded_count == 0


# ---------------------------------------------------------------------------
# X-11: embed_unavailable_since clears & health stays clean when disabled
# ---------------------------------------------------------------------------


async def test_x11_embed_unavailable_clears_when_disabled(
    api_env: dict[str, Any],
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """X-11: Health hides stale outage when disabled & run_llm_once_slot clears DB marker."""
    client = api_env["client"]
    app = api_env["app"]
    app.state.llm_adapter = ScriptedClusterAdapter()
    now = datetime.now(UTC)

    async with session_factory() as s:
        feed = await _create_feed(s, title="X11 Feed")
        it = make_test_item(
            feed.id, guid="x11-1", url="https://x11.example.com/1", title="X11 Item"
        )
        it.semantic_pending_reason = "embed_outage"
        s.add(it)
        st = await s.get(AppSettings, 1)
        assert st is not None
        st.clustering_enabled = True
        st.embed_unavailable_since = now - timedelta(minutes=10)
        st.embed_last_error = "old embed outage"
        await sync_log.record(
            s,
            [
                SyncEvent("item", it.id, "upsert"),
                SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert"),
            ],
        )
        await s.commit()

    # Baseline: with clustering_enabled=True, stale outage & pending count ARE reported
    resp_on = await client.get("/api/v1/system/health")
    assert resp_on.status_code == 200
    emb_on = resp_on.json()["embedding"]
    assert emb_on["breaker_open"] is True
    assert emb_on["unavailable_since"] is not None
    assert emb_on["semantic_pending_count"] == 1

    # With clustering_enabled=False, /system/health must not report stale breaker or pending count
    async with session_factory() as s:
        st2 = await s.get(AppSettings, 1)
        assert st2 is not None
        st2.clustering_enabled = False
        await sync_log.record(s, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")])
        await s.commit()

    resp = await client.get("/api/v1/system/health")
    assert resp.status_code == 200
    emb = resp.json()["embedding"]
    assert emb["breaker_open"] is False
    assert emb["unavailable_since"] is None
    assert emb["semantic_pending_count"] == 0

    # With LLM_EMBED_MODEL="", run_llm_once_slot invokes clear_worker_embed_outage and clears DB!
    cfg_disabled = Settings(
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_EMBED_MODEL="",
    )
    disabled_adapter = ScriptedClusterAdapter(embed_model="")
    io_done = asyncio.Event()
    io_done.set()
    await run_llm_once_slot(
        db_engine,
        session_factory,
        disabled_adapter,
        worker_id="w:x11-disabled",
        deadline=time.monotonic() + 5.0,
        work_changed=asyncio.Event(),
        io_done=io_done,
        allowed_job_types=("cluster_item",),
        settings=cfg_disabled,
    )
    async with session_factory() as s:
        st_row = await s.get(AppSettings, 1)
        assert st_row is not None
        assert st_row.embed_unavailable_since is None
        assert st_row.embed_last_error is None
