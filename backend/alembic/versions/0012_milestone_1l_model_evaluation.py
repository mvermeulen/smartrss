"""Milestone 1l: Model evaluation blind A/B trials, shadow enrichments, and votes.

Revision ID: 0012_milestone_1l_model_eval
Revises: 0011_milestone_1k_model_settings
Create Date: 2026-12-06 17:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0012_milestone_1l_model_eval"
down_revision: str | Sequence[str] | None = "0011_milestone_1k_model_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. model_ab_trials (singleton active trial, canonical model names stored, ME-15)
    op.create_table(
        "model_ab_trials",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("baseline_model", sa.Text(), nullable=False),
        sa.Column("baseline_num_ctx", sa.Integer(), nullable=False),
        sa.Column("candidate_model", sa.Text(), nullable=False),
        sa.Column("candidate_num_ctx", sa.Integer(), nullable=False),
        sa.Column(
            "daily_shadow_quota",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("10"),
        ),
        sa.Column(
            "queue_pause_threshold",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("20"),
        ),
        sa.Column(
            "consecutive_failures",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("pause_reason", sa.Text(), nullable=True),
        sa.Column("order_salt", sa.Text(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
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
            "status IN ('active', 'paused', 'completed', 'cancelled')",
            name="ck_model_ab_trials_status",
        ),
        sa.CheckConstraint(
            "baseline_num_ctx >= 2048",
            name="ck_model_ab_trials_baseline_num_ctx",
        ),
        sa.CheckConstraint(
            "candidate_num_ctx >= 2048",
            name="ck_model_ab_trials_candidate_num_ctx",
        ),
        sa.CheckConstraint(
            "daily_shadow_quota BETWEEN 1 AND 100",
            name="ck_model_ab_trials_daily_shadow_quota",
        ),
        sa.CheckConstraint(
            "queue_pause_threshold BETWEEN 1 AND 500",
            name="ck_model_ab_trials_queue_pause_threshold",
        ),
        sa.CheckConstraint(
            "consecutive_failures >= 0",
            name="ck_model_ab_trials_consecutive_failures",
        ),
        sa.CheckConstraint(
            "baseline_model <> candidate_model OR baseline_num_ctx <> candidate_num_ctx",
            name="ck_model_ab_trials_distinct_target",
        ),
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_model_ab_trials_single_active "
        "ON model_ab_trials ((1)) WHERE status = 'active'"
    )

    # 2. item_enrichments shadow columns, FK ON DELETE RESTRICT, and D10 CHECK (ME-02, ME-04)
    op.add_column(
        "item_enrichments",
        sa.Column(
            "trial_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("model_ab_trials.id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.add_column(
        "item_enrichments",
        sa.Column(
            "baseline_enrichment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("item_enrichments.id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_item_enrichments_trial_non_current",
        "item_enrichments",
        "trial_id IS NULL OR (is_current = FALSE AND baseline_enrichment_id IS NOT NULL)",
    )
    op.create_index(
        "uq_item_enrichments_trial_item",
        "item_enrichments",
        ["trial_id", "item_id"],
        unique=True,
        postgresql_where=sa.text("trial_id IS NOT NULL"),
    )
    op.create_index(
        "ix_item_enrichments_trial_created",
        "item_enrichments",
        ["trial_id", sa.text("created_at DESC")],
        postgresql_where=sa.text("trial_id IS NOT NULL"),
    )

    # 3. model_comparison_votes (blind A/B votes with read/unread flag, ME-11)
    op.create_table(
        "model_comparison_votes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "trial_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("model_ab_trials.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("items.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "baseline_enrichment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("item_enrichments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "candidate_enrichment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("item_enrichments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("presented_order", sa.Text(), nullable=False),
        sa.Column("winner", sa.Text(), nullable=False),
        sa.Column("better_tier_side", sa.Text(), nullable=True),
        sa.Column("chosen_tier", sa.SmallInteger(), nullable=True),
        sa.Column(
            "item_was_read",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "feedback_event_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("feedback_events.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "device_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("devices.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "presented_order IN ('baseline_first', 'candidate_first')",
            name="ck_model_comparison_votes_presented_order",
        ),
        sa.CheckConstraint(
            "winner IN ('baseline', 'candidate', 'tie', 'both_bad')",
            name="ck_model_comparison_votes_winner",
        ),
        sa.CheckConstraint(
            "better_tier_side IS NULL OR better_tier_side IN ('baseline', 'candidate', 'same')",
            name="ck_model_comparison_votes_better_tier_side",
        ),
        sa.CheckConstraint(
            "chosen_tier IS NULL OR chosen_tier BETWEEN 1 AND 5",
            name="ck_model_comparison_votes_chosen_tier",
        ),
        sa.UniqueConstraint("trial_id", "item_id", name="uq_model_comparison_votes_trial_item"),
    )
    op.create_index(
        "ix_model_comparison_votes_trial_created",
        "model_comparison_votes",
        ["trial_id", sa.text("created_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_model_comparison_votes_trial_created", table_name="model_comparison_votes")
    op.drop_table("model_comparison_votes")

    # EV-07: Remove shadow rows before dropping trial_id so they never become ordinary history rows
    op.execute("DELETE FROM item_enrichments WHERE trial_id IS NOT NULL")

    op.drop_index("ix_item_enrichments_trial_created", table_name="item_enrichments")
    op.drop_index("uq_item_enrichments_trial_item", table_name="item_enrichments")
    op.drop_constraint(
        "ck_item_enrichments_trial_non_current",
        "item_enrichments",
        type_="check",
    )
    op.drop_column("item_enrichments", "baseline_enrichment_id")
    op.drop_column("item_enrichments", "trial_id")

    op.drop_index("uq_model_ab_trials_single_active", table_name="model_ab_trials")
    op.drop_table("model_ab_trials")
