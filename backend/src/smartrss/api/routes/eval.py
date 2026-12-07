"""Online-only blind A/B model evaluation trial & Compare API routes (Milestone 1l §6.5)."""

from __future__ import annotations

import hmac
import secrets
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal, NoReturn

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session, get_llm_adapter
from smartrss.config import Settings
from smartrss.db.models import (
    AppSettings,
    Device,
    Feed,
    Item,
    ItemEnrichment,
    Job,
    ModelAbTrial,
    ModelComparisonVote,
)
from smartrss.domain.bakeoff import (
    AB_REPORT_SCHEMA_VERSION,
    AbTrialFeedBreakdown,
    AbTrialReport,
    AbTrialSummary,
    AbVoteRecord,
    compute_ab_trial_summary,
    compute_blind_order,
    compute_pair_token,
)
from smartrss.domain.fts_text import strip_html_to_plain_text
from smartrss.domain.llm_catalog import canonical_model_name, load_catalog
from smartrss.domain.llm_config import resolve_effective_llm_config, sanitize_audit_notes
from smartrss.feedback.service import (
    load_winning_vote_event_for_item,
    record_item_feedback_online,
)
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.config_service import (
    LLMConfigConfirmationRequiredError,
    LLMConfigRuntimeUnavailableError,
    LLMConfigValidationError,
    _snapshot_active_prompt_inputs,
    _validate_candidate_against_runtime,
)
from smartrss.worker.stages.shadow_enrich_item import SHADOW_ENRICH_JOB_TYPE

router = APIRouter(prefix="/api/v1/eval", tags=["eval"])

MAX_COMPARE_EXCERPT_CHARS = 2_000


class CreateAbTrialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_model: str = Field(min_length=1, max_length=200)
    candidate_num_ctx: int | None = Field(default=None, ge=2048, le=1_048_576)
    daily_shadow_quota: int = Field(default=10, ge=1, le=100)
    queue_pause_threshold: int = Field(default=20, ge=1, le=500)
    name: str | None = Field(default=None, max_length=200)
    notes: str = Field(default="", max_length=500)
    confirm_fit: bool = False


class PatchAbTrialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "paused", "completed", "cancelled"] | None = None
    daily_shadow_quota: int | None = Field(default=None, ge=1, le=100)
    queue_pause_threshold: int | None = Field(default=None, ge=1, le=500)
    notes: str | None = Field(default=None, max_length=500)


class SubmitAbVoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: uuid.UUID
    pair_token: str = Field(min_length=16, max_length=128)
    choice: Literal["a", "b", "same", "both_bad"]
    better_tier_choice: Literal["a", "b", "same"] | None = None
    chosen_tier: int | None = Field(default=None, ge=1, le=5)
    notes: str | None = Field(default=None, max_length=500)


class BlindPanelDTO(BaseModel):
    """Strictly stripped blind summary panel — zero model, ctx, enrichment ID, or timing fields."""

    tldr: str | None = None
    takeaways: list[str] = Field(default_factory=list)
    depth_type: str | None = None
    relevance_tier: int | None = None
    relevance_rationale: str | None = None
    research_context: str | None = None


class BlindPairDTO(BaseModel):
    item_id: uuid.UUID
    feed_id: uuid.UUID
    feed_title: str
    title: str
    raw_url: str
    canonical_url: str
    published_at: datetime | None = None
    item_state: str
    excerpt: str
    pair_token: str
    panel_a: BlindPanelDTO
    panel_b: BlindPanelDTO


class AbTrialDTO(BaseModel):
    id: uuid.UUID
    name: str
    status: str
    baseline_model: str
    baseline_num_ctx: int
    candidate_model: str
    candidate_num_ctx: int
    daily_shadow_quota: int
    queue_pause_threshold: int
    consecutive_failures: int
    pause_reason: str | None = None
    notes: str
    started_at: datetime
    ended_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    shadow_completed_count: int
    pending_pairs_count: int
    stale_pairs_count: int
    votes_summary: AbTrialSummary


class ListAbTrialsResponse(BaseModel):
    trials: list[AbTrialDTO]


class NextBlindPairResponse(BaseModel):
    pair: BlindPairDTO | None = None
    pending_pairs_count: int
    stale_pairs_count: int
    summary: AbTrialSummary
    unread_only_summary: AbTrialSummary


class SubmitAbVoteResponse(BaseModel):
    vote_id: uuid.UUID
    item_id: uuid.UUID
    presented_order: Literal["baseline_first", "candidate_first"]
    winner: Literal["baseline", "candidate", "tie", "both_bad"]
    panel_a_model: str
    panel_b_model: str
    panel_a_num_ctx: int
    panel_b_num_ctx: int
    recorded_feedback_type: Literal["thumbs_up", "thumbs_down"] | None = None
    feedback_skip_reason: str | None = None
    summary: AbTrialSummary
    unread_only_summary: AbTrialSummary


