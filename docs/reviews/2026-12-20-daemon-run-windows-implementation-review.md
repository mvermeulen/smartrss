# Implementation Review: Daemon Pipeline Run Windows

- **Date:** 2026-12-20
- **Scope:** branch `milestone/daemon-run-windows`, one commit, `c307ec2` (base `main` at `a83541e`): 23 files, +3,621 / −142. Reviewed against the approved design [`docs/design/daemon-pipeline-run-windows.md`](../design/daemon-pipeline-run-windows.md) and its verified [design review](2026-12-20-daemon-run-windows-design-review.md).
- **Code read:** `worker/runner.py`, `worker/llm_slot.py`, `jobs/metrics.py`, `jobs/queue.py`, `config.py`, `cli.py`, `api/routes/system.py`, `SystemHealthView.tsx`, `pipelineRunFormat.ts`, the backend and frontend test files, and the doc amendments (`1a`, `1c`, `data-model.md`, the READMEs, `AGENTS.md`).
- **Reviewer:** Claude Code (Opus 5.5)
- **Finding prefix:** `RW-`
- **Status:** Verified (2026-12-21): `RW-01`–`RW-04` and follow-up `RW-01-F1` resolved over 2 verification passes.
- **Owner decision:** implementation **Approved** by the project owner (2026-12-21); milestone status `Implemented & Approved`.

---

## Review outcome

**What's solid.** The implementation follows the approved design closely, including every follow-up from the two design-review passes:
- **Window state:**
  - The in-place `snapshot_and_reset` contains no `await` and appends to the FIFO synchronously (`runner.py:274-314`).
  - The FIFO is bounded (`max_pending_finalizes`, 24 h cap), never drops a snapshot on failure, and flushes oldest first in the same transaction that opens the next window (`runner.py:1309-1371`).
  - Queue entries are popped, and `run_id` is set, inside the `async with` block straight after `commit()` (N-1).
- **SQL helpers:**
  - Fenced `UPDATE … RETURNING` finalization with an INT4 clamp computed in SQL (`metrics.py`, `_update_pipeline_run_finalized`).
  - An idempotent `insert_finalized_pipeline_run` (`ON CONFLICT (id) DO NOTHING`).
  - `create_pipeline_run` leaves `started_at` out when it is `None` and refreshes it afterwards.
- **Orphan sweeps:**
  - The reaper's sweep is isolated in a SAVEPOINT (`queue.py:1201-1211`).
  - The daemon excludes its own rows via `exclude_window_run_ids=window.owned_run_ids()`, while `run-once` passes `()`.
  - The startup sweep uses a non-blocking `try_advisory_xact_lock` and retries until it succeeds (`runner.py:1074-1095`).
- **Shutdown:**
  - On `all_io_dead`, the supervisor sets `stop` and finalizes as `failed` / `io_workers_dead`.
  - Every shutdown step has its own bound, including `engine.dispose()` in `cli.py`.
- **LLM slot:**
  - `LLMCircuitBreaker.on_open` is wired up.
  - Counters are passed to all six production executors, and `shadow_enrich_item` is excluded from both counters and stages (`llm_slot.py` diff).
- **`run-once` fatal path:** it now records all 12 counters and `notes` on the row and on `RunOnceSummary`.
- **UI:**
  - `pipelineRunFormat.ts` implements the single rounding rule exactly.
  - The 15 s tick and the 60 s visibility-gated refresh are cleaned up on unmount and while no row is running.
  - `notes` are rendered as React text, so they are escaped.
- **Docs:** the `1a` §4.3/§8.3/§10.1, `1c` and `data-model.md` §4.9 amendments landed in the same commit. Status lines were moved to *In Implementation Review*.

**Main risks.** No blockers or majors. One behavioural gap was reproduced (`RW-01`): after a period spent waiting for the schema, the daemon writes one long `completed` row covering it. There are also coverage gaps on new error paths (`RW-02`).

| Severity | Count | IDs |
| :--- | :---: | :--- |
| Blocker | 0 | — |
| Major | 0 | — |
| Minor | 2 | `RW-01`, `RW-02` |
| Nit | 2 | `RW-03`, `RW-04` |

