/**
 * Server reachability, CORS_ALLOW_ORIGINS & ALLOWED_HOSTS misconfiguration probe (U-17, U-17-F1),
 * plus bounded streaming `/api/v1/health` version parsing (VD-D02, VR-03, VR-06).
 *
 * Step 1: `GET /api/v1/health` (checks liveness, CORS, and bounded `version` field on 200/503).
 *         On TypeError, follows up with `fetch(..., { mode: "no-cors" })`: if that resolves,
 *         server is reachable but `CORS_ALLOW_ORIGINS` is missing this origin.
 * Step 2: Because `/api/v1/health` is intentionally exempt from `HostAllowListMiddleware`,
 *         when Step 1 succeeds, probes unauthenticated `GET /api/v1/devices` (hits
 *         `HostAllowListMiddleware` -> `CORSMiddleware` -> immediate `401` with zero DB queries).
 *         Readable `401` confirms both Host and CORS; TypeError means `ALLOWED_HOSTS` rejected it.
 */

import { sanitizeServerVersion } from "./version";

export const MAX_HEALTH_BODY_BYTES = 8_192;

export type HealthVersionResult =
  { kind: "version"; value: string } | { kind: "no_version" } | { kind: "unreadable" };

export type ProbeOutcome =
  | { status: "reachable"; healthOk: boolean; healthVersion: HealthVersionResult }
  | { status: "detached" }
  | {
      status: "misconfigured";
      cause: "cors" | "allowed_hosts";
      message: string;
    };

export interface HealthVersionFetchResult {
  reachable: boolean;
  healthOk: boolean;
  healthVersion: HealthVersionResult;
}

async function timedFetch(
  fetchImpl: typeof fetch,
  url: string,
  init: RequestInit,
  timeoutMs: number,
): Promise<Response> {
  const controller = new AbortController();
  const timer = globalThis.setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetchImpl(url, {
      ...init,
      credentials: "omit",
      cache: "no-store",
      signal: controller.signal,
    });
  } finally {
    globalThis.clearTimeout(timer);
  }
}

/**
 * Stream-only bounded JSON parser for `GET /api/v1/health` (VD-D02, VR-03, VR-06, S6, L3).
 * Never throws; distinguishes valid version, explicit `no_version`, and `unreadable` faults.
 */
export async function readHealthVersion(
  res: Response,
  maxBytes = MAX_HEALTH_BODY_BYTES,
): Promise<HealthVersionResult> {
  if (res.status !== 200 && res.status !== 503) {
    void res.body?.cancel?.().catch(() => undefined);
    return { kind: "unreadable" };
  }

  const contentLengthHeader = res.headers.get("content-length");
  if (contentLengthHeader !== null) {
    const parsedLen = Number(contentLengthHeader.trim());
    if (Number.isFinite(parsedLen) && parsedLen > maxBytes) {
      void res.body?.cancel?.().catch(() => undefined);
      return { kind: "unreadable" };
    }
  }

  if (!res.body || typeof res.body.getReader !== "function") {
    return { kind: "unreadable" };
  }

  const reader = res.body.getReader();
  const chunks: Uint8Array[] = [];
  let totalBytes = 0;

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      if (!value) {
        continue;
      }
      totalBytes += value.byteLength;
      if (totalBytes > maxBytes) {
        await reader.cancel().catch(() => undefined);
        return { kind: "unreadable" };
      }
      chunks.push(value);
    }
  } catch {
    return { kind: "unreadable" };
  } finally {
    reader.releaseLock();
  }

  const combined = new Uint8Array(totalBytes);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }

  let parsed: unknown;
  try {
    const text = new TextDecoder("utf-8").decode(combined);
    parsed = JSON.parse(text);
  } catch {
    return { kind: "unreadable" };
  }

  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    return { kind: "no_version" };
  }
  const version = sanitizeServerVersion((parsed as Record<string, unknown>).version);
  return version !== null ? { kind: "version", value: version } : { kind: "no_version" };
}

