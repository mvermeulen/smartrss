import { useEffect, useMemo, useState, type ChangeEvent, type FormEvent } from "react";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import { estimateTokens } from "../../api/normalize";
import type { FeedResponse, FeedUpdateRequest, OpmlImportResponse } from "../../types/api";
import type { SyncAppSettingsDTO, SyncCategoryDTO, SyncFeedDTO } from "../../types/sync";
import { describeDeferredPoll, formatRelativePollTime } from "./feedSchedule";
import { cleanPastedFeedUrl } from "./feedUrlInput";

const FEED_INSTRUCTIONS_BUDGET = 450;

export function FeedManagerView({
  isOnline,
  apiClient,
  categories,
  feeds,
  appSettings,
  onSyncAfterOnlineWrite,
}: {
  isOnline: boolean;
  apiClient: SmartRSSApiClient | null;
  categories: readonly SyncCategoryDTO[];
  feeds: readonly SyncFeedDTO[];
  appSettings?: SyncAppSettingsDTO | null;
  onSyncAfterOnlineWrite: () => Promise<void>;
}) {
  // Add feed state
  const [newFeedUrl, setNewFeedUrl] = useState("");
  const [newFeedTitle, setNewFeedTitle] = useState("");
  const [newFeedCatId, setNewFeedCatId] = useState("");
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
  const [editResearchEnabled, setEditResearchEnabled] = useState(false);
  const [editResearchFetchPdfs, setEditResearchFetchPdfs] = useState(false);
  const [editResearchMaxHops, setEditResearchMaxHops] = useState(1);
  const [editResearchGuidance, setEditResearchGuidance] = useState("");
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
  } | null>(null);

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
    setEditResearchEnabled(Boolean(feed.research_policy?.enabled));
    setEditResearchFetchPdfs(Boolean(feed.research_policy?.fetch_pdfs));
    setEditResearchMaxHops(
      typeof feed.research_policy?.max_hops === "number" ? feed.research_policy.max_hops : 1,
    );
    setEditResearchGuidance(feed.research_policy?.guidance ?? "");
    setEditInstructions(feed.curation_instructions);
    setEditError(null);
    setConflictState(null);
  };

  const handleAddFeed = async (e: FormEvent) => {
    e.preventDefault();
    if (!apiClient || !isOnline) return;
    setAddStatus(null);
    const cleanedUrl = cleanPastedFeedUrl(newFeedUrl);
    if (cleanedUrl !== newFeedUrl) {
      setNewFeedUrl(cleanedUrl);
    }
    try {
      await apiClient.createFeed({
        feed_url: cleanedUrl,
        title: newFeedTitle.trim() || null,
        category_id: newFeedCatId || null,
      });
      setNewFeedUrl("");
      setNewFeedTitle("");
      setAddStatus("Feed added and queued for polling.");
      await onSyncAfterOnlineWrite();
    } catch (err) {
      setAddStatus(err instanceof Error ? err.message : String(err));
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

  /** Diff-only PATCH (U-21 / D3): sends ONLY fields actually changed by the user! */
  const submitEditPatch = async (overrideVersion?: number, overrideInstructions?: string) => {
    if (!apiClient || !isOnline || !editingFeed) return;
    setEditError(null);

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
              <input
                type="url"
                required
                disabled={!isOnline}
                value={newFeedUrl}
                onChange={(e) => setNewFeedUrl(cleanPastedFeedUrl(e.target.value))}
                placeholder="https://example.com/feed.xml"
                className="w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
              />
              <input
                type="text"
                disabled={!isOnline}
                value={newFeedTitle}
                onChange={(e) => setNewFeedTitle(e.target.value)}
                placeholder="Optional title override"
                className="w-full rounded border border-slate-300 bg-white px-2.5 py-1.5 dark:border-slate-700 dark:bg-slate-950"
              />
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
                      <td className="py-2 pr-3 font-medium">{feed.title}</td>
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
                            disabled={!isOnline}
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

      {/* Edit Feed Modal + 409 Conflict Diff Dialog */}
      {editingFeed && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Edit feed"
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 p-4"
        >
          <div className="w-full max-w-lg rounded-lg border border-slate-200 bg-white p-5 text-xs shadow-xl dark:border-slate-800 dark:bg-slate-900">
            <h2 className="text-base font-semibold">Edit Feed: {editingFeed.title}</h2>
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
                    Standing Curation Instructions (v{editingFeed.config_version})
                  </label>
                  <span
                    data-testid="feed-instructions-token-count"
                    className={`font-mono text-[11px] ${
                      estimateTokens(editInstructions) > FEED_INSTRUCTIONS_BUDGET
                        ? "font-semibold text-amber-700 dark:text-amber-400"
                        : "text-slate-500"
                    }`}
                  >
                    ~{estimateTokens(editInstructions)} / {FEED_INSTRUCTIONS_BUDGET} tokens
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
                {estimateTokens(editInstructions) > FEED_INSTRUCTIONS_BUDGET && (
                  <p className="mt-1 text-[11px] text-amber-700 dark:text-amber-400">
                    Exceeds {FEED_INSTRUCTIONS_BUDGET}-token prompt budget: only the first ~
                    {FEED_INSTRUCTIONS_BUDGET} tokens are sent to the LLM.
                  </p>
                )}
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
                        void submitEditPatch(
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
                        setEditingFeed({
                          ...editingFeed,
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
                  onClick={() => void submitEditPatch()}
                  className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-700"
                >
                  Save Changes
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
