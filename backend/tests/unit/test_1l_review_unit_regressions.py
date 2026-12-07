"""Unit regression tests for Milestone 1l implementation review findings (EV-01..EV-18)."""

from __future__ import annotations

import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from tests.unit.test_1l_bakeoff_domain import _make_bakeoff_report_for_decision
from typer.testing import CliRunner

from smartrss.cli import app as cli_app
from smartrss.config import Settings
from smartrss.domain.bakeoff import (
    AB_REPORT_SCHEMA_VERSION,
    HHEM_MODEL_ID,
    HHEM_MODEL_REVISION,
    AbTrialReport,
    AbVoteRecord,
    JudgeAgreementGateResult,
    JudgePreferenceSummary,
    JudgeReport,
    aggregate_hhem_item_scores,
    compute_ab_trial_summary,
    evaluate_promotion_decision,
    render_decision_record_markdown,
    summarize_hhem_scores,
)
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.judge_runner import JUDGE_RUBRIC_SHA256


def _make_ab_report(
    *,
    baseline_model: str = "qwen3.5:35b-a3b-q8_0",
    baseline_num_ctx: int = 8192,
    candidate_model: str = "qwen4:35b-a3b",
    candidate_num_ctx: int = 8192,
) -> AbTrialReport:
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    votes = [AbVoteRecord(item_id=uuid.uuid4(), winner="candidate") for _ in range(25)]
    return AbTrialReport(
        schema_version=AB_REPORT_SCHEMA_VERSION,
        trial_id=uuid.uuid4(),
        trial_name="ev01-trial",
        status="completed",
        baseline_model=baseline_model,
        baseline_num_ctx=baseline_num_ctx,
        candidate_model=candidate_model,
        candidate_num_ctx=candidate_num_ctx,
        summary=compute_ab_trial_summary(votes),
        unread_only_summary=compute_ab_trial_summary(votes),
        generated_at=now,
    )


def _make_judge_report(
    *,
    completed: bool = True,
    baseline_model: str = "qwen3.5:35b-a3b-q8_0",
    candidate_model: str = "qwen4:35b-a3b",
    bakeoff_report_sha256: str | None = "a" * 64,
) -> JudgeReport:
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    return JudgeReport(
        completed=completed,
        abort_reason=None if completed else "interrupted",
        judge_model="qwen3.5:122b",
        judge_num_ctx=8192,
        rubric_sha256=JUDGE_RUBRIC_SHA256,
        baseline_model=baseline_model,
        candidate_model=candidate_model,
        bakeoff_report_sha256=bakeoff_report_sha256,
        bakeoff_set_summary=JudgePreferenceSummary(
            evaluated_items=30,
            candidate_wins=24,
            baseline_wins=6,
            decisive_votes=30,
            win_rate_decisive=0.8,
        ),
        agreement_gate=JudgeAgreementGateResult(
            n_hhem_shared=30,
            kappa_vs_hhem=0.8,
            hhem_gate_passed=True,
            n_ab_shared=30,
            kappa_vs_ab=0.8,
            ab_gate_passed=True,
            agreement_gate_passed=True,
        ),
        started_at=now,
        finished_at=now,
    )


