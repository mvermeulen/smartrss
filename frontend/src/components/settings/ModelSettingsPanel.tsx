import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import type {
  DiscoveredModelDTO,
  FeedResponse,
  FitStatus,
  GpuBudgetSource,
  LLMConfigResponse,
  LLMModelsResponse,
  ReEnrichEstimateResponse,
} from "../../types/api";
import type { SyncAppSettingsDTO } from "../../types/sync";

const CTX_PRESETS = [
  { label: "4K", value: 4096 },
  { label: "8K", value: 8192 },
  { label: "16K", value: 16384 },
  { label: "32K", value: 32768 },
  { label: "64K", value: 65536 },
] as const;

interface PendingConfirmState {
  action: "set" | "revert";
  fitStatus: FitStatus;
  gpuBudgetSource: GpuBudgetSource;
  estimatedMemoryGib: number | null;
  gpuBudgetGib: number | null;
  marginGib: number | null;
  message: string;
}

function formatFitLabel(fitStatus: FitStatus, source: GpuBudgetSource): string {
  const statusText = fitStatus.replace(/_/g, " ");
  return `${statusText} (${source})`;
}

function fitBadgeClasses(fitStatus: FitStatus): string {
  if (fitStatus === "fits") {
    return "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200";
  }
  if (fitStatus === "tight") {
    return "bg-amber-100 text-amber-900 dark:bg-amber-900/50 dark:text-amber-200";
  }
  if (fitStatus === "does_not_fit") {
    return "bg-rose-100 text-rose-900 dark:bg-rose-900/50 dark:text-rose-200";
  }
  return "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300";
}

function statusBadgeClasses(status: DiscoveredModelDTO["status"]): string {
  if (status === "vetted") {
    return "bg-sky-100 text-sky-900 dark:bg-sky-900/50 dark:text-sky-200";
  }
  if (status === "experimental") {
    return "bg-indigo-100 text-indigo-900 dark:bg-indigo-900/50 dark:text-indigo-200";
  }
  if (status === "retired") {
    return "bg-rose-100 text-rose-900 dark:bg-rose-900/50 dark:text-rose-200";
  }
  return "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300";
}

function extractApiErrorDetail(err: unknown): {
  code?: string;
  message: string;
  fit_status?: FitStatus;
  gpu_budget_source?: GpuBudgetSource;
  estimated_memory_gib?: number | null;
  gpu_budget_gib?: number | null;
  margin_gib?: number | null;
} {
  if (err instanceof ApiHttpError && err.detail && typeof err.detail === "object") {
    const d = err.detail as Record<string, unknown>;
    return {
      code: typeof d.code === "string" ? d.code : undefined,
      message: typeof d.message === "string" ? d.message : err.message,
      fit_status: typeof d.fit_status === "string" ? (d.fit_status as FitStatus) : undefined,
      gpu_budget_source:
        typeof d.gpu_budget_source === "string"
          ? (d.gpu_budget_source as GpuBudgetSource)
          : undefined,
      estimated_memory_gib:
        typeof d.estimated_memory_gib === "number" ? d.estimated_memory_gib : null,
      gpu_budget_gib: typeof d.gpu_budget_gib === "number" ? d.gpu_budget_gib : null,
      margin_gib: typeof d.margin_gib === "number" ? d.margin_gib : null,
    };
  }
  return { message: err instanceof Error ? err.message : String(err) };
}

function formatDurationMinutes(seconds: number): string {
  if (seconds < 60) return `${Math.max(1, Math.round(seconds))} sec`;
  const mins = Math.round(seconds / 60);
  return `~${mins} min`;
}

