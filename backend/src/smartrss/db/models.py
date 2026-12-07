"""SQLAlchemy 2.0 ORM models for Milestones 1a–1e."""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import UserDefinedType


def format_pgvector_literal(vec: Sequence[float]) -> str:
    """Format a validated finite float sequence as a PostgreSQL pgvector literal."""
    if not vec:
        raise ValueError("pgvector embedding must not be empty")
    parts: list[str] = []
    for x in vec:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            raise ValueError(f"pgvector component must be numeric, got {type(x).__name__}")
        fx = float(x)
        if not math.isfinite(fx):
            raise ValueError("pgvector component must be finite (no NaN/Inf)")
        parts.append(f"{fx:.8g}")
    return "[" + ",".join(parts) + "]"


def parse_pgvector_literal(raw: str | Sequence[float] | None) -> list[float] | None:
    """Parse a pgvector text literal '[0.1,0.2,...]' into a Python list of floats."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        return [float(x) for x in raw]
    stripped = raw.strip()
    if not (stripped.startswith("[") and stripped.endswith("]")):
        raise ValueError(f"Invalid pgvector literal: {raw[:40]!r}")
    inner = stripped[1:-1].strip()
    if not inner:
        return []
    return [float(part) for part in inner.split(",")]


class PgVector(UserDefinedType[list[float]]):
    """Lightweight untyped pgvector VECTOR column type (zero connection codec hooks, L5)."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "VECTOR"

    def bind_processor(self, dialect: Any) -> Callable[[Any], str | None]:
        def process(value: Any) -> str | None:
            if value is None:
                return None
            if isinstance(value, str):
                return value
            return format_pgvector_literal(value)

        return process

    def result_processor(self, dialect: Any, coltype: Any) -> Callable[[Any], list[float] | None]:
        def process(value: Any) -> list[float] | None:
            return parse_pgvector_literal(value)

        return process


DEFAULT_RESEARCH_POLICY: dict[str, Any] = {
    "enabled": False,
    "fetch_pdfs": False,
    "guidance": "",
    "max_hops": 1,
}

DEFAULT_AUDIO_POLICY: dict[str, Any] = {
    "mode": "on_demand",
    "language": None,
    "keep_audio_days": None,
}

DEFAULT_AUDIO_ANALYTICS_PREFIXES: list[str] = [
    "chtbl.com/track/",
    "pdst.fm/e/",
    "dts.podtrac.com/redirect.mp3/",
    "dts.podtrac.com/redirect.m4a/",
    "pscrb.fm/rss/p/",
    "op3.dev/e/",
    "chrt.fm/track/",
    "claritaspod.com/measure/",
    "tracking.swap.fm/track/",
]


