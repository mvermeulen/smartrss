# Component Design: Client & Server Version Display

> **Status:** **Implemented & Approved** *(implementation **Approved** by the project owner 2026-12-21 after implementation review [`VI-01`–`VI-06`, follow-up `VI-02-F1`](../reviews/2026-12-21-version-display-implementation-review.md) was Verified over 2 passes; design **Approved** by the project owner 2026-12-21 after design review [`VR-01`–`VR-09`](../reviews/2026-12-21-version-display-design-review.md) was Verified in 1 pass; implemented on branch `milestone/version-display` 2026-12-21 including implementation notes `N-1` & `N-2`)*
> **Requirements Covered:** `NFR-OPS-01` — observability ([docs/requirements.md](../requirements.md) §5)
> **Amends (upon approval, in the implementation commit):** [`1c-client-ui-and-offline-shell.md`](1c-client-ui-and-offline-shell.md) (Vite build constants, `probe.ts` health version parsing, Dexie `client_meta["server_version"]`, System Health header); [`1a-backend-ingestion-and-security.md`](1a-backend-ingestion-and-security.md) (§10.2 `smartrss --version` CLI flag; `/api/v1/health` wire contract is unchanged)
> **Related ADRs:** [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md) (localhost client origin, Service Worker), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md) (unauthenticated health endpoint, `Host` exemption)
> **Review Record:** [`docs/reviews/2026-12-21-version-display-design-review.md`](../reviews/2026-12-21-version-display-design-review.md) (`VR-01`–`VR-09`)

---

## 1. Problem, Scope & Boundaries

### 1.1 Problem
The SmartRSS UI does not display the running SmartRSS version for either the browser client or the backend server. After running `make up` and/or `make install-client`, the operator cannot verify from the UI:
1. whether the server container is running the new release;
2. whether the client tab has activated the new Service Worker bundle (clicking **Reload** on the `"A new version of SmartRSS is ready"` banner) rather than continuing on a cached older bundle;
3. whether client and server have drifted across a `MAJOR.MINOR` boundary—especially when a server upgrade introduces a contract change that puts an older client into `sync_error`.

Today the operator must shell out (`curl /api/v1/health`, inspect `package.json`, or inspect `git log`). There is also no `smartrss --version` CLI option to confirm the image version inside `api`/`worker` containers.

### 1.2 Current State (as of `v1.0.4`, `9d523e1`)

| Side | Source of Truth | Current Behavior |
| :--- | :--- | :--- |
| Server HTTP | `backend/src/smartrss/__init__.py` → `__version__` | Returned as `HealthResponse.version` by unauthenticated `GET /api/v1/health` (`api/routes/health.py`) on **all four** response paths: `200 ok`, `503 schema behind`, `503 db error`, and `503 schema error`. Existing tests check `db` and `schema_status` but do not assert `version == __version__`. |
| Server CLI | `backend/src/smartrss/cli.py` | `app = typer.Typer(name="smartrss", no_args_is_help=True)` has no `@app.callback()` and no `--version` flag; importing `cli.py` does not load `.env` or settings (`smartrss --help` exits `0` under `env -i`). |
| Client Build | `frontend/package.json` → `"version"` and `vite.config.ts` build hash | `package.json` `"version"` is not injected. `smartrssSwManifestPlugin()` computes a 12-char SHA-256 `__SMARTRSS_BUILD_HASH__` in `generateBundle()`, but currently replaces it **only** inside `bundle["sw.js"]` (not in `assets/main-*.js`) and skips `vite dev` (`apply: "build"`). |
| Client Probe & UI | `frontend/src/sync/probe.ts`, `engine.ts`, `SystemHealthView.tsx` | `probeServerReachability()` already `GET`s `/api/v1/health`, but only reads `healthRes.ok` and cancels the body. `timedFetch()` clears its `AbortController` timer as soon as headers arrive. `SyncEngine` probes only in `detached` / `misconfigured`, and `SystemHealthView` gates `loadAll()` / Refresh on `isOnline` (`online \|\| syncing` only). Nothing persists or renders client/server versions. |

### 1.3 In Scope
1. **Build-time client version & shared build hash (`VD-D01`, `VR-07`)**: Inject `frontend/package.json` `"version"` as `__SMARTRSS_APP_VERSION__` (dev, build, and tests) and inject the exact same 12-char `__SMARTRSS_BUILD_HASH__` into both `sw.js` and all app JS chunks during `vite build` (with `"dev"` fallback in `vite dev`), failing the build loudly if injection misses. Sorting `Object.entries(bundle)` makes `buildHash` strictly deterministic and changes the computed SW `CACHE_NAME` once on upgrade (triggering the normal `"A new version of SmartRSS is ready"` banner, `VR-07`).
2. **Bounded, streaming, tagged `/api/v1/health` version parsing (`VD-D02`, `VR-03`, `VR-06`)**: Parse `version` from `200` and `503` `/api/v1/health` responses inside `probe.ts` via `ReadableStreamDefaultReader` with a strict 8 KiB byte cap, `AbortController` timeout covering both headers and body read, tagged `HealthVersionResult` (`version` | `no_version` | `unreadable`), and zero impact on `reachable` / `detached` / `misconfigured` classification.
3. **Local-only Dexie persistence (`VD-D03`, `VR-01`, `VR-03`, `VR-09`)**: Store `{ version, observed_at, api_origin, last_attempt_ok, last_attempt_at }` under Dexie `client_meta["server_version"]` (zero Dexie schema bump, zero sync-surface change), reactive via `useLiveQuery`, updated everywhere through one unified `applyHealthVersionResult()` helper: cleared **only** on `no_version`, Sign Out, or `confirmOriginChange()`, and preserved (with `last_attempt_ok: false`) on `unreadable` or network failure.
4. **Sync-state-independent freshness without extra steady-state polling (`VD-D04`, `VR-01`, `VR-02`, `VR-04`)**:
   - In `SyncEngine`: reuse `probeServerReachability` on `detached` / `misconfigured`; run health-only `fetchServerHealthVersion` (never `/devices`, never altering sync control flow) once per session when `!hasObservedServerVersionThisSession` (`VR-04`), immediately upon entering `sync_error` or `auth_revoked`, and once per 60 s retry cycle while in `sync_error` (`VR-01`).
   - In `SystemHealthView`: refresh `fetchServerHealthVersion` whenever `apiOrigin` is known (paired)—regardless of `isOnline` (`VR-01`)—on mount, manual **Refresh** click (usable even in `sync_error`/`auth_revoked`), `document` `visibilitychange` → visible, and the existing 60 s `DW-06` running-row refresh tick (`VR-02`).
5. **System Health header display (`VD-Q1`–`VD-Q3`, `VR-01`, `VR-02`)**: Render one compact version line directly beneath the System Health page title (`Client v1.0.4 (a1b2c3d4e5f6) · Server v1.0.4`) with:
   - inline amber `MAJOR.MINOR` mismatch badge + tooltip only when `MAJOR.MINOR` differs (`VD-Q2`);
   - `(last seen <relative>)` whenever the most recent `/health` attempt failed (`!last_attempt_ok`, `VR-01`), or `(checked <relative>)` when the last successful check is stale (`>= 5 min`, `VR-02`), or `Server —` when never observed / `no_version`.
