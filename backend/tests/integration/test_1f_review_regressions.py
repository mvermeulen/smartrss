"""Regression tests for Milestone 1f implementation review findings (Z-01–Z-05)."""

from __future__ import annotations

import ipaddress
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss.config import Settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    Item,
    ItemEnrichment,
    Job,
    ResearchSource,
    StageMetric,
    SyncChange,
)
from smartrss.db.sync_log import SyncEvent, bypass_sync_guard, sync_log
from smartrss.jobs.queue import claim_next_job, enqueue_or_merge_research_job
from smartrss.llm.adapter import EnrichmentCallResult, LLMCallMetrics
from smartrss.llm.prompts import ensure_default_prompts
from smartrss.llm.schema import EnrichmentOutput, NormalizedTag
from smartrss.security.safe_http import DomainRateLimiter, SafeHttpClient, SSRFPolicy
from smartrss.worker.stages.enrich_item import run_enrich_item
from smartrss.worker.stages.mini_research import (
    chain_research_or_enrich,
    handle_reaped_research_dead_letter,
    run_mini_research,
)

pytestmark = pytest.mark.integration


class _BytesStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._data


def _make_sample_pdf(text: str, *, title: str = "Sample Paper") -> bytes:
    doc = pymupdf.open()
    doc.set_metadata({"title": title})
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(72, 72, 540, 720), text, fontsize=10)
    raw = bytes(doc.tobytes())
    doc.close()
    return raw


class _CapturingLLMAdapter:
    """Fake LLMAdapter recording include_research_context and system/user prompt text."""

    effective_num_ctx: int = 8192
    effective_chat_model: str = "test-chat"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def enrich(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        include_research_context: bool = False,
        **_kwargs: Any,
    ) -> EnrichmentCallResult:
        user_prompt = next((m["content"] for m in messages if m.get("role") == "user"), "")
        system_prompt = next((m["content"] for m in messages if m.get("role") == "system"), "")
        self.calls.append(
            {
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "model": model,
                "include_research_context": include_research_context,
            }
        )
        out = EnrichmentOutput(
            tldr="Grounded summary of the primary paper.",
            takeaways=["Key quantitative result confirmed.", "Bounded scope noted."],
            tags=["ml-systems"],
            depth_type="paper-report",
            relevance_tier=4,
            relevance_rationale="Directly matches systems engineering interest.",
            research_context=(
                "Primary paper benchmarks confirm 2.8x throughput gain."
                if include_research_context
                else None
            ),
        )
        return EnrichmentCallResult(
            output=out,
            tags=[NormalizedTag(slug=t, display_name=t) for t in out.tags],
            metrics=LLMCallMetrics(
                model_name=model or "test-chat",
                total_latency_ms=42,
                prompt_tokens=200,
                completion_tokens=60,
            ),
        )


async def _seed_feed_and_item(
    session: AsyncSession,
    *,
    feed_url: str,
    item_url: str,
    guid: str,
    research_policy: dict[str, Any] | None = None,
    extracted_links: list[dict[str, str]] | None = None,
    raw_summary: str | None = "<p>Article summary text.</p>",
    extracted_text: str | None = None,
    item_state: str = "unread",
    feed_status: str = "active",
) -> tuple[uuid.UUID, uuid.UUID]:
    now = datetime.now(UTC)
    fid = uuid.uuid4()
    iid = uuid.uuid4()
    session.add(
        Feed(
            id=fid,
            feed_url=feed_url,
            title="Z Review Feed",
            status=feed_status,
            research_policy=research_policy
            or {"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
        )
    )
    session.add(
        Item(
            id=iid,
            feed_id=fid,
            guid=guid,
            raw_url=item_url,
            canonical_url=item_url,
            title="Primary Source Test Item",
            fetched_at=now,
            raw_summary=raw_summary,
            extracted_text=(
                extracted_text
                if extracted_text is not None
                else "Substantive article body discussing the paper release. " * 10
            ),
            extracted_links=extracted_links or [],
            extraction_status="ok",
            state=item_state,
            read_state_updated_at=now,
            starred_updated_at=now,
        )
    )
    await sync_log.record(
        session,
        [SyncEvent("feed", fid, "upsert"), SyncEvent("item", iid, "upsert")],
    )
    await session.commit()
    return fid, iid


# ---------------------------------------------------------------------------
# Z-01: Failed re-fetch must NOT overwrite existing ok research_sources row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure_mode", ["403", "404", "503", "policy_blocked_pdf"])
async def test_z01_failed_refetch_preserves_ok_source_and_research_context(
    session_factory: async_sessionmaker[AsyncSession],
    failure_mode: str,
) -> None:
    """Z-01: 403/404/503(x2)/policy-blocked re-fetch keeps ok excerpt & chains P10 with research."""
    pdf_bytes = _make_sample_pdf(
        "Empirical evaluation achieves 2.8x throughput improvement on H200 GPUs. " * 6,
        title="Kernel Paper v1",
    )
    fail_now = False

    async def handler(_request: httpx.Request) -> httpx.Response:
        if not fail_now:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_BytesStream(pdf_bytes),
            )
        if failure_mode == "403":
            return httpx.Response(
                403, headers={"Content-Type": "text/html"}, stream=_BytesStream(b"Forbidden")
            )
        if failure_mode == "404":
            return httpx.Response(
                404, headers={"Content-Type": "text/html"}, stream=_BytesStream(b"Not Found")
            )
        return httpx.Response(
            503, headers={"Content-Type": "text/html"}, stream=_BytesStream(b"Busy")
        )

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})
    paper_url = f"https://arxiv.org/pdf/2510.{uuid.uuid4().hex[:5]}.pdf"

    async with session_factory() as s:
        await ensure_default_prompts(s)
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url=f"https://z01-{failure_mode}.example.org/rss",
            item_url=f"https://z01-{failure_mode}.example.org/post",
            guid=f"z01-{failure_mode}",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[
                {"url": paper_url, "anchor_text": "Paper PDF", "context_snippet": "paper"}
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid, feed_id=fid, trigger_reason="feed_policy"
        )
        await s.commit()

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        # 1. Initial successful research populates ok row
        async with session_factory() as s:
            j1 = await claim_next_job(s, worker_id="w-z01-1", job_types=("mini_research",))
            await s.commit()
        assert j1 is not None
        out1 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j1,
            worker_id="w-z01-1",
            claimed_attempt=j1.attempts,
            queue_wait_ms=0,
        )
        assert out1.metric_status == "ok" and out1.sources_ok == 1

        async with session_factory() as s:
            orig_src = (
                await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid))
            ).scalar_one()
            assert orig_src.fetch_status == "ok"
            assert orig_src.extracted_excerpt is not None and "2.8x" in orig_src.extracted_excerpt
            assert orig_src.content_fetched_at is not None
            orig_excerpt = orig_src.extracted_excerpt
            orig_fetched_at = orig_src.content_fetched_at
            # Clear the initial chained enrich_item job so we observe the Dig Deeper chain cleanly
            await s.execute(sa.delete(Job).where(Job.item_id == iid, Job.job_type == "enrich_item"))
            if failure_mode == "policy_blocked_pdf":
                feed_row = await s.get(Feed, fid)
                assert feed_row is not None
                feed_row.research_policy = {
                    "enabled": True,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                }
                await sync_log.record(s, [SyncEvent("feed", fid, "upsert")])
            seq_before = (
                await s.execute(
                    sa.select(sa.func.coalesce(sa.func.max(SyncChange.seq), 0)).where(
                        SyncChange.entity_type == "item",
                        SyncChange.entity_id == iid,
                    )
                )
            ).scalar_one()
            # 2. Enqueue Dig Deeper (user_request, force_refetch=True)
            await enqueue_or_merge_research_job(
                s,
                item_id=iid,
                feed_id=fid,
                trigger_reason="user_request",
                force_refetch=True,
                include_pdfs_override=(failure_mode != "policy_blocked_pdf"),
                priority=10,
            )
            await s.commit()

        fail_now = True

        # Run Dig Deeper (for 503, attempt 1 releases for retry and attempt 2 finishes)
        async with session_factory() as s:
            j2 = await claim_next_job(s, worker_id="w-z01-2", job_types=("mini_research",))
            await s.commit()
        assert j2 is not None
        out2 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j2,
            worker_id="w-z01-2",
            claimed_attempt=j2.attempts,
            queue_wait_ms=0,
        )
        final_out = out2
        if failure_mode == "503":
            assert out2.metric_status == "released"
            async with session_factory() as s:
                await s.execute(
                    sa.update(Job)
                    .where(Job.id == j2.id)
                    .values(run_after=datetime.now(UTC) - timedelta(seconds=1))
                )
                await s.commit()
            async with session_factory() as s:
                j2b = await claim_next_job(s, worker_id="w-z01-2b", job_types=("mini_research",))
                await s.commit()
            assert j2b is not None and j2b.attempts == 2
            final_out = await run_mini_research(
                session_factory,
                http_client,
                limiter,
                job=j2b,
                worker_id="w-z01-2b",
                claimed_attempt=j2b.attempts,
                queue_wait_ms=0,
            )

    # Z-01-F1: Preserved existing 'ok' source counts as ok for outcome & StageMetric (not failed)
    assert final_out.metric_status == "ok"
    assert final_out.sources_ok == 1
    assert final_out.sources_failed == 0
    assert final_out.sources_skipped == 0

    # 3. Verify ok row is completely preserved and no redundant item sync_change was emitted
    async with session_factory() as s:
        latest_metric = (
            await s.execute(
                sa.select(StageMetric)
                .where(StageMetric.item_id == iid, StageMetric.job_type == "mini_research")
                .order_by(StageMetric.id.desc())
                .limit(1)
            )
        ).scalar_one()
        assert latest_metric.status == "ok"
        after_src = (
            await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid))
        ).scalar_one()
        assert after_src.fetch_status == "ok"
        assert after_src.extracted_excerpt == orig_excerpt
        assert after_src.content_fetched_at == orig_fetched_at

        seq_after = (
            await s.execute(
                sa.select(sa.func.coalesce(sa.func.max(SyncChange.seq), 0)).where(
                    SyncChange.entity_type == "item",
                    SyncChange.entity_id == iid,
                )
            )
        ).scalar_one()
        assert seq_after == seq_before

        # 4. Run chained priority-10 enrich_item and verify prompt includes research_sources
        enr_job = await claim_next_job(s, worker_id="w-z01-enr", job_types=("enrich_item",))
        await s.commit()
    assert enr_job is not None
    assert enr_job.priority == 10
    assert enr_job.payload.get("force") is True

    fake_llm = _CapturingLLMAdapter()
    cfg = Settings(LLM_BASE_URL="http://127.0.0.1:11434", LLM_CHAT_MODEL="test-chat")
    enr_out = await run_enrich_item(
        session_factory,
        fake_llm,  # type: ignore[arg-type]
        job=enr_job,
        worker_id="w-z01-enr",
        claimed_attempt=enr_job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=cfg,
    )
    assert enr_out.metric_status == "ok"
    assert len(fake_llm.calls) == 1
    assert fake_llm.calls[0]["include_research_context"] is True

    assert "2.8x throughput improvement" in fake_llm.calls[0]["user_prompt"]

    async with session_factory() as s:
        enr_row = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == iid, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr_row.status == "completed"
        assert enr_row.research_context is not None and "2.8x" in enr_row.research_context


