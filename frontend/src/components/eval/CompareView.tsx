import { useCallback, useEffect, useState } from "react";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import { safeExternalHref } from "../../security/urlSafety";
import type {
  AbTrialDTO,
  AbTrialSummaryDTO,
  BlindPairDTO,
  BlindPanelDTO,
  DiscoveredModelDTO,
  SubmitAbVoteResponse,
} from "../../types/api";

function formatPct(value: number | null): string {
  if (value === null) return "—";
  return `${(value * 100).toFixed(1)}%`;
}

function formatCi(summary: AbTrialSummaryDTO): string {
  return `[${(summary.wilson_ci_95.low * 100).toFixed(1)}%, ${(summary.wilson_ci_95.high * 100).toFixed(1)}%]`;
}

function SummaryCard({
  label,
  summary,
  testId,
}: {
  label: string;
  summary: AbTrialSummaryDTO;
  testId: string;
}) {
  return (
    <div
      data-testid={testId}
      className="rounded-md border border-slate-200 bg-white px-3 py-2 text-xs dark:border-slate-800 dark:bg-slate-900"
    >
      <div className="font-semibold text-slate-700 dark:text-slate-200">{label}</div>
      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-slate-600 dark:text-slate-300">
        <span>
          Votes: <strong>{summary.total_votes}</strong> ({summary.candidate_wins} cand /{" "}
          {summary.baseline_wins} base / {summary.ties} tie / {summary.both_bad} bad)
        </span>
        <span>
          Win rate: <strong>{formatPct(summary.win_rate_decisive)}</strong>
        </span>
        <span>
          95% CI: <strong>{formatCi(summary)}</strong>
        </span>
        <span>p={summary.binomial_p_value.toFixed(4)}</span>
        <span className="rounded bg-slate-100 px-1.5 py-0.5 font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-200">
          {summary.outcome}
        </span>
      </div>
    </div>
  );
}

function BlindOptionCard({
  label,
  panel,
  testId,
  revealedModel,
}: {
  label: string;
  panel: BlindPanelDTO;
  testId: string;
  revealedModel?: string | null;
}) {
  return (
    <section
      data-testid={testId}
      className="flex flex-col gap-3 rounded-lg border border-slate-200 bg-white p-4 shadow-sm dark:border-slate-800 dark:bg-slate-900"
    >
      <div className="flex items-center justify-between gap-2 border-b border-slate-100 pb-2 dark:border-slate-800">
        <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">{label}</h3>
        <div className="flex items-center gap-2">
          {panel.depth_type && (
            <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-300">
              {panel.depth_type}
            </span>
          )}
          {panel.relevance_tier !== null && (
            <span className="rounded-full bg-sky-100 px-2 py-0.5 text-[11px] font-semibold text-sky-900 dark:bg-sky-900/40 dark:text-sky-200">
              Tier {panel.relevance_tier}/5
            </span>
          )}
        </div>
      </div>

      {revealedModel && (
        <div className="rounded bg-indigo-50 px-2.5 py-1 text-xs font-mono font-semibold text-indigo-900 dark:bg-indigo-950/60 dark:text-indigo-200">
          Model: {revealedModel}
        </div>
      )}

      <div>
        <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
          TL;DR
        </div>
        <p className="mt-1 text-sm leading-relaxed text-slate-800 dark:text-slate-200">
          {panel.tldr ?? "—"}
        </p>
      </div>

      <div>
        <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
          Takeaways
        </div>
        {panel.takeaways.length > 0 ? (
          <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-slate-700 dark:text-slate-300">
            {panel.takeaways.map((tw, idx) => (
              <li key={idx}>{tw}</li>
            ))}
          </ul>
        ) : (
          <p className="mt-1 text-xs text-slate-500">—</p>
        )}
      </div>

      {panel.relevance_rationale && (
        <div>
          <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            Relevance Rationale
          </div>
          <p className="mt-1 text-xs text-slate-600 dark:text-slate-300">
            {panel.relevance_rationale}
          </p>
        </div>
      )}

      {panel.research_context && (
        <div>
          <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            Research Context
          </div>
          <p className="mt-1 text-xs text-slate-600 dark:text-slate-300">
            {panel.research_context}
          </p>
        </div>
      )}
    </section>
  );
}

