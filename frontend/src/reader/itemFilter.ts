/** Pure scope + read-state + enrichment item-list filter predicate (Y-04). */

import type { LocalItemRecord } from "../db/schema";
import type { ReaderScope, ScopeReadFilter } from "../types/ui";
import { getEffectiveDepthType, getEffectiveRelevanceTier } from "./clusterGrouping";

export interface FilterItemsParams {
  items: readonly LocalItemRecord[];
  scope: ReaderScope;
  scopeReadFilter: ScopeReadFilter;
  tierFilter: number | null;
  depthFilter: string | null;
  tagFilter: string | null;
  feedCategoryMap: ReadonlyMap<string, string | null>;
  unsubscribedFeedIds: ReadonlySet<string>;
}

/**
 * Filter working-set items by active scope, optional category/feed read-state filter (Y-04),
 * and enrichment filters (tier, depth, tag).
 */
export function filterItemsForScope({
  items,
  scope,
  scopeReadFilter,
  tierFilter,
  depthFilter,
  tagFilter,
  feedCategoryMap,
  unsubscribedFeedIds,
}: FilterItemsParams): LocalItemRecord[] {
  const normalizedTag = tagFilter?.trim().toLowerCase() || null;

  return items.filter((item) => {
    const isUnsub = unsubscribedFeedIds.has(item.feed_id);
    if (scope.kind === "smart") {
      if (scope.smart === "unread") {
        if (isUnsub || item.state !== "unread") return false;
      } else if (scope.smart === "starred") {
        if (!item.is_starred) return false;
      } else if (scope.smart === "all") {
        if (isUnsub) return false;
      }
    } else if (scope.kind === "category") {
      if (isUnsub || feedCategoryMap.get(item.feed_id) !== scope.categoryId) return false;
      if (scopeReadFilter === "unread" && item.state !== "unread") return false;
      if (scopeReadFilter === "starred" && !item.is_starred) return false;
    } else if (scope.kind === "feed") {
      if (item.feed_id !== scope.feedId) return false;
      if (scopeReadFilter === "unread" && item.state !== "unread") return false;
      if (scopeReadFilter === "starred" && !item.is_starred) return false;
    }

    const effTier = getEffectiveRelevanceTier(item);
    if (tierFilter !== null && (effTier ?? 0) < tierFilter) {
      return false;
    }
    if (depthFilter && getEffectiveDepthType(item) !== depthFilter) {
      return false;
    }
    if (normalizedTag && !(item.tags ?? []).some((t) => t.toLowerCase() === normalizedTag)) {
      return false;
    }
    return true;
  });
}
