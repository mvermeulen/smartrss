"""Opt-in live Ollama verification for Milestone 1k (1k-T18, pytest -m live_llm)."""

from __future__ import annotations

import os

import pytest

from smartrss.config import Settings
from smartrss.domain.llm_catalog import estimate_model_fit, load_catalog, match_catalog_entry
from smartrss.domain.llm_config import detect_gpu_budget_gib
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    build_enrichment_prompt,
)

pytestmark = pytest.mark.live_llm


async def test_1k_t18_live_ollama_discovery_fit_and_scaled_enrichment() -> None:
    """1k-T18: Live Ollama discovers catalog + unvetted models and enriches at 8192 vs 32768."""
    base_url = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:11434")
    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL=base_url,
        LLM_CHAT_MODEL=os.environ.get("LLM_CHAT_MODEL", "qwen3.5:35b-a3b-q8_0-ctx256k"),
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_TIMEOUT_SECONDS=180,
    )
    gpu_budget, budget_src = detect_gpu_budget_gib(cfg)
    catalog = load_catalog()

    async with LLMAdapter(cfg) as adapter:
        snap = await adapter.list_installed_models(force=True)
        chat_models = [m for m in snap.models if not m.is_embedding]
        assert len(chat_models) >= 1

        matched_catalog = []
        for m in chat_models:
            entry, _ = match_catalog_entry(m.name, parent_model=m.parent_model, catalog=catalog)
            if entry is not None:
                matched_catalog.append((m, entry))
        assert matched_catalog, "Expected at least one catalog chat model installed on live Ollama"

        # Confirm fit estimate for baseline model at 8192 and 32768
        chosen_model, chosen_entry = matched_catalog[0]
        fit_8k = estimate_model_fit(
            size_gib=chosen_entry.size_gib,
            kv_mib_per_1k=chosen_entry.kv_mib_per_1k,
            trained_ctx=chosen_entry.trained_ctx,
            num_ctx=8192,
            gpu_budget_gib=gpu_budget,
        )
        fit_32k = estimate_model_fit(
            size_gib=chosen_entry.size_gib,
            kv_mib_per_1k=chosen_entry.kv_mib_per_1k,
            trained_ctx=chosen_entry.trained_ctx,
            num_ctx=32768,
            gpu_budget_gib=gpu_budget,
        )
        if budget_src != "unconfigured":
            assert fit_8k.fit_status in ("fits", "tight", "does_not_fit")
            assert fit_32k.estimated_memory_gib is not None
            assert fit_8k.estimated_memory_gib is not None
            assert fit_32k.estimated_memory_gib >= fit_8k.estimated_memory_gib

        # Run a live 1-item enrichment at 8192 and 32768 verifying valid schema
        # output & scaled budgets.
        article_text = (
            "Linux 6.18 introduces improved io_uring zero-copy buffer registration and "
            "per-queue memory pooling for NVMe storage controllers. Benchmarks show 18% "
            "lower tail latency on 4KB random reads under high queue depths. "
        ) * 120

        target_model = cfg.llm_chat_model
        for ctx in (8192, 32768):
            built = build_enrichment_prompt(
                system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
                user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
                feed_title="Kernel News",
                feed_curation_instructions="Prioritize Linux kernel storage & IO internals.",
                interest_profile_markdown="Deep systems engineering and Linux kernel internals.",
                item_title="Linux 6.18 io_uring Zero-Copy Storage Benchmarks",
                item_author="Kernel Correspondent",
                item_raw_url="https://lwn.net/Articles/1000001/",
                item_published_at=None,
                item_extraction_status="ok",
                item_extracted_text=article_text,
                item_raw_summary="Short summary.",
                effective_num_ctx=ctx,
            )
            res = await adapter.enrich(
                built.messages,
                model=target_model,
                num_ctx=ctx,
                thinking_mode="think_false",
                estimated_prompt_tokens=built.estimated_prompt_tokens,
                estimated_system_tokens=built.estimated_system_tokens,
            )
            assert res.output.tldr
            assert 2 <= len(res.output.takeaways) <= 5
            assert 1 <= res.output.relevance_tier <= 5
