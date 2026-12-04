"""Pure offline relevance evaluation schemas, metrics (ROC-AUC/alignment) & report diffing (1g
§6)."""

from __future__ import annotations

import hashlib
import math
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

EVAL_SCHEMA_VERSION = "1g-eval-v1"
DIGEST_EVAL_SCHEMA_VERSION = "1i-digest-eval-v1"
MAX_EVAL_EXTRACTED_CHARS = 24_000
MAX_EVAL_RAW_SUMMARY_CHARS = 32_768


class EvalResearchSource(BaseModel):
    source_url: str
    source_type: str
    title: str | None = None
    page_count: int | None = None
    excerpt: str


class EvalBaselineSnapshot(BaseModel):
    enrichment_id: uuid.UUID | None = None
    enrichment_status: str | None = None
    relevance_tier: int | None = Field(default=None, ge=1, le=5)
    depth_type: str | None = None
    prompt_config_id: uuid.UUID | None = None
    user_prompt_config_id: uuid.UUID | None = None
    interest_profile_version: int | None = None
    model_name: str | None = None
    feed_instructions_hash: str | None = None
    calibration_examples_hash: str | None = None
    calibration_example_item_ids: list[str] = Field(default_factory=list)
    had_research_context: bool = False


class EvalCase(BaseModel):
    item_id: uuid.UUID
    feed_id: uuid.UUID
    feed_title: str
    title: str
    author: str | None = None
    raw_url: str
    canonical_url: str
    cluster_id: uuid.UUID | None = None
    published_at: datetime | None = None
    extraction_status: str = "fallback_rss"
    extracted_text: str | None = None
    raw_summary: str | None = None
    research_sources: list[EvalResearchSource] = Field(default_factory=list)
    feed_curation_instructions: str = ""
    active_feed_notes: list[str] = Field(default_factory=list)
    label: Literal["thumbs_up", "thumbs_down"]
    reason_text: str | None = None
    feedback_effective_ts: datetime
    baseline_snapshot: EvalBaselineSnapshot = Field(default_factory=EvalBaselineSnapshot)


class EvalDataset(BaseModel):
    schema_version: Literal["1g-eval-v1"] = "1g-eval-v1"
    exported_at: datetime
    source: Literal["database", "fixture"]
    cases: list[EvalCase]


class EvalCasePrediction(BaseModel):
    item_id: uuid.UUID
    feed_id: uuid.UUID
    feed_title: str
    title: str
    label: Literal["thumbs_up", "thumbs_down"]
    reason_text: str | None = None
    baseline_tier: int | None = None
    predicted_tier: int | None = Field(default=None, ge=1, le=5)
    predicted_depth_type: str | None = None
    predicted_rationale: str | None = None
    aligned: bool | None = None
    calibration_examples_used: int = 0
    calibration_example_item_ids: list[str] = Field(default_factory=list)
    calibration_examples_hash: str | None = None
    feed_instructions_hash: str | None = None
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    parse_retries: int = 0
    error: str | None = None


class FeedEvalSummary(BaseModel):
    feed_id: uuid.UUID
    feed_title: str
    evaluated_cases: int
    thumbs_up_count: int
    thumbs_down_count: int
    alignment_accuracy: float | None = None
    mean_pos_tier: float | None = None
    mean_neg_tier: float | None = None


class EvalMetrics(BaseModel):
    total_cases: int
    evaluated_cases: int
    failed_cases: int
    thumbs_up_count: int
    thumbs_down_count: int
    pairwise_concordance: float | None = None
    mean_pos_tier: float | None = None
    mean_neg_tier: float | None = None
    mean_tier_separation: float | None = None
    alignment_accuracy: float | None = None
    strict_positive_rate: float | None = None
    thumbs_up_aligned_rate: float | None = None
    thumbs_down_aligned_rate: float | None = None
    correction_rate: float | None = None
    tier_histogram: dict[str, int]
    tier5_share: float | None = None
    parse_retry_rate: float | None = None
    p50_latency_ms: int | None = None
    p95_latency_ms: int | None = None
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    per_feed: list[FeedEvalSummary] = Field(default_factory=list)


