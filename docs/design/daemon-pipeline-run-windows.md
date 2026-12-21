# Component Design: Daemon Pipeline Run Windows

> **Status:** **In Design Review** *(2026-12-20; expanded from the 2026-12-19 design note; owner decisions `DW-Q1`–`DW-Q4` & `Q-A`–`Q-C` recorded 2026-12-20; design review findings [`DW-01`–`DW-11`](../reviews/2026-12-20-daemon-run-windows-design-review.md) addressed 2026-12-20 — awaiting reviewer verification and project owner approval before any application code is written)*
> **Requirements Covered:** `NFR-OPS-01` — batch/scheduled run history (`pipeline_runs`) in the System Health & Pipeline Performance Metrics view ([docs/requirements.md](../requirements.md) §5)
> **Amends (upon approval, in the implementation commit):** [`1a-backend-ingestion-and-security.md`](1a-backend-ingestion-and-security.md) §4.3, §8.3, §10.1; [`1c-client-ui-and-offline-shell.md`](1c-client-ui-and-offline-shell.md) System Health panel; [data-model.md](../data-model.md) §4.9 (`pipeline_runs.trigger` and attribution semantics)
> **Related ADRs:** [ADR 0003](../decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md) (job queue & worker execution modes). No new ADR is needed: this design populates the `scheduler_window` trigger value already reserved by migration `0001`.
> **Review Record:** [`docs/reviews/2026-12-20-daemon-run-windows-design-review.md`](../reviews/2026-12-20-daemon-run-windows-design-review.md) (`DW-01`–`DW-11`, `Q-A`–`Q-C`)

---

## 1. Problem, Scope & Boundaries

### 1.1 Problem
Only `smartrss worker run-once` writes `pipeline_runs` rows (`trigger='cron_cli'`, `backend/src/smartrss/worker/runner.py`). The continuous daemon (`smartrss worker run`), which is the **default** execution mode (`WORKER_MODE=daemon`), never writes `pipeline_runs` rows. The `scheduler_window` trigger value has been allowed by `ck_pipeline_runs_trigger` since migration `0001`, but no production code writes it (only the E2E seed fixture `frontend/src/test/e2e/e2e_backend.py` inserts one).

**Observed on `loveland` (2026-12-19):** The System Health "Recent Pipeline / Cron Runs" panel displayed 10 `cron_cli` rows from 2026-11-27—the last day the host ran in cron mode—even though the daemon had processed 14,196+ `poll_feed` jobs since then. The panel made a healthy pipeline appear stalled and left `NFR-OPS-01` unfulfilled in the default deployment mode.

