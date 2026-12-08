import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SmartRSSApiClient } from "../../api/client";
import {
  estimateBytesPerToken,
  estimateEffectiveFeedInstructionsTokens,
  estimateTokens,
  FEED_INSTRUCTIONS_BUDGET_TOKENS,
  formatFeedInstructionsSection,
  normalizeFeedInstructionArchiveResponse,
  normalizeFeedInstructionsList,
  normalizeFeedbackList,
  normalizeItemFeedbackResponse,
  normalizePromoteFeedInstructionsResponse,
  normalizePushResponse,
  normalizeSearchItem,
  normalizeSyncAppSettings,
} from "../../api/normalize";
import { FeedManagerView } from "../../components/feeds/FeedManagerView";
import { ReadingPane } from "../../components/reader/ReadingPane";
import { CurationSettingsPanel } from "../../components/settings/CurationSettingsPanel";
import { SmartRSSDB } from "../../db/schema";
import type { LockHandle } from "../../sync/lock";
import {
  enqueueFeedInstructionAdd,
  enqueueFeedInstructionArchive,
  enqueueItemFeedback,
  flushOutbox,
  mintFreshMutationIdsOnRepair,
  prepareOutboxForRestore,
} from "../../sync/outbox";
import {
  applyOutboxToFeed,
  applyOutboxToItem,
  applyOutboxToSearchItem,
  collectProtectedItemIds,
  humanizeRejectionReason,
  mergeFeedSnapshotIntoBase,
  mergeItemSnapshotIntoBase,
  toLocalItemBase,
  toLocalItemDisplay,
} from "../../sync/reconciliation";
import type { SearchItemDTO } from "../../types/api";
import type { SyncPushResponse } from "../../types/sync";
import { makeFeed, makeSyncItem as makeItem } from "../fixtures/syncFactories";

const fakeLock: LockHandle = {
  mode: "web_locks",
  ownerTabId: "tab-1",
  fencingToken: null,
  assertAndRenewInTx: async () => {},
  renewBeforeIo: async () => {},
};

const openDbs: SmartRSSDB[] = [];

function createTestDb(name: string): SmartRSSDB {
  const db = new SmartRSSDB(`test-1g-${name}-${Math.random().toString(36).slice(2)}`);
  openDbs.push(db);
  return db;
}

afterEach(async () => {
  cleanup();
  while (openDbs.length > 0) {
    const db = openDbs.pop();
    if (db) {
      db.close();
      await db.delete();
    }
  }
});

