"""Real-PostgreSQL integration tests for Milestone 1f Slice 2 (1f-T07, 1f-T08, 1f-T09, 1f-T13)."""

from __future__ import annotations

import asyncio
import ipaddress
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pymupdf
import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from smartrss.cli import app as cli_app
from smartrss.db.models import (
    AppSettings,
    Feed,
    Item,
    Job,
    PipelineRun,
    ResearchSource,
    StageMetric,
    SyncChange,
)
from smartrss.db.sync_log import SyncEvent, bypass_sync_guard, sync_log
from smartrss.jobs.queue import (
    claim_next_job,
    enqueue_or_merge_research_job,
    reap_stale_leases,
    release_job_without_attempt,
)
from smartrss.security.safe_http import DomainRateLimiter, SafeHttpClient, SSRFPolicy
from smartrss.worker.runner import run_worker_once
from smartrss.worker.stages.cluster_item import (
    handle_reaped_cluster_dead_letter,
    run_cluster_item,
)
from smartrss.worker.stages.enrich_item import backfill_unenriched_items
from smartrss.worker.stages.mini_research import (
    chain_research_or_enrich,
    handle_reaped_research_dead_letter,
    run_mini_research,
)

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]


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


async def _seed_item(
    session: AsyncSession,
    *,
    feed_url: str,
    item_url: str,
    guid: str,
    research_policy: dict[str, object] | None = None,
    extracted_links: list[dict[str, str]] | None = None,
    extraction_status: str = "ok",
) -> tuple[uuid.UUID, uuid.UUID]:
    now = datetime.now(UTC)
    fid = uuid.uuid4()
    iid = uuid.uuid4()
    session.add(
        Feed(
            id=fid,
            feed_url=feed_url,
            title="Research Test Feed",
            research_policy=research_policy
            or {"enabled": False, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
        )
    )
    session.add(
        Item(
            id=iid,
            feed_id=fid,
            guid=guid,
            raw_url=item_url,
            canonical_url=item_url,
            title=f"Post {guid}",
            fetched_at=now,
            raw_summary="Summary pointing to primary research paper.",
            extracted_text="Article body discussing a new arXiv paper."
            if extraction_status == "ok"
            else None,
            extracted_links=extracted_links or [],
            extraction_status=extraction_status,
            read_state_updated_at=now,
            starred_updated_at=now,
        )
    )
    await session.flush()
    await sync_log.record(
        session,
        [SyncEvent("feed", fid, "upsert"), SyncEvent("item", iid, "upsert")],
    )
    await session.commit()
    return fid, iid


# ---------------------------------------------------------------------------
# 1f-T07: End-to-end mini_research + all 4 automated entry points (F-04)
# ---------------------------------------------------------------------------


async def test_1f_t07a_run_once_research_stage_persists_pdf_source_and_chains_enrich(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T07(a): run-once --stage research fetches PDF, writes sources/metrics, chains enrich."""
    pdf_bytes = _make_sample_pdf(
        "We evaluate sparse block attention across 128k context lengths with 3.1x throughput gain. "
        * 6,
        title="Sparse Block Attention",
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/pdf/2505.00001.pdf":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_BytesStream(pdf_bytes),
            )
        return httpx.Response(404, stream=_BytesStream(b"missing"))

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    async with session_factory() as s:
        fid, iid = await _seed_item(
            s,
            feed_url="https://t07a.example.org/rss",
            item_url="https://t07a.example.org/post-1",
            guid="t07a-1",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/abs/2505.00001",
                    "anchor_text": "arXiv paper",
                    "context_snippet": "Read the paper",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid, feed_id=fid, trigger_reason="feed_policy", priority=50
        )
        await s.commit()

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        summary = await run_worker_once(
            db_engine,
            session_factory,
            http_client,
            stage="research",
            rate_limiter=limiter,
            install_signals=False,
        )

    assert summary.status == "completed"
    assert summary.items_researched == 1

    async with session_factory() as s:
        sources = (
            (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid)))
            .scalars()
            .all()
        )
        assert len(sources) == 1
        assert sources[0].fetch_status == "ok"
        assert sources[0].source_type == "arxiv"
        assert sources[0].title == "Sparse Block Attention"
        assert sources[0].page_count == 1
        assert sources[0].content_fetched_at is not None
        assert sources[0].extracted_excerpt is not None
        assert "3.1x throughput gain" in sources[0].extracted_excerpt

        # Chained enrich_item job created
        enrich_job = (
            await s.execute(sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == iid))
        ).scalar_one_or_none()
        assert enrich_job is not None and enrich_job.status == "queued"

        # pipeline_runs.items_researched & stage_metrics recorded
        run_row = await s.get(PipelineRun, uuid.UUID(summary.run_id or ""))
        assert run_row is not None and run_row.items_researched == 1
        metric_row = (
            await s.execute(
                sa.select(StageMetric).where(
                    StageMetric.job_type == "mini_research", StageMetric.item_id == iid
                )
            )
        ).scalar_one_or_none()
        assert metric_row is not None and metric_row.status == "ok"

        # Parent item upsert emitted in sync_changes
        item_changes = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(SyncChange)
                .where(SyncChange.entity_type == "item", SyncChange.entity_id == iid)
            )
        ).scalar_one()
        assert item_changes >= 2  # initial seed + research upsert


@pytest.mark.parametrize(
    "entry_point",
    ["cluster_success", "cluster_dead_letter", "feed_backfill", "llm_backfill"],
)
async def test_1f_t07b_all_four_automated_entry_points_route_through_mini_research(
    session_factory: async_sessionmaker[AsyncSession],
    entry_point: str,
) -> None:
    """1f-T07(b) / F-04: All 4 automated entry points enqueue mini_research on opted-in feeds."""
    async with session_factory() as s:
        fid, iid = await _seed_item(
            s,
            feed_url=f"https://{entry_point}.example.org/rss",
            item_url=f"https://{entry_point}.example.org/post",
            guid=f"ep-{entry_point}",
            research_policy={"enabled": False, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/abs/2505.12345",
                    "anchor_text": "paper",
                    "context_snippet": "paper",
                }
            ],
        )

    if entry_point == "cluster_success":
        async with session_factory() as s:
            s.add(
                Job(
                    job_type="cluster_item",
                    dedupe_key=f"item:{iid}",
                    feed_id=fid,
                    item_id=iid,
                    priority=50,
                    status="queued",
                    max_attempts=3,
                    payload={"is_backfill": False, "chain_enrich": True},
                )
            )
            await s.commit()
        async with session_factory() as s:
            claimed = await claim_next_job(s, worker_id="w-ep", job_types=("cluster_item",))
            await s.commit()
        assert claimed is not None
        # Disable clustering via AppSettings so cluster_item runs locally without LLM
        async with session_factory() as s:
            st = await s.get(AppSettings, 1)
            assert st is not None
            st.clustering_enabled = False
            await sync_log.record(
                s,
                [
                    SyncEvent(
                        "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                    )
                ],
            )
            await s.commit()
        from smartrss.config import get_settings
        from smartrss.llm.adapter import LLMAdapter

        async with LLMAdapter(get_settings()) as adapter:
            await run_cluster_item(
                session_factory,
                adapter,
                job=claimed,
                worker_id="w-ep",
                claimed_attempt=claimed.attempts,
                queue_wait_ms=0,
                started_monotonic=time.monotonic(),
            )
    elif entry_point == "cluster_dead_letter":
        await handle_reaped_cluster_dead_letter(
            session_factory, iid, "reaped", {"is_backfill": False, "chain_enrich": True}
        )
    elif entry_point == "feed_backfill":
        async with session_factory() as s:
            item_row = await s.get(Item, iid)
            feed_row = await s.get(Feed, fid)
            assert item_row is not None and feed_row is not None
            jtype, jid = await chain_research_or_enrich(
                s, item=item_row, feed=feed_row, priority=90, is_backfill=True, bump_existing=False
            )
            await s.commit()
            assert jtype == "mini_research" and jid is not None
    elif entry_point == "llm_backfill":
        res = await backfill_unenriched_items(session_factory)
        assert res.enqueued_count >= 1

    async with session_factory() as s:
        res_job = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "mini_research", Job.item_id == iid)
            )
        ).scalar_one_or_none()
        enr_job = (
            await s.execute(sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == iid))
        ).scalar_one_or_none()
        assert res_job is not None, f"{entry_point} must enqueue mini_research on opted-in feed"
        assert enr_job is None, (
            f"{entry_point} must not bypass mini_research directly to enrich_item"
        )


# ---------------------------------------------------------------------------
# 1f-T08: Payload merge (F-02), lease loss, dead-letter chaining (C12), lock order (C10)
# ---------------------------------------------------------------------------


async def test_1f_t08_d_prime_queued_and_running_payload_merge_f02(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T08(d') / F-02: Dig Deeper merges options into queued/running jobs (and requeue)."""
    pdf_bytes = _make_sample_pdf(
        "Deep benchmark findings on local MoE quantization. " * 6, title="MoE Quant"
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/pdf/2506.00001.pdf":
            return httpx.Response(
                200, headers={"Content-Type": "application/pdf"}, stream=_BytesStream(pdf_bytes)
            )
        return httpx.Response(404, stream=_BytesStream(b"missing"))

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    # Path 1: Merge into an already-QUEUED automated heuristic job
    async with session_factory() as s:
        fid, iid1 = await _seed_item(
            s,
            feed_url="https://f02q.example.org/rss",
            item_url="https://f02q.example.org/post-1",
            guid="f02-queued",
            research_policy={"enabled": False, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/abs/2506.00001",
                    "anchor_text": "paper",
                    "context_snippet": "",
                }
            ],
        )
        jid1, _ = await enqueue_or_merge_research_job(
            s,
            item_id=iid1,
            feed_id=fid,
            trigger_reason="heuristic",
            force_refetch=False,
            include_pdfs_override=False,
            priority=50,
        )
        # User clicks "Enable PDFs & Dig Deeper" while automated job is still queued
        merged_id, rerun_id = await enqueue_or_merge_research_job(
            s,
            item_id=iid1,
            feed_id=fid,
            trigger_reason="user_request",
            force_refetch=True,
            include_pdfs_override=True,
            priority=10,
        )
        await s.commit()
        assert merged_id == jid1 and rerun_id is None

    async with session_factory() as s:
        claimed1 = await claim_next_job(s, worker_id="w-f02-1", job_types=("mini_research",))
        await s.commit()
    assert claimed1 is not None
    assert claimed1.priority == 10
    assert claimed1.payload["trigger_reason"] == "user_request"
    assert claimed1.payload["force_refetch"] is True
    assert claimed1.payload["include_pdfs_override"] is True

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})
    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out1 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=claimed1,
            worker_id="w-f02-1",
            claimed_attempt=claimed1.attempts,
            queue_wait_ms=0,
        )
    assert out1.metric_status == "ok" and out1.sources_ok == 1

    async with session_factory() as s:
        enr1 = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == iid1)
            )
        ).scalar_one()
        assert enr1.priority == 10
        assert enr1.payload.get("force") is True
        assert enr1.payload.get("skip_inheritance") is True

    # Path 2: Merge into RUNNING job -> follow-up carries user_request + include_pdfs_override
    async with session_factory() as s:
        fid2, iid2 = await _seed_item(
            s,
            feed_url="https://f02r.example.org/rss",
            item_url="https://f02r.example.org/post-2",
            guid="f02-running",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/pdf/2506.00001.pdf",
                    "anchor_text": "pdf",
                    "context_snippet": "",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s,
            item_id=iid2,
            feed_id=fid2,
            trigger_reason="feed_policy",
            force_refetch=False,
            include_pdfs_override=False,
            priority=50,
        )
        await s.commit()

    async with session_factory() as s:
        claimed2 = await claim_next_job(s, worker_id="w-f02-2", job_types=("mini_research",))
        await s.commit()
    assert claimed2 is not None

    async def _inject_concurrent_dig_deeper() -> None:
        async with session_factory() as s_conc:
            q_id, r_id = await enqueue_or_merge_research_job(
                s_conc,
                item_id=iid2,
                feed_id=fid2,
                trigger_reason="user_request",
                force_refetch=True,
                include_pdfs_override=True,
                priority=10,
            )
            await s_conc.commit()
            assert q_id is None and r_id == claimed2.id

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out2 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=claimed2,
            worker_id="w-f02-2",
            claimed_attempt=claimed2.attempts,
            queue_wait_ms=0,
            on_after_step2_io=_inject_concurrent_dig_deeper,
        )
    assert out2.rerun_enqueued is True

    async with session_factory() as s:
        followup = (
            await s.execute(
                sa.select(Job).where(
                    Job.job_type == "mini_research",
                    Job.item_id == iid2,
                    Job.status == "queued",
                )
            )
        ).scalar_one()
        assert followup.priority == 10
        assert followup.payload["trigger_reason"] == "user_request"
        assert followup.payload["force_refetch"] is True
        assert followup.payload["include_pdfs_override"] is True

    # Path 3: Requeue promotion via _strip_rerun_payload_expr preserves merged rerun_* options
    async with session_factory() as s:
        fid3, iid3 = await _seed_item(
            s,
            feed_url="https://f02rel.example.org/rss",
            item_url="https://f02rel.example.org/post-3",
            guid="f02-release",
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid3, feed_id=fid3, trigger_reason="heuristic", priority=50
        )
        await s.commit()
    async with session_factory() as s:
        claimed3 = await claim_next_job(s, worker_id="w-f02-3", job_types=("mini_research",))
        await s.commit()
    assert claimed3 is not None
    async with session_factory() as s:
        await enqueue_or_merge_research_job(
            s,
            item_id=iid3,
            feed_id=fid3,
            trigger_reason="user_request",
            force_refetch=True,
            include_pdfs_override=True,
            priority=10,
        )
        await release_job_without_attempt(
            s,
            job_id=claimed3.id,
            worker_id="w-f02-3",
            claimed_attempt=claimed3.attempts,
            run_after_delay_seconds=0,
        )
        await s.commit()
    async with session_factory() as s:
        rel_job = await s.get(Job, claimed3.id)
        assert rel_job is not None and rel_job.status == "queued"
        assert rel_job.priority == 10
        assert rel_job.payload["trigger_reason"] == "user_request"
        assert rel_job.payload["force_refetch"] is True
        assert rel_job.payload["include_pdfs_override"] is True
        assert "rerun_requested" not in rel_job.payload


