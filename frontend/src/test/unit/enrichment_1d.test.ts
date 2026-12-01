/**
 * Unit tests for Milestone 1d frontend normalizers, token estimator & localSearch (1d-T14, W-15).
 */

import { describe, expect, it } from "vitest";
import {
  DEFAULT_APP_SETTINGS,
  estimateTokens,
  normalizeInterestProfile,
  normalizePromptConfig,
  normalizeSyncAppSettings,
  normalizeSyncItem,
  normalizeSystemHealth,
  normalizeSystemMetrics,
} from "../../api/normalize";
import { LocalSearchIndex } from "../../search/localSearch";
import { makeLocalItem } from "../fixtures/syncFactories";

describe("1d-T14 normalizers, token estimator & failed-enrichment localSearch", () => {
  it("estimates tokens conservatively via UTF-8 byte heuristic", () => {
    expect(estimateTokens("")).toBe(0);
    expect(estimateTokens("hello world")).toBe(Math.ceil(11 / 3.5));
    // Multi-byte UTF-8 characters (100% dense) use 2.0 bytes/token matching backend GD-01
    expect(estimateTokens("🚀🔥")).toBe(Math.ceil(8 / 2.0));
  });

  it("normalizes ItemEnrichment created_at to canonical UTC ISO and preserves error_summary", () => {
    const baseItem = {
      id: "11111111-1111-4111-8111-111111111111",
      feed_id: "22222222-2222-4222-8222-222222222222",
      cluster_id: null,
      raw_url: "https://example.com/1",
      canonical_url: "https://example.com/1",
      title: "Test",
      author: "Alice",
      published_at: "2026-11-28T10:00:00Z",
      fetched_at: "2026-11-28T10:00:00Z",
      raw_summary: "<p>Hi</p>",
      summary_truncated: false,
      lead_excerpt: "Hi",
      extraction_status: "ok" as const,
      state: "unread" as const,
      is_starred: false,
      read_at: null,
      starred_at: null,
      expired_at: null,
      unexpired_at: null,
      read_state_updated_at: "2026-11-28T10:00:00Z",
      starred_updated_at: "2026-11-28T10:00:00Z",
      ingest_sync_seq: 1,
      tags: ["postgresql"],
      research_sources: [],
      user_feedback: null,
      updated_at: "2026-11-28T10:00:00Z",
    };

    const completedItem = normalizeSyncItem({
      ...baseItem,
      enrichment: {
        model_name: "qwen3.5:35b-a3b-q8_0-ctx256k",
        tldr: "TLDR",
        takeaways: ["One", "Two"],
        depth_type: "deep-dive",
        relevance_tier: 5,
        relevance_rationale: "Good",
        research_context: null,
        status: "completed",
        error_summary: null,
        created_at: "2026-11-28T11:30:00+01:30",
      },
    });
    expect(completedItem.enrichment?.created_at).toBe("2026-11-28T10:00:00.000Z");
    expect(completedItem.enrichment?.status).toBe("completed");
    expect(completedItem.enrichment?.error_summary).toBeNull();
    expect(completedItem.tags).toEqual(["postgresql"]);

    const failedItem = normalizeSyncItem({
      ...baseItem,
      enrichment: {
        model_name: "qwen3.5:35b-a3b-q8_0-ctx256k",
        tldr: null,
        takeaways: [],
        depth_type: null,
        relevance_tier: null,
        relevance_rationale: null,
        research_context: null,
        status: "failed",
        error_summary: "EnrichmentParseError: invalid JSON",
        created_at: "2026-11-28T12:00:00Z",
      },
    });
    expect(failedItem.enrichment?.status).toBe("failed");
    expect(failedItem.enrichment?.error_summary).toBe("EnrichmentParseError: invalid JSON");

    const nullItem = normalizeSyncItem({ ...baseItem, enrichment: null });
    expect(nullItem.enrichment).toBeNull();
  });

  it("normalizes SyncAppSettings with all 8 1d fields and falls back safely for legacy rows", () => {
    const legacy = normalizeSyncAppSettings({
      default_expiration_days: 30,
      backfill_cap: 10,
      default_poll_interval_minutes: 60,
      updated_at: "2026-11-28T10:00:00Z",
    });
    expect(legacy.llm_paused).toBe(DEFAULT_APP_SETTINGS.llm_paused);
    expect(legacy.enrichment_schedule_mode).toBe("continuous");
    expect(legacy.enrichment_timezone).toBe("UTC");

    const full = normalizeSyncAppSettings({
      default_expiration_days: 14,
      backfill_cap: 20,
      default_poll_interval_minutes: 30,
      llm_paused: true,
      llm_quiet_hours_enabled: true,
      llm_quiet_hours_start: 22,
      llm_quiet_hours_end: 7,
      enrichment_schedule_mode: "cron_window",
      enrichment_cron_expression: "0 3 * * *",
      enrichment_window_minutes: 120,
      enrichment_timezone: "America/Denver",
      updated_at: "2026-11-28T12:00:00+02:00",
    });
    expect(full.llm_paused).toBe(true);
    expect(full.enrichment_schedule_mode).toBe("cron_window");
    expect(full.enrichment_timezone).toBe("America/Denver");
    expect(full.updated_at).toBe("2026-11-28T10:00:00.000Z");
  });

  it("normalizes SystemHealth (unavailable_since, breaker_open), SystemMetrics, InterestProfile & PromptConfig", () => {
    const health = normalizeSystemHealth({
      db: "ok",
      instance_epoch: "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
      current_seq: 42,
      queue_counts: { enrich_item: { queued: 5 } },
      dead_letter_count: 0,
      recent_runs: [],
      llm: {
        configured: true,
        runtime: "ollama",
        model_name: "qwen3.5:35b-a3b-q8_0-ctx256k",
        status: "unreachable",
        available_models_count: 0,
        checked_at: "2026-11-28T12:00:00+02:00",
        unavailable_since: "2026-11-28T11:00:00+02:00",
        breaker_open: true,
        error: "Connection refused",
        warnings: ["Server per-slot context (8192) is smaller than LLM_NUM_CTX (16384)."],
      },
    });
    expect(health.llm?.status).toBe("unreachable");
    expect(health.llm?.breaker_open).toBe(true);
    expect(health.llm?.unavailable_since).toBe("2026-11-28T09:00:00.000Z");
    expect(health.llm?.warnings).toEqual([
      "Server per-slot context (8192) is smaller than LLM_NUM_CTX (16384).",
    ]);

    const metrics = normalizeSystemMetrics({
      window: "24h",
      since: "2026-11-27T12:00:00+02:00",
      stages: [],
      per_feed: [],
      readiness_lag: { count: 4, p50_ms: 5200, p95_ms: 9100, avg_ms: 6100, max_ms: 9500 },
      llm_breakdown: [
        {
          model_name: "qwen3.5:35b-a3b-q8_0-ctx256k",
          prompt_config_id: "p1",
          user_prompt_config_id: "u1",
          calls: 10,
          ok_calls: 10,
          failed_calls: 0,
          truncated_calls: 1,
          avg_prompt_ms: 500,
          avg_gen_ms: 4800,
          avg_tokens_per_sec: 47.9,
          total_prompt_tokens: 7400,
          total_completion_tokens: 2300,
          parse_retry_rate: 0.0,
        },
      ],
    });
    expect(metrics.readiness_lag?.p50_ms).toBe(5200);
    expect(metrics.llm_breakdown).toHaveLength(1);
    expect(metrics.llm_breakdown?.[0]!.avg_tokens_per_sec).toBe(47.9);

    const profile = normalizeInterestProfile({
      version: 2,
      profile_markdown: "# Profile",
      estimated_tokens: 10,
      budget_tokens: 800,
      created_at: "2026-11-28T12:00:00+02:00",
    });
    expect(profile.created_at).toBe("2026-11-28T10:00:00.000Z");

    const prompt = normalizePromptConfig({
      id: "p1",
      name: "enrichment_system",
      version: 1,
      origin: "default",
      default_revision: "1d-v1",
      template_text: "Analyze article.",
      model_override: null,
      notes: "Seeded",
      created_at: "2026-11-28T12:00:00+02:00",
      estimated_tokens: 5,
      budget_tokens: 1200,
      has_newer_default: false,
      latest_default_version: 1,
      latest_default_template_text: "Analyze article.",
    });
    expect(prompt.created_at).toBe("2026-11-28T10:00:00.000Z");
  });

  it("searches tldr/takeaways/tags, filters by tag/depth/min_tier, and treats failed as unenriched (W-15)", () => {
    const idx = new LocalSearchIndex();
    const okItem = makeLocalItem({
      id: "44444444-4444-4444-8444-444444444401",
      feed_id: "f1",
      title: "Generic Title A",
      enrichment: {
        model_name: "qwen3.5",
        tldr: "HNSW graph indexing accelerates pgvector search.",
        takeaways: ["Multi-layer navigable small world graphs reduce distance ops."],
        depth_type: "deep-dive",
        relevance_tier: 5,
        relevance_rationale: "Core database systems",
        research_context: null,
        status: "completed",
        error_summary: null,
        created_at: "2026-11-28T10:00:00.000Z",
      },
      tags: ["pgvector", "databases"],
    });
    const failedItem = makeLocalItem({
      id: "44444444-4444-4444-8444-444444444402",
      feed_id: "f1",
      title: "Generic Title B",
      enrichment: {
        model_name: "qwen3.5",
        tldr: null,
        takeaways: [],
        depth_type: "deep-dive",
        relevance_tier: 5,
        relevance_rationale: null,
        research_context: null,
        status: "failed",
        error_summary: "EnrichmentParseError",
        created_at: "2026-11-28T10:00:00.000Z",
      },
      tags: ["pgvector"],
    });
    idx.rebuild([okItem, failedItem]);

    // Text match in tldr & takeaways
    expect(idx.search({ q: "HNSW" }).results.map((r) => r.item.id)).toEqual([okItem.id]);
    expect(idx.search({ q: "navigable" }).results.map((r) => r.item.id)).toEqual([okItem.id]);

    // Tag filter
    expect(idx.search({ q: "", tag: "databases" }).results.map((r) => r.item.id)).toEqual([
      okItem.id,
    ]);

    // Failed enrichment MUST be excluded by depth and min_tier filters (W-15)
    expect(idx.search({ q: "", depth: "deep-dive" }).results.map((r) => r.item.id)).toEqual([
      okItem.id,
    ]);
    expect(idx.search({ q: "", min_tier: 4 }).results.map((r) => r.item.id)).toEqual([okItem.id]);
  });
});