export function ModelSettingsPanel({
  isOnline,
  apiClient,
  appSettings,
  onSettingsUpdated,
}: {
  isOnline: boolean;
  apiClient: SmartRSSApiClient | null;
  appSettings: SyncAppSettingsDTO | null;
  onSettingsUpdated: () => Promise<void>;
}) {
  const [modelsResp, setModelsResp] = useState<LLMModelsResponse | null>(null);
  const [configResp, setConfigResp] = useState<LLMConfigResponse | null>(null);
  const [feeds, setFeeds] = useState<FeedResponse[]>([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const [selectedModel, setSelectedModel] = useState<string>("");
  const [selectedNumCtx, setSelectedNumCtx] = useState<number>(8192);
  const [changeNotes, setChangeNotes] = useState<string>("");
  const [expandedBreakdown, setExpandedBreakdown] = useState<string | null>(null);

  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirmState | null>(null);
  const [showNotInstalled, setShowNotInstalled] = useState(false);
  const [showAuditDrawer, setShowAuditDrawer] = useState(false);

  // Post-change optional re-enrichment banner (FR-MOD-05; never auto-triggers)
  const [showReEnrichBanner, setShowReEnrichBanner] = useState(false);
  const [reEnrichFeedId, setReEnrichFeedId] = useState<string>("");
  const [reEnrichEstimate, setReEnrichEstimate] = useState<ReEnrichEstimateResponse | null>(null);
  const [reEnrichSubmitting, setReEnrichSubmitting] = useState(false);

  const previewTimerRef = useRef<number | null>(null);

  const loadAll = useCallback(
    async (opts?: { refresh?: boolean; preserveDraft?: boolean }) => {
      if (!apiClient || !isOnline) return;
      setLoading(true);
      setErrorMsg(null);
      try {
        const [modelsData, cfgData] = await Promise.all([
          apiClient.getLLMModels({ include_catalog: true, refresh: opts?.refresh ?? false }),
          apiClient.getLLMConfig(20),
        ]);
        setModelsResp(modelsData);
        setConfigResp(cfgData);
        if (!opts?.preserveDraft) {
          setSelectedModel(cfgData.effective_config.chat_model);
          setSelectedNumCtx(cfgData.effective_config.num_ctx);
        }
        try {
          const feedRows = await apiClient.listFeeds();
          setFeeds(feedRows.filter((f) => f.status === "active"));
        } catch {
          // Feeds list is optional for the re-enrich scope selector
        }
      } catch (err) {
        setErrorMsg(extractApiErrorDetail(err).message);
      } finally {
        setLoading(false);
      }
    },
    [apiClient, isOnline],
  );

  useEffect(() => {
    if (isOnline && apiClient) {
      void loadAll();
    }
  }, [isOnline, apiClient, loadAll]);

  // Debounced live fit preview on Ollama when user edits num_ctx
  const triggerFitPreview = useCallback(
    (nextCtx: number) => {
      if (!apiClient || !isOnline || modelsResp?.runtime !== "ollama") return;
      const ceiling = configResp?.effective_config.max_num_ctx_ceiling ?? 65536;
      if (!Number.isFinite(nextCtx) || nextCtx < 2048 || nextCtx > ceiling) return;
      if (previewTimerRef.current !== null) {
        window.clearTimeout(previewTimerRef.current);
      }
      previewTimerRef.current = window.setTimeout(() => {
        void apiClient
          .getLLMModels({ include_catalog: true, num_ctx: nextCtx })
          .then((res) => setModelsResp(res))
          .catch(() => {
            // Keep last known preview on transient error
          });
      }, 250);
    },
    [apiClient, isOnline, modelsResp?.runtime, configResp?.effective_config.max_num_ctx_ceiling],
  );

  useEffect(() => {
    return () => {
      if (previewTimerRef.current !== null) {
        window.clearTimeout(previewTimerRef.current);
      }
    };
  }, []);

  const refreshReEnrichEstimate = useCallback(
    async (feedIdValue: string) => {
      if (!apiClient || !isOnline) return;
      try {
        const est = await apiClient.getReEnrichEstimate({
          feed_id: feedIdValue || null,
          limit: 200,
          only_stale_model: true,
        });
        setReEnrichEstimate(est);
      } catch {
        setReEnrichEstimate(null);
      }
    },
    [apiClient, isOnline],
  );

  useEffect(() => {
    if (showReEnrichBanner) {
      void refreshReEnrichEstimate(reEnrichFeedId);
    }
  }, [showReEnrichBanner, reEnrichFeedId, refreshReEnrichEstimate]);

  const installedModels = useMemo(
    () => (modelsResp?.models ?? []).filter((m) => m.installed),
    [modelsResp],
  );
  const notInstalledModels = useMemo(
    () => (modelsResp?.models ?? []).filter((m) => !m.installed),
    [modelsResp],
  );

  const selectedModelObj = useMemo(
    () => installedModels.find((m) => m.name === selectedModel) ?? null,
    [installedModels, selectedModel],
  );

  const gpuBudgetSource: GpuBudgetSource =
    modelsResp?.gpu_budget_source ?? configResp?.gpu_budget_source ?? "unconfigured";

  const hardMaxNumCtx = useMemo(() => {
    const envCeiling = configResp?.effective_config.max_num_ctx_ceiling ?? 65536;
    const trained = selectedModelObj?.trained_ctx ?? configResp?.effective_config.trained_ctx;
    const serverCtx = modelsResp?.server_n_ctx ?? configResp?.effective_config.server_n_ctx;
    let bound = envCeiling;
    if (trained && trained >= 2048) bound = Math.min(bound, trained);
    if (modelsResp?.runtime === "llamacpp" && serverCtx && serverCtx >= 2048) {
      bound = Math.min(bound, serverCtx);
    }
    return bound;
  }, [configResp, selectedModelObj, modelsResp]);

  const envMaxFittingCtx =
    gpuBudgetSource === "env" ? (selectedModelObj?.fit.max_fitting_num_ctx ?? null) : null;

  const isPresetDisabled = (presetCtx: number): boolean => {
    if (presetCtx > hardMaxNumCtx) return true;
    if (envMaxFittingCtx !== null && presetCtx > envMaxFittingCtx) return true;
    return false;
  };

  const handleApply = async (confirmFit = false) => {
    if (!apiClient || !isOnline) return;
    setSaving(true);
    setErrorMsg(null);
    setStatusMsg(null);
    try {
      const res = await apiClient.patchLLMConfig({
        chat_model: selectedModel,
        num_ctx: selectedNumCtx,
        confirm_fit: confirmFit,
        notes: changeNotes.trim(),
      });
      setPendingConfirm(null);
      setChangeNotes("");
      setStatusMsg(
        res.changed
          ? `Updated active model to ${res.effective_config.chat_model} @ ${res.effective_config.num_ctx} ctx. New jobs will pick it up without restart.`
          : "Model and context already match the active configuration.",
      );
      await loadAll();
      await onSettingsUpdated();
      if (res.changed) {
        setShowReEnrichBanner(true);
      }
    } catch (err) {
      const detail = extractApiErrorDetail(err);
      if (err instanceof ApiHttpError && err.status === 409) {
        if (detail.code === "confirmation_required") {
          setPendingConfirm({
            action: "set",
            fitStatus: detail.fit_status ?? "unknown",
            gpuBudgetSource: detail.gpu_budget_source ?? gpuBudgetSource,
            estimatedMemoryGib: detail.estimated_memory_gib ?? null,
            gpuBudgetGib: detail.gpu_budget_gib ?? null,
            marginGib: detail.margin_gib ?? null,
            message: detail.message,
          });
          return;
        }
        if (detail.code === "config_changed") {
          setPendingConfirm(null);
          await loadAll();
          setErrorMsg(
            "Settings were updated concurrently by another client or CLI. Refreshed latest state—review and re-apply if needed.",
          );
          return;
        }
      }
      setErrorMsg(detail.message);
    } finally {
      setSaving(false);
    }
  };

  const handleRevert = async (confirmFit = false) => {
    if (!apiClient || !isOnline) return;
    setSaving(true);
    setErrorMsg(null);
    setStatusMsg(null);
    try {
      const res = await apiClient.revertLLMConfig({ confirm_fit: confirmFit });
      setPendingConfirm(null);
      setStatusMsg(
        `Reverted to ${res.effective_config.chat_model} @ ${res.effective_config.num_ctx} ctx.`,
      );
      await loadAll();
      await onSettingsUpdated();
      setShowReEnrichBanner(true);
    } catch (err) {
      const detail = extractApiErrorDetail(err);
      if (err instanceof ApiHttpError && err.status === 409) {
        if (detail.code === "confirmation_required") {
          setPendingConfirm({
            action: "revert",
            fitStatus: detail.fit_status ?? "unknown",
            gpuBudgetSource: detail.gpu_budget_source ?? gpuBudgetSource,
            estimatedMemoryGib: detail.estimated_memory_gib ?? null,
            gpuBudgetGib: detail.gpu_budget_gib ?? null,
            marginGib: detail.margin_gib ?? null,
            message: detail.message,
          });
          return;
        }
        if (detail.code === "config_changed") {
          setPendingConfirm(null);
          await loadAll();
          setErrorMsg("Settings changed concurrently before revert completed. Refreshed state.");
          return;
        }
      }
      setErrorMsg(detail.message);
    } finally {
      setSaving(false);
    }
  };

  const handleReEnrichUnread = async () => {
    if (!apiClient || !isOnline) return;
    setReEnrichSubmitting(true);
    setErrorMsg(null);
    try {
      const res = await apiClient.postReEnrichUnread({
        feed_id: reEnrichFeedId || null,
        limit: 200,
        only_stale_model: true,
      });
      setStatusMsg(
        `Queued ${res.enqueued_count} unread items for background re-enrichment` +
          (res.already_active_count > 0 ? ` (${res.already_active_count} already queued)` : "") +
          ".",
      );
      // MI-04: Refresh remaining eligible items and keep banner open until eligible_count === 0
      try {
        const nextEst = await apiClient.getReEnrichEstimate({
          feed_id: reEnrichFeedId || null,
          limit: 200,
          only_stale_model: true,
        });
        setReEnrichEstimate(nextEst);
        if (nextEst.eligible_count === 0) {
          setShowReEnrichBanner(false);
        }
      } catch {
        setShowReEnrichBanner(false);
      }
    } catch (err) {
      setErrorMsg(extractApiErrorDetail(err).message);
    } finally {
      setReEnrichSubmitting(false);
    }
  };

  // Detached read-only fallback (FR-MOD-03, ADR 0005)
  if (!isOnline || !apiClient) {
    return (
      <div
        data-testid="model-settings-panel"
        className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <h2 className="text-sm font-semibold">Local LLM Model &amp; Context</h2>
        <p className="mt-1 text-slate-500">
          Connect to home LAN to discover installed models and change model/context settings.
        </p>
        <div className="mt-2 grid gap-2 sm:grid-cols-2">
          <div className="rounded border border-slate-200 p-2 dark:border-slate-800">
            <div className="text-[11px] text-slate-500">Last-synced Model Override</div>
            <div className="mt-0.5 font-mono font-medium">
              {appSettings?.llm_chat_model ?? "(using .env default)"}
            </div>
          </div>
          <div className="rounded border border-slate-200 p-2 dark:border-slate-800">
            <div className="text-[11px] text-slate-500">Last-synced Context Override</div>
            <div className="mt-0.5 font-mono font-medium">
              {appSettings?.llm_num_ctx != null
                ? `${appSettings.llm_num_ctx} tokens`
                : "(using .env default)"}
            </div>
          </div>
        </div>
      </div>
    );
  }

  const effCfg = configResp?.effective_config ?? modelsResp?.effective_config ?? null;
  const budgets = configResp?.prompt_budgets ?? null;
  const preset = modelsResp?.recommended_preset ?? null;
  const activeInstalledModel = installedModels.find((m) => m.is_active) ?? null;

  return (
    <div
      data-testid="model-settings-panel"
      className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold">Local LLM Model &amp; Context (Online-Only)</h2>
          <p className="text-[11px] text-slate-500">
            Switch between locally installed chat models and adjust context length without
            restarting. Model installation stays host-side (<code>ollama pull</code>).
          </p>
        </div>
        <div className="flex items-center gap-2">
          {configResp?.can_revert && configResp.revert_target && (
            <button
              type="button"
              data-testid="llm-config-revert-btn"
              disabled={saving || loading}
              onClick={() => void handleRevert(false)}
              className="rounded border border-amber-400 px-2.5 py-1 font-medium text-amber-900 hover:bg-amber-50 disabled:opacity-40 dark:border-amber-700 dark:text-amber-200 dark:hover:bg-amber-950/40"
            >
              Revert to {configResp.revert_target.effective_chat_model} @{" "}
              {configResp.revert_target.effective_num_ctx}
            </button>
          )}
          <button
            type="button"
            data-testid="llm-models-refresh-btn"
            disabled={loading}
            onClick={() => void loadAll({ refresh: true, preserveDraft: true })}
            className="rounded border border-slate-300 px-2.5 py-1 font-medium hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            {loading ? "Refreshing…" : "Refresh Models"}
          </button>
        </div>
      </div>

      {statusMsg && (
        <div
          role="status"
          data-testid="llm-config-status"
          className="mt-3 rounded border border-emerald-200 bg-emerald-50 px-3 py-2 text-emerald-900 dark:border-emerald-900 dark:bg-emerald-950/50 dark:text-emerald-200"
        >
          {statusMsg}
        </div>
      )}

      {errorMsg && (
        <div
          role="alert"
          data-testid="llm-config-error"
          className="mt-3 rounded border border-rose-200 bg-rose-50 px-3 py-2 text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200"
        >
          {errorMsg}
        </div>
      )}

      {modelsResp && modelsResp.runtime_status !== "ok" && (
        <div
          data-testid="llm-runtime-offline-banner"
          className="mt-3 rounded border border-amber-300 bg-amber-50 px-3 py-2 text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-100"
        >
          Runtime is currently <strong>{modelsResp.runtime_status}</strong>
          {modelsResp.runtime_error ? `: ${modelsResp.runtime_error}` : ""}. Model switching
          requires a live runtime probe.
        </div>
      )}

      {/* Effective Summary Card */}
      {effCfg && (
        <div className="mt-3 grid gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
          <div className="rounded border border-slate-200 p-2.5 dark:border-slate-800">
            <div className="text-[11px] text-slate-500">Active Model</div>
            <div className="mt-0.5 break-all font-mono font-semibold">{effCfg.chat_model}</div>
            <span
              data-testid="llm-provenance-chat_model"
              className="mt-1 inline-block rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-300"
            >
              source: {effCfg.chat_model_source}
            </span>
          </div>

          <div className="rounded border border-slate-200 p-2.5 dark:border-slate-800">
            <div className="text-[11px] text-slate-500">Active Context Length</div>
            <div className="mt-0.5 font-mono font-semibold">
              {effCfg.num_ctx.toLocaleString()} tokens
            </div>
            <span
              data-testid="llm-provenance-num_ctx"
              className="mt-1 inline-block rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-300"
            >
              source: {effCfg.num_ctx_source} (ceiling {effCfg.max_num_ctx_ceiling.toLocaleString()}
              )
            </span>
          </div>

          <div className="rounded border border-slate-200 p-2.5 dark:border-slate-800">
            <div className="text-[11px] text-slate-500">GPU Memory Budget</div>
            <div className="mt-0.5 font-mono font-semibold">
              {modelsResp?.gpu_budget_gib != null
                ? `${modelsResp.gpu_budget_gib} GiB (${gpuBudgetSource})`
                : `Unconfigured (${gpuBudgetSource})`}
            </div>
            <div className="mt-1 text-[10px] text-slate-500">
              {gpuBudgetSource === "unconfigured"
                ? "Set LLM_GPU_BUDGET_GIB in .env to enable fit checks."
                : `KV: ${modelsResp?.kv_cache_type ?? "q8_0"} • Co-resident: embed ${modelsResp?.embed_gib ?? 0}G + audio ${modelsResp?.transcriber_gib ?? 0}G`}
            </div>
          </div>

          {budgets && (
            <div className="rounded border border-slate-200 p-2.5 dark:border-slate-800">
              <div className="text-[11px] text-slate-500">Scaled Prompt Budgets</div>
              <div className="mt-0.5 font-mono text-[11px]">
                Article {budgets.max_article_content_tokens.toLocaleString()} • Research{" "}
                {budgets.max_research_tokens.toLocaleString()}
              </div>
              <div className="mt-0.5 font-mono text-[11px] text-slate-500">
                Calib {budgets.calibration_budget_tokens.toLocaleString()} • Digest batch{" "}
                {budgets.digest_batch_size}/{budgets.digest_transcript_batch_size}
              </div>
            </div>
          )}
        </div>
      )}

      {effCfg && effCfg.warnings.length > 0 && (
        <div
          data-testid="llm-config-warnings"
          className="mt-2.5 rounded border border-amber-300 bg-amber-50 px-3 py-2 text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-100"
        >
          {effCfg.warnings.map((w, i) => (
            <div key={i}>{w}</div>
          ))}
        </div>
      )}

      {/* Tier Preset Suggestion Strip */}
      {preset && (
        <div
          data-testid="llm-tier-preset-strip"
          className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded border border-sky-200 bg-sky-50 px-3 py-2 dark:border-sky-900 dark:bg-sky-950/40"
        >
          <div className="space-y-0.5">
            <div className="flex flex-wrap items-center gap-1.5 font-medium text-sky-950 dark:text-sky-100">
              <span>Recommended for {preset.label}:</span>
              <code className="font-mono">{preset.recommended_model}</code>
              <span>@ {preset.recommended_num_ctx.toLocaleString()} ctx</span>
              {preset.provisional && (
                <span
                  data-testid="llm-preset-provisional-badge"
                  className="rounded bg-amber-200 px-1.5 py-0.5 text-[10px] font-semibold text-amber-950 dark:bg-amber-900/70 dark:text-amber-100"
                >
                  Provisional (APU-calibrated)
                </span>
              )}
            </div>
            {preset.notes && (
              <div className="text-[11px] text-sky-900/80 dark:text-sky-200/80">{preset.notes}</div>
            )}
          </div>
          {modelsResp?.recommended_preset_installed ? (
            <button
              type="button"
              data-testid="llm-select-preset-btn"
              onClick={() => {
                const match = installedModels.find(
                  (m) =>
                    m.name === preset.recommended_model ||
                    m.catalog_name === preset.recommended_model,
                );
                if (match) {
                  setSelectedModel(match.name);
                  setSelectedNumCtx(preset.recommended_num_ctx);
                  triggerFitPreview(preset.recommended_num_ctx);
                }
              }}
              className="rounded bg-sky-600 px-2.5 py-1 font-medium text-white hover:bg-sky-700"
            >
              Select preset
            </button>
          ) : (
            <code className="rounded bg-white px-2 py-1 font-mono text-[11px] text-slate-800 dark:bg-slate-900 dark:text-slate-200">
              ollama pull {preset.recommended_model}
            </code>
          )}
        </div>
      )}

      {/* Active -ctx*k alias reload hint (MC-05) */}
      {activeInstalledModel?.is_variant_alias && (
        <div
          data-testid="llm-alias-reload-hint"
          className="mt-2.5 rounded border border-slate-200 bg-slate-50 px-3 py-1.5 text-[11px] text-slate-700 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-300"
        >
          Active tag <code className="font-mono">{activeInstalledModel.name}</code> is a{" "}
          <code>-ctx*k</code> Modelfile variant of{" "}
          <code className="font-mono">{activeInstalledModel.catalog_name}</code>. Switching between
          the alias and its base tag triggers a one-time Ollama model reload.
        </div>
      )}

      {/* llama.cpp prompt-budget-only banner (MC-09) */}
      {modelsResp?.runtime === "llamacpp" && (
        <div
          data-testid="llm-llamacpp-ctx-note"
          className="mt-2.5 rounded border border-sky-200 bg-sky-50 px-3 py-2 text-sky-950 dark:border-sky-900 dark:bg-sky-950/40 dark:text-sky-100"
        >
          llama.cpp allocates VRAM at server startup (-c {modelsResp.server_n_ctx ?? "unknown"}).
          Changing Context Length here adjusts prompt budgets only (capped at{" "}
          {modelsResp.server_n_ctx ?? "unknown"}) and does not change server GPU memory.
        </div>
      )}

      {/* Installed Chat Models Selector */}
      <div className="mt-3 overflow-x-auto">
        <table data-testid="llm-models-table" className="w-full text-left">
          <thead className="border-b border-slate-200 text-[11px] text-slate-500 dark:border-slate-800">
            <tr>
              <th className="py-1.5 pr-2">Select</th>
              <th className="py-1.5 pr-3">Model</th>
              <th className="py-1.5 pr-3">Status</th>
              <th className="py-1.5 pr-3">Weights</th>
              <th className="py-1.5 pr-3">KV/1K</th>
              <th className="py-1.5 pr-3">Est. Memory</th>
              <th className="py-1.5 pr-3">Fit</th>
              <th className="py-1.5">Max Ctx</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
            {installedModels.length === 0 ? (
              <tr>
                <td colSpan={8} className="py-3 text-center text-slate-500">
                  No installed chat models discovered.
                </td>
              </tr>
            ) : (
              installedModels.map((m) => {
                // Hard-disable does_not_fit ONLY when gpu_budget_source === "env" (1k-Q4 / MC-03-F1)
                const rowDisabled =
                  m.fit.fit_status === "does_not_fit" && gpuBudgetSource === "env";
                const isSelected = selectedModel === m.name;
                return (
                  <tr
                    key={m.name}
                    data-testid={`llm-model-row-${m.name}`}
                    className={`${isSelected ? "bg-sky-50/70 dark:bg-sky-950/30" : ""} ${
                      rowDisabled ? "opacity-50" : ""
                    }`}
                  >
                    <td className="py-2 pr-2 align-top">
                      <input
                        type="radio"
                        name="llm-chat-model"
                        aria-label={`Select ${m.name}`}
                        data-testid={`llm-model-radio-${m.name}`}
                        disabled={rowDisabled}
                        checked={isSelected}
                        onChange={() => setSelectedModel(m.name)}
                      />
                    </td>
                    <td className="py-2 pr-3 align-top">
                      <div className="flex flex-wrap items-center gap-1.5 font-mono font-medium">
                        <span>{m.name}</span>
                        {m.is_active && (
                          <span className="rounded bg-emerald-100 px-1 py-0.5 font-sans text-[10px] font-semibold text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200">
                            Active
                          </span>
                        )}
                      </div>
                      {m.notes && (
                        <div className="mt-0.5 text-[11px] text-slate-500">{m.notes}</div>
                      )}
                      {(m.eval_report || m.public_links.length > 0) && (
                        <div className="mt-1 flex flex-wrap items-center gap-2 text-[10px] text-slate-500">
                          {m.eval_report && <span>Eval: {m.eval_report.split("#")[0]}</span>}
                          {m.public_links.map((lk, idx) => (
                            <a
                              key={idx}
                              href={lk.url}
                              target="_blank"
                              rel="noopener noreferrer"
                              title={lk.note}
                              className="inline-flex items-center gap-1 text-sky-700 underline dark:text-sky-400"
                            >
                              <span>{lk.source}</span>
                              <span className="rounded bg-slate-200 px-1 text-[9px] text-slate-700 no-underline dark:bg-slate-800 dark:text-slate-300">
                                Informational
                              </span>
                            </a>
                          ))}
                        </div>
                      )}
                      {expandedBreakdown === m.name && m.fit.breakdown && (
                        <div className="mt-1 rounded bg-slate-100 p-1.5 font-mono text-[10px] text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                          weights {m.fit.breakdown.weights_gib}G + KV {m.fit.breakdown.kv_gib}G (
                          {m.fit.breakdown.kv_ctx_used} ctx) + compute{" "}
                          {m.fit.breakdown.compute_overhead_gib}G + embed{" "}
                          {m.fit.breakdown.embed_gib}G + audio {m.fit.breakdown.transcriber_gib}G +
                          headroom {m.fit.breakdown.headroom_gib}G
                        </div>
                      )}
                    </td>
                    <td className="py-2 pr-3 align-top">
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${statusBadgeClasses(m.status)}`}
                      >
                        {m.status}
                      </span>
                    </td>
                    <td className="py-2 pr-3 align-top font-mono">
                      {m.size_gib != null ? `${m.size_gib.toFixed(2)}G` : "—"}
                    </td>
                    <td className="py-2 pr-3 align-top font-mono">
                      {m.kv_mib_per_1k.toFixed(1)}M{m.kv_estimated ? "~" : ""}
                    </td>
                    <td className="py-2 pr-3 align-top font-mono">
                      {m.fit.estimated_memory_gib != null ? (
                        <button
                          type="button"
                          onClick={() =>
                            setExpandedBreakdown(expandedBreakdown === m.name ? null : m.name)
                          }
                          className="underline decoration-dotted"
                        >
                          {m.fit.estimated_memory_gib.toFixed(2)}G
                        </button>
                      ) : (
                        "Unknown"
                      )}
                    </td>
                    <td className="py-2 pr-3 align-top">
                      <span
                        data-testid={`llm-fit-badge-${m.name}`}
                        className={`inline-block rounded px-1.5 py-0.5 text-[10px] font-semibold ${fitBadgeClasses(m.fit.fit_status)}`}
                      >
                        {formatFitLabel(m.fit.fit_status, gpuBudgetSource)}
                      </span>
                    </td>
                    <td className="py-2 align-top font-mono">
                      {m.fit.effective_max_num_ctx.toLocaleString()}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {/* Context Length Control + Apply */}
      <div className="mt-4 flex flex-wrap items-end gap-3 border-t border-slate-200 pt-3 dark:border-slate-800">
        <div>
          <label htmlFor="llm-num-ctx-input" className="block font-medium">
            Context Length (tokens)
          </label>
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            {CTX_PRESETS.map((p) => (
              <button
                key={p.value}
                type="button"
                data-testid={`llm-ctx-preset-${p.value}`}
                disabled={isPresetDisabled(p.value)}
                onClick={() => {
                  setSelectedNumCtx(p.value);
                  triggerFitPreview(p.value);
                }}
                className={`rounded px-2 py-1 font-mono text-[11px] font-medium disabled:opacity-40 ${
                  selectedNumCtx === p.value
                    ? "bg-sky-600 text-white"
                    : "border border-slate-300 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
                }`}
              >
                {p.label}
              </button>
            ))}
            <input
              id="llm-num-ctx-input"
              data-testid="llm-num-ctx-input"
              type="number"
              min={2048}
              max={hardMaxNumCtx}
              step={1024}
              value={selectedNumCtx}
              onChange={(e) => {
                const v = Number(e.target.value);
                setSelectedNumCtx(v);
                triggerFitPreview(v);
              }}
              className="w-24 rounded border border-slate-300 bg-white px-2 py-1 font-mono dark:border-slate-700 dark:bg-slate-950"
            />
          </div>
        </div>

        <div className="min-w-[180px] flex-1">
          <label htmlFor="llm-change-notes" className="block font-medium">
            Audit Note (optional)
          </label>
          <input
            id="llm-change-notes"
            data-testid="llm-change-notes-input"
            type="text"
            maxLength={500}
            value={changeNotes}
            onChange={(e) => setChangeNotes(e.target.value)}
            placeholder="Reason for switch (recorded in audit log)"
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <button
          type="button"
          data-testid="llm-config-apply-btn"
          disabled={saving || !selectedModel || modelsResp?.runtime_status !== "ok"}
          onClick={() => void handleApply(false)}
          className="rounded bg-sky-600 px-3.5 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
        >
          {saving ? "Applying…" : "Apply Model & Context"}
        </button>
      </div>

      {/* Inline 409 confirmation_required prompt (MC-11, MC-03-F1, 1k-Q4) */}
      {pendingConfirm && (
        <div
          data-testid="llm-fit-confirm-panel"
          className="mt-3 rounded-md border border-amber-400 bg-amber-50 p-3 dark:border-amber-700 dark:bg-amber-950/50"
        >
          <div className="font-semibold text-amber-950 dark:text-amber-100">
            Confirmation Required (
            {formatFitLabel(pendingConfirm.fitStatus, pendingConfirm.gpuBudgetSource)})
          </div>
          <p className="mt-1 text-amber-900 dark:text-amber-200">{pendingConfirm.message}</p>
          {pendingConfirm.estimatedMemoryGib != null && pendingConfirm.gpuBudgetGib != null && (
            <p className="mt-1 font-mono text-[11px] text-amber-900/90 dark:text-amber-200/90">
              Estimated: {pendingConfirm.estimatedMemoryGib.toFixed(2)} GiB vs Budget:{" "}
              {pendingConfirm.gpuBudgetGib.toFixed(2)} GiB
              {pendingConfirm.marginGib != null
                ? ` (margin ${pendingConfirm.marginGib.toFixed(2)} GiB)`
                : ""}
            </p>
          )}
          <div className="mt-2.5 flex gap-2">
            <button
              type="button"
              data-testid="llm-fit-confirm-btn"
              disabled={saving}
              onClick={() =>
                void (pendingConfirm.action === "revert" ? handleRevert(true) : handleApply(true))
              }
              className="rounded bg-amber-600 px-3 py-1 font-medium text-white hover:bg-amber-700 disabled:opacity-40"
            >
              Confirm &amp; Apply
            </button>
            <button
              type="button"
              onClick={() => setPendingConfirm(null)}
              className="rounded border border-slate-300 px-3 py-1 font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Post-Change Optional Re-Enrichment Banner (FR-MOD-05; never auto-triggers) */}
      {showReEnrichBanner && (
        <div
          data-testid="llm-post-change-reenrich"
          className="mt-3 rounded-md border border-sky-300 bg-sky-50 p-3 dark:border-sky-800 dark:bg-sky-950/40"
        >
          <div className="font-semibold text-sky-950 dark:text-sky-100">
            Optional: Re-enrich unread items with the new model/context?
          </div>
          <p className="mt-0.5 text-[11px] text-sky-900/90 dark:text-sky-200/90">
            Re-enrichment is strictly opt-in and runs at background priority (90).
          </p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <select
              aria-label="Re-enrich scope"
              data-testid="llm-reenrich-scope-select"
              value={reEnrichFeedId}
              onChange={(e) => setReEnrichFeedId(e.target.value)}
              className="rounded border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-950"
            >
              <option value="">All active feeds</option>
              {feeds.map((f) => (
                <option key={f.id} value={f.id}>
                  {f.title}
                </option>
              ))}
            </select>
            {reEnrichEstimate && (
              <span
                data-testid="llm-reenrich-estimate"
                className="font-mono text-[11px] text-sky-950 dark:text-sky-100"
              >
                {reEnrichEstimate.eligible_count > reEnrichEstimate.capped_count
                  ? `${reEnrichEstimate.capped_count.toLocaleString()} of ${reEnrichEstimate.eligible_count.toLocaleString()} unread items`
                  : `${reEnrichEstimate.eligible_count.toLocaleString()} unread items`}{" "}
                ({formatDurationMinutes(reEnrichEstimate.estimated_seconds)})
              </span>
            )}
            <button
              type="button"
              data-testid="llm-reenrich-confirm-btn"
              disabled={reEnrichSubmitting || (reEnrichEstimate?.eligible_count ?? 0) === 0}
              onClick={() => void handleReEnrichUnread()}
              className="rounded bg-sky-600 px-3 py-1 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
            >
              {reEnrichSubmitting ? "Queueing…" : "Re-enrich unread items"}
            </button>
            <button
              type="button"
              data-testid="llm-reenrich-dismiss-btn"
              onClick={() => setShowReEnrichBanner(false)}
              className="rounded border border-slate-300 px-2.5 py-1 font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
            >
              Dismiss
            </button>
          </div>
        </div>
      )}

      {/* Collapsible Not Installed (Catalog) & Recent Audit Drawers */}
      <div className="mt-4 flex flex-wrap gap-3 border-t border-slate-200 pt-3 dark:border-slate-800">
        <button
          type="button"
          data-testid="llm-toggle-not-installed-btn"
          onClick={() => setShowNotInstalled((v) => !v)}
          className="text-sky-700 underline dark:text-sky-400"
        >
          {showNotInstalled ? "Hide" : "Show"} Not Installed Catalog ({notInstalledModels.length})
        </button>
        <button
          type="button"
          data-testid="llm-toggle-audit-btn"
          onClick={() => setShowAuditDrawer((v) => !v)}
          className="text-sky-700 underline dark:text-sky-400"
        >
          {showAuditDrawer ? "Hide" : "Show"} Recent Changes ({configResp?.recent_audit.length ?? 0}
          )
        </button>
      </div>

      {showNotInstalled && notInstalledModels.length > 0 && (
        <div
          data-testid="llm-not-installed-drawer"
          className="mt-2 overflow-x-auto rounded border border-slate-200 p-2 dark:border-slate-800"
        >
          <table className="w-full text-left text-[11px]">
            <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
              <tr>
                <th className="py-1 pr-2">Catalog Model</th>
                <th className="py-1 pr-2">Weights</th>
                <th className="py-1 pr-2">Fit</th>
                <th className="py-1">Host Install Hint</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
              {notInstalledModels.map((m) => (
                <tr key={m.name}>
                  <td className="py-1 pr-2 font-mono">{m.name}</td>
                  <td className="py-1 pr-2 font-mono">
                    {m.size_gib != null ? `${m.size_gib.toFixed(2)}G` : "—"}
                  </td>
                  <td className="py-1 pr-2">
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${fitBadgeClasses(m.fit.fit_status)}`}
                    >
                      {formatFitLabel(m.fit.fit_status, gpuBudgetSource)}
                    </span>
                  </td>
                  <td className="py-1 font-mono text-slate-500">ollama pull {m.name}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {showAuditDrawer && (
        <div
          data-testid="llm-audit-drawer"
          className="mt-2 overflow-x-auto rounded border border-slate-200 p-2 dark:border-slate-800"
        >
          {!configResp || configResp.recent_audit.length === 0 ? (
            <p className="text-[11px] text-slate-500">No model/context changes recorded yet.</p>
          ) : (
            <table className="w-full text-left text-[11px]">
              <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
                <tr>
                  <th className="py-1 pr-2">Time</th>
                  <th className="py-1 pr-2">Action</th>
                  <th className="py-1 pr-2">Change</th>
                  <th className="py-1 pr-2">Fit</th>
                  <th className="py-1">Notes</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {configResp.recent_audit.slice(0, 10).map((a) => (
                  <tr key={a.id}>
                    <td className="py-1 pr-2 whitespace-nowrap text-slate-500">
                      {new Date(a.created_at).toLocaleString()}
                    </td>
                    <td className="py-1 pr-2 font-mono">
                      {a.action} ({a.actor_type})
                    </td>
                    <td className="py-1 pr-2 font-mono">
                      {a.prev_effective_chat_model}@{a.prev_effective_num_ctx} →{" "}
                      {a.new_effective_chat_model}@{a.new_effective_num_ctx}
                    </td>
                    <td className="py-1 pr-2">{a.fit_status ?? "—"}</td>
                    <td className="py-1 text-slate-500">{a.notes || "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </div>
  );
}
