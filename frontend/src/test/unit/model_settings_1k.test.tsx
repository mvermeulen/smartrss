import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiHttpError, type SmartRSSApiClient } from "../../api/client";
import { normalizeSyncAppSettings } from "../../api/normalize";
import { SystemHealthView } from "../../components/health/SystemHealthView";
import { ModelSettingsPanel } from "../../components/settings/ModelSettingsPanel";
import type {
  LLMConfigResponse,
  LLMConfigUpdateResponse,
  LLMModelsResponse,
  ReEnrichEstimateResponse,
  SystemHealthResponse,
} from "../../types/api";

const NOW = "2026-12-06T12:00:00.000Z";

function makeModelsResponse(overrides: Partial<LLMModelsResponse> = {}): LLMModelsResponse {
  return {
    runtime: "ollama",
    runtime_status: "ok",
    runtime_error: null,
    checked_at: NOW,
    server_n_ctx: null,
    eval_num_ctx: 8192,
    gpu_budget_gib: 32.0,
    gpu_budget_source: "env",
    gpu_tier_gib: 32,
    kv_cache_type: "q8_0",
    embed_gib: 0.35,
    transcriber_gib: 1.5,
    recommended_preset: {
      tier_gib: 32,
      min_budget_gib: 30.0,
      label: "32 GiB (64 GB APU / 32 GB dGPU)",
      recommended_model: "qwen3.6:35b",
      recommended_num_ctx: 8192,
      provisional: true,
      notes: "Provisional 32 GiB candidate.",
    },
    recommended_preset_installed: false,
    effective_config: {
      chat_model: "qwen3.5:35b-a3b-q8_0-ctx256k",
      chat_model_source: "default",
      num_ctx: 8192,
      num_ctx_source: "default",
      requested_num_ctx: 8192,
      max_num_ctx_ceiling: 65536,
      trained_ctx: 262144,
      server_n_ctx: null,
      thinking_mode: "think_false",
      warnings: [],
    },
    collapsed_variants_count: 1,
    models: [
      {
        name: "gemma4:26b",
        installed: true,
        is_active: false,
        is_variant_alias: false,
        catalog_name: "gemma4:26b",
        family: "gemma4",
        status: "experimental",
        thinking_mode: "think_false",
        size_gib: 17.44,
        kv_mib_per_1k: 13.12,
        kv_estimated: false,
        trained_ctx: 262144,
        recommended_for_tiers: [],
        eval_report: null,
        public_links: [
          {
            source: "Vectara",
            url: "https://github.com/vectara/hallucination-leaderboard",
            note: "Informational only",
          },
        ],
        notes: "Gemma 4 26B",
        fit: {
          estimated_memory_gib: 21.74,
          gpu_budget_gib: 32.0,
          margin_gib: 10.26,
          fit_status: "fits",
          max_fitting_num_ctx: 262144,
          effective_max_num_ctx: 65536,
          limiting_factor: "env_ceiling",
          breakdown: {
            weights_gib: 17.44,
            kv_gib: 0.1,
            compute_overhead_gib: 0.85,
            embed_gib: 0.35,
            transcriber_gib: 1.5,
            headroom_gib: 1.5,
            kv_ctx_used: 8192,
          },
        },
      },
      {
        name: "qwen3.5:122b",
        installed: true,
        is_active: false,
        is_variant_alias: false,
        catalog_name: "qwen3.5:122b",
        family: "qwen3.5",
        status: "experimental",
        thinking_mode: "think_false",
        size_gib: 75.78,
        kv_mib_per_1k: 12.75,
        kv_estimated: false,
        trained_ctx: 262144,
        recommended_for_tiers: [],
        eval_report: null,
        public_links: [],
        notes: "Too big for 32 GiB",
        fit: {
          estimated_memory_gib: 81.25,
          gpu_budget_gib: 32.0,
          margin_gib: -49.25,
          fit_status: "does_not_fit",
          max_fitting_num_ctx: 0,
          effective_max_num_ctx: 0,
          limiting_factor: "gpu_fit",
          breakdown: null,
        },
      },
      {
        name: "custom-local:7b",
        installed: true,
        is_active: false,
        is_variant_alias: false,
        catalog_name: null,
        family: "llama",
        status: "unvetted",
        thinking_mode: "think_false",
        size_gib: 4.5,
        kv_mib_per_1k: 64.0,
        kv_estimated: true,
        trained_ctx: 32768,
        recommended_for_tiers: [],
        eval_report: null,
        public_links: [],
        notes: "",
        fit: {
          estimated_memory_gib: 8.94,
          gpu_budget_gib: 32.0,
          margin_gib: 23.06,
          fit_status: "fits",
          max_fitting_num_ctx: 32768,
          effective_max_num_ctx: 32768,
          limiting_factor: "trained_ctx",
          breakdown: null,
        },
      },
    ],
    ...overrides,
  };
}

