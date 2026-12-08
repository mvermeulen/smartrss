import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../../App";
import { ConfirmDialog } from "../../components/common/ConfirmDialog";
import { setAuthMeta, setSyncMeta } from "../../db/clientMeta";
import { SmartRSSDB, type LocalItemRecord } from "../../db/schema";
import {
  canTriggerBulkRead,
  collectActiveFilterLabels,
  formatDepthFilterLabel,
  formatOlderThanLabel,
  formatTierFilterLabel,
  hasHiddenUnsubscribedUnread,
  isBulkReadNarrowed,
  resolveBulkReadPlan,
} from "../../reader/bulkReadTarget";
import { buildGroupedEntries } from "../../reader/clusterGrouping";
import { filterItemsForScope, type FilterItemsParams } from "../../reader/itemFilter";
import { enqueueBulkMarkRead } from "../../sync/outbox";
import type { ItemEnrichmentDTO, SyncClusterDTO } from "../../types/sync";
import { makeCategory, makeFeed, makeLocalItem } from "../fixtures/syncFactories";

function makeEnrichment(overrides: Partial<ItemEnrichmentDTO> = {}): ItemEnrichmentDTO {
  return {
    status: "completed",
    model_name: "qwen3.5:35b-a3b-q8_0",
    tldr: "Summary",
    takeaways: ["Point 1"],
    depth_type: "news-brief",
    relevance_tier: 3,
    relevance_rationale: "Relevant",
    research_context: null,
    created_at: "2026-12-08T10:00:00.000Z",
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  window.localStorage.removeItem("smartrss_tag_filter");
});

const EPOCH = "11111111-1111-4111-8111-111111111111";

async function createSeededDb(
  items: LocalItemRecord[],
  feedCategoryMap: Map<string, string | null>,
  unsubscribedFeedIds: ReadonlySet<string> = new Set(),
) {
  const db = new SmartRSSDB(`smartrss-br-${Date.now()}-${Math.random()}`);
  await setAuthMeta(db, {
    device_id: "99999999-9999-4999-8999-999999999999",
    device_name: "Test Laptop",
    platform: "ubuntu",
    bearer_token: "tok_test_br",
    api_origin: "http://127.0.0.1:18999",
    paired_at: "2026-12-08T12:00:00.000Z",
  });
  await setSyncMeta(db, {
    instance_epoch: EPOCH,
    sync_cursor: 50,
    active_gen: 1,
    last_sync_at: "2026-12-08T14:00:00.000Z",
    last_server_now: "2026-12-08T14:00:00.000Z",
    clock_drift_ms: 0,
  });
  const seenCats = new Set<string>();
  let sortOrder = 0;
  for (const [feedId, categoryId] of feedCategoryMap.entries()) {
    if (categoryId && !seenCats.has(categoryId)) {
      seenCats.add(categoryId);
      await db.categories.put(
        makeCategory({
          id: categoryId,
          name: sortOrder === 0 ? "News" : "Tech",
          sort_order: sortOrder,
        }),
      );
      sortOrder += 1;
    }
    const feed = makeFeed({
      id: feedId,
      category_id: categoryId,
      title: `Feed ${feedId.slice(-4)}`,
      status: unsubscribedFeedIds.has(feedId) ? "unsubscribed" : "active",
    });
    await db.feeds_base.put(feed);
    await db.feeds.put(feed);
  }
  for (const item of items) {
    await db.items_base.put(item);
    await db.items.put(item);
  }
  return db;
}

function makeRichFixtureSet() {
  const feedNews = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1";
  const feedTech = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2";
  const catNews = "cccccccc-cccc-4ccc-8ccc-ccccccccccc1";
  const catTech = "cccccccc-cccc-4ccc-8ccc-ccccccccccc2";

  const feedCategoryMap = new Map<string, string | null>([
    [feedNews, catNews],
    [feedTech, catTech],
  ]);

  const itemAusOld = makeLocalItem({
    id: "00000000-0000-4000-8000-000000000001",
    feed_id: feedNews,
    title: "Australia Policy Deep Dive",
    state: "unread",
    is_starred: false,
    ingest_sync_seq: 10,
    published_at: "2026-12-01T10:00:00.000Z",
    tags: ["Australia", "Policy"],
    enrichment: makeEnrichment({ relevance_tier: 4, depth_type: "deep-dive" }),
  });
  const itemAusRecent = makeLocalItem({
    id: "00000000-0000-4000-8000-000000000002",
    feed_id: feedTech,
    title: "Australia Paper Report",
    state: "unread",
    is_starred: true,
    ingest_sync_seq: 11,
    published_at: "2026-12-08T12:00:00.000Z",
    tags: ["Australia"],
    enrichment: makeEnrichment({ relevance_tier: 5, depth_type: "paper-report" }),
  });
  const itemOtherOld = makeLocalItem({
    id: "00000000-0000-4000-8000-000000000003",
    feed_id: feedNews,
    title: "Europe News Brief",
    state: "unread",
    is_starred: true,
    ingest_sync_seq: 12,
    published_at: "2026-12-05T10:00:00.000Z",
    tags: ["Europe"],
    enrichment: makeEnrichment({ relevance_tier: 2, depth_type: "news-brief" }),
  });
  const itemOtherUnenriched = makeLocalItem({
    id: "00000000-0000-4000-8000-000000000004",
    feed_id: feedTech,
    title: "Unenriched Tech Item",
    state: "unread",
    is_starred: false,
    ingest_sync_seq: 13,
    published_at: "2026-12-06T10:00:00.000Z",
    tags: [],
    enrichment: null,
  });
  const itemAlreadyReadStarred = makeLocalItem({
    id: "00000000-0000-4000-8000-000000000005",
    feed_id: feedNews,
    title: "Already Read Starred",
    state: "read",
    is_starred: true,
    ingest_sync_seq: 14,
    published_at: "2026-12-01T08:00:00.000Z",
    tags: ["Australia"],
    enrichment: makeEnrichment({ relevance_tier: 5, depth_type: "deep-dive" }),
  });

  const items = [
    itemAusOld,
    itemAusRecent,
    itemOtherOld,
    itemOtherUnenriched,
    itemAlreadyReadStarred,
  ];

  const baseFilterParams: FilterItemsParams = {
    items,
    scope: { kind: "smart", smart: "unread" },
    scopeReadFilter: "all",
    tierFilter: null,
    depthFilter: null,
    tagFilter: null,
    feedCategoryMap,
    unsubscribedFeedIds: new Set<string>(),
  };

  return {
    feedNews,
    feedTech,
    catNews,
    catTech,
    feedCategoryMap,
    unsubscribedFeedIds: new Set<string>(),
    itemAusOld,
    itemAusRecent,
    itemOtherOld,
    itemOtherUnenriched,
    itemAlreadyReadStarred,
    items,
    baseFilterParams,
  };
}