def _raise_config_error(exc: Exception) -> NoReturn:
    if isinstance(exc, LLMConfigConfirmationRequiredError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "confirm_fit_required",
                "message": str(exc),
                "fit_status": exc.fit_status,
                "gpu_budget_source": exc.gpu_budget_source,
                "estimated_memory_gib": exc.estimated_memory_gib,
                "gpu_budget_gib": exc.gpu_budget_gib,
                "margin_gib": exc.margin_gib,
                "max_fitting_num_ctx": exc.max_fitting_num_ctx,
            },
        ) from exc
    if isinstance(exc, LLMConfigRuntimeUnavailableError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "llm_runtime_unavailable", "message": str(exc)},
        ) from exc
    if isinstance(exc, LLMConfigValidationError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "validation_error", "message": str(exc)},
        ) from exc
    raise exc


def _parity_columns_match_trial(
    *,
    base_is_current: bool,
    base_trial_id: uuid.UUID | None,
    base_status: str,
    base_model_name: str | None,
    base_num_ctx: int | None,
    base_prompt_config_id: uuid.UUID | None,
    base_user_prompt_config_id: uuid.UUID | None,
    base_interest_profile_version: int | None,
    base_feed_instructions_hash: str | None,
    shadow_prompt_config_id: uuid.UUID | None,
    shadow_user_prompt_config_id: uuid.UUID | None,
    shadow_interest_profile_version: int | None,
    shadow_feed_instructions_hash: str | None,
    trial: ModelAbTrial,
    env_num_ctx: int,
    catalog: Any,
) -> bool:
    """Scalar-column parity check avoiding full ORM hydration of large text/JSONB columns."""
    if (
        not base_is_current
        or base_trial_id is not None
        or base_status != "completed"
        or not base_model_name
    ):
        return False
    base_canon = canonical_model_name(base_model_name, catalog=catalog)
    eff_base_ctx = base_num_ctx if base_num_ctx is not None else env_num_ctx
    if base_canon != trial.baseline_model or eff_base_ctx != trial.baseline_num_ctx:
        return False
    if base_prompt_config_id != shadow_prompt_config_id:
        return False
    if base_user_prompt_config_id != shadow_user_prompt_config_id:
        return False
    if base_interest_profile_version != shadow_interest_profile_version:
        return False
    return base_feed_instructions_hash == shadow_feed_instructions_hash


def _pair_matches_trial_parity(
    *,
    baseline: ItemEnrichment,
    shadow: ItemEnrichment,
    trial: ModelAbTrial,
    env_num_ctx: int,
    catalog: Any,
) -> bool:
    """Verify baseline is current, matches trial baseline, and has NULL-safe parity with shadow."""
    return _parity_columns_match_trial(
        base_is_current=bool(baseline.is_current),
        base_trial_id=baseline.trial_id,
        base_status=baseline.status,
        base_model_name=baseline.model_name,
        base_num_ctx=baseline.num_ctx,
        base_prompt_config_id=baseline.prompt_config_id,
        base_user_prompt_config_id=baseline.user_prompt_config_id,
        base_interest_profile_version=baseline.interest_profile_version,
        base_feed_instructions_hash=baseline.feed_instructions_hash,
        shadow_prompt_config_id=shadow.prompt_config_id,
        shadow_user_prompt_config_id=shadow.user_prompt_config_id,
        shadow_interest_profile_version=shadow.interest_profile_version,
        shadow_feed_instructions_hash=shadow.feed_instructions_hash,
        trial=trial,
        env_num_ctx=env_num_ctx,
        catalog=catalog,
    )


def _enrichment_to_blind_panel(enr: ItemEnrichment) -> BlindPanelDTO:
    return BlindPanelDTO(
        tldr=enr.tldr,
        takeaways=list(enr.takeaways or []),
        depth_type=enr.depth_type,
        relevance_tier=enr.relevance_tier,
        relevance_rationale=enr.relevance_rationale,
        research_context=enr.research_context,
    )


def _build_item_excerpt(item: Item) -> str:
    raw = (item.extracted_text or "").strip()
    if not raw:
        raw = strip_html_to_plain_text(item.raw_summary or "")
    if len(raw) <= MAX_COMPARE_EXCERPT_CHARS:
        return raw
    return f"{raw[: MAX_COMPARE_EXCERPT_CHARS - 3].rstrip()}..."


