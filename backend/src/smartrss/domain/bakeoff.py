"""Pure Milestone 1l evaluation schemas, stratification, statistics, HHEM, judge & decision math.

Zero I/O and zero database access; enforced by >= 90% coverage gate (1l §4–§8).
"""

from __future__ import annotations

import hashlib
import hmac
import math
import random
import re
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from smartrss.domain.evaluation import EvalResearchSource, _percentile
from smartrss.domain.llm_catalog import canonical_model_name, select_gpu_tier
from smartrss.domain.url_canon import canonicalize_url

BAKEOFF_SCHEMA_VERSION = "1l-bakeoff-v1"
JUDGE_SCHEMA_VERSION = "1l-judge-v1"
JUDGE_RUBRIC_VERSION = "1l-judge-v1"
AB_REPORT_SCHEMA_VERSION = "1l-ab-v1"

HHEM_MODEL_ID = "vectara/hallucination_evaluation_model"
HHEM_MODEL_REVISION = "de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8"
HHEM_FOUNDATION_ID = "google/flan-t5-base"
HHEM_FOUNDATION_REVISION = "7bcac572ce56db69c1ea7c8af255c5d7c9672fc2"

MAX_EVAL_REPORT_BYTES = 50 * 1024 * 1024  # 50 MiB CLI JSON parse cap (S5/S6)
DEFAULT_HHEM_THRESHOLD = 0.50
DEFAULT_HHEM_MARGIN = 0.05
DEFAULT_JUDGE_KAPPA_THRESHOLD = 0.60
DEFAULT_JUDGE_MIN_OVERLAP = 30
DEFAULT_AB_MIN_DECISIVE_VOTES = 20
DEFAULT_AB_TARGET_VOTES = 30
DEFAULT_DAILY_GPU_HOURS_BUDGET = 4.0
WILSON_Z_95 = 1.959963984540054

_URL_EXTRACT_RE = re.compile(r"""https?://[^\s<>"')\]\}]+""")
_TRAILING_URL_PUNCT = ".,;:!?"


# ---------------------------------------------------------------------------
# Frozen Bake-Off Dataset Schemas (FR-EVAL-01)
# ---------------------------------------------------------------------------


class DailyVolumeSnapshot(BaseModel):
    """Measured daily production LLM/transcriber volume from stage_metrics (ME-04)."""

    window_days: int = Field(default=14, ge=1)
    items_per_day: float = Field(default=0.0, ge=0.0)
    digests_per_day: float = Field(default=0.0, ge=0.0)
    transcriber_gpu_minutes_per_day: float = Field(default=0.0, ge=0.0)


class BakeoffPromptsSnapshot(BaseModel):
    """Frozen prompt templates & Interest Profile captured at bake-off export time (ME-07)."""

    system_prompt_id: uuid.UUID | None = None
    system_prompt_sha256: str
    system_template: str
    user_prompt_id: uuid.UUID | None = None
    user_prompt_sha256: str
    user_template: str
    interest_profile_version: int | None = None
    interest_profile_sha256: str
    interest_profile_markdown: str


class BakeoffDigestEntryInput(BaseModel):
    entry_id: str
    section: str | None = None
    headline: str
    source_excerpt: str = ""
    link_domains: list[str] = Field(default_factory=list)
    timestamp_seconds: int | None = None
    transcript_window: str = ""


class BakeoffCalibrationExample(BaseModel):
    feed_title: str
    item_title: str
    feedback_type: Literal["thumbs_up", "thumbs_down"]
    reason_text: str | None = None
    snapshot_tier: int | None = Field(default=None, ge=1, le=5)


class BakeoffBaselineSnapshot(BaseModel):
    model_name: str | None = None
    num_ctx: int | None = None
    tldr: str | None = None
    takeaways: list[str] = Field(default_factory=list)
    depth_type: str | None = None
    relevance_tier: int | None = Field(default=None, ge=1, le=5)
    relevance_rationale: str | None = None
    digest_entry_tiers: dict[str, int] = Field(default_factory=dict)
    completion_tokens: int | None = None
    latency_ms: int | None = None


class BakeoffCase(BaseModel):
    case_kind: Literal["article", "digest"]
    item_id: uuid.UUID
    feed_id: uuid.UUID
    feed_title: str
    content_kind: Literal["article", "digest", "podcast"] = "article"
    title: str
    author: str | None = None
    raw_url: str
    canonical_url: str
    cluster_id: uuid.UUID | None = None
    published_at: datetime | None = None
    fetched_at: datetime
    extraction_status: str = "fallback_rss"
    extracted_text: str | None = None
    raw_summary: str | None = None
    research_sources: list[EvalResearchSource] = Field(default_factory=list)
    digest_entries_input: list[BakeoffDigestEntryInput] = Field(default_factory=list)
    feed_curation_instructions: str = ""
    active_feed_notes: list[str] = Field(default_factory=list)
    calibration_examples: list[BakeoffCalibrationExample] = Field(default_factory=list)
    baseline_snapshot: BakeoffBaselineSnapshot = Field(default_factory=BakeoffBaselineSnapshot)


class BakeoffDataset(BaseModel):
    schema_version: Literal["1l-bakeoff-v1"] = "1l-bakeoff-v1"
    exported_at: datetime
    source: Literal["database", "fixture"]
    seed: int = 42
    calibration_mode: Literal["production", "off"] = "production"
    supported_max_num_ctx: int = Field(default=8192, ge=2048)
    max_extracted_chars: int = Field(default=24_000, ge=1000)
    stratification_relaxed: bool = False
    prompts_snapshot: BakeoffPromptsSnapshot
    measured_daily_volume: DailyVolumeSnapshot = Field(default_factory=DailyVolumeSnapshot)
    cases: list[BakeoffCase]


# ---------------------------------------------------------------------------
# Objective Bake-Off & HHEM Report Schemas (FR-EVAL-02, FR-EVAL-03)
# ---------------------------------------------------------------------------


class DigestIdContractResult(BaseModel):
    expected_ids: list[str] = Field(default_factory=list)
    returned_ids: list[str] = Field(default_factory=list)
    missing_ids: list[str] = Field(default_factory=list)
    extra_ids: list[str] = Field(default_factory=list)
    duplicate_ids: list[str] = Field(default_factory=list)
    passed: bool = True


class HhemItemScore(BaseModel):
    item_id: uuid.UUID
    tldr_score: float | None = Field(default=None, ge=0.0, le=1.0)
    takeaway_scores: list[float] = Field(default_factory=list)
    mean_takeaway_score: float | None = Field(default=None, ge=0.0, le=1.0)
    min_takeaway_score: float | None = Field(default=None, ge=0.0, le=1.0)
    overall_score: float = Field(ge=0.0, le=1.0)
    min_claim_score: float = Field(ge=0.0, le=1.0)
    below_threshold: bool = False
    chunk_count: int = Field(default=1, ge=1)


class HhemModelSummary(BaseModel):
    model_id: str
    model_revision: str
    threshold: float = DEFAULT_HHEM_THRESHOLD
    scored_items: int = 0
    mean_overall_score: float | None = None
    mean_tldr_score: float | None = None
    p10_overall_score: float | None = None
    mean_takeaway_score: float | None = None
    below_threshold_item_share: float | None = None
    below_threshold_claim_share: float | None = None


class BakeoffCaseResult(BaseModel):
    item_id: uuid.UUID
    case_kind: Literal["article", "digest"]
    feed_id: uuid.UUID
    feed_title: str
    title: str
    tldr: str | None = None
    takeaways: list[str] = Field(default_factory=list)
    depth_type: str | None = None
    relevance_tier: int | None = Field(default=None, ge=1, le=5)
    relevance_rationale: str | None = None
    research_context: str | None = None
    digest_entry_tiers: dict[str, int] = Field(default_factory=dict)
    digest_entry_gists: dict[str, str] = Field(default_factory=dict)
    digest_id_contract: DigestIdContractResult | None = None
    invented_urls: list[str] = Field(default_factory=list)
    enum_or_range_violations: int = 0
    output_truncated: bool = False
    parse_retries: int = 0
    latency_ms: int = 0
    prompt_eval_ms: int | None = None
    generation_ms: int | None = None
    load_duration_ms: int | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens_per_sec: float | None = None
    error: str | None = None
    hhem: HhemItemScore | None = None


class TierAgreementMetrics(BaseModel):
    n_shared: int = 0
    exact: float | None = None
    within_one: float | None = None
    weighted_kappa: float | None = None
    mean_tier_delta: float | None = None


class DailyHeadroomEstimate(BaseModel):
    measured_items_per_day: float = 0.0
    measured_digests_per_day: float = 0.0
    measured_transcriber_gpu_minutes_per_day: float = 0.0
    daily_gpu_hours_budget: float = DEFAULT_DAILY_GPU_HOURS_BUDGET
    available_daily_gpu_minutes: float = 0.0
    estimated_daily_enrichment_gpu_minutes: float | None = None
    headroom_ratio: float | None = None
    within_budget: bool = False


class BakeoffPassSummary(BaseModel):
    total_cases: int = 0
    article_cases: int = 0
    digest_cases: int = 0
    evaluated_cases: int = 0
    failed_cases: int = 0
    schema_valid_rate: float = 0.0
    parse_retry_count: int = 0
    parse_retry_rate: float = 0.0
    enum_or_range_violations: int = 0
    digest_id_contract_pass_rate: float = 1.0
    digest_missing_ids: int = 0
    digest_extra_ids: int = 0
    digest_duplicate_ids: int = 0
    invented_url_count: int = 0
    invented_url_rate: float = 0.0
    truncated_output_count: int = 0
    truncated_output_rate: float = 0.0
    tier_histogram: dict[str, int] = Field(default_factory=lambda: {str(i): 0 for i in range(1, 6)})
    tier5_share: float | None = None
    depth_histogram: dict[str, int] = Field(default_factory=dict)
    p50_completion_tokens: int | None = None
    p95_completion_tokens: int | None = None
    mean_tldr_chars: float | None = None
    mean_takeaway_count: float | None = None
    mean_takeaway_chars: float | None = None
    p50_latency_ms: int | None = None
    p95_latency_ms: int | None = None
    article_p50_latency_ms: int | None = None
    digest_p50_latency_ms: int | None = None
    p50_prompt_eval_ms: int | None = None
    p50_gen_tokens_per_sec: float | None = None
    load_time_ms: int | None = None
    peak_memory_gib: float | None = None
    peak_memory_source: Literal["sysfs_vram_plus_gtt", "ollama_ps", "unavailable"] = "unavailable"
    headroom: DailyHeadroomEstimate = Field(default_factory=DailyHeadroomEstimate)
    hhem: HhemModelSummary | None = None


