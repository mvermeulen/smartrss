"""Real-PG integration tests for Milestone 1d enrichment pipeline & invariants (T06..T10d)."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import StubSafeHttpClient, make_alembic_config, make_rss_xml

from smartrss.api.app import create_app
from smartrss.config import Settings
from smartrss.db.engine import build_engine, build_sessionmaker
from smartrss.db.models import (
    AppSettings,
    Feed,
    InterestProfile,
    Item,
    ItemEnrichment,
    ItemTag,
    Job,
    PromptConfig,
    StageMetric,
    Tag,
)
from smartrss.db.sync_log import MissingSyncEventError, SyncEvent, sync_log
from smartrss.jobs.locks import LOCK_LLM_SLOT
from smartrss.jobs.queue import (
    claim_next_job,
    enqueue_job,
    fail_job,
    mark_running_job_rerun,
    reap_stale_leases,
    release_job_on_shutdown,
    release_job_without_attempt,
)
from smartrss.llm.adapter import (
    BorderlineConfirmResult,
    EmbeddingCallResult,
    EmbedHealthStatus,
    EnrichmentCallResult,
    EnrichmentParseError,
    InstalledModelsResult,
    InstalledRuntimeModel,
    LLMAdapter,
    LLMAuthError,
    LLMCallMetrics,
    LLMClientError,
    LLMHealthStatus,
    LLMModelNotFoundError,
    LLMResponseTooLargeError,
    LLMUnavailableError,
    LLMUnloadResult,
)
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    ensure_default_prompts,
)
from smartrss.llm.schema import EnrichmentOutput, NormalizedTag
from smartrss.security.safe_http import FetchResult
from smartrss.worker.llm_slot import (
    LLMCircuitBreaker,
    execute_enrich_job_with_breaker,
    run_llm_daemon_loop,
)
from smartrss.worker.runner import run_worker_once
from smartrss.worker.stages.enrich_item import mark_enrich_item_failed, run_enrich_item
from smartrss.worker.stages.extract_content import (
    DomainRateLimiter,
    _set_extraction_status,
    run_extract_content,
)
from smartrss.worker.stages.poll_feed import run_poll_feed


def make_test_item(
    feed_id: uuid.UUID,
    *,
    item_id: uuid.UUID | None = None,
    guid: str = "g1",
    url: str = "https://example.com/1",
    title: str = "Test Item",
    extracted_text: str | None = "Article body text.",
    extraction_status: str = "ok",
    state: str = "unread",
) -> Item:
    now = datetime.now(UTC)
    return Item(
        id=item_id or uuid.uuid4(),
        feed_id=feed_id,
        guid=guid,
        raw_url=url,
        canonical_url=url,
        title=title,
        fetched_at=now,
        extracted_text=extracted_text,
        extraction_status=extraction_status,
        state=state,
        read_state_updated_at=now,
        starred_updated_at=now,
    )


def _fake_call_result(
    *,
    tldr: str = "PostgreSQL MVCC overview.",
    tier: int = 4,
    model: str = "qwen3.5:35b-a3b-q8_0-ctx256k",
    tags: list[tuple[str, str]] | None = None,
) -> EnrichmentCallResult:
    tag_objs = [
        NormalizedTag(slug=s, display_name=d)
        for s, d in (tags or [("postgresql", "PostgreSQL"), ("databases", "Databases")])
    ]
    out = EnrichmentOutput(
        tldr=tldr,
        takeaways=["Key insight one.", "Key insight two."],
        tags=[t.slug for t in tag_objs],
        depth_type="deep-dive",
        relevance_tier=tier,
        relevance_rationale="Matches systems profile.",
    )
    metrics = LLMCallMetrics(
        model_name=model,
        prompt_eval_ms=600,
        generation_ms=1900,
        total_latency_ms=2500,
        prompt_tokens=320,
        completion_tokens=95,
        tokens_per_sec=50.0,
        parse_retries=0,
    )
    return EnrichmentCallResult(output=out, tags=tag_objs, metrics=metrics)


class FakeLLMAdapter(LLMAdapter):
    """Deterministic in-memory LLMAdapter for real-PG integration tests."""

    def __init__(
        self,
        handler: Any = None,
        *,
        health: LLMHealthStatus | None = None,
        configured: bool = True,
    ) -> None:
        settings = Settings(
            LLM_BASE_URL="http://127.0.0.1:11434" if configured else "",
            LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        )
        super().__init__(settings)
        self._handler = handler
        self._health = health or LLMHealthStatus(
            configured=configured,
            runtime="ollama",
            model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
            status="ok" if configured else "unconfigured",
            available_models_count=1 if configured else 0,
            checked_at=datetime.now(UTC),
            available_models=["qwen3.5:35b-a3b-q8_0-ctx256k"] if configured else [],
            error=None,
        )
        self.calls: list[tuple[list[dict[str, str]], str | None]] = []
        self.unload_calls: list[list[str]] = []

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
        self.calls.append((messages, model))
        if self._handler is None:
            return _fake_call_result(model=model or self._settings.llm_chat_model)
        res = self._handler(messages, model)
        if asyncio.iscoroutine(res):
            res = await res
        if isinstance(res, Exception):
            raise res
        return res

    async def check_llm_health(
        self,
        *,
        force: bool = False,
        model: str | None = None,
        num_ctx: int | None = None,
    ) -> LLMHealthStatus:
        return self._health

    async def list_installed_models(
        self,
        *,
        force: bool = False,
        allow_show_probes: bool = True,
        respect_refresh_cooldown: bool = False,
    ) -> InstalledModelsResult:
        if not self._health.configured:
            return InstalledModelsResult(
                models=[],
                server_n_ctx=self._health.server_n_ctx,
                checked_at=self._health.checked_at,
            )
        models = [
            InstalledRuntimeModel(
                name=m,
                size_bytes=None,
                digest=None,
                parent_model=None,
                family=None,
                parameter_size=None,
                quantization_level=None,
                context_length=None,
                capabilities=(),
            )
            for m in self._health.available_models
        ]
        return InstalledModelsResult(
            models=models,
            server_n_ctx=self._health.server_n_ctx,
            checked_at=self._health.checked_at,
        )

    async def check_embed_health(
        self, *, force: bool = False, model: str | None = None
    ) -> EmbedHealthStatus:
        eff_model = (model if model is not None else self._settings.llm_embed_model).strip()
        return EmbedHealthStatus(
            configured=bool(eff_model and self._settings.effective_embed_base_url),
            enabled=bool(eff_model),
            runtime="ollama",
            model_name=eff_model,
            status="ok" if self._health.configured and eff_model else "unconfigured",
            checked_at=self._health.checked_at,
        )

    async def embed(self, texts: Any, *, model: str | None = None) -> EmbeddingCallResult:
        eff_model = (model if model is not None else self._settings.llm_embed_model).strip()
        vectors = [[1.0, 0.0, 0.0, 0.0] for _ in texts]
        return EmbeddingCallResult(
            model_name=eff_model or "nomic-embed-text:latest",
            dimensions=4,
            vectors=vectors,
            prompt_tokens=16,
            latency_ms=5,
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
        thinking_mode: Any = None,
        nonce: str | None = None,
    ) -> BorderlineConfirmResult:
        return BorderlineConfirmResult(
            same_story=False,
            reason="fake_adapter_default",
            model_name=model or self._settings.llm_chat_model,
            latency_ms=5,
        )

    async def unload_models(self, model_names: Any) -> LLMUnloadResult:
        names = list(model_names)
        self.unload_calls.append(names)
        return LLMUnloadResult(attempted=True, unloaded_models=names)

    async def unload_embed_model(self, model: str | None = None) -> LLMUnloadResult:
        eff_model = (model if model is not None else self._settings.llm_embed_model).strip()
        if not eff_model:
            return LLMUnloadResult(attempted=False)
        return LLMUnloadResult(attempted=True, unloaded_models=[eff_model])


# ---------------------------------------------------------------------------
# 1d-T06 & 1d-T06b: Alembic 0004, prompt seeding upgrade semantics & pre-0004 startup
# ---------------------------------------------------------------------------


async def test_1d_t06_migration_0004_seed_upgrade_and_pre0004_sync(
    test_db_url: str,
    db_engine: AsyncEngine,
) -> None:
    """0004 upgrade->downgrade->upgrade, non-clobbering prompt upgrades, and W-13 sync_changes."""
    scratch_db = f"smartrss_1d_t06_{uuid.uuid4().hex[:8]}"
    base_url = test_db_url.rsplit("/", 1)[0]
    admin_url = f"{base_url}/postgres"
    scratch_url = f"{base_url}/{scratch_db}"

    admin_engine = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(sa.text(f'CREATE DATABASE "{scratch_db}"'))

        cfg = make_alembic_config(scratch_url)
        alembic_command.upgrade(cfg, "0003_user_test_metrics_canon")

        # Upgrade 0003 -> 0004: verify 2 sync_changes emitted (W-13)
        alembic_command.upgrade(cfg, "0004_milestone_1d_llm_enrich")
        sync_eng = sa.create_engine(scratch_url)
        try:
            with sync_eng.connect() as conn:
                changes = conn.execute(
                    sa.text("SELECT seq, entity_type, op FROM sync_changes ORDER BY seq")
                ).all()
                assert [(c.seq, c.entity_type, c.op) for c in changes] == [
                    (1, "interest_profile", "upsert"),
                    (2, "app_settings", "upsert"),
                ]
                prompts = conn.execute(
                    sa.text(
                        "SELECT name, origin, default_revision, is_active FROM prompt_configs "
                        "ORDER BY name"
                    )
                ).all()
                assert [(p.name, p.origin, p.default_revision, p.is_active) for p in prompts] == [
                    ("enrichment_system", "default", "1d-v1", True),
                    ("enrichment_user", "default", "1d-v1", True),
                ]
        finally:
            sync_eng.dispose()

        alembic_command.downgrade(cfg, "0003_user_test_metrics_canon")
        alembic_command.upgrade(cfg, "head")

        async_eng = build_engine(scratch_url, strict_sync_guard=True)
        factory = build_sessionmaker(async_eng, strict_sync_guard=True)
        try:
            async with factory() as s:
                # 0004 seeds 1d-v1; ensure_default_prompts upgrades to current defaults (1f-v1)
                assert await ensure_default_prompts(s) == 2
                await s.commit()
                # Second call is idempotent
                assert await ensure_default_prompts(s) == 0
                await s.commit()

                ins2 = await ensure_default_prompts(
                    s,
                    defaults=[
                        ("enrichment_system", "1d-v2", DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE + "\nV2"),
                        ("enrichment_user", "1d-v1", DEFAULT_ENRICHMENT_USER_TEMPLATE),
                    ],
                )
                await s.commit()
                assert ins2 == 1

                active_sys = (
                    await s.execute(
                        sa.select(PromptConfig).where(
                            PromptConfig.name == "enrichment_system",
                            PromptConfig.is_active.is_(True),
                        )
                    )
                ).scalar_one()
                assert active_sys.default_revision == "1d-v2"
                active_sys.is_active = False
                await s.flush()
                s.add(
                    PromptConfig(
                        id=uuid.uuid4(),
                        name="enrichment_system",
                        version=active_sys.version + 1,
                        origin="user",
                        default_revision=None,
                        template_text="My custom system prompt.",
                        is_active=True,
                        notes="Custom",
                    )
                )
                await s.commit()

                ins3 = await ensure_default_prompts(
                    s,
                    defaults=[
                        ("enrichment_system", "1d-v3", DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE + "\nV3"),
                        ("enrichment_user", "1d-v1", DEFAULT_ENRICHMENT_USER_TEMPLATE),
                    ],
                )
                await s.commit()
                assert ins3 == 1

                rows = (
                    (
                        await s.execute(
                            sa.select(PromptConfig)
                            .where(PromptConfig.name == "enrichment_system")
                            .order_by(PromptConfig.version)
                        )
                    )
                    .scalars()
                    .all()
                )
                active_rows = [r for r in rows if r.is_active]
                assert len(active_rows) == 1
                assert active_rows[0].origin == "user"
                v3 = [r for r in rows if r.default_revision == "1d-v3"]
                assert len(v3) == 1 and v3[0].is_active is False
        finally:
            await async_eng.dispose()
    finally:
        with admin_engine.connect() as conn:
            conn.execute(
                sa.text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": scratch_db},
            )
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{scratch_db}"'))
        admin_engine.dispose()


async def test_1d_t06b_app_boots_cleanly_against_0003_schema(
    test_db_url: str,
    db_engine: AsyncEngine,
) -> None:
    """W-06: FastAPI app starts cleanly on 0003 DB without crashing on prompt seeding."""
    scratch_db = f"smartrss_1d_t06b_{uuid.uuid4().hex[:8]}"
    base_url = test_db_url.rsplit("/", 1)[0]
    admin_url = f"{base_url}/postgres"
    scratch_url = f"{base_url}/{scratch_db}"

    admin_engine = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(sa.text(f'CREATE DATABASE "{scratch_db}"'))
        cfg = make_alembic_config(scratch_url)
        alembic_command.upgrade(cfg, "0003_user_test_metrics_canon")

        eng = build_engine(scratch_url, strict_sync_guard=True)
        fac = build_sessionmaker(eng, strict_sync_guard=True)
        try:
            app = create_app(
                settings=Settings(
                    DATABASE_URL=scratch_url,
                    ALLOWED_HOSTS="localhost,localhost:8080",
                    CORS_ALLOW_ORIGINS="http://localhost:8080",
                ),
                engine=eng,
                session_factory=fac,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8080",
                headers={"Host": "localhost:8080"},
            ) as client:
                r = await client.get("/api/v1/health")
                assert r.status_code == 503
                body = r.json()
                assert body["status"] == "degraded"
                assert body["db"] == "ok"
                assert body["schema"] == "behind"

            alembic_command.upgrade(cfg, "head")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8080",
                headers={"Host": "localhost:8080"},
            ) as client:
                r_ok = await client.get("/api/v1/health")
                assert r_ok.status_code == 200
                body_ok = r_ok.json()
                assert body_ok["status"] == "ok"
                assert body_ok["schema"] == "ok"
            async with fac() as s:
                await ensure_default_prompts(s)
                await s.commit()
                cnt = (
                    await s.execute(
                        sa.select(sa.func.count())
                        .select_from(PromptConfig)
                        .where(PromptConfig.origin == "default", PromptConfig.is_active.is_(True))
                    )
                ).scalar_one()
                assert cnt == 2
        finally:
            await eng.dispose()
    finally:
        with admin_engine.connect() as conn:
            conn.execute(
                sa.text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": scratch_db},
            )
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{scratch_db}"'))
        admin_engine.dispose()


# ---------------------------------------------------------------------------
# 1d-T07: Strict SyncLogWriter guard on 1d tables and app_settings columns (D2)
# ---------------------------------------------------------------------------


async def test_1d_t07_strict_sync_guard_on_1d_tables_and_settings(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Unlogged writes to synced 1d tables raise MissingSyncEventError; internal fields don't."""
    with pytest.raises(MissingSyncEventError):
        async with session_factory() as s:
            prof = (
                await s.execute(
                    sa.select(InterestProfile).where(InterestProfile.is_active.is_(True))
                )
            ).scalar_one()
            prof.profile_markdown = "Changed without sync"
            await s.commit()

    with pytest.raises(MissingSyncEventError):
        async with session_factory() as s:
            cfg = await s.get(AppSettings, 1)
            assert cfg is not None
            cfg.llm_paused = True
            await s.commit()

    # Worker-internal outage columns do NOT require sync event (W-01-F2)
    async with session_factory() as s:
        cfg = await s.get(AppSettings, 1)
        assert cfg is not None
        cfg.llm_unavailable_since = datetime.now(UTC)
        cfg.llm_last_error = "connection refused"
        await s.commit()

    feed_id = uuid.uuid4()
    item = make_test_item(feed_id, guid="t07-1", url="https://t07.example.com/1", title="Item")
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://t07.example.com/rss", title="T07"))
        await s.flush()
        s.add(item)
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item.id, "upsert")]
        )
        await s.commit()

    with pytest.raises(MissingSyncEventError):
        async with session_factory() as s:
            s.add(
                ItemEnrichment(
                    item_id=item.id,
                    model_name="qwen3.5",
                    status="completed",
                    is_current=True,
                )
            )
            await s.commit()

    with pytest.raises(MissingSyncEventError):
        async with session_factory() as s:
            tag = Tag(slug="rust", display_name="Rust")
            s.add(tag)
            await s.flush()
            s.add(ItemTag(item_id=item.id, tag_id=tag.id))
            await s.commit()

    async with session_factory() as s:
        s.add(
            ItemEnrichment(
                item_id=item.id,
                model_name="qwen3.5",
                status="completed",
                is_current=True,
            )
        )
        tag = Tag(slug="systems", display_name="Systems")
        s.add(tag)
        await s.flush()
        s.add(ItemTag(item_id=item.id, tag_id=tag.id))
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await s.commit()


