"""Real-PostgreSQL integration tests for daemon pipeline run windows (DW-T04..DW-T18)."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import StubSafeHttpClient, make_rss_xml

from smartrss.api.app import create_app
from smartrss.config import Settings
from smartrss.db.models import (
    Feed,
    Item,
    ItemEnrichment,
    Job,
    ModelAbTrial,
    PipelineRun,
)
from smartrss.db.schema_version import SchemaVersionChecker, SchemaVersionStatus
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.domain.llm_catalog import canonical_model_name
from smartrss.jobs.locks import LOCK_REAPER, advisory_session_lock
from smartrss.jobs.metrics import (
    MAX_DURATION_MS,
    create_pipeline_run,
    finalize_pipeline_run_fenced,
    insert_finalized_pipeline_run,
    sweep_orphaned_window_runs,
)
from smartrss.jobs.queue import enqueue_job, reap_stale_leases
from smartrss.llm.adapter import (
    BorderlineConfirmResult,
    EmbeddingCallResult,
    EmbedHealthStatus,
    EnrichmentCallResult,
    LLMAdapter,
    LLMCallMetrics,
    LLMHealthStatus,
    LLMUnavailableError,
    LLMUnloadResult,
)
from smartrss.llm.schema import EnrichmentOutput, NormalizedTag
from smartrss.security.auth import create_pairing_code, redeem_pairing_code
from smartrss.security.safe_http import FetchResult
from smartrss.worker import runner as runner_mod
from smartrss.worker.llm_slot import LLMCircuitBreaker, run_llm_daemon_loop
from smartrss.worker.runner import (
    _RunCounters,
    run_worker_daemon,
    run_worker_once,
)
from smartrss.worker.stages.shadow_enrich_item import SHADOW_ENRICH_JOB_TYPE


class _FakeClock:
    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> None:
        self.current = self.current + delta


class _StubLLMAdapter(LLMAdapter):
    """Deterministic local-fixture LLM adapter supporting success and injected outages."""

    def __init__(
        self,
        settings: Settings,
        *,
        fail_chat: bool = False,
        fail_embed: bool = False,
        chat_delay_s: float = 0.0,
    ) -> None:
        super().__init__(settings)
        self.fail_chat = fail_chat
        self.fail_embed = fail_embed
        self.chat_delay_s = chat_delay_s
        self.chat_calls = 0
        self.embed_calls = 0

    @property
    def configured(self) -> bool:
        return True

    async def check_llm_health(
        self,
        *,
        force: bool = False,
        model: str | None = None,
        num_ctx: int | None = None,
    ) -> LLMHealthStatus:
        return LLMHealthStatus(
            configured=True,
            runtime="ollama",
            model_name=model or self.settings.llm_chat_model,
            status="unreachable" if self.fail_chat else "ok",
            available_models_count=1,
            checked_at=datetime.now(UTC),
            error="simulated chat outage" if self.fail_chat else None,
        )

    async def check_embed_health(self, *, force: bool = False) -> EmbedHealthStatus:
        return EmbedHealthStatus(
            configured=bool(self.settings.embed_configured),
            enabled=bool(self.settings.embed_configured),
            runtime="ollama",
            model_name=self.settings.llm_embed_model,
            status="unreachable" if self.fail_embed else "ok",
            checked_at=datetime.now(UTC),
            error="simulated embed outage" if self.fail_embed else None,
        )

    async def unload_models(self, models: Any = None) -> LLMUnloadResult:
        return LLMUnloadResult(attempted=True, unloaded_models=list(models or ()))

    async def enrich(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        num_ctx: int | None = None,
        thinking_mode: Any = None,
        estimated_prompt_tokens: int | None = None,
        estimated_system_tokens: int | None = None,
        include_research_context: bool = False,
    ) -> EnrichmentCallResult:
        if self.chat_delay_s > 0:
            await asyncio.sleep(self.chat_delay_s)
        self.chat_calls += 1
        if self.fail_chat:
            raise LLMUnavailableError("simulated chat outage")
        return EnrichmentCallResult(
            output=EnrichmentOutput(
                tldr="Deterministic summary.",
                takeaways=["Takeaway one.", "Takeaway two."],
                relevance_tier=4,
                relevance_rationale="Relevant technical content.",
                depth_type="deep-dive",
                tags=["postgres"],
            ),
            tags=[NormalizedTag(slug="postgres", display_name="Postgres")],
            metrics=LLMCallMetrics(
                model_name=model or self.settings.llm_chat_model,
                prompt_eval_ms=25,
                generation_ms=45,
                total_latency_ms=70,
                prompt_tokens=150,
                completion_tokens=60,
                tokens_per_sec=130.0,
            ),
        )

    async def embed(
        self,
        texts: list[str],
        *,
        model: str | None = None,
    ) -> EmbeddingCallResult:
        self.embed_calls += 1
        if self.fail_embed:
            raise LLMUnavailableError("simulated embed outage")
        return EmbeddingCallResult(
            vectors=[[0.1, 0.2, 0.3, 0.4] for _ in texts],
            dimensions=4,
            model_name=model or self.settings.llm_embed_model,
            latency_ms=15,
            prompt_tokens=20,
        )

    async def confirm_same_story(
        self,
        *,
        title_a: str,
        excerpt_a: str,
        title_b: str,
        excerpt_b: str,
        model: str | None = None,
        num_ctx: int | None = None,
        thinking_mode: str = "off",
    ) -> BorderlineConfirmResult:
        if self.fail_chat:
            raise LLMUnavailableError("simulated borderline chat outage")
        return BorderlineConfirmResult(
            same_story=False,
            reason="distinct stories",
            model_name=model or self.settings.llm_chat_model,
            latency_ms=20,
        )


def _dw_settings(
    *,
    window_minutes: int = 5,
    llm_base_url: str = "http://127.0.0.1:11434",
    embed_model: str = "nomic-embed-text:latest",
) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        WORKER_RUN_WINDOW_MINUTES=window_minutes,
        LLM_BASE_URL=llm_base_url,
        LLM_EMBED_MODEL=embed_model,
    )


async def _fetch_runs(session_factory: async_sessionmaker[AsyncSession]) -> list[PipelineRun]:
    async with session_factory() as s:
        return list(
            (
                await s.execute(
                    sa.select(PipelineRun).order_by(
                        PipelineRun.started_at.asc(), PipelineRun.id.asc()
                    )
                )
            )
            .scalars()
            .all()
        )


async def _seed_feed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    url: str = "https://dw.example.com/rss",
    title: str = "DW Feed",
    fetch_full_text: bool = True,
    due: bool = True,
) -> uuid.UUID:
    feed_id = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Feed(
                id=feed_id,
                feed_url=url,
                title=title,
                next_fetch_at=(
                    datetime.now(UTC) - timedelta(minutes=1)
                    if due
                    else datetime.now(UTC) + timedelta(hours=2)
                ),
                fetch_full_text=fetch_full_text,
            )
        )
        await s.flush()
        await sync_log.record(s, [SyncEvent("feed", feed_id, "upsert")])
        await s.commit()
    return feed_id


async def _wait_until(
    predicate: Any,
    *,
    max_wait: float = 5.0,
    interval: float = 0.03,
) -> None:
    deadline = asyncio.get_running_loop().time() + max_wait
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("Condition did not become true before timeout")


async def test_dw_t04_daemon_aligned_windows_counters_stages_and_idle_window(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """DW-T04: Startup partial window + full aligned window + idle completed window."""
    feed_id = await _seed_feed(
        session_factory,
        url="https://dw-t04.example.com/rss",
        fetch_full_text=True,
        due=True,
    )
    rss = make_rss_xml(
        "DW T04",
        [
            {
                "title": "Aligned Window Article",
                "link": "https://dw-t04.example.com/a1",
                "guid": "dw-t04-1",
                "summary": "Short summary.",
            }
        ],
    )
    article_html = (
        b"<!doctype html><html><head><title>Aligned Window Article</title></head>"
        b"<body><main><article><h1>Aligned Window Article</h1>"
        b"<p>PostgreSQL MVCC and write-ahead logging allow concurrent readers and writers "
        b"to proceed without blocking one another during heavy ingestion pipelines. "
        b"In this engineering deep dive we examine tuple visibility, vacuum freeze "
        b"horizons, and how bounded advisory locks coordinate background workers safely.</p>"
        b"<p>When operating a continuous daemon on a single LAN host, deterministic "
        b"checkpointing ensures operators can observe throughput, error rates, and "
        b"latency distributions across aligned UTC hour windows without requiring "
        b"external cron orchestration or additional database schema migrations.</p>"
        b"<p>Finally, graceful shutdown drains in-flight I/O and LLM inference jobs "
        b"within the container grace period before persisting the final window metrics.</p>"
        b"</article></main></body></html>"
    )

    def _fetch(url: str, _headers: dict[str, str]) -> FetchResult:
        if url.endswith("/rss"):
            return FetchResult(200, url, None, {}, rss, "application/rss+xml")
        return FetchResult(200, url, None, {}, article_html, "text/html")

    cfg = _dw_settings(window_minutes=5, embed_model="")
    adapter = _StubLLMAdapter(cfg)
    clock = _FakeClock(datetime(2026, 12, 20, 14, 2, 30, tzinfo=UTC))
    stop = asyncio.Event()

    daemon_task = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(_fetch),
            engine=db_engine,
            concurrency=2,
            poll_interval_seconds=0.05,
            idle_poll_seconds=0.05,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.05,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            llm_adapter=adapter,
            settings=cfg,
            now_fn=clock,
        )
    )

    async def _item_enriched() -> bool:
        async with session_factory() as s:
            cnt = (
                await s.execute(
                    sa.select(sa.func.count())
                    .select_from(ItemEnrichment)
                    .where(ItemEnrichment.is_current.is_(True))
                )
            ).scalar_one()
            return int(cnt) >= 1

    try:
        await _wait_until(_item_enriched)
        await _wait_until(lambda: _latest_run_enriched(session_factory, 1))

        # Advance to first UTC boundary (14:05:00) -> rolls over partial window 1 into window 2
        clock.current = datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC)

        async def _two_rows() -> bool:
            return len(await _fetch_runs(session_factory)) >= 2

        await _wait_until(_two_rows)

        # Advance to next boundary (14:10:00) with no new jobs -> idle window 2 completes with zeros
        clock.current = datetime(2026, 12, 20, 14, 10, 0, tzinfo=UTC)

        async def _three_rows() -> bool:
            return len(await _fetch_runs(session_factory)) >= 3

        await _wait_until(_three_rows)
    finally:
        stop.set()
        await daemon_task
        await adapter.aclose()

    runs = await _fetch_runs(session_factory)
    assert len(runs) == 3

    w1, w2, w3 = runs
    assert w1.trigger == "scheduler_window"
    assert w1.status == "completed"
    assert w1.started_at == datetime(2026, 12, 20, 14, 2, 30, tzinfo=UTC)
    assert w1.finished_at == datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC)
    assert w1.duration_ms == 150_000
    assert w1.feeds_polled == 1
    assert w1.items_polled == 1
    assert w1.items_extracted == 1
    assert w1.items_enriched == 1
    assert w1.total_llm_ms > 0
    assert w1.jobs_failed == 0
    assert {"poll_feed", "extract_content", "enrich_item"}.issubset(set(w1.stages))

    # Idle full aligned window (DW-Q2)
    assert w2.trigger == "scheduler_window"
    assert w2.status == "completed"
    assert w2.started_at == datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC)
    assert w2.finished_at == datetime(2026, 12, 20, 14, 10, 0, tzinfo=UTC)
    assert w2.duration_ms == 300_000
    assert w2.feeds_polled == 0
    assert w2.items_polled == 0
    assert w2.items_enriched == 0
    assert w2.stages == []
    assert w2.notes is None

    # Final partial window closed by shutdown
    assert w3.status == "partial"
    assert w3.notes == "worker_shutdown"
    assert feed_id is not None


async def test_dw_t05_checkpoint_updates_running_row_while_open(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """DW-T05: Periodic checkpoint updates counters, stages, and notes while finished_at is NULL."""
    await _seed_feed(
        session_factory,
        url="https://dw-t05.example.com/rss",
        fetch_full_text=False,
        due=True,
    )
    rss = make_rss_xml(
        "DW T05",
        [{"title": "Checkpoint Item", "link": "https://dw-t05.example.com/1", "guid": "cp-1"}],
    )
    cfg = _dw_settings(window_minutes=60, llm_base_url="", embed_model="")
    clock = _FakeClock(datetime(2026, 12, 20, 14, 10, 0, tzinfo=UTC))
    stop = asyncio.Event()

    daemon_task = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, rss, "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=0.05,
            idle_poll_seconds=0.05,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            settings=cfg,
            now_fn=clock,
        )
    )

    async def _checkpointed() -> bool:
        runs = await _fetch_runs(session_factory)
        return bool(runs and runs[0].items_polled == 1 and "poll_feed" in runs[0].stages)

    try:
        await _wait_until(_checkpointed)

        runs_live = await _fetch_runs(session_factory)
        assert len(runs_live) == 1
        live = runs_live[0]
        assert live.status == "running"
        assert live.finished_at is None
        assert live.duration_ms is None
        assert live.feeds_polled == 1
        assert live.items_polled == 1
        assert "poll_feed" in live.stages
    finally:
        stop.set()
        await daemon_task


async def test_dw_t06_shutdown_inflight_all_io_dead_and_tight_grace_timeout(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DW-T06: (a) clean stop waits for in-flight job; (b) all_io_dead -> failed/io_workers_dead;
    (c) slow job exceeding tight grace gets pre-drain checkpoint and bounded finalize."""
    # (a) Clean shutdown waits for in-flight job to complete and records its counters/stage
    feed_id = await _seed_feed(
        session_factory,
        url="https://dw-t06a.example.com/rss",
        fetch_full_text=False,
        due=False,
    )
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="poll_feed",
            dedupe_key=f"feed:{feed_id}",
            feed_id=feed_id,
            priority=10,
        )
        await s.commit()

    in_job_started = asyncio.Event()
    allow_job_finish = asyncio.Event()
    rss = make_rss_xml(
        "DW T06a",
        [{"title": "Inflight Item", "link": "https://dw-t06a.example.com/1", "guid": "inf-1"}],
    )

    class _BlockingHttp(StubSafeHttpClient):
        async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
            in_job_started.set()
            await allow_job_finish.wait()
            return FetchResult(200, url, None, {}, rss, "application/rss+xml")

    cfg = _dw_settings(window_minutes=60, llm_base_url="", embed_model="")
    clock = _FakeClock(datetime(2026, 12, 20, 14, 15, 0, tzinfo=UTC))
    stop = asyncio.Event()
    daemon_task = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            _BlockingHttp(lambda u, _h: FetchResult(200, u, None, {}, rss, "application/rss+xml")),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=60.0,  # no checkpoint before stop!
            shutdown_event=stop,
            shutdown_grace_seconds=3.0,
            settings=cfg,
            now_fn=clock,
        )
    )
    try:
        await asyncio.wait_for(in_job_started.wait(), timeout=3.0)
        stop.set()
        await asyncio.sleep(0.05)
        clock.advance(timedelta(seconds=5))
        allow_job_finish.set()
    finally:
        allow_job_finish.set()
        stop.set()
        await daemon_task

    runs = await _fetch_runs(session_factory)
    assert len(runs) == 1
    assert runs[0].status == "partial"
    assert runs[0].notes == "worker_shutdown"
    assert runs[0].items_polled == 1
    assert "poll_feed" in runs[0].stages

    # (b) all_io_dead -> status='failed' and note='io_workers_dead' (DW-03, Q-A)
    class _CrashIOChecker(SchemaVersionChecker):
        async def check(self, engine: AsyncEngine, *, force: bool = False) -> SchemaVersionStatus:
            if force:
                return SchemaVersionStatus(
                    status="ok",
                    current_revisions=("head",),
                    expected_revisions=("head",),
                )
            cur = asyncio.current_task()
            coro_name = cur.get_coro().__name__ if cur is not None else ""
            if coro_name == "_io_worker_loop":
                raise RuntimeError("boom in io worker")
            return SchemaVersionStatus(
                status="ok",
                current_revisions=("head",),
                expected_revisions=("head",),
            )

    with pytest.raises(RuntimeError, match="All daemon I/O worker tasks exited unexpectedly"):
        await run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, rss, "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.05,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=60.0,
            shutdown_event=asyncio.Event(),
            shutdown_grace_seconds=2.0,
            settings=cfg,
            schema_checker=_CrashIOChecker(),
            now_fn=_FakeClock(datetime(2026, 12, 20, 15, 0, 0, tzinfo=UTC)),
        )

    runs_after_crash = await _fetch_runs(session_factory)
    assert len(runs_after_crash) == 2
    crashed_run = runs_after_crash[-1]
    assert crashed_run.status == "failed"
    assert crashed_run.notes == "io_workers_dead"

    # (c) Slow job exceeding tight shutdown_grace_seconds gets pre-drain checkpoint + finalize
    feed_id_c = await _seed_feed(
        session_factory,
        url="https://dw-t06c.example.com/rss",
        fetch_full_text=False,
        due=False,
    )
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="poll_feed",
            dedupe_key=f"feed:{feed_id_c}",
            feed_id=feed_id_c,
            priority=10,
        )
        await s.commit()

    slow_started = asyncio.Event()

    class _SlowHttp(StubSafeHttpClient):
        async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
            slow_started.set()
            await asyncio.sleep(30.0)
            return FetchResult(200, url, None, {}, rss, "application/rss+xml")

    predrain_calls = 0
    orig_checkpoint = runner_mod.checkpoint_pipeline_run

    async def _spy_checkpoint(*args: Any, **kwargs: Any) -> bool:
        nonlocal predrain_calls
        predrain_calls += 1
        return await orig_checkpoint(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "checkpoint_pipeline_run", _spy_checkpoint)
    stop_c = asyncio.Event()
    t_start = asyncio.get_running_loop().time()
    daemon_c = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            _SlowHttp(lambda u, _h: FetchResult(200, u, None, {}, rss, "application/rss+xml")),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=60.0,
            shutdown_event=stop_c,
            shutdown_grace_seconds=0.15,
            settings=cfg,
            now_fn=_FakeClock(datetime(2026, 12, 20, 16, 0, 0, tzinfo=UTC)),
        )
    )
    try:
        await asyncio.wait_for(slow_started.wait(), timeout=3.0)
    finally:
        stop_c.set()
        await daemon_c
    elapsed_c = asyncio.get_running_loop().time() - t_start
    assert elapsed_c < 3.0
    assert predrain_calls >= 1

    runs_c = await _fetch_runs(session_factory)
    assert runs_c[-1].status == "partial"
    assert runs_c[-1].notes == "worker_shutdown"
    assert "poll_feed" in runs_c[-1].stages

    # (d) Pass-2 note (ii): shutdown finalize timeout logs warning cleanly without crashing
    async def _hanging_finalize(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(5.0)
        return None

    monkeypatch.setattr(runner_mod, "finalize_pipeline_run_fenced", _hanging_finalize)
    monkeypatch.setattr(runner_mod, "RUN_WINDOW_SHUTDOWN_FINALIZE_TIMEOUT_SECONDS", 0.05)
    stop_d = asyncio.Event()
    caplog.clear()
    with caplog.at_level("WARNING", logger="smartrss.worker.runner"):
        daemon_d = asyncio.create_task(
            run_worker_daemon(
                session_factory,
                StubSafeHttpClient(
                    lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
                ),
                engine=db_engine,
                concurrency=1,
                poll_interval_seconds=10.0,
                idle_poll_seconds=0.04,
                reaper_interval_seconds=10.0,
                run_window_checkpoint_seconds=60.0,
                shutdown_event=stop_d,
                shutdown_grace_seconds=1.0,
                settings=cfg,
                now_fn=_FakeClock(datetime(2026, 12, 20, 17, 0, 0, tzinfo=UTC)),
            )
        )
        try:
            await _wait_until(lambda: _has_n_runs(session_factory, len(runs_c) + 1))
        finally:
            stop_d.set()
            await daemon_d
    assert any("run_window_shutdown_finalize_timed_out" in r.message for r in caplog.records)


async def test_dw_t07_orphan_sweep_startup_sweep_lowered_w_run_once_and_savepoint_isolation(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DW-T07: Periodic sweep, run-once sweep (DW-Q3), startup sweep (Q-B, N-3), lowered W recovery,
    and savepoint isolation inside reap_stale_leases (DW-05)."""
    # (a) Periodic orphan sweep: stale > W+5 swept, fresh & cron_cli untouched
    async with session_factory() as s:
        stale_run = await create_pipeline_run(
            s,
            trigger="scheduler_window",
            stages=["poll_feed"],
            started_at=datetime.now(UTC) - timedelta(minutes=70),
            items_polled=4,
            notes="llm_breaker_open",
        )
        fresh_run = await create_pipeline_run(
            s,
            trigger="scheduler_window",
            stages=["poll_feed"],
            started_at=datetime.now(UTC) - timedelta(minutes=10),
        )
        cron_run = await create_pipeline_run(
            s,
            trigger="cron_cli",
            stages=["poll_feed"],
            started_at=datetime.now(UTC) - timedelta(minutes=90),
        )
        await s.commit()

    # run_worker_once sweeps orphaned daemon windows using WORKER_RUN_WINDOW_MINUTES (DW-Q3)
    cfg = _dw_settings(window_minutes=60, llm_base_url="", embed_model="")
    summary = await run_worker_once(
        db_engine,
        session_factory,
        StubSafeHttpClient(lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")),
        stage="poll",
        settings=cfg,
        install_signals=False,
    )
    assert summary.status == "completed"

    async with session_factory() as s:
        r_stale = await s.get(PipelineRun, stale_run.id)
        r_fresh = await s.get(PipelineRun, fresh_run.id)
        r_cron = await s.get(PipelineRun, cron_run.id)
        assert r_stale is not None
        assert r_stale.status == "failed"
        assert r_stale.finished_at is not None
        assert r_stale.duration_ms is not None and r_stale.duration_ms > 0
        assert r_stale.items_polled == 4
        assert r_stale.notes == "llm_breaker_open; worker_lost"
        assert r_fresh is not None and r_fresh.status == "running"
        assert r_cron is not None and r_cron.status == "running"

    # (b) Startup sweep (Q-B) + contested LOCK_REAPER retry (N-3) + Step C savepoint retry (note i)
    # Hold LOCK_REAPER during daemon startup so startup sweep defers, then fail the first Step C
    # startup-sweep attempt inside its savepoint (checkpoint must still commit, startup_sweep_done
    # stays False), then succeed on the next tick!
    orig_runner_sweep = runner_mod.sweep_orphaned_window_runs
    sweep_attempts = {"n": 0}

    async def _fail_once_then_sweep(*args: Any, **kwargs: Any) -> int:
        sweep_attempts["n"] += 1
        if sweep_attempts["n"] == 1:
            raise RuntimeError("injected Step C startup sweep failure")
        return await orig_runner_sweep(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "sweep_orphaned_window_runs", _fail_once_then_sweep)

    stop_b = asyncio.Event()
    daemon_b: asyncio.Task[None] | None = None
    caplog.clear()
    try:
        with caplog.at_level("ERROR", logger="smartrss.worker.runner"):
            async with advisory_session_lock(db_engine, LOCK_REAPER) as held:
                assert held is True
                daemon_b = asyncio.create_task(
                    run_worker_daemon(
                        session_factory,
                        StubSafeHttpClient(
                            lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
                        ),
                        engine=db_engine,
                        concurrency=1,
                        poll_interval_seconds=10.0,
                        idle_poll_seconds=0.04,
                        reaper_interval_seconds=10.0,
                        run_window_checkpoint_seconds=0.05,
                        shutdown_event=stop_b,
                        shutdown_grace_seconds=2.0,
                        settings=cfg,
                    )
                )

                # Wait until daemon opens its own running row while LOCK_REAPER is held
                async def _daemon_opened_second() -> bool:
                    async with session_factory() as s:
                        cnt = (
                            await s.execute(
                                sa.select(sa.func.count())
                                .select_from(PipelineRun)
                                .where(
                                    PipelineRun.trigger == "scheduler_window",
                                    PipelineRun.status == "running",
                                )
                            )
                        ).scalar_one()
                        return int(cnt) == 2

                await _wait_until(_daemon_opened_second)

            # Lock released: tick 1 fails inside savepoint & logs; tick 2 retries and closes r_fresh
            async def _fresh_swept() -> bool:
                async with session_factory() as s:
                    r = await s.get(PipelineRun, fresh_run.id)
                    return r is not None and r.status == "failed" and r.notes == "worker_lost"

            await _wait_until(_fresh_swept)
            assert sweep_attempts["n"] >= 2
            assert any(
                "Startup daemon run-window orphan sweep failed" in r.message for r in caplog.records
            )

        # Own daemon row is still running!
        async with session_factory() as s:
            own_running = (
                (
                    await s.execute(
                        sa.select(PipelineRun).where(
                            PipelineRun.trigger == "scheduler_window",
                            PipelineRun.status == "running",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(own_running) == 1
            own_run_id = own_running[0].id

        # (c) Lowered W: sweep live daemon row -> daemon detects rowcount=0 and reopens
        async with session_factory() as s:
            await s.execute(
                sa.update(PipelineRun)
                .where(PipelineRun.id == own_run_id)
                .values(started_at=datetime.now(UTC) - timedelta(minutes=20))
            )
            await s.commit()
        reap_lower = await reap_stale_leases(session_factory, run_window_minutes=5)
        assert reap_lower.orphaned_runs_swept == 1

        async def _reopened_new_row() -> bool:
            async with session_factory() as s:
                rows = (
                    (
                        await s.execute(
                            sa.select(PipelineRun).where(
                                PipelineRun.trigger == "scheduler_window",
                                PipelineRun.status == "running",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                return len(rows) == 1 and rows[0].id != own_run_id

        await _wait_until(_reopened_new_row)
    finally:
        stop_b.set()
        if daemon_b is not None:
            await daemon_b

    # (d) Savepoint isolation (DW-05): failing sweep never rolls back stale lease reaping
    async with session_factory() as s:
        stale_job = Job(
            job_type="expire_items",
            dedupe_key="dw-t07-savepoint",
            status="running",
            attempts=1,
            max_attempts=3,
            locked_by="dead:1",
            lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        s.add(stale_job)
        await s.commit()
        stale_job_id = stale_job.id

    import smartrss.jobs.queue as queue_mod

    async def _boom_sweep(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("injected telemetry sweep failure")

    monkeypatch.setattr(queue_mod, "sweep_orphaned_window_runs", _boom_sweep)
    res = await reap_stale_leases(session_factory, run_window_minutes=60)
    assert res.requeued_count == 1
    assert res.orphaned_runs_swept == 0
    async with session_factory() as s:
        j = await s.get(Job, stale_job_id)
        assert j is not None and j.status == "queued"


async def test_dw_t08_rollover_retry_and_multi_window_db_outage_fifo_flush(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DW-T08: Multi-window DB outage across 2 boundaries & >3 ticks each + concurrent reaper pass
    preserves all windows via bounded FIFO flush without worker_lost (DW-01, DW-01-F1, Q-C).
    (Single-tick rollover retry with checkpoint_failed=1 + snapshot.finished_at is covered in
    DW-T17; FIFO cap eviction is covered in test_dw_helpers_notes_status_and_pending_cap.)"""
    cfg = _dw_settings(window_minutes=5, llm_base_url="", embed_model="")
    clock = _FakeClock(datetime(2026, 12, 20, 14, 2, 0, tzinfo=UTC))
    stop = asyncio.Event()

    fail_telemetry = {"active": False, "attempts": 0}
    orig_finalize_fenced = runner_mod.finalize_pipeline_run_fenced
    orig_insert_finalized = runner_mod.insert_finalized_pipeline_run

    async def _flaky_finalize_fenced(*args: Any, **kwargs: Any) -> Any:
        if fail_telemetry["active"]:
            fail_telemetry["attempts"] += 1
            raise RuntimeError("simulated DB outage during finalize")
        return await orig_finalize_fenced(*args, **kwargs)

    async def _flaky_insert_finalized(*args: Any, **kwargs: Any) -> Any:
        if fail_telemetry["active"]:
            fail_telemetry["attempts"] += 1
            raise RuntimeError("simulated DB outage during insert_finalized")
        return await orig_insert_finalized(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "finalize_pipeline_run_fenced", _flaky_finalize_fenced)
    monkeypatch.setattr(runner_mod, "insert_finalized_pipeline_run", _flaky_insert_finalized)

    daemon_task = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=0.05,  # active reaper running concurrently!
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            settings=cfg,
            now_fn=clock,
        )
    )

    try:

        async def _initial_row_exists() -> bool:
            return len(await _fetch_runs(session_factory)) == 1

        await _wait_until(_initial_row_exists)
        w1_id = (await _fetch_runs(session_factory))[0].id

        # Make W1 old enough in DB (> W+5 min) so an unexcluded reaper would have swept it!
        async with session_factory() as s:
            await s.execute(
                sa.update(PipelineRun)
                .where(PipelineRun.id == w1_id)
                .values(started_at=datetime.now(UTC) - timedelta(minutes=20))
            )
            await s.commit()

        # Inject outage spanning TWO boundaries (14:05 and 14:10) and > 3 ticks after each!
        fail_telemetry["active"] = True
        clock.current = datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC)
        await _wait_until(lambda: asyncio.sleep(0, result=fail_telemetry["attempts"] >= 4))

        attempts_before_b2 = fail_telemetry["attempts"]
        clock.current = datetime(2026, 12, 20, 14, 10, 0, tzinfo=UTC)
        await _wait_until(
            lambda: asyncio.sleep(0, result=fail_telemetry["attempts"] >= attempts_before_b2 + 4)
        )

        # DB recovers at 14:12:00! Concurrent reaper must NOT sweep W1 (owned_run_ids excluded).
        clock.current = datetime(2026, 12, 20, 14, 12, 0, tzinfo=UTC)
        fail_telemetry["active"] = False

        async def _all_three_persisted() -> bool:
            return len(await _fetch_runs(session_factory)) >= 3

        await _wait_until(_all_three_persisted)
    finally:
        fail_telemetry["active"] = False
        stop.set()
        await daemon_task

    runs = await _fetch_runs(session_factory)
    assert len(runs) == 3

    r1 = next(r for r in runs if r.id == w1_id)
    assert r1.status == "completed"
    assert r1.finished_at == datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC)
    assert r1.notes is not None and "checkpoint_failed=" in r1.notes
    assert "worker_lost" not in r1.notes

    other_runs = [r for r in runs if r.id != w1_id]
    r2 = next(r for r in other_runs if r.started_at == datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC))
    r3 = next(
        r for r in other_runs if r.started_at == datetime(2026, 12, 20, 14, 10, 0, tzinfo=UTC)
    )

    # Window 2 (unpersisted during outage) was inserted+finalized with exact boundaries & note
    assert r2.status == "completed"
    assert r2.finished_at == datetime(2026, 12, 20, 14, 10, 0, tzinfo=UTC)
    assert r2.duration_ms == 300_000
    assert r2.notes is not None and "checkpoint_failed=" in r2.notes

    # Window 3 opened at 14:10 and finalized on stop
    assert r3.status == "partial"
    assert r3.notes == "worker_shutdown"


