# Component Design: Daemon Pipeline Run Windows

> **Status:** **In Design Review** *(2026-12-20; expanded from the 2026-12-19 design note and owner decisions `DW-Q1`–`DW-Q4` of 2026-12-20; awaiting Claude Code design review and project owner approval before any application code is written)*
> **Requirements Covered:** `NFR-OPS-01` — batch/scheduled run history (`pipeline_runs`) in the System Health & Pipeline Performance Metrics view ([docs/requirements.md](../requirements.md) §5)
> **Amends (upon approval, in the implementation commit):** [`1a-backend-ingestion-and-security.md`](1a-backend-ingestion-and-security.md) §4.3, §8.3, §10.1; [`1c-client-ui-and-offline-shell.md`](1c-client-ui-and-offline-shell.md) System Health panel; [data-model.md](../data-model.md) §4.9 (`pipeline_runs.trigger` and attribution semantics)
> **Related ADRs:** [ADR 0003](../decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md) (job queue & worker execution modes). No new ADR is needed: this design populates the `scheduler_window` trigger value already reserved by migration `0001`.
> **Suggested Review Finding Prefix:** `DW-`

---

## 1. Problem, Scope & Boundaries

### 1.1 Problem
Only `smartrss worker run-once` writes `pipeline_runs` rows (`trigger='cron_cli'`, `backend/src/smartrss/worker/runner.py`). The continuous daemon (`smartrss worker run`), which is the **default** execution mode (`WORKER_MODE=daemon`), never writes `pipeline_runs` rows. The `scheduler_window` trigger value has been allowed by `ck_pipeline_runs_trigger` since migration `0001`, but no production code writes it (only the E2E seed fixture `frontend/src/test/e2e/e2e_backend.py` inserts one).

**Observed on `loveland` (2026-12-19):** The System Health "Recent Pipeline / Cron Runs" panel displayed 10 `cron_cli` rows from 2026-11-27—the last day the host ran in cron mode—even though the daemon had processed 14,196+ `poll_feed` jobs since then. The panel made a healthy pipeline appear stalled and left `NFR-OPS-01` unfulfilled in the default deployment mode.

### 1.2 In Scope
1. **Aligned UTC daemon run windows (`trigger='scheduler_window'`)**: In daemon mode (`smartrss worker run`), write one `pipeline_runs` row per aligned UTC wall-clock window (default **60 minutes**, configurable via Level-1 env var `WORKER_RUN_WINDOW_MINUTES`), recording the same counters as `cron_cli`.
2. **Live visibility via periodic checkpoints**: Open a `running` row immediately on daemon startup (once the schema is ready) and checkpoint counters, claimed stages, and notes every 60 seconds while the window is open, so the System Health panel shows live daemon liveness and in-window progress.
3. **Crash-safe orphan sweep (daemon + `run-once`)**: Extend the `LOCK_REAPER`-protected reaper pass (`reap_stale_leases`) to close orphaned `scheduler_window` rows that stayed `running` beyond `W + 5` minutes as `status='failed'` with note `worker_lost`, in both daemon mode and `worker run-once` (`DW-Q3`).
4. **Fenced finalization & graceful shutdown**: Fence all daemon window updates and finalizations on `status = 'running'`, flush and finalize cleanly on `SIGTERM`/`SIGINT` (and abnormal I/O death) after in-flight jobs finish or release, within Docker's `stop_grace_period: 40s`.
5. **`run-once` fatal-path counter parity fix**: Fix `run_worker_once`'s fatal-error handler (`runner.py`) which currently omits `items_researched`, `audio_fetched`, `audio_transcribed`, and `total_audio_gpu_ms` (and `notes` on `RunOnceSummary`), sharing one counter-serialization helper across all three finalization paths.
6. **System Health UI updates**: Rename the panel to **"Recent Pipeline Runs"**, render human-friendly trigger labels (`daemon window`, `cron`, `manual`), show readable durations including `<elapsed> so far` for `running` rows, show `—` for empty `stages`, and surface `run.notes` subtly in the Status cell.

### 1.3 Explicitly Out of Scope
- **No database schema migration**: All required columns and `CHECK` constraints already exist on `pipeline_runs` (`0001`, `0003`, `0010`).
- **No `run_id` tagging on daemon `jobs` or `stage_metrics`**: They remain `NULL` in daemon mode, as today. In daemon mode, the scheduler leader that dispatches a job is not necessarily the process or window that executes it, so a per-process window ID is not a sound dispatch attribution.
- **No exact crash-proof counting**: Counts accumulated since the last 60 s checkpoint (at most one checkpoint interval) are lost on `SIGKILL`/OOM/power loss.
- **No new `pipeline_runs` columns or panel columns** (e.g., showing `items_researched` / audio counters as new table columns is separate UI work).
- **No change to `cron_cli` behavior or mode exclusivity (`1a` §8.3)**: Running daemon and cron simultaneously remains unsupported.
- **No sync-surface change**: `pipeline_runs` remains server-only operational telemetry.

---

## 2. Trade-offs, Design Decisions & Owner Decisions

### 2.1 Architecture Options Evaluated

| Option | Summary | Verdict |
| :--- | :--- | :--- |
| **A. In-process counters per window** *(chosen)* | Reuse `_RunCounters` and the exact counter increments already executed by `run-once`. Pass one shared `_RunCounters` instance to daemon I/O and LLM loops, checkpoint to a `running` row every 60 s, and finalize/roll over atomically at each UTC window boundary. | **Chosen.** Exact counting parity with `cron_cli` from the same code paths; minimal surface area; loses at most one checkpoint interval on `SIGKILL`. |
| B. Derive rows from `stage_metrics` | Periodic task aggregates `stage_metrics` over `[window_start, window_end)`. | **Rejected.** `stage_metrics` has no `items_polled` (items ingested) count, and separate SQL aggregation rules would drift from `cron_cli` counters. |
| C. UI-only relabel | Relabel panel to say "Cron Runs Only". | **Rejected (`DW-Q4`).** Leaves `NFR-OPS-01` unfulfilled in the default mode. |

### 2.2 Owner Decisions (`2026-12-20`)

| ID | Question | Decision |
| :--- | :--- | :--- |
| **`DW-Q1`** | Window length | **60 minutes** default (`WORKER_RUN_WINDOW_MINUTES=60`). The 10-row System Health panel covers ~10 hours. |
| **`DW-Q2`** | Write idle windows? | **Yes.** Zero-count `completed` rows confirm daemon liveness; a gap in rows indicates downtime. |
| **`DW-Q3`** | Should `run-once` also sweep orphaned daemon windows? | **Yes.** `reap_stale_leases` runs the orphan sweep in both daemon `_reaper_loop` and `run_worker_once` step 1. |
| **`DW-Q4`** | Ship UI-only relabel (Option C) as a stopgap? | **No.** Wait for this full capability. |

### 2.3 Detailed Design Decisions (`DW-D01`–`DW-D09`)

