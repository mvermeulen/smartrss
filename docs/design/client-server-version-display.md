# Component Design: Client & Server Version Display

> **Status:** **In Design Review** *(expanded 2026-12-21 on branch `design/version-display` from the project owner's design request; owner decisions `VD-Q1`–`VD-Q4` recorded 2026-12-21)*
> **Requirements Covered:** `NFR-OPS-01` — observability ([docs/requirements.md](../requirements.md) §5)
> **Amends (upon approval, in the implementation commit):** [`1c-client-ui-and-offline-shell.md`](1c-client-ui-and-offline-shell.md) (Vite build constants, `probe.ts` health version parsing, Dexie `client_meta["server_version"]`, System Health header); [`1a-backend-ingestion-and-security.md`](1a-backend-ingestion-and-security.md) (§10.2 `smartrss --version` CLI flag; `/api/v1/health` wire contract is unchanged); [`.claude/skills/create-release/SKILL.md`](../../.claude/skills/create-release/SKILL.md) (post-upgrade UI version check)
> **Related ADRs:** [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md) (localhost client origin, Service Worker), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md) (unauthenticated health endpoint, `Host` exemption)

---

## 1. Problem, Scope & Boundaries

### 1.1 Problem
The SmartRSS UI does not display the running SmartRSS version for either the browser client or the backend server. After running `make up` and/or `make install-client`, the operator cannot verify from the UI:
1. whether the server container is running the new release;
2. whether the client tab has activated the new Service Worker bundle (clicking **Reload** on the `"A new version of SmartRSS is ready"` banner) rather than continuing on a cached older bundle;
3. whether client and server have drifted across a `MAJOR.MINOR` boundary.

Today the operator must shell out (`curl /api/v1/health`, inspect `package.json`, or inspect `git log`). There is also no `smartrss --version` CLI option to confirm the image version inside `api`/`worker` containers.

### 1.2 Current State (as of `v1.0.4`, `9d523e1`)

| Side | Source of Truth | Current Behavior |
| :--- | :--- | :--- |
| Server HTTP | `backend/src/smartrss/__init__.py` → `__version__` | Returned as `HealthResponse.version` by unauthenticated `GET /api/v1/health` (`api/routes/health.py`) on **all four** response paths: `200 ok`, `503 schema behind`, `503 db error`, and `503 schema error`. Existing tests check `db` and `schema_status` but do not assert `version == __version__`. |
| Server CLI | `backend/src/smartrss/cli.py` | `app = typer.Typer(name="smartrss", no_args_is_help=True)` has no `@app.callback()` and no `--version` flag. |
| Client Build | `frontend/package.json` → `"version"` and `vite.config.ts` build hash | `package.json` `"version"` is not injected. `smartrssSwManifestPlugin()` computes a 12-char SHA-256 `__SMARTRSS_BUILD_HASH__` in `generateBundle()`, but currently replaces it **only** inside `bundle["sw.js"]` (not in `assets/main-*.js`) and skips `vite dev` (`apply: "build"`). |
| Client Probe & UI | `frontend/src/sync/probe.ts`, `engine.ts`, `SystemHealthView.tsx` | `probeServerReachability()` already `GET`s `/api/v1/health`, but only reads `healthRes.ok` and cancels the body. `timedFetch()` clears its `AbortController` timer as soon as headers arrive. Nothing persists or renders client/server versions. |

### 1.3 In Scope
1. **Build-time client version & shared build hash**: Inject `frontend/package.json` `"version"` as `__SMARTRSS_APP_VERSION__` (dev, build, and tests) and inject the exact same 12-char `__SMARTRSS_BUILD_HASH__` into both `sw.js` and all app JS chunks during `vite build` (with `"dev"` fallback in `vite dev`), failing the build loudly if injection misses.
2. **Bounded, fault-tolerant `/api/v1/health` version parsing**: Parse `version` from `200` and `503` `/api/v1/health` responses inside `probe.ts` with a strict 8 KiB body cap, `AbortController` timeout covering both headers and body read, and zero impact on `reachable` / `detached` / `misconfigured` classification when the body is missing, malformed, truncated, or oversized.
3. **Local-only Dexie persistence**: Store `{ version, observed_at, api_origin }` under Dexie `client_meta["server_version"]` (zero Dexie schema bump, zero sync-surface change), reactive via `useLiveQuery`, cleared on Sign Out / origin switch / online malformed health response, and preserved while detached.
4. **Freshness without extra background polling**: Reuse `probeServerReachability` on startup, detached/misconfigured recovery, network-failure classification, and a one-shot initial observation after fresh pairing; also refresh `/api/v1/health` inside `SystemHealthView.loadAll()` (on view open and manual **Refresh** while online) so a server `make up` restart between 60 s sync polls updates immediately without a page reload.
5. **System Health header display (`VD-Q1`–`VD-Q3`)**: Render one compact version line directly beneath the System Health page title (`Client v1.0.4 (a1b2c3d4e5f6) · Server v1.0.4`, or `Server v1.0.4 (last seen 5m ago)` when detached, or `Server —` when unknown) with an inline amber `MAJOR.MINOR` mismatch badge + tooltip only when `MAJOR.MINOR` differs.
6. **Backend CLI `smartrss --version` (`VD-Q4`) & `/api/v1/health` contract tests**: Add eager `--version` / `-V` callback on the root Typer `app` printing `smartrss.__version__` and exiting `0`; add backend contract tests covering all four `/api/v1/health` branches.
7. **Docs & release checklist**: Amend `1c` and `1a` §10.2, add a post-upgrade UI version check to `.claude/skills/create-release/SKILL.md`, and update `CHANGELOG.md` `## Unreleased` in the implementation commit.