# ---------------------------------------------------------------------------
# Z-02: Automated merge into running Dig Deeper preserves priority-10 forced enrichment
# ---------------------------------------------------------------------------


async def test_z02_automated_merge_into_running_dig_deeper_preserves_forced_enrichment(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Z-02: Automated feed_policy merge into running user_request still chains P10 force enrich."""
    pdf_bytes = _make_sample_pdf(
        "Read-item Dig Deeper paper findings with 4.2x latency reduction. " * 6,
        title="Read Item Paper",
    )
    fetch_calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal fetch_calls
        fetch_calls += 1
        return httpx.Response(
            200,
            headers={"Content-Type": "application/pdf"},
            stream=_BytesStream(pdf_bytes),
        )

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})

    async with session_factory() as s:
        await ensure_default_prompts(s)
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://z02.example.org/rss",
            item_url="https://z02.example.org/post",
            guid="z02-read-item",
            item_state="read",  # Already-read item: non-forced P50 enrichment would be skipped!
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/pdf/2510.99002.pdf",
                    "anchor_text": "paper",
                    "context_snippet": "",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s,
            item_id=iid,
            feed_id=fid,
            trigger_reason="user_request",
            force_refetch=True,
            include_pdfs_override=True,
            priority=10,
        )
        await s.commit()

    async with session_factory() as s:
        j1 = await claim_next_job(s, worker_id="w-z02-1", job_types=("mini_research",))
        await s.commit()
    assert j1 is not None

    async def _inject_automated_merge() -> None:
        async with session_factory() as s_in:
            _, rerun_id = await enqueue_or_merge_research_job(
                s_in,
                item_id=iid,
                feed_id=fid,
                trigger_reason="feed_policy",
                force_refetch=False,
                include_pdfs_override=False,
                priority=50,
            )
            assert rerun_id == j1.id
            await s_in.commit()

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out1 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j1,
            worker_id="w-z02-1",
            claimed_attempt=j1.attempts,
            queue_wait_ms=0,
            on_after_step2_io=_inject_automated_merge,
        )
        assert out1.rerun_enqueued is True and fetch_calls == 1

        # Drain the follow-up mini_research job: must preserve user_request & priority 10
        async with session_factory() as s:
            j2 = await claim_next_job(s, worker_id="w-z02-2", job_types=("mini_research",))
            await s.commit()
        assert j2 is not None
        assert j2.priority == 10
        assert j2.payload.get("trigger_reason") == "user_request"
        assert j2.payload.get("include_pdfs_override") is True

        await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j2,
            worker_id="w-z02-2",
            claimed_attempt=j2.attempts,
            queue_wait_ms=0,
        )
        # Sources were already fresh from run 1 -> 0 redundant fetches
        assert fetch_calls == 1

    # Resulting enrich_item MUST be priority 10 with force=True, so the READ item IS enriched!
    async with session_factory() as s:
        enr_job = await claim_next_job(s, worker_id="w-z02-enr", job_types=("enrich_item",))
        await s.commit()
    assert enr_job is not None
    assert enr_job.priority == 10
    assert enr_job.payload.get("force") is True
    assert enr_job.payload.get("skip_inheritance") is True

    fake_llm = _CapturingLLMAdapter()
    cfg = Settings(LLM_BASE_URL="http://127.0.0.1:11434", LLM_CHAT_MODEL="test-chat")
    enr_out = await run_enrich_item(
        session_factory,
        fake_llm,  # type: ignore[arg-type]
        job=enr_job,
        worker_id="w-z02-enr",
        claimed_attempt=enr_job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=cfg,
    )
    assert enr_out.metric_status == "ok"
    assert len(fake_llm.calls) == 1
    assert fake_llm.calls[0]["include_research_context"] is True


# ---------------------------------------------------------------------------
# Z-03: Pipeline verifies blocked PDFs do not starve fetchable repo/HTML sources
# ---------------------------------------------------------------------------


async def test_z03_pipeline_blocked_pdfs_still_fetch_repo_source(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Z-03: 2 PDFs + GitHub repo (fetch_pdfs=False, max_sources=2) -> 1 skipped PDF + 1 ok repo."""
    repo_html = (
        "<html><head><title>acme/model: Fast Kernel</title></head><body><main><article>"
        "<p>Official repository implementing the sparse kernel with 2.4x speedups on H200 GPUs "
        "and full reproducibility scripts for all paper benchmarks.</p>"
        "</article></main></body></html>"
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if "github.com/acme/model" in str(request.url):
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(repo_html.encode("utf-8")),
            )
        raise AssertionError(f"Blocked PDF URL should never be fetched: {request.url}")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})

    async with session_factory() as s:
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://z03.example.org/rss",
            item_url="https://z03.example.org/post",
            guid="z03-1",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://papers.example.org/main.pdf",
                    "anchor_text": "paper",
                    "context_snippet": "full paper",
                },
                {
                    "url": "https://papers.example.org/appendix.pdf",
                    "anchor_text": "appendix",
                    "context_snippet": "supplementary pdf",
                },
                {
                    "url": "https://github.com/acme/model",
                    "anchor_text": "source code repository",
                    "context_snippet": "github repo",
                },
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid, feed_id=fid, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-z03", job_types=("mini_research",))
        await s.commit()
    assert job is not None

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job,
            worker_id="w-z03",
            claimed_attempt=job.attempts,
            queue_wait_ms=0,
        )

    assert out.metric_status == "ok"
    assert out.sources_ok == 1
    assert out.sources_skipped == 1

    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
    by_status = {r.fetch_status: r for r in rows}
    assert len(rows) == 2
    assert set(by_status.keys()) == {"ok", "skipped_guardrail"}
    assert by_status["ok"].source_type == "repo"
    assert "github.com/acme/model" in by_status["ok"].source_url
    assert by_status["skipped_guardrail"].source_type == "pdf"


