# Design Review: Daemon Pipeline Run Windows

- **Date:** 2026-12-20
- **Scope:** [`docs/design/daemon-pipeline-run-windows.md`](../design/daemon-pipeline-run-windows.md) (status *In Design Review*) at `290a30c` on branch `design/daemon-run-windows`
- **Specs checked:** `requirements.md` (`NFR-OPS-01`), `data-model.md` §4.9, `1a` §8.3, ADR 0003, `development-process.md`, `review-checklist.md`; code read against the design: `worker/runner.py`, `worker/llm_slot.py`, `jobs/metrics.py`, `jobs/queue.py`, `db/models.py`, `frontend/src/components/health/SystemHealthView.tsx`
- **Reviewer:** Claude Code (Opus 5.5)
- **Finding prefix:** `DW-`
- **Status:** Verified (2026-12-20) — all `DW-01`–`DW-11`, follow-up `DW-01-F1` and notes `N-1`–`N-3` resolved over 2 passes; design **Approved** by project owner 2026-12-20

---

## Review outcome

**What's solid.** The design picks the right approach (Option A, reusing `_RunCounters` and the counting code that `run-once` already uses). It also gets the hard parts of an in-process telemetry window right:
- Counters, stages and notes are reset in place with no `await` in between (`DW-D05`). I grepped every `counters.* +=` in `worker/`: none reads a value, then awaits, then writes it back. So the "no lost or double-counted increment" claim holds for today's code.
- Every write is fenced on `status = 'running'`, and `rowcount = 0` is handled (`C3`).
- Durations are clamped to INT32.
- The design fixes an existing supervisor bug: today, when `all_io_dead` is true, `stop` is never set. The LLM task then keeps running until the 30 s grace runs out and is cancelled (`runner.py:1087-1115`).
- The `run-once` fatal-path fix is real: `runner.py:752-783` drops `items_researched`, `audio_*` and `notes`.
- Shadow jobs stay isolated. `execute_shadow_enrich_job_with_breaker` never touches `chat_breaker` (`llm_slot.py:1717`), so `on_open` cannot be triggered by a shadow trial.

**Production data check.** I ran a read-only query on the `loveland` `stage_metrics` for the last 7 days. Of 169 hours, 7 had at least one failed job (8 failures out of 10,627 jobs). The "`jobs_failed > 0` → `partial`" rule therefore leaves about 96 % of hourly windows `completed`, so the status column will still carry signal.

**Main risks.** All of them sit on recovery and shutdown paths, not the happy path:
1. A window whose row was never persisted is silently dropped at rollover. That leaves a gap, and the owner decided in `DW-Q2` that a gap means downtime (`DW-01`).
2. In production, recovered or late-created rows are stamped with the DB clock at the moment of recovery, not at the window boundary. Their counts and intervals then disagree, and the fake-clock tests never exercise the production stamping path (`DW-02`).
3. A crash (`all_io_dead`) and a rollover cancelled during shutdown are both recorded as something they are not (`DW-03`, `DW-04`).

| Severity | Count | IDs |
| :--- | :---: | :--- |
| Blocker | 0 | — |
| Major | 1 | `DW-01` |
| Minor | 6 | `DW-02`–`DW-07` |
| Nit | 4 | `DW-08`–`DW-11` |

**Recommendation:** Approve after `DW-01` is resolved and `DW-02`–`DW-07` are addressed or explicitly accepted. No ADR is needed, and no change to the schema or the sync surface.

### Claims verified vs. inferred
- **Verified (code or data):**
  - `pipeline_runs.started_at` has `server_default now()` and is `NOT NULL` (`models.py:356`).
  - `duration_ms` is `INT4`.
  - `finalize_pipeline_run` uses `assert` and the Python clock (`metrics.py:96-99`).
  - The fatal-path counters are missing (`runner.py:752`).
  - `all_io_dead` does not set `stop` (`runner.py:1087`).
  - Breaker probes run whether or not a job is queued, so `is_open` clears once the LLM recovers even with an empty queue (`llm_slot.py:1473-1494`).
  - Shadow jobs do not use `chat_breaker`.
  - No counter increment spans an `await`.
  - The System Health view fetches once on mount and never polls (`SystemHealthView.tsx:67`).
  - The hourly failure rate on `loveland` is as stated above.
- **Inferred, not run:** that the sweep SQL (`make_interval(mins => CAST(... AS int))`, `concat_ws`, `LEAST`/`FLOOR` → `int`) is valid PostgreSQL 16. These are standard functions, but `DW-T07`/`DW-T15` should confirm it.

---

## Major

### DW-01 — A window that is never persisted is silently dropped at rollover, which looks like downtime
**Location:** §4.4 Step B (`If snap.run_id is not None: finalize …`), Step A's `now >= window_end` branch, and the state diagram (`DroppedPending → Unpersisted`, `Unpersisted → RolloverPending`).

**Problem.** Step B finalizes the snapshot only when `snap.run_id is not None`. When the window reaches its boundary with `run_id = None`, the snapshot (its counters, stages, notes and `checkpoint_failures`) is thrown away and no row is written. The window can reach that state in several ways:
- the startup insert failed (`Unpersisted`) and every later Step C insert failed too;
- `pending_finalize` was dropped after 3 attempts;
- Step A committed only the pending finalize because `now >= window_end` (the window created after `snapshot_and_reset` never got a row).

The shutdown path already handles this case (§4.5 "insert and immediately finalize"). Rollover does not.

