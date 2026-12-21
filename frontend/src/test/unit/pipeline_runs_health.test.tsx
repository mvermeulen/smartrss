import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SmartRSSApiClient } from "../../api/client";
import {
  formatDurationMs,
  formatPipelineRunDuration,
  formatPipelineRunTrigger,
} from "../../components/health/pipelineRunFormat";
import { SystemHealthView } from "../../components/health/SystemHealthView";
import { DEFAULT_SYNC_META } from "../../db/clientMeta";
import type { PipelineRunResponse, SystemHealthResponse } from "../../types/api";

function makeRun(overrides: Partial<PipelineRunResponse> = {}): PipelineRunResponse {
  return {
    id: "11111111-1111-4111-8111-111111111111",
    trigger: "scheduler_window",
    stages: ["poll_feed", "enrich_item"],
    status: "completed",
    started_at: "2026-12-20T14:00:00.000Z",
    finished_at: "2026-12-20T15:00:00.000Z",
    duration_ms: 3_600_000,
    feeds_polled: 12,
    feeds_not_modified: 4,
    items_polled: 8,
    items_extracted: 7,
    items_clustered: 7,
    items_researched: 0,
    items_enriched: 7,
    jobs_failed: 0,
    total_llm_ms: 14_000,
    notes: null,
    ...overrides,
  };
}

function makeHealthResponse(recentRuns: PipelineRunResponse[]): SystemHealthResponse {
  return {
    db: "ok",
    current_seq: 42,
    instance_epoch: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
    queue_counts: {},
    dead_letter_count: 0,
    recent_runs: recentRuns,
  };
}

function makeApiMock(healthFn: ReturnType<typeof vi.fn>): SmartRSSApiClient {
  return {
    getSystemHealth: healthFn,
    getSystemMetrics: vi.fn().mockResolvedValue({
      window: "24h",
      since: "2026-12-19T14:00:00.000Z",
      stages: [],
      per_feed: [],
    }),
    getFeedsHealth: vi.fn().mockResolvedValue([]),
    listDeadLetterJobs: vi.fn().mockResolvedValue({ total: 0, jobs: [], limit: 25, offset: 0 }),
  } as unknown as SmartRSSApiClient;
}