async def test_dw_t09_llm_chat_and_embed_breakers_mark_partial_with_note(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """DW-T09: chat_breaker or embed_breaker opening during window -> partial + llm_breaker_open."""
    # Part 1: chat_breaker opens during enrich_item
    feed_id = await _seed_feed(
        session_factory, url="https://dw-t09.example.com/rss", fetch_full_text=False, due=False
    )
    item_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with session_factory() as s:
        s.add(
            Item(
                id=item_id,
                feed_id=feed_id,
                guid="t09-1",
                raw_url="https://dw-t09.example.com/1",
                canonical_url="https://dw-t09.example.com/1",
                title="Breaker Test Article",
                raw_summary="Body text for breaker test.",
                fetched_at=now,
                extraction_status="fallback_rss",
                state="unread",
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await s.flush()
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_id}",
            feed_id=feed_id,
            item_id=item_id,
        )
        await sync_log.record(s, [SyncEvent("item", item_id, "upsert")])
        await s.commit()

    cfg = _dw_settings(window_minutes=5, embed_model="")
    adapter = _StubLLMAdapter(cfg, fail_chat=True)
    clock = _FakeClock(datetime(2026, 12, 20, 14, 1, 0, tzinfo=UTC))
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            llm_adapter=adapter,
            settings=cfg,
            now_fn=clock,
        )
    )

    try:
        await _wait_until(lambda: _latest_run_has_note(session_factory, "llm_breaker_open"))
        clock.current = datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC)
        await _wait_until(lambda: _has_n_runs(session_factory, 2))
    finally:
        stop.set()
        await daemon
        await adapter.aclose()

    runs = await _fetch_runs(session_factory)
    assert runs[0].status == "partial"
    assert runs[0].notes == "llm_breaker_open"

    # Part 2: embed_breaker opens inside cluster_item
    item_id2 = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Item(
                id=item_id2,
                feed_id=feed_id,
                guid="t09-2",
                raw_url="https://dw-t09.example.com/2",
                canonical_url="https://dw-t09.example.com/2",
                title="Embed Breaker Test Article",
                raw_summary="Body text for embed breaker test.",
                fetched_at=now,
                extraction_status="fallback_rss",
                state="unread",
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await s.flush()
        await enqueue_job(
            s,
            job_type="cluster_item",
            dedupe_key=f"item:{item_id2}",
            feed_id=feed_id,
            item_id=item_id2,
            payload={"chain_enrich": False},
        )
        await sync_log.record(s, [SyncEvent("item", item_id2, "upsert")])
        await s.commit()

    cfg2 = _dw_settings(window_minutes=5, embed_model="nomic-embed-text:latest")
    adapter2 = _StubLLMAdapter(cfg2, fail_embed=True)
    notes_set: set[str] = set()
    stages_set: set[str] = set()
    counters = _RunCounters()
    stop2 = asyncio.Event()
    llm_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter2,
            worker_id="test:llm:0",
            stop=stop2,
            settings=cfg2,
            breaker=LLMCircuitBreaker(),
            embed_breaker=LLMCircuitBreaker(),
            idle_poll_seconds=0.04,
            counters=counters,
            stages_seen=stages_set,
            notes=notes_set,
        )
    )
    try:
        await _wait_until(lambda: asyncio.sleep(0, result="llm_breaker_open" in notes_set))
    finally:
        stop2.set()
        await llm_task
        await adapter2.aclose()
    assert "llm_breaker_open" in notes_set
    assert "cluster_item" in stages_set