function makeConfigResponse(overrides: Partial<LLMConfigResponse> = {}): LLMConfigResponse {
  return {
    runtime: "ollama",
    effective_config: {
      chat_model: "gemma4:26b",
      chat_model_source: "app_setting",
      num_ctx: 16384,
      num_ctx_source: "app_setting",
      requested_num_ctx: 16384,
      max_num_ctx_ceiling: 65536,
      trained_ctx: 262144,
      server_n_ctx: null,
      thinking_mode: "think_false",
      warnings: [],
    },
    raw_chat_model: "gemma4:26b",
    raw_num_ctx: 16384,
    entries: [],
    prompt_budgets: {
      effective_num_ctx: 16384,
      max_article_content_tokens: 7600,
      max_research_tokens: 4800,
      calibration_budget_tokens: 1050,
      digest_batch_size: 18,
      digest_transcript_batch_size: 6,
      digest_max_output_tokens: 3072,
    },
    gpu_budget_gib: 32.0,
    gpu_budget_source: "env",
    gpu_tier_gib: 32,
    fit: null,
    can_revert: true,
    revert_target: {
      audit_id: "00000000-0000-4000-8000-000000000099",
      chat_model: null,
      num_ctx: null,
      effective_chat_model: "qwen3.5:35b-a3b-q8_0-ctx256k",
      effective_num_ctx: 8192,
      recorded_at: NOW,
    },
    recent_audit: [],
    ...overrides,
  };
}

function makeUpdateResponse(
  overrides: Partial<LLMConfigUpdateResponse> = {},
): LLMConfigUpdateResponse {
  return {
    changed: true,
    effective_config: {
      chat_model: "gemma4:26b",
      chat_model_source: "app_setting",
      num_ctx: 16384,
      num_ctx_source: "app_setting",
      requested_num_ctx: 16384,
      max_num_ctx_ceiling: 65536,
      trained_ctx: 262144,
      server_n_ctx: null,
      thinking_mode: "think_false",
      warnings: [],
    },
    raw_chat_model: "gemma4:26b",
    raw_num_ctx: 16384,
    fit: {
      estimated_memory_gib: 22.0,
      gpu_budget_gib: 32.0,
      margin_gib: 10.0,
      fit_status: "fits",
      max_fitting_num_ctx: 262144,
      effective_max_num_ctx: 65536,
      limiting_factor: "env_ceiling",
      breakdown: null,
    },
    gpu_budget_source: "env",
    prompt_budgets: {
      effective_num_ctx: 16384,
      max_article_content_tokens: 7600,
      max_research_tokens: 4800,
      calibration_budget_tokens: 1050,
      digest_batch_size: 18,
      digest_transcript_batch_size: 6,
      digest_max_output_tokens: 3072,
    },
    audit_entry: null,
    ...overrides,
  };
}

