import http from "node:http";
import { expect, test } from "@playwright/test";

import {
  pairViaUi,
  resetAndSeed,
  startApiServer,
  startClientRunner,
  type ManagedProcess,
} from "./helpers.ts";

const API_PORT = 18110;
const RUNNER_PORT = 14190;
const API_ORIGIN = `http://localhost:${API_PORT}`;
const RUNNER_ORIGIN = `http://localhost:${RUNNER_PORT}`;

const FAKE_OLLAMA_TAGS = {
  models: [
    {
      name: "qwen3.5:35b-a3b-q8_0",
      size: Math.round(35.21 * 2 ** 30),
      digest: "sha256:qwen35base",
      details: { family: "qwen35moe", context_length: 262144 },
      capabilities: ["completion", "thinking"],
    },
    {
      name: "qwen3.5:35b-a3b-q8_0-ctx256k",
      size: Math.round(35.21 * 2 ** 30),
      digest: "sha256:qwen35ctx",
      details: {
        parent_model: "qwen3.5:35b-a3b-q8_0",
        family: "qwen35moe",
        context_length: 262144,
      },
      capabilities: ["completion", "thinking"],
    },
    {
      name: "gemma4:26b",
      size: Math.round(17.44 * 2 ** 30),
      digest: "sha256:gemma426b",
      details: { family: "gemma4", context_length: 262144 },
      capabilities: ["completion", "thinking"],
    },
    {
      name: "nomic-embed-text:latest",
      size: Math.round(0.26 * 2 ** 30),
      digest: "sha256:nomic",
      details: { family: "nomic-bert", context_length: 2048 },
      capabilities: ["embedding"],
    },
  ],
};

async function startFakeOllama(): Promise<{ url: string; close: () => Promise<void> }> {
  const server = http.createServer((req, res) => {
    if (req.url === "/api/tags") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(FAKE_OLLAMA_TAGS));
      return;
    }
    if (req.url === "/api/show") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ model_info: {} }));
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const addr = server.address();
  if (!addr || typeof addr === "string") {
    throw new Error("Failed to bind fake Ollama server");
  }
  return {
    url: `http://127.0.0.1:${addr.port}`,
    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
  };
}

test.describe("1k-T16: Settings Model Switch, Optional Re-Enrich Banner, Revert & Health Parity", () => {
  let fakeOllama: { url: string; close: () => Promise<void> } | null = null;
  let api: ManagedProcess | null = null;
  let runner: ManagedProcess | null = null;

  test.beforeEach(async () => {
    fakeOllama = await startFakeOllama();
    api = await startApiServer({
      port: API_PORT,
      allowedHosts: `localhost:${API_PORT},127.0.0.1:${API_PORT}`,
      corsAllowOrigins: RUNNER_ORIGIN,
      extraEnv: {
        LLM_RUNTIME: "ollama",
        LLM_BASE_URL: fakeOllama.url,
        LLM_CHAT_MODEL: "qwen3.5:35b-a3b-q8_0-ctx256k",
        LLM_NUM_CTX: "8192",
        LLM_MAX_NUM_CTX: "65536",
        LLM_GPU_BUDGET_GIB: "96",
        LLM_EMBED_MODEL: "nomic-embed-text:latest",
      },
    });
    runner = await startClientRunner({
      port: RUNNER_PORT,
      apiOrigin: API_ORIGIN,
    });
  });

  test.afterEach(async () => {
    await runner?.stop();
    await api?.stop();
    await fakeOllama?.close();
    runner = null;
    api = null;
    fakeOllama = null;
  });

  test("1k-T16: Select fitting model & raise num_ctx -> apply -> audit & optional re-enrich banner -> revert -> System Health parity", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 3 });

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // 1. Open Settings -> verify Model card loads installed models & provenance
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("model-settings-panel")).toBeVisible();
    await expect(page.getByTestId("llm-models-table")).toBeVisible();
    await expect(page.getByTestId("llm-fit-badge-gemma4:26b")).toContainText("fits (env)");

    // 2. Select gemma4:26b and raise num_ctx to 32768 -> Apply
    await page.getByTestId("llm-model-radio-gemma4:26b").click();
    await page.getByTestId("llm-ctx-preset-32768").click();
    await page.getByTestId("llm-config-apply-btn").click();

    // 3. Confirm effective provenance updated, optional re-enrich banner appeared, & audit drawer shows entry
    await expect(page.getByTestId("llm-provenance-chat_model")).toContainText("app_setting");
    await expect(page.getByTestId("llm-provenance-num_ctx")).toContainText("app_setting");
    await expect(page.getByTestId("llm-post-change-reenrich")).toBeVisible();

    await page.getByTestId("llm-toggle-audit-btn").click();
    await expect(page.getByTestId("llm-audit-drawer")).toContainText("gemma4:26b@32768");

    // 4. Verify System Health card shows matching model, num_ctx & fit badge
    await page.getByTestId("nav-health").click();
    await expect(page.getByTestId("llm-health-card")).toContainText("gemma4:26b");
    await expect(page.getByTestId("health-llm-ctx-source")).toContainText("32,768 (app_setting)");
    await expect(page.getByTestId("health-llm-fit-badge")).toContainText("fits (env)");

    // 5. Return to Settings -> click 1-click Revert -> confirm restored values & System Health parity
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("llm-config-revert-btn")).toContainText(
      /qwen3\.5:35b-a3b-q8_0-ctx256k @ 8192/,
    );
    await page.getByTestId("llm-config-revert-btn").click();

    await expect(page.getByTestId("llm-config-status")).toContainText(
      /Reverted to qwen3\.5:35b-a3b-q8_0-ctx256k @ 8192/,
    );

    await page.getByTestId("nav-health").click();
    await expect(page.getByTestId("llm-health-card")).toContainText("qwen3.5:35b-a3b-q8_0-ctx256k");
    await expect(page.getByTestId("health-llm-ctx-source")).toContainText("8,192");
  });
});
