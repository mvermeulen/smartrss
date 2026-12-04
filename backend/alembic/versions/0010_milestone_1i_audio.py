"""Milestone 1i: podcast audio policy, audio_assets, item_transcripts, audio settings & telemetry.

Revision ID: 0010_milestone_1i_audio
Revises: 0009_milestone_1h_digests
Create Date: 2026-12-03 10:30:00+00:00
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0010_milestone_1i_audio"
down_revision: str | Sequence[str] | None = "0009_milestone_1h_digests"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_APP_SETTINGS_ENTITY_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")

_DEFAULT_ANALYTICS_PREFIXES_JSON = json.dumps(
    [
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
)


def upgrade() -> None:
    # 1. feeds.audio_policy (FR-AUD-02)
    op.add_column(
        "feeds",
        sa.Column(
            "audio_policy",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text(
                '\'{"mode": "on_demand", "language": null, "keep_audio_days": null}\'::jsonb'
            ),
        ),
    )
    op.create_check_constraint(
        "ck_feeds_audio_policy",
        "feeds",
        "jsonb_typeof(audio_policy) = 'object' AND audio_policy->>'mode' IN ('off', 'on_demand')",
    )

    # 2. items.transcript_status & transcript_error (FR-AUD-01, D4)
    op.add_column(
        "items",
        sa.Column(
            "transcript_status",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'none'"),
        ),
    )
    op.add_column(
        "items",
        sa.Column("transcript_error", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_items_transcript_status",
        "items",
        "transcript_status IN ('none', 'queued', 'downloading', 'transcribing', 'ready', 'failed')",
    )
    op.create_check_constraint(
        "ck_items_transcript_error_len",
        "items",
        "transcript_error IS NULL OR char_length(transcript_error) <= 300",
    )

    # 3. audio_assets (server-only rebuildable cache metadata, FR-AUD-04)
    op.create_table(
        "audio_assets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("items.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("enclosure_url", sa.Text(), nullable=False),
        sa.Column("fetch_url", sa.Text(), nullable=False),
        sa.Column("final_url", sa.Text(), nullable=True),
        sa.Column(
            "cache_status",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'absent'"),
        ),
        sa.Column("storage_path", sa.Text(), nullable=True),
        sa.Column("bytes", sa.BigInteger(), nullable=True),
        sa.Column("sha256", sa.Text(), nullable=True),
        sa.Column("duration_s", sa.Double(), nullable=True),
        sa.Column("container", sa.Text(), nullable=True),
        sa.Column("codec", sa.Text(), nullable=True),
        sa.Column("content_type", sa.Text(), nullable=True),
        sa.Column("downloaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("evicted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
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
        sa.UniqueConstraint("item_id", name="uq_audio_assets_item_id"),
        sa.CheckConstraint(
            "char_length(enclosure_url) <= 2048",
            name="ck_audio_assets_enclosure_url_len",
        ),
        sa.CheckConstraint(
            "char_length(fetch_url) <= 2048",
            name="ck_audio_assets_fetch_url_len",
        ),
        sa.CheckConstraint(
            "final_url IS NULL OR char_length(final_url) <= 2048",
            name="ck_audio_assets_final_url_len",
        ),
        sa.CheckConstraint(
            "cache_status IN ('absent', 'downloading', 'present', 'evicted', 'failed')",
            name="ck_audio_assets_cache_status",
        ),
        sa.CheckConstraint(
            "storage_path IS NULL OR storage_path ~ '^[0-9a-f-]{36}\\.(mp3|m4a|ogg)$'",
            name="ck_audio_assets_storage_path_fmt",
        ),
        sa.CheckConstraint(
            "bytes IS NULL OR bytes >= 0",
            name="ck_audio_assets_bytes_nonneg",
        ),
        sa.CheckConstraint(
            "sha256 IS NULL OR char_length(sha256) = 64",
            name="ck_audio_assets_sha256_len",
        ),
        sa.CheckConstraint(
            "duration_s IS NULL OR duration_s >= 0",
            name="ck_audio_assets_duration_nonneg",
        ),
        sa.CheckConstraint(
            "container IS NULL OR container IN ('mp3', 'mp4', 'ogg')",
            name="ck_audio_assets_container",
        ),
        sa.CheckConstraint(
            "codec IS NULL OR codec IN ('mp3', 'aac', 'opus', 'vorbis')",
            name="ck_audio_assets_codec",
        ),
        sa.CheckConstraint(
            "content_type IS NULL OR char_length(content_type) <= 128",
            name="ck_audio_assets_content_type_len",
        ),
        sa.CheckConstraint(
            "error_message IS NULL OR char_length(error_message) <= 500",
            name="ck_audio_assets_error_len",
        ),
    )
    op.create_index(
        "ix_audio_assets_present_lru",
        "audio_assets",
        [sa.text("COALESCE(last_accessed_at, downloaded_at) ASC"), sa.text("id ASC")],
        postgresql_where=sa.text("cache_status = 'present'"),
    )

    # 4. item_transcripts (durable versioned transcripts, FR-AUD-06)
    op.create_table(
        "item_transcripts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("items.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "audio_asset_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("audio_assets.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "is_current",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("engine", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("engine_build", sa.Text(), nullable=True),
        sa.Column("vad_enabled", sa.Boolean(), nullable=True),
        sa.Column(
            "language",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'en'"),
        ),
        sa.Column("audio_duration_s", sa.Double(), nullable=True),
        sa.Column("transcribe_wall_ms", sa.Integer(), nullable=True),
        sa.Column("word_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("char_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("segment_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column(
            "segments",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            "quality_flags",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "source IN ('publisher', 'local')",
            name="ck_item_transcripts_source",
        ),
        sa.CheckConstraint(
            "char_length(engine) BETWEEN 1 AND 64",
            name="ck_item_transcripts_engine_len",
        ),
        sa.CheckConstraint(
            "model IS NULL OR char_length(model) <= 200",
            name="ck_item_transcripts_model_len",
        ),
        sa.CheckConstraint(
            "engine_build IS NULL OR char_length(engine_build) <= 128",
            name="ck_item_transcripts_engine_build_len",
        ),
        sa.CheckConstraint(
            "char_length(language) BETWEEN 2 AND 16",
            name="ck_item_transcripts_language_len",
        ),
        sa.CheckConstraint(
            "audio_duration_s IS NULL OR audio_duration_s >= 0",
            name="ck_item_transcripts_duration_nonneg",
        ),
        sa.CheckConstraint(
            "transcribe_wall_ms IS NULL OR transcribe_wall_ms >= 0",
            name="ck_item_transcripts_wall_nonneg",
        ),
        sa.CheckConstraint(
            "word_count >= 0",
            name="ck_item_transcripts_word_count_nonneg",
        ),
        sa.CheckConstraint(
            "char_length(text) <= 1000000 AND char_count >= 0",
            name="ck_item_transcripts_text_and_char_count",
        ),
        sa.CheckConstraint(
            "segment_count >= 0",
            name="ck_item_transcripts_segment_count_nonneg",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(segments) = 'array' AND jsonb_array_length(segments) <= 20000",
            name="ck_item_transcripts_segments_bound",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(quality_flags) = 'array'",
            name="ck_item_transcripts_quality_flags_arr",
        ),
    )
    op.create_index(
        "uq_item_transcripts_current",
        "item_transcripts",
        ["item_id"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )
    op.create_index(
        "ix_item_transcripts_item_created",
        "item_transcripts",
        ["item_id", sa.text("created_at DESC")],
    )

    # 5. feedback_events constraint update for config_audio_policy_audit (FR-AUD-02)
    op.drop_constraint("ck_feedback_events_feedback_type", "feedback_events", type_="check")
    op.drop_constraint("ck_feedback_events_target_coupling", "feedback_events", type_="check")
    op.create_check_constraint(
        "ck_feedback_events_feedback_type",
        "feedback_events",
        "feedback_type IN ("
        "'thumbs_up', 'thumbs_down', 'clear_vote', "
        "'feed_instruction', 'split_cluster', 'config_fetch_pdfs_audit', "
        "'config_audio_policy_audit'"
        ")",
    )
    op.create_check_constraint(
        "ck_feedback_events_target_coupling",
        "feedback_events",
        "(target_type = 'item' AND feedback_type IN ('thumbs_up', 'thumbs_down', 'clear_vote'))"
        " OR (target_type = 'feed' AND feedback_type IN "
        "('feed_instruction', 'config_fetch_pdfs_audit', 'config_audio_policy_audit'))"
        " OR (target_type = 'cluster' AND feedback_type = 'split_cluster')",
    )

    # 6. stage_metrics & pipeline_runs audio telemetry columns (FR-AUD-11)
    op.add_column("stage_metrics", sa.Column("audio_bytes", sa.BigInteger(), nullable=True))
    op.add_column("stage_metrics", sa.Column("audio_duration_s", sa.Double(), nullable=True))
    op.add_column("stage_metrics", sa.Column("audio_realtime_factor", sa.Double(), nullable=True))
    op.create_check_constraint(
        "ck_stage_metrics_audio_bytes_nonneg",
        "stage_metrics",
        "audio_bytes IS NULL OR audio_bytes >= 0",
    )
    op.create_check_constraint(
        "ck_stage_metrics_audio_duration_nonneg",
        "stage_metrics",
        "audio_duration_s IS NULL OR audio_duration_s >= 0",
    )
    op.create_check_constraint(
        "ck_stage_metrics_audio_rtf_nonneg",
        "stage_metrics",
        "audio_realtime_factor IS NULL OR audio_realtime_factor >= 0",
    )
    op.drop_constraint("ck_stage_metrics_outcome", "stage_metrics", type_="check")
    op.create_check_constraint(
        "ck_stage_metrics_outcome",
        "stage_metrics",
        "outcome IS NULL OR outcome IN ("
        "'fetched', 'not_modified', 'degraded_url_only', 'borderline_deferred', "
        "'cache_hit', 'transcribed'"
        ")",
    )

    op.add_column(
        "pipeline_runs",
        sa.Column("audio_fetched", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "pipeline_runs",
        sa.Column("audio_transcribed", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "pipeline_runs",
        sa.Column(
            "total_audio_gpu_ms", sa.BigInteger(), nullable=False, server_default=sa.text("0")
        ),
    )

    # 7. app_settings: 19 synced Level-2 audio columns + 2 internal outage columns (FR-AUD-09)
    op.add_column(
        "app_settings",
        sa.Column("audio_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_retention_days", sa.Integer(), nullable=False, server_default=sa.text("14")
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column("audio_cache_max_gb", sa.Integer(), nullable=False, server_default=sa.text("20")),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_free_space_floor_gb", sa.Integer(), nullable=False, server_default=sa.text("5")
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column("audio_max_file_mb", sa.Integer(), nullable=False, server_default=sa.text("300")),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_max_duration_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("240"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_download_stall_seconds",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("30"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_download_wall_seconds",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("600"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_transcribe_wall_seconds",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("900"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_vad_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_default_language", sa.Text(), nullable=False, server_default=sa.text("'en'")
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_analytics_prefixes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text(f"'{_DEFAULT_ANALYTICS_PREFIXES_JSON}'::jsonb"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_prefer_publisher_transcript",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_publisher_transcript_min_words",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("200"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_transcript_window_pad_seconds",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("10"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_transcript_window_max_words",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("900"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_transcript_max_segments",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("5000"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "audio_transcript_max_chars",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("400000"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "digest_transcript_tiers",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column("transcriber_unavailable_since", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "app_settings",
        sa.Column("transcriber_last_error", sa.Text(), nullable=True),
    )

    op.create_check_constraint(
        "ck_app_settings_audio_retention_days",
        "app_settings",
        "audio_retention_days BETWEEN 0 AND 3650",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_cache_max_gb",
        "app_settings",
        "audio_cache_max_gb BETWEEN 1 AND 1000",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_free_space_floor_gb",
        "app_settings",
        "audio_free_space_floor_gb BETWEEN 1 AND 500",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_max_file_mb",
        "app_settings",
        "audio_max_file_mb BETWEEN 10 AND 2048",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_max_duration_minutes",
        "app_settings",
        "audio_max_duration_minutes BETWEEN 5 AND 720",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_download_stall_seconds",
        "app_settings",
        "audio_download_stall_seconds BETWEEN 5 AND 120",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_download_wall_seconds",
        "app_settings",
        "audio_download_wall_seconds BETWEEN 60 AND 1800",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_transcribe_wall_seconds",
        "app_settings",
        "audio_transcribe_wall_seconds BETWEEN 60 AND 3600",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_default_language_len",
        "app_settings",
        "char_length(audio_default_language) BETWEEN 2 AND 16",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_analytics_prefixes_arr",
        "app_settings",
        "jsonb_typeof(audio_analytics_prefixes) = 'array' "
        "AND jsonb_array_length(audio_analytics_prefixes) <= 64",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_pub_min_words",
        "app_settings",
        "audio_publisher_transcript_min_words BETWEEN 50 AND 5000",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_window_pad_seconds",
        "app_settings",
        "audio_transcript_window_pad_seconds BETWEEN 0 AND 60",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_window_max_words",
        "app_settings",
        "audio_transcript_window_max_words BETWEEN 100 AND 4000",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_max_segments",
        "app_settings",
        "audio_transcript_max_segments BETWEEN 500 AND 20000",
    )
    op.create_check_constraint(
        "ck_app_settings_audio_max_chars",
        "app_settings",
        "audio_transcript_max_chars BETWEEN 50000 AND 1000000",
    )

    # 8. Emit commit-ordered app_settings upsert in sync_changes for upgraded clients (D5)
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
    # 1. Revert app_settings additions
    for cname in (
        "ck_app_settings_audio_max_chars",
        "ck_app_settings_audio_max_segments",
        "ck_app_settings_audio_window_max_words",
        "ck_app_settings_audio_window_pad_seconds",
        "ck_app_settings_audio_pub_min_words",
        "ck_app_settings_audio_analytics_prefixes_arr",
        "ck_app_settings_audio_default_language_len",
        "ck_app_settings_audio_transcribe_wall_seconds",
        "ck_app_settings_audio_download_wall_seconds",
        "ck_app_settings_audio_download_stall_seconds",
        "ck_app_settings_audio_max_duration_minutes",
        "ck_app_settings_audio_max_file_mb",
        "ck_app_settings_audio_free_space_floor_gb",
        "ck_app_settings_audio_cache_max_gb",
        "ck_app_settings_audio_retention_days",
    ):
        op.drop_constraint(cname, "app_settings", type_="check")
    for col in (
        "transcriber_last_error",
        "transcriber_unavailable_since",
        "digest_transcript_tiers",
        "audio_transcript_max_chars",
        "audio_transcript_max_segments",
        "audio_transcript_window_max_words",
        "audio_transcript_window_pad_seconds",
        "audio_publisher_transcript_min_words",
        "audio_prefer_publisher_transcript",
        "audio_analytics_prefixes",
        "audio_default_language",
        "audio_vad_enabled",
        "audio_transcribe_wall_seconds",
        "audio_download_wall_seconds",
        "audio_download_stall_seconds",
        "audio_max_duration_minutes",
        "audio_max_file_mb",
        "audio_free_space_floor_gb",
        "audio_cache_max_gb",
        "audio_retention_days",
        "audio_enabled",
    ):
        op.drop_column("app_settings", col)

    # 2. Revert pipeline_runs & stage_metrics telemetry columns
    op.drop_column("pipeline_runs", "total_audio_gpu_ms")
    op.drop_column("pipeline_runs", "audio_transcribed")
    op.drop_column("pipeline_runs", "audio_fetched")

    op.execute(
        sa.text(
            "UPDATE stage_metrics SET outcome = NULL WHERE outcome IN ('cache_hit', 'transcribed')"
        )
    )
    op.drop_constraint("ck_stage_metrics_outcome", "stage_metrics", type_="check")
    op.create_check_constraint(
        "ck_stage_metrics_outcome",
        "stage_metrics",
        "outcome IS NULL OR outcome IN "
        "('fetched', 'not_modified', 'degraded_url_only', 'borderline_deferred')",
    )
    op.drop_constraint("ck_stage_metrics_audio_rtf_nonneg", "stage_metrics", type_="check")
    op.drop_constraint("ck_stage_metrics_audio_duration_nonneg", "stage_metrics", type_="check")
    op.drop_constraint("ck_stage_metrics_audio_bytes_nonneg", "stage_metrics", type_="check")
    op.drop_column("stage_metrics", "audio_realtime_factor")
    op.drop_column("stage_metrics", "audio_duration_s")
    op.drop_column("stage_metrics", "audio_bytes")

    # 3. Revert feedback_events constraints
    op.execute(
        sa.text("DELETE FROM feedback_events WHERE feedback_type = 'config_audio_policy_audit'")
    )
    op.drop_constraint("ck_feedback_events_target_coupling", "feedback_events", type_="check")
    op.drop_constraint("ck_feedback_events_feedback_type", "feedback_events", type_="check")
    op.create_check_constraint(
        "ck_feedback_events_feedback_type",
        "feedback_events",
        "feedback_type IN ("
        "'thumbs_up', 'thumbs_down', 'clear_vote', "
        "'feed_instruction', 'split_cluster', 'config_fetch_pdfs_audit'"
        ")",
    )
    op.create_check_constraint(
        "ck_feedback_events_target_coupling",
        "feedback_events",
        "(target_type = 'item' AND feedback_type IN ('thumbs_up', 'thumbs_down', 'clear_vote'))"
        " OR (target_type = 'feed' AND feedback_type IN "
        "('feed_instruction', 'config_fetch_pdfs_audit'))"
        " OR (target_type = 'cluster' AND feedback_type = 'split_cluster')",
    )

    # 4. Drop item_transcripts & audio_assets
    op.drop_index("ix_item_transcripts_item_created", table_name="item_transcripts")
    op.drop_index("uq_item_transcripts_current", table_name="item_transcripts")
    op.drop_table("item_transcripts")

    op.drop_index("ix_audio_assets_present_lru", table_name="audio_assets")
    op.drop_table("audio_assets")

    # 5. Revert items additions
    op.drop_constraint("ck_items_transcript_error_len", "items", type_="check")
    op.drop_constraint("ck_items_transcript_status", "items", type_="check")
    op.drop_column("items", "transcript_error")
    op.drop_column("items", "transcript_status")

    # 6. Revert feeds.audio_policy
    op.drop_constraint("ck_feeds_audio_policy", "feeds", type_="check")
    op.drop_column("feeds", "audio_policy")
