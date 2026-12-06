/**
 * Canonical 24-char UTC ISO-8601 timestamp normalizer at the API DTO boundary (U-07, D6).
 *
 * Normalizes Pydantic/Python formats (`...Z`, `....123456Z`, `...+00:00`, offsets) into
 * fixed-width `YYYY-MM-DDTHH:mm:ss.sssZ` so IndexedDB string indexes sort identically to
 * numeric epoch time.
 */

import type {
  CategoryResponse,
  ClusterDetailResponse,
  ClusterMemberDTO,
  DeadLetterJobResponse,
  DeadLetterListResponse,
  DeviceResponse,
  FeedbackEventResponse,
  FeedbackListResponse,
  FeedInstructionArchiveResponse,
  FeedInstructionDetailDTO,
  FeedInstructionsListResponse,
  FeedResponse,
  InterestProfileResponse,
  ItemFeedbackResponse,
  ItemResearchSourcesResponse,
  ItemResponse,
  ItemTranscriptResponse,
  PipelineRunResponse,
  PromoteFeedInstructionsResponse,
  PromptConfigResponse,
  PromptConfigUpdateResponse,
  PromptVersionResponse,
  SearchItemDTO,
  SearchResponse,
  SystemHealthResponse,
  SystemMetricsResponse,
} from "../types/api";
import type {
  ActiveFeedInstructionDTO,
  AudioPolicy,
  DigestCoverageMatchDTO,
  DigestEntryDTO,
  ItemEnrichmentDTO,
  ItemTranscriptSummaryDTO,
  ResearchSourceDTO,
  SyncAppSettingsDTO,
  SyncBootstrapResponse,
  SyncCategoryDTO,
  SyncClusterDTO,
  SyncFeedDTO,
  SyncItemDTO,
  SyncPullChange,
  SyncPullResponse,
  SyncPushFeedSnapshot,
  SyncPushItemSnapshot,
  SyncPushResponse,
  SyncPushResult,
  UserFeedbackDTO,
} from "../types/sync";

const utf8Encoder = new TextEncoder();

export const PROSE_BYTES_PER_TOKEN = 3.5;
export const DENSE_BYTES_PER_TOKEN = 2.0;
export const DENSE_RATIO_LOW = 0.15;
export const DENSE_RATIO_HIGH = 0.45;
export const FEED_INSTRUCTIONS_BUDGET_TOKENS = 450;
export const MAX_ACTIVE_FEED_INSTRUCTIONS = 20;

/**
 * Density-aware UTF-8 bytes-per-token estimator matching backend `smartrss.llm.prompts` (GD-01).
 * Iterates Unicode code points so surrogate-pair emoji match Python `len(text)` identically.
 */
export function estimateBytesPerToken(text: string): number {
  if (!text) return PROSE_BYTES_PER_TOKEN;
  let totalChars = 0;
  let denseChars = 0;
  for (const ch of text) {
    totalChars += 1;
    const code = ch.codePointAt(0) ?? 0;
    const isAsciiLetterOrSpace =
      code === 0x20 || (code >= 0x61 && code <= 0x7a) || (code >= 0x41 && code <= 0x5a);
    if (!isAsciiLetterOrSpace) {
      denseChars += 1;
    }
  }
  if (totalChars === 0) return PROSE_BYTES_PER_TOKEN;
  const ratio = denseChars / totalChars;
  if (ratio <= DENSE_RATIO_LOW) return PROSE_BYTES_PER_TOKEN;
  if (ratio >= DENSE_RATIO_HIGH) return DENSE_BYTES_PER_TOKEN;
  const span = DENSE_RATIO_HIGH - DENSE_RATIO_LOW;
  return (
    PROSE_BYTES_PER_TOKEN -
    ((ratio - DENSE_RATIO_LOW) / span) * (PROSE_BYTES_PER_TOKEN - DENSE_BYTES_PER_TOKEN)
  );
}

export function estimateTokens(text: string): number {
  if (!text) return 0;
  const bpt = estimateBytesPerToken(text);
  return Math.ceil(utf8Encoder.encode(text).length / bpt);
}

/**
 * Exact client mirror of backend `format_feed_instructions_section` (`smartrss.llm.prompts`, GD-01).
 */
export function formatFeedInstructionsSection(
  curationInstructions: string,
  activeNotes: readonly string[] = [],
): string {
  const standing = curationInstructions.trim();
  const notes = activeNotes.map((n) => n.trim()).filter((n) => n.length > 0);
  if (standing && notes.length > 0) {
    const bulletBlock = notes.map((note) => `- ${note}`).join("\n");
    return `Standing instructions:\n${standing}\n\nActive feed notes:\n${bulletBlock}`;
  }
  if (standing) return standing;
  if (notes.length > 0) {
    const bulletBlock = notes.map((note) => `- ${note}`).join("\n");
    return `Active feed notes:\n${bulletBlock}`;
  }
  return "";
}

