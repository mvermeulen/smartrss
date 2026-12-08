import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConfirmDialog } from "../../components/common/ConfirmDialog";
import { setSyncMeta } from "../../db/clientMeta";
import { SmartRSSDB, type LocalItemRecord } from "../../db/schema";
import {
  canTriggerBulkRead,
  collectActiveFilterLabels,
  formatDepthFilterLabel,
  formatOlderThanLabel,
  formatTierFilterLabel,
  isBulkReadNarrowed,
  resolveBulkReadPlan,
} from "../../reader/bulkReadTarget";
import { buildGroupedEntries } from "../../reader/clusterGrouping";
import { enqueueBulkMarkRead } from "../../sync/outbox";
import type { ItemEnrichmentDTO, SyncClusterDTO } from "../../types/sync";
import { makeFeed, makeLocalItem } from "../fixtures/syncFactories";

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
});

const EPOCH = "11111111-1111-4111-8111-111111111111";

async function createSeededDb(
  items: LocalItemRecord[],
  feedCategoryMap: Map<string, string | null>,
) {
  const db = new SmartRSSDB(`smartrss-br-${Date.now()}-${Math.random()}`);
  await setSyncMeta(db, {
    instance_epoch: EPOCH,
    sync_cursor: 50,
    active_gen: 1,
    last_sync_at: "2026-12-08T14:00:00.000Z",
    last_server_now: "2026-12-08T14:00:00.000Z",
    clock_drift_ms: 0,
  });
  for (const [feedId, categoryId] of feedCategoryMap.entries()) {
    const feed = makeFeed({ id: feedId, category_id: categoryId });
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
    state: "read",
    is_starred: true,
    ingest_sync_seq: 14,
    published_at: "2026-12-01T08:00:00.000Z",
    tags: ["Australia"],
    enrichment: makeEnrichment({ relevance_tier: 5, depth_type: "deep-dive" }),
  });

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
    items: [itemAusOld, itemAusRecent, itemOtherOld, itemOtherUnenriched, itemAlreadyReadStarred],
  };
}