describe("DW-T12: Pipeline run formatting & SystemHealthView Recent Pipeline Runs", () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "visible",
    });
  });

  it("formats triggers with raw fallback and rounds duration boundaries unambiguously (DW-08)", () => {
    expect(formatPipelineRunTrigger("scheduler_window")).toBe("daemon window");
    expect(formatPipelineRunTrigger("cron_cli")).toBe("cron");
    expect(formatPipelineRunTrigger("manual")).toBe("manual");
    expect(formatPipelineRunTrigger("custom_trigger")).toBe("custom_trigger");

    // DW-08 exact rounding boundaries
    expect(formatDurationMs(-500)).toBe("0ms");
    expect(formatDurationMs(0)).toBe("0ms");
    expect(formatDurationMs(994)).toBe("994ms");
    expect(formatDurationMs(995)).toBe("1.0s");
    expect(formatDurationMs(4200)).toBe("4.2s");
    expect(formatDurationMs(59_949)).toBe("59.9s");
    expect(formatDurationMs(59_950)).toBe("1m");
    expect(formatDurationMs(120_000)).toBe("2m");
    expect(formatDurationMs(125_000)).toBe("2m 5s");
    expect(formatDurationMs(3_599_998)).toBe("1h 0m");
    expect(formatDurationMs(3_600_004)).toBe("1h 0m");
    expect(formatDurationMs(5_400_000)).toBe("1h 30m");

    // Running row with normal elapsed, clock-skew negative clamp, and invalid started_at
    const startIso = "2026-12-20T14:00:00.000Z";
    const startMs = Date.parse(startIso);
    expect(
      formatPipelineRunDuration(
        makeRun({ status: "running", started_at: startIso, duration_ms: null }),
        startMs + 75_000,
      ).text,
    ).toBe("1m 15s so far");
    expect(
      formatPipelineRunDuration(
        makeRun({ status: "running", started_at: startIso, duration_ms: null }),
        startMs - 5_000,
      ).text,
    ).toBe("0ms so far");
    expect(
      formatPipelineRunDuration(
        makeRun({ status: "running", started_at: "not-a-date", duration_ms: null }),
        startMs,
      ).text,
    ).toBe("—");

    // Non-running row with null duration_ms -> "—"
    expect(
      formatPipelineRunDuration(makeRun({ status: "failed", duration_ms: null }), startMs).text,
    ).toBe("—");
    // Non-running row preserves exact ms in title
    expect(
      formatPipelineRunDuration(makeRun({ status: "completed", duration_ms: 4200 }), startMs),
    ).toEqual({ text: "4.2s", title: "4200 ms" });
  });

  it("renders title, Duration header, trigger labels, empty stages, and subtle notes", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-20T15:10:00.000Z"));

    const runs: PipelineRunResponse[] = [
      makeRun({
        id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        trigger: "scheduler_window",
        stages: [],
        status: "running",
        started_at: "2026-12-20T15:00:00.000Z",
        finished_at: null,
        duration_ms: null,
        items_polled: 3,
      }),
      makeRun({
        id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        trigger: "scheduler_window",
        stages: ["poll_feed"],
        status: "failed",
        started_at: "2026-12-20T14:00:00.000Z",
        finished_at: "2026-12-20T14:20:00.000Z",
        duration_ms: 1_200_000,
        notes: "io_workers_dead",
      }),
      makeRun({
        id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        trigger: "cron_cli",
        stages: ["poll_feed", "extract_content"],
        status: "completed",
        started_at: "2026-12-20T13:00:00.000Z",
        finished_at: "2026-12-20T13:00:04.200Z",
        duration_ms: 4200,
        notes: null,
      }),
      makeRun({
        id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
        trigger: "manual",
        stages: ["poll_feed"],
        status: "partial",
        started_at: "2026-12-20T12:00:00.000Z",
        finished_at: "2026-12-20T12:00:08.100Z",
        duration_ms: 8100,
        notes: "worker_shutdown",
      }),
    ];

    const getSystemHealth = vi.fn().mockResolvedValue(makeHealthResponse(runs));
    render(
      <SystemHealthView
        isOnline={true}
        apiClient={makeApiMock(getSystemHealth)}
        syncMeta={DEFAULT_SYNC_META}
        storageStatus="granted"
        storageEstimate={{ usageBytes: 1024, quotaBytes: 10240 }}
        localCounts={{ items: 5, outbox: 0, journal: 0, quarantined: 0 }}
      />,
    );

    await act(async () => {
      await Promise.resolve();
    });

    expect(screen.getByText("Recent Pipeline Runs")).toBeInTheDocument();
    expect(screen.queryByText("Recent Pipeline / Cron Runs")).toBeNull();

    const table = screen.getByTestId("pipeline-runs-table");
    expect(table.textContent).toContain("Duration");
    expect(table.textContent).not.toContain("Duration (ms)");

    const rows = table.querySelectorAll("tbody tr");
    expect(rows.length).toBe(4);

    // Row 0: running daemon window with empty stages -> "—" and "10m so far"
    expect(rows[0]!.children[0]!.textContent).toBe("daemon window");
    expect(rows[0]!.children[0]!.getAttribute("title")).toBe("scheduler_window");
    expect(rows[0]!.children[1]!.textContent).toBe("—");
    expect(rows[0]!.children[4]!.textContent).toBe("10m so far");

    // Row 1: failed crash row surfaces io_workers_dead note
    expect(rows[1]!.children[2]!.textContent).toContain("failed");
    expect(rows[1]!.children[2]!.textContent).toContain("io_workers_dead");
    expect(rows[1]!.children[4]!.textContent).toBe("20m");
    expect(rows[1]!.children[4]!.getAttribute("title")).toBe("1200000 ms");

    // Row 2: cron_cli -> "cron", 4.2s
    expect(rows[2]!.children[0]!.textContent).toBe("cron");
    expect(rows[2]!.children[0]!.getAttribute("title")).toBe("cron_cli");
    expect(rows[2]!.children[4]!.textContent).toBe("4.2s");

    // Row 3: manual -> "manual", 8.1s, worker_shutdown note
    expect(rows[3]!.children[0]!.textContent).toBe("manual");
    expect(rows[3]!.children[2]!.textContent).toContain("worker_shutdown");
    expect(rows[3]!.children[4]!.textContent).toBe("8.1s");
  });

  it("ticks elapsed duration every 15s and auto-refreshes health every 60s when visible (DW-06)", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-20T15:01:00.000Z"));

    const runningInitial = makeRun({
      status: "running",
      started_at: "2026-12-20T15:00:00.000Z",
      finished_at: null,
      duration_ms: null,
      items_polled: 2,
    });
    const runningUpdated = makeRun({
      status: "running",
      started_at: "2026-12-20T15:00:00.000Z",
      finished_at: null,
      duration_ms: null,
      items_polled: 9,
    });

    const getSystemHealth = vi
      .fn()
      .mockResolvedValueOnce(makeHealthResponse([runningInitial]))
      .mockResolvedValueOnce(makeHealthResponse([runningUpdated]));

    render(
      <SystemHealthView
        isOnline={true}
        apiClient={makeApiMock(getSystemHealth)}
        syncMeta={DEFAULT_SYNC_META}
        storageStatus="granted"
        storageEstimate={{ usageBytes: 1024, quotaBytes: 10240 }}
        localCounts={{ items: 5, outbox: 0, journal: 0, quarantined: 0 }}
      />,
    );

    await act(async () => {
      await Promise.resolve();
    });
    expect(getSystemHealth).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("pipeline-runs-table").textContent).toContain("1m so far");

    // Advance 15s -> elapsed display ticks to 1m 15s so far without extra health fetch
    await act(async () => {
      vi.advanceTimersByTime(15_000);
    });
    expect(screen.getByTestId("pipeline-runs-table").textContent).toContain("1m 15s so far");
    expect(getSystemHealth).toHaveBeenCalledTimes(1);

    // Advance another 45s (total 60s) while visible -> auto-refreshes getSystemHealth()
    await act(async () => {
      vi.advanceTimersByTime(45_000);
      await Promise.resolve();
    });
    expect(getSystemHealth).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("pipeline-runs-table").textContent).toContain("2m so far");
    expect(screen.getByTestId("pipeline-runs-table").textContent).toContain("9 / 7 / 7 / 7");

    // Hide document -> 60s refresh is skipped while hidden
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "hidden",
    });
    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await Promise.resolve();
    });
    expect(getSystemHealth).toHaveBeenCalledTimes(2);
  });

  it("does not run background health refresh when no pipeline run is running (DW-06)", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-20T15:01:00.000Z"));

    const getSystemHealth = vi.fn().mockResolvedValue(makeHealthResponse([makeRun()]));
    render(
      <SystemHealthView
        isOnline={true}
        apiClient={makeApiMock(getSystemHealth)}
        syncMeta={DEFAULT_SYNC_META}
        storageStatus="granted"
        storageEstimate={{ usageBytes: 1024, quotaBytes: 10240 }}
        localCounts={{ items: 5, outbox: 0, journal: 0, quarantined: 0 }}
      />,
    );

    await act(async () => {
      await Promise.resolve();
    });
    expect(getSystemHealth).toHaveBeenCalledTimes(1);

    await act(async () => {
      vi.advanceTimersByTime(180_000);
      await Promise.resolve();
    });
    expect(getSystemHealth).toHaveBeenCalledTimes(1);
  });
});