export function estimateEffectiveFeedInstructionsTokens(
  curationInstructions: string,
  activeNotes: readonly string[] = [],
): number {
  return estimateTokens(formatFeedInstructionsSection(curationInstructions, activeNotes));
}

export const DEFAULT_APP_SETTINGS: Omit<Required<SyncAppSettingsDTO>, "updated_at"> = {
  default_expiration_days: 30,
  backfill_cap: 10,
  default_poll_interval_minutes: 60,
  llm_paused: false,
  llm_quiet_hours_enabled: false,
  llm_quiet_hours_start: 9,
  llm_quiet_hours_end: 17,
  enrichment_schedule_mode: "continuous",
  enrichment_cron_expression: "0 */2 * * *",
  enrichment_window_minutes: 60,
  enrichment_timezone: "UTC",
  clustering_enabled: true,
  cluster_window_hours: 72,
  cluster_max_span_hours: 168,
  cluster_borderline_llm_enabled: true,
  cluster_model_thresholds: {},
  research_enabled: true,
  research_auto_heuristic_enabled: false,
  research_max_sources_per_item: 2,
  research_max_pdf_mb: 20,
  research_max_html_mb: 5,
  research_max_pdf_pages: 50,
  research_max_hops_cap: 1,
  research_timeout_seconds: 30,
  calibration_enabled: true,
  calibration_max_examples: 6,
  digest_highlight_tier: 4,
  digest_coverage_model_thresholds: {},
  audio_enabled: true,
  audio_retention_days: 14,
  audio_cache_max_gb: 20,
  audio_free_space_floor_gb: 5,
  audio_max_file_mb: 300,
  audio_max_duration_minutes: 240,
  audio_download_stall_seconds: 30,
  audio_download_wall_seconds: 600,
  audio_transcribe_wall_seconds: 900,
  audio_vad_enabled: true,
  audio_default_language: "en",
  audio_analytics_prefixes: [
    "chtbl.com/track/",
    "dts.podtrac.com/redirect.mp3/",
    "pdst.fm/e/",
    "op3.dev/e/",
    "pscrb.fm/rss/p/",
  ],
  audio_prefer_publisher_transcript: true,
  audio_publisher_transcript_min_words: 200,
  audio_transcript_window_pad_seconds: 10,
  audio_transcript_window_max_words: 900,
  audio_transcript_max_segments: 5000,
  audio_transcript_max_chars: 400000,
  digest_transcript_tiers: false,
  llm_chat_model: null,
  llm_num_ctx: null,
};

function normalizeAudioPolicy(policy: AudioPolicy | null | undefined): AudioPolicy {
  return {
    mode: policy?.mode === "off" ? "off" : "on_demand",
    language: policy?.language ?? null,
    keep_audio_days: policy?.keep_audio_days ?? null,
  };
}

function normalizeTranscriptSummary(
  dto: ItemTranscriptSummaryDTO | null | undefined,
): ItemTranscriptSummaryDTO | null {
  if (!dto) return null;
  return {
    has_transcript: Boolean(dto.has_transcript),
    source: dto.source ?? null,
    word_count: dto.word_count ?? null,
    language: dto.language ?? null,
    status: dto.status ?? "none",
    error_summary: dto.error_summary ?? null,
  };
}

export function normalizeItemTranscriptResponse(
  dto: ItemTranscriptResponse,
): ItemTranscriptResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    item_id: dto.item_id.toLowerCase(),
    model: dto.model ?? null,
    engine_build: dto.engine_build ?? null,
    vad_enabled: dto.vad_enabled ?? null,
    audio_duration_s: dto.audio_duration_s ?? null,
    transcribe_wall_ms: dto.transcribe_wall_ms ?? null,
    quality_flags: dto.quality_flags ?? [],
    created_at: toCanonicalIso(dto.created_at),
    segments: (dto.segments ?? []).map((seg) => ({
      start_ms: seg.start_ms,
      end_ms: seg.end_ms,
      text: seg.text,
      speaker: seg.speaker ?? null,
    })),
  };
}

function normalizeDigestCoverageMatch(dto: DigestCoverageMatchDTO): DigestCoverageMatchDTO {
  return {
    ...dto,
    item_id: dto.item_id.toLowerCase(),
    feed_id: dto.feed_id.toLowerCase(),
    similarity: dto.similarity ?? null,
  };
}