async def _load_trial_vote_records(
    session: AsyncSession,
    trial_id: uuid.UUID,
) -> tuple[list[AbVoteRecord], list[AbTrialFeedBreakdown]]:
    """Load ordered vote records and per-feed vote breakdown for a trial."""
    base_alias = sa.orm.aliased(ItemEnrichment)
    cand_alias = sa.orm.aliased(ItemEnrichment)
    stmt = (
        sa.select(
            ModelComparisonVote,
            Feed.id.label("feed_id"),
            Feed.title.label("feed_title"),
            base_alias.relevance_tier.label("baseline_tier"),
            cand_alias.relevance_tier.label("candidate_tier"),
        )
        .join(Item, Item.id == ModelComparisonVote.item_id)
        .join(Feed, Feed.id == Item.feed_id)
        .join(base_alias, base_alias.id == ModelComparisonVote.baseline_enrichment_id)
        .join(cand_alias, cand_alias.id == ModelComparisonVote.candidate_enrichment_id)
        .where(ModelComparisonVote.trial_id == trial_id)
        .order_by(ModelComparisonVote.created_at.asc(), ModelComparisonVote.id.asc())
    )
    rows = (await session.execute(stmt)).all()
    records: list[AbVoteRecord] = []
    per_feed_map: dict[uuid.UUID, dict[str, Any]] = {}
    for vote, feed_id, feed_title, base_tier, cand_tier in rows:
        records.append(
            AbVoteRecord(
                item_id=vote.item_id,
                feed_id=feed_id,
                feed_title=str(feed_title),
                winner=vote.winner,
                better_tier_side=vote.better_tier_side,
                chosen_tier=vote.chosen_tier,
                item_was_read=bool(vote.item_was_read),
                baseline_tier=base_tier,
                candidate_tier=cand_tier,
                created_at=vote.created_at,
            )
        )
        bucket = per_feed_map.setdefault(
            feed_id,
            {
                "feed_id": feed_id,
                "feed_title": str(feed_title),
                "total_votes": 0,
                "candidate_wins": 0,
                "baseline_wins": 0,
                "ties": 0,
                "both_bad": 0,
            },
        )
        bucket["total_votes"] += 1
        if vote.winner == "candidate":
            bucket["candidate_wins"] += 1
        elif vote.winner == "baseline":
            bucket["baseline_wins"] += 1
        elif vote.winner == "tie":
            bucket["ties"] += 1
        elif vote.winner == "both_bad":
            bucket["both_bad"] += 1

    per_feed = [
        AbTrialFeedBreakdown(**b)
        for b in sorted(per_feed_map.values(), key=lambda x: (-x["total_votes"], x["feed_title"]))
    ]
    return records, per_feed


async def _count_trial_pair_stats(
    session: AsyncSession,
    trial: ModelAbTrial,
    *,
    env_num_ctx: int,
    catalog: Any,
) -> tuple[int, int, int]:
    """Return (shadow_completed_count, pending_pairs_count, stale_pairs_count) using scalar columns.

    EV-09: Only selects lightweight parity columns (no tldr/takeaways/extracted_text) and counts
    stale pairs strictly among unvoted pairs so validly voted pairs whose baseline is later
    re-enriched do not inflate stale_pairs_count.
    """
    base_alias = sa.orm.aliased(ItemEnrichment)
    voted_subq = sa.exists(
        sa.select(sa.literal(1))
        .select_from(ModelComparisonVote)
        .where(
            ModelComparisonVote.trial_id == trial.id,
            ModelComparisonVote.item_id == ItemEnrichment.item_id,
        )
    )
    rows = (
        (
            await session.execute(
                sa.select(
                    voted_subq.label("is_voted"),
                    base_alias.is_current.label("b_is_current"),
                    base_alias.trial_id.label("b_trial_id"),
                    base_alias.status.label("b_status"),
                    base_alias.model_name.label("b_model_name"),
                    base_alias.num_ctx.label("b_num_ctx"),
                    base_alias.prompt_config_id.label("b_prompt_id"),
                    base_alias.user_prompt_config_id.label("b_user_prompt_id"),
                    base_alias.interest_profile_version.label("b_profile_ver"),
                    base_alias.feed_instructions_hash.label("b_feed_hash"),
                    ItemEnrichment.prompt_config_id.label("s_prompt_id"),
                    ItemEnrichment.user_prompt_config_id.label("s_user_prompt_id"),
                    ItemEnrichment.interest_profile_version.label("s_profile_ver"),
                    ItemEnrichment.feed_instructions_hash.label("s_feed_hash"),
                )
                .select_from(ItemEnrichment)
                .join(base_alias, base_alias.id == ItemEnrichment.baseline_enrichment_id)
                .where(
                    ItemEnrichment.trial_id == trial.id,
                    ItemEnrichment.status == "completed",
                )
            )
        )
        .mappings()
        .all()
    )

    shadow_completed = len(rows)
    pending = 0
    stale = 0
    for row in rows:
        is_voted = bool(row["is_voted"])
        if is_voted:
            continue
        is_valid = _parity_columns_match_trial(
            base_is_current=bool(row["b_is_current"]),
            base_trial_id=row["b_trial_id"],
            base_status=row["b_status"],
            base_model_name=row["b_model_name"],
            base_num_ctx=row["b_num_ctx"],
            base_prompt_config_id=row["b_prompt_id"],
            base_user_prompt_config_id=row["b_user_prompt_id"],
            base_interest_profile_version=row["b_profile_ver"],
            base_feed_instructions_hash=row["b_feed_hash"],
            shadow_prompt_config_id=row["s_prompt_id"],
            shadow_user_prompt_config_id=row["s_user_prompt_id"],
            shadow_interest_profile_version=row["s_profile_ver"],
            shadow_feed_instructions_hash=row["s_feed_hash"],
            trial=trial,
            env_num_ctx=env_num_ctx,
            catalog=catalog,
        )
        if is_valid:
            pending += 1
        else:
            stale += 1
    return shadow_completed, pending, stale


