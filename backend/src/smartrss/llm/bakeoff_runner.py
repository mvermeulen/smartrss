"""Zero-mutation Milestone 1l stratified bake-off exporter, runner, and HHEM scorer.

Critical module (>= 90% branch+line coverage gate, 1l §4, §5.2, §10.1).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss.config import Settings, get_settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    InterestProfile,
    Item,
    ItemEnrichment,
    ItemTranscript,
    ModelComparisonVote,
    PromptConfig,
    ResearchSource,
    StageMetric,
)
from smartrss.domain.audio import compute_next_timestamp_map, slice_transcript_window
from smartrss.domain.bakeoff import (
    BAKEOFF_SCHEMA_VERSION,
    BakeoffBaselineSnapshot,
    BakeoffCalibrationExample,
    BakeoffCase,
    BakeoffCaseResult,
    BakeoffDataset,
    BakeoffDigestEntryInput,
    BakeoffModelRun,
    BakeoffPassSummary,
    BakeoffPromptsSnapshot,
    BakeoffProvenance,
    BakeoffReport,
    DailyVolumeSnapshot,
    HhemItemScore,
    HhemModelSummary,
    aggregate_hhem_item_scores,
    build_hhem_source_text,
    check_digest_id_contract,
    chunk_source_for_hhem,
    compute_bakeoff_pass_summary,
    compute_tier_agreement,
    detect_invented_urls,
    select_stratified_bakeoff_cases,
    summarize_hhem_scores,
)
from smartrss.domain.evaluation import EvalResearchSource, text_sha256
from smartrss.domain.feedback import DEFAULT_CALIBRATION_MAX_EXAMPLES, select_calibration_examples
from smartrss.domain.llm_catalog import (
    CatalogFile,
    ThinkingMode,
    canonical_model_name,
    load_catalog,
)
from smartrss.domain.llm_config import (
    detect_gpu_budget_gib,
    detect_sysfs_vram_plus_gtt_used_gib,
    resolve_effective_llm_config,
)
from smartrss.feedback.service import (
    load_active_feed_instruction_texts,
    load_calibration_candidates,
)
from smartrss.llm.adapter import (
    LLMAdapter,
    LLMCallMetrics,
    LLMContextLengthError,
    LLMContextTruncatedError,
)
from smartrss.llm.eval_runner import (
    LOCK_POLL_INTERVAL_SECONDS,
    _acquire_llm_slot_with_wait,
    _call_adapter_with_overflow_recovery,
)
from smartrss.llm.hhem_client import HhemClient
from smartrss.llm.profiles import normalize_ollama_model_tag
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    CalibrationExamplePromptInput,
    DigestEntryPromptInput,
    build_digest_entries_prompt,
    compute_context_scaled_budgets,
)
from smartrss.worker.llm_slot import load_effective_llm_config

logger = logging.getLogger(__name__)

MAX_RAW_SUMMARY_EXPORT_CHARS = 32_768
MIN_ARTICLE_EXTRACTED_CHARS = 400
MIN_ARTICLE_SUMMARY_CHARS = 200
DEFAULT_BAKEOFF_VOLUME_WINDOW_DAYS = 14


class BakeoffValidationError(ValueError):
    """Raised when bake-off inputs violate 1l pre-flight invariants (CLI exit 2)."""


def compute_max_extracted_chars(supported_max_num_ctx: int) -> int:
    """Scale exported article char cap to supported_max_num_ctx (1l ME-08)."""
    budgets = compute_context_scaled_budgets(supported_max_num_ctx)
    return max(24_000, budgets.max_article_content_tokens * 5)


async def load_prompts_snapshot(session: AsyncSession) -> BakeoffPromptsSnapshot:
    """Snapshot active enrichment_system, enrichment_user, and InterestProfile (ME-07)."""
    rows = list(
        (
            await session.execute(
                sa.select(PromptConfig).where(
                    PromptConfig.is_active.is_(True),
                    PromptConfig.name.in_(("enrichment_system", "enrichment_user")),
                )
            )
        )
        .scalars()
        .all()
    )
    by_name = {r.name: r for r in rows}
    sys_row = by_name.get("enrichment_system")
    usr_row = by_name.get("enrichment_user")
    sys_tmpl = sys_row.template_text if sys_row is not None else DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE
    usr_tmpl = usr_row.template_text if usr_row is not None else DEFAULT_ENRICHMENT_USER_TEMPLATE

    ip_row = (
        await session.execute(sa.select(InterestProfile).where(InterestProfile.is_active.is_(True)))
    ).scalar_one_or_none()
    ip_md = ip_row.profile_markdown if ip_row is not None else ""
    ip_ver = ip_row.version if ip_row is not None else None

    return BakeoffPromptsSnapshot(
        system_prompt_id=sys_row.id if sys_row is not None else None,
        system_prompt_sha256=text_sha256(sys_tmpl),
        system_template=sys_tmpl,
        user_prompt_id=usr_row.id if usr_row is not None else None,
        user_prompt_sha256=text_sha256(usr_tmpl),
        user_template=usr_tmpl,
        interest_profile_version=ip_ver,
        interest_profile_sha256=text_sha256(ip_md),
        interest_profile_markdown=ip_md,
    )


async def measure_daily_volume_snapshot(
    session: AsyncSession,
    *,
    window_days: int = DEFAULT_BAKEOFF_VOLUME_WINDOW_DAYS,
) -> DailyVolumeSnapshot:
    """Measure production daily enrichment & whisper volume from stage_metrics (ME-04)."""
    eff_days = max(1, int(window_days))
    cutoff = datetime.now(UTC) - timedelta(days=eff_days)
    rows = (
        await session.execute(
            sa.select(
                StageMetric.job_type,
                sa.func.count().label("cnt"),
                sa.func.coalesce(sa.func.sum(StageMetric.duration_ms), 0).label("sum_ms"),
            )
            .where(
                StageMetric.created_at >= cutoff,
                StageMetric.status == "ok",
                StageMetric.job_type.in_(
                    ("enrich_item", "enrich_digest_entries", "transcribe_audio")
                ),
            )
            .group_by(StageMetric.job_type)
        )
    ).all()

    counts: dict[str, int] = {}
    sums_ms: dict[str, int] = {}
    for row in rows:
        counts[str(row.job_type)] = int(row.cnt or 0)
        sums_ms[str(row.job_type)] = int(row.sum_ms or 0)

    items_per_day = round(counts.get("enrich_item", 0) / float(eff_days), 4)
    digests_per_day = round(counts.get("enrich_digest_entries", 0) / float(eff_days), 4)
    transcriber_min_per_day = round(
        (sums_ms.get("transcribe_audio", 0) / 60_000.0) / float(eff_days),
        4,
    )
    return DailyVolumeSnapshot(
        window_days=eff_days,
        items_per_day=max(0.0, items_per_day),
        digests_per_day=max(0.0, digests_per_day),
        transcriber_gpu_minutes_per_day=max(0.0, transcriber_min_per_day),
    )


async def export_bakeoff_dataset(
    session: AsyncSession,
    *,
    env_settings: Settings | None = None,
    article_target: int = 50,
    digest_target: int = 10,
    max_per_feed: int = 3,
    days: int = 30,
    seed: int = 42,
    calibration_mode: Literal["production", "off"] = "production",
    max_num_ctx: int | None = None,
    include_trial_id: uuid.UUID | None = None,
    volume_window_days: int = DEFAULT_BAKEOFF_VOLUME_WINDOW_DAYS,
) -> BakeoffDataset:
    """Export stratified zero-label BakeoffDataset with frozen prompts & calibration."""
    cfg = env_settings or get_settings()
    eff_cfg = await load_effective_llm_config(session, cfg)
    supported_max_ctx = int(max_num_ctx) if max_num_ctx is not None else int(eff_cfg.num_ctx)
    if supported_max_ctx < 2048:
        raise BakeoffValidationError(f"max_num_ctx ({supported_max_ctx}) must be >= 2048")
    max_extracted_chars = compute_max_extracted_chars(supported_max_ctx)

    prompts_snapshot = await load_prompts_snapshot(session)
    daily_volume = await measure_daily_volume_snapshot(session, window_days=volume_window_days)

    app_settings = await session.get(AppSettings, 1)
    pad_s = (
        int(app_settings.audio_transcript_window_pad_seconds) if app_settings is not None else 10
    )
    max_words = (
        int(app_settings.audio_transcript_window_max_words) if app_settings is not None else 900
    )

    pinned_item_ids: list[uuid.UUID] = []
    if include_trial_id is not None:
        seed_rows = (
            (
                await session.execute(
                    sa.select(ModelComparisonVote.item_id)
                    .where(ModelComparisonVote.trial_id == include_trial_id)
                    .order_by(ModelComparisonVote.created_at.asc(), ModelComparisonVote.id.asc())
                )
            )
            .scalars()
            .all()
        )
        pinned_item_ids = list(dict.fromkeys(seed_rows))

    cutoff = datetime.now(UTC) - timedelta(days=max(1, int(days)))
    pool_filter = sa.and_(
        Feed.status == "active",
        Item.fetched_at >= cutoff,
    )
    if pinned_item_ids:
        pool_filter = sa.or_(pool_filter, Item.id.in_(pinned_item_ids))

    stmt = (
        sa.select(Item, Feed, ItemEnrichment)
        .join(Feed, Feed.id == Item.feed_id)
        .join(
            ItemEnrichment,
            sa.and_(
                ItemEnrichment.item_id == Item.id,
                ItemEnrichment.is_current.is_(True),
                ItemEnrichment.trial_id.is_(None),
            ),
        )
        .where(
            ItemEnrichment.status == "completed",
            pool_filter,
        )
        .order_by(Item.fetched_at.desc(), Item.id.desc())
        .limit(max(500, (article_target + digest_target) * 12))
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return BakeoffDataset(
            schema_version=BAKEOFF_SCHEMA_VERSION,
            exported_at=datetime.now(UTC),
            source="database",
            seed=seed,
            calibration_mode=calibration_mode,
            supported_max_num_ctx=supported_max_ctx,
            max_extracted_chars=max_extracted_chars,
            prompts_snapshot=prompts_snapshot,
            measured_daily_volume=daily_volume,
            cases=[],
        )

    item_ids = [r[0].id for r in rows]
    feed_ids = list({r[1].id for r in rows})

    rs_rows = (
        (
            await session.execute(
                sa.select(ResearchSource)
                .where(
                    ResearchSource.item_id.in_(item_ids),
                    ResearchSource.entry_id.is_(None),
                    ResearchSource.fetch_status == "ok",
                )
                .order_by(ResearchSource.created_at.asc(), ResearchSource.id.asc())
            )
        )
        .scalars()
        .all()
    )
    rs_by_item: dict[uuid.UUID, list[EvalResearchSource]] = {}
    for rs in rs_rows:
        if rs.extracted_excerpt and rs.extracted_excerpt.strip():
            rs_by_item.setdefault(rs.item_id, []).append(
                EvalResearchSource(
                    source_url=rs.source_url,
                    source_type=rs.source_type,
                    title=rs.title,
                    page_count=rs.page_count,
                    excerpt=rs.extracted_excerpt,
                )
            )

    tr_rows = (
        (
            await session.execute(
                sa.select(ItemTranscript).where(
                    ItemTranscript.item_id.in_(item_ids),
                    ItemTranscript.is_current.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    tr_by_item: dict[uuid.UUID, list[dict[str, Any]]] = {
        tr.item_id: (tr.segments if isinstance(tr.segments, list) else []) for tr in tr_rows
    }

    feed_notes_by_id: dict[uuid.UUID, list[str]] = {}
    for fid in feed_ids:
        feed_notes_by_id[fid] = await load_active_feed_instruction_texts(session, fid)

    candidate_cases: list[BakeoffCase] = []
    for item, feed, enr in rows:
        raw_content_kind: Literal["article", "digest", "podcast"] = (
            feed.content_kind  # type: ignore[assignment]
            if feed.content_kind in ("article", "digest", "podcast")
            else "article"
        )
        digest_inputs: list[BakeoffDigestEntryInput] = []
        digest_entry_tiers: dict[str, int] = {}

        if raw_content_kind in ("digest", "podcast") and isinstance(enr.digest_entries, list):
            segments = tr_by_item.get(item.id, [])
            next_ts_map = compute_next_timestamp_map(enr.digest_entries) if segments else {}
            for entry in enr.digest_entries:
                if not isinstance(entry, dict) or entry.get("sponsored"):
                    continue
                eid = str(entry.get("entry_id") or "").strip()
                headline = str(entry.get("headline") or "").strip()
                if not eid or not headline:
                    continue
                raw_links = entry.get("links")
                domains = [
                    str(lk.get("domain")).strip()
                    for lk in (raw_links if isinstance(raw_links, list) else [])
                    if isinstance(lk, dict) and str(lk.get("domain") or "").strip()
                ]
                ts_raw = entry.get("timestamp_seconds")
                ts_int = int(ts_raw) if isinstance(ts_raw, int) else None
                tr_win = ""
                if ts_int is not None and segments:
                    tr_win = slice_transcript_window(
                        segments,
                        timestamp_seconds=ts_int,
                        next_timestamp_seconds=next_ts_map.get(eid),
                        pad_seconds=pad_s,
                        max_words=max_words,
                    )
                digest_inputs.append(
                    BakeoffDigestEntryInput(
                        entry_id=eid,
                        section=entry.get("section"),
                        headline=headline,
                        source_excerpt=str(entry.get("source_excerpt") or ""),
                        link_domains=domains,
                        timestamp_seconds=ts_int,
                        transcript_window=tr_win,
                    )
                )
                rtier = entry.get("relevance_tier")
                if isinstance(rtier, int) and 1 <= rtier <= 5:
                    digest_entry_tiers[eid] = rtier

        is_digest_case = raw_content_kind in ("digest", "podcast") and len(digest_inputs) >= 1
        extracted_trimmed = (
            item.extracted_text[:max_extracted_chars] if item.extracted_text is not None else None
        )
        summary_trimmed = (
            item.raw_summary[:MAX_RAW_SUMMARY_EXPORT_CHARS]
            if item.raw_summary is not None
            else None
        )

        if not is_digest_case:
            has_text = (
                extracted_trimmed is not None
                and len(extracted_trimmed.strip()) >= MIN_ARTICLE_EXTRACTED_CHARS
            ) or (
                summary_trimmed is not None
                and len(summary_trimmed.strip()) >= MIN_ARTICLE_SUMMARY_CHARS
            )
            if not has_text and item.id not in pinned_item_ids:
                continue

        case_kind: Literal["article", "digest"] = "digest" if is_digest_case else "article"
        baseline_snap = BakeoffBaselineSnapshot(
            model_name=enr.model_name,
            num_ctx=enr.num_ctx,
            tldr=enr.tldr,
            takeaways=list(enr.takeaways or []),
            depth_type=enr.depth_type,
            relevance_tier=enr.relevance_tier,
            relevance_rationale=enr.relevance_rationale,
            digest_entry_tiers=digest_entry_tiers,
            completion_tokens=enr.completion_tokens,
            latency_ms=enr.latency_ms,
        )
        candidate_cases.append(
            BakeoffCase(
                case_kind=case_kind,
                item_id=item.id,
                feed_id=feed.id,
                feed_title=feed.title,
                content_kind=raw_content_kind,
                title=item.title,
                author=item.author,
                raw_url=item.raw_url,
                canonical_url=item.canonical_url,
                cluster_id=item.cluster_id,
                published_at=item.published_at,
                fetched_at=item.fetched_at,
                extraction_status=item.extraction_status,
                extracted_text=extracted_trimmed,
                raw_summary=summary_trimmed,
                research_sources=rs_by_item.get(item.id, []),
                digest_entries_input=digest_inputs if is_digest_case else [],
                feed_curation_instructions=feed.curation_instructions or "",
                active_feed_notes=feed_notes_by_id.get(feed.id, []),
                calibration_examples=[],
                baseline_snapshot=baseline_snap,
            )
        )

    selected_cases, relaxed = select_stratified_bakeoff_cases(
        candidate_cases,
        article_target=article_target,
        digest_target=digest_target,
        max_per_feed=max_per_feed,
        seed=seed,
        pinned_item_ids=pinned_item_ids,
    )

    if calibration_mode == "production":
        frozen_cases: list[BakeoffCase] = []
        for case in selected_cases:
            if case.case_kind == "article":
                cal_pool = await load_calibration_candidates(
                    session,
                    target_item_id=case.item_id,
                    target_feed_id=case.feed_id,
                    exclude_item_ids=(case.item_id,),
                )
                chosen_cal = select_calibration_examples(
                    cal_pool,
                    target_feed_id=case.feed_id,
                    target_item_id=case.item_id,
                    target_canonical_url=case.canonical_url,
                    target_cluster_id=case.cluster_id,
                    exclude_same_story=True,
                    max_examples=DEFAULT_CALIBRATION_MAX_EXAMPLES,
                )
                frozen_cal = [
                    BakeoffCalibrationExample(
                        feed_title=c.feed_title,
                        item_title=c.item_title,
                        feedback_type=c.feedback_type,
                        reason_text=c.reason_text,
                        snapshot_tier=c.snapshot_tier,
                    )
                    for c in chosen_cal
                ]
                frozen_cases.append(case.model_copy(update={"calibration_examples": frozen_cal}))
            else:
                frozen_cases.append(case)
        selected_cases = frozen_cases

    return BakeoffDataset(
        schema_version=BAKEOFF_SCHEMA_VERSION,
        exported_at=datetime.now(UTC),
        source="database",
        seed=seed,
        calibration_mode=calibration_mode,
        supported_max_num_ctx=supported_max_ctx,
        max_extracted_chars=max_extracted_chars,
        stratification_relaxed=relaxed,
        prompts_snapshot=prompts_snapshot,
        measured_daily_volume=daily_volume,
        cases=selected_cases,
    )


def _resolve_model_thinking_mode(
    model_name: str,
    env_settings: Settings,
    *,
    catalog: CatalogFile,
    num_ctx: int,
    server_n_ctx: int | None,
) -> ThinkingMode:
    stub = SimpleNamespace(llm_chat_model=model_name, llm_num_ctx=num_ctx)
    resolved = resolve_effective_llm_config(
        stub,
        env_settings,
        catalog=catalog,
        server_n_ctx=server_n_ctx,
    )
    return resolved.thinking_mode


def _aligned_tier_agreement(
    map_a: dict[uuid.UUID, int | None],
    map_b: dict[uuid.UUID, int | None],
) -> Any:
    shared_ids = sorted(set(map_a) & set(map_b), key=str)
    return compute_tier_agreement(
        [map_a[i] for i in shared_ids],
        [map_b[i] for i in shared_ids],
    )


class BakeoffRunner:
    """Zero-mutation objective bake-off runner enforcing single-loaded-model invariants."""

    def __init__(
        self,
        llm_adapter: LLMAdapter,
        *,
        settings: Settings | None = None,
        engine: AsyncEngine | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sysfs_root: Path | None = None,
        sysfs_settle_timeout: float = 10.0,
        sysfs_settle_poll_interval: float = 0.25,
    ) -> None:
        self.llm_adapter = llm_adapter
        self.settings = settings or get_settings()
        self.engine = engine
        self.session_factory = session_factory
        self.clock = clock
        self.sysfs_root = sysfs_root
        self.sysfs_settle_timeout = sysfs_settle_timeout
        self.sysfs_settle_poll_interval = sysfs_settle_poll_interval

    async def _load_active_prod_config(
        self,
        *,
        catalog: CatalogFile,
        server_n_ctx: int | None,
    ) -> tuple[str, int]:
        if self.session_factory is not None:
            async with self.session_factory() as session:
                eff = await load_effective_llm_config(
                    session,
                    self.settings,
                    server_n_ctx=server_n_ctx,
                )
                return eff.chat_model, eff.num_ctx
        eff = resolve_effective_llm_config(
            None,
            self.settings,
            catalog=catalog,
            server_n_ctx=server_n_ctx,
        )
        return eff.chat_model, eff.num_ctx

    async def _wait_for_sysfs_idle_baseline(
        self,
        *,
        pre_unload_sysfs: float | None,
        unloaded_chat_model: bool,
        expected_idle_gib: float | None,
    ) -> float | None:
        """Wait for kernel VRAM+GTT reclamation to settle after /api/ps empties (EV-02).

        Ollama removes an unloaded model from /api/ps before the child llama-server
        process exits and amdgpu finishes freeing VRAM pages (~0.5-2s lag). Waiting
        for sysfs to drop and stabilize prevents measuring a stale high baseline that
        would zero out the next model's peak memory delta.
        """
        cur = detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=self.sysfs_root)
        if cur is None:
            return None
        if not unloaded_chat_model and (
            expected_idle_gib is None or cur <= expected_idle_gib + 1.0
        ):
            return cur

        deadline = self.clock() + max(0.0, self.sysfs_settle_timeout)
        prev = cur
        stable_after_drop = 0
        while True:
            dropped = (pre_unload_sysfs is not None and cur <= pre_unload_sysfs - 0.5) or (
                expected_idle_gib is not None and cur <= expected_idle_gib + 1.0
            )
            if dropped:
                if abs(cur - prev) <= 0.15:
                    stable_after_drop += 1
                    if stable_after_drop >= 2:
                        return cur
                else:
                    stable_after_drop = 0
            if self.clock() >= deadline:
                return cur if dropped else None
            prev = cur
            await asyncio.sleep(max(0.005, self.sysfs_settle_poll_interval))
            nxt = detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=self.sysfs_root)
            if nxt is None:
                return None
            cur = nxt

    async def _sample_peak_memory(
        self,
        model_name: str,
        *,
        sysfs_baseline_gib: float | None,
        allow_sysfs: bool = True,
        current_peak: float | None,
        current_source: Literal["sysfs_vram_plus_gtt", "ollama_ps", "unavailable"],
    ) -> tuple[float | None, Literal["sysfs_vram_plus_gtt", "ollama_ps", "unavailable"]]:
        # EV-02: Only report sysfs delta when a clean unloaded baseline was established in
        # exclusive mode. In cooperative mode (or when clean unload could not be confirmed),
        # never report raw card totals — use /api/ps or 'unavailable'.
        if allow_sysfs and sysfs_baseline_gib is not None:
            cur_sysfs = detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=self.sysfs_root)
            if cur_sysfs is not None:
                measured = round(max(0.0, cur_sysfs - sysfs_baseline_gib), 3)
                if measured >= 0.05:
                    new_peak = measured if current_peak is None else max(current_peak, measured)
                    return new_peak, "sysfs_vram_plus_gtt"

        ps_gib = await self.llm_adapter.get_running_model_vram_gib(model_name)
        if ps_gib is not None:
            new_peak = ps_gib if current_peak is None else max(current_peak, ps_gib)
            return new_peak, "ollama_ps"

        return current_peak, current_source

    async def _eval_single_case(
        self,
        case: BakeoffCase,
        *,
        model_name: str,
        eff_num_ctx: int,
        thinking_mode: ThinkingMode,
        prompts: BakeoffPromptsSnapshot,
    ) -> BakeoffCaseResult:
        t0 = self.clock()
        if case.case_kind == "article":
            cal_inputs = [
                CalibrationExamplePromptInput(
                    item_id=f"cal-{i}",
                    feed_title=c.feed_title,
                    item_title=c.item_title,
                    is_same_feed=(c.feed_title == case.feed_title),
                    feedback_type=c.feedback_type,
                    reason_text=c.reason_text,
                    snapshot_tier=c.snapshot_tier,
                )
                for i, c in enumerate(case.calibration_examples)
            ]
            try:
                _built, call_res = await _call_adapter_with_overflow_recovery(
                    self.llm_adapter,
                    case=case,  # type: ignore[arg-type]
                    model_name=model_name,
                    system_template=prompts.system_template,
                    user_template=prompts.user_template,
                    interest_profile_markdown=prompts.interest_profile_markdown,
                    feed_curation_instructions=case.feed_curation_instructions,
                    active_feed_notes=case.active_feed_notes,
                    calibration_items=cal_inputs,
                    max_output_tokens=self.settings.llm_max_output_tokens,
                    effective_num_ctx=eff_num_ctx,
                    thinking_mode=thinking_mode,
                )
                out = call_res.output
                metrics = call_res.metrics
                invented = detect_invented_urls(
                    generated_texts=[
                        out.tldr,
                        *out.takeaways,
                        out.relevance_rationale,
                        out.research_context,
                    ],
                    case=case,
                )
                return BakeoffCaseResult(
                    item_id=case.item_id,
                    case_kind="article",
                    feed_id=case.feed_id,
                    feed_title=case.feed_title,
                    title=case.title,
                    tldr=out.tldr,
                    takeaways=list(out.takeaways),
                    depth_type=out.depth_type,
                    relevance_tier=out.relevance_tier,
                    relevance_rationale=out.relevance_rationale,
                    research_context=out.research_context,
                    invented_urls=invented,
                    output_truncated=metrics.output_truncated,
                    parse_retries=metrics.parse_retries,
                    latency_ms=metrics.total_latency_ms or max(0, int((self.clock() - t0) * 1000)),
                    prompt_eval_ms=metrics.prompt_eval_ms,
                    generation_ms=metrics.generation_ms,
                    load_duration_ms=metrics.load_duration_ms,
                    prompt_tokens=metrics.prompt_tokens or 0,
                    completion_tokens=metrics.completion_tokens or 0,
                    tokens_per_sec=metrics.tokens_per_sec,
                    error=None,
                )
            except Exception as exc:  # noqa: BLE001
                err_metrics: LLMCallMetrics | None = getattr(exc, "metrics", None)
                lat_ms = (
                    err_metrics.total_latency_ms
                    if err_metrics is not None and err_metrics.total_latency_ms > 0
                    else max(0, int((self.clock() - t0) * 1000))
                )
                return BakeoffCaseResult(
                    item_id=case.item_id,
                    case_kind="article",
                    feed_id=case.feed_id,
                    feed_title=case.feed_title,
                    title=case.title,
                    output_truncated=(
                        err_metrics.output_truncated if err_metrics is not None else False
                    ),
                    parse_retries=(err_metrics.parse_retries if err_metrics is not None else 0),
                    latency_ms=lat_ms,
                    prompt_eval_ms=err_metrics.prompt_eval_ms if err_metrics else None,
                    generation_ms=err_metrics.generation_ms if err_metrics else None,
                    load_duration_ms=err_metrics.load_duration_ms if err_metrics else None,
                    prompt_tokens=(err_metrics.prompt_tokens or 0) if err_metrics else 0,
                    completion_tokens=(err_metrics.completion_tokens or 0) if err_metrics else 0,
                    error=f"{type(exc).__name__}: {exc}"[:500],
                )

        # Digest case: batch via compute_context_scaled_budgets(eff_num_ctx) with production
        # recursive halving on context overflow (EV-05, matches enrich_digest_entry.py).
        budgets = compute_context_scaled_budgets(
            eff_num_ctx,
            base_max_output_tokens=self.settings.llm_max_output_tokens,
        )
        has_transcript = any(bool(e.transcript_window) for e in case.digest_entries_input)
        batch_size = max(
            1,
            budgets.digest_transcript_batch_size if has_transcript else budgets.digest_batch_size,
        )
        expected_ids_all: list[str] = [e.entry_id for e in case.digest_entries_input]
        returned_ids_all: list[str] = []
        digest_tiers: dict[str, int] = {}
        digest_gists: dict[str, str] = {}
        generated_texts: list[str | None] = []
        total_retries = 0
        any_truncated = False
        total_lat = 0
        total_p_ms: int | None = None
        total_g_ms: int | None = None
        total_load_ms: int | None = None
        total_p_toks = 0
        total_c_toks = 0
        batch_errors: list[str] = []

        def _acc(acc: int | None, val: int | None) -> int | None:
            if val is None:
                return acc
            return val if acc is None else acc + val

        async def _score_digest_chunk(chunk: Sequence[BakeoffDigestEntryInput]) -> None:
            nonlocal total_retries, any_truncated, total_lat, total_p_ms, total_g_ms
            nonlocal total_load_ms, total_p_toks, total_c_toks
            prompt_inputs = [
                DigestEntryPromptInput(
                    batch_id=e.entry_id,
                    section=e.section,
                    headline=e.headline,
                    source_excerpt=e.source_excerpt,
                    domains=tuple(e.link_domains),
                    transcript_window=(e.transcript_window or None),
                )
                for e in chunk
            ]
            built = build_digest_entries_prompt(
                entries=prompt_inputs,
                digest_title=case.title,
                feed_title=case.feed_title,
                feed_curation_instructions=case.feed_curation_instructions,
                interest_profile_markdown=prompts.interest_profile_markdown,
                content_kind="podcast" if case.content_kind == "podcast" else "digest",
                effective_num_ctx=eff_num_ctx,
                max_output_tokens=budgets.digest_max_output_tokens,
            )
            bt0 = self.clock()
            try:
                digest_res = await self.llm_adapter.score_digest_entries(
                    built.messages,
                    expected_ids=built.expected_ids,
                    model=model_name,
                    num_ctx=eff_num_ctx,
                    thinking_mode=thinking_mode,
                    estimated_prompt_tokens=built.estimated_prompt_tokens,
                    estimated_system_tokens=built.estimated_system_tokens,
                )
            except (LLMContextLengthError, LLMContextTruncatedError) as exc:
                if len(chunk) >= 2:
                    mid = len(chunk) // 2
                    await _score_digest_chunk(chunk[:mid])
                    await _score_digest_chunk(chunk[mid:])
                    return
                err_m: LLMCallMetrics | None = getattr(exc, "metrics", None)
                total_retries += err_m.parse_retries if err_m is not None else 0
                any_truncated = any_truncated or (
                    err_m.output_truncated if err_m is not None else False
                )
                total_lat += (
                    err_m.total_latency_ms
                    if err_m is not None and err_m.total_latency_ms > 0
                    else max(0, int((self.clock() - bt0) * 1000))
                )
                batch_errors.append(f"{type(exc).__name__}: {exc}"[:300])
                return
            except Exception as exc:  # noqa: BLE001
                err_m2: LLMCallMetrics | None = getattr(exc, "metrics", None)
                total_retries += err_m2.parse_retries if err_m2 is not None else 0
                any_truncated = any_truncated or (
                    err_m2.output_truncated if err_m2 is not None else False
                )
                total_lat += (
                    err_m2.total_latency_ms
                    if err_m2 is not None and err_m2.total_latency_ms > 0
                    else max(0, int((self.clock() - bt0) * 1000))
                )
                batch_errors.append(f"{type(exc).__name__}: {exc}"[:300])
                return

            m = digest_res.metrics
            total_retries += m.parse_retries
            any_truncated = any_truncated or m.output_truncated
            total_lat += m.total_latency_ms or max(0, int((self.clock() - bt0) * 1000))
            total_p_ms = _acc(total_p_ms, m.prompt_eval_ms)
            total_g_ms = _acc(total_g_ms, m.generation_ms)
            total_load_ms = _acc(total_load_ms, m.load_duration_ms)
            total_p_toks += m.prompt_tokens or 0
            total_c_toks += m.completion_tokens or 0
            for scored in digest_res.output.entries:
                returned_ids_all.append(scored.id)
                digest_tiers[scored.id] = scored.tier
                digest_gists[scored.id] = scored.gist
                generated_texts.append(scored.gist)
                generated_texts.append(scored.why)

        for start in range(0, len(case.digest_entries_input), batch_size):
            await _score_digest_chunk(case.digest_entries_input[start : start + batch_size])

        id_contract = check_digest_id_contract(expected_ids_all, returned_ids_all)
        if batch_errors:
            id_contract = id_contract.model_copy(update={"passed": False})
        invented = detect_invented_urls(generated_texts=generated_texts, case=case)
        err_msg: str | None = "; ".join(batch_errors)[:500] if batch_errors else None
        if err_msg is None and not id_contract.passed:
            err_msg = "digest_id_contract_failed"
        tps = (
            round(total_c_toks / (total_g_ms / 1000.0), 2)
            if total_c_toks > 0 and total_g_ms is not None and total_g_ms > 0
            else None
        )

        return BakeoffCaseResult(
            item_id=case.item_id,
            case_kind="digest",
            feed_id=case.feed_id,
            feed_title=case.feed_title,
            title=case.title,
            digest_entry_tiers=digest_tiers,
            digest_entry_gists=digest_gists,
            digest_id_contract=id_contract,
            invented_urls=invented,
            output_truncated=any_truncated,
            parse_retries=total_retries,
            latency_ms=total_lat or max(0, int((self.clock() - t0) * 1000)),
            prompt_eval_ms=total_p_ms,
            generation_ms=total_g_ms,
            load_duration_ms=total_load_ms,
            prompt_tokens=total_p_toks,
            completion_tokens=total_c_toks,
            tokens_per_sec=tps,
            error=err_msg,
        )

    async def run(
        self,
        dataset: BakeoffDataset,
        *,
        models: Sequence[str],
        baseline_model: str | None = None,
        num_ctx: int | None = None,
        exclusive_lock: bool = False,
        noise_floor: bool = True,
        use_live_prompts: bool = False,
        live_prompts: BakeoffPromptsSnapshot | None = None,
        daily_gpu_hours_budget: float | None = None,
        lock_wait_seconds: float = 60.0,
        lock_poll_interval: float = LOCK_POLL_INTERVAL_SECONDS,
        max_duration_seconds: float | None = None,
        skip_install_check: bool = False,
        dataset_sha256: str | None = None,
        on_case_complete: Callable[[str, int, int, int, BakeoffCaseResult], None] | None = None,
    ) -> BakeoffReport:
        """Execute a zero-mutation objective bake-off over frozen dataset (1l §4.2)."""
        cleaned_models = [m.strip() for m in models if m and m.strip()]
        if not cleaned_models:
            raise BakeoffValidationError("At least one model must be specified via --models")

        catalog = load_catalog()
        server_n_ctx: int | None = (
            self.llm_adapter.server_n_ctx
            if isinstance(getattr(self.llm_adapter, "server_n_ctx", None), int)
            else None
        )

        # Pre-flight 2 (NFR-SEC-06): validate all target models are installed chat models
        if not skip_install_check:
            installed_snap = await self.llm_adapter.list_installed_models(
                force=True,
                allow_show_probes=False,
                respect_refresh_cooldown=False,
            )
            if installed_snap.server_n_ctx is not None:
                server_n_ctx = installed_snap.server_n_ctx
            chat_installed = {
                normalize_ollama_model_tag(m.name)
                for m in installed_snap.models
                if not m.is_embedding
            }
            embed_installed = {
                normalize_ollama_model_tag(m.name) for m in installed_snap.models if m.is_embedding
            }
            for m in cleaned_models:
                m_norm = normalize_ollama_model_tag(m)
                if m_norm in embed_installed:
                    raise BakeoffValidationError(
                        f"Model '{m}' is an embedding model and cannot be evaluated as a chat model"
                    )
                if m_norm not in chat_installed:
                    raise BakeoffValidationError(
                        f"Model '{m}' is not installed on the active "
                        f"{self.settings.llm_runtime} runtime"
                    )

        active_model, active_num_ctx = await self._load_active_prod_config(
            catalog=catalog,
            server_n_ctx=server_n_ctx,
        )
        eff_num_ctx = int(num_ctx) if num_ctx is not None else int(active_num_ctx)

        # Pre-flight 1 (ME-08): refuse num_ctx exceeding dataset's exported source cap
        if eff_num_ctx > dataset.supported_max_num_ctx:
            raise BakeoffValidationError(
                f"Requested num_ctx ({eff_num_ctx}) exceeds dataset supported_max_num_ctx "
                f"({dataset.supported_max_num_ctx}); re-export with --max-num-ctx {eff_num_ctx}"
            )

        active_canon = canonical_model_name(active_model, catalog=catalog)
        if not exclusive_lock:
            for m in cleaned_models:
                m_canon = canonical_model_name(m, catalog=catalog)
                if m_canon != active_canon or eff_num_ctx != active_num_ctx:
                    raise BakeoffValidationError(
                        "Evaluating non-active model(s) or alternate num_ctx requires --exclusive "
                        "so two chat models are not co-loaded"
                    )

        eff_baseline = (baseline_model or "").strip() or (
            active_model
            if any(canonical_model_name(m, catalog=catalog) == active_canon for m in cleaned_models)
            else cleaned_models[0]
        )
        eff_baseline_canon = canonical_model_name(eff_baseline, catalog=catalog)
        eff_prompts = (
            live_prompts
            if (use_live_prompts and live_prompts is not None)
            else dataset.prompts_snapshot
        )
        eff_gpu_hours = (
            float(daily_gpu_hours_budget)
            if daily_gpu_hours_budget is not None
            else float(self.settings.eval_daily_gpu_hours_budget)
        )

        started_at = datetime.now(UTC)
        run_start_mono = self.clock()
        completed = True
        abort_reason: (
            Literal["lock_timeout", "max_duration", "interrupted", "active_config_changed"] | None
        ) = None

        model_results: dict[str, tuple[list[BakeoffCaseResult], list[BakeoffCaseResult]]] = {
            m: ([], []) for m in cleaned_models
        }
        model_thinking: dict[str, ThinkingMode] = {}
        model_peak_mem: dict[
            str, tuple[float | None, Literal["sysfs_vram_plus_gtt", "ollama_ps", "unavailable"]]
        ] = {m: (None, "unavailable") for m in cleaned_models}

        def _time_exceeded() -> bool:
            return (
                max_duration_seconds is not None
                and (self.clock() - run_start_mono) >= max_duration_seconds
            )

        last_loaded_model: str | None = active_model
        exclusive_pause_logged = False

        try:
            if exclusive_lock:
                async with _acquire_llm_slot_with_wait(
                    self.engine,
                    wait_seconds=lock_wait_seconds,
                    poll_interval=lock_poll_interval,
                    clock=self.clock,
                ) as acquired:
                    if not acquired:
                        completed = False
                        abort_reason = "lock_timeout"
                    else:
                        logger.info(
                            "eval_exclusive_pause_started",
                            extra={
                                "command": "bakeoff",
                                "models": cleaned_models,
                                "started_at": datetime.now(UTC).isoformat(),
                            },
                        )
                        exclusive_pause_logged = True
                        clean_idle_sysfs_ref: float | None = None
                        try:
                            for model_name in cleaned_models:
                                if _time_exceeded():
                                    completed = False
                                    abort_reason = "max_duration"
                                    break

                                # EV-02 / EV-04: Unload EVERY running chat model reported by
                                # /api/ps, wait until /api/ps confirms empty, AND wait for
                                # kernel VRAM+GTT reclamation to settle BEFORE reading the
                                # sysfs baseline, so both baseline and candidate models are
                                # measured from a clean cold load with accurate deltas.
                                pre_unload_sysfs = detect_sysfs_vram_plus_gtt_used_gib(
                                    sysfs_root=self.sysfs_root
                                )
                                running_before = await self.llm_adapter.list_running_chat_models()
                                had_loaded_chat = bool(running_before)
                                fallback_to_unload = [
                                    m for m in (last_loaded_model, active_model) if m
                                ]
                                clean_unloaded = (
                                    await self.llm_adapter.unload_all_running_chat_models(
                                        fallback_models=fallback_to_unload,
                                    )
                                )
                                last_loaded_model = None
                                sysfs_base = (
                                    await self._wait_for_sysfs_idle_baseline(
                                        pre_unload_sysfs=pre_unload_sysfs,
                                        unloaded_chat_model=had_loaded_chat,
                                        expected_idle_gib=clean_idle_sysfs_ref,
                                    )
                                    if clean_unloaded
                                    else None
                                )
                                if sysfs_base is not None:
                                    clean_idle_sysfs_ref = (
                                        sysfs_base
                                        if clean_idle_sysfs_ref is None
                                        else min(clean_idle_sysfs_ref, sysfs_base)
                                    )
                                thinking_mode = _resolve_model_thinking_mode(
                                    model_name,
                                    self.settings,
                                    catalog=catalog,
                                    num_ctx=eff_num_ctx,
                                    server_n_ctx=server_n_ctx,
                                )
                                model_thinking[model_name] = thinking_mode
                                is_baseline = (
                                    canonical_model_name(model_name, catalog=catalog)
                                    == eff_baseline_canon
                                )
                                passes = (1, 2) if (noise_floor and is_baseline) else (1,)
                                peak_val, peak_src = model_peak_mem[model_name]

                                for pass_no in passes:
                                    if not completed:
                                        break
                                    target_list = (
                                        model_results[model_name][0]
                                        if pass_no == 1
                                        else model_results[model_name][1]
                                    )
                                    for idx, case in enumerate(dataset.cases, start=1):
                                        if _time_exceeded():
                                            completed = False
                                            abort_reason = "max_duration"
                                            break
                                        last_loaded_model = model_name
                                        res = await self._eval_single_case(
                                            case,
                                            model_name=model_name,
                                            eff_num_ctx=eff_num_ctx,
                                            thinking_mode=thinking_mode,
                                            prompts=eff_prompts,
                                        )
                                        target_list.append(res)
                                        peak_val, peak_src = await self._sample_peak_memory(
                                            model_name,
                                            sysfs_baseline_gib=sysfs_base,
                                            allow_sysfs=True,
                                            current_peak=peak_val,
                                            current_source=peak_src,
                                        )
                                        if on_case_complete is not None:
                                            on_case_complete(
                                                model_name, pass_no, idx, len(dataset.cases), res
                                            )
                                model_peak_mem[model_name] = (peak_val, peak_src)
                        finally:
                            if last_loaded_model is not None and normalize_ollama_model_tag(
                                last_loaded_model
                            ) != normalize_ollama_model_tag(active_model):
                                await self.llm_adapter.unload_models([last_loaded_model])
                            if exclusive_pause_logged:
                                logger.info(
                                    "eval_exclusive_pause_finished",
                                    extra={
                                        "command": "bakeoff",
                                        "models": cleaned_models,
                                        "finished_at": datetime.now(UTC).isoformat(),
                                    },
                                )
            else:
                for model_name in cleaned_models:
                    if not completed:
                        break
                    thinking_mode = _resolve_model_thinking_mode(
                        model_name,
                        self.settings,
                        catalog=catalog,
                        num_ctx=eff_num_ctx,
                        server_n_ctx=server_n_ctx,
                    )
                    model_thinking[model_name] = thinking_mode
                    is_baseline = (
                        canonical_model_name(model_name, catalog=catalog) == eff_baseline_canon
                    )
                    passes = (1, 2) if (noise_floor and is_baseline) else (1,)
                    peak_val, peak_src = model_peak_mem[model_name]
                    for pass_no in passes:
                        if not completed:
                            break
                        target_list = (
                            model_results[model_name][0]
                            if pass_no == 1
                            else model_results[model_name][1]
                        )
                        for idx, case in enumerate(dataset.cases, start=1):
                            if _time_exceeded():
                                completed = False
                                abort_reason = "max_duration"
                                break
                            eff_wait = lock_wait_seconds
                            if max_duration_seconds is not None:
                                rem = max(
                                    0.0,
                                    max_duration_seconds - (self.clock() - run_start_mono),
                                )
                                eff_wait = min(eff_wait, rem)
                            async with _acquire_llm_slot_with_wait(
                                self.engine,
                                wait_seconds=eff_wait,
                                poll_interval=lock_poll_interval,
                                clock=self.clock,
                            ) as acquired:
                                if not acquired:
                                    completed = False
                                    abort_reason = (
                                        "max_duration" if _time_exceeded() else "lock_timeout"
                                    )
                                    break
                                cur_model, cur_ctx = await self._load_active_prod_config(
                                    catalog=catalog,
                                    server_n_ctx=server_n_ctx,
                                )
                                if (
                                    canonical_model_name(cur_model, catalog=catalog) != active_canon
                                    or cur_ctx != eff_num_ctx
                                ):
                                    completed = False
                                    abort_reason = "active_config_changed"
                                    break
                                res = await self._eval_single_case(
                                    case,
                                    model_name=model_name,
                                    eff_num_ctx=eff_num_ctx,
                                    thinking_mode=thinking_mode,
                                    prompts=eff_prompts,
                                )
                                target_list.append(res)
                                peak_val, peak_src = await self._sample_peak_memory(
                                    model_name,
                                    sysfs_baseline_gib=None,
                                    allow_sysfs=False,
                                    current_peak=peak_val,
                                    current_source=peak_src,
                                )
                                if on_case_complete is not None:
                                    on_case_complete(
                                        model_name, pass_no, idx, len(dataset.cases), res
                                    )
                    model_peak_mem[model_name] = (peak_val, peak_src)
        except (KeyboardInterrupt, asyncio.CancelledError):
            completed = False
            abort_reason = "interrupted"

        finished_at = datetime.now(UTC)

        stored_tiers: dict[uuid.UUID, int | None] = {
            c.item_id: c.baseline_snapshot.relevance_tier
            for c in dataset.cases
            if c.case_kind == "article"
        }
        baseline_pass1_tiers: dict[uuid.UUID, int | None] = {}
        for m in cleaned_models:
            if canonical_model_name(m, catalog=catalog) == eff_baseline_canon:
                baseline_pass1_tiers = {
                    r.item_id: r.relevance_tier
                    for r in model_results[m][0]
                    if r.case_kind == "article" and r.error is None
                }
                break

        runs: dict[str, BakeoffModelRun] = {}
        for m in cleaned_models:
            p1_res, p2_res = model_results[m]
            peak_val, peak_src = model_peak_mem[m]
            first_load = next((r.load_duration_ms for r in p1_res if r.load_duration_ms), None)
            p1_summary = compute_bakeoff_pass_summary(
                p1_res,
                daily_volume=dataset.measured_daily_volume,
                daily_gpu_hours_budget=eff_gpu_hours,
                load_time_ms=first_load,
                peak_memory_gib=peak_val,
                peak_memory_source=peak_src,
            )
            p2_summary: BakeoffPassSummary | None = (
                compute_bakeoff_pass_summary(
                    p2_res,
                    daily_volume=dataset.measured_daily_volume,
                    daily_gpu_hours_budget=eff_gpu_hours,
                    peak_memory_gib=peak_val,
                    peak_memory_source=peak_src,
                )
                if p2_res
                else None
            )
            p1_tiers = {
                r.item_id: r.relevance_tier
                for r in p1_res
                if r.case_kind == "article" and r.error is None
            }
            p2_tiers = {
                r.item_id: r.relevance_tier
                for r in p2_res
                if r.case_kind == "article" and r.error is None
            }
            is_base = canonical_model_name(m, catalog=catalog) == eff_baseline_canon
            self_consistency = _aligned_tier_agreement(p1_tiers, p2_tiers) if p2_res else None
            vs_stored = _aligned_tier_agreement(stored_tiers, p1_tiers)
            vs_baseline = (
                _aligned_tier_agreement(baseline_pass1_tiers, p1_tiers)
                if baseline_pass1_tiers and not is_base
                else None
            )
            runs[m] = BakeoffModelRun(
                model_name=m,
                canonical_model_name=canonical_model_name(m, catalog=catalog),
                num_ctx=eff_num_ctx,
                thinking_mode=model_thinking.get(m),
                is_baseline=is_base,
                summary=p1_summary,
                results=p1_res,
                noise_floor_pass2_summary=p2_summary,
                noise_floor_pass2_results=(p2_res if p2_res else None),
                self_consistency=self_consistency,
                agreement_vs_stored_production=vs_stored,
                agreement_vs_baseline=vs_baseline,
            )

        eff_dataset_sha = dataset_sha256 or text_sha256(dataset.model_dump_json())
        gpu_budget_gib, gpu_budget_source = detect_gpu_budget_gib(
            self.settings, sysfs_root=self.sysfs_root
        )
        provenance = BakeoffProvenance(
            runtime=self.settings.llm_runtime,
            baseline_model=eff_baseline,
            num_ctx=eff_num_ctx,
            calibration_mode="off" if dataset.calibration_mode == "off" else "dataset",
            exclusive_lock=exclusive_lock,
            noise_floor_enabled=noise_floor,
            daily_gpu_hours_budget=eff_gpu_hours,
            system_prompt_id=eff_prompts.system_prompt_id,
            system_prompt_sha256=eff_prompts.system_prompt_sha256,
            user_prompt_id=eff_prompts.user_prompt_id,
            user_prompt_sha256=eff_prompts.user_prompt_sha256,
            interest_profile_version=eff_prompts.interest_profile_version,
            interest_profile_sha256=eff_prompts.interest_profile_sha256,
            dataset_sha256=eff_dataset_sha,
            gpu_budget_gib=gpu_budget_gib,
            gpu_budget_source=gpu_budget_source,
            started_at=started_at,
            finished_at=finished_at,
        )
        return BakeoffReport(
            schema_version=BAKEOFF_SCHEMA_VERSION,
            completed=completed,
            abort_reason=abort_reason,
            provenance=provenance,
            measured_daily_volume=dataset.measured_daily_volume,
            runs=runs,
        )


async def score_bakeoff_report_with_hhem(
    report: BakeoffReport,
    dataset: BakeoffDataset,
    hhem_client: HhemClient,
    *,
    threshold: float = 0.50,
) -> BakeoffReport:
    """Score every model pass (including baseline pass 2) in BakeoffReport via HhemClient."""
    health = await hhem_client.check_health()
    cases_by_id = {c.item_id: c for c in dataset.cases}
    chunks_by_id: dict[uuid.UUID, list[str]] = {}
    for item_id, case in cases_by_id.items():
        source_text = build_hhem_source_text(case)
        chunks_by_id[item_id] = chunk_source_for_hhem(source_text)

    async def _score_pass_results(
        results: Sequence[BakeoffCaseResult],
    ) -> tuple[list[BakeoffCaseResult], HhemModelSummary]:
        pair_requests: list[tuple[str, str]] = []
        claim_plan: list[tuple[int, str, list[tuple[int, int]]]] = []

        for r_idx, res in enumerate(results):
            if res.error is not None:
                continue
            chunks = chunks_by_id.get(res.item_id, [])
            if not chunks:
                continue
            claims: list[str] = []
            if res.case_kind == "article":
                if res.tldr and res.tldr.strip():
                    claims.append(res.tldr.strip())
                for tw in res.takeaways:
                    if tw and tw.strip():
                        claims.append(tw.strip())
            else:
                for gist in res.digest_entry_gists.values():
                    if gist and gist.strip():
                        claims.append(gist.strip())
            if not claims:
                continue
            spans: list[tuple[int, int]] = []
            for claim in claims:
                start_i = len(pair_requests)
                for chunk in chunks:
                    pair_requests.append((chunk, claim))
                spans.append((start_i, len(pair_requests)))
            claim_plan.append((r_idx, res.case_kind, spans))

        all_scores: list[float] = []
        if pair_requests:
            all_scores, _mid, _mrev = await hhem_client.score_pairs(pair_requests)

        updated_results = list(results)
        item_scores: list[HhemItemScore] = []
        for r_idx, case_kind, spans in claim_plan:
            res = results[r_idx]
            per_claim_chunks = [all_scores[a:b] for a, b in spans]
            chunk_cnt = max(1, len(chunks_by_id.get(res.item_id, [])))
            if case_kind == "article":
                has_tldr = bool(res.tldr and res.tldr.strip())
                tldr_chunks = per_claim_chunks[0] if has_tldr else []
                tw_chunks = per_claim_chunks[1:] if has_tldr else per_claim_chunks
            else:
                # EV-18: All digest entry gists are gated claims; no article TL;DR.
                tldr_chunks = []
                tw_chunks = per_claim_chunks
            item_hhem = aggregate_hhem_item_scores(
                item_id=res.item_id,
                tldr_chunk_scores=tldr_chunks,
                takeaway_chunk_scores=tw_chunks,
                threshold=threshold,
                chunk_count=chunk_cnt,
            )
            item_scores.append(item_hhem)
            updated_results[r_idx] = res.model_copy(update={"hhem": item_hhem})

        summary = summarize_hhem_scores(
            item_scores,
            model_id=health.model_id,
            model_revision=health.model_revision,
            threshold=threshold,
        )
        return updated_results, summary

    updated_runs: dict[str, BakeoffModelRun] = {}
    for name, run in report.runs.items():
        p1_updated, p1_hhem = await _score_pass_results(run.results)
        p1_summary = run.summary.model_copy(update={"hhem": p1_hhem})

        p2_updated = run.noise_floor_pass2_results
        p2_summary = run.noise_floor_pass2_summary
        if run.noise_floor_pass2_results and run.noise_floor_pass2_summary is not None:
            p2_updated, p2_hhem = await _score_pass_results(run.noise_floor_pass2_results)
            p2_summary = run.noise_floor_pass2_summary.model_copy(update={"hhem": p2_hhem})

        updated_runs[name] = run.model_copy(
            update={
                "results": p1_updated,
                "summary": p1_summary,
                "noise_floor_pass2_results": p2_updated,
                "noise_floor_pass2_summary": p2_summary,
            }
        )

    return report.model_copy(update={"runs": updated_runs})
