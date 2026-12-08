import { expect, test } from "@playwright/test";

import {
  bumpInterestProfileInDb,
  pairViaUi,
  queryDbState,
  resetAndSeed,
  startApiServer,
  startClientRunner,
  type ManagedProcess,
} from "./helpers.ts";

const API_PORT = 18104;
const RUNNER_PORT = 14184;
const API_ORIGIN = `http://localhost:${API_PORT}`;
const RUNNER_ORIGIN = `http://localhost:${RUNNER_PORT}`;

test.describe("1d-T15: Enriched Reader, Failed Banner, Tag Filter Offline Reload, Curation Editors & LLM Health", () => {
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

  test("1d-T15: displays enrichment, failed banner + re-enrich, tag filter offline, profile 409 & LLM health", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 3, healthFixtures: true, enrichedFixtures: true });
    const enrichedId = seed.item_ids[0]!;
    const failedId = seed.item_ids[1]!;

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // 1. Enriched item renders TL;DR, takeaways, tier, rationale, and clickable tags
    await page.getByTestId(`item-row-${enrichedId}`).click();
    await expect(page.getByTestId("enrichment-card")).toBeVisible();
    await expect(page.getByTestId("enrichment-card")).toContainText(
      "Deep dive into PostgreSQL MVCC visibility maps",
    );
    await expect(page.getByTestId("enrichment-card")).toContainText(
      "Visibility maps enable index-only scans.",
    );
    await expect(page.getByTestId("re-enrich-item-btn")).toBeVisible();

    // 2. Failed item renders "AI enrichment failed" banner + Re-enrich button (W-15)
    await page.getByTestId(`item-row-${failedId}`).click();
    await expect(page.getByTestId("enrichment-failed-banner")).toBeVisible();
    await expect(page.getByTestId("enrichment-failed-banner")).toContainText(
      "AI enrichment failed",
    );
    await page.getByTestId("enrichment-failed-retry-btn").click();
    await expect(page.getByTestId("re-enrich-toast")).toBeVisible();

    // 3. Clickable #postgresql tag filters list & survives reload
    await page.getByTestId(`item-row-${enrichedId}`).click();
    await page.getByTestId("reading-tag-pill-postgresql").click();
    await expect(page.getByTestId("active-tag-filter-bar")).toContainText("#postgresql");
    await expect(page.getByTestId(`item-row-${enrichedId}`)).toBeVisible();
    await expect(page.getByTestId(`item-row-${failedId}`)).toHaveCount(0);

    // Clear tag filter before navigating to Settings
    await page.getByTestId("clear-tag-filter-btn").click();

    // 4. Settings -> Interest Profile save + 409 conflict diff + Prompt editor visible
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("interest-profile-section")).toBeVisible();
    await page.getByTestId("interest-profile-textarea").fill("# Updated Online\n- Rust & Postgres");
    await page.getByTestId("save-interest-profile-btn").click();
    await expect(page.getByTestId("interest-profile-section")).toContainText("v2");

    // Simulate concurrent server bump -> 409 conflict diff
    bumpInterestProfileInDb("# Server Concurrent Version 3\n- Consensus");
    await page.getByTestId("interest-profile-textarea").fill("# My Stale Local Draft");
    await page.getByTestId("save-interest-profile-btn").click();
    await expect(page.getByTestId("interest-profile-conflict")).toBeVisible();
    await expect(page.getByTestId("prompt-templates-section")).toBeVisible();

    // 5. System Health displays LLM Runtime Card (unreachable since ...), Readiness Lag, and Breakdown
    await page.getByTestId("nav-health").click();
    await expect(page.getByTestId("llm-health-card")).toBeVisible();
    await expect(page.getByTestId("llm-unavailable-since")).toBeVisible();
    await expect(page.getByTestId("readiness-lag-card")).toBeVisible();
    await expect(page.getByTestId("llm-breakdown-table")).toBeVisible();
    await expect(page.getByTestId("llm-breakdown-table")).toContainText("qwen3.5");

    // 6. Stop API -> tag filter still works offline & Settings curation editors disable cleanly
    await page.getByTestId("nav-reader").click();
    await page.getByTestId(`item-row-${enrichedId}`).click();
    await page.getByTestId("reading-tag-pill-postgresql").click();
    await expect(page.getByTestId("active-tag-filter-bar")).toContainText("#postgresql");

    await api?.stop();
    api = null;

    await page.reload();
    await expect(page.getByTestId("active-tag-filter-bar")).toContainText("#postgresql");
    await expect(page.getByTestId(`item-row-${enrichedId}`)).toBeVisible();

    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("save-interest-profile-btn")).toBeDisabled();
  });

  test("BR-01/BR-02: filtered bulk mark-read and Shift+A mark only items in view locally and in PostgreSQL", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 3, enrichedFixtures: true });
    const taggedId = seed.item_ids[0]!;
    const untagged1Id = seed.item_ids[1]!;
    const untagged2Id = seed.item_ids[2]!;

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // 1. Tag filter + "Mark all in view read" (reproduces the owner's incident steps)
    await page.getByTestId(`item-row-${taggedId}`).click();
    await page.getByTestId("reading-tag-pill-postgresql").click();
    await expect(page.getByTestId("active-tag-filter-bar")).toContainText("#postgresql");
    await expect(page.getByTestId(`item-row-${taggedId}`)).toBeVisible();
    await expect(page.getByTestId(`item-row-${untagged1Id}`)).toHaveCount(0);

    await page.getByTestId("bulk-mark-read-menu-btn").click();
    await page.getByTestId("bulk-read-all-btn").click();

    // BR-02: dialog shows exact count (1) and active filter (#postgresql)
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText('Mark 1 unread item in "Unread · #postgresql" as read?');
    await dialog.getByRole("button", { name: /Mark Read/i }).click();
    await expect(dialog).toHaveCount(0);

    // Wait for outbox push to drain to PostgreSQL
    await expect
      .poll(() => queryDbState().items[taggedId]?.state, { timeout: 10_000 })
      .toBe("read");

    // Clear tag filter: untagged items remain unread in UI AND in PostgreSQL
    await page.getByTestId("clear-tag-filter-btn").click();
    await expect(page.getByTestId(`item-row-${untagged1Id}`)).toHaveAttribute(
      "data-item-state",
      "unread",
    );
    await expect(page.getByTestId(`item-row-${untagged2Id}`)).toHaveAttribute(
      "data-item-state",
      "unread",
    );

    const dbAfterTag = queryDbState();
    expect(dbAfterTag.items[taggedId]?.state).toBe("read");
    expect(dbAfterTag.items[untagged1Id]?.state).toBe("unread");
    expect(dbAfterTag.items[untagged2Id]?.state).toBe("unread");

    // 2. Starred smart view + Shift+A keyboard shortcut marks only the starred unread item
    // (seeded item_ids[1] is starred & unread; item_ids[2] is unstarred & unread)
    await page.getByTestId("smart-filter-starred").click();
    await expect(page.getByTestId(`item-row-${untagged1Id}`)).toBeVisible();
    await expect(page.getByTestId(`item-row-${untagged2Id}`)).toHaveCount(0);

    await page.keyboard.press("Shift+A");
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText('Mark 1 unread item in "Starred" as read?');
    await dialog.getByRole("button", { name: /Mark Read/i }).click();
    await expect(dialog).toHaveCount(0);

    await expect
      .poll(() => queryDbState().items[untagged1Id]?.state, { timeout: 10_000 })
      .toBe("read");

    const dbAfterStarred = queryDbState();
    expect(dbAfterStarred.items[untagged1Id]?.state).toBe("read");
    expect(dbAfterStarred.items[untagged2Id]?.state).toBe("unread");

    // 3. Search mode suppresses Shift+A keyboard shortcut
    await page.getByTestId("global-search-input").fill("Article");
    await page.getByTestId("global-search-input").blur();
    await page.keyboard.press("Shift+A");
    await expect(dialog).toHaveCount(0);
  });
});
