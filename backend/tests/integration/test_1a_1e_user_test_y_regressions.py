"""Real-PostgreSQL integration regression tests for 1a-1e user-test findings (Y-01..Y-07)."""

from __future__ import annotations

import math
import pathlib
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.conftest import StubSafeHttpClient
from tests.integration.test_1d_enrichment_pipeline import _fake_call_result
from tests.integration.test_1e_clustering_pipeline import ScriptedClusterAdapter

from smartrss.config import Settings
from smartrss.db.models import (
    Cluster,
    ClusterExclusion,
    Feed,
    Item,
    ItemEmbedding,
    ItemEnrichment,
    SyncChange,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.domain.url_canon import compute_body_hash, compute_text_hash
from smartrss.jobs.queue import claim_next_job
from smartrss.llm.adapter import EmbeddingCallResult
from smartrss.search.fts import reindex_all_items, search_items
from smartrss.security.safe_http import DomainRateLimiter, FetchResult
from smartrss.sync.service import sync_bootstrap
from smartrss.worker.stages.cluster_item import run_cluster_item
from smartrss.worker.stages.enrich_item import run_enrich_item
from smartrss.worker.stages.extract_content import (
    repair_duplicate_extracted_bodies,
    run_extract_content,
)

_FIXTURES_DIR = pathlib.Path(__file__).resolve().parents[1] / "fixtures"
_REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]


def _orthogonal_embed_fn(texts: list[str], model: str | None) -> EmbeddingCallResult:
    """Deterministic embedder: identical boilerplate texts map to [1,0,0,0], distinct RSS texts
    map to orthogonal unit basis vectors so shared boilerplate auto-merges while RSS texts don't."""
    out: list[list[float]] = []
    for t in texts:
        if "UK government rejects national consultation on AI datacenters" in t:
            out.append([1.0, 0.0, 0.0, 0.0])
        elif "BOFH" in t:
            out.append([0.0, 1.0, 0.0, 0.0])
        elif "Smartphone" in t:
            out.append([0.0, 0.0, 1.0, 0.0])
        elif "Quantum" in t:
            out.append([0.0, 0.0, 0.0, 1.0])
        else:
            v = [0.5, 0.5, 0.5, 0.5]
            norm = math.sqrt(sum(x * x for x in v))
            out.append([x / norm for x in v])
    return EmbeddingCallResult(
        model_name=model or "nomic-embed-text:latest",
        dimensions=4,
        vectors=out,
        prompt_tokens=16,
        latency_ms=5,
    )


async def _seed_feed(session: AsyncSession, *, url: str, title: str) -> Feed:
    feed = Feed(
        id=uuid.uuid4(),
        feed_url=url,
        title=title,
        status="active",
        health_state="healthy",
        poll_interval_minutes=60,
        fetch_full_text=True,
    )
    session.add(feed)
    await session.flush()
    await sync_log.record(session, [SyncEvent("feed", feed.id, "upsert")])
    return feed


def _make_item(
    feed: Feed,
    *,
    guid: str,
    url: str,
    title: str,
    raw_summary: str | None = None,
    extracted_text: str | None = None,
    extraction_status: str = "pending",
    state: str = "unread",
    fetched_at: datetime | None = None,
) -> Item:
    ts = fetched_at or datetime.now(UTC)
    return Item(
        id=uuid.uuid4(),
        feed_id=feed.id,
        guid=guid,
        raw_url=url,
        canonical_url=url,
        title=title,
        raw_summary=raw_summary,
        extracted_text=extracted_text,
        extraction_status=extraction_status,
        state=state,
        fetched_at=ts,
        read_state_updated_at=ts,
        starred_updated_at=ts,
    )