function normalizeDigestEntry(dto: DigestEntryDTO): DigestEntryDTO {
  return {
    ...dto,
    section: dto.section ?? null,
    source_excerpt: dto.source_excerpt ?? "",
    gist: dto.gist ?? null,
    relevance_tier: dto.relevance_tier ?? null,
    relevance_rationale: dto.relevance_rationale ?? null,
    links: dto.links ?? [],
    timestamp: dto.timestamp ?? null,
    timestamp_seconds: dto.timestamp_seconds ?? null,
    sponsored: Boolean(dto.sponsored),
    text_source: dto.text_source ?? "feed_html",
    gist_source: dto.gist_source ?? null,
    research_context: dto.research_context ?? null,
    research_sources: (dto.research_sources ?? []).map(normalizeResearchSource),
    also_in_feeds: (dto.also_in_feeds ?? []).map(normalizeDigestCoverageMatch),
  };
}

function normalizeResearchSource(dto: ResearchSourceDTO): ResearchSourceDTO {
  return {
    ...dto,
    id: dto.id ? dto.id.toLowerCase() : undefined,
    truncated: Boolean(dto.truncated),
    page_count: dto.page_count ?? null,
    content_bytes: dto.content_bytes ?? null,
    error_message: dto.error_message ?? null,
  };
}

export function normalizeItemResearchSources(
  dto: ItemResearchSourcesResponse,
): ItemResearchSourcesResponse {
  return {
    item_id: dto.item_id.toLowerCase(),
    inherited_from_item_id: dto.inherited_from_item_id
      ? dto.inherited_from_item_id.toLowerCase()
      : null,
    sources: (dto.sources ?? []).map((src) => ({
      ...normalizeResearchSource(src),
      hop_depth: src.hop_depth ?? 0,
      fetched_at: toCanonicalIsoOrNull(src.fetched_at),
      excerpt_chars: src.excerpt_chars ?? 0,
    })),
  };
}

function normalizeItemEnrichment(
  dto: ItemEnrichmentDTO | null | undefined,
): ItemEnrichmentDTO | null {
  if (!dto) return null;
  return {
    ...dto,
    inherited_from_item_id: dto.inherited_from_item_id
      ? dto.inherited_from_item_id.toLowerCase()
      : null,
    takeaways: dto.takeaways ?? [],
    digest_entries:
      dto.digest_entries != null ? dto.digest_entries.map(normalizeDigestEntry) : null,
    digest_teaser_kind: dto.digest_teaser_kind ?? null,
    calibration_examples_count: dto.calibration_examples_count ?? 0,
    error_summary: dto.error_summary ?? null,
    created_at: toCanonicalIsoOrNull(dto.created_at),
  };
}

function normalizeUserFeedback(dto: UserFeedbackDTO | null | undefined): UserFeedbackDTO | null {
  if (!dto) return null;
  return {
    ...dto,
    created_at: toCanonicalIso(dto.created_at),
  };
}

function normalizeActiveFeedInstructions(
  list: ActiveFeedInstructionDTO[] | undefined,
): ActiveFeedInstructionDTO[] {
  return (list ?? []).map((note) => ({
    ...note,
    id: note.id.toLowerCase(),
    created_at: toCanonicalIso(note.created_at),
  }));
}

export function toCanonicalIso(raw: string): string {
  const ms = Date.parse(raw);
  if (Number.isNaN(ms)) {
    throw new Error(`Invalid ISO timestamp: ${raw}`);
  }
  return new Date(ms).toISOString();
}

export function toCanonicalIsoOrNull(raw: string | null | undefined): string | null {
  if (raw == null) {
    return null;
  }
  return toCanonicalIso(raw);
}

function normalizeTimestampMap(map: Record<string, string> | undefined): Record<string, string> {
  const out: Record<string, string> = {};
  if (!map) {
    return out;
  }
  for (const [k, v] of Object.entries(map)) {
    out[k] = toCanonicalIso(v);
  }
  return out;
}

export function normalizeSyncCategory(dto: SyncCategoryDTO): SyncCategoryDTO {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    updated_at: toCanonicalIso(dto.updated_at),
  };
}

export function normalizeSyncFeed(dto: SyncFeedDTO): SyncFeedDTO {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    category_id: dto.category_id ? dto.category_id.toLowerCase() : null,
    content_kind: dto.content_kind ?? "article",
    suggested_content_kind: dto.suggested_content_kind ?? null,
    content_kind_suggestion_dismissed: Boolean(dto.content_kind_suggestion_dismissed),
    audio_policy: normalizeAudioPolicy(dto.audio_policy),
    active_feed_instructions: (dto.active_feed_instructions ?? []).map((note) => ({
      ...note,
      id: note.id.toLowerCase(),
      created_at: toCanonicalIso(note.created_at),
    })),
    field_updated_at: normalizeTimestampMap(dto.field_updated_at),
    updated_at: toCanonicalIso(dto.updated_at),
  };
}