async def test_1f_t08_lease_loss_dead_letter_fingerprint_and_lock_order(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T08(a)(b)(e)(f): Lease loss, dead-letter C12, fingerprint C1, SQL lock order C10."""
    pdf_bytes = _make_sample_pdf("Lock order and lease fencing verification paper. " * 6)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "application/pdf"}, stream=_BytesStream(pdf_bytes)
        )

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})

    # (a) Lease loss aborts commit with zero research_sources written
    async with session_factory() as s:
        fid, iid_lease = await _seed_item(
            s,
            feed_url="https://lease.example.org/rss",
            item_url="https://lease.example.org/post",
            guid="lease-1",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/pdf/2506.00009.pdf",
                    "anchor_text": "p",
                    "context_snippet": "",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid_lease, feed_id=fid, trigger_reason="feed_policy"
        )
        await s.commit()

    async with session_factory() as s:
        j_lease = await claim_next_job(s, worker_id="w-old", job_types=("mini_research",))
        await s.commit()
    assert j_lease is not None

    async def _steal_lease() -> None:
        async with session_factory() as s2:
            await s2.execute(
                sa.update(Job)
                .where(Job.id == j_lease.id)
                .values(locked_by="w-other", attempts=j_lease.attempts + 1)
            )
            await s2.commit()

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out_lost = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_lease,
            worker_id="w-old",
            claimed_attempt=j_lease.attempts,
            queue_wait_ms=0,
            on_after_step2_io=_steal_lease,
        )
    assert out_lost.lease_lost is True
    async with session_factory() as s:
        cnt = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(ResearchSource)
                .where(ResearchSource.item_id == iid_lease)
            )
        ).scalar_one()
        assert cnt == 0

    # (b) Reaped dead-letter mini_research still chains enrich_item (C12)
    async with session_factory() as s:
        fid_dl, iid_dl = await _seed_item(
            s,
            feed_url="https://dl.example.org/rss",
            item_url="https://dl.example.org/post",
            guid="dl-1",
        )
        s.add(
            Job(
                job_type="mini_research",
                dedupe_key=f"item:{iid_dl}",
                feed_id=fid_dl,
                item_id=iid_dl,
                status="running",
                attempts=2,
                max_attempts=2,
                locked_by="crashed-worker",
                lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),
                payload={"trigger_reason": "feed_policy", "is_backfill": False},
            )
        )
        await s.commit()

    reap_res = await reap_stale_leases(
        session_factory,
        on_research_dead_letter=lambda iid, err, pl: handle_reaped_research_dead_letter(
            session_factory, iid, err, pl
        ),
    )
    assert iid_dl in reap_res.dead_lettered_research_items
    async with session_factory() as s:
        chained_enr = (
            await s.execute(
                sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == iid_dl)
            )
        ).scalar_one_or_none()
        assert chained_enr is not None and chained_enr.status == "queued"

    # (e) Mid-flight research_enabled=False discards Step 2 results cleanly (C1)
    async with session_factory() as s:
        fid_off, iid_off = await _seed_item(
            s,
            feed_url="https://off.example.org/rss",
            item_url="https://off.example.org/post",
            guid="off-1",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/pdf/2506.00010.pdf",
                    "anchor_text": "p",
                    "context_snippet": "",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid_off, feed_id=fid_off, trigger_reason="feed_policy"
        )
        await s.commit()
    async with session_factory() as s:
        j_off = await claim_next_job(s, worker_id="w-off", job_types=("mini_research",))
        await s.commit()
    assert j_off is not None

    async def _flip_off() -> None:
        async with session_factory() as s2:
            st = await s2.get(AppSettings, 1)
            assert st is not None
            st.research_enabled = False
            await sync_log.record(
                s2,
                [
                    SyncEvent(
                        "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                    )
                ],
            )
            await s2.commit()

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        out_off = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_off,
            worker_id="w-off",
            claimed_attempt=j_off.attempts,
            queue_wait_ms=0,
            on_after_step2_io=_flip_off,
        )
    assert out_off.metric_status == "skipped" and out_off.sources_ok == 0
    # Restore research_enabled=True for lock-order test
    async with session_factory() as s:
        st = await s.get(AppSettings, 1)
        assert st is not None
        st.research_enabled = True
        await sync_log.record(
            s,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        await s.commit()

    # (f) C10 / T6: Capture SQL lock order: items -> research_sources -> jobs -> sync_state
    async with session_factory() as s:
        fid_lo, iid_lo = await _seed_item(
            s,
            feed_url="https://lockorder.example.org/rss",
            item_url="https://lockorder.example.org/post",
            guid="lo-1",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/pdf/2506.00011.pdf",
                    "anchor_text": "p",
                    "context_snippet": "",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid_lo, feed_id=fid_lo, trigger_reason="feed_policy", max_attempts=1
        )
        await s.commit()
    async with session_factory() as s:
        j_lo = await claim_next_job(s, worker_id="w-lo", job_types=("mini_research",))
        await s.commit()
    assert j_lo is not None

    lock_stages: list[str] = []
    recording = False

    def _on_sql(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if not recording:
            return
        sql_up = " ".join(statement.upper().split())
        if "FROM ITEMS" in sql_up and "FOR UPDATE" in sql_up:
            lock_stages.append("items")
        elif "INSERT INTO RESEARCH_SOURCES" in sql_up:
            lock_stages.append("research_sources")
        elif "UPDATE JOBS" in sql_up:
            lock_stages.append("jobs")
        elif "FROM SYNC_STATE" in sql_up and "FOR UPDATE" in sql_up:
            lock_stages.append("sync_state")

    async def _start_recording() -> None:
        nonlocal recording
        recording = True

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
            out_lo = await run_mini_research(
                session_factory,
                http_client,
                limiter,
                job=j_lo,
                worker_id="w-lo",
                claimed_attempt=j_lo.attempts,
                queue_wait_ms=0,
                on_after_step2_io=_start_recording,
            )
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert out_lo.metric_status == "ok"
    assert lock_stages == ["items", "research_sources", "jobs", "sync_state"], (
        f"Step 3 violated C10 lock order: {lock_stages}"
    )


# ---------------------------------------------------------------------------
# 1f-T09: Non-self-renewing 7-day cross-item cache (F-10, Q-3) & idempotent upsert
# ---------------------------------------------------------------------------


async def test_1f_t09_non_self_renewing_7day_cache_and_idempotency(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1f-T09 / F-10 / Q-3: Day-6 copy preserves day-0 content_fetched_at; day-8 refetches fresh."""
    fetch_count = 0
    pdf_v1 = _make_sample_pdf(
        "Version 1 paper findings from initial upload. " * 6, title="Paper v1"
    )
    pdf_v2 = _make_sample_pdf(
        "Version 2 revised paper findings after 8 days. " * 6, title="Paper v2"
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal fetch_count
        fetch_count += 1
        data = pdf_v1 if fetch_count == 1 else pdf_v2
        return httpx.Response(
            200, headers={"Content-Type": "application/pdf"}, stream=_BytesStream(data)
        )

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})
    shared_url = "https://arxiv.org/pdf/2507.00001.pdf"

    async with session_factory() as s:
        fid1, iid1 = await _seed_item(
            s,
            feed_url="https://cache1.example.org/rss",
            item_url="https://cache1.example.org/p1",
            guid="c1",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[{"url": shared_url, "anchor_text": "paper", "context_snippet": ""}],
        )
        fid2, iid2 = await _seed_item(
            s,
            feed_url="https://cache2.example.org/rss",
            item_url="https://cache2.example.org/p2",
            guid="c2",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[{"url": shared_url, "anchor_text": "paper", "context_snippet": ""}],
        )
        fid3, iid3 = await _seed_item(
            s,
            feed_url="https://cache3.example.org/rss",
            item_url="https://cache3.example.org/p3",
            guid="c3",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
            extracted_links=[{"url": shared_url, "anchor_text": "paper", "context_snippet": ""}],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid1, feed_id=fid1, trigger_reason="feed_policy"
        )
        await s.commit()

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        # 1. Item 1 downloads v1 (fetch_count -> 1)
        async with session_factory() as s:
            j1 = await claim_next_job(s, worker_id="wc-1", job_types=("mini_research",))
            await s.commit()
        assert j1 is not None
        out1 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j1,
            worker_id="wc-1",
            claimed_attempt=j1.attempts,
            queue_wait_ms=0,
        )
        assert out1.sources_ok == 1 and fetch_count == 1

        # Backdate item 1's content_fetched_at to 6 days ago
        six_days_ago = datetime.now(UTC) - timedelta(days=6)
        async with session_factory() as s:
            with bypass_sync_guard():
                await s.execute(
                    sa.update(ResearchSource)
                    .where(ResearchSource.item_id == iid1)
                    .values(content_fetched_at=six_days_ago)
                )
            await enqueue_or_merge_research_job(
                s, item_id=iid2, feed_id=fid2, trigger_reason="feed_policy"
            )
            await s.commit()

        # 2. Item 2 runs on day 6 -> CACHE HIT (0 HTTP calls), preserves day-0 content_fetched_at!
        async with session_factory() as s:
            j2 = await claim_next_job(s, worker_id="wc-2", job_types=("mini_research",))
            await s.commit()
        assert j2 is not None
        out2 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j2,
            worker_id="wc-2",
            claimed_attempt=j2.attempts,
            queue_wait_ms=0,
        )
        assert out2.sources_ok == 1 and out2.cache_hits == 1 and fetch_count == 1

        async with session_factory() as s:
            src2 = (
                await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid2))
            ).scalar_one()
            assert src2.content_fetched_at is not None
            assert abs((src2.content_fetched_at - six_days_ago).total_seconds()) < 2.0

            # Age BOTH rows' content_fetched_at to 8 days ago (day 8 after original download)
            eight_days_ago = datetime.now(UTC) - timedelta(days=8)
            with bypass_sync_guard():
                await s.execute(
                    sa.update(ResearchSource)
                    .where(ResearchSource.canonical_source_url == shared_url)
                    .values(content_fetched_at=eight_days_ago)
                )
            await enqueue_or_merge_research_job(
                s, item_id=iid3, feed_id=fid3, trigger_reason="feed_policy"
            )
            await s.commit()

        # 3. Item 3 runs on day 8 -> CACHE MISS (refetches fresh v2, fetch_count -> 2!)
        async with session_factory() as s:
            j3 = await claim_next_job(s, worker_id="wc-3", job_types=("mini_research",))
            await s.commit()
        assert j3 is not None
        out3 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j3,
            worker_id="wc-3",
            claimed_attempt=j3.attempts,
            queue_wait_ms=0,
        )
        assert out3.sources_ok == 1 and out3.cache_hits == 0 and fetch_count == 2

        # 4. Re-running item 3 with force_refetch=True bypasses cache and upserts cleanly
        async with session_factory() as s:
            await enqueue_or_merge_research_job(
                s,
                item_id=iid3,
                feed_id=fid3,
                trigger_reason="user_request",
                force_refetch=True,
                priority=10,
            )
            await s.commit()
        async with session_factory() as s:
            j3b = await claim_next_job(s, worker_id="wc-3b", job_types=("mini_research",))
            await s.commit()
        assert j3b is not None
        out3b = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j3b,
            worker_id="wc-3b",
            claimed_attempt=j3b.attempts,
            queue_wait_ms=0,
        )
        assert out3b.sources_ok == 1 and out3b.cache_hits == 0 and fetch_count == 3
        async with session_factory() as s:
            rows3 = (
                (await s.execute(sa.select(ResearchSource).where(ResearchSource.item_id == iid3)))
                .scalars()
                .all()
            )
            assert len(rows3) == 1


