"""Real-PG integration tests for Milestone 1g Slice 2 sync push, convergence, audits & hydration.

Covers 1g-T02, 1g-T03, 1g-T04, 1g-T05.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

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
    SyncState,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.security.auth import generate_bearer_token, hash_secret
from smartrss.security.safe_http import SSRFPolicy
from smartrss.sync.schemas import (
    FeedInstructionAddMutation,
    FeedInstructionArchiveMutation,
    ItemFeedbackMutation,
)
from smartrss.sync.service import _mutation_payload_sha256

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


async def _seed_feed_items(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    count: int = 2,
    expired_last: bool = False,
    with_enrichment: bool = True,
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    now = datetime.now(UTC)
    fid = uuid.uuid4()
    item_ids: list[uuid.UUID] = []
    async with session_factory() as s:
        s.add(
            Feed(
                id=fid,
                feed_url=f"https://{fid.hex[:8]}.example.org/rss",
                title="Test Feed",
                curation_instructions="Focus on distributed systems.",
            )
        )
        events = [SyncEvent("feed", fid, "upsert")]
        for i in range(count):
            iid = uuid.uuid4()
            item_ids.append(iid)
            is_exp = expired_last and (i == count - 1)
            s.add(
                Item(
                    id=iid,
                    feed_id=fid,
                    guid=f"g-{iid.hex[:8]}",
                    raw_url=f"https://{fid.hex[:8]}.example.org/p/{i}",
                    canonical_url=f"https://{fid.hex[:8]}.example.org/p/{i}",
                    title=f"Item {i} Distributed Consensus",
                    raw_summary="Deep dive into Raft and Paxos consensus protocols.",
                    extraction_status="ok",
                    state="expired" if is_exp else "unread",
                    expired_at=now if is_exp else None,
                    fetched_at=now - timedelta(minutes=i),
                    read_state_updated_at=now - timedelta(minutes=10),
                    starred_updated_at=now - timedelta(minutes=10),
                )
            )
            events.append(SyncEvent("item", iid, "upsert"))
            if with_enrichment:
                s.add(
                    ItemEnrichment(
                        id=uuid.uuid4(),
                        item_id=iid,
                        status="completed",
                        is_current=True,
                        tldr="Consensus summary.",
                        takeaways=["Point 1"],
                        depth_type="deep-dive",
                        relevance_tier=4,
                        relevance_rationale="Matches systems interest.",
                        research_context="Paper confirms linearizability.",
                        model_name="qwen3.5",
                        calibration_examples_hash="calhash-123",
                        calibration_example_item_ids=[str(uuid.uuid4()), str(uuid.uuid4())],
                    )
                )
        await s.flush()
        await sync_log.record(s, events)
        await s.commit()
    return fid, item_ids


async def test_1g_t02_sync_push_feedback_instructions_budget_idempotency_and_snapshots(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T02: item_feedback, feed_instruction_add/archive, budget, GD-04 idempotency, snapshots."""
    _dev_id, token = await _create_device(session_factory, "laptop-1")
    fid, item_ids = await _seed_feed_items(session_factory, count=2, expired_last=True)
    unread_id, expired_id = item_ids
    now = datetime.now(UTC)

    # Canonical payload_sha256 invariant to TZ offset & UUID case
    m1 = ItemFeedbackMutation(
        client_mutation_id=uuid.uuid4(),
        client_timestamp=datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC),
        type="item_feedback",
        item_id=unread_id,
        feedback_type="thumbs_up",
        reason_text="  Good depth  ",
        client_seq=1,
    )
    m2 = ItemFeedbackMutation(
        client_mutation_id=uuid.uuid4(),
        client_timestamp=datetime(2026, 12, 1, 7, 0, 0, tzinfo=UTC) + timedelta(hours=5),
        type="item_feedback",
        item_id=uuid.UUID(str(unread_id).upper()),
        feedback_type="thumbs_up",
        reason_text="Good depth",
        client_seq=1,
    )
    assert _mutation_payload_sha256(m1) == _mutation_payload_sha256(m2)

    instr_1 = uuid.uuid4()
    instr_2 = uuid.uuid4()
    assert _mutation_payload_sha256(
        FeedInstructionAddMutation(
            client_mutation_id=uuid.uuid4(),
            client_timestamp=now,
            type="feed_instruction_add",
            feed_id=fid,
            instruction_id=instr_1,
            reason_text="  Skip roundups  ",
        )
    ) == _mutation_payload_sha256(
        FeedInstructionAddMutation(
            client_mutation_id=uuid.uuid4(),
            client_timestamp=now,
            type="feed_instruction_add",
            feed_id=fid,
            instruction_id=instr_1,
            reason_text="Skip roundups",
        )
    )
    assert _mutation_payload_sha256(
        FeedInstructionArchiveMutation(
            client_mutation_id=uuid.uuid4(),
            client_timestamp=now,
            type="feed_instruction_archive",
            feed_id=fid,
            feedback_event_id=instr_1,
        )
    )

    async with _make_client(db_engine, session_factory, token) as client:
        # 1. Vote on unread & expired items + same-batch add & archive feed note under
        # autoflush=False
        r = await client.post(
            "/api/v1/sync/push",
            json={
                "mutations": [
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": now.isoformat(),
                        "type": "item_feedback",
                        "item_id": str(unread_id),
                        "feedback_type": "thumbs_up",
                        "reason_text": "Great consensus breakdown",
                        "client_seq": 1,
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": now.isoformat(),
                        "type": "item_feedback",
                        "item_id": str(expired_id),
                        "feedback_type": "thumbs_down",
                        "reason_text": "Expired item vote allowed",
                        "client_seq": 2,
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": now.isoformat(),
                        "type": "feed_instruction_add",
                        "feed_id": str(fid),
                        "instruction_id": str(instr_1),
                        "reason_text": "Skip weekly link roundups",
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": (now + timedelta(seconds=1)).isoformat(),
                        "type": "feed_instruction_add",
                        "feed_id": str(fid),
                        "instruction_id": str(instr_2),
                        "reason_text": "Temporary note to archive in same batch",
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": (now + timedelta(seconds=2)).isoformat(),
                        "type": "feed_instruction_archive",
                        "feed_id": str(fid),
                        "feedback_event_id": str(instr_2),
                    },
                    # Double archive -> superseded with hydrated active_feed_instructions
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": (now + timedelta(seconds=3)).isoformat(),
                        "type": "feed_instruction_archive",
                        "feed_id": str(fid),
                        "feedback_event_id": str(instr_2),
                    },
                ]
            },
        )
        assert r.status_code == 200
        res = r.json()["results"]
        assert [x["outcome"] for x in res] == [
            "applied",
            "applied",
            "applied",
            "applied",
            "applied",
            "superseded",
        ]
        # Snapshot hydration invariant: superseded archive returns active instr_1 (not [])
        snap_notes = res[5]["current_entity"]["active_feed_instructions"]
        assert [n["id"] for n in snap_notes] == [str(instr_1)]

        # Verify evaluation snapshot payload captured on item_feedback
        async with session_factory() as s:
            fb_row = (
                await s.execute(
                    sa.select(FeedbackEvent).where(
                        FeedbackEvent.target_id == unread_id,
                        FeedbackEvent.feedback_type == "thumbs_up",
                    )
                )
            ).scalar_one()
            assert fb_row.payload["relevance_tier"] == 4
            assert fb_row.payload["calibration_examples_hash"] == "calhash-123"
            assert len(fb_row.payload["calibration_example_item_ids"]) == 2
            assert fb_row.payload["had_research_context"] is True

        # 2. GD-04 idempotent re-send of instr_1 & instr_2 with brand new client_mutation_ids ->
        # superseded
        #    AND mismatched text for instr_1 -> rejected instruction_id_conflict
        # AND stale item_set_state / feed_set_field snapshots MUST hydrate user_feedback &
        # active_feed_instructions
        r2 = await client.post(
            "/api/v1/sync/push",
            json={
                "mutations": [
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": (now + timedelta(seconds=5)).isoformat(),
                        "type": "feed_instruction_add",
                        "feed_id": str(fid),
                        "instruction_id": str(instr_1),
                        "reason_text": "Skip weekly link roundups",
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": (now + timedelta(seconds=5)).isoformat(),
                        "type": "feed_instruction_add",
                        "feed_id": str(fid),
                        "instruction_id": str(instr_2),
                        "reason_text": "Temporary note to archive in same batch",
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": (now + timedelta(seconds=5)).isoformat(),
                        "type": "feed_instruction_add",
                        "feed_id": str(fid),
                        "instruction_id": str(instr_1),
                        "reason_text": "Conflicting text for same ID",
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": (now - timedelta(hours=1)).isoformat(),
                        "type": "item_set_state",
                        "item_id": str(unread_id),
                        "state": "read",
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": (now - timedelta(hours=1)).isoformat(),
                        "type": "feed_set_field",
                        "feed_id": str(fid),
                        "field": "status",
                        "value": "paused",
                    },
                ]
            },
        )
        assert r2.status_code == 200
        res2 = r2.json()["results"]
        assert res2[0]["outcome"] == "superseded"
        assert res2[0]["reason"] is None
        assert res2[1]["outcome"] == "superseded"
        assert res2[2]["outcome"] == "rejected"
        assert res2[2]["reason"] == "instruction_id_conflict"
        assert res2[3]["outcome"] == "superseded"
        assert res2[3]["current_entity"]["user_feedback"]["feedback_type"] == "thumbs_up"
        assert res2[4]["outcome"] == "superseded"
        assert [n["id"] for n in res2[4]["current_entity"]["active_feed_instructions"]] == [
            str(instr_1)
        ]

        # 3. GD-01 write-time 450-token budget rejection on feed_instruction_add
        budget_muts = [
            {
                "client_mutation_id": str(uuid.uuid4()),
                "client_timestamp": (now + timedelta(seconds=10 + i)).isoformat(),
                "type": "feed_instruction_add",
                "feed_id": str(fid),
                "instruction_id": str(uuid.uuid4()),
                "reason_text": (
                    f"Rule {i}: Prioritize deeply researched distributed systems benchmarks "
                    f"with reproducible latency numbers, kernel profiles, and real workloads. "
                    f"Avoid vendor announcements, promotional summaries, or conference teasers."
                ),
            }
            for i in range(10)
        ]
        r3 = await client.post("/api/v1/sync/push", json={"mutations": budget_muts})
        assert r3.status_code == 200
        reasons3 = [x["reason"] for x in r3.json()["results"]]
        assert "feed_instructions_budget_exceeded" in reasons3

        # 4. 20-note cap rejection (using tiny 1-char notes on a fresh feed)
        fid2, _ = await _seed_feed_items(session_factory, count=1)
        cap_muts = [
            {
                "client_mutation_id": str(uuid.uuid4()),
                "client_timestamp": (now + timedelta(seconds=20 + i)).isoformat(),
                "type": "feed_instruction_add",
                "feed_id": str(fid2),
                "instruction_id": str(uuid.uuid4()),
                "reason_text": f"n{i}",
            }
            for i in range(21)
        ]
        r4 = await client.post("/api/v1/sync/push", json={"mutations": cap_muts})
        assert r4.status_code == 200
        res4 = r4.json()["results"]
        assert all(x["outcome"] == "applied" for x in res4[:20])
        assert res4[20]["outcome"] == "rejected"
        assert res4[20]["reason"] == "max_feed_instructions_exceeded"