async def _has_n_runs(session_factory: async_sessionmaker[AsyncSession], n: int) -> bool:
    return len(await _fetch_runs(session_factory)) >= n


async def _latest_run_enriched(
    session_factory: async_sessionmaker[AsyncSession], min_enriched: int
) -> bool:
    runs = await _fetch_runs(session_factory)
    return bool(runs and runs[-1].items_enriched >= min_enriched)


async def _latest_run_has_note(
    session_factory: async_sessionmaker[AsyncSession], token: str
) -> bool:
    runs = await _fetch_runs(session_factory)
    return bool(runs and runs[-1].notes is not None and token in runs[-1].notes)


async def _job_is_done(session_factory: async_sessionmaker[AsyncSession], job_type: str) -> bool:
    async with session_factory() as s:
        row = (await s.execute(sa.select(Job).where(Job.job_type == job_type))).scalar_one_or_none()
        return row is not None and row.status == "done"


async def test_dw_t10_run_once_fatal_path_records_all_research_and_audio_counters(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DW-T10 (regression): run_worker_once fatal path records items_researched, audio_fetched,
    audio_transcribed, total_audio_gpu_ms, and notes on both pipeline_runs and RunOnceSummary."""
    feed_id = await _seed_feed(
        session_factory, url="https://dw-t10.example.com/rss", fetch_full_text=False, due=False
    )
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="poll_feed",
            dedupe_key=f"feed:{feed_id}",
            feed_id=feed_id,
            priority=10,
        )
        await s.commit()

    async def _populate_and_boom(
        session_factory: Any,
        http_client: Any,
        rate_limiter: Any,
        *,
        job: Any,
        worker_id: str,
        counters: _RunCounters | None = None,
        **kwargs: Any,
    ) -> None:
        if counters is not None:
            counters.items_researched += 3
            counters.audio_fetched += 2
            counters.audio_transcribed += 1
            counters.total_audio_gpu_ms += 4567
        raise RuntimeError("boom after audio and research")

    monkeypatch.setattr(runner_mod, "execute_claimed_job", _populate_and_boom)
    summary = await run_worker_once(
        db_engine,
        session_factory,
        StubSafeHttpClient(lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")),
        stage="poll",
        concurrency=1,
        install_signals=False,
    )
    assert summary.status == "failed"
    assert summary.exit_code == 1
    assert summary.items_researched == 3
    assert summary.audio_fetched == 2
    assert summary.audio_transcribed == 1
    assert summary.total_audio_gpu_ms == 4567
    assert summary.notes is not None and "boom after audio and research" in summary.notes

    runs = await _fetch_runs(session_factory)
    assert len(runs) == 1
    r = runs[0]
    assert r.status == "failed"
    assert r.items_researched == 3
    assert r.audio_fetched == 2
    assert r.audio_transcribed == 1
    assert r.total_audio_gpu_ms == 4567
    assert r.notes is not None and "boom after audio and research" in r.notes


async def test_dw_t11_system_health_returns_mixed_runs_ordered_with_running_row(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """DW-T11: GET /api/v1/system/health returns mixed scheduler_window & cron_cli rows ordered by
    started_at DESC, id DESC including a live running row."""
    t_base = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    async with session_factory() as s:
        r_cron = await insert_finalized_pipeline_run(
            s,
            trigger="cron_cli",
            status="completed",
            stages=["poll_feed"],
            started_at=t_base,
            finished_at=t_base + timedelta(seconds=12),
            items_polled=5,
        )
        r_win_done = await insert_finalized_pipeline_run(
            s,
            trigger="scheduler_window",
            status="completed",
            stages=["poll_feed", "enrich_item"],
            started_at=t_base + timedelta(hours=1),
            finished_at=t_base + timedelta(hours=2),
            items_polled=10,
            items_enriched=9,
        )
        r_win_running = await create_pipeline_run(
            s,
            trigger="scheduler_window",
            stages=["poll_feed"],
            started_at=t_base + timedelta(hours=2),
            items_polled=2,
        )
        created_code = await create_pairing_code(s, device_name="Health Test", platform="ubuntu")
        redeemed = await redeem_pairing_code(
            s, raw_code=created_code.code, device_name="Health Test", platform="ubuntu"
        )
        token = redeemed.bearer_token
        await s.commit()

    app = create_app(
        settings=_dw_settings(llm_base_url="", embed_model=""),
        engine=db_engine,
        session_factory=session_factory,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost:8080",
        headers={"Authorization": f"Bearer {token}", "Host": "localhost:8080"},
    ) as client:
        resp = await client.get("/api/v1/system/health")
        assert resp.status_code == 200
        runs = resp.json()["recent_runs"]
        assert len(runs) == 3
        assert runs[0]["id"] == str(r_win_running.id)
        assert runs[0]["trigger"] == "scheduler_window"
        assert runs[0]["status"] == "running"
        assert runs[0]["finished_at"] is None
        assert runs[0]["duration_ms"] is None
        assert runs[1]["id"] == str(r_win_done.id)  # type: ignore[union-attr]
        assert runs[2]["id"] == str(r_cron.id)  # type: ignore[union-attr]
        assert runs[2]["trigger"] == "cron_cli"


async def test_dw_t14_schema_behind_guard_and_startup_db_blip_resilience(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DW-T14: Daemon skips pipeline_runs while schema_behind, then opens on recovery;
    startup create_pipeline_run error does not crash daemon and next tick creates row with
    explicit window_started_at."""
    # Seed a prior crashed running row to verify startup sweep waits until schema is ready
    async with session_factory() as s:
        prior = await create_pipeline_run(
            s,
            trigger="scheduler_window",
            stages=["poll_feed"],
            started_at=datetime.now(UTC) - timedelta(minutes=2),
        )
        await s.commit()

    behind_flag = {"behind": True}

    class _ToggleChecker(SchemaVersionChecker):
        async def check(self, engine: AsyncEngine, *, force: bool = False) -> SchemaVersionStatus:
            return SchemaVersionStatus(
                status="behind" if behind_flag["behind"] else "ok",
                current_revisions=("0001",) if behind_flag["behind"] else ("head",),
                expected_revisions=("head",),
            )

    cfg = _dw_settings(window_minutes=5, llm_base_url="", embed_model="")
    clock = _FakeClock(datetime(2026, 12, 20, 14, 12, 0, tzinfo=UTC))
    t_clear = datetime(2026, 12, 20, 17, 47, 0, tzinfo=UTC)
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            settings=cfg,
            schema_checker=_ToggleChecker(),
            now_fn=clock,
        )
    )

    try:
        await asyncio.sleep(0.12)
        # RW-01: Advance clock across 43 five-minute boundaries while still behind
        clock.current = t_clear
        await asyncio.sleep(0.12)
        # While behind: prior row untouched, no new row created
        runs_behind = await _fetch_runs(session_factory)
        assert len(runs_behind) == 1
        assert runs_behind[0].id == prior.id and runs_behind[0].status == "running"

        # Now schema reaches head at 17:47 -> startup sweep closes prior row; no completed row
        # covers the 14:12..17:47 wait; first daemon row starts at t_clear (17:47)!
        behind_flag["behind"] = False
        await _wait_until(lambda: _has_n_runs(session_factory, 2))
    finally:
        stop.set()
        await daemon

    runs_after = await _fetch_runs(session_factory)
    assert len(runs_after) == 2
    r_prior = next(r for r in runs_after if r.id == prior.id)
    r_new = next(r for r in runs_after if r.id != prior.id)
    assert r_prior.status == "failed" and r_prior.notes == "worker_lost"
    assert not any(r.status == "completed" and r.started_at < t_clear for r in runs_after)
    assert r_new.started_at == t_clear
    assert r_new.status == "partial" and r_new.notes == "worker_shutdown"

    # Part 2: Startup create_pipeline_run failure doesn't crash daemon; Step C recovers cleanly
    orig_create = runner_mod.create_pipeline_run
    fail_once = {"remaining": 1}

    async def _fail_first_create(*args: Any, **kwargs: Any) -> Any:
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise RuntimeError("transient startup DB error")
        return await orig_create(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "create_pipeline_run", _fail_first_create)
    t_blip = datetime(2026, 12, 20, 15, 5, 0, tzinfo=UTC)
    stop2 = asyncio.Event()
    daemon2 = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop2,
            shutdown_grace_seconds=2.0,
            settings=cfg,
            now_fn=_FakeClock(t_blip),
        )
    )
    try:
        await _wait_until(lambda: _has_n_runs(session_factory, 3))
    finally:
        stop2.set()
        await daemon2
    runs_final = await _fetch_runs(session_factory)
    assert len(runs_final) == 3
    assert any(r.started_at == t_blip for r in runs_final)