# ---------------------------------------------------------------------------
# Z-04: Heuristic raw_summary HTML link parsing NEVER runs on the event loop thread
# ---------------------------------------------------------------------------


async def test_z04_heuristic_summary_parsing_never_runs_on_event_loop_thread(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Z-04: chain_research_or_enrich, feed backfill route, and enrich_item offload HTML parsing."""
    from smartrss.db.models import Cluster
    from smartrss.domain import research as research_mod

    api_client: httpx.AsyncClient = api_env["client"]
    paired_device_token: str = api_env["token"]

    loop_thread_id = threading.get_ident()
    observed_threads: list[int] = []
    real_parse = research_mod.extract_links_from_summary_html

    def _spy_parse(*args: Any, **kwargs: Any) -> Any:
        observed_threads.append(threading.get_ident())
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(research_mod, "extract_links_from_summary_html", _spy_parse)

    # Enable global heuristic mode
    summary_with_paper = (
        '<p>Check the <a href="https://arxiv.org/abs/2510.04444">primary arXiv paper</a>.</p>'
    )
    async with session_factory() as s:
        await ensure_default_prompts(s)
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_enabled = True
        settings_row.research_auto_heuristic_enabled = True
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        fid1, iid1 = await _seed_feed_and_item(
            s,
            feed_url="https://z04-chain.example.org/rss",
            item_url="https://z04-chain.example.org/post",
            guid="z04-1",
            research_policy={"enabled": False, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            raw_summary=summary_with_paper,
        )
        item1 = await s.get(Item, iid1)
        feed1 = await s.get(Feed, fid1)
        assert item1 and feed1

        # Path 1: chain_research_or_enrich
        jtype, _ = await chain_research_or_enrich(s, item=item1, feed=feed1)
        assert jtype == "mini_research"
        await s.commit()

    assert len(observed_threads) == 1
    assert observed_threads[0] != loop_thread_id

    # Path 2: POST /api/v1/feeds/{feed_id}/re-enrich (feed backfill route)
    async with session_factory() as s:
        fid2, _iid2 = await _seed_feed_and_item(
            s,
            feed_url="https://z04-api.example.org/rss",
            item_url="https://z04-api.example.org/post",
            guid="z04-2",
            research_policy={"enabled": False, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            raw_summary=summary_with_paper,
        )
    before_api = len(observed_threads)
    resp = await api_client.post(
        f"/api/v1/feeds/{fid2}/re-enrich-unread",
        headers={
            "Authorization": f"Bearer {paired_device_token}",
            "Host": "localhost:8080",
            "Content-Type": "application/json",
        },
        json={"limit": 10},
    )
    assert resp.status_code == 200, resp.text
    assert len(observed_threads) == before_api + 1
    assert observed_threads[-1] != loop_thread_id

    # Path 3: enrich_item lazy inheritance check (enrich_item.py:615)
    now = datetime.now(UTC)
    cluster_id = uuid.uuid4()
    shared_url = "https://z04-dup.example.org/shared-paper-post"
    async with session_factory() as s:
        s.add(
            Cluster(
                id=cluster_id,
                representative_item_id=None,
                title="Shared Z04 Story",
                item_count=2,
                first_seen_at=now,
                last_seen_at=now,
            )
        )
        await sync_log.record(s, [SyncEvent("cluster", cluster_id, "upsert")])
        await s.commit()
        _fa, iida = await _seed_feed_and_item(
            s,
            feed_url="https://z04-a.example.org/rss",
            item_url=shared_url,
            guid="z04-a",
            research_policy={"enabled": False, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            raw_summary=summary_with_paper,
        )
        fb, iidb = await _seed_feed_and_item(
            s,
            feed_url="https://z04-b.example.org/rss",
            item_url=shared_url,
            guid="z04-b",
            research_policy={"enabled": False, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            raw_summary=summary_with_paper,
        )
        item_a = await s.get(Item, iida)
        item_b = await s.get(Item, iidb)
        assert item_a and item_b
        item_a.cluster_id = cluster_id
        item_a.fetched_at = now - timedelta(minutes=5)
        item_b.cluster_id = cluster_id
        item_b.fetched_at = now
        s.add(
            ItemEnrichment(
                item_id=iida,
                is_current=True,
                status="completed",
                model_name="test-chat",
                tldr="Primary summary",
                takeaways=["Bullet one", "Bullet two"],
                depth_type="paper-report",
                relevance_tier=4,
                relevance_rationale="Relevant",
            )
        )
        s.add(
            Job(
                job_type="enrich_item",
                dedupe_key=f"item:{iidb}",
                feed_id=fb,
                item_id=iidb,
                status="queued",
                priority=50,
                max_attempts=2,
                payload={},
            )
        )
        await sync_log.record(
            s, [SyncEvent("item", iida, "upsert"), SyncEvent("item", iidb, "upsert")]
        )
        await s.commit()

    async with session_factory() as s:
        enr_b = await claim_next_job(s, worker_id="w-z04-enr", job_types=("enrich_item",))
        await s.commit()
    assert enr_b is not None and enr_b.item_id == iidb

    before_enr = len(observed_threads)
    fake_llm = _CapturingLLMAdapter()
    cfg = Settings(LLM_BASE_URL="http://127.0.0.1:11434", LLM_CHAT_MODEL="test-chat")
    await run_enrich_item(
        session_factory,
        fake_llm,  # type: ignore[arg-type]
        job=enr_b,
        worker_id="w-z04-enr",
        claimed_attempt=enr_b.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
        settings=cfg,
    )
    assert len(observed_threads) == before_enr + 1
    assert observed_threads[-1] != loop_thread_id


# ---------------------------------------------------------------------------
# Z-05: Fenced Step 3 lease-loss rollback (C2/C3) and uncovered error/dead-letter paths
# ---------------------------------------------------------------------------


async def test_z05_fenced_lease_loss_rollback_and_edge_paths(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Z-05 / C2 / C3: Fenced lease loss rolls back upserts/FTS/sync; cover Step1/Step3/DL edge."""
    pdf_bytes = _make_sample_pdf(
        "UniqueZ05RollbackToken quantitative benchmark results. " * 6,
        title="UniqueZ05RollbackTitle",
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/pdf"},
            stream=_BytesStream(pdf_bytes),
        )

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})

    # (a) mini_research.py:1321-1322 — Lease stolen AFTER research_sources upsert + FTS rebuild,
    # BEFORE fenced UPDATE jobs ... RETURNING payload -> full rollback (0 rows, 0 sync, 0 FTS).
    async with session_factory() as s:
        fid_a, iid_a = await _seed_feed_and_item(
            s,
            feed_url="https://z05a.example.org/rss",
            item_url="https://z05a.example.org/post",
            guid="z05a-1",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/pdf/2510.77001.pdf",
                    "anchor_text": "paper",
                    "context_snippet": "",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid_a, feed_id=fid_a, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job_a = await claim_next_job(s, worker_id="w-z05a", job_types=("mini_research",))
        seq_before_a = (
            await s.execute(
                sa.select(sa.func.coalesce(sa.func.max(SyncChange.seq), 0)).where(
                    SyncChange.entity_type == "item", SyncChange.entity_id == iid_a
                )
            )
        ).scalar_one()
        await s.commit()
    assert job_a is not None

    saw_upsert = False
    stole_lease = False

    def _steal_lease_before_fenced_update(
        _conn: Any, _cursor: Any, statement: str, *_args: Any
    ) -> None:
        nonlocal saw_upsert, stole_lease
        sql_up = " ".join(statement.upper().split())
        if "INSERT INTO RESEARCH_SOURCES" in sql_up:
            saw_upsert = True
        elif saw_upsert and not stole_lease and "UPDATE JOBS" in sql_up and "RETURNING" in sql_up:
            stole_lease = True
            with db_engine.sync_engine.begin() as steal_conn:
                steal_conn.execute(
                    sa.text(
                        "UPDATE jobs SET locked_by = 'reaper-other', attempts = attempts + 1 "
                        "WHERE id = :jid"
                    ),
                    {"jid": job_a.id},
                )

    event.listen(db_engine.sync_engine, "before_cursor_execute", _steal_lease_before_fenced_update)
    try:
        async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
            out_a = await run_mini_research(
                session_factory,
                http_client,
                limiter,
                job=job_a,
                worker_id="w-z05a",
                claimed_attempt=job_a.attempts,
                queue_wait_ms=0,
            )
    finally:
        event.remove(
            db_engine.sync_engine, "before_cursor_execute", _steal_lease_before_fenced_update
        )

    assert saw_upsert is True and stole_lease is True
    assert out_a.lease_lost is True and out_a.metric_status == "skipped"

    async with session_factory() as s:
        src_count = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(ResearchSource)
                .where(ResearchSource.item_id == iid_a)
            )
        ).scalar_one()
        assert src_count == 0
        seq_after_a = (
            await s.execute(
                sa.select(sa.func.coalesce(sa.func.max(SyncChange.seq), 0)).where(
                    SyncChange.entity_type == "item", SyncChange.entity_id == iid_a
                )
            )
        ).scalar_one()
        assert seq_after_a == seq_before_a
        fts_hit = (
            await s.execute(
                sa.select(Item.id).where(
                    Item.id == iid_a,
                    Item.search_vector.op("@@")(
                        sa.func.plainto_tsquery("english", "UniqueZ05RollbackTitle")
                    ),
                )
            )
        ).scalar_one_or_none()
        assert fts_hit is None
        chained_enr = (
            await s.execute(
                sa.select(Job.id).where(Job.job_type == "enrich_item", Job.item_id == iid_a)
            )
        ).scalar_one_or_none()
        assert chained_enr is None

    # (b) mini_research.py:851-852 — Lease lost on Step 1 research_enabled=False short-circuit
    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_enabled = False
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        fid_b, iid_b = await _seed_feed_and_item(
            s,
            feed_url="https://z05b.example.org/rss",
            item_url="https://z05b.example.org/post",
            guid="z05b-1",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid_b, feed_id=fid_b, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job_b = await claim_next_job(s, worker_id="w-z05b", job_types=("mini_research",))
        assert job_b is not None
        # Steal lease before run_mini_research reaches Step 1 short-circuit update
        await s.execute(sa.update(Job).where(Job.id == job_b.id).values(locked_by="reaper-b"))
        await s.commit()

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out_b = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job_b,
            worker_id="w-z05b",
            claimed_attempt=job_b.attempts,
            queue_wait_ms=0,
        )
    assert out_b.lease_lost is True and out_b.metric_status == "skipped"

    async with session_factory() as s:
        enr_b = (
            await s.execute(
                sa.select(Job.id).where(Job.job_type == "enrich_item", Job.item_id == iid_b)
            )
        ).scalar_one_or_none()
        assert enr_b is None
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_enabled = True
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        await s.commit()

    # (c) mini_research.py:1186-1187 — Item disappears between Step 2 and Step 3
    async with session_factory() as s:
        fid_c, iid_c = await _seed_feed_and_item(
            s,
            feed_url="https://z05c.example.org/rss",
            item_url="https://z05c.example.org/post",
            guid="z05c-1",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/pdf/2510.77003.pdf",
                    "anchor_text": "paper",
                    "context_snippet": "",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid_c, feed_id=fid_c, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job_c = await claim_next_job(s, worker_id="w-z05c", job_types=("mini_research",))
        await s.commit()
    assert job_c is not None

    async def _delete_item_midflight() -> None:
        async with session_factory() as s_del:
            with bypass_sync_guard():
                await s_del.execute(sa.delete(Item).where(Item.id == iid_c))
            await s_del.commit()

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out_c = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job_c,
            worker_id="w-z05c",
            claimed_attempt=job_c.attempts,
            queue_wait_ms=0,
            on_after_step2_io=_delete_item_midflight,
        )
    assert out_c.lease_lost is True and out_c.metric_status == "skipped"

    # (d) mini_research.py:1458->1472 — Dead-letter hook on paused feed / read item skips enrich
    async with session_factory() as s:
        _fid_d, iid_d = await _seed_feed_and_item(
            s,
            feed_url="https://z05d.example.org/rss",
            item_url="https://z05d.example.org/post",
            guid="z05d-1",
            feed_status="paused",
            item_state="unread",
        )
    await handle_reaped_research_dead_letter(
        session_factory,
        iid_d,
        "stale lease reaped",
        {"trigger_reason": "feed_policy"},
    )
    async with session_factory() as s:
        enr_d = (
            await s.execute(
                sa.select(Job.id).where(Job.job_type == "enrich_item", Job.item_id == iid_d)
            )
        ).scalar_one_or_none()
        assert enr_d is None


