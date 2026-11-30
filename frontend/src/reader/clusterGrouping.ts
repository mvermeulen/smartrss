/**
 * Pure deterministic story-cluster grouping & enrichment helpers (1e §8.2, J-08).
 *
 * Covered under the frontend CRITICAL_90 coverage gate (>= 90% lines & branches).
 */

import type { LocalItemRecord } from "../db/schema";
import type { SearchItemDTO } from "../types/api";
import type { ItemEnrichmentDTO, SyncClusterDTO, SyncFeedDTO } from "../types/sync";
import type { SortDir, SortKey } from "../types/ui";

export type EnrichableItem = Pick<LocalItemRecord | SearchItemDTO, "enrichment">;

/**
 * Unified enriched predicate (`J-08`): both `completed` and `inherited` enrichments carry
 * full TL;DR, takeaways, depth_type, relevance_tier, and tags.
 */
export function isItemEnriched(
  itemOrEnrichment: EnrichableItem | ItemEnrichmentDTO | null | undefined,
): boolean {
  if (!itemOrEnrichment) {
    return false;
  }
  const enr = "enrichment" in itemOrEnrichment ? itemOrEnrichment.enrichment : itemOrEnrichment;
  return enr?.status === "completed" || enr?.status === "inherited";
}

export function getEffectiveRelevanceTier(item: EnrichableItem): number | null {
  if (!isItemEnriched(item)) {
    return null;
  }
  return item.enrichment?.relevance_tier ?? null;
}

export function getEffectiveDepthType(item: EnrichableItem): string | null {
  if (!isItemEnriched(item)) {
    return null;
  }
  return item.enrichment?.depth_type ?? null;
}

export interface GroupedListEntry {
  id: string;
  representative: LocalItemRecord;
  members: LocalItemRecord[];
  clusterId: string | null;
  cluster: SyncClusterDTO | null;
  memberCount: number;
  totalClusterCount: number;
  unreadMemberIds: string[];
  maxRelevanceTier: number | null;
  newestEffectiveDate: string;
}

function enrichmentStatusRank(item: LocalItemRecord): number {
  const status = item.enrichment?.status;
  if (status === "completed") return 2;
  if (status === "inherited") return 1;
  return 0;
}

/**
 * Deterministic representative comparator aligned verbatim with backend 1e §5.5 + 1f §7.4.4 (F-08)
 * `select_cluster_representative`:
 *   relevance_tier DESC -> enrichment status (completed > inherited > other) DESC
 *   -> hasResearchContext DESC -> extraction_status === "ok" DESC -> fetched_at ASC -> id ASC.
 */
