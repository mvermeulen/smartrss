/**
 * Pure bulk mark-read target resolution, keyboard/toolbar eligibility, and confirmation
 * copy (BR-01, BR-02, BR-01-F1, BR-01-F2).
 *
 * Single source of truth shared between `ConfirmDialog` and `executeConfirmedBulkRead`,
 * taking the exact `FilterItemsParams` object used to build the displayed list so the
 * displayed list, confirmation count/filters, and enqueued mutation can never diverge.
 */

import type { BulkReadEnqueueOptions } from "../sync/outbox";
import type { AppView, ReaderScope, ScopeReadFilter } from "../types/ui";
import { filterItemsForScope, type FilterItemsParams } from "./itemFilter";

const DEPTH_FILTER_LABELS: Readonly<Record<string, string>> = {
  "deep-dive": "Deep Dive",
  "paper-report": "Paper/Report",
  "news-brief": "News Brief",
  opinion: "Opinion",
  "release-notes": "Release Notes",
  discussion: "Discussion",
};

export interface CanTriggerBulkReadParams {
  activeView: AppView;
  isSearchActive: boolean;
  scope: ReaderScope;
  syncCursor: number | null;
  instanceEpoch: string | null;
}

/**
 * Shared availability predicate for both the Mark Read toolbar menu and `Shift+A`
 * keyboard shortcut (BR-01). Disallowed outside Reader, in Search mode, in Expired /
 * Archive view, or before initial bootstrap sets cursor and epoch.
 */
export function canTriggerBulkRead({
  activeView,
  isSearchActive,
  scope,
  syncCursor,
  instanceEpoch,
}: CanTriggerBulkReadParams): boolean {
  if (activeView !== "reader") return false;
  if (isSearchActive) return false;
  if (scope.kind === "smart" && scope.smart === "expired") return false;
  return syncCursor !== null && instanceEpoch !== null;
}

export function formatTierFilterLabel(tier: number): string {
  return tier === 5 ? "T5 Must" : `T${tier}+`;
}

export function formatDepthFilterLabel(depth: string): string {
  return DEPTH_FILTER_LABELS[depth] ?? depth;
}

export function formatOlderThanLabel(hours: number): string {
  if (hours % 24 === 0) {
    const days = hours / 24;
    return days === 1 ? "24 hours" : `${days} days`;
  }
  return `${hours} ${hours === 1 ? "hour" : "hours"}`;
}

/**
 * Returns true when the displayed item list is narrower than the wire scope
 * (`all` / `feed` / `category`), requiring explicit `scope: "items"` mutations
 * instead of a wide scoped mutation (BR-01).
 */
export function isBulkReadNarrowed(params: {
  scope: ReaderScope;
  scopeReadFilter: ScopeReadFilter;
  tierFilter: number | null;
  depthFilter: string | null;
  tagFilter: string | null;
}): boolean {
  const { scope, scopeReadFilter, tierFilter, depthFilter, tagFilter } = params;
  if (tagFilter !== null && tagFilter.trim().length > 0) return true;
  if (tierFilter !== null) return true;
  if (depthFilter !== null && depthFilter.trim().length > 0) return true;
  if (scope.kind === "smart" && scope.smart === "starred") return true;
  if ((scope.kind === "category" || scope.kind === "feed") && scopeReadFilter === "starred") {
    return true;
  }
  return false;
}

/**
 * Returns true when an Unread, All Active, or Category scope contains unread items
 * from unsubscribed feeds that `filterItemsForScope` hides from view (BR-01-F2).
 * Sending a scoped `all` / `category` wire mutation would mark those hidden items
 * read unseen, so the caller falls back to explicit `scope: "items"`.
 */
export function hasHiddenUnsubscribedUnread(params: {
  filterParams: FilterItemsParams;
  olderThanTs: string | null;
  syncCursor: number | null;
}): boolean {
  const { filterParams, olderThanTs, syncCursor } = params;
  const { items, scope, feedCategoryMap, unsubscribedFeedIds } = filterParams;
  if (unsubscribedFeedIds.size === 0) return false;
  const hidesUnsubscribed =
    scope.kind === "category" ||
    (scope.kind === "smart" && (scope.smart === "unread" || scope.smart === "all"));
  if (!hidesUnsubscribed) return false;

  for (const item of items) {
    if (item.state !== "unread") continue;
    if (!unsubscribedFeedIds.has(item.feed_id)) continue;
    if (syncCursor !== null && item.ingest_sync_seq > syncCursor) continue;
    if (scope.kind === "category" && feedCategoryMap.get(item.feed_id) !== scope.categoryId) {
      continue;
    }
    if (olderThanTs && !(item.effective_date < olderThanTs)) continue;
    return true;
  }
  return false;
}

