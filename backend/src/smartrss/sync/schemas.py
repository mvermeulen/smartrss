"""Pydantic v2 sync wire protocol schemas (bootstrap, pull, push, slim snapshots; §6)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_PUSH_MUTATIONS = 500
MAX_BULK_ITEM_IDS_PER_MUTATION = 1000
MAX_TOTAL_EXPLICIT_ITEM_IDS_PER_PUSH = 5000
MAX_PUSH_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB (P-09)


def _ensure_aware(dt: datetime, field_name: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return dt


class SyncCategoryDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    sort_order: int
    updated_at: datetime


class ActiveFeedInstructionDTO(BaseModel):
    """Active per-feed natural-language instruction note synced to clients (1g §4.2)."""

    id: uuid.UUID
    reason_text: str
    created_at: datetime


class UserFeedbackDTO(BaseModel):
    """Current winning explicit user vote on an item (1g §4.2, GD-13).

    Note: `created_at` carries the effective vote timestamp (clamped client_timestamp
    or monotonic online timestamp), NOT server insert time — retained as `created_at`
    for 1c wire/normalizer compatibility.
    """

    feedback_type: Literal["thumbs_up", "thumbs_down"]
    reason_text: str | None = None
    created_at: datetime


class AudioPolicyDTO(BaseModel):
    """Per-feed audio transcription policy (1i, FR-AUD-02)."""

    mode: Literal["off", "on_demand"] = "on_demand"
    language: str | None = None
    keep_audio_days: int | None = None


class ItemTranscriptSummaryDTO(BaseModel):
    """Compact synced transcript metadata (zero full text/segments, FR-AUD-08, DP-8)."""

    has_transcript: bool = False
    source: Literal["publisher", "local"] | None = None
    word_count: int | None = None
    language: str | None = None
    status: Literal["none", "queued", "downloading", "transcribing", "ready", "failed"] = "none"
    error_summary: str | None = None


class SyncFeedDTO(BaseModel):
    """Canonical synced feed DTO (omits online-only last_fetched_at/last_success_at; P-06)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    category_id: uuid.UUID | None
    feed_url: str
    site_url: str | None
    title: str
    status: str
    health_state: str
    poll_interval_minutes: int
    consecutive_errors: int
    last_error: str | None
    expiration_days_override: int | None
    fetch_full_text: bool
    content_kind: Literal["article", "digest", "podcast"] = "article"
    suggested_content_kind: Literal["digest", "podcast"] | None = None
    content_kind_suggestion_dismissed: bool = False
    research_policy: dict[str, Any]
    audio_policy: AudioPolicyDTO = Field(default_factory=AudioPolicyDTO)
    curation_instructions: str
    active_feed_instructions: list[ActiveFeedInstructionDTO] = Field(default_factory=list)
    config_version: int
    field_updated_at: dict[str, str]
    updated_at: datetime


class ResearchSourceDTO(BaseModel):
    """Slim synced primary-source metadata DTO (omits extracted_excerpt; ADR 0005, 1f §8.2)."""

    id: uuid.UUID
    source_url: str
    source_type: Literal["pdf", "arxiv", "html", "repo", "other"]
    title: str | None = None
    trigger_reason: Literal["feed_policy", "heuristic", "user_request"]
    fetch_status: Literal["pending", "ok", "skipped_guardrail", "failed"]
    page_count: int | None = None
    content_bytes: int | None = None
    truncated: bool = False
    error_message: str | None = None


class DigestEntryLinkDTO(BaseModel):
    """Sanitized source link attached to a digest/podcast entry (1h §4.6)."""

    url: str
    canonical_url: str
    domain: str
    anchor: str


class DigestCoverageMatchDTO(BaseModel):
    """Hydrated 'Also in your feeds' match on a digest entry (1h §4.6, HD-07)."""

    item_id: uuid.UUID
    feed_id: uuid.UUID
    feed_title: str
    item_title: str
    match_type: Literal["exact_url", "embedding"]
    similarity: float | None = None


class DigestEntryDTO(BaseModel):
    """Single structured story/segment inside a digest or podcast show-notes item (1h §4.6)."""

    entry_id: str
    ordinal: int
    section: str | None = None
    headline: str
    source_excerpt: str = ""
    gist: str | None = None
    relevance_tier: int | None = None
    relevance_rationale: str | None = None
    links: list[DigestEntryLinkDTO] = Field(default_factory=list)
    timestamp: str | None = None
    timestamp_seconds: int | None = None
    sponsored: bool = False
    text_source: str = "feed_html"
    gist_source: str | None = None
    research_context: str | None = None
    research_sources: list[ResearchSourceDTO] = Field(default_factory=list)
    also_in_feeds: list[DigestCoverageMatchDTO] = Field(default_factory=list)