export function CompareView({
  isOnline,
  apiClient,
  isActive = true,
  onPendingCountChange,
  onSyncAfterOnlineWrite,
}: {
  isOnline: boolean;
  apiClient: SmartRSSApiClient | null;
  isActive?: boolean;
  onPendingCountChange?: (count: number) => void;
  onSyncAfterOnlineWrite?: () => Promise<void>;
}) {
  const [trials, setTrials] = useState<AbTrialDTO[]>([]);
  const [selectedTrialId, setSelectedTrialId] = useState<string | null>(null);
  const [loadingTrials, setLoadingTrials] = useState(false);
  const [loadingPair, setLoadingPair] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [pair, setPair] = useState<BlindPairDTO | null>(null);
  const [pendingCount, setPendingCount] = useState(0);
  const [staleCount, setStaleCount] = useState(0);
  const [summary, setSummary] = useState<AbTrialSummaryDTO | null>(null);
  const [unreadSummary, setUnreadSummary] = useState<AbTrialSummaryDTO | null>(null);
  const [excerptOpen, setExcerptOpen] = useState(false);

  const [chosenTier, setChosenTier] = useState<number | null>(null);
  const [betterTierChoice, setBetterTierChoice] = useState<"a" | "b" | "same" | null>(null);
  const [voteNotes, setVoteNotes] = useState("");
  const [reveal, setReveal] = useState<SubmitAbVoteResponse | null>(null);

  // Manage Trial drawer state
  const [manageOpen, setManageOpen] = useState(false);
  const [installedModels, setInstalledModels] = useState<DiscoveredModelDTO[]>([]);
  const [newCandidateModel, setNewCandidateModel] = useState("");
  const [newCandidateCtx, setNewCandidateCtx] = useState("");
  const [newQuota, setNewQuota] = useState("10");
  const [newThreshold, setNewThreshold] = useState("20");
  const [newTrialName, setNewTrialName] = useState("");
  const [pendingFitConfirm, setPendingFitConfirm] = useState<string | null>(null);
  const [busyManage, setBusyManage] = useState(false);

  const selectedTrial = trials.find((t) => t.id === selectedTrialId) ?? null;

  const loadNextPair = useCallback(
    async (trialId: string) => {
      if (!apiClient || !isOnline) return;
      setLoadingPair(true);
      setError(null);
      try {
        const res = await apiClient.getNextEvalPair(trialId);
        setPair(res.pair);
        setPendingCount(res.pending_pairs_count);
        setStaleCount(res.stale_pairs_count);
        setSummary(res.summary);
        setUnreadSummary(res.unread_only_summary);
        setReveal(null);
        setChosenTier(null);
        setBetterTierChoice(null);
        setVoteNotes("");
        setExcerptOpen(false);
        onPendingCountChange?.(res.pending_pairs_count);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setLoadingPair(false);
      }
    },
    [apiClient, isOnline, onPendingCountChange],
  );

  const loadTrials = useCallback(async () => {
    if (!apiClient || !isOnline) return;
    setLoadingTrials(true);
    setError(null);
    try {
      const res = await apiClient.listEvalTrials();
      setTrials(res.trials);
      const activeOrFirst =
        res.trials.find((t) => t.status === "active") ??
        res.trials.find((t) => t.status === "paused") ??
        res.trials[0] ??
        null;
      setSelectedTrialId((prev) => {
        if (prev && res.trials.some((t) => t.id === prev)) return prev;
        return activeOrFirst?.id ?? null;
      });
      const totalPending = res.trials
        .filter((t) => t.status === "active" || t.status === "paused")
        .reduce((acc, t) => acc + t.pending_pairs_count, 0);
      onPendingCountChange?.(totalPending);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingTrials(false);
    }
  }, [apiClient, isOnline, onPendingCountChange]);

  useEffect(() => {
    if (isOnline && apiClient) {
      void loadTrials();
    }
  }, [isOnline, apiClient, loadTrials]);

  useEffect(() => {
    if (isOnline && apiClient && selectedTrialId) {
      void loadNextPair(selectedTrialId);
    } else {
      setPair(null);
      setReveal(null);
    }
  }, [isOnline, apiClient, selectedTrialId, loadNextPair]);

  const loadInstalledModelsForDrawer = useCallback(async () => {
    if (!apiClient || !isOnline) return;
    try {
      const res = await apiClient.getLLMModels({ include_catalog: false });
      const nonActive = res.models.filter((m) => m.installed && !m.is_active);
      setInstalledModels(nonActive);
      const firstNonActive = nonActive[0];
      if (firstNonActive && !newCandidateModel) {
        setNewCandidateModel(firstNonActive.name);
      }
    } catch {
      // Non-fatal: user can still type a model name
    }
  }, [apiClient, isOnline, newCandidateModel]);

  useEffect(() => {
    if (manageOpen && isOnline && apiClient) {
      void loadInstalledModelsForDrawer();
    }
  }, [manageOpen, isOnline, apiClient, loadInstalledModelsForDrawer]);

  const handleSubmitVote = useCallback(
    async (choice: "a" | "b" | "same" | "both_bad") => {
      if (!apiClient || !isOnline || !selectedTrialId || !pair || submitting || reveal) return;
      setSubmitting(true);
      setError(null);
      setNotice(null);
      try {
        const res = await apiClient.submitEvalVote(selectedTrialId, {
          item_id: pair.item_id,
          pair_token: pair.pair_token,
          choice,
          better_tier_choice: betterTierChoice,
          chosen_tier: chosenTier,
          notes: voteNotes.trim() ? voteNotes.trim() : null,
        });
        setReveal(res);
        setSummary(res.summary);
        setUnreadSummary(res.unread_only_summary);
        setPendingCount((prev) => {
          const nextVal = Math.max(0, prev - 1);
          onPendingCountChange?.(nextVal);
          return nextVal;
        });
        if (res.recorded_feedback_type && onSyncAfterOnlineWrite) {
          void onSyncAfterOnlineWrite();
        }
      } catch (err) {
        if (err instanceof ApiHttpError && err.status === 409) {
          const code =
            err.detail && typeof err.detail === "object" && "code" in err.detail
              ? String((err.detail as { code: unknown }).code)
              : "";
          if (code === "pair_changed") {
            setNotice("This item's baseline enrichment changed — loading the next fresh pair.");
            await loadNextPair(selectedTrialId);
            return;
          }
        }
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setSubmitting(false);
      }
    },
    [
      apiClient,
      isOnline,
      selectedTrialId,
      pair,
      submitting,
      reveal,
      betterTierChoice,
      chosenTier,
      voteNotes,
      onPendingCountChange,
      onSyncAfterOnlineWrite,
      loadNextPair,
    ],
  );

  // Scoped keyboard shortcuts (a / b / s / x) strictly active only in CompareView
  useEffect(() => {
    if (!isActive || !isOnline || !pair || reveal || submitting) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }
      const key = event.key.toLowerCase();
      if (key === "a") {
        event.preventDefault();
        void handleSubmitVote("a");
      } else if (key === "b") {
        event.preventDefault();
        void handleSubmitVote("b");
      } else if (key === "s") {
        event.preventDefault();
        void handleSubmitVote("same");
      } else if (key === "x") {
        event.preventDefault();
        void handleSubmitVote("both_bad");
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isActive, isOnline, pair, reveal, submitting, handleSubmitVote]);

  const handleStartTrial = async (confirmFit = false) => {
    if (!apiClient || !isOnline || !newCandidateModel.trim()) return;
    setBusyManage(true);
    setError(null);
    setPendingFitConfirm(null);
    try {
      const parsedCtx = newCandidateCtx.trim() ? Number.parseInt(newCandidateCtx.trim(), 10) : null;
      const created = await apiClient.createEvalTrial({
        candidate_model: newCandidateModel.trim(),
        candidate_num_ctx: parsedCtx && Number.isFinite(parsedCtx) ? parsedCtx : null,
        daily_shadow_quota: Number.parseInt(newQuota, 10) || 10,
        queue_pause_threshold: Number.parseInt(newThreshold, 10) || 20,
        name: newTrialName.trim() || null,
        confirm_fit: confirmFit,
      });
      setNewTrialName("");
      setNotice(`Started trial "${created.name}".`);
      await loadTrials();
      setSelectedTrialId(created.id);
    } catch (err) {
      if (err instanceof ApiHttpError && err.status === 409) {
        const detail = err.detail as { code?: string; message?: string } | null;
        if (detail?.code === "confirm_fit_required") {
          setPendingFitConfirm(detail.message || err.message);
          return;
        }
      }
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyManage(false);
    }
  };

  const handleTransitionTrial = async (
    nextStatus: "active" | "paused" | "completed" | "cancelled",
  ) => {
    if (!apiClient || !isOnline || !selectedTrial) return;
    setBusyManage(true);
    setError(null);
    setNotice(null);
    try {
      const updated = await apiClient.patchEvalTrial(selectedTrial.id, { status: nextStatus });
      setNotice(`Trial "${updated.name}" is now ${updated.status}.`);
      await loadTrials();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyManage(false);
    }
  };

  if (!isOnline || !apiClient) {
    return (
      <main
        data-testid="compare-offline-notice"
        className="mx-auto flex max-w-2xl flex-1 flex-col items-center justify-center p-6 text-center"
      >
        <div className="rounded-lg border border-amber-300 bg-amber-50 p-6 dark:border-amber-800 dark:bg-amber-950/40">
          <h2 className="text-base font-bold text-amber-900 dark:text-amber-200">
            Compare requires a home LAN connection
          </h2>
          <p className="mt-2 text-sm text-amber-800 dark:text-amber-300">
            Blind A/B model comparison is strictly online-only so panel blindness and server-side
            pair tokens stay consistent. Reconnect to your SmartRSS server on the home LAN to review
            shadow pairs or manage trials.
          </p>
        </div>
      </main>
    );
  }

  const safeHref = pair ? safeExternalHref(pair.raw_url) : null;
  const trialClosed =
    selectedTrial !== null &&
    (selectedTrial.status === "completed" || selectedTrial.status === "cancelled");

  return (
    <main
      data-testid="compare-view"
      className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-4 overflow-y-auto p-4"
    >
      {/* Header & Trial Selector */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-200 bg-white px-4 py-3 dark:border-slate-800 dark:bg-slate-900">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-base font-bold text-slate-900 dark:text-slate-100">
            Blind Model Compare
          </h1>
          {trials.length > 0 && (
            <select
              data-testid="compare-trial-select"
              aria-label="Select comparison trial"
              value={selectedTrialId ?? ""}
              onChange={(e) => setSelectedTrialId(e.target.value || null)}
              className="rounded-md border border-slate-300 bg-slate-50 px-2.5 py-1 text-xs font-medium dark:border-slate-700 dark:bg-slate-950"
            >
              {trials.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name} ({t.status} · {t.pending_pairs_count} pending)
                </option>
              ))}
            </select>
          )}
          {selectedTrial && (
            <span
              data-testid="compare-trial-status"
              className={`rounded-full px-2 py-0.5 text-[11px] font-semibold uppercase ${
                selectedTrial.status === "active"
                  ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/40 dark:text-emerald-200"
                  : selectedTrial.status === "paused"
                    ? "bg-amber-100 text-amber-900 dark:bg-amber-900/40 dark:text-amber-200"
                    : "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
              }`}
            >
              {selectedTrial.status}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          <span className="text-xs text-slate-500 dark:text-slate-400">
            {pendingCount} pending{staleCount > 0 ? ` · ${staleCount} stale` : ""}
          </span>
          <button
            type="button"
            data-testid="toggle-manage-trial-btn"
            onClick={() => setManageOpen((v) => !v)}
            className="rounded-md border border-slate-300 px-2.5 py-1 text-xs font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            {manageOpen ? "Hide Manage Trial" : "Manage Trial"}
          </button>
        </div>
      </div>

      {selectedTrial?.pause_reason && selectedTrial.status === "paused" && (
        <div className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200">
          Trial paused: {selectedTrial.pause_reason}
        </div>
      )}

      {error && (
        <div
          role="alert"
          data-testid="compare-error-banner"
          className="rounded-md border border-rose-300 bg-rose-50 px-3 py-2 text-xs text-rose-900 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-200"
        >
          {error}
        </div>
      )}

      {notice && (
        <div
          data-testid="compare-notice-banner"
          className="rounded-md border border-sky-300 bg-sky-50 px-3 py-2 text-xs text-sky-900 dark:border-sky-800 dark:bg-sky-950/40 dark:text-sky-200"
        >
          {notice}
        </div>
      )}

      {/* Manage Trial Drawer */}
      {manageOpen && (
        <section
          data-testid="manage-trial-panel"
          className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
        >
          {selectedTrial && (
            <div className="mb-4 flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3 dark:border-slate-800">
              <div>
                <div className="font-semibold text-slate-800 dark:text-slate-100">
                  Selected: {selectedTrial.name}
                </div>
                <div className="text-slate-500 dark:text-slate-400">
                  Baseline: {selectedTrial.baseline_model} @ {selectedTrial.baseline_num_ctx} ctx vs
                  Candidate: {selectedTrial.candidate_model} @ {selectedTrial.candidate_num_ctx} ctx
                  (quota {selectedTrial.daily_shadow_quota}/day)
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {selectedTrial.status === "active" && (
                  <button
                    type="button"
                    data-testid="trial-pause-btn"
                    disabled={busyManage}
                    onClick={() => void handleTransitionTrial("paused")}
                    className="rounded border border-amber-400 px-2.5 py-1 font-medium text-amber-800 hover:bg-amber-50 dark:text-amber-200"
                  >
                    Pause
                  </button>
                )}
                {selectedTrial.status === "paused" && (
                  <button
                    type="button"
                    data-testid="trial-resume-btn"
                    disabled={busyManage}
                    onClick={() => void handleTransitionTrial("active")}
                    className="rounded border border-emerald-500 px-2.5 py-1 font-medium text-emerald-800 hover:bg-emerald-50 dark:text-emerald-200"
                  >
                    Resume
                  </button>
                )}
                {(selectedTrial.status === "active" || selectedTrial.status === "paused") && (
                  <>
                    <button
                      type="button"
                      data-testid="trial-complete-btn"
                      disabled={busyManage}
                      onClick={() => void handleTransitionTrial("completed")}
                      className="rounded border border-sky-500 px-2.5 py-1 font-medium text-sky-800 hover:bg-sky-50 dark:text-sky-200"
                    >
                      Complete
                    </button>
                    <button
                      type="button"
                      data-testid="trial-cancel-btn"
                      disabled={busyManage}
                      onClick={() => void handleTransitionTrial("cancelled")}
                      className="rounded border border-rose-400 px-2.5 py-1 font-medium text-rose-800 hover:bg-rose-50 dark:text-rose-200"
                    >
                      Cancel
                    </button>
                  </>
                )}
              </div>
            </div>
          )}

          <div className="font-semibold text-slate-800 dark:text-slate-100">
            Start New Blind A/B Trial
          </div>
          <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-5">
            <label className="flex flex-col gap-1">
              <span className="text-slate-500">Candidate Model</span>
              {installedModels.length > 0 ? (
                <select
                  data-testid="new-trial-candidate-select"
                  value={newCandidateModel}
                  onChange={(e) => setNewCandidateModel(e.target.value)}
                  className="rounded border border-slate-300 bg-slate-50 px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                >
                  {installedModels.map((m) => (
                    <option key={m.name} value={m.name}>
                      {m.name} ({m.fit.fit_status})
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  data-testid="new-trial-candidate-input"
                  type="text"
                  value={newCandidateModel}
                  onChange={(e) => setNewCandidateModel(e.target.value)}
                  placeholder="e.g. qwen4:35b-a3b"
                  className="rounded border border-slate-300 bg-slate-50 px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                />
              )}
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-slate-500">Candidate num_ctx (opt.)</span>
              <input
                type="number"
                value={newCandidateCtx}
                onChange={(e) => setNewCandidateCtx(e.target.value)}
                placeholder="Match baseline"
                className="rounded border border-slate-300 bg-slate-50 px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-slate-500">Daily Quota</span>
              <input
                type="number"
                min={1}
                max={100}
                value={newQuota}
                onChange={(e) => setNewQuota(e.target.value)}
                className="rounded border border-slate-300 bg-slate-50 px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-slate-500">Queue Pause Threshold</span>
              <input
                type="number"
                min={1}
                max={500}
                value={newThreshold}
                onChange={(e) => setNewThreshold(e.target.value)}
                className="rounded border border-slate-300 bg-slate-50 px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-slate-500">Name (optional)</span>
              <input
                type="text"
                value={newTrialName}
                onChange={(e) => setNewTrialName(e.target.value)}
                placeholder="Auto-named if empty"
                className="rounded border border-slate-300 bg-slate-50 px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
              />
            </label>
          </div>
          <div className="mt-3 flex items-center gap-2">
            <button
              type="button"
              data-testid="start-trial-submit-btn"
              disabled={busyManage || !newCandidateModel.trim()}
              onClick={() => void handleStartTrial(false)}
              className="rounded-md bg-sky-600 px-3 py-1.5 font-semibold text-white hover:bg-sky-700 disabled:opacity-50"
            >
              Start Trial
            </button>
            {pendingFitConfirm && (
              <div className="flex items-center gap-2 rounded bg-amber-50 px-2.5 py-1 text-amber-900 dark:bg-amber-950/50 dark:text-amber-200">
                <span>{pendingFitConfirm}</span>
                <button
                  type="button"
                  data-testid="confirm-fit-start-btn"
                  onClick={() => void handleStartTrial(true)}
                  className="rounded bg-amber-600 px-2 py-0.5 font-semibold text-white"
                >
                  Confirm & Start
                </button>
              </div>
            )}
          </div>
        </section>
      )}

      {/* Wilson 95% CI Summaries (All votes + Unread-only ME-11) */}
      {summary && unreadSummary && (
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
          <SummaryCard label="All Votes" summary={summary} testId="compare-summary-all" />
          <SummaryCard
            label="Unread-Only Votes (Stricter Blindness)"
            summary={unreadSummary}
            testId="compare-summary-unread"
          />
        </div>
      )}

      {/* Main Comparison Body */}
      {loadingTrials || loadingPair ? (
        <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-sm text-slate-500 dark:border-slate-800 dark:bg-slate-900">
          Loading blind comparison pair…
        </div>
      ) : !selectedTrial ? (
        <div className="rounded-lg border border-slate-200 bg-white p-8 text-center text-sm text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300">
          No blind A/B trials yet. Open <strong>Manage Trial</strong> above to start comparing an
          installed candidate model against your active baseline.
        </div>
      ) : !pair ? (
        <div
          data-testid="compare-empty-state"
          className="rounded-lg border border-slate-200 bg-white p-8 text-center text-sm text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300"
        >
          No unvoted shadow pairs are ready yet for this trial. Shadow enrichment runs during idle
          scheduler ticks up to the daily quota.
        </div>
      ) : (
        <div className="flex flex-col gap-4">
          {/* Article Header & Collapsible Plain-Text Excerpt */}
          <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div>
                <div className="flex items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
                  <span className="font-medium">{pair.feed_title}</span>
                  <span>·</span>
                  <span
                    className={`rounded px-1.5 py-0.5 text-[11px] font-medium ${
                      pair.item_state === "unread"
                        ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-200"
                        : "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300"
                    }`}
                  >
                    {pair.item_state}
                  </span>
                </div>
                <h2 className="mt-1 text-base font-bold text-slate-900 dark:text-slate-100">
                  {safeHref ? (
                    <a
                      href={safeHref}
                      target="_blank"
                      rel="noopener noreferrer"
                      data-testid="compare-article-link"
                      className="hover:underline"
                    >
                      {pair.title}
                    </a>
                  ) : (
                    pair.title
                  )}
                </h2>
              </div>
              {pair.excerpt && (
                <button
                  type="button"
                  data-testid="toggle-excerpt-btn"
                  onClick={() => setExcerptOpen((v) => !v)}
                  className="rounded border border-slate-300 px-2 py-1 text-xs font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
                >
                  {excerptOpen ? "Hide Source Excerpt" : "Show Source Excerpt"}
                </button>
              )}
            </div>
            {excerptOpen && pair.excerpt && (
              <p
                data-testid="compare-source-excerpt"
                className="mt-3 whitespace-pre-wrap rounded bg-slate-50 p-3 text-xs leading-relaxed text-slate-700 dark:bg-slate-950 dark:text-slate-300"
              >
                {pair.excerpt}
              </p>
            )}
          </div>

          {/* Side-by-Side Blind Panels */}
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <BlindOptionCard
              label="Option A"
              panel={pair.panel_a}
              testId="compare-panel-a"
              revealedModel={reveal ? `${reveal.panel_a_model} @ ${reveal.panel_a_num_ctx}` : null}
            />
            <BlindOptionCard
              label="Option B"
              panel={pair.panel_b}
              testId="compare-panel-b"
              revealedModel={reveal ? `${reveal.panel_b_model} @ ${reveal.panel_b_num_ctx}` : null}
            />
          </div>

          {/* Post-Vote Reveal Banner OR Voting Controls */}
          {reveal ? (
            <div
              data-testid="compare-reveal-banner"
              className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-indigo-300 bg-indigo-50 p-4 text-sm dark:border-indigo-800 dark:bg-indigo-950/50"
            >
              <div className="space-y-1">
                <div className="font-bold text-indigo-950 dark:text-indigo-100">
                  Vote recorded — Winner: <span className="uppercase">{reveal.winner}</span>
                </div>
                <div className="text-xs text-indigo-900 dark:text-indigo-200">
                  Option A: <code>{reveal.panel_a_model}</code> · Option B:{" "}
                  <code>{reveal.panel_b_model}</code>
                </div>
                {reveal.recorded_feedback_type && (
                  <div
                    data-testid="compare-feedback-status"
                    className="text-xs font-medium text-emerald-800 dark:text-emerald-300"
                  >
                    Recorded curation feedback: {reveal.recorded_feedback_type}
                  </div>
                )}
                {reveal.feedback_skip_reason && (
                  <div
                    data-testid="compare-feedback-status"
                    className="text-xs text-slate-600 dark:text-slate-300"
                  >
                    Feedback skipped: {reveal.feedback_skip_reason}
                  </div>
                )}
              </div>
              <button
                type="button"
                data-testid="compare-next-pair-btn"
                onClick={() => selectedTrialId && void loadNextPair(selectedTrialId)}
                className="rounded-md bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                Next Pair →
              </button>
            </div>
          ) : (
            <div className="flex flex-col gap-3 rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
              {trialClosed && (
                <div className="text-xs font-medium text-amber-700 dark:text-amber-300">
                  This trial is {selectedTrial.status}; voting is closed.
                </div>
              )}

              {/* Optional Tier Pick & Notes */}
              <div className="flex flex-wrap items-center gap-4 text-xs">
                <div className="flex items-center gap-1.5">
                  <span className="font-medium text-slate-600 dark:text-slate-300">
                    Better tier (optional):
                  </span>
                  {(["a", "b", "same"] as const).map((side) => (
                    <button
                      key={side}
                      type="button"
                      disabled={trialClosed || submitting}
                      onClick={() => setBetterTierChoice((prev) => (prev === side ? null : side))}
                      className={`rounded border px-2 py-0.5 uppercase ${
                        betterTierChoice === side
                          ? "border-sky-600 bg-sky-100 font-semibold text-sky-900 dark:bg-sky-900/50 dark:text-sky-100"
                          : "border-slate-300 text-slate-600 dark:border-slate-700 dark:text-slate-300"
                      }`}
                    >
                      {side === "same" ? "Same" : `Opt ${side.toUpperCase()}`}
                    </button>
                  ))}
                </div>
                <div className="flex items-center gap-1.5">
                  <span className="font-medium text-slate-600 dark:text-slate-300">
                    Your tier (1–5, feeds curation):
                  </span>
                  {[1, 2, 3, 4, 5].map((t) => (
                    <button
                      key={t}
                      type="button"
                      data-testid={`compare-tier-${t}`}
                      disabled={trialClosed || submitting}
                      onClick={() => setChosenTier((prev) => (prev === t ? null : t))}
                      className={`rounded border px-2 py-0.5 font-semibold ${
                        chosenTier === t
                          ? "border-sky-600 bg-sky-600 text-white"
                          : "border-slate-300 text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300"
                      }`}
                    >
                      {t}
                    </button>
                  ))}
                </div>
                <input
                  type="text"
                  maxLength={500}
                  disabled={trialClosed || submitting}
                  value={voteNotes}
                  onChange={(e) => setVoteNotes(e.target.value)}
                  placeholder="Optional note…"
                  className="min-w-44 flex-1 rounded border border-slate-300 bg-slate-50 px-2.5 py-1 text-xs dark:border-slate-700 dark:bg-slate-950"
                />
              </div>

              {/* 4 Blind Vote Buttons */}
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  data-testid="vote-option-a-btn"
                  disabled={trialClosed || submitting}
                  onClick={() => void handleSubmitVote("a")}
                  className="rounded-md bg-sky-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-sky-700 disabled:opacity-50"
                >
                  Option A Better (a)
                </button>
                <button
                  type="button"
                  data-testid="vote-option-b-btn"
                  disabled={trialClosed || submitting}
                  onClick={() => void handleSubmitVote("b")}
                  className="rounded-md bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  Option B Better (b)
                </button>
                <button
                  type="button"
                  data-testid="vote-same-btn"
                  disabled={trialClosed || submitting}
                  onClick={() => void handleSubmitVote("same")}
                  className="rounded-md border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
                >
                  About the Same (s)
                </button>
                <button
                  type="button"
                  data-testid="vote-both-bad-btn"
                  disabled={trialClosed || submitting}
                  onClick={() => void handleSubmitVote("both_bad")}
                  className="rounded-md border border-rose-300 bg-rose-50 px-3.5 py-2 text-xs font-semibold text-rose-800 hover:bg-rose-100 disabled:opacity-50 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-200"
                >
                  Both Bad (x)
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </main>
  );
}
