"""Feed CRUD, health, manual poll, and OPML import/export endpoints (§10.1)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import (
    get_current_device,
    get_db_session,
    get_safe_http_client,
    get_ssrf_policy,
)
from smartrss.api.schemas import (
    DiscoveredFeedCandidateDTO,
    FeedCreateRequest,
    FeedDiscoverRequest,
    FeedDiscoverResponse,
    FeedInstructionArchiveResponse,
    FeedInstructionCreateRequest,
    FeedInstructionDetailDTO,
    FeedInstructionsListResponse,
    FeedPollTriggerResponse,
    FeedResponse,
    FeedUpdateRequest,
    OpmlImportRequest,
    OpmlImportResponse,
    PromoteFeedInstructionsRequest,
    PromoteFeedInstructionsResponse,
    ReEnrichFeedRequest,
    ReEnrichFeedResponse,
    ReprocessDigestFeedRequest,
    ReprocessDigestFeedResponse,
    ResearchRecentFeedRequest,
    ResearchRecentFeedResponse,
)
from smartrss.audio.transcript_store import try_parse_and_persist_publisher_transcript
from smartrss.db.models import (
    DEFAULT_AUDIO_POLICY,
    AppSettings,
    Category,
    Device,
    Feed,
    FeedbackEvent,
    Item,
    ResearchSource,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.domain.audio import AudioPolicyValidationError, normalize_audio_policy
from smartrss.domain.feedback import (
    FeedInstructionsBudgetExceededError,
    validate_feed_instructions_budget,
)
from smartrss.domain.sync_merge import (
    apply_feed_status_transition,
    compute_online_lww_timestamp,
    parse_field_timestamp,
)
from smartrss.feedback.service import (
    FeedbackNotFoundError,
    FeedbackValidationError,
    FeedConfigVersionConflictError,
    add_feed_instruction_online,
    archive_feed_instruction_online,
    enqueue_feed_re_enrich_unread,
    load_active_feed_instruction_texts,
    load_active_feed_instructions,
    maybe_record_fetch_pdfs_audit,
    promote_feed_instructions,
    record_audio_policy_audit,
)
from smartrss.feeds.discovery import FeedDiscoveryUnreachableError, discover_feeds
from smartrss.feeds.service import (
    FeedAlreadySubscribedError,
    FeedCategoryNotFoundError,
    FeedValidationError,
    create_or_reactivate_feed,
    export_opml_xml,
    import_opml_subscriptions,
    list_feeds_query,
    stamp_audio_policy_fields,
    stamp_online_lww,
    stamp_research_policy_fields,
    validate_feed_url,
)
from smartrss.jobs.queue import (
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    enqueue_job,
    enqueue_or_mark_rerun,
    enqueue_or_merge_research_job_detailed,
)
from smartrss.llm.prompts import (
    FEED_INSTRUCTIONS_BUDGET_TOKENS,
    estimate_tokens,
    format_feed_instructions_section,
)
from smartrss.security.safe_http import SafeHttpClient, SSRFPolicy
from smartrss.sync.schemas import ActiveFeedInstructionDTO

router = APIRouter(prefix="/api/v1/feeds", tags=["feeds"])


def _feed_to_response(
    feed: Feed,
    active_instructions: list[ActiveFeedInstructionDTO] | None = None,
) -> FeedResponse:
    resp = FeedResponse.model_validate(feed)
    resp.active_feed_instructions = list(active_instructions or [])
    return resp


async def _hydrate_feed_responses(
    session: AsyncSession,
    feeds: list[Feed],
) -> list[FeedResponse]:
    if not feeds:
        return []
    instr_map = await load_active_feed_instructions(session, [f.id for f in feeds])
    return [_feed_to_response(f, instr_map.get(f.id)) for f in feeds]


@router.get("", response_model=list[FeedResponse])
async def list_feeds(
    status_filter: str | None = Query(default=None, alias="status"),
    health_state: str | None = Query(default=None),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> list[FeedResponse]:
    rows = await list_feeds_query(session, status_filter=status_filter, health_state=health_state)
    return await _hydrate_feed_responses(session, rows)


@router.get("/health", response_model=list[FeedResponse])
async def feeds_health(
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> list[FeedResponse]:
    severity = sa.case(
        (Feed.health_state == "gone", 0),
        (Feed.health_state == "broken", 1),
        (Feed.health_state == "degraded", 2),
        else_=3,
    )
    rows = list(
        (
            await session.execute(
                sa.select(Feed).order_by(
                    severity.asc(),
                    Feed.consecutive_errors.desc(),
                    Feed.last_success_at.asc().nullsfirst(),
                    Feed.title.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return await _hydrate_feed_responses(session, rows)


@router.post("/import-opml", response_model=OpmlImportResponse)
async def import_opml_endpoint(
    body: OpmlImportRequest,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    ssrf_policy: SSRFPolicy = Depends(get_ssrf_policy),
) -> OpmlImportResponse:
    try:
        summary = await import_opml_subscriptions(
            session,
            ssrf_policy,
            opml_xml=body.opml_xml,
            default_category_id=body.default_category_id,
        )
    except (FeedValidationError, FeedCategoryNotFoundError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    await session.commit()
    return OpmlImportResponse(
        imported=summary.imported,
        reactivated=summary.reactivated,
        skipped_duplicates=summary.skipped_duplicates,
        rejected_invalid=summary.rejected_invalid,
    )


@router.get("/export-opml")
async def export_opml_endpoint(
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    xml_str = await export_opml_xml(session)
    return Response(content=xml_str, media_type="application/xml")


@router.post("/discover", response_model=FeedDiscoverResponse)
async def discover_feeds_endpoint(
    body: FeedDiscoverRequest,
    _device: Device = Depends(get_current_device),
    http_client: SafeHttpClient = Depends(get_safe_http_client),
) -> FeedDiscoverResponse:
    """Discover RSS/Atom feed candidates from a site or direct feed URL (FR-DIG-07, zero locks)."""
    try:
        candidates = await discover_feeds(http_client, body.url)
    except FeedValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except FeedDiscoveryUnreachableError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    return FeedDiscoverResponse(
        input_url=body.url.strip(),
        candidates=[
            DiscoveredFeedCandidateDTO(
                feed_url=c.feed_url,
                title=c.title,
                feed_type=c.feed_type,
                source=c.source,
                platform=c.platform,
                suggested_content_kind=c.suggested_content_kind,
            )
            for c in candidates
        ],
    )


@router.post("", response_model=FeedResponse, status_code=status.HTTP_201_CREATED)
async def create_feed(
    body: FeedCreateRequest,
    request: Request,
    device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    ssrf_policy: SSRFPolicy = Depends(get_ssrf_policy),
    http_client: SafeHttpClient = Depends(get_safe_http_client),
) -> FeedResponse:
    target_feed_url = body.feed_url
    target_title = body.title

    # 1h §7.2: Run discovery strictly BEFORE acquiring any DB transaction/locks (C1)
    if body.discover:
        try:
            candidates = await discover_feeds(http_client, body.feed_url)
        except FeedValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        except FeedDiscoveryUnreachableError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc
        if len(candidates) == 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="No RSS or Atom feed found at the provided URL",
            )
        if len(candidates) > 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "code": "multiple_feeds_found",
                    "message": "Multiple feeds discovered; select one to subscribe",
                    "candidates": [
                        DiscoveredFeedCandidateDTO(
                            feed_url=c.feed_url,
                            title=c.title,
                            feed_type=c.feed_type,
                            source=c.source,
                            platform=c.platform,
                            suggested_content_kind=c.suggested_content_kind,
                        ).model_dump(mode="json")
                        for c in candidates
                    ],
                },
            )
        target_feed_url = candidates[0].feed_url
        if not target_title and candidates[0].title:
            target_title = candidates[0].title

    try:
        feed, _reactivated = await create_or_reactivate_feed(
            session,
            ssrf_policy,
            feed_url=target_feed_url,
            title=target_title,
            category_id=body.category_id,
            poll_interval_minutes=body.poll_interval_minutes,
            expiration_days_override=body.expiration_days_override,
            fetch_full_text=body.fetch_full_text,
            content_kind=body.content_kind,
            research_policy=(
                body.research_policy.model_dump() if body.research_policy is not None else None
            ),
            audio_policy=(
                body.audio_policy.model_dump() if body.audio_policy is not None else None
            ),
            curation_instructions=body.curation_instructions,
            fields_set=body.model_fields_set,
            device_id=device.id,
            ceiling_max_retention_days=request.app.state.settings.audio_ceiling_max_retention_days,
        )
    except (FeedValidationError, FeedCategoryNotFoundError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except FeedAlreadySubscribedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Feed URL is already subscribed",
        ) from exc

    await session.commit()
    instr_map = await load_active_feed_instructions(session, [feed.id])
    return _feed_to_response(feed, instr_map.get(feed.id))


@router.get("/{feed_id}", response_model=FeedResponse)
async def get_feed(
    feed_id: uuid.UUID,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> FeedResponse:
    feed = await session.get(Feed, feed_id)
    if feed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feed not found")
    instr_map = await load_active_feed_instructions(session, [feed.id])
    return _feed_to_response(feed, instr_map.get(feed.id))


@router.patch("/{feed_id}", response_model=FeedResponse)
async def update_feed(
    feed_id: uuid.UUID,
    body: FeedUpdateRequest,
    request: Request,
    device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    ssrf_policy: SSRFPolicy = Depends(get_ssrf_policy),
) -> FeedResponse:
    fields_set = body.model_fields_set
    # Lock target category FOR SHARE *before* locking Feed FOR UPDATE (§5.1 order; K-01)
    category_exists = True
    if "category_id" in fields_set and body.category_id is not None:
        cat = (
            await session.execute(
                sa.select(Category.id)
                .where(Category.id == body.category_id, Category.deleted_at.is_(None))
                .with_for_update(read=True)
            )
        ).scalar_one_or_none()
        category_exists = cat is not None

    feed = (
        await session.execute(sa.select(Feed).where(Feed.id == feed_id).with_for_update())
    ).scalar_one_or_none()
    if feed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feed not found")

    now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    field_ts: dict[str, str] = dict(feed.field_updated_at or {})
    trigger_poll = False

    # Optimistic version check & write-time 450-token budget check under Feed FOR UPDATE (GD-01)
    if "curation_instructions" in fields_set and body.curation_instructions is not None:
        if body.curation_instructions != feed.curation_instructions and (
            body.expected_config_version is None
            or body.expected_config_version != feed.config_version
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": "curation_instructions version conflict",
                    "current_config_version": feed.config_version,
                },
            )
        active_notes = await load_active_feed_instruction_texts(session, feed.id)
        try:
            validate_feed_instructions_budget(body.curation_instructions, active_notes)
        except (FeedInstructionsBudgetExceededError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        if body.curation_instructions != feed.curation_instructions:
            feed.curation_instructions = body.curation_instructions
            feed.config_version += 1

    # feed_url edit: validate via SSRFPolicy, check collision, reset health & backfill
    if "feed_url" in fields_set and body.feed_url is not None:
        try:
            new_url = await validate_feed_url(ssrf_policy, body.feed_url)
        except FeedValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc

        if new_url != feed.feed_url:
            collision = (
                await session.execute(
                    sa.select(Feed.id).where(Feed.feed_url == new_url, Feed.id != feed.id)
                )
            ).scalar_one_or_none()
            if collision is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Feed URL already belongs to feed {collision}",
                )
            feed.feed_url = new_url
            feed.etag = None
            feed.last_modified = None
            feed.health_state = "healthy"
            feed.consecutive_errors = 0
            feed.last_error = None
            feed.next_fetch_at = now
            feed.initial_backfill_done = False
            stamp_online_lww(field_ts, "feed_url", now, feed.created_at)
            trigger_poll = True

    if "category_id" in fields_set:
        if body.category_id is not None and not category_exists:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Category not found",
            )
        feed.category_id = body.category_id
        stamp_online_lww(field_ts, "category_id", now, feed.created_at)

    if "title" in fields_set and body.title is not None:
        feed.title = body.title.strip()
        stamp_online_lww(field_ts, "title", now, feed.created_at)

    if "status" in fields_set and body.status is not None:
        if apply_feed_status_transition(feed, body.status, now):
            trigger_poll = True
        stamp_online_lww(field_ts, "status", now, feed.created_at)

    if "poll_interval_minutes" in fields_set and body.poll_interval_minutes is not None:
        feed.poll_interval_minutes = body.poll_interval_minutes
        stamp_online_lww(field_ts, "poll_interval_minutes", now, feed.created_at)

    if "expiration_days_override" in fields_set:
        feed.expiration_days_override = body.expiration_days_override
        stamp_online_lww(field_ts, "expiration_days_override", now, feed.created_at)

    if "fetch_full_text" in fields_set and body.fetch_full_text is not None:
        feed.fetch_full_text = body.fetch_full_text
        stamp_online_lww(field_ts, "fetch_full_text", now, feed.created_at)

    if "content_kind" in fields_set and body.content_kind is not None:
        prev_kind = feed.content_kind
        feed.content_kind = body.content_kind
        if prev_kind != "article" and body.content_kind == "article":
            # HD-06: Reverting digest/podcast -> article stamps both fields with single monotonic ts
            stored_kind_ts = (
                parse_field_timestamp(field_ts, "content_kind", feed.created_at)
                if "content_kind" in field_ts
                else None
            )
            stored_dismiss_ts = (
                parse_field_timestamp(
                    field_ts, "content_kind_suggestion_dismissed", feed.created_at
                )
                if "content_kind_suggestion_dismissed" in field_ts
                else None
            )
            max_stored = max(
                (t for t in (stored_kind_ts, stored_dismiss_ts) if t is not None),
                default=None,
            )
            eff_ts_iso = compute_online_lww_timestamp(now, max_stored).isoformat()
            field_ts["content_kind"] = eff_ts_iso
            feed.content_kind_suggestion_dismissed = True
            field_ts["content_kind_suggestion_dismissed"] = eff_ts_iso
            feed.suggested_content_kind = None
        else:
            stamp_online_lww(field_ts, "content_kind", now, feed.created_at)
            if body.content_kind != "article":
                feed.suggested_content_kind = None

    if (
        "content_kind_suggestion_dismissed" in fields_set
        and body.content_kind_suggestion_dismissed is not None
    ):
        feed.content_kind_suggestion_dismissed = body.content_kind_suggestion_dismissed
        stamp_online_lww(field_ts, "content_kind_suggestion_dismissed", now, feed.created_at)
        if feed.content_kind_suggestion_dismissed:
            feed.suggested_content_kind = None

    if "research_policy" in fields_set and body.research_policy is not None:
        old_fetch_pdfs = bool((feed.research_policy or {}).get("fetch_pdfs", False))
        rp_dict: dict[str, Any] = body.research_policy.model_dump()
        stamp_research_policy_fields(field_ts, feed.research_policy, rp_dict, now, feed.created_at)
        feed.research_policy = rp_dict
        maybe_record_fetch_pdfs_audit(
            session,
            feed_id=feed.id,
            old_value=old_fetch_pdfs,
            new_value=bool(rp_dict.get("fetch_pdfs", False)),
            source="online_patch",
            effective_ts=now,
            server_now=now,
            device_id=device.id,
        )

    if "audio_policy" in fields_set and body.audio_policy is not None:
        ceiling_days = int(request.app.state.settings.audio_ceiling_max_retention_days)
        try:
            new_ap = normalize_audio_policy(
                body.audio_policy.model_dump(),
                ceiling_max_retention_days=ceiling_days,
            )
        except AudioPolicyValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        old_ap = dict(feed.audio_policy or DEFAULT_AUDIO_POLICY)
        stamp_audio_policy_fields(field_ts, old_ap, new_ap, now, feed.created_at)
        feed.audio_policy = new_ap
        record_audio_policy_audit(
            session,
            feed_id=feed.id,
            previous_policy=old_ap,
            new_policy=new_ap,
            origin="online_patch",
            effective_ts=now,
            server_now=now,
            device_id=device.id,
        )

    feed.field_updated_at = field_ts
    feed.updated_at = now

    if trigger_poll:
        await enqueue_job(
            session,
            job_type="poll_feed",
            dedupe_key=f"feed:{feed.id}",
            feed_id=feed.id,
            priority=10,
            bump_existing=True,
        )

    await sync_log.record(session, [SyncEvent("feed", feed.id, "upsert")])
    await session.commit()
    instr_map = await load_active_feed_instructions(session, [feed.id])
    return _feed_to_response(feed, instr_map.get(feed.id))


@router.post("/{feed_id}/poll", response_model=FeedPollTriggerResponse)
async def trigger_manual_poll(
    feed_id: uuid.UUID,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> FeedPollTriggerResponse:
    feed = await session.get(Feed, feed_id)
    if feed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feed not found")

    job_id = await enqueue_job(
        session,
        job_type="poll_feed",
        dedupe_key=f"feed:{feed.id}",
        feed_id=feed.id,
        priority=10,
        bump_existing=True,
    )
    await session.commit()
    return FeedPollTriggerResponse(feed_id=feed.id, job_id=job_id, queued=job_id is not None)


@router.post("/{feed_id}/re-enrich-unread", response_model=ReEnrichFeedResponse)
async def re_enrich_feed_unread(
    feed_id: uuid.UUID,
    body: ReEnrichFeedRequest | None = None,
    limit: int | None = Query(default=None, ge=1, le=200),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ReEnrichFeedResponse:
    """Enqueue backfill-priority enrichment for up to `limit` newest unread items in a feed."""
    feed = await session.get(Feed, feed_id)
    if feed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feed not found")

    eff_limit = limit if limit is not None else (body.limit if body is not None else 50)
    enqueued_count, already_active_count = await enqueue_feed_re_enrich_unread(
        session, feed=feed, limit=eff_limit
    )
    await session.commit()
    return ReEnrichFeedResponse(
        feed_id=feed_id,
        enqueued_count=enqueued_count,
        already_active_count=already_active_count,
    )


@router.get("/{feed_id}/instructions", response_model=FeedInstructionsListResponse)
async def list_feed_instructions(
    feed_id: uuid.UUID,
    include_archived: bool = Query(default=False),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> FeedInstructionsListResponse:
    feed = await session.get(Feed, feed_id)
    if feed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feed not found")

    stmt = sa.select(FeedbackEvent).where(
        FeedbackEvent.target_type == "feed",
        FeedbackEvent.target_id == feed_id,
        FeedbackEvent.feedback_type == "feed_instruction",
    )
    if not include_archived:
        stmt = stmt.where(FeedbackEvent.archived_at.is_(None))
    rows = list((await session.execute(stmt)).scalars().all())
    active_rows = sorted(
        [r for r in rows if r.archived_at is None],
        key=lambda r: (r.created_at, str(r.id)),
    )
    archived_rows = sorted(
        [r for r in rows if r.archived_at is not None],
        key=lambda r: (r.archived_at or r.created_at, str(r.id)),
        reverse=True,
    )
    ordered = [*active_rows, *archived_rows]
    est_tokens = estimate_tokens(
        format_feed_instructions_section(
            feed.curation_instructions,
            [r.reason_text for r in active_rows if r.reason_text],
        )
    )
    return FeedInstructionsListResponse(
        feed_id=feed.id,
        curation_instructions=feed.curation_instructions,
        config_version=feed.config_version,
        effective_instructions_estimated_tokens=est_tokens,
        budget_tokens=FEED_INSTRUCTIONS_BUDGET_TOKENS,
        instructions=[
            FeedInstructionDetailDTO(
                id=r.id,
                reason_text=r.reason_text or "",
                payload=dict(r.payload or {}),
                effective_ts=r.effective_ts,
                archived_at=r.archived_at,
                created_at=r.created_at,
            )
            for r in ordered
        ],
    )


@router.post(
    "/{feed_id}/instructions",
    response_model=FeedInstructionDetailDTO,
    status_code=status.HTTP_201_CREATED,
)
async def create_feed_instruction(
    feed_id: uuid.UUID,
    body: FeedInstructionCreateRequest,
    device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> FeedInstructionDetailDTO:
    try:
        evt = await add_feed_instruction_online(
            session,
            feed_id=feed_id,
            reason_text=body.reason_text,
            device_id=device.id,
        )
    except FeedbackNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (
        FeedInstructionsBudgetExceededError,
        FeedbackValidationError,
        ValueError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    await session.commit()
    return FeedInstructionDetailDTO(
        id=evt.id,
        reason_text=evt.reason_text or "",
        payload=dict(evt.payload or {}),
        effective_ts=evt.effective_ts,
        archived_at=evt.archived_at,
        created_at=evt.created_at,
    )


@router.delete(
    "/{feed_id}/instructions/{instruction_id}",
    response_model=FeedInstructionArchiveResponse,
)
async def delete_feed_instruction(
    feed_id: uuid.UUID,
    instruction_id: uuid.UUID,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> FeedInstructionArchiveResponse:
    try:
        evt, newly_archived = await archive_feed_instruction_online(
            session,
            feed_id=feed_id,
            instruction_id=instruction_id,
        )
    except FeedbackNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    await session.commit()
    assert evt.archived_at is not None
    return FeedInstructionArchiveResponse(
        id=evt.id,
        feed_id=feed_id,
        archived_at=evt.archived_at,
        already_archived=not newly_archived,
    )


@router.post("/{feed_id}/instructions/promote", response_model=PromoteFeedInstructionsResponse)
async def promote_feed_instructions_endpoint(
    feed_id: uuid.UUID,
    body: PromoteFeedInstructionsRequest,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> PromoteFeedInstructionsResponse:
    """Atomically promote selected active feed notes into standing curation_instructions (Q-5)."""
    try:
        res = await promote_feed_instructions(
            session,
            feed_id=feed_id,
            expected_config_version=body.expected_config_version,
            instruction_ids=body.instruction_ids,
            curation_instructions=body.curation_instructions,
            re_enrich_unread=body.re_enrich_unread,
            re_enrich_limit=body.re_enrich_limit,
        )
    except FeedbackNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except FeedConfigVersionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "curation_instructions version conflict",
                "current_config_version": exc.current_config_version,
                "current_curation_instructions": exc.current_curation_instructions,
                "active_feed_instructions": [
                    n.model_dump(mode="json") for n in exc.active_feed_instructions
                ],
            },
        ) from exc
    except (
        FeedInstructionsBudgetExceededError,
        FeedbackValidationError,
        ValueError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    await session.commit()
    return PromoteFeedInstructionsResponse(
        feed=_feed_to_response(res.feed, res.active_feed_instructions),
        promoted_count=res.promoted_count,
        re_enrich_enqueued_count=res.re_enrich_enqueued_count,
        re_enrich_already_active_count=res.re_enrich_already_active_count,
    )


@router.post("/{feed_id}/research-recent", response_model=ResearchRecentFeedResponse)
async def research_recent_feed_items(
    feed_id: uuid.UUID,
    body: ResearchRecentFeedRequest | None = None,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ResearchRecentFeedResponse:
    """Enqueue mini-research (+ forced priority-30 re-enrichment) on recent items (TR-05, GD-15)."""
    feed = await session.get(Feed, feed_id)
    if feed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feed not found")

    app_settings = await session.get(AppSettings, 1)
    if app_settings is not None and not app_settings.research_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Mini-research is currently disabled in global settings.",
        )

    req = body or ResearchRecentFeedRequest()
    states = ("unread", "read") if req.include_read else ("unread",)
    candidate_items = list(
        (
            await session.execute(
                sa.select(Item)
                .where(Item.feed_id == feed_id, Item.state.in_(states))
                .order_by(Item.fetched_at.desc(), Item.id.desc())
                .limit(req.limit)
            )
        )
        .scalars()
        .all()
    )

    already_ok_ids: set[uuid.UUID] = set()
    if candidate_items and not req.force_refetch:
        cand_ids = [it.id for it in candidate_items]
        already_ok_ids = set(
            (
                await session.execute(
                    sa.select(ResearchSource.item_id)
                    .where(
                        ResearchSource.item_id == sa.any_(sa.cast(cand_ids, sa.ARRAY(sa.UUID()))),
                        ResearchSource.entry_id.is_(None),
                        ResearchSource.fetch_status == "ok",
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )

    fetch_pdfs = bool((feed.research_policy or {}).get("fetch_pdfs", False))
    enqueued_count = 0
    already_active_count = 0
    skipped_existing_count = 0

    for item_row in candidate_items:
        if item_row.id in already_ok_ids:
            skipped_existing_count += 1
            continue
        queued_id, _running_id, was_inserted = await enqueue_or_merge_research_job_detailed(
            session,
            item_id=item_row.id,
            feed_id=feed.id,
            trigger_reason="feed_policy",
            force_refetch=req.force_refetch,
            include_pdfs_override=fetch_pdfs,
            is_backfill=False,
            skip_inheritance=True,
            force_enrich=True,
            priority=50,
        )
        if queued_id is not None and was_inserted:
            enqueued_count += 1
        else:
            already_active_count += 1

    await session.commit()
    return ResearchRecentFeedResponse(
        feed_id=feed.id,
        enqueued_count=enqueued_count,
        already_active_count=already_active_count,
        skipped_existing_count=skipped_existing_count,
    )


@router.post(
    "/{feed_id}/reprocess-digest",
    response_model=ReprocessDigestFeedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def reprocess_digest_feed_endpoint(
    feed_id: uuid.UUID,
    request: Request,
    body: ReprocessDigestFeedRequest | None = None,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ReprocessDigestFeedResponse:
    """Re-extract (if extracted_html missing) or force-enrich recent items of a digest feed."""
    feed = (
        await session.execute(sa.select(Feed).where(Feed.id == feed_id).with_for_update())
    ).scalar_one_or_none()
    if feed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feed not found")
    if feed.content_kind == "article":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Feed content_kind must be 'digest' or 'podcast' to reprocess as digest",
        )

    req = body or ReprocessDigestFeedRequest()
    recent_items = list(
        (
            await session.execute(
                sa.select(Item.id, Item.extracted_html, Item.enclosure_url)
                .where(Item.feed_id == feed_id, Item.state.in_(("unread", "read")))
                .order_by(
                    sa.func.coalesce(Item.published_at, Item.fetched_at).desc(), Item.id.desc()
                )
                .limit(req.limit)
            )
        ).all()
    )

    queued_extract = 0
    queued_enrich = 0
    skipped = 0
    audio_item_ids: list[uuid.UUID] = []

    for row in recent_items:
        if row.enclosure_url:
            audio_item_ids.append(row.id)
        if feed.fetch_full_text and row.extracted_html is None:
            job_id, rerun_id = await enqueue_or_mark_rerun(
                session,
                job_type="extract_content",
                dedupe_key=f"item:{row.id}",
                feed_id=feed.id,
                item_id=row.id,
                priority=30,
                payload={"is_backfill": False, "force_enrich": True},
                bump_existing=True,
            )
            if job_id is not None or rerun_id is not None:
                queued_extract += 1
            else:
                skipped += 1
        else:
            job_id, rerun_id = await enqueue_or_mark_rerun(
                session,
                job_type="enrich_item",
                dedupe_key=f"item:{row.id}",
                feed_id=feed.id,
                item_id=row.id,
                priority=30,
                max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                payload={"is_backfill": False, "force": True},
                bump_existing=True,
            )
            if job_id is not None or rerun_id is not None:
                queued_enrich += 1
            else:
                skipped += 1

    await session.commit()

    # 1i §5.1 / ID-10: Parse publisher transcripts post-commit (parse-before-lock, zero lock held)
    fts_language = request.app.state.settings.fts_language
    for audio_item_id in audio_item_ids:
        _pub_res, pub_events = await try_parse_and_persist_publisher_transcript(
            session,
            item_id=audio_item_id,
            fts_language=fts_language,
        )
        if pub_events:
            await sync_log.record(session, pub_events)
            await session.commit()
        else:
            await session.rollback()

    return ReprocessDigestFeedResponse(
        feed_id=feed.id,
        queued_extract=queued_extract,
        queued_enrich=queued_enrich,
        skipped=skipped,
    )