class ItemEnrichmentDTO(BaseModel):
    """Current enrichment projection embedded on SyncItemDTO / SearchItemDTO (1d §7.1, W-15)."""

    status: str
    inherited_from_item_id: uuid.UUID | None = None
    tldr: str | None = None
    takeaways: list[str] = Field(default_factory=list)
    depth_type: str | None = None
    relevance_tier: int | None = None
    relevance_rationale: str | None = None
    research_context: str | None = None
    digest_entries: list[DigestEntryDTO] | None = None
    digest_teaser_kind: Literal["paid_paywall", "feed_teaser"] | None = None
    model_name: str | None = None
    error_summary: str | None = None
    calibration_examples_count: int = 0
    created_at: datetime


class SyncClusterDTO(BaseModel):
    """Synced multi-item story cluster DTO (Q-5: item_count >= 2 & deleted_at IS NULL)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    representative_item_id: uuid.UUID | None
    title: str
    max_relevance_tier: int | None
    item_count: int
    last_seen_at: datetime


class SyncInterestProfileDTO(BaseModel):
    """Active global Interest Profile synced to clients for detached read-only viewing."""

    model_config = ConfigDict(from_attributes=True)

    version: int
    profile_markdown: str


class SyncItemDTO(BaseModel):
    """Metadata-only forward-compatible item aggregate (1b-D02, 1b-D06, 1d §7.1)."""

    id: uuid.UUID
    feed_id: uuid.UUID
    cluster_id: uuid.UUID | None = None
    raw_url: str
    canonical_url: str
    title: str
    author: str | None
    published_at: datetime | None
    fetched_at: datetime
    raw_summary: str | None
    summary_truncated: bool = False
    lead_excerpt: str | None = None
    extraction_status: str
    enclosure_url: str | None = None
    enclosure_type: str | None = None
    state: str
    is_starred: bool
    read_at: datetime | None
    starred_at: datetime | None
    expired_at: datetime | None
    unexpired_at: datetime | None
    read_state_updated_at: datetime
    starred_updated_at: datetime
    ingest_sync_seq: int
    enrichment: ItemEnrichmentDTO | None = None
    tags: list[str] = Field(default_factory=list)
    research_sources: list[ResearchSourceDTO] = Field(default_factory=list)
    transcript: ItemTranscriptSummaryDTO | None = None
    user_feedback: UserFeedbackDTO | None = None
    updated_at: datetime


class SyncAppSettingsDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    default_expiration_days: int
    backfill_cap: int
    default_poll_interval_minutes: int
    llm_paused: bool = False
    llm_quiet_hours_enabled: bool = False
    llm_quiet_hours_start: int = 9
    llm_quiet_hours_end: int = 17
    enrichment_schedule_mode: str = "continuous"
    enrichment_cron_expression: str = "0 */2 * * *"
    enrichment_window_minutes: int = 60
    enrichment_timezone: str = "UTC"
    clustering_enabled: bool = True
    cluster_window_hours: int = 72
    cluster_max_span_hours: int = 168
    cluster_borderline_llm_enabled: bool = True
    cluster_model_thresholds: dict[str, dict[str, float]] = Field(default_factory=dict)
    research_enabled: bool = True
    research_auto_heuristic_enabled: bool = False
    research_max_sources_per_item: int = 2
    research_max_pdf_mb: int = 20
    research_max_html_mb: int = 5
    research_max_pdf_pages: int = 50
    research_max_hops_cap: int = 1
    research_timeout_seconds: int = 30
    calibration_enabled: bool = True
    calibration_max_examples: int = 6
    digest_highlight_tier: int = Field(default=4, ge=1, le=5)
    digest_coverage_model_thresholds: dict[str, float] = Field(default_factory=dict)
    audio_enabled: bool = True
    audio_retention_days: int = 14
    audio_cache_max_gb: int = 20
    audio_free_space_floor_gb: int = 5
    audio_max_file_mb: int = 300
    audio_max_duration_minutes: int = 240
    audio_download_stall_seconds: int = 30
    audio_download_wall_seconds: int = 600
    audio_transcribe_wall_seconds: int = 900
    audio_vad_enabled: bool = True
    audio_default_language: str = "en"
    audio_analytics_prefixes: list[str] = Field(default_factory=list)
    audio_prefer_publisher_transcript: bool = True
    audio_publisher_transcript_min_words: int = 200
    audio_transcript_window_pad_seconds: int = 10
    audio_transcript_window_max_words: int = 900
    audio_transcript_max_segments: int = 5000
    audio_transcript_max_chars: int = 400000
    digest_transcript_tiers: bool = False
    llm_chat_model: str | None = None
    llm_num_ctx: int | None = None
    updated_at: datetime


class SyncBootstrapResponse(BaseModel):
    instance_epoch: uuid.UUID
    server_now: datetime
    watermark: int | None
    categories: list[SyncCategoryDTO] | None
    feeds: list[SyncFeedDTO] | None
    clusters: list[SyncClusterDTO] | None
    interest_profile: SyncInterestProfileDTO | None
    app_settings: SyncAppSettingsDTO | None
    items: list[SyncItemDTO]
    next_cursor: uuid.UUID | None
    has_more: bool


SyncChangeData = (
    SyncCategoryDTO
    | SyncFeedDTO
    | SyncClusterDTO
    | SyncItemDTO
    | SyncInterestProfileDTO
    | SyncAppSettingsDTO
    | None
)


class SyncPullChange(BaseModel):
    seq: int
    entity_type: str
    entity_id: uuid.UUID
    op: Literal["upsert", "delete"]
    changed_at: datetime
    data: SyncChangeData


class SyncPullResponse(BaseModel):
    resync_required: bool
    resync_reason: Literal["epoch_mismatch", "cursor_ahead", "cursor_pruned"] | None
    instance_epoch: uuid.UUID
    server_now: datetime
    watermark: int
    next_seq: int
    has_more: bool
    changes: list[SyncPullChange]


class _BaseMutation(BaseModel):
    client_mutation_id: uuid.UUID
    client_timestamp: datetime

    @field_validator("client_timestamp")
    @classmethod
    def _validate_client_timestamp(cls, value: datetime) -> datetime:
        return _ensure_aware(value, "client_timestamp")


class ItemSetStateMutation(_BaseMutation):
    type: Literal["item_set_state"]
    item_id: uuid.UUID
    state: Literal["read", "unread"]


class ItemSetStarredMutation(_BaseMutation):
    type: Literal["item_set_starred"]
    item_id: uuid.UUID
    is_starred: bool


class ItemMarkBulkReadMutation(_BaseMutation):
    type: Literal["item_mark_bulk_read"]
    scope: Literal["all", "feed", "category", "items"]
    up_to_sync_seq: int | None = Field(default=None, ge=0)
    epoch: uuid.UUID | None = None
    feed_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    older_than_ts: datetime | None = None
    item_ids: list[uuid.UUID] | None = None

    @field_validator("older_than_ts")
    @classmethod
    def _validate_older_than(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            return _ensure_aware(value, "older_than_ts")
        return None

    @model_validator(mode="after")
    def _validate_scope_fields(self) -> ItemMarkBulkReadMutation:
        if self.scope == "all":
            if self.up_to_sync_seq is None or self.epoch is None:
                raise ValueError("scope='all' requires up_to_sync_seq and epoch")
            if any(val is not None for val in (self.feed_id, self.category_id, self.item_ids)):
                raise ValueError("scope='all' forbids feed_id, category_id, and item_ids")
        elif self.scope == "feed":
            if self.feed_id is None or self.up_to_sync_seq is None or self.epoch is None:
                raise ValueError("scope='feed' requires feed_id, up_to_sync_seq, and epoch")
            if self.category_id is not None or self.item_ids is not None:
                raise ValueError("scope='feed' forbids category_id and item_ids")
        elif self.scope == "category":
            if self.category_id is None or self.up_to_sync_seq is None or self.epoch is None:
                raise ValueError("scope='category' requires category_id, up_to_sync_seq, and epoch")
            if self.feed_id is not None or self.item_ids is not None:
                raise ValueError("scope='category' forbids feed_id and item_ids")
        elif self.scope == "items":
            if (
                self.item_ids is None
                or len(self.item_ids) == 0
                or len(self.item_ids) > MAX_BULK_ITEM_IDS_PER_MUTATION
            ):
                raise ValueError(
                    f"scope='items' requires 1..{MAX_BULK_ITEM_IDS_PER_MUTATION} item_ids"
                )
            if self.feed_id is not None or self.category_id is not None:
                raise ValueError("scope='items' forbids feed_id and category_id")
        return self


class FeedSetFieldMutation(_BaseMutation):
    type: Literal["feed_set_field"]
    feed_id: uuid.UUID
    field: Literal[
        "status",
        "category_id",
        "expiration_days_override",
        "research_policy.enabled",
        "research_policy.fetch_pdfs",
        "content_kind",
        "content_kind_suggestion_dismissed",
        "audio_policy.mode",
        "audio_policy.language",
        "audio_policy.keep_audio_days",
    ]
    value: Any


class SplitClusterMutation(_BaseMutation):
    type: Literal["split_cluster"]
    item_id: uuid.UUID
    source_cluster_id: uuid.UUID


class ItemFeedbackMutation(_BaseMutation):
    type: Literal["item_feedback"]
    item_id: uuid.UUID
    feedback_type: Literal["thumbs_up", "thumbs_down", "clear_vote"]
    reason_text: str | None = Field(default=None, max_length=500)
    client_seq: int | None = Field(default=None, ge=0)

    @field_validator("reason_text", mode="before")
    @classmethod
    def _strip_reason_before(cls, value: Any) -> Any:
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("reason_text must not contain NUL bytes")
            return value.strip() or None
        return value

    @model_validator(mode="after")
    def _normalize_reason(self) -> ItemFeedbackMutation:
        if self.feedback_type == "clear_vote":
            self.reason_text = None
        return self


class FeedInstructionAddMutation(_BaseMutation):
    type: Literal["feed_instruction_add"]
    feed_id: uuid.UUID
    instruction_id: uuid.UUID
    reason_text: str = Field(min_length=1, max_length=500)

    @field_validator("reason_text", mode="before")
    @classmethod
    def _strip_reason_before(cls, value: Any) -> Any:
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("reason_text must not contain NUL bytes")
            cleaned = value.strip()
            if not cleaned:
                raise ValueError("reason_text must not be empty")
            return cleaned
        return value


class FeedInstructionArchiveMutation(_BaseMutation):
    type: Literal["feed_instruction_archive"]
    feed_id: uuid.UUID
    feedback_event_id: uuid.UUID


SyncMutationInput = Annotated[
    ItemSetStateMutation
    | ItemSetStarredMutation
    | ItemMarkBulkReadMutation
    | FeedSetFieldMutation
    | SplitClusterMutation
    | ItemFeedbackMutation
    | FeedInstructionAddMutation
    | FeedInstructionArchiveMutation,
    Field(discriminator="type"),
]


class SyncPushRequest(BaseModel):
    mutations: list[SyncMutationInput] = Field(max_length=MAX_PUSH_MUTATIONS)

    @model_validator(mode="after")
    def _validate_total_explicit_item_ids(self) -> SyncPushRequest:
        total_ids = sum(
            len(m.item_ids)
            for m in self.mutations
            if isinstance(m, ItemMarkBulkReadMutation)
            and m.scope == "items"
            and m.item_ids is not None
        )
        if total_ids > MAX_TOTAL_EXPLICIT_ITEM_IDS_PER_PUSH:
            raise ValueError(
                f"Total explicit item_ids per push must not exceed "
                f"{MAX_TOTAL_EXPLICIT_ITEM_IDS_PER_PUSH} (got {total_ids})"
            )
        return self


class SyncPushItemSnapshot(BaseModel):
    """Slim mutable-field snapshot returned on superseded/rejected item mutations (P-08)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    cluster_id: uuid.UUID | None = None
    state: str
    is_starred: bool
    read_at: datetime | None
    starred_at: datetime | None
    expired_at: datetime | None
    unexpired_at: datetime | None
    read_state_updated_at: datetime
    starred_updated_at: datetime
    user_feedback: UserFeedbackDTO | None = None
    updated_at: datetime