async def build_ab_trial_report(
    session: AsyncSession,
    trial: ModelAbTrial,
    *,
    env_settings: Settings,
) -> AbTrialReport:
    """Build full AbTrialReport JSON shared by API and `smartrss eval ab-report` CLI."""
    catalog = load_catalog()
    votes, per_feed = await _load_trial_vote_records(session, trial.id)
    shadow_cnt, pending_cnt, stale_cnt = await _count_trial_pair_stats(
        session,
        trial,
        env_num_ctx=env_settings.llm_num_ctx,
        catalog=catalog,
    )
    summary = compute_ab_trial_summary(votes)
    unread_votes = [v for v in votes if not v.item_was_read]
    unread_summary = compute_ab_trial_summary(unread_votes)
    return AbTrialReport(
        schema_version=AB_REPORT_SCHEMA_VERSION,
        trial_id=trial.id,
        trial_name=trial.name,
        status=trial.status,
        baseline_model=trial.baseline_model,
        baseline_num_ctx=trial.baseline_num_ctx,
        candidate_model=trial.candidate_model,
        candidate_num_ctx=trial.candidate_num_ctx,
        shadow_completed_count=shadow_cnt,
        pending_pairs_count=pending_cnt,
        stale_pairs_count=stale_cnt,
        summary=summary,
        unread_only_summary=unread_summary,
        per_feed=per_feed,
        votes=votes,
        generated_at=datetime.now(UTC),
    )


async def _trial_to_dto(
    session: AsyncSession,
    trial: ModelAbTrial,
    *,
    env_num_ctx: int,
    catalog: Any,
) -> AbTrialDTO:
    votes, _ = await _load_trial_vote_records(session, trial.id)
    shadow_cnt, pending_cnt, stale_cnt = await _count_trial_pair_stats(
        session,
        trial,
        env_num_ctx=env_num_ctx,
        catalog=catalog,
    )
    return AbTrialDTO(
        id=trial.id,
        name=trial.name,
        status=trial.status,
        baseline_model=trial.baseline_model,
        baseline_num_ctx=trial.baseline_num_ctx,
        candidate_model=trial.candidate_model,
        candidate_num_ctx=trial.candidate_num_ctx,
        daily_shadow_quota=trial.daily_shadow_quota,
        queue_pause_threshold=trial.queue_pause_threshold,
        consecutive_failures=trial.consecutive_failures,
        pause_reason=trial.pause_reason,
        notes=trial.notes,
        started_at=trial.started_at,
        ended_at=trial.ended_at,
        created_at=trial.created_at,
        updated_at=trial.updated_at,
        shadow_completed_count=shadow_cnt,
        pending_pairs_count=pending_cnt,
        stale_pairs_count=stale_cnt,
        votes_summary=compute_ab_trial_summary(votes),
    )


