"""FastAPI application factory, lifespan, and security middleware wiring (§6.1, 1d W-06)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss import __version__
from smartrss.api.routes import (
    auth,
    categories,
    clusters,
    feedback,
    feeds,
    health,
    interest_profile,
    items,
    llm,
    prompts,
    search,
    sync,
    system,
)
from smartrss.api.routes import (
    eval as eval_routes,
)
from smartrss.api.routes import settings as settings_routes
from smartrss.audio.transcriber import TranscriberAdapter
from smartrss.config import Settings, get_settings
from smartrss.db.engine import build_engine, build_sessionmaker
from smartrss.db.schema_version import DEFAULT_SCHEMA_CACHE_SECONDS, SchemaVersionChecker
from smartrss.llm.adapter import LLMAdapter
from smartrss.logging import configure_logging
from smartrss.security.auth import GlobalSlidingWindowRateLimiter
from smartrss.security.middleware import (
    HostAllowListMiddleware,
    JsonMutationGuardMiddleware,
    NoStoreResponseHeaderMiddleware,
    SchemaVersionGuardMiddleware,
)
from smartrss.security.safe_http import SafeHttpClient, SSRFPolicy


def create_app(
    *,
    settings: Settings | None = None,
    engine: AsyncEngine | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    ssrf_policy: SSRFPolicy | None = None,
    safe_http_client: SafeHttpClient | None = None,
    pair_rate_limiter: GlobalSlidingWindowRateLimiter | None = None,
    llm_adapter: LLMAdapter | None = None,
    transcriber_adapter: TranscriberAdapter | None = None,
    schema_checker: SchemaVersionChecker | None = None,
    schema_cache_seconds: float = DEFAULT_SCHEMA_CACHE_SECONDS,
) -> FastAPI:
    """Build and configure the SmartRSS FastAPI application.

    Note (W-06, Y-09): API lifespan performs NO DB prompt seeding and checks
    Alembic schema status non-fatally; while behind, /health reports
    `schema: "behind"` (503) and DB-backed routes return 503 Retry-After.
    """
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)

    owns_engine = engine is None
    app_engine = engine or build_engine(
        cfg.database_url,
        strict_sync_guard=cfg.synclog_strict_guard,
    )
    app_session_factory = session_factory or build_sessionmaker(
        app_engine,
        strict_sync_guard=cfg.synclog_strict_guard,
    )
    owns_adapter = llm_adapter is None
    app_llm_adapter = llm_adapter or LLMAdapter(cfg)
    owns_transcriber = transcriber_adapter is None
    app_transcriber_adapter = transcriber_adapter or TranscriberAdapter(cfg)
    app_schema_checker = schema_checker or SchemaVersionChecker(cache_seconds=schema_cache_seconds)
    app_ssrf_policy = ssrf_policy or SSRFPolicy(extra_blocked_cidrs=cfg.ssrf_blocked_cidrs)
    owns_http = safe_http_client is None
    app_http_client = safe_http_client or SafeHttpClient(policy=app_ssrf_policy)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await app.state.schema_checker.check(app.state.engine, force=True)
        try:
            yield
        finally:
            if owns_http:
                await app.state.safe_http_client.aclose()
            if owns_adapter:
                await app.state.llm_adapter.aclose()
            if owns_transcriber:
                await app.state.transcriber_adapter.aclose()
            if owns_engine:
                await app.state.engine.dispose()

    app = FastAPI(
        title="SmartRSS API",
        version=__version__,
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.engine = app_engine
    app.state.session_factory = app_session_factory
    app.state.ssrf_policy = app_ssrf_policy
    app.state.safe_http_client = app_http_client
    app.state.pair_rate_limiter = pair_rate_limiter or GlobalSlidingWindowRateLimiter()
    app.state.llm_adapter = app_llm_adapter
    app.state.transcriber_adapter = app_transcriber_adapter
    app.state.schema_checker = app_schema_checker

    # Middleware registration (LAST added runs FIRST on incoming requests):
    # Execution order:
    #   HostAllowList -> CORS -> NoStoreResponseHeader -> JsonMutationGuard
    #   -> SchemaVersionGuard -> Router
    app.add_middleware(
        SchemaVersionGuardMiddleware,
        engine=app_engine,
        checker=app_schema_checker,
    )
    app.add_middleware(JsonMutationGuardMiddleware)
    app.add_middleware(NoStoreResponseHeaderMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_allow_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    app.add_middleware(HostAllowListMiddleware, allowed_hosts=cfg.allowed_hosts)

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(categories.router)
    app.include_router(clusters.router)
    app.include_router(feedback.router)
    app.include_router(feeds.router)
    app.include_router(items.router)
    app.include_router(settings_routes.router)
    app.include_router(llm.router)
    app.include_router(eval_routes.router)
    app.include_router(interest_profile.router)
    app.include_router(prompts.router)
    app.include_router(sync.router)
    app.include_router(search.router)
    app.include_router(system.router)

    return app
