"""SQLAlchemy 2.0 ORM models for Milestones 1a–1b."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

DEFAULT_RESEARCH_POLICY: dict[str, Any] = {
    "enabled": False,
    "fetch_pdfs": False,
    "guidance": "",
    "max_hops": 1,
}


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
    research_policy: Mapped[dict[str, Any]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        default=lambda: dict(DEFAULT_RESEARCH_POLICY),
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
    guid: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    raw_url: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    canonical_url: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    title: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    author: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    raw_summary: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    extracted_text: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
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
    tldr: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    takeaways: Mapped[list[str]] = mapped_column(
        postgresql.JSONB(astext_type=sa.Text()), nullable=False, default=list
    )
    depth_type: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    relevance_tier: Mapped[int | None] = mapped_column(sa.SmallInteger(), nullable=True)
    relevance_rationale: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    research_context: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    feed_instructions_hash: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    prompt_truncated: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False, default=False)
    prompt_eval_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    generation_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    parse_retries: Mapped[int] = mapped_column(sa.SmallInteger(), nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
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