class BakeoffModelRun(BaseModel):
    model_name: str
    canonical_model_name: str
    num_ctx: int
    thinking_mode: str | None = None
    is_baseline: bool = False
    summary: BakeoffPassSummary
    results: list[BakeoffCaseResult]
    # Optional second pass on baseline for 2-pass noise floor (1l-D02, ME-09)
    noise_floor_pass2_summary: BakeoffPassSummary | None = None
    noise_floor_pass2_results: list[BakeoffCaseResult] | None = None
    self_consistency: TierAgreementMetrics | None = None
    agreement_vs_stored_production: TierAgreementMetrics | None = None
    agreement_vs_baseline: TierAgreementMetrics | None = None


class BakeoffProvenance(BaseModel):
    runtime: str
    baseline_model: str
    num_ctx: int
    calibration_mode: Literal["dataset", "off"] = "dataset"
    exclusive_lock: bool = False
    noise_floor_enabled: bool = True
    daily_gpu_hours_budget: float = DEFAULT_DAILY_GPU_HOURS_BUDGET
    system_prompt_id: uuid.UUID | None = None
    system_prompt_sha256: str
    user_prompt_id: uuid.UUID | None = None
    user_prompt_sha256: str
    interest_profile_version: int | None = None
    interest_profile_sha256: str
    dataset_sha256: str | None = None
    gpu_budget_gib: float | None = None
    gpu_budget_source: str | None = None
    started_at: datetime
    finished_at: datetime


class BakeoffReport(BaseModel):
    schema_version: Literal["1l-bakeoff-v1"] = "1l-bakeoff-v1"
    completed: bool = True
    abort_reason: (
        Literal["lock_timeout", "max_duration", "interrupted", "active_config_changed"] | None
    ) = None
    provenance: BakeoffProvenance
    measured_daily_volume: DailyVolumeSnapshot = Field(default_factory=DailyVolumeSnapshot)
    runs: dict[str, BakeoffModelRun] = Field(default_factory=dict)


class BakeoffModelComparisonRow(BaseModel):
    model_name: str
    schema_valid_rate: float
    digest_id_contract_pass_rate: float
    invented_url_rate: float
    tier_exact_vs_baseline: float | None = None
    tier_within_one_vs_baseline: float | None = None
    tier_kappa_vs_baseline: float | None = None
    mean_tier_delta: float | None = None
    p50_latency_ms: int | None = None
    p95_latency_ms: int | None = None
    p50_gen_tokens_per_sec: float | None = None
    p50_completion_tokens: int | None = None
    load_time_ms: int | None = None
    peak_memory_gib: float | None = None
    peak_memory_source: str = "unavailable"
    within_headroom_budget: bool = False
    headroom_ratio: float | None = None
    hhem_mean_overall: float | None = None
    hhem_mean_takeaway: float | None = None
    hhem_mean_tldr: float | None = None
    hhem_below_threshold_share: float | None = None
    hhem_below_threshold_claim_share: float | None = None


class BakeoffComparison(BaseModel):
    baseline_model: str
    self_consistency_kappa: float | None = None
    self_consistency_exact: float | None = None
    prompt_mismatch_warning: str | None = None
    rows: list[BakeoffModelComparisonRow] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Blind A/B Statistics & Report Schemas (FR-EVAL-04)
# ---------------------------------------------------------------------------


class WilsonInterval(BaseModel):
    low: float = Field(ge=0.0, le=1.0)
    high: float = Field(ge=0.0, le=1.0)


class AbVoteRecord(BaseModel):
    item_id: uuid.UUID
    feed_id: uuid.UUID | None = None
    feed_title: str | None = None
    winner: Literal["baseline", "candidate", "tie", "both_bad"]
    better_tier_side: Literal["baseline", "candidate", "same"] | None = None
    chosen_tier: int | None = Field(default=None, ge=1, le=5)
    baseline_tier: int | None = Field(default=None, ge=1, le=5)
    candidate_tier: int | None = Field(default=None, ge=1, le=5)
    item_was_read: bool = False
    created_at: datetime | None = None


class AbTrialSummary(BaseModel):
    total_votes: int = 0
    candidate_wins: int = 0
    baseline_wins: int = 0
    ties: int = 0
    both_bad: int = 0
    decisive_votes: int = 0
    win_rate_decisive: float | None = None
    win_rate_ties_split: float | None = None
    wilson_ci_95: WilsonInterval = Field(default_factory=lambda: WilsonInterval(low=0.0, high=1.0))
    binomial_p_value: float = 1.0
    outcome: Literal["candidate_preferred", "baseline_preferred", "tie", "insufficient_data"] = (
        "insufficient_data"
    )
    early_stop_ready: bool = False


class AbTrialFeedBreakdown(BaseModel):
    feed_id: uuid.UUID
    feed_title: str
    total_votes: int
    candidate_wins: int
    baseline_wins: int
    ties: int
    both_bad: int


class AbTrialReport(BaseModel):
    schema_version: Literal["1l-ab-v1"] = "1l-ab-v1"
    trial_id: uuid.UUID
    trial_name: str
    status: str
    baseline_model: str
    baseline_num_ctx: int
    candidate_model: str
    candidate_num_ctx: int
    shadow_completed_count: int = 0
    pending_pairs_count: int = 0
    stale_pairs_count: int = 0
    summary: AbTrialSummary
    unread_only_summary: AbTrialSummary
    per_feed: list[AbTrialFeedBreakdown] = Field(default_factory=list)
    votes: list[AbVoteRecord] = Field(default_factory=list)
    generated_at: datetime


# ---------------------------------------------------------------------------
# Pairwise Judge & Agreement Gate Schemas (FR-EVAL-05)
# ---------------------------------------------------------------------------


class JudgePairwiseOutput(BaseModel):
    """Strict structured JSON returned by the pairwise judge model."""

    faithfulness_winner: Literal["A", "B", "tie"]
    usefulness_winner: Literal["A", "B", "tie"]
    overall_winner: Literal["A", "B", "tie"]
    rationale: str = Field(min_length=1, max_length=400)


JudgeVerdict = Literal["baseline", "candidate", "tie", "inconsistent_tie"]


class JudgeItemResult(BaseModel):
    item_id: uuid.UUID
    source_set: Literal["bakeoff", "ab_only", "both"] = "bakeoff"
    forward_faithfulness: Literal["A", "B", "tie"] | None = None
    reverse_faithfulness: Literal["A", "B", "tie"] | None = None
    faithfulness_verdict: JudgeVerdict | None = None
    faithfulness_consistent: bool = False
    forward_usefulness: Literal["A", "B", "tie"] | None = None
    reverse_usefulness: Literal["A", "B", "tie"] | None = None
    usefulness_verdict: JudgeVerdict | None = None
    usefulness_consistent: bool = False
    forward_overall: Literal["A", "B", "tie"] | None = None
    reverse_overall: Literal["A", "B", "tie"] | None = None
    overall_verdict: JudgeVerdict | None = None
    overall_consistent: bool = False
    forward_rationale: str | None = None
    reverse_rationale: str | None = None
    error: str | None = None


class JudgePreferenceSummary(BaseModel):
    evaluated_items: int = 0
    failed_items: int = 0
    candidate_wins: int = 0
    baseline_wins: int = 0
    consistent_ties: int = 0
    inconsistent_ties: int = 0
    decisive_votes: int = 0
    win_rate_decisive: float | None = None
    wilson_ci_95: WilsonInterval = Field(default_factory=lambda: WilsonInterval(low=0.0, high=1.0))
    faithfulness_consistency_rate: float | None = None
    usefulness_consistency_rate: float | None = None
    overall_consistency_rate: float | None = None


class JudgeAgreementGateResult(BaseModel):
    kappa_threshold: float = DEFAULT_JUDGE_KAPPA_THRESHOLD
    min_overlap: int = DEFAULT_JUDGE_MIN_OVERLAP
    hhem_margin: float = DEFAULT_HHEM_MARGIN
    n_hhem_shared: int = 0
    kappa_vs_hhem: float | None = None
    hhem_gate_passed: bool = False
    n_ab_shared: int = 0
    kappa_vs_ab: float | None = None
    ab_gate_passed: bool = False
    agreement_gate_passed: bool = False
    gate_failure_reasons: list[str] = Field(default_factory=list)


class JudgeReport(BaseModel):
    schema_version: Literal["1l-judge-v1"] = "1l-judge-v1"
    completed: bool = True
    abort_reason: Literal["lock_timeout", "max_duration", "interrupted"] | None = None
    judge_model: str
    judge_num_ctx: int
    rubric_version: str = JUDGE_RUBRIC_VERSION
    rubric_sha256: str
    baseline_model: str
    candidate_model: str
    bakeoff_report_sha256: str | None = None
    ab_trial_id: uuid.UUID | None = None
    bakeoff_set_summary: JudgePreferenceSummary
    ab_calibration_set_summary: JudgePreferenceSummary | None = None
    agreement_gate: JudgeAgreementGateResult
    results: list[JudgeItemResult] = Field(default_factory=list)
    started_at: datetime
    finished_at: datetime


# ---------------------------------------------------------------------------
# Decision Engine Schemas (FR-EVAL-06)
# ---------------------------------------------------------------------------


class DecisionGateCheck(BaseModel):
    gate_id: Literal["G1", "G2", "G3", "G4"]
    name: str
    passed: bool | None  # None when inconclusive/missing optional data
    detail: str


class DecisionEvaluation(BaseModel):
    tier_gib: Literal[16, 32, 96]
    baseline_model: str
    candidate_model: str
    verdict: Literal["promote", "keep_baseline", "inconclusive"]
    checks: list[DecisionGateCheck]
    summary_reason: str


# ---------------------------------------------------------------------------
# Pure Functions: Stratification, Validity, Blind Ordering, Statistics
# ---------------------------------------------------------------------------


