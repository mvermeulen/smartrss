/**
 * Unit tests for Milestone 1f frontend UI, detached search, API/normalizer,
 * and shared-vector cluster representative comparator parity (`1f-T14`, `F-08`).
 */

import { readFileSync } from "node:fs";
import path from "node:path";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SmartRSSApiClient } from "../../api/client";
import {
  DEFAULT_APP_SETTINGS,
  normalizeItemResearchSources,
  normalizeSyncAppSettings,
  normalizeSyncItem,
} from "../../api/normalize";
import { FeedManagerView } from "../../components/feeds/FeedManagerView";
import { ReadingPane } from "../../components/reader/ReadingPane";
import { CurationSettingsPanel } from "../../components/settings/CurationSettingsPanel";
import { buildGroupedEntries, compareRepresentativePriority } from "../../reader/clusterGrouping";
import { LocalSearchIndex } from "../../search/localSearch";
import type { AppSettingsUpdateRequest, FeedResponse, FeedUpdateRequest } from "../../types/api";
import type { SyncAppSettingsDTO, SyncClusterDTO } from "../../types/sync";
import { makeCategory, makeFeed, makeLocalItem } from "../fixtures/syncFactories";

afterEach(() => {
  cleanup();
});

const SHARED_REP_FIXTURE_PATH = path.resolve(
  __dirname,
  "../../../../backend/tests/fixtures/clustering/representative_priority_vectors.json",
);

function makeAppSettings(overrides: Partial<SyncAppSettingsDTO> = {}): SyncAppSettingsDTO {
  return {
    ...DEFAULT_APP_SETTINGS,
    updated_at: "2026-11-30T12:00:00.000Z",
    ...overrides,
  };
}

function makeFeedResponse(overrides: Partial<FeedResponse> = {}): FeedResponse {
  const base = makeFeed();
  return {
    id: base.id,
    category_id: base.category_id,
    feed_url: base.feed_url,
    site_url: base.site_url,
    title: base.title,
    status: base.status,
    health_state: base.health_state,
    poll_interval_minutes: base.poll_interval_minutes,
    last_fetched_at: null,
    last_success_at: null,
    next_fetch_at: null,
    consecutive_errors: 0,
    last_error: null,
    initial_backfill_done: true,
    expiration_days_override: null,
    fetch_full_text: true,
    research_policy: base.research_policy,
    curation_instructions: "",
    config_version: 1,
    field_updated_at: {},
    created_at: base.updated_at,
    updated_at: base.updated_at,
    ...overrides,
  };
}

