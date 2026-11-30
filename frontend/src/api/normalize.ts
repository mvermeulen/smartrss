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
  FeedResponse,
  InterestProfileResponse,
  ItemResearchSourcesResponse,
  ItemResponse,
  PipelineRunResponse,
  PromptConfigResponse,
  PromptConfigUpdateResponse,
  PromptVersionResponse,
  SearchItemDTO,
  SearchResponse,
  SystemHealthResponse,
  SystemMetricsResponse,
} from "../types/api";
import type {
  ItemEnrichmentDTO,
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
} from "../types/sync";

const utf8Encoder = new TextEncoder();

export function estimateTokens(text: string): number {
  if (!text) return 0;
  return Math.ceil(utf8Encoder.encode(text).length / 3.5);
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
};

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
    error_summary: dto.error_summary ?? null,
    created_at: toCanonicalIsoOrNull(dto.created_at),
  };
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
    updated_at: toCanonicalIso(snap.updated_at),
  };
}

function normalizePushFeedSnapshot(snap: SyncPushFeedSnapshot): SyncPushFeedSnapshot {
  return {
    ...snap,
    id: snap.id.toLowerCase(),
    category_id: snap.category_id ? snap.category_id.toLowerCase() : null,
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
