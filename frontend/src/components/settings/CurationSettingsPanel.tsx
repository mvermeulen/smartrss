import { useCallback, useEffect, useState, type FormEvent } from "react";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import { DEFAULT_APP_SETTINGS, estimateTokens } from "../../api/normalize";
import type {
  FeedbackEventResponse,
  FeedbackSummaryResponse,
  InterestProfileResponse,
  PromptConfigResponse,
  PromptVersionResponse,
} from "../../types/api";
import type { SyncAppSettingsDTO, SyncInterestProfileDTO } from "../../types/sync";

const INTEREST_PROFILE_BUDGET = 800;
const SYSTEM_PROMPT_HARD_CAP = 1200;

export function CurationSettingsPanel({
  isOnline,
  apiClient,
  appSettings,
  cachedInterestProfile,
  onSettingsUpdated,
}: {
  isOnline: boolean;
  apiClient: SmartRSSApiClient | null;
  appSettings: SyncAppSettingsDTO | null;
  cachedInterestProfile: SyncInterestProfileDTO | null;
  onSettingsUpdated: () => Promise<void>;
}) {
  // LLM scheduling & pause controls
  const [llmPaused, setLlmPaused] = useState(
    appSettings?.llm_paused ?? DEFAULT_APP_SETTINGS.llm_paused,
  );
  const [quietEnabled, setQuietEnabled] = useState(
    appSettings?.llm_quiet_hours_enabled ?? DEFAULT_APP_SETTINGS.llm_quiet_hours_enabled,
  );
  const [quietStart, setQuietStart] = useState(
    appSettings?.llm_quiet_hours_start ?? DEFAULT_APP_SETTINGS.llm_quiet_hours_start,
  );
  const [quietEnd, setQuietEnd] = useState(
    appSettings?.llm_quiet_hours_end ?? DEFAULT_APP_SETTINGS.llm_quiet_hours_end,
  );
  const [scheduleMode, setScheduleMode] = useState<"continuous" | "cron_window">(
    appSettings?.enrichment_schedule_mode ?? DEFAULT_APP_SETTINGS.enrichment_schedule_mode,
  );
  const [cronExpr, setCronExpr] = useState(
    appSettings?.enrichment_cron_expression ?? DEFAULT_APP_SETTINGS.enrichment_cron_expression,
  );
  const [windowMins, setWindowMins] = useState(
    appSettings?.enrichment_window_minutes ?? DEFAULT_APP_SETTINGS.enrichment_window_minutes,
  );
  const [timezone, setTimezone] = useState(
    appSettings?.enrichment_timezone ?? DEFAULT_APP_SETTINGS.enrichment_timezone,
  );
  const [llmSchedMsg, setLlmSchedMsg] = useState<string | null>(null);

  // 1e Deduplication & Clustering settings
  const initialThresholds = appSettings?.cluster_model_thresholds ?? {};
  const initialModelKey = Object.keys(initialThresholds)[0] ?? "nomic-embed-text:latest";
  const [clusteringEnabled, setClusteringEnabled] = useState(
    appSettings?.clustering_enabled ?? DEFAULT_APP_SETTINGS.clustering_enabled,
  );
  const [clusterWindowHours, setClusterWindowHours] = useState(
    appSettings?.cluster_window_hours ?? DEFAULT_APP_SETTINGS.cluster_window_hours,
  );
  const [borderlineLlmEnabled, setBorderlineLlmEnabled] = useState(
    appSettings?.cluster_borderline_llm_enabled ??
      DEFAULT_APP_SETTINGS.cluster_borderline_llm_enabled,
  );
  const [thresholdModelKey, setThresholdModelKey] = useState(initialModelKey);
  const [autoMergeThreshold, setAutoMergeThreshold] = useState(
    initialThresholds[initialModelKey]?.auto_merge_threshold ?? 0.88,
  );
  const [borderlineThreshold, setBorderlineThreshold] = useState(
    initialThresholds[initialModelKey]?.borderline_threshold ?? 0.81,
  );
  const [clusteringMsg, setClusteringMsg] = useState<string | null>(null);

  // 1f Mini-Research & PDF Guardrails settings
  const [researchEnabled, setResearchEnabled] = useState(
    appSettings?.research_enabled ?? DEFAULT_APP_SETTINGS.research_enabled,
  );
  const [researchAutoHeuristic, setResearchAutoHeuristic] = useState(
    appSettings?.research_auto_heuristic_enabled ??
      DEFAULT_APP_SETTINGS.research_auto_heuristic_enabled,
  );
  const [researchMaxSources, setResearchMaxSources] = useState(
    appSettings?.research_max_sources_per_item ??
      DEFAULT_APP_SETTINGS.research_max_sources_per_item,
  );
  const [researchMaxPdfMb, setResearchMaxPdfMb] = useState(
    appSettings?.research_max_pdf_mb ?? DEFAULT_APP_SETTINGS.research_max_pdf_mb,
  );
  const [researchMaxHtmlMb, setResearchMaxHtmlMb] = useState(
    appSettings?.research_max_html_mb ?? DEFAULT_APP_SETTINGS.research_max_html_mb,
  );
  const [researchMaxPdfPages, setResearchMaxPdfPages] = useState(
    appSettings?.research_max_pdf_pages ?? DEFAULT_APP_SETTINGS.research_max_pdf_pages,
  );
  const [researchMaxHopsCap, setResearchMaxHopsCap] = useState(
    appSettings?.research_max_hops_cap ?? DEFAULT_APP_SETTINGS.research_max_hops_cap,
  );
  const [researchTimeoutSecs, setResearchTimeoutSecs] = useState(
    appSettings?.research_timeout_seconds ?? DEFAULT_APP_SETTINGS.research_timeout_seconds,
  );
  const [researchMsg, setResearchMsg] = useState<string | null>(null);

  // 1g Feedback Calibration & Offline Evaluation settings (OQ-1)
  const [calibrationEnabled, setCalibrationEnabled] = useState(
    appSettings?.calibration_enabled ?? DEFAULT_APP_SETTINGS.calibration_enabled,
  );
  const [calibrationMaxExamples, setCalibrationMaxExamples] = useState(
    appSettings?.calibration_max_examples ?? DEFAULT_APP_SETTINGS.calibration_max_examples,
  );
  const [calibrationMsg, setCalibrationMsg] = useState<string | null>(null);
  const [feedbackSummary, setFeedbackSummary] = useState<FeedbackSummaryResponse | null>(null);
  const [recentHistoryOpen, setRecentHistoryOpen] = useState(false);
  const [recentFeedback, setRecentFeedback] = useState<FeedbackEventResponse[]>([]);
  const [recentFeedbackLoading, setRecentFeedbackLoading] = useState(false);
  const [copiedCmdIdx, setCopiedCmdIdx] = useState<number | null>(null);

  // 1h Digests & Podcasts settings
  const initialDigestThresholds = appSettings?.digest_coverage_model_thresholds ?? {};
  const initialDigestModelKey =
    Object.keys(initialDigestThresholds)[0] ?? "nomic-embed-text:latest";
  const [digestHighlightTier, setDigestHighlightTier] = useState(
    appSettings?.digest_highlight_tier ?? DEFAULT_APP_SETTINGS.digest_highlight_tier,
  );
  const [digestThresholdModelKey, setDigestThresholdModelKey] = useState(initialDigestModelKey);
  const [digestCoverageThreshold, setDigestCoverageThreshold] = useState(
    initialDigestThresholds[initialDigestModelKey] ?? 0.88,
  );
  const [digestSettingsMsg, setDigestSettingsMsg] = useState<string | null>(null);

  // Interest profile state
  const [profile, setProfile] = useState<InterestProfileResponse | null>(null);
  const [profileDraft, setProfileDraft] = useState(cachedInterestProfile?.profile_markdown ?? "");
  const [profileMsg, setProfileMsg] = useState<string | null>(null);
  const [profileConflict, setProfileConflict] = useState<{
    serverVersion: number;
    serverMarkdown: string;
    draftMarkdown: string;
  } | null>(null);

  // Prompt templates state
  const [prompts, setPrompts] = useState<PromptConfigResponse[]>([]);
  const [activePromptName, setActivePromptName] = useState<"enrichment_system" | "enrichment_user">(
    "enrichment_system",
  );
  const [promptDraft, setPromptDraft] = useState("");
  const [promptModelOverride, setPromptModelOverride] = useState("");
  const [promptNotes, setPromptNotes] = useState("");
  const [promptVersions, setPromptVersions] = useState<PromptVersionResponse[]>([]);
  const [promptMsg, setPromptMsg] = useState<string | null>(null);
  const [promptWarnings, setPromptWarnings] = useState<string[]>([]);
  const [showDefaultDiff, setShowDefaultDiff] = useState(false);
  const [promptConflict, setPromptConflict] = useState<{
    serverVersion: number;
    serverText: string;
    draftText: string;
  } | null>(null);

  useEffect(() => {
    if (appSettings) {
      setLlmPaused(appSettings.llm_paused ?? DEFAULT_APP_SETTINGS.llm_paused);
      setQuietEnabled(
        appSettings.llm_quiet_hours_enabled ?? DEFAULT_APP_SETTINGS.llm_quiet_hours_enabled,
      );
      setQuietStart(
        appSettings.llm_quiet_hours_start ?? DEFAULT_APP_SETTINGS.llm_quiet_hours_start,
      );
      setQuietEnd(appSettings.llm_quiet_hours_end ?? DEFAULT_APP_SETTINGS.llm_quiet_hours_end);
      setScheduleMode(
        appSettings.enrichment_schedule_mode ?? DEFAULT_APP_SETTINGS.enrichment_schedule_mode,
      );
      setCronExpr(
        appSettings.enrichment_cron_expression ?? DEFAULT_APP_SETTINGS.enrichment_cron_expression,
      );
      setWindowMins(
        appSettings.enrichment_window_minutes ?? DEFAULT_APP_SETTINGS.enrichment_window_minutes,
      );
      setTimezone(appSettings.enrichment_timezone ?? DEFAULT_APP_SETTINGS.enrichment_timezone);
      setClusteringEnabled(
        appSettings.clustering_enabled ?? DEFAULT_APP_SETTINGS.clustering_enabled,
      );
      setClusterWindowHours(
        appSettings.cluster_window_hours ?? DEFAULT_APP_SETTINGS.cluster_window_hours,
      );
      setBorderlineLlmEnabled(
        appSettings.cluster_borderline_llm_enabled ??
          DEFAULT_APP_SETTINGS.cluster_borderline_llm_enabled,
      );
      const map = appSettings.cluster_model_thresholds ?? {};
      const key = Object.keys(map)[0] ?? "nomic-embed-text:latest";
      if (map[key]) {
        setThresholdModelKey(key);
        setAutoMergeThreshold(map[key].auto_merge_threshold);
        setBorderlineThreshold(map[key].borderline_threshold);
      }
      setResearchEnabled(appSettings.research_enabled ?? DEFAULT_APP_SETTINGS.research_enabled);
      setResearchAutoHeuristic(
        appSettings.research_auto_heuristic_enabled ??
          DEFAULT_APP_SETTINGS.research_auto_heuristic_enabled,
      );
      setResearchMaxSources(
        appSettings.research_max_sources_per_item ??
          DEFAULT_APP_SETTINGS.research_max_sources_per_item,
      );
      setResearchMaxPdfMb(
        appSettings.research_max_pdf_mb ?? DEFAULT_APP_SETTINGS.research_max_pdf_mb,
      );
      setResearchMaxHtmlMb(
        appSettings.research_max_html_mb ?? DEFAULT_APP_SETTINGS.research_max_html_mb,
      );
      setResearchMaxPdfPages(
        appSettings.research_max_pdf_pages ?? DEFAULT_APP_SETTINGS.research_max_pdf_pages,
      );
      setResearchMaxHopsCap(
        appSettings.research_max_hops_cap ?? DEFAULT_APP_SETTINGS.research_max_hops_cap,
      );
      setResearchTimeoutSecs(
        appSettings.research_timeout_seconds ?? DEFAULT_APP_SETTINGS.research_timeout_seconds,
      );
      setCalibrationEnabled(
        appSettings.calibration_enabled ?? DEFAULT_APP_SETTINGS.calibration_enabled,
      );
      setCalibrationMaxExamples(
        appSettings.calibration_max_examples ?? DEFAULT_APP_SETTINGS.calibration_max_examples,
      );
      setDigestHighlightTier(
        appSettings.digest_highlight_tier ?? DEFAULT_APP_SETTINGS.digest_highlight_tier,
      );
      const dMap = appSettings.digest_coverage_model_thresholds ?? {};
      const dKey = Object.keys(dMap)[0] ?? "nomic-embed-text:latest";
      if (dMap[dKey] !== undefined) {
        setDigestThresholdModelKey(dKey);
        setDigestCoverageThreshold(dMap[dKey]);
      }
    }
  }, [appSettings]);

  useEffect(() => {
    if (!profile && cachedInterestProfile) {
      setProfileDraft(cachedInterestProfile.profile_markdown);
    }
  }, [cachedInterestProfile, profile]);

  const loadOnlineCurationData = useCallback(async () => {
    if (!apiClient || !isOnline) return;
    try {
      const [prof, promptList, fbSum] = await Promise.all([
        apiClient.getInterestProfile(),
        apiClient.listPrompts(),
        apiClient.getFeedbackSummary().catch(() => null),
      ]);
      setProfile(prof);
      setProfileDraft(prof.profile_markdown);
      setPrompts(promptList);
      setFeedbackSummary(fbSum);
      const selected = promptList.find((p) => p.name === activePromptName) ?? promptList[0] ?? null;
      if (selected) {
        setPromptDraft(selected.template_text);
        setPromptModelOverride(selected.model_override ?? "");
        setPromptNotes(selected.notes);
      }
    } catch (err) {
      setProfileMsg(err instanceof Error ? err.message : String(err));
    }
  }, [activePromptName, apiClient, isOnline]);

  useEffect(() => {
    void loadOnlineCurationData();
  }, [loadOnlineCurationData]);

  useEffect(() => {
    const selected = prompts.find((p) => p.name === activePromptName);
    if (selected) {
      setPromptDraft(selected.template_text);
      setPromptModelOverride(selected.model_override ?? "");
      setPromptNotes(selected.notes);
      setPromptConflict(null);
      setShowDefaultDiff(false);
    }
    if (apiClient && isOnline) {
      void apiClient
        .listPromptVersions(activePromptName)
        .then(setPromptVersions)
        .catch(() => setPromptVersions([]));
    }
  }, [activePromptName, apiClient, isOnline, prompts]);

  const handleSaveLlmSchedule = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline) return;
    setLlmSchedMsg(null);
    try {
      const res = await apiClient.updateSettings({
        llm_paused: llmPaused,
        llm_quiet_hours_enabled: quietEnabled,
        llm_quiet_hours_start: quietStart,
        llm_quiet_hours_end: quietEnd,
        enrichment_schedule_mode: scheduleMode,
        enrichment_cron_expression: cronExpr.trim(),
        enrichment_window_minutes: windowMins,
        enrichment_timezone: timezone.trim(),
      });
      if (res.llm_unload?.attempted) {
        const unloadedCount = res.llm_unload.unloaded_models.length;
        const errCount = Object.keys(res.llm_unload.errors).length;
        setLlmSchedMsg(
          errCount > 0
            ? `LLM settings saved (unloaded ${unloadedCount} model(s), ${errCount} unload warning(s)).`
            : `LLM settings saved (unloaded ${unloadedCount} model(s) from Ollama VRAM).`,
        );
      } else {
        setLlmSchedMsg("LLM scheduling settings saved.");
      }
      await onSettingsUpdated();
    } catch (err) {
      setLlmSchedMsg(err instanceof Error ? err.message : String(err));
    }
  };

  const submitInterestProfile = async (expectedVersion: number, markdown: string) => {
    if (!apiClient || !isOnline) return;
    setProfileMsg(null);
    try {
      const updated = await apiClient.updateInterestProfile({
        expected_version: expectedVersion,
        profile_markdown: markdown,
      });
      setProfile(updated);
      setProfileDraft(updated.profile_markdown);
      setProfileConflict(null);
      setProfileMsg(`Saved Interest Profile v${updated.version}.`);
      await onSettingsUpdated();
    } catch (err) {
      if (err instanceof ApiHttpError && err.status === 409) {
        const latest = await apiClient.getInterestProfile();
        setProfileConflict({
          serverVersion: latest.version,
          serverMarkdown: latest.profile_markdown,
          draftMarkdown: markdown,
        });
      } else {
        setProfileMsg(err instanceof Error ? err.message : String(err));
      }
    }
  };

  const activePrompt = prompts.find((p) => p.name === activePromptName) ?? null;

  const submitPromptUpdate = async (expectedVersion: number, templateText: string) => {
    if (!apiClient || !isOnline || !activePrompt) return;
    setPromptMsg(null);
    setPromptWarnings([]);
    try {
      const updated = await apiClient.updatePrompt(activePrompt.name, {
        expected_version: expectedVersion,
        template_text: templateText,
        model_override: promptModelOverride.trim() || null,
        notes: promptNotes,
      });
      setPrompts((prev) => prev.map((p) => (p.name === updated.name ? updated : p)));
      setPromptConflict(null);
      setPromptWarnings(updated.warnings ?? []);
      setPromptMsg(`Saved ${updated.name} v${updated.version}.`);
      setPromptVersions(await apiClient.listPromptVersions(updated.name));
    } catch (err) {
      if (err instanceof ApiHttpError && err.status === 409) {
        const freshList = await apiClient.listPrompts();
        const latest = freshList.find((p) => p.name === activePrompt.name);
        if (latest) {
          setPromptConflict({
            serverVersion: latest.version,
            serverText: latest.template_text,
            draftText: templateText,
          });
        }
      } else {
        setPromptMsg(err instanceof Error ? err.message : String(err));
      }
    }
  };

  const handleResetPromptDefault = async () => {
    if (!apiClient || !isOnline || !activePrompt) return;
    setPromptMsg(null);
    try {
      const reset = await apiClient.resetPromptDefault(activePrompt.name);
      setPrompts((prev) => prev.map((p) => (p.name === reset.name ? reset : p)));
      setPromptDraft(reset.template_text);
      setPromptModelOverride(reset.model_override ?? "");
      setPromptNotes(reset.notes);
      setPromptConflict(null);
      setShowDefaultDiff(false);
      setPromptMsg(`Reset ${reset.name} to default v${reset.version}.`);
    } catch (err) {
      setPromptMsg(err instanceof Error ? err.message : String(err));
    }
  };

  const thresholdValidationError = (() => {
    if (!Number.isFinite(borderlineThreshold) || !Number.isFinite(autoMergeThreshold)) {
      return "Thresholds must be valid numbers.";
    }
    if (borderlineThreshold < 0.5 || autoMergeThreshold > 0.99) {
      return "Thresholds must stay within 0.50 to 0.99.";
    }
    if (borderlineThreshold > autoMergeThreshold) {
      return "Borderline threshold must be <= auto-merge threshold.";
    }
    if (
      !Number.isInteger(clusterWindowHours) ||
      clusterWindowHours < 1 ||
      clusterWindowHours > 720
    ) {
      return "Cluster window must be between 1 and 720 hours.";
    }
    return null;
  })();

  const handleSaveClustering = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline || thresholdValidationError) return;
    setClusteringMsg(null);
    try {
      const nextThresholds = { ...(appSettings?.cluster_model_thresholds ?? {}) };
      const trimmedModel = thresholdModelKey.trim();
      if (trimmedModel) {
        nextThresholds[trimmedModel] = {
          auto_merge_threshold: Number(autoMergeThreshold.toFixed(4)),
          borderline_threshold: Number(borderlineThreshold.toFixed(4)),
        };
      }
      await apiClient.updateSettings({
        clustering_enabled: clusteringEnabled,
        cluster_window_hours: clusterWindowHours,
        cluster_borderline_llm_enabled: borderlineLlmEnabled,
        cluster_model_thresholds: nextThresholds,
      });
      setClusteringMsg("Deduplication & clustering settings saved.");
      await onSettingsUpdated();
    } catch (err) {
      setClusteringMsg(err instanceof Error ? err.message : String(err));
    }
  };

  const researchValidationError = (() => {
    if (!Number.isInteger(researchMaxSources) || researchMaxSources < 1 || researchMaxSources > 5) {
      return "Max sources per item must be an integer between 1 and 5.";
    }
    if (!Number.isInteger(researchMaxPdfMb) || researchMaxPdfMb < 1 || researchMaxPdfMb > 50) {
      return "Max PDF size must be an integer between 1 and 50 MB.";
    }
    if (!Number.isInteger(researchMaxHtmlMb) || researchMaxHtmlMb < 1 || researchMaxHtmlMb > 20) {
      return "Max HTML size must be an integer between 1 and 20 MB.";
    }
    if (
      !Number.isInteger(researchMaxPdfPages) ||
      researchMaxPdfPages < 5 ||
      researchMaxPdfPages > 200
    ) {
      return "Max PDF pages must be an integer between 5 and 200.";
    }
    if (!Number.isInteger(researchMaxHopsCap) || researchMaxHopsCap < 1 || researchMaxHopsCap > 2) {
      return "Global max hops cap must be 1 or 2.";
    }
    if (
      !Number.isInteger(researchTimeoutSecs) ||
      researchTimeoutSecs < 5 ||
      researchTimeoutSecs > 120
    ) {
      return "Download stall timeout must be an integer between 5 and 120 seconds.";
    }
    return null;
  })();

  const calibrationValidationError = (() => {
    if (
      !Number.isInteger(calibrationMaxExamples) ||
      calibrationMaxExamples < 0 ||
      calibrationMaxExamples > 12
    ) {
      return "Max calibration examples must be an integer between 0 and 12.";
    }
    return null;
  })();

  const handleSaveCalibration = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline || calibrationValidationError) return;
    setCalibrationMsg(null);
    try {
      await apiClient.updateSettings({
        calibration_enabled: calibrationEnabled,
        calibration_max_examples: calibrationMaxExamples,
      });
      setCalibrationMsg("Feedback calibration settings saved.");
      await onSettingsUpdated();
    } catch (err) {
      setCalibrationMsg(err instanceof Error ? err.message : String(err));
    }
  };

  const handleToggleRecentFeedback = async () => {
    const nextOpen = !recentHistoryOpen;
    setRecentHistoryOpen(nextOpen);
    if (nextOpen && apiClient && isOnline) {
      setRecentFeedbackLoading(true);
      try {
        const res = await apiClient.listFeedback({ limit: 20 });
        setRecentFeedback(res.events);
      } catch {
        setRecentFeedback([]);
      } finally {
        setRecentFeedbackLoading(false);
      }
    }
  };

  const evalCommands: readonly string[] = [
    "smartrss eval export --out eval-dataset.json",
    "smartrss eval run --dataset eval-dataset.json --calibration-mode off --out baseline.json",
    "smartrss eval run --dataset eval-dataset.json --calibration-mode leave_one_out --out calibrated.json",
    "smartrss eval compare baseline.json calibrated.json",
  ];

  const handleCopyEvalCommand = (cmd: string, idx: number) => {
    void navigator.clipboard?.writeText(cmd).then(() => {
      setCopiedCmdIdx(idx);
      window.setTimeout(() => setCopiedCmdIdx((cur) => (cur === idx ? null : cur)), 1800);
    });
  };

  const digestValidationError = (() => {
    if (
      !Number.isInteger(digestHighlightTier) ||
      digestHighlightTier < 1 ||
      digestHighlightTier > 5
    ) {
      return "Highlight tier must be an integer between 1 and 5.";
    }
    if (
      !Number.isFinite(digestCoverageThreshold) ||
      digestCoverageThreshold < 0.5 ||
      digestCoverageThreshold > 0.99
    ) {
      return "Coverage similarity threshold must stay within 0.50 to 0.99.";
    }
    return null;
  })();

  const handleSaveDigestSettings = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline || digestValidationError) return;
    setDigestSettingsMsg(null);
    try {
      const nextThresholds: Record<string, number> = {
        ...(appSettings?.digest_coverage_model_thresholds ?? {}),
      };
      const trimmedModel = digestThresholdModelKey.trim();
      if (trimmedModel) {
        nextThresholds[trimmedModel] = Number(digestCoverageThreshold.toFixed(4));
      }
      await apiClient.updateSettings({
        digest_highlight_tier: digestHighlightTier,
        digest_coverage_model_thresholds: nextThresholds,
      });
      setDigestSettingsMsg("Digest & podcast settings saved.");
      await onSettingsUpdated();
    } catch (err) {
      setDigestSettingsMsg(err instanceof Error ? err.message : String(err));
    }
  };

  const handleSaveResearch = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline || researchValidationError) return;
    setResearchMsg(null);
    try {
      await apiClient.updateSettings({
        research_enabled: researchEnabled,
        research_auto_heuristic_enabled: researchAutoHeuristic,
        research_max_sources_per_item: researchMaxSources,
        research_max_pdf_mb: researchMaxPdfMb,
        research_max_html_mb: researchMaxHtmlMb,
        research_max_pdf_pages: researchMaxPdfPages,
        research_max_hops_cap: researchMaxHopsCap,
        research_timeout_seconds: researchTimeoutSecs,
      });
      setResearchMsg("Mini-research & PDF guardrails saved.");
      await onSettingsUpdated();
    } catch (err) {
      setResearchMsg(err instanceof Error ? err.message : String(err));
    }
  };

  const profileTokens = estimateTokens(profileDraft);
  const promptTokens = estimateTokens(promptDraft);
  const currentProfileVersion = profile?.version ?? cachedInterestProfile?.version ?? 1;

  return (
    <div className="space-y-6">
      {/* LLM Scheduling & Pause Controls */}
      <form
        data-testid="llm-scheduling-form"
        onSubmit={handleSaveLlmSchedule}
        className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold">LLM Enrichment Scheduling &amp; Pause</h2>
            <p className="text-[11px] text-slate-500">
              Pausing stops enrichment immediately and sends an Ollama VRAM unload request. Quiet
              hours and built-in cron windows apply in daemon mode only.
            </p>
          </div>
          {!isOnline && (
            <span className="rounded bg-amber-100 px-2 py-0.5 text-[11px] text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">
              Read-only while detached
            </span>
          )}
        </div>

        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <label className="flex items-center gap-2 font-medium">
            <input
              type="checkbox"
              data-testid="llm-paused-checkbox"
              disabled={!isOnline}
              checked={llmPaused}
              onChange={(e) => setLlmPaused(e.target.checked)}
            />
            Pause LLM Enrichment (frees Ollama VRAM)
          </label>

          <label className="flex items-center gap-2 font-medium">
            <input
              type="checkbox"
              data-testid="llm-quiet-hours-checkbox"
              disabled={!isOnline}
              checked={quietEnabled}
              onChange={(e) => setQuietEnabled(e.target.checked)}
            />
            Quiet Hours (Daemon mode only)
          </label>

          <div className="flex gap-2">
            <div className="flex-1">
              <label className="block font-medium">Quiet Start Hour (0–23)</label>
              <input
                type="number"
                min={0}
                max={23}
                disabled={!isOnline || !quietEnabled}
                value={quietStart}
                onChange={(e) => setQuietStart(Number(e.target.value))}
                className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
              />
            </div>
            <div className="flex-1">
              <label className="block font-medium">Quiet End Hour (0–23)</label>
              <input
                type="number"
                min={0}
                max={23}
                disabled={!isOnline || !quietEnabled}
                value={quietEnd}
                onChange={(e) => setQuietEnd(Number(e.target.value))}
                className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
              />
            </div>
          </div>

          <div>
            <label className="block font-medium">Timezone (IANA)</label>
            <input
              type="text"
              data-testid="llm-timezone-input"
              disabled={!isOnline}
              value={timezone}
              onChange={(e) => setTimezone(e.target.value)}
              placeholder="UTC or America/Denver"
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono dark:border-slate-700 dark:bg-slate-950"
            />
          </div>

          <div>
            <label className="block font-medium">Schedule Mode (Daemon mode only)</label>
            <select
              data-testid="llm-schedule-mode-select"
              disabled={!isOnline}
              value={scheduleMode}
              onChange={(e) => setScheduleMode(e.target.value as "continuous" | "cron_window")}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            >
              <option value="continuous">Continuous</option>
              <option value="cron_window">Cron Window</option>
            </select>
          </div>

          {scheduleMode === "cron_window" && (
            <div className="flex gap-2">
              <div className="flex-1">
                <label className="block font-medium">Cron Expression (5-field)</label>
                <input
                  type="text"
                  data-testid="llm-cron-expr-input"
                  disabled={!isOnline}
                  value={cronExpr}
                  onChange={(e) => setCronExpr(e.target.value)}
                  className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono dark:border-slate-700 dark:bg-slate-950"
                />
              </div>
              <div className="w-28">
                <label className="block font-medium">Window (min)</label>
                <input
                  type="number"
                  min={5}
                  max={1440}
                  disabled={!isOnline}
                  value={windowMins}
                  onChange={(e) => setWindowMins(Number(e.target.value))}
                  className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                />
              </div>
            </div>
          )}
        </div>

        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button
            type="submit"
            data-testid="save-llm-schedule-btn"
            disabled={!isOnline}
            className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
          >
            Save LLM Scheduling
          </button>
          {llmSchedMsg && (
            <span
              role="status"
              data-testid="llm-schedule-status"
              className="text-emerald-700 dark:text-emerald-400"
            >
              {llmSchedMsg}
            </span>
          )}
        </div>
      </form>

      {/* 1e Deduplication & Story Clustering Controls */}
      <form
        data-testid="clustering-settings-form"
        onSubmit={handleSaveClustering}
        className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold">Deduplication &amp; Story Clustering</h2>
            <p className="text-[11px] text-slate-500">
              Groups cross-feed duplicates by canonical URL and local embedding cosine similarity.
            </p>
          </div>
          {!isOnline && (
            <span className="rounded bg-amber-100 px-2 py-0.5 text-[11px] text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">
              Read-only while detached
            </span>
          )}
        </div>

        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <label className="flex items-center gap-2 font-medium">
            <input
              type="checkbox"
              data-testid="clustering-enabled-checkbox"
              disabled={!isOnline}
              checked={clusteringEnabled}
              onChange={(e) => setClusteringEnabled(e.target.checked)}
            />
            Enable Semantic Story Clustering
          </label>

          <label className="flex items-center gap-2 font-medium">
            <input
              type="checkbox"
              data-testid="cluster-borderline-llm-checkbox"
              disabled={!isOnline || !clusteringEnabled}
              checked={borderlineLlmEnabled}
              onChange={(e) => setBorderlineLlmEnabled(e.target.checked)}
            />
            Confirm Borderline Matches with Chat LLM
          </label>

          <div>
            <label className="block font-medium">Clustering Time Window (1–720 hours)</label>
            <input
              type="number"
              min={1}
              max={720}
              data-testid="cluster-window-hours-input"
              disabled={!isOnline}
              value={clusterWindowHours}
              onChange={(e) => setClusterWindowHours(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>

          <div>
            <label className="block font-medium">Threshold Override Model Key</label>
            <input
              type="text"
              data-testid="cluster-threshold-model-input"
              disabled={!isOnline}
              value={thresholdModelKey}
              onChange={(e) => setThresholdModelKey(e.target.value)}
              placeholder="nomic-embed-text:latest"
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono dark:border-slate-700 dark:bg-slate-950"
            />
          </div>

          <div>
            <label className="block font-medium">Borderline Threshold (0.50–0.99)</label>
            <input
              type="number"
              step={0.01}
              min={0.5}
              max={0.99}
              data-testid="cluster-borderline-threshold-input"
              disabled={!isOnline}
              value={borderlineThreshold}
              onChange={(e) => setBorderlineThreshold(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>

          <div>
            <label className="block font-medium">Auto-Merge Threshold (0.50–0.99)</label>
            <input
              type="number"
              step={0.01}
              min={0.5}
              max={0.99}
              data-testid="cluster-auto-merge-threshold-input"
              disabled={!isOnline}
              value={autoMergeThreshold}
              onChange={(e) => setAutoMergeThreshold(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>
        </div>

        {thresholdValidationError && (
          <p
            role="alert"
            data-testid="clustering-threshold-error"
            className="mt-2 text-[11px] font-medium text-rose-600 dark:text-rose-400"
          >
            {thresholdValidationError}
          </p>
        )}

        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button
            type="submit"
            data-testid="save-clustering-settings-btn"
            disabled={!isOnline || Boolean(thresholdValidationError)}
            className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
          >
            Save Clustering Settings
          </button>
          {clusteringMsg && (
            <span
              role="status"
              data-testid="clustering-settings-status"
              className="text-emerald-700 dark:text-emerald-400"
            >
              {clusteringMsg}
            </span>
          )}
        </div>
      </form>

      {/* 1f Mini-Research & PDF Guardrails */}
      <form
        data-testid="research-settings-form"
        onSubmit={handleSaveResearch}
        className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold">Mini-Research &amp; PDF Guardrails</h2>
            <p className="text-[11px] text-slate-500">
              Controls selective primary-source fetching (arXiv, papers, docs, repos) and sandboxed
              PDF extraction limits.
            </p>
          </div>
          {!isOnline && (
            <span className="rounded bg-amber-100 px-2 py-0.5 text-[11px] text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">
              Read-only while detached
            </span>
          )}
        </div>

        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <label className="flex items-center gap-2 font-medium">
            <input
              type="checkbox"
              data-testid="research-enabled-checkbox"
              disabled={!isOnline}
              checked={researchEnabled}
              onChange={(e) => setResearchEnabled(e.target.checked)}
            />
            Enable Mini-Research Globally
          </label>

          <label className="flex items-center gap-2 font-medium">
            <input
              type="checkbox"
              data-testid="research-auto-heuristic-checkbox"
              disabled={!isOnline || !researchEnabled}
              checked={researchAutoHeuristic}
              onChange={(e) => setResearchAutoHeuristic(e.target.checked)}
            />
            Auto-Detect Primary Sources Across All Feeds
          </label>

          <div>
            <label className="block font-medium">Max Sources per Item (1–5)</label>
            <input
              type="number"
              min={1}
              max={5}
              data-testid="research-max-sources-input"
              disabled={!isOnline}
              value={researchMaxSources}
              onChange={(e) => setResearchMaxSources(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>

          <div>
            <label className="block font-medium">Global Max Link Hops Cap (1–2)</label>
            <input
              type="number"
              min={1}
              max={2}
              data-testid="research-max-hops-cap-input"
              disabled={!isOnline}
              value={researchMaxHopsCap}
              onChange={(e) => setResearchMaxHopsCap(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>

          <div>
            <label className="block font-medium">Max PDF Size (1–50 MB)</label>
            <input
              type="number"
              min={1}
              max={50}
              data-testid="research-max-pdf-mb-input"
              disabled={!isOnline}
              value={researchMaxPdfMb}
              onChange={(e) => setResearchMaxPdfMb(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>

          <div>
            <label className="block font-medium">Max HTML Size (1–20 MB)</label>
            <input
              type="number"
              min={1}
              max={20}
              data-testid="research-max-html-mb-input"
              disabled={!isOnline}
              value={researchMaxHtmlMb}
              onChange={(e) => setResearchMaxHtmlMb(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>

          <div>
            <label className="block font-medium">Max PDF Pages Parsed (5–200)</label>
            <input
              type="number"
              min={5}
              max={200}
              data-testid="research-max-pdf-pages-input"
              disabled={!isOnline}
              value={researchMaxPdfPages}
              onChange={(e) => setResearchMaxPdfPages(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>

          <div>
            <label className="block font-medium">Download stall timeout (5–120 seconds)</label>
            <input
              type="number"
              min={5}
              max={120}
              data-testid="research-timeout-seconds-input"
              disabled={!isOnline}
              value={researchTimeoutSecs}
              onChange={(e) => setResearchTimeoutSecs(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
            <p className="mt-1 text-[11px] text-slate-500">
              Aborts if no bytes arrive for this many seconds. Steady downloads remain bounded by
              wall-clock ceilings (60–180 s HTML, up to 180 s PDF, 300 s per item).
            </p>
          </div>
        </div>

        {researchValidationError && (
          <p
            role="alert"
            data-testid="research-settings-error"
            className="mt-2 text-[11px] font-medium text-rose-600 dark:text-rose-400"
          >
            {researchValidationError}
          </p>
        )}

        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button
            type="submit"
            data-testid="save-research-settings-btn"
            disabled={!isOnline || Boolean(researchValidationError)}
            className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
          >
            Save Research Guardrails
          </button>
          {researchMsg && (
            <span
              role="status"
              data-testid="research-settings-status"
              className="text-emerald-700 dark:text-emerald-400"
            >
              {researchMsg}
            </span>
          )}
        </div>
      </form>

      {/* 1g Feedback Calibration & Offline Evaluation (OQ-1) */}
      <form
        data-testid="calibration-settings-card"
        onSubmit={handleSaveCalibration}
        className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold">
                Feedback Calibration &amp; Offline Evaluation
              </h2>
              <span
                data-testid="calibration-status-badge"
                className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${
                  calibrationEnabled
                    ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-900/50 dark:text-emerald-200"
                    : "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
                }`}
              >
                {calibrationEnabled ? "Calibration ON" : "Calibration OFF"}
              </span>
            </div>
            <p className="mt-0.5 text-[11px] text-slate-500">
              Injects up to N recent 👍/👎 ratings as few-shot calibration examples during
              enrichment. Compare impact offline with{" "}
              <code className="font-mono">--calibration-mode off</code> vs{" "}
              <code className="font-mono">leave_one_out</code>.
            </p>
          </div>
          {!isOnline && (
            <span className="rounded bg-amber-100 px-2 py-0.5 text-[11px] text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">
              Read-only while detached
            </span>
          )}
        </div>

        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <label className="flex items-center gap-2 font-medium">
            <input
              type="checkbox"
              data-testid="calibration-enabled-checkbox"
              disabled={!isOnline}
              checked={calibrationEnabled}
              onChange={(e) => setCalibrationEnabled(e.target.checked)}
            />
            Inject explicit feedback examples into LLM prompts
          </label>
          <div>
            <label className="block font-medium">Max Calibration Examples (0–12)</label>
            <input
              type="number"
              min={0}
              max={12}
              data-testid="calibration-max-examples-input"
              disabled={!isOnline || !calibrationEnabled}
              value={calibrationMaxExamples}
              onChange={(e) => setCalibrationMaxExamples(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>
        </div>

        {calibrationValidationError && (
          <p role="alert" className="mt-2 text-[11px] font-medium text-rose-600 dark:text-rose-400">
            {calibrationValidationError}
          </p>
        )}

        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button
            type="submit"
            data-testid="save-calibration-settings-btn"
            disabled={!isOnline || Boolean(calibrationValidationError)}
            className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
          >
            Save Calibration Settings
          </button>
          {calibrationMsg && (
            <span
              role="status"
              data-testid="calibration-settings-status"
              className="text-emerald-700 dark:text-emerald-400"
            >
              {calibrationMsg}
            </span>
          )}
        </div>

        {feedbackSummary && (
          <div
            data-testid="feedback-summary-counts"
            className="mt-3 grid grid-cols-2 gap-2 rounded-md border border-slate-200 bg-slate-50 p-2.5 sm:grid-cols-4 dark:border-slate-800 dark:bg-slate-950/60"
          >
            <div>
              <div className="text-[10px] uppercase text-slate-500">Eval-Ready Items</div>
              <div className="font-mono text-sm font-semibold">
                {feedbackSummary.labeled_items_total}{" "}
                <span className="text-[11px] font-normal text-slate-500">
                  (👍 {feedbackSummary.thumbs_up_items} / 👎 {feedbackSummary.thumbs_down_items})
                </span>
              </div>
            </div>
            <div>
              <div className="text-[10px] uppercase text-slate-500">With Reason</div>
              <div className="font-mono text-sm font-semibold">
                {feedbackSummary.items_with_reason}
              </div>
            </div>
            <div>
              <div className="text-[10px] uppercase text-slate-500">Active Feed Notes</div>
              <div className="font-mono text-sm font-semibold">
                {feedbackSummary.active_feed_instructions}{" "}
                <span className="text-[11px] font-normal text-slate-500">
                  ({feedbackSummary.archived_feed_instructions} archived)
                </span>
              </div>
            </div>
            <div>
              <div className="text-[10px] uppercase text-slate-500">Audit Events</div>
              <div className="font-mono text-sm font-semibold">
                {feedbackSummary.split_cluster_events} split •{" "}
                {feedbackSummary.fetch_pdfs_audit_events} PDF
              </div>
            </div>
          </div>
        )}

        <div className="mt-3 space-y-1.5">
          <div className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">
            Offline A/B Evaluation CLI Commands
          </div>
          {evalCommands.map((cmd, idx) => (
            <div
              key={cmd}
              className="flex items-center justify-between gap-2 rounded border border-slate-200 bg-slate-50 px-2 py-1 font-mono text-[11px] dark:border-slate-800 dark:bg-slate-950"
            >
              <code className="truncate">{cmd}</code>
              <button
                type="button"
                data-testid={`copy-eval-cmd-${idx}`}
                onClick={() => handleCopyEvalCommand(cmd, idx)}
                className="shrink-0 rounded border border-slate-300 bg-white px-2 py-0.5 font-sans text-[10px] font-medium hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:hover:bg-slate-800"
              >
                {copiedCmdIdx === idx ? "Copied" : "Copy"}
              </button>
            </div>
          ))}
        </div>

        <div className="mt-3">
          <button
            type="button"
            data-testid="recent-feedback-history-toggle"
            disabled={!isOnline}
            onClick={() => void handleToggleRecentFeedback()}
            className="text-[11px] font-medium text-sky-700 hover:underline disabled:opacity-40 dark:text-sky-300"
          >
            {recentHistoryOpen ? "▾" : "▸"} Recent Feedback History (last 20)
          </button>
          {recentHistoryOpen && (
            <div
              data-testid="recent-feedback-history-list"
              className="mt-1.5 max-h-56 space-y-1 overflow-y-auto rounded border border-slate-200 bg-slate-50 p-2 dark:border-slate-800 dark:bg-slate-950"
            >
              {recentFeedbackLoading ? (
                <p className="text-[11px] text-slate-500">Loading recent feedback…</p>
              ) : recentFeedback.length === 0 ? (
                <p className="text-[11px] italic text-slate-500">
                  No explicit feedback events recorded yet.
                </p>
              ) : (
                recentFeedback.map((ev) => (
                  <div
                    key={ev.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded bg-white px-2 py-1 text-[11px] dark:bg-slate-900"
                  >
                    <div className="min-w-0 flex-1">
                      <span className="font-mono font-semibold text-sky-800 dark:text-sky-300">
                        {ev.feedback_type}
                      </span>{" "}
                      <span className="font-medium text-slate-700 dark:text-slate-200">
                        {ev.target_title ?? ev.target_id.slice(0, 8)}
                      </span>
                      {ev.reason_text && (
                        <span className="ml-1 text-slate-500">— {ev.reason_text}</span>
                      )}
                    </div>
                    <span className="shrink-0 font-mono text-[10px] text-slate-400">
                      {ev.effective_ts.slice(0, 16).replace("T", " ")}
                    </span>
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      </form>

      {/* 1h Digests & Podcasts Settings */}
      <form
        data-testid="digest-settings-form"
        onSubmit={handleSaveDigestSettings}
        className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold">Digests &amp; Podcasts</h2>
            <p className="text-[11px] text-slate-500">
              Controls the highlight filter tier for digest newsletters/podcasts and per-model
              cosine thresholds for &ldquo;Also in your feeds&rdquo; matching.
            </p>
          </div>
          {!isOnline && (
            <span className="rounded bg-amber-100 px-2 py-0.5 text-[11px] text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">
              Read-only while detached
            </span>
          )}
        </div>

        <div className="mt-3 grid gap-3 sm:grid-cols-3">
          <div>
            <label className="block font-medium">Highlight Tier Threshold (1–5)</label>
            <input
              type="number"
              min={1}
              max={5}
              data-testid="digest-highlight-tier-input"
              disabled={!isOnline}
              value={digestHighlightTier}
              onChange={(e) => setDigestHighlightTier(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>
          <div>
            <label className="block font-medium">Coverage Override Model Key</label>
            <input
              type="text"
              data-testid="digest-coverage-model-input"
              disabled={!isOnline}
              value={digestThresholdModelKey}
              onChange={(e) => setDigestThresholdModelKey(e.target.value)}
              placeholder="nomic-embed-text:latest"
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono dark:border-slate-700 dark:bg-slate-950"
            />
          </div>
          <div>
            <label className="block font-medium">Coverage Cosine Threshold (0.50–0.99)</label>
            <input
              type="number"
              step={0.01}
              min={0.5}
              max={0.99}
              data-testid="digest-coverage-threshold-input"
              disabled={!isOnline}
              value={digestCoverageThreshold}
              onChange={(e) => setDigestCoverageThreshold(Number(e.target.value))}
              className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>
        </div>

        {digestValidationError && (
          <p
            role="alert"
            data-testid="digest-settings-error"
            className="mt-2 text-[11px] font-medium text-rose-600 dark:text-rose-400"
          >
            {digestValidationError}
          </p>
        )}

        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button
            type="submit"
            data-testid="save-digest-settings-btn"
            disabled={!isOnline || Boolean(digestValidationError)}
            className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
          >
            Save Digest Settings
          </button>
          {digestSettingsMsg && (
            <span
              role="status"
              data-testid="digest-settings-status"
              className="text-emerald-700 dark:text-emerald-400"
            >
              {digestSettingsMsg}
            </span>
          )}
        </div>
      </form>

      {/* Global Interest Profile Editor */}
      <div
        data-testid="interest-profile-section"
        className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold">
              Global Interest Profile (v{currentProfileVersion})
            </h2>
            <p className="text-[11px] text-slate-500">
              Baseline curation priorities across all feeds. Online-only editing; cached locally for
              detached viewing.
            </p>
          </div>
          <span
            data-testid="interest-profile-token-count"
            className={`font-mono text-[11px] ${
              profileTokens > INTEREST_PROFILE_BUDGET
                ? "font-semibold text-amber-700 dark:text-amber-400"
                : "text-slate-500"
            }`}
          >
            ~{profileTokens} / {INTEREST_PROFILE_BUDGET} tokens
          </span>
        </div>

        <textarea
          data-testid="interest-profile-textarea"
          rows={7}
          disabled={!isOnline}
          value={profileDraft}
          onChange={(e) => setProfileDraft(e.target.value)}
          className="mt-2 w-full rounded border border-slate-300 bg-white p-2 font-mono text-xs disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950"
        />

        {profileTokens > INTEREST_PROFILE_BUDGET && (
          <p
            data-testid="interest-profile-budget-warning"
            className="mt-1 text-[11px] text-amber-700 dark:text-amber-400"
          >
            Exceeds {INTEREST_PROFILE_BUDGET}-token budget: only the first ~
            {INTEREST_PROFILE_BUDGET} tokens are sent to the LLM.
          </p>
        )}

        {profileConflict && (
          <div
            data-testid="interest-profile-conflict"
            className="mt-2 rounded-md border border-amber-300 bg-amber-50 p-3 dark:border-amber-800 dark:bg-amber-950/50"
          >
            <p className="font-semibold text-amber-900 dark:text-amber-200">
              Version Conflict (HTTP 409): server is now at v{profileConflict.serverVersion}
            </p>
            <div className="mt-2 grid gap-2 md:grid-cols-2">
              <pre className="whitespace-pre-wrap rounded bg-white p-2 dark:bg-slate-900">
                {profileConflict.serverMarkdown}
              </pre>
              <pre className="whitespace-pre-wrap rounded bg-white p-2 dark:bg-slate-900">
                {profileConflict.draftMarkdown}
              </pre>
            </div>
            <div className="mt-2 flex gap-2">
              <button
                type="button"
                data-testid="profile-conflict-overwrite-btn"
                onClick={() =>
                  void submitInterestProfile(
                    profileConflict.serverVersion,
                    profileConflict.draftMarkdown,
                  )
                }
                className="rounded bg-amber-700 px-2.5 py-1 font-medium text-white"
              >
                Overwrite with mine
              </button>
              <button
                type="button"
                data-testid="profile-conflict-reload-btn"
                onClick={() => {
                  setProfile((prev) =>
                    prev
                      ? {
                          ...prev,
                          version: profileConflict.serverVersion,
                          profile_markdown: profileConflict.serverMarkdown,
                        }
                      : null,
                  );
                  setProfileDraft(profileConflict.serverMarkdown);
                  setProfileConflict(null);
                }}
                className="rounded border border-amber-400 px-2.5 py-1 font-medium"
              >
                Reload server version
              </button>
            </div>
          </div>
        )}

        <div className="mt-2 flex flex-wrap items-center gap-3">
          <button
            type="button"
            data-testid="save-interest-profile-btn"
            disabled={!isOnline}
            onClick={() => void submitInterestProfile(currentProfileVersion, profileDraft)}
            className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
          >
            Save Interest Profile
          </button>
          {profileMsg && (
            <span data-testid="interest-profile-status" className="text-sky-700 dark:text-sky-300">
              {profileMsg}
            </span>
          )}
        </div>
      </div>

      {/* Prompt Templates Editor (Online-Only) */}
      <div
        data-testid="prompt-templates-section"
        className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold">Prompt Templates (Online-Only)</h2>
            <p className="text-[11px] text-slate-500">
              Code-enforced XML fences and safety framing are always applied automatically.
            </p>
          </div>
          <div className="flex gap-1">
            {(["enrichment_system", "enrichment_user"] as const).map((name) => (
              <button
                key={name}
                type="button"
                data-testid={`prompt-tab-${name}`}
                onClick={() => setActivePromptName(name)}
                className={`rounded px-2.5 py-1 font-medium ${
                  activePromptName === name
                    ? "bg-sky-600 text-white"
                    : "border border-slate-300 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
                }`}
              >
                {name}
              </button>
            ))}
          </div>
        </div>

        {!isOnline ? (
          <p className="mt-3 text-slate-500">
            Connect to home LAN to view or edit prompt templates.
          </p>
        ) : activePrompt ? (
          <div className="mt-3 space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span className="font-mono font-semibold">
                  v{activePrompt.version} ({activePrompt.origin})
                </span>
                {promptVersions.length > 0 && (
                  <select
                    aria-label="Inspect prompt version history"
                    defaultValue=""
                    onChange={(e) => {
                      const ver = promptVersions.find((v) => String(v.version) === e.target.value);
                      if (ver) {
                        setPromptDraft(ver.template_text);
                        setPromptModelOverride(ver.model_override ?? "");
                        setPromptNotes(ver.notes);
                      }
                    }}
                    className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] dark:border-slate-700 dark:bg-slate-950"
                  >
                    <option value="">Load version into editor…</option>
                    {promptVersions.map((v) => (
                      <option key={v.id} value={String(v.version)}>
                        v{v.version} ({v.origin}
                        {v.is_active ? ", active" : ""})
                      </option>
                    ))}
                  </select>
                )}
              </div>
              <span
                data-testid="prompt-token-count"
                className={`font-mono text-[11px] ${
                  activePrompt.name === "enrichment_system" && promptTokens > SYSTEM_PROMPT_HARD_CAP
                    ? "font-semibold text-rose-600 dark:text-rose-400"
                    : "text-slate-500"
                }`}
              >
                ~{promptTokens} / {activePrompt.budget_tokens} tokens
                {activePrompt.name === "enrichment_system" ? " (hard cap)" : ""}
              </span>
            </div>

            {activePrompt.has_newer_default && (
              <div
                data-testid="prompt-newer-default-banner"
                className="rounded-md border border-sky-200 bg-sky-50 p-2.5 text-sky-900 dark:border-sky-900 dark:bg-sky-950/40 dark:text-sky-200"
              >
                <div className="flex items-center justify-between gap-2">
                  <span>
                    A newer default template (v{activePrompt.latest_default_version}) is available.
                    Your custom edits were preserved.
                  </span>
                  <button
                    type="button"
                    onClick={() => setShowDefaultDiff((v) => !v)}
                    className="rounded border border-sky-400 px-2 py-0.5 font-medium"
                  >
                    {showDefaultDiff ? "Hide updated default" : "View updated default"}
                  </button>
                </div>
                {showDefaultDiff && activePrompt.latest_default_template_text && (
                  <pre className="mt-2 whitespace-pre-wrap rounded bg-white p-2 font-mono text-[11px] text-slate-800 dark:bg-slate-950 dark:text-slate-200">
                    {activePrompt.latest_default_template_text}
                  </pre>
                )}
              </div>
            )}

            <textarea
              data-testid="prompt-template-textarea"
              rows={8}
              value={promptDraft}
              onChange={(e) => setPromptDraft(e.target.value)}
              className="w-full rounded border border-slate-300 bg-white p-2 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
            />

            <div className="grid gap-2 sm:grid-cols-2">
              <div>
                <label className="block font-medium">Optional Model Override</label>
                <input
                  type="text"
                  data-testid="prompt-model-override-input"
                  value={promptModelOverride}
                  onChange={(e) => setPromptModelOverride(e.target.value)}
                  placeholder="Leave blank to use LLM_CHAT_MODEL"
                  className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono dark:border-slate-700 dark:bg-slate-950"
                />
              </div>
              <div>
                <label className="block font-medium">Notes</label>
                <input
                  type="text"
                  value={promptNotes}
                  onChange={(e) => setPromptNotes(e.target.value)}
                  placeholder="Optional change description"
                  className="mt-1 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                />
              </div>
            </div>

            {promptWarnings.length > 0 && (
              <div
                data-testid="prompt-warnings"
                className="rounded border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
              >
                {promptWarnings.map((w, i) => (
                  <p key={i}>{w}</p>
                ))}
              </div>
            )}

            {promptConflict && (
              <div
                data-testid="prompt-conflict-dialog"
                className="rounded-md border border-amber-300 bg-amber-50 p-3 dark:border-amber-800 dark:bg-amber-950/50"
              >
                <p className="font-semibold text-amber-900 dark:text-amber-200">
                  Prompt Version Conflict (HTTP 409): server is at v{promptConflict.serverVersion}
                </p>
                <div className="mt-2 flex gap-2">
                  <button
                    type="button"
                    data-testid="prompt-conflict-overwrite-btn"
                    onClick={() =>
                      void submitPromptUpdate(
                        promptConflict.serverVersion,
                        promptConflict.draftText,
                      )
                    }
                    className="rounded bg-amber-700 px-2.5 py-1 font-medium text-white"
                  >
                    Overwrite with mine
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setPromptDraft(promptConflict.serverText);
                      setPromptConflict(null);
                      void loadOnlineCurationData();
                    }}
                    className="rounded border border-amber-400 px-2.5 py-1 font-medium"
                  >
                    Reload server version
                  </button>
                </div>
              </div>
            )}

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                data-testid="save-prompt-btn"
                onClick={() => void submitPromptUpdate(activePrompt.version, promptDraft)}
                className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700"
              >
                Save Prompt
              </button>
              <button
                type="button"
                data-testid="reset-prompt-default-btn"
                onClick={() => void handleResetPromptDefault()}
                className="rounded border border-slate-300 px-3 py-1.5 font-medium hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
              >
                Reset to Default
              </button>
              {promptMsg && (
                <span data-testid="prompt-status" className="text-sky-700 dark:text-sky-300">
                  {promptMsg}
                </span>
              )}
            </div>
          </div>
        ) : (
          <p className="mt-2 text-slate-500">Loading prompts…</p>
        )}
      </div>
    </div>
  );
}