describe("1f-T14: ReadingPane Dig Deeper, rich source pills, XSS safety & inline PDF recovery", () => {
  it("handles Dig Deeper online, offline, and globally disabled states", async () => {
    const feed = makeFeed({
      id: "feed-1",
      title: "Papers Feed",
      research_policy: { enabled: false, fetch_pdfs: false, guidance: "", max_hops: 1 },
    });
    const item = makeLocalItem({
      id: "item-1",
      feed_id: feed.id,
      title: "FlashAttention-4 Analysis",
    });

    const triggerItemResearch = vi.fn().mockResolvedValue({
      item_id: item.id,
      job_id: 42,
      status: "queued",
      force_refetch: true,
    });
    const onSyncAfterOnlineWrite = vi.fn().mockResolvedValue(undefined);
    const apiClient = { triggerItemResearch } as unknown as SmartRSSApiClient;

    // 1. Offline -> disabled with "Requires server connection"
    const { rerender } = render(
      <ReadingPane
        item={item}
        isArchiveOnly={false}
        feed={feed}
        categories={[]}
        appSettings={makeAppSettings({ research_enabled: true })}
        isOnline={false}
        apiClient={apiClient}
        onToggleRead={vi.fn()}
        onToggleStar={vi.fn()}
        onOpenExternal={vi.fn()}
        onMutateFeedField={vi.fn()}
        onSyncAfterOnlineWrite={onSyncAfterOnlineWrite}
      />,
    );
    const offlineBtn = screen.getByTestId("dig-deeper-btn");
    expect(offlineBtn).toBeDisabled();
    expect(offlineBtn.getAttribute("title")).toContain("Requires server connection");

    // 2. Online but research_enabled=false -> disabled with Settings tooltip
    rerender(
      <ReadingPane
        item={item}
        isArchiveOnly={false}
        feed={feed}
        categories={[]}
        appSettings={makeAppSettings({ research_enabled: false })}
        isOnline={true}
        apiClient={apiClient}
        onToggleRead={vi.fn()}
        onToggleStar={vi.fn()}
        onOpenExternal={vi.fn()}
        onMutateFeedField={vi.fn()}
        onSyncAfterOnlineWrite={onSyncAfterOnlineWrite}
      />,
    );
    const disabledBtn = screen.getByTestId("dig-deeper-btn");
    expect(disabledBtn).toBeDisabled();
    expect(disabledBtn.getAttribute("title")).toContain("disabled in Settings");

    // 3. Online and research_enabled=true -> enabled, triggers POST /research + toast + sync
    rerender(
      <ReadingPane
        item={item}
        isArchiveOnly={false}
        feed={feed}
        categories={[]}
        appSettings={makeAppSettings({ research_enabled: true })}
        isOnline={true}
        apiClient={apiClient}
        onToggleRead={vi.fn()}
        onToggleStar={vi.fn()}
        onOpenExternal={vi.fn()}
        onMutateFeedField={vi.fn()}
        onSyncAfterOnlineWrite={onSyncAfterOnlineWrite}
      />,
    );
    const enabledBtn = screen.getByTestId("dig-deeper-btn");
    expect(enabledBtn).toBeEnabled();
    fireEvent.click(enabledBtn);

    await waitFor(() => {
      expect(triggerItemResearch).toHaveBeenCalledWith(item.id, {
        force_refetch: true,
        include_pdfs: false,
      });
    });
    expect(screen.getByTestId("re-enrich-toast").textContent).toContain("Research queued");
    expect(onSyncAfterOnlineWrite).toHaveBeenCalledTimes(1);
  });

  it("renders rich research_sources pills, rejects javascript: URLs, renders plain-text research_context, and supports 1-click PDF enable + Dig Deeper", async () => {
    const feed = makeFeed({
      id: "feed-pdf",
      title: "ML Blog",
      research_policy: { enabled: true, fetch_pdfs: false, guidance: "", max_hops: 1 },
    });
    const item = makeLocalItem({
      id: "item-rich",
      feed_id: feed.id,
      title: "Paper Review",
      enrichment: {
        status: "completed",
        tldr: "Overview of scaling paper.",
        takeaways: ["Point A", "Point B"],
        depth_type: "paper-report",
        relevance_tier: 5,
        relevance_rationale: "Core research interest.",
        research_context: "Paper proves <img src=x onerror=alert(1)> 2.4x speedup on 128K context.",
        model_name: "qwen3.5",
        created_at: "2026-11-30T12:00:00.000Z",
      },
      research_sources: [
        {
          id: "src-1",
          source_url: "https://arxiv.org/pdf/2601.12345.pdf",
          source_type: "arxiv",
          title: "Scaling Laws Monograph",
          fetch_status: "ok",
          page_count: 50,
          content_bytes: 2_516_582,
          truncated: true,
          error_message: null,
        },
        {
          id: "src-2",
          source_url: "javascript:alert(document.cookie)",
          source_type: "html",
          title: "Malicious Link",
          fetch_status: "failed",
          error_message: "Blocked unsafe URL",
        },
        {
          id: "src-3",
          source_url: "https://example.org/benchmark.pdf",
          source_type: "pdf",
          title: "Benchmark Appendix PDF",
          fetch_status: "skipped_guardrail",
          error_message: "PDF fetching is disabled for this feed",
        },
      ],
    });

    const onMutateFeedField = vi.fn();
    const triggerItemResearch = vi.fn().mockResolvedValue({
      item_id: item.id,
      job_id: 99,
      status: "queued",
      force_refetch: true,
    });
    const apiClient = { triggerItemResearch } as unknown as SmartRSSApiClient;

    render(
      <ReadingPane
        item={item}
        isArchiveOnly={false}
        feed={feed}
        categories={[]}
        appSettings={makeAppSettings({ research_enabled: true })}
        isOnline={true}
        apiClient={apiClient}
        onToggleRead={vi.fn()}
        onToggleStar={vi.fn()}
        onOpenExternal={vi.fn()}
        onMutateFeedField={onMutateFeedField}
      />,
    );

    // 1. Plain-text research_context: HTML payload is rendered literally as text, zero <img> elements
    const callout = screen.getByTestId("research-context-callout");
    expect(callout.textContent).toContain("<img src=x onerror=alert(1)>");
    expect(callout.querySelector("img")).toBeNull();

    // 2. Rich arXiv pill shows badge, link, page count truncated, and MB size
    const pill0 = screen.getByTestId("research-source-pill-0");
    expect(pill0.textContent).toContain("arXiv");
    expect(pill0.textContent).toContain("50p truncated");
    expect(pill0.textContent).toContain("2.4 MB");
    const link0 = pill0.querySelector("a");
    expect(link0?.getAttribute("href")).toBe("https://arxiv.org/pdf/2601.12345.pdf");

    // 3. javascript: URL is rejected (no <a> rendered) and Failed badge shows tooltip
    const pill1 = screen.getByTestId("research-source-pill-1");
    expect(pill1.querySelector("a")).toBeNull();
    expect(screen.getByTestId("research-source-status-1").textContent).toBe("Failed");
    expect(screen.getByTestId("research-source-status-1").getAttribute("title")).toBe(
      "Blocked unsafe URL",
    );

    // 4. Skipped PDF pill shows contextual 1-click recovery button
    const enableBtn = screen.getByTestId("enable-pdfs-dig-deeper-btn");
    fireEvent.click(enableBtn);
    expect(onMutateFeedField).toHaveBeenCalledWith(feed, "research_policy.fetch_pdfs", true);
    await waitFor(() => {
      expect(triggerItemResearch).toHaveBeenCalledWith(item.id, {
        force_refetch: true,
        include_pdfs: true,
      });
    });
  });
});