| ID | Decision Area | Chosen Approach | Rationale |
| :--- | :--- | :--- | :--- |
| **`DW-D01`** | **Boundary-aware sleep vs. fixed 60 s sleep** | `_run_window_loop` sleeps `min(checkpoint_interval, max(0.0, (window_end - now_utc).total_seconds()))` on `stop.wait()`, and computes the next boundary as `floor_to_window(now_utc, W) + timedelta(minutes=W)`. | Prevents up to 60 s rollover drift so aligned rows actually start at `14:00:00`, `15:00:00`, …, and handles host suspend / multi-window clock jumps cleanly without spinning or creating negative-duration windows. |
| **`DW-D02`** | **Single DB clock (`C5`) with test clock injection** | In production (`started_at=None` / `finished_at=None`), `create_pipeline_run` and `finalize_pipeline_run` use PostgreSQL `now()`, matching `sweep_orphaned_window_runs`. `run_worker_daemon` accepts optional keyword-only `now_fn` + `run_window_checkpoint_seconds` for deterministic fake-clock tests. | Eliminates worker-vs-DB clock skew (`C5`) in production while keeping integration tests (`DW-T04`–`DW-T09`) fast and deterministic. |
| **`DW-D03`** | **Fenced updates & finalization (`C3`) + `stages` update** | All daemon window writes (checkpoint, rollover finalize, shutdown finalize) fence with `WHERE id = :run_id AND status = 'running'` and write `stages = sorted(stages_seen)` and `notes`. `finalize_pipeline_run` gains `stages`, `finished_at`, and `require_running: bool = False`, returning `PipelineRun \| None` instead of `assert run is not None`. | Guarantees stages claimed after the last checkpoint are persisted; prevents a delayed rollover/shutdown from overwriting a sweeper's `failed`/`worker_lost` status; avoids `AssertionError` if a row was already closed or pruned. |
| **`DW-D04`** | **INT32 clamp on `duration_ms` in SQL & Python (`D5`)** | Clamp computed `duration_ms` to `[0, 2_147_483_647]` (PG `INT4` max ≈ 24.85 days) in both `sweep_orphaned_window_runs` SQL and `finalize_pipeline_run`, using `CAST(:param AS int)` syntax (`D5`). | Prevents `NumericValueOutOfRange` from aborting the entire `LOCK_REAPER` transaction if a host restarts after > 24.85 days powered off. |
| **`DW-D05`** | **In-place reset of shared containers** | `_DaemonRunWindow.snapshot_and_reset()` copies values into an immutable `_WindowSnapshot`, then zeroes `counters` in place (via `dataclasses.fields(_RunCounters)`), calls `stages_seen.clear()` and `notes.clear()` in place, advances `window_started_at`/`window_end`, and sets `run_id = None`—with zero `await` points between read and reset. | Callers (`execute_claimed_job`, `run_llm_daemon_loop`) hold references to `counters`, `stages_seen`, and `notes` across `await`s; in-place reset guarantees rollover never orphans those references. |
| **`DW-D06`** | **Circuit breaker hook + carried-over outage tracking** | Add optional `on_open: Callable[[], None] \| None = None` to `LLMCircuitBreaker`, invoked inside `record_outage()`. Wire `chat_breaker` and `embed_breaker` in `run_llm_daemon_loop` to record `llm_breaker_open`, and also record `llm_breaker_open` on loop ticks / new-window start when either breaker is already open (`is_open == True`). Exclude `transcriber_breaker` (on-demand audio service, not continuous LLM). | Catches every breaker open path—including `cluster_item.py` embed & borderline-chat outages and failed half-open probes—and ensures a prolonged 600 s backoff outage is not misreported as `completed` in a subsequent shorter window. |
| **`DW-D07`** | **Explicit `shadow_enrich_item` exclusion** | In `run_llm_daemon_loop`, when `job.job_type == SHADOW_ENRICH_JOB_TYPE`, neither increment `counters` nor add to `stages_seen`. | Matches §1.3 and `1l` isolation: shadow A/B evaluation never pollutes production pipeline run telemetry. |
| **`DW-D08`** | **Supervisor-owned shutdown finalization + `all_io_dead` wake-up** | On `all_io_dead`, call `stop.set()` immediately. `_run_window_loop` exits when `stop` is set; supervisor awaits/cancels it cleanly, drains `worker_group` (`io_tasks` + `llm_task`) and releases `in_flight`, then runs bounded (`<= 3s`) `finalize_on_shutdown()` before `active_adapter.aclose()` / `engine.dispose()`. | Prevents checkpoint/shutdown races, ensures in-flight jobs finishing during the 30 s grace are counted in the final window, avoids losing the window on `all_io_dead`, and fits safely inside Docker's `stop_grace_period: 40s`. |
| **`DW-D09`** | **Readable `Duration` column & `notes` visibility in UI** | Rename `Duration (ms)` → `Duration`, render human-readable durations (`420ms`, `4.2s`, `12m 30s`, `1h 0m`) with exact `ms` in hover `title`, render `<elapsed> so far` (clamped `>= 0`) for `running` rows, and display `run.notes` subtly in the Status cell (`title` + muted sub-line when non-empty). | Makes 60-minute windows readable (avoiding `3600000`) and surfaces `worker_lost`, `worker_shutdown`, `llm_breaker_open`, and `checkpoint_failed=N` directly in the UI without adding a 9th table column. |

---

## 3. Configuration & Window Boundaries

### 3.1 Level-1 Setting: `WORKER_RUN_WINDOW_MINUTES`
Added to `backend/src/smartrss/config.py` (`Settings`):
- **Env var:** `WORKER_RUN_WINDOW_MINUTES` (Level 1, infrastructure-only, never editable via REST API)
- **Type & Default:** `int = Field(default=60, alias="WORKER_RUN_WINDOW_MINUTES")`
- **Allowed values:** Exact divisors of `1440` in `[5, 1440]`:
  ```python
  ALLOWED_RUN_WINDOW_MINUTES: frozenset[int] = frozenset(
      {5, 10, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440}
  )
  ```
- **Validator (`@field_validator("worker_run_window_minutes")`)**: Rejects any value not in `ALLOWED_RUN_WINDOW_MINUTES` with a clear `ValueError` listing the allowed values so windows always align evenly with UTC midnight (`00:00 UTC`).
- **Infra wiring**:
  - `.env.example`: document `WORKER_RUN_WINDOW_MINUTES=60` right after `WORKER_POLL_INTERVAL_SECONDS=30`.
  - `docker-compose.yml`: pass `WORKER_RUN_WINDOW_MINUTES: ${WORKER_RUN_WINDOW_MINUTES:-60}` under `services.worker.environment`.
  - `README.md`: document `WORKER_RUN_WINDOW_MINUTES` in the worker configuration / daemon-mode section.

### 3.2 UTC Window Boundary Math
Pure helper functions (in `backend/src/smartrss/worker/runner.py` or a small pure helper module imported by `runner.py`):

```python
def floor_to_window(ts: datetime, window_minutes: int) -> datetime:
    """Floor a timezone-aware timestamp to the aligned UTC window boundary."""
    if ts.tzinfo is None:
        raise ValueError("ts must be timezone-aware")
    utc = ts.astimezone(UTC)
    minutes_since_midnight = utc.hour * 60 + utc.minute
    floored_minute = (minutes_since_midnight // window_minutes) * window_minutes
    return utc.replace(
        hour=floored_minute // 60,
        minute=floored_minute % 60,
        second=0,
        microsecond=0,
    )

def next_window_end(ts: datetime, window_minutes: int) -> datetime:
    """Return the exclusive UTC upper boundary (> ts) for the window containing ts."""
    return floor_to_window(ts, window_minutes) + timedelta(minutes=window_minutes)
```