async def test_dw_t15_int32_duration_clamp_and_fenced_finalize_protects_worker_lost(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """DW-T15: >30-day orphan row clamps duration_ms to MAX_DURATION_MS; fenced finalize does not
    overwrite a row already marked failed/worker_lost."""
    async with session_factory() as s:
        ancient = await create_pipeline_run(
            s,
            trigger="scheduler_window",
            stages=["poll_feed"],
            started_at=datetime.now(UTC) - timedelta(days=35),
        )
        await s.commit()

    async with session_factory() as s:
        swept = await sweep_orphaned_window_runs(s, window_minutes=60)
        await s.commit()
    assert swept == 1

    async with session_factory() as s:
        row = await s.get(PipelineRun, ancient.id)
        assert row is not None
        assert row.status == "failed"
        assert row.duration_ms == MAX_DURATION_MS
        assert row.notes == "worker_lost"

        # Fenced finalize must return None and leave status='failed' / notes='worker_lost' intact
        fenced = await finalize_pipeline_run_fenced(
            s,
            run_id=ancient.id,
            status="completed",
            stages=["poll_feed", "enrich_item"],
            items_polled=99,
            notes=None,
        )
        await s.commit()
        assert fenced is None
        row_after = await s.get(PipelineRun, ancient.id)
        assert row_after is not None
        assert row_after.status == "failed"
        assert row_after.notes == "worker_lost"
        assert row_after.items_polled == 0


async def test_dw_t16_post_rollover_llm_continuity_shadow_exclusion_and_carried_breaker(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """DW-T16: LLM jobs in Window 2 record stages & counters after rollover; shadow_enrich_item
    excluded from stages & counters; open chat_breaker carries llm_breaker_open into Window 2."""
    feed_id = await _seed_feed(
        session_factory, url="https://dw-t16.example.com/rss", fetch_full_text=False, due=False
    )
    now = datetime.now(UTC)
    item1_id = uuid.uuid4()
    item2_id = uuid.uuid4()
    async with session_factory() as s:
        for iid, guid in ((item1_id, "t16-1"), (item2_id, "t16-2")):
            s.add(
                Item(
                    id=iid,
                    feed_id=feed_id,
                    guid=guid,
                    raw_url=f"https://dw-t16.example.com/{guid}",
                    canonical_url=f"https://dw-t16.example.com/{guid}",
                    title=f"Item {guid}",
                    raw_summary="Body text for continuity test.",
                    fetched_at=now,
                    extraction_status="fallback_rss",
                    state="unread",
                    read_state_updated_at=now,
                    starred_updated_at=now,
                )
            )
        await s.flush()
        # Enqueue item1 in Window 1
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item1_id}",
            feed_id=feed_id,
            item_id=item1_id,
        )
        await sync_log.record(
            s, [SyncEvent("item", item1_id, "upsert"), SyncEvent("item", item2_id, "upsert")]
        )
        await s.commit()

    cfg = _dw_settings(window_minutes=5, embed_model="")
    adapter = _StubLLMAdapter(cfg)
    clock = _FakeClock(datetime(2026, 12, 20, 14, 1, 0, tzinfo=UTC))
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            llm_adapter=adapter,
            settings=cfg,
            now_fn=clock,
        )
    )

    try:
        await _wait_until(lambda: _latest_run_enriched(session_factory, 1))

        # Roll over into Window 2
        clock.current = datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC)
        await _wait_until(lambda: _has_n_runs(session_factory, 2))

        # Enqueue item2 in Window 2 -> must record in Window 2 (in-place container identity)
        async with session_factory() as s:
            await enqueue_job(
                s,
                job_type="enrich_item",
                dedupe_key=f"item:{item2_id}",
                feed_id=feed_id,
                item_id=item2_id,
            )
            await s.commit()

        await _wait_until(lambda: _latest_run_enriched(session_factory, 1))

        # Roll over into Window 3 while chat fails so breaker opens, then roll into Window 4
        adapter.fail_chat = True
        item3_id = uuid.uuid4()
        async with session_factory() as s:
            s.add(
                Item(
                    id=item3_id,
                    feed_id=feed_id,
                    guid="t16-3",
                    raw_url="https://dw-t16.example.com/t16-3",
                    canonical_url="https://dw-t16.example.com/t16-3",
                    title="Item t16-3",
                    raw_summary="Body text for carried breaker.",
                    fetched_at=now,
                    extraction_status="fallback_rss",
                    state="unread",
                    read_state_updated_at=now,
                    starred_updated_at=now,
                )
            )
            await s.flush()
            await sync_log.record(s, [SyncEvent("item", item3_id, "upsert")])
            await s.commit()

        clock.current = datetime(2026, 12, 20, 14, 10, 0, tzinfo=UTC)
        await _wait_until(lambda: _has_n_runs(session_factory, 3))

        async with session_factory() as s:
            await enqueue_job(
                s,
                job_type="enrich_item",
                dedupe_key=f"item:{item3_id}",
                feed_id=feed_id,
                item_id=item3_id,
            )
            await s.commit()

        await _wait_until(lambda: _latest_run_has_note(session_factory, "llm_breaker_open"))

        # Roll over to Window 4 (breaker still open in backoff -> Window 4 inherits note)
        clock.current = datetime(2026, 12, 20, 14, 15, 0, tzinfo=UTC)
        await _wait_until(lambda: _has_n_runs(session_factory, 4))
        clock.current = datetime(2026, 12, 20, 14, 20, 0, tzinfo=UTC)
        await _wait_until(lambda: _has_n_runs(session_factory, 5))
    finally:
        stop.set()
        await daemon
        await adapter.aclose()

    runs = await _fetch_runs(session_factory)
    assert len(runs) == 5
    w1, w2, w3, w4, _w5 = runs
    assert w1.items_enriched == 1 and "enrich_item" in w1.stages
    assert w2.items_enriched == 1 and "enrich_item" in w2.stages
    assert w3.status == "partial" and w3.notes == "llm_breaker_open"
    # Carried-over open breaker marks Window 4 partial / llm_breaker_open even with zero new calls!
    assert w4.status == "partial" and w4.notes == "llm_breaker_open"

    # Also verify shadow_enrich_item is excluded from BOTH stages_seen and counters (DW-D07)
    trial_id = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            ModelAbTrial(
                id=trial_id,
                name="DW T16 Shadow Isolation",
                status="active",
                baseline_model=canonical_model_name(cfg.llm_chat_model),
                baseline_num_ctx=cfg.llm_num_ctx,
                candidate_model="candidate:latest",
                candidate_num_ctx=cfg.llm_num_ctx,
                daily_shadow_quota=10,
                queue_pause_threshold=20,
                order_salt="salt",
            )
        )
        await s.flush()
        await enqueue_job(
            s,
            job_type=SHADOW_ENRICH_JOB_TYPE,
            dedupe_key=f"trial:{trial_id}:item:{item1_id}",
            feed_id=feed_id,
            item_id=item1_id,
            priority=120,
            payload={"trial_id": str(trial_id)},
        )
        # Clear pending enrich_item so prod LLM queue is empty and shadow is claimable
        await s.execute(sa.delete(Job).where(Job.job_type == "enrich_item"))
        await s.commit()

    shadow_adapter = _StubLLMAdapter(cfg, fail_chat=False)
    shadow_counters = _RunCounters()
    shadow_stages: set[str] = set()
    shadow_notes: set[str] = set()
    stop_sh = asyncio.Event()
    sh_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            shadow_adapter,
            worker_id="test:shadow:0",
            stop=stop_sh,
            settings=cfg,
            idle_poll_seconds=0.04,
            counters=shadow_counters,
            stages_seen=shadow_stages,
            notes=shadow_notes,
        )
    )
    try:
        await _wait_until(lambda: _job_is_done(session_factory, SHADOW_ENRICH_JOB_TYPE))
    finally:
        stop_sh.set()
        await sh_task
        await shadow_adapter.aclose()
    assert SHADOW_ENRICH_JOB_TYPE not in shadow_stages
    assert shadow_counters.items_enriched == 0
    assert shadow_counters.total_llm_ms == 0


