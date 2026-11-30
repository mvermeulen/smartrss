import { useEffect, useState } from "react";
import type { SmartRSSApiClient } from "../../api/client";
import type { LocalItemRecord } from "../../db/schema";
import { safeExternalHref } from "../../security/urlSafety";
import type { ItemResponse, SearchItemDTO } from "../../types/api";
import type {
  FeedMutableField,
  FeedStatus,
  ResearchSourceDTO,
  SyncAppSettingsDTO,
  SyncCategoryDTO,
  SyncClusterDTO,
  SyncFeedDTO,
} from "../../types/sync";
import { SafeHtml } from "./SafeHtml";

function formatSourceTypeBadge(sourceType: string): string {
  switch (sourceType.toLowerCase()) {
    case "pdf":
      return "PDF";
    case "arxiv":
      return "arXiv";
    case "repo":
      return "Repo";
    case "html":
      return "Web";
    default:
      return "Source";
  }
}

function formatContentBytes(bytes: number | null | undefined): string | null {
  if (bytes == null || !Number.isFinite(bytes) || bytes <= 0) {
    return null;
  }
  if (bytes >= 1024 * 1024) {
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }
  if (bytes >= 1024) {
    return `${Math.round(bytes / 1024)} KB`;
  }
  return `${bytes} B`;
}