# ---------------------------------------------------------------------------
# Z-02-F1: rerun_skip_inheritance carry (Step 3 merge + transient requeue promotion)
# ---------------------------------------------------------------------------


async def test_z02_f1_rerun_skip_inheritance_carry_and_transient_requeue_promotion(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Z-02-F1: Merged skip_inheritance=True survives both Step 3 rerun & transient requeue."""
    status_code_to_return = 404

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code_to_return,
            headers={"Content-Type": "text/html"},
            stream=_BytesStream(b"Unavailable"),
        )

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})

    # Part A: Running automated job (skip_inheritance=False, 0 ok sources) receives
    # skip_inheritance=True merge -> Step 3 rerun carries skip_inheritance=True ->
    # follow-up run (also 0 ok sources) chains enrich_item with skip_inheritance=True.
    async with session_factory() as s:
        fid_a, iid_a = await _seed_feed_and_item(
            s,
            feed_url="https://z02f1-a.example.org/rss",
            item_url="https://z02f1-a.example.org/post",
            guid="z02f1-a",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://missing-z02f1.example.org/paper-notes",
                    "anchor_text": "paper",
                    "context_snippet": "benchmark",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s,
            item_id=iid_a,
            feed_id=fid_a,
            trigger_reason="feed_policy",
            skip_inheritance=False,
        )
        await s.commit()

    async with session_factory() as s:
        ja1 = await claim_next_job(s, worker_id="w-z02f1-a1", job_types=("mini_research",))
        await s.commit()
    assert ja1 is not None and ja1.payload.get("skip_inheritance") is False

    async def _merge_skip_inherit_a() -> None:
        async with session_factory() as s_in:
            _, rerun_id = await enqueue_or_merge_research_job(
                s_in,
                item_id=iid_a,
                feed_id=fid_a,
                trigger_reason="feed_policy",
                skip_inheritance=True,
                priority=50,
            )
            assert rerun_id == ja1.id
            await s_in.commit()

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out_a1 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=ja1,
            worker_id="w-z02f1-a1",
            claimed_attempt=ja1.attempts,
            queue_wait_ms=0,
            on_after_step2_io=_merge_skip_inherit_a,
        )
        assert out_a1.rerun_enqueued is True

        async with session_factory() as s:
            ja2 = await claim_next_job(s, worker_id="w-z02f1-a2", job_types=("mini_research",))
            await s.commit()
        assert ja2 is not None
        assert ja2.payload.get("skip_inheritance") is True

        out_a2 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=ja2,
            worker_id="w-z02f1-a2",
            claimed_attempt=ja2.attempts,
            queue_wait_ms=0,
        )
        assert out_a2.sources_ok == 0

    async with session_factory() as s:
        enr_a = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == iid_a)
            )
        ).scalar_one()
        assert enr_a.payload.get("skip_inheritance") is True

    # Part B: Transient 503 release on attempt 1 promotes rerun_skip_inheritance via
    # _strip_rerun_payload_expr onto the requeued job -> attempt 2 chains skip_inheritance=True.
    async with session_factory() as s:
        fid_b, iid_b = await _seed_feed_and_item(
            s,
            feed_url="https://z02f1-b.example.org/rss",
            item_url="https://z02f1-b.example.org/post",
            guid="z02f1-b",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://flaky-z02f1.example.org/paper-notes",
                    "anchor_text": "paper",
                    "context_snippet": "benchmark",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s,
            item_id=iid_b,
            feed_id=fid_b,
            trigger_reason="feed_policy",
            skip_inheritance=False,
        )
        await s.commit()

    async with session_factory() as s:
        jb1 = await claim_next_job(s, worker_id="w-z02f1-b1", job_types=("mini_research",))
        await s.commit()
    assert jb1 is not None and jb1.attempts == 1 and jb1.payload.get("skip_inheritance") is False

    async def _merge_skip_inherit_b() -> None:
        async with session_factory() as s_in:
            _, rerun_id = await enqueue_or_merge_research_job(
                s_in,
                item_id=iid_b,
                feed_id=fid_b,
                trigger_reason="feed_policy",
                skip_inheritance=True,
                priority=50,
            )
            assert rerun_id == jb1.id
            await s_in.commit()

    status_code_to_return = 503
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out_b1 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=jb1,
            worker_id="w-z02f1-b1",
            claimed_attempt=jb1.attempts,
            queue_wait_ms=0,
            on_after_step2_io=_merge_skip_inherit_b,
        )
        assert out_b1.metric_status == "released"

        # Verify _strip_rerun_payload_expr promoted skip_inheritance=True & stripped rerun_* key
        async with session_factory() as s:
            requeued = await s.get(Job, jb1.id)
            assert requeued is not None and requeued.status == "queued"
            assert requeued.payload.get("skip_inheritance") is True
            assert "rerun_skip_inheritance" not in requeued.payload
            requeued.run_after = datetime.now(UTC) - timedelta(seconds=1)
            await s.commit()

        status_code_to_return = 404
        async with session_factory() as s:
            jb2 = await claim_next_job(s, worker_id="w-z02f1-b2", job_types=("mini_research",))
            await s.commit()
        assert jb2 is not None and jb2.attempts == 2
        out_b2 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=jb2,
            worker_id="w-z02f1-b2",
            claimed_attempt=jb2.attempts,
            queue_wait_ms=0,
        )
        assert out_b2.sources_ok == 0

    async with session_factory() as s:
        enr_b = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == iid_b)
            )
        ).scalar_one()
        assert enr_b.payload.get("skip_inheritance") is True


# ---------------------------------------------------------------------------
# Z-03-F1: Hop-2 slot accounting excludes policy-blocked PDF records
# ---------------------------------------------------------------------------


async def test_z03_f1_hop2_slot_count_excludes_policy_blocked_pdf(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Z-03-F1: fetch_pdfs=False, max_hops=2, max_sources=2 -> blocked PDF + hop-1 HTML + hop-2."""
    hop1_html = (
        "<html><head><title>Project Z03F1 Landing Page</title></head><body><main><article>"
        "<p>This official project release page links directly to the primary arXiv abstract "
        "containing full evaluation methodology and GPU benchmark details.</p>"
        "<p><a href='https://arxiv.org/abs/2510.88888'>Read the arXiv paper abstract</a></p>"
        "</article></main></body></html>"
    )
    arxiv_abs_html = (
        "<html><head><title>arXiv:2510.88888 Sparse Attention Paper</title></head><body><main>"
        "<article><p>Abstract: We introduce a block-sparse kernel achieving 3.4x decode speedup "
        "across 128K context lengths on H200 GPUs while preserving dense accuracy.</p></article>"
        "</main></body></html>"
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "project-z03f1.example.org" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(hop1_html.encode("utf-8")),
            )
        if "arxiv.org/abs/2510.88888" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(arxiv_abs_html.encode("utf-8")),
            )
        raise AssertionError(f"Unexpected fetch URL: {url}")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})

    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_max_hops_cap = 2
        settings_row.research_max_sources_per_item = 2
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://z03f1.example.org/rss",
            item_url="https://z03f1.example.org/post",
            guid="z03f1-1",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 2},
            extracted_links=[
                {
                    "url": "https://papers.example.org/blocked-z03f1.pdf",
                    "anchor_text": "direct paper pdf",
                    "context_snippet": "full paper",
                },
                {
                    "url": "https://project-z03f1.example.org/home",
                    "anchor_text": "official project page",
                    "context_snippet": "benchmark release",
                },
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid, feed_id=fid, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-z03f1", job_types=("mini_research",))
        await s.commit()
    assert job is not None

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job,
            worker_id="w-z03f1",
            claimed_attempt=job.attempts,
            queue_wait_ms=0,
        )

    assert out.metric_status == "ok"
    assert out.sources_ok == 2
    assert out.sources_skipped == 1

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    sa.select(ResearchSource)
                    .where(ResearchSource.item_id == iid)
                    .order_by(ResearchSource.hop_depth.asc(), ResearchSource.fetch_status.asc())
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 3
    hop2_rows = [r for r in rows if r.hop_depth == 2]
    assert len(hop2_rows) == 1
    assert hop2_rows[0].fetch_status == "ok"
    assert hop2_rows[0].source_type == "arxiv"
    assert "2510.88888" in hop2_rows[0].source_url