async function fetchHealthStep(
  doFetch: typeof fetch,
  healthUrl: string,
  timeoutMs: number,
): Promise<{ healthOk: boolean; healthVersion: HealthVersionResult }> {
  // Single AbortController covers both headers AND bounded body read (VD-D02, L3)
  const controller = new AbortController();
  const timer = globalThis.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const healthRes = await doFetch(healthUrl, {
      method: "GET",
      headers: { Accept: "application/json" },
      credentials: "omit",
      cache: "no-store",
      signal: controller.signal,
    });
    const healthVersion = await readHealthVersion(healthRes);
    return { healthOk: healthRes.ok, healthVersion };
  } finally {
    globalThis.clearTimeout(timer);
  }
}

/**
 * Health-only version fetch (zero `/api/v1/devices` 401 request; never throws).
 * Used for one-shot session observation, `sync_error` cycles, and System Health refresh.
 */
export async function fetchServerHealthVersion(
  apiOrigin: string,
  fetchImpl?: typeof fetch,
  timeoutMs = 3_000,
): Promise<HealthVersionFetchResult> {
  const doFetch: typeof fetch = fetchImpl ?? ((input, init) => globalThis.fetch(input, init));
  const base = apiOrigin.replace(/\/+$/, "");
  const healthUrl = `${base}/api/v1/health`;
  try {
    const { healthOk, healthVersion } = await fetchHealthStep(doFetch, healthUrl, timeoutMs);
    return { reachable: true, healthOk, healthVersion };
  } catch {
    return { reachable: false, healthOk: false, healthVersion: { kind: "unreadable" } };
  }
}

export async function probeServerReachability(
  apiOrigin: string,
  fetchImpl?: typeof fetch,
  timeoutMs = 3_000,
): Promise<ProbeOutcome> {
  const doFetch: typeof fetch = fetchImpl ?? ((input, init) => globalThis.fetch(input, init));
  const base = apiOrigin.replace(/\/+$/, "");
  const healthUrl = `${base}/api/v1/health`;
  const hostCheckUrl = `${base}/api/v1/devices`;

  // Step 1: Liveness, CORS_ALLOW_ORIGINS & bounded version check
  let healthOk = false;
  let healthVersion: HealthVersionResult = { kind: "unreadable" };
  try {
    const step1 = await fetchHealthStep(doFetch, healthUrl, timeoutMs);
    healthOk = step1.healthOk;
    healthVersion = step1.healthVersion;
  } catch (err) {
    // AbortError = real timeout -> detached; TypeError could be offline OR CORS rejection
    if (err instanceof DOMException && err.name === "AbortError") {
      return { status: "detached" };
    }
    try {
      const noCorsRes = await timedFetch(
        doFetch,
        healthUrl,
        { method: "GET", mode: "no-cors" },
        timeoutMs,
      );
      void noCorsRes.body?.cancel?.().catch(() => undefined);
      return {
        status: "misconfigured",
        cause: "cors",
        message:
          "Server is reachable, but CORS_ALLOW_ORIGINS in the server's .env does not allow this client origin.",
      };
    } catch {
      return { status: "detached" };
    }
  }

  // Step 2: ALLOWED_HOSTS check via unauthenticated GET /api/v1/devices (U-17-F1)
  try {
    const devicesRes = await timedFetch(
      doFetch,
      hostCheckUrl,
      { method: "GET", headers: { Accept: "application/json" } },
      timeoutMs,
    );
    void devicesRes.body?.cancel?.().catch(() => undefined);
    // Readable 401 (expected without Bearer token) or 200 proves Host + CORS are valid
    if (devicesRes.status === 401 || devicesRes.ok) {
      return { status: "reachable", healthOk, healthVersion };
    }
    if (devicesRes.status === 400) {
      return {
        status: "misconfigured",
        cause: "allowed_hosts",
        message:
          "Server rejected this Host header (HTTP 400). Add this server hostname:port to ALLOWED_HOSTS in .env.",
      };
    }
    return { status: "reachable", healthOk, healthVersion };
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      return { status: "detached" };
    }
    return {
      status: "misconfigured",
      cause: "allowed_hosts",
      message:
        "Server is reachable, but rejected the Host header on API routes. Add this server hostname:port to ALLOWED_HOSTS in .env.",
    };
  }
}
