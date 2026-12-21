# Design Note: Client & Server Version Display

> **Status:** **Draft — design request** *(raised 2026-12-21 by the project owner; owner decisions `VD-Q1`–`VD-Q4` recorded 2026-12-21; to be expanded into a full component design by Antigravity, then design-reviewed before implementation)*
> **Requirements Covered:** `NFR-OPS-01` — observability ([docs/requirements.md](../requirements.md) §5)
> **Likely amends:** [`1c-client-ui-and-offline-shell.md`](1c-client-ui-and-offline-shell.md) (System Health panel, connectivity probe); [`1a-backend-ingestion-and-security.md`](1a-backend-ingestion-and-security.md) (`/api/v1/health` contract, only if its response changes)
> **Related ADRs:** [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md) (localhost client origin, Service Worker), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md) (unauthenticated health endpoint, Host exemption)

---

## 1. Problem

The UI does not show which SmartRSS version is running, on either side. After an upgrade, the owner cannot tell from the client:

- whether the server (`make up`) is on the new release;
- whether the installed client (`make install-client`) is on the new release, and whether the browser is still running the old Service Worker bundle until the "A new version of SmartRSS is ready" banner's **Reload** is clicked;
- whether client and server versions differ.

Today you have to `curl /api/v1/health` or read the source tree.

## 2. Current State (as of `v1.0.4`, `c4bdc2a`)

| Side | Where the version lives | Exposed? |
| :--- | :--- | :--- |
| Server | `backend/src/smartrss/__init__.py` → `__version__ = "1.0.4"` | Returned as `version` by unauthenticated `GET /api/v1/health` (`api/routes/health.py`, `HealthResponse.version`) on every path, **including** `503` degraded responses; also in FastAPI OpenAPI metadata (`api/app.py`). |
| Client | `frontend/package.json` → `"version": "1.0.4"` | **Not exposed.** Nothing imports it and `vite.config.ts` does not inject it. The only build identity in the bundle is the Service Worker's `__SMARTRSS_BUILD_HASH__` (12-char content hash, `vite.config.ts` → `sw.ts` cache name). |
| UI | — | Nothing displays either version. `frontend/src/sync/probe.ts` already `GET`s `/api/v1/health` but only reads `res.ok` and cancels the body. The `v{serverVersion}` strings in the Settings / Feed Manager `409` banners are config-record versions, not app versions. |

The [`create-release`](../../.claude/skills/create-release/SKILL.md) skill already requires the backend `__version__` and frontend `package.json` to carry the same `MAJOR.MINOR.PATCH`.

## 3. Goals

1. **Show the client version** (the version of the bundle actually running in the tab, not the version on disk) somewhere persistent and easy to find.
2. **Show the server version** as reported by `/api/v1/health`.
3. **Flag a mismatch**: when the server version and client version differ, show a subtle, non-blocking indicator (not an error).
4. **Works while detached**: the client version is always available. For the server version, show the last-known value and when it was observed, or `—` if it was never seen.
5. **No extra network traffic**: reuse the existing health probe rather than adding a new poll.

## 4. Suggested Approach (non-binding — for Antigravity to confirm or replace)

- **Client version at build time:** inject `package.json` `version` through a Vite `define` (for example `__SMARTRSS_APP_VERSION__`, declared in `vite-env.d.ts` next to `__SMARTRSS_BUILD_HASH__`). Show the existing build hash too, for example `1.0.4 (a1b2c3d4e5f6)` (`VD-Q3`).
- **Server version at runtime:** have `probeServerReachability` parse the health JSON (bounded, tolerant of missing fields) instead of cancelling the body, and report `serverVersion`. Read it on both `200` and `503` responses, because both carry `version`.
- **Placement:** the System Health view header (`VD-Q1`).
- **Persistence:** cache the last-seen server version and timestamp locally (Dexie meta or `localStorage`) so it can be shown while detached. This is not part of the sync surface.

## 5. Owner Decisions (2026-12-21)

| ID | Question | Decision |
| :--- | :--- | :--- |
| `VD-Q1` | Where should the versions appear? | **System Health view header only**: one line under the page title, for example `Client v1.0.4 (a1b2c3d4e5f6) · Server v1.0.4`. No global footer and no Settings/About section. |
| `VD-Q2` | What counts as a mismatch, and how loudly is it flagged? | **`MAJOR.MINOR` only, inline**: an amber marker plus a tooltip next to the versions when client and server differ in `MAJOR.MINOR`. A patch-only difference shows no indicator. Nothing in the alert strip. This relies on the new compatibility rule ([development-process.md §4.4](../development-process.md#44-versioning--clientserver-compatibility)): any client `X.Y.*` works with any server `X.Y.*`, and contract-breaking changes are flagged under `### Requires minor release` in `CHANGELOG.md` so they force a minor bump. |
| `VD-Q3` | Show a build hash and/or git commit as well? | **Client build hash only**: show the existing 12-char `__SMARTRSS_BUILD_HASH__` next to the client version. No git SHA on either side. |
| `VD-Q4` | Add a CLI version command? | **Yes**: `smartrss --version` prints `smartrss.__version__` (and works inside the container, for example `docker compose exec api smartrss --version`). |

## 6. Acceptance Criteria (draft)

- The client version shown equals `frontend/package.json` `version` of the **running** bundle. After `install-client`, it changes only once the new Service Worker is activated (Reload).
- The server version shown equals `/api/v1/health` `version`. It updates on the next successful probe after a server upgrade, with no page reload.
- A `MAJOR.MINOR` mismatch shows an inline amber indicator. Equal versions, or a patch-only difference, show none (`VD-Q2`).
- The client build hash appears next to the client version (`VD-Q3`).
- `smartrss --version` prints `smartrss.__version__` and exits `0`, with a CLI test (`VD-Q4`).
- While detached, the client version still shows, and the server version shows last-known plus when it was observed (or `—`).
- Malformed or missing `version` in the health body degrades to `—` without breaking reachability classification (`reachable` / `detached` / `misconfigured` behavior is unchanged).
- Tests: `vitest` for probe parsing (200, 503, missing/garbled body, oversized body) and for the display/mismatch logic. A Playwright check of the rendered versions. A backend contract test that `/api/v1/health` returns `version == smartrss.__version__` (add one if none exists).
- Docs: amend `1c` (and `1a` if the health contract changes), add a `CHANGELOG.md` `## Unreleased` entry, and add a step to the `create-release` skill's post-upgrade verification to check the UI versions.

## 7. Out of Scope

- Blocking or refusing to sync on a version mismatch (API compatibility is governed by the schema check and sync protocol, not by the app version).
- Auto-updating the client or server.
- Enforcing the §4.4 compatibility rule in code. It is a process rule, applied in review and at release time.
- Any new authenticated endpoint or sync-surface change.
