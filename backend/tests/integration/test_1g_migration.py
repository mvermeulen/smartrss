"""Real-PG integration tests for Milestone 1g Slice 1 migration, constraints & SyncLog guard
(1g-T01)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import make_alembic_config

from smartrss.db.models import AppSettings, Feed, FeedbackEvent, Item, ItemEnrichment, SyncChange
from smartrss.db.sync_log import MissingSyncEventError, SyncEvent, sync_log

pytestmark = pytest.mark.integration


async def _seed_feed_and_item(
    session: AsyncSession,
    *,
    suffix: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    now = datetime.now(UTC)
    fid = uuid.uuid4()
    iid = uuid.uuid4()
    session.add(Feed(id=fid, feed_url=f"https://{suffix}.example.org/rss", title=f"Feed {suffix}"))
    session.add(
        Item(
            id=iid,
            feed_id=fid,
            guid=f"guid-{suffix}",
            raw_url=f"https://{suffix}.example.org/post",
            canonical_url=f"https://{suffix}.example.org/post",
            title=f"Item {suffix}",
            fetched_at=now,
            raw_summary="Summary.",
            extraction_status="ok",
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


async def test_1g_t01_alembic_0008_upgrade_downgrade_upgrade_roundtrip(
    test_db_url: str,
    db_engine: AsyncEngine,
) -> None:
    """1g-T01: Alembic 0007 -> 0008 -> 0007 -> 0008 roundtrip + migration app_settings sync
    event."""
    scratch_db = f"smartrss_1g_{uuid.uuid4().hex[:8]}"
    base_url = test_db_url.rsplit("/", 1)[0]
    admin_url = f"{base_url}/postgres"
    scratch_url = f"{base_url}/{scratch_db}"

    admin_engine = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(sa.text(f'CREATE DATABASE "{scratch_db}"'))

        cfg = make_alembic_config(scratch_url)
        alembic_command.upgrade(cfg, "0007_milestone_1f_mini_research")

        verify_engine = sa.create_engine(scratch_url)
        try:
            with verify_engine.connect() as conn:
                seq_before = conn.execute(
                    sa.text("SELECT current_seq FROM sync_state WHERE id = 1")
                ).scalar_one()
                assert seq_before == 4

            alembic_command.upgrade(cfg, "0008_milestone_1g_feedback")

            with verify_engine.connect() as conn:
                seq_after = conn.execute(
                    sa.text("SELECT current_seq FROM sync_state WHERE id = 1")
                ).scalar_one()
                assert seq_after == 5
                last_change = conn.execute(
                    sa.text("SELECT entity_type, op FROM sync_changes WHERE seq = :seq"),
                    {"seq": seq_after},
                ).one()
                assert last_change == ("app_settings", "upsert")
                cal_row = conn.execute(
                    sa.text(
                        "SELECT calibration_enabled, calibration_max_examples "
                        "FROM app_settings WHERE id = 1"
                    )
                ).one()
                assert cal_row == (True, 6)

            # Downgrade cleanly removes 1g artifacts
            alembic_command.downgrade(cfg, "0007_milestone_1f_mini_research")
            with verify_engine.connect() as conn:
                tbl_exists = conn.execute(
                    sa.text("SELECT to_regclass('public.feedback_events')")
                ).scalar_one()
                assert tbl_exists is None

            # Re-upgrade cleanly restores 1g schema & emits app_settings sync event
            alembic_command.upgrade(cfg, "0008_milestone_1g_feedback")
            with verify_engine.connect() as conn:
                tbl_exists = conn.execute(
                    sa.text("SELECT to_regclass('public.feedback_events')")
                ).scalar_one()
                assert tbl_exists == "feedback_events"
                indexes = {
                    r[0]
                    for r in conn.execute(
                        sa.text(
                            "SELECT indexname FROM pg_indexes WHERE tablename = 'feedback_events'"
                        )
                    ).all()
                }
                assert "ix_feedback_events_target_eff" in indexes
                assert "ix_feedback_events_active_feed_instr" in indexes
                assert "ix_feedback_events_item_votes_eff" in indexes
        finally:
            verify_engine.dispose()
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


async def test_1g_t01_feedback_events_and_enrichment_check_constraints(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T01: All CHECK constraints on feedback_events, item_enrichments, app_settings, and
    SyncLog."""
    async with session_factory() as s:
        settings = await s.get(AppSettings, 1)
        assert settings is not None
        assert settings.calibration_enabled is True
        assert settings.calibration_max_examples == 6

        fid, iid = await _seed_feed_and_item(s, suffix="t01-checks")

    # 1. Negative client_seq rejected
    async with session_factory() as s:
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="item",
                target_id=iid,
                feedback_type="thumbs_up",
                client_seq=-1,
            )
        )
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # 2. Target/type mismatch rejected (item + feed_instruction)
    async with session_factory() as s:
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="item",
                target_id=iid,
                feedback_type="feed_instruction",
                reason_text="bad coupling",
            )
        )
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # 3. Legacy 'note' feedback_type rejected (GD-12)
    async with session_factory() as s:
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="item",
                target_id=iid,
                feedback_type="note",
                reason_text="not allowed",
            )
        )
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # 4. reason_text > 500 chars rejected
    async with session_factory() as s:
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="item",
                target_id=iid,
                feedback_type="thumbs_down",
                reason_text="x" * 501,
            )
        )
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # 5. feed_instruction requires non-empty trimmed reason_text
    async with session_factory() as s:
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="feed",
                target_id=fid,
                feedback_type="feed_instruction",
                reason_text="   ",
            )
        )
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # 6. clear_vote forbids reason_text
    async with session_factory() as s:
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="item",
                target_id=iid,
                feedback_type="clear_vote",
                reason_text="should fail",
            )
        )
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # 7. SyncLogWriter guard requires parent item/feed upsert for synced feedback types
    async with session_factory() as s:
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="item",
                target_id=iid,
                feedback_type="thumbs_up",
                reason_text="Great analysis",
                client_seq=1,
            )
        )
        with pytest.raises(MissingSyncEventError):
            await s.commit()
        await s.rollback()

    # 8. Valid item vote with parent item upsert commits cleanly; audit events require no sync event
    async with session_factory() as s:
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="item",
                target_id=iid,
                feedback_type="thumbs_up",
                reason_text="Great analysis",
                client_seq=1,
            )
        )
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", iid, "upsert")])
        await s.commit()

    async with session_factory() as s:
        before_count = await s.scalar(sa.select(sa.func.count()).select_from(SyncChange))
        s.add(
            FeedbackEvent(
                id=uuid.uuid4(),
                target_type="feed",
                target_id=fid,
                feedback_type="config_fetch_pdfs_audit",
                payload={"old_value": False, "new_value": True, "source": "patch"},
            )
        )
        await s.commit()
        after_count = await s.scalar(sa.select(sa.func.count()).select_from(SyncChange))
        assert after_count == before_count

    # 9. item_enrichments calibration_example_item_ids length bound (<= 12)
    async with session_factory() as s:
        s.add(
            ItemEnrichment(
                id=uuid.uuid4(),
                item_id=iid,
                status="completed",
                calibration_example_item_ids=[str(uuid.uuid4()) for _ in range(13)],
            )
        )
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # 10. app_settings calibration_max_examples CHECK (0..12)
    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.calibration_max_examples = 13
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()
