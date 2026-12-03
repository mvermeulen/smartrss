import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import {
  normalizeSyncAppSettings,
  normalizeSyncFeed,
  normalizeSyncItem,
} from "../../api/normalize";
import { FeedManagerView } from "../../components/feeds/FeedManagerView";
import { ItemList, type DisplayListEntry } from "../../components/reader/ItemList";
import { ReadingPane } from "../../components/reader/ReadingPane";
import { CurationSettingsPanel } from "../../components/settings/CurationSettingsPanel";
import type { LocalItemRecord, OutboxRow } from "../../db/schema";
import { LocalSearchIndex } from "../../search/localSearch";
import { applyOutboxToFeed, mergeFeedSnapshotIntoBase } from "../../sync/reconciliation";
import type { DigestEntryDTO, SyncAppSettingsDTO, SyncFeedDTO } from "../../types/sync";

const NOW = "2026-12-02T12:00:00.000Z";

function makeFeed(overrides: Partial<SyncFeedDTO> = {}): SyncFeedDTO {
  return normalizeSyncFeed({
    id: "00000000-0000-4000-8000-000000000001",
    category_id: null,
    feed_url: "https://digest.example.net/feed",
    site_url: "https://digest.example.net",
    title: "Weekly Systems Digest",
    status: "active",
    health_state: "healthy",
    poll_interval_minutes: 60,
    consecutive_errors: 0,
    last_error: null,
    expiration_days_override: null,
    fetch_full_text: true,
    content_kind: "digest",
    suggested_content_kind: null,
    content_kind_suggestion_dismissed: false,
    research_policy: { enabled: false, fetch_pdfs: false, guidance: "", max_hops: 1 },
    curation_instructions: "",
    active_feed_instructions: [],
    config_version: 1,
    field_updated_at: {},
    updated_at: NOW,
    ...overrides,
  });
}

function makeDigestEntry(overrides: Partial<DigestEntryDTO> = {}): DigestEntryDTO {
  return {
    entry_id: "e1",
    ordinal: 0,
    section: "Systems",
    headline: "PostgreSQL 18 Async I/O Workers",
    source_excerpt: "Excerpt about io_uring workers.",
    gist: "Async I/O workers double cold scan speed.",
    relevance_tier: 5,
    relevance_rationale: "Core database systems topic.",
    links: [
      {
        url: "https://pg.example.org/async-io",
        canonical_url: "https://pg.example.org/async-io",
        domain: "pg.example.org",
        anchor: "Release Notes",
      },
    ],
    timestamp: null,
    timestamp_seconds: null,
    sponsored: false,
    text_source: "feed_html",
    gist_source: "digest_llm",
    research_context: null,
    research_sources: [],
    also_in_feeds: [],
    ...overrides,
  };
}

function makeItem(overrides: Partial<LocalItemRecord> = {}): LocalItemRecord {
  const base = normalizeSyncItem({
    id: "00000000-0000-4000-8000-000000000101",
    feed_id: "00000000-0000-4000-8000-000000000001",
    cluster_id: null,
    raw_url: "https://digest.example.net/p/issue-1",
    canonical_url: "https://digest.example.net/p/issue-1",
    title: "Systems Digest #42",
    author: "Editor",
    published_at: NOW,
    fetched_at: NOW,
    raw_summary: "<p>Raw summary html</p>",
    summary_truncated: false,
    lead_excerpt: "Digest lead excerpt",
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
    ingest_sync_seq: 10,
    enrichment: {
      status: "completed",
      tldr: "Issue 42 systems roundup.",
      takeaways: ["Async I/O", "NVMe caching"],
      depth_type: "news-brief",
      relevance_tier: 4,
      relevance_rationale: "Matches profile.",
      research_context: null,
      digest_entries: [makeDigestEntry()],
      digest_teaser_kind: null,
      created_at: NOW,
    },
    tags: ["systems"],
    research_sources: [],
    user_feedback: null,
    updated_at: NOW,
  });
  return {
    ...base,
    bootstrap_gen: 1,
    effective_date: base.published_at ?? base.fetched_at,
    starred_num: base.is_starred ? 1 : 0,
    ...overrides,
  };
}