export function normalizeSyncItem(dto: SyncItemDTO): SyncItemDTO {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    feed_id: dto.feed_id.toLowerCase(),
    cluster_id: dto.cluster_id ? dto.cluster_id.toLowerCase() : null,
    enclosure_url: dto.enclosure_url ?? null,
    enclosure_type: dto.enclosure_type ?? null,
    published_at: toCanonicalIsoOrNull(dto.published_at),
    fetched_at: toCanonicalIso(dto.fetched_at),
    read_at: toCanonicalIsoOrNull(dto.read_at),
    starred_at: toCanonicalIsoOrNull(dto.starred_at),
    expired_at: toCanonicalIsoOrNull(dto.expired_at),
    unexpired_at: toCanonicalIsoOrNull(dto.unexpired_at),
    read_state_updated_at: toCanonicalIso(dto.read_state_updated_at),
    starred_updated_at: toCanonicalIso(dto.starred_updated_at),
    updated_at: toCanonicalIso(dto.updated_at),
    enrichment: normalizeItemEnrichment(dto.enrichment),
    tags: dto.tags ?? [],
    research_sources: (dto.research_sources ?? []).map(normalizeResearchSource),
    user_feedback: dto.user_feedback
      ? {
          ...dto.user_feedback,
          created_at: toCanonicalIso(dto.user_feedback.created_at),
        }
      : null,
    transcript: normalizeTranscriptSummary(dto.transcript),
  };
}

export function normalizeSyncCluster(dto: SyncClusterDTO): SyncClusterDTO {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    representative_item_id: dto.representative_item_id
      ? dto.representative_item_id.toLowerCase()
      : null,
    last_seen_at: toCanonicalIso(dto.last_seen_at),
  };
}

