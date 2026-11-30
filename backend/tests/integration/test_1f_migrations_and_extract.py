"""Real-PG integration tests for Milestone 1f Slice 1 (1f-T01, 1f-T05 DB, 1f-T12 SyncLog)."""

from __future__ import annotations

import ipaddress
import uuid
from datetime import UTC, datetime

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.db.models import AppSettings, Feed, Item, ResearchSource, SyncChange
from smartrss.db.sync_log import MissingSyncEventError, SyncEvent, sync_log
from smartrss.security.safe_http import DomainRateLimiter, SafeHttpClient, SSRFPolicy
from smartrss.worker.stages.extract_content import run_extract_content

pytestmark = pytest.mark.integration


async def _seed_feed_and_item(
    session: AsyncSession,
    *,
    feed_url: str,
    item_url: str,
    guid: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    now = datetime.now(UTC)
    fid = uuid.uuid4()
    iid = uuid.uuid4()
    session.add(Feed(id=fid, feed_url=feed_url, title="Slice 1 Feed", fetch_full_text=True))
    session.add(
        Item(
            id=iid,
            feed_id=fid,
            guid=guid,
            raw_url=item_url,
            canonical_url=item_url,
            title=f"Title {guid}",
            fetched_at=now,
            raw_summary="Short RSS summary fallback.",
            extraction_status="pending",
            read_state_updated_at=now,
            starred_updated_at=now,
        )
    )
    await session.flush()
    await sync_log.record(
        session,
        [SyncEvent("feed", fid, "upsert"), SyncEvent("item", iid, "upsert")],
    )
    await session.commit()
    return fid, iid


async def test_1f_t01_schema_constraints_app_settings_and_synclog_guard(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T01 & 1f-T12: Verify research_sources constraints, app_settings, SyncLogWriter guard."""
    async with session_factory() as s:
        settings = await s.get(AppSettings, 1)
        assert settings is not None
        assert settings.research_enabled is True
        assert settings.research_auto_heuristic_enabled is False  # Q-1 Option A
        assert settings.research_max_sources_per_item == 2
        assert settings.research_max_pdf_mb == 20
        assert settings.research_max_html_mb == 5
        assert settings.research_max_pdf_pages == 50
        assert settings.research_max_hops_cap == 1
        assert settings.research_timeout_seconds == 30

    async with session_factory() as s:
        _fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://t01.example.org/rss",
            item_url="https://t01.example.org/post-1",
            guid="t01-1",
        )

    # 1. SyncLogWriter guard: mutating ResearchSource without parent item upsert raises error
    async with session_factory() as s:
        s.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                source_url="https://arxiv.org/pdf/2501.00001.pdf",
                canonical_source_url="https://arxiv.org/pdf/2501.00001.pdf",
                source_type="arxiv",
                title="Test Paper",
                trigger_reason="feed_policy",
                fetch_status="ok",
                hop_depth=1,
            )
        )
        with pytest.raises(MissingSyncEventError):
            await s.commit()
        await s.rollback()

    # 2. Valid insert with parent item upsert succeeds, and UNIQUE constraint holds
    now = datetime.now(UTC)
    async with session_factory() as s:
        s.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                source_url="https://arxiv.org/pdf/2501.00001.pdf",
                canonical_source_url="https://arxiv.org/pdf/2501.00001.pdf",
                source_type="arxiv",
                title="Test Paper",
                trigger_reason="feed_policy",
                fetch_status="ok",
                hop_depth=1,
                content_fetched_at=now,
                fetched_at=now,
            )
        )
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", iid, "upsert")])
        await s.commit()

    async with session_factory() as s:
        s.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                source_url="https://arxiv.org/pdf/2501.00001.pdf",
                canonical_source_url="https://arxiv.org/pdf/2501.00001.pdf",
                source_type="arxiv",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=1,
            )
        )
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # 3. CHECK constraint on hop_depth (0..2)
    async with session_factory() as s:
        s.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid,
                source_url="https://arxiv.org/pdf/2501.00002.pdf",
                canonical_source_url="https://arxiv.org/pdf/2501.00002.pdf",
                source_type="arxiv",
                trigger_reason="user_request",
                fetch_status="ok",
                hop_depth=3,
            )
        )
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # 4. Writing server-only items.extracted_links does NOT trigger MissingSyncEventError
    async with session_factory() as s:
        item = await s.get(Item, iid)
        assert item is not None
        item.extracted_links = [
            {
                "url": "https://arxiv.org/abs/2501.00001",
                "anchor_text": "Paper",
                "context_snippet": "Read Paper",
            }
        ]
        await s.commit()

    # 5. Verify app_settings upsert event is present when synced column changes
    async with session_factory() as s:
        settings = await s.get(AppSettings, 1)
        assert settings is not None
        settings.research_max_pdf_pages = 60
        with pytest.raises(MissingSyncEventError):
            await s.commit()
        await s.rollback()

    async with session_factory() as s:
        last_item_ev = (
            await s.execute(
                sa.select(SyncChange)
                .where(SyncChange.entity_type == "item", SyncChange.entity_id == iid)
                .order_by(SyncChange.seq.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        assert last_item_ev is not None


async def test_1f_t05_extract_content_persists_and_y05_boilerplate_clears_extracted_links(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T05: extract_content saves extracted_links on ok and clears [] on Y-05 downgrade."""
    boiler_text = (
        "Subscribe to our premium newsletter and accept cookies to read technical analysis. " * 12
    )
    html_body = (
        "<html><head><title>Boilerplate Page</title></head><body><article>"
        f"<p>{boiler_text}</p>"
        '<p>Check <a href="https://arxiv.org/abs/2502.99999">linked paper</a>.</p>'
        "</article></body></html>"
    )

    class _BytesStream(httpx.AsyncByteStream):
        def __init__(self, data: bytes) -> None:
            self._data = data

        async def __aiter__(self):  # type: ignore[no-untyped-def]
            yield self._data

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            stream=_BytesStream(html_body.encode("utf-8")),
        )

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    async with session_factory() as s:
        fid, iid1 = await _seed_feed_and_item(
            s,
            feed_url="https://y05links.example.org/rss",
            item_url="https://y05links.example.org/article-1",
            guid="y05-1",
        )
        now = datetime.now(UTC)
        iid2 = uuid.uuid4()
        s.add(
            Item(
                id=iid2,
                feed_id=fid,
                guid="y05-2",
                raw_url="https://y05links.example.org/article-2",
                canonical_url="https://y05links.example.org/article-2",
                title="Title y05-2",
                fetched_at=now,
                raw_summary="Short RSS summary 2.",
                extraction_status="pending",
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", iid2, "upsert")])
        await s.commit()

    limiter = DomainRateLimiter(min_interval_seconds=0.0)
    policy = SSRFPolicy(resolver=public_dns)
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out1 = await run_extract_content(session_factory, http_client, limiter, item_id=iid1)
        assert out1.extraction_status == "ok"

        async with session_factory() as s:
            it1 = await s.get(Item, iid1)
            assert it1 is not None
            assert any("arxiv.org/abs/2502.99999" in lk["url"] for lk in it1.extracted_links)

        # Second URL extracts identical body -> Y-05 downgrade clears extracted_links on BOTH!
        out2 = await run_extract_content(session_factory, http_client, limiter, item_id=iid2)
        assert out2.extraction_status == "fallback_rss"
        assert out2.boilerplate_downgraded_peers == 1

        async with session_factory() as s:
            it1_after = await s.get(Item, iid1)
            it2_after = await s.get(Item, iid2)
            assert it1_after is not None and it2_after is not None
            assert it1_after.extraction_status == "fallback_rss"
            assert it1_after.extracted_links == []
            assert it2_after.extraction_status == "fallback_rss"
            assert it2_after.extracted_links == []