@router.get("/trials", response_model=ListAbTrialsResponse)
async def list_trials(
    request: Request,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ListAbTrialsResponse:
    """List blind A/B trials ordered by created_at DESC with pair & vote summaries."""
    env_settings: Settings = request.app.state.settings
    catalog = load_catalog()
    trials = list(
        (
            await session.execute(
                sa.select(ModelAbTrial).order_by(
                    ModelAbTrial.created_at.desc(), ModelAbTrial.id.desc()
                )
            )
        )
        .scalars()
        .all()
    )
    dtos = [
        await _trial_to_dto(
            session,
            tr,
            env_num_ctx=env_settings.llm_num_ctx,
            catalog=catalog,
        )
        for tr in trials
    ]
    return ListAbTrialsResponse(trials=dtos)


@router.post("/trials", response_model=AbTrialDTO, status_code=status.HTTP_201_CREATED)
async def create_trial(
    body: CreateAbTrialRequest,
    request: Request,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    llm_adapter: LLMAdapter = Depends(get_llm_adapter),
) -> AbTrialDTO:
    """Start a new blind A/B trial using two-phase C1/MC-01 installed & fit validation."""
    env_settings: Settings = request.app.state.settings
    cand_raw = body.candidate_model.strip()
    if not cand_raw or ".." in cand_raw:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "validation_error", "message": "Invalid candidate_model"},
        )
    try:
        clean_notes = sanitize_audit_notes(body.notes)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "validation_error", "message": str(exc)},
        ) from exc

    # Phase 1: Snapshot app_settings & active prompt floor, then close read tx BEFORE I/O (C1)
    snap_row = await session.get(AppSettings, 1)
    snap_chat_model = snap_row.llm_chat_model if snap_row is not None else None
    snap_num_ctx = snap_row.llm_num_ctx if snap_row is not None else None
    snap_clustering = snap_row.clustering_enabled if snap_row is not None else True
    snap_audio = snap_row.audio_enabled if snap_row is not None else True
    prompt_inputs = await _snapshot_active_prompt_inputs(session)
    await session.rollback()

    snap_obj = SimpleNamespace(
        llm_chat_model=snap_chat_model,
        llm_num_ctx=snap_num_ctx,
        clustering_enabled=snap_clustering,
        audio_enabled=snap_audio,
    )
    catalog = load_catalog()
    server_n_ctx = getattr(llm_adapter, "server_n_ctx", None)
    baseline_eff_phase1 = resolve_effective_llm_config(
        snap_obj,
        env_settings,
        catalog=catalog,
        server_n_ctx=server_n_ctx if isinstance(server_n_ctx, int) else None,
    )
    target_cand_ctx = (
        int(body.candidate_num_ctx)
        if body.candidate_num_ctx is not None
        else baseline_eff_phase1.num_ctx
    )

    try:
        cand_eff, _fit, _budget_src, catalog = await _validate_candidate_against_runtime(
            target_chat_model=cand_raw,
            target_num_ctx=target_cand_ctx,
            app_settings_snapshot=snap_obj,
            llm_adapter=llm_adapter,
            env_settings=env_settings,
            confirm_fit=body.confirm_fit,
            sysfs_root=None,
            prompt_inputs=prompt_inputs,
        )
    except (
        LLMConfigConfirmationRequiredError,
        LLMConfigRuntimeUnavailableError,
        LLMConfigValidationError,
    ) as exc:
        _raise_config_error(exc)

    # Phase 2: Lock app_settings FOR SHARE, verify baseline didn't change concurrently (C1, ME-15)
    locked_app = (
        await session.execute(
            sa.select(AppSettings).where(AppSettings.id == 1).with_for_update(read=True)
        )
    ).scalar_one_or_none()
    cur_raw_model = locked_app.llm_chat_model if locked_app is not None else None
    cur_raw_ctx = locked_app.llm_num_ctx if locked_app is not None else None
    if (cur_raw_model, cur_raw_ctx) != (snap_chat_model, snap_num_ctx):
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "config_changed",
                "message": "Active LLM configuration changed concurrently; retry creating trial",
            },
        )

    baseline_eff = resolve_effective_llm_config(
        locked_app,
        env_settings,
        catalog=catalog,
        server_n_ctx=cand_eff.server_n_ctx,
    )
    base_canon = canonical_model_name(baseline_eff.chat_model, catalog=catalog)
    cand_canon = canonical_model_name(cand_eff.chat_model, catalog=catalog)
    if (base_canon, baseline_eff.num_ctx) == (cand_canon, cand_eff.num_ctx):
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "same_model_and_ctx",
                "message": (
                    f"Candidate '{cand_canon}' @ {cand_eff.num_ctx} matches active baseline "
                    f"'{base_canon}' @ {baseline_eff.num_ctx}"
                ),
            },
        )

    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    trial_name = (
        body.name.strip() if body.name and body.name.strip() else f"{base_canon} vs {cand_canon}"
    )[:200]
    trial = ModelAbTrial(
        id=uuid.uuid4(),
        name=trial_name,
        status="active",
        baseline_model=base_canon,
        baseline_num_ctx=baseline_eff.num_ctx,
        candidate_model=cand_canon,
        candidate_num_ctx=cand_eff.num_ctx,
        daily_shadow_quota=body.daily_shadow_quota,
        queue_pause_threshold=body.queue_pause_threshold,
        consecutive_failures=0,
        pause_reason=None,
        order_salt=secrets.token_hex(32),
        notes=clean_notes,
        started_at=db_now,
        ended_at=None,
        created_at=db_now,
        updated_at=db_now,
    )
    session.add(trial)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "trial_already_active",
                "message": "Another blind A/B trial is already active; pause or complete it first",
            },
        ) from exc

    await session.refresh(trial)
    return await _trial_to_dto(
        session,
        trial,
        env_num_ctx=env_settings.llm_num_ctx,
        catalog=catalog,
    )