export function normalizeSyncAppSettings(dto: SyncAppSettingsDTO): SyncAppSettingsDTO {
  return {
    ...DEFAULT_APP_SETTINGS,
    ...dto,
    llm_paused: dto.llm_paused ?? DEFAULT_APP_SETTINGS.llm_paused,
    llm_quiet_hours_enabled:
      dto.llm_quiet_hours_enabled ?? DEFAULT_APP_SETTINGS.llm_quiet_hours_enabled,
    llm_quiet_hours_start: dto.llm_quiet_hours_start ?? DEFAULT_APP_SETTINGS.llm_quiet_hours_start,
    llm_quiet_hours_end: dto.llm_quiet_hours_end ?? DEFAULT_APP_SETTINGS.llm_quiet_hours_end,
    enrichment_schedule_mode:
      dto.enrichment_schedule_mode ?? DEFAULT_APP_SETTINGS.enrichment_schedule_mode,
    enrichment_cron_expression:
      dto.enrichment_cron_expression ?? DEFAULT_APP_SETTINGS.enrichment_cron_expression,
    enrichment_window_minutes:
      dto.enrichment_window_minutes ?? DEFAULT_APP_SETTINGS.enrichment_window_minutes,
    enrichment_timezone: dto.enrichment_timezone ?? DEFAULT_APP_SETTINGS.enrichment_timezone,
    clustering_enabled: dto.clustering_enabled ?? DEFAULT_APP_SETTINGS.clustering_enabled,
    cluster_window_hours: dto.cluster_window_hours ?? DEFAULT_APP_SETTINGS.cluster_window_hours,
    cluster_max_span_hours:
      dto.cluster_max_span_hours ?? DEFAULT_APP_SETTINGS.cluster_max_span_hours,
    cluster_borderline_llm_enabled:
      dto.cluster_borderline_llm_enabled ?? DEFAULT_APP_SETTINGS.cluster_borderline_llm_enabled,
    cluster_model_thresholds:
      dto.cluster_model_thresholds ?? DEFAULT_APP_SETTINGS.cluster_model_thresholds,
    research_enabled: dto.research_enabled ?? DEFAULT_APP_SETTINGS.research_enabled,
    research_auto_heuristic_enabled:
      dto.research_auto_heuristic_enabled ?? DEFAULT_APP_SETTINGS.research_auto_heuristic_enabled,
    research_max_sources_per_item:
      dto.research_max_sources_per_item ?? DEFAULT_APP_SETTINGS.research_max_sources_per_item,
    research_max_pdf_mb: dto.research_max_pdf_mb ?? DEFAULT_APP_SETTINGS.research_max_pdf_mb,
    research_max_html_mb: dto.research_max_html_mb ?? DEFAULT_APP_SETTINGS.research_max_html_mb,
    research_max_pdf_pages:
      dto.research_max_pdf_pages ?? DEFAULT_APP_SETTINGS.research_max_pdf_pages,
    research_max_hops_cap: dto.research_max_hops_cap ?? DEFAULT_APP_SETTINGS.research_max_hops_cap,
    research_timeout_seconds:
      dto.research_timeout_seconds ?? DEFAULT_APP_SETTINGS.research_timeout_seconds,
    calibration_enabled: dto.calibration_enabled ?? DEFAULT_APP_SETTINGS.calibration_enabled,
    calibration_max_examples:
      dto.calibration_max_examples ?? DEFAULT_APP_SETTINGS.calibration_max_examples,
    digest_highlight_tier: dto.digest_highlight_tier ?? DEFAULT_APP_SETTINGS.digest_highlight_tier,
    digest_coverage_model_thresholds:
      dto.digest_coverage_model_thresholds ?? DEFAULT_APP_SETTINGS.digest_coverage_model_thresholds,
    audio_enabled: dto.audio_enabled ?? DEFAULT_APP_SETTINGS.audio_enabled,
    audio_retention_days: dto.audio_retention_days ?? DEFAULT_APP_SETTINGS.audio_retention_days,
    audio_cache_max_gb: dto.audio_cache_max_gb ?? DEFAULT_APP_SETTINGS.audio_cache_max_gb,
    audio_free_space_floor_gb:
      dto.audio_free_space_floor_gb ?? DEFAULT_APP_SETTINGS.audio_free_space_floor_gb,
    audio_max_file_mb: dto.audio_max_file_mb ?? DEFAULT_APP_SETTINGS.audio_max_file_mb,
    audio_max_duration_minutes:
      dto.audio_max_duration_minutes ?? DEFAULT_APP_SETTINGS.audio_max_duration_minutes,
    audio_download_stall_seconds:
      dto.audio_download_stall_seconds ?? DEFAULT_APP_SETTINGS.audio_download_stall_seconds,
    audio_download_wall_seconds:
      dto.audio_download_wall_seconds ?? DEFAULT_APP_SETTINGS.audio_download_wall_seconds,
    audio_transcribe_wall_seconds:
      dto.audio_transcribe_wall_seconds ?? DEFAULT_APP_SETTINGS.audio_transcribe_wall_seconds,
    audio_vad_enabled: dto.audio_vad_enabled ?? DEFAULT_APP_SETTINGS.audio_vad_enabled,
    audio_default_language:
      dto.audio_default_language ?? DEFAULT_APP_SETTINGS.audio_default_language,
    audio_analytics_prefixes:
      dto.audio_analytics_prefixes ?? DEFAULT_APP_SETTINGS.audio_analytics_prefixes,
    audio_prefer_publisher_transcript:
      dto.audio_prefer_publisher_transcript ??
      DEFAULT_APP_SETTINGS.audio_prefer_publisher_transcript,
    audio_publisher_transcript_min_words:
      dto.audio_publisher_transcript_min_words ??
      DEFAULT_APP_SETTINGS.audio_publisher_transcript_min_words,
    audio_transcript_window_pad_seconds:
      dto.audio_transcript_window_pad_seconds ??
      DEFAULT_APP_SETTINGS.audio_transcript_window_pad_seconds,
    audio_transcript_window_max_words:
      dto.audio_transcript_window_max_words ??
      DEFAULT_APP_SETTINGS.audio_transcript_window_max_words,
    audio_transcript_max_segments:
      dto.audio_transcript_max_segments ?? DEFAULT_APP_SETTINGS.audio_transcript_max_segments,
    audio_transcript_max_chars:
      dto.audio_transcript_max_chars ?? DEFAULT_APP_SETTINGS.audio_transcript_max_chars,
    digest_transcript_tiers:
      dto.digest_transcript_tiers ?? DEFAULT_APP_SETTINGS.digest_transcript_tiers,
    llm_chat_model: dto.llm_chat_model ?? DEFAULT_APP_SETTINGS.llm_chat_model,
    llm_num_ctx: dto.llm_num_ctx ?? DEFAULT_APP_SETTINGS.llm_num_ctx,
    updated_at: toCanonicalIso(dto.updated_at),
  };
}

export function normalizeBootstrapResponse(res: SyncBootstrapResponse): SyncBootstrapResponse {
  return {
    ...res,
    instance_epoch: res.instance_epoch.toLowerCase(),
    server_now: toCanonicalIso(res.server_now),
    categories: res.categories ? res.categories.map(normalizeSyncCategory) : null,
    feeds: res.feeds ? res.feeds.map(normalizeSyncFeed) : null,
    clusters: res.clusters ? res.clusters.map(normalizeSyncCluster) : null,
    app_settings: res.app_settings ? normalizeSyncAppSettings(res.app_settings) : null,
    items: res.items.map(normalizeSyncItem),
    next_cursor: res.next_cursor ? res.next_cursor.toLowerCase() : null,
  };
}

