import { useEffect, useMemo, useState, type ChangeEvent, type FormEvent } from "react";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import {
  estimateEffectiveFeedInstructionsTokens,
  FEED_INSTRUCTIONS_BUDGET_TOKENS,
  MAX_ACTIVE_FEED_INSTRUCTIONS,
} from "../../api/normalize";
import type {
  DiscoveredFeedCandidateDTO,
  FeedInstructionDetailDTO,
  FeedResponse,
  FeedUpdateRequest,
  OpmlImportResponse,
} from "../../types/api";
import type {
  AudioPolicyMode,
  FeedContentKind,
  FeedMutableField,
  SyncAppSettingsDTO,
  SyncCategoryDTO,
  SyncFeedDTO,
} from "../../types/sync";
import { describeDeferredPoll, formatRelativePollTime } from "./feedSchedule";
import { cleanPastedFeedUrl } from "./feedUrlInput";

const FEED_INSTRUCTIONS_BUDGET = FEED_INSTRUCTIONS_BUDGET_TOKENS;

function looksLikeBareSiteUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    const path = parsed.pathname.toLowerCase();
    return path === "" || path === "/";
  } catch {
    return false;
  }
}

export function FeedManagerView({
  isOnline,
  apiClient,
  categories,
  feeds,
  appSettings,
  onAddFeedNote,
  onArchiveFeedNote,
  onMutateFeedField,
  onSyncAfterOnlineWrite,
}: {
  isOnline: boolean;
  apiClient: SmartRSSApiClient | null;
  categories: readonly SyncCategoryDTO[];
  feeds: readonly SyncFeedDTO[];
  appSettings?: SyncAppSettingsDTO | null;
  onAddFeedNote?: (feed: SyncFeedDTO, reasonText: string) => void;
  onArchiveFeedNote?: (feed: SyncFeedDTO, noteId: string) => void;
  onMutateFeedField?: (
    feed: SyncFeedDTO,
    field: FeedMutableField,
    value: string | number | boolean | null,
  ) => void;
  onSyncAfterOnlineWrite: () => Promise<void>;
}) {
  // Add feed state
  const [newFeedUrl, setNewFeedUrl] = useState("");
  const [newFeedTitle, setNewFeedTitle] = useState("");
  const [newFeedCatId, setNewFeedCatId] = useState("");
  const [newFeedContentKind, setNewFeedContentKind] = useState<FeedContentKind>("article");
  const [newFeedResearchEnabled, setNewFeedResearchEnabled] = useState(false);
  const [newFeedResearchFetchPdfs, setNewFeedResearchFetchPdfs] = useState(false);
  const [newFeedAudioMode, setNewFeedAudioMode] = useState<AudioPolicyMode>("on_demand");
  const [newFeedAudioLanguage, setNewFeedAudioLanguage] = useState("");
  const [newFeedAudioKeepDays, setNewFeedAudioKeepDays] = useState("");
  const [discoverBusy, setDiscoverBusy] = useState(false);
  const [discoveredCandidates, setDiscoveredCandidates] = useState<DiscoveredFeedCandidateDTO[]>(
    [],
  );
  const [verifiedDiscoveredUrl, setVerifiedDiscoveredUrl] = useState<string | null>(null);
  const [addStatus, setAddStatus] = useState<string | null>(null);

  // Category state
  const [newCatName, setNewCatName] = useState("");
  const [catError, setCatError] = useState<string | null>(null);

  // OPML state
  const [opmlXml, setOpmlXml] = useState("");
  const [opmlDefaultCat, setOpmlDefaultCat] = useState("");
  const [opmlResult, setOpmlResult] = useState<OpmlImportResponse | null>(null);
  const [opmlError, setOpmlError] = useState<string | null>(null);

  // Edit feed modal + 409 curation_instructions conflict diff state (U-21 diff-only PATCH, Y-03)
  const [editingFeed, setEditingFeed] = useState<SyncFeedDTO | null>(null);
  const [editTitle, setEditTitle] = useState("");
  const [editUrl, setEditUrl] = useState("");
  const [editCategoryId, setEditCategoryId] = useState("");
  const [editPoll, setEditPoll] = useState(60);
  const [editFullText, setEditFullText] = useState(true);
  const [editContentKind, setEditContentKind] = useState<FeedContentKind>("article");
  const [reprocessDigestBusy, setReprocessDigestBusy] = useState(false);
  const [reprocessDigestMsg, setReprocessDigestMsg] = useState<string | null>(null);
  const [editResearchEnabled, setEditResearchEnabled] = useState(false);
  const [editResearchFetchPdfs, setEditResearchFetchPdfs] = useState(false);
  const [editResearchMaxHops, setEditResearchMaxHops] = useState(1);
  const [editResearchGuidance, setEditResearchGuidance] = useState("");
  const [editAudioMode, setEditAudioMode] = useState<AudioPolicyMode>("on_demand");
  const [editAudioLanguage, setEditAudioLanguage] = useState("");
  const [editAudioKeepDays, setEditAudioKeepDays] = useState("");
  const [editInstructions, setEditInstructions] = useState("");
  const [editError, setEditError] = useState<string | null>(null);
  const [reEnrichStatus, setReEnrichStatus] = useState<string | null>(null);
  const [feedScheduleById, setFeedScheduleById] = useState<Map<string, FeedResponse>>(
    () => new Map(),
  );
  const [conflictState, setConflictState] = useState<{
    serverVersion: number;
    serverInstructions: string;
    draftInstructions: string;
    mode: "patch" | "promote";
  } | null>(null);

  // 1g Active feed notes + promotion + archived history state inside Edit Feed modal
  const [modalNewNoteText, setModalNewNoteText] = useState("");
  const [selectedPromoteIds, setSelectedPromoteIds] = useState<string[]>([]);
  const [promoteOpen, setPromoteOpen] = useState(false);
  const [promoteDraft, setPromoteDraft] = useState("");
  const [promoteReEnrichUnread, setPromoteReEnrichUnread] = useState(false);
  const [promoteBusy, setPromoteBusy] = useState(false);
  const [promoteStatus, setPromoteStatus] = useState<string | null>(null);
  const [archivedHistoryOpen, setArchivedHistoryOpen] = useState(false);
  const [archivedHistory, setArchivedHistory] = useState<FeedInstructionDetailDTO[]>([]);
  const [archivedLoading, setArchivedLoading] = useState(false);

  const liveEditingFeed = useMemo(() => {
    if (!editingFeed) return null;
    return feeds.find((f) => f.id === editingFeed.id) ?? editingFeed;
  }, [editingFeed, feeds]);

  const categoryNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const c of categories) {
      map.set(c.id, c.name);
    }
    return map;
  }, [categories]);

  useEffect(() => {
    if (!isOnline || !apiClient) {
      setFeedScheduleById(new Map());
      return;
    }
    let cancelled = false;
    void apiClient
      .listFeeds()
      .then((rows) => {
        if (cancelled) return;
        const map = new Map<string, FeedResponse>();
        for (const r of rows) {
          map.set(r.id, r);
        }
        setFeedScheduleById(map);
      })
      .catch(() => {
        // Non-fatal: table falls back to "—" for online-only schedule columns
      });
    return () => {
      cancelled = true;
    };
  }, [apiClient, isOnline, feeds]);

  const openEdit = (feed: SyncFeedDTO) => {
    setEditingFeed(feed);
    setEditTitle(feed.title);
    setEditUrl(feed.feed_url);
    setEditCategoryId(feed.category_id ?? "");
    setEditPoll(feed.poll_interval_minutes);
    setEditFullText(feed.fetch_full_text);
    setEditContentKind(feed.content_kind ?? "article");
    setReprocessDigestMsg(null);
    setEditResearchEnabled(Boolean(feed.research_policy?.enabled));
    setEditResearchFetchPdfs(Boolean(feed.research_policy?.fetch_pdfs));
    setEditResearchMaxHops(
      typeof feed.research_policy?.max_hops === "number" ? feed.research_policy.max_hops : 1,
    );
    setEditResearchGuidance(feed.research_policy?.guidance ?? "");
    setEditAudioMode(feed.audio_policy?.mode === "off" ? "off" : "on_demand");
    setEditAudioLanguage(feed.audio_policy?.language ?? "");
    setEditAudioKeepDays(
      feed.audio_policy?.keep_audio_days != null ? String(feed.audio_policy.keep_audio_days) : "",
    );
    setEditInstructions(feed.curation_instructions);
    setEditError(null);
    setConflictState(null);
    setModalNewNoteText("");
    setSelectedPromoteIds([]);
    setPromoteOpen(false);
    setPromoteDraft("");
    setPromoteReEnrichUnread(false);
    setPromoteStatus(null);
    setArchivedHistoryOpen(false);
    setArchivedHistory([]);
  };

  const handleDiscoverFeed = async () => {
    if (!apiClient || !isOnline || !newFeedUrl.trim()) return;
    const cleanedUrl = cleanPastedFeedUrl(newFeedUrl);
    if (cleanedUrl !== newFeedUrl) {
      setNewFeedUrl(cleanedUrl);
    }
    setDiscoverBusy(true);
    setAddStatus(null);
    setDiscoveredCandidates([]);
    try {
      const res = await apiClient.discoverFeeds(cleanedUrl);
      setDiscoveredCandidates(res.candidates);
      if (res.candidates.length === 0) {
        setAddStatus("No RSS/Atom feeds discovered at that URL.");
      } else if (res.candidates.length === 1 && res.candidates[0]) {
        const only = res.candidates[0];
        setNewFeedUrl(only.feed_url);
        setVerifiedDiscoveredUrl(only.feed_url);
        if (!newFeedTitle.trim() && only.title) {
          setNewFeedTitle(only.title);
        }
        if (only.suggested_content_kind) {
          setNewFeedContentKind(only.suggested_content_kind);
        }
        setAddStatus(
          `Discovered feed${only.platform ? ` (${only.platform})` : ""}: ${only.feed_url}`,
        );
      } else {
        setVerifiedDiscoveredUrl(null);
        setAddStatus(`Found ${res.candidates.length} feeds — choose one below.`);
      }
    } catch (err) {
      setAddStatus(err instanceof Error ? err.message : String(err));
    } finally {
      setDiscoverBusy(false);
    }
  };

  const handleSelectCandidate = (cand: DiscoveredFeedCandidateDTO) => {
    setNewFeedUrl(cand.feed_url);
    setVerifiedDiscoveredUrl(cand.feed_url);
    if (!newFeedTitle.trim() && cand.title) {
      setNewFeedTitle(cand.title);
    }
    if (cand.suggested_content_kind) {
      setNewFeedContentKind(cand.suggested_content_kind);
    }
    setDiscoveredCandidates([]);
    setAddStatus(`Selected discovered feed: ${cand.feed_url}`);
  };

  const handleAddFeed = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline) return;
    setAddStatus(null);
    const cleanedUrl = cleanPastedFeedUrl(newFeedUrl);
    if (cleanedUrl !== newFeedUrl) {
      setNewFeedUrl(cleanedUrl);
    }
    const shouldAutoDiscover =
      cleanedUrl !== verifiedDiscoveredUrl && looksLikeBareSiteUrl(cleanedUrl);
    try {
      const includeResearchPolicy = newFeedResearchEnabled || newFeedResearchFetchPdfs;
      const trimmedNewAudioLang = newFeedAudioLanguage.trim();
      const parsedNewKeepDays =
        newFeedAudioKeepDays.trim() === "" ? null : Number(newFeedAudioKeepDays.trim());
      const includeAudioPolicy =
        newFeedAudioMode !== "on_demand" ||
        trimmedNewAudioLang.length > 0 ||
        parsedNewKeepDays !== null;
      await apiClient.createFeed({
        feed_url: cleanedUrl,
        title: newFeedTitle.trim() || null,
        category_id: newFeedCatId || null,
        content_kind: newFeedContentKind,
        discover: shouldAutoDiscover,
        ...(includeResearchPolicy
          ? {
              research_policy: {
                enabled: newFeedResearchEnabled,
                fetch_pdfs: newFeedResearchFetchPdfs,
                guidance: "",
                max_hops: 1,
              },
            }
          : {}),
        ...(includeAudioPolicy
          ? {
              audio_policy: {
                mode: newFeedAudioMode,
                language: trimmedNewAudioLang || null,
                keep_audio_days: parsedNewKeepDays,
              },
            }
          : {}),
      });
      setNewFeedUrl("");
      setNewFeedTitle("");
      setNewFeedContentKind("article");
      setNewFeedResearchEnabled(false);
      setNewFeedResearchFetchPdfs(false);
      setNewFeedAudioMode("on_demand");
      setNewFeedAudioLanguage("");
      setNewFeedAudioKeepDays("");
      setDiscoveredCandidates([]);
      setVerifiedDiscoveredUrl(null);
      setAddStatus("Feed added and queued for polling.");
      await onSyncAfterOnlineWrite();
    } catch (err) {
      if (
        err instanceof ApiHttpError &&
        (err.status === 422 || err.status === 409) &&
        err.detail &&
        typeof err.detail === "object" &&
        "candidates" in err.detail &&
        Array.isArray((err.detail as { candidates: unknown }).candidates)
      ) {
        const cands = (err.detail as { candidates: DiscoveredFeedCandidateDTO[] }).candidates;
        setDiscoveredCandidates(cands);
        setAddStatus(`Multiple feeds discovered (${cands.length}) — pick one below.`);
      } else {
        setAddStatus(err instanceof Error ? err.message : String(err));
      }
    }
  };

  const handleCreateCategory = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline || !newCatName.trim()) return;
    setCatError(null);
    try {
      await apiClient.createCategory({ name: newCatName.trim(), sort_order: categories.length });
      setNewCatName("");
      await onSyncAfterOnlineWrite();
    } catch (err) {
      setCatError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleDeleteCategory = async (catId: string) => {
    if (!apiClient || !isOnline) return;
    setCatError(null);
    try {
      await apiClient.deleteCategory(catId);
      await onSyncAfterOnlineWrite();
    } catch (err) {
      setCatError(err instanceof Error ? err.message : String(err));
    }
  };

  /** Diff-only PATCH online, or offline outbox mutations for LWW fields when detached (U-21, 1i §8.3). */
  const submitEditPatch = async (overrideVersion?: number, overrideInstructions?: string) => {
    if (!editingFeed) return;
    setEditError(null);

    const origAudioMode: AudioPolicyMode =
      editingFeed.audio_policy?.mode === "off" ? "off" : "on_demand";
    const origAudioLang = editingFeed.audio_policy?.language ?? null;
    const origAudioKeepDays = editingFeed.audio_policy?.keep_audio_days ?? null;
    const nextAudioLang = editAudioLanguage.trim() || null;
    const trimmedKeep = editAudioKeepDays.trim();
    let nextAudioKeepDays: number | null = null;
    if (trimmedKeep !== "") {
      const n = Number(trimmedKeep);
      if (!Number.isInteger(n) || n < 0) {
        setEditError("Keep audio days must be a non-negative integer or blank to inherit.");
        return;
      }
      nextAudioKeepDays = n;
    }

    if (!isOnline || !apiClient) {
      if (!onMutateFeedField) return;
      const targetCategoryId = editCategoryId || null;
      if (targetCategoryId !== (editingFeed.category_id ?? null)) {
        onMutateFeedField(editingFeed, "category_id", targetCategoryId);
      }
      if (editContentKind !== (editingFeed.content_kind ?? "article")) {
        onMutateFeedField(editingFeed, "content_kind", editContentKind);
      }
      if (editResearchEnabled !== Boolean(editingFeed.research_policy?.enabled)) {
        onMutateFeedField(editingFeed, "research_policy.enabled", editResearchEnabled);
      }
      if (editResearchFetchPdfs !== Boolean(editingFeed.research_policy?.fetch_pdfs)) {
        onMutateFeedField(editingFeed, "research_policy.fetch_pdfs", editResearchFetchPdfs);
      }
      if (editAudioMode !== origAudioMode) {
        onMutateFeedField(editingFeed, "audio_policy.mode", editAudioMode);
      }
      if (nextAudioLang !== origAudioLang) {
        onMutateFeedField(editingFeed, "audio_policy.language", nextAudioLang);
      }
      if (nextAudioKeepDays !== origAudioKeepDays) {
        onMutateFeedField(editingFeed, "audio_policy.keep_audio_days", nextAudioKeepDays);
      }
      setEditingFeed(null);
      return;
    }

    const patch: FeedUpdateRequest = {};
    const cleanedEditUrl = cleanPastedFeedUrl(editUrl);
    if (cleanedEditUrl !== editUrl) {
      setEditUrl(cleanedEditUrl);
    }
    if (editTitle.trim() !== editingFeed.title) patch.title = editTitle.trim();
    if (cleanedEditUrl !== editingFeed.feed_url) patch.feed_url = cleanedEditUrl;
    const targetCategoryId = editCategoryId || null;
    if (targetCategoryId !== (editingFeed.category_id ?? null)) {
      patch.category_id = targetCategoryId;
    }
    if (editPoll !== editingFeed.poll_interval_minutes) patch.poll_interval_minutes = editPoll;
    if (editFullText !== editingFeed.fetch_full_text) patch.fetch_full_text = editFullText;
    if (editContentKind !== (editingFeed.content_kind ?? "article")) {
      patch.content_kind = editContentKind;
    }

    const origEnabled = Boolean(editingFeed.research_policy?.enabled);
    const origFetchPdfs = Boolean(editingFeed.research_policy?.fetch_pdfs);
    const origMaxHops =
      typeof editingFeed.research_policy?.max_hops === "number"
        ? editingFeed.research_policy.max_hops
        : 1;
    const origGuidance = editingFeed.research_policy?.guidance ?? "";
    if (
      editResearchEnabled !== origEnabled ||
      editResearchFetchPdfs !== origFetchPdfs ||
      editResearchMaxHops !== origMaxHops ||
      editResearchGuidance !== origGuidance
    ) {
      patch.research_policy = {
        enabled: editResearchEnabled,
        fetch_pdfs: editResearchFetchPdfs,
        max_hops: editResearchMaxHops,
        guidance: editResearchGuidance,
      };
    }

    if (
      editAudioMode !== origAudioMode ||
      nextAudioLang !== origAudioLang ||
      nextAudioKeepDays !== origAudioKeepDays
    ) {
      patch.audio_policy = {
        mode: editAudioMode,
        language: nextAudioLang,
        keep_audio_days: nextAudioKeepDays,
      };
    }

    const targetInstructions = overrideInstructions ?? editInstructions;
    if (targetInstructions !== editingFeed.curation_instructions) {
      patch.curation_instructions = targetInstructions;
      patch.expected_config_version = overrideVersion ?? editingFeed.config_version;
    }

    if (Object.keys(patch).length === 0) {
      setEditingFeed(null);
      return;
    }

    try {
      await apiClient.updateFeed(editingFeed.id, patch);
      setEditingFeed(null);
      setConflictState(null);
      await onSyncAfterOnlineWrite();
    } catch (err) {
      if (err instanceof ApiHttpError && err.status === 409) {
        const latest = await apiClient.getFeed(editingFeed.id);
        setConflictState({
          serverVersion: latest.config_version,
          serverInstructions: latest.curation_instructions,
          draftInstructions: targetInstructions,
          mode: "patch",
        });
      } else {
        setEditError(err instanceof Error ? err.message : String(err));
      }
    }
  };

  const handleOpmlFile = (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    void file.text().then((txt) => setOpmlXml(txt));
  };

  const handleImportOpml = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline || !opmlXml.trim()) return;
    setOpmlError(null);
    setOpmlResult(null);
    try {
      const res = await apiClient.importOpml({
        opml_xml: opmlXml,
        default_category_id: opmlDefaultCat || null,
      });
      setOpmlResult(res);
      await onSyncAfterOnlineWrite();
    } catch (err) {
      setOpmlError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleExportOpml = async () => {
    if (!apiClient || !isOnline) return;
    try {
      const xml = await apiClient.exportOpml();
      const blob = new Blob([xml], { type: "application/xml" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "smartrss-feeds.opml";
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      setOpmlError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleReprocessDigest = async (feedId: string) => {
    if (!apiClient || !isOnline) return;
    setReprocessDigestBusy(true);
    setReprocessDigestMsg(null);
    try {
      const res = await apiClient.reprocessDigestFeed(feedId, 10);
      setReprocessDigestMsg(
        `Queued ${res.queued_extract} extraction(s) and ${res.queued_enrich} digest enrichment(s) (${res.skipped} skipped).`,
      );
      await onSyncAfterOnlineWrite();
    } catch (err) {
      setReprocessDigestMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setReprocessDigestBusy(false);
    }
  };

  const handleReEnrichUnread = async (feed: SyncFeedDTO) => {
    if (!apiClient || !isOnline) return;
    setReEnrichStatus(null);
    try {
      const res = await apiClient.reEnrichFeedUnread(feed.id, 50);
      setReEnrichStatus(
        `Queued re-enrichment for ${res.enqueued_count} unread item(s) in "${feed.title}" (${res.already_active_count} already active).`,
      );
    } catch (err) {
      setReEnrichStatus(err instanceof Error ? err.message : String(err));
    }
  };

  const handleResearchRecent = async (feed: SyncFeedDTO) => {
    if (!apiClient || !isOnline) return;
    setReEnrichStatus(null);
    try {
      const res = await apiClient.researchRecentFeedItems(feed.id, {
        limit: 10,
        include_read: true,
        force_refetch: false,
      });
      setReEnrichStatus(
        `Queued mini-research for ${res.enqueued_count} recent item(s) in "${feed.title}" (${res.already_active_count} already active, ${res.skipped_existing_count} skipped with existing sources).`,
      );
      await onSyncAfterOnlineWrite();
    } catch (err) {
      setReEnrichStatus(err instanceof Error ? err.message : String(err));
    }
  };

  const handleOpenPromotePreview = () => {
    if (!liveEditingFeed || selectedPromoteIds.length === 0) return;
    const selectedNotes = liveEditingFeed.active_feed_instructions.filter((n) =>
      selectedPromoteIds.includes(n.id),
    );
    const standing = editInstructions.trim();
    const bullets = selectedNotes.map((n) => `- ${n.reason_text}`).join("\n");
    const merged = standing ? `${standing}\n${bullets}` : bullets;
    setPromoteDraft(merged);
    setPromoteOpen(true);
    setPromoteStatus(null);
    setConflictState(null);
  };

  const submitPromoteNotes = async (overrideVersion?: number, overrideDraft?: string) => {
    if (!apiClient || !isOnline || !liveEditingFeed || selectedPromoteIds.length === 0) return;
    setPromoteBusy(true);
    setEditError(null);
    setPromoteStatus(null);
    const draftText = overrideDraft ?? promoteDraft;
    try {
      const res = await apiClient.promoteFeedInstructions(liveEditingFeed.id, {
        expected_config_version: overrideVersion ?? liveEditingFeed.config_version,
        instruction_ids: selectedPromoteIds,
        curation_instructions: draftText,
        re_enrich_unread: promoteReEnrichUnread,
        re_enrich_limit: 50,
      });
      setEditInstructions(res.feed.curation_instructions);
      setEditingFeed({
        ...liveEditingFeed,
        curation_instructions: res.feed.curation_instructions,
        config_version: res.feed.config_version,
        active_feed_instructions: res.feed.active_feed_instructions ?? [],
      });
      setSelectedPromoteIds([]);
      setPromoteOpen(false);
      setConflictState(null);
      const reEnrichSuffix = promoteReEnrichUnread
        ? ` Queued ${res.re_enrich_enqueued_count} unread item(s) for re-enrichment.`
        : "";
      setPromoteStatus(
        `Promoted ${res.promoted_count} note(s) into standing instructions (v${res.feed.config_version}).${reEnrichSuffix}`,
      );
      await onSyncAfterOnlineWrite();
    } catch (err) {
      if (err instanceof ApiHttpError && err.status === 409) {
        const latest = await apiClient.getFeed(liveEditingFeed.id);
        setConflictState({
          serverVersion: latest.config_version,
          serverInstructions: latest.curation_instructions,
          draftInstructions: draftText,
          mode: "promote",
        });
      } else {
        setEditError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      setPromoteBusy(false);
    }
  };

  const handleToggleArchivedHistory = async () => {
    const nextOpen = !archivedHistoryOpen;
    setArchivedHistoryOpen(nextOpen);
    if (nextOpen && apiClient && isOnline && liveEditingFeed) {
      setArchivedLoading(true);
      try {
        const res = await apiClient.listFeedInstructions(liveEditingFeed.id, true);
        setArchivedHistory(res.instructions.filter((i) => i.archived_at !== null));
      } catch {
        setArchivedHistory([]);
      } finally {
        setArchivedLoading(false);
      }
    }
  };

  return (
    <div data-testid="feed-manager-view" className="flex-1 overflow-y-auto p-5">
      <div className="mx-auto max-w-5xl space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h1 className="text-lg font-bold">Feeds, Categories &amp; OPML</h1>
            <p className="text-xs text-slate-500">
              Online-only management (adding feeds, categories, OPML, and standing curation
              instructions require home LAN connectivity).
            </p>
          </div>
          <button
            type="button"
            data-testid="export-opml-btn"
            disabled={!isOnline}
            onClick={() => void handleExportOpml()}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-xs font-medium hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            Export OPML
          </button>
        </div>

        <div className="grid gap-4 md:grid-cols-2">
          {/* Add Feed */}
          <form
            onSubmit={handleAddFeed}
            className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900"
          >
            <h2 className="text-sm font-semibold">Add Feed</h2>
            <div className="mt-3 space-y-2 text-xs">
              <div className="flex gap-1.5">
                <input
                  type="url"
                  required
                  data-testid="add-feed-url-input"
                  disabled={!isOnline}
                  value={newFeedUrl}
                  onChange={(e) => setNewFeedUrl(cleanPastedFeedUrl(e.target.value))}
                  placeholder="https://example.com/feed.xml"
                  title="Paste an RSS/Atom feed URL or any site URL to discover feeds"
                  className="flex-1 rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
                />
                <button
                  type="button"
                  data-testid="discover-feed-btn"
                  disabled={!isOnline || discoverBusy || !newFeedUrl.trim()}
                  onClick={() => void handleDiscoverFeed()}
                  className="shrink-0 rounded border border-sky-400 bg-sky-50 px-2.5 py-1.5 font-medium text-sky-900 hover:bg-sky-100 disabled:opacity-40 dark:border-sky-700 dark:bg-sky-950/60 dark:text-sky-200"
                >
                  {discoverBusy ? "Discovering…" : "Discover Feed"}
                </button>
              </div>
              {discoveredCandidates.length > 0 && (
                <div
                  data-testid="discovered-feed-candidates"
                  className="space-y-1 rounded border border-sky-200 bg-sky-50/60 p-2 dark:border-sky-900 dark:bg-sky-950/30"
                >
                  <div className="text-[11px] font-semibold text-sky-900 dark:text-sky-200">
                    Discovered Feeds (click to select)
                  </div>
                  {discoveredCandidates.map((cand, idx) => (
                    <button
                      key={`${cand.feed_url}-${idx}`}
                      type="button"
                      data-testid={`discovered-candidate-${idx}`}
                      onClick={() => handleSelectCandidate(cand)}
                      className="flex w-full items-center justify-between gap-2 rounded border border-sky-200 bg-white px-2 py-1 text-left hover:bg-sky-50 dark:border-sky-800 dark:bg-slate-900 dark:hover:bg-sky-950"
                    >
                      <span className="min-w-0 truncate">
                        <span className="font-medium">{cand.title || cand.feed_url}</span>
                        <span className="ml-1.5 font-mono text-[10px] text-slate-500">
                          {cand.feed_url}
                        </span>
                      </span>
                      <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 text-[10px] uppercase text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        {cand.platform || cand.feed_type}
                        {cand.suggested_content_kind ? ` · ${cand.suggested_content_kind}` : ""}
                      </span>
                    </button>
                  ))}
                </div>
              )}
              <input
                type="text"
                disabled={!isOnline}
                value={newFeedTitle}
                onChange={(e) => setNewFeedTitle(e.target.value)}
                placeholder="Optional title override"
                className="w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
              />
              <div className="grid grid-cols-2 gap-2">
                <select
                  disabled={!isOnline}
                  value={newFeedCatId}
                  onChange={(e) => setNewFeedCatId(e.target.value)}
                  className="w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
                >
                  <option value="">Uncategorized</option>
                  {categories.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                    </option>
                  ))}
                </select>
                <select
                  aria-label="Content Kind"
                  data-testid="add-feed-content-kind-select"
                  disabled={!isOnline}
                  value={newFeedContentKind}
                  onChange={(e) => setNewFeedContentKind(e.target.value as FeedContentKind)}
                  className="w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
                >
                  <option value="article">Article (Standard)</option>
                  <option value="digest">Digest / Newsletter</option>
                  <option value="podcast">Podcast Show Notes</option>
                </select>
              </div>
              <div
                data-testid="add-feed-research-policy"
                className="space-y-1 rounded border border-slate-200 bg-slate-50/70 p-2 dark:border-slate-800 dark:bg-slate-950/60"
              >
                <div className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">
                  Mini-Research Policy
                </div>
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    data-testid="add-feed-research-enabled"
                    disabled={!isOnline}
                    checked={newFeedResearchEnabled}
                    onChange={(e) => setNewFeedResearchEnabled(e.target.checked)}
                  />
                  Enable automatic mini-research
                </label>
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    data-testid="add-feed-research-fetch-pdfs"
                    disabled={!isOnline}
                    checked={newFeedResearchFetchPdfs}
                    onChange={(e) => setNewFeedResearchFetchPdfs(e.target.checked)}
                  />
                  Fetch &amp; parse linked PDFs
                </label>
              </div>
              <div
                data-testid="add-feed-audio-policy"
                className="space-y-1.5 rounded border border-slate-200 bg-slate-50/70 p-2 dark:border-slate-800 dark:bg-slate-950/60"
              >
                <div className="text-[11px] font-semibold text-slate-600 dark:text-slate-300">
                  Audio &amp; Transcript Policy
                </div>
                <div className="grid grid-cols-3 gap-1.5">
                  <select
                    aria-label="Audio policy mode"
                    data-testid="add-feed-audio-mode"
                    disabled={!isOnline}
                    value={newFeedAudioMode}
                    onChange={(e) => setNewFeedAudioMode(e.target.value as AudioPolicyMode)}
                    className="rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                  >
                    <option value="on_demand">On demand</option>
                    <option value="off">Off</option>
                  </select>
                  <input
                    type="text"
                    aria-label="Audio language override"
                    data-testid="add-feed-audio-language"
                    disabled={!isOnline}
                    value={newFeedAudioLanguage}
                    onChange={(e) => setNewFeedAudioLanguage(e.target.value)}
                    placeholder="Lang (inherit / en / auto)"
                    className="rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                  />
                  <input
                    type="number"
                    min={0}
                    aria-label="Keep audio days override"
                    data-testid="add-feed-audio-keep-days"
                    disabled={!isOnline}
                    value={newFeedAudioKeepDays}
                    onChange={(e) => setNewFeedAudioKeepDays(e.target.value)}
                    placeholder="Keep days (inherit)"
                    className="rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                  />
                </div>
              </div>
              <button
                type="submit"
                disabled={!isOnline}
                className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
              >
                Subscribe
              </button>
              {addStatus && <p className="text-slate-600 dark:text-slate-300">{addStatus}</p>}
            </div>
          </form>

          {/* Categories */}
          <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
            <h2 className="text-sm font-semibold">Categories</h2>
            <form onSubmit={handleCreateCategory} className="mt-3 flex gap-2 text-xs">
              <input
                type="text"
                disabled={!isOnline}
                value={newCatName}
                onChange={(e) => setNewCatName(e.target.value)}
                placeholder="New category name"
                className="flex-1 rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
              />
              <button
                type="submit"
                disabled={!isOnline}
                className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
              >
                Create
              </button>
            </form>
            {catError && <p className="mt-1 text-xs text-rose-600">{catError}</p>}
            <ul className="mt-3 divide-y divide-slate-100 text-xs dark:divide-slate-800">
              {categories.map((c) => (
                <li key={c.id} className="flex items-center justify-between py-1.5">
                  <span>{c.name}</span>
                  <button
                    type="button"
                    disabled={!isOnline}
                    onClick={() => void handleDeleteCategory(c.id)}
                    className="text-rose-600 hover:underline disabled:opacity-40"
                  >
                    Delete
                  </button>
                </li>
              ))}
            </ul>
          </div>
        </div>

        {/* OPML Import */}
        <form
          onSubmit={handleImportOpml}
          className="rounded-lg border border-slate-200 bg-white p-4 text-xs dark:border-slate-800 dark:bg-slate-900"
        >
          <h2 className="text-sm font-semibold">Import OPML</h2>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <input
              type="file"
              accept=".opml,.xml,text/xml,application/xml"
              disabled={!isOnline}
              onChange={handleOpmlFile}
              className="text-xs"
            />
            <select
              disabled={!isOnline}
              value={opmlDefaultCat}
              onChange={(e) => setOpmlDefaultCat(e.target.value)}
              className="rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
            >
              <option value="">Default category: None</option>
              {categories.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </div>
          <textarea
            data-testid="opml-xml-textarea"
            rows={4}
            disabled={!isOnline}
            value={opmlXml}
            onChange={(e) => setOpmlXml(e.target.value)}
            placeholder="Paste OPML XML here…"
            className="mt-2 w-full rounded border border-slate-300 bg-white p-2 font-mono text-xs dark:border-slate-700 dark:bg-slate-950"
          />
          <div className="mt-2 flex items-center gap-3">
            <button
              type="submit"
              data-testid="import-opml-btn"
              disabled={!isOnline || !opmlXml.trim()}
              className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
            >
              Import OPML
            </button>
            {opmlResult && (
              <span
                data-testid="opml-import-result"
                className="text-emerald-700 dark:text-emerald-400"
              >
                Imported {opmlResult.imported}, reactivated {opmlResult.reactivated}, skipped{" "}
                {opmlResult.skipped_duplicates}, rejected {opmlResult.rejected_invalid}.
              </span>
            )}
            {opmlError && <span className="text-rose-600">{opmlError}</span>}
          </div>
        </form>

        {/* Subscribed Feeds Table */}
        <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold">Feeds ({feeds.length})</h2>
            {reEnrichStatus && (
              <span
                role="status"
                data-testid="feed-re-enrich-status"
                className="text-xs text-sky-700 dark:text-sky-300"
              >
                {reEnrichStatus}
              </span>
            )}
          </div>
          <div className="mt-2 overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-slate-500 dark:border-slate-800">
                <tr>
                  <th className="py-1.5 pr-3">Title</th>
                  <th className="py-1.5 pr-3">Category</th>
                  <th className="py-1.5 pr-3">Status</th>
                  <th className="py-1.5 pr-3">Health</th>
                  <th className="py-1.5 pr-3">Poll (min)</th>
                  <th className="py-1.5 pr-3">Last polled</th>
                  <th className="py-1.5 pr-3">Next poll</th>
                  <th className="py-1.5 pr-3">Version</th>
                  <th className="py-1.5 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {feeds.map((feed) => {
                  const sched = feedScheduleById.get(feed.id);
                  const deferredNote = sched
                    ? describeDeferredPoll(
                        sched.last_fetched_at,
                        sched.next_fetch_at,
                        feed.poll_interval_minutes,
                      )
                    : null;
                  const categoryLabel = feed.category_id
                    ? (categoryNameById.get(feed.category_id) ?? "Uncategorized")
                    : "Uncategorized";
                  return (
                    <tr key={feed.id}>
                      <td className="py-2 pr-3 font-medium">
                        <span>{feed.title}</span>
                        {feed.content_kind && feed.content_kind !== "article" && (
                          <span
                            data-testid={`feed-kind-badge-${feed.id}`}
                            className="ml-1.5 inline-block rounded bg-sky-100 px-1.5 py-0.5 text-[10px] font-semibold capitalize text-sky-900 dark:bg-sky-900/50 dark:text-sky-200"
                          >
                            {feed.content_kind}
                          </span>
                        )}
                        {(feed.content_kind ?? "article") === "article" &&
                          feed.suggested_content_kind &&
                          !feed.content_kind_suggestion_dismissed && (
                            <span
                              data-testid={`feed-kind-suggestion-chip-${feed.id}`}
                              className="ml-1.5 inline-flex items-center gap-1 rounded border border-indigo-200 bg-indigo-50 px-1.5 py-0.5 text-[10px] text-indigo-900 dark:border-indigo-800 dark:bg-indigo-950/50 dark:text-indigo-200"
                            >
                              <span>Suggested: {feed.suggested_content_kind}</span>
                              {onMutateFeedField && (
                                <>
                                  <button
                                    type="button"
                                    data-testid={`feed-table-enable-suggestion-${feed.id}`}
                                    onClick={() =>
                                      onMutateFeedField(
                                        feed,
                                        "content_kind",
                                        feed.suggested_content_kind ?? "digest",
                                      )
                                    }
                                    className="rounded bg-indigo-600 px-1 font-semibold text-white hover:bg-indigo-700"
                                  >
                                    Enable
                                  </button>
                                  <button
                                    type="button"
                                    data-testid={`feed-table-dismiss-suggestion-${feed.id}`}
                                    onClick={() =>
                                      onMutateFeedField(
                                        feed,
                                        "content_kind_suggestion_dismissed",
                                        true,
                                      )
                                    }
                                    className="rounded px-1 text-indigo-700 hover:bg-indigo-200 dark:text-indigo-300"
                                  >
                                    ×
                                  </button>
                                </>
                              )}
                            </span>
                          )}
                        {(feed.active_feed_instructions?.length ?? 0) > 0 && (
                          <span
                            data-testid={`feed-notes-badge-${feed.id}`}
                            className="ml-1.5 inline-block rounded bg-indigo-100 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-900 dark:bg-indigo-900/50 dark:text-indigo-200"
                          >
                            {feed.active_feed_instructions.length}{" "}
                            {feed.active_feed_instructions.length === 1 ? "note" : "notes"}
                          </span>
                        )}
                      </td>
                      <td className="py-2 pr-3 text-slate-600 dark:text-slate-300">
                        {categoryLabel}
                      </td>
                      <td className="py-2 pr-3 capitalize">{feed.status}</td>
                      <td className="py-2 pr-3 capitalize">{feed.health_state}</td>
                      <td className="py-2 pr-3">{feed.poll_interval_minutes}</td>
                      <td
                        className="py-2 pr-3 text-slate-600 dark:text-slate-300"
                        title={
                          sched?.last_fetched_at
                            ? new Date(sched.last_fetched_at).toLocaleString()
                            : undefined
                        }
                      >
                        {formatRelativePollTime(sched?.last_fetched_at)}
                      </td>
                      <td
                        className="py-2 pr-3 text-slate-600 dark:text-slate-300"
                        title={
                          deferredNote ??
                          (sched?.next_fetch_at
                            ? new Date(sched.next_fetch_at).toLocaleString()
                            : undefined)
                        }
                      >
                        <span>{formatRelativePollTime(sched?.next_fetch_at)}</span>
                        {deferredNote && (
                          <span
                            data-testid={`feed-manager-deferred-badge-${feed.id}`}
                            title={deferredNote}
                            className="ml-1.5 inline-block rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-900 dark:bg-amber-900/50 dark:text-amber-200"
                          >
                            Deferred
                          </span>
                        )}
                      </td>
                      <td className="py-2 pr-3 font-mono">v{feed.config_version}</td>
                      <td className="py-2 text-right">
                        <div className="inline-flex items-center gap-1.5">
                          <button
                            type="button"
                            data-testid={`research-recent-feed-btn-${feed.id}`}
                            disabled={!isOnline || appSettings?.research_enabled === false}
                            title={
                              !isOnline
                                ? "Connect to home LAN to trigger mini-research"
                                : appSettings?.research_enabled === false
                                  ? "Mini-research is disabled in Settings"
                                  : "Queue mini-research for up to 10 recent items lacking primary sources"
                            }
                            onClick={() => void handleResearchRecent(feed)}
                            className="rounded border border-sky-300 bg-sky-50 px-2 py-0.5 font-medium text-sky-900 hover:bg-sky-100 disabled:opacity-40 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-200"
                          >
                            Research Recent
                          </button>
                          <button
                            type="button"
                            data-testid={`re-enrich-feed-btn-${feed.id}`}
                            disabled={!isOnline}
                            title={
                              isOnline
                                ? "Queue backfill re-enrichment for newest unread items in this feed"
                                : "Connect to home LAN to trigger re-enrichment"
                            }
                            onClick={() => void handleReEnrichUnread(feed)}
                            className="rounded border border-slate-300 px-2 py-0.5 font-medium hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
                          >
                            Re-enrich Unread
                          </button>
                          <button
                            type="button"
                            data-testid={`edit-feed-btn-${feed.id}`}
                            onClick={() => openEdit(feed)}
                            className="rounded border border-slate-300 px-2 py-0.5 font-medium hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
                          >
                            Edit
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      {/* Edit Feed Modal + Active Feed Notes Promotion + 409 Conflict Diff Dialog */}
      {liveEditingFeed &&
        (() => {
          const activeNotes = liveEditingFeed.active_feed_instructions ?? [];
          const activeNoteTexts = activeNotes.map((n) => n.reason_text);
          const combinedTokens = estimateEffectiveFeedInstructionsTokens(
            editInstructions,
            activeNoteTexts,
          );
          const remainingCombined = Math.max(0, FEED_INSTRUCTIONS_BUDGET - combinedTokens);
          const trimmedModalNote = modalNewNoteText.trim();
          const projectedModalTokens = trimmedModalNote
            ? estimateEffectiveFeedInstructionsTokens(editInstructions, [
                ...activeNoteTexts,
                trimmedModalNote,
              ])
            : combinedTokens;
          const canAddModalNote = Boolean(
            trimmedModalNote &&
            activeNotes.length < MAX_ACTIVE_FEED_INSTRUCTIONS &&
            projectedModalTokens <= FEED_INSTRUCTIONS_BUDGET &&
            (onAddFeedNote || (apiClient && isOnline)),
          );
          const unpromotedNoteTexts = activeNotes
            .filter((n) => !selectedPromoteIds.includes(n.id))
            .map((n) => n.reason_text);
          const promoteCombinedTokens = estimateEffectiveFeedInstructionsTokens(
            promoteDraft,
            unpromotedNoteTexts,
          );
          const promoteOverBudget = promoteCombinedTokens > FEED_INSTRUCTIONS_BUDGET;
          const instructionsChangedAndOverBudget =
            editInstructions !== liveEditingFeed.curation_instructions &&
            combinedTokens > FEED_INSTRUCTIONS_BUDGET;

          const handleModalAddNote = async () => {
            if (!canAddModalNote) return;
            if (onAddFeedNote) {
              onAddFeedNote(liveEditingFeed, trimmedModalNote);
              setModalNewNoteText("");
              return;
            }
            if (apiClient && isOnline) {
              try {
                await apiClient.createFeedInstruction(liveEditingFeed.id, {
                  reason_text: trimmedModalNote,
                });
                setModalNewNoteText("");
                await onSyncAfterOnlineWrite();
              } catch (err) {
                setEditError(err instanceof Error ? err.message : String(err));
              }
            }
          };

          const handleModalArchiveNote = async (noteId: string) => {
            setSelectedPromoteIds((prev) => prev.filter((id) => id !== noteId));
            if (onArchiveFeedNote) {
              onArchiveFeedNote(liveEditingFeed, noteId);
              return;
            }
            if (apiClient && isOnline) {
              try {
                await apiClient.archiveFeedInstruction(liveEditingFeed.id, noteId);
                await onSyncAfterOnlineWrite();
              } catch (err) {
                setEditError(err instanceof Error ? err.message : String(err));
              }
            }
          };

          return (
            <div
              role="dialog"
              aria-modal="true"
              aria-label="Edit feed"
              className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-slate-950/60 p-4"
            >
              <div className="my-auto max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-lg border border-slate-200 bg-white p-5 text-xs shadow-xl dark:border-slate-800 dark:bg-slate-900">
                <h2 className="text-base font-semibold">Edit Feed: {liveEditingFeed.title}</h2>
                <div className="mt-3 space-y-2.5">
                  <div>
                    <label htmlFor="edit-feed-title-input" className="block font-medium">
                      Title
                    </label>
                    <input
                      id="edit-feed-title-input"
                      data-testid="edit-feed-title-input"
                      type="text"
                      value={editTitle}
                      onChange={(e) => setEditTitle(e.target.value)}
                      className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
                    />
                  </div>
                  <div>
                    <label htmlFor="edit-feed-category-select" className="block font-medium">
                      Category
                    </label>
                    <select
                      id="edit-feed-category-select"
                      data-testid="edit-feed-category-select"
                      aria-label="Category"
                      value={editCategoryId}
                      onChange={(e) => setEditCategoryId(e.target.value)}
                      className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
                    >
                      <option value="">Uncategorized</option>
                      {categories.map((c) => (
                        <option key={c.id} value={c.id}>
                          {c.name}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div>
                    <label className="block font-medium">Feed URL</label>
                    <input
                      type="url"
                      value={editUrl}
                      onChange={(e) => setEditUrl(cleanPastedFeedUrl(e.target.value))}
                      className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 font-mono dark:border-slate-700 dark:bg-slate-950"
                    />
                  </div>
                  <div className="flex gap-4">
                    <div className="flex-1">
                      <label className="block font-medium">Poll Interval (minutes)</label>
                      <input
                        type="number"
                        min={5}
                        max={10080}
                        value={editPoll}
                        onChange={(e) => setEditPoll(Number(e.target.value))}
                        className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
                      />
                    </div>
                    <label className="flex items-end gap-2 pb-1.5 font-medium">
                      <input
                        type="checkbox"
                        checked={editFullText}
                        onChange={(e) => setEditFullText(e.target.checked)}
                      />
                      Fetch full text
                    </label>
                  </div>
                  <div className="space-y-1.5">
                    <label htmlFor="edit-feed-content-kind-select" className="block font-medium">
                      Content Kind
                    </label>
                    <div className="flex flex-wrap items-center gap-2">
                      <select
                        id="edit-feed-content-kind-select"
                        data-testid="edit-feed-content-kind-select"
                        value={editContentKind}
                        onChange={(e) => setEditContentKind(e.target.value as FeedContentKind)}
                        className="flex-1 rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
                      >
                        <option value="article">Article (Standard)</option>
                        <option value="digest">Digest / Newsletter</option>
                        <option value="podcast">Podcast Show Notes</option>
                      </select>
                      {(editContentKind !== "article" ||
                        (liveEditingFeed.content_kind ?? "article") !== "article") && (
                        <button
                          type="button"
                          data-testid="reprocess-recent-digest-btn"
                          disabled={!isOnline || reprocessDigestBusy}
                          title={
                            isOnline
                              ? "Re-extract and score recent items using structured digest mode"
                              : "Requires home LAN connection"
                          }
                          onClick={() => void handleReprocessDigest(liveEditingFeed.id)}
                          className="rounded border border-sky-400 bg-sky-50 px-2.5 py-1.5 font-medium text-sky-900 hover:bg-sky-100 disabled:opacity-40 dark:border-sky-700 dark:bg-sky-950/60 dark:text-sky-200"
                        >
                          {reprocessDigestBusy ? "Queuing…" : "Reprocess Recent as Digest"}
                        </button>
                      )}
                    </div>
                    {reprocessDigestMsg && (
                      <p
                        role="status"
                        data-testid="reprocess-digest-status"
                        className="text-[11px] text-sky-700 dark:text-sky-300"
                      >
                        {reprocessDigestMsg}
                      </p>
                    )}
                  </div>
                  <div
                    data-testid="edit-feed-audio-policy-section"
                    className="space-y-2 rounded-md border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/60"
                  >
                    <div className="flex items-center justify-between">
                      <span className="font-semibold text-slate-700 dark:text-slate-200">
                        Audio &amp; Transcript Policy
                      </span>
                      {!isOnline && (
                        <span className="text-[10px] text-amber-700 dark:text-amber-300">
                          Offline edits queue to sync outbox
                        </span>
                      )}
                    </div>
                    <div className="grid grid-cols-3 gap-2">
                      <div>
                        <label
                          htmlFor="edit-feed-audio-mode"
                          className="block text-[11px] text-slate-500"
                        >
                          Mode
                        </label>
                        <select
                          id="edit-feed-audio-mode"
                          data-testid="edit-feed-audio-mode"
                          value={editAudioMode}
                          onChange={(e) => setEditAudioMode(e.target.value as AudioPolicyMode)}
                          className="mt-0.5 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                        >
                          <option value="on_demand">On demand</option>
                          <option value="off">Off</option>
                        </select>
                      </div>
                      <div>
                        <label
                          htmlFor="edit-feed-audio-language"
                          className="block text-[11px] text-slate-500"
                        >
                          Language override
                        </label>
                        <input
                          id="edit-feed-audio-language"
                          data-testid="edit-feed-audio-language"
                          type="text"
                          value={editAudioLanguage}
                          onChange={(e) => setEditAudioLanguage(e.target.value)}
                          placeholder="Inherit default"
                          className="mt-0.5 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                        />
                      </div>
                      <div>
                        <label
                          htmlFor="edit-feed-audio-keep-days"
                          className="block text-[11px] text-slate-500"
                        >
                          Keep audio days
                        </label>
                        <input
                          id="edit-feed-audio-keep-days"
                          data-testid="edit-feed-audio-keep-days"
                          type="number"
                          min={0}
                          value={editAudioKeepDays}
                          onChange={(e) => setEditAudioKeepDays(e.target.value)}
                          placeholder="Inherit default"
                          className="mt-0.5 w-full rounded border border-slate-300 bg-white px-2 py-1 dark:border-slate-700 dark:bg-slate-950"
                        />
                      </div>
                    </div>
                  </div>
                  <div
                    data-testid="edit-feed-research-policy-section"
                    className="space-y-2 rounded-md border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-950/60"
                  >
                    <div className="font-semibold text-slate-700 dark:text-slate-200">
                      Mini-Research Policy
                    </div>
                    <div className="flex flex-wrap gap-4">
                      <label className="flex items-center gap-2 font-medium">
                        <input
                          type="checkbox"
                          data-testid="edit-feed-research-enabled"
                          checked={editResearchEnabled}
                          onChange={(e) => setEditResearchEnabled(e.target.checked)}
                        />
                        Enable automatic mini-research
                      </label>
                      <label className="flex items-center gap-2 font-medium">
                        <input
                          type="checkbox"
                          data-testid="edit-feed-research-fetch-pdfs"
                          checked={editResearchFetchPdfs}
                          onChange={(e) => setEditResearchFetchPdfs(e.target.checked)}
                        />
                        Fetch &amp; parse linked PDFs
                      </label>
                    </div>
                    <div>
                      <label htmlFor="edit-feed-research-max-hops" className="block font-medium">
                        Max link hops
                      </label>
                      <select
                        id="edit-feed-research-max-hops"
                        data-testid="edit-feed-research-max-hops"
                        value={editResearchMaxHops}
                        onChange={(e) => setEditResearchMaxHops(Number(e.target.value))}
                        className="mt-1 w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
                      >
                        <option value={0}>0 — Direct URL only</option>
                        <option value={1}>1 — Linked primary source</option>
                        <option value={2}>2 — Landing page → PDF</option>
                      </select>
                      {appSettings?.research_max_hops_cap != null &&
                        editResearchMaxHops > appSettings.research_max_hops_cap && (
                          <p
                            data-testid="edit-feed-hops-cap-hint"
                            className="mt-1 text-[11px] text-amber-700 dark:text-amber-400"
                          >
                            Global max-hops cap is currently {appSettings.research_max_hops_cap} in
                            Settings (effective hops will be capped at{" "}
                            {appSettings.research_max_hops_cap}).
                          </p>
                        )}
                    </div>
                    <div>
                      <label htmlFor="edit-feed-research-guidance" className="block font-medium">
                        Research guidance (optional, max 1,000 chars)
                      </label>
                      <textarea
                        id="edit-feed-research-guidance"
                        data-testid="edit-feed-research-guidance"
                        rows={2}
                        maxLength={1000}
                        value={editResearchGuidance}
                        onChange={(e) => setEditResearchGuidance(e.target.value)}
                        placeholder="e.g. Follow linked arXiv papers and official GitHub benchmarks"
                        className="mt-1 w-full rounded border border-slate-300 bg-white p-2 dark:border-slate-700 dark:bg-slate-950"
                      />
                    </div>
                  </div>
                  <div>
                    <div className="flex items-center justify-between gap-2">
                      <label className="block font-medium">
                        Standing Curation Instructions (v{liveEditingFeed.config_version})
                      </label>
                      <span
                        data-testid="feed-instructions-token-count"
                        className={`font-mono text-[11px] ${
                          combinedTokens > FEED_INSTRUCTIONS_BUDGET
                            ? "font-semibold text-rose-600 dark:text-rose-400"
                            : "text-slate-500"
                        }`}
                      >
                        ~{combinedTokens} / {FEED_INSTRUCTIONS_BUDGET} tokens ({remainingCombined}{" "}
                        remaining incl. {activeNotes.length} note
                        {activeNotes.length === 1 ? "" : "s"})
                      </span>
                    </div>
                    <textarea
                      data-testid="curation-instructions-input"
                      rows={4}
                      value={editInstructions}
                      onChange={(e) => setEditInstructions(e.target.value)}
                      placeholder="e.g. Prioritize deep technical postmortems; skip weekly sponsor roundups."
                      className="mt-1 w-full rounded border border-slate-300 bg-white p-2 dark:border-slate-700 dark:bg-slate-950"
                    />
                    {combinedTokens > FEED_INSTRUCTIONS_BUDGET && (
                      <p className="mt-1 text-[11px] text-rose-600 dark:text-rose-400">
                        Combined standing instructions + active notes exceed the{" "}
                        {FEED_INSTRUCTIONS_BUDGET}-token budget. Shorten instructions or
                        archive/promote notes before saving.
                      </p>
                    )}
                  </div>

                  {/* 1g Active Feed Notes & Promotion */}
                  <div
                    data-testid="edit-feed-notes-section"
                    className="space-y-2 rounded-md border border-indigo-200 bg-indigo-50/50 p-3 dark:border-indigo-900 dark:bg-indigo-950/30"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-indigo-950 dark:text-indigo-200">
                        Active Feed Notes &amp; Promotion ({activeNotes.length} /{" "}
                        {MAX_ACTIVE_FEED_INSTRUCTIONS})
                      </span>
                      {selectedPromoteIds.length > 0 && (
                        <button
                          type="button"
                          data-testid="open-promote-preview-btn"
                          disabled={!isOnline}
                          onClick={handleOpenPromotePreview}
                          className="rounded bg-indigo-600 px-2.5 py-1 font-medium text-white hover:bg-indigo-700 disabled:opacity-40"
                        >
                          Promote Selected ({selectedPromoteIds.length}) → Standing Instructions
                        </button>
                      )}
                    </div>

                    {activeNotes.length === 0 ? (
                      <p className="text-[11px] italic text-slate-500">
                        No active notes on this feed.
                      </p>
                    ) : (
                      <ul className="space-y-1">
                        {activeNotes.map((note) => {
                          const checked = selectedPromoteIds.includes(note.id);
                          return (
                            <li
                              key={note.id}
                              className="flex items-center justify-between gap-2 rounded border border-indigo-200/80 bg-white px-2 py-1 dark:border-indigo-900 dark:bg-slate-900"
                            >
                              <label className="flex min-w-0 flex-1 items-center gap-2">
                                <input
                                  type="checkbox"
                                  data-testid={`select-promote-note-${note.id}`}
                                  checked={checked}
                                  onChange={(e) => {
                                    setSelectedPromoteIds((prev) =>
                                      e.target.checked
                                        ? [...prev, note.id]
                                        : prev.filter((id) => id !== note.id),
                                    );
                                  }}
                                />
                                <span className="truncate">{note.reason_text}</span>
                              </label>
                              <button
                                type="button"
                                data-testid={`edit-archive-note-btn-${note.id}`}
                                onClick={() => void handleModalArchiveNote(note.id)}
                                className="shrink-0 rounded border border-slate-300 px-1.5 py-0.5 text-[11px] text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
                              >
                                Archive
                              </button>
                            </li>
                          );
                        })}
                      </ul>
                    )}

                    <div className="flex items-center gap-1.5">
                      <input
                        type="text"
                        maxLength={500}
                        data-testid="edit-add-note-input"
                        value={modalNewNoteText}
                        onChange={(e) => setModalNewNoteText(e.target.value)}
                        placeholder="Add an active feed note…"
                        className="flex-1 rounded border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-950"
                      />
                      <button
                        type="button"
                        data-testid="edit-add-note-btn"
                        disabled={!canAddModalNote}
                        onClick={() => void handleModalAddNote()}
                        className="rounded border border-indigo-400 bg-white px-2.5 py-1 font-medium text-indigo-900 hover:bg-indigo-100 disabled:opacity-40 dark:border-indigo-700 dark:bg-slate-900 dark:text-indigo-200"
                      >
                        Add Note
                      </button>
                    </div>

                    {promoteOpen && (
                      <div
                        data-testid="promote-notes-panel"
                        className="space-y-2 rounded border border-indigo-300 bg-white p-2.5 dark:border-indigo-800 dark:bg-slate-900"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="font-semibold text-indigo-900 dark:text-indigo-200">
                            Editable Standing Instructions Preview
                          </span>
                          <span
                            data-testid="promote-token-count"
                            className={`font-mono text-[11px] ${
                              promoteOverBudget
                                ? "font-semibold text-rose-600 dark:text-rose-400"
                                : "text-slate-500"
                            }`}
                          >
                            ~{promoteCombinedTokens} / {FEED_INSTRUCTIONS_BUDGET} tokens (
                            {Math.max(0, FEED_INSTRUCTIONS_BUDGET - promoteCombinedTokens)}{" "}
                            remaining)
                          </span>
                        </div>
                        <textarea
                          data-testid="promote-preview-textarea"
                          rows={4}
                          value={promoteDraft}
                          onChange={(e) => setPromoteDraft(e.target.value)}
                          className="w-full rounded border border-slate-300 bg-white p-2 dark:border-slate-700 dark:bg-slate-950"
                        />
                        <label className="flex items-center gap-2 text-[11px]">
                          <input
                            type="checkbox"
                            data-testid="promote-re-enrich-checkbox"
                            checked={promoteReEnrichUnread}
                            onChange={(e) => setPromoteReEnrichUnread(e.target.checked)}
                          />
                          Re-enrich unread items after promoting
                        </label>
                        <div className="flex justify-end gap-2">
                          <button
                            type="button"
                            onClick={() => setPromoteOpen(false)}
                            className="rounded border border-slate-300 px-2.5 py-1 font-medium dark:border-slate-700"
                          >
                            Cancel Promotion
                          </button>
                          <button
                            type="button"
                            data-testid="confirm-promote-notes-btn"
                            disabled={!isOnline || promoteBusy || promoteOverBudget}
                            onClick={() => void submitPromoteNotes()}
                            className="rounded bg-indigo-600 px-2.5 py-1 font-medium text-white hover:bg-indigo-700 disabled:opacity-40"
                          >
                            {promoteBusy ? "Promoting…" : "Confirm Promote"}
                          </button>
                        </div>
                      </div>
                    )}

                    {promoteStatus && (
                      <p
                        role="status"
                        data-testid="promote-notes-status"
                        className="text-[11px] text-emerald-700 dark:text-emerald-400"
                      >
                        {promoteStatus}
                      </p>
                    )}

                    <div>
                      <button
                        type="button"
                        data-testid="archived-notes-history-toggle"
                        disabled={!isOnline}
                        onClick={() => void handleToggleArchivedHistory()}
                        className="text-[11px] font-medium text-indigo-700 hover:underline disabled:opacity-40 dark:text-indigo-300"
                      >
                        {archivedHistoryOpen ? "▾" : "▸"} Archived / Promoted Notes History
                      </button>
                      {archivedHistoryOpen && (
                        <div
                          data-testid="archived-notes-history-list"
                          className="mt-1.5 space-y-1 rounded border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-950"
                        >
                          {archivedLoading ? (
                            <p className="text-[11px] text-slate-500">Loading history…</p>
                          ) : archivedHistory.length === 0 ? (
                            <p className="text-[11px] italic text-slate-500">
                              No archived or promoted notes yet.
                            </p>
                          ) : (
                            archivedHistory.map((h) => {
                              const promotedVer = h.payload?.promoted_to_config_version;
                              return (
                                <div
                                  key={h.id}
                                  className="flex items-center justify-between gap-2 text-[11px] text-slate-600 dark:text-slate-300"
                                >
                                  <span className="truncate">{h.reason_text}</span>
                                  <span className="shrink-0 font-mono text-[10px] text-slate-400">
                                    {typeof promotedVer === "number"
                                      ? `Promoted → v${promotedVer}`
                                      : "Archived"}
                                  </span>
                                </div>
                              );
                            })
                          )}
                        </div>
                      )}
                    </div>
                  </div>

                  {conflictState && (
                    <div
                      data-testid="conflict-diff-dialog"
                      className="rounded-md border border-amber-300 bg-amber-50 p-3 dark:border-amber-800 dark:bg-amber-950/50"
                    >
                      <p className="font-semibold text-amber-900 dark:text-amber-200">
                        Version Conflict (HTTP 409): server is now at v{conflictState.serverVersion}
                      </p>
                      <div className="mt-2 grid gap-2 md:grid-cols-2">
                        <div>
                          <div className="font-medium text-slate-600 dark:text-slate-300">
                            Server version
                          </div>
                          <pre className="mt-1 whitespace-pre-wrap rounded bg-white p-2 dark:bg-slate-900">
                            {conflictState.serverInstructions || "(empty)"}
                          </pre>
                        </div>
                        <div>
                          <div className="font-medium text-slate-600 dark:text-slate-300">
                            Your draft
                          </div>
                          <pre className="mt-1 whitespace-pre-wrap rounded bg-white p-2 dark:bg-slate-900">
                            {conflictState.draftInstructions || "(empty)"}
                          </pre>
                        </div>
                      </div>
                      <div className="mt-2 flex gap-2">
                        <button
                          type="button"
                          data-testid="conflict-overwrite-btn"
                          onClick={() =>
                            conflictState.mode === "promote"
                              ? void submitPromoteNotes(
                                  conflictState.serverVersion,
                                  conflictState.draftInstructions,
                                )
                              : void submitEditPatch(
                                  conflictState.serverVersion,
                                  conflictState.draftInstructions,
                                )
                          }
                          className="rounded bg-amber-700 px-2.5 py-1 font-medium text-white"
                        >
                          Overwrite with my draft
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            setEditInstructions(conflictState.serverInstructions);
                            setPromoteDraft(conflictState.serverInstructions);
                            setEditingFeed({
                              ...liveEditingFeed,
                              config_version: conflictState.serverVersion,
                              curation_instructions: conflictState.serverInstructions,
                            });
                            setConflictState(null);
                          }}
                          className="rounded border border-amber-400 px-2.5 py-1 font-medium"
                        >
                          Reload server version
                        </button>
                      </div>
                    </div>
                  )}

                  {editError && <p className="text-rose-600">{editError}</p>}

                  <div className="flex justify-end gap-2 pt-2">
                    <button
                      type="button"
                      onClick={() => {
                        setEditingFeed(null);
                        setConflictState(null);
                      }}
                      className="rounded border border-slate-300 px-3 py-1.5 font-medium dark:border-slate-700"
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      data-testid="save-feed-edit-btn"
                      disabled={instructionsChangedAndOverBudget}
                      onClick={() => void submitEditPatch()}
                      className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700 disabled:opacity-40"
                    >
                      Save Changes
                    </button>
                  </div>
                </div>
              </div>
            </div>
          );
        })()}
    </div>
  );
}
