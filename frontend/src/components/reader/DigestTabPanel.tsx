import { useMemo, useState } from "react";
import type { SmartRSSApiClient } from "../../api/client";
import { safeExternalHref } from "../../security/urlSafety";
import type {
  DigestCoverageMatchDTO,
  DigestEntryDTO,
  DigestTeaserKind,
  ResearchSourceDTO,
  SyncFeedDTO,
} from "../../types/sync";

const ENTRY_TIER_STYLES: Record<number, { label: string; cls: string }> = {
  5: {
    label: "T5 Must",
    cls: "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200",
  },
  4: {
    label: "T4 High",
    cls: "bg-sky-100 text-sky-900 dark:bg-sky-900/50 dark:text-sky-200",
  },
  3: {
    label: "T3 Look",
    cls: "bg-indigo-100 text-indigo-900 dark:bg-indigo-900/50 dark:text-indigo-200",
  },
  2: {
    label: "T2 Low",
    cls: "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300",
  },
  1: {
    label: "T1 Skip",
    cls: "bg-slate-100 text-slate-500 dark:bg-slate-800/60 dark:text-slate-400",
  },
};

function formatPodcastTimestampHref(
  enclosureUrl: string | null | undefined,
  seconds: number | null | undefined,
): string | null {
  if (!enclosureUrl) return null;
  const safe = safeExternalHref(enclosureUrl);
  if (!safe) return null;
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return safe;
  const base = safe.split("#", 1)[0];
  return `${base}#t=${Math.floor(seconds)}`;
}