class Base(DeclarativeBase):
    """Declarative base for SmartRSS ORM models."""


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    platform: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    token_hash: Mapped[str] = mapped_column(sa.Text(), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class PairingCode(Base):
    __tablename__ = "pairing_codes"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    code_hash: Mapped[str] = mapped_column(sa.Text(), nullable=False, unique=True)
    device_name: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    platform: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="ubuntu")
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    created_by_device_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("devices.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class SyncState(Base):
    __tablename__ = "sync_state"

    id: Mapped[int] = mapped_column(sa.SmallInteger(), primary_key=True)
    current_seq: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False, default=0)
    pruned_through_seq: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False, default=0)
    instance_epoch: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), nullable=False, default=uuid.uuid4
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class SyncChange(Base):
    __tablename__ = "sync_changes"

    seq: Mapped[int] = mapped_column(sa.BigInteger(), primary_key=True, autoincrement=False)
    entity_type: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    op: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class SyncMutation(Base):
    __tablename__ = "sync_mutations"

    client_mutation_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True
    )
    device_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), sa.ForeignKey("devices.id"), nullable=False
    )
    mutation_type: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    entity_type: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True), nullable=True
    )
    payload_sha256: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    client_timestamp: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    effective_timestamp: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    server_applied_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    outcome: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    rejection_reason: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    affected_count: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    sort_order: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class Feed(Base):
    __tablename__ = "feeds"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("categories.id", ondelete="SET NULL"),
        nullable=True,
    )
    feed_url: Mapped[str] = mapped_column(sa.Text(), nullable=False, unique=True)
    site_url: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    title: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    status: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="active")
    health_state: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="healthy")
    poll_interval_minutes: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=60)
    etag: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    last_fetched_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    last_success_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    next_fetch_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    consecutive_errors: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    initial_backfill_done: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=False)
    expiration_days_override: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    fetch_full_text: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=True)
    content_kind: Mapped[str] = mapped_column(
        sa.Text(), nullable=False, default="article", server_default=sa.text("'article'")
    )
    suggested_content_kind: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    content_kind_suggestion_dismissed: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.text("false")
    )
    research_policy: Mapped[dict[str, Any]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=lambda: dict(DEFAULT_RESEARCH_POLICY),
    )
    audio_policy: Mapped[dict[str, Any]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=lambda: dict(DEFAULT_AUDIO_POLICY),
        server_default=sa.text(
            '\'{"mode": "on_demand", "language": null, "keep_audio_days": null}\'::jsonb'
        ),
    )
    curation_instructions: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="")
    field_updated_at: Mapped[dict[str, str]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=dict,
    )
    config_version: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class Item(Base):
    __tablename__ = "items"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    feed_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), sa.ForeignKey("feeds.id"), nullable=False
    )
    cluster_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("clusters.id", ondelete="SET NULL"),
        nullable=True,
    )
    guid: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    raw_url: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    canonical_url: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    title: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    author: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    raw_summary: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    extracted_text: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    extracted_html: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    page_paywall_detected: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.text("false")
    )
    enclosure_url: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    enclosure_type: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    transcript_status: Mapped[str] = mapped_column(
        sa.Text(), nullable=False, default="none", server_default=sa.text("'none'")
    )
    transcript_error: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    extracted_body_hash: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    extracted_links: Mapped[list[dict[str, str]]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=list,
        server_default=sa.text("'[]'::jsonb"),
    )
    extraction_status: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="pending")
    entry_hash: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    state: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="unread")
    is_starred: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=False)
    read_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    starred_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    expired_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    read_state_updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    starred_updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    unexpired_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    ingest_sync_seq: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False, default=0)
    search_vector: Mapped[Any | None] = mapped_column(postgresql.TSVECTOR(), nullable=True)
    # Milestone 1e server-only clustering provenance & outage recovery columns (non-synced)
    semantic_pending_reason: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    cluster_match_reason: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    cluster_match_similarity: Mapped[float | None] = mapped_column(sa.Float(), nullable=True)
    cluster_matched_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class PipelineRun(Base):
    __tablename__ = "pipeline_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    trigger: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    stages: Mapped[list[str]] = mapped_column(postgresql.ARRAY(sa.Text()), nullable=False)
    status: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    feeds_polled: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    feeds_not_modified: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    items_polled: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    items_extracted: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    items_clustered: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    items_researched: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    items_enriched: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    jobs_failed: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    total_llm_ms: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False, default=0)
    audio_fetched: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=0, server_default=sa.text("0")
    )
    audio_transcribed: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=0, server_default=sa.text("0")
    )
    total_audio_gpu_ms: Mapped[int] = mapped_column(
        sa.BigInteger(), nullable=False, default=0, server_default=sa.text("0")
    )
    notes: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(sa.BigInteger(), primary_key=True, autoincrement=True)
    job_type: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()), nullable=False, default=dict
    )
    feed_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("feeds.id", ondelete="SET NULL"),
        nullable=True,
    )
    item_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("pipeline_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    priority: Mapped[int] = mapped_column(sa.SmallInteger(), nullable=False, default=50)
    status: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=5)
    run_after: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    locked_by: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    queue_wait_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    last_error: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class StageMetric(Base):
    __tablename__ = "stage_metrics"

    id: Mapped[int] = mapped_column(sa.BigInteger(), primary_key=True, autoincrement=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("pipeline_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    job_type: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    feed_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    item_id: Mapped[uuid.UUID | None] = mapped_column(postgresql.UUID(as_uuid=True), nullable=True)
    model_name: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    prompt_config_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True), nullable=True
    )
    user_prompt_config_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("prompt_configs.id", ondelete="SET NULL"),
        nullable=True,
    )
    interest_profile_version: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    prompt_truncated: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=False)
    status: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    outcome: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    http_status: Mapped[int | None] = mapped_column(sa.SmallInteger(), nullable=True)
    queue_wait_ms: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    duration_ms: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    llm_prompt_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    llm_gen_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    readiness_lag_ms: Mapped[int | None] = mapped_column(sa.BigInteger(), nullable=True)
    audio_bytes: Mapped[int | None] = mapped_column(sa.BigInteger(), nullable=True)
    audio_duration_s: Mapped[float | None] = mapped_column(sa.Float(), nullable=True)
    audio_realtime_factor: Mapped[float | None] = mapped_column(sa.Float(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class AppSettings(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(sa.SmallInteger(), primary_key=True)
    default_expiration_days: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=30)
    backfill_cap: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=10)
    default_poll_interval_minutes: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=60
    )
    last_retention_cleanup_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    llm_paused: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=False)
    llm_quiet_hours_enabled: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False
    )
    llm_quiet_hours_start: Mapped[int] = mapped_column(sa.SmallInteger(), nullable=False, default=9)
    llm_quiet_hours_end: Mapped[int] = mapped_column(sa.SmallInteger(), nullable=False, default=17)
    enrichment_schedule_mode: Mapped[str] = mapped_column(
        sa.Text(), nullable=False, default="continuous"
    )
    enrichment_cron_expression: Mapped[str] = mapped_column(
        sa.Text(), nullable=False, default="0 */2 * * *"
    )
    enrichment_window_minutes: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=60)
    enrichment_timezone: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="UTC")
    # Worker-owned internal operational columns (never client-synced, W-01-F2)
    llm_unavailable_since: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    llm_last_error: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    # Milestone 1e synced clustering configuration columns
    clustering_enabled: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=True)
    cluster_window_hours: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=72)
    cluster_max_span_hours: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=168)
    cluster_borderline_llm_enabled: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=True
    )
    cluster_model_thresholds: Mapped[dict[str, dict[str, float]]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=dict,
    )
    # Milestone 1e worker-owned internal embedding outage columns (never client-synced)
    embed_unavailable_since: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    embed_last_error: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    # Milestone 1f synced mini-research guardrail columns
    research_enabled: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=True, server_default=sa.text("true")
    )
    research_auto_heuristic_enabled: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.text("false")
    )
    research_max_sources_per_item: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=2, server_default=sa.text("2")
    )
    research_max_pdf_mb: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=20, server_default=sa.text("20")
    )
    research_max_html_mb: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=5, server_default=sa.text("5")
    )
    research_max_pdf_pages: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=50, server_default=sa.text("50")
    )
    research_max_hops_cap: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=1, server_default=sa.text("1")
    )
    research_timeout_seconds: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=30, server_default=sa.text("30")
    )
    calibration_enabled: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=True, server_default=sa.text("true")
    )
    calibration_max_examples: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=6, server_default=sa.text("6")
    )
    digest_highlight_tier: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=4, server_default=sa.text("4")
    )
    digest_coverage_model_thresholds: Mapped[dict[str, float]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=dict,
        server_default=sa.text("'{}'::jsonb"),
    )
    # Milestone 1i synced Level-2 audio configuration columns (FR-AUD-09, FR-AUD-10)
    audio_enabled: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=True, server_default=sa.text("true")
    )
    audio_retention_days: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=14, server_default=sa.text("14")
    )
    audio_cache_max_gb: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=20, server_default=sa.text("20")
    )
    audio_free_space_floor_gb: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=5, server_default=sa.text("5")
    )
    audio_max_file_mb: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=300, server_default=sa.text("300")
    )
    audio_max_duration_minutes: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=240, server_default=sa.text("240")
    )
    audio_download_stall_seconds: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=30, server_default=sa.text("30")
    )
    audio_download_wall_seconds: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=600, server_default=sa.text("600")
    )
    audio_transcribe_wall_seconds: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=900, server_default=sa.text("900")
    )
    audio_vad_enabled: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=True, server_default=sa.text("true")
    )
    audio_default_language: Mapped[str] = mapped_column(
        sa.Text(), nullable=False, default="en", server_default=sa.text("'en'")
    )
    audio_analytics_prefixes: Mapped[list[str]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=lambda: list(DEFAULT_AUDIO_ANALYTICS_PREFIXES),
    )
    audio_prefer_publisher_transcript: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=True, server_default=sa.text("true")
    )
    audio_publisher_transcript_min_words: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=200, server_default=sa.text("200")
    )
    audio_transcript_window_pad_seconds: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=10, server_default=sa.text("10")
    )
    audio_transcript_window_max_words: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=900, server_default=sa.text("900")
    )
    audio_transcript_max_segments: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=5000, server_default=sa.text("5000")
    )
    audio_transcript_max_chars: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=400000, server_default=sa.text("400000")
    )
    digest_transcript_tiers: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.text("false")
    )
    # Milestone 1k synced Level-2 LLM model & context settings (FR-MOD-03)
    llm_chat_model: Mapped[str | None] = mapped_column(sa.Text(), nullable=True, default=None)
    llm_num_ctx: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True, default=None)
    # Milestone 1i worker-owned internal transcriber outage columns (never client-synced)
    transcriber_unavailable_since: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    transcriber_last_error: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class PromptConfig(Base):
    __tablename__ = "prompt_configs"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    version: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    origin: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    default_revision: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    template_text: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    model_override: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    is_active: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=False)
    notes: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class InterestProfile(Base):
    __tablename__ = "interest_profiles"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    version: Mapped[int] = mapped_column(sa.Integer(), nullable=False, unique=True)
    profile_markdown: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    is_active: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class ItemEnrichment(Base):
    __tablename__ = "item_enrichments"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    is_current: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=True)
    status: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    inherited_from_item_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    prompt_config_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("prompt_configs.id", ondelete="SET NULL"),
        nullable=True,
    )
    user_prompt_config_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("prompt_configs.id", ondelete="SET NULL"),
        nullable=True,
    )
    interest_profile_version: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    model_name: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    num_ctx: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True, default=None)
    tldr: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    takeaways: Mapped[list[str]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()), nullable=False, default=list
    )
    depth_type: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    relevance_tier: Mapped[int | None] = mapped_column(sa.SmallInteger(), nullable=True)
    relevance_rationale: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    research_context: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    digest_entries: Mapped[list[dict[str, Any]] | None] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text(), none_as_null=True), nullable=True
    )
    digest_teaser_kind: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    feed_instructions_hash: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    calibration_examples_hash: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    calibration_example_item_ids: Mapped[list[str]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=list,
        server_default=sa.text("'[]'::jsonb"),
    )
    prompt_truncated: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=False)
    prompt_eval_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    generation_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    parse_retries: Mapped[int] = mapped_column(sa.SmallInteger(), nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    # Milestone 1l blind A/B shadow enrichment provenance (D10: trial_id != NULL => non-current)
    trial_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("model_ab_trials.id", ondelete="RESTRICT"),
        nullable=True,
        default=None,
    )
    baseline_enrichment_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("item_enrichments.id", ondelete="RESTRICT"),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class Tag(Base):
    __tablename__ = "tags"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    slug: Mapped[str] = mapped_column(sa.Text(), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class ItemTag(Base):
    __tablename__ = "item_tags"

    item_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tag_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("tags.id", ondelete="CASCADE"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class Cluster(Base):
    __tablename__ = "clusters"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    representative_item_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    max_relevance_tier: Mapped[int | None] = mapped_column(sa.SmallInteger(), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    item_count: Mapped[int] = mapped_column(sa.Integer(), nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class ClusterExclusion(Base):
    __tablename__ = "cluster_exclusions"

    item_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="CASCADE"),
        primary_key=True,
    )
    excluded_cluster_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("clusters.id", ondelete="CASCADE"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class ItemEmbedding(Base):
    __tablename__ = "item_embeddings"

    item_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="CASCADE"),
        primary_key=True,
    )
    model_name: Mapped[str] = mapped_column(sa.Text(), primary_key=True)
    dimensions: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    input_kind: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    input_hash: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(PgVector(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class ResearchSource(Base):
    __tablename__ = "research_sources"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    entry_id: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    source_url: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    canonical_source_url: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    source_type: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    title: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    trigger_reason: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    fetch_status: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    hop_depth: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=1, server_default=sa.text("1")
    )
    extracted_excerpt: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    truncated: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.text("false")
    )
    page_count: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    content_bytes: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    error_message: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    content_fetched_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    fetched_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class FeedbackEvent(Base):
    __tablename__ = "feedback_events"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    client_mutation_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True), nullable=True, unique=True
    )
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("devices.id", ondelete="SET NULL"),
        nullable=True,
    )
    client_seq: Mapped[int | None] = mapped_column(sa.BigInteger(), nullable=True)
    target_type: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(postgresql.UUID(as_uuid=True), nullable=False)
    feedback_type: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    reason_text: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=dict,
        server_default=sa.text("'{}'::jsonb"),
    )
    effective_ts: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    archived_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class AudioAsset(Base):
    __tablename__ = "audio_assets"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    enclosure_url: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    fetch_url: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    final_url: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    cache_status: Mapped[str] = mapped_column(
        sa.Text(), nullable=False, default="absent", server_default=sa.text("'absent'")
    )
    storage_path: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    bytes: Mapped[int | None] = mapped_column(sa.BigInteger(), nullable=True)
    sha256: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    duration_s: Mapped[float | None] = mapped_column(sa.Float(), nullable=True)
    container: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    codec: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    content_type: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    downloaded_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    last_accessed_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    evicted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class ItemTranscript(Base):
    __tablename__ = "item_transcripts"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    audio_asset_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("audio_assets.id", ondelete="SET NULL"),
        nullable=True,
    )
    is_current: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=True, server_default=sa.text("true")
    )
    source: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    engine: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    model: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    engine_build: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    vad_enabled: Mapped[bool | None] = mapped_column(sa.Boolean(), nullable=True)
    language: Mapped[str] = mapped_column(
        sa.Text(), nullable=False, default="en", server_default=sa.text("'en'")
    )
    audio_duration_s: Mapped[float | None] = mapped_column(sa.Float(), nullable=True)
    transcribe_wall_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    word_count: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=0, server_default=sa.text("0")
    )
    char_count: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=0, server_default=sa.text("0")
    )
    segment_count: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=0, server_default=sa.text("0")
    )
    text: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    segments: Mapped[list[dict[str, Any]]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()), nullable=False, default=list
    )
    quality_flags: Mapped[list[str]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=list,
        server_default=sa.text("'[]'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class LlmConfigAudit(Base):
    """Append-only durable audit trail for Level-2 chat model & num_ctx changes (1k, NFR-SEC-06)."""

    __tablename__ = "llm_config_audit"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    actor_type: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("devices.id", ondelete="SET NULL"),
        nullable=True,
    )
    action: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    prev_chat_model: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    new_chat_model: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    prev_num_ctx: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    new_num_ctx: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    prev_effective_chat_model: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    new_effective_chat_model: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    prev_effective_num_ctx: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    new_effective_num_ctx: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    fit_status: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    estimated_memory_gib: Mapped[float | None] = mapped_column(sa.Float(), nullable=True)
    gpu_budget_gib: Mapped[float | None] = mapped_column(sa.Float(), nullable=True)
    reverted_from_audit_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("llm_config_audit.id", ondelete="SET NULL"),
        nullable=True,
    )
    notes: Mapped[str] = mapped_column(
        sa.Text(), nullable=False, default="", server_default=sa.text("''")
    )


