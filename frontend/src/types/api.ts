/** Exact TypeScript mirrors of backend Milestone 1a/1b REST & System API schemas. */

import type {
  ActiveFeedInstructionDTO,
  AudioPolicy,
  ClusterModelThresholdEntry,
  ExtractionStatus,
  FeedContentKind,
  FeedHealthState,
  FeedStatus,
  ItemEnrichmentDTO,
  ItemState,
  ItemTranscriptSummaryDTO,
  ItemVoteFeedbackType,
  ResearchPolicy,
  ResearchSourceDTO,
  SyncClusterDTO,
  SyncItemDTO,
  TranscriptStatus,
  UserFeedbackDTO,
} from "./sync";

export interface ClientRuntimeConfig {
  mode: "localhost" | "lan_fallback";
  api_origin: string;
}

export interface HealthResponse {
  status: "ok" | "degraded";
  db: "ok" | "error";
  schema?: "ok" | "behind" | "ahead" | "error";
  version: string;
}

export type DevicePlatform = "ubuntu" | "android" | "web";

export interface PairExchangeRequest {
  code: string;
  device_name?: string | null;
  platform?: DevicePlatform | null;
}

export interface PairExchangeResponse {
  device_id: string;
  device_name: string;
  platform: DevicePlatform;
  bearer_token: string;
}

export interface CreatePairingCodeRequest {
  device_name: string;
  platform: DevicePlatform;
}

export interface CreatePairingCodeResponse {
  code: string;
  expires_at: string;
}

export interface DeviceResponse {
  id: string;
  name: string;
  platform: DevicePlatform | string;
  created_at: string;
  last_seen_at: string | null;
  revoked_at: string | null;
}

export interface CategoryCreateRequest {
  name: string;
  sort_order?: number;
}

export interface CategoryUpdateRequest {
  name?: string;
  sort_order?: number;
}

export interface CategoryResponse {
  id: string;
  name: string;
  sort_order: number;
  created_at: string;
  updated_at: string;
}

export interface FeedDiscoverRequest {
  url: string;
}

export interface DiscoveredFeedCandidateDTO {
  feed_url: string;
  title: string | null;
  feed_type: string;
  source: string;
  platform: string | null;
  suggested_content_kind: "digest" | "podcast" | null;
}

export interface FeedDiscoverResponse {
  input_url: string;
  candidates: DiscoveredFeedCandidateDTO[];
}

export interface FeedCreateRequest {
  feed_url: string;
  title?: string | null;
  category_id?: string | null;
  poll_interval_minutes?: number | null;
  expiration_days_override?: number | null;
  fetch_full_text?: boolean;
  content_kind?: FeedContentKind;
  discover?: boolean;
  research_policy?: ResearchPolicy | null;
  audio_policy?: AudioPolicy | null;
  curation_instructions?: string;
}

export interface FeedUpdateRequest {
  feed_url?: string;
  title?: string;
  status?: FeedStatus;
  category_id?: string | null;
  poll_interval_minutes?: number;
  expiration_days_override?: number | null;
  fetch_full_text?: boolean;
  content_kind?: FeedContentKind;
  content_kind_suggestion_dismissed?: boolean;
  research_policy?: ResearchPolicy;
  audio_policy?: AudioPolicy;
  curation_instructions?: string;
  expected_config_version?: number;
}

export interface FeedResponse {
  id: string;
  category_id: string | null;
  feed_url: string;
  site_url: string | null;
  title: string;
  status: FeedStatus;
  health_state: FeedHealthState;
  poll_interval_minutes: number;
  last_fetched_at: string | null;
  last_success_at: string | null;
  next_fetch_at: string | null;
  consecutive_errors: number;
  last_error: string | null;
  initial_backfill_done: boolean;
  expiration_days_override: number | null;
  fetch_full_text: boolean;
  content_kind?: FeedContentKind;
  suggested_content_kind?: "digest" | "podcast" | null;
  content_kind_suggestion_dismissed?: boolean;
  research_policy: ResearchPolicy;
  audio_policy?: AudioPolicy;
  curation_instructions: string;
  active_feed_instructions?: ActiveFeedInstructionDTO[];
  curation_instructions_estimated_tokens?: number;
  effective_instructions_estimated_tokens?: number;
  curation_instructions_budget_tokens?: number;
  field_updated_at: Record<string, string>;
  config_version: number;
  created_at: string;
  updated_at: string;
}

