"""Milestone 1h: digest content_kind, page HTML/paywall, podcast enclosures, digest_entries & entry research.

Revision ID: 0009_milestone_1h_digests
Revises: 0008_milestone_1g_feedback
Create Date: 2026-12-02 10:45:00+00:00
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0009_milestone_1h_digests"
down_revision: str | Sequence[str] | None = "0008_milestone_1g_feedback"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_APP_SETTINGS_ENTITY_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def upgrade() -> None:
    # 1. feeds additions (FR-DIG-01)
    op.add_column(
        "feeds",
        sa.Column(
            "content_kind",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'article'"),
        ),
    )
    op.add_column(
        "feeds",
        sa.Column("suggested_content_kind", sa.Text(), nullable=True),
    )
    op.add_column(
        "feeds",
        sa.Column(
            "content_kind_suggestion_dismissed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_check_constraint(
        "ck_feeds_content_kind",
        "feeds",
        "content_kind IN ('article', 'digest', 'podcast')",
    )
    op.create_check_constraint(
        "ck_feeds_suggested_content_kind",
        "feeds",
        "suggested_content_kind IS NULL OR suggested_content_kind IN ('digest', 'podcast')",
    )

    # 2. items additions (FR-DIG-02, FR-DIG-08, HD-04-F1)
    op.add_column(
        "items",
        sa.Column("extracted_html", sa.Text(), nullable=True),
    )
    op.add_column(
        "items",
        sa.Column(
            "page_paywall_detected",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "items",
        sa.Column("enclosure_url", sa.Text(), nullable=True),
    )
    op.add_column(
        "items",
        sa.Column("enclosure_type", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_items_extracted_html_bytes",
        "items",
        "extracted_html IS NULL OR octet_length(extracted_html) <= 262144",
    )
    op.create_check_constraint(
        "ck_items_enclosure_url_len",
        "items",
        "enclosure_url IS NULL OR char_length(enclosure_url) <= 2048",
    )
    op.create_check_constraint(
        "ck_items_enclosure_type_len",
        "items",
        "enclosure_type IS NULL OR char_length(enclosure_type) <= 128",
    )

    # 3. item_enrichments additions (M-a, HD-04, HD-04-F1)
    op.add_column(
        "item_enrichments",
        sa.Column(
            "digest_entries",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "item_enrichments",
        sa.Column("digest_teaser_kind", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_item_enrichments_digest_entries_bound",
        "item_enrichments",
        "digest_entries IS NULL OR ("
        "jsonb_typeof(digest_entries) = 'array' AND jsonb_array_length(digest_entries) <= 80"
        ")",
    )
    op.create_check_constraint(
        "ck_item_enrichments_digest_teaser_kind",
        "item_enrichments",
        "digest_teaser_kind IS NULL OR digest_teaser_kind IN ('paid_paywall', 'feed_teaser')",
    )

    # 4. research_sources entry_id & dual partial unique indexes (FR-DIG-05, HD-01)
    op.add_column(
        "research_sources",
        sa.Column("entry_id", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_research_sources_entry_id_len",
        "research_sources",
        "entry_id IS NULL OR (char_length(entry_id) BETWEEN 1 AND 64)",
    )
    op.drop_constraint(
        "uq_research_sources_item_canonical_url",
        "research_sources",
        type_="unique",
    )
    op.create_index(
        "uq_research_sources_item_canonical_url_null",
        "research_sources",
        ["item_id", "canonical_source_url"],
        unique=True,
        postgresql_where=sa.text("entry_id IS NULL"),
    )
    op.create_index(
        "uq_research_sources_item_entry_canonical_url",
        "research_sources",
        ["item_id", "entry_id", "canonical_source_url"],
        unique=True,
        postgresql_where=sa.text("entry_id IS NOT NULL"),
    )
    op.create_index(
        "ix_research_sources_item_entry",
        "research_sources",
        ["item_id", "entry_id"],
        postgresql_where=sa.text("entry_id IS NOT NULL"),
    )

    # 5. app_settings synced digest columns (FR-DIG-04, FR-DIG-06)
    op.add_column(
        "app_settings",
        sa.Column(
            "digest_highlight_tier",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("4"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "digest_coverage_model_thresholds",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "ck_app_settings_digest_highlight_tier",
        "app_settings",
        "digest_highlight_tier BETWEEN 1 AND 5",
    )
    op.create_check_constraint(
        "ck_app_settings_digest_coverage_thresholds_obj",
        "app_settings",
        "jsonb_typeof(digest_coverage_model_thresholds) = 'object'",
    )

    # 6. Emit commit-ordered app_settings upsert in sync_changes for upgraded clients (D5)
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
    # 1. Revert app_settings digest columns
    op.drop_constraint(
        "ck_app_settings_digest_coverage_thresholds_obj", "app_settings", type_="check"
    )
    op.drop_constraint("ck_app_settings_digest_highlight_tier", "app_settings", type_="check")
    op.drop_column("app_settings", "digest_coverage_model_thresholds")
    op.drop_column("app_settings", "digest_highlight_tier")

    # 2. Revert research_sources entry_id & restore single unique constraint
    op.execute(sa.text("DELETE FROM research_sources WHERE entry_id IS NOT NULL"))
    op.drop_index("ix_research_sources_item_entry", table_name="research_sources")
    op.drop_index("uq_research_sources_item_entry_canonical_url", table_name="research_sources")
    op.drop_index("uq_research_sources_item_canonical_url_null", table_name="research_sources")
    op.drop_constraint("ck_research_sources_entry_id_len", "research_sources", type_="check")
    op.drop_column("research_sources", "entry_id")
    op.create_unique_constraint(
        "uq_research_sources_item_canonical_url",
        "research_sources",
        ["item_id", "canonical_source_url"],
    )

    # 3. Revert item_enrichments digest columns
    op.drop_constraint("ck_item_enrichments_digest_teaser_kind", "item_enrichments", type_="check")
    op.drop_constraint(
        "ck_item_enrichments_digest_entries_bound", "item_enrichments", type_="check"
    )
    op.drop_column("item_enrichments", "digest_teaser_kind")
    op.drop_column("item_enrichments", "digest_entries")

    # 4. Revert items additions
    op.drop_constraint("ck_items_enclosure_type_len", "items", type_="check")
    op.drop_constraint("ck_items_enclosure_url_len", "items", type_="check")
    op.drop_constraint("ck_items_extracted_html_bytes", "items", type_="check")
    op.drop_column("items", "enclosure_type")
    op.drop_column("items", "enclosure_url")
    op.drop_column("items", "page_paywall_detected")
    op.drop_column("items", "extracted_html")

    # 5. Revert feeds additions
    op.drop_constraint("ck_feeds_suggested_content_kind", "feeds", type_="check")
    op.drop_constraint("ck_feeds_content_kind", "feeds", type_="check")
    op.drop_column("feeds", "content_kind_suggestion_dismissed")
    op.drop_column("feeds", "suggested_content_kind")
    op.drop_column("feeds", "content_kind")
