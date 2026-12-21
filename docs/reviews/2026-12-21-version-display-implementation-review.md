# Implementation Review: Client & Server Version Display

- **Date:** 2026-12-21
- **Scope:** implementation of [`docs/design/client-server-version-display.md`](../design/client-server-version-display.md) (design **Approved** 2026-12-21). Reviewed as an **uncommitted working tree** on branch `milestone/version-display`, base `906abd4` (21 modified files and 3 new files, about +650/−60 lines). **Process deviation:** [development-process.md §7](../development-process.md#7-review-gates) expects a committed branch diff, so the review docs can cite commit hashes. Commit the implementation before addressing findings, and record the hash in the resolution.
- **Specs checked:** the approved design (§1–§8, `VD-D01`–`VD-D08`, `VD-T01`–`VD-T10`, notes `N-1`/`N-2`), the [design review](2026-12-21-version-display-design-review.md), `development-process.md` §2.3/§4.4, `review-checklist.md`, and the `1c` and `1a` §10.2 amendments.
- **Reviewer:** Claude Code (Opus 5.5)
- **Finding prefix:** `VI-`
- **Status:** Verified (2026-12-21) — `VI-01`–`VI-06` and follow-up `VI-02-F1` resolved over 2 verification passes; implementation **Approved** by project owner 2026-12-21

---

## Review outcome

**What's solid.** The implementation follows the approved design closely, and the gates are green.
- **`make check` passes:** 633 backend tests, 90% total coverage, and every critical gate met. 150 frontend tests pass. `probe.ts` 98.9% / 95.2%, `version.ts` 100%, `engine.ts` 97.2% / 91.1%, `clientMeta.ts` 100% / 95%.
- **`make test-e2e` passes:** 18/18, including the new `VD-T07` header check and the `VD-T08` build-artifact check.
- **The build-hash injection works.** The design review could only infer that minification leaves the token intact in app chunks. It is now **verified** in a real build: the same hash (`0046d590eee6`) is in `dist/sw.js` and `assets/main-*.js`, no placeholders are left, and the build-time assertion is in place.
- **`readHealthVersion` matches the §4.3 classification table.** It reads only the stream (no `.text()` fallback), checks `Content-Length` and the running byte count, and one `AbortController` covers headers and body.
- **The engine matches the design.**
  - Reachability classification is unchanged.
  - The one-shot observation and the `sync_error` / `auth_revoked` observations use `/health` only, with no `/devices` request.
  - Every writer goes through `applyHealthVersionResult`.
  - `N-1` is implemented with a transaction and a stale-attempt guard.
  - `N-2` is implemented: one `healthApiOrigin` value is used for both the read and the write.
- **The view is safe.** Values render as text nodes, refresh works whatever `isOnline` says, there is an in-flight guard, and intervals are cleaned up.
- **`smartrss --version` works** without `.env`, and `/health` is contract-tested on all four branches.

**Main risks.** None of these is a Blocker or a Major, but all three are real:
1. The stale-attempt guard added for `N-1` compares wall-clock timestamps. One health check recorded while the clock runs ahead blocks every later update until real time catches up. Meanwhile the header shows the old version as current, with no mismatch badge (`VI-01`, **verified by reproduction**).
2. In `sync_error`, each cycle fetches `/health` twice. The top-of-cycle `sync_error` branch can be deleted with the full suite staying green (`VI-02`, **verified by revert**).
3. The `N-1` transaction has no test: removing it leaves all 150 frontend tests passing (`VI-03`, **verified by revert**).

| Severity | Count | IDs |
| :--- | :---: | :--- |
| Blocker | 0 | — |
| Major | 0 | — |
| Minor | 3 | `VI-01`–`VI-03` |
| Nit | 3 | `VI-04`–`VI-06` |

**Recommendation:** Commit the tree, fix `VI-01`–`VI-03`, each with a regression test that fails when its fix is reverted, and write the `VI-04` deviation back into the design. Then it is ready for verification and the owner's implementation approval.

---

## Minor

### VI-01 — A future `last_attempt_at` suppresses all later version updates until wall-clock time catches up
**Location:** `frontend/src/db/clientMeta.ts` `applyHealthVersionResult` (stale-attempt guard: `existingAttemptMs > attemptStartedAtMs → return`).

**Problem.** The guard drops a result when the stored `last_attempt_at` is later than the new attempt's start time. Both timestamps are wall-clock (`Date.now()` / `this.now()`). If one write happens while the clock is ahead, that stored timestamp suppresses every later write until real time passes it. Examples of a clock that runs ahead:
- the RTC set to local time on a dual-boot machine, before NTP corrects it;
- a manual clock change;
- an NTP step backwards.

The stored `observed_at` is in the future too. So `nowMs - observedMs` is negative, the "(checked …)" qualifier never appears, and `formatVersionObservedAt` clamps the age to "just now". The stale version is shown **as fresh**. Like the `VR-01` scenario, this hides exactly what the feature exists to show.

**Failure scenario (verified by reproduction, throwaway vitest against the real `applyHealthVersionResult` and `fake-indexeddb`, since deleted):**
1. A check at `realNow + 7h` (skewed clock) stores `1.0.4`.
2. The clock is corrected, and the server is upgraded to `1.1.0`.
3. Checks at `realNow + 1 min`, `30 min`, `2 h` and `6 h` each report `1.1.0`.
4. The stored meta is still `{"version":"1.0.4","observed_at":"2026-12-21T19:00:00.000Z",…}`, and `expect(meta?.version).toBe("1.1.0")` fails.

**Suggested fix.** *Invariant: a stored attempt timestamp may suppress a result only when it truly comes from a newer attempt. A timestamp in the future, relative to the writer's current clock, must never suppress an update.* For example:
- treat `existing.last_attempt_at > nowMs` (with a small slack, for example 5 s) as invalid and let the write proceed; or
- order attempts with a counter that does not depend on the wall clock.

Also make the "(checked …)" age logic treat a future `observed_at` as stale or unknown rather than fresh. **Regression test:** the reproduction above (a skewed write followed by corrected-clock writes), asserting that the newest version wins. It must fail with the fix reverted.

### VI-02 — `sync_error` cycles fetch `/health` twice, and the top-of-cycle branch has no test
**Location:** `frontend/src/sync/engine.ts` `executeSingleCycle`. One fetch is the top-of-cycle `else if (!hasObserved… || connectionState === "sync_error")` branch. The other is the `observeHealthVersionOnly` call on the `pushOutcome.status === "sync_error"` / `pullRes === "sync_error"` returns.

**Problem.** A retry cycle that starts in `sync_error` observes at the top, then usually fails push again and observes a second time before returning. The design says "once per cycle" (§4.4 / `VD-D04`(3)). That is two `/health` requests every 60 s for as long as the error lasts. The top-of-cycle branch also has no test of its own.

**Evidence (verified by revert):** removing `|| this.snapshot.connectionState === "sync_error"` from the top branch leaves `version_display.test.tsx` at 17/17 and the **full** frontend suite at 150/150 passing. `VD-T03`(d) still passes, because the end-of-cycle observation covers the retry. Removing the end-of-cycle observation on push `sync_error` *does* fail `VD-T03`(d), so that path is covered.

**Suggested fix.** *Invariant: each sync cycle performs at most one health-only observation, and any cycle that starts or ends in `sync_error` / `auth_revoked` performs exactly one.* For example, track an `observedThisCycle` flag, or keep only the end-of-cycle observations plus the startup `catch`. Also cover `sync_error` that comes from bootstrap or other non-push/pull paths. **Tests:**
- count `/health` requests in `VD-T03`(d), with exactly 1 per `sync_error` cycle;
- a test where a cycle starts in `sync_error` and then *succeeds*, still observing once.

Revert-prove both.

### VI-03 — The `N-1` transaction is untested
**Location:** `frontend/src/db/clientMeta.ts` `applyHealthVersionResult` (`db.transaction("rw", db.client_meta, …)`); test "handles legacy shapes defensively … enforces atomic N-1 ordering".

**Problem.** `N-1` asked for the read-modify-write to be atomic, with a test that interleaves two writers using a deferred promise. The existing test calls `applyHealthVersionResult` **sequentially** with crafted timestamps. That exercises the stale-attempt guard, but not the transaction.

**Evidence (verified by revert):** replacing the `db.transaction(...)` wrapper with a plain async IIFE leaves all 150 frontend tests passing.

**Suggested fix.** *Invariant: no interleaving of two concurrent `applyHealthVersionResult` calls can leave a stored version older than the newest successful result.* Add a test that starts an `unreadable` apply and pauses it after its read, for example by wrapping `getServerVersionMeta` / `client_meta.get` with a deferred promise. Let a concurrent `version` apply commit, then resume the first one, and assert the newer version survives. It must fail with the transaction removed.

---

## Nit

### VI-04 — The stale-attempt guard is an undocumented deviation from the design
`applyHealthVersionResult` takes a new `attemptStartedAtMs` parameter and drops out-of-order attempts. `last_attempt_at` now stores the attempt *start* time, not the time the result was applied. The `onHealthVersionResult` prop signature also gained a second argument. None of this appears in design §4.4, `VD-D03`, §4.5 (which still shows the one-argument `onHealthVersionResult`), or the `1c` amendment. Write it back, including the `VI-01` rule, in the same commit as the fix.

### VI-05 — `VD-T08` extracts the hash from the first quoted 12-hex string in `sw.js`
`security_and_health.spec.ts` uses `swCode.match(/["']([0-9a-f]{12})["']/)`. Today that string is the build hash. But any other quoted 12-hex literal earlier in `sw.js` would make the test compare the wrong value, so it could pass or fail for the wrong reason. Anchor the match to the cache-name construction, or have the plugin also emit the hash into a small `dist/build-info.json` that the test reads.

### VI-06 — Uncommitted implementation (process)
See the header. Commit before `address-review-findings` so the resolution and the verification pass can cite hashes.

---

## Test-matrix mapping

| Design row | Test | Status |
| :--- | :--- | :--- |
| `VD-T01` | `version_display.test.tsx` "VD-T01: Pure version & mismatch helpers" (5 tests) | ✅ |
| `VD-T02` | "VD-T02: Bounded streaming probe & health version reader" (4 tests, incl. stalled body, oversize CL / stream, `null` body, 404/502) | ✅ (`probe.ts:93-94`, the `!value` chunk guard, uncovered; harmless) |
| `VD-T03` (a)–(e), `N-1` | "VD-T03 & N-1 …" (5 tests) | ⚠️ `VI-02` (no request counting, top branch untested), `VI-03` (transaction untested) |
| `VD-T04` (a)–(g), `VD-T05` | "VD-T04 & VD-T05 …" (3 tests) | ✅ |
| `VD-T06` | `engine_bootstrap_and_restore.test.ts` probe expectation updated | ✅ |
| `VD-T07` | `security_and_health.spec.ts` `1c-T13` header assertions | ✅ (E2E green) |
| `VD-T08` | `security_and_health.spec.ts` "VD-T08: built dist/…" | ✅ (see `VI-05`) |
| `VD-T09` | `test_version_cli_and_health.py` (4 tests incl. `env`-free) | ✅ |
| `VD-T10` | `test_vd_t10_health_version_all_four_branches` | ✅ |

---

## Verification performed

- **`make check`** (tree as reviewed): exit `0`.
  - Backend: `633 passed, 12 deselected`, `TOTAL … 90%`, "All critical core modules meet the >= 90% coverage gate"; second suite 33 passed; 2 passed / 1 skipped.
  - Frontend: `Test Files 18 passed`, `Tests 150 passed`; "All frontend critical (>= 90%) and core (>= 80%) coverage gates passed" (new `CRITICAL_90` entries `probe.ts` and `version.ts` are present and passing).
- **`make test-e2e`:** exit `0`, `18 passed (1.2m)`, including `VD-T08`. The built `dist/sw.js` contains `"0046d590eee6"`.
- **`VI-01` reproduction:** throwaway `zz_vr_repro.test.ts`, which failed with `expected '1.0.4' to be '1.1.0'`. Deleted afterwards.
- **`VI-02` revert:** top-of-cycle `sync_error` condition removed → 150/150 passing. End-of-cycle push observation removed → `VD-T03`(d) fails. `engine.ts` restored from the scratchpad copy and `diff -q` clean.
- **`VI-03` revert:** transaction wrapper removed → 150/150 passing. `clientMeta.ts` restored and `diff -q` clean.
- **Tree check:** after all experiments, `git status` showed only the implementer's original changes (no leftover scratch files).

---

## Resolutions (2026-12-21)

Reviewed implementation committed first at `f1b7e88` (`VI-06`); all findings `VI-01`–`VI-06` addressed on branch `milestone/version-display` with 7 independent revert-proven paths:

- **VI-01** — Fixed.
  - Added `MAX_FUTURE_CLOCK_SKEW_MS = 5_000` and `isVersionObservationStale()` in `frontend/src/sync/version.ts:8,72-82` (returning `true` when `observedAtIso` is invalid, `>= 5 min` old, or `> 5 s` in the future; `formatVersionObservedAt()` also returns `"—"` when `ts - nowMs > MAX_FUTURE_CLOCK_SKEW_MS`), and wired `SystemHealthView.tsx:241-244` to use `isVersionObservationStale()`.
  - Updated `applyHealthVersionResult()` in `frontend/src/db/clientMeta.ts:175-182` so a stored `last_attempt_at` only suppresses an out-of-order attempt when `storedTimestampIsPlausible` (`!Number.isNaN(existingAttemptMs) && existingAttemptMs <= nowMs + MAX_FUTURE_CLOCK_SKEW_MS`), preventing a future-skewed clock from blocking subsequent corrected-clock writes.
  - Tests: `test_vi01_future_last_attempt_at_never_suppresses_corrected_clock_updates` (exact 7 h skewed-clock reproduction + `unreadable` healing) and `VD-T01` / `VD-T04 (a)-(e)` future `observed_at` UI check (`Server v1.0.4 (checked —)`) in `frontend/src/test/unit/version_display.test.tsx`.
  - Evidence: (a) reverted `<= nowMs + MAX_FUTURE_CLOCK_SKEW_MS` in `clientMeta.ts` → `test_vi01_future_last_attempt_at_never_suppresses_corrected_clock_updates` failed (`expected '1.0.4' to be '1.1.0'`); restored → passed; (b) reverted `ts - nowMs > MAX_FUTURE_CLOCK_SKEW_MS` in `version.ts` → `VD-T04 (a)-(e)` failed (`expect(element).toHaveTextContent("Server v1.0.4 (checked —)")`); restored → passed. Fixed lines covered (`version.ts` 100.00% lines / 100.00% branches, `clientMeta.ts` 100.00% lines / 95.06% branches).
- **VI-02** — Fixed.
  - Enforced the per-cycle invariant in `frontend/src/sync/engine.ts` via `observedHealthThisCycle` + `observeHealthVersionOnce()` (`engine.ts:125,606-609,627-662,690-771,806-813`): each sync cycle performs **at most one** health-only observation, and any cycle starting or ending in `sync_error` / `auth_revoked` (including bootstrap `sync_error`/`auth_revoked`, push/pull `sync_error`/`auth_revoked`, unexpected `tryRunLockedCycle` `catch`, and cycles that started in `sync_error` and recovered to `online`) performs **exactly one**.
  - Tests: updated `VD-T03 (d)` (asserting `healthCalls === 1` on transition, `1` on retry, `1` on `sync_error → online` recovery with `1.3.0`, and `0` on steady-state online) and added `test_vi02_bootstrap_sync_error_and_unexpected_cycle_error_observe_health_once` in `frontend/src/test/unit/version_display.test.tsx`.
  - Evidence (4 independent reverts): (a) re-introducing top-of-cycle `sync_error` fetch without `observedHealthThisCycle` → `VD-T03 (d)` failed (`expected 2 to be 1`); (b) removing `if (startedInSyncError)` recovery observation → `VD-T03 (d)` failed (`expected '1.2.0' to be '1.3.0'`); (c) removing bootstrap `sync_error` observation → `test_vi02_bootstrap_sync_error_and_unexpected_cycle_error_observe_health_once` failed (`expected +0 to be 1`); (d) removing `tryRunLockedCycle` `catch` observation → `test_vi02_bootstrap_sync_error_and_unexpected_cycle_error_observe_health_once` failed (`expected +0 to be 1`); restored all → passed. Fixed lines covered (`engine.ts` 97.23% lines / 91.22% branches).
- **VI-03** — Fixed.
  - Added `test_vi03_concurrent_apply_health_version_result_transaction_is_atomic` in `frontend/src/test/unit/version_display.test.tsx`: starts concurrent `unreadable` (`t1`) and `version: "1.1.0"` (`t2`) calls to `applyHealthVersionResult()` while intercepting the first `client_meta.get("server_version")` with chained IDB reads on `client_meta`, proving the RW transaction serializes the read-modify-write so `1.1.0` survives.
  - Evidence: replaced `db.transaction("rw", db.client_meta, async () => ...)` in `frontend/src/db/clientMeta.ts` with a plain async IIFE → `test_vi03_concurrent_apply_health_version_result_transaction_is_atomic` failed (`expected { version: '1.0.4', … } to deeply equal { version: '1.1.0', … }`); restored → passed. Fixed lines covered (`clientMeta.ts` 100.00% lines / 95.06% branches).
- **VI-04** — Fixed.
  - Documented `attemptStartedAtMs`, `last_attempt_at` attempt start-time semantics, transactional out-of-order + `VI-01` future-clock-skew protection (`MAX_FUTURE_CLOCK_SKEW_MS`, `isVersionObservationStale()`), `VI-02` single-observation-per-cycle invariant, and the 2-argument `onHealthVersionResult(result, attemptStartedAtMs)` signature in `docs/design/client-server-version-display.md` (`VD-D03`–`VD-D06`, §4.2, §4.4, §4.5) and `docs/design/1c-client-ui-and-offline-shell.md` (§5.1, §10.4).
- **VI-05** — Fixed.
  - Anchored hash extraction in `VD-T08` (`frontend/src/test/e2e/security_and_health.spec.ts:226-239`) directly to the `smartrss-shell-${BUILD_HASH}-${ORIGIN_TAG}` cache-name construction (supporting both inlined `smartrss-shell-<12-hex>-` and minified template variable bindings where the prefix identifier is verified to equal `"smartrss-shell-"`). Verified green in `make test-e2e` (`18/18`).
- **VI-06** — Fixed.
  - Committed the reviewed implementation tree at `f1b7e88` on `milestone/version-display` prior to applying the `VI-01`–`VI-05` fixes, then committed the resolutions and synced docs on top.

### Verification (`make check` & `make test-e2e` after fixes)
- **`make check`**: exited `0`.
  - Backend: `633 passed, 12 deselected`, `TOTAL 90%`, all critical core modules `>= 90%`.
  - `client-runner`: `33 passed`, `TOTAL 95%`; `eval-hhem`: `2 passed, 1 skipped`.
  - Frontend: `eslint` + `prettier` + `tsc --noEmit` clean; `18` test files / `153 passed`; all `CRITICAL_90` and `CORE_80` gates passed (`version.ts` `100.00%`/`100.00%`, `probe.ts` `98.93%`/`95.16%`, `engine.ts` `97.23%`/`91.22%`, `clientMeta.ts` `100.00%`/`95.06%`).
- **`make test-e2e`**: exited `0`, `18 passed (1.1m)` including `VD-T07` and the anchored `VD-T08` build-artifact check.

---

## Verification pass (2026-12-21)

- **Verifier:** Claude Code (Opus 5.5)
- **Scope:** `f1b7e88` (implementation) and `b8091a3` (resolutions) on `milestone/version-display`. The tree was clean at the start and end of the pass.
- **`make check`:** exit `0`. The figures match the resolution's.
  - Backend: `633 passed, 12 deselected`, `TOTAL 90%`, all critical modules ≥ 90%. Client runner: 33 passed. HHEM: 2 passed, 1 skipped.
  - Frontend: 18 files / **153 passed** (was 150; +3 new tests).
  - Gates: `engine.ts` 97.23% / 91.22%, `probe.ts` 98.93% / 95.16%, `version.ts` 100% / 100%, `clientMeta.ts` 100% / 95.06%. All `CRITICAL_90` / `CORE_80` gates pass.
- **`make test-e2e`:** exit `0`, `18 passed (1.1m)`, including the anchored `VD-T08`.

| Finding | Verdict | Evidence (each revert run against `version_display.test.tsx`; the file is restored from a scratchpad copy and `diff -q` is clean after each) |
| :--- | :--- | :--- |
| `VI-01` | ✅ resolved | **(a)** Guard `existingAttemptMs <= nowMs + MAX_FUTURE_CLOCK_SKEW_MS` → `true`: `test_vi01_future_last_attempt_at_never_suppresses_corrected_clock_updates` **fails**. This is the original 7 h-skew reproduction, now passing with the fix. **(b)** `formatVersionObservedAt` future-skew clause removed: `VD-T01` relative-time test and `VD-T04 (a)-(e)` **fail**. **(c)** `isVersionObservationStale` future-skew clause removed: the same two tests **fail**. The fix restores the invariant on all three paths (write guard, age label, stale flag). |
| `VI-02` | ⚠️ partially resolved | The per-cycle structure is correct. Every `return` in `executeSingleCycle` (`engine.ts:632-771`) observes at most once, and cycles that start or end in `sync_error` / `auth_revoked` observe on every exit path. Reverts: **(b)** recovery observation removed → `VD-T03 (d)` **fails**. **(c)** bootstrap observation removed → `test_vi02_bootstrap…` **fails**. **(d)** `tryRunLockedCycle` `catch` observation removed → `test_vi02_bootstrap…` **fails**. **Gap:** **(a)** removing the at-most-once guard itself (`if (this.observedHealthThisCycle) return;` in `observeHealthVersionOnce`) → **153/153 still pass**, even on the full suite. See `VI-02-F1`. |
| `VI-03` | ✅ resolved | Transaction replaced by a plain async IIFE (type-checks clean): `test_vi03_concurrent_apply_health_version_result_transaction_is_atomic` **fails**. Restored → passes. |
| `VI-04` | ✅ resolved | The design covers `attemptStartedAtMs`, start-time `last_attempt_at`, `MAX_FUTURE_CLOCK_SKEW_MS`, `isVersionObservationStale`, the once-per-cycle invariant and the 2-argument `onHealthVersionResult` (§4.2, §4.4, §4.5, `VD-D03`–`VD-D06`; 23 references). The `1c` `client_meta` / System Health text is updated. |
| `VI-05` | ✅ resolved | `VD-T08` reads the hash from the `smartrss-shell-…` cache-name construction. Green in `make test-e2e`. |
| `VI-06` | ✅ resolved | Implementation committed at `f1b7e88` before the fixes. Resolutions are in `b8091a3`. |

### Follow-ups
- **`VI-02-F1` (Minor, test gap) — the at-most-once guard in `observeHealthVersionOnce` is untested.**
  - **What the guard prevents:** a second `/health` fetch in the same cycle. That happens when a cycle performs one observation and then exits through another. The concrete case: the **first cycle of a session** runs the one-shot observation (`engine.ts:662`), then push returns `422` (`:726`) or pull returns `sync_error` (`:749`). The `tryRunLockedCycle` `catch` after an in-cycle observation is another.
  - **What the existing test covers:** the resolution's revert (a) re-added a top-of-cycle fetch, which proves the *old* bug stays fixed. It does not exercise the guard. `VD-T03 (d)` counts `/health` only on cycles where the one-shot has already been used.
  - **Expected fix (invariant: no cycle performs more than one health-only observation, whatever combination of exits it takes):** add a test where the **first** cycle after pairing / startup hits a push `422` (and one where pull hits `sync_error`), asserting `healthCalls === 1` for that cycle. It must fail with the guard removed.

### Residual risks
None besides `VI-02-F1`. The owner may accept `VI-02-F1` as a residual test gap instead of sending it back: the code is correct by inspection, and the worst case is one extra unauthenticated `/health` request in the first cycle of a session.

### Drift checks
- `docs/README.md` has one row each for the design, the design review and this review.
- `AGENTS.md`, `README.md`, `docs/design/README.md` and the design header all say `Implemented` / pending implementation review, which is consistent.
- The `CRITICAL_90` entries match design `VD-D08`.
- No untracked files.

---

## Resolutions — Pass 2 (`VI-02-F1`, 2026-12-21)

- **VI-02-F1** — Fixed.
  - Added `test_vi02_f1_at_most_once_guard_on_first_cycle_push_pull_and_catch_errors` in `frontend/src/test/unit/version_display.test.tsx`, testing all four multi-exit single-cycle combinations: (1) first session cycle after pairing hitting push `422` (`sync_error`), (2) first session cycle hitting pull `500` (`sync_error`), (3) first session cycle hitting an unexpected error in `tryRunLockedCycle` `catch`, and (4) `detached` recovery probe (`probeServerReachability` sets `observedHealthThisCycle = true`) followed by push `422`, asserting `healthCalls === 1` (and `devicesCalls === 0` for cases 1–3) and `server_version === "1.1.0"` in each case.
  - Evidence: removed only `if (this.observedHealthThisCycle) { return; }` from `observeHealthVersionOnce()` (`frontend/src/sync/engine.ts:806-808`) → `test_vi02_f1_at_most_once_guard_on_first_cycle_push_pull_and_catch_errors` failed (`AssertionError: expected 2 to be 1`); restored → passed. Fixed lines covered (`engine.ts` `97.23%` lines / `91.16%` branches).
- **`make check` (pass 2)**: exited `0` — backend `633 passed, 12 deselected`, `TOTAL 90%`, all critical gates `>= 90%`; `client-runner` `33 passed` (`95%`); `eval-hhem` `2 passed, 1 skipped`; frontend `18` files / `154 passed`, all `CRITICAL_90` and `CORE_80` gates passed (`version.ts` `100.00%`/`100.00%`, `probe.ts` `98.93%`/`95.16%`, `engine.ts` `97.23%`/`91.16%`, `clientMeta.ts` `100.00%`/`95.06%`).

---

## Verification pass 2 (2026-12-21)

- **Verifier:** Claude Code (Opus 5.5)
- **Scope:** `9e5292d` (`VI-02-F1`). It is test-only: `version_display.test.tsx` +164 lines, plus review and index docs. No production code changed since pass 1 (`b8091a3`).
- **`make check`:** exit `0`.
  - Backend: `633 passed, 12 deselected`, `TOTAL 90%`, all critical modules ≥ 90%.
  - Frontend: **154 passed** (153 + the new test). All gates pass; `engine.ts` 97.23% / 91.16%. The 0.06-point branch difference from pass 1 is run-to-run variation, with no code change.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `VI-02-F1` | ✅ resolved | `test_vi02_f1_at_most_once_guard_on_first_cycle_push_pull_and_catch_errors` covers four cases: first cycle + push `422`, first cycle + pull `sync_error`, first cycle + `tryRunLockedCycle` `catch`, and detached-recovery probe + push `422`. **Revert:** only `if (this.observedHealthThisCycle) { return; }` removed from `observeHealthVersionOnce` → the test **fails** (`expected 2 to be 1`). Restored → passes; `diff -q` clean. |
| `VI-02` | ✅ resolved | All four fixed paths are now revert-proven: (a) through `VI-02-F1`, (b)–(d) in pass 1. |

**Result:** every finding, `VI-01`–`VI-06` plus `VI-02-F1`, is resolved. There are no residual risks. The milestone is ready for the owner's implementation-approval decision.

**Owner decision (2026-12-21):** the project owner **approved** the implementation (`Implementation Approved`).