**Failure scenario.** `W=60`. At 14:00 the rollover transaction fails (for example, PostgreSQL restarts or the connection pool is exhausted), and the next two ticks fail as well. `pending_finalize` is dropped at about 14:03 and `checkpoint_failures = 3`. The Step C inserts at 14:04 and later also fail until the DB recovers at 15:00:30. At 15:00 Step B takes the 14:00 window's snapshot with `run_id = None` and discards it, including `checkpoint_failed=…`, the one piece of evidence of what happened. The panel then shows no row for 14:00–15:00, which under `DW-Q2` means the daemon was down. In fact the daemon was up and retrying, and it may even have processed jobs if the outage was limited to the telemetry write path.

**Suggested fix.** In Step B, when `snap.run_id is None`, insert and finalize the snapshot in the same transaction as the next window's `create_pipeline_run`, the same way the shutdown path does. Use explicit `started_at=snap.started_at` and `finished_at=snap.finished_at` (see `DW-02`). Choose its status by the §5.4 rules, and always include `checkpoint_failed=N` when N > 0. As an alternative, document that a gap can also mean "the DB was unreachable", but that weakens `DW-Q2`.

**Test.** Extend `DW-T08`: inject failures so the rollover retries are exhausted and the next-window insert also fails until after the following boundary. Assert that a row exists for every elapsed window, with `checkpoint_failed` in its `notes`.

---

## Minor

### DW-02 — In production, recovered and late-created rows get DB-clock timestamps from the time of recovery, so their intervals no longer match their counts. The tests never take this path.
**Location:** §2.3 `DW-D02`; §4.4 Step A (`finished_at=… if custom_clock else None`), Steps B and C, and "ReopenAfterSweep" (`started_at=… only when a custom now_fn is injected, else DB now()`); §10 `DW-T04`–`DW-T09`.

**Problem.** Window *boundaries* come from the worker clock (`now_fn()`), but in production the row *timestamps* come from PostgreSQL `now()` at the moment the write succeeds. On the happy path the two agree to within milliseconds. On every recovery path they do not:
- **Pending-finalize retry:** the old row's `finished_at` is the retry time (up to 2 ticks late) rather than `snapshot.finished_at`. The new row's `started_at` is also the retry time, yet it already holds every count since the boundary.
- **Late insert after a startup DB blip:** `started_at` is the time of the first successful tick, but the counters include everything since `window_started_at`.
- **Step A with `now >= window_end`:** the old row's duration covers two windows.

On top of that, every fake-clock test (`DW-T04`–`DW-T09`) passes explicit timestamps. So the `started_at=None` / `finished_at=None` code paths that production actually uses are never exercised for the `R1.finished_at == R2.started_at` invariant. The "§9 `C5`" claim that this "eliminates worker-vs-DB clock skew" also overstates things: rollover *timing* is still decided by the worker clock. That is harmless here, because the `db` and `worker` containers share one host kernel clock, but the design should say so.

**Suggested fix.**
- Pick one rule. Either:
  - **(a)** on recovery paths, always write the snapshot's or window's own boundaries explicitly (`started_at=window.window_started_at`, `finished_at=snap.finished_at`). C5 risk is negligible because the clocks are the same host clock, and the sweep's 5-minute grace absorbs any skew. Or:
  - **(b)** keep DB `now()` everywhere and state in `data-model.md` §4.9 that a recovered row's interval is approximate.
- Option (a) is simpler and more accurate.
- Also explain in `DW-D02` why mixing the two clocks is acceptable here.

**Test.** Add one integration test with no `now_fn` injection: roll over twice using a short real window (or by forcing `window_end` into the past) and assert `R1.finished_at == R2.started_at` and `duration_ms ≈ finished_at - started_at`. If option (a) is chosen, also test a retry recovery and assert `R1.finished_at == snapshot.finished_at`.

### DW-03 — `all_io_dead` is a crash, but it is recorded as a clean `partial`/`worker_shutdown`
**Location:** §4.5 step 1 and step 4; `DW-D08`; `DW-T06`.

**Problem.** When every I/O worker task dies, `run_worker_daemon` raises `RuntimeError` (`runner.py:1138`), the container exits non-zero, and Docker restarts it. Under the design, the window is still finalized as `partial` with note `worker_shutdown`. In the panel that looks exactly like a routine `make up` restart. The one abnormal-exit signal the supervisor has is therefore lost from the very view meant to show pipeline health.

**Suggested fix.** On `all_io_dead`, finalize with `status='failed'` and note `io_workers_dead` (or `worker_crashed`) instead of `worker_shutdown`. Add the note to the §5.4 table and to the UI notes list.

**Test.** In `DW-T06`, in the `all_io_dead` case, assert `status='failed'` and the new note.

### DW-04 — A rollover cancelled during shutdown loses its snapshot, and the old row is later swept as `failed`/`worker_lost`
**Location:** §4.4 Step B (`snapshot_and_reset` runs first; `pending_finalize` is stored only in the `except Exception` handler); §4.5 step 2 (the window task is cancelled after ≤ 5 s).

**Problem.** `snapshot_and_reset` sets `run_id = None` and zeroes the live state *before* the rollover transaction runs. If the supervisor cancels `run_window_task` while that transaction is in flight, `CancelledError` (a `BaseException`) skips `except Exception`. The snapshot exists only in a local variable, so it is lost. `finalize_on_shutdown` then sees `pending_finalize is None`. The old row stays `running` until the reaper sweeps it as `failed`/`worker_lost` 5 minutes after the window ends, and the counts since its last checkpoint are lost. The window is narrow (stop has to coincide with a rollover write that hangs for more than 5 s, for example a slow DB), but the result is a graceful stop recorded as a crash.

