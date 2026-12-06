/** Exact TypeScript mirrors of backend Milestone 1b sync wire schemas (1b §6). */

export type FeedStatus = "active" | "paused" | "muted" | "unsubscribed";
export type FeedContentKind = "article" | "digest" | "podcast";
export type DigestTeaserKind = "paid_paywall" | "feed_teaser";
export type FeedHealthState = "healthy" | "degraded" | "broken" | "gone";
export type ItemState = "unread" | "read" | "expired";
export type ExtractionStatus = "pending" | "ok" | "fallback_rss" | "failed";
export type DepthType =
  "news-brief" | "deep-dive" | "paper-report" | "opinion" | "release-notes" | "discussion";

export interface ResearchPolicy {
  enabled: boolean;
  fetch_pdfs: boolean;
  guidance: string;
  max_hops: number;
}

export type AudioPolicyMode = "off" | "on_demand";

export interface AudioPolicy {
  mode: AudioPolicyMode;
  language: string | null;
  keep_audio_days: number | null;
}

export const DEFAULT_AUDIO_POLICY: AudioPolicy = {
  mode: "on_demand",
  language: null,
  keep_audio_days: null,
};

export type TranscriptStatus =
  "none" | "queued" | "downloading" | "transcribing" | "ready" | "failed";

export interface ItemTranscriptSummaryDTO {
  has_transcript: boolean;
  source: "publisher" | "local" | null;
  word_count: number | null;
  language: string | null;
  status: TranscriptStatus;
  error_summary: string | null;
}

export interface ActiveFeedInstructionDTO {
  id: string;
  reason_text: string;
  created_at: string;
}

export interface SyncCategoryDTO {
  id: string;
  name: string;
  sort_order: number;
  updated_at: string;
}

export interface SyncFeedDTO {
  id: string;
  category_id: string | null;
  feed_url: string;
  site_url: string | null;
  title: string;
  status: FeedStatus;
  health_state: FeedHealthState;
  poll_interval_minutes: number;
  consecutive_errors: number;
  last_error: string | null;
  expiration_days_override: number | null;
  fetch_full_text: boolean;
  content_kind?: FeedContentKind;
  suggested_content_kind?: "digest" | "podcast" | null;
  content_kind_suggestion_dismissed?: boolean;
  research_policy: ResearchPolicy;
  audio_policy?: AudioPolicy;
  curation_instructions: string;
  active_feed_instructions: ActiveFeedInstructionDTO[];
  config_version: number;
  field_updated_at: Record<string, string>;
  updated_at: string;
}

export interface DigestEntryLinkDTO {
  url: string;
  canonical_url: string;
  domain: string;
  anchor: string;
}

export interface DigestCoverageMatchDTO {
  item_id: string;
  feed_id: string;
  feed_title: string;
  item_title: string;
  match_type: "exact_url" | "embedding";
  similarity: number | null;
}

export interface DigestEntryDTO {
  entry_id: string;
  ordinal: number;
  section: string | null;
  headline: string;
  source_excerpt: string;
  gist: string | null;
  relevance_tier: number | null;
  relevance_rationale: string | null;
  links: DigestEntryLinkDTO[];
  timestamp: string | null;
  timestamp_seconds: number | null;
  sponsored: boolean;
  text_source: string;
  gist_source: string | null;
  research_context: string | null;
  research_sources: ResearchSourceDTO[];
  also_in_feeds: DigestCoverageMatchDTO[];
}

export interface ItemEnrichmentDTO {
  status: "pending" | "completed" | "inherited" | "failed";
  inherited_from_item_id?: string | null;
  tldr: string | null;
  takeaways: string[];
  depth_type: DepthType | null;
  relevance_tier: number | null;
  relevance_rationale: string | null;
  research_context: string | null;
  digest_entries?: DigestEntryDTO[] | null;
  digest_teaser_kind?: DigestTeaserKind | null;
  calibration_examples_count?: number;
  model_name?: string | null;
  error_summary?: string | null;
  created_at?: string | null;
}

export interface ResearchSourceDTO {
  id?: string;
  source_url: string;
  source_type: "pdf" | "arxiv" | "html" | "repo" | "other" | string;
  title: string | null;
  trigger_reason?: "feed_policy" | "heuristic" | "user_request" | string;
  fetch_status: "pending" | "ok" | "skipped_guardrail" | "failed" | string;
  page_count?: number | null;
  content_bytes?: number | null;
  truncated?: boolean;
  error_message?: string | null;
}

export interface UserFeedbackDTO {
  feedback_type: "thumbs_up" | "thumbs_down";
  reason_text: string | null;
  /** Effective vote timestamp (`effective_ts` from server / `client_timestamp` when offline, GD-13). */
  created_at: string;
}

