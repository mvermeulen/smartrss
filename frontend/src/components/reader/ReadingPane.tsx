import { useEffect, useRef, useState } from "react";
import type { SmartRSSApiClient } from "../../api/client";
import {
  estimateEffectiveFeedInstructionsTokens,
  FEED_INSTRUCTIONS_BUDGET_TOKENS,
  MAX_ACTIVE_FEED_INSTRUCTIONS,
} from "../../api/normalize";
import { getDefaultDb, type LocalItemRecord, type SmartRSSDB } from "../../db/schema";
import { safeExternalHref } from "../../security/urlSafety";
import type { ItemResponse, SearchItemDTO } from "../../types/api";
import type {
  AudioPolicyMode,
  FeedContentKind,
  FeedMutableField,
  FeedStatus,
  ItemVoteFeedbackType,
  ResearchSourceDTO,
  SyncAppSettingsDTO,
  SyncCategoryDTO,
  SyncClusterDTO,
  SyncFeedDTO,
} from "../../types/sync";
import { ConfirmDialog } from "../common/ConfirmDialog";
import { DigestTabPanel } from "./DigestTabPanel";
import { SafeHtml } from "./SafeHtml";
import { TranscriptTabPanel } from "./TranscriptTabPanel";

const POSITIVE_REASON_CHIPS: readonly string[] = [
  "Deep technical detail",
  "Primary source / paper",
  "Core topic",
  "Actionable insight",
];

const NEGATIVE_REASON_CHIPS: readonly string[] = [
  "Clickbait / shallow",
  "Off-topic",
  "Marketing / press release",
  "Repetitive",
];