**Suggested fix.** Set `window.pending_finalize = _PendingFinalize(snap, attempts=1)` inside the same synchronous block as `snapshot_and_reset` (before the first `await`), and clear it only after a successful commit. Then `finalize_on_shutdown` always sees it.

**Test.** A unit or integration test that blocks the rollover transaction (for example, by holding a row lock on the old row), sets `stop`, and asserts that shutdown finalizes the old row with its snapshot counters rather than leaving it `running`.

### DW-05 — The orphan sweep runs inside the critical reaper transaction without isolation
**Location:** §6.2 ("Inside `reap_stale_leases`'s existing `LOCK_REAPER` transaction (right before `await session.commit()`)").

**Problem.** `reap_stale_leases` (`queue.py:1119-1190`) is critical-path lease recovery and a `CRITICAL_MODULES` member. Adding a telemetry `UPDATE` to the same transaction means any error from that statement rolls back all lease reaping for that pass and every later pass until the error is fixed. Examples: a future constraint, a schema mismatch while `pipeline_runs` is being altered, or a bug in the clamp. The design guards against one failure (INT32 overflow, `DW-D04`) but not the general one. It is the same coupling pattern the dead-letter hooks avoid by running *after* commit.

**Suggested fix.** Wrap the sweep in `async with session.begin_nested():` and catch/log `Exception` (the module already uses `begin_nested` at `queue.py:1332`). Alternatively, run it in its own short transaction after the reaper commits, still under the reaper's cadence.

**Test.** Make the sweep raise (monkeypatch it, or set up a bad state) and assert that stale leases are still requeued in the same pass and that `orphaned_runs_swept == 0`.

### DW-06 — The "`<elapsed> so far`" duration and the running row's counters are frozen at page load
**Location:** §1.2 item 2 ("live daemon liveness and in-window progress"), §7.2 item 5, `DW-D09`.

**Problem.** `SystemHealthView` calls `loadAll()` once, on mount (`SystemHealthView.tsx:67`). It has no polling and no ticking re-render. So "12m 30s so far" stays fixed until the user navigates away and back, and the running row's counters are equally stale. The page then shows a precise, authoritative-looking figure that is wrong, which undercuts the liveness goal behind `DW-Q2`.

**Suggested fix.** Either:
- add a lightweight timer (for example a 15–30 s `setInterval` that updates `nowMs` state while a `running` row is shown) and optionally a periodic refetch of `/system/health` while the tab is visible; or
- render the running row as "running since HH:MM" plus "as of <loaded time>" instead of a live-looking elapsed value.

**Test.** In `DW-T12`, use fake timers to advance time and assert that the rendered elapsed value changes (or, if the static option is chosen, assert the static format).

### DW-07 — The shutdown timing budget leaves out existing unbounded steps, and the last thing in the sequence is the run-window finalize
**Location:** §4.5 "Timing budget check" (5 + 30 + 3 = 38 s < 40 s).