function normalizePullChange(change: SyncPullChange): SyncPullChange {
  const base = {
    ...change,
    entity_id: change.entity_id.toLowerCase(),
    changed_at: toCanonicalIso(change.changed_at),
  };
  if (change.op === "delete" || change.data == null) {
    return { ...base, data: null };
  }
  switch (change.entity_type) {
    case "category":
      return { ...base, data: normalizeSyncCategory(change.data as SyncCategoryDTO) };
    case "feed":
      return { ...base, data: normalizeSyncFeed(change.data as SyncFeedDTO) };
    case "item":
      return { ...base, data: normalizeSyncItem(change.data as SyncItemDTO) };
    case "cluster":
      return { ...base, data: normalizeSyncCluster(change.data as SyncClusterDTO) };
    case "app_settings":
      return { ...base, data: normalizeSyncAppSettings(change.data as SyncAppSettingsDTO) };
    default:
      return base;
  }
}

export function normalizePullResponse(res: SyncPullResponse): SyncPullResponse {
  return {
    ...res,
    instance_epoch: res.instance_epoch.toLowerCase(),
    server_now: toCanonicalIso(res.server_now),
    changes: res.changes.map(normalizePullChange),
  };
}

function normalizePushItemSnapshot(snap: SyncPushItemSnapshot): SyncPushItemSnapshot {
  return {
    ...snap,
    id: snap.id.toLowerCase(),
    ...(snap.cluster_id !== undefined
      ? { cluster_id: snap.cluster_id ? snap.cluster_id.toLowerCase() : null }
      : {}),
    read_at: toCanonicalIsoOrNull(snap.read_at),
    starred_at: toCanonicalIsoOrNull(snap.starred_at),
    expired_at: toCanonicalIsoOrNull(snap.expired_at),
    unexpired_at: toCanonicalIsoOrNull(snap.unexpired_at),
    read_state_updated_at: toCanonicalIso(snap.read_state_updated_at),
    starred_updated_at: toCanonicalIso(snap.starred_updated_at),
    ...(snap.user_feedback !== undefined
      ? { user_feedback: normalizeUserFeedback(snap.user_feedback) }
      : {}),
    updated_at: toCanonicalIso(snap.updated_at),
  };
}

function normalizePushFeedSnapshot(snap: SyncPushFeedSnapshot): SyncPushFeedSnapshot {
  return {
    ...snap,
    id: snap.id.toLowerCase(),
    category_id: snap.category_id ? snap.category_id.toLowerCase() : null,
    ...(snap.audio_policy !== undefined
      ? { audio_policy: normalizeAudioPolicy(snap.audio_policy) }
      : {}),
    ...(snap.active_feed_instructions !== undefined
      ? { active_feed_instructions: normalizeActiveFeedInstructions(snap.active_feed_instructions) }
      : {}),
    field_updated_at: normalizeTimestampMap(snap.field_updated_at),
    updated_at: toCanonicalIso(snap.updated_at),
  };
}

function normalizePushResult(result: SyncPushResult): SyncPushResult {
  const base = {
    ...result,
    client_mutation_id: result.client_mutation_id.toLowerCase(),
  };
  if (result.current_entity == null) {
    return base;
  }
  if (result.current_entity_type === "item") {
    return {
      ...base,
      current_entity: normalizePushItemSnapshot(result.current_entity as SyncPushItemSnapshot),
    };
  }
  if (result.current_entity_type === "feed") {
    return {
      ...base,
      current_entity: normalizePushFeedSnapshot(result.current_entity as SyncPushFeedSnapshot),
    };
  }
  return base;
}

export function normalizePushResponse(res: SyncPushResponse): SyncPushResponse {
  return {
    instance_epoch: res.instance_epoch.toLowerCase(),
    server_now: toCanonicalIso(res.server_now),
    results: res.results.map(normalizePushResult),
  };
}

export function normalizeSearchItem(dto: SearchItemDTO): SearchItemDTO {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    feed_id: dto.feed_id.toLowerCase(),
    cluster_id: dto.cluster_id ? dto.cluster_id.toLowerCase() : null,
    enclosure_url: dto.enclosure_url ?? null,
    enclosure_type: dto.enclosure_type ?? null,
    published_at: toCanonicalIsoOrNull(dto.published_at),
    fetched_at: toCanonicalIso(dto.fetched_at),
    read_at: toCanonicalIsoOrNull(dto.read_at),
    starred_at: toCanonicalIsoOrNull(dto.starred_at),
    expired_at: toCanonicalIsoOrNull(dto.expired_at),
    unexpired_at: toCanonicalIsoOrNull(dto.unexpired_at),
    read_state_updated_at: toCanonicalIso(dto.read_state_updated_at),
    starred_updated_at: toCanonicalIso(dto.starred_updated_at),
    updated_at: toCanonicalIso(dto.updated_at),
    enrichment: normalizeItemEnrichment(dto.enrichment),
    tags: dto.tags ?? [],
    research_sources: (dto.research_sources ?? []).map(normalizeResearchSource),
    user_feedback: normalizeUserFeedback(dto.user_feedback),
    transcript: normalizeTranscriptSummary(dto.transcript),
  };
}

