/**
 * Unit tests for Milestone 1e frontend clustering, outbox split/mark-cluster-read,
 * orphan cluster eviction, restore replay, normalizers, and inherited search (`1e-T12`, `1e-T13`).
 */

import { afterEach, describe, expect, it } from "vitest";
import { SmartRSSApiClient } from "../../api/client";
import {
  DEFAULT_APP_SETTINGS,
  normalizeClusterDetail,
  normalizePushResponse,
  normalizeSyncAppSettings,
  normalizeSyncItem,
  normalizeSystemHealth,
} from "../../api/normalize";
import { SmartRSSDB } from "../../db/schema";
import {
  buildGroupedEntries,
  flattenVisibleItemIds,
  getEffectiveDepthType,
  getEffectiveRelevanceTier,
  isItemEnriched,
} from "../../reader/clusterGrouping";
import { LocalSearchIndex } from "../../search/localSearch";
import type { LockHandle } from "../../sync/lock";
import {
  enqueueMarkClusterRead,
  enqueueSplitCluster,
  flushOutbox,
  prepareOutboxForRestore,
} from "../../sync/outbox";
import {
  applyOutboxToItem,
  applyOutboxToSearchItem,
  collectProtectedItemIds,
  evictStaleLocalItems,
  humanizeRejectionReason,
  mergeItemSnapshotIntoBase,
} from "../../sync/reconciliation";
import type { SyncClusterDTO, SyncFeedDTO } from "../../types/sync";
import { makeFeed, makeLocalBase, makeLocalItem, makeSearchItem } from "../fixtures/syncFactories";

const openDbs: SmartRSSDB[] = [];

function createTestDb(): SmartRSSDB {
  const db = new SmartRSSDB(`smartrss-test-1e-${crypto.randomUUID()}`);
  openDbs.push(db);
  return db;
}

const noopLock: LockHandle = {
  mode: "idb_lease",
  ownerTabId: "tab-test",
  fencingToken: 1,
  renewBeforeIo: async () => {},
  assertAndRenewInTx: async () => {},
};

afterEach(async () => {
  while (openDbs.length > 0) {
    const db = openDbs.pop();
    if (db) {
      db.close();
      await db.delete();
    }
  }
});

