import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import type { SmartRSSApiClient } from "../../api/client";
import { DEFAULT_APP_SETTINGS } from "../../api/normalize";
import type { AppSettingsUpdateRequest, EffectiveAudioConfigEntryDTO } from "../../types/api";
import type { SyncAppSettingsDTO } from "../../types/sync";

function ProvenancePill({ entry }: { entry?: EffectiveAudioConfigEntryDTO }) {
  if (!entry) return null;
  const cls =
    entry.source === "env_ceiling"
      ? "bg-amber-100 text-amber-900 dark:bg-amber-900/50 dark:text-amber-200"
      : entry.source === "app_setting"
        ? "bg-sky-100 text-sky-900 dark:bg-sky-900/50 dark:text-sky-200"
        : entry.source === "env"
          ? "bg-indigo-100 text-indigo-900 dark:bg-indigo-900/50 dark:text-indigo-200"
          : "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-400";
  return (
    <span className="inline-flex items-center gap-1">
      <span
        data-testid={`audio-provenance-${entry.key}`}
        className={`rounded px-1.5 py-0.5 font-mono text-[10px] font-medium ${cls}`}
      >
        {entry.source}
      </span>
      {entry.ceiling != null && entry.ceiling_env && (
        <span className="font-mono text-[10px] text-slate-500">
          max {entry.ceiling} ({entry.ceiling_env})
        </span>
      )}
    </span>
  );
}

