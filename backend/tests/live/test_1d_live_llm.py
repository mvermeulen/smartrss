"""Opt-in live LLM smoke & throughput benchmark against local Ollama/llama.cpp (1d-T16).

Run with:
    LLM_BASE_URL=http://127.0.0.1:11434 uv run --directory backend pytest -m live_llm -s
"""

from __future__ import annotations

import os
import platform
import statistics
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from smartrss.config import Settings
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    build_enrichment_prompt,
)

LIVE_ARTICLES: list[dict[str, str]] = [
    {
        "title": "PostgreSQL 17 Streaming I/O and Vacuum Memory Improvements",
        "feed": "PG Internals",
        "content": (
            "PostgreSQL 17 replaces the fixed-size array used by VACUUM to store dead tuple "
            "locations with a radix tree (TidStore), cutting memory overhead by up to 20x and "
            "eliminating the 1 GB maintenance_work_mem ceiling. Sequential scans and ANALYZE "
            "now leverage the new streaming read API to combine contiguous page reads."
        ),
    },
    {
        "title": "Top 10 Gadget Deals You Must Buy This Weekend!",
        "feed": "Clickbait Wire",
        "content": (
            "Sponsored roundup: save 15% on USB-C cables, smart plugs, and LED strips with "
            "our affiliate links before midnight. Click now to see all ten deals!"
        ),
    },
    {
        "title": "Lock-Free Ring Buffers in Rust Without Atomic Contention",
        "feed": "Systems Engineering",
        "content": (
            "Single-producer single-consumer ring buffers can avoid cache-line ping-ponging by "
            "caching the peer index locally and only reloading the shared Acquire atomic when "
            "the local snapshot indicates the buffer is full or empty. Benchmarks on Zen 5 show "
            "a 3.4x throughput increase under bursty message rates."
        ),
    },
    {
        "title": "Measuring KV-Cache Prefix Reuse in Local MoE Inference",
        "feed": "ML Infra",
        "content": (
            "When serving Mixture-of-Experts models locally with a fixed system prompt, keeping "
            "the prompt prefix byte-identical enables the inference engine to reuse KV-cache "
            "blocks across requests, dropping prompt evaluation latency from 1.2s to under 250ms."
        ),
    },
    {
        "title": "Why Deterministic Simulation Testing Finds Distributed Consensus Bugs",
        "feed": "Distributed Systems",
        "content": (
            "By controlling the scheduler, virtual clock, network packet reordering, and disk "
            "fault injection from a single PRNG seed, deterministic simulation testing lets "
            "engineers replay rare Raft split-brain failures in milliseconds on a laptop."
        ),
    },
    {
        "title": "Python 3.13 Free-Threaded Mode: Early Extension Benchmarks",
        "feed": "Python Weekly",
        "content": (
            "Disabling the GIL in CPython 3.13t enables true multi-core CPU parallelism for "
            "pure-Python compute loops, though single-threaded overhead currently hovers near "
            "8-12% and C extensions must explicitly opt into Py_MOD_GIL_NOT_USED."
        ),
    },
    {
        "title": "Quarterly Earnings Press Release: Acme Corp Reports Steady Growth",
        "feed": "PR Newswire",
        "content": (
            "Acme Corporation today announced financial results for the third quarter ended "
            "September 30, with revenue up 3% year-over-year and adjusted EBITDA in line with "
            "prior guidance."
        ),
    },
    {
        "title": "Designing Offline-First Sync Engines with Commit-Ordered Watermarks",
        "feed": "Local-First Web",
        "content": (
            "Using an append-only change log serialized via a monotonic sequence row avoids "
            "timestamp clock-skew gaps during delta sync. Clients pair monotonic watermarks "
            "with an instance epoch UUID to detect backup restores and trigger clean re-bootstrap."
        ),
    },
    {
        "title": "Understanding Linux io_uring Registered Buffers and SQPOLL",
        "feed": "Kernel Notes",
        "content": (
            "io_uring amortizes syscall overhead by sharing submission and completion rings "
            "between userspace and the kernel. Registering fixed DMA buffers removes per-I/O "
            "page pinning costs, making NVMe random-read workloads saturate PCIe Gen4 lanes."
        ),
    },
    {
        "title": "Browser CSP Hardening Against Mutation XSS in Feed Readers",
        "feed": "AppSec Journal",
        "content": (
            "Untrusted RSS HTML frequently embeds namespace-confusion payloads using math or "
            "svg tags. Combining DOMPurify with strict script-src 'self', disabled inline "
            "handlers, and blocked remote image loads neutralizes tracking pixels and mXSS."
        ),
    },
]