def test_ev01_decision_rule_rejects_every_evidence_mismatch() -> None:
    """EV-01: Decision rule rejects incomplete bake-off, wrong baseline/pass2, A/B, judge, tier."""
    base_rep = _make_bakeoff_report_for_decision()
    base_rep = base_rep.model_copy(
        update={
            "provenance": base_rep.provenance.model_copy(
                update={
                    "gpu_budget_gib": 96.0,
                    "gpu_budget_source": "env",
                    "dataset_sha256": "f" * 64,
                }
            )
        }
    )
    good_ab = _make_ab_report()
    good_judge = _make_judge_report(bakeoff_report_sha256="b" * 64)

    # Sanity: exact matching evidence succeeds
    ok = evaluate_promotion_decision(
        tier_gib=96,
        baseline_model="qwen3.5:35b-a3b-q8_0",
        candidate_model="qwen4:35b-a3b",
        bakeoff_report=base_rep,
        ab_report=good_ab,
        judge_report=good_judge,
        bakeoff_sha256="b" * 64,
    )
    assert ok.verdict == "promote"

    # 1. Incomplete bake-off rejected
    inc_rep = base_rep.model_copy(update={"completed": False, "abort_reason": "interrupted"})
    with pytest.raises(ValueError, match="incomplete"):
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=inc_rep,
            ab_report=good_ab,
        )

    # 2. Baseline run not marked is_baseline=True rejected
    non_base_runs = dict(base_rep.runs)
    non_base_runs["qwen3.5:35b-a3b-q8_0"] = non_base_runs["qwen3.5:35b-a3b-q8_0"].model_copy(
        update={"is_baseline": False}
    )
    with pytest.raises(ValueError, match="is_baseline"):
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=base_rep.model_copy(update={"runs": non_base_runs}),
        )

    # 3. Missing baseline pass 2 rejected unless allow_no_noise_floor=True
    no_p2_base = _make_bakeoff_report_for_decision(
        b1_valid=1.0,
        c_valid=1.0,
        b1_hhem=0.88,
        c_hhem=0.88,
    )
    no_p2_base = no_p2_base.model_copy(
        update={
            "provenance": no_p2_base.provenance.model_copy(
                update={"gpu_budget_gib": 96.0, "dataset_sha256": "a" * 64}
            )
        }
    )
    no_p2_runs = dict(no_p2_base.runs)
    no_p2_runs["qwen3.5:35b-a3b-q8_0"] = no_p2_runs["qwen3.5:35b-a3b-q8_0"].model_copy(
        update={"noise_floor_pass2_summary": None}
    )
    no_p2_rep = no_p2_base.model_copy(update={"runs": no_p2_runs})
    with pytest.raises(ValueError, match="2-pass noise floor"):
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=no_p2_rep,
        )
    assert (
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=no_p2_rep,
            allow_no_noise_floor=True,
        ).verdict
        == "inconclusive"
    )

    # 4. A/B report wrong candidate model rejected
    with pytest.raises(ValueError, match="A/B report models"):
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=base_rep,
            ab_report=_make_ab_report(candidate_model="gemma4:26b"),
        )

    # 5. A/B report wrong num_ctx rejected
    with pytest.raises(ValueError, match="A/B report num_ctx"):
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=base_rep,
            ab_report=_make_ab_report(candidate_num_ctx=16384),
        )

    # 6. Judge report incomplete rejected
    with pytest.raises(ValueError, match="Judge report is incomplete"):
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=base_rep,
            judge_report=_make_judge_report(completed=False, bakeoff_report_sha256="b" * 64),
            bakeoff_sha256="b" * 64,
        )

    # 7. Judge report wrong models rejected
    with pytest.raises(ValueError, match="Judge report models"):
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=base_rep,
            judge_report=_make_judge_report(
                candidate_model="gemma4:26b", bakeoff_report_sha256="b" * 64
            ),
            bakeoff_sha256="b" * 64,
        )

    # 8. Judge report missing or mismatched bakeoff_report_sha256 rejected
    with pytest.raises(ValueError, match="missing bakeoff_report_sha256"):
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=base_rep,
            judge_report=_make_judge_report(bakeoff_report_sha256=None),
            bakeoff_sha256="b" * 64,
        )
    with pytest.raises(ValueError, match="does not match bake-off report SHA-256"):
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=base_rep,
            judge_report=_make_judge_report(bakeoff_report_sha256="c" * 64),
            bakeoff_sha256="b" * 64,
        )

    # 9. --tier mismatch against provenance.gpu_budget_gib rejected (16 on 96 GiB host)
    with pytest.raises(ValueError, match="does not match bake-off host GPU budget"):
        evaluate_promotion_decision(
            tier_gib=16,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=base_rep,
        )
    # Peak memory exceeding requested tier rejected when gpu_budget_gib is None
    nobudget_runs = dict(base_rep.runs)
    nobudget_runs["qwen4:35b-a3b"] = nobudget_runs["qwen4:35b-a3b"].model_copy(
        update={
            "summary": nobudget_runs["qwen4:35b-a3b"].summary.model_copy(
                update={"peak_memory_gib": 34.0}
            )
        }
    )
    nobudget_rep = base_rep.model_copy(
        update={
            "provenance": base_rep.provenance.model_copy(update={"gpu_budget_gib": None}),
            "runs": nobudget_runs,
        }
    )
    with pytest.raises(ValueError, match="exceeds requested --tier 16"):
        evaluate_promotion_decision(
            tier_gib=16,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=nobudget_rep,
        )