export function compareRepresentativePriority(a: LocalItemRecord, b: LocalItemRecord): number {
  const ta = getEffectiveRelevanceTier(a) ?? -1;
  const tb = getEffectiveRelevanceTier(b) ?? -1;
  if (ta !== tb) return tb - ta;

  const ra = enrichmentStatusRank(a);
  const rb = enrichmentStatusRank(b);
  if (ra !== rb) return rb - ra;

  const aRes = a.enrichment?.research_context?.trim() ? 1 : 0;
  const bRes = b.enrichment?.research_context?.trim() ? 1 : 0;
  if (aRes !== bRes) return bRes - aRes;

  const aOk = a.extraction_status === "ok" ? 1 : 0;
  const bOk = b.extraction_status === "ok" ? 1 : 0;
  if (aOk !== bOk) return bOk - aOk;

  if (a.fetched_at !== b.fetched_at) {
    return a.fetched_at < b.fetched_at ? -1 : 1;
  }
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

function compareChildOrder(a: LocalItemRecord, b: LocalItemRecord): number {
  const ta = getEffectiveRelevanceTier(a) ?? -1;
  const tb = getEffectiveRelevanceTier(b) ?? -1;
  if (ta !== tb) return tb - ta;

  if (a.effective_date !== b.effective_date) {
    return a.effective_date < b.effective_date ? 1 : -1;
  }
  return a.id.localeCompare(b.id);
}

function buildEntryForMembers(
  firstMember: LocalItemRecord,
  members: LocalItemRecord[],
  clusterId: string | null,
  cluster: SyncClusterDTO | null,
  allClusterUnreadIds?: readonly string[],
): GroupedListEntry {
  let rep = firstMember;
  if (members.length > 1) {
    const preferred = cluster?.representative_item_id
      ? members.find((m) => m.id === cluster.representative_item_id)
      : undefined;
    if (preferred) {
      rep = preferred;
    } else {
      const ranked = [...members].sort(compareRepresentativePriority);
      rep = ranked[0] ?? firstMember;
    }
  }

  const children = members.filter((m) => m.id !== rep.id).sort(compareChildOrder);
  const orderedMembers = [rep, ...children];

  let maxTier: number | null = null;
  let newestDate = rep.effective_date;
  const visibleUnreadIds: string[] = [];

  for (const m of orderedMembers) {
    const tier = getEffectiveRelevanceTier(m);
    if (tier !== null && (maxTier === null || tier > maxTier)) {
      maxTier = tier;
    }
    if (m.effective_date > newestDate) {
      newestDate = m.effective_date;
    }
    if (m.state === "unread") {
      visibleUnreadIds.push(m.id);
    }
  }

  const unreadMemberIds =
    allClusterUnreadIds !== undefined ? [...allClusterUnreadIds] : visibleUnreadIds;

  return {
    id: rep.id,
    representative: rep,
    members: orderedMembers,
    clusterId,
    cluster,
    memberCount: orderedMembers.length,
    totalClusterCount: Math.max(
      orderedMembers.length,
      cluster?.item_count ?? orderedMembers.length,
    ),
    unreadMemberIds,
    maxRelevanceTier: maxTier,
    newestEffectiveDate: newestDate,
  };
}

export interface BuildGroupedEntriesParams {
  items: readonly LocalItemRecord[];
  /** Optional unfiltered local items used to compute full-cluster unread IDs (X-07). */
  allItems?: readonly LocalItemRecord[];
  clustersById: ReadonlyMap<string, SyncClusterDTO>;
  feedsById: ReadonlyMap<string, SyncFeedDTO>;
  sortKey: SortKey;
  sortDir: SortDir;
  grouped: boolean;
}

export function buildGroupedEntries({
  items,
  allItems,
  clustersById,
  feedsById,
  sortKey,
  sortDir,
  grouped,
}: BuildGroupedEntriesParams): GroupedListEntry[] {
  const groups: GroupedListEntry[] = [];
  let unreadByCluster: Map<string, string[]> | undefined;
  if (allItems) {
    unreadByCluster = new Map<string, string[]>();
    for (const item of allItems) {
      if (item.cluster_id && item.state === "unread") {
        const list = unreadByCluster.get(item.cluster_id);
        if (list) {
          list.push(item.id);
        } else {
          unreadByCluster.set(item.cluster_id, [item.id]);
        }
      }
    }
  }

  if (!grouped) {
    for (const item of items) {
      const cluster = item.cluster_id ? (clustersById.get(item.cluster_id) ?? null) : null;
      const allUnread =
        item.cluster_id && unreadByCluster
          ? (unreadByCluster.get(item.cluster_id) ?? [])
          : undefined;
      groups.push(buildEntryForMembers(item, [item], item.cluster_id, cluster, allUnread));
    }
  } else {
    const byCluster = new Map<string, LocalItemRecord[]>();
    const standalone: LocalItemRecord[] = [];

    for (const item of items) {
      if (!item.cluster_id) {
        standalone.push(item);
        continue;
      }
      const bucket = byCluster.get(item.cluster_id);
      if (bucket) {
        bucket.push(item);
      } else {
        byCluster.set(item.cluster_id, [item]);
      }
    }

    for (const item of standalone) {
      groups.push(buildEntryForMembers(item, [item], null, null));
    }

    for (const [cid, bucket] of byCluster.entries()) {
      const first = bucket[0];
      if (!first) continue;
      const cluster = clustersById.get(cid) ?? null;
      const allUnread = unreadByCluster ? (unreadByCluster.get(cid) ?? []) : undefined;
      groups.push(buildEntryForMembers(first, bucket, cid, cluster, allUnread));
    }
  }

  const dirMult = sortDir === "desc" ? -1 : 1;
  groups.sort((a, b) => {
    if (sortKey === "relevance") {
      const ta = a.maxRelevanceTier ?? -1;
      const tb = b.maxRelevanceTier ?? -1;
      if (ta !== tb) return (ta - tb) * dirMult;
      if (a.newestEffectiveDate !== b.newestEffectiveDate) {
        return a.newestEffectiveDate < b.newestEffectiveDate ? 1 : -1;
      }
    } else if (sortKey === "date") {
      if (a.newestEffectiveDate !== b.newestEffectiveDate) {
        return (a.newestEffectiveDate < b.newestEffectiveDate ? -1 : 1) * dirMult;
      }
    } else if (sortKey === "feed") {
      const fa = (feedsById.get(a.representative.feed_id)?.title ?? "").toLowerCase();
      const fb = (feedsById.get(b.representative.feed_id)?.title ?? "").toLowerCase();
      if (fa !== fb) return fa.localeCompare(fb) * dirMult;
    } else if (sortKey === "depth") {
      const da = getEffectiveDepthType(a.representative) ?? "zzz";
      const dbStr = getEffectiveDepthType(b.representative) ?? "zzz";
      if (da !== dbStr) return da.localeCompare(dbStr) * dirMult;
    }
    return b.id.localeCompare(a.id);
  });

  return groups;
}

/**
 * Flatten visible item IDs in display order for `j`/`k` keyboard navigation (1e §8.3):
 * skips collapsed cluster children, includes expanded children directly beneath their parent.
 */
export function flattenVisibleItemIds(
  groups: readonly GroupedListEntry[],
  expandedClusterIds: ReadonlySet<string>,
): string[] {
  const out: string[] = [];
  for (const g of groups) {
    out.push(g.representative.id);
    if (g.members.length >= 2 && g.clusterId && expandedClusterIds.has(g.clusterId)) {
      for (const child of g.members.slice(1)) {
        out.push(child.id);
      }
    }
  }
  return out;
}
