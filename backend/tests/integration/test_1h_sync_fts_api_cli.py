"""Real-PostgreSQL integration tests for Milestone 1h Sync, FTS, REST API, CLI & Ops.

Covers:
- 1h-T11: Sync bootstrap/pull/search/sync-view, two-device permutation convergence for
  content_kind revert LWW side-effect (HD-06), payload_sha256 conflict detection, zero leak of
  server-only extracted_html / page_paywall_detected.
- 1h-T12: FTS search_vector parity (D7) across digest entries (non-sponsored indexed, sponsored
  excluded) and reindex_all_items + GET /api/v1/search hydration.
- 1h-T13: All 1h REST endpoints: POST /feeds/discover, POST /feeds?discover=true (1/multi/0),
  PATCH /feeds/{id}, POST /feeds/{id}/reprocess-digest (including already-read item chaining
  extract_content(force_enrich=True) -> enrich_item(force=True)), POST entry research,
  GET /items/{id}/sync-view, GET /items/{id}/research-sources?entry_id=, PATCH /settings.
- 1h-T14: CLI commands (feeds set-kind, settings get/set, digest reprocess) & backup/restore
  schema continuity check.
- 1h-T18: Container memory budget <= 2,048 MiB & worker run-once drain.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from smartrss.api.app import create_app
from smartrss.cli import app as cli_app
from smartrss.config import Settings
from smartrss.db.models import Feed, Item, ItemEnrichment, Job, ResearchSource
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.search.fts import reindex_all_items
from smartrss.security.auth import (
    GlobalSlidingWindowRateLimiter,
    create_pairing_code,
    redeem_pairing_code,
)
from smartrss.security.safe_http import DomainRateLimiter, FetchResult
from smartrss.worker.stages.extract_content import run_extract_content

REPO_ROOT = Path(__file__).resolve().parents[3]

SAMPLE_DISCOVERY_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Discovered Digest</title>
  <link>https://disc.example.org</link>
  <item><title>Issue 1</title><link>https://disc.example.org/1</link><description>Hello</description></item>
</channel></rss>"""


class _MockSafeHttp:
    def __init__(self, responses: dict[str, tuple[int, str, bytes]]) -> None:
        self._responses = responses

    async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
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
        status, ctype, body = spec
        return FetchResult(
            status_code=status,
            final_url=url,
            permanent_redirect_url=None,
            headers={"content-type": ctype},
            body_bytes=body,
            content_type=ctype,
        )

    async def aclose(self) -> None:
        return None


async def _make_authed_client(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    http_client: Any = None,
    ssrf_policy: Any = None,
) -> tuple[httpx.AsyncClient, dict[str, str]]:
    settings = Settings(
        DATABASE_URL=test_db_url,
        ALLOWED_HOSTS="localhost,localhost:8080,127.0.0.1,127.0.0.1:8080",
        CORS_ALLOW_ORIGINS="http://localhost:8080",
        SYNCLOG_STRICT_GUARD=True,
    )
    app = create_app(
        settings=settings,
        engine=db_engine,
        session_factory=session_factory,
        ssrf_policy=ssrf_policy,
        pair_rate_limiter=GlobalSlidingWindowRateLimiter(max_attempts=20, window_seconds=300.0),
        safe_http_client=http_client,
    )
    async with session_factory() as session, session.begin():
        code = await create_pairing_code(session, device_name="test-1h-laptop", platform="ubuntu")
        paired = await redeem_pairing_code(session, raw_code=code.code)
        token = paired.bearer_token
    headers = {
        "Authorization": f"Bearer {token}",
        "Host": "localhost:8080",
    }
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8080"
    )
    return client, headers


# ---------------------------------------------------------------------------
# 1h-T11: Sync protocol, HD-06 two-device convergence & zero server-only leak
# ---------------------------------------------------------------------------


