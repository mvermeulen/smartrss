import { useCallback, useEffect, useRef, useState } from "react";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import type { StorageEstimateInfo } from "../../db/clientMeta";
import type { ServerVersionMeta, SyncCursorMeta } from "../../db/schema";
import { fetchServerHealthVersion, type HealthVersionResult } from "../../sync/probe";
import {
  compareClientServerVersion,
  formatVersionObservedAt,
  getClientBuildHash,
  getClientVersion,
  STALE_VERSION_AGE_MS,
} from "../../sync/version";
import type {
  DeadLetterListResponse,
  FeedResponse,
  MetricsWindow,
  SystemHealthResponse,
  SystemMetricsResponse,
} from "../../types/api";
import type { StoragePersistenceStatus } from "../../types/ui";
import { describeDeferredPoll, formatRelativePollTime } from "../feeds/feedSchedule";
import { formatPipelineRunDuration, formatPipelineRunTrigger } from "./pipelineRunFormat";

const RUNNING_DURATION_TICK_MS = 15_000;
const RUNNING_HEALTH_REFRESH_MS = 60_000;
const VERSION_AGE_TICK_MS = 60_000;

function formatBytes(bytes: number | null): string {
  if (bytes === null) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function SystemHealthView({
  isOnline,
  apiClient,
  syncMeta,
  storageStatus,
  storageEstimate,
  localCounts,
  serverVersionMeta = null,
  apiOrigin,
  onHealthVersionResult,
  clientVersion,
  clientBuildHash,
  fetchImpl,
}: {
  isOnline: boolean;
  apiClient: SmartRSSApiClient | null;
  syncMeta: SyncCursorMeta;
  storageStatus: StoragePersistenceStatus;
  storageEstimate: StorageEstimateInfo;
  localCounts: { items: number; outbox: number; journal: number; quarantined: number };
  serverVersionMeta?: ServerVersionMeta | null;
  apiOrigin?: string;
  onHealthVersionResult?: (
    result: HealthVersionResult,
    attemptStartedAtMs: number,
  ) => void | Promise<void>;
  clientVersion?: string;
  clientBuildHash?: string;
  fetchImpl?: typeof fetch;
}) {
  const [windowVal, setWindowVal] = useState<MetricsWindow>("24h");
  const [health, setHealth] = useState<SystemHealthResponse | null>(null);
  const [metrics, setMetrics] = useState<SystemMetricsResponse | null>(null);
  const [feedHealth, setFeedHealth] = useState<FeedResponse[]>([]);
  const [deadLetters, setDeadLetters] = useState<DeadLetterListResponse | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const healthRefreshInFlightRef = useRef(false);
  const versionRefreshInFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const onHealthVersionResultRef = useRef(onHealthVersionResult);
  onHealthVersionResultRef.current = onHealthVersionResult;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const hasVersionHandler = Boolean(apiOrigin && onHealthVersionResult);

  const refreshServerVersion = useCallback(async () => {
    const handler = onHealthVersionResultRef.current;
    if (!apiOrigin || !handler || versionRefreshInFlightRef.current) return;
    versionRefreshInFlightRef.current = true;
    const startedAt = Date.now();
    try {
      const res = await fetchServerHealthVersion(apiOrigin, fetchImpl);
      await handler(res.healthVersion, startedAt);
      if (mountedRef.current) {
        setNowMs(Date.now());
      }
    } catch {
      // Best-effort version refresh; never surface errors in System Health banner
    } finally {
      versionRefreshInFlightRef.current = false;
    }
  }, [apiOrigin, fetchImpl]);

  const loadAll = useCallback(async () => {
    if (!apiClient || !isOnline) return;
    setLoading(true);
    try {
      const [h, m, fh, dl] = await Promise.all([
        apiClient.getSystemHealth(),
        apiClient.getSystemMetrics(windowVal),
        apiClient.getFeedsHealth(),
        apiClient.listDeadLetterJobs(25, 0),
      ]);
      setHealth(h);
      setMetrics(m);
      setFeedHealth(fh);
      setDeadLetters(dl);
      setNowMs(Date.now());
    } catch (err) {
      setActionMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [apiClient, isOnline, windowVal]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  // Refresh server version on view mount regardless of isOnline (VR-01)
  useEffect(() => {
    if (!hasVersionHandler) return;
    void refreshServerVersion();
  }, [hasVersionHandler, refreshServerVersion]);

  // Refresh server version when returning to a mounted System Health tab (VR-02)
  useEffect(() => {
    if (!hasVersionHandler) return;
    const onVisibilityChange = () => {
      if (document.visibilityState !== "hidden") {
        void refreshServerVersion();
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [hasVersionHandler, refreshServerVersion]);

  const effectiveServerMeta =
    serverVersionMeta && (!apiOrigin || serverVersionMeta.api_origin === apiOrigin)
      ? serverVersionMeta
      : null;

  // Keep relative "(checked …)" / "(last seen …)" text fresh with zero network traffic (VR-02)
  const hasEffectiveServerMeta = effectiveServerMeta !== null;
  useEffect(() => {
    if (!hasEffectiveServerMeta) return;
    const id = window.setInterval(() => {
      setNowMs(Date.now());
    }, VERSION_AGE_TICK_MS);
    return () => {
      window.clearInterval(id);
    };
  }, [hasEffectiveServerMeta]);

  const hasRunningRun = Boolean(health?.recent_runs.some((r) => r.status === "running"));

  // DW-06: Tick elapsed "so far" display every 15s while a running row is visible
  useEffect(() => {
    if (!hasRunningRun) return;
    const id = window.setInterval(() => {
      setNowMs(Date.now());
    }, RUNNING_DURATION_TICK_MS);
    return () => {
      window.clearInterval(id);
    };
  }, [hasRunningRun]);

  // DW-06: Lightweight visibility-gated health refresh every 60s while a row is running
  useEffect(() => {
    if (!hasRunningRun || !isOnline || !apiClient) return;
    let cancelled = false;
    const id = window.setInterval(() => {
      if (document.visibilityState === "hidden" || healthRefreshInFlightRef.current) {
        return;
      }
      healthRefreshInFlightRef.current = true;
      void refreshServerVersion();
      void apiClient
        .getSystemHealth()
        .then((h) => {
          if (!cancelled) {
            setHealth(h);
            setNowMs(Date.now());
          }
        })
        .catch(() => {
          // Best-effort background refresh; manual Refresh surfaces errors
        })
        .finally(() => {
          healthRefreshInFlightRef.current = false;
        });
    }, RUNNING_HEALTH_REFRESH_MS);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [hasRunningRun, isOnline, apiClient, refreshServerVersion]);

  const handleRefresh = useCallback(() => {
    if (isOnline) {
      void loadAll();
    }
    void refreshServerVersion();
  }, [isOnline, loadAll, refreshServerVersion]);

  const handleRetryJob = async (jobId: number) => {
    if (!apiClient || !isOnline) return;
    setActionMsg(null);
    try {
      await apiClient.retryDeadLetterJob(jobId);
      setActionMsg(`Re-queued dead-letter job #${jobId}.`);
      await loadAll();
    } catch (err) {
      if (err instanceof ApiHttpError && err.status === 409) {
        setActionMsg(`Job #${jobId} already has an active queued/running job.`);
      } else {
        setActionMsg(err instanceof Error ? err.message : String(err));
      }
    }
  };

  const handleDismissJob = async (jobId: number) => {
    if (!apiClient || !isOnline) return;
    setActionMsg(null);
    try {
      await apiClient.dismissDeadLetterJob(jobId);
      setActionMsg(`Dismissed dead-letter job #${jobId}.`);
      await loadAll();
    } catch (err) {
      setActionMsg(err instanceof Error ? err.message : String(err));
    }
  };

  const handlePollNow = async (feedId: string) => {
    if (!apiClient || !isOnline) return;
    setActionMsg(null);
    try {
      const res = await apiClient.triggerFeedPoll(feedId);
      setActionMsg(
        res.queued
          ? `Poll job #${res.job_id} queued.`
          : "Poll already queued or running for this feed.",
      );
      await loadAll();
    } catch (err) {
      setActionMsg(err instanceof Error ? err.message : String(err));
    }
  };

  const maxStageP95 = Math.max(1, ...(metrics?.stages.map((s) => s.p95_duration_ms) ?? [1]));

  const effectiveClientVersion = clientVersion ?? getClientVersion();
  const effectiveClientBuildHash = clientBuildHash ?? getClientBuildHash();
  const versionCompat = compareClientServerVersion(
    effectiveClientVersion,
    effectiveServerMeta?.version,
  );
  const observedMs = effectiveServerMeta ? Date.parse(effectiveServerMeta.observed_at) : Number.NaN;
  const isStaleCheck =
    effectiveServerMeta !== null &&
    effectiveServerMeta.last_attempt_ok &&
    !Number.isNaN(observedMs) &&
    nowMs - observedMs >= STALE_VERSION_AGE_MS;

  const serverText = !effectiveServerMeta
    ? "Server —"
    : !effectiveServerMeta.last_attempt_ok
      ? `Server v${effectiveServerMeta.version} (last seen ${formatVersionObservedAt(effectiveServerMeta.observed_at, nowMs)})`
      : isStaleCheck
        ? `Server v${effectiveServerMeta.version} (checked ${formatVersionObservedAt(effectiveServerMeta.observed_at, nowMs)})`
        : `Server v${effectiveServerMeta.version}`;

  const canRefresh = isOnline || hasVersionHandler;

  return (
    <div data-testid="system-health-view" className="flex-1 overflow-y-auto p-5">
      <div className="mx-auto max-w-6xl space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h1 className="text-lg font-bold">System Health &amp; Pipeline Performance Metrics</h1>
            <p className="text-xs text-slate-500">
              Monitor PostgreSQL health, job queue depth, stage latency distributions, per-feed
              processing cost, feed health, and dead-letter jobs.
            </p>
            <div
              data-testid="system-health-versions"
              className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 font-mono text-[11px] text-slate-500 dark:text-slate-400"
            >
              <span data-testid="client-version">
                Client v{effectiveClientVersion} ({effectiveClientBuildHash})
              </span>
              <span aria-hidden="true">·</span>
              <span
                data-testid="server-version"
                title={
                  effectiveServerMeta
                    ? `${effectiveServerMeta.last_attempt_ok ? "Checked" : "Last seen"} ${new Date(effectiveServerMeta.observed_at).toLocaleString()}`
                    : undefined
                }
              >
                {serverText}
              </span>
              {versionCompat.kind === "minor_mismatch" && (
                <span
                  data-testid="version-mismatch-indicator"
                  title={versionCompat.tooltip}
                  aria-label={versionCompat.tooltip}
                  className="inline-flex items-center rounded bg-amber-100 px-1.5 py-0.5 font-sans text-[11px] font-medium text-amber-800 dark:bg-amber-900/50 dark:text-amber-200"
                >
                  Version mismatch
                </span>
              )}
            </div>
          </div>
          <button
            type="button"
            disabled={!canRefresh || loading}
            onClick={handleRefresh}
            className="rounded border border-slate-300 px-3 py-1.5 text-xs font-medium hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            {loading ? "Refreshing…" : "Refresh"}
          </button>
        </div>

        {!isOnline && (
          <div className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-100">
            Online server metrics are unavailable while detached. Local client storage and outbox
            diagnostics are shown below.
          </div>
        )}

        {actionMsg && (
          <div
            role="status"
            data-testid="health-action-status"
            className="rounded-md border border-sky-200 bg-sky-50 px-3 py-2 text-xs text-sky-900 dark:border-sky-900 dark:bg-sky-950/50 dark:text-sky-200"
          >
            {actionMsg}
          </div>
        )}

        {/* Overview Cards */}
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4 text-xs">
          <div className="rounded-lg border border-slate-200 bg-white p-3.5 dark:border-slate-800 dark:bg-slate-900">
            <div className="text-slate-500">Server DB &amp; Sync</div>
            <div className="mt-1 text-base font-bold">
              {health ? (health.db === "ok" ? "DB OK" : "DB Error") : "Detached"}
            </div>
            <div className="mt-1 font-mono text-[11px] text-slate-500">
              Server seq: {health?.current_seq ?? "—"} / Local: {syncMeta.sync_cursor ?? "—"}
            </div>
            <div className="truncate font-mono text-[11px] text-slate-400">
              Epoch: {(health?.instance_epoch ?? syncMeta.instance_epoch ?? "—").slice(0, 8)}
            </div>
          </div>

          <div className="rounded-lg border border-slate-200 bg-white p-3.5 dark:border-slate-800 dark:bg-slate-900">
            <div className="text-slate-500">Dead-Letter Jobs</div>
            <div className="mt-1 text-base font-bold" data-testid="dead-letter-count">
              {health?.dead_letter_count ?? "—"}
            </div>
            <div className="mt-1 text-[11px] text-slate-500">
              Failed jobs awaiting retry or dismiss
            </div>
          </div>

          <div className="rounded-lg border border-slate-200 bg-white p-3.5 dark:border-slate-800 dark:bg-slate-900">
            <div className="text-slate-500">Local Client Storage</div>
            <div className="mt-1 text-base font-bold capitalize">{storageStatus}</div>
            <div className="mt-1 text-[11px] text-slate-500">
              Used {formatBytes(storageEstimate.usageBytes)} /{" "}
              {formatBytes(storageEstimate.quotaBytes)}
            </div>
          </div>

          <div className="rounded-lg border border-slate-200 bg-white p-3.5 dark:border-slate-800 dark:bg-slate-900">
            <div className="text-slate-500">Local Cache &amp; Outbox</div>
            <div className="mt-1 text-base font-bold">{localCounts.items} cached items</div>
            <div className="mt-1 text-[11px] text-slate-500">
              Outbox: {localCounts.outbox} • Journal: {localCounts.journal} • Quarantined:{" "}
              {localCounts.quarantined}
            </div>
          </div>
        </div>

        {/* 1d/1e/1i LLM Runtime, Embedding Runtime, Audio Transcriber & Readiness Lag Cards */}
        {(health?.llm || health?.embedding || health?.audio || metrics?.readiness_lag) && (
          <div className="grid gap-3 md:grid-cols-2 lg:grid-cols-4 text-xs">
            {health?.llm && (
              <div
                data-testid="llm-health-card"
                className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="text-slate-500">Local LLM Runtime</div>
                  <span
                    data-testid="llm-health-badge"
                    className={`rounded px-2 py-0.5 text-[11px] font-semibold uppercase ${
                      health.llm.status === "ok"
                        ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200"
                        : health.llm.status === "unconfigured"
                          ? "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
                          : health.llm.status === "model_missing"
                            ? "bg-amber-100 text-amber-900 dark:bg-amber-900/50 dark:text-amber-200"
                            : "bg-rose-100 text-rose-900 dark:bg-rose-900/50 dark:text-rose-200"
                    }`}
                  >
                    {health.llm.status}
                  </span>
                </div>
                <div className="mt-1 font-mono text-sm font-semibold">
                  {health.llm.runtime} • {health.llm.model_name}
                </div>
                <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[10px]">
                  {health.llm.chat_model_source && (
                    <span
                      data-testid="health-llm-model-source"
                      className="rounded bg-slate-100 px-1.5 py-0.5 font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-300"
                    >
                      model: {health.llm.chat_model_source}
                    </span>
                  )}
                  {health.llm.effective_num_ctx != null && (
                    <span
                      data-testid="health-llm-ctx-source"
                      className="rounded bg-slate-100 px-1.5 py-0.5 font-mono font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-300"
                    >
                      ctx: {health.llm.effective_num_ctx.toLocaleString()} (
                      {health.llm.num_ctx_source ?? "default"})
                    </span>
                  )}
                  {health.llm.fit_status && (
                    <span
                      data-testid="health-llm-fit-badge"
                      className={`rounded px-1.5 py-0.5 font-semibold ${
                        health.llm.fit_status === "fits"
                          ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200"
                          : health.llm.fit_status === "tight"
                            ? "bg-amber-100 text-amber-900 dark:bg-amber-900/50 dark:text-amber-200"
                            : health.llm.fit_status === "does_not_fit"
                              ? "bg-rose-100 text-rose-900 dark:bg-rose-900/50 dark:text-rose-200"
                              : "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
                      }`}
                    >
                      {health.llm.fit_status.replace(/_/g, " ")} (
                      {health.llm.gpu_budget_source ?? "unconfigured"})
                    </span>
                  )}
                </div>
                <div className="mt-1 text-[11px] text-slate-500">
                  Models listed: {health.llm.available_models_count}
                  {health.llm.gpu_budget_gib != null
                    ? ` • GPU: ${health.llm.gpu_budget_gib} GiB`
                    : ""}
                  {health.llm.estimated_memory_gib != null
                    ? ` (est. ${health.llm.estimated_memory_gib.toFixed(2)} GiB)`
                    : ""}
                  {health.llm.server_n_ctx ? ` • server n_ctx: ${health.llm.server_n_ctx}` : ""}
                </div>
                {health.llm.unavailable_since && (
                  <div
                    data-testid="llm-unavailable-since"
                    className="mt-1.5 font-medium text-rose-700 dark:text-rose-300"
                  >
                    LLM unreachable since {new Date(health.llm.unavailable_since).toLocaleString()}
                  </div>
                )}
                {health.llm.warnings && health.llm.warnings.length > 0 && (
                  <div
                    data-testid="llm-health-warnings"
                    className="mt-1.5 rounded border border-amber-300 bg-amber-50 px-2 py-1 text-[11px] text-amber-900 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200"
                  >
                    {health.llm.warnings.map((w, idx) => (
                      <div key={idx}>{w}</div>
                    ))}
                  </div>
                )}
                {health.llm.error && (
                  <div className="mt-1 text-[11px] text-rose-600 dark:text-rose-400">
                    {health.llm.error}
                  </div>
                )}
              </div>
            )}

            {health?.embedding && (
              <div
                data-testid="embedding-health-card"
                className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="text-slate-500">Embedding Runtime</div>
                  <span
                    data-testid="embedding-health-badge"
                    className={`rounded px-2 py-0.5 text-[11px] font-semibold uppercase ${
                      health.embedding.status === "ok"
                        ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200"
                        : health.embedding.status === "disabled" ||
                            health.embedding.status === "unconfigured"
                          ? "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
                          : health.embedding.status === "model_missing"
                            ? "bg-amber-100 text-amber-900 dark:bg-amber-900/50 dark:text-amber-200"
                            : "bg-rose-100 text-rose-900 dark:bg-rose-900/50 dark:text-rose-200"
                    }`}
                  >
                    {health.embedding.status}
                  </span>
                </div>
                <div className="mt-1 font-mono text-sm font-semibold">
                  {health.embedding.runtime} • {health.embedding.model_name || "—"}
                </div>
                <div className="mt-1 text-[11px] text-slate-500">
                  Dimensions: {health.embedding.dimensions ?? "—"} •{" "}
                  <span data-testid="embedding-pending-count">
                    Semantic pending: {health.embedding.semantic_pending_count}
                  </span>
                </div>
                {health.embedding.unavailable_since && (
                  <div
                    data-testid="embedding-unavailable-since"
                    className="mt-1.5 font-medium text-rose-700 dark:text-rose-300"
                  >
                    Embedding runtime unreachable since{" "}
                    {new Date(health.embedding.unavailable_since).toLocaleString()}
                  </div>
                )}
                {health.embedding.status === "model_missing" && health.embedding.model_name && (
                  <div
                    data-testid="embedding-pull-hint"
                    className="mt-1.5 rounded border border-amber-300 bg-amber-50 px-2 py-1 font-mono text-[11px] text-amber-900 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200"
                  >
                    Run on host: ollama pull {health.embedding.model_name}
                  </div>
                )}
                {health.embedding.error && (
                  <div className="mt-1 text-[11px] text-rose-600 dark:text-rose-400">
                    {health.embedding.error}
                  </div>
                )}
              </div>
            )}

            {health?.audio && (
              <div
                data-testid="audio-health-card"
                className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="text-slate-500">Audio &amp; Transcriber</div>
                  <span
                    data-testid="audio-health-badge"
                    className={`rounded px-2 py-0.5 text-[11px] font-semibold uppercase ${
                      health.audio.status === "ok"
                        ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200"
                        : health.audio.status === "disabled" ||
                            health.audio.status === "unconfigured"
                          ? "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
                          : health.audio.status === "loading"
                            ? "bg-amber-100 text-amber-900 dark:bg-amber-900/50 dark:text-amber-200"
                            : "bg-rose-100 text-rose-900 dark:bg-rose-900/50 dark:text-rose-200"
                    }`}
                  >
                    {health.audio.status}
                  </span>
                </div>
                <div className="mt-1 font-mono text-sm font-semibold">
                  {health.audio.engine} • {health.audio.model || "—"}
                </div>
                <div className="mt-1 text-[11px] text-slate-500">
                  VAD: {health.audio.vad_enabled ? "on" : "off"}
                  {health.audio.vad_available ? "" : " (unavailable)"} • Queue:{" "}
                  {health.audio.backlog.fetch_queued + health.audio.backlog.transcribe_queued}{" "}
                  queued /{" "}
                  {health.audio.backlog.fetch_running + health.audio.backlog.transcribe_running}{" "}
                  active
                </div>
                <div className="mt-2 space-y-1 text-[11px]">
                  <div className="flex justify-between text-slate-600 dark:text-slate-300">
                    <span>
                      Cache: {formatBytes(health.audio.cache.used_bytes)} /{" "}
                      {formatBytes(health.audio.cache.cap_bytes)} ({health.audio.cache.file_count}{" "}
                      files)
                    </span>
                  </div>
                  <progress
                    value={health.audio.cache.used_bytes}
                    max={Math.max(1, health.audio.cache.cap_bytes)}
                    className="h-1.5 w-full"
                  />
                  <div className="text-slate-500">
                    Starred: {formatBytes(health.audio.cache.starred_bytes)} (
                    {health.audio.cache.starred_count}) • Free:{" "}
                    {formatBytes(health.audio.cache.free_bytes)} (floor{" "}
                    {formatBytes(health.audio.cache.floor_bytes)})
                  </div>
                </div>
                {health.audio.unavailable_since && (
                  <div
                    data-testid="audio-unavailable-since"
                    className="mt-1.5 font-medium text-rose-700 dark:text-rose-300"
                  >
                    Transcriber breaker open since{" "}
                    {new Date(health.audio.unavailable_since).toLocaleString()}
                  </div>
                )}
                {health.audio.warnings.length > 0 && (
                  <div
                    data-testid="audio-health-warnings"
                    className="mt-1.5 rounded border border-amber-300 bg-amber-50 px-2 py-1 text-[11px] text-amber-900 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200"
                  >
                    {health.audio.warnings.map((w, idx) => (
                      <div key={idx}>{w}</div>
                    ))}
                  </div>
                )}
                {health.audio.error && (
                  <div className="mt-1 text-[11px] text-rose-600 dark:text-rose-400">
                    {health.audio.error}
                  </div>
                )}
              </div>
            )}

            {metrics?.readiness_lag && (
              <div
                data-testid="readiness-lag-card"
                className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900"
              >
                <div className="text-slate-500">
                  End-to-End Readiness Lag (fetched → first enriched, {metrics.window})
                </div>
                <div className="mt-1 text-base font-bold">
                  p50 {(metrics.readiness_lag.p50_ms / 1000).toFixed(1)}s • p95{" "}
                  {(metrics.readiness_lag.p95_ms / 1000).toFixed(1)}s
                </div>
                <div className="mt-1 text-[11px] text-slate-500">
                  Count: {metrics.readiness_lag.count} • Avg:{" "}
                  {(metrics.readiness_lag.avg_ms / 1000).toFixed(1)}s • Max:{" "}
                  {(metrics.readiness_lag.max_ms / 1000).toFixed(1)}s
                </div>
              </div>
            )}
          </div>
        )}

        {/* Job Queue Matrix */}
        {health && (
          <div className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900">
            <h2 className="text-sm font-semibold">Job Queue Depth</h2>
            <div className="mt-2 overflow-x-auto">
              <table className="w-full text-left">
                <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
                  <tr>
                    <th className="py-1.5 pr-4">Job Type</th>
                    <th className="py-1.5 pr-4">Queued</th>
                    <th className="py-1.5 pr-4">Running</th>
                    <th className="py-1.5 pr-4">Done</th>
                    <th className="py-1.5">Failed</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {Object.entries(health.queue_counts).length === 0 ? (
                    <tr>
                      <td colSpan={5} className="py-2 text-slate-500">
                        No jobs recorded yet.
                      </td>
                    </tr>
                  ) : (
                    Object.entries(health.queue_counts).map(([jt, counts]) => (
                      <tr key={jt}>
                        <td className="py-1.5 pr-4 font-mono">{jt}</td>
                        <td className="py-1.5 pr-4">{counts.queued ?? 0}</td>
                        <td className="py-1.5 pr-4">{counts.running ?? 0}</td>
                        <td className="py-1.5 pr-4">{counts.done ?? 0}</td>
                        <td className="py-1.5">{counts.failed ?? 0}</td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {/* Pipeline Performance Metrics */}
        {metrics && (
          <div className="space-y-4 rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-sm font-semibold">Pipeline Stage Latency &amp; Per-Feed Cost</h2>
              <div className="flex gap-1">
                {(["24h", "7d", "30d"] as MetricsWindow[]).map((w) => (
                  <button
                    key={w}
                    type="button"
                    data-testid={`metrics-window-${w}`}
                    onClick={() => setWindowVal(w)}
                    className={`rounded px-2.5 py-1 font-medium ${
                      windowVal === w
                        ? "bg-sky-600 text-white"
                        : "border border-slate-300 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
                    }`}
                  >
                    {w}
                  </button>
                ))}
              </div>
            </div>

            <div className="overflow-x-auto">
              <table data-testid="stage-metrics-table" className="w-full text-left">
                <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
                  <tr>
                    <th className="py-1.5 pr-3">Stage</th>
                    <th className="py-1.5 pr-3">Total</th>
                    <th className="py-1.5 pr-3">OK (304) / Fail</th>
                    <th className="py-1.5 pr-3">Fail %</th>
                    <th className="py-1.5 pr-3">Avg (ms)</th>
                    <th className="py-1.5 pr-3">p50 (ms)</th>
                    <th className="py-1.5 pr-3">p95 (ms)</th>
                    <th className="py-1.5 pr-3">Max (ms)</th>
                    <th className="py-1.5">Queue Wait (ms)</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {metrics.stages.length === 0 ? (
                    <tr>
                      <td colSpan={9} className="py-2 text-slate-500">
                        No stage metrics in this window.
                      </td>
                    </tr>
                  ) : (
                    metrics.stages.map((s) => (
                      <tr key={s.job_type}>
                        <td className="py-1.5 pr-3 font-mono font-medium">{s.job_type}</td>
                        <td className="py-1.5 pr-3">{s.total_count}</td>
                        <td className="py-1.5 pr-3">
                          {s.ok_count}
                          {(s.not_modified_count ?? 0) > 0
                            ? ` (${s.not_modified_count} 304)`
                            : ""}{" "}
                          / {s.failed_count}
                        </td>
                        <td className="py-1.5 pr-3">{(s.failure_rate * 100).toFixed(1)}%</td>
                        <td className="py-1.5 pr-3">{s.avg_duration_ms.toFixed(1)}</td>
                        <td className="py-1.5 pr-3">{s.p50_duration_ms.toFixed(1)}</td>
                        <td className="py-1.5 pr-3">
                          <div className="flex items-center gap-2">
                            <span>{s.p95_duration_ms.toFixed(1)}</span>
                            <progress
                              value={s.p95_duration_ms}
                              max={maxStageP95}
                              className="h-1.5 w-16"
                            />
                          </div>
                        </td>
                        <td className="py-1.5 pr-3">{s.max_duration_ms}</td>
                        <td className="py-1.5">{s.avg_queue_wait_ms.toFixed(1)}</td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>

            {metrics.llm_breakdown && metrics.llm_breakdown.length > 0 && (
              <div>
                <h3 className="mb-1.5 font-semibold">LLM Throughput Breakdown (Model / Prompts)</h3>
                <div className="overflow-x-auto">
                  <table data-testid="llm-breakdown-table" className="w-full text-left">
                    <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
                      <tr>
                        <th className="py-1.5 pr-3">Model</th>
                        <th className="py-1.5 pr-3">Sys / User Prompt</th>
                        <th className="py-1.5 pr-3">Calls (OK/Fail)</th>
                        <th className="py-1.5 pr-3">Truncated</th>
                        <th className="py-1.5 pr-3">Prompt / Gen (ms)</th>
                        <th className="py-1.5 pr-3">tok/s</th>
                        <th className="py-1.5 pr-3">Tokens (in/out)</th>
                        <th className="py-1.5">Parse Retry %</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                      {metrics.llm_breakdown.map((row, idx) => (
                        <tr key={`${row.model_name}-${idx}`}>
                          <td className="py-1.5 pr-3 font-mono font-medium">{row.model_name}</td>
                          <td className="py-1.5 pr-3 font-mono text-[11px] text-slate-500">
                            {row.prompt_config_id ? row.prompt_config_id.slice(0, 8) : "—"} /{" "}
                            {row.user_prompt_config_id
                              ? row.user_prompt_config_id.slice(0, 8)
                              : "—"}
                          </td>
                          <td className="py-1.5 pr-3">
                            {row.calls} ({row.ok_calls}/{row.failed_calls})
                          </td>
                          <td className="py-1.5 pr-3">{row.truncated_calls}</td>
                          <td className="py-1.5 pr-3">
                            {row.avg_prompt_ms.toFixed(0)} / {row.avg_gen_ms.toFixed(0)}
                          </td>
                          <td className="py-1.5 pr-3">
                            {row.avg_tokens_per_sec !== null
                              ? row.avg_tokens_per_sec.toFixed(1)
                              : "—"}
                          </td>
                          <td className="py-1.5 pr-3">
                            {row.total_prompt_tokens} / {row.total_completion_tokens}
                          </td>
                          <td className="py-1.5">{(row.parse_retry_rate * 100).toFixed(1)}%</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            <div>
              <h3 className="mb-1.5 font-semibold">Per-Feed Processing Cost Rollup</h3>
              <div className="overflow-x-auto">
                <table data-testid="feed-cost-table" className="w-full text-left">
                  <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
                    <tr>
                      <th className="py-1.5 pr-3">Feed</th>
                      <th className="py-1.5 pr-3">Jobs</th>
                      <th className="py-1.5 pr-3">Failed</th>
                      <th className="py-1.5 pr-3">Total (ms)</th>
                      <th className="py-1.5 pr-3">Avg (ms)</th>
                      <th className="py-1.5 pr-3">GPU sec/day</th>
                      <th className="py-1.5">LLM / Audio GPU (s)</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                    {metrics.per_feed.length === 0 ? (
                      <tr>
                        <td colSpan={7} className="py-2 text-slate-500">
                          No per-feed metrics recorded in this window.
                        </td>
                      </tr>
                    ) : (
                      metrics.per_feed.map((f) => (
                        <tr key={f.feed_id}>
                          <td className="py-1.5 pr-3 font-medium">{f.feed_title ?? f.feed_id}</td>
                          <td className="py-1.5 pr-3">{f.total_jobs}</td>
                          <td className="py-1.5 pr-3">{f.failed_jobs}</td>
                          <td className="py-1.5 pr-3">{f.total_duration_ms}</td>
                          <td className="py-1.5 pr-3">{f.avg_duration_ms.toFixed(1)}</td>
                          <td className="py-1.5 pr-3">
                            {f.daily_gpu_seconds !== undefined
                              ? f.daily_gpu_seconds.toFixed(2)
                              : "0.00"}
                          </td>
                          <td className="py-1.5 font-mono text-[11px] text-slate-600 dark:text-slate-300">
                            {(f.llm_gpu_seconds ?? 0).toFixed(1)} /{" "}
                            {(f.audio_gpu_seconds ?? 0).toFixed(1)}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        )}

        {/* Recent Pipeline Runs */}
        {health && (
          <div className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900">
            <h2 className="text-sm font-semibold">Recent Pipeline Runs</h2>
            <div className="mt-2 overflow-x-auto">
              <table data-testid="pipeline-runs-table" className="w-full text-left">
                <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
                  <tr>
                    <th className="py-1.5 pr-3">Trigger</th>
                    <th className="py-1.5 pr-3">Stages</th>
                    <th className="py-1.5 pr-3">Status</th>
                    <th className="py-1.5 pr-3">Started</th>
                    <th className="py-1.5 pr-3">Duration</th>
                    <th className="py-1.5 pr-3">Feeds (304)</th>
                    <th className="py-1.5 pr-3">Ingested / Extracted / Clustered / Enriched</th>
                    <th className="py-1.5">Failed</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {health.recent_runs.length === 0 ? (
                    <tr>
                      <td colSpan={8} className="py-2 text-slate-500">
                        No pipeline runs recorded yet.
                      </td>
                    </tr>
                  ) : (
                    health.recent_runs.map((run) => {
                      const duration = formatPipelineRunDuration(run, nowMs);
                      return (
                        <tr key={run.id}>
                          <td className="py-1.5 pr-3 font-mono" title={run.trigger}>
                            {formatPipelineRunTrigger(run.trigger)}
                          </td>
                          <td className="py-1.5 pr-3 font-mono">
                            {run.stages.length > 0 ? run.stages.join(", ") : "—"}
                          </td>
                          <td className="py-1.5 pr-3" title={run.notes ?? undefined}>
                            <div className="capitalize">{run.status}</div>
                            {run.notes && (
                              <div className="max-w-xs truncate font-mono text-[11px] text-slate-500">
                                {run.notes}
                              </div>
                            )}
                          </td>
                          <td className="py-1.5 pr-3">
                            {new Date(run.started_at).toLocaleString()}
                          </td>
                          <td className="py-1.5 pr-3" title={duration.title}>
                            {duration.text}
                          </td>
                          <td className="py-1.5 pr-3">
                            {run.feeds_polled ?? 0}
                            {(run.feeds_not_modified ?? 0) > 0
                              ? ` (${run.feeds_not_modified})`
                              : ""}
                          </td>
                          <td className="py-1.5 pr-3">
                            {run.items_polled} / {run.items_extracted} / {run.items_clustered} /{" "}
                            {run.items_enriched}
                          </td>
                          <td className="py-1.5">{run.jobs_failed}</td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {/* Feed Health */}
        {isOnline && (
          <div className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900">
            <h2 className="text-sm font-semibold">Feed Health (Severity Sorted)</h2>
            <div className="mt-2 overflow-x-auto">
              <table data-testid="feed-health-table" className="w-full text-left">
                <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
                  <tr>
                    <th className="py-1.5 pr-3">Feed</th>
                    <th className="py-1.5 pr-3">User Intent</th>
                    <th className="py-1.5 pr-3">Server Health</th>
                    <th className="py-1.5 pr-3">Last polled</th>
                    <th className="py-1.5 pr-3">Next poll</th>
                    <th className="py-1.5 pr-3">Errors</th>
                    <th className="py-1.5 pr-3">Last Error</th>
                    <th className="py-1.5 text-right">Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {feedHealth.map((f) => {
                    const deferredNote = describeDeferredPoll(
                      f.last_fetched_at,
                      f.next_fetch_at,
                      f.poll_interval_minutes,
                    );
                    return (
                      <tr key={f.id}>
                        <td className="py-1.5 pr-3 font-medium">{f.title}</td>
                        <td className="py-1.5 pr-3 capitalize">{f.status}</td>
                        <td className="py-1.5 pr-3 capitalize">{f.health_state}</td>
                        <td
                          className="py-1.5 pr-3 text-slate-600 dark:text-slate-300"
                          title={
                            f.last_fetched_at
                              ? new Date(f.last_fetched_at).toLocaleString()
                              : undefined
                          }
                        >
                          {formatRelativePollTime(f.last_fetched_at)}
                        </td>
                        <td
                          className="py-1.5 pr-3 text-slate-600 dark:text-slate-300"
                          title={
                            deferredNote ??
                            (f.next_fetch_at
                              ? new Date(f.next_fetch_at).toLocaleString()
                              : undefined)
                          }
                        >
                          <span>{formatRelativePollTime(f.next_fetch_at)}</span>
                          {deferredNote && (
                            <span
                              data-testid={`feed-health-deferred-badge-${f.id}`}
                              title={deferredNote}
                              className="ml-1.5 inline-block rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-900 dark:bg-amber-900/50 dark:text-amber-200"
                            >
                              Deferred
                            </span>
                          )}
                        </td>
                        <td className="py-1.5 pr-3">{f.consecutive_errors}</td>
                        <td className="max-w-xs truncate py-1.5 pr-3 text-rose-600 dark:text-rose-400">
                          {f.last_error ?? "—"}
                        </td>
                        <td className="py-1.5 text-right">
                          <button
                            type="button"
                            onClick={() => void handlePollNow(f.id)}
                            className="rounded border border-slate-300 px-2 py-0.5 font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
                          >
                            Poll Now
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {/* Dead-Letter Queue */}
        {deadLetters && (
          <div className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900">
            <h2 className="text-sm font-semibold">Dead-Letter Queue ({deadLetters.total})</h2>
            <div className="mt-2 overflow-x-auto">
              <table data-testid="dead-letter-table" className="w-full text-left">
                <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
                  <tr>
                    <th className="py-1.5 pr-3">ID</th>
                    <th className="py-1.5 pr-3">Type</th>
                    <th className="py-1.5 pr-3">Attempts</th>
                    <th className="py-1.5 pr-3">Last Error</th>
                    <th className="py-1.5 text-right">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {deadLetters.jobs.length === 0 ? (
                    <tr>
                      <td colSpan={5} className="py-2 text-slate-500">
                        No dead-letter jobs.
                      </td>
                    </tr>
                  ) : (
                    deadLetters.jobs.map((job) => (
                      <tr key={job.id}>
                        <td className="py-1.5 pr-3 font-mono">#{job.id}</td>
                        <td className="py-1.5 pr-3 font-mono">{job.job_type}</td>
                        <td className="py-1.5 pr-3">
                          {job.attempts} / {job.max_attempts}
                        </td>
                        <td className="max-w-sm truncate py-1.5 pr-3 text-rose-600 dark:text-rose-400">
                          {job.last_error ?? "—"}
                        </td>
                        <td className="space-x-2 py-1.5 text-right">
                          <button
                            type="button"
                            data-testid={`dl-retry-${job.id}`}
                            onClick={() => void handleRetryJob(job.id)}
                            className="rounded bg-sky-600 px-2 py-0.5 font-medium text-white hover:bg-sky-700"
                          >
                            Retry
                          </button>
                          <button
                            type="button"
                            data-testid={`dl-dismiss-${job.id}`}
                            onClick={() => void handleDismissJob(job.id)}
                            className="rounded border border-rose-300 px-2 py-0.5 font-medium text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:text-rose-300"
                          >
                            Dismiss
                          </button>
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