export interface SyncItemDTO {
  id: string;
  feed_id: string;
  cluster_id: string | null;
  raw_url: string;
  canonical_url: string;
  title: string;
  author: string | null;
  published_at: string | null;
  fetched_at: string;
  raw_summary: string | null;
  summary_truncated: boolean;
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

export interface SyncClusterDTO {
  id: string;
  representative_item_id: string | null;
  title: string;
  max_relevance_tier: number | null;
  item_count: number;
  last_seen_at: string;
}

export interface SyncInterestProfileDTO {
  version: number;
  profile_markdown: string;
}

export interface ClusterModelThresholdEntry {
  auto_merge_threshold: number;
  borderline_threshold: number;
}

export interface SyncAppSettingsDTO {
  default_expiration_days: number;
  backfill_cap: number;
  default_poll_interval_minutes: number;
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
  llm_chat_model?: string | null;
  llm_num_ctx?: number | null;
  updated_at: string;
}

export interface SyncBootstrapResponse {
  instance_epoch: string;
  server_now: string;
  watermark: number | null;
  categories: SyncCategoryDTO[] | null;
  feeds: SyncFeedDTO[] | null;
  clusters: SyncClusterDTO[] | null;
  interest_profile: SyncInterestProfileDTO | null;
  app_settings: SyncAppSettingsDTO | null;
  items: SyncItemDTO[];
  next_cursor: string | null;
  has_more: boolean;
}

export type SyncEntityType =
  "category" | "feed" | "item" | "cluster" | "interest_profile" | "app_settings";

export interface SyncPullChange {
  seq: number;
  entity_type: SyncEntityType | string;
  entity_id: string;
  op: "upsert" | "delete";
  changed_at: string;
  data:
    | SyncCategoryDTO
    | SyncFeedDTO
    | SyncItemDTO
    | SyncClusterDTO
    | SyncInterestProfileDTO
    | SyncAppSettingsDTO
    | null;
}

export type ResyncReason = "epoch_mismatch" | "cursor_ahead" | "cursor_pruned";

export interface SyncPullResponse {
  resync_required: boolean;
  resync_reason: ResyncReason | null;
  instance_epoch: string;
  server_now: string;
  watermark: number;
  next_seq: number;
  has_more: boolean;
  changes: SyncPullChange[];
}

export interface BaseMutation {
  client_mutation_id: string;
  client_timestamp: string;
}

export interface ItemSetStateMutation extends BaseMutation {
  type: "item_set_state";
  item_id: string;
  state: "read" | "unread";
}

export interface ItemSetStarredMutation extends BaseMutation {
  type: "item_set_starred";
  item_id: string;
  is_starred: boolean;
}

export type BulkReadScope = "all" | "feed" | "category" | "items";

export interface ItemMarkBulkReadMutation extends BaseMutation {
  type: "item_mark_bulk_read";
  scope: BulkReadScope;
  up_to_sync_seq?: number | null;
  epoch?: string | null;
  feed_id?: string | null;
  category_id?: string | null;
  older_than_ts?: string | null;
  item_ids?: string[] | null;
}

export type FeedMutableField =
  | "status"
  | "category_id"
  | "expiration_days_override"
  | "content_kind"
  | "content_kind_suggestion_dismissed"
  | "research_policy.enabled"
  | "research_policy.fetch_pdfs"
  | "audio_policy.mode"
  | "audio_policy.language"
  | "audio_policy.keep_audio_days";

export interface FeedSetFieldMutation extends BaseMutation {
  type: "feed_set_field";
  feed_id: string;
  field: FeedMutableField;
  value: string | number | boolean | null;
}

export interface SplitClusterMutation extends BaseMutation {
  type: "split_cluster";
  item_id: string;
  source_cluster_id: string;
}

export type ItemVoteFeedbackType = "thumbs_up" | "thumbs_down" | "clear_vote";

export interface ItemFeedbackMutation extends BaseMutation {
  type: "item_feedback";
  item_id: string;
  feedback_type: ItemVoteFeedbackType;
  reason_text: string | null;
  client_seq: number;
}

export interface FeedInstructionAddMutation extends BaseMutation {
  type: "feed_instruction_add";
  feed_id: string;
  instruction_id: string;
  reason_text: string;
}

export interface FeedInstructionArchiveMutation extends BaseMutation {
  type: "feed_instruction_archive";
  feed_id: string;
  feedback_event_id: string;
}

export type SyncMutationInput =
  | ItemSetStateMutation
  | ItemSetStarredMutation
  | ItemMarkBulkReadMutation
  | FeedSetFieldMutation
  | SplitClusterMutation
  | ItemFeedbackMutation
  | FeedInstructionAddMutation
  | FeedInstructionArchiveMutation;

export interface SyncPushRequest {
  mutations: SyncMutationInput[];
}

export interface SyncPushItemSnapshot {
  id: string;
  cluster_id?: string | null;
  state: ItemState;
  is_starred: boolean;
  read_at: string | null;
  starred_at: string | null;
  expired_at: string | null;
  unexpired_at: string | null;
  read_state_updated_at: string;
  starred_updated_at: string;
  user_feedback?: UserFeedbackDTO | null;
  updated_at: string;
}

export interface SyncPushFeedSnapshot {
  id: string;
  status: FeedStatus;
  category_id: string | null;
  expiration_days_override: number | null;
  content_kind?: FeedContentKind;
  suggested_content_kind?: "digest" | "podcast" | null;
  content_kind_suggestion_dismissed?: boolean;
  research_policy: ResearchPolicy;
  audio_policy?: AudioPolicy;
  active_feed_instructions?: ActiveFeedInstructionDTO[];
  config_version: number;
  field_updated_at: Record<string, string>;
  updated_at: string;
}

export interface SyncPushResult {
  client_mutation_id: string;
  outcome: "applied" | "superseded" | "rejected";
  reason: string | null;
  affected_count: number | null;
  current_entity_type: "item" | "feed" | null;
  current_entity: SyncPushItemSnapshot | SyncPushFeedSnapshot | null;
}

export interface SyncPushResponse {
  instance_epoch: string;
  server_now: string;
  results: SyncPushResult[];
}
