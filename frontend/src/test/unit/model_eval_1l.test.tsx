import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import { CompareView } from "../../components/eval/CompareView";
import type {
  AbTrialDTO,
  AbTrialSummaryDTO,
  BlindPairDTO,
  NextBlindPairResponse,
  SubmitAbVoteResponse,
} from "../../types/api";

afterEach(() => {
  cleanup();
});

function makeSummary(overrides: Partial<AbTrialSummaryDTO> = {}): AbTrialSummaryDTO {
  return {
    total_votes: 0,
    candidate_wins: 0,
    baseline_wins: 0,
    ties: 0,
    both_bad: 0,
    decisive_votes: 0,
    win_rate_decisive: null,
    win_rate_ties_split: null,
    wilson_ci_95: { low: 0.0, high: 1.0 },
    binomial_p_value: 1.0,
    outcome: "insufficient_data",
    early_stop_ready: false,
    ...overrides,
  };
}

function makeTrial(overrides: Partial<AbTrialDTO> = {}): AbTrialDTO {
  return {
    id: "11111111-1111-1111-1111-111111111111",
    name: "qwen3.5 vs qwen4",
    status: "active",
    baseline_model: "qwen3.5:35b-a3b-q8_0",
    baseline_num_ctx: 8192,
    candidate_model: "qwen4:35b-a3b",
    candidate_num_ctx: 8192,
    daily_shadow_quota: 10,
    queue_pause_threshold: 20,
    consecutive_failures: 0,
    pause_reason: null,
    notes: "",
    started_at: "2026-12-06T12:00:00Z",
    ended_at: null,
    created_at: "2026-12-06T12:00:00Z",
    updated_at: "2026-12-06T12:00:00Z",
    shadow_completed_count: 2,
    pending_pairs_count: 2,
    stale_pairs_count: 0,
    votes_summary: makeSummary(),
    ...overrides,
  };
}

function makePair(overrides: Partial<BlindPairDTO> = {}): BlindPairDTO {
  return {
    item_id: "22222222-2222-2222-2222-222222222222",
    feed_id: "33333333-3333-3333-3333-333333333333",
    feed_title: "Systems Weekly",
    title: "Zero-Copy IPC in Linux <script>alert(1)</script>",
    raw_url: "https://systems.example/zero-copy",
    canonical_url: "https://systems.example/zero-copy",
    published_at: "2026-12-06T11:00:00Z",
    item_state: "unread",
    excerpt: "Plain text article excerpt <img src=x onerror=alert(1)>.",
    pair_token: "a".repeat(64),
    panel_a: {
      tldr: "Option A summary text.",
      takeaways: ["Takeaway A1", "Takeaway A2"],
      depth_type: "deep-dive",
      relevance_tier: 4,
      relevance_rationale: "Matches systems interests.",
      research_context: null,
    },
    panel_b: {
      tldr: "Option B summary text.",
      takeaways: ["Takeaway B1", "Takeaway B2"],
      depth_type: "deep-dive",
      relevance_tier: 5,
      relevance_rationale: "High-depth systems breakdown.",
      research_context: "Primary kernel doc confirms zero-copy throughput.",
    },
    ...overrides,
  };
}