def test_ev18_ev11_g3_gates_on_takeaway_and_gist_claims_not_tldr() -> None:
    """EV-18 + EV-11: G3 ignores article TL;DR scores and record prints dataset SHA + TL;DR note."""
    # Item with very low multi-chunk TL;DR (0.03) but faithful takeaways (0.90, 0.85)
    item = aggregate_hhem_item_scores(
        item_id=uuid.uuid4(),
        tldr_chunk_scores=[0.02, 0.03, 0.01],
        takeaway_chunk_scores=[[0.10, 0.90, 0.20], [0.85, 0.30, 0.15]],
        threshold=0.50,
    )
    assert item.tldr_score == 0.03
    assert item.overall_score == 0.875
    assert item.min_claim_score == 0.85
    assert item.below_threshold is False
    assert item.chunk_count == 3

    # Digest item (no TL;DR, only gists)
    dig = aggregate_hhem_item_scores(
        item_id=uuid.uuid4(),
        tldr_chunk_scores=[],
        takeaway_chunk_scores=[[0.82], [0.40]],
        threshold=0.50,
    )
    assert dig.tldr_score is None
    assert dig.overall_score == 0.61
    assert dig.below_threshold is True

    summ = summarize_hhem_scores(
        [item, dig], model_id=HHEM_MODEL_ID, model_revision=HHEM_MODEL_REVISION, threshold=0.50
    )
    assert summ.mean_tldr_score == 0.03  # Article TL;DR only (not polluted by digest None)
    assert summ.mean_takeaway_score == round((0.90 + 0.85 + 0.82 + 0.40) / 4, 4)
    assert summ.below_threshold_claim_share == 0.25  # 1 of 4 takeaway/gist claims < 0.50

    # Gate G3: candidate with terrible TL;DR (0.10) & equal takeaway mean (0.85) PASSES G3!
    rep_low_tldr = _make_bakeoff_report_for_decision(b1_hhem=0.88, b2_hhem=0.86, c_hhem=0.85)
    cand_run = rep_low_tldr.runs["qwen4:35b-a3b"]
    assert cand_run.summary.hhem is not None
    cand_run_low_tldr = cand_run.model_copy(
        update={
            "summary": cand_run.summary.model_copy(
                update={"hhem": cand_run.summary.hhem.model_copy(update={"mean_tldr_score": 0.10})}
            )
        }
    )
    rep_low_tldr = rep_low_tldr.model_copy(
        update={
            "provenance": rep_low_tldr.provenance.model_copy(
                update={"dataset_sha256": "d" * 64, "gpu_budget_gib": 96.0}
            ),
            "runs": {**rep_low_tldr.runs, "qwen4:35b-a3b": cand_run_low_tldr},
        }
    )
    dec_pass = evaluate_promotion_decision(
        tier_gib=96,
        baseline_model="qwen3.5:35b-a3b-q8_0",
        candidate_model="qwen4:35b-a3b",
        bakeoff_report=rep_low_tldr,
        ab_report=_make_ab_report(),
    )
    g3_pass = next(c for c in dec_pass.checks if c.gate_id == "G3")
    assert g3_pass.passed is True
    assert dec_pass.verdict == "promote"

    # Candidate with lower takeaway score beyond noise FAILS G3!
    rep_bad_tk = _make_bakeoff_report_for_decision(b1_hhem=0.88, b2_hhem=0.86, c_hhem=0.72)
    dec_fail = evaluate_promotion_decision(
        tier_gib=96,
        baseline_model="qwen3.5:35b-a3b-q8_0",
        candidate_model="qwen4:35b-a3b",
        bakeoff_report=rep_bad_tk,
    )
    g3_fail = next(c for c in dec_fail.checks if c.gate_id == "G3")
    assert g3_fail.passed is False
    assert dec_fail.verdict == "keep_baseline"

    # EV-11 & EV-18: rendered decision record includes dataset SHA-256 and TL;DR note
    md = render_decision_record_markdown(
        decision=dec_pass,
        recorded_date="2026-12-06",
        bakeoff_report=rep_low_tldr,
        bakeoff_path="bakeoff.json",
        bakeoff_sha256="e" * 64,
    )
    assert "d" * 64 in md
    assert "BakeoffDataset" in md
    assert "informational" in md.lower()


