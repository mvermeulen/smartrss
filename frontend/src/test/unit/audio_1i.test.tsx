import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import Dexie from "dexie";
import { describe, expect, it, vi } from "vitest";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import {
  normalizeSyncAppSettings,
  normalizeSyncFeed,
  normalizeSyncItem,
} from "../../api/normalize";
import { DigestTabPanel } from "../../components/reader/DigestTabPanel";
import {
  TranscriptTabPanel,
  groupTranscriptParagraphs,
} from "../../components/reader/TranscriptTabPanel";
import { AudioSettingsPanel } from "../../components/settings/AudioSettingsPanel";
import {
  MAX_CLIENT_CACHED_TRANSCRIPTS,
  SmartRSSDB,
  buildTranscriptPlainText,
  clearAllLocalData,
  deleteCachedTranscripts,
  saveCachedTranscript,
  toCachedTranscriptRecord,
  type LocalItemRecord,
  type OutboxRow,
} from "../../db/schema";
import { LocalSearchIndex, MAX_CLIENT_SEARCH_TRANSCRIPT_CHARS } from "../../search/localSearch";
import {
  applyOutboxToFeed,
  humanizeRejectionReason,
  mergeFeedSnapshotIntoBase,
} from "../../sync/reconciliation";
import type { ItemTranscriptResponse } from "../../types/api";
import type { DigestEntryDTO, SyncAppSettingsDTO, SyncFeedDTO } from "../../types/sync";

const NOW = "2026-12-03T12:00:00.000Z";

function makeFeed(overrides: Partial<SyncFeedDTO> = {}): SyncFeedDTO {
  return normalizeSyncFeed({
    id: "00000000-0000-4000-8000-000000000101",
    category_id: null,
    feed_url: "https://pod.example.net/rss.xml",
    site_url: "https://pod.example.net",
    title: "Systems Engineering Podcast",
    status: "active",
    health_state: "healthy",
    poll_interval_minutes: 60,
    consecutive_errors: 0,
    last_error: null,
    expiration_days_override: null,
    fetch_full_text: true,
    content_kind: "podcast",
    suggested_content_kind: null,
    content_kind_suggestion_dismissed: false,
    research_policy: { enabled: false, fetch_pdfs: false, guidance: "", max_hops: 1 },
    audio_policy: { mode: "on_demand", language: null, keep_audio_days: null },
    curation_instructions: "",
    active_feed_instructions: [],
    config_version: 1,
    field_updated_at: {},
    updated_at: NOW,
    ...overrides,
  });
}

function makeItem(overrides: Partial<LocalItemRecord> = {}): LocalItemRecord {
  const base = normalizeSyncItem({
    id: "00000000-0000-4000-8000-000000000201",
    feed_id: "00000000-0000-4000-8000-000000000101",
    cluster_id: null,
    raw_url: "https://pod.example.net/ep-42",
    canonical_url: "https://pod.example.net/ep-42",
    title: "Ep 42: Kernel Sandboxing",
    author: "Host",
    published_at: NOW,
    fetched_at: NOW,
    raw_summary: "<p>Show notes intro.</p>",
    summary_truncated: false,
    lead_excerpt: "Show notes intro.",
    extraction_status: "ok",
    enclosure_url: "https://cdn.example.net/ep42.mp3",
    enclosure_type: "audio/mpeg",
    state: "unread",
    is_starred: false,
    read_at: null,
    starred_at: null,
    expired_at: null,
    unexpired_at: null,
    read_state_updated_at: NOW,
    starred_updated_at: NOW,
    ingest_sync_seq: 1,
    enrichment: null,
    tags: [],
    research_sources: [],
    transcript: {
      has_transcript: true,
      source: "local",
      word_count: 2500,
      language: "en",
      status: "ready",
      error_summary: null,
    },
    user_feedback: null,
    updated_at: NOW,
  });
  return { ...base, ...overrides } as LocalItemRecord;
}