**Problem.** The 38 s total leaves out:
- the `release_job_on_shutdown` DB calls made inside cancelled I/O tasks' `except CancelledError` handlers, during `gather` after the 30 s timeout (`runner.py:1043-1052`);
- the `in_flight` release loop (one session and transaction per job, with no timeout; each could wait up to the pool's `pool_timeout` if the DB is slow);
- `checker.check` inside the finalize;
- `cli.py` engine and HTTP client disposal.

Because the run-window finalize runs last, any overrun means Docker's SIGKILL at 40 s lands exactly there. The row stays `running` and is later swept as `failed`/`worker_lost`, so a routine deploy looks like a crash. LLM jobs regularly run longer than 30 s, so the "cancel after grace" path is common on deploy.

**Suggested fix.** Before draining the worker group, perform one checkpoint right after `stop` (bounded to about 1 s), so a SIGKILL loses almost nothing. Bound the `in_flight` release loop with a single overall `wait_for`. Restate the budget with every step listed, or reduce the run-window wait to `min(grace, 2 s)`.

**Test.** In `DW-T06`, use a job that ignores cancellation for N seconds and assert that the window row is still finalized (or at least checkpointed) within a 40 s simulated budget.

---

## Nit

### DW-08 — The minute-formatting rule is stated two ways
§7.2 item 5, the `< 3_600_000` bullet, offers both "omitting `0s`" and "always `Xm Ys` when `seconds > 0`". Pick one. Also round to the nearest second before choosing units. Otherwise DB-clock windows of 3,599,998 ms and 3,600,004 ms render as "59m 59s" and "1h 0m" in adjacent rows.

### DW-09 — `create_pipeline_run(started_at=None)` must leave the attribute out, not set it to `None`
§6.1 item 1. Passing `started_at=None` into the `PipelineRun(...)` constructor makes SQLAlchemy send an explicit `NULL`, which violates `NOT NULL`; the `server_default` applies only when the attribute is left unset. The design also needs to read the generated value back (`await session.refresh(run, ["started_at"])`, or `eager_defaults`). State this so the implementation does not hit it.

### DW-10 — `finalize_pipeline_run` returning `PipelineRun | None` will ripple into `run_worker_once`
§6.1 item 3. `run_worker_once` uses `finalized.duration_ms` (`runner.py:846`). Changing the return type to Optional forces new `None` handling in a `cron_cli` path that can never get `None`. Use `typing.overload` on `require_running: Literal[True]` / `Literal[False]`, or add a separate `finalize_pipeline_run_fenced`, so the `cron_cli` contract stays non-Optional.

### DW-11 — "Safe under multiple daemon replicas" overstates what is supported
§6.2. `1a` §8.3 and ADR 0001 assume one daemon (global LLM concurrency = 1). With two replicas, each one writes its own row per window, so the 10-row panel covers half the time and the counts are split between rows. Either say "single daemon assumed; replicas produce one row each per window", or drop the claim.

---

## Questions for the owner

- **Q-A (relates to `DW-03`):** Should a supervisor crash (`all_io_dead`) be recorded as `failed` (recommended) or `partial`?
  - **Owner decision (2026-12-20):** **`failed`** with note **`io_workers_dead`**.
- **Q-B (orphan detection latency):** After a SIGKILL, OOM or power loss followed by a restart, the old row stays `running` next to the new one for up to `W + 5` min (65 min at the default). The panel then shows two "running … so far" rows. Under the single-daemon assumption, the daemon could sweep *every* `scheduler_window` row still `running` at startup, before opening its own row. That would close the old row within seconds as `failed`/`worker_lost`. Accept the 65-minute delay, or add a startup sweep (which breaks the replica-safety claim in `DW-11`)?
  - **Owner decision (2026-12-20):** **Add a startup sweep** on daemon start (under the single-daemon assumption) to close any prior `running` `scheduler_window` rows immediately as `failed`/`worker_lost`, while keeping the periodic `W + 5` min reaper sweep as the safety net (for crashes without restart or switches to cron mode).
- **Q-C (`DW-01` alternative):** Should a gap in the panel strictly mean "daemon down" (fix as suggested), or "daemon down or DB unreachable" (document only)?
  - **Owner decision (2026-12-20):** **Fix `DW-01`** — insert and finalize unpersisted windows on rollover (with `checkpoint_failed=N`) so a gap strictly means daemon downtime.

---

## Resolutions (2026-12-20)

All 11 design review findings (`DW-01`–`DW-11`) and all 3 owner decisions (`Q-A`–`Q-C`) have been incorporated into [`docs/design/daemon-pipeline-run-windows.md`](../design/daemon-pipeline-run-windows.md). This is a design-only review (no application code written yet); every finding maps to updated spec sections and concrete test cases (`DW-T01`–`DW-T18`).

- **DW-01** *(Major, `Q-C`)* — Fixed. Added `insert_finalized_pipeline_run()` (§6.1 item 4) and a shared `_persist_snapshot_finalized()` helper (§4.4) used across Step A, Step B, and shutdown: whenever `snap.run_id is None` (startup DB blip, dropped rollover, or Step A's `now >= window_end` branch), rollover inserts and finalizes the elapsed window in the same transaction as the next window's `create_pipeline_run` using explicit `started_at=snap.started_at`, `finished_at=snap.finished_at`, §5.4 status rules, and `checkpoint_failed=N` when `N > 0`. Updated the §4.3 state diagram and extended `DW-T08` to prove every elapsed window produces a row after exhausted rollover retries + continued Step C failures past the following boundary.
- **DW-02** *(Minor)* — Fixed (Option (a)). Clarified `DW-D02` (§2.3), §4.4 Steps A/B/C, §6.1, and §9 `C5`: happy-path open and normal rollover (`now_fn is None`) omit `started_at` / pass `finished_at=None` so PostgreSQL transaction `now()` makes `R1.finished_at == R2.started_at` identically; **every** recovery or late-write path (Step A retry, Step C late insert, unpersisted rollover/shutdown insert) explicitly writes `started_at=window.window_started_at` / `snap.started_at` and `finished_at=snap.finished_at` so stored intervals match their counts. Documented why sharing the single host kernel clock (`ADR 0001`) + 5-minute grace makes this safe. Added real-clock (`now_fn=None`) integration test **`DW-T17`** covering both happy-path rollover (`R1.finished_at == R2.started_at`) and retry recovery (`R1.finished_at == snapshot.finished_at`).
- **DW-03** *(Minor, `Q-A`)* — Fixed. On `all_io_dead`, `run_worker_daemon` sets `stop` and finalizes the window with **`status='failed'`** and note **`io_workers_dead`** instead of `partial`/`worker_shutdown` (`DW-D08`, §4.5 steps 1 & 6, §5.4 status table, §7.2 UI notes list). Extended `DW-T06` to assert `status='failed'` and `'io_workers_dead'` in `notes`.
- **DW-04** *(Minor)* — Fixed. `snapshot_and_reset(now, queue_pending=True)` now synchronously stores `self.pending_finalize = _PendingFinalize(snapshot=snap, failures=0)` **before the first `await`** (§4.1, §4.2 step 5, §4.4 Step B, `DW-D05`), clearing `pending_finalize` only after `await session.commit()` succeeds (and incrementing `failures` only inside `except Exception`, not `CancelledError`). Thus cancellation mid-rollover leaves `pending_finalize` intact for `finalize_on_shutdown()` to flush cleanly. Added **`DW-T18`** (blocking rollover with a PG `FOR UPDATE` row lock, setting `stop`, releasing the lock, and asserting `finalize_on_shutdown` finalizes the old row with its snapshot counters/stages).
- **DW-05** *(Minor)* — Fixed. Wrapped `sweep_orphaned_window_runs(...)` inside `async with session.begin_nested():` (PostgreSQL `SAVEPOINT`) with `except Exception` logging in `reap_stale_leases` (§6.2, `DW-D10`, §9 `L1`/`T1`–`T4`), so no telemetry failure can ever roll back critical lease recovery. Extended `DW-T07` with a savepoint-isolation test injecting an exception into `sweep_orphaned_window_runs` and asserting stale leases are still requeued with `orphaned_runs_swept == 0`.
- **DW-06** *(Minor)* — Fixed. Added a `15 s` `nowMs` tick timer and a `60 s` visibility-gated lightweight `apiClient.getSystemHealth()` refresh in `SystemHealthView.tsx` active only while any row has `status === "running"` (§7.2 item 6, `DW-D09`). Extended `DW-T12` with Vitest fake-timer assertions proving live `"… so far"` updates, 60 s counter refresh when visible, and no firing when hidden or when no row is `running`.
- **DW-07** *(Minor)* — Fixed. Added an explicit complete shutdown timing budget in §4.5 (`1.5 s` aux wait + `0.5 s` aux cancel gather + `1.0 s` pre-drain safety checkpoint + `30.0 s` worker grace + `2.0 s` bounded cancel gather + `2.0 s` overall `wait_for` on `in_flight` release loop + `2.0 s` overall `wait_for` on `finalize_on_shutdown` using cached `checker.check` + `1.0 s` adapter/engine close = `40.0 s` worst-case, fitting Docker's `stop_grace_period: 40s`, with the pre-drain checkpoint protecting live counts even on extreme DB stall). Extended `DW-T06` to test a slow job exceeding a tight grace timeout and verify both the pre-drain checkpoint and bounded finalization.
- **DW-08** *(Nit)* — Fixed. Specified a single unambiguous rounded duration rule in §7.2 item 5 (`< 995 ms` → `Xms`, `< 59_950 ms` → `X.Xs`, else round to nearest second: `< 3600 s` → `Xm` when `secs == 0` else `Xm Ys`, `>= 3600 s` → `Xh Ym`, so `3_599_998 ms` and `3_600_004 ms` both render as `1h 0m`). Added boundary test inputs to `DW-T12`.
- **DW-09** *(Nit)* — Fixed. Specified in §6.1 item 1 that `create_pipeline_run` omits `started_at` from `PipelineRun(...)` kwargs when `started_at is None` (never passing `None` into a `NOT NULL` column) so PostgreSQL `server_default=now()` fires, and calls `await session.refresh(run, ["started_at"])` after `flush()`. Exercised directly in `DW-T17`.
- **DW-10** *(Nit)* — Fixed. Kept `finalize_pipeline_run(...) -> PipelineRun` strictly non-Optional for `cron_cli` (`run_worker_once`), and introduced a dedicated `finalize_pipeline_run_fenced(...) -> PipelineRun | None` for daemon windows sharing one internal counter/duration helper (`DW-D03`, §6.1 item 3).
- **DW-11** *(Nit, `Q-B`)* — Fixed. Removed the overstated multi-replica safety claim, documented SmartRSS's single-daemon assumption explicitly (`1a` §8.3, ADR 0001), and added a startup orphan sweep (`sweep_orphaned_window_runs(..., sweep_all_running=True)`, guarded by `startup_sweep_done` before the daemon opens its own first row, inside a `SAVEPOINT`) so restarted daemons close prior crashed `running` rows immediately as `failed`/`worker_lost` (§1.2, §4.4 step 1, §6.1 item 5, §6.2, `DW-D10`, `DW-T07`).

**Baseline verification (`make check`, design-only branch — zero application code modified since `290a30c`):**
- Backend: `601 passed` (`12 deselected`), `90%` total coverage, critical gate OK `53/53 >= 90%` (lowest: `src/smartrss/worker/stages/extract_content.py` `90.14%`)
- Client runner: `33 passed`, `95%`
- `eval-hhem`: `2 passed, 1 skipped`
- Frontend: `129 passed` (`16 files`), `89.75%` lines / `89.95%` branches, critical/core gates OK (lowest critical: `src/security/sanitizeHtml.ts` `90.00%` branches)

---

## Verification pass (2026-12-20)

- **Verifier:** Claude Code (Opus 5.5), in a separate session from the resolution.
- **Scope:** resolution commit `cc8a6b8`; `docs/design/daemon-pipeline-run-windows.md` re-read in full and diffed against `290a30c`.
- **Kind of review:** design only. No application code changed, so the revert-the-fix checks do not apply. Each verdict below rests on the spec text and on the test that the spec commits to.

**`make check` (exit 0):** the results match the baseline recorded in the resolution.

| Suite | Result | Coverage | Gates |
| :--- | :--- | :--- | :--- |
| Backend | `601 passed`, `12 deselected` | `90%` | critical gate OK |
| Client runner | `33 passed` | `95%` | — |
| `eval-hhem` | `2 passed, 1 skipped` | — | — |
| Frontend | `129 passed` (16 files) | `89.75%` lines / `89.97%` branches | critical and core gates OK |

The frontend branch figure differs from the recorded `89.95%` by less than 0.1 point, which is normal variation.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `DW-01` (Major) | ⚠️ partially resolved | **Fixed:** `_persist_snapshot_finalized` and `insert_finalized_pipeline_run` (§4.4, §6.1 item 4) now persist a snapshot whose `run_id` is `None` at rollover, at shutdown and in Step A's `now >= window_end` branch. `DW-T08(b)` was extended to cover this. **Still open:** a pending snapshot is still **dropped** after 3 failed Step A attempts (§4.4 Step A; §9 `L4`: "dropped after 3 consecutive failures"), and an older pending snapshot is dropped by Step B's defensive branch. Both paths lose a window → `DW-01-F1`. |
| `DW-02` | ✅ resolved | `DW-D02` defines a single stamping rule: DB `now()` on the happy path, and explicit `window_started_at` / `snap.finished_at` on every recovery or late-insert path (Steps A, B and C, and shutdown). The clock rationale is documented in `C5`. `DW-T17` exercises the real-clock path (`now_fn=None`), covering both rollover and retry recovery. |
| `DW-03` | ✅ resolved | `all_io_dead` → `stop.set()`, then `forced_status="failed"` with note `io_workers_dead` (§4.5 steps 1 and 6). Also updated: §5.4 table, notes list, UI notes list, `DW-T06(b)`. Owner decision `Q-A` is recorded. |
| `DW-04` | ✅ resolved | `snapshot_and_reset(queue_pending=True)` sets `pending_finalize` synchronously, before the first `await`. `failures` is incremented only on `Exception`, and `pending_finalize` is cleared only after commit (§4.2 step 5, Step B, `DW-D05`). `finalize_on_shutdown` flushes it (§4.5 step 6). The state diagram has a `CancelledError` edge. Tested by `DW-T03` and `DW-T18`. See implementation note **N-1**. |
| `DW-05` | ✅ resolved | §6.2 wraps the sweep in `begin_nested()` with `except Exception` (a SAVEPOINT rollback leaves the outer `LOCK_REAPER` transaction usable). Tested by `DW-T07(d)`. §9 `T1`–`T4` requires coverage of the failure branch in `queue.py`, which is a critical module. |
| `DW-06` | ✅ resolved | §7.2 item 6 adds a 15 s `nowMs` tick and a 60 s refresh that calls `getSystemHealth()` only when the page is visible and a request is not already in flight. Both run only while a row is `running`. Tested by `DW-T12` (fake timers). |
| `DW-07` | ✅ resolved | §4.5 adds a complete budget table. Every step before finalize is now bounded (pre-drain checkpoint, cancel gather, `in_flight` release), so `finalize_on_shutdown` completes by 39 s worst case, 1 s before SIGKILL. The pre-drain checkpoint keeps counts even if finalize is killed. Tested by `DW-T06(c)`. See implementation note **N-2**. |
| `DW-08` | ✅ resolved | §7.2 item 5 states one rounding rule. Boundaries checked by hand: `994`→`994ms`, `995`→`1.0s`, `59_949`→`59.9s`, `59_950`→`1m`, `3_599_998`/`3_600_004`→`1h 0m`. All are in `DW-T12`. |
| `DW-09` | ✅ resolved | §6.1 item 1: `started_at` is omitted when it is `None`, followed by `refresh(run, ["started_at"])`. Tested by `DW-T17`. |
| `DW-10` | ✅ resolved | `finalize_pipeline_run` stays non-Optional. A separate `finalize_pipeline_run_fenced(...) -> PipelineRun \| None` is added (§6.1 item 3, `DW-D03`). |
| `DW-11` | ✅ resolved | The claim that multiple replicas are safe is gone. The single-daemon assumption is stated in §1.3 and §6.2. The startup sweep (`sweep_all_running=True`, `Q-B`) is specified in §4.4 step 1 and §6.1 item 5, and tested by `DW-T07(b)`. |

**Doc drift:**
- `docs/README.md` has exactly one design row and one review row, and `docs/design/README.md` has one entry. None are duplicated.
- The design status line and the review status agree ("addressed, awaiting verification").
- `CRITICAL_MODULES` is unchanged; this design adds no critical module.
- The working tree has no untracked files apart from this review's edits.

### Follow-up

#### DW-01-F1 (Minor) — Windows are still lost when a pending snapshot is dropped
**Location:** §4.4 Step A (`pending.failures >= 3` → `window.pending_finalize = None`), §4.4 Step B ("drop the older `pending_finalize`"), §9 `L4`.

**Problem.** The `DW-01` fix covers a snapshot whose window was never persisted only if a later write succeeds within 3 ticks of its boundary. After 3 failures, the snapshot is discarded and only its failure count is carried forward. That causes two problems:
- **(a)** When `snap.run_id is None`, the window gets **no row**, which is the gap that `Q-C` rules out.
- **(b)** When `snap.run_id` is set, the row stays `running` and is later swept as `failed`/`worker_lost`. That reports a crash for a daemon that stayed up throughout.

**Failure scenario.** `W=60`; the DB is unreachable from 14:30 to 16:05.
- At 15:00, the rollover snapshot of the 14:00 window (which has a row) fails 3 times and is dropped. That row is later swept as `worker_lost` (b).
- The 15:00 window's Step C inserts keep failing, so it never gets a row.
- At 16:00, its snapshot (`run_id=None`) fails at 16:00, 16:01 and 16:02 and is dropped. The 15:00–16:00 window has no row, a false "daemon down" gap (a).

Any DB outage longer than about `W + 3` minutes reproduces this. `DW-T08(b)` does not catch it, because there the DB recovers within the retry budget.

**Expected fix.** Do not drop snapshots. Replace the single `pending_finalize` with a small bounded FIFO, for example a `deque` capped at `max(3, ceil(24h / W))` entries; at about 200 bytes per snapshot that is still bounded under `L4`. Keep retrying once per tick, flushing oldest first in one transaction. Evict (and log `run_window_finalize_dropped`) only when the cap is exceeded. Step B appends instead of dropping. Update §4.1, the §4.3 diagram, Steps A and B, §4.5 step 6 (flush all pending snapshots, still bounded by the 2 s `wait_for`), §9 `L4`, and `DW-T08`.

**Test.** Extend `DW-T08` with a DB outage that spans **two** boundaries and lasts longer than 3 ticks after each. Assert that:
- every elapsed window has exactly one row;
- the snapshot of the window that had a row is finalized as `completed`/`partial` (with `checkpoint_failed=N`), not `worker_lost`.

### Implementation notes (not blocking; carry them to the implementation review)

- **N-1 (`DW-04`):** Clear `window.pending_finalize` and set `window.run_id` immediately after `await session.commit()` returns, **inside** the `async with session_factory()` block. If they are set after the block, a cancellation delivered during `session.close()` (in `__aexit__`) would leave the committed snapshot queued. The shutdown flush would then insert a duplicate row for a window that was never persisted (`insert_finalized_pipeline_run` is not fenced) and leave the new `running` row orphaned. As defence in depth, consider making `insert_finalized_pipeline_run` idempotent, for example by passing a client-generated `id` from the snapshot and using `ON CONFLICT (id) DO NOTHING`.
- **N-2 (`DW-07`):** Step 7 (`aclose`/`engine.dispose`, budgeted at 1.0 s) is not wrapped in any `wait_for`. It runs after finalize, so it cannot cost the row, but the "40.0 s" total is an estimate rather than a guaranteed bound. Either bound it, or state that only steps 2–6 are hard-bounded.
- **N-3 (`Q-B`):** §4.4 step 1 allows either `advisory_xact_lock` or `try_advisory_xact_lock` for the startup sweep. Pick one. If `try_` is used, `startup_sweep_done` must stay `False` when the lock is not acquired, so the sweep is retried on the next tick.

### Residual risks for owner acceptance
- None (`DW-01-F1` and implementation notes `N-1`–`N-3` are all fixed directly in the design below).

---

## Pass 2 Resolutions (2026-12-20)

- **DW-01-F1** *(Minor — follow-up to `DW-01`)* — Fixed. Replaced the single 3-attempt `pending_finalize` slot with a bounded FIFO `pending_finalizes: deque[_PendingFinalize]` capped at `max(3, ceil(1440 / W))` (24 hours of windows: `24` at `W=60`, `288` at `W=5`, `< 60 KiB` total under `L4`), unifying rollover capture (Step A) and oldest-first single-transaction flush + next-window open (Step B) in `docs/design/daemon-pipeline-run-windows.md` (§2.3 `DW-D05`/`DW-D10`, §4.1–§4.5, §6.1–§6.2, §9 `L4`). Snapshots are no longer dropped after 3 failed ticks; eviction happens only if a DB outage exceeds 24 hours. Also added `exclude_run_ids=window.owned_run_ids()` to `sweep_orphaned_window_runs()` and the daemon's `_reaper_loop` (§6.1 item 5, §6.2) so a live daemon's own reaper cannot race recovery after a multi-window DB outage and flip Window 1's `R1` to `worker_lost` before Step B flushes it (while startup sweep and `run-once` still sweep crashed rows with `exclude_run_ids=()`). Extended `DW-T08(b)` to cover a DB outage spanning **two** boundaries and > 3 ticks after each, asserting every elapsed window has exactly one row and Window 1's `R1` is finalized as `completed`/`partial` with `checkpoint_failed=N` (not `worker_lost`), plus testing eviction at `max_pending_finalizes(W)`.
- **N-1 (`DW-04`, implementation note)** — Incorporated into design (§2.3 `DW-D05`, §4.1–§4.2, §4.4 Steps 1/B/C, §4.5 Step 6, §6.1 item 4, `DW-T18`): flushed FIFO entries are popped and `window.run_id` / `window.startup_sweep_done` updated **inside** the `async with session_factory()` block immediately after `await session.commit()` returns, and `insert_finalized_pipeline_run` takes a client-generated `snapshot_id` (`uuid4()`) with `ON CONFLICT (id) DO NOTHING` for idempotent defense in depth.
- **N-2 (`DW-07`, implementation note)** — Incorporated into design (§2.3 `DW-D08`, §4.5 Step 7 + budget table): wrapped `active_adapter.aclose()` (`0.5 s`) and `engine.dispose()` (`0.5 s`) in `asyncio.wait_for`, making the full `40.0 s` shutdown budget hard-bounded end to end.
- **N-3 (`Q-B`, implementation note)** — Incorporated into design (§2.3 `DW-D10`, §4.4 Steps 1/B/C, §6.2): standardized startup sweep on non-blocking `try_advisory_xact_lock(session, LOCK_REAPER)`, keeping `window.startup_sweep_done = False` to retry on the next tick whenever the lock is not acquired, and passing `exclude_run_ids=window.owned_run_ids()` so a retried startup sweep can never sweep this daemon's own `running` row.

**Baseline verification (`make check`):** Design-only commit (zero application code modified since pass 1's verified `make check`: backend `601 passed`, `90%`, `53/53` critical ≥ 90%; client-runner `33 passed`, `95%`; `eval-hhem` `2 passed, 1 skipped`; frontend `129 passed`, `89.75%` lines / `89.97%` branches, all gates OK).

---

## Verification pass 2 (2026-12-20)

- **Verifier:** Claude Code (Opus 5.5).
- **Scope:** resolution commit `2828634`; the `docs/design/daemon-pipeline-run-windows.md` diff against `cc8a6b8`, re-read in full in the affected sections (§2.3, §4.1–§4.5, §6.1–§6.2, §9, §10).
- **Kind of review:** design only. There is no application code to revert, so each verdict rests on the spec text, the tests it commits to, and the PostgreSQL checks below.

**`make check` (exit 0):** identical to pass 1.

| Suite | Result | Coverage | Gates |
| :--- | :--- | :--- | :--- |
| Backend | `601 passed`, `12 deselected` | `90%` | critical gate OK |
| Client runner | `33 passed` | `95%` | — |
| `eval-hhem` | `2 passed, 1 skipped` | — | — |
| Frontend | `129 passed` (16 files) | `89.75%` lines / `89.95%` branches | critical and core gates OK |

**PostgreSQL checks, run after `make check` finished.** One scratch script run against the shared test database (`db-test`, via SQLAlchemy and psycopg); it was deleted afterwards.
- `NOT (x = ANY(CAST(:ids AS uuid[])))` returns `True` for an empty list, `False` when `x` is in the list, and `True` when it is not. So `exclude_run_ids=()` sweeps everything, and listing a daemon's own IDs protects them.
- `make_interval(mins => CAST(:m AS int))` with `65` returns `01:05:00`.

| Item | Verdict | Evidence |
| :--- | :--- | :--- |
| `DW-01-F1` (Minor) | ✅ resolved | The single 3-attempt slot is replaced by a bounded FIFO, `pending_finalizes: deque`, capped at `max_pending_finalizes(W) = max(3, ceil(1440/W))` (§4.1). Snapshots are never dropped on failure: Step B's error path only increments `failures`. Eviction happens only at the 24 h cap, with a warning (§4.2 step 5, §9 `L4`). Step B flushes the whole queue oldest first, together with opening the next window, in one transaction (§4.4 Step B). The shutdown flush covers the whole queue (§4.5 step 6). **Sub-path (b), the false `worker_lost`:** the daemon's own reaper and its startup sweep now pass `exclude_run_ids=window.owned_run_ids()` (the current row plus every queued row), while `run-once` still passes `()` (§6.1 item 5, §6.2). I checked the bind semantics on PG (above). `DW-T08(b)` now models an outage that spans two boundaries and lasts more than 3 ticks after each, with a concurrent reaper pass. It asserts exactly one row per window, `R1` not `worker_lost`, and eviction at the cap. A design-wide search found no leftover references to the old single slot or the 3-attempt drop (`pending_finalize`, `MAX_FINALIZE_ATTEMPTS`, `DroppedPending`, `RetryPending`). |
| `N-1` | ✅ incorporated | Queue entries are popped and `run_id` / `startup_sweep_done` are set inside the `async with` block immediately after `commit()` (§4.2 step 5, §4.4 steps 1/B/C, §4.5 step 6). `insert_finalized_pipeline_run` takes `run_id=snap.snapshot_id` and uses `ON CONFLICT (id) DO NOTHING` (§6.1 item 4). Covered by `DW-T18`. Only the window-loop task appends to or pops from the queue, so nothing can interleave between `to_flush` and the pop. |
| `N-2` | ✅ incorporated | `aclose()` and `engine.dispose()` are each wrapped in a 0.5 s `wait_for` (§4.5 step 7). The budget table is now hard-bounded end to end, and finalize completes by 39 s. |
| `N-3` | ✅ incorporated | The startup sweep uses `try_advisory_xact_lock` only. `startup_sweep_done` becomes `True` only when the lock was taken and the sweep succeeded; otherwise it is retried on the next Step B or Step C tick, with the daemon's own IDs excluded (§4.4, §6.2). |

**Doc drift:**
- The review is listed once in `docs/README.md` and the design once in `docs/design/README.md`.
- The design header still reads *In Design Review*, which is correct: only the owner can approve it.
- The working tree has no untracked files apart from this pass's edits.

**Non-blocking observations for the implementation review:**
- **(i)** Step C's `else` branch retries the startup sweep in the same transaction as the checkpoint. If the sweep fails, the `SAVEPOINT` keeps the checkpoint intact. The implementation should still log the failure and leave `startup_sweep_done=False`.
- **(ii)** `finalize_on_shutdown` flushes up to `max_pending_finalizes(W)` entries (288 at `W=5`) in one transaction bounded by 2 s. If that times out, the whole flush rolls back, and the next startup sweep closes the current row as `worker_lost`. That is acceptable, because it only happens after a DB outage long enough to fill the queue, but `DW-T06` or `DW-T08` should log it and cover it.

**Result:** every finding (`DW-01`–`DW-11`), the follow-up `DW-01-F1` and the notes `N-1`–`N-3` are resolved. No residual risks need owner acceptance. **The design is ready for the project owner's approval decision.**

**Owner decision (2026-12-20):** The project owner approved the daemon pipeline run windows design (`docs/design/daemon-pipeline-run-windows.md`). Implementation may start; implementation notes (i)–(ii) from verification pass 2 carry to the implementation review.
