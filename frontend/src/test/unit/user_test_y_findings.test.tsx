import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SmartRSSApiClient } from "../../api/client";
import { FeedManagerView } from "../../components/feeds/FeedManagerView";
import {
  describeDeferredPoll,
  formatRelativePollTime,
  isPollDeferred,
} from "../../components/feeds/feedSchedule";
import { SystemHealthView } from "../../components/health/SystemHealthView";
import { ItemList } from "../../components/reader/ItemList";
import { DEFAULT_SYNC_META, DEFAULT_UI_PREFS, getUiPrefs, setUiPrefs } from "../../db/clientMeta";
import { SmartRSSDB } from "../../db/schema";
import { buildGroupedEntries } from "../../reader/clusterGrouping";
import { filterItemsForScope } from "../../reader/itemFilter";
import type { FeedResponse, FeedUpdateRequest } from "../../types/api";
import type { SyncClusterDTO } from "../../types/sync";
import { makeCategory, makeFeed, makeLocalItem } from "../fixtures/syncFactories";

afterEach(() => {
  cleanup();
});

function makeFeedResponse(overrides: Partial<FeedResponse> = {}): FeedResponse {
  const base = makeFeed();
  return {
    id: base.id,
    category_id: base.category_id,
    feed_url: base.feed_url,
    site_url: base.site_url,
    title: base.title,
    status: base.status,
    health_state: base.health_state,
    poll_interval_minutes: base.poll_interval_minutes,
    last_fetched_at: null,
    last_success_at: null,
    next_fetch_at: null,
    consecutive_errors: 0,
    last_error: null,
    initial_backfill_done: true,
    expiration_days_override: null,
    fetch_full_text: true,
    research_policy: base.research_policy,
    curation_instructions: "",
    config_version: 1,
    field_updated_at: {},
    created_at: base.updated_at,
    updated_at: base.updated_at,
    ...overrides,
  };
}

describe("Y-03: Edit feed category from Feeds tab with diff-only PATCH", () => {
  it("test_y03_edit_feed_category_diff_only_patch_and_table_column", async () => {
    const catNews = makeCategory({ id: "cat-news", name: "News", sort_order: 0 });
    const catTech = makeCategory({ id: "cat-tech", name: "Tech", sort_order: 1 });
    const feedBbc = makeFeed({
      id: "feed-bbc",
      title: "BBC News",
      category_id: null,
      feed_url: "https://feeds.bbci.co.uk/news/rss.xml",
    });
    const feedLwn = makeFeed({
      id: "feed-lwn",
      title: "LWN",
      category_id: "cat-tech",
      feed_url: "https://lwn.net/headlines/rss",
    });

    const patches: Array<{ id: string; body: FeedUpdateRequest }> = [];
    const apiClient = {
      listFeeds: vi.fn().mockResolvedValue([]),
      updateFeed: vi.fn(async (id: string, body: FeedUpdateRequest) => {
        patches.push({ id, body });
        return makeFeedResponse({ id });
      }),
    } as unknown as SmartRSSApiClient;

    const onSyncAfterOnlineWrite = vi.fn().mockResolvedValue(undefined);

    render(
      <FeedManagerView
        isOnline={true}
        apiClient={apiClient}
        categories={[catNews, catTech]}
        feeds={[feedBbc, feedLwn]}
        onSyncAfterOnlineWrite={onSyncAfterOnlineWrite}
      />,
    );

    // Table shows current category for each feed
    const rows = screen.getAllByRole("row");
    const bbcRow = rows.find((r) => r.textContent?.includes("BBC News"));
    const lwnRow = rows.find((r) => r.textContent?.includes("LWN"));
    expect(bbcRow?.textContent).toContain("Uncategorized");
    expect(lwnRow?.textContent).toContain("Tech");

    // 1. Edit ONLY category on BBC (null -> cat-news): sends ONLY { category_id }
    fireEvent.click(screen.getByTestId("edit-feed-btn-feed-bbc"));
    const catSelect = screen.getByTestId("edit-feed-category-select") as HTMLSelectElement;
    expect(catSelect.value).toBe("");
    fireEvent.change(catSelect, { target: { value: "cat-news" } });
    fireEvent.click(screen.getByTestId("save-feed-edit-btn"));

    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ id: "feed-bbc", body: { category_id: "cat-news" } });
    expect(Object.keys(patches[0]!.body)).toEqual(["category_id"]);

    // 2. Edit ONLY category on LWN (cat-tech -> Uncategorized/null): sends ONLY { category_id: null }
    fireEvent.click(screen.getByTestId("edit-feed-btn-feed-lwn"));
    const lwnCatSelect = screen.getByTestId("edit-feed-category-select") as HTMLSelectElement;
    expect(lwnCatSelect.value).toBe("cat-tech");
    fireEvent.change(lwnCatSelect, { target: { value: "" } });
    fireEvent.click(screen.getByTestId("save-feed-edit-btn"));

    await waitFor(() => expect(patches).toHaveLength(2));
    expect(patches[1]).toEqual({ id: "feed-lwn", body: { category_id: null } });

    // 3. Edit ONLY title on LWN: does NOT send category_id (U-21 diff-only PATCH)
    fireEvent.click(screen.getByTestId("edit-feed-btn-feed-lwn"));
    fireEvent.change(screen.getByTestId("edit-feed-title-input"), {
      target: { value: "LWN Weekly" },
    });
    fireEvent.click(screen.getByTestId("save-feed-edit-btn"));

    await waitFor(() => expect(patches).toHaveLength(3));
    expect(patches[2]).toEqual({ id: "feed-lwn", body: { title: "LWN Weekly" } });
    expect("category_id" in patches[2]!.body).toBe(false);
  });
});

