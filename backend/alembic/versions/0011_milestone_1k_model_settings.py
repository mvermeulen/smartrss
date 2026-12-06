"""Milestone 1k: Level-2 LLM model/context settings, item_enrichments.num_ctx & llm_config_audit.

Revision ID: 0011_milestone_1k_model_settings
Revises: 0010_milestone_1i_audio
Create Date: 2026-12-06 10:35:00+00:00
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0011_milestone_1k_model_settings"
down_revision: str | Sequence[str] | None = "0010_milestone_1i_audio"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_APP_SETTINGS_ENTITY_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_DEFAULT_CHAT_MODEL = "qwen3.5:35b-a3b-q8_0-ctx256k"
_DEFAULT_NUM_CTX = 8192
_DEFAULT_MAX_NUM_CTX = 65536


def _read_env_defaults() -> tuple[str, int]:
    """Read Level-1 LLM defaults from os.environ matching Settings without ORM coupling (MC-08)."""
    raw_model = (os.environ.get("LLM_CHAT_MODEL") or _DEFAULT_CHAT_MODEL).strip()
    env_chat_model = raw_model or _DEFAULT_CHAT_MODEL

    try:
        max_ctx = int((os.environ.get("LLM_MAX_NUM_CTX") or str(_DEFAULT_MAX_NUM_CTX)).strip())
    except ValueError:
        max_ctx = _DEFAULT_MAX_NUM_CTX
    max_ctx = max(2048, min(1_048_576, max_ctx))

    try:
        num_ctx = int((os.environ.get("LLM_NUM_CTX") or str(_DEFAULT_NUM_CTX)).strip())
    except ValueError:
        num_ctx = _DEFAULT_NUM_CTX
    num_ctx = max(2048, min(max_ctx, num_ctx))
    return env_chat_model, num_ctx


def upgrade() -> None:
    # 1. Level-2 synced LLM model & context overrides on app_settings (NULL = inherit env)
    op.add_column("app_settings", sa.Column("llm_chat_model", sa.Text(), nullable=True))
    op.add_column("app_settings", sa.Column("llm_num_ctx", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_app_settings_llm_num_ctx",
        "app_settings",
        "llm_num_ctx IS NULL OR llm_num_ctx >= 2048",
    )

    # 2. Provenance num_ctx on item_enrichments
    op.add_column("item_enrichments", sa.Column("num_ctx", sa.Integer(), nullable=True))

    # 3. Durable append-only llm_config_audit table (NFR-SEC-06, 1k-D03)
    op.create_table(
        "llm_config_audit",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("actor_type", sa.Text(), nullable=False),
        sa.Column(
            "device_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("devices.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("prev_chat_model", sa.Text(), nullable=True),
        sa.Column("new_chat_model", sa.Text(), nullable=True),
        sa.Column("prev_num_ctx", sa.Integer(), nullable=True),
        sa.Column("new_num_ctx", sa.Integer(), nullable=True),
        sa.Column("prev_effective_chat_model", sa.Text(), nullable=False),
        sa.Column("new_effective_chat_model", sa.Text(), nullable=False),
        sa.Column("prev_effective_num_ctx", sa.Integer(), nullable=False),
        sa.Column("new_effective_num_ctx", sa.Integer(), nullable=False),
        sa.Column("fit_status", sa.Text(), nullable=True),
        sa.Column("estimated_memory_gib", sa.Float(), nullable=True),
        sa.Column("gpu_budget_gib", sa.Float(), nullable=True),
        sa.Column(
            "reverted_from_audit_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("llm_config_audit.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "notes",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.CheckConstraint(
            "actor_type IN ('api', 'cli', 'migration')",
            name="ck_llm_config_audit_actor_type",
        ),
        sa.CheckConstraint(
            "action IN ('set', 'revert', 'migrated_prompt_override')",
            name="ck_llm_config_audit_action",
        ),
        sa.CheckConstraint(
            "fit_status IS NULL OR fit_status IN ('fits', 'tight', 'does_not_fit', 'unknown')",
            name="ck_llm_config_audit_fit_status",
        ),
        sa.CheckConstraint(
            "char_length(notes) <= 500",
            name="ck_llm_config_audit_notes_len",
        ),
    )
    op.create_index(
        "ix_llm_config_audit_created_at",
        "llm_config_audit",
        [sa.text("created_at DESC"), sa.text("id DESC")],
    )

    # 4. Fold any active prompt_configs.model_override into app_settings.llm_chat_model (1k-D02, MC-08)
    conn = op.get_bind()
    active_prompts = conn.execute(
        sa.text(
            """
            SELECT id, name, model_override
            FROM prompt_configs
            WHERE is_active = TRUE
              AND name IN ('enrichment_system', 'enrichment_user')
              AND model_override IS NOT NULL
              AND btrim(model_override) <> ''
            """
        )
    ).all()

    by_name = {str(r.name): str(r.model_override).strip() for r in active_prompts}
    migrated_model = by_name.get("enrichment_system") or by_name.get("enrichment_user")
    if migrated_model:
        env_chat_model, env_num_ctx = _read_env_defaults()
        conn.execute(
            sa.text(
                """
                UPDATE app_settings
                SET llm_chat_model = :model,
                    updated_at = now()
                WHERE id = 1
                """
            ),
            {"model": migrated_model},
        )
        conn.execute(
            sa.text(
                """
                UPDATE prompt_configs
                SET model_override = NULL
                WHERE is_active = TRUE
                  AND name IN ('enrichment_system', 'enrichment_user')
                  AND model_override IS NOT NULL
                """
            )
        )
        conn.execute(
            sa.text(
                """
                INSERT INTO llm_config_audit (
                    id, actor_type, device_id, action,
                    prev_chat_model, new_chat_model,
                    prev_num_ctx, new_num_ctx,
                    prev_effective_chat_model, new_effective_chat_model,
                    prev_effective_num_ctx, new_effective_num_ctx,
                    fit_status, estimated_memory_gib, gpu_budget_gib,
                    reverted_from_audit_id, notes
                ) VALUES (
                    :id, 'migration', NULL, 'migrated_prompt_override',
                    NULL, :new_model,
                    NULL, NULL,
                    :prev_eff_model, :new_eff_model,
                    :eff_ctx, :eff_ctx,
                    NULL, NULL, NULL,
                    NULL, 'Migrated active prompt_configs.model_override into app_settings.llm_chat_model'
                )
                """
            ),
            {
                "id": uuid.uuid4(),
                "new_model": migrated_model,
                "prev_eff_model": env_chat_model,
                "new_eff_model": migrated_model,
                "eff_ctx": env_num_ctx,
            },
        )
        # Emit app_settings upsert into sync_changes if sync_state row exists (D2)
        seq_row = conn.execute(
            sa.text(
                """
                UPDATE sync_state
                SET current_seq = current_seq + 1, updated_at = now()
                WHERE id = 1
                RETURNING current_seq
                """
            )
        ).first()
        if seq_row is not None:
            conn.execute(
                sa.text(
                    """
                    INSERT INTO sync_changes (seq, entity_type, entity_id, op, changed_at)
                    VALUES (:seq, 'app_settings', :entity_id, 'upsert', now())
                    """
                ),
                {"seq": int(seq_row[0]), "entity_id": _APP_SETTINGS_ENTITY_ID},
            )


def downgrade() -> None:
    conn = op.get_bind()
    # MC-08: Restore non-null app_settings.llm_chat_model onto active enrichment_system.model_override
    row = conn.execute(sa.text("SELECT llm_chat_model FROM app_settings WHERE id = 1")).first()
    if row is not None and row[0] is not None and str(row[0]).strip():
        conn.execute(
            sa.text(
                """
                UPDATE prompt_configs
                SET model_override = :model
                WHERE is_active = TRUE AND name = 'enrichment_system'
                """
            ),
            {"model": str(row[0]).strip()},
        )

    op.drop_index("ix_llm_config_audit_created_at", table_name="llm_config_audit")
    op.drop_table("llm_config_audit")
    op.drop_column("item_enrichments", "num_ctx")
    op.drop_constraint("ck_app_settings_llm_num_ctx", "app_settings", type_="check")
    op.drop_column("app_settings", "llm_num_ctx")
    op.drop_column("app_settings", "llm_chat_model")
