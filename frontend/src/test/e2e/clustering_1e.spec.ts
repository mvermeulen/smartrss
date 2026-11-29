import { expect, test } from "@playwright/test";

import {
  pairViaUi,
  queryDbState,
  resetAndSeed,
  startApiServer,
  startClientRunner,
  type ManagedProcess,
} from "./helpers.ts";

const API_PORT = 18105;
const RUNNER_PORT = 14185;
const API_ORIGIN = `http://localhost:${API_PORT}`;
const RUNNER_ORIGIN = `http://localhost:${RUNNER_PORT}`;

test.describe("1e-T14: Grouped Cluster UI, Expand/Collapse, Mark Cluster Read, Offline Split & Settings/Health", () => {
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

  test("1e-T14: grouped expand/collapse, inherited badge, 1-click cluster read, offline split & clustering settings/health", async ({
    page,
  }) => {
    const seed = resetAndSeed({ items: 5, clusterFixtures: true });
    const [c1Rep, c1Inherited, c1Third, c2Rep, c2Child] = seed.item_ids as [
      string,
      string,
      string,
      string,
      string,
    ];
    const [c1Id, c2Id] = seed.cluster_ids as [string, string];

    await page.goto(RUNNER_ORIGIN);
    await pairViaUi(page, seed.pairing_code);

    // 1. Default Grouped mode collapses 3-item cluster c1 to 1 representative row with "3 sources ▸"
    const c1Group = page.getByTestId(`cluster-group-${c1Id}`);
    await expect(c1Group).toBeVisible();
    await expect(c1Group.getByTestId("cluster-expand-btn")).toContainText("3 sources");
    await expect(page.getByTestId(`item-row-${c1Inherited}`)).toHaveCount(0);

    // Expand cluster c1 -> indented children appear; click inherited child -> ReadingPane shows
    // Story Cluster sibling panel AND plain-text "Inherited from primary" badge
    await c1Group.getByTestId("cluster-expand-btn").click();
    await expect(page.getByTestId(`item-row-${c1Inherited}`)).toBeVisible();
    await expect(page.getByTestId(`item-row-${c1Third}`)).toBeVisible();

    await page.getByTestId(`item-row-${c1Inherited}`).click();
    await expect(page.getByTestId("reading-cluster-panel")).toBeVisible();
    await expect(page.getByTestId("enrichment-inherited-badge")).toContainText(
      "Inherited from primary",
    );

    // Press `m` on inherited child -> marks ONLY that child read, leaving siblings unread (FR-STATE-03)
    await page.keyboard.press("m");
    await expect(page.getByTestId(`item-row-${c1Inherited}`)).toHaveCount(0); // Unread view
    await expect(page.getByTestId(`item-row-${c1Rep}`)).toBeVisible();
    await expect(page.getByTestId(`item-row-${c1Third}`)).toBeVisible();

    // 2. Click 1-click "✓ Cluster" button on c1 -> marks remaining unread members read & syncs to PG
    await c1Group.getByTestId("mark-cluster-read-btn").click();
    await expect(page.getByTestId(`cluster-group-${c1Id}`)).toHaveCount(0);

    await expect
      .poll(() => {
        const snap = queryDbState();
        return [
          snap.items[c1Rep]?.state,
          snap.items[c1Inherited]?.state,
          snap.items[c1Third]?.state,
        ];
      })
      .toEqual(["read", "read", "read"]);

    // 3. Deduplication & Clustering settings live validation + Embedding Runtime card in Health
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("clustering-settings-form")).toBeVisible();
    await page.getByTestId("cluster-borderline-threshold-input").fill("0.95");
    await page.getByTestId("cluster-auto-merge-threshold-input").fill("0.88");
    await expect(page.getByTestId("clustering-threshold-error")).toBeVisible();
    await expect(page.getByTestId("save-clustering-settings-btn")).toBeDisabled();

    await page.getByTestId("cluster-borderline-threshold-input").fill("0.82");
    await page.getByTestId("cluster-auto-merge-threshold-input").fill("0.90");
    await expect(page.getByTestId("save-clustering-settings-btn")).toBeEnabled();
    await page.getByTestId("save-clustering-settings-btn").click();
    await expect(page.getByTestId("clustering-settings-status")).toContainText("saved");

    await page.getByTestId("nav-health").click();
    await expect(page.getByTestId("embedding-health-card")).toBeVisible();
    await expect(page.getByTestId("embedding-health-badge")).toBeVisible();
    await expect(page.getByTestId("embedding-pending-count")).toContainText("Semantic pending:");

    // 4. Offline Split from Cluster on c2 -> immediately detaches locally, survives reload, syncs on reconnect!
    await page.getByTestId("nav-reader").click();
    const c2Group = page.getByTestId(`cluster-group-${c2Id}`);
    await expect(c2Group).toBeVisible();
    await c2Group.getByTestId("cluster-expand-btn").click();
    await page.getByTestId(`item-row-${c2Child}`).click();
    await expect(page.getByTestId("split-cluster-btn")).toBeVisible();

    // Stop API (go detached/offline)
    await api?.stop();
    api = null;

    await page.getByTestId("split-cluster-btn").click();
    // Immediately detached into its own standalone row & c2 is no longer a 2-source group
    await expect(page.getByTestId(`cluster-group-${c2Id}`)).toHaveCount(0);
    await expect(page.getByTestId(`item-row-${c2Rep}`)).toBeVisible();
    await expect(page.getByTestId(`item-row-${c2Child}`)).toBeVisible();

    // Offline reload preserves detached split state from Dexie outbox overlay (B1)
    await page.reload();
    await expect(page.getByTestId(`cluster-group-${c2Id}`)).toHaveCount(0);
    await expect(page.getByTestId(`item-row-${c2Child}`)).toBeVisible();

    // Restart API & trigger sync -> server persists split + cluster_exclusions + drops c2 to item_count=1
    api = await startApiServer({
      port: API_PORT,
      allowedHosts: `localhost:${API_PORT},127.0.0.1:${API_PORT}`,
      corsAllowOrigins: RUNNER_ORIGIN,
    });
    await page.keyboard.press("r");

    await expect
      .poll(() => {
        const snap = queryDbState();
        return {
          exclusions: snap.cluster_exclusion_count ?? 0,
          c2Count: snap.clusters?.[c2Id]?.item_count ?? -1,
          childCluster: snap.items[c2Child]?.cluster_id,
        };
      })
      .toMatchObject({
        exclusions: 1,
        c2Count: 1,
      });

    const finalSnap = queryDbState();
    expect(finalSnap.items[c2Child]?.cluster_id).not.toBe(c2Id);
  });
});
