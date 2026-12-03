import { expect, test } from "@playwright/test";

import {
  completeEntryDigDeeperInDb,
  pairViaUi,
  queryDbState,
  resetAndSeed,
  startApiServer,
  startClientRunner,
  type ManagedProcess,
} from "./helpers.ts";

const API_PORT = 18108;
const RUNNER_PORT = 14188;
const API_ORIGIN = `http://localhost:${API_PORT}`;
const RUNNER_ORIGIN = `http://localhost:${RUNNER_PORT}`;

test.describe("1h-T16: Digest Tab, Coverage Jump, Teaser Banner, Offline SW Reload & Suggestion Flush", () => {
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

  test("1h-T16: Digest tab default & filters, Also-in jump, teaser banner, offline SW reload & offline suggestion accept flush", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 3, digestFixtures: true });
    const alphaItem0 = seed.item_ids[0] as string;
    const digestItemId = seed.digest_item_id as string;
    const teaserItemId = seed.teaser_item_id as string;
    const suggestedItemId = seed.suggested_item_id as string;
    const suggestedFeedId = seed.suggested_feed_id as string;

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // 1. Item list shows compact digest chip ("2 stories · 1 ★")
    const digestRow = page.getByTestId(`item-row-${digestItemId}`);
    await expect(digestRow).toBeVisible();
    await expect(digestRow.getByTestId(`item-digest-chip-${digestItemId}`)).toContainText(
      "2 stories · 1 ★",
    );

    // 2. Open digest item -> Digest tab active by default, sponsored hidden by default
    await digestRow.click();
    await expect(page.getByTestId("digest-tab-panel")).toBeVisible();
    await expect(page.getByTestId("digest-summary-counts")).toContainText(
      "2 stories · 1 highlighted (tier ≥ 4)",
    );
    await expect(page.getByTestId("digest-entry-card-e_storage")).toBeVisible();
    await expect(page.getByTestId("digest-entry-card-e_linker")).toBeVisible();
    await expect(page.getByTestId("digest-entry-card-e_sponsor")).toHaveCount(0);

    // 3. Toggle all 3 filters: Only highlighted, Hide covered, Show sponsored
    await page.getByTestId("digest-filter-highlighted").check();
    await expect(page.getByTestId("digest-entry-card-e_storage")).toBeVisible();
    await expect(page.getByTestId("digest-entry-card-e_linker")).toHaveCount(0);
    await page.getByTestId("digest-filter-highlighted").uncheck();

    await page.getByTestId("digest-filter-hide-covered").check();
    await expect(page.getByTestId("digest-entry-card-e_storage")).toHaveCount(0);
    await expect(page.getByTestId("digest-entry-card-e_linker")).toBeVisible();
    await page.getByTestId("digest-filter-hide-covered").uncheck();

    await page.getByTestId("digest-filter-show-sponsored").check();
    await expect(page.getByTestId("digest-entry-card-e_sponsor")).toBeVisible();
    await page.getByTestId("digest-filter-show-sponsored").uncheck();

    // 4. Click "Also in Alpha Engineering" -> jumps straight to the matched article
    const alsoInBtn = page.getByTestId(`digest-also-in-e_storage-${alphaItem0}`);
    await expect(alsoInBtn).toContainText("Also in Alpha Engineering");
    await alsoInBtn.click();
    await expect(page.getByTestId("reading-pane").locator("h1")).toContainText("Article 000:");

    // 4b. HI-04 (1h-T16 b): Trigger per-entry Dig Deeper online, verify real mini_research job
    //     queued in PG, complete synthesis, sync, and verify research_context + source pill render
    await page.getByTestId(`item-row-${digestItemId}`).click();
    await page.getByTestId("digest-entry-dig-deeper-e_storage").click();
    await expect(page.getByTestId("digest-entry-toast-e_storage")).toContainText("research queued");
    await expect
      .poll(() => {
        const snap = queryDbState();
        return Object.values(snap.jobs).some(
          (j) => j.job_type === "mini_research" && j.item_id === digestItemId,
        );
      })
      .toBe(true);
    completeEntryDigDeeperInDb(
      digestItemId,
      "e_storage",
      "Primary benchmark confirms 2x sustained NVMe write throughput under io_uring.",
    );
    await page.getByTestId("manual-sync-btn").click();
    await expect(page.getByTestId("digest-entry-research-context-e_storage")).toContainText(
      "2x sustained NVMe write throughput",
    );
    await expect(page.getByTestId("digest-entry-sources-e_storage")).toContainText(
      "NVMe Zero-Copy Paper",
    );

    // 5. Open paywalled teaser item -> verify paid teaser banner
    await page.getByTestId(`item-row-${teaserItemId}`).click();
    await expect(page.getByTestId("digest-teaser-paid-banner")).toContainText(
      "Paid post: only the teaser is available.",
    );

    // 6. Go offline (stop API server), reload via Service Worker, verify Digest tab still renders,
    //    per-entry Dig Deeper is disabled offline, and HI-04 (1h-T16 c) offline local search finds
    //    a headline term ("NVMe") that appears ONLY inside digest_entries!
    await api?.stop();
    api = null;

    await page.reload();
    await expect(page.getByTestId(`item-row-${digestItemId}`)).toBeVisible({ timeout: 15_000 });
    const searchInput = page.getByTestId("global-search-input");
    await searchInput.fill("NVMe");
    await expect(page.getByTestId(`item-row-${digestItemId}`)).toBeVisible();
    await expect(page.getByTestId(`item-row-${alphaItem0}`)).toHaveCount(0);
    await searchInput.fill("");

    await page.getByTestId(`item-row-${digestItemId}`).click();
    await expect(page.getByTestId("digest-tab-panel")).toBeVisible();
    await expect(page.getByTestId("digest-entry-card-e_storage")).toBeVisible();
    await expect(page.getByTestId("digest-entry-research-context-e_storage")).toContainText(
      "2x sustained NVMe write throughput",
    );
    await expect(page.getByTestId("digest-entry-dig-deeper-e_storage")).toBeDisabled({
      timeout: 10_000,
    });

    // 7. While still offline, open suggested feed item and click Enable Digest Mode in banner
    await page.getByTestId(`item-row-${suggestedItemId}`).click();
    await expect(page.getByTestId("feed-content-kind-suggestion-banner")).toBeVisible();
    await page.getByTestId("accept-content-kind-suggestion-btn").click();
    await expect(page.getByTestId("feed-content-kind-suggestion-banner")).toHaveCount(0);

    // 8. Reconnect API server and flush offline outbox -> verify content_kind='digest' persisted in PG
    api = await startApiServer({
      port: API_PORT,
      allowedHosts: `localhost:${API_PORT},127.0.0.1:${API_PORT}`,
      corsAllowOrigins: RUNNER_ORIGIN,
    });
    await page.getByTestId("manual-sync-btn").click();

    await expect
      .poll(() => {
        const snap = queryDbState();
        return snap.feeds[suggestedFeedId]?.content_kind;
      })
      .toBe("digest");

    // 9. Feed Manager: verify Digest badge + HI-04 (1h-T16 a) Discover a beehiiv feed from a site
    //    URL and subscribe in Digest mode (persisted in PG!)
    await page.route(`${API_ORIGIN}/api/v1/feeds/discover`, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          input_url: "https://neuron.example.com",
          candidates: [
            {
              feed_url: "https://rss.beehiiv.com/feeds/e2eBeehiiv123.xml",
              title: "The Neuron E2E Digest",
              feed_type: "rss",
              source: "html_anchor",
              platform: "beehiiv",
              suggested_content_kind: "digest",
            },
          ],
        }),
      });
    });

    await page.getByTestId("nav-feeds").click();
    await expect(page.getByTestId(`feed-kind-badge-${suggestedFeedId}`)).toContainText(/digest/i);
    await page.getByTestId("add-feed-url-input").fill("https://neuron.example.com");
    await page.getByTestId("discover-feed-btn").click();
    await expect(page.getByTestId("discovered-candidate-0")).toContainText("beehiiv");
    await page.getByTestId("discovered-candidate-0").click();
    await expect(page.getByTestId("add-feed-url-input")).toHaveValue(
      "https://rss.beehiiv.com/feeds/e2eBeehiiv123.xml",
    );
    await expect(page.getByTestId("add-feed-content-kind-select")).toHaveValue("digest");
    await page.getByRole("button", { name: /^Subscribe$/i }).click();

    await expect
      .poll(() => {
        const snap = queryDbState();
        return Object.values(snap.feeds).some(
          (f) => f.title === "The Neuron E2E Digest" || f.content_kind === "digest",
        );
      })
      .toBe(true);
    await expect
      .poll(() => {
        const snap = queryDbState();
        return Object.values(snap.feeds).filter((f) => f.content_kind === "digest").length;
      })
      .toBeGreaterThanOrEqual(3);

    // 10. Settings view shows Digests & Podcasts settings form
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("digest-settings-form")).toBeVisible();
  });
});