async def test_dw_t17_real_clock_rollover_and_retry_recovery(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DW-T17: Real-clock (now_fn=None) path: server_default started_at + DB now() rollover
    gives R1.finished_at == R2.started_at; retry recovery preserves snapshot.finished_at."""
    # Force next_window_end to return now + 0.12s for the first two windows so real-clock rollovers
    # fire immediately without fake-clock injection!
    orig_next_window_end = runner_mod.next_window_end
    roll_count = {"n": 0}

    def _short_real_window_end(ts: datetime, window_minutes: int) -> datetime:
        roll_count["n"] += 1
        if roll_count["n"] <= 3:
            return ts + timedelta(milliseconds=120)
        return orig_next_window_end(ts, window_minutes)

    monkeypatch.setattr(runner_mod, "next_window_end", _short_real_window_end)

    # Inject 1 failure on the second rollover to test real-clock retry recovery too
    orig_fenced = runner_mod.finalize_pipeline_run_fenced
    fenced_calls = {"n": 0}

    async def _fail_second_rollover(*args: Any, **kwargs: Any) -> Any:
        fenced_calls["n"] += 1
        if fenced_calls["n"] == 2:
            raise RuntimeError("injected real-clock rollover blip")
        return await orig_fenced(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "finalize_pipeline_run_fenced", _fail_second_rollover)

    cfg = _dw_settings(window_minutes=60, llm_base_url="", embed_model="")
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.06,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            settings=cfg,
            now_fn=None,  # explicit real production clock path!
        )
    )

    try:
        await _wait_until(lambda: _has_n_runs(session_factory, 3), max_wait=5.0)
    finally:
        stop.set()
        await daemon

    runs = await _fetch_runs(session_factory)
    assert len(runs) >= 3
    r1, r2, r3 = runs[0], runs[1], runs[2]

    # Happy-path real-clock rollover: single DB transaction now() -> exact timestamp equality!
    assert r1.status == "completed"
    assert r1.finished_at is not None
    assert r1.finished_at == r2.started_at
    expected_ms = int((r1.finished_at - r1.started_at).total_seconds() * 1000)
    assert r1.duration_ms is not None and abs(r1.duration_ms - expected_ms) <= 2

    # Second rollover failed once and retried: records checkpoint_failed=1 and explicit boundaries
    assert r2.status == "completed"
    assert r2.notes == "checkpoint_failed=1"
    assert r2.finished_at is not None
    assert r2.finished_at == r3.started_at


async def test_dw_t18_cancelled_rollover_preserves_snapshot_and_idempotent_insert(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DW-T18: Rollover blocked on PG row lock & cancelled during shutdown still flushes snapshot
    onto old row; insert_finalized_pipeline_run is idempotent on repeated snapshot_id (N-1)."""
    # Part 1: Idempotent insert_finalized_pipeline_run (N-1)
    snap_id = uuid.uuid4()
    t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    async with session_factory() as s:
        first = await insert_finalized_pipeline_run(
            s,
            run_id=snap_id,
            trigger="scheduler_window",
            status="completed",
            stages=["poll_feed"],
            started_at=t0,
            finished_at=t1,
            items_polled=7,
        )
        second = await insert_finalized_pipeline_run(
            s,
            run_id=snap_id,
            trigger="scheduler_window",
            status="completed",
            stages=["poll_feed"],
            started_at=t0,
            finished_at=t1,
            items_polled=7,
        )
        await s.commit()
    assert first is not None and first.id == snap_id
    assert second is None

    # Part 2: Hold FOR UPDATE row lock on active running row so rollover blocks until cancelled
    feed_id = await _seed_feed(
        session_factory, url="https://dw-t18.example.com/rss", fetch_full_text=False, due=True
    )
    rss = make_rss_xml(
        "DW T18",
        [{"title": "Locked Rollover", "link": "https://dw-t18.example.com/1", "guid": "lock-1"}],
    )
    cfg = _dw_settings(window_minutes=5, llm_base_url="", embed_model="")
    clock = _FakeClock(datetime(2026, 12, 20, 14, 1, 0, tzinfo=UTC))
    stop = asyncio.Event()

    # Shorten aux-task stop timeout so cancellation fires rapidly while lock is held
    monkeypatch.setattr(runner_mod, "RUN_WINDOW_TASK_STOP_TIMEOUT_SECONDS", 0.15)
    monkeypatch.setattr(runner_mod, "RUN_WINDOW_TASK_CANCEL_TIMEOUT_SECONDS", 0.15)
    monkeypatch.setattr(runner_mod, "RUN_WINDOW_PREDRAIN_CHECKPOINT_TIMEOUT_SECONDS", 0.1)

    rollover_entered = asyncio.Event()
    orig_fenced = runner_mod.finalize_pipeline_run_fenced

    async def _spy_fenced(*args: Any, **kwargs: Any) -> Any:
        rollover_entered.set()
        return await orig_fenced(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "finalize_pipeline_run_fenced", _spy_fenced)

    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, rss, "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=0.05,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=0.4,
            settings=cfg,
            now_fn=clock,
        )
    )

    try:

        async def _polled_in_w1() -> bool:
            async with session_factory() as s:
                cnt = (
                    await s.execute(
                        sa.select(sa.func.count()).select_from(Item).where(Item.feed_id == feed_id)
                    )
                ).scalar_one()
                return int(cnt) == 1

        await _wait_until(_polled_in_w1)

        runs_now = await _fetch_runs(session_factory)
        active_run = next(r for r in runs_now if r.status == "running")

        # Hold FOR UPDATE row lock from a second connection, then trigger rollover and stop daemon
        async with db_engine.connect() as lock_conn:
            await lock_conn.execute(
                sa.text("SELECT id FROM pipeline_runs WHERE id = :rid FOR UPDATE"),
                {"rid": active_run.id},
            )
            clock.current = datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC)
            await asyncio.wait_for(rollover_entered.wait(), timeout=3.0)
            # Trigger shutdown while rollover tx blocks on lock_conn; wait past aux cancel (0.3s)
            stop.set()
            await asyncio.sleep(0.45)
            # Release lock so shutdown finalize can flush the preserved pending_finalizes snapshot!
            await lock_conn.rollback()
    finally:
        stop.set()
        await daemon

    async with session_factory() as s:
        old_row = await s.get(PipelineRun, active_run.id)
        assert old_row is not None
        assert old_row.status == "completed"
        assert old_row.items_polled == 1
        assert "poll_feed" in old_row.stages
        assert old_row.finished_at == datetime(2026, 12, 20, 14, 5, 0, tzinfo=UTC)
        assert old_row.notes is None