describe("1e-T12: clusterGrouping pure module (grouping, rep selection, sorting, flattening)", () => {
  it("recognizes both completed and inherited enrichments uniformly (J-08)", () => {
    expect(isItemEnriched(null)).toBe(false);
    expect(isItemEnriched(undefined)).toBe(false);
    expect(isItemEnriched({ enrichment: null })).toBe(false);
    expect(
      isItemEnriched({
        enrichment: {
          status: "failed",
          tldr: null,
          takeaways: [],
          depth_type: null,
          relevance_tier: null,
          relevance_rationale: null,
          research_context: null,
        },
      }),
    ).toBe(false);

    const inheritedEnr = {
      status: "inherited" as const,
      inherited_from_item_id: "11111111-1111-4111-8111-111111111111",
      tldr: "Inherited TLDR",
      takeaways: ["Point A"],
      depth_type: "news-brief" as const,
      relevance_tier: 4,
      relevance_rationale: "Copied",
      research_context: null,
    };
    expect(isItemEnriched(inheritedEnr)).toBe(true);
    expect(isItemEnriched({ enrichment: inheritedEnr })).toBe(true);
    expect(getEffectiveRelevanceTier({ enrichment: inheritedEnr })).toBe(4);
    expect(getEffectiveDepthType({ enrichment: inheritedEnr })).toBe("news-brief");
    expect(getEffectiveRelevanceTier({ enrichment: null })).toBeNull();
    expect(getEffectiveDepthType({ enrichment: null })).toBeNull();
  });

  it("groups multi-item clusters, prefers server representative, falls back deterministically, and flattens visible rows", () => {
    const cid1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
    const cid2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
    const feedA = makeFeed({ id: "f1111111-1111-4111-8111-111111111111", title: "Alpha Feed" });
    const feedB = makeFeed({ id: "f2222222-2222-4222-8222-222222222222", title: "Zeta Feed" });
    const feedsById = new Map<string, SyncFeedDTO>([
      [feedA.id, feedA],
      [feedB.id, feedB],
    ]);

    const repItem = makeLocalItem({
      id: "10000000-0000-4000-8000-000000000001",
      feed_id: feedB.id,
      cluster_id: cid1,
      published_at: "2026-11-28T10:00:00.000Z",
      fetched_at: "2026-11-28T10:00:00.000Z",
      state: "unread",
      enrichment: {
        status: "completed",
        tldr: "Primary",
        takeaways: ["A"],
        depth_type: "deep-dive",
        relevance_tier: 5,
        relevance_rationale: "High",
        research_context: null,
      },
    });
    const childHigh = makeLocalItem({
      id: "10000000-0000-4000-8000-000000000002",
      feed_id: feedA.id,
      cluster_id: cid1,
      published_at: "2026-11-28T12:00:00.000Z",
      fetched_at: "2026-11-28T12:00:00.000Z",
      state: "unread",
      enrichment: {
        status: "inherited",
        inherited_from_item_id: repItem.id,
        tldr: "Primary",
        takeaways: ["A"],
        depth_type: "deep-dive",
        relevance_tier: 4,
        relevance_rationale: "Inherited",
        research_context: null,
      },
    });
    const childRead = makeLocalItem({
      id: "10000000-0000-4000-8000-000000000003",
      feed_id: feedA.id,
      cluster_id: cid1,
      published_at: "2026-11-28T11:00:00.000Z",
      fetched_at: "2026-11-28T11:00:00.000Z",
      state: "read",
      enrichment: null,
    });

    // Second cluster whose server rep is NOT visible -> tests deterministic fallback comparator
    const c2a = makeLocalItem({
      id: "20000000-0000-4000-8000-000000000001",
      feed_id: feedA.id,
      cluster_id: cid2,
      extraction_status: "fallback_rss",
      lead_excerpt: "Short",
      raw_summary: "Short",
      published_at: "2026-11-28T08:00:00.000Z",
      fetched_at: "2026-11-28T08:00:00.000Z",
      enrichment: {
        status: "completed",
        tldr: "C2A",
        takeaways: [],
        depth_type: "news-brief",
        relevance_tier: 3,
        relevance_rationale: "ok",
        research_context: null,
      },
    });
    const c2b = makeLocalItem({
      id: "20000000-0000-4000-8000-000000000002",
      feed_id: feedB.id,
      cluster_id: cid2,
      extraction_status: "ok",
      lead_excerpt: "Longer extracted excerpt for tie break",
      raw_summary: "Longer raw summary",
      published_at: "2026-11-28T09:00:00.000Z",
      fetched_at: "2026-11-28T09:00:00.000Z",
      enrichment: {
        status: "completed",
        tldr: "C2B",
        takeaways: [],
        depth_type: "news-brief",
        relevance_tier: 3,
        relevance_rationale: "ok",
        research_context: null,
      },
    });
    const standalone = makeLocalItem({
      id: "30000000-0000-4000-8000-000000000001",
      feed_id: feedA.id,
      cluster_id: null,
      published_at: "2026-11-28T13:00:00.000Z",
      fetched_at: "2026-11-28T13:00:00.000Z",
      enrichment: null,
    });

    const clustersById = new Map<string, SyncClusterDTO>([
      [
        cid1,
        {
          id: cid1,
          representative_item_id: repItem.id,
          title: "Primary Story",
          max_relevance_tier: 5,
          item_count: 4,
          last_seen_at: "2026-11-28T12:00:00.000Z",
        },
      ],
      [
        cid2,
        {
          id: cid2,
          representative_item_id: "99999999-9999-4999-8999-999999999999", // not in visible list
          title: "Secondary Story",
          max_relevance_tier: 3,
          item_count: 2,
          last_seen_at: "2026-11-28T09:00:00.000Z",
        },
      ],
    ]);

    const items = [childRead, childHigh, repItem, c2a, c2b, standalone];

    // Grouped relevance desc: cid1 (tier 5) -> cid2 (tier 3) -> standalone (null)
    const groupedRel = buildGroupedEntries({
      items,
      clustersById,
      feedsById,
      sortKey: "relevance",
      sortDir: "desc",
      grouped: true,
    });
    expect(groupedRel.map((g) => g.id)).toEqual([repItem.id, c2b.id, standalone.id]);
    expect(groupedRel[0]?.members.map((m) => m.id)).toEqual([
      repItem.id,
      childHigh.id,
      childRead.id,
    ]);
    expect(groupedRel[0]?.unreadMemberIds).toEqual([repItem.id, childHigh.id]);
    expect(groupedRel[0]?.totalClusterCount).toBe(4);
    expect(groupedRel[0]?.newestEffectiveDate).toBe("2026-11-28T12:00:00.000Z");

    // Flatten collapsed vs expanded for j/k navigation
    expect(flattenVisibleItemIds(groupedRel, new Set())).toEqual([
      repItem.id,
      c2b.id,
      standalone.id,
    ]);
    expect(flattenVisibleItemIds(groupedRel, new Set([cid1]))).toEqual([
      repItem.id,
      childHigh.id,
      childRead.id,
      c2b.id,
      standalone.id,
    ]);

    // Flat mode returns all 6 items individually
    const flatDate = buildGroupedEntries({
      items,
      clustersById,
      feedsById,
      sortKey: "date",
      sortDir: "desc",
      grouped: false,
    });
    expect(flatDate).toHaveLength(6);
    expect(flatDate[0]?.id).toBe(standalone.id);

    // Feed sort asc & depth sort asc
    const byFeed = buildGroupedEntries({
      items,
      clustersById,
      feedsById,
      sortKey: "feed",
      sortDir: "asc",
      grouped: true,
    });
    expect(byFeed[0]?.representative.feed_id).toBe(feedA.id);

    const byDepth = buildGroupedEntries({
      items,
      clustersById,
      feedsById,
      sortKey: "depth",
      sortDir: "asc",
      grouped: true,
    });
    expect(byDepth[0]?.id).toBe(repItem.id); // deep-dive < news-brief < zzz
    expect(byDepth[2]?.id).toBe(standalone.id);
  });

  it("breaks representative and child ties identically to backend §5.5 (status rank, extraction, fetched_at, id) and computes full-cluster unreadMemberIds (X-07)", () => {
    const cid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
    const m1 = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000001",
      cluster_id: cid,
      extraction_status: "ok",
      lead_excerpt: "Short",
      raw_summary: "Short",
      published_at: "2026-11-28T10:00:00.000Z",
      fetched_at: "2026-11-28T10:00:00.000Z",
    });
    const m2 = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000002",
      cluster_id: cid,
      extraction_status: "ok",
      lead_excerpt: "Much longer excerpt that must NOT override §5.5 id tie-break",
      raw_summary: "Much longer summary",
      published_at: "2026-11-28T10:00:00.000Z",
      fetched_at: "2026-11-28T10:00:00.000Z",
    });
    const m3 = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000003",
      cluster_id: cid,
      extraction_status: "ok",
      lead_excerpt: "Same",
      raw_summary: "Same",
      published_at: "2026-11-28T10:00:00.000Z",
      fetched_at: "2026-11-28T09:00:00.000Z", // earlier fetched_at wins!
    });

    const groups = buildGroupedEntries({
      items: [m2, m1, m3],
      clustersById: new Map(),
      feedsById: new Map(),
      sortKey: "relevance",
      sortDir: "asc",
      grouped: true,
    });
    expect(groups).toHaveLength(1);
    expect(groups[0]?.representative.id).toBe(m3.id);
    expect(groups[0]?.members.map((m) => m.id)).toEqual([m3.id, m1.id, m2.id]);

    // X-07: completed beats inherited at equal tier even when inherited has longer text
    const tCompleted = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000011",
      cluster_id: cid,
      extraction_status: "fallback_rss",
      lead_excerpt: "Short",
      raw_summary: "Short",
      fetched_at: "2026-11-28T11:00:00.000Z",
      enrichment: {
        status: "completed",
        tldr: "Completed",
        takeaways: [],
        depth_type: "news-brief",
        relevance_tier: 4,
        relevance_rationale: "ok",
        research_context: null,
      },
    });
    const tInherited = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000010",
      cluster_id: cid,
      extraction_status: "ok",
      lead_excerpt: "Much longer excerpt",
      raw_summary: "Much longer summary",
      fetched_at: "2026-11-28T09:00:00.000Z",
      enrichment: {
        status: "inherited",
        tldr: "Inherited",
        takeaways: [],
        depth_type: "news-brief",
        relevance_tier: 4,
        relevance_rationale: "ok",
        research_context: null,
      },
    });
    const gStatusRank = buildGroupedEntries({
      items: [tInherited, tCompleted],
      clustersById: new Map(),
      feedsById: new Map(),
      sortKey: "date",
      sortDir: "asc",
      grouped: true,
    });
    expect(gStatusRank[0]?.representative.id).toBe(tCompleted.id);

    // X-07: full-cluster unreadMemberIds includes off-view unread members when allItems is supplied
    const filteredVisible = [m1];
    const mRead = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000004",
      cluster_id: cid,
      state: "read",
    });
    const gScoped = buildGroupedEntries({
      items: filteredVisible,
      allItems: [m1, m2, mRead],
      clustersById: new Map(),
      feedsById: new Map(),
      sortKey: "date",
      sortDir: "desc",
      grouped: true,
    });
    expect(gScoped[0]?.unreadMemberIds).toEqual([m1.id, m2.id]);
    const gScopedFlat = buildGroupedEntries({
      items: [mRead],
      allItems: [mRead],
      clustersById: new Map(),
      feedsById: new Map(),
      sortKey: "date",
      sortDir: "desc",
      grouped: false,
    });
    expect(gScopedFlat[0]?.unreadMemberIds).toEqual([]);

    // Text length no longer overrides id ASC when tier, status, extraction, and fetched_at match
    const gIdTie = buildGroupedEntries({
      items: [m2, m1],
      clustersById: new Map(),
      feedsById: new Map(),
      sortKey: "relevance",
      sortDir: "desc",
      grouped: true,
    });
    expect(gIdTie[0]?.representative.id).toBe(m1.id);

    // Tier difference in representative selection + child effective_date ordering + null summaries
    const tierHi = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000020",
      cluster_id: cid,
      lead_excerpt: null,
      raw_summary: null,
      published_at: "2026-11-28T08:00:00.000Z",
      fetched_at: "2026-11-28T08:00:00.000Z",
      enrichment: {
        status: "completed",
        tldr: "Hi",
        takeaways: [],
        depth_type: "deep-dive",
        relevance_tier: 5,
        relevance_rationale: "Top",
        research_context: null,
      },
    });
    const tierLoNew = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000021",
      cluster_id: cid,
      lead_excerpt: null,
      raw_summary: null,
      published_at: "2026-11-28T11:00:00.000Z",
      fetched_at: "2026-11-28T11:00:00.000Z",
      enrichment: null,
    });
    const tierLoOld = makeLocalItem({
      id: "00000000-0000-4000-8000-000000000022",
      cluster_id: cid,
      lead_excerpt: null,
      raw_summary: null,
      published_at: "2026-11-28T09:00:00.000Z",
      fetched_at: "2026-11-28T09:00:00.000Z",
      enrichment: null,
    });
    const gTier = buildGroupedEntries({
      items: [tierLoOld, tierLoNew, tierHi],
      clustersById: new Map(),
      feedsById: new Map(),
      sortKey: "relevance",
      sortDir: "desc",
      grouped: true,
    });
    expect(gTier[0]?.members.map((m) => m.id)).toEqual([tierHi.id, tierLoNew.id, tierLoOld.id]);

    // Relevance equal-tier date tie-break + feed/depth equal tie-break + flat mode with missing cluster
    const gSameTier = buildGroupedEntries({
      items: [tierLoOld, tierLoNew],
      clustersById: new Map(),
      feedsById: new Map(),
      sortKey: "relevance",
      sortDir: "desc",
      grouped: false,
    });
    expect(gSameTier.map((g) => g.id)).toEqual([tierLoNew.id, tierLoOld.id]);

    const gFeedTie = buildGroupedEntries({
      items: [tierLoOld, tierLoNew],
      clustersById: new Map(),
      feedsById: new Map(),
      sortKey: "feed",
      sortDir: "desc",
      grouped: false,
    });
    expect(gFeedTie.map((g) => g.id)).toEqual([tierLoOld.id, tierLoNew.id]);

    const gDepthTie = buildGroupedEntries({
      items: [tierLoOld, tierLoNew],
      clustersById: new Map(),
      feedsById: new Map(),
      sortKey: "depth",
      sortDir: "desc",
      grouped: false,
    });
    expect(gDepthTie.map((g) => g.id)).toEqual([tierLoOld.id, tierLoNew.id]);
  });
});