describe("1k-T15: ModelSettingsPanel & SystemHealthView LLM Fit/Provenance UI", () => {
  it("renders detached read-only fallback with last-synced model/context", () => {
    const settings = normalizeSyncAppSettings({
      default_expiration_days: 30,
      backfill_cap: 10,
      default_poll_interval_minutes: 60,
      llm_chat_model: "gemma4:26b",
      llm_num_ctx: 32768,
      updated_at: NOW,
    });
    render(
      <ModelSettingsPanel
        isOnline={false}
        apiClient={null}
        appSettings={settings}
        onSettingsUpdated={vi.fn()}
      />,
    );
    expect(
      screen.getByText(/Connect to home LAN to discover installed models/i),
    ).toBeInTheDocument();
    expect(screen.getByText("gemma4:26b")).toBeInTheDocument();
    expect(screen.getByText(/32768 tokens/)).toBeInTheDocument();
  });

  it("pairs gpu_budget_source next to every fit badge, disables does_not_fit ONLY under env, and handles revert + optional re-enrich", async () => {
    const patchLLMConfig = vi.fn().mockResolvedValue(makeUpdateResponse());
    const revertLLMConfig = vi.fn().mockResolvedValue(
      makeUpdateResponse({
        effective_config: {
          chat_model: "qwen3.5:35b-a3b-q8_0-ctx256k",
          chat_model_source: "default",
          num_ctx: 8192,
          num_ctx_source: "default",
          requested_num_ctx: 8192,
          max_num_ctx_ceiling: 65536,
          trained_ctx: 262144,
          server_n_ctx: null,
          thinking_mode: "think_false",
          warnings: [],
        },
      }),
    );
    const getReEnrichEstimate = vi.fn().mockResolvedValue({
      eligible_count: 14,
      capped_count: 14,
      per_item_seconds: 10.0,
      estimated_seconds: 140,
      effective_chat_model: "gemma4:26b",
      effective_num_ctx: 16384,
    } satisfies ReEnrichEstimateResponse);
    const postReEnrichUnread = vi.fn().mockResolvedValue({
      eligible_count: 14,
      enqueued_count: 14,
      already_active_count: 0,
      estimated_seconds: 140,
    });
    const client = {
      getLLMModels: vi.fn().mockResolvedValue(makeModelsResponse()),
      getLLMConfig: vi.fn().mockResolvedValue(makeConfigResponse()),
      listFeeds: vi.fn().mockResolvedValue([]),
      patchLLMConfig,
      revertLLMConfig,
      getReEnrichEstimate,
      postReEnrichUnread,
    } as unknown as SmartRSSApiClient;

    render(
      <ModelSettingsPanel
        isOnline={true}
        apiClient={client}
        appSettings={null}
        onSettingsUpdated={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("llm-models-table")).toBeInTheDocument();
    });

    // Fit badges pair gpu_budget_source ("env") & provisional preset badge appears (MC-03-F1, MC-04)
    expect(screen.getByTestId("llm-fit-badge-gemma4:26b")).toHaveTextContent("fits (env)");
    expect(screen.getByTestId("llm-fit-badge-qwen3.5:122b")).toHaveTextContent(
      "does not fit (env)",
    );
    expect(screen.getByTestId("llm-preset-provisional-badge")).toHaveTextContent(
      /Provisional \(APU-calibrated\)/i,
    );
    // does_not_fit row disabled under env budget
    expect(screen.getByTestId("llm-model-radio-qwen3.5:122b")).toBeDisabled();
    // Unvetted model renders below catalog models
    expect(screen.getByTestId("llm-model-row-custom-local:7b")).toBeInTheDocument();
    // Revert button labels exact target (MC-10)
    expect(screen.getByTestId("llm-config-revert-btn")).toHaveTextContent(
      /Revert to qwen3\.5:35b-a3b-q8_0-ctx256k @ 8192/,
    );
    // Optional re-enrich banner does NOT appear before a change
    expect(screen.queryByTestId("llm-post-change-reenrich")).not.toBeInTheDocument();

    // Apply triggers optional re-enrich banner (never auto-triggers postReEnrichUnread)
    fireEvent.click(screen.getByTestId("llm-config-apply-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("llm-post-change-reenrich")).toBeInTheDocument();
    });
    expect(postReEnrichUnread).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(screen.getByTestId("llm-reenrich-estimate")).toHaveTextContent(/14 unread items/);
    });

    // Explicit click on Re-enrich queues background jobs
    fireEvent.click(screen.getByTestId("llm-reenrich-confirm-btn"));
    await waitFor(() => {
      expect(postReEnrichUnread).toHaveBeenCalledTimes(1);
    });

    // Click Revert
    fireEvent.click(screen.getByTestId("llm-config-revert-btn"));
    await waitFor(() => {
      expect(revertLLMConfig).toHaveBeenCalledWith({ confirm_fit: false });
    });
  });

  it("allows detected-budget does_not_fit selection via 409 confirm_fit dialog, handles 409 config_changed, and shows llama.cpp banner", async () => {
    const patchLLMConfig = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiHttpError(409, "confirm", {
          code: "confirmation_required",
          fit_status: "does_not_fit",
          gpu_budget_source: "detected",
          estimated_memory_gib: 81.25,
          gpu_budget_gib: 32.0,
          margin_gib: -49.25,
          message:
            "Detected GPU budget (32.0 GiB from sysfs) may be inaccurate; set LLM_GPU_BUDGET_GIB in .env to enforce hard fit limits.",
        }),
      )
      .mockRejectedValueOnce(
        new ApiHttpError(409, "changed", {
          code: "config_changed",
          message: "Settings changed concurrently",
        }),
      )
      .mockResolvedValueOnce(makeUpdateResponse());

    const client = {
      getLLMModels: vi.fn().mockResolvedValue(
        makeModelsResponse({
          runtime: "llamacpp",
          server_n_ctx: 16384,
          gpu_budget_source: "detected",
        }),
      ),
      getLLMConfig: vi.fn().mockResolvedValue(
        makeConfigResponse({
          runtime: "llamacpp",
          gpu_budget_source: "detected",
        }),
      ),
      listFeeds: vi.fn().mockResolvedValue([]),
      patchLLMConfig,
      revertLLMConfig: vi.fn(),
      getReEnrichEstimate: vi.fn().mockResolvedValue({
        eligible_count: 0,
        capped_count: 0,
        per_item_seconds: 12,
        estimated_seconds: 0,
        effective_chat_model: "qwen3.5:122b",
        effective_num_ctx: 8192,
      }),
      postReEnrichUnread: vi.fn(),
    } as unknown as SmartRSSApiClient;

    render(
      <ModelSettingsPanel
        isOnline={true}
        apiClient={client}
        appSettings={null}
        onSettingsUpdated={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("llm-llamacpp-ctx-note")).toBeInTheDocument();
    });
    expect(screen.getByTestId("llm-llamacpp-ctx-note")).toHaveTextContent(
      /adjusts prompt budgets only/i,
    );

    // Under detected budget, does_not_fit radio is NOT disabled (1k-Q4 / MC-03-F1)
    const bigRadio = screen.getByTestId("llm-model-radio-qwen3.5:122b");
    expect(bigRadio).not.toBeDisabled();
    expect(screen.getByTestId("llm-fit-badge-qwen3.5:122b")).toHaveTextContent(
      "does not fit (detected)",
    );

    fireEvent.click(bigRadio);
    fireEvent.click(screen.getByTestId("llm-config-apply-btn"));

    // 409 confirmation_required opens confirm panel advising LLM_GPU_BUDGET_GIB
    await waitFor(() => {
      expect(screen.getByTestId("llm-fit-confirm-panel")).toBeInTheDocument();
    });
    expect(screen.getByTestId("llm-fit-confirm-panel")).toHaveTextContent(/LLM_GPU_BUDGET_GIB/);

    // Confirming triggers patch with confirm_fit=true; mock returns 409 config_changed
    fireEvent.click(screen.getByTestId("llm-fit-confirm-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("llm-config-error")).toHaveTextContent(/updated concurrently/i);
    });
    expect(patchLLMConfig).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ chat_model: "qwen3.5:122b", confirm_fit: true }),
    );
  });

  it("SystemHealthView llm-health-card displays effective num_ctx, provenance pills, and fit badge paired with gpu_budget_source", async () => {
    const healthResp: SystemHealthResponse = {
      db: "ok",
      instance_epoch: "00000000-0000-4000-8000-000000000001",
      current_seq: 42,
      queue_counts: {},
      dead_letter_count: 0,
      recent_runs: [],
      llm: {
        configured: true,
        runtime: "ollama",
        model_name: "gemma4:26b",
        status: "ok",
        available_models_count: 10,
        server_n_ctx: null,
        effective_num_ctx: 32768,
        chat_model_source: "app_setting",
        num_ctx_source: "app_setting",
        gpu_budget_gib: 160.0,
        gpu_budget_source: "detected",
        fit_status: "fits",
        estimated_memory_gib: 22.4,
        effective_llm_config: [],
        checked_at: NOW,
        error: null,
        warnings: [],
      },
      embedding: {
        configured: true,
        enabled: true,
        runtime: "ollama",
        model_name: "nomic-embed-text:latest",
        status: "ok",
        dimensions: 768,
        semantic_pending_count: 0,
        checked_at: NOW,
      },
    };
    const client = {
      getSystemHealth: vi.fn().mockResolvedValue(healthResp),
      getSystemMetrics: vi.fn().mockResolvedValue({
        window: "24h",
        since: NOW,
        stages: [],
        per_feed: [],
      }),
      listDeadLetterJobs: vi.fn().mockResolvedValue({ jobs: [], total: 0, limit: 20, offset: 0 }),
      getFeedsHealth: vi.fn().mockResolvedValue([]),
    } as unknown as SmartRSSApiClient;

    render(
      <SystemHealthView
        isOnline={true}
        apiClient={client}
        syncMeta={{
          instance_epoch: "00000000-0000-4000-8000-000000000001",
          sync_cursor: 42,
          active_gen: 1,
          last_sync_at: NOW,
          last_server_now: NOW,
          clock_drift_ms: 0,
        }}
        storageStatus="granted"
        storageEstimate={{ usageBytes: 1024, quotaBytes: 10240 }}
        localCounts={{ items: 5, outbox: 0, journal: 0, quarantined: 0 }}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("llm-health-card")).toBeInTheDocument();
    });
    expect(screen.getByTestId("health-llm-model-source")).toHaveTextContent("model: app_setting");
    expect(screen.getByTestId("health-llm-ctx-source")).toHaveTextContent(
      "ctx: 32,768 (app_setting)",
    );
    expect(screen.getByTestId("health-llm-fit-badge")).toHaveTextContent("fits (detected)");
  });

  it("MI-04: re-enrich banner displays capped of total, stays open on batch click, and closes when 0 remain", async () => {
    const modelsResp = makeModelsResponse();
    const cfgResp = makeConfigResponse();
    const getReEnrichEstimate = vi
      .fn()
      .mockResolvedValueOnce({
        eligible_count: 1500,
        capped_count: 200,
        per_item_seconds: 12.0,
        estimated_seconds: 2400,
        effective_chat_model: "gemma4:26b",
        effective_num_ctx: 32768,
      })
      .mockResolvedValueOnce({
        eligible_count: 1300,
        capped_count: 200,
        per_item_seconds: 12.0,
        estimated_seconds: 2400,
        effective_chat_model: "gemma4:26b",
        effective_num_ctx: 32768,
      })
      .mockResolvedValueOnce({
        eligible_count: 0,
        capped_count: 0,
        per_item_seconds: 12.0,
        estimated_seconds: 0,
        effective_chat_model: "gemma4:26b",
        effective_num_ctx: 32768,
      });
    const postReEnrichUnread = vi
      .fn()
      .mockResolvedValueOnce({
        eligible_count: 1500,
        enqueued_count: 200,
        already_active_count: 0,
        estimated_seconds: 2400,
      })
      .mockResolvedValueOnce({
        eligible_count: 1300,
        enqueued_count: 200,
        already_active_count: 200,
        estimated_seconds: 2400,
      });

    const client = {
      getLLMModels: vi.fn().mockResolvedValue(modelsResp),
      getLLMConfig: vi.fn().mockResolvedValue(cfgResp),
      listFeeds: vi.fn().mockResolvedValue([]),
      patchLLMConfig: vi.fn().mockResolvedValue({
        changed: true,
        effective_config: { ...cfgResp.effective_config, chat_model: "gemma4:26b", num_ctx: 32768 },
        raw_chat_model: "gemma4:26b",
        raw_num_ctx: 32768,
        fit: modelsResp.models[1]!.fit,
        gpu_budget_source: "env",
        prompt_budgets: cfgResp.prompt_budgets,
        audit_entry: null,
      }),
      revertLLMConfig: vi.fn(),
      getReEnrichEstimate,
      postReEnrichUnread,
    } as unknown as SmartRSSApiClient;

    render(
      <ModelSettingsPanel
        isOnline={true}
        apiClient={client}
        appSettings={null}
        onSettingsUpdated={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("llm-models-table")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("llm-model-radio-gemma4:26b"));
    fireEvent.click(screen.getByTestId("llm-config-apply-btn"));

    // Banner shows "200 of 1,500 unread items (~40 min)"
    await waitFor(() => {
      expect(screen.getByTestId("llm-post-change-reenrich")).toBeInTheDocument();
      expect(screen.getByTestId("llm-reenrich-estimate")).toHaveTextContent(
        /200 of 1,500 unread items \(~40 min\)/,
      );
    });

    // Click 1 queues 200 -> banner STAYS OPEN with refreshed "200 of 1,300"
    fireEvent.click(screen.getByTestId("llm-reenrich-confirm-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("llm-reenrich-estimate")).toHaveTextContent(
        /200 of 1,300 unread items \(~40 min\)/,
      );
    });
    expect(screen.getByTestId("llm-post-change-reenrich")).toBeInTheDocument();

    // Click 2 -> refreshed estimate returns 0 -> banner closes automatically
    fireEvent.click(screen.getByTestId("llm-reenrich-confirm-btn"));
    await waitFor(() => {
      expect(screen.queryByTestId("llm-post-change-reenrich")).not.toBeInTheDocument();
    });
  });
});