describe("Y-04: Read-state filter in Category & Feed views", () => {
  it("test_y04_category_and_feed_read_state_filter_predicate_and_grouping", () => {
    expect(DEFAULT_UI_PREFS.scope_read_filter).toBe("all");

    const feedNews1 = makeFeed({ id: "f-news-1", category_id: "cat-news", status: "active" });
    const feedNewsUnsub = makeFeed({
      id: "f-news-unsub",
      category_id: "cat-news",
      status: "unsubscribed",
    });
    const feedTech = makeFeed({ id: "f-tech", category_id: "cat-tech", status: "active" });

    const feedCategoryMap = new Map<string, string | null>([
      [feedNews1.id, feedNews1.category_id],
      [feedNewsUnsub.id, feedNewsUnsub.category_id],
      [feedTech.id, feedTech.category_id],
    ]);
    const unsubscribedFeedIds = new Set<string>([feedNewsUnsub.id]);
    const feedsById = new Map([
      [feedNews1.id, feedNews1],
      [feedNewsUnsub.id, feedNewsUnsub],
      [feedTech.id, feedTech],
    ]);

    const itemUnread = makeLocalItem({
      id: "it-unread",
      feed_id: feedNews1.id,
      cluster_id: "cl-mixed",
      state: "unread",
      is_starred: false,
    });
    const itemRead = makeLocalItem({
      id: "it-read",
      feed_id: feedNews1.id,
      cluster_id: "cl-mixed",
      state: "read",
      is_starred: true,
    });
    const itemAllReadCluster = makeLocalItem({
      id: "it-read-only",
      feed_id: feedNews1.id,
      cluster_id: "cl-read-only",
      state: "read",
      is_starred: false,
    });
    const itemUnsubUnread = makeLocalItem({
      id: "it-unsub",
      feed_id: feedNewsUnsub.id,
      state: "unread",
      is_starred: false,
    });
    const itemOtherCat = makeLocalItem({
      id: "it-tech",
      feed_id: feedTech.id,
      state: "unread",
      is_starred: false,
    });

    const allItems = [itemUnread, itemRead, itemAllReadCluster, itemUnsubUnread, itemOtherCat];

    // Category scope + Unread: only unread items from subscribed feeds in that category
    const catUnread = filterItemsForScope({
      items: allItems,
      scope: { kind: "category", categoryId: "cat-news" },
      scopeReadFilter: "unread",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap,
      unsubscribedFeedIds,
    });
    expect(catUnread.map((i) => i.id)).toEqual(["it-unread"]);

    // Grouped cluster view hides all-read clusters and shows only unread members of mixed clusters
    const clustersById = new Map<string, SyncClusterDTO>([
      [
        "cl-mixed",
        {
          id: "cl-mixed",
          representative_item_id: "it-unread",
          title: "Mixed Story",
          max_relevance_tier: null,
          item_count: 2,
          last_seen_at: itemUnread.fetched_at,
        },
      ],
      [
        "cl-read-only",
        {
          id: "cl-read-only",
          representative_item_id: "it-read-only",
          title: "Read Story",
          max_relevance_tier: null,
          item_count: 2,
          last_seen_at: itemAllReadCluster.fetched_at,
        },
      ],
    ]);
    const grouped = buildGroupedEntries({
      items: catUnread,
      allItems,
      clustersById,
      feedsById,
      sortKey: "date",
      sortDir: "desc",
      grouped: true,
    });
    expect(grouped).toHaveLength(1);
    expect(grouped[0]!.clusterId).toBe("cl-mixed");
    expect(grouped[0]!.members.map((m) => m.id)).toEqual(["it-unread"]);

    // Category scope + All: shows all working-set items in subscribed feeds of that category
    const catAll = filterItemsForScope({
      items: allItems,
      scope: { kind: "category", categoryId: "cat-news" },
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap,
      unsubscribedFeedIds,
    });
    expect(catAll.map((i) => i.id)).toEqual(["it-unread", "it-read", "it-read-only"]);

    // Feed scope + Unread (Y-04-F1): shows only unread items in that feed
    const feedUnread = filterItemsForScope({
      items: allItems,
      scope: { kind: "feed", feedId: feedNews1.id },
      scopeReadFilter: "unread",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap,
      unsubscribedFeedIds,
    });
    expect(feedUnread.map((i) => i.id)).toEqual(["it-unread"]);

    // Feed scope + Starred: shows only starred items in that feed
    const feedStarred = filterItemsForScope({
      items: allItems,
      scope: { kind: "feed", feedId: feedNews1.id },
      scopeReadFilter: "starred",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap,
      unsubscribedFeedIds,
    });
    expect(feedStarred.map((i) => i.id)).toEqual(["it-read"]);
  });

  it("test_y04_read_state_filter_visible_without_enrichment_and_persists", async () => {
    const db = new SmartRSSDB(`smartrss-y04-${Date.now()}-${Math.random()}`);
    try {
      expect((await getUiPrefs(db)).scope_read_filter).toBe("all");
      await setUiPrefs(db, { ...DEFAULT_UI_PREFS, scope_read_filter: "unread" });
      expect((await getUiPrefs(db)).scope_read_filter).toBe("unread");
    } finally {
      db.close();
      await db.delete();
    }

    const onReadStateChange = vi.fn();
    const { rerender } = render(
      <ItemList
        scopeLabel="News"
        entries={[]}
        feedsById={new Map()}
        selectedId={null}
        onSelect={vi.fn()}
        onToggleStar={vi.fn()}
        sortKey="date"
        sortDir="desc"
        onToggleSort={vi.fn()}
        groupClusters={true}
        onToggleGroupClusters={vi.fn()}
        expandedClusterIds={new Set()}
        onToggleClusterExpanded={vi.fn()}
        onMarkClusterRead={vi.fn()}
        isSearchMode={false}
        searchError={null}
        searchLoading={false}
        canBulkRead={true}
        onTriggerBulkRead={vi.fn()}
        tierFilter={null}
        onTierFilterChange={vi.fn()}
        depthFilter={null}
        onDepthFilterChange={vi.fn()}
        tagFilter={null}
        onTagFilterChange={vi.fn()}
        hasEnrichedItems={false}
        showReadStateFilter={true}
        readStateFilter="all"
        onReadStateFilterChange={onReadStateChange}
      />,
    );

    // Visible even with hasEnrichedItems={false}
    const select = screen.getByTestId("scope-read-filter-select") as HTMLSelectElement;
    expect(select.value).toBe("all");
    fireEvent.change(select, { target: { value: "unread" } });
    expect(onReadStateChange).toHaveBeenCalledWith("unread");

    // Hidden on smart scopes (showReadStateFilter={false})
    rerender(
      <ItemList
        scopeLabel="Unread"
        entries={[]}
        feedsById={new Map()}
        selectedId={null}
        onSelect={vi.fn()}
        onToggleStar={vi.fn()}
        sortKey="date"
        sortDir="desc"
        onToggleSort={vi.fn()}
        groupClusters={true}
        onToggleGroupClusters={vi.fn()}
        expandedClusterIds={new Set()}
        onToggleClusterExpanded={vi.fn()}
        onMarkClusterRead={vi.fn()}
        isSearchMode={false}
        searchError={null}
        searchLoading={false}
        canBulkRead={true}
        onTriggerBulkRead={vi.fn()}
        tierFilter={null}
        onTierFilterChange={vi.fn()}
        depthFilter={null}
        onDepthFilterChange={vi.fn()}
        tagFilter={null}
        onTagFilterChange={vi.fn()}
        hasEnrichedItems={false}
        showReadStateFilter={false}
        readStateFilter="all"
        onReadStateFilterChange={onReadStateChange}
      />,
    );
    expect(screen.queryByTestId("scope-read-filter-select")).toBeNull();
  });
});