6. **Backend CLI `smartrss --version` (`VD-Q4`) & `/api/v1/health` contract tests**: Add eager `--version` / `-V` callback on the root Typer `app` printing `smartrss.__version__` and exiting `0`; add backend contract tests covering all four `/api/v1/health` branches.
7. **Docs**: Amend `1c`, `1a` §10.2, and `CHANGELOG.md` `## Unreleased` in the implementation commit (note: `.claude/skills/create-release/SKILL.md` is reviewer/release-manager-owned and updated by Claude Code after implementation approval, `VR-05`).

### 1.4 Explicitly Out of Scope
- **No database migration** and **no Dexie schema version bump** (reuses existing `client_meta` table).
- **No `/api/v1/health` or `/api/v1/system/health` wire contract change** (100% compatible across all `X.Y.*` client/server pairs under [development-process.md §4.4](../development-process.md#44-versioning--clientserver-compatibility); does **not** require a minor release).
- **No sync blocking or refusal on version mismatch** (compatibility is governed by the schema-version guard and sync protocol).
- **No auto-updating** of client or server, and **no git SHA** on either side (`VD-Q3`).
- **No global footer, TopBar, AlertStrip, or Settings/About version UI** (`VD-Q1`, `VD-Q2`).
- **No enforcement of §4.4 in code** (remains a process/review rule).
- **No editing `.claude/skills/*`** in the implementation commit (`VR-05`).

---

## 2. Owner Decisions & Detailed Design Decisions

### 2.1 Owner Decisions (`2026-12-21`)

| ID | Question | Decision |
| :--- | :--- | :--- |
| **`VD-Q1`** | Where should the versions appear? | **System Health view header only**: one line under the page title, e.g. `Client v1.0.4 (a1b2c3d4e5f6) · Server v1.0.4`. No global footer and no Settings/About section. |
| **`VD-Q2`** | What counts as a mismatch, and how loudly is it flagged? | **`MAJOR.MINOR` only, inline**: an amber marker + tooltip next to the versions when client and server differ in `MAJOR.MINOR`. Patch-only differences (`1.0.4` vs `1.0.5`) show no indicator. Nothing in `AlertStrip`. Backed by [development-process.md §4.4](../development-process.md#44-versioning--clientserver-compatibility). |
| **`VD-Q3`** | Show a build hash and/or git commit as well? | **Client build hash only**: show the existing 12-char `__SMARTRSS_BUILD_HASH__` next to the client version. No git SHA on either side. |
| **`VD-Q4`** | Add a CLI version command? | **Yes**: `smartrss --version` prints `smartrss.__version__` and exits `0` (working inside containers, e.g. `docker compose exec api smartrss --version`). |
| **`VD-Q5`** *(confirmed by the project owner 2026-12-21, design review Q1)* | Freshness & age-qualifier policy (`VR-01` / `VR-02`) | **Confirmed:** refresh `/api/v1/health` whenever reachable regardless of sync state (`online`, `syncing`, `sync_error`, `auth_revoked`, `detached` recovery); show `(last seen …)` when the most recent health check failed and `(checked …)` when the last successful check is `>= 5 min` old (unqualified when checked within 5 min). |

### 2.2 Detailed Design Decisions (`VD-D01`–`VD-D08`)

| ID | Decision Area | Chosen Approach | Rationale |
| :--- | :--- | :--- | :--- |
| **`VD-D01`** | **Build-time `__SMARTRSS_APP_VERSION__` & shared `__SMARTRSS_BUILD_HASH__` (`VR-07`)** | Convert `frontend/vite.config.ts` to `defineConfig(({ command }) => ...)`. Inject `__SMARTRSS_APP_VERSION__` from `frontend/package.json` via Vite `define` in both `serve` and `build`. For `__SMARTRSS_BUILD_HASH__`: define `"dev"` in `serve` mode; in `build` mode leave it undefined for Vite's pre-bundle `define` and have `smartrssSwManifestPlugin().generateBundle()` sort `Object.entries(bundle)` by `fileName`, compute the 12-char SHA-256 hash before replacement (zero circularity), and run `replaceAll("__SMARTRSS_BUILD_HASH__", JSON.stringify(buildHash))` across **every** JS chunk (`sw.js` and `assets/*.js`). Throw a build error if `sw.js` or at least one non-SW chunk does not receive the replacement. | Eliminates three build hazards: (1) `smartrssSwManifestPlugin` currently patches only `sw.js`; (2) `vite dev` skips `apply: "build"` plugins and needs `"dev"`; (3) replacing across all chunks after hashing guarantees `sw.js` (`CACHE_NAME`) and the displayed client hash are **identical** and stay on the old build until **Reload** activates the new SW. Sorting bundle entries changes `CACHE_NAME` once on upgrade (`VR-07`, noted in `CHANGELOG.md`). |
| **`VD-D02`** | **Bounded, streaming, tagged `/api/v1/health` body read (`S6`, `L3`, `VR-03`, `VR-06`)** | Extract `fetchServerHealthVersion(apiOrigin, fetchImpl, timeoutMs)` and `readHealthVersion(res, maxBytes = 8_192)` in `src/sync/probe.ts`, reused by Step 1 of `probeServerReachability`. Return a tagged `HealthVersionResult`: `{ kind: "version", value }` \| `{ kind: "no_version" }` \| `{ kind: "unreadable" }`. Keep one `AbortController` timeout armed across **both** headers and body read. Parse JSON only on HTTP `200` and `503` (immediately cancel other statuses → `unreadable`). Enforce `MAX_HEALTH_BODY_BYTES = 8_192` via both `Content-Length` pre-check and `ReadableStreamDefaultReader` byte accumulation—**no `.text()` fallback** (`body === null` → `unreadable`, `VR-06`). Validate `version` as trimmed printable ASCII `1..64` chars (`/^[\x21-\x7e]{1,64}$/`). | Prevents stalled/oversized proxy bodies from hanging the probe or blocking the event loop (`S6`, `L3`), distinguishes an explicit missing/invalid `version` field (`no_version`) from transient body-read/timeout/oversize failures (`unreadable`, `VR-03`), eliminates untested `.text()` dead code (`VR-06`), and never alters `reachable` / `detached` / `misconfigured` or `healthOk` classification. |
| **`VD-D03`** | **Local Dexie persistence & single unified updater (`B1`, `VR-01`, `VR-03`, `VR-09`, `N-1`, `VI-01`)** | Store `ServerVersionMeta { version, observed_at, api_origin, last_attempt_ok, last_attempt_at }` under `db.client_meta` key `"server_version"` (new `ClientMetaValue` union member in `src/db/schema.ts`), where `last_attempt_at` records the ISO-8601 start time of the most recent `/api/v1/health` attempt (`attemptStartedAtMs`). Route **every** writer (`SyncEngine` and `SystemHealthView`) through one transactional helper `applyHealthVersionResult(db, apiOrigin, result, nowMs, attemptStartedAtMs)` in `src/db/clientMeta.ts` (`db.transaction("rw", db.client_meta, ...)`): ignore stale out-of-order completions when `existing.api_origin === apiOrigin`, the stored `last_attempt_at` is plausible (`<= nowMs + MAX_FUTURE_CLOCK_SKEW_MS`, 5 s slack so a skewed future clock never blocks later writes, `VI-01`), and `existingAttemptMs > attemptStartedAtMs`; otherwise (1) `version` → upsert with `last_attempt_ok: true`, `observed_at: nowIso`, `last_attempt_at: attemptIso`; (2) `no_version` → delete key (degrades to `Server —`); (3) `unreadable` → preserve existing `version` and `observed_at` for matching `api_origin`, updating only `last_attempt_ok: false, last_attempt_at: attemptIso` (no-op if no row exists). | Zero Dexie migration, zero sync-surface impact, wiped automatically on Sign Out (`clearAllLocalData`) and explicitly on `confirmOriginChange()`, origin-matched on read, reactive across tabs via `useLiveQuery`, race-free under concurrent `SyncEngine` + `SystemHealthView` probes (`N-1`), immune to backward clock steps (`VI-01`), and consistent across every call site (`VR-03`, `VR-09`). |
| **`VD-D04`** | **Sync-state-independent freshness without extra steady-state polling (`VR-01`, `VR-02`, `VR-04`, `VI-02`)** | **Per-cycle invariant (`VI-02`)**: each sync cycle performs **at most one** health-only observation (`observedHealthThisCycle` + `observeHealthVersionOnce()`), and any cycle starting or ending in `sync_error` / `auth_revoked` performs **exactly one**. (1) **`SyncEngine` `detached` / `misconfigured`**: runs full `probeServerReachability` unchanged, marks `observedHealthThisCycle = true`, and applies `probe.healthVersion` when reachable (or `{ kind: "unreadable" }` when detached). (2) **`SyncEngine` one-shot initial observation (`VR-04`)**: when `!hasObservedServerVersionThisSession` in other states (e.g., fresh pairing `bootstrapping` or already `online`), calls `observeHealthVersionOnce()` (health-only, never `/devices` → no 401 access-log noise, never alters sync control flow). (3) **`SyncEngine` `sync_error` / `auth_revoked` (`VR-01`, `VI-02`)**: calls `observeHealthVersionOnce()` on bootstrap `sync_error`/`auth_revoked`, push/pull `sync_error`/`auth_revoked`, unexpected `tryRunLockedCycle` `catch`, and at the end of a cycle that started in `sync_error` and recovered to `online` (plus startup `catch` when paired). (4) **`SyncEngine.classifyNetworkFailure`**: runs on transport errors (`ApiNetworkError`) only, calling `probeServerReachability` and applying `probe.healthVersion` (or `unreadable`) through `applyHealthVersionResult`. (5) **`SystemHealthView` (`VR-01`, `VR-02`)**: runs `fetchServerHealthVersion` whenever `apiOrigin` is non-empty (regardless of `isOnline`) on mount, manual **Refresh** click (button stays enabled when `apiOrigin` is known), `document` `visibilitychange` → visible, and the existing 60 s `DW-06` running-row refresh tick. | Guarantees a breaking server upgrade (`sync_error`), recovery from `sync_error`, and a silent `make up` while System Health stays open (`VR-01`, `VR-02`) all refresh cleanly without reload or duplicate `/health` calls (`VI-02`), keeps first-cycle control flow and `/devices` logs clean (`VR-04`), and adds zero new background poll timers in steady-state `online` operation. |
| **`VD-D05`** | **Pure `MAJOR.MINOR` semver comparison & relative time formatting (`VI-01`)** | Pure helpers in `frontend/src/sync/version.ts`: `getClientVersion()`, `getClientBuildHash()`, `sanitizeServerVersion()`, `parseMajorMinor()`, `compareClientServerVersion()`, `isVersionObservationStale()`, `formatVersionObservedAt()`, `STALE_VERSION_AGE_MS = 300_000`, and `MAX_FUTURE_CLOCK_SKEW_MS = 5_000`. Match `/^v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][\x21-\x7e]+)?$/i` with safe-integer checks. Return `minor_mismatch` **only** when both versions parse and `major` or `minor` differs; `match` for equal or patch-only differences (`VD-Q2`); `unknown` when server version is absent or either side is unparseable. `isVersionObservationStale()` returns `true` for invalid timestamps, timestamps `>= 5 min` old, or timestamps `> 5 s` in the future (`VI-01`); `formatVersionObservedAt()` returns `"—"` for invalid or `> 5 s` future timestamps. | Single pure module shared by `probe.ts`, `clientMeta.ts`, `SystemHealthView.tsx`, and unit tests; directly implements `VD-Q2` and [development-process.md §4.4](../development-process.md#44-versioning--clientserver-compatibility) while preventing future-skewed timestamps from appearing fresh. |
| **`VD-D06`** | **System Health header layout & staleness indicator (`VD-Q1`–`VD-Q3`, `VR-01`, `VR-02`, `VI-01`)** | Render one compact line (`data-testid="system-health-versions"`) directly under the System Health `<h1>` / subtitle: `Client v<ver> (<hash>) · Server <serverDisplay>` plus optional inline amber pill `Version mismatch` (`title={compat.tooltip}`) when `compat.kind === "minor_mismatch"`. `serverDisplay` depends on `effectiveServerMeta.last_attempt_ok` and `isVersionObservationStale(observed_at, nowMs)` (not `isOnline`): `Server —` if null; `Server v<ver> (last seen <rel>)` if `!last_attempt_ok`; `Server v<ver> (checked <rel>)` if `last_attempt_ok` and stale (age `>= 5 min` or future-skewed `> 5 s`, yielding `(checked —)`); `Server v<ver>` if `last_attempt_ok` and fresh. Tick `nowMs` every 60 s while `effectiveServerMeta !== null` (zero network traffic). Render all values strictly as React text nodes. | Strictly honors `VD-Q1` (System Health header only), `VD-Q2` (inline amber + tooltip, nothing in `AlertStrip`), and `VD-Q3` (client build hash only), while never presenting a stale or future-skewed version as freshly verified (`VR-01`, `VR-02`, `VI-01`). |
| **`VD-D07`** | **Backend `smartrss --version` / `-V` & `/api/v1/health` contract tests (`VD-Q4`)** | Add an eager `@app.callback()` option `--version` / `-V` on the root Typer `app` in `backend/src/smartrss/cli.py` that echoes `smartrss.__version__` and raises `typer.Exit(code=0)` without loading env/DB. Add backend tests verifying `--version`, `-V`, no-args help preservation, and all 4 `/api/v1/health` response branches (`200 ok`, `503 behind`, `503 db error`, `503 schema error`) return `version == smartrss.__version__`. | Satisfies `VD-Q4` cleanly inside Docker containers even under `env -i` / without `.env`, and locks down the `/api/v1/health` version contract across every error path. |
| **`VD-D08`** | **Enforced frontend coverage gates (`T3`)** | Add `src/sync/version.ts` and `src/sync/probe.ts` to `CRITICAL_90` (`>= 90%` lines & branches) in `scripts/check-frontend-coverage.mjs`. | Both modules sit under `src/sync/` (already collected by `vitest.config.ts`) and enforce `>= 90%` line & branch coverage in `make check`. |

---

## 3. Architecture & Data Flow

```mermaid
flowchart LR
    PKG["frontend/package.json<br/>(version)"] -->|Vite define| APP["App Bundle<br/>__SMARTRSS_APP_VERSION__"]
    BUNDLE["Vite generateBundle<br/>(sorted chunks/assets)"] -->|sha256[:12] replaceAll| SW["dist/sw.js<br/>CACHE_NAME"]
    BUNDLE -->|same sha256[:12] replaceAll| APP2["dist/assets/main-*.js<br/>__SMARTRSS_BUILD_HASH__"]

    HEALTH["GET /api/v1/health<br/>(200 & 503, unauthenticated)"] -->|bounded <=8 KiB stream<br/>under AbortController| PROBE["probe.ts<br/>fetchServerHealthVersion /<br/>probeServerReachability<br/>-> HealthVersionResult"]
    PROBE -->|SyncEngine: detached/misconf,<br/>1st-cycle health-only, sync_error,<br/>auth_revoked, classifyNetworkFailure| APPLY["applyHealthVersionResult()"]
    PROBE -->|SystemHealthView: mount, Refresh,<br/>visibilitychange, DW-06 60s tick<br/>(regardless of isOnline)| APPLY
    APPLY --> META["Dexie client_meta['server_version']<br/>{version, observed_at, api_origin,<br/>last_attempt_ok, last_attempt_at}"]

    META -->|useLiveQuery reactive| UI["SystemHealthView Header<br/>Client vX.Y.Z (hash) · Server vX.Y.Z"]
    APP --> UI
    APP2 --> UI
    UI -->|compareClientServerVersion<br/>MAJOR.MINOR only| BADGE["Inline Amber Badge + Tooltip<br/>(only on MAJOR.MINOR diff)"]
```

### 3.1 Upgrade, Breaking-Upgrade & Detached Sequences
1. **Normal state**: Client tab runs `1.0.4 (aaaa1111bbbb)`, server runs `1.0.4`. System Health header displays `Client v1.0.4 (aaaa1111bbbb) · Server v1.0.4` (no badge; switches to `Server v1.0.4 (checked 5m ago)` if left unrefreshed for 5+ min).
2. **Patch server upgrade (`make up` to `1.0.5`)**:
   - On tab refocus (`visibilitychange`), DW-06 60 s tick, clicking **Refresh**, or next detach recovery, `fetchServerHealthVersion` reads `version: "1.0.5"` and updates `client_meta["server_version"]`.
   - System Health header updates live with **no page reload** to `Client v1.0.4 (aaaa1111bbbb) · Server v1.0.5`. Because `MAJOR.MINOR` (`1.0` vs `1.0`) matches, **no** mismatch badge appears (`VD-Q2`).
3. **Breaking minor server upgrade (`make up` to `1.1.0`)**:
   - Even if the `1.0.4` client hits HTTP `422` on `/sync/push` and transitions to `sync_error` (`isOnline === false`), `SyncEngine` immediately runs `fetchServerHealthVersion` (and re-runs it once per 60 s `sync_error` cycle) AND `SystemHealthView` refreshes `/health` on mount / **Refresh** / `visibilitychange` regardless of `isOnline` (`VR-01`).
   - `client_meta["server_version"]` updates to `{ version: "1.1.0", last_attempt_ok: true, ... }`, and System Health immediately renders `Client v1.0.4 (aaaa1111bbbb) · Server v1.1.0 [Version mismatch]` with an explanatory tooltip.
4. **Client upgrade (`make install-client` to `1.1.0`, build hash `cccc2222dddd`)**:
   - While the old Service Worker still controls the open tab, the tab continues running the cached `1.0.4` bundle and displaying `Client v1.0.4 (aaaa1111bbbb)` alongside the `"A new version of SmartRSS is ready"` banner.
   - Once the user clicks **Reload**, the new Service Worker activates and loads the new bundle; System Health displays `Client v1.1.0 (cccc2222dddd) · Server v1.1.0` and the mismatch badge clears.
5. **Detached (offline / `/health` unreachable or body unreadable)**:
   - Client version (`Client v1.1.0 (cccc2222dddd)`) always displays.
   - `applyHealthVersionResult` receives `{ kind: "unreadable" }`, preserving `version` and `observed_at` while setting `last_attempt_ok: false`. System Health displays `Server v1.1.0 (last seen 4m ago)` (or `Server —` if never observed on this origin).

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
       - Iterate `Object.entries(bundle).sort(([a], [b]) => a.localeCompare(b))` to compute `precache` and `hash` (skipping `sw.js` and `*.map`), producing 12-char lowercase hex `buildHash = hash.digest("hex").slice(0, 12)`. *(Note `VR-07`: sorting entries makes the hash strictly deterministic and changes `CACHE_NAME` once on upgrade, triggering the normal SW update banner.)*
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
export const STALE_VERSION_AGE_MS = 5 * 60 * 1_000;
export const MAX_FUTURE_CLOCK_SKEW_MS = 5_000;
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
```

### 4.3 Bounded, Streaming, Tagged Health Probe (`frontend/src/sync/probe.ts`, `VR-03`, `VR-06`)

Constants & types:
```ts
export const MAX_HEALTH_BODY_BYTES = 8_192;

export type HealthVersionResult =
  | { kind: "version"; value: string }
  | { kind: "no_version" }
  | { kind: "unreadable" };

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
```

Exact classification table for `readHealthVersion(res: Response, maxBytes = MAX_HEALTH_BODY_BYTES): Promise<HealthVersionResult>`:

| Condition on `GET /api/v1/health` response | Returned `HealthVersionResult` | Effect in `applyHealthVersionResult()` |
| :--- | :--- | :--- |
| HTTP `200` or `503`, valid JSON object, `sanitizeServerVersion(obj.version)` non-null | `{ kind: "version", value }` | Upsert `client_meta["server_version"]` with `last_attempt_ok: true` |
| HTTP `200` or `503`, valid JSON (object or non-object) with missing, empty, or invalid `version` | `{ kind: "no_version" }` | Delete `client_meta["server_version"]` → UI degrades to `Server —` |
| HTTP status other than `200` / `503` (e.g. `404`, `502` HTML proxy page) | `{ kind: "unreadable" }` *(body cancelled immediately)* | Preserve existing `version` & `observed_at`, set `last_attempt_ok: false` |
| `Content-Length > 8_192`, or streamed bytes `> 8_192` | `{ kind: "unreadable" }` *(stream cancelled immediately)* | Preserve existing `version` & `observed_at`, set `last_attempt_ok: false` |
| `res.body === null` (or missing `getReader`), invalid/truncated JSON, body-read timeout/abort, or transport error | `{ kind: "unreadable" }` *(no `.text()` fallback, `VR-06`)* | Preserve existing `version` & `observed_at`, set `last_attempt_ok: false` |

Key implementation rules:
1. **Stream-only bounded read (`VR-06`)**:
   - Check `res.status === 200 || res.status === 503`; otherwise cancel `res.body` and return `{ kind: "unreadable" }`.
   - Check `Content-Length` header; if finite integer `> maxBytes`, cancel `res.body` and return `{ kind: "unreadable" }`.
   - If `!res.body || typeof res.body.getReader !== "function"`, return `{ kind: "unreadable" }` (no `.text()` fallback; every production browser and Node/Undici `Response` provides a `ReadableStream`).
   - Read chunks via `reader = res.body.getReader()`, accumulating `totalBytes += chunk.byteLength`. If `totalBytes > maxBytes`, call `await reader.cancel().catch(() => undefined)` and return `{ kind: "unreadable" }`. Always call `reader.releaseLock()` in `finally`.
   - Decode concatenated `Uint8Array(totalBytes)` with `new TextDecoder("utf-8").decode(buf)` and `JSON.parse(text)`. If `JSON.parse` throws, return `{ kind: "unreadable" }`.
   - If parsed JSON is a plain object (`typeof parsed === "object" && parsed !== null && !Array.isArray(parsed)`), check `sanitizeServerVersion((parsed as Record<string, unknown>).version)`: non-null → `{ kind: "version", value }`; null → `{ kind: "no_version" }`. Non-object JSON → `{ kind: "no_version" }`.
   - Catch any stream/abort error and return `{ kind: "unreadable" }`.
2. **Single `AbortController` covering headers + body read (`fetchServerHealthVersion`)**:
   - Creates `controller = new AbortController()` and `timer = setTimeout(() => controller.abort(), timeoutMs)`.
   - Inside `try`: awaits `doFetch(healthUrl, { method: "GET", headers: { Accept: "application/json" }, credentials: "omit", cache: "no-store", signal: controller.signal })`, then awaits `readHealthVersion(healthRes)` **while `timer` is still armed**.
   - Clears `timer` in `finally`.
   - For `probeServerReachability` Step 1, transport/abort errors before headers propagate into the existing `detached` vs CORS `no-cors` fallback; for standalone `fetchServerHealthVersion()`, transport/abort errors are caught and return `{ reachable: false, healthOk: false, healthVersion: { kind: "unreadable" } }`.
3. **`probeServerReachability()`**:
   - Uses the shared Step 1 fetch + `readHealthVersion` helper, then runs Step 2 (`GET /api/v1/devices`) unchanged, returning `{ status: "reachable", healthOk, healthVersion }` on reachable paths.

### 4.4 Dexie `client_meta` Storage & `SyncEngine` Integration (`VR-01`, `VR-03`, `VR-04`, `VR-09`)

1. **`frontend/src/db/schema.ts`**:
   - Add `ServerVersionMeta`:
     ```ts
     export interface ServerVersionMeta {
       version: string;
       observed_at: string;      // ISO-8601 UTC when `version` was last confirmed
       api_origin: string;       // paired server origin
       last_attempt_ok: boolean; // true iff most recent /api/v1/health attempt confirmed a version
       last_attempt_at: string;  // ISO-8601 UTC start time (`attemptStartedAtMs`) of the most recent attempt
     }
     ```
   - Include `ServerVersionMeta` in `ClientMetaValue`. No Dexie `.version(3)` migration needed.
2. **`frontend/src/db/clientMeta.ts`**:
   - Add `getServerVersionMeta(db)`, `setServerVersionMeta(db, meta)`, `clearServerVersionMeta(db)`, and the **single unified transactional persistence helper** (`VR-03`, `VR-09`, `N-1`, `VI-01`, `VI-04`):
     ```ts
     export async function applyHealthVersionResult(
       db: SmartRSSDB,
       apiOrigin: string,
       result: HealthVersionResult,
       nowMs = Date.now(),
       attemptStartedAtMs = nowMs,
     ): Promise<void> {
       const nowIso = new Date(nowMs).toISOString();
       const attemptIso = new Date(attemptStartedAtMs).toISOString();
       await db.transaction("rw", db.client_meta, async () => {
         const existing = await getServerVersionMeta(db);
         if (existing && existing.api_origin === apiOrigin) {
           const existingAttemptMs = Date.parse(existing.last_attempt_at);
           // VI-01: Never let a future-skewed timestamp suppress newer updates
           const storedTimestampIsPlausible =
             !Number.isNaN(existingAttemptMs) &&
             existingAttemptMs <= nowMs + MAX_FUTURE_CLOCK_SKEW_MS;
           if (storedTimestampIsPlausible && existingAttemptMs > attemptStartedAtMs) {
             return;
           }
         }
         if (result.kind === "version") {
           await setServerVersionMeta(db, {
             version: result.value,
             observed_at: nowIso,
             api_origin: apiOrigin,
             last_attempt_ok: true,
             last_attempt_at: attemptIso,
           });
           return;
         }
         if (result.kind === "no_version") {
           await clearServerVersionMeta(db);
           return;
         }
         // result.kind === "unreadable": preserve cached version & observed_at, mark last attempt failed
         if (existing && existing.api_origin === apiOrigin) {
           await setServerVersionMeta(db, {
             ...existing,
             last_attempt_ok: false,
             last_attempt_at: attemptIso,
           });
         }
       });
     }
     ```
   - `getServerVersionMeta(db)` validates shape defensively (`version`, `observed_at`, `api_origin` strings; defaults missing `last_attempt_ok` to `true` and missing `last_attempt_at` to `observed_at` for forward/backward tolerance).
3. **`frontend/src/sync/engine.ts`**:
   - Add private fields `private hasObservedServerVersionThisSession = false;` and `private observedHealthThisCycle = false;`.
   - Add best-effort wrappers enforcing at most one health-only observation per cycle (`VI-02`):
     ```ts
     private async recordHealthVersion(
       apiOrigin: string,
       result: HealthVersionResult,
       attemptStartedAtMs: number,
     ): Promise<void> {
       try {
         await applyHealthVersionResult(this.db, apiOrigin, result, this.now(), attemptStartedAtMs);
       } catch {
         // Local observability metadata is best-effort; never fail a sync cycle (B6).
       }
     }

     private async observeHealthVersionOnly(apiOrigin: string): Promise<void> {
       const startedAt = this.now();
       const res = await fetchServerHealthVersion(apiOrigin, this.fetchImpl);
       await this.recordHealthVersion(apiOrigin, res.healthVersion, startedAt);
     }

     private async observeHealthVersionOnce(apiOrigin: string): Promise<void> {
       if (this.observedHealthThisCycle) {
         return;
       }
       this.observedHealthThisCycle = true;
       this.hasObservedServerVersionThisSession = true;
       await this.observeHealthVersionOnly(apiOrigin);
     }
     ```
   - In `executeSingleCycle()` (and `tryRunLockedCycle` unexpected `catch`):
     1. Reset `this.observedHealthThisCycle = false;` and capture `const startedInSyncError = this.snapshot.connectionState === "sync_error";`.
     2. **Existing reachability probe (`detached` / `misconfigured` only — unchanged control flow, `VR-04`)**: sets `this.observedHealthThisCycle = true;` after `probeServerReachability()`, records `{ kind: "unreadable" }` on `detached`, and records `probe.healthVersion` (with `hasObservedServerVersionThisSession = true`) on `reachable`.
     3. **One-shot first-session observation (`else if (!this.hasObservedServerVersionThisSession)`)**: calls `await this.observeHealthVersionOnce(auth.api_origin)` (zero `/devices` 401 noise, never alters sync control flow, `VR-04`).
     4. **Single observation on error or `sync_error` recovery (`VR-01`, `VI-02`)**: call `await this.observeHealthVersionOnce(auth.api_origin)` when bootstrap returns `false` in `sync_error`/`auth_revoked`, when `pushOutcome.status` or `pullRes` is `"sync_error"` / `"auth_revoked"`, in `tryRunLockedCycle`'s unexpected `catch` (non-`SyncLockLostError`), and at the end of `executeSingleCycle()` when `startedInSyncError` succeeds to `online`. (Startup `catch` in `start()` calls `observeHealthVersionOnly(auth.api_origin)` when paired.) Because `observeHealthVersionOnce()` short-circuits when `observedHealthThisCycle` is already `true`, every cycle issues **at most one** `/health` fetch and every `sync_error` / `auth_revoked` cycle issues **exactly one**.
   - In `classifyNetworkFailure(apiOrigin)` (transport errors `ApiNetworkError` only, `VR-01`, `VR-09`):
     - Calls `probeServerReachability(apiOrigin, this.fetchImpl)`.
     - If `probe.status === "reachable"`: `await this.recordHealthVersion(apiOrigin, probe.healthVersion)`.
     - If `probe.status === "detached"`: `await this.recordHealthVersion(apiOrigin, { kind: "unreadable" })`.
   - In `confirmOriginChange()` and `signOutAndClear()`:
     - `confirmOriginChange()`: call `await clearServerVersionMeta(this.db)` and reset `this.hasObservedServerVersionThisSession = false`.
     - `signOutAndClear()`: `clearAllLocalData(this.db)` already clears `db.client_meta`; also reset `this.hasObservedServerVersionThisSession = false`.

### 4.5 System Health Header UI (`frontend/src/components/health/SystemHealthView.tsx` & `App.tsx`, `VR-01`, `VR-02`)

1. **`App.tsx`**:
   - Subscribe reactively via `useLiveQuery`:
     ```ts
     const serverVersionRow = useLiveQuery(() => db.client_meta.get("server_version"), [db]);
     const serverVersionMeta =
       (serverVersionRow?.value as ServerVersionMeta | null | undefined) ?? null;
     ```
   - Pass to `<SystemHealthView>` using one shared `const healthApiOrigin = authMeta?.api_origin ?? engineSnap.runtimeConfig.api_origin;` (`N-2`):
     - `serverVersionMeta={serverVersionMeta}`
     - `apiOrigin={healthApiOrigin}`
     - `onHealthVersionResult={(result, attemptStartedAtMs) => applyHealthVersionResult(db, healthApiOrigin, result, Date.now(), attemptStartedAtMs).catch(() => undefined)}` (wrapped in `useCallback`)
2. **`SystemHealthView.tsx`**:
   - Optional props (defaulting cleanly for existing callers/tests):
     - `serverVersionMeta?: ServerVersionMeta | null`
     - `apiOrigin?: string`
     - `onHealthVersionResult?: (result: HealthVersionResult, attemptStartedAtMs: number) => void | Promise<void>`
     - `clientVersion?: string` (defaults to `getClientVersion()`)
     - `clientBuildHash?: string` (defaults to `getClientBuildHash()`)
     - `fetchImpl?: typeof fetch` (optional, for clean unit-test injection)
   - Dedicated in-flight-guarded `refreshServerVersion()` callback (`versionRefreshInFlightRef`):
     - Runs whenever `Boolean(apiOrigin && onHealthVersionResult)` — **independent of `isOnline`** (`VR-01`)!
     - Captures `startedAt = Date.now()`, calls `fetchServerHealthVersion(apiOrigin, fetchImpl)`, and forwards `(res.healthVersion, startedAt)` to `onHealthVersionResult`.
     - Triggered on:
       1. View mount (`useEffect` on `[refreshServerVersion]`),
       2. Manual **Refresh** button click (the button is disabled only when `loading || (!isOnline && !apiOrigin)`: when `isOnline`, it runs both `loadAll()` and `refreshServerVersion()`; when `!isOnline && apiOrigin`, e.g. `sync_error` / `auth_revoked` / recovering from `detached`, it runs `refreshServerVersion()` alone, `VR-01`),
       3. `document` `visibilitychange` when `document.visibilityState !== "hidden"` (`VR-02`),
       4. Inside the existing 60 s `DW-06` running-row refresh interval (`VR-02`, zero new timers!).
   - Effective server version meta:
     - `const effectiveServerMeta = serverVersionMeta && (!apiOrigin || serverVersionMeta.api_origin === apiOrigin) ? serverVersionMeta : null;`
   - Local 60 s `nowMs` tick:
     - Whenever `effectiveServerMeta !== null`, run a 60 s `setInterval(() => setNowMs(Date.now()), 60_000)` (cleared on unmount; zero network traffic) so `(checked 5m ago)` and `(last seen …)` stay current if the System Health tab stays open (`VR-02`).
   - Header rendering directly under the subtitle `<p>`:
     ```tsx
     const isStaleCheck =
       effectiveServerMeta !== null &&
       effectiveServerMeta.last_attempt_ok &&
       isVersionObservationStale(effectiveServerMeta.observed_at, nowMs);

     const serverText = !effectiveServerMeta
       ? "Server —"
       : !effectiveServerMeta.last_attempt_ok
         ? `Server v${effectiveServerMeta.version} (last seen ${formatVersionObservedAt(effectiveServerMeta.observed_at, nowMs)})`
         : isStaleCheck
           ? `Server v${effectiveServerMeta.version} (checked ${formatVersionObservedAt(effectiveServerMeta.observed_at, nowMs)})`
           : `Server v${effectiveServerMeta.version}`;
     ```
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
             ? `${effectiveServerMeta.last_attempt_ok ? "Checked" : "Last seen"} ${new Date(effectiveServerMeta.observed_at).toLocaleString()}`
             : undefined
         }
       >
         {serverText}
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
- Runs eagerly before any settings loading or DB connection (verified `smartrss --help` exits `0` under `env -i` with no `.env`), working cleanly inside `api` and `worker` containers.
- `smartrss` with no arguments still prints CLI help (`no_args_is_help=True`) and all existing subcommands remain unchanged.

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
| `frontend/vite.config.ts` | Convert to `defineConfig(({ command }) => ...)`; inject `__SMARTRSS_APP_VERSION__` from `package.json`; define `__SMARTRSS_BUILD_HASH__: '"dev"'` in serve; sort `bundle` entries and `replaceAll` `__SMARTRSS_BUILD_HASH__` across all JS chunks (`sw.js` + app chunks) with build-time self-check assertion (`VD-D01`, `VR-07`) |
| `frontend/src/vite-env.d.ts` | Declare `__SMARTRSS_APP_VERSION__: string` |
| `frontend/vitest.config.ts` | Define `__SMARTRSS_APP_VERSION__` from `frontend/package.json` |
| `frontend/src/sync/version.ts` | New pure module: `getClientVersion`, `getClientBuildHash`, `sanitizeServerVersion`, `parseMajorMinor`, `compareClientServerVersion`, `formatVersionObservedAt`, `STALE_VERSION_AGE_MS` |
| `frontend/src/sync/probe.ts` | Add `MAX_HEALTH_BODY_BYTES = 8_192`, tagged `HealthVersionResult`, stream-only `readHealthVersion()` (`VR-03`, `VR-06`), `fetchServerHealthVersion()`, keep `AbortController` timer armed through body read, return `healthVersion: HealthVersionResult` on `ProbeOutcome` (`status: "reachable"`) |
| `frontend/src/db/schema.ts` | Add `ServerVersionMeta` (`version`, `observed_at`, `api_origin`, `last_attempt_ok`, `last_attempt_at`) and add to `ClientMetaValue` union |
| `frontend/src/db/clientMeta.ts` | Add `getServerVersionMeta`, `setServerVersionMeta`, `clearServerVersionMeta`, and unified `applyHealthVersionResult()` (`VR-03`, `VR-09`) |
| `frontend/src/sync/engine.ts` | Route all probe outcomes through `applyHealthVersionResult()`; add health-only one-shot observation (`!hasObservedServerVersionThisSession`, no `/devices` 401 and no control-flow change, `VR-04`); add health-only refresh on `sync_error` / `auth_revoked` transition and once per `sync_error` cycle (`VR-01`); clear on `confirmOriginChange()` and reset flag on `signOutAndClear()` |
| `frontend/src/App.tsx` | Subscribe to `client_meta["server_version"]` via `useLiveQuery` and pass `serverVersionMeta`, `apiOrigin`, and `onHealthVersionResult` to `<SystemHealthView>` |
| `frontend/src/components/health/SystemHealthView.tsx` | Render one-line version display under header title (`VD-Q1`–`VD-Q3`), inline amber `MAJOR.MINOR` mismatch indicator + tooltip, `(last seen …)` on `!last_attempt_ok` and `(checked …)` when `>= 5 min` (`VR-01`, `VR-02`), 60 s local `nowMs` tick, and `refreshServerVersion()` independent of `isOnline` on mount, Refresh, `visibilitychange`, and DW-06 60 s tick |
| `scripts/check-frontend-coverage.mjs` | Add `src/sync/version.ts` and `src/sync/probe.ts` to `CRITICAL_90` (`>= 90%` lines & branches) |
| `backend/src/smartrss/cli.py` | Add eager `--version` / `-V` callback printing `smartrss.__version__` and exiting `0` (`VD-Q4`) |
| `backend/tests/unit/test_version_cli_and_health.py` | New backend tests for `VD-T09` (CLI `--version`, `-V`, no-args help) and `VD-T10` (`/api/v1/health` version contract across `200` and all three `503` branches) |
| `frontend/src/test/unit/version_display.test.tsx` | New frontend unit tests for `VD-T01`–`VD-T05` |
| `frontend/src/test/unit/engine_bootstrap_and_restore.test.ts` | Update `probeServerReachability` `toEqual` expectation at line 628 to include `healthVersion: { kind: "version", value: "0.1.0" }` (`VD-T06`) |
| `frontend/src/test/e2e/security_and_health.spec.ts` | Extend `1c-T13` (`VD-T07`) to assert rendered `Client v<pkg> (<12-hex>) · Server v<backend>` with no mismatch indicator, and run `VD-T08` build-artifact verification against freshly built `frontend/dist/` (`VR-08`) |
| `docs/design/1c-client-ui-and-offline-shell.md` | Amend build-time constants, `probe.ts`, `client_meta["server_version"]`, and System Health header description |
| `docs/design/1a-backend-ingestion-and-security.md` | Amend §10.2 to document `smartrss --version` / `-V` |
| `CHANGELOG.md` | Add `## Unreleased` entries for version display, `smartrss --version`, and the one-time SW cache-hash change from deterministic bundle sorting (`VR-07`; no `### Requires minor release` needed) |

**Post-approval release-manager follow-up (`VR-05`):** `.claude/skills/create-release/SKILL.md` is reviewer/release-manager-owned and will **not** be edited in the implementation commit. After implementation approval, Claude Code will add the post-upgrade UI version check to `create-release` (e.g., verifying `Client vX.Y.Z (<hash>) · Server vX.Y.Z` with no mismatch badge in System Health after `make up` and `make install-client` + **Reload**, clicking **Refresh** or refocusing the tab if System Health stayed open).

---

## 7. Review Checklist Self-Audit & Coverage Gates

| Checklist Item | How This Design Complies |
| :--- | :--- |
| **`S6` (Size caps survive encoding)** | `readHealthVersion()` checks `Content-Length` AND accumulates exact streamed UTF-8 byte counts across `Uint8Array` chunks against `MAX_HEALTH_BODY_BYTES = 8_192`, cancelling the `ReadableStream` immediately on overflow (no `.text()` fallback, `VR-06`). |
| **`L3` (Event-loop blocking / timeouts)** | `AbortController` timeout (`3_000 ms`) stays armed across both headers AND body read of `/api/v1/health`; non-`200`/`503` bodies are cancelled without reading; payload cap is 8 KiB. |
| **`B1` (Server-base vs overlay / local-only state)** | `client_meta["server_version"]` is strictly local operational metadata (outside the sync surface, never folded into `items`/`feeds`), automatically cleared on Sign Out (`clearAllLocalData`) and on `confirmOriginChange()`. |
| **`B2` / `B3` (IndexedDB keys & plain-HTTP LAN fallback)** | Stored under existing string-keyed `client_meta` table (no boolean keys, no new `[SecureContext]` APIs). Works identically on `localhost` and plain-HTTP LAN fallback. |
| **`B6` (Sync loop survival)** | `recordHealthVersion()` catches IndexedDB errors best-effort, `readHealthVersion()` catches stream/parse/abort errors, and the one-shot / `sync_error` health-only fetches never short-circuit sync control flow (`VR-04`). |
| **`B8` (One-shot UI effects)** | `SystemHealthView`'s `visibilitychange` listener and 60 s `nowMs` tick clean up cleanly on unmount; in-flight ref prevents overlapping `/health` requests. |
| **`T1`–`T4` (Tests, gates, docs)** | Every test-matrix row `VD-T01`–`VD-T10` maps to a named test; `src/sync/version.ts` and `src/sync/probe.ts` are added to `CRITICAL_90` (`>= 90%` lines & branches) in `scripts/check-frontend-coverage.mjs`; `VD-T08` is pinned to `make test-e2e` (which builds `dist/` via `frontend-build`, `VR-08`); all implementer-owned docs are updated in the same commit (`VR-05`). |
| **§4.4 Compatibility** | Zero changes to `/api/v1/health` or any authenticated endpoint schema, zero migrations, zero breaking config changes — any `1.0.*` client works with any `1.0.*` server. |

---

## 8. Verification & Test Plan (`VD-T01`–`VD-T10`)

| ID | Layer | What It Proves |
| :--- | :--- | :--- |
| **`VD-T01`** | Frontend unit (`version_display.test.tsx`) | `parseMajorMinor`, `sanitizeServerVersion`, `compareClientServerVersion`, and `formatVersionObservedAt`: equal versions (`1.0.4` vs `1.0.4` → `match`), patch-only difference (`1.0.4` vs `1.0.5` → `match`, no badge), minor difference (`1.0.4` vs `1.1.0` → `minor_mismatch`), major difference (`1.0.4` vs `2.0.0` → `minor_mismatch`), prerelease/leading-`v` forms, null/empty/malformed/oversized/control-char strings (`unknown` / `null`), and relative time buckets (`just now`, `5m ago`, `2h ago`, `3d ago`, invalid/future). |
| **`VD-T02`** | Frontend unit (`version_display.test.tsx`) | `probeServerReachability` & `fetchServerHealthVersion` using real `Response` / `ReadableStream` fixtures (`VR-03`, `VR-06`): (a) `200 OK` JSON with `version` → `reachable`, `healthOk: true`, `{ kind: "version", value: "1.0.4" }`; (b) `503` degraded JSON with `version` → `reachable`, `healthOk: false`, `{ kind: "version", value: "1.0.5" }`; (c) valid JSON with missing/invalid `version` field or non-object JSON → `reachable` unchanged, `{ kind: "no_version" }`; (d) garbled non-JSON body, `body === null`, oversized `Content-Length` (> 8 KiB), oversized streaming chunks (> 8 KiB without `Content-Length`), stalled body exceeding `timeoutMs`, and `404`/`502` HTML → stream cancelled cleanly, `reachable` unchanged, `{ kind: "unreadable" }`; (e) CORS / `ALLOWED_HOSTS` / offline network failure behavior strictly preserved. |
| **`VD-T03`** | Frontend unit (`version_display.test.tsx`) | Dexie `client_meta["server_version"]` (`applyHealthVersionResult`) & `SyncEngine` integration (`VR-01`, `VR-03`, `VR-04`, `VR-09`): (a) fresh pairing (`completePairing` → `bootstrapping` → `online`) runs health-only `fetchServerHealthVersion` (zero `/devices` request!) on cycle 1 and does NOT re-fetch `/health` on steady-state `online` polls; (a2) on cycle 1 with a stalled/failing `/health`, push and pull **still** run (`VR-04`); (b) detached failure, stalled body, and oversized body (`unreadable`) each **preserve** last-known `version` & `observed_at` while setting `last_attempt_ok: false` (`VR-03`); (c) valid JSON without `version` (`no_version`) **clears** `server_version` (degrades to `—`); (d) breaking upgrade (`VR-01`): `/sync/push` returns `422` → engine enters `sync_error` → `/health` returns `1.1.0` → engine persists `1.1.0` immediately AND on subsequent `sync_error` cycles (without `/devices`); revert-proven that removing the `sync_error` version refresh fails this test; (e) `confirmOriginChange()` and `signOutAndClear()` clear `server_version`. |
| **`VD-T04`** | Frontend unit (`version_display.test.tsx`) | `SystemHealthView` header rendering & refresh triggers (`VR-01`, `VR-02`): (a) fresh online match (`Client v1.0.4 (test-build) · Server v1.0.4`, no badge, no age qualifier); (b) patch-only difference (`1.0.4` vs `1.0.5`, **no** badge); (c) `MAJOR.MINOR` difference (`1.0.4` vs `1.1.0`, amber `Version mismatch` badge + tooltip); (d) `last_attempt_ok: false` renders `Server v1.0.4 (last seen …)` and ticks via fake timers with zero network calls; (e) never-seen / cleared `serverVersionMeta` renders `Server —`; (f) `isOnline={false}` (e.g., `sync_error` / `auth_revoked`) still refreshes `/health` on mount and via enabled **Refresh** button, updating to `Server v1.1.0` + mismatch badge (`VR-01`); (g) fake-timer mounted-tab test (`VR-02`): after 5 min without refresh, `(checked 5m ago)` appears; firing `visibilitychange` → visible (and firing the 60 s `DW-06` tick) fetches `/health` and updates the mounted header to `Server v1.1.0` + mismatch badge with no remount. |
| **`VD-T05`** | Frontend unit (`version_display.test.tsx`) | Origin-mismatch safety: when `serverVersionMeta.api_origin !== apiOrigin`, `SystemHealthView` ignores the stale record and displays `Server —`. |
| **`VD-T06`** | Frontend unit (`engine_bootstrap_and_restore.test.ts`) | Existing `1c-T06` probe test updated to verify `healthVersion: { kind: "version", value: "0.1.0" }` on reachable responses without breaking any existing reachability assertions. |
| **`VD-T07`** | E2E Playwright (`security_and_health.spec.ts`, `1c-T13`) | Real built frontend (`dist/`) + real FastAPI backend + real PG16: navigates to System Health, asserts `system-health-versions` displays `Client v<package.json version> (<12-char hex>)` and `Server v<backend version>` with no `version-mismatch-indicator`. |
| **`VD-T08`** | E2E Playwright (`security_and_health.spec.ts`, run by `make test-e2e` after `frontend-build`, `VR-08`) | Inspects the freshly built `frontend/dist/sw.js` and `frontend/dist/assets/main-*.js`: confirms both contain the exact same 12-char hex build hash, `main-*.js` contains `package.json`'s `version`, and zero literal `__SMARTRSS_BUILD_HASH__` or `__SMARTRSS_APP_VERSION__` tokens remain in `dist/`. |
| **`VD-T09`** | Backend unit (`test_version_cli_and_health.py`) | `CliRunner().invoke(app, ["--version"])` and `["-V"]` exit `0` with stdout exactly matching `smartrss.__version__` (without requiring DB or `.env`); `CliRunner().invoke(app, [])` still prints help. |
| **`VD-T10`** | Backend contract (`test_version_cli_and_health.py`) | `GET /api/v1/health` returns `version == smartrss.__version__` across all four code paths: `200 ok`, `503 schema behind`, `503 db error`, and `503 schema error`. |