INTEREST_PROFILE = (
    "# Interest Profile\n\n"
    "## High Priority (Tier 4-5)\n"
    "- Systems programming, PostgreSQL internals, distributed systems, local LLM, security\n\n"
    "## Low Priority (Tier 1-2)\n"
    "- Sponsored deals, generic earnings press releases, clickbait\n"
)


def _detect_host_hardware() -> tuple[str, str]:
    """Capture host CPU and GPU model strings for benchmark attribution (H-04, §11)."""
    cpu = platform.processor() or "unknown"
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        for line in cpuinfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.lower().startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    gpu = "unknown"
    try:
        out = subprocess.check_output(["lspci"], text=True, timeout=3)
        for line in out.splitlines():
            low = line.lower()
            if any(k in low for k in ("vga", "display controller", "3d controller")):
                gpu = line.split(":", 2)[-1].strip()
                break
    except (OSError, subprocess.SubprocessError):
        gpu = "unknown"
    return cpu, gpu


@pytest.mark.live_llm
@pytest.mark.asyncio
async def test_1d_t16_live_llm_smoke_kv_cache_and_throughput() -> None:
    """Run 10 articles + KV-cache check + parse-retry probe against host Ollama/llama.cpp."""
    base_url = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:11434").strip()
    runtime = os.environ.get("LLM_RUNTIME", "ollama").strip()
    model = os.environ.get("LLM_CHAT_MODEL", "qwen3.5:35b-a3b-q8_0-ctx256k").strip()
    cpu, gpu = _detect_host_hardware()

    settings = Settings(
        LLM_RUNTIME=runtime,  # type: ignore[arg-type]
        LLM_BASE_URL=base_url,
        LLM_CHAT_MODEL=model,
        LLM_NUM_CTX=8192,
        LLM_DISABLE_THINKING=True,
        LLM_TIMEOUT_SECONDS=180,
    )
    adapter = LLMAdapter(settings)
    try:
        health = await adapter.check_llm_health(force=True)
        if health.status != "ok":
            pytest.skip(f"Live LLM not ready ({health.status}): {health.error}")

        durations_ms: list[int] = []
        prompt_evals: list[int] = []
        gen_ms_list: list[int] = []
        tps_list: list[float] = []
        prompt_tokens_list: list[int] = []
        retries_total = 0

        for idx, art in enumerate(LIVE_ARTICLES):
            built = build_enrichment_prompt(
                system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
                user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
                feed_title=art["feed"],
                feed_curation_instructions="",
                interest_profile_markdown=INTEREST_PROFILE,
                item_title=art["title"],
                item_author="Author",
                item_raw_url=f"https://example.com/live/{idx}",
                item_published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC),
                item_extraction_status="ok",
                item_extracted_text=art["content"],
                item_raw_summary=None,
                effective_num_ctx=adapter.effective_num_ctx,
            )
            t0 = time.monotonic()
            res = await adapter.enrich(
                built.messages,
                estimated_prompt_tokens=built.estimated_prompt_tokens,
                estimated_system_tokens=built.estimated_system_tokens,
            )
            wall_ms = int((time.monotonic() - t0) * 1000)

            assert res.output.tldr
            assert 2 <= len(res.output.takeaways) <= 5
            assert 1 <= res.output.relevance_tier <= 5
            assert res.tags

            durations_ms.append(wall_ms)
            if res.metrics.prompt_eval_ms is not None:
                prompt_evals.append(res.metrics.prompt_eval_ms)
            if res.metrics.generation_ms is not None:
                gen_ms_list.append(res.metrics.generation_ms)
            if res.metrics.tokens_per_sec is not None:
                tps_list.append(res.metrics.tokens_per_sec)
            if res.metrics.prompt_tokens is not None:
                prompt_tokens_list.append(res.metrics.prompt_tokens)
            retries_total += res.metrics.parse_retries

        # Back-to-back identical prompt to confirm KV-cache prompt_eval_count (W-07-F1)
        same_prompt = build_enrichment_prompt(
            system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
            user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
            feed_title=LIVE_ARTICLES[0]["feed"],
            feed_curation_instructions="",
            interest_profile_markdown=INTEREST_PROFILE,
            item_title=LIVE_ARTICLES[0]["title"],
            item_author="Author",
            item_raw_url="https://example.com/live/cache-probe",
            item_published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC),
            item_extraction_status="ok",
            item_extracted_text=LIVE_ARTICLES[0]["content"],
            item_raw_summary=None,
            effective_num_ctx=adapter.effective_num_ctx,
            nonce="cafebabe",
        )
        cold = await adapter.enrich(
            same_prompt.messages,
            estimated_prompt_tokens=same_prompt.estimated_prompt_tokens,
            estimated_system_tokens=same_prompt.estimated_system_tokens,
        )
        warm = await adapter.enrich(
            same_prompt.messages,
            estimated_prompt_tokens=same_prompt.estimated_prompt_tokens,
            estimated_system_tokens=same_prompt.estimated_system_tokens,
        )

        # Simulated 1-turn parse-retry call to observe multi-turn corrective recovery (H-04)
        retry_msgs = [
            *same_prompt.messages,
            {
                "role": "user",
                "content": (
                    "Your previous response did not match the required JSON schema. "
                    "Validation error: takeaways must contain at least 2 items. "
                    "Return ONLY a valid JSON object matching the schema."
                ),
            },
        ]
        retry_res = await adapter.enrich(
            retry_msgs,
            estimated_prompt_tokens=same_prompt.estimated_prompt_tokens + 60,
            estimated_system_tokens=same_prompt.estimated_system_tokens,
        )
        assert 2 <= len(retry_res.output.takeaways) <= 5

        avg_wall_ms = statistics.mean(durations_ms)
        avg_tps = statistics.mean(tps_list) if tps_list else 0.0
        projected_200_min = (avg_wall_ms * 200) / 60_000.0

        print(
            f"\n[1d-T16 LIVE BENCHMARK] host_cpu={cpu} | host_gpu={gpu}\n"
            f"  runtime={runtime} model={model}\n"
            f"  items=10/10 valid | parse_retries={retries_total} | "
            f"think_param_supported={adapter._supports_think_param}\n"
            f"  avg_wall_ms={avg_wall_ms:.0f} | "
            f"p50_wall_ms={statistics.median(durations_ms):.0f} | "
            f"avg_prompt_ms={statistics.mean(prompt_evals) if prompt_evals else 0:.0f} | "
            f"avg_gen_ms={statistics.mean(gen_ms_list) if gen_ms_list else 0:.0f}\n"
            f"  avg_tokens_per_sec={avg_tps:.1f} | "
            f"prompt_tokens_range=({min(prompt_tokens_list)}..{max(prompt_tokens_list)})\n"
            f"  kv_cache_probe: cold={cold.metrics.prompt_tokens} "
            f"({cold.metrics.prompt_eval_ms}ms), warm={warm.metrics.prompt_tokens} "
            f"({warm.metrics.prompt_eval_ms}ms) (est={same_prompt.estimated_prompt_tokens})\n"
            f"  parse_retry_probe: prompt_tokens={retry_res.metrics.prompt_tokens}, "
            f"gen_ms={retry_res.metrics.generation_ms}, valid=True\n"
            f"  projected_200_items_gpu_minutes={projected_200_min:.1f} (budget < 85.0 min/day)"
        )

        assert projected_200_min < 85.0
    finally:
        await adapter.aclose()
