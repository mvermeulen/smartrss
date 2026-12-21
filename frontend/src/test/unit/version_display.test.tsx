import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SmartRSSApiClient } from "../../api/client";
import { SystemHealthView } from "../../components/health/SystemHealthView";
import {
  applyHealthVersionResult,
  DEFAULT_SYNC_META,
  getServerVersionMeta,
  setAuthMeta,
  setServerVersionMeta,
  setSyncMeta,
} from "../../db/clientMeta";
import { SmartRSSDB, type ServerVersionMeta } from "../../db/schema";
import { SyncEngine } from "../../sync/engine";
import {
  fetchServerHealthVersion,
  MAX_HEALTH_BODY_BYTES,
  probeServerReachability,
  readHealthVersion,
  type HealthVersionResult,
} from "../../sync/probe";
import {
  compareClientServerVersion,
  formatVersionObservedAt,
  getClientBuildHash,
  getClientVersion,
  isVersionObservationStale,
  parseMajorMinor,
  sanitizeServerVersion,
  STALE_VERSION_AGE_MS,
} from "../../sync/version";
import type { SystemHealthResponse } from "../../types/api";

const EPOCH_1 = "11111111-1111-4111-8111-111111111111";
const API_ORIGIN = "http://localhost:8080";

function jsonResp(body: unknown, status = 200, headers?: Record<string, string>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function makeApiMock(healthFn: ReturnType<typeof vi.fn>): SmartRSSApiClient {
  return {
    getSystemHealth: healthFn,
    getSystemMetrics: vi.fn().mockResolvedValue({
      window: "24h",
      since: "2026-12-20T12:00:00.000Z",
      stages: [],
      per_feed: [],
    }),
    getFeedsHealth: vi.fn().mockResolvedValue([]),
    listDeadLetterJobs: vi.fn().mockResolvedValue({ total: 0, jobs: [], limit: 25, offset: 0 }),
  } as unknown as SmartRSSApiClient;
}

function makeHealthResponse(running = false): SystemHealthResponse {
  return {
    db: "ok",
    current_seq: 42,
    instance_epoch: EPOCH_1,
    queue_counts: {},
    dead_letter_count: 0,
    recent_runs: running
      ? [
          {
            id: "22222222-2222-4222-8222-222222222222",
            trigger: "scheduler_window",
            stages: ["poll_feed"],
            status: "running",
            started_at: new Date(Date.now() - 10_000).toISOString(),
            finished_at: null,
            duration_ms: null,
            feeds_polled: 1,
            feeds_not_modified: 0,
            items_polled: 1,
            items_extracted: 0,
            items_clustered: 0,
            items_researched: 0,
            items_enriched: 0,
            jobs_failed: 0,
            total_llm_ms: 0,
            notes: null,
          },
        ]
      : [],
  };
}

describe("VD-T01: Pure version & mismatch helpers", () => {
  it("exposes build-time client version and build hash", () => {
    expect(getClientVersion()).toMatch(/^\d+\.\d+\.\d+/);
    expect(getClientBuildHash()).toBe("test-build");
  });

  it("sanitizes server versions strictly (length, printable ASCII, type)", () => {
    expect(sanitizeServerVersion("1.0.4")).toBe("1.0.4");
    expect(sanitizeServerVersion("  v1.2.3-rc.1+build.7  ")).toBe("v1.2.3-rc.1+build.7");
    expect(sanitizeServerVersion(null)).toBeNull();
    expect(sanitizeServerVersion(undefined)).toBeNull();
    expect(sanitizeServerVersion(123)).toBeNull();
    expect(sanitizeServerVersion("")).toBeNull();
    expect(sanitizeServerVersion("   ")).toBeNull();
    expect(sanitizeServerVersion("1.0.4\n<script>")).toBeNull();
    expect(sanitizeServerVersion("1.0.4 with spaces")).toBeNull();
    expect(sanitizeServerVersion("1.0.\u0000")).toBeNull();
    expect(sanitizeServerVersion("a".repeat(65))).toBeNull();
    expect(sanitizeServerVersion("a".repeat(64))).toBe("a".repeat(64));
  });

  it("parses MAJOR.MINOR and rejects malformed or unsafe integers", () => {
    expect(parseMajorMinor("1.0.4")).toEqual({ major: 1, minor: 0 });
    expect(parseMajorMinor("v2.3.1-beta.1+sha")).toEqual({ major: 2, minor: 3 });
    expect(parseMajorMinor("1.2")).toEqual({ major: 1, minor: 2 });
    expect(parseMajorMinor(null)).toBeNull();
    expect(parseMajorMinor(undefined)).toBeNull();
    expect(parseMajorMinor("")).toBeNull();
    expect(parseMajorMinor("dev")).toBeNull();
    expect(parseMajorMinor("999999999999999999999.0.0")).toBeNull();
  });

  it("compares client/server versions on MAJOR.MINOR only", () => {
    expect(compareClientServerVersion("1.0.4", "1.0.4")).toEqual({ kind: "match" });
    expect(compareClientServerVersion("1.0.4", "1.0.5")).toEqual({ kind: "match" });
    expect(compareClientServerVersion("1.0.4", "1.0.0-rc1")).toEqual({ kind: "match" });

    const minorDiff = compareClientServerVersion("1.0.4", "1.1.0");
    expect(minorDiff.kind).toBe("minor_mismatch");
    if (minorDiff.kind === "minor_mismatch") {
      expect(minorDiff.clientMajorMinor).toBe("1.0");
      expect(minorDiff.serverMajorMinor).toBe("1.1");
      expect(minorDiff.tooltip).toContain("v1.0.4");
      expect(minorDiff.tooltip).toContain("v1.1.0");
      expect(minorDiff.tooltip).toContain("1.0 vs 1.1");
    }

    const majorDiff = compareClientServerVersion("1.0.4", "2.0.0");
    expect(majorDiff.kind).toBe("minor_mismatch");

    expect(compareClientServerVersion("1.0.4", null)).toEqual({ kind: "unknown" });
    expect(compareClientServerVersion("1.0.4", "dev")).toEqual({ kind: "unknown" });
    expect(compareClientServerVersion("unknown", "1.0.4")).toEqual({ kind: "unknown" });
  });

  it("formats relative version observation timestamps and flags future-skewed timestamps as stale (VI-01)", () => {
    const now = Date.parse("2026-12-21T12:00:00.000Z");
    expect(formatVersionObservedAt("not-a-date", now)).toBe("—");
    expect(formatVersionObservedAt("2026-12-21T12:00:02.000Z", now)).toBe("just now");
    expect(formatVersionObservedAt("2026-12-21T12:05:00.000Z", now)).toBe("—");
    expect(formatVersionObservedAt("2026-12-21T11:59:30.000Z", now)).toBe("just now");
    expect(formatVersionObservedAt("2026-12-21T11:55:00.000Z", now)).toBe("5m ago");
    expect(formatVersionObservedAt("2026-12-21T10:00:00.000Z", now)).toBe("2h ago");
    expect(formatVersionObservedAt("2026-12-18T12:00:00.000Z", now)).toBe("3d ago");

    expect(isVersionObservationStale("not-a-date", now)).toBe(true);
    expect(isVersionObservationStale("2026-12-21T12:00:02.000Z", now)).toBe(false);
    expect(isVersionObservationStale("2026-12-21T12:05:00.000Z", now)).toBe(true);
    expect(isVersionObservationStale("2026-12-21T11:56:00.000Z", now)).toBe(false);
    expect(isVersionObservationStale("2026-12-21T11:55:00.000Z", now)).toBe(true);
  });
});

describe("VD-T02: Bounded streaming probe & health version reader", () => {
  it("parses version on 200 OK and 503 degraded responses", async () => {
    const fetch200: typeof fetch = async (input) => {
      if (String(input).endsWith("/api/v1/health")) {
        return jsonResp({ status: "ok", db: "ok", version: "1.0.4" }, 200);
      }
      return jsonResp({ detail: "Missing bearer" }, 401);
    };
    expect(await probeServerReachability(API_ORIGIN, fetch200)).toEqual({
      status: "reachable",
      healthOk: true,
      healthVersion: { kind: "version", value: "1.0.4" },
    });
    expect(await fetchServerHealthVersion(API_ORIGIN, fetch200)).toEqual({
      reachable: true,
      healthOk: true,
      healthVersion: { kind: "version", value: "1.0.4" },
    });

    const fetch503: typeof fetch = async (input) => {
      if (String(input).endsWith("/api/v1/health")) {
        return jsonResp({ status: "degraded", db: "error", version: "1.0.5" }, 503);
      }
      return jsonResp({ detail: "Missing bearer" }, 401);
    };
    expect(await probeServerReachability(API_ORIGIN, fetch503)).toEqual({
      status: "reachable",
      healthOk: false,
      healthVersion: { kind: "version", value: "1.0.5" },
    });
    expect(await fetchServerHealthVersion(API_ORIGIN, fetch503)).toEqual({
      reachable: true,
      healthOk: false,
      healthVersion: { kind: "version", value: "1.0.5" },
    });
  });

  it("classifies missing/invalid version or non-object JSON as no_version", async () => {
    expect(await readHealthVersion(jsonResp({ status: "ok" }, 200))).toEqual({
      kind: "no_version",
    });
    expect(await readHealthVersion(jsonResp({ status: "ok", version: "bad value" }, 200))).toEqual({
      kind: "no_version",
    });
    expect(await readHealthVersion(jsonResp(["not", "an", "object"], 200))).toEqual({
      kind: "no_version",
    });
    expect(await readHealthVersion(jsonResp(null, 200))).toEqual({
      kind: "no_version",
    });
  });

  it("classifies non-200/503, garbled JSON, null body, oversized Content-Length, oversized stream, and stalled body as unreadable and cancels streams", async () => {
    // 404 / 502 HTML cancels stream without reading
    let cancelled404 = false;
    const htmlStream = new ReadableStream<Uint8Array>({
      pull(controller) {
        controller.enqueue(new TextEncoder().encode("<html>Bad Gateway</html>"));
      },
      cancel() {
        cancelled404 = true;
      },
    });
    expect(await readHealthVersion(new Response(htmlStream, { status: 502 }))).toEqual({
      kind: "unreadable",
    });
    expect(cancelled404).toBe(true);

    // Garbled non-JSON
    expect(
      await readHealthVersion(
        new Response("{not-json", { status: 200, headers: { "Content-Type": "application/json" } }),
      ),
    ).toEqual({ kind: "unreadable" });

    // body === null (VR-06: no .text() fallback)
    const nullBodyRes = new Response(null, { status: 200 });
    expect(await readHealthVersion(nullBodyRes)).toEqual({ kind: "unreadable" });

    // Oversized Content-Length header
    let cancelledHeader = false;
    const headerStream = new ReadableStream<Uint8Array>({
      pull(controller) {
        controller.enqueue(new TextEncoder().encode('{"version":"1.0.4"}'));
      },
      cancel() {
        cancelledHeader = true;
      },
    });
    expect(
      await readHealthVersion(
        new Response(headerStream, {
          status: 200,
          headers: { "Content-Length": String(MAX_HEALTH_BODY_BYTES + 1) },
        }),
      ),
    ).toEqual({ kind: "unreadable" });
    expect(cancelledHeader).toBe(true);

    // Oversized streaming chunks without Content-Length
    let cancelledStream = false;
    let chunkIndex = 0;
    const bigStream = new ReadableStream<Uint8Array>({
      pull(controller) {
        chunkIndex += 1;
        controller.enqueue(new Uint8Array(4_096).fill(65));
        if (chunkIndex > 5) controller.close();
      },
      cancel() {
        cancelledStream = true;
      },
    });
    expect(await readHealthVersion(new Response(bigStream, { status: 200 }))).toEqual({
      kind: "unreadable",
    });
    expect(cancelledStream).toBe(true);
    expect(chunkIndex).toBe(3); // 3 * 4096 = 12288 > 8192 -> cancelled immediately

    // Stream error during read
    const errorStream = new ReadableStream<Uint8Array>({
      pull() {
        throw new Error("socket reset");
      },
    });
    expect(await readHealthVersion(new Response(errorStream, { status: 200 }))).toEqual({
      kind: "unreadable",
    });

    // Stalled body exceeding timeoutMs under fetchServerHealthVersion
    const stalledFetch: typeof fetch = async (_url, init) => {
      const stalledStream = new ReadableStream<Uint8Array>({
        start(controller) {
          init?.signal?.addEventListener("abort", () => {
            controller.error(new DOMException("Aborted", "AbortError"));
          });
        },
      });
      return new Response(stalledStream, { status: 200 });
    };
    const stalledRes = await fetchServerHealthVersion(API_ORIGIN, stalledFetch, 30);
    expect(stalledRes).toEqual({
      reachable: true,
      healthOk: true,
      healthVersion: { kind: "unreadable" },
    });

    // Transport error under fetchServerHealthVersion
    const errFetch: typeof fetch = async () => {
      throw new TypeError("Failed to fetch");
    };
    expect(await fetchServerHealthVersion(API_ORIGIN, errFetch, 30)).toEqual({
      reachable: false,
      healthOk: false,
      healthVersion: { kind: "unreadable" },
    });
  });

  it("preserves CORS, ALLOWED_HOSTS, and offline detection in probeServerReachability", async () => {
    const corsFetch: typeof fetch = async (_u, init) => {
      if (init?.mode === "no-cors") return new Response("", { status: 200 });
      throw new TypeError("CORS blocked");
    };
    expect((await probeServerReachability(API_ORIGIN, corsFetch)).status).toBe("misconfigured");

    const hostFetch: typeof fetch = async (input) => {
      if (String(input).endsWith("/api/v1/health")) {
        return jsonResp({ status: "ok", version: "1.0.4" }, 200);
      }
      throw new TypeError("Host blocked");
    };
    expect((await probeServerReachability(API_ORIGIN, hostFetch)).status).toBe("misconfigured");

    const offlineFetch: typeof fetch = async () => {
      throw new TypeError("Offline");
    };
    expect(await probeServerReachability(API_ORIGIN, offlineFetch)).toEqual({ status: "detached" });

    // Step 1 AbortError timeout -> detached
    const abortStep1Fetch: typeof fetch = async () => {
      throw new DOMException("Aborted", "AbortError");
    };
    expect(await probeServerReachability(API_ORIGIN, abortStep1Fetch)).toEqual({
      status: "detached",
    });

    // Step 2 HTTP 400 -> misconfigured (allowed_hosts)
    const host400Fetch: typeof fetch = async (input) => {
      if (String(input).endsWith("/api/v1/health")) {
        return jsonResp({ status: "ok", version: "1.0.4" }, 200);
      }
      return jsonResp({ detail: "Invalid host" }, 400);
    };
    const host400Res = await probeServerReachability(API_ORIGIN, host400Fetch);
    expect(host400Res.status).toBe("misconfigured");
    if (host400Res.status === "misconfigured") expect(host400Res.cause).toBe("allowed_hosts");

    // Step 2 unexpected 500 -> still reachable with healthVersion
    const devices500Fetch: typeof fetch = async (input) => {
      if (String(input).endsWith("/api/v1/health")) {
        return jsonResp({ status: "ok", version: "1.0.4" }, 200);
      }
      return jsonResp({ detail: "Server error" }, 500);
    };
    expect(await probeServerReachability(API_ORIGIN, devices500Fetch)).toEqual({
      status: "reachable",
      healthOk: true,
      healthVersion: { kind: "version", value: "1.0.4" },
    });

    // Step 2 AbortError timeout -> detached
    const abortStep2Fetch: typeof fetch = async (input) => {
      if (String(input).endsWith("/api/v1/health")) {
        return jsonResp({ status: "ok", version: "1.0.4" }, 200);
      }
      throw new DOMException("Aborted", "AbortError");
    };
    expect(await probeServerReachability(API_ORIGIN, abortStep2Fetch)).toEqual({
      status: "detached",
    });
  });
});

describe("VD-T03 & N-1: client_meta['server_version'] persistence & SyncEngine integration", () => {
  let db: SmartRSSDB;

  beforeEach(() => {
    db = new SmartRSSDB(`smartrss-vd-t03-${Math.random().toString(36).slice(2)}`);
  });

  afterEach(async () => {
    await db.delete();
  });

  it("handles legacy shapes defensively in getServerVersionMeta and enforces atomic N-1 ordering in applyHealthVersionResult", async () => {
    // Missing row -> null
    expect(await getServerVersionMeta(db)).toBeNull();

    // Malformed row -> null
    await db.client_meta.put({
      key: "server_version",
      value: { version: 123 } as unknown as ServerVersionMeta,
    });
    expect(await getServerVersionMeta(db)).toBeNull();

    // Legacy row missing last_attempt_ok / last_attempt_at -> defaults safely
    await db.client_meta.put({
      key: "server_version",
      value: {
        version: "1.0.3",
        observed_at: "2026-12-21T10:00:00.000Z",
        api_origin: API_ORIGIN,
      } as unknown as ServerVersionMeta,
    });
    expect(await getServerVersionMeta(db)).toEqual({
      version: "1.0.3",
      observed_at: "2026-12-21T10:00:00.000Z",
      api_origin: API_ORIGIN,
      last_attempt_ok: true,
      last_attempt_at: "2026-12-21T10:00:00.000Z",
    });

    // N-1: Interleave two concurrent writers where the earlier-started request resolves AFTER the newer one
    const tOlderStart = Date.parse("2026-12-21T12:00:00.000Z");
    const tNewerStart = Date.parse("2026-12-21T12:00:01.000Z");
    const tNewerFinish = Date.parse("2026-12-21T12:00:01.100Z");
    const tOlderFinish = Date.parse("2026-12-21T12:00:02.000Z");

    let releaseOlder!: () => void;
    const olderDeferred = new Promise<void>((resolve) => {
      releaseOlder = resolve;
    });

    const olderWriter = (async () => {
      await olderDeferred;
      await applyHealthVersionResult(
        db,
        API_ORIGIN,
        { kind: "unreadable" },
        tOlderFinish,
        tOlderStart,
      );
    })();

    const newerWriter = applyHealthVersionResult(
      db,
      API_ORIGIN,
      { kind: "version", value: "1.1.0" },
      tNewerFinish,
      tNewerStart,
    );

    await newerWriter;
    releaseOlder();
    await olderWriter;

    // The stale older unreadable attempt MUST NOT overwrite the newer 1.1.0 success
    expect(await getServerVersionMeta(db)).toEqual({
      version: "1.1.0",
      observed_at: new Date(tNewerFinish).toISOString(),
      api_origin: API_ORIGIN,
      last_attempt_ok: true,
      last_attempt_at: new Date(tNewerStart).toISOString(),
    });

    // An older version attempt also cannot overwrite a newer version
    await applyHealthVersionResult(
      db,
      API_ORIGIN,
      { kind: "version", value: "1.0.4" },
      tOlderFinish,
      tOlderStart,
    );
    expect((await getServerVersionMeta(db))?.version).toBe("1.1.0");

    // Switching to a different origin is allowed regardless of timestamp
    await applyHealthVersionResult(
      db,
      "http://other-server:8080",
      { kind: "version", value: "1.0.5" },
      tOlderFinish,
      tOlderStart,
    );
    expect(await getServerVersionMeta(db)).toEqual({
      version: "1.0.5",
      observed_at: new Date(tOlderFinish).toISOString(),
      api_origin: "http://other-server:8080",
      last_attempt_ok: true,
      last_attempt_at: new Date(tOlderStart).toISOString(),
    });

    // Unreadable for a mismatched origin is a no-op
    await applyHealthVersionResult(
      db,
      API_ORIGIN,
      { kind: "unreadable" },
      tOlderFinish + 5_000,
      tOlderFinish + 5_000,
    );
    expect((await getServerVersionMeta(db))?.last_attempt_ok).toBe(true);
  });

  it("test_vi01_future_last_attempt_at_never_suppresses_corrected_clock_updates", async () => {
    const realNow = Date.parse("2026-12-21T12:00:00.000Z");
    const skewedAhead = realNow + 7 * 60 * 60_000;

    // 1. A check while the clock is 7 h ahead stores 1.0.4
    await applyHealthVersionResult(
      db,
      API_ORIGIN,
      { kind: "version", value: "1.0.4" },
      skewedAhead,
      skewedAhead,
    );
    expect((await getServerVersionMeta(db))?.version).toBe("1.0.4");

    // 2. Clock is corrected and server is upgraded to 1.1.0; subsequent checks MUST NOT be suppressed
    for (const offsetMs of [60_000, 30 * 60_000, 2 * 60 * 60_000, 6 * 60 * 60_000]) {
      const t = realNow + offsetMs;
      await applyHealthVersionResult(db, API_ORIGIN, { kind: "version", value: "1.1.0" }, t, t);
      const meta = await getServerVersionMeta(db);
      expect(meta?.version).toBe("1.1.0");
      expect(meta?.last_attempt_ok).toBe(true);
      expect(meta?.observed_at).toBe(new Date(t).toISOString());
    }

    // 3. Also verify unreadable heals a future-skewed last_attempt_at
    await applyHealthVersionResult(
      db,
      API_ORIGIN,
      { kind: "version", value: "1.1.0" },
      skewedAhead,
      skewedAhead,
    );
    const corrected = realNow + 120_000;
    await applyHealthVersionResult(db, API_ORIGIN, { kind: "unreadable" }, corrected, corrected);
    const healed = await getServerVersionMeta(db);
    expect(healed?.version).toBe("1.1.0");
    expect(healed?.last_attempt_ok).toBe(false);
    expect(healed?.last_attempt_at).toBe(new Date(corrected).toISOString());
  });

  it("test_vi03_concurrent_apply_health_version_result_transaction_is_atomic", async () => {
    const t0 = Date.parse("2026-12-21T12:00:00.000Z");
    const t1 = t0 + 1_000;
    const t2 = t0 + 2_000;

    await applyHealthVersionResult(db, API_ORIGIN, { kind: "version", value: "1.0.4" }, t0, t0);

    // Pause the FIRST reader inside its IDB sequence using real IDB reads on client_meta:
    // - Inside db.transaction("rw", db.client_meta), Dexie holds an exclusive lock on client_meta
    //   so writer 2 cannot read or write until writer 1 commits -> writer 2 (1.1.0) wins.
    // - Without db.transaction, writer 1's initial get() finishes immediately, writer 2 commits
    //   1.1.0 while writer 1 awaits the extra IDB reads, and writer 1 then clobbers 1.1.0 back
    //   to stale 1.0.4 with last_attempt_ok: false!
    const origGet = db.client_meta.get.bind(db.client_meta);
    let interceptedFirst = false;
    const getSpy = vi.spyOn(db.client_meta, "get").mockImplementation(((key: string) => {
      if (!interceptedFirst && key === "server_version") {
        interceptedFirst = true;
        return origGet(key).then(async (row) => {
          await origGet("sync");
          await origGet("sync");
          await origGet("sync");
          return row;
        });
      }
      return origGet(key);
    }) as typeof db.client_meta.get);

    try {
      const pUnreadable = applyHealthVersionResult(db, API_ORIGIN, { kind: "unreadable" }, t1, t1);
      const pNewVersion = applyHealthVersionResult(
        db,
        API_ORIGIN,
        { kind: "version", value: "1.1.0" },
        t2,
        t2,
      );
      await Promise.all([pUnreadable, pNewVersion]);
    } finally {
      getSpy.mockRestore();
    }

    const finalMeta = await getServerVersionMeta(db);
    expect(finalMeta).toEqual({
      version: "1.1.0",
      observed_at: new Date(t2).toISOString(),
      api_origin: API_ORIGIN,
      last_attempt_ok: true,
      last_attempt_at: new Date(t2).toISOString(),
    });
  });

  it("VD-T03 (a) & (a2): fresh pairing fetches health-only once (zero /devices), skips steady-state online polls, and stalled /health never blocks sync", async () => {
    let fakeNow = Date.parse("2026-12-21T12:00:00.000Z");
    const calls: string[] = [];

    const mockFetch: typeof fetch = async (input) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith("/client-config.json")) {
        return jsonResp({ mode: "localhost", api_origin: API_ORIGIN });
      }
      if (url.endsWith("/api/v1/health")) {
        return jsonResp({ status: "ok", db: "ok", version: "1.0.4" });
      }
      if (url.includes("/api/v1/sync/bootstrap")) {
        return jsonResp({
          instance_epoch: EPOCH_1,
          watermark: 10,
          server_now: new Date(fakeNow).toISOString(),
          categories: [],
          feeds: [],
          clusters: [],
          items: [],
          app_settings: null,
          interest_profile: null,
          next_cursor: null,
          has_more: false,
        });
      }
      if (url.includes("/api/v1/sync/pull")) {
        return jsonResp({
          instance_epoch: EPOCH_1,
          server_now: new Date(fakeNow).toISOString(),
          cursor: 10,
          has_more: false,
          changes: [],
        });
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    const engine = new SyncEngine({
      db,
      fetchImpl: mockFetch,
      forceIdbLockFallback: true,
      now: () => fakeNow,
    });
    await engine.initializeRuntimeAndAuth();
    expect(engine.getSnapshot().connectionState).toBe("unpaired");

    await engine.completePairing(
      {
        device_id: "dev-1",
        device_name: "Laptop",
        platform: "ubuntu",
        bearer_token: "tok-1",
      },
      false,
    );

    expect(engine.getSnapshot().connectionState).toBe("online");
    expect(calls.filter((u) => u.endsWith("/api/v1/health")).length).toBe(1);
    expect(calls.filter((u) => u.endsWith("/api/v1/devices")).length).toBe(0);
    expect((await getServerVersionMeta(db))?.version).toBe("1.0.4");
    expect((await getServerVersionMeta(db))?.last_attempt_ok).toBe(true);

    // Steady-state online poll MUST NOT re-fetch /health
    fakeNow += 60_000;
    await engine.triggerSync();
    expect(calls.filter((u) => u.endsWith("/api/v1/health")).length).toBe(1);
    expect(calls.filter((u) => u.endsWith("/api/v1/devices")).length).toBe(0);

    // (a2) Fresh engine where /health fails on cycle 1 MUST still run bootstrap + pull
    const db2 = new SmartRSSDB(`smartrss-vd-t03-a2-${Math.random().toString(36).slice(2)}`);
    try {
      let pullCalled = false;
      const failHealthFetch: typeof fetch = async (input) => {
        const url = String(input);
        if (url.endsWith("/client-config.json")) {
          return jsonResp({ mode: "localhost", api_origin: API_ORIGIN });
        }
        if (url.endsWith("/api/v1/health")) {
          throw new TypeError("health endpoint stalled");
        }
        if (url.includes("/api/v1/sync/bootstrap")) {
          return jsonResp({
            instance_epoch: EPOCH_1,
            watermark: 5,
            server_now: new Date(fakeNow).toISOString(),
            categories: [],
            feeds: [],
            clusters: [],
            items: [],
            app_settings: null,
            interest_profile: null,
            next_cursor: null,
            has_more: false,
          });
        }
        if (url.includes("/api/v1/sync/pull")) {
          pullCalled = true;
          return jsonResp({
            instance_epoch: EPOCH_1,
            server_now: new Date(fakeNow).toISOString(),
            cursor: 5,
            has_more: false,
            changes: [],
          });
        }
        throw new Error(`Unexpected URL: ${url}`);
      };

      const engine2 = new SyncEngine({
        db: db2,
        fetchImpl: failHealthFetch,
        forceIdbLockFallback: true,
        now: () => fakeNow,
      });
      await engine2.initializeRuntimeAndAuth();
      await engine2.completePairing(
        {
          device_id: "dev-2",
          device_name: "Laptop",
          platform: "ubuntu",
          bearer_token: "tok-2",
        },
        false,
      );
      expect(pullCalled).toBe(true);
      expect(engine2.getSnapshot().connectionState).toBe("online");
      expect(await getServerVersionMeta(db2)).toBeNull();
    } finally {
      await db2.delete();
    }
  });

  it("VD-T03 (b) & (c): detached/unreadable preserves cached version with last_attempt_ok=false; no_version clears it", async () => {
    let fakeNow = Date.parse("2026-12-21T12:00:00.000Z");
    await setAuthMeta(db, {
      device_id: "dev-1",
      device_name: "Laptop",
      platform: "ubuntu",
      bearer_token: "tok-1",
      api_origin: API_ORIGIN,
      paired_at: new Date(fakeNow).toISOString(),
    });
    await setSyncMeta(db, {
      ...DEFAULT_SYNC_META,
      instance_epoch: EPOCH_1,
      sync_cursor: 10,
    });
    const observedAt = new Date(fakeNow).toISOString();
    await setServerVersionMeta(db, {
      version: "1.0.4",
      observed_at: observedAt,
      api_origin: API_ORIGIN,
      last_attempt_ok: true,
      last_attempt_at: observedAt,
    });

    let mode: "offline" | "oversized" | "no_version" | "pull_net_err_reachable" = "offline";
    const mockFetch: typeof fetch = async (input) => {
      const url = String(input);
      if (url.endsWith("/client-config.json")) {
        return jsonResp({ mode: "localhost", api_origin: API_ORIGIN });
      }
      if (mode === "offline") {
        throw new TypeError("Network offline");
      }
      if (mode === "oversized") {
        if (url.endsWith("/api/v1/health")) {
          return new Response("x".repeat(MAX_HEALTH_BODY_BYTES + 100), { status: 200 });
        }
        if (url.endsWith("/api/v1/devices")) {
          return jsonResp({ detail: "Missing bearer" }, 401);
        }
        if (url.includes("/api/v1/sync/pull")) {
          return jsonResp({
            instance_epoch: EPOCH_1,
            server_now: new Date(fakeNow).toISOString(),
            cursor: 10,
            has_more: false,
            changes: [],
          });
        }
      }
      if (mode === "pull_net_err_reachable") {
        if (url.includes("/api/v1/sync/pull")) {
          throw new TypeError("Transient pull disconnect");
        }
        if (url.endsWith("/api/v1/health")) {
          return jsonResp({ status: "ok", version: "1.0.5" }, 200);
        }
        if (url.endsWith("/api/v1/devices")) {
          return jsonResp({ detail: "Missing bearer" }, 401);
        }
      }
      if (mode === "no_version") {
        if (url.endsWith("/api/v1/health")) {
          return jsonResp({ status: "ok", db: "ok" }, 200);
        }
        if (url.endsWith("/api/v1/devices")) {
          return jsonResp({ detail: "Missing bearer" }, 401);
        }
        if (url.includes("/api/v1/sync/pull")) {
          return jsonResp({
            instance_epoch: EPOCH_1,
            server_now: new Date(fakeNow).toISOString(),
            cursor: 10,
            has_more: false,
            changes: [],
          });
        }
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    const engine = new SyncEngine({
      db,
      fetchImpl: mockFetch,
      forceIdbLockFallback: true,
      now: () => fakeNow,
    });

    // Detached preserves 1.0.4 & observedAt, flips last_attempt_ok -> false
    fakeNow += 10_000;
    await engine.initializeRuntimeAndAuth();
    expect(engine.getSnapshot().connectionState).toBe("detached");
    let meta = await getServerVersionMeta(db);
    expect(meta?.version).toBe("1.0.4");
    expect(meta?.observed_at).toBe(observedAt);
    expect(meta?.last_attempt_ok).toBe(false);

    // Oversized body during recovery probe also preserves 1.0.4 & last_attempt_ok=false
    mode = "oversized";
    fakeNow += 10_000;
    await engine.triggerSync();
    expect(engine.getSnapshot().connectionState).toBe("online");
    meta = await getServerVersionMeta(db);
    expect(meta?.version).toBe("1.0.4");
    expect(meta?.observed_at).toBe(observedAt);
    expect(meta?.last_attempt_ok).toBe(false);

    // Pull network error triggers classifyNetworkFailure -> reachable probe updates version to 1.0.5
    mode = "pull_net_err_reachable";
    fakeNow += 10_000;
    await engine.triggerSync();
    expect(engine.getSnapshot().connectionState).toBe("detached");
    meta = await getServerVersionMeta(db);
    expect(meta?.version).toBe("1.0.5");
    expect(meta?.last_attempt_ok).toBe(true);

    // (c) Valid JSON without version clears server_version
    mode = "no_version";
    fakeNow += 10_000;
    await engine.triggerSync();
    expect(engine.getSnapshot().connectionState).toBe("online");
    expect(await getServerVersionMeta(db)).toBeNull();
  });

  it("VD-T03 (d): breaking 422 push enters sync_error and refreshes server_version immediately and on retry cycle without /devices", async () => {
    let fakeNow = Date.parse("2026-12-21T12:00:00.000Z");
    await setAuthMeta(db, {
      device_id: "dev-1",
      device_name: "Laptop",
      platform: "ubuntu",
      bearer_token: "tok-1",
      api_origin: API_ORIGIN,
      paired_at: new Date(fakeNow).toISOString(),
    });
    await setSyncMeta(db, {
      ...DEFAULT_SYNC_META,
      instance_epoch: EPOCH_1,
      sync_cursor: 10,
    });
    await db.outbox.add({
      client_mutation_id: "33333333-3333-4333-8333-333333333333",
      created_at: new Date(fakeNow).toISOString(),
      payload: {
        type: "item_set_state",
        client_mutation_id: "33333333-3333-4333-8333-333333333333",
        client_timestamp: new Date(fakeNow).toISOString(),
        item_id: "44444444-4444-4444-8444-444444444444",
        state: "read",
      },
      entity_key: "item:44444444-4444-4444-8444-444444444444",
      target_absent: false,
      captured_item_ids: null,
      display_label: "Mark read",
      attempts: 0,
      last_error: null,
    });

    let serverVersion = "1.0.4";
    let pushShouldFail = false;
    let devicesCalls = 0;
    let healthCalls = 0;

    const mockFetch: typeof fetch = async (input) => {
      const url = String(input);
      if (url.endsWith("/client-config.json")) {
        return jsonResp({ mode: "localhost", api_origin: API_ORIGIN });
      }
      if (url.endsWith("/api/v1/health")) {
        healthCalls += 1;
        return jsonResp({ status: "ok", db: "ok", version: serverVersion });
      }
      if (url.endsWith("/api/v1/devices")) {
        devicesCalls += 1;
        return jsonResp({ detail: "Missing bearer" }, 401);
      }
      if (url.includes("/api/v1/sync/push")) {
        if (pushShouldFail) {
          return jsonResp({ detail: "Incompatible payload schema" }, 422);
        }
        return jsonResp({
          instance_epoch: EPOCH_1,
          server_now: new Date(fakeNow).toISOString(),
          results: [
            {
              client_mutation_id: "33333333-3333-4333-8333-333333333333",
              status: "applied",
            },
            {
              client_mutation_id: "55555555-5555-4555-8555-555555555555",
              status: "applied",
            },
          ],
        });
      }
      if (url.includes("/api/v1/sync/pull")) {
        return jsonResp({
          instance_epoch: EPOCH_1,
          server_now: new Date(fakeNow).toISOString(),
          cursor: 10,
          has_more: false,
          changes: [],
        });
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    const engine = new SyncEngine({
      db,
      fetchImpl: mockFetch,
      forceIdbLockFallback: true,
      now: () => fakeNow,
    });

    // Initial sync brings engine online at v1.0.4
    await engine.initializeRuntimeAndAuth();
    expect(engine.getSnapshot().connectionState).toBe("online");
    expect((await getServerVersionMeta(db))?.version).toBe("1.0.4");

    // Server upgrades to breaking 1.1.0; next push returns 422 -> sync_error (exactly 1 /health)
    serverVersion = "1.1.0";
    pushShouldFail = true;
    devicesCalls = 0;
    healthCalls = 0;
    fakeNow += 30_000;
    await db.outbox.add({
      client_mutation_id: "55555555-5555-4555-8555-555555555555",
      created_at: new Date(fakeNow).toISOString(),
      payload: {
        type: "item_set_state",
        client_mutation_id: "55555555-5555-4555-8555-555555555555",
        client_timestamp: new Date(fakeNow).toISOString(),
        item_id: "44444444-4444-4444-8444-444444444444",
        state: "unread",
      },
      entity_key: "item:44444444-4444-4444-8444-444444444444",
      target_absent: false,
      captured_item_ids: null,
      display_label: "Mark unread",
      attempts: 0,
      last_error: null,
    });

    await engine.triggerSync();
    expect(engine.getSnapshot().connectionState).toBe("sync_error");
    expect((await getServerVersionMeta(db))?.version).toBe("1.1.0");
    expect(healthCalls).toBe(1);
    expect(devicesCalls).toBe(0);

    // VI-02: Subsequent sync_error retry cycle fetches /health EXACTLY ONCE (not twice!)
    serverVersion = "1.2.0";
    healthCalls = 0;
    fakeNow += 60_000;
    await engine.triggerSync();
    expect(engine.getSnapshot().connectionState).toBe("sync_error");
    expect((await getServerVersionMeta(db))?.version).toBe("1.2.0");
    expect(healthCalls).toBe(1);
    expect(devicesCalls).toBe(0);

    // VI-02: Cycle starting in sync_error that SUCCEEDS still observes /health EXACTLY ONCE
    serverVersion = "1.3.0";
    pushShouldFail = false;
    healthCalls = 0;
    fakeNow += 60_000;
    await engine.triggerSync();
    expect(engine.getSnapshot().connectionState).toBe("online");
    expect((await getServerVersionMeta(db))?.version).toBe("1.3.0");
    expect(healthCalls).toBe(1);
    expect(devicesCalls).toBe(0);

    // Subsequent steady-state online cycle performs 0 /health calls
    healthCalls = 0;
    fakeNow += 60_000;
    await engine.triggerSync();
    expect(healthCalls).toBe(0);
  });

  it("test_vi02_bootstrap_sync_error_and_unexpected_cycle_error_observe_health_once", async () => {
    let fakeNow = Date.parse("2026-12-21T12:00:00.000Z");
    await setAuthMeta(db, {
      device_id: "dev-1",
      device_name: "Laptop",
      platform: "ubuntu",
      bearer_token: "tok-1",
      api_origin: API_ORIGIN,
      paired_at: new Date(fakeNow).toISOString(),
    });
    await setSyncMeta(db, {
      ...DEFAULT_SYNC_META,
      instance_epoch: EPOCH_1,
      sync_cursor: 10,
    });

    let serverVersion = "1.0.4";
    let mode: "ok" | "pull_garbled" | "bootstrap_null_watermark" = "ok";
    let healthCalls = 0;

    const mockFetch: typeof fetch = async (input) => {
      const url = String(input);
      if (url.endsWith("/client-config.json")) {
        return jsonResp({ mode: "localhost", api_origin: API_ORIGIN });
      }
      if (url.endsWith("/api/v1/health")) {
        healthCalls += 1;
        return jsonResp({ status: "ok", db: "ok", version: serverVersion });
      }
      if (url.endsWith("/api/v1/devices")) {
        return jsonResp({ detail: "Missing bearer" }, 401);
      }
      if (url.includes("/api/v1/sync/bootstrap")) {
        return jsonResp({
          instance_epoch: EPOCH_1,
          watermark: null,
          server_now: new Date(fakeNow).toISOString(),
          categories: [],
          feeds: [],
          clusters: [],
          items: [],
          app_settings: null,
          interest_profile: null,
          next_cursor: null,
          has_more: false,
        });
      }
      if (url.includes("/api/v1/sync/pull")) {
        if (mode === "pull_garbled") {
          return new Response("{not-valid-json", {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        return jsonResp({
          instance_epoch: EPOCH_1,
          server_now: new Date(fakeNow).toISOString(),
          cursor: 10,
          has_more: false,
          changes: [],
        });
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    const engine = new SyncEngine({
      db,
      fetchImpl: mockFetch,
      forceIdbLockFallback: true,
      now: () => fakeNow,
    });

    await engine.initializeRuntimeAndAuth();
    expect(engine.getSnapshot().connectionState).toBe("online");
    expect((await getServerVersionMeta(db))?.version).toBe("1.0.4");

    // 1. Unexpected error escaping executeSingleCycle into tryRunLockedCycle catch -> sync_error + 1 /health
    serverVersion = "1.1.0";
    healthCalls = 0;
    fakeNow += 30_000;
    const journalSpy = vi.spyOn(db.replay_journal, "where").mockImplementationOnce(() => {
      throw new Error("Simulated IndexedDB quota failure");
    });
    try {
      await engine.triggerSync();
    } finally {
      journalSpy.mockRestore();
    }
    expect(engine.getSnapshot().connectionState).toBe("sync_error");
    expect(healthCalls).toBe(1);
    expect((await getServerVersionMeta(db))?.version).toBe("1.1.0");

    // 1b. Garbled JSON on /sync/pull -> pullRes === "sync_error" -> 1 /health
    serverVersion = "1.1.5";
    mode = "pull_garbled";
    healthCalls = 0;
    fakeNow += 30_000;
    await engine.triggerSync();
    expect(engine.getSnapshot().connectionState).toBe("sync_error");
    expect(healthCalls).toBe(1);
    expect((await getServerVersionMeta(db))?.version).toBe("1.1.5");

    // 2. Bootstrap sync_error (watermark === null) -> sync_error + 1 /health
    serverVersion = "1.2.0";
    mode = "bootstrap_null_watermark";
    healthCalls = 0;
    fakeNow += 30_000;
    await setSyncMeta(db, {
      ...DEFAULT_SYNC_META,
      instance_epoch: null,
      sync_cursor: null,
    });
    await engine.triggerSync();
    expect(engine.getSnapshot().connectionState).toBe("sync_error");
    expect(healthCalls).toBe(1);
    expect((await getServerVersionMeta(db))?.version).toBe("1.2.0");
  });

  it("test_vi02_f1_at_most_once_guard_on_first_cycle_push_pull_and_catch_errors", async () => {
    const fakeNow = Date.parse("2026-12-21T12:00:00.000Z");

    const runFirstCycleCase = async (
      scenario:
        | "first_cycle_push_422"
        | "first_cycle_pull_500"
        | "first_cycle_catch"
        | "detached_probe_then_push_422",
    ) => {
      const caseDb = new SmartRSSDB(
        `smartrss-vi02-f1-${scenario}-${Math.random().toString(36).slice(2)}`,
      );
      try {
        let healthCalls = 0;
        let devicesCalls = 0;
        const mockFetch: typeof fetch = async (input) => {
          const url = String(input);
          if (url.endsWith("/client-config.json")) {
            return jsonResp({ mode: "localhost", api_origin: API_ORIGIN });
          }
          if (url.endsWith("/api/v1/health")) {
            healthCalls += 1;
            return jsonResp({ status: "ok", db: "ok", version: "1.1.0" });
          }
          if (url.endsWith("/api/v1/devices")) {
            devicesCalls += 1;
            return jsonResp({ detail: "Missing bearer" }, 401);
          }
          if (url.includes("/api/v1/sync/bootstrap")) {
            return jsonResp({
              instance_epoch: EPOCH_1,
              watermark: 10,
              server_now: new Date(fakeNow).toISOString(),
              categories: [],
              feeds: [],
              clusters: [],
              items: [],
              app_settings: null,
              interest_profile: null,
              next_cursor: null,
              has_more: false,
            });
          }
          if (url.includes("/api/v1/sync/push")) {
            return jsonResp({ detail: "Schema mismatch" }, 422);
          }
          if (url.includes("/api/v1/sync/pull")) {
            if (scenario === "first_cycle_pull_500") {
              return jsonResp({ detail: "Internal server error" }, 500);
            }
            return jsonResp({
              instance_epoch: EPOCH_1,
              server_now: new Date(fakeNow).toISOString(),
              cursor: 10,
              has_more: false,
              changes: [],
            });
          }
          throw new Error(`Unexpected URL: ${url}`);
        };

        const engine = new SyncEngine({
          db: caseDb,
          fetchImpl: mockFetch,
          forceIdbLockFallback: true,
          now: () => fakeNow,
        });

        if (scenario === "detached_probe_then_push_422") {
          await setAuthMeta(caseDb, {
            device_id: "dev-1",
            device_name: "Laptop",
            platform: "ubuntu",
            bearer_token: "tok-1",
            api_origin: API_ORIGIN,
            paired_at: new Date(fakeNow).toISOString(),
          });
          await setSyncMeta(caseDb, {
            ...DEFAULT_SYNC_META,
            instance_epoch: EPOCH_1,
            sync_cursor: 10,
          });
          await caseDb.outbox.add({
            client_mutation_id: "66666666-6666-4666-8666-666666666666",
            created_at: new Date(fakeNow).toISOString(),
            payload: {
              type: "item_set_state",
              client_mutation_id: "66666666-6666-4666-8666-666666666666",
              client_timestamp: new Date(fakeNow).toISOString(),
              item_id: "44444444-4444-4444-8444-444444444444",
              state: "read",
            },
            entity_key: "item:44444444-4444-4444-8444-444444444444",
            target_absent: false,
            captured_item_ids: null,
            display_label: "Mark read",
            attempts: 0,
            last_error: null,
          });
          // Starts in detached -> probes /health + /devices -> push 422 -> must NOT fetch /health a second time
          await engine.initializeRuntimeAndAuth();
          expect(engine.getSnapshot().connectionState).toBe("sync_error");
          expect(healthCalls).toBe(1);
          expect((await getServerVersionMeta(caseDb))?.version).toBe("1.1.0");
          return;
        }

        await engine.initializeRuntimeAndAuth();
        if (scenario === "first_cycle_push_422") {
          await caseDb.outbox.add({
            client_mutation_id: "77777777-7777-4777-8777-777777777777",
            created_at: new Date(fakeNow).toISOString(),
            payload: {
              type: "item_set_state",
              client_mutation_id: "77777777-7777-4777-8777-777777777777",
              client_timestamp: new Date(fakeNow).toISOString(),
              item_id: "44444444-4444-4444-8444-444444444444",
              state: "read",
            },
            entity_key: "item:44444444-4444-4444-8444-444444444444",
            target_absent: false,
            captured_item_ids: null,
            display_label: "Mark read",
            attempts: 0,
            last_error: null,
          });
        }

        const journalSpy =
          scenario === "first_cycle_catch"
            ? vi.spyOn(caseDb.replay_journal, "where").mockImplementationOnce(() => {
                throw new Error("Simulated first-cycle quota error");
              })
            : null;
        try {
          await engine.completePairing(
            {
              device_id: "dev-1",
              device_name: "Laptop",
              platform: "ubuntu",
              bearer_token: "tok-1",
            },
            false,
          );
        } finally {
          journalSpy?.mockRestore();
        }

        expect(engine.getSnapshot().connectionState).toBe("sync_error");
        expect(healthCalls).toBe(1);
        expect(devicesCalls).toBe(0);
        expect((await getServerVersionMeta(caseDb))?.version).toBe("1.1.0");
      } finally {
        await caseDb.delete();
      }
    };

    await runFirstCycleCase("first_cycle_push_422");
    await runFirstCycleCase("first_cycle_pull_500");
    await runFirstCycleCase("first_cycle_catch");
    await runFirstCycleCase("detached_probe_then_push_422");
  });

  it("VD-T03 (e): confirmOriginChange() and signOutAndClear() clear server_version, and auth_revoked / pull sync_error observe version", async () => {
    let fakeNow = Date.parse("2026-12-21T12:00:00.000Z");
    await setAuthMeta(db, {
      device_id: "dev-1",
      device_name: "Laptop",
      platform: "ubuntu",
      bearer_token: "tok-1",
      api_origin: API_ORIGIN,
      paired_at: new Date(fakeNow).toISOString(),
    });
    await setSyncMeta(db, {
      ...DEFAULT_SYNC_META,
      instance_epoch: EPOCH_1,
      sync_cursor: 10,
    });
    await setServerVersionMeta(db, {
      version: "1.0.4",
      observed_at: new Date(fakeNow).toISOString(),
      api_origin: API_ORIGIN,
      last_attempt_ok: true,
      last_attempt_at: new Date(fakeNow).toISOString(),
    });

    // Pull returns 401 -> auth_revoked -> observes updated server version 1.1.0 immediately
    const authRevokedFetch: typeof fetch = async (input) => {
      const url = String(input);
      if (url.endsWith("/client-config.json")) {
        return jsonResp({ mode: "localhost", api_origin: API_ORIGIN });
      }
      if (url.endsWith("/api/v1/health")) {
        return jsonResp({ status: "ok", version: "1.1.0" });
      }
      if (url.endsWith("/api/v1/devices")) {
        return jsonResp({ detail: "Missing bearer" }, 401);
      }
      if (url.includes("/api/v1/sync/pull")) {
        return jsonResp({ detail: "Revoked" }, 401);
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    const engineRevoked = new SyncEngine({
      db,
      fetchImpl: authRevokedFetch,
      forceIdbLockFallback: true,
      now: () => fakeNow,
    });
    fakeNow += 5_000;
    await engineRevoked.initializeRuntimeAndAuth();
    expect(engineRevoked.getSnapshot().connectionState).toBe("auth_revoked");
    expect((await getServerVersionMeta(db))?.version).toBe("1.1.0");

    // confirmOriginChange() clears server_version before syncing new origin
    const newOrigin = "http://new-server.lan:8080";
    const originChangeFetch: typeof fetch = async (input) => {
      const url = String(input);
      if (url.endsWith("/client-config.json")) {
        return jsonResp({ mode: "localhost", api_origin: newOrigin });
      }
      // Make new origin offline so it doesn't repopulate immediately after clearing
      throw new TypeError("offline");
    };
    const engineOrigin = new SyncEngine({
      db,
      fetchImpl: originChangeFetch,
      forceIdbLockFallback: true,
      now: () => fakeNow,
    });
    await engineOrigin.initializeRuntimeAndAuth();
    expect(engineOrigin.getSnapshot().connectionState).toBe("origin_confirm");
    await engineOrigin.confirmOriginChange();
    expect(await getServerVersionMeta(db)).toBeNull();

    // signOutAndClear() clears server_version
    await setServerVersionMeta(db, {
      version: "1.1.0",
      observed_at: new Date(fakeNow).toISOString(),
      api_origin: newOrigin,
      last_attempt_ok: true,
      last_attempt_at: new Date(fakeNow).toISOString(),
    });
    await engineOrigin.signOutAndClear();
    expect(await getServerVersionMeta(db)).toBeNull();
  });
});

describe("VD-T04 & VD-T05: SystemHealthView version header rendering & refresh triggers", () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "visible",
    });
  });

  const baseProps = {
    syncMeta: DEFAULT_SYNC_META,
    storageStatus: "granted" as const,
    storageEstimate: { usageBytes: 1024, quotaBytes: 1024 * 1024 },
    localCounts: { items: 1, outbox: 0, journal: 0, quarantined: 0 },
  };

  it("VD-T04 (a)-(e) & VD-T05: renders match, patch-diff, minor mismatch badge+tooltip, last_attempt_ok=false, never-seen, and origin mismatch", () => {
    const nowIso = new Date().toISOString();

    // (a) Fresh online match -> no badge, no age qualifier
    const { rerender } = render(
      <SystemHealthView
        {...baseProps}
        isOnline={true}
        apiClient={null}
        clientVersion="1.0.4"
        clientBuildHash="a1b2c3d4e5f6"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={{
          version: "1.0.4",
          observed_at: nowIso,
          api_origin: API_ORIGIN,
          last_attempt_ok: true,
          last_attempt_at: nowIso,
        }}
      />,
    );
    expect(screen.getByTestId("client-version")).toHaveTextContent("Client v1.0.4 (a1b2c3d4e5f6)");
    expect(screen.getByTestId("server-version")).toHaveTextContent("Server v1.0.4");
    expect(screen.getByTestId("server-version").textContent).not.toContain("checked");
    expect(screen.getByTestId("server-version").textContent).not.toContain("last seen");
    expect(screen.queryByTestId("version-mismatch-indicator")).toBeNull();

    // (b) Patch-only difference -> no badge
    rerender(
      <SystemHealthView
        {...baseProps}
        isOnline={true}
        apiClient={null}
        clientVersion="1.0.4"
        clientBuildHash="a1b2c3d4e5f6"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={{
          version: "1.0.5",
          observed_at: nowIso,
          api_origin: API_ORIGIN,
          last_attempt_ok: true,
          last_attempt_at: nowIso,
        }}
      />,
    );
    expect(screen.getByTestId("server-version")).toHaveTextContent("Server v1.0.5");
    expect(screen.queryByTestId("version-mismatch-indicator")).toBeNull();

    // (c) MAJOR.MINOR mismatch -> amber badge + tooltip
    rerender(
      <SystemHealthView
        {...baseProps}
        isOnline={true}
        apiClient={null}
        clientVersion="1.0.4"
        clientBuildHash="a1b2c3d4e5f6"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={{
          version: "1.1.0",
          observed_at: nowIso,
          api_origin: API_ORIGIN,
          last_attempt_ok: true,
          last_attempt_at: nowIso,
        }}
      />,
    );
    const badge = screen.getByTestId("version-mismatch-indicator");
    expect(badge).toHaveTextContent("Version mismatch");
    expect(badge.getAttribute("title")).toContain("1.0 vs 1.1");
    expect(badge.getAttribute("aria-label")).toContain("v1.1.0");

    // (d) last_attempt_ok: false -> "(last seen …)"
    const fiveMinAgo = new Date(Date.now() - (5 * 60_000 + 5_000)).toISOString();
    rerender(
      <SystemHealthView
        {...baseProps}
        isOnline={false}
        apiClient={null}
        clientVersion="1.0.4"
        clientBuildHash="a1b2c3d4e5f6"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={{
          version: "1.0.4",
          observed_at: fiveMinAgo,
          api_origin: API_ORIGIN,
          last_attempt_ok: false,
          last_attempt_at: nowIso,
        }}
      />,
    );
    expect(screen.getByTestId("server-version")).toHaveTextContent(
      "Server v1.0.4 (last seen 5m ago)",
    );

    // (e) Never seen / cleared -> "Server —"
    rerender(
      <SystemHealthView
        {...baseProps}
        isOnline={false}
        apiClient={null}
        clientVersion="1.0.4"
        clientBuildHash="a1b2c3d4e5f6"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={null}
      />,
    );
    expect(screen.getByTestId("server-version")).toHaveTextContent("Server —");

    // VD-T05: Origin mismatch ignores stale record -> "Server —"
    rerender(
      <SystemHealthView
        {...baseProps}
        isOnline={true}
        apiClient={null}
        clientVersion="1.0.4"
        clientBuildHash="a1b2c3d4e5f6"
        apiOrigin="http://new-host:8080"
        serverVersionMeta={{
          version: "1.0.4",
          observed_at: nowIso,
          api_origin: API_ORIGIN,
          last_attempt_ok: true,
          last_attempt_at: nowIso,
        }}
      />,
    );
    expect(screen.getByTestId("server-version")).toHaveTextContent("Server —");

    // VI-01: Future-skewed observed_at MUST NOT render as fresh unqualified "Server v1.0.4"
    const futureSevenHours = new Date(Date.now() + 7 * 60 * 60_000).toISOString();
    rerender(
      <SystemHealthView
        {...baseProps}
        isOnline={true}
        apiClient={null}
        clientVersion="1.0.4"
        clientBuildHash="a1b2c3d4e5f6"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={{
          version: "1.0.4",
          observed_at: futureSevenHours,
          api_origin: API_ORIGIN,
          last_attempt_ok: true,
          last_attempt_at: futureSevenHours,
        }}
      />,
    );
    expect(screen.getByTestId("server-version")).toHaveTextContent("Server v1.0.4 (checked —)");
  });

  it("VD-T04 (f): isOnline=false still refreshes /health on mount and via enabled Refresh button, updating to mismatch", async () => {
    let serverVer = "1.0.4";
    const mockFetch: typeof fetch = vi.fn(async () =>
      jsonResp({ status: "ok", db: "ok", version: serverVer }),
    );
    const state: { meta: ServerVersionMeta | null } = { meta: null };
    const onResult = vi.fn((result: HealthVersionResult) => {
      if (result.kind === "version") {
        const iso = new Date().toISOString();
        state.meta = {
          version: result.value,
          observed_at: iso,
          api_origin: API_ORIGIN,
          last_attempt_ok: true,
          last_attempt_at: iso,
        };
      }
    });

    const { rerender } = render(
      <SystemHealthView
        {...baseProps}
        isOnline={false}
        apiClient={null}
        clientVersion="1.0.4"
        clientBuildHash="test-build"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={state.meta}
        onHealthVersionResult={onResult}
        fetchImpl={mockFetch}
      />,
    );

    await waitFor(() => {
      expect(onResult).toHaveBeenCalledTimes(1);
    });
    expect(state.meta?.version).toBe("1.0.4");

    // Server upgrades to 1.1.0 while client is in sync_error (isOnline=false); Refresh button is enabled!
    serverVer = "1.1.0";
    const refreshBtn = screen.getByRole("button", { name: "Refresh" });
    expect(refreshBtn).not.toBeDisabled();
    fireEvent.click(refreshBtn);

    await waitFor(() => {
      expect(onResult).toHaveBeenCalledTimes(2);
    });
    rerender(
      <SystemHealthView
        {...baseProps}
        isOnline={false}
        apiClient={null}
        clientVersion="1.0.4"
        clientBuildHash="test-build"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={state.meta}
        onHealthVersionResult={onResult}
        fetchImpl={mockFetch}
      />,
    );
    expect(screen.getByTestId("server-version")).toHaveTextContent("Server v1.1.0");
    expect(screen.getByTestId("version-mismatch-indicator")).toHaveTextContent("Version mismatch");
  });

  it("VD-T04 (d-tick) & (g): fake-timer 5 min stale '(checked 5m ago)', visibilitychange refresh, and DW-06 60s tick update mounted view", async () => {
    vi.useFakeTimers();
    const t0 = Date.parse("2026-12-21T12:00:00.000Z");
    vi.setSystemTime(t0);

    let serverVer = "1.0.4";
    const mockFetch: typeof fetch = vi.fn(async () =>
      jsonResp({ status: "ok", db: "ok", version: serverVer }),
    );
    const healthApiFn = vi.fn().mockResolvedValue(makeHealthResponse(true));
    const apiClient = makeApiMock(healthApiFn);

    let meta: ServerVersionMeta = {
      version: "1.0.4",
      observed_at: new Date(t0).toISOString(),
      api_origin: API_ORIGIN,
      last_attempt_ok: true,
      last_attempt_at: new Date(t0).toISOString(),
    };

    const { rerender } = render(
      <SystemHealthView
        {...baseProps}
        isOnline={true}
        apiClient={apiClient}
        clientVersion="1.0.4"
        clientBuildHash="test-build"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={meta}
        onHealthVersionResult={(res) => {
          if (res.kind === "version") {
            const iso = new Date().toISOString();
            meta = {
              version: res.value,
              observed_at: iso,
              api_origin: API_ORIGIN,
              last_attempt_ok: true,
              last_attempt_at: iso,
            };
          }
        }}
        fetchImpl={mockFetch}
      />,
    );

    // Flush initial mount effects (loadAll + refreshServerVersion)
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mockFetch).toHaveBeenCalledTimes(1);

    // Hide tab so DW-06 60s interval doesn't fetch while advancing 5 minutes
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "hidden",
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(STALE_VERSION_AGE_MS);
    });
    expect(mockFetch).toHaveBeenCalledTimes(1); // Zero network calls while hidden!
    expect(screen.getByTestId("server-version")).toHaveTextContent(
      "Server v1.0.4 (checked 5m ago)",
    );

    // Server upgrades to 1.1.0; returning to the tab triggers visibilitychange refresh!
    serverVer = "1.1.0";
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "visible",
    });
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mockFetch).toHaveBeenCalledTimes(2);
    rerender(
      <SystemHealthView
        {...baseProps}
        isOnline={true}
        apiClient={apiClient}
        clientVersion="1.0.4"
        clientBuildHash="test-build"
        apiOrigin={API_ORIGIN}
        serverVersionMeta={meta}
        onHealthVersionResult={(res) => {
          if (res.kind === "version") {
            const iso = new Date().toISOString();
            meta = {
              version: res.value,
              observed_at: iso,
              api_origin: API_ORIGIN,
              last_attempt_ok: true,
              last_attempt_at: iso,
            };
          }
        }}
        fetchImpl={mockFetch}
      />,
    );
    expect(screen.getByTestId("server-version")).toHaveTextContent("Server v1.1.0");
    expect(screen.getByTestId("version-mismatch-indicator")).toHaveTextContent("Version mismatch");

    // DW-06 60s running-row tick also refreshes /health when visible!
    serverVer = "1.2.0";
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
      await Promise.resolve();
    });
    expect(mockFetch).toHaveBeenCalledTimes(3);
    expect(meta.version).toBe("1.2.0");
  });
});