export function normalizeSearchResponse(res: SearchResponse): SearchResponse {
  return {
    ...res,
    results: res.results.map((r) => ({
      ...r,
      item: normalizeSearchItem(r.item),
    })),
  };
}

export function normalizeFeedResponse(dto: FeedResponse): FeedResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    category_id: dto.category_id ? dto.category_id.toLowerCase() : null,
    content_kind: dto.content_kind ?? "article",
    suggested_content_kind: dto.suggested_content_kind ?? null,
    content_kind_suggestion_dismissed: Boolean(dto.content_kind_suggestion_dismissed),
    audio_policy: normalizeAudioPolicy(dto.audio_policy),
    active_feed_instructions: normalizeActiveFeedInstructions(dto.active_feed_instructions),
    last_fetched_at: toCanonicalIsoOrNull(dto.last_fetched_at),
    last_success_at: toCanonicalIsoOrNull(dto.last_success_at),
    next_fetch_at: toCanonicalIsoOrNull(dto.next_fetch_at),
    field_updated_at: normalizeTimestampMap(dto.field_updated_at),
    created_at: toCanonicalIso(dto.created_at),
    updated_at: toCanonicalIso(dto.updated_at),
  };
}

export function normalizeCategoryResponse(dto: CategoryResponse): CategoryResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    created_at: toCanonicalIso(dto.created_at),
    updated_at: toCanonicalIso(dto.updated_at),
  };
}

export function normalizeItemResponse(dto: ItemResponse): ItemResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    feed_id: dto.feed_id.toLowerCase(),
    enclosure_url: dto.enclosure_url ?? null,
    enclosure_type: dto.enclosure_type ?? null,
    published_at: toCanonicalIsoOrNull(dto.published_at),
    fetched_at: toCanonicalIso(dto.fetched_at),
    read_at: toCanonicalIsoOrNull(dto.read_at),
    starred_at: toCanonicalIsoOrNull(dto.starred_at),
    expired_at: toCanonicalIsoOrNull(dto.expired_at),
    read_state_updated_at: toCanonicalIso(dto.read_state_updated_at),
    starred_updated_at: toCanonicalIso(dto.starred_updated_at),
    unexpired_at: toCanonicalIsoOrNull(dto.unexpired_at),
    created_at: toCanonicalIso(dto.created_at),
    updated_at: toCanonicalIso(dto.updated_at),
  };
}

export function normalizeDeviceResponse(dto: DeviceResponse): DeviceResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    created_at: toCanonicalIso(dto.created_at),
    last_seen_at: toCanonicalIsoOrNull(dto.last_seen_at),
    revoked_at: toCanonicalIsoOrNull(dto.revoked_at),
  };
}

export function normalizePipelineRun(dto: PipelineRunResponse): PipelineRunResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    started_at: toCanonicalIso(dto.started_at),
    finished_at: toCanonicalIsoOrNull(dto.finished_at),
  };
}

export function normalizeSystemHealth(dto: SystemHealthResponse): SystemHealthResponse {
  return {
    ...dto,
    instance_epoch: dto.instance_epoch.toLowerCase(),
    recent_runs: dto.recent_runs.map(normalizePipelineRun),
    llm: dto.llm
      ? {
          ...dto.llm,
          checked_at: toCanonicalIso(dto.llm.checked_at),
          unavailable_since: toCanonicalIsoOrNull(dto.llm.unavailable_since),
          warnings: dto.llm.warnings ?? [],
        }
      : undefined,
    embedding: dto.embedding
      ? {
          ...dto.embedding,
          checked_at: toCanonicalIso(dto.embedding.checked_at),
          unavailable_since: toCanonicalIsoOrNull(dto.embedding.unavailable_since),
          warnings: dto.embedding.warnings ?? [],
        }
      : undefined,
    audio: dto.audio
      ? {
          ...dto.audio,
          checked_at: toCanonicalIso(dto.audio.checked_at),
          unavailable_since: toCanonicalIsoOrNull(dto.audio.unavailable_since),
          warnings: dto.audio.warnings ?? [],
          effective_config: dto.audio.effective_config ?? [],
        }
      : undefined,
  };
}