@router.patch("/trials/{trial_id}", response_model=AbTrialDTO)
async def patch_trial(
    trial_id: uuid.UUID,
    body: PatchAbTrialRequest,
    request: Request,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
    llm_adapter: LLMAdapter = Depends(get_llm_adapter),
) -> AbTrialDTO:
    """Pause, resume, complete, cancel, or tune quotas on a blind A/B trial (ME-02)."""
    env_settings: Settings = request.app.state.settings
    catalog = load_catalog()

    # Lock order: app_settings (FOR SHARE) -> model_ab_trials (FOR UPDATE) -> jobs (C10)
    locked_app = (
        await session.execute(
            sa.select(AppSettings).where(AppSettings.id == 1).with_for_update(read=True)
        )
    ).scalar_one_or_none()
    trial = (
        await session.execute(
            sa.select(ModelAbTrial).where(ModelAbTrial.id == trial_id).with_for_update()
        )
    ).scalar_one_or_none()
    if trial is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "trial_not_found", "message": "Blind A/B trial not found"},
        )

    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

    if body.daily_shadow_quota is not None:
        trial.daily_shadow_quota = body.daily_shadow_quota
    if body.queue_pause_threshold is not None:
        trial.queue_pause_threshold = body.queue_pause_threshold
    if body.notes is not None:
        try:
            trial.notes = sanitize_audit_notes(body.notes)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"code": "validation_error", "message": str(exc)},
            ) from exc

    if body.status is not None and body.status != trial.status:
        if trial.status in ("completed", "cancelled"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "trial_closed",
                    "message": f"Trial is already {trial.status} and cannot change status",
                },
            )
        if body.status == "active":
            server_n_ctx = getattr(llm_adapter, "server_n_ctx", None)
            eff = resolve_effective_llm_config(
                locked_app,
                env_settings,
                catalog=catalog,
                server_n_ctx=server_n_ctx if isinstance(server_n_ctx, int) else None,
            )
            eff_canon = canonical_model_name(eff.chat_model, catalog=catalog)
            base_model = trial.baseline_model
            base_ctx = trial.baseline_num_ctx
            if (eff_canon, eff.num_ctx) != (base_model, base_ctx):
                await session.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "baseline_mismatch",
                        "message": (
                            f"Cannot resume trial: active model is '{eff_canon}' @ {eff.num_ctx}, "
                            f"but trial baseline is '{base_model}' @ {base_ctx}"
                        ),
                    },
                )
            trial.status = "active"
            trial.consecutive_failures = 0
            trial.pause_reason = None
        else:
            trial.status = body.status
            if body.status in ("completed", "cancelled"):
                trial.ended_at = db_now
            elif body.status == "paused" and not trial.pause_reason:
                trial.pause_reason = "paused_by_user"
            await session.execute(
                sa.delete(Job).where(
                    Job.job_type == SHADOW_ENRICH_JOB_TYPE,
                    Job.status == "queued",
                    Job.dedupe_key.like(f"shadow:{trial.id}:%"),
                )
            )

    trial.updated_at = db_now
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "trial_already_active",
                "message": "Another blind A/B trial is already active",
            },
        ) from exc

    await session.refresh(trial)
    return await _trial_to_dto(
        session,
        trial,
        env_num_ctx=env_settings.llm_num_ctx,
        catalog=catalog,
    )


@router.get("/trials/{trial_id}/next", response_model=NextBlindPairResponse)
async def get_next_blind_pair(
    trial_id: uuid.UUID,
    request: Request,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> NextBlindPairResponse:
    """Return the next eligible unvoted blind pair (unread-first, stripped DTO, pair_token)."""
    env_settings: Settings = request.app.state.settings
    catalog = load_catalog()
    trial = await session.get(ModelAbTrial, trial_id)
    if trial is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "trial_not_found", "message": "Blind A/B trial not found"},
        )

    votes, _ = await _load_trial_vote_records(session, trial.id)
    summary = compute_ab_trial_summary(votes)
    unread_summary = compute_ab_trial_summary([v for v in votes if not v.item_was_read])

    # EV-09: Select only IDs + lightweight parity columns with bounded LIMIT, then hydrate ONLY
    # the single chosen (shadow, baseline, item, feed) pair (never loading extracted_text for all).
    base_alias = sa.orm.aliased(ItemEnrichment)
    voted_subq = sa.exists(
        sa.select(sa.literal(1))
        .select_from(ModelComparisonVote)
        .where(
            ModelComparisonVote.trial_id == trial.id,
            ModelComparisonVote.item_id == ItemEnrichment.item_id,
        )
    )
    light_rows = (
        (
            await session.execute(
                sa.select(
                    ItemEnrichment.id.label("shadow_id"),
                    base_alias.id.label("base_id"),
                    Item.id.label("item_id"),
                    base_alias.is_current.label("b_is_current"),
                    base_alias.trial_id.label("b_trial_id"),
                    base_alias.status.label("b_status"),
                    base_alias.model_name.label("b_model_name"),
                    base_alias.num_ctx.label("b_num_ctx"),
                    base_alias.prompt_config_id.label("b_prompt_id"),
                    base_alias.user_prompt_config_id.label("b_user_prompt_id"),
                    base_alias.interest_profile_version.label("b_profile_ver"),
                    base_alias.feed_instructions_hash.label("b_feed_hash"),
                    ItemEnrichment.prompt_config_id.label("s_prompt_id"),
                    ItemEnrichment.user_prompt_config_id.label("s_user_prompt_id"),
                    ItemEnrichment.interest_profile_version.label("s_profile_ver"),
                    ItemEnrichment.feed_instructions_hash.label("s_feed_hash"),
                )
                .select_from(ItemEnrichment)
                .join(base_alias, base_alias.id == ItemEnrichment.baseline_enrichment_id)
                .join(Item, Item.id == ItemEnrichment.item_id)
                .where(
                    ItemEnrichment.trial_id == trial.id,
                    ItemEnrichment.status == "completed",
                    sa.not_(voted_subq),
                )
                .order_by(
                    sa.case((Item.state == "unread", 0), else_=1).asc(),
                    ItemEnrichment.created_at.desc(),
                    Item.id.desc(),
                )
                .limit(500)
            )
        )
        .mappings()
        .all()
    )

    first_ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID] | None = None
    pending_count = 0
    stale_count = 0
    for r in light_rows:
        if _parity_columns_match_trial(
            base_is_current=bool(r["b_is_current"]),
            base_trial_id=r["b_trial_id"],
            base_status=r["b_status"],
            base_model_name=r["b_model_name"],
            base_num_ctx=r["b_num_ctx"],
            base_prompt_config_id=r["b_prompt_id"],
            base_user_prompt_config_id=r["b_user_prompt_id"],
            base_interest_profile_version=r["b_profile_ver"],
            base_feed_instructions_hash=r["b_feed_hash"],
            shadow_prompt_config_id=r["s_prompt_id"],
            shadow_user_prompt_config_id=r["s_user_prompt_id"],
            shadow_interest_profile_version=r["s_profile_ver"],
            shadow_feed_instructions_hash=r["s_feed_hash"],
            trial=trial,
            env_num_ctx=env_settings.llm_num_ctx,
            catalog=catalog,
        ):
            pending_count += 1
            if first_ids is None:
                first_ids = (r["shadow_id"], r["base_id"], r["item_id"])
        else:
            stale_count += 1

    if first_ids is None:
        return NextBlindPairResponse(
            pair=None,
            pending_pairs_count=0,
            stale_pairs_count=stale_count,
            summary=summary,
            unread_only_summary=unread_summary,
        )

    shadow_id, baseline_id, item_id = first_ids
    hydrated = (
        await session.execute(
            sa.select(ItemEnrichment, base_alias, Item, Feed)
            .select_from(ItemEnrichment)
            .join(base_alias, base_alias.id == baseline_id)
            .join(Item, Item.id == item_id)
            .join(Feed, Feed.id == Item.feed_id)
            .where(ItemEnrichment.id == shadow_id)
        )
    ).one()
    shadow, baseline, item, feed = hydrated
    order = compute_blind_order(trial.order_salt, item.id)
    pair_token = compute_pair_token(
        trial.order_salt,
        trial_id=trial.id,
        item_id=item.id,
        baseline_enrichment_id=baseline.id,
        candidate_enrichment_id=shadow.id,
    )
    base_panel = _enrichment_to_blind_panel(baseline)
    cand_panel = _enrichment_to_blind_panel(shadow)
    panel_a, panel_b = (
        (base_panel, cand_panel) if order == "baseline_first" else (cand_panel, base_panel)
    )

    return NextBlindPairResponse(
        pair=BlindPairDTO(
            item_id=item.id,
            feed_id=feed.id,
            feed_title=feed.title,
            title=item.title,
            raw_url=item.raw_url,
            canonical_url=item.canonical_url,
            published_at=item.published_at,
            item_state=item.state,
            excerpt=_build_item_excerpt(item),
            pair_token=pair_token,
            panel_a=panel_a,
            panel_b=panel_b,
        ),
        pending_pairs_count=pending_count,
        stale_pairs_count=stale_count,
        summary=summary,
        unread_only_summary=unread_summary,
    )


