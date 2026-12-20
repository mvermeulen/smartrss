# Design Note — Daemon Run Windows in `pipeline_runs`

> **Status:** **Draft** *(2026-12-19; written by Claude Code at the project owner's request; owner decisions `DW-Q1`–`DW-Q4` recorded 2026-12-20 (§7); needs a design review and owner approval before any code is written)*
> **Requirements Covered:** `NFR-OPS-01` — "batch/cron run history (`pipeline_runs`)" in the System Health & Pipeline Metrics view ([docs/requirements.md](../requirements.md) §5)
> **Amends:** [`1a`](1a-backend-ingestion-and-security.md) §8.3 (daemon mode), §10.1 (`GET /api/v1/system/health`); [`1c`](1c-client-ui-and-offline-shell.md) "Recent Pipeline / Cron Runs" panel; [data-model.md](../data-model.md) §4.9 (`pipeline_runs.trigger` meaning)
> **Related ADRs:** [ADR 0003](../decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md) (job queue & worker modes). No new ADR needed: this note fills in a value (`scheduler_window`) that the schema already reserves.
> **Suggested finding prefix for its review:** `DW-`

---

## 1. Problem

Only `smartrss worker run-once` writes `pipeline_runs` rows (`trigger='cron_cli'`, `backend/src/smartrss/worker/runner.py:590`). The continuous daemon (`smartrss worker run`), which is the **default** mode (`WORKER_MODE=daemon`), never writes one. The `scheduler_window` trigger value has been in the `ck_pipeline_runs_trigger` check since migration `0001`, but no production code writes it. Only the E2E fixture `frontend/src/test/e2e/e2e_backend.py:898` uses it.

**Observed on `loveland` (2026-12-19).** The System Health "Recent Pipeline / Cron Runs" panel shows 10 `cron_cli` runs from 2026-11-27. That was the last day the host ran in cron mode. The daemon has run the whole pipeline since then, for example 14,196 `poll_feed` jobs, but none of that work is in the panel. The panel looks like a stalled pipeline when the pipeline is healthy. `NFR-OPS-01` asks for run history "so schedules, models, and feed policies can be fine-tuned quantitatively". In daemon mode that history does not exist today.

## 2. Goals & Non-Goals

**Goals**
1. In daemon mode, write one `pipeline_runs` row per fixed wall-clock window (default 1 hour), with `trigger='scheduler_window'`. The row carries the same counters as a `cron_cli` row.
2. The row for the current window is visible while the window is open (`status='running'`) and is updated regularly. The panel therefore also shows that the daemon is alive.
3. A crash or `SIGKILL` never leaves a row in `running` forever.
4. No schema migration, and no change to `cron_cli` behaviour.

**Non-goals**
- Tagging daemon-dispatched `jobs` / `stage_metrics` with `run_id`. They stay `NULL`, as today. In daemon mode, the scheduler leader that dispatches a job is not always the process that runs it, so a per-process window id is not a sound attribution for dispatch.
- Exact counts across a crash. Counts since the last checkpoint (at most one checkpoint interval) are lost (§4.5).
- New counters, or showing `items_researched` / audio counters in the panel. Those are separate UI work.
- Changing mode exclusivity (`1a` §8.3). Running daemon and cron together stays unsupported.

## 3. Options Considered

| Option | Summary | Verdict |
| :--- | :--- | :--- |
| **A. In-process counters per window** *(chosen)* | Reuse `_RunCounters` and the counter increments that `run-once` already does. The daemon passes one counter object to its I/O and LLM loops, saves it to a `running` row on a regular checkpoint, and finalizes it at each window boundary. | Same semantics as `cron_cli` rows from the same code paths. Small change. Loses at most one checkpoint interval of counts on a crash. |
| B. Derive window rows from `stage_metrics` | A periodic task aggregates `stage_metrics` for `[window_start, window_end)` into a row. | Survives crashes and is idempotent. But `stage_metrics` has no "items ingested" count (`items_polled` is a `poll_feed` outcome payload). The two triggers would also use different counting rules, so `cron_cli` and `scheduler_window` rows would not compare. Rejected. |
| C. UI-only relabel (option 1 in the owner discussion) | The panel says it covers cron runs only. | Solves the confusion but not the missing history. Not shipped as a stopgap (`DW-Q4`). |

## 4. Design

### 4.1 Window boundaries

- New setting `WORKER_RUN_WINDOW_MINUTES` (env, Level 1). Default **`60`** (owner decision `DW-Q1`). Allowed values are the divisors of `1440` in `[5, 1440]`: `5, 10, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440`. Settings validation rejects any other value, with a clear message, so windows always line up with UTC midnight.
- Window `k` covers `[floor_to_window(now_utc), floor_to_window(now_utc) + W)`.
- At startup the daemon opens a window **immediately**, starting at the actual start time. This partial first window ends at the next boundary. Every later window is a full aligned window. Rows therefore read as 14:00, 15:00, …, with a short first row after a restart.

### 4.2 Run-window task (`_run_window_loop` in `run_worker_daemon`)

The supervisor runs a new task next to the scheduler, reaper, I/O and LLM tasks. It owns one `_DaemonRunWindow` holder:

```python
@dataclass(slots=True)
class _DaemonRunWindow:
    run_id: uuid.UUID
    window_end: datetime          # UTC boundary
    counters: _RunCounters        # same object for the daemon's whole life
    stages_seen: set[str]
    notes: set[str]               # e.g. "llm_breaker_open", "worker_shutdown"
```

Every `RUN_WINDOW_CHECKPOINT_SECONDS = 60` seconds, and at once when `stop` is set:

1. **Checkpoint.** If `now < window_end`, `UPDATE pipeline_runs SET <counters>, stages = <sorted stages_seen> WHERE id = run_id AND status = 'running'`. The row stays `running`, and `finished_at` / `duration_ms` stay `NULL`.
2. **Rollover.** If `now >= window_end`, call `snapshot_and_reset()`. It reads every counter field, `stages_seen` and `notes` into an immutable snapshot, then zeroes the live object. There is **no `await` between the read and the reset**. All increments happen on the one event-loop thread, so no increment is lost or counted twice. The task then:
   - calls `finalize_pipeline_run(run_id, status=…, <snapshot counters>, notes=…)` with the status rule in §4.4,
   - calls `create_pipeline_run(trigger='scheduler_window', stages=[])` for the next window,
   - and swaps `run_id` / `window_end` in the holder.
   The finalize and create go in **one transaction**. If the write fails, the snapshot stays pending in memory and is retried on the next checkpoint tick. That is logged as `run_window_finalize_failed`, and counters keep accumulating into the new (not yet persisted) window. After `3` consecutive failures the pending snapshot is dropped with a warning, so memory stays bounded and the worker never blocks on telemetry.
3. **Shutdown.** When `stop` is set, the task waits until the I/O and LLM tasks have finished or been released (the existing 30 s grace), then finalizes the current window with note `worker_shutdown`, before the engine is disposed.

A failure of this task must never stop the worker. Each iteration catches and logs exceptions, as `_scheduler_loop` does.

### 4.3 Counting — what is already there and what changes

- **I/O jobs.** The daemon's `_io_worker_loop` passes `counters=window.counters` to `execute_claimed_job`. That parameter exists already, and the daemon passes `None` today. After a successful claim it adds `job.job_type` to `window.stages_seen`.
- **LLM jobs.** `run_llm_daemon_loop` gets new keyword-only parameters `counters: _RunCounters | None = None` and `stages_seen: set[str] | None = None`. It threads `counters` through to the `execute_*_with_breaker` calls, which already accept a `counters` argument (used by `run_llm_once_slot`). It adds each claimed job's type to `stages_seen`. When the chat or embed breaker opens during the window, it adds `llm_breaker_open` to `window.notes`, via a small callback or a shared `notes` set.
- **Attribution.** A counter goes to the window in which the job **finishes**, because the increment hits the live object after any reset. `stages` lists the job types **claimed** in the window. The two can differ for a job that spans a boundary. The design accepts that, and the field descriptions in data-model §4.9 must say so.
- **Not counted**, the same as `cron_cli`: scheduler dispatch, reaper actions, and `shadow_enrich_item` work (`1l`). The reaper's requeue and dead-letter counts are not columns, and adding them is out of scope.
- **Fix to bring along.** `run_worker_once`'s fatal-error `finalize_pipeline_run` call (`runner.py:752`) leaves out `items_researched`, `audio_fetched`, `audio_transcribed` and `total_audio_gpu_ms`. Pass all counters in both finalize paths, and give the daemon a single helper (`_finalize_kwargs(snapshot)`) so the three call sites can't drift apart again.

### 4.4 Status and notes for `scheduler_window` rows

| Condition at finalize | `status` |
| :--- | :--- |
| Window ended normally, `jobs_failed == 0`, no `llm_breaker_open` | `completed` |
| `jobs_failed > 0`, or `llm_breaker_open`, or the window was cut short by `worker_shutdown` | `partial` |
| Orphaned by a crash or kill and closed by the sweeper (§4.5) | `failed` |

`notes` is the sorted, `; `-joined set of `llm_breaker_open`, `worker_shutdown`, `worker_lost` (sweeper), and `checkpoint_failed=N` if any checkpoint write failed. It is `NULL` when the set is empty. A window with no work is still written as `completed` with zero counters: it shows the daemon was alive. This follows owner decision `DW-Q2`.

### 4.5 Orphan sweep (crash / `SIGKILL` / OOM)

The existing reaper task (`_reaper_loop`, every 60 s, `LOCK_REAPER`) gets one more statement, run in the same locked transaction:

```sql
UPDATE pipeline_runs
   SET status = 'failed',
       finished_at = now(),
       duration_ms = GREATEST(0, (EXTRACT(EPOCH FROM (now() - started_at)) * 1000)::int),
       notes = concat_ws('; ', NULLIF(notes, ''), 'worker_lost')
 WHERE trigger = 'scheduler_window'
   AND status = 'running'
   AND started_at < now() - make_interval(mins => :window_minutes + :grace_minutes);
```

- `grace_minutes = 5`. A live daemon rolls its window over within one checkpoint (60 s) of the boundary. A row still `running` more than `W + 5` minutes after its `started_at` therefore belongs to a dead process. This is safe with several daemon replicas, because no live replica holds a row that old. It uses the database `now()`, so it does not depend on the worker's clock.
- The counters on an orphaned row are its last checkpoint. That is where the "at most one checkpoint interval lost" bound comes from.
- `run-once` **also** runs this sweep in its reaper step (workflow step 2, `1a` §8.3), reading the same `WORKER_RUN_WINDOW_MINUTES`. A host switched from daemon to cron mode therefore never keeps a stale `running` daemon row (owner decision `DW-Q3`).
- If `WORKER_RUN_WINDOW_MINUTES` is lowered while an older, longer window is still open, the sweep may mark that row `failed` early. The note says `worker_lost`, and the daemon's next checkpoint for it fails to match (`AND status = 'running'`). The daemon must then open a new window rather than retry forever. The sweep runs on the new value. **Test this explicitly** (`DW-T07`).

### 4.6 API and client

- `GET /api/v1/system/health` is unchanged: the last 10 rows by `started_at DESC`. With 60-minute windows that is about the last 10 hours in daemon mode, and the current window is the top row with `status='running'`.
- `SystemHealthView.tsx`:
  - Title becomes **"Recent Pipeline Runs"**.
  - The Trigger cell shows a label with the raw value as `title`: `scheduler_window` → **"daemon window"**, `cron_cli` → **"cron"**, `manual` → **"manual"**.
  - The Duration cell for a `running` row shows the time elapsed so far, worked out from `started_at`, followed by "so far". It no longer shows "—".
  - The empty-`stages` case (an idle window) renders "—".
- No sync-surface change: `pipeline_runs` is not client-synced.

### 4.7 Volume and retention

24 rows a day at the default window, times 180 days of retention (`METRICS_RETENTION_DAYS`), is about **4,320 rows**, which is negligible. The existing `retention_cleanup` delete on `pipeline_runs.started_at` covers them unchanged. Checkpoints add one single-row `UPDATE` per minute.

## 5. Files Touched (expected)

| File | Change |
| :--- | :--- |
| `backend/src/smartrss/worker/runner.py` | `_DaemonRunWindow`, `_run_window_loop`, `snapshot_and_reset`, pass counters into the I/O loop, finalize on shutdown, `_finalize_kwargs` helper, fatal-path counter fix |
| `backend/src/smartrss/worker/llm_slot.py` | `run_llm_daemon_loop(counters=, stages_seen=, notes=)` threading |
| `backend/src/smartrss/jobs/metrics.py` | `checkpoint_pipeline_run()`, `sweep_orphaned_window_runs()` |
| `backend/src/smartrss/config.py` (settings) | `WORKER_RUN_WINDOW_MINUTES` + divisor-of-1440 validator |
| `frontend/src/components/health/SystemHealthView.tsx` | Title, trigger labels, running duration, empty stages |
| `docs/design/1a-backend-ingestion-and-security.md` §8.3, §10.1, env table | Daemon run windows, new env var |
| `docs/design/1c-client-ui-and-offline-shell.md` | Panel title and labels |
| `docs/data-model.md` §4.9 | `trigger` meanings and the attribution rule |
| `.env.example`, `README.md` (ops) | New env var |

## 6. Test Plan

All tests run against real PostgreSQL where they touch the database. Run-window code is telemetry, not critical core, so the ≥ 80 % overall gate applies. The orphan sweep shares a transaction with the reaper, so its tests sit with the reaper tests.

| ID | Layer | What it proves |
| :--- | :--- | :--- |
| `DW-T01` | unit | `floor_to_window` / next boundary for each allowed `W`, across UTC midnight and a DST change in a non-UTC host timezone (boundaries are UTC) |
| `DW-T02` | unit | Settings reject `W` ∉ divisors of 1440 or outside `[5, 1440]` |
| `DW-T03` | unit | `snapshot_and_reset` covers **every** `_RunCounters` field (reflection over `dataclasses.fields`, so a new counter can't be left out) and leaves the live object zeroed |
| `DW-T04` | integration | Daemon with `W=5` and a fake clock: a startup partial window, then a full window. Rows have the right `started_at` and `finished_at`, the right counters from recorded-fixture `poll_feed` / `extract_content` / `enrich_item` jobs, and `stages` = the claimed types |
| `DW-T05` | integration | Checkpoint: the `running` row's counters update while the window is open, and `finished_at` stays `NULL` |
| `DW-T06` | integration | `SIGTERM` shutdown finalizes the current window as `partial` with note `worker_shutdown` after the in-flight jobs finish |
| `DW-T07` | integration | Orphan sweep: a `running` row older than `W+5` min becomes `failed` / `worker_lost`, and a fresh one is not touched. A lowered `W` makes the live daemon open a new window instead of looping on a swept row. `run-once`'s reaper step sweeps the same rows (`DW-Q3`) |
| `DW-T08` | integration | A finalize write that fails (injected) is retried on the next tick, then dropped after 3 failures with `checkpoint_failed` noted, and the worker keeps processing jobs throughout |
| `DW-T09` | integration | `llm_breaker_open` during a window → `partial` with that note |
| `DW-T10` | integration (regression) | `run-once` fatal path records `items_researched` and the audio counters. Must fail before the §4.3 fix |
| `DW-T11` | integration | `GET /api/v1/system/health` returns a mix of `scheduler_window` and `cron_cli` rows in `started_at DESC` order, including a `running` row with `finished_at = null` |
| `DW-T12` | frontend unit | Trigger labels, the "so far" duration for a running row, "—" for empty stages, and the new title |
| `DW-T13` | E2E | The existing E2E health flow still passes. The `scheduler_window` fixture row in `e2e_backend.py` renders as "daemon window" |

## 7. Owner Decisions (2026-12-20)

| ID | Question | Decision |
| :--- | :--- | :--- |
| `DW-Q1` | Window length | **60 minutes** by default. The 10-row panel covers about 10 hours. |
| `DW-Q2` | Write idle windows? | **Yes.** Zero-count `completed` rows show the daemon was alive, and a gap in rows means it was down. |
| `DW-Q3` | Should `run-once` also sweep orphaned daemon windows? | **Yes** (§4.5). |
| `DW-Q4` | Ship the UI-only relabel (option C) now as a stopgap? | **No.** Wait for this design. |