class EvalProvenance(BaseModel):
    runtime: str
    model_name: str
    system_prompt_id: uuid.UUID | None = None
    system_prompt_sha256: str
    user_prompt_id: uuid.UUID | None = None
    user_prompt_sha256: str
    interest_profile_version: int | None = None
    interest_profile_sha256: str
    calibration_mode: Literal["leave_one_out", "temporal", "off"]
    calibration_max_examples: int = 6
    exclusive_lock: bool = False
    started_at: datetime
    finished_at: datetime


class EvalReport(BaseModel):
    schema_version: Literal["1g-eval-v1"] = "1g-eval-v1"
    completed: bool = True
    abort_reason: Literal["lock_timeout", "max_duration", "interrupted"] | None = None
    provenance: EvalProvenance
    metrics: EvalMetrics
    predictions: list[EvalCasePrediction]


class EvalItemDelta(BaseModel):
    item_id: uuid.UUID
    feed_title: str
    title: str
    label: Literal["thumbs_up", "thumbs_down"]
    baseline_tier: int | None
    candidate_tier: int | None
    baseline_error: str | None = None
    candidate_error: str | None = None
    status: Literal["improved", "regressed", "unchanged"]


class EvalComparison(BaseModel):
    shared_cases: int
    only_in_baseline_count: int
    only_in_candidate_count: int
    baseline_metrics: EvalMetrics
    candidate_metrics: EvalMetrics
    delta_pairwise_concordance: float | None = None
    delta_alignment_accuracy: float | None = None
    delta_mean_tier_separation: float | None = None
    delta_strict_positive_rate: float | None = None
    delta_correction_rate: float | None = None
    delta_p50_latency_ms: int | None = None
    improved: list[EvalItemDelta] = Field(default_factory=list)
    regressed: list[EvalItemDelta] = Field(default_factory=list)
    unchanged_count: int = 0


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_prediction_aligned(
    label: Literal["thumbs_up", "thumbs_down"],
    predicted_tier: int | None,
) -> bool | None:
    """thumbs_up aligns with tier >= 3; thumbs_down aligns with tier <= 2."""
    if predicted_tier is None:
        return None
    if label == "thumbs_up":
        return predicted_tier >= 3
    return predicted_tier <= 2


def _percentile(sorted_vals: Sequence[int], pct: float) -> int | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (len(sorted_vals) - 1) * pct
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_vals[low]
    weight = rank - low
    return round(sorted_vals[low] * (1.0 - weight) + sorted_vals[high] * weight)