function makeTranscriptResponse(
  itemId: string,
  overrides: Partial<ItemTranscriptResponse> = {},
): ItemTranscriptResponse {
  return {
    id: "00000000-0000-4000-8000-000000000301",
    item_id: itemId,
    source: "local",
    engine: "whisper.cpp",
    model: "large-v3-turbo-q8_0",
    engine_build: "2747e205",
    vad_enabled: true,
    language: "en",
    audio_duration_s: 1200,
    transcribe_wall_ms: 15000,
    word_count: 150,
    quality_flags: [],
    created_at: NOW,
    segments: [
      {
        start_ms: 0,
        end_ms: 10000,
        text: "Welcome to <script>alert('xss')</script> kernel sandboxing.",
        speaker: "Host",
      },
      {
        start_ms: 65000,
        end_ms: 75000,
        text: "Seccomp BPF blocks IPv4 and io_uring syscalls.",
        speaker: "Guest",
      },
    ],
    ...overrides,
  };
}

describe("Milestone 1i frontend (1i-T17)", () => {
  it("upgrades Dexie v1 -> v2 additively preserving v1 stores and enforces LRU-50 transcript eviction", async () => {
    const dbName = `smartrss_1i_upgrade_${Math.random().toString(36).slice(2)}`;
    // 1. Seed a v1-only database matching exact v1 schema
    const v1 = new Dexie(dbName);
    v1.version(1).stores({
      client_meta: "key",
      categories: "id, sort_order, name",
      feeds_base: "id",
      feeds: "id, category_id, status, health_state, title",
      clusters: "id, max_relevance_tier, last_seen_at",
      items_base: "id, bootstrap_gen",
      items:
        "id, feed_id, cluster_id, state, starred_num, fetched_at, published_at, effective_date, read_at, ingest_sync_seq, bootstrap_gen, [state+effective_date], [feed_id+state], [feed_id+effective_date], [starred_num+effective_date]",
      bootstrap_meta: "key",
      bootstrap_items: "id",
      outbox: "++local_seq, &client_mutation_id, entity_key",
      replay_journal: "client_mutation_id, acknowledged_at",
      failed_mutations: "client_mutation_id, failed_at",
      sync_notifications: "++id, created_at, dismissed",
    });
    await v1.open();
    await v1.table("feeds").put(makeFeed());
    await v1.table("items").put(makeItem());
    v1.close();

    // 2. Re-open via SmartRSSDB (v2) -> v1 data preserved + transcripts store active
    const db = new SmartRSSDB(dbName);
    try {
      await db.open();
      expect(await db.feeds.count()).toBe(1);
      expect(await db.items.count()).toBe(1);
      expect(await db.transcripts.count()).toBe(0);

      // 3. Insert MAX_CLIENT_CACHED_TRANSCRIPTS + 5 transcripts -> LRU evicts oldest 5
      const total = MAX_CLIENT_CACHED_TRANSCRIPTS + 5;
      for (let i = 0; i < total; i++) {
        const iid = `item-${String(i).padStart(3, "0")}`;
        const rec = toCachedTranscriptRecord(
          makeTranscriptResponse(iid),
          `2026-12-03T12:${String(Math.floor(i / 60)).padStart(2, "0")}:${String(i % 60).padStart(2, "0")}.000Z`,
        );
        await saveCachedTranscript(db, rec);
      }
      expect(await db.transcripts.count()).toBe(MAX_CLIENT_CACHED_TRANSCRIPTS);
      expect(await db.transcripts.get("item-000")).toBeUndefined();
      expect(await db.transcripts.get("item-004")).toBeUndefined();
      expect(await db.transcripts.get(`item-${String(total - 1).padStart(3, "0")}`)).toBeDefined();

      // 4. Explicit cascade delete and full clearAllLocalData
      const newestId = `item-${String(total - 1).padStart(3, "0")}`;
      await deleteCachedTranscripts(db, [newestId]);
      expect(await db.transcripts.get(newestId)).toBeUndefined();

      await clearAllLocalData(db);
      expect(await db.transcripts.count()).toBe(0);
    } finally {
      db.close();
      await Dexie.delete(dbName);
    }
  });

  it("indexes cached transcripts in MiniSearch with 100k char cap and has_transcript filter", () => {
    const idx = new LocalSearchIndex();
    const itemWithTr = makeItem({
      id: "item-tr",
      title: "Episode One",
    });
    const itemWithoutTr = makeItem({
      id: "item-no-tr",
      title: "Episode Two",
      transcript: null,
    });
    const hugeTranscript =
      "rarekernelkeyword " +
      "a".repeat(MAX_CLIENT_SEARCH_TRANSCRIPT_CHARS + 5000) +
      " tailbeyondcapword";
    idx.rebuild([itemWithTr, itemWithoutTr], new Map([["item-tr", hugeTranscript]]));
    expect(idx.cachedTranscriptCount).toBe(1);

    // Spoken keyword inside first 100k chars matches with snippet fallback
    const hits = idx.search({ q: "rarekernelkeyword" }).results;
    expect(hits.length).toBe(1);
    expect(hits[0]?.item.id).toBe("item-tr");
    expect(hits[0]?.snippet.flat().some((s) => s.text.includes("rarekernelkeyword"))).toBe(true);

    // Word past the 100k char cap is NOT indexed (memory bound enforced!)
    const tailHits = idx.search({ q: "tailbeyondcapword" }).results;
    expect(tailHits.length).toBe(0);

    // has_transcript filter
    const onlyTr = idx.search({ q: "Episode", has_transcript: true }).results;
    expect(onlyTr.map((h) => h.item.id)).toEqual(["item-tr"]);

    const onlyNoTr = idx.search({ q: "Episode", has_transcript: false }).results;
    expect(onlyNoTr.map((h) => h.item.id)).toEqual(["item-no-tr"]);
  });

  it("folds offline audio_policy.{mode,language,keep_audio_days} LWW mutations and humanizes above_ceiling", () => {
    const baseFeed = makeFeed({
      audio_policy: { mode: "on_demand", language: null, keep_audio_days: null },
      field_updated_at: {},
    });

    const outbox: OutboxRow[] = [
      {
        client_mutation_id: "m1",
        created_at: "2026-12-03T12:01:00.000Z",
        entity_key: `feed:${baseFeed.id}:audio_policy.mode`,
        target_absent: false,
        captured_item_ids: null,
        display_label: "Set audio mode",
        attempts: 0,
        last_error: null,
        payload: {
          client_mutation_id: "m1",
          type: "feed_set_field",
          feed_id: baseFeed.id,
          field: "audio_policy.mode",
          value: "off",
          client_timestamp: "2026-12-03T12:01:00.000Z",
        },
      },
      {
        client_mutation_id: "m2",
        created_at: "2026-12-03T12:01:01.000Z",
        entity_key: `feed:${baseFeed.id}:audio_policy.language`,
        target_absent: false,
        captured_item_ids: null,
        display_label: "Set audio language",
        attempts: 0,
        last_error: null,
        payload: {
          client_mutation_id: "m2",
          type: "feed_set_field",
          feed_id: baseFeed.id,
          field: "audio_policy.language",
          value: "fr",
          client_timestamp: "2026-12-03T12:01:01.000Z",
        },
      },
      {
        client_mutation_id: "m3",
        created_at: "2026-12-03T12:01:02.000Z",
        entity_key: `feed:${baseFeed.id}:audio_policy.keep_audio_days`,
        target_absent: false,
        captured_item_ids: null,
        display_label: "Set keep_audio_days",
        attempts: 0,
        last_error: null,
        payload: {
          client_mutation_id: "m3",
          type: "feed_set_field",
          feed_id: baseFeed.id,
          field: "audio_policy.keep_audio_days",
          value: 7,
          client_timestamp: "2026-12-03T12:01:02.000Z",
        },
      },
    ];

    const overlaid = applyOutboxToFeed(baseFeed, outbox);
    expect(overlaid.audio_policy).toEqual({
      mode: "off",
      language: "fr",
      keep_audio_days: 7,
    });

    // Resetting audio_policy fields back to on_demand / null also folds cleanly
    const resetOutbox: OutboxRow[] = [
      {
        client_mutation_id: "m4",
        created_at: "2026-12-03T12:04:00.000Z",
        entity_key: `feed:${baseFeed.id}:audio_policy.mode`,
        target_absent: false,
        captured_item_ids: null,
        display_label: "Reset audio mode",
        attempts: 0,
        last_error: null,
        payload: {
          client_mutation_id: "m4",
          type: "feed_set_field",
          feed_id: baseFeed.id,
          field: "audio_policy.mode",
          value: "on_demand",
          client_timestamp: "2026-12-03T12:04:00.000Z",
        },
      },
      {
        client_mutation_id: "m5",
        created_at: "2026-12-03T12:05:00.000Z",
        entity_key: `feed:${baseFeed.id}:audio_policy.language`,
        target_absent: false,
        captured_item_ids: null,
        display_label: "Reset audio language",
        attempts: 0,
        last_error: null,
        payload: {
          client_mutation_id: "m5",
          type: "feed_set_field",
          feed_id: baseFeed.id,
          field: "audio_policy.language",
          value: null,
          client_timestamp: "2026-12-03T12:05:00.000Z",
        },
      },
      {
        client_mutation_id: "m6",
        created_at: "2026-12-03T12:06:00.000Z",
        entity_key: `feed:${baseFeed.id}:audio_policy.keep_audio_days`,
        target_absent: false,
        captured_item_ids: null,
        display_label: "Reset keep_audio_days",
        attempts: 0,
        last_error: null,
        payload: {
          client_mutation_id: "m6",
          type: "feed_set_field",
          feed_id: baseFeed.id,
          field: "audio_policy.keep_audio_days",
          value: null,
          client_timestamp: "2026-12-03T12:06:00.000Z",
        },
      },
    ];
    const resetOverlaid = applyOutboxToFeed(
      { ...overlaid, audio_policy: undefined as unknown as SyncFeedDTO["audio_policy"] },
      resetOutbox,
    );
    expect(resetOverlaid.audio_policy).toEqual({
      mode: "on_demand",
      language: null,
      keep_audio_days: null,
    });

    const serverSnap = makeFeed({
      audio_policy: { mode: "on_demand", language: "en", keep_audio_days: 14 },
      field_updated_at: { "audio_policy.mode": "2026-12-03T12:05:00.000Z" },
    });
    const merged = mergeFeedSnapshotIntoBase(baseFeed, serverSnap);
    expect(merged.audio_policy?.language).toBe("en");
    expect(merged.audio_policy?.keep_audio_days).toBe(14);

    // Server snapshot omitting audio_policy preserves existing audio_policy
    const snapWithoutAudio = { ...serverSnap };
    delete (snapWithoutAudio as { audio_policy?: unknown }).audio_policy;
    const mergedKeep = mergeFeedSnapshotIntoBase(merged, snapWithoutAudio);
    expect(mergedKeep.audio_policy?.language).toBe("en");

    expect(humanizeRejectionReason("above_ceiling").toLowerCase()).toContain("ceiling");
  });

  it("renders TranscriptTabPanel safely as plain text with #t= links, quality flags & detached fallback", async () => {
    const dbName = `smartrss_1i_tr_panel_${Math.random().toString(36).slice(2)}`;
    const db = new SmartRSSDB(dbName);
    await db.open();
    try {
      const item = makeItem();
      const tr = makeTranscriptResponse(item.id, {
        quality_flags: ["repeated_segment_loop", "truncated"],
      });
      const paras = groupTranscriptParagraphs(tr.segments, "local");
      expect(paras.length).toBe(2);
      expect(buildTranscriptPlainText(tr.segments)).toContain("Seccomp BPF");

      const mockApi = {
        getItemTranscript: vi.fn().mockResolvedValue(tr),
      } as unknown as SmartRSSApiClient;
      const onCached = vi.fn();

      const { container } = render(
        <TranscriptTabPanel
          itemId={item.id}
          enclosureUrl={item.enclosure_url}
          summary={item.transcript}
          isOnline={true}
          apiClient={mockApi}
          db={db}
          onTranscriptCached={onCached}
        />,
      );

      await waitFor(() => {
        expect(container.textContent).toContain("Seccomp BPF blocks IPv4");
      });
      expect(onCached).toHaveBeenCalled();
      // XSS payload must NOT become an executed <script> element
      expect(container.querySelectorAll("script").length).toBe(0);
      expect(container.textContent).toContain("<script>alert('xss')</script>");
      // Clickable #t= external link with safe rel
      const tsLink = container.querySelector(
        'a[href*="ep42.mp3#t=65"]',
      ) as HTMLAnchorElement | null;
      expect(tsLink).not.toBeNull();
      expect(tsLink?.rel).toContain("noopener");
      // Quality flags banner rendered
      expect(container.textContent).toMatch(/repeated/i);
      expect(container.textContent).toMatch(/truncated/i);
      // Provenance footer rendered
      expect(container.textContent).toContain("whisper.cpp");

      // Detached fallback for a DIFFERENT item whose transcript is not cached locally
      const { container: c3 } = render(
        <TranscriptTabPanel
          itemId="00000000-0000-4000-8000-000000000999"
          enclosureUrl="https://cdn.example.net/ep999.mp3"
          summary={item.transcript}
          isOnline={false}
          apiClient={null}
          db={db}
        />,
      );
      await waitFor(() => {
        expect(c3.textContent).toMatch(/connect to home LAN/i);
      });
    } finally {
      db.close();
      await Dexie.delete(dbName);
    }
  });

  it("renders DigestTabPanel Audio transcript badge and 0-link podcast Dig Deeper", async () => {
    const entry: DigestEntryDTO = {
      entry_id: "e1",
      ordinal: 0,
      section: "Topics",
      headline: "Zero-Link Spoken Chapter",
      source_excerpt: "Short show notes.",
      gist: "Grounded from episode transcript.",
      relevance_tier: 5,
      relevance_rationale: "Deep dive.",
      links: [],
      timestamp: "02:30",
      timestamp_seconds: 150,
      sponsored: false,
      text_source: "transcript",
      gist_source: "transcript",
      research_context: null,
      research_sources: [],
      also_in_feeds: [],
    };
    const triggerDigestEntryResearch = vi.fn().mockResolvedValue({
      item_id: "item-1",
      entry_id: "e1",
      status: "queued",
      job_id: 10,
      transcription_triggered: true,
      publisher_transcript_used: false,
    });
    const mockApi = {
      triggerDigestEntryResearch,
    } as unknown as SmartRSSApiClient;

    render(
      <DigestTabPanel
        itemId="item-1"
        externalHref="https://pod.example.net/ep-42"
        enclosureUrl="https://cdn.example.net/ep42.mp3"
        entries={[entry]}
        teaserKind={null}
        highlightTier={4}
        isOnline={true}
        researchDisabledGlobally={false}
        audioEligible={true}
        hasTranscript={false}
        apiClient={mockApi}
      />,
    );
    expect(screen.getByText(/Audio transcript/i)).toBeTruthy();
    const digBtn = screen.getByRole("button", { name: /Dig Deeper/i });
    expect((digBtn as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(digBtn);
    await waitFor(() => {
      expect(triggerDigestEntryResearch).toHaveBeenCalled();
      expect(screen.getByTestId("digest-entry-toast-e1").textContent).toMatch(/Transcription/i);
    });
  });

  it("renders AudioSettingsPanel with provenance pills, eval note & surfaces 422 ceiling error", async () => {
    const settings: SyncAppSettingsDTO = normalizeSyncAppSettings({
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
      updated_at: NOW,
    });

    const mockApi = {
      getSettings: vi.fn().mockResolvedValue({
        ...settings,
        effective_audio_config: [
          {
            key: "audio_max_file_mb",
            value: 300,
            default: 300,
            min: 10,
            max: 2048,
            ceiling: 500,
            ceiling_env: "AUDIO_CEILING_MAX_FILE_MB",
            level: 2,
            source: "env_ceiling",
          },
        ],
      }),
      updateSettings: vi
        .fn()
        .mockRejectedValue(
          new ApiHttpError(422, "audio_max_file_mb (600) exceeds AUDIO_CEILING_MAX_FILE_MB (500)"),
        ),
    } as unknown as SmartRSSApiClient;

    render(
      <AudioSettingsPanel
        apiClient={mockApi}
        appSettings={settings}
        isOnline={true}
        onSettingsUpdated={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    expect(screen.getByText(/smartrss eval digest-run/i)).toBeTruthy();
    await waitFor(() => {
      expect(screen.getByText(/AUDIO_CEILING_MAX_FILE_MB/i)).toBeTruthy();
      expect(screen.getByTestId("audio-provenance-audio_max_file_mb").textContent).toBe(
        "env_ceiling",
      );
    });

    const saveBtn = screen.getByRole("button", { name: /Save audio settings/i });
    fireEvent.click(saveBtn);
    await waitFor(() => {
      expect(screen.getByText(/exceeds AUDIO_CEILING_MAX_FILE_MB/i)).toBeTruthy();
    });
  });
});