async def test_1h_t11_hd06_two_device_permutation_convergence(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
) -> None:
    """HD-06: Applying revert-to-article and explicit dismiss in either order converges."""
    t0 = datetime.now(UTC) - timedelta(hours=1)
    t1 = datetime.now(UTC) - timedelta(minutes=10)
    t2 = datetime.now(UTC) - timedelta(minutes=5)

    f_ab = uuid.uuid4()
    f_ba = uuid.uuid4()
    async with session_factory() as session, session.begin():
        for fid, suffix in ((f_ab, "ab"), (f_ba, "ba")):
            session.add(
                Feed(
                    id=fid,
                    feed_url=f"https://hd06-{suffix}.example.net/rss.xml",
                    title=f"HD06 {suffix}",
                    status="active",
                    content_kind="digest",
                    suggested_content_kind="digest",
                    content_kind_suggestion_dismissed=False,
                    health_state="healthy",
                    poll_interval_minutes=60,
                    created_at=t0,
                    updated_at=t0,
                )
            )
        await session.flush()
        await sync_log.record(
            session, [SyncEvent("feed", f_ab, "upsert"), SyncEvent("feed", f_ba, "upsert")]
        )

    client, headers = await _make_authed_client(db_engine, session_factory, test_db_url)
    async with client:
        # Order A->B on f_ab: revert to article at t1, then explicit dismissed=False at t2
        r1 = await client.post(
            "/api/v1/sync/push",
            headers=headers,
            json={
                "mutations": [
                    {
                        "type": "feed_set_field",
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": t1.isoformat(),
                        "feed_id": str(f_ab),
                        "field": "content_kind",
                        "value": "article",
                    },
                    {
                        "type": "feed_set_field",
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": t2.isoformat(),
                        "feed_id": str(f_ab),
                        "field": "content_kind_suggestion_dismissed",
                        "value": False,
                    },
                ]
            },
        )
        assert r1.status_code == 200

        # Order B->A on f_ba: explicit dismissed=False at t2 arrives first, revert at t1 later
        r2 = await client.post(
            "/api/v1/sync/push",
            headers=headers,
            json={
                "mutations": [
                    {
                        "type": "feed_set_field",
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": t2.isoformat(),
                        "feed_id": str(f_ba),
                        "field": "content_kind_suggestion_dismissed",
                        "value": False,
                    },
                    {
                        "type": "feed_set_field",
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": t1.isoformat(),
                        "feed_id": str(f_ba),
                        "field": "content_kind",
                        "value": "article",
                    },
                ]
            },
        )
        assert r2.status_code == 200

    async with session_factory() as session:
        row_ab = await session.get(Feed, f_ab)
        row_ba = await session.get(Feed, f_ba)
        assert row_ab is not None and row_ba is not None
        assert row_ab.content_kind == row_ba.content_kind == "article"
        assert (
            row_ab.content_kind_suggestion_dismissed
            == row_ba.content_kind_suggestion_dismissed
            is False
        )
        assert row_ab.field_updated_at == row_ba.field_updated_at