def compute_eval_metrics(predictions: Sequence[EvalCasePrediction]) -> EvalMetrics:
    """Compute ROC-AUC concordance, tier separation, alignment, correction & latency metrics."""
    total_cases = len(predictions)
    evaluated = [p for p in predictions if p.predicted_tier is not None and p.error is None]
    failed_cases = total_cases - len(evaluated)

    pos_tiers = [p.predicted_tier for p in evaluated if p.label == "thumbs_up" and p.predicted_tier]
    neg_tiers = [
        p.predicted_tier for p in evaluated if p.label == "thumbs_down" and p.predicted_tier
    ]

    mean_pos: float | None = (sum(pos_tiers) / len(pos_tiers)) if pos_tiers else None
    mean_neg: float | None = (sum(neg_tiers) / len(neg_tiers)) if neg_tiers else None
    separation: float | None = (
        (mean_pos - mean_neg) if (mean_pos is not None and mean_neg is not None) else None
    )

    # Pairwise concordance (ROC-AUC) across all (pos, neg) pairs
    concordance: float | None = None
    if pos_tiers and neg_tiers:
        wins = 0.0
        total_pairs = len(pos_tiers) * len(neg_tiers)
        for pt in pos_tiers:
            for nt in neg_tiers:
                if pt > nt:
                    wins += 1.0
                elif pt == nt:
                    wins += 0.5
        concordance = wins / total_pairs

    aligned_count = 0
    pos_aligned = 0
    strict_pos = 0
    neg_aligned = 0
    corrective_total = 0
    corrective_fixed = 0
    histogram = {str(t): 0 for t in range(1, 6)}
    retry_cases = 0

    by_feed: dict[uuid.UUID, list[EvalCasePrediction]] = {}
    for p in evaluated:
        tier = p.predicted_tier
        assert tier is not None
        histogram[str(tier)] += 1
        if p.parse_retries > 0:
            retry_cases += 1

        aligned = is_prediction_aligned(p.label, tier)
        if aligned:
            aligned_count += 1
        if p.label == "thumbs_up":
            if tier >= 3:
                pos_aligned += 1
            if tier >= 4:
                strict_pos += 1
            if p.baseline_tier is not None and p.baseline_tier <= 2:
                corrective_total += 1
                if tier >= 3:
                    corrective_fixed += 1
        else:
            if tier <= 2:
                neg_aligned += 1
            if p.baseline_tier is not None and p.baseline_tier >= 3:
                corrective_total += 1
                if tier <= 2:
                    corrective_fixed += 1

        by_feed.setdefault(p.feed_id, []).append(p)

    eval_n = len(evaluated)
    latencies = sorted(p.latency_ms for p in evaluated)

    per_feed: list[FeedEvalSummary] = []
    for fid, feed_preds in sorted(
        by_feed.items(),
        key=lambda kv: (kv[1][0].feed_title.lower(), str(kv[0])),
    ):
        f_pos = [
            p.predicted_tier for p in feed_preds if p.label == "thumbs_up" and p.predicted_tier
        ]
        f_neg = [
            p.predicted_tier for p in feed_preds if p.label == "thumbs_down" and p.predicted_tier
        ]
        f_aligned = sum(1 for p in feed_preds if is_prediction_aligned(p.label, p.predicted_tier))
        per_feed.append(
            FeedEvalSummary(
                feed_id=fid,
                feed_title=feed_preds[0].feed_title,
                evaluated_cases=len(feed_preds),
                thumbs_up_count=len(f_pos),
                thumbs_down_count=len(f_neg),
                alignment_accuracy=(f_aligned / len(feed_preds)) if feed_preds else None,
                mean_pos_tier=(sum(f_pos) / len(f_pos)) if f_pos else None,
                mean_neg_tier=(sum(f_neg) / len(f_neg)) if f_neg else None,
            )
        )

    return EvalMetrics(
        total_cases=total_cases,
        evaluated_cases=eval_n,
        failed_cases=failed_cases,
        thumbs_up_count=len(pos_tiers),
        thumbs_down_count=len(neg_tiers),
        pairwise_concordance=concordance,
        mean_pos_tier=mean_pos,
        mean_neg_tier=mean_neg,
        mean_tier_separation=separation,
        alignment_accuracy=(aligned_count / eval_n) if eval_n else None,
        strict_positive_rate=(strict_pos / len(pos_tiers)) if pos_tiers else None,
        thumbs_up_aligned_rate=(pos_aligned / len(pos_tiers)) if pos_tiers else None,
        thumbs_down_aligned_rate=(neg_aligned / len(neg_tiers)) if neg_tiers else None,
        correction_rate=(corrective_fixed / corrective_total) if corrective_total else None,
        tier_histogram=histogram,
        tier5_share=(histogram["5"] / eval_n) if eval_n else None,
        parse_retry_rate=(retry_cases / eval_n) if eval_n else None,
        p50_latency_ms=_percentile(latencies, 0.50),
        p95_latency_ms=_percentile(latencies, 0.95),
        total_prompt_tokens=sum(p.prompt_tokens for p in predictions),
        total_completion_tokens=sum(p.completion_tokens for p in predictions),
        per_feed=per_feed,
    )