function makeAppSettings(overrides: Partial<SyncAppSettingsDTO> = {}): SyncAppSettingsDTO {
  return normalizeSyncAppSettings({
    default_expiration_days: 30,
    backfill_cap: 10,
    default_poll_interval_minutes: 60,
    digest_highlight_tier: 4,
    digest_coverage_model_thresholds: { "nomic-embed-text:latest": 0.88 },
    updated_at: NOW,
    ...overrides,
  });
}

describe("1h-T15: Digest UI, Reconciliation (HD-06), LocalSearch, Discovery & Settings", () => {
  it("HD-06: applyOutboxToFeed mirrors revert-to-article LWW dismiss side-effect without mutating suggested_content_kind", () => {
    const base = makeFeed({
      content_kind: "digest",
      suggested_content_kind: "digest",
      content_kind_suggestion_dismissed: false,
      field_updated_at: {},
    });
    const outbox: OutboxRow[] = [
      {
        local_seq: 1,
        client_mutation_id: "m1",
        created_at: "2026-12-02T12:05:00.000Z",
        entity_key: `feed:${base.id}`,
        target_absent: false,
        captured_item_ids: null,
        display_label: "Feed",
        attempts: 0,
        last_error: null,
        payload: {
          type: "feed_set_field",
          client_mutation_id: "m1",
          client_timestamp: "2026-12-02T12:05:00.000Z",
          feed_id: base.id,
          field: "content_kind",
          value: "article",
        },
      },
    ];
    const overlay = applyOutboxToFeed(base, outbox);
    expect(overlay.content_kind).toBe("article");
    expect(overlay.content_kind_suggestion_dismissed).toBe(true);
    expect(overlay.field_updated_at.content_kind_suggestion_dismissed).toBe(
      "2026-12-02T12:05:00.000Z",
    );
    // Server-owned suggestion column is never mutated client-side
    expect(overlay.suggested_content_kind).toBe("digest");

    // Snapshot merge propagates 1h fields
    const merged = mergeFeedSnapshotIntoBase(base, {
      id: base.id,
      status: "active",
      category_id: null,
      expiration_days_override: null,
      content_kind: "podcast",
      suggested_content_kind: "podcast",
      content_kind_suggestion_dismissed: true,
      research_policy: base.research_policy,
      config_version: 2,
      field_updated_at: { content_kind: NOW },
      updated_at: NOW,
    });
    expect(merged.content_kind).toBe("podcast");
    expect(merged.content_kind_suggestion_dismissed).toBe(true);
  });

  it("LocalSearchIndex indexes non-sponsored digest entries and excludes sponsored text", () => {
    const idx = new LocalSearchIndex();
    const item = makeItem({
      enrichment: {
        status: "completed",
        tldr: "Roundup",
        takeaways: ["A", "B"],
        depth_type: "news-brief",
        relevance_tier: 4,
        relevance_rationale: "Good",
        research_context: null,
        digest_entries: [
          makeDigestEntry({
            entry_id: "ed1",
            headline: "QuasarStorage Raft Snapshotter",
            gist: "Zero-pause snapshots.",
            research_context: "Verified on NVMe cluster.",
            sponsored: false,
          }),
          makeDigestEntry({
            entry_id: "sp1",
            headline: "SponsoredSuperSecretAd",
            gist: "Buy now",
            sponsored: true,
          }),
        ],
        created_at: NOW,
      },
    });
    idx.rebuild([item]);

    const hit = idx.search({ q: "QuasarStorage" });
    expect(hit.total).toBe(1);
    const hitRc = idx.search({ q: "NVMe" });
    expect(hitRc.total).toBe(1);
    const missSponsor = idx.search({ q: "SponsoredSuperSecretAd" });
    expect(missSponsor.total).toBe(0);
  });

  it("ReadingPane Digest tab renders filters, teaser banners, live Dexie coverage hiding unsubscribed, podcast #t= & per-entry Dig Deeper", async () => {
    const activeFeed = makeFeed({
      id: "00000000-0000-4000-8000-000000000002",
      title: "Kernel Live Renamed",
      status: "active",
      content_kind: "article",
    });
    const unsubFeed = makeFeed({
      id: "00000000-0000-4000-8000-000000000003",
      title: "Old Unsubscribed Feed",
      status: "unsubscribed",
      content_kind: "article",
    });
    const podFeed = makeFeed({
      content_kind: "article",
      suggested_content_kind: "podcast",
      content_kind_suggestion_dismissed: false,
    });
    const feedsById = new Map<string, SyncFeedDTO>([
      [podFeed.id, podFeed],
      [activeFeed.id, activeFeed],
      [unsubFeed.id, unsubFeed],
    ]);

    const entries: DigestEntryDTO[] = [
      makeDigestEntry({
        entry_id: "e_high",
        headline: "High Priority Storage Engine",
        relevance_tier: 5,
        timestamp: "00:12:30",
        timestamp_seconds: 750,
        gist_source: "dig_deeper",
        research_context: "Primary paper verifies 2x throughput.",
        also_in_feeds: [
          {
            item_id: "00000000-0000-4000-8000-000000000901",
            feed_id: activeFeed.id,
            feed_title: "Stale Feed Title",
            item_title: "Kernel Article",
            match_type: "exact_url",
            similarity: null,
          },
          {
            item_id: "00000000-0000-4000-8000-000000000902",
            feed_id: unsubFeed.id,
            feed_title: "Old Unsubscribed Feed",
            item_title: "Should Be Hidden",
            match_type: "embedding",
            similarity: 0.91,
          },
        ],
      }),
      makeDigestEntry({
        entry_id: "e_low",
        ordinal: 1,
        headline: "Low Tier Link",
        relevance_tier: 2,
        links: [],
      }),
      makeDigestEntry({
        entry_id: "e_spon",
        ordinal: 2,
        headline: "Sponsor Promo Block",
        relevance_tier: null,
        sponsored: true,
      }),
    ];

    const item = makeItem({
      enrichment: {
        status: "completed",
        tldr: "Pod episode",
        takeaways: ["A", "B"],
        depth_type: "discussion",
        relevance_tier: 4,
        relevance_rationale: "Good",
        research_context: null,
        digest_entries: entries,
        digest_teaser_kind: "paid_paywall",
        created_at: NOW,
      },
    });

    const onSelectItemId = vi.fn();
    const onMutateFeedField = vi.fn();
    const triggerDigestEntryResearch = vi.fn().mockResolvedValue({
      item_id: item.id,
      entry_id: "e_high",
      job_id: 99,
      status: "queued",
      force_refetch: true,
    });
    const fakeClient = { triggerDigestEntryResearch } as unknown as SmartRSSApiClient;

    render(
      <ReadingPane
        item={item}
        isArchiveOnly={false}
        feed={podFeed}
        feedsById={feedsById}
        categories={[]}
        appSettings={makeAppSettings({ digest_highlight_tier: 4 })}
        isOnline={true}
        apiClient={fakeClient}
        onToggleRead={vi.fn()}
        onToggleStar={vi.fn()}
        onOpenExternal={vi.fn()}
        onMutateFeedField={onMutateFeedField}
        onSelectItemId={onSelectItemId}
      />,
    );

    // Defaults to Digest tab with paid_paywall banner & suggestion banner
    expect(screen.getByTestId("digest-tab-panel")).toBeInTheDocument();
    expect(screen.getByTestId("digest-teaser-paid-banner")).toHaveTextContent(
      "Paid post: only the teaser is available.",
    );
    expect(screen.getByTestId("feed-content-kind-suggestion-banner")).toBeInTheDocument();

    // Sponsored hidden by default; podcast #t= link & Grounded badge shown
    expect(screen.queryByTestId("digest-entry-card-e_spon")).not.toBeInTheDocument();
    expect(screen.getByTestId("digest-entry-grounded-badge-e_high")).toHaveTextContent(
      "Grounded from linked article",
    );
    const tsLink = screen.getByTestId("digest-entry-timestamp-e_high");
    expect(tsLink).toHaveAttribute("href", "https://cdn.example.net/ep42.mp3#t=750");

    // Live Dexie title used & unsubscribed feed pill hidden (HD-07)
    const alsoBtn = screen.getByTestId(
      "digest-also-in-e_high-00000000-0000-4000-8000-000000000901",
    );
    expect(alsoBtn).toHaveTextContent("Also in Kernel Live Renamed");
    expect(
      screen.queryByTestId("digest-also-in-e_high-00000000-0000-4000-8000-000000000902"),
    ).not.toBeInTheDocument();

    // Clicking "Also in ..." calls onSelectItemId
    fireEvent.click(alsoBtn);
    expect(onSelectItemId).toHaveBeenCalledWith("00000000-0000-4000-8000-000000000901");

    // Filter: Only highlighted hides e_low
    fireEvent.click(screen.getByTestId("digest-filter-highlighted"));
    expect(screen.queryByTestId("digest-entry-card-e_low")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("digest-filter-highlighted"));
    expect(screen.getByTestId("digest-entry-card-e_low")).toBeInTheDocument();

    // Filter: Hide stories already in my feeds hides e_high
    fireEvent.click(screen.getByTestId("digest-filter-hide-covered"));
    expect(screen.queryByTestId("digest-entry-card-e_high")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("digest-filter-hide-covered"));

    // Filter: Show sponsored reveals e_spon
    fireEvent.click(screen.getByTestId("digest-filter-show-sponsored"));
    expect(screen.getByTestId("digest-entry-card-e_spon")).toBeInTheDocument();

    // Per-entry Dig Deeper disabled when entry has 0 links, enabled when links > 0
    expect(screen.getByTestId("digest-entry-dig-deeper-e_low")).toBeDisabled();
    fireEvent.click(screen.getByTestId("digest-entry-dig-deeper-e_high"));
    await waitFor(() =>
      expect(triggerDigestEntryResearch).toHaveBeenCalledWith(item.id, "e_high", {
        force_refetch: true,
        include_pdfs: true,
      }),
    );

    // Suggestion Enable & Dismiss emit offline-capable mutations
    fireEvent.click(screen.getByTestId("accept-content-kind-suggestion-btn"));
    expect(onMutateFeedField).toHaveBeenCalledWith(podFeed, "content_kind", "podcast");
    fireEvent.click(screen.getByTestId("dismiss-content-kind-suggestion-btn"));
    expect(onMutateFeedField).toHaveBeenCalledWith(
      podFeed,
      "content_kind_suggestion_dismissed",
      true,
    );
  });

  it("ItemList renders compact digest story/highlight chip", () => {
    const feed = makeFeed();
    const item = makeItem({
      enrichment: {
        status: "completed",
        tldr: "Roundup",
        takeaways: ["A", "B"],
        depth_type: "news-brief",
        relevance_tier: 4,
        relevance_rationale: "Good",
        research_context: null,
        digest_entries: [
          makeDigestEntry({ entry_id: "a", relevance_tier: 5 }),
          makeDigestEntry({ entry_id: "b", relevance_tier: 3 }),
          makeDigestEntry({ entry_id: "c", sponsored: true, relevance_tier: null }),
        ],
        created_at: NOW,
      },
    });
    const entries: DisplayListEntry[] = [{ id: item.id, item, isArchiveOnly: false }];
    render(
      <ItemList
        scopeLabel="Unread"
        entries={entries}
        feedsById={new Map([[feed.id, feed]])}
        selectedId={null}
        onSelect={vi.fn()}
        onToggleStar={vi.fn()}
        sortKey="date"
        sortDir="desc"
        onToggleSort={vi.fn()}
        groupClusters={false}
        onToggleGroupClusters={vi.fn()}
        expandedClusterIds={new Set()}
        onToggleClusterExpanded={vi.fn()}
        onMarkClusterRead={vi.fn()}
        isSearchMode={false}
        searchError={null}
        searchLoading={false}
        canBulkRead={false}
        onTriggerBulkRead={vi.fn()}
        tierFilter={null}
        onTierFilterChange={vi.fn()}
        depthFilter={null}
        onDepthFilterChange={vi.fn()}
        tagFilter={null}
        onTagFilterChange={vi.fn()}
        hasEnrichedItems={true}
        digestHighlightTier={4}
      />,
    );
    expect(screen.getByTestId(`item-digest-chip-${item.id}`)).toHaveTextContent("2 stories · 1 ★");
  });

  it("FeedManagerView discovers feeds, handles 422 multi-candidate picker, and CurationSettingsPanel saves digest settings", async () => {
    const feed = makeFeed();
    const discoverFeeds = vi.fn().mockResolvedValue({
      input_url: "https://site.example.org",
      candidates: [
        {
          feed_url: "https://site.example.org/rss.xml",
          title: "Main Digest",
          feed_type: "rss",
          source: "html_link_alternate",
          platform: "substack",
          suggested_content_kind: "digest",
        },
        {
          feed_url: "https://site.example.org/pod.xml",
          title: "Podcast Feed",
          feed_type: "rss",
          source: "html_anchor",
          platform: null,
          suggested_content_kind: "podcast",
        },
      ],
    });
    const createFeed = vi.fn().mockRejectedValueOnce(
      new ApiHttpError(422, "Multiple feeds discovered", {
        code: "multiple_feeds_found",
        candidates: [
          {
            feed_url: "https://site.example.org/rss.xml",
            title: "Main Digest",
            feed_type: "rss",
            source: "html_link_alternate",
            platform: "substack",
            suggested_content_kind: "digest",
          },
        ],
      }),
    );
    const reprocessDigestFeed = vi.fn().mockResolvedValue({
      feed_id: feed.id,
      queued_extract: 2,
      queued_enrich: 1,
      skipped: 0,
    });
    const updateSettings = vi.fn().mockResolvedValue(makeAppSettings({ digest_highlight_tier: 5 }));
    const fakeClient = {
      listFeeds: vi.fn().mockResolvedValue([]),
      discoverFeeds,
      createFeed,
      reprocessDigestFeed,
      updateSettings,
      getInterestProfile: vi.fn().mockResolvedValue({
        version: 1,
        profile_markdown: "# Profile",
        estimated_tokens: 10,
        budget_tokens: 800,
        created_at: NOW,
      }),
      listPrompts: vi.fn().mockResolvedValue([]),
      listPromptVersions: vi.fn().mockResolvedValue([]),
      getFeedbackSummary: vi.fn().mockResolvedValue(null),
    } as unknown as SmartRSSApiClient;

    render(
      <FeedManagerView
        isOnline={true}
        apiClient={fakeClient}
        categories={[]}
        feeds={[feed]}
        appSettings={makeAppSettings()}
        onSyncAfterOnlineWrite={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    fireEvent.change(screen.getByTestId("add-feed-url-input"), {
      target: { value: "https://site.example.org" },
    });
    fireEvent.click(screen.getByTestId("discover-feed-btn"));
    await waitFor(() => expect(screen.getByTestId("discovered-candidate-0")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("discovered-candidate-0"));
    expect(screen.getByTestId("add-feed-url-input")).toHaveValue(
      "https://site.example.org/rss.xml",
    );
    expect(screen.getByTestId("add-feed-content-kind-select")).toHaveValue("digest");

    // Edit modal: Reprocess Recent as Digest
    fireEvent.click(screen.getByTestId(`edit-feed-btn-${feed.id}`));
    fireEvent.click(screen.getByTestId("reprocess-recent-digest-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("reprocess-digest-status")).toHaveTextContent(
        "Queued 2 extraction(s) and 1 digest enrichment(s)",
      ),
    );

    // Settings card: Digests & Podcasts
    render(
      <CurationSettingsPanel
        isOnline={true}
        apiClient={fakeClient}
        appSettings={makeAppSettings()}
        cachedInterestProfile={null}
        onSettingsUpdated={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    fireEvent.change(screen.getByTestId("digest-highlight-tier-input"), { target: { value: "5" } });
    fireEvent.change(screen.getByTestId("digest-coverage-threshold-input"), {
      target: { value: "0.90" },
    });
    fireEvent.click(screen.getByTestId("save-digest-settings-btn"));
    await waitFor(() =>
      expect(updateSettings).toHaveBeenCalledWith({
        digest_highlight_tier: 5,
        digest_coverage_model_thresholds: { "nomic-embed-text:latest": 0.9 },
      }),
    );
  });
});
