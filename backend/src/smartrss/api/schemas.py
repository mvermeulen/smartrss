"""Pydantic v2 request and response schemas for Milestone 1a REST API."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from smartrss.db.models import DEFAULT_AUDIO_ANALYTICS_PREFIXES
from smartrss.domain.audio import validate_audio_language, validate_audio_mode
from smartrss.domain.clustering import validate_cluster_model_thresholds
from smartrss.domain.digest import ContentKind, validate_digest_coverage_thresholds
from smartrss.llm.prompts import (
    FEED_INSTRUCTIONS_BUDGET_TOKENS,
    estimate_tokens,
    format_feed_instructions_section,
)
from smartrss.llm.scheduling import validate_cron_expression, validate_timezone_name
from smartrss.sync.schemas import (
    ActiveFeedInstructionDTO,
    AudioPolicyDTO,
    ItemEnrichmentDTO,
    ItemTranscriptSummaryDTO,
    ResearchSourceDTO,
    SyncClusterDTO,
    SyncItemDTO,
    UserFeedbackDTO,
)


class HealthResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    status: Literal["ok", "degraded"]
    db: Literal["ok", "error"]
    schema_status: Literal["ok", "behind", "ahead", "error"] = Field(
        default="ok",
        alias="schema",
    )
    version: str


class PairExchangeRequest(BaseModel):
    code: str = Field(min_length=4, max_length=64)
    device_name: str | None = Field(default=None, min_length=1, max_length=120)
    platform: Literal["ubuntu", "android", "web"] | None = None


class PairExchangeResponse(BaseModel):
    device_id: uuid.UUID
    device_name: str
    platform: Literal["ubuntu", "android", "web"]
    bearer_token: str


class CreatePairingCodeRequest(BaseModel):
    device_name: str = Field(min_length=1, max_length=120)
    platform: Literal["ubuntu", "android", "web"] = "ubuntu"


class CreatePairingCodeResponse(BaseModel):
    code: str
    expires_at: datetime


class DeviceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    platform: str
    created_at: datetime
    last_seen_at: datetime | None
    revoked_at: datetime | None


class CategoryCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    sort_order: int = 0


class CategoryUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    sort_order: int | None = None


class CategoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    sort_order: int
    created_at: datetime
    updated_at: datetime


class ResearchPolicySchema(BaseModel):
    enabled: bool = False
    fetch_pdfs: bool = False
    guidance: str = Field(default="", max_length=1000)
    max_hops: int = Field(default=1, ge=0, le=2)


class AudioPolicyRequest(BaseModel):
    mode: str = "on_demand"
    language: str | None = None
    keep_audio_days: int | None = None

    @field_validator("mode")
    @classmethod
    def _check_mode(cls, value: str) -> str:
        return validate_audio_mode(value)

    @field_validator("language")
    @classmethod
    def _check_language(cls, value: str | None) -> str | None:
        return None if value is None else validate_audio_language(value)


class FeedDiscoverRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


class DiscoveredFeedCandidateDTO(BaseModel):
    feed_url: str
    title: str | None = None
    feed_type: str
    source: str
    platform: str | None = None
    suggested_content_kind: Literal["digest", "podcast"] | None = None


class FeedDiscoverResponse(BaseModel):
    input_url: str
    candidates: list[DiscoveredFeedCandidateDTO] = Field(default_factory=list)


class FeedCreateRequest(BaseModel):
    feed_url: str = Field(min_length=1, max_length=2048)
    title: str | None = Field(default=None, max_length=300)
    category_id: uuid.UUID | None = None
    poll_interval_minutes: int | None = Field(default=None, ge=5, le=10080)
    expiration_days_override: int | None = Field(default=None, ge=0, le=3650)
    fetch_full_text: bool = True
    content_kind: ContentKind = "article"
    discover: bool = False
    research_policy: ResearchPolicySchema | None = None
    audio_policy: AudioPolicyRequest | None = None
    curation_instructions: str = Field(default="", max_length=4000)


class FeedUpdateRequest(BaseModel):
    feed_url: str | None = Field(default=None, min_length=1, max_length=2048)
    title: str | None = Field(default=None, min_length=1, max_length=300)
    status: Literal["active", "paused", "muted", "unsubscribed"] | None = None
    category_id: uuid.UUID | None = None
    poll_interval_minutes: int | None = Field(default=None, ge=5, le=10080)
    expiration_days_override: int | None = Field(default=None, ge=0, le=3650)
    fetch_full_text: bool | None = None
    content_kind: ContentKind | None = None
    content_kind_suggestion_dismissed: bool | None = None
    research_policy: ResearchPolicySchema | None = None
    audio_policy: AudioPolicyRequest | None = None
    curation_instructions: str | None = Field(default=None, max_length=4000)
    expected_config_version: int | None = None


class FeedResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    category_id: uuid.UUID | None
    feed_url: str
    site_url: str | None
    title: str
    status: str
    health_state: str
    poll_interval_minutes: int
    last_fetched_at: datetime | None
    last_success_at: datetime | None
    next_fetch_at: datetime | None
    consecutive_errors: int
    last_error: str | None
    initial_backfill_done: bool
    expiration_days_override: int | None
    fetch_full_text: bool
    content_kind: ContentKind = "article"
    suggested_content_kind: Literal["digest", "podcast"] | None = None
    content_kind_suggestion_dismissed: bool = False
    research_policy: dict[str, Any]
    audio_policy: AudioPolicyDTO = Field(default_factory=AudioPolicyDTO)
    curation_instructions: str
    active_feed_instructions: list[ActiveFeedInstructionDTO] = Field(default_factory=list)
    field_updated_at: dict[str, str]
    config_version: int
    created_at: datetime
    updated_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def curation_instructions_estimated_tokens(self) -> int:
        return estimate_tokens(self.curation_instructions)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_instructions_estimated_tokens(self) -> int:
        merged = format_feed_instructions_section(
            self.curation_instructions,
            [n.reason_text for n in self.active_feed_instructions],
        )
        return estimate_tokens(merged)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def curation_instructions_budget_tokens(self) -> int:
        return FEED_INSTRUCTIONS_BUDGET_TOKENS


class FeedPollTriggerResponse(BaseModel):
    feed_id: uuid.UUID
    job_id: int | None
    queued: bool


class OpmlImportRequest(BaseModel):
    opml_xml: str = Field(min_length=1)
    default_category_id: uuid.UUID | None = None


class OpmlImportResponse(BaseModel):
    imported: int
    reactivated: int
    skipped_duplicates: int
    rejected_invalid: int


class ItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    feed_id: uuid.UUID
    guid: str
    raw_url: str
    canonical_url: str
    title: str
    author: str | None
    published_at: datetime | None
    fetched_at: datetime
    raw_summary: str | None
    extracted_text: str | None
    extraction_status: str
    enclosure_url: str | None = None
    enclosure_type: str | None = None
    transcript_status: str = "none"
    transcript_error: str | None = None
    entry_hash: str | None
    content_hash: str | None
    state: str
    is_starred: bool
    read_at: datetime | None
    starred_at: datetime | None
    expired_at: datetime | None
    read_state_updated_at: datetime
    starred_updated_at: datetime
    unexpired_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ItemListResponse(BaseModel):
    items: list[ItemResponse]
    total: int
    limit: int
    offset: int


class PipelineRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    trigger: str
    stages: list[str]
    status: str
    started_at: datetime
    finished_at: datetime | None
    duration_ms: int | None
    feeds_polled: int = 0
    feeds_not_modified: int = 0
    items_polled: int
    items_extracted: int
    items_clustered: int
    items_researched: int
    items_enriched: int
    audio_fetched: int = 0
    audio_transcribed: int = 0
    jobs_failed: int
    total_llm_ms: int
    total_audio_gpu_ms: int = 0
    notes: str | None


class DeadLetterJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_type: str
    dedupe_key: str
    payload: dict[str, Any]
    feed_id: uuid.UUID | None
    item_id: uuid.UUID | None
    run_id: uuid.UUID | None
    priority: int
    status: str
    attempts: int
    max_attempts: int
    last_error: str | None
    finished_at: datetime | None
    created_at: datetime


class DeadLetterListResponse(BaseModel):
    jobs: list[DeadLetterJobResponse]
    total: int
    limit: int
    offset: int


class EffectiveLLMConfigEntryDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    value: Any
    default: Any
    min: int | float | None = None
    max: int | float | None = None
    ceiling: int | None = None
    ceiling_env: str | None = None
    level: Literal[1, 2]
    source: Literal[
        "default",
        "env",
        "env_ceiling",
        "app_setting",
        "model_limit",
        "server_limit",
    ]


class LLMHealthResponse(BaseModel):
    configured: bool
    runtime: Literal["ollama", "llamacpp"]
    model_name: str
    status: Literal["ok", "unconfigured", "model_missing", "unreachable"]
    available_models_count: int
    server_n_ctx: int | None = None
    effective_num_ctx: int = 8192
    chat_model_source: Literal[
        "default",
        "env",
        "env_ceiling",
        "app_setting",
        "model_limit",
        "server_limit",
    ] = "default"
    num_ctx_source: Literal[
        "default",
        "env",
        "env_ceiling",
        "app_setting",
        "model_limit",
        "server_limit",
    ] = "default"
    gpu_budget_gib: float | None = None
    gpu_budget_source: Literal["env", "detected", "unconfigured"] = "unconfigured"
    fit_status: Literal["fits", "tight", "does_not_fit", "unknown"] = "unknown"
    estimated_memory_gib: float | None = None
    effective_llm_config: list[EffectiveLLMConfigEntryDTO] = Field(default_factory=list)
    unavailable_since: datetime | None = None
    breaker_open: bool = False
    checked_at: datetime
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)


class LLMUnloadResponse(BaseModel):
    attempted: bool
    unloaded_models: list[str] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)


class EmbeddingHealthResponse(BaseModel):
    configured: bool
    enabled: bool
    runtime: Literal["ollama", "llamacpp"]
    model_name: str
    status: Literal["ok", "disabled", "unconfigured", "model_missing", "unreachable"]
    dimensions: int | None = None
    semantic_pending_count: int = 0
    unavailable_since: datetime | None = None
    breaker_open: bool = False
    checked_at: datetime
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)


class EffectiveAudioConfigEntryDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    value: Any
    default: Any
    min: int | None = None
    max: int | None = None
    ceiling: int | None = None
    ceiling_env: str | None = None
    level: Literal[1, 2, 3]
    source: Literal["default", "env", "env_ceiling", "app_setting", "feed"]


class AudioCacheHealthDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    path: str
    used_bytes: int
    cap_bytes: int
    file_count: int
    starred_bytes: int
    starred_count: int
    free_bytes: int
    floor_bytes: int
    below_floor: bool
    starred_exceeds_cap: bool = False


class AudioBacklogHealthDTO(BaseModel):
    fetch_queued: int = 0
    fetch_running: int = 0
    transcribe_queued: int = 0
    transcribe_running: int = 0


class AudioHealthResponse(BaseModel):
    enabled: bool
    configured: bool
    runtime: str
    engine: str
    model: str
    engine_build: str | None = None
    vad_enabled: bool
    vad_available: bool
    status: Literal["ok", "loading", "unconfigured", "disabled", "unreachable"]
    breaker_open: bool = False
    unavailable_since: datetime | None = None
    checked_at: datetime
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)
    cache: AudioCacheHealthDTO
    backlog: AudioBacklogHealthDTO
    effective_config: list[EffectiveAudioConfigEntryDTO] = Field(default_factory=list)


class SystemHealthResponse(BaseModel):
    db: Literal["ok", "error"]
    instance_epoch: uuid.UUID
    current_seq: int
    queue_counts: dict[str, dict[str, int]]
    dead_letter_count: int
    recent_runs: list[PipelineRunResponse]
    llm: LLMHealthResponse
    embedding: EmbeddingHealthResponse
    audio: AudioHealthResponse


class ClusterMemberDTO(SyncItemDTO):
    """Hydrated cluster member DTO with server-side merge provenance (1e §7.2, J-14)."""

    cluster_match_reason: str | None = None
    cluster_match_similarity: float | None = None
    cluster_matched_at: datetime | None = None


class ClusterDetailResponse(BaseModel):
    cluster: SyncClusterDTO
    items: list[ClusterMemberDTO]


class AppSettingsResponse(BaseModel):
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
    audio_analytics_prefixes: list[str] = Field(
        default_factory=lambda: list(DEFAULT_AUDIO_ANALYTICS_PREFIXES)
    )
    audio_prefer_publisher_transcript: bool = True
    audio_publisher_transcript_min_words: int = 200
    audio_transcript_window_pad_seconds: int = 10
    audio_transcript_window_max_words: int = 900
    audio_transcript_max_segments: int = 5000
    audio_transcript_max_chars: int = 400000
    digest_transcript_tiers: bool = False
    llm_chat_model: str | None = None
    llm_num_ctx: int | None = None
    effective_audio_config: list[EffectiveAudioConfigEntryDTO] = Field(default_factory=list)
    updated_at: datetime
    llm_unload: LLMUnloadResponse | None = None


class AppSettingsUpdateRequest(BaseModel):
    default_expiration_days: int | None = Field(default=None, ge=0, le=3650)
    backfill_cap: int | None = Field(default=None, ge=0, le=500)
    default_poll_interval_minutes: int | None = Field(default=None, ge=5, le=10080)
    llm_paused: bool | None = None
    llm_quiet_hours_enabled: bool | None = None
    llm_quiet_hours_start: int | None = Field(default=None, ge=0, le=23)
    llm_quiet_hours_end: int | None = Field(default=None, ge=0, le=23)
    enrichment_schedule_mode: Literal["continuous", "cron_window"] | None = None
    enrichment_cron_expression: str | None = Field(default=None, min_length=5, max_length=120)
    enrichment_window_minutes: int | None = Field(default=None, ge=5, le=1440)
    enrichment_timezone: str | None = Field(default=None, min_length=1, max_length=100)
    clustering_enabled: bool | None = None
    cluster_window_hours: int | None = Field(default=None, ge=1, le=720)
    cluster_max_span_hours: int | None = Field(default=None, ge=1, le=2160)
    cluster_borderline_llm_enabled: bool | None = None
    cluster_model_thresholds: dict[str, Any] | None = None
    research_enabled: bool | None = None
    research_auto_heuristic_enabled: bool | None = None
    research_max_sources_per_item: int | None = Field(default=None, ge=1, le=5)
    research_max_pdf_mb: int | None = Field(default=None, ge=1, le=50)
    research_max_html_mb: int | None = Field(default=None, ge=1, le=20)
    research_max_pdf_pages: int | None = Field(default=None, ge=5, le=200)
    research_max_hops_cap: int | None = Field(default=None, ge=1, le=2)
    research_timeout_seconds: int | None = Field(default=None, ge=5, le=120)
    calibration_enabled: bool | None = None
    calibration_max_examples: int | None = Field(default=None, ge=0, le=12)
    digest_highlight_tier: int | None = Field(default=None, ge=1, le=5)
    digest_coverage_model_thresholds: dict[str, Any] | None = None
    audio_enabled: bool | None = None
    audio_retention_days: int | None = None
    audio_cache_max_gb: int | None = None
    audio_free_space_floor_gb: int | None = None
    audio_max_file_mb: int | None = None
    audio_max_duration_minutes: int | None = None
    audio_download_stall_seconds: int | None = None
    audio_download_wall_seconds: int | None = None
    audio_transcribe_wall_seconds: int | None = None
    audio_vad_enabled: bool | None = None
    audio_default_language: str | None = None
    audio_analytics_prefixes: list[str] | None = None
    audio_prefer_publisher_transcript: bool | None = None
    audio_publisher_transcript_min_words: int | None = None
    audio_transcript_window_pad_seconds: int | None = None
    audio_transcript_window_max_words: int | None = None
    audio_transcript_max_segments: int | None = None
    audio_transcript_max_chars: int | None = None
    digest_transcript_tiers: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_llm_model_settings(cls, data: Any) -> Any:
        if isinstance(data, dict):
            forbidden = [k for k in ("llm_chat_model", "llm_num_ctx") if k in data]
            if forbidden:
                raise ValueError(
                    f"Fields {', '.join(forbidden)} cannot be updated via PATCH /api/v1/settings; "
                    "use PATCH /api/v1/llm/config instead"
                )
        return data

    @field_validator("enrichment_cron_expression")
    @classmethod
    def _check_cron(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_cron_expression(value)

    @field_validator("enrichment_timezone")
    @classmethod
    def _check_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_timezone_name(value)

    @field_validator("cluster_model_thresholds")
    @classmethod
    def _check_cluster_thresholds(
        cls, value: dict[str, Any] | None
    ) -> dict[str, dict[str, float]] | None:
        if value is None:
            return None
        return validate_cluster_model_thresholds(value)

    @field_validator("digest_coverage_model_thresholds")
    @classmethod
    def _check_digest_coverage_thresholds(
        cls, value: dict[str, Any] | None
    ) -> dict[str, float] | None:
        if value is None:
            return None
        return validate_digest_coverage_thresholds(value)

    @model_validator(mode="after")
    def _reject_explicit_nulls(self) -> AppSettingsUpdateRequest:
        for field_name in self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        return self


class InterestProfileResponse(BaseModel):
    version: int
    profile_markdown: str
    estimated_tokens: int
    budget_tokens: int
    created_at: datetime


class InterestProfileUpdateRequest(BaseModel):
    expected_version: int = Field(ge=1)
    profile_markdown: str = Field(max_length=32768)


class PromptVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    version: int
    origin: str
    default_revision: str | None
    template_text: str
    model_override: str | None
    is_active: bool
    notes: str
    created_at: datetime


class PromptConfigResponse(BaseModel):
    id: uuid.UUID
    name: str
    version: int
    origin: str
    default_revision: str | None
    template_text: str
    model_override: str | None
    notes: str
    created_at: datetime
    estimated_tokens: int
    budget_tokens: int
    has_newer_default: bool
    latest_default_version: int | None
    latest_default_template_text: str | None


class PromptConfigUpdateRequest(BaseModel):
    expected_version: int = Field(ge=1)
    template_text: str = Field(min_length=1, max_length=32768)
    model_override: str | None = Field(default=None, max_length=200)
    notes: str = Field(default="", max_length=500)


class PromptConfigUpdateResponse(PromptConfigResponse):
    warnings: list[str] = Field(default_factory=list)


class ReEnrichItemResponse(BaseModel):
    item_id: uuid.UUID
    queued: bool
    job_id: int | None = None
    after_running_job: int | None = None


class TriggerResearchRequest(BaseModel):
    force_refetch: bool = True
    include_pdfs: bool = True  # TR-04 Option B: explicit Dig Deeper defaults to PDFs for this item


class TriggerResearchResponse(BaseModel):
    item_id: uuid.UUID
    job_id: int | None
    status: Literal["queued", "rerun_marked"]
    force_refetch: bool


class TriggerEntryResearchResponse(BaseModel):
    item_id: uuid.UUID
    entry_id: str
    job_id: int | None
    status: Literal["queued", "rerun_marked"]
    force_refetch: bool
    transcription_triggered: bool = False
    publisher_transcript_used: bool = False


class TriggerTranscribeRequest(BaseModel):
    force: bool = False
    ignore_publisher: bool | None = None


class TriggerTranscribeResponse(BaseModel):
    item_id: uuid.UUID
    status: Literal["queued", "transcribing", "ready_publisher"]
    job_id: int | None = None
    source: Literal["publisher", "local"] | None = None


class TranscriptSegmentDTO(BaseModel):
    start_ms: int
    end_ms: int
    text: str
    speaker: str | None = None


class ItemTranscriptResponse(BaseModel):
    id: uuid.UUID
    item_id: uuid.UUID
    source: Literal["publisher", "local"]
    engine: str
    model: str | None = None
    engine_build: str | None = None
    vad_enabled: bool | None = None
    language: str
    audio_duration_s: float | None = None
    transcribe_wall_ms: int | None = None
    word_count: int
    quality_flags: list[str] = Field(default_factory=list)
    created_at: datetime
    segments: list[TranscriptSegmentDTO] = Field(default_factory=list)


class ReprocessDigestFeedRequest(BaseModel):
    limit: int = Field(default=10, ge=1, le=50)


class ReprocessDigestFeedResponse(BaseModel):
    feed_id: uuid.UUID
    queued_extract: int
    queued_enrich: int
    skipped: int


class ResearchSourceDetailDTO(ResearchSourceDTO):
    """Online inspection DTO for GET /api/v1/items/{id}/research-sources (1f §8.1)."""

    hop_depth: int = 0
    fetched_at: datetime | None = None
    excerpt_chars: int = 0


class ItemResearchSourcesResponse(BaseModel):
    item_id: uuid.UUID
    inherited_from_item_id: uuid.UUID | None = None
    sources: list[ResearchSourceDetailDTO] = Field(default_factory=list)


class ReEnrichFeedRequest(BaseModel):
    limit: int = Field(default=50, ge=1, le=200)


class ReEnrichFeedResponse(BaseModel):
    feed_id: uuid.UUID
    enqueued_count: int
    already_active_count: int


class SnippetFragmentDTO(BaseModel):
    text: str
    highlight: bool


class SearchItemDTO(BaseModel):
    """Slim archive search item DTO omitting raw_summary/summary_truncated (P-08)."""

    id: uuid.UUID
    feed_id: uuid.UUID
    cluster_id: uuid.UUID | None = None
    raw_url: str
    canonical_url: str
    title: str
    author: str | None
    published_at: datetime | None
    fetched_at: datetime
    lead_excerpt: str | None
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
    user_feedback: UserFeedbackDTO | None = None
    transcript: ItemTranscriptSummaryDTO | None = None
    updated_at: datetime


class SearchResultDTO(BaseModel):
    item: SearchItemDTO
    rank: float | None
    snippet: list[list[SnippetFragmentDTO]]


class SearchResponse(BaseModel):
    query: str | None
    sort: Literal["relevance", "newest"]
    total: int
    limit: int
    offset: int
    results: list[SearchResultDTO]


class ItemFeedbackRequest(BaseModel):
    feedback_type: Literal["thumbs_up", "thumbs_down", "clear_vote"]
    reason_text: str | None = Field(default=None, max_length=500)

    @field_validator("reason_text", mode="before")
    @classmethod
    def _strip_reason_before(cls, value: Any) -> Any:
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("reason_text must not contain NUL bytes")
            return value.strip() or None
        return value


class ItemFeedbackResponse(BaseModel):
    item_id: uuid.UUID
    user_feedback: UserFeedbackDTO | None = None
    event_id: uuid.UUID


class FeedbackEventResponse(BaseModel):
    id: uuid.UUID
    target_type: Literal["item", "feed", "cluster"]
    target_id: uuid.UUID
    target_title: str | None = None
    feedback_type: str
    reason_text: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    effective_ts: datetime
    archived_at: datetime | None = None
    created_at: datetime


class FeedbackListResponse(BaseModel):
    events: list[FeedbackEventResponse]
    total: int
    limit: int
    offset: int


class FeedbackSummaryResponse(BaseModel):
    labeled_items_total: int
    thumbs_up_items: int
    thumbs_down_items: int
    items_with_reason: int
    active_feed_instructions: int
    archived_feed_instructions: int
    split_cluster_events: int
    fetch_pdfs_audit_events: int


class FeedInstructionDetailDTO(BaseModel):
    id: uuid.UUID
    reason_text: str
    payload: dict[str, Any] = Field(default_factory=dict)
    effective_ts: datetime
    archived_at: datetime | None = None
    created_at: datetime


class FeedInstructionsListResponse(BaseModel):
    feed_id: uuid.UUID
    curation_instructions: str
    config_version: int
    effective_instructions_estimated_tokens: int
    budget_tokens: int = FEED_INSTRUCTIONS_BUDGET_TOKENS
    instructions: list[FeedInstructionDetailDTO]


class FeedInstructionCreateRequest(BaseModel):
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


class FeedInstructionArchiveResponse(BaseModel):
    id: uuid.UUID
    feed_id: uuid.UUID
    archived_at: datetime
    already_archived: bool = False


class PromoteFeedInstructionsRequest(BaseModel):
    expected_config_version: int = Field(ge=1)
    instruction_ids: list[uuid.UUID] = Field(min_length=1, max_length=20)
    curation_instructions: str = Field(max_length=4000)
    re_enrich_unread: bool = False
    re_enrich_limit: int = Field(default=50, ge=1, le=200)


class PromoteFeedInstructionsResponse(BaseModel):
    feed: FeedResponse
    promoted_count: int
    re_enrich_enqueued_count: int
    re_enrich_already_active_count: int


class ResearchRecentFeedRequest(BaseModel):
    limit: int = Field(default=10, ge=1, le=50)
    include_read: bool = True
    force_refetch: bool = False


class ResearchRecentFeedResponse(BaseModel):
    feed_id: uuid.UUID
    enqueued_count: int
    already_active_count: int
    skipped_existing_count: int


# ---------------------------------------------------------------------------
# Milestone 1k: Model Catalog, GPU Fit & Runtime Model Settings (FR-MOD-01..06)
# ---------------------------------------------------------------------------


class PublicReferenceDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    source: str
    url: str
    note: str = ""


class FitBreakdownDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    weights_gib: float
    kv_gib: float
    compute_overhead_gib: float
    embed_gib: float
    transcriber_gib: float
    headroom_gib: float
    kv_ctx_used: int


class ModelFitEstimateDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    estimated_memory_gib: float | None
    gpu_budget_gib: float | None
    margin_gib: float | None
    fit_status: Literal["fits", "tight", "does_not_fit", "unknown"]
    max_fitting_num_ctx: int | None
    effective_max_num_ctx: int
    limiting_factor: Literal["env_ceiling", "trained_ctx", "server_n_ctx", "gpu_fit"]
    breakdown: FitBreakdownDTO | None


class TierPresetDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tier_gib: Literal[16, 32, 96]
    min_budget_gib: float
    label: str
    recommended_model: str
    recommended_num_ctx: int
    provisional: bool = False
    notes: str = ""


class DiscoveredModelDTO(BaseModel):
    name: str
    installed: bool
    is_active: bool
    is_variant_alias: bool
    catalog_name: str | None = None
    family: str | None = None
    status: Literal["vetted", "experimental", "retired", "unvetted"]
    thinking_mode: Literal["think_false", "think_low", "chat_template_kwargs", "none", "always_on"]
    size_gib: float | None = None
    kv_mib_per_1k: float
    kv_estimated: bool = False
    trained_ctx: int | None = None
    recommended_for_tiers: list[int] = Field(default_factory=list)
    eval_report: str | None = None
    public_links: list[PublicReferenceDTO] = Field(default_factory=list)
    notes: str = ""
    fit: ModelFitEstimateDTO


class EffectiveLLMConfigSummaryDTO(BaseModel):
    chat_model: str
    chat_model_source: Literal[
        "default",
        "env",
        "env_ceiling",
        "app_setting",
        "model_limit",
        "server_limit",
    ]
    num_ctx: int
    num_ctx_source: Literal[
        "default",
        "env",
        "env_ceiling",
        "app_setting",
        "model_limit",
        "server_limit",
    ]
    requested_num_ctx: int
    max_num_ctx_ceiling: int
    trained_ctx: int | None = None
    server_n_ctx: int | None = None
    thinking_mode: Literal["think_false", "think_low", "chat_template_kwargs", "none", "always_on"]
    warnings: list[str] = Field(default_factory=list)


class PromptTokenBudgetsDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    effective_num_ctx: int
    max_article_content_tokens: int
    max_research_tokens: int
    calibration_budget_tokens: int
    digest_batch_size: int
    digest_transcript_batch_size: int
    digest_max_output_tokens: int


class LLMModelsResponse(BaseModel):
    runtime: Literal["ollama", "llamacpp"]
    runtime_status: Literal["ok", "unconfigured", "unreachable"]
    runtime_error: str | None = None
    checked_at: datetime
    server_n_ctx: int | None = None
    eval_num_ctx: int
    gpu_budget_gib: float | None = None
    gpu_budget_source: Literal["env", "detected", "unconfigured"]
    gpu_tier_gib: int | None = None
    kv_cache_type: Literal["q8_0", "f16"]
    embed_gib: float
    transcriber_gib: float
    recommended_preset: TierPresetDTO | None = None
    recommended_preset_installed: bool = False
    effective_config: EffectiveLLMConfigSummaryDTO
    collapsed_variants_count: int = 0
    models: list[DiscoveredModelDTO] = Field(default_factory=list)


class RevertTargetDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    audit_id: uuid.UUID
    chat_model: str | None = None
    num_ctx: int | None = None
    effective_chat_model: str
    effective_num_ctx: int
    recorded_at: datetime


class LlmConfigAuditEntryDTO(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    actor_type: Literal["api", "cli", "migration"]
    device_id: uuid.UUID | None = None
    action: Literal["set", "revert", "migrated_prompt_override"]
    prev_chat_model: str | None = None
    new_chat_model: str | None = None
    prev_num_ctx: int | None = None
    new_num_ctx: int | None = None
    prev_effective_chat_model: str
    new_effective_chat_model: str
    prev_effective_num_ctx: int
    new_effective_num_ctx: int
    fit_status: Literal["fits", "tight", "does_not_fit", "unknown"] | None = None
    estimated_memory_gib: float | None = None
    gpu_budget_gib: float | None = None
    reverted_from_audit_id: uuid.UUID | None = None
    notes: str = ""


class LLMConfigResponse(BaseModel):
    runtime: Literal["ollama", "llamacpp"]
    effective_config: EffectiveLLMConfigSummaryDTO
    raw_chat_model: str | None = None
    raw_num_ctx: int | None = None
    entries: list[EffectiveLLMConfigEntryDTO] = Field(default_factory=list)
    prompt_budgets: PromptTokenBudgetsDTO
    gpu_budget_gib: float | None = None
    gpu_budget_source: Literal["env", "detected", "unconfigured"]
    gpu_tier_gib: int | None = None
    fit: ModelFitEstimateDTO | None = None
    can_revert: bool = False
    revert_target: RevertTargetDTO | None = None
    recent_audit: list[LlmConfigAuditEntryDTO] = Field(default_factory=list)


class LLMConfigPatchRequest(BaseModel):
    chat_model: str | None = None
    num_ctx: int | None = None
    confirm_fit: bool = False
    notes: str = Field(default="", max_length=500)


class LLMConfigRevertRequest(BaseModel):
    confirm_fit: bool = False


class LLMConfigUpdateResponse(BaseModel):
    changed: bool
    effective_config: EffectiveLLMConfigSummaryDTO
    raw_chat_model: str | None = None
    raw_num_ctx: int | None = None
    fit: ModelFitEstimateDTO
    gpu_budget_source: Literal["env", "detected", "unconfigured"]
    prompt_budgets: PromptTokenBudgetsDTO
    audit_entry: LlmConfigAuditEntryDTO | None = None


class ReEnrichEstimateResponse(BaseModel):
    eligible_count: int
    capped_count: int
    per_item_seconds: float
    estimated_seconds: int
    effective_chat_model: str
    effective_num_ctx: int


class ReEnrichUnreadRequest(BaseModel):
    feed_id: uuid.UUID | None = None
    limit: int = Field(default=200, ge=1, le=500)
    only_stale_model: bool = True


class ReEnrichBulkResponse(BaseModel):
    eligible_count: int
    enqueued_count: int
    already_active_count: int
    estimated_seconds: int