def _diff_opt_float(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    return b - a


def _diff_opt_int(a: int | None, b: int | None) -> int | None:
    if a is None or b is None:
        return None
    return b - a


def _classify_item_delta(
    base: EvalCasePrediction,
    cand: EvalCasePrediction,
) -> Literal["improved", "regressed", "unchanged"]:
    base_ok = base.predicted_tier is not None and base.error is None
    cand_ok = cand.predicted_tier is not None and cand.error is None
    if not base_ok and cand_ok:
        return "improved"
    if base_ok and not cand_ok:
        return "regressed"
    if not base_ok and not cand_ok:
        return "unchanged"
    assert base.predicted_tier is not None and cand.predicted_tier is not None
    if base.predicted_tier == cand.predicted_tier:
        return "unchanged"
    if cand.label == "thumbs_up":
        return "improved" if cand.predicted_tier > base.predicted_tier else "regressed"
    return "improved" if cand.predicted_tier < base.predicted_tier else "regressed"


def compare_eval_reports(baseline: EvalReport, candidate: EvalReport) -> EvalComparison:
    """Compare two EvalReports on their shared item_id intersection (1g §6.1)."""
    base_by_id = {p.item_id: p for p in baseline.predictions}
    cand_by_id = {p.item_id: p for p in candidate.predictions}

    shared_ids = sorted(set(base_by_id) & set(cand_by_id), key=str)
    only_base = len(set(base_by_id) - set(cand_by_id))
    only_cand = len(set(cand_by_id) - set(base_by_id))

    shared_base = [base_by_id[iid] for iid in shared_ids]
    shared_cand = [cand_by_id[iid] for iid in shared_ids]

    base_metrics = compute_eval_metrics(shared_base)
    cand_metrics = compute_eval_metrics(shared_cand)

    improved: list[EvalItemDelta] = []
    regressed: list[EvalItemDelta] = []
    unchanged_count = 0

    for iid in shared_ids:
        b = base_by_id[iid]
        c = cand_by_id[iid]
        status = _classify_item_delta(b, c)
        if status == "unchanged":
            unchanged_count += 1
            continue
        delta = EvalItemDelta(
            item_id=iid,
            feed_title=c.feed_title,
            title=c.title,
            label=c.label,
            baseline_tier=b.predicted_tier,
            candidate_tier=c.predicted_tier,
            baseline_error=b.error,
            candidate_error=c.error,
            status=status,
        )
        if status == "improved":
            improved.append(delta)
        else:
            regressed.append(delta)

    return EvalComparison(
        shared_cases=len(shared_ids),
        only_in_baseline_count=only_base,
        only_in_candidate_count=only_cand,
        baseline_metrics=base_metrics,
        candidate_metrics=cand_metrics,
        delta_pairwise_concordance=_diff_opt_float(
            base_metrics.pairwise_concordance, cand_metrics.pairwise_concordance
        ),
        delta_alignment_accuracy=_diff_opt_float(
            base_metrics.alignment_accuracy, cand_metrics.alignment_accuracy
        ),
        delta_mean_tier_separation=_diff_opt_float(
            base_metrics.mean_tier_separation, cand_metrics.mean_tier_separation
        ),
        delta_strict_positive_rate=_diff_opt_float(
            base_metrics.strict_positive_rate, cand_metrics.strict_positive_rate
        ),
        delta_correction_rate=_diff_opt_float(
            base_metrics.correction_rate, cand_metrics.correction_rate
        ),
        delta_p50_latency_ms=_diff_opt_int(
            base_metrics.p50_latency_ms, cand_metrics.p50_latency_ms
        ),
        improved=improved,
        regressed=regressed,
        unchanged_count=unchanged_count,
    )


def _fmt_pct(val: float | None) -> str:
    return f"{val * 100:.1f}%" if val is not None else "n/a"


def _fmt_float(val: float | None, *, signed: bool = False) -> str:
    if val is None:
        return "n/a"
    return f"{val:+.2f}" if signed else f"{val:.2f}"


def format_eval_summary_table(report: EvalReport) -> str:
    """Render a concise human-readable CLI summary for an EvalReport."""
    m = report.metrics
    p = report.provenance
    status_line = (
        "COMPLETED" if report.completed else f"PARTIAL (abort_reason={report.abort_reason})"
    )
    lines = [
        f"SmartRSS Offline Relevance Evaluation [{status_line}]",
        f"  Model:        {p.model_name} ({p.runtime})",
        f"  Calibration:  mode={p.calibration_mode} (max={p.calibration_max_examples})",
        f"  Cases:        {m.evaluated_cases}/{m.total_cases} evaluated "
        f"(failed={m.failed_cases}, up={m.thumbs_up_count}, down={m.thumbs_down_count})",
        f"  Concordance:  {_fmt_pct(m.pairwise_concordance)} (ROC-AUC)",
        f"  Alignment:    {_fmt_pct(m.alignment_accuracy)} "
        f"(up>=3: {_fmt_pct(m.thumbs_up_aligned_rate)}, "
        f"up>=4: {_fmt_pct(m.strict_positive_rate)}, "
        f"down<=2: {_fmt_pct(m.thumbs_down_aligned_rate)})",
        f"  Separation:   {_fmt_float(m.mean_tier_separation, signed=True)} "
        f"(pos={_fmt_float(m.mean_pos_tier)}, neg={_fmt_float(m.mean_neg_tier)})",
        f"  Correction:   {_fmt_pct(m.correction_rate)}",
        "  Tier Dist:    "
        + " ".join(f"T{t}={m.tier_histogram.get(str(t), 0)}" for t in range(1, 6))
        + f" (T5 share={_fmt_pct(m.tier5_share)})",
        f"  Latency:      p50={m.p50_latency_ms}ms p95={m.p95_latency_ms}ms "
        f"(tokens: prompt={m.total_prompt_tokens}, completion={m.total_completion_tokens})",
    ]
    return "\n".join(lines)


def format_eval_comparison_table(comp: EvalComparison) -> str:
    """Render a concise human-readable before/after diff for EvalComparison."""
    lines = [
        f"SmartRSS Eval Comparison (shared={comp.shared_cases}, "
        f"only_baseline={comp.only_in_baseline_count}, "
        f"only_candidate={comp.only_in_candidate_count})",
        f"  Concordance:  {_fmt_pct(comp.baseline_metrics.pairwise_concordance)} -> "
        f"{_fmt_pct(comp.candidate_metrics.pairwise_concordance)} "
        f"(delta={_fmt_pct(comp.delta_pairwise_concordance)})",
        f"  Alignment:    {_fmt_pct(comp.baseline_metrics.alignment_accuracy)} -> "
        f"{_fmt_pct(comp.candidate_metrics.alignment_accuracy)} "
        f"(delta={_fmt_pct(comp.delta_alignment_accuracy)})",
        f"  Separation:   {_fmt_float(comp.baseline_metrics.mean_tier_separation, signed=True)} -> "
        f"{_fmt_float(comp.candidate_metrics.mean_tier_separation, signed=True)} "
        f"(delta={_fmt_float(comp.delta_mean_tier_separation, signed=True)})",
        f"  Correction:   {_fmt_pct(comp.baseline_metrics.correction_rate)} -> "
        f"{_fmt_pct(comp.candidate_metrics.correction_rate)} "
        f"(delta={_fmt_pct(comp.delta_correction_rate)})",
        f"  Items:        improved={len(comp.improved)}, regressed={len(comp.regressed)}, "
        f"unchanged={comp.unchanged_count}",
    ]
    if comp.improved:
        lines.append("  Improved:")
        for d in comp.improved[:10]:
            lines.append(
                f"    + [{d.label}] T{d.baseline_tier}->T{d.candidate_tier} "
                f"({d.feed_title}) {d.title}"
            )
    if comp.regressed:
        lines.append("  Regressed:")
        for d in comp.regressed[:10]:
            lines.append(
                f"    - [{d.label}] T{d.baseline_tier}->T{d.candidate_tier} "
                f"({d.feed_title}) {d.title}"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Milestone 1i — Digest-Entry Tier Evaluation Mode (FR-AUD-10, DP-17)
# ---------------------------------------------------------------------------


class DigestEvalCase(BaseModel):
    item_id: uuid.UUID
    feed_id: uuid.UUID
    feed_title: str
    item_title: str
    entry_id: str
    section: str | None = None
    headline: str
    source_excerpt: str = ""
    link_domains: list[str] = Field(default_factory=list)
    timestamp_seconds: int | None = None
    stored_headline_tier: int | None = Field(default=None, ge=1, le=5)
    stored_headline_gist: str | None = None
    transcript_window: str = ""
    owner_tier: int | None = Field(default=None, ge=1, le=5)
    owner_note: str | None = None


class DigestEvalDataset(BaseModel):
    schema_version: Literal["1i-digest-eval-v1"] = "1i-digest-eval-v1"
    exported_at: datetime
    source: Literal["database", "fixture"]
    feed_curation_instructions_by_feed: dict[str, str] = Field(default_factory=dict)
    cases: list[DigestEvalCase]


class DigestEvalCasePrediction(BaseModel):
    item_id: uuid.UUID
    entry_id: str
    owner_tier: int = Field(ge=1, le=5)
    predicted_tier: int | None = Field(default=None, ge=1, le=5)
    predicted_gist: str | None = None
    predicted_rationale: str | None = None
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str | None = None


class DigestEvalCaseComparison(BaseModel):
    item_id: uuid.UUID
    feed_id: uuid.UUID
    feed_title: str
    item_title: str
    entry_id: str
    headline: str
    owner_tier: int = Field(ge=1, le=5)
    headline_tier: int | None = Field(default=None, ge=1, le=5)
    transcript_tier: int | None = Field(default=None, ge=1, le=5)
    headline_gist: str | None = None
    transcript_gist: str | None = None
    headline_error: str | None = None
    transcript_error: str | None = None


class DigestEvalModeMetrics(BaseModel):
    evaluated_cases: int
    failed_cases: int
    exact_tier_agreement: float | None = None
    within_one_agreement: float | None = None
    mae: float | None = None
    pairwise_concordance: float | None = None
    highlight_threshold: int = 4
    highlight_share: float | None = None
    owner_highlight_share: float | None = None
    delta_highlight_share: float | None = None
    highlight_accuracy: float | None = None
    highlight_precision: float | None = None
    highlight_recall: float | None = None
    highlight_f1: float | None = None
    tier_histogram: dict[str, int]
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    p50_latency_ms: int | None = None


class DigestEvalReport(BaseModel):
    schema_version: Literal["1i-digest-eval-v1"] = "1i-digest-eval-v1"
    completed: bool = True
    abort_reason: Literal["lock_timeout", "max_duration", "interrupted"] | None = None
    provenance: EvalProvenance
    highlight_tier: int = Field(default=4, ge=1, le=5)
    headline_metrics: DigestEvalModeMetrics
    transcript_metrics: DigestEvalModeMetrics
    delta_highlight_share_transcript_vs_headline: float | None = None
    delta_highlight_agreement: float | None = None
    cases: list[DigestEvalCaseComparison] = Field(default_factory=list)


def compute_digest_eval_metrics(
    predictions: Sequence[DigestEvalCasePrediction],
    *,
    highlight_tier: int = 4,
) -> DigestEvalModeMetrics:
    """Compute agreement, MAE, pairwise concordance & highlight-share metrics vs owner_tier."""
    evaluated = [p for p in predictions if p.predicted_tier is not None and p.error is None]
    failed = len(predictions) - len(evaluated)
    histogram = {str(t): 0 for t in range(1, 6)}

    eval_n = len(evaluated)
    exact = 0
    within_one = 0
    abs_err_sum = 0
    tp = fp = tn = fn = 0
    pred_highlights = 0
    owner_highlights = 0

    for p in evaluated:
        pt = p.predicted_tier
        assert pt is not None
        ot = p.owner_tier
        histogram[str(pt)] += 1
        diff = abs(pt - ot)
        abs_err_sum += diff
        if diff == 0:
            exact += 1
        if diff <= 1:
            within_one += 1
        pred_hi = pt >= highlight_tier
        owner_hi = ot >= highlight_tier
        if pred_hi:
            pred_highlights += 1
        if owner_hi:
            owner_highlights += 1
        if pred_hi and owner_hi:
            tp += 1
        elif pred_hi and not owner_hi:
            fp += 1
        elif not pred_hi and owner_hi:
            fn += 1
        else:
            tn += 1

    # Pairwise concordance across all pairs with strictly ordered owner_tier
    concordance: float | None = None
    if eval_n >= 2:
        wins = 0.0
        pairs = 0
        for i in range(eval_n):
            for j in range(i + 1, eval_n):
                pi = evaluated[i]
                pj = evaluated[j]
                if pi.owner_tier == pj.owner_tier:
                    continue
                pairs += 1
                assert pi.predicted_tier is not None and pj.predicted_tier is not None
                if (pi.owner_tier > pj.owner_tier and pi.predicted_tier > pj.predicted_tier) or (
                    pj.owner_tier > pi.owner_tier and pj.predicted_tier > pi.predicted_tier
                ):
                    wins += 1.0
                elif pi.predicted_tier == pj.predicted_tier:
                    wins += 0.5
        if pairs > 0:
            concordance = wins / pairs

    highlight_share = (pred_highlights / eval_n) if eval_n else None
    owner_highlight_share = (owner_highlights / eval_n) if eval_n else None
    delta_highlight_share = (
        (highlight_share - owner_highlight_share)
        if (highlight_share is not None and owner_highlight_share is not None)
        else None
    )
    highlight_accuracy = ((tp + tn) / eval_n) if eval_n else None
    highlight_precision = (tp / (tp + fp)) if (tp + fp) > 0 else None
    highlight_recall = (tp / (tp + fn)) if (tp + fn) > 0 else None
    highlight_f1: float | None = None
    if (
        highlight_precision is not None
        and highlight_recall is not None
        and (highlight_precision + highlight_recall) > 0
    ):
        highlight_f1 = (
            2.0 * highlight_precision * highlight_recall / (highlight_precision + highlight_recall)
        )

    latencies = sorted(p.latency_ms for p in evaluated)
    return DigestEvalModeMetrics(
        evaluated_cases=eval_n,
        failed_cases=failed,
        exact_tier_agreement=(exact / eval_n) if eval_n else None,
        within_one_agreement=(within_one / eval_n) if eval_n else None,
        mae=(abs_err_sum / eval_n) if eval_n else None,
        pairwise_concordance=concordance,
        highlight_threshold=highlight_tier,
        highlight_share=highlight_share,
        owner_highlight_share=owner_highlight_share,
        delta_highlight_share=delta_highlight_share,
        highlight_accuracy=highlight_accuracy,
        highlight_precision=highlight_precision,
        highlight_recall=highlight_recall,
        highlight_f1=highlight_f1,
        tier_histogram=histogram,
        total_prompt_tokens=sum(p.prompt_tokens for p in predictions),
        total_completion_tokens=sum(p.completion_tokens for p in predictions),
        p50_latency_ms=_percentile(latencies, 0.50),
    )


def format_digest_eval_summary_table(report: DigestEvalReport) -> str:
    """Render a concise side-by-side comparison of headline vs transcript tiering (FR-AUD-10)."""
    hm = report.headline_metrics
    tm = report.transcript_metrics
    status_line = (
        "COMPLETED" if report.completed else f"PARTIAL (abort_reason={report.abort_reason})"
    )
    lines = [
        f"SmartRSS Digest-Entry Tier Evaluation [{status_line}]",
        f"  Model:             {report.provenance.model_name} ({report.provenance.runtime})",
        f"  Highlight Tier:    >= T{report.highlight_tier}  "
        f"(owner highlight share={_fmt_pct(hm.owner_highlight_share)})",
        f"  Cases Evaluated:   headline={hm.evaluated_cases} (failed={hm.failed_cases}) | "
        f"transcript={tm.evaluated_cases} (failed={tm.failed_cases})",
        f"  Exact Agreement:   headline={_fmt_pct(hm.exact_tier_agreement)} | "
        f"transcript={_fmt_pct(tm.exact_tier_agreement)}",
        f"  Within-1 Agree:    headline={_fmt_pct(hm.within_one_agreement)} | "
        f"transcript={_fmt_pct(tm.within_one_agreement)}",
        f"  MAE (tiers):       headline={_fmt_float(hm.mae)} | transcript={_fmt_float(tm.mae)}",
        f"  Concordance:       headline={_fmt_pct(hm.pairwise_concordance)} | "
        f"transcript={_fmt_pct(tm.pairwise_concordance)}",
        f"  Highlight Share:   headline={_fmt_pct(hm.highlight_share)} | "
        f"transcript={_fmt_pct(tm.highlight_share)} "
        f"(delta={_fmt_pct(report.delta_highlight_share_transcript_vs_headline)})",
        f"  Highlight Acc/F1:  "
        f"headline={_fmt_pct(hm.highlight_accuracy)}/{_fmt_pct(hm.highlight_f1)} | "
        f"transcript={_fmt_pct(tm.highlight_accuracy)}/{_fmt_pct(tm.highlight_f1)} "
        f"(delta_acc={_fmt_pct(report.delta_highlight_agreement)})",
        f"  Tokens (P/C):      headline={hm.total_prompt_tokens}/{hm.total_completion_tokens} | "
        f"transcript={tm.total_prompt_tokens}/{tm.total_completion_tokens}",
    ]
    return "\n".join(lines)
