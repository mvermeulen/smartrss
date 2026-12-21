"""SmartRSS command-line interface (smartrss, §10.2)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import signal
import sys
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import sqlalchemy as sa
import typer
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss import __version__
from smartrss.audio.cache import evict_audio_cache, get_audio_cache_stats
from smartrss.audio.transcriber import TranscriberAdapter
from smartrss.audio.transcript_store import try_parse_and_persist_publisher_transcript
from smartrss.config import get_settings
from smartrss.db.engine import build_engine, build_sessionmaker
from smartrss.db.models import (
    DEFAULT_AUDIO_POLICY,
    AppSettings,
    Device,
    Feed,
    Item,
    ItemEnrichment,
    ItemTranscript,
    PromptConfig,
    SyncState,
)
from smartrss.db.recanonicalize import recanonicalize_all_items
from smartrss.db.schema_version import find_alembic_ini as _find_alembic_ini
from smartrss.db.sync_log import APP_SETTINGS_ENTITY_ID, SyncEvent, sync_log
from smartrss.domain.audio import AudioPolicyValidationError, normalize_audio_policy
from smartrss.domain.audio_config import (
    AudioConfigValidationError,
    build_effective_audio_config,
    parse_cli_audio_setting_value,
)
from smartrss.domain.clustering import validate_cluster_model_thresholds
from smartrss.domain.digest import (
    VALID_CONTENT_KINDS,
    ContentKind,
    validate_digest_coverage_thresholds,
)
from smartrss.domain.evaluation import (
    DigestEvalDataset,
    DigestEvalReport,
    EvalDataset,
    EvalReport,
    format_digest_eval_summary_table,
)
from smartrss.domain.llm_catalog import (
    GPU_TIER_MIN_GIB,
)
from smartrss.domain.llm_config import (
    resolve_effective_llm_config,
)
from smartrss.domain.sync_merge import compute_online_lww_timestamp, parse_field_timestamp
from smartrss.feedback.service import record_audio_policy_audit
from smartrss.feeds.discovery import FeedDiscoveryUnreachableError, discover_feeds
from smartrss.feeds.service import (
    MAX_OPML_BYTES,
    FeedAlreadySubscribedError,
    FeedCategoryNotFoundError,
    FeedValidationError,
    OpmlImportSummary,
    create_or_reactivate_feed,
    export_opml_xml,
    import_opml_subscriptions,
    list_feeds_query,
    stamp_audio_policy_fields,
    stamp_online_lww,
)
from smartrss.jobs.queue import DEFAULT_ENRICH_MAX_ATTEMPTS, enqueue_or_mark_rerun
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.config_service import (
    LLMConfigError,
    apply_llm_config_change,
    compute_active_llm_fit,
    discover_models,
    get_llm_config_state,
    revert_llm_config_change,
)
from smartrss.llm.prompts import ensure_default_prompts
from smartrss.llm.scheduling import validate_cron_expression, validate_timezone_name
from smartrss.logging import configure_logging
from smartrss.search.fts import reindex_all_items
from smartrss.security.auth import create_pairing_code, revoke_device
from smartrss.security.safe_http import SafeHttpClient, SSRFPolicy
from smartrss.worker.llm_slot import load_effective_llm_config
from smartrss.worker.runner import run_worker_daemon, run_worker_once
from smartrss.worker.stages.cluster_item import backfill_unclustered_items, re_embed_items
from smartrss.worker.stages.enrich_item import backfill_unenriched_items
from smartrss.worker.stages.extract_content import repair_duplicate_extracted_bodies
from smartrss.worker.stages.fetch_audio import enqueue_or_merge_audio_job

app = typer.Typer(name="smartrss", no_args_is_help=True)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit(code=0)


@app.callback()
def _root_callback(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Print the SmartRSS version and exit.",
    ),
) -> None:
    """SmartRSS server administration and worker CLI."""


pair_app = typer.Typer(help="Device pairing commands", no_args_is_help=True)
devices_app = typer.Typer(help="Device management commands", no_args_is_help=True)
worker_app = typer.Typer(help="Background worker commands", no_args_is_help=True)
settings_app = typer.Typer(help="Database app_settings commands", no_args_is_help=True)
db_app = typer.Typer(help="Database migration and operational commands", no_args_is_help=True)
search_app = typer.Typer(help="Full-text search index commands", no_args_is_help=True)
feeds_app = typer.Typer(help="Headless feed management commands", no_args_is_help=True)
llm_app = typer.Typer(
    help="Local LLM catalog, config, health and backfill commands", no_args_is_help=True
)
llm_config_app = typer.Typer(help="Effective LLM model and context commands", no_args_is_help=True)
llm_app.add_typer(llm_config_app, name="config")
cluster_app = typer.Typer(help="Story clustering and embedding commands", no_args_is_help=True)
research_app = typer.Typer(help="Mini-research and PDF commands", no_args_is_help=True)
eval_app = typer.Typer(help="Offline relevance evaluation commands", no_args_is_help=True)
feedback_app = typer.Typer(help="Explicit user feedback summary commands", no_args_is_help=True)
digest_app = typer.Typer(help="Digest and podcast curation commands", no_args_is_help=True)
audio_app = typer.Typer(help="Podcast audio and transcript commands", no_args_is_help=True)
audio_config_app = typer.Typer(help="Effective audio configuration commands", no_args_is_help=True)
audio_app.add_typer(audio_config_app, name="config")

app.add_typer(pair_app, name="pair")
app.add_typer(devices_app, name="devices")
app.add_typer(worker_app, name="worker")
app.add_typer(settings_app, name="settings")
app.add_typer(db_app, name="db")
app.add_typer(search_app, name="search")
app.add_typer(feeds_app, name="feeds")
app.add_typer(llm_app, name="llm")
app.add_typer(cluster_app, name="cluster")
app.add_typer(research_app, name="research")
app.add_typer(eval_app, name="eval")
app.add_typer(feedback_app, name="feedback")
app.add_typer(digest_app, name="digest")
app.add_typer(audio_app, name="audio")

EX_CONFIG = 78
EX_TEMPFAIL = 75

VALID_SETTINGS_MIN: dict[str, int] = {
    "backfill_cap": 0,
    "default_expiration_days": 0,
    "default_poll_interval_minutes": 5,
    "llm_quiet_hours_start": 0,
    "llm_quiet_hours_end": 0,
    "enrichment_window_minutes": 5,
    "cluster_window_hours": 1,
    "cluster_max_span_hours": 1,
    "research_max_sources_per_item": 1,
    "research_max_pdf_mb": 1,
    "research_max_html_mb": 1,
    "research_max_pdf_pages": 5,
    "research_max_hops_cap": 1,
    "research_timeout_seconds": 5,
    "calibration_max_examples": 0,
    "digest_highlight_tier": 1,
}
VALID_SETTINGS_MAX: dict[str, int] = {
    "backfill_cap": 500,
    "default_expiration_days": 3650,
    "default_poll_interval_minutes": 10080,
    "llm_quiet_hours_start": 23,
    "llm_quiet_hours_end": 23,
    "enrichment_window_minutes": 1440,
    "cluster_window_hours": 720,
    "cluster_max_span_hours": 2160,
    "research_max_sources_per_item": 5,
    "research_max_pdf_mb": 50,
    "research_max_html_mb": 20,
    "research_max_pdf_pages": 200,
    "research_max_hops_cap": 2,
    "research_timeout_seconds": 120,
    "calibration_max_examples": 12,
    "digest_highlight_tier": 5,
}
BOOL_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "llm_paused",
        "llm_quiet_hours_enabled",
        "clustering_enabled",
        "cluster_borderline_llm_enabled",
        "research_enabled",
        "research_auto_heuristic_enabled",
        "calibration_enabled",
    }
)
STR_SETTING_KEYS: frozenset[str] = frozenset(
    {"enrichment_schedule_mode", "enrichment_cron_expression", "enrichment_timezone"}
)
JSON_SETTING_KEYS: frozenset[str] = frozenset(
    {"cluster_model_thresholds", "digest_coverage_model_thresholds"}
)
ALL_SETTING_KEYS: frozenset[str] = (
    frozenset(VALID_SETTINGS_MIN) | BOOL_SETTING_KEYS | STR_SETTING_KEYS | JSON_SETTING_KEYS
)


@pair_app.command("create")
def pair_create(
    name: str = typer.Option(..., "--name", help="Human-readable device name"),
    platform: Literal["ubuntu", "android", "web"] = typer.Option(
        "ubuntu", "--platform", help="Client platform"
    ),
) -> None:
    """Generate a one-time 5-minute pairing code for a new device."""
    cfg = get_settings()

    async def _run() -> None:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                created = await create_pairing_code(session, device_name=name, platform=platform)
                await session.commit()
            typer.echo(f"Pairing code: {created.code}")
            typer.echo(f"Device name:  {name} ({platform})")
            typer.echo(f"Expires at:   {created.expires_at.isoformat()}")
        finally:
            await engine.dispose()

    asyncio.run(_run())


@devices_app.command("list")
def devices_list() -> None:
    """List all paired and revoked devices."""
    cfg = get_settings()

    async def _run() -> None:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                rows = (
                    (await session.execute(sa.select(Device).order_by(Device.created_at.asc())))
                    .scalars()
                    .all()
                )
            if not rows:
                typer.echo("No devices paired.")
                return
            for d in rows:
                status_str = f"REVOKED ({d.revoked_at.isoformat()})" if d.revoked_at else "active"
                last_seen = d.last_seen_at.isoformat() if d.last_seen_at else "never"
                typer.echo(
                    f"{d.id}  {d.platform:<8}  {status_str:<32}  last_seen={last_seen}  {d.name}"
                )
        finally:
            await engine.dispose()

    asyncio.run(_run())


@devices_app.command("revoke")
def devices_revoke(
    device_id: uuid.UUID = typer.Argument(..., help="Device UUID to revoke"),
) -> None:
    """Revoke a device's bearer token immediately."""
    cfg = get_settings()

    async def _run() -> None:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                revoked = await revoke_device(session, device_id)
                if revoked is None:
                    typer.echo(f"Device not found: {device_id}", err=True)
                    raise typer.Exit(code=1)
                await session.commit()
            typer.echo(f"Revoked device {revoked.id} ({revoked.name})")
        finally:
            await engine.dispose()

    asyncio.run(_run())


@worker_app.command("run")
def worker_run() -> None:
    """Run the continuous background worker daemon (refuses to start if WORKER_MODE=cron)."""
    cfg = get_settings()
    if cfg.worker_mode == "cron":
        typer.echo(
            "Refusing to start continuous worker daemon because WORKER_MODE=cron. "
            "Use `smartrss worker run-once` from host cron or set WORKER_MODE=daemon.",
            err=True,
        )
        raise typer.Exit(code=EX_CONFIG)

    configure_logging(cfg.log_level)

    async def _run() -> None:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        policy = SSRFPolicy(extra_blocked_cidrs=cfg.ssrf_blocked_cidrs)
        async with SafeHttpClient(policy=policy) as http_client:
            try:
                await run_worker_daemon(
                    factory,
                    http_client,
                    engine=engine,
                    concurrency=cfg.worker_io_concurrency,
                    poll_interval_seconds=float(cfg.worker_poll_interval_seconds),
                    settings=cfg,
                )
            finally:
                try:
                    await asyncio.wait_for(engine.dispose(), timeout=0.5)
                except TimeoutError:
                    logging.getLogger(__name__).warning("Timed out disposing DB engine on shutdown")

    asyncio.run(_run())