describe("1f-T14: FeedManagerView research_policy changed-fields-only PATCH (U-21)", () => {
  it("omits research_policy when unchanged, sends research_policy only when modified, and shows global hops cap hint", async () => {
    const cat = makeCategory({ id: "cat-1", name: "ML", sort_order: 0 });
    const feed = makeFeed({
      id: "feed-ml",
      title: "ML Weekly",
      category_id: cat.id,
      research_policy: { enabled: false, fetch_pdfs: false, guidance: "", max_hops: 1 },
    });

    const patches: Array<{ id: string; body: FeedUpdateRequest }> = [];
    const apiClient = {
      listFeeds: vi.fn().mockResolvedValue([]),
      updateFeed: vi.fn(async (id: string, body: FeedUpdateRequest) => {
        patches.push({ id, body });
        return makeFeedResponse({ id });
      }),
    } as unknown as SmartRSSApiClient;

    render(
      <FeedManagerView
        isOnline={true}
        apiClient={apiClient}
        categories={[cat]}
        feeds={[feed]}
        appSettings={makeAppSettings({ research_max_hops_cap: 1 })}
        onSyncAfterOnlineWrite={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    // 1. Edit ONLY title -> research_policy MUST NOT be in PATCH payload (U-21)
    fireEvent.click(screen.getByTestId("edit-feed-btn-feed-ml"));
    fireEvent.change(screen.getByTestId("edit-feed-title-input"), {
      target: { value: "ML Weekly Renamed" },
    });
    fireEvent.click(screen.getByTestId("save-feed-edit-btn"));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]?.body).toEqual({ title: "ML Weekly Renamed" });
    expect("research_policy" in (patches[0]?.body ?? {})).toBe(false);

    // 2. Edit research_policy fields -> sends ONLY research_policy, shows global cap hint for max_hops=2
    fireEvent.click(screen.getByTestId("edit-feed-btn-feed-ml"));
    fireEvent.click(screen.getByTestId("edit-feed-research-enabled"));
    fireEvent.click(screen.getByTestId("edit-feed-research-fetch-pdfs"));
    fireEvent.change(screen.getByTestId("edit-feed-research-max-hops"), {
      target: { value: "2" },
    });
    expect(screen.getByTestId("edit-feed-hops-cap-hint")).toBeVisible();
    fireEvent.change(screen.getByTestId("edit-feed-research-guidance"), {
      target: { value: "Follow arXiv papers and GitHub benchmarks" },
    });
    fireEvent.click(screen.getByTestId("save-feed-edit-btn"));

    await waitFor(() => expect(patches).toHaveLength(2));
    expect(patches[1]?.body).toEqual({
      research_policy: {
        enabled: true,
        fetch_pdfs: true,
        max_hops: 2,
        guidance: "Follow arXiv papers and GitHub benchmarks",
      },
    });
  });
});