export function ReadingPane({
  item,
  isArchiveOnly,
  feed,
  feedsById,
  cluster,
  clusterMembers,
  categories,
  appSettings,
  isOnline,
  apiClient,
  onToggleRead,
  onToggleStar,
  onOpenExternal,
  onMutateFeedField,
  onSelectTag,
  onSelectItemId,
  onMarkClusterRead,
  onSplitFromCluster,
  onSyncAfterOnlineWrite,
}: {
  item: LocalItemRecord | SearchItemDTO | null;
  isArchiveOnly: boolean;
  feed: SyncFeedDTO | undefined;
  feedsById?: ReadonlyMap<string, SyncFeedDTO>;
  cluster?: SyncClusterDTO | null;
  clusterMembers?: readonly LocalItemRecord[];
  categories: readonly SyncCategoryDTO[];
  appSettings?: SyncAppSettingsDTO | null;
  isOnline: boolean;
  apiClient: SmartRSSApiClient | null;
  onToggleRead: () => void;
  onToggleStar: () => void;
  onOpenExternal: () => void;
  onMutateFeedField: (
    feed: SyncFeedDTO,
    field: FeedMutableField,
    value: string | number | boolean | null,
  ) => void;
  onSelectTag?: (tag: string) => void;
  onSelectItemId?: (itemId: string) => void;
  onMarkClusterRead?: (itemIds: string[], title: string) => void;
  onSplitFromCluster?: (itemId: string, sourceClusterId: string, title: string) => void;
  onSyncAfterOnlineWrite?: () => Promise<void>;
}) {
  const [bodyTab, setBodyTab] = useState<"summary" | "excerpt" | "extracted">("summary");
  const [fullItem, setFullItem] = useState<ItemResponse | null>(null);
  const [loadingFull, setLoadingFull] = useState(false);
  const [fullError, setFullError] = useState<string | null>(null);
  const [feedMenuOpen, setFeedMenuOpen] = useState(false);
  const [reEnrichBusy, setReEnrichBusy] = useState(false);
  const [digDeeperBusy, setDigDeeperBusy] = useState(false);
  const [reEnrichToast, setReEnrichToast] = useState<string | null>(null);

  useEffect(() => {
    setBodyTab("summary");
    setFullItem(null);
    setFullError(null);
    setFeedMenuOpen(false);
    setReEnrichToast(null);
  }, [item?.id]);

  if (!item) {
    return (
      <main
        data-testid="reading-pane-empty"
        className="flex flex-1 items-center justify-center bg-slate-50 p-6 text-sm text-slate-500 dark:bg-slate-950"
      >
        Select an item to read (use <code className="mx-1 font-mono">j</code>/
        <code className="mx-1 font-mono">k</code> to navigate,{" "}
        <code className="mx-1 font-mono">?</code> for shortcuts).
      </main>
    );
  }

  const externalHref = safeExternalHref(item.canonical_url) ?? safeExternalHref(item.raw_url);
  const localRawSummary =
    "raw_summary" in item ? item.raw_summary : (fullItem?.raw_summary ?? null);
  const summaryTruncated = "summary_truncated" in item ? item.summary_truncated : false;
  const extractedText = fullItem?.extracted_text ?? null;

  const handleLoadFull = async () => {
    if (!apiClient || !isOnline) return;
    setLoadingFull(true);
    setFullError(null);
    try {
      const res = await apiClient.getItem(item.id);
      setFullItem(res);
      if (res.extracted_text) {
        setBodyTab("extracted");
      }
    } catch (err) {
      setFullError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingFull(false);
    }
  };

  const handleReEnrich = async () => {
    if (!apiClient || !isOnline) return;
    setReEnrichBusy(true);
    setReEnrichToast(null);
    try {
      const res = await apiClient.reEnrichItem(item.id);
      if (res.after_running_job !== null) {
        setReEnrichToast("Queued to run after current enrichment finishes.");
      } else if (res.queued) {
        setReEnrichToast("Re-enrichment queued.");
      } else {
        setReEnrichToast("Enrichment is already queued.");
      }
    } catch (err) {
      setReEnrichToast(err instanceof Error ? err.message : String(err));
    } finally {
      setReEnrichBusy(false);
    }
  };

  const researchDisabledGlobally = appSettings?.research_enabled === false;

  const handleDigDeeper = async (includePdfs = false) => {
    if (!apiClient || !isOnline || researchDisabledGlobally) return;
    setDigDeeperBusy(true);
    setReEnrichToast(null);
    try {
      const res = await apiClient.triggerItemResearch(item.id, {
        force_refetch: true,
        include_pdfs: includePdfs,
      });
      if (res.status === "rerun_marked") {
        setReEnrichToast("Research rerun queued — will update primary-source synthesis shortly.");
      } else {
        setReEnrichToast("Research queued — will update primary-source synthesis shortly.");
      }
      void onSyncAfterOnlineWrite?.();
    } catch (err) {
      setReEnrichToast(err instanceof Error ? err.message : String(err));
    } finally {
      setDigDeeperBusy(false);
    }
  };

  const handleEnablePdfsAndDigDeeper = () => {
    if (!feed) return;
    onMutateFeedField(feed, "research_policy.fetch_pdfs", true);
    if (isOnline && apiClient && !researchDisabledGlobally) {
      void handleDigDeeper(true);
    }
  };

  const renderResearchSourcesList = (sources: readonly ResearchSourceDTO[]) => {
    if (sources.length === 0) return null;
    return (
      <div
        data-testid="research-sources-list"
        className="mt-2.5 flex flex-col gap-1.5 border-t border-sky-200 pt-2 dark:border-sky-900"
      >
        <div className="text-[11px] font-semibold text-sky-900 dark:text-sky-200">
          Primary Research Sources
        </div>
        <div className="flex flex-wrap gap-2">
          {sources.map((src, i) => {
            const href = safeExternalHref(src.source_url);
            const typeBadge = formatSourceTypeBadge(src.source_type);
            const sizeLabel = formatContentBytes(src.content_bytes);
            const pageLabel =
              src.page_count != null
                ? src.truncated
                  ? `${src.page_count}p truncated`
                  : `${src.page_count}p`
                : null;
            const isPdfSkippedOff =
              src.fetch_status === "skipped_guardrail" &&
              (src.source_type === "pdf" || src.source_type === "arxiv") &&
              Boolean(feed && !feed.research_policy.fetch_pdfs);

            const statusBadge =
              src.fetch_status === "skipped_guardrail" ? (
                <span
                  data-testid={`research-source-status-${i}`}
                  title={src.error_message ?? "Skipped by research guardrail"}
                  className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-900 dark:bg-amber-900/50 dark:text-amber-200"
                >
                  Skipped
                </span>
              ) : src.fetch_status === "failed" ? (
                <span
                  data-testid={`research-source-status-${i}`}
                  title={src.error_message ?? "Source fetch failed"}
                  className="rounded bg-rose-100 px-1.5 py-0.5 text-[10px] font-semibold text-rose-900 dark:bg-rose-900/50 dark:text-rose-200"
                >
                  Failed
                </span>
              ) : null;

            return (
              <div
                key={src.id ?? `${src.source_url}-${i}`}
                data-testid={`research-source-pill-${i}`}
                className="flex flex-wrap items-center gap-1.5 rounded border border-sky-300 bg-white/80 px-2 py-1 text-[11px] dark:border-sky-800 dark:bg-slate-900/70"
              >
                <span className="rounded bg-sky-100 px-1 py-0.5 font-mono text-[10px] font-semibold text-sky-900 dark:bg-sky-900/60 dark:text-sky-200">
                  {typeBadge}
                </span>
                {href ? (
                  <a
                    href={href}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="font-medium text-sky-800 hover:underline dark:text-sky-300"
                  >
                    {src.title || src.source_url}
                  </a>
                ) : (
                  <span className="font-medium text-slate-600 dark:text-slate-300">
                    {src.title || "(blocked unsafe URL)"}
                  </span>
                )}
                {pageLabel && (
                  <span className="rounded bg-slate-100 px-1 py-0.5 font-mono text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                    {pageLabel}
                  </span>
                )}
                {sizeLabel && (
                  <span className="rounded bg-slate-100 px-1 py-0.5 font-mono text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                    {sizeLabel}
                  </span>
                )}
                {statusBadge}
                {isPdfSkippedOff && (
                  <span className="flex flex-wrap items-center gap-1.5 text-[10px] text-amber-800 dark:text-amber-300">
                    <span>PDF skipped (feed PDF fetching is off)</span>
                    <button
                      type="button"
                      data-testid="enable-pdfs-dig-deeper-btn"
                      disabled={digDeeperBusy}
                      onClick={handleEnablePdfsAndDigDeeper}
                      className="rounded border border-amber-400 bg-amber-50 px-1.5 py-0.5 font-medium text-amber-950 hover:bg-amber-100 disabled:opacity-40 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200"
                    >
                      Enable PDFs for this feed &amp; Dig Deeper
                    </button>
                  </span>
                )}
              </div>
            );
          })}
        </div>
      </div>
    );
  };

  return (
    <main
      data-testid="reading-pane"
      className="flex flex-1 flex-col overflow-y-auto bg-white p-5 dark:bg-slate-950"
    >
      <div className="mx-auto w-full max-w-3xl">
        <div className="flex flex-wrap items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
          <span className="font-semibold text-slate-700 dark:text-slate-300">
            {feed?.title ?? "Unknown feed"}
          </span>
          {item.author && <span>• {item.author}</span>}
          <span>• {new Date(item.published_at ?? item.fetched_at).toLocaleString()}</span>
          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] uppercase dark:bg-slate-800">
            {item.state}
          </span>
          {isArchiveOnly && (
            <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[11px] text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">
              Archive result (display-only)
            </span>
          )}
        </div>

        <h1 className="mt-2 text-xl font-bold leading-snug tracking-tight">
          {externalHref ? (
            <a
              href={externalHref}
              target="_blank"
              rel="noopener noreferrer"
              onClick={onOpenExternal}
              className="hover:text-sky-600 hover:underline dark:hover:text-sky-400"
            >
              {item.title}
            </a>
          ) : (
            item.title
          )}
        </h1>

        {/* Action bar */}
        <div className="mt-3 flex flex-wrap items-center gap-2 border-y border-slate-200 py-2 text-xs dark:border-slate-800">
          {externalHref && (
            <a
              href={externalHref}
              target="_blank"
              rel="noopener noreferrer"
              data-testid="open-external-btn"
              onClick={onOpenExternal}
              className="rounded-md bg-sky-600 px-2.5 py-1 font-medium text-white hover:bg-sky-700"
            >
              Open in Browser (o)
            </a>
          )}
          <button
            type="button"
            data-testid="toggle-read-btn"
            onClick={onToggleRead}
            className="rounded-md border border-slate-300 px-2.5 py-1 font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            {item.state === "unread" ? "Mark Read (m)" : "Mark Unread (m)"}
          </button>
          <button
            type="button"
            data-testid="toggle-star-btn"
            onClick={onToggleStar}
            className="rounded-md border border-slate-300 px-2.5 py-1 font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            {item.is_starred ? "★ Starred (s)" : "☆ Star (s)"}
          </button>
          <button
            type="button"
            data-testid="re-enrich-item-btn"
            disabled={!isOnline || reEnrichBusy}
            title={
              isOnline
                ? "Queue priority LLM re-enrichment for this item"
                : "Connect to home LAN to trigger re-enrichment"
            }
            onClick={() => void handleReEnrich()}
            className="rounded-md border border-slate-300 px-2.5 py-1 font-medium hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            {reEnrichBusy ? "Queuing…" : "Re-enrich"}
          </button>
          <button
            type="button"
            data-testid="dig-deeper-btn"
            disabled={!isOnline || digDeeperBusy || researchDisabledGlobally}
            title={
              !isOnline
                ? "Requires server connection"
                : researchDisabledGlobally
                  ? "Mini-research is disabled in Settings"
                  : "Fetch primary sources (papers, docs, repos) and synthesize context"
            }
            onClick={() => void handleDigDeeper(false)}
            className="rounded-md border border-sky-300 bg-sky-50 px-2.5 py-1 font-medium text-sky-900 hover:bg-sky-100 disabled:opacity-40 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-200 dark:hover:bg-sky-900"
          >
            {digDeeperBusy ? "Researching…" : "Dig Deeper"}
          </button>

          {feed && (
            <div className="relative ml-auto">
              <button
                type="button"
                data-testid="feed-quick-actions-btn"
                onClick={() => setFeedMenuOpen((v) => !v)}
                className="rounded-md border border-slate-300 px-2.5 py-1 font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
              >
                Feed Actions ▾
              </button>
              {feedMenuOpen && (
                <div className="absolute right-0 z-20 mt-1 w-64 space-y-2 rounded-md border border-slate-200 bg-white p-3 text-xs shadow-lg dark:border-slate-700 dark:bg-slate-900">
                  <div className="font-semibold text-slate-700 dark:text-slate-200">
                    Offline-Capable Feed Controls
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {(["active", "paused", "muted", "unsubscribed"] as FeedStatus[]).map((st) => (
                      <button
                        key={st}
                        type="button"
                        data-testid={`quick-feed-status-${st}`}
                        onClick={() => onMutateFeedField(feed, "status", st)}
                        className={`rounded px-2 py-0.5 capitalize ${
                          feed.status === st
                            ? "bg-sky-600 text-white"
                            : "border border-slate-300 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
                        }`}
                      >
                        {st}
                      </button>
                    ))}
                  </div>
                  <div>
                    <label className="block text-[11px] text-slate-500">Category</label>
                    <select
                      data-testid="quick-feed-category-select"
                      value={feed.category_id ?? ""}
                      onChange={(e) =>
                        onMutateFeedField(feed, "category_id", e.target.value || null)
                      }
                      className="mt-0.5 w-full rounded border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-950"
                    >
                      <option value="">Uncategorized</option>
                      {categories.map((c) => (
                        <option key={c.id} value={c.id}>
                          {c.name}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div className="flex items-center justify-between">
                    <span>Mini-research enabled</span>
                    <input
                      type="checkbox"
                      data-testid="quick-feed-research-enabled-checkbox"
                      checked={Boolean(feed.research_policy.enabled)}
                      onChange={(e) =>
                        onMutateFeedField(feed, "research_policy.enabled", e.target.checked)
                      }
                    />
                  </div>
                  <div className="flex items-center justify-between">
                    <span>Fetch PDFs for feed</span>
                    <input
                      type="checkbox"
                      data-testid="quick-feed-fetch-pdfs-checkbox"
                      checked={Boolean(feed.research_policy.fetch_pdfs)}
                      onChange={(e) =>
                        onMutateFeedField(feed, "research_policy.fetch_pdfs", e.target.checked)
                      }
                    />
                  </div>
                </div>
              )}
            </div>
          )}
        </div>

        {reEnrichToast && (
          <div
            role="status"
            data-testid="re-enrich-toast"
            className="mt-2 rounded-md border border-sky-200 bg-sky-50 px-3 py-1.5 text-xs text-sky-900 dark:border-sky-900 dark:bg-sky-950/50 dark:text-sky-200"
          >
            {reEnrichToast}
          </div>
        )}

        {/* 1e Story Cluster Sibling Panel (1e §8.3, online + offline Split & Mark Cluster Read) */}
        {(() => {
          const members = clusterMembers ?? [];
          const showClusterPanel =
            Boolean(item.cluster_id) &&
            (members.length >= 2 || (cluster != null && cluster.item_count >= 2));
          const clusterId = item.cluster_id;
          if (!showClusterPanel || !clusterId) {
            return null;
          }
          const unreadIds = members.filter((m) => m.state === "unread").map((m) => m.id);
          const totalCount = Math.max(members.length, cluster?.item_count ?? members.length);
          const clusterTitle = cluster?.title ?? item.title;
          return (
            <div
              data-testid="reading-cluster-panel"
              className="mt-4 rounded-lg border border-indigo-200 bg-indigo-50/60 p-3.5 text-xs dark:border-indigo-900 dark:bg-indigo-950/30"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-semibold text-indigo-950 dark:text-indigo-200">
                  Story Cluster • {totalCount} sources
                </span>
                <div className="flex flex-wrap items-center gap-1.5">
                  {unreadIds.length > 0 && onMarkClusterRead && (
                    <button
                      type="button"
                      data-testid="reading-mark-cluster-read-btn"
                      onClick={() => onMarkClusterRead(unreadIds, clusterTitle)}
                      className="rounded border border-emerald-300 bg-white px-2 py-0.5 font-medium text-emerald-900 hover:bg-emerald-50 dark:border-emerald-800 dark:bg-slate-900 dark:text-emerald-200 dark:hover:bg-emerald-950"
                    >
                      Mark Cluster Read (Shift+M)
                    </button>
                  )}
                  {onSplitFromCluster && (
                    <button
                      type="button"
                      data-testid="split-cluster-btn"
                      onClick={() => onSplitFromCluster(item.id, clusterId, item.title)}
                      className="rounded border border-indigo-300 bg-white px-2 py-0.5 font-medium text-indigo-900 hover:bg-indigo-100 dark:border-indigo-800 dark:bg-slate-900 dark:text-indigo-200 dark:hover:bg-indigo-900/50"
                    >
                      Split from Cluster
                    </button>
                  )}
                </div>
              </div>
              {members.length > 0 && (
                <ul className="mt-2 space-y-1">
                  {members.map((member) => {
                    const isCurrent = member.id === item.id;
                    const memberFeed = feedsById?.get(member.feed_id)?.title ?? "Source";
                    return (
                      <li key={member.id}>
                        <button
                          type="button"
                          data-testid={`cluster-sibling-${member.id}`}
                          onClick={() => onSelectItemId?.(member.id)}
                          className={`flex w-full items-center justify-between gap-2 rounded px-2 py-1 text-left ${
                            isCurrent
                              ? "bg-indigo-100 font-semibold text-indigo-950 dark:bg-indigo-900/60 dark:text-indigo-100"
                              : "hover:bg-white/80 dark:hover:bg-slate-900/60"
                          }`}
                        >
                          <span className="flex min-w-0 items-center gap-1.5">
                            {member.state === "unread" && (
                              <span
                                className="h-1.5 w-1.5 shrink-0 rounded-full bg-sky-500"
                                aria-label="Unread"
                              />
                            )}
                            <span className="shrink-0 font-medium text-slate-500 dark:text-slate-400">
                              [{memberFeed}]
                            </span>
                            <span className="truncate">{member.title}</span>
                          </span>
                          {isCurrent && (
                            <span className="shrink-0 text-[10px] uppercase text-indigo-700 dark:text-indigo-300">
                              Viewing
                            </span>
                          )}
                        </button>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          );
        })()}

        {/* 1d–1f Smart Metadata Card (with explicit failed-state rendering, W-15) */}
        {item.enrichment?.status === "failed" ? (
          <div
            data-testid="enrichment-failed-banner"
            className="mt-4 rounded-lg border border-rose-200 bg-rose-50/80 p-4 text-xs dark:border-rose-900 dark:bg-rose-950/40"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-rose-900 dark:text-rose-200">
                AI enrichment failed
              </span>
              <button
                type="button"
                data-testid="enrichment-failed-retry-btn"
                disabled={!isOnline || reEnrichBusy}
                title={
                  isOnline
                    ? "Retry AI enrichment for this item"
                    : "Connect to home LAN to trigger re-enrichment"
                }
                onClick={() => void handleReEnrich()}
                className="rounded border border-rose-300 bg-white px-2.5 py-1 font-medium text-rose-800 hover:bg-rose-100 disabled:opacity-40 dark:border-rose-800 dark:bg-rose-950 dark:text-rose-200"
              >
                Re-enrich
              </button>
            </div>
            {item.enrichment.error_summary && (
              <p className="mt-1.5 text-rose-800 dark:text-rose-300">
                {item.enrichment.error_summary}
              </p>
            )}
            {item.research_sources &&
              item.research_sources.length > 0 &&
              renderResearchSourcesList(item.research_sources)}
          </div>
        ) : item.enrichment ? (
          <div
            data-testid="enrichment-card"
            className="mt-4 rounded-lg border border-sky-200 bg-sky-50/70 p-4 text-xs dark:border-sky-900 dark:bg-sky-950/30"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-sky-900 dark:text-sky-200">
                Relevance Tier {item.enrichment.relevance_tier ?? "—"}{" "}
                {item.enrichment.depth_type ? `• ${item.enrichment.depth_type}` : ""}
              </span>
              <div className="flex items-center gap-1.5">
                {item.enrichment.status === "inherited" && (
                  <span
                    data-testid="enrichment-inherited-badge"
                    className="rounded bg-indigo-100 px-1.5 py-0.5 text-[10px] font-medium text-indigo-900 dark:bg-indigo-900/50 dark:text-indigo-200"
                  >
                    Inherited from primary
                  </span>
                )}
                {item.enrichment.model_name && (
                  <span className="font-mono text-[11px] text-slate-500">
                    {item.enrichment.model_name}
                  </span>
                )}
              </div>
            </div>
            {item.enrichment.relevance_rationale && (
              <p className="mt-1 text-slate-700 dark:text-slate-300">
                <strong>Why:</strong> {item.enrichment.relevance_rationale}
              </p>
            )}
            {item.enrichment.tldr && (
              <p className="mt-2 text-sm text-slate-900 dark:text-slate-100">
                {item.enrichment.tldr}
              </p>
            )}
            {item.enrichment.takeaways && item.enrichment.takeaways.length > 0 && (
              <ul className="mt-2 list-disc space-y-1 pl-4 text-slate-700 dark:text-slate-300">
                {item.enrichment.takeaways.map((t, i) => (
                  <li key={i}>{t}</li>
                ))}
              </ul>
            )}
            {item.tags && item.tags.length > 0 && (
              <div className="mt-2.5 flex flex-wrap gap-1.5">
                {item.tags.map((tag) => (
                  <button
                    key={tag}
                    type="button"
                    data-testid={`reading-tag-pill-${tag}`}
                    onClick={() => onSelectTag?.(tag)}
                    className="rounded bg-white/80 px-2 py-0.5 text-[11px] font-medium text-sky-900 hover:bg-sky-200/70 dark:bg-slate-900 dark:text-sky-200 dark:hover:bg-sky-900"
                  >
                    #{tag}
                  </button>
                ))}
              </div>
            )}
            {item.enrichment.research_context && (
              <div
                data-testid="research-context-callout"
                className="mt-2.5 rounded-md border border-sky-200 bg-white/80 p-2.5 text-slate-800 dark:border-sky-900 dark:bg-slate-900/70 dark:text-slate-200"
              >
                <div className="text-[11px] font-semibold text-sky-900 dark:text-sky-200">
                  Primary Source Synthesis
                </div>
                <p className="mt-1 whitespace-pre-wrap text-xs leading-relaxed">
                  {item.enrichment.research_context}
                </p>
              </div>
            )}
            {item.research_sources &&
              item.research_sources.length > 0 &&
              renderResearchSourcesList(item.research_sources)}
          </div>
        ) : (
          <>
            <p className="mt-3 text-xs italic text-slate-400">AI enrichment pending</p>
            {item.research_sources && item.research_sources.length > 0 && (
              <div className="mt-2 rounded-lg border border-sky-200 bg-sky-50/70 px-4 pb-3 pt-1 text-xs dark:border-sky-900 dark:bg-sky-950/30">
                {renderResearchSourcesList(item.research_sources)}
              </div>
            )}
          </>
        )}

        {/* Content body view selector */}
        <div className="mt-4 flex flex-wrap items-center gap-2 text-xs">
          <button
            type="button"
            onClick={() => setBodyTab("summary")}
            className={`rounded px-2 py-1 font-medium ${
              bodyTab === "summary"
                ? "bg-slate-200 text-slate-900 dark:bg-slate-800 dark:text-slate-100"
                : "text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800"
            }`}
          >
            Feed Summary
          </button>
          <button
            type="button"
            onClick={() => setBodyTab("excerpt")}
            className={`rounded px-2 py-1 font-medium ${
              bodyTab === "excerpt"
                ? "bg-slate-200 text-slate-900 dark:bg-slate-800 dark:text-slate-100"
                : "text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800"
            }`}
          >
            Plain Excerpt
          </button>
          <button
            type="button"
            data-testid="load-extracted-btn"
            disabled={!isOnline || loadingFull}
            title={isOnline ? "Fetch full extracted plain text from server" : "Requires home LAN"}
            onClick={() => void handleLoadFull()}
            className="rounded border border-slate-300 px-2 py-1 font-medium hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            {loadingFull ? "Loading extracted text…" : "Load full extracted text"}
          </button>
        </div>

        {fullError && <p className="mt-2 text-xs text-rose-600 dark:text-rose-400">{fullError}</p>}

        <div className="mt-4">
          {bodyTab === "summary" && (
            <>
              {localRawSummary ? (
                <SafeHtml html={localRawSummary} baseUrl={item.canonical_url} />
              ) : (
                <p className="text-sm text-slate-600 dark:text-slate-300">
                  {item.lead_excerpt || "No summary text available."}
                </p>
              )}
              {summaryTruncated && (
                <p className="mt-3 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
                  Summary truncated — open the original article to read in full.
                </p>
              )}
            </>
          )}

          {bodyTab === "excerpt" && (
            <p className="whitespace-pre-wrap text-sm leading-relaxed text-slate-700 dark:text-slate-300">
              {item.lead_excerpt || "No plain excerpt available."}
            </p>
          )}

          {bodyTab === "extracted" && (
            <pre
              data-testid="extracted-plain-text"
              className="whitespace-pre-wrap font-sans text-sm leading-relaxed text-slate-800 dark:text-slate-200"
            >
              {extractedText || "Server has no extracted text for this item."}
            </pre>
          )}
        </div>
      </div>
    </main>
  );
}