**Recommendation:**
- Fix `RW-01` and `RW-02`, each with a regression or coverage test, before the owner's `Implementation Approved` decision.
- The nits can be fixed in the same pass or explicitly accepted.
- Merge the PR with a merge commit after approval.

---

## Minor

### RW-01 — Time spent waiting for the schema is recorded as one long `completed` "idle" window
**Location:** `worker/runner.py:1186-1192` (the window is constructed with `window_started_at=start_ts` even when `startup_schema.is_behind`) and `runner.py:1274-1306` (the `schema_behind` guard `continue`s without moving the window forward; after it clears, Step A snapshots `[start_ts, now)`).

**Verified by reproduction:** temporary integration test (deleted afterwards). Daemon with `W=5`, a fake clock and a toggleable schema checker. It starts *behind* at 14:12, the clock is advanced to 17:47 while still behind, and then the schema reaches head:
```
ROW 2026-12-20T14:12:00+00:00 2026-12-20T17:47:00+00:00 12900000 completed None []
ROW 2026-12-20T17:47:00+00:00 2026-12-20T17:47:00+00:00 0 partial worker_shutdown []
```

**Problem.** While the schema is behind, the daemon processes no jobs. The I/O, LLM, scheduler and reaper loops all skip, and the window loop writes nothing, as `D8` requires. Once the schema is ready, though, the first rollover persists the whole waiting period as **one** `scheduler_window` row, `completed`, with zero counters and no note. The panel then shows a 3 h 35 m idle window as "healthy". In reality the pipeline was stalled the whole time, which is the misleading-panel failure this design exists to remove (§1.1, `DW-Q2`). It also breaks the aligned-window shape: one row covers 43 five-minute windows.

**Failure scenario.** After an upgrade, the `worker` container comes up before `alembic upgrade head` finishes, for example when an operator runs `docker compose up -d` instead of `make up`, or a migration is slow. The schema-version guard holds the daemon idle for an hour. The System Health panel then shows `daemon window | — | Completed | 1h 0m` for that hour, giving no hint that nothing ran.

**Expected fix (invariant):** *a `scheduler_window` row must cover only time during which this daemon was able to process jobs.* When the schema check moves from *behind* to *ready*, and no row has been opened yet:
- reset the window in place to start at `now`, with `window_end = next_window_end(now, W)`;
- carry any accumulated `checkpoint_failures` forward;
- persist nothing for the waiting period.

An alternative is to persist the waiting period with `status='partial'` and a `schema_behind` note. Whichever is chosen, document it in design §4.4 step 2 and §5.4.

**Regression test.** Extend `DW-T14`: while the schema is behind, advance the fake clock across at least two boundaries, then clear the flag. Assert that no row ends up `completed` with `started_at` before the clear time (or, for the alternative, that the waiting-period row is `partial` with `schema_behind`), and that the first daemon row starts at the clear time. It must fail on `c307ec2`.

### RW-02 — New failure-handling paths are untested, including the `checkpoint_failed` signal for live checkpoints
**Location (uncovered in the `make check` term-missing report):**
- `runner.py:1396-1402`: Step C late-insert failure handler.
- `runner.py:1444-1458`: Step C live-checkpoint failure handler, and the loop-level `except Exception` (L1).
- `runner.py:1427`: re-applying `llm_breaker_open` after `ReopenAfterSweep`.
- `runner.py:1692-1698`: bounded `in_flight` release and its timeout.
- `runner.py:1716-1717`: generic `Exception` from `_finalize_on_shutdown`.

**Problem.** These lines are the error-handling half of the design's guarantees: `L1` loop survival, `checkpoint_failed=N` visibility (§5.4), and the bounded shutdown (`DW-07`). `DW-T08` and `DW-T17` inject failures only into `finalize_pipeline_run_fenced` and `insert_finalized_pipeline_run`. No test makes `checkpoint_pipeline_run` or `create_pipeline_run` raise. So nothing proves that a transient checkpoint error increments `checkpoint_failures`, shows up as `checkpoint_failed=N` on the window, and leaves the loop alive.