describe("1g-T14: Frontend core sync, density-aware budget parity & overlay", () => {
  it("matches backend density-aware estimateTokens and formatFeedInstructionsSection (GD-01)", () => {
    // Plain prose -> 3.5 bytes/token
    expect(estimateBytesPerToken("hello world simple prose")).toBeCloseTo(3.5, 5);
    expect(estimateTokens("hello world")).toBe(Math.ceil(11 / 3.5));

    // Dense JSON / symbols / non-ASCII -> 2.0 bytes/token
    const dense = '{"id":12345,"code":"CVE-2026-9999"}';
    expect(estimateBytesPerToken(dense)).toBeCloseTo(2.0, 5);
    expect(estimateTokens(dense)).toBe(Math.ceil(new TextEncoder().encode(dense).length / 2.0));

    // Mid-density interpolation
    const mid = "Release v1.2.3 notes for 2026";
    const midBpt = estimateBytesPerToken(mid);
    expect(midBpt).toBeGreaterThan(2.0);
    expect(midBpt).toBeLessThan(3.5);

    // Exact formatFeedInstructionsSection parity with backend prompts.py
    expect(formatFeedInstructionsSection("", [])).toBe("");
    expect(formatFeedInstructionsSection("  Focus on systems.  ", [])).toBe("Focus on systems.");
    expect(formatFeedInstructionsSection("", ["  Skip ads  ", "Boost benchmarks"])).toBe(
      "Active feed notes:\n- Skip ads\n- Boost benchmarks",
    );
    expect(formatFeedInstructionsSection("Focus on systems.", ["Skip ads", "Boost Rust"])).toBe(
      "Standing instructions:\nFocus on systems.\n\nActive feed notes:\n- Skip ads\n- Boost Rust",
    );
    expect(
      estimateEffectiveFeedInstructionsTokens("Focus on systems.", ["Skip ads"]),
    ).toBeGreaterThan(0);
    expect(FEED_INSTRUCTIONS_BUDGET_TOKENS).toBe(450);
  });

  it("enforces monotonic client_seq + strictly increasing client_timestamp on rapid votes (GD-02)", async () => {
    const db = createTestDb("monotonic-votes");
    const item = makeItem({ id: "00000000-0000-0000-0000-000000000101" });
    const base = toLocalItemBase(item, 1);
    await db.items_base.put(base);
    await db.items.put(toLocalItemDisplay(base));

    const sameWallMs = Date.parse("2026-12-01T10:00:00.000Z");
    const r1 = await enqueueItemFeedback(
      db,
      item.id,
      "thumbs_up",
      "Great analysis",
      item.title,
      sameWallMs,
    );
    const r2 = await enqueueItemFeedback(db, item.id, "clear_vote", null, item.title, sameWallMs);
    const r3 = await enqueueItemFeedback(
      db,
      item.id,
      "thumbs_down",
      "Too noisy",
      item.title,
      sameWallMs,
    );

    expect(r1.payload.type).toBe("item_feedback");
    expect(r2.payload.type).toBe("item_feedback");
    expect(r3.payload.type).toBe("item_feedback");
    if (
      r1.payload.type === "item_feedback" &&
      r2.payload.type === "item_feedback" &&
      r3.payload.type === "item_feedback"
    ) {
      expect(r1.payload.client_seq).toBe(1);
      expect(r2.payload.client_seq).toBe(2);
      expect(r3.payload.client_seq).toBe(3);
      expect(Date.parse(r2.payload.client_timestamp)).toBeGreaterThan(
        Date.parse(r1.payload.client_timestamp),
      );
      expect(Date.parse(r3.payload.client_timestamp)).toBeGreaterThan(
        Date.parse(r2.payload.client_timestamp),
      );
    }

    const displayed = await db.items.get(item.id);
    expect(displayed?.user_feedback?.feedback_type).toBe("thumbs_down");
    expect(displayed?.user_feedback?.reason_text).toBe("Too noisy");

    // Protected from eviction while pending in outbox
    const outbox = await db.outbox.toArray();
    expect(collectProtectedItemIds(outbox).has(item.id)).toBe(true);

    // Search item overlay preserves overlaid user_feedback
    const searchItem: SearchItemDTO = {
      id: item.id,
      feed_id: item.feed_id,
      cluster_id: null,
      raw_url: item.raw_url,
      canonical_url: item.canonical_url,
      title: item.title,
      author: item.author,
      published_at: item.published_at,
      fetched_at: item.fetched_at,
      lead_excerpt: item.lead_excerpt,
      extraction_status: item.extraction_status,
      state: item.state,
      is_starred: item.is_starred,
      read_at: null,
      starred_at: null,
      expired_at: null,
      unexpired_at: null,
      read_state_updated_at: item.read_state_updated_at,
      starred_updated_at: item.starred_updated_at,
      ingest_sync_seq: item.ingest_sync_seq,
      enrichment: null,
      tags: [],
      research_sources: [],
      user_feedback: null,
      updated_at: item.updated_at,
    };
    const overlaidSearch = applyOutboxToSearchItem(searchItem, outbox);
    expect(overlaidSearch.user_feedback?.feedback_type).toBe("thumbs_down");
    expect(overlaidSearch.user_feedback?.reason_text).toBe("Too noisy");

    // Clear vote folds to null
    const r4 = await enqueueItemFeedback(db, item.id, "clear_vote", null, item.title, sameWallMs);
    expect(r4.payload.type).toBe("item_feedback");
    const afterClear = await db.items.get(item.id);
    expect(afterClear?.user_feedback).toBeNull();
  });

  it("overlays offline feed_instruction_add + archive, handles budget rollback, re-pair replay (GD-04), and restore journal", async () => {
    const db = createTestDb("feed-notes-overlay");
    const feed = makeFeed({
      id: "00000000-0000-0000-0000-000000000201",
      active_feed_instructions: [
        {
          id: "00000000-0000-0000-0000-000000000901",
          reason_text: "Existing server note",
          created_at: "2026-12-01T09:00:00.000Z",
        },
      ],
    });
    await db.feeds_base.put(feed);
    await db.feeds.put(feed);

    // Offline add + archive of the newly minted instruction_id
    const addRow = await enqueueFeedInstructionAdd(db, feed.id, "Prioritize kernel benchmarks");
    expect(addRow.payload.type).toBe("feed_instruction_add");
    const mintedId =
      addRow.payload.type === "feed_instruction_add" ? addRow.payload.instruction_id : "";
    expect(mintedId).toBeTruthy();

    let liveFeed = await db.feeds.get(feed.id);
    expect(liveFeed?.active_feed_instructions.map((n) => n.reason_text)).toEqual([
      "Existing server note",
      "Prioritize kernel benchmarks",
    ]);

    const archiveRow = await enqueueFeedInstructionArchive(db, feed.id, mintedId);
    expect(archiveRow.payload.type).toBe("feed_instruction_archive");
    liveFeed = await db.feeds.get(feed.id);
    expect(liveFeed?.active_feed_instructions.map((n) => n.reason_text)).toEqual([
      "Existing server note",
    ]);

    // Re-pair mints fresh client_mutation_id while preserving instruction_id & feedback_event_id (GD-04)
    const oldAddMutId = addRow.client_mutation_id;
    await mintFreshMutationIdsOnRepair(db);
    const repaired = await db.outbox.orderBy("local_seq").toArray();
    expect(repaired).toHaveLength(2);
    expect(repaired[0]?.client_mutation_id).not.toBe(oldAddMutId);
    if (repaired[0]?.payload.type === "feed_instruction_add") {
      expect(repaired[0].payload.instruction_id).toBe(mintedId);
    }
    if (repaired[1]?.payload.type === "feed_instruction_archive") {
      expect(repaired[1].payload.feedback_event_id).toBe(mintedId);
    }

    // Flush where add returns superseded (GD-04 idempotent replay) and a third add returns rejected budget_exceeded
    const budgetAdd = await enqueueFeedInstructionAdd(db, feed.id, "Too long note over budget");
    const syncPush = vi.fn(async (): Promise<SyncPushResponse> => {
      const rows = await db.outbox.orderBy("local_seq").toArray();
      return {
        instance_epoch: "00000000-0000-0000-0000-000000000001",
        server_now: "2026-12-01T12:00:00.000Z",
        results: rows.map((r) => {
          if (r.client_mutation_id === budgetAdd.client_mutation_id) {
            return {
              client_mutation_id: r.client_mutation_id,
              outcome: "rejected",
              reason: "feed_instructions_budget_exceeded",
              affected_count: 0,
              current_entity_type: "feed",
              current_entity: {
                id: feed.id,
                status: feed.status,
                category_id: feed.category_id,
                expiration_days_override: feed.expiration_days_override,
                research_policy: feed.research_policy,
                active_feed_instructions: feed.active_feed_instructions,
                config_version: feed.config_version,
                field_updated_at: feed.field_updated_at,
                updated_at: "2026-12-01T12:00:00.000Z",
              },
            };
          }
          if (r.payload.type === "feed_instruction_add") {
            return {
              client_mutation_id: r.client_mutation_id,
              outcome: "superseded",
              reason: "already_applied",
              affected_count: 0,
              current_entity_type: "feed",
              current_entity: {
                id: feed.id,
                status: feed.status,
                category_id: feed.category_id,
                expiration_days_override: feed.expiration_days_override,
                research_policy: feed.research_policy,
                active_feed_instructions: feed.active_feed_instructions,
                config_version: feed.config_version,
                field_updated_at: feed.field_updated_at,
                updated_at: "2026-12-01T12:00:00.000Z",
              },
            };
          }
          return {
            client_mutation_id: r.client_mutation_id,
            outcome: "applied",
            reason: null,
            affected_count: 1,
            current_entity_type: null,
            current_entity: null,
          };
        }),
      };
    });

    const res = await flushOutbox(db, { syncPush } as unknown as SmartRSSApiClient, fakeLock);
    expect(res.status).toBe("ok");

    // Budget rejection rolled back display feed and emitted humanized notification
    const afterFlushFeed = await db.feeds.get(feed.id);
    expect(afterFlushFeed?.active_feed_instructions.map((n) => n.reason_text)).toEqual([
      "Existing server note",
    ]);
    const notifs = await db.sync_notifications.toArray();
    expect(notifs).toHaveLength(1);
    expect(notifs[0]?.detail).toContain("450 tokens");

    // 48h replay_journal promotion restores item_feedback & feed_instruction_archive entity_keys
    const itemId = "00000000-0000-0000-0000-000000000333";
    await db.replay_journal.put({
      client_mutation_id: "00000000-0000-0000-0000-000000000444",
      acknowledged_at: "2026-12-01T12:00:00.000Z",
      payload: {
        type: "item_feedback",
        client_mutation_id: "00000000-0000-0000-0000-000000000444",
        client_timestamp: "2026-12-01T11:59:00.000Z",
        item_id: itemId,
        feedback_type: "thumbs_up",
        reason_text: "Solid",
        client_seq: 1,
      },
    });
    const prep = await prepareOutboxForRestore(
      db,
      fakeLock,
      Date.parse("2026-12-01T12:30:00.000Z"),
    );
    expect(prep.promotedJournalCount).toBe(2);
    const promoted = await db.outbox.toArray();
    expect(promoted.some((r) => r.entity_key === `item:${itemId}`)).toBe(true);
    expect(promoted.some((r) => r.entity_key === `feed:${feed.id}`)).toBe(true);
  });

  it("normalizes 1g DTOs, search user_feedback, push snapshots, and humanized rejection strings", () => {
    const normSettings = normalizeSyncAppSettings({
      default_expiration_days: 30,
      backfill_cap: 10,
      default_poll_interval_minutes: 60,
      updated_at: "2026-12-01T12:00:00+00:00",
    });
    expect(normSettings.calibration_enabled).toBe(true);
    expect(normSettings.calibration_max_examples).toBe(6);

    const searchNormalized = normalizeSearchItem({
      id: "AAAA0000-0000-0000-0000-000000000001",
      feed_id: "BBBB0000-0000-0000-0000-000000000001",
      cluster_id: null,
      raw_url: "https://example.com/a",
      canonical_url: "https://example.com/a",
      title: "Test",
      author: null,
      published_at: null,
      fetched_at: "2026-12-01T12:00:00+00:00",
      lead_excerpt: null,
      extraction_status: "ok",
      state: "unread",
      is_starred: false,
      read_at: null,
      starred_at: null,
      expired_at: null,
      unexpired_at: null,
      read_state_updated_at: "2026-12-01T12:00:00+00:00",
      starred_updated_at: "2026-12-01T12:00:00+00:00",
      ingest_sync_seq: 1,
      enrichment: {
        status: "completed",
        tldr: "TLDR",
        takeaways: ["A"],
        depth_type: "deep-dive",
        relevance_tier: 4,
        relevance_rationale: "Why",
        research_context: null,
        calibration_examples_count: 3,
      },
      tags: [],
      research_sources: [],
      user_feedback: {
        feedback_type: "thumbs_up",
        reason_text: "Good",
        created_at: "2026-12-01T12:01:00+00:00",
      },
      updated_at: "2026-12-01T12:00:00+00:00",
    });
    expect(searchNormalized.user_feedback?.created_at).toBe("2026-12-01T12:01:00.000Z");
    expect(searchNormalized.enrichment?.calibration_examples_count).toBe(3);

    const pushNorm = normalizePushResponse({
      instance_epoch: "AAAA0000-0000-0000-0000-000000000099",
      server_now: "2026-12-01T12:00:00+00:00",
      results: [
        {
          client_mutation_id: "CCCC0000-0000-0000-0000-000000000001",
          outcome: "superseded",
          reason: "stale",
          affected_count: 0,
          current_entity_type: "item",
          current_entity: {
            id: "AAAA0000-0000-0000-0000-000000000001",
            state: "read",
            is_starred: false,
            read_at: "2026-12-01T12:00:00+00:00",
            starred_at: null,
            expired_at: null,
            unexpired_at: null,
            read_state_updated_at: "2026-12-01T12:00:00+00:00",
            starred_updated_at: "2026-12-01T12:00:00+00:00",
            user_feedback: {
              feedback_type: "thumbs_up",
              reason_text: "Kept",
              created_at: "2026-12-01T11:59:00+00:00",
            },
            updated_at: "2026-12-01T12:00:00+00:00",
          },
        },
      ],
    });
    const baseItem = toLocalItemBase(makeItem({ id: "aaaa0000-0000-0000-0000-000000000001" }), 1);
    const mergedItem = mergeItemSnapshotIntoBase(
      baseItem,
      pushNorm.results[0]!.current_entity as never,
    );
    expect(mergedItem.user_feedback?.reason_text).toBe("Kept");

    const baseFeed = makeFeed({ id: "bbbb0000-0000-0000-0000-000000000001" });
    const mergedFeed = mergeFeedSnapshotIntoBase(baseFeed, {
      id: baseFeed.id,
      status: baseFeed.status,
      category_id: null,
      expiration_days_override: null,
      research_policy: baseFeed.research_policy,
      active_feed_instructions: [
        { id: "n-1", reason_text: "Server note", created_at: "2026-12-01T12:00:00.000Z" },
      ],
      config_version: 2,
      field_updated_at: {},
      updated_at: "2026-12-01T12:00:00.000Z",
    });
    expect(mergedFeed.active_feed_instructions).toHaveLength(1);
    expect(applyOutboxToFeed(mergedFeed, []).active_feed_instructions).toHaveLength(1);
    expect(applyOutboxToItem(mergedItem, []).user_feedback?.reason_text).toBe("Kept");

    expect(humanizeRejectionReason("feed_instructions_budget_exceeded")).toContain("450 tokens");
    expect(humanizeRejectionReason("max_feed_instructions_exceeded")).toContain("20 active notes");
    expect(humanizeRejectionReason("instruction_id_conflict")).toContain("conflicted");

    // 1g REST normalizers
    const fbResp = normalizeItemFeedbackResponse({
      item_id: "AAAA",
      event_id: "BBBB",
      user_feedback: {
        feedback_type: "thumbs_up",
        reason_text: "Nice",
        created_at: "2026-12-01T12:00:00+00:00",
      },
    });
    expect(fbResp.item_id).toBe("aaaa");
    expect(fbResp.user_feedback?.created_at).toBe("2026-12-01T12:00:00.000Z");

    const fbList = normalizeFeedbackList({
      events: [
        {
          id: "EV-1",
          target_type: "item",
          target_id: "IT-1",
          target_title: "T",
          feedback_type: "thumbs_up",
          reason_text: null,
          payload: {},
          effective_ts: "2026-12-01T12:00:00+00:00",
          archived_at: null,
          created_at: "2026-12-01T12:00:00+00:00",
        },
      ],
      total: 1,
      limit: 20,
      offset: 0,
    });
    expect(fbList.events[0]?.id).toBe("ev-1");

    const instList = normalizeFeedInstructionsList({
      feed_id: "FD-1",
      curation_instructions: "Standing",
      config_version: 1,
      effective_instructions_estimated_tokens: 10,
      budget_tokens: 450,
      instructions: [
        {
          id: "IN-1",
          reason_text: "Note",
          payload: {},
          effective_ts: "2026-12-01T12:00:00+00:00",
          archived_at: null,
          created_at: "2026-12-01T12:00:00+00:00",
        },
      ],
    });
    expect(instList.feed_id).toBe("fd-1");
    expect(instList.instructions[0]?.id).toBe("in-1");

    const archResp = normalizeFeedInstructionArchiveResponse({
      id: "IN-1",
      feed_id: "FD-1",
      archived_at: "2026-12-01T12:05:00+00:00",
      already_archived: false,
    });
    expect(archResp.archived_at).toBe("2026-12-01T12:05:00.000Z");

    const promResp = normalizePromoteFeedInstructionsResponse({
      feed: {
        id: "FD-1",
        category_id: null,
        feed_url: "https://example.com/rss",
        site_url: null,
        title: "F",
        status: "active",
        health_state: "healthy",
        poll_interval_minutes: 60,
        last_fetched_at: null,
        last_success_at: null,
        next_fetch_at: null,
        consecutive_errors: 0,
        last_error: null,
        initial_backfill_done: true,
        expiration_days_override: null,
        fetch_full_text: true,
        research_policy: { enabled: false, fetch_pdfs: false, guidance: "", max_hops: 1 },
        curation_instructions: "Merged",
        active_feed_instructions: [],
        field_updated_at: {},
        config_version: 2,
        created_at: "2026-12-01T10:00:00+00:00",
        updated_at: "2026-12-01T12:00:00+00:00",
      },
      promoted_count: 1,
      re_enrich_enqueued_count: 0,
      re_enrich_already_active_count: 0,
    });
    expect(promResp.feed.id).toBe("fd-1");
  });
});

