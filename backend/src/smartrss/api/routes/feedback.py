"""Online feedback inspection and eval-readiness summary endpoints (1g §7.1)."""

from __future__ import annotations

import uuid
from typing import Literal, cast

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session
from smartrss.api.schemas import (
    FeedbackEventResponse,
    FeedbackListResponse,
    FeedbackSummaryResponse,
)
from smartrss.db.models import Device
from smartrss.feedback.service import get_feedback_summary, list_feedback_events

router = APIRouter(prefix="/api/v1/feedback", tags=["feedback"])


@router.get("", response_model=FeedbackListResponse)
async def list_feedback(
    target_type: Literal["item", "feed", "cluster"] | None = Query(default=None),
    target_id: uuid.UUID | None = Query(default=None),
    feedback_type: str | None = Query(default=None),
    include_archived: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> FeedbackListResponse:
    rows, total = await list_feedback_events(
        session,
        target_type=target_type,
        target_id=target_id,
        feedback_type=feedback_type,
        include_archived=include_archived,
        limit=limit,
        offset=offset,
    )
    return FeedbackListResponse(
        events=[
            FeedbackEventResponse(
                id=evt.id,
                target_type=cast(Literal["item", "feed", "cluster"], evt.target_type),
                target_id=evt.target_id,
                target_title=title,
                feedback_type=evt.feedback_type,
                reason_text=evt.reason_text,
                payload=dict(evt.payload or {}),
                effective_ts=evt.effective_ts,
                archived_at=evt.archived_at,
                created_at=evt.created_at,
            )
            for evt, title in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/summary", response_model=FeedbackSummaryResponse)
async def feedback_summary(
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> FeedbackSummaryResponse:
    stats = await get_feedback_summary(session)
    return FeedbackSummaryResponse(
        labeled_items_total=stats.labeled_items_total,
        thumbs_up_items=stats.thumbs_up_items,
        thumbs_down_items=stats.thumbs_down_items,
        items_with_reason=stats.items_with_reason,
        active_feed_instructions=stats.active_feed_instructions,
        archived_feed_instructions=stats.archived_feed_instructions,
        split_cluster_events=stats.split_cluster_events,
        fetch_pdfs_audit_events=stats.fetch_pdfs_audit_events,
    )
