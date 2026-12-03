"""Shared transactional service for explicit feedback, feed notes, promotion & eval export (1g)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.db.models import (
    AppSettings,
    Feed,
    FeedbackEvent,
    Item,
    ItemEnrichment,
    ResearchSource,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.domain.evaluation import (
    MAX_EVAL_EXTRACTED_CHARS,
    MAX_EVAL_RAW_SUMMARY_CHARS,
    EvalBaselineSnapshot,
    EvalCase,
    EvalDataset,
    EvalResearchSource,
)
from smartrss.domain.feedback import (
    CALIBRATION_GLOBAL_POOL_LIMIT,
    CALIBRATION_SAME_FEED_POOL_LIMIT,
    MAX_ACTIVE_FEED_INSTRUCTIONS,
    NIL_DEVICE_UUID,
    CalibrationCandidate,
    sanitize_reason_text,
    validate_feed_instructions_budget,
)
from smartrss.domain.sync_merge import compute_online_lww_timestamp
from smartrss.llm.prompts import compute_feed_instructions_hash
from smartrss.sync.schemas import ActiveFeedInstructionDTO, UserFeedbackDTO

HYDRATION_CHUNK_SIZE = 500


class FeedbackNotFoundError(LookupError):
    """Raised when a target item, feed, or instruction does not exist."""


class FeedbackValidationError(ValueError):
    """Raised when feedback input violates business rules (e.g. 20-note cap, invalid IDs)."""


class FeedConfigVersionConflictError(Exception):
    """Raised on optimistic-concurrency mismatch during feed instruction promotion (409)."""

    def __init__(
        self,
        *,
        current_config_version: int,
        current_curation_instructions: str,
        active_feed_instructions: list[ActiveFeedInstructionDTO],
    ) -> None:
        super().__init__("curation_instructions version conflict")
        self.current_config_version = current_config_version
        self.current_curation_instructions = current_curation_instructions
        self.active_feed_instructions = active_feed_instructions


@dataclass(frozen=True, slots=True)
class WinningVoteRow:
    """Resolved two-stage winning vote row for a single item (may be clear_vote)."""

    id: uuid.UUID
    item_id: uuid.UUID
    feedback_type: Literal["thumbs_up", "thumbs_down", "clear_vote"]
    reason_text: str | None
    payload: dict[str, Any]
    effective_ts: datetime
    created_at: datetime


@dataclass(frozen=True, slots=True)
class FeedbackSummaryStats:
    labeled_items_total: int
    thumbs_up_items: int
    thumbs_down_items: int
    items_with_reason: int
    active_feed_instructions: int
    archived_feed_instructions: int
    split_cluster_events: int
    fetch_pdfs_audit_events: int


@dataclass(frozen=True, slots=True)
class PromoteInstructionsResult:
    feed: Feed
    active_feed_instructions: list[ActiveFeedInstructionDTO]
    promoted_count: int
    re_enrich_enqueued_count: int
    re_enrich_already_active_count: int


_WINNING_VOTES_FOR_ITEMS_SQL = sa.text(
    """
    WITH per_device AS (
        SELECT DISTINCT ON (target_id, COALESCE(device_id, CAST(:nil_uuid AS uuid)))
               id, target_id, device_id, client_seq, client_mutation_id,
               feedback_type, reason_text, payload, effective_ts, created_at
        FROM feedback_events
        WHERE target_type = 'item'
          AND target_id = ANY(CAST(:item_ids AS uuid[]))
          AND feedback_type IN ('thumbs_up', 'thumbs_down', 'clear_vote')
        ORDER BY
            target_id ASC,
            COALESCE(device_id, CAST(:nil_uuid AS uuid)) ASC,
            effective_ts DESC,
            client_seq DESC NULLS LAST,
            created_at DESC,
            id DESC
    )
    SELECT DISTINCT ON (target_id)
           id, target_id, feedback_type, reason_text, payload, effective_ts, created_at
    FROM per_device
    ORDER BY
        target_id ASC,
        effective_ts DESC,
        CASE feedback_type
            WHEN 'thumbs_up' THEN 3
            WHEN 'thumbs_down' THEN 2
            WHEN 'clear_vote' THEN 1
            ELSE 0
        END DESC,
        COALESCE(reason_text, '') COLLATE "C" DESC,
        client_mutation_id DESC NULLS LAST,
        id DESC
    """
)


async def load_winning_vote_event_for_item(
    session: AsyncSession,
    item_id: uuid.UUID,
) -> WinningVoteRow | None:
    """Resolve the authoritative two-stage winning vote row for one item (incl. clear_vote)."""
    rows = (
        await session.execute(
            _WINNING_VOTES_FOR_ITEMS_SQL,
            {"item_ids": [item_id], "nil_uuid": NIL_DEVICE_UUID},
        )
    ).all()
    if not rows:
        return None
    r = rows[0]
    return WinningVoteRow(
        id=r.id,
        item_id=r.target_id,
        feedback_type=r.feedback_type,
        reason_text=r.reason_text,
        payload=dict(r.payload or {}),
        effective_ts=r.effective_ts,
        created_at=r.created_at,
    )


async def load_user_feedback_for_items(
    session: AsyncSession,
    item_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, UserFeedbackDTO]:
    """Batch-hydrate current winning thumbs_up/thumbs_down votes in 500-ID chunks (GD-02, GD-13)."""
    if not item_ids:
        return {}
    unique_ids = list(dict.fromkeys(item_ids))
    result: dict[uuid.UUID, UserFeedbackDTO] = {}
    for start in range(0, len(unique_ids), HYDRATION_CHUNK_SIZE):
        chunk = unique_ids[start : start + HYDRATION_CHUNK_SIZE]
        rows = (
            await session.execute(
                _WINNING_VOTES_FOR_ITEMS_SQL,
                {"item_ids": chunk, "nil_uuid": NIL_DEVICE_UUID},
            )
        ).all()
        for r in rows:
            if r.feedback_type in ("thumbs_up", "thumbs_down"):
                result[r.target_id] = UserFeedbackDTO(
                    feedback_type=r.feedback_type,
                    reason_text=r.reason_text,
                    created_at=r.effective_ts,
                )
    return result


async def load_active_feed_instructions(
    session: AsyncSession,
    feed_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, list[ActiveFeedInstructionDTO]]:
    """Batch-hydrate active (non-archived) feed instructions in 500-ID chunks (L3)."""
    if not feed_ids:
        return {}
    unique_ids = list(dict.fromkeys(feed_ids))
    result: dict[uuid.UUID, list[ActiveFeedInstructionDTO]] = {}
    for start in range(0, len(unique_ids), HYDRATION_CHUNK_SIZE):
        chunk = unique_ids[start : start + HYDRATION_CHUNK_SIZE]
        rows = (
            await session.execute(
                sa.select(
                    FeedbackEvent.id,
                    FeedbackEvent.target_id,
                    FeedbackEvent.reason_text,
                    FeedbackEvent.created_at,
                )
                .where(
                    FeedbackEvent.target_type == "feed",
                    FeedbackEvent.target_id == sa.any_(sa.cast(chunk, sa.ARRAY(sa.UUID()))),
                    FeedbackEvent.feedback_type == "feed_instruction",
                    FeedbackEvent.archived_at.is_(None),
                )
                .order_by(FeedbackEvent.created_at.asc(), FeedbackEvent.id.asc())
            )
        ).all()
        for r in rows:
            if r.reason_text:
                result.setdefault(r.target_id, []).append(
                    ActiveFeedInstructionDTO(
                        id=r.id,
                        reason_text=r.reason_text,
                        created_at=r.created_at,
                    )
                )
    return result


async def load_active_feed_instruction_texts(
    session: AsyncSession,
    feed_id: uuid.UUID,
) -> list[str]:
    """Return active feed_instruction texts ordered created_at ASC, id ASC for one feed."""
    rows = (
        (
            await session.execute(
                sa.select(FeedbackEvent.reason_text)
                .where(
                    FeedbackEvent.target_type == "feed",
                    FeedbackEvent.target_id == feed_id,
                    FeedbackEvent.feedback_type == "feed_instruction",
                    FeedbackEvent.archived_at.is_(None),
                )
                .order_by(FeedbackEvent.created_at.asc(), FeedbackEvent.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return [r for r in rows if r]


async def build_item_feedback_snapshot_payload(
    session: AsyncSession,
    item: Item,
) -> dict[str, Any]:
    """Capture a self-contained enrichment & provenance snapshot for offline eval (1g §4.4,
    GD-07)."""
    enr = (
        await session.execute(
            sa.select(ItemEnrichment).where(
                ItemEnrichment.item_id == item.id,
                ItemEnrichment.is_current.is_(True),
            )
        )
    ).scalar_one_or_none()

    if enr is not None:
        return {
            "feed_id": str(item.feed_id),
            "enrichment_id": str(enr.id),
            "enrichment_status": enr.status,
            "relevance_tier": enr.relevance_tier,
            "depth_type": enr.depth_type,
            "prompt_config_id": str(enr.prompt_config_id) if enr.prompt_config_id else None,
            "user_prompt_config_id": (
                str(enr.user_prompt_config_id) if enr.user_prompt_config_id else None
            ),
            "interest_profile_version": enr.interest_profile_version,
            "model_name": enr.model_name,
            "feed_instructions_hash": enr.feed_instructions_hash,
            "calibration_examples_hash": enr.calibration_examples_hash,
            "calibration_example_item_ids": list(enr.calibration_example_item_ids or []),
            "had_research_context": bool(enr.research_context and enr.research_context.strip()),
        }

    feed = await session.get(Feed, item.feed_id)
    active_notes = await load_active_feed_instruction_texts(session, item.feed_id)
    feed_hash = compute_feed_instructions_hash(
        feed.curation_instructions if feed is not None else "",
        active_notes,
    )
    return {
        "feed_id": str(item.feed_id),
        "enrichment_id": None,
        "enrichment_status": None,
        "relevance_tier": None,
        "depth_type": None,
        "prompt_config_id": None,
        "user_prompt_config_id": None,
        "interest_profile_version": None,
        "model_name": None,
        "feed_instructions_hash": feed_hash,
        "calibration_examples_hash": None,
        "calibration_example_item_ids": [],
        "had_research_context": False,
    }


def maybe_record_fetch_pdfs_audit(
    session: AsyncSession,
    *,
    feed_id: uuid.UUID,
    old_value: bool,
    new_value: bool,
    source: Literal["sync_push", "online_patch", "create", "reactivate"],
    effective_ts: datetime,
    server_now: datetime,
    device_id: uuid.UUID | None = None,
    client_mutation_id: uuid.UUID | None = None,
) -> FeedbackEvent | None:
    """Write exactly one config_fetch_pdfs_audit event iff fetch_pdfs transitioned (GD-09)."""
    if bool(old_value) == bool(new_value):
        return None
    evt = FeedbackEvent(
        id=uuid.uuid4(),
        client_mutation_id=client_mutation_id,
        device_id=device_id,
        client_seq=None,
        target_type="feed",
        target_id=feed_id,
        feedback_type="config_fetch_pdfs_audit",
        reason_text=None,
        payload={
            "old_value": bool(old_value),
            "new_value": bool(new_value),
            "source": source,
        },
        effective_ts=effective_ts,
        created_at=server_now,
    )
    session.add(evt)
    return evt


def record_audio_policy_audit(
    session: AsyncSession,
    *,
    feed_id: uuid.UUID,
    previous_policy: dict[str, Any] | None,
    new_policy: dict[str, Any],
    origin: Literal["create", "reactivate", "opml_import", "online_patch", "cli", "sync_push"],
    effective_ts: datetime,
    server_now: datetime,
    device_id: uuid.UUID | None = None,
    client_mutation_id: uuid.UUID | None = None,
    always_record: bool = False,
) -> FeedbackEvent | None:
    """Write exactly one config_audio_policy_audit event in the same tx (FR-AUD-02, 1i-D10).

    When `always_record=True` (create / reactivate / opml_import), always inserts an audit row
    recording the initial or reactivated policy. For updates, records iff the normalized policy
    actually changed.
    """
    if not always_record and previous_policy is not None and previous_policy == new_policy:
        return None
    evt = FeedbackEvent(
        id=uuid.uuid4(),
        client_mutation_id=client_mutation_id,
        device_id=device_id,
        client_seq=None,
        target_type="feed",
        target_id=feed_id,
        feedback_type="config_audio_policy_audit",
        reason_text=None,
        payload={
            "previous": dict(previous_policy) if previous_policy is not None else None,
            "current": dict(new_policy),
            "origin": origin,
        },
        effective_ts=effective_ts,
        created_at=server_now,
    )
    session.add(evt)
    return evt


def _parse_snapshot_tier(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        val = int(raw)
    except (ValueError, TypeError):
        return None
    return val if 1 <= val <= 5 else None


_CALIBRATION_POOL_SQL = sa.text(
    """
    WITH per_device AS (
        SELECT DISTINCT ON (fe.target_id, COALESCE(fe.device_id, CAST(:nil_uuid AS uuid)))
               fe.id, fe.target_id, fe.device_id, fe.client_seq, fe.client_mutation_id,
               fe.feedback_type, fe.reason_text, fe.payload, fe.effective_ts, fe.created_at
        FROM feedback_events fe
        JOIN items i ON i.id = fe.target_id
        WHERE fe.target_type = 'item'
          AND fe.feedback_type IN ('thumbs_up', 'thumbs_down', 'clear_vote')
          AND fe.target_id <> CAST(:target_item_id AS uuid)
          AND (
              (:same_feed = true AND i.feed_id = CAST(:target_feed_id AS uuid))
              OR (:same_feed = false AND i.feed_id <> CAST(:target_feed_id AS uuid))
          )
          AND (CAST(:as_of AS timestamptz) IS NULL OR fe.effective_ts < CAST(:as_of AS timestamptz))
          AND NOT (fe.target_id = ANY(CAST(:exclude_ids AS uuid[])))
        ORDER BY
            fe.target_id ASC,
            COALESCE(fe.device_id, CAST(:nil_uuid AS uuid)) ASC,
            fe.effective_ts DESC,
            fe.client_seq DESC NULLS LAST,
            fe.created_at DESC,
            fe.id DESC
    ),
    winners AS (
        SELECT DISTINCT ON (target_id)
               id, target_id, feedback_type, reason_text, payload, effective_ts
        FROM per_device
        ORDER BY
            target_id ASC,
            effective_ts DESC,
            CASE feedback_type
                WHEN 'thumbs_up' THEN 3
                WHEN 'thumbs_down' THEN 2
                WHEN 'clear_vote' THEN 1
                ELSE 0
            END DESC,
            COALESCE(reason_text, '') COLLATE "C" DESC,
            client_mutation_id DESC NULLS LAST,
            id DESC
    )
    SELECT w.target_id AS item_id,
           i.feed_id,
           f.title AS feed_title,
           i.title AS item_title,
           i.canonical_url,
           i.cluster_id,
           w.feedback_type,
           w.reason_text,
           w.payload->>'relevance_tier' AS snapshot_tier_raw,
           w.effective_ts
    FROM winners w
    JOIN items i ON i.id = w.target_id
    JOIN feeds f ON f.id = i.feed_id
    WHERE w.feedback_type IN ('thumbs_up', 'thumbs_down')
    ORDER BY w.effective_ts DESC, w.target_id ASC
    LIMIT :pool_limit
    """
)


async def load_calibration_candidates(
    session: AsyncSession,
    *,
    target_item_id: uuid.UUID,
    target_feed_id: uuid.UUID,
    exclude_item_ids: Sequence[uuid.UUID] = (),
    as_of: datetime | None = None,
) -> list[CalibrationCandidate]:
    """Load bounded same-feed (<= 50) and global (<= 150) voted candidates via two-stage CTEs."""
    excl = list(dict.fromkeys(exclude_item_ids))
    candidates: list[CalibrationCandidate] = []
    for same_feed, pool_limit in (
        (True, CALIBRATION_SAME_FEED_POOL_LIMIT),
        (False, CALIBRATION_GLOBAL_POOL_LIMIT),
    ):
        rows = (
            await session.execute(
                _CALIBRATION_POOL_SQL,
                {
                    "nil_uuid": NIL_DEVICE_UUID,
                    "target_item_id": target_item_id,
                    "target_feed_id": target_feed_id,
                    "same_feed": same_feed,
                    "as_of": as_of,
                    "exclude_ids": excl,
                    "pool_limit": pool_limit,
                },
            )
        ).all()
        for r in rows:
            candidates.append(
                CalibrationCandidate(
                    item_id=r.item_id,
                    feed_id=r.feed_id,
                    feed_title=r.feed_title,
                    item_title=r.item_title,
                    feedback_type=r.feedback_type,
                    reason_text=r.reason_text,
                    snapshot_tier=_parse_snapshot_tier(r.snapshot_tier_raw),
                    effective_ts=r.effective_ts,
                    canonical_url=r.canonical_url,
                    cluster_id=r.cluster_id,
                )
            )
    return candidates


async def record_item_feedback_online(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    feedback_type: Literal["thumbs_up", "thumbs_down", "clear_vote"],
    reason_text: str | None,
    device_id: uuid.UUID | None,
) -> tuple[uuid.UUID, UserFeedbackDTO | None]:
    """Online item vote endpoint helper with C7 monotonic timestamp. Caller owns commit."""
    item = (
        await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
    ).scalar_one_or_none()
    if item is None:
        raise FeedbackNotFoundError("Item not found")

    cleaned = None if feedback_type == "clear_vote" else sanitize_reason_text(reason_text)
    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

    max_existing_ts = (
        await session.execute(
            sa.select(sa.func.max(FeedbackEvent.effective_ts)).where(
                FeedbackEvent.target_type == "item",
                FeedbackEvent.target_id == item_id,
                FeedbackEvent.feedback_type.in_(("thumbs_up", "thumbs_down", "clear_vote")),
            )
        )
    ).scalar_one_or_none()
    eff_ts = compute_online_lww_timestamp(db_now, max_existing_ts)

    snapshot_payload = await build_item_feedback_snapshot_payload(session, item)
    event_id = uuid.uuid4()
    session.add(
        FeedbackEvent(
            id=event_id,
            client_mutation_id=None,
            device_id=device_id,
            client_seq=None,
            target_type="item",
            target_id=item_id,
            feedback_type=feedback_type,
            reason_text=cleaned,
            payload=snapshot_payload,
            effective_ts=eff_ts,
            created_at=db_now,
        )
    )
    await session.flush()
    await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])

    winner = await load_winning_vote_event_for_item(session, item_id)
    if winner is None or winner.feedback_type == "clear_vote":
        return event_id, None
    return (
        event_id,
        UserFeedbackDTO(
            feedback_type=winner.feedback_type,
            reason_text=winner.reason_text,
            created_at=winner.effective_ts,
        ),
    )


async def add_feed_instruction_online(
    session: AsyncSession,
    *,
    feed_id: uuid.UUID,
    reason_text: str,
    device_id: uuid.UUID | None,
) -> FeedbackEvent:
    """Add an active feed_instruction note enforcing 20-note cap & 450-token budget (GD-01)."""
    feed = (
        await session.execute(sa.select(Feed).where(Feed.id == feed_id).with_for_update())
    ).scalar_one_or_none()
    if feed is None:
        raise FeedbackNotFoundError("Feed not found")

    cleaned = sanitize_reason_text(reason_text, required=True)
    assert cleaned is not None

    active_texts = await load_active_feed_instruction_texts(session, feed_id)
    if len(active_texts) >= MAX_ACTIVE_FEED_INSTRUCTIONS:
        raise FeedbackValidationError(
            f"Feed already has the maximum of {MAX_ACTIVE_FEED_INSTRUCTIONS} active instructions"
        )
    validate_feed_instructions_budget(feed.curation_instructions, [*active_texts, cleaned])

    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    evt = FeedbackEvent(
        id=uuid.uuid4(),
        client_mutation_id=None,
        device_id=device_id,
        client_seq=None,
        target_type="feed",
        target_id=feed_id,
        feedback_type="feed_instruction",
        reason_text=cleaned,
        payload={"feed_config_version": feed.config_version},
        effective_ts=db_now,
        created_at=db_now,
    )
    session.add(evt)
    await session.flush()
    await sync_log.record(session, [SyncEvent("feed", feed_id, "upsert")])
    return evt


async def archive_feed_instruction_online(
    session: AsyncSession,
    *,
    feed_id: uuid.UUID,
    instruction_id: uuid.UUID,
) -> tuple[FeedbackEvent, bool]:
    """Soft-archive a feed_instruction note idempotently. Caller owns commit."""
    feed = (
        await session.execute(sa.select(Feed).where(Feed.id == feed_id).with_for_update())
    ).scalar_one_or_none()
    if feed is None:
        raise FeedbackNotFoundError("Feed not found")

    evt = (
        await session.execute(
            sa.select(FeedbackEvent)
            .where(
                FeedbackEvent.id == instruction_id,
                FeedbackEvent.target_type == "feed",
                FeedbackEvent.target_id == feed_id,
                FeedbackEvent.feedback_type == "feed_instruction",
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if evt is None:
        raise FeedbackNotFoundError("Feed instruction not found")

    if evt.archived_at is not None:
        return evt, False

    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    evt.archived_at = db_now
    await session.flush()
    await sync_log.record(session, [SyncEvent("feed", feed_id, "upsert")])
    return evt, True


async def enqueue_feed_re_enrich_unread(
    session: AsyncSession,
    *,
    feed: Feed,
    limit: int = 50,
) -> tuple[int, int]:
    """Shared helper to enqueue backfill enrichment for up to `limit` newest unread items (Z-04)."""
    items = list(
        (
            await session.execute(
                sa.select(Item)
                .where(Item.feed_id == feed.id, Item.state == "unread")
                .order_by(Item.fetched_at.desc(), Item.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )

    from smartrss.domain.research import ExtractedLink, extract_links_from_summary_html
    from smartrss.worker.stages.mini_research import chain_research_or_enrich

    app_settings = await session.get(AppSettings, 1)
    feed_rp = feed.research_policy or {}
    need_heuristic_summary_parse = (
        bool(items)
        and feed.status == "active"
        and (bool(app_settings.research_enabled) if app_settings is not None else True)
        and (
            bool(app_settings.research_auto_heuristic_enabled)
            if app_settings is not None
            else False
        )
        and not (bool(feed_rp.get("enabled", False)) or bool(feed_rp.get("fetch_pdfs", False)))
    )
    summary_links_by_item: dict[uuid.UUID, list[ExtractedLink]] = {}
    if need_heuristic_summary_parse:
        parse_inputs = [(it.id, it.raw_summary, it.raw_url) for it in items]

        def _parse_batch() -> dict[uuid.UUID, list[ExtractedLink]]:
            return {
                iid: extract_links_from_summary_html(raw_sum, base_url=raw_url)
                for iid, raw_sum, raw_url in parse_inputs
            }

        summary_links_by_item = await asyncio.to_thread(_parse_batch)

    enqueued_count = 0
    already_active_count = 0
    for item_row in items:
        _jtype, job_id = await chain_research_or_enrich(
            session,
            item=item_row,
            feed=feed,
            settings=app_settings,
            priority=90,
            is_backfill=True,
            force_enrich=False,
            bump_existing=False,
            summary_links=(
                summary_links_by_item.get(item_row.id) if need_heuristic_summary_parse else None
            ),
        )
        if job_id is not None:
            enqueued_count += 1
        else:
            already_active_count += 1

    return enqueued_count, already_active_count


async def promote_feed_instructions(
    session: AsyncSession,
    *,
    feed_id: uuid.UUID,
    expected_config_version: int,
    instruction_ids: Sequence[uuid.UUID],
    curation_instructions: str,
    re_enrich_unread: bool = False,
    re_enrich_limit: int = 50,
) -> PromoteInstructionsResult:
    """Atomically promote active feed notes into standing curation_instructions (Q-5, GD-01, GD-03).

    Enforces strict lock hierarchy: feeds -> feedback_events -> jobs -> sync_state.
    Caller owns commit.
    """
    # 1. Lock Feed FOR UPDATE
    feed = (
        await session.execute(sa.select(Feed).where(Feed.id == feed_id).with_for_update())
    ).scalar_one_or_none()
    if feed is None:
        raise FeedbackNotFoundError("Feed not found")

    # 2. Lock active feedback_events FOR UPDATE in deterministic id ASC order
    active_rows = list(
        (
            await session.execute(
                sa.select(FeedbackEvent)
                .where(
                    FeedbackEvent.target_type == "feed",
                    FeedbackEvent.target_id == feed_id,
                    FeedbackEvent.feedback_type == "feed_instruction",
                    FeedbackEvent.archived_at.is_(None),
                )
                .order_by(FeedbackEvent.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    active_ordered = sorted(active_rows, key=lambda r: (r.created_at, str(r.id)))
    active_dtos = [
        ActiveFeedInstructionDTO(id=r.id, reason_text=r.reason_text or "", created_at=r.created_at)
        for r in active_ordered
        if r.reason_text
    ]

    # 3. Optimistic config_version check -> 409 Conflict
    if expected_config_version != feed.config_version:
        raise FeedConfigVersionConflictError(
            current_config_version=feed.config_version,
            current_curation_instructions=feed.curation_instructions,
            active_feed_instructions=active_dtos,
        )

    # 4. Validate instruction_ids non-empty & all belong to active set
    unique_promote_ids = list(dict.fromkeys(instruction_ids))
    if not unique_promote_ids or len(unique_promote_ids) > MAX_ACTIVE_FEED_INSTRUCTIONS:
        raise FeedbackValidationError(
            f"instruction_ids must contain between 1 and {MAX_ACTIVE_FEED_INSTRUCTIONS} IDs"
        )
    active_by_id = {r.id: r for r in active_rows}
    missing_or_inactive = [iid for iid in unique_promote_ids if iid not in active_by_id]
    if missing_or_inactive:
        raise FeedbackValidationError(
            "One or more instruction_ids are missing, already archived, or belong to another feed"
        )

    # 5. Enforce 450-token write-time budget over new standing text + unpromoted active notes
    # (GD-01)
    promote_set = set(unique_promote_ids)
    remaining_rows = [r for r in active_ordered if r.id not in promote_set]
    remaining_texts = [r.reason_text for r in remaining_rows if r.reason_text]
    validate_feed_instructions_budget(curation_instructions, remaining_texts)

    # 6. Apply standing text update + soft-archive promoted notes with version provenance
    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    feed.curation_instructions = curation_instructions
    feed.config_version += 1
    feed.updated_at = db_now

    for iid in unique_promote_ids:
        row = active_by_id[iid]
        row.archived_at = db_now
        updated_payload = dict(row.payload or {})
        updated_payload["promoted_to_config_version"] = feed.config_version
        row.payload = updated_payload

    await session.flush()

    # 7. Optionally enqueue backfill re-enrichment (jobs lock AFTER feedback_events, BEFORE
    # sync_state)
    enq_count = 0
    active_count = 0
    if re_enrich_unread:
        enq_count, active_count = await enqueue_feed_re_enrich_unread(
            session, feed=feed, limit=re_enrich_limit
        )

    await sync_log.record(session, [SyncEvent("feed", feed.id, "upsert")])

    remaining_dtos = [
        ActiveFeedInstructionDTO(id=r.id, reason_text=r.reason_text or "", created_at=r.created_at)
        for r in remaining_rows
        if r.reason_text
    ]
    return PromoteInstructionsResult(
        feed=feed,
        active_feed_instructions=remaining_dtos,
        promoted_count=len(unique_promote_ids),
        re_enrich_enqueued_count=enq_count,
        re_enrich_already_active_count=active_count,
    )


_FEEDBACK_SUMMARY_VOTES_SQL = sa.text(
    """
    WITH per_device AS (
        SELECT DISTINCT ON (target_id, COALESCE(device_id, CAST(:nil_uuid AS uuid)))
               id, target_id, device_id, client_seq, client_mutation_id,
               feedback_type, reason_text, effective_ts, created_at
        FROM feedback_events
        WHERE target_type = 'item'
          AND feedback_type IN ('thumbs_up', 'thumbs_down', 'clear_vote')
        ORDER BY
            target_id ASC,
            COALESCE(device_id, CAST(:nil_uuid AS uuid)) ASC,
            effective_ts DESC,
            client_seq DESC NULLS LAST,
            created_at DESC,
            id DESC
    ),
    winners AS (
        SELECT DISTINCT ON (target_id)
               target_id, feedback_type, reason_text
        FROM per_device
        ORDER BY
            target_id ASC,
            effective_ts DESC,
            CASE feedback_type
                WHEN 'thumbs_up' THEN 3
                WHEN 'thumbs_down' THEN 2
                WHEN 'clear_vote' THEN 1
                ELSE 0
            END DESC,
            COALESCE(reason_text, '') COLLATE "C" DESC,
            client_mutation_id DESC NULLS LAST,
            id DESC
    )
    SELECT
        COUNT(*) FILTER (WHERE feedback_type = 'thumbs_up') AS thumbs_up_items,
        COUNT(*) FILTER (WHERE feedback_type = 'thumbs_down') AS thumbs_down_items,
        COUNT(*) FILTER (
            WHERE feedback_type IN ('thumbs_up', 'thumbs_down')
              AND reason_text IS NOT NULL
              AND char_length(btrim(reason_text)) > 0
        ) AS items_with_reason
    FROM winners
    """
)


async def get_feedback_summary(session: AsyncSession) -> FeedbackSummaryStats:
    """Compute eval-readiness & feedback counts across winning item votes & feed notes."""
    vote_row = (
        await session.execute(_FEEDBACK_SUMMARY_VOTES_SQL, {"nil_uuid": NIL_DEVICE_UUID})
    ).one()
    thumbs_up = int(vote_row.thumbs_up_items or 0)
    thumbs_down = int(vote_row.thumbs_down_items or 0)
    with_reason = int(vote_row.items_with_reason or 0)

    other_row = (
        await session.execute(
            sa.text(
                """
                SELECT
                    COUNT(*) FILTER (
                        WHERE feedback_type = 'feed_instruction' AND archived_at IS NULL
                    ) AS active_notes,
                    COUNT(*) FILTER (
                        WHERE feedback_type = 'feed_instruction' AND archived_at IS NOT NULL
                    ) AS archived_notes,
                    COUNT(*) FILTER (WHERE feedback_type = 'split_cluster') AS split_events,
                    COUNT(*) FILTER (
                        WHERE feedback_type = 'config_fetch_pdfs_audit'
                    ) AS fetch_pdfs_audits
                FROM feedback_events
                """
            )
        )
    ).one()

    return FeedbackSummaryStats(
        labeled_items_total=thumbs_up + thumbs_down,
        thumbs_up_items=thumbs_up,
        thumbs_down_items=thumbs_down,
        items_with_reason=with_reason,
        active_feed_instructions=int(other_row.active_notes or 0),
        archived_feed_instructions=int(other_row.archived_notes or 0),
        split_cluster_events=int(other_row.split_events or 0),
        fetch_pdfs_audit_events=int(other_row.fetch_pdfs_audits or 0),
    )


async def list_feedback_events(
    session: AsyncSession,
    *,
    target_type: str | None = None,
    target_id: uuid.UUID | None = None,
    feedback_type: str | None = None,
    include_archived: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[tuple[FeedbackEvent, str | None]], int]:
    """List feedback_events paginated & enriched with target title via batch lookup (L3)."""
    filters: list[Any] = []
    if target_type is not None:
        filters.append(FeedbackEvent.target_type == target_type)
    if target_id is not None:
        filters.append(FeedbackEvent.target_id == target_id)
    if feedback_type is not None:
        filters.append(FeedbackEvent.feedback_type == feedback_type)
    if not include_archived:
        filters.append(FeedbackEvent.archived_at.is_(None))

    total = int(
        (
            await session.execute(
                sa.select(sa.func.count()).select_from(FeedbackEvent).where(*filters)
            )
        ).scalar_one()
    )
    rows = list(
        (
            await session.execute(
                sa.select(FeedbackEvent)
                .where(*filters)
                .order_by(FeedbackEvent.effective_ts.desc(), FeedbackEvent.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    item_ids = list({r.target_id for r in rows if r.target_type == "item"})
    feed_ids = list({r.target_id for r in rows if r.target_type == "feed"})
    titles: dict[tuple[str, uuid.UUID], str] = {}

    if item_ids:
        for start in range(0, len(item_ids), HYDRATION_CHUNK_SIZE):
            chunk = item_ids[start : start + HYDRATION_CHUNK_SIZE]
            for iid, title in (
                await session.execute(sa.select(Item.id, Item.title).where(Item.id.in_(chunk)))
            ).all():
                titles[("item", iid)] = title

    if feed_ids:
        for start in range(0, len(feed_ids), HYDRATION_CHUNK_SIZE):
            chunk = feed_ids[start : start + HYDRATION_CHUNK_SIZE]
            for fid, title in (
                await session.execute(sa.select(Feed.id, Feed.title).where(Feed.id.in_(chunk)))
            ).all():
                titles[("feed", fid)] = title

    enriched = [(r, titles.get((r.target_type, r.target_id))) for r in rows]
    return enriched, total


_EXPORT_EVAL_WINNERS_SQL = sa.text(
    """
    WITH per_device AS (
        SELECT DISTINCT ON (fe.target_id, COALESCE(fe.device_id, CAST(:nil_uuid AS uuid)))
               fe.id, fe.target_id, fe.device_id, fe.client_seq, fe.client_mutation_id,
               fe.feedback_type, fe.reason_text, fe.payload, fe.effective_ts, fe.created_at
        FROM feedback_events fe
        JOIN items i ON i.id = fe.target_id
        WHERE fe.target_type = 'item'
          AND fe.feedback_type IN ('thumbs_up', 'thumbs_down', 'clear_vote')
          AND (CAST(:feed_id AS uuid) IS NULL OR i.feed_id = CAST(:feed_id AS uuid))
        ORDER BY
            fe.target_id ASC,
            COALESCE(fe.device_id, CAST(:nil_uuid AS uuid)) ASC,
            fe.effective_ts DESC,
            fe.client_seq DESC NULLS LAST,
            fe.created_at DESC,
            fe.id DESC
    ),
    winners AS (
        SELECT DISTINCT ON (target_id)
               id, target_id, feedback_type, reason_text, payload, effective_ts
        FROM per_device
        ORDER BY
            target_id ASC,
            effective_ts DESC,
            CASE feedback_type
                WHEN 'thumbs_up' THEN 3
                WHEN 'thumbs_down' THEN 2
                WHEN 'clear_vote' THEN 1
                ELSE 0
            END DESC,
            COALESCE(reason_text, '') COLLATE "C" DESC,
            client_mutation_id DESC NULLS LAST,
            id DESC
    )
    SELECT w.target_id AS item_id,
           w.feedback_type,
           w.reason_text,
           w.payload,
           w.effective_ts,
           i.feed_id,
           f.title AS feed_title,
           f.curation_instructions AS feed_curation_instructions,
           i.title,
           i.author,
           i.raw_url,
           i.canonical_url,
           i.cluster_id,
           i.published_at,
           i.extraction_status,
           left(i.extracted_text, :max_extracted) AS extracted_text,
           left(i.raw_summary, :max_raw_summary) AS raw_summary
    FROM winners w
    JOIN items i ON i.id = w.target_id
    JOIN feeds f ON f.id = i.feed_id
    WHERE w.feedback_type IN ('thumbs_up', 'thumbs_down')
      AND (CAST(:since AS timestamptz) IS NULL OR w.effective_ts >= CAST(:since AS timestamptz))
    ORDER BY w.effective_ts DESC, w.target_id ASC
    LIMIT :limit
    """
)


def _baseline_from_payload(payload: dict[str, Any]) -> EvalBaselineSnapshot:
    def _opt_uuid(val: Any) -> uuid.UUID | None:
        if not val:
            return None
        try:
            return uuid.UUID(str(val))
        except (ValueError, TypeError):
            return None

    raw_ids = payload.get("calibration_example_item_ids")
    cal_ids = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else []
    return EvalBaselineSnapshot(
        enrichment_id=_opt_uuid(payload.get("enrichment_id")),
        enrichment_status=payload.get("enrichment_status"),
        relevance_tier=_parse_snapshot_tier(payload.get("relevance_tier")),
        depth_type=payload.get("depth_type"),
        prompt_config_id=_opt_uuid(payload.get("prompt_config_id")),
        user_prompt_config_id=_opt_uuid(payload.get("user_prompt_config_id")),
        interest_profile_version=payload.get("interest_profile_version"),
        model_name=payload.get("model_name"),
        feed_instructions_hash=payload.get("feed_instructions_hash"),
        calibration_examples_hash=payload.get("calibration_examples_hash"),
        calibration_example_item_ids=cal_ids,
        had_research_context=bool(payload.get("had_research_context", False)),
    )


async def export_eval_dataset(
    session: AsyncSession,
    *,
    feed_id: uuid.UUID | None = None,
    since: datetime | None = None,
    limit: int = 200,
) -> EvalDataset:
    """Export distinct winning-vote labeled items into a portable EvalDataset (1g §6.1, GD-05)."""
    now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    rows = (
        await session.execute(
            _EXPORT_EVAL_WINNERS_SQL,
            {
                "nil_uuid": NIL_DEVICE_UUID,
                "feed_id": feed_id,
                "since": since,
                "limit": limit,
                "max_extracted": MAX_EVAL_EXTRACTED_CHARS,
                "max_raw_summary": MAX_EVAL_RAW_SUMMARY_CHARS,
            },
        )
    ).all()

    item_ids = [r.item_id for r in rows]
    feed_ids = list({r.feed_id for r in rows})
    active_notes_map = await load_active_feed_instructions(session, feed_ids)

    research_by_item: dict[uuid.UUID, list[EvalResearchSource]] = {}
    if item_ids:
        for start in range(0, len(item_ids), HYDRATION_CHUNK_SIZE):
            chunk = item_ids[start : start + HYDRATION_CHUNK_SIZE]
            r_rows = (
                await session.execute(
                    sa.select(
                        ResearchSource.item_id,
                        ResearchSource.source_url,
                        ResearchSource.source_type,
                        ResearchSource.title,
                        ResearchSource.page_count,
                        ResearchSource.extracted_excerpt,
                    )
                    .where(
                        ResearchSource.item_id == sa.any_(sa.cast(chunk, sa.ARRAY(sa.UUID()))),
                        ResearchSource.entry_id.is_(None),
                        ResearchSource.fetch_status == "ok",
                        ResearchSource.extracted_excerpt.is_not(None),
                    )
                    .order_by(
                        ResearchSource.hop_depth.asc(),
                        ResearchSource.created_at.asc(),
                        ResearchSource.id.asc(),
                    )
                )
            ).all()
            for rr in r_rows:
                excerpt = (rr.extracted_excerpt or "").strip()
                if excerpt:
                    research_by_item.setdefault(rr.item_id, []).append(
                        EvalResearchSource(
                            source_url=rr.source_url,
                            source_type=rr.source_type,
                            title=rr.title,
                            page_count=rr.page_count,
                            excerpt=excerpt,
                        )
                    )

    cases: list[EvalCase] = []
    for r in rows:
        notes = [n.reason_text for n in active_notes_map.get(r.feed_id, [])]
        cases.append(
            EvalCase(
                item_id=r.item_id,
                feed_id=r.feed_id,
                feed_title=r.feed_title,
                title=r.title,
                author=r.author,
                raw_url=r.raw_url,
                canonical_url=r.canonical_url,
                cluster_id=r.cluster_id,
                published_at=r.published_at,
                extraction_status=r.extraction_status,
                extracted_text=r.extracted_text,
                raw_summary=r.raw_summary,
                research_sources=research_by_item.get(r.item_id, []),
                feed_curation_instructions=r.feed_curation_instructions or "",
                active_feed_notes=notes,
                label=r.feedback_type,
                reason_text=r.reason_text,
                feedback_effective_ts=r.effective_ts,
                baseline_snapshot=_baseline_from_payload(dict(r.payload or {})),
            )
        )

    return EvalDataset(
        schema_version="1g-eval-v1",
        exported_at=now,
        source="database",
        cases=cases,
    )