**Properties guaranteed:**
- Always UTC (`astimezone(UTC)`), completely immune to non-UTC host timezones or DST transitions (`DW-T01`).
- Strictly `floor_to_window(ts, W) <= ts < next_window_end(ts, W)` for all `ts` (including exact boundary timestamps like `14:00:00.000000`, where `floor` is `14:00:00` and `next_window_end` is `15:00:00`).
- **Startup partial window**: When the daemon starts at e.g. `13:47:23 UTC` with `W=60`, the first window starts at `13:47:23 UTC` and ends at `14:00:00 UTC`. Every subsequent window starts right at `14:00:00`, `15:00:00`, … (modulo event-loop scheduling latency).
- **Clock jump / suspend resilience**: Recomputing `window_end = next_window_end(now_utc, W)` on rollover guarantees `window_end > now_utc` even after a multi-hour host sleep or fake-clock jump.

---

## 4. Daemon Run-Window Lifecycle & State Machine

### 4.1 In-Memory Data Structures (`worker/runner.py`)

```python
RUN_WINDOW_CHECKPOINT_SECONDS = 60.0
RUN_WINDOW_MAX_FINALIZE_ATTEMPTS = 3
RUN_WINDOW_SHUTDOWN_TIMEOUT_SECONDS = 3.0
ORPHAN_WINDOW_GRACE_MINUTES = 5

@dataclass(frozen=True, slots=True)
class _WindowSnapshot:
    run_id: uuid.UUID | None
    started_at: datetime
    finished_at: datetime
    counters: _RunCounters          # immutable copy of values at rollover
    stages: tuple[str, ...]         # sorted unique claimed job types
    notes: frozenset[str]           # e.g. {"llm_breaker_open"}
    checkpoint_failures: int

@dataclass(slots=True)
class _PendingFinalize:
    snapshot: _WindowSnapshot
    attempts: int = 1               # 1..RUN_WINDOW_MAX_FINALIZE_ATTEMPTS

@dataclass(slots=True)
class _DaemonRunWindow:
    window_minutes: int
    window_started_at: datetime
    window_end: datetime
    run_id: uuid.UUID | None = None
    counters: _RunCounters = field(default_factory=_RunCounters)
    stages_seen: set[str] = field(default_factory=set)
    notes: set[str] = field(default_factory=set)
    checkpoint_failures: int = 0
    pending_finalize: _PendingFinalize | None = None
```

### 4.2 Atomic `snapshot_and_reset` (Zero-`await` & In-Place Reset)
`snapshot_and_reset(now: datetime) -> _WindowSnapshot` executes synchronously with **no `await`**:
1. Copies every field of `self.counters` by iterating `dataclasses.fields(_RunCounters)` into a fresh `_RunCounters` snapshot instance (so any counter added to `_RunCounters` in the future is automatically captured and reset — verified by reflection in `DW-T03`).
2. Copies `tuple(sorted(self.stages_seen))`, `frozenset(self.notes)`, `self.checkpoint_failures`, `self.run_id`, `self.window_started_at`, and `finished_at=now`.
3. Resets live state **in place** (never rebinding `self.counters`, `self.stages_seen`, or `self.notes`):
   - For each `f` in `dataclasses.fields(_RunCounters)`: `setattr(self.counters, f.name, 0)`.
   - `self.stages_seen.clear()`
   - `self.notes.clear()`
   - `self.checkpoint_failures = 0`
4. Advances window state:
   - `self.run_id = None`
   - `self.window_started_at = now`
   - `self.window_end = next_window_end(now, self.window_minutes)`
5. Returns the `_WindowSnapshot`.

Because all asyncio tasks run cooperatively on one event-loop thread and there is no `await` between step 1 and step 4, no counter increment, stage claim, or breaker note can be lost or double-counted across a boundary.

### 4.3 Lifecycle State Diagram

```mermaid
stateDiagram-v2
    [*] --> SchemaBehind: "Daemon start (schema behind)"
    [*] --> OpenRow: "Daemon start (schema ready)"
    SchemaBehind --> OpenRow: "Schema reaches head"
    SchemaBehind --> Stopped: "SIGTERM / stop (no DB writes)"

    OpenRow --> Running: "INSERT pipeline_runs (running)"
    OpenRow --> Unpersisted: "Startup DB error (logged)"

    Unpersisted --> Running: "Tick creates row with live counters"
    Unpersisted --> RolloverPending: "now >= window_end"
    Unpersisted --> FinalizingShutdown: "stop set after workers drain"

    Running --> Running: "Checkpoint tick (now < window_end, rowcount=1)"
    Running --> ReopenAfterSweep: "Checkpoint tick (rowcount=0: swept)"
    ReopenAfterSweep --> Running: "Reset live state + INSERT new row"
    Running --> RolloverPending: "now >= window_end (snapshot_and_reset)"
    Running --> FinalizingShutdown: "stop set after workers drain"

    RolloverPending --> Running: "1-tx fenced finalize + INSERT next row"
    RolloverPending --> RetryPending: "DB error (attempts < 3)"
    RetryPending --> Running: "Next tick 1-tx finalize + INSERT ok"
    RetryPending --> DroppedPending: "3rd failure -> drop + add checkpoint_failed"
    DroppedPending --> Unpersisted: "Next tick opens current window"
    RetryPending --> FinalizingShutdown: "stop set (flush best-effort)"

    FinalizingShutdown --> Stopped: "Fenced finalize (partial, worker_shutdown)"
    Stopped --> [*]
```

### 4.4 Step-by-Step Behavior of `_run_window_loop`

1. **Initialization (before spawning worker tasks)**:
   - Construct `window = _DaemonRunWindow(window_minutes=cfg.worker_run_window_minutes, window_started_at=start_ts, window_end=next_window_end(start_ts, cfg.worker_run_window_minutes))`.
   - If `not startup_schema.is_behind`, make one best-effort attempt (wrapped in `try/except Exception`) to insert the initial `running` row (`trigger='scheduler_window'`, `stages=[]`, `started_at=start_ts if custom_clock else DB now()`). If that fails, log `run_window_init_failed` and leave `window.run_id = None` so `_run_window_loop` opens it on the first healthy tick (`L1`).
2. **Loop guard (`D8`)**:
   - On every iteration while `not stop.is_set()`:
     - Check `schema_res = await checker.check(resolved_engine)`. If `schema_res.is_behind`, wait on `stop.wait()` for `min(checkpoint_interval, max(idle_poll_seconds, 0.2))` and `continue` (zero writes to `pipeline_runs` while behind).
