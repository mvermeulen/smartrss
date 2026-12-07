import { execFileSync } from "node:child_process";
import path from "node:path";
import { expect, test } from "@playwright/test";

import {
  pairViaUi,
  resetAndSeed,
  startApiServer,
  startClientRunner,
  type ManagedProcess,
} from "./helpers.ts";

const API_PORT = 18112;
const RUNNER_PORT = 14192;
const API_ORIGIN = `http://localhost:${API_PORT}`;
const RUNNER_ORIGIN = `http://localhost:${RUNNER_PORT}`;

const REPO_ROOT = path.resolve(import.meta.dirname, "../../../..");
const BACKEND_DIR = path.join(REPO_ROOT, "backend");
const E2E_BACKEND_PY = path.join(import.meta.dirname, "e2e_backend.py");

function seedAbTrial(): { trial_id: string; item_id: string } {
  const out = execFileSync(
    "uv",
    ["run", "--directory", BACKEND_DIR, "python", E2E_BACKEND_PY, "seed-ab-trial"],
    {
      encoding: "utf-8",
      env: {
        ...process.env,
        TEST_DATABASE_URL:
          process.env.TEST_DATABASE_URL ??
          "postgresql+psycopg://smartrss_test:smartrss_test@127.0.0.1:5433/smartrss_test",
      },
    },
  );
  return JSON.parse(out.trim()) as { trial_id: string; item_id: string };
}

test.describe("1l-T15: Blind A/B Compare E2E Workflow", () => {
  let api: ManagedProcess | null = null;
  let runner: ManagedProcess | null = null;

  test.beforeEach(async () => {
    api = await startApiServer({
      port: API_PORT,
      allowedHosts: `localhost:${API_PORT},127.0.0.1:${API_PORT}`,
      corsAllowOrigins: RUNNER_ORIGIN,
    });
    runner = await startClientRunner({
      port: RUNNER_PORT,
      apiOrigin: API_ORIGIN,
    });
  });

  test.afterEach(async () => {
    await runner?.stop();
    await api?.stop();
    runner = null;
    api = null;
  });

  test("1l-T15: Paired browser opens Compare tab -> votes with tier pick -> sees reveal + Wilson CI -> reloads with zero duplicates", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 3, enrichedFixtures: true });
    seedAbTrial();

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // Badge shows 1 pending pair on Compare nav button
    await expect(page.getByTestId("nav-compare-badge")).toHaveText("1");
    await page.getByTestId("nav-compare").click();

    await expect(page.getByTestId("compare-panel-a")).toBeVisible();
    await expect(page.getByTestId("compare-panel-b")).toBeVisible();

    // Verify blindness pre-vote (neither panel reveals model names)
    await expect(page.getByTestId("compare-panel-a")).not.toContainText("qwen3.5");
    await expect(page.getByTestId("compare-panel-a")).not.toContainText("qwen4");
    await expect(page.getByTestId("compare-panel-b")).not.toContainText("qwen3.5");
    await expect(page.getByTestId("compare-panel-b")).not.toContainText("qwen4");

    // Pick tier 4 and vote for Option B
    await page.getByTestId("compare-tier-4").click();
    await page.getByTestId("vote-option-b-btn").click();

    // Reveal banner shows model names, feedback recorded, and updated Wilson CI
    await expect(page.getByTestId("compare-reveal-banner")).toBeVisible();
    await expect(page.getByTestId("compare-reveal-banner")).toContainText("qwen4:35b-a3b");
    await expect(page.getByTestId("compare-feedback-status")).toContainText("thumbs_up");
    await expect(page.getByTestId("compare-summary-all")).toContainText("Votes: 1");

    // Reload browser and revisit Compare -> pair is consumed (zero duplicate votes)
    await page.reload();
    await page.getByTestId("nav-compare").click();
    await expect(page.getByTestId("compare-empty-state")).toBeVisible();
    await expect(page.getByTestId("compare-summary-all")).toContainText("Votes: 1");
  });
});