def compute_blind_order(
    order_salt: str, item_id: uuid.UUID
) -> Literal["baseline_first", "candidate_first"]:
    """Deterministic server-side HMAC ordering per (trial salt, item_id) (1l-D07)."""
    digest = hmac.new(
        order_salt.encode("utf-8"),
        str(item_id).encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return "baseline_first" if (digest[0] & 1) == 0 else "candidate_first"


def compute_pair_token(
    order_salt: str,
    *,
    trial_id: uuid.UUID,
    item_id: uuid.UUID,
    baseline_enrichment_id: uuid.UUID,
    candidate_enrichment_id: uuid.UUID,
) -> str:
    """Opaque HMAC token pinning the exact enrichment pair shown in Compare (ME-02)."""
    msg = f"{trial_id}:{item_id}:{baseline_enrichment_id}:{candidate_enrichment_id}"
    return hmac.new(order_salt.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def select_stratified_bakeoff_cases(
    pool: Sequence[BakeoffCase],
    *,
    article_target: int = 50,
    digest_target: int = 10,
    max_per_feed: int = 3,
    seed: int = 42,
    pinned_item_ids: Sequence[uuid.UUID] = (),
) -> tuple[list[BakeoffCase], bool]:
    """Deterministic stratified selection by (depth_type, feed_id) + digests (FR-EVAL-01).

    Returns (selected_cases, stratification_relaxed).
    """
    pinned_set = set(pinned_item_ids)
    selected: list[BakeoffCase] = []
    seen_ids: set[uuid.UUID] = set()
    per_feed_counts: Counter[uuid.UUID] = Counter()
    relaxed = False

    # Seed pinned trial items first (e.g. --include-trial) in deterministic item_id order
    pinned_articles = sorted(
        [c for c in pool if c.item_id in pinned_set and c.case_kind == "article"],
        key=lambda c: str(c.item_id),
    )
    for case in pinned_articles:
        if len(selected) >= article_target:
            break
        selected.append(case)
        seen_ids.add(case.item_id)
        per_feed_counts[case.feed_id] += 1

    # Remaining articles stratified round-robin across (depth_type, feed_id)
    remaining_articles = [c for c in pool if c.case_kind == "article" and c.item_id not in seen_ids]
    by_depth: dict[str, dict[uuid.UUID, list[BakeoffCase]]] = {}
    for c in remaining_articles:
        depth_key = c.baseline_snapshot.depth_type or "unknown"
        by_depth.setdefault(depth_key, {}).setdefault(c.feed_id, []).append(c)

    rng = random.Random(seed)  # noqa: S311
    depth_keys = sorted(by_depth.keys())
    depth_feed_queues: dict[str, list[tuple[uuid.UUID, list[BakeoffCase]]]] = {}
    for dk in depth_keys:
        feed_map = by_depth[dk]
        ordered_feeds: list[tuple[uuid.UUID, list[BakeoffCase]]] = []
        for fid in sorted(feed_map.keys(), key=str):
            items = sorted(feed_map[fid], key=lambda c: (c.fetched_at, str(c.item_id)))
            rng.shuffle(items)
            ordered_feeds.append((fid, items))
        rng.shuffle(ordered_feeds)
        depth_feed_queues[dk] = ordered_feeds

    def _fill_articles(*, enforce_cap: bool) -> None:
        made_progress = True
        while len(selected) < article_target and made_progress:
            made_progress = False
            for dk in depth_keys:
                if len(selected) >= article_target:
                    break
                queues = depth_feed_queues[dk]
                for idx in range(len(queues)):
                    fid, items = queues[idx]
                    if enforce_cap and per_feed_counts[fid] >= max_per_feed:
                        continue
                    while items and items[0].item_id in seen_ids:
                        items.pop(0)
                    if not items:
                        continue
                    chosen = items.pop(0)
                    selected.append(chosen)
                    seen_ids.add(chosen.item_id)
                    per_feed_counts[fid] += 1
                    # Rotate feed to back of this depth's queue for fairness
                    queues.append(queues.pop(idx))
                    made_progress = True
                    break

    _fill_articles(enforce_cap=True)
    if len(selected) < article_target and any(
        any(items for _, items in queues) for queues in depth_feed_queues.values()
    ):
        relaxed = True
        _fill_articles(enforce_cap=False)

    # Digests stratified round-robin across feed_id
    digest_pool = [
        c
        for c in pool
        if c.case_kind == "digest" and c.digest_entries_input and c.item_id not in seen_ids
    ]
    digest_by_feed: dict[uuid.UUID, list[BakeoffCase]] = {}
    for c in digest_pool:
        digest_by_feed.setdefault(c.feed_id, []).append(c)

    rng_d = random.Random(seed + 1)  # noqa: S311
    digest_queues: list[tuple[uuid.UUID, list[BakeoffCase]]] = []
    for fid in sorted(digest_by_feed.keys(), key=str):
        items = sorted(digest_by_feed[fid], key=lambda c: (c.fetched_at, str(c.item_id)))
        rng_d.shuffle(items)
        digest_queues.append((fid, items))
    rng_d.shuffle(digest_queues)

    digest_selected: list[BakeoffCase] = []
    digest_per_feed: Counter[uuid.UUID] = Counter()

    def _fill_digests(*, enforce_cap: bool) -> None:
        made_progress = True
        while len(digest_selected) < digest_target and made_progress:
            made_progress = False
            for idx in range(len(digest_queues)):
                fid, items = digest_queues[idx]
                if enforce_cap and digest_per_feed[fid] >= max_per_feed:
                    continue
                if not items:
                    continue
                chosen = items.pop(0)
                digest_selected.append(chosen)
                seen_ids.add(chosen.item_id)
                digest_per_feed[fid] += 1
                digest_queues.append(digest_queues.pop(idx))
                made_progress = True
                break

    _fill_digests(enforce_cap=True)
    if len(digest_selected) < digest_target and any(items for _, items in digest_queues):
        relaxed = True
        _fill_digests(enforce_cap=False)

    return selected + digest_selected, relaxed


def _extract_canonical_urls(text: str | None) -> set[str]:
    if not text:
        return set()
    found: set[str] = set()
    for match in _URL_EXTRACT_RE.findall(text):
        cleaned = match.rstrip(_TRAILING_URL_PUNCT)
        if not cleaned:
            continue
        try:
            found.add(canonicalize_url(cleaned))
        except ValueError:
            found.add(cleaned.lower())
    return found


def detect_invented_urls(
    *,
    generated_texts: Sequence[str | None],
    case: BakeoffCase,
) -> list[str]:
    """Return any canonicalized http(s) URLs in generated output absent from source inputs."""
    allowed_urls: set[str] = set()
    for candidate_url in (case.raw_url, case.canonical_url):
        if candidate_url:
            try:
                allowed_urls.add(canonicalize_url(candidate_url))
            except ValueError:
                allowed_urls.add(candidate_url.lower())
    allowed_urls |= _extract_canonical_urls(case.extracted_text)
    allowed_urls |= _extract_canonical_urls(case.raw_summary)
    for rs in case.research_sources:
        try:
            allowed_urls.add(canonicalize_url(rs.source_url))
        except ValueError:
            allowed_urls.add(rs.source_url.lower())
        allowed_urls |= _extract_canonical_urls(rs.excerpt)
    allowed_domains: set[str] = set()
    for de in case.digest_entries_input:
        allowed_urls |= _extract_canonical_urls(de.source_excerpt)
        allowed_urls |= _extract_canonical_urls(de.transcript_window)
        for dom in de.link_domains:
            d_clean = dom.strip().lower().lstrip(".")
            if d_clean:
                allowed_domains.add(d_clean)

    invented: list[str] = []
    seen_inv: set[str] = set()
    for text in generated_texts:
        for url in sorted(_extract_canonical_urls(text)):
            if url in allowed_urls or url in seen_inv:
                continue
            host = (urlparse(url).hostname or "").lower()
            if (
                case.case_kind == "digest"
                and host
                and any(host == d or host.endswith(f".{d}") for d in allowed_domains)
            ):
                continue
            seen_inv.add(url)
            invented.append(url)
    return invented


def check_digest_id_contract(
    expected_ids: Sequence[str],
    returned_ids: Sequence[str],
) -> DigestIdContractResult:
    """Check strict 1h ID-only contract: no missing, extra, or duplicate entry IDs."""
    exp_list = list(expected_ids)
    ret_list = list(returned_ids)
    exp_set = set(exp_list)
    ret_counts = Counter(ret_list)
    missing = [eid for eid in exp_list if eid not in ret_counts]
    extra = sorted({rid for rid in ret_list if rid not in exp_set})
    dups = sorted(rid for rid, cnt in ret_counts.items() if cnt > 1)
    return DigestIdContractResult(
        expected_ids=exp_list,
        returned_ids=ret_list,
        missing_ids=missing,
        extra_ids=extra,
        duplicate_ids=dups,
        passed=(not missing and not extra and not dups),
    )


def kappa_weighted(
    tiers_a: Sequence[int | None],
    tiers_b: Sequence[int | None],
) -> float | None:
    """Quadratic-weighted Cohen's kappa over 1..5 tiers."""
    pairs = [
        (a, b) for a, b in zip(tiers_a, tiers_b, strict=False) if a is not None and b is not None
    ]
    if len(pairs) < 2:
        return None
    n = len(pairs)
    obs = Counter(pairs)
    ma = Counter(a for a, _ in pairs)
    mb = Counter(b for _, b in pairs)
    cats = range(1, 6)
    o = sum((((i - j) ** 2) / 16.0) * (obs[(i, j)] / n) for i in cats for j in cats)
    e = sum((((i - j) ** 2) / 16.0) * (ma[i] / n) * (mb[j] / n) for i in cats for j in cats)
    if e <= 1e-12:
        return None
    return round(1.0 - (o / e), 4)


def kappa_nominal(
    labels_a: Sequence[str | None],
    labels_b: Sequence[str | None],
) -> float | None:
    """Unweighted nominal Cohen's kappa; None if n < 2 or single-category degenerate (ME-10)."""
    pairs = [
        (a, b) for a, b in zip(labels_a, labels_b, strict=False) if a is not None and b is not None
    ]
    if len(pairs) < 2:
        return None
    n = len(pairs)
    cats = sorted({a for a, _ in pairs} | {b for _, b in pairs})
    p_o = sum(1 for a, b in pairs if a == b) / n
    ma = Counter(a for a, _ in pairs)
    mb = Counter(b for _, b in pairs)
    p_e = sum((ma[c] / n) * (mb[c] / n) for c in cats)
    if p_e >= 1.0 - 1e-12:
        return None
    return round((p_o - p_e) / (1.0 - p_e), 4)


def compute_tier_agreement(
    tiers_a: Sequence[int | None],
    tiers_b: Sequence[int | None],
) -> TierAgreementMetrics:
    pairs = [
        (a, b) for a, b in zip(tiers_a, tiers_b, strict=False) if a is not None and b is not None
    ]
    if not pairs:
        return TierAgreementMetrics(n_shared=0)
    n = len(pairs)
    exact = sum(1 for a, b in pairs if a == b) / n
    within1 = sum(1 for a, b in pairs if abs(a - b) <= 1) / n
    mean_delta = sum(b - a for a, b in pairs) / n
    return TierAgreementMetrics(
        n_shared=n,
        exact=round(exact, 4),
        within_one=round(within1, 4),
        weighted_kappa=kappa_weighted([a for a, _ in pairs], [b for _, b in pairs]),
        mean_tier_delta=round(mean_delta, 4),
    )


def wilson_ci_95(k: int, n: int, *, z: float = WILSON_Z_95) -> WilsonInterval:
    """Wilson score 95% CI. Returns (0.0, 1.0) at n == 0 (ME-10)."""
    if n <= 0:
        return WilsonInterval(low=0.0, high=1.0)
    k_clamped = max(0, min(k, n))
    p_hat = k_clamped / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p_hat + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt((p_hat * (1.0 - p_hat) + z2 / (4.0 * n)) / n)) / denom
    return WilsonInterval(
        low=round(max(0.0, center - half), 4),
        high=round(min(1.0, center + half), 4),
    )


def binom_two_sided_pvalue(k: int, n: int) -> float:
    """Exact two-sided binomial sign-test p-value against p=0.50 (zero scipy dependency)."""
    if n <= 0:
        return 1.0
    k_clamped = max(0, min(k, n))
    tail = min(k_clamped, n - k_clamped)
    denom = float(2**n)
    prob = sum(math.comb(n, i) for i in range(tail + 1)) / denom
    return round(min(1.0, 2.0 * prob), 6)


def compute_ab_trial_summary(
    votes: Sequence[AbVoteRecord],
    *,
    min_decisive_votes: int = DEFAULT_AB_MIN_DECISIVE_VOTES,
    target_votes: int = DEFAULT_AB_TARGET_VOTES,
) -> AbTrialSummary:
    c_wins = sum(1 for v in votes if v.winner == "candidate")
    b_wins = sum(1 for v in votes if v.winner == "baseline")
    ties = sum(1 for v in votes if v.winner == "tie")
    both_bad = sum(1 for v in votes if v.winner == "both_bad")
    total = len(votes)
    decisive = c_wins + b_wins
    ties_denom = decisive + ties

    win_decisive = round(c_wins / decisive, 4) if decisive > 0 else None
    win_ties_split = round((c_wins + 0.5 * ties) / ties_denom, 4) if ties_denom > 0 else None
    ci = wilson_ci_95(c_wins, decisive)
    pval = binom_two_sided_pvalue(c_wins, decisive)

    outcome: Literal["candidate_preferred", "baseline_preferred", "tie", "insufficient_data"]
    if decisive >= min_decisive_votes and ci.low > 0.50:
        outcome = "candidate_preferred"
    elif decisive >= min_decisive_votes and ci.high < 0.50:
        outcome = "baseline_preferred"
    elif total >= target_votes and ci.low <= 0.50 <= ci.high:
        outcome = "tie"
    else:
        outcome = "insufficient_data"

    return AbTrialSummary(
        total_votes=total,
        candidate_wins=c_wins,
        baseline_wins=b_wins,
        ties=ties,
        both_bad=both_bad,
        decisive_votes=decisive,
        win_rate_decisive=win_decisive,
        win_rate_ties_split=win_ties_split,
        wilson_ci_95=ci,
        binomial_p_value=pval,
        outcome=outcome,
        early_stop_ready=outcome in ("candidate_preferred", "baseline_preferred"),
    )


def compute_daily_headroom(
    *,
    daily_volume: DailyVolumeSnapshot,
    article_p50_latency_ms: int | None,
    digest_p50_latency_ms: int | None,
    overall_p50_latency_ms: int | None,
    daily_gpu_hours_budget: float = DEFAULT_DAILY_GPU_HOURS_BUDGET,
) -> DailyHeadroomEstimate:
    avail_min = max(
        0.0, daily_gpu_hours_budget * 60.0 - daily_volume.transcriber_gpu_minutes_per_day
    )
    art_ms = (
        article_p50_latency_ms if article_p50_latency_ms is not None else overall_p50_latency_ms
    )
    dig_ms = digest_p50_latency_ms if digest_p50_latency_ms is not None else art_ms
    if art_ms is None:
        return DailyHeadroomEstimate(
            measured_items_per_day=daily_volume.items_per_day,
            measured_digests_per_day=daily_volume.digests_per_day,
            measured_transcriber_gpu_minutes_per_day=daily_volume.transcriber_gpu_minutes_per_day,
            daily_gpu_hours_budget=daily_gpu_hours_budget,
            available_daily_gpu_minutes=round(avail_min, 2),
            estimated_daily_enrichment_gpu_minutes=None,
            headroom_ratio=None,
            within_budget=False,
        )
    art_gpu_min = (daily_volume.items_per_day * (art_ms / 1000.0)) / 60.0
    dig_gpu_min = (
        (daily_volume.digests_per_day * ((dig_ms or art_ms) / 1000.0)) / 60.0
        if daily_volume.digests_per_day > 0
        else 0.0
    )
    est_min = round(art_gpu_min + dig_gpu_min, 2)
    ratio = round(est_min / avail_min, 4) if avail_min > 0.0 else None
    within = avail_min > 0.0 and est_min <= avail_min
    return DailyHeadroomEstimate(
        measured_items_per_day=daily_volume.items_per_day,
        measured_digests_per_day=daily_volume.digests_per_day,
        measured_transcriber_gpu_minutes_per_day=daily_volume.transcriber_gpu_minutes_per_day,
        daily_gpu_hours_budget=daily_gpu_hours_budget,
        available_daily_gpu_minutes=round(avail_min, 2),
        estimated_daily_enrichment_gpu_minutes=est_min,
        headroom_ratio=ratio,
        within_budget=within,
    )


def compute_bakeoff_pass_summary(
    results: Sequence[BakeoffCaseResult],
    *,
    daily_volume: DailyVolumeSnapshot,
    daily_gpu_hours_budget: float = DEFAULT_DAILY_GPU_HOURS_BUDGET,
    load_time_ms: int | None = None,
    peak_memory_gib: float | None = None,
    peak_memory_source: Literal["sysfs_vram_plus_gtt", "ollama_ps", "unavailable"] = "unavailable",
    hhem_summary: HhemModelSummary | None = None,
) -> BakeoffPassSummary:
    total = len(results)
    articles = [r for r in results if r.case_kind == "article"]
    digests = [r for r in results if r.case_kind == "digest"]
    evaluated = [r for r in results if r.error is None]
    eval_n = len(evaluated)
    failed = total - eval_n

    retry_cnt = sum(r.parse_retries for r in results)
    enum_viol = sum(r.enum_or_range_violations for r in results)

    dig_checked = [r for r in digests if r.digest_id_contract is not None]
    dig_passed = sum(
        1
        for r in dig_checked
        if r.error is None and r.digest_id_contract and r.digest_id_contract.passed
    )
    dig_missing = sum(
        len(r.digest_id_contract.missing_ids) for r in dig_checked if r.digest_id_contract
    )
    dig_extra = sum(
        len(r.digest_id_contract.extra_ids) for r in dig_checked if r.digest_id_contract
    )
    dig_dup = sum(
        len(r.digest_id_contract.duplicate_ids) for r in dig_checked if r.digest_id_contract
    )
    dig_rate = round(dig_passed / len(dig_checked), 4) if dig_checked else 1.0

    inv_cases = sum(1 for r in evaluated if r.invented_urls)
    inv_total = sum(len(r.invented_urls) for r in evaluated)
    trunc_cnt = sum(1 for r in evaluated if r.output_truncated)

    hist = {str(i): 0 for i in range(1, 6)}
    depth_hist: Counter[str] = Counter()
    eval_articles = [r for r in evaluated if r.case_kind == "article"]
    for r in eval_articles:
        if r.relevance_tier is not None:
            hist[str(r.relevance_tier)] += 1
        if r.depth_type:
            depth_hist[r.depth_type] += 1

    tier_total = sum(hist.values())
    tier5_share = round(hist["5"] / tier_total, 4) if tier_total > 0 else None

    comp_tokens = sorted(r.completion_tokens for r in evaluated if r.completion_tokens > 0)
    tldr_lens = [len(r.tldr) for r in eval_articles if r.tldr]
    tk_counts = [len(r.takeaways) for r in eval_articles]
    tk_chars = [len(t) for r in eval_articles for t in r.takeaways]

    all_lat = sorted(r.latency_ms for r in evaluated if r.latency_ms > 0)
    art_lat = sorted(r.latency_ms for r in eval_articles if r.latency_ms > 0)
    dig_lat = sorted(
        r.latency_ms for r in evaluated if r.case_kind == "digest" and r.latency_ms > 0
    )
    pre_ms = sorted(
        r.prompt_eval_ms for r in evaluated if r.prompt_eval_ms is not None and r.prompt_eval_ms > 0
    )
    tps_vals = sorted(
        r.tokens_per_sec for r in evaluated if r.tokens_per_sec is not None and r.tokens_per_sec > 0
    )

    p50_lat = _percentile(all_lat, 0.50)
    p95_lat = _percentile(all_lat, 0.95)
    art_p50 = _percentile(art_lat, 0.50)
    dig_p50 = _percentile(dig_lat, 0.50)
    p50_pre = _percentile(pre_ms, 0.50)
    p50_tps: float | None = None
    if tps_vals:
        mid = len(tps_vals) // 2
        p50_tps = round(
            tps_vals[mid] if len(tps_vals) % 2 == 1 else (tps_vals[mid - 1] + tps_vals[mid]) / 2.0,
            2,
        )

    headroom = compute_daily_headroom(
        daily_volume=daily_volume,
        article_p50_latency_ms=art_p50,
        digest_p50_latency_ms=dig_p50,
        overall_p50_latency_ms=p50_lat,
        daily_gpu_hours_budget=daily_gpu_hours_budget,
    )

    return BakeoffPassSummary(
        total_cases=total,
        article_cases=len(articles),
        digest_cases=len(digests),
        evaluated_cases=eval_n,
        failed_cases=failed,
        schema_valid_rate=round(eval_n / total, 4) if total > 0 else 0.0,
        parse_retry_count=retry_cnt,
        parse_retry_rate=round(retry_cnt / total, 4) if total > 0 else 0.0,
        enum_or_range_violations=enum_viol,
        digest_id_contract_pass_rate=dig_rate,
        digest_missing_ids=dig_missing,
        digest_extra_ids=dig_extra,
        digest_duplicate_ids=dig_dup,
        invented_url_count=inv_total,
        invented_url_rate=round(inv_cases / eval_n, 4) if eval_n > 0 else 0.0,
        truncated_output_count=trunc_cnt,
        truncated_output_rate=round(trunc_cnt / eval_n, 4) if eval_n > 0 else 0.0,
        tier_histogram=hist,
        tier5_share=tier5_share,
        depth_histogram=dict(sorted(depth_hist.items())),
        p50_completion_tokens=_percentile(comp_tokens, 0.50),
        p95_completion_tokens=_percentile(comp_tokens, 0.95),
        mean_tldr_chars=round(sum(tldr_lens) / len(tldr_lens), 1) if tldr_lens else None,
        mean_takeaway_count=round(sum(tk_counts) / len(tk_counts), 2) if tk_counts else None,
        mean_takeaway_chars=round(sum(tk_chars) / len(tk_chars), 1) if tk_chars else None,
        p50_latency_ms=p50_lat,
        p95_latency_ms=p95_lat,
        article_p50_latency_ms=art_p50,
        digest_p50_latency_ms=dig_p50,
        p50_prompt_eval_ms=p50_pre,
        p50_gen_tokens_per_sec=p50_tps,
        load_time_ms=load_time_ms,
        peak_memory_gib=round(peak_memory_gib, 2) if peak_memory_gib is not None else None,
        peak_memory_source=peak_memory_source,
        headroom=headroom,
        hhem=hhem_summary,
    )


# ---------------------------------------------------------------------------
# Pure Functions: HHEM Chunking & Aggregation (FR-EVAL-03, 1l-D04)
# ---------------------------------------------------------------------------


def build_hhem_source_text(case: BakeoffCase) -> str:
    """Assemble full source text for HHEM faithfulness scoring."""
    parts: list[str] = []
    if case.title.strip():
        parts.append(case.title.strip())
    body = (case.extracted_text or "").strip() if case.extraction_status == "ok" else ""
    if not body:
        body = (case.extracted_text or case.raw_summary or "").strip()
    if body:
        parts.append(body)
    for rs in case.research_sources:
        if rs.excerpt.strip():
            parts.append(rs.excerpt.strip())
    if case.case_kind == "digest":
        for de in case.digest_entries_input:
            entry_bits = [
                de.headline.strip(),
                de.source_excerpt.strip(),
                de.transcript_window.strip(),
            ]
            joined = " ".join(b for b in entry_bits if b)
            if joined:
                parts.append(joined)
    return "\n\n".join(parts)


def chunk_source_for_hhem(
    source_text: str,
    *,
    chunk_words: int = 320,
    overlap_words: int = 48,
    max_chunks: int = 16,
    max_chunk_chars: int = 8_000,
) -> list[str]:
    """Deterministically split long source text into overlapping word-bounded windows (1l §5.2)."""
    words = source_text.split()
    if not words:
        return []
    step = max(1, chunk_words - overlap_words)
    chunks: list[str] = []
    start = 0
    while start < len(words) and len(chunks) < max_chunks:
        window = " ".join(words[start : start + chunk_words])
        if len(window) > max_chunk_chars:
            window = window[:max_chunk_chars]
        chunks.append(window)
        if start + chunk_words >= len(words):
            break
        start += step
    return chunks


def aggregate_hhem_item_scores(
    *,
    item_id: uuid.UUID,
    tldr_chunk_scores: Sequence[float],
    takeaway_chunk_scores: Sequence[Sequence[float]],
    threshold: float = DEFAULT_HHEM_THRESHOLD,
    chunk_count: int | None = None,
) -> HhemItemScore:
    """Aggregate chunk scores per claim using max-over-chunks (1l-D04, EV-18).

    Per owner decision 2026-12-06 (EV-18), gated item metrics (overall_score,
    min_claim_score, below_threshold) are computed strictly over takeaway and
    digest-gist claims (takeaway_chunk_scores). Article TL;DR scores are retained
    as informational tldr_score and never fail G3.
    """
    tldr_score = round(max(tldr_chunk_scores), 4) if tldr_chunk_scores else None
    tk_scores = [round(max(cs) if cs else 0.0, 4) for cs in takeaway_chunk_scores]
    inferred_chunks = (
        chunk_count
        if chunk_count is not None
        else max([1, len(tldr_chunk_scores), *(len(cs) for cs in takeaway_chunk_scores)])
    )
    gated_claims = tk_scores if tk_scores else ([tldr_score] if tldr_score is not None else [0.0])
    overall = round(sum(gated_claims) / len(gated_claims), 4)
    min_claim = min(gated_claims)
    mean_tk = round(sum(tk_scores) / len(tk_scores), 4) if tk_scores else None
    min_tk = min(tk_scores) if tk_scores else None
    return HhemItemScore(
        item_id=item_id,
        tldr_score=tldr_score,
        takeaway_scores=tk_scores,
        mean_takeaway_score=mean_tk,
        min_takeaway_score=min_tk,
        overall_score=overall,
        min_claim_score=min_claim,
        below_threshold=min_claim < threshold,
        chunk_count=max(1, inferred_chunks),
    )


def summarize_hhem_scores(
    item_scores: Sequence[HhemItemScore],
    *,
    model_id: str,
    model_revision: str,
    threshold: float = DEFAULT_HHEM_THRESHOLD,
) -> HhemModelSummary:
    if not item_scores:
        return HhemModelSummary(
            model_id=model_id,
            model_revision=model_revision,
            threshold=threshold,
            scored_items=0,
        )
    n = len(item_scores)
    overall_vals = sorted(s.overall_score for s in item_scores)
    tldr_vals = [s.tldr_score for s in item_scores if s.tldr_score is not None]
    tk_vals = [sc for s in item_scores for sc in s.takeaway_scores]
    p10_idx = max(0, min(n - 1, math.floor(0.10 * (n - 1))))
    below_items = sum(1 for s in item_scores if s.below_threshold)
    below_claims = sum(1 for sc in tk_vals if sc < threshold)
    return HhemModelSummary(
        model_id=model_id,
        model_revision=model_revision,
        threshold=threshold,
        scored_items=n,
        mean_overall_score=round(sum(overall_vals) / n, 4),
        mean_tldr_score=round(sum(tldr_vals) / len(tldr_vals), 4) if tldr_vals else None,
        p10_overall_score=round(overall_vals[p10_idx], 4),
        mean_takeaway_score=round(sum(tk_vals) / len(tk_vals), 4) if tk_vals else None,
        below_threshold_item_share=round(below_items / n, 4),
        below_threshold_claim_share=round(below_claims / len(tk_vals), 4) if tk_vals else 0.0,
    )


# ---------------------------------------------------------------------------
# Pure Functions: Dual-Order Judge Reconciliation & Agreement Gate (FR-EVAL-05)
# ---------------------------------------------------------------------------


def reconcile_dual_order_verdict(
    forward_raw: Literal["A", "B", "tie"],
    reverse_raw: Literal["A", "B", "tie"],
) -> tuple[JudgeVerdict, bool]:
    """Map forward (A=baseline, B=candidate) + reverse (A=candidate, B=baseline) verdicts."""
    fwd_map: dict[str, Literal["baseline", "candidate", "tie"]] = {
        "A": "baseline",
        "B": "candidate",
        "tie": "tie",
    }
    rev_map: dict[str, Literal["baseline", "candidate", "tie"]] = {
        "A": "candidate",
        "B": "baseline",
        "tie": "tie",
    }
    f_v = fwd_map[forward_raw]
    r_v = rev_map[reverse_raw]
    if f_v == r_v:
        return f_v, True
    return "inconsistent_tie", False


def summarize_judge_results(results: Sequence[JudgeItemResult]) -> JudgePreferenceSummary:
    ok = [r for r in results if r.error is None and r.overall_verdict is not None]
    failed = len(results) - len(ok)
    c_wins = sum(1 for r in ok if r.overall_verdict == "candidate")
    b_wins = sum(1 for r in ok if r.overall_verdict == "baseline")
    c_ties = sum(1 for r in ok if r.overall_verdict == "tie")
    i_ties = sum(1 for r in ok if r.overall_verdict == "inconsistent_tie")
    decisive = c_wins + b_wins
    n = len(ok)
    return JudgePreferenceSummary(
        evaluated_items=n,
        failed_items=failed,
        candidate_wins=c_wins,
        baseline_wins=b_wins,
        consistent_ties=c_ties,
        inconsistent_ties=i_ties,
        decisive_votes=decisive,
        win_rate_decisive=round(c_wins / decisive, 4) if decisive > 0 else None,
        wilson_ci_95=wilson_ci_95(c_wins, decisive),
        faithfulness_consistency_rate=round(sum(1 for r in ok if r.faithfulness_consistent) / n, 4)
        if n > 0
        else None,
        usefulness_consistency_rate=round(sum(1 for r in ok if r.usefulness_consistent) / n, 4)
        if n > 0
        else None,
        overall_consistency_rate=round(sum(1 for r in ok if r.overall_consistent) / n, 4)
        if n > 0
        else None,
    )


def evaluate_judge_agreement_gate(
    *,
    judge_results: Sequence[JudgeItemResult],
    hhem_baseline_by_item: Mapping[uuid.UUID, float],
    hhem_candidate_by_item: Mapping[uuid.UUID, float],
    ab_votes_by_item: Mapping[uuid.UUID, Literal["baseline", "candidate", "tie", "both_bad"]],
    kappa_threshold: float = DEFAULT_JUDGE_KAPPA_THRESHOLD,
    min_overlap: int = DEFAULT_JUDGE_MIN_OVERLAP,
    hhem_margin: float = DEFAULT_HHEM_MARGIN,
) -> JudgeAgreementGateResult:
    """Enforce mandatory dual-anchor Cohen's kappa agreement gate (FR-EVAL-05, ME-10)."""
    judge_by_item = {
        r.item_id: r for r in judge_results if r.error is None and r.overall_verdict is not None
    }

    # 1. Judge faithfulness vs. HHEM pairwise labels
    hhem_labels: list[str | None] = []
    judge_faith_labels: list[str | None] = []
    for item_id, jr in judge_by_item.items():
        if item_id in hhem_baseline_by_item and item_id in hhem_candidate_by_item:
            diff = hhem_candidate_by_item[item_id] - hhem_baseline_by_item[item_id]
            if diff >= hhem_margin:
                h_lbl = "candidate"
            elif -diff >= hhem_margin:
                h_lbl = "baseline"
            else:
                h_lbl = "tie"
            j_lbl = (
                "tie"
                if jr.faithfulness_verdict in (None, "inconsistent_tie")
                else jr.faithfulness_verdict
            )
            hhem_labels.append(h_lbl)
            judge_faith_labels.append(j_lbl)

    n_hhem = len(hhem_labels)
    k_hhem = kappa_nominal(hhem_labels, judge_faith_labels) if n_hhem >= 2 else None

    # 2. Judge overall vs. Owner blind A/B (excluding both_bad)
    ab_labels: list[str | None] = []
    judge_ov_labels: list[str | None] = []
    for item_id, jr in judge_by_item.items():
        vote_w = ab_votes_by_item.get(item_id)
        if vote_w is None or vote_w == "both_bad":
            continue
        j_lbl = "tie" if jr.overall_verdict in (None, "inconsistent_tie") else jr.overall_verdict
        ab_labels.append(vote_w)
        judge_ov_labels.append(j_lbl)

    n_ab = len(ab_labels)
    k_ab = kappa_nominal(ab_labels, judge_ov_labels) if n_ab >= 2 else None

    reasons: list[str] = []
    hhem_ok = True
    if n_hhem < min_overlap:
        hhem_ok = False
        reasons.append(f"hhem_insufficient_overlap: {n_hhem} < {min_overlap}")
    elif k_hhem is None:
        hhem_ok = False
        reasons.append("hhem_kappa_undefined_single_category")
    elif k_hhem < kappa_threshold:
        hhem_ok = False
        reasons.append(f"hhem_kappa_below_threshold: {k_hhem:.4f} < {kappa_threshold:.2f}")

    ab_ok = True
    if n_ab < min_overlap:
        ab_ok = False
        reasons.append(f"ab_insufficient_overlap: {n_ab} < {min_overlap}")
    elif k_ab is None:
        ab_ok = False
        reasons.append("ab_kappa_undefined_single_category")
    elif k_ab < kappa_threshold:
        ab_ok = False
        reasons.append(f"ab_kappa_below_threshold: {k_ab:.4f} < {kappa_threshold:.2f}")

    return JudgeAgreementGateResult(
        kappa_threshold=kappa_threshold,
        min_overlap=min_overlap,
        hhem_margin=hhem_margin,
        n_hhem_shared=n_hhem,
        kappa_vs_hhem=k_hhem,
        hhem_gate_passed=hhem_ok,
        n_ab_shared=n_ab,
        kappa_vs_ab=k_ab,
        ab_gate_passed=ab_ok,
        agreement_gate_passed=(hhem_ok and ab_ok),
        gate_failure_reasons=reasons,
    )


# ---------------------------------------------------------------------------
# Pure Functions: Report Comparison & §6.4 Promotion Decision Engine (FR-EVAL-06)
# ---------------------------------------------------------------------------


def compare_bakeoff_reports(
    report_a: BakeoffReport,
    report_b: BakeoffReport | None = None,
    *,
    baseline_model: str | None = None,
    allow_prompt_mismatch: bool = False,
) -> BakeoffComparison:
    """Compare models in a single BakeoffReport or across two BakeoffReports (ME-07)."""
    mismatch_warn: str | None = None
    merged_runs: dict[str, BakeoffModelRun] = dict(report_a.runs)
    if report_b is not None:
        pa, pb = report_a.provenance, report_b.provenance
        diffs: list[str] = []
        if pa.system_prompt_sha256 != pb.system_prompt_sha256:
            diffs.append("system_prompt_sha256")
        if pa.user_prompt_sha256 != pb.user_prompt_sha256:
            diffs.append("user_prompt_sha256")
        if pa.interest_profile_sha256 != pb.interest_profile_sha256:
            diffs.append("interest_profile_sha256")
        if diffs:
            msg = f"Bake-off reports have mismatched prompt/profile hashes: {', '.join(diffs)}"
            if not allow_prompt_mismatch:
                raise ValueError(msg)
            mismatch_warn = msg
        for k, v in report_b.runs.items():
            merged_runs[k] = v

    base_key = baseline_model or report_a.provenance.baseline_model
    if base_key not in merged_runs:
        base_key = next(iter(merged_runs))
    base_run = merged_runs[base_key]
    base_tiers_by_item = {
        r.item_id: r.relevance_tier
        for r in base_run.results
        if r.case_kind == "article" and r.error is None
    }

    rows: list[BakeoffModelComparisonRow] = []
    for name, run in merged_runs.items():
        s = run.summary
        if name == base_key:
            agr = TierAgreementMetrics(
                n_shared=len(base_tiers_by_item),
                exact=1.0,
                within_one=1.0,
                weighted_kappa=1.0,
                mean_tier_delta=0.0,
            )
        else:
            cand_tiers_by_item = {
                r.item_id: r.relevance_tier
                for r in run.results
                if r.case_kind == "article" and r.error is None
            }
            shared_ids = sorted(set(base_tiers_by_item) & set(cand_tiers_by_item), key=str)
            agr = compute_tier_agreement(
                [base_tiers_by_item[i] for i in shared_ids],
                [cand_tiers_by_item[i] for i in shared_ids],
            )
        rows.append(
            BakeoffModelComparisonRow(
                model_name=name,
                schema_valid_rate=s.schema_valid_rate,
                digest_id_contract_pass_rate=s.digest_id_contract_pass_rate,
                invented_url_rate=s.invented_url_rate,
                tier_exact_vs_baseline=agr.exact,
                tier_within_one_vs_baseline=agr.within_one,
                tier_kappa_vs_baseline=agr.weighted_kappa,
                mean_tier_delta=agr.mean_tier_delta,
                p50_latency_ms=s.p50_latency_ms,
                p95_latency_ms=s.p95_latency_ms,
                p50_gen_tokens_per_sec=s.p50_gen_tokens_per_sec,
                p50_completion_tokens=s.p50_completion_tokens,
                load_time_ms=s.load_time_ms,
                peak_memory_gib=s.peak_memory_gib,
                peak_memory_source=s.peak_memory_source,
                within_headroom_budget=s.headroom.within_budget,
                headroom_ratio=s.headroom.headroom_ratio,
                hhem_mean_overall=s.hhem.mean_overall_score if s.hhem else None,
                hhem_mean_takeaway=s.hhem.mean_takeaway_score if s.hhem else None,
                hhem_mean_tldr=s.hhem.mean_tldr_score if s.hhem else None,
                hhem_below_threshold_share=s.hhem.below_threshold_item_share if s.hhem else None,
                hhem_below_threshold_claim_share=(
                    s.hhem.below_threshold_claim_share if s.hhem else None
                ),
            )
        )

    return BakeoffComparison(
        baseline_model=base_key,
        self_consistency_kappa=base_run.self_consistency.weighted_kappa
        if base_run.self_consistency
        else None,
        self_consistency_exact=base_run.self_consistency.exact
        if base_run.self_consistency
        else None,
        prompt_mismatch_warning=mismatch_warn,
        rows=rows,
    )


def format_bakeoff_comparison_table(comp: BakeoffComparison) -> str:
    lines: list[str] = []
    if comp.prompt_mismatch_warning:
        lines.append(f"WARNING: {comp.prompt_mismatch_warning}")
    lines.append(
        f"Baseline: {comp.baseline_model} "
        f"(self-consistency exact={comp.self_consistency_exact}, κw={comp.self_consistency_kappa})"
    )
    lines.append(
        "| Model | Valid | Digest ID | Inv URL | Exact / ±1 / κw "
        "| p50/p95 ms | tok/s | Load ms | Peak GiB | Headroom | HHEM takeaways (<0.5 claims) |"
    )
    lines.append(
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
    )
    for r in comp.rows:
        tk_val = r.hhem_mean_takeaway if r.hhem_mean_takeaway is not None else r.hhem_mean_overall
        cl_val = (
            r.hhem_below_threshold_claim_share
            if r.hhem_below_threshold_claim_share is not None
            else (r.hhem_below_threshold_share or 0.0)
        )
        tldr_note = f" [tldr {r.hhem_mean_tldr:.3f}*]" if r.hhem_mean_tldr is not None else ""
        hhem_str = f"{tk_val:.3f} ({cl_val * 100:.1f}%){tldr_note}" if tk_val is not None else "—"
        hr = (
            f"{'OK' if r.within_headroom_budget else 'OVER'} ({r.headroom_ratio:.2f}x)"
            if r.headroom_ratio is not None
            else "—"
        )
        peak_str = f"{r.peak_memory_gib:.2f}" if r.peak_memory_gib is not None else "—"
        load_str = str(r.load_time_ms) if r.load_time_ms is not None else "—"
        lines.append(
            f"| `{r.model_name}` | {r.schema_valid_rate * 100:.1f}% "
            f"| {r.digest_id_contract_pass_rate * 100:.1f}% "
            f"| {r.invented_url_rate * 100:.1f}% "
            f"| {r.tier_exact_vs_baseline} / {r.tier_within_one_vs_baseline} "
            f"/ {r.tier_kappa_vs_baseline} "
            f"| {r.p50_latency_ms} / {r.p95_latency_ms} "
            f"| {r.p50_gen_tokens_per_sec} | {load_str} | {peak_str} | {hr} | {hhem_str} |"
        )
    return "\n".join(lines)


def evaluate_promotion_decision(
    *,
    tier_gib: Literal[16, 32, 96],
    baseline_model: str,
    candidate_model: str,
    bakeoff_report: BakeoffReport,
    ab_report: AbTrialReport | None = None,
    judge_report: JudgeReport | None = None,
    bakeoff_sha256: str | None = None,
    allow_no_noise_floor: bool = False,
    allow_tier_mismatch: bool = False,
    min_decisive_ab_votes: int = DEFAULT_AB_MIN_DECISIVE_VOTES,
    min_decisive_judge_votes: int = DEFAULT_AB_MIN_DECISIVE_VOTES,
) -> DecisionEvaluation:
    """Pure noise-aware §6.4 promotion rule evaluator (FR-EVAL-06, ME-09, ME-10, EV-01, EV-18)."""
    # EV-01: Evidence completeness and exact (baseline, candidate, ctx, tier, SHA) binding
    if not bakeoff_report.completed:
        raise ValueError(
            f"Bake-off report is incomplete (completed=False, "
            f"abort_reason={bakeoff_report.abort_reason!r}); refusing to evaluate decision."
        )
    if baseline_model not in bakeoff_report.runs:
        raise ValueError(f"Baseline model {baseline_model!r} not found in bakeoff report")
    if candidate_model not in bakeoff_report.runs:
        raise ValueError(f"Candidate model {candidate_model!r} not found in bakeoff report")

    base_run = bakeoff_report.runs[baseline_model]
    cand_run = bakeoff_report.runs[candidate_model]
    if not base_run.is_baseline:
        raise ValueError(
            f"Model {baseline_model!r} is not marked is_baseline=True in bake-off report"
        )
    if base_run.noise_floor_pass2_summary is None and not allow_no_noise_floor:
        raise ValueError(
            f"Baseline run {baseline_model!r} lacks 2-pass noise floor "
            "(noise_floor_pass2_summary is None); pass --allow-no-noise-floor to override"
        )

    base_canon = canonical_model_name(base_run.canonical_model_name or base_run.model_name)
    cand_canon = canonical_model_name(cand_run.canonical_model_name or cand_run.model_name)

    if not allow_tier_mismatch:
        measured_budget = bakeoff_report.provenance.gpu_budget_gib
        if measured_budget is None:
            raise ValueError(
                f"Bake-off report provenance is missing gpu_budget_gib; cannot verify "
                f"--tier {tier_gib} GiB (pass --allow-tier-mismatch to override)"
            )
        measured_tier = select_gpu_tier(measured_budget)
        if measured_tier != tier_gib:
            raise ValueError(
                f"Requested --tier {tier_gib} GiB does not match bake-off host GPU budget "
                f"{measured_budget} GiB (tier {measured_tier} GiB)"
            )
        cand_peak = cand_run.summary.peak_memory_gib
        if cand_peak is not None and cand_peak > float(tier_gib):
            raise ValueError(
                f"Candidate {candidate_model!r} measured peak memory "
                f"{cand_run.summary.peak_memory_gib} GiB exceeds requested --tier {tier_gib} GiB"
            )

    if ab_report is not None:
        ab_base_canon = canonical_model_name(ab_report.baseline_model)
        ab_cand_canon = canonical_model_name(ab_report.candidate_model)
        if ab_base_canon != base_canon or ab_cand_canon != cand_canon:
            raise ValueError(
                f"A/B report models ({ab_report.baseline_model!r} vs "
                f"{ab_report.candidate_model!r}) do not match bake-off decision pair "
                f"({baseline_model!r} vs {candidate_model!r})"
            )
        if (
            ab_report.baseline_num_ctx != base_run.num_ctx
            or ab_report.candidate_num_ctx != cand_run.num_ctx
        ):
            raise ValueError(
                f"A/B report num_ctx ({ab_report.baseline_num_ctx}/{ab_report.candidate_num_ctx}) "
                f"does not match bake-off num_ctx ({base_run.num_ctx}/{cand_run.num_ctx})"
            )

    if judge_report is not None:
        if not judge_report.completed:
            raise ValueError(
                f"Judge report is incomplete (completed=False, "
                f"abort_reason={judge_report.abort_reason!r})"
            )
        j_base_canon = canonical_model_name(judge_report.baseline_model)
        j_cand_canon = canonical_model_name(judge_report.candidate_model)
        if j_base_canon != base_canon or j_cand_canon != cand_canon:
            raise ValueError(
                f"Judge report models ({judge_report.baseline_model!r} vs "
                f"{judge_report.candidate_model!r}) do not match bake-off decision pair "
                f"({baseline_model!r} vs {candidate_model!r})"
            )
        if bakeoff_sha256 is not None:
            if not judge_report.bakeoff_report_sha256:
                raise ValueError(
                    "Judge report is missing bakeoff_report_sha256 provenance; "
                    "cannot verify it was generated from this bake-off report"
                )
            if judge_report.bakeoff_report_sha256 != bakeoff_sha256:
                raise ValueError(
                    f"Judge report bakeoff_report_sha256 "
                    f"({judge_report.bakeoff_report_sha256[:12]}) "
                    f"does not match bake-off report SHA-256 ({bakeoff_sha256[:12]})"
                )
        if (
            ab_report is not None
            and (
                judge_report.ab_trial_id is not None or judge_report.agreement_gate.n_ab_shared > 0
            )
            and judge_report.ab_trial_id != ab_report.trial_id
        ):
            raise ValueError(
                f"Judge report ab_trial_id ({judge_report.ab_trial_id}) does not match "
                f"A/B report trial_id ({ab_report.trial_id})"
            )

    b1 = base_run.summary
    b2 = base_run.noise_floor_pass2_summary
    c = cand_run.summary

    checks: list[DecisionGateCheck] = []

    # G1 — Validity (noise-aware across baseline pass 1 & pass 2, ME-09)
    d_valid = abs(b1.schema_valid_rate - b2.schema_valid_rate) if b2 else 0.0
    d_dig = abs(b1.digest_id_contract_pass_rate - b2.digest_id_contract_pass_rate) if b2 else 0.0
    d_url = abs(b1.invented_url_rate - b2.invented_url_rate) if b2 else 0.0
    valid_floor = (
        min(b1.schema_valid_rate, b2.schema_valid_rate) if b2 else b1.schema_valid_rate
    ) - d_valid
    dig_floor = (
        min(b1.digest_id_contract_pass_rate, b2.digest_id_contract_pass_rate)
        if b2
        else b1.digest_id_contract_pass_rate
    ) - d_dig
    url_ceil = (
        max(b1.invented_url_rate, b2.invented_url_rate) if b2 else b1.invented_url_rate
    ) + d_url
    g1_ok = (
        c.schema_valid_rate >= valid_floor - 1e-9
        and c.digest_id_contract_pass_rate >= dig_floor - 1e-9
        and c.invented_url_rate <= url_ceil + 1e-9
    )
    checks.append(
        DecisionGateCheck(
            gate_id="G1",
            name="Validity (noise-aware)",
            passed=g1_ok,
            detail=(
                f"valid={c.schema_valid_rate:.4f} (floor {valid_floor:.4f}, "
                f"Δ_noise={d_valid:.4f}); "
                f"digest_id={c.digest_id_contract_pass_rate:.4f} (floor {dig_floor:.4f}, "
                f"Δ_noise={d_dig:.4f}); "
                f"invented_url={c.invented_url_rate:.4f} (ceil {url_ceil:.4f}, "
                f"Δ_noise={d_url:.4f})"
            ),
        )
    )

    # G2 — Throughput Headroom
    g2_ok = bool(c.headroom.within_budget)
    checks.append(
        DecisionGateCheck(
            gate_id="G2",
            name="Throughput Headroom",
            passed=g2_ok,
            detail=(
                f"est={c.headroom.estimated_daily_enrichment_gpu_minutes} min/day vs "
                f"avail={c.headroom.available_daily_gpu_minutes} min/day "
                f"(ratio={c.headroom.headroom_ratio})"
            ),
        )
    )

    # G3 — Faithfulness (HHEM on takeaway & digest-gist claims only, noise-aware, ME-09, EV-18)
    h1 = b1.hhem
    h2 = b2.hhem if b2 else None
    hc = c.hhem
    if (
        h1 is None
        or hc is None
        or not hc.model_revision
        or h1.mean_takeaway_score is None
        or hc.mean_takeaway_score is None
        or h1.below_threshold_claim_share is None
        or hc.below_threshold_claim_share is None
    ):
        g3_ok: bool | None = False
        g3_detail = (
            "Missing pinned HHEM takeaway/gist faithfulness scores on baseline or candidate."
        )
    else:
        h2_mean = h2.mean_takeaway_score if (h2 and h2.mean_takeaway_score is not None) else None
        h2_below = (
            h2.below_threshold_claim_share
            if (h2 and h2.below_threshold_claim_share is not None)
            else None
        )
        d_mean = max(0.01, abs(h1.mean_takeaway_score - h2_mean)) if h2_mean is not None else 0.01
        d_below = (
            max(0.01, abs(h1.below_threshold_claim_share - h2_below))
            if h2_below is not None
            else 0.01
        )
        mean_floor = (
            min(h1.mean_takeaway_score, h2_mean) if h2_mean is not None else h1.mean_takeaway_score
        ) - d_mean
        below_ceil = (
            max(h1.below_threshold_claim_share, h2_below)
            if h2_below is not None
            else h1.below_threshold_claim_share
        ) + d_below
        g3_ok = (
            hc.mean_takeaway_score >= mean_floor - 1e-9
            and hc.below_threshold_claim_share <= below_ceil + 1e-9
        )
        g3_detail = (
            f"takeaway_mean={hc.mean_takeaway_score:.4f} (floor {mean_floor:.4f}, "
            f"Δ_noise={d_mean:.4f}); "
            f"below_thresh_claims={hc.below_threshold_claim_share:.4f} (ceil {below_ceil:.4f}, "
            f"Δ_noise={d_below:.4f}); rev={hc.model_revision[:12]}"
        )
    checks.append(
        DecisionGateCheck(
            gate_id="G3",
            name="Faithfulness (HHEM takeaways/gists)",
            passed=g3_ok,
            detail=g3_detail,
        )
    )

    # G4 — Preference (E-2 blind A/B or tie + gated E-3 judge on bake-off set, ME-10)
    g4_ok: bool | None
    g4_detail: str
    if ab_report is None:
        g4_ok = None
        g4_detail = "No blind A/B trial report supplied yet."
    else:
        ab_s = ab_report.summary
        if ab_s.decisive_votes >= min_decisive_ab_votes and ab_s.wilson_ci_95.low > 0.50:
            g4_ok = True
            g4_detail = (
                f"Path A (E-2 win): {ab_s.candidate_wins}/{ab_s.decisive_votes} "
                f"({ab_s.win_rate_decisive}), 95% Wilson CI "
                f"[{ab_s.wilson_ci_95.low}, {ab_s.wilson_ci_95.high}]"
            )
        elif ab_s.decisive_votes >= min_decisive_ab_votes and ab_s.wilson_ci_95.high < 0.50:
            g4_ok = False
            g4_detail = (
                f"E-2 prefers baseline: {ab_s.candidate_wins}/{ab_s.decisive_votes} "
                f"({ab_s.win_rate_decisive}), 95% Wilson CI "
                f"[{ab_s.wilson_ci_95.low}, {ab_s.wilson_ci_95.high}]"
            )
        elif ab_s.outcome == "tie":
            if judge_report is None:
                g4_ok = None
                g4_detail = (
                    f"E-2 is a tie ({ab_s.total_votes} votes, "
                    f"CI [{ab_s.wilson_ci_95.low}, {ab_s.wilson_ci_95.high}]) "
                    "and no judge report was supplied."
                )
            elif not judge_report.agreement_gate.agreement_gate_passed:
                g4_ok = False
                g4_detail = "E-2 is a tie and judge agreement gate FAILED: " + "; ".join(
                    judge_report.agreement_gate.gate_failure_reasons
                )
            else:
                js = judge_report.bakeoff_set_summary
                if js.decisive_votes >= min_decisive_judge_votes and js.wilson_ci_95.low > 0.50:
                    g4_ok = True
                    g4_detail = (
                        "Path B (E-2 tie + gated E-3 win on bake-off set): "
                        f"{js.candidate_wins}/{js.decisive_votes}, "
                        f"CI [{js.wilson_ci_95.low}, {js.wilson_ci_95.high}]"
                    )
                else:
                    g4_ok = False
                    g4_detail = (
                        "E-2 is a tie and gated E-3 judge did not clear 50% on bake-off set: "
                        f"{js.candidate_wins}/{js.decisive_votes}, "
                        f"CI [{js.wilson_ci_95.low}, {js.wilson_ci_95.high}]"
                    )
        else:
            g4_ok = None
            g4_detail = (
                f"E-2 insufficient data: total={ab_s.total_votes}, decisive={ab_s.decisive_votes} "
                f"(need >= {min_decisive_ab_votes} decisive or >= {DEFAULT_AB_TARGET_VOTES} total)"
            )
    checks.append(
        DecisionGateCheck(
            gate_id="G4", name="Preference (E-2 / gated E-3)", passed=g4_ok, detail=g4_detail
        )
    )

    # Verdict (§6.4):
    # - Any explicitly failed gate (passed is False) => keep_baseline
    # - All four gates explicitly passed (True) => promote
    # - Otherwise (no failures, at least one gate pending/None) => inconclusive
    failed_ids = [ck.gate_id for ck in checks if ck.passed is False]
    pending_ids = [ck.gate_id for ck in checks if ck.passed is None]
    if not failed_ids and not pending_ids:
        verdict: Literal["promote", "keep_baseline", "inconclusive"] = "promote"
        reason = f"All §6.4 gates (G1–G4) passed for {candidate_model} on {tier_gib} GiB tier."
    elif failed_ids:
        verdict = "keep_baseline"
        reason = f"Keep baseline {baseline_model}; failed gate(s): {', '.join(failed_ids)}."
    else:
        verdict = "inconclusive"
        reason = f"Objective gates passed; verdict inconclusive pending {', '.join(pending_ids)}."

    return DecisionEvaluation(
        tier_gib=tier_gib,
        baseline_model=baseline_model,
        candidate_model=candidate_model,
        verdict=verdict,
        checks=checks,
        summary_reason=reason,
    )


def render_decision_record_markdown(
    *,
    decision: DecisionEvaluation,
    recorded_date: str,
    bakeoff_report: BakeoffReport,
    bakeoff_path: str,
    bakeoff_sha256: str,
    ab_report: AbTrialReport | None = None,
    ab_path: str | None = None,
    ab_sha256: str | None = None,
    judge_report: JudgeReport | None = None,
    judge_path: str | None = None,
    judge_sha256: str | None = None,
) -> str:
    """Render sanitized Markdown decision record for docs/evaluations/ (FR-EVAL-06, ME-11)."""
    base_run = bakeoff_report.runs[decision.baseline_model]
    cand_run = bakeoff_report.runs[decision.candidate_model]
    lines: list[str] = [
        f"# Model Evaluation Decision Record — {decision.tier_gib} GiB Tier ({recorded_date})",
        "",
        f"- **Date**: {recorded_date}",
        f"- **GPU Tier**: `{decision.tier_gib} GiB`",
        f"- **Baseline**: `{decision.baseline_model}` @ `num_ctx={base_run.num_ctx}`",
        f"- **Candidate**: `{decision.candidate_model}` @ `num_ctx={cand_run.num_ctx}`",
        f"- **Verdict**: **`{decision.verdict}`** — {decision.summary_reason}",
        "",
        "## 1. Decision Gates (§6.4)",
        "",
        "| Gate | Check | Result | Evidence |",
        "| :---: | :--- | :---: | :--- |",
    ]
    for ck in decision.checks:
        res_str = "PASS" if ck.passed is True else ("FAIL" if ck.passed is False else "PENDING")
        lines.append(f"| `{ck.gate_id}` | {ck.name} | **{res_str}** | {ck.detail} |")

    sc = base_run.self_consistency
    avb = cand_run.agreement_vs_baseline
    lines.extend(
        [
            "",
            "## 2. Objective Bake-Off & Noise Floor (E-1)",
            "",
            (
                "- **Baseline self-consistency (pass 1 vs. pass 2)**: "
                f"exact={sc.exact if sc else 'n/a'}, "
                f"±1={sc.within_one if sc else 'n/a'}, "
                f"κw={sc.weighted_kappa if sc else 'n/a'}"
            ),
            (
                "- **Candidate vs. baseline pass 1**: "
                f"exact={avb.exact if avb else 'n/a'}, "
                f"±1={avb.within_one if avb else 'n/a'}, "
                f"κw={avb.weighted_kappa if avb else 'n/a'}"
            ),
            "",
            format_bakeoff_comparison_table(
                compare_bakeoff_reports(bakeoff_report, baseline_model=decision.baseline_model)
            ),
            "",
            (
                "*HHEM faithfulness note (`EV-18`): Gate `G3` evaluates takeaway and digest-gist "
                "claims only. Article TL;DR HHEM scores (`[tldr ...]`) are informational and "
                "unreliable when the source spans more than one 320-word chunk.*"
            ),
        ]
    )

    lines.extend(["", "## 3. Blind A/B Summary (E-2)"])
    if ab_report is None:
        lines.append("\nNo blind A/B trial report included yet.")
    else:
        s_all = ab_report.summary
        s_unr = ab_report.unread_only_summary
        lines.extend(
            [
                "",
                (
                    f"- **Trial**: `{ab_report.trial_name}` (`{ab_report.trial_id}`, "
                    f"status=`{ab_report.status}`, stale_pairs=`{ab_report.stale_pairs_count}`)"
                ),
                (
                    f"- **All votes**: {s_all.total_votes} total "
                    f"({s_all.candidate_wins} candidate, {s_all.baseline_wins} baseline, "
                    f"{s_all.ties} tie, {s_all.both_bad} both bad) — "
                    f"decisive win rate={s_all.win_rate_decisive}, "
                    f"95% Wilson CI=[{s_all.wilson_ci_95.low}, {s_all.wilson_ci_95.high}], "
                    f"p={s_all.binomial_p_value}, outcome=`{s_all.outcome}`"
                ),
                (
                    f"- **Unread-only votes (`ME-11`)**: {s_unr.total_votes} total "
                    f"({s_unr.candidate_wins} candidate, {s_unr.baseline_wins} baseline, "
                    f"{s_unr.ties} tie, {s_unr.both_bad} both bad) — "
                    f"decisive win rate={s_unr.win_rate_decisive}, "
                    f"95% Wilson CI=[{s_unr.wilson_ci_95.low}, {s_unr.wilson_ci_95.high}]"
                ),
                (
                    "- **Blindness note (`ME-11`)**: Because the baseline panel is the item's "
                    "current enrichment, items already read in the normal reader view may be "
                    "recognizable; unread-only results are reported separately above."
                ),
            ]
        )

    lines.extend(["", "## 4. Pairwise Judge & Agreement Gate (E-3)"])
    if judge_report is None:
        lines.append("\nNo pairwise judge report included.")
    else:
        ag = judge_report.agreement_gate
        js = judge_report.bakeoff_set_summary
        lines.extend(
            [
                "",
                (
                    f"- **Judge**: `{judge_report.judge_model}` @ "
                    f"`num_ctx={judge_report.judge_num_ctx}`, rubric "
                    f"`{judge_report.rubric_version}` (`{judge_report.rubric_sha256[:12]}`)"
                ),
                (
                    f"- **Agreement gate**: `{'PASSED' if ag.agreement_gate_passed else 'FAILED'}`"
                    f" — HHEM κ={ag.kappa_vs_hhem} (n={ag.n_hhem_shared}), "
                    f"A/B κ={ag.kappa_vs_ab} (n={ag.n_ab_shared}), "
                    f"threshold={ag.kappa_threshold}, min_overlap={ag.min_overlap}"
                ),
                (
                    f"- **Bake-off set verdict**: {js.candidate_wins} candidate / "
                    f"{js.baseline_wins} baseline / {js.consistent_ties} tie / "
                    f"{js.inconsistent_ties} inconsistent_tie "
                    f"(consistency={js.overall_consistency_rate}, "
                    f"95% Wilson CI=[{js.wilson_ci_95.low}, {js.wilson_ci_95.high}])"
                ),
            ]
        )

    hhem_note = (
        f"HHEM={cand_run.summary.hhem.model_id}@{cand_run.summary.hhem.model_revision[:12]}"
        if cand_run.summary.hhem
        else "HHEM=none"
    )
    lines.extend(
        [
            "",
            "## 5. Report Provenance (Sanitized)",
            "",
            "| Artefact | Schema | SHA-256 | Notes |",
            "| :--- | :--- | :--- | :--- |",
            (
                f"| `{bakeoff_path}` | `{bakeoff_report.schema_version}` | `{bakeoff_sha256}` | "
                f"{hhem_note} |"
            ),
        ]
    )
    if bakeoff_report.provenance.dataset_sha256:
        lines.append(
            f"| `BakeoffDataset` | `{bakeoff_report.schema_version}` | "
            f"`{bakeoff_report.provenance.dataset_sha256}` | "
            f"frozen dataset (`calibration={bakeoff_report.provenance.calibration_mode}`, "
            f"gpu_budget_gib={bakeoff_report.provenance.gpu_budget_gib}) |"
        )
    if ab_report is not None and ab_path and ab_sha256:
        lines.append(
            f"| `{ab_path}` | `{ab_report.schema_version}` | `{ab_sha256}` | "
            f"trial `{ab_report.trial_id}` |"
        )
    if judge_report is not None and judge_path and judge_sha256:
        lines.append(
            f"| `{judge_path}` | `{judge_report.schema_version}` | `{judge_sha256}` | "
            f"rubric `{judge_report.rubric_version}` ({judge_report.rubric_sha256[:12]}) |"
        )
    lines.append("")
    return "\n".join(lines)
