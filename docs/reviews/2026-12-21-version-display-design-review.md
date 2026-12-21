# Design Review: Client & Server Version Display

- **Date:** 2026-12-21
- **Scope:** [`docs/design/client-server-version-display.md`](../design/client-server-version-display.md) (status *In Design Review*) at `31d77c8` on branch `design/version-display` (local; not yet pushed to `origin`)
- **Specs checked:** `requirements.md` (`NFR-OPS-01`), `development-process.md` §4.4, `review-checklist.md`, ADR 0005, ADR 0006, `1c` (connection state machine, System Health). Code read against the design: `frontend/vite.config.ts`, `vitest.config.ts`, `src/sync/probe.ts`, `src/sync/engine.ts`, `src/sync/outbox.ts`, `src/db/schema.ts`, `src/db/clientMeta.ts`, `src/App.tsx`, `src/components/health/SystemHealthView.tsx`, `scripts/check-frontend-coverage.mjs`, `backend/src/smartrss/cli.py`, `api/routes/health.py`, `Makefile` (`up`).
- **Reviewer:** Claude Code (Opus 5.5)
- **Finding prefix:** `VR-`
- **Status:** Verified (2026-12-21) — all `VR-01`–`VR-09` resolved (1 pass); non-blocking notes `N-1`, `N-2` for implementation; owner question 1 answered (`VD-Q5` confirmed); design **Approved** by project owner 2026-12-21

---

## Review outcome

**What's solid.** The design follows the owner decisions `VD-Q1`–`VD-Q4` exactly, keeps the `/api/v1/health` wire contract unchanged, and adds no migration. Under §4.4 it is correctly classified as a fix-release change. Several details are right and worth keeping:
- **The build-hash gap is real.** `smartrssSwManifestPlugin` replaces `__SMARTRSS_BUILD_HASH__` only in `bundle["sw.js"]` (`vite.config.ts:41-44`). So without `VD-D01`, any reference from app code would be left unresolved and throw at runtime. The design also asserts in the build that the replacement happened, which is a good guard.
- **The timeout gap is real.** `timedFetch` clears its timer in `finally` once headers arrive (`probe.ts:31-39`). If the body is read after that, a stalled body has no timeout. `VD-D02` keeps one `AbortController` armed across headers and body, and caps the body at 8 KiB (`S6`, `L3`).
- **The CLI flag is safe without config.** `smartrss --help` ran with an empty environment (`env -i`, no `.env`) and exited `0`. So importing `cli.py` does not load settings, and an eager `--version` callback will also work without `.env`.
- **Storage is correct.** `client_meta` is a string-keyed table (`schema.ts:182`) that `clearAllLocalData` clears (`schema.ts:310`). The extra key needs no Dexie version bump, and Sign Out clears it.
- **The UI is safe.** Values render as React text nodes, and the mismatch logic is a pure, well-tested module.

**Main risk.** Version freshness depends on `connectionState`, and that misses the case the feature most needs to diagnose: a server upgrade that breaks this client. The client then sits in `sync_error`, not `detached`. In that state:
- the engine never probes `/health` again;
- the System Health view treats the client as offline and won't refresh;
- the header shows the *old* server version, marked "last seen", with no mismatch badge (`VR-01`).

Separately, a normal `make up` restart is usually too short for the client to notice. So an already-open System Health tab keeps showing the old server version as if it were current (`VR-02`).

| Severity | Count | IDs |
| :--- | :---: | :--- |
| Blocker | 0 | — |
| Major | 1 | `VR-01` |
| Minor | 4 | `VR-02`–`VR-05` |
| Nit | 4 | `VR-06`–`VR-09` |

**Recommendation:** Approve after `VR-01` is resolved and `VR-02`–`VR-05` are addressed or explicitly accepted. No ADR is needed.