class SyncPushFeedSnapshot(BaseModel):
    """Slim mutable-field snapshot returned on superseded/rejected feed mutations (P-08)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: str
    category_id: uuid.UUID | None
    expiration_days_override: int | None
    content_kind: Literal["article", "digest", "podcast"] = "article"
    suggested_content_kind: Literal["digest", "podcast"] | None = None
    content_kind_suggestion_dismissed: bool = False
    research_policy: dict[str, Any]
    audio_policy: AudioPolicyDTO = Field(default_factory=AudioPolicyDTO)
    active_feed_instructions: list[ActiveFeedInstructionDTO] = Field(default_factory=list)
    config_version: int
    field_updated_at: dict[str, str]
    updated_at: datetime


class SyncPushResult(BaseModel):
    client_mutation_id: uuid.UUID
    outcome: Literal["applied", "superseded", "rejected"]
    reason: str | None = None
    affected_count: int | None = None
    current_entity_type: Literal["item", "feed"] | None = None
    current_entity: SyncPushItemSnapshot | SyncPushFeedSnapshot | None = None


class SyncPushResponse(BaseModel):
    """Push response deliberately omits watermark so pull cursor advances only from pull."""

    instance_epoch: uuid.UUID
    server_now: datetime
    results: list[SyncPushResult]
