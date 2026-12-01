"""Milestone 1g: feedback_events table, item_enrichments calibration provenance & app_settings calibration.

Revision ID: 0008_milestone_1g_feedback
Revises: 0007_milestone_1f_mini_research
Create Date: 2026-12-01 10:00:00+00:00
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0008_milestone_1g_feedback"
down_revision: str | Sequence[str] | None = "0007_milestone_1f_mini_research"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_APP_SETTINGS_ENTITY_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def upgrade() -> None:
    # 1. feedback_events durable table (1g §3.1, GD-02, GD-12)
    op.create_table(
        "feedback_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("client_mutation_id", postgresql.UUID(as_uuid=True), nullable=True, unique=True),
        sa.Column(
            "device_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("devices.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("client_seq", sa.BigInteger(), nullable=True),
        sa.Column("target_type", sa.Text(), nullable=False),
        sa.Column("target_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("feedback_type", sa.Text(), nullable=False),
        sa.Column("reason_text", sa.Text(), nullable=True),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "effective_ts",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "client_seq IS NULL OR client_seq >= 0",
            name="ck_feedback_events_client_seq",
        ),
        sa.CheckConstraint(
            "target_type IN ('item', 'feed', 'cluster')",
            name="ck_feedback_events_target_type",
        ),
        sa.CheckConstraint(
            "feedback_type IN ("
            "'thumbs_up', 'thumbs_down', 'clear_vote', "
            "'feed_instruction', 'split_cluster', 'config_fetch_pdfs_audit'"
            ")",
            name="ck_feedback_events_feedback_type",
        ),
        sa.CheckConstraint(
            "(target_type = 'item' AND feedback_type IN ('thumbs_up', 'thumbs_down', 'clear_vote'))"
            " OR (target_type = 'feed' AND feedback_type IN "
            "('feed_instruction', 'config_fetch_pdfs_audit'))"
            " OR (target_type = 'cluster' AND feedback_type = 'split_cluster')",
            name="ck_feedback_events_target_coupling",
        ),
        sa.CheckConstraint(
            "reason_text IS NULL OR char_length(reason_text) <= 500",
            name="ck_feedback_events_reason_len",
        ),
        sa.CheckConstraint(
            "feedback_type <> 'feed_instruction' "
            "OR (reason_text IS NOT NULL AND char_length(btrim(reason_text)) >= 1)",
            name="ck_feedback_events_feed_instruction_reason",
        ),
        sa.CheckConstraint(
            "feedback_type <> 'clear_vote' OR reason_text IS NULL",
            name="ck_feedback_events_clear_vote_no_reason",
        ),
    )
    op.create_index(
        "ix_feedback_events_target_eff",
        "feedback_events",
        ["target_type", "target_id", sa.text("effective_ts DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_feedback_events_active_feed_instr",
        "feedback_events",
        ["target_id", sa.text("created_at ASC"), sa.text("id ASC")],
        postgresql_where=sa.text(
            "target_type = 'feed' AND feedback_type = 'feed_instruction' AND archived_at IS NULL"
        ),
    )
    op.create_index(
        "ix_feedback_events_item_votes_eff",
        "feedback_events",
        [sa.text("effective_ts DESC"), sa.text("id DESC")],
        postgresql_where=sa.text(
            "target_type = 'item' AND feedback_type IN ('thumbs_up', 'thumbs_down', 'clear_vote')"
        ),
    )

    # 2. item_enrichments calibration provenance columns (GD-07)
    op.add_column(
        "item_enrichments",
        sa.Column("calibration_examples_hash", sa.Text(), nullable=True),
    )
    op.add_column(
        "item_enrichments",
        sa.Column(
            "calibration_example_item_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "ck_item_enrichments_calibration_ids_bound",
        "item_enrichments",
        "jsonb_typeof(calibration_example_item_ids) = 'array' "
        "AND jsonb_array_length(calibration_example_item_ids) <= 12",
    )

    # 3. app_settings synced calibration columns (OQ-1)
    op.add_column(
        "app_settings",
        sa.Column(
            "calibration_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "calibration_max_examples",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("6"),
        ),
    )
    op.create_check_constraint(
        "ck_app_settings_calibration_max_examples",
        "app_settings",
        "calibration_max_examples BETWEEN 0 AND 12",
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
    # 1. Revert app_settings calibration columns
    op.drop_constraint("ck_app_settings_calibration_max_examples", "app_settings", type_="check")
    op.drop_column("app_settings", "calibration_max_examples")
    op.drop_column("app_settings", "calibration_enabled")

    # 2. Revert item_enrichments calibration provenance columns
    op.drop_constraint(
        "ck_item_enrichments_calibration_ids_bound", "item_enrichments", type_="check"
    )
    op.drop_column("item_enrichments", "calibration_example_item_ids")
    op.drop_column("item_enrichments", "calibration_examples_hash")

    # 3. Drop feedback_events table & indexes
    op.drop_index("ix_feedback_events_item_votes_eff", table_name="feedback_events")
    op.drop_index("ix_feedback_events_active_feed_instr", table_name="feedback_events")
    op.drop_index("ix_feedback_events_target_eff", table_name="feedback_events")
    op.drop_table("feedback_events")
