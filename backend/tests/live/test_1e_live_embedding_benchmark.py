"""Opt-in live Ollama embedding & borderline clustering benchmark (1e-T16, pytest -m live_llm)."""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path
from typing import Any

import pytest

from smartrss.config import Settings
from smartrss.domain.clustering import (
    build_embedding_input,
    cosine_similarity,
    resolve_model_thresholds,
)
from smartrss.llm.adapter import LLMAdapter

CALIB_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "clustering" / "calibration_pairs.json"
)


@pytest.mark.live_llm
async def test_1e_t16_live_ollama_embedding_calibration_and_borderline_confirm() -> None:
    """1e-T16: Benchmark nomic-embed-text:latest & borderline confirm_same_story on local Ollama."""
    corpus = json.loads(CALIB_PATH.read_text(encoding="utf-8"))
    pairs: list[dict[str, Any]] = corpus["pairs"]
    assert len(pairs) == 60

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

        # Warm up once
        await adapter.embed(["clustering: warmup headline"])

        # Measure single-item latency (n=10)
        latencies_ms: list[float] = []
        for idx in range(10):
            pair = pairs[idx]
            txt, _, _ = build_embedding_input(
                pair["article_a"]["title"], pair["article_a"]["body"], None, cfg.llm_embed_model
            )
            t0 = time.monotonic()
            res = await adapter.embed([txt])
            latencies_ms.append((time.monotonic() - t0) * 1000.0)
            assert res.dimensions == 768

        median_ms = statistics.median(latencies_ms)
        assert median_ms < 50.0, f"Expected nomic-embed-text p50 < 50ms, got {median_ms:.1f}ms"

        # Evaluate 60 calibration pairs against calibrated thresholds (0.81, 0.88)
        thresholds = resolve_model_thresholds(cfg.llm_embed_model)
        texts_a = [
            build_embedding_input(
                p["article_a"]["title"], p["article_a"]["body"], None, cfg.llm_embed_model
            )[0]
            for p in pairs
        ]
        texts_b = [
            build_embedding_input(
                p["article_b"]["title"], p["article_b"]["body"], None, cfg.llm_embed_model
            )[0]
            for p in pairs
        ]
        res_a = await adapter.embed(texts_a)
        res_b = await adapter.embed(texts_b)

        same_sims: list[float] = []
        neg_sims: list[float] = []
        for p, va, vb in zip(pairs, res_a.vectors, res_b.vectors, strict=True):
            sim = cosine_similarity(va, vb)
            if p["label"] == "same_story":
                same_sims.append(sim)
            else:
                neg_sims.append(sim)

        print(
            f"\n[1e-T16] nomic-embed-text:latest p50={median_ms:.1f}ms, "
            f"same_min={min(same_sims):.4f}, neg_max={max(neg_sims):.4f}, "
            f"thresholds=({thresholds.borderline_threshold}, {thresholds.auto_merge_threshold})"
        )
        assert min(same_sims) >= thresholds.borderline_threshold
        assert max(neg_sims) < thresholds.auto_merge_threshold

        # Verify borderline confirm_same_story on 1 pos + 1 neg pair if chat model available
        ch = await adapter.check_llm_health(force=True)
        if ch.status == "ok":
            pos_pair = pairs[0]
            neg_pair = next(p for p in pairs if p["label"] == "same_topic_diff")
            c_pos = await adapter.confirm_same_story(
                title_a=pos_pair["article_a"]["title"],
                excerpt_a=pos_pair["article_a"]["body"],
                title_b=pos_pair["article_b"]["title"],
                excerpt_b=pos_pair["article_b"]["body"],
            )
            c_neg = await adapter.confirm_same_story(
                title_a=neg_pair["article_a"]["title"],
                excerpt_a=neg_pair["article_a"]["body"],
                title_b=neg_pair["article_b"]["title"],
                excerpt_b=neg_pair["article_b"]["body"],
            )
            print(
                f"[1e-T16] borderline confirm: pos={c_pos.same_story} ({c_pos.latency_ms}ms), "
                f"neg={c_neg.same_story} ({c_neg.latency_ms}ms)"
            )
            assert c_pos.same_story is True
            assert c_neg.same_story is False
