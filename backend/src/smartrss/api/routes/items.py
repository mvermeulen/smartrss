"""Item inspection & manual re-enrichment endpoints (1a + 1d §7.3, W-02)."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session
from smartrss.api.schemas import ItemListResponse, ItemResponse, ReEnrichItemResponse
from smartrss.db.models import Device, Item
from smartrss.jobs.queue import DEFAULT_ENRICH_MAX_ATTEMPTS, enqueue_or_mark_rerun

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
