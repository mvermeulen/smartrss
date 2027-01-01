# Component Design: Vacation Mode Step 1 — Server Handoff (Option A)

> **Status:** **In Design Review** *(drafted 2027-01-01 from [Investigation: Vacation Mode](../investigations/2026-12-30-vacation-mode.md) owner decisions `Q1`–`Q8` and rehearsal §7.1–§7.3; pending design review and project owner approval — no application code written yet)*
> **Requirements Covered:** `FR-VAC-01`–`FR-VAC-07`, `NFR-SEC-07`, `NFR-OPS-05` ([docs/requirements.md](../requirements.md) §4.11, §5, §6)
> **Amends (upon approval, in the implementation commit):** [`1a-backend-ingestion-and-security.md`](1a-backend-ingestion-and-security.md) (`LAN_BIND_ADDR`, `ServerRoleGuardMiddleware`, `fetch_mode` / `ConnectivityChecker`, sleep-resume pool reset, `smartrss handoff` CLI, `restore-drill.sh` `DRILL_TABLES`); [`1b-sync-protocol-and-search.md`](1b-sync-protocol-and-search.md) (`SyncPushRequest.expected_epoch`, `409 epoch_mismatch`, `503 server_frozen`, `server_role`/`server_mode` on sync/health DTOs); [`1c-client-ui-and-offline-shell.md`](1c-client-ui-and-offline-shell.md) (`server_frozen` state, pre-push `409` recovery, `"Vacation server"` badge, `"Home server frozen"` banner, Fetch mode / `"Fetch now"` UI); [`1k-model-catalog-and-settings.md`](1k-model-catalog-and-settings.md) (`llm_config_audit` vacation boundary); [`daemon-pipeline-run-windows.md`](daemon-pipeline-run-windows.md) (`server_frozen` idle suppression, pre-sleep window duration cap); [`client-server-version-display.md`](client-server-version-display.md) (`server_role`/`server_mode` parsing in `probe.ts`)
> **Related ADRs:** [ADR 0009](../decisions/0009-single-active-server-vacation-handoff.md) *(Proposed — single-active-server handoff)*, [ADR 0002](../decisions/0002-native-sync-api-and-detached-client-model.md), [ADR 0004](../decisions/0004-sync-watermark-aggregates-and-restore-epoch.md), [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md), [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md)
> **Release Compatibility (`development-process.md` §4.4):** **Requires minor release (`v1.1`)** — adds Alembic migration `0013_vacation_mode_step1.py`, new `POST /api/v1/sync/push` `expected_epoch` / `409 epoch_mismatch` / `503 server_frozen` handling, new `app_settings` synced fields (`fetch_mode`, `last_fetch_*`), and `POST /api/v1/system/fetch-now`. *(Flag under `### Requires minor release` in `CHANGELOG.md` `## Unreleased` during implementation.)*

---

## 1. Problem, Scope & Owner Decisions

### 1.1 Problem
SmartRSS assumes one backend on the home LAN and detached local-first clients that sync when back on home Wi-Fi ([ADR 0002](../decisions/0002-native-sync-api-and-detached-client-model.md)). On multi-day or multi-week trips, a detached laptop cannot fetch new articles, pre-trip articles can expire at home (default 30 days from `fetched_at`), and trips approaching 90 days hit `sync_changes` pruning and `clock_skew` mutation rejection.

The [vacation mode investigation](../investigations/2026-12-30-vacation-mode.md) proved in a 23-hour live rehearsal on `colombo` (32 GiB VRAM, `gemma4:26b`) that handing the single active server role to the laptop (Option A) restores in ~1.2 s, runs enrichment at ~6.5 s/item with faithfulness indistinguishable from production, and recovers cleanly across shutdowns with zero missed articles in a 10½-hour off window. However, turning that rehearsal into a safe product feature requires closing seven identified risks (**`V-1`–`V-7`**), adding explicit server-wide fetch control (**`§5.1`**), defining read-only + post-return replay behavior for other clients (**`Q8`**), and adding thorough verification for the unproven paths (full round-trip handoff/return/reclaim/interrupted return, laptop sleep/resume, and offline/poor Wi-Fi).

### 1.2 Recorded Owner Decisions (`2026-12-30` & `2027-01-01`)

| ID | Question | Decision |
| :--- | :--- | :--- |
| **`Q1`** | Handoff (A), or reopen the no-VPN rule (D)? | **Handoff (A).** The no-VPN / no-public-internet rule stays. |
| **`Q2`** | Does home stay powered on while away? | **Yes.** Home remains reachable on LAN (frozen, read-only) and Step 2 stays possible later. |
| **`Q3`** | Is a different chat model acceptable on trips? | **Yes, `gemma4:26b`** (verified in rehearsal §7.1; per-machine settings must not leak across machines, `V-5`). |
| **`Q4`** | Must it work for trips you didn't prepare for? | **Not in Step 1.** Planned pre-departure handoff on home LAN only; reconsider with Step 2. |
| **`Q5`** | Could two vacation clients be away at once? | **No.** Strictly one active server at a time; all other devices remain detached or read-only clients. |
| **`Q6`** | Is the home collector (Step 2 / Option C) part of Step 1? | **No.** Out of scope for Step 1; revisit after a real trip. |
| **`Q7`** | What is the default fetch setting while away (§5.1)? | **`manual`**, with **"Fetch now"** and a visible last-fetch timestamp. |
| **`Q8`** | What can other clients do while home is frozen? | **Read-only.** They keep their local changes queued until home is active again, then replay cleanly after return without losing changes (`V-2`). |

### 1.3 In Scope
1. **DB-enforced single-active-server role & freeze (`V-1`, `FR-VAC-01`)**: `sync_state` role/handoff columns + durable `handoff_events` table, enforced at API middleware, `SyncLogWriter`, worker job claims/scheduler/reaper/`run-once`, CLI write commands, and `make up` / `setup-server.sh` / `doctor.sh`.
2. **Explicit handoff, verified atomic return, emergency reclaim & interrupted-return recovery (`FR-VAC-02`)**: In-DB CLI (`smartrss handoff ...`) + host orchestration script (`scripts/vacation.sh` + `Makefile` targets), atomic new-DB restore + swap keeping the pre-return home DB for rollback.
3. **Zero-loss pre-push epoch safety (`V-2`) & frozen-home read-only client replay (`Q8`, `FR-VAC-03`)**: `SyncPushRequest.expected_epoch` (`409 epoch_mismatch`), `503 server_frozen`, client `server_frozen` read-only state, and exact post-return replay semantics for every mutation type.
4. **Loopback-only binding for vacation server (`V-3`, `NFR-SEC-07`)**: `LAN_BIND_ADDR` in Compose, `.env`, `config.py`, `setup-server.sh`, and `doctor.sh`, enforcing `127.0.0.1` / `::1` in vacation mode with post-start port verification.
5. **Server-wide fetch control (`§5.1`, `Q7`, `FR-VAC-04`)**: Synced `app_settings.fetch_mode` (`auto` | `manual` | `off`, defaulting to `manual` on vacation activation), covering all four outbound internet stages (`poll_feed`, `extract_content`, `mini_research`, `fetch_audio`) while keeping local LLM/embedding/reading work running; `"Fetch now"` API/CLI/UI with time-bounded waves and visible `last_fetch_at` / outcome.
6. **Connectivity pre-check & bad-network / captive-portal tolerance (`V-4`, `FR-VAC-05`)**: `SafeHttpClient`-backed two-endpoint connectivity check (`S2`), captive-portal detection, mid-wave forced re-check, zero feed error/backoff penalty when offline.
7. **Laptop sleep / suspend-resume resilience (`NFR-OPS-05`)**: Wall-vs-monotonic clock jump detector (`>= 30 s`), `SafeHttpClient` HTTP connection pool recycling (`L11`), connectivity cache & manual-wave invalidation, pre-sleep `pipeline_runs` window duration capping, and sleep-interrupted attempt preservation.
8. **Per-machine settings preservation (`V-5`, `FR-VAC-06`)**: Save/restore home's `llm_chat_model`, `llm_num_ctx`, and `fetch_mode`; clear DB model/ctx to laptop `.env` on vacation activation; auto-pause active `model_ab_trials`; enforce `llm_config_audit` revert boundaries across machines; verify `LLM_EMBED_MODEL` parity.
9. **Version/schema parity (`V-6`, `NFR-OPS-05`) & dump security hygiene (`V-7`, `NFR-SEC-07`)**: Signed-checksum handoff manifest requiring exact release + Alembic head + embed model match; mode-`0600` dumps in mode-`0700` `./handoffs`; LUKS check/recommendation; automatic dump deletion after verified activation/return.
10. **Client UI (`FR-VAC-07`)**: `"Vacation server"` badge, `"Home server frozen (read-only)"` banner/pill, and Fetch mode / `"Fetch now"` / `last_fetch_at` controls.
11. **Verification & Test Plan (§13)**: Full round-trip test (handoff, return, reclaim, interrupted return), sleep/suspend-resume tests, offline/poor-Wi-Fi/captive-portal tests, and other-client read-only + post-return replay tests.

### 1.4 Explicitly Out of Scope
- **Step 2: Home collector (Option C)** (`Q6`) — home does not poll while frozen; revisit after a real trip.
- **Unplanned trips** (`Q4`) — departure requires an explicit handoff while on home LAN.
- **Multiple simultaneous vacation servers** (`Q5`) — strictly one active server at any time.
- **VPN / public internet exposure** (`Q1`) — permanent non-goal stands.
- **Cross-machine embedding model changes** — both machines must run the same `LLM_EMBED_MODEL`.
- **Application code** — this document is the design spec only; coding starts only after design review is `Verified` and the project owner marks this design `Approved` and [ADR 0009](../decisions/0009-single-active-server-vacation-handoff.md) `Accepted`.

---

## 2. Architecture & Server Role State Machine

### 2.1 Orthogonal Role & Mode Model (`D4`)
Separate **whether this database accepts writes** (`server_role`) from **where it is operating** (`server_mode`):

| `server_role` | `server_mode` | `handoff_id` | Meaning | Writes / Worker | `GET` / Sync Pull |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `active` | `home` | `NULL` | Normal home LAN server | Allowed | Allowed |
| `frozen` | `home` | `<uuid>` | Home frozen during trip | **Blocked (`503 server_frozen`)** | Allowed (read-only, `Q8`) |
| `active` | `vacation` | `<uuid>` | Laptop active while away (`127.0.0.1`, default `fetch_mode = manual`) | Allowed | Allowed |
| `frozen` | `vacation` | `<uuid>` | Laptop frozen for return dump | **Blocked (`503 server_frozen`)** | Allowed (read-only) |

```mermaid
stateDiagram-v2
    state "Home Server" as Home {
        [*] --> home_active : Initial deployment\n(role=active, mode=home, handoff_id=NULL)
        home_active --> home_frozen : handoff freeze\n(role=frozen, handoff_id=H, frozen_at_seq=seq,\nsave llm_chat_model/num_ctx/fetch_mode)
        home_frozen --> home_active : handoff activate-home (return)\n(new DB restored from laptop, verify H & seq unchanged,\nrestore home settings, rotate instance_epoch)
        home_frozen --> home_active : handoff reclaim (laptop lost/broken)\n(role=active, handoff_id=NULL, mark H reclaimed;\nkeep existing epoch & pre-trip history)
    }

    state "Vacation Laptop" as Laptop {
        home_frozen --> vac_active : dump + manifest -> pg_restore ->\nhandoff activate-vacation\n(role=active, mode=vacation, handoff_id=H,\nclear model/ctx to .env, fetch_mode=manual,\nrotate instance_epoch, bind 127.0.0.1)
        vac_active --> vac_frozen : handoff freeze (return)\n(role=frozen, mode=vacation,\nhandoff_id=H, frozen_at_seq=seq_vac)
        vac_frozen --> home_frozen : dump + manifest -> return to home
    }
```