# ---------------------------------------------------------------------------
# AR-01 / AR-02 / AR-03: arXiv PDF selection, post-fetch self-dup, Dig Deeper cleanup
# ---------------------------------------------------------------------------

_ARXIV_FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "research" / "arxiv_abs_links.json"
)


async def test_ar01_arxiv_item_with_30_abstract_links_fetches_ok_pdf_source(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """AR-01: arXiv item with real 30-link abstract page ends with an ok PDF source."""
    fixture = json.loads(_ARXIV_FIXTURE_PATH.read_text(encoding="utf-8"))
    pdf_bytes = _make_sample_pdf(
        "Integrative experiment design achieves state-of-the-art sample efficiency "
        "in NeurIPS 2026. " * 8,
        title="Integrative Experiment Design",
    )
    requested_urls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == "https://arxiv.org/pdf/2612.15599.pdf":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_BytesStream(pdf_bytes),
            )
        raise AssertionError(
            f"Unexpected fetch URL (should fetch ONLY canonical PDF, never endorsers/DOI/HF): {url}"
        )

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_max_sources_per_item = 2
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://rss.arxiv.org/rss/cs.AI",
            item_url=fixture["item_raw_url"],
            guid="ar01-2612-15599",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=fixture["links"],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid, feed_id=fid, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-ar01", job_types=("mini_research",))
        await s.commit()
    assert job is not None

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job,
            worker_id="w-ar01",
            claimed_attempt=job.attempts,
            queue_wait_ms=0,
        )

    assert out.metric_status == "ok"
    assert out.sources_ok == 1
    assert requested_urls == ["https://arxiv.org/pdf/2612.15599.pdf"]

    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].canonical_source_url == "https://arxiv.org/pdf/2612.15599.pdf"
    assert rows[0].fetch_status == "ok"
    assert rows[0].source_type == "arxiv"
    assert rows[0].extracted_excerpt is not None
    assert "Integrative experiment design" in rows[0].extracted_excerpt