The `in_flight` fallback release is likewise never reached. `DW-T06(c)` drains every slot through the cancel gather, so the new 2 s `wait_for` around the release loop is unexercised. `runner.py` coverage is 87%. It is not a critical module, but this is the "uncovered error handling hides bugs" class from `I-02`.

**Expected fix (invariant):** *every failure path that the design says produces a visible signal or keeps the daemon alive has a test that fails if that path is removed.* Add integration tests that:
- (a) make `checkpoint_pipeline_run` raise on one tick, then succeed. Assert the daemon keeps running and the window's final `notes` contain `checkpoint_failed=1`.
- (b) make the Step C late insert (`create_pipeline_run`) raise once after a startup blip. Assert the row is created on a later tick with `checkpoint_failed=1`.
- (c) make `checkpoint_pipeline_run` return `False` while a breaker is open. Assert the reopened row carries `llm_breaker_open`.
- (d) leave an entry in `in_flight` after the drain (for example, a slot whose cancel handler cannot release because the release raises). Assert that the bounded fallback releases the job and that shutdown completes within the bound.

For each test, do a revert check: delete the handler (or its `checkpoint_failures += 1`) and show that the test fails.

---

## Nit

### RW-03 — `DW-T13` (Playwright) is not part of `make check`, and no run is recorded
`make check` (`Makefile:93`) does not run the Playwright suite. The commit message says the E2E test was added, but neither the commit nor the docs record a passing run of `security_and_health.spec.ts` against the seeded `scheduler_window` row. Record that evidence (the command and its result) in the resolution, as the development process asks for critical E2E flows.

### RW-04 — `DW-T08` docstring claims a single-tick retry case (a) that the test body does not exercise
`tests/integration/test_daemon_run_windows.py:899` describes "(a) 1-tick retry records `checkpoint_failed=1` + `snapshot.finished_at`", but the body only runs the multi-window outage (b). Case (a) *is* covered, by `DW-T17` (`test_daemon_run_windows.py:1737-1739`). Fix the docstring, or move the assertion, so that the test-plan mapping is accurate.

---

## Verification performed

**`make check` on `c307ec2` (exit 0):**

| Suite | Result | Coverage | Gates |
| :--- | :--- | :--- | :--- |
| Backend | `618 passed`, `12 deselected` (+17 vs. `main`) | `90%` | critical gate OK |
| Client runner | `33 passed` | `95%` | — |
| `eval-hhem` | `2 passed, 1 skipped` | — | — |
| Frontend | `133 passed` (17 files, +4) | `89.75%` lines / `89.96%` branches | critical and core gates OK |

The ruff, mypy and TypeScript checks are clean. Critical modules touched: `jobs/queue.py` at `94.83%` and `worker/llm_slot.py` at `90.63%`, both at or above the 90 % gate. Telemetry modules: `jobs/metrics.py` at `93%` and `worker/runner.py` at `87%`.

**Test-plan mapping:** every design test ID `DW-T01`–`DW-T18` has a named test:
- `test_dw_t01`…`t03` and `test_dw_helpers_notes_status_and_pending_cap` (FIFO eviction) in `tests/unit/test_daemon_run_windows_unit.py`;
- `test_dw_t04`…`t11` and `test_dw_t14`…`t18` in `tests/integration/test_daemon_run_windows.py`;
- `DW-T12` in `frontend/src/test/unit/pipeline_runs_health.test.tsx`: rounding boundaries, the `io_workers_dead` note, the fake-timer 15 s tick, the 60 s refresh, and the hidden-tab and no-running-row cases;
- `DW-T13` in `security_and_health.spec.ts` (not run; see `RW-03`).

