/** Pure relative-time & deferred-poll helpers for feed tables (Y-07 option 1). */

/**
 * Backend poll jitter is +/- 10% (domain/backoff.py). Flag a feed's next poll as deferred
 * when the scheduled gap exceeds the configured poll interval by more than 20%.
 */
export const POLL_DEFERRED_JITTER_MARGIN = 1.2;

function formatCompactSpan(totalMinutes: number): string {
  const mins = Math.max(1, Math.round(totalMinutes));
  if (mins < 60) {
    return `${mins} min`;
  }
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (hrs < 24) {
    return remMins > 0 ? `${hrs} h ${remMins} m` : `${hrs} h`;
  }
  const days = Math.floor(hrs / 24);
  const remHrs = hrs % 24;
  return remHrs > 0 ? `${days} d ${remHrs} h` : `${days} d`;
}

export function formatRelativePollTime(iso: string | null | undefined, nowMs = Date.now()): string {
  if (!iso) return "—";
  const targetMs = Date.parse(iso);
  if (Number.isNaN(targetMs)) return "—";
  const diffMs = targetMs - nowMs;
  const absSec = Math.abs(diffMs) / 1000;
  if (diffMs <= 0) {
    if (absSec < 60) return "just now";
    return `${formatCompactSpan(absSec / 60)} ago`;
  }
  if (absSec < 60) return "due now";
  return `in ${formatCompactSpan(absSec / 60)}`;
}

export function isPollDeferred(
  lastFetchedAt: string | null | undefined,
  nextFetchAt: string | null | undefined,
  pollIntervalMinutes: number,
): boolean {
  if (!lastFetchedAt || !nextFetchAt) return false;
  const lastMs = Date.parse(lastFetchedAt);
  const nextMs = Date.parse(nextFetchAt);
  if (Number.isNaN(lastMs) || Number.isNaN(nextMs)) return false;
  const gapMs = nextMs - lastMs;
  const expectedMs = Math.max(pollIntervalMinutes, 5) * 60_000;
  return gapMs > expectedMs * POLL_DEFERRED_JITTER_MARGIN;
}

export function describeDeferredPoll(
  lastFetchedAt: string | null | undefined,
  nextFetchAt: string | null | undefined,
  pollIntervalMinutes: number,
): string | null {
  if (!lastFetchedAt || !nextFetchAt) return null;
  if (!isPollDeferred(lastFetchedAt, nextFetchAt, pollIntervalMinutes)) return null;
  const gapMin = (Date.parse(nextFetchAt) - Date.parse(lastFetchedAt)) / 60_000;
  return `Next poll scheduled ~${formatCompactSpan(gapMin)} after last poll (configured: ${pollIntervalMinutes} min)`;
}