async def test_ar02_doi_redirect_to_item_url_skipped_and_next_candidate_fetched(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """AR-02: Publisher DOI redirecting to item's own URL is skipped_guardrail and frees slot."""
    item_url = "https://journal.example.org/articles/quantum-42"
    repo_url = "https://github.com/lab/quantum-42-code"
    requested_urls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == "https://doi.org/10.1145/quantum-42":
            return httpx.Response(302, headers={"Location": item_url})
        if url == item_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(
                    b"<html><head><title>Quantum 42</title></head><body><main><article>"
                    b"<p>Original article text already fetched by extract_content.</p>"
                    b"</article></main></body></html>"
                ),
            )
        if url == repo_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(
                    b"<html><head><title>quantum-42-code</title></head><body><main><article>"
                    b"<p>Official reference implementation and benchmark harness demonstrating "
                    b"4.2x lower error rate across 1,000 simulated logical qubits.</p>"
                    b"</article></main></body></html>"
                ),
            )
        raise AssertionError(f"Unexpected fetch URL: {url}")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_max_sources_per_item = 1
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://journal.example.org/rss",
            item_url=item_url,
            guid="ar02-doi-redirect",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://doi.org/10.1145/quantum-42",
                    "anchor_text": "paper DOI",
                    "context_snippet": "Cite this paper",
                },
                {
                    "url": repo_url,
                    "anchor_text": "source code repository",
                    "context_snippet": "Official benchmark implementation",
                },
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid, feed_id=fid, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-ar02-redir", job_types=("mini_research",))
        await s.commit()
    assert job is not None

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0)
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job,
            worker_id="w-ar02-redir",
            claimed_attempt=job.attempts,
            queue_wait_ms=0,
        )

    assert out.metric_status == "ok"
    assert out.sources_ok == 1
    assert out.sources_skipped == 1
    assert repo_url in requested_urls

    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
    by_url = {r.canonical_source_url: r for r in rows}
    assert by_url["https://doi.org/10.1145/quantum-42"].fetch_status == "skipped_guardrail"
    assert by_url["https://doi.org/10.1145/quantum-42"].extracted_excerpt is None
    doi_err = by_url["https://doi.org/10.1145/quantum-42"].error_message or ""
    assert "Duplicate of item page" in doi_err
    assert by_url[repo_url].fetch_status == "ok"
    assert by_url[repo_url].extracted_excerpt is not None
    assert "4.2x lower error rate" in by_url[repo_url].extracted_excerpt

    # Also verify arXiv versioned abstract redirect (e.g. publisher DOI -> arxiv.org/abs/<id>v1)
    # is caught as a self-duplicate on an unversioned arXiv item, and resolved URL deduplicates
    # against a subsequent direct link to the same destination.
    arxiv_item_url = "https://arxiv.org/abs/2612.77777"
    pub_doi_to_arxiv = "https://doi.org/10.1145/redirects-to-arxiv-v1"
    other_doi = "https://doi.org/10.1145/other-paper"
    other_target = "https://github.com/org/other-paper-code"

    async def arxiv_redir_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == pub_doi_to_arxiv:
            return httpx.Response(302, headers={"Location": "https://arxiv.org/abs/2612.77777v1"})
        if url == "https://arxiv.org/abs/2612.77777v1":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(b"<html><body><p>Versioned abstract.</p></body></html>"),
            )
        if url == other_doi:
            return httpx.Response(302, headers={"Location": other_target})
        if url == other_target:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(
                    b"<html><head><title>Other Repo</title></head><body><main><article>"
                    b"<p>Independent companion repository with full reproduction benchmarks "
                    b"and dataset preprocessing scripts.</p></article></main></body></html>"
                ),
            )
        raise AssertionError(f"Unexpected URL: {url}")

    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_max_sources_per_item = 2
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        fid2, iid2 = await _seed_feed_and_item(
            s,
            feed_url="https://rss.arxiv.org/rss/cs.AI#redir",
            item_url=arxiv_item_url,
            guid="ar02-arxiv-v1-redir",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {"url": pub_doi_to_arxiv, "anchor_text": "paper DOI"},
                {"url": other_doi, "anchor_text": "companion paper DOI"},
                {"url": other_target, "anchor_text": "source code repository"},
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid2, feed_id=fid2, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job2 = await claim_next_job(s, worker_id="w-ar02-v1", job_types=("mini_research",))
        await s.commit()
    assert job2 is not None

    async with SafeHttpClient(policy, transport=httpx.MockTransport(arxiv_redir_handler)) as hc2:
        out2 = await run_mini_research(
            session_factory,
            hc2,
            limiter,
            job=job2,
            worker_id="w-ar02-v1",
            claimed_attempt=job2.attempts,
            queue_wait_ms=0,
        )

    assert out2.metric_status == "ok"
    assert out2.sources_ok == 1
    assert out2.sources_skipped == 1
    async with session_factory() as s:
        rows2 = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid2)))
            .scalars()
            .all()
        )
    by_url2 = {r.canonical_source_url: r for r in rows2}
    assert by_url2[pub_doi_to_arxiv].fetch_status == "skipped_guardrail"
    assert by_url2[other_doi].fetch_status == "ok"
    assert other_target not in by_url2  # already visited via other_doi's final_url


async def test_ar02_same_body_hash_mirror_and_cache_hit_skipped_and_next_fetched(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """AR-02: Different URL with identical normalized body (live HTML & cache hit) frees slot."""
    shared_body = (
        "We analyze hierarchical cache-oblivious B-trees on NVMe arrays and demonstrate "
        "predictable p99 tail latencies under mixed read-write workloads across 64 cores."
    )
    mirror_url = "https://doi.org/10.1145/mirror-copy"
    plain_mirror_url = "https://doi.org/10.1145/plain-copy"
    cached_mirror_url = "https://doi.org/10.1145/cached-copy"
    real_repo_url = "https://github.com/sys/nvme-btree"

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == mirror_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(
                    f"<html><head><title>Mirror</title></head><body><main><article>"
                    f"<p>{shared_body}</p></article></main></body></html>".encode()
                ),
            )
        if url == plain_mirror_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/plain; charset=utf-8"},
                stream=_BytesStream(f"   {shared_body}\n\n".encode()),
            )
        if url == real_repo_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(
                    b"<html><head><title>nvme-btree</title></head><body><main><article>"
                    b"<p>Rust source code and io_uring benchmark suite showing 1.8M IOPS "
                    b"sustained throughput on PCIe Gen5 SSDs.</p></article></main></body></html>"
                ),
            )
        raise AssertionError(f"Unexpected fetch URL: {url}")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_max_sources_per_item = 1
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        # Seed another item that cached `cached_mirror_url` with identical body text
        _fid0, iid0 = await _seed_feed_and_item(
            s,
            feed_url="https://other.example.org/rss",
            item_url="https://other.example.org/post-0",
            guid="ar02-cache-donor",
            extracted_text="Completely different donor article body.",
        )
        now = datetime.now(UTC)
        with bypass_sync_guard():
            s.add(
                ResearchSource(
                    id=uuid.uuid4(),
                    item_id=iid0,
                    entry_id=None,
                    source_url=cached_mirror_url,
                    canonical_source_url=cached_mirror_url,
                    source_type="html",
                    title="Cached Mirror",
                    trigger_reason="feed_policy",
                    fetch_status="ok",
                    hop_depth=1,
                    extracted_excerpt=shared_body,
                    content_fetched_at=now,
                    fetched_at=now,
                )
            )
            await s.commit()

        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://sys.example.org/rss",
            item_url="https://sys.example.org/nvme-paper",
            guid="ar02-body-hash",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_text=shared_body,
            extracted_links=[
                {"url": cached_mirror_url, "anchor_text": "paper DOI cached"},
                {"url": mirror_url, "anchor_text": "paper DOI html"},
                {"url": plain_mirror_url, "anchor_text": "paper technical report"},
                {"url": real_repo_url, "anchor_text": "source code repository"},
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid, feed_id=fid, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-ar02-hash", job_types=("mini_research",))
        await s.commit()
    assert job is not None

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0)
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job,
            worker_id="w-ar02-hash",
            claimed_attempt=job.attempts,
            queue_wait_ms=0,
        )

    assert out.metric_status == "ok"
    assert out.sources_ok == 1
    assert out.sources_skipped == 3

    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
    by_url = {r.canonical_source_url: r for r in rows}
    for dup_url in (cached_mirror_url, mirror_url, plain_mirror_url):
        assert by_url[dup_url].fetch_status == "skipped_guardrail"
        assert by_url[dup_url].extracted_excerpt is None
        assert "Duplicate of item content" in (by_url[dup_url].error_message or "")
    assert by_url[real_repo_url].fetch_status == "ok"