**Reproductions and revert checks.** Each was run after `make check` finished, and each scratch change was removed afterwards (`git status` clean):
1. **`RW-01`:** the temporary test `tests/integration/test_zz_scratch_review_dw.py` produced the output above and was then deleted.
2. **`DW-T10` revert check:** in `run_worker_once`'s fatal handler, `**_counter_finalize_kwargs(counters)` was replaced with the old 4-field subset. Result: `test_dw_t10_run_once_fatal_path_records_all_research_and_audio_counters` **failed**. After restoring from the backup (`git diff --quiet` clean), it **passed**. This confirms the commit's claim that the test fails with the fix reverted.

**Checked by code reading, no defect found:**
- No `await` falls between the snapshot and the reset or append.
- The FIFO is touched only by the window-loop task.
- The happy-path rollover shares one transaction `now()` between `R1.finished_at` and `R2.started_at`.
- Exclusion of the daemon's own rows from the sweep. The `uuid[]` bind semantics were already checked on PostgreSQL in design verification pass 2.
- `LLMCircuitBreaker.on_open` fires on every `record_outage`, including failed probes.
- The fenced finalize never overwrites `worker_lost`.
- The `finalize_pipeline_run` non-Optional contract is kept for `run-once` (`assert` at `metrics.py:283`).
- `PipelineRunResponse.notes` is already exposed by the API (`schemas.py:301`) and typed in the client (`types/api.ts:237`).
- No new outbound fetchers, parsers or untrusted inputs, so the checklist §1 security rows are not applicable. The new SQL uses `CAST(:p AS …)` binds only (`D5`).

**Docs:**
- The status lines (design header, `docs/design/README.md`, `docs/README.md`, `AGENTS.md`, `README.md`) consistently read *In Implementation Review*.
- `.env.example`, `docker-compose.yml` and the README document `WORKER_RUN_WINDOW_MINUTES`.
- The design table was updated for the renamed unit-test file and the `cli.py` change.

---

## Resolutions (2026-12-20)

All four findings (`RW-01`–`RW-04`) have been fixed on branch `milestone/daemon-run-windows` with independent revert-proven regression tests and synced docs.

- **RW-01** — Fixed. Tracked `schema_behind_since` on `_DaemonRunWindow` (`backend/src/smartrss/worker/runner.py:260,1210,1296-1334`), added `"schema_behind"` to `compute_window_status` (`runner.py:223-233`, producing `partial`), added optional `snapshot_finished_at` to `snapshot_and_reset` (`runner.py:278-303`), and excluded `"schema_behind"` snapshots from Step B's `is_happy_path` DB-`now()` substitution (`runner.py:1357-1363`).
  - *Startup / unpersisted-idle `schema_behind` path:* when `schema_res.is_behind` clears with `window.run_id is None`, no `stages_seen`, and zero counters, resets `window.window_started_at = now` and `window.window_end = next_window_end(now, W)` in place (preserving `checkpoint_failures`) and persists nothing for the waiting period.
  - *Runtime `schema_behind` path:* when `schema_res.is_behind` interrupts an already-active window, records `"schema_behind"` in `window.notes` (making it `partial`, never `completed`) and, if `now >= window.window_end`, caps the finalized snapshot's `finished_at` at `min(window.window_end, max(window.window_started_at, behind_since))` before opening the fresh window at `now`.
  - *Docs synced:* updated `docs/design/daemon-pipeline-run-windows.md` §4.4 step 2 and §5.4.
  - *Tests & revert proof:*
    1. Extended `test_dw_t14_schema_behind_guard_and_startup_db_blip_resilience` (`W=5`, advances fake clock from `14:12` to `17:47` across 43 boundaries while behind, then clears). Evidence: reverted startup reset block → `test_dw_t14` failed (`AssertionError: assert 3 == 2`, persisting a bogus `14:12..17:47` completed row); restored → passed.
    2. Added `test_rw01_runtime_schema_behind_marks_active_window_partial_and_caps_end`. Evidence: reverted runtime `else:` block → failed (`AssertionError: assert 2026-12-20 17:47 == 2026-12-20 14:02`); restored → passed.
  - Fixed lines covered in `pytest --cov-report=term-missing` (`runner.py` 90%).

