import { useLiveQuery } from "dexie-react-hooks";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiHttpError, SmartRSSApiClient } from "./api/client";
import { PairingScreen } from "./components/auth/PairingScreen";
import { ConfirmDialog } from "./components/common/ConfirmDialog";
import { ShortcutsModal } from "./components/common/ShortcutsModal";
import { CompareView } from "./components/eval/CompareView";
import { FeedManagerView } from "./components/feeds/FeedManagerView";
import { SystemHealthView } from "./components/health/SystemHealthView";
import { AlertStrip } from "./components/layout/AlertStrip";
import { TopBar } from "./components/layout/TopBar";
import { ItemList, type DisplayListEntry } from "./components/reader/ItemList";
import { ReadingPane } from "./components/reader/ReadingPane";
import { Sidebar } from "./components/reader/Sidebar";
import { SettingsDevicesView } from "./components/settings/SettingsDevicesView";
import {
  applyHealthVersionResult,
  DEFAULT_SYNC_META,
  DEFAULT_UI_PREFS,
  setUiPrefs,
} from "./db/clientMeta";
import {
  attachVersionChangeHandler,
  getDefaultDb,
  type AuthMeta,
  type ServerVersionMeta,
  type SmartRSSDB,
  type SyncCursorMeta,
} from "./db/schema";
import { useKeyboardShortcuts } from "./hooks/useKeyboardShortcuts";
import { useStoragePersistence } from "./hooks/useStoragePersistence";
import { canTriggerBulkRead, resolveBulkReadPlan } from "./reader/bulkReadTarget";
import {
  buildGroupedEntries,
  flattenVisibleItemIds,
  isItemEnriched,
} from "./reader/clusterGrouping";
import { filterItemsForScope, type FilterItemsParams } from "./reader/itemFilter";
import { LocalSearchIndex } from "./search/localSearch";
import { NegationOnlyQueryError } from "./search/queryParser";
import { safeExternalHref } from "./security/urlSafety";
import { registerServiceWorker } from "./sw/register";
import { SyncEngine, type SyncEngineSnapshot } from "./sync/engine";
import type { HealthVersionResult } from "./sync/probe";
import {
  dismissFailedMutation,
  enqueueBulkMarkRead,
  enqueueFeedField,
  enqueueFeedInstructionAdd,
  enqueueFeedInstructionArchive,
  enqueueItemFeedback,
  enqueueItemStarred,
  enqueueItemState,
  enqueueMarkClusterRead,
  enqueueSplitCluster,
  manualQuarantineOutboxRow,
  retryFailedMutation,
} from "./sync/outbox";
import { applyOutboxToSearchItem } from "./sync/reconciliation";
import type { SearchResultDTO } from "./types/api";
import type {
  FeedMutableField,
  ItemVoteFeedbackType,
  SyncAppSettingsDTO,
  SyncClusterDTO,
  SyncFeedDTO,
  SyncInterestProfileDTO,
  SyncItemDTO,
  SyncPushItemSnapshot,
} from "./types/sync";
import type { AppView, ReaderScope, SortDir, SortKey, ThemeMode, UiPrefs } from "./types/ui";

