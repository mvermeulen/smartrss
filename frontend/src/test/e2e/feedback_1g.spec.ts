import { expect, test } from "@playwright/test";

import {
  pairViaUi,
  queryDbState,
  resetAndSeed,
  startApiServer,
  startClientRunner,
  type ManagedProcess,
} from "./helpers.ts";

const API_PORT = 18107;
const RUNNER_PORT = 14187;
const API_ORIGIN = `http://localhost:${API_PORT}`;
const RUNNER_ORIGIN = `http://localhost:${RUNNER_PORT}`;

test.describe("1g-T15: Explicit Feedback, Inline Feed Notes, Promotion, Offline Flush & Calibration UI", () => {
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

  test("1g-T15: rate items, inline feed notes on read item, offline vote+note+archive+SW reload+flush, promote & calibration card", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 4, researchFixtures: true });
    const item0 = seed.item_ids[0] as string;
    const item1 = seed.item_ids[1] as string;
    const alphaFeedId = seed.feed_ids.alpha;
    const betaFeedId = seed.feed_ids.beta;

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // 1. Verify separated Curation Feedback strip, distinct Re-summarize / Dig Deeper labels & Retry with Dig Deeper (TR-07)
    await page.getByTestId(`item-row-${item0}`).click();
    await expect(page.getByTestId("re-enrich-item-btn")).toHaveText("Re-summarize");
    await expect(page.getByTestId("dig-deeper-btn")).toHaveText("Dig Deeper");
    await expect(page.getByTestId("curation-feedback-strip")).toBeVisible();
    await expect(page.getByTestId("retry-source-dig-deeper-btn-1")).toBeVisible();

    // 2. Mark item0 read, rate 👍 via keyboard 'u' + save reason, verify badge & DB persistence
    await page.keyboard.press("m");
    await page.keyboard.press("u");
    await expect(page.getByTestId("feedback-thumbs-up-btn")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await page.getByTestId("feedback-reason-input").fill("Deep technical benchmark");
    await page.getByTestId("feedback-save-reason-btn").click();

    await expect
      .poll(() => {
        const snap = queryDbState();
        return (snap.feedback_events ?? []).some(
          (e) =>
            e.target_id === item0 &&
            e.feedback_type === "thumbs_up" &&
            e.reason_text === "Deep technical benchmark",
        );
      })
      .toBe(true);

    // 3. Open inline Feed Notes drawer via 'n' shortcut on this read item, add a note, and click "Re-enrich this item + unread" (GD-08)
    await page.keyboard.press("n");
    await expect(page.getByTestId("feed-notes-drawer")).toBeVisible();
    await expect(page.getByTestId("feed-notes-budget-meter")).toContainText("450 tokens used");
    await page.getByTestId("add-feed-note-input").fill("Boost primary paper benchmarks");
    await page.getByTestId("add-feed-note-btn").click();

    await expect
      .poll(() => {
        const snap = queryDbState();
        return (snap.feedback_events ?? []).some(
          (e) =>
            e.target_id === alphaFeedId &&
            e.feedback_type === "feed_instruction" &&
            e.reason_text === "Boost primary paper benchmarks" &&
            e.archived_at === null,
        );
      })
      .toBe(true);

    await page.getByTestId("re-enrich-item-and-unread-btn").click();
    await expect(page.getByTestId("re-enrich-toast")).toContainText("Queued this item plus");

    // 4. Go offline (stop API server), vote 👎 on item1 + add & archive a feed note offline, reload via SW, reconnect & flush
    await api?.stop();
    api = null;

    await page.getByTestId("manual-sync-btn").click();
    await expect(page.getByTestId("dig-deeper-btn")).toBeDisabled({ timeout: 10_000 });

    await page.getByTestId(`item-row-${item1}`).click();
    // FT-01 / FT-02: switching items closes Feed Notes drawer and must not move focus into the note input
    await expect(page.getByTestId("feed-notes-drawer")).toHaveCount(0);
    const activeAfterSelect = await page.evaluate(() => {
      const el = document.activeElement;
      return el ? `${el.tagName}:${el.getAttribute("data-testid") ?? ""}` : "";
    });
    expect(activeAfterSelect).not.toContain("add-feed-note-input");
    await page.keyboard.press("d");
    await expect(page.getByTestId("feedback-thumbs-down-btn")).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    // Add an offline feed note, then archive it offline
    await page.keyboard.press("n");
    await expect(page.getByTestId("feed-notes-drawer")).toBeVisible();
    await expect(page.getByTestId("add-feed-note-input")).toBeFocused();
    await page.getByTestId("add-feed-note-input").fill("Temp offline note to archive");
    await page.getByTestId("add-feed-note-btn").click();
    const tempChip = page
      .getByTestId("feed-notes-drawer")
      .locator("[data-testid^='feed-note-chip-']", { hasText: "Temp offline note to archive" });
    await expect(tempChip).toBeVisible();
    await tempChip.locator("button").click();
    await expect(tempChip).toHaveCount(0);

    // Reload while still offline (Service Worker serves shell + IndexedDB outbox survives)
    await page.reload();
    await expect(page.getByTestId(`item-row-${item1}`)).toBeVisible({ timeout: 15_000 });
    await expect(
      page.getByTestId(`item-row-${item1}`).getByTestId("item-feedback-badge"),
    ).toHaveAttribute("aria-label", "Rated not relevant");

    // Reconnect API server and flush offline outbox cleanly
    api = await startApiServer({
      port: API_PORT,
      allowedHosts: `localhost:${API_PORT},127.0.0.1:${API_PORT}`,
      corsAllowOrigins: RUNNER_ORIGIN,
    });
    await page.getByTestId("manual-sync-btn").click();

    await expect
      .poll(() => {
        const snap = queryDbState();
        const hasDown = (snap.feedback_events ?? []).some(
          (e) => e.target_id === item1 && e.feedback_type === "thumbs_down",
        );
        const hasArchivedTemp = (snap.feedback_events ?? []).some(
          (e) =>
            (e.target_id === alphaFeedId || e.target_id === betaFeedId) &&
            e.feedback_type === "feed_instruction" &&
            e.reason_text === "Temp offline note to archive" &&
            e.archived_at !== null,
        );
        return { hasDown, hasArchivedTemp };
      })
      .toEqual({ hasDown: true, hasArchivedTemp: true });

    // 5. Feed Manager: promote the remaining active note into standing curation_instructions + inspect Add Feed research_policy toggles
    await page.getByTestId("nav-feeds").click();
    await expect(page.getByTestId("add-feed-research-enabled")).toBeVisible();
    await expect(page.getByTestId(`feed-notes-badge-${alphaFeedId}`)).toContainText("1 note");

    await page.getByTestId(`edit-feed-btn-${alphaFeedId}`).click();
    await expect(page.getByTestId("edit-feed-notes-section")).toBeVisible();
    await page.locator("[data-testid^='select-promote-note-']").first().check();
    await page.getByTestId("open-promote-preview-btn").click();
    await expect(page.getByTestId("promote-notes-panel")).toBeVisible();
    await page.getByTestId("confirm-promote-notes-btn").click();
    await expect(page.getByTestId("promote-notes-status")).toContainText("Promoted 1 note(s)");

    await expect
      .poll(() => {
        const snap = queryDbState();
        const feedRow = snap.feeds[alphaFeedId];
        return {
          ver: feedRow?.config_version,
          hasMerged: feedRow?.curation_instructions.includes("Boost primary paper benchmarks"),
        };
      })
      .toEqual({ ver: 2, hasMerged: true });

    await page.getByRole("button", { name: "Cancel" }).click();

    // 6. Settings: verify Calibration ON card & eval-readiness counts (OQ-1)
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("calibration-settings-card")).toBeVisible();
    await expect(page.getByTestId("calibration-status-badge")).toHaveText("Calibration ON");
    await expect(page.getByTestId("feedback-summary-counts")).toContainText("2");
  });
});
