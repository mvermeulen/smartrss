import type { PipelineRunResponse } from "../../types/api";

const TRIGGER_LABELS: Record<string, string> = {
  scheduler_window: "daemon window",
  cron_cli: "cron",
  manual: "manual",
};

export interface FormattedRunDuration {
  text: string;
  title?: string;
}

export function formatPipelineRunTrigger(trigger: string): string {
  return TRIGGER_LABELS[trigger] ?? trigger;
}

/**
 * Unambiguous rounded duration formatter (DW-08):
 * - < 995 ms -> "<N>ms"
 * - < 59_950 ms -> "<X.X>s"
 * - >= 59_950 ms -> round to nearest second:
 *     - < 3600 s -> "<M>m" when secs === 0 else "<M>m <S>s"
 *     - >= 3600 s -> "<H>h <M>m"
 */
export function formatDurationMs(ms: number): string {
  const safeMs = Math.max(0, ms);
  if (safeMs < 995) {
    return `${Math.round(safeMs)}ms`;
  }
  if (safeMs < 59_950) {
    return `${(safeMs / 1000).toFixed(1)}s`;
  }
  const totalSeconds = Math.round(safeMs / 1000);
  if (totalSeconds < 3600) {
    const mins = Math.floor(totalSeconds / 60);
    const secs = totalSeconds % 60;
    return secs === 0 ? `${mins}m` : `${mins}m ${secs}s`;
  }
  const hours = Math.floor(totalSeconds / 3600);
  const mins = Math.floor((totalSeconds % 3600) / 60);
  return `${hours}h ${mins}m`;
}

export function formatPipelineRunDuration(
  run: Pick<PipelineRunResponse, "status" | "started_at" | "duration_ms">,
  nowMs: number = Date.now(),
): FormattedRunDuration {
  if (run.status === "running") {
    const startedMs = Date.parse(run.started_at);
    if (Number.isNaN(startedMs)) {
      return { text: "—" };
    }
    const elapsedMs = Math.max(0, nowMs - startedMs);
    return {
      text: `${formatDurationMs(elapsedMs)} so far`,
      title: `Started ${new Date(startedMs).toLocaleString()}`,
    };
  }
  if (run.duration_ms !== null) {
    return {
      text: formatDurationMs(run.duration_ms),
      title: `${run.duration_ms} ms`,
    };
  }
  return { text: "—" };
}