### Claims verified vs. inferred
- **Verified (code or run):**
  - `/health` returns `version` on all four branches (`health.py`).
  - No backend test asserts it: `grep` of `backend/tests` for `__version__` / `["version"]` on `/health` found nothing.
  - The SW-only build-hash replacement (`vite.config.ts`).
  - The timer is cleared on headers (`probe.ts`).
  - `client_meta` keying and clearing (`schema.ts`).
  - `isOnline` is `online || syncing` only (`App.tsx:264`).
  - The engine probes only in `detached` / `misconfigured` (`engine.ts:617-633`).
  - HTTP errors from push map to `sync_error`, and only `ApiNetworkError` maps to `detached` / `classifyNetworkFailure` (`outbox.ts:962-984`, `engine.ts:684-712`).
  - `make up` migrates before restarting `api` (`Makefile:115-123`), so `schema behind` 503s are brief.
  - The CLI runs without `.env`.
  - The test helper `jsonResp` builds a real `Response` (`engine_bootstrap_and_restore.test.ts:33`).
- **Inferred (not run):**
  - That esbuild minification leaves the free global `__SMARTRSS_BUILD_HASH__` as a literal identifier in app chunks, so the post-bundle `replaceAll` finds it. This is very likely (minifiers don't rename unresolved globals), and the design's build assertion plus `VD-T08` will catch it if not.

---

## Major

### VR-01 — After a breaking server upgrade, the client goes to `sync_error`, and the version display then never refreshes and never shows a mismatch
**Location:** `VD-D04` items (3)–(5); §4.4 `executeSingleCycle` condition; §4.5 `loadAll()` and the "last seen" label (`isOnline`); `VD-T03`(d).

**Problem.** The design makes three decisions depend on `connectionState`:
1. The engine re-probes `/health` only when `detached` / `misconfigured`, or once per session (`engine.ts:617-620` plus the new one-shot flag).
2. `SystemHealthView.loadAll()`, and so the health-version refresh, returns early when `!isOnline` (`SystemHealthView.tsx:53`). The **Refresh** button is also disabled (`:180`).
3. The header shows "(last seen …)" whenever `!isOnline`.

`isOnline` is true only for `online` and `syncing` (`App.tsx:264`). An HTTP error from push or pull (`4xx` / `5xx`) moves the engine to **`sync_error`**, not `detached` (`outbox.ts:966-984`). `classifyNetworkFailure` runs only on a network-level failure (`ApiNetworkError`). So `VD-D04`(4)'s "persist on `classifyNetworkFailure` … e.g. `503` during migration" describes a path that a 503 does not take. `VD-T03`(d) would have to mock a network error on `/sync/pull` together with a 503 on `/health`, which is a combination production rarely produces.

**Failure scenario.** This is the §4.4 case the mismatch badge exists for:
1. The server is upgraded to `1.1.0`, which has a breaking push-schema change.
2. A `1.0.4` client tab that has already done its one-shot probe pushes and gets `422`. The outbox reports `sync_error` ("Server rejected sync payload — update the app…").
3. From then on, every 60 s cycle runs in `sync_error`. That state is not in the probe condition, so `server_version` stays `1.0.4`.
4. The owner opens System Health. `isOnline` is false, so `loadAll()` does nothing and Refresh is disabled.
5. The header shows `Client v1.0.4 (…) · Server v1.0.4 (last seen 2h ago)` with **no** mismatch badge, which is the opposite of the truth.

The same happens for `auth_revoked` and for a `sync_error` caused by the runtime-config failure at startup (`engine.ts:266-272`).

**Suggested fix.** Base version freshness on whether the health endpoint answered, not on sync state:
- In `SystemHealthView`, run the `/health` version fetch whenever an `apiOrigin` is known (paired), whatever `isOnline` says. It is unauthenticated, cheap, and already bounded by `VD-D02`. Keep the Refresh button, or a version-only refresh, usable in `sync_error`.
- In the engine, also run the version observation when `connectionState === "sync_error"`, at most once per cycle. The extra cost is one `/health` request per 60 s cycle, only while the client is already in error.
- Show "(last seen …)" when the **most recent health attempt failed**. Track `last_attempt_ok` / `last_attempt_at` in the meta, or in view state, instead of deriving it from `isOnline`.
- Drop or rewrite `VD-D04`(4)'s 503 claim and `VD-T03`(d).
- **Tests:**
  - an engine test where push returns `422` (`sync_error`) and `/health` returns `1.1.0`, asserting that `server_version` updates and that the view renders the mismatch badge;
  - a view test where `connectionState = "sync_error"` and Refresh updates the server version;
  - a revert-proof that removing `sync_error` from the probe condition fails the engine test.

---

## Minor

### VR-02 — A System Health tab left open shows the old server version as current after `make up`
**Location:** `VD-D04`(5), §3.1 step 2, §4.5 header (`Server v<ver>` with no qualifier while online).

**Problem.** `make up` rebuilds images, migrates, then `up -d --wait` (`Makefile:115-123`). The `api` downtime is a few seconds. The client polls every 60 s, so it usually never sees a network failure and never re-probes. The design accepts this and relies on `loadAll()` when the view is opened or Refresh is clicked. But if System Health is **already open**, which is common while watching an upgrade, nothing refreshes the version:
- `loadAll` runs only on mount, on window change, or on Refresh;
- the existing 60 s DW-06 refresh calls `getSystemHealth()`, not `/health`, and only while a pipeline row is `running`.

While online, the header shows `Server v1.0.4` with no time qualifier, so a stale value looks current. The planned `create-release` post-upgrade check ("System Health shows `Server vX.Y.Z`") can then mislead.

**Suggested fix.** Any one of these would do:
- (a) refresh the health version on `visibilitychange` → visible, and on the existing DW-06 tick;
- (b) always render a short qualifier from `observed_at` (for example `Server v1.0.5 · checked 2m ago`), whatever the online state;
- (c) have the `create-release` step say "click Refresh".

(a) together with (b) is cheapest for the user. **Test:** a fake-timer view test where the server version changes while the view stays mounted and the display updates on the chosen trigger.

### VR-03 — A body-read timeout or an oversized body clears the cached version, the same as a malformed version
**Location:** `VD-D02` ("Catch all body/parse/abort errors and degrade to `null`"); `VD-D04`(2) ("live response … missing/malformed/oversized `version` → **clear**").

**Problem.** `readHealthVersion` returns `null` for four different cases:
- a field that is missing or invalid (the server really is reporting no usable version);
- a body that hit the timeout mid-read (a slow server, LAN or proxy);
- a body over 8 KiB (for example an intercepting proxy page);
- a transport error during the read.

`recordObservedServerVersion(null)` then **clears** the meta in every case. A body that stalls mid-read therefore wipes a good last-known value and shows `Server —`, even though nothing is known to have changed. That contradicts the design's own rule that the cache is "preserved while detached".

**Suggested fix.** Have `readHealthVersion` return a tagged result:
- `{ kind: "version", value }`
- `{ kind: "no_version" }` (parsed JSON without a valid `version`)
- `{ kind: "unreadable" }` (timeout, abort, oversize, or transport error)

Clear only on `no_version`, and preserve on `unreadable`. **Tests:** stalled body and oversized body each preserve an existing meta; a missing field clears it.

### VR-04 — The one-shot startup probe changes first-cycle behavior and adds an unauthenticated `/devices` request to every session
**Location:** §4.4 `executeSingleCycle` (`|| !this.hasObservedServerVersionThisSession`).

**Problem.** Running the full `probeServerReachability` (Step 1 `/health`, then Step 2 `GET /api/v1/devices` → 401) on the first cycle of every engine instance does two things:
1. **It changes first-cycle control flow.** If the probe returns `detached` or `misconfigured`, for example because `/health` is slow past 3 s, the cycle returns before push and pull, where it would previously have tried to sync. That behavior change is not listed in §1.3, and no test checks that the existing first-cycle and bootstrap paths are unchanged.
2. **It sends an extra request per tab or leader change.** Each one logs a 401 for `/devices` on the server, which is noise in the access logs.

**Suggested fix.** For the one-shot observation, call `fetchServerHealthVersion` (health only) and record the result. Do not run reachability classification, so the first cycle's control flow stays as today. Keep the full probe for the `detached` / `misconfigured` (and per `VR-01`, `sync_error`) paths. **Test:** on the first cycle with a stalled `/health`, push and pull still run.

### VR-05 — The design changes a reviewer-owned skill
**Location:** header "Amends"; §6 row `.claude/skills/create-release/SKILL.md`.

**Problem.** Under `AGENTS.md` (Roles), `.claude/skills/*` belong to the reviewer and release manager (Claude Code). Implementer skills live in `.agents/skills/`. The implementation commit should not edit `create-release`. It is also the step `VR-02` affects.

**Suggested fix.** Remove the skill from the implementation file list. Note in §6 that, after implementation approval, the release manager will add the post-upgrade UI version check to `create-release`, worded according to how `VR-02` is resolved.

---

## Nit

### VR-06 — The `.text()` fallback in `readHealthVersion` is test-only dead code
§4.3 rule 1. In production (browsers and the Node test runtime), `Response.body` is a `ReadableStream`. The existing helper `jsonResp` already builds real `Response`s (`engine_bootstrap_and_restore.test.ts:33`). The fallback path would be the one most tests hit unless care is taken, leaving the stream path (the one that enforces the cap) under-tested. Drop the fallback, treat `body === null` as `unreadable`, and test with real `Response` / `ReadableStream` fixtures.

### VR-07 — Sorting bundle entries changes the hash of every existing build once
`VD-D01` / §4.1. The current hash iterates `Object.entries(bundle)` in insertion order. Sorting changes the computed hash, and so `CACHE_NAME`, for an otherwise identical build. That is harmless (one SW update) but worth one line in §1.3 or the CHANGELOG entry, so that an unexpected "new version ready" banner after upgrading isn't a surprise.

### VR-08 — Where `VD-T08` runs is undecided
§8 says "in `security_and_health.spec.ts` or build test". The build-artifact check guards the `VD-D01` assertion. Say which suite runs it, and confirm that suite builds `dist/` in `make check` or `make test-e2e`, so it isn't silently skipped.

### VR-09 — `ProbeOutcome.serverVersion` and the classify path are inconsistent
`VD-D04`(4) records in `classifyNetworkFailure` only when `serverVersion !== null`, while (2) clears on `null` elsewhere. Once `VR-03` is resolved (tagged result), use one rule everywhere.

---

## Questions for the owner

1. **`VR-01` / `VR-02`: freshness policy.** Should the server version refresh whenever the client can reach `/health`, whatever the sync state? Should the header always show how old the server version is (`· checked 2m ago`), or only when the last check failed? I recommend refreshing whenever reachable, with the age shown only when it is stale (for example > 5 min) or the last check failed.

---

## Resolution (2026-12-21)

All nine findings (`VR-01`–`VR-09`) have been addressed in [`docs/design/client-server-version-display.md`](../design/client-server-version-display.md) on branch `design/version-display`, adopting the reviewer's recommended freshness policy for Owner Question 1 (`VD-Q5`, pending owner confirmation):

- **VR-01** — Fixed. Decoupled server-version observation and the `(last seen …)` label from `isOnline` (`docs/design/client-server-version-display.md` §1.3, `VD-D03`, `VD-D04`, §3.1, §4.4, §4.5, `VD-T03`(d), `VD-T04`(f)):
  - Added `last_attempt_ok` and `last_attempt_at` to `ServerVersionMeta`; the UI renders `(last seen …)` whenever `!last_attempt_ok` (independent of `isOnline`).
  - `SyncEngine` now runs health-only `fetchServerHealthVersion` (no `/devices` 401 noise) immediately upon transitioning into `sync_error` or `auth_revoked` and once per 60 s retry cycle while in `sync_error`.
  - `SystemHealthView` runs `refreshServerVersion()` whenever `apiOrigin` is known (regardless of `isOnline`), and keeps the **Refresh** button enabled when `apiOrigin` is known (running health-only refresh when `!isOnline`).
  - Removed the inaccurate `503` migration claim on `classifyNetworkFailure` (which runs only on transport `ApiNetworkError`) and rewrote `VD-T03`(d) to cover HTTP `422` → `sync_error` → `/health` `1.1.0` with a required revert-proof check, plus `VD-T04`(f) for `SystemHealthView` in `sync_error`.
- **VR-02** — Fixed. Adopted reviewer recommendation (a) + (b) (`VD-D04`, `VD-D06`, §4.5, `VD-T04`(g)):
  - `SystemHealthView` refreshes `fetchServerHealthVersion` on `document` `visibilitychange` → visible and piggybacks on the existing 60 s `DW-06` running-row refresh tick (zero new network timers).
  - Whenever `last_attempt_ok` is `true` and `nowMs - observed_at >= 5 min` (`STALE_VERSION_AGE_MS`), the header displays `Server vX.Y.Z (checked <rel>)` (with a 60 s local `nowMs` tick while mounted, zero network traffic).
  - Added fake-timer mounted-tab test `VD-T04`(g).
- **VR-03** — Fixed. Replaced `string | null` with tagged `HealthVersionResult` (`{ kind: "version", value }` | `{ kind: "no_version" }` | `{ kind: "unreadable" }`) in `src/sync/probe.ts` (`VD-D02`, §4.3, `VD-T02`, `VD-T03`(b)/(c)). Clear `client_meta["server_version"]` **only** on `no_version`; preserve `version` and `observed_at` (marking `last_attempt_ok: false`) on `unreadable` (timeout, abort, oversize, non-200/503, invalid JSON, transport error).
- **VR-04** — Fixed. Replaced the full `probeServerReachability` one-shot call with health-only `fetchServerHealthVersion` (`VD-D04`, §4.4, `VD-T03`(a)/(a2)): zero extra `/api/v1/devices` 401 requests and zero change to first-cycle sync control flow even when `/health` stalls. Full `probeServerReachability` stays strictly on `detached` / `misconfigured` (and `classifyNetworkFailure`).
- **VR-05** — Fixed. Removed `.claude/skills/create-release/SKILL.md` from header "Amends" and §6 implementation file list; added a "Post-approval release-manager follow-up" note in §6 stating Claude Code will add the post-upgrade UI check to `create-release` after implementation approval.
- **VR-06** — Fixed. Removed the `.text()` fallback from `readHealthVersion()` (`VD-D02`, §4.3); `res.body === null` (or missing `getReader`) returns `{ kind: "unreadable" }`, and `VD-T02` uses real `Response` / `ReadableStream` fixtures exclusively.
- **VR-07** — Fixed. Documented the one-time SW `CACHE_NAME` hash change from deterministic bundle-entry sorting in §1.3, §4.1, and §6 (`CHANGELOG.md` planned entry).
- **VR-08** — Fixed. Pinned `VD-T08` explicitly to `frontend/src/test/e2e/security_and_health.spec.ts` run under `make test-e2e` (which depends on `frontend-build`, guaranteeing a freshly built `frontend/dist/`), backed by the build-time assertion in `vite.config.ts`.
- **VR-09** — Fixed. Routed every persistence path (`executeSingleCycle`, `sync_error`/`auth_revoked` transition, `classifyNetworkFailure`, `SystemHealthView`) through one shared `applyHealthVersionResult(db, apiOrigin, result, nowMs)` helper (`VD-D03`, §4.4).

**Owner confirmation requested:** Question 1 (`VD-Q5` in design §2.1) — confirm refreshing `/api/v1/health` whenever reachable regardless of sync state, with `(last seen …)` when the last check failed and `(checked …)` when the last successful check is `>= 5 min` old.

---

## Verification pass (2026-12-21)

- **Verifier:** Claude Code (Opus 5.5)
- **Scope:** `2a3460c` on `design/version-display` (resolution commit), compared with `31d77c8`.
- **`make check`:** not run. The branch changes only docs (`git diff 9d523e1 HEAD --stat`: 6 Markdown files, no code), so there is nothing new to test, coverage-gate, or revert-prove. Revert proofs apply to the implementation review.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `VR-01` (Major) | ✅ resolved | **Engine:** in `sync_error`, the engine does a health-only observation every cycle (§4.4 `else if (… \|\| connectionState === "sync_error")`). It also does one immediately on entering `sync_error` / `auth_revoked` from push, pull, or the startup `catch`. The 60 s poll does run in `sync_error` (`engine.ts:257-262`), so "once per cycle" really happens. **View:** `refreshServerVersion()` is independent of `isOnline`, and Refresh stays enabled when `apiOrigin` is known. The "(last seen …)" label now depends on `last_attempt_ok`, not `isOnline`. **Docs:** the inaccurate 503 → `classifyNetworkFailure` claim is removed. **Tests planned:** `VD-T03`(d) (422 → `sync_error` → `/health` `1.1.0`, with a required revert-proof) and `VD-T04`(f) (view in `sync_error`). The `VR-01` failure scenario no longer reproduces on paper. |
| `VR-02` | ✅ resolved | Refreshes on `visibilitychange` → visible and on the existing DW-06 tick (that tick is gated on `isOnline && hasRunningRun`, and in daemon mode a `scheduler_window` row is almost always `running`). A "(checked …)" qualifier appears at ≥ 5 min (`STALE_VERSION_AGE_MS`), with a local 60 s `nowMs` tick. Test planned: `VD-T04`(g). |
| `VR-03` | ✅ resolved | Tagged `HealthVersionResult`. The classification table (§4.3) maps timeout, abort, oversize, non-200/503, invalid JSON and transport errors to `unreadable` (preserve the value, set `last_attempt_ok: false`). Only valid JSON without a usable `version` maps to `no_version` (clear). Test planned: `VD-T03`(b)/(c). |
| `VR-04` | ✅ resolved | The one-shot is health-only (`observeHealthVersionOnly`) and makes no `/devices` request. The full probe stays limited to `detached` / `misconfigured` / `classifyNetworkFailure`. `VD-T03`(a2) checks that push and pull still run when `/health` stalls. Residual: a stalled `/health` adds up to `timeoutMs` (3 s) of latency to that cycle, which is acceptable. |
| `VR-05` | ✅ resolved | The skill is removed from the header "Amends" list and from the §6 file list. The post-approval release-manager follow-up is noted in §6. |
| `VR-06` | ✅ resolved | No `.text()` fallback; `body === null` maps to `unreadable`. `VD-T02` uses real `Response` / `ReadableStream` fixtures. |
| `VR-07` | ✅ resolved | The one-time `CACHE_NAME` change is noted in §1.3, `VD-D01`, and the planned `CHANGELOG.md` entry (§6). |
| `VR-08` | ✅ resolved | `VD-T08` is pinned to `security_and_health.spec.ts` under `make test-e2e`. Verified: `Makefile:89` `test-e2e: db-test-up frontend-build`, so `dist/` is rebuilt. |
| `VR-09` | ✅ resolved | Every writer (engine paths, `classifyNetworkFailure`, `SystemHealthView`) goes through one `applyHealthVersionResult` helper. |

**Owner question 1:** answered 2026-12-21. The owner **confirmed** the proposed freshness policy, recorded as `VD-Q5` in design §2.1:
- re-check `/health` whenever the server is reachable, whatever the sync state;
- show "(last seen …)" when the last check failed;
- show "(checked …)" when the last good check is ≥ 5 min old.

### Non-blocking notes (apply during implementation; the implementation review will check them)
- **`N-1` — `applyHealthVersionResult`'s `unreadable` branch is an unguarded read-modify-write (`C1`).** It does `getServerVersionMeta` and then `setServerVersionMeta` outside a transaction, and there are now two independent writers (the leader tab's engine, and `SystemHealthView` in any tab). Interleaving during a server restart:
  1. the view's request fails (`unreadable`) and reads the old `{1.0.4}` meta;
  2. the engine then writes the fresh `{1.1.0, last_attempt_ok: true}`;
  3. the view writes back `{1.0.4, last_attempt_ok: false}`.

  The header then shows the old version as "last seen" until the next refresh. The impact is low and it heals itself, but the fix is cheap: do the read and write inside one `db.transaction("rw", db.client_meta, …)`. Optionally, ignore a result whose attempt started before the stored `last_attempt_at`. Add a unit test that interleaves the two writers with a deferred promise.
- **`N-2` — §4.5 `App.tsx` uses an undefined name.** `onHealthVersionResult` calls `applyHealthVersionResult(db, effectiveOrigin, …)`, but the `apiOrigin` it passes is `authMeta?.api_origin ?? engineSnap.runtimeConfig.api_origin`. Use that same expression (one `const`) for both, so the written `api_origin` always matches the origin filter used on read.

### Drift checks
- `docs/README.md` has exactly one design row and one review row. The `docs/design/README.md`, root `README.md` and `AGENTS.md` status lines all say *In Design Review*, which is consistent.
- No stray untracked files.
- `CRITICAL_90` additions (`src/sync/version.ts`, `src/sync/probe.ts`) are planned for the implementation commit and are not yet present, which is expected at the design stage.

**Result:** Verified. The design is ready for the owner's approval decision.

**Owner decision (2026-12-21):** the project owner **approved** the design. Implementation may start; notes `N-1` and `N-2` apply.