function formatRatedTime(iso: string): string {
  const diffMs = Date.now() - Date.parse(iso);
  if (!Number.isFinite(diffMs) || diffMs < 60_000) return "just now";
  const mins = Math.floor(diffMs / 60_000);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  if (days < 30) return `${days}d ago`;
  return iso.slice(0, 10);
}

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
  onSubmitFeedback,
  onAddFeedNote,
  onArchiveFeedNote,
  feedNotesOpenTrigger,
  evictedItemNotice,
  onDismissEvictedNotice,
  onSyncAfterOnlineWrite,
  db,
  onTranscriptCached,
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
  onSubmitFeedback?: (feedbackType: ItemVoteFeedbackType, reasonText: string | null) => void;
  onAddFeedNote?: (feed: SyncFeedDTO, reasonText: string) => void;
  onArchiveFeedNote?: (feed: SyncFeedDTO, noteId: string) => void;
  feedNotesOpenTrigger?: number;
  evictedItemNotice?: string | null;
  onDismissEvictedNotice?: () => void;
  onSyncAfterOnlineWrite?: () => Promise<void>;
  db?: SmartRSSDB;
  onTranscriptCached?: (itemId: string, plainText: string, evictedIds: string[]) => void;
}) {
  const [bodyTab, setBodyTab] = useState<
    "digest" | "transcript" | "summary" | "excerpt" | "extracted"
  >("summary");
  const [transcribeBusy, setTranscribeBusy] = useState(false);
  const [retranscribeConfirmOpen, setRetranscribeConfirmOpen] = useState(false);
  const [fullItem, setFullItem] = useState<ItemResponse | null>(null);
  const [loadingFull, setLoadingFull] = useState(false);
  const [fullError, setFullError] = useState<string | null>(null);
  const [feedMenuOpen, setFeedMenuOpen] = useState(false);
  const [reEnrichBusy, setReEnrichBusy] = useState(false);
  const [digDeeperBusy, setDigDeeperBusy] = useState(false);
  const [reEnrichToast, setReEnrichToast] = useState<string | null>(null);
  const [reasonDraft, setReasonDraft] = useState("");
  const [feedNotesOpen, setFeedNotesOpen] = useState(false);
  const [newFeedNoteText, setNewFeedNoteText] = useState("");
  const [reEnrichBatchBusy, setReEnrichBatchBusy] = useState(false);
  const [digDeeperPendingForItem, setDigDeeperPendingForItem] = useState<{
    itemId: string;
    prevEnrichedAt: string | null;
  } | null>(null);
  const [noSourcesFoundItemId, setNoSourcesFoundItemId] = useState<string | null>(null);
  const feedNoteInputRef = useRef<HTMLInputElement | null>(null);
  const feedNotesFocusTimerRef = useRef<number | null>(null);
  const lastHandledFeedNotesTriggerRef = useRef(feedNotesOpenTrigger ?? 0);
  const canOpenFeedNotesRef = useRef(Boolean(item && feed));
  canOpenFeedNotesRef.current = Boolean(item && feed);

  const hasDigestEntries = (item?.enrichment?.digest_entries?.length ?? 0) > 0;
  const hasDigestTeaser = Boolean(item?.enrichment?.digest_teaser_kind);

  useEffect(() => {
    setBodyTab(hasDigestEntries || hasDigestTeaser ? "digest" : "summary");
    setFullItem(null);
    setFullError(null);
    setFeedMenuOpen(false);
    setReEnrichToast(null);
    setNewFeedNoteText("");
    setNoSourcesFoundItemId(null);
    setDigDeeperPendingForItem(null);
    setRetranscribeConfirmOpen(false);
  }, [item?.id, hasDigestEntries, hasDigestTeaser]);

  useEffect(() => {
    setReasonDraft(item?.user_feedback?.reason_text ?? "");
  }, [item?.id, item?.user_feedback?.reason_text, item?.user_feedback?.feedback_type]);

  useEffect(() => {
    if (feedNotesFocusTimerRef.current !== null) {
      window.clearTimeout(feedNotesFocusTimerRef.current);
      feedNotesFocusTimerRef.current = null;
    }
    setFeedNotesOpen(false);
  }, [item?.id]);

  useEffect(() => {
    const trigger = feedNotesOpenTrigger ?? 0;
    if (trigger <= 0 || trigger === lastHandledFeedNotesTriggerRef.current) {
      return;
    }
    lastHandledFeedNotesTriggerRef.current = trigger;
    if (!canOpenFeedNotesRef.current) {
      return;
    }
    setFeedNotesOpen(true);
    if (feedNotesFocusTimerRef.current !== null) {
      window.clearTimeout(feedNotesFocusTimerRef.current);
    }
    feedNotesFocusTimerRef.current = window.setTimeout(() => {
      feedNotesFocusTimerRef.current = null;
      feedNoteInputRef.current?.focus();
    }, 0);
    return () => {
      if (feedNotesFocusTimerRef.current !== null) {
        window.clearTimeout(feedNotesFocusTimerRef.current);
        feedNotesFocusTimerRef.current = null;
      }
    };
  }, [feedNotesOpenTrigger]);

  useEffect(() => {
    if (
      digDeeperPendingForItem &&
      item &&
      item.id === digDeeperPendingForItem.itemId &&
      item.enrichment?.created_at &&
      item.enrichment.created_at !== digDeeperPendingForItem.prevEnrichedAt
    ) {
      if ((item.research_sources?.length ?? 0) === 0) {
        setNoSourcesFoundItemId(item.id);
      }
      setDigDeeperPendingForItem(null);
    }
  }, [digDeeperPendingForItem, item]);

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

  const hasFailedOrSkippedSources = (item.research_sources ?? []).some(
    (s) => s.fetch_status === "failed" || s.fetch_status === "skipped_guardrail",
  );

  const handleReEnrich = async () => {
    if (!apiClient || !isOnline) return;
    setReEnrichBusy(true);
    setReEnrichToast(null);
    try {
      const res = await apiClient.reEnrichItem(item.id);
      let baseMsg: string;
      if (res.after_running_job !== null) {
        baseMsg = "Queued to re-summarize after current enrichment finishes.";
      } else if (res.queued) {
        baseMsg = "Re-summarization queued.";
      } else {
        baseMsg = "Re-summarization is already queued.";
      }
      if (hasFailedOrSkippedSources) {
        baseMsg +=
          " Tip: existing failed/skipped sources are not re-fetched — use Dig Deeper to retry fetching primary sources.";
      }
      setReEnrichToast(baseMsg);
    } catch (err) {
      setReEnrichToast(err instanceof Error ? err.message : String(err));
    } finally {
      setReEnrichBusy(false);
    }
  };

  const researchDisabledGlobally = appSettings?.research_enabled === false;
  const isAudioItem = Boolean(item.enclosure_url);
  const audioDisabled =
    appSettings?.audio_enabled === false || (feed?.audio_policy?.mode ?? "on_demand") === "off";
  const transcriptSummary = item.transcript ?? null;
  const hasTranscript = Boolean(transcriptSummary?.has_transcript);
  const transcriptStatus = transcriptSummary?.status ?? "none";

  const handleTriggerTranscribe = async (force: boolean) => {
    if (!apiClient || !isOnline || audioDisabled || !isAudioItem) return;
    setTranscribeBusy(true);
    setReEnrichToast(null);
    try {
      const res = await apiClient.triggerItemTranscribe(
        item.id,
        force ? { force: true, ignore_publisher: true } : { force: false },
      );
      if (res.status === "ready_publisher") {
        setReEnrichToast("Publisher transcript parsed immediately.");
        setBodyTab("transcript");
      } else if (res.status === "transcribing") {
        setReEnrichToast("Episode is already transcribing on local GPU.");
      } else {
        setReEnrichToast(
          force
            ? "Local re-transcription queued — existing transcript kept until finished."
            : "Episode transcription queued.",
        );
      }
      void onSyncAfterOnlineWrite?.();
    } catch (err) {
      setReEnrichToast(err instanceof Error ? err.message : String(err));
    } finally {
      setTranscribeBusy(false);
      setRetranscribeConfirmOpen(false);
    }
  };

  const formatWordCountShort = (count: number | null): string => {
    if (count == null) return "";
    if (count >= 1000) return `${(count / 1000).toFixed(1)}k words`;
    return `${count} words`;
  };

  const handleDigDeeper = async (includePdfs = true) => {
    if (!apiClient || !isOnline || researchDisabledGlobally) return;
    setDigDeeperBusy(true);
    setReEnrichToast(null);
    setNoSourcesFoundItemId(null);
    try {
      const res = await apiClient.triggerItemResearch(item.id, {
        force_refetch: true,
        include_pdfs: includePdfs,
      });
      setDigDeeperPendingForItem({
        itemId: item.id,
        prevEnrichedAt: item.enrichment?.created_at ?? null,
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

  const handleReEnrichItemAndUnread = async () => {
    if (!apiClient || !isOnline || !feed) return;
    setReEnrichBatchBusy(true);
    setReEnrichToast(null);
    try {
      const [itemRes, feedRes] = await Promise.all([
        apiClient.reEnrichItem(item.id),
        apiClient.reEnrichFeedUnread(feed.id, 50),
      ]);
      const itemPart =
        itemRes.queued || itemRes.after_running_job !== null
          ? "Queued this item"
          : "This item already queued";
      setReEnrichToast(
        `${itemPart} plus ${feedRes.enqueued_count} unread item(s) in "${feed.title}" for re-enrichment (${feedRes.already_active_count} already active).`,
      );
      void onSyncAfterOnlineWrite?.();
    } catch (err) {
      setReEnrichToast(err instanceof Error ? err.message : String(err));
    } finally {
      setReEnrichBatchBusy(false);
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
                {(src.fetch_status === "failed" || src.fetch_status === "skipped_guardrail") &&
                  isOnline &&
                  !researchDisabledGlobally && (
                    <button
                      type="button"
                      data-testid={`retry-source-dig-deeper-btn-${i}`}
                      disabled={digDeeperBusy}
                      onClick={() => void handleDigDeeper(true)}
                      className="rounded border border-sky-400 bg-sky-50 px-1.5 py-0.5 text-[10px] font-medium text-sky-900 hover:bg-sky-100 disabled:opacity-40 dark:border-sky-700 dark:bg-sky-950 dark:text-sky-200"
                    >
                      Retry with Dig Deeper
                    </button>
                  )}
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
                ? "Re-run AI summary and tier using existing sources (does not re-fetch links)"
                : "Connect to home LAN to trigger re-summarization"
            }
            onClick={() => void handleReEnrich()}
            className="rounded-md border border-slate-300 px-2.5 py-1 font-medium hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            {reEnrichBusy ? "Queuing…" : "Re-summarize"}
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
                  : "Fetch primary sources (papers, docs, repos, incl. PDFs) and re-summarize"
            }
            onClick={() => void handleDigDeeper(true)}
            className="rounded-md border border-sky-400 bg-sky-100 px-2.5 py-1 font-semibold text-sky-950 hover:bg-sky-200 disabled:opacity-40 dark:border-sky-700 dark:bg-sky-900/70 dark:text-sky-100 dark:hover:bg-sky-800"
          >
            {digDeeperBusy ? "Researching…" : "Dig Deeper"}
          </button>

          {isAudioItem && !audioDisabled && (
            <button
              type="button"
              data-testid={hasTranscript ? "retranscribe-episode-btn" : "transcribe-episode-btn"}
              disabled={
                !isOnline ||
                transcribeBusy ||
                transcriptStatus === "queued" ||
                transcriptStatus === "downloading" ||
                transcriptStatus === "transcribing"
              }
              title={
                !isOnline
                  ? "Requires home LAN"
                  : hasTranscript
                    ? "Force fresh local transcription on host GPU (overrides publisher transcript)"
                    : "Transcribe episode audio (uses publisher transcript if available)"
              }
              onClick={() => {
                if (hasTranscript) {
                  setRetranscribeConfirmOpen(true);
                } else {
                  void handleTriggerTranscribe(false);
                }
              }}
              className="rounded-md border border-violet-400 bg-violet-50 px-2.5 py-1 font-semibold text-violet-950 hover:bg-violet-100 disabled:opacity-40 dark:border-violet-700 dark:bg-violet-900/50 dark:text-violet-100 dark:hover:bg-violet-800"
            >
              {transcribeBusy ? "Queuing…" : hasTranscript ? "Re-transcribe" : "Transcribe episode"}
            </button>
          )}

          {isAudioItem && (transcriptStatus !== "none" || hasTranscript) && (
            <span
              data-testid="transcript-status-pill"
              className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                transcriptStatus === "failed"
                  ? "bg-rose-100 text-rose-900 dark:bg-rose-900/50 dark:text-rose-200"
                  : hasTranscript && transcriptStatus === "ready"
                    ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200"
                    : "bg-violet-100 text-violet-900 dark:bg-violet-900/50 dark:text-violet-200"
              }`}
            >
              {transcriptStatus === "queued" && "Queued"}
              {transcriptStatus === "downloading" && "Downloading…"}
              {transcriptStatus === "transcribing" && "Transcribing…"}
              {transcriptStatus === "failed" &&
                `Transcription failed${transcriptSummary?.error_summary ? `: ${transcriptSummary.error_summary}` : ""}`}
              {(transcriptStatus === "ready" || (hasTranscript && transcriptStatus === "none")) &&
                `Transcript ready (${transcriptSummary?.source ?? "local"}${
                  transcriptSummary?.word_count != null
                    ? ` · ${formatWordCountShort(transcriptSummary.word_count)}`
                    : ""
                })`}
            </span>
          )}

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
                  <div>
                    <label className="block text-[11px] text-slate-500">Content Kind</label>
                    <select
                      data-testid="quick-feed-content-kind-select"
                      value={feed.content_kind ?? "article"}
                      onChange={(e) =>
                        onMutateFeedField(feed, "content_kind", e.target.value as FeedContentKind)
                      }
                      className="mt-0.5 w-full rounded border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-950"
                    >
                      <option value="article">Article (Standard)</option>
                      <option value="digest">Digest / Newsletter</option>
                      <option value="podcast">Podcast Show Notes</option>
                    </select>
                  </div>
                  <div>
                    <label className="block text-[11px] text-slate-500">Audio Policy</label>
                    <select
                      data-testid="quick-feed-audio-mode-select"
                      value={feed.audio_policy?.mode ?? "on_demand"}
                      onChange={(e) =>
                        onMutateFeedField(
                          feed,
                          "audio_policy.mode",
                          e.target.value as AudioPolicyMode,
                        )
                      }
                      className="mt-0.5 w-full rounded border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-950"
                    >
                      <option value="on_demand">On demand</option>
                      <option value="off">Off</option>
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

        {evictedItemNotice && (
          <div
            role="status"
            data-testid="evicted-item-notice"
            className="mt-2 flex items-center justify-between gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-1.5 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200"
          >
            <span>{evictedItemNotice}</span>
            {onDismissEvictedNotice && (
              <button
                type="button"
                onClick={onDismissEvictedNotice}
                className="rounded px-1.5 py-0.5 text-[11px] font-medium hover:bg-amber-200/70 dark:hover:bg-amber-900"
              >
                Dismiss
              </button>
            )}
          </div>
        )}

        {/* 1h Content-Kind Suggestion Banner (offline-capable via sync outbox) */}
        {feed &&
          (feed.content_kind ?? "article") === "article" &&
          feed.suggested_content_kind &&
          !feed.content_kind_suggestion_dismissed && (
            <div
              data-testid="feed-content-kind-suggestion-banner"
              className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-indigo-200 bg-indigo-50/70 px-3 py-2 text-xs text-indigo-950 dark:border-indigo-800 dark:bg-indigo-950/40 dark:text-indigo-200"
            >
              <span>
                This feed looks like a{" "}
                <strong>
                  {feed.suggested_content_kind === "podcast"
                    ? "Podcast (show notes)"
                    : "Newsletter / Digest"}
                </strong>
                . Enable structured per-story digest view?
              </span>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  data-testid="accept-content-kind-suggestion-btn"
                  onClick={() =>
                    onMutateFeedField(feed, "content_kind", feed.suggested_content_kind ?? "digest")
                  }
                  className="rounded bg-indigo-600 px-2.5 py-1 font-medium text-white hover:bg-indigo-700"
                >
                  Enable
                </button>
                <button
                  type="button"
                  data-testid="dismiss-content-kind-suggestion-btn"
                  onClick={() => onMutateFeedField(feed, "content_kind_suggestion_dismissed", true)}
                  className="rounded border border-indigo-300 bg-white px-2.5 py-1 font-medium text-indigo-900 hover:bg-indigo-100 dark:border-indigo-700 dark:bg-slate-900 dark:text-indigo-200"
                >
                  Dismiss
                </button>
              </div>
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
                    ? "Re-run AI summary and tier using existing sources (does not re-fetch links)"
                    : "Connect to home LAN to trigger re-summarization"
                }
                onClick={() => void handleReEnrich()}
                className="rounded border border-rose-300 bg-white px-2.5 py-1 font-medium text-rose-800 hover:bg-rose-100 disabled:opacity-40 dark:border-rose-800 dark:bg-rose-950 dark:text-rose-200"
              >
                Re-summarize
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
            {(item.enrichment.calibration_examples_count ?? 0) > 0 && (
              <div
                data-testid="enrichment-calibration-badge"
                className="mt-2.5 border-t border-sky-200/80 pt-1.5 text-[11px] text-slate-600 dark:border-sky-900/80 dark:text-slate-400"
              >
                Calibrated with {item.enrichment.calibration_examples_count} example
                {item.enrichment.calibration_examples_count === 1 ? "" : "s"}
              </div>
            )}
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

        {noSourcesFoundItemId === item.id && (item.research_sources?.length ?? 0) === 0 && (
          <p
            data-testid="dig-deeper-no-sources-notice"
            className="mt-2 text-xs italic text-slate-500 dark:text-slate-400"
          >
            No primary sources found for this item.
          </p>
        )}

        {/* 1g Separated Curation Feedback Strip + Inline Feed Notes Drawer (GD-01, GD-08, GD-13) */}
        {(() => {
          const currentVote = item.user_feedback?.feedback_type ?? null;
          const activeNotes = feed?.active_feed_instructions ?? [];
          const activeNoteTexts = activeNotes.map((n) => n.reason_text);
          const usedTokens = feed
            ? estimateEffectiveFeedInstructionsTokens(feed.curation_instructions, activeNoteTexts)
            : 0;
          const remainingTokens = Math.max(0, FEED_INSTRUCTIONS_BUDGET_TOKENS - usedTokens);
          const trimmedNewNote = newFeedNoteText.trim();
          const projectedTokens =
            feed && trimmedNewNote
              ? estimateEffectiveFeedInstructionsTokens(feed.curation_instructions, [
                  ...activeNoteTexts,
                  trimmedNewNote,
                ])
              : usedTokens;
          const noteCapReached = activeNotes.length >= MAX_ACTIVE_FEED_INSTRUCTIONS;
          const noteOverBudget = projectedTokens > FEED_INSTRUCTIONS_BUDGET_TOKENS;
          const canAddFeedNote = Boolean(
            feed && onAddFeedNote && trimmedNewNote && !noteCapReached && !noteOverBudget,
          );
          const reasonChips =
            currentVote === "thumbs_up"
              ? POSITIVE_REASON_CHIPS
              : currentVote === "thumbs_down"
                ? NEGATIVE_REASON_CHIPS
                : [];

          const handleVoteClick = (target: "thumbs_up" | "thumbs_down") => {
            if (!onSubmitFeedback) return;
            if (currentVote === target) {
              onSubmitFeedback("clear_vote", null);
            } else {
              onSubmitFeedback(target, null);
            }
          };

          const handleReasonChipClick = (chip: string) => {
            if (!onSubmitFeedback || !currentVote) return;
            const nextReason = reasonDraft === chip ? "" : chip;
            setReasonDraft(nextReason);
            onSubmitFeedback(currentVote, nextReason || null);
          };

          const handleSaveReason = () => {
            if (!onSubmitFeedback || !currentVote) return;
            onSubmitFeedback(currentVote, reasonDraft.trim() || null);
          };

          const handleSubmitFeedNote = () => {
            if (!feed || !onAddFeedNote || !canAddFeedNote) return;
            onAddFeedNote(feed, trimmedNewNote);
            setNewFeedNoteText("");
          };

          return (
            <section
              aria-label="Curation feedback"
              data-testid="curation-feedback-strip"
              className="mt-3 rounded-lg border border-slate-200 bg-slate-50/80 p-3 text-xs dark:border-slate-800 dark:bg-slate-900/60"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="font-semibold text-slate-600 dark:text-slate-300">
                    Curation Feedback
                  </span>
                  <button
                    type="button"
                    data-testid="feedback-thumbs-up-btn"
                    aria-pressed={currentVote === "thumbs_up"}
                    disabled={!onSubmitFeedback}
                    onClick={() => handleVoteClick("thumbs_up")}
                    className={`rounded-md border px-2 py-1 font-medium transition-colors ${
                      currentVote === "thumbs_up"
                        ? "border-emerald-500 bg-emerald-100 text-emerald-950 dark:border-emerald-600 dark:bg-emerald-900/60 dark:text-emerald-100"
                        : "border-slate-300 bg-white text-slate-700 hover:bg-emerald-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-emerald-950/40"
                    }`}
                  >
                    👍 Useful (u)
                  </button>
                  <button
                    type="button"
                    data-testid="feedback-thumbs-down-btn"
                    aria-pressed={currentVote === "thumbs_down"}
                    disabled={!onSubmitFeedback}
                    onClick={() => handleVoteClick("thumbs_down")}
                    className={`rounded-md border px-2 py-1 font-medium transition-colors ${
                      currentVote === "thumbs_down"
                        ? "border-rose-500 bg-rose-100 text-rose-950 dark:border-rose-600 dark:bg-rose-900/60 dark:text-rose-100"
                        : "border-slate-300 bg-white text-slate-700 hover:bg-rose-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-rose-950/40"
                    }`}
                  >
                    👎 Not relevant (d)
                  </button>
                  {item.user_feedback && (
                    <span
                      data-testid="feedback-rated-timestamp"
                      title={new Date(item.user_feedback.created_at).toLocaleString()}
                      className="text-[11px] text-slate-500 dark:text-slate-400"
                    >
                      Rated {formatRatedTime(item.user_feedback.created_at)}
                    </span>
                  )}
                </div>

                {feed && (
                  <button
                    type="button"
                    data-testid="feed-notes-toggle-btn"
                    aria-expanded={feedNotesOpen}
                    onClick={() => setFeedNotesOpen((v) => !v)}
                    className={`rounded-md border px-2 py-1 font-medium ${
                      feedNotesOpen
                        ? "border-indigo-400 bg-indigo-50 text-indigo-900 dark:border-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-200"
                        : "border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-slate-800"
                    }`}
                  >
                    Feed Notes (n){" "}
                    <span
                      data-testid="feed-notes-count-badge"
                      className="ml-1 rounded bg-slate-200 px-1 py-0.2 font-mono text-[10px] dark:bg-slate-800"
                    >
                      {activeNotes.length}
                    </span>
                  </button>
                )}
              </div>

              {currentVote && (
                <div className="mt-2 space-y-1.5 border-t border-slate-200/80 pt-2 dark:border-slate-800">
                  <div className="flex flex-wrap gap-1">
                    {reasonChips.map((chip) => {
                      const active = reasonDraft.trim() === chip;
                      return (
                        <button
                          key={chip}
                          type="button"
                          data-testid={`feedback-reason-chip-${chip.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`}
                          onClick={() => handleReasonChipClick(chip)}
                          className={`rounded-full border px-2 py-0.5 text-[11px] ${
                            active
                              ? "border-sky-500 bg-sky-100 font-medium text-sky-900 dark:border-sky-600 dark:bg-sky-900/60 dark:text-sky-100"
                              : "border-slate-300 bg-white text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300 dark:hover:bg-slate-800"
                          }`}
                        >
                          {chip}
                        </button>
                      );
                    })}
                  </div>
                  <div className="flex items-center gap-1.5">
                    <input
                      type="text"
                      maxLength={500}
                      data-testid="feedback-reason-input"
                      value={reasonDraft}
                      onChange={(e) => setReasonDraft(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          handleSaveReason();
                        }
                      }}
                      placeholder="Optional short reason for future calibration…"
                      className="flex-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-950"
                    />
                    <button
                      type="button"
                      data-testid="feedback-save-reason-btn"
                      onClick={handleSaveReason}
                      className="rounded border border-slate-300 bg-white px-2.5 py-1 font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200 dark:hover:bg-slate-800"
                    >
                      Save reason
                    </button>
                  </div>
                </div>
              )}

              {feed && feedNotesOpen && (
                <div
                  data-testid="feed-notes-drawer"
                  className="mt-2.5 space-y-2 border-t border-slate-200 pt-2.5 dark:border-slate-800"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-semibold text-slate-700 dark:text-slate-200">
                      Active Feed Notes for {feed.title}
                    </span>
                    <span
                      data-testid="feed-notes-budget-meter"
                      className={`font-mono text-[11px] ${
                        noteOverBudget || usedTokens > FEED_INSTRUCTIONS_BUDGET_TOKENS
                          ? "font-semibold text-rose-600 dark:text-rose-400"
                          : "text-slate-500"
                      }`}
                    >
                      {usedTokens} / {FEED_INSTRUCTIONS_BUDGET_TOKENS} tokens used •{" "}
                      {remainingTokens} remaining
                    </span>
                  </div>

                  {activeNotes.length === 0 ? (
                    <p className="text-[11px] italic text-slate-500">
                      No active feed notes yet. Add a concise rule below (works offline).
                    </p>
                  ) : (
                    <div className="flex flex-wrap gap-1.5">
                      {activeNotes.map((note) => (
                        <span
                          key={note.id}
                          data-testid={`feed-note-chip-${note.id}`}
                          className="inline-flex items-center gap-1 rounded-md border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[11px] text-indigo-950 dark:border-indigo-800 dark:bg-indigo-950/60 dark:text-indigo-200"
                        >
                          <span>{note.reason_text}</span>
                          {onArchiveFeedNote && (
                            <button
                              type="button"
                              aria-label={`Archive note: ${note.reason_text}`}
                              data-testid={`archive-feed-note-btn-${note.id}`}
                              onClick={() => onArchiveFeedNote(feed, note.id)}
                              className="ml-0.5 rounded px-1 font-bold text-indigo-700 hover:bg-indigo-200 dark:text-indigo-300 dark:hover:bg-indigo-900"
                            >
                              ×
                            </button>
                          )}
                        </span>
                      ))}
                    </div>
                  )}

                  <div className="flex items-center gap-1.5">
                    <input
                      ref={feedNoteInputRef}
                      type="text"
                      maxLength={500}
                      data-testid="add-feed-note-input"
                      value={newFeedNoteText}
                      onChange={(e) => setNewFeedNoteText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && canAddFeedNote) {
                          e.preventDefault();
                          handleSubmitFeedNote();
                        }
                      }}
                      placeholder="e.g. Skip sponsored digests; prioritize benchmarks"
                      className="flex-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-950"
                    />
                    <button
                      type="button"
                      data-testid="add-feed-note-btn"
                      disabled={!canAddFeedNote}
                      onClick={handleSubmitFeedNote}
                      className="rounded bg-indigo-600 px-2.5 py-1 font-medium text-white hover:bg-indigo-700 disabled:opacity-40"
                    >
                      Add Note
                    </button>
                  </div>

                  {noteCapReached && (
                    <p className="text-[11px] text-rose-600 dark:text-rose-400">
                      Maximum of {MAX_ACTIVE_FEED_INSTRUCTIONS} active notes reached. Archive or
                      promote notes in Feeds first.
                    </p>
                  )}
                  {noteOverBudget && (
                    <p
                      data-testid="feed-notes-budget-error"
                      className="text-[11px] text-rose-600 dark:text-rose-400"
                    >
                      Adding this note would use {projectedTokens} /{" "}
                      {FEED_INSTRUCTIONS_BUDGET_TOKENS} tokens. Shorten the note or archive/promote
                      existing notes first.
                    </p>
                  )}

                  <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                    <span className="text-[11px] text-slate-500">
                      Notes apply automatically to new items; re-enrich to apply immediately.
                    </span>
                    <button
                      type="button"
                      data-testid="re-enrich-item-and-unread-btn"
                      disabled={!isOnline || reEnrichBatchBusy}
                      title={
                        isOnline
                          ? "Queue re-enrichment for this item plus unread items in this feed"
                          : "Connect to home LAN to re-enrich items"
                      }
                      onClick={() => void handleReEnrichItemAndUnread()}
                      className="rounded border border-sky-300 bg-sky-50 px-2.5 py-1 font-medium text-sky-900 hover:bg-sky-100 disabled:opacity-40 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-200"
                    >
                      {reEnrichBatchBusy ? "Queuing…" : "Re-enrich this item + unread"}
                    </button>
                  </div>
                </div>
              )}
            </section>
          );
        })()}

        {/* Content body view selector */}
        {(() => {
          const digestEntries = item.enrichment?.digest_entries ?? [];
          const showDigestTab =
            (feed?.content_kind != null && feed.content_kind !== "article") ||
            digestEntries.length > 0 ||
            Boolean(item.enrichment?.digest_teaser_kind);
          const showTranscriptTab =
            hasTranscript ||
            transcriptStatus === "queued" ||
            transcriptStatus === "downloading" ||
            transcriptStatus === "transcribing" ||
            transcriptStatus === "failed";
          return (
            <div className="mt-4 flex flex-wrap items-center gap-2 text-xs">
              {showDigestTab && (
                <button
                  type="button"
                  data-testid="body-tab-digest"
                  onClick={() => setBodyTab("digest")}
                  className={`rounded px-2 py-1 font-medium ${
                    bodyTab === "digest"
                      ? "bg-sky-600 text-white"
                      : "text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800"
                  }`}
                >
                  Digest
                  {digestEntries.length > 0
                    ? ` (${digestEntries.filter((e) => !e.sponsored).length})`
                    : ""}
                </button>
              )}
              {showTranscriptTab && (
                <button
                  type="button"
                  data-testid="body-tab-transcript"
                  onClick={() => setBodyTab("transcript")}
                  className={`rounded px-2 py-1 font-medium ${
                    bodyTab === "transcript"
                      ? "bg-violet-600 text-white"
                      : "text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800"
                  }`}
                >
                  Transcript
                  {hasTranscript && transcriptSummary?.word_count != null
                    ? ` (${formatWordCountShort(transcriptSummary.word_count)})`
                    : ""}
                </button>
              )}
              <button
                type="button"
                data-testid="body-tab-summary"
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
                data-testid="body-tab-excerpt"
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
                title={
                  isOnline ? "Fetch full extracted plain text from server" : "Requires home LAN"
                }
                onClick={() => void handleLoadFull()}
                className="rounded border border-slate-300 px-2 py-1 font-medium hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
              >
                {loadingFull ? "Loading extracted text…" : "Load full extracted text"}
              </button>
            </div>
          );
        })()}

        {fullError && <p className="mt-2 text-xs text-rose-600 dark:text-rose-400">{fullError}</p>}

        <div className="mt-4">
          {bodyTab === "digest" && (
            <DigestTabPanel
              itemId={item.id}
              externalHref={externalHref ?? null}
              enclosureUrl={item.enclosure_url}
              entries={item.enrichment?.digest_entries ?? []}
              teaserKind={item.enrichment?.digest_teaser_kind}
              highlightTier={appSettings?.digest_highlight_tier ?? 4}
              feedsById={feedsById}
              isOnline={isOnline}
              researchDisabledGlobally={researchDisabledGlobally}
              audioEligible={isAudioItem && !audioDisabled}
              hasTranscript={hasTranscript}
              apiClient={apiClient}
              onSelectItemId={onSelectItemId}
              onSyncAfterOnlineWrite={onSyncAfterOnlineWrite}
            />
          )}

          {bodyTab === "transcript" && (
            <TranscriptTabPanel
              itemId={item.id}
              enclosureUrl={item.enclosure_url}
              summary={transcriptSummary}
              isOnline={isOnline}
              apiClient={apiClient}
              db={db ?? getDefaultDb()}
              onTranscriptCached={onTranscriptCached}
            />
          )}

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
        <ConfirmDialog
          open={retranscribeConfirmOpen}
          title="Re-transcribe episode locally?"
          message="This will download the audio (if not cached) and run local GPU transcription, overriding any existing publisher or local transcript once complete. The current transcript remains visible if re-transcription fails."
          confirmLabel="Re-transcribe"
          onConfirm={() => void handleTriggerTranscribe(true)}
          onCancel={() => setRetranscribeConfirmOpen(false)}
        />
      </div>
    </main>
  );
}