async def test_rw01_runtime_schema_behind_marks_active_window_partial_and_caps_end(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """RW-01 (runtime path): If schema turns behind while a window is already open, recovery
    marks that window partial/schema_behind capped at behind_since (never absorbing wait time as
    completed) and opens the fresh window at the clear time."""
    behind_flag = {"behind": False}

    class _ToggleChecker(SchemaVersionChecker):
        async def check(self, engine: AsyncEngine, *, force: bool = False) -> SchemaVersionStatus:
            return SchemaVersionStatus(
                status="behind" if behind_flag["behind"] else "ok",
                current_revisions=("0001",) if behind_flag["behind"] else ("head",),
                expected_revisions=("head",),
            )

    cfg = _dw_settings(window_minutes=5, llm_base_url="", embed_model="")
    t_start = datetime(2026, 12, 20, 14, 0, 0, tzinfo=UTC)
    t_behind = datetime(2026, 12, 20, 14, 2, 0, tzinfo=UTC)
    t_clear = datetime(2026, 12, 20, 17, 47, 0, tzinfo=UTC)
    clock = _FakeClock(t_start)
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            settings=cfg,
            schema_checker=_ToggleChecker(),
            now_fn=clock,
        )
    )
    try:
        await _wait_until(lambda: _has_n_runs(session_factory, 1))
        # Enter runtime schema_behind at 14:02, wait until loop observes it, then jump to 17:47
        clock.current = t_behind
        behind_flag["behind"] = True
        await asyncio.sleep(0.12)
        clock.current = t_clear
        await asyncio.sleep(0.12)
        # Clear schema_behind at 17:47 -> R1 finalizes partial/schema_behind at 14:02; R2 starts
        # at 17:47.
        behind_flag["behind"] = False
        await _wait_until(lambda: _has_n_runs(session_factory, 2))
    finally:
        stop.set()
        await daemon

    runs = await _fetch_runs(session_factory)
    assert len(runs) == 2
    r1, r2 = runs
    assert r1.started_at == t_start
    assert r1.finished_at == t_behind
    assert r1.duration_ms == 120_000
    assert r1.status == "partial"
    assert r1.notes == "schema_behind"
    assert r2.started_at == t_clear
    assert r2.status == "partial"
    assert r2.notes == "worker_shutdown"