function formatSourceType(sourceType: string): string {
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

export function DigestTabPanel({
  itemId,
  externalHref,
  enclosureUrl,
  entries,
  teaserKind,
  highlightTier,
  feedsById,
  isOnline,
  researchDisabledGlobally,
  audioEligible = false,
  hasTranscript = false,
  apiClient,
  onSelectItemId,
  onSyncAfterOnlineWrite,
}: {
  itemId: string;
  externalHref: string | null;
  enclosureUrl: string | null | undefined;
  entries: readonly DigestEntryDTO[];
  teaserKind: DigestTeaserKind | null | undefined;
  highlightTier: number;
  feedsById?: ReadonlyMap<string, SyncFeedDTO>;
  isOnline: boolean;
  researchDisabledGlobally: boolean;
  audioEligible?: boolean;
  hasTranscript?: boolean;
  apiClient: SmartRSSApiClient | null;
  onSelectItemId?: (itemId: string) => void;
  onSyncAfterOnlineWrite?: () => Promise<void>;
}) {
  const [onlyHighlighted, setOnlyHighlighted] = useState(false);
  const [hideCovered, setHideCovered] = useState(false);
  const [showSponsored, setShowSponsored] = useState(false);
  const [busyEntryId, setBusyEntryId] = useState<string | null>(null);
  const [entryToastById, setEntryToastById] = useState<Record<string, string>>({});

  // Resolve live Dexie feed titles and drop unsubscribed feeds (HD-07)
  const resolveLiveCoverage = (
    matches: readonly DigestCoverageMatchDTO[],
  ): Array<DigestCoverageMatchDTO & { live_feed_title: string }> => {
    const out: Array<DigestCoverageMatchDTO & { live_feed_title: string }> = [];
    for (const m of matches) {
      const liveFeed = feedsById?.get(m.feed_id);
      if (liveFeed && liveFeed.status === "unsubscribed") {
        continue;
      }
      out.push({
        ...m,
        live_feed_title: liveFeed?.title ?? m.feed_title,
      });
    }
    return out;
  };

  const { editorialCount, highlightedCount, sponsoredCount, visibleGroups } = useMemo(() => {
    let editorial = 0;
    let highlighted = 0;
    let sponsored = 0;

    const visible: DigestEntryDTO[] = [];
    for (const entry of entries) {
      if (entry.sponsored) {
        sponsored += 1;
        if (showSponsored) {
          visible.push(entry);
        }
        continue;
      }
      editorial += 1;
      const tier = entry.relevance_tier ?? 0;
      if (tier >= highlightTier) {
        highlighted += 1;
      }
      if (onlyHighlighted && tier < highlightTier) {
        continue;
      }
      if (hideCovered) {
        const liveMatches = resolveLiveCoverage(entry.also_in_feeds ?? []);
        if (liveMatches.length > 0) {
          continue;
        }
      }
      visible.push(entry);
    }

    // Group contiguous/ordered entries by section label while preserving source order
    const groups: Array<{ section: string | null; items: DigestEntryDTO[] }> = [];
    for (const entry of visible) {
      const sec = entry.section?.trim() || null;
      const last = groups[groups.length - 1];
      if (last && last.section === sec) {
        last.items.push(entry);
      } else {
        groups.push({ section: sec, items: [entry] });
      }
    }

    return {
      editorialCount: editorial,
      highlightedCount: highlighted,
      sponsoredCount: sponsored,
      visibleGroups: groups,
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [entries, feedsById, hideCovered, highlightTier, onlyHighlighted, showSponsored]);

  const handleEntryDigDeeper = async (entry: DigestEntryDTO) => {
    const entryAudioEligible = audioEligible && entry.timestamp_seconds != null;
    if (
      !apiClient ||
      !isOnline ||
      researchDisabledGlobally ||
      (entry.links.length === 0 && !entryAudioEligible)
    ) {
      return;
    }
    setBusyEntryId(entry.entry_id);
    setEntryToastById((prev) =>
      Object.fromEntries(Object.entries(prev).filter(([k]) => k !== entry.entry_id)),
    );
    try {
      const res = await apiClient.triggerDigestEntryResearch(itemId, entry.entry_id, {
        force_refetch: true,
        include_pdfs: true,
      });
      setEntryToastById((prev) => ({
        ...prev,
        [entry.entry_id]: res.transcription_triggered
          ? "Transcription & entry analysis queued — will update once transcribed."
          : res.publisher_transcript_used
            ? "Publisher transcript parsed — entry analysis queued."
            : res.status === "rerun_marked"
              ? "Entry research rerun queued."
              : "Entry research queued — will update shortly.",
      }));
      void onSyncAfterOnlineWrite?.();
    } catch (err) {
      setEntryToastById((prev) => ({
        ...prev,
        [entry.entry_id]: err instanceof Error ? err.message : String(err),
      }));
    } finally {
      setBusyEntryId(null);
    }
  };

  const renderEntrySources = (entry: DigestEntryDTO, sources: readonly ResearchSourceDTO[]) => {
    if (sources.length === 0) return null;
    return (
      <div
        data-testid={`digest-entry-sources-${entry.entry_id}`}
        className="mt-2 flex flex-wrap items-center gap-1.5"
      >
        {sources.map((src, i) => {
          const href = safeExternalHref(src.source_url);
          return (
            <span
              key={src.id ?? `${src.source_url}-${i}`}
              className="inline-flex items-center gap-1 rounded border border-sky-200 bg-sky-50/70 px-1.5 py-0.5 text-[11px] dark:border-sky-800 dark:bg-sky-950/50"
            >
              <span className="font-mono text-[10px] font-semibold text-sky-900 dark:text-sky-200">
                {formatSourceType(src.source_type)}
              </span>
              {href ? (
                <a
                  href={href}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-sky-800 hover:underline dark:text-sky-300"
                >
                  {src.title || src.source_url}
                </a>
              ) : (
                <span className="text-slate-600 dark:text-slate-300">
                  {src.title || "(blocked URL)"}
                </span>
              )}
              {src.fetch_status === "failed" && (
                <>
                  <span className="rounded bg-rose-100 px-1 text-[10px] font-semibold text-rose-800 dark:bg-rose-900/50 dark:text-rose-200">
                    Failed
                  </span>
                  {isOnline && !researchDisabledGlobally && (
                    <button
                      type="button"
                      data-testid={`digest-entry-retry-btn-${entry.entry_id}`}
                      disabled={busyEntryId === entry.entry_id}
                      onClick={() => void handleEntryDigDeeper(entry)}
                      className="rounded border border-sky-300 bg-white px-1 text-[10px] text-sky-900 hover:bg-sky-100 disabled:opacity-40 dark:border-sky-700 dark:bg-slate-900 dark:text-sky-200"
                    >
                      Retry
                    </button>
                  )}
                </>
              )}
              {src.fetch_status === "skipped_guardrail" && (
                <span className="rounded bg-amber-100 px-1 text-[10px] font-semibold text-amber-800 dark:bg-amber-900/50 dark:text-amber-200">
                  Skipped
                </span>
              )}
            </span>
          );
        })}
      </div>
    );
  };

  return (
    <div data-testid="digest-tab-panel" className="space-y-3">
      {/* Teaser / paywall banners (HD-04-F1) */}
      {teaserKind === "paid_paywall" && (
        <div
          data-testid="digest-teaser-paid-banner"
          className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200"
        >
          Paid post: only the teaser is available.{" "}
          {externalHref ? (
            <a
              href={externalHref}
              target="_blank"
              rel="noopener noreferrer"
              className="font-semibold underline hover:text-amber-700 dark:hover:text-amber-100"
            >
              Open the original.
            </a>
          ) : (
            "Open the original."
          )}
        </div>
      )}
      {teaserKind === "feed_teaser" && (
        <div
          data-testid="digest-teaser-feed-banner"
          className="rounded-md border border-sky-300 bg-sky-50 px-3 py-2 text-xs text-sky-950 dark:border-sky-800 dark:bg-sky-950/50 dark:text-sky-200"
        >
          Only a teaser is in the feed.{" "}
          {externalHref ? (
            <a
              href={externalHref}
              target="_blank"
              rel="noopener noreferrer"
              className="font-semibold underline hover:text-sky-700 dark:hover:text-sky-100"
            >
              Open the original.
            </a>
          ) : (
            "Open the original."
          )}
        </div>
      )}

      {/* Summary header + filter toggles */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-xs dark:border-slate-800 dark:bg-slate-900/70">
        <div
          data-testid="digest-summary-counts"
          className="font-medium text-slate-700 dark:text-slate-200"
        >
          {editorialCount} {editorialCount === 1 ? "story" : "stories"} · {highlightedCount}{" "}
          highlighted (tier ≥ {highlightTier})
        </div>
        <div className="flex flex-wrap items-center gap-3 text-[11px]">
          <label className="flex cursor-pointer items-center gap-1.5">
            <input
              type="checkbox"
              data-testid="digest-filter-highlighted"
              checked={onlyHighlighted}
              onChange={(e) => setOnlyHighlighted(e.target.checked)}
            />
            Only highlighted (tier ≥ {highlightTier})
          </label>
          <label className="flex cursor-pointer items-center gap-1.5">
            <input
              type="checkbox"
              data-testid="digest-filter-hide-covered"
              checked={hideCovered}
              onChange={(e) => setHideCovered(e.target.checked)}
            />
            Hide stories already in my feeds
          </label>
          {sponsoredCount > 0 && (
            <label className="flex cursor-pointer items-center gap-1.5 text-slate-500">
              <input
                type="checkbox"
                data-testid="digest-filter-show-sponsored"
                checked={showSponsored}
                onChange={(e) => setShowSponsored(e.target.checked)}
              />
              Show sponsored ({sponsoredCount})
            </label>
          )}
        </div>
      </div>

      {/* Entries list */}
      {entries.length === 0 ? (
        <p
          data-testid="digest-empty-notice"
          className="rounded-md border border-slate-200 bg-slate-50 p-4 text-xs italic text-slate-500 dark:border-slate-800 dark:bg-slate-900/50"
        >
          No structured digest entries extracted yet. Switch to Feed Summary or reprocess this
          digest.
        </p>
      ) : visibleGroups.length === 0 ? (
        <p
          data-testid="digest-filtered-empty-notice"
          className="rounded-md border border-slate-200 bg-slate-50 p-4 text-xs italic text-slate-500 dark:border-slate-800 dark:bg-slate-900/50"
        >
          No digest entries match the active filters.
        </p>
      ) : (
        <div className="space-y-4">
          {visibleGroups.map((group, gIdx) => (
            <section key={`${group.section ?? "general"}-${gIdx}`} className="space-y-2">
              {group.section && (
                <h3
                  data-testid={`digest-section-heading-${gIdx}`}
                  className="text-xs font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400"
                >
                  {group.section}
                </h3>
              )}
              <div className="space-y-2.5">
                {group.items.map((entry) => {
                  const tierBadge =
                    entry.relevance_tier != null
                      ? ENTRY_TIER_STYLES[entry.relevance_tier]
                      : undefined;
                  const isHighlighted =
                    !entry.sponsored && (entry.relevance_tier ?? 0) >= highlightTier;
                  const primaryHref = entry.links[0] ? safeExternalHref(entry.links[0].url) : null;
                  const tsHref = formatPodcastTimestampHref(enclosureUrl, entry.timestamp_seconds);
                  const liveCoverage = resolveLiveCoverage(entry.also_in_feeds ?? []);
                  const bodyText = entry.gist || entry.source_excerpt;
                  const entryAudioEligible = audioEligible && entry.timestamp_seconds != null;
                  const canDigDeeper =
                    !entry.sponsored &&
                    isOnline &&
                    !researchDisabledGlobally &&
                    (entry.links.length > 0 || entryAudioEligible) &&
                    busyEntryId !== entry.entry_id;
                  const entryToast = entryToastById[entry.entry_id];

                  return (
                    <article
                      key={entry.entry_id}
                      data-testid={`digest-entry-card-${entry.entry_id}`}
                      data-sponsored={String(entry.sponsored)}
                      className={`rounded-lg border p-3 text-xs ${
                        entry.sponsored
                          ? "border-slate-200 bg-slate-50/70 opacity-75 dark:border-slate-800 dark:bg-slate-900/40"
                          : isHighlighted
                            ? "border-sky-300 bg-sky-50/40 dark:border-sky-800 dark:bg-sky-950/20"
                            : "border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/60"
                      }`}
                    >
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                          {entry.sponsored ? (
                            <span
                              data-testid={`digest-entry-sponsored-badge-${entry.entry_id}`}
                              className="rounded bg-slate-200 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-slate-600 dark:bg-slate-800 dark:text-slate-400"
                            >
                              Sponsored
                            </span>
                          ) : (
                            tierBadge && (
                              <span
                                data-testid={`digest-entry-tier-${entry.entry_id}`}
                                className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${tierBadge.cls}`}
                              >
                                {tierBadge.label}
                              </span>
                            )
                          )}
                          {entry.timestamp &&
                            (tsHref ? (
                              <a
                                href={tsHref}
                                target="_blank"
                                rel="noopener noreferrer"
                                data-testid={`digest-entry-timestamp-${entry.entry_id}`}
                                className="rounded bg-indigo-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-indigo-900 hover:bg-indigo-200 dark:bg-indigo-900/60 dark:text-indigo-200"
                              >
                                ▶ {entry.timestamp}
                              </a>
                            ) : (
                              <span
                                data-testid={`digest-entry-timestamp-${entry.entry_id}`}
                                className="rounded bg-indigo-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-indigo-900 dark:bg-indigo-900/60 dark:text-indigo-200"
                              >
                                ▶ {entry.timestamp}
                              </span>
                            ))}
                          {entry.gist_source === "dig_deeper" && (
                            <span
                              data-testid={`digest-entry-grounded-badge-${entry.entry_id}`}
                              className="rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200"
                            >
                              Grounded from linked article
                            </span>
                          )}
                          {entry.gist_source === "transcript" && (
                            <span
                              data-testid={`digest-entry-transcript-badge-${entry.entry_id}`}
                              className="rounded bg-violet-100 px-1.5 py-0.5 text-[10px] font-semibold text-violet-900 dark:bg-violet-900/50 dark:text-violet-200"
                            >
                              Audio transcript
                            </span>
                          )}
                          <h4 className="text-sm font-semibold leading-snug text-slate-900 dark:text-slate-100">
                            {primaryHref ? (
                              <a
                                href={primaryHref}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="hover:text-sky-600 hover:underline dark:hover:text-sky-400"
                              >
                                {entry.headline}
                              </a>
                            ) : (
                              entry.headline
                            )}
                          </h4>
                        </div>

                        {!entry.sponsored && (
                          <button
                            type="button"
                            data-testid={`digest-entry-dig-deeper-${entry.entry_id}`}
                            disabled={!canDigDeeper}
                            title={
                              !isOnline
                                ? "Requires home LAN connection"
                                : researchDisabledGlobally
                                  ? "Mini-research is disabled in Settings"
                                  : entry.links.length === 0 && !entryAudioEligible
                                    ? "No linked source URL on this entry"
                                    : entry.links.length === 0 && entryAudioEligible
                                      ? hasTranscript
                                        ? "Analyze this segment from the audio transcript"
                                        : "Transcribe & analyze"
                                      : "Fetch this entry's linked article/paper and synthesize context"
                            }
                            onClick={() => void handleEntryDigDeeper(entry)}
                            className="shrink-0 rounded border border-sky-300 bg-sky-50 px-2 py-0.5 text-[11px] font-medium text-sky-900 hover:bg-sky-100 disabled:opacity-40 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-200"
                          >
                            {busyEntryId === entry.entry_id ? "Researching…" : "Dig Deeper"}
                          </button>
                        )}
                      </div>

                      {bodyText && (
                        <p className="mt-1.5 leading-relaxed text-slate-700 dark:text-slate-300">
                          {bodyText}
                        </p>
                      )}

                      {entry.relevance_rationale && !entry.sponsored && (
                        <p className="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
                          <strong>Why:</strong> {entry.relevance_rationale}
                        </p>
                      )}

                      {/* Source domain chips + live "Also in <Feed>" coverage pills */}
                      {(entry.links.length > 0 || liveCoverage.length > 0) && (
                        <div className="mt-2 flex flex-wrap items-center gap-1.5">
                          {entry.links.map((lk, idx) => {
                            const href = safeExternalHref(lk.url);
                            if (!href) return null;
                            return (
                              <a
                                key={`${lk.canonical_url}-${idx}`}
                                href={href}
                                target="_blank"
                                rel="noopener noreferrer"
                                title={lk.anchor || lk.url}
                                className="rounded border border-slate-200 bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-700 hover:bg-slate-200 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700"
                              >
                                {lk.domain}
                              </a>
                            );
                          })}
                          {liveCoverage.map((match) => (
                            <button
                              key={`${match.feed_id}-${match.item_id}`}
                              type="button"
                              data-testid={`digest-also-in-${entry.entry_id}-${match.item_id}`}
                              title={`${match.item_title} (${match.match_type === "exact_url" ? "exact URL match" : `similarity ${(match.similarity ?? 0).toFixed(2)}`})`}
                              onClick={() => onSelectItemId?.(match.item_id)}
                              className="rounded border border-emerald-300 bg-emerald-50 px-1.5 py-0.5 text-[11px] font-medium text-emerald-900 hover:bg-emerald-100 dark:border-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-200"
                            >
                              Also in {match.live_feed_title}
                            </button>
                          ))}
                        </div>
                      )}

                      {entry.research_context && (
                        <div
                          data-testid={`digest-entry-research-context-${entry.entry_id}`}
                          className="mt-2 rounded border border-sky-200 bg-white/90 p-2 text-slate-800 dark:border-sky-900 dark:bg-slate-950/70 dark:text-slate-200"
                        >
                          <div className="text-[10px] font-semibold uppercase text-sky-800 dark:text-sky-300">
                            Primary Source Context
                          </div>
                          <p className="mt-0.5 whitespace-pre-wrap leading-relaxed">
                            {entry.research_context}
                          </p>
                        </div>
                      )}

                      {entry.research_sources &&
                        entry.research_sources.length > 0 &&
                        renderEntrySources(entry, entry.research_sources)}

                      {entryToast && (
                        <p
                          role="status"
                          data-testid={`digest-entry-toast-${entry.entry_id}`}
                          className="mt-1.5 text-[11px] text-sky-700 dark:text-sky-300"
                        >
                          {entryToast}
                        </p>
                      )}
                    </article>
                  );
                })}
              </div>
            </section>
          ))}
        </div>
      )}
    </div>
  );
}
