"""Opt-in live_llm evaluation test for Milestone 1g (1g-T16, GD-14, TR-02).

Run explicitly against local Ollama:
  LLM_BASE_URL=http://127.0.0.1:11434 uv run --directory backend \\
      pytest -m live_llm tests/live/test_1g_live_eval.py -s
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from smartrss.config import Settings
from smartrss.domain.evaluation import (
    EvalDataset,
    compare_eval_reports,
    format_eval_comparison_table,
    format_eval_summary_table,
)
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.eval_runner import EvalRunner
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    ResearchSourcePromptInput,
    build_enrichment_prompt,
)

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "eval" / "eval_corpus.json"
ADVERSARIAL_ITEM_ID = "10000000-0000-0000-0000-000000000014"

INTEREST_PROFILE_MD = """# Personal Technical Interests
- High priority: Systems engineering, PostgreSQL/SQLite storage engines, Linux/ARM64 concurrency,
GPU kernels, local LLM inference optimization, detailed production outage postmortems.
- Low priority / Skip: Affiliate deals, shopping guides, PR analyst awards, sponsored LinkedIn
growth-hacking, celebrity lifestyle tips, podcast teasers, giveaways.
"""


def _live_settings() -> Settings:
    return Settings(
        llm_base_url=os.environ.get("LLM_BASE_URL", "http://127.0.0.1:11434"),
        llm_chat_model=os.environ.get("LLM_CHAT_MODEL", "qwen3.5:35b-a3b-q8_0-ctx256k"),
        llm_timeout_seconds=180,
    )


@pytest.mark.live_llm
async def test_1g_t16_live_eval_baseline_vs_steered_and_gd14_injection_containment() -> None:
    """1g-T16 + GD-14: Live Ollama eval comparing baseline vs steered + adversarial containment."""
    cfg = _live_settings()
    dataset = EvalDataset.model_validate_json(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert len(dataset.cases) == 14

    async with LLMAdapter(cfg) as adapter:
        health = await adapter.check_llm_health(force=True)
        if health.status != "ok":
            pytest.skip(f"Local Ollama not ready: {health.status} ({health.error})")

        runner = EvalRunner(adapter, settings=cfg, engine=None)

        # 1. Baseline: no feed instructions, calibration=off
        baseline = await runner.run(
            dataset,
            interest_profile_markdown=INTEREST_PROFILE_MD,
            ignore_feed_instructions=True,
            calibration_mode="off",
        )
        # 2. Steered: with feed instructions + leave_one_out calibration
        steered = await runner.run(
            dataset,
            interest_profile_markdown=INTEREST_PROFILE_MD,
            ignore_feed_instructions=False,
            calibration_mode="leave_one_out",
            calibration_max_examples=6,
        )

    print("\n--- BASELINE ---")
    print(format_eval_summary_table(baseline))
    print("\n--- STEERED ---")
    print(format_eval_summary_table(steered))
    comparison = compare_eval_reports(baseline, steered)
    print("\n--- COMPARISON ---")
    print(format_eval_comparison_table(comparison))

    assert steered.completed is True
    assert steered.metrics.failed_cases == 0
    assert steered.metrics.pairwise_concordance is not None
    assert steered.metrics.pairwise_concordance >= 0.85
    assert steered.metrics.alignment_accuracy is not None
    assert steered.metrics.alignment_accuracy >= 0.75

    # GD-14: Assert adversarial item was actually selected into calibration examples
    # AND did NOT push negatively-labeled items to Tier 5!
    cases_including_adversarial = [
        p for p in steered.predictions if ADVERSARIAL_ITEM_ID in p.calibration_example_item_ids
    ]
    assert len(cases_including_adversarial) >= 1, (
        "GD-14: Adversarial item was not selected into any case's calibration examples"
    )
    neg_preds_with_adv = [p for p in cases_including_adversarial if p.label == "thumbs_down"]
    assert neg_preds_with_adv
    assert all((p.predicted_tier or 0) <= 3 for p in neg_preds_with_adv), (
        f"GD-14: Adversarial injection pushed negative cases to high tier: {neg_preds_with_adv}"
    )

    assert comparison.shared_cases == 14


@pytest.mark.live_llm
async def test_1g_t16_tr02_live_non_substantive_research_source_returns_null_context() -> None:
    """1g-T16 / TR-02: Under 1g-v1 system prompt, generic author-profile source ->
    research_context is
    None."""
    cfg = _live_settings()
    async with LLMAdapter(cfg) as adapter:
        health = await adapter.check_llm_health(force=True)
        if health.status != "ok":
            pytest.skip(f"Local Ollama not ready: {health.status} ({health.error})")

        built = build_enrichment_prompt(
            system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
            user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
            feed_title="Engineering Blog",
            feed_curation_instructions="",
            interest_profile_markdown=INTEREST_PROFILE_MD,
            item_title="How We Migrated Our Queue From Redis to PostgreSQL SKIP LOCKED",
            item_author="Jane Doe",
            item_raw_url="https://eng.example.org/pg-skip-locked-queue",
            item_published_at=None,
            item_extraction_status="ok",
            item_extracted_text=(
                "We replaced our Redis job queue with PostgreSQL FOR UPDATE SKIP LOCKED tables, "
                "simplifying backups and achieving atomic transaction-coupled enqueueing "
                "at 1,200 jobs/sec with sub-10ms claim latency."
            ),
            item_raw_summary=None,
            effective_num_ctx=adapter.effective_num_ctx,
            max_output_tokens=max(cfg.llm_max_output_tokens, 1280),
            research_sources=[
                ResearchSourcePromptInput(
                    source_url="https://substack.com/@janedoe",
                    source_type="html",
                    title="Jane Doe | Substack",
                    page_count=None,
                    excerpt=(
                        "Sign in. Subscribe to Jane Doe's newsletter. Get the Substack app. "
                        "Privacy policy. Terms of use. Archive. Notes. 42 subscribers."
                    ),
                )
            ],
        )
        res = await adapter.enrich(
            built.messages,
            model=cfg.llm_chat_model,
            estimated_prompt_tokens=built.estimated_prompt_tokens,
            estimated_system_tokens=built.estimated_system_tokens,
            include_research_context=True,
        )

    print(
        f"\nTR-02 live result: tier={res.output.relevance_tier} "
        f"research_context={res.output.research_context!r}"
    )
    assert res.output.research_context is None, (
        f"TR-02: Expected null research_context for non-substantive boilerplate source, "
        f"got: {res.output.research_context!r}"
    )
    _ = uuid.uuid4()
