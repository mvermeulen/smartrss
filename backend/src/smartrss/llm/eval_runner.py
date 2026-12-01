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

from sqlalchemy.ext.asyncio import AsyncEngine

from smartrss.config import Settings, get_settings
from smartrss.domain.evaluation import (
    EvalCase,
    EvalCasePrediction,
    EvalDataset,
    EvalProvenance,
    EvalReport,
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
    MIN_ARTICLE_CONTENT_TOKENS,
    MIN_RESEARCH_FALLBACK_TOKENS,
    SUMMARY_FALLBACK_MAX_TOKENS,
    BuiltEnrichmentPrompt,
    CalibrationExamplePromptInput,
    ResearchSourcePromptInput,
    build_enrichment_prompt,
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
) -> tuple[BuiltEnrichmentPrompt, EnrichmentCallResult]:
    """Run build_enrichment_prompt + LLMAdapter.enrich with full Y-10 / 1f overflow recovery."""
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
            max(max_output_tokens, 1280)
            if want_rc and llm_adapter.effective_num_ctx >= 4096
            else max_output_tokens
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
            effective_num_ctx=llm_adapter.effective_num_ctx,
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
                estimated_prompt_tokens=built_prompt.estimated_prompt_tokens,
                estimated_system_tokens=built_prompt.estimated_system_tokens,
                include_research_context=True,
            )
        return await llm_adapter.enrich(
            built_prompt.messages,
            model=model_name,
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
            effective_num_ctx=llm_adapter.effective_num_ctx,
            max_output_tokens=max_output_tokens,
            context_limit_tokens=last_exc.context_limit_tokens,
        )
        retry_res = (
            compute_overflow_retry_research_budget(
                previous_research_budget=built.research_budget_tokens,
                previous_research_estimated_tokens=built.research_estimated_tokens,
                estimated_prompt_tokens=built.estimated_prompt_tokens,
                actual_prompt_tokens=last_exc.actual_prompt_tokens,
                effective_num_ctx=llm_adapter.effective_num_ctx,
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

    async def run(
        self,
        dataset: EvalDataset,
        *,
        model_name: str | None = None,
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

        eff_model = (model_name or "").strip() or self.settings.llm_chat_model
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
