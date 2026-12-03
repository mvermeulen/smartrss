"""Item inspection, manual re-enrichment, and mini-research endpoints (1a + 1d §7.3 + 1f §8.1)."""

from __future__ import annotations

import uuid
from typing import Literal

import sqlalchemy as sa
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session
from smartrss.api.schemas import (
    ItemFeedbackRequest,
    ItemFeedbackResponse,
    ItemListResponse,
    ItemResearchSourcesResponse,
    ItemResponse,
    ReEnrichItemResponse,
    ResearchSourceDetailDTO,
    TriggerEntryResearchResponse,
    TriggerResearchRequest,
    TriggerResearchResponse,
)
from smartrss.db.models import AppSettings, Device, Item, ItemEnrichment, ResearchSource
from smartrss.feedback.service import FeedbackNotFoundError, record_item_feedback_online
from smartrss.jobs.queue import (
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    enqueue_or_mark_rerun,
    enqueue_or_merge_research_job,
)
from smartrss.llm.schema import sanitize_error_summary
from smartrss.sync.schemas import SyncItemDTO
from smartrss.sync.service import load_sync_item_view

router = APIRouter(prefix="/api/v1/items", tags=["items"])


@router.get("", response_model=ItemListResponse)
async def list_items(
    feed_id: uuid.UUID | None = Query(default=None),
    state: str | None = Query(default=None),
    is_starred: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ItemListResponse:
    filters = []
    if feed_id is not None:
        filters.append(Item.feed_id == feed_id)
    if state is not None:
        filters.append(Item.state == state)
    if is_starred is not None:
        filters.append(Item.is_starred == is_starred)

    total = (
        await session.execute(sa.select(sa.func.count()).select_from(Item).where(*filters))
    ).scalar_one()

    rows = (
        (
            await session.execute(
                sa.select(Item)
                .where(*filters)
                .order_by(Item.fetched_at.desc(), Item.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    return ItemListResponse(
        items=[ItemResponse.model_validate(r) for r in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


@router.get("/{item_id}", response_model=ItemResponse)
async def get_item(
    item_id: uuid.UUID,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ItemResponse:
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    return ItemResponse.model_validate(item)


@router.get("/{item_id}/sync-view", response_model=SyncItemDTO)
async def get_item_sync_view(
    item_id: uuid.UUID,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> SyncItemDTO:
    """Return full hydrated SyncItemDTO for online navigation to cache-evicted items (1h §8.2)."""
    dto = await load_sync_item_view(session, item_id)
    if dto is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    return dto


@router.post("/{item_id}/re-enrich", response_model=ReEnrichItemResponse)
async def re_enrich_item(
    item_id: uuid.UUID,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ReEnrichItemResponse:
    """Queue interactive priority-10 re-enrichment or mark running job for rerun (W-02, C4)."""
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")

    job_id, after_running_job = await enqueue_or_mark_rerun(
        session,
        job_type="enrich_item",
        dedupe_key=f"item:{item_id}",
        feed_id=item.feed_id,
        item_id=item_id,
        priority=10,
        max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
        payload={"is_backfill": False},
        bump_existing=True,
    )
    await session.commit()
    return ReEnrichItemResponse(
        item_id=item_id,
        queued=(job_id is not None or after_running_job is not None),
        job_id=job_id,
        after_running_job=after_running_job,
    )


async def _fetch_research_source_details(
    session: AsyncSession,
    target_item_id: uuid.UUID,
    *,
    entry_id: str | None = None,
) -> list[ResearchSourceDetailDTO]:
    scope_cond = (
        ResearchSource.entry_id == entry_id
        if entry_id is not None
        else ResearchSource.entry_id.is_(None)
    )
    rows = (
        await session.execute(
            sa.select(
                ResearchSource.id,
                ResearchSource.source_url,
                ResearchSource.source_type,
                ResearchSource.title,
                ResearchSource.trigger_reason,
                ResearchSource.fetch_status,
                ResearchSource.page_count,
                ResearchSource.content_bytes,
                ResearchSource.truncated,
                ResearchSource.error_message,
                ResearchSource.hop_depth,
                ResearchSource.fetched_at,
                sa.func.char_length(sa.func.coalesce(ResearchSource.extracted_excerpt, "")).label(
                    "excerpt_chars"
                ),
            )
            .where(ResearchSource.item_id == target_item_id, scope_cond)
            .order_by(
                ResearchSource.hop_depth.asc(),
                ResearchSource.created_at.asc(),
                ResearchSource.id.asc(),
            )
        )
    ).all()
    return [
        ResearchSourceDetailDTO(
            id=row.id,
            source_url=row.source_url,
            source_type=row.source_type,
            title=row.title,
            trigger_reason=row.trigger_reason,
            fetch_status=row.fetch_status,
            page_count=row.page_count,
            content_bytes=row.content_bytes,
            truncated=bool(row.truncated),
            error_message=(
                sanitize_error_summary(row.error_message) if row.error_message else None
            ),
            hop_depth=int(row.hop_depth),
            fetched_at=row.fetched_at,
            excerpt_chars=int(row.excerpt_chars or 0),
        )
        for row in rows
    ]


@router.post(
    "/{item_id}/research",
    response_model=TriggerResearchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def trigger_item_research(
    item_id: uuid.UUID,
    body: TriggerResearchRequest = Body(default_factory=TriggerResearchRequest),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> TriggerResearchResponse:
    """Queue interactive priority-10 'Dig Deeper' research or merge into active job (1f §8.1)."""
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")

    app_settings = await session.get(AppSettings, 1)
    if app_settings is not None and not app_settings.research_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Mini-research is currently disabled in global settings.",
        )

    queued_id, running_id = await enqueue_or_merge_research_job(
        session,
        item_id=item_id,
        feed_id=item.feed_id,
        trigger_reason="user_request",
        force_refetch=body.force_refetch,
        include_pdfs_override=body.include_pdfs,
        is_backfill=False,
        skip_inheritance=True,
        priority=10,
    )
    await session.commit()

    resp_status: Literal["queued", "rerun_marked"] = (
        "queued" if queued_id is not None else "rerun_marked"
    )
    return TriggerResearchResponse(
        item_id=item_id,
        job_id=queued_id if queued_id is not None else running_id,
        status=resp_status,
        force_refetch=body.force_refetch,
    )


@router.post(
    "/{item_id}/entries/{entry_id}/research",
    response_model=TriggerEntryResearchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def trigger_digest_entry_research(
    item_id: uuid.UUID,
    entry_id: str,
    body: TriggerResearchRequest = Body(
        default_factory=lambda: TriggerResearchRequest(force_refetch=False, include_pdfs=True)
    ),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> TriggerEntryResearchResponse:
    """Queue interactive priority-10 per-entry 'Dig Deeper' research (FR-DIG-05, 1h §6.1)."""
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")

    app_settings = await session.get(AppSettings, 1)
    if app_settings is not None and not app_settings.research_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Mini-research is currently disabled in global settings.",
        )

    cur_enr = (
        await session.execute(
            sa.select(ItemEnrichment).where(
                ItemEnrichment.item_id == item_id,
                ItemEnrichment.is_current.is_(True),
            )
        )
    ).scalar_one_or_none()
    matched_entry = (
        next(
            (
                e
                for e in (cur_enr.digest_entries or ())
                if isinstance(e, dict) and e.get("entry_id") == entry_id
            ),
            None,
        )
        if cur_enr is not None
        else None
    )
    if matched_entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Digest entry not found on current enrichment",
        )
    raw_links = matched_entry.get("links")
    valid_links = (
        [lk for lk in raw_links if isinstance(lk, dict) and str(lk.get("url") or "").strip()]
        if isinstance(raw_links, list)
        else []
    )
    if not valid_links:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="This digest entry has no outbound links to research",
        )

    queued_id, running_id = await enqueue_or_merge_research_job(
        session,
        item_id=item_id,
        feed_id=item.feed_id,
        entry_id=entry_id,
        trigger_reason="user_request",
        force_refetch=body.force_refetch,
        include_pdfs_override=body.include_pdfs,
        is_backfill=False,
        skip_inheritance=True,
        priority=10,
    )
    await session.commit()

    resp_status: Literal["queued", "rerun_marked"] = (
        "queued" if queued_id is not None else "rerun_marked"
    )
    return TriggerEntryResearchResponse(
        item_id=item_id,
        entry_id=entry_id,
        job_id=queued_id if queued_id is not None else running_id,
        status=resp_status,
        force_refetch=body.force_refetch,
    )


@router.get("/{item_id}/research-sources", response_model=ItemResearchSourcesResponse)
async def get_item_research_sources(
    item_id: uuid.UUID,
    entry_id: str | None = Query(default=None, min_length=1, max_length=64),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ItemResearchSourcesResponse:
    """Return slim research-source details (item-level or scoped to ?entry_id=; HD-01)."""
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")

    own_sources = await _fetch_research_source_details(session, item_id, entry_id=entry_id)
    if entry_id is not None or own_sources:
        return ItemResearchSourcesResponse(
            item_id=item_id,
            inherited_from_item_id=None,
            sources=own_sources,
        )

    enr = (
        await session.execute(
            sa.select(ItemEnrichment).where(
                ItemEnrichment.item_id == item_id,
                ItemEnrichment.is_current.is_(True),
            )
        )
    ).scalar_one_or_none()
    if enr is not None and enr.status == "inherited" and enr.inherited_from_item_id is not None:
        inherited_sources = await _fetch_research_source_details(
            session, enr.inherited_from_item_id
        )
        return ItemResearchSourcesResponse(
            item_id=item_id,
            inherited_from_item_id=enr.inherited_from_item_id,
            sources=inherited_sources,
        )

    return ItemResearchSourcesResponse(
        item_id=item_id,
        inherited_from_item_id=None,
        sources=[],
    )


@router.post("/{item_id}/feedback", response_model=ItemFeedbackResponse)
async def post_item_feedback(
    item_id: uuid.UUID,
    body: ItemFeedbackRequest,
    device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ItemFeedbackResponse:
    """Online convenience endpoint for explicit item votes with C7 monotonic timestamps (1g
    §7.1)."""
    try:
        event_id, winning_fb = await record_item_feedback_online(
            session,
            item_id=item_id,
            feedback_type=body.feedback_type,
            reason_text=body.reason_text,
            device_id=device.id,
        )
    except FeedbackNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    await session.commit()
    return ItemFeedbackResponse(
        item_id=item_id,
        user_feedback=winning_fb,
        event_id=event_id,
    )