# ---------------------------------------------------------------------------
# 1f-T13: CLI (research run, settings set research_*, restore-drill.sh parity)
# ---------------------------------------------------------------------------


async def test_1f_t13_cli_research_settings_and_restore_drill_parity(
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1f-T13: smartrss research run, settings set/get research_*, restore-drill DRILL_TABLES."""
    from smartrss.config import get_settings

    monkeypatch.setenv("DATABASE_URL", test_db_url)
    get_settings.cache_clear()
    drill_text = (REPO_ROOT / "scripts" / "restore-drill.sh").read_text(encoding="utf-8")
    assert "research_sources" in drill_text

    async with session_factory() as s:
        _fid, iid = await _seed_item(
            s,
            feed_url="https://cli1f.example.org/rss",
            item_url="https://cli1f.example.org/post",
            guid="cli1f-1",
        )

    runner = CliRunner()
    res_set = await asyncio.to_thread(
        runner.invoke, cli_app, ["settings", "set", "research_max_pdf_pages", "60"]
    )
    assert res_set.exit_code == 0, res_set.output

    res_get = await asyncio.to_thread(runner.invoke, cli_app, ["settings", "get"])
    assert res_get.exit_code == 0, res_get.output
    assert '"research_max_pdf_pages": 60' in res_get.output

    res_run = await asyncio.to_thread(
        runner.invoke, cli_app, ["research", "run", str(iid), "--include-pdfs", "--json"]
    )
    assert res_run.exit_code == 0, res_run.output
    assert '"status": "queued"' in res_run.output
    assert '"include_pdfs": true' in res_run.output


# ---------------------------------------------------------------------------
# Additional Mini-Research Stage Coverage: Error Paths, Media Types, Hop-2,
# Dig-Deeper Empty-Links Fallback, Global Kill-Switch Step 1, Dead-Letter Guards
# ---------------------------------------------------------------------------


async def test_1f_mini_research_error_paths_media_types_hop2_and_dig_deeper_fallback(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Exercise Step 1 skips, HTTP/SSRF/media errors, text/plain, Hop-2, Dig Deeper fallback."""
    pdf_bytes = _make_sample_pdf(
        "Hop-2 PDF paper results showing 3.1x throughput improvement. " * 6,
        title="Hop-2 Benchmark Paper",
    )
    plain_long = "Plain text specification paragraph with key benchmark details.\n" * 600
    hop1_html = (
        "<html><head><title>Project Landing Page</title></head><body><main><article>"
        "<p>This official project page introduces our inference kernel and points to the "
        "primary arXiv preprint for full evaluation details across GPUs.</p>"
        "<p><a href='https://arxiv.org/abs/2509.12345'>Read the full paper on arXiv</a></p>"
        "</article></main></body></html>"
    )
    fallback_item_html = (
        "<html><head><title>Blog Summary</title></head><body><main><article>"
        "<p>A quick summary of the new open-weights release with a link to the primary paper.</p>"
        "<p><a href='https://arxiv.org/abs/2509.54321'>Primary Paper</a></p>"
        "</article></main></body></html>"
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "paywall.example.org" in url:
            return httpx.Response(
                403, headers={"Content-Type": "text/html"}, stream=_BytesStream(b"Denied")
            )
        if "missing.example.org" in url:
            return httpx.Response(
                404, headers={"Content-Type": "text/html"}, stream=_BytesStream(b"Not Found")
            )
        if "flaky.example.org" in url:
            return httpx.Response(
                503, headers={"Content-Type": "text/html"}, stream=_BytesStream(b"Busy")
            )
        if "wrongtype.example.org" in url:
            return httpx.Response(
                200, headers={"Content-Type": "image/png"}, stream=_BytesStream(b"\x89PNG\r\n")
            )
        if "plain-ok.example.org" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/plain; charset=utf-8"},
                stream=_BytesStream(plain_long.encode("utf-8")),
            )
        if "plain-empty.example.org" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/plain; charset=bogus-enc"},
                stream=_BytesStream(b"   \x00\n  "),
            )
        if "surprise-pdf.example.org" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_BytesStream(pdf_bytes),
            )
        if "corrupt-pdf.example.org" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_BytesStream(b"%PDF-1.4\ncorrupted-garbage-not-a-valid-xref"),
            )
        if "empty-html.example.org" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(b"<html><head><title>Blank</title></head><body></body></html>"),
            )
        if "hop1-project.example.org" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(hop1_html.encode("utf-8")),
            )
        if "2509.12345.pdf" in url or "2509.54321.pdf" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_BytesStream(pdf_bytes),
            )
        if "dig-deeper-source.example.org" in url:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=_BytesStream(fallback_item_html.encode("utf-8")),
            )
        return httpx.Response(404, content=b"unmatched")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as http_client:
        # 1. job.item_id is None -> skipped
        dummy_job = Job(
            id=999999,
            job_type="mini_research",
            dedupe_key="item:none",
            item_id=None,
            status="running",
            priority=50,
            attempts=1,
            max_attempts=2,
            payload={},
        )
        out_none = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=dummy_job,
            worker_id="w-none",
            claimed_attempt=1,
            queue_wait_ms=0,
        )
        assert out_none.metric_status == "skipped" and not out_none.completed_atomically

        # 2. Missing item row at Step 1 (deleted after claim) -> returns skipped + lease_lost
        async with session_factory() as s:
            fid_del, iid_del = await _seed_item(
                s,
                feed_url="https://deleteditem.example.org/rss",
                item_url="https://deleteditem.example.org/post",
                guid="del-1",
                research_policy={
                    "enabled": True,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                },
            )
            await enqueue_or_merge_research_job(
                s, item_id=iid_del, feed_id=fid_del, trigger_reason="heuristic"
            )
            await s.commit()
        async with session_factory() as s:
            j_miss = await claim_next_job(s, worker_id="w-miss", job_types=("mini_research",))
            await s.commit()
        assert j_miss is not None
        async with session_factory() as s:
            with bypass_sync_guard():
                await s.execute(sa.delete(Item).where(Item.id == iid_del))
            await s.commit()
        out_miss = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_miss,
            worker_id="w-miss",
            claimed_attempt=j_miss.attempts,
            queue_wait_ms=0,
        )
        assert out_miss.metric_status == "skipped" and not out_miss.lease_lost

        # 3. Global research_enabled=False at Step 1 -> short-circuit skipped + chains enrich_item
        async with session_factory() as s:
            fid_off, iid_off = await _seed_item(
                s,
                feed_url="https://offstep1.example.org/rss",
                item_url="https://offstep1.example.org/post",
                guid="offstep1-1",
                research_policy={
                    "enabled": True,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                },
            )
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
            await enqueue_or_merge_research_job(
                s, item_id=iid_off, feed_id=fid_off, trigger_reason="feed_policy"
            )
            await s.commit()
        async with session_factory() as s:
            j_off = await claim_next_job(s, worker_id="w-off", job_types=("mini_research",))
            await s.commit()
        assert j_off is not None
        out_off = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_off,
            worker_id="w-off",
            claimed_attempt=j_off.attempts,
            queue_wait_ms=0,
        )
        assert out_off.metric_status == "skipped"
        async with session_factory() as s:
            enr_off = (
                await s.execute(
                    sa.select(Job).where(Job.job_type == "enrich_item", Job.item_id == iid_off)
                )
            ).scalar_one_or_none()
            assert enr_off is not None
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

        # 4. Transient 503 retry (attempt 1 released, attempt 2 persists failed + chains enrich)
        async with session_factory() as s:
            fid_flaky, iid_flaky = await _seed_item(
                s,
                feed_url="https://flaky-feed.example.org/rss",
                item_url="https://flaky-feed.example.org/post",
                guid="flaky-1",
                research_policy={
                    "enabled": True,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                },
                extracted_links=[
                    {
                        "url": "https://flaky.example.org/paper-notes",
                        "anchor_text": "paper",
                        "context_snippet": "benchmark",
                    }
                ],
            )
            await enqueue_or_merge_research_job(
                s, item_id=iid_flaky, feed_id=fid_flaky, trigger_reason="feed_policy"
            )
            await s.commit()
        async with session_factory() as s:
            j_fl1 = await claim_next_job(s, worker_id="w-fl1", job_types=("mini_research",))
            await s.commit()
        assert j_fl1 is not None and j_fl1.attempts == 1
        out_fl1 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_fl1,
            worker_id="w-fl1",
            claimed_attempt=j_fl1.attempts,
            queue_wait_ms=0,
        )
        assert out_fl1.metric_status == "released" and not out_fl1.lease_lost
        # Move run_after to now so attempt 2 can claim immediately
        async with session_factory() as s:
            await s.execute(
                sa.update(Job)
                .where(Job.id == j_fl1.id)
                .values(run_after=datetime.now(UTC) - timedelta(seconds=1))
            )
            await s.commit()
        async with session_factory() as s:
            j_fl2 = await claim_next_job(s, worker_id="w-fl2", job_types=("mini_research",))
            await s.commit()
        assert j_fl2 is not None and j_fl2.attempts == 2
        out_fl2 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_fl2,
            worker_id="w-fl2",
            claimed_attempt=j_fl2.attempts,
            queue_wait_ms=0,
        )
        assert out_fl2.metric_status == "failed" and out_fl2.sources_failed == 1

        # 5. Guardrail + permanent failure + text/plain + surprise PDF + corrupt PDF + empty HTML
        async with session_factory() as s:
            settings_row = await s.get(AppSettings, 1)
            assert settings_row is not None
            settings_row.research_max_sources_per_item = 5
            await sync_log.record(
                s,
                [
                    SyncEvent(
                        "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                    )
                ],
            )
            fid_mix, iid_mix = await _seed_item(
                s,
                feed_url="https://mix.example.org/rss",
                item_url="https://mix.example.org/post",
                guid="mix-1",
                research_policy={
                    "enabled": True,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                },
                extracted_links=[
                    {
                        "url": "https://paywall.example.org/doc",
                        "anchor_text": "paper",
                        "context_snippet": "",
                    },
                    {
                        "url": "https://missing.example.org/doc",
                        "anchor_text": "paper",
                        "context_snippet": "",
                    },
                    {
                        "url": "https://wrongtype.example.org/doc",
                        "anchor_text": "paper",
                        "context_snippet": "",
                    },
                    {
                        "url": "https://plain-ok.example.org/spec",
                        "anchor_text": "paper",
                        "context_snippet": "",
                    },
                    {
                        "url": "https://surprise-pdf.example.org/view",
                        "anchor_text": "paper",
                        "context_snippet": "",
                    },
                ],
            )
            await enqueue_or_merge_research_job(
                s, item_id=iid_mix, feed_id=fid_mix, trigger_reason="feed_policy"
            )
            await s.commit()
        async with session_factory() as s:
            j_mix = await claim_next_job(s, worker_id="w-mix", job_types=("mini_research",))
            await s.commit()
        assert j_mix is not None
        out_mix = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_mix,
            worker_id="w-mix",
            claimed_attempt=j_mix.attempts,
            queue_wait_ms=0,
        )
        assert out_mix.sources_ok == 1  # plain-ok (truncated=True)
        assert out_mix.sources_skipped == 3  # 403 paywall + image/png + surprise-pdf
        assert out_mix.sources_failed == 1  # 404 missing

        # Corrupt PDF + empty plain text + empty HTML
        async with session_factory() as s:
            fid_bad, iid_bad = await _seed_item(
                s,
                feed_url="https://badparse.example.org/rss",
                item_url="https://badparse.example.org/post",
                guid="badparse-1",
                research_policy={
                    "enabled": True,
                    "fetch_pdfs": True,
                    "guidance": "",
                    "max_hops": 1,
                },
                extracted_links=[
                    {
                        "url": "https://corrupt-pdf.example.org/bad.pdf",
                        "anchor_text": "paper",
                        "context_snippet": "",
                    },
                    {
                        "url": "https://plain-empty.example.org/empty",
                        "anchor_text": "paper",
                        "context_snippet": "",
                    },
                    {
                        "url": "https://empty-html.example.org/page",
                        "anchor_text": "paper",
                        "context_snippet": "",
                    },
                ],
            )
            await enqueue_or_merge_research_job(
                s, item_id=iid_bad, feed_id=fid_bad, trigger_reason="feed_policy"
            )
            await s.commit()
        async with session_factory() as s:
            j_bad = await claim_next_job(s, worker_id="w-bad", job_types=("mini_research",))
            await s.commit()
        assert j_bad is not None
        out_bad = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_bad,
            worker_id="w-bad",
            claimed_attempt=j_bad.attempts,
            queue_wait_ms=0,
        )
        assert out_bad.metric_status == "failed" and out_bad.sources_failed == 3

        # 6. Hop-2 traversal (global cap=2, feed max_hops=2): HTML landing -> arXiv PDF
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
            fid_h2, iid_h2 = await _seed_item(
                s,
                feed_url="https://hop2feed.example.org/rss",
                item_url="https://hop2feed.example.org/post",
                guid="hop2-1",
                research_policy={
                    "enabled": True,
                    "fetch_pdfs": True,
                    "guidance": "",
                    "max_hops": 2,
                },
                extracted_links=[
                    {
                        "url": "https://hop1-project.example.org/release",
                        "anchor_text": "official project page",
                        "context_snippet": "benchmark release",
                    }
                ],
            )
            await enqueue_or_merge_research_job(
                s, item_id=iid_h2, feed_id=fid_h2, trigger_reason="feed_policy"
            )
            await s.commit()
        async with session_factory() as s:
            j_h2 = await claim_next_job(s, worker_id="w-h2", job_types=("mini_research",))
            await s.commit()
        assert j_h2 is not None
        out_h2 = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_h2,
            worker_id="w-h2",
            claimed_attempt=j_h2.attempts,
            queue_wait_ms=0,
        )
        assert out_h2.metric_status == "ok" and out_h2.sources_ok == 2
        async with session_factory() as s:
            h2_rows = (
                (
                    await s.execute(
                        sa.select(ResearchSource)
                        .where(ResearchSource.item_id == iid_h2)
                        .order_by(ResearchSource.hop_depth.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert [r.hop_depth for r in h2_rows] == [1, 2]
            assert h2_rows[1].source_type == "arxiv"

        # 7. Dig Deeper empty-links fallback (§4.4): fetches item_raw_url HTML, harvests arXiv link
        async with session_factory() as s:
            fid_dd, iid_dd = await _seed_item(
                s,
                feed_url="https://digdeeper.example.org/rss",
                item_url="https://dig-deeper-source.example.org/article",
                guid="dd-fallback-1",
                research_policy={
                    "enabled": False,
                    "fetch_pdfs": False,
                    "guidance": "",
                    "max_hops": 1,
                },
                extracted_links=[],
            )
            await enqueue_or_merge_research_job(
                s,
                item_id=iid_dd,
                feed_id=fid_dd,
                trigger_reason="user_request",
                force_refetch=True,
                include_pdfs_override=True,
                priority=10,
            )
            await s.commit()
        async with session_factory() as s:
            j_dd = await claim_next_job(s, worker_id="w-dd", job_types=("mini_research",))
            await s.commit()
        assert j_dd is not None
        out_dd = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_dd,
            worker_id="w-dd",
            claimed_attempt=j_dd.attempts,
            queue_wait_ms=0,
        )
        assert out_dd.metric_status == "ok" and out_dd.sources_ok == 1

        # 8. handle_reaped_research_dead_letter on missing item does not raise
        await handle_reaped_research_dead_letter(
            session_factory,
            uuid.uuid4(),
            "worker died",
            {"trigger_reason": "feed_policy"},
        )


async def test_1f_mini_research_chain_policy_timeout_and_midflight_pdf_toggle(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Cover F-05 chain_research_or_enrich, network timeout, and mid-flight fetch_pdfs flip."""
    from smartrss.db.models import Cluster

    async def timeout_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated upstream read timeout")

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    limiter = DomainRateLimiter(min_interval_seconds=0.0, per_host_min_intervals={"arxiv.org": 0.0})

    # 1. Exact-URL cluster duplicate policy checks in chain_research_or_enrich (F-05)
    now = datetime.now(UTC)
    cluster_id = uuid.uuid4()
    shared_item_url = "https://shared-story.example.org/launch"
    async with session_factory() as s:
        s.add(
            Cluster(
                id=cluster_id,
                representative_item_id=None,
                title="Shared Story",
                item_count=2,
                first_seen_at=now,
                last_seen_at=now,
            )
        )
        await sync_log.record(s, [SyncEvent("cluster", cluster_id, "upsert")])
        await s.commit()
        fid_a, iid_a = await _seed_item(
            s,
            feed_url="https://fa-f05.example.org/rss",
            item_url=shared_item_url,
            guid="f05-a",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
        )
        fid_b, iid_b = await _seed_item(
            s,
            feed_url="https://fb-f05.example.org/rss",
            item_url=shared_item_url,
            guid="f05-b",
            research_policy={"enabled": True, "fetch_pdfs": True, "guidance": "", "max_hops": 1},
        )
        item_a = await s.get(Item, iid_a)
        item_b = await s.get(Item, iid_b)
        feed_a = await s.get(Feed, fid_a)
        feed_b = await s.get(Feed, fid_b)
        assert item_a and item_b and feed_a and feed_b
        item_a.cluster_id = cluster_id
        item_a.fetched_at = now - timedelta(minutes=5)
        item_b.cluster_id = cluster_id
        item_b.fetched_at = now
        # Primary A has ok + pdf-blocked skipped_guardrail -> does NOT satisfy B
        s.add_all(
            [
                ResearchSource(
                    item_id=iid_a,
                    source_url="https://lab.example.org/post",
                    canonical_source_url="https://lab.example.org/post",
                    source_type="html",
                    trigger_reason="feed_policy",
                    fetch_status="ok",
                    hop_depth=1,
                    extracted_excerpt="Primary HTML notes",
                    content_fetched_at=now,
                ),
                ResearchSource(
                    item_id=iid_a,
                    source_url="https://arxiv.org/pdf/2509.00009.pdf",
                    canonical_source_url="https://arxiv.org/pdf/2509.00009.pdf",
                    source_type="arxiv",
                    trigger_reason="feed_policy",
                    fetch_status="skipped_guardrail",
                    hop_depth=1,
                    error_message='PDF fetching is disabled for this feed (enable "Fetch PDFs")',
                ),
            ]
        )
        await sync_log.record(
            s,
            [
                SyncEvent("cluster", cluster_id, "upsert"),
                SyncEvent("item", iid_a, "upsert"),
                SyncEvent("item", iid_b, "upsert"),
            ],
        )
        await s.flush()

        # Primary A already has ok research_sources -> routes directly to enrich_item
        jt_a, _ = await chain_research_or_enrich(s, item=item_a, feed=feed_a)
        assert jt_a == "enrich_item"

        # Duplicate B needs PDFs, primary A blocked PDF -> B runs mini_research (skip_inheritance)
        jt_b, jid_b = await chain_research_or_enrich(s, item=item_b, feed=feed_b)
        assert jt_b == "mini_research" and jid_b is not None
        jb_row = await s.get(Job, jid_b)
        assert jb_row is not None and jb_row.payload.get("skip_inheritance") is True
        jb_row.status = "done"

        # Now change feed_b to not require PDFs -> primary A satisfies B -> routes to enrich_item
        feed_b.research_policy = {
            "enabled": True,
            "fetch_pdfs": False,
            "guidance": "",
            "max_hops": 1,
        }
        await sync_log.record(s, [SyncEvent("feed", fid_b, "upsert")])
        jt_b2, _ = await chain_research_or_enrich(
            s, item=item_b, feed=feed_b, bump_existing=False, force_enrich=True
        )
        assert jt_b2 == "enrich_item"
        await s.commit()

    # 2. Network ReadTimeout triggers transient failure release (lines 552-553)
    async with session_factory() as s:
        fid_t, iid_t = await _seed_item(
            s,
            feed_url="https://timeout-feed.example.org/rss",
            item_url="https://timeout-feed.example.org/post",
            guid="to-1",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://slow.example.org/spec",
                    "anchor_text": "paper",
                    "context_snippet": "benchmark",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid_t, feed_id=fid_t, trigger_reason="feed_policy"
        )
        await s.commit()
    async with session_factory() as s:
        j_t = await claim_next_job(s, worker_id="w-to", job_types=("mini_research",))
        await s.commit()
    assert j_t is not None
    async with SafeHttpClient(
        policy, transport=httpx.MockTransport(timeout_handler)
    ) as http_client:
        out_t = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_t,
            worker_id="w-to",
            claimed_attempt=j_t.attempts,
            queue_wait_ms=0,
        )
    assert out_t.metric_status == "released"

    # 3. Mid-flight fetch_pdfs toggle ON after PDF was skipped_guardrail -> needs_rerun=True
    async with session_factory() as s:
        fid_flip, iid_flip = await _seed_item(
            s,
            feed_url="https://flip-pdf.example.org/rss",
            item_url="https://flip-pdf.example.org/post",
            guid="flip-1",
            research_policy={"enabled": True, "fetch_pdfs": False, "guidance": "", "max_hops": 1},
            extracted_links=[
                {
                    "url": "https://arxiv.org/pdf/2509.77777.pdf",
                    "anchor_text": "paper",
                    "context_snippet": "",
                }
            ],
        )
        await enqueue_or_merge_research_job(
            s, item_id=iid_flip, feed_id=fid_flip, trigger_reason="feed_policy"
        )
        await s.commit()
    async with session_factory() as s:
        j_flip = await claim_next_job(s, worker_id="w-flip", job_types=("mini_research",))
        await s.commit()
    assert j_flip is not None

    async def _flip_fetch_pdfs_on() -> None:
        async with session_factory() as s_inner:
            f_row = await s_inner.get(Feed, fid_flip)
            assert f_row is not None
            f_row.research_policy = {
                "enabled": True,
                "fetch_pdfs": True,
                "guidance": "",
                "max_hops": 1,
            }
            await sync_log.record(s_inner, [SyncEvent("feed", fid_flip, "upsert")])
            await s_inner.commit()

    async with SafeHttpClient(
        policy, transport=httpx.MockTransport(timeout_handler)
    ) as http_client:
        out_flip = await run_mini_research(
            session_factory,
            http_client,
            limiter,
            job=j_flip,
            worker_id="w-flip",
            claimed_attempt=j_flip.attempts,
            queue_wait_ms=0,
            on_after_step2_io=_flip_fetch_pdfs_on,
        )
    assert out_flip.rerun_enqueued is True