async def test_1g_t03_two_stage_vote_convergence_clamped_client_seq_and_online_c7(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T03: Cross-device permutation convergence, +5m clamped client_seq (GD-02) & online C7."""
    _d1, tok1 = await _create_device(session_factory, "dev-a")
    _d2, tok2 = await _create_device(session_factory, "dev-b")
    _fid, [iid] = await _seed_feed_items(session_factory, count=1)

    now = datetime.now(UTC)
    # 1. Single device offline with future clock (+10 min -> both clamped to server_now + 5m)
    #    thumbs_up (seq=1) then clear_vote (seq=2) MUST resolve to clear_vote (None)!
    future_ts = (now + timedelta(minutes=10)).isoformat()
    async with _make_client(db_engine, session_factory, tok1) as c1:
        r_clamp = await c1.post(
            "/api/v1/sync/push",
            json={
                "mutations": [
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": future_ts,
                        "type": "item_feedback",
                        "item_id": str(iid),
                        "feedback_type": "thumbs_up",
                        "reason_text": "initial tap",
                        "client_seq": 1,
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "client_timestamp": future_ts,
                        "type": "item_feedback",
                        "item_id": str(iid),
                        "feedback_type": "clear_vote",
                        "reason_text": None,
                        "client_seq": 2,
                    },
                ]
            },
        )
        assert r_clamp.status_code == 200
        assert [x["outcome"] for x in r_clamp.json()["results"]] == ["applied", "applied"]

        boot = await c1.get("/api/v1/sync/bootstrap")
        assert boot.status_code == 200
        item_dto = next(it for it in boot.json()["items"] if it["id"] == str(iid))
        assert item_dto["user_feedback"] is None

        # 2. Online POST /api/v1/items/{id}/feedback uses monotonic C7 timestamp and beats prior +5m
        # clamped vote
        r_online = await c1.post(
            f"/api/v1/items/{iid}/feedback",
            json={"feedback_type": "thumbs_down", "reason_text": "Online override"},
        )
        assert r_online.status_code == 200
        assert r_online.json()["user_feedback"]["feedback_type"] == "thumbs_down"
        assert r_online.json()["user_feedback"]["reason_text"] == "Online override"

    # 3. Cross-device arrival order invariance on a fresh item
    _fid2, [iid_ab, iid_ba] = await _seed_feed_items(session_factory, count=2)
    tie_ts = (now - timedelta(seconds=30)).isoformat()
    mut_a_1: dict[str, Any] = {
        "client_mutation_id": str(uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")),
        "client_timestamp": tie_ts,
        "type": "item_feedback",
        "item_id": str(iid_ab),
        "feedback_type": "thumbs_up",
        "reason_text": "A",
        "client_seq": 1,
    }
    mut_b_1: dict[str, Any] = {
        "client_mutation_id": str(uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")),
        "client_timestamp": tie_ts,
        "type": "item_feedback",
        "item_id": str(iid_ab),
        "feedback_type": "thumbs_down",
        "reason_text": "B",
        "client_seq": 1,
    }
    mut_a_2 = {
        **mut_a_1,
        "client_mutation_id": str(uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")),
        "item_id": str(iid_ba),
    }
    mut_b_2 = {
        **mut_b_1,
        "client_mutation_id": str(uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")),
        "item_id": str(iid_ba),
    }

    async with (
        _make_client(db_engine, session_factory, tok1) as c1,
        _make_client(db_engine, session_factory, tok2) as c2,
    ):
        # Order A then B on iid_ab
        assert (
            await c1.post("/api/v1/sync/push", json={"mutations": [mut_a_1]})
        ).status_code == 200
        r_b_late = await c2.post("/api/v1/sync/push", json={"mutations": [mut_b_1]})
        assert r_b_late.json()["results"][0]["outcome"] == "superseded"

        # Reverse order B then A on iid_ba
        assert (
            await c2.post("/api/v1/sync/push", json={"mutations": [mut_b_2]})
        ).status_code == 200
        r_a_late = await c1.post("/api/v1/sync/push", json={"mutations": [mut_a_2]})
        assert r_a_late.json()["results"][0]["outcome"] == "applied"

        boot = (await c1.get("/api/v1/sync/bootstrap")).json()
        by_id = {it["id"]: it["user_feedback"] for it in boot["items"]}
        # Stage 2 tie-break gives thumbs_up > thumbs_down regardless of arrival order
        assert by_id[str(iid_ab)]["feedback_type"] == "thumbs_up"
        assert by_id[str(iid_ba)]["feedback_type"] == "thumbs_up"


async def test_1g_t04_atomic_audit_events_split_cluster_and_fetch_pdfs(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T04: split_cluster audit + config_fetch_pdfs_audit across sync_push, PATCH, create,
    reactivate."""
    _dev_id, token = await _create_device(session_factory, "audit-dev")
    fid, [iid1, iid2] = await _seed_feed_items(session_factory, count=2)
    now = datetime.now(UTC)

    # Create a 2-item cluster so SplitClusterMutation applies
    cid = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Cluster(
                id=cid,
                representative_item_id=iid1,
                title="Shared Story",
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
                SyncEvent("cluster", cid, "upsert"),
                SyncEvent("item", iid1, "upsert"),
                SyncEvent("item", iid2, "upsert"),
            ],
        )
        await s.commit()

    async with _make_client(db_engine, session_factory, token) as client:
        # 1. SplitClusterMutation + FeedSetFieldMutation(fetch_pdfs=True)
        split_mid = str(uuid.uuid4())
        pdf_mid = str(uuid.uuid4())
        r = await client.post(
            "/api/v1/sync/push",
            json={
                "mutations": [
                    {
                        "client_mutation_id": split_mid,
                        "client_timestamp": now.isoformat(),
                        "type": "split_cluster",
                        "item_id": str(iid2),
                        "source_cluster_id": str(cid),
                    },
                    {
                        "client_mutation_id": pdf_mid,
                        "client_timestamp": now.isoformat(),
                        "type": "feed_set_field",
                        "feed_id": str(fid),
                        "field": "research_policy.fetch_pdfs",
                        "value": True,
                    },
                ]
            },
        )
        assert r.status_code == 200
        assert [x["outcome"] for x in r.json()["results"]] == ["applied", "applied"]

        # Replay produces zero duplicate audit events
        r_rep = await client.post(
            "/api/v1/sync/push",
            json={
                "mutations": [
                    {
                        "client_mutation_id": pdf_mid,
                        "client_timestamp": now.isoformat(),
                        "type": "feed_set_field",
                        "feed_id": str(fid),
                        "field": "research_policy.fetch_pdfs",
                        "value": True,
                    }
                ]
            },
        )
        assert r_rep.status_code == 200

        # 2. Online PATCH no-op (still True) -> zero audit rows; transition True -> False -> 1 row
        rp_noop = await client.patch(
            f"/api/v1/feeds/{fid}",
            json={
                "research_policy": {
                    "enabled": True,
                    "fetch_pdfs": True,
                    "guidance": "",
                    "max_hops": 1,
                }
            },
        )
        assert rp_noop.status_code == 200
        rp_off = await client.patch(
            f"/api/v1/feeds/{fid}",
            json={
                "research_policy": {
                    "enabled": True,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                }
            },
        )
        assert rp_off.status_code == 200

        # 3. Feed creation with fetch_pdfs=True -> 1 row (source="create")
        r_create = await client.post(
            "/api/v1/feeds",
            json={
                "feed_url": "https://papers.example.org/rss",
                "title": "Papers Feed",
                "research_policy": {
                    "enabled": True,
                    "fetch_pdfs": True,
                    "guidance": "",
                    "max_hops": 1,
                },
            },
        )
        assert r_create.status_code == 201
        created_fid = r_create.json()["id"]

        # 4. Unsubscribe then reactivate with fetch_pdfs=False -> 1 row (source="reactivate")
        assert (
            await client.patch(f"/api/v1/feeds/{created_fid}", json={"status": "unsubscribed"})
        ).status_code == 200
        r_react = await client.post(
            "/api/v1/feeds",
            json={
                "feed_url": "https://papers.example.org/rss",
                "research_policy": {
                    "enabled": True,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                },
            },
        )
        assert r_react.status_code == 201

    async with session_factory() as s:
        splits = list(
            (
                await s.execute(
                    sa.select(FeedbackEvent).where(FeedbackEvent.feedback_type == "split_cluster")
                )
            )
            .scalars()
            .all()
        )
        assert len(splits) == 1
        assert splits[0].target_id == cid
        assert splits[0].payload["item_id"] == str(iid2)

        audits = list(
            (
                await s.execute(
                    sa.select(FeedbackEvent)
                    .where(FeedbackEvent.feedback_type == "config_fetch_pdfs_audit")
                    .order_by(FeedbackEvent.created_at.asc(), FeedbackEvent.id.asc())
                )
            )
            .scalars()
            .all()
        )
        sources_transitions = [
            (a.payload["source"], a.payload["old_value"], a.payload["new_value"]) for a in audits
        ]
        assert sources_transitions == [
            ("sync_push", False, True),
            ("online_patch", True, False),
            ("create", False, True),
            ("reactivate", True, False),
        ]