describe("BR-01: Bulk mark-read respects active view and list filters", () => {
  it("test_br01_tag_filter_uses_items_scope_and_marks_only_tagged_unread", async () => {
    const fx = makeRichFixtureSet();
    const plan = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, tagFilter: "Australia" },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });

    expect(plan.isNarrowed).toBe(true);
    expect(plan.affectedCount).toBe(2);
    expect(plan.enqueueOptions).toEqual({
      scope: "items",
      itemIds: [fx.itemAusOld.id, fx.itemAusRecent.id],
      displayLabel: "Mark Unread · #Australia read",
    });

    // End-to-end against fake-indexeddb outbox: untagged items stay unread!
    const db = await createSeededDb(fx.items, fx.feedCategoryMap);
    try {
      const rows = await enqueueBulkMarkRead(db, plan.enqueueOptions!);
      expect(rows).toHaveLength(1);
      expect(rows[0]!.payload).toMatchObject({
        type: "item_mark_bulk_read",
        scope: "items",
        item_ids: [fx.itemAusOld.id, fx.itemAusRecent.id],
      });
      expect((await db.items.get(fx.itemAusOld.id))?.state).toBe("read");
      expect((await db.items.get(fx.itemAusRecent.id))?.state).toBe("read");
      expect((await db.items.get(fx.itemOtherOld.id))?.state).toBe("unread");
      expect((await db.items.get(fx.itemOtherUnenriched.id))?.state).toBe("unread");
    } finally {
      db.close();
      await db.delete();
    }
  });

  it("test_br01_tier_filter_uses_items_scope_and_excludes_lower_or_unenriched", () => {
    const fx = makeRichFixtureSet();
    const plan = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, tierFilter: 4 },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });

    expect(plan.isNarrowed).toBe(true);
    expect(plan.affectedCount).toBe(2);
    expect(plan.enqueueOptions?.scope).toBe("items");
    expect(plan.enqueueOptions?.itemIds).toEqual([fx.itemAusOld.id, fx.itemAusRecent.id]);
  });

  it("test_br01_depth_filter_uses_items_scope", () => {
    const fx = makeRichFixtureSet();
    const plan = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, depthFilter: "deep-dive" },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });

    expect(plan.isNarrowed).toBe(true);
    expect(plan.affectedCount).toBe(1);
    expect(plan.enqueueOptions?.scope).toBe("items");
    expect(plan.enqueueOptions?.itemIds).toEqual([fx.itemAusOld.id]);
  });

  it("test_br01_older_than_24h_and_7d_with_filters_apply_cutoff_client_side", () => {
    const fx = makeRichFixtureSet();
    const plan24h = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, tagFilter: "Australia" },
      scopeLabel: "Unread",
      olderThanHours: 24,
      olderThanTs: "2026-12-07T14:00:00.000Z",
      syncCursor: 50,
    });

    expect(plan24h.isNarrowed).toBe(true);
    expect(plan24h.affectedCount).toBe(1);
    expect(plan24h.enqueueOptions?.scope).toBe("items");
    expect(plan24h.enqueueOptions?.itemIds).toEqual([fx.itemAusOld.id]);
    expect(plan24h.message).toBe(
      'Mark 1 unread item older than 24 hours in "Unread · #Australia" as read?',
    );

    const plan7d = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, tierFilter: 4 },
      scopeLabel: "Unread",
      olderThanHours: 24 * 7,
      olderThanTs: "2026-12-01T14:00:00.000Z",
      syncCursor: 50,
    });

    expect(plan7d.isNarrowed).toBe(true);
    expect(plan7d.affectedCount).toBe(1);
    expect(plan7d.enqueueOptions?.scope).toBe("items");
    expect(plan7d.enqueueOptions?.itemIds).toEqual([fx.itemAusOld.id]);
    expect(plan7d.message).toBe('Mark 1 unread item older than 7 days in "Unread · T4+" as read?');
  });

  it("test_br01_starred_smart_view_uses_items_scope_and_excludes_unstarred", () => {
    const fx = makeRichFixtureSet();
    const plan = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, scope: { kind: "smart", smart: "starred" } },
      scopeLabel: "Starred",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });

    expect(plan.isNarrowed).toBe(true);
    expect(plan.affectedCount).toBe(2);
    expect(plan.enqueueOptions?.scope).toBe("items");
    expect(plan.enqueueOptions?.itemIds).toEqual([fx.itemAusRecent.id, fx.itemOtherOld.id]);
  });

  it("test_br01_category_and_feed_starred_read_filter_use_items_scope", () => {
    const fx = makeRichFixtureSet();

    const catPlan = resolveBulkReadPlan({
      filterParams: {
        ...fx.baseFilterParams,
        scope: { kind: "category", categoryId: fx.catNews },
        scopeReadFilter: "starred",
      },
      scopeLabel: "News",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(catPlan.isNarrowed).toBe(true);
    expect(catPlan.affectedCount).toBe(1);
    expect(catPlan.enqueueOptions?.scope).toBe("items");
    expect(catPlan.enqueueOptions?.itemIds).toEqual([fx.itemOtherOld.id]);
    expect(catPlan.viewLabel).toBe("News · Starred");

    const feedPlan = resolveBulkReadPlan({
      filterParams: {
        ...fx.baseFilterParams,
        scope: { kind: "feed", feedId: fx.feedTech },
        scopeReadFilter: "starred",
      },
      scopeLabel: "Tech Blog",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(feedPlan.isNarrowed).toBe(true);
    expect(feedPlan.affectedCount).toBe(1);
    expect(feedPlan.enqueueOptions?.scope).toBe("items");
    expect(feedPlan.enqueueOptions?.itemIds).toEqual([fx.itemAusRecent.id]);
    expect(feedPlan.viewLabel).toBe("Tech Blog · Starred");
  });

  it("test_br01_unfiltered_scopes_preserve_scoped_wire_mutations_and_ignore_smart_read_filter", () => {
    const fx = makeRichFixtureSet();

    // Unread smart view (even if persisted scopeReadFilter was left on "starred" from a category!)
    const unreadPlan = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, scopeReadFilter: "starred" },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(unreadPlan.isNarrowed).toBe(false);
    expect(unreadPlan.viewLabel).toBe("Unread");
    expect(unreadPlan.affectedCount).toBe(4);
    expect(unreadPlan.enqueueOptions).toEqual({
      scope: "all",
      olderThanTs: null,
      displayLabel: "Mark Unread read",
    });

    // Category with scopeReadFilter "unread" still maps to scoped category mutation
    const catUnreadPlan = resolveBulkReadPlan({
      filterParams: {
        ...fx.baseFilterParams,
        scope: { kind: "category", categoryId: fx.catNews },
        scopeReadFilter: "unread",
      },
      scopeLabel: "News",
      olderThanHours: 24,
      olderThanTs: "2026-12-07T14:00:00.000Z",
      syncCursor: 50,
    });
    expect(catUnreadPlan.isNarrowed).toBe(false);
    expect(catUnreadPlan.viewLabel).toBe("News · Unread");
    expect(catUnreadPlan.affectedCount).toBe(2);
    expect(catUnreadPlan.enqueueOptions).toEqual({
      scope: "category",
      categoryId: fx.catNews,
      olderThanTs: "2026-12-07T14:00:00.000Z",
      displayLabel: "Mark News · Unread older than 24 hours read",
    });

    // Feed unfiltered maps to scoped feed mutation
    const feedPlan = resolveBulkReadPlan({
      filterParams: {
        ...fx.baseFilterParams,
        scope: { kind: "feed", feedId: fx.feedTech },
      },
      scopeLabel: "Tech Blog",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(feedPlan.isNarrowed).toBe(false);
    expect(feedPlan.affectedCount).toBe(2);
    expect(feedPlan.enqueueOptions).toEqual({
      scope: "feed",
      feedId: fx.feedTech,
      olderThanTs: null,
      displayLabel: "Mark Tech Blog read",
    });

    // Items past syncCursor are excluded from scoped count
    const boundedPlan = resolveBulkReadPlan({
      filterParams: {
        ...fx.baseFilterParams,
        scope: { kind: "smart", smart: "all" },
      },
      scopeLabel: "All Active",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 11,
    });
    expect(boundedPlan.affectedCount).toBe(2);
    expect(boundedPlan.enqueueOptions?.scope).toBe("all");

    // Whitespace-only tagFilter treated consistently by both filterItemsForScope and isBulkReadNarrowed
    expect(
      filterItemsForScope({ ...fx.baseFilterParams, tagFilter: "   " }).map((i) => i.id),
    ).toEqual([
      fx.itemAusOld.id,
      fx.itemAusRecent.id,
      fx.itemOtherOld.id,
      fx.itemOtherUnenriched.id,
    ]);
  });

  it("test_br01_keyboard_shortcut_and_toolbar_eligibility_guard_and_expired_scope", () => {
    expect(
      canTriggerBulkRead({
        activeView: "reader",
        isSearchActive: false,
        scope: { kind: "smart", smart: "unread" },
        syncCursor: 50,
        instanceEpoch: EPOCH,
      }),
    ).toBe(true);

    expect(
      canTriggerBulkRead({
        activeView: "settings",
        isSearchActive: false,
        scope: { kind: "smart", smart: "unread" },
        syncCursor: 50,
        instanceEpoch: EPOCH,
      }),
    ).toBe(false);

    expect(
      canTriggerBulkRead({
        activeView: "reader",
        isSearchActive: true,
        scope: { kind: "smart", smart: "unread" },
        syncCursor: 50,
        instanceEpoch: EPOCH,
      }),
    ).toBe(false);

    expect(
      canTriggerBulkRead({
        activeView: "reader",
        isSearchActive: false,
        scope: { kind: "smart", smart: "expired" },
        syncCursor: 50,
        instanceEpoch: EPOCH,
      }),
    ).toBe(false);

    expect(
      canTriggerBulkRead({
        activeView: "reader",
        isSearchActive: false,
        scope: { kind: "smart", smart: "unread" },
        syncCursor: null,
        instanceEpoch: EPOCH,
      }),
    ).toBe(false);
    expect(
      canTriggerBulkRead({
        activeView: "reader",
        isSearchActive: false,
        scope: { kind: "smart", smart: "unread" },
        syncCursor: 50,
        instanceEpoch: null,
      }),
    ).toBe(false);

    const fx = makeRichFixtureSet();
    const expiredPlan = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, scope: { kind: "smart", smart: "expired" } },
      scopeLabel: "Expired / Archive",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(expiredPlan.affectedCount).toBe(0);
    expect(expiredPlan.enqueueOptions).toBeNull();
  });

  it("test_br01_narrowed_over_1000_items_chunks_into_multiple_items_mutations", async () => {
    const feedId = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1";
    const feedCategoryMap = new Map<string, string | null>([[feedId, null]]);
    const items: LocalItemRecord[] = [];
    for (let i = 0; i < 1250; i++) {
      items.push(
        makeLocalItem({
          id: `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`,
          feed_id: feedId,
          state: "unread",
          tags: ["Australia"],
          ingest_sync_seq: i + 1,
        }),
      );
    }

    const plan = resolveBulkReadPlan({
      filterParams: {
        items,
        scope: { kind: "smart", smart: "unread" },
        scopeReadFilter: "all",
        tierFilter: null,
        depthFilter: null,
        tagFilter: "Australia",
        feedCategoryMap,
        unsubscribedFeedIds: new Set(),
      },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 1500,
    });
    expect(plan.isNarrowed).toBe(true);
    expect(plan.affectedCount).toBe(1250);
    expect(plan.enqueueOptions?.scope).toBe("items");

    const db = await createSeededDb(items, feedCategoryMap);
    try {
      const created = await enqueueBulkMarkRead(db, plan.enqueueOptions!);
      expect(created).toHaveLength(2);
      expect(created[0]!.payload.type).toBe("item_mark_bulk_read");
      if (created[0]!.payload.type === "item_mark_bulk_read") {
        expect(created[0]!.payload.scope).toBe("items");
        expect(created[0]!.payload.item_ids).toHaveLength(1000);
      }
      if (created[1]!.payload.type === "item_mark_bulk_read") {
        expect(created[1]!.payload.scope).toBe("items");
        expect(created[1]!.payload.item_ids).toHaveLength(250);
      }
    } finally {
      db.close();
      await db.delete();
    }
  });

  it("test_br01_cluster_grouping_includes_collapsed_matching_members_excludes_unmatched_peer", () => {
    const feed1 = makeFeed({ id: "dddddddd-dddd-4ddd-8ddd-ddddddddddd1", category_id: null });
    const feed2 = makeFeed({ id: "dddddddd-dddd-4ddd-8ddd-ddddddddddd2", category_id: null });
    const feedCategoryMap = new Map<string, string | null>([
      [feed1.id, null],
      [feed2.id, null],
    ]);
    const feedsById = new Map([
      [feed1.id, feed1],
      [feed2.id, feed2],
    ]);
    const clusterId = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee1";
    const rep = makeLocalItem({
      id: "10000000-0000-4000-8000-000000000001",
      feed_id: feed1.id,
      cluster_id: clusterId,
      state: "unread",
      tags: ["Australia"],
      enrichment: makeEnrichment({ status: "completed", relevance_tier: 4 }),
    });
    const collapsedChild = makeLocalItem({
      id: "10000000-0000-4000-8000-000000000002",
      feed_id: feed2.id,
      cluster_id: clusterId,
      state: "unread",
      tags: ["Australia"],
      enrichment: makeEnrichment({ status: "inherited", relevance_tier: 4 }),
    });
    const unmatchedPeer = makeLocalItem({
      id: "10000000-0000-4000-8000-000000000003",
      feed_id: feed2.id,
      cluster_id: clusterId,
      state: "unread",
      tags: ["Other"],
      enrichment: makeEnrichment({ status: "completed", relevance_tier: 2 }),
    });
    const clustersById = new Map<string, SyncClusterDTO>([
      [
        clusterId,
        {
          id: clusterId,
          representative_item_id: rep.id,
          title: "Story Cluster",
          max_relevance_tier: 4,
          item_count: 3,
          last_seen_at: rep.fetched_at,
        },
      ],
    ]);

    const allItems = [rep, collapsedChild, unmatchedPeer];
    const grouped = buildGroupedEntries({
      items: [rep, collapsedChild],
      allItems,
      clustersById,
      feedsById,
      sortKey: "relevance",
      sortDir: "desc",
      grouped: true,
    });
    expect(grouped).toHaveLength(1);
    expect(grouped[0]!.members.map((m) => m.id)).toEqual([rep.id, collapsedChild.id]);

    const plan = resolveBulkReadPlan({
      filterParams: {
        items: allItems,
        scope: { kind: "smart", smart: "unread" },
        scopeReadFilter: "all",
        tierFilter: null,
        depthFilter: null,
        tagFilter: "Australia",
        feedCategoryMap,
        unsubscribedFeedIds: new Set(),
      },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });

    expect(plan.isNarrowed).toBe(true);
    expect(plan.affectedCount).toBe(2);
    expect(plan.enqueueOptions?.itemIds).toEqual([rep.id, collapsedChild.id]);
    expect(plan.enqueueOptions?.itemIds).not.toContain(unmatchedPeer.id);
  });
});

describe("BR-01-F2: Hidden unread items from unsubscribed feeds are never marked unseen", () => {
  it("test_br01_f2_unsubscribed_hidden_unread_items_force_items_scope_and_accurate_count", async () => {
    const feedActiveNews = "aaaa0000-aaaa-4aaa-8aaa-aaaaaaaaaaa1";
    const feedUnsubNews = "aaaa0000-aaaa-4aaa-8aaa-aaaaaaaaaaa2";
    const feedActiveTech = "aaaa0000-aaaa-4aaa-8aaa-aaaaaaaaaaa3";
    const catNews = "cccc0000-cccc-4ccc-8ccc-ccccccccccc1";
    const catTech = "cccc0000-cccc-4ccc-8ccc-ccccccccccc2";

    const feedCategoryMap = new Map<string, string | null>([
      [feedActiveNews, catNews],
      [feedUnsubNews, catNews],
      [feedActiveTech, catTech],
    ]);
    const unsubscribedFeedIds = new Set<string>([feedUnsubNews]);

    const activeNewsItem = makeLocalItem({
      id: "20000000-0000-4000-8000-000000000001",
      feed_id: feedActiveNews,
      state: "unread",
      ingest_sync_seq: 10,
      published_at: "2026-12-01T10:00:00.000Z",
    });
    const unsubNewsUnread = makeLocalItem({
      id: "20000000-0000-4000-8000-000000000002",
      feed_id: feedUnsubNews,
      state: "unread",
      ingest_sync_seq: 11,
      published_at: "2026-12-08T12:00:00.000Z",
    });
    const activeTechItem = makeLocalItem({
      id: "20000000-0000-4000-8000-000000000003",
      feed_id: feedActiveTech,
      state: "unread",
      ingest_sync_seq: 12,
      published_at: "2026-12-02T10:00:00.000Z",
    });
    const unsubNewsRead = makeLocalItem({
      id: "20000000-0000-4000-8000-000000000004",
      feed_id: feedUnsubNews,
      state: "read",
      ingest_sync_seq: 13,
      published_at: "2026-12-01T08:00:00.000Z",
    });

    const items = [activeNewsItem, unsubNewsUnread, activeTechItem, unsubNewsRead];
    const baseFilter: FilterItemsParams = {
      items,
      scope: { kind: "smart", smart: "unread" },
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap,
      unsubscribedFeedIds,
    };

    // 1. Unread smart view hides unsubNewsUnread -> switches to scope: "items" & counts only 2 visible items
    const unreadPlan = resolveBulkReadPlan({
      filterParams: baseFilter,
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(unreadPlan.isNarrowed).toBe(true);
    expect(unreadPlan.affectedCount).toBe(2);
    expect(unreadPlan.message).toBe('Mark 2 unread items in "Unread" as read?');
    expect(unreadPlan.secondaryMessage).toContain("unsubscribed feeds stay unread");
    expect(unreadPlan.enqueueOptions).toEqual({
      scope: "items",
      itemIds: [activeNewsItem.id, activeTechItem.id],
      displayLabel: "Mark Unread read",
    });

    // Verify in fake-indexeddb that unsubNewsUnread stays unread
    const db = await createSeededDb(items, feedCategoryMap, unsubscribedFeedIds);
    try {
      await enqueueBulkMarkRead(db, unreadPlan.enqueueOptions!);
      expect((await db.items.get(activeNewsItem.id))?.state).toBe("read");
      expect((await db.items.get(activeTechItem.id))?.state).toBe("read");
      expect((await db.items.get(unsubNewsUnread.id))?.state).toBe("unread");
    } finally {
      db.close();
      await db.delete();
    }

    // 2. All Active smart view hides unsubNewsUnread -> also uses scope: "items"
    const allActivePlan = resolveBulkReadPlan({
      filterParams: { ...baseFilter, scope: { kind: "smart", smart: "all" } },
      scopeLabel: "All Active",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(allActivePlan.isNarrowed).toBe(true);
    expect(allActivePlan.affectedCount).toBe(2);
    expect(allActivePlan.enqueueOptions?.scope).toBe("items");
    expect(allActivePlan.enqueueOptions?.itemIds).toEqual([activeNewsItem.id, activeTechItem.id]);

    // 3. News category hides unsubNewsUnread -> uses scope: "items" with ONLY activeNewsItem
    const catNewsPlan = resolveBulkReadPlan({
      filterParams: { ...baseFilter, scope: { kind: "category", categoryId: catNews } },
      scopeLabel: "News",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(catNewsPlan.isNarrowed).toBe(true);
    expect(catNewsPlan.affectedCount).toBe(1);
    expect(catNewsPlan.enqueueOptions?.scope).toBe("items");
    expect(catNewsPlan.enqueueOptions?.itemIds).toEqual([activeNewsItem.id]);

    // 4. Category with ONLY hidden unsubscribed unread items -> 0 affected, null enqueueOptions
    const catOnlyUnsubPlan = resolveBulkReadPlan({
      filterParams: {
        ...baseFilter,
        items: [unsubNewsUnread, unsubNewsRead],
        scope: { kind: "category", categoryId: catNews },
      },
      scopeLabel: "News",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(catOnlyUnsubPlan.isNarrowed).toBe(true);
    expect(catOnlyUnsubPlan.affectedCount).toBe(0);
    expect(catOnlyUnsubPlan.enqueueOptions).toBeNull();

    // 5. Tech category has NO unsubscribed unread items -> keeps scoped scope: "category"
    const catTechPlan = resolveBulkReadPlan({
      filterParams: { ...baseFilter, scope: { kind: "category", categoryId: catTech } },
      scopeLabel: "Tech",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(catTechPlan.isNarrowed).toBe(false);
    expect(catTechPlan.affectedCount).toBe(1);
    expect(catTechPlan.enqueueOptions?.scope).toBe("category");

    // 6. Older-than-24h where unsubNewsUnread is NEWER than cutoff -> no hidden match, keeps scope: "all"
    const oldPlan = resolveBulkReadPlan({
      filterParams: baseFilter,
      scopeLabel: "Unread",
      olderThanHours: 24,
      olderThanTs: "2026-12-07T14:00:00.000Z",
      syncCursor: 50,
    });
    expect(oldPlan.isNarrowed).toBe(false);
    expect(oldPlan.affectedCount).toBe(2);
    expect(oldPlan.enqueueOptions?.scope).toBe("all");

    // 7. Unsubscribed feed with only read items -> keeps scope: "all"
    const noUnreadUnsubPlan = resolveBulkReadPlan({
      filterParams: { ...baseFilter, items: [activeNewsItem, unsubNewsRead] },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(noUnreadUnsubPlan.isNarrowed).toBe(false);
    expect(noUnreadUnsubPlan.enqueueOptions?.scope).toBe("all");

    // 8. Unsubscribed unread item past syncCursor -> excluded from scoped blast radius
    expect(
      hasHiddenUnsubscribedUnread({
        filterParams: baseFilter,
        olderThanTs: null,
        syncCursor: 10,
      }),
    ).toBe(false);

    // 9. Viewing the unsubscribed feed directly shows its items -> keeps scope: "feed"
    const unsubFeedPlan = resolveBulkReadPlan({
      filterParams: { ...baseFilter, scope: { kind: "feed", feedId: feedUnsubNews } },
      scopeLabel: "Unsub Feed",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(unsubFeedPlan.isNarrowed).toBe(false);
    expect(unsubFeedPlan.affectedCount).toBe(1);
    expect(unsubFeedPlan.enqueueOptions?.scope).toBe("feed");
  });
});

describe("BR-01-F1: Real App.tsx wiring for tier, depth, tag, category Starred, unsubscribed & empty confirm", () => {
  it("test_br01_f1_app_wiring_tier_depth_tag_category_starred_unsubscribed_and_empty_confirm", async () => {
    // Keep SyncEngine offline/detached cleanly without hitting the network
    vi.spyOn(globalThis, "fetch").mockRejectedValue(new TypeError("offline in unit test"));

    const fx = makeRichFixtureSet();
    const feedUnsub = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa9";
    const feedCategoryMap = new Map(fx.feedCategoryMap);
    feedCategoryMap.set(feedUnsub, fx.catNews);
    const unsubscribedFeedIds = new Set<string>([feedUnsub]);

    const itemUnsubHidden = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000009",
      feed_id: feedUnsub,
      title: "Hidden Unsubscribed Unread",
      state: "unread",
      is_starred: false,
      ingest_sync_seq: 15,
      published_at: "2026-12-03T10:00:00.000Z",
      tags: ["Hidden"],
      enrichment: makeEnrichment({ relevance_tier: 5, depth_type: "deep-dive" }),
    });

    const db = await createSeededDb(
      [...fx.items, itemUnsubHidden],
      feedCategoryMap,
      unsubscribedFeedIds,
    );

    try {
      render(<App db={db} />);

      // Wait for Dexie live queries to populate the Reader list (4 active unread items; unsub hidden)
      await waitFor(() => {
        expect(screen.getByTestId(`item-row-${fx.itemAusOld.id}`)).toBeInTheDocument();
      });
      expect(screen.queryByTestId(`item-row-${itemUnsubHidden.id}`)).toBeNull();

      // 1. BR-01-F2 in App.tsx: unfiltered Unread excludes hidden unsubscribed item (4, not 5)
      fireEvent.click(screen.getByTestId("bulk-mark-read-menu-btn"));
      fireEvent.click(screen.getByTestId("bulk-read-all-btn"));
      let dialog = screen.getByRole("dialog");
      expect(dialog.textContent).toContain('Mark 4 unread items in "Unread" as read?');
      expect(screen.getByTestId("confirm-dialog-secondary").textContent).toContain(
        "unsubscribed feeds stay unread",
      );
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect(screen.queryByRole("dialog")).toBeNull();

      // 1b. BR-01-F1: Tag chip filter in App.tsx -> dialog shows "Unread · #Australia" (2 items)
      fireEvent.click(screen.getAllByTestId("item-tag-pill-Australia")[0]!);
      await waitFor(() => {
        expect(screen.getByTestId("active-tag-filter-bar")).toHaveTextContent("#Australia");
      });
      fireEvent.click(screen.getByTestId("bulk-mark-read-menu-btn"));
      fireEvent.click(screen.getByTestId("bulk-read-all-btn"));
      dialog = screen.getByRole("dialog");
      expect(dialog.textContent).toContain('Mark 2 unread items in "Unread · #Australia" as read?');
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      fireEvent.click(screen.getByTestId("clear-tag-filter-btn"));

      // 2. BR-01-F1: Tier filter (T4+) in App.tsx -> marks ONLY itemAusOld & itemAusRecent
      const tierSelect = screen.getByLabelText("Filter by relevance tier");
      fireEvent.change(tierSelect, { target: { value: "4" } });
      await waitFor(() => {
        expect(screen.queryByTestId(`item-row-${fx.itemOtherOld.id}`)).toBeNull();
      });
      fireEvent.click(screen.getByTestId("bulk-mark-read-menu-btn"));
      fireEvent.click(screen.getByTestId("bulk-read-all-btn"));
      dialog = screen.getByRole("dialog");
      expect(dialog.textContent).toContain('Mark 2 unread items in "Unread · T4+" as read?');
      fireEvent.click(screen.getByRole("button", { name: "Mark Read" }));

      await waitFor(async () => {
        const rows = await db.outbox.toArray();
        expect(rows).toHaveLength(1);
        expect(rows[0]!.payload).toMatchObject({
          type: "item_mark_bulk_read",
          scope: "items",
          item_ids: [fx.itemAusOld.id, fx.itemAusRecent.id],
        });
      });
      // Non-T4+ and hidden unsubscribed items remain unread
      expect((await db.items.get(fx.itemOtherOld.id))?.state).toBe("unread");
      expect((await db.items.get(fx.itemOtherUnenriched.id))?.state).toBe("unread");
      expect((await db.items.get(itemUnsubHidden.id))?.state).toBe("unread");

      // 3. Zero-match confirmDisabled wired in App.tsx (0 T4+ unread items remain now!)
      fireEvent.click(screen.getByTestId("bulk-mark-read-menu-btn"));
      fireEvent.click(screen.getByTestId("bulk-read-all-btn"));
      dialog = screen.getByRole("dialog");
      expect(dialog.textContent).toContain('No unread items in "Unread · T4+" to mark as read.');
      expect(screen.getByRole("button", { name: "Mark Read" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

      // Reset tier filter
      fireEvent.change(tierSelect, { target: { value: "" } });
      await waitFor(() => {
        expect(screen.getByTestId(`item-row-${fx.itemOtherOld.id}`)).toBeInTheDocument();
      });

      // 4. BR-01-F1: Depth filter (news-brief) in App.tsx -> dialog shows 1 item ("Unread · News Brief")
      const depthSelect = screen.getByLabelText("Filter by depth");
      fireEvent.change(depthSelect, { target: { value: "news-brief" } });
      await waitFor(() => {
        expect(screen.queryByTestId(`item-row-${fx.itemOtherUnenriched.id}`)).toBeNull();
      });
      fireEvent.click(screen.getByTestId("bulk-mark-read-menu-btn"));
      fireEvent.click(screen.getByTestId("bulk-read-all-btn"));
      dialog = screen.getByRole("dialog");
      expect(dialog.textContent).toContain('Mark 1 unread item in "Unread · News Brief" as read?');
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

      // Reset depth filter
      fireEvent.change(depthSelect, { target: { value: "" } });

      // 5. BR-01-F1: Category + Starred read-state filter in App.tsx -> marks ONLY starred unread in News
      // Seed one extra unstarred unread item in News so News has 1 starred + 1 unstarred unread
      const extraNewsUnstarred = makeLocalItem({
        id: "00000000-0000-4000-8000-000000000010",
        feed_id: fx.feedNews,
        title: "Unstarred News Item",
        state: "unread",
        is_starred: false,
        ingest_sync_seq: 16,
      });
      await db.items_base.put(extraNewsUnstarred);
      await db.items.put(extraNewsUnstarred);

      fireEvent.click(screen.getByRole("button", { name: /^News\b/ }));
      const readStateSelect = await screen.findByTestId("scope-read-filter-select");
      fireEvent.change(readStateSelect, { target: { value: "starred" } });
      await waitFor(() => {
        expect(screen.queryByTestId(`item-row-${extraNewsUnstarred.id}`)).toBeNull();
      });

      fireEvent.click(screen.getByTestId("bulk-mark-read-menu-btn"));
      fireEvent.click(screen.getByTestId("bulk-read-all-btn"));
      dialog = screen.getByRole("dialog");
      expect(dialog.textContent).toContain('Mark 1 unread item in "News · Starred" as read?');
      fireEvent.click(screen.getByRole("button", { name: "Mark Read" }));

      await waitFor(async () => {
        const rows = await db.outbox.toArray();
        expect(rows).toHaveLength(2);
        expect(rows[1]!.payload).toMatchObject({
          type: "item_mark_bulk_read",
          scope: "items",
          item_ids: [fx.itemOtherOld.id],
        });
      });
      expect((await db.items.get(extraNewsUnstarred.id))?.state).toBe("unread");
      expect((await db.items.get(itemUnsubHidden.id))?.state).toBe("unread");

      // 6. BR-01-F1: Shift+A suppressed in Search mode in App.tsx (canBulkRead guard)
      const searchInput = screen.getByTestId("global-search-input");
      fireEvent.change(searchInput, { target: { value: "News" } });
      fireEvent.blur(searchInput);
      fireEvent.keyDown(window, { key: "A", shiftKey: true });
      expect(screen.queryByRole("dialog")).toBeNull();
    } finally {
      cleanup();
      db.close();
      await db.delete();
    }
  });
});

describe("BR-02: Confirmation dialog shows exact item count, active filters, and secondary sync text", () => {
  it("test_br02_confirmation_copy_and_dialog_rendering_for_filtered_unfiltered_and_empty_views", () => {
    const fx = makeRichFixtureSet();

    expect(formatTierFilterLabel(5)).toBe("T5 Must");
    expect(formatTierFilterLabel(4)).toBe("T4+");
    expect(formatDepthFilterLabel("deep-dive")).toBe("Deep Dive");
    expect(formatDepthFilterLabel("custom-depth")).toBe("custom-depth");
    expect(formatOlderThanLabel(1)).toBe("1 hour");
    expect(formatOlderThanLabel(12)).toBe("12 hours");
    expect(formatOlderThanLabel(24)).toBe("24 hours");
    expect(formatOlderThanLabel(168)).toBe("7 days");
    expect(
      isBulkReadNarrowed({
        scope: { kind: "smart", smart: "unread" },
        scopeReadFilter: "all",
        tierFilter: null,
        depthFilter: null,
        tagFilter: "   ",
      }),
    ).toBe(false);
    expect(
      collectActiveFilterLabels({
        scope: { kind: "smart", smart: "unread" },
        scopeReadFilter: "all",
        tierFilter: 4,
        depthFilter: "deep-dive",
        tagFilter: "Australia",
      }),
    ).toEqual(["T4+", "Deep Dive", "#Australia"]);

    const filteredPlan = resolveBulkReadPlan({
      filterParams: {
        ...fx.baseFilterParams,
        tierFilter: 4,
        depthFilter: "deep-dive",
        tagFilter: "Australia",
      },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(filteredPlan.title).toBe("Mark Unread · T4+ · Deep Dive · #Australia read");
    expect(filteredPlan.message).toBe(
      'Mark 1 unread item in "Unread · T4+ · Deep Dive · #Australia" as read?',
    );
    expect(filteredPlan.secondaryMessage).toContain("Only the 1 matching item");

    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    const { rerender } = render(
      <ConfirmDialog
        open={true}
        title={filteredPlan.title}
        message={filteredPlan.message}
        secondaryMessage={filteredPlan.secondaryMessage}
        confirmLabel="Mark Read"
        confirmDisabled={filteredPlan.affectedCount === 0}
        onConfirm={onConfirm}
        onCancel={onCancel}
      />,
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain(
      'Mark 1 unread item in "Unread · T4+ · Deep Dive · #Australia" as read?',
    );
    expect(screen.getByTestId("confirm-dialog-secondary").textContent).toContain(
      "Only the 1 matching item",
    );
    const confirmBtn = screen.getByRole("button", { name: "Mark Read" });
    expect(confirmBtn).not.toBeDisabled();
    fireEvent.click(confirmBtn);
    expect(onConfirm).toHaveBeenCalledTimes(1);

    const unfilteredPlan = resolveBulkReadPlan({
      filterParams: fx.baseFilterParams,
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(unfilteredPlan.message).toBe('Mark 4 unread items in "Unread" as read?');
    expect(unfilteredPlan.message).not.toContain("#50");
    expect(unfilteredPlan.secondaryMessage).toContain("sync #50");

    const emptyFiltered = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, tagFilter: "Nonexistent" },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(emptyFiltered.affectedCount).toBe(0);
    expect(emptyFiltered.enqueueOptions).toBeNull();
    expect(emptyFiltered.message).toBe(
      'No unread items in "Unread · #Nonexistent" to mark as read.',
    );

    const emptyFilteredOld = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, tagFilter: "Nonexistent" },
      scopeLabel: "Unread",
      olderThanHours: 24,
      olderThanTs: "2026-12-07T14:00:00.000Z",
      syncCursor: 50,
    });
    expect(emptyFilteredOld.message).toBe(
      'No unread items older than 24 hours in "Unread · #Nonexistent" to mark as read.',
    );

    const emptyUnfiltered = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, items: [fx.itemAlreadyReadStarred] },
      scopeLabel: "Unread",
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: null,
    });
    expect(emptyUnfiltered.affectedCount).toBe(0);
    expect(emptyUnfiltered.enqueueOptions).toBeNull();
    expect(emptyUnfiltered.message).toBe('No unread items in "Unread" to mark as read.');
    expect(emptyUnfiltered.secondaryMessage).toContain("sync #0");

    const emptyUnfilteredOld = resolveBulkReadPlan({
      filterParams: { ...fx.baseFilterParams, items: [fx.itemAlreadyReadStarred] },
      scopeLabel: "Unread",
      olderThanHours: 24,
      olderThanTs: "2026-12-07T14:00:00.000Z",
      syncCursor: 50,
    });
    expect(emptyUnfilteredOld.message).toBe(
      'No unread items older than 24 hours in "Unread" to mark as read.',
    );

    rerender(
      <ConfirmDialog
        open={true}
        title={emptyFiltered.title}
        message={emptyFiltered.message}
        secondaryMessage={emptyFiltered.secondaryMessage}
        confirmLabel="Mark Read"
        confirmDisabled={emptyFiltered.affectedCount === 0}
        onConfirm={onConfirm}
        onCancel={onCancel}
      />,
    );
    expect(screen.getByRole("button", { name: "Mark Read" })).toBeDisabled();
    expect(screen.queryByTestId("confirm-dialog-secondary")).toBeNull();
  });
});