export function AudioSettingsPanel({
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
  const [effectiveEntries, setEffectiveEntries] = useState<EffectiveAudioConfigEntryDTO[]>([]);
  const [audioEnabled, setAudioEnabled] = useState(
    appSettings?.audio_enabled ?? DEFAULT_APP_SETTINGS.audio_enabled,
  );
  const [preferPublisher, setPreferPublisher] = useState(
    appSettings?.audio_prefer_publisher_transcript ??
      DEFAULT_APP_SETTINGS.audio_prefer_publisher_transcript,
  );
  const [pubMinWords, setPubMinWords] = useState(
    appSettings?.audio_publisher_transcript_min_words ??
      DEFAULT_APP_SETTINGS.audio_publisher_transcript_min_words,
  );
  const [defaultLang, setDefaultLang] = useState(
    appSettings?.audio_default_language ?? DEFAULT_APP_SETTINGS.audio_default_language,
  );
  const [vadEnabled, setVadEnabled] = useState(
    appSettings?.audio_vad_enabled ?? DEFAULT_APP_SETTINGS.audio_vad_enabled,
  );
  const [retentionDays, setRetentionDays] = useState(
    appSettings?.audio_retention_days ?? DEFAULT_APP_SETTINGS.audio_retention_days,
  );
  const [cacheMaxGb, setCacheMaxGb] = useState(
    appSettings?.audio_cache_max_gb ?? DEFAULT_APP_SETTINGS.audio_cache_max_gb,
  );
  const [freeFloorGb, setFreeFloorGb] = useState(
    appSettings?.audio_free_space_floor_gb ?? DEFAULT_APP_SETTINGS.audio_free_space_floor_gb,
  );
  const [maxFileMb, setMaxFileMb] = useState(
    appSettings?.audio_max_file_mb ?? DEFAULT_APP_SETTINGS.audio_max_file_mb,
  );
  const [maxDurationMin, setMaxDurationMin] = useState(
    appSettings?.audio_max_duration_minutes ?? DEFAULT_APP_SETTINGS.audio_max_duration_minutes,
  );
  const [stallSecs, setStallSecs] = useState(
    appSettings?.audio_download_stall_seconds ?? DEFAULT_APP_SETTINGS.audio_download_stall_seconds,
  );
  const [wallSecs, setWallSecs] = useState(
    appSettings?.audio_download_wall_seconds ?? DEFAULT_APP_SETTINGS.audio_download_wall_seconds,
  );
  const [transcribeWallSecs, setTranscribeWallSecs] = useState(
    appSettings?.audio_transcribe_wall_seconds ??
      DEFAULT_APP_SETTINGS.audio_transcribe_wall_seconds,
  );
  const [windowPadSecs, setWindowPadSecs] = useState(
    appSettings?.audio_transcript_window_pad_seconds ??
      DEFAULT_APP_SETTINGS.audio_transcript_window_pad_seconds,
  );
  const [windowMaxWords, setWindowMaxWords] = useState(
    appSettings?.audio_transcript_window_max_words ??
      DEFAULT_APP_SETTINGS.audio_transcript_window_max_words,
  );
  const [maxSegments, setMaxSegments] = useState(
    appSettings?.audio_transcript_max_segments ??
      DEFAULT_APP_SETTINGS.audio_transcript_max_segments,
  );
  const [maxChars, setMaxChars] = useState(
    appSettings?.audio_transcript_max_chars ?? DEFAULT_APP_SETTINGS.audio_transcript_max_chars,
  );
  const [prefixesText, setPrefixesText] = useState(
    (appSettings?.audio_analytics_prefixes ?? DEFAULT_APP_SETTINGS.audio_analytics_prefixes).join(
      ", ",
    ),
  );
  const [digestTranscriptTiers, setDigestTranscriptTiers] = useState(
    appSettings?.digest_transcript_tiers ?? DEFAULT_APP_SETTINGS.digest_transcript_tiers,
  );

  const [saving, setSaving] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const dirtyRef = useRef(false);

  const syncFromSettings = useCallback((s: SyncAppSettingsDTO) => {
    setAudioEnabled(s.audio_enabled ?? DEFAULT_APP_SETTINGS.audio_enabled);
    setPreferPublisher(
      s.audio_prefer_publisher_transcript ?? DEFAULT_APP_SETTINGS.audio_prefer_publisher_transcript,
    );
    setPubMinWords(
      s.audio_publisher_transcript_min_words ??
        DEFAULT_APP_SETTINGS.audio_publisher_transcript_min_words,
    );
    setDefaultLang(s.audio_default_language ?? DEFAULT_APP_SETTINGS.audio_default_language);
    setVadEnabled(s.audio_vad_enabled ?? DEFAULT_APP_SETTINGS.audio_vad_enabled);
    setRetentionDays(s.audio_retention_days ?? DEFAULT_APP_SETTINGS.audio_retention_days);
    setCacheMaxGb(s.audio_cache_max_gb ?? DEFAULT_APP_SETTINGS.audio_cache_max_gb);
    setFreeFloorGb(s.audio_free_space_floor_gb ?? DEFAULT_APP_SETTINGS.audio_free_space_floor_gb);
    setMaxFileMb(s.audio_max_file_mb ?? DEFAULT_APP_SETTINGS.audio_max_file_mb);
    setMaxDurationMin(
      s.audio_max_duration_minutes ?? DEFAULT_APP_SETTINGS.audio_max_duration_minutes,
    );
    setStallSecs(
      s.audio_download_stall_seconds ?? DEFAULT_APP_SETTINGS.audio_download_stall_seconds,
    );
    setWallSecs(s.audio_download_wall_seconds ?? DEFAULT_APP_SETTINGS.audio_download_wall_seconds);
    setTranscribeWallSecs(
      s.audio_transcribe_wall_seconds ?? DEFAULT_APP_SETTINGS.audio_transcribe_wall_seconds,
    );
    setWindowPadSecs(
      s.audio_transcript_window_pad_seconds ??
        DEFAULT_APP_SETTINGS.audio_transcript_window_pad_seconds,
    );
    setWindowMaxWords(
      s.audio_transcript_window_max_words ?? DEFAULT_APP_SETTINGS.audio_transcript_window_max_words,
    );
    setMaxSegments(
      s.audio_transcript_max_segments ?? DEFAULT_APP_SETTINGS.audio_transcript_max_segments,
    );
    setMaxChars(s.audio_transcript_max_chars ?? DEFAULT_APP_SETTINGS.audio_transcript_max_chars);
    setPrefixesText(
      (s.audio_analytics_prefixes ?? DEFAULT_APP_SETTINGS.audio_analytics_prefixes).join(", "),
    );
    setDigestTranscriptTiers(
      s.digest_transcript_tiers ?? DEFAULT_APP_SETTINGS.digest_transcript_tiers,
    );
  }, []);

  useEffect(() => {
    if (appSettings && !dirtyRef.current) {
      syncFromSettings(appSettings);
    }
  }, [appSettings, syncFromSettings]);

  const loadEffective = useCallback(async () => {
    if (!apiClient || !isOnline) return;
    try {
      const res = await apiClient.getSettings();
      setEffectiveEntries(res.effective_audio_config ?? []);
      if (!dirtyRef.current) {
        syncFromSettings(res);
      }
    } catch {
      // Non-fatal fallback to synced appSettings
    }
  }, [apiClient, isOnline, syncFromSettings]);

  useEffect(() => {
    void loadEffective();
  }, [loadEffective]);

  const entryByKey = useMemo(() => {
    const m = new Map<string, EffectiveAudioConfigEntryDTO>();
    for (const e of effectiveEntries) {
      m.set(e.key, e);
    }
    return m;
  }, [effectiveEntries]);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline) return;
    setSaving(true);
    setStatusMsg(null);
    setErrorMsg(null);
    const prefixes = prefixesText
      .split(",")
      .map((s) => s.trim())
      .filter((s) => s.length > 0);
    const body: AppSettingsUpdateRequest = {
      audio_enabled: audioEnabled,
      audio_prefer_publisher_transcript: preferPublisher,
      audio_publisher_transcript_min_words: pubMinWords,
      audio_default_language: defaultLang.trim(),
      audio_vad_enabled: vadEnabled,
      audio_retention_days: retentionDays,
      audio_cache_max_gb: cacheMaxGb,
      audio_free_space_floor_gb: freeFloorGb,
      audio_max_file_mb: maxFileMb,
      audio_max_duration_minutes: maxDurationMin,
      audio_download_stall_seconds: stallSecs,
      audio_download_wall_seconds: wallSecs,
      audio_transcribe_wall_seconds: transcribeWallSecs,
      audio_transcript_window_pad_seconds: windowPadSecs,
      audio_transcript_window_max_words: windowMaxWords,
      audio_transcript_max_segments: maxSegments,
      audio_transcript_max_chars: maxChars,
      audio_analytics_prefixes: prefixes,
      digest_transcript_tiers: digestTranscriptTiers,
    };
    try {
      const updated = await apiClient.updateSettings(body);
      dirtyRef.current = false;
      setEffectiveEntries(updated.effective_audio_config ?? []);
      setStatusMsg("Audio & transcript settings saved.");
      await onSettingsUpdated();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <form
      onSubmit={handleSubmit}
      onChange={() => {
        dirtyRef.current = true;
      }}
      data-testid="audio-settings-panel"
      className="space-y-4 rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold">Audio &amp; Transcripts (Online-Only)</h2>
          <p className="text-[11px] text-slate-500">
            Configure on-demand podcast transcription, publisher transcripts, audio cache limits,
            and digest grounding. Operator Level-1 ceilings in{" "}
            <code className="font-mono">.env</code> cannot be exceeded.
          </p>
        </div>
      </div>

      <div className="grid gap-3 md:grid-cols-2">
        <label className="flex items-center justify-between gap-2 rounded border border-slate-200 px-3 py-2 dark:border-slate-800">
          <span className="font-medium">Enable audio transcription</span>
          <span className="flex items-center gap-2">
            <ProvenancePill entry={entryByKey.get("audio_enabled")} />
            <input
              type="checkbox"
              data-testid="audio-setting-audio_enabled"
              disabled={!isOnline}
              checked={audioEnabled}
              onChange={(e) => setAudioEnabled(e.target.checked)}
            />
          </span>
        </label>

        <label className="flex items-center justify-between gap-2 rounded border border-slate-200 px-3 py-2 dark:border-slate-800">
          <span className="font-medium">Prefer publisher show-note transcripts</span>
          <span className="flex items-center gap-2">
            <ProvenancePill entry={entryByKey.get("audio_prefer_publisher_transcript")} />
            <input
              type="checkbox"
              data-testid="audio-setting-audio_prefer_publisher_transcript"
              disabled={!isOnline}
              checked={preferPublisher}
              onChange={(e) => setPreferPublisher(e.target.checked)}
            />
          </span>
        </label>

        <label className="flex items-center justify-between gap-2 rounded border border-slate-200 px-3 py-2 dark:border-slate-800">
          <span className="font-medium">Enable Silero VAD pre-filtering</span>
          <span className="flex items-center gap-2">
            <ProvenancePill entry={entryByKey.get("audio_vad_enabled")} />
            <input
              type="checkbox"
              data-testid="audio-setting-audio_vad_enabled"
              disabled={!isOnline}
              checked={vadEnabled}
              onChange={(e) => setVadEnabled(e.target.checked)}
            />
          </span>
        </label>

        <div className="rounded border border-slate-200 px-3 py-2 dark:border-slate-800">
          <label className="flex items-center justify-between gap-2">
            <span className="font-medium">Allow transcripts to update digest entry tiers</span>
            <span className="flex items-center gap-2">
              <ProvenancePill entry={entryByKey.get("digest_transcript_tiers")} />
              <input
                type="checkbox"
                data-testid="audio-setting-digest_transcript_tiers"
                disabled={!isOnline}
                checked={digestTranscriptTiers}
                onChange={(e) => setDigestTranscriptTiers(e.target.checked)}
              />
            </span>
          </label>
          <p className="mt-1 text-[10px] text-slate-500">
            Default off (tier lock). Evaluate tier shift first with{" "}
            <code className="font-mono">smartrss eval digest-run</code>.
          </p>
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Default Language (ISO-639-1 or auto)</label>
            <ProvenancePill entry={entryByKey.get("audio_default_language")} />
          </div>
          <input
            type="text"
            data-testid="audio-setting-audio_default_language"
            disabled={!isOnline}
            value={defaultLang}
            onChange={(e) => setDefaultLang(e.target.value)}
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Max Audio File Size (MB)</label>
            <ProvenancePill entry={entryByKey.get("audio_max_file_mb")} />
          </div>
          <input
            type="number"
            data-testid="audio-setting-audio_max_file_mb"
            disabled={!isOnline}
            value={maxFileMb}
            onChange={(e) => setMaxFileMb(Number(e.target.value))}
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Max Episode Duration (minutes)</label>
            <ProvenancePill entry={entryByKey.get("audio_max_duration_minutes")} />
          </div>
          <input
            type="number"
            data-testid="audio-setting-audio_max_duration_minutes"
            disabled={!isOnline}
            value={maxDurationMin}
            onChange={(e) => setMaxDurationMin(Number(e.target.value))}
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">
              Audio Cache Retention (days; 0 = delete after transcribe)
            </label>
            <ProvenancePill entry={entryByKey.get("audio_retention_days")} />
          </div>
          <input
            type="number"
            data-testid="audio-setting-audio_retention_days"
            disabled={!isOnline}
            value={retentionDays}
            onChange={(e) => setRetentionDays(Number(e.target.value))}
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Audio Cache Max Size (GB)</label>
            <ProvenancePill entry={entryByKey.get("audio_cache_max_gb")} />
          </div>
          <input
            type="number"
            data-testid="audio-setting-audio_cache_max_gb"
            disabled={!isOnline}
            value={cacheMaxGb}
            onChange={(e) => setCacheMaxGb(Number(e.target.value))}
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Free Disk Space Floor (GB)</label>
            <ProvenancePill entry={entryByKey.get("audio_free_space_floor_gb")} />
          </div>
          <input
            type="number"
            data-testid="audio-setting-audio_free_space_floor_gb"
            disabled={!isOnline}
            value={freeFloorGb}
            onChange={(e) => setFreeFloorGb(Number(e.target.value))}
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Publisher Transcript Min Words</label>
            <ProvenancePill entry={entryByKey.get("audio_publisher_transcript_min_words")} />
          </div>
          <input
            type="number"
            data-testid="audio-setting-audio_publisher_transcript_min_words"
            disabled={!isOnline}
            value={pubMinWords}
            onChange={(e) => setPubMinWords(Number(e.target.value))}
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Transcribe Wall Timeout (seconds)</label>
            <ProvenancePill entry={entryByKey.get("audio_transcribe_wall_seconds")} />
          </div>
          <input
            type="number"
            data-testid="audio-setting-audio_transcribe_wall_seconds"
            disabled={!isOnline}
            value={transcribeWallSecs}
            onChange={(e) => setTranscribeWallSecs(Number(e.target.value))}
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
          />
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Download Stall / Wall Timeouts (s)</label>
            <ProvenancePill entry={entryByKey.get("audio_download_wall_seconds")} />
          </div>
          <div className="mt-1 grid grid-cols-2 gap-2">
            <input
              type="number"
              aria-label="Download stall seconds"
              data-testid="audio-setting-audio_download_stall_seconds"
              disabled={!isOnline}
              value={stallSecs}
              onChange={(e) => setStallSecs(Number(e.target.value))}
              className="rounded border border-slate-300 bg-white px-2 py-1.5 dark:border-slate-700 dark:bg-slate-950"
            />
            <input
              type="number"
              aria-label="Download wall seconds"
              data-testid="audio-setting-audio_download_wall_seconds"
              disabled={!isOnline}
              value={wallSecs}
              onChange={(e) => setWallSecs(Number(e.target.value))}
              className="rounded border border-slate-300 bg-white px-2 py-1.5 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Digest Window Pad (s) / Max Words</label>
            <ProvenancePill entry={entryByKey.get("audio_transcript_window_max_words")} />
          </div>
          <div className="mt-1 grid grid-cols-2 gap-2">
            <input
              type="number"
              aria-label="Transcript window pad seconds"
              data-testid="audio-setting-audio_transcript_window_pad_seconds"
              disabled={!isOnline}
              value={windowPadSecs}
              onChange={(e) => setWindowPadSecs(Number(e.target.value))}
              className="rounded border border-slate-300 bg-white px-2 py-1.5 dark:border-slate-700 dark:bg-slate-950"
            />
            <input
              type="number"
              aria-label="Transcript window max words"
              data-testid="audio-setting-audio_transcript_window_max_words"
              disabled={!isOnline}
              value={windowMaxWords}
              onChange={(e) => setWindowMaxWords(Number(e.target.value))}
              className="rounded border border-slate-300 bg-white px-2 py-1.5 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>
        </div>

        <div>
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">Transcript Max Segments / Max Chars</label>
            <ProvenancePill entry={entryByKey.get("audio_transcript_max_segments")} />
          </div>
          <div className="mt-1 grid grid-cols-2 gap-2">
            <input
              type="number"
              aria-label="Transcript max segments"
              data-testid="audio-setting-audio_transcript_max_segments"
              disabled={!isOnline}
              value={maxSegments}
              onChange={(e) => setMaxSegments(Number(e.target.value))}
              className="rounded border border-slate-300 bg-white px-2 py-1.5 dark:border-slate-700 dark:bg-slate-950"
            />
            <input
              type="number"
              aria-label="Transcript max chars"
              data-testid="audio-setting-audio_transcript_max_chars"
              disabled={!isOnline}
              value={maxChars}
              onChange={(e) => setMaxChars(Number(e.target.value))}
              className="rounded border border-slate-300 bg-white px-2 py-1.5 dark:border-slate-700 dark:bg-slate-950"
            />
          </div>
        </div>

        <div className="md:col-span-2">
          <div className="flex items-center justify-between gap-1">
            <label className="font-medium">
              Analytics Redirect Prefixes to Strip (comma-separated)
            </label>
            <ProvenancePill entry={entryByKey.get("audio_analytics_prefixes")} />
          </div>
          <input
            type="text"
            data-testid="audio-setting-audio_analytics_prefixes"
            disabled={!isOnline}
            value={prefixesText}
            onChange={(e) => setPrefixesText(e.target.value)}
            className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] dark:border-slate-700 dark:bg-slate-950"
          />
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <button
          type="submit"
          data-testid="save-audio-settings-btn"
          disabled={!isOnline || saving}
          className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
        >
          {saving ? "Saving…" : "Save Audio Settings"}
        </button>
        {statusMsg && (
          <span
            role="status"
            data-testid="audio-settings-status"
            className="text-emerald-700 dark:text-emerald-400"
          >
            {statusMsg}
          </span>
        )}
        {errorMsg && (
          <span
            role="alert"
            data-testid="audio-settings-error"
            className="text-rose-600 dark:text-rose-400"
          >
            {errorMsg}
          </span>
        )}
      </div>
    </form>
  );
}
