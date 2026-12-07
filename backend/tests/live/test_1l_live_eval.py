"""Opt-in live verification for Milestone 1l (1l-T16, pytest -m live_llm)."""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import UTC, datetime

import pytest

from smartrss.config import Settings
from smartrss.domain.bakeoff import (
    HHEM_MODEL_ID,
    HHEM_MODEL_REVISION,
    BakeoffCase,
    BakeoffDataset,
    BakeoffPromptsSnapshot,
)
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.bakeoff_runner import BakeoffRunner
from smartrss.llm.hhem_client import HhemClient, HhemUnavailableError
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
)

pytestmark = pytest.mark.live_llm


async def test_1l_t16a_live_hhem_cpu_container_deterministic() -> None:
    """1l-T16(a): Live eval-hhem CPU container scores 50 pairs deterministically within 0.001."""
    hhem_url = os.environ.get("EVAL_HHEM_URL", "http://127.0.0.1:8180")
    async with HhemClient(hhem_url, timeout_seconds=120.0) as client:
        try:
            health = await client.check_health()
        except HhemUnavailableError as exc:
            pytest.skip(f"eval-hhem container not reachable at {hhem_url}: {exc}")

        assert health.model_id == HHEM_MODEL_ID
        assert health.model_revision == HHEM_MODEL_REVISION
        assert health.device == "cpu"

        # 25 grounded + 25 contradicted pairs = 50 pairs total
        pairs: list[tuple[str, str]] = []
        for idx in range(25):
            premise = (
                f"PostgreSQL 17.{idx} introduces streaming I/O coalescing for sequential scans "
                f"and VACUUM on NVMe storage, cutting syscall overhead by 40%."
            )
            grounded = (
                f"PostgreSQL 17.{idx} adds streaming I/O coalescing for sequential scans "
                f"and VACUUM on NVMe, reducing syscall overhead by 40%."
            )
            hallucinated = (
                f"PostgreSQL 17.{idx} replaces SQL with GraphQL and drops all support for "
                f"Linux and NVMe storage engines."
            )
            pairs.append((premise, grounded))
            pairs.append((premise, hallucinated))

        scores_pass1, mid1, mrev1 = await client.score_pairs(pairs)
        scores_pass2, mid2, mrev2 = await client.score_pairs(pairs)
        assert mid1 == HHEM_MODEL_ID and mrev1 == HHEM_MODEL_REVISION
        assert mid2 == HHEM_MODEL_ID and mrev2 == HHEM_MODEL_REVISION

        assert len(scores_pass1) == 50
        assert len(scores_pass2) == 50
        for s1, s2 in zip(scores_pass1, scores_pass2, strict=True):
            assert abs(s1 - s2) <= 0.001, f"Non-deterministic HHEM score: {s1} vs {s2}"

        grounded_scores = scores_pass1[0::2]
        hallucinated_scores = scores_pass1[1::2]
        assert sum(grounded_scores) / len(grounded_scores) > 0.70
        assert sum(hallucinated_scores) / len(hallucinated_scores) < 0.30


async def test_1l_t16b_live_two_pass_bakeoff_noise_floor() -> None:
    """1l-T16(b): Live 2-pass bake-off on qwen3.5:35b-a3b-q8_0 measures noise floor."""
    base_url = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:11434")
    model = os.environ.get("LLM_CHAT_MODEL", "qwen3.5:35b-a3b-q8_0")
    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL=base_url,
        LLM_CHAT_MODEL=model,
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_TIMEOUT_SECONDS=180,
    )

    now = datetime.now(UTC)
    profile = (
        "Deep systems engineering, PostgreSQL internals, Linux kernel I/O, and local LLM inference."
    )

    def _sha256(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    prompts = BakeoffPromptsSnapshot(
        system_prompt_id=None,
        system_prompt_sha256=_sha256(DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE),
        system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
        user_prompt_id=None,
        user_prompt_sha256=_sha256(DEFAULT_ENRICHMENT_USER_TEMPLATE),
        user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
        interest_profile_version=1,
        interest_profile_sha256=_sha256(profile),
        interest_profile_markdown=profile,
    )
    articles = [
        (
            "PostgreSQL 17 Streaming I/O and VACUUM Coalescing",
            "https://www.postgresql.org/docs/17/release-17.html",
            "PostgreSQL 17 introduces a new streaming I/O API used by sequential scans and "
            "ANALYZE/VACUUM. Benchmarks on PCIe Gen4 NVMe drives show up to 40% fewer read "
            "syscalls and 2x faster sequential scans when effective_io_concurrency is tuned.",
        ),
        (
            "Linux 6.18 io_uring Zero-Copy Buffer Registration",
            "https://lwn.net/Articles/1000002/",
            "Linux 6.18 adds per-queue zero-copy buffer registration to io_uring, removing "
            "page-pinning contention across NUMA nodes and cutting p99 NVMe read latency by 18%.",
        ),
        (
            "Weekend Celebrity Fashion Roundup",
            "https://fashion.example/weekend-roundup",
            "A brief photo gallery recapping red-carpet outfits from Saturday night's awards show.",
        ),
    ]
    feed_id = uuid.uuid4()
    cases = [
        BakeoffCase(
            item_id=uuid.uuid4(),
            case_kind="article",
            feed_id=feed_id,
            feed_title="Systems Engineering Feed",
            title=title,
            raw_url=url,
            canonical_url=url,
            published_at=now,
            fetched_at=now,
            extraction_status="ok",
            extracted_text=body,
            raw_summary=body[:120],
        )
        for title, url, body in articles
    ]
    dataset = BakeoffDataset(
        exported_at=now,
        source="fixture",
        seed=42,
        supported_max_num_ctx=8192,
        calibration_mode="off",
        prompts_snapshot=prompts,
        cases=cases,
    )

    async with LLMAdapter(cfg) as adapter:
        runner = BakeoffRunner(adapter, settings=cfg)
        report = await runner.run(
            dataset,
            models=[model],
            num_ctx=8192,
            exclusive_lock=False,
            noise_floor=True,
        )
        assert report.completed is True
        run = report.runs[model]
        assert run.summary.evaluated_cases == 3
        assert run.summary.schema_valid_rate == 1.0
        assert run.summary.failed_cases == 0
        assert run.noise_floor_pass2_summary is not None
        assert run.self_consistency is not None
        assert run.self_consistency.n_shared == 3
        assert run.self_consistency.within_one >= 0.66
