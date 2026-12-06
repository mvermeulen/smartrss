"""Zero-mutation offline relevance evaluation runner with LOCK_LLM_SLOT cooperation (1g §6.2)."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from smartrss.config import Settings, get_settings
from smartrss.db.models import AppSettings, Feed, Item, ItemEnrichment, ItemTranscript
from smartrss.domain.audio import (
    MIN_TRANSCRIPT_WINDOW_WORDS,
    compute_next_timestamp_map,
    slice_transcript_window,
)
from smartrss.domain.evaluation import (
    DigestEvalCase,
    DigestEvalCaseComparison,
    DigestEvalCasePrediction,
    DigestEvalDataset,
    DigestEvalReport,
    EvalCase,
    EvalCasePrediction,
    EvalDataset,
    EvalProvenance,
    EvalReport,
    compute_digest_eval_metrics,
    compute_eval_metrics,
    is_prediction_aligned,
    text_sha256,
)
from smartrss.domain.feedback import (
    DEFAULT_CALIBRATION_MAX_EXAMPLES,
    CalibrationCandidate,
    select_calibration_examples,
)
from smartrss.domain.fts_text import strip_html_to_plain_text
from smartrss.domain.llm_catalog import ThinkingMode
from smartrss.domain.llm_config import resolve_effective_llm_config
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.llm.adapter import (
    EnrichmentCallResult,
    LLMAdapter,
    LLMContextLengthError,
    LLMContextTruncatedError,
)
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    DIGEST_ENTRIES_SYSTEM_TEMPLATE,
    MIN_ARTICLE_CONTENT_TOKENS,
    MIN_RESEARCH_FALLBACK_TOKENS,
    SUMMARY_FALLBACK_MAX_TOKENS,
    BuiltEnrichmentPrompt,
    CalibrationExamplePromptInput,
    DigestEntryPromptInput,
    ResearchSourcePromptInput,
    build_digest_entries_prompt,
    build_enrichment_prompt,
    compute_context_scaled_budgets,
    compute_overflow_retry_article_budget,
    compute_overflow_retry_research_budget,
)

logger = logging.getLogger(__name__)

CalibrationMode = Literal["leave_one_out", "temporal", "off"]
LOCK_POLL_INTERVAL_SECONDS = 0.5


def _cases_to_calibration_pool(cases: Sequence[EvalCase]) -> list[CalibrationCandidate]:
    return [
        CalibrationCandidate(
            item_id=c.item_id,
            feed_id=c.feed_id,
            feed_title=c.feed_title,
            item_title=c.title,
            feedback_type=c.label,
            reason_text=c.reason_text,
            snapshot_tier=c.baseline_snapshot.relevance_tier,
            effective_ts=c.feedback_effective_ts,
            canonical_url=c.canonical_url,
            cluster_id=c.cluster_id,
        )
        for c in cases
    ]


@asynccontextmanager
async def _acquire_llm_slot_with_wait(
    engine: AsyncEngine | None,
    *,
    wait_seconds: float,
    poll_interval: float = LOCK_POLL_INTERVAL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[bool]:
    """Poll LOCK_LLM_SLOT until acquired or wait_seconds elapses (cancellable on SIGINT, GD-06)."""
    if engine is None:
        yield True
        return

    deadline = clock() + max(0.0, wait_seconds)
    while True:
        async with advisory_session_lock(engine, LOCK_LLM_SLOT) as acquired:
            if acquired:
                yield True
                return
        remaining = deadline - clock()
        if remaining <= 0:
            yield False
            return
        await asyncio.sleep(min(poll_interval, remaining))


async def _call_adapter_with_overflow_recovery(
    llm_adapter: LLMAdapter,
    *,
    case: EvalCase,
    model_name: str,
    system_template: str,
    user_template: str,
    interest_profile_markdown: str,
    feed_curation_instructions: str,
    active_feed_notes: Sequence[str],
    calibration_items: Sequence[CalibrationExamplePromptInput],
    max_output_tokens: int,
    effective_num_ctx: int | None = None,
    thinking_mode: ThinkingMode | None = None,
) -> tuple[BuiltEnrichmentPrompt, EnrichmentCallResult]:
    """Run build_enrichment_prompt + LLMAdapter.enrich with full Y-10 / 1f overflow recovery."""
    resolver = getattr(llm_adapter, "resolve_call_num_ctx", None)
    eff_ctx = (
        resolver(effective_num_ctx)
        if callable(resolver)
        else (effective_num_ctx or llm_adapter.effective_num_ctx)
    )
    research_inputs = [
        ResearchSourcePromptInput(
            source_url=rs.source_url,
            source_type=rs.source_type,
            title=rs.title,
            page_count=rs.page_count,
            excerpt=rs.excerpt,
        )
        for rs in case.research_sources
        if rs.excerpt.strip()
    ]

    def _build(
        *,
        article_budget_override: int | None = None,
        research_budget_override: int | None = None,
        include_research_sources: bool = True,
        summary_only: bool = False,
        force_prompt_truncated: bool = False,
    ) -> BuiltEnrichmentPrompt:
        want_rc = include_research_sources and not summary_only and bool(research_inputs)
        eff_max_out = (
            max(max_output_tokens, 1280) if want_rc and eff_ctx >= 4096 else max_output_tokens
        )
        return build_enrichment_prompt(
            system_template=system_template,
            user_template=user_template,
            feed_title=case.feed_title,
            feed_curation_instructions=feed_curation_instructions,
            active_feed_notes=active_feed_notes,
            calibration_example_items=calibration_items,
            interest_profile_markdown=interest_profile_markdown,
            item_title=case.title,
            item_author=case.author,
            item_raw_url=case.raw_url,
            item_published_at=case.published_at,
            item_extraction_status=case.extraction_status,
            item_extracted_text=case.extracted_text,
            item_raw_summary=case.raw_summary,
            effective_num_ctx=eff_ctx,
            max_output_tokens=eff_max_out,
            article_budget_override=article_budget_override,
            research_sources=research_inputs,
            research_budget_override=research_budget_override,
            include_research_sources=include_research_sources,
            summary_only=summary_only,
            force_prompt_truncated=force_prompt_truncated,
        )

    async def _invoke(built_prompt: BuiltEnrichmentPrompt) -> EnrichmentCallResult:
        if built_prompt.has_research_sources:
            return await llm_adapter.enrich(
                built_prompt.messages,
                model=model_name,
                num_ctx=eff_ctx,
                thinking_mode=thinking_mode,
                estimated_prompt_tokens=built_prompt.estimated_prompt_tokens,
                estimated_system_tokens=built_prompt.estimated_system_tokens,
                include_research_context=True,
            )
        return await llm_adapter.enrich(
            built_prompt.messages,
            model=model_name,
            num_ctx=eff_ctx,
            thinking_mode=thinking_mode,
            estimated_prompt_tokens=built_prompt.estimated_prompt_tokens,
            estimated_system_tokens=built_prompt.estimated_system_tokens,
        )

    built = _build()
    try:
        res = await _invoke(built)
        return built, res
    except (LLMContextLengthError, LLMContextTruncatedError) as overflow_exc:
        last_exc: LLMContextLengthError | LLMContextTruncatedError = overflow_exc
        had_res = built.has_research_sources
        retry_art = compute_overflow_retry_article_budget(
            previous_article_budget=built.article_budget_tokens,
            previous_article_estimated_tokens=built.article_estimated_tokens,
            estimated_prompt_tokens=built.estimated_prompt_tokens,
            actual_prompt_tokens=last_exc.actual_prompt_tokens,
            effective_num_ctx=eff_ctx,
            max_output_tokens=max_output_tokens,
            context_limit_tokens=last_exc.context_limit_tokens,
        )
        retry_res = (
            compute_overflow_retry_research_budget(
                previous_research_budget=built.research_budget_tokens,
                previous_research_estimated_tokens=built.research_estimated_tokens,
                estimated_prompt_tokens=built.estimated_prompt_tokens,
                actual_prompt_tokens=last_exc.actual_prompt_tokens,
                effective_num_ctx=eff_ctx,
                max_output_tokens=max_output_tokens,
                context_limit_tokens=last_exc.context_limit_tokens,
            )
            if had_res
            else 0
        )

        # 1. Shrunk retry
        if retry_art >= MIN_ARTICLE_CONTENT_TOKENS and built.article_estimated_tokens > 0:
            use_res = had_res and retry_res >= MIN_RESEARCH_FALLBACK_TOKENS
            if not had_res or use_res:
                built = _build(
                    article_budget_override=retry_art,
                    research_budget_override=retry_res if use_res else 0,
                    include_research_sources=use_res,
                    force_prompt_truncated=True,
                )
                try:
                    return built, await _invoke(built)
                except (LLMContextLengthError, LLMContextTruncatedError) as exc2:
                    last_exc = exc2

        # 2. Research-free retry
        if had_res:
            built = _build(
                article_budget_override=max(MIN_ARTICLE_CONTENT_TOKENS, retry_art),
                include_research_sources=False,
                force_prompt_truncated=True,
            )
            try:
                return built, await _invoke(built)
            except (LLMContextLengthError, LLMContextTruncatedError) as exc3:
                last_exc = exc3

        # 3. Summary-only fallback
        summary_plain = strip_html_to_plain_text(case.raw_summary)
        if summary_plain:
            built = _build(
                summary_only=True,
                article_budget_override=SUMMARY_FALLBACK_MAX_TOKENS,
                include_research_sources=False,
                force_prompt_truncated=True,
            )
            try:
                return built, await _invoke(built)
            except (LLMContextLengthError, LLMContextTruncatedError) as exc4:
                last_exc = exc4

        # 4. Metadata-only fallback
        if built.article_estimated_tokens > 0:
            built = _build(
                summary_only=True,
                article_budget_override=0,
                include_research_sources=False,
                force_prompt_truncated=True,
            )
            return built, await _invoke(built)

        raise last_exc from None


class EvalRunner:
    """Zero-mutation offline relevance evaluator sharing production prompt & calibration logic."""

    def __init__(
        self,
        llm_adapter: LLMAdapter,
        *,
        settings: Settings | None = None,
        engine: AsyncEngine | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.llm_adapter = llm_adapter
        self.settings = settings or get_settings()
        self.engine = engine
        self.clock = clock

    def _resolve_eval_llm_params(
        self,
        *,
        model_name: str | None,
        effective_num_ctx: int | None,
        thinking_mode: ThinkingMode | None,
    ) -> tuple[str, int, ThinkingMode]:
        """Resolve (model, num_ctx, thinking_mode) matching production worker dispatch (MI-01)."""
        eff_model = (model_name or "").strip() or self.settings.llm_chat_model

        class _StubSettings:
            llm_chat_model = eff_model
            llm_num_ctx = effective_num_ctx

        server_n_ctx = getattr(self.llm_adapter, "server_n_ctx", None)
        resolved = resolve_effective_llm_config(
            _StubSettings(),
            self.settings,
            server_n_ctx=server_n_ctx if isinstance(server_n_ctx, int) else None,
        )
        resolver = getattr(self.llm_adapter, "resolve_call_num_ctx", None)
        if effective_num_ctx is not None:
            eff_ctx = resolver(resolved.num_ctx) if callable(resolver) else resolved.num_ctx
        else:
            eff_ctx = self.llm_adapter.effective_num_ctx
        eff_thinking = thinking_mode if thinking_mode is not None else resolved.thinking_mode
        return eff_model, eff_ctx, eff_thinking

    async def run(
        self,
        dataset: EvalDataset,
        *,
        model_name: str | None = None,
        effective_num_ctx: int | None = None,
        thinking_mode: ThinkingMode | None = None,
        system_template: str | None = None,
        system_prompt_id: uuid.UUID | None = None,
        user_template: str | None = None,
        user_prompt_id: uuid.UUID | None = None,
        interest_profile_markdown: str = "",
        interest_profile_version: int | None = None,
        feed_instructions_overrides: Mapping[uuid.UUID, str] | None = None,
        ignore_feed_instructions: bool = False,
        calibration_mode: CalibrationMode = "leave_one_out",
        calibration_max_examples: int = DEFAULT_CALIBRATION_MAX_EXAMPLES,
        exclusive_lock: bool = False,
        lock_wait_seconds: float = 60.0,
        lock_poll_interval: float = LOCK_POLL_INTERVAL_SECONDS,
        max_duration_seconds: float | None = None,
        on_case_complete: Callable[[int, int, EvalCasePrediction], None] | None = None,
    ) -> EvalReport:
        """Evaluate every case in dataset without writing any DB rows (1g §6.2, GD-05, GD-06)."""
        started_at = datetime.now(UTC)
        run_start_mono = self.clock()

        eff_model, eff_num_ctx, eff_thinking = self._resolve_eval_llm_params(
            model_name=model_name,
            effective_num_ctx=effective_num_ctx,
            thinking_mode=thinking_mode,
        )
        eff_system = (
            system_template if system_template is not None else DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE
        )
        eff_user = user_template if user_template is not None else DEFAULT_ENRICHMENT_USER_TEMPLATE
        overrides = dict(feed_instructions_overrides or {})

        pool = _cases_to_calibration_pool(dataset.cases)
        predictions: list[EvalCasePrediction] = []
        completed = True
        abort_reason: Literal["lock_timeout", "max_duration", "interrupted"] | None = None

        async def _eval_single(case: EvalCase) -> EvalCasePrediction:
            if ignore_feed_instructions:
                standing_instr = ""
                active_notes: Sequence[str] = ()
            elif case.feed_id in overrides:
                standing_instr = overrides[case.feed_id]
                active_notes = ()
            else:
                standing_instr = case.feed_curation_instructions
                active_notes = case.active_feed_notes

            cal_prompt_items: list[CalibrationExamplePromptInput] = []
            if calibration_mode != "off" and calibration_max_examples > 0:
                as_of_cutoff = (
                    case.feedback_effective_ts if calibration_mode == "temporal" else None
                )
                selected = select_calibration_examples(
                    pool,
                    target_feed_id=case.feed_id,
                    target_item_id=case.item_id,
                    target_canonical_url=case.canonical_url,
                    target_cluster_id=case.cluster_id,
                    exclude_same_story=True,  # GD-05: prevent duplicate/cluster label leakage
                    as_of=as_of_cutoff,
                    max_examples=calibration_max_examples,
                )
                cal_prompt_items = [
                    CalibrationExamplePromptInput(
                        item_id=str(c.item_id),
                        feed_title=c.feed_title,
                        item_title=c.item_title,
                        is_same_feed=(c.feed_id == case.feed_id),
                        feedback_type=c.feedback_type,
                        reason_text=c.reason_text,
                        snapshot_tier=c.snapshot_tier,
                    )
                    for c in selected
                ]

            t0 = self.clock()
            try:
                built, call_res = await _call_adapter_with_overflow_recovery(
                    self.llm_adapter,
                    case=case,
                    model_name=eff_model,
                    system_template=eff_system,
                    user_template=eff_user,
                    interest_profile_markdown=interest_profile_markdown,
                    feed_curation_instructions=standing_instr,
                    active_feed_notes=active_notes,
                    calibration_items=cal_prompt_items,
                    max_output_tokens=self.settings.llm_max_output_tokens,
                    effective_num_ctx=eff_num_ctx,
                    thinking_mode=eff_thinking,
                )
                latency_ms = max(0, int((self.clock() - t0) * 1000))
                tier = call_res.output.relevance_tier
                return EvalCasePrediction(
                    item_id=case.item_id,
                    feed_id=case.feed_id,
                    feed_title=case.feed_title,
                    title=case.title,
                    label=case.label,
                    reason_text=case.reason_text,
                    baseline_tier=case.baseline_snapshot.relevance_tier,
                    predicted_tier=tier,
                    predicted_depth_type=call_res.output.depth_type,
                    predicted_rationale=call_res.output.relevance_rationale,
                    aligned=is_prediction_aligned(case.label, tier),
                    calibration_examples_used=len(built.calibration_example_item_ids),
                    calibration_example_item_ids=list(built.calibration_example_item_ids),
                    calibration_examples_hash=built.calibration_examples_hash,
                    feed_instructions_hash=built.feed_instructions_hash,
                    latency_ms=call_res.metrics.total_latency_ms or latency_ms,
                    prompt_tokens=call_res.metrics.prompt_tokens,
                    completion_tokens=call_res.metrics.completion_tokens,
                    parse_retries=call_res.metrics.parse_retries,
                    error=None,
                )
            except Exception as exc:
                latency_ms = max(0, int((self.clock() - t0) * 1000))
                return EvalCasePrediction(
                    item_id=case.item_id,
                    feed_id=case.feed_id,
                    feed_title=case.feed_title,
                    title=case.title,
                    label=case.label,
                    reason_text=case.reason_text,
                    baseline_tier=case.baseline_snapshot.relevance_tier,
                    predicted_tier=None,
                    aligned=None,
                    latency_ms=latency_ms,
                    error=f"{type(exc).__name__}: {exc}"[:500],
                )

        total_cases = len(dataset.cases)
        try:
            if exclusive_lock and self.engine is not None:
                logger.warning(
                    "eval_runner_exclusive_lock_enabled",
                    extra={"lock_wait_seconds": lock_wait_seconds},
                )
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
                        for idx, case in enumerate(dataset.cases, start=1):
                            if (
                                max_duration_seconds is not None
                                and (self.clock() - run_start_mono) >= max_duration_seconds
                            ):
                                completed = False
                                abort_reason = "max_duration"
                                break
                            pred = await _eval_single(case)
                            predictions.append(pred)
                            if on_case_complete is not None:
                                on_case_complete(idx, total_cases, pred)
            else:
                for idx, case in enumerate(dataset.cases, start=1):
                    if (
                        max_duration_seconds is not None
                        and (self.clock() - run_start_mono) >= max_duration_seconds
                    ):
                        completed = False
                        abort_reason = "max_duration"
                        break
                    eff_wait = lock_wait_seconds
                    if max_duration_seconds is not None:
                        rem = max(0.0, max_duration_seconds - (self.clock() - run_start_mono))
                        eff_wait = min(eff_wait, rem)
                    async with _acquire_llm_slot_with_wait(
                        self.engine,
                        wait_seconds=eff_wait,
                        poll_interval=lock_poll_interval,
                        clock=self.clock,
                    ) as acquired:
                        if not acquired:
                            completed = False
                            if (
                                max_duration_seconds is not None
                                and (self.clock() - run_start_mono) >= max_duration_seconds
                            ):
                                abort_reason = "max_duration"
                            else:
                                abort_reason = "lock_timeout"
                            break
                        pred = await _eval_single(case)
                        predictions.append(pred)
                        if on_case_complete is not None:
                            on_case_complete(idx, total_cases, pred)
        except (KeyboardInterrupt, asyncio.CancelledError):
            completed = False
            abort_reason = "interrupted"

        finished_at = datetime.now(UTC)
        provenance = EvalProvenance(
            runtime=self.settings.llm_runtime,
            model_name=eff_model,
            system_prompt_id=system_prompt_id,
            system_prompt_sha256=text_sha256(eff_system),
            user_prompt_id=user_prompt_id,
            user_prompt_sha256=text_sha256(eff_user),
            interest_profile_version=interest_profile_version,
            interest_profile_sha256=text_sha256(interest_profile_markdown),
            calibration_mode=calibration_mode,
            calibration_max_examples=calibration_max_examples,
            exclusive_lock=exclusive_lock,
            started_at=started_at,
            finished_at=finished_at,
        )
        return EvalReport(
            schema_version="1g-eval-v1",
            completed=completed,
            abort_reason=abort_reason,
            provenance=provenance,
            metrics=compute_eval_metrics(predictions),
            predictions=predictions,
        )

    async def run_digest_eval(
        self,
        dataset: DigestEvalDataset,
        *,
        model_name: str | None = None,
        effective_num_ctx: int | None = None,
        thinking_mode: ThinkingMode | None = None,
        interest_profile_markdown: str = "",
        interest_profile_version: int | None = None,
        highlight_tier: int = 4,
        exclusive_lock: bool = False,
        lock_wait_seconds: float = 60.0,
        lock_poll_interval: float = LOCK_POLL_INTERVAL_SECONDS,
        max_duration_seconds: float | None = None,
    ) -> DigestEvalReport:
        """Compare headline-only vs transcript-grounded digest entry tiers with zero DB writes."""
        rated_cases = [c for c in dataset.cases if c.owner_tier is not None]
        if not rated_cases:
            raise ValueError(
                "Digest eval dataset has 0 rated cases (set owner_tier 1..5 via "
                "`smartrss eval digest-rate` first)"
            )

        started_at = datetime.now(UTC)
        run_start_mono = self.clock()
        eff_model, eff_num_ctx, eff_thinking = self._resolve_eval_llm_params(
            model_name=model_name,
            effective_num_ctx=effective_num_ctx,
            thinking_mode=thinking_mode,
        )
        eval_ctx_budgets = compute_context_scaled_budgets(
            eff_num_ctx,
            base_max_output_tokens=self.settings.llm_max_output_tokens,
        )

        # Group cases by item_id preserving order so batches share item title & feed instructions
        grouped: dict[uuid.UUID, list[DigestEvalCase]] = {}
        for c in rated_cases:
            grouped.setdefault(c.item_id, []).append(c)

        headline_preds: dict[tuple[uuid.UUID, str], DigestEvalCasePrediction] = {}
        transcript_preds: dict[tuple[uuid.UUID, str], DigestEvalCasePrediction] = {}
        completed = True
        abort_reason: Literal["lock_timeout", "max_duration", "interrupted"] | None = None

        async def _run_batch(
            batch: Sequence[DigestEvalCase],
            *,
            use_transcript: bool,
        ) -> list[DigestEvalCasePrediction]:
            first = batch[0]
            feed_instr = dataset.feed_curation_instructions_by_feed.get(str(first.feed_id), "")
            prompt_inputs = [
                DigestEntryPromptInput(
                    batch_id=f"E{i}",
                    section=c.section,
                    headline=c.headline,
                    source_excerpt=c.source_excerpt,
                    domains=tuple(c.link_domains),
                    transcript_window=(c.transcript_window if use_transcript else None),
                )
                for i, c in enumerate(batch, start=1)
            ]
            built = build_digest_entries_prompt(
                entries=prompt_inputs,
                digest_title=first.item_title,
                feed_title=first.feed_title,
                feed_curation_instructions=feed_instr,
                interest_profile_markdown=interest_profile_markdown,
                content_kind="podcast",
                effective_num_ctx=eff_num_ctx,
                max_output_tokens=eval_ctx_budgets.digest_max_output_tokens,
            )
            t0 = self.clock()
            try:
                call_res = await self.llm_adapter.score_digest_entries(
                    built.messages,
                    expected_ids=built.expected_ids,
                    model=eff_model,
                    num_ctx=eff_num_ctx,
                    thinking_mode=eff_thinking,
                    estimated_prompt_tokens=built.estimated_prompt_tokens,
                    estimated_system_tokens=built.estimated_system_tokens,
                )
                total_lat = call_res.metrics.total_latency_ms or max(
                    0, int((self.clock() - t0) * 1000)
                )
                by_bid = {e.id: e for e in call_res.output.entries}
                per_case_lat = total_lat // max(1, len(batch))
                out: list[DigestEvalCasePrediction] = []
                for idx, c in enumerate(batch, start=1):
                    assert c.owner_tier is not None
                    scored = by_bid.get(f"E{idx}")
                    out.append(
                        DigestEvalCasePrediction(
                            item_id=c.item_id,
                            entry_id=c.entry_id,
                            owner_tier=c.owner_tier,
                            predicted_tier=scored.tier if scored is not None else None,
                            predicted_gist=scored.gist if scored is not None else None,
                            predicted_rationale=scored.why if scored is not None else None,
                            latency_ms=per_case_lat,
                            prompt_tokens=(call_res.metrics.prompt_tokens if idx == 1 else 0),
                            completion_tokens=(
                                call_res.metrics.completion_tokens if idx == 1 else 0
                            ),
                            error=(None if scored is not None else "missing_entry_in_batch"),
                        )
                    )
                return out
            except Exception as exc:
                lat_ms = max(0, int((self.clock() - t0) * 1000))
                err_str = f"{type(exc).__name__}: {exc}"[:500]
                return [
                    DigestEvalCasePrediction(
                        item_id=c.item_id,
                        entry_id=c.entry_id,
                        owner_tier=c.owner_tier or 3,
                        predicted_tier=None,
                        latency_ms=lat_ms,
                        error=err_str,
                    )
                    for c in batch
                ]

        # Build ordered batch worklist using context-scaled batch sizes (1k §7, Q-G, MI-01)
        worklist: list[tuple[bool, list[DigestEvalCase]]] = []
        for item_cases in grouped.values():
            for i in range(0, len(item_cases), eval_ctx_budgets.digest_batch_size):
                worklist.append((False, item_cases[i : i + eval_ctx_budgets.digest_batch_size]))
            for i in range(0, len(item_cases), eval_ctx_budgets.digest_transcript_batch_size):
                worklist.append(
                    (True, item_cases[i : i + eval_ctx_budgets.digest_transcript_batch_size])
                )

        try:
            if exclusive_lock and self.engine is not None:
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
                        for use_tr, batch in worklist:
                            if (
                                max_duration_seconds is not None
                                and (self.clock() - run_start_mono) >= max_duration_seconds
                            ):
                                completed = False
                                abort_reason = "max_duration"
                                break
                            preds = await _run_batch(batch, use_transcript=use_tr)
                            target = transcript_preds if use_tr else headline_preds
                            for p in preds:
                                target[(p.item_id, p.entry_id)] = p
            else:
                for use_tr, batch in worklist:
                    if (
                        max_duration_seconds is not None
                        and (self.clock() - run_start_mono) >= max_duration_seconds
                    ):
                        completed = False
                        abort_reason = "max_duration"
                        break
                    eff_wait = lock_wait_seconds
                    if max_duration_seconds is not None:
                        rem = max(0.0, max_duration_seconds - (self.clock() - run_start_mono))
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
                                "max_duration"
                                if (
                                    max_duration_seconds is not None
                                    and (self.clock() - run_start_mono) >= max_duration_seconds
                                )
                                else "lock_timeout"
                            )
                            break
                        preds = await _run_batch(batch, use_transcript=use_tr)
                        target = transcript_preds if use_tr else headline_preds
                        for p in preds:
                            target[(p.item_id, p.entry_id)] = p
        except (KeyboardInterrupt, asyncio.CancelledError):
            completed = False
            abort_reason = "interrupted"

        finished_at = datetime.now(UTC)
        h_list = [
            headline_preds[(c.item_id, c.entry_id)]
            for c in rated_cases
            if (c.item_id, c.entry_id) in headline_preds
        ]
        t_list = [
            transcript_preds[(c.item_id, c.entry_id)]
            for c in rated_cases
            if (c.item_id, c.entry_id) in transcript_preds
        ]
        h_metrics = compute_digest_eval_metrics(h_list, highlight_tier=highlight_tier)
        t_metrics = compute_digest_eval_metrics(t_list, highlight_tier=highlight_tier)
        delta_hi_share = (
            (t_metrics.highlight_share - h_metrics.highlight_share)
            if (t_metrics.highlight_share is not None and h_metrics.highlight_share is not None)
            else None
        )
        delta_hi_agree = (
            (t_metrics.highlight_accuracy - h_metrics.highlight_accuracy)
            if (
                t_metrics.highlight_accuracy is not None
                and h_metrics.highlight_accuracy is not None
            )
            else None
        )

        comparisons: list[DigestEvalCaseComparison] = []
        for c in rated_cases:
            assert c.owner_tier is not None
            hp = headline_preds.get((c.item_id, c.entry_id))
            tp = transcript_preds.get((c.item_id, c.entry_id))
            comparisons.append(
                DigestEvalCaseComparison(
                    item_id=c.item_id,
                    feed_id=c.feed_id,
                    feed_title=c.feed_title,
                    item_title=c.item_title,
                    entry_id=c.entry_id,
                    headline=c.headline,
                    owner_tier=c.owner_tier,
                    headline_tier=hp.predicted_tier if hp else None,
                    transcript_tier=tp.predicted_tier if tp else None,
                    headline_gist=hp.predicted_gist if hp else None,
                    transcript_gist=tp.predicted_gist if tp else None,
                    headline_error=hp.error if hp else None,
                    transcript_error=tp.error if tp else None,
                )
            )

        provenance = EvalProvenance(
            runtime=self.settings.llm_runtime,
            model_name=eff_model,
            system_prompt_id=None,
            system_prompt_sha256=text_sha256(DIGEST_ENTRIES_SYSTEM_TEMPLATE),
            user_prompt_id=None,
            user_prompt_sha256=text_sha256(""),
            interest_profile_version=interest_profile_version,
            interest_profile_sha256=text_sha256(interest_profile_markdown),
            calibration_mode="off",
            calibration_max_examples=0,
            exclusive_lock=exclusive_lock,
            started_at=started_at,
            finished_at=finished_at,
        )
        return DigestEvalReport(
            schema_version="1i-digest-eval-v1",
            completed=completed,
            abort_reason=abort_reason,
            provenance=provenance,
            highlight_tier=highlight_tier,
            headline_metrics=h_metrics,
            transcript_metrics=t_metrics,
            delta_highlight_share_transcript_vs_headline=delta_hi_share,
            delta_highlight_agreement=delta_hi_agree,
            cases=comparisons,
        )


async def export_digest_eval_dataset(
    session: AsyncSession,
    *,
    feed_id: uuid.UUID | None = None,
    limit: int = 40,
) -> DigestEvalDataset:
    """Export timestamped non-sponsored digest entries with current transcripts (zero DB writes)."""
    app_settings = await session.get(AppSettings, 1)
    pad_s = (
        int(app_settings.audio_transcript_window_pad_seconds) if app_settings is not None else 10
    )
    max_words = (
        int(app_settings.audio_transcript_window_max_words) if app_settings is not None else 900
    )

    stmt = (
        sa.select(
            Item.id.label("item_id"),
            Item.feed_id,
            Item.title.label("item_title"),
            Feed.title.label("feed_title"),
            Feed.curation_instructions,
            ItemEnrichment.digest_entries,
            ItemTranscript.segments,
        )
        .join(Feed, Feed.id == Item.feed_id)
        .join(
            ItemEnrichment,
            sa.and_(ItemEnrichment.item_id == Item.id, ItemEnrichment.is_current.is_(True)),
        )
        .join(
            ItemTranscript,
            sa.and_(ItemTranscript.item_id == Item.id, ItemTranscript.is_current.is_(True)),
        )
        .where(ItemEnrichment.digest_entries.is_not(None))
        .order_by(sa.func.coalesce(Item.published_at, Item.fetched_at).desc(), Item.id.desc())
    )
    if feed_id is not None:
        stmt = stmt.where(Item.feed_id == feed_id)

    rows = (await session.execute(stmt)).all()
    cases: list[DigestEvalCase] = []
    feed_instr_map: dict[str, str] = {}

    for r in rows:
        if len(cases) >= limit:
            break
        entries = r.digest_entries if isinstance(r.digest_entries, list) else []
        segments = r.segments if isinstance(r.segments, list) else []
        if not entries or not segments:
            continue
        next_ts_map = compute_next_timestamp_map(entries)
        for e in entries:
            if len(cases) >= limit:
                break
            if not isinstance(e, dict) or e.get("sponsored"):
                continue
            ts = e.get("timestamp_seconds")
            if ts is None:
                continue
            entry_id = str(e.get("entry_id") or "").strip()
            headline = str(e.get("headline") or "").strip()
            if not entry_id or not headline:
                continue
            window_text = slice_transcript_window(
                segments,
                timestamp_seconds=int(ts),
                next_timestamp_seconds=next_ts_map.get(entry_id),
                pad_seconds=pad_s,
                max_words=max_words,
            )
            word_cnt = len(window_text.split())
            if word_cnt < MIN_TRANSCRIPT_WINDOW_WORDS:
                continue
            raw_links = e.get("links")
            domains = [
                str(lk.get("domain")).strip()
                for lk in (raw_links if isinstance(raw_links, list) else [])
                if isinstance(lk, dict) and str(lk.get("domain") or "").strip()
            ]
            raw_tier = e.get("relevance_tier")
            stored_tier = (
                int(raw_tier) if isinstance(raw_tier, int) and 1 <= raw_tier <= 5 else None
            )
            feed_instr_map[str(r.feed_id)] = r.curation_instructions or ""
            cases.append(
                DigestEvalCase(
                    item_id=r.item_id,
                    feed_id=r.feed_id,
                    feed_title=r.feed_title,
                    item_title=r.item_title,
                    entry_id=entry_id,
                    section=e.get("section"),
                    headline=headline,
                    source_excerpt=str(e.get("source_excerpt") or ""),
                    link_domains=domains,
                    timestamp_seconds=int(ts),
                    stored_headline_tier=stored_tier,
                    stored_headline_gist=(
                        str(e.get("gist")) if e.get("gist") is not None else None
                    ),
                    transcript_window=window_text,
                    owner_tier=None,
                    owner_note=None,
                )
            )

    return DigestEvalDataset(
        schema_version="1i-digest-eval-v1",
        exported_at=datetime.now(UTC),
        source="database",
        feed_curation_instructions_by_feed=feed_instr_map,
        cases=cases,
    )
