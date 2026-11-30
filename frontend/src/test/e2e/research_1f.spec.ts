import { expect, test } from "@playwright/test";

import {
  pairViaUi,
  queryDbState,
  resetAndSeed,
  startApiServer,
  startClientRunner,
  type ManagedProcess,
} from "./helpers.ts";

const API_PORT = 18106;
const RUNNER_PORT = 14186;
const API_ORIGIN = `http://localhost:${API_PORT}`;
const RUNNER_ORIGIN = `http://localhost:${RUNNER_PORT}`;

test.describe("1f-T15: Mini-Research UI, Dig Deeper, PDF Policy, Guardrails & Offline Search", () => {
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

  test("1f-T15: inspect research context/pills, enable PDFs & Dig Deeper, configure guardrails, and search offline", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 3, researchFixtures: true });
    const researchedItemId = seed.item_ids[0] as string;
    const alphaFeedId = seed.feed_ids.alpha;

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // 1. Open seeded researched item and inspect research_context + rich source pills
    await page.getByTestId(`item-row-${researchedItemId}`).click();
    await expect(page.getByTestId("research-context-callout")).toContainText(
      "QuantumTensorZero achieves 2.8x throughput",
    );
    const pill0 = page.getByTestId("research-source-pill-0");
    await expect(pill0).toContainText("arXiv");
    await expect(pill0).toContainText("QuantumTensorZero Paper");
    await expect(pill0).toContainText("16p");
    await expect(pill0).toContainText("2.3 MB");

    const pill1 = page.getByTestId("research-source-pill-1");
    await expect(pill1).toContainText("PDF");
    await expect(pill1).toContainText("Skipped");
    await expect(page.getByTestId("enable-pdfs-dig-deeper-btn")).toBeVisible();

    // 2. Click inline "Enable PDFs for this feed & Dig Deeper" -> updates feed policy & queues mini_research job in PG
    await page.getByTestId("enable-pdfs-dig-deeper-btn").click();
    await expect(page.getByTestId("re-enrich-toast")).toContainText("Research queued");

    await expect
      .poll(() => {
        const snap = queryDbState();
        const feedPdf = snap.feeds[alphaFeedId]?.research_policy?.fetch_pdfs;
        const hasJob = Object.values(snap.jobs).some(
          (j) => j.job_type === "mini_research" && j.item_id === researchedItemId,
        );
        return { feedPdf, hasJob };
      })
      .toEqual({ feedPdf: true, hasJob: true });

    // 3. Configure Mini-Research & PDF Guardrails in Settings
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("research-settings-form")).toBeVisible();
    await page.getByTestId("research-max-pdf-pages-input").fill("999");
    await expect(page.getByTestId("research-settings-error")).toBeVisible();
    await expect(page.getByTestId("save-research-settings-btn")).toBeDisabled();

    await page.getByTestId("research-max-pdf-pages-input").fill("65");
    await expect(page.getByTestId("save-research-settings-btn")).toBeEnabled();
    await page.getByTestId("save-research-settings-btn").click();
    await expect(page.getByTestId("research-settings-status")).toContainText("saved");

    // 4. Go offline (stop API server) -> Dig Deeper is disabled, but detached local search still finds QuantumTensorZero!
    await page.getByTestId("nav-reader").click();
    await page.getByTestId(`item-row-${researchedItemId}`).click();
    await expect(page.getByTestId("dig-deeper-btn")).toBeEnabled();

    await api?.stop();
    api = null;

    // Trigger manual sync / probe so client detects offline state immediately
    await page.getByTestId("manual-sync-btn").click();
    await expect(page.getByTestId("dig-deeper-btn")).toBeDisabled({ timeout: 10_000 });
    await expect(page.getByTestId("dig-deeper-btn")).toHaveAttribute(
      "title",
      /Requires server connection/,
    );

    // Offline local search matches cached research_context term
    const searchInput = page.getByTestId("global-search-input");
    await searchInput.fill("QuantumTensorZero");
    await expect(page.getByTestId(`item-row-${researchedItemId}`)).toBeVisible();
  });
});
