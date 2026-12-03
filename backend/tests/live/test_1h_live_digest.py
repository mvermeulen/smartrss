"""Opt-in live local Ollama tests for Milestone 1h (1h-T17, pytest -m live_llm).

Verifies on real local Ollama (`nomic-embed-text:latest` + `qwen3.5:35b-a3b-q8_0-ctx256k`):
1. 40-pair coverage calibration corpus (`coverage_calibration_corpus.json`) achieves
   precision >= 0.85 at the resolved per-model threshold (`0.88` for `nomic-embed-text:latest`).
2. Batched per-entry digest scoring produces 100% 1-to-1 ID bijection and valid tiers/gists.
3. Per-entry podcast Dig Deeper synthesis rewrites `grounded_gist` grounded in the fetched article.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from smartrss.config import Settings
from smartrss.domain.clustering import build_embedding_input, cosine_similarity
from smartrss.domain.digest import resolve_digest_coverage_threshold
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.prompts import (
    DigestEntryPromptInput,
    ResearchSourcePromptInput,
    build_digest_entries_prompt,
    build_digest_entry_research_prompt,
)

CORPUS_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "digest" / "coverage_calibration_corpus.json"
)


@pytest.mark.live_llm
async def test_1h_t17_live_ollama_coverage_calibration_and_digest_llm() -> None:
    """1h-T17: 40-pair coverage precision >= 0.85, 100% ID bijection & podcast grounded gist."""
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    pairs: list[dict[str, Any]] = corpus["pairs"]
    assert len(pairs) == 40

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        LLM_EMBED_MODEL="nomic-embed-text:latest",
    )
    async with LLMAdapter(cfg) as adapter:
        eh = await adapter.check_embed_health(force=True)
        if eh.status != "ok":
            pytest.skip(f"Local Ollama embedding model unavailable: {eh.status} ({eh.error})")

        threshold = resolve_digest_coverage_threshold(cfg.llm_embed_model)
        entry_texts = [
            build_embedding_input(p["entry_headline"], p["entry_text"], None, cfg.llm_embed_model)[
                0
            ]
            for p in pairs
        ]
        article_texts = [
            build_embedding_input(p["article_title"], p["article_text"], None, cfg.llm_embed_model)[
                0
            ]
            for p in pairs
        ]

        res_e = await adapter.embed(entry_texts)
        res_a = await adapter.embed(article_texts)

        tp = fp = fn = tn = 0
        pos_sims: list[float] = []
        neg_sims: list[float] = []
        for pair, ve, va in zip(pairs, res_e.vectors, res_a.vectors, strict=True):
            sim = cosine_similarity(ve, va)
            is_pos = bool(pair["label"])
            predicted = sim >= threshold
            if is_pos:
                pos_sims.append(sim)
                if predicted:
                    tp += 1
                else:
                    fn += 1
            else:
                neg_sims.append(sim)
                if predicted:
                    fp += 1
                else:
                    tn += 1

        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        print(
            f"\n[1h-T17] coverage corpus (n=40, thr={threshold:.2f}): "
            f"TP={tp} FP={fp} FN={fn} TN={tn} precision={precision:.3f} recall={recall:.3f} "
            f"pos_range=[{min(pos_sims):.3f},{max(pos_sims):.3f}] "
            f"neg_max={max(neg_sims):.3f}"
        )
        assert precision >= 0.85, f"Coverage precision {precision:.3f} < 0.85 (FP={fp}, TP={tp})"
        assert tp >= 10, f"Expected meaningful recall on 16 positives, got TP={tp}"

        # Chat model checks: batched digest scoring bijection + podcast grounded gist rewrite
        ch = await adapter.check_llm_health(force=True)
        if ch.status != "ok":
            pytest.skip(f"Local Ollama chat model unavailable: {ch.status} ({ch.error})")

        drafts = [
            DigestEntryPromptInput(
                batch_id="E0",
                section="Systems",
                headline="PostgreSQL 18 Async I/O Workers Cut Sequential Scan Latency",
                source_excerpt=(
                    "PostgreSQL 18 introduces asynchronous I/O workers via io_uring, "
                    "speeding up large cold scans by 2.4x."
                ),
                domains=("postgresql.org",),
            ),
            DigestEntryPromptInput(
                batch_id="E1",
                section="AI",
                headline="KV-Cache Ring Compression for 128K Local Inference",
                source_excerpt=(
                    "New 4-bit KV-cache quantization cuts VRAM usage 60% with negligible "
                    "perplexity drop on 35B MoE models."
                ),
                domains=("arxiv.org",),
            ),
            DigestEntryPromptInput(
                batch_id="E2",
                section="Business",
                headline="Celebrity Coffee Brand Launches Seasonal Mug Collection",
                source_excerpt="Limited-edition ceramic mugs go on sale Friday at retail popups.",
                domains=("lifestyle.example.com",),
            ),
        ]
        built = build_digest_entries_prompt(
            entries=drafts,
            digest_title="Weekly Engineering Roundup #42",
            feed_title="Systems Digest",
            feed_curation_instructions=(
                "Boost database and local LLM engineering; skip lifestyle news."
            ),
            interest_profile_markdown=(
                "## High\n- Databases, Linux kernel, local LLMs\n"
                "## Low\n- Lifestyle & consumer promos"
            ),
            content_kind="digest",
        )
        batch_res = await adapter.score_digest_entries(
            built.messages,
            expected_ids=built.expected_ids,
            estimated_prompt_tokens=built.estimated_prompt_tokens,
        )
        returned_ids = [e.id for e in batch_res.output.entries]
        assert set(returned_ids) == {"E0", "E1", "E2"}
        by_id = {e.id: e for e in batch_res.output.entries}
        print(
            f"[1h-T17] digest batch scoring ({batch_res.metrics.total_latency_ms}ms): "
            f"E0=T{by_id['E0'].tier}, E1=T{by_id['E1'].tier}, E2=T{by_id['E2'].tier}"
        )
        assert by_id["E0"].tier >= 3
        assert by_id["E1"].tier >= 3
        assert by_id["E2"].tier <= 2

        # Podcast per-entry Dig Deeper grounded_gist rewrite
        pod_prompt = build_digest_entry_research_prompt(
            content_kind="podcast",
            feed_title="Systems Podcast",
            feed_curation_instructions="",
            interest_profile_markdown="## High\n- Storage engines and databases",
            entry_section="Show Notes",
            entry_headline="SQLite WAL2 Mode",
            entry_gist="Hosts briefly mention SQLite WAL2 mode.",
            entry_source_excerpt="00:14:20 Hosts mention SQLite WAL2.",
            entry_timestamp="00:14:20",
            research_sources=[
                ResearchSourcePromptInput(
                    source_type="html",
                    source_url="https://sqlite.org/wal2",
                    title="SQLite WAL2 Design",
                    excerpt=(
                        "WAL2 uses two alternating write-ahead log files so checkpointing can "
                        "truncate an inactive WAL without blocking concurrent readers, preventing "
                        "unbounded WAL file growth under continuous write load."
                    ),
                    page_count=None,
                )
            ],
        )
        pod_res = await adapter.synthesize_digest_entry_research(
            pod_prompt.messages,
            require_grounded_gist=True,
            estimated_prompt_tokens=pod_prompt.estimated_prompt_tokens,
        )
        print(
            f"[1h-T17] podcast grounded_gist ({pod_res.metrics.total_latency_ms}ms): "
            f"{pod_res.output.grounded_gist!r}"
        )
        assert pod_res.output.grounded_gist is not None
        assert len(pod_res.output.grounded_gist.strip()) >= 15
        assert len(pod_res.output.research_context.strip()) >= 15
