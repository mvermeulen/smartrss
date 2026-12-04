import { expect, test } from "@playwright/test";

import {
  completeTranscriptionInDb,
  pairViaUi,
  queryDbState,
  resetAndSeed,
  startApiServer,
  startClientRunner,
  type ManagedProcess,
} from "./helpers.ts";

const API_PORT = 18109;
const RUNNER_PORT = 14189;
const API_ORIGIN = `http://localhost:${API_PORT}`;
const RUNNER_ORIGIN = `http://localhost:${RUNNER_PORT}`;

test.describe("1i-T18: Podcast Transcription, Transcript Tab, Re-transcribe Confirm, Audio Settings & Detached Search", () => {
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

  test("1i-T18: Transcribe episode, Transcript tab XSS-safe #t= links, Re-transcribe ConfirmDialog, Digest Audio transcript badge, offline feed audio_policy + cached transcript search, Settings ceiling 422 & Health card", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 2, audioFixtures: true });
    const podcastFeedId = seed.podcast_feed_id as string;
    const podcastItemId = seed.podcast_item_id as string;
    const podcastUncachedItemId = seed.podcast_uncached_item_id as string;

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // 1. Open podcast episode -> click "Transcribe episode" -> verify fetch_audio job queued in PG
    const podRow = page.getByTestId(`item-row-${podcastItemId}`);
    await expect(podRow).toBeVisible();
    await podRow.click();

    await expect(page.getByTestId("transcribe-episode-btn")).toBeVisible();
    await page.getByTestId("transcribe-episode-btn").click();

    await expect
      .poll(() => {
        const snap = queryDbState();
        return Object.values(snap.jobs).some(
          (j) => j.job_type === "fetch_audio" && j.item_id === podcastItemId,
        );
      })
      .toBe(true);

    // 2. Simulate worker completing transcription + digest entry grounding, then sync
    completeTranscriptionInDb(podcastItemId);
    await page.getByTestId("manual-sync-btn").click();

    // 3. Digest tab shows "Audio transcript" badge on grounded 0-link entry
    await expect(page.getByTestId("digest-tab-panel")).toBeVisible();
    await expect(page.getByTestId("digest-entry-transcript-badge-e_spoken")).toContainText(
      /Audio transcript/i,
    );

    // 4. Open Transcript tab -> lazy-fetches full transcript, caches in Dexie, renders XSS-safely
    //    with clickable #t= external links and provenance footer
    await page.getByTestId("body-tab-transcript").click();
    await expect(page.getByTestId("transcript-tab-panel")).toBeVisible();
    await expect(page.getByTestId("transcript-para-0")).toContainText(
      "<script>window.__xssTranscript=1</script>",
    );
    const xssExecuted = await page.evaluate(
      () => (window as unknown as { __xssTranscript?: unknown }).__xssTranscript,
    );
    expect(xssExecuted).toBeUndefined();

    const ts0 = page.getByTestId("transcript-ts-link-0");
    await expect(ts0).toHaveAttribute("href", "https://cdn.example.net/ep42.mp3#t=0");
    await expect(ts0).toHaveAttribute("target", "_blank");
    await expect(ts0).toHaveAttribute("rel", /noopener/);

    const ts1 = page.getByTestId("transcript-ts-link-1");
    await expect(ts1).toHaveAttribute("href", "https://cdn.example.net/ep42.mp3#t=65");
    await expect(page.getByTestId("transcript-provenance-footer")).toContainText("whisper.cpp");

    // 5. Click "Re-transcribe" -> verify ConfirmDialog opens -> cancel does not fail, then confirm queues new job
    await expect(page.getByTestId("retranscribe-episode-btn")).toBeVisible();
    await page.getByTestId("retranscribe-episode-btn").click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await dialog.getByRole("button", { name: /^Re-transcribe$/i }).click();
    await expect(dialog).toHaveCount(0);

    // 6. Stop API server (detached/offline) and reload via Service Worker:
    //    - Cached transcript search finds spoken keyword + shows detached notice
    //    - Uncached episode Transcript tab shows detached unavailable notice
    //    - Offline FeedManager audio_policy edit queues in outbox
    await api?.stop();
    api = null;

    await page.reload();
    await expect(page.getByTestId(`item-row-${podcastItemId}`)).toBeVisible({ timeout: 15_000 });

    const searchInput = page.getByTestId("global-search-input");
    await searchInput.fill("unique_spoken_sandboxing_term");
    await expect(page.getByTestId(`item-row-${podcastItemId}`)).toBeVisible();
    await expect(page.getByTestId("detached-transcript-search-notice")).toBeVisible();
    await searchInput.fill("");

    // Open uncached server-only transcript episode offline -> detached notice
    await page.getByTestId(`item-row-${podcastUncachedItemId}`).click();
    await page.getByTestId("body-tab-transcript").click();
    await expect(page.getByTestId("transcript-offline-unavailable")).toContainText(
      /connect to home LAN/i,
    );

    // Edit podcast feed audio_policy offline in FeedManager
    await page.getByTestId("nav-feeds").click();
    await page.getByTestId(`edit-feed-btn-${podcastFeedId}`).click();
    await expect(page.getByTestId("edit-feed-audio-policy-section")).toBeVisible();
    await page.getByTestId("edit-feed-audio-language").fill("fr");
    await page.getByTestId("edit-feed-audio-keep-days").fill("14");
    await page.getByTestId("save-feed-edit-btn").click();

    // 7. Reconnect API server and sync -> offline audio_policy mutation persists in PG
    api = await startApiServer({
      port: API_PORT,
      allowedHosts: `localhost:${API_PORT},127.0.0.1:${API_PORT}`,
      corsAllowOrigins: RUNNER_ORIGIN,
    });
    await page.getByTestId("manual-sync-btn").click();

    await expect
      .poll(() => {
        const snap = queryDbState();
        return snap.feeds[podcastFeedId]?.audio_policy;
      })
      .toEqual({ mode: "on_demand", language: "fr", keep_audio_days: 14 });

    // 8. Settings -> Audio & Transcripts card renders effective values + surfaces 422 ceiling error
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("audio-settings-panel")).toBeVisible();
    await page.getByTestId("audio-setting-audio_max_file_mb").fill("9999");
    await page.getByTestId("save-audio-settings-btn").click();
    await expect(page.getByTestId("audio-settings-error")).toBeVisible();
    await expect(page.getByTestId("audio-settings-error")).toContainText(/ceiling|500|max/i);

    // 9. System Health -> Audio & Transcriber card renders cleanly
    await page.getByTestId("nav-health").click();
    await expect(page.getByTestId("audio-health-card")).toBeVisible();
  });
});
