import { useEffect, useMemo, useState } from "react";
import type { SmartRSSApiClient } from "../../api/client";
import {
  saveCachedTranscript,
  toCachedTranscriptRecord,
  type CachedTranscriptRecord,
  type SmartRSSDB,
} from "../../db/schema";
import { safeExternalHref } from "../../security/urlSafety";
import type { TranscriptSegmentDTO } from "../../types/api";
import type { ItemTranscriptSummaryDTO } from "../../types/sync";

export interface TranscriptParagraph {
  start_ms: number;
  end_ms: number;
  speaker: string | null;
  text: string;
}

export function formatTimestampMs(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const hrs = Math.floor(totalSec / 3600);
  const mins = Math.floor((totalSec % 3600) / 60);
  const secs = totalSec % 60;
  if (hrs > 0) {
    return `${hrs}:${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

export function formatAudioHrefWithOffset(
  enclosureUrl: string | null | undefined,
  startMs: number,
): string | null {
  if (!enclosureUrl) return null;
  const safe = safeExternalHref(enclosureUrl);
  if (!safe) return null;
  const sec = Math.max(0, Math.floor(startMs / 1000));
  const base = safe.split("#", 1)[0];
  return `${base}#t=${sec}`;
}

/**
 * Group transcript segments for comfortable reading (1i §8.3):
 * - Publisher transcripts keep paragraphs 1:1 with speaker labels.
 * - Local Whisper transcripts group short segments into ~35 s / sentence-boundary paragraphs.
 */
export function groupTranscriptParagraphs(
  segments: readonly TranscriptSegmentDTO[],
  source: "publisher" | "local",
): TranscriptParagraph[] {
  if (segments.length === 0) return [];
  if (source === "publisher") {
    return segments
      .filter((s) => s.text.trim().length > 0)
      .map((s) => ({
        start_ms: s.start_ms,
        end_ms: s.end_ms,
        speaker: s.speaker,
        text: s.text.trim(),
      }));
  }

  const paragraphs: TranscriptParagraph[] = [];
  let curStart = 0;
  let curEnd = 0;
  let curSpeaker: string | null = null;
  let parts: string[] = [];

  const flush = () => {
    if (parts.length === 0) return;
    paragraphs.push({
      start_ms: curStart,
      end_ms: curEnd,
      speaker: curSpeaker,
      text: parts.join(" "),
    });
    parts = [];
  };

  for (const seg of segments) {
    const clean = seg.text.trim();
    if (!clean) continue;
    if (parts.length === 0) {
      curStart = seg.start_ms;
      curEnd = seg.end_ms;
      curSpeaker = seg.speaker ?? null;
      parts.push(clean);
      continue;
    }
    const elapsedMs = seg.end_ms - curStart;
    const prevEndedSentence = /[.!?]["')\]]?$/.test(parts[parts.length - 1] ?? "");
    const speakerChanged = (seg.speaker ?? null) !== curSpeaker;
    const shouldBreak =
      speakerChanged || (elapsedMs >= 35_000 && prevEndedSentence) || elapsedMs >= 55_000;
    if (shouldBreak) {
      flush();
      curStart = seg.start_ms;
      curEnd = seg.end_ms;
      curSpeaker = seg.speaker ?? null;
      parts.push(clean);
    } else {
      curEnd = Math.max(curEnd, seg.end_ms);
      parts.push(clean);
    }
  }
  flush();
  return paragraphs;
}

function formatDurationMinutes(seconds: number | null): string | null {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return null;
  const mins = Math.round(seconds / 60);
  if (mins < 60) return `${mins}m`;
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return `${h}h ${m}m`;
}

export function TranscriptTabPanel({
  itemId,
  enclosureUrl,
  summary,
  isOnline,
  apiClient,
  db,
  onTranscriptCached,
}: {
  itemId: string;
  enclosureUrl: string | null | undefined;
  summary: ItemTranscriptSummaryDTO | null | undefined;
  isOnline: boolean;
  apiClient: SmartRSSApiClient | null;
  db: SmartRSSDB;
  onTranscriptCached?: (itemId: string, plainText: string, evictedIds: string[]) => void;
}) {
  const [record, setRecord] = useState<CachedTranscriptRecord | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const normalizedId = itemId.toLowerCase();
  const hasTranscript = Boolean(summary?.has_transcript);
  const summarySource = summary?.source ?? null;
  const summaryWordCount = summary?.word_count ?? null;

  useEffect(() => {
    let cancelled = false;
    setError(null);

    async function load() {
      const cached = await db.transcripts.get(normalizedId);
      if (cancelled) return;
      if (cached) {
        setRecord(cached);
      } else {
        setRecord(null);
      }

      if (!hasTranscript) {
        setLoading(false);
        return;
      }

      const isStale =
        !cached ||
        (summarySource !== null && cached.source !== summarySource) ||
        (summaryWordCount !== null && cached.word_count !== summaryWordCount);

      if (isStale && isOnline && apiClient) {
        setLoading(true);
        try {
          const fresh = await apiClient.getItemTranscript(normalizedId);
          if (cancelled) return;
          const nextRec = toCachedTranscriptRecord(fresh);
          const evicted = await saveCachedTranscript(db, nextRec);
          if (cancelled) return;
          setRecord(nextRec);
          onTranscriptCached?.(normalizedId, nextRec.plain_text, evicted);
        } catch (err) {
          if (!cancelled) {
            setError(err instanceof Error ? err.message : String(err));
          }
        } finally {
          if (!cancelled) {
            setLoading(false);
          }
        }
      } else {
        setLoading(false);
      }
    }

    void load();
    return () => {
      cancelled = true;
    };
  }, [
    apiClient,
    db,
    hasTranscript,
    isOnline,
    normalizedId,
    onTranscriptCached,
    summarySource,
    summaryWordCount,
  ]);

  const paragraphs = useMemo(
    () => (record ? groupTranscriptParagraphs(record.segments, record.source) : []),
    [record],
  );

  if (!hasTranscript) {
    const st = summary?.status ?? "none";
    if (st === "queued" || st === "downloading" || st === "transcribing") {
      return (
        <div
          data-testid="transcript-progress-notice"
          className="rounded-md border border-sky-200 bg-sky-50 px-3 py-3 text-xs text-sky-900 dark:border-sky-900 dark:bg-sky-950/40 dark:text-sky-200"
        >
          {st === "queued" && "Transcription is queued — waiting for worker."}
          {st === "downloading" && "Downloading episode audio…"}
          {st === "transcribing" && "Transcribing audio on local host GPU…"}
        </div>
      );
    }
    if (st === "failed") {
      return (
        <div
          data-testid="transcript-failed-notice"
          className="rounded-md border border-rose-200 bg-rose-50 px-3 py-3 text-xs text-rose-900 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-200"
        >
          Transcription failed{summary?.error_summary ? `: ${summary.error_summary}` : "."}
        </div>
      );
    }
    return (
      <p
        data-testid="transcript-empty-notice"
        className="rounded-md border border-slate-200 bg-slate-50 p-4 text-xs italic text-slate-500 dark:border-slate-800 dark:bg-slate-900/50"
      >
        No transcript available yet. Click &ldquo;Transcribe episode&rdquo; to generate one on
        demand.
      </p>
    );
  }

  if (loading && !record) {
    return (
      <p
        data-testid="transcript-loading"
        className="rounded-md border border-slate-200 bg-slate-50 p-4 text-xs text-slate-600 dark:border-slate-800 dark:bg-slate-900/50 dark:text-slate-300"
      >
        Loading transcript…
      </p>
    );
  }

  if (!record) {
    return (
      <div
        data-testid="transcript-offline-unavailable"
        className="rounded-md border border-amber-200 bg-amber-50 p-4 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
      >
        {error
          ? `Failed to load transcript: ${error}`
          : "Transcript available on server — connect to home LAN to load."}
      </div>
    );
  }

  const durationLabel = formatDurationMinutes(record.audio_duration_s);

  return (
    <div data-testid="transcript-tab-panel" className="space-y-3">
      {error && (
        <p className="rounded border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200">
          Showing cached transcript (refresh error: {error})
        </p>
      )}

      {record.quality_flags.length > 0 && (
        <div
          data-testid="transcript-quality-warning"
          className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200"
        >
          <strong>Transcript quality notice:</strong> {record.quality_flags.join(", ")}
        </div>
      )}

      <div className="space-y-3 text-sm leading-relaxed text-slate-800 dark:text-slate-200">
        {paragraphs.map((para, idx) => {
          const tsLabel = formatTimestampMs(para.start_ms);
          const href = formatAudioHrefWithOffset(enclosureUrl, para.start_ms);
          return (
            <p key={`${para.start_ms}-${idx}`} data-testid={`transcript-para-${idx}`}>
              {href ? (
                <a
                  href={href}
                  target="_blank"
                  rel="noopener noreferrer"
                  data-testid={`transcript-ts-link-${idx}`}
                  className="mr-2 inline-block rounded bg-indigo-100 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-indigo-900 hover:bg-indigo-200 dark:bg-indigo-900/60 dark:text-indigo-200"
                >
                  ▶ {tsLabel}
                </a>
              ) : (
                <span className="mr-2 inline-block rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                  ▶ {tsLabel}
                </span>
              )}
              {para.speaker && (
                <strong className="mr-1.5 font-semibold text-slate-950 dark:text-white">
                  {para.speaker}:
                </strong>
              )}
              <span>{para.text}</span>
            </p>
          );
        })}
      </div>

      <footer
        data-testid="transcript-provenance-footer"
        className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-slate-200 pt-2 text-[11px] text-slate-500 dark:border-slate-800 dark:text-slate-400"
      >
        <span>
          Source: <strong>{record.source === "publisher" ? "Publisher" : "Local"}</strong>
        </span>
        <span>Engine: {record.engine}</span>
        {record.model && <span>Model: {record.model}</span>}
        <span>Language: {record.language}</span>
        {durationLabel && <span>Duration: {durationLabel}</span>}
        <span>{record.word_count.toLocaleString()} words</span>
        {!isOnline && <span className="text-amber-700 dark:text-amber-300">Cached offline</span>}
      </footer>
    </div>
  );
}