async def test_rw02_a_live_checkpoint_failure_records_checkpoint_failed_and_survives(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RW-02(a): Live checkpoint_pipeline_run exception increments checkpoint_failures, leaves
    _run_window_loop alive, and surfaces checkpoint_failed=1 on the finalized window."""
    orig_checkpoint = runner_mod.checkpoint_pipeline_run
    cp_state = {"calls": 0, "succeeded_after_fail": False}

    async def _fail_once_checkpoint(*args: Any, **kwargs: Any) -> bool:
        cp_state["calls"] += 1
        if cp_state["calls"] == 1:
            raise RuntimeError("injected live checkpoint blip")
        res = await orig_checkpoint(*args, **kwargs)
        cp_state["succeeded_after_fail"] = True
        return res

    monkeypatch.setattr(runner_mod, "checkpoint_pipeline_run", _fail_once_checkpoint)
    cfg = _dw_settings(window_minutes=60, llm_base_url="", embed_model="")
    clock = _FakeClock(datetime(2026, 12, 20, 14, 10, 0, tzinfo=UTC))
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            settings=cfg,
            now_fn=clock,
        )
    )
    try:
        await _wait_until(lambda: asyncio.sleep(0, result=cp_state["succeeded_after_fail"]))
        await _wait_until(lambda: _latest_run_has_note(session_factory, "checkpoint_failed=1"))
    finally:
        stop.set()
        await daemon

    runs = await _fetch_runs(session_factory)
    assert len(runs) == 1
    assert runs[0].notes is not None
    assert "checkpoint_failed=1" in runs[0].notes
    assert "worker_shutdown" in runs[0].notes


async def test_rw02_b_step_c_late_insert_failure_retries_and_records_checkpoint_failed(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RW-02(b): After startup init fails, a Step C late-insert create_pipeline_run failure
    increments checkpoint_failures and a later tick creates the row with checkpoint_failed=1."""
    orig_create = runner_mod.create_pipeline_run
    attempts = {"n": 0}

    async def _fail_twice_create(*args: Any, **kwargs: Any) -> Any:
        attempts["n"] += 1
        # Call 1 = startup init, Call 2 = first Step C late insert, Call 3 = recovery tick
        if attempts["n"] <= 2:
            raise RuntimeError(f"injected create_pipeline_run failure #{attempts['n']}")
        return await orig_create(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "create_pipeline_run", _fail_twice_create)
    cfg = _dw_settings(window_minutes=60, llm_base_url="", embed_model="")
    t0 = datetime(2026, 12, 20, 14, 15, 0, tzinfo=UTC)
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            settings=cfg,
            now_fn=_FakeClock(t0),
        )
    )
    try:
        await _wait_until(lambda: _has_n_runs(session_factory, 1))
    finally:
        stop.set()
        await daemon

    assert attempts["n"] >= 3
    runs = await _fetch_runs(session_factory)
    assert len(runs) == 1
    assert runs[0].started_at == t0
    assert runs[0].notes is not None
    assert "checkpoint_failed=1" in runs[0].notes


async def test_rw02_c_reopen_after_sweep_carries_open_breaker_note(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RW-02(c): When checkpoint_pipeline_run returns False (row swept externally) while an LLM
    circuit breaker is open, the reopened row is created with llm_breaker_open immediately."""
    feed_id = await _seed_feed(
        session_factory,
        url="https://rw02c.example.com/rss",
        fetch_full_text=False,
        due=False,
    )
    item_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with session_factory() as s:
        s.add(
            Item(
                id=item_id,
                feed_id=feed_id,
                guid="rw02c-1",
                raw_url="https://rw02c.example.com/1",
                canonical_url="https://rw02c.example.com/1",
                title="Reopen Breaker Article",
                raw_summary="Body for reopen breaker test.",
                fetched_at=now,
                extraction_status="fallback_rss",
                state="unread",
                read_state_updated_at=now,
                starred_updated_at=now,
            )
        )
        await s.flush()
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_id}",
            feed_id=feed_id,
            item_id=item_id,
        )
        await sync_log.record(s, [SyncEvent("item", item_id, "upsert")])
        await s.commit()

    orig_create = runner_mod.create_pipeline_run
    created_notes: list[str | None] = []

    async def _spy_create(*args: Any, **kwargs: Any) -> Any:
        created_notes.append(kwargs.get("notes"))
        return await orig_create(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "create_pipeline_run", _spy_create)

    cfg = _dw_settings(window_minutes=60, embed_model="")
    adapter = _StubLLMAdapter(cfg, fail_chat=True)
    clock = _FakeClock(datetime(2026, 12, 20, 14, 10, 0, tzinfo=UTC))
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            llm_adapter=adapter,
            settings=cfg,
            now_fn=clock,
        )
    )
    try:
        # Wait until chat_breaker has opened and checkpointed into row 1
        await _wait_until(lambda: _latest_run_has_note(session_factory, "llm_breaker_open"))
        first_run_id = (await _fetch_runs(session_factory))[0].id

        # Externally sweep row 1 while chat_breaker is still open -> checkpoint returns False
        async with session_factory() as s:
            await s.execute(
                sa.update(PipelineRun)
                .where(PipelineRun.id == first_run_id)
                .values(status="failed", notes="worker_lost", finished_at=datetime.now(UTC))
            )
            await s.commit()

        # Advance clock slightly so reopened row has distinct started_at, wait for reopened row
        clock.advance(timedelta(seconds=30))
        await _wait_until(lambda: _has_n_runs(session_factory, 2))
    finally:
        stop.set()
        await daemon
        await adapter.aclose()

    assert len(created_notes) == 2
    assert created_notes[1] is not None and "llm_breaker_open" in created_notes[1]
    runs = await _fetch_runs(session_factory)
    assert len(runs) == 2
    reopened = next(r for r in runs if r.id != first_run_id)
    assert reopened.notes is not None
    assert "llm_breaker_open" in reopened.notes


async def test_rw02_d_inflight_fallback_release_and_timeout_bounded(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RW-02(d): When a cancelled worker slot fails to finish release within cancel-gather bound,
    Step 5 bounded in_flight fallback releases the job; if fallback also hangs, it times out with
    a warning within the bound."""
    rss = make_rss_xml("RW02d", [])
    cfg = _dw_settings(window_minutes=60, llm_base_url="", embed_model="")

    # Part 1: Slot cancel-handler hangs past cancel-gather timeout; Step 5 fallback releases job
    feed_id1 = await _seed_feed(
        session_factory, url="https://rw02d1.example.com/rss", fetch_full_text=False, due=False
    )
    async with session_factory() as s:
        job1 = await enqueue_job(
            s,
            job_type="poll_feed",
            dedupe_key=f"feed:{feed_id1}",
            feed_id=feed_id1,
            priority=10,
        )
        await s.commit()
        assert job1 is not None
        job1_id = job1

    started1 = asyncio.Event()
    unblock_slot_release = asyncio.Event()
    orig_release = runner_mod.release_job_on_shutdown
    release_calls = {"n": 0}

    async def _slow_first_release(*args: Any, **kwargs: Any) -> Any:
        release_calls["n"] += 1
        if release_calls["n"] == 1:
            await unblock_slot_release.wait()
        return await orig_release(*args, **kwargs)

    class _SlowHttp1(StubSafeHttpClient):
        async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
            started1.set()
            await asyncio.sleep(30.0)
            return FetchResult(200, url, None, {}, rss, "application/rss+xml")

    monkeypatch.setattr(runner_mod, "release_job_on_shutdown", _slow_first_release)
    monkeypatch.setattr(runner_mod, "RUN_WINDOW_CANCEL_GATHER_TIMEOUT_SECONDS", 0.05)

    stop1 = asyncio.Event()
    t0 = asyncio.get_running_loop().time()
    daemon1 = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            _SlowHttp1(lambda u, _h: FetchResult(200, u, None, {}, rss, "application/rss+xml")),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=60.0,
            shutdown_event=stop1,
            shutdown_grace_seconds=0.08,
            settings=cfg,
            now_fn=_FakeClock(datetime(2026, 12, 20, 14, 0, 0, tzinfo=UTC)),
        )
    )
    try:
        await asyncio.wait_for(started1.wait(), timeout=3.0)
        stop1.set()
        await daemon1
        elapsed1 = asyncio.get_running_loop().time() - t0
        assert elapsed1 < 3.0
        assert release_calls["n"] >= 2
        async with session_factory() as s:
            j1 = await s.get(Job, job1_id)
            assert j1 is not None
            assert j1.status == "queued"
    finally:
        unblock_slot_release.set()
        await asyncio.sleep(0.05)

    # Part 2: Step 5 fallback itself hangs -> times out within bound and logs warning
    feed_id2 = await _seed_feed(
        session_factory, url="https://rw02d2.example.com/rss", fetch_full_text=False, due=False
    )
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type="poll_feed",
            dedupe_key=f"feed:{feed_id2}",
            feed_id=feed_id2,
            priority=10,
        )
        await s.commit()

    started2 = asyncio.Event()
    unblock_all_releases = asyncio.Event()

    async def _always_hang_release(*args: Any, **kwargs: Any) -> Any:
        await unblock_all_releases.wait()
        return await orig_release(*args, **kwargs)

    class _SlowHttp2(StubSafeHttpClient):
        async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
            started2.set()
            await asyncio.sleep(30.0)
            return FetchResult(200, url, None, {}, rss, "application/rss+xml")

    monkeypatch.setattr(runner_mod, "release_job_on_shutdown", _always_hang_release)
    monkeypatch.setattr(runner_mod, "RUN_WINDOW_INFLIGHT_RELEASE_TIMEOUT_SECONDS", 0.05)

    stop2 = asyncio.Event()
    caplog.clear()
    t1 = asyncio.get_running_loop().time()
    try:
        with caplog.at_level("WARNING", logger="smartrss.worker.runner"):
            daemon2 = asyncio.create_task(
                run_worker_daemon(
                    session_factory,
                    _SlowHttp2(
                        lambda u, _h: FetchResult(200, u, None, {}, rss, "application/rss+xml")
                    ),
                    engine=db_engine,
                    concurrency=1,
                    poll_interval_seconds=10.0,
                    idle_poll_seconds=0.04,
                    reaper_interval_seconds=10.0,
                    run_window_checkpoint_seconds=60.0,
                    shutdown_event=stop2,
                    shutdown_grace_seconds=0.08,
                    settings=cfg,
                    now_fn=_FakeClock(datetime(2026, 12, 20, 15, 0, 0, tzinfo=UTC)),
                )
            )
            await asyncio.wait_for(started2.wait(), timeout=3.0)
            stop2.set()
            await daemon2
        elapsed2 = asyncio.get_running_loop().time() - t1
        assert elapsed2 < 3.0
        assert any("Timed out releasing" in r.message for r in caplog.records)
    finally:
        unblock_all_releases.set()
        await asyncio.sleep(0.05)

    # Part 3: LLM slot cancellation where _release_claimed_job fails leaves in_flight populated
    import smartrss.worker.llm_slot as llm_slot_mod

    llm_item_id = uuid.uuid4()
    now_llm = datetime.now(UTC)
    async with session_factory() as s:
        s.add(
            Item(
                id=llm_item_id,
                feed_id=feed_id1,
                guid="rw02d-llm",
                raw_url="https://rw02d1.example.com/llm",
                canonical_url="https://rw02d1.example.com/llm",
                title="LLM Cancel Inflight Item",
                raw_summary="Body text for llm cancel test.",
                fetched_at=now_llm,
                extraction_status="fallback_rss",
                state="unread",
                read_state_updated_at=now_llm,
                starred_updated_at=now_llm,
            )
        )
        await s.flush()
        llm_job_id = await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{llm_item_id}",
            feed_id=feed_id1,
            item_id=llm_item_id,
        )
        await sync_log.record(s, [SyncEvent("item", llm_item_id, "upsert")])
        await s.commit()
    assert llm_job_id is not None

    llm_started = asyncio.Event()

    class _SlowLLMAdapter(_StubLLMAdapter):
        async def enrich(self, *args: Any, **kwargs: Any) -> Any:
            llm_started.set()
            await asyncio.sleep(30.0)
            return await super().enrich(*args, **kwargs)

    async def _fail_llm_release(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("transient DB error releasing llm job")

    monkeypatch.setattr(llm_slot_mod, "_release_claimed_job", _fail_llm_release)
    cfg_llm = _dw_settings(window_minutes=60, embed_model="")
    slow_llm_adapter = _SlowLLMAdapter(cfg_llm)
    llm_in_flight: dict[str, tuple[int, int]] = {}
    llm_stop = asyncio.Event()
    llm_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            slow_llm_adapter,
            worker_id="test:llm:cancel",
            stop=llm_stop,
            settings=cfg_llm,
            in_flight=llm_in_flight,
            idle_poll_seconds=0.04,
        )
    )
    try:
        await asyncio.wait_for(llm_started.wait(), timeout=3.0)
        llm_stop.set()
        llm_task.cancel()
        await asyncio.wait_for(llm_task, timeout=3.0)
        assert llm_in_flight == {"test:llm:cancel": (llm_job_id, 1)}
    finally:
        llm_stop.set()
        if not llm_task.done():
            llm_task.cancel()
            with contextlib.suppress(BaseException):
                await llm_task
        await slow_llm_adapter.aclose()