export function App({ db: dbProp }: { db?: SmartRSSDB } = {}) {
  const db = useMemo(() => dbProp ?? getDefaultDb(), [dbProp]);
  const searchIndexRef = useRef<LocalSearchIndex | null>(null);
  if (!searchIndexRef.current) {
    searchIndexRef.current = new LocalSearchIndex();
  }
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  const [activeView, setActiveView] = useState<AppView>("reader");
  const [sidebarOpenMobile, setSidebarOpenMobile] = useState(false);
  const [scope, setScope] = useState<ReaderScope>({ kind: "smart", smart: "unread" });
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [sortKey, setSortKey] = useState<SortKey>("relevance");
  const [sortDir, setSortDir] = useState<SortDir>("desc");
  const [tierFilter, setTierFilter] = useState<number | null>(null);
  const [depthFilter, setDepthFilter] = useState<string | null>(null);
  const [tagFilter, setTagFilter] = useState<string | null>(() => {
    try {
      return window.localStorage.getItem("smartrss_tag_filter") || null;
    } catch {
      return null;
    }
  });

  const handleTagFilterChange = useCallback((nextTag: string | null) => {
    setTagFilter(nextTag);
    try {
      if (nextTag) {
        window.localStorage.setItem("smartrss_tag_filter", nextTag);
      } else {
        window.localStorage.removeItem("smartrss_tag_filter");
      }
    } catch {
      // ignore storage restrictions
    }
  }, []);

  const [searchQuery, setSearchQuery] = useState("");
  const [hasTranscriptFilter, setHasTranscriptFilter] = useState<boolean | null>(null);
  const [cachedTranscriptCount, setCachedTranscriptCount] = useState(0);
  const [localSearchForced, setLocalSearchForced] = useState(false);
  const [archiveResults, setArchiveResults] = useState<SearchResultDTO[]>([]);
  const [archivePreviewItem, setArchivePreviewItem] = useState<SyncItemDTO | null>(null);
  const [evictedItemNotice, setEvictedItemNotice] = useState<string | null>(null);
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);

  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [repairModalOpen, setRepairModalOpen] = useState(false);
  const [expandedClusterIds, setExpandedClusterIds] = useState<Set<string>>(() => new Set());
  const [bulkConfirm, setBulkConfirm] = useState<{
    olderThanHours: number | null;
    olderThanTs: string | null;
  } | null>(null);

  const [swUpdateFn, setSwUpdateFn] = useState<(() => void) | null>(null);
  const [schemaUpgradeRequired, setSchemaUpgradeRequired] = useState(false);
  const [pendingCompareCount, setPendingCompareCount] = useState(0);

  const storage = useStoragePersistence();

  // Reactive Dexie queries
  const authRow = useLiveQuery(() => db.client_meta.get("auth"), [db]);
  const syncRow = useLiveQuery(() => db.client_meta.get("sync"), [db]);
  const settingsRow = useLiveQuery(() => db.client_meta.get("app_settings"), [db]);
  const interestProfileRow = useLiveQuery(() => db.client_meta.get("interest_profile"), [db]);
  const uiPrefsRow = useLiveQuery(() => db.client_meta.get("ui_prefs"), [db]);
  const serverVersionRow = useLiveQuery(() => db.client_meta.get("server_version"), [db]);

  const authMeta = (authRow?.value as AuthMeta | null | undefined) ?? null;
  const syncMeta: SyncCursorMeta =
    (syncRow?.value as SyncCursorMeta | undefined) ?? DEFAULT_SYNC_META;
  const appSettings = (settingsRow?.value as SyncAppSettingsDTO | null | undefined) ?? null;
  const interestProfile =
    (interestProfileRow?.value as SyncInterestProfileDTO | null | undefined) ?? null;
  const uiPrefs: UiPrefs = {
    ...DEFAULT_UI_PREFS,
    ...((uiPrefsRow?.value as Partial<UiPrefs> | undefined) ?? {}),
  };
  const serverVersionMeta =
    (serverVersionRow?.value as ServerVersionMeta | null | undefined) ?? null;

  const rawCategories = useLiveQuery(() => db.categories.orderBy("sort_order").toArray(), [db]);
  const rawFeeds = useLiveQuery(() => db.feeds.orderBy("title").toArray(), [db]);
  const rawClusters = useLiveQuery(() => db.clusters.toArray(), [db]);
  const rawItems = useLiveQuery(() => db.items.toArray(), [db]);
  const rawOutboxRows = useLiveQuery(() => db.outbox.orderBy("local_seq").toArray(), [db]);
  const rawFailedRows = useLiveQuery(() => db.failed_mutations.toArray(), [db]);
  const journalCount = useLiveQuery(() => db.replay_journal.count(), [db]) ?? 0;
  const rawNotifications = useLiveQuery(
    () => db.sync_notifications.where("dismissed").equals(0).toArray(),
    [db],
  );

  const categories = useMemo(() => rawCategories ?? [], [rawCategories]);
  const feeds = useMemo(() => rawFeeds ?? [], [rawFeeds]);
  const clusters = useMemo(() => rawClusters ?? [], [rawClusters]);
  const items = useMemo(() => rawItems ?? [], [rawItems]);
  const outboxRows = useMemo(() => rawOutboxRows ?? [], [rawOutboxRows]);
  const failedRows = useMemo(() => rawFailedRows ?? [], [rawFailedRows]);
  const notifications = useMemo(() => rawNotifications ?? [], [rawNotifications]);

  // Apply archive-only mutation resolution to React search state (U-12, P-17)
  const handleArchiveResolved = useCallback(
    (
      itemId: string,
      outcome: "applied" | "superseded" | "rejected",
      snapshot: SyncPushItemSnapshot | null,
    ) => {
      if (outcome === "superseded" || outcome === "rejected") {
        if (snapshot) {
          setArchiveResults((prev) =>
            prev.map((r) =>
              r.item.id === itemId
                ? {
                    ...r,
                    item: {
                      ...r.item,
                      state: snapshot.state,
                      is_starred: snapshot.is_starred,
                      read_at: snapshot.read_at,
                      starred_at: snapshot.starred_at,
                      expired_at: snapshot.expired_at,
                      unexpired_at: snapshot.unexpired_at,
                      read_state_updated_at: snapshot.read_state_updated_at,
                      starred_updated_at: snapshot.starred_updated_at,
                    },
                  }
                : r,
            ),
          );
        }
      }
    },
    [],
  );

  // SyncEngine lifecycle
  const engineRef = useRef<SyncEngine | null>(null);
  if (!engineRef.current) {
    engineRef.current = new SyncEngine({
      db,
      onItemsMutated: (changedIds, deletedIds) => {
        const idx = searchIndexRef.current;
        if (!idx) return;
        for (const id of deletedIds) idx.discard(id);
        if (changedIds.length > 0) {
          void db.items.bulkGet(changedIds).then((rows) => {
            for (const row of rows) {
              if (row) idx.upsert(row);
            }
          });
        }
      },
      onFullReindex: async () => {
        const [all, allTrs] = await Promise.all([db.items.toArray(), db.transcripts.toArray()]);
        const trMap = new Map<string, string>();
        for (const tr of allTrs) trMap.set(tr.item_id, tr.plain_text);
        searchIndexRef.current?.rebuild(all, trMap);
        setCachedTranscriptCount(searchIndexRef.current?.cachedTranscriptCount ?? 0);
      },
      onArchiveMutationResolved: handleArchiveResolved,
    });
  }

  const engine = engineRef.current;
  const [engineSnap, setEngineSnap] = useState<SyncEngineSnapshot>(() => engine.getSnapshot());

  // Single origin value shared by SystemHealthView's apiOrigin and onHealthVersionResult (N-2).
  const healthApiOrigin = authMeta?.api_origin ?? engineSnap.runtimeConfig.api_origin;
  const handleHealthVersionResult = useCallback(
    (result: HealthVersionResult, attemptStartedAtMs: number) =>
      applyHealthVersionResult(db, healthApiOrigin, result, Date.now(), attemptStartedAtMs).catch(
        () => undefined,
      ),
    [db, healthApiOrigin],
  );

  useEffect(() => {
    const unsub = engine.subscribe(setEngineSnap);
    attachVersionChangeHandler(db, () => setSchemaUpgradeRequired(true));
    void Promise.all([db.items.toArray(), db.transcripts.toArray()]).then(([all, allTrs]) => {
      const trMap = new Map<string, string>();
      for (const tr of allTrs) trMap.set(tr.item_id, tr.plain_text);
      searchIndexRef.current?.rebuild(all, trMap);
      setCachedTranscriptCount(searchIndexRef.current?.cachedTranscriptCount ?? 0);
    });
    void engine.start();
    void registerServiceWorker((applyFn) => setSwUpdateFn(() => applyFn));

    return () => {
      unsub();
      engine.stop();
    };
  }, [db, engine]);

  // Apply dark/light theme class on documentElement
  useEffect(() => {
    const root = document.documentElement;
    const prefersDark =
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches;
    const isDark = uiPrefs.theme === "dark" || (uiPrefs.theme === "system" && prefersDark);
    root.classList.toggle("dark", isDark);
  }, [uiPrefs.theme]);

  const apiClient = useMemo(() => {
    if (!authMeta) return null;
    return new SmartRSSApiClient(authMeta.api_origin, authMeta.bearer_token);
  }, [authMeta]);

  const isOnline =
    engineSnap.connectionState === "online" || engineSnap.connectionState === "syncing";

  useEffect(() => {
    if (!isOnline || !apiClient) {
      setPendingCompareCount(0);
      return;
    }
    let cancelled = false;
    void apiClient
      .listEvalTrials()
      .then((res) => {
        if (cancelled) return;
        const count = res.trials
          .filter((t) => t.status === "active" || t.status === "paused")
          .reduce((acc, t) => acc + t.pending_pairs_count, 0);
        setPendingCompareCount(count);
      })
      .catch(() => {
        // Non-fatal: badge stays at 0 if trials endpoint unavailable
      });
    return () => {
      cancelled = true;
    };
  }, [isOnline, apiClient]);

  const feedsById = useMemo(() => {
    const m = new Map<string, SyncFeedDTO>();
    for (const f of feeds) m.set(f.id, f);
    return m;
  }, [feeds]);

  const clustersById = useMemo(() => {
    const m = new Map<string, SyncClusterDTO>();
    for (const c of clusters) m.set(c.id, c);
    return m;
  }, [clusters]);

  const feedCategoryMap = useMemo(() => {
    const m = new Map<string, string | null>();
    for (const f of feeds) m.set(f.id, f.category_id);
    return m;
  }, [feeds]);

  const itemsById = useMemo(() => {
    const m = new Map<string, (typeof items)[number]>();
    for (const i of items) m.set(i.id, i);
    return m;
  }, [items]);

  const unsubscribedFeedIds = useMemo(
    () => new Set(feeds.filter((f) => f.status === "unsubscribed").map((f) => f.id)),
    [feeds],
  );

  // Live unread counts (excluding unsubscribed feeds per data-model.md §3.2)
  const { unreadCountByFeed, smartCounts, hasEnrichedItems } = useMemo(() => {
    const byFeed = new Map<string, number>();
    let unread = 0;
    let starred = 0;
    let all = 0;
    let enriched = false;
    for (const item of items) {
      if (isItemEnriched(item)) enriched = true;
      if (item.is_starred) starred += 1;
      const isUnsub = unsubscribedFeedIds.has(item.feed_id);
      if (!isUnsub) {
        all += 1;
        if (item.state === "unread") {
          unread += 1;
          byFeed.set(item.feed_id, (byFeed.get(item.feed_id) ?? 0) + 1);
        }
      }
    }
    return {
      unreadCountByFeed: byFeed,
      smartCounts: { unread, starred, all },
      hasEnrichedItems: enriched,
    };
  }, [items, unsubscribedFeedIds]);

  const isSearchActive = searchQuery.trim().length > 0 || hasTranscriptFilter !== null;
  const isExpiredArchiveView = scope.kind === "smart" && scope.smart === "expired";

  const useLocalSearch = !isOnline || localSearchForced;

  const handleTranscriptCached = useCallback(
    (itemId: string, plainText: string, evictedIds: string[]) => {
      const idx = searchIndexRef.current;
      if (!idx) return;
      for (const eid of evictedIds) {
        idx.setTranscriptText(eid, null);
      }
      idx.setTranscriptText(itemId, plainText);
      setCachedTranscriptCount(idx.cachedTranscriptCount);
    },
    [],
  );

  // Detached / forced local MiniSearch effect (re-runs when local cached items change)
  useEffect(() => {
    if ((!isSearchActive && !isExpiredArchiveView) || !useLocalSearch) {
      return;
    }
    setSearchLoading(false);
    try {
      const searchIndex = searchIndexRef.current;
      if (!searchIndex) {
        setArchiveResults([]);
        return;
      }
      const res = searchIndex.search({
        q: searchQuery.trim() ? searchQuery : "",
        state: isExpiredArchiveView ? "expired" : null,
        feed_id: scope.kind === "feed" ? scope.feedId : null,
        category_id: scope.kind === "category" ? scope.categoryId : null,
        feedCategoryMap,
        tag: tagFilter,
        depth: depthFilter,
        min_tier: tierFilter,
        has_transcript: hasTranscriptFilter,
        sort: searchQuery.trim() ? "relevance" : "newest",
        limit: 100,
      });
      setArchiveResults(res.results);
      setSearchError(null);
    } catch (err) {
      setArchiveResults([]);
      setSearchError(
        err instanceof NegationOnlyQueryError
          ? err.message
          : err instanceof Error
            ? err.message
            : String(err),
      );
    }
  }, [
    depthFilter,
    feedCategoryMap,
    hasTranscriptFilter,
    isExpiredArchiveView,
    isSearchActive,
    items,
    cachedTranscriptCount,
    scope,
    searchQuery,
    tagFilter,
    tierFilter,
    useLocalSearch,
  ]);

  // Connected full-archive FTS effect (does NOT depend on `items` so background syncs never re-fire search, V-10)
  useEffect(() => {
    if (!isSearchActive && !isExpiredArchiveView) {
      setArchiveResults([]);
      setSearchError(null);
      setSearchLoading(false);
      return;
    }
    if (useLocalSearch || !apiClient) {
      return;
    }
    let cancelled = false;
    setSearchLoading(true);
    setSearchError(null);
    const timer = window.setTimeout(() => {
      void apiClient
        .searchArchive({
          q: searchQuery.trim() ? searchQuery : null,
          state: isExpiredArchiveView ? "expired" : null,
          feed_id: scope.kind === "feed" ? scope.feedId : null,
          category_id: scope.kind === "category" ? scope.categoryId : null,
          tag: tagFilter,
          depth: depthFilter,
          min_tier: tierFilter,
          has_transcript: hasTranscriptFilter,
          sort: searchQuery.trim() ? "relevance" : "newest",
          limit: 50,
        })
        .then((res) => {
          if (!cancelled) {
            setArchiveResults(res.results);
            setSearchLoading(false);
          }
        })
        .catch((err) => {
          if (!cancelled) {
            setArchiveResults([]);
            setSearchLoading(false);
            setSearchError(
              err instanceof ApiHttpError
                ? err.message
                : err instanceof Error
                  ? err.message
                  : String(err),
            );
          }
        });
    }, 180);

    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [
    apiClient,
    depthFilter,
    hasTranscriptFilter,
    isExpiredArchiveView,
    isSearchActive,
    scope,
    searchQuery,
    tagFilter,
    tierFilter,
    useLocalSearch,
  ]);

  // Shared filter inputs passed verbatim to both the displayed list (`filterItemsForScope`)
  // and bulk mark-read (`resolveBulkReadPlan`) so they can never drift (BR-01-F1).
  const listFilterParams = useMemo<FilterItemsParams>(
    () => ({
      items,
      scope,
      scopeReadFilter: uiPrefs.scope_read_filter,
      tierFilter,
      depthFilter,
      tagFilter,
      feedCategoryMap,
      unsubscribedFeedIds,
    }),
    [
      depthFilter,
      feedCategoryMap,
      items,
      scope,
      tagFilter,
      tierFilter,
      uiPrefs.scope_read_filter,
      unsubscribedFeedIds,
    ],
  );

  // Build sorted, filtered item list entries
  const listEntries: DisplayListEntry[] = useMemo(() => {
    if (isSearchActive || isExpiredArchiveView) {
      return archiveResults.map((r) => {
        const localCopy = itemsById.get(r.item.id);
        if (localCopy) {
          return {
            id: localCopy.id,
            item: localCopy,
            isArchiveOnly: false,
            snippet: r.snippet,
          };
        }
        // P-17 + U-12: overlay pending outbox reactively without writing to Dexie
        return {
          id: r.item.id,
          item: applyOutboxToSearchItem(r.item, outboxRows),
          isArchiveOnly: true,
          snippet: r.snippet,
        };
      });
    }

    const filtered = filterItemsForScope(listFilterParams);

    const groupedEntries = buildGroupedEntries({
      items: filtered,
      allItems: items,
      clustersById,
      feedsById,
      sortKey,
      sortDir,
      grouped: uiPrefs.groupClusters,
    });

    return groupedEntries.map((group) => ({
      id: group.id,
      item: group.representative,
      isArchiveOnly: false,
      clusterGroup: group,
    }));
  }, [
    archiveResults,
    clustersById,
    feedsById,
    isExpiredArchiveView,
    isSearchActive,
    items,
    itemsById,
    listFilterParams,
    outboxRows,
    sortDir,
    sortKey,
    uiPrefs.groupClusters,
  ]);

  const visibleNavItemIds = useMemo(() => {
    if (isSearchActive || isExpiredArchiveView) {
      return listEntries.map((e) => e.id);
    }
    const groups = listEntries
      .map((e) => e.clusterGroup)
      .filter((g): g is NonNullable<typeof g> => g !== undefined);
    return flattenVisibleItemIds(groups, expandedClusterIds);
  }, [expandedClusterIds, isExpiredArchiveView, isSearchActive, listEntries]);

  const selectedEntry = useMemo<DisplayListEntry | null>(() => {
    if (!selectedId) return null;
    const inList = listEntries.find((e) => e.id === selectedId);
    if (inList) return inList;
    const cached = itemsById.get(selectedId);
    if (cached) {
      return { id: cached.id, item: cached, isArchiveOnly: false };
    }
    if (archivePreviewItem && archivePreviewItem.id === selectedId) {
      return {
        id: archivePreviewItem.id,
        item: applyOutboxToSearchItem(archivePreviewItem, outboxRows),
        isArchiveOnly: true,
      };
    }
    return null;
  }, [archivePreviewItem, itemsById, listEntries, outboxRows, selectedId]);

  const handleSelectItemId = useCallback(
    (targetId: string) => {
      const normalized = targetId.toLowerCase();
      setEvictedItemNotice(null);
      if (itemsById.has(normalized) || listEntries.some((e) => e.id === normalized)) {
        setArchivePreviewItem(null);
        setSelectedId(normalized);
        return;
      }
      if (isOnline && apiClient) {
        void apiClient
          .getItemSyncView(normalized)
          .then((dto) => {
            setArchivePreviewItem(dto);
            setSelectedId(dto.id);
          })
          .catch(() => {
            setEvictedItemNotice(
              "Could not load that article from the server archive. It may have been deleted.",
            );
          });
        return;
      }
      setEvictedItemNotice(
        "That article is outside your local offline cache. Reconnect to home LAN to open it.",
      );
    },
    [apiClient, isOnline, itemsById, listEntries],
  );

  const { selectedCluster, selectedClusterMembers } = useMemo(() => {
    const cid = selectedEntry?.item.cluster_id ?? null;
    if (!cid) {
      return { selectedCluster: null, selectedClusterMembers: [] as (typeof items)[number][] };
    }
    const cluster = clustersById.get(cid) ?? null;
    const localMembers = items.filter((it) => it.cluster_id === cid);
    if (localMembers.length === 0) {
      return { selectedCluster: cluster, selectedClusterMembers: [] as (typeof items)[number][] };
    }
    const grouped = buildGroupedEntries({
      items: localMembers,
      clustersById,
      feedsById,
      sortKey: "relevance",
      sortDir: "desc",
      grouped: true,
    });
    return {
      selectedCluster: cluster,
      selectedClusterMembers: grouped[0]?.members ?? localMembers,
    };
  }, [clustersById, feedsById, items, selectedEntry?.item.cluster_id]);

  // Mutations (all go through persistent outbox -> immediate optimistic update + debounced push)
  const toggleItemRead = useCallback(
    async (entry: DisplayListEntry | null) => {
      if (!entry) return;
      const nextState = entry.item.state === "unread" ? "read" : "unread";
      await enqueueItemState(db, entry.item.id, nextState, entry.item.title);
      const updated = await db.items.get(entry.item.id);
      if (updated) searchIndexRef.current?.upsert(updated);
      engineRef.current?.notifyOutboxEnqueued();
    },
    [db],
  );

  const toggleItemStar = useCallback(
    async (entry: DisplayListEntry | null) => {
      if (!entry) return;
      await enqueueItemStarred(db, entry.item.id, !entry.item.is_starred, entry.item.title);
      const updated = await db.items.get(entry.item.id);
      if (updated) searchIndexRef.current?.upsert(updated);
      engineRef.current?.notifyOutboxEnqueued();
    },
    [db],
  );

  const openSelectedExternal = useCallback(() => {
    if (!selectedEntry) return;
    const href =
      safeExternalHref(selectedEntry.item.canonical_url) ??
      safeExternalHref(selectedEntry.item.raw_url);
    if (href) {
      window.open(href, "_blank", "noopener,noreferrer");
    }
    if (selectedEntry.item.state === "unread") {
      void toggleItemRead(selectedEntry);
    }
  }, [selectedEntry, toggleItemRead]);

  const mutateFeedField = useCallback(
    async (feed: SyncFeedDTO, field: FeedMutableField, value: string | number | boolean | null) => {
      await enqueueFeedField(db, feed.id, field, value, feed.title);
      engineRef.current?.notifyOutboxEnqueued();
    },
    [db],
  );

  const handleMarkClusterRead = useCallback(
    async (itemIds: string[], title: string) => {
      if (itemIds.length === 0) return;
      await enqueueMarkClusterRead(db, itemIds, title);
      const updated = await db.items.bulkGet(itemIds);
      for (const row of updated) {
        if (row) searchIndexRef.current?.upsert(row);
      }
      engineRef.current?.notifyOutboxEnqueued();
    },
    [db],
  );

  const handleSplitFromCluster = useCallback(
    async (itemId: string, sourceClusterId: string, title: string) => {
      await enqueueSplitCluster(db, itemId, sourceClusterId, title);
      const updated = await db.items.get(itemId);
      if (updated) searchIndexRef.current?.upsert(updated);
      engineRef.current?.notifyOutboxEnqueued();
    },
    [db],
  );

  const [feedNotesOpenTrigger, setFeedNotesOpenTrigger] = useState(0);

  const handleSubmitItemFeedback = useCallback(
    async (
      entry: DisplayListEntry | null,
      feedbackType: ItemVoteFeedbackType,
      reasonText: string | null,
    ) => {
      if (!entry) return;
      await enqueueItemFeedback(db, entry.item.id, feedbackType, reasonText, entry.item.title);
      const updated = await db.items.get(entry.item.id);
      if (updated) searchIndexRef.current?.upsert(updated);
      engineRef.current?.notifyOutboxEnqueued();
    },
    [db],
  );

  const handleAddFeedNote = useCallback(
    async (feed: SyncFeedDTO, reasonText: string) => {
      await enqueueFeedInstructionAdd(db, feed.id, reasonText, `${feed.title} note`);
      engineRef.current?.notifyOutboxEnqueued();
    },
    [db],
  );

  const handleArchiveFeedNote = useCallback(
    async (feed: SyncFeedDTO, noteId: string) => {
      await enqueueFeedInstructionArchive(db, feed.id, noteId, `${feed.title} note`);
      engineRef.current?.notifyOutboxEnqueued();
    },
    [db],
  );

  const toggleClusterExpanded = useCallback((clusterId: string) => {
    setExpandedClusterIds((prev) => {
      const next = new Set(prev);
      if (next.has(clusterId)) {
        next.delete(clusterId);
      } else {
        next.add(clusterId);
      }
      return next;
    });
  }, []);

  const scopeLabel = useMemo(() => {
    if (isSearchActive) {
      return `Search: "${searchQuery.trim()}"`;
    }
    if (scope.kind === "feed" && scope.feedId) {
      return feedsById.get(scope.feedId)?.title ?? "Feed";
    }
    if (scope.kind === "category" && scope.categoryId) {
      return categories.find((c) => c.id === scope.categoryId)?.name ?? "Category";
    }
    switch (scope.smart) {
      case "starred":
        return "Starred";
      case "all":
        return "All Active";
      case "expired":
        return "Expired / Archive";
      default:
        return "Unread";
    }
  }, [categories, feedsById, isSearchActive, scope, searchQuery]);

  const canBulkRead = canTriggerBulkRead({
    activeView,
    isSearchActive,
    scope,
    syncCursor: syncMeta.sync_cursor,
    instanceEpoch: syncMeta.instance_epoch,
  });

  const openBulkConfirm = useCallback((olderThanHours?: number) => {
    const hours = olderThanHours ?? null;
    const olderThanTs =
      hours !== null ? new Date(Date.now() - hours * 3_600_000).toISOString() : null;
    setBulkConfirm({ olderThanHours: hours, olderThanTs });
  }, []);

  const bulkReadPlan = useMemo(() => {
    if (!bulkConfirm) return null;
    return resolveBulkReadPlan({
      filterParams: listFilterParams,
      scopeLabel,
      olderThanHours: bulkConfirm.olderThanHours,
      olderThanTs: bulkConfirm.olderThanTs,
      syncCursor: syncMeta.sync_cursor,
    });
  }, [bulkConfirm, listFilterParams, scopeLabel, syncMeta.sync_cursor]);

  const executeConfirmedBulkRead = useCallback(async () => {
    if (!bulkReadPlan || !bulkReadPlan.enqueueOptions) {
      setBulkConfirm(null);
      return;
    }
    await enqueueBulkMarkRead(db, bulkReadPlan.enqueueOptions);
    setBulkConfirm(null);
    const all = await db.items.toArray();
    searchIndexRef.current?.rebuild(all);
    engineRef.current?.notifyOutboxEnqueued();
  }, [bulkReadPlan, db]);

  // Keyboard shortcuts (FR-UI-01, 1e §8.3)
  useKeyboardShortcuts(
    useMemo(
      () => ({
        onNext: () => {
          if (activeView !== "reader" || visibleNavItemIds.length === 0) return;
          const idx = selectedId ? visibleNavItemIds.indexOf(selectedId) : -1;
          const nextId = visibleNavItemIds[Math.min(visibleNavItemIds.length - 1, idx + 1)];
          if (nextId) setSelectedId(nextId);
        },
        onPrev: () => {
          if (activeView !== "reader" || visibleNavItemIds.length === 0) return;
          const idx = selectedId ? visibleNavItemIds.indexOf(selectedId) : -1;
          const prevId = visibleNavItemIds[Math.max(0, idx <= 0 ? 0 : idx - 1)];
          if (prevId) setSelectedId(prevId);
        },
        onToggleRead: () => {
          if (activeView === "reader") void toggleItemRead(selectedEntry);
        },
        onMarkClusterRead: () => {
          if (activeView !== "reader" || !selectedEntry) return;
          const unreadIds = selectedClusterMembers
            .filter((m) => m.state === "unread")
            .map((m) => m.id);
          if (unreadIds.length > 0) {
            void handleMarkClusterRead(
              unreadIds,
              selectedCluster?.title ?? selectedEntry.item.title,
            );
          }
        },
        onToggleStar: () => {
          if (activeView === "reader") void toggleItemStar(selectedEntry);
        },
        onToggleThumbsUp: () => {
          if (activeView !== "reader" || !selectedEntry) return;
          const next: ItemVoteFeedbackType =
            selectedEntry.item.user_feedback?.feedback_type === "thumbs_up"
              ? "clear_vote"
              : "thumbs_up";
          void handleSubmitItemFeedback(selectedEntry, next, null);
        },
        onToggleThumbsDown: () => {
          if (activeView !== "reader" || !selectedEntry) return;
          const next: ItemVoteFeedbackType =
            selectedEntry.item.user_feedback?.feedback_type === "thumbs_down"
              ? "clear_vote"
              : "thumbs_down";
          void handleSubmitItemFeedback(selectedEntry, next, null);
        },
        onOpenFeedNotes: () => {
          if (activeView === "reader" && selectedEntry) {
            setFeedNotesOpenTrigger((n) => n + 1);
          }
        },
        onOpenExternal: () => {
          if (activeView === "reader") openSelectedExternal();
        },
        onFocusSearch: () => {
          setActiveView("reader");
          searchInputRef.current?.focus();
        },
        onSync: () => {
          void engineRef.current?.triggerSync();
        },
        onBulkRead: () => {
          if (canBulkRead) {
            openBulkConfirm(undefined);
          }
        },
        onToggleHelp: () => setShortcutsOpen((v) => !v),
        onEscape: () => {
          setShortcutsOpen(false);
          setBulkConfirm(null);
          searchInputRef.current?.blur();
        },
      }),
      [
        activeView,
        canBulkRead,
        handleMarkClusterRead,
        handleSubmitItemFeedback,
        openBulkConfirm,
        openSelectedExternal,
        selectedCluster?.title,
        selectedClusterMembers,
        selectedEntry,
        selectedId,
        toggleItemRead,
        toggleItemStar,
        visibleNavItemIds,
      ],
    ),
    Boolean(authMeta) && !repairModalOpen,
  );

  // Pairing / Re-pair screen
  if (engineSnap.connectionState === "unpaired" || repairModalOpen) {
    return (
      <PairingScreen
        runtimeConfig={engineSnap.runtimeConfig}
        configLoaded={engineSnap.configLoaded}
        isRepair={repairModalOpen}
        bootstrapProgress={engineSnap.bootstrapProgress}
        onPaired={async (auth, isRepair) => {
          setRepairModalOpen(false);
          await engineRef.current?.completePairing(auth, isRepair);
        }}
        onSignOutAndClear={
          repairModalOpen
            ? async () => {
                setRepairModalOpen(false);
                await engineRef.current?.signOutAndClear();
              }
            : undefined
        }
      />
    );
  }

  const handleCycleTheme = () => {
    const order: ThemeMode[] = ["system", "light", "dark"];
    const next = order[(order.indexOf(uiPrefs.theme) + 1) % order.length] ?? "system";
    void setUiPrefs(db, { ...uiPrefs, theme: next });
  };

  return (
    <div className="flex h-full flex-col overflow-hidden bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
      <TopBar
        activeView={activeView}
        onSelectView={setActiveView}
        connectionState={engineSnap.connectionState}
        statusDetail={engineSnap.statusDetail}
        pendingOutboxCount={outboxRows.length}
        pendingCompareCount={pendingCompareCount}
        searchQuery={searchQuery}
        onSearchQueryChange={setSearchQuery}
        searchInputRef={searchInputRef}
        localSearchForced={localSearchForced}
        onToggleLocalSearchForced={() => setLocalSearchForced((v) => !v)}
        theme={uiPrefs.theme}
        onCycleTheme={handleCycleTheme}
        onManualSync={() => void engineRef.current?.triggerSync()}
        onOpenShortcuts={() => setShortcutsOpen(true)}
        onToggleSidebar={() => setSidebarOpenMobile((v) => !v)}
      />

      <AlertStrip
        connectionState={engineSnap.connectionState}
        statusDetail={engineSnap.statusDetail}
        runtimeConfig={engineSnap.runtimeConfig}
        pendingOriginChange={engineSnap.pendingOriginChange}
        onConfirmOriginChange={() => void engineRef.current?.confirmOriginChange()}
        onSignOutAndClear={() => void engineRef.current?.signOutAndClear()}
        clockDriftMs={engineSnap.clockDriftMs}
        storageStatus={storage.status}
        swUpdateAvailable={swUpdateFn !== null}
        onApplySwUpdate={() => swUpdateFn?.()}
        schemaUpgradeRequired={schemaUpgradeRequired}
        cspReloadRequired={engineSnap.cspReloadRequired}
        notifications={notifications}
        onDismissNotification={(id) => void db.sync_notifications.update(id, { dismissed: 1 })}
        onOpenRepair={() => setRepairModalOpen(true)}
      />

      {activeView === "reader" && (
        <div className="flex min-h-0 flex-1 overflow-hidden">
          <Sidebar
            openMobile={sidebarOpenMobile}
            scope={scope}
            onSelectScope={(next) => {
              setScope(next);
              setSearchQuery("");
              setSidebarOpenMobile(false);
            }}
            categories={categories}
            feeds={feeds}
            unreadCountByFeed={unreadCountByFeed}
            smartCounts={smartCounts}
            isOnline={isOnline}
            onOpenAddFeed={() => setActiveView("feeds")}
            onReactivateFeed={(f) => void mutateFeedField(f, "status", "active")}
          />

          <ItemList
            scopeLabel={scopeLabel}
            entries={listEntries}
            feedsById={feedsById}
            selectedId={selectedId}
            onSelect={(entry) => {
              setSelectedId(entry.id);
              if (uiPrefs.auto_mark_read_on_select && entry.item.state === "unread") {
                void toggleItemRead(entry);
              }
            }}
            onToggleStar={(entry) => void toggleItemStar(entry)}
            sortKey={sortKey}
            sortDir={sortDir}
            onToggleSort={(key) => {
              if (key === sortKey) {
                setSortDir((d) => (d === "desc" ? "asc" : "desc"));
              } else {
                setSortKey(key);
                setSortDir(key === "feed" || key === "depth" ? "asc" : "desc");
              }
            }}
            groupClusters={uiPrefs.groupClusters}
            onToggleGroupClusters={() =>
              void setUiPrefs(db, { ...uiPrefs, groupClusters: !uiPrefs.groupClusters })
            }
            expandedClusterIds={expandedClusterIds}
            onToggleClusterExpanded={toggleClusterExpanded}
            onMarkClusterRead={(ids, title) => void handleMarkClusterRead(ids, title)}
            isSearchMode={isSearchActive || isExpiredArchiveView}
            searchError={searchError}
            searchLoading={searchLoading}
            canBulkRead={canBulkRead}
            onTriggerBulkRead={openBulkConfirm}
            tierFilter={tierFilter}
            onTierFilterChange={setTierFilter}
            depthFilter={depthFilter}
            onDepthFilterChange={setDepthFilter}
            tagFilter={tagFilter}
            onTagFilterChange={handleTagFilterChange}
            hasTranscriptFilter={hasTranscriptFilter}
            onHasTranscriptFilterChange={setHasTranscriptFilter}
            detachedTranscriptNotice={
              !isOnline
                ? `Detached: transcript search covers only transcripts you have already opened (${cachedTranscriptCount} cached).`
                : null
            }
            hasEnrichedItems={hasEnrichedItems}
            showReadStateFilter={scope.kind === "category" || scope.kind === "feed"}
            readStateFilter={uiPrefs.scope_read_filter}
            onReadStateFilterChange={(next) =>
              void setUiPrefs(db, { ...uiPrefs, scope_read_filter: next })
            }
            digestHighlightTier={appSettings?.digest_highlight_tier ?? 4}
          />

          <ReadingPane
            item={selectedEntry?.item ?? null}
            isArchiveOnly={selectedEntry?.isArchiveOnly ?? false}
            feed={selectedEntry ? feedsById.get(selectedEntry.item.feed_id) : undefined}
            feedsById={feedsById}
            cluster={selectedCluster}
            clusterMembers={selectedClusterMembers}
            categories={categories}
            appSettings={appSettings}
            isOnline={isOnline}
            apiClient={apiClient}
            onToggleRead={() => void toggleItemRead(selectedEntry)}
            onToggleStar={() => void toggleItemStar(selectedEntry)}
            onOpenExternal={() => {
              if (selectedEntry && selectedEntry.item.state === "unread") {
                void toggleItemRead(selectedEntry);
              }
            }}
            onMutateFeedField={(f, field, val) => void mutateFeedField(f, field, val)}
            onSelectTag={handleTagFilterChange}
            onSelectItemId={handleSelectItemId}
            onMarkClusterRead={(ids, title) => void handleMarkClusterRead(ids, title)}
            onSplitFromCluster={(itemId, cid, title) =>
              void handleSplitFromCluster(itemId, cid, title)
            }
            onSubmitFeedback={(fbType, reason) =>
              void handleSubmitItemFeedback(selectedEntry, fbType, reason)
            }
            onAddFeedNote={(f, text) => void handleAddFeedNote(f, text)}
            onArchiveFeedNote={(f, noteId) => void handleArchiveFeedNote(f, noteId)}
            feedNotesOpenTrigger={feedNotesOpenTrigger}
            evictedItemNotice={evictedItemNotice}
            onDismissEvictedNotice={() => setEvictedItemNotice(null)}
            onSyncAfterOnlineWrite={() => engineRef.current?.triggerSync() ?? Promise.resolve()}
            db={db}
            onTranscriptCached={handleTranscriptCached}
          />
        </div>
      )}

      {activeView === "compare" && (
        <CompareView
          isOnline={isOnline}
          apiClient={apiClient}
          isActive={activeView === "compare"}
          onPendingCountChange={setPendingCompareCount}
          onSyncAfterOnlineWrite={() => engineRef.current?.triggerSync() ?? Promise.resolve()}
        />
      )}

      {activeView === "feeds" && (
        <FeedManagerView
          isOnline={isOnline}
          apiClient={apiClient}
          categories={categories}
          feeds={feeds}
          appSettings={appSettings}
          onAddFeedNote={(f, text) => void handleAddFeedNote(f, text)}
          onArchiveFeedNote={(f, noteId) => void handleArchiveFeedNote(f, noteId)}
          onMutateFeedField={(f, field, val) => void mutateFeedField(f, field, val)}
          onSyncAfterOnlineWrite={() => engineRef.current?.triggerSync() ?? Promise.resolve()}
        />
      )}

      {activeView === "health" && (
        <SystemHealthView
          isOnline={isOnline}
          apiClient={apiClient}
          syncMeta={syncMeta}
          storageStatus={storage.status}
          storageEstimate={storage.estimate}
          localCounts={{
            items: items.length,
            outbox: outboxRows.length,
            journal: journalCount,
            quarantined: failedRows.length,
          }}
          serverVersionMeta={serverVersionMeta}
          apiOrigin={healthApiOrigin}
          onHealthVersionResult={handleHealthVersionResult}
        />
      )}

      {activeView === "settings" && (
        <SettingsDevicesView
          isOnline={isOnline}
          apiClient={apiClient}
          authMeta={authMeta}
          appSettings={appSettings}
          interestProfile={interestProfile}
          outboxRows={outboxRows}
          failedRows={failedRows}
          onSyncNow={() => void engineRef.current?.triggerSync()}
          onForceFullResync={() => engineRef.current?.forceFullResync() ?? Promise.resolve()}
          onSignOutAndClear={() => engineRef.current?.signOutAndClear() ?? Promise.resolve()}
          onManualQuarantine={async (seq) => {
            await manualQuarantineOutboxRow(db, seq);
            const all = await db.items.toArray();
            searchIndexRef.current?.rebuild(all);
          }}
          onRetryFailed={async (id) => {
            await retryFailedMutation(db, id);
            engineRef.current?.notifyOutboxEnqueued();
          }}
          onDismissFailed={async (id) => {
            await dismissFailedMutation(db, id);
          }}
          onSettingsUpdated={() => engineRef.current?.triggerSync() ?? Promise.resolve()}
        />
      )}

      <ShortcutsModal open={shortcutsOpen} onClose={() => setShortcutsOpen(false)} />
      <ConfirmDialog
        open={bulkReadPlan !== null}
        title={bulkReadPlan?.title ?? "Mark Read"}
        message={bulkReadPlan?.message ?? ""}
        secondaryMessage={bulkReadPlan?.secondaryMessage ?? null}
        confirmLabel="Mark Read"
        confirmDisabled={(bulkReadPlan?.affectedCount ?? 0) === 0}
        onConfirm={() => void executeConfirmedBulkRead()}
        onCancel={() => setBulkConfirm(null)}
      />
    </div>
  );
}