@worker_app.command("run-once")
def worker_run_once_cmd(
    stage: Literal[
        "all", "poll", "extract", "cluster", "enrich", "audio", "expire", "maintenance"
    ] = typer.Option("all", "--stage", help="Pipeline stage(s) to run"),
    feed: uuid.UUID | None = typer.Option(None, "--feed", help="Restrict to single feed UUID"),
    force_poll: bool = typer.Option(False, "--force-poll", help="Ignore next_fetch_at"),
    max_duration: int = typer.Option(
        1800, "--max-duration", min=1, help="Max wall-clock duration in seconds"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Run one cron-friendly batch pass (exit 0=completed, 2=partial, 1=failed)."""
    cfg = get_settings()
    if not json_output:
        configure_logging(cfg.log_level)

    async def _run() -> int:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        policy = SSRFPolicy(extra_blocked_cidrs=cfg.ssrf_blocked_cidrs)
        async with SafeHttpClient(policy=policy) as http_client:
            try:
                summary = await run_worker_once(
                    engine,
                    factory,
                    http_client,
                    stage=stage,
                    feed_id=feed,
                    force_poll=force_poll,
                    max_duration_seconds=float(max_duration),
                    concurrency=cfg.worker_io_concurrency,
                    settings=cfg,
                )
            finally:
                await engine.dispose()

        if json_output:
            typer.echo(json.dumps(summary.to_dict()))
        else:
            typer.echo(
                f"status={summary.status} duration_ms={summary.duration_ms} "
                f"feeds_polled={summary.feeds_polled} not_modified={summary.feeds_not_modified} "
                f"ingested={summary.items_ingested} extracted={summary.items_extracted} "
                f"clustered={summary.items_clustered} researched={summary.items_researched} "
                f"enriched={summary.items_enriched} "
                f"audio_fetched={summary.audio_fetched} "
                f"audio_transcribed={summary.audio_transcribed} "
                f"llm_ms={summary.total_llm_ms} audio_gpu_ms={summary.total_audio_gpu_ms} "
                f"failed={summary.jobs_failed} "
                f"deferred={summary.jobs_deferred}"
            )
        return summary.exit_code

    exit_code = asyncio.run(_run())
    raise typer.Exit(code=exit_code)


def _parse_and_validate_setting(
    key: str, raw_value: str | int | bool | Mapping[str, object]
) -> int | bool | str | dict[str, dict[str, float]] | dict[str, float]:
    if key not in ALL_SETTING_KEYS:
        raise ValueError(f"Unsupported key {key!r}. Allowed: {', '.join(sorted(ALL_SETTING_KEYS))}")
    if key in JSON_SETTING_KEYS:
        if isinstance(raw_value, str):
            try:
                parsed_json = json.loads(raw_value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{key} must be valid JSON: {exc}") from exc
        else:
            parsed_json = raw_value
        if key == "digest_coverage_model_thresholds":
            return validate_digest_coverage_thresholds(parsed_json)
        return validate_cluster_model_thresholds(parsed_json)
    if key in BOOL_SETTING_KEYS:
        if isinstance(raw_value, bool):
            return raw_value
        cleaned = str(raw_value).strip().lower()
        if cleaned in ("true", "1", "yes", "on"):
            return True
        if cleaned in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"{key} must be a boolean (true/false), got {raw_value!r}")
    if key in VALID_SETTINGS_MIN:
        if isinstance(raw_value, (bool, Mapping)):
            raise ValueError(f"{key} must be an integer, got {type(raw_value).__name__}")
        try:
            int_val = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer, got {raw_value!r}") from exc
        min_val = VALID_SETTINGS_MIN[key]
        max_val = VALID_SETTINGS_MAX[key]
        if int_val < min_val or int_val > max_val:
            raise ValueError(f"{key} must be between {min_val} and {max_val}, got {int_val}")
        return int_val
    str_val = str(raw_value).strip()
    if key == "enrichment_schedule_mode":
        if str_val not in ("continuous", "cron_window"):
            raise ValueError("enrichment_schedule_mode must be 'continuous' or 'cron_window'")
        return str_val
    if key == "enrichment_cron_expression":
        return validate_cron_expression(str_val)
    return validate_timezone_name(str_val)


@settings_app.command("get")
def settings_get() -> None:
    """Print current authoritative database app_settings."""
    cfg = get_settings()

    async def _run() -> None:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                row = await session.get(AppSettings, 1)
                if row is None:
                    typer.echo("app_settings row not initialized", err=True)
                    raise typer.Exit(code=1)
                typer.echo(
                    json.dumps(
                        {
                            "backfill_cap": row.backfill_cap,
                            "default_expiration_days": row.default_expiration_days,
                            "default_poll_interval_minutes": row.default_poll_interval_minutes,
                            "llm_paused": row.llm_paused,
                            "llm_quiet_hours_enabled": row.llm_quiet_hours_enabled,
                            "llm_quiet_hours_start": row.llm_quiet_hours_start,
                            "llm_quiet_hours_end": row.llm_quiet_hours_end,
                            "enrichment_schedule_mode": row.enrichment_schedule_mode,
                            "enrichment_cron_expression": row.enrichment_cron_expression,
                            "enrichment_window_minutes": row.enrichment_window_minutes,
                            "enrichment_timezone": row.enrichment_timezone,
                            "clustering_enabled": row.clustering_enabled,
                            "cluster_window_hours": row.cluster_window_hours,
                            "cluster_max_span_hours": row.cluster_max_span_hours,
                            "cluster_borderline_llm_enabled": row.cluster_borderline_llm_enabled,
                            "cluster_model_thresholds": row.cluster_model_thresholds,
                            "research_enabled": row.research_enabled,
                            "research_auto_heuristic_enabled": row.research_auto_heuristic_enabled,
                            "research_max_sources_per_item": row.research_max_sources_per_item,
                            "research_max_pdf_mb": row.research_max_pdf_mb,
                            "research_max_html_mb": row.research_max_html_mb,
                            "research_max_pdf_pages": row.research_max_pdf_pages,
                            "research_max_hops_cap": row.research_max_hops_cap,
                            "research_timeout_seconds": row.research_timeout_seconds,
                            "calibration_enabled": row.calibration_enabled,
                            "calibration_max_examples": row.calibration_max_examples,
                            "digest_highlight_tier": row.digest_highlight_tier,
                            "digest_coverage_model_thresholds": (
                                row.digest_coverage_model_thresholds
                            ),
                            "last_retention_cleanup_at": (
                                row.last_retention_cleanup_at.isoformat()
                                if row.last_retention_cleanup_at
                                else None
                            ),
                            "updated_at": row.updated_at.isoformat(),
                        },
                        indent=2,
                    )
                )
        finally:
            await engine.dispose()

    asyncio.run(_run())


@settings_app.command("set")
def settings_set(
    key: str = typer.Argument(
        ...,
        help="Setting key (e.g. backfill_cap, llm_paused, enrichment_schedule_mode, ...)",
    ),
    value: str = typer.Argument(..., help="Setting value"),
) -> None:
    """Update a database app_settings key and emit an app_settings sync event."""
    try:
        parsed_val = _parse_and_validate_setting(key, value)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None

    cfg = get_settings()

    async def _run() -> None:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        models_to_unload: list[str | None] = []
        paused_now = False
        try:
            async with factory() as session:
                row_before = await session.get(AppSettings, 1)
                was_paused = bool(row_before.llm_paused) if row_before is not None else False
                row_after = await update_app_setting(session, key=key, value=parsed_val)
                paused_now = (not was_paused) and bool(row_after.llm_paused)
                if paused_now:
                    eff_llm = resolve_effective_llm_config(row_after, cfg)
                    models_to_unload.append(eff_llm.chat_model)
                    if cfg.llm_chat_model.strip() != eff_llm.chat_model:
                        models_to_unload.append(cfg.llm_chat_model)
                await session.commit()
            typer.echo(f"Updated {key}={parsed_val}")
            if paused_now:
                async with LLMAdapter(cfg) as adapter:
                    unload_res = await adapter.unload_models(models_to_unload)
                    embed_unload_res = await adapter.unload_embed_model()
                combined_errors = {**unload_res.errors, **embed_unload_res.errors}
                if combined_errors:
                    typer.echo(
                        f"Warning: LLM unload on pause had errors: {combined_errors}",
                        err=True,
                    )
        finally:
            await engine.dispose()

    asyncio.run(_run())


async def update_app_setting(
    session: AsyncSession,
    *,
    key: str,
    value: int | bool | str | Mapping[str, object],
) -> AppSettings:
    """Update an app_settings column, stamp updated_at, and emit app_settings sync upsert."""
    validated = _parse_and_validate_setting(key, value)
    row = await session.get(AppSettings, 1)
    if row is None:
        raise RuntimeError("app_settings singleton row (id=1) is missing")

    setattr(row, key, validated)
    row.updated_at = datetime.now(UTC)
    await session.flush()
    await sync_log.record(session, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")])
    return row


@db_app.command("migrate")
def db_migrate(
    database_url: str | None = typer.Option(None, "--database-url", help="Override DATABASE_URL"),
) -> None:
    """Apply Alembic migrations up to head and seed default prompt revisions (W-06)."""
    ini_path = _find_alembic_ini()
    alembic_cfg = AlembicConfig(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(ini_path.parent / "alembic"))
    url = database_url or os.environ.get("DATABASE_URL") or get_settings().database_url
    alembic_cfg.set_main_option("sqlalchemy.url", url)
    alembic_command.upgrade(alembic_cfg, "head")

    async def _post_migrate() -> tuple[int, int]:
        engine = build_engine(url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                inserted = await ensure_default_prompts(session)
                await session.commit()
            repair_res = await repair_duplicate_extracted_bodies(factory)
            return inserted, repair_res.items_downgraded
        finally:
            await engine.dispose()

    seeded, repaired = asyncio.run(_post_migrate())
    typer.echo(
        f"Database migrated to head (default prompts added: {seeded}, "
        f"boilerplate items repaired: {repaired})."
    )


@db_app.command("rotate-epoch")
def db_rotate_epoch(
    database_url: str | None = typer.Option(
        None,
        "--database-url",
        help="Explicit target database URL (mutually exclusive with --database-url-env)",
    ),
    database_url_env: str | None = typer.Option(
        None,
        "--database-url-env",
        help="Name of env var holding the explicit target database URL (avoids argv exposure)",
    ),
) -> None:
    """Rotate sync_state.instance_epoch on the explicitly specified target database."""
    target_url: str | None = None
    if database_url and database_url_env:
        typer.echo("Pass either --database-url or --database-url-env, not both", err=True)
        raise typer.Exit(code=2)
    if database_url_env:
        target_url = os.environ.get(database_url_env, "").strip()
        if not target_url:
            typer.echo(f"Environment variable {database_url_env!r} is unset or empty", err=True)
            raise typer.Exit(code=2)
    elif database_url:
        target_url = database_url.strip()

    if not target_url:
        typer.echo("Either --database-url or --database-url-env is required", err=True)
        raise typer.Exit(code=2)

    async def _run() -> None:
        engine = build_engine(target_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                state = (
                    await session.execute(
                        sa.select(SyncState).where(SyncState.id == 1).with_for_update()
                    )
                ).scalar_one()
                old_epoch = state.instance_epoch
                new_epoch = uuid.uuid4()
                while new_epoch == old_epoch:
                    new_epoch = uuid.uuid4()
                state.instance_epoch = new_epoch
                state.updated_at = datetime.now(UTC)
                await session.commit()
            typer.echo(f"Rotated instance_epoch: {old_epoch} -> {new_epoch}")
        finally:
            await engine.dispose()

    asyncio.run(_run())


@db_app.command("recanonicalize")
def db_recanonicalize(
    batch_size: int = typer.Option(500, "--batch-size", min=1, max=5000, help="Rows per commit"),
) -> None:
    """Recompute items.canonical_url under current url_canon rules and emit sync upserts (E-12)."""
    cfg = get_settings()

    async def _run() -> int:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            return await recanonicalize_all_items(factory, batch_size=batch_size)
        finally:
            await engine.dispose()

    updated = asyncio.run(_run())
    typer.echo(f"Recanonicalized {updated} items.")


@db_app.command("repair-boilerplate")
def db_repair_boilerplate(
    window_hours: int | None = typer.Option(
        None,
        "--window-hours",
        min=1,
        max=720,
        help="Override cluster_window_hours for duplicate-body matching",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Downgrade stored duplicate-body boilerplate items and enqueue repair jobs (Y-05)."""
    cfg = get_settings()

    async def _run() -> dict[str, int]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            res = await repair_duplicate_extracted_bodies(factory, window_hours=window_hours)
            return {
                "duplicate_hashes_found": res.duplicate_hashes_found,
                "items_downgraded": res.items_downgraded,
                "recluster_enqueued": res.recluster_enqueued,
            }
        finally:
            await engine.dispose()

    payload = asyncio.run(_run())
    if json_output:
        typer.echo(json.dumps(payload))
    else:
        typer.echo(
            f"duplicate_hashes={payload['duplicate_hashes_found']} "
            f"downgraded={payload['items_downgraded']} "
            f"recluster_enqueued={payload['recluster_enqueued']}"
        )


@search_app.command("reindex")
def search_reindex(
    batch_size: int = typer.Option(500, "--batch-size", min=1, max=5000, help="Rows per commit"),
) -> None:
    """Rebuild items.search_vector across all archive items using configured FTS_LANGUAGE."""
    cfg = get_settings()

    async def _run() -> int:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            return await reindex_all_items(
                factory,
                fts_language=cfg.fts_language,
                batch_size=batch_size,
            )
        finally:
            await engine.dispose()

    count = asyncio.run(_run())
    typer.echo(f"Reindexed {count} items using FTS_LANGUAGE={cfg.fts_language}.")


@feeds_app.command("list")
def feeds_list(
    status_filter: Literal["active", "paused", "muted", "unsubscribed"] | None = typer.Option(
        None, "--status", help="Filter by feed status"
    ),
    health_state: Literal["healthy", "degraded", "broken", "gone"] | None = typer.Option(
        None, "--health", help="Filter by feed health state"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON array to stdout"),
) -> None:
    """List subscribed feeds (1d-ops, E-11)."""
    cfg = get_settings()

    async def _run() -> list[dict[str, str | None]]:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                rows = await list_feeds_query(
                    session, status_filter=status_filter, health_state=health_state
                )
            return [
                {
                    "id": str(f.id),
                    "status": f.status,
                    "health_state": f.health_state,
                    "title": f.title,
                    "feed_url": f.feed_url,
                    "category_id": str(f.category_id) if f.category_id else None,
                }
                for f in rows
            ]
        finally:
            await engine.dispose()

    items = asyncio.run(_run())
    if json_output:
        typer.echo(json.dumps(items, indent=2))
        return
    if not items:
        typer.echo("No feeds found.")
        return
    for item in items:
        typer.echo(
            f"{item['id']}  {item['status']!s:<12}  {item['health_state']!s:<8}  "
            f"{item['title']}  {item['feed_url']}"
        )


@feeds_app.command("discover")
def feeds_discover(
    url: str = typer.Argument(..., help="Site or feed URL to discover RSS/Atom feeds from"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Discover RSS/Atom feeds from a site URL via SafeHttpClient (FR-DIG-07, 1h §8.3)."""
    cfg = get_settings()

    async def _run() -> tuple[int, list[dict[str, object]], str | None]:
        policy = SSRFPolicy(extra_blocked_cidrs=cfg.ssrf_blocked_cidrs)
        async with SafeHttpClient(policy=policy) as http_client:
            try:
                cands = await discover_feeds(http_client, url)
            except FeedValidationError as exc:
                return 2, [], str(exc)
            except FeedDiscoveryUnreachableError as exc:
                return EX_TEMPFAIL, [], str(exc)
        return (
            0,
            [
                {
                    "feed_url": c.feed_url,
                    "title": c.title,
                    "feed_type": c.feed_type,
                    "source": c.source,
                    "platform": c.platform,
                    "suggested_content_kind": c.suggested_content_kind,
                }
                for c in cands
            ],
            None,
        )

    code, cands, err_msg = asyncio.run(_run())
    if err_msg is not None:
        if json_output:
            typer.echo(json.dumps({"input_url": url.strip(), "error": err_msg, "candidates": []}))
        else:
            typer.echo(f"ERROR: {err_msg}", err=True)
        raise typer.Exit(code=code)

    if json_output:
        typer.echo(json.dumps({"input_url": url.strip(), "candidates": cands}, indent=2))
        return
    if not cands:
        typer.echo(f"No RSS or Atom feeds found at {url.strip()}")
        return
    for c in cands:
        plat = f" [{c['platform']}]" if c.get("platform") else ""
        sug = (
            f" (suggested: {c['suggested_content_kind']})"
            if c.get("suggested_content_kind")
            else ""
        )
        typer.echo(f"{c['feed_url']}  {c.get('title') or '(untitled)'}{plat} ({c['source']}){sug}")


@feeds_app.command("add")
def feeds_add(
    url: str = typer.Argument(..., help="Feed URL (or site URL with --discover)"),
    title: str | None = typer.Option(None, "--title", help="Optional display title"),
    category: str | None = typer.Option(
        None, "--category", help="Category UUID or existing category name"
    ),
    create_category: bool = typer.Option(
        False,
        "--create-category",
        help="Create the named category if it does not already exist (O-05)",
    ),
    poll_interval: int | None = typer.Option(
        None, "--poll-interval", min=5, max=10080, help="Poll interval in minutes"
    ),
    no_full_text: bool = typer.Option(
        False, "--no-full-text", help="Disable full-text extraction for this feed"
    ),
    content_kind: str = typer.Option(
        "article",
        "--content-kind",
        help="Feed content kind: article | digest | podcast (FR-DIG-01)",
    ),
    audio_mode: str | None = typer.Option(
        None,
        "--audio-mode",
        help="Per-feed audio policy mode: off | on_demand (FR-AUD-02)",
    ),
    audio_language: str | None = typer.Option(
        None,
        "--audio-language",
        help="Per-feed audio language override (ISO-639-1 or 'auto')",
    ),
    audio_keep_days: int | None = typer.Option(
        None,
        "--audio-keep-days",
        help="Per-feed audio cache retention days override (0..ceiling)",
    ),
    discover: bool = typer.Option(
        False,
        "--discover",
        help="Auto-discover RSS/Atom feed from a bare site URL before subscribing (FR-DIG-07)",
    ),
    if_not_exists: bool = typer.Option(
        False,
        "--if-not-exists",
        help="Exit 0 if already active (or 3 if paused/muted) instead of failing",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Subscribe to a feed (or reactivate an unsubscribed feed) headlessly (1d-ops, E-11)."""
    cleaned_kind = content_kind.strip().lower()
    if cleaned_kind not in VALID_CONTENT_KINDS:
        msg = f"Invalid --content-kind {content_kind!r}; expected article | digest | podcast"
        if json_output:
            typer.echo(json.dumps({"error": msg}))
        else:
            typer.echo(f"ERROR: {msg}", err=True)
        raise typer.Exit(code=2)
    typed_kind: ContentKind = cleaned_kind  # type: ignore[assignment]

    cfg = get_settings()
    cat_id: uuid.UUID | None = None
    cat_name: str | None = None
    if category is not None:
        try:
            cat_id = uuid.UUID(category.strip())
        except ValueError:
            cat_name = category

    fields_set: set[str] = set()
    if no_full_text:
        fields_set.add("fetch_full_text")
    if typed_kind != "article":
        fields_set.add("content_kind")

    audio_policy_input: dict[str, object] | None = None
    if audio_mode is not None or audio_language is not None or audio_keep_days is not None:
        audio_policy_input = {
            "mode": audio_mode if audio_mode is not None else "on_demand",
            "language": audio_language,
            "keep_audio_days": audio_keep_days,
        }
        try:
            normalize_audio_policy(
                audio_policy_input,
                ceiling_max_retention_days=cfg.audio_ceiling_max_retention_days,
            )
        except AudioPolicyValidationError as exc:
            if json_output:
                typer.echo(json.dumps({"error": str(exc)}))
            else:
                typer.echo(f"ERROR: {exc}", err=True)
            raise typer.Exit(code=2) from None
        fields_set.add("audio_policy")

    async def _run() -> tuple[int, dict[str, object], str | None]:
        policy = SSRFPolicy(extra_blocked_cidrs=cfg.ssrf_blocked_cidrs)
        target_url = url
        target_title = title
        if discover:
            async with SafeHttpClient(policy=policy) as http_client:
                try:
                    cands = await discover_feeds(http_client, url)
                except FeedValidationError as exc:
                    return 2, {"error": str(exc)}, str(exc)
                except FeedDiscoveryUnreachableError as exc:
                    return EX_TEMPFAIL, {"error": str(exc)}, str(exc)
            if len(cands) == 0:
                return (
                    2,
                    {"error": "No RSS or Atom feed found at the provided URL"},
                    ("No RSS or Atom feed found at the provided URL"),
                )
            if len(cands) > 1:
                return (
                    2,
                    {
                        "error": "Multiple feeds discovered; select one to subscribe",
                        "candidates": [c.feed_url for c in cands],
                    },
                    (
                        "Multiple feeds discovered; pass the exact feed URL from "
                        "`smartrss feeds discover`"
                    ),
                )
            target_url = cands[0].feed_url
            if not target_title and cands[0].title:
                target_title = cands[0].title

        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with factory() as session:
                try:
                    feed, reactivated = await create_or_reactivate_feed(
                        session,
                        policy,
                        feed_url=target_url,
                        title=target_title,
                        category_id=cat_id,
                        category_name=cat_name,
                        create_category_if_missing=create_category,
                        poll_interval_minutes=poll_interval,
                        fetch_full_text=not no_full_text,
                        content_kind=typed_kind,
                        audio_policy=audio_policy_input,
                        fields_set=fields_set,
                        ceiling_max_retention_days=cfg.audio_ceiling_max_retention_days,
                    )
                    await session.commit()
                except (FeedValidationError, FeedCategoryNotFoundError) as exc:
                    return 2, {"error": str(exc)}, str(exc)
                except FeedAlreadySubscribedError as exc:
                    payload: dict[str, object] = {
                        "id": str(exc.existing_feed_id),
                        "feed_url": exc.feed_url,
                        "status": exc.existing_status,
                        "created": False,
                        "reactivated": False,
                    }
                    if if_not_exists:
                        code = 0 if exc.existing_status == "active" else 3
                        return code, payload, None
                    return 1, payload, str(exc)
            return (
                0,
                {
                    "id": str(feed.id),
                    "feed_url": feed.feed_url,
                    "title": feed.title,
                    "status": feed.status,
                    "content_kind": feed.content_kind,
                    "category_id": str(feed.category_id) if feed.category_id else None,
                    "created": not reactivated,
                    "reactivated": reactivated,
                },
                None,
            )
        finally:
            await engine.dispose()

    exit_code, payload, err_msg = asyncio.run(_run())
    if err_msg is not None:
        if json_output:
            typer.echo(json.dumps(payload))
        else:
            typer.echo(f"ERROR: {err_msg}", err=True)
        raise typer.Exit(code=exit_code)

    if json_output:
        typer.echo(json.dumps(payload))
    elif not payload.get("created") and not payload.get("reactivated"):
        typer.echo(
            f"Already subscribed (status={payload['status']}): "
            f"{payload['id']} {payload['feed_url']}"
        )
    elif payload.get("reactivated"):
        typer.echo(f"Reactivated feed {payload['id']} ({payload['title']}): {payload['feed_url']}")
    else:
        typer.echo(f"Added feed {payload['id']} ({payload['title']}): {payload['feed_url']}")

    if exit_code != 0:
        raise typer.Exit(code=exit_code)


@feeds_app.command("set-audio")
def feeds_set_audio(
    feed_id: uuid.UUID = typer.Argument(..., help="UUID of the feed to update"),
    mode: str | None = typer.Option(None, "--mode", help="Audio policy mode: off | on_demand"),
    language: str | None = typer.Option(
        None, "--language", help="Language override (ISO-639-1, 'auto', or 'inherit')"
    ),
    keep_audio_days: str | None = typer.Option(
        None,
        "--keep-audio-days",
        help="Retention days override (non-negative integer or 'inherit')",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Update feeds.audio_policy with ceiling validation, LWW stamping & audit (FR-AUD-02)."""
    if mode is None and language is None and keep_audio_days is None:
        typer.echo("ERROR: Pass at least one of --mode, --language, or --keep-audio-days", err=True)
        raise typer.Exit(code=2)

    cfg = get_settings()

    async def _run() -> tuple[int, dict[str, object], str | None]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with factory() as session:
                feed = (
                    await session.execute(
                        sa.select(Feed).where(Feed.id == feed_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if feed is None:
                    return 1, {"error": f"Feed {feed_id} not found"}, f"Feed {feed_id} not found"

                old_ap = dict(feed.audio_policy or DEFAULT_AUDIO_POLICY)
                candidate: dict[str, object] = dict(old_ap)
                if mode is not None:
                    candidate["mode"] = mode
                if language is not None:
                    candidate["language"] = (
                        None
                        if language.strip().lower() in ("inherit", "default", "none", "")
                        else language
                    )
                if keep_audio_days is not None:
                    cleaned_days = keep_audio_days.strip().lower()
                    if cleaned_days in ("inherit", "default", "none", ""):
                        candidate["keep_audio_days"] = None
                    else:
                        try:
                            candidate["keep_audio_days"] = int(cleaned_days)
                        except ValueError:
                            msg = f"Invalid --keep-audio-days value: {keep_audio_days!r}"
                            return 2, {"error": msg}, msg

                try:
                    new_ap = normalize_audio_policy(
                        candidate,
                        ceiling_max_retention_days=cfg.audio_ceiling_max_retention_days,
                    )
                except AudioPolicyValidationError as exc:
                    return 2, {"error": str(exc)}, str(exc)

                now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
                field_ts = dict(feed.field_updated_at or {})
                stamp_audio_policy_fields(field_ts, old_ap, new_ap, now, feed.created_at)
                feed.audio_policy = new_ap
                feed.field_updated_at = field_ts
                feed.updated_at = now
                record_audio_policy_audit(
                    session,
                    feed_id=feed.id,
                    previous_policy=old_ap,
                    new_policy=new_ap,
                    origin="cli",
                    effective_ts=now,
                    server_now=now,
                )
                await sync_log.record(session, [SyncEvent("feed", feed.id, "upsert")])
                await session.commit()
                return (
                    0,
                    {
                        "feed_id": str(feed.id),
                        "title": feed.title,
                        "audio_policy": new_ap,
                    },
                    None,
                )
        finally:
            await engine.dispose()

    code, payload, err_msg = asyncio.run(_run())
    if err_msg is not None:
        if json_output:
            typer.echo(json.dumps(payload))
        else:
            typer.echo(f"ERROR: {err_msg}", err=True)
        raise typer.Exit(code=code)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(f"Updated audio_policy for {payload['feed_id']}: {payload['audio_policy']}")


async def _enqueue_digest_reprocess(
    session: AsyncSession,
    *,
    feed_id: uuid.UUID,
    limit: int,
) -> dict[str, int]:
    from smartrss.db.models import Feed, Item
    from smartrss.jobs.queue import DEFAULT_ENRICH_MAX_ATTEMPTS, enqueue_or_mark_rerun

    feed = (
        await session.execute(sa.select(Feed).where(Feed.id == feed_id).with_for_update())
    ).scalar_one_or_none()
    if feed is None:
        raise ValueError(f"Feed {feed_id} not found")
    if feed.content_kind == "article":
        raise RuntimeError("Feed content_kind must be 'digest' or 'podcast' to reprocess")

    recent_items = list(
        (
            await session.execute(
                sa.select(Item.id, Item.extracted_html)
                .where(Item.feed_id == feed_id, Item.state.in_(("unread", "read")))
                .order_by(
                    sa.func.coalesce(Item.published_at, Item.fetched_at).desc(), Item.id.desc()
                )
                .limit(limit)
            )
        ).all()
    )
    queued_extract = 0
    queued_enrich = 0
    skipped = 0
    for row in recent_items:
        if feed.fetch_full_text and row.extracted_html is None:
            job_id, rerun_id = await enqueue_or_mark_rerun(
                session,
                job_type="extract_content",
                dedupe_key=f"item:{row.id}",
                feed_id=feed.id,
                item_id=row.id,
                priority=30,
                payload={"is_backfill": False, "force_enrich": True},
                bump_existing=True,
            )
            if job_id is not None or rerun_id is not None:
                queued_extract += 1
            else:
                skipped += 1
        else:
            job_id, rerun_id = await enqueue_or_mark_rerun(
                session,
                job_type="enrich_item",
                dedupe_key=f"item:{row.id}",
                feed_id=feed.id,
                item_id=row.id,
                priority=30,
                max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                payload={"is_backfill": False, "force": True},
                bump_existing=True,
            )
            if job_id is not None or rerun_id is not None:
                queued_enrich += 1
            else:
                skipped += 1
    return {
        "queued_extract": queued_extract,
        "queued_enrich": queued_enrich,
        "skipped": skipped,
    }


@feeds_app.command("set-kind")
def feeds_set_kind(
    feed_id: uuid.UUID = typer.Argument(..., help="UUID of the feed to update"),
    content_kind: str = typer.Argument(..., help="New content kind: article | digest | podcast"),
    reprocess_recent: int = typer.Option(
        0,
        "--reprocess-recent",
        min=0,
        max=50,
        help="Optionally enqueue digest reprocessing for N newest items (when digest/podcast)",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Update feeds.content_kind with C7 monotonic LWW stamping & sync event (1h §8.3)."""
    from smartrss.db.models import Feed

    cleaned = content_kind.strip().lower()
    if cleaned not in VALID_CONTENT_KINDS:
        typer.echo(
            f"ERROR: Invalid content_kind {content_kind!r}; expected article | digest | podcast",
            err=True,
        )
        raise typer.Exit(code=2)

    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with factory() as session:
                feed = (
                    await session.execute(
                        sa.select(Feed).where(Feed.id == feed_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if feed is None:
                    raise ValueError(f"Feed {feed_id} not found")
                now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
                field_ts = dict(feed.field_updated_at or {})
                prev_kind = feed.content_kind
                feed.content_kind = cleaned
                if prev_kind != "article" and cleaned == "article":
                    stored_kind_ts = (
                        parse_field_timestamp(field_ts, "content_kind", feed.created_at)
                        if "content_kind" in field_ts
                        else None
                    )
                    stored_dismiss_ts = (
                        parse_field_timestamp(
                            field_ts, "content_kind_suggestion_dismissed", feed.created_at
                        )
                        if "content_kind_suggestion_dismissed" in field_ts
                        else None
                    )
                    max_stored = max(
                        (t for t in (stored_kind_ts, stored_dismiss_ts) if t is not None),
                        default=None,
                    )
                    eff_ts_iso = compute_online_lww_timestamp(now, max_stored).isoformat()
                    field_ts["content_kind"] = eff_ts_iso
                    feed.content_kind_suggestion_dismissed = True
                    field_ts["content_kind_suggestion_dismissed"] = eff_ts_iso
                    feed.suggested_content_kind = None
                else:
                    stamp_online_lww(field_ts, "content_kind", now, feed.created_at)
                    if cleaned != "article":
                        feed.suggested_content_kind = None
                feed.field_updated_at = field_ts
                feed.updated_at = now
                await sync_log.record(session, [SyncEvent("feed", feed.id, "upsert")])

                reprocess_counts: dict[str, int] | None = None
                if reprocess_recent > 0 and cleaned in ("digest", "podcast"):
                    reprocess_counts = await _enqueue_digest_reprocess(
                        session, feed_id=feed.id, limit=reprocess_recent
                    )
                await session.commit()
                return {
                    "feed_id": str(feed.id),
                    "content_kind": feed.content_kind,
                    "content_kind_suggestion_dismissed": feed.content_kind_suggestion_dismissed,
                    "reprocess": reprocess_counts,
                }
        finally:
            await engine.dispose()

    try:
        out = asyncio.run(_run())
    except ValueError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if json_output:
        typer.echo(json.dumps(out))
    else:
        typer.echo(f"Updated feed {out['feed_id']} content_kind={out['content_kind']}")


@digest_app.command("reprocess")
def digest_reprocess_cmd(
    feed: uuid.UUID = typer.Option(..., "--feed", help="UUID of the digest/podcast feed"),
    limit: int = typer.Option(10, "--limit", min=1, max=50, help="Number of recent items"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Enqueue extraction / forced enrichment for recent items of a digest feed (1h §8.3)."""
    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with factory() as session:
                counts = await _enqueue_digest_reprocess(session, feed_id=feed, limit=limit)
                await session.commit()
                return {"feed_id": str(feed), **counts}
        finally:
            await engine.dispose()

    try:
        out = asyncio.run(_run())
    except (ValueError, RuntimeError) as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if json_output:
        typer.echo(json.dumps(out))
    else:
        typer.echo(
            f"feed_id={out['feed_id']} queued_extract={out['queued_extract']} "
            f"queued_enrich={out['queued_enrich']} skipped={out['skipped']}"
        )


def _read_bounded_opml_source(source: str) -> str:
    """Read UTF-8 OPML from a file path or '-' (stdin), enforcing MAX_OPML_BYTES (S5)."""
    if source == "-":
        raw = sys.stdin.buffer.read(MAX_OPML_BYTES + 1)
    else:
        path = Path(source)
        if not path.is_file():
            raise FeedValidationError(f"OPML file not found: {source}")
        with path.open("rb") as fh:
            raw = fh.read(MAX_OPML_BYTES + 1)

    if len(raw) > MAX_OPML_BYTES:
        raise FeedValidationError(f"OPML input exceeds {MAX_OPML_BYTES} bytes limit")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FeedValidationError(f"OPML input is not valid UTF-8: {exc}") from exc


@feeds_app.command("import-opml")
def feeds_import_opml(
    source: str = typer.Argument(..., help="Path to OPML file, or '-' to read from stdin"),
    default_category: uuid.UUID | None = typer.Option(
        None, "--default-category", help="Optional default category UUID for uncategorized feeds"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Import feeds from an OPML 2.0 file or stdin ('-') headlessly (1d-ops, E-11)."""
    try:
        opml_xml = _read_bounded_opml_source(source)
    except FeedValidationError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=2) from None

    cfg = get_settings()

    async def _run() -> OpmlImportSummary:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        policy = SSRFPolicy(extra_blocked_cidrs=cfg.ssrf_blocked_cidrs)
        try:
            async with factory() as session:
                summary = await import_opml_subscriptions(
                    session,
                    policy,
                    opml_xml=opml_xml,
                    default_category_id=default_category,
                )
                await session.commit()
                return summary
        finally:
            await engine.dispose()

    try:
        summary = asyncio.run(_run())
    except (FeedValidationError, FeedCategoryNotFoundError) as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=2) from None

    if json_output:
        typer.echo(
            json.dumps(
                {
                    "imported": summary.imported,
                    "reactivated": summary.reactivated,
                    "skipped_duplicates": summary.skipped_duplicates,
                    "rejected_invalid": summary.rejected_invalid,
                }
            )
        )
    else:
        typer.echo(
            f"imported={summary.imported} reactivated={summary.reactivated} "
            f"skipped_duplicates={summary.skipped_duplicates} "
            f"rejected_invalid={summary.rejected_invalid}"
        )


@feeds_app.command("export-opml")
def feeds_export_opml(
    output: str = typer.Option(
        "-", "--output", "-o", help="Destination path, or '-' to write XML to stdout"
    ),
) -> None:
    """Export active, paused, and muted feeds as a portability OPML 2.0 XML document (E-11)."""
    cfg = get_settings()

    async def _run() -> str:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                return await export_opml_xml(session)
        finally:
            await engine.dispose()

    xml_str = asyncio.run(_run())
    if output == "-":
        sys.stdout.write(xml_str)
        sys.stdout.flush()
        return

    dest = Path(output)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
    data = xml_str.encode("utf-8")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, dest)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


@llm_app.command("health")
def llm_health_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON health status to stdout"),
) -> None:
    """Probe the configured host-native LLM runtime (exit 0 when status='ok', 1 otherwise)."""
    cfg = get_settings()

    async def _run() -> dict[str, object]:
        app_settings_row: AppSettings | None = None
        try:
            engine = build_engine(cfg.database_url)
            factory = build_sessionmaker(engine)
            try:
                async with factory() as session:
                    app_settings_row = await session.get(AppSettings, 1)
            finally:
                await engine.dispose()
        except Exception:
            app_settings_row = None

        eff_cfg = resolve_effective_llm_config(app_settings_row, cfg)
        async with LLMAdapter(cfg) as adapter:
            st = await adapter.check_llm_health(
                force=True,
                model=eff_cfg.chat_model,
                num_ctx=eff_cfg.num_ctx,
            )
            emb = await adapter.check_embed_health(force=True)
            eff_cfg, fit, gpu_budget_gib, gpu_budget_source = await compute_active_llm_fit(
                app_settings_row,
                adapter,
                cfg,
                server_n_ctx=st.server_n_ctx,
            )
        combined_warnings = list(dict.fromkeys([*st.warnings, *eff_cfg.warnings]))
        return {
            "configured": st.configured,
            "runtime": st.runtime,
            "model_name": st.model_name,
            "status": st.status,
            "available_models_count": st.available_models_count,
            "server_n_ctx": st.server_n_ctx,
            "effective_num_ctx": eff_cfg.num_ctx,
            "chat_model_source": eff_cfg.chat_model_source,
            "num_ctx_source": eff_cfg.num_ctx_source,
            "gpu_budget_gib": gpu_budget_gib,
            "gpu_budget_source": gpu_budget_source,
            "fit_status": fit.fit_status,
            "estimated_memory_gib": fit.estimated_memory_gib,
            "checked_at": st.checked_at.isoformat(),
            "error": st.error,
            "warnings": combined_warnings,
            "embedding": {
                "configured": emb.configured,
                "enabled": emb.enabled,
                "runtime": emb.runtime,
                "model_name": emb.model_name,
                "status": emb.status,
                "checked_at": emb.checked_at.isoformat(),
                "error": emb.error,
                "warnings": emb.warnings,
            },
        }

    payload = asyncio.run(_run())
    emb_payload = payload["embedding"]
    assert isinstance(emb_payload, dict)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        budget_str = (
            f"{payload['gpu_budget_gib']} GiB ({payload['gpu_budget_source']})"
            if payload["gpu_budget_gib"] is not None
            else f"unconfigured ({payload['gpu_budget_source']})"
        )
        typer.echo(
            f"status={payload['status']} runtime={payload['runtime']} "
            f"model={payload['model_name']} ({payload['chat_model_source']}) "
            f"num_ctx={payload['effective_num_ctx']} ({payload['num_ctx_source']}) "
            f"gpu_budget={budget_str} fit={payload['fit_status']} "
            f"available_models={payload['available_models_count']}"
            + (f" server_n_ctx={payload['server_n_ctx']}" if payload["server_n_ctx"] else "")
            + (f" error={payload['error']}" if payload["error"] else "")
        )
        typer.echo(
            f"embedding status={emb_payload['status']} runtime={emb_payload['runtime']} "
            f"model={emb_payload['model_name'] or '(disabled)'}"
            + (f" error={emb_payload['error']}" if emb_payload.get("error") else "")
        )
        if emb_payload["status"] == "model_missing" and emb_payload["runtime"] == "ollama":
            typer.echo(
                f"HINT: Run `ollama pull {emb_payload['model_name']}` on the host to enable "
                "semantic story clustering."
            )
        warnings = payload.get("warnings")
        if isinstance(warnings, list):
            for warn in warnings:
                typer.echo(f"WARNING: {warn}")
        emb_warnings = emb_payload.get("warnings")
        if isinstance(emb_warnings, list):
            for warn in emb_warnings:
                typer.echo(f"WARNING (embedding): {warn}")
    embed_unhealthy = (
        bool(emb_payload["enabled"])
        and bool(emb_payload["configured"])
        and (emb_payload["status"] != "ok")
    )
    if payload["status"] != "ok" or embed_unhealthy:
        raise typer.Exit(code=1)


@llm_app.command("models")
def llm_models_cmd(
    suggest: bool = typer.Option(
        False, "--suggest", help="Print GPU tier recommendation and pull hint if missing"
    ),
    num_ctx: int | None = typer.Option(
        None, "--num-ctx", help="Evaluate GPU fit at this context length"
    ),
    gpu_budget: float | None = typer.Option(
        None, "--gpu-budget", min=4.0, max=512.0, help="Override GPU memory budget in GiB"
    ),
    all_catalog: bool = typer.Option(
        False, "--all-catalog", help="Include non-installed catalog models"
    ),
    all_variants: bool = typer.Option(
        False, "--all-variants", help="Show all -ctx*k variants without collapsing siblings"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON to stdout"),
) -> None:
    """List installed chat models with GPU fit estimates and optional tier suggestion (1k §9.3)."""
    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with LLMAdapter(cfg) as adapter, factory() as session:
                payload = await discover_models(
                    session,
                    adapter,
                    cfg,
                    include_catalog=all_catalog or suggest,
                    num_ctx=num_ctx,
                    refresh=True,
                    collapse_ctx_variants=not all_variants,
                    gpu_budget_override=gpu_budget,
                )
        finally:
            await engine.dispose()

        preset = payload.recommended_preset
        return {
            "runtime": payload.runtime,
            "runtime_status": payload.runtime_status,
            "runtime_error": payload.runtime_error,
            "server_n_ctx": payload.server_n_ctx,
            "eval_num_ctx": payload.eval_num_ctx,
            "gpu_budget_gib": payload.gpu_budget_gib,
            "gpu_budget_source": payload.gpu_budget_source,
            "gpu_tier_gib": payload.gpu_tier_gib,
            "collapsed_variants_count": payload.collapsed_variants_count,
            "effective_config": {
                "chat_model": payload.effective_config.chat_model,
                "chat_model_source": payload.effective_config.chat_model_source,
                "num_ctx": payload.effective_config.num_ctx,
                "num_ctx_source": payload.effective_config.num_ctx_source,
            },
            "recommended_preset": (
                {
                    "tier_gib": preset.tier_gib,
                    "min_budget_gib": preset.min_budget_gib,
                    "label": preset.label,
                    "recommended_model": preset.recommended_model,
                    "recommended_num_ctx": preset.recommended_num_ctx,
                    "provisional": preset.provisional,
                    "installed": payload.recommended_preset_installed,
                    "notes": preset.notes,
                }
                if preset is not None
                else None
            ),
            "models": [
                {
                    "name": m.name,
                    "installed": m.installed,
                    "is_active": m.is_active,
                    "status": m.status,
                    "size_gib": m.size_gib,
                    "kv_mib_per_1k": m.kv_mib_per_1k,
                    "kv_estimated": m.kv_estimated,
                    "trained_ctx": m.trained_ctx,
                    "fit_status": m.fit.fit_status,
                    "estimated_memory_gib": m.fit.estimated_memory_gib,
                    "margin_gib": m.fit.margin_gib,
                    "max_fitting_num_ctx": m.fit.max_fitting_num_ctx,
                    "effective_max_num_ctx": m.fit.effective_max_num_ctx,
                }
                for m in payload.models
            ],
        }

    try:
        data = asyncio.run(_run())
    except LLMConfigError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return

    budget_val = data["gpu_budget_gib"]
    budget_src = data["gpu_budget_source"]
    typer.echo(
        f"Runtime: {data['runtime']} ({data['runtime_status']}) | "
        f"Eval ctx: {data['eval_num_ctx']} | "
        f"GPU budget: {budget_val if budget_val is not None else 'unconfigured'} "
        f"({budget_src})"
    )
    if suggest:
        preset_dict = data["recommended_preset"]
        if isinstance(preset_dict, dict):
            prov = " [PROVISIONAL: APU-calibrated]" if preset_dict["provisional"] else ""
            inst = "installed" if preset_dict["installed"] else "not installed"
            typer.echo(
                f"Suggested preset (tier {preset_dict['tier_gib']} GiB){prov}: "
                f"{preset_dict['recommended_model']} @ "
                f"{preset_dict['recommended_num_ctx']} ctx ({inst})"
            )
            if not preset_dict["installed"] and data["runtime"] == "ollama":
                typer.echo(f"  Install on host: ollama pull {preset_dict['recommended_model']}")
        elif isinstance(budget_val, (int, float)) and budget_val < GPU_TIER_MIN_GIB[16]:
            typer.echo(
                f"No tier preset for {budget_val} GiB (< {GPU_TIER_MIN_GIB[16]} GiB); "
                "showing models that fit"
            )
        else:
            typer.echo("GPU budget unconfigured; pass --gpu-budget <GiB> or set LLM_GPU_BUDGET_GIB")

    models_list = data["models"]
    assert isinstance(models_list, list)
    if not models_list:
        typer.echo("No models found.")
        return

    typer.echo(
        f"{'':2s} {'Model':34s} {'Status':12s} {'Weights':8s} {'KV/1K':7s} "
        f"{'Est.Mem':8s} {'Fit':12s} {'MaxCtx':8s}"
    )
    for row in models_list:
        if not isinstance(row, dict):
            continue
        if suggest and not all_catalog and not row["installed"] and row["fit_status"] != "fits":
            continue
        mark = "*" if row["is_active"] else (" " if row["installed"] else "-")
        wt = f"{row['size_gib']:.2f}G" if row["size_gib"] is not None else "n/a"
        kv_s = f"{row['kv_mib_per_1k']:.1f}M" + ("~" if row["kv_estimated"] else "")
        est = (
            f"{row['estimated_memory_gib']:.2f}G"
            if row["estimated_memory_gib"] is not None
            else "unknown"
        )
        max_ctx_val = row["effective_max_num_ctx"]
        typer.echo(
            f"{mark:2s} {str(row['name'])[:34]:34s} {str(row['status']):12s} "
            f"{wt:8s} {kv_s:7s} {est:8s} {str(row['fit_status']):12s} {max_ctx_val!s:8s}"
        )


@llm_config_app.command("get")
def llm_config_get_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON to stdout"),
) -> None:
    """Show effective Level-1 + Level-2 LLM settings, scaled prompt budgets, and revert target."""
    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with LLMAdapter(cfg) as adapter, factory() as session:
                state = await get_llm_config_state(session, adapter, cfg, audit_limit=10)
        finally:
            await engine.dispose()
        return {
            "runtime": state.runtime,
            "chat_model": state.effective_config.chat_model,
            "chat_model_source": state.effective_config.chat_model_source,
            "num_ctx": state.effective_config.num_ctx,
            "num_ctx_source": state.effective_config.num_ctx_source,
            "raw_chat_model": state.raw_chat_model,
            "raw_num_ctx": state.raw_num_ctx,
            "gpu_budget_gib": state.gpu_budget_gib,
            "gpu_budget_source": state.gpu_budget_source,
            "fit_status": state.fit.fit_status if state.fit is not None else "unknown",
            "estimated_memory_gib": (
                state.fit.estimated_memory_gib if state.fit is not None else None
            ),
            "prompt_budgets": {
                "effective_num_ctx": state.prompt_budgets.effective_num_ctx,
                "max_article_content_tokens": state.prompt_budgets.max_article_content_tokens,
                "max_research_tokens": state.prompt_budgets.max_research_tokens,
                "calibration_budget_tokens": state.prompt_budgets.calibration_budget_tokens,
                "digest_batch_size": state.prompt_budgets.digest_batch_size,
                "digest_transcript_batch_size": state.prompt_budgets.digest_transcript_batch_size,
                "digest_max_output_tokens": state.prompt_budgets.digest_max_output_tokens,
            },
            "can_revert": state.can_revert,
            "revert_target": (
                {
                    "audit_id": str(state.revert_target.audit_id),
                    "effective_chat_model": state.revert_target.effective_chat_model,
                    "effective_num_ctx": state.revert_target.effective_num_ctx,
                }
                if state.revert_target is not None
                else None
            ),
            "entries": [e.to_dict() for e in state.entries],
            "warnings": list(state.effective_config.warnings),
        }

    data = asyncio.run(_run())
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    typer.echo(
        f"chat_model={data['chat_model']} ({data['chat_model_source']}) | "
        f"num_ctx={data['num_ctx']} ({data['num_ctx_source']}) | "
        f"fit={data['fit_status']} ({data['gpu_budget_source']})"
    )
    budgets = data["prompt_budgets"]
    assert isinstance(budgets, dict)
    typer.echo(
        f"budgets: article={budgets['max_article_content_tokens']} "
        f"research={budgets['max_research_tokens']} "
        f"calibration={budgets['calibration_budget_tokens']} "
        f"digest_batch={budgets['digest_batch_size']}/{budgets['digest_transcript_batch_size']}"
    )
    rt = data["revert_target"]
    if isinstance(rt, dict):
        typer.echo(f"revert_target: {rt['effective_chat_model']} @ {rt['effective_num_ctx']}")


@llm_config_app.command("set")
def llm_config_set_cmd(
    model: str | None = typer.Option(None, "--model", help="Set Level-2 chat model"),
    num_ctx: int | None = typer.Option(None, "--num-ctx", help="Set Level-2 context length"),
    reset_model: bool = typer.Option(
        False, "--reset-model", help="Reset chat_model override to Level-1 .env default"
    ),
    reset_num_ctx: bool = typer.Option(
        False, "--reset-num-ctx", help="Reset num_ctx override to Level-1 .env default"
    ),
    confirm_fit: bool = typer.Option(
        False,
        "--confirm-fit",
        help="Confirm tight, unknown, or detected-budget fit warning",
    ),
    notes: str = typer.Option("", "--notes", help="Optional audit note (<= 500 chars)"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON to stdout"),
) -> None:
    """Validate and update Level-2 chat_model / num_ctx (FR-MOD-03, NFR-SEC-06)."""
    if model is not None and reset_model:
        typer.echo("ERROR: Cannot pass both --model and --reset-model", err=True)
        raise typer.Exit(code=2)
    if num_ctx is not None and reset_num_ctx:
        typer.echo("ERROR: Cannot pass both --num-ctx and --reset-num-ctx", err=True)
        raise typer.Exit(code=2)
    set_chat_model = model is not None or reset_model
    set_num_ctx = num_ctx is not None or reset_num_ctx
    if not set_chat_model and not set_num_ctx:
        typer.echo(
            "ERROR: Specify at least one of --model, --reset-model, --num-ctx, or --reset-num-ctx",
            err=True,
        )
        raise typer.Exit(code=2)

    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with LLMAdapter(cfg) as adapter, factory() as session:
                res = await apply_llm_config_change(
                    session,
                    adapter,
                    cfg,
                    chat_model=None if reset_model else model,
                    set_chat_model=set_chat_model,
                    num_ctx=None if reset_num_ctx else num_ctx,
                    set_num_ctx=set_num_ctx,
                    confirm_fit=confirm_fit,
                    actor_type="cli",
                    notes=notes,
                )
        finally:
            await engine.dispose()
        return {
            "changed": res.changed,
            "chat_model": res.effective_config.chat_model,
            "chat_model_source": res.effective_config.chat_model_source,
            "num_ctx": res.effective_config.num_ctx,
            "num_ctx_source": res.effective_config.num_ctx_source,
            "fit_status": res.fit.fit_status,
            "estimated_memory_gib": res.fit.estimated_memory_gib,
            "gpu_budget_gib": res.fit.gpu_budget_gib,
            "gpu_budget_source": res.gpu_budget_source,
            "audit_id": str(res.audit_entry.id) if res.audit_entry is not None else None,
        }

    try:
        data = asyncio.run(_run())
    except LLMConfigError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if json_output:
        typer.echo(json.dumps(data, indent=2))
    else:
        typer.echo(
            f"changed={data['changed']} chat_model={data['chat_model']} "
            f"num_ctx={data['num_ctx']} fit={data['fit_status']} ({data['gpu_budget_source']})"
        )


@llm_config_app.command("revert")
def llm_config_revert_cmd(
    confirm_fit: bool = typer.Option(
        False,
        "--confirm-fit",
        help="Confirm tight, unknown, or detected-budget fit warning",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON to stdout"),
) -> None:
    """Revert Level-2 LLM model/context to the previous set/revert audit entry (MC-10)."""
    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with LLMAdapter(cfg) as adapter, factory() as session:
                res = await revert_llm_config_change(
                    session,
                    adapter,
                    cfg,
                    confirm_fit=confirm_fit,
                    actor_type="cli",
                )
        finally:
            await engine.dispose()
        return {
            "changed": res.changed,
            "chat_model": res.effective_config.chat_model,
            "chat_model_source": res.effective_config.chat_model_source,
            "num_ctx": res.effective_config.num_ctx,
            "num_ctx_source": res.effective_config.num_ctx_source,
            "fit_status": res.fit.fit_status,
            "estimated_memory_gib": res.fit.estimated_memory_gib,
            "gpu_budget_gib": res.fit.gpu_budget_gib,
            "gpu_budget_source": res.gpu_budget_source,
            "audit_id": str(res.audit_entry.id) if res.audit_entry is not None else None,
        }

    try:
        data = asyncio.run(_run())
    except LLMConfigError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if json_output:
        typer.echo(json.dumps(data, indent=2))
    else:
        typer.echo(
            f"reverted chat_model={data['chat_model']} "
            f"num_ctx={data['num_ctx']} fit={data['fit_status']} ({data['gpu_budget_source']})"
        )


@llm_app.command("backfill")
def llm_backfill_cmd(
    state: Literal["unread", "all"] = typer.Option(
        "unread", "--state", help="Item state scope: unread (default) or all (non-expired)"
    ),
    since_days: int | None = typer.Option(
        None, "--since-days", min=1, help="Restrict to items fetched within the last N days"
    ),
    limit: int | None = typer.Option(
        None, "--limit", min=1, help="Maximum number of eligible items to enqueue"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Idempotently enqueue priority-90 enrichment for unenriched items from active feeds (Q-5)."""
    cfg = get_settings()

    async def _run() -> dict[str, int]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            res = await backfill_unenriched_items(
                factory, state=state, since_days=since_days, limit=limit
            )
            return {
                "eligible_count": res.eligible_count,
                "enqueued_count": res.enqueued_count,
                "already_active_count": res.already_active_count,
            }
        finally:
            await engine.dispose()

    payload = asyncio.run(_run())
    if json_output:
        typer.echo(json.dumps(payload))
    else:
        typer.echo(
            f"eligible={payload['eligible_count']} enqueued={payload['enqueued_count']} "
            f"already_active={payload['already_active_count']}"
        )


@cluster_app.command("backfill")
def cluster_backfill_cmd(
    scope: Literal["working-set", "unread", "all"] = typer.Option(
        "working-set", "--scope", help="Item scope: working-set (default), unread, or all"
    ),
    since_days: int = typer.Option(
        14, "--since-days", min=1, help="Age window in days for read/pending items"
    ),
    semantic_pending: bool = typer.Option(
        False,
        "--semantic-pending",
        help="Target items with semantic_pending_reason IS NOT NULL",
    ),
    include_all_age: bool = typer.Option(
        False,
        "--all",
        help="Ignore --since-days age limit (with --semantic-pending or --scope all)",
    ),
    limit: int | None = typer.Option(
        None, "--limit", min=1, help="Maximum number of eligible items to enqueue"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Idempotently enqueue priority-90 cluster_item jobs without touching enrichments (1e §6.4)."""
    cfg = get_settings()

    async def _run() -> dict[str, int]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            res = await backfill_unclustered_items(
                factory,
                scope=scope,
                since_days=since_days,
                semantic_pending=semantic_pending,
                include_all_age=include_all_age,
                limit=limit,
            )
            return {
                "eligible_count": res.eligible_count,
                "enqueued_count": res.enqueued_count,
                "already_active_count": res.already_active_count,
            }
        finally:
            await engine.dispose()

    payload = asyncio.run(_run())
    if json_output:
        typer.echo(json.dumps(payload))
    else:
        typer.echo(
            f"eligible={payload['eligible_count']} enqueued={payload['enqueued_count']} "
            f"already_active={payload['already_active_count']}"
        )


@cluster_app.command("re-embed")
def cluster_re_embed_cmd(
    model: str | None = typer.Option(
        None, "--model", help="Target embedding model name (default: LLM_EMBED_MODEL)"
    ),
    since_days: int = typer.Option(
        30, "--since-days", min=1, help="Re-embed items fetched within the last N days"
    ),
    include_all: bool = typer.Option(
        False, "--all", help="Re-embed all archive items regardless of age"
    ),
    recluster: bool = typer.Option(
        False, "--recluster", help="Enqueue priority-90 cluster_item re-clustering after embedding"
    ),
    wait_slot_seconds: int = typer.Option(
        30, "--wait-slot-seconds", min=1, help="Max seconds to wait for LOCK_LLM_SLOT per batch"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Batch re-embed items for a target model under LOCK_LLM_SLOT (1e §6.4, J-12)."""
    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with LLMAdapter(cfg) as adapter:
                res = await re_embed_items(
                    engine,
                    factory,
                    adapter,
                    model_name=model,
                    since_days=since_days,
                    include_all=include_all,
                    recluster=recluster,
                    wait_slot_seconds=float(wait_slot_seconds),
                    settings=cfg,
                )
            return {
                "model_name": res.model_name,
                "dimensions": res.dimensions,
                "scanned_count": res.scanned_count,
                "embedded_count": res.embedded_count,
                "skipped_fresh_count": res.skipped_fresh_count,
                "recluster_enqueued_count": res.recluster_enqueued_count,
                "failed_count": res.failed_count,
            }
        finally:
            await engine.dispose()

    try:
        payload = asyncio.run(_run())
    except (ValueError, RuntimeError, TimeoutError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc)}))
        else:
            typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if json_output:
        typer.echo(json.dumps(payload))
    else:
        typer.echo(
            f"model={payload['model_name']} dims={payload['dimensions']} "
            f"scanned={payload['scanned_count']} embedded={payload['embedded_count']} "
            f"skipped_fresh={payload['skipped_fresh_count']} "
            f"recluster_enqueued={payload['recluster_enqueued_count']} "
            f"failed={payload['failed_count']}"
        )


@research_app.command("run")
def research_run(
    item_id: uuid.UUID = typer.Argument(..., help="UUID of the item to research"),
    entry_id: str | None = typer.Option(
        None,
        "--entry-id",
        help="Optional digest entry_id for per-entry Dig Deeper research (1h §8.3)",
    ),
    force_refetch: bool = typer.Option(
        True,
        "--force-refetch/--no-force-refetch",
        help="Bypass the 7-day cross-item cache and refetch sources",
    ),
    include_pdfs: bool = typer.Option(
        True,
        "--include-pdfs/--no-include-pdfs",
        help=(
            "Allow PDF parsing for this item without modifying feed fetch_pdfs (default: on, TR-04)"
        ),
    ),
    execute: bool = typer.Option(
        False,
        "--execute",
        help=(
            "Worker-container-only: immediately drain the research stage via run-once "
            "(run via `docker compose run --rm -T worker`, never inside the `api` container)"
        ),
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output to stdout"),
) -> None:
    """Enqueue priority-10 mini-research for an item or digest entry (1f §8.3, 1h §8.3)."""
    from smartrss.db.models import Item, ItemEnrichment
    from smartrss.jobs.queue import enqueue_or_merge_research_job

    cleaned_entry_id = entry_id.strip() if isinstance(entry_id, str) and entry_id.strip() else None
    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with factory() as session:
                app_settings = await session.get(AppSettings, 1)
                if app_settings is not None and not app_settings.research_enabled:
                    raise RuntimeError("Mini-research is currently disabled in global settings.")
                item = await session.get(Item, item_id)
                if item is None:
                    raise ValueError(f"Item {item_id} not found")
                if cleaned_entry_id is not None:
                    cur_enr = (
                        await session.execute(
                            sa.select(ItemEnrichment).where(
                                ItemEnrichment.item_id == item_id,
                                ItemEnrichment.is_current.is_(True),
                            )
                        )
                    ).scalar_one_or_none()
                    matched = (
                        next(
                            (
                                e
                                for e in (cur_enr.digest_entries or ())
                                if isinstance(e, dict) and e.get("entry_id") == cleaned_entry_id
                            ),
                            None,
                        )
                        if cur_enr is not None
                        else None
                    )
                    if matched is None:
                        raise ValueError(
                            f"Digest entry {cleaned_entry_id!r} not found on current enrichment"
                        )
                    raw_links = matched.get("links")
                    if not isinstance(raw_links, list) or not any(
                        isinstance(lk, dict) and str(lk.get("url") or "").strip()
                        for lk in raw_links
                    ):
                        raise ValueError("Digest entry has no outbound links to research")
                enq_id, rerun_id = await enqueue_or_merge_research_job(
                    session,
                    item_id=item.id,
                    feed_id=item.feed_id,
                    entry_id=cleaned_entry_id,
                    trigger_reason="user_request",
                    force_refetch=force_refetch,
                    include_pdfs_override=include_pdfs,
                    priority=10,
                )
                await session.commit()

            result: dict[str, object] = {
                "item_id": str(item_id),
                "entry_id": cleaned_entry_id,
                "job_id": enq_id or rerun_id,
                "status": "rerun_marked" if rerun_id is not None else "queued",
                "force_refetch": force_refetch,
                "include_pdfs": include_pdfs,
            }
            if execute:
                policy = SSRFPolicy(extra_blocked_cidrs=cfg.ssrf_blocked_cidrs)
                async with SafeHttpClient(policy) as http_client:
                    summary = await run_worker_once(
                        engine,
                        factory,
                        http_client,
                        stage="research",
                        concurrency=cfg.worker_io_concurrency,
                        settings=cfg,
                    )
                result["run_once"] = summary.to_dict()
            return result
        finally:
            await engine.dispose()

    try:
        out = asyncio.run(_run())
    except (ValueError, RuntimeError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc)}))
        else:
            typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if json_output:
        typer.echo(json.dumps(out))
    else:
        typer.echo(
            f"item_id={out['item_id']} job_id={out['job_id']} status={out['status']} "
            f"force_refetch={out['force_refetch']} include_pdfs={out['include_pdfs']}"
        )


def _atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
    data = content.encode("utf-8")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, dest)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


@feedback_app.command("summary")
def feedback_summary_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Print labeled item & feed instruction counts for offline eval readiness (1g §7.2)."""
    from smartrss.feedback.service import get_feedback_summary

    cfg = get_settings()

    async def _run() -> dict[str, int]:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                stats = await get_feedback_summary(session)
            return {
                "labeled_items_total": stats.labeled_items_total,
                "thumbs_up_items": stats.thumbs_up_items,
                "thumbs_down_items": stats.thumbs_down_items,
                "items_with_reason": stats.items_with_reason,
                "active_feed_instructions": stats.active_feed_instructions,
                "archived_feed_instructions": stats.archived_feed_instructions,
                "split_cluster_events": stats.split_cluster_events,
                "fetch_pdfs_audit_events": stats.fetch_pdfs_audit_events,
            }
        finally:
            await engine.dispose()

    payload = asyncio.run(_run())
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(
            f"labeled_items={payload['labeled_items_total']} "
            f"(up={payload['thumbs_up_items']}, down={payload['thumbs_down_items']}, "
            f"with_reason={payload['items_with_reason']})"
        )
        typer.echo(
            f"feed_instructions: active={payload['active_feed_instructions']}, "
            f"archived={payload['archived_feed_instructions']}"
        )
        typer.echo(
            f"audit_events: split_cluster={payload['split_cluster_events']}, "
            f"fetch_pdfs={payload['fetch_pdfs_audit_events']}"
        )


@eval_app.command("export")
def eval_export_cmd(
    out: Path = typer.Option(..., "--out", "-o", help="Output JSON file path for EvalDataset"),
    feed: uuid.UUID | None = typer.Option(None, "--feed", help="Restrict to a single feed UUID"),
    since: str | None = typer.Option(
        None, "--since", help="Only export items rated on/after this ISO-8601 timestamp"
    ),
    limit: int = typer.Option(200, "--limit", min=1, max=2000, help="Max labeled items to export"),
) -> None:
    """Export labeled items (excluding retracted clear_vote) into an EvalDataset JSON file."""
    from smartrss.feedback.service import export_eval_dataset

    since_dt: datetime | None = None
    if since is not None:
        try:
            since_dt = datetime.fromisoformat(since)
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=UTC)
        except ValueError as exc:
            typer.echo(f"ERROR: Invalid --since timestamp: {exc}", err=True)
            raise typer.Exit(code=2) from None

    cfg = get_settings()

    async def _run() -> EvalDataset:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                return await export_eval_dataset(session, feed_id=feed, since=since_dt, limit=limit)
        finally:
            await engine.dispose()

    dataset = asyncio.run(_run())
    if not dataset.cases:
        typer.echo(
            "No labeled items found matching filters. Rate items with 👍/👎 first.", err=True
        )
        raise typer.Exit(code=2)

    _atomic_write_text(out, dataset.model_dump_json(indent=2) + "\n")
    up_cnt = sum(1 for c in dataset.cases if c.label == "thumbs_up")
    down_cnt = sum(1 for c in dataset.cases if c.label == "thumbs_down")
    typer.echo(
        f"Exported {len(dataset.cases)} labeled items (up={up_cnt}, down={down_cnt}) to {out}"
    )


@eval_app.command("run")
def eval_run_cmd(
    dataset: Path | None = typer.Option(None, "--dataset", help="Path to EvalDataset JSON file"),
    from_db: bool = typer.Option(
        False, "--from-db", help="Export labeled items directly from PostgreSQL without saving"
    ),
    out: Path | None = typer.Option(
        None, "--out", "-o", help="Write full (or partial on abort) EvalReport JSON to path"
    ),
    model: str | None = typer.Option(None, "--model", help="Override LLM model name"),
    system_prompt_file: Path | None = typer.Option(
        None, "--system-prompt-file", help="Override system prompt template from file"
    ),
    user_prompt_file: Path | None = typer.Option(
        None, "--user-prompt-file", help="Override user prompt template from file"
    ),
    profile_file: Path | None = typer.Option(
        None, "--profile-file", help="Override Interest Profile Markdown from file"
    ),
    feed_instructions_file: Path | None = typer.Option(
        None,
        "--feed-instructions-file",
        help='Override per-feed instructions from JSON map {"<feed_uuid>": "instructions"}',
    ),
    calibration_mode: Literal["leave_one_out", "temporal", "off"] = typer.Option(
        "leave_one_out",
        "--calibration-mode",
        help="Calibration mode: leave_one_out (default), temporal, or off",
    ),
    calibration_max_examples: int = typer.Option(
        6, "--calibration-max-examples", min=0, max=12, help="Max calibration examples per item"
    ),
    limit: int | None = typer.Option(None, "--limit", min=1, help="Cap number of evaluated cases"),
    feed: uuid.UUID | None = typer.Option(None, "--feed", help="Filter cases to one feed UUID"),
    lock_wait_seconds: int = typer.Option(
        60,
        "--lock-wait-seconds",
        min=1,
        help="Max seconds to wait for LOCK_LLM_SLOT per case (or once under --exclusive)",
    ),
    max_duration_seconds: int | None = typer.Option(
        None, "--max-duration-seconds", min=1, help="Optional overall wall-clock budget in seconds"
    ),
    exclusive: bool = typer.Option(
        False,
        "--exclusive",
        help="Hold LOCK_LLM_SLOT for the entire run (pauses background daemon enrichment)",
    ),
    no_lock: bool = typer.Option(
        False, "--no-lock", help="Skip PostgreSQL LOCK_LLM_SLOT (isolated fixture runs only)"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit EvalReport JSON to stdout"),
) -> None:
    """Run zero-mutation offline relevance evaluation against local LLM (1g §6.2, GD-06).

    By default acquires LOCK_LLM_SLOT per case, yielding to live background worker jobs between
    cases. Pass --exclusive to hold the slot across the whole run (pausing background enrichment).
    """
    from smartrss.db.models import InterestProfile
    from smartrss.domain.evaluation import EvalDataset, format_eval_summary_table
    from smartrss.feedback.service import export_eval_dataset
    from smartrss.llm.eval_runner import EvalRunner

    if (dataset is None) == (not from_db):
        typer.echo("ERROR: Pass exactly one of --dataset <path> or --from-db", err=True)
        raise typer.Exit(code=2)

    cfg = get_settings()
    sys_override = system_prompt_file.read_text(encoding="utf-8") if system_prompt_file else None
    usr_override = user_prompt_file.read_text(encoding="utf-8") if user_prompt_file else None
    prof_override = profile_file.read_text(encoding="utf-8") if profile_file else None

    feed_instr_overrides: dict[uuid.UUID, str] = {}
    if feed_instructions_file is not None:
        raw_map = json.loads(feed_instructions_file.read_text(encoding="utf-8"))
        if not isinstance(raw_map, dict):
            typer.echo("ERROR: --feed-instructions-file must be a JSON object", err=True)
            raise typer.Exit(code=2)
        for k, v in raw_map.items():
            feed_instr_overrides[uuid.UUID(str(k))] = str(v)

    if exclusive and not no_lock and not json_output:
        typer.echo(
            "WARNING: --exclusive enabled; holding LOCK_LLM_SLOT across entire run "
            "(background enrichment paused until completion).",
            err=True,
        )

    preloaded_dataset_json: str | None = (
        dataset.read_text(encoding="utf-8") if (not from_db and dataset is not None) else None
    )

    class _EvalDbConfigError(RuntimeError):
        """Raised when DB dataset export or active prompt/profile load fails."""

    async def _run() -> EvalReport:
        need_db = (
            from_db
            or (not no_lock)
            or (
                sys_override is None
                or usr_override is None
                or prof_override is None
                or model is None
            )
        )
        try:
            engine = build_engine(cfg.database_url) if need_db else None
        except (sa.exc.SQLAlchemyError, OSError) as exc:
            raise _EvalDbConfigError(f"{type(exc).__name__}: {exc}") from exc
        factory = build_sessionmaker(engine) if engine is not None else None
        try:
            sys_tmpl = sys_override
            usr_tmpl = usr_override
            prof_md = prof_override if prof_override is not None else ""
            sys_id: uuid.UUID | None = None
            usr_id: uuid.UUID | None = None
            prof_ver: int | None = None
            eff_model = model
            eff_num_ctx: int | None = None
            eff_thinking_mode: Any = None

            loaded_dataset: EvalDataset
            if from_db:
                assert factory is not None
                try:
                    async with factory() as session:
                        loaded_dataset = await export_eval_dataset(
                            session, feed_id=feed, limit=limit or 200
                        )
                except (sa.exc.SQLAlchemyError, OSError) as exc:
                    raise _EvalDbConfigError(f"{type(exc).__name__}: {exc}") from exc
            else:
                assert preloaded_dataset_json is not None
                loaded_dataset = EvalDataset.model_validate_json(preloaded_dataset_json)
                cases = loaded_dataset.cases
                if feed is not None:
                    cases = [c for c in cases if c.feed_id == feed]
                if limit is not None:
                    cases = cases[:limit]
                loaded_dataset = loaded_dataset.model_copy(update={"cases": cases})

            if factory is not None:
                try:
                    async with factory() as session:
                        eff_llm_cfg = await load_effective_llm_config(session, cfg)
                        eff_num_ctx = eff_llm_cfg.num_ctx
                        if eff_model is None:
                            eff_model = eff_llm_cfg.chat_model
                            eff_thinking_mode = eff_llm_cfg.thinking_mode
                        if sys_tmpl is None or usr_tmpl is None:
                            p_rows = list(
                                (
                                    await session.execute(
                                        sa.select(PromptConfig).where(
                                            PromptConfig.is_active.is_(True),
                                            PromptConfig.name.in_(
                                                ("enrichment_system", "enrichment_user")
                                            ),
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            by_name = {r.name: r for r in p_rows}
                            sys_row = by_name.get("enrichment_system")
                            usr_row = by_name.get("enrichment_user")
                            if sys_tmpl is None and sys_row is not None:
                                sys_tmpl = sys_row.template_text
                                sys_id = sys_row.id
                            if usr_tmpl is None and usr_row is not None:
                                usr_tmpl = usr_row.template_text
                                usr_id = usr_row.id
                        if prof_override is None:
                            ip_row = (
                                await session.execute(
                                    sa.select(InterestProfile).where(
                                        InterestProfile.is_active.is_(True)
                                    )
                                )
                            ).scalar_one_or_none()
                            if ip_row is not None:
                                prof_md = ip_row.profile_markdown
                                prof_ver = ip_row.version
                except (sa.exc.SQLAlchemyError, OSError) as exc:
                    raise _EvalDbConfigError(f"{type(exc).__name__}: {exc}") from exc

            async with LLMAdapter(cfg) as adapter:
                runner = EvalRunner(
                    adapter,
                    settings=cfg,
                    engine=None if no_lock else engine,
                )
                run_task = asyncio.create_task(
                    runner.run(
                        loaded_dataset,
                        model_name=eff_model,
                        effective_num_ctx=eff_num_ctx,
                        thinking_mode=eff_thinking_mode,
                        system_template=sys_tmpl,
                        system_prompt_id=sys_id,
                        user_template=usr_tmpl,
                        user_prompt_id=usr_id,
                        interest_profile_markdown=prof_md,
                        interest_profile_version=prof_ver,
                        feed_instructions_overrides=feed_instr_overrides,
                        calibration_mode=calibration_mode,
                        calibration_max_examples=calibration_max_examples,
                        exclusive_lock=exclusive,
                        lock_wait_seconds=float(lock_wait_seconds),
                        max_duration_seconds=(
                            float(max_duration_seconds)
                            if max_duration_seconds is not None
                            else None
                        ),
                    )
                )
                loop = asyncio.get_running_loop()
                installed_sigs: list[signal.Signals] = []
                for sig in (signal.SIGTERM, signal.SIGINT):
                    try:
                        loop.add_signal_handler(sig, run_task.cancel)
                        installed_sigs.append(sig)
                    except (NotImplementedError, ValueError, RuntimeError):
                        pass
                try:
                    return await run_task
                finally:
                    for sig in installed_sigs:
                        loop.remove_signal_handler(sig)
        finally:
            if engine is not None:
                await engine.dispose()

    try:
        report = asyncio.run(_run())
    except _EvalDbConfigError as exc:
        typer.echo(
            "ERROR: Failed to load evaluation DB config/dataset "
            f"({exc}). "
            "Ensure DATABASE_URL is reachable or pass explicit --system-prompt, --user-prompt, "
            "--interest-profile, and --model overrides with --no-lock.",
            err=True,
        )
        raise typer.Exit(code=EX_CONFIG) from None
    if out is not None:
        _atomic_write_text(out, report.model_dump_json(indent=2) + "\n")

    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(format_eval_summary_table(report))

    if not report.completed:
        if report.abort_reason == "interrupted":
            raise typer.Exit(code=130)
        raise typer.Exit(code=EX_TEMPFAIL)


MAX_EVAL_REPORT_BYTES = 50 * 1024 * 1024  # 50 MiB bounded JSON loader cap (1l S5/S6)


def _read_bounded_eval_json(path: Path) -> tuple[str, str]:
    """Read an evaluation JSON file enforcing MAX_EVAL_REPORT_BYTES and return (text, sha256)."""
    if not path.is_file():
        typer.echo(f"ERROR: File not found: {path}", err=True)
        raise typer.Exit(code=2)
    size = path.stat().st_size
    if size > MAX_EVAL_REPORT_BYTES:
        typer.echo(
            f"ERROR: Evaluation file {path} exceeds {MAX_EVAL_REPORT_BYTES} bytes ({size})",
            err=True,
        )
        raise typer.Exit(code=2)
    raw = path.read_bytes()
    return raw.decode("utf-8"), hashlib.sha256(raw).hexdigest()


@eval_app.command("compare")
def eval_compare_cmd(
    baseline: Path = typer.Argument(..., help="Baseline EvalReport or BakeoffReport JSON path"),
    candidate: Path | None = typer.Argument(
        None,
        help=(
            "Optional second report path (required for 1g-eval-v1; "
            "optional for multi-model 1l-bakeoff-v1)"
        ),
    ),
    models: str | None = typer.Option(
        None,
        "--models",
        help="Optional baseline,candidate model pair for a multi-model 1l-bakeoff-v1 report",
    ),
    allow_prompt_mismatch: bool = typer.Option(
        False,
        "--allow-prompt-mismatch",
        help=(
            "Allow comparing two 1l-bakeoff-v1 reports whose prompt/profile SHA-256s differ (ME-07)"
        ),
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit comparison JSON to stdout"),
) -> None:
    """Compare 1g-eval-v1 or 1l-bakeoff-v1 reports and show side-by-side deltas (1g, 1l)."""
    from smartrss.domain.bakeoff import (
        BAKEOFF_SCHEMA_VERSION,
        BakeoffReport,
        compare_bakeoff_reports,
        format_bakeoff_comparison_table,
    )
    from smartrss.domain.evaluation import (
        EvalReport,
        compare_eval_reports,
        format_eval_comparison_table,
    )

    base_text, _ = _read_bounded_eval_json(baseline)
    try:
        base_obj = json.loads(base_text)
    except json.JSONDecodeError as exc:
        typer.echo(f"ERROR: Invalid JSON in {baseline}: {exc}", err=True)
        raise typer.Exit(code=2) from None

    schema_ver = base_obj.get("schema_version") if isinstance(base_obj, dict) else None
    if schema_ver == BAKEOFF_SCHEMA_VERSION:
        base_bakeoff = BakeoffReport.model_validate(base_obj)
        cand_bakeoff: BakeoffReport | None = None
        if candidate is not None:
            cand_text, _ = _read_bounded_eval_json(candidate)
            cand_bakeoff = BakeoffReport.model_validate_json(cand_text)
        base_model_arg: str | None = None
        if models:
            parts = [p.strip() for p in models.split(",") if p.strip()]
            if not parts:
                typer.echo("ERROR: --models must specify a baseline model", err=True)
                raise typer.Exit(code=2)
            base_model_arg = parts[0]
        try:
            comp = compare_bakeoff_reports(
                base_bakeoff,
                cand_bakeoff,
                baseline_model=base_model_arg,
                allow_prompt_mismatch=allow_prompt_mismatch,
            )
        except ValueError as exc:
            typer.echo(f"ERROR: {exc}", err=True)
            raise typer.Exit(code=2) from None
        if comp.prompt_mismatch_warning:
            typer.echo(f"WARNING: {comp.prompt_mismatch_warning}", err=True)
        if json_output:
            typer.echo(comp.model_dump_json(indent=2))
        else:
            typer.echo(format_bakeoff_comparison_table(comp))
        return

    if candidate is None:
        typer.echo("ERROR: 1g-eval-v1 compare requires both BASELINE and CANDIDATE paths", err=True)
        raise typer.Exit(code=2)
    cand_text, _ = _read_bounded_eval_json(candidate)
    base_rep = EvalReport.model_validate_json(base_text)
    cand_rep = EvalReport.model_validate_json(cand_text)
    comp_1g = compare_eval_reports(base_rep, cand_rep)
    if json_output:
        typer.echo(comp_1g.model_dump_json(indent=2))
    else:
        typer.echo(format_eval_comparison_table(comp_1g))


@eval_app.command("digest-export")
def eval_digest_export_cmd(
    output: Path = typer.Option(
        ..., "--output", "-o", help="Output JSON path for DigestEvalDataset"
    ),
    feed_id: uuid.UUID | None = typer.Option(
        None, "--feed-id", "--feed", help="Restrict to a single feed UUID"
    ),
    limit: int = typer.Option(
        40, "--limit", min=1, max=500, help="Max timestamped entries to export"
    ),
) -> None:
    """Export timestamped digest entries with current transcripts for tier eval (FR-AUD-10)."""
    from smartrss.llm.eval_runner import export_digest_eval_dataset

    cfg = get_settings()

    async def _run() -> DigestEvalDataset:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                return await export_digest_eval_dataset(session, feed_id=feed_id, limit=limit)
        finally:
            await engine.dispose()

    dataset = asyncio.run(_run())
    if not dataset.cases:
        typer.echo(
            "No timestamped digest entries with current transcripts found.",
            err=True,
        )
        raise typer.Exit(code=2)
    _atomic_write_text(output, dataset.model_dump_json(indent=2) + "\n")
    typer.echo(f"Exported {len(dataset.cases)} digest transcript eval cases to {output}")


@eval_app.command("digest-rate")
def eval_digest_rate_cmd(
    dataset_path: Path = typer.Argument(..., help="DigestEvalDataset JSON file to rate in-place"),
) -> None:
    """Interactively rate exported digest entries (1..5), saving incrementally after each rating."""
    dataset = DigestEvalDataset.model_validate_json(dataset_path.read_text(encoding="utf-8"))
    unrated = [c for c in dataset.cases if c.owner_tier is None]
    if not unrated:
        typer.echo(f"All {len(dataset.cases)} cases in {dataset_path} are already rated.")
        return

    rated_now = 0
    for idx, case in enumerate(dataset.cases, start=1):
        if case.owner_tier is not None:
            continue
        typer.echo("")
        typer.echo(f"[{idx}/{len(dataset.cases)}] {case.feed_title} — {case.item_title}")
        typer.echo(f"  Headline:   {case.headline}")
        if case.source_excerpt:
            typer.echo(f"  Show notes: {case.source_excerpt[:240]}")
        preview = (case.transcript_window or "").strip()
        if preview:
            typer.echo(f"  Transcript: {preview[:480]}{'...' if len(preview) > 480 else ''}")
        while True:
            raw = typer.prompt("Owner tier (1-5, s=skip, q=quit)").strip().lower()
            if raw == "q":
                typer.echo(f"Saved {rated_now} ratings to {dataset_path}.")
                return
            if raw == "s":
                break
            if raw in ("1", "2", "3", "4", "5"):
                case.owner_tier = int(raw)
                _atomic_write_text(dataset_path, dataset.model_dump_json(indent=2) + "\n")
                rated_now += 1
                break
            typer.echo("Enter 1, 2, 3, 4, 5, s (skip), or q (quit).")

    typer.echo(f"Completed rating session: saved {rated_now} ratings to {dataset_path}.")


@eval_app.command("digest-run")
def eval_digest_run_cmd(
    dataset: Path = typer.Option(..., "--dataset", help="Path to rated DigestEvalDataset JSON"),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Write DigestEvalReport JSON to path"
    ),
    model: str | None = typer.Option(None, "--model", help="Override LLM model name"),
    highlight_tier: int = typer.Option(
        4, "--highlight-tier", min=1, max=5, help="Highlight threshold tier (default 4)"
    ),
    exclusive: bool = typer.Option(
        False, "--exclusive", help="Hold LOCK_LLM_SLOT across entire run"
    ),
    no_lock: bool = typer.Option(
        False, "--no-lock", help="Skip PostgreSQL LOCK_LLM_SLOT (isolated fixture runs only)"
    ),
    lock_wait_seconds: int = typer.Option(
        60, "--lock-wait-seconds", min=1, help="Max seconds to wait for LOCK_LLM_SLOT"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit DigestEvalReport JSON to stdout"),
) -> None:
    """Compare headline-only vs transcript-grounded tiers with zero DB mutation (FR-AUD-10)."""
    from smartrss.db.models import InterestProfile
    from smartrss.llm.eval_runner import EvalRunner

    cfg = get_settings()
    loaded = DigestEvalDataset.model_validate_json(dataset.read_text(encoding="utf-8"))
    if not any(c.owner_tier is not None for c in loaded.cases):
        typer.echo(
            "ERROR: Dataset has 0 rated cases. Run `smartrss eval digest-rate` first.",
            err=True,
        )
        raise typer.Exit(code=2)

    async def _run() -> DigestEvalReport:
        from smartrss.worker.llm_slot import load_effective_llm_config

        engine = build_engine(cfg.database_url) if not no_lock else None
        factory = build_sessionmaker(engine) if engine is not None else None
        prof_md = ""
        prof_ver: int | None = None
        eff_model = model
        eff_num_ctx: int | None = None
        eff_thinking_mode: Any = None
        try:
            if factory is not None:
                async with factory() as session:
                    eff_llm_cfg = await load_effective_llm_config(session, cfg)
                    eff_num_ctx = eff_llm_cfg.num_ctx
                    if eff_model is None:
                        eff_model = eff_llm_cfg.chat_model
                        eff_thinking_mode = eff_llm_cfg.thinking_mode
                    ip_row = (
                        await session.execute(
                            sa.select(InterestProfile).where(InterestProfile.is_active.is_(True))
                        )
                    ).scalar_one_or_none()
                    if ip_row is not None:
                        prof_md = ip_row.profile_markdown
                        prof_ver = ip_row.version
            async with LLMAdapter(cfg) as adapter:
                runner = EvalRunner(adapter, settings=cfg, engine=None if no_lock else engine)
                run_task = asyncio.create_task(
                    runner.run_digest_eval(
                        loaded,
                        model_name=eff_model,
                        effective_num_ctx=eff_num_ctx,
                        thinking_mode=eff_thinking_mode,
                        interest_profile_markdown=prof_md,
                        interest_profile_version=prof_ver,
                        highlight_tier=highlight_tier,
                        exclusive_lock=exclusive,
                        lock_wait_seconds=float(lock_wait_seconds),
                    )
                )
                loop = asyncio.get_running_loop()
                installed_sigs: list[signal.Signals] = []
                for sig in (signal.SIGTERM, signal.SIGINT):
                    try:
                        loop.add_signal_handler(sig, run_task.cancel)
                        installed_sigs.append(sig)
                    except (NotImplementedError, ValueError, RuntimeError):
                        pass
                try:
                    return await run_task
                finally:
                    for sig in installed_sigs:
                        loop.remove_signal_handler(sig)
        finally:
            if engine is not None:
                await engine.dispose()

    report = asyncio.run(_run())
    if output is not None:
        _atomic_write_text(output, report.model_dump_json(indent=2) + "\n")
    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(format_digest_eval_summary_table(report))
    if not report.completed:
        if report.abort_reason == "interrupted":
            raise typer.Exit(code=130)
        raise typer.Exit(code=EX_TEMPFAIL)


# ---------------------------------------------------------------------------
# Milestone 1l — Model Evaluation CLI Commands (FR-EVAL-01..06, NFR-OPS-04)
# ---------------------------------------------------------------------------


@eval_app.command("bakeoff-export")
def eval_bakeoff_export_cmd(
    output: Path = typer.Option(
        ..., "--output", "-o", help="Output JSON path for BakeoffDataset (e.g. eval-artifacts/...)"
    ),
    articles: int = typer.Option(50, "--articles", min=1, max=500, help="Target article count"),
    digests: int = typer.Option(10, "--digests", min=0, max=200, help="Target digest count"),
    max_per_feed: int = typer.Option(3, "--max-per-feed", min=1, max=50, help="Max items per feed"),
    days: int = typer.Option(30, "--days", min=1, max=365, help="Lookback window in days"),
    seed: int = typer.Option(42, "--seed", help="Deterministic stratified sampling seed"),
    calibration: str = typer.Option(
        "production",
        "--calibration",
        help="Calibration mode: production (freeze live examples) | off",
    ),
    max_num_ctx: int | None = typer.Option(
        None,
        "--max-num-ctx",
        min=2048,
        max=1_048_576,
        help="Highest num_ctx this dataset supports (scales exported article char cap, ME-08)",
    ),
    include_trial: uuid.UUID | None = typer.Option(
        None,
        "--include-trial",
        help="Seed owner-voted items from this blind A/B trial UUID into the dataset",
    ),
    volume_window_days: int = typer.Option(
        14,
        "--volume-window-days",
        min=1,
        max=90,
        help="Days of stage_metrics used to measure daily production volume (ME-04)",
    ),
) -> None:
    """Export stratified zero-label BakeoffDataset with frozen prompts & calibration."""
    from smartrss.llm.bakeoff_runner import BakeoffValidationError, export_bakeoff_dataset

    if calibration not in ("production", "off"):
        typer.echo("ERROR: --calibration must be 'production' or 'off'", err=True)
        raise typer.Exit(code=2)

    cfg = get_settings()

    async def _run() -> Any:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                return await export_bakeoff_dataset(
                    session,
                    env_settings=cfg,
                    article_target=articles,
                    digest_target=digests,
                    max_per_feed=max_per_feed,
                    days=days,
                    seed=seed,
                    calibration_mode=calibration,  # type: ignore[arg-type]
                    max_num_ctx=max_num_ctx,
                    include_trial_id=include_trial,
                    volume_window_days=volume_window_days,
                )
        finally:
            await engine.dispose()

    try:
        dataset = asyncio.run(_run())
    except BakeoffValidationError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=2) from None

    _atomic_write_text(output, dataset.model_dump_json(indent=2) + "\n")
    art_cnt = sum(1 for c in dataset.cases if c.case_kind == "article")
    dig_cnt = sum(1 for c in dataset.cases if c.case_kind == "digest")
    typer.echo(
        f"Exported {len(dataset.cases)} bake-off cases ({art_cnt} articles, {dig_cnt} digests; "
        f"max_num_ctx={dataset.supported_max_num_ctx}, max_chars={dataset.max_extracted_chars}, "
        f"calibration={dataset.calibration_mode}) to {output}"
    )


@eval_app.command("bakeoff")
def eval_bakeoff_cmd(
    dataset: Path = typer.Option(..., "--dataset", "-d", help="Path to BakeoffDataset JSON"),
    models: str = typer.Option(
        ..., "--models", "-m", help="Comma-separated installed chat models to evaluate"
    ),
    baseline: str | None = typer.Option(
        None, "--baseline", help="Baseline model name (defaults to active production model)"
    ),
    num_ctx: int | None = typer.Option(
        None, "--num-ctx", min=2048, max=1_048_576, help="Context length override"
    ),
    exclusive: bool = typer.Option(
        False,
        "--exclusive",
        help="Hold LOCK_LLM_SLOT exclusively (required for non-active models or alternate num_ctx)",
    ),
    noise_floor: bool = typer.Option(
        True,
        "--noise-floor/--no-noise-floor",
        help="Run 2-pass self-consistency noise floor on the baseline model (ME-09)",
    ),
    use_live_prompts: bool = typer.Option(
        False,
        "--use-live-prompts",
        help="Use live active DB prompts/profile instead of frozen dataset snapshot (ME-07)",
    ),
    daily_gpu_hours_budget: float | None = typer.Option(
        None,
        "--daily-gpu-hours-budget",
        min=0.25,
        max=24.0,
        help="Override EVAL_DAILY_GPU_HOURS_BUDGET for daily headroom calculation",
    ),
    hhem: bool = typer.Option(
        False, "--hhem", help="Run HHEM faithfulness scoring immediately after the bake-off"
    ),
    hhem_url: str | None = typer.Option(
        None, "--hhem-url", help="Override HHEM_BASE_URL (e.g. http://127.0.0.1:8180)"
    ),
    hhem_threshold: float = typer.Option(
        0.50, "--hhem-threshold", min=0.0, max=1.0, help="HHEM below-threshold claim cutoff"
    ),
    lock_wait_seconds: int = typer.Option(60, "--lock-wait-seconds", min=1, max=3600),
    max_duration_seconds: int | None = typer.Option(None, "--max-duration-seconds", min=1),
    no_lock: bool = typer.Option(
        False, "--no-lock", help="Skip DB LOCK_LLM_SLOT (offline testing)"
    ),
    out: Path | None = typer.Option(None, "--out", "-o", help="Write BakeoffReport JSON to path"),
    json_output: bool = typer.Option(False, "--json", help="Emit BakeoffReport JSON to stdout"),
) -> None:
    """Run zero-mutation objective bake-off with 2-pass noise floor (FR-EVAL-02)."""
    from smartrss.domain.bakeoff import (
        BakeoffDataset,
        compare_bakeoff_reports,
        format_bakeoff_comparison_table,
    )
    from smartrss.llm.bakeoff_runner import (
        BakeoffRunner,
        BakeoffValidationError,
        load_prompts_snapshot,
        score_bakeoff_report_with_hhem,
    )
    from smartrss.llm.hhem_client import HhemClient, HhemClientError

    ds_text, ds_sha = _read_bounded_eval_json(dataset)
    ds = BakeoffDataset.model_validate_json(ds_text)
    model_list = [m.strip() for m in models.split(",") if m.strip()]
    if not model_list:
        typer.echo("ERROR: --models must contain at least one model name", err=True)
        raise typer.Exit(code=2)

    cfg = get_settings()

    async def _run() -> Any:
        engine = None if no_lock else build_engine(cfg.database_url)
        factory = build_sessionmaker(engine) if engine is not None else None
        try:
            live_prompts = None
            if use_live_prompts and factory is not None:
                async with factory() as session:
                    live_prompts = await load_prompts_snapshot(session)

            async with LLMAdapter(cfg) as adapter:
                runner = BakeoffRunner(
                    adapter,
                    settings=cfg,
                    engine=engine,
                    session_factory=factory,
                )
                run_task = asyncio.create_task(
                    runner.run(
                        ds,
                        models=model_list,
                        baseline_model=baseline,
                        num_ctx=num_ctx,
                        exclusive_lock=exclusive,
                        noise_floor=noise_floor,
                        use_live_prompts=use_live_prompts,
                        live_prompts=live_prompts,
                        daily_gpu_hours_budget=daily_gpu_hours_budget,
                        dataset_sha256=ds_sha,
                        lock_wait_seconds=float(lock_wait_seconds),
                        max_duration_seconds=(
                            float(max_duration_seconds)
                            if max_duration_seconds is not None
                            else None
                        ),
                    )
                )
                loop = asyncio.get_running_loop()
                installed_sigs: list[signal.Signals] = []
                for sig in (signal.SIGTERM, signal.SIGINT):
                    try:
                        loop.add_signal_handler(sig, run_task.cancel)
                        installed_sigs.append(sig)
                    except (NotImplementedError, ValueError, RuntimeError):
                        pass
                try:
                    report = await run_task
                finally:
                    for sig in installed_sigs:
                        loop.remove_signal_handler(sig)

            if hhem and report.completed:
                eff_hhem_url = (hhem_url or "").strip() or cfg.hhem_base_url
                async with HhemClient(
                    eff_hhem_url, timeout_seconds=float(cfg.hhem_timeout_seconds)
                ) as hc:
                    report = await score_bakeoff_report_with_hhem(
                        report, ds, hc, threshold=hhem_threshold
                    )
            return report
        finally:
            if engine is not None:
                await engine.dispose()

    try:
        report = asyncio.run(_run())
    except (BakeoffValidationError, HhemClientError) as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=2) from None

    if out is not None:
        _atomic_write_text(out, report.model_dump_json(indent=2) + "\n")

    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    elif len(report.runs) >= 2:
        comp = compare_bakeoff_reports(report)
        typer.echo(format_bakeoff_comparison_table(comp))
    else:
        m0 = next(iter(report.runs.values()))
        p1 = m0.summary
        typer.echo(
            f"Model: {m0.model_name} @ {m0.num_ctx} ctx | valid={p1.schema_valid_rate:.1%} | "
            f"p50={p1.p50_latency_ms}ms | headroom={p1.headroom.headroom_ratio} "
            f"(within_budget={p1.headroom.within_budget})"
        )

    if not report.completed:
        if report.abort_reason == "interrupted":
            raise typer.Exit(code=130)
        raise typer.Exit(code=EX_TEMPFAIL)


@eval_app.command("hhem")
def eval_hhem_cmd(
    report: Path = typer.Option(..., "--report", "-r", help="Input BakeoffReport JSON path"),
    dataset: Path = typer.Option(..., "--dataset", "-d", help="Matching BakeoffDataset JSON path"),
    hhem_url: str | None = typer.Option(
        None, "--hhem-url", help="Override HHEM_BASE_URL (default from .env)"
    ),
    threshold: float = typer.Option(0.50, "--threshold", min=0.0, max=1.0),
    out: Path | None = typer.Option(
        None, "--out", "-o", help="Output BakeoffReport path (defaults to updating --report)"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit updated BakeoffReport JSON"),
) -> None:
    """Score an existing BakeoffReport (including baseline pass 2) with eval-hhem (FR-EVAL-03)."""
    from smartrss.domain.bakeoff import BakeoffDataset, BakeoffReport
    from smartrss.llm.bakeoff_runner import score_bakeoff_report_with_hhem
    from smartrss.llm.hhem_client import HhemClient, HhemClientError

    rep_text, _ = _read_bounded_eval_json(report)
    ds_text, _ = _read_bounded_eval_json(dataset)
    bakeoff_rep = BakeoffReport.model_validate_json(rep_text)
    bakeoff_ds = BakeoffDataset.model_validate_json(ds_text)
    cfg = get_settings()
    eff_url = (hhem_url or "").strip() or cfg.hhem_base_url

    async def _run() -> BakeoffReport:
        async with HhemClient(eff_url, timeout_seconds=float(cfg.hhem_timeout_seconds)) as hc:
            return await score_bakeoff_report_with_hhem(
                bakeoff_rep, bakeoff_ds, hc, threshold=threshold
            )

    try:
        updated = asyncio.run(_run())
    except HhemClientError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=2) from None

    target_out = out or report
    _atomic_write_text(target_out, updated.model_dump_json(indent=2) + "\n")
    if json_output:
        typer.echo(updated.model_dump_json(indent=2))
    else:
        for m in updated.runs.values():
            h1 = m.summary.hhem
            h2 = m.noise_floor_pass2_summary.hhem if m.noise_floor_pass2_summary else None
            s1 = (
                f"takeaways_mean={h1.mean_takeaway_score} "
                f"below_claims={(h1.below_threshold_claim_share or 0.0):.1%} "
                f"(tldr_info={h1.mean_tldr_score}, n={h1.scored_items})"
                if h1
                else "n/a"
            )
            s2 = (
                f" | pass2 takeaways_mean={h2.mean_takeaway_score} "
                f"below_claims={(h2.below_threshold_claim_share or 0.0):.1%}"
                if h2
                else ""
            )
            typer.echo(f"{m.model_name}: {s1}{s2}")


@eval_app.command("ab-report")
def eval_ab_report_cmd(
    trial_id: uuid.UUID | None = typer.Option(
        None, "--trial-id", help="Blind A/B trial UUID (defaults to latest trial)"
    ),
    out: Path | None = typer.Option(None, "--out", "-o", help="Write AbTrialReport JSON to path"),
    json_output: bool = typer.Option(False, "--json", help="Emit AbTrialReport JSON to stdout"),
) -> None:
    """Export AbTrialReport JSON & summary for a blind A/B trial (FR-EVAL-04)."""
    from smartrss.api.routes.eval import build_ab_trial_report
    from smartrss.db.models import ModelAbTrial

    cfg = get_settings()

    async def _run() -> Any:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                if trial_id is not None:
                    trial = await session.get(ModelAbTrial, trial_id)
                else:
                    trial = (
                        await session.execute(
                            sa.select(ModelAbTrial)
                            .order_by(ModelAbTrial.created_at.desc(), ModelAbTrial.id.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                if trial is None:
                    return None
                return await build_ab_trial_report(session, trial, env_settings=cfg)
        finally:
            await engine.dispose()

    report = asyncio.run(_run())
    if report is None:
        typer.echo("ERROR: No blind A/B trial found", err=True)
        raise typer.Exit(code=2)

    if out is not None:
        _atomic_write_text(out, report.model_dump_json(indent=2) + "\n")

    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        s = report.summary
        u = report.unread_only_summary
        typer.echo(
            f"Trial: {report.trial_name} ({report.trial_id}) [{report.status}]\n"
            f"  Baseline:  {report.baseline_model} @ {report.baseline_num_ctx}\n"
            f"  Candidate: {report.candidate_model} @ {report.candidate_num_ctx}\n"
            f"  All votes:    total={s.total_votes} decisive={s.decisive_votes} "
            f"(cand={s.candidate_wins}, base={s.baseline_wins}, tie={s.ties}, bad={s.both_bad}) "
            f"CI95=[{s.wilson_ci_95.low:.3f}, {s.wilson_ci_95.high:.3f}] "
            f"p={s.binomial_p_value:.4f} outcome={s.outcome}\n"
            f"  Unread-only:  total={u.total_votes} decisive={u.decisive_votes} "
            f"CI95=[{u.wilson_ci_95.low:.3f}, {u.wilson_ci_95.high:.3f}] outcome={u.outcome}\n"
            f"  Stale pairs:  {report.stale_pairs_count}"
        )


@eval_app.command("judge")
def eval_judge_cmd(
    bakeoff: Path = typer.Option(..., "--bakeoff", help="BakeoffReport JSON path"),
    dataset: Path = typer.Option(..., "--dataset", help="Matching BakeoffDataset JSON path"),
    models: str = typer.Option(..., "--models", help="baseline,candidate model pair"),
    judge_model: str | None = typer.Option(
        None, "--judge-model", help="Judge model tag (defaults to EVAL_DEFAULT_JUDGE_MODEL)"
    ),
    judge_num_ctx: int = typer.Option(16384, "--judge-num-ctx", min=2048, max=1_048_576),
    ab_report: Path | None = typer.Option(
        None, "--ab-report", help="Optional AbTrialReport JSON for kappa_vs_ab anchor"
    ),
    trial_id: uuid.UUID | None = typer.Option(
        None, "--trial-id", help="Optional DB blind A/B trial UUID for kappa_vs_ab + extra pairs"
    ),
    kappa_threshold: float = typer.Option(0.60, "--kappa-threshold", min=0.0, max=1.0),
    min_overlap: int = typer.Option(30, "--min-overlap", min=2, max=500),
    allow_prompt_mismatch: bool = typer.Option(False, "--allow-prompt-mismatch"),
    confirm_fit: bool = typer.Option(False, "--confirm-fit"),
    lock_wait_seconds: int = typer.Option(60, "--lock-wait-seconds", min=1, max=3600),
    max_duration_seconds: int | None = typer.Option(None, "--max-duration-seconds", min=1),
    no_lock: bool = typer.Option(False, "--no-lock"),
    out: Path | None = typer.Option(None, "--out", "-o", help="Write JudgeReport JSON to path"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Run exclusive 96+ GiB dual-order pairwise judge with κ agreement gate (FR-EVAL-05)."""
    from smartrss.api.routes.eval import build_ab_trial_report
    from smartrss.db.models import Item, ItemEnrichment, ModelAbTrial, ModelComparisonVote
    from smartrss.domain.bakeoff import AbTrialReport, BakeoffDataset, BakeoffReport
    from smartrss.domain.fts_text import strip_html_to_plain_text
    from smartrss.llm.judge_runner import JudgePairInput, JudgeRunner, JudgeValidationError

    parts = [p.strip() for p in models.split(",") if p.strip()]
    if len(parts) != 2:
        typer.echo("ERROR: --models must specify exactly 'baseline,candidate'", err=True)
        raise typer.Exit(code=2)
    base_model, cand_model = parts[0], parts[1]

    bo_text, bo_sha = _read_bounded_eval_json(bakeoff)
    ds_text, _ = _read_bounded_eval_json(dataset)
    bo_rep = BakeoffReport.model_validate_json(bo_text)
    bo_ds = BakeoffDataset.model_validate_json(ds_text)
    ab_rep_obj: AbTrialReport | None = None
    if ab_report is not None:
        ab_text, _ = _read_bounded_eval_json(ab_report)
        ab_rep_obj = AbTrialReport.model_validate_json(ab_text)

    cfg = get_settings()

    def _fmt_enr(enr: ItemEnrichment) -> str:
        lines: list[str] = []
        if enr.tldr:
            lines.append(f"TL;DR: {enr.tldr}")
        if enr.takeaways:
            lines.append("Takeaways:")
            for tw in enr.takeaways:
                lines.append(f"- {tw}")
        if enr.depth_type:
            lines.append(f"Depth: {enr.depth_type}")
        if enr.relevance_tier is not None:
            lines.append(f"Relevance Tier: {enr.relevance_tier}/5")
        if enr.relevance_rationale:
            lines.append(f"Rationale: {enr.relevance_rationale}")
        if enr.research_context:
            lines.append(f"Research Context: {enr.research_context}")
        return "\n".join(lines).strip()

    async def _run() -> Any:
        nonlocal ab_rep_obj
        engine = None if (no_lock and trial_id is None) else build_engine(cfg.database_url)
        factory = build_sessionmaker(engine) if engine is not None else None
        extra_pairs: list[JudgePairInput] = []
        try:
            if trial_id is not None and factory is not None:
                from smartrss.domain.llm_catalog import canonical_model_name, load_catalog
                from smartrss.llm.judge_runner import _find_model_run

                catalog = load_catalog()
                bo_base_run = _find_model_run(bo_rep, base_model, catalog=catalog)
                bo_cand_run = _find_model_run(bo_rep, cand_model, catalog=catalog)
                async with factory() as session:
                    trial = await session.get(ModelAbTrial, trial_id)
                    if trial is None:
                        raise JudgeValidationError(f"Trial {trial_id} not found")
                    # EV-01-F1: Verify --trial-id matches both --ab-report (if given) and bakeoff
                    if ab_rep_obj is not None and ab_rep_obj.trial_id != trial.id:
                        raise JudgeValidationError(
                            f"--trial-id ({trial.id}) does not match --ab-report trial_id "
                            f"({ab_rep_obj.trial_id})"
                        )
                    if bo_base_run is not None and bo_cand_run is not None:
                        t_base = canonical_model_name(trial.baseline_model, catalog=catalog)
                        t_cand = canonical_model_name(trial.candidate_model, catalog=catalog)
                        b_base = canonical_model_name(
                            bo_base_run.canonical_model_name or bo_base_run.model_name,
                            catalog=catalog,
                        )
                        b_cand = canonical_model_name(
                            bo_cand_run.canonical_model_name or bo_cand_run.model_name,
                            catalog=catalog,
                        )
                        if t_base != b_base or t_cand != b_cand:
                            raise JudgeValidationError(
                                f"Trial {trial.id} models ({trial.baseline_model!r} vs "
                                f"{trial.candidate_model!r}) do not match judged bake-off pair "
                                f"({bo_base_run.model_name!r} vs {bo_cand_run.model_name!r})"
                            )
                        if (
                            trial.baseline_num_ctx != bo_base_run.num_ctx
                            or trial.candidate_num_ctx != bo_cand_run.num_ctx
                        ):
                            raise JudgeValidationError(
                                f"Trial {trial.id} num_ctx ({trial.baseline_num_ctx}/"
                                f"{trial.candidate_num_ctx}) does not match judged bake-off "
                                f"num_ctx ({bo_base_run.num_ctx}/{bo_cand_run.num_ctx})"
                            )
                    if ab_rep_obj is None:
                        ab_rep_obj = await build_ab_trial_report(session, trial, env_settings=cfg)
                    base_alias = sa.orm.aliased(ItemEnrichment)
                    cand_alias = sa.orm.aliased(ItemEnrichment)
                    vote_rows = (
                        await session.execute(
                            sa.select(ModelComparisonVote, Item, base_alias, cand_alias)
                            .join(Item, Item.id == ModelComparisonVote.item_id)
                            .join(
                                base_alias,
                                base_alias.id == ModelComparisonVote.baseline_enrichment_id,
                            )
                            .join(
                                cand_alias,
                                cand_alias.id == ModelComparisonVote.candidate_enrichment_id,
                            )
                            .where(ModelComparisonVote.trial_id == trial_id)
                            .order_by(ModelComparisonVote.created_at.asc())
                        )
                    ).all()
                    for _v, item, b_enr, c_enr in vote_rows:
                        src_txt = (item.extracted_text or "").strip() or strip_html_to_plain_text(
                            item.raw_summary or ""
                        )
                        extra_pairs.append(
                            JudgePairInput(
                                item_id=item.id,
                                source_set="ab_only",
                                title=item.title,
                                source_text=src_txt,
                                baseline_summary=_fmt_enr(b_enr),
                                candidate_summary=_fmt_enr(c_enr),
                            )
                        )

            async with LLMAdapter(cfg) as adapter:
                runner = JudgeRunner(
                    adapter,
                    settings=cfg,
                    engine=(None if no_lock else engine),
                    session_factory=factory,
                )
                run_task = asyncio.create_task(
                    runner.run(
                        bakeoff_report=bo_rep,
                        dataset=bo_ds,
                        baseline_model=base_model,
                        candidate_model=cand_model,
                        judge_model=judge_model,
                        judge_num_ctx=judge_num_ctx,
                        ab_report=ab_rep_obj,
                        ab_extra_pairs=extra_pairs,
                        bakeoff_report_sha256=bo_sha,
                        kappa_threshold=kappa_threshold,
                        min_overlap=min_overlap,
                        allow_prompt_mismatch=allow_prompt_mismatch,
                        confirm_fit=confirm_fit,
                        lock_wait_seconds=float(lock_wait_seconds),
                        max_duration_seconds=(
                            float(max_duration_seconds)
                            if max_duration_seconds is not None
                            else None
                        ),
                    )
                )
                loop = asyncio.get_running_loop()
                installed_sigs: list[signal.Signals] = []
                for sig in (signal.SIGTERM, signal.SIGINT):
                    try:
                        loop.add_signal_handler(sig, run_task.cancel)
                        installed_sigs.append(sig)
                    except (NotImplementedError, ValueError, RuntimeError):
                        pass
                try:
                    return await run_task
                finally:
                    for sig in installed_sigs:
                        loop.remove_signal_handler(sig)
        finally:
            if engine is not None:
                await engine.dispose()

    try:
        report = asyncio.run(_run())
    except JudgeValidationError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=2) from None

    if out is not None:
        _atomic_write_text(out, report.model_dump_json(indent=2) + "\n")

    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        bs = report.bakeoff_set_summary
        g = report.agreement_gate
        typer.echo(
            f"Judge: {report.judge_model} ({report.rubric_version}) | "
            f"bakeoff decisive={bs.decisive_votes} (cand={bs.candidate_wins}, "
            f"base={bs.baseline_wins}, tie={bs.consistent_ties}, flips={bs.inconsistent_ties}) "
            f"CI95=[{bs.wilson_ci_95.low:.3f}, {bs.wilson_ci_95.high:.3f}]\n"
            f"Agreement gate: passed={g.agreement_gate_passed} | "
            f"kappa_vs_hhem={g.kappa_vs_hhem} (n={g.n_hhem_shared}) | "
            f"kappa_vs_ab={g.kappa_vs_ab} (n={g.n_ab_shared})"
        )

    if not report.completed:
        if report.abort_reason == "interrupted":
            raise typer.Exit(code=130)
        raise typer.Exit(code=EX_TEMPFAIL)


@eval_app.command("decide")
def eval_decide_cmd(
    tier: int = typer.Option(..., "--tier", help="GPU tier in GiB: 96, 32, or 16"),
    baseline: str = typer.Option(..., "--baseline", help="Baseline model name"),
    candidate: str = typer.Option(..., "--candidate", help="Candidate model name"),
    bakeoff: Path = typer.Option(..., "--bakeoff", help="BakeoffReport JSON path"),
    ab_report: Path | None = typer.Option(
        None, "--ab-report", help="Optional AbTrialReport JSON path"
    ),
    judge: Path | None = typer.Option(None, "--judge", help="Optional JudgeReport JSON path"),
    out_record: Path = typer.Option(
        ...,
        "--out-record",
        "-o",
        help="Output Markdown decision record path (e.g. docs/evaluations/YYYY-MM-DD-....md)",
    ),
    apply_catalog: bool = typer.Option(
        False,
        "--apply-catalog",
        help="Update eval_report in catalog.yaml (must run from a SmartRSS git checkout, ME-12)",
    ),
    promote: bool = typer.Option(
        False,
        "--promote",
        help="Also promote candidate status=vetted & tier preset (requires verdict == 'promote')",
    ),
    catalog_path: Path = typer.Option(
        Path("backend/src/smartrss/llm/catalog.yaml"),
        "--catalog",
        help="Path to catalog.yaml (relative to repo root or absolute)",
    ),
    allow_no_noise_floor: bool = typer.Option(
        False,
        "--allow-no-noise-floor",
        help="Allow evaluating a baseline run without a 2-pass noise floor (EV-01 override)",
    ),
    allow_tier_mismatch: bool = typer.Option(
        False,
        "--allow-tier-mismatch",
        help="Allow evaluating a --tier that differs from the bake-off host GPU tier",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit DecisionEvaluation JSON"),
) -> None:
    """Evaluate noise-aware §6.4 gates, write decision record, and optionally update catalog."""
    from datetime import date

    import yaml

    from smartrss.domain.bakeoff import (
        AbTrialReport,
        BakeoffReport,
        JudgeReport,
        evaluate_promotion_decision,
        render_decision_record_markdown,
    )
    from smartrss.domain.llm_catalog import CatalogFile, canonical_model_name

    if tier not in (96, 32, 16):
        typer.echo("ERROR: --tier must be 96, 32, or 16", err=True)
        raise typer.Exit(code=2)
    tier_lit: Literal[16, 32, 96] = tier  # type: ignore[assignment]

    bo_text, bo_sha = _read_bounded_eval_json(bakeoff)
    bo_rep = BakeoffReport.model_validate_json(bo_text)

    ab_rep_obj: AbTrialReport | None = None
    ab_sha: str | None = None
    if ab_report is not None:
        ab_text, ab_sha = _read_bounded_eval_json(ab_report)
        ab_rep_obj = AbTrialReport.model_validate_json(ab_text)

    judge_rep_obj: JudgeReport | None = None
    judge_sha: str | None = None
    if judge is not None:
        j_text, judge_sha = _read_bounded_eval_json(judge)
        judge_rep_obj = JudgeReport.model_validate_json(j_text)

    try:
        decision = evaluate_promotion_decision(
            tier_gib=tier_lit,
            baseline_model=baseline,
            candidate_model=candidate,
            bakeoff_report=bo_rep,
            ab_report=ab_rep_obj,
            judge_report=judge_rep_obj,
            bakeoff_sha256=bo_sha,
            allow_no_noise_floor=allow_no_noise_floor,
            allow_tier_mismatch=allow_tier_mismatch,
        )
    except ValueError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=2) from None

    # Validate git checkout & repo-relative path before writing when --apply-catalog is set (ME-12)
    resolved_catalog = catalog_path.resolve()
    repo_root: Path | None = None
    rel_record_path: str | None = None
    if apply_catalog or promote:
        if not resolved_catalog.is_file():
            typer.echo(
                f"ERROR: --apply-catalog must run from a SmartRSS git checkout "
                f"(catalog not found at {resolved_catalog})",
                err=True,
            )
            raise typer.Exit(code=2)
        # Walk up from catalog.yaml to find repo root containing docs/
        for parent in resolved_catalog.parents:
            if (parent / "docs").is_dir():
                repo_root = parent
                break
        if repo_root is None:
            typer.echo(
                "ERROR: --apply-catalog must run from a SmartRSS git checkout "
                "(no docs/ directory found above catalog.yaml)",
                err=True,
            )
            raise typer.Exit(code=2)
        resolved_out = out_record.resolve()
        try:
            rel_record_path = resolved_out.relative_to(repo_root).as_posix()
        except ValueError:
            typer.echo(
                f"ERROR: --out-record ({resolved_out}) must resolve inside repository root "
                f"({repo_root}) when using --apply-catalog",
                err=True,
            )
            raise typer.Exit(code=2) from None

    if promote and decision.verdict != "promote":
        typer.echo(
            f"ERROR: Refusing --promote because verdict is '{decision.verdict}' (not 'promote')",
            err=True,
        )
        raise typer.Exit(code=1)

    md = render_decision_record_markdown(
        decision=decision,
        recorded_date=date.today().isoformat(),
        bakeoff_report=bo_rep,
        bakeoff_path=bakeoff.name,
        bakeoff_sha256=bo_sha,
        ab_report=ab_rep_obj,
        ab_path=(ab_report.name if ab_report is not None else None),
        ab_sha256=ab_sha,
        judge_report=judge_rep_obj,
        judge_path=(judge.name if judge is not None else None),
        judge_sha256=judge_sha,
    )

    # EV-17: Prepare and validate the updated catalog in memory BEFORE writing out_record
    # so a catalog error never leaves an orphan decision record on disk.
    rendered_yaml: str | None = None
    if apply_catalog or promote:
        assert rel_record_path is not None

        class _IndentedSafeDumper(yaml.SafeDumper):
            def increase_indent(self, flow: bool = False, indentless: bool = False) -> Any:
                return super().increase_indent(flow, False)

        raw_doc = yaml.safe_load(resolved_catalog.read_text(encoding="utf-8"))
        if not isinstance(raw_doc, dict) or not isinstance(raw_doc.get("models"), list):
            typer.echo(f"ERROR: Unexpected catalog structure in {resolved_catalog}", err=True)
            raise typer.Exit(code=2)

        cand_canon = canonical_model_name(candidate)
        matched_entry: dict[str, Any] | None = None
        for entry in raw_doc["models"]:
            if isinstance(entry, dict) and (
                entry.get("name") == candidate
                or canonical_model_name(str(entry.get("name") or "")) == cand_canon
            ):
                matched_entry = entry
                break
        if matched_entry is None:
            typer.echo(
                f"ERROR: Candidate model '{candidate}' not found in {resolved_catalog}",
                err=True,
            )
            raise typer.Exit(code=2)

        matched_entry["eval_report"] = rel_record_path
        if promote:
            matched_entry["status"] = "vetted"
            matched_entry["status_date"] = date.today().isoformat()
            rec_tiers = list(matched_entry.get("recommended_for_tiers") or [])
            if tier not in rec_tiers:
                rec_tiers.append(tier)
                rec_tiers.sort(reverse=True)
            matched_entry["recommended_for_tiers"] = rec_tiers
            for preset in raw_doc.get("presets") or []:
                if isinstance(preset, dict) and preset.get("tier_gib") == tier:
                    preset["recommended_model"] = matched_entry["name"]

        try:
            CatalogFile.model_validate(raw_doc)
        except Exception as exc:  # noqa: BLE001
            typer.echo(f"ERROR: Updated catalog failed schema validation: {exc}", err=True)
            raise typer.Exit(code=2) from None
        rendered_yaml = yaml.dump(
            raw_doc,
            Dumper=_IndentedSafeDumper,
            sort_keys=False,
            allow_unicode=False,
            width=120,
        )

    _atomic_write_text(out_record, md)
    if rendered_yaml is not None:
        _atomic_write_text(resolved_catalog, rendered_yaml)

    if json_output:
        typer.echo(decision.model_dump_json(indent=2))
    else:
        typer.echo(
            f"Decision ({tier} GiB): {decision.baseline_model} vs {decision.candidate_model} -> "
            f"{decision.verdict.upper()} (record written to {out_record})"
        )


# ---------------------------------------------------------------------------
# Milestone 1i — Audio & Transcriber CLI Commands (FR-AUD-01, FR-AUD-09, NFR-OPS-03)
# ---------------------------------------------------------------------------


@audio_app.command("health")
def audio_health_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Check host transcriber connectivity, audio cache usage & effective config (NFR-OPS-03)."""
    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                app_settings = await session.get(AppSettings, 1)
                cache_stats = await get_audio_cache_stats(
                    session, env_settings=cfg, app_settings=app_settings
                )
                eff_entries, warnings = build_effective_audio_config(app_settings, cfg)
                audio_enabled = (
                    bool(app_settings.audio_enabled) if app_settings is not None else True
                )
                vad_enabled = (
                    bool(app_settings.audio_vad_enabled) if app_settings is not None else True
                )
                unavail_since = (
                    app_settings.transcriber_unavailable_since
                    if (audio_enabled and app_settings is not None)
                    else None
                )
                await session.rollback()

            async with TranscriberAdapter(cfg) as adapter:
                probe = await adapter.check_health(force=True)
            status_val = probe.status if audio_enabled else "disabled"
            return {
                "enabled": audio_enabled,
                "configured": probe.configured,
                "runtime": cfg.transcriber_runtime,
                "engine": probe.engine,
                "model": probe.model,
                "engine_build": probe.engine_build or None,
                "vad_enabled": vad_enabled,
                "vad_available": probe.vad_available,
                "status": status_val,
                "breaker_open": unavail_since is not None,
                "unavailable_since": unavail_since.isoformat() if unavail_since else None,
                "checked_at": probe.checked_at.isoformat(),
                "error": probe.error,
                "warnings": warnings,
                "cache": {
                    "path": cache_stats.path,
                    "used_bytes": cache_stats.used_bytes,
                    "cap_bytes": cache_stats.cap_bytes,
                    "file_count": cache_stats.file_count,
                    "starred_bytes": cache_stats.starred_bytes,
                    "starred_count": cache_stats.starred_count,
                    "free_bytes": cache_stats.free_bytes,
                    "floor_bytes": cache_stats.floor_bytes,
                    "below_floor": cache_stats.below_floor,
                },
                "effective_config": [e.to_dict() for e in eff_entries],
            }
        finally:
            await engine.dispose()

    payload = asyncio.run(_run())
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        cache = payload["cache"]
        assert isinstance(cache, dict)
        typer.echo(
            f"Audio Transcriber: status={payload['status']} engine={payload['engine']} "
            f"model={payload['model']} vad={payload['vad_enabled']}/{payload['vad_available']}"
        )
        if payload.get("error"):
            typer.echo(f"  Error: {payload['error']}")
        typer.echo(
            f"  Cache: {cache['file_count']} files, {cache['used_bytes']} / {cache['cap_bytes']} B "
            f"(free={cache['free_bytes']} B, floor={cache['floor_bytes']} B, "
            f"below_floor={cache['below_floor']})"
        )
        raw_warnings = payload.get("warnings")
        if isinstance(raw_warnings, list):
            for w in raw_warnings:
                typer.echo(f"  Warning: {w}")

    if payload["status"] in ("unreachable", "unconfigured"):
        raise typer.Exit(code=EX_TEMPFAIL)


@audio_app.command("transcribe")
def audio_transcribe_cmd(
    item_id: uuid.UUID = typer.Argument(..., help="UUID of the audio item to transcribe"),
    force: bool = typer.Option(False, "--force", help="Re-transcribe even if transcript exists"),
    ignore_publisher: bool | None = typer.Option(
        None,
        "--ignore-publisher/--use-publisher",
        help="Skip publisher show-note transcript parsing (defaults to --force)",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Queue on-demand transcription (or parse publisher transcript immediately) (FR-AUD-01)."""
    cfg = get_settings()
    eff_ignore_pub = force if ignore_publisher is None else bool(ignore_publisher)

    async def _run() -> tuple[int, dict[str, object], str | None]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with factory() as session:
                item = await session.get(Item, item_id)
                if item is None:
                    return 1, {"error": f"Item {item_id} not found"}, f"Item {item_id} not found"
                if not item.enclosure_url:
                    msg = "Item has no audio enclosure_url"
                    return 2, {"error": msg}, msg
                app_settings = await session.get(AppSettings, 1)
                if app_settings is not None and not app_settings.audio_enabled:
                    msg = "Audio transcription is disabled in global settings"
                    return 1, {"error": msg}, msg
                feed = await session.get(Feed, item.feed_id)
                if (
                    feed is not None
                    and str((feed.audio_policy or {}).get("mode", "on_demand")) == "off"
                ):
                    msg = "Audio transcription is disabled for this feed"
                    return 1, {"error": msg}, msg
                cur_tr = (
                    await session.execute(
                        sa.select(ItemTranscript.id).where(
                            ItemTranscript.item_id == item_id,
                            ItemTranscript.is_current.is_(True),
                        )
                    )
                ).scalar_one_or_none()
                if cur_tr is not None and not force:
                    msg = "Item already has a transcript; pass --force to re-transcribe"
                    return 1, {"error": msg}, msg
                prefer_pub = (
                    bool(app_settings.audio_prefer_publisher_transcript)
                    if app_settings is not None
                    else True
                )
                feed_id = item.feed_id
                await session.rollback()

                if not eff_ignore_pub and prefer_pub:
                    pub_res, pub_events = await try_parse_and_persist_publisher_transcript(
                        session,
                        item_id=item_id,
                        fts_language=cfg.fts_language,
                    )
                    if pub_res.status in ("persisted", "unchanged"):
                        ground_job_id: int | None = None
                        cur_enr = (
                            await session.execute(
                                sa.select(ItemEnrichment).where(
                                    ItemEnrichment.item_id == item_id,
                                    ItemEnrichment.is_current.is_(True),
                                )
                            )
                        ).scalar_one_or_none()
                        if cur_enr is not None and isinstance(cur_enr.digest_entries, list):
                            has_ts = any(
                                isinstance(e, dict)
                                and not e.get("sponsored")
                                and e.get("timestamp_seconds") is not None
                                for e in cur_enr.digest_entries
                            )
                            if has_ts and pub_res.transcript_id is not None:
                                gid, r_gid = await enqueue_or_mark_rerun(
                                    session,
                                    job_type="ground_digest_transcript",
                                    dedupe_key=f"item:{item_id}",
                                    payload={"transcript_id": str(pub_res.transcript_id)},
                                    feed_id=feed_id,
                                    item_id=item_id,
                                    priority=10,
                                    max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                                    bump_existing=True,
                                )
                                ground_job_id = gid if gid is not None else r_gid
                        if pub_events:
                            await sync_log.record(session, pub_events)
                        await session.commit()
                        return (
                            0,
                            {
                                "item_id": str(item_id),
                                "status": "ready_publisher",
                                "job_id": ground_job_id,
                                "source": "publisher",
                            },
                            None,
                        )
                    await session.rollback()

                locked_item = (
                    await session.execute(
                        sa.select(Item).where(Item.id == item_id).with_for_update()
                    )
                ).scalar_one_or_none()
                assert locked_item is not None
                job_id, eff_stage = await enqueue_or_merge_audio_job(
                    session,
                    item_id=item_id,
                    feed_id=locked_item.feed_id,
                    priority=10,
                    force_refetch=False,
                    force_transcribe=force,
                    ground_all_entries=True,
                )
                if locked_item.transcript_status not in ("downloading", "transcribing"):
                    locked_item.transcript_status = "queued"
                    locked_item.transcript_error = None
                    await session.flush()
                    await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
                await session.commit()
                return (
                    0,
                    {
                        "item_id": str(item_id),
                        "status": "transcribing" if eff_stage == "transcribing" else "queued",
                        "job_id": job_id,
                        "source": None,
                    },
                    None,
                )
        finally:
            await engine.dispose()

    code, payload, err_msg = asyncio.run(_run())
    if err_msg is not None:
        if json_output:
            typer.echo(json.dumps(payload))
        else:
            typer.echo(f"ERROR: {err_msg}", err=True)
        raise typer.Exit(code=code)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(
            f"Item {payload['item_id']}: status={payload['status']} "
            f"job_id={payload['job_id']} source={payload['source']}"
        )


@audio_config_app.command("get")
def audio_config_get_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON list to stdout"),
) -> None:
    """Display effective Level-1 + Level-2 audio settings with provenance & ceilings (FR-AUD-09)."""
    cfg = get_settings()

    async def _run() -> tuple[list[dict[str, object]], list[str]]:
        engine = build_engine(cfg.database_url)
        factory = build_sessionmaker(engine)
        try:
            async with factory() as session:
                app_settings = await session.get(AppSettings, 1)
                entries, warnings = build_effective_audio_config(app_settings, cfg)
                return [e.to_dict() for e in entries], warnings
        finally:
            await engine.dispose()

    entries, warnings = asyncio.run(_run())
    if json_output:
        typer.echo(json.dumps({"effective_config": entries, "warnings": warnings}, indent=2))
        return
    for e in entries:
        ceil_txt = f" (ceiling={e['ceiling']} via {e['ceiling_env']})" if e.get("ceiling") else ""
        typer.echo(
            f"L{e['level']}  {e['key']!s:<38} = {e['value']!r:<24} [{e['source']}]{ceil_txt}"
        )
    for w in warnings:
        typer.echo(f"WARNING: {w}", err=True)


@audio_config_app.command("set")
def audio_config_set_cmd(
    key: str = typer.Argument(..., help="Level-2 audio setting key"),
    value: str = typer.Argument(..., help="New setting value"),
) -> None:
    """Update a Level-2 audio setting with range & Level-1 ceiling validation (FR-AUD-09)."""
    cfg = get_settings()
    try:
        parsed_val = parse_cli_audio_setting_value(key, value, cfg)
    except AudioConfigValidationError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=2) from None

    async def _run() -> None:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with factory() as session:
                row = (
                    await session.execute(
                        sa.select(AppSettings).where(AppSettings.id == 1).with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None:
                    typer.echo("ERROR: app_settings singleton row is missing", err=True)
                    raise typer.Exit(code=1)
                setattr(row, key, parsed_val)
                row.updated_at = (await session.execute(sa.select(sa.func.now()))).scalar_one()
                await session.flush()
                await sync_log.record(
                    session, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")]
                )
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(_run())
    typer.echo(f"Updated {key}={parsed_val!r}")


@audio_app.command("evict")
def audio_evict_cmd(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report evictions without deleting files"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON summary to stdout"),
) -> None:
    """Run audio cache eviction sweep (orphans, missing, expired, retention, LRU) (FR-AUD-04)."""
    cfg = get_settings()

    async def _run() -> dict[str, object]:
        engine = build_engine(cfg.database_url, strict_sync_guard=cfg.synclog_strict_guard)
        factory = build_sessionmaker(engine, strict_sync_guard=cfg.synclog_strict_guard)
        try:
            async with factory() as session:
                res = await evict_audio_cache(
                    session,
                    env_settings=cfg,
                    dry_run=dry_run,
                )
                if not dry_run:
                    await session.commit()
                return {
                    "dry_run": dry_run,
                    "orphans_removed": res.orphans_removed,
                    "missing_reconciled": res.missing_reconciled,
                    "expired_evicted": res.expired_evicted,
                    "retention_evicted": res.retention_evicted,
                    "lru_evicted": res.lru_evicted,
                    "bytes_reclaimed": res.bytes_reclaimed,
                    "starred_bytes": res.starred_bytes,
                    "starred_exceeds_cap": res.starred_exceeds_cap,
                }
        finally:
            await engine.dispose()

    payload = asyncio.run(_run())
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        prefix = "[DRY RUN] " if dry_run else ""
        typer.echo(
            f"{prefix}Audio cache eviction: reclaimed={payload['bytes_reclaimed']} B "
            f"(orphans={payload['orphans_removed']}, missing={payload['missing_reconciled']}, "
            f"expired={payload['expired_evicted']}, retention={payload['retention_evicted']}, "
            f"lru={payload['lru_evicted']})"
        )


if __name__ == "__main__":
    sys.exit(app())