### 2.2 End-to-End Handoff, Away, Return & Other-Client Sequence

```mermaid
sequenceDiagram
    participant OtherClient as Other Home Client
    participant LaptopClient as Laptop Client (localhost:4180)
    participant Home as Home Server (LAN)
    participant Laptop as Laptop Server (127.0.0.1:8080)

    Note over LaptopClient,Home: 1. Departure (on home LAN)
    LaptopClient->>Home: Sync (outbox empty, 0 queued)
    Home->>Home: Stop worker -> handoff freeze (H, frozen_at_seq=100, save settings)
    Home-->>Laptop: Mode-0600 dump + manifest (H, version, alembic_head, embed_model, sha256)
    Laptop->>Laptop: Verify manifest + loopback bind -> pg_restore -> activate-vacation<br/>(clear model/ctx -> .env gemma4:26b, fetch_mode=manual, rotate epoch -> E_vac)
    LaptopClient->>Laptop: SMARTRSS_API_ORIGIN -> localhost:8080 -> Confirm -> bootstrap (E_vac)

    Note over OtherClient,Laptop: 2. Away
    Laptop->>Laptop: User clicks "Fetch now" -> ConnectivityChecker -> poll/extract/enrich
    OtherClient->>Home: GET /health (role=frozen) -> enters server_frozen (read-only)
    OtherClient->>OtherClient: User reads/stars/marks feed read -> stays queued in outbox

    Note over LaptopClient,Home: 3. Return (back on home LAN)
    LaptopClient->>Laptop: Sync (outbox empty, 0 queued)
    Laptop->>Laptop: Stop worker -> handoff freeze (H, frozen_at_seq=240)
    Laptop-->>Home: Mode-0600 dump + manifest (H, seq=240)
    Home->>Home: Verify manifest + H matches + home current_seq==100<br/>Restore into smartrss_return_<H8> -> verify tables/pgvector<br/>activate-home (restore settings, rotate epoch -> E_ret)<br/>Swap DB (keep smartrss_pre_return_<H8>) -> start stack -> delete dumps
    LaptopClient->>Home: SMARTRSS_API_ORIGIN -> home:8080 -> Confirm -> 409 epoch_mismatch -> bootstrap (E_ret)
    OtherClient->>Home: Push (expected_epoch=E_home) -> 409 epoch_mismatch<br/>prepareOutboxForRestore (scoped bulk -> scope='items') -> bootstrap (E_ret) -> push (LWW)
```

---

## 3. Database Schema & Migration `0013_vacation_mode_step1.py`

Reversible Alembic migration `0013_vacation_mode_step1` (`down_revision = "0012_milestone_1l_model_eval"`).

### 3.1 `sync_state` Role & Handoff Columns (`V-1`)
Add columns to existing singleton table `sync_state` (`id = 1`):

| Column | Type | Default / Constraint | Notes |
| :--- | :--- | :--- | :--- |
| `server_role` | `TEXT NOT NULL` | `'active'`, `CHECK (server_role IN ('active', 'frozen'))` | Checked on every write surface (`V-1`) |
| `server_mode` | `TEXT NOT NULL` | `'home'`, `CHECK (server_mode IN ('home', 'vacation'))` | Drives `"Vacation server"` UI badge & loopback policy (`V-3`) |
| `handoff_id` | `UUID NULL` | `NULL` | Active trip UUID while `home` is `frozen` or `vacation` is `active`/`frozen`; `NULL` when `home` is `active` |
| `frozen_at` | `TIMESTAMPTZ NULL` | `NULL` | Timestamp when frozen (`NULL` iff `server_role = 'active'`) |
| `frozen_at_seq` | `BIGINT NULL` | `NULL` | Exact `current_seq` at freeze time; verified unchanged on return |
| `frozen_for_host` | `TEXT NULL` | `NULL`, `CHECK (char_length <= 128)` | Human label of target laptop (e.g. `colombo`) for banners/status |

Table-level consistency `CHECK` constraints on `sync_state`:
- `ck_sync_state_role_frozen_fields`: `(server_role = 'active' AND frozen_at IS NULL AND frozen_at_seq IS NULL) OR (server_role = 'frozen' AND handoff_id IS NOT NULL AND frozen_at IS NOT NULL AND frozen_at_seq IS NOT NULL)`
- `ck_sync_state_vacation_handoff_id`: `server_mode = 'home' OR handoff_id IS NOT NULL`
- `ck_sync_state_home_active_no_handoff`: `NOT (server_role = 'active' AND server_mode = 'home' AND handoff_id IS NOT NULL)`

### 3.2 `handoff_events` Permanent Audit Table
Server-only durable table (never synced to clients; retained permanently; **added to `DRILL_TABLES` in `scripts/restore-drill.sh`**, `T9`):

| Column | Type | Constraints / Notes |
| :--- | :--- | :--- |
| `handoff_id` | `UUID PK` | One row per trip lifecycle |
| `status` | `TEXT NOT NULL` | `CHECK (status IN ('frozen_out', 'active_vacation', 'frozen_return', 'returned', 'reclaimed'))` |
| `source_host` | `TEXT NOT NULL` | Home host label (`char_length <= 128`) |
| `target_host` | `TEXT NULL` | Laptop host label (`char_length <= 128`) |
| `smartrss_version` | `TEXT NOT NULL` | Release version at departure (`V-6`) |
| `alembic_head` | `TEXT NOT NULL` | Schema revision at departure (`V-6`) |
| `embed_model` | `TEXT NOT NULL` | Normalized `LLM_EMBED_MODEL` at departure (`V-5`/`§6`) |
| `departure_seq` | `BIGINT NOT NULL` | Home `current_seq` at departure freeze |
| `return_seq` | `BIGINT NULL` | Laptop `current_seq` at return freeze |
| `saved_home_settings` | `JSONB NOT NULL DEFAULT '{}'` | `{llm_chat_model, llm_num_ctx, fetch_mode}` snapshot from home at freeze (`V-5`) |
| `frozen_out_at` | `TIMESTAMPTZ NOT NULL` | UTC timestamp of home freeze |
| `activated_vacation_at` | `TIMESTAMPTZ NULL` | UTC timestamp of laptop activation |
| `frozen_return_at` | `TIMESTAMPTZ NULL` | UTC timestamp of laptop freeze |
| `returned_at` | `TIMESTAMPTZ NULL` | UTC timestamp of home return activation |
| `reclaimed_at` | `TIMESTAMPTZ NULL` | UTC timestamp if home reclaimed |
| `notes` | `TEXT NOT NULL DEFAULT ''` | `CHECK (char_length(notes) <= 500)` |

Partial unique index ensuring at most one in-flight handoff at a time (`Q5`):
```sql
CREATE UNIQUE INDEX uq_handoff_events_single_open
  ON handoff_events ((1))
  WHERE status IN ('frozen_out', 'active_vacation', 'frozen_return');
```

### 3.3 `app_settings` Fetch-Control & Network Columns (`§5.1`, `V-4`)
Add to singleton `app_settings` (`id = 1`):

**Client-synced columns** (added to `APP_SETTINGS_SYNCED_COLUMNS` in `db/sync_log.py` and `SyncAppSettingsDTO`):
- `fetch_mode TEXT NOT NULL DEFAULT 'auto' CHECK (fetch_mode IN ('auto', 'manual', 'off'))` — user-editable via `PATCH /api/v1/settings` and `smartrss settings set fetch_mode`.
- `last_fetch_at TIMESTAMPTZ NULL` — read-only on API; timestamp of most recent fetch wave or completed poll wave.
- `last_fetch_outcome TEXT NULL CHECK (last_fetch_outcome IS NULL OR last_fetch_outcome IN ('ok', 'partial', 'no_internet', 'captive_portal', 'skipped_off'))` — read-only on API.
- `last_fetch_error TEXT NULL CHECK (last_fetch_error IS NULL OR char_length(last_fetch_error) <= 300)` — read-only on API; sanitized reason when `last_fetch_outcome` is `no_internet` or `captive_portal`.

**Internal operational columns** (never client-synced; zero `sync_changes` events, same pattern as `llm_unavailable_since`):
- `active_fetch_wave_id UUID NULL` — current authorized manual fetch wave ID (`NULL` when idle or cleared on sleep/offline).
- `active_fetch_wave_expires_at TIMESTAMPTZ NULL` — hard upper bound (`now() + 30 minutes`) for `active_fetch_wave_id`.
- `network_unavailable_since TIMESTAMPTZ NULL` — set by worker when `ConnectivityChecker` reports `no_internet` / `captive_portal`; cleared on first successful probe/fetch.
- `network_last_error TEXT NULL CHECK (network_last_error IS NULL OR char_length(network_last_error) <= 300)` — latest sanitized connectivity failure summary.

### 3.4 `llm_config_audit` Action Extension (`V-5`)
Drop and recreate `ck_llm_config_audit_action` on `llm_config_audit` to allow:
```sql
action IN ('set', 'revert', 'migrated_prompt_override', 'vacation_activate', 'vacation_return')
```
- **Downgrade rule**: Delete any `'vacation_activate'`/`'vacation_return'` audit rows (or fail cleanly? In `downgrade()`, rewrite them to `'migrated_prompt_override'`? No — deleting only vacation-only audit rows or checking none exist is cleaner; specifically `downgrade()` deletes rows where `action IN ('vacation_activate', 'vacation_return')`, restores `ck_llm_config_audit_action`, drops `handoff_events`, and drops the added columns on `sync_state` and `app_settings` cleanly).

---

## 4. Single-Active-Server Enforcement (`V-1`, `FR-VAC-01`)

Stopping containers is never trusted as the sole protection against split-brain (`make up`, `make setup`, `docker compose up`, or host cron timers can restart containers on home while away). Every write surface checks `sync_state.server_role` in PostgreSQL:

### 4.1 Layer 1 — API `ServerRoleGuardMiddleware` (`security/middleware.py`)
Installed immediately inside `SchemaVersionGuardMiddleware` (after `HostAllowList`, `CORS`, `NoStore`, `JsonMutationGuard`, `SchemaVersionGuard`):
- **Exempt (always allowed)**:
  - All `GET`, `HEAD`, `OPTIONS` requests (read-only reads, `GET /api/v1/health`, `GET /api/v1/sync/bootstrap`, `GET /api/v1/sync/pull`, `GET /api/v1/search`, `GET /api/v1/items/{id}/transcript`, `GET /api/v1/system/health`, `GET /api/v1/system/metrics`, `GET /api/v1/feeds/export-opml`).
- **Checked on EVERY mutation (`POST`, `PUT`, `PATCH`, `DELETE`) to `/api/v1/*`** (including `/api/v1/sync/push`, `/api/v1/auth/pair`, `/api/v1/auth/pair-codes`, `/api/v1/devices/{id}/revoke`, `/api/v1/feeds*`, `/api/v1/items*`, `/api/v1/settings`, `/api/v1/llm/*`, `/api/v1/eval/*`, `/api/v1/prompts/*`, `/api/v1/interest-profile`, `/api/v1/system/jobs/*`, `/api/v1/system/fetch-now`):
  - Queries `SELECT server_role, server_mode, handoff_id, frozen_for_host FROM sync_state WHERE id = 1` directly (**zero stale-active cache**, ~0.2 ms PK lookup on local PG, closing any race window after `smartrss handoff freeze`).
  - If `server_role == "frozen"`: immediately returns **HTTP `503 Service Unavailable`** with `Retry-After: 60` and JSON body:
    ```json
    {
      "detail": "Server is frozen for a vacation handoff; read-only mode.",
      "error_code": "server_frozen",
      "server_role": "frozen",
      "server_mode": "home",
      "handoff_id": "<uuid>",
      "frozen_for_host": "colombo"
    }
    ```