- **RW-02** — Fixed (and fixed an underlying `in_flight` cancellation-cleanup bug discovered while writing `RW-02(d)`).
  - *Underlying bug fixed:* When a cancelled I/O slot (`runner.py:1537-1570`) or LLM slot (`llm_slot.py:1639,1771-1782`) had `release_job_on_shutdown` / `_release_claimed_job` fail or get cancelled by the cancel-gather timeout, `finally: in_flight.pop(...)` unconditionally removed the entry before Step 5's bounded `_release_remaining_in_flight()` fallback could release the job. Added `keep_in_flight` guard in both `_io_worker_loop` and `run_llm_daemon_loop` so `in_flight` is popped only after normal completion or a committed cancellation release.
  - *Tests & independent revert proofs (`backend/tests/integration/test_daemon_run_windows.py`):*
    - **(a)** `test_rw02_a_live_checkpoint_failure_records_checkpoint_failed_and_survives`: injects a live `checkpoint_pipeline_run` failure and asserts loop survival + `checkpoint_failed=1` in final notes. Evidence: removed `window.checkpoint_failures += 1` at `runner.py:1494` → failed (`AssertionError: Condition did not become true before timeout` waiting for `checkpoint_failed=1`); restored → passed.
    - **(b)** `test_rw02_b_step_c_late_insert_failure_retries_and_records_checkpoint_failed`: fails both startup init and first Step C late-insert `create_pipeline_run`, asserts recovery tick creates row with `started_at == t0` and `checkpoint_failed=1`. Evidence: removed `window.checkpoint_failures += 1` at `runner.py:1446` → failed (`AssertionError: assert 'checkpoint_failed=1' in 'worker_shutdown'`); restored → passed.
    - **(c)** `test_rw02_c_reopen_after_sweep_carries_open_breaker_note`: externally sweeps running row while `chat_breaker` is open and spies `create_pipeline_run` to assert the reopened row receives `notes="llm_breaker_open"` immediately at creation. Evidence: removed `if chat_breaker.is_open or embed_breaker.is_open: window.notes.add("llm_breaker_open")` at `runner.py:1474` → failed (`AssertionError: assert (None is not None)` on `created_notes[1]`); restored → passed.
    - **(d)** `test_rw02_d_inflight_fallback_release_and_timeout_bounded`: (Part 1) hangs slot cancel-handler past `RUN_WINDOW_CANCEL_GATHER_TIMEOUT_SECONDS` and proves Step 5 fallback releases job back to `queued` within bound; (Part 2) hangs fallback too past `RUN_WINDOW_INFLIGHT_RELEASE_TIMEOUT_SECONDS` and asserts `"Timed out releasing 1 remaining in-flight job(s) on shutdown"` warning + bounded exit; (Part 3) fails `_release_claimed_job` on LLM slot cancellation and asserts `in_flight` retains the unreleased LLM job. Evidence: (i) reverted `if not keep_in_flight:` in `runner.py:1569` → failed (`assert 1 >= 2` on `release_calls`); (ii) reverted `and not keep_in_flight` in `llm_slot.py:1781` → failed (`assert {} == {'test:llm:cancel': (job_id, 1)}`); restored both → passed.
    - **(e)** `test_rw02_e_loop_level_exception_survival_and_shutdown_finalize_exception`: (Part 1) raises once from `checker.check` inside `_run_window_loop` and asserts `"Transient error in run-window loop; continuing (L1)"` + loop recovery; (Part 2) raises `RuntimeError` from `finalize_pipeline_run_fenced` on shutdown and asserts `"Failed finalizing daemon run window on shutdown"` without crashing teardown. Evidence: (i) changed outer `except Exception:` at `runner.py:1502` to re-raise → failed (`AssertionError: Condition did not become true before timeout`); (ii) changed shutdown finalize `except Exception:` at `runner.py:1767` to re-raise → failed (`RuntimeError: injected DB error on shutdown finalize`); restored both → passed.
  - All fixed/newly tested lines covered (`runner.py` rose `87% → 90%`; `llm_slot.py` rose `90.63% → 90.66%` with zero uncovered lines on the new guard).