async def test_ar02_dig_deeper_replaces_stale_doi_endorsers_and_downgrades_old_dup(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """AR-02 owner note: Dig Deeper removes stale DOI/endorsers rows & downgrades old ok dup."""
    fixture = json.loads(_ARXIV_FIXTURE_PATH.read_text(encoding="utf-8"))
    pdf_bytes = _make_sample_pdf(
        "Complete empirical findings from the full NeurIPS 2026 arXiv PDF paper. " * 8,
        title="Full NeurIPS Paper",
    )

    pub_item_url = "https://pub.example.org/papers/999"
    pub_doi_url = "https://doi.org/10.1145/pub-999"
    pub_repo_url = "https://github.com/pub/code-999"

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://arxiv.org/pdf/2612.15599.pdf":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_BytesStream(pdf_bytes),
            )
        if url == pub_doi_url:
            return httpx.Response(302, headers={"Location": pub_item_url})
        if url == pub_item_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(
                    b"<html><head><title>Pub 999</title></head><body><main><article>"
                    b"<p>Publisher page itself.</p></article></main></body></html>"
                ),
            )
        if url == pub_repo_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(
                    b"<html><head><title>code-999</title></head><body><main><article>"
                    b"<p>Repository with reproducible training scripts and evaluation logs.</p>"
                    b"</article></main></body></html>"
                ),
            )
        raise AssertionError(f"Unexpected fetch URL: {url}")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    now = datetime.now(UTC)
    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_max_sources_per_item = 2
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        # 1. Existing arXiv item with stale v1.0.3 DOI (ok) + endorsers (skipped_guardrail) rows
        fid1, iid1 = await _seed_feed_and_item(
            s,
            feed_url="https://rss.arxiv.org/rss/cs.AI#cleanup",
            item_url=fixture["item_raw_url"],
            guid="ar02-cleanup-arxiv",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=fixture["links"],
        )
        # 2. Existing publisher item with stale ok publisher DOI that redirects to itself
        fid2, iid2 = await _seed_feed_and_item(
            s,
            feed_url="https://pub.example.org/rss",
            item_url=pub_item_url,
            guid="ar02-cleanup-pub",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {"url": pub_doi_url, "anchor_text": "paper DOI"},
                {"url": pub_repo_url, "anchor_text": "source code repository"},
            ],
        )
        with bypass_sync_guard():
            s.add_all(
                [
                    ResearchSource(
                        id=uuid.uuid4(),
                        item_id=iid1,
                        entry_id=None,
                        source_url="https://doi.org/10.48550/arXiv.2612.15599",
                        canonical_source_url="https://doi.org/10.48550/arXiv.2612.15599",
                        source_type="html",
                        title="Stale DOI Abstract",
                        trigger_reason="feed_policy",
                        fetch_status="ok",
                        hop_depth=1,
                        extracted_excerpt="Old duplicated abstract excerpt.",
                        content_fetched_at=now,
                        fetched_at=now,
                    ),
                    ResearchSource(
                        id=uuid.uuid4(),
                        item_id=iid1,
                        entry_id=None,
                        source_url="https://arxiv.org/auth/show-endorsers/2612.15599",
                        canonical_source_url="https://arxiv.org/auth/show-endorsers/2612.15599",
                        source_type="arxiv",
                        title="Which authors of this paper are endorsers?",
                        trigger_reason="feed_policy",
                        fetch_status="skipped_guardrail",
                        hop_depth=1,
                        error_message="Access restricted (HTTP 401)",
                        fetched_at=now,
                    ),
                    ResearchSource(
                        id=uuid.uuid4(),
                        item_id=iid2,
                        entry_id=None,
                        source_url=pub_doi_url,
                        canonical_source_url=pub_doi_url,
                        source_type="html",
                        title="Stale Self-Redirecting Publisher DOI",
                        trigger_reason="feed_policy",
                        fetch_status="ok",
                        hop_depth=1,
                        extracted_excerpt="Old self-redirect abstract.",
                        content_fetched_at=now,
                        fetched_at=now,
                    ),
                ]
            )
            await s.commit()

        await enqueue_or_merge_research_job(
            s,
            item_id=iid1,
            feed_id=fid1,
            trigger_reason="user_request",
            force_refetch=True,
            include_pdfs_override=True,
            priority=10,
        )
        await enqueue_or_merge_research_job(
            s,
            item_id=iid2,
            feed_id=fid2,
            trigger_reason="user_request",
            force_refetch=True,
            include_pdfs_override=False,
            priority=10,
        )
        await s.commit()

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        for worker_tag in ("w-ar02-clean1", "w-ar02-clean2"):
            async with session_factory() as s:
                job = await claim_next_job(s, worker_id=worker_tag, job_types=("mini_research",))
                await s.commit()
            assert job is not None
            await run_mini_research(
                session_factory,
                http_client,
                limiter,
                job=job,
                worker_id=worker_tag,
                claimed_attempt=job.attempts,
                queue_wait_ms=0,
            )

    async with session_factory() as s:
        rows1 = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid1)))
            .scalars()
            .all()
        )
        rows2 = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid2)))
            .scalars()
            .all()
        )

    urls1 = {r.canonical_source_url for r in rows1}
    assert urls1 == {"https://arxiv.org/pdf/2612.15599.pdf"}
    assert rows1[0].fetch_status == "ok"

    by_url2 = {r.canonical_source_url: r for r in rows2}
    assert by_url2[pub_doi_url].fetch_status == "skipped_guardrail"
    assert by_url2[pub_doi_url].extracted_excerpt is None
    assert by_url2[pub_repo_url].fetch_status == "ok"