@pytest.mark.asyncio
async def test_y05_duplicate_boilerplate_extraction_downgrades_both_and_prevents_false_merge(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Y-05: Two (and three) Register-style items extracting to the same sidebar block all end up
    fallback_rss, never embed the shared sidebar, and stay in separate singleton clusters."""
    html_a = (_FIXTURES_DIR / "article_register_boilerplate_a.html").read_bytes()
    html_b = (_FIXTURES_DIR / "article_register_boilerplate_b.html").read_bytes()
    html_c = html_b.replace(
        b"Smartphone shipments stall as component costs rise",
        b"Quantum processor benchmark shows error correction gains",
    )

    url_a = "https://www.theregister.com/2026/11/29/bofh/"
    url_b = "https://www.theregister.com/2026/11/29/smartphones/"
    url_c = "https://www.theregister.com/2026/11/29/quantum/"
    now = datetime.now(UTC)

    async with session_factory() as s:
        feed = await _seed_feed(
            s, url="https://www.theregister.com/headlines.atom", title="The Register"
        )
        item_a = _make_item(
            feed,
            guid="reg-a",
            url=url_a,
            title="BOFH: I've started, so I'll blame someone else",
            raw_summary=(
                "<p>BOFH episode where Simon tricks the new VP into rebooting tape drives.</p>"
            ),
            extraction_status="pending",
            fetched_at=now - timedelta(minutes=2),
        )
        item_b = _make_item(
            feed,
            guid="reg-b",
            url=url_b,
            title="Smartphone shipments stall as component costs rise",
            raw_summary=(
                "<p>Smartphone OEMs report slower Q4 handset shipments due to DRAM pricing.</p>"
            ),
            extraction_status="pending",
            fetched_at=now - timedelta(minutes=1),
        )
        item_c = _make_item(
            feed,
            guid="reg-c",
            url=url_c,
            title="Quantum processor benchmark shows error correction gains",
            raw_summary=(
                "<p>Quantum lab demonstrates logical qubit error suppression below threshold.</p>"
            ),
            extraction_status="pending",
            fetched_at=now,
        )
        s.add_all([item_a, item_b, item_c])
        await s.flush()
        await sync_log.record(
            s,
            [
                SyncEvent("item", item_a.id, "upsert"),
                SyncEvent("item", item_b.id, "upsert"),
                SyncEvent("item", item_c.id, "upsert"),
            ],
        )
        await s.commit()
        id_a, id_b, id_c = item_a.id, item_b.id, item_c.id

    responses_1 = {
        url_a: FetchResult(200, url_a, None, {"content-type": "text/html"}, html_a, "text/html"),
        url_b: FetchResult(200, url_b, None, {"content-type": "text/html"}, html_b, "text/html"),
        url_c: FetchResult(200, url_c, None, {"content-type": "text/html"}, html_c, "text/html"),
    }
    stub_http = StubSafeHttpClient(lambda u, _h: responses_1[u])
    limiter = DomainRateLimiter(min_interval_seconds=0.0)
    adapter = ScriptedClusterAdapter(embed_fn=_orthogonal_embed_fn)
    cfg = Settings(
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        LLM_EMBED_MODEL="nomic-embed-text:latest",
    )

    # 1. Extract Item A first -> stored as ok initially, then clustered with boilerplate vector
    out_a = await run_extract_content(session_factory, stub_http, limiter, item_id=id_a)
    assert out_a.extraction_status == "ok"

    async with session_factory() as s:
        job_a1 = await claim_next_job(s, worker_id="w-y05", job_types=("cluster_item",))
        await s.commit()
    assert job_a1 is not None and job_a1.item_id == id_a
    await run_cluster_item(
        session_factory,
        adapter,
        job=job_a1,
        worker_id="w-y05",
        claimed_attempt=job_a1.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=cfg,
    )
    adapter.embed_calls.clear()

    # 2. Extract Item B -> matches Item A's body_hash -> BOTH downgraded to fallback_rss!
    out_b = await run_extract_content(session_factory, stub_http, limiter, item_id=id_b)
    assert out_b.extraction_status == "fallback_rss"
    assert out_b.boilerplate_downgraded_peers == 1

    # 3. Extract Item C (odd-N test!) -> immediately caught via persisted extracted_body_hash!
    out_c = await run_extract_content(session_factory, stub_http, limiter, item_id=id_c)
    assert out_c.extraction_status == "fallback_rss"
    assert out_c.boilerplate_downgraded_peers == 0

    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(Item).where(Item.id.in_([id_a, id_b, id_c]))))
            .scalars()
            .all()
        )
        by_id = {r.id: r for r in rows}
        for iid in (id_a, id_b, id_c):
            assert by_id[iid].extraction_status == "fallback_rss"
            assert by_id[iid].extracted_text is None
            assert by_id[iid].extracted_body_hash is not None
        assert (
            by_id[id_a].extracted_body_hash
            == by_id[id_b].extracted_body_hash
            == by_id[id_c].extracted_body_hash
        )
        # Item A's stale boilerplate embedding was deleted on downgrade
        stale_emb = (
            await s.execute(sa.select(ItemEmbedding).where(ItemEmbedding.item_id == id_a))
        ).scalar_one_or_none()
        assert stale_emb is None

    # 4. Drain cluster_item jobs -> none embed shared sidebar; all stay distinct singletons
    while True:
        async with session_factory() as s:
            cjob = await claim_next_job(s, worker_id="w-y05", job_types=("cluster_item",))
            await s.commit()
        if cjob is None:
            break
        await run_cluster_item(
            session_factory,
            adapter,
            job=cjob,
            worker_id="w-y05",
            claimed_attempt=cjob.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            settings=cfg,
        )

    assert len(adapter.embed_calls) >= 3
    for batch in adapter.embed_calls:
        for text in batch:
            assert "UK government rejects national consultation on AI datacenters" not in text

    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(Item).where(Item.id.in_([id_a, id_b, id_c]))))
            .scalars()
            .all()
        )
        cluster_ids = {r.cluster_id for r in rows}
        assert None not in cluster_ids
        assert len(cluster_ids) == 3  # Zero false merges!


@pytest.mark.asyncio
async def test_y05_same_site_cross_feed_boilerplate_downgraded(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Y-05: Duplicate boilerplate across two feeds on the same site host is also downgraded."""
    html_a = (_FIXTURES_DIR / "article_register_boilerplate_a.html").read_bytes()
    html_b = (_FIXTURES_DIR / "article_register_boilerplate_b.html").read_bytes()
    url_a = "https://www.theregister.com/2026/11/29/feed1_article/"
    url_b = "https://www.theregister.com/2026/11/29/feed2_article/"
    now = datetime.now(UTC)

    async with session_factory() as s:
        feed1 = await _seed_feed(
            s, url="https://www.theregister.com/headlines.atom", title="Register Main"
        )
        feed2 = await _seed_feed(
            s, url="https://www.theregister.com/security/headlines.atom", title="Register Sec"
        )
        it1 = _make_item(
            feed1,
            guid="f1-a",
            url=url_a,
            title="Article 1",
            raw_summary="<p>Summary 1</p>",
            extraction_status="pending",
            fetched_at=now - timedelta(minutes=1),
        )
        it2 = _make_item(
            feed2,
            guid="f2-b",
            url=url_b,
            title="Article 2",
            raw_summary="<p>Summary 2</p>",
            extraction_status="pending",
            fetched_at=now,
        )
        s.add_all([it1, it2])
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("item", it1.id, "upsert"), SyncEvent("item", it2.id, "upsert")]
        )
        await s.commit()
        id1, id2 = it1.id, it2.id

    responses_2 = {
        url_a: FetchResult(200, url_a, None, {"content-type": "text/html"}, html_a, "text/html"),
        url_b: FetchResult(200, url_b, None, {"content-type": "text/html"}, html_b, "text/html"),
    }
    stub_http = StubSafeHttpClient(lambda u, _h: responses_2[u])
    limiter = DomainRateLimiter(min_interval_seconds=0.0)

    r1 = await run_extract_content(session_factory, stub_http, limiter, item_id=id1)
    assert r1.extraction_status == "ok"
    r2 = await run_extract_content(session_factory, stub_http, limiter, item_id=id2)
    assert r2.extraction_status == "fallback_rss"
    assert r2.boilerplate_downgraded_peers == 1

    async with session_factory() as s:
        refreshed1 = await s.get(Item, id1)
        refreshed2 = await s.get(Item, id2)
        assert refreshed1 is not None and refreshed1.extraction_status == "fallback_rss"
        assert refreshed1.extracted_text is None
        assert refreshed2 is not None and refreshed2.extraction_status == "fallback_rss"
        assert refreshed2.extracted_text is None


