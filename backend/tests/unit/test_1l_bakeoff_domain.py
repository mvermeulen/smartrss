"""Unit tests for Milestone 1l domain math, HHEM client, sysfs VRAM+GTT, & adapter extensions.

Covers 1l-T01, 1l-T02, 1l-T03, 1l-T04, and pure portions of 1l-T12.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from smartrss.config import Settings
from smartrss.domain.bakeoff import (
    AB_REPORT_SCHEMA_VERSION,
    BAKEOFF_SCHEMA_VERSION,
    HHEM_MODEL_ID,
    HHEM_MODEL_REVISION,
    JUDGE_RUBRIC_VERSION,
    JUDGE_SCHEMA_VERSION,
    AbTrialReport,
    AbVoteRecord,
    BakeoffBaselineSnapshot,
    BakeoffCase,
    BakeoffCaseResult,
    BakeoffDigestEntryInput,
    BakeoffModelRun,
    BakeoffPassSummary,
    BakeoffProvenance,
    BakeoffReport,
    DailyHeadroomEstimate,
    DailyVolumeSnapshot,
    HhemModelSummary,
    JudgeAgreementGateResult,
    JudgeItemResult,
    JudgePreferenceSummary,
    JudgeReport,
    TierAgreementMetrics,
    WilsonInterval,
    aggregate_hhem_item_scores,
    binom_two_sided_pvalue,
    build_hhem_source_text,
    check_digest_id_contract,
    chunk_source_for_hhem,
    compare_bakeoff_reports,
    compute_ab_trial_summary,
    compute_bakeoff_pass_summary,
    compute_blind_order,
    compute_daily_headroom,
    compute_pair_token,
    compute_tier_agreement,
    detect_invented_urls,
    evaluate_judge_agreement_gate,
    evaluate_promotion_decision,
    format_bakeoff_comparison_table,
    kappa_nominal,
    kappa_weighted,
    reconcile_dual_order_verdict,
    render_decision_record_markdown,
    select_stratified_bakeoff_cases,
    summarize_hhem_scores,
    summarize_judge_results,
    wilson_ci_95,
)
from smartrss.domain.evaluation import EvalResearchSource
from smartrss.domain.llm_config import detect_sysfs_vram_plus_gtt_used_gib
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.hhem_client import (
    MAX_HHEM_RESPONSE_BYTES,
    HhemClient,
    HhemResponseError,
    HhemUnavailableError,
    HhemUnconfiguredError,
)


def _make_case(
    *,
    case_kind: str = "article",
    feed_id: uuid.UUID | None = None,
    depth: str | None = "deep-dive",
    idx: int = 0,
    item_id: uuid.UUID | None = None,
) -> BakeoffCase:
    fid = feed_id or uuid.uuid4()
    iid = item_id or uuid.uuid4()
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC) - timedelta(hours=idx)
    entries = (
        [
            BakeoffDigestEntryInput(
                entry_id="E1",
                headline="Entry One",
                source_excerpt="Excerpt with https://allowed-digest.example/post",
                link_domains=["allowed-digest.example"],
                transcript_window="Transcript segment about Entry One.",
            )
        ]
        if case_kind == "digest"
        else []
    )
    return BakeoffCase(
        case_kind=case_kind,  # type: ignore[arg-type]
        item_id=iid,
        feed_id=fid,
        feed_title=f"Feed {str(fid)[:4]}",
        content_kind="digest" if case_kind == "digest" else "article",
        title=f"Title {idx}",
        raw_url=f"https://news.example/article/{idx}",
        canonical_url=f"https://news.example/article/{idx}",
        fetched_at=now,
        extraction_status="ok",
        extracted_text=f"Body text for item {idx} citing https://source.example/ref/{idx}. " * 30,
        raw_summary=f"Summary {idx}",
        research_sources=[
            EvalResearchSource(
                source_url=f"https://paper.example/pdf/{idx}",
                source_type="pdf",
                title="Primary Paper",
                page_count=10,
                excerpt="Primary paper excerpt.",
            )
        ],
        digest_entries_input=entries,
        baseline_snapshot=BakeoffBaselineSnapshot(
            model_name="qwen3.5:35b-a3b-q8_0",
            num_ctx=8192,
            depth_type=depth,
            relevance_tier=3,
        ),
    )


# ---------------------------------------------------------------------------
# 1l-T01: Stratification, Invented URLs, Digest ID Contract, Blind HMAC
# ---------------------------------------------------------------------------


def test_1l_t01_stratified_selection_determinism_caps_and_pinning() -> None:
    feeds = [uuid.uuid4() for _ in range(4)]
    depths = ["news-brief", "deep-dive", "paper-report", "opinion"]
    pool: list[BakeoffCase] = []
    for i in range(24):
        pool.append(
            _make_case(
                case_kind="article",
                feed_id=feeds[i % len(feeds)],
                depth=depths[i % len(depths)],
                idx=i,
            )
        )
    for j in range(6):
        pool.append(
            _make_case(
                case_kind="digest",
                feed_id=feeds[j % 2],
                depth=None,
                idx=100 + j,
            )
        )

    pinned_id = pool[5].item_id
    sel1, relaxed1 = select_stratified_bakeoff_cases(
        pool,
        article_target=10,
        digest_target=4,
        max_per_feed=3,
        seed=42,
        pinned_item_ids=[pinned_id],
    )
    sel2, relaxed2 = select_stratified_bakeoff_cases(
        pool,
        article_target=10,
        digest_target=4,
        max_per_feed=3,
        seed=42,
        pinned_item_ids=[pinned_id],
    )
    assert [c.item_id for c in sel1] == [c.item_id for c in sel2]
    assert relaxed1 is False and relaxed2 is False
    assert sel1[0].item_id == pinned_id
    articles = [c for c in sel1 if c.case_kind == "article"]
    digests = [c for c in sel1 if c.case_kind == "digest"]
    assert len(articles) == 10
    assert len(digests) == 4
    # Every feed capped at <= 3 articles
    art_feed_counts: dict[uuid.UUID, int] = {}
    for a in articles:
        art_feed_counts[a.feed_id] = art_feed_counts.get(a.feed_id, 0) + 1
    assert max(art_feed_counts.values()) <= 3

    # When pool has only 1 feed, max_per_feed relaxes cleanly and sets relaxed=True
    single_feed = uuid.uuid4()
    small_pool = [_make_case(feed_id=single_feed, idx=i) for i in range(6)]
    small_pool.extend(
        _make_case(case_kind="digest", feed_id=single_feed, idx=50 + i) for i in range(4)
    )
    sel_rel, relaxed_rel = select_stratified_bakeoff_cases(
        small_pool, article_target=5, digest_target=3, max_per_feed=2, seed=7
    )
    assert len([c for c in sel_rel if c.case_kind == "article"]) == 5
    assert len([c for c in sel_rel if c.case_kind == "digest"]) == 3
    assert relaxed_rel is True


def test_1l_t01_invented_urls_and_digest_id_contract() -> None:
    article = _make_case(case_kind="article", idx=1)
    # Allowed URLs (raw_url, source link, research_source URL) produce 0 invented URLs
    ok_inv = detect_invented_urls(
        generated_texts=[
            "See https://news.example/article/1 and https://source.example/ref/1.",
            "Paper at https://paper.example/pdf/1!",
        ],
        case=article,
    )
    assert ok_inv == []

    # Fabricated URL is flagged
    bad_inv = detect_invented_urls(
        generated_texts=["Check https://hallucinated.example/fake-link."],
        case=article,
    )
    assert bad_inv == ["https://hallucinated.example/fake-link"]

    # Digest allows hostnames listed in link_domains, catches foreign URLs
    digest = _make_case(case_kind="digest", idx=2)
    dig_ok = detect_invented_urls(
        generated_texts=["Read more at https://sub.allowed-digest.example/story."],
        case=digest,
    )
    assert dig_ok == []
    dig_bad = detect_invented_urls(
        generated_texts=["Made up https://evil-madeup.example/x"],
        case=digest,
    )
    assert dig_bad == ["https://evil-madeup.example/x"]

    # Digest ID contract
    ok_contract = check_digest_id_contract(["E1", "E2"], ["E1", "E2"])
    assert ok_contract.passed is True
    bad_contract = check_digest_id_contract(["E1", "E2", "E3"], ["E1", "E1", "E9"])
    assert bad_contract.passed is False
    assert bad_contract.missing_ids == ["E2", "E3"]
    assert bad_contract.extra_ids == ["E9"]
    assert bad_contract.duplicate_ids == ["E1"]

    # Blind HMAC determinism & pair_token sensitivity
    tid = uuid.uuid4()
    iid = uuid.uuid4()
    bid = uuid.uuid4()
    cid = uuid.uuid4()
    salt = "deadbeef" * 8
    o1 = compute_blind_order(salt, iid)
    assert o1 == compute_blind_order(salt, iid)
    assert o1 in ("baseline_first", "candidate_first")
    t1 = compute_pair_token(
        salt, trial_id=tid, item_id=iid, baseline_enrichment_id=bid, candidate_enrichment_id=cid
    )
    t2 = compute_pair_token(
        salt,
        trial_id=tid,
        item_id=iid,
        baseline_enrichment_id=uuid.uuid4(),
        candidate_enrichment_id=cid,
    )
    assert t1 != t2


# ---------------------------------------------------------------------------
# 1l-T02: Statistics Math (Kappa, Wilson CI, Exact Binomial, Headroom)
# ---------------------------------------------------------------------------


def test_1l_t02_kappa_wilson_binomial_ab_and_headroom() -> None:
    # Quadratic-weighted kappa
    assert kappa_weighted([1, 2, 3, 4, 5], [1, 2, 3, 4, 5]) == 1.0
    assert kappa_weighted([3], [3]) is None
    assert kappa_weighted([3, 3, 3], [3, 3, 3]) is None  # zero expected disagreement
    kw = kappa_weighted([1, 2, 3, 4, 5], [1, 2, 4, 4, 5])
    assert kw is not None and 0.9 < kw < 1.0

    # Nominal kappa including degenerate single-category -> None (ME-10)
    assert kappa_nominal(["a", "b", "a", "b"], ["a", "b", "a", "b"]) == 1.0
    assert kappa_nominal(["tie", "tie", "tie"], ["tie", "tie", "tie"]) is None
    assert kappa_nominal(["a"], ["a"]) is None

    # Tier agreement
    ta = compute_tier_agreement([1, 2, 3, 4, 5], [1, 3, 3, 4, 4])
    assert ta.n_shared == 5
    assert ta.exact == 0.6
    assert ta.within_one == 1.0
    assert compute_tier_agreement([], []).n_shared == 0

    # Wilson 95% CI boundary cases (ME-10)
    ci0 = wilson_ci_95(0, 0)
    assert ci0 == WilsonInterval(low=0.0, high=1.0)
    ci_zero = wilson_ci_95(0, 10)
    assert ci_zero.low == 0.0 and 0.25 < ci_zero.high < 0.35
    ci_all = wilson_ci_95(10, 10)
    assert ci_all.high == 1.0 and 0.65 < ci_all.low < 0.75
    ci_half = wilson_ci_95(25, 50)
    assert 0.35 < ci_half.low < 0.38 and 0.62 < ci_half.high < 0.65
    ci_win = wilson_ci_95(35, 45)
    assert ci_win.low > 0.60

    # Exact binomial two-sided p-value
    assert binom_two_sided_pvalue(0, 0) == 1.0
    assert binom_two_sided_pvalue(5, 10) == 1.0
    assert binom_two_sided_pvalue(18, 20) < 0.001

    # AB trial summary classification
    win_votes = [AbVoteRecord(item_id=uuid.uuid4(), winner="candidate") for _ in range(18)] + [
        AbVoteRecord(item_id=uuid.uuid4(), winner="baseline") for _ in range(2)
    ]
    s_win = compute_ab_trial_summary(win_votes)
    assert s_win.outcome == "candidate_preferred"
    assert s_win.early_stop_ready is True

    lose_votes = [AbVoteRecord(item_id=uuid.uuid4(), winner="baseline") for _ in range(18)] + [
        AbVoteRecord(item_id=uuid.uuid4(), winner="candidate") for _ in range(2)
    ]
    assert compute_ab_trial_summary(lose_votes).outcome == "baseline_preferred"

    tie_votes = (
        [AbVoteRecord(item_id=uuid.uuid4(), winner="candidate") for _ in range(12)]
        + [AbVoteRecord(item_id=uuid.uuid4(), winner="baseline") for _ in range(12)]
        + [AbVoteRecord(item_id=uuid.uuid4(), winner="tie") for _ in range(6)]
    )
    s_tie = compute_ab_trial_summary(tie_votes)
    assert s_tie.outcome == "tie"
    assert s_tie.early_stop_ready is False
    assert s_tie.win_rate_ties_split == 0.5

    assert compute_ab_trial_summary(tie_votes[:5]).outcome == "insufficient_data"

    # Daily GPU headroom subtracting whisper minutes
    vol = DailyVolumeSnapshot(
        window_days=14,
        items_per_day=300.0,
        digests_per_day=10.0,
        transcriber_gpu_minutes_per_day=60.0,
    )
    hr = compute_daily_headroom(
        daily_volume=vol,
        article_p50_latency_ms=4000,
        digest_p50_latency_ms=12000,
        overall_p50_latency_ms=4000,
        daily_gpu_hours_budget=4.0,
    )
    # Available = 240 - 60 = 180 min; est = (300*4 + 10*12)/60 = 22 min
    assert hr.available_daily_gpu_minutes == 180.0
    assert hr.estimated_daily_enrichment_gpu_minutes == 22.0
    assert hr.within_budget is True

    hr_none = compute_daily_headroom(
        daily_volume=vol,
        article_p50_latency_ms=None,
        digest_p50_latency_ms=None,
        overall_p50_latency_ms=None,
    )
    assert hr_none.within_budget is False


# ---------------------------------------------------------------------------
# 1l-T03: HHEM Chunking, Aggregation & HhemClient Security/Batching
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1l_t03_hhem_chunking_aggregation_and_client() -> None:
    case = _make_case(case_kind="digest", idx=3)
    src = build_hhem_source_text(case)
    assert "Entry One" in src
    assert "Primary paper excerpt" in src

    long_text = " ".join(f"w{i}" for i in range(8000))
    chunks = chunk_source_for_hhem(long_text, chunk_words=320, overlap_words=48, max_chunks=16)
    assert len(chunks) == 16
    assert chunk_source_for_hhem("") == []

    # Per-claim max-over-chunks aggregation
    iid = uuid.uuid4()
    item_h = aggregate_hhem_item_scores(
        item_id=iid,
        tldr_chunk_scores=[0.1, 0.85, 0.2],
        takeaway_chunk_scores=[[0.05, 0.90], [0.40, 0.45]],
        threshold=0.50,
    )
    assert item_h.tldr_score == 0.85
    assert item_h.takeaway_scores == [0.9, 0.45]
    assert item_h.min_claim_score == 0.45
    assert item_h.below_threshold is True

    summary = summarize_hhem_scores(
        [item_h], model_id=HHEM_MODEL_ID, model_revision=HHEM_MODEL_REVISION, threshold=0.50
    )
    assert summary.scored_items == 1
    assert summary.below_threshold_item_share == 1.0
    assert (
        summarize_hhem_scores(
            [], model_id=HHEM_MODEL_ID, model_revision=HHEM_MODEL_REVISION
        ).scored_items
        == 0
    )

    # HhemClient validation & batching <= 32
    with pytest.raises(HhemUnconfiguredError):
        HhemClient("")

    seen_batches: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "model_id": HHEM_MODEL_ID,
                    "model_revision": HHEM_MODEL_REVISION,
                    "foundation_id": "google/flan-t5-base",
                    "foundation_revision": "7bcac572ce56db69c1ea7c8af255c5d7c9672fc2",
                    "device": "cpu",
                },
            )
        if req.url.path == "/score":
            body = json.loads(req.content)
            n = len(body["pairs"])
            seen_batches.append(n)
            return httpx.Response(
                200,
                json={
                    "scores": [0.8] * n,
                    "model_id": HHEM_MODEL_ID,
                    "model_revision": HHEM_MODEL_REVISION,
                },
            )
        return httpx.Response(404)

    async with HhemClient(
        "http://eval-hhem:8180", transport=httpx.MockTransport(handler)
    ) as client:
        assert client.base_url == "http://eval-hhem:8180"
        assert client.batch_size == 32
        health = await client.check_health()
        assert health.model_revision == HHEM_MODEL_REVISION
        scores, mid, mrev = await client.score_pairs([("p", "h")] * 40)
        assert len(scores) == 40
        assert seen_batches == [32, 8]
        assert mid == HHEM_MODEL_ID and mrev == HHEM_MODEL_REVISION
        empty_scores, _, _ = await client.score_pairs([])
        assert empty_scores == []

    # Redirect, oversized, 5xx, bad JSON, missing revision, out-of-range score rejections
    for status_code, body_bytes, exc_cls in [
        (302, b"{}", HhemResponseError),
        (503, b"down", HhemUnavailableError),
        (422, b"bad", HhemResponseError),
        (200, b"not-json", HhemResponseError),
        (200, b"[]", HhemResponseError),
        (200, b"x" * (MAX_HHEM_RESPONSE_BYTES + 10), HhemResponseError),
        (200, json.dumps({"model_id": "", "model_revision": ""}).encode(), HhemResponseError),
    ]:

        def _err_handler(
            _r: httpx.Request, sc: int = status_code, b: bytes = body_bytes
        ) -> httpx.Response:
            return httpx.Response(sc, content=b)

        async with HhemClient(
            "http://eval-hhem:8180", transport=httpx.MockTransport(_err_handler)
        ) as c:
            with pytest.raises(exc_cls):
                await c.check_health()

    for bad_score_body in [
        {"scores": [0.5], "model_id": HHEM_MODEL_ID, "model_revision": ""},
        {"scores": [0.5, 0.5], "model_id": HHEM_MODEL_ID, "model_revision": HHEM_MODEL_REVISION},
        {"scores": ["bad"], "model_id": HHEM_MODEL_ID, "model_revision": HHEM_MODEL_REVISION},
        {"scores": [1.5], "model_id": HHEM_MODEL_ID, "model_revision": HHEM_MODEL_REVISION},
    ]:

        def _score_err(
            _r: httpx.Request, payload: dict[str, Any] = bad_score_body
        ) -> httpx.Response:
            return httpx.Response(200, json=payload)

        async with HhemClient(
            "http://eval-hhem:8180", transport=httpx.MockTransport(_score_err)
        ) as c:
            with pytest.raises(HhemResponseError):
                await c.score_pairs([("p", "h")])


# ---------------------------------------------------------------------------
# 1l-T04: Dual-Order Judge, Agreement Gate & Noise-Aware §6.4 Decision Rule
# ---------------------------------------------------------------------------


def _make_bakeoff_report_for_decision(
    *,
    b1_valid: float = 1.0,
    b2_valid: float = 0.96,
    c_valid: float = 0.94,
    b1_hhem: float = 0.88,
    b2_hhem: float = 0.86,
    c_hhem: float = 0.85,
    c_within_budget: bool = True,
    include_hhem: bool = True,
) -> BakeoffReport:
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)

    def _mk_sum(valid: float, hhem_mean: float, within: bool) -> BakeoffPassSummary:
        return BakeoffPassSummary(
            total_cases=50,
            article_cases=40,
            digest_cases=10,
            evaluated_cases=int(round(50 * valid)),
            failed_cases=50 - int(round(50 * valid)),
            schema_valid_rate=valid,
            digest_id_contract_pass_rate=1.0,
            invented_url_rate=0.0,
            p50_latency_ms=3000,
            p95_latency_ms=5000,
            headroom=DailyHeadroomEstimate(
                available_daily_gpu_minutes=200.0,
                estimated_daily_enrichment_gpu_minutes=25.0 if within else 250.0,
                headroom_ratio=0.125 if within else 1.25,
                within_budget=within,
            ),
            hhem=(
                HhemModelSummary(
                    model_id=HHEM_MODEL_ID,
                    model_revision=HHEM_MODEL_REVISION,
                    scored_items=50,
                    mean_overall_score=hhem_mean,
                    mean_takeaway_score=hhem_mean,
                    mean_tldr_score=hhem_mean,
                    below_threshold_item_share=0.10,
                    below_threshold_claim_share=0.10,
                )
                if include_hhem
                else None
            ),
        )

    b_run = BakeoffModelRun(
        model_name="qwen3.5:35b-a3b-q8_0",
        canonical_model_name="qwen3.5:35b-a3b-q8_0",
        num_ctx=8192,
        is_baseline=True,
        summary=_mk_sum(b1_valid, b1_hhem, True),
        results=[],
        noise_floor_pass2_summary=_mk_sum(b2_valid, b2_hhem, True),
        noise_floor_pass2_results=[],
        self_consistency=TierAgreementMetrics(
            n_shared=40, exact=0.9, within_one=1.0, weighted_kappa=0.92
        ),
    )
    c_run = BakeoffModelRun(
        model_name="qwen4:35b-a3b",
        canonical_model_name="qwen4:35b-a3b",
        num_ctx=8192,
        is_baseline=False,
        summary=_mk_sum(c_valid, c_hhem, c_within_budget),
        results=[],
        agreement_vs_baseline=TierAgreementMetrics(
            n_shared=40, exact=0.85, within_one=0.98, weighted_kappa=0.88
        ),
    )
    return BakeoffReport(
        schema_version=BAKEOFF_SCHEMA_VERSION,
        provenance=BakeoffProvenance(
            runtime="ollama",
            baseline_model="qwen3.5:35b-a3b-q8_0",
            num_ctx=8192,
            system_prompt_sha256="sys1",
            user_prompt_sha256="usr1",
            interest_profile_sha256="ip1",
            gpu_budget_gib=96.0,
            gpu_budget_source="env",
            started_at=now,
            finished_at=now,
        ),
        runs={
            "qwen3.5:35b-a3b-q8_0": b_run,
            "qwen4:35b-a3b": c_run,
        },
    )


def test_1l_t04_dual_order_judge_gate_and_noise_aware_decision() -> None:
    # Dual-order reconciliation
    assert reconcile_dual_order_verdict("A", "B") == ("baseline", True)
    assert reconcile_dual_order_verdict("B", "A") == ("candidate", True)
    assert reconcile_dual_order_verdict("tie", "tie") == ("tie", True)
    assert reconcile_dual_order_verdict("A", "A") == ("inconsistent_tie", False)
    assert reconcile_dual_order_verdict("B", "tie") == ("inconsistent_tie", False)

    # Judge agreement gate: fails on insufficient overlap, single-category None kappa, or low kappa
    ids = [uuid.uuid4() for _ in range(30)]
    judge_rows = [
        JudgeItemResult(
            item_id=ids[i],
            faithfulness_verdict="candidate" if i < 15 else "baseline",
            faithfulness_consistent=True,
            usefulness_verdict="candidate" if i < 15 else "baseline",
            usefulness_consistent=True,
            overall_verdict="candidate" if i < 15 else "baseline",
            overall_consistent=True,
        )
        for i in range(30)
    ]
    jsum = summarize_judge_results(judge_rows)
    assert jsum.evaluated_items == 30 and jsum.decisive_votes == 30

    # Degenerate all-tie HHEM -> kappa None -> gate fails with named reason
    gate_degen = evaluate_judge_agreement_gate(
        judge_results=judge_rows,
        hhem_baseline_by_item={iid: 0.80 for iid in ids},
        hhem_candidate_by_item={iid: 0.80 for iid in ids},
        ab_votes_by_item={ids[i]: ("candidate" if i < 15 else "baseline") for i in range(30)},
        kappa_threshold=0.60,
        min_overlap=30,
    )
    assert gate_degen.agreement_gate_passed is False
    assert any("hhem" in r for r in gate_degen.gate_failure_reasons)

    # Both HHEM & A/B agree cleanly -> gate passes
    gate_ok = evaluate_judge_agreement_gate(
        judge_results=judge_rows,
        hhem_baseline_by_item={ids[i]: (0.70 if i < 15 else 0.90) for i in range(30)},
        hhem_candidate_by_item={ids[i]: (0.90 if i < 15 else 0.70) for i in range(30)},
        ab_votes_by_item={ids[i]: ("candidate" if i < 15 else "baseline") for i in range(30)},
        kappa_threshold=0.60,
        min_overlap=30,
    )
    assert gate_ok.agreement_gate_passed is True
    assert gate_ok.kappa_vs_hhem == 1.0 and gate_ok.kappa_vs_ab == 1.0

    # Noise-aware §6.4 decision rule (ME-09):
    # Baseline pass1=1.0, pass2=0.96 -> Δ_valid=0.04, floor=0.92; candidate=0.94 PASSES G1!
    # Baseline HHEM pass1=0.88, pass2=0.86 -> Δ_mean=0.02, floor=0.84; candidate=0.85 PASSES G3!
    rep = _make_bakeoff_report_for_decision()
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    ab_win = AbTrialReport(
        schema_version=AB_REPORT_SCHEMA_VERSION,
        trial_id=uuid.uuid4(),
        trial_name="test",
        status="completed",
        baseline_model="qwen3.5:35b-a3b-q8_0",
        baseline_num_ctx=8192,
        candidate_model="qwen4:35b-a3b",
        candidate_num_ctx=8192,
        summary=compute_ab_trial_summary(
            [AbVoteRecord(item_id=uuid.uuid4(), winner="candidate") for _ in range(18)]
            + [AbVoteRecord(item_id=uuid.uuid4(), winner="baseline") for _ in range(2)]
        ),
        unread_only_summary=compute_ab_trial_summary([]),
        generated_at=now,
    )
    dec_promote = evaluate_promotion_decision(
        tier_gib=96,
        baseline_model="qwen3.5:35b-a3b-q8_0",
        candidate_model="qwen4:35b-a3b",
        bakeoff_report=rep,
        ab_report=ab_win,
    )
    assert dec_promote.verdict == "promote"

    # Candidate below noise floor fails G1 -> keep_baseline
    rep_bad_g1 = _make_bakeoff_report_for_decision(c_valid=0.85)
    assert (
        evaluate_promotion_decision(
            tier_gib=96,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            bakeoff_report=rep_bad_g1,
            ab_report=ab_win,
        ).verdict
        == "keep_baseline"
    )

    # Candidate failing G3 yields keep_baseline immediately even when ab_report is None
    rep_bad_g3 = _make_bakeoff_report_for_decision(c_hhem=0.70)
    dec_bad_g3 = evaluate_promotion_decision(
        tier_gib=96,
        baseline_model="qwen3.5:35b-a3b-q8_0",
        candidate_model="qwen4:35b-a3b",
        bakeoff_report=rep_bad_g3,
        ab_report=None,
    )
    assert dec_bad_g3.verdict == "keep_baseline"
    assert "G3" in dec_bad_g3.summary_reason

    # Path B: E-2 tie + gated E-3 judge win on bakeoff_set_summary (decisive >= 20, ci_low > 0.5)
    ab_tie = ab_win.model_copy(
        update={
            "summary": compute_ab_trial_summary(
                [AbVoteRecord(item_id=uuid.uuid4(), winner="candidate") for _ in range(15)]
                + [AbVoteRecord(item_id=uuid.uuid4(), winner="baseline") for _ in range(15)]
            )
        }
    )
    judge_win = JudgeReport(
        schema_version=JUDGE_SCHEMA_VERSION,
        judge_model="qwen3.5:122b",
        judge_num_ctx=16384,
        rubric_version=JUDGE_RUBRIC_VERSION,
        rubric_sha256="abc123" * 8,
        baseline_model="qwen3.5:35b-a3b-q8_0",
        candidate_model="qwen4:35b-a3b",
        ab_trial_id=ab_tie.trial_id,
        bakeoff_set_summary=JudgePreferenceSummary(
            evaluated_items=25,
            candidate_wins=21,
            baseline_wins=4,
            decisive_votes=25,
            win_rate_decisive=0.84,
            wilson_ci_95=wilson_ci_95(21, 25),
        ),
        agreement_gate=JudgeAgreementGateResult(
            n_hhem_shared=30,
            kappa_vs_hhem=0.80,
            hhem_gate_passed=True,
            n_ab_shared=30,
            kappa_vs_ab=0.75,
            ab_gate_passed=True,
            agreement_gate_passed=True,
        ),
        started_at=now,
        finished_at=now,
    )
    dec_path_b = evaluate_promotion_decision(
        tier_gib=96,
        baseline_model="qwen3.5:35b-a3b-q8_0",
        candidate_model="qwen4:35b-a3b",
        bakeoff_report=rep,
        ab_report=ab_tie,
        judge_report=judge_win,
    )
    assert dec_path_b.verdict == "promote"

    # Without A/B report -> inconclusive; Markdown renderer produces sanitized record
    dec_inc = evaluate_promotion_decision(
        tier_gib=96,
        baseline_model="qwen3.5:35b-a3b-q8_0",
        candidate_model="qwen4:35b-a3b",
        bakeoff_report=rep,
    )
    assert dec_inc.verdict == "inconclusive"
    md = render_decision_record_markdown(
        decision=dec_path_b,
        recorded_date="2026-12-06",
        bakeoff_report=rep,
        bakeoff_path="bakeoff.json",
        bakeoff_sha256="a" * 64,
        ab_report=ab_tie,
        ab_path="ab.json",
        ab_sha256="b" * 64,
        judge_report=judge_win,
        judge_path="judge.json",
        judge_sha256="c" * 64,
    )
    assert "Blindness note" in md
    assert "Agreement gate" in md
    assert "a" * 64 in md

    # Compare bakeoff reports + prompt mismatch refusal (ME-07)
    comp = compare_bakeoff_reports(rep)
    table = format_bakeoff_comparison_table(comp)
    assert "qwen4:35b-a3b" in table
    rep_diff = rep.model_copy(
        update={
            "provenance": rep.provenance.model_copy(update={"system_prompt_sha256": "DIFFERENT"})
        }
    )
    with pytest.raises(ValueError, match="mismatched prompt/profile"):
        compare_bakeoff_reports(rep, rep_diff)
    comp_warn = compare_bakeoff_reports(rep, rep_diff, allow_prompt_mismatch=True)
    assert comp_warn.prompt_mismatch_warning is not None


def test_1l_sysfs_vram_plus_gtt_and_bakeoff_summary(tmp_path: Path) -> None:
    # ME-18: sysfs reads largest card's mem_info_vram_used + mem_info_gtt_used
    c0 = tmp_path / "card0" / "device"
    c1 = tmp_path / "card1" / "device"
    c0.mkdir(parents=True)
    c1.mkdir(parents=True)
    (c0 / "mem_info_vram_total").write_text(str(8 * 2**30))
    (c0 / "mem_info_vram_used").write_text(str(1 * 2**30))
    (c1 / "mem_info_vram_total").write_text(str(96 * 2**30))
    (c1 / "mem_info_vram_used").write_text(str(20 * 2**30))
    (c1 / "mem_info_gtt_used").write_text(str(4 * 2**30))

    used = detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=tmp_path)
    assert used == 24.0
    assert detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=tmp_path / "missing") is None

    # Bakeoff pass summary aggregates latencies, truncations, invented URLs
    r1 = BakeoffCaseResult(
        item_id=uuid.uuid4(),
        case_kind="article",
        feed_id=uuid.uuid4(),
        feed_title="Feed",
        title="Item",
        tldr="Short summary",
        takeaways=["One", "Two"],
        depth_type="deep-dive",
        relevance_tier=5,
        output_truncated=True,
        latency_ms=2000,
        prompt_eval_ms=500,
        generation_ms=1500,
        completion_tokens=150,
        tokens_per_sec=100.0,
    )
    ps = compute_bakeoff_pass_summary(
        [r1],
        daily_volume=DailyVolumeSnapshot(items_per_day=100.0),
        load_time_ms=1200,
        peak_memory_gib=24.0,
        peak_memory_source="sysfs_vram_plus_gtt",
    )
    assert ps.schema_valid_rate == 1.0
    assert ps.truncated_output_count == 1
    assert ps.tier5_share == 1.0
    assert ps.peak_memory_gib == 24.0


@pytest.mark.asyncio
async def test_1l_adapter_ps_load_duration_truncation_and_judge_pair() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/ps":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "qwen4:35b-a3b",
                            "model": "qwen4:35b-a3b",
                            "size": int(23.5 * 2**30),
                            "size_vram": int(22.5 * 2**30),
                        }
                    ]
                },
            )
        if req.url.path == "/api/chat":
            return httpx.Response(
                200,
                json={
                    "model": "qwen3.5:122b",
                    "done": True,
                    "done_reason": "length",
                    "load_duration": 1_500_000_000,
                    "prompt_eval_count": 400,
                    "eval_count": 60,
                    "prompt_eval_duration": 200_000_000,
                    "eval_duration": 600_000_000,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "faithfulness_winner": "B",
                                "usefulness_winner": "B",
                                "overall_winner": "B",
                                "rationale": "Summary B is more faithful to the source.",
                            }
                        ),
                    },
                },
            )
        return httpx.Response(404)

    cfg = Settings(LLM_RUNTIME="ollama", LLM_BASE_URL="http://ollama:11434")
    async with LLMAdapter(cfg, transport=httpx.MockTransport(handler)) as adapter:
        vram = await adapter.get_running_model_vram_gib("qwen4:35b-a3b")
        assert vram == 22.5
        assert await adapter.get_running_model_vram_gib("absent:1b") is None

        jres = await adapter.judge_pair(
            [{"role": "system", "content": "judge"}, {"role": "user", "content": "pair"}],
            model="qwen3.5:122b",
            num_ctx=16384,
        )
        assert jres.output.overall_winner == "B"
        assert jres.metrics.load_duration_ms == 1500
        assert jres.metrics.output_truncated is True


def _load_llm_fixture_bytes(name: str) -> bytes:
    fix_dir = Path(__file__).resolve().parents[1] / "fixtures" / "llm"
    return (fix_dir / name).read_bytes()


@pytest.mark.asyncio
async def test_1l_t8_recorded_verbatim_fixtures_contract() -> None:
    """T8 contract test: parse all 4 recorded verbatim loveland fixtures through real clients."""
    ps_bytes = _load_llm_fixture_bytes("ollama_ps.json")
    judge_bytes = _load_llm_fixture_bytes("ollama_judge_pair.json")
    hhem_health_bytes = _load_llm_fixture_bytes("hhem_health.json")
    hhem_score_bytes = _load_llm_fixture_bytes("hhem_score.json")

    def ollama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/ps":
            return httpx.Response(
                200, content=ps_bytes, headers={"content-type": "application/json"}
            )
        if req.url.path == "/api/chat":
            return httpx.Response(
                200, content=judge_bytes, headers={"content-type": "application/json"}
            )
        return httpx.Response(404)

    cfg = Settings(LLM_RUNTIME="ollama", LLM_BASE_URL="http://ollama:11434")
    async with LLMAdapter(cfg, transport=httpx.MockTransport(ollama_handler)) as adapter:
        vram_gib = await adapter.get_running_model_vram_gib("qwen3.5:35b-a3b-q8_0")
        assert vram_gib is not None and 30.0 < vram_gib < 40.0
        jres = await adapter.judge_pair(
            [{"role": "system", "content": "judge"}, {"role": "user", "content": "pair"}],
            model="qwen3.5:122b",
            num_ctx=8192,
        )
        assert jres.output.overall_winner == "A"
        assert jres.output.faithfulness_winner == "A"
        assert jres.output.usefulness_winner == "A"

    def hhem_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(
                200, content=hhem_health_bytes, headers={"content-type": "application/json"}
            )
        if req.url.path == "/score":
            return httpx.Response(
                200, content=hhem_score_bytes, headers={"content-type": "application/json"}
            )
        return httpx.Response(404)

    async with HhemClient(
        "http://eval-hhem:8180", transport=httpx.MockTransport(hhem_handler)
    ) as hc:
        health = await hc.check_health()
        assert health.model_id == HHEM_MODEL_ID
        assert health.model_revision == HHEM_MODEL_REVISION
        assert health.device == "cpu"
        scores, mid, mrev = await hc.score_pairs([("p1", "h1"), ("p2", "h2")])
        assert mid == HHEM_MODEL_ID and mrev == HHEM_MODEL_REVISION
        assert len(scores) == 2
        assert scores[0] > 0.90
        assert scores[1] < 0.05


def test_1l_sysfs_vram_plus_gtt_edge_cases(tmp_path: Path) -> None:
    """Exercise detect_sysfs_vram_plus_gtt_used_gib edge/error branches (llm_config.py)."""
    from smartrss.domain.llm_config import detect_sysfs_vram_plus_gtt_used_gib

    # Missing root dir -> None
    assert detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=tmp_path / "missing") is None

    # Empty dir (no cards) -> None
    empty = tmp_path / "empty"
    empty.mkdir()
    assert detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=empty) is None

    # Card with non-numeric mem_info_vram_total -> skipped -> None
    bad_total = tmp_path / "bad_total"
    d0 = bad_total / "card0" / "device"
    d0.mkdir(parents=True)
    (d0 / "mem_info_vram_total").write_text("not-an-int")
    assert detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=bad_total) is None

    # Card with valid total, missing/bad mem_info_vram_used -> None
    bad_used = tmp_path / "bad_used"
    d1 = bad_used / "card0" / "device"
    d1.mkdir(parents=True)
    (d1 / "mem_info_vram_total").write_text(str(64 * 2**30))
    (d1 / "mem_info_vram_used").write_text("corrupt")
    assert detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=bad_used) is None

    # Multi-card: picks largest card, handles missing gtt_used and corrupt gtt_used
    multi = tmp_path / "multi"
    c_small = multi / "card0" / "device"
    c_big = multi / "card1" / "device"
    c_small.mkdir(parents=True)
    c_big.mkdir(parents=True)
    (c_small / "mem_info_vram_total").write_text(str(8 * 2**30))
    (c_small / "mem_info_vram_used").write_text(str(4 * 2**30))
    (c_big / "mem_info_vram_total").write_text(str(96 * 2**30))
    (c_big / "mem_info_vram_used").write_text(str(20 * 2**30))
    assert detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=multi) == 20.0

    # Corrupt gtt_used falls back to 0 cleanly
    (c_big / "mem_info_gtt_used").write_text("bad-gtt")
    assert detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=multi) == 20.0

    # Valid gtt_used sums VRAM + GTT
    (c_big / "mem_info_gtt_used").write_text(str(4 * 2**30))
    assert detect_sysfs_vram_plus_gtt_used_gib(sysfs_root=multi) == 24.0