export interface FeedPollTriggerResponse {
  feed_id: string;
  job_id: number | null;
  queued: boolean;
}

export interface OpmlImportRequest {
  opml_xml: string;
  default_category_id?: string | null;
}

export interface OpmlImportResponse {
  imported: number;
  reactivated: number;
  skipped_duplicates: number;
  rejected_invalid: number;
}

export interface ItemResponse {
  id: string;
  feed_id: string;
  guid: string;
  raw_url: string;
  canonical_url: string;
  title: string;
  author: string | null;
  published_at: string | null;
  fetched_at: string;
  raw_summary: string | null;
  extracted_text: string | null;
  extraction_status: ExtractionStatus;
  enclosure_url?: string | null;
  enclosure_type?: string | null;
  transcript_status?: TranscriptStatus;
  transcript_error?: string | null;
  entry_hash: string | null;
  content_hash: string | null;
  state: ItemState;
  is_starred: boolean;
  read_at: string | null;
  starred_at: string | null;
  expired_at: string | null;
  read_state_updated_at: string;
  starred_updated_at: string;
  unexpired_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface PipelineRunResponse {
  id: string;
  trigger: string;
  stages: string[];
  status: string;
  started_at: string;
  finished_at: string | null;
  duration_ms: number | null;
  feeds_polled?: number;
  feeds_not_modified?: number;
  items_polled: number;
  items_extracted: number;
  items_clustered: number;
  items_researched: number;
  items_enriched: number;
  audio_fetched?: number;
  audio_transcribed?: number;
  jobs_failed: number;
  total_llm_ms: number;
  total_audio_gpu_ms?: number;
  notes: string | null;
}

export interface DeadLetterJobResponse {
  id: number;
  job_type: string;
  dedupe_key: string;
  payload: Record<string, unknown>;
  feed_id: string | null;
  item_id: string | null;
  run_id: string | null;
  priority: number;
  status: string;
  attempts: number;
  max_attempts: number;
  last_error: string | null;
  finished_at: string | null;
  created_at: string;
}

export interface DeadLetterListResponse {
  jobs: DeadLetterJobResponse[];
  total: number;
  limit: number;
  offset: number;
}

export type LLMConfigSource =
  "default" | "env" | "env_ceiling" | "app_setting" | "model_limit" | "server_limit";

export type GpuBudgetSource = "env" | "detected" | "unconfigured";
export type FitStatus = "fits" | "tight" | "does_not_fit" | "unknown";
export type ModelDiscoveryStatus = "vetted" | "experimental" | "retired" | "unvetted";
export type ThinkingMode =
  "think_false" | "think_low" | "chat_template_kwargs" | "none" | "always_on";

export interface EffectiveLLMConfigEntryDTO {
  key: string;
  value: unknown;
  default: unknown;
  min: number | null;
  max: number | null;
  ceiling: number | null;
  ceiling_env: string | null;
  level: 1 | 2;
  source: LLMConfigSource;
}

export interface LLMHealthResponse {
  configured: boolean;
  runtime: "ollama" | "llamacpp";
  model_name: string;
  status: "ok" | "unconfigured" | "model_missing" | "unreachable";
  available_models_count: number;
  server_n_ctx?: number | null;
  effective_num_ctx?: number;
  chat_model_source?: LLMConfigSource;
  num_ctx_source?: LLMConfigSource;
  gpu_budget_gib?: number | null;
  gpu_budget_source?: GpuBudgetSource;
  fit_status?: FitStatus;
  estimated_memory_gib?: number | null;
  effective_llm_config?: EffectiveLLMConfigEntryDTO[];
  unavailable_since?: string | null;
  breaker_open?: boolean;
  checked_at: string;
  error?: string | null;
  warnings?: string[];
}

export interface LLMUnloadResponse {
  attempted: boolean;
  unloaded_models: string[];
  errors: Record<string, string>;
}

export interface EmbeddingHealthResponse {
  configured: boolean;
  enabled: boolean;
  runtime: "ollama" | "llamacpp";
  model_name: string;
  status: "ok" | "disabled" | "unconfigured" | "model_missing" | "unreachable";
  dimensions?: number | null;
  semantic_pending_count: number;
  unavailable_since?: string | null;
  breaker_open?: boolean;
  checked_at: string;
  error?: string | null;
  warnings?: string[];
}

export interface EffectiveAudioConfigEntryDTO {
  key: string;
  value: unknown;
  default: unknown;
  min: number | null;
  max: number | null;
  ceiling: number | null;
  ceiling_env: string | null;
  level: 1 | 2 | 3;
  source: "default" | "env" | "env_ceiling" | "app_setting" | "feed";
}

export interface AudioCacheHealthDTO {
  path: string;
  used_bytes: number;
  cap_bytes: number;
  file_count: number;
  starred_bytes: number;
  starred_count: number;
  free_bytes: number;
  floor_bytes: number;
  below_floor: boolean;
  starred_exceeds_cap?: boolean;
}

export interface AudioBacklogHealthDTO {
  fetch_queued: number;
  fetch_running: number;
  transcribe_queued: number;
  transcribe_running: number;
}

export interface AudioHealthResponse {
  enabled: boolean;
  configured: boolean;
  runtime: string;
  engine: string;
  model: string;
  engine_build?: string | null;
  vad_enabled: boolean;
  vad_available: boolean;
  status: "ok" | "loading" | "unconfigured" | "disabled" | "unreachable";
  breaker_open: boolean;
  unavailable_since?: string | null;
  checked_at: string;
  error?: string | null;
  warnings: string[];
  cache: AudioCacheHealthDTO;
  backlog: AudioBacklogHealthDTO;
  effective_config: EffectiveAudioConfigEntryDTO[];
}

export interface SystemHealthResponse {
  db: "ok" | "error";
  instance_epoch: string;
  current_seq: number;
  queue_counts: Record<string, Record<string, number>>;
  dead_letter_count: number;
  recent_runs: PipelineRunResponse[];
  llm?: LLMHealthResponse;
  embedding?: EmbeddingHealthResponse;
  audio?: AudioHealthResponse;
}

export interface ClusterMemberDTO extends SyncItemDTO {
  cluster_match_reason?: string | null;
  cluster_match_similarity?: number | null;
  cluster_matched_at?: string | null;
}

export interface ClusterDetailResponse {
  cluster: SyncClusterDTO;
  items: ClusterMemberDTO[];
}

export interface StageMetricRow {
  job_type: string;
  total_count: number;
  ok_count: number;
  not_modified_count?: number;
  failed_count: number;
  skipped_count: number;
  failure_rate: number;
  avg_duration_ms: number;
  p50_duration_ms: number;
  p95_duration_ms: number;
  max_duration_ms: number;
  avg_queue_wait_ms: number;
  total_audio_bytes?: number;
  total_audio_duration_s?: number;
  avg_realtime_factor?: number | null;
  avg_speed_x_realtime?: number | null;
}

export interface FeedCostRow {
  feed_id: string;
  feed_title: string | null;
  total_jobs: number;
  failed_jobs: number;
  total_duration_ms: number;
  avg_duration_ms: number;
  llm_duration_ms?: number;
  daily_gpu_seconds?: number;
  llm_gpu_seconds?: number;
  audio_gpu_seconds?: number;
}

export interface ReadinessLagSummary {
  count: number;
  avg_ms: number;
  p50_ms: number;
  p95_ms: number;
  max_ms: number;
}

export interface LLMBreakdownRow {
  model_name: string;
  prompt_config_id: string | null;
  user_prompt_config_id: string | null;
  calls: number;
  ok_calls: number;
  failed_calls: number;
  truncated_calls: number;
  avg_prompt_ms: number;
  avg_gen_ms: number;
  avg_tokens_per_sec: number | null;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  parse_retry_rate: number;
}

export type MetricsWindow = "24h" | "7d" | "30d";

export interface SystemMetricsResponse {
  window: MetricsWindow;
  since: string;
  stages: StageMetricRow[];
  per_feed: FeedCostRow[];
  readiness_lag?: ReadinessLagSummary;
  llm_breakdown?: LLMBreakdownRow[];
}

export interface AppSettingsUpdateRequest {
  default_expiration_days?: number;
  backfill_cap?: number;
  default_poll_interval_minutes?: number;
  llm_paused?: boolean;
  llm_quiet_hours_enabled?: boolean;
  llm_quiet_hours_start?: number;
  llm_quiet_hours_end?: number;
  enrichment_schedule_mode?: "continuous" | "cron_window";
  enrichment_cron_expression?: string;
  enrichment_window_minutes?: number;
  enrichment_timezone?: string;
  clustering_enabled?: boolean;
  cluster_window_hours?: number;
  cluster_max_span_hours?: number;
  cluster_borderline_llm_enabled?: boolean;
  cluster_model_thresholds?: Record<string, ClusterModelThresholdEntry>;
  research_enabled?: boolean;
  research_auto_heuristic_enabled?: boolean;
  research_max_sources_per_item?: number;
  research_max_pdf_mb?: number;
  research_max_html_mb?: number;
  research_max_pdf_pages?: number;
  research_max_hops_cap?: number;
  research_timeout_seconds?: number;
  calibration_enabled?: boolean;
  calibration_max_examples?: number;
  digest_highlight_tier?: number;
  digest_coverage_model_thresholds?: Record<string, number>;
  audio_enabled?: boolean;
  audio_retention_days?: number;
  audio_cache_max_gb?: number;
  audio_free_space_floor_gb?: number;
  audio_max_file_mb?: number;
  audio_max_duration_minutes?: number;
  audio_download_stall_seconds?: number;
  audio_download_wall_seconds?: number;
  audio_transcribe_wall_seconds?: number;
  audio_vad_enabled?: boolean;
  audio_default_language?: string;
  audio_analytics_prefixes?: string[];
  audio_prefer_publisher_transcript?: boolean;
  audio_publisher_transcript_min_words?: number;
  audio_transcript_window_pad_seconds?: number;
  audio_transcript_window_max_words?: number;
  audio_transcript_max_segments?: number;
  audio_transcript_max_chars?: number;
  digest_transcript_tiers?: boolean;
}

export interface AppSettingsResponse {
  default_expiration_days: number;
  backfill_cap: number;
  default_poll_interval_minutes: number;
  llm_paused: boolean;
  llm_quiet_hours_enabled: boolean;
  llm_quiet_hours_start: number;
  llm_quiet_hours_end: number;
  enrichment_schedule_mode: "continuous" | "cron_window";
  enrichment_cron_expression: string;
  enrichment_window_minutes: number;
  enrichment_timezone: string;
  clustering_enabled: boolean;
  cluster_window_hours: number;
  cluster_max_span_hours: number;
  cluster_borderline_llm_enabled: boolean;
  cluster_model_thresholds: Record<string, ClusterModelThresholdEntry>;
  research_enabled: boolean;
  research_auto_heuristic_enabled: boolean;
  research_max_sources_per_item: number;
  research_max_pdf_mb: number;
  research_max_html_mb: number;
  research_max_pdf_pages: number;
  research_max_hops_cap: number;
  research_timeout_seconds: number;
  calibration_enabled: boolean;
  calibration_max_examples: number;
  digest_highlight_tier?: number;
  digest_coverage_model_thresholds?: Record<string, number>;
  audio_enabled?: boolean;
  audio_retention_days?: number;
  audio_cache_max_gb?: number;
  audio_free_space_floor_gb?: number;
  audio_max_file_mb?: number;
  audio_max_duration_minutes?: number;
  audio_download_stall_seconds?: number;
  audio_download_wall_seconds?: number;
  audio_transcribe_wall_seconds?: number;
  audio_vad_enabled?: boolean;
  audio_default_language?: string;
  audio_analytics_prefixes?: string[];
  audio_prefer_publisher_transcript?: boolean;
  audio_publisher_transcript_min_words?: number;
  audio_transcript_window_pad_seconds?: number;
  audio_transcript_window_max_words?: number;
  audio_transcript_max_segments?: number;
  audio_transcript_max_chars?: number;
  digest_transcript_tiers?: boolean;
  effective_audio_config?: EffectiveAudioConfigEntryDTO[];
  updated_at: string;
  llm_unload?: LLMUnloadResponse | null;
}

export interface InterestProfileResponse {
  version: number;
  profile_markdown: string;
  estimated_tokens: number;
  budget_tokens: number;
  created_at: string;
}

export interface InterestProfileUpdateRequest {
  expected_version: number;
  profile_markdown: string;
}

export interface PromptVersionResponse {
  id: string;
  name: string;
  version: number;
  origin: string;
  default_revision: string | null;
  template_text: string;
  model_override: string | null;
  is_active: boolean;
  notes: string;
  created_at: string;
}

export interface PromptConfigResponse {
  id: string;
  name: string;
  version: number;
  origin: string;
  default_revision: string | null;
  template_text: string;
  model_override: string | null;
  notes: string;
  created_at: string;
  estimated_tokens: number;
  budget_tokens: number;
  has_newer_default: boolean;
  latest_default_version: number | null;
  latest_default_template_text: string | null;
}

export interface PromptConfigUpdateRequest {
  expected_version: number;
  template_text: string;
  model_override?: string | null;
  notes?: string;
}

export interface PromptConfigUpdateResponse extends PromptConfigResponse {
  warnings: string[];
}

export interface ReEnrichItemResponse {
  item_id: string;
  queued: boolean;
  job_id: number | null;
  after_running_job: number | null;
}

export interface TriggerResearchRequest {
  force_refetch?: boolean;
  include_pdfs?: boolean;
}

export interface TriggerResearchResponse {
  item_id: string;
  job_id: number | null;
  status: "queued" | "rerun_marked";
  force_refetch: boolean;
}

export interface TriggerEntryResearchResponse {
  item_id: string;
  entry_id: string;
  job_id: number | null;
  status: "queued" | "rerun_marked";
  force_refetch: boolean;
  transcription_triggered?: boolean;
  publisher_transcript_used?: boolean;
}

export interface TriggerTranscribeRequest {
  force?: boolean;
  ignore_publisher?: boolean | null;
}

export interface TriggerTranscribeResponse {
  item_id: string;
  status: "queued" | "transcribing" | "ready_publisher";
  job_id: number | null;
  source: "publisher" | "local" | null;
}

export interface TranscriptSegmentDTO {
  start_ms: number;
  end_ms: number;
  text: string;
  speaker: string | null;
}

export interface ItemTranscriptResponse {
  id: string;
  item_id: string;
  source: "publisher" | "local";
  engine: string;
  model: string | null;
  engine_build: string | null;
  vad_enabled: boolean | null;
  language: string;
  audio_duration_s: number | null;
  transcribe_wall_ms: number | null;
  word_count: number;
  quality_flags: string[];
  created_at: string;
  segments: TranscriptSegmentDTO[];
}

export interface ReprocessDigestFeedRequest {
  limit?: number;
}

export interface ReprocessDigestFeedResponse {
  feed_id: string;
  queued_extract: number;
  queued_enrich: number;
  skipped: number;
}

export interface ResearchSourceDetailDTO extends ResearchSourceDTO {
  hop_depth: number;
  fetched_at: string | null;
  excerpt_chars: number;
}

export interface ItemResearchSourcesResponse {
  item_id: string;
  inherited_from_item_id: string | null;
  sources: ResearchSourceDetailDTO[];
}

export interface ReEnrichFeedResponse {
  feed_id: string;
  enqueued_count: number;
  already_active_count: number;
}

export interface SnippetFragmentDTO {
  text: string;
  highlight: boolean;
}

export interface SearchItemDTO {
  id: string;
  feed_id: string;
  cluster_id: string | null;
  raw_url: string;
  canonical_url: string;
  title: string;
  author: string | null;
  published_at: string | null;
  fetched_at: string;
  lead_excerpt: string | null;
  extraction_status: ExtractionStatus;
  enclosure_url?: string | null;
  enclosure_type?: string | null;
  state: ItemState;
  is_starred: boolean;
  read_at: string | null;
  starred_at: string | null;
  expired_at: string | null;
  unexpired_at: string | null;
  read_state_updated_at: string;
  starred_updated_at: string;
  ingest_sync_seq: number;
  enrichment: ItemEnrichmentDTO | null;
  tags: string[];
  research_sources: ResearchSourceDTO[];
  user_feedback: UserFeedbackDTO | null;
  transcript?: ItemTranscriptSummaryDTO | null;
  updated_at: string;
}

export interface SearchResultDTO {
  item: SearchItemDTO;
  rank: number | null;
  snippet: SnippetFragmentDTO[][];
}

export interface SearchResponse {
  query: string | null;
  sort: "relevance" | "newest";
  total: number;
  limit: number;
  offset: number;
  results: SearchResultDTO[];
}

// --- Milestone 1g: Explicit Feedback, Feed Instructions & Research Recent ---

export interface ItemFeedbackRequest {
  feedback_type: ItemVoteFeedbackType;
  reason_text?: string | null;
}

export interface ItemFeedbackResponse {
  item_id: string;
  user_feedback: UserFeedbackDTO | null;
  event_id: string;
}

export interface FeedbackEventResponse {
  id: string;
  target_type: "item" | "feed" | "cluster";
  target_id: string;
  target_title: string | null;
  feedback_type: string;
  reason_text: string | null;
  payload: Record<string, unknown>;
  effective_ts: string;
  archived_at: string | null;
  created_at: string;
}

export interface FeedbackListResponse {
  events: FeedbackEventResponse[];
  total: number;
  limit: number;
  offset: number;
}

export interface FeedbackSummaryResponse {
  labeled_items_total: number;
  thumbs_up_items: number;
  thumbs_down_items: number;
  items_with_reason: number;
  active_feed_instructions: number;
  archived_feed_instructions: number;
  split_cluster_events: number;
  fetch_pdfs_audit_events: number;
}

export interface FeedInstructionDetailDTO {
  id: string;
  reason_text: string;
  payload: Record<string, unknown>;
  effective_ts: string;
  archived_at: string | null;
  created_at: string;
}

export interface FeedInstructionsListResponse {
  feed_id: string;
  curation_instructions: string;
  config_version: number;
  effective_instructions_estimated_tokens: number;
  budget_tokens: number;
  instructions: FeedInstructionDetailDTO[];
}

export interface FeedInstructionCreateRequest {
  reason_text: string;
}

export interface FeedInstructionArchiveResponse {
  id: string;
  feed_id: string;
  archived_at: string;
  already_archived: boolean;
}

export interface PromoteFeedInstructionsRequest {
  expected_config_version: number;
  instruction_ids: string[];
  curation_instructions: string;
  re_enrich_unread?: boolean;
  re_enrich_limit?: number;
}

export interface PromoteFeedInstructionsResponse {
  feed: FeedResponse;
  promoted_count: number;
  re_enrich_enqueued_count: number;
  re_enrich_already_active_count: number;
}

export interface ResearchRecentFeedRequest {
  limit?: number;
  include_read?: boolean;
  force_refetch?: boolean;
}

export interface ResearchRecentFeedResponse {
  feed_id: string;
  enqueued_count: number;
  already_active_count: number;
  skipped_existing_count: number;
}

export interface PublicReferenceDTO {
  source: string;
  url: string;
  note: string;
}

export interface FitBreakdownDTO {
  weights_gib: number;
  kv_gib: number;
  compute_overhead_gib: number;
  embed_gib: number;
  transcriber_gib: number;
  headroom_gib: number;
  kv_ctx_used: number;
}

export interface ModelFitEstimateDTO {
  estimated_memory_gib: number | null;
  gpu_budget_gib: number | null;
  margin_gib: number | null;
  fit_status: FitStatus;
  max_fitting_num_ctx: number | null;
  effective_max_num_ctx: number;
  limiting_factor: "env_ceiling" | "trained_ctx" | "server_n_ctx" | "gpu_fit";
  breakdown: FitBreakdownDTO | null;
}

export interface TierPresetDTO {
  tier_gib: 16 | 32 | 96;
  min_budget_gib: number;
  label: string;
  recommended_model: string;
  recommended_num_ctx: number;
  provisional: boolean;
  notes: string;
}

export interface DiscoveredModelDTO {
  name: string;
  installed: boolean;
  is_active: boolean;
  is_variant_alias: boolean;
  catalog_name: string | null;
  family: string | null;
  status: ModelDiscoveryStatus;
  thinking_mode: ThinkingMode;
  size_gib: number | null;
  kv_mib_per_1k: number;
  kv_estimated: boolean;
  trained_ctx: number | null;
  recommended_for_tiers: number[];
  eval_report: string | null;
  public_links: PublicReferenceDTO[];
  notes: string;
  fit: ModelFitEstimateDTO;
}

export interface EffectiveLLMConfigSummaryDTO {
  chat_model: string;
  chat_model_source: LLMConfigSource;
  num_ctx: number;
  num_ctx_source: LLMConfigSource;
  requested_num_ctx: number;
  max_num_ctx_ceiling: number;
  trained_ctx: number | null;
  server_n_ctx: number | null;
  thinking_mode: ThinkingMode;
  warnings: string[];
}

export interface PromptTokenBudgetsDTO {
  effective_num_ctx: number;
  max_article_content_tokens: number;
  max_research_tokens: number;
  calibration_budget_tokens: number;
  digest_batch_size: number;
  digest_transcript_batch_size: number;
  digest_max_output_tokens: number;
}

export interface LLMModelsResponse {
  runtime: "ollama" | "llamacpp";
  runtime_status: "ok" | "unconfigured" | "unreachable";
  runtime_error: string | null;
  checked_at: string;
  server_n_ctx: number | null;
  eval_num_ctx: number;
  gpu_budget_gib: number | null;
  gpu_budget_source: GpuBudgetSource;
  gpu_tier_gib: number | null;
  kv_cache_type: "q8_0" | "f16";
  embed_gib: number;
  transcriber_gib: number;
  recommended_preset: TierPresetDTO | null;
  recommended_preset_installed: boolean;
  effective_config: EffectiveLLMConfigSummaryDTO;
  collapsed_variants_count: number;
  models: DiscoveredModelDTO[];
}

export interface RevertTargetDTO {
  audit_id: string;
  chat_model: string | null;
  num_ctx: number | null;
  effective_chat_model: string;
  effective_num_ctx: number;
  recorded_at: string;
}

export interface LlmConfigAuditEntryDTO {
  id: string;
  created_at: string;
  actor_type: "api" | "cli" | "migration";
  device_id: string | null;
  action: "set" | "revert" | "migrated_prompt_override";
  prev_chat_model: string | null;
  new_chat_model: string | null;
  prev_num_ctx: number | null;
  new_num_ctx: number | null;
  prev_effective_chat_model: string;
  new_effective_chat_model: string;
  prev_effective_num_ctx: number;
  new_effective_num_ctx: number;
  fit_status: FitStatus | null;
  estimated_memory_gib: number | null;
  gpu_budget_gib: number | null;
  reverted_from_audit_id: string | null;
  notes: string;
}

export interface LLMConfigResponse {
  runtime: "ollama" | "llamacpp";
  effective_config: EffectiveLLMConfigSummaryDTO;
  raw_chat_model: string | null;
  raw_num_ctx: number | null;
  entries: EffectiveLLMConfigEntryDTO[];
  prompt_budgets: PromptTokenBudgetsDTO;
  gpu_budget_gib: number | null;
  gpu_budget_source: GpuBudgetSource;
  gpu_tier_gib: number | null;
  fit: ModelFitEstimateDTO | null;
  can_revert: boolean;
  revert_target: RevertTargetDTO | null;
  recent_audit: LlmConfigAuditEntryDTO[];
}

export interface LLMConfigPatchRequest {
  chat_model?: string | null;
  num_ctx?: number | null;
  confirm_fit?: boolean;
  notes?: string;
}

export interface LLMConfigRevertRequest {
  confirm_fit?: boolean;
}

export interface LLMConfigUpdateResponse {
  changed: boolean;
  effective_config: EffectiveLLMConfigSummaryDTO;
  raw_chat_model: string | null;
  raw_num_ctx: number | null;
  fit: ModelFitEstimateDTO;
  gpu_budget_source: GpuBudgetSource;
  prompt_budgets: PromptTokenBudgetsDTO;
  audit_entry: LlmConfigAuditEntryDTO | null;
}

export interface ReEnrichEstimateResponse {
  eligible_count: number;
  capped_count: number;
  per_item_seconds: number;
  estimated_seconds: number;
  effective_chat_model: string;
  effective_num_ctx: number;
}

export interface ReEnrichUnreadRequest {
  feed_id?: string | null;
  limit?: number;
  only_stale_model?: boolean;
}

export interface ReEnrichBulkResponse {
  eligible_count: number;
  enqueued_count: number;
  already_active_count: number;
  estimated_seconds: number;
}

// --- Milestone 1l: Blind A/B Model Evaluation & Compare View ---
export interface WilsonIntervalDTO {
  low: number;
  high: number;
}

export interface AbTrialSummaryDTO {
  total_votes: number;
  candidate_wins: number;
  baseline_wins: number;
  ties: number;
  both_bad: number;
  decisive_votes: number;
  win_rate_decisive: number | null;
  win_rate_ties_split: number | null;
  wilson_ci_95: WilsonIntervalDTO;
  binomial_p_value: number;
  outcome: "candidate_preferred" | "baseline_preferred" | "tie" | "insufficient_data";
  early_stop_ready: boolean;
}

export interface AbTrialDTO {
  id: string;
  name: string;
  status: "active" | "paused" | "completed" | "cancelled";
  baseline_model: string;
  baseline_num_ctx: number;
  candidate_model: string;
  candidate_num_ctx: number;
  daily_shadow_quota: number;
  queue_pause_threshold: number;
  consecutive_failures: number;
  pause_reason: string | null;
  notes: string;
  started_at: string;
  ended_at: string | null;
  created_at: string;
  updated_at: string;
  shadow_completed_count: number;
  pending_pairs_count: number;
  stale_pairs_count: number;
  votes_summary: AbTrialSummaryDTO;
}

export interface ListAbTrialsResponse {
  trials: AbTrialDTO[];
}

export interface CreateAbTrialRequest {
  candidate_model: string;
  candidate_num_ctx?: number | null;
  daily_shadow_quota?: number;
  queue_pause_threshold?: number;
  name?: string | null;
  notes?: string;
  confirm_fit?: boolean;
}

export interface PatchAbTrialRequest {
  status?: "active" | "paused" | "completed" | "cancelled";
  daily_shadow_quota?: number;
  queue_pause_threshold?: number;
  notes?: string;
}

export interface BlindPanelDTO {
  tldr: string | null;
  takeaways: string[];
  depth_type: string | null;
  relevance_tier: number | null;
  relevance_rationale: string | null;
  research_context: string | null;
}

export interface BlindPairDTO {
  item_id: string;
  feed_id: string;
  feed_title: string;
  title: string;
  raw_url: string;
  canonical_url: string;
  published_at: string | null;
  item_state: string;
  excerpt: string;
  pair_token: string;
  panel_a: BlindPanelDTO;
  panel_b: BlindPanelDTO;
}

export interface NextBlindPairResponse {
  pair: BlindPairDTO | null;
  pending_pairs_count: number;
  stale_pairs_count: number;
  summary: AbTrialSummaryDTO;
  unread_only_summary: AbTrialSummaryDTO;
}

export interface SubmitAbVoteRequest {
  item_id: string;
  pair_token: string;
  choice: "a" | "b" | "same" | "both_bad";
  better_tier_choice?: "a" | "b" | "same" | null;
  chosen_tier?: number | null;
  notes?: string | null;
}

export interface SubmitAbVoteResponse {
  vote_id: string;
  item_id: string;
  presented_order: "baseline_first" | "candidate_first";
  winner: "baseline" | "candidate" | "tie" | "both_bad";
  panel_a_model: string;
  panel_b_model: string;
  panel_a_num_ctx: number;
  panel_b_num_ctx: number;
  recorded_feedback_type: "thumbs_up" | "thumbs_down" | null;
  feedback_skip_reason: string | null;
  summary: AbTrialSummaryDTO;
  unread_only_summary: AbTrialSummaryDTO;
}

export interface AbTrialReportResponse {
  schema_version: "1l-ab-v1";
  trial_id: string;
  trial_name: string;
  status: string;
  baseline_model: string;
  baseline_num_ctx: number;
  candidate_model: string;
  candidate_num_ctx: number;
  shadow_completed_count: number;
  pending_pairs_count: number;
  stale_pairs_count: number;
  summary: AbTrialSummaryDTO;
  unread_only_summary: AbTrialSummaryDTO;
  generated_at: string;
}