describe("BR-01: Bulk mark-read respects active view and list filters", () => {
  it("test_br01_tag_filter_uses_items_scope_and_marks_only_tagged_unread", async () => {
    const fx = makeRichFixtureSet();
    const plan = resolveBulkReadPlan({
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: "Australia",
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: 4,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: "deep-dive",
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
    // Cutoff 24h before 2026-12-08T14:00:00Z -> 2026-12-07T14:00:00Z
    // itemAusOld (Dec 1) qualifies; itemAusRecent (Dec 8 12:00) does NOT; itemOtherOld (Dec 5) lacks tag
    const plan24h = resolveBulkReadPlan({
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: "Australia",
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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

    // Cutoff 7d before 2026-12-08T14:00:00Z -> 2026-12-01T14:00:00Z
    // Only itemAusOld (Dec 1 10:00) is < cutoff; itemOtherOld (Dec 5) is newer AND lower tier
    const plan7d = resolveBulkReadPlan({
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: 4,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "smart", smart: "starred" },
      scopeLabel: "Starred",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "category", categoryId: fx.catNews },
      scopeLabel: "News",
      scopeReadFilter: "starred",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "feed", feedId: fx.feedTech },
      scopeLabel: "Tech Blog",
      scopeReadFilter: "starred",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "starred",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "category", categoryId: fx.catNews },
      scopeLabel: "News",
      scopeReadFilter: "unread",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "feed", feedId: fx.feedTech },
      scopeLabel: "Tech Blog",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "smart", smart: "all" },
      scopeLabel: "All Active",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 11,
    });
    expect(boundedPlan.affectedCount).toBe(2);
    expect(boundedPlan.enqueueOptions?.scope).toBe("all");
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

    // Blocked outside reader
    expect(
      canTriggerBulkRead({
        activeView: "settings",
        isSearchActive: false,
        scope: { kind: "smart", smart: "unread" },
        syncCursor: 50,
        instanceEpoch: EPOCH,
      }),
    ).toBe(false);

    // Blocked in search mode (even via Shift+A)
    expect(
      canTriggerBulkRead({
        activeView: "reader",
        isSearchActive: true,
        scope: { kind: "smart", smart: "unread" },
        syncCursor: 50,
        instanceEpoch: EPOCH,
      }),
    ).toBe(false);

    // Blocked in Expired / Archive smart view
    expect(
      canTriggerBulkRead({
        activeView: "reader",
        isSearchActive: false,
        scope: { kind: "smart", smart: "expired" },
        syncCursor: 50,
        instanceEpoch: EPOCH,
      }),
    ).toBe(false);

    // Blocked before bootstrap sets cursor & epoch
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

    // Defense in depth: resolveBulkReadPlan on expired smart view produces no enqueueOptions
    const fx = makeRichFixtureSet();
    const expiredPlan = resolveBulkReadPlan({
      items: fx.items,
      scope: { kind: "smart", smart: "expired" },
      scopeLabel: "Expired / Archive",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: "Australia",
      feedCategoryMap,
      unsubscribedFeedIds: new Set(),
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
    // Confirm the grouped list holds both matching members (rep + collapsed child)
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
      items: allItems,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: "Australia",
      feedCategoryMap,
      unsubscribedFeedIds: new Set(),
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

describe("BR-02: Confirmation dialog shows exact item count, active filters, and secondary sync text", () => {
  it("test_br02_confirmation_copy_and_dialog_rendering_for_filtered_unfiltered_and_empty_views", () => {
    const fx = makeRichFixtureSet();

    // Formatting helpers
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

    // 1. Filtered view: count + active filter name in primary message, no sync seq in primary
    const filteredPlan = resolveBulkReadPlan({
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: 4,
      depthFilter: "deep-dive",
      tagFilter: "Australia",
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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

    // 2. Unfiltered view: exact count in primary message, sync sequence moved to secondary text
    const unfilteredPlan = resolveBulkReadPlan({
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: 50,
    });
    expect(unfilteredPlan.message).toBe('Mark 4 unread items in "Unread" as read?');
    expect(unfilteredPlan.message).not.toContain("#50");
    expect(unfilteredPlan.secondaryMessage).toContain("sync #50");

    // 3. Zero matching items (filtered & unfiltered): disabled Mark Read button, enqueueOptions null
    const emptyFiltered = resolveBulkReadPlan({
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: "Nonexistent",
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
      items: fx.items,
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: "Nonexistent",
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
      olderThanHours: 24,
      olderThanTs: "2026-12-07T14:00:00.000Z",
      syncCursor: 50,
    });
    expect(emptyFilteredOld.message).toBe(
      'No unread items older than 24 hours in "Unread · #Nonexistent" to mark as read.',
    );

    const emptyUnfiltered = resolveBulkReadPlan({
      items: [fx.itemAlreadyReadStarred],
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
      olderThanHours: null,
      olderThanTs: null,
      syncCursor: null,
    });
    expect(emptyUnfiltered.affectedCount).toBe(0);
    expect(emptyUnfiltered.enqueueOptions).toBeNull();
    expect(emptyUnfiltered.message).toBe('No unread items in "Unread" to mark as read.');
    expect(emptyUnfiltered.secondaryMessage).toContain("sync #0");

    const emptyUnfilteredOld = resolveBulkReadPlan({
      items: [fx.itemAlreadyReadStarred],
      scope: { kind: "smart", smart: "unread" },
      scopeLabel: "Unread",
      scopeReadFilter: "all",
      tierFilter: null,
      depthFilter: null,
      tagFilter: null,
      feedCategoryMap: fx.feedCategoryMap,
      unsubscribedFeedIds: fx.unsubscribedFeedIds,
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
