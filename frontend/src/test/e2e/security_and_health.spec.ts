import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test } from "@playwright/test";

import {
  pairViaUi,
  queryDbState,
  resetAndSeed,
  startApiServer,
  startClientRunner,
  type ManagedProcess,
} from "./helpers.ts";

const FRONTEND_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");

const API_PORT = 18102;
const RUNNER_PORT = 14182;
const API_ORIGIN = `http://localhost:${API_PORT}`;
const RUNNER_ORIGIN = `http://localhost:${RUNNER_PORT}`;

test.describe("1c-T12 & 1c-T13: Hostile XSS/mXSS + CSP Proof & System Health / Metrics / Dead-Letter UI", () => {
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

  test("1c-T12: hostile XSS/mXSS neutralization, zero remote image requests, positive & negative CSP proof", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 2, hostile: true });

    const blockedRequests: string[] = [];
    page.on("request", (req) => {
      if (req.url().includes("blocked.invalid")) {
        blockedRequests.push(req.url());
      }
    });

    // Capture every securitypolicyviolation event in the document
    await page.addInitScript(() => {
      (
        window as unknown as { __cspViolations: Array<{ directive: string; uri: string }> }
      ).__cspViolations = [];
      document.addEventListener("securitypolicyviolation", (e) => {
        (
          window as unknown as { __cspViolations: Array<{ directive: string; uri: string }> }
        ).__cspViolations.push({
          directive: e.effectiveDirective,
          uri: e.blockedURI,
        });
      });
    });

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // Open the hostile item
    const hostileItemId = seed.item_ids[0]!;
    await page.getByTestId(`item-row-${hostileItemId}`).click();
    await expect(page.getByTestId("safe-html-body")).toBeVisible();

    // Verify safe relative link resolved properly and evil JS link neutralized
    const safeLink = page.getByTestId("safe-html-body").locator("a", {
      hasText: "Safe Relative Link",
    });
    await expect(safeLink).toHaveAttribute(
      "href",
      "https://alpha.example.com/2026/11/safe-relative",
    );
    await expect(safeLink).toHaveAttribute("target", "_blank");
    await expect(safeLink).toHaveAttribute("rel", "noopener noreferrer");

    // Verify zero <img> tags rendered and remote image placeholder shown
    expect(await page.getByTestId("safe-html-body").locator("img").count()).toBe(0);
    await expect(page.getByTestId("safe-html-body")).toContainText("Blocked Diagram");

    // Verify extracted text renders as inert plain text
    await page.getByTestId("load-extracted-btn").click();
    await expect(page.getByTestId("extracted-plain-text")).toContainText(
      "<script>ignored()</script>",
    );

    // Search for "Hostile" (matches item with literal <script>alert(1)</script> in title) -> inert snippet rendering
    await page.getByTestId("global-search-input").fill("Hostile");
    await expect(page.getByTestId("reader-item-list")).toContainText("Hostile");
    await expect(page.getByTestId("reader-item-list")).toContainText("<script>alert(1)</script>");

    // Assert zero XSS execution, zero requests to blocked.invalid, zero unexpected CSP violations
    const xssVal = await page.evaluate(
      () => (window as unknown as { __xssExecuted?: unknown }).__xssExecuted,
    );
    expect(xssVal).toBeUndefined();
    expect(blockedRequests).toEqual([]);

    const cspBeforeNegative = await page.evaluate(
      () =>
        (window as unknown as { __cspViolations: Array<{ directive: string; uri: string }> })
          .__cspViolations,
    );
    expect(cspBeforeNegative).toEqual([]);

    // Negative CSP proof: fetch to foreign origin MUST raise a securitypolicyviolation (connect-src)
    await page.evaluate(async () => {
      try {
        await fetch("https://other.example/blocked-by-csp");
      } catch {
        // Expected CSP block
      }
    });
    await page.waitForFunction(
      () =>
        (window as unknown as { __cspViolations: Array<{ directive: string; uri: string }> })
          .__cspViolations.length > 0,
      { timeout: 5_000 },
    );
    const cspAfterNegative = await page.evaluate(
      () =>
        (window as unknown as { __cspViolations: Array<{ directive: string; uri: string }> })
          .__cspViolations,
    );
    expect(
      cspAfterNegative.some(
        (v) => v.directive.startsWith("connect-src") && v.uri.includes("other.example"),
      ),
    ).toBe(true);
  });

  test("1c-T13: System Health, 24h/7d/30d stage metrics, feed cost, pipeline runs, severity-sorted feed health & dead-letter retry/dismiss", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 3, healthFixtures: true });
    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // Navigate to System Health view
    await page.getByTestId("nav-health").click();
    await expect(page.getByTestId("system-health-view")).toBeVisible();

    // VD-T07: Verify Client + Server version display in System Health header with no mismatch badge
    const pkg = JSON.parse(fs.readFileSync(path.join(FRONTEND_DIR, "package.json"), "utf-8")) as {
      version: string;
    };
    const healthResp = await page.request.get(`${API_ORIGIN}/api/v1/health`);
    expect(healthResp.ok()).toBe(true);
    const healthBody = (await healthResp.json()) as { version: string };
    await expect(page.getByTestId("system-health-versions")).toBeVisible();
    const clientVersionText = await page.getByTestId("client-version").textContent();
    expect(clientVersionText).toMatch(
      new RegExp(`^Client v${pkg.version.replaceAll(".", "\\.")} \\([0-9a-f]{12}\\)$`),
    );
    await expect(page.getByTestId("server-version")).toHaveText(`Server v${healthBody.version}`);
    await expect(page.getByTestId("version-mismatch-indicator")).toHaveCount(0);

    // Verify stage metrics table across 24h, 7d, 30d windows
    await expect(page.getByTestId("stage-metrics-table")).toContainText("poll_feed");
    await expect(page.getByTestId("stage-metrics-table")).toContainText("extract_content");

    await page.getByTestId("metrics-window-7d").click();
    await expect(page.getByTestId("stage-metrics-table")).toContainText("poll_feed");
    await page.getByTestId("metrics-window-30d").click();
    await expect(page.getByTestId("stage-metrics-table")).toContainText("poll_feed");

    // Verify per-feed cost table and pipeline runs history table (DW-T13)
    await expect(page.getByTestId("feed-cost-table")).toBeVisible();
    await expect(page.getByText("Recent Pipeline Runs")).toBeVisible();
    await expect(page.getByTestId("pipeline-runs-table")).toContainText("daemon window");
    await expect(page.getByTestId("pipeline-runs-table")).toContainText("partial");

    // Verify Feed Health table sorts broken before degraded before healthy
    const feedRows = await page
      .getByTestId("feed-health-table")
      .locator("tbody tr")
      .allTextContents();
    expect(feedRows.length).toBeGreaterThanOrEqual(3);
    expect(feedRows[0]).toContain("Broken Wire");
    expect(feedRows[1]).toContain("Beta Science");
    expect(feedRows[2]).toContain("Alpha Engineering");

    // Dead-letter table shows 2 dead-letter jobs; Retry job 1 and Dismiss job 2
    await expect(page.getByTestId("dead-letter-count")).toHaveText("2");
    const retryId = seed.dead_letter_job_ids[0]!;
    const dismissId = seed.dead_letter_job_ids[1]!;

    await page.getByTestId(`dl-retry-${retryId}`).click();
    await expect(page.getByTestId("health-action-status")).toContainText(`#${retryId}`);
    await expect(page.getByTestId("dead-letter-count")).toHaveText("1");

    await page.getByTestId(`dl-dismiss-${dismissId}`).click();
    await expect(page.getByTestId("health-action-status")).toContainText(`#${dismissId}`);
    await expect(page.getByTestId("dead-letter-count")).toHaveText("0");

    // Verify PostgreSQL reflects retry (queued) and dismiss (deleted from dead-letter queue)
    const dbState = queryDbState();
    expect(dbState.jobs[String(retryId)]?.status).toBe("queued");
    expect(dbState.jobs[String(dismissId)]).toBeUndefined();
  });

  test("VD-T08: built dist/sw.js and dist/assets/main-*.js share the exact 12-char build hash and embed package version with zero leftover placeholders", () => {
    const distDir = path.join(FRONTEND_DIR, "dist");
    const pkg = JSON.parse(fs.readFileSync(path.join(FRONTEND_DIR, "package.json"), "utf-8")) as {
      version: string;
    };

    const swCode = fs.readFileSync(path.join(distDir, "sw.js"), "utf-8");
    expect(swCode).not.toContain("__SMARTRSS_BUILD_HASH__");
    expect(swCode).not.toContain("__SMARTRSS_APP_VERSION__");

    // VI-05: Anchor hash extraction directly to the SW cache-name construction
    // (`smartrss-shell-${BUILD_HASH}-${ORIGIN_TAG}`), handling both inlined and minified identifiers.
    const inlineMatch = swCode.match(/smartrss-shell-([0-9a-f]{12})-/);
    let swHash: string | null = inlineMatch?.[1] ?? null;
    if (!swHash) {
      const tplMatch = swCode.match(/\$\{([A-Za-z_$][\w$]*)\}\$\{([A-Za-z_$][\w$]*)\}-\$\{/);
      expect(tplMatch).not.toBeNull();
      const prefixIdent = tplMatch![1]!;
      const hashIdent = tplMatch![2]!;
      expect(swCode).toMatch(new RegExp(`\\b${prefixIdent}\\s*=\\s*["']smartrss-shell-["']`));
      const assignMatch = swCode.match(
        new RegExp(`\\b${hashIdent}\\s*=\\s*["']([0-9a-f]{12})["']`),
      );
      expect(assignMatch).not.toBeNull();
      swHash = assignMatch![1]!;
    }

    const assetsDir = path.join(distDir, "assets");
    const jsAssets = fs
      .readdirSync(assetsDir)
      .filter((f) => f.endsWith(".js"))
      .sort();
    const mainBundle = jsAssets.find((f) => f.startsWith("main-"));
    expect(mainBundle).toBeDefined();

    let combinedAssetsCode = "";
    for (const file of jsAssets) {
      const code = fs.readFileSync(path.join(assetsDir, file), "utf-8");
      expect(code).not.toContain("__SMARTRSS_BUILD_HASH__");
      expect(code).not.toContain("__SMARTRSS_APP_VERSION__");
      combinedAssetsCode += code;
    }

    const mainCode = fs.readFileSync(path.join(assetsDir, mainBundle!), "utf-8");
    expect(mainCode).toContain(swHash);
    expect(mainCode).toContain(pkg.version);
    expect(combinedAssetsCode).toContain(swHash);
  });
});