async def test_ar02_f1_dig_deeper_all_candidates_fail_preserves_existing_ok_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """AR-02-F1: On force_refetch where all new candidates fail, existing ok rows survive (Z-01)."""
    old_ok_url = "https://archive.example.org/verified-paper.pdf"
    old_skip_url = "https://obsolete.example.org/old-401"
    new_failing_url = "https://paywall.example.org/new-paper.pdf"

    async def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == new_failing_url:
            return httpx.Response(401, stream=_BytesStream(b"Unauthorized"))
        raise AssertionError(f"Unexpected URL: {request.url}")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    now = datetime.now(UTC)
    async with session_factory() as s:
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://ar02f1.example.org/rss",
            item_url="https://ar02f1.example.org/post",
            guid="ar02-f1-preserve-ok",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[{"url": new_failing_url, "anchor_text": "paper PDF"}],
        )
        with bypass_sync_guard():
            s.add_all(
                [
                    ResearchSource(
                        id=uuid.uuid4(),
                        item_id=iid,
                        entry_id=None,
                        source_url=old_ok_url,
                        canonical_source_url=old_ok_url,
                        source_type="pdf",
                        title="Verified Prior Paper",
                        trigger_reason="feed_policy",
                        fetch_status="ok",
                        hop_depth=1,
                        extracted_excerpt="Preserved prior verified findings.",
                        content_fetched_at=now,
                        fetched_at=now,
                    ),
                    ResearchSource(
                        id=uuid.uuid4(),
                        item_id=iid,
                        entry_id=None,
                        source_url=old_skip_url,
                        canonical_source_url=old_skip_url,
                        source_type="html",
                        title="Obsolete 401",
                        trigger_reason="feed_policy",
                        fetch_status="skipped_guardrail",
                        hop_depth=1,
                        error_message="Access restricted (HTTP 401)",
                        fetched_at=now,
                    ),
                ]
            )
            await s.commit()

        await enqueue_or_merge_research_job(
            s,
            item_id=iid,
            feed_id=fid,
            trigger_reason="user_request",
            force_refetch=True,
            include_pdfs_override=True,
            priority=10,
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-ar02-f1", job_types=("mini_research",))
        await s.commit()
    assert job is not None

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0)
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job,
            worker_id="w-ar02-f1",
            claimed_attempt=job.attempts,
            queue_wait_ms=0,
        )

    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
    by_url = {r.canonical_source_url: r for r in rows}
    assert old_ok_url in by_url
    assert by_url[old_ok_url].fetch_status == "ok"
    assert by_url[old_ok_url].extracted_excerpt == "Preserved prior verified findings."
    assert old_skip_url not in by_url
    assert by_url[new_failing_url].fetch_status == "skipped_guardrail"


async def test_ar02_f2_hop2_target_resolving_to_item_url_is_skipped_guardrail(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """AR-02-F2: Hop-2 target redirecting back to the item's own URL is skipped_guardrail."""
    item_url = "https://journal.example.org/article-hop2"
    hop1_url = "https://blog.example.org/discussion-hop2"
    hop2_url = "https://arxiv.org/abs/2511.42424"

    hop1_html = (
        "<html><head><title>Discussion</title></head><body><main><article>"
        "<p>Official blog review discussing the architecture and citing the paper link.</p>"
        f"<p><a href='{hop2_url}'>Read the paper</a></p>"
        "</article></main></body></html>"
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == hop1_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(hop1_html.encode("utf-8")),
            )
        if url == hop2_url:
            return httpx.Response(302, headers={"Location": item_url})
        if url == item_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(
                    b"<html><head><title>Original Article</title></head><body><main><article>"
                    b"<p>Original article content on the publisher site with full details.</p>"
                    b"</article></main></body></html>"
                ),
            )
        raise AssertionError(f"Unexpected URL: {url}")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_max_hops_cap = 2
        settings_row.research_max_sources_per_item = 2
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://journal.example.org/rss#h2",
            item_url=item_url,
            guid="ar02-f2-hop2-dup",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 2},
            extracted_links=[{"url": hop1_url, "anchor_text": "official blog"}],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid, feed_id=fid, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-ar02-f2", job_types=("mini_research",))
        await s.commit()
    assert job is not None

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job,
            worker_id="w-ar02-f2",
            claimed_attempt=job.attempts,
            queue_wait_ms=0,
        )

    assert out.sources_ok == 1
    assert out.sources_skipped == 1
    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
    by_url = {r.canonical_source_url: r for r in rows}
    assert by_url[hop1_url].fetch_status == "ok"
    assert by_url[hop2_url].hop_depth == 2
    assert by_url[hop2_url].fetch_status == "skipped_guardrail"
    assert by_url[hop2_url].extracted_excerpt is None
    assert "Duplicate of item page" in (by_url[hop2_url].error_message or "")


async def test_ar02_f3_non_forced_rerun_counts_existing_fresh_ok_rows_against_max_sources(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """AR-02-F3: Non-forced rerun counts existing fresh ok rows against max_sources."""
    existing_url = "https://github.com/org/already-fresh"
    second_url = "https://github.com/org/second-repo"
    third_url = "https://github.com/org/third-repo"
    requested_urls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            stream=_BytesStream(
                f"<html><head><title>{url}</title></head><body><main><article>"
                f"<p>Distinct repository documentation for {url} with detailed benchmarks.</p>"
                f"</article></main></body></html>".encode()
            ),
        )

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    now = datetime.now(UTC)
    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_max_sources_per_item = 2
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://ar02f3.example.org/rss",
            item_url="https://ar02f3.example.org/post",
            guid="ar02-f3-slot-budget",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {"url": existing_url, "anchor_text": "source code repository"},
                {"url": second_url, "anchor_text": "source code repository"},
                {"url": third_url, "anchor_text": "source code repository"},
            ],
        )
        with bypass_sync_guard():
            s.add(
                ResearchSource(
                    id=uuid.uuid4(),
                    item_id=iid,
                    entry_id=None,
                    source_url=existing_url,
                    canonical_source_url=existing_url,
                    source_type="repo",
                    title="Already Fresh Repo",
                    trigger_reason="feed_policy",
                    fetch_status="ok",
                    hop_depth=1,
                    extracted_excerpt="Existing fresh repository excerpt.",
                    content_fetched_at=now,
                    fetched_at=now,
                )
            )
            await s.commit()

        await enqueue_or_merge_research_job(
            s,
            item_id=iid,
            feed_id=fid,
            trigger_reason="feed_policy",
            force_refetch=False,
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-ar02-f3", job_types=("mini_research",))
        await s.commit()
    assert job is not None

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0)
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job,
            worker_id="w-ar02-f3",
            claimed_attempt=job.attempts,
            queue_wait_ms=0,
        )

    assert out.sources_ok == 1
    assert requested_urls == [second_url]
    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
    assert {r.canonical_source_url for r in rows} == {existing_url, second_url}


async def test_ar03_f2_pdfs_off_fetches_arxiv_html_full_text_as_ok(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """AR-03-F2: With fetch_pdfs=False, arXiv /html/<id>v1 is fetched as ok (not self-dup)."""
    fixture = json.loads(_ARXIV_FIXTURE_PATH.read_text(encoding="utf-8"))
    html_full_url = "https://arxiv.org/html/2612.15599v1"
    requested_urls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == html_full_url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(
                    b"<html><head><title>Integrative Experiment Design (HTML)</title></head>"
                    b"<body><main><article>"
                    b"<p>Section 1 Introduction: We present the full HTML paper text with "
                    b"complete proofs, experimental tables, and ablation studies from NeurIPS "
                    b"2026 going far beyond the abstract.</p>"
                    b"</article></main></body></html>"
                ),
            )
        raise AssertionError(f"Unexpected fetch URL with PDFs off: {url}")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    async with session_factory() as s:
        settings_row = await s.get(AppSettings, 1)
        assert settings_row is not None
        settings_row.research_max_sources_per_item = 2
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        fid, iid = await _seed_feed_and_item(
            s,
            feed_url="https://rss.arxiv.org/rss/cs.AI#htmlfull",
            item_url=fixture["item_raw_url"],
            guid="ar03-f2-html-full",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=fixture["links"],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid, feed_id=fid, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w-ar03-f2", job_types=("mini_research",))
        await s.commit()
    assert job is not None

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=job,
            worker_id="w-ar03-f2",
            claimed_attempt=job.attempts,
            queue_wait_ms=0,
        )

    assert out.metric_status == "ok"
    assert out.sources_ok == 1
    assert out.sources_skipped == 1
    assert requested_urls == [html_full_url]

    async with session_factory() as s:
        rows = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
    by_url = {r.canonical_source_url: r for r in rows}
    assert set(by_url) == {html_full_url, "https://arxiv.org/pdf/2612.15599.pdf"}
    assert by_url[html_full_url].fetch_status == "ok"
    assert by_url[html_full_url].source_type == "arxiv"
    assert "full HTML paper text" in (by_url[html_full_url].extracted_excerpt or "")
    assert by_url["https://arxiv.org/pdf/2612.15599.pdf"].fetch_status == "skipped_guardrail"