describe("1e-T13: offline split_cluster, mark_cluster_read, orphan cluster eviction, restore & normalizers", () => {
  it("optimistically detaches split_cluster without mutating items_base, reconciles snapshot, and promotes on restore", async () => {
    const db = createTestDb();
    const cid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
    const idA = "40000000-0000-4000-8000-000000000001";
    const idB = "40000000-0000-4000-8000-000000000002";

    const baseA = makeLocalBase({ id: idA, cluster_id: cid, state: "unread" });
    const baseB = makeLocalBase({ id: idB, cluster_id: cid, state: "unread" });
    await db.items_base.bulkPut([baseA, baseB]);
    await db.items.bulkPut([applyOutboxToItem(baseA, []), applyOutboxToItem(baseB, [])]);
    await db.clusters.put({
      id: cid,
      representative_item_id: idA,
      title: "Cluster D",
      max_relevance_tier: 4,
      item_count: 2,
      last_seen_at: "2026-11-28T10:00:00.000Z",
    });

    // Offline split of idB immediately clears display cluster_id while keeping items_base intact (B1)
    const splitRow = await enqueueSplitCluster(db, idB, cid, "Story B");
    const baseAfter = await db.items_base.get(idB);
    const displayAfter = await db.items.get(idB);
    expect(baseAfter?.cluster_id).toBe(cid);
    expect(displayAfter?.cluster_id).toBeNull();

    // Archive overlay & protected item IDs include split_cluster
    const searchItem = makeSearchItem({ id: idB, cluster_id: cid });
    expect(applyOutboxToSearchItem(searchItem, [splitRow]).cluster_id).toBeNull();
    expect(collectProtectedItemIds([splitRow]).has(idB)).toBe(true);

    // Offline mark cluster read marks idA read via chunked scope="items"
    const markRows = await enqueueMarkClusterRead(db, [idA], "Cluster D");
    expect(markRows).toHaveLength(1);
    expect(markRows[0]?.payload.type).toBe("item_mark_bulk_read");
    expect((await db.items.get(idA))?.state).toBe("read");

    // Flush outbox: server applies split_cluster & mark_cluster_read -> replay_journal stores both
    const api = new SmartRSSApiClient("http://localhost:8000", "tok", async (_url, init) => {
      const body = JSON.parse(String(init?.body)) as {
        mutations: Array<{ client_mutation_id: string }>;
      };
      return new Response(
        JSON.stringify({
          instance_epoch: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
          server_now: "2026-11-28T11:00:00Z",
          results: body.mutations.map((m) => ({
            client_mutation_id: m.client_mutation_id,
            outcome: "applied",
            reason: null,
            affected_count: 1,
            current_entity_type: null,
            current_entity: null,
          })),
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });
    const flushRes = await flushOutbox(db, api, noopLock);
    expect(flushRes.status).toBe("ok");
    expect(await db.replay_journal.count()).toBe(2);

    // Restore recovery promotes split_cluster back into outbox with entity_key "item:<id>"
    const restoreRes = await prepareOutboxForRestore(
      db,
      noopLock,
      Date.parse("2026-11-28T12:00:00Z"),
    );
    expect(restoreRes.promotedJournalCount).toBe(2);
    const promoted = await db.outbox.toArray();
    const promotedSplit = promoted.find((r) => r.payload.type === "split_cluster");
    expect(promotedSplit?.entity_key).toBe(`item:${idB}`);

    // mergeItemSnapshotIntoBase updates cluster_id on superseded snapshot
    const newCid = "ffffffff-ffff-4fff-8fff-ffffffffffff";
    const merged = mergeItemSnapshotIntoBase(baseB, {
      id: idB,
      cluster_id: newCid,
      state: "unread",
      is_starred: false,
      read_at: null,
      starred_at: null,
      expired_at: null,
      unexpired_at: null,
      read_state_updated_at: "2026-11-28T10:00:00.000Z",
      starred_updated_at: "2026-11-28T10:00:00.000Z",
      updated_at: "2026-11-28T11:00:00.000Z",
    });
    expect(merged.cluster_id).toBe(newCid);

    // Humanized rejection reasons for 1e split outcomes
    expect(humanizeRejectionReason("cluster_changed")).toContain("different story cluster");
    expect(humanizeRejectionReason("already_singleton")).toContain("standalone story");
  });

  it("evicts orphan clusters while retaining clusters referenced by active items or pending split_cluster outbox", async () => {
    const db = createTestDb();
    const cidOrphan = "11111111-1111-4111-8111-000000000001";
    const cidKeptByOutbox = "11111111-1111-4111-8111-000000000002";
    const cidKeptByItem = "11111111-1111-4111-8111-000000000003";

    const expiredItem = makeLocalBase({
      id: "50000000-0000-4000-8000-000000000001",
      cluster_id: cidOrphan,
      state: "expired",
      expired_at: "2026-11-01T00:00:00.000Z",
    });
    const activeItem = makeLocalBase({
      id: "50000000-0000-4000-8000-000000000002",
      cluster_id: cidKeptByItem,
      state: "unread",
    });
    await db.items_base.bulkPut([expiredItem, activeItem]);
    await db.items.bulkPut([applyOutboxToItem(expiredItem, []), applyOutboxToItem(activeItem, [])]);
    await db.clusters.bulkPut([
      {
        id: cidOrphan,
        representative_item_id: expiredItem.id,
        title: "Orphan",
        max_relevance_tier: null,
        item_count: 2,
        last_seen_at: "2026-11-01T00:00:00.000Z",
      },
      {
        id: cidKeptByOutbox,
        representative_item_id: null,
        title: "Protected by outbox",
        max_relevance_tier: null,
        item_count: 2,
        last_seen_at: "2026-11-28T00:00:00.000Z",
      },
      {
        id: cidKeptByItem,
        representative_item_id: activeItem.id,
        title: "Active",
        max_relevance_tier: 4,
        item_count: 2,
        last_seen_at: "2026-11-28T00:00:00.000Z",
      },
    ]);

    // Pending split_cluster referencing cidKeptByOutbox protects it from orphan eviction
    await enqueueSplitCluster(
      db,
      "50000000-0000-4000-8000-000000000099",
      cidKeptByOutbox,
      "Pending",
    );

    const evicted = await evictStaleLocalItems(db, Date.parse("2026-11-28T12:00:00Z"));
    expect(evicted).toEqual([expiredItem.id]);

    const remainingClusters = (await db.clusters.toArray()).map((c) => c.id).sort();
    expect(remainingClusters).toEqual([cidKeptByOutbox, cidKeptByItem].sort());
  });

  it("normalizes 1e DTOs, getCluster(), and indexes inherited enrichments in localSearch (J-08)", async () => {
    const settings = normalizeSyncAppSettings({
      default_expiration_days: 30,
      backfill_cap: 10,
      default_poll_interval_minutes: 60,
      updated_at: "2026-11-28T10:00:00Z",
    });
    expect(settings.clustering_enabled).toBe(DEFAULT_APP_SETTINGS.clustering_enabled);
    expect(settings.cluster_window_hours).toBe(72);
    expect(settings.cluster_max_span_hours).toBe(168);
    expect(settings.cluster_borderline_llm_enabled).toBe(true);
    expect(settings.cluster_model_thresholds).toEqual({});

    const health = normalizeSystemHealth({
      db: "ok",
      instance_epoch: "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
      current_seq: 12,
      queue_counts: {},
      dead_letter_count: 0,
      recent_runs: [],
      embedding: {
        configured: true,
        enabled: true,
        runtime: "ollama",
        model_name: "nomic-embed-text:latest",
        status: "ok",
        dimensions: 768,
        semantic_pending_count: 3,
        unavailable_since: "2026-11-28T10:00:00+00:00",
        breaker_open: false,
        checked_at: "2026-11-28T10:05:00Z",
        error: null,
      },
    });
    expect(health.embedding?.checked_at).toBe("2026-11-28T10:05:00.000Z");
    expect(health.embedding?.unavailable_since).toBe("2026-11-28T10:00:00.000Z");
    expect(health.embedding?.semantic_pending_count).toBe(3);

    const pushNorm = normalizePushResponse({
      instance_epoch: "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
      server_now: "2026-11-28T10:00:00Z",
      results: [
        {
          client_mutation_id: "BBBBBBBB-BBBB-4BBB-8BBB-BBBBBBBBBBBB",
          outcome: "superseded",
          reason: "cluster_changed",
          affected_count: 0,
          current_entity_type: "item",
          current_entity: {
            id: "CCCCCCCC-CCCC-4CCC-8CCC-CCCCCCCCCCCC",
            cluster_id: "DDDDDDDD-DDDD-4DDD-8DDD-DDDDDDDDDDDD",
            state: "unread",
            is_starred: false,
            read_at: null,
            starred_at: null,
            expired_at: null,
            unexpired_at: null,
            read_state_updated_at: "2026-11-28T10:00:00Z",
            starred_updated_at: "2026-11-28T10:00:00Z",
            updated_at: "2026-11-28T10:00:00Z",
          },
        },
      ],
    });
    const snap = pushNorm.results[0]?.current_entity as { cluster_id?: string | null };
    expect(snap.cluster_id).toBe("dddddddd-dddd-4ddd-8ddd-dddddddddddd");

    const normItem = normalizeSyncItem({
      ...makeLocalBase(),
      enrichment: {
        status: "inherited",
        inherited_from_item_id: "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
        tldr: "PostgreSQL vacuum optimization",
        takeaways: ["Faster freeze"],
        depth_type: "deep-dive",
        relevance_tier: 5,
        relevance_rationale: "Core DB",
        research_context: null,
        created_at: "2026-11-28T10:00:00Z",
      },
    });
    expect(normItem.enrichment?.inherited_from_item_id).toBe(
      "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    );

    // LocalSearch indexes inherited item tldr, tier, and depth (J-08)
    const idx = new LocalSearchIndex();
    idx.rebuild([makeLocalItem(normItem)]);
    const searchRes = idx.search({ q: "vacuum", min_tier: 5, depth: "deep-dive" });
    expect(searchRes.total).toBe(1);

    // getCluster normalizes cluster & member provenance timestamps
    const api = new SmartRSSApiClient("http://localhost:8000", "tok", async () => {
      return new Response(
        JSON.stringify({
          cluster: {
            id: "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
            representative_item_id: "BBBBBBBB-BBBB-4BBB-8BBB-BBBBBBBBBBBB",
            title: "Story",
            max_relevance_tier: 4,
            item_count: 2,
            last_seen_at: "2026-11-28T10:00:00Z",
          },
          items: [
            {
              ...makeLocalBase({ id: "BBBBBBBB-BBBB-4BBB-8BBB-BBBBBBBBBBBB" }),
              cluster_match_reason: "embedding_auto",
              cluster_match_similarity: 0.93,
              cluster_matched_at: "2026-11-28T10:00:00Z",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });
    const detail = await api.getCluster("AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA");
    expect(detail.cluster.id).toBe("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa");
    expect(detail.items[0]?.cluster_match_reason).toBe("embedding_auto");
    expect(detail.items[0]?.cluster_matched_at).toBe("2026-11-28T10:00:00.000Z");

    const directNorm = normalizeClusterDetail(detail);
    expect(directNorm.items[0]?.cluster_match_similarity).toBe(0.93);
  });
});
