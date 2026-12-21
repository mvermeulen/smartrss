/**
 * Pure client/server version parsing, MAJOR.MINOR compatibility checking, and relative
 * observation-time formatting (client-server-version-display VD-D05, VD-Q2, VD-Q3).
 */

export const MAX_SERVER_VERSION_LENGTH = 64;
export const STALE_VERSION_AGE_MS = 5 * 60 * 1_000;
export const MAX_FUTURE_CLOCK_SKEW_MS = 5_000;

const VALID_VERSION_RE = /^[\x21-\x7e]{1,64}$/;
const MAJOR_MINOR_RE = /^v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][\x21-\x7e]+)?$/i;

export function getClientVersion(): string {
  return __SMARTRSS_APP_VERSION__;
}

export function getClientBuildHash(): string {
  return __SMARTRSS_BUILD_HASH__;
}

export function sanitizeServerVersion(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > MAX_SERVER_VERSION_LENGTH) return null;
  if (!VALID_VERSION_RE.test(trimmed)) return null;
  return trimmed;
}

export function parseMajorMinor(
  version: string | null | undefined,
): { major: number; minor: number } | null {
  if (!version) return null;
  const match = MAJOR_MINOR_RE.exec(version.trim());
  if (!match) return null;
  const major = Number(match[1]);
  const minor = Number(match[2]);
  if (!Number.isSafeInteger(major) || !Number.isSafeInteger(minor)) return null;
  return { major, minor };
}

export type VersionCompatibility =
  | { kind: "unknown" }
  | { kind: "match" }
  | {
      kind: "minor_mismatch";
      clientMajorMinor: string;
      serverMajorMinor: string;
      tooltip: string;
    };

export function compareClientServerVersion(
  clientVersion: string,
  serverVersion: string | null | undefined,
): VersionCompatibility {
  const c = parseMajorMinor(clientVersion);
  const s = parseMajorMinor(serverVersion);
  if (!c || !s || !serverVersion) {
    return { kind: "unknown" };
  }
  if (c.major === s.major && c.minor === s.minor) {
    return { kind: "match" };
  }
  const clientMajorMinor = `${c.major}.${c.minor}`;
  const serverMajorMinor = `${s.major}.${s.minor}`;
  return {
    kind: "minor_mismatch",
    clientMajorMinor,
    serverMajorMinor,
    tooltip: `Client (v${clientVersion.trim()}) and server (v${serverVersion.trim()}) differ in MAJOR.MINOR (${clientMajorMinor} vs ${serverMajorMinor}). Upgrade the older side so both share the same X.Y release.`,
  };
}

export function isVersionObservationStale(observedAtIso: string, nowMs: number): boolean {
  const ts = Date.parse(observedAtIso);
  if (Number.isNaN(ts)) return true;
  if (ts - nowMs > MAX_FUTURE_CLOCK_SKEW_MS) return true;
  return nowMs - ts >= STALE_VERSION_AGE_MS;
}

export function formatVersionObservedAt(observedAtIso: string, nowMs: number): string {
  const ts = Date.parse(observedAtIso);
  if (Number.isNaN(ts) || ts - nowMs > MAX_FUTURE_CLOCK_SKEW_MS) return "—";
  const diffSec = Math.max(0, Math.floor((nowMs - ts) / 1000));
  if (diffSec < 60) return "just now";
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDays = Math.floor(diffHr / 24);
  return `${diffDays}d ago`;
}