@pytest.mark.asyncio
async def test_ev02_ev04_adapter_unload_all_running_chat_models_waits_until_empty() -> None:
    """EV-02 + EV-04: unload_all_running_chat_models unloads all chat models and polls /api/ps."""
    ps_polls = 0
    unloaded: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal ps_polls
        if req.url.path == "/api/ps":
            ps_polls += 1
            if ps_polls <= 2:
                return httpx.Response(
                    200,
                    json={
                        "models": [
                            {"name": "qwen3.5:35b-a3b-q8_0", "details": {"family": "qwen35"}},
                            {"name": "gemma4:26b", "details": {"family": "gemma4"}},
                            {
                                "name": "nomic-embed-text:latest",
                                "details": {"family": "nomic-bert"},
                            },
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "nomic-embed-text:latest", "details": {"family": "nomic-bert"}}
                    ]
                },
            )
        if req.url.path == "/api/chat":
            body = req.read().decode("utf-8")
            import json

            parsed = json.loads(body)
            if parsed.get("keep_alive") == 0:
                unloaded.append(parsed["model"])
            return httpx.Response(200, json={"done": True})
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://ollama:11434",
        LLM_EMBED_MODEL="nomic-embed-text:latest",
    )
    async with LLMAdapter(cfg, transport=httpx.MockTransport(handler)) as adapter:
        ok = await adapter.unload_all_running_chat_models(
            wait_timeout_seconds=2.0, poll_interval_seconds=0.01
        )
        assert ok is True
        assert unloaded == ["qwen3.5:35b-a3b-q8_0", "gemma4:26b"]
        assert ps_polls == 3

    # Timeout returns False cleanly when model refuses to unload
    def stuck_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "stuck:7b"}]})
        return httpx.Response(200, json={"done": True})

    async with LLMAdapter(cfg, transport=httpx.MockTransport(stuck_handler)) as stuck_ad:
        assert (
            await stuck_ad.unload_all_running_chat_models(
                wait_timeout_seconds=0.05, poll_interval_seconds=0.01
            )
            is False
        )


def test_ev01_ev17_eval_decide_cli_rejects_mismatches_and_validates_catalog_first(
    tmp_path: Path,
) -> None:
    """EV-01 + EV-17: CLI rejects mismatched evidence (exit 2) and writes no record on bad cat."""
    repo_root = Path(__file__).resolve().parents[3]
    runner = CliRunner()
    bo_rep = _make_bakeoff_report_for_decision()
    bo_rep = bo_rep.model_copy(
        update={
            "provenance": bo_rep.provenance.model_copy(
                update={"gpu_budget_gib": 96.0, "dataset_sha256": "a" * 64}
            )
        }
    )
    bo_path = tmp_path / "bakeoff.json"
    bo_path.write_text(bo_rep.model_dump_json(indent=2), encoding="utf-8")

    # Wrong A/B report model -> exit 2 and no record written
    wrong_ab = _make_ab_report(candidate_model="gemma4:26b")
    ab_path = tmp_path / "wrong_ab.json"
    ab_path.write_text(wrong_ab.model_dump_json(indent=2), encoding="utf-8")
    out_mismatch = tmp_path / "mismatch.md"
    res_bad = runner.invoke(
        cli_app,
        [
            "eval",
            "decide",
            "--tier",
            "96",
            "--baseline",
            "qwen3.5:35b-a3b-q8_0",
            "--candidate",
            "qwen4:35b-a3b",
            "--bakeoff",
            str(bo_path),
            "--ab-report",
            str(ab_path),
            "--out-record",
            str(out_mismatch),
        ],
    )
    assert res_bad.exit_code == 2
    assert not out_mismatch.exists()

    # EV-17: Broken catalog / missing model fails BEFORE writing out_record
    fake_repo = tmp_path / "repo"
    (fake_repo / "docs" / "evaluations").mkdir(parents=True)
    cat_copy = fake_repo / "backend" / "src" / "smartrss" / "llm" / "catalog.yaml"
    cat_copy.parent.mkdir(parents=True)
    cat_copy.write_text("schema_version: 1\nmodels: []\npresets: []\n", encoding="utf-8")
    rec_path = fake_repo / "docs" / "evaluations" / "should-not-exist.md"

    res_cat_err = runner.invoke(
        cli_app,
        [
            "eval",
            "decide",
            "--tier",
            "96",
            "--baseline",
            "qwen3.5:35b-a3b-q8_0",
            "--candidate",
            "qwen4:35b-a3b",
            "--bakeoff",
            str(bo_path),
            "--out-record",
            str(rec_path),
            "--apply-catalog",
            "--catalog",
            str(cat_copy),
        ],
    )
    assert res_cat_err.exit_code == 2
    assert not rec_path.exists()

    # Valid catalog copy succeeds and writes both record (with dataset SHA) and catalog link
    shutil.copy2(repo_root / "backend" / "src" / "smartrss" / "llm" / "catalog.yaml", cat_copy)
    rec_ok = fake_repo / "docs" / "evaluations" / "ok-record.md"
    res_ok = runner.invoke(
        cli_app,
        [
            "eval",
            "decide",
            "--tier",
            "96",
            "--baseline",
            "qwen3.5:35b-a3b-q8_0",
            "--candidate",
            "qwen4:35b-a3b",
            "--bakeoff",
            str(bo_path),
            "--out-record",
            str(rec_ok),
            "--apply-catalog",
            "--catalog",
            str(cat_copy),
        ],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert rec_ok.is_file()
    assert "a" * 64 in rec_ok.read_text(encoding="utf-8")