async def test_1g_t05_hydration_across_bootstrap_pull_search_clusters_and_feeds(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T05: Hydrate user_feedback, active_feed_instructions & calibration_examples_count
    everywhere."""
    _dev_id, token = await _create_device(session_factory, "hydrate-dev")
    fid, [iid1, iid2] = await _seed_feed_items(session_factory, count=2, with_enrichment=True)
    now = datetime.now(UTC)

    # Put both items in a cluster and populate search_vector so /search finds iid1
    cid = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Cluster(
                id=cid,
                representative_item_id=iid1,
                title="Consensus Cluster",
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
                SyncEvent("cluster", cid, "upsert"),
                SyncEvent("item", iid1, "upsert"),
                SyncEvent("item", iid2, "upsert"),
            ],
        )
        await s.commit()

    from smartrss.search.fts import rebuild_item_search_vector

    async with session_factory() as s:
        await rebuild_item_search_vector(
            s,
            item_id=iid1,
            title="Item 0 Distributed Consensus",
            author=None,
            raw_summary="Deep dive into Raft and Paxos consensus protocols.",
            extracted_text=None,
        )
        await s.commit()

    async with _make_client(db_engine, session_factory, token) as client:
        # Capture watermark before mutations
        async with session_factory() as s:
            st = await s.get(SyncState, 1)
            assert st is not None
            before_seq = st.current_seq
            epoch = str(st.instance_epoch)

        assert (
            await client.post(
                f"/api/v1/items/{iid1}/feedback",
                json={"feedback_type": "thumbs_up", "reason_text": "Essential"},
            )
        ).status_code == 200
        assert (
            await client.post(
                f"/api/v1/feeds/{fid}/instructions",
                json={"reason_text": "Highlight formal proofs"},
            )
        ).status_code == 201

        # 1. sync/bootstrap
        boot = (await client.get("/api/v1/sync/bootstrap")).json()
        b_item = next(it for it in boot["items"] if it["id"] == str(iid1))
        assert b_item["user_feedback"]["feedback_type"] == "thumbs_up"
        assert b_item["enrichment"]["calibration_examples_count"] == 2
        b_feed = next(f for f in boot["feeds"] if f["id"] == str(fid))
        assert len(b_feed["active_feed_instructions"]) == 1
        assert boot["app_settings"]["calibration_enabled"] is True
        assert boot["app_settings"]["calibration_max_examples"] == 6

        # 2. sync/pull
        pull = (await client.get(f"/api/v1/sync/pull?since_seq={before_seq}&epoch={epoch}")).json()
        p_item = next(
            c["data"]
            for c in pull["changes"]
            if c["entity_type"] == "item" and c["entity_id"] == str(iid1)
        )
        assert p_item["user_feedback"]["reason_text"] == "Essential"
        assert p_item["enrichment"]["calibration_examples_count"] == 2
        p_feed = next(
            c["data"]
            for c in pull["changes"]
            if c["entity_type"] == "feed" and c["entity_id"] == str(fid)
        )
        assert p_feed["active_feed_instructions"][0]["reason_text"] == "Highlight formal proofs"

        # 3. GET /api/v1/search
        srch = (await client.get("/api/v1/search?q=consensus")).json()
        assert srch["total"] >= 1
        s_item = srch["results"][0]["item"]
        assert s_item["user_feedback"]["feedback_type"] == "thumbs_up"
        assert s_item["enrichment"]["calibration_examples_count"] == 2

        # 4. GET /api/v1/clusters/{id}
        cl = (await client.get(f"/api/v1/clusters/{cid}")).json()
        cl_item = next(it for it in cl["items"] if it["id"] == str(iid1))
        assert cl_item["user_feedback"]["feedback_type"] == "thumbs_up"

        # 5. GET /api/v1/feeds & GET /api/v1/feeds/{id}
        f_get = (await client.get(f"/api/v1/feeds/{fid}")).json()
        assert len(f_get["active_feed_instructions"]) == 1
        assert (
            f_get["effective_instructions_estimated_tokens"]
            > f_get["curation_instructions_estimated_tokens"]
        )
        f_list = (await client.get("/api/v1/feeds")).json()
        assert len(next(f for f in f_list if f["id"] == str(fid))["active_feed_instructions"]) == 1


async def test_l08_offline_archive_never_precedes_created_at(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """L-08 regression: offline add+archive with a past client_timestamp must clamp
    archived_at >= created_at while preserving the client timestamp in payload."""
    _, token = await _create_device(session_factory, "l08-dev")
    fid, _ = await _seed_feed_items(session_factory, count=1)

    instr_id = uuid.uuid4()
    past_add_ts = datetime.now(UTC) - timedelta(hours=2)
    past_archive_ts = datetime.now(UTC) - timedelta(hours=1, minutes=50)

    async with _make_client(db_engine, session_factory, token) as client:
        resp = await client.post(
            "/api/v1/sync/push",
            json={
                "mutations": [
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "type": "feed_instruction_add",
                        "feed_id": str(fid),
                        "instruction_id": str(instr_id),
                        "reason_text": "Temporary note added offline",
                        "client_timestamp": past_add_ts.isoformat(),
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "type": "feed_instruction_archive",
                        "feed_id": str(fid),
                        "feedback_event_id": str(instr_id),
                        "client_timestamp": past_archive_ts.isoformat(),
                    },
                ]
            },
        )
        assert resp.status_code == 200
        results = resp.json()["results"]
        assert [r["outcome"] for r in results] == ["applied", "applied"]

    async with session_factory() as s:
        row = await s.get(FeedbackEvent, instr_id)
        assert row is not None
        assert row.archived_at is not None
        assert row.archived_at >= row.created_at, (
            f"archived_at ({row.archived_at}) must not precede created_at ({row.created_at})"
        )
        assert row.payload.get("archived_client_ts") is not None


async def test_l09_reason_text_500_chars_with_surrounding_whitespace_accepted(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """L-09 regression: 500-char reason_text padded with surrounding whitespace must be
    accepted (stripped to 500 chars) on BOTH sync push and online REST endpoints, while
    501 stripped chars still fails validation (422)."""
    _, token = await _create_device(session_factory, "l09-dev")
    fid, items = await _seed_feed_items(session_factory, count=2)

    padded_500 = "  \t " + ("x" * 500) + " \n  "
    too_long_501 = " " + ("y" * 501) + " "
    now_iso = datetime.now(UTC).isoformat()

    async with _make_client(db_engine, session_factory, token) as client:
        # 1. Sync push: item_feedback + feed_instruction_add with padded 500-char text -> 200
        instr_sync_id = uuid.uuid4()
        r_push = await client.post(
            "/api/v1/sync/push",
            json={
                "mutations": [
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "type": "item_feedback",
                        "item_id": str(items[0]),
                        "feedback_type": "thumbs_up",
                        "reason_text": padded_500,
                        "client_seq": 1,
                        "client_timestamp": now_iso,
                    },
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "type": "feed_instruction_add",
                        "feed_id": str(fid),
                        "instruction_id": str(instr_sync_id),
                        "reason_text": padded_500,
                        "client_timestamp": now_iso,
                    },
                ]
            },
        )
        assert r_push.status_code == 200, r_push.text
        assert [r["outcome"] for r in r_push.json()["results"]] == ["applied", "applied"]

        # 2. Sync push: 501 stripped chars still rejected with 422
        r_push_bad = await client.post(
            "/api/v1/sync/push",
            json={
                "mutations": [
                    {
                        "client_mutation_id": str(uuid.uuid4()),
                        "type": "item_feedback",
                        "item_id": str(items[0]),
                        "feedback_type": "thumbs_up",
                        "reason_text": too_long_501,
                        "client_seq": 2,
                        "client_timestamp": now_iso,
                    }
                ]
            },
        )
        assert r_push_bad.status_code == 422

        # 3. Online REST: POST /items/{id}/feedback + POST /feeds/{id}/instructions -> 200/201
        r_item = await client.post(
            f"/api/v1/items/{items[1]}/feedback",
            json={"feedback_type": "thumbs_down", "reason_text": padded_500},
        )
        assert r_item.status_code == 200, r_item.text
        assert r_item.json()["user_feedback"]["reason_text"] == "x" * 500

        r_instr = await client.post(
            f"/api/v1/feeds/{fid}/instructions",
            json={"reason_text": padded_500},
        )
        assert r_instr.status_code == 201, r_instr.text
        assert r_instr.json()["reason_text"] == "x" * 500

        # 4. Online REST: 501 stripped chars still rejected with 422
        r_item_bad = await client.post(
            f"/api/v1/items/{items[1]}/feedback",
            json={"feedback_type": "thumbs_down", "reason_text": too_long_501},
        )
        assert r_item_bad.status_code == 422
        r_instr_bad = await client.post(
            f"/api/v1/feeds/{fid}/instructions",
            json={"reason_text": too_long_501},
        )
        assert r_instr_bad.status_code == 422


async def test_l10_sql_and_python_vote_resolver_agree_under_c_collation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """L-10 regression: SQL two-stage vote CTEs (COLLATE "C") must agree with Python
    resolve_winning_vote across mixed-case/Unicode equal-effective_ts cross-device ties."""
    import random

    from smartrss.domain.feedback import ItemVoteRecord, resolve_winning_vote
    from smartrss.feedback.service import (
        export_eval_dataset,
        get_feedback_summary,
        load_calibration_candidates,
        load_winning_vote_event_for_item,
    )

    tie_ts = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    dev_a = uuid.uuid4()
    dev_b = uuid.uuid4()
    dev_c = uuid.uuid4()

    # Deterministic mixed-case pairs where en_US.utf8 disagrees with code-point ("C") order:
    # In C/Python: 'a' (97) > 'B' (66), 'z' (122) > 'A' (65), 'alpha' > 'BETA'.
    # In en_US.utf8: 'a' < 'B' and 'alpha' < 'BETA'.
    explicit_pairs = [
        ("a", "B"),
        ("B", "a"),
        ("alpha", "BETA"),
        ("z", "A"),
        ("cafe", "CAFÉ"),
        ("note-2", "Note-1"),
    ]
    rng = random.Random(20261201)  # noqa: S311
    alphabet = ["a", "A", "b", "B", "z", "Z", "alpha", "Alpha", "BETA", "beta", "é", "É", ""]

    fid, item_ids = await _seed_feed_items(session_factory, count=len(explicit_pairs) + 20)
    target_item_id = uuid.uuid4()

    async with session_factory() as s:
        for idx, dev_id in enumerate((dev_a, dev_b, dev_c)):
            s.add(
                Device(
                    id=dev_id,
                    name=f"l10-dev-{idx}",
                    platform="ubuntu",
                    token_hash=hash_secret(f"l10-{idx}"),
                )
            )
        await s.flush()

        s.add(
            Item(
                id=target_item_id,
                feed_id=fid,
                guid="l10-target",
                title="Target item for calibration",
                raw_url="https://l10.example.com/target",
                canonical_url="https://l10.example.com/target",
                state="unread",
                fetched_at=tie_ts,
                read_state_updated_at=tie_ts,
                starred_updated_at=tie_ts,
            )
        )
        await s.flush()

        expected_by_item: dict[uuid.UUID, ItemVoteRecord] = {}
        # 1. Explicit mixed-case pairs across 2 devices with identical effective_ts & feedback_type
        for i, (reason1, reason2) in enumerate(explicit_pairs):
            iid = item_ids[i]
            recs: list[ItemVoteRecord] = []
            for dev_id, reason in ((dev_a, reason1), (dev_b, reason2)):
                eid = uuid.uuid4()
                mid = uuid.uuid4()
                ev = FeedbackEvent(
                    id=eid,
                    target_type="item",
                    target_id=iid,
                    device_id=dev_id,
                    client_mutation_id=mid,
                    client_seq=1,
                    feedback_type="thumbs_up",
                    reason_text=reason or None,
                    payload={"source": "l10"},
                    effective_ts=tie_ts,
                    created_at=tie_ts,
                )
                s.add(ev)
                recs.append(
                    ItemVoteRecord(
                        id=eid,
                        device_id=dev_id,
                        client_mutation_id=mid,
                        client_seq=1,
                        feedback_type="thumbs_up",
                        reason_text=reason or None,
                        effective_ts=tie_ts,
                        created_at=tie_ts,
                    )
                )
            win = resolve_winning_vote(recs)
            assert win is not None
            expected_by_item[iid] = win

        # 2. Generated 20-item multi-device tie fuzz matrix
        for j in range(20):
            iid = item_ids[len(explicit_pairs) + j]
            recs = []
            for dev_id in (dev_a, dev_b, dev_c):
                for seq in range(1, rng.randint(1, 3) + 1):
                    eid = uuid.uuid4()
                    mid = uuid.uuid4()
                    ftype = rng.choice(["thumbs_up", "thumbs_down", "clear_vote"])
                    raw_reason = None if ftype == "clear_vote" else (rng.choice(alphabet) or None)
                    ev = FeedbackEvent(
                        id=eid,
                        target_type="item",
                        target_id=iid,
                        device_id=dev_id,
                        client_mutation_id=mid,
                        client_seq=seq,
                        feedback_type=ftype,
                        reason_text=raw_reason,
                        payload={"source": "l10-fuzz"},
                        effective_ts=tie_ts,
                        created_at=tie_ts,
                    )
                    s.add(ev)
                    recs.append(
                        ItemVoteRecord(
                            id=eid,
                            device_id=dev_id,
                            client_mutation_id=mid,
                            client_seq=seq,
                            feedback_type=ftype,
                            reason_text=raw_reason,
                            effective_ts=tie_ts,
                            created_at=tie_ts,
                        )
                    )
            win = resolve_winning_vote(recs)
            assert win is not None
            expected_by_item[iid] = win

        await s.flush()
        await sync_log.record(
            s,
            [
                SyncEvent("item", target_item_id, "upsert"),
                *(SyncEvent("item", iid, "upsert") for iid in item_ids),
            ],
        )
        await s.commit()

    async with session_factory() as s:
        # Check CTE #1: load_winning_vote_event_for_item (_WINNING_VOTES_FOR_ITEMS_SQL)
        for iid, py_win in expected_by_item.items():
            sql_win = await load_winning_vote_event_for_item(s, iid)
            assert sql_win is not None
            assert sql_win.id == py_win.id, (
                f"SQL vs Python tie-break mismatch on {iid}: "
                f"sql=({sql_win.feedback_type}, {sql_win.reason_text!r}) vs "
                f"py=({py_win.feedback_type}, {py_win.reason_text!r})"
            )
            assert sql_win.feedback_type == py_win.feedback_type
            assert sql_win.reason_text == py_win.reason_text

        # Check CTE #2: load_calibration_candidates
        cands = await load_calibration_candidates(
            s,
            target_item_id=target_item_id,
            target_feed_id=fid,
            as_of=tie_ts + timedelta(seconds=1),
        )
        cand_by_id = {c.item_id: c for c in cands}
        for i in range(len(explicit_pairs)):
            iid = item_ids[i]
            assert cand_by_id[iid].reason_text == expected_by_item[iid].reason_text

        # Check CTE #3: get_feedback_summary counts match Python winners
        summary = await get_feedback_summary(s)
        py_up = sum(1 for w in expected_by_item.values() if w.feedback_type == "thumbs_up")
        py_down = sum(1 for w in expected_by_item.values() if w.feedback_type == "thumbs_down")
        py_reason = sum(
            1
            for w in expected_by_item.values()
            if w.feedback_type in ("thumbs_up", "thumbs_down") and w.reason_text
        )
        assert summary.thumbs_up_items == py_up
        assert summary.thumbs_down_items == py_down
        assert summary.items_with_reason == py_reason

        # Check CTE #4: export_eval_dataset winners match Python winners
        dataset = await export_eval_dataset(s, feed_id=fid, limit=100)
        ds_by_id = {c.item_id: c for c in dataset.cases}
        for i in range(len(explicit_pairs)):
            iid = item_ids[i]
            assert ds_by_id[iid].reason_text == expected_by_item[iid].reason_text
