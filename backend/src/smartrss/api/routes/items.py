"""Item inspection, manual re-enrichment, and mini-research endpoints (1a + 1d §7.3 + 1f §8.1)."""

from __future__ import annotations

import uuid
from typing import Literal

import sqlalchemy as sa
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session
from smartrss.api.schemas import (
    ItemFeedbackRequest,
    ItemFeedbackResponse,
    ItemListResponse,
    ItemResearchSourcesResponse,
    ItemResponse,
    ItemTranscriptResponse,
    ReEnrichItemResponse,
    ResearchSourceDetailDTO,
    TranscriptSegmentDTO,
    TriggerEntryResearchResponse,
    TriggerResearchRequest,
    TriggerResearchResponse,
    TriggerTranscribeRequest,
    TriggerTranscribeResponse,
)
from smartrss.audio.transcript_store import try_parse_and_persist_publisher_transcript
from smartrss.db.models import (
    AppSettings,
    Device,
    Feed,
    Item,
    ItemEnrichment,
    ItemTranscript,
    ResearchSource,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.feedback.service import FeedbackNotFoundError, record_item_feedback_online
from smartrss.jobs.queue import (
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    enqueue_or_mark_rerun,
    enqueue_or_merge_research_job,
)
from smartrss.llm.schema import sanitize_error_summary
from smartrss.sync.schemas import SyncItemDTO
from smartrss.sync.service import load_sync_item_view
from smartrss.worker.stages.fetch_audio import enqueue_or_merge_audio_job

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
    "/{item_id}/transcribe",
    response_model=TriggerTranscribeResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def trigger_item_transcribe(
    item_id: uuid.UUID,
    request: Request,
    body: TriggerTranscribeRequest = Body(default_factory=TriggerTranscribeRequest),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> TriggerTranscribeResponse:
    """Trigger on-demand transcription or immediate publisher transcript parse (FR-AUD-01)."""
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    if not item.enclosure_url:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Item has no audio enclosure URL to transcribe",
        )

    app_settings = await session.get(AppSettings, 1)
    if app_settings is not None and not app_settings.audio_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Audio transcription is currently disabled in global settings.",
        )

    feed = await session.get(Feed, item.feed_id)
    if feed is not None and str((feed.audio_policy or {}).get("mode", "on_demand")) == "off":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Audio transcription is disabled for this feed.",
        )

    cur_tr = (
        await session.execute(
            sa.select(ItemTranscript.id).where(
                ItemTranscript.item_id == item_id,
                ItemTranscript.is_current.is_(True),
            )
        )
    ).scalar_one_or_none()
    if cur_tr is not None and not body.force:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Item already has a transcript; pass force=true to re-transcribe.",
        )

    effective_ignore_publisher = (
        body.force if body.ignore_publisher is None else bool(body.ignore_publisher)
    )
    prefer_publisher = (
        bool(app_settings.audio_prefer_publisher_transcript) if app_settings is not None else True
    )
    fts_language = request.app.state.settings.fts_language
    feed_id = item.feed_id
    await session.rollback()

    # 1. Try zero-cost publisher transcript first unless ignored (FR-AUD-03, ID-10)
    if not effective_ignore_publisher and prefer_publisher:
        pub_res, pub_events = await try_parse_and_persist_publisher_transcript(
            session,
            item_id=item_id,
            fts_language=fts_language,
        )
        if pub_res.status in ("persisted", "unchanged"):
            ground_job_id: int | None = None
            cur_enr = (
                await session.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == item_id,
                        ItemEnrichment.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if cur_enr is not None and isinstance(cur_enr.digest_entries, list):
                has_ts_editorial = any(
                    isinstance(e, dict)
                    and not e.get("sponsored")
                    and e.get("timestamp_seconds") is not None
                    for e in cur_enr.digest_entries
                )
                if has_ts_editorial and pub_res.transcript_id is not None:
                    gid, r_gid = await enqueue_or_mark_rerun(
                        session,
                        job_type="ground_digest_transcript",
                        dedupe_key=f"item:{item_id}",
                        payload={"transcript_id": str(pub_res.transcript_id)},
                        feed_id=feed_id,
                        item_id=item_id,
                        priority=10,
                        max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                        bump_existing=True,
                    )
                    ground_job_id = gid if gid is not None else r_gid
            if pub_events:
                await sync_log.record(session, pub_events)
            await session.commit()
            return TriggerTranscribeResponse(
                item_id=item_id,
                status="ready_publisher",
                job_id=ground_job_id,
                source="publisher",
            )
        await session.rollback()

    # 2. Enqueue or merge local audio fetch -> transcribe pipeline (lock order: Item -> Job, C10)
    locked_item = (
        await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
    ).scalar_one_or_none()
    if locked_item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")

    job_id, eff_stage = await enqueue_or_merge_audio_job(
        session,
        item_id=item_id,
        feed_id=locked_item.feed_id,
        priority=10,
        force_refetch=False,
        force_transcribe=body.force,
        ground_all_entries=True,
    )
    if locked_item.transcript_status not in ("downloading", "transcribing"):
        locked_item.transcript_status = "queued"
        locked_item.transcript_error = None
        await session.flush()
        await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
    await session.commit()

    resp_stage: Literal["queued", "transcribing"] = (
        "transcribing" if eff_stage == "transcribing" else "queued"
    )
    return TriggerTranscribeResponse(
        item_id=item_id,
        status=resp_stage,
        job_id=job_id,
        source=None,
    )


@router.get("/{item_id}/transcript", response_model=ItemTranscriptResponse)
async def get_item_transcript(
    item_id: uuid.UUID,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ItemTranscriptResponse:
    """Return the full timestamped current transcript on demand (FR-AUD-08)."""
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")

    tr = (
        await session.execute(
            sa.select(ItemTranscript).where(
                ItemTranscript.item_id == item_id,
                ItemTranscript.is_current.is_(True),
            )
        )
    ).scalar_one_or_none()
    if tr is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transcript not found for item",
        )

    source_val: Literal["publisher", "local"] = "publisher" if tr.source == "publisher" else "local"
    segments = [
        TranscriptSegmentDTO(
            start_ms=int(seg.get("start_ms", 0)),
            end_ms=int(seg.get("end_ms", 0)),
            text=str(seg.get("text", "")),
            speaker=seg.get("speaker"),
        )
        for seg in (tr.segments or [])
        if isinstance(seg, dict)
    ]
    return ItemTranscriptResponse(
        id=tr.id,
        item_id=tr.item_id,
        source=source_val,
        engine=tr.engine,
        model=tr.model,
        engine_build=tr.engine_build,
        vad_enabled=tr.vad_enabled,
        language=tr.language,
        audio_duration_s=tr.audio_duration_s,
        transcribe_wall_ms=tr.transcribe_wall_ms,
        word_count=tr.word_count,
        quality_flags=list(tr.quality_flags or []),
        created_at=tr.created_at,
        segments=segments,
    )


@router.post(
    "/{item_id}/entries/{entry_id}/research",
    response_model=TriggerEntryResearchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def trigger_digest_entry_research(
    item_id: uuid.UUID,
    entry_id: str,
    request: Request,
    body: TriggerResearchRequest = Body(
        default_factory=lambda: TriggerResearchRequest(force_refetch=False, include_pdfs=True)
    ),
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> TriggerEntryResearchResponse:
    """Queue interactive priority-10 per-entry 'Dig Deeper' research (FR-DIG-05, FR-AUD-07)."""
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
    has_links = bool(valid_links)
    has_timestamp = matched_entry.get("timestamp_seconds") is not None
    is_audio_item = bool(item.enclosure_url)
    feed = await session.get(Feed, item.feed_id)
    feed_audio_mode = (
        str((feed.audio_policy or {}).get("mode", "on_demand")) if feed else "on_demand"
    )
    audio_enabled = bool(app_settings.audio_enabled) if app_settings is not None else True
    prefer_publisher = (
        bool(app_settings.audio_prefer_publisher_transcript) if app_settings is not None else True
    )
    audio_eligible = is_audio_item and has_timestamp and audio_enabled and feed_audio_mode != "off"

    if not has_links and not audio_eligible:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="This digest entry has no outbound links to research",
        )

    feed_id = item.feed_id
    fts_language = request.app.state.settings.fts_language
    transcription_triggered = False
    publisher_transcript_used = False

    if is_audio_item and has_timestamp:
        has_transcript = (
            await session.execute(
                sa.select(ItemTranscript.id).where(
                    ItemTranscript.item_id == item_id,
                    ItemTranscript.is_current.is_(True),
                )
            )
        ).scalar_one_or_none() is not None

        if not has_transcript and audio_eligible and prefer_publisher:
            await session.rollback()
            pub_res, pub_events = await try_parse_and_persist_publisher_transcript(
                session,
                item_id=item_id,
                fts_language=fts_language,
            )
            if pub_res.status in ("persisted", "unchanged"):
                if pub_events:
                    await sync_log.record(session, pub_events)
                has_transcript = True
                publisher_transcript_used = True
            else:
                await session.rollback()

        if has_transcript:
            if has_links:
                queued_id, running_id = await enqueue_or_merge_research_job(
                    session,
                    item_id=item_id,
                    feed_id=feed_id,
                    entry_id=entry_id,
                    trigger_reason="user_request",
                    force_refetch=body.force_refetch,
                    include_pdfs_override=body.include_pdfs,
                    is_backfill=False,
                    skip_inheritance=True,
                    priority=10,
                )
            else:
                queued_id, running_id = await enqueue_or_mark_rerun(
                    session,
                    job_type="enrich_digest_entry",
                    dedupe_key=f"item:{item_id}:entry:{entry_id}",
                    payload={"entry_id": entry_id, "use_transcript": True},
                    feed_id=feed_id,
                    item_id=item_id,
                    priority=10,
                    max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                    bump_existing=True,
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
                transcription_triggered=False,
                publisher_transcript_used=publisher_transcript_used,
            )

        if audio_eligible:
            # Lock Item FOR UPDATE before job enqueue (C10 lock hierarchy: Item -> Job)
            locked_item = (
                await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
            ).scalar_one_or_none()
            if locked_item is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
            audio_job_id, _stage = await enqueue_or_merge_audio_job(
                session,
                item_id=item_id,
                feed_id=feed_id,
                priority=10,
                chain_entry_ids=[entry_id],
                ground_all_entries=True,
            )
            if locked_item.transcript_status not in ("downloading", "transcribing"):
                locked_item.transcript_status = "queued"
                locked_item.transcript_error = None
                await session.flush()
                await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
            transcription_triggered = True

            primary_job_id: int | None = audio_job_id
            resp_status = "queued"
            if has_links:
                q_res_id, r_res_id = await enqueue_or_merge_research_job(
                    session,
                    item_id=item_id,
                    feed_id=feed_id,
                    entry_id=entry_id,
                    trigger_reason="user_request",
                    force_refetch=body.force_refetch,
                    include_pdfs_override=body.include_pdfs,
                    is_backfill=False,
                    skip_inheritance=True,
                    priority=10,
                )
                primary_job_id = q_res_id if q_res_id is not None else (r_res_id or audio_job_id)
                resp_status = "queued" if q_res_id is not None else "rerun_marked"

            await session.commit()
            return TriggerEntryResearchResponse(
                item_id=item_id,
                entry_id=entry_id,
                job_id=primary_job_id,
                status=resp_status,
                force_refetch=body.force_refetch,
                transcription_triggered=transcription_triggered,
                publisher_transcript_used=False,
            )

    queued_id, running_id = await enqueue_or_merge_research_job(
        session,
        item_id=item_id,
        feed_id=feed_id,
        entry_id=entry_id,
        trigger_reason="user_request",
        force_refetch=body.force_refetch,
        include_pdfs_override=body.include_pdfs,
        is_backfill=False,
        skip_inheritance=True,
        priority=10,
    )
    await session.commit()

    resp_status = "queued" if queued_id is not None else "rerun_marked"
    return TriggerEntryResearchResponse(
        item_id=item_id,
        entry_id=entry_id,
        job_id=queued_id if queued_id is not None else running_id,
        status=resp_status,
        force_refetch=body.force_refetch,
        transcription_triggered=False,
        publisher_transcript_used=False,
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