- **RW-03** — Fixed. Ran the full Playwright E2E suite via `make test-e2e` (`npm --prefix frontend run test:e2e`, against real PG16 `db-test` and built production bundle): **17 passed (1.1m)**, including test #17 (`frontend/src/test/e2e/security_and_health.spec.ts` `1c-T13` / `DW-T13`, 2.9s), confirming the `"Recent Pipeline Runs"` heading and `"daemon window"` label on the seeded `scheduler_window` row.

- **RW-04** — Fixed. Updated `test_dw_t08_rollover_retry_and_multi_window_db_outage_fifo_flush` docstring (`backend/tests/integration/test_daemon_run_windows.py:899-902`) to accurately describe its multi-window DB outage + concurrent reaper + FIFO flush scope and cross-reference `DW-T17` (single-tick rollover retry with `checkpoint_failed=1` + `snapshot.finished_at`) and `test_dw_helpers_notes_status_and_pending_cap` (FIFO cap eviction).

### Verification Summary (`make check` & `make test-e2e`)
- **`make check` (exit 0):**
  - `ruff check` + `ruff format --check`: 213 files clean; `mypy src`: 0 issues across 103 files.
  - Backend: **624 passed, 12 deselected**, total coverage **89.89%** (`runner.py` **90%**, `metrics.py` **93%**); critical gate OK (**53/53 ≥ 90%**: `jobs/queue.py` **94.83%**, `worker/llm_slot.py` **90.66%**, lowest overall `worker/stages/extract_content.py` **90.14%**).
  - Client runner: **33 passed** (**94.87%**).
  - `eval-hhem`: **2 passed, 1 skipped**.
  - Frontend: `eslint` + `prettier` + `tsc --noEmit` clean; **133 passed** (17 files, 89.75% stmts / 89.96% branches; all critical ≥ 90% and core ≥ 80% gates OK).
- **`make test-e2e` (exit 0):** **17 passed (1.1m)**, including `security_and_health.spec.ts` (`1c-T13` / `DW-T13`, 2.9s).

---

## Verification pass (2026-12-21)

- **Scope:** fix commit `0c48e39` on `milestone/daemon-run-windows` (base `c307ec2`). Verifier: Claude Code (Opus 5.5), fresh session.
- **`make check` (exit 0):** backend **624 passed, 12 deselected** (same as the resolution; 618 at review + 6 new), total **90%** (`runner.py` 90%, `metrics.py` 93%); critical gate OK (`jobs/queue.py` 94.83%, `worker/llm_slot.py` 90.66%). Client runner 33 passed (95%); `eval-hhem` 2 passed, 1 skipped; frontend 133 passed (89.75% / 89.95%), all gates OK.
- **`make test-e2e` (exit 0):** **17 passed (1.1m)**, including `security_and_health.spec.ts` `1c-T13` / `DW-T13`.
- **Revert method:** one path at a time. Back up the file to the scratchpad, make a minimal edit, run the cited test with `-k`, restore, and confirm with `git diff --quiet`. The tree was left clean after every revert.