class ModelAbTrial(Base):
    """Blind A/B shadow-enrichment model comparison trial (Milestone 1l, FR-EVAL-04)."""

    __tablename__ = "model_ab_trials"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    status: Mapped[str] = mapped_column(sa.Text(), nullable=False, default="active")
    baseline_model: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    baseline_num_ctx: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    candidate_model: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    candidate_num_ctx: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    daily_shadow_quota: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=10, server_default=sa.text("10")
    )
    queue_pause_threshold: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=20, server_default=sa.text("20")
    )
    consecutive_failures: Mapped[int] = mapped_column(
        sa.SmallInteger(), nullable=False, default=0, server_default=sa.text("0")
    )
    pause_reason: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    order_salt: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    notes: Mapped[str] = mapped_column(
        sa.Text(), nullable=False, default="", server_default=sa.text("''")
    )
    started_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


class ModelComparisonVote(Base):
    """Owner blind A/B preference vote for a ModelAbTrial item pair (Milestone 1l, FR-EVAL-04)."""

    __tablename__ = "model_comparison_votes"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    trial_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("model_ab_trials.id", ondelete="RESTRICT"),
        nullable=False,
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    baseline_enrichment_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("item_enrichments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    candidate_enrichment_id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("item_enrichments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    presented_order: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    winner: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    better_tier_side: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    chosen_tier: Mapped[int | None] = mapped_column(sa.SmallInteger(), nullable=True)
    item_was_read: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.text("false")
    )
    feedback_event_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("feedback_events.id", ondelete="SET NULL"),
        nullable=True,
    )
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("devices.id", ondelete="SET NULL"),
        nullable=True,
    )
    notes: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )
