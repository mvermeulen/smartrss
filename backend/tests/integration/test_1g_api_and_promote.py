"""Real-PG integration tests for Milestone 1g Slice 2 REST API, promotion & lock ordering.

Covers 1g-T09 (including GD-03-F1 barrier-forced lock-order tests) and 1g-T10 (including GD-01-F1).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from smartrss.api.app import create_app
from smartrss.cli import app as cli_app
from smartrss.config import Settings
from smartrss.db.models import (
    Cluster,
    Device,
    Feed,
    FeedbackEvent,
    Item,
    Job,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.feedback.service import promote_feed_instructions
from smartrss.security.auth import generate_bearer_token, hash_secret
from smartrss.security.safe_http import SSRFPolicy
from smartrss.sync.schemas import ItemFeedbackMutation, SplitClusterMutation, SyncPushRequest
from smartrss.sync.service import sync_push

pytestmark = pytest.mark.integration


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
    import ipaddress

    async def _fake_resolver(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    ssrf = SSRFPolicy(resolver=_fake_resolver)
    app = create_app(
        settings=settings,
        engine=db_engine,
        session_factory=session_factory,
        ssrf_policy=ssrf,
    )
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}", "Host": "testserver"},
    )


async def _create_device(
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
) -> tuple[uuid.UUID, str]:
    token = generate_bearer_token()
    dev_id = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Device(
                id=dev_id,
                name=name,
                platform="ubuntu",
                token_hash=hash_secret(token),
            )
        )
        await s.commit()
    return dev_id, token


async def _seed_feed_with_items(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    curation_instructions: str = "Standing rule.",
    feed_url: str | None = None,
    status: str = "active",
    item_count: int = 2,
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    now = datetime.now(UTC)
    fid = uuid.uuid4()
    iids: list[uuid.UUID] = []
    async with session_factory() as s:
        s.add(
            Feed(
                id=fid,
                feed_url=feed_url or f"https://{fid.hex[:8]}.example.org/rss",
                title="Promote Feed",
                status=status,
                curation_instructions=curation_instructions,
            )
        )
        events = [SyncEvent("feed", fid, "upsert")]
        for i in range(item_count):
            iid = uuid.uuid4()
            iids.append(iid)
            s.add(
                Item(
                    id=iid,
                    feed_id=fid,
                    guid=f"p-{iid.hex[:8]}",
                    raw_url=f"https://{fid.hex[:8]}.example.org/a/{i}",
                    canonical_url=f"https://{fid.hex[:8]}.example.org/a/{i}",
                    title=f"Article {i}",
                    raw_summary="Body text.",
                    extraction_status="ok",
                    state="unread",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                )
            )
            events.append(SyncEvent("item", iid, "upsert"))
        await s.flush()
        await sync_log.record(s, events)
        await s.commit()
    return fid, iids


async def test_1g_t09_online_promote_conflict_budget_and_re_enrich(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T09: promote happy path, 409 conflict diff, 422 budget & invalid IDs, optional re-
    enrich."""
    _dev_id, token = await _create_device(session_factory, "promote-dev")
    fid, _iids = await _seed_feed_with_items(session_factory, item_count=2)
    other_fid, _ = await _seed_feed_with_items(session_factory, item_count=0)

    async with _make_client(db_engine, session_factory, token) as client:
        n1 = (
            await client.post(
                f"/api/v1/feeds/{fid}/instructions",
                json={"reason_text": "Boost kernel scheduler deep dives"},
            )
        ).json()
        n2 = (
            await client.post(
                f"/api/v1/feeds/{fid}/instructions",
                json={"reason_text": "Keep this note unpromoted"},
            )
        ).json()
        n_other = (
            await client.post(
                f"/api/v1/feeds/{other_fid}/instructions",
                json={"reason_text": "Other feed note"},
            )
        ).json()

        # 1. Version mismatch -> 409 with current_config_version + standing + active notes
        r_409 = await client.post(
            f"/api/v1/feeds/{fid}/instructions/promote",
            json={
                "expected_config_version": 99,
                "instruction_ids": [n1["id"]],
                "curation_instructions": "Merged text.",
            },
        )
        assert r_409.status_code == 409
        detail_409 = r_409.json()["detail"]
        assert detail_409["current_config_version"] == 1
        assert detail_409["current_curation_instructions"] == "Standing rule."
        assert len(detail_409["active_feed_instructions"]) == 2

        # 2. Cross-feed instruction_id -> 422
        r_cross = await client.post(
            f"/api/v1/feeds/{fid}/instructions/promote",
            json={
                "expected_config_version": 1,
                "instruction_ids": [n_other["id"]],
                "curation_instructions": "Merged text.",
            },
        )
        assert r_cross.status_code == 422

        # 3. Exceeding 450-token budget over new standing + unpromoted notes -> 422 (GD-01)
        huge_standing = (
            "Deep technical kernel systems evaluation benchmarks and architecture. " * 35
        )
        r_budget = await client.post(
            f"/api/v1/feeds/{fid}/instructions/promote",
            json={
                "expected_config_version": 1,
                "instruction_ids": [n1["id"]],
                "curation_instructions": huge_standing,
            },
        )
        assert r_budget.status_code == 422

        # 4. Atomic happy path with re_enrich_unread=True
        r_ok = await client.post(
            f"/api/v1/feeds/{fid}/instructions/promote",
            json={
                "expected_config_version": 1,
                "instruction_ids": [n1["id"]],
                "curation_instructions": "Standing rule.\nBoost kernel scheduler deep dives.",
                "re_enrich_unread": True,
                "re_enrich_limit": 10,
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["promoted_count"] == 1
        assert body["feed"]["config_version"] == 2
        assert [x["id"] for x in body["feed"]["active_feed_instructions"]] == [n2["id"]]
        assert body["re_enrich_enqueued_count"] == 2

        # Promoted row archived with promoted_to_config_version=2
        async with session_factory() as s:
            ev1 = await s.get(FeedbackEvent, uuid.UUID(n1["id"]))
            assert ev1 is not None
            assert ev1.archived_at is not None
            assert ev1.payload["promoted_to_config_version"] == 2
            jobs = list((await s.execute(sa.select(Job).where(Job.feed_id == fid))).scalars().all())
            assert len(jobs) == 2
            assert all(j.priority == 90 for j in jobs)

        # Re-promoting already-archived note -> 422
        r_again = await client.post(
            f"/api/v1/feeds/{fid}/instructions/promote",
            json={
                "expected_config_version": 2,
                "instruction_ids": [n1["id"]],
                "curation_instructions": "Standing rule.",
            },
        )
        assert r_again.status_code == 422


async def test_1g_t09_barrier_forced_lock_order_promote_and_split_plus_feedback_gd03_f1(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T09 / GD-03-F1 / L-01: SQL-traced + barrier-forced lock-order verification
    with max_attempts=1 asserting feeds -> feedback_events -> jobs -> sync_state (promote)
    and items -> clusters -> feedback_events -> sync_state (push split + vote)."""
    dev_id, _tok = await _create_device(session_factory, "lock-order-dev")
    fid, [iid1, iid2] = await _seed_feed_with_items(session_factory, item_count=2)
    now = datetime.now(UTC)

    # Seed an active note + a 2-item cluster
    note_id = uuid.uuid4()
    cid = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            FeedbackEvent(
                id=note_id,
                target_type="feed",
                target_id=fid,
                feedback_type="feed_instruction",
                reason_text="Lock order test note",
                effective_ts=now,
                created_at=now,
            )
        )
        s.add(
            Cluster(
                id=cid,
                representative_item_id=iid1,
                title="Lock Cluster",
                item_count=2,
                first_seen_at=now,
                last_seen_at=now,
            )
        )
        await s.flush()
        for iid in (iid1, iid2):
            it = await s.get(Item, iid)
            assert it is not None
            it.cluster_id = cid
        await sync_log.record(
            s,
            [
                SyncEvent("feed", fid, "upsert"),
                SyncEvent("cluster", cid, "upsert"),
                SyncEvent("item", iid1, "upsert"),
                SyncEvent("item", iid2, "upsert"),
            ],
        )
        await s.commit()

    def _classify_lock_stmt(stmt: str) -> str | None:
        up = " ".join(stmt.upper().split())
        if "FOR UPDATE" in up:
            if "FROM FEEDS" in up:
                return "lock:feeds"
            if "FROM ITEMS" in up:
                return "lock:items"
            if "FROM CLUSTERS" in up:
                return "lock:clusters"
            if "FROM FEEDBACK_EVENTS" in up:
                return "lock:feedback_events"
            if "FROM JOBS" in up:
                return "lock:jobs"
            if "FROM SYNC_STATE" in up:
                return "lock:sync_state"
        if up.startswith("INSERT INTO FEEDBACK_EVENTS"):
            return "write:feedback_events"
        if up.startswith("INSERT INTO JOBS"):
            return "write:jobs"
        return None

    # Sub-test A: promote_feed_instructions SQL-traced lock order + concurrent barrier contender
    # Contender holds feeds -> feedback_events in canonical order; SQL trace proves promote
    # itself strictly obeys feeds -> feedback_events -> jobs -> sync_state (L-01).
    promote_trace: list[str] = []
    recording_promote = False

    def _on_promote_sql(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _many: bool
    ) -> None:
        if not recording_promote:
            return
        tag = _classify_lock_stmt(statement)
        if tag is not None:
            promote_trace.append(tag)

    sync_engine = db_engine.sync_engine
    sa.event.listen(sync_engine, "before_cursor_execute", _on_promote_sql)
    try:
        feed_locked = asyncio.Event()
        release_holder = asyncio.Event()

        async def feed_holder() -> None:
            async with session_factory() as s_hold:
                await s_hold.execute(sa.select(Feed).where(Feed.id == fid).with_for_update())
                await s_hold.execute(
                    sa.select(FeedbackEvent).where(FeedbackEvent.id == note_id).with_for_update()
                )
                feed_locked.set()
                await release_holder.wait()
                await s_hold.rollback()

        async def run_promote() -> int:
            nonlocal recording_promote
            await feed_locked.wait()
            async with session_factory() as s_prom:
                recording_promote = True
                res = await promote_feed_instructions(
                    s_prom,
                    feed_id=fid,
                    expected_config_version=1,
                    instruction_ids=[note_id],
                    curation_instructions="Updated standing.",
                    re_enrich_unread=True,
                    re_enrich_limit=5,
                )
                await s_prom.commit()
                recording_promote = False
                return res.feed.config_version

        holder_task = asyncio.create_task(feed_holder())
        promote_task = asyncio.create_task(run_promote())
        await feed_locked.wait()
        await asyncio.sleep(0.05)
        release_holder.set()
        new_ver = await promote_task
        await holder_task
        assert new_ver == 2
    finally:
        sa.event.remove(sync_engine, "before_cursor_execute", _on_promote_sql)

    idx_feeds = promote_trace.index("lock:feeds")
    idx_fb = promote_trace.index("lock:feedback_events")
    idx_jobs = next(i for i, tag in enumerate(promote_trace) if tag in ("lock:jobs", "write:jobs"))
    idx_sync = promote_trace.index("lock:sync_state")
    assert idx_feeds < idx_fb < idx_jobs < idx_sync, (
        f"Promote violated feeds -> feedback_events -> jobs -> sync_state: {promote_trace}"
    )

    # Sub-test B: sync_push(max_attempts=1) combining split_cluster + item_feedback
    # SQL trace + barrier contender proves items -> clusters -> feedback_events -> sync_state
    push_trace: list[str] = []
    recording_push = False

    def _on_push_sql(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _many: bool
    ) -> None:
        if not recording_push:
            return
        tag = _classify_lock_stmt(statement)
        if tag is not None:
            push_trace.append(tag)

    sa.event.listen(sync_engine, "before_cursor_execute", _on_push_sql)
    try:
        item_locked = asyncio.Event()
        release_item_holder = asyncio.Event()

        async def item_holder() -> None:
            async with session_factory() as s_hold:
                await s_hold.execute(sa.select(Item).where(Item.id == iid2).with_for_update())
                await s_hold.execute(sa.select(Cluster).where(Cluster.id == cid).with_for_update())
                item_locked.set()
                await release_item_holder.wait()
                await s_hold.rollback()

        async def run_push_no_retry() -> list[str]:
            nonlocal recording_push
            await item_locked.wait()
            async with session_factory() as s_push:
                recording_push = True
                resp = await sync_push(
                    s_push,
                    device_id=dev_id,
                    request=SyncPushRequest(
                        mutations=[
                            SplitClusterMutation(
                                client_mutation_id=uuid.uuid4(),
                                client_timestamp=now,
                                type="split_cluster",
                                item_id=iid2,
                                source_cluster_id=cid,
                            ),
                            ItemFeedbackMutation(
                                client_mutation_id=uuid.uuid4(),
                                client_timestamp=now,
                                type="item_feedback",
                                item_id=iid2,
                                feedback_type="thumbs_up",
                                reason_text="Split + rate atomic",
                                client_seq=1,
                            ),
                        ]
                    ),
                    max_attempts=1,
                )
                recording_push = False
                return [r.outcome for r in resp.results]

        h2 = asyncio.create_task(item_holder())
        p2 = asyncio.create_task(run_push_no_retry())
        await item_locked.wait()
        await asyncio.sleep(0.05)
        release_item_holder.set()
        outcomes = await p2
        await h2
        assert outcomes == ["applied", "applied"]
    finally:
        sa.event.remove(sync_engine, "before_cursor_execute", _on_push_sql)

    idx_items = push_trace.index("lock:items")
    idx_clusters = push_trace.index("lock:clusters")
    idx_push_fb = push_trace.index("write:feedback_events")
    idx_push_sync = push_trace.index("lock:sync_state")
    assert idx_items < idx_clusters < idx_push_fb < idx_push_sync, (
        f"sync_push violated items -> clusters -> feedback_events -> sync_state: {push_trace}"
    )


async def test_1g_t10_online_feedback_instructions_settings_and_reactivation_budget_gd01_f1(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
) -> None:
    """1g-T10: /feedback, /feedback/summary, /instructions, /settings, PATCH legacy &
    reactivation 422."""
    _dev_id, token = await _create_device(session_factory, "api-dev")
    fid, [iid1, iid2] = await _seed_feed_with_items(session_factory, item_count=2)

    async with _make_client(db_engine, session_factory, token) as client:
        # 1. Item feedback + clear_vote excluded from /feedback/summary
        assert (
            await client.post(
                f"/api/v1/items/{iid1}/feedback",
                json={"feedback_type": "thumbs_up", "reason_text": "Great"},
            )
        ).status_code == 200
        assert (
            await client.post(
                f"/api/v1/items/{iid2}/feedback",
                json={"feedback_type": "thumbs_down", "reason_text": "Fluff"},
            )
        ).status_code == 200
        assert (
            await client.post(
                f"/api/v1/items/{iid2}/feedback",
                json={"feedback_type": "clear_vote"},
            )
        ).status_code == 200

        summary = (await client.get("/api/v1/feedback/summary")).json()
        assert summary["labeled_items_total"] == 1
        assert summary["thumbs_up_items"] == 1
        assert summary["thumbs_down_items"] == 0
        assert summary["items_with_reason"] == 1

        # 2. GET /api/v1/feedback filters & target_title
        fb_list = (await client.get("/api/v1/feedback?target_type=item&limit=10")).json()
        assert fb_list["total"] == 3
        assert fb_list["events"][0]["target_title"] in ("Article 0", "Article 1")

        # 3. GET/POST/DELETE /api/v1/feeds/{id}/instructions + 450-token budget 422
        r_add = await client.post(
            f"/api/v1/feeds/{fid}/instructions",
            json={"reason_text": "Prefer primary papers"},
        )
        assert r_add.status_code == 201
        note_id = r_add.json()["id"]

        r_del = await client.delete(f"/api/v1/feeds/{fid}/instructions/{note_id}")
        assert r_del.status_code == 200
        assert r_del.json()["already_archived"] is False
        # Idempotent second delete
        r_del2 = await client.delete(f"/api/v1/feeds/{fid}/instructions/{note_id}")
        assert r_del2.status_code == 200
        assert r_del2.json()["already_archived"] is True

        r_hist = await client.get(f"/api/v1/feeds/{fid}/instructions?include_archived=true")
        assert r_hist.status_code == 200
        assert len(r_hist.json()["instructions"]) == 1
        assert r_hist.json()["instructions"][0]["archived_at"] is not None

        # 4. PATCH /api/v1/feeds/{id}: unrelated fields allowed on legacy oversized feed,
        #    while curation_instructions > 450 tokens returns 422
        legacy_fid, _ = await _seed_feed_with_items(
            session_factory,
            curation_instructions="Legacy long standing instruction text. " * 100,
            item_count=0,
        )
        r_status_ok = await client.patch(f"/api/v1/feeds/{legacy_fid}", json={"status": "muted"})
        assert r_status_ok.status_code == 200
        r_over_patch = await client.patch(
            f"/api/v1/feeds/{legacy_fid}",
            json={
                "curation_instructions": "Still too long standing text. " * 100,
                "expected_config_version": 1,
            },
        )
        assert r_over_patch.status_code == 422

        # 5. GD-01-F1: Reactivating an unsubscribed feed with existing active notes > 450 tokens
        #    MUST fail with 422 on POST /api/v1/feeds AND non-zero on CLI, writing nothing!
        unsub_url = "https://unsub-budget.example.org/rss"
        unsub_fid, _ = await _seed_feed_with_items(
            session_factory,
            feed_url=unsub_url,
            curation_instructions="",
            status="unsubscribed",
            item_count=0,
        )
        # Add 3 active notes (~240 tokens) so adding a ~300-token standing text exceeds 450 combined
        for i in range(3):
            assert (
                await client.post(
                    f"/api/v1/feeds/{unsub_fid}/instructions",
                    json={
                        "reason_text": (
                            f"Active note {i}: Prioritize deep systems benchmarks, kernel traces, "
                            "reproducible performance analysis, and postmortems over hype."
                        )
                    },
                )
            ).status_code == 201

        standing_300_tokens = (
            "Prefer long-form primary research papers, storage engine internals, "
            "query optimizer architecture, and production reliability reports. " * 16
        )
        # Standalone is <= 450, but combined with the 3 active notes exceeds 450
        r_react_422 = await client.post(
            "/api/v1/feeds",
            json={
                "feed_url": unsub_url,
                "curation_instructions": standing_300_tokens,
            },
        )
        assert r_react_422.status_code == 422
        async with session_factory() as s:
            row_check = await s.get(Feed, unsub_fid)
            assert row_check is not None
            assert row_check.status == "unsubscribed"
            assert row_check.curation_instructions == ""

        # CLI smartrss feeds add also fails cleanly and leaves feed unsubscribed
        runner = CliRunner()
        mock_settings = Settings(database_url=test_db_url)
        with (
            patch("smartrss.cli.get_settings", return_value=mock_settings),
            patch(
                "smartrss.feeds.service.validate_feed_url",
                return_value=unsub_url,
            ),
        ):
            cli_res = runner.invoke(
                cli_app,
                [
                    "feeds",
                    "add",
                    unsub_url,
                    "--curation-instructions",
                    standing_300_tokens,
                ],
            )
            assert cli_res.exit_code != 0
        async with session_factory() as s:
            row_check2 = await s.get(Feed, unsub_fid)
            assert row_check2 is not None
            assert row_check2.status == "unsubscribed"

        # 6. GET / PATCH /api/v1/settings calibration_enabled & calibration_max_examples
        r_set_get = await client.get("/api/v1/settings")
        assert r_set_get.status_code == 200
        assert r_set_get.json()["calibration_enabled"] is True
        assert r_set_get.json()["calibration_max_examples"] == 6

        r_set_bad = await client.patch("/api/v1/settings", json={"calibration_max_examples": 13})
        assert r_set_bad.status_code == 422

        r_set_ok = await client.patch(
            "/api/v1/settings",
            json={"calibration_enabled": False, "calibration_max_examples": 4},
        )
        assert r_set_ok.status_code == 200
        assert r_set_ok.json()["calibration_enabled"] is False
        assert r_set_ok.json()["calibration_max_examples"] == 4

        # 7. Edge-case 404s, filtered GET /api/v1/feedback (feed + archived), and 20-note cap
        missing_id = uuid.uuid4()
        assert (
            await client.post(
                f"/api/v1/items/{missing_id}/feedback",
                json={"feedback_type": "thumbs_up"},
            )
        ).status_code == 404
        assert (
            await client.post(
                f"/api/v1/feeds/{missing_id}/instructions",
                json={"reason_text": "Note"},
            )
        ).status_code == 404
        assert (
            await client.delete(f"/api/v1/feeds/{missing_id}/instructions/{missing_id}")
        ).status_code == 404
        assert (
            await client.delete(f"/api/v1/feeds/{fid}/instructions/{missing_id}")
        ).status_code == 404
        assert (
            await client.post(
                f"/api/v1/feeds/{missing_id}/instructions/promote",
                json={
                    "expected_config_version": 1,
                    "instruction_ids": [str(missing_id)],
                    "curation_instructions": "Merged",
                },
            )
        ).status_code == 404

        r_fb_filtered = await client.get(
            f"/api/v1/feedback?target_type=feed&feedback_type=feed_instruction"
            f"&target_id={fid}&include_archived=true"
        )
        assert r_fb_filtered.status_code == 200
        assert r_fb_filtered.json()["total"] >= 1
        assert all(ev["target_title"] == "Promote Feed" for ev in r_fb_filtered.json()["events"])

        # 20-note cap via REST POST /api/v1/feeds/{id}/instructions -> 422 on 21st
        cap_fid = uuid.uuid4()
        async with session_factory() as s:
            s.add(Feed(id=cap_fid, feed_url="https://cap20.example.org/rss", title="Cap20 Feed"))
            await s.flush()
            await sync_log.record(s, [SyncEvent("feed", cap_fid, "upsert")])
            await s.commit()
        for idx in range(20):
            r_add = await client.post(
                f"/api/v1/feeds/{cap_fid}/instructions",
                json={"reason_text": f"Rule {idx}"},
            )
            assert r_add.status_code == 201
        r_21 = await client.post(
            f"/api/v1/feeds/{cap_fid}/instructions",
            json={"reason_text": "Rule 20"},
        )
        assert r_21.status_code == 422