| Finding | Path reverted | Test | Reverted | Restored | Verdict |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `RW-01` | startup reset (`window_started_at = now`, `window_end = …`) → `pass` | `test_dw_t14` | ❌ `assert 3 == 2` (bogus long row) | ✅ | |
| `RW-01` | runtime `window.notes.add("schema_behind")` removed | `test_rw01_runtime…` | ❌ `'completed' == 'partial'` | ✅ | |
| `RW-01` | runtime `snapshot_finished_at=effective_end` → `None` | `test_rw01_runtime…` | ❌ `17:47 == 14:02` | ✅ | |
| `RW-01` | `"schema_behind"` term dropped from `compute_window_status` | `test_rw01_runtime…` | ❌ `'completed' == 'partial'` | ✅ | |
| `RW-01` | `and "schema_behind" not in to_flush[0].snapshot.notes` removed from `is_happy_path` (`runner.py:1362`) | **full backend suite** | ✅ **624 passed: untested** | ✅ | ⚠️ → `RW-01-F1` |
| `RW-02(a)` | `checkpoint_failures += 1` (live checkpoint, `runner.py:1494`) → `pass` | `test_rw02_a` | ❌ condition timeout | ✅ | ✅ |
| `RW-02(b)` | `checkpoint_failures += 1` (Step B/C, `runner.py:1446`) → `pass` | `test_rw02_b` | ❌ `'checkpoint_failed=1' in 'worker_shutdown'` | ✅ | ✅ |
| `RW-02(c)` | reopen `notes.add("llm_breaker_open")` (`runner.py:1474`) → `pass` | `test_rw02_c` | ❌ `None is not None` | ✅ | ✅ |
| `RW-02(d-i)` | I/O slot `if not keep_in_flight:` → `if True:` | `test_rw02_d` | ❌ `assert 1 >= 2` | ✅ | ✅ |
| `RW-02(d-ii)` | `llm_slot.py` `and not keep_in_flight` removed | `test_rw02_d` | ❌ `{} == {'test:llm:cancel': …}` | ✅ | ✅ |
| `RW-02(e-i)` | L1 outer `except` logs → `raise` | `test_rw02_e` | ❌ condition timeout | ✅ | ✅ |
| `RW-02(e-ii)` | shutdown-finalize `except` logs → `raise` | `test_rw02_e` | ❌ `RuntimeError: injected DB error…` | ✅ | ✅ |
| `RW-03` | — (evidence only) | `make test-e2e` re-run | — | 17/17 | ✅ |
| `RW-04` | — (docstring) | `test_dw_t08` docstring at `:899-902` matches the body and cross-references `DW-T17` | — | — | ✅ |

**Fix review.**
- **`RW-01`:** The startup branch and the runtime branch address the root cause. Shutdown while still behind writes nothing (`_finalize_on_shutdown` returns early), so the open row is left for the next startup sweep. That matches the existing design. The design doc's §4.4 step 2 and §5.4 are synced and state the invariant.
- **`keep_in_flight`:** The new guard in both slot loops is correct. The entry is popped only after normal completion or a committed cancellation release.
- **Coverage:** `runner.py:1332` (carrying the breaker note after a `schema_behind` rollover) is the only new line still uncovered. It mirrors the `RW-02(c)` path, which is tested.

### Follow-up

#### `RW-01-F1` (Minor) — the production (real-clock) `schema_behind` cap has no regression test

- **Problem:** Every `RW-01` test uses a fake clock, so `is_happy_path` is always `False` and the new `"schema_behind" not in …notes` exclusion (`runner.py:1362`) is never reached. With that line removed, all 624 backend tests pass. On the real clock that line is what keeps the cap in place. Without it, the single-snapshot happy path uses the DB `now()` as `finished_at`, and the window absorbs the whole wait again.
- **Reproduction:** a scratch test (deleted afterwards) used the `DW-T17` technique: `now_fn=None`, and `next_window_end` patched to a 400 ms first window. It put the schema behind for 1.5 s across the boundary.
  - With the fix: R1 is `partial` / `schema_behind`, `duration_ms = 51`.
  - With the exclusion reverted: R1 `duration_ms = 1563`, so the wait was recorded inside the window.
- **Expected fix:** add a committed real-clock (`now_fn=None`) regression test. Invariant: *on the production clock, a window interrupted by `schema_behind` across its boundary is finalized with `finished_at` at or before the time it went behind, never at the clear time.* Revert-prove it against `runner.py:1362`. Optionally assert that the `llm_breaker_open` carry at `runner.py:1332` is applied.

**Residual risks needing owner acceptance:** none.

---

## Resolutions — Pass 2 (2026-12-21)