export function collectActiveFilterLabels(params: {
  scope: ReaderScope;
  scopeReadFilter: ScopeReadFilter;
  tierFilter: number | null;
  depthFilter: string | null;
  tagFilter: string | null;
}): string[] {
  const { scope, scopeReadFilter, tierFilter, depthFilter, tagFilter } = params;
  const labels: string[] = [];
  if ((scope.kind === "category" || scope.kind === "feed") && scopeReadFilter !== "all") {
    labels.push(scopeReadFilter === "starred" ? "Starred" : "Unread");
  }
  if (tierFilter !== null) {
    labels.push(formatTierFilterLabel(tierFilter));
  }
  if (depthFilter !== null && depthFilter.trim().length > 0) {
    labels.push(formatDepthFilterLabel(depthFilter.trim()));
  }
  if (tagFilter !== null && tagFilter.trim().length > 0) {
    labels.push(`#${tagFilter.trim()}`);
  }
  return labels;
}

export interface ResolveBulkReadPlanParams {
  /** Shared filter object passed verbatim to both `filterItemsForScope` and bulk-read resolution (BR-01-F1). */
  filterParams: FilterItemsParams;
  scopeLabel: string;
  olderThanHours: number | null;
  olderThanTs: string | null;
  syncCursor: number | null;
}

export interface BulkReadPlan {
  isNarrowed: boolean;
  viewLabel: string;
  activeFilterLabels: string[];
  affectedCount: number;
  title: string;
  message: string;
  secondaryMessage: string | null;
  enqueueOptions: BulkReadEnqueueOptions | null;
}

/**
 * Resolve both the confirmation dialog copy (BR-02) and the exact `enqueueBulkMarkRead`
 * payload (BR-01, BR-01-F2) from the shared `FilterItemsParams` that builds the displayed list.
 *
 * Cluster grouping rule: `filterItemsForScope` yields every item matching the active
 * scope and filters, including collapsed members of visible clusters (which are included
 * so the whole visible story clears), while items outside the active scope/filters are
 * excluded (use per-cluster `✓ Cluster` / `Shift+M` to mark all cluster peers across
 * feeds/filters).
 */