async def test_rw02_e_loop_level_exception_survival_and_shutdown_finalize_exception(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RW-02(e): (1) Transient loop-level exception inside _run_window_loop (L1) is logged and
    the loop survives to checkpoint/roll over; (2) generic Exception from _finalize_on_shutdown is
    caught and logged cleanly without crashing daemon teardown."""
    # (1) Loop-level L1 exception survival
    failed_once = {"done": False}
    recovered = {"ok": False}

    class _FlakyWindowChecker(SchemaVersionChecker):
        async def check(self, engine: AsyncEngine, *, force: bool = False) -> SchemaVersionStatus:
            if not force:
                cur = asyncio.current_task()
                coro_name = cur.get_coro().__name__ if cur is not None else ""
                if coro_name == "_run_window_loop":
                    if not failed_once["done"]:
                        failed_once["done"] = True
                        raise RuntimeError("injected outer loop checker blip")
                    recovered["ok"] = True
            return SchemaVersionStatus(
                status="ok",
                current_revisions=("head",),
                expected_revisions=("head",),
            )

    cfg = _dw_settings(window_minutes=60, llm_base_url="", embed_model="")
    stop1 = asyncio.Event()
    caplog.clear()
    with caplog.at_level("WARNING", logger="smartrss.worker.runner"):
        daemon1 = asyncio.create_task(
            run_worker_daemon(
                session_factory,
                StubSafeHttpClient(
                    lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
                ),
                engine=db_engine,
                concurrency=1,
                poll_interval_seconds=10.0,
                idle_poll_seconds=0.04,
                reaper_interval_seconds=10.0,
                run_window_checkpoint_seconds=0.04,
                shutdown_event=stop1,
                shutdown_grace_seconds=2.0,
                settings=cfg,
                schema_checker=_FlakyWindowChecker(),
                now_fn=_FakeClock(datetime(2026, 12, 20, 14, 0, 0, tzinfo=UTC)),
            )
        )
        try:
            await _wait_until(lambda: asyncio.sleep(0, result=recovered["ok"]))
        finally:
            stop1.set()
            await daemon1
    assert any(
        "Transient error in run-window loop; continuing (L1)" in r.message for r in caplog.records
    )

    # (2) Generic Exception in _finalize_on_shutdown logs warning cleanly
    async def _boom_finalize(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected DB error on shutdown finalize")

    monkeypatch.setattr(runner_mod, "finalize_pipeline_run_fenced", _boom_finalize)
    stop2 = asyncio.Event()
    caplog.clear()
    with caplog.at_level("WARNING", logger="smartrss.worker.runner"):
        daemon2 = asyncio.create_task(
            run_worker_daemon(
                session_factory,
                StubSafeHttpClient(
                    lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
                ),
                engine=db_engine,
                concurrency=1,
                poll_interval_seconds=10.0,
                idle_poll_seconds=0.04,
                reaper_interval_seconds=10.0,
                run_window_checkpoint_seconds=60.0,
                shutdown_event=stop2,
                shutdown_grace_seconds=1.0,
                settings=cfg,
                now_fn=_FakeClock(datetime(2026, 12, 20, 15, 0, 0, tzinfo=UTC)),
            )
        )
        try:
            await _wait_until(lambda: _has_n_runs(session_factory, 2))
        finally:
            stop2.set()
            await daemon2
    assert any(
        "Failed finalizing daemon run window on shutdown" in r.message for r in caplog.records
    )


async def test_rw01_f1_real_clock_schema_behind_caps_finished_at_and_carries_breaker(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RW-01-F1 (real clock, now_fn=None): When schema_behind interrupts an active window across
    its boundary on the real production clock, Step B must NOT take is_happy_path DB now() — R1
    must finalize with finished_at capped at/before behind_since, and R2 must carry
    llm_breaker_open immediately when an LLM breaker is open."""
    feed_id = await _seed_feed(
        session_factory,
        url="https://rw01f1.example.com/rss",
        fetch_full_text=False,
        due=False,
    )
    item_id = uuid.uuid4()
    now_seed = datetime.now(UTC)
    async with session_factory() as s:
        s.add(
            Item(
                id=item_id,
                feed_id=feed_id,
                guid="rw01f1-1",
                raw_url="https://rw01f1.example.com/1",
                canonical_url="https://rw01f1.example.com/1",
                title="Real-Clock Schema Behind Item",
                raw_summary="Body text for real-clock schema_behind test.",
                fetched_at=now_seed,
                extraction_status="fallback_rss",
                state="unread",
                read_state_updated_at=now_seed,
                starred_updated_at=now_seed,
            )
        )
        await s.flush()
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_id}",
            feed_id=feed_id,
            item_id=item_id,
        )
        await sync_log.record(s, [SyncEvent("item", item_id, "upsert")])
        await s.commit()

    orig_next_window_end = runner_mod.next_window_end
    next_end_calls = {"n": 0}

    def _short_first_window_end(now: datetime, window_minutes: int) -> datetime:
        next_end_calls["n"] += 1
        if next_end_calls["n"] == 1:
            return now + timedelta(milliseconds=600)
        return orig_next_window_end(now, window_minutes)

    orig_create = runner_mod.create_pipeline_run
    created_notes: list[str | None] = []

    async def _spy_create(*args: Any, **kwargs: Any) -> Any:
        created_notes.append(kwargs.get("notes"))
        return await orig_create(*args, **kwargs)

    behind_flag = {"behind": False}
    behind_observed = asyncio.Event()

    class _RealClockToggleChecker(SchemaVersionChecker):
        async def check(self, engine: AsyncEngine, *, force: bool = False) -> SchemaVersionStatus:
            is_behind = behind_flag["behind"]
            if is_behind and not force:
                cur = asyncio.current_task()
                if cur is not None and cur.get_coro().__name__ == "_run_window_loop":
                    behind_observed.set()
            return SchemaVersionStatus(
                status="behind" if is_behind else "ok",
                current_revisions=("0001",) if is_behind else ("head",),
                expected_revisions=("head",),
            )

    monkeypatch.setattr(runner_mod, "next_window_end", _short_first_window_end)
    monkeypatch.setattr(runner_mod, "create_pipeline_run", _spy_create)

    cfg = _dw_settings(window_minutes=60, embed_model="")
    adapter = _StubLLMAdapter(cfg, fail_chat=True)
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_worker_daemon(
            session_factory,
            StubSafeHttpClient(
                lambda u, _h: FetchResult(200, u, None, {}, b"", "application/rss+xml")
            ),
            engine=db_engine,
            concurrency=1,
            poll_interval_seconds=10.0,
            idle_poll_seconds=0.04,
            reaper_interval_seconds=10.0,
            run_window_checkpoint_seconds=0.04,
            shutdown_event=stop,
            shutdown_grace_seconds=2.0,
            llm_adapter=adapter,
            settings=cfg,
            schema_checker=_RealClockToggleChecker(),
            now_fn=None,  # real production clock path!
        )
    )

    try:
        # Wait for chat_breaker to open & checkpoint while still inside the 600ms Window 1
        await _wait_until(lambda: _latest_run_has_note(session_factory, "llm_breaker_open"))
        behind_flag["behind"] = True
        await asyncio.wait_for(behind_observed.wait(), timeout=2.0)
        t_went_behind = datetime.now(UTC)

        # Stay schema_behind across the 600ms window boundary for 1.2s
        await asyncio.sleep(1.2)
        t_clear = datetime.now(UTC)
        behind_flag["behind"] = False
        await _wait_until(lambda: _has_n_runs(session_factory, 2))
    finally:
        stop.set()
        await daemon
        await adapter.aclose()

    runs = await _fetch_runs(session_factory)
    assert len(runs) == 2
    r1, r2 = runs
    assert r1.status == "partial"
    assert r1.notes is not None and "schema_behind" in r1.notes
    assert r1.finished_at is not None
    # R1 must be capped at behind_since, NOT stamped with DB now() at t_clear!
    assert r1.finished_at <= t_went_behind + timedelta(milliseconds=150)
    assert (t_clear - r1.finished_at).total_seconds() >= 0.8
    assert r1.duration_ms is not None and r1.duration_ms < 800

    # R2 must carry llm_breaker_open immediately on creation across the schema_behind rollover
    assert len(created_notes) == 2
    assert created_notes[1] is not None and "llm_breaker_open" in created_notes[1]
    assert r2.notes is not None and "llm_breaker_open" in r2.notes
