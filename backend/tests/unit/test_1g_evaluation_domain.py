"""Unit tests for Milestone 1g offline relevance evaluation metrics & comparison (1g-T11)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from smartrss.domain.evaluation import (
    EvalCasePrediction,
    EvalProvenance,
    EvalReport,
    compare_eval_reports,
    compute_eval_metrics,
    format_eval_comparison_table,
    format_eval_summary_table,
    is_prediction_aligned,
    text_sha256,
)

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def _pred(
    *,
    item_id: uuid.UUID | None = None,
    feed_id: uuid.UUID | None = None,
    feed_title: str = "Feed A",
    title: str = "Article",
    label: str = "thumbs_up",
    baseline_tier: int | None = None,
    predicted_tier: int | None = 4,
    latency_ms: int = 100,
    parse_retries: int = 0,
    error: str | None = None,
) -> EvalCasePrediction:
    return EvalCasePrediction(
        item_id=item_id or uuid.uuid4(),
        feed_id=feed_id or uuid.UUID("11111111-1111-1111-1111-111111111111"),
        feed_title=feed_title,
        title=title,
        label=label,  # type: ignore[arg-type]
        baseline_tier=baseline_tier,
        predicted_tier=predicted_tier,
        aligned=is_prediction_aligned(label, predicted_tier),  # type: ignore[arg-type]
        latency_ms=latency_ms,
        prompt_tokens=200,
        completion_tokens=60,
        parse_retries=parse_retries,
        error=error,
    )


def _make_report(preds: list[EvalCasePrediction], *, completed: bool = True) -> EvalReport:
    return EvalReport(
        completed=completed,
        abort_reason=None if completed else "lock_timeout",
        provenance=EvalProvenance(
            runtime="ollama",
            model_name="test-model",
            system_prompt_sha256=text_sha256("sys"),
            user_prompt_sha256=text_sha256("usr"),
            interest_profile_sha256=text_sha256("ip"),
            calibration_mode="leave_one_out",
            calibration_max_examples=6,
            started_at=NOW,
            finished_at=NOW,
        ),
        metrics=compute_eval_metrics(preds),
        predictions=preds,
    )


def test_1g_t11_roc_auc_perfect_inverted_ties_and_single_class() -> None:
    # Perfect separation: pos=[5,4], neg=[2,1] -> ROC-AUC=1.0, separation=3.0
    m_perf = compute_eval_metrics(
        [
            _pred(label="thumbs_up", predicted_tier=5, baseline_tier=2, latency_ms=100),
            _pred(label="thumbs_up", predicted_tier=4, baseline_tier=4, latency_ms=200),
            _pred(label="thumbs_down", predicted_tier=2, baseline_tier=4, latency_ms=300),
            _pred(label="thumbs_down", predicted_tier=1, baseline_tier=1, latency_ms=400),
        ]
    )
    assert m_perf.pairwise_concordance == pytest.approx(1.0)
    assert m_perf.mean_pos_tier == pytest.approx(4.5)
    assert m_perf.mean_neg_tier == pytest.approx(1.5)
    assert m_perf.mean_tier_separation == pytest.approx(3.0)
    assert m_perf.alignment_accuracy == pytest.approx(1.0)
    assert m_perf.strict_positive_rate == pytest.approx(1.0)
    assert m_perf.correction_rate == pytest.approx(1.0)  # both misclassified baselines fixed
    assert m_perf.tier5_share == pytest.approx(0.25)
    assert m_perf.p50_latency_ms == 250
    assert m_perf.p95_latency_ms == 385

    # Completely inverted: pos=[1], neg=[5] -> ROC-AUC=0.0
    m_inv = compute_eval_metrics(
        [
            _pred(label="thumbs_up", predicted_tier=1),
            _pred(label="thumbs_down", predicted_tier=5),
        ]
    )
    assert m_inv.pairwise_concordance == pytest.approx(0.0)
    assert m_inv.alignment_accuracy == pytest.approx(0.0)

    # Ties: pos=[3], neg=[3] -> ROC-AUC=0.5, separation=0.0
    m_tie = compute_eval_metrics(
        [
            _pred(label="thumbs_up", predicted_tier=3, parse_retries=1),
            _pred(label="thumbs_down", predicted_tier=3),
        ]
    )
    assert m_tie.pairwise_concordance == pytest.approx(0.5)
    assert m_tie.mean_tier_separation == pytest.approx(0.0)
    assert m_tie.strict_positive_rate == pytest.approx(0.0)
    assert m_tie.thumbs_up_aligned_rate == pytest.approx(1.0)
    assert m_tie.thumbs_down_aligned_rate == pytest.approx(0.0)
    assert m_tie.parse_retry_rate == pytest.approx(0.5)

    # Single-class & failed-case handling -> concordance and separation are None
    m_single = compute_eval_metrics(
        [
            _pred(label="thumbs_up", predicted_tier=4),
            _pred(label="thumbs_down", predicted_tier=None, error="timeout"),
        ]
    )
    assert m_single.total_cases == 2
    assert m_single.evaluated_cases == 1
    assert m_single.failed_cases == 1
    assert m_single.pairwise_concordance is None
    assert m_single.mean_tier_separation is None
    assert is_prediction_aligned("thumbs_up", None) is None

    # Empty list
    m_empty = compute_eval_metrics([])
    assert m_empty.evaluated_cases == 0
    assert m_empty.p50_latency_ms is None


def test_1g_t11_compare_eval_reports_and_formatters() -> None:
    id_imp = uuid.uuid4()
    id_reg = uuid.uuid4()
    id_same = uuid.uuid4()
    id_base_only = uuid.uuid4()
    id_cand_only = uuid.uuid4()
    id_err_fixed = uuid.uuid4()
    id_err_new = uuid.uuid4()
    id_err_both = uuid.uuid4()

    base = _make_report(
        [
            _pred(item_id=id_imp, label="thumbs_down", predicted_tier=4, title="Fluff"),
            _pred(item_id=id_reg, label="thumbs_up", predicted_tier=5, title="Deep"),
            _pred(item_id=id_same, label="thumbs_up", predicted_tier=4, title="Stable"),
            _pred(item_id=id_base_only, label="thumbs_up", predicted_tier=3, title="BaseOnly"),
            _pred(item_id=id_err_fixed, label="thumbs_up", predicted_tier=None, error="err"),
            _pred(item_id=id_err_new, label="thumbs_down", predicted_tier=2),
            _pred(item_id=id_err_both, label="thumbs_down", predicted_tier=None, error="err"),
        ]
    )
    cand = _make_report(
        [
            _pred(item_id=id_imp, label="thumbs_down", predicted_tier=1, title="Fluff"),
            _pred(item_id=id_reg, label="thumbs_up", predicted_tier=3, title="Deep"),
            _pred(item_id=id_same, label="thumbs_up", predicted_tier=4, title="Stable"),
            _pred(item_id=id_cand_only, label="thumbs_down", predicted_tier=2, title="CandOnly"),
            _pred(item_id=id_err_fixed, label="thumbs_up", predicted_tier=4),
            _pred(item_id=id_err_new, label="thumbs_down", predicted_tier=None, error="err"),
            _pred(item_id=id_err_both, label="thumbs_down", predicted_tier=None, error="err"),
        ]
    )

    comp = compare_eval_reports(base, cand)
    assert comp.shared_cases == 6
    assert comp.only_in_baseline_count == 1
    assert comp.only_in_candidate_count == 1
    assert {d.item_id for d in comp.improved} == {id_imp, id_err_fixed}
    assert {d.item_id for d in comp.regressed} == {id_reg, id_err_new}
    assert comp.unchanged_count == 2

    summary_txt = format_eval_summary_table(cand)
    assert "COMPLETED" in summary_txt
    assert "ROC-AUC" in summary_txt

    partial_txt = format_eval_summary_table(_make_report([], completed=False))
    assert "PARTIAL (abort_reason=lock_timeout)" in partial_txt

    comp_txt = format_eval_comparison_table(comp)
    assert "Improved:" in comp_txt
    assert "Regressed:" in comp_txt