@router.post("/trials/{trial_id}/votes", response_model=SubmitAbVoteResponse)
async def submit_vote(
    trial_id: uuid.UUID,
    body: SubmitAbVoteRequest,
    request: Request,
    device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> SubmitAbVoteResponse:
    """Record a blind A/B preference vote + optional ME-03 tier-pick feedback and reveal models."""
    env_settings: Settings = request.app.state.settings
    catalog = load_catalog()

    # Lock order: items (FOR UPDATE) -> model_ab_trials (FOR SHARE) -> feedback -> sync_state (C10)
    item = (
        await session.execute(sa.select(Item).where(Item.id == body.item_id).with_for_update())
    ).scalar_one_or_none()
    trial = (
        await session.execute(
            sa.select(ModelAbTrial).where(ModelAbTrial.id == trial_id).with_for_update(read=True)
        )
    ).scalar_one_or_none()

    if trial is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "trial_not_found", "message": "Blind A/B trial not found"},
        )
    if trial.status in ("completed", "cancelled"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "trial_closed",
                "message": f"Cannot vote on a {trial.status} trial",
            },
        )
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "item_not_found", "message": "Item not found"},
        )

    shadow = (
        await session.execute(
            sa.select(ItemEnrichment).where(
                ItemEnrichment.trial_id == trial.id,
                ItemEnrichment.item_id == item.id,
                ItemEnrichment.status == "completed",
            )
        )
    ).scalar_one_or_none()
    if shadow is None or shadow.baseline_enrichment_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "pair_changed", "message": "Comparison pair no longer available"},
        )

    baseline = await session.get(ItemEnrichment, shadow.baseline_enrichment_id)
    if baseline is None or not _pair_matches_trial_parity(
        baseline=baseline,
        shadow=shadow,
        trial=trial,
        env_num_ctx=env_settings.llm_num_ctx,
        catalog=catalog,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "pair_changed",
                "message": "Item baseline enrichment changed after pair was loaded; refresh pair",
            },
        )

    expected_token = compute_pair_token(
        trial.order_salt,
        trial_id=trial.id,
        item_id=item.id,
        baseline_enrichment_id=baseline.id,
        candidate_enrichment_id=shadow.id,
    )
    if not hmac.compare_digest(expected_token, body.pair_token):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "pair_changed",
                "message": "Comparison pair token mismatch; refresh pair",
            },
        )

    order = compute_blind_order(trial.order_salt, item.id)

    def _side_for_ab(choice_ab: Literal["a", "b"]) -> Literal["baseline", "candidate"]:
        if order == "baseline_first":
            return "baseline" if choice_ab == "a" else "candidate"
        return "candidate" if choice_ab == "a" else "baseline"

    winner: Literal["baseline", "candidate", "tie", "both_bad"]
    if body.choice == "a":
        winner = _side_for_ab("a")
    elif body.choice == "b":
        winner = _side_for_ab("b")
    elif body.choice == "same":
        winner = "tie"
    else:
        winner = "both_bad"

    better_tier_side: Literal["baseline", "candidate", "same"] | None = None
    if body.better_tier_choice == "a":
        better_tier_side = _side_for_ab("a")
    elif body.better_tier_choice == "b":
        better_tier_side = _side_for_ab("b")
    elif body.better_tier_choice == "same":
        better_tier_side = "same"

    # Resolve tier-pick feedback (ME-03)
    panel_a_tier = baseline.relevance_tier if order == "baseline_first" else shadow.relevance_tier
    panel_b_tier = shadow.relevance_tier if order == "baseline_first" else baseline.relevance_tier

    resolved_tier: int | None = None
    if body.chosen_tier is not None:
        resolved_tier = body.chosen_tier
    elif body.better_tier_choice == "a" and panel_a_tier is not None:
        resolved_tier = panel_a_tier
    elif body.better_tier_choice == "b" and panel_b_tier is not None:
        resolved_tier = panel_b_tier
    elif (
        body.better_tier_choice == "same"
        and panel_a_tier is not None
        and panel_a_tier == panel_b_tier
    ):
        resolved_tier = panel_a_tier

    clean_notes: str | None = None
    if body.notes is not None:
        try:
            stripped = sanitize_audit_notes(body.notes)
            clean_notes = stripped or None
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"code": "validation_error", "message": str(exc)},
            ) from exc

    db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    vote_row = ModelComparisonVote(
        id=uuid.uuid4(),
        trial_id=trial.id,
        item_id=item.id,
        baseline_enrichment_id=baseline.id,
        candidate_enrichment_id=shadow.id,
        presented_order=order,
        winner=winner,
        better_tier_side=better_tier_side,
        chosen_tier=resolved_tier if body.chosen_tier is not None else None,
        item_was_read=(item.state == "read"),
        feedback_event_id=None,
        device_id=device.id,
        notes=clean_notes,
        created_at=db_now,
    )
    session.add(vote_row)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "already_voted", "message": "Vote already recorded for this item"},
        ) from exc

    recorded_feedback_type: Literal["thumbs_up", "thumbs_down"] | None = None
    feedback_skip_reason: str | None = None
    if resolved_tier is not None:
        existing_vote = await load_winning_vote_event_for_item(session, item.id)
        if existing_vote is not None and existing_vote.feedback_type in (
            "thumbs_up",
            "thumbs_down",
        ):
            feedback_skip_reason = "existing_item_vote_preserved"
        else:
            fb_type: Literal["thumbs_up", "thumbs_down"] = (
                "thumbs_up" if resolved_tier >= 3 else "thumbs_down"
            )
            event_id, _dto = await record_item_feedback_online(
                session,
                item_id=item.id,
                feedback_type=fb_type,
                reason_text=f"ab_compare:trial={trial.id}:tier={resolved_tier}",
                device_id=device.id,
            )
            vote_row.feedback_event_id = event_id
            recorded_feedback_type = fb_type

    await session.commit()

    votes, _ = await _load_trial_vote_records(session, trial.id)
    summary = compute_ab_trial_summary(votes)
    unread_summary = compute_ab_trial_summary([v for v in votes if not v.item_was_read])

    if order == "baseline_first":
        panel_a_model, panel_b_model = trial.baseline_model, trial.candidate_model
        panel_a_ctx, panel_b_ctx = trial.baseline_num_ctx, trial.candidate_num_ctx
    else:
        panel_a_model, panel_b_model = trial.candidate_model, trial.baseline_model
        panel_a_ctx, panel_b_ctx = trial.candidate_num_ctx, trial.baseline_num_ctx

    return SubmitAbVoteResponse(
        vote_id=vote_row.id,
        item_id=item.id,
        presented_order=order,
        winner=winner,
        panel_a_model=panel_a_model,
        panel_b_model=panel_b_model,
        panel_a_num_ctx=panel_a_ctx,
        panel_b_num_ctx=panel_b_ctx,
        recorded_feedback_type=recorded_feedback_type,
        feedback_skip_reason=feedback_skip_reason,
        summary=summary,
        unread_only_summary=unread_summary,
    )


@router.get("/trials/{trial_id}/report", response_model=AbTrialReport)
async def get_trial_report(
    trial_id: uuid.UUID,
    request: Request,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> AbTrialReport:
    """Return full AbTrialReport JSON including all-votes and unread-only Wilson CIs."""
    env_settings: Settings = request.app.state.settings
    trial = await session.get(ModelAbTrial, trial_id)
    if trial is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "trial_not_found", "message": "Blind A/B trial not found"},
        )
    return await build_ab_trial_report(session, trial, env_settings=env_settings)
