"""Online Interest Profile endpoints: GET / PUT /api/v1/interest-profile (1d §7.3, W-08)."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session
from smartrss.api.schemas import InterestProfileResponse, InterestProfileUpdateRequest
from smartrss.db.models import Device, InterestProfile
from smartrss.db.sync_log import INTEREST_PROFILE_ENTITY_ID, SyncEvent, execute_synced, sync_log
from smartrss.jobs.locks import LOCK_INTEREST_PROFILE, advisory_xact_lock
from smartrss.llm.prompts import INTEREST_PROFILE_BUDGET_TOKENS, estimate_tokens

router = APIRouter(prefix="/api/v1/interest-profile", tags=["interest-profile"])


def _to_response(row: InterestProfile) -> InterestProfileResponse:
    return InterestProfileResponse(
        version=row.version,
        profile_markdown=row.profile_markdown,
        estimated_tokens=estimate_tokens(row.profile_markdown),
        budget_tokens=INTEREST_PROFILE_BUDGET_TOKENS,
        created_at=row.created_at,
    )


@router.get("", response_model=InterestProfileResponse)
async def get_interest_profile(
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> InterestProfileResponse:
    row = (
        await session.execute(sa.select(InterestProfile).where(InterestProfile.is_active.is_(True)))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active interest profile not found",
        )
    return _to_response(row)


@router.put("", response_model=InterestProfileResponse)
async def update_interest_profile(
    body: InterestProfileUpdateRequest,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> InterestProfileResponse:
    # H-07: Serialize concurrent writers so READ COMMITTED losers see the new active row
    # (returning 409 instead of 404).
    await advisory_xact_lock(session, LOCK_INTEREST_PROFILE)
    active = (
        await session.execute(
            sa.select(InterestProfile).where(InterestProfile.is_active.is_(True)).with_for_update()
        )
    ).scalar_one_or_none()
    if active is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active interest profile not found",
        )

    if body.expected_version != active.version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "Version conflict",
                "current_version": active.version,
                "profile_markdown": active.profile_markdown,
            },
        )

    await execute_synced(
        session,
        sa.update(InterestProfile).where(InterestProfile.id == active.id).values(is_active=False),
        lambda _res: [SyncEvent("interest_profile", INTEREST_PROFILE_ENTITY_ID, "upsert")],
    )
    new_row = InterestProfile(
        id=uuid.uuid4(),
        version=active.version + 1,
        profile_markdown=body.profile_markdown,
        is_active=True,
    )
    session.add(new_row)
    await session.flush()
    await sync_log.record(
        session,
        [SyncEvent("interest_profile", INTEREST_PROFILE_ENTITY_ID, "upsert")],
    )
    await session.commit()
    await session.refresh(new_row)
    return _to_response(new_row)
