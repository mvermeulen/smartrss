"""Online Prompt Config endpoints: GET/PUT/versions/reset-default /api/v1/prompts (1d §7.3)."""

from __future__ import annotations

import uuid
from typing import Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session
from smartrss.api.schemas import (
    PromptConfigResponse,
    PromptConfigUpdateRequest,
    PromptConfigUpdateResponse,
    PromptVersionResponse,
)
from smartrss.db.models import Device, PromptConfig
from smartrss.jobs.locks import LOCK_PROMPT_SEED, advisory_xact_lock
from smartrss.llm.prompts import (
    SYSTEM_PROMPT_MAX_TOKENS,
    USER_TEMPLATE_GUIDANCE_TOKENS,
    PromptValidationError,
    estimate_tokens,
    validate_prompt_template,
)

router = APIRouter(prefix="/api/v1/prompts", tags=["prompts"])

PromptName = Literal["enrichment_system", "enrichment_user"]
VALID_PROMPT_NAMES: tuple[str, ...] = ("enrichment_system", "enrichment_user")


def _budget_for_prompt(name: str) -> int:
    return (
        SYSTEM_PROMPT_MAX_TOKENS if name == "enrichment_system" else USER_TEMPLATE_GUIDANCE_TOKENS
    )


async def _build_prompt_response(
    session: AsyncSession,
    active: PromptConfig,
) -> PromptConfigResponse:
    latest_default = (
        await session.execute(
            sa.select(PromptConfig)
            .where(PromptConfig.name == active.name, PromptConfig.origin == "default")
            .order_by(PromptConfig.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    has_newer_default = (
        latest_default is not None
        and active.origin == "user"
        and latest_default.version > active.version
    )
    return PromptConfigResponse(
        id=active.id,
        name=active.name,
        version=active.version,
        origin=active.origin,
        default_revision=active.default_revision,
        template_text=active.template_text,
        model_override=active.model_override,
        notes=active.notes,
        created_at=active.created_at,
        estimated_tokens=estimate_tokens(active.template_text),
        budget_tokens=_budget_for_prompt(active.name),
        has_newer_default=has_newer_default,
        latest_default_version=latest_default.version if latest_default is not None else None,
        latest_default_template_text=(
            latest_default.template_text if latest_default is not None else None
        ),
    )


@router.get("", response_model=list[PromptConfigResponse])
async def list_active_prompts(
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> list[PromptConfigResponse]:
    rows = (
        (
            await session.execute(
                sa.select(PromptConfig)
                .where(PromptConfig.is_active.is_(True))
                .order_by(PromptConfig.name.asc())
            )
        )
        .scalars()
        .all()
    )
    return [await _build_prompt_response(session, row) for row in rows]


@router.get("/{name}/versions", response_model=list[PromptVersionResponse])
async def list_prompt_versions(
    name: str,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> list[PromptVersionResponse]:
    if name not in VALID_PROMPT_NAMES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prompt not found")
    rows = (
        (
            await session.execute(
                sa.select(PromptConfig)
                .where(PromptConfig.name == name)
                .order_by(PromptConfig.version.desc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )
    return [PromptVersionResponse.model_validate(r) for r in rows]


@router.put("/{name}", response_model=PromptConfigUpdateResponse)
async def update_prompt(
    name: str,
    body: PromptConfigUpdateRequest,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> PromptConfigUpdateResponse:
    if name not in VALID_PROMPT_NAMES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prompt not found")

    try:
        validate_prompt_template(name, body.template_text)
    except PromptValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    # H-07: Serialize concurrent writers & prompt seeding so READ COMMITTED losers get 409 (not 404)
    await advisory_xact_lock(session, LOCK_PROMPT_SEED)
    active = (
        await session.execute(
            sa.select(PromptConfig)
            .where(PromptConfig.name == name, PromptConfig.is_active.is_(True))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if active is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active prompt not found")

    if body.expected_version != active.version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "Prompt version conflict",
                "current_version": active.version,
                "template_text": active.template_text,
                "model_override": active.model_override,
                "notes": active.notes,
            },
        )

    max_ver = int(
        (
            await session.execute(
                sa.select(sa.func.coalesce(sa.func.max(PromptConfig.version), 0)).where(
                    PromptConfig.name == name
                )
            )
        ).scalar_one()
    )

    cleaned_override = (
        body.model_override.strip() if body.model_override and body.model_override.strip() else None
    )
    if cleaned_override is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "model_override on prompt templates has been retired; use "
                "PATCH /api/v1/llm/config (Settings -> Model) to change the active chat model."
            ),
        )
    active.is_active = False
    await session.flush()

    new_row = PromptConfig(
        id=uuid.uuid4(),
        name=name,
        version=max_ver + 1,
        origin="user",
        default_revision=None,
        template_text=body.template_text,
        model_override=None,
        is_active=True,
        notes=body.notes,
    )
    session.add(new_row)
    await session.commit()
    await session.refresh(new_row)

    resp_base = await _build_prompt_response(session, new_row)
    return PromptConfigUpdateResponse(**resp_base.model_dump(), warnings=[])


@router.post("/{name}/reset-default", response_model=PromptConfigResponse)
async def reset_prompt_to_default(
    name: str,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> PromptConfigResponse:
    if name not in VALID_PROMPT_NAMES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prompt not found")

    # H-07: Serialize concurrent writers & prompt seeding so READ COMMITTED losers get 409 (not 404)
    await advisory_xact_lock(session, LOCK_PROMPT_SEED)
    active = (
        await session.execute(
            sa.select(PromptConfig)
            .where(PromptConfig.name == name, PromptConfig.is_active.is_(True))
            .with_for_update()
        )
    ).scalar_one_or_none()

    latest_default = (
        await session.execute(
            sa.select(PromptConfig)
            .where(PromptConfig.name == name, PromptConfig.origin == "default")
            .order_by(PromptConfig.version.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if latest_default is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Default prompt revision not found",
        )

    if active is None or active.id != latest_default.id:
        if active is not None:
            active.is_active = False
            await session.flush()
        latest_default.is_active = True
        await session.commit()
        await session.refresh(latest_default)

    return await _build_prompt_response(session, latest_default)
