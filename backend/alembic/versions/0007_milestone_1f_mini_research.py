"""Milestone 1f: research_sources table, items.extracted_links, and app_settings research guardrails.

Revision ID: 0007_milestone_1f_mini_research
Revises: 0006_extracted_body_hash
Create Date: 2026-11-30 12:00:00+00:00
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0007_milestone_1f_mini_research"
down_revision: str | Sequence[str] | None = "0006_extracted_body_hash"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_APP_SETTINGS_ENTITY_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def upgrade() -> None:
    # 1. research_sources table
    op.create_table(
        "research_sources",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("items.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("canonical_source_url", sa.Text(), nullable=False),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("trigger_reason", sa.Text(), nullable=False),
        sa.Column("fetch_status", sa.Text(), nullable=False),
        sa.Column("hop_depth", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column("extracted_excerpt", sa.Text(), nullable=True),
        sa.Column("truncated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("content_bytes", sa.Integer(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("content_fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "source_type IN ('pdf', 'arxiv', 'html', 'repo', 'other')",
            name="ck_research_sources_source_type",
        ),
        sa.CheckConstraint(
            "trigger_reason IN ('feed_policy', 'heuristic', 'user_request')",
            name="ck_research_sources_trigger_reason",
        ),
        sa.CheckConstraint(
            "fetch_status IN ('pending', 'ok', 'skipped_guardrail', 'failed')",
            name="ck_research_sources_fetch_status",
        ),
        sa.CheckConstraint(
            "hop_depth BETWEEN 0 AND 2",
            name="ck_research_sources_hop_depth",
        ),
        sa.CheckConstraint(
            "page_count IS NULL OR page_count >= 0",
            name="ck_research_sources_page_count",
        ),
        sa.CheckConstraint(
            "content_bytes IS NULL OR content_bytes >= 0",
            name="ck_research_sources_content_bytes",
        ),
        sa.UniqueConstraint(
            "item_id",
            "canonical_source_url",
            name="uq_research_sources_item_canonical_url",
        ),
    )
    op.create_index(
        "ix_research_sources_item_created",
        "research_sources",
        ["item_id", sa.text("created_at ASC"), sa.text("id ASC")],
    )
    op.create_index(
        "ix_research_sources_canonical_ok",
        "research_sources",
        ["canonical_source_url", sa.text("content_fetched_at DESC")],
        postgresql_where=sa.text("fetch_status = 'ok' AND content_fetched_at IS NOT NULL"),
    )

    # 2. items.extracted_links (server-only JSONB, never client-synced)
    op.add_column(
        "items",
        sa.Column(
            "extracted_links",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )

    # 3. app_settings: 8 synced mini-research guardrail columns
    op.add_column(
        "app_settings",
        sa.Column(
            "research_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "research_auto_heuristic_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "research_max_sources_per_item",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("2"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "research_max_pdf_mb",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("20"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "research_max_html_mb",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("5"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "research_max_pdf_pages",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("50"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "research_max_hops_cap",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "research_timeout_seconds",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("30"),
        ),
    )
    op.create_check_constraint(
        "ck_app_settings_research_max_sources_per_item",
        "app_settings",
        "research_max_sources_per_item BETWEEN 1 AND 5",
    )
    op.create_check_constraint(
        "ck_app_settings_research_max_pdf_mb",
        "app_settings",
        "research_max_pdf_mb BETWEEN 1 AND 50",
    )
    op.create_check_constraint(
        "ck_app_settings_research_max_html_mb",
        "app_settings",
        "research_max_html_mb BETWEEN 1 AND 20",
    )
    op.create_check_constraint(
        "ck_app_settings_research_max_pdf_pages",
        "app_settings",
        "research_max_pdf_pages BETWEEN 5 AND 200",
    )
    op.create_check_constraint(
        "ck_app_settings_research_max_hops_cap",
        "app_settings",
        "research_max_hops_cap BETWEEN 1 AND 2",
    )
    op.create_check_constraint(
        "ck_app_settings_research_timeout_seconds",
        "app_settings",
        "research_timeout_seconds BETWEEN 5 AND 120",
    )

    # 4. Emit commit-ordered app_settings upsert in sync_changes for upgraded clients (D5)
    bind = op.get_bind()
    has_settings = bind.execute(
        sa.text("SELECT 1 FROM app_settings WHERE id = 1")
    ).scalar_one_or_none()
    if has_settings is not None:
        seq_row = bind.execute(
            sa.text(
                "UPDATE sync_state SET current_seq = current_seq + 1, updated_at = clock_timestamp() "
                "WHERE id = 1 RETURNING current_seq"
            )
        ).one_or_none()
        if seq_row is not None:
            new_seq = int(seq_row[0])
            bind.execute(
                sa.text(
                    "INSERT INTO sync_changes (seq, entity_type, entity_id, op, changed_at) "
                    "VALUES (:seq, 'app_settings', :entity_id, 'upsert', clock_timestamp())"
                ),
                {"seq": new_seq, "entity_id": _APP_SETTINGS_ENTITY_ID},
            )


def downgrade() -> None:
    # 1. Revert app_settings research columns
    op.drop_constraint("ck_app_settings_research_timeout_seconds", "app_settings", type_="check")
    op.drop_constraint("ck_app_settings_research_max_hops_cap", "app_settings", type_="check")
    op.drop_constraint("ck_app_settings_research_max_pdf_pages", "app_settings", type_="check")
    op.drop_constraint("ck_app_settings_research_max_html_mb", "app_settings", type_="check")
    op.drop_constraint("ck_app_settings_research_max_pdf_mb", "app_settings", type_="check")
    op.drop_constraint(
        "ck_app_settings_research_max_sources_per_item", "app_settings", type_="check"
    )
    op.drop_column("app_settings", "research_timeout_seconds")
    op.drop_column("app_settings", "research_max_hops_cap")
    op.drop_column("app_settings", "research_max_pdf_pages")
    op.drop_column("app_settings", "research_max_html_mb")
    op.drop_column("app_settings", "research_max_pdf_mb")
    op.drop_column("app_settings", "research_max_sources_per_item")
    op.drop_column("app_settings", "research_auto_heuristic_enabled")
    op.drop_column("app_settings", "research_enabled")

    # 2. Revert items.extracted_links
    op.drop_column("items", "extracted_links")

    # 3. Drop research_sources
    op.drop_index("ix_research_sources_canonical_ok", table_name="research_sources")
    op.drop_index("ix_research_sources_item_created", table_name="research_sources")
    op.drop_table("research_sources")