describe("Y-07 (Option 1): Feed tables show Last polled, Next poll, and deferred indicator", () => {
  it("test_y07_feed_schedule_helpers_and_deferred_flag_in_both_tables", async () => {
    const nowMs = Date.parse("2026-11-29T18:00:00.000Z");
    const tenMinAgo = new Date(nowMs - 10 * 60_000).toISOString();
    const inTwoFifty = new Date(nowMs + 170 * 60_000).toISOString(); // 3 h gap on 60 min interval
    const inFiftyTwo = new Date(nowMs + 52 * 60_000).toISOString(); // 62 min gap on 60 min interval

    expect(formatRelativePollTime(tenMinAgo, nowMs)).toBe("10 min ago");
    expect(formatRelativePollTime(inTwoFifty, nowMs)).toBe("in 2 h 50 m");
    expect(formatRelativePollTime(null, nowMs)).toBe("—");

    expect(isPollDeferred(tenMinAgo, inTwoFifty, 60)).toBe(true);
    expect(isPollDeferred(tenMinAgo, inFiftyTwo, 60)).toBe(false);
    expect(describeDeferredPoll(tenMinAgo, inTwoFifty, 60)).toContain("configured: 60 min");
    expect(describeDeferredPoll(tenMinAgo, inFiftyTwo, 60)).toBeNull();

    // Real component check in SystemHealthView (Feed Health)
    const phoronixResp = makeFeedResponse({
      id: "phoronix",
      title: "Phoronix",
      poll_interval_minutes: 60,
      last_fetched_at: new Date(Date.now() - 10 * 60_000).toISOString(),
      next_fetch_at: new Date(Date.now() + 170 * 60_000).toISOString(),
    });
    const registerResp = makeFeedResponse({
      id: "register",
      title: "The Register",
      poll_interval_minutes: 60,
      last_fetched_at: new Date(Date.now() - 10 * 60_000).toISOString(),
      next_fetch_at: new Date(Date.now() + 52 * 60_000).toISOString(),
    });

    const healthApi = {
      getSystemHealth: vi.fn().mockResolvedValue({
        status: "ok",
        db: "ok",
        current_seq: 100,
        instance_epoch: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
        queue_counts: {},
        dead_letter_count: 0,
        recent_runs: [],
      }),
      getSystemMetrics: vi.fn().mockResolvedValue({
        window: "24h",
        stages: [],
        per_feed: [],
      }),
      getFeedsHealth: vi.fn().mockResolvedValue([phoronixResp, registerResp]),
      listDeadLetterJobs: vi.fn().mockResolvedValue({ total: 0, jobs: [] }),
      listFeeds: vi.fn().mockResolvedValue([phoronixResp, registerResp]),
    } as unknown as SmartRSSApiClient;

    render(
      <SystemHealthView
        isOnline={true}
        apiClient={healthApi}
        syncMeta={DEFAULT_SYNC_META}
        storageStatus="granted"
        storageEstimate={{ usageBytes: 1024, quotaBytes: 10240 }}
        localCounts={{ items: 10, outbox: 0, journal: 0, quarantined: 0 }}
      />,
    );

    await waitFor(() =>
      expect(screen.getByTestId("feed-health-deferred-badge-phoronix")).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("feed-health-deferred-badge-register")).toBeNull();
    const healthTable = screen.getByTestId("feed-health-table");
    expect(healthTable.textContent).toContain("Last polled");
    expect(healthTable.textContent).toContain("Next poll");

    cleanup();

    // Real component check in FeedManagerView (Feeds & OPML)
    const phoronixSync = makeFeed({
      id: "phoronix",
      title: "Phoronix",
      poll_interval_minutes: 60,
    });
    const registerSync = makeFeed({
      id: "register",
      title: "The Register",
      poll_interval_minutes: 60,
    });
    render(
      <FeedManagerView
        isOnline={true}
        apiClient={healthApi}
        categories={[]}
        feeds={[phoronixSync, registerSync]}
        onSyncAfterOnlineWrite={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await waitFor(() =>
      expect(screen.getByTestId("feed-manager-deferred-badge-phoronix")).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("feed-manager-deferred-badge-register")).toBeNull();
  });
});