3. **Sleep calculation (`DW-D01`)**:
   - Compute `now = now_fn()`.
   - If `now < window.window_end` and `window.pending_finalize is None` and `window.run_id is not None`:
     - `wait_s = min(checkpoint_interval_seconds, max(0.0, (window.window_end - now).total_seconds()))`
     - `await asyncio.wait_for(stop.wait(), timeout=wait_s)` (suppressing `TimeoutError`).
     - If `stop.is_set()`, `break` immediately (supervisor owns shutdown finalization).
     - Recompute `now = now_fn()`.
   - *(When `window.pending_finalize is not None` or `window.run_id is None`, sleep `min(checkpoint_interval_seconds, max(0.0, (window.window_end - now).total_seconds()))` after each attempt so failed DB writes retry once per checkpoint tick rather than busy-spinning, `L6`.)*
4. **Step A — Retry pending rollover (if `window.pending_finalize is not None`)**:
   - Execute one transaction (`async with session_factory() as session:`):
     - If `pending.snapshot.run_id is not None`: call fenced `finalize_pipeline_run(..., finished_at=pending.snapshot.finished_at if custom_clock else None, require_running=True)` using the snapshot's counters, `stages`, status, and notes (including `checkpoint_failed = snapshot.checkpoint_failures + (pending.attempts - 1)` if `> 0`, so a recovered retry records the prior failed attempts). If `0` rows matched, log `run_window_already_closed` (not an error).
     - If `now < window.window_end` (still in the window created after `snapshot_and_reset`): create the new `running` row for the current window seeded with live `window.counters`, `sorted(window.stages_seen)`, and formatted `notes` (passing `started_at=window.window_started_at` only when a custom `now_fn` is injected, else `started_at=None` so PostgreSQL's transaction `now()` makes `R1.finished_at == R2.started_at` identically with zero clock skew, `C5`), then commit and assign `window.run_id = new_run.id` and `window.pending_finalize = None`.
     - *(If `now >= window.window_end`, commit just the pending finalize and clear `window.pending_finalize = None`; Step B below will immediately roll over the current window.)*
   - On exception:
     - Log `run_window_finalize_failed` with `attempts=pending.attempts`.
     - If `pending.attempts >= RUN_WINDOW_MAX_FINALIZE_ATTEMPTS` (`3`):
       - Log warning `run_window_finalize_dropped` (with `run_id` and snapshot counters), set `window.pending_finalize = None`, and increment `window.checkpoint_failures += pending.attempts` so the failure count surfaces in `notes` once DB writes resume (`DW-T08`).
     - Else:
       - `pending.attempts += 1`, sleep until next tick, and `continue`.
5. **Step B — Rollover (if `now >= window.window_end`)**:
   - If `window.pending_finalize is not None` (defensive `L4` bound; only possible if `checkpoint_interval >= W` or on a large clock jump): drop the older `pending_finalize` with warning `run_window_finalize_dropped` and add its `attempts` to `window.checkpoint_failures`.
   - Call `snap = window.snapshot_and_reset(now)`.
   - If either `chat_breaker.is_open` or `embed_breaker.is_open` is currently `True`, immediately add `"llm_breaker_open"` to the **new** window's `window.notes` (`DW-D06`).
   - Execute **one transaction**:
     - If `snap.run_id is not None`: call fenced `finalize_pipeline_run(..., finished_at=snap.finished_at if custom_clock else None, require_running=True)`. If `0` rows matched, log `run_window_already_closed` (do NOT fail or retry).
     - Call `create_pipeline_run(session, trigger="scheduler_window", stages=sorted(window.stages_seen), ...)` for the new window (passing `started_at=window.window_started_at` only when a custom `now_fn` is injected, else `started_at=None` so PostgreSQL transaction `now()` gives `R1.finished_at == R2.started_at`, `C5`), commit, and set `window.run_id = new_run.id`.
   - On exception:
     - Log `run_window_finalize_failed` (`attempt=1`), store `window.pending_finalize = _PendingFinalize(snapshot=snap, attempts=1)` (leaving `window.run_id = None` while live counters accumulate into the new window), and sleep until next tick.
6. **Step C — Checkpoint (if `now < window.window_end`)**:
   - If `window.run_id is None`:
     - Insert a new `running` row with current live `counters`, `sorted(stages_seen)`, and formatted `notes` (`started_at=window.window_started_at` only when a custom `now_fn` is injected, else DB `now()`, `C5`; catching exceptions → `checkpoint_failures += 1`, log `run_window_checkpoint_failed`).
   - Else:
     - Call `updated = await checkpoint_pipeline_run(session, run_id=window.run_id, counters=window.counters, stages=sorted(window.stages_seen), notes=window.format_notes())`.
     - If `not updated` (`rowcount == 0`, meaning the row was swept early—e.g. `WORKER_RUN_WINDOW_MINUTES` was lowered or the process stalled beyond `W + 5` min):
       - Log warning `run_window_row_lost_reopening` (`lost_run_id=window.run_id`).
       - Reset live counters/stages/notes/checkpoint_failures in place via `window.snapshot_and_reset(now)` (discarding the snapshot so already-checkpointed counts on the swept row are not double-counted; re-applying `llm_breaker_open` if a breaker is currently open).
       - Insert a fresh `running` row for `[now, next_window_end(now, W))` (`started_at=window.window_started_at` only when a custom `now_fn` is injected, else DB `now()`) and set `window.run_id = new_run.id`.
     - On DB exception: increment `window.checkpoint_failures += 1`, log `run_window_checkpoint_failed`.
7. **Loop survival (`L1`)**:
   - The entire iteration body (including `checker.check(resolved_engine)`) is wrapped in `try/except asyncio.CancelledError: raise` / `except Exception: logger.exception(...)`, followed by a bounded sleep on `stop.wait()`. A telemetry or DB blip never stops the worker daemon.

### 4.5 Graceful Shutdown Sequencing (`DW-D08`, `L2`)
In `run_worker_daemon`:
1. If all I/O worker tasks exit unexpectedly (`all_io_dead`), call `stop.set()` immediately before breaking out of the supervisor wait loop so `reaper_task`, `llm_task`, and `run_window_task` wake up without waiting for timeouts.
2. Cancel `sched_task`. Wait up to `min(shutdown_grace_seconds, 5.0)` for `reaper_task` and `run_window_task` to finish any in-flight DB write (cancelling whichever is still pending), then `gather(..., return_exceptions=True)`.
3. Wait up to `shutdown_grace_seconds` (`30s`) for `worker_group = [*io_tasks, llm_task]` to finish in-flight jobs; cancel any remaining tasks and `gather(..., return_exceptions=True)`.
4. In `finally:`:
   - Release any remaining `in_flight` job leases back to `queued` (existing behavior).
   - **Finalize the daemon run window** (before `active_adapter.aclose()` and before `cli.py` disposes `engine`), wrapped in `asyncio.wait_for(..., timeout=RUN_WINDOW_SHUTDOWN_TIMEOUT_SECONDS)` (`3.0s`) and `try/except Exception`:
     - Skip if `(await checker.check(resolved_engine)).is_behind`.
     - If `window.pending_finalize is not None`: attempt one best-effort fenced finalize of `pending_finalize.snapshot`.
     - Add `"worker_shutdown"` to `window.notes`.
     - If `window.run_id is not None`: fenced `finalize_pipeline_run(..., status="partial", stages=sorted(window.stages_seen), notes=window.format_notes(), require_running=True)`.
     - Else (window never persisted yet, e.g., quick start→SIGTERM after an earlier rollover drop): insert and immediately finalize a `scheduler_window` row with `status="partial"` and `worker_shutdown` (using `window.window_started_at` and current counters/stages/notes).
   - Close `active_adapter` (if owned) and log daemon stop.

**Timing budget check against `docker-compose.yml` (`stop_grace_period: 40s`):**
`reaper_task` + `run_window_task` (shared wait `<= 5s`) + `worker_group` (`<= 30s`) + `in_flight` release + `finalize_on_shutdown` (`<= 3s`) = **at most 38 s < 40 s**.

---

## 5. Counting Parity, Circuit Breakers & Status Rules

### 5.1 I/O Worker Loop (`runner.py`)
In `run_worker_daemon._io_worker_loop`:
- Right after `claim_next_job` returns a non-`None` `job`, record `window.stages_seen.add(job.job_type)`.
- Pass `counters=window.counters` to `execute_claimed_job(...)` (which already accepts `counters: _RunCounters | None = None` and updates `feeds_polled`, `feeds_not_modified`, `items_polled`, `items_extracted`, `items_researched`, `audio_fetched`, and `jobs_failed` identically to `run_worker_once`).

### 5.2 LLM Daemon Loop (`worker/llm_slot.py`)
Extend `LLMCountersLike` protocol with optional/full parity attributes (matching `_RunCounters`):
```python
class LLMCountersLike(Protocol):
    items_clustered: int
    items_enriched: int
    total_llm_ms: int
    audio_transcribed: int
    total_audio_gpu_ms: int
    jobs_failed: int
```
Add keyword-only parameters to `run_llm_daemon_loop`:
- `counters: LLMCountersLike | None = None`
- `stages_seen: set[str] | None = None` *(mutated in place only; never rebound)*
- `notes: set[str] | None = None` *(mutated in place only; never rebound)*

Wiring inside `run_llm_daemon_loop`:
1. **Stage tracking**: After `claim_next_job` returns a `job`, if `stages_seen is not None and job.job_type != SHADOW_ENRICH_JOB_TYPE`: `stages_seen.add(job.job_type)` (`DW-D07`).
2. **Counter threading**: Pass `counters=counters` to all six production LLM executors (matching `run_llm_once_slot`):
   - `execute_cluster_job_with_breaker`
   - `execute_enrich_digest_entry_with_breaker`
   - `execute_ground_digest_transcript_with_breaker`
   - `execute_transcribe_audio_with_breaker`
   - `execute_refresh_digest_coverage_with_breaker`
   - `execute_enrich_job_with_breaker`
   - **Never** pass `counters` to `execute_shadow_enrich_job_with_breaker`.
3. **Breaker outage tracking (`DW-D06`)**:
   - Add `on_open: Callable[[], None] | None = None` to `LLMCircuitBreaker`, called at the end of `LLMCircuitBreaker.record_outage(...)`.
   - In `run_worker_daemon`, instantiate `chat_breaker = LLMCircuitBreaker(on_open=_mark_llm_breaker_open)` and `embed_breaker = LLMCircuitBreaker(on_open=_mark_llm_breaker_open)` where `_mark_llm_breaker_open` adds `"llm_breaker_open"` to `window.notes`.
   - Also in `run_llm_daemon_loop`: if callers pass pre-constructed breakers without `on_open` (or if a breaker remains open across a rollover without firing a new probe during a short window), check `if notes is not None and (chat_breaker.is_open or slot_embed_breaker.is_open): notes.add("llm_breaker_open")` both at the start of each active loop iteration (after `schema_behind` check) **and** immediately after each dispatched job completes (so a breaker opening right before `stop` is never missed).
   - `slot_transcriber_breaker` is **not** wired to `llm_breaker_open` because `whisper-server` is an independent, on-demand audio transcription service rather than the continuous LLM enrichment/clustering pipeline.

### 5.3 Boundary-Spanning Attribution Rule
- **Counters** are attributed to the window in which the job **finishes** (since increments happen on completion against the live `_RunCounters` object).
- **`stages`** lists the distinct production `job_type`s **claimed** during the window.
- For a job claimed at `13:59:58` and finished at `14:00:02`, its `job_type` appears in the `13:00` window's `stages` and its counter increment appears in the `14:00` window. This trade-off is deliberate (avoiding per-job window tagging and lock contention) and will be documented in `data-model.md` §4.9.
- **Not counted** (identical to `cron_cli`): scheduler dispatch ticks, reaper passes, and `shadow_enrich_item` jobs (`1l`).

### 5.4 Status & `notes` Rules for `scheduler_window` Rows

| Condition at finalize | `status` |
| :--- | :--- |
| Window ended normally, `jobs_failed == 0`, `"llm_breaker_open"` not in `notes` | `completed` |
| `jobs_failed > 0`, OR `"llm_breaker_open"` in `notes`, OR cut short by `"worker_shutdown"` | `partial` |
| Orphaned by crash/`SIGKILL`/OOM and closed by orphan sweeper (§6.2) | `failed` |

- **Idle windows (`DW-Q2`)**: A window with zero jobs and no outages is written as `completed` with zero counters and `stages = []`.
- **`notes` formatting**: Collect non-empty entries from `notes` (`"llm_breaker_open"`, `"worker_shutdown"`, `"worker_lost"`) plus `f"checkpoint_failed={checkpoint_failures}"` when `checkpoint_failures > 0`; sort alphabetically and join with `"; "`. Store `NULL` when empty.
- Note that a transient checkpoint error that later recovers (or a finalize retry that succeeds) records `checkpoint_failed=N` in `notes` for operator visibility while leaving `status = 'completed'` if no jobs failed and no breaker/shutdown occurred.

### 5.5 Shared Counter Helper & `run_worker_once` Fatal-Path Fix
Add `_counter_finalize_kwargs(counters: _RunCounters) -> dict[str, int]` in `worker/runner.py` returning all 12 counter fields (`feeds_polled`, `feeds_not_modified`, `items_polled`, `items_extracted`, `items_clustered`, `items_researched`, `items_enriched`, `jobs_failed`, `total_llm_ms`, `audio_fetched`, `audio_transcribed`, `total_audio_gpu_ms`) and use it in:
1. `run_worker_once` normal finalize (`runner.py:821`),
2. `run_worker_once` fatal-error finalize (`runner.py:752`) — **fixes missing `items_researched`, `audio_fetched`, `audio_transcribed`, `total_audio_gpu_ms`**, and also populate those 4 fields + `notes` on the returned fatal `RunOnceSummary` (`runner.py:767`),
3. Daemon window checkpoint & finalize paths.

---

## 6. Database Persistence & Orphan Window Sweep

### 6.1 `backend/src/smartrss/jobs/metrics.py`
No migration is required; `pipeline_runs` already has all columns and `ck_pipeline_runs_trigger` (`'scheduler_window'`, `'cron_cli'`, `'manual'`) and `ck_pipeline_runs_status` (`'running'`, `'completed'`, `'partial'`, `'failed'`).

Functions added / updated:
1. **`create_pipeline_run(session, *, trigger, stages, started_at: datetime | None = None, counters... = 0, notes: str | None = None) -> PipelineRun`**
   - When `started_at is None`, lets PostgreSQL assign `started_at = now()` via `server_default` (single DB clock, `C5`), flushing and refreshing `started_at`. When a fake clock passes explicit `started_at`, writes that UTC timestamp.
   - Optional initial counters and `notes` default to `0` / `None` (backwards-compatible with `cron_cli`), used when creating a row after a startup DB blip or delayed rollover so already-accumulated live counts are persisted immediately.
2. **`checkpoint_pipeline_run(session, *, run_id: uuid.UUID, stages: Sequence[str], feeds_polled=0, ..., total_audio_gpu_ms=0, notes: str | None = None) -> bool`**
   - Executes a single fenced `UPDATE pipeline_runs SET stages = ..., <all 12 counters>, notes = ... WHERE id = :run_id AND status = 'running'`.
   - Leaves `status = 'running'`, `finished_at = NULL`, `duration_ms = NULL`.
   - Returns `(result.rowcount or 0) > 0`.
3. **`finalize_pipeline_run(session, *, run_id: uuid.UUID, status: str, ..., stages: Sequence[str] | None = None, finished_at: datetime | None = None, require_running: bool = False) -> PipelineRun | None`**
   - Computes `duration_ms` clamped to `[0, 2_147_483_647]` (`DW-D04`):
     - When `finished_at is None`, uses PostgreSQL `now()` in SQL (`CAST(LEAST(2147483647, GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (now() - started_at)) * 1000))) AS int)`), ensuring single-clock consistency (`C5`).
     - When `finished_at` is provided (fake-clock tests), computes `min(2_147_483_647, max(0, int((finished_at - started_at) * 1000)))`.
   - Updates `stages` whenever `stages is not None`.
   - When `require_running=True` (all daemon window finalizations), adds `AND status = 'running'` to the `WHERE` clause and returns `None` if `0` rows matched (no `assert run is not None`, `DW-D03`).
   - Existing `cron_cli` callers (`require_running=False`) remain backwards-compatible and continue receiving the finalized `PipelineRun`.
4. **`sweep_orphaned_window_runs(session, *, window_minutes: int, grace_minutes: int = ORPHAN_WINDOW_GRACE_MINUTES) -> int`**
   - Runs the single atomic SQL statement:
     ```sql
     UPDATE pipeline_runs
        SET status = 'failed',
            finished_at = now(),
            duration_ms = CAST(
                LEAST(
                    2147483647,
                    GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (now() - started_at)) * 1000))
                ) AS int
            ),
            notes = concat_ws('; ', NULLIF(notes, ''), 'worker_lost')
      WHERE trigger = 'scheduler_window'
        AND status = 'running'
        AND started_at < now() - make_interval(mins => CAST(:max_age_minutes AS int))
     ```
     with `max_age_minutes = window_minutes + grace_minutes`.
   - Returns `int(result.rowcount or 0)`.

### 6.2 Reaper Integration (`jobs/queue.py` & `worker/runner.py`)
- Add `orphaned_runs_swept: int = 0` to `ReapResult` (default `0` so existing callers/tests stay compatible).
- Add optional keyword-only `run_window_minutes: int | None = None` to `reap_stale_leases(...)` (defaulting to `get_settings().worker_run_window_minutes` when `None`).
- Inside `reap_stale_leases`'s existing `LOCK_REAPER` transaction (right before `await session.commit()`), call:
  ```python
  orphaned_runs_swept = await sweep_orphaned_window_runs(
      session,
      window_minutes=effective_window_minutes,
      grace_minutes=ORPHAN_WINDOW_GRACE_MINUTES,
  )
  ```
- Pass `run_window_minutes=cfg.worker_run_window_minutes` from `_reap_stale_leases_with_handlers(...)`, which is shared by **both** daemon `_reaper_loop` and `run_worker_once` step 1 (`DW-Q3`).
- **Safety properties**:
  - Uses PostgreSQL `now()` exclusively—no dependency on worker host clocks.
  - Safe under multiple daemon replicas: no live daemon holds a `running` row older than `W + 1 min` (1 checkpoint tick past rollover), well under `W + 5 min`.
  - If `WORKER_RUN_WINDOW_MINUTES` is lowered while a longer window is open (or a `run-once` invocation runs with a smaller `W`), the sweeper closes the older row as `failed`/`worker_lost`, and the live daemon's next fenced checkpoint sees `0` rows updated and cleanly opens a new window instead of looping (`DW-T07`).
  - Orphaned rows retain the counters, stages, and notes from their last checkpoint (at most 60 s of counts lost).

### 6.3 Volume & Retention
At `W = 60` minutes: `24 rows/day × 180 days = 4,320 rows` (even at `W = 5`: `51,840 rows` ≈ a few MB). The existing daily `retention_cleanup` delete (`DELETE FROM pipeline_runs WHERE started_at < now() - INTERVAL '180 days'`) covers `scheduler_window` rows unchanged. Checkpoints add one single-row PK `UPDATE` per minute.

---

## 7. API & Frontend System Health UI

### 7.1 `GET /api/v1/system/health` (`api/routes/system.py`)
- Response schema (`SystemHealthResponse.recent_runs: list[PipelineRunResponse]`) is **unchanged**.
- Add secondary tie-breaker `PipelineRun.id.desc()` to `ORDER BY PipelineRun.started_at DESC, PipelineRun.id DESC LIMIT 10` for deterministic ordering when timestamps coincide.
- With `W = 60`, the 10 rows show the live `running` window at the top (`finished_at: null`, `duration_ms: null`) followed by the previous ~9 completed/partial/failed hours (or mixed `scheduler_window` + `cron_cli` rows after a mode switch).

### 7.2 `SystemHealthView.tsx` & Pure Formatting Helpers
Extract pure formatting helpers (e.g., `frontend/src/components/health/pipelineRunFormat.ts`) for clean unit testability (`DW-T12`):

1. **Panel title**: `"Recent Pipeline / Cron Runs"` → **`"Recent Pipeline Runs"`**.
2. **Trigger cell (`formatPipelineRunTrigger(trigger: string)`)**:
   - `"scheduler_window"` → `"daemon window"`
   - `"cron_cli"` → `"cron"`
   - `"manual"` → `"manual"`
   - Any unknown value → raw `trigger`
   - Render with `title={run.trigger}` so the raw enum value is inspectable on hover.
3. **Stages cell**:
   - `run.stages.length > 0 ? run.stages.join(", ") : "—"` (handles idle daemon windows cleanly).
4. **Status cell**:
   - Keep capitalized status text (`running` / `completed` / `partial` / `failed`) so existing E2E assertions (`toContainText("partial")`) remain green.
   - If `run.notes` is non-empty, attach `title={run.notes}` and render a compact muted note line (`text-[11px] text-slate-500`) underneath the status so `worker_lost`, `worker_shutdown`, `llm_breaker_open`, and `checkpoint_failed=N` are immediately visible (`DW-D09`).
5. **Duration column header & cell (`formatPipelineRunDuration(run, nowMs?)`)**:
   - Column header: `"Duration (ms)"` → **`"Duration"`**.
   - Duration formatting (`formatDurationMs(ms: number)`):
     - `< 1000` → `${Math.round(ms)}ms`
     - `< 60_000` → `${(ms / 1000).toFixed(1)}s`
     - `< 3_600_000` → `${Math.floor(ms / 60_000)}m ${Math.floor((ms % 60_000) / 1000)}s` (omitting `0s` when exact minute, e.g. `12m` vs `12m 30s`—or always `Xm Ys` when `seconds > 0` and `Xm` when `seconds === 0`)
     - `>= 3_600_000` → `${Math.floor(ms / 3_600_000)}h ${Math.floor((ms % 3_600_000) / 60_000)}m`
   - For `run.status === "running"`:
     - Parse `startedMs = Date.parse(run.started_at)`. If `Number.isNaN(startedMs)`, render `"—"`.
     - Compute `elapsedMs = Math.max(0, (nowMs ?? Date.now()) - startedMs)` (clamped `>= 0` against minor client/server clock skew).
     - Render `${formatDurationMs(elapsedMs)} so far` (with `title={`Started ${new Date(startedMs).toLocaleString()}`}`).
   - For non-running rows with `run.duration_ms !== null`:
     - Render `formatDurationMs(run.duration_ms)` with `title={`${run.duration_ms} ms`}`.
   - Otherwise (`duration_ms === null` and not running): render `"—"`.

---

## 8. Repository Layout & Planned Documentation Amendments

| File | Planned Change (on implementation, after design approval) |
| :--- | :--- |
| `backend/src/smartrss/config.py` | Add `ALLOWED_RUN_WINDOW_MINUTES`, `worker_run_window_minutes` (`WORKER_RUN_WINDOW_MINUTES`, default `60`), and validator |
| `backend/src/smartrss/jobs/metrics.py` | Update `create_pipeline_run` (DB `now()` default + optional initial counters/notes) and `finalize_pipeline_run` (`stages`, `finished_at`, `require_running`, INT32 clamp); add `checkpoint_pipeline_run()` and `sweep_orphaned_window_runs()` |
| `backend/src/smartrss/jobs/queue.py` | Add `ReapResult.orphaned_runs_swept`, `reap_stale_leases(..., run_window_minutes=None)`, invoke `sweep_orphaned_window_runs()` inside `LOCK_REAPER` tx |
| `backend/src/smartrss/worker/llm_slot.py` | Add `LLMCircuitBreaker.on_open` hook; extend `LLMCountersLike`; add `counters`, `stages_seen`, `notes` params to `run_llm_daemon_loop`; thread `counters` into all 6 prod executors; exclude `shadow_enrich_item` from `stages_seen` and `counters`; mark `llm_breaker_open` on open breakers |
| `backend/src/smartrss/worker/runner.py` | Add `floor_to_window`, `next_window_end`, `_WindowSnapshot`, `_PendingFinalize`, `_DaemonRunWindow`, `_run_window_loop`, `_counter_finalize_kwargs`; wire I/O + LLM counters/stages/notes; fix `all_io_dead` `stop.set()`; add bounded `finalize_on_shutdown`; fix `run_worker_once` fatal-path `finalize_pipeline_run` + `RunOnceSummary`; pass `run_window_minutes` to reaper |
| `backend/src/smartrss/api/routes/system.py` | Add secondary `PipelineRun.id.desc()` tie-breaker on `recent_runs` query |
| `frontend/src/components/health/pipelineRunFormat.ts` | New pure helpers: `formatPipelineRunTrigger`, `formatDurationMs`, `formatPipelineRunDuration` |
| `frontend/src/components/health/SystemHealthView.tsx` | Title `"Recent Pipeline Runs"`, `"Duration"` header, trigger/duration/empty-stages formatting, subtle `run.notes` rendering |
| `docker-compose.yml` | Pass `WORKER_RUN_WINDOW_MINUTES: ${WORKER_RUN_WINDOW_MINUTES:-60}` to `worker` |
| `.env.example`, `README.md` | Document `WORKER_RUN_WINDOW_MINUTES` and daemon run windows |
| `docs/design/1a-backend-ingestion-and-security.md` | Amend §4.3 (env table), §8.3 (daemon run-window task & orphan sweep in daemon + `run-once`), §10.1 (`GET /api/v1/system/health` description) |
| `docs/design/1c-client-ui-and-offline-shell.md` | Amend System Health "Recent Pipeline Runs" panel description |
| `docs/data-model.md` | Amend §4.9 (`pipeline_runs.trigger` meanings, `audio_fetched`/`audio_transcribed`/`total_audio_gpu_ms` column list sync, and boundary-spanning attribution rule) |
| `backend/tests/unit/test_daemon_run_windows.py` | Unit tests `DW-T01`, `DW-T02`, `DW-T03` |
| `backend/tests/integration/test_daemon_run_windows.py` | Real-PostgreSQL integration tests `DW-T04`–`DW-T11`, `DW-T14`–`DW-T16` |
| `frontend/src/test/unit/pipeline_runs_health.test.tsx` | Frontend unit tests `DW-T12` |
| `frontend/src/test/e2e/security_and_health.spec.ts` | Assert `"daemon window"` label and `"Recent Pipeline Runs"` heading (`DW-T13`) |

---

## 9. Review Checklist Self-Audit & Coverage Gates

| Checklist Item | How This Design Complies |
| :--- | :--- |
| **`C3` (Lease/state fencing)** | Every daemon checkpoint, rollover finalize, and shutdown finalize fences with `WHERE id = :run_id AND status = 'running'` and handles `rowcount == 0` gracefully without overwriting `worker_lost`. |
| **`C5` (One clock)** | Production `create_pipeline_run`, `finalize_pipeline_run`, and `sweep_orphaned_window_runs` all use PostgreSQL `now()`. |
| **`D5` (`text()` bind-cast syntax)** | Sweep SQL uses `CAST(:max_age_minutes AS int)` and `CAST(... AS int)`—zero `:param::type` patterns. |
| **`D8` (Schema-version guard)** | Startup init, `_run_window_loop`, and `finalize_on_shutdown` all check `SchemaVersionChecker` and skip `pipeline_runs` access when `is_behind` (`DW-T14`). |
| **`L1` (Loop survival)** | `_run_window_loop` catches/logs `Exception` per iteration (re-raising only `CancelledError`); telemetry DB errors never stop the worker (`DW-T08`, `DW-T14`). |
| **`L2` (Signal handling)** | `SIGTERM`/`SIGINT` and `all_io_dead` cleanly wake `stop`, drain workers, release leases, and run a bounded (`3s`) `finalize_on_shutdown` inside Docker's `40s` grace window (`DW-T06`). |
| **`L4` (Bounded memory)** | `pending_finalize` holds at most 1 snapshot, dropped after 3 consecutive failures (`DW-T08`); `stages_seen` and `notes` contain only bounded enum strings. |
| **`L6` (No busy-wait)** | `_run_window_loop` awaits `stop.wait()` with timeout `min(checkpoint_interval, seconds_until_window_end)`. |
| **`T1`–`T4` (Tests, gates, docs)** | **Critical coverage note:** While `jobs/metrics.py` and `worker/runner.py` sit under the `>= 80%` overall gate (telemetry), **`jobs/queue.py`** and **`worker/llm_slot.py`** are already in `CRITICAL_MODULES` (`>= 90%` branch+line coverage enforced by `scripts/check-critical-coverage.py`). Every new branch in `queue.py` and `llm_slot.py` MUST be covered and keep both modules `>= 90%`. `DW-T10` is a regression test proven to fail when the fatal-path fix is reverted. |

---

## 10. Test Plan (`DW-T01`–`DW-T16`)

All database tests run against real PostgreSQL 16 (`pgvector`).

| ID | Layer | What It Proves |
| :--- | :--- | :--- |
| **`DW-T01`** | Backend unit | `floor_to_window` and `next_window_end` across every allowed `W ∈ {5, 10, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440}`, across exact boundaries, UTC midnight, and a DST transition in a non-UTC timezone (`America/Denver`) — boundaries stay strictly UTC. |
| **`DW-T02`** | Backend unit | `Settings` rejects `WORKER_RUN_WINDOW_MINUTES` values outside `[5, 1440]` or not dividing `1440` (e.g., `0`, `1`, `4`, `7`, `45`, `90`, `1441`, `2880`) and accepts every allowed divisor. |
| **`DW-T03`** | Backend unit | `snapshot_and_reset()` reflects over `dataclasses.fields(_RunCounters)` to prove **every** counter field is copied to the immutable snapshot and reset to `0` **in place** on the same `_RunCounters` object (identity `is` preserved), and `stages_seen` / `notes` are cleared **in place** (identity `is` preserved). |
| **`DW-T04`** | Backend integration (PG) | Daemon with `W=5` and injected fake clock: startup partial window followed by a full aligned window (including an idle window per `DW-Q2`). Verifies aligned `started_at`/`finished_at`, counters from recorded-fixture `poll_feed` / `extract_content` / `enrich_item` jobs, `stages` = claimed types, and zero-count idle window written as `completed`. |
| **`DW-T05`** | Backend integration (PG) | Checkpoint updates counters, `stages`, and `notes` on the live `running` row while the window is open, keeping `finished_at IS NULL` and `duration_ms IS NULL`. |
| **`DW-T06`** | Backend integration (PG) | `SIGTERM` / `shutdown_event` finalizes the current window as `partial` with note `worker_shutdown` **after** in-flight I/O and LLM jobs finish during grace, including stages claimed after the last checkpoint. Also verifies `all_io_dead` triggers `stop` and finalizes cleanly. |
| **`DW-T07`** | Backend integration (PG) | Orphan sweep: a `scheduler_window` row `running` for `> W + 5` min becomes `failed` with `worker_lost` (preserving pre-existing checkpointed counters and `notes`), while a fresh `running` row (`< W + 5` min) and non-`scheduler_window` rows are untouched. Lowering `W` causes a live daemon whose row was swept to detect `rowcount == 0`, reset live state without double-counting, and open a new window. `run_worker_once`'s reaper step sweeps the same orphaned daemon rows (`DW-Q3`). |
| **`DW-T08`** | Backend integration (PG) | Injected DB failure during rollover finalize: retried on the next tick (and if recovery succeeds on attempt 2, records `checkpoint_failed=1`), and on 3 consecutive failures drops `pending_finalize` with a warning, carries `checkpoint_failed=3` into the next persisted window's `notes`, and never interrupts job processing. |
| **`DW-T09`** | Backend integration (PG) | `chat_breaker` or `embed_breaker` opening during a window (via `enrich_item` outage AND via `cluster_item` embed/borderline-chat outage) sets `status='partial'` with `llm_breaker_open` in `notes`. |
| **`DW-T10`** | Backend integration (PG, regression) | `run_worker_once` fatal-error path records `items_researched`, `audio_fetched`, `audio_transcribed`, `total_audio_gpu_ms`, and `notes` on both the finalized `pipeline_runs` row and the returned `RunOnceSummary`. **Must fail with the §5.5 fix reverted.** |
| **`DW-T11`** | Backend integration (PG) | `GET /api/v1/system/health` returns mixed `scheduler_window` and `cron_cli` rows in `started_at DESC, id DESC` order, including a live `running` row with `finished_at = null` and `duration_ms = null`. |
| **`DW-T12`** | Frontend unit | `SystemHealthView` & `pipelineRunFormat`: title `"Recent Pipeline Runs"`, `"Duration"` header, trigger labels (`daemon window`, `cron`, `manual`, raw fallback + `title`), human-readable durations + `<elapsed> so far` (incl. negative clock-skew clamped to `0ms so far` and invalid timestamp → `—`), `"—"` for empty `stages`, and subtle `notes` display. |
| **`DW-T13`** | E2E (Playwright) | Existing `1c-T13` System Health flow passes; asserts `"Recent Pipeline Runs"` heading and that the seeded `scheduler_window` row in `e2e_backend.py` renders as `"daemon window"`. |
| **`DW-T14`** | Backend integration (PG) | Startup & runtime `schema_behind` (`D8`): daemon skips `pipeline_runs` writes while behind, then opens a window automatically once schema reaches head. Startup DB blip on initial `create_pipeline_run` does not crash the daemon; next tick creates the row with accumulated live counts (`L1`). |
| **`DW-T15`** | Backend integration (PG) | Orphan sweep on a `running` row older than 30 days (> INT32 ms max) clamps `duration_ms = 2_147_483_647` instead of failing `LOCK_REAPER` (`DW-D04`). Rollover and shutdown finalization fenced with `require_running=True` do NOT overwrite a row already closed as `failed`/`worker_lost` (`DW-D03`). |
| **`DW-T16`** | Backend integration (PG) | Post-rollover continuity & isolation: after a rollover into Window 2, LLM jobs (`cluster_item`, `enrich_item`) still record `stages` and `counters` in Window 2 (verifying in-place reset, `DW-D05`); `shadow_enrich_item` jobs (`1l`) are excluded from both `stages` and `counters` (`DW-D07`); an open `chat_breaker` carried across a window rollover marks Window 2 `partial` / `llm_breaker_open` even without a new failure (`DW-D06`). |

---

## 11. Points to Confirm During Design Review

All four owner questions (`DW-Q1`–`DW-Q4`) are decided. Two small refinements introduced while expanding the draft note into this component design are highlighted for reviewer/owner confirmation:
1. **Readable `Duration` column + `notes` sub-line (`DW-D09`)**: Changing the table header from `Duration (ms)` to `Duration` with formatted units (`4.2s`, `1h 0m`, `12m 30s so far`, exact `ms` on hover) and showing non-empty `run.notes` subtly in the Status cell so `worker_lost`, `worker_shutdown`, and `llm_breaker_open` are visible in the UI.
2. **Carried-over open breaker (`DW-D06`)**: Marking a new window `partial` / `llm_breaker_open` whenever `chat_breaker` or `embed_breaker` stays open across a rollover (e.g., during 600 s backoff in a 5-minute window), while leaving `transcriber_breaker` out of `llm_breaker_open` since audio transcription is an independent on-demand service.