export function normalizeClusterDetail(dto: ClusterDetailResponse): ClusterDetailResponse {
  return {
    cluster: normalizeSyncCluster(dto.cluster),
    items: dto.items.map((m): ClusterMemberDTO => ({
      ...normalizeSyncItem(m),
      cluster_match_reason: m.cluster_match_reason ?? null,
      cluster_match_similarity: m.cluster_match_similarity ?? null,
      cluster_matched_at: toCanonicalIsoOrNull(m.cluster_matched_at),
    })),
  };
}

export function normalizeSystemMetrics(dto: SystemMetricsResponse): SystemMetricsResponse {
  return {
    ...dto,
    since: toCanonicalIso(dto.since),
    per_feed: dto.per_feed.map((f) => ({
      ...f,
      feed_id: f.feed_id.toLowerCase(),
    })),
    readiness_lag: dto.readiness_lag,
    llm_breakdown: dto.llm_breakdown?.map((row) => ({
      ...row,
      prompt_config_id: row.prompt_config_id ? row.prompt_config_id.toLowerCase() : null,
      user_prompt_config_id: row.user_prompt_config_id
        ? row.user_prompt_config_id.toLowerCase()
        : null,
    })),
  };
}

export function normalizeInterestProfile(dto: InterestProfileResponse): InterestProfileResponse {
  return {
    ...dto,
    created_at: toCanonicalIso(dto.created_at),
  };
}

export function normalizePromptConfig(dto: PromptConfigResponse): PromptConfigResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    created_at: toCanonicalIso(dto.created_at),
  };
}

export function normalizePromptConfigUpdate(
  dto: PromptConfigUpdateResponse,
): PromptConfigUpdateResponse {
  return {
    ...normalizePromptConfig(dto),
    warnings: dto.warnings ?? [],
  };
}

export function normalizePromptVersion(dto: PromptVersionResponse): PromptVersionResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    created_at: toCanonicalIso(dto.created_at),
  };
}

export function normalizeDeadLetterJob(dto: DeadLetterJobResponse): DeadLetterJobResponse {
  return {
    ...dto,
    feed_id: dto.feed_id ? dto.feed_id.toLowerCase() : null,
    item_id: dto.item_id ? dto.item_id.toLowerCase() : null,
    run_id: dto.run_id ? dto.run_id.toLowerCase() : null,
    finished_at: toCanonicalIsoOrNull(dto.finished_at),
    created_at: toCanonicalIso(dto.created_at),
  };
}

export function normalizeDeadLetterList(dto: DeadLetterListResponse): DeadLetterListResponse {
  return {
    ...dto,
    jobs: dto.jobs.map(normalizeDeadLetterJob),
  };
}

export function normalizeItemFeedbackResponse(dto: ItemFeedbackResponse): ItemFeedbackResponse {
  return {
    item_id: dto.item_id.toLowerCase(),
    event_id: dto.event_id.toLowerCase(),
    user_feedback: normalizeUserFeedback(dto.user_feedback),
  };
}

export function normalizeFeedbackEvent(dto: FeedbackEventResponse): FeedbackEventResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    target_id: dto.target_id.toLowerCase(),
    effective_ts: toCanonicalIso(dto.effective_ts),
    archived_at: toCanonicalIsoOrNull(dto.archived_at),
    created_at: toCanonicalIso(dto.created_at),
  };
}

export function normalizeFeedbackList(dto: FeedbackListResponse): FeedbackListResponse {
  return {
    ...dto,
    events: dto.events.map(normalizeFeedbackEvent),
  };
}

export function normalizeFeedInstructionDetail(
  dto: FeedInstructionDetailDTO,
): FeedInstructionDetailDTO {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    effective_ts: toCanonicalIso(dto.effective_ts),
    archived_at: toCanonicalIsoOrNull(dto.archived_at),
    created_at: toCanonicalIso(dto.created_at),
  };
}

export function normalizeFeedInstructionsList(
  dto: FeedInstructionsListResponse,
): FeedInstructionsListResponse {
  return {
    ...dto,
    feed_id: dto.feed_id.toLowerCase(),
    instructions: dto.instructions.map(normalizeFeedInstructionDetail),
  };
}

export function normalizeFeedInstructionArchiveResponse(
  dto: FeedInstructionArchiveResponse,
): FeedInstructionArchiveResponse {
  return {
    ...dto,
    id: dto.id.toLowerCase(),
    feed_id: dto.feed_id.toLowerCase(),
    archived_at: toCanonicalIso(dto.archived_at),
  };
}

export function normalizePromoteFeedInstructionsResponse(
  dto: PromoteFeedInstructionsResponse,
): PromoteFeedInstructionsResponse {
  return {
    ...dto,
    feed: normalizeFeedResponse(dto.feed),
  };
}