describe("1f-T14: CurationSettingsPanel Mini-Research & PDF Guardrails", () => {
  it("validates numeric bounds client-side and submits all 8 research_* settings via PATCH", async () => {
    const sentUpdates: AppSettingsUpdateRequest[] = [];
    const apiClient = {
      getInterestProfile: vi.fn().mockResolvedValue({
        version: 1,
        profile_markdown: "# Interests",
        estimated_tokens: 5,
        budget_tokens: 800,
        created_at: "2026-11-30T12:00:00.000Z",
      }),
      listPrompts: vi.fn().mockResolvedValue([]),
      listPromptVersions: vi.fn().mockResolvedValue([]),
      updateSettings: vi.fn(async (body: AppSettingsUpdateRequest) => {
        sentUpdates.push(body);
        return { ...makeAppSettings(body), llm_unload: null };
      }),
    } as unknown as SmartRSSApiClient;

    const onSettingsUpdated = vi.fn().mockResolvedValue(undefined);

    render(
      <CurationSettingsPanel
        isOnline={true}
        apiClient={apiClient}
        appSettings={makeAppSettings()}
        cachedInterestProfile={null}
        onSettingsUpdated={onSettingsUpdated}
      />,
    );

    // Invalid max_pdf_mb (99 > 50) disables submit and shows error
    fireEvent.change(screen.getByTestId("research-max-pdf-mb-input"), {
      target: { value: "99" },
    });
    expect(screen.getByTestId("research-settings-error").textContent).toContain("1 and 50 MB");
    expect(screen.getByTestId("save-research-settings-btn")).toBeDisabled();

    // Fix to valid bounds and toggle auto-heuristic
    fireEvent.change(screen.getByTestId("research-max-pdf-mb-input"), {
      target: { value: "25" },
    });
    fireEvent.change(screen.getByTestId("research-max-pdf-pages-input"), {
      target: { value: "75" },
    });
    fireEvent.click(screen.getByTestId("research-auto-heuristic-checkbox"));
    expect(screen.getByTestId("save-research-settings-btn")).toBeEnabled();

    fireEvent.click(screen.getByTestId("save-research-settings-btn"));
    await waitFor(() => expect(sentUpdates).toHaveLength(1));
    expect(sentUpdates[0]).toEqual({
      research_enabled: true,
      research_auto_heuristic_enabled: true,
      research_max_sources_per_item: 2,
      research_max_pdf_mb: 25,
      research_max_html_mb: 5,
      research_max_pdf_pages: 75,
      research_max_hops_cap: 1,
      research_timeout_seconds: 30,
    });
    expect(screen.getByTestId("research-settings-status").textContent).toContain("saved");
    expect(onSettingsUpdated).toHaveBeenCalledTimes(1);
  });
});

describe("1f-T14: Detached LocalSearchIndex indexes research_context & research_source_titles", () => {
  it("matches terms in research_context and research_sources[].title with safe highlighted snippets", () => {
    const idx = new LocalSearchIndex();
    const researchedItem = makeLocalItem({
      id: "item-res",
      title: "Weekly Systems Digest",
      lead_excerpt: "A brief commentary on recent database releases.",
      enrichment: {
        status: "completed",
        tldr: "Digest covering kernel changes.",
        takeaways: ["Takeaway 1", "Takeaway 2"],
        depth_type: "paper-report",
        relevance_tier: 5,
        relevance_rationale: "High relevance.",
        research_context: "Primary benchmark proves WarpFluxZero achieves 3.1x NVMe throughput.",
      },
      research_sources: [
        {
          id: "rs-1",
          source_url: "https://arxiv.org/pdf/2601.88888.pdf",
          source_type: "arxiv",
          title: "HeliosPaperMonograph on Storage Engines",
          fetch_status: "ok",
        },
      ],
    });
    const failedItem = makeLocalItem({
      id: "item-fail",
      title: "Unrelated Post",
      enrichment: {
        status: "failed",
        tldr: null,
        takeaways: [],
        depth_type: null,
        relevance_tier: null,
        relevance_rationale: null,
        research_context: "WarpFluxZero should not match failed enrichments",
      },
    });

    idx.rebuild([researchedItem, failedItem]);

    const resCtx = idx.search({ q: "WarpFluxZero" });
    expect(resCtx.total).toBe(1);
    expect(resCtx.results[0]?.item.id).toBe("item-res");
    expect(resCtx.results[0]?.snippet.length).toBeGreaterThan(0);

    const resTitle = idx.search({ q: "HeliosPaperMonograph" });
    expect(resTitle.total).toBe(1);
    expect(resTitle.results[0]?.item.id).toBe("item-res");
  });
});