### 1.4 Explicitly Out of Scope
- **No database migration** and **no Dexie schema version bump** (reuses existing `client_meta` table).
- **No `/api/v1/health` or `/api/v1/system/health` wire contract change** (100% compatible across all `X.Y.*` client/server pairs under [development-process.md §4.4](../development-process.md#44-versioning--clientserver-compatibility); does **not** require a minor release).
- **No sync blocking or refusal on version mismatch** (compatibility is governed by the schema-version guard and sync protocol).
- **No auto-updating** of client or server, and **no git SHA** on either side (`VD-Q3`).
- **No global footer, TopBar, AlertStrip, or Settings/About version UI** (`VD-Q1`, `VD-Q2`).
- **No enforcement of §4.4 in code** (remains a process/review rule).

---

## 2. Owner Decisions & Detailed Design Decisions

### 2.1 Owner Decisions (`2026-12-21`)

| ID | Question | Decision |
| :--- | :--- | :--- |
| **`VD-Q1`** | Where should the versions appear? | **System Health view header only**: one line under the page title, e.g. `Client v1.0.4 (a1b2c3d4e5f6) · Server v1.0.4`. No global footer and no Settings/About section. |
| **`VD-Q2`** | What counts as a mismatch, and how loudly is it flagged? | **`MAJOR.MINOR` only, inline**: an amber marker + tooltip next to the versions when client and server differ in `MAJOR.MINOR`. Patch-only differences (`1.0.4` vs `1.0.5`) show no indicator. Nothing in `AlertStrip`. Backed by [development-process.md §4.4](../development-process.md#44-versioning--clientserver-compatibility). |
| **`VD-Q3`** | Show a build hash and/or git commit as well? | **Client build hash only**: show the existing 12-char `__SMARTRSS_BUILD_HASH__` next to the client version. No git SHA on either side. |
| **`VD-Q4`** | Add a CLI version command? | **Yes**: `smartrss --version` prints `smartrss.__version__` and exits `0` (working inside containers, e.g. `docker compose exec api smartrss --version`). |

### 2.2 Detailed Design Decisions (`VD-D01`–`VD-D08`)

| ID | Decision Area | Chosen Approach | Rationale |
| :--- | :--- | :--- | :--- |
| **`VD-D01`** | **Build-time `__SMARTRSS_APP_VERSION__` & shared `__SMARTRSS_BUILD_HASH__`** | Convert `frontend/vite.config.ts` to `defineConfig(({ command }) => ...)`. Inject `__SMARTRSS_APP_VERSION__` from `frontend/package.json` via Vite `define` in both `serve` and `build`. For `__SMARTRSS_BUILD_HASH__`: define `"dev"` in `serve` mode; in `build` mode leave it undefined for Vite's pre-bundle `define` and have `smartrssSwManifestPlugin().generateBundle()` sort `Object.entries(bundle)` by `fileName`, compute the 12-char SHA-256 hash before replacement (zero circularity), and run `replaceAll("__SMARTRSS_BUILD_HASH__", JSON.stringify(buildHash))` across **every** JS chunk (`sw.js` and `assets/*.js`). Throw a build error if `sw.js` or at least one non-SW chunk does not receive the replacement. | Eliminates three real build hazards: (1) `smartrssSwManifestPlugin` currently only patches `sw.js`, which would leave `assets/main-*.js` throwing `ReferenceError` at runtime; (2) `vite dev` skips `apply: "build"` plugins and needs a `"dev"` fallback; (3) replacing in all chunks after hashing guarantees `sw.js` (`CACHE_NAME`) and the displayed client hash are **identical** and strictly reflects the running SW bundle until **Reload** activates a new build. |
| **`VD-D02`** | **Bounded, timeout-covered `/api/v1/health` body read (`S6`, `L3`)** | Extract `fetchServerHealthVersion(apiOrigin, fetchImpl, timeoutMs)` and `readHealthVersion(res, maxBytes = 8_192)` in `src/sync/probe.ts`, reused by Step 1 of `probeServerReachability`. Keep the `AbortController` timeout active until **after** `readHealthVersion` completes or cancels (do not clear the timer on headers alone). Parse JSON only for HTTP `200` and `503` (immediately cancel bodies for other statuses). Enforce `MAX_HEALTH_BODY_BYTES = 8_192` via both `Content-Length` pre-check and streaming `ReadableStreamDefaultReader` byte accumulation (with `.text()` UTF-8 byte-length fallback for minimal mock `Response`s). Validate `version` as trimmed printable ASCII `1..64` chars (`/^[\x21-\x7e]{1,64}$/`). Catch all body/parse/abort errors and degrade to `null`. | Prevents a stalled or oversized proxy response on `/api/v1/health` from hanging the probe or blocking the event loop (`S6`, `L3`), works on both `200` and `503` (`schema_behind` / DB error), and guarantees body parsing can never change `reachable` / `detached` / `misconfigured` or `healthOk` classification. |
| **`VD-D03`** | **Local persistence in Dexie `client_meta["server_version"]` (`B1`)** | Store `ServerVersionMeta { version: string; observed_at: string; api_origin: string }` under `db.client_meta` key `"server_version"` (new `ClientMetaValue` union member in `src/db/schema.ts`, helpers `getServerVersionMeta` / `setServerVersionMeta` / `clearServerVersionMeta` in `src/db/clientMeta.ts`). | Zero Dexie migration (`client_meta` is already a key-value store), zero sync-surface change, automatically wiped on Sign Out (`clearAllLocalData`), explicitly cleared on `confirmOriginChange()`, origin-matched against current `api_origin` on read (defense in depth), and reactive across components/tabs via `useLiveQuery`. |
| **`VD-D04`** | **Online malformed vs. detached stale semantics & zero-polling freshness** | (1) When a live `/api/v1/health` response returns a valid `version` (`status === "reachable"` or `SystemHealthView.loadAll()` HTTP `200`/`503`), persist `{ version, observed_at, api_origin }`. (2) When a live `/api/v1/health` response is received (`200`/`503`) with missing/malformed/oversized `version`, **clear** `client_meta["server_version"]` so the UI degrades to `Server —` rather than showing a stale version while online. (3) When detached (network error / timeout), **preserve** the cached `ServerVersionMeta` untouched so the UI shows `Server vX.Y.Z (last seen …)`. (4) In `SyncEngine.executeSingleCycle()`, run `probeServerReachability` on `detached` / `misconfigured` **or** `!hasObservedServerVersionThisSession` (one-shot on fresh pairing/session start; zero steady-state polling overhead). Also persist on `classifyNetworkFailure()` if Step 1 `/health` succeeded with a valid version (e.g., `503` during migration). (5) In `SystemHealthView.loadAll()` (user opens Health or clicks **Refresh** while `isOnline`), run `fetchServerHealthVersion` in parallel with its existing 4 requests so an in-place `make up` between 60 s sync polls updates immediately without a page reload. | Satisfies all three subtle edge cases without adding any background poll timer: fresh pairing populates server version immediately, an online tab sees server upgrades on opening/refreshing System Health without reloading, and a live malformed health response degrades honestly to `—` while offline mode keeps last-known + timestamp. |
| **`VD-D05`** | **Pure `MAJOR.MINOR` semver comparison & relative time formatting** | Place pure helpers in `frontend/src/sync/version.ts`: `getClientVersion()`, `getClientBuildHash()`, `parseMajorMinor()`, `compareClientServerVersion()`, and `formatVersionObservedAt()`. Match `/^v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][\x21-\x7e]+)?$/i` with safe-integer checks. Return `minor_mismatch` **only** when both versions parse and `client.major !== server.major || client.minor !== server.minor`; return `match` when `major` and `minor` match (equal or patch-only difference); return `unknown` when server version is absent or either side is unparseable. | Single pure module shared by `probe.ts`, `SystemHealthView.tsx`, and unit tests; directly implements `VD-Q2` and [development-process.md §4.4](../development-process.md#44-versioning--clientserver-compatibility). |
| **`VD-D06`** | **System Health header layout & live relative timestamp** | Render one compact line (`data-testid="system-health-versions"`) under the System Health `<h1>` / subtitle: `Client v<ver> (<hash>) · Server <serverDisplay>` plus optional inline amber pill `Version mismatch` (`title={compat.tooltip}`) when `compat.kind === "minor_mismatch"`. When detached with a cached `serverVersionMeta`, show `Server v<ver> (last seen <relative>)` with full locale timestamp in `title`, and tick `nowMs` every 60 s while detached so `"last seen …"` stays current with zero network traffic. All values rendered as plain React text nodes (auto-escaped). | Strictly honors `VD-Q1` (System Health header only), `VD-Q2` (inline amber + tooltip, nothing in `AlertStrip`), and `VD-Q3` (client build hash only). |
| **`VD-D07`** | **Backend `smartrss --version` / `-V` & `/api/v1/health` contract tests** | Add an eager `@app.callback()` option `--version` / `-V` on the root Typer `app` in `backend/src/smartrss/cli.py` that echoes `smartrss.__version__` and raises `typer.Exit(code=0)` without reading env/DB. Add backend tests verifying `--version`, `-V`, no-args help preservation, and all 4 `/api/v1/health` response branches (`200 ok`, `503 behind`, `503 db error`, `503 schema error`) return `version == smartrss.__version__`. | Satisfies `VD-Q4` cleanly inside Docker containers even without DB/env config, and locks down the `/api/v1/health` version contract across every error path. |
| **`VD-D08`** | **Enforced frontend coverage gates (`T3`)** | Add `src/sync/version.ts` and `src/sync/probe.ts` to `CRITICAL_90` (`>= 90%` lines & branches) in `scripts/check-frontend-coverage.mjs`. | Both modules sit under `src/sync/` (already collected by `vitest.config.ts`) and enforce `>= 90%` line & branch coverage in `make check`. |

---

## 3. Architecture & Data Flow

```mermaid
flowchart LR
    PKG["frontend/package.json<br/>(version)"] -->|Vite define| APP["App Bundle<br/>__SMARTRSS_APP_VERSION__"]
    BUNDLE["Vite generateBundle<br/>(sorted chunks/assets)"] -->|sha256[:12] replaceAll| SW["dist/sw.js<br/>CACHE_NAME"]
    BUNDLE -->|same sha256[:12] replaceAll| APP2["dist/assets/main-*.js<br/>__SMARTRSS_BUILD_HASH__"]

    HEALTH["GET /api/v1/health<br/>(200 & 503, unauthenticated)"] -->|bounded <=8 KiB read<br/>under AbortController| PROBE["probe.ts<br/>fetchServerHealthVersion /<br/>probeServerReachability"]
    PROBE -->|SyncEngine startup /<br/>detached->online / 1st cycle /<br/>classifyNetworkFailure| META["Dexie client_meta<br/>key='server_version'<br/>{version, observed_at, api_origin}"]
    PROBE -->|SystemHealthView loadAll<br/>(open & manual Refresh)| META

    META -->|useLiveQuery reactive| UI["SystemHealthView Header<br/>Client vX.Y.Z (hash) · Server vX.Y.Z"]
    APP --> UI
    APP2 --> UI
    UI -->|compareClientServerVersion<br/>MAJOR.MINOR only| BADGE["Inline Amber Badge + Tooltip<br/>(only on MAJOR.MINOR diff)"]
```

### 3.1 Upgrade & Reload Sequence
1. **Before upgrade**: Client tab runs `1.0.4 (aaaa1111bbbb)`, server runs `1.0.4`. System Health header displays `Client v1.0.4 (aaaa1111bbbb) · Server v1.0.4` (no badge).
2. **Server upgraded (`make up` to `1.0.5`)**:
   - Next probe (either `SyncEngine` recovering from restart/detach, or user opening/refreshing System Health) reads `version: "1.0.5"` from `/api/v1/health` and updates `client_meta["server_version"]`.
   - System Health header updates live with **no page reload** to `Client v1.0.4 (aaaa1111bbbb) · Server v1.0.5`. Because `MAJOR.MINOR` (`1.0` vs `1.0`) matches, **no** mismatch badge appears (`VD-Q2`).
   - If the server instead upgraded to `1.1.0`, the inline amber `Version mismatch` badge + tooltip immediately appears next to `Server v1.1.0`.
3. **Client upgraded (`make install-client` to `1.1.0`, build hash `cccc2222dddd`)**:
   - While the old Service Worker still controls the open tab, the tab continues running the cached `1.0.4` bundle and continues displaying `Client v1.0.4 (aaaa1111bbbb)` alongside the `"A new version of SmartRSS is ready"` banner.
   - Once the user clicks **Reload**, the new Service Worker activates and loads the new bundle; System Health immediately displays `Client v1.1.0 (cccc2222dddd) · Server v1.1.0` and the mismatch badge clears.
4. **Detached (offline)**:
   - Client version (`Client v1.1.0 (cccc2222dddd)`) is baked into the bundle and always displays.
   - `client_meta["server_version"]` is preserved untouched; System Health displays `Server v1.1.0 (last seen 4m ago)` (or `Server —` if no server was ever observed on this origin).

---

## 4. Detailed Frontend Specification

### 4.1 Build-Time Injection (`frontend/vite.config.ts`, `vite-env.d.ts`, `vitest.config.ts`)

1. **`frontend/src/vite-env.d.ts`**:
   ```ts
   /// <reference types="vite/client" />

   declare const __SMARTRSS_PRECACHE_MANIFEST__: string[];
   declare const __SMARTRSS_BUILD_HASH__: string;
   declare const __SMARTRSS_APP_VERSION__: string;
   ```
2. **`frontend/vite.config.ts`**:
   - Read `frontend/package.json` synchronously at config evaluation:
     ```ts
     const pkg = JSON.parse(
       fs.readFileSync(path.resolve(__dirname, "package.json"), "utf-8"),
     ) as { version?: unknown };
     if (typeof pkg.version !== "string" || pkg.version.trim().length === 0) {
       throw new Error("frontend/package.json must define a non-empty string version");
     }
     const appVersion = pkg.version.trim();
     ```
   - Export `defineConfig(({ command }) => ({ ... }))`:
     - `define`:
       ```ts
       define: {
         __SMARTRSS_APP_VERSION__: JSON.stringify(appVersion),
         ...(command === "serve" ? { __SMARTRSS_BUILD_HASH__: JSON.stringify("dev") } : {}),
       },
       ```
     - Inside `smartrssSwManifestPlugin().generateBundle(_options, bundle)`:
       - Iterate `Object.entries(bundle).sort(([a], [b]) => a.localeCompare(b))` to compute `precache` and `hash` (skipping `sw.js` and `*.map`), producing 12-char lowercase hex `buildHash = hash.digest("hex").slice(0, 12)`.
       - Track `swReplaced = false` and `appReplaced = false`.
       - Replace `__SMARTRSS_PRECACHE_MANIFEST__` in `bundle["sw.js"]`.
       - For every `[fileName, item]` in `Object.entries(bundle)`:
         - If `item.type === "chunk"` and `item.code.includes("__SMARTRSS_BUILD_HASH__")`:
           - `item.code = item.code.replaceAll("__SMARTRSS_BUILD_HASH__", JSON.stringify(buildHash));`
           - If `fileName === "sw.js"` set `swReplaced = true`; else set `appReplaced = true`.
       - Throw an explicit `Error` if `!swReplaced || !appReplaced` so a bundler/minifier change can never silently ship an unresolved `__SMARTRSS_BUILD_HASH__` token.
3. **`frontend/vitest.config.ts`**:
   - Read `frontend/package.json` `version` (same check) and add `__SMARTRSS_APP_VERSION__: JSON.stringify(appVersion)` alongside existing `__SMARTRSS_BUILD_HASH__: '"test-build"'`.

### 4.2 Pure Version & Mismatch Module (`frontend/src/sync/version.ts`)

```ts
export const MAX_SERVER_VERSION_LENGTH = 64;
const VALID_VERSION_RE = /^[\x21-\x7e]{1,64}$/;
const MAJOR_MINOR_RE = /^v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][\x21-\x7e]+)?$/i;

export function getClientVersion(): string {
  return typeof __SMARTRSS_APP_VERSION__ === "string" && __SMARTRSS_APP_VERSION__.trim()
    ? __SMARTRSS_APP_VERSION__.trim()
    : "unknown";
}

export function getClientBuildHash(): string {
  return typeof __SMARTRSS_BUILD_HASH__ === "string" && __SMARTRSS_BUILD_HASH__.trim()
    ? __SMARTRSS_BUILD_HASH__.trim()
    : "dev";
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

export function formatVersionObservedAt(observedAtIso: string, nowMs: number): string {
  const ts = Date.parse(observedAtIso);
  if (Number.isNaN(ts)) return "—";
  const diffSec = Math.max(0, Math.floor((nowMs - ts) / 1000));
  if (diffSec < 60) return "just now";
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDays = Math.floor(diffHr / 24);
  return `${diffDays}d ago`;
}
```

### 4.3 Bounded Health Probe (`frontend/src/sync/probe.ts`)

Constants & types:
```ts
export const MAX_HEALTH_BODY_BYTES = 8_192;

export type ProbeOutcome =
  | { status: "reachable"; healthOk: boolean; serverVersion: string | null }
  | { status: "detached" }
  | {
      status: "misconfigured";
      cause: "cors" | "allowed_hosts";
      message: string;
    };

export interface HealthVersionFetchResult {
  reachable: boolean;
  healthOk: boolean;
  serverVersion: string | null;
}
```

Key implementation rules:
1. **`readHealthVersion(res: Response, maxBytes = MAX_HEALTH_BODY_BYTES): Promise<string | null>`**:
   - If `res.status !== 200 && res.status !== 503`: cancel body (`void res.body?.cancel?.().catch(() => undefined)`) and return `null`.
   - Pre-check `Content-Length`: if header parses to a finite integer `> maxBytes`, cancel body and return `null`.
   - If `res.body && typeof res.body.getReader === "function"`:
     - Read chunks in a loop, accumulating `totalBytes += chunk.byteLength`.
     - If `totalBytes > maxBytes`: call `await reader.cancel().catch(() => undefined)` and return `null`.
     - Concatenate chunks into a `Uint8Array(totalBytes)`, decode UTF-8 (`new TextDecoder("utf-8").decode(buf)`), and parse JSON.
     - Always call `reader.releaseLock()` in `finally`.
   - Else (minimal mock `Response` without `body.getReader()`):
     - Read `const text = await res.text()`, check `new TextEncoder().encode(text).byteLength <= maxBytes`, and parse JSON.
   - Verify parsed value is a non-null plain object (`typeof parsed === "object" && parsed !== null && !Array.isArray(parsed)`) and return `sanitizeServerVersion((parsed as Record<string, unknown>).version)`.
   - Wrap the entire function in `try { ... } catch { return null; }`.
2. **Single `AbortController` covering headers + body read (`fetchServerHealthVersion`)**:
   - Creates `controller = new AbortController()` and `timer = setTimeout(() => controller.abort(), timeoutMs)`.
   - Inside `try`:
     - Calls `healthRes = await doFetch(healthUrl, { method: "GET", headers: { Accept: "application/json" }, credentials: "omit", cache: "no-store", signal: controller.signal })`.
     - Immediately reads `serverVersion = await readHealthVersion(healthRes)` **while `timer` is still armed**.
     - Returns `{ reachable: true, healthOk: healthRes.ok, serverVersion }`.
   - `finally { globalThis.clearTimeout(timer); }`.
   - If `doFetch` throws (network error / CORS / AbortError before headers), the error propagates to `probeServerReachability` Step 1's existing `catch` (preserving exact `detached` vs `misconfigured` CORS fallback logic!).
   - For external callers like `SystemHealthView.loadAll()`, `fetchServerHealthVersion()` catches transport errors and returns `{ reachable: false, healthOk: false, serverVersion: null }` so it never throws.
3. **`probeServerReachability()`**:
   - Uses the exact same Step 1 fetch + `readHealthVersion` helper, then runs Step 2 (`GET /api/v1/devices`) unchanged, returning `{ status: "reachable", healthOk, serverVersion }` on reachable paths.

### 4.4 Dexie `client_meta` Storage & `SyncEngine` Integration

1. **`frontend/src/db/schema.ts`**:
   - Add `ServerVersionMeta`:
     ```ts
     export interface ServerVersionMeta {
       version: string;
       observed_at: string;
       api_origin: string;
     }
     ```
   - Include `ServerVersionMeta` in `ClientMetaValue`. No Dexie `.version(3)` migration needed.
2. **`frontend/src/db/clientMeta.ts`**:
   - Add `getServerVersionMeta(db)`, `setServerVersionMeta(db, meta)`, and `clearServerVersionMeta(db)` reading/writing `db.client_meta` key `"server_version"`.
   - `getServerVersionMeta(db)` validates shape defensively (`typeof val?.version === "string" && typeof val?.observed_at === "string" && typeof val?.api_origin === "string"`) and returns `null` otherwise.
3. **`frontend/src/sync/engine.ts`**:
   - Add private field `private hasObservedServerVersionThisSession = false;`.
   - Add private helper:
     ```ts
     private async recordObservedServerVersion(
       apiOrigin: string,
       serverVersion: string | null,
     ): Promise<void> {
       try {
         if (serverVersion !== null) {
           await setServerVersionMeta(this.db, {
             version: serverVersion,
             observed_at: new Date(this.now()).toISOString(),
             api_origin: apiOrigin,
           });
         } else {
           await clearServerVersionMeta(this.db);
         }
       } catch {
         // Local observability metadata is best-effort; never fail a sync cycle (B6).
       }
     }
     ```
   - In `executeSingleCycle()`:
     - Condition becomes:
       ```ts
       if (
         this.snapshot.connectionState === "detached" ||
         this.snapshot.connectionState === "misconfigured" ||
         !this.hasObservedServerVersionThisSession
       ) {
         const probe = await probeServerReachability(auth.api_origin, this.fetchImpl);
         if (probe.status === "detached") {
           this.updateSnapshot({ connectionState: "detached", statusDetail: null });
           return false;
         }
         if (probe.status === "misconfigured") {
           this.updateSnapshot({
             connectionState: "misconfigured",
             statusDetail: probe.message,
           });
           return false;
         }
         this.hasObservedServerVersionThisSession = true;
         await this.recordObservedServerVersion(auth.api_origin, probe.serverVersion);
       }
       ```
     - Note: When `probe.status === "detached"`, `recordObservedServerVersion` is **not** called, so the previously cached `ServerVersionMeta` is preserved intact for offline display!
   - In `classifyNetworkFailure(apiOrigin)`:
     - When `probe.status === "reachable"` (e.g., `/sync/pull` hit a network error while `/health` returned `503` degraded during migration/restart):
       - If `probe.serverVersion !== null`, call `await this.recordObservedServerVersion(apiOrigin, probe.serverVersion)` before transitioning to `detached` (so the newly upgraded server version is captured immediately even if the DB is still migrating!).
   - In `confirmOriginChange()` and `signOutAndClear()`:
     - `confirmOriginChange()`: call `await clearServerVersionMeta(this.db)` and set `this.hasObservedServerVersionThisSession = false` so the old server's version is never shown under the new origin.
     - `signOutAndClear()`: `clearAllLocalData(this.db)` already clears `db.client_meta`; also reset `this.hasObservedServerVersionThisSession = false`.

### 4.5 System Health Header UI (`frontend/src/components/health/SystemHealthView.tsx` & `App.tsx`)

1. **`App.tsx`**:
   - Add reactive Dexie query:
     ```ts
     const serverVersionRow = useLiveQuery(() => db.client_meta.get("server_version"), [db]);
     const serverVersionMeta = (serverVersionRow?.value as ServerVersionMeta | null | undefined) ?? null;
     ```
   - Pass to `<SystemHealthView>`:
     - `serverVersionMeta={serverVersionMeta}`
     - `apiOrigin={authMeta?.api_origin ?? engineSnap.runtimeConfig.api_origin}`
     - `onServerVersionObserved={async (version) => { ... }}` (persists via `setServerVersionMeta` when non-null, clears via `clearServerVersionMeta` when `null`, wrapped in best-effort `try/catch`).
2. **`SystemHealthView.tsx`**:
   - Optional props (defaulting cleanly for existing callers/tests):
     - `serverVersionMeta?: ServerVersionMeta | null`
     - `apiOrigin?: string`
     - `onServerVersionObserved?: (version: string | null) => void | Promise<void>`
     - `clientVersion?: string` (defaults to `getClientVersion()`)
     - `clientBuildHash?: string` (defaults to `getClientBuildHash()`)
     - `fetchImpl?: typeof fetch` (optional, for clean unit-test injection of `loadAll()` health version refresh)
   - In `loadAll()` (user opens Health or clicks **Refresh** while `isOnline`):
     - When `apiOrigin` is non-empty and `onServerVersionObserved` is provided, fire `fetchServerHealthVersion(apiOrigin, fetchImpl)` in parallel with the existing 4 requests (without letting a health-probe hiccup fail the other 4 cards). If `res.reachable`, invoke `onServerVersionObserved(res.serverVersion)`.
   - Effective server version meta:
     - `const effectiveServerMeta = serverVersionMeta && (!apiOrigin || serverVersionMeta.api_origin === apiOrigin) ? serverVersionMeta : null;`
   - Relative time refresh while detached:
     - If `!isOnline && effectiveServerMeta !== null`, run a 60 s `setInterval` calling `setNowMs(Date.now())` (cleared on unmount or online transition) so `"last seen Xm ago"` updates without any network traffic.
   - Header rendering directly under the subtitle `<p>` inside the header `<div>`:
     ```tsx
     <div
       data-testid="system-health-versions"
       className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 font-mono text-[11px] text-slate-500 dark:text-slate-400"
     >
       <span data-testid="client-version">
         Client v{effectiveClientVersion} ({effectiveClientBuildHash})
       </span>
       <span aria-hidden="true">·</span>
       <span
         data-testid="server-version"
         title={
           effectiveServerMeta
             ? `${isOnline ? "Observed" : "Last observed"} ${new Date(effectiveServerMeta.observed_at).toLocaleString()}`
             : undefined
         }
       >
         {effectiveServerMeta
           ? isOnline
             ? `Server v${effectiveServerMeta.version}`
             : `Server v${effectiveServerMeta.version} (last seen ${formatVersionObservedAt(effectiveServerMeta.observed_at, nowMs)})`
           : "Server —"}
       </span>
       {versionCompat.kind === "minor_mismatch" && (
         <span
           data-testid="version-mismatch-indicator"
           title={versionCompat.tooltip}
           aria-label={versionCompat.tooltip}
           className="inline-flex items-center rounded bg-amber-100 px-1.5 py-0.5 font-sans text-[11px] font-medium text-amber-800 dark:bg-amber-900/50 dark:text-amber-200"
         >
           Version mismatch
         </span>
       )}
     </div>
     ```
   - Note: `versionCompat = compareClientServerVersion(effectiveClientVersion, effectiveServerMeta?.version)`. When `effectiveServerMeta` is `null`, `versionCompat.kind === "unknown"` and no mismatch indicator renders. When online or detached with a `MAJOR.MINOR` difference (e.g., client `1.0.4` vs server `1.1.0`), the subtle inline amber `Version mismatch` badge + tooltip renders. When versions are equal or differ only in patch (`1.0.4` vs `1.0.5`), no badge renders (`VD-Q2`).

---

## 5. Backend CLI & `/api/v1/health` Contract

### 5.1 CLI `smartrss --version` (`backend/src/smartrss/cli.py`, `VD-Q4`)
Add `from smartrss import __version__` and a root Typer callback:
```python
def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit(code=0)


@app.callback()
def _root_callback(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Print the SmartRSS version and exit.",
    ),
) -> None:
    """SmartRSS server administration and worker CLI."""
```
Behavior guarantees:
- `smartrss --version` and `smartrss -V` print `<smartrss.__version__>\n` to stdout and exit `0`.
- Runs eagerly before any settings loading or DB connection, so it works cleanly inside containers (`docker compose exec api smartrss --version`, `docker compose exec worker smartrss --version`) and on hosts without `.env`.
- `smartrss` with no arguments still prints CLI help (`no_args_is_help=True`) and all existing subcommands (`pair`, `devices`, `worker`, `db`, `feeds`, `llm`, …) remain unchanged.

### 5.2 `/api/v1/health` Contract Verification (`backend/src/smartrss/api/routes/health.py`)
No production code change is needed in `api/routes/health.py` — all four branches already return `HealthResponse(..., version=__version__)`. Add explicit backend tests asserting `resp.json()["version"] == smartrss.__version__` across:
1. `200 OK` (`db="ok"`, `schema_status="ok"`),
2. `503` (`db="ok"`, `schema_status="behind"`),
3. `503` (`db="error"`, `schema_status="error"` when `check_db_health` returns `False`),
4. `503` (`db="error"`, `schema_status="error"` when `schema_checker` returns `status="error"`).

---

## 6. Repository Layout & Planned Documentation Amendments

| File | Planned Change (on implementation, after design approval) |
| :--- | :--- |
| `frontend/vite.config.ts` | Convert to `defineConfig(({ command }) => ...)`; inject `__SMARTRSS_APP_VERSION__` from `package.json`; define `__SMARTRSS_BUILD_HASH__: '"dev"'` in serve; sort `bundle` entries and `replaceAll` `__SMARTRSS_BUILD_HASH__` across all JS chunks (`sw.js` + app chunks) with build-time self-check assertion |
| `frontend/src/vite-env.d.ts` | Declare `__SMARTRSS_APP_VERSION__: string` |
| `frontend/vitest.config.ts` | Define `__SMARTRSS_APP_VERSION__` from `frontend/package.json` |
| `frontend/src/sync/version.ts` | New pure module: `getClientVersion`, `getClientBuildHash`, `sanitizeServerVersion`, `parseMajorMinor`, `compareClientServerVersion`, `formatVersionObservedAt` |
| `frontend/src/sync/probe.ts` | Add `MAX_HEALTH_BODY_BYTES = 8_192`, `readHealthVersion()`, `fetchServerHealthVersion()`, keep `AbortController` timer armed through body read, return `serverVersion: string \| null` on `ProbeOutcome` (`status: "reachable"`) |
| `frontend/src/db/schema.ts` | Add `ServerVersionMeta` interface and add to `ClientMetaValue` union |
| `frontend/src/db/clientMeta.ts` | Add `getServerVersionMeta`, `setServerVersionMeta`, `clearServerVersionMeta` |
| `frontend/src/sync/engine.ts` | Persist/clear `server_version` on probe outcomes (`executeSingleCycle`, `classifyNetworkFailure`); add one-shot `!hasObservedServerVersionThisSession` check; clear on `confirmOriginChange()` / reset flag on `signOutAndClear()` |
| `frontend/src/App.tsx` | Subscribe to `client_meta["server_version"]` via `useLiveQuery` and pass `serverVersionMeta`, `apiOrigin`, and `onServerVersionObserved` to `<SystemHealthView>` |
| `frontend/src/components/health/SystemHealthView.tsx` | Render one-line version display under header title (`VD-Q1`–`VD-Q3`), inline amber `MAJOR.MINOR` mismatch indicator + tooltip, detached `last seen` relative time + 60 s detached tick, and refresh `/api/v1/health` inside `loadAll()` |
| `scripts/check-frontend-coverage.mjs` | Add `src/sync/version.ts` and `src/sync/probe.ts` to `CRITICAL_90` (`>= 90%` lines & branches) |
| `backend/src/smartrss/cli.py` | Add eager `--version` / `-V` callback printing `smartrss.__version__` and exiting `0` (`VD-Q4`) |
| `backend/tests/unit/test_version_cli_and_health.py` | New backend tests for `VD-T09` (CLI `--version`, `-V`, no-args help) and `VD-T10` (`/api/v1/health` version contract across `200` and all three `503` branches) |
| `frontend/src/test/unit/version_display.test.tsx` | New frontend unit tests for `VD-T01`–`VD-T06` (semver/mismatch, `probe.ts` 200/503/malformed/oversized/stalled-body, Dexie `client_meta` & `SyncEngine` online/detached/origin-change, `SystemHealthView` UI & detached ticking) |
| `frontend/src/test/unit/engine_bootstrap_and_restore.test.ts` | Update `probeServerReachability` `toEqual` expectation at line 628 to include `serverVersion: "0.1.0"` |
| `frontend/src/test/e2e/security_and_health.spec.ts` | Extend `1c-T13` (`VD-T07`) to assert `system-health-versions` renders `Client v<pkg.version> (<12-hex>)` matching `sw.js` build hash and `Server v<backend_version>` with no mismatch indicator, and verify `VD-T08` built `dist/` bundle has matching hash in `sw.js` and `assets/main-*.js` with zero unresolved placeholders |
| `docs/design/1c-client-ui-and-offline-shell.md` | Amend build-time constants, `probe.ts`, `client_meta["server_version"]`, and System Health header description |
| `docs/design/1a-backend-ingestion-and-security.md` | Amend §10.2 to document `smartrss --version` / `-V` |
| `.claude/skills/create-release/SKILL.md` | Add post-upgrade verification bullet checking the System Health version line (`Client vX.Y.Z (<hash>) · Server vX.Y.Z`, no mismatch indicator) after `make up` and `make install-client` + **Reload** |
| `CHANGELOG.md` | Add `## Unreleased` entries for version display & `smartrss --version` (no `### Requires minor release` needed; `X.Y.*` compatible) |

---

## 7. Review Checklist Self-Audit & Coverage Gates

| Checklist Item | How This Design Complies |
| :--- | :--- |
| **`S6` (Size caps survive encoding)** | `readHealthVersion()` checks `Content-Length` AND accumulates exact UTF-8 byte length across streamed `Uint8Array` chunks (and `TextEncoder().encode(text).byteLength` on fallback) against `MAX_HEALTH_BODY_BYTES = 8_192`, cancelling the body stream immediately on overflow. |
| **`L3` (Event-loop blocking / timeouts)** | `AbortController` timeout (`3_000 ms`) stays armed across both headers AND body read of `/api/v1/health`; non-`200`/`503` bodies are cancelled without reading; payload cap is 8 KiB. |
| **`B1` (Server-base vs overlay / local-only state)** | `client_meta["server_version"]` is strictly local operational metadata (outside the sync surface, never folded into `items`/`feeds`), automatically cleared on Sign Out (`clearAllLocalData`) and on `confirmOriginChange()`. |
| **`B2` / `B3` (IndexedDB keys & plain-HTTP LAN fallback)** | Stored under existing string-keyed `client_meta` table (no boolean keys, no new `[SecureContext]` APIs). Works identically on `localhost` and plain-HTTP LAN fallback. |
| **`B6` (Sync loop survival)** | `recordObservedServerVersion()` catches any IndexedDB error best-effort, and `readHealthVersion()` catches any body/parse/abort error, so version telemetry can never break `SyncEngine` cycles or misclassify reachability. |
| **`B8` (One-shot UI effects)** | `SystemHealthView`'s detached 60 s relative-time tick cleans up on unmount and whenever online or no cached version exists; `loadAll()` runs only on mount, `windowVal` change, or manual Refresh. |
| **`T1`–`T4` (Tests, gates, docs)** | Every test-matrix row `VD-T01`–`VD-T10` maps to a named test; `src/sync/version.ts` and `src/sync/probe.ts` are added to `CRITICAL_90` (`>= 90%` lines & branches) in `scripts/check-frontend-coverage.mjs`, while existing `src/sync/engine.ts` (`CRITICAL_90`), `src/db/clientMeta.ts` (`CORE_80`), and `src/db/schema.ts` (`CORE_80`) stay above gate; all docs (`1c`, `1a`, `create-release`, `CHANGELOG.md`) are updated in the same commit. |
| **§4.4 Compatibility** | Zero changes to `/api/v1/health` or any authenticated endpoint schema, zero migrations, zero breaking config changes — any `1.0.*` client works with any `1.0.*` server. |

---

## 8. Verification & Test Plan (`VD-T01`–`VD-T10`)

| ID | Layer | What It Proves |
| :--- | :--- | :--- |
| **`VD-T01`** | Frontend unit (`version_display.test.tsx`) | `parseMajorMinor`, `sanitizeServerVersion`, `compareClientServerVersion`, and `formatVersionObservedAt`: equal versions (`1.0.4` vs `1.0.4` → `match`), patch-only difference (`1.0.4` vs `1.0.5` → `match`, no badge), minor difference (`1.0.4` vs `1.1.0` → `minor_mismatch`), major difference (`1.0.4` vs `2.0.0` → `minor_mismatch`), prerelease/leading-`v` forms, null/empty/malformed/oversized/control-char strings (`unknown` / `null`), and relative time buckets (`just now`, `5m ago`, `2h ago`, `3d ago`, invalid/future). |
| **`VD-T02`** | Frontend unit (`version_display.test.tsx`) | `probeServerReachability` & `fetchServerHealthVersion` across: (a) `200 OK` JSON with `version` → `reachable`, `healthOk: true`, `serverVersion: "1.0.4"`; (b) `503` degraded JSON with `version` → `reachable`, `healthOk: false`, `serverVersion: "1.0.5"`; (c) missing `version` field / invalid JSON / non-object JSON / control chars → `reachable` unchanged, `serverVersion: null`; (d) oversized `Content-Length` (> 8 KiB) AND oversized streaming chunk body (> 8 KiB without `Content-Length`) → stream cancelled, `reachable` unchanged, `serverVersion: null`; (e) stalled body exceeding `timeoutMs` → aborted cleanly, `serverVersion: null` without hanging; (f) `404`/`502` HTML error response → body cancelled without parsing, `serverVersion: null`; (g) CORS / `ALLOWED_HOSTS` / offline network failure behavior strictly preserved. |
| **`VD-T03`** | Frontend unit (`version_display.test.tsx`) | Dexie `client_meta["server_version"]` (`getServerVersionMeta`, `setServerVersionMeta`, `clearServerVersionMeta`) & `SyncEngine` integration: (a) fresh pairing (`completePairing` → `bootstrapping` → `online`) observes and persists `server_version` on the first cycle and does NOT re-probe `/api/v1/health` on steady-state online polls; (b) detached sync failure preserves last-known `server_version`; (c) reconnect after server upgrade updates `server_version` + `observed_at` with no reload; (d) `classifyNetworkFailure` on `503` captures upgraded `server_version`; (e) online reachable response with malformed/missing `version` clears `server_version` (degrades to `—`); (f) `confirmOriginChange()` and `signOutAndClear()` clear `server_version`. |
| **`VD-T04`** | Frontend unit (`version_display.test.tsx`) | `SystemHealthView` header rendering: (a) online matching versions (`Client v1.0.4 (test-build) · Server v1.0.4`, no mismatch badge); (b) online patch-only difference (`1.0.4` vs `1.0.5`, **no** mismatch badge, `VD-Q2`); (c) online `MAJOR.MINOR` difference (`1.0.4` vs `1.1.0`, amber `Version mismatch` indicator + tooltip visible); (d) detached with cached version shows `Server v1.0.4 (last seen …)` and ticks relative time after 60 s via fake timers with zero network calls; (e) detached or online with never-seen or wrong-origin `serverVersionMeta` shows `Server —` and no mismatch badge; (f) clicking **Refresh** while online updates `serverVersion` from `/api/v1/health` without page reload. |
| **`VD-T05`** | Frontend unit (`version_display.test.tsx`) | Origin-mismatch safety: when `serverVersionMeta.api_origin !== apiOrigin`, `SystemHealthView` ignores the stale record and displays `Server —`. |
| **`VD-T06`** | Frontend unit (`engine_bootstrap_and_restore.test.ts`) | Existing `1c-T06` probe test updated to verify `serverVersion: "0.1.0"` on reachable responses without breaking any existing reachability assertions. |
| **`VD-T07`** | E2E Playwright (`security_and_health.spec.ts`, `1c-T13`) | Real built frontend (`dist/`) + real FastAPI backend + real PG16: navigates to System Health, asserts `system-health-versions` displays `Client v<package.json version> (<12-char hex>)` and `Server v<backend version>` with no `version-mismatch-indicator`. |
| **`VD-T08`** | Build-artifact check (in `security_and_health.spec.ts` or build test) | Inspects the built `frontend/dist/sw.js` and `frontend/dist/assets/main-*.js`: confirms both contain the exact same 12-char hex build hash, `main-*.js` contains `package.json`'s `version`, and zero literal `__SMARTRSS_BUILD_HASH__` or `__SMARTRSS_APP_VERSION__` tokens remain in `dist/`. |
| **`VD-T09`** | Backend unit (`test_version_cli_and_health.py`) | `CliRunner().invoke(app, ["--version"])` and `["-V"]` exit `0` with stdout exactly matching `smartrss.__version__` (without requiring DB or `.env`); `CliRunner().invoke(app, [])` still prints help. |
| **`VD-T10`** | Backend contract (`test_version_cli_and_health.py`) | `GET /api/v1/health` returns `version == smartrss.__version__` across all four code paths: `200 ok`, `503 schema behind`, `503 db error`, and `503 schema error`. |