- **Read-only auth touch suppression (`C6`, `api/deps.py`)**:
  - `authenticate_bearer_token()` skips the background `UPDATE devices SET last_seen_at = now()` when `sync_state.server_role == 'frozen'` (checked inside the touch helper's short session with `WHERE EXISTS (SELECT 1 FROM sync_state WHERE id = 1 AND server_role = 'active')`), guaranteeing zero DB writes on read-only `GET` requests while frozen!

### 4.2 Layer 2 — Transactional `SyncLogWriter.record()` Guard (`db/sync_log.py`)
`SyncLogWriter.record()` already runs `SELECT current_seq, clock_timestamp() FROM sync_state WHERE id = 1 FOR UPDATE` at the end of every synced write transaction:
- Extend that `SELECT` to fetch `SyncState.server_role`.
- If `server_role == "frozen"`: raise `ServerFrozenError` (caught by a FastAPI exception handler returning the exact same `503 server_frozen` JSON payload, rolling back the transaction).
- Because `smartrss handoff freeze` also acquires `SELECT ... FROM sync_state WHERE id = 1 FOR UPDATE` to set `server_role = 'frozen'` and `frozen_at_seq = current_seq`, **PostgreSQL row locking strictly serializes `freeze` against every concurrent in-flight synced write** (`C1`, `C10`, preserving `items → jobs → sync_state` lock order). Any synced write starting before freeze either commits with `seq <= frozen_at_seq` (captured in the dump) or blocks on `sync_state FOR UPDATE`, sees `'frozen'`, and aborts cleanly.

### 4.3 Layer 3 — Worker Queue, Scheduler, Reaper, Run-Window & `run-once` (`V-1`)
- **`claim_next_job()` (`jobs/queue.py`)**: Add `AND EXISTS (SELECT 1 FROM sync_state WHERE id = 1 AND server_role = 'active')` inside the `next_job` CTE. Even if a stale worker process wakes up on a frozen database, it claims **zero** jobs.
- **`run_scheduler_tick()` & `dispatch_due_jobs()` (`worker/scheduler.py`)**: Check `sync_state.server_role == 'active'` before enqueuing any jobs (`poll_feed`, `expire_items`, `retention_cleanup`, `shadow_enrich_item`). If `'frozen'`, return immediately with zero writes.
- **Daemon loops (`worker/runner.py`, `worker/llm_slot.py`)**:
  - Add a shared `ServerRoleChecker` (5 s cache for daemon idle loops — safe because `claim_next_job` and `SyncLogWriter` still enforce uncached DB checks on every claim/write!).
  - When `server_role == 'frozen'`: `_scheduler_loop`, `_reaper_loop`, `_io_worker_loop`, and `run_llm_daemon_loop` log `server_frozen` (rate-limited once per 60 s, matching `schema_behind`), claim 0 jobs, run 0 reaper sweeps, and wait cleanly.
  - `_run_window_loop`: follows the exact `RW-01` `schema_behind` discipline — does **NOT** create or persist idle `scheduler_window` rows while `server_role == 'frozen'` (so zero `pipeline_runs` rows are written to a frozen DB!).
- **`smartrss worker run-once` (`worker/runner.py`)**:
  - Checks `sync_state.server_role` immediately after acquiring `LOCK_RUN_ONCE` (and before running the reaper or creating a `pipeline_runs` row!).
  - If `'frozen'`: returns `RunOnceSummary(status="skipped_frozen", exit_code=0, notes="server_frozen")` with **zero DB writes** so host cron / `systemd` timers do not spam failure emails during a two-week trip.

### 4.4 Layer 4 — CLI Write Commands, `make up`, `setup-server.sh` & `doctor.sh`
- Every non-`handoff` CLI write command (`pair create`, `devices revoke`, `feeds add|import-opml`, `settings set`, `llm config set|revert`, `eval`, `cluster re-embed`, `audio transcribe`, `search reindex`, `db rotate-epoch`) calls `assert_server_active(session)` before mutating state and exits non-zero (`EX_TEMPFAIL = 75`) with a clear `"Server is frozen for vacation handoff <id>"` message if `server_role == 'frozen'`.
- `make up` and `scripts/setup-server.sh`: never unfreeze a frozen database. After migrations and container start, they query `GET /api/v1/health`; if `server_role == 'frozen'`, they print a prominent warning (`WARNING: Server is FROZEN for vacation handoff <id> (read-only mode). Worker is idle until return or reclaim.`) and leave `db`/`api`/`web` running cleanly so other clients can read (`Q8`).
- `scripts/doctor.sh`: reports `Server role: active (home)` | `Server role: active (vacation)` | `Server role: frozen (home, handoff <id>, frozen since <ts>)`. When `server_mode == 'vacation'`, verifies `web` is published strictly on loopback (`V-3`) and checks `./handoffs` for leftover `.dump` files (`V-7`).

---

## 5. Pre-Push Epoch Safety (`V-2`) & Frozen-Home Read-Only Client Replay (`Q8`)

### 5.1 Wire Protocol Changes (`1b` Amendment — Minor Release `v1.1`)

1. **`GET /api/v1/health`** (unauthenticated, Host-exempt):
   - Remains HTTP `200 OK` when `db == "ok"`, `schema_status == "ok"`, and `server_role == "frozen"` (so Docker Compose healthchecks pass and clients distinguish frozen read-only from DB errors).
   - Adds two additive fields (total body stays ~200 bytes, well inside `probe.ts`'s `8 KiB` cap):
     ```json
     {
       "status": "ok",
       "db": "ok",
       "schema_status": "ok",
       "version": "1.1.0",
       "server_role": "active",
       "server_mode": "home"
     }
     ```
     *(Never exposes `handoff_id` or `instance_epoch` unauthenticated — those stay on authenticated endpoints per [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md).)*
2. **`GET /api/v1/sync/bootstrap` & `GET /api/v1/sync/pull` & `GET /api/v1/system/health`** (authenticated):
   - Add `server_role: "active" | "frozen"`, `server_mode: "home" | "vacation"`, and `handoff_id: UUID | null` (plus `frozen_for_host: string | null`, `frozen_at: datetime | null` on `/api/v1/system/health`).
3. **`POST /api/v1/sync/push`** (authenticated):
   - Add optional field `expected_epoch: UUID | None = None` to `SyncPushRequest`.
   - Inside `_execute_push_once()`, **before** processing any mutation or inserting any `sync_mutations` row:
     - Check `SyncState` (`server_role` already blocked at `ServerRoleGuardMiddleware` with `503 server_frozen`; also checked defensively inside the push transaction).
     - If `request.expected_epoch is not None and request.expected_epoch != sync_state.instance_epoch`:
       - Roll back and raise `PushEpochMismatchError`, returning **HTTP `409 Conflict`**:
         ```json
         {
           "detail": "Server instance_epoch changed; pull and re-bootstrap before pushing.",
           "error_code": "epoch_mismatch",
           "instance_epoch": "<current-uuid>",
           "server_role": "active",
           "server_mode": "home"
         }
         ```
   - **Invariant (`V-2`)**: When `expected_epoch` mismatches, **zero** mutations are evaluated, **zero** `entity_not_found` or per-mutation `epoch_mismatch` rejections are returned, and **zero** outbox rows are deleted by the client.

### 5.2 Client State Machine: `server_frozen` & Pre-Push `409` Recovery (`engine.ts`, `outbox.ts`, `probe.ts`)

1. **`probe.ts`**:
   - Parse optional `server_role` (`"active" | "frozen"`) and `server_mode` (`"home" | "vacation"`) from the same bounded `<= 8 KiB` `/api/v1/health` stream (no extra requests, no change to `reachable`/`detached`/`misconfigured` classification).
   - Expose `serverRole` and `serverMode` on `HealthVersionFetchResult` and `ProbeOutcome` and persist on `SyncEngineSnapshot` (plus `ServerVersionMeta` in Dexie `client_meta`, zero Dexie schema version bump).
2. **New `ConnectionState`: `"server_frozen"`** (`frontend/src/types/ui.ts`):
   - Distinct from `"detached"` (server IS reachable on LAN for read-only `GET`s) and `"sync_error"` (not an error; no scary red banner, no quarantine).
   - 60 s background poll timer continues polling in `"server_frozen"` (same as `"online"`, `"detached"`, `"sync_error"`) so the client automatically recovers the moment home returns or reclaims.
   - UI behavior in `"server_frozen"`:
     - **Allowed (local + queued in outbox)**: reading, local search, Full Archive server search (`GET /api/v1/search`), viewing on-demand transcripts (`GET /api/v1/items/{id}/transcript`), viewing System Health (`GET /api/v1/system/health`), marking read/unread, starring/unstarring, bulk mark-read, mark cluster read, split cluster, item thumbs up/down/clear, adding/archiving inline feed notes, and offline-capable feed field toggles (`status`, `category_id`, `expiration_days_override`, `content_kind`, `research_policy.enabled/fetch_pdfs`, `audio_policy.*`).
     - **Disabled (online-only mutations)**: Add Feed, OPML import, Edit standing `curation_instructions` / Interest Profile / Prompts, Model/Settings edits, Dig Deeper, Transcribe episode, Compare A/B votes, Dead-letter Retry/Dismiss — disabled with tooltip *"Home server is frozen for a vacation handoff (read-only)."*
3. **Sync Cycle Ordering (`executeSingleCycle` in `engine.ts`)**:
   - At the start of a cycle when `serverRole === "frozen"` (observed via `/api/v1/health` or on a previous cycle):
     1. Run `fetchServerHealthVersion` (or `probeServerReachability` if `detached`/`misconfigured`/`server_frozen`) to check live `server_role` and `server_mode`.
     2. **If `server_role === "frozen"`**:
        - **Skip `flushOutbox()` completely** (leaving `db.outbox` untouched — zero `attempts` increment, zero quarantine, zero HTTP push!).
        - If `sync_cursor === null`: run `runStreamingBootstrap()` (pure `GET`s) so even a freshly opened read-only client can load the frozen snapshot.
        - Otherwise run `runPullLoop()` in **`readOnly: true`** mode: pulls any final deltas up to `frozen_at_seq` (and if `resync_required` occurs while frozen, runs `prepareOutboxForRestore` + `runStreamingBootstrap` **without** flushing outbox).
        - Set `connectionState = "server_frozen"`, `statusDetail = "Home server is frozen for a vacation handoff (read-only). Local changes are queued."`.
        - Return `true`.
   - **When `server_role === "active"` (normal home or active vacation server)**:
     1. Call `flushOutbox(this.db, api, lock, { expectedEpoch: syncMeta.instance_epoch, ... })`:
        - `outbox.ts` includes `expected_epoch: syncMeta.instance_epoch` on every `POST /api/v1/sync/push`.
        - If server responds **HTTP `503`** with `error_code === "server_frozen"` (race right as home freezes): do **NOT** increment `attempts`, do **NOT** quarantine, return `{ status: "server_frozen" }` → `executeSingleCycle` switches to `server_frozen` cleanly!
        - If server responds **HTTP `409`** with `error_code === "epoch_mismatch"` (note: `409` is NOT in `isBisectableStatus`, so bisection/quarantine NEVER runs!): do **NOT** increment `attempts`, do **NOT** delete any outbox row, return `{ status: "epoch_mismatch" }`!
     2. On `pushOutcome.status === "epoch_mismatch"`:
        - Execute the **exact restore-recovery sequence** (`runEpochMismatchRecovery`):
          a. `prepareOutboxForRestore(this.db, lock, this.now())` — rewrites every pending scoped `item_mark_bulk_read` (`all`/`feed`/`category`) into chunked epoch-agnostic `scope: "items"` mutations using `captured_item_ids` (`<= 5,000` IDs; drops + notifies if `> 5,000`), and promotes 48 h `replay_journal` entries (deduped by `client_mutation_id`).
          b. Record info notification `"Resynced after server handoff"` (`reason: "epoch_mismatch"`).
          c. Clear stale bootstrap staging and run `runStreamingBootstrap(api, lock)` → downloads full new working set and updates `syncMeta.instance_epoch = E_new`, `sync_cursor = watermark_new`.
          d. Call `flushOutbox(this.db, api, lock, { expectedEpoch: E_new })`!
          e. Run `runPullLoop(api, lock)` to pull any deltas created since `watermark_new`.
     3. Otherwise (normal `flushOutbox` `status === "ok"`), continue to `runPullLoop()`, `pruneReplayJournal()`, `evictStaleLocalItems()`, and set `connectionState = "online"`.

### 5.3 Exact Application Rules for Other Clients' Queued Changes After Return (`Q8`)

When other clients stayed pointed at frozen home (epoch `E_home`, `seq <= frozen_at_seq`) and home returns from the laptop (restored dump with new epoch `E_return`, containing all pre-trip items with the **exact same UUIDs** plus all new trip items fetched on the laptop):

| Queued Mutation on Other Client | What Happens on Reconnect (`E_home → E_return`) | Conflict Rule & Outcome |
| :--- | :--- | :--- |
| `item_set_state` (`read` / `unread`) | Preserved across `409` → `bootstrap` → pushed with `expected_epoch = E_return`. Target item exists (same UUID from pre-trip DB). | Per-field LWW: `effective_ts` vs `items.read_state_updated_at` (set by laptop read/unread or server expiration). Newer wins; loser gets `superseded` + `current_entity` merged into client `items_base`. |
| `item_set_starred` (`true` / `false`) | Preserved → `bootstrap` → pushed. | Independent per-field LWW (`starred_updated_at`). Never clobbers laptop read state; starring an item that expired during the trip succeeds and preserves it in Starred view. |
| `item_mark_bulk_read` (`scope = 'all' \| 'feed' \| 'category'`) | `prepareOutboxForRestore` **rewrites** into chunked `scope = 'items'` using the exact `captured_item_ids` recorded when the user clicked "Mark read" while home was frozen (`<= 5,000` IDs; dropped with info toast if `> 5,000`). | Per-item LWW on ONLY the pre-trip items the user actually saw. **New vacation articles fetched on the laptop are NEVER marked read.** Expired items are excluded (`RR-2`). |
| `item_mark_bulk_read` (`scope = 'items'` / "Mark cluster read") | Preserved as-is → `bootstrap` → pushed. | Per-item LWW on explicit IDs; new items added to the cluster on the laptop remain `unread`. |
| `item_feedback` (`thumbs_up` / `thumbs_down` / `clear_vote`) | Preserved with original `client_seq` & `client_timestamp` → `bootstrap` → pushed. | Two-stage deterministic resolution (`1g` `GD-02`): per-device latest, then cross-device LWW (`effective_ts DESC`, `vote_rank DESC`, `reason_text DESC`). |
| `feed_instruction_add` / `feed_instruction_archive` | Preserved with client-minted `instruction_id` → `bootstrap` → pushed. | Idempotent by `client_mutation_id` & `(instruction_id, feed_id, reason_text)`. Validated against the shared 450-token budget; if laptop notes filled the budget, returns `rejected (feed_instructions_budget_exceeded)` and rolls back cleanly with toast. |
| `feed_set_field` (`status`, `category_id`, `expiration_days_override`, `content_kind`, `research_policy.*`, `audio_policy.*`) | Preserved → `bootstrap` → pushed. | Per-field LWW via `feeds.field_updated_at[field]`. If a category was soft-deleted on the laptop, moving a feed into it returns `rejected (category_not_found)` and rolls back cleanly (`C8`). |
| `split_cluster` | Preserved → `bootstrap` → pushed. | Idempotent; returns `superseded` if item already left `source_cluster_id`. |
| **Trip > 90 days** | Existing `clock_skew` rule (`data-model.md` §5.2) rejects mutations with `client_timestamp < server_now - 90 days` (`reason = "clock_skew"`) and rolls back with notification. | Documented operational bound (same as detached clients, investigation §2). |
| **After emergency reclaim** (home did NOT rotate epoch; home stayed on `E_home`) | Home transitions `frozen → active` keeping `E_home`. Other home clients immediately flush their outbox with `expected_epoch = E_home` — zero re-bootstrap needed, including scoped bulk reads! If the lost laptop is later recovered and its client is pointed back at home, its `expected_epoch = E_vac != E_home` triggers `409` → `bootstrap` from home; mutations for pre-trip items apply via LWW, while mutations for abandoned laptop-only items cleanly return `entity_not_found` and roll back. | Safe in both directions (`V-2`). |
| **Wrong-order laptop client switch (`V-2`)** | (a) Switched laptop client back to home **before** running `vacation return`: home is `frozen` → `503 server_frozen` → client enters `server_frozen`, keeping all mutations (including laptop-only items) safely in `outbox` until `vacation return` runs! (b) Switched laptop client after `vacation return` with un-flushed laptop-item mutations: `expected_epoch = E_vac` → `409 epoch_mismatch` → `bootstrap` from `E_return` (which HAS the laptop items) → `flushOutbox` applies them with zero loss! | Both wrong-order hazards eliminated structurally. |

---

## 6. Server-Wide Fetch Control (`§5.1`, `Q7`) & Connectivity Resilience (`V-4`)

### 6.1 Three-Mode `fetch_mode` Contract (`FR-VAC-04`)

| `app_settings.fetch_mode` | Default On | Background Scheduler (`poll_feed`) | Outbound Worker Stages (`poll_feed`, `extract_content`, `mini_research`, `fetch_audio`) | Explicit User Outbound Actions (`Fetch now`, `Poll now`, `Dig Deeper`, `Transcribe`, `Add/Discover feed`) | Local Stages (`cluster_item`, `enrich_*`, `refresh_digest_coverage`, `transcribe_audio` [cached], `ground_digest_transcript`, `expire_items`, `retention_cleanup`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`auto`** | Home server | Dispatches due feeds (after connectivity check) | Claims all ready outbound jobs | Allowed (connectivity-checked) | Runs normally |
| **`manual`** | **Vacation server (`Q7`)** | **Paused** (dispatches `0` `poll_feed` jobs) | Claims **only** jobs belonging to an active unexpired `fetch_wave_id` or recent explicit `fetch_interactive` action (`<= 15 min`) | Allowed (connectivity-checked; `"Fetch now"` opens a 30-min wave) | Runs normally |
| **`off`** | Operator choice | **Paused** (dispatches `0` `poll_feed` jobs) | **Hard stop** — claims `0` outbound jobs (even if wave/interactive flag set) | **Rejected** with HTTP `409` (`error_code = "fetch_mode_off"`) *(except `Transcribe` when publisher transcript or cached audio already exists locally)* | Runs normally |

**Key invariants:**
1. **Persistence across restarts (`§5.1`)**: `fetch_mode` lives in `app_settings` in PostgreSQL, so container restarts or laptop reboots never silently resume automatic polling.
2. **All outbound internet traffic covered (`§5.1`)**: Define a single authoritative constant `OUTBOUND_FETCH_JOB_TYPES = ("poll_feed", "extract_content", "mini_research", "fetch_audio")` shared by `jobs/queue.py`, `worker/runner.py`, and `worker/scheduler.py`. Local LLM, embedding, clustering, cached audio transcription, expiration, and reading never block on `fetch_mode`.
3. **Time-bounded manual fetch waves & no stale resume (`C12`)**:
   - **`POST /api/v1/system/fetch-now`** (authenticated; also CLI `smartrss worker fetch-now`):
     1. Rejects with `503 server_frozen` if frozen; rejects with `409 fetch_mode_off` if `fetch_mode == 'off'`.
     2. Runs `connectivity_checker.check(force=True)` (`V-4`). If `no_internet` or `captive_portal`, updates `app_settings.last_fetch_outcome` + `last_fetch_error` (emitting `app_settings` sync event), increments **zero** feed errors, and returns HTTP `200`:
        `{"status": "no_internet" | "captive_portal", "enqueued_polls": 0, "resumed_extractions": 0, "wave_id": null, "detail": "<sanitized reason>"}`.
     3. Otherwise generates `wave_id = uuid4()`, sets `app_settings.active_fetch_wave_id = wave_id`, `active_fetch_wave_expires_at = now() + INTERVAL '30 minutes'`, `last_fetch_at = now()`, `last_fetch_outcome = 'ok'`, `last_fetch_error = NULL` (emitting `app_settings` sync event), and inside the same transaction:
        - Enqueues/bumps `poll_feed` (priority `20`, `payload = {"fetch_wave_id": str(wave_id)}`) for all feeds where `status IN ('active', 'muted') AND health_state != 'gone'` (merging `fetch_wave_id` on `ON CONFLICT DO UPDATE` if a poll is already queued).
        - Re-stamps `payload = payload || jsonb_build_object('fetch_wave_id', :wave_id)` on any previously interrupted `status = 'queued'` `extract_content` and automated (`trigger_reason != 'user_request'`) `mini_research` rows so items from an earlier interrupted wave finish extracting cleanly without stranding (`C12`).
     4. Returns HTTP `200`: `{"status": "started", "wave_id": "<uuid>", "enqueued_polls": N, "resumed_extractions": M, "expires_at": "<iso>"}`.
   - **Wave propagation**: When `poll_feed` runs with `fetch_wave_id`, it copies `fetch_wave_id` into chained `extract_content` (and `cluster_item`) job payloads; `extract_content` copies it into `cluster_item`; `cluster_item` copies it into automated `mini_research` payloads.
   - **Wave invalidation**: `active_fetch_wave_id` is immediately cleared to `NULL` on: (a) worker startup (so rebooting/restarting containers never resumes a pre-shutdown wave on new Wi-Fi), (b) detected laptop sleep/resume jump (`§7`), (c) mid-wave connectivity outage (`§6.2`), or (d) switching `fetch_mode` to `'off'`.
   - **`last_fetch_at` updates**: Updated immediately on every `"Fetch now"` and on any transition to/from `no_internet` / `captive_portal`; during `'auto'` background polling, updated on successful `poll_feed` completion throttled to at most once every 5 minutes (`now() - last_fetch_at >= INTERVAL '5 minutes'`) to avoid noisy `sync_changes` churn while keeping the timestamp fresh.
   - **`worker run-once` interaction**: Respects `fetch_mode` unless `--ignore-fetch-mode` is passed (for manual CLI runs): when `fetch_mode == 'off'` (or `'manual'` with no active wave), skips outbound stages and drains any pending local LLM/maintenance work cleanly! `smartrss worker fetch-now` opens a wave (and optionally drains it with `--wait`).

### 6.2 Connectivity Pre-Check & Captive-Portal Detection (`V-4`, `FR-VAC-05`)

New critical module **`backend/src/smartrss/security/connectivity.py`** (`>= 90%` coverage gate):

1. **Level-1 Configuration (`config.py`, `.env.example`)**:
   - `CONNECTIVITY_CHECK_ENABLED: bool = True`
   - `CONNECTIVITY_PROBE_URLS: str = "https://cp.cloudflare.com/generate_204,https://connectivitycheck.gstatic.com/generate_204"` (validated: `http://` or `https://` only, no credentials/fragments, `<= 5` URLs, `S4`).
   - `CONNECTIVITY_PROBE_TIMEOUT_SECONDS: float = 5.0` (range `1.0..15.0`).
   - `CONNECTIVITY_ONLINE_CACHE_SECONDS: float = 15.0` (range `0.0..300.0`).
2. **Strict `SafeHttpClient` Compliance (`S2`, [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md))**:
   - `ConnectivityChecker` uses the worker's/API's existing `SafeHttpClient` (`follow_redirects=False`, `max_bytes=4096`, `timeout=CONNECTIVITY_PROBE_TIMEOUT_SECONDS`) — never raw `httpx`/`urllib`.
   - SSRF DNS validation runs on every probe; if a captive portal's DNS hijacks `cp.cloudflare.com` to a private IP (`192.168.x.x`, `10.x.x.x`, `172.16.x.x`), `SafeHttpClient` raises `SSRFBlockedError` — which `ConnectivityChecker` classifies specifically as **`captive_portal`** (DNS hijacked to private IP) rather than blaming feeds!
3. **Probe Classification Rules**:
   - Try each configured URL in order; stop at the first **`online`** hit:
     - HTTP `204` (or `200` with empty body) and no `Location` header → **`online`**.
     - HTTP `301`/`302`/`303`/`307`/`308` (redirect) OR HTTP `200` with non-empty HTML/unexpected body OR `SSRFBlockedError` (private-IP DNS hijack) OR TLS verification error (`ssl.SSLCertVerificationError` inside `SSRFConnectionError`) → record **`captive_portal`** candidate (continue trying second URL only if not already captive-portal on both; if both fail and at least one signaled captive portal, report **`captive_portal`**).
     - DNS failure / TCP connect error / timeout (`SSRFConnectionError`, `SafeHttpTimeoutError`) → try next probe URL.
   - If ALL configured URLs fail: return `ConnectivityResult(status="captive_portal" | "no_internet", reason="<sanitized <= 200 chars>", checked_at=...)`.
   - Using two independent providers (Cloudflare + Google) eliminates single-provider false positives (`L7`/`L10`).
4. **Backoff & Caching**:
   - When `online`: cached for `CONNECTIVITY_ONLINE_CACHE_SECONDS` (15 s) so polling 25 feeds in one wave executes only 1–2 probes, not 25.
   - When `no_internet` / `captive_portal`: process-local backoff `30 → 60 → 120 → 300 s` (same pattern as `LLMCircuitBreaker`); reset immediately by `"Fetch now"` (`force=True`) or detected host wake (`§7`).
   - Records `app_settings.network_unavailable_since` / `network_last_error` (worker-owned internal columns, zero `sync_changes`) when opening, and clears them when `online` returns.
5. **Mid-Wave Network Drop & Captive-Portal Protection (`V-4`, `L9`)**:
   - **Pre-dispatch (`worker/scheduler.py`)**: Before dispatching due `poll_feed` jobs in `'auto'` mode, run `connectivity_checker.check()`. If not `online`, skip `poll_feed` dispatch completely (zero failed jobs, zero feed error bumps).
   - **In `poll_feed.py`**: On `SSRFConnectionError`, `SafeHttpTimeoutError`, or malformed-XML `ValueError` on an `http://` feed (captive-portal HTML response), call `await connectivity_checker.check(force=True)` **before** touching `feed.consecutive_errors`, `feed.health_state`, or `feed.next_fetch_at`:
     - If `online`: the network is fine and this specific feed failed → run existing error/backoff accounting unchanged!
     - If `no_internet` or `captive_portal`:
       - **Zero** mutation to `feed.consecutive_errors`, `feed.health_state`, `feed.next_fetch_at`, `feed.title`, `feed.feed_url`, `etag`, or `last_modified`.
       - Record `stage_metrics(status='skipped')` (not `'failed'`).
       - Release job via `release_job_without_attempt(..., run_after=now() + backoff)` (`L9`: prevents head-of-queue spin in `'auto'` mode!).
       - If `fetch_mode == 'manual'`, clear `app_settings.active_fetch_wave_id = NULL` and update `last_fetch_outcome = result.status`, `last_fetch_error = result.reason`.
   - **In `extract_content.py`, `mini_research.py`, `fetch_audio.py`**: On `SSRFConnectionError` or `SafeHttpTimeoutError`, run the same forced connectivity check; if `no_internet` / `captive_portal`, release without consuming an attempt (`release_job_without_attempt` + backoff) and preserve existing `extraction_status` / `transcript_status` / prior `ok` `research_sources` (`D9`).

---

## 7. Laptop Sleep / Suspend-Resume Resilience (`NFR-OPS-05`)

Linux suspend pauses `CLOCK_MONOTONIC` (`time.monotonic()`) while `CLOCK_REALTIME` (`datetime.now(UTC)` and PostgreSQL `now()`) jumps forward by the sleep duration. Without explicit handling, `httpcore`'s monotonic keepalive timer reuses dead NAT-dropped sockets (`L11`), cached `"online"` connectivity probes stay stale on a new network, pre-sleep manual fetch waves could resume on metered Wi-Fi, and pre-sleep `pipeline_runs` windows show multi-hour inflated durations.

### 7.1 `SleepResumeMonitor` (`backend/src/smartrss/worker/sleep_monitor.py`)
Lightweight coordinator instantiated once in `run_worker_daemon()` (injectable wall & monotonic clocks for deterministic unit/integration testing):
- Tracks `(last_wall_utc, last_mono, sleep_epoch: int)`.
- Checked on every daemon supervisor tick (every `min(5.0, poll_interval_seconds)` s) and before outbound I/O dispatch:
  ```python
  wall_delta = (now_wall - last_wall).total_seconds()
  mono_delta = now_mono - last_mono
  jump_seconds = wall_delta - mono_delta
  ```
- Whenever `jump_seconds >= SLEEP_JUMP_THRESHOLD_SECONDS` (`30.0` s):
  1. Increment `sleep_epoch += 1` and log `host_sleep_resume_detected` (`jump_seconds`, `sleep_epoch`).
  2. **Recycle HTTP connection pools (`L11`)**: Call `await http_client.reset_pools()` (closes and recreates `SafeHttpClient`'s underlying `httpx.AsyncClient` / `httpcore.AsyncConnectionPool` so dead post-sleep sockets are never reused despite paused `CLOCK_MONOTONIC`), and recycle `llm_adapter` HTTP client idle connections. *(PostgreSQL already has `pool_pre_ping=True` in `db/engine.py`.)*
  3. **Invalidate connectivity cache**: Call `connectivity_checker.invalidate()` so the next outbound check probes the post-wake network fresh.
  4. **Cancel pre-sleep manual fetch wave (`§5.1`)**: If `app_settings.fetch_mode == 'manual'` and `active_fetch_wave_id IS NOT NULL`, clear `active_fetch_wave_id = NULL`, `active_fetch_wave_expires_at = NULL` so a pre-sleep wave never silently resumes on unexpected Wi-Fi after wake.
  5. **Cap pre-sleep `pipeline_runs` window duration (`DW-01`)**: In `_run_window_loop`, when `now >= window.window_end` AND `sleep_monitor.sleep_epoch` advanced during the window, set `snapshot_finished_at = window.window_end` (clamped `>= window.window_started_at`) and add `"host_sleep"` to `window.notes` so the pre-sleep window records its true pre-sleep window boundary rather than a 10-hour duration.
  6. **Preserve attempts on sleep-interrupted in-flight jobs**: Each I/O and LLM job captures `start_sleep_epoch = sleep_monitor.sleep_epoch` before executing. If the job hits a connection/timeout/lease-lost error AND `sleep_monitor.sleep_epoch > start_sleep_epoch`:
     - If the lease is still held: call `release_job_without_attempt()` (zero `attempts` consumed, zero feed `consecutive_errors` bump).
     - If the reaper already reaped the expired lease on wake: `lease_lost` aborts cleanly without double-counting, and when the reaper detects `sleep_monitor.sleep_epoch` advanced within the last 15 s, reaped jobs owned by **this** daemon's `worker_prefix` are requeued with `attempts = GREATEST(0, attempts - 1)` (never falsely dead-lettering a job solely because the laptop lid was closed!).

---

## 8. Per-Machine Settings Preservation (`V-5`, `FR-VAC-06`)

`app_settings.llm_chat_model`, `app_settings.llm_num_ctx`, and `app_settings.fetch_mode` live in PostgreSQL and therefore travel inside `pg_dump`.

### 8.1 Departure (`freeze` on Home → `activate-vacation` on Laptop)
1. **`smartrss handoff freeze` (Home)**:
   - Reads `app_settings` (`llm_chat_model`, `llm_num_ctx`, `fetch_mode`) and stores them verbatim in `handoff_events.saved_home_settings` (JSONB).
   - Records home's normalized `LLM_EMBED_MODEL` (`normalize_ollama_model_tag(settings.llm_embed_model)`) in `handoff_events.embed_model` and the departure manifest.
   - Leaves home's `app_settings` untouched (so if home later reclaims, home's settings are intact without needing any restore).
2. **`smartrss handoff activate-vacation` (Laptop)**:
   - Verifies laptop's normalized `LLM_EMBED_MODEL` equals `handoff_events.embed_model` (refuses with `EX_CONFIG = 78` if mismatched, preventing mixed `pgvector` spaces).
   - Clears `app_settings.llm_chat_model = NULL` and `app_settings.llm_num_ctx = NULL` (so the laptop inherits its own `.env` `LLM_CHAT_MODEL=gemma4:26b` and `LLM_NUM_CTX=8192`!), unless optional `--chat-model` / `--num-ctx` are passed and pass live `1k` validation against the laptop's Ollama runtime.
   - Sets `app_settings.fetch_mode = 'manual'` (`Q7`, overridable via `--fetch-mode auto|manual|off`), clears `active_fetch_wave_id`, `active_fetch_wave_expires_at`, `llm_unavailable_since`, `embed_unavailable_since`, `transcriber_unavailable_since`, `network_unavailable_since`.
   - Auto-pauses any `model_ab_trials` row with `status = 'active'`, setting `status = 'paused'`, `pause_reason = 'vacation_handoff'` (prevents the 32 GiB laptop from running 96 GiB shadow candidate trials).
   - Appends one `llm_config_audit` row with `actor_type = 'cli'`, `action = 'vacation_activate'`, recording `prev_*` (home's) and `new_*` (laptop's effective) model/ctx.
   - Rotates `sync_state.instance_epoch = uuid4()`, sets `server_role = 'active'`, `server_mode = 'vacation'`, `frozen_at = NULL`, `frozen_at_seq = NULL`, updates `handoff_events.status = 'active_vacation'`, `activated_vacation_at = now()`, and emits `SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")`.

### 8.2 Return (`activate-home` on Home)
- Receives `saved_home_settings` read from home's **pre-return frozen database** (passed via env var `SMARTRSS_SAVED_HOME_SETTINGS`, cross-checked against the `handoff_events.saved_home_settings` row in the restored DB).
- Restores `app_settings.llm_chat_model`, `app_settings.llm_num_ctx`, and `app_settings.fetch_mode` to home's exact saved values.
- Clears `active_fetch_wave_id`, `active_fetch_wave_expires_at`, and transient `*_unavailable_since` timestamps.
- Appends one `llm_config_audit` row with `actor_type = 'cli'`, `action = 'vacation_return'`.
- **Revert-history boundary (`1k` amendment)**: In `llm/config_service.py` (`get_llm_config_state` and `revert_llm_config_change`), inspect the latest `llm_config_audit` row with `action IN ('set', 'revert', 'vacation_activate', 'vacation_return')`; enable `"Revert to previous"` (`can_revert = True`) **only** if that latest row has `action IN ('set', 'revert')`. This guarantees clicking `"Revert to previous"` on home after a trip can never revert to a model chosen on the laptop (or vice versa).
- Note on vacation enrichments: every `item_enrichments` row already records `model_name` and `num_ctx` (`1k`), so items enriched by `gemma4:26b` during the trip remain identifiable and optionally re-enrichable on home via Settings → Model → "Re-enrich unread" (`FR-MOD-05`).

---

## 9. Loopback Binding (`V-3`), Version/Schema Gate (`V-6`) & Dump Security Hygiene (`V-7`)

### 9.1 Loopback Binding (`V-3`, `NFR-SEC-07`)
- **`docker-compose.yml`**:
  ```yaml
  web:
    ...
    ports:
      - "${LAN_BIND_ADDR:-0.0.0.0}:${LAN_PORT:-8080}:80"
  ```
- **`.env.example` & `backend/src/smartrss/config.py`**:
  - Add `LAN_BIND_ADDR=0.0.0.0` (default preserves exact existing home behavior).
  - Validate `lan_bind_addr` via `ipaddress.ip_address(...)` (bare IPv4 or IPv6 literal only; rejects hostnames, ports, whitespace).
- **`scripts/_render_env.py` & `scripts/setup-server.sh`**:
  - Add `--lan-bind-addr <ip>` and `--vacation` preset flag (which sets `LAN_BIND_ADDR=127.0.0.1`, loopback-only `ALLOWED_HOSTS=localhost,localhost:<port>,127.0.0.1,127.0.0.1:<port>`, and loopback-only `CORS_ALLOW_ORIGINS=http://localhost:<port>,http://localhost:4180`).
  - Reject `--vacation` combined with a non-loopback `--lan-bind-addr`.
- **Enforcement on vacation activation & `doctor`**:
  - `scripts/vacation.sh activate` **refuses** to start if `LAN_BIND_ADDR` in `.env` is not a loopback address (`127.0.0.1` or `::1`), and after `docker compose up -d --wait` verifies `docker compose port web 80` reports `127.0.0.1:<port>` (or `[::1]:<port>`), aborting if bound to `0.0.0.0` or `::`!
  - `scripts/doctor.sh` checks: (1) when `server_mode == 'vacation'`, `web`'s published host IP MUST be loopback (`FAIL` otherwise); (2) best-effort warning if host Ollama is listening on `0.0.0.0` (`NFR-SEC-04`).

### 9.2 Handoff Manifest & Version/Schema Parity (`V-6`, `NFR-OPS-05`)
Every `freeze` + dump produces two sibling mode-`0600` files in `SMARTRSS_HANDOFF_DIR` (default `./handoffs`, mode `0700`, added to `.gitignore`):
- `smartrss-handoff-<handoff_id>-<direction>.dump` (compressed custom-format `pg_dump -Fc`)
- `smartrss-handoff-<handoff_id>-<direction>.manifest.json`:
  ```json
  {
    "schema_format": 1,
    "direction": "leave",
    "handoff_id": "a7f3c9d0-...",
    "smartrss_version": "1.1.0",
    "alembic_head": "0013_vacation_mode_step1",
    "source_mode": "home",
    "source_host": "loveland",
    "frozen_at": "2027-01-10T14:00:00+00:00",
    "frozen_at_seq": 42150,
    "instance_epoch": "1c2d3e4f-...",
    "embed_model": "nomic-embed-text:latest",
    "dump_sha256": "<64 lowercase hex>",
    "dump_bytes": 18432112
  }
  ```
**Mandatory pre-restore checks on both `leave` (laptop) and `return` (home)**:
1. `schema_format == 1`, expected `direction` (`"leave"` on laptop, `"return"` on home), valid UUID `handoff_id`.
2. Actual `.dump` file size equals `dump_bytes` and computed SHA-256 equals `dump_sha256`, and `pg_restore --list` succeeds.
3. Exact release match: `manifest.smartrss_version == target smartrss.__version__` (`V-6`).
4. Exact schema match: `manifest.alembic_head == target alembic head` (`V-6`).
5. Normalized `manifest.embed_model == normalize_ollama_model_tag(target LLM_EMBED_MODEL)`.
6. If any check fails: refuse immediately with actionable message naming both sides' values — **zero** changes made to the target database!

### 9.3 Dump Security Hygiene (`V-7`, `NFR-SEC-07`)
- `umask 077`, directory `chmod 700`, files `chmod 600` (written to `.tmp` then atomically renamed, same pattern as `backup.sh`).
- Zero secrets in command-line arguments (`S3`): DB URLs passed strictly via `-e SMARTRSS_TARGET_DATABASE_URL` + `--database-url-env SMARTRSS_TARGET_DATABASE_URL` (matching `scripts/restore-drill.sh`).
- Transfer between home and laptop uses user-initiated `scp` / `rsync` over SSH on the home LAN (or encrypted USB), never unauthenticated HTTP.
- **Disk encryption guidance**: `scripts/vacation.sh activate` prints a clear security note recommending full-disk encryption (LUKS) on the laptop because the DB contains the full reading history and hashed device tokens, and runs a best-effort non-fatal check (`lsblk -no TYPE` for `crypt` on `/` or Docker root) printing a warning if encryption is not detected.
- **Automatic dump deletion (`V-7`)**:
  - After `vacation.sh activate` succeeds and health check passes on the laptop, it automatically removes the imported `*-leave.{dump,manifest.json}` files on the laptop (and reminds the user / removes on home if run over SSH).
  - After `vacation.sh return` succeeds and home health check passes, it automatically removes the imported `*-return.{dump,manifest.json}` files on home (and reminds/cleans the laptop's copy).
  - `make doctor` warns if any `smartrss-handoff-*.dump` files remain in `SMARTRSS_HANDOFF_DIR` (`./handoffs`).

---

## 10. Handoff, Return, Reclaim & Interrupted-Return CLI & Scripts

Split cleanly into **in-DB Python CLI primitives** (`backend/src/smartrss/handoff/service.py` + `smartrss handoff ...` in `cli.py`, fully testable against real PG16 without Docker) and a **host orchestration script** (`scripts/vacation.sh` + `Makefile` targets) following `T10` rules.

### 10.1 In-DB CLI (`smartrss handoff ...`)

| Command | Behavior |
| :--- | :--- |
| `smartrss handoff status [--json]` | Prints `server_role`, `server_mode`, `handoff_id`, `current_seq`, `frozen_at`, `frozen_at_seq`, `instance_epoch`, `fetch_mode`, `last_fetch_at`, `running_jobs_count`, and latest `handoff_events` row. |
| `smartrss handoff freeze [--target-host <label>] [--source-host <label>] [--allow-running-jobs]` | Acquires `LOCK_SCHEDULER`, `LOCK_RUN_ONCE`, `LOCK_LLM_SLOT`, then `sync_state FOR UPDATE`. Refuses if already `frozen` or if any `jobs` have `status = 'running'` (unless `--allow-running-jobs`, though host script stops `worker` first). For `home`: generates new `handoff_id`, snapshots `saved_home_settings` (`llm_chat_model`, `llm_num_ctx`, `fetch_mode`) + `embed_model` + version/head into `handoff_events (status='frozen_out')`, sets `server_role='frozen'`, `frozen_at=now()`, `frozen_at_seq=current_seq`. For `vacation`: verifies existing `handoff_id`, updates `handoff_events (status='frozen_return', return_seq=current_seq)`, sets `server_role='frozen'`, `frozen_at=now()`, `frozen_at_seq=current_seq`. Prints JSON metadata for manifest creation. |
| `smartrss handoff activate-vacation --handoff-id <uuid> --embed-model <m> [--fetch-mode manual\|auto\|off] [--database-url-env VAR]` | Validates DB is `frozen` with matching `handoff_id` and `embed_model`; clears `llm_chat_model`/`llm_num_ctx` to `NULL` (writes `llm_config_audit` `'vacation_activate'`); sets `fetch_mode` (default `manual`); pauses active `model_ab_trials`; rotates `instance_epoch`; sets `server_role='active'`, `server_mode='vacation'`, `frozen_at=NULL`, `frozen_at_seq=NULL`; updates `handoff_events (status='active_vacation')`. |
| `smartrss handoff verify-return --handoff-id <uuid> [--json]` | Read-only check against home's live frozen DB: asserts `server_role == 'frozen'`, `server_mode == 'home'`, `handoff_id == <uuid>`, `current_seq == frozen_at_seq`, and `handoff_events.status == 'frozen_out'`. Outputs `saved_home_settings` JSON on stdout (no secrets) for `activate-home`. |
| `smartrss handoff activate-home --handoff-id <uuid> --expected-seq <N> --saved-settings-env VAR [--database-url-env VAR]` | Runs against the newly restored staging DB (`smartrss_return_<H8>`) **before** DB swap: verifies staging DB has `server_role == 'frozen'`, `server_mode == 'vacation'`, `handoff_id == <uuid>`, `current_seq == <N>`; restores home's `saved_home_settings` (`llm_chat_model`, `llm_num_ctx`, `fetch_mode`, writes `llm_config_audit` `'vacation_return'`); rotates `instance_epoch`; sets `server_role='active'`, `server_mode='home'`, `handoff_id=NULL`, `frozen_at=NULL`, `frozen_at_seq=NULL`; updates `handoff_events (status='returned', returned_at=now(), return_seq=<N>)`. |
| `smartrss handoff reclaim --confirm-loss [--notes <reason>]` | Emergency reclaim on home when laptop is lost/broken: requires `--confirm-loss`, verifies `server_role == 'frozen'` and `server_mode == 'home'`, marks `handoff_events.status = 'reclaimed'`, `reclaimed_at = now()`, sets `server_role = 'active'`, `handoff_id = NULL`, `frozen_at = NULL`, `frozen_at_seq = NULL` (keeps existing `instance_epoch` & pre-trip history so home clients resume without re-bootstrap). Any later `verify-return` for the reclaimed `handoff_id` is refused loudly! |
| `smartrss handoff history [--limit 10]` | Lists recent `handoff_events` rows. |

### 10.2 Host Script (`scripts/vacation.sh`) & Atomic Return / Interruption Recovery

Host commands (wrapped by `Makefile` targets `vacation-leave`, `vacation-activate`, `vacation-freeze-return`, `vacation-return`, `vacation-reclaim`, `vacation-rollback`, `vacation-cleanup-rollback`):

1. **Departure on Home (`scripts/vacation.sh leave [--target-host colombo]`)**:
   - Prints a reminder to sync the laptop client (`0 queued`) and shows each paired device's `last_seen_at`.
   - Runs `docker compose stop worker` (clean 40 s grace drain).
   - Calls `docker compose exec -T api smartrss handoff freeze --target-host ...`.
   - Runs `pg_dump -Fc` to `./handoffs/smartrss-handoff-<H>-leave.dump.tmp` (`mode 0600`), verifies `pg_restore --list`, computes SHA-256, atomically moves `.dump` and `.manifest.json` into place.
   - Leaves `db`, `api`, `web` running in frozen read-only mode (`Q2`, `Q8`).
2. **Activation on Laptop (`scripts/vacation.sh activate <manifest.json>`)**:
   - Checks `LAN_BIND_ADDR` in `.env` is loopback (`127.0.0.1` or `::1`, `V-3`) and warns if LUKS is not detected (`V-7`).
   - Validates manifest (SHA-256, exact `smartrss_version`, exact `alembic_head`, `embed_model`, `direction == 'leave'`, `V-6`).
   - Stops `api` and `worker`, restores dump into a fresh staging DB `smartrss_vac_stage_<H8>`, verifies `DRILL_TABLES` + `pgvector` (`T9`), runs `smartrss handoff activate-vacation` against the staging DB, swaps staging DB into `$POSTGRES_DB` (dropping any old local DB after explicit confirmation if non-empty), starts `db`/`api`/`worker`/`web`, verifies `GET /api/v1/health` reports `server_role == 'active'`, `server_mode == 'vacation'`, verifies `docker compose port web 80` is strictly `127.0.0.1:<port>` (`V-3`), deletes the imported dump & manifest (`V-7`), and prints the exact command to switch the laptop client runner (`SMARTRSS_API_ORIGIN=http://localhost:8080`).
3. **Freeze on Laptop (`scripts/vacation.sh freeze-return`)**:
   - Reminds user to sync the laptop client (`0 queued`).
   - Stops `worker`, runs `smartrss handoff freeze`, dumps + verifies + writes mode-`0600` `*-return.{dump,manifest.json}`.
4. **Atomic Return on Home (`scripts/vacation.sh return <manifest.json>`) — 5-Step Interrupted-Return-Safe Protocol**:

| Step | Action | State If Interrupted Here | Recovery on Re-running `vacation.sh return <manifest>` |
| :--- | :--- | :--- | :--- |
| **1. Pre-flight** | Validate manifest (`direction == 'return'`, SHA-256, exact version, Alembic head, embed model) + `smartrss handoff verify-return` on home's frozen `$POSTGRES_DB` (`handoff_id == H`, `current_seq == frozen_at_seq`). | Home `$POSTGRES_DB` untouched, still `frozen`. | Clean retry from Step 1. |
| **2. Restore staging** | Drop any stale `smartrss_return_<H8>`, `createdb smartrss_return_<H8>`, `pg_restore` dump into `smartrss_return_<H8>`, verify `alembic_version`, `DRILL_TABLES`, and `pgvector`. | Home `$POSTGRES_DB` untouched, still `frozen`. | Drops partial `smartrss_return_<H8>` and retries cleanly. |
| **3. Activate staging** | Run `smartrss handoff activate-home` against `smartrss_return_<H8>` (passing URL and saved settings strictly via env vars, `S3`). | Home `$POSTGRES_DB` STILL untouched, still `frozen`. | Drops partial `smartrss_return_<H8>` and retries cleanly. |
| **4. Atomic DB swap** | `docker compose stop api worker`; terminate connections; `ALTER DATABASE $POSTGRES_DB RENAME TO smartrss_pre_return_<H8>`; `ALTER DATABASE smartrss_return_<H8> RENAME TO $POSTGRES_DB`; `docker compose up -d --wait`. | If interrupted between the two `ALTER DATABASE` statements: `$POSTGRES_DB` does not exist while both `smartrss_pre_return_<H8>` and `smartrss_return_<H8>` exist! | **Recovery detector** checks DB catalog at start of `vacation.sh return`: if `$POSTGRES_DB` is absent and `smartrss_return_<H8>` + `smartrss_pre_return_<H8>` exist (and `smartrss_return_<H8>` has `handoff_events(H).status == 'returned'`), resumes directly at the second `ALTER DATABASE` + `docker compose up -d --wait`! If `$POSTGRES_DB` already has `handoff_events(H).status == 'returned'`, proceeds directly to Step 5! |
| **5. Verify & cleanup** | Verify `/api/v1/health` through `web` (`server_role == 'active'`, `server_mode == 'home'`). Delete `*-return.{dump,manifest.json}` (`V-7`). Keep `smartrss_pre_return_<H8>` inside PostgreSQL for rollback until operator runs `vacation.sh cleanup-rollback <H>`. | Return is already live and healthy. | Idempotent re-check + dump cleanup. |

- **Rollback (`scripts/vacation.sh rollback <handoff_id>`)**: Before `cleanup-rollback` is run, stops `api`/`worker`, swaps `$POSTGRES_DB` → `smartrss_aborted_return_<H8>` and `smartrss_pre_return_<H8>` → `$POSTGRES_DB` (restoring home to its exact pre-return frozen state), and restarts `api`/`web`.
- **Emergency Reclaim (`scripts/vacation.sh reclaim --confirm-loss`)**: Runs `smartrss handoff reclaim --confirm-loss`, starts `worker`, verifies `/api/v1/health` reports `server_role == 'active'`, `server_mode == 'home'`.

---

## 11. Client UI Specification (`FR-VAC-07`)

1. **`"Vacation server"` badge (`TopBar.tsx` & `SystemHealthView.tsx`)**:
   - Rendered (`data-testid="vacation-server-badge"`, sky/teal pill) next to the SmartRSS title in `TopBar` and on the version line in `SystemHealthView` whenever `serverMode === "vacation"` (paired with an active or frozen vacation server).
2. **`"Home server frozen (read-only)"` status & banner (`StatusPill.tsx`, `AlertStrip.tsx`)**:
   - `StatusPill`: displays `"Frozen (Read-Only)"` (`data-testid="status-pill"`) when `connectionState === "server_frozen"`.
   - `AlertStrip`: displays an amber informational banner (`data-testid="server-frozen-banner"`): *"Home server is frozen for a vacation handoff (read-only). You can keep reading — local changes are queued and will sync automatically when home resumes."*
3. **Fetch Control UI (`§5.1`, `Q7`)**:
   - **Settings → Fetching card** (online-only when `server_role === "active"`) & **System Health**:
     - Segmented control / radio for `fetch_mode`: **Automatic** (`auto`) | **Manual** (`manual`) | **Off** (`off`), calling `PATCH /api/v1/settings`.
     - Explicit **"Fetch now"** button (`data-testid="fetch-now-btn"`, disabled when `fetch_mode === "off"` or `!isOnline` or in-flight), calling `POST /api/v1/system/fetch-now`.
     - Displays `Last fetch: <relative time>` (from synced `app_settings.last_fetch_at`, or `"Never"`) and outcome pill (`"No internet"` / `"Captive portal detected"` with `last_fetch_error` tooltip when applicable).
   - **TopBar quick control (when `serverMode === "vacation"` OR `fetch_mode !== "auto"`)**:
     - Compact cluster (`data-testid="topbar-fetch-control"`) showing mode + last fetch age (`Manual · 2h ago` or `Fetching off`) and a 1-click **`Fetch now`** button (hidden in `off` mode), showing inline feedback toast/text if `"Fetch now"` returns `no_internet` or `captive_portal`. Keeps normal home `auto` mode uncluttered while giving 1-click control on trips!

---

## 12. Critical Modules & Coverage Gates (`T3`)

Add to `CRITICAL_MODULES` (`>= 90%` line + branch coverage) in `scripts/check-critical-coverage.py`:
- `src/smartrss/handoff/service.py` (freeze, activate-vacation, verify-return, activate-home, reclaim, manifest validation, per-machine settings save/restore)
- `src/smartrss/security/connectivity.py` (`ConnectivityChecker`, captive-portal & two-endpoint classification)
- `src/smartrss/worker/sleep_monitor.py` (`SleepResumeMonitor` wall-vs-monotonic jump detection & recovery actions)

Existing critical modules updated and kept `>= 90%`:
- Backend: `security/middleware.py`, `db/sync_log.py`, `jobs/queue.py`, `sync/service.py`, `worker/stages/poll_feed.py`, `worker/stages/extract_content.py`, `worker/stages/mini_research.py`, `worker/stages/fetch_audio.py`, `llm/config_service.py`
- Frontend (`CRITICAL_90` in `scripts/check-frontend-coverage.mjs`): `src/sync/engine.ts`, `src/sync/outbox.ts`, `src/sync/probe.ts`

---

## 13. Verification & Test Plan (`VM-T01`–`VM-T24`)

Every test-matrix row maps to at least one automated test run by `make check` or `make test-e2e` (`T2`). Real PostgreSQL 16 (`db-test`) is used for all DB/sync/handoff integration tests; HTTP/probe boundaries use deterministic fixtures raising real `httpcore` / `SafeHttpError` classes (`T7`).

### 13.1 Full Round-Trip, Reclaim & Interrupted-Return Tests *(Mandatory)*

| ID | Scenario | Layer | Key Assertions |
| :--- | :--- | :--- | :--- |
| **`VM-T01`** | **Full round-trip handoff → away → return** | Real-PG integration (2 isolated PG databases simulating `home` and `laptop` + real `pg_dump`/`pg_restore`) | Home seeds feeds, items, embeddings, clusters, feedback, saved settings (`qwen3.5`, `num_ctx=32768`, `fetch_mode='auto'`) + active `model_ab_trials`. Home freezes (`V-1`) → dumps + manifest → laptop validates manifest (`V-6`) → restores → activates vacation (`fetch_mode='manual'`, model/ctx `NULL`, trial paused, epoch rotated `E_vac`). While away, laptop runs `"Fetch now"` ingesting new items, enriches with `gemma4:26b`, marks reads/stars/feedback/notes, freezes for return → dumps + manifest → home verifies `handoff_id` & `current_seq == frozen_at_seq` → restores into `smartrss_return_<H8>` → verifies `DRILL_TABLES` + `pgvector` → activates home (`E_ret`, home's `qwen3.5`/`32768`/`auto` restored, `llm_config_audit` boundary recorded) → swaps DB keeping `smartrss_pre_return_<H8>` → all pre-trip + vacation items/enrichments/votes present, transfer dumps deleted (`V-7`). |
| **`VM-T02`** | **Emergency reclaim & stale-return refusal** | Real-PG integration | Home freezes (`H`) → laptop activates & diverges → home runs `handoff reclaim --confirm-loss` → home returns to `active` (`mode='home'`, `handoff_id=NULL`, `handoff_events.status='reclaimed'`, `instance_epoch` preserved, pre-trip data intact). Later attempting `verify-return` / `return` with the laptop's dump for `H` is **refused** loudly with zero change to home. |
| **`VM-T03`** | **Interrupted return recovery (every failure point) & rollback** | Real-PG integration + script test | Simulate interruption at: **(a)** pre-flight failure (corrupted SHA-256 or mismatched `handoff_id`); **(b)** failure mid-`pg_restore` into `smartrss_return_<H8>`; **(c)** failure after `activate-home` before DB swap; **(d)** interruption *between* the two `ALTER DATABASE` renames (`$POSTGRES_DB` missing while `smartrss_pre_return_<H8>` and `smartrss_return_<H8>` both exist). Verify in (a)–(c) home's live DB stays completely untouched and `frozen`, and re-running `return` succeeds cleanly in all four cases (a–d). Also test `vacation.sh rollback <H>` restoring `smartrss_pre_return_<H8>`. |

### 13.2 Sleep / Suspend-Resume & Offline / Bad-Network / Captive-Portal Tests *(Mandatory)*

| ID | Scenario | Layer | Key Assertions |
| :--- | :--- | :--- | :--- |
| **`VM-T04`** | **Laptop sleep / suspend-resume recovery** | Backend unit + real-PG daemon integration (injectable wall & monotonic clocks) | Daemon runs with active `SafeHttpClient` pool, cached `online` connectivity check, active `manual` fetch wave, open `scheduler_window` row, and in-flight jobs. Advance wall clock by `+6 h` while monotonic clock advances `+0.1 s`: verify `SleepResumeMonitor` fires `host_sleep_resume_detected`, recycles `SafeHttpClient` pools (`L11`), invalidates `ConnectivityChecker` cache, clears `active_fetch_wave_id` (so pre-sleep wave does NOT auto-resume on wake), caps pre-sleep `pipeline_runs` `finished_at` at `window_end` with `notes` containing `host_sleep`, and preserves attempts on sleep-interrupted in-flight jobs (zero false dead-letters, zero feed `consecutive_errors`). |
| **`VM-T05`** | **Offline startup, poor Wi-Fi & mid-wave network drop (`V-4`)** | Backend unit + real-PG worker integration | (a) Both probe URLs fail DNS/connect (`SSRFConnectionError`/`SafeHttpTimeoutError`): scheduler dispatches `0` `poll_feed` jobs; `"Fetch now"` returns `{status: "no_internet", enqueued_polls: 0}` and records `last_fetch_outcome='no_internet'`; `0` feed `consecutive_errors` bumped. (b) Mid-wave drop: connectivity starts `online`, feed #1 succeeds, Wi-Fi drops before feed #2 (`SSRFConnectionError` / timeout): forced connectivity re-check sees `no_internet` → feed #2's `consecutive_errors` stays `0`, `health_state` stays `'healthy'`, `next_fetch_at` not backed off, job released without consuming attempt (`L9`), `stage_metrics.status='skipped'`, manual wave cleared. (c) When Wi-Fi returns, next `"Fetch now"` or scheduled poll catches up immediately (no 24 h backoff delay). (d) Single-feed timeout while connectivity probe is `online` STILL increments `consecutive_errors` and backs off normally. (e) Single probe URL down while second probe URL returns `204` stays `online`. |
| **`VM-T06`** | **Captive portal interception (`V-4`)** | Backend unit + real-PG integration | Test all 3 captive-portal signals: (a) probe returns `302` redirect to hotel login page, (b) probe DNS hijacked to `192.168.1.1` (`SSRFBlockedError`), (c) probe returns `200 text/html` login page, plus (d) mid-wave HTTP feed returning portal HTML (`_parse_feed_bytes` malformed XML → forced connectivity check detects portal). Verify `last_fetch_outcome='captive_portal'`, `0` feed error bumps, feed title/URL untouched, zero SSRF leaks (`S2`). |
| **`VM-T07`** | **Outbound stage drop in `extract_content`, `mini_research`, `fetch_audio` (`V-4`)** | Real-PG integration | Mid-wave network loss during `extract_content`, `mini_research`, and `fetch_audio` releases jobs without consuming attempts and preserves `extraction_status`, prior `ok` `research_sources` (`D9`), and `transcript_status`. |

### 13.3 Read-Only Other Clients (`Q8`), Pre-Push Epoch Safety (`V-2`) & Role Guard (`V-1`)

| ID | Scenario | Layer | Key Assertions |
| :--- | :--- | :--- | :--- |
| **`VM-T08`** | **Other client read-only while frozen + post-return replay (`Q8`, `V-2`)** | Backend PG integration + Frontend Vitest (`engine.ts`/`outbox.ts`) | Other client synced at `(E_home, seq=100)`. Home freezes (`server_role='frozen'`). Client polls → enters `server_frozen` (zero errors, zero quarantine, zero `attempts` bump), can still pull deltas up to `frozen_at_seq` & search. User queues: `item_set_state` (read), `item_set_starred`, scoped `item_mark_bulk_read` (`scope='feed'`, `epoch=E_home`, `captured_item_ids=[D, E]`), `item_feedback`, `feed_instruction_add`, and `feed_set_field`. Home returns with `E_ret` (including new vacation articles `F, G` and laptop edits). Client reconnects → sends `expected_epoch=E_home` → server returns `409 epoch_mismatch` (zero drops) → client runs `prepareOutboxForRestore` (rewriting scoped bulk read to `scope='items'` `[D, E]`) + `bootstrap (E_ret)` + `flushOutbox (expected_epoch=E_ret)` → LWW merges cleanly, new articles `F, G` remain `unread`, zero mutations lost! |
| **`VM-T09`** | **Wrong-order laptop client switch (`V-2`)** | Frontend Vitest + Backend PG integration | (a) Laptop client has un-flushed mutation for laptop-only item `F`, switches to still-frozen home → `503 server_frozen` preserves outbox intact (no `entity_not_found`). (b) Home runs return (`E_ret`, containing `F`) → client hits `409 epoch_mismatch` → bootstraps → flushes `F` cleanly! (c) Home reclaims instead (`E_home`, no `F`) → client hits `409` → bootstraps → pre-trip mutations apply, `F` cleanly rolls back with toast. |
| **`VM-T10`** | **V-1 freeze enforcement & write serialization (`C1`, `C10`, `T6`)** | Real-PG concurrency integration | Barrier-forced overlap between in-flight `SyncLogWriter.record()` and `handoff freeze` (retries disabled): write either commits with `seq <= frozen_at_seq` or aborts with `ServerFrozenError` (`503 server_frozen`); `current_seq == frozen_at_seq` holds strictly. Test ALL write surfaces while frozen: every API `POST`/`PUT`/`PATCH`/`DELETE` returns `503 server_frozen`, `GET` auth skips `devices.last_seen_at` update (`C6`), `claim_next_job` returns `None`, `run_scheduler_tick` enqueues `0`, `run_worker_once` exits `0` (`skipped_frozen`) with `0` `pipeline_runs` rows, `_run_window_loop` inserts `0` rows, CLI write commands exit `75`. |

### 13.4 Fetch Control (`§5.1`), Per-Machine Settings (`V-5`), Security (`V-3`/`V-6`/`V-7`) & UI

| ID | Scenario | Layer | Key Assertions |
| :--- | :--- | :--- | :--- |
| **`VM-T11`** | **`fetch_mode` gating matrix (`auto` / `manual` / `off`, `§5.1`, `Q7`)** | Real-PG integration | Verify `manual` blocks background `poll_feed` and unauthorized outbound jobs while allowing `"Fetch now"` wave propagation (`poll_feed → extract_content → cluster_item → mini_research`) and local LLM/embedding/expiration stages; verify `off` hard-blocks all 4 `OUTBOUND_FETCH_JOB_TYPES` and rejects `POST /system/fetch-now` with `409 fetch_mode_off` while local LLM enrichment continues; verify `fetch_mode` survives restart; verify interrupted-wave `extract_content` rows resume on the next `"Fetch now"` (`C12`). |
| **`VM-T12`** | **Per-machine settings & `llm_config_audit` revert boundary (`V-5`)** | Real-PG integration | Home with `llm_chat_model='qwen3.5'`, `llm_num_ctx=32768`, `fetch_mode='auto'` and active `model_ab_trials` → laptop activates with `NULL`/`NULL`/`manual` (inheriting laptop `.env` `gemma4:26b`/`8192`) and trial paused (`vacation_handoff`). User changes laptop model in Settings (`set` audit row). On return home, `qwen3.5`/`32768`/`auto` are restored, `vacation_return` audit row written, and `get_llm_config_state().can_revert` is `False` (never reverts across machines to laptop's model). |
| **`VM-T13`** | **Loopback binding validation & enforcement (`V-3`)** | Unit + shell script tests (`T10`) | `Settings` & `_render_env.py` accept valid IPv4/IPv6 `LAN_BIND_ADDR`, reject invalid strings/ports; `setup-server.sh --vacation` sets `127.0.0.1` + loopback `ALLOWED_HOSTS`/`CORS_ALLOW_ORIGINS` and rejects non-loopback; `vacation.sh activate` refuses non-loopback `.env` and fails if `docker compose port web 80` reports `0.0.0.0`. |
| **`VM-T14`** | **Version, Alembic head, checksum & embed-model parity (`V-6`)** | Unit + integration | Refuses leave/return manifest on: version mismatch (`1.1.0` vs `1.1.1` or `1.2.0`), Alembic head mismatch, SHA-256 mismatch, wrong `direction`, or `LLM_EMBED_MODEL` mismatch; zero mutation to target DB. |
| **`VM-T15`** | **Dump security hygiene & auto-cleanup (`V-7`, `S3`)** | Shell script tests | Verifies `./handoffs` created `0700`, `.dump`/`.manifest.json` created `0600`, zero DB URL/password in `ps`/argv (`S3`), automatic dump removal on verified activate/return, and `doctor.sh` warning on leftover dumps. |
| **`VM-T16`** | **Restore drill & migration `0013` reversibility (`T9`)** | Real-PG integration + `restore-drill.sh` test | `alembic upgrade head` → `downgrade 0012` → `upgrade head` clean; `restore-drill.sh` verifies `handoff_events` non-empty restoration and fails loudly if `handoff_events` is emptied. |
| **`VM-T17`** | **Client UI: Vacation badge, Frozen banner & Fetch controls (`FR-VAC-07`)** | Frontend Vitest + Playwright E2E | Verifies `"Vacation server"` badge in TopBar & System Health, `"Frozen (Read-Only)"` pill + banner with online-only controls disabled and offline actions still queueing, TopBar + Settings `fetch_mode` / `"Fetch now"` / `last_fetch_at` / `"No internet"` display, and full Playwright E2E flow: frozen home → read & queue changes → home returns with new epoch → automatic recovery & zero lost mutations. |

---

## 14. Review Checklist Self-Check & Open Questions

### 14.1 Self-Check Against `docs/review-checklist.md`
- **Security (`S1`–`S6`)**: Connectivity probe routes strictly through `SafeHttpClient` (`S2`), probe URLs and `LAN_BIND_ADDR` validated (`S4`), zero secrets in argv/manifests (`S3`), `/api/v1/health` body stays tiny (`S6`).
- **Concurrency (`C1`–`C13`)**: `freeze` serialized against synced writes via `sync_state FOR UPDATE` (`C1`, `C10`); `GET` auth touch suppressed while frozen (`C6`); interrupted manual-wave `extract_content` rows re-stamped on next `"Fetch now"` (`C12`).
- **Long-running processes (`L1`–`L12`)**: Dual-endpoint connectivity probe prevents single-provider wedge (`L7`/`L10`); mid-wave offline releases jobs with backoff (`L9`); sleep/resume monitor recycles `SafeHttpClient` pools to fix `httpcore`'s paused monotonic keepalive (`L11`).
- **Database (`D1`–`D11`)**: `server_role` and `server_mode` split into distinct single-purpose columns (`D4`); `handoff_events` added to `restore-drill.sh` (`T9`); failed offline/captive-portal fetches preserve existing feed metadata and `ok` research sources (`D9`).
- **Browser client (`B1`–`B8`)**: `server_frozen` preserves `base ⊕ fold(outbox)` (`B1`); `409 epoch_mismatch` and `503 server_frozen` never quarantine or wedge `SyncEngine` (`B6`).

### 14.2 Questions for Design Review / Project Owner
1. **`VM-Q1` (Exact patch vs `MAJOR.MINOR` version parity on `V-6`)**: Investigation `V-6` says *"Require the same release on both machines at both handoffs."* This design enforces **exact `smartrss.__version__` (`MAJOR.MINOR.PATCH`) + exact `alembic_head` match** so both machines run the identical release on both leave and return (strictest & simplest, preventing subtle patch behavior drift). Confirm exact match is preferred over `MAJOR.MINOR` + `alembic_head` match.
2. **`VM-Q2` (Default connectivity probe URLs for `V-4`)**: This design defaults `CONNECTIVITY_PROBE_URLS` to two independent HTTPS `204` endpoints (`https://cp.cloudflare.com/generate_204,https://connectivitycheck.gstatic.com/generate_204`, configurable via `.env`). Confirm these defaults are acceptable.
3. **`VM-Q3` (Emergency reclaim `instance_epoch` retention)**: On emergency reclaim (laptop lost/broken), home's database history never moved (`current_seq == frozen_at_seq`), so this design **keeps** home's existing `instance_epoch` so other home clients seamlessly flush queued changes (including scoped bulk reads) without a full re-bootstrap, while any recovered laptop client already holds a different `instance_epoch` (`E_vac`) and still re-bootstraps cleanly. Confirm this is preferred over rotating `instance_epoch` on reclaim.