- **RW-01-F1** — Fixed. Added real-clock (`now_fn=None`) integration test `test_rw01_f1_real_clock_schema_behind_caps_finished_at_and_carries_breaker` in `backend/tests/integration/test_daemon_run_windows.py` that uses a 600 ms first window with an open `chat_breaker`, places the daemon in `schema_behind` for 1.2 s across the boundary, clears `schema_behind`, and asserts:
  1. `r1.status == "partial"`, `"schema_behind" in r1.notes`, `r1.finished_at <= t_went_behind + 150ms`, `(t_clear - r1.finished_at) >= 0.8s`, and `r1.duration_ms < 800` (proving `runner.py:1362` prevents Step B from substituting DB `now()` on the real clock).
  2. Spying `create_pipeline_run` proves `created_notes[1]` immediately carries `"llm_breaker_open"` across the `schema_behind` rollover (covering and proving `runner.py:1331-1332`).
  - *Independent revert proofs:*
    1. Removed `and "schema_behind" not in to_flush[0].snapshot.notes` at `runner.py:1362` → `test_rw01_f1` failed (`AssertionError: assert 2026-12-21 16:07:47.947 <= 2026-12-21 16:07:46.711 + 150ms`, absorbing the 1.2 s wait); restored → passed.
    2. Removed `if chat_breaker.is_open or embed_breaker.is_open: window.notes.add("llm_breaker_open")` at `runner.py:1331-1332` → `test_rw01_f1` failed (`AssertionError: assert (None is not None)` on `created_notes[1]`); restored → passed.
  - *Coverage:* Both `runner.py:1332` (and branch `1321->1334`) and `runner.py:1362` are now 100% covered in `pytest --cov-report=term-missing` (`runner.py` 90%, zero missing lines/branches in `1295-1365`).

### Verification Summary (`make check`, 2026-12-21)
- **`make check` (exit 0):**
  - `ruff check` + `ruff format --check`: 213 files clean; `mypy src`: 0 issues across 103 files.
  - Backend: **625 passed, 12 deselected**, total coverage **89.89%** (`runner.py` **90%**, `metrics.py` **93%**); critical gate OK (**53/53 ≥ 90%**: `jobs/queue.py` **94.83%**, `worker/llm_slot.py` **90.50%**, lowest overall `worker/stages/extract_content.py` **90.14%**).
  - Client runner: **33 passed** (**94.87%**).
  - `eval-hhem`: **2 passed, 1 skipped**.
  - Frontend: `eslint` + `prettier` + `tsc --noEmit` clean; **133 passed** (17 files, 89.75% stmts / 90.02% branches; all critical ≥ 90% and core ≥ 80% gates OK).

---

## Verification pass 2 (2026-12-21)

- **Scope:** commit `453a050` (test-only; `git diff 0c48e39 453a050 -- backend/src` is empty). Verifier: Claude Code (Opus 5.5).
- **`make check` (exit 0):** backend **625 passed, 12 deselected** (+1, the new test), total **90%**. `runner.py` is at 90%, and line 1332 no longer appears in its `Missing` column. The critical gate is OK (`jobs/queue.py` 94.83%, `worker/llm_slot.py` 90.66%). Client runner 33 passed, `eval-hhem` 2 passed / 1 skipped, frontend 133 passed, all gates OK.

| Finding | Path reverted | Test | Reverted | Restored | Verdict |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `RW-01-F1` | `and "schema_behind" not in to_flush[0].snapshot.notes` removed (`runner.py:1362`) | `test_rw01_f1_real_clock…` | ❌ `finished_at` 16:16:50.73 > went-behind 16:16:49.49 + 150 ms | ✅ | ✅ |
| `RW-01-F1` | `window.notes.add("llm_breaker_open")` after the `schema_behind` rollover (`runner.py:1332`) → `pass` | `test_rw01_f1_real_clock…` | ❌ `None is not None` (R2 created without the note) | ✅ | ✅ |

- **Restore check:** `git diff --quiet` was clean after both reverts.
- **Flakiness:** the new test runs on the real clock with a 600 ms first window. It passed 15 out of 15 isolated runs, and it also passed inside the full `make check` run.
- **Result:** with pass 1, `RW-01` (all 5 fixed paths), `RW-02`–`RW-04` and `RW-01-F1` are all ✅.
- **Drift:** there is exactly one index row for this review. The design header, `docs/design/README.md` and `AGENTS.md` all say *In Implementation Review*, which is consistent until the owner decides. There are no stray untracked files.

**Residual risks needing owner acceptance:** none.