@pytest.mark.asyncio
async def test_y05_repair_duplicate_extracted_bodies_breaks_false_cluster_and_preserves_splits(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Y-05 repair: previously-affected 'read' Register items are downgraded, detached from a
    stale multi-item false cluster, re-embedded, and re-enriched while preserving user_split
    and cluster_exclusions rows."""
    shared_sidebar = (
        "AI - UK government rejects national consultation on AI datacenters after grid planners "
        "warned upgrades would take years across rural counties."
    )
    body_hash = compute_body_hash(shared_sidebar)
    assert body_hash is not None
    now = datetime.now(UTC)

    async with session_factory() as s:
        feed = await _seed_feed(
            s, url="https://www.theregister.com/headlines.atom", title="The Register"
        )
        c_false = Cluster(
            id=uuid.uuid4(),
            title="BOFH: Blame someone else",
            first_seen_at=now - timedelta(hours=2),
            last_seen_at=now - timedelta(hours=1),
            item_count=2,
        )
        c_split = Cluster(
            id=uuid.uuid4(),
            title="Quantum processor benchmark",
            first_seen_at=now - timedelta(hours=1),
            last_seen_at=now - timedelta(hours=1),
            item_count=1,
        )
        s.add_all([c_false, c_split])
        await s.flush()

        it_a = _make_item(
            feed,
            guid="rep-a",
            url="https://www.theregister.com/2026/11/29/rep-a/",
            title="BOFH: Blame someone else",
            raw_summary="<p>BOFH episode about tape drives.</p>",
            extracted_text=shared_sidebar,
            extraction_status="ok",
            state="read",
            fetched_at=now - timedelta(hours=2),
        )
        it_a.extracted_body_hash = body_hash
        it_a.cluster_id = c_false.id
        it_a.cluster_match_reason = "singleton"

        it_b = _make_item(
            feed,
            guid="rep-b",
            url="https://www.theregister.com/2026/11/29/rep-b/",
            title="Smartphone shipments stall",
            raw_summary="<p>Smartphone OEMs cut Q4 orders due to DRAM prices.</p>",
            extracted_text=shared_sidebar,
            extraction_status="ok",
            state="read",
            fetched_at=now - timedelta(hours=1, minutes=30),
        )
        it_b.extracted_body_hash = body_hash
        it_b.cluster_id = c_false.id
        it_b.cluster_match_reason = "embedding_auto"

        it_c = _make_item(
            feed,
            guid="rep-c",
            url="https://www.theregister.com/2026/11/29/rep-c/",
            title="Quantum processor benchmark",
            raw_summary="<p>Quantum lab shows error correction milestone.</p>",
            extracted_text=shared_sidebar,
            extraction_status="ok",
            state="read",
            fetched_at=now - timedelta(hours=1),
        )
        it_c.extracted_body_hash = body_hash
        it_c.cluster_id = c_split.id
        it_c.cluster_match_reason = "user_split"

        s.add_all([it_a, it_b, it_c])
        await s.flush()
        c_false.representative_item_id = it_a.id
        c_split.representative_item_id = it_c.id

        # Owner split exclusion for C -> c_false must survive repair!
        s.add(ClusterExclusion(item_id=it_c.id, excluded_cluster_id=c_false.id))

        # Stale boilerplate embeddings & bogus enrichments on all 3
        for it in (it_a, it_b, it_c):
            s.add(
                ItemEmbedding(
                    item_id=it.id,
                    model_name="nomic-embed-text:latest",
                    dimensions=4,
                    input_kind="nomic_clustering_v1",
                    input_hash="stale-hash",
                    embedding=[1.0, 0.0, 0.0, 0.0],
                )
            )
            s.add(
                ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=it.id,
                    is_current=True,
                    status="completed",
                    model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                    tldr="Bogus UK AI datacenter sidebar roundup",
                    takeaways=["Bogus takeaway"],
                    depth_type="news-brief",
                    relevance_tier=2,
                    relevance_rationale="Wrong sidebar rationale",
                )
            )

        await sync_log.record(
            s,
            [
                SyncEvent("item", it_a.id, "upsert"),
                SyncEvent("item", it_b.id, "upsert"),
                SyncEvent("item", it_c.id, "upsert"),
                SyncEvent("cluster", c_false.id, "upsert"),
            ],
        )
        await s.commit()
        id_a, id_b, id_c = it_a.id, it_b.id, it_c.id
        c_false_id, c_split_id = c_false.id, c_split.id

    # Run repair
    res = await repair_duplicate_extracted_bodies(session_factory)
    assert res.duplicate_hashes_found == 1
    assert res.items_downgraded == 3
    assert res.recluster_enqueued == 3

    # Verify idempotency immediately
    res2 = await repair_duplicate_extracted_bodies(session_factory)
    assert res2.duplicate_hashes_found == 0
    assert res2.items_downgraded == 0

    # Drain cluster_item and enrich_item repair jobs
    seen_enrich_prompts: list[str] = []

    def _enrich_fn(messages: list[dict[str, str]], _model: str) -> object:
        user_msg = messages[1]["content"]
        seen_enrich_prompts.append(user_msg)
        return _fake_call_result(tldr="Repaired RSS-based summary")

    adapter = ScriptedClusterAdapter(embed_fn=_orthogonal_embed_fn, enrich_fn=_enrich_fn)
    cfg = Settings(
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        LLM_EMBED_MODEL="nomic-embed-text:latest",
    )

    while True:
        async with session_factory() as s:
            cjob = await claim_next_job(s, worker_id="w-rep", job_types=("cluster_item",))
            await s.commit()
        if cjob is None:
            break
        await run_cluster_item(
            session_factory,
            adapter,
            job=cjob,
            worker_id="w-rep",
            claimed_attempt=cjob.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            settings=cfg,
        )

    while True:
        async with session_factory() as s:
            ejob = await claim_next_job(s, worker_id="w-rep", job_types=("enrich_item",))
            await s.commit()
        if ejob is None:
            break
        await run_enrich_item(
            session_factory,
            adapter,
            job=ejob,
            worker_id="w-rep",
            claimed_attempt=ejob.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            settings=cfg,
        )

    # All 3 already-read items were re-enriched with real RSS text (never sidebar text!)
    assert len(seen_enrich_prompts) == 3
    for prompt_txt in seen_enrich_prompts:
        assert "UK government rejects national consultation" not in prompt_txt

    async with session_factory() as s:
        ra = await s.get(Item, id_a)
        rb = await s.get(Item, id_b)
        rc = await s.get(Item, id_c)
        assert ra is not None and rb is not None and rc is not None
        # A and B were detached from the false cluster -> 3 distinct singletons
        assert len({ra.cluster_id, rb.cluster_id, rc.cluster_id}) == 3
        # C's owner split survived intact
        assert rc.cluster_id == c_split_id
        assert rc.cluster_match_reason == "user_split"
        excl = (
            await s.execute(
                sa.select(ClusterExclusion).where(
                    ClusterExclusion.item_id == id_c,
                    ClusterExclusion.excluded_cluster_id == c_false_id,
                )
            )
        ).scalar_one_or_none()
        assert excl is not None
        # False cluster c_false emitted a 'delete' tombstone when dropping 2 -> 1
        tombstone = (
            await s.execute(
                sa.select(SyncChange).where(
                    SyncChange.entity_type == "cluster",
                    SyncChange.entity_id == c_false_id,
                    SyncChange.op == "delete",
                )
            )
        ).scalar_one_or_none()
        assert tombstone is not None
        # Current enrichments updated to repaired summary on all 3
        enrs = (
            (
                await s.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id.in_([id_a, id_b, id_c]),
                        ItemEnrichment.is_current.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(enrs) == 3
        assert all(e.tldr == "Repaired RSS-based summary" for e in enrs)


@pytest.mark.asyncio
async def test_y05_sync_and_fts_gate_extracted_text_on_ok_status(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Y-05 defense in depth: even if a non-ok row still holds extracted_text, sync lead_excerpt,
    FTS reindex, and search snippets ignore it and use raw_summary instead."""
    sentinel = "BOILERPLATE_SENTINEL_ZYX987"
    async with session_factory() as s:
        feed = await _seed_feed(s, url="https://gate.example.com/feed.xml", title="Gate Feed")
        item = _make_item(
            feed,
            guid="gate-1",
            url="https://gate.example.com/1",
            title="Real article title",
            raw_summary="<p>Authentic summary text about Rust async runtimes.</p>",
            extracted_text=f"{sentinel} repeated sidebar text",
            extraction_status="fallback_rss",
        )
        item.content_hash = compute_text_hash(item.title, item.raw_summary)
        s.add(item)
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await s.commit()
        iid = item.id

    await reindex_all_items(session_factory, fts_language="english")

    async with session_factory() as s:
        boot = await sync_bootstrap(s, cursor=None, limit=50)
        synced = [it for it in boot.items if it.id == iid]
        assert len(synced) == 1
        assert synced[0].lead_excerpt is not None
        assert sentinel not in synced[0].lead_excerpt
        assert "Authentic summary text" in synced[0].lead_excerpt

        # Searching for the boilerplate sentinel returns 0 results
        hit_sentinel = await search_items(s, q=sentinel, fts_language="english")
        assert len(hit_sentinel.results) == 0

        # Searching for the real summary finds the item and snippet excludes sentinel
        hit_real = await search_items(s, q="Authentic", fts_language="english")
        assert len(hit_real.results) == 1
        assert hit_real.results[0].lead_excerpt is not None
        assert sentinel not in hit_real.results[0].lead_excerpt
        snippet_text = " ".join(
            frag.text for group in hit_real.results[0].snippet for frag in group
        )
        assert sentinel not in snippet_text


@pytest.mark.asyncio
async def test_y06_poll_feed_survives_stale_connection_read_error(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Y-06: poll_feed succeeds with status='ok' and consecutive_errors=0 when a reused
    pooled connection raises httpcore.ReadError before response bytes arrive."""
    import ipaddress

    import httpcore
    from tests.conftest import make_rss_xml
    from tests.unit.test_1a_1e_user_test_y_findings import (
        _CountingNetworkBackend,
        _KeepAliveStubStream,
    )

    from smartrss.security.safe_http import SafeHttpClient, SafeTransport, SSRFPolicy
    from smartrss.worker.stages.poll_feed import run_poll_feed

    rss_bytes = make_rss_xml(
        title="Daemon Stale Socket Feed",
        entries=[
            {
                "guid": "y06-1",
                "link": "https://stale.example.com/post-1",
                "title": "Post 1",
                "summary": "Body 1",
            }
        ],
    )
    http_resp = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/rss+xml\r\n"
        b"Connection: keep-alive\r\n"
        + f"Content-Length: {len(rss_bytes)}\r\n\r\n".encode("ascii")
        + rss_bytes
    )

    async def _resolver(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    def _stream_factory(idx: int) -> _KeepAliveStubStream:
        if idx == 0:
            # First poll succeeds; second poll on the reused socket hits stale ReadError
            return _KeepAliveStubStream([http_resp, httpcore.ReadError("")])
        return _KeepAliveStubStream([http_resp])

    backend = _CountingNetworkBackend(_stream_factory)
    policy = SSRFPolicy(resolver=_resolver)
    transport = SafeTransport(policy, network_backend=backend, keepalive_expiry=60.0)

    async with session_factory() as s:
        feed = await _seed_feed(
            s, url="http://stale.example.com/feed.xml", title="Daemon Stale Socket Feed"
        )
        await s.commit()
        feed_id = feed.id

    async with SafeHttpClient(policy=policy, transport=transport) as http_client:
        out1 = await run_poll_feed(session_factory, http_client, feed_id=feed_id)
        assert out1.metric_status == "ok"
        assert len(backend.connect_calls) == 1

        # Second poll hits stale ReadError on conn 0, retries cleanly on fresh conn 1
        out2 = await run_poll_feed(session_factory, http_client, feed_id=feed_id)
        assert out2.metric_status == "ok"
        assert len(backend.connect_calls) == 2

    async with session_factory() as s:
        refreshed = await s.get(Feed, feed_id)
        assert refreshed is not None
        assert refreshed.health_state == "healthy"
        assert refreshed.consecutive_errors == 0
        assert refreshed.last_error is None


@pytest.mark.asyncio
async def test_y08_restore_drill_verifies_1d_1e_tables_and_pgvector(
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    tmp_path: pathlib.Path,
) -> None:
    """Y-08: restore-drill.sh verifies 1d/1e durable tables (clusters, cluster_exclusions,
    item_embeddings, item_enrichments, item_tags, tags, etc.) and pgvector usability;
    dumps missing item_embeddings or clusters fail the drill, while a full dump passes."""
    import os
    import subprocess
    from urllib.parse import urlsplit

    from smartrss.db.models import Category, Device, ItemTag, Tag

    now = datetime.now(UTC)
    async with session_factory() as s:
        cat = Category(id=uuid.uuid4(), name="Tech", sort_order=0)
        dev = Device(
            id=uuid.uuid4(),
            name="drill-dev",
            platform="ubuntu",
            token_hash="0" * 64,
        )
        s.add_all([cat, dev])
        await s.flush()

        feed = await _seed_feed(s, url="https://drill.example.com/feed.xml", title="Drill Feed")
        feed.category_id = cat.id

        c1 = Cluster(
            id=uuid.uuid4(),
            title="Drill cluster 1",
            first_seen_at=now,
            last_seen_at=now,
            item_count=1,
        )
        c2 = Cluster(
            id=uuid.uuid4(),
            title="Drill cluster 2",
            first_seen_at=now,
            last_seen_at=now,
            item_count=1,
        )
        s.add_all([c1, c2])
        await s.flush()

        item = _make_item(
            feed,
            guid="drill-1",
            url="https://drill.example.com/1",
            title="Drill Article",
            raw_summary="<p>Drill summary</p>",
            extracted_text="Drill body text",
            extraction_status="ok",
            fetched_at=now,
        )
        item.cluster_id = c1.id
        s.add(item)
        await s.flush()
        c1.representative_item_id = item.id

        tag = Tag(id=uuid.uuid4(), slug="systems", display_name="Systems")
        s.add(tag)
        await s.flush()
        s.add(ItemTag(item_id=item.id, tag_id=tag.id))
        s.add(ClusterExclusion(item_id=item.id, excluded_cluster_id=c2.id))
        s.add(
            ItemEmbedding(
                item_id=item.id,
                model_name="nomic-embed-text:latest",
                dimensions=4,
                input_kind="nomic_clustering_v1",
                input_hash="drill-hash",
                embedding=[1.0, 0.0, 0.0, 0.0],
            )
        )
        s.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=item.id,
                is_current=True,
                status="completed",
                model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                tldr="Drill summary",
                takeaways=["Takeaway 1"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="Relevant",
            )
        )
        await sync_log.record(
            s,
            [
                SyncEvent("category", cat.id, "upsert"),
                SyncEvent("item", item.id, "upsert"),
            ],
        )
        await s.commit()

    parsed = urlsplit(test_db_url)
    pg_user = parsed.username or "smartrss"
    pg_pass = parsed.password or "dev-test-only"
    pg_host = parsed.hostname or "127.0.0.1"
    pg_port = parsed.port or 5433
    pg_db = parsed.path.lstrip("/")
    drill_db = f"smartrss_y08_drill_{uuid.uuid4().hex[:6]}"
    repo_root = _REPO_ROOT

    def _pg_dump(dest: pathlib.Path, *extra_args: str) -> None:
        cmd = [
            "docker",
            "compose",
            "--profile",
            "test",
            "exec",
            "-T",
            "db-test",
            "pg_dump",
            "-U",
            pg_user,
            "-d",
            pg_db,
            "-Fc",
            *extra_args,
        ]
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            env={**os.environ, "POSTGRES_PASSWORD": pg_pass},
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, f"pg_dump failed: {proc.stderr.decode()}"
        dest.write_bytes(proc.stdout)

    def _run_drill(dump_path: pathlib.Path) -> subprocess.CompletedProcess[str]:
        drill_url = f"postgresql+psycopg://{pg_user}:{pg_pass}@{pg_host}:{pg_port}/{drill_db}"
        env = {
            **os.environ,
            "DRILL_SKIP_DOTENV": "1",
            "DRILL_COMPOSE_PROFILE": "test",
            "DRILL_DB_SERVICE": "db-test",
            "DRILL_DB_NAME": drill_db,
            "DRILL_DATABASE_URL": drill_url,
            "DRILL_USE_LOCAL_CLI": "1",
            "POSTGRES_USER": pg_user,
            "POSTGRES_PASSWORD": pg_pass,
            "POSTGRES_DB": pg_db,
        }
        return subprocess.run(
            ["bash", str(repo_root / "scripts" / "restore-drill.sh"), str(dump_path)],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Full dump -> PASSES, verifies 1d/1e counts & pgvector usability
    full_dump = tmp_path / "full.dump"
    _pg_dump(full_dump)
    res_full = _run_drill(full_dump)
    assert res_full.returncode == 0, f"Full drill failed:\n{res_full.stderr}\n{res_full.stdout}"
    assert "item_embeddings=1" in res_full.stdout
    assert "clusters=2" in res_full.stdout
    assert "cluster_exclusions=1" in res_full.stdout
    assert "item_enrichments=1" in res_full.stdout
    assert "[restore-drill] PASS" in res_full.stdout

    # 2. Dump with emptied item_embeddings -> FAILS naming item_embeddings
    no_emb_dump = tmp_path / "no_embeddings.dump"
    _pg_dump(no_emb_dump, "--exclude-table-data=item_embeddings")
    res_no_emb = _run_drill(no_emb_dump)
    assert res_no_emb.returncode != 0, (
        f"Expected failure when item_embeddings is empty:\n{res_no_emb.stdout}"
    )
    assert "item_embeddings" in res_no_emb.stderr

    # 3. Dump with emptied clusters (no FK error: take a dump with item.cluster_id=NULL & clusters=0
    # while production has clusters=2) -> FAILS specifically on the drill's clusters count check!
    item_id = item.id
    c1_id = c1.id
    async with session_factory() as s:
        row_it = await s.get(Item, item_id)
        assert row_it is not None
        row_it.cluster_id = None
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", item_id, "upsert")])
        await s.commit()
    no_clusters_dump = tmp_path / "no_clusters.dump"
    _pg_dump(
        no_clusters_dump,
        "--exclude-table-data=clusters",
        "--exclude-table-data=cluster_exclusions",
    )
    async with session_factory() as s:
        row_it = await s.get(Item, item_id)
        assert row_it is not None
        row_it.cluster_id = c1_id
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", item_id, "upsert")])
        await s.commit()

    res_no_clusters = _run_drill(no_clusters_dump)
    assert res_no_clusters.returncode != 0, (
        f"Expected failure when clusters is empty:\n{res_no_clusters.stdout}"
    )
    assert "Table 'clusters'" in res_no_clusters.stderr