### 1.2 In Scope
1. **Aligned UTC daemon run windows (`trigger='scheduler_window'`)**: In daemon mode (`smartrss worker run`), write one `pipeline_runs` row per aligned UTC wall-clock window (default **60 minutes**, configurable via Level-1 env var `WORKER_RUN_WINDOW_MINUTES`), recording the same counters as `cron_cli`. Every elapsed window produces a row—even after transient DB outages—so a gap strictly means the daemon was down (`DW-Q2`, `DW-01`, `Q-C`).
2. **Live visibility via periodic checkpoints**: Open a `running` row immediately on daemon startup (once the schema is ready) and checkpoint counters, claimed stages, and notes every 60 seconds while the window is open, so the System Health panel shows live daemon liveness and in-window progress.
3. **Crash-safe orphan sweep (startup + periodic reaper in daemon & `run-once`)**:
   - On daemon startup (under SmartRSS's single-daemon assumption, `Q-B`, `DW-11`), immediately close any prior `running` `scheduler_window` row as `status='failed'` with note `worker_lost` before opening the daemon's own initial row—avoiding a 65-minute wait with two `running` rows after a `SIGKILL`/OOM/power-loss restart.
   - Extend the `LOCK_REAPER`-protected reaper pass (`reap_stale_leases`, isolated inside a `SAVEPOINT` so telemetry errors can never roll back lease recovery, `DW-05`) to close orphaned `scheduler_window` rows older than `W + 5` minutes as `status='failed'` / `worker_lost` in both daemon mode and `worker run-once` (`DW-Q3`), covering crashes where the daemon does not restart or the host switches to cron mode.
4. **Fenced finalization, crash distinction & bounded graceful shutdown**: Fence all daemon window updates and finalizations on `status = 'running'`, preserve rollover snapshots across `CancelledError` (`DW-04`), finalize normal `SIGTERM`/`SIGINT` stops as `partial` / `worker_shutdown` and abnormal `all_io_dead` crashes as `failed` / `io_workers_dead` (`DW-03`, `Q-A`), and fit all shutdown steps—including a pre-drain checkpoint and bounded `in_flight` release—within Docker's `stop_grace_period: 40s` (`DW-07`).
5. **`run-once` fatal-path counter parity fix**: Fix `run_worker_once`'s fatal-error handler (`runner.py`) which currently omits `items_researched`, `audio_fetched`, `audio_transcribed`, and `total_audio_gpu_ms` (and `notes` on `RunOnceSummary`), sharing one counter-serialization helper across all finalization paths.
6. **System Health UI updates**: Rename the panel to **"Recent Pipeline Runs"**, render human-friendly trigger labels (`daemon window`, `cron`, `manual`), show readable rounded durations including live-updating `<elapsed> so far` (with periodic tick + visibility-gated health refresh while a row is `running`, `DW-06`, `DW-08`), show `—` for empty `stages`, and surface `run.notes` subtly in the Status cell.

### 1.3 Explicitly Out of Scope
- **No database schema migration**: All required columns and `CHECK` constraints already exist on `pipeline_runs` (`0001`, `0003`, `0010`).
- **No `run_id` tagging on daemon `jobs` or `stage_metrics`**: They remain `NULL` in daemon mode, as today. In daemon mode, the scheduler leader that dispatches a job is not necessarily the process or window that executes it, so a per-process window ID is not a sound dispatch attribution.
- **No exact crash-proof counting**: Counts accumulated since the last 60 s checkpoint (at most one checkpoint interval) are lost on `SIGKILL`/OOM/power loss.
- **No new `pipeline_runs` columns or panel columns** (e.g., showing `items_researched` / audio counters as new table columns is separate UI work).
- **No change to `cron_cli` behavior or mode exclusivity (`1a` §8.3)**: Running daemon and cron simultaneously—or running multiple daemon replicas (`DW-11`)—remains unsupported.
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
| **`DW-Q3`** | Should `run-once` also sweep orphaned daemon windows? | **Yes.** `reap_stale_leases` runs the age-based orphan sweep in both daemon `_reaper_loop` and `run_worker_once` step 1. |
| **`DW-Q4`** | Ship UI-only relabel (Option C) as a stopgap? | **No.** Wait for this full capability. |
| **`Q-A`** (`DW-03`) | How should a supervisor crash (`all_io_dead`) be finalized? | **`status='failed'`** with note **`io_workers_dead`** (distinguishes a crash from a clean `partial`/`worker_shutdown` deploy restart). |
| **`Q-B`** (`DW-11`) | Sweep orphaned `running` daemon rows immediately at startup, or wait `W + 5` min? | **Startup sweep** on daemon start (under SmartRSS's single-daemon assumption) to close prior `running` `scheduler_window` rows immediately as `failed`/`worker_lost`, alongside the periodic `W + 5` min reaper sweep as safety net. |
| **`Q-C`** (`DW-01`) | Should a gap strictly mean "daemon down" (insert+finalize unpersisted windows on rollover) or also "DB unreachable"? | **Fix `DW-01`**: insert and finalize unpersisted windows on rollover (with `checkpoint_failed=N`) so a gap strictly means daemon downtime. |

### 2.3 Detailed Design Decisions (`DW-D01`–`DW-D10`)

| ID | Decision Area | Chosen Approach | Rationale |
| :--- | :--- | :--- | :--- |
| **`DW-D01`** | **Boundary-aware sleep vs. fixed 60 s sleep** | `_run_window_loop` sleeps `min(checkpoint_interval, max(0.0, (window_end - now_utc).total_seconds()))` on `stop.wait()`, and computes the next boundary as `floor_to_window(now_utc, W) + timedelta(minutes=W)`. | Prevents up to 60 s rollover drift so aligned rows actually start at `14:00:00`, `15:00:00`, …, and handles host suspend / multi-window clock jumps cleanly without spinning or creating negative-duration windows. |
| **`DW-D02`** | **Clock stamping rule: DB `now()` on happy path, explicit window boundaries on recovery (`DW-02`)** | On the happy path (initial open and normal rollover with `now_fn is None`), `create_pipeline_run` (omitting `started_at` so `server_default=now()` fires) and `finalize_pipeline_run_fenced(..., finished_at=None)` use PostgreSQL's transaction `now()`, so `R1.finished_at == R2.started_at` identically. On **every** recovery or late-write path (Step A retry, late Step C insert after startup blip/drop, inserting an unpersisted window in Step B or shutdown), pass explicit `started_at=window.window_started_at` (or `snap.started_at`) and `finished_at=snap.finished_at` so stored intervals match the exact windows whose counters they hold. | Mixing worker UTC timestamps (for boundary scheduling and recovery intervals) with PostgreSQL `now()` (for happy-path stamping and the orphan sweep) is safe in SmartRSS's single-host Docker Compose topology (`ADR 0001`) because the `worker` and `db` containers share one host kernel clock, and the 5-minute orphan grace absorbs any sub-second skew. Both the real-clock (`now_fn=None`) happy path and retry recovery are explicitly tested (`DW-T17`). |
| **`DW-D03`** | **Separate fenced helper (`DW-10`) + `stages` update (`C3`)** | Keep `finalize_pipeline_run(...) -> PipelineRun` non-Optional for `cron_cli` (zero ripple into `run_worker_once`), and add `finalize_pipeline_run_fenced(...) -> PipelineRun \| None` (`WHERE id = :run_id AND status = 'running'`) plus `insert_finalized_pipeline_run(...) -> PipelineRun` (for unpersisted windows, `DW-01`) sharing one internal counter/duration helper. Always write `stages = sorted(stages_seen)` and `notes`. | Guarantees stages claimed after the last checkpoint are persisted; prevents a delayed rollover/shutdown from overwriting `failed`/`worker_lost`; keeps `cron_cli`'s return contract strictly non-Optional. |
| **`DW-D04`** | **INT32 clamp on `duration_ms` in SQL & Python (`D5`)** | Clamp computed `duration_ms` to `[0, 2_147_483_647]` (PG `INT4` max ≈ 24.85 days) in `sweep_orphaned_window_runs` SQL, `finalize_pipeline_run`, `finalize_pipeline_run_fenced`, and `insert_finalized_pipeline_run`, using `CAST(:param AS int)` syntax (`D5`). | Prevents `NumericValueOutOfRange` from aborting a reaper or finalization transaction if a host restarts after > 24.85 days powered off. |
| **`DW-D05`** | **In-place reset & `CancelledError`-safe snapshot handoff (`DW-04`)** | `_DaemonRunWindow.snapshot_and_reset(now)` copies values into an immutable `_WindowSnapshot`, zeroes `counters` in place (via `dataclasses.fields(_RunCounters)`), clears `stages_seen` and `notes` in place, advances `window_started_at`/`window_end`, sets `run_id = None`, **and immediately stores `self.pending_finalize = _PendingFinalize(snapshot=snap, failures=0)`** in the same zero-`await` synchronous block—clearing `pending_finalize` only after `await session.commit()` succeeds. | Callers (`execute_claimed_job`, `run_llm_daemon_loop`) hold references to `counters`/`stages_seen`/`notes` across `await`s; in-place reset preserves references across rollovers, and storing `pending_finalize` before the first `await` ensures a `CancelledError` mid-rollover never loses the snapshot (`DW-04`, `DW-T18`). |
| **`DW-D06`** | **Circuit breaker hook + carried-over outage tracking** | Add optional `on_open: Callable[[], None] \| None = None` to `LLMCircuitBreaker`, invoked inside `record_outage()`. Wire `chat_breaker` and `embed_breaker` in `run_worker_daemon` to record `llm_breaker_open`, and also check `if notes is not None and (chat_breaker.is_open or slot_embed_breaker.is_open): notes.add("llm_breaker_open")` at the start of each active `run_llm_daemon_loop` iteration and right after each dispatched job. Exclude `transcriber_breaker` (on-demand audio service, not continuous LLM). | Catches every breaker open path—including `cluster_item.py` embed & borderline-chat outages, failed half-open probes, and callers passing pre-constructed breakers—and ensures a prolonged 600 s backoff outage is not misreported as `completed` in a subsequent shorter window. |
| **`DW-D07`** | **Explicit `shadow_enrich_item` exclusion** | In `run_llm_daemon_loop`, when `job.job_type == SHADOW_ENRICH_JOB_TYPE`, neither increment `counters` nor add to `stages_seen`. | Matches §1.3 and `1l` isolation: shadow A/B evaluation never pollutes production pipeline run telemetry. |
| **`DW-D08`** | **Supervisor-owned bounded shutdown, crash status & pre-drain checkpoint (`DW-03`, `DW-07`)** | On `all_io_dead`, call `stop.set()` immediately and finalize with `status='failed'` / `io_workers_dead` (`Q-A`). On any stop: wait `<= 2 s` for `reaper_task` + `run_window_task`, run a `<= 1 s` pre-drain checkpoint, drain `worker_group` (`<= 30 s`) + bounded `<= 2 s` cancel gather + bounded `<= 2 s` `in_flight` release, then run `<= 2 s` `finalize_on_shutdown()` before adapter/engine disposal (`<= 40 s` total). | Ensures every step is accounted for inside Docker's `stop_grace_period: 40s`, prevents a slow DB or > 30 s LLM job from turning a routine deploy into `worker_lost`, and clearly distinguishes supervisor crashes from clean restarts. |
| **`DW-D09`** | **Readable `Duration` column, live ticking + refresh, & `notes` visibility (`DW-06`, `DW-08`)** | Rename `Duration (ms)` → `Duration`, round to nearest second before choosing units (`995 ms`–`59.9 s` → `X.Xs`, exact minutes omit `0s`, `>= 3600 s` → `Xh Ym`, exact `ms` in hover `title`), tick `nowMs` every 15 s and auto-refresh `/api/v1/system/health` every 60 s (visibility-gated) while any row is `running`, and display `run.notes` subtly in the Status cell. | Makes 60-minute windows readable without adjacent `59m 59s`/`1h 0m` jitter, keeps the `running` row's elapsed time and counters live while viewing System Health, and surfaces `worker_lost`, `io_workers_dead`, `worker_shutdown`, `llm_breaker_open`, and `checkpoint_failed=N`. |
| **`DW-D10`** | **Savepoint-isolated reaper sweep + single-daemon startup sweep (`DW-05`, `DW-11`, `Q-B`)** | Isolate `sweep_orphaned_window_runs` inside `async with session.begin_nested():` in `reap_stale_leases` (catching/logging `Exception` so lease reaping never rolls back), and run an immediate `sweep_all_running=True` sweep once on daemon startup before opening the daemon's first `running` row. | Preserves critical lease recovery under any telemetry fault (`DW-05`) and eliminates the up-to-65-minute duplicate `running` row after a `SIGKILL`/OOM restart (`Q-B`). |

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
Pure helper functions in `backend/src/smartrss/worker/runner.py`:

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
RUN_WINDOW_TASK_STOP_TIMEOUT_SECONDS = 1.5
RUN_WINDOW_TASK_CANCEL_TIMEOUT_SECONDS = 0.5
RUN_WINDOW_PREDRAIN_CHECKPOINT_TIMEOUT_SECONDS = 1.0
RUN_WINDOW_CANCEL_GATHER_TIMEOUT_SECONDS = 2.0
RUN_WINDOW_INFLIGHT_RELEASE_TIMEOUT_SECONDS = 2.0
RUN_WINDOW_SHUTDOWN_FINALIZE_TIMEOUT_SECONDS = 2.0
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
    failures: int = 0               # 0..RUN_WINDOW_MAX_FINALIZE_ATTEMPTS (failed finalize attempts)

@dataclass(slots=True)
class _DaemonRunWindow:
    window_minutes: int
    window_started_at: datetime
    window_end: datetime
    run_id: uuid.UUID | None = None
    startup_sweep_done: bool = False
    counters: _RunCounters = field(default_factory=_RunCounters)
    stages_seen: set[str] = field(default_factory=set)
    notes: set[str] = field(default_factory=set)
    checkpoint_failures: int = 0
    pending_finalize: _PendingFinalize | None = None
```

### 4.2 Atomic `snapshot_and_reset` (Zero-`await`, In-Place Reset, `CancelledError`-Safe)
`snapshot_and_reset(now: datetime, *, queue_pending: bool = True) -> _WindowSnapshot` executes synchronously with **no `await`**:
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
5. When `queue_pending=True` (rollover; `False` only when discarding live state after a swept row in Step C):
   - Immediately sets `self.pending_finalize = _PendingFinalize(snapshot=snap, failures=0)` **before returning** (`DW-04`).
   - `self.pending_finalize` is cleared **only after `await session.commit()` succeeds** (or after 3 consecutive DB `Exception` failures). Thus if `run_window_task` is cancelled mid-transaction during shutdown, `CancelledError` skips `except Exception` while `self.pending_finalize` remains intact (with `failures=0`) for `finalize_on_shutdown()` to flush!
6. Returns the `_WindowSnapshot`.

Because all asyncio tasks run cooperatively on one event-loop thread and there is no `await` between step 1 and step 5, no counter increment, stage claim, breaker note, or rollover snapshot can be lost or double-counted across a boundary.

### 4.3 Lifecycle State Diagram

```mermaid
stateDiagram-v2
    [*] --> SchemaBehind: "Daemon start (schema behind)"
    [*] --> StartupOpen: "Daemon start (schema ready)"
    SchemaBehind --> StartupOpen: "Schema reaches head"
    SchemaBehind --> Stopped: "SIGTERM / stop (no DB writes)"

    StartupOpen --> Running: "Startup sweep (worker_lost) + INSERT running row"
    StartupOpen --> Unpersisted: "Startup DB error (logged)"

    Unpersisted --> Running: "Step C creates row (explicit window_started_at)"
    Unpersisted --> RolloverPending: "now >= window_end (snapshot + pending_finalize set)"
    Unpersisted --> FinalizingShutdown: "stop set after workers drain"

    Running --> Running: "Checkpoint tick (now < window_end, rowcount=1)"
    Running --> ReopenAfterSweep: "Checkpoint tick (rowcount=0: swept)"
    ReopenAfterSweep --> Running: "Reset live state + INSERT new row"
    Running --> RolloverPending: "now >= window_end (snapshot + pending_finalize set)"
    Running --> FinalizingShutdown: "stop set after workers drain"

    RolloverPending --> Running: "1-tx finalize/insert-finalized + INSERT next row -> clear pending"
    RolloverPending --> RetryPending: "DB error (attempts < 3; pending kept)"
    RolloverPending --> FinalizingShutdown: "CancelledError on stop (pending kept for shutdown flush)"
    RetryPending --> Running: "Step A 1-tx finalize/insert-finalized + INSERT ok -> clear pending"
    RetryPending --> DroppedPending: "3rd failure -> drop + add checkpoint_failed"
    DroppedPending --> Unpersisted: "Step C opens current window (or Step B inserts finalized row)"
    RetryPending --> FinalizingShutdown: "stop set (flush pending best-effort)"

    FinalizingShutdown --> Stopped: "Fenced finalize or insert-finalized (partial/failed)"
    Stopped --> [*]
```

### 4.4 Shared Snapshot Persistence Helper & Step-by-Step `_run_window_loop`

Define one internal transactional helper `_persist_snapshot_finalized(session, snap, *, extra_checkpoint_failures: int = 0, use_db_now: bool = False, forced_status: str | None = None, extra_notes: Sequence[str] = ()) -> None`:
- Computes `total_cp_fail = snap.checkpoint_failures + extra_checkpoint_failures`, `final_notes = format_window_notes(snap.notes | set(extra_notes), total_cp_fail)`, and `final_status = forced_status or compute_window_status(snap.counters, snap.notes)`.
- If `snap.run_id is not None`:
  - Calls `updated = await finalize_pipeline_run_fenced(session, run_id=snap.run_id, status=final_status, stages=list(snap.stages), finished_at=(None if use_db_now else snap.finished_at), notes=final_notes, **_counter_finalize_kwargs(snap.counters))`.
  - If `updated is None` (`rowcount == 0`, row was already swept as `worker_lost`), logs `run_window_already_closed` (not an error).
- Else (`snap.run_id is None` — unpersisted window, **`DW-01`**):
  - Calls `await insert_finalized_pipeline_run(session, trigger="scheduler_window", status=final_status, stages=list(snap.stages), started_at=snap.started_at, finished_at=snap.finished_at, notes=final_notes, **_counter_finalize_kwargs(snap.counters))` so **no elapsed window is ever silently dropped** (`DW-01`, `Q-C`).

Now trace `_run_window_loop`:

1. **Initialization (before spawning worker tasks)**:
   - Construct `window = _DaemonRunWindow(window_minutes=cfg.worker_run_window_minutes, window_started_at=start_ts, window_end=next_window_end(start_ts, cfg.worker_run_window_minutes))`.
   - If `not startup_schema.is_behind`, make one best-effort attempt (wrapped in `try/except Exception`) in one transaction:
     - Acquire `LOCK_REAPER` (`advisory_xact_lock` or `try_advisory_xact_lock`) and run the startup orphan sweep `sweep_orphaned_window_runs(session, sweep_all_running=True)` inside `begin_nested()` (`Q-B`, `DW-05`).
     - Insert the daemon's initial `running` row (`trigger='scheduler_window'`, `stages=[]`, `started_at=start_ts if custom_clock else None` so PostgreSQL `server_default=now()` assigns `started_at`, `DW-02`, `DW-09`), commit, and set `window.run_id = run.id`, `window.startup_sweep_done = True`.
     - If that fails, log `run_window_init_failed` and leave `window.run_id = None`, `window.startup_sweep_done = False` so `_run_window_loop` completes both on the first healthy tick (`L1`).
2. **Loop guard (`D8`, `L1`)**:
   - The **entire** iteration body (including `checker.check(resolved_engine)`) is wrapped in `try / except asyncio.CancelledError: raise / except Exception: logger.exception(...)` followed by a bounded `stop.wait()` sleep, so a DB or telemetry blip can never kill `_run_window_loop`.
   - If `schema_res.is_behind`, wait on `stop.wait()` for `min(checkpoint_interval, max(idle_poll_seconds, 0.2))` and `continue` (zero writes to `pipeline_runs` while behind).
3. **Sleep calculation (`DW-D01`)**:
   - Compute `now = now_fn()`.
   - When `now < window.window_end` and `window.pending_finalize is None` and `window.run_id is not None`:
     - `wait_s = min(checkpoint_interval_seconds, max(0.0, (window.window_end - now).total_seconds()))`
     - `await asyncio.wait_for(stop.wait(), timeout=wait_s)` (suppressing `TimeoutError`).
     - If `stop.is_set()`, `break` immediately (supervisor owns shutdown finalization).
     - Recompute `now = now_fn()`.
   - *(When `window.pending_finalize is not None` or `window.run_id is None`, sleep `min(checkpoint_interval_seconds, max(0.0, (window.window_end - now).total_seconds()))` after each failed attempt so retries happen once per checkpoint tick, never busy-spinning, `L6`.)*
4. **Step A — Retry pending rollover (if `window.pending_finalize is not None`)**:
   - Execute one transaction (`async with session_factory() as session:`):
     - If `not window.startup_sweep_done`: run `sweep_orphaned_window_runs(session, sweep_all_running=True)` inside `begin_nested()` (only before this daemon has ever opened a row).
     - Call `_persist_snapshot_finalized(session, pending.snapshot, extra_checkpoint_failures=pending.failures, use_db_now=False)` — explicitly stamping `finished_at=pending.snapshot.finished_at` (and `started_at=pending.snapshot.started_at` if unpersisted) so recovered rows record their true window boundary, not the late retry time (`DW-02` option (a)).
     - If `now < window.window_end` (still inside the post-rollover window): call `create_pipeline_run(session, trigger="scheduler_window", stages=sorted(window.stages_seen), started_at=window.window_started_at, notes=window.format_notes(), **_counter_finalize_kwargs(window.counters))` (explicit `window_started_at` so the late-created row's interval matches the counters it already holds since the boundary, `DW-02`). Commit, then set `window.run_id = new_run.id`, `window.startup_sweep_done = True`, `window.pending_finalize = None`.
     - If `now >= window.window_end`: commit just the pending finalize, set `window.startup_sweep_done = True`, `window.pending_finalize = None`, and fall directly into Step B below (which will snapshot the elapsed unpersisted window with `run_id=None` and persist it via `insert_finalized_pipeline_run`, `DW-01`).
   - On `Exception` (not `CancelledError`, which preserves `window.pending_finalize` for shutdown, `DW-04`):
     - Increment `pending.failures += 1` and log `run_window_finalize_failed` with `failures=pending.failures`.
     - If `pending.failures >= RUN_WINDOW_MAX_FINALIZE_ATTEMPTS` (`3`):
       - Log warning `run_window_finalize_dropped` (with `run_id` and snapshot counters), set `window.pending_finalize = None`, and increment `window.checkpoint_failures += pending.failures` so `checkpoint_failed=N` surfaces on the current window (`DW-T08`).
     - Else:
       - Sleep until next tick, and `continue`.
5. **Step B — Rollover (if `now >= window.window_end`)**:
   - If `window.pending_finalize is not None` (defensive `L4` bound; only possible if `checkpoint_interval >= W` or on a large clock jump): drop the older `pending_finalize` with warning `run_window_finalize_dropped` and add `max(1, pending.failures)` to `window.checkpoint_failures`.
   - Call `snap = window.snapshot_and_reset(now, queue_pending=True)` (synchronously sets `window.pending_finalize = _PendingFinalize(snapshot=snap, failures=0)` BEFORE any `await`, `DW-04`).
   - If either `chat_breaker.is_open` or `embed_breaker.is_open` is currently `True`, immediately add `"llm_breaker_open"` to the **new** window's `window.notes` (`DW-D06`).
   - Execute **one transaction**:
     - If `not window.startup_sweep_done`: run `sweep_orphaned_window_runs(session, sweep_all_running=True)` inside `begin_nested()`.
     - Happy path (`snap.run_id is not None` and `not custom_clock`): call `_persist_snapshot_finalized(session, snap, use_db_now=True)` and `create_pipeline_run(session, trigger="scheduler_window", stages=sorted(window.stages_seen), started_at=None, notes=window.format_notes(), **_counter_finalize_kwargs(window.counters))` so PostgreSQL transaction `now()` makes `R1.finished_at == R2.started_at` identically (`DW-02`).
     - Unpersisted-window or custom-clock path (`snap.run_id is None` or `custom_clock`): call `_persist_snapshot_finalized(session, snap, use_db_now=False)` (inserting+finalizing the unpersisted window with `started_at=snap.started_at, finished_at=snap.finished_at`, `DW-01`) and `create_pipeline_run(..., started_at=window.window_started_at if custom_clock else None, ...)`.
     - Commit, then set `window.run_id = new_run.id`, `window.startup_sweep_done = True`, and `window.pending_finalize = None` (cleared **only** after commit succeeds, `DW-04`).
   - On `Exception`:
     - Increment `window.pending_finalize.failures += 1` (now `1`) and log `run_window_finalize_failed` (`failures=1`); `window.run_id` stays `None` while live counters accumulate into the new window; sleep until next tick.
6. **Step C — Checkpoint (if `now < window.window_end`)**:
   - If `window.run_id is None` (late insert after startup DB blip, prior `schema_behind`, or dropped rollover):
     - In one transaction: run `sweep_orphaned_window_runs(session, sweep_all_running=True)` inside `begin_nested()` if `not window.startup_sweep_done`, then `create_pipeline_run(..., started_at=window.window_started_at, ...)` (explicit `window_started_at` so the late-created row's interval matches its accumulated counts, `DW-02`), commit, and set `window.run_id = new_run.id`, `window.startup_sweep_done = True`.
     - On `Exception`: increment `window.checkpoint_failures += 1`, log `run_window_checkpoint_failed`.
   - Else:
     - Call `updated = await checkpoint_pipeline_run(session, run_id=window.run_id, stages=sorted(window.stages_seen), notes=window.format_notes(), **_counter_finalize_kwargs(window.counters))`.
     - If `not updated` (`rowcount == 0`, meaning the row was swept early—e.g. `WORKER_RUN_WINDOW_MINUTES` was lowered externally or the process stalled beyond `W + 5` min):
       - Log warning `run_window_row_lost_reopening` (`lost_run_id=window.run_id`).
       - Reset live counters/stages/notes/checkpoint_failures in place via `window.snapshot_and_reset(now, queue_pending=False)` (discarding the snapshot so already-checkpointed counts on the swept row are not double-counted; re-applying `llm_breaker_open` if a breaker is currently open).
       - Insert a fresh `running` row for `[now, next_window_end(now, W))` (`started_at=window.window_started_at if custom_clock else None`) and set `window.run_id = new_run.id`.
     - On `Exception`: increment `window.checkpoint_failures += 1`, log `run_window_checkpoint_failed`.

### 4.5 Graceful Shutdown Sequencing & Complete 40 s Timing Budget (`DW-03`, `DW-07`, `DW-D08`, `L2`)

In `run_worker_daemon`:
1. **Crash wake-up (`DW-03`, `Q-A`)**: If all I/O worker tasks exit unexpectedly (`all_io_dead`), immediately call `stop.set()` before breaking out of the supervisor wait loop so `reaper_task`, `llm_task`, and `run_window_task` wake up immediately instead of blocking until timeout. Record `shutdown_reason = "io_workers_dead" if all_io_dead else "worker_shutdown"`.
2. **Stop auxiliary loops (`<= 2.0 s`)**: Cancel `sched_task`, then `asyncio.wait({reaper_task, run_window_task}, timeout=min(shutdown_grace_seconds, 1.5))`, cancel any still pending, and `await asyncio.wait_for(asyncio.gather(sched_task, reaper_task, run_window_task, return_exceptions=True), timeout=0.5)` (suppressing `TimeoutError`). *(If `run_window_task` is cancelled mid-rollover, `window.pending_finalize` is already saved per `DW-04`!)*
3. **Pre-drain safety checkpoint (`<= 1.0 s`, `DW-07`)**: If `window.run_id is not None` and `not (await checker.check(resolved_engine)).is_behind` (cache hit = 0 DB round-trips), run one best-effort `checkpoint_pipeline_run` wrapped in `asyncio.wait_for(..., timeout=1.0)` so even if a slow DB or > 30 s LLM job later causes Docker to send `SIGKILL` at 40 s, virtually zero counts are lost.
4. **Drain worker group (`<= 30.0 s` + bounded `<= 2.0 s` cancel gather)**:
   - `await asyncio.wait([*io_tasks, llm_task], timeout=shutdown_grace_seconds)` (`30.0 s` default).
   - If `pending`: cancel each pending task and `await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=2.0)` (bounding the `release_job_on_shutdown` DB calls inside cancelled tasks' `except CancelledError` handlers, `DW-07`).
5. **In `finally:` — Bounded `in_flight` fallback release (`<= 2.0 s`, `DW-07`)**:
   - Wrap the entire `for slot_worker_id, (job_id, attempt) in list(in_flight.items()):` release loop in a single overall `asyncio.wait_for(..., timeout=2.0)` (immediately 0 ms when `in_flight` is empty after step 4).
6. **In `finally:` — Bounded `finalize_on_shutdown` (`<= 2.0 s`)**:
   - Wrapped in `asyncio.wait_for(..., timeout=2.0)` and `try/except Exception`:
     - Check `(await checker.check(resolved_engine)).is_behind` (cached within TTL; skip DB writes if behind).
     - If `window.pending_finalize is not None`: flush it via `_persist_snapshot_finalized(session, window.pending_finalize.snapshot, extra_checkpoint_failures=window.pending_finalize.failures, use_db_now=False)` and clear `window.pending_finalize = None` on commit (`DW-04`).
     - Finalize the current window with:
       - If `all_io_dead` (`Q-A`): `forced_status="failed"`, `extra_notes=("io_workers_dead",)`.
       - Else (normal `SIGTERM`/`SIGINT`): `forced_status="partial"`, `extra_notes=("worker_shutdown",)`.
       - If `window.run_id is not None`: fenced update (`finalize_pipeline_run_fenced`, `finished_at=now_fn() if custom_clock else None`).
       - Else (`window.run_id is None`): `insert_finalized_pipeline_run` using `started_at=window.window_started_at`, `finished_at=now_fn()` (`DW-01`).
7. **Adapter & engine close (`<= 1.0 s`)**: `active_adapter.aclose()` and `cli.py` `engine.dispose()`.

**Complete worst-case budget vs. `docker-compose.yml` (`stop_grace_period: 40s`):**

| Step | Worst-case bound | Notes |
| :--- | :---: | :--- |
| 2. `reaper_task` + `run_window_task` wait (`1.5 s`) + cancel gather (`0.5 s`) | `2.0 s` | Shared wait; bounded cancel gather |
| 3. Pre-drain checkpoint | `1.0 s` | Preserves live counts even under extreme DB stall + `SIGKILL` |
| 4. `worker_group` grace wait + bounded cancel gather | `30.0 s + 2.0 s` | Bounds post-grace `except CancelledError` release calls |
| 5. `in_flight` fallback release loop (overall `wait_for`) | `2.0 s` | `0 s` in normal case (already emptied in step 4) |
| 6. `finalize_on_shutdown` (overall `wait_for`) | `2.0 s` | Cached `checker.check` + 1 short PK update/insert |
| 7. `active_adapter.aclose()` + `engine.dispose()` | `1.0 s` | Local socket teardown |
| **Total worst-case** | **`40.0 s`** | Typical deploy with > 30 s LLM job completes in **~31–33 s** |

---

## 5. Counting Parity, Circuit Breakers & Status Rules

### 5.1 I/O Worker Loop (`runner.py`)
In `run_worker_daemon._io_worker_loop`:
- Right after `claim_next_job` returns a non-`None` `job`, record `window.stages_seen.add(job.job_type)`.
- Pass `counters=window.counters` to `execute_claimed_job(...)` (which already accepts `counters: _RunCounters | None = None` and updates `feeds_polled`, `feeds_not_modified`, `items_polled`, `items_extracted`, `items_researched`, `audio_fetched`, and `jobs_failed` identically to `run_worker_once`).

### 5.2 LLM Daemon Loop (`worker/llm_slot.py`)
Extend `LLMCountersLike` protocol with full `_RunCounters` parity:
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
   - Also in `run_llm_daemon_loop`: check `if notes is not None and (chat_breaker.is_open or slot_embed_breaker.is_open): notes.add("llm_breaker_open")` both at the start of each active loop iteration (after `schema_behind` check) **and** immediately after each dispatched job completes (covering pre-constructed breakers without `on_open` and outages carried across rollovers).
   - `slot_transcriber_breaker` is **not** wired to `llm_breaker_open` because `whisper-server` is an independent, on-demand audio transcription service rather than the continuous LLM enrichment/clustering pipeline.

### 5.3 Boundary-Spanning Attribution Rule
- **Counters** are attributed to the window in which the job **finishes** (since increments happen on completion against the live `_RunCounters` object).
- **`stages`** lists the distinct production `job_type`s **claimed** during the window.
- For a job claimed at `13:59:58` and finished at `14:00:02`, its `job_type` appears in the `13:00` window's `stages` and its counter increment appears in the `14:00` window. This trade-off is deliberate (avoiding per-job window tagging and lock contention) and will be documented in `data-model.md` §4.9.
- **Not counted** (identical to `cron_cli`): scheduler dispatch ticks, reaper passes, and `shadow_enrich_item` jobs (`1l`).

### 5.4 Status & `notes` Rules for `scheduler_window` Rows

| Condition at finalize | `status` | Required note |
| :--- | :--- | :--- |
| Window ended normally, `jobs_failed == 0`, `"llm_breaker_open"` not in `notes` | `completed` | *(none, or `checkpoint_failed=N` if recovered)* |
| `jobs_failed > 0`, OR `"llm_breaker_open"` in `notes`, OR clean stop (`SIGTERM`/`SIGINT`) | `partial` | `llm_breaker_open` / `worker_shutdown` as applicable |
| Abnormal supervisor crash (`all_io_dead`, `Q-A`, `DW-03`) | `failed` | `io_workers_dead` |
| Orphaned by `SIGKILL`/OOM/power loss and closed by startup or reaper sweeper (§6.2, `Q-B`) | `failed` | `worker_lost` |

- **Idle windows (`DW-Q2`)**: A window with zero jobs and no outages is written as `completed` with zero counters and `stages = []`.
- **`notes` formatting**: Collect non-empty entries from `notes` (`"llm_breaker_open"`, `"worker_shutdown"`, `"io_workers_dead"`, `"worker_lost"`) plus `f"checkpoint_failed={checkpoint_failures}"` when `checkpoint_failures > 0`; sort alphabetically and join with `"; "`. Store `NULL` when empty.
- A transient checkpoint or rollover failure that later recovers records `checkpoint_failed=N` in `notes` for operator visibility while leaving `status = 'completed'` if no jobs failed and no breaker/shutdown/crash occurred.

### 5.5 Shared Counter Helper & `run_worker_once` Fatal-Path Fix
Add `_counter_finalize_kwargs(counters: _RunCounters) -> dict[str, int]` in `worker/runner.py` returning all 12 counter fields (`feeds_polled`, `feeds_not_modified`, `items_polled`, `items_extracted`, `items_clustered`, `items_researched`, `items_enriched`, `jobs_failed`, `total_llm_ms`, `audio_fetched`, `audio_transcribed`, `total_audio_gpu_ms`) and use it in:
1. `run_worker_once` normal finalize (`runner.py:821`),
2. `run_worker_once` fatal-error finalize (`runner.py:752`) — **fixes missing `items_researched`, `audio_fetched`, `audio_transcribed`, `total_audio_gpu_ms`**, and also populate those 4 fields + `notes` on the returned fatal `RunOnceSummary` (`runner.py:767`),
3. Daemon window checkpoint, fenced finalize, and insert-finalized paths.

---

## 6. Database Persistence & Orphan Window Sweep

### 6.1 `backend/src/smartrss/jobs/metrics.py`
No migration is required; `pipeline_runs` already has all columns and `ck_pipeline_runs_trigger` (`'scheduler_window'`, `'cron_cli'`, `'manual'`) and `ck_pipeline_runs_status` (`'running'`, `'completed'`, `'partial'`, `'failed'`).

Constant: `MAX_DURATION_MS = 2_147_483_647` (PostgreSQL `INT4` max).

Functions added / updated:
1. **`create_pipeline_run(session, *, trigger, stages, started_at: datetime | None = None, feeds_polled=0, ..., total_audio_gpu_ms=0, notes: str | None = None) -> PipelineRun`**
   - **Important (`DW-09`)**: When `started_at is None`, **omit `started_at`** from the `PipelineRun(...)` constructor kwargs (never pass `started_at=None`, which sends SQL `NULL` and violates `NOT NULL`) so PostgreSQL applies `server_default=now()`. After `await session.flush()`, call `await session.refresh(run, ["started_at"])` so the returned instance carries the DB-generated timestamp.
   - When `started_at` is provided (recovery/late-create paths per `DW-02` and fake-clock tests), pass it explicitly.
   - Optional initial counters and `notes` default to `0` / `None` (backwards-compatible with `cron_cli`).
2. **`checkpoint_pipeline_run(session, *, run_id: uuid.UUID, stages: Sequence[str], feeds_polled=0, ..., total_audio_gpu_ms=0, notes: str | None = None) -> bool`**
   - Executes a single fenced `UPDATE pipeline_runs SET stages = ..., <all 12 counters>, notes = ... WHERE id = :run_id AND status = 'running'`.
   - Leaves `status = 'running'`, `finished_at = NULL`, `duration_ms = NULL`.
   - Returns `(result.rowcount or 0) > 0`.
3. **`finalize_pipeline_run(...) -> PipelineRun`** *(unchanged non-Optional return type for `cron_cli`, `DW-10`)* and **`finalize_pipeline_run_fenced(...) -> PipelineRun | None`** *(daemon windows, `DW-D03`)*:
   - Share one internal helper for counter assignments and INT32-clamped `duration_ms` (`[0, MAX_DURATION_MS]`).
   - Both accept `stages: Sequence[str] | None = None` and `finished_at: datetime | None = None`:
     - When `finished_at is None`: uses PostgreSQL `now()` in SQL (`CAST(LEAST(2147483647, GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (now() - started_at)) * 1000))) AS int)`), matching `create_pipeline_run`'s DB clock (`DW-02`).
     - When `finished_at` is provided (recovery retries and fake-clock tests): computes `min(MAX_DURATION_MS, max(0, int((finished_at - started_at).total_seconds() * 1000)))` in SQL/Python.
   - `finalize_pipeline_run_fenced` executes a single atomic `UPDATE pipeline_runs SET ... WHERE id = :run_id AND status = 'running' RETURNING ...` and returns `None` when `0` rows match (no `assert run is not None`).
   - `finalize_pipeline_run` keeps its non-Optional `-> PipelineRun` contract for `run_worker_once` (`runner.py:846`).
4. **`insert_finalized_pipeline_run(session, *, trigger, status, stages, started_at, finished_at, feeds_polled=0, ..., total_audio_gpu_ms=0, notes: str | None = None) -> PipelineRun`** *(new, `DW-01`)*:
   - Inserts a completed/partial/failed `pipeline_runs` row in one statement with INT32-clamped `duration_ms = min(MAX_DURATION_MS, max(0, int((finished_at - started_at).total_seconds() * 1000)))`. Used when an unpersisted window reaches rollover or shutdown so no elapsed window is ever silently dropped.
5. **`sweep_orphaned_window_runs(session, *, window_minutes: int = 60, grace_minutes: int = ORPHAN_WINDOW_GRACE_MINUTES, sweep_all_running: bool = False) -> int`**:
   - When `sweep_all_running=False` (periodic reaper sweep):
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
   - When `sweep_all_running=True` (daemon startup sweep, `Q-B`): runs the same `UPDATE` omitting the `started_at < ...` age predicate so any prior `running` `scheduler_window` row left behind by a `SIGKILL`/OOM/power loss is closed immediately before the restarted daemon opens its own row.
   - Returns `int(result.rowcount or 0)`.

### 6.2 Reaper & Startup Sweep Integration (`jobs/queue.py` & `worker/runner.py`)
- **Single-daemon assumption (`DW-11`, `Q-B`)**: Per `1a` §8.3 and ADR 0001, SmartRSS runs a single continuous worker daemon (global LLM concurrency = 1). Multiple daemon replicas are unsupported (running multiple replicas would produce overlapping rows per window and trip the startup sweep).
- **Startup sweep (`Q-B`)**: On daemon startup (or on the first `_run_window_loop` tick after `schema_behind` clears, strictly before this daemon has opened any row), run `sweep_orphaned_window_runs(session, sweep_all_running=True)` inside a `SAVEPOINT` before creating the daemon's initial `running` row. Any prior crashed daemon's row transitions immediately to `failed` / `worker_lost`.
- **Periodic reaper sweep (`DW-Q3`, `DW-05`)**:
  - Add `orphaned_runs_swept: int = 0` to `ReapResult` (default `0` for backwards compatibility).
  - Add optional keyword-only `run_window_minutes: int | None = None` to `reap_stale_leases(...)` (defaulting to `get_settings().worker_run_window_minutes` when `None`).
  - Inside `reap_stale_leases`'s existing `LOCK_REAPER` transaction (right before `await session.commit()`), wrap the telemetry sweep in a **savepoint** (`DW-05`):
    ```python
    orphaned_runs_swept = 0
    try:
        async with session.begin_nested():
            orphaned_runs_swept = await sweep_orphaned_window_runs(
                session,
                window_minutes=effective_window_minutes,
                grace_minutes=ORPHAN_WINDOW_GRACE_MINUTES,
            )
    except Exception:
        logger.exception("Orphaned daemon run-window sweep failed; lease reaping preserved")
        orphaned_runs_swept = 0
    ```
  - Pass `run_window_minutes=cfg.worker_run_window_minutes` from `_reap_stale_leases_with_handlers(...)`, shared by **both** daemon `_reaper_loop` and `run_worker_once` step 1 (`DW-Q3`).
  - If `WORKER_RUN_WINDOW_MINUTES` is lowered externally while a longer window is open (or a `run-once` invocation runs with a smaller `W`), the sweeper closes the older row as `failed`/`worker_lost`, and the live daemon's next fenced checkpoint sees `rowcount == 0`, resets live state without double-counting, and opens a fresh window (`DW-T07`).

### 6.3 Volume & Retention
At `W = 60` minutes: `24 rows/day × 180 days = 4,320 rows` (even at `W = 5`: `51,840 rows` ≈ a few MB). The existing daily `retention_cleanup` delete (`DELETE FROM pipeline_runs WHERE started_at < now() - INTERVAL '180 days'`) covers `scheduler_window` rows unchanged. Checkpoints add one single-row PK `UPDATE` per minute.

---

## 7. API & Frontend System Health UI

### 7.1 `GET /api/v1/system/health` (`api/routes/system.py`)
- Response schema (`SystemHealthResponse.recent_runs: list[PipelineRunResponse]`) is **unchanged**.
- Add secondary tie-breaker `PipelineRun.id.desc()` to `ORDER BY PipelineRun.started_at DESC, PipelineRun.id DESC LIMIT 10` for deterministic ordering when timestamps coincide.
- With `W = 60`, the 10 rows show the live `running` window at the top (`finished_at: null`, `duration_ms: null`) followed by the previous ~9 completed/partial/failed hours (or mixed `scheduler_window` + `cron_cli` rows after a mode switch).

### 7.2 `SystemHealthView.tsx` & Pure Formatting Helpers (`DW-06`, `DW-08`, `DW-D09`)
Extract pure formatting helpers in `frontend/src/components/health/pipelineRunFormat.ts` for clean unit testability (`DW-T12`):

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
   - If `run.notes` is non-empty, attach `title={run.notes}` and render a compact muted note line (`text-[11px] text-slate-500`) underneath the status so `worker_lost`, `io_workers_dead`, `worker_shutdown`, `llm_breaker_open`, and `checkpoint_failed=N` are immediately visible.
5. **Duration column header & unambiguous rounded formatter (`DW-08`)**:
   - Column header: `"Duration (ms)"` → **`"Duration"`**.
   - Single unambiguous rule in `formatDurationMs(ms: number)` (always rounding before choosing units so `3_599_998 ms` and `3_600_004 ms` both render as `1h 0m`):
     - Clamp `safeMs = Math.max(0, ms)`.
     - If `safeMs < 995`: return `${Math.round(safeMs)}ms`.
     - If `safeMs < 59_950`: return `${(safeMs / 1000).toFixed(1)}s`.
     - Let `totalSeconds = Math.round(safeMs / 1000)`:
       - If `totalSeconds < 3600`: `mins = Math.floor(totalSeconds / 60)`, `secs = totalSeconds % 60`; return `secs === 0 ? `${mins}m` : `${mins}m ${secs}s`` (always omits `0s` on exact minutes).
       - Else (`totalSeconds >= 3600`): `hours = Math.floor(totalSeconds / 3600)`, `mins = Math.floor((totalSeconds % 3600) / 60)`; return `${hours}h ${mins}m`.
   - `formatPipelineRunDuration(run, nowMs)`:
     - For `run.status === "running"`: parse `startedMs = Date.parse(run.started_at)`. If `Number.isNaN(startedMs)`, return `{ text: "—" }`. Compute `elapsedMs = Math.max(0, nowMs - startedMs)`. Return `{ text: `${formatDurationMs(elapsedMs)} so far`, title: `Started ${new Date(startedMs).toLocaleString()}` }`.
     - For non-running rows with `run.duration_ms !== null`: return `{ text: formatDurationMs(run.duration_ms), title: `${run.duration_ms} ms` }`.
     - Otherwise: return `{ text: "—" }`.
6. **Live ticking & periodic health refresh while a row is `running` (`DW-06`)**:
   - In `SystemHealthView.tsx`, compute `hasRunningRun = Boolean(health?.recent_runs.some((r) => r.status === "running"))`.
   - Maintain `nowMs` state initialized to `Date.now()`. Whenever `hasRunningRun` is `true`, run a `15_000 ms` `setInterval` updating `setNowMs(Date.now())` (cleared immediately on unmount or when no row is `running`), so `"<elapsed> so far"` stays live rather than freezing at mount time.
   - Whenever `hasRunningRun && isOnline && apiClient` is `true`, run a lightweight `60_000 ms` `setInterval` that checks `document.visibilityState !== "hidden"` (and an in-flight guard ref) and calls `apiClient.getSystemHealth()` only (updating `health` and `nowMs`, without re-fetching metrics/feeds/dead-letters), so the live running row's checkpointed counters refresh automatically while the tab is visible.

---

## 8. Repository Layout & Planned Documentation Amendments

| File | Planned Change (on implementation, after design approval) |
| :--- | :--- |
| `backend/src/smartrss/config.py` | Add `ALLOWED_RUN_WINDOW_MINUTES`, `worker_run_window_minutes` (`WORKER_RUN_WINDOW_MINUTES`, default `60`), and validator |
| `backend/src/smartrss/jobs/metrics.py` | Update `create_pipeline_run` (omit `started_at` when `None` + `refresh`, optional initial counters/notes) and `finalize_pipeline_run` (INT32 clamp, `stages`, `finished_at`, non-Optional); add `checkpoint_pipeline_run()`, `finalize_pipeline_run_fenced()`, `insert_finalized_pipeline_run()`, and `sweep_orphaned_window_runs(..., sweep_all_running=False)` |
| `backend/src/smartrss/jobs/queue.py` | Add `ReapResult.orphaned_runs_swept`, `reap_stale_leases(..., run_window_minutes=None)`, invoke `sweep_orphaned_window_runs()` inside `async with session.begin_nested():` in `LOCK_REAPER` tx (`DW-05`) |
| `backend/src/smartrss/worker/llm_slot.py` | Add `LLMCircuitBreaker.on_open` hook; extend `LLMCountersLike`; add `counters`, `stages_seen`, `notes` params to `run_llm_daemon_loop`; thread `counters` into all 6 prod executors; exclude `shadow_enrich_item` from `stages_seen` and `counters`; mark `llm_breaker_open` on open breakers |
| `backend/src/smartrss/worker/runner.py` | Add `floor_to_window`, `next_window_end`, `_WindowSnapshot`, `_PendingFinalize`, `_DaemonRunWindow`, `_run_window_loop`, `_persist_snapshot_finalized`, `_counter_finalize_kwargs`; startup sweep (`Q-B`); wire I/O + LLM counters/stages/notes; fix `all_io_dead` (`stop.set()` + `failed`/`io_workers_dead`, `Q-A`); pre-drain checkpoint + bounded cancel gather + bounded `in_flight` release + bounded `finalize_on_shutdown` (`DW-07`); fix `run_worker_once` fatal-path `finalize_pipeline_run` + `RunOnceSummary`; pass `run_window_minutes` to reaper |
| `backend/src/smartrss/api/routes/system.py` | Add secondary `PipelineRun.id.desc()` tie-breaker on `recent_runs` query |
| `frontend/src/components/health/pipelineRunFormat.ts` | New pure helpers: `formatPipelineRunTrigger`, `formatDurationMs`, `formatPipelineRunDuration` |
| `frontend/src/components/health/SystemHealthView.tsx` | Title `"Recent Pipeline Runs"`, `"Duration"` header, trigger/duration/empty-stages formatting, subtle `run.notes` rendering, 15 s elapsed tick + 60 s visibility-gated health refresh while a row is `running` (`DW-06`) |
| `docker-compose.yml` | Pass `WORKER_RUN_WINDOW_MINUTES: ${WORKER_RUN_WINDOW_MINUTES:-60}` to `worker` |
| `.env.example`, `README.md` | Document `WORKER_RUN_WINDOW_MINUTES` and daemon run windows |
| `docs/design/1a-backend-ingestion-and-security.md` | Amend §4.3 (env table), §8.3 (daemon run-window task, startup sweep & savepoint-isolated reaper orphan sweep in daemon + `run-once`), §10.1 (`GET /api/v1/system/health` description) |
| `docs/design/1c-client-ui-and-offline-shell.md` | Amend System Health "Recent Pipeline Runs" panel description |
| `docs/data-model.md` | Amend §4.9 (`pipeline_runs.trigger` meanings, `audio_fetched`/`audio_transcribed`/`total_audio_gpu_ms` column list sync, and boundary-spanning attribution rule) |
| `backend/tests/unit/test_daemon_run_windows.py` | Unit tests `DW-T01`, `DW-T02`, `DW-T03` |
| `backend/tests/integration/test_daemon_run_windows.py` | Real-PostgreSQL integration tests `DW-T04`–`DW-T11`, `DW-T14`–`DW-T18` |
| `frontend/src/test/unit/pipeline_runs_health.test.tsx` | Frontend unit tests `DW-T12` (incl. fake-timer live tick & 60 s visibility-gated refresh + rounding boundaries) |
| `frontend/src/test/e2e/security_and_health.spec.ts` | Assert `"daemon window"` label and `"Recent Pipeline Runs"` heading (`DW-T13`) |

---

## 9. Review Checklist Self-Audit & Coverage Gates

| Checklist Item | How This Design Complies |
| :--- | :--- |
| **`C3` (Lease/state fencing)** | Every daemon checkpoint, rollover finalize, and shutdown finalize fences with `WHERE id = :run_id AND status = 'running'` (`finalize_pipeline_run_fenced`) and handles `rowcount == 0` gracefully without overwriting `worker_lost`. |
| **`C5` (One clock)** | Happy-path stamping (`create_pipeline_run`, `finalize_pipeline_run_fenced`) and the orphan sweep all use PostgreSQL `now()`. Recovery/late-write paths stamp exact UTC window boundaries (`DW-D02`), safe because `worker` and `db` share one host kernel clock (`ADR 0001`) and the 5-minute grace absorbs sub-second skew. |
| **`D5` (`text()` bind-cast syntax)** | Sweep SQL uses `CAST(:max_age_minutes AS int)` and `CAST(... AS int)`—zero `:param::type` patterns. |
| **`D8` (Schema-version guard)** | Startup sweep/init, `_run_window_loop`, pre-drain checkpoint, and `finalize_on_shutdown` all check `SchemaVersionChecker` and skip `pipeline_runs` access when `is_behind` (`DW-T14`). |
| **`L1` (Loop survival)** | `_run_window_loop` wraps its entire iteration body (including `checker.check`) in `try/except Exception` (re-raising only `CancelledError`); reaper sweep is isolated in a `SAVEPOINT` (`DW-05`) so telemetry faults never roll back lease recovery or stop the worker (`DW-T08`, `DW-T14`). |
| **`L2` (Signal handling)** | `SIGTERM`/`SIGINT` and `all_io_dead` cleanly wake `stop`, preserve any in-flight rollover snapshot across `CancelledError` (`DW-04`), run a 1 s pre-drain checkpoint, drain workers with bounded cancel/release loops, and finalize (`partial`/`worker_shutdown` or `failed`/`io_workers_dead`) within Docker's `40 s` grace (`DW-07`, `DW-T06`, `DW-T18`). |
| **`L4` (Bounded memory)** | `pending_finalize` holds at most 1 snapshot, dropped after 3 consecutive failures (`DW-T08`); `stages_seen` and `notes` contain only bounded enum strings. |
| **`L6` (No busy-wait)** | `_run_window_loop` awaits `stop.wait()` with timeout `min(checkpoint_interval, seconds_until_window_end)`. |
| **`T1`–`T4` (Tests, gates, docs)** | **Critical coverage note:** While `jobs/metrics.py` and `worker/runner.py` sit under the `>= 80%` overall gate (telemetry), **`jobs/queue.py`** and **`worker/llm_slot.py`** are already in `CRITICAL_MODULES` (`>= 90%` branch+line coverage enforced by `scripts/check-critical-coverage.py`). Every new branch in `queue.py` (including the `begin_nested()` failure handler, `DW-05`) and `llm_slot.py` MUST be covered and keep both modules `>= 90%`. `DW-T10` is a regression test proven to fail when the fatal-path fix is reverted. |

---

## 10. Test Plan (`DW-T01`–`DW-T18`)

All database tests run against real PostgreSQL 16 (`pgvector`).

| ID | Layer | What It Proves |
| :--- | :--- | :--- |
| **`DW-T01`** | Backend unit | `floor_to_window` and `next_window_end` across every allowed `W ∈ {5, 10, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440}`, across exact boundaries, UTC midnight, and a DST transition in a non-UTC timezone (`America/Denver`) — boundaries stay strictly UTC. |
| **`DW-T02`** | Backend unit | `Settings` rejects `WORKER_RUN_WINDOW_MINUTES` values outside `[5, 1440]` or not dividing `1440` (e.g., `0`, `1`, `4`, `7`, `45`, `90`, `1441`, `2880`) and accepts every allowed divisor. |
| **`DW-T03`** | Backend unit | `snapshot_and_reset()` reflects over `dataclasses.fields(_RunCounters)` to prove **every** counter field is copied to the immutable snapshot and reset to `0` **in place** on the same `_RunCounters` object (identity `is` preserved), `stages_seen` / `notes` are cleared **in place**, and `pending_finalize` is set synchronously when `queue_pending=True` (`DW-04`). |
| **`DW-T04`** | Backend integration (PG) | Daemon with `W=5` and injected fake clock: startup partial window followed by a full aligned window (including an idle window per `DW-Q2`). Verifies aligned `started_at`/`finished_at`, counters from recorded-fixture `poll_feed` / `extract_content` / `enrich_item` jobs, `stages` = claimed types, and zero-count idle window written as `completed`. |
| **`DW-T05`** | Backend integration (PG) | Checkpoint updates counters, `stages`, and `notes` on the live `running` row while the window is open, keeping `finished_at IS NULL` and `duration_ms IS NULL`. |
| **`DW-T06`** | Backend integration (PG) | (a) `SIGTERM`/`shutdown_event` finalizes the current window as `partial` with note `worker_shutdown` **after** in-flight I/O and LLM jobs finish during grace, including stages claimed after the last checkpoint. (b) `all_io_dead` triggers `stop` and finalizes as **`status='failed'`** with note **`io_workers_dead`** (`DW-03`, `Q-A`). (c) A slow job exceeding a tight test `shutdown_grace_seconds` still receives the pre-drain checkpoint and bounded finalization without hanging (`DW-07`). |
| **`DW-T07`** | Backend integration (PG) | (a) Periodic orphan sweep: a `scheduler_window` row `running` for `> W + 5` min becomes `failed` / `worker_lost` (preserving checkpointed counters & `notes`), while fresh rows and non-`scheduler_window` rows are untouched; `run_worker_once`'s reaper step sweeps the same rows (`DW-Q3`). (b) Daemon startup sweep (`Q-B`): restarting daemon immediately closes any prior `running` `scheduler_window` row as `failed`/`worker_lost` before opening its own row. (c) Lowered `W`: live daemon whose row was swept detects `rowcount == 0`, resets live state without double-counting, and opens a new window. (d) Savepoint isolation (`DW-05`): injecting an exception into `sweep_orphaned_window_runs` during `reap_stale_leases` still requeues stale job leases and returns `orphaned_runs_swept == 0`. |
| **`DW-T08`** | Backend integration (PG) | (a) Injected DB failure during rollover finalize: retried on next tick (if recovery succeeds on attempt 2, records `checkpoint_failed=1` with `finished_at == snapshot.finished_at`). (b) Exhausted 3 failures + continued Step C insert failures past the **next** boundary (`DW-01`, `Q-C`): once DB recovers, Step B inserts+finalizes the elapsed unpersisted window via `insert_finalized_pipeline_run` with its counters, stages, and `checkpoint_failed=N` in `notes` (zero false downtime gap), and job processing continues throughout. |
| **`DW-T09`** | Backend integration (PG) | `chat_breaker` or `embed_breaker` opening during a window (via `enrich_item` outage AND via `cluster_item` embed/borderline-chat outage) sets `status='partial'` with `llm_breaker_open` in `notes`. |
| **`DW-T10`** | Backend integration (PG, regression) | `run_worker_once` fatal-error path records `items_researched`, `audio_fetched`, `audio_transcribed`, `total_audio_gpu_ms`, and `notes` on both the finalized `pipeline_runs` row and the returned `RunOnceSummary`. **Must fail with the §5.5 fix reverted.** |
| **`DW-T11`** | Backend integration (PG) | `GET /api/v1/system/health` returns mixed `scheduler_window` and `cron_cli` rows in `started_at DESC, id DESC` order, including a live `running` row with `finished_at = null` and `duration_ms = null`. |
| **`DW-T12`** | Frontend unit | `SystemHealthView` & `pipelineRunFormat`: title `"Recent Pipeline Runs"`, `"Duration"` header, trigger labels (`daemon window`, `cron`, `manual`, raw fallback + `title`), rounded duration boundaries (`994`, `995`, `59_949`, `59_950`, `120_000`, `3_599_998`, `3_600_004` → `1h 0m`, `DW-08`), `"—"` for empty `stages`, subtle `notes` display (incl. `io_workers_dead`), and fake-timer tests proving 15 s elapsed ticking and 60 s visibility-gated `getSystemHealth()` refresh while a row is `running` (and no timers when none is `running` or tab is hidden, `DW-06`). |
| **`DW-T13`** | E2E (Playwright) | Existing `1c-T13` System Health flow passes; asserts `"Recent Pipeline Runs"` heading and that the seeded `scheduler_window` row in `e2e_backend.py` renders as `"daemon window"`. |
| **`DW-T14`** | Backend integration (PG) | Startup & runtime `schema_behind` (`D8`): daemon skips startup sweep & `pipeline_runs` writes while behind, then runs startup sweep and opens a window automatically once schema reaches head. Startup DB blip on initial `create_pipeline_run` does not crash the daemon; next tick creates the row with explicit `window_started_at` and accumulated live counts (`L1`, `DW-02`). |
| **`DW-T15`** | Backend integration (PG) | Orphan sweep on a `running` row older than 30 days (> INT32 ms max) clamps `duration_ms = 2_147_483_647` instead of failing `LOCK_REAPER` (`DW-D04`). Rollover and shutdown finalization via `finalize_pipeline_run_fenced` do NOT overwrite a row already closed as `failed`/`worker_lost` (`DW-D03`). |
| **`DW-T16`** | Backend integration (PG) | Post-rollover continuity & isolation: after a rollover into Window 2, LLM jobs (`cluster_item`, `enrich_item`) still record `stages` and `counters` in Window 2 (verifying in-place reset, `DW-D05`); `shadow_enrich_item` jobs (`1l`) are excluded from both `stages` and `counters` (`DW-D07`); an open `chat_breaker` carried across a window rollover marks Window 2 `partial` / `llm_breaker_open` even without a new failure (`DW-D06`). |
| **`DW-T17`** | Backend integration (PG, real clock, `DW-02`) | Daemon with **`now_fn=None`** (real production clock path): forces two rollovers without fake-clock injection to exercise `create_pipeline_run(started_at=None)` (`server_default` + `refresh`, `DW-09`) and `finalize_pipeline_run_fenced(finished_at=None)`, asserting `R1.finished_at == R2.started_at` and `duration_ms ≈ finished_at - started_at`; also exercises a real-clock retry recovery asserting `R1.finished_at == snapshot.finished_at` and `R2.started_at == window.window_started_at`. |
| **`DW-T18`** | Backend integration (PG, `DW-04`) | Rollover cancelled during shutdown: holds a `SELECT ... FOR UPDATE` row lock on the active `running` `pipeline_runs` row from a second PG connection to block the rollover transaction, sets `stop` so `run_window_task` is cancelled mid-rollover, releases the lock, and asserts `finalize_on_shutdown` flushes the preserved `pending_finalize` snapshot onto the old row (with its exact snapshot counters and stages) rather than leaving it `running` for the reaper. |