export function resolveBulkReadPlan(params: ResolveBulkReadPlanParams): BulkReadPlan {
  const { filterParams, scopeLabel, olderThanHours, olderThanTs, syncCursor } = params;
  const { items, scope, scopeReadFilter, tierFilter, depthFilter, tagFilter, feedCategoryMap } =
    filterParams;

  const activeFilterLabels = collectActiveFilterLabels({
    scope,
    scopeReadFilter,
    tierFilter,
    depthFilter,
    tagFilter,
  });
  const viewLabel =
    activeFilterLabels.length > 0
      ? `${scopeLabel} · ${activeFilterLabels.join(" · ")}`
      : scopeLabel;

  const ageLabel = olderThanHours !== null ? formatOlderThanLabel(olderThanHours) : null;
  const title = ageLabel
    ? `Mark ${viewLabel} older than ${ageLabel} read`
    : `Mark ${viewLabel} read`;

  if (scope.kind === "smart" && scope.smart === "expired") {
    return {
      isNarrowed: false,
      viewLabel,
      activeFilterLabels,
      affectedCount: 0,
      title,
      message: `Bulk mark-read is not available in "${viewLabel}".`,
      secondaryMessage: null,
      enqueueOptions: null,
    };
  }

  const narrowedByFilters = isBulkReadNarrowed({
    scope,
    scopeReadFilter,
    tierFilter,
    depthFilter,
    tagFilter,
  });
  const narrowedByHiddenUnsubscribed =
    !narrowedByFilters &&
    hasHiddenUnsubscribedUnread({
      filterParams,
      olderThanTs,
      syncCursor,
    });
  const isNarrowed = narrowedByFilters || narrowedByHiddenUnsubscribed;

  if (isNarrowed) {
    const filtered = filterItemsForScope(filterParams);

    const matchingIds: string[] = [];
    for (const item of filtered) {
      if (item.state !== "unread") continue;
      if (olderThanTs && !(item.effective_date < olderThanTs)) continue;
      matchingIds.push(item.id);
    }

    const affectedCount = matchingIds.length;
    if (affectedCount === 0) {
      return {
        isNarrowed: true,
        viewLabel,
        activeFilterLabels,
        affectedCount: 0,
        title,
        message: ageLabel
          ? `No unread items older than ${ageLabel} in "${viewLabel}" to mark as read.`
          : `No unread items in "${viewLabel}" to mark as read.`,
        secondaryMessage: null,
        enqueueOptions: null,
      };
    }

    const noun = affectedCount === 1 ? "item" : "items";
    const secondaryMessage = narrowedByHiddenUnsubscribed
      ? `Only the ${affectedCount} unread ${noun} currently in view will be marked read; hidden items from unsubscribed feeds stay unread.`
      : `Only the ${affectedCount} matching ${noun} in this filtered view will be marked read; items outside the view stay unread.`;

    return {
      isNarrowed: true,
      viewLabel,
      activeFilterLabels,
      affectedCount,
      title,
      message: ageLabel
        ? `Mark ${affectedCount} unread ${noun} older than ${ageLabel} in "${viewLabel}" as read?`
        : `Mark ${affectedCount} unread ${noun} in "${viewLabel}" as read?`,
      secondaryMessage,
      enqueueOptions: {
        scope: "items",
        itemIds: matchingIds,
        displayLabel: title,
      },
    };
  }

  // Unfiltered scope with no hidden unsubscribed unread items: preserve bounded scoped
  // wire mutation (`all` / `feed` / `category`) so `up_to_sync_seq` protection and the
  // 20,000-item server path remain unchanged.
  let affectedCount = 0;
  for (const item of items) {
    if (item.state !== "unread") continue;
    if (syncCursor !== null && item.ingest_sync_seq > syncCursor) continue;
    if (scope.kind === "feed" && scope.feedId && item.feed_id !== scope.feedId) continue;
    if (
      scope.kind === "category" &&
      scope.categoryId &&
      feedCategoryMap.get(item.feed_id) !== scope.categoryId
    ) {
      continue;
    }
    if (olderThanTs && !(item.effective_date < olderThanTs)) continue;
    affectedCount += 1;
  }

  let enqueueOptions: BulkReadEnqueueOptions;
  if (scope.kind === "feed" && scope.feedId) {
    enqueueOptions = {
      scope: "feed",
      feedId: scope.feedId,
      olderThanTs,
      displayLabel: title,
    };
  } else if (scope.kind === "category" && scope.categoryId) {
    enqueueOptions = {
      scope: "category",
      categoryId: scope.categoryId,
      olderThanTs,
      displayLabel: title,
    };
  } else {
    enqueueOptions = {
      scope: "all",
      olderThanTs,
      displayLabel: title,
    };
  }

  if (affectedCount === 0) {
    return {
      isNarrowed: false,
      viewLabel,
      activeFilterLabels,
      affectedCount: 0,
      title,
      message: ageLabel
        ? `No unread items older than ${ageLabel} in "${viewLabel}" to mark as read.`
        : `No unread items in "${viewLabel}" to mark as read.`,
      secondaryMessage: `Newer unseen items on the server will stay unread (bounded at sync #${syncCursor ?? 0}).`,
      enqueueOptions: null,
    };
  }

  const noun = affectedCount === 1 ? "item" : "items";
  return {
    isNarrowed: false,
    viewLabel,
    activeFilterLabels,
    affectedCount,
    title,
    message: ageLabel
      ? `Mark ${affectedCount} unread ${noun} older than ${ageLabel} in "${viewLabel}" as read?`
      : `Mark ${affectedCount} unread ${noun} in "${viewLabel}" as read?`,
    secondaryMessage: `Newer unseen items on the server will stay unread (bounded at sync #${syncCursor ?? 0}).`,
    enqueueOptions,
  };
}