describe("1g-T19 (frontend) & 1g-T21: ReadingPane TR-07 labels, retry hints, FeedManager Add Feed policy & Research Recent", () => {
  it("1g-T21: renders Re-summarize vs Dig Deeper tooltips, failed-source hint, inline Retry with Dig Deeper, and calibration badge", async () => {
    const feed = makeFeed({
      id: "feed-1",
      title: "Kernel Weekly",
      curation_instructions: "Focus on Linux scheduler.",
      active_feed_instructions: [
        {
          id: "note-1",
          reason_text: "Boost lockless algorithms",
          created_at: "2026-12-01T10:00:00.000Z",
        },
      ],
    });
    const item = toLocalItemDisplay(
      toLocalItemBase(
        makeItem({
          id: "item-1",
          feed_id: feed.id,
          enrichment: {
            status: "completed",
            tldr: "Scheduler deep dive.",
            takeaways: ["Lower tail latency"],
            depth_type: "deep-dive",
            relevance_tier: 5,
            relevance_rationale: "Matches kernel interests.",
            research_context: null,
            calibration_examples_count: 4,
          },
          research_sources: [
            {
              id: "src-1",
              source_url: "https://arxiv.org/pdf/2601.11111.pdf",
              source_type: "arxiv",
              title: "Scheduler Paper",
              fetch_status: "failed",
              error_message: "Download stalled after 30 s with no data (1.2 MB received)",
            },
          ],
        }),
        1,
      ),
    );

    const reEnrichItem = vi.fn().mockResolvedValue({
      item_id: item.id,
      queued: true,
      job_id: 11,
      after_running_job: null,
    });
    const reEnrichFeedUnread = vi.fn().mockResolvedValue({
      feed_id: feed.id,
      enqueued_count: 7,
      already_active_count: 1,
    });
    const triggerItemResearch = vi.fn().mockResolvedValue({
      item_id: item.id,
      job_id: 12,
      status: "queued",
      force_refetch: true,
    });
    const apiClient = {
      reEnrichItem,
      reEnrichFeedUnread,
      triggerItemResearch,
    } as unknown as SmartRSSApiClient;
    const onSubmitFeedback = vi.fn();
    const onAddFeedNote = vi.fn();

    render(
      <ReadingPane
        item={item}
        isArchiveOnly={false}
        feed={feed}
        categories={[]}
        isOnline={true}
        apiClient={apiClient}
        onToggleRead={vi.fn()}
        onToggleStar={vi.fn()}
        onOpenExternal={vi.fn()}
        onMutateFeedField={vi.fn()}
        onSubmitFeedback={onSubmitFeedback}
        onAddFeedNote={onAddFeedNote}
      />,
    );

    // Distinct Re-summarize vs Dig Deeper labels and tooltips (TR-07)
    const reSumBtn = screen.getByTestId("re-enrich-item-btn");
    expect(reSumBtn).toHaveTextContent("Re-summarize");
    expect(reSumBtn).toHaveAttribute("title", expect.stringMatching(/does not re-fetch links/i));

    const digBtn = screen.getByTestId("dig-deeper-btn");
    expect(digBtn).toHaveTextContent("Dig Deeper");
    expect(digBtn).toHaveAttribute("title", expect.stringMatching(/incl\. PDFs/i));

    // Calibration badge visible (GD-07)
    expect(screen.getByTestId("enrichment-calibration-badge")).toHaveTextContent(
      "Calibrated with 4 examples",
    );

    // Clicking Re-summarize on item with failed source includes Dig Deeper tip (TR-07)
    fireEvent.click(reSumBtn);
    await waitFor(() => {
      expect(screen.getByTestId("re-enrich-toast")).toHaveTextContent(/use Dig Deeper/i);
    });

    // Inline "Retry with Dig Deeper" on failed source pill triggers Dig Deeper with include_pdfs=true (TR-07, TR-04)
    const retryPillBtn = screen.getByTestId("retry-source-dig-deeper-btn-0");
    expect(retryPillBtn).toHaveTextContent("Retry with Dig Deeper");
    fireEvent.click(retryPillBtn);
    await waitFor(() => {
      expect(triggerItemResearch).toHaveBeenCalledWith(item.id, {
        force_refetch: true,
        include_pdfs: true,
      });
    });

    // Separated Curation Feedback strip triggers vote + inline Feed Notes drawer calls both item + feed re-enrich (GD-08)
    fireEvent.click(screen.getByTestId("feedback-thumbs-up-btn"));
    expect(onSubmitFeedback).toHaveBeenCalledWith("thumbs_up", null);

    fireEvent.click(screen.getByTestId("feed-notes-toggle-btn"));
    expect(screen.getByTestId("feed-notes-drawer")).toBeVisible();
    expect(screen.getByTestId("feed-notes-budget-meter")).toHaveTextContent(/450 tokens used/);

    fireEvent.change(screen.getByTestId("add-feed-note-input"), {
      target: { value: "Prefer eBPF deep-dives" },
    });
    fireEvent.click(screen.getByTestId("add-feed-note-btn"));
    expect(onAddFeedNote).toHaveBeenCalledWith(feed, "Prefer eBPF deep-dives");

    fireEvent.click(screen.getByTestId("re-enrich-item-and-unread-btn"));
    await waitFor(() => {
      expect(reEnrichFeedUnread).toHaveBeenCalledWith(feed.id, 50);
      expect(screen.getByTestId("re-enrich-toast")).toHaveTextContent(
        /Queued this item plus 7 unread item\(s\)/,
      );
    });
  });

  it("1g-T19 & 1g-T21: FeedManagerView Add Feed sends research_policy and Research Recent shows count toast", async () => {
    const feed = makeFeed({
      id: "feed-2",
      title: "arXiv Systems",
      active_feed_instructions: [
        {
          id: "n-1",
          reason_text: "Boost distributed systems",
          created_at: "2026-12-01T10:00:00.000Z",
        },
      ],
    });
    const createFeed = vi.fn().mockResolvedValue({ ...feed, id: "feed-new" });
    const researchRecentFeedItems = vi.fn().mockResolvedValue({
      feed_id: feed.id,
      enqueued_count: 4,
      already_active_count: 1,
      skipped_existing_count: 2,
    });
    const apiClient = {
      listFeeds: vi.fn().mockResolvedValue([]),
      createFeed,
      researchRecentFeedItems,
    } as unknown as SmartRSSApiClient;

    render(
      <FeedManagerView
        isOnline={true}
        apiClient={apiClient}
        categories={[]}
        feeds={[feed]}
        onSyncAfterOnlineWrite={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    // Note count badge visible in feeds table
    expect(screen.getByTestId(`feed-notes-badge-${feed.id}`)).toHaveTextContent("1 note");

    // Add Feed with Mini-Research Policy toggles checked sends research_policy (TR-05 / 1g-T19)
    fireEvent.change(screen.getByPlaceholderText("https://example.com/feed.xml"), {
      target: { value: "https://systems.example.org/rss.xml" },
    });
    fireEvent.click(screen.getByTestId("add-feed-research-enabled"));
    fireEvent.click(screen.getByTestId("add-feed-research-fetch-pdfs"));
    fireEvent.click(screen.getByRole("button", { name: "Subscribe" }));

    await waitFor(() => {
      expect(createFeed).toHaveBeenCalledWith(
        expect.objectContaining({
          feed_url: "https://systems.example.org/rss.xml",
          research_policy: {
            enabled: true,
            fetch_pdfs: true,
            guidance: "",
            max_hops: 1,
          },
        }),
      );
    });

    // Clicking Research Recent shows exact count toast (TR-05 / 1g-T21)
    fireEvent.click(screen.getByTestId(`research-recent-feed-btn-${feed.id}`));
    await waitFor(() => {
      expect(researchRecentFeedItems).toHaveBeenCalledWith(feed.id, {
        limit: 10,
        include_read: true,
        force_refetch: false,
      });
      expect(screen.getByTestId("feed-re-enrich-status")).toHaveTextContent(
        /Queued mini-research for 4 recent item\(s\).*1 already active, 2 skipped/,
      );
    });
  });

  it("renders Settings stall-timeout help (GD-16) and Calibration & Offline Eval card (OQ-1)", async () => {
    const apiClient = {
      getInterestProfile: vi.fn().mockResolvedValue({
        version: 1,
        profile_markdown: "# Interests",
        estimated_tokens: 5,
        budget_tokens: 800,
        created_at: "2026-12-01T10:00:00.000Z",
      }),
      listPrompts: vi.fn().mockResolvedValue([]),
      listPromptVersions: vi.fn().mockResolvedValue([]),
      getFeedbackSummary: vi.fn().mockResolvedValue({
        labeled_items_total: 12,
        thumbs_up_items: 7,
        thumbs_down_items: 5,
        items_with_reason: 4,
        active_feed_instructions: 2,
        archived_feed_instructions: 1,
        split_cluster_events: 1,
        fetch_pdfs_audit_events: 1,
      }),
      updateSettings: vi.fn().mockResolvedValue({}),
    } as unknown as SmartRSSApiClient;

    render(
      <CurationSettingsPanel
        isOnline={true}
        apiClient={apiClient}
        appSettings={normalizeSyncAppSettings({
          default_expiration_days: 30,
          backfill_cap: 10,
          default_poll_interval_minutes: 60,
          calibration_enabled: true,
          calibration_max_examples: 6,
          updated_at: "2026-12-01T10:00:00.000Z",
        })}
        cachedInterestProfile={null}
        onSettingsUpdated={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    expect(screen.getByText(/Download stall timeout/i)).toBeVisible();
    expect(screen.getByTestId("calibration-status-badge")).toHaveTextContent("Calibration ON");
    await waitFor(() => {
      expect(screen.getByTestId("feedback-summary-counts")).toHaveTextContent("12");
    });
    expect(screen.getByTestId("copy-eval-cmd-1")).toBeVisible();
  });
});

describe("FT-01: Feed Notes drawer trigger only fires on new 'n' presses, never on item selection or sync refresh", () => {
  function makeReadingPaneProps(
    item: ReturnType<typeof toLocalItemDisplay>,
    feed: ReturnType<typeof makeFeed>,
    feedNotesOpenTrigger: number,
  ) {
    return {
      item,
      isArchiveOnly: false,
      feed,
      categories: [],
      isOnline: true,
      apiClient: null,
      onToggleRead: vi.fn(),
      onToggleStar: vi.fn(),
      onOpenExternal: vi.fn(),
      onMutateFeedField: vi.fn(),
      onSubmitFeedback: vi.fn(),
      onAddFeedNote: vi.fn(),
      feedNotesOpenTrigger,
    };
  }

  it("test_ft01_feed_notes_trigger_opens_once_and_item_switch_closes_without_stealing_focus", async () => {
    const feed1 = makeFeed({ id: "feed-ft-1", title: "Feed One" });
    const feed2 = makeFeed({ id: "feed-ft-2", title: "Feed Two" });
    const item1 = toLocalItemDisplay(
      toLocalItemBase(makeItem({ id: "item-ft-1", feed_id: feed1.id, title: "First Article" }), 1),
    );
    const item2 = toLocalItemDisplay(
      toLocalItemBase(makeItem({ id: "item-ft-2", feed_id: feed2.id, title: "Second Article" }), 1),
    );

    const { rerender } = render(<ReadingPane {...makeReadingPaneProps(item1, feed1, 0)} />);
    expect(screen.queryByTestId("feed-notes-drawer")).toBeNull();

    // 1. Trigger 'n' (0 -> 1): opens drawer and focuses input
    rerender(<ReadingPane {...makeReadingPaneProps(item1, feed1, 1)} />);
    expect(screen.getByTestId("feed-notes-drawer")).toBeVisible();
    await waitFor(() => {
      expect(screen.getByTestId("add-feed-note-input")).toHaveFocus();
    });

    // 2. Switch to item2 with the same trigger value (1): drawer closes and input is NOT focused
    (document.activeElement as HTMLElement | null)?.blur();
    rerender(<ReadingPane {...makeReadingPaneProps(item2, feed2, 1)} />);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByTestId("feed-notes-drawer")).toBeNull();
    expect(document.activeElement?.tagName).not.toBe("INPUT");

    // 3. Same-tick trigger then immediate item switch cancels pending focus timer
    rerender(<ReadingPane {...makeReadingPaneProps(item2, feed2, 2)} />);
    rerender(<ReadingPane {...makeReadingPaneProps(item1, feed1, 2)} />);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByTestId("feed-notes-drawer")).toBeNull();
    expect(document.activeElement?.tagName).not.toBe("INPUT");

    // 4. Subsequent 'n' press (2 -> 3) opens drawer and focuses input again
    rerender(<ReadingPane {...makeReadingPaneProps(item1, feed1, 3)} />);
    expect(screen.getByTestId("feed-notes-drawer")).toBeVisible();
    await waitFor(() => {
      expect(screen.getByTestId("add-feed-note-input")).toHaveFocus();
    });
  });

  it("test_ft01_sync_object_refresh_and_remount_do_not_reopen_or_steal_focus", async () => {
    const feed1 = makeFeed({ id: "feed-ft-sync-1", title: "Sync Feed" });
    const item1 = toLocalItemDisplay(
      toLocalItemBase(
        makeItem({ id: "item-ft-sync-1", feed_id: feed1.id, title: "Synced Article" }),
        1,
      ),
    );

    const { rerender, unmount } = render(
      <ReadingPane {...makeReadingPaneProps(item1, feed1, 0)} />,
    );

    // Press 'n' once (0 -> 1)
    rerender(<ReadingPane {...makeReadingPaneProps(item1, feed1, 1)} />);
    await waitFor(() => {
      expect(screen.getByTestId("add-feed-note-input")).toHaveFocus();
    });

    // 1. Move focus to another button while drawer is open; new item/feed objects (sync pull) must NOT steal focus
    const thumbsUpBtn = screen.getByTestId("feedback-thumbs-up-btn");
    thumbsUpBtn.focus();
    expect(thumbsUpBtn).toHaveFocus();
    rerender(<ReadingPane {...makeReadingPaneProps({ ...item1 }, { ...feed1 }, 1)} />);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByTestId("feed-notes-drawer")).toBeVisible();
    expect(thumbsUpBtn).toHaveFocus();

    // 2. Manually close drawer; another sync object refresh must NOT re-open it or steal focus
    fireEvent.click(screen.getByTestId("feed-notes-toggle-btn"));
    expect(screen.queryByTestId("feed-notes-drawer")).toBeNull();
    rerender(<ReadingPane {...makeReadingPaneProps({ ...item1 }, { ...feed1 }, 1)} />);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByTestId("feed-notes-drawer")).toBeNull();
    expect(document.activeElement?.tagName).not.toBe("INPUT");

    // 3. Unmount and remount (e.g. Reader -> Settings -> Reader) with stale non-zero trigger must NOT open or focus
    unmount();
    render(<ReadingPane {...makeReadingPaneProps(item1, feed1, 1)} />);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByTestId("feed-notes-drawer")).toBeNull();
    expect(document.activeElement?.tagName).not.toBe("INPUT");
  });
});