describe("1l-T14: CompareView blind A/B UI", () => {
  it("renders detached LAN-only notice when offline", () => {
    render(<CompareView isOnline={false} apiClient={null} />);
    expect(screen.getByTestId("compare-offline-notice")).toHaveTextContent(
      /Compare requires a home LAN connection/i,
    );
  });

  it("renders blind Option A / Option B cards without model names, submits pair_token + tier pick, and reveals post-vote", async () => {
    const trial = makeTrial();
    const pair = makePair();
    const updatedSummary = makeSummary({
      total_votes: 1,
      candidate_wins: 1,
      decisive_votes: 1,
      win_rate_decisive: 1.0,
      wilson_ci_95: { low: 0.2065, high: 1.0 },
    });
    const nextResp: NextBlindPairResponse = {
      pair,
      pending_pairs_count: 2,
      stale_pairs_count: 0,
      summary: makeSummary(),
      unread_only_summary: makeSummary(),
    };
    const voteResp: SubmitAbVoteResponse = {
      vote_id: "44444444-4444-4444-4444-444444444444",
      item_id: pair.item_id,
      presented_order: "baseline_first",
      winner: "candidate",
      panel_a_model: "qwen3.5:35b-a3b-q8_0",
      panel_b_model: "qwen4:35b-a3b",
      panel_a_num_ctx: 8192,
      panel_b_num_ctx: 8192,
      recorded_feedback_type: "thumbs_up",
      feedback_skip_reason: null,
      summary: updatedSummary,
      unread_only_summary: updatedSummary,
    };

    const submitEvalVote = vi.fn().mockResolvedValue(voteResp);
    const onSyncAfterOnlineWrite = vi.fn().mockResolvedValue(undefined);
    const apiClient = {
      listEvalTrials: vi.fn().mockResolvedValue({ trials: [trial] }),
      getNextEvalPair: vi.fn().mockResolvedValue(nextResp),
      submitEvalVote,
      patchEvalTrial: vi.fn(),
      createEvalTrial: vi.fn(),
      getLLMModels: vi.fn().mockResolvedValue({ models: [] }),
    } as unknown as SmartRSSApiClient;

    render(
      <CompareView
        isOnline={true}
        apiClient={apiClient}
        onSyncAfterOnlineWrite={onSyncAfterOnlineWrite}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("compare-panel-a")).toBeInTheDocument();
    });

    // Blindness: neither panel contains model names prior to voting
    const panelA = screen.getByTestId("compare-panel-a");
    const panelB = screen.getByTestId("compare-panel-b");
    expect(panelA.textContent).not.toContain("qwen3.5");
    expect(panelA.textContent).not.toContain("qwen4");
    expect(panelB.textContent).not.toContain("qwen3.5");
    expect(panelB.textContent).not.toContain("qwen4");

    // Safe rendering: no <script> executed or injected; safe https link rendered
    expect(document.querySelectorAll("script")).toHaveLength(0);
    const link = screen.getByTestId("compare-article-link") as HTMLAnchorElement;
    expect(link.href).toBe("https://systems.example/zero-copy");

    // Pick tier 5 and click Option B
    fireEvent.click(screen.getByTestId("compare-tier-5"));
    fireEvent.click(screen.getByTestId("vote-option-b-btn"));

    await waitFor(() => {
      expect(screen.getByTestId("compare-reveal-banner")).toBeInTheDocument();
    });

    expect(submitEvalVote).toHaveBeenCalledWith(trial.id, {
      item_id: pair.item_id,
      pair_token: pair.pair_token,
      choice: "b",
      better_tier_choice: null,
      chosen_tier: 5,
      notes: null,
    });
    expect(screen.getByTestId("compare-reveal-banner")).toHaveTextContent("qwen4:35b-a3b");
    expect(screen.getByTestId("compare-feedback-status")).toHaveTextContent("thumbs_up");
    expect(screen.getByTestId("compare-summary-all")).toHaveTextContent("100.0%");
    expect(screen.getByTestId("compare-summary-unread")).toHaveTextContent("100.0%");
    expect(onSyncAfterOnlineWrite).toHaveBeenCalledTimes(1);
  });

  it("handles 409 pair_changed by showing notice and fetching next pair, and supports pause/resume", async () => {
    const trial = makeTrial();
    const pair1 = makePair({ item_id: "22222222-2222-2222-2222-222222222221" });
    const pair2 = makePair({
      item_id: "22222222-2222-2222-2222-222222222222",
      raw_url: "javascript:alert(1)",
      title: "Second Fresh Article",
    });

    const getNextEvalPair = vi
      .fn()
      .mockResolvedValueOnce({
        pair: pair1,
        pending_pairs_count: 2,
        stale_pairs_count: 0,
        summary: makeSummary(),
        unread_only_summary: makeSummary(),
      })
      .mockResolvedValueOnce({
        pair: pair2,
        pending_pairs_count: 1,
        stale_pairs_count: 1,
        summary: makeSummary(),
        unread_only_summary: makeSummary(),
      });

    const submitEvalVote = vi
      .fn()
      .mockRejectedValueOnce(new ApiHttpError(409, "Baseline changed", { code: "pair_changed" }));
    const patchEvalTrial = vi.fn().mockResolvedValue(makeTrial({ status: "paused" }));

    const apiClient = {
      listEvalTrials: vi.fn().mockResolvedValue({ trials: [trial] }),
      getNextEvalPair,
      submitEvalVote,
      patchEvalTrial,
      createEvalTrial: vi.fn(),
      getLLMModels: vi.fn().mockResolvedValue({ models: [] }),
    } as unknown as SmartRSSApiClient;

    render(<CompareView isOnline={true} apiClient={apiClient} />);
    await waitFor(() => {
      expect(screen.getByTestId("vote-option-a-btn")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("vote-option-a-btn"));

    await waitFor(() => {
      expect(screen.getByTestId("compare-notice-banner")).toHaveTextContent(
        /baseline enrichment changed/i,
      );
    });
    expect(getNextEvalPair).toHaveBeenCalledTimes(2);
    // Unsafe javascript: URL must NOT render as a link (S4)
    expect(screen.queryByTestId("compare-article-link")).not.toBeInTheDocument();

    // Manage Trial drawer: pause trial
    fireEvent.click(screen.getByTestId("toggle-manage-trial-btn"));
    fireEvent.click(screen.getByTestId("trial-pause-btn"));
    await waitFor(() => {
      expect(patchEvalTrial).toHaveBeenCalledWith(trial.id, { status: "paused" });
    });
  });
});
