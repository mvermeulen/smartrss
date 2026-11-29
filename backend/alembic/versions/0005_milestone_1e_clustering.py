"""Milestone 1e: pgvector, clusters, cluster_exclusions, item_embeddings & settings.

Revision ID: 0005_milestone_1e_clustering
Revises: 0004_milestone_1d_llm_enrich
Create Date: 2026-11-28 17:00:00+00:00
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


class _PgVector(sa.types.UserDefinedType):
    """Self-contained pgvector column type so migration 0005 never imports app models (X-08)."""

    cache_ok = True

    def get_col_spec(self, **_kw: object) -> str:
        return "vector"


# revision identifiers, used by Alembic.
revision: str = "0005_milestone_1e_clustering"
down_revision: str | Sequence[str] | None = "0004_milestone_1d_llm_enrich"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_APP_SETTINGS_ENTITY_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def upgrade() -> None:
    # 1. Enable pgvector extension
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # 2. clusters
    op.create_table(
        "clusters",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "representative_item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("items.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("max_relevance_tier", sa.SmallInteger(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "item_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "max_relevance_tier IS NULL OR max_relevance_tier BETWEEN 1 AND 5",
            name="ck_clusters_max_relevance_tier",
        ),
        sa.CheckConstraint("item_count >= 0", name="ck_clusters_item_count"),
    )
    op.create_index(
        "ix_clusters_active_multi_last_seen",
        "clusters",
        [sa.text("last_seen_at DESC"), "id"],
        postgresql_where=sa.text("deleted_at IS NULL AND item_count >= 2"),
    )

    # 3. cluster_exclusions
    op.create_table(
        "cluster_exclusions",
        sa.Column(
            "item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("items.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "excluded_cluster_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("clusters.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_cluster_exclusions_cluster",
        "cluster_exclusions",
        ["excluded_cluster_id"],
    )

    # 4. item_embeddings (model-versioned, J-13 dims check, Q-6 exact window scans)
    op.create_table(
        "item_embeddings",
        sa.Column(
            "item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("items.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("model_name", sa.Text(), primary_key=True),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("input_kind", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("embedding", _PgVector(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "dimensions > 0 AND dimensions <= 4096",
            name="ck_item_embeddings_dimensions",
        ),
        sa.CheckConstraint(
            "length(input_kind) BETWEEN 1 AND 64",
            name="ck_item_embeddings_input_kind",
        ),
        sa.CheckConstraint(
            "vector_dims(embedding) = dimensions",
            name="ck_item_embeddings_dims_match",
        ),
    )
    op.create_index(
        "ix_item_embeddings_model_created",
        "item_embeddings",
        ["model_name", sa.text("created_at DESC")],
    )

    # 5. items additions (cluster_id + server-only semantic_pending_reason & merge provenance)
    op.add_column(
        "items",
        sa.Column(
            "cluster_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("clusters.id", ondelete="SET NULL", name="fk_items_cluster_id"),
            nullable=True,
        ),
    )
    op.add_column(
        "items",
        sa.Column("semantic_pending_reason", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_items_semantic_pending_reason",
        "items",
        "semantic_pending_reason IS NULL OR semantic_pending_reason IN ('embed_outage', 'chat_outage')",
    )
    op.add_column("items", sa.Column("cluster_match_reason", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_items_cluster_match_reason",
        "items",
        "cluster_match_reason IS NULL OR cluster_match_reason IN "
        "('singleton', 'exact_url', 'embedding_auto', 'embedding_llm_confirmed', 'user_split')",
    )
    op.add_column("items", sa.Column("cluster_match_similarity", sa.Float(), nullable=True))
    op.create_check_constraint(
        "ck_items_cluster_match_similarity",
        "items",
        "cluster_match_similarity IS NULL OR "
        "(cluster_match_similarity >= -1.0 AND cluster_match_similarity <= 1.0)",
    )
    op.add_column(
        "items",
        sa.Column("cluster_matched_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_items_cluster_id",
        "items",
        ["cluster_id"],
        postgresql_where=sa.text("cluster_id IS NOT NULL"),
    )
    op.create_index(
        "ix_items_fetched_at_clustered",
        "items",
        [sa.text("fetched_at DESC"), "id"],
        postgresql_where=sa.text("cluster_id IS NOT NULL"),
    )
    op.create_index(
        "ix_items_semantic_pending",
        "items",
        [sa.text("fetched_at ASC"), "id"],
        postgresql_where=sa.text("semantic_pending_reason IS NOT NULL"),
    )

    # 6. item_enrichments.inherited_from_item_id
    op.add_column(
        "item_enrichments",
        sa.Column(
            "inherited_from_item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "items.id",
                ondelete="SET NULL",
                name="fk_item_enrichments_inherited_from",
            ),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_item_enrichments_inherited_from",
        "item_enrichments",
        ["inherited_from_item_id"],
        postgresql_where=sa.text("is_current = TRUE AND inherited_from_item_id IS NOT NULL"),
    )

    # 7. stage_metrics.outcome constraint widened for 1e cluster_item degradation outcomes
    op.drop_constraint("ck_stage_metrics_outcome", "stage_metrics", type_="check")
    op.create_check_constraint(
        "ck_stage_metrics_outcome",
        "stage_metrics",
        "outcome IS NULL OR outcome IN "
        "('fetched', 'not_modified', 'degraded_url_only', 'borderline_deferred')",
    )

    # 8. app_settings: 5 synced clustering columns + 2 internal worker-owned outage columns
    op.add_column(
        "app_settings",
        sa.Column(
            "clustering_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "cluster_window_hours",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("72"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "cluster_max_span_hours",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("168"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "cluster_borderline_llm_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "cluster_model_thresholds",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column("embed_unavailable_since", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "app_settings",
        sa.Column("embed_last_error", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_app_settings_cluster_window_hours",
        "app_settings",
        "cluster_window_hours BETWEEN 1 AND 720",
    )
    op.create_check_constraint(
        "ck_app_settings_cluster_max_span_hours",
        "app_settings",
        "cluster_max_span_hours BETWEEN 1 AND 2160",
    )

    # 9. Emit commit-ordered app_settings upsert in sync_changes for upgraded 1d clients (W-13)
    bind = op.get_bind()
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
    bind = op.get_bind()

    # 1. Revert app_settings columns
    op.drop_constraint("ck_app_settings_cluster_max_span_hours", "app_settings", type_="check")
    op.drop_constraint("ck_app_settings_cluster_window_hours", "app_settings", type_="check")
    op.drop_column("app_settings", "embed_last_error")
    op.drop_column("app_settings", "embed_unavailable_since")
    op.drop_column("app_settings", "cluster_model_thresholds")
    op.drop_column("app_settings", "cluster_borderline_llm_enabled")
    op.drop_column("app_settings", "cluster_max_span_hours")
    op.drop_column("app_settings", "cluster_window_hours")
    op.drop_column("app_settings", "clustering_enabled")

    # 2. Restore stage_metrics.outcome constraint safely
    bind.execute(
        sa.text(
            "UPDATE stage_metrics SET outcome = NULL "
            "WHERE outcome IN ('degraded_url_only', 'borderline_deferred')"
        )
    )
    op.drop_constraint("ck_stage_metrics_outcome", "stage_metrics", type_="check")
    op.create_check_constraint(
        "ck_stage_metrics_outcome",
        "stage_metrics",
        "outcome IS NULL OR outcome IN ('fetched', 'not_modified')",
    )

    # 3. Drop item_enrichments.inherited_from_item_id
    op.drop_index("ix_item_enrichments_inherited_from", table_name="item_enrichments")
    op.drop_constraint("fk_item_enrichments_inherited_from", "item_enrichments", type_="foreignkey")
    op.drop_column("item_enrichments", "inherited_from_item_id")

    # 4. Drop item_embeddings & cluster_exclusions
    op.drop_index("ix_item_embeddings_model_created", table_name="item_embeddings")
    op.drop_table("item_embeddings")
    op.drop_index("ix_cluster_exclusions_cluster", table_name="cluster_exclusions")
    op.drop_table("cluster_exclusions")

    # 5. Drop items.cluster_id & clustering columns BEFORE dropping clusters (circular FK)
    op.drop_index("ix_items_semantic_pending", table_name="items")
    op.drop_index("ix_items_fetched_at_clustered", table_name="items")
    op.drop_index("ix_items_cluster_id", table_name="items")
    op.drop_column("items", "cluster_matched_at")
    op.drop_constraint("ck_items_cluster_match_similarity", "items", type_="check")
    op.drop_column("items", "cluster_match_similarity")
    op.drop_constraint("ck_items_cluster_match_reason", "items", type_="check")
    op.drop_column("items", "cluster_match_reason")
    op.drop_constraint("ck_items_semantic_pending_reason", "items", type_="check")
    op.drop_column("items", "semantic_pending_reason")
    op.drop_constraint("fk_items_cluster_id", "items", type_="foreignkey")
    op.drop_column("items", "cluster_id")

    # 6. Drop clusters (extension vector intentionally left installed)
    op.drop_index("ix_clusters_active_multi_last_seen", table_name="clusters")
    op.drop_table("clusters")