describe("1f-T14 (F-08): compareRepresentativePriority parity against shared backend fixture vector", () => {
  interface FixtureMember {
    id: string;
    relevance_tier: number | null;
    enrichment_status: "pending" | "completed" | "inherited" | "failed" | null;
    research_context: string | null;
    extraction_status: "pending" | "ok" | "fallback_rss" | "failed";
    fetched_at: string;
  }
  interface FixtureCase {
    name: string;
    expected_winner_id: string;
    members: FixtureMember[];
  }
  const fixture = JSON.parse(readFileSync(SHARED_REP_FIXTURE_PATH, "utf-8")) as {
    cases: FixtureCase[];
  };

  for (const tc of fixture.cases) {
    it(`matches backend winner for case: ${tc.name}`, () => {
      const items = tc.members.map((m) =>
        makeLocalItem({
          id: m.id,
          cluster_id: "cluster-shared",
          extraction_status: m.extraction_status,
          fetched_at: m.fetched_at,
          enrichment: m.enrichment_status
            ? {
                status: m.enrichment_status,
                tldr: "TL;DR",
                takeaways: ["A", "B"],
                depth_type: "paper-report",
                relevance_tier: m.relevance_tier,
                relevance_rationale: "Why",
                research_context: m.research_context,
              }
            : null,
        }),
      );

      // Direct comparator check
      const sorted = [...items].sort(compareRepresentativePriority);
      expect(sorted[0]?.id).toBe(tc.expected_winner_id);

      // Also verify via buildGroupedEntries fallback when cluster has no representative_item_id
      const cluster: SyncClusterDTO = {
        id: "cluster-shared",
        representative_item_id: null,
        title: "Shared",
        max_relevance_tier: 5,
        item_count: items.length,
        last_seen_at: "2026-11-30T12:00:00.000Z",
      };
      const grouped = buildGroupedEntries({
        items,
        clustersById: new Map([[cluster.id, cluster]]),
        feedsById: new Map(),
        sortKey: "date",
        sortDir: "desc",
        grouped: true,
      });
      expect(grouped[0]?.representative.id).toBe(tc.expected_winner_id);
    });
  }
});

describe("1f-T14: API client & normalizer coverage for research endpoints and settings", () => {
  it("normalizes 8 research_* app_settings defaults, item research_sources, and client calls", async () => {
    const normalizedSettings = normalizeSyncAppSettings({
      default_expiration_days: 30,
      backfill_cap: 10,
      default_poll_interval_minutes: 60,
      updated_at: "2026-11-30T12:00:00Z",
    });
    expect(normalizedSettings.research_enabled).toBe(true);
    expect(normalizedSettings.research_auto_heuristic_enabled).toBe(false);
    expect(normalizedSettings.research_max_pdf_mb).toBe(20);
    expect(normalizedSettings.research_max_hops_cap).toBe(1);

    const normalizedItem = normalizeSyncItem({
      ...makeLocalItem({ id: "AAAA-1111" }),
      research_sources: [
        {
          id: "BBBB-2222",
          source_url: "https://arxiv.org/pdf/2601.12345.pdf",
          source_type: "arxiv",
          title: "Paper",
          fetch_status: "ok",
        },
      ],
    });
    expect(normalizedItem.research_sources[0]?.id).toBe("bbbb-2222");
    expect(normalizedItem.research_sources[0]?.truncated).toBe(false);

    const normalizedDetail = normalizeItemResearchSources({
      item_id: "AAAA-1111",
      inherited_from_item_id: "CCCC-3333",
      sources: [
        {
          id: "DDDD-4444",
          source_url: "https://arxiv.org/pdf/2601.12345.pdf",
          source_type: "arxiv",
          title: "Paper",
          fetch_status: "ok",
          hop_depth: 1,
          fetched_at: "2026-11-30T12:00:00Z",
          excerpt_chars: 1200,
        },
      ],
    });
    expect(normalizedDetail.item_id).toBe("aaaa-1111");
    expect(normalizedDetail.inherited_from_item_id).toBe("cccc-3333");
    expect(normalizedDetail.sources[0]?.fetched_at).toBe("2026-11-30T12:00:00.000Z");

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/research")) {
        return new Response(
          JSON.stringify({
            item_id: "AAAA-1111",
            job_id: 77,
            status: "queued",
            force_refetch: true,
          }),
          { status: 202, headers: { "content-type": "application/json" } },
        );
      }
      return new Response(JSON.stringify(normalizedDetail), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    const client = new SmartRSSApiClient("http://localhost:8080", "tok", fetchMock);
    const trig = await client.triggerItemResearch("AAAA-1111", {
      force_refetch: true,
      include_pdfs: true,
    });
    expect(trig.item_id).toBe("aaaa-1111");
    expect(trig.status).toBe("queued");

    const det = await client.getItemResearchSources("AAAA-1111");
    expect(det.item_id).toBe("aaaa-1111");
    expect(det.sources).toHaveLength(1);
  });
});