# ---------------------------------------------------------------------------
# 1d-T08 & 1d-T08b: End-to-end chaining, eligibility (Q-2) & offline-LLM (NFR-LLM-01)
# ---------------------------------------------------------------------------


async def test_1d_t08_end_to_end_extract_to_enrich_and_eligibility(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Chain extract_content (ok/fallback/failed) -> enrich_item; skip muted/expired/read."""
    active_feed = uuid.uuid4()
    muted_feed = uuid.uuid4()
    async with session_factory() as s:
        s.add_all(
            [
                Feed(id=active_feed, feed_url="https://t08.example.com/rss", title="Active"),
                Feed(
                    id=muted_feed,
                    feed_url="https://muted.example.com/rss",
                    title="Muted",
                    status="muted",
                ),
            ]
        )
        await s.flush()
        await sync_log.record(
            s,
            [SyncEvent("feed", active_feed, "upsert"), SyncEvent("feed", muted_feed, "upsert")],
        )
        await s.commit()

    rss = make_rss_xml(
        "Active",
        [
            {
                "title": "Good Article",
                "link": "https://t08.example.com/a1",
                "guid": "g1",
                "summary": "Short RSS summary.",
            },
            {
                "title": "Read Before Enrich",
                "link": "https://t08.example.com/a2",
                "guid": "g2",
                "summary": "Will be read before enrich runs.",
            },
        ],
    )
    html_body = (
        "<html><body><article><h1>Good Article</h1>"
        + ("<p>Deep engineering content about PostgreSQL internals and indexing.</p>" * 8)
        + "</article></body></html>"
    ).encode()
    http = StubSafeHttpClient(
        lambda u, _h: (
            FetchResult(200, u, None, {}, rss, "application/rss+xml")
            if u.endswith("/rss")
            else FetchResult(200, u, None, {}, html_body, "text/html")
        )
    )

    await run_poll_feed(session_factory, http, feed_id=active_feed)

    async with session_factory() as s:
        ex_jobs = (
            (
                await s.execute(
                    sa.select(Job).where(Job.job_type == "extract_content").order_by(Job.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(ex_jobs) == 2

    limiter = DomainRateLimiter(min_interval_seconds=0.0)
    for ej in ex_jobs:
        assert ej.item_id is not None
        await run_extract_content(session_factory, http, limiter, item_id=ej.item_id)

    async with session_factory() as s:
        items = (await s.execute(sa.select(Item).order_by(Item.guid))).scalars().all()
        assert len(items) == 2
        items[1].state = "read"
        items[1].read_at = datetime.now(UTC)
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", items[1].id, "upsert")])
        await s.commit()
        item1_id, item2_id = items[0].id, items[1].id

    from smartrss.worker.stages.cluster_item import run_cluster_item

    adapter = FakeLLMAdapter()
    # 1e: extract_content chains cluster_item, which then chains enrich_item for active unread items
    for _ in range(2):
        async with session_factory() as s:
            c_job = await claim_next_job(s, worker_id="w1", job_types=["cluster_item"])
            await s.commit()
        assert c_job is not None
        await run_cluster_item(
            session_factory,
            adapter,
            job=c_job,
            worker_id="w1",
            claimed_attempt=c_job.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            settings=adapter.settings,
        )

    async with session_factory() as s:
        job = await claim_next_job(s, worker_id="w1", job_types=["enrich_item"])
        await s.commit()
    assert job is not None
    res = await run_enrich_item(
        session_factory,
        adapter,
        job=job,
        worker_id="w1",
        claimed_attempt=job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert res.completed_atomically is True
    async with session_factory() as s:
        assert await claim_next_job(s, worker_id="w1", job_types=["enrich_item"]) is None

    async with session_factory() as s:
        enr1 = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item1_id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr1.status == "completed"
        assert enr1.prompt_config_id is not None
        assert enr1.user_prompt_config_id is not None
        assert enr1.interest_profile_version == 1
        assert enr1.prompt_truncated is False

        tag_rows = (
            (
                await s.execute(
                    sa.select(Tag.slug)
                    .join(ItemTag, ItemTag.tag_id == Tag.id)
                    .where(ItemTag.item_id == item1_id)
                )
            )
            .scalars()
            .all()
        )
        assert set(tag_rows) == {"postgresql", "databases"}

        metric = (
            await s.execute(
                sa.select(StageMetric).where(
                    StageMetric.job_type == "enrich_item", StageMetric.item_id == item1_id
                )
            )
        ).scalar_one()
        assert metric.readiness_lag_ms is not None and metric.readiness_lag_ms >= 0
        assert metric.prompt_config_id == enr1.prompt_config_id
        assert metric.user_prompt_config_id == enr1.user_prompt_config_id
        assert metric.interest_profile_version == 1

        enr2 = (
            await s.execute(sa.select(ItemEnrichment).where(ItemEnrichment.item_id == item2_id))
        ).scalar_one_or_none()
        assert enr2 is None
        assert len(adapter.calls) == 1

    # Muted feed item skipped by background enrich_item (Q-2)
    muted_item = make_test_item(
        muted_feed, guid="m1", url="https://muted.example.com/1", title="Muted item"
    )
    async with session_factory() as s:
        s.add(muted_item)
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", muted_item.id, "upsert")])
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{muted_item.id}",
            item_id=muted_item.id,
            feed_id=muted_feed,
            priority=50,
        )
        await s.commit()

    async with session_factory() as s:
        mjob = await claim_next_job(s, worker_id="w1", job_types=["enrich_item"])
        await s.commit()
    assert mjob is not None
    mres = await run_enrich_item(
        session_factory,
        adapter,
        job=mjob,
        worker_id="w1",
        claimed_attempt=mjob.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert mres.metric_status == "skipped"
    assert len(adapter.calls) == 1


async def test_1d_t08b_offline_llm_items_arrive_immediately(
    api_env: dict[str, Any],
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """NFR-LLM-01: Poll + extract + sync/bootstrap succeed immediately while LLM is unreachable."""
    client: httpx.AsyncClient = api_env["client"]
    r_feed = await client.post(
        "/api/v1/feeds", json={"feed_url": "https://offline.example.com/rss"}
    )
    assert r_feed.status_code == 201

    rss = make_rss_xml(
        "Offline Test",
        [{"title": "Immediate Raw Item", "link": "https://offline.example.com/1", "guid": "off-1"}],
    )
    long_html = (
        b"<html><head><title>Immediate Raw Item</title></head><body><article>"
        b"<h1>Immediate Raw Item</h1>"
        b"<p>PostgreSQL MVCC allows concurrent readers and writers to operate without blocking "
        b"each other by preserving row versions identified by transaction IDs.</p>"
        b"<p>Local-first RSS readers replicate curated metadata into IndexedDB over home Wi-Fi "
        b"using monotonic watermarks so laptops can browse comfortably while detached.</p>"
        b"<p>Decoupling raw ingestion from asynchronous LLM enrichment ensures that new feed "
        b"entries appear immediately even while the inference server is offline.</p>"
        b"</article></body></html>"
    )
    http = StubSafeHttpClient(
        lambda u, _h: (
            FetchResult(200, u, None, {}, rss, "application/rss+xml")
            if u.endswith("/rss")
            else FetchResult(200, u, None, {}, long_html, "text/html")
        )
    )
    down_adapter = FakeLLMAdapter(
        handler=lambda _p, _m: LLMUnavailableError("connection refused"),
        health=LLMHealthStatus(
            configured=True,
            runtime="ollama",
            model_name="qwen3.5",
            status="unreachable",
            available_models_count=0,
            checked_at=datetime.now(UTC),
            error="connection refused",
        ),
    )

    summary = await run_worker_once(
        db_engine,
        session_factory,
        http,
        stage="all",
        llm_adapter=down_adapter,
        settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
    )
    assert summary.items_polled == 1
    assert summary.items_extracted == 1

    boot = await client.get("/api/v1/sync/bootstrap")
    assert boot.status_code == 200
    items = boot.json()["items"]
    assert len(items) == 1
    assert items[0]["title"] == "Immediate Raw Item"
    assert items[0]["enrichment"] is None


# ---------------------------------------------------------------------------
# 1d-T09a..1d-T09d: Forced-overlap concurrency, lease fencing, reruns & deadlock safety (T6)
# ---------------------------------------------------------------------------


async def test_1d_t09a_cross_process_lock_llm_slot_and_no_idle_in_tx(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """W-16 & W-17: Daemon + run-once serialize on LOCK_LLM_SLOT and stay 'idle'."""
    feed_id = uuid.uuid4()
    items = [
        make_test_item(
            feed_id, guid=f"t09a-{i}", url=f"https://t09a.example.com/{i}", title=f"Item {i}"
        )
        for i in range(2)
    ]
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://t09a.example.com/rss", title="T09a"))
        await s.flush()
        s.add_all(items)
        await s.flush()
        events = [
            SyncEvent("feed", feed_id, "upsert"),
            *[SyncEvent("item", it.id, "upsert") for it in items],
        ]
        for it in items:
            await enqueue_job(
                s,
                job_type="enrich_item",
                dedupe_key=f"item:{it.id}",
                item_id=it.id,
                feed_id=feed_id,
                priority=50,
            )
        await sync_log.record(s, events)
        await s.commit()

    in_flight = 0
    max_in_flight = 0
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    observed_states: list[str] = []

    async def slow_handler(_msgs: list[dict[str, str]], _model: str | None) -> EnrichmentCallResult:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            if not first_entered.is_set():
                first_entered.set()
                async with session_factory() as check_s:
                    rows = (
                        (
                            await check_s.execute(
                                sa.text(
                                    "SELECT a.state FROM pg_locks l "
                                    "JOIN pg_stat_activity a ON a.pid = l.pid "
                                    "WHERE l.locktype = 'advisory' "
                                    "AND ((l.classid::bigint << 32) | l.objid::bigint) = :key"
                                ),
                                {"key": LOCK_LLM_SLOT},
                            )
                        )
                        .scalars()
                        .all()
                    )
                    observed_states.extend(str(r) for r in rows)
                await release_first.wait()
            return _fake_call_result()
        finally:
            in_flight -= 1

    adapter = FakeLLMAdapter(handler=slow_handler)
    cfg = Settings(LLM_BASE_URL="http://127.0.0.1:11434")
    stop = asyncio.Event()

    daemon_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter,
            worker_id="daemon:llm:0",
            stop=stop,
            settings=cfg,
            idle_poll_seconds=0.05,
        )
    )
    await asyncio.wait_for(first_entered.wait(), timeout=5.0)

    stub_http = StubSafeHttpClient(lambda u, _h: FetchResult(200, u, None, {}, b"", "text/plain"))
    once_summary = await run_worker_once(
        db_engine,
        session_factory,
        stub_http,
        stage="enrich",
        llm_adapter=adapter,
        settings=cfg,
    )
    assert once_summary.status == "partial"
    assert once_summary.notes is not None and "llm_slot_busy" in once_summary.notes

    release_first.set()
    for _ in range(80):
        if len(adapter.calls) >= 2:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(daemon_task, timeout=5.0)

    assert max_in_flight == 1
    assert observed_states, "Expected to observe advisory lock holder in pg_locks"
    assert all(st == "idle" for st in observed_states), f"Expected idle, got {observed_states}"


async def test_1d_t09b_lease_loss_fencing_rolls_back_all_writes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """C1/C3: Lease stolen mid-LLM-call causes fenced complete_job to fail & roll back cleanly."""
    feed_id = uuid.uuid4()
    item = make_test_item(
        feed_id, guid="t09b-1", url="https://t09b.example.com/1", title="Fenced Item"
    )
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://t09b.example.com/rss", title="T09b"))
        await s.flush()
        s.add(item)
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item.id, "upsert")]
        )
        job_id = await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            item_id=item.id,
            feed_id=feed_id,
        )
        await s.commit()

    async with session_factory() as s:
        claimed = await claim_next_job(s, worker_id="worker-A", job_types=["enrich_item"])
        await s.commit()
    assert claimed is not None and claimed.id == job_id

    async def steal_lease_during_llm(
        _m: list[dict[str, str]], _mod: str | None
    ) -> EnrichmentCallResult:
        async with session_factory() as s2:
            await s2.execute(
                sa.update(Job)
                .where(Job.id == claimed.id)
                .values(locked_by="worker-B", attempts=claimed.attempts + 1)
            )
            await s2.commit()
        return _fake_call_result()

    res = await run_enrich_item(
        session_factory,
        FakeLLMAdapter(steal_lease_during_llm),
        job=claimed,
        worker_id="worker-A",
        claimed_attempt=claimed.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert res.lease_lost is True

    async with session_factory() as s:
        assert (
            await s.execute(sa.select(ItemEnrichment).where(ItemEnrichment.item_id == item.id))
        ).scalar_one_or_none() is None
        assert (
            await s.execute(sa.select(ItemTag).where(ItemTag.item_id == item.id))
        ).scalar_one_or_none() is None


async def test_1d_t09c_rerun_during_running_job_and_requeue_hygiene(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """W-02 & W-02-F1: Re-enrich during running job + priority carry-over on all 4 requeue paths."""
    client: httpx.AsyncClient = api_env["client"]
    r_feed = await client.post("/api/v1/feeds", json={"feed_url": "https://t09c.example.com/rss"})
    feed_id = uuid.UUID(r_feed.json()["id"])
    item = make_test_item(
        feed_id,
        guid="t09c-1",
        url="https://t09c.example.com/1",
        title="Rerun Target",
        extracted_text="V1",
    )

    async with session_factory() as s:
        s.add(item)
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            item_id=item.id,
            feed_id=feed_id,
            priority=50,
        )
        await s.commit()

    async with session_factory() as s:
        job1 = await claim_next_job(s, worker_id="w1", job_types=["enrich_item"])
        await s.commit()
    assert job1 is not None

    entered = asyncio.Event()
    proceed = asyncio.Event()
    call_num = 0

    async def barrier_handler(_m: list[dict[str, str]], _mod: str | None) -> EnrichmentCallResult:
        nonlocal call_num
        call_num += 1
        if call_num == 1:
            entered.set()
            await proceed.wait()
            return _fake_call_result(tldr="First enrichment")
        return _fake_call_result(tldr="Second enrichment after rerun")

    adapter = FakeLLMAdapter(handler=barrier_handler)
    task = asyncio.create_task(
        run_enrich_item(
            session_factory,
            adapter,
            job=job1,
            worker_id="w1",
            claimed_attempt=job1.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=5.0)

    r_re = await client.post(f"/api/v1/items/{item.id}/re-enrich")
    assert r_re.status_code == 200
    assert r_re.json()["queued"] is True
    assert r_re.json()["after_running_job"] == job1.id

    proceed.set()
    res1 = await task
    assert res1.completed_atomically is True
    assert res1.rerun_enqueued is True

    async with session_factory() as s:
        job2 = await claim_next_job(s, worker_id="w1", job_types=["enrich_item"])
        await s.commit()
    assert job2 is not None
    assert job2.priority == 10
    res2 = await run_enrich_item(
        session_factory,
        adapter,
        job=job2,
        worker_id="w1",
        claimed_attempt=job2.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert res2.completed_atomically is True and res2.rerun_enqueued is False

    async with session_factory() as s:
        cur = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item.id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert cur.tldr == "Second enrichment after rerun"

    # W-02-F1 requeue hygiene across ALL 4 requeue paths
    for mode in ("release_without_attempt", "fail_retry", "reap_stale", "shutdown"):
        rq_item = make_test_item(
            feed_id,
            guid=f"requeue-{mode}",
            url=f"https://t09c.example.com/{mode}",
            title=f"Requeue {mode}",
        )
        async with session_factory() as s:
            s.add(rq_item)
            await s.flush()
            await sync_log.record(s, [SyncEvent("item", rq_item.id, "upsert")])
            jid = await enqueue_job(
                s,
                job_type="enrich_item",
                dedupe_key=f"item:{rq_item.id}",
                item_id=rq_item.id,
                feed_id=feed_id,
                priority=50,
            )
            await s.commit()

        async with session_factory() as s:
            claimed = await claim_next_job(s, worker_id="w-rq", job_types=["enrich_item"])
            assert claimed is not None
            await mark_running_job_rerun(
                s, job_type="enrich_item", dedupe_key=f"item:{rq_item.id}", priority=10
            )
            await s.commit()

        if mode == "release_without_attempt":
            async with session_factory() as s:
                assert await release_job_without_attempt(
                    s,
                    job_id=claimed.id,
                    worker_id="w-rq",
                    claimed_attempt=claimed.attempts,
                    run_after_delay_seconds=0,
                )
                await s.commit()
        elif mode == "fail_retry":
            async with session_factory() as s:
                await fail_job(
                    s,
                    job_id=claimed.id,
                    job_type=claimed.job_type,
                    worker_id="w-rq",
                    claimed_attempt=claimed.attempts,
                    max_attempts=claimed.max_attempts,
                    error="transient",
                    queue_wait_ms=0,
                    duration_ms=10,
                )
                await s.execute(
                    sa.update(Job).where(Job.id == claimed.id).values(run_after=sa.func.now())
                )
                await s.commit()
        elif mode == "reap_stale":
            async with session_factory() as s:
                await s.execute(
                    sa.update(Job)
                    .where(Job.id == claimed.id)
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=10))
                )
                await s.commit()
            reaped = await reap_stale_leases(session_factory)
            assert reaped.requeued_count == 1
            async with session_factory() as s:
                await s.execute(
                    sa.update(Job).where(Job.id == claimed.id).values(run_after=sa.func.now())
                )
                await s.commit()
        elif mode == "shutdown":
            async with session_factory() as s:
                assert await release_job_on_shutdown(
                    s, job_id=claimed.id, worker_id="w-rq", claimed_attempt=claimed.attempts
                )
                await s.commit()

        async with session_factory() as s:
            refreshed = await s.get(Job, jid)
            assert refreshed is not None
            assert refreshed.status == "queued"
            assert refreshed.priority == 10, f"{mode}: priority must carry over to 10"
            assert "rerun_requested" not in refreshed.payload, (
                f"{mode}: rerun_requested must be stripped"
            )

        async with session_factory() as s:
            recovered = await claim_next_job(s, worker_id="w-rec", job_types=["enrich_item"])
            await s.commit()
        assert recovered is not None and recovered.id == jid
        rec_res = await run_enrich_item(
            session_factory,
            FakeLLMAdapter(),
            job=recovered,
            worker_id="w-rec",
            claimed_attempt=recovered.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
        )
        assert rec_res.completed_atomically is True
        assert rec_res.rerun_enqueued is False


async def test_1d_t09d_forced_overlap_lock_order_no_deadlock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """W-03: Concurrent _set_extraction_status and run_enrich_item follow items->jobs (no 40P01)."""
    feed_id = uuid.uuid4()
    item = make_test_item(
        feed_id, guid="t09d-1", url="https://t09d.example.com/1", title="Lock Order"
    )
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://t09d.example.com/rss", title="T09d"))
        await s.flush()
        s.add(item)
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item.id, "upsert")]
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            item_id=item.id,
            feed_id=feed_id,
            max_attempts=1,
        )
        await s.commit()

    async with session_factory() as s:
        claimed = await claim_next_job(s, worker_id="w-lock", job_types=["enrich_item"])
        await s.commit()
    assert claimed is not None

    enrich_locked_items = asyncio.Event()
    release_enrich = asyncio.Event()

    async def before_lock_jobs() -> None:
        enrich_locked_items.set()
        await release_enrich.wait()

    enrich_task = asyncio.create_task(
        run_enrich_item(
            session_factory,
            FakeLLMAdapter(),
            job=claimed,
            worker_id="w-lock",
            claimed_attempt=claimed.attempts,
            queue_wait_ms=0,
            started_monotonic=time.monotonic(),
            on_before_lock_jobs=before_lock_jobs,
        )
    )
    await asyncio.wait_for(enrich_locked_items.wait(), timeout=5.0)

    async def _do_extract_update() -> None:
        async with session_factory() as s_ex:
            await _set_extraction_status(
                s_ex,
                item_id=item.id,
                extraction_status="ok",
                extracted_text="Updated text during enrich write tx",
            )
            await s_ex.commit()

    extract_task = asyncio.create_task(_do_extract_update())
    await asyncio.sleep(0.05)
    release_enrich.set()

    enrich_res, _ = await asyncio.gather(enrich_task, extract_task)
    assert enrich_res.completed_atomically is True


# ---------------------------------------------------------------------------
# 1d-T10 & 1d-T10d: Fast dead-letter, Q-2 preservation, readiness_lag=NULL & 50-job outage breaker
# ---------------------------------------------------------------------------


async def test_1d_t10_fast_dead_letter_q2_preservation_and_readiness_lag(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """W-09 fast dead-letter in 1 attempt, Q-2 completed preservation, W-11 NULL readiness_lag."""
    feed_id = uuid.uuid4()
    item_a = make_test_item(feed_id, guid="t10-a", url="https://t10.example.com/a", title="Item A")
    item_b = make_test_item(feed_id, guid="t10-b", url="https://t10.example.com/b", title="Item B")
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://t10.example.com/rss", title="T10"))
        await s.flush()
        s.add_all([item_a, item_b])
        await s.flush()
        await sync_log.record(
            s,
            [
                SyncEvent("feed", feed_id, "upsert"),
                SyncEvent("item", item_a.id, "upsert"),
                SyncEvent("item", item_b.id, "upsert"),
            ],
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_a.id}",
            item_id=item_a.id,
            feed_id=feed_id,
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_b.id}",
            item_id=item_b.id,
            feed_id=feed_id,
            payload={"is_backfill": True},
        )
        await s.commit()

    breaker = LLMCircuitBreaker()
    async with session_factory() as s:
        ja = await claim_next_job(s, worker_id="w1", job_types=["enrich_item"])
        await s.commit()
    assert ja is not None and ja.item_id == item_a.id

    parse_err = EnrichmentParseError("bad json", parse_retries=2, metrics=LLMCallMetrics("qwen3.5"))
    await execute_enrich_job_with_breaker(
        session_factory,
        FakeLLMAdapter(handler=lambda _p, _m: parse_err),
        job=ja,
        worker_id="w1",
        breaker=breaker,
    )
    async with session_factory() as s:
        ja_after = await s.get(Job, ja.id)
        assert ja_after is not None
        assert ja_after.status == "failed"
        assert ja_after.attempts == 1
        enr_a = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_a.id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert enr_a.status == "failed"
        assert enr_a.error_message is not None

    async with session_factory() as s:
        jb = await claim_next_job(s, worker_id="w1", job_types=["enrich_item"])
        await s.commit()
    assert jb is not None and jb.item_id == item_b.id
    await execute_enrich_job_with_breaker(
        session_factory, FakeLLMAdapter(), job=jb, worker_id="w1", breaker=breaker
    )
    async with session_factory() as s:
        mb = (
            await s.execute(
                sa.select(StageMetric).where(
                    StageMetric.item_id == item_b.id, StageMetric.job_type == "enrich_item"
                )
            )
        ).scalar_one()
        assert mb.readiness_lag_ms is None

    # Failed manual re-enrich preserves existing completed row as is_current=True (Q-2)
    await mark_enrich_item_failed(
        session_factory,
        item_b.id,
        error_message="context_length_exceeded",
    )
    async with session_factory() as s:
        rows_b = (
            (
                await s.execute(
                    sa.select(ItemEnrichment)
                    .where(ItemEnrichment.item_id == item_b.id)
                    .order_by(ItemEnrichment.created_at)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows_b) == 2
        current_rows = [r for r in rows_b if r.is_current]
        assert len(current_rows) == 1
        assert current_rows[0].status == "completed"
        failed_rows = [r for r in rows_b if r.status == "failed"]
        assert len(failed_rows) == 1 and failed_rows[0].is_current is False

    # Item-deterministic LLMResponseTooLargeError dead-letters in 1 attempt (W-09).
    # Note (Y-10): LLMContextLengthError now shrinks/falls back and escalates fixed-section
    # overflow to Class 1 LLMConfigOverflowError rather than dead-lettering (tested in test_y10_*).
    for err in (LLMResponseTooLargeError("too large"),):
        det_item = make_test_item(
            feed_id,
            guid=f"det-{uuid.uuid4().hex[:6]}",
            url=f"https://t10.example.com/{uuid.uuid4().hex[:6]}",
            title="Det",
        )
        async with session_factory() as s:
            s.add(det_item)
            await s.flush()
            await sync_log.record(s, [SyncEvent("item", det_item.id, "upsert")])
            jid = await enqueue_job(
                s,
                job_type="enrich_item",
                dedupe_key=f"item:{det_item.id}",
                item_id=det_item.id,
                feed_id=feed_id,
            )
            await s.commit()
        async with session_factory() as s:
            c = await claim_next_job(s, worker_id="w1", job_types=["enrich_item"])
            await s.commit()
        assert c is not None
        await execute_enrich_job_with_breaker(
            session_factory,
            FakeLLMAdapter(handler=lambda _p, _m, e=err: e),
            job=c,
            worker_id="w1",
            breaker=breaker,
        )
        async with session_factory() as s:
            j_after = await s.get(Job, jid)
            assert j_after is not None and j_after.status == "failed" and j_after.attempts == 1


@pytest.mark.parametrize(
    "scenario",
    ["connect_error", "model_not_found", "auth_failed", "config_400"],
)
async def test_1d_t10d_50_queued_jobs_outage_resilience(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
    scenario: str,
) -> None:
    """W-01, W-01-F1, W-01-F2: 50 queued jobs survive outage/404/401/identical-400 and recover."""
    client: httpx.AsyncClient = api_env["client"]
    feed_id = uuid.uuid4()
    items = [
        make_test_item(
            feed_id,
            guid=f"o-{i}",
            url=f"https://t10d-{scenario}.example.com/{i}",
            title=f"Outage {i}",
        )
        for i in range(50)
    ]
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url=f"https://t10d-{scenario}.example.com/rss", title="Outage"))
        await s.flush()
        s.add_all(items)
        await s.flush()
        events = [
            SyncEvent("feed", feed_id, "upsert"),
            *[SyncEvent("item", it.id, "upsert") for it in items],
        ]
        for it in items:
            await enqueue_job(
                s,
                job_type="enrich_item",
                dedupe_key=f"item:{it.id}",
                item_id=it.id,
                feed_id=feed_id,
                priority=50,
            )
        await sync_log.record(s, events)
        await s.commit()

    def _make_err() -> Exception:
        if scenario == "connect_error":
            return LLMUnavailableError("Connection refused (ConnectError)")
        if scenario == "model_not_found":
            return LLMModelNotFoundError("model missing (404)")
        if scenario == "auth_failed":
            return LLMAuthError("unauthorized (401)")
        return LLMClientError(
            "invalid option bad_param", status_code=400, error_body="invalid option bad_param"
        )

    failing_adapter = FakeLLMAdapter(handler=lambda _p, _m: _make_err())
    breaker = LLMCircuitBreaker()

    attempts_loop = 0
    while not breaker.is_open and attempts_loop < 5:
        attempts_loop += 1
        async with session_factory() as s:
            job = await claim_next_job(s, worker_id="w-out", job_types=["enrich_item"])
            await s.commit()
        assert job is not None
        await execute_enrich_job_with_breaker(
            session_factory, failing_adapter, job=job, worker_id="w-out", breaker=breaker
        )

    assert breaker.is_open is True
    assert attempts_loop <= 2

    async with session_factory() as s:
        cfg = await s.get(AppSettings, 1)
        assert cfg is not None
        assert cfg.llm_unavailable_since is not None
        assert cfg.llm_last_error is not None

        dead = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(Job)
                .where(Job.job_type == "enrich_item", Job.status == "failed")
            )
        ).scalar_one()
        queued = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(Job)
                .where(Job.job_type == "enrich_item", Job.status == "queued")
            )
        ).scalar_one()

        if scenario == "config_400":
            assert dead == 1
            assert queued == 49
        else:
            assert dead == 0
            assert queued == 50

    r_health = await client.get("/api/v1/system/health")
    assert r_health.status_code == 200
    assert r_health.json()["llm"]["unavailable_since"] is not None
    assert r_health.json()["llm"]["breaker_open"] is True

    breaker.record_success()
    async with session_factory() as s:
        await s.execute(
            sa.update(Job)
            .where(Job.job_type == "enrich_item", Job.status == "queued")
            .values(run_after=sa.func.now())
        )
        await s.commit()

    healthy_adapter = FakeLLMAdapter()
    enriched_count = 0
    while True:
        async with session_factory() as s:
            job = await claim_next_job(s, worker_id="w-rec", job_types=["enrich_item"])
            await s.commit()
        if job is None:
            break
        outage_reason = await execute_enrich_job_with_breaker(
            session_factory, healthy_adapter, job=job, worker_id="w-rec", breaker=breaker
        )
        assert outage_reason is None
        enriched_count += 1

    assert enriched_count == (49 if scenario == "config_400" else 50)
    async with session_factory() as s:
        cfg2 = await s.get(AppSettings, 1)
        assert cfg2 is not None and cfg2.llm_unavailable_since is None


async def test_1d_llm_slot_daemon_recovery_unexpected_errors_and_fingerprint_rerun(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Cover daemon breaker probe/recovery, Class-3 errors, heartbeat & fingerprint rerun."""
    feed_id = uuid.uuid4()
    item_err = make_test_item(
        feed_id, guid="slot-err", url="https://slot.example.com/err", title="Err"
    )
    item_fp = make_test_item(feed_id, guid="slot-fp", url="https://slot.example.com/fp", title="FP")
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://slot.example.com/rss", title="Slot"))
        await s.flush()
        s.add_all([item_err, item_fp])
        await s.flush()
        await sync_log.record(
            s,
            [
                SyncEvent("feed", feed_id, "upsert"),
                SyncEvent("item", item_err.id, "upsert"),
                SyncEvent("item", item_fp.id, "upsert"),
            ],
        )
        jid_err = await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_err.id}",
            item_id=item_err.id,
            feed_id=feed_id,
            max_attempts=1,
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_fp.id}",
            item_id=item_fp.id,
            feed_id=feed_id,
            priority=50,
        )
        await s.commit()

    # 1. Class-3 RuntimeError dead-letters on max_attempts=1 & requeues if rerun_requested
    breaker = LLMCircuitBreaker()
    async with session_factory() as s:
        j_err = await claim_next_job(s, worker_id="w-err", job_types=["enrich_item"])
        assert j_err is not None and j_err.id == jid_err
        await mark_running_job_rerun(
            s, job_type="enrich_item", dedupe_key=f"item:{item_err.id}", priority=10
        )
        await s.commit()

    await execute_enrich_job_with_breaker(
        session_factory,
        FakeLLMAdapter(handler=lambda _m, _mod: RuntimeError("unexpected boom")),
        job=j_err,
        worker_id="w-err",
        breaker=breaker,
        heartbeat_interval=0.02,
    )
    async with session_factory() as s:
        assert (await s.get(Job, jid_err)).status == "failed"  # type: ignore[union-attr]
        requeued = (
            await s.execute(
                sa.select(Job).where(
                    Job.item_id == item_err.id,
                    Job.status == "queued",
                    Job.job_type == "enrich_item",
                )
            )
        ).scalar_one_or_none()
        assert requeued is not None and requeued.priority == 10

    # 2. Fingerprint change mid-LLM-call (extracted_text updated) triggers follow-up rerun
    async with session_factory() as s:
        j_fp = await claim_next_job(s, worker_id="w-fp", job_types=["enrich_item"])
        await s.commit()
    assert j_fp is not None
    fp_item_id = j_fp.item_id
    assert fp_item_id is not None

    async def mutate_during_llm(_m: list[dict[str, str]], _mod: str | None) -> EnrichmentCallResult:
        async with session_factory() as s2:
            await _set_extraction_status(
                s2,
                item_id=fp_item_id,
                extraction_status="ok",
                extracted_text="Brand new extracted text mid-LLM",
                content_hash="new-hash-123",
            )
            await s2.commit()
        return _fake_call_result()

    res_fp = await run_enrich_item(
        session_factory,
        FakeLLMAdapter(mutate_during_llm),
        job=j_fp,
        worker_id="w-fp",
        claimed_attempt=j_fp.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert res_fp.completed_atomically is True
    assert res_fp.rerun_enqueued is True

    # 3. Daemon loop: open breaker -> probe fails once -> probe succeeds -> clears outage & runs job
    probe_count = 0

    class _RecoveringAdapter(FakeLLMAdapter):
        async def check_llm_health(
            self,
            *,
            force: bool = False,
            model: str | None = None,
            **_kwargs: Any,
        ) -> LLMHealthStatus:
            nonlocal probe_count
            probe_count += 1
            if probe_count == 1:
                return LLMHealthStatus(
                    configured=True,
                    runtime="ollama",
                    model_name="qwen3.5",
                    status="unreachable",
                    available_models_count=0,
                    checked_at=datetime.now(UTC),
                    error="still down",
                )
            return LLMHealthStatus(
                configured=True,
                runtime="ollama",
                model_name="qwen3.5",
                status="ok",
                available_models_count=1,
                checked_at=datetime.now(UTC),
                available_models=["qwen3.5"],
            )

    rec_adapter = _RecoveringAdapter()
    daemon_breaker = LLMCircuitBreaker()
    daemon_breaker.record_outage(
        reason="llm_unavailable", error="down", now_mono=time.monotonic() - 100.0
    )
    stop = asyncio.Event()
    in_flight: dict[str, tuple[int, int]] = {}

    # Force immediate second probe by clamping next_probe_mono in loop
    task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            rec_adapter,
            worker_id="daemon:rec:0",
            stop=stop,
            settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
            in_flight=in_flight,
            breaker=daemon_breaker,
            idle_poll_seconds=0.05,
            heartbeat_interval_seconds=0.02,
        )
    )
    for _ in range(40):
        if probe_count >= 1:
            daemon_breaker.next_probe_mono = 0.0
        if len(rec_adapter.calls) >= 2 and not daemon_breaker.is_open:
            break
        await asyncio.sleep(0.05)
    # Allow one idle poll tick after queue drains (deterministically covers empty-queue wait)
    await asyncio.sleep(0.08)
    stop.set()
    await asyncio.wait_for(task, timeout=5.0)
    assert probe_count >= 2
    assert daemon_breaker.is_open is False
    assert len(rec_adapter.calls) >= 1

    # 4. Missing-item skip & prompts-not-seeded release in enrich_item.py (W-06)
    ghost_item = make_test_item(
        feed_id, guid="ghost-1", url="https://slot.example.com/ghost", title="Ghost"
    )
    async with session_factory() as s:
        s.add(ghost_item)
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", ghost_item.id, "upsert")])
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{ghost_item.id}",
            item_id=ghost_item.id,
            feed_id=feed_id,
        )
        await s.commit()
    async with session_factory() as s:
        ghost_job = await claim_next_job(s, worker_id="w-ghost", job_types=["enrich_item"])
        await s.commit()
    assert ghost_job is not None
    # Delete item row before run_enrich_item runs so item_feed lookup returns None
    from smartrss.db.sync_log import execute_synced

    async with session_factory() as s:
        await execute_synced(
            s,
            sa.delete(Item).where(Item.id == ghost_item.id),
            lambda _r: [SyncEvent("item", ghost_item.id, "delete")],
        )
        await sync_log.record(s, [SyncEvent("item", ghost_item.id, "delete")])
        await s.commit()
    ghost_res = await run_enrich_item(
        session_factory,
        FakeLLMAdapter(),
        job=ghost_job,
        worker_id="w-ghost",
        claimed_attempt=ghost_job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert ghost_res.metric_status == "skipped"

    # Missing active prompts -> released without consuming attempt
    no_prompt_item = make_test_item(
        feed_id, guid="no-p", url="https://slot.example.com/nop", title="NoP"
    )
    async with session_factory() as s:
        s.add(no_prompt_item)
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", no_prompt_item.id, "upsert")])
        await s.execute(sa.update(PromptConfig).values(is_active=False))
        np_jid = await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{no_prompt_item.id}",
            item_id=no_prompt_item.id,
            feed_id=feed_id,
        )
        await s.commit()
    async with session_factory() as s:
        np_job = await claim_next_job(s, worker_id="w-np", job_types=["enrich_item"])
        await s.commit()
    assert np_job is not None and np_job.id == np_jid
    np_res = await run_enrich_item(
        session_factory,
        FakeLLMAdapter(),
        job=np_job,
        worker_id="w-np",
        claimed_attempt=np_job.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert np_res.metric_status == "released" and np_res.release_reason == "prompts_not_seeded"

    # Restore prompts and cover heartbeat renewal + CancelledError shutdown release in daemon loop
    async with session_factory() as s:
        await s.execute(
            sa.update(PromptConfig)
            .where(PromptConfig.origin == "default", PromptConfig.default_revision == "1d-v1")
            .values(is_active=True)
        )
        await s.execute(sa.update(Job).where(Job.id == np_jid).values(run_after=sa.func.now()))
        await s.commit()

    in_slow = asyncio.Event()

    async def slow_cancel_handler(
        _m: list[dict[str, str]], _mod: str | None
    ) -> EnrichmentCallResult:
        in_slow.set()
        await asyncio.sleep(5.0)
        return _fake_call_result()

    from smartrss.jobs.locks import advisory_session_lock

    stop_c = asyncio.Event()
    # Hold LOCK_LLM_SLOT briefly so daemon exercises the slot-busy wait branch (lines 534-536)
    async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as held:
        assert held is True
        c_task = asyncio.create_task(
            run_llm_daemon_loop(
                db_engine,
                session_factory,
                FakeLLMAdapter(slow_cancel_handler),
                worker_id="daemon:cancel:0",
                stop=stop_c,
                settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
                idle_poll_seconds=0.05,
                heartbeat_interval_seconds=0.02,
            )
        )
        await asyncio.sleep(0.1)

    await asyncio.wait_for(in_slow.wait(), timeout=5.0)
    await asyncio.sleep(0.06)  # Allow >=2 heartbeat renewals
    c_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await c_task

    async with session_factory() as s:
        released = await s.get(Job, np_jid)
        assert released is not None and released.status == "queued"