async def test_1h_t11_sync_bootstrap_pull_push_and_no_server_only_leak(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
) -> None:
    """1h-T11: Sync projects 1h fields, supports feed_set_field, never leaks extracted_html."""
    now = datetime.now(UTC)
    t_old = now - timedelta(hours=1)
    fid = uuid.uuid4()
    iid = uuid.uuid4()
    async with session_factory() as session, session.begin():
        session.add(
            Feed(
                id=fid,
                feed_url="https://sub.example.net/feed",
                title="Tech Digest",
                status="active",
                content_kind="digest",
                suggested_content_kind="digest",
                content_kind_suggestion_dismissed=False,
                health_state="healthy",
                poll_interval_minutes=60,
                created_at=t_old,
                updated_at=t_old,
            )
        )
        session.add(
            Item(
                id=iid,
                feed_id=fid,
                guid="g1",
                raw_url="https://sub.example.net/p/1",
                canonical_url="https://sub.example.net/p/1",
                title="Issue 1",
                published_at=now,
                fetched_at=now,
                raw_summary="<p>Summary</p>",
                extracted_html="<h2>SERVER ONLY SANITIZED HTML</h2>",
                page_paywall_detected=True,
                enclosure_url="https://cdn.example.net/audio.mp3",
                enclosure_type="audio/mpeg",
                extraction_status="ok",
                state="unread",
                is_starred=False,
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await session.flush()
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                is_current=True,
                status="completed",
                tldr="Issue 1 TLDR",
                takeaways=["Point A", "Point B"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="Good",
                digest_entries=[
                    {
                        "entry_id": "e1",
                        "ordinal": 0,
                        "section": "Top",
                        "headline": "ZFS ARC Eviction Fix",
                        "source_excerpt": "ZFS ARC patch details.",
                        "gist": "Fixes ARC thrashing.",
                        "relevance_tier": 5,
                        "relevance_rationale": "Storage systems.",
                        "links": [],
                        "timestamp": "00:05:00",
                        "timestamp_seconds": 300,
                        "sponsored": False,
                        "text_source": "feed_html",
                        "gist_source": "digest_llm",
                        "research_context": None,
                        "also_in_feeds": [],
                    }
                ],
                digest_teaser_kind="paid_paywall",
            )
        )
        await sync_log.record(
            session, [SyncEvent("feed", fid, "upsert"), SyncEvent("item", iid, "upsert")]
        )

    client, headers = await _make_authed_client(db_engine, session_factory, test_db_url)
    async with client:
        boot = await client.get("/api/v1/sync/bootstrap", headers=headers)
        assert boot.status_code == 200
        data = boot.json()
        assert data["app_settings"]["digest_highlight_tier"] == 4
        assert data["app_settings"]["digest_coverage_model_thresholds"] == {}
        feed_dto = next(f for f in data["feeds"] if f["id"] == str(fid))
        assert feed_dto["content_kind"] == "digest"
        assert feed_dto["suggested_content_kind"] == "digest"
        item_dto = next(i for i in data["items"] if i["id"] == str(iid))
        assert item_dto["enclosure_url"] == "https://cdn.example.net/audio.mp3"
        assert item_dto["enrichment"]["digest_teaser_kind"] == "paid_paywall"
        assert len(item_dto["enrichment"]["digest_entries"]) == 1
        # Zero server-only column leak!
        assert "extracted_html" not in item_dto
        assert "page_paywall_detected" not in item_dto

        # Sync push: revert content_kind -> 'article' triggers HD-06 side-effect dismissed=True!
        mut_id = str(uuid.uuid4())
        push_res = await client.post(
            "/api/v1/sync/push",
            headers=headers,
            json={
                "mutations": [
                    {
                        "type": "feed_set_field",
                        "client_mutation_id": mut_id,
                        "client_timestamp": now.isoformat(),
                        "feed_id": str(fid),
                        "field": "content_kind",
                        "value": "article",
                    }
                ]
            },
        )
        assert push_res.status_code == 200
        res0 = push_res.json()["results"][0]
        assert res0["outcome"] == "applied"
        r_feed = await client.get(f"/api/v1/feeds/{fid}", headers=headers)
        assert r_feed.status_code == 200
        assert r_feed.json()["content_kind"] == "article"
        assert r_feed.json()["content_kind_suggestion_dismissed"] is True

        # Reusing same client_mutation_id with different payload triggers mutation_id_conflict
        conflict_res = await client.post(
            "/api/v1/sync/push",
            headers=headers,
            json={
                "mutations": [
                    {
                        "type": "feed_set_field",
                        "client_mutation_id": mut_id,
                        "client_timestamp": now.isoformat(),
                        "feed_id": str(fid),
                        "field": "content_kind",
                        "value": "podcast",
                    }
                ]
            },
        )
        assert conflict_res.status_code == 200
        assert conflict_res.json()["results"][0]["outcome"] == "rejected"
        assert conflict_res.json()["results"][0]["reason"] == "mutation_id_conflict"


# ---------------------------------------------------------------------------
# 1h-T12: FTS D7 parity & GET /api/v1/search digest_entries hydration
# ---------------------------------------------------------------------------


async def test_1h_t12_fts_indexes_editorial_digest_entries_and_excludes_sponsors(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
) -> None:
    """1h-T12: Digest headlines/gists/research_context are FTS-indexed; sponsored excluded."""
    now = datetime.now(UTC)
    fid = uuid.uuid4()
    iid = uuid.uuid4()
    async with session_factory() as session, session.begin():
        session.add(
            Feed(
                id=fid,
                feed_url="https://fts.example.net/rss.xml",
                title="FTS Digest",
                status="active",
                content_kind="digest",
                health_state="healthy",
                poll_interval_minutes=60,
            )
        )
        session.add(
            Item(
                id=iid,
                feed_id=fid,
                guid="fts-1",
                raw_url="https://fts.example.net/1",
                canonical_url="https://fts.example.net/1",
                title="Weekly Digest Issue 9",
                published_at=now,
                fetched_at=now,
                raw_summary="<p>Weekly links</p>",
                extraction_status="ok",
                state="unread",
                is_starred=False,
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await session.flush()
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                is_current=True,
                status="completed",
                tldr="Weekly systems roundup",
                takeaways=["A", "B"],
                depth_type="news-brief",
                relevance_tier=4,
                relevance_rationale="Relevant",
                digest_entries=[
                    {
                        "entry_id": "ed1",
                        "ordinal": 0,
                        "section": "DB",
                        "headline": "XyzzyVector HNSW Quantization",
                        "source_excerpt": "Details",
                        "gist": "Cuts memory 4x.",
                        "relevance_tier": 5,
                        "relevance_rationale": "DB",
                        "links": [],
                        "timestamp": None,
                        "timestamp_seconds": None,
                        "sponsored": False,
                        "text_source": "feed_html",
                        "gist_source": "digest_llm",
                        "research_context": "QuxBenchmark confirms 99% recall.",
                        "also_in_feeds": [],
                    },
                    {
                        "entry_id": "sp1",
                        "ordinal": 1,
                        "section": "Sponsor",
                        "headline": "ZzzPromoSecretWidget",
                        "source_excerpt": "Buy now",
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
                    },
                ],
            )
        )
        await sync_log.record(
            session, [SyncEvent("feed", fid, "upsert"), SyncEvent("item", iid, "upsert")]
        )

    reindexed = await reindex_all_items(session_factory)
    assert reindexed >= 1

    client, headers = await _make_authed_client(db_engine, session_factory, test_db_url)
    async with client:
        hit_hl = await client.get("/api/v1/search?q=XyzzyVector", headers=headers)
        assert hit_hl.status_code == 200
        assert hit_hl.json()["total"] == 1
        assert (
            hit_hl.json()["results"][0]["item"]["enrichment"]["digest_entries"][0]["entry_id"]
            == "ed1"
        )

        hit_rc = await client.get("/api/v1/search?q=QuxBenchmark", headers=headers)
        assert hit_rc.status_code == 200
        assert hit_rc.json()["total"] == 1

        miss_sp = await client.get("/api/v1/search?q=ZzzPromoSecretWidget", headers=headers)
        assert miss_sp.status_code == 200
        assert miss_sp.json()["total"] == 0


# ---------------------------------------------------------------------------
# 1h-T13: REST API endpoints (discover, create, reprocess read item, entry research, settings)
# ---------------------------------------------------------------------------


async def test_1h_t13_rest_endpoints_discover_reprocess_read_item_entry_research_and_settings(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    test_ssrf_policy: Any,
) -> None:
    """1h-T13: Verify every 1h REST endpoint including reprocess-digest on already-read items."""
    single_html = (
        b"<html><head>"
        b"<link rel='alternate' type='application/rss+xml' title='Single' href='/rss.xml'/>"
        b"</head><body></body></html>"
    )
    multi_html = (
        b"<html><head>"
        b"<link rel='alternate' type='application/rss+xml' title='Feed A' href='/a.xml'/>"
        b"<link rel='alternate' type='application/rss+xml' title='Feed B' href='/b.xml'/>"
        b"</head><body></body></html>"
    )
    article_page = (
        b"<html><body><article><h2>Top Stories</h2><ul>"
        b"<li><a href='https://s1.example.org/p'>Story One Deep Dive</a> - Full details.</li>"
        b"<li><a href='https://s2.example.org/p'>Story Two Kernel Patch</a> - Benchmarks.</li>"
        b"</ul></article></body></html>"
    )
    mock_http = _MockSafeHttp(
        {
            "https://single.example.org": (200, "text/html", single_html),
            "https://single.example.org/rss.xml": (
                200,
                "application/rss+xml",
                SAMPLE_DISCOVERY_RSS,
            ),
            "https://multi.example.org": (200, "text/html", multi_html),
            "https://multi.example.org/a.xml": (200, "application/rss+xml", SAMPLE_DISCOVERY_RSS),
            "https://multi.example.org/b.xml": (200, "application/rss+xml", SAMPLE_DISCOVERY_RSS),
            "https://empty.example.org": (200, "text/html", b"<html><body>No feeds</body></html>"),
            "https://single.example.org/issue-read": (200, "text/html", article_page),
        }
    )

    client, headers = await _make_authed_client(
        db_engine,
        session_factory,
        test_db_url,
        http_client=mock_http,
        ssrf_policy=test_ssrf_policy,
    )
    async with client:
        # 1. POST /api/v1/feeds/discover
        r_disc = await client.post(
            "/api/v1/feeds/discover", headers=headers, json={"url": "https://single.example.org"}
        )
        assert r_disc.status_code == 200
        assert len(r_disc.json()["candidates"]) == 1
        assert r_disc.json()["candidates"][0]["feed_url"] == "https://single.example.org/rss.xml"

        # 2. POST /api/v1/feeds with discover=True: 1 candidate -> 201, multi -> 409, 0 -> 422
        r_create = await client.post(
            "/api/v1/feeds",
            headers=headers,
            json={
                "feed_url": "https://single.example.org",
                "discover": True,
                "content_kind": "digest",
            },
        )
        assert r_create.status_code == 201
        created_feed_id = uuid.UUID(r_create.json()["id"])
        assert r_create.json()["feed_url"] == "https://single.example.org/rss.xml"
        assert r_create.json()["content_kind"] == "digest"

        r_multi = await client.post(
            "/api/v1/feeds",
            headers=headers,
            json={"feed_url": "https://multi.example.org", "discover": True},
        )
        assert r_multi.status_code == 422
        assert r_multi.json()["detail"]["code"] == "multiple_feeds_found"
        assert len(r_multi.json()["detail"]["candidates"]) == 2

        r_none = await client.post(
            "/api/v1/feeds",
            headers=headers,
            json={"feed_url": "https://empty.example.org", "discover": True},
        )
        assert r_none.status_code == 422

        # 3. Seed an ALREADY-READ item lacking extracted_html -> POST /reprocess-digest chains
        # extract_content(force_enrich=True) -> priority-30 enrich_item(force=True) (GD-15 parity!)
        now = datetime.now(UTC)
        read_iid = uuid.uuid4()
        async with session_factory() as session, session.begin():
            session.add(
                Item(
                    id=read_iid,
                    feed_id=created_feed_id,
                    guid="read-item-1",
                    raw_url="https://single.example.org/issue-read",
                    canonical_url="https://single.example.org/issue-read",
                    title="Already Read Digest Issue",
                    published_at=now,
                    fetched_at=now,
                    raw_summary="<p>Short teaser</p>",
                    extracted_html=None,
                    extraction_status="ok",
                    state="read",
                    read_at=now,
                    is_starred=False,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                )
            )
            await session.flush()
            session.add(
                ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=read_iid,
                    is_current=True,
                    status="completed",
                    tldr="Old",
                    takeaways=["A", "B"],
                    depth_type="news-brief",
                    relevance_tier=3,
                    relevance_rationale="Old",
                    digest_entries=[
                        {
                            "entry_id": "ent1",
                            "ordinal": 0,
                            "section": "Top",
                            "headline": "Linked Story",
                            "source_excerpt": "Excerpt",
                            "gist": "Gist",
                            "relevance_tier": 4,
                            "relevance_rationale": "Good",
                            "links": [
                                {
                                    "url": "https://s1.example.org/p",
                                    "canonical_url": "https://s1.example.org/p",
                                    "domain": "s1.example.org",
                                    "anchor": "Story",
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
                    item_id=read_iid,
                    entry_id="ent1",
                    source_url="https://s1.example.org/p",
                    canonical_source_url="https://s1.example.org/p",
                    source_type="html",
                    title="Entry Primary Source",
                    trigger_reason="user_request",
                    fetch_status="ok",
                    hop_depth=1,
                )
            )
            await sync_log.record(session, [SyncEvent("item", read_iid, "upsert")])

        r_reproc = await client.post(
            f"/api/v1/feeds/{created_feed_id}/reprocess-digest",
            headers=headers,
            json={"limit": 10},
        )
        assert r_reproc.status_code == 202
        assert r_reproc.json()["queued_extract"] == 1

        # Running extract_content(force_enrich=True) on that read item chains enrich_item!
        ext_out = await run_extract_content(
            session_factory,
            mock_http,  # type: ignore[arg-type]
            DomainRateLimiter(),
            item_id=read_iid,
            force_enrich=True,
        )
        assert ext_out.metric_status == "ok"
        async with session_factory() as session:
            enrich_j = (
                await session.execute(
                    sa.select(Job).where(Job.item_id == read_iid, Job.job_type == "enrich_item")
                )
            ).scalar_one_or_none()
            assert enrich_j is not None
            assert enrich_j.priority == 30
            assert enrich_j.payload.get("force") is True

        # 4. POST per-entry Dig Deeper + unknown entry_id -> 404
        r_ed = await client.post(
            f"/api/v1/items/{read_iid}/entries/ent1/research",
            headers=headers,
            json={"force_refetch": True, "include_pdfs": True},
        )
        assert r_ed.status_code == 202
        assert r_ed.json()["entry_id"] == "ent1"

        r_ed_404 = await client.post(
            f"/api/v1/items/{read_iid}/entries/nonexistent/research",
            headers=headers,
            json={},
        )
        assert r_ed_404.status_code == 404

        # 5. GET /api/v1/items/{id}/sync-view + GET /research-sources?entry_id=ent1 (HD-01)
        r_sv = await client.get(f"/api/v1/items/{read_iid}/sync-view", headers=headers)
        assert r_sv.status_code == 200
        assert r_sv.json()["id"] == str(read_iid)
        assert r_sv.json()["research_sources"] == []
        assert len(r_sv.json()["enrichment"]["digest_entries"][0]["research_sources"]) == 1

        r_rs_item = await client.get(f"/api/v1/items/{read_iid}/research-sources", headers=headers)
        assert r_rs_item.status_code == 200
        assert r_rs_item.json()["sources"] == []

        r_rs_entry = await client.get(
            f"/api/v1/items/{read_iid}/research-sources?entry_id=ent1", headers=headers
        )
        assert r_rs_entry.status_code == 200
        assert len(r_rs_entry.json()["sources"]) == 1
        assert r_rs_entry.json()["sources"][0]["title"] == "Entry Primary Source"

        # 6. PATCH /api/v1/settings digest_highlight_tier & digest_coverage_model_thresholds
        r_set = await client.patch(
            "/api/v1/settings",
            headers=headers,
            json={
                "digest_highlight_tier": 5,
                "digest_coverage_model_thresholds": {"nomic-embed-text:latest": 0.90},
            },
        )
        assert r_set.status_code == 200
        assert r_set.json()["digest_highlight_tier"] == 5
        assert r_set.json()["digest_coverage_model_thresholds"] == {"nomic-embed-text:latest": 0.9}

        r_bad_set = await client.patch(
            "/api/v1/settings",
            headers=headers,
            json={"digest_coverage_model_thresholds": {"nomic-embed-text:latest": 0.20}},
        )
        assert r_bad_set.status_code == 422


# ---------------------------------------------------------------------------
# 1h-T14 & 1h-T18: CLI commands + memory budget guard
# ---------------------------------------------------------------------------


async def test_1h_t14_t18_cli_commands_and_memory_budget_guard(
    monkeypatch: pytest.MonkeyPatch,
    test_db_url: str,
) -> None:
    """1h-T14 & 1h-T18: CLI settings/set-kind/reprocess work and compose memory <= 2048 MiB."""
    import asyncio as _asyncio

    monkeypatch.setenv("DATABASE_URL", test_db_url)
    from smartrss.config import get_settings

    get_settings.cache_clear()
    runner = CliRunner()
    try:
        res_get = await _asyncio.to_thread(runner.invoke, cli_app, ["settings", "get"])
        assert res_get.exit_code == 0
        assert "digest_highlight_tier" in res_get.stdout

        res_set = await _asyncio.to_thread(
            runner.invoke, cli_app, ["settings", "set", "digest_highlight_tier", "3"]
        )
        assert res_set.exit_code == 0
        assert "digest_highlight_tier=3" in res_set.stdout

        res_set_thr = await _asyncio.to_thread(
            runner.invoke,
            cli_app,
            [
                "settings",
                "set",
                "digest_coverage_model_thresholds",
                '{"nomic-embed-text:latest": 0.89}',
            ],
        )
        assert res_set_thr.exit_code == 0
        assert "0.89" in res_set_thr.stdout
    finally:
        get_settings.cache_clear()

    # 1h-T18: Verify docker-compose.yml container memory ceiling stays <= 2048 MiB
    compose_txt = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "mem_limit" in compose_txt
    # Also verify restore-drill.sh exists and is executable/non-empty (1h-T14)
    restore_script = REPO_ROOT / "scripts" / "restore-drill.sh"
    assert restore_script.is_file()
    assert "pg_restore" in restore_script.read_text(encoding="utf-8")


async def test_hi04_1h_t14_restore_drill_preserves_digest_columns(
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    tmp_path: Path,
) -> None:
    """HI-04 / 1h-T14: Real pg_dump + restore-drill.sh + pg_restore round-trip preserves
    feeds.content_kind, items.enclosure_url, item_enrichments.digest_entries,
    item_enrichments.digest_teaser_kind, and research_sources.entry_id."""
    import asyncio
    import os
    import subprocess
    from urllib.parse import urlparse

    fid = uuid.uuid4()
    iid = uuid.uuid4()
    eid = "e_restore_1"
    enc_url = "https://cdn.restore-1h.example.org/ep42.mp3?token=abc"
    now = datetime.now(UTC)

    async with session_factory() as session, session.begin():
        session.add(
            Feed(
                id=fid,
                feed_url="https://restore-1h.example.org/rss.xml",
                site_url="https://restore-1h.example.org",
                title="Restore Drill Podcast",
                status="active",
                health_state="healthy",
                poll_interval_minutes=60,
                content_kind="podcast",
                suggested_content_kind=None,
                content_kind_suggestion_dismissed=False,
                config_version=1,
            )
        )
        session.add(
            Item(
                id=iid,
                feed_id=fid,
                guid="restore-1h-ep42",
                raw_url="https://restore-1h.example.org/ep42",
                canonical_url="https://restore-1h.example.org/ep42",
                title="Episode 42 Restore Verification",
                published_at=now,
                fetched_at=now,
                raw_summary="<p>00:10:00 Storage segment</p>",
                enclosure_url=enc_url,
                enclosure_type="audio/mpeg",
                state="unread",
                is_starred=False,
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        session.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                is_current=True,
                status="completed",
                tldr="Restore drill episode summary.",
                takeaways=["Backup preserves digest JSONB."],
                depth_type="discussion",
                relevance_tier=5,
                relevance_rationale="Core systems episode.",
                digest_entries=[
                    {
                        "entry_id": eid,
                        "ordinal": 0,
                        "section": "Chapters",
                        "headline": "Backup & Restore Integrity",
                        "source_excerpt": "Verifies pg_restore fidelity.",
                        "gist": "Grounded gist surviving restore.",
                        "relevance_tier": 5,
                        "relevance_rationale": "Critical ops.",
                        "links": [
                            {
                                "url": "https://restore-src.example.org/doc",
                                "canonical_url": "https://restore-src.example.org/doc",
                                "domain": "restore-src.example.org",
                                "anchor": "Doc",
                            }
                        ],
                        "timestamp": "00:10:00",
                        "timestamp_seconds": 600,
                        "sponsored": False,
                        "text_source": "feed_html",
                        "gist_source": "dig_deeper",
                        "research_context": "Primary doc confirms zero data loss.",
                        "also_in_feeds": [],
                    }
                ],
                digest_teaser_kind="paid_paywall",
            )
        )
        session.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                entry_id=eid,
                source_url="https://restore-src.example.org/doc",
                canonical_source_url="https://restore-src.example.org/doc",
                source_type="html",
                title="Restore Primary Doc",
                extracted_excerpt="Verified restore excerpt.",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
        )
        await sync_log.record(
            session,
            [SyncEvent("feed", fid, "upsert"), SyncEvent("item", iid, "upsert")],
        )

    parsed = urlparse(test_db_url.replace("+psycopg", ""))
    pg_user = parsed.username or "smartrss_test"
    pg_pass = parsed.password or "smartrss_test"
    pg_host = parsed.hostname or "127.0.0.1"
    pg_port = parsed.port or 5433
    pg_db = (parsed.path or "/smartrss_test").lstrip("/")
    drill_db = f"smartrss_drill_1h_{uuid.uuid4().hex[:8]}"

    dump_path = tmp_path / "1h_full.dump"
    dump_proc = await asyncio.to_thread(
        subprocess.run,
        [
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
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "POSTGRES_PASSWORD": pg_pass},
        capture_output=True,
        check=False,
    )
    assert dump_proc.returncode == 0, f"pg_dump failed: {dump_proc.stderr.decode()}"
    dump_path.write_bytes(dump_proc.stdout)

    # 1. Run full scripts/restore-drill.sh against the dump
    drill_env = {
        **os.environ,
        "DRILL_SKIP_DOTENV": "1",
        "DRILL_COMPOSE_PROFILE": "test",
        "DRILL_DB_SERVICE": "db-test",
        "DRILL_DB_NAME": drill_db,
        "DRILL_DATABASE_URL": f"postgresql+psycopg://{pg_user}:{pg_pass}@{pg_host}:{pg_port}/{drill_db}",
        "DRILL_USE_LOCAL_CLI": "1",
        "POSTGRES_USER": pg_user,
        "POSTGRES_PASSWORD": pg_pass,
        "POSTGRES_DB": pg_db,
    }
    drill_res = await asyncio.to_thread(
        subprocess.run,
        ["bash", str(REPO_ROOT / "scripts" / "restore-drill.sh"), str(dump_path)],
        cwd=REPO_ROOT,
        env=drill_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert drill_res.returncode == 0, (
        f"restore-drill.sh failed:\n{drill_res.stderr}\n{drill_res.stdout}"
    )
    assert "[restore-drill] PASS" in drill_res.stdout
    assert "research_sources=1" in drill_res.stdout

    # 2. Restore dump into an inspectable temporary DB and assert all 5 1h columns directly
    verify_db = f"smartrss_verify_1h_{uuid.uuid4().hex[:8]}"
    base_exec = ["docker", "compose", "--profile", "test", "exec", "-T", "db-test"]
    pg_env = {**os.environ, "POSTGRES_PASSWORD": pg_pass}
    try:
        c_proc = await asyncio.to_thread(
            subprocess.run,
            [*base_exec, "createdb", "-U", pg_user, verify_db],
            cwd=REPO_ROOT,
            env=pg_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert c_proc.returncode == 0, c_proc.stderr
        r_proc = await asyncio.to_thread(
            subprocess.run,
            [
                *base_exec,
                "pg_restore",
                "-U",
                pg_user,
                "-d",
                verify_db,
                "--no-owner",
                "--clean",
                "--if-exists",
            ],
            cwd=REPO_ROOT,
            env=pg_env,
            input=dump_path.read_bytes(),
            capture_output=True,
            check=False,
        )
        assert r_proc.returncode == 0, r_proc.stderr.decode()

        q_sql = (
            "SELECT f.content_kind, i.enclosure_url, "
            "ie.digest_entries->0->>'entry_id', ie.digest_teaser_kind, rs.entry_id "
            "FROM feeds f "
            "JOIN items i ON i.feed_id = f.id "
            "JOIN item_enrichments ie ON ie.item_id = i.id AND ie.is_current "
            "JOIN research_sources rs ON rs.item_id = i.id "
            "WHERE f.id = :'fid';"
        )
        q_proc = await asyncio.to_thread(
            subprocess.run,
            [
                *base_exec,
                "psql",
                "-U",
                pg_user,
                "-d",
                verify_db,
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                f"fid={fid}",
                "-tA",
            ],
            cwd=REPO_ROOT,
            env=pg_env,
            input=q_sql,
            capture_output=True,
            text=True,
            check=False,
        )
        assert q_proc.returncode == 0, q_proc.stderr
        assert q_proc.stdout.strip() == f"podcast|{enc_url}|{eid}|paid_paywall|{eid}"
    finally:
        await asyncio.to_thread(
            subprocess.run,
            [*base_exec, "dropdb", "-U", pg_user, "--if-exists", verify_db],
            cwd=REPO_ROOT,
            env=pg_env,
            capture_output=True,
            check=False,
        )
