# Component Design: Vacation Mode Step 1 — Server Handoff (Option A)

> **Status:** **Approved** *(design **Approved** by the project owner 2027-01-01; drafted 2027-01-01 from [Investigation: Vacation Mode](../investigations/2026-12-30-vacation-mode.md) owner decisions `Q1`–`Q8` and rehearsal §7.1–§7.3; design review findings [`VH-01`–`VH-16`](../reviews/2027-01-01-vacation-mode-step1-design-review.md), pass-1 follow-ups, pass-2 follow-ups `VH-04-F2`, `VH-09-F2`, `VH-01-F3`, and owner decisions `VM-Q1`–`VM-Q3` addressed; review **Verified** 2027-01-01 over 3 passes — no application code written yet)*
> **Requirements Covered:** `FR-VAC-01`–`FR-VAC-07`, `NFR-SEC-07`, `NFR-OPS-05` ([docs/requirements.md](../requirements.md) §4.11, §5, §6)
> **Amends (upon approval, in the implementation commit):** [`1a-backend-ingestion-and-security.md`](1a-backend-ingestion-and-security.md) (`LAN_BIND_ADDR`, `ServerRoleGuardMiddleware`, `fetch_mode` / `ConnectivityChecker`, sleep-resume pool reset, `smartrss handoff` CLI, default-deny CLI frozen guard, `restore-drill.sh` `DRILL_TABLES`); [`1b-sync-protocol-and-search.md`](1b-sync-protocol-and-search.md) (required `SyncPushRequest.expected_epoch`, `409 epoch_mismatch`, `503 server_frozen`, `server_role`/`server_mode` on sync/health DTOs); [`1c-client-ui-and-offline-shell.md`](1c-client-ui-and-offline-shell.md) (`server_frozen` state, pre-push `409` & bootstrap epoch-change recovery, `"Vacation server"` badge, role-aware frozen banner, Fetch mode / `"Fetch now"` UI); [`1k-model-catalog-and-settings.md`](1k-model-catalog-and-settings.md) (`llm_config_audit` vacation boundary); [`daemon-pipeline-run-windows.md`](daemon-pipeline-run-windows.md) (`server_frozen` idle suppression, pre-sleep window duration cap); [`client-server-version-display.md`](client-server-version-display.md) (`server_role`/`server_mode` parsing in `probe.ts`)
> **Related ADRs:** [ADR 0009](../decisions/0009-single-active-server-vacation-handoff.md) *(Accepted — single-active-server handoff)*, [ADR 0002](../decisions/0002-native-sync-api-and-detached-client-model.md), [ADR 0004](../decisions/0004-sync-watermark-aggregates-and-restore-epoch.md), [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md), [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md)
> **Review Record:** [`docs/reviews/2027-01-01-vacation-mode-step1-design-review.md`](../reviews/2027-01-01-vacation-mode-step1-design-review.md) (`VH-01`–`VH-16`, `VM-Q1`–`VM-Q3`)
> **Release Compatibility (`development-process.md` §4.4):** **Requires minor release (`v1.1`)** — adds Alembic migration `0013_vacation_mode_step1.py`, requires `expected_epoch` on `POST /api/v1/sync/push` (`409 epoch_mismatch`, `503 server_frozen`), adds new `app_settings` synced fields (`fetch_mode`, `last_fetch_*`), and adds `POST /api/v1/system/fetch-now`. *(Flag under `### Requires minor release` in `CHANGELOG.md` `## Unreleased` during implementation; all paired clients must be upgraded to `v1.1+` before departure, `VH-11`.)*

---

## 1. Problem, Scope & Owner Decisions

### 1.1 Problem
SmartRSS assumes one backend on the home LAN and detached local-first clients that sync when back on home Wi-Fi ([ADR 0002](../decisions/0002-native-sync-api-and-detached-client-model.md)). On multi-day or multi-week trips, a detached laptop cannot fetch new articles, pre-trip articles can expire at home (default 30 days from `fetched_at`), and trips approaching 90 days hit `sync_changes` pruning and `clock_skew` mutation rejection.

The [vacation mode investigation](../investigations/2026-12-30-vacation-mode.md) proved in a 23-hour live rehearsal on `colombo` (32 GiB VRAM, `gemma4:26b`) that handing the single active server role to the laptop (Option A) restores in ~1.2 s, runs enrichment at ~6.5 s/item with faithfulness indistinguishable from production, and recovers cleanly across shutdowns with zero missed articles in a 10½-hour off window. Turning that rehearsal into a safe product feature requires closing seven identified risks (**`V-1`–`V-7`**), adding explicit server-wide fetch control (**`§5.1`**), defining read-only + post-return replay behavior for other clients (**`Q8`**), and verifying all unproven paths (full round-trip handoff/return/reclaim/interrupted return/cancel-return, laptop sleep/resume, and offline/poor Wi-Fi).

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
| **`VM-Q1`** | Require the exact same release on both machines (`V-6`)? | **Yes, exact match** (`smartrss.__version__` + `alembic_head`), with a documented mid-trip upgrade procedure (§9.2, `VH-07`). |
| **`VM-Q2`** | Use Cloudflare and Google as default connectivity probes (`V-4`)? | **Yes, with a change:** in `home` mode, probe **only after a fetch fails** (and on explicit `"Fetch now"`). Pre-dispatch probing before polling applies in `vacation` mode only. |
| **`VM-Q3`** | Keep home's `instance_epoch` after emergency reclaim? | **Yes, keep it** so other home clients resume without a full re-bootstrap while any recovered laptop client (`E_vac`) still re-bootstraps cleanly. |

### 1.3 In Scope
1. **DB-enforced single-active-server role & freeze (`V-1`, `FR-VAC-01`)**: `sync_state` role/handoff columns + durable `handoff_events` table, enforced at API middleware (`503 server_frozen`), `SyncLogWriter`, non-synced API write serialization (`FOR SHARE`), worker job claims/scheduler/reaper/`run-once`, default-deny CLI write guard, and `make up` / `setup-server.sh` / `doctor.sh`.
2. **Explicit handoff, verified atomic return, cancel-return, emergency reclaim, rollback & interrupted-return/activation recovery (`FR-VAC-02`, `VH-01`, `VH-09`)**: In-DB CLI (`smartrss handoff ...`) + host orchestration script (`scripts/vacation.sh` + `Makefile` targets), atomic new-DB restore + swap keeping pre-return / pre-activate DBs for rollback, `cancel-return` + `export-return` + `resume-aborted-return`, and post-return `wipe-laptop` (`VH-14`).
3. **Zero-loss pre-push epoch safety (`V-2`, `VH-08`, `VH-11`) & frozen-home read-only client replay (`Q8`, `FR-VAC-03`)**: Required `SyncPushRequest.expected_epoch` (`409 epoch_mismatch`), `503 server_frozen`, client `server_frozen` read-only state, `prepareOutboxForRestore` on both `409` and bootstrap-induced epoch changes, and exact post-return replay semantics for every mutation type.
4. **Loopback-only binding & Docker Engine `>= 28.0.0` gate for vacation server (`V-3`, `VH-13`, `NFR-SEC-07`)**: `LAN_BIND_ADDR` in Compose, `.env`, `config.py`, `setup-server.sh`, and `doctor.sh`, enforcing `127.0.0.1` / `::1`, Docker Engine `>= 28.0.0`, and post-start port verification.
5. **Server-wide fetch control (`§5.1`, `Q7`, `VH-02`, `VH-04`, `FR-VAC-04`)**: Synced `app_settings.fetch_mode` (`auto` | `manual` | `off`, defaulting to `manual` on vacation activation), covering all four outbound internet stages (`poll_feed`, `extract_content`, `mini_research`, `fetch_audio`) with unified `fetch_authorized_at` / `fetch_authorized_until` + `manual_fetch_cutoff_at` authorization; separated `last_fetch_at` (confirmed poll success only) vs `last_fetch_attempt_at` and wave-settled `last_fetch_outcome` (`ok` | `partial` | `failed` | `no_internet` | `captive_portal`).
6. **Connectivity check & bad-network / captive-portal tolerance (`V-4`, `VH-03`, `VH-05`, `VM-Q2`, `FR-VAC-05`)**: `SafeHttpClient(max_redirects=0)`-backed two-endpoint connectivity check (`S2`), pre-dispatch probing in `vacation` mode and failure-triggered probing in `home` mode (`VM-Q2`), coalesced forced re-check across all network-path errors (including `SSRFBlockedError`, `511`/`403`, `TooManyRedirectsError`, malformed XML), cross-container wave backoff reset (`VH-05`), and zero feed error/backoff penalty when offline.
7. **Laptop sleep / suspend-resume resilience (`VH-10`, `NFR-OPS-05`)**: Wall-vs-monotonic clock jump detector (`>= 30 s`) checked on supervisor tick, before every reaper pass, and before job error handling; `SafeHttpClient` HTTP connection pool recycling (`L11`) in both worker and API; connectivity cache & manual-wave invalidation; pre-sleep `pipeline_runs` window duration capping; and sleep-interrupted attempt preservation.
8. **Per-machine settings preservation (`V-5`, `FR-VAC-06`)**: Save/restore home's `llm_chat_model`, `llm_num_ctx`, and `fetch_mode`; clear DB model/ctx to laptop `.env` on vacation activation; auto-pause active `model_ab_trials`; enforce `llm_config_audit` revert boundaries across machines; verify `LLM_EMBED_MODEL` parity.
9. **Version/schema parity (`V-6`, `VM-Q1`, `NFR-OPS-05`) & dump security hygiene (`V-7`, `VH-14`, `NFR-SEC-07`)**: SHA-256-checksummed handoff manifest (detects corruption/truncation, not tampering, `VH-16`) requiring exact release + Alembic head + embed model match; documented mid-trip upgrade procedure; mode-`0600` dumps in mode-`0700` `./handoffs`; LUKS check/recommendation; automatic dump deletion after verified activation/return; lost-laptop token revocation on `reclaim` and post-return `wipe-laptop`.
10. **Client UI (`FR-VAC-07`, `VH-16`)**: `"Vacation server"` badge, mode-aware frozen banner/pill (`Home server` vs `Vacation server`), and Fetch mode / `"Fetch now"` / `"Fetching…"` / `last_fetch_at` controls.
11. **Verification & Test Plan (§13, `VH-15`)**: `VM-T01`–`VM-T19` covering full round-trip, emergency reclaim, interrupted return & activation, cancel-return & rollback, sleep/suspend-resume, offline/poor-Wi-Fi/captive-portal, read-only other-client replay, real-Docker two-project `vacation.sh` round trip, and pre-trip real-hardware acceptance checklist.

### 1.4 Explicitly Out of Scope
- **Step 2: Home collector (Option C)** (`Q6`) — home does not poll while frozen; revisit after a real trip.
- **Unplanned trips** (`Q4`) — departure requires an explicit handoff while on home LAN.
- **Multiple simultaneous vacation servers** (`Q5`) — strictly one active server at any time.
- **VPN / public internet exposure** (`Q1`) — permanent non-goal stands.
- **Cross-machine embedding model changes** — both machines must run the same `LLM_EMBED_MODEL`.
- **Application code** — this document is the design spec only; coding starts only after design review is `Verified` and the project owner marks this design `Approved` and [ADR 0009](../decisions/0009-single-active-server-vacation-handoff.md) `Accepted`.

---

## 2. Architecture & Server Role State Machine

### 2.1 Orthogonal Role & Mode Model (`D4`, `VH-01`)
Separate **whether this database accepts writes** (`server_role`) from **where it is operating** (`server_mode`):

| `server_role` | `server_mode` | `handoff_id` | Meaning | Writes / Worker | `GET` / Sync Pull |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `active` | `home` | `NULL` | Normal home LAN server | Allowed | Allowed |
| `frozen` | `home` | `<uuid>` | Home frozen during trip | **Blocked (`503 server_frozen`)** | Allowed (read-only, `Q8`) |
| `active` | `vacation` | `<uuid>` | Laptop active while away (`127.0.0.1`, default `fetch_mode = manual`) | Allowed | Allowed |
| `frozen` | `vacation` | `<uuid>` | Laptop frozen for return dump (can re-export dump or `cancel-return`) | **Blocked (`503 server_frozen`)** | Allowed (read-only) |

```mermaid
stateDiagram-v2
    state "Home Server" as Home {
        [*] --> home_active : Initial deployment\n(role=active, mode=home, handoff_id=NULL)
        home_active --> home_frozen : handoff freeze\n(stop worker+api, role=frozen, handoff_id=H,\nfrozen_at_seq=seq, save llm/fetch settings)
        home_frozen --> home_active : handoff activate-home (return)\n(restore into new DB, verify H & seq unchanged,\nrestore home settings, rotate instance_epoch)
        home_active --> home_frozen : vacation.sh rollback (before cleanup)\n(swap smartrss_pre_return_<H8> back;\nkeep smartrss_aborted_return_<H8>)
        home_frozen --> home_active : handoff reclaim (laptop lost/broken)\n(role=active, handoff_id=NULL, mark H reclaimed;\nkeep existing epoch & offer device revoke)
    }

    state "Vacation Laptop" as Laptop {
        home_frozen --> vac_active : dump + manifest -> pg_restore ->\nhandoff activate-vacation\n(role=active, mode=vacation, handoff_id=H,\nclear model/ctx to .env, fetch_mode=manual,\nrotate instance_epoch, bind 127.0.0.1)
        vac_active --> vac_frozen : handoff freeze (return)\n(stop worker+api, role=frozen, mode=vacation,\nhandoff_id=H, fresh return_freeze_id, frozen_at_seq)
        vac_frozen --> vac_active : handoff cancel-return\n(--confirm-home-not-returned; delete local dump,\nclear return_freeze_id, resume vacation)
        vac_frozen --> vac_frozen : vacation.sh export-return\n(re-export dump without re-freezing)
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

    Note over LaptopClient,Home: 1. Departure (on home LAN; all clients on v1.1+)
    LaptopClient->>Home: Sync (outbox empty, 0 queued)
    Home->>Home: Stop worker & api -> handoff freeze (H, frozen_at_seq=100, save settings) -> start api
    Home-->>Laptop: Mode-0600 dump + manifest (H, version, alembic_head, embed_model, sha256)
    Laptop->>Laptop: Verify manifest + Docker>=28 + loopback -> stage restore -> activate-vacation<br/>(clear model/ctx -> .env gemma4:26b, fetch_mode=manual, rotate epoch -> E_vac)
    LaptopClient->>Laptop: SMARTRSS_API_ORIGIN -> localhost:8080 -> Confirm -> bootstrap (E_vac)

    Note over OtherClient,Laptop: 2. Away
    Laptop->>Laptop: User clicks "Fetch now" -> ConnectivityChecker -> poll/extract/enrich
    OtherClient->>Home: GET /health (role=frozen) -> enters server_frozen (read-only)
    OtherClient->>OtherClient: User reads/stars/marks feed read -> stays queued in outbox

    Note over LaptopClient,Home: 3. Return (back on home LAN)
    LaptopClient->>Laptop: Sync (outbox empty, 0 queued)
    Laptop->>Laptop: Stop worker & api -> handoff freeze (H, fresh return_freeze_id, seq=240) -> start api
    Laptop-->>Home: Mode-0600 dump + manifest (H, return_freeze_id, seq=240)
    Home->>Home: Verify manifest + H matches + home current_seq==100<br/>Restore into smartrss_return_<H8> -> verify tables/pgvector<br/>activate-home (restore settings, rotate epoch -> E_ret)<br/>Swap DB (keep smartrss_pre_return_<H8>) -> start stack -> delete transfer dumps
    LaptopClient->>Home: SMARTRSS_API_ORIGIN -> home:8080 -> Confirm -> 409 epoch_mismatch -> bootstrap (E_ret)
    OtherClient->>Home: Push (expected_epoch=E_home) -> 409 epoch_mismatch<br/>prepareOutboxForRestore (scoped bulk -> scope='items') -> bootstrap (E_ret) -> push (LWW)
```

---

## 3. Database Schema & Migration `0013_vacation_mode_step1.py`

Reversible Alembic migration `0013_vacation_mode_step1` (`down_revision = "0012_milestone_1l_model_eval"`).

### 3.1 `sync_state` Role & Handoff Columns (`V-1`, `VH-01`)
Add columns to existing singleton table `sync_state` (`id = 1`):

| Column | Type | Default / Constraint | Notes |
| :--- | :--- | :--- | :--- |
| `server_role` | `TEXT NOT NULL` | `'active'`, `CHECK (server_role IN ('active', 'frozen'))` | Checked on every write surface (`V-1`) |
| `server_mode` | `TEXT NOT NULL` | `'home'`, `CHECK (server_mode IN ('home', 'vacation'))` | Drives `"Vacation server"` UI badge, loopback policy (`V-3`), and probe policy (`VM-Q2`) |
| `handoff_id` | `UUID NULL` | `NULL` | Active trip UUID while `home` is `frozen` or `vacation` is `active`/`frozen`; `NULL` when `home` is `active` |
| `return_freeze_id` | `UUID NULL` | `NULL` | Minted fresh on each `freeze` in `vacation` mode (`VH-01`); cleared on `cancel-return` or `activate-home` |
| `frozen_at` | `TIMESTAMPTZ NULL` | `NULL` | Timestamp when frozen (`NULL` iff `server_role = 'active'`) |
| `frozen_at_seq` | `BIGINT NULL` | `NULL` | Exact `current_seq` at freeze time; verified unchanged on return |
| `frozen_for_host` | `TEXT NULL` | `NULL`, `CHECK (char_length <= 128)` | Human label of target laptop (e.g. `colombo`) for authenticated status/health |

Table-level consistency `CHECK` constraints on `sync_state`:
- `ck_sync_state_role_frozen_fields`: `(server_role = 'active' AND frozen_at IS NULL AND frozen_at_seq IS NULL AND return_freeze_id IS NULL) OR (server_role = 'frozen' AND handoff_id IS NOT NULL AND frozen_at IS NOT NULL AND frozen_at_seq IS NOT NULL AND (server_mode = 'home' AND return_freeze_id IS NULL OR server_mode = 'vacation' AND return_freeze_id IS NOT NULL))`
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
| `return_freeze_id` | `UUID NULL` | Active return freeze UUID (`VH-01`); rotated on each `freeze-return` after `cancel-return` |
| `saved_home_settings` | `JSONB NOT NULL DEFAULT '{}'` | `{llm_chat_model, llm_num_ctx, fetch_mode}` snapshot from home at freeze (`V-5`) |
| `frozen_out_at` | `TIMESTAMPTZ NOT NULL` | UTC timestamp of home freeze |
| `activated_vacation_at` | `TIMESTAMPTZ NULL` | UTC timestamp of laptop activation |
| `frozen_return_at` | `TIMESTAMPTZ NULL` | UTC timestamp of latest laptop return freeze |
| `returned_at` | `TIMESTAMPTZ NULL` | UTC timestamp of home return activation |
| `reclaimed_at` | `TIMESTAMPTZ NULL` | UTC timestamp if home reclaimed |
| `notes` | `TEXT NOT NULL DEFAULT ''` | `CHECK (char_length(notes) <= 500)` |

Partial unique index ensuring at most one in-flight handoff at a time (`Q5`):
```sql
CREATE UNIQUE INDEX uq_handoff_events_single_open
  ON handoff_events ((1))
  WHERE status IN ('frozen_out', 'active_vacation', 'frozen_return');
```

### 3.3 `app_settings` Fetch-Control & Network Columns (`§5.1`, `V-4`, `VH-02`, `VH-04`)
Add to singleton `app_settings` (`id = 1`):

**Client-synced columns** (added to `APP_SETTINGS_SYNCED_COLUMNS` in `db/sync_log.py` and `SyncAppSettingsDTO`):
- `fetch_mode TEXT NOT NULL DEFAULT 'auto' CHECK (fetch_mode IN ('auto', 'manual', 'off'))` — user-editable via `PATCH /api/v1/settings` and `smartrss settings set fetch_mode`.
- `last_fetch_at TIMESTAMPTZ NULL` — read-only on API; **updated only when at least one `poll_feed` actually succeeds** (HTTP `2xx` or `304 Not Modified`, `VH-04`). Never updated when queueing a wave or on failed/offline attempts.
- `last_fetch_attempt_at TIMESTAMPTZ NULL` — read-only on API; updated whenever `"Fetch now"` runs (or fails connectivity pre-check) or a background poll wave runs (`VH-04`).
- `last_fetch_outcome TEXT NULL CHECK (last_fetch_outcome IS NULL OR last_fetch_outcome IN ('ok', 'partial', 'failed', 'no_internet', 'captive_portal'))` — read-only on API (`VH-04`: every allowed value has an explicit writer).
- `last_fetch_error TEXT NULL CHECK (last_fetch_error IS NULL OR char_length(last_fetch_error) <= 300)` — read-only on API; sanitized reason or partial/failed feed counts (`NULL` when `last_fetch_outcome = 'ok'`).
- `active_fetch_wave_expires_at TIMESTAMPTZ NULL` — read-only on API (`VH-04-F1`, `VH-04-F2`): hard upper bound (`now() + 30 minutes`) for the active `"Fetch now"` wave (`NULL` once settled). Syncing the expiry timestamp lets clients compute `fetch_in_progress = active_fetch_wave_expires_at > (now - clockDrift)` locally (where `clockDrift = client - server` from `computeClockDriftMs`, so `now - clockDrift` is estimated server time) so a stopped worker can never leave `"Fetch now"` disabled past expiry.

**Internal operational columns** (never client-synced; zero `sync_changes` events, same pattern as `llm_unavailable_since`):
- `active_fetch_wave_id UUID NULL` — current manual `"Fetch now"` wave ID (`NULL` when idle or settled).
- `active_fetch_wave_total_polls INT NOT NULL DEFAULT 0` — count of feeds queued in the active wave (`VH-04`).
- `active_fetch_wave_succeeded INT NOT NULL DEFAULT 0` — count of `poll_feed` completions with `metric_status = 'ok'` in the active wave (`VH-04`).
- `active_fetch_wave_failed INT NOT NULL DEFAULT 0` — count of `poll_feed` completions that failed for feed-specific reasons in the active wave (`VH-04`).
- `active_fetch_wave_skipped INT NOT NULL DEFAULT 0` — count of `poll_feed` completions returning `metric_status = 'skipped'` (e.g., feed paused or edited mid-wave) in the active wave (`VH-04-F1`).
- `manual_fetch_cutoff_at TIMESTAMPTZ NULL` — invalidation watermark (`VH-02`): set to `now()` on worker startup, detected host sleep/resume, mid-wave connectivity outage, or switching `fetch_mode` to `'off'`. Any manual-mode outbound job authorized before this timestamp is not claimable until re-authorized.
- `network_unavailable_since TIMESTAMPTZ NULL` — set by worker when `ConnectivityChecker` reports `no_internet` / `captive_portal`; cleared on first successful probe/fetch.
- `network_last_error TEXT NULL CHECK (network_last_error IS NULL OR char_length(network_last_error) <= 300)` — latest sanitized connectivity failure summary.

*(Note: `GET /api/v1/system/health` also exposes read-only `active_fetch_wave_progress: {completed, total} | null` while `active_fetch_wave_id IS NOT NULL AND active_fetch_wave_expires_at > now()`, where `completed = succeeded + failed + skipped`, `VH-04`, `VH-04-F1`.)*

### 3.4 `llm_config_audit` Action Extension (`V-5`, `VH-16`)
Drop and recreate `ck_llm_config_audit_action` on `llm_config_audit` to allow:
```sql
action IN ('set', 'revert', 'migrated_prompt_override', 'vacation_activate', 'vacation_return')
```
**Reversible `downgrade()`**: Delete rows where `action IN ('vacation_activate', 'vacation_return')`, restore the `0011` `ck_llm_config_audit_action` check constraint, drop `handoff_events`, and drop the added columns and check constraints on `sync_state` and `app_settings`.

---

## 4. Single-Active-Server Enforcement (`V-1`, `FR-VAC-01`, `VH-06`, `VH-07`, `VH-12`)

Stopping containers is never trusted as the sole protection against split-brain (`make up`, `make setup`, `docker compose up`, or host cron timers can restart containers on home while away). Every write surface checks `sync_state.server_role` in PostgreSQL:

### 4.1 Layer 1 — API `ServerRoleGuardMiddleware` (`security/middleware.py`, `VH-12`)
Installed immediately inside `SchemaVersionGuardMiddleware` (after `HostAllowList`, `CORS`, `NoStore`, `JsonMutationGuard`, `SchemaVersionGuard`):
- **Exempt (always allowed)**:
  - All `GET`, `HEAD`, `OPTIONS` requests (read-only reads, `GET /api/v1/health`, `GET /api/v1/sync/bootstrap`, `GET /api/v1/sync/pull`, `GET /api/v1/search`, `GET /api/v1/items/{id}/transcript`, `GET /api/v1/system/health`, `GET /api/v1/system/metrics`, `GET /api/v1/feeds/export-opml`).
- **Checked on EVERY mutation (`POST`, `PUT`, `PATCH`, `DELETE`) to `/api/v1/*`** (including `/api/v1/sync/push`, `/api/v1/auth/pair`, `/api/v1/auth/pair-codes`, `/api/v1/devices/{id}/revoke`, `/api/v1/feeds*`, `/api/v1/items*`, `/api/v1/settings`, `/api/v1/llm/*`, `/api/v1/eval/*`, `/api/v1/prompts/*`, `/api/v1/interest-profile`, `/api/v1/system/jobs/*`, `/api/v1/system/fetch-now`):
  - Queries `SELECT server_role, server_mode FROM sync_state WHERE id = 1` directly (**zero stale-active cache**, ~0.2 ms PK lookup on local PG).
  - If `server_role == "frozen"`: immediately returns **HTTP `503 Service Unavailable`** with `Retry-After: 60` and JSON body (**strictly omitting `handoff_id` and `frozen_for_host`** because middleware runs before bearer authentication, `VH-12`):
    ```json
    {
      "detail": "Server is frozen for a vacation handoff; read-only mode.",
      "error_code": "server_frozen",
      "server_role": "frozen",
      "server_mode": "home"
    }
    ```
  - Authenticated clients read `handoff_id`, `frozen_for_host`, and `frozen_at` exclusively from authenticated `GET /api/v1/system/health` (and `handoff_id` from `/api/v1/sync/bootstrap` / `/pull`).
- **Read-only auth touch suppression (`C6`, `api/deps.py`)**:
  - `authenticate_bearer_token()` guards its background `UPDATE devices SET last_seen_at = now()` with `WHERE EXISTS (SELECT 1 FROM sync_state WHERE id = 1 AND server_role = 'active')`, guaranteeing zero DB writes on read-only `GET` requests while frozen.

### 4.2 Layer 2 — Transactional Serialization (`SyncLogWriter` + Non-Synced API Writes, `VH-06`)
- **Synced writes (`db/sync_log.py`)**: `SyncLogWriter.record()` already runs `SELECT current_seq, clock_timestamp() FROM sync_state WHERE id = 1 FOR UPDATE` at the end of every synced write transaction. Extend that `SELECT` to fetch `SyncState.server_role`; if `server_role == "frozen"`, raise `ServerFrozenError` (rolled back and translated to `503 server_frozen`).
- **Non-synced API write routes (`VH-06`)**: Routes that mutate PostgreSQL without calling `SyncLogWriter` (e.g., `POST /api/v1/auth/pair`, `POST /api/v1/auth/pair-codes`, `POST /api/v1/devices/{id}/revoke`, `PUT /api/v1/prompts/{name}`, `POST /api/v1/prompts/{name}/reset-default`, `POST/PATCH /api/v1/eval/trials*`, `POST /api/v1/eval/trials/{id}/votes`, `POST /api/v1/system/jobs/{id}/retry|dismiss`, `POST /api/v1/items/{id}/re-enrich|research|transcribe`, `POST /api/v1/feeds/{id}/poll`) call `await assert_server_active_in_tx(session)` (executing `SELECT server_role FROM sync_state WHERE id = 1 FOR SHARE` at transaction end before commit, raising `ServerFrozenError` if `'frozen'`).
- **Host-level stop during freeze (`VH-06`)**: In addition to transactional `FOR SHARE`/`FOR UPDATE` serialization, `scripts/vacation.sh leave` and `freeze-return` stop **both `worker` and `api`** (`docker compose stop worker api`) before running `smartrss handoff freeze`, then start `api` again only after `freeze` commits! This guarantees no in-flight synced or non-synced API request can commit after `freeze` and be silently discarded on return.

### 4.3 Layer 3 — Worker Queue, Scheduler, Reaper, Run-Window & `run-once` (`V-1`)
- **`claim_next_job()` (`jobs/queue.py`)**: Add `AND EXISTS (SELECT 1 FROM sync_state WHERE id = 1 AND server_role = 'active')` inside the `next_job` CTE.
- **`run_scheduler_tick()` & `dispatch_due_jobs()` (`worker/scheduler.py`)**: Check `sync_state.server_role == 'active'` before enqueuing any jobs (`poll_feed`, `expire_items`, `retention_cleanup`, `shadow_enrich_item`). If `'frozen'`, return immediately with zero writes.
- **Daemon loops (`worker/runner.py`, `worker/llm_slot.py`)**:
  - Shared `ServerRoleChecker` (5 s cache for daemon idle loops; `claim_next_job` and `SyncLogWriter` still run uncached DB checks on every claim/write).
  - When `server_role == 'frozen'`: `_scheduler_loop`, `_reaper_loop`, `_io_worker_loop`, and `run_llm_daemon_loop` log `server_frozen` (rate-limited once per 60 s), claim `0` jobs, run `0` reaper sweeps, and wait cleanly.
  - `_run_window_loop`: follows the `RW-01` `schema_behind` discipline — does **NOT** create or persist idle `scheduler_window` rows while `server_role == 'frozen'`.
- **`smartrss worker run-once` (`worker/runner.py`)**:
  - Checks `sync_state.server_role` immediately after acquiring `LOCK_RUN_ONCE` (before running the reaper or creating a `pipeline_runs` row).
  - If `'frozen'`: returns `RunOnceSummary(status="skipped_frozen", exit_code=0, notes="server_frozen")` with **zero DB writes** so host cron / `systemd` timers never spam failure alerts during a trip.

### 4.4 Layer 4 — Default-Deny CLI Guard, `db migrate`, `setup-server.sh` & `doctor.sh` (`VH-07`)
- **Default-deny CLI frozen guard (`backend/src/smartrss/cli.py`)**:
  - Instead of maintaining an ad-hoc write-command list, every registered Typer command defaults to **guarded** (calling `assert_server_active(session)` and exiting `EX_TEMPFAIL = 75` with `"Server is frozen for vacation handoff"` when `server_role == 'frozen'`) **unless** explicitly listed in a small static `READ_ONLY_OR_FROZEN_SAFE_COMMANDS` allow-list:
    - Read-only / inspection commands: `handoff status`, `handoff verify-return`, `handoff history`, `feeds list`, `feeds export-opml`, `settings get`, `llm models`, `llm config get`, `llm health`, `audio config get`, `audio health`, `devices list`, `eval compare`, `eval export`, `eval bakeoff-export`, `eval bakeoff`, `eval digest-export`, `eval decide` (zero-mutation read/export commands)
    - Handoff lifecycle commands: `handoff freeze`, `handoff activate-vacation`, `handoff activate-home`, `handoff cancel-return`, `handoff reclaim`
    - Frozen-aware worker commands (which handle `frozen` gracefully inside): `worker run`, `worker run-once`
    - Migration command with its own frozen rule: `db migrate` (see below)
  - Every other command — including `db recanonicalize`, `db repair-boilerplate`, `db rotate-epoch`, `digest reprocess`, `research run`, `feeds add|import-opml|set-kind|set-audio`, `cluster backfill|re-embed`, `llm backfill|config set|config revert`, `audio transcribe|evict|config set`, `pair create`, `devices revoke`, `settings set`, `search reindex`, `worker fetch-now` — is automatically refused while `server_role == 'frozen'`. Backed by a unit test walking every registered Typer command on `cli.app` (`VM-T10`).
- **`smartrss db migrate` on a frozen DB (`VH-07`)**:
  - Checks `sync_state.server_role` before running Alembic:
    - If `server_role == 'frozen'` and `alembic_version` is **already at head**: prints `"Database is frozen and already at Alembic head (<rev>); no migration needed."` and exits `0` (so `make up` / `make setup` on the same release succeed cleanly on a frozen home server).
    - If `server_role == 'frozen'` and **pending migrations exist**: refuses with exit `EX_TEMPFAIL = 75` unless `--allow-frozen-upgrade` is explicitly passed, warning that upgrading home ahead of the laptop breaks `V-6` release/schema parity on return (see §9.2 mid-trip upgrade procedure).
- **`make up` and `scripts/setup-server.sh` (`VH-07`)**:
  - Never unfreeze a frozen database. After starting `api`, `setup-server.sh` queries `GET /api/v1/health`: when `server_role == 'frozen'`, it **skips** `cluster backfill` and `llm backfill` (avoiding `set -e` abort on exit `75`), starts `web`, checks health, and prints `WARNING: Server is FROZEN for vacation handoff (read-only mode). Worker is idle until return or reclaim.`
- **`scripts/doctor.sh`**:
  - Reports `Server role: active (home)` | `Server role: active (vacation)` | `Server role: frozen (home|vacation)`.
  - When `server_mode == 'vacation'`: verifies Docker Engine `>= 28.0.0` (`VH-13`), verifies `web` is published strictly on loopback (`V-3`), warns if host Ollama listens on `0.0.0.0` (`NFR-SEC-04`), and warns if leftover `smartrss-handoff-*.dump` files remain in `SMARTRSS_HANDOFF_DIR` (`V-7`).

---

## 5. Pre-Push Epoch Safety (`V-2`) & Frozen-Home Read-Only Client Replay (`Q8`)

### 5.1 Wire Protocol Changes (`1b` Amendment — Minor Release `v1.1`, `VH-11`, `VH-12`)

1. **`GET /api/v1/health`** (unauthenticated, Host-exempt):
   - Remains HTTP `200 OK` when `db == "ok"`, `schema_status == "ok"`, and `server_role == "frozen"` (so Docker Compose healthchecks pass and clients distinguish frozen read-only from DB errors).
   - Adds two additive fields (total body ~200 bytes, well inside `probe.ts`'s `8 KiB` cap):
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
     *(Never exposes `handoff_id`, `frozen_for_host`, or `instance_epoch` unauthenticated — [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md), `VH-12`.)*
2. **`GET /api/v1/sync/bootstrap`, `GET /api/v1/sync/pull` & `GET /api/v1/system/health`** (authenticated):
   - Add `server_role: "active" | "frozen"`, `server_mode: "home" | "vacation"`, and `handoff_id: UUID | null` (plus `frozen_for_host`, `frozen_at`, `active_fetch_wave_progress`, `network_unavailable_since` on `/api/v1/system/health`).
3. **`POST /api/v1/sync/push`** (authenticated, **`VH-11`**):
   - Add **required** field `expected_epoch: UUID` to `SyncPushRequest` (breaking `1.0.*` client compatibility, allowed and flagged under minor release `v1.1` per `development-process.md` §4.4).
   - **Why required (`VH-11`)**: A forgotten `1.0.*` client omits `expected_epoch` and receives HTTP `422` on push. Because `outbox.ts`'s skew guard (`skewDisproven === false`) refuses to quarantine when every batch/row returns `422`, the `1.0.*` client cleanly halts in `sync_error` ("update the app", alongside the `v1.0.5` `Version mismatch` badge in System Health) with its entire outbox **preserved untouched** rather than silently dropping stale bulk actions or `entity_not_found` mutations! `vacation.sh leave` also prints a pre-departure checklist reminding the operator to upgrade all paired clients to `v1.1+` and lists every paired device.
   - Inside `_execute_push_once()`, **before** processing any mutation or inserting any `sync_mutations` row:
     - Check `SyncState`: if `server_role == 'frozen'`, abort with `503 server_frozen`; if `request.expected_epoch != sync_state.instance_epoch`, roll back and return **HTTP `409 Conflict`**:
       ```json
       {
         "detail": "Server instance_epoch changed; pull and re-bootstrap before pushing.",
         "error_code": "epoch_mismatch",
         "instance_epoch": "<current-uuid>",
         "server_role": "active",
         "server_mode": "home"
       }
       ```
   - **Invariant (`V-2`)**: When `expected_epoch` mismatches, **zero** mutations are evaluated, **zero** `entity_not_found` or per-mutation `epoch_mismatch` rejections are returned, and **zero** outbox rows are deleted.

### 5.2 Client State Machine: `server_frozen`, Pre-Push `409` & Bootstrap Epoch Recovery (`engine.ts`, `outbox.ts`, `probe.ts`, `VH-08`)

1. **`probe.ts`**:
   - Parse optional `server_role` (`"active" | "frozen"`) and `server_mode` (`"home" | "vacation"`) from the same bounded `<= 8 KiB` `/api/v1/health` stream (no extra requests, no change to `reachable`/`detached`/`misconfigured` classification).
   - Expose `serverRole` and `serverMode` on `HealthVersionFetchResult`, `ProbeOutcome`, `SyncEngineSnapshot`, and `ServerVersionMeta` in Dexie `client_meta` (zero Dexie schema bump).
2. **New `ConnectionState`: `"server_frozen"`** (`frontend/src/types/ui.ts`):
   - Distinct from `"detached"` (server IS reachable for read-only `GET`s) and `"sync_error"` (no red error banner, no quarantine).
   - 60 s background poll timer continues polling in `"server_frozen"` so the client recovers automatically once home returns or reclaims.
   - Allowed in `"server_frozen"`: reading, local search, Full Archive search (`GET /api/v1/search`), on-demand transcripts (`GET /api/v1/items/{id}/transcript`), System Health (`GET /api/v1/system/health`), and all offline-capable mutations (queued locally in Dexie `outbox`).
   - Disabled in `"server_frozen"`: online-only mutations (Add Feed, OPML import, standing `curation_instructions` / Interest Profile / Prompts edits, Settings / Model edits, Dig Deeper, Transcribe, Compare votes, Dead-letter Retry/Dismiss, `"Fetch now"`), with mode-aware tooltip.
3. **Sync Cycle Ordering (`executeSingleCycle` in `engine.ts`)**:
   - Check live `server_role` / `server_mode` from `/api/v1/health` (on `detached`, `misconfigured`, `server_frozen`, or first session cycle).
   - **If `server_role === "frozen"`**:
     - **Skip `flushOutbox()` completely** (zero `attempts` increment, zero quarantine, zero `POST /sync/push`).
     - If `sync_cursor === null`: run `runStreamingBootstrap()` (pure `GET`s).
     - Otherwise run `runPullLoop({ readOnly: true })`: pulls any final deltas up to `frozen_at_seq` (if `resync_required` occurs while frozen, runs `prepareOutboxForRestore` + `runStreamingBootstrap` **without** flushing outbox).
     - Set `connectionState = "server_frozen"` and return `true`.
   - **Bootstrap-induced epoch change (`VH-08`)**:
     - Whenever `runStreamingBootstrap()` completes Page 1 and detects `prevSync.instance_epoch !== null && page1.instance_epoch !== prevSync.instance_epoch` (for example, when a forced resync or an interrupted bootstrap runs **before** `flushOutbox()`!), `runStreamingBootstrap()` calls `prepareOutboxForRestore(this.db, lock, this.now())` **before** committing `syncMeta.instance_epoch = page1.instance_epoch`. This guarantees pending scoped bulk mark-reads (`epoch = E_home`) are rewritten to chunked `scope = 'items'` even when `bootstrap` precedes `push` (so `flushOutbox()` never sends a stale-epoch scoped bulk read under the new `expected_epoch`)!
   - **When `server_role === "active"`**:
     1. Call `flushOutbox(this.db, api, lock, { expectedEpoch: syncMeta.instance_epoch, ... })`:
        - Every `POST /api/v1/sync/push` sends `expected_epoch: syncMeta.instance_epoch`.
        - HTTP `503` with `error_code === "server_frozen"` (race right as server freezes): zero `attempts` bump, zero quarantine, returns `{ status: "server_frozen" }` → engine enters `server_frozen`.
        - HTTP `409` with `error_code === "epoch_mismatch"` (`409` is NOT in `isBisectableStatus`): zero `attempts` bump, zero deletion, returns `{ status: "epoch_mismatch" }`.
     2. On `pushOutcome.status === "epoch_mismatch"`:
        - Execute `runEpochMismatchRecovery`:
          a. `prepareOutboxForRestore(this.db, lock, this.now())` (rewrites pending scoped `item_mark_bulk_read` into chunked `scope = 'items'` up to `5,000` captured IDs; promotes 48 h `replay_journal` deduped by `client_mutation_id`).
          b. Record info notification `"Resynced after server handoff"` (`reason: "epoch_mismatch"`).
          c. Clear stale bootstrap staging and run `runStreamingBootstrap(api, lock)` → updates `syncMeta.instance_epoch = E_new`, `sync_cursor = watermark_new`. *(Skip duplicate `prepareOutboxForRestore` inside `runStreamingBootstrap` when already run in step (a).)*
          d. Call `flushOutbox(this.db, api, lock, { expectedEpoch: E_new })`.
          e. Run `runPullLoop(api, lock)` for trailing deltas.
     3. Otherwise continue to `runPullLoop()`, `pruneReplayJournal()`, `evictStaleLocalItems()`, and set `connectionState = "online"`.

### 5.3 Exact Application Rules for Other Clients' Queued Changes After Return (`Q8`, `VH-08`)

When other clients stayed pointed at frozen home (epoch `E_home`, `seq <= frozen_at_seq`) and home returns from the laptop (restored dump with new epoch `E_return`, containing all pre-trip items with the **exact same UUIDs** plus all new trip items fetched on the laptop):

| Queued Mutation on Other Client | What Happens on Reconnect (`E_home → E_return`) | Conflict Rule & Outcome |
| :--- | :--- | :--- |
| `item_set_state` (`read` / `unread`) | Preserved across `409` (or bootstrap epoch change) → `bootstrap` → pushed with `expected_epoch = E_return`. Target item exists (same UUID from pre-trip DB). | Per-field LWW: `effective_ts` vs `items.read_state_updated_at` (set by laptop read/unread or server expiration). Newer wins; loser gets `superseded` + `current_entity` merged into `items_base`. |
| `item_set_starred` (`true` / `false`) | Preserved → `bootstrap` → pushed. | Independent per-field LWW (`starred_updated_at`). Never clobbers laptop read state; starring an item that expired during the trip succeeds and preserves it in Starred view. |
| `item_mark_bulk_read` (`scope = 'all' \| 'feed' \| 'category'`) | `prepareOutboxForRestore` **rewrites** into chunked `scope = 'items'` using the exact `captured_item_ids` recorded when the user clicked "Mark read" while frozen (`<= 5,000` captured IDs; larger scoped bulk actions `> 5,000` IDs are cleared with an informational toast per existing restore-recovery cap `P-11-F1`, `VH-08`). | Per-item LWW on ONLY the pre-trip items the user actually saw. **New vacation articles fetched on the laptop are NEVER marked read.** Expired items are excluded (`RR-2`). |
| `item_mark_bulk_read` (`scope = 'items'` / "Mark cluster read") | Preserved as-is → `bootstrap` → pushed. | Per-item LWW on explicit IDs; new items added to the cluster on the laptop remain `unread`. |
| `item_feedback` (`thumbs_up` / `thumbs_down` / `clear_vote`) | Preserved with original `client_seq` & `client_timestamp` → `bootstrap` → pushed. | Two-stage deterministic resolution (`1g` `GD-02`): per-device latest, then cross-device LWW (`effective_ts DESC`, `vote_rank DESC`, `reason_text DESC`). |
| `feed_instruction_add` / `feed_instruction_archive` | Preserved with client-minted `instruction_id` → `bootstrap` → pushed. | Idempotent by `client_mutation_id` & `(instruction_id, feed_id, reason_text)`. Validated against the shared 450-token budget; if laptop notes filled the budget, returns `rejected (feed_instructions_budget_exceeded)` and rolls back cleanly with toast. |
| `feed_set_field` (`status`, `category_id`, `expiration_days_override`, `content_kind`, `research_policy.*`, `audio_policy.*`) | Preserved → `bootstrap` → pushed. | Per-field LWW via `feeds.field_updated_at[field]`. If a category was soft-deleted on the laptop, returns `rejected (category_not_found)` and rolls back cleanly (`C8`). |
| `split_cluster` | Preserved → `bootstrap` → pushed. | Idempotent; returns `superseded` if item already left `source_cluster_id`. |
| **Trip > 90 days** | Existing `clock_skew` rule (`data-model.md` §5.2) rejects mutations with `client_timestamp < server_now - 90 days` (`reason = "clock_skew"`) and rolls back with notification. | Documented operational bound (same as detached clients, investigation §2). |
| **After emergency reclaim (`VM-Q3`)** (home keeps `E_home`) | Home transitions `frozen → active` keeping `E_home`. Other home clients immediately flush their outbox with `expected_epoch = E_home` — zero re-bootstrap needed, including scoped bulk reads. Any recovered laptop client holds `E_vac != E_home`, hits `409` → `bootstrap` from home; pre-trip mutations apply via LWW, while abandoned laptop-only items cleanly return `entity_not_found` and roll back. | Safe in both directions (`V-2`, `VM-Q3`). |
| **Wrong-order laptop client switch (`V-2`)** | (a) Switched laptop client back to home **before** `vacation return`: home is `frozen` → `503 server_frozen` → client enters `server_frozen`, keeping all mutations (including laptop-only items) safely in `outbox` until `vacation return` runs. (b) Switched laptop client after `vacation return` with un-flushed laptop-item mutations: `expected_epoch = E_vac` → `409 epoch_mismatch` → `bootstrap` from `E_return` (which HAS the laptop items) → `flushOutbox` applies them with zero loss. | Both wrong-order hazards eliminated structurally. |

---

## 6. Server-Wide Fetch Control (`§5.1`, `Q7`, `VH-02`, `VH-04`) & Connectivity Resilience (`V-4`, `VH-03`, `VH-05`, `VM-Q2`)

### 6.1 Three-Mode `fetch_mode` Contract (`FR-VAC-04`)

| `app_settings.fetch_mode` | Default On | Background Scheduler (`poll_feed`) | Outbound Worker Stages (`poll_feed`, `extract_content`, `mini_research`, `fetch_audio`) | Explicit User Outbound Actions (`Fetch now`, `Poll now`, `Dig Deeper`, `Transcribe`, `Add/Discover feed`) | Local Stages (`cluster_item`, `enrich_*`, `refresh_digest_coverage`, `transcribe_audio` [cached], `ground_digest_transcript`, `expire_items`, `retention_cleanup`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`auto`** | Home server | Dispatches due feeds (**`home` mode**: no pre-dispatch probe, probe only after a fetch failure per `VM-Q2`; **`vacation` mode**: pre-dispatch connectivity check before polling) | Claims all ready outbound jobs | Allowed (connectivity-checked on `Fetch now` and on failure) | Runs normally |
| **`manual`** | **Vacation server (`Q7`)** | **Paused** (dispatches `0` `poll_feed` jobs) | Claims **only** outbound jobs whose `fetch_authorized_until > now()` AND `fetch_authorized_at >= COALESCE(manual_fetch_cutoff_at, '-infinity')` (`VH-02`) | Allowed (connectivity-checked; stamps fresh `fetch_authorized_at` & `fetch_authorized_until`: 30 min for `Fetch now`, 15 min for interactive clicks) | Runs normally |
| **`off`** | Operator choice | **Paused** (dispatches `0` `poll_feed` jobs) | **Hard stop** — claims `0` outbound jobs (even if previously authorized) | **Rejected** with HTTP `409` (`error_code = "fetch_mode_off"`) *(except `Transcribe` when publisher transcript or cached audio already exists locally)* | Runs normally |

**Key invariants:**
1. **Persistence across restarts (`§5.1`)**: `fetch_mode` lives in `app_settings` in PostgreSQL, so container restarts or laptop reboots never silently resume automatic polling.
2. **All outbound internet traffic covered (`§5.1`)**: Single authoritative constant `OUTBOUND_FETCH_JOB_TYPES = ("poll_feed", "extract_content", "mini_research", "fetch_audio")` shared by `jobs/queue.py`, `worker/runner.py`, and `worker/scheduler.py`. Local LLM, embedding, clustering, cached audio transcription, expiration, and reading never block on `fetch_mode`.
3. **Unified manual authorization & zero stranding (`VH-02`, `C12`)**:
   - Every authorized outbound job carries two JSONB fields: `fetch_authorized_at` (ISO-8601 UTC from DB `now()`) and `fetch_authorized_until` (ISO-8601 UTC: `now() + 30 min` for `"Fetch now"` waves; `now() + 15 min` for interactive `"Poll now"`, `"Dig Deeper"`, `"Transcribe episode"`, or `"Add feed"` initial poll), plus optional `fetch_wave_id` for `"Fetch now"` wave progress accounting.
   - **Refresh on EVERY enqueue, merge, and rerun path (`VH-02`)**:
     - `enqueue_job(..., bump_existing=True)`: updates `fetch_authorized_at` / `fetch_authorized_until` (and `fetch_wave_id` if provided) on `ON CONFLICT DO UPDATE`.
     - `_enqueue_or_merge_queued_research`, `mark_running_research_job_rerun`, and `_strip_rerun_payload_expr` (`jobs/queue.py`): explicitly carry and refresh `fetch_authorized_at` / `fetch_authorized_until` (and `rerun_fetch_authorized_at` / `rerun_fetch_authorized_until`) so re-clicking `"Dig Deeper"` after an offline drop always makes the queued/running job claimable!
     - `enqueue_or_merge_audio_job` (`fetch_audio.py`): explicitly refreshes `fetch_authorized_at` / `fetch_authorized_until` when merging into a queued `fetch_audio` row so re-clicking `"Transcribe episode"` after an offline drop always makes it claimable!
   - **Propagation within a wave**: `poll_feed` → `extract_content` → `cluster_item` → `mini_research` copies `fetch_wave_id`, `fetch_authorized_at`, and `fetch_authorized_until` verbatim (never extending the deadline beyond the originating wave).
   - **Cutoff invalidation (`VH-04-F1`)**: Every path that invalidates manual authorizations — (a) worker startup, (b) detected host sleep/resume (`§7`), (c) mid-wave connectivity outage (`§6.2`), and (d) switching `fetch_mode` to `'off'` (`PATCH /api/v1/settings` and `smartrss settings set fetch_mode off`) — advances `app_settings.manual_fetch_cutoff_at = now()` **and** invokes the single `settle_active_fetch_wave()` helper below inside the same transaction so no ended wave can leave `active_fetch_wave_expires_at` non-null or disable `"Fetch now"`.
4. **`POST /api/v1/system/fetch-now` & unified wave settlement (`VH-02`, `VH-04`, `VH-04-F1`, `VH-05`)**:
   - Rejects with `503 server_frozen` if frozen; rejects with `409 fetch_mode_off` if `fetch_mode == 'off'`.
   - Runs `connectivity_checker.check(force=True)` (`V-4`, `VH-05` — always fresh on the API process).
     - If `no_internet` or `captive_portal`: updates `last_fetch_attempt_at = now()`, `last_fetch_outcome = result.status`, `last_fetch_error = result.reason`, clears any expired wave (`active_fetch_wave_id = NULL`, `active_fetch_wave_expires_at = NULL`), leaves `last_fetch_at` untouched (`VH-04`), emits `SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")`, increments `0` feed errors, and returns HTTP `200`:
       `{"status": "no_internet" | "captive_portal", "enqueued_polls": 0, "reauthorized_jobs": 0, "wave_id": null, "detail": "<sanitized reason>"}`.
   - Otherwise, inside one transaction:
     - Generates `wave_id = uuid4()`, `db_now = now()`, `expires_at = db_now + INTERVAL '30 minutes'`.
     - Enqueues/bumps `poll_feed` (priority `20`, `payload = {"fetch_wave_id": str(wave_id), "fetch_authorized_at": ..., "fetch_authorized_until": ...}`) for all feeds with `status IN ('active', 'muted') AND health_state != 'gone'`. Let `N` = count of targeted feeds.
     - **Re-authorizes ALL queued outbound jobs (`VH-02`, `C12`)**: updates every `status = 'queued'` row across **all** `OUTBOUND_FETCH_JOB_TYPES` (`poll_feed`, `extract_content`, `mini_research` **including** `trigger_reason = 'user_request'`, and `fetch_audio`) to stamp `fetch_authorized_at = db_now` and `fetch_authorized_until = expires_at`.
     - Updates `app_settings`: `last_fetch_attempt_at = db_now`, `active_fetch_wave_id = wave_id`, `active_fetch_wave_expires_at = expires_at`, `active_fetch_wave_total_polls = N`, `active_fetch_wave_succeeded = 0`, `active_fetch_wave_failed = 0`, `active_fetch_wave_skipped = 0` (**does NOT set `last_fetch_at` or `last_fetch_outcome = 'ok'` yet**, `VH-04`). If `N == 0`, immediately calls `settle_active_fetch_wave(session, reason="completed")` so an empty feed list never stays `"Fetching…"`. Emits `SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")` so clients see `active_fetch_wave_expires_at`.
     - Returns HTTP `200`: `{"status": "started", "wave_id": "<uuid>", "enqueued_polls": N, "reauthorized_jobs": M, "expires_at": "<iso>"}`.
   - **Wave progress & single unified `settle_active_fetch_wave()` helper (`VH-04`, `VH-04-F1`)**:
     - When any `poll_feed` completes with `metric_status == 'ok'` (`2xx` or `304`): updates `app_settings.last_fetch_at = db_now` (in `auto` mode without an active wave, throttled to at most once every 5 minutes unless `last_fetch_at IS NULL` or `last_fetch_outcome != 'ok'`; during an active manual wave, updated immediately on first success and on settlement) and, if part of `active_fetch_wave_id`, increments `active_fetch_wave_succeeded += 1`.
     - When a `poll_feed` fails for a feed-specific reason (connectivity verified `online`) and belongs to `active_fetch_wave_id`: increments `active_fetch_wave_failed += 1`.
     - When a `poll_feed` finishes with `metric_status == 'skipped'` (e.g., feed paused or edited mid-wave, `poll_feed.py:372-725`; excluding intermediate `skipped` results with `repoll_needed=True` that run again — count only the final result, `N-2`) and belongs to `active_fetch_wave_id`: increments **`active_fetch_wave_skipped += 1`** (`VH-04-F1`), so skipped polls count toward wave completion rather than stalling the wave for 30 minutes.
     - **One `settle_active_fetch_wave(session, *, reason, outcome_override=None, error_override=None)` operation** is called on **every** wave-ending transition — (1) completion (`succeeded + failed + skipped >= total`), (2) expiry sweep in worker scheduler/reaper (`now() >= active_fetch_wave_expires_at`), (3) mid-wave network/captive-portal outage, (4) detected host sleep/resume (`§7.1`), (5) worker daemon startup (clearing any pre-restart wave; daemon only, not `worker run-once`, `N-1`), and (6) switching `fetch_mode` to `'off'` (`PATCH /api/v1/settings` / CLI). Under `app_settings FOR UPDATE` (no-op if `active_fetch_wave_id IS NULL`), it:
       1. Sets `last_fetch_outcome` and `last_fetch_error` (preserving `last_fetch_at` untouched when `succeeded == 0`):
          - If `outcome_override` is given (`'no_internet'` | `'captive_portal'`): sets `last_fetch_outcome = outcome_override`, `last_fetch_error = error_override`.
          - Else if `total == 0`: sets `last_fetch_outcome = 'ok'`, `last_fetch_error = NULL`.
          - Else if `succeeded > 0` and `failed == 0` and `(succeeded + skipped) == total`: sets `last_fetch_outcome = 'ok'`, `last_fetch_error = NULL`.
          - Else if `succeeded > 0`: sets `last_fetch_outcome = 'partial'`, `last_fetch_error = f"{succeeded}/{total} feeds fetched ({reason}; {failed} failed)"`.
          - Else (`succeeded == 0`): sets `last_fetch_outcome = 'failed'`, `last_fetch_error = f"0/{total} feeds fetched ({reason}; {failed} failed)"`.
       2. Clears `active_fetch_wave_id = NULL`, `active_fetch_wave_expires_at = NULL`, and zeros wave counters.
       3. Emits `SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")` in the same transaction so all clients immediately clear `"Fetching…"` and re-enable **"Fetch now"**.
     - **Worker-stopped safety (`VH-04-F1`, `VH-04-F2`)**: Because `active_fetch_wave_expires_at` is synced to clients and clients compute `fetch_in_progress = active_fetch_wave_expires_at > (nowMs - clockDriftMs)` (since `computeClockDriftMs` returns `client - server`, `nowMs - clockDriftMs` is estimated server time), even if the worker is stopped and never runs the expiry sweep, `"Fetching…"` clears and **"Fetch now"** re-enables automatically once `active_fetch_wave_expires_at` passes (and `GET /api/v1/system/health` remains strictly read-only per `C6`, reporting `active_fetch_wave_progress = null` once expired).
   - **`worker run-once` interaction**: Respects `fetch_mode` unless `--ignore-fetch-mode` is passed; when `fetch_mode == 'off'` (or `'manual'` with no authorized outbound jobs), skips outbound stages and drains pending local LLM/maintenance work cleanly. `smartrss worker fetch-now [--wait]` opens a wave and optionally drains it.

### 6.2 Connectivity Check & Captive-Portal Detection (`V-4`, `VH-03`, `VH-05`, `VH-16`, `VM-Q2`, `FR-VAC-05`)

New critical module **`backend/src/smartrss/security/connectivity.py`** (`>= 90%` coverage gate):

1. **Level-1 Configuration (`config.py`, `.env.example`)**:
   - `CONNECTIVITY_CHECK_ENABLED: bool = True`
   - `CONNECTIVITY_PROBE_URLS: str = "https://cp.cloudflare.com/generate_204,https://connectivitycheck.gstatic.com/generate_204"` (validated: `http://` or `https://` only, no credentials/fragments, `<= 5` URLs, `S4`, confirmed `VM-Q2`).
   - `CONNECTIVITY_PROBE_TIMEOUT_SECONDS: float = 5.0` (range `1.0..15.0`).
   - `CONNECTIVITY_ONLINE_CACHE_SECONDS: float = 15.0` (range `0.0..300.0`).
2. **Strict `SafeHttpClient` Compliance (`S2`, `VH-16`, [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md))**:
   - `ConnectivityChecker` instantiates its own dedicated **`SafeHttpClient(policy=ssrf_policy, max_redirects=0)`** (never raw `httpx`/`urllib`, and using `SafeHttpClient`'s actual `max_redirects=0` constructor parameter rather than a nonexistent per-call `follow_redirects` argument, `VH-16`).
   - Requests pass `max_bytes=4096` and `timeout=CONNECTIVITY_PROBE_TIMEOUT_SECONDS`.
3. **Probe Classification Rules (`VH-16`)**:
   - Try each configured probe URL in order; stop at the first **`online`** hit:
     - HTTP `204` (or `200` with empty body) → **`online`**.
     - `TooManyRedirectsError` (raised by `SafeHttpClient(max_redirects=0)` on any `301`/`302`/`303`/`307`/`308` redirect!), HTTP `200` with non-empty HTML/unexpected body, HTTP `511` / `403` / `407`, `SSRFBlockedError` (DNS hijacked to private IP `192.168.x.x` / `10.x.x.x`), or TLS certificate verification error (`ssl.SSLCertVerificationError` inside `SSRFConnectionError`) → record **`captive_portal`** candidate.
     - DNS failure / TCP connect error / timeout (`SSRFConnectionError`, `SafeHttpTimeoutError`) → try next probe URL.
   - If ALL configured URLs fail: return `ConnectivityResult(status="captive_portal" | "no_internet", reason="<sanitized <= 200 chars>", checked_at=...)`.
   - Two independent providers (Cloudflare + Google) eliminate single-provider false positives (`L7`/`L10`).
4. **Coalesced Probing, Backoff & Cross-Container Wave Reset (`VH-03`, `VH-05`)**:
   - **Online cache**: `15 s` for normal pre-dispatch checks (`force=False`).
   - **Forced check coalescing (`VH-03`)**: Guard forced checks (`force=True`) with an `asyncio.Lock` and a short `2.0 s` post-failure coalescing window (`OUTAGE_COALESCE_SECONDS = 2.0`), so if 4 concurrent I/O worker slots hit the same mid-wave drop simultaneously, they share **one** fresh probe (never satisfied by the `15 s` `online` cache!).
   - **Process-local backoff & cross-container wave reset (`VH-05`)**: Backoff `30 → 60 → 120 → 300 s` when offline. In the worker loop, track `last_seen_wave_id`: whenever `app_settings.active_fetch_wave_id` changes to a new non-null UUID (written by `api`'s `POST /api/v1/system/fetch-now`), the worker **immediately resets** its `ConnectivityChecker` backoff and cache so the wave runs on the very next tick! Conversely, API-side fetches always call `check(force=True)` and run a lightweight wall-clock sleep check on `api`'s `SafeHttpClient` (`VH-05`).
   - Records `app_settings.network_unavailable_since` / `network_last_error` (internal operational columns) when opening and clears them when `online` returns.
5. **Mode-Specific Probing (`VM-Q2`) & Full Network-Path Failure Interception (`VH-03`, `L9`)**:
   - **Pre-dispatch (`worker/scheduler.py`, `VM-Q2`)**:
     - When **`server_mode == 'home'`** (normal home LAN operation): **do NOT run a pre-dispatch connectivity probe** before dispatching due `poll_feed` jobs — zero probe traffic to Cloudflare/Google while home feeds succeed! Probe **only** after a fetch fails (or on explicit `"Fetch now"`).
     - When **`server_mode == 'vacation'`** (with `fetch_mode == 'auto'`): run `connectivity_checker.check()` before dispatching due `poll_feed` jobs; if not `online`, skip dispatch cleanly. (In `fetch_mode == 'manual'`, `"Fetch now"` runs `check(force=True)` before opening a wave.)
   - **Post-failure forced check across ALL four outbound stages (`poll_feed`, `extract_content`, `mini_research`, `fetch_audio`, `VH-03`)**:
     - Before recording **any** failure that could originate from the network path:
       1. Every `SafeHttpError` subclass except `ResponseTooLargeError`: `SSRFConnectionError`, `SafeHttpTimeoutError`, **`SSRFBlockedError`** (portal private-IP DNS hijack or redirect to private login page), **`TooManyRedirectsError`**, `UnsupportedEncodingError`, `UnsupportedMediaTypeError`.
       2. Any non-2xx HTTP response status **other than** `304`, `410`, and `429` (covering portal `511`, `403`, `407`, `502`/`503`/`504`, etc.).
       3. Malformed feed XML (`_parse_feed_bytes` `ValueError`, whether `http://` or `https://`).
     - Run coalesced `await connectivity_checker.check(force=True)` (bypassing the 15 s online cache):
       - If **`online`**: the network is working and this specific feed/host failed → execute **exact existing error/backoff accounting** unchanged (including counting real `SSRFBlockedError` feeds pointing at private IPs!).
       - If **`no_internet` or `captive_portal`**:
         - **Zero** mutation to `feed.consecutive_errors`, `feed.health_state`, `feed.next_fetch_at`, `feed.title`, `feed.feed_url`, `etag`, `last_modified`.
         - Record `stage_metrics(status='skipped')` (not `'failed'`).
         - Release job via `release_job_without_attempt(..., run_after=now() + backoff)` (`L9`), preserving `extraction_status`, prior `ok` `research_sources` (`D9`), and `transcript_status`.
         - If `fetch_mode == 'manual'`, advance `manual_fetch_cutoff_at = now()` and call `settle_active_fetch_wave(session, reason=result.status, outcome_override=result.status, error_override=result.reason)` (clearing `active_fetch_wave_id` + `active_fetch_wave_expires_at`, leaving `last_fetch_at` untouched, and emitting `app_settings` `upsert`, `VH-04-F1`).

---

## 7. Laptop Sleep / Suspend-Resume Resilience (`NFR-OPS-05`, `VH-05`, `VH-10`)

Linux suspend pauses `CLOCK_MONOTONIC` (`time.monotonic()`) while `CLOCK_REALTIME` (`datetime.now(UTC)` and PostgreSQL `now()`) jumps forward by the sleep duration. Without explicit handling, `httpcore`'s monotonic keepalive timer reuses dead NAT-dropped sockets (`L11`), cached `"online"` connectivity probes stay stale on a new network, pre-sleep manual fetch waves could resume on metered Wi-Fi, and pre-sleep `pipeline_runs` windows show inflated durations.

### 7.1 `SleepResumeMonitor` (`backend/src/smartrss/worker/sleep_monitor.py`)
Lightweight coordinator instantiated in `run_worker_daemon()` (and a lightweight pool-reset hook on `api`'s `SafeHttpClient`, `VH-05`), with injectable wall & monotonic clocks for deterministic testing:
- Tracks `(last_wall_utc, last_mono, sleep_epoch: int, last_sleep_detected_mono: float)`.
- **Explicitly invoked at ALL critical entry points (`VH-10`)**:
  1. Every daemon supervisor tick (`min(5.0, poll_interval_seconds)` s),
  2. **At the start of every `_reaper_loop` pass** (before `_reap_stale_leases_with_handlers` queries expired leases, eliminating the race where the reaper runs before the 5 s supervisor tick, `VH-10`!),
  3. **Before handling any job I/O, LLM, or lease-lost error**, and before outbound I/O dispatch.
- Whenever `jump_seconds = (now_wall - last_wall).total_seconds() - (now_mono - last_mono) >= SLEEP_JUMP_THRESHOLD_SECONDS` (`30.0` s):
  1. Increment `sleep_epoch += 1`, record `last_sleep_detected_mono = now_mono`, and log `host_sleep_resume_detected` (`jump_seconds`, `sleep_epoch`).
  2. **Recycle HTTP connection pools (`L11`)**: Call `await http_client.reset_pools()` (recreating `SafeHttpClient`'s underlying `httpx.AsyncClient` / `httpcore.AsyncConnectionPool`) and recycle `llm_adapter` idle connections. *(PostgreSQL already has `pool_pre_ping=True` in `db/engine.py`; API's `SafeHttpClient` runs the same wall-vs-monotonic check before outbound calls, `VH-05`.)*
  3. **Invalidate connectivity cache**: Call `connectivity_checker.invalidate()` so the next outbound check probes the post-wake network fresh.
  4. **Settle and invalidate pre-sleep manual authorization (`§5.1`, `VH-02`, `VH-04-F1`)**: Advance `manual_fetch_cutoff_at = now()` and call `settle_active_fetch_wave(session, reason="host_sleep")` (setting the wave's outcome, clearing `active_fetch_wave_id` and `active_fetch_wave_expires_at`, and emitting `SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")`) so neither a pre-sleep wave nor a pre-sleep interactive click auto-resumes on unexpected Wi-Fi after wake and clients immediately re-enable `"Fetch now"`.
  5. **Cap pre-sleep `pipeline_runs` window duration (`DW-01`)**: In `_run_window_loop`, when `now >= window.window_end` AND `sleep_monitor.sleep_epoch` advanced during the window, set `snapshot_finished_at = window.window_end` (clamped `>= window.window_started_at`) and add `"host_sleep"` to `window.notes`.
  6. **Preserve attempts on sleep-interrupted in-flight jobs (`VH-10`)**:
     - Each I/O and LLM job captures `start_sleep_epoch = sleep_monitor.sleep_epoch` before executing. On connection/timeout/lease-lost error, it calls `sleep_monitor.check_now()` first; if `sleep_monitor.sleep_epoch > start_sleep_epoch` and the lease is still held, it calls `release_job_without_attempt()` (zero `attempts` consumed, zero feed `consecutive_errors` bump).
     - Because `_reaper_loop` calls `sleep_monitor.check_now()` at the top of every pass, any lease that expired across a detected sleep (`(now_mono - last_sleep_detected_mono) <= 15.0`) belonging to **this** daemon's `worker_prefix` is requeued with `attempts = GREATEST(0, attempts - 1)` (never falsely dead-lettering a job solely because the laptop lid was closed!).

---

## 8. Per-Machine Settings Preservation (`V-5`, `FR-VAC-06`)

`app_settings.llm_chat_model`, `app_settings.llm_num_ctx`, and `app_settings.fetch_mode` live in PostgreSQL and travel inside `pg_dump`.

### 8.1 Departure (`freeze` on Home → `activate-vacation` on Laptop)
1. **`smartrss handoff freeze` (Home)**:
   - Reads `app_settings` (`llm_chat_model`, `llm_num_ctx`, `fetch_mode`) and stores them verbatim in `handoff_events.saved_home_settings` (JSONB).
   - Records home's normalized `LLM_EMBED_MODEL` (`normalize_ollama_model_tag(settings.llm_embed_model)`) in `handoff_events.embed_model` and the departure manifest.
   - Leaves home's `app_settings` untouched (so if home later reclaims, home's settings are intact).
2. **`smartrss handoff activate-vacation` (Laptop)**:
   - Verifies laptop's normalized `LLM_EMBED_MODEL` equals `handoff_events.embed_model` (refuses with `EX_CONFIG = 78` if mismatched).
   - Clears `app_settings.llm_chat_model = NULL` and `app_settings.llm_num_ctx = NULL` (inheriting the laptop's `.env` `LLM_CHAT_MODEL=gemma4:26b` and `LLM_NUM_CTX=8192`), unless optional `--chat-model` / `--num-ctx` are passed and pass live `1k` validation against the laptop's runtime.
   - Sets `app_settings.fetch_mode = 'manual'` (`Q7`, overridable via `--fetch-mode auto|manual|off`), clears `active_fetch_wave_*`, sets `manual_fetch_cutoff_at = now()`, and clears `*_unavailable_since`.
   - Auto-pauses any `model_ab_trials` row with `status = 'active'` (`status = 'paused'`, `pause_reason = 'vacation_handoff'`).
   - Appends one `llm_config_audit` row (`actor_type = 'cli'`, `action = 'vacation_activate'`).
   - Rotates `sync_state.instance_epoch = uuid4()`, sets `server_role = 'active'`, `server_mode = 'vacation'`, `return_freeze_id = NULL`, `frozen_at = NULL`, `frozen_at_seq = NULL`, updates `handoff_events.status = 'active_vacation'`, `activated_vacation_at = now()`, and emits `SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")`.

### 8.2 Return (`activate-home` on Home)
- Receives `saved_home_settings` read from home's **pre-return frozen database** (passed via env var `SMARTRSS_SAVED_HOME_SETTINGS`, cross-checked against `handoff_events.saved_home_settings` in the restored DB).
- Restores `app_settings.llm_chat_model`, `app_settings.llm_num_ctx`, and `app_settings.fetch_mode` to home's exact saved values, clears `active_fetch_wave_*`, `manual_fetch_cutoff_at`, and transient `*_unavailable_since` timestamps.
- Appends one `llm_config_audit` row (`actor_type = 'cli'`, `action = 'vacation_return'`).
- **Revert-history boundary (`1k` amendment)**: In `llm/config_service.py` (`get_llm_config_state` and `revert_llm_config_change`), inspect the latest `llm_config_audit` row with `action IN ('set', 'revert', 'vacation_activate', 'vacation_return')`; enable `"Revert to previous"` (`can_revert = True`) **only** if that latest row has `action IN ('set', 'revert')`. Clicking `"Revert to previous"` on home after a trip can never revert across machines to a laptop model.
- Every `item_enrichments` row records `model_name` and `num_ctx` (`1k`), so items enriched by `gemma4:26b` during the trip remain identifiable and optionally re-enrichable on home via Settings → Model → "Re-enrich unread" (`FR-MOD-05`).

---

## 9. Loopback Binding (`V-3`, `VH-13`), Version/Schema Gate (`V-6`, `VM-Q1`) & Dump Security Hygiene (`V-7`, `VH-14`)

### 9.1 Loopback Binding & Docker Engine `>= 28.0.0` Gate (`V-3`, `VH-13`, `NFR-SEC-07`)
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
  - Add `--lan-bind-addr <ip>` and `--vacation` preset flag (sets `LAN_BIND_ADDR=127.0.0.1`, loopback-only `ALLOWED_HOSTS`, and loopback-only `CORS_ALLOW_ORIGINS`). Reject `--vacation` combined with a non-loopback `--lan-bind-addr`.
- **Docker Engine `>= 28.0.0` requirement (`VH-13`)**:
  - Docker Engine versions prior to `28.0.0` allowed hosts on the same network segment (such as hotel Wi-Fi) to reach container ports published to `127.0.0.1` (Docker port-publishing documentation).
  - Both `scripts/vacation.sh activate` and `scripts/doctor.sh` (when `server_mode == 'vacation'`) query `docker version --format '{{.Server.Version}}'` and **refuse / FAIL** if the Docker Engine major version is `< 28`!
- **Port verification & Ollama bridge check**:
  - `scripts/vacation.sh activate` refuses to start if `LAN_BIND_ADDR` in `.env` is not loopback (`127.0.0.1` or `::1`), and after `docker compose up -d --wait` verifies `docker compose port web 80` reports `127.0.0.1:<port>` (or `[::1]:<port>`), aborting if bound to `0.0.0.0` or `::`.
  - `scripts/doctor.sh` verifies loopback publishing when `server_mode == 'vacation'` and warns if host Ollama listens on `0.0.0.0` (`NFR-SEC-04`).

### 9.2 Handoff Manifest, Version/Schema Parity (`V-6`, `VM-Q1`) & Mid-Trip Upgrade Procedure (`VH-07`)
Every `freeze` + dump produces two sibling mode-`0600` files in `SMARTRSS_HANDOFF_DIR` (default `./handoffs`, mode `0700`, added to `.gitignore`):
- `smartrss-handoff-<handoff_id>-<direction>.dump` (compressed custom-format `pg_dump -Fc`)
- `smartrss-handoff-<handoff_id>-<direction>.manifest.json` (SHA-256 checksummed to detect corruption/truncation — not cryptographically signed, `VH-16`):
  ```json
  {
    "schema_format": 1,
    "direction": "leave",
    "handoff_id": "a7f3c9d0-...",
    "return_freeze_id": null,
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
*(For `direction == "return"`, `return_freeze_id` carries the non-null UUID minted by `handoff freeze` on the laptop, `VH-01`.)*

**Mandatory pre-restore checks on both `leave` (laptop) and `return` (home) (`VM-Q1`)**:
1. `schema_format == 1`, expected `direction`, valid UUID `handoff_id` (and non-null `return_freeze_id` for `direction == "return"`).
2. Actual `.dump` file size equals `dump_bytes`, computed SHA-256 equals `dump_sha256`, and `pg_restore --list` succeeds.
3. Exact release match: `manifest.smartrss_version == target smartrss.__version__` (`VM-Q1`, `V-6`).
4. Exact schema match: `manifest.alembic_head == target alembic head` (`V-6`).
5. Normalized `manifest.embed_model == normalize_ollama_model_tag(target LLM_EMBED_MODEL)`.
6. If any check fails: refuse immediately with actionable message naming both sides' values — **zero** changes made to the target database.

**Mid-Trip Upgrade Procedure (`VM-Q1`, `VH-07`, `VH-07-F1`)**:
- **Normal rule**: Do not upgrade SmartRSS on either machine while a handoff is open.
- **If an urgent release must be applied mid-trip**:
  1. Upgrade the **active vacation laptop** first (`git pull && make backup && make up`), bringing it to the new release `vX.Y.Z`.
  2. Do **not** run `make up` on the frozen home server until you are back on the home LAN ready to return (because `smartrss db migrate` refuses pending migrations on a frozen DB by default).
  3. On return, pull the **exact same release `vX.Y.Z`** on home and rebuild images (`docker compose build api web`). If `vX.Y.Z` adds a migration, run `docker compose run --rm -T api smartrss db migrate --allow-frozen-upgrade` explicitly on home (which upgrades the frozen schema while preserving `server_role = 'frozen'` and `current_seq == frozen_at_seq`), and then run `scripts/vacation.sh return <manifest>` so both code and DB share the exact release and Alembic head.

### 9.3 Dump Security Hygiene, Token Revocation & Laptop Wipe (`V-7`, `VH-14`, `NFR-SEC-07`)
- `umask 077`, directory `chmod 700`, files `chmod 600` (written to `.tmp` then atomically renamed).
- Zero secrets in command-line arguments (`S3`): DB URLs passed strictly via `-e SMARTRSS_TARGET_DATABASE_URL` + `--database-url-env SMARTRSS_TARGET_DATABASE_URL`.
- Transfer between home and laptop uses user-initiated `scp` / `rsync` over SSH on the home LAN (or encrypted USB), never unauthenticated HTTP.
- **Disk encryption guidance**: `scripts/vacation.sh activate` prints a clear recommendation for full-disk encryption (LUKS) on the laptop and runs a best-effort non-fatal `lsblk -no TYPE` check for `crypt`, printing a warning if encryption is not detected.
- **Automatic transfer dump deletion (`V-7`)**:
  - After `vacation.sh activate` succeeds and health check passes on the laptop, it deletes the imported `*-leave.{dump,manifest.json}` files on the laptop.
  - After `vacation.sh return` succeeds and home health check passes, it deletes the imported `*-return.{dump,manifest.json}` files on home (note: if home later runs `rollback`, the laptop still holds its full frozen database and can re-export a fresh return dump at any time via `vacation.sh export-return`, `VH-01`!).
  - `make doctor` warns if any `smartrss-handoff-*.dump` files remain in `SMARTRSS_HANDOFF_DIR` (`./handoffs`).
- **Post-return or post-reclaim laptop database wipe (`VH-14`, `VH-09-F1`, `V-7`)**:
  - Once the owner confirms home is back and healthy (and runs `vacation.sh cleanup-rollback <H>` on home), they run **`scripts/vacation.sh wipe-laptop --confirm-returned`** on the laptop. It verifies the laptop DB is `frozen/vacation` (refuses outright if `active/vacation`!), stops the laptop Compose stack (`docker compose down`), deletes the laptop's `pgdata` volume and any leftover `./handoffs/*` files so the laptop retains zero reading history or token hashes between trips.
  - If a lost laptop is later recovered **after** home already ran emergency `reclaim` (so the laptop DB is still `active/vacation`), run **`scripts/vacation.sh wipe-laptop --confirm-reclaimed`** (which prints a loud permanent-deletion warning, accepts `active/vacation` or `frozen/vacation`, and removes the laptop's Compose stack, `pgdata` volume, and `./handoffs/*` files so the laptop can be reused on future trips, `VH-09-F1`).
- **Lost-laptop token revocation (`VH-14`)**:
  - `smartrss handoff reclaim --confirm-loss` (and `vacation.sh reclaim`) lists all active paired devices (`id`, `name`, `platform`, `last_seen_at`) and supports `--revoke-device <uuid>` (atomic revocation in the same transaction) or prints the exact `smartrss devices revoke <device_id>` command so a stolen/lost laptop's bearer token is immediately invalidated.

---

## 10. Handoff, Return, Cancel-Return, Reclaim & Interrupted-Return/Activation CLI & Scripts

Split cleanly into **in-DB Python CLI primitives** (`backend/src/smartrss/handoff/service.py` + `smartrss handoff ...` in `cli.py`, testable against real PG16 without Docker) and a **host orchestration script** (`scripts/vacation.sh` + `Makefile` targets) following `T10` rules.

### 10.1 In-DB CLI (`smartrss handoff ...`)

| Command | Behavior |
| :--- | :--- |
| `smartrss handoff status [--json]` | Prints `server_role`, `server_mode`, `handoff_id`, `return_freeze_id`, `current_seq`, `frozen_at`, `frozen_at_seq`, `instance_epoch`, `fetch_mode`, `last_fetch_at`, `last_fetch_attempt_at`, `last_fetch_outcome`, `running_jobs_count`, and latest `handoff_events` row. |
| `smartrss handoff freeze [--target-host <label>] [--source-host <label>] [--allow-running-jobs]` | Acquires non-blocking `pg_try_advisory_lock(LOCK_RUN_ONCE)` (**refuses with `EX_TEMPFAIL = 75` if a cron `worker run-once` batch is active**, `VH-06`), `LOCK_SCHEDULER`, `LOCK_LLM_SLOT`, then `sync_state FOR UPDATE`. Refuses if already `frozen` or if any `jobs` have `status = 'running'` (unless `--allow-running-jobs`). For `home`: generates `handoff_id`, snapshots `saved_home_settings` (`llm_chat_model`, `llm_num_ctx`, `fetch_mode`) + `embed_model` + version/head into `handoff_events (status='frozen_out')`, sets `server_role='frozen'`, `frozen_at=now()`, `frozen_at_seq=current_seq`. For `vacation`: verifies existing `handoff_id`, mints a fresh **`return_freeze_id = uuid4()`** (`VH-01`), updates `handoff_events (status='frozen_return', return_freeze_id=..., frozen_return_at=now(), return_seq=current_seq)`, sets `server_role='frozen'`, `return_freeze_id=...`, `frozen_at=now()`, `frozen_at_seq=current_seq`. Prints JSON metadata for manifest creation. |
| `smartrss handoff cancel-return --confirm-home-not-returned` *(VH-01)* | Runs on a `frozen/vacation` laptop to resume vacation mode if a trip is extended or home is unreachable/rolled back. Verifies `server_role == 'frozen'` and `server_mode == 'vacation'`, sets `server_role = 'active'`, `frozen_at = NULL`, `frozen_at_seq = NULL`, `return_freeze_id = NULL`, updates `handoff_events` (`status = 'active_vacation'`, `frozen_return_at = NULL`, `return_seq = NULL`, `return_freeze_id = NULL`). *(Residual risk documented: because home cannot observe a local cancel, never transfer a previously exported return dump after running `cancel-return`; `vacation.sh cancel-return` deletes local return dumps automatically.)* |
| `smartrss handoff activate-vacation --handoff-id <uuid> --embed-model <m> [--fetch-mode manual\|auto\|off] [--database-url-env VAR]` | Validates staging DB is `frozen` (`home`) with matching `handoff_id` and `embed_model`; clears `llm_chat_model`/`llm_num_ctx` to `NULL` (writes `llm_config_audit` `'vacation_activate'`); sets `fetch_mode` (default `manual`) and `manual_fetch_cutoff_at = now()`; pauses active `model_ab_trials`; rotates `instance_epoch`; sets `server_role='active'`, `server_mode='vacation'`, `return_freeze_id=NULL`, `frozen_at=NULL`, `frozen_at_seq=NULL`; updates `handoff_events (status='active_vacation')`. |
| `smartrss handoff verify-return --handoff-id <uuid> [--json]` | Read-only check against home's live frozen DB: asserts `server_role == 'frozen'`, `server_mode == 'home'`, `handoff_id == <uuid>`, `current_seq == frozen_at_seq`, and `handoff_events.status == 'frozen_out'`. Outputs `saved_home_settings` JSON on stdout (no secrets) for `activate-home`. |
| `smartrss handoff activate-home --handoff-id <uuid> --return-freeze-id <uuid> --expected-seq <N> --saved-settings-env VAR [--database-url-env VAR]` | Runs against staging DB (`smartrss_return_<H8>`) **before** DB swap: verifies staging DB has `server_role == 'frozen'`, `server_mode == 'vacation'`, `handoff_id == <uuid>`, `return_freeze_id == <uuid>`, `current_seq == <N>`; restores home's `saved_home_settings` (`llm_chat_model`, `llm_num_ctx`, `fetch_mode`, writes `llm_config_audit` `'vacation_return'`); rotates `instance_epoch`; sets `server_role='active'`, `server_mode='home'`, `handoff_id=NULL`, `return_freeze_id=NULL`, `frozen_at=NULL`, `frozen_at_seq=NULL`; updates `handoff_events (status='returned', returned_at=now(), return_seq=<N>)`. |
| `smartrss handoff reclaim --confirm-loss [--revoke-device <uuid>] [--notes <reason>]` | Emergency reclaim on home when laptop is lost/broken: requires `--confirm-loss`, verifies `server_role == 'frozen'` and `server_mode == 'home'`, marks `handoff_events.status = 'reclaimed'`, `reclaimed_at = now()`, sets `server_role = 'active'`, `handoff_id = NULL`, `frozen_at = NULL`, `frozen_at_seq = NULL` (keeps existing `instance_epoch` per `VM-Q3`). Optionally revokes `--revoke-device` in the same transaction and always prints all remaining active paired devices + `smartrss devices revoke` instructions (`VH-14`). Any later `verify-return` for the reclaimed `handoff_id` is refused loudly. |
| `smartrss handoff history [--limit 10]` | Lists recent `handoff_events` rows. |

### 10.2 Host Script (`scripts/vacation.sh`) & Atomic Activation / Return / Recovery (`VH-01`, `VH-06`, `VH-09`, `VH-14`)

Wrapped by `Makefile` targets `vacation-leave`, `vacation-export-leave`, `vacation-activate`, `vacation-freeze-return`, `vacation-export-return`, `vacation-cancel-return`, `vacation-return`, `vacation-reclaim`, `vacation-rollback`, `vacation-resume-aborted-return`, `vacation-cleanup-rollback`, and `vacation-wipe-laptop`:

1. **Departure on Home (`scripts/vacation.sh leave [--target-host colombo]` & `export-leave`, `VH-06-F1`)**:
   - Lists all paired devices (`last_seen_at`) and prints a clear reminder to: (1) upgrade all paired clients to `v1.1+` (`VH-11`), and (2) sync the laptop client until `0 queued`.
   - Records which of `api` and `worker` were running before stopping them (`docker compose ps --status running --services`), then stops **both `worker` AND `api`** (`docker compose stop worker api`, `VH-06`, clean 40 s grace drain).
   - Runs `docker compose run --rm -T --no-deps api smartrss handoff freeze --target-host ...` (refuses cleanly if cron `LOCK_RUN_ONCE` is held, `VH-06`).
     - **Failure recovery if `freeze` refuses (`VH-06-F1`)**: automatically restarts whichever of `api` and `worker` were running before `leave` started, leaving home running cleanly in its prior state before exiting non-zero.
   - Dumps PostgreSQL (`pg_dump -Fc`) to `./handoffs/smartrss-handoff-<H>-leave.dump.tmp` (`mode 0600`), verifies `pg_restore --list`, computes SHA-256, atomically moves `.dump` and `.manifest.json` into place.
     - **Failure recovery if `pg_dump` / manifest fails *after* `freeze` committed (`VH-06-F1`)**: starts **only `api`** (never `worker`, preserving frozen read-only mode) and prints the exact retry command: **`scripts/vacation.sh export-leave`**.
   - Restarts `api` (`docker compose start api`) so `db`, `api`, and `web` stay running in frozen read-only mode (`Q2`, `Q8`).
   - **`scripts/vacation.sh export-leave`**: Symmetric counterpart to `export-return` (`VH-06-F1`) — when home is already `frozen/home`, re-exports `*-leave.{dump,manifest.json}` using the existing `handoff_id` and `frozen_at_seq` without needing a new freeze.
2. **Activation on Laptop (`scripts/vacation.sh activate <manifest.json>`) — 5-Step Interruption-Safe Protocol (`VH-09`, `VH-09-F1`, `VH-13`)**:

| Step | Action | State If Interrupted Here | Recovery / Guard |
| :--- | :--- | :--- | :--- |
| **1. Pre-flight & mid-trip guard** | Verify Docker Engine `>= 28.0.0` (`VH-13`), `LAN_BIND_ADDR` is loopback (`V-3`), LUKS warning check (`V-7`), manifest (`direction == 'leave'`, SHA-256, exact version, Alembic head, embed model, `V-6`). Inspect existing `$POSTGRES_DB` (if present): **(a)** if `server_mode == 'vacation'`, `server_role == 'active'`, AND **`handoff_id == manifest.handoff_id`**, skip Steps 2–4 and jump straight to Step 5 (which runs `docker compose up -d --wait` first, `VH-09-F1`, `VH-09-F2`); **(b)** otherwise if `server_mode == 'vacation'` (different `handoff_id`, or `frozen/vacation`), **refuse outright** instructing the operator to finish returning or run `scripts/vacation.sh wipe-laptop --confirm-returned` (or `--confirm-reclaimed` after an emergency reclaim at home, `VH-09-F1`). | Existing DB untouched. | Safe retry after fixing pre-flight issue. |
| **2. Restore staging** | Drop any stale `smartrss_vac_stage_<H8>`, `createdb smartrss_vac_stage_<H8>`, `pg_restore` into `smartrss_vac_stage_<H8>`, verify `alembic_version`, `DRILL_TABLES`, and `pgvector`. | Existing DB untouched. | Drops partial `smartrss_vac_stage_<H8>` and retries cleanly. |
| **3. Activate staging** | Run `smartrss handoff activate-vacation` against `smartrss_vac_stage_<H8>` (`--database-url-env`, `S3`). | Existing DB STILL untouched. | Drops partial `smartrss_vac_stage_<H8>` and retries cleanly. |
| **4. Atomic DB swap** | `docker compose stop api worker`; terminate connections; if `$POSTGRES_DB` exists (non-vacation), `ALTER DATABASE $POSTGRES_DB RENAME TO smartrss_pre_activate_<H8>` (never silently dropped, `VH-09`); `ALTER DATABASE smartrss_vac_stage_<H8> RENAME TO $POSTGRES_DB`; `docker compose up -d --wait`. | If interrupted between renames: `$POSTGRES_DB` missing while `smartrss_vac_stage_<H8>` (already `active_vacation` for `H`) exists! If interrupted after the second rename before `up` completes: `$POSTGRES_DB` is `active/vacation` for `H` while `api`/`worker` remain stopped. | **Recovery detector** at start of `activate` detects missing `$POSTGRES_DB` + activated `smartrss_vac_stage_<H8>` and completes the rename + Step 5. If `$POSTGRES_DB` is already `active/vacation` for `H`, Step 1(a) jumps straight to Step 5 (which starts the stack via `docker compose up -d --wait`, `VH-09-F2`). |
| **5. Start stack, verify & cleanup (`VH-09-F2`)** | Run `docker compose up -d --wait` (idempotent if already up; guarantees containers are started when Step 1(a) resumes after an interruption between the second rename and `up`, `VH-09-F2`), verify `/api/v1/health` (`server_role == 'active'`, `server_mode == 'vacation'`), verify `docker compose port web 80` is strictly `127.0.0.1:<port>` or `[::1]:<port>` (`V-3`), delete imported `*-leave.{dump,manifest.json}` (`V-7`), and print the command to point the laptop client at `http://localhost:8080`. | Vacation server is live and healthy. | Re-running `activate` hits Step 1(a) (`active/vacation` + matching `handoff_id`) and re-runs Step 5 idempotently (`VH-09-F1`, `VH-09-F2`). |

3. **Freeze & Re-Export / Cancel on Laptop (`VH-01`, `VH-06`, `VH-06-F1`)**:
   - **`scripts/vacation.sh freeze-return`**: Reminds user to sync (`0 queued`), records which of `api`/`worker` were running, stops **both `worker` and `api`**, runs `smartrss handoff freeze` (mints fresh `return_freeze_id`), exports mode-`0600` `*-return.{dump,manifest.json}`, restarts `api` in frozen read-only mode. **Failure recovery (`VH-06-F1`)**: if `freeze` refuses, automatically restarts whichever of `api`/`worker` were running; if `dump` fails after `freeze` committed, starts only `api` and prints `scripts/vacation.sh export-return`.
   - **`scripts/vacation.sh export-return`**: When laptop is already `frozen/vacation`, re-exports `*-return.{dump,manifest.json}` using its existing `handoff_id`, `return_freeze_id`, and `frozen_at_seq` without needing a new freeze (`VH-01`, `VH-06-F1`).
   - **`scripts/vacation.sh cancel-return --confirm-home-not-returned`**: Stops `api`, runs `smartrss handoff cancel-return --confirm-home-not-returned`, deletes any local `*-return.{dump,manifest.json}` files on the laptop, restarts `api` and `worker` (`active/vacation`, `VH-01`).
4. **Atomic Return on Home (`scripts/vacation.sh return <manifest.json> [--yes]`) — 5-Step Interrupted-Return-Safe Protocol (`VH-01-F1`)**:

| Step | Action | State If Interrupted Here | Recovery on Re-running `vacation.sh return <manifest>` |
| :--- | :--- | :--- | :--- |
| **1. Pre-flight & confirmation** | Validate manifest (`direction == 'return'`, non-null `return_freeze_id`, SHA-256, exact version, Alembic head, embed model) + `smartrss handoff verify-return` on home's frozen `$POSTGRES_DB` (`handoff_id == H`, `current_seq == frozen_at_seq`). Display `source_host`, `handoff_id`, `return_freeze_id`, `frozen_at`, and `frozen_at_seq`, and prompt for interactive confirmation (`[y/N]`, skippable with `--yes` in scripts/tests) to guard against restoring an older pre-`cancel-return` copy (`VH-01-F1`). | Home `$POSTGRES_DB` untouched, still `frozen`. | Clean retry from Step 1. |
| **2. Restore staging** | Drop any stale `smartrss_return_<H8>`, `createdb smartrss_return_<H8>`, `pg_restore` dump into `smartrss_return_<H8>`, verify `alembic_version`, `DRILL_TABLES`, and `pgvector`. | Home `$POSTGRES_DB` untouched, still `frozen`. | Drops partial `smartrss_return_<H8>` and retries cleanly. |
| **3. Activate staging** | Run `smartrss handoff activate-home` against `smartrss_return_<H8>` (checking `handoff_id`, `return_freeze_id`, `expected_seq`; passing URL and saved settings strictly via env vars, `S3`). | Home `$POSTGRES_DB` STILL untouched, still `frozen`. | Drops partial `smartrss_return_<H8>` and retries cleanly. |
| **4. Atomic DB swap** | `docker compose stop api worker`; terminate connections; `ALTER DATABASE $POSTGRES_DB RENAME TO smartrss_pre_return_<H8>`; `ALTER DATABASE smartrss_return_<H8> RENAME TO $POSTGRES_DB`; `docker compose up -d --wait`. | If interrupted between the two `ALTER DATABASE` statements: `$POSTGRES_DB` does not exist while both `smartrss_pre_return_<H8>` and `smartrss_return_<H8>` exist! If interrupted after the second rename before `up` completes: `$POSTGRES_DB` is `returned` while `api`/`worker` remain stopped. | **Recovery detector** checks DB catalog at start of `vacation.sh return`: if `$POSTGRES_DB` is absent and `smartrss_pre_return_<H8>` + `smartrss_return_<H8>` exist (and `smartrss_return_<H8>` has `handoff_events(H).status == 'returned'`), resumes directly at the second `ALTER DATABASE` + Step 5. If `$POSTGRES_DB` already has `handoff_events(H).status == 'returned'`, proceeds directly to Step 5 (which runs `docker compose up -d --wait` first, `VH-09-F2`). |
| **5. Start stack, verify & cleanup (`VH-09-F2`)** | Run `docker compose up -d --wait` (idempotent if already up; guarantees containers are started when resuming after an interruption between the second rename and `up`, `VH-09-F2`), then verify `/api/v1/health` through `web` (`server_role == 'active'`, `server_mode == 'home'`). Delete transfer `*-return.{dump,manifest.json}` on home (`V-7`). Keep `smartrss_pre_return_<H8>` inside PostgreSQL for rollback until `cleanup-rollback`, and remind user to run `vacation.sh wipe-laptop --confirm-returned` on the laptop once confirmed (`VH-14`). | Return is live and healthy. | Idempotent re-start + re-check + dump cleanup. |

5. **Post-Return Rollback, Resume, Cleanup, Reclaim & Laptop Wipe (`VH-01`, `VH-01-F2`, `VH-01-F3`, `VH-09-F1`, `VH-14`)**:
   - **`scripts/vacation.sh rollback <handoff_id>` (interruption-safe, `VH-01-F2`)**:
     - Checks DB catalog first: (a) **between-renames recovery**: if `$POSTGRES_DB` is missing while both `smartrss_aborted_return_<H8>` and `smartrss_pre_return_<H8>` exist, completes `ALTER DATABASE smartrss_pre_return_<H8> RENAME TO $POSTGRES_DB` + restarts `api`/`web`; (b) **idempotent already-rolled-back**: if `$POSTGRES_DB` is already `frozen/home` for `H` and `smartrss_aborted_return_<H8>` exists, ensures `api`/`web` are running and exits `0`; (c) **normal path**: stops `api`/`worker`, terminates connections, drops any older `smartrss_aborted_return_<H8>` (only after verifying both `$POSTGRES_DB` and `smartrss_pre_return_<H8>` exist so a second rollback never collides or loses data, `VH-01-F2`), renames `$POSTGRES_DB` → `smartrss_aborted_return_<H8>` and `smartrss_pre_return_<H8>` → `$POSTGRES_DB`, restarts `api`/`web`, and prints the three next options: (1) `vacation.sh resume-aborted-return <H> --confirm-laptop-still-frozen` *(only if you did NOT run `cancel-return` on the laptop)*, (2) `vacation.sh export-return` on laptop + `vacation.sh return` on home, or (3) `vacation.sh cancel-return --confirm-home-not-returned` on laptop.
   - **`scripts/vacation.sh resume-aborted-return <handoff_id> --confirm-laptop-still-frozen` (interruption-safe, `VH-01-F2`, `VH-01-F3`)**:
     - **Requires explicit `--confirm-laptop-still-frozen` flag (`VH-01-F3`)**: refuses non-zero without the flag and prints an explicit `V-1` split-brain warning explaining that home cannot observe whether `vacation.sh cancel-return` was run on the laptop — resuming the aborted return after `cancel-return` would leave both home and laptop active simultaneously with silently diverging histories. Only pass `--confirm-laptop-still-frozen` after confirming the laptop is still frozen (or powered off / not cancelled).
     - Checks DB catalog first: (a) **between-renames recovery**: if `$POSTGRES_DB` is missing while both `smartrss_pre_return_<H8>` and `smartrss_aborted_return_<H8>` exist, completes `ALTER DATABASE smartrss_aborted_return_<H8> RENAME TO $POSTGRES_DB` + starts `api`/`worker`/`web`; (b) **idempotent already-resumed**: if `$POSTGRES_DB` already has `handoff_events(H).status == 'returned'` and `smartrss_pre_return_<H8>` exists, ensures stack is running and exits `0`; (c) **normal path**: stops `api`/`worker`, terminates connections, drops any stale `smartrss_pre_return_<H8>` (only after verifying both `$POSTGRES_DB` and `smartrss_aborted_return_<H8>` exist), renames `$POSTGRES_DB` (`frozen`) → `smartrss_pre_return_<H8>` and `smartrss_aborted_return_<H8>` → `$POSTGRES_DB`, restarts `api`/`worker`/`web`, and verifies health.
   - **`scripts/vacation.sh cleanup-rollback <handoff_id>`**: Drops `smartrss_pre_return_<H8>` (and any `smartrss_aborted_return_<H8>`) once the operator is satisfied with the return.
   - **`scripts/vacation.sh reclaim --confirm-loss [--revoke-device <uuid>]`**: Runs `smartrss handoff reclaim`, starts `worker`, verifies `/api/v1/health` reports `server_role == 'active'`, `server_mode == 'home'`, and prints paired devices for revocation (`VH-14`).
   - **`scripts/vacation.sh wipe-laptop (--confirm-returned | --confirm-reclaimed)` (`VH-14`, `VH-09-F1`)**: With `--confirm-returned`, verifies laptop DB is `frozen/vacation` (refuses `active/vacation`); with `--confirm-reclaimed`, accepts `active/vacation` or `frozen/vacation` with a permanent-deletion warning so a recovered laptop can be cleaned after emergency reclaim at home. Stops the laptop Compose stack (`docker compose down`), deletes the `pgdata` volume, and deletes leftover `./handoffs/*` files (`V-7`).

---

## 11. Client UI Specification (`FR-VAC-07`, `VH-04`, `VH-16`)

1. **`"Vacation server"` badge (`TopBar.tsx` & `SystemHealthView.tsx`)**:
   - Rendered (`data-testid="vacation-server-badge"`, sky/teal pill) next to the SmartRSS title in `TopBar` and on the version line in `SystemHealthView` whenever `serverMode === "vacation"`.
2. **Mode-aware frozen status & banner (`StatusPill.tsx`, `AlertStrip.tsx`, `VH-16`)**:
   - `StatusPill`: displays `"Frozen (Read-Only)"` (`data-testid="status-pill"`) when `connectionState === "server_frozen"`.
   - `AlertStrip`: displays an amber informational banner (`data-testid="server-frozen-banner"`) whose text adapts to `serverMode`:
     - `serverMode === "home"`: *"Home server is frozen for a vacation handoff (read-only). You can keep reading — local changes are queued and will sync automatically when home resumes."*
     - `serverMode === "vacation"`: *"Vacation server is frozen for return (read-only). Finish returning to home or cancel return to resume editing."*
3. **Fetch Control UI (`§5.1`, `Q7`, `VH-04`, `VH-04-F1`, `VH-04-F2`)**:
   - Client derives `fetchInProgress` directly from synced `app_settings.active_fetch_wave_expires_at` (`Boolean(expiresAt && Date.parse(expiresAt) > nowMs - clockDriftMs)`, where `clockDriftMs = computeClockDriftMs(...) = client - server`, so `nowMs - clockDriftMs` is estimated server time, `VH-04-F2`), ticking every 15 s (or expiring at `expiresAt`) so `"Fetching…"` clears and `"Fetch now"` re-enables automatically on expiry even if the worker is stopped (`VH-04-F1`), and immediately whenever `settle_active_fetch_wave()` clears `active_fetch_wave_expires_at = NULL`.
   - **Settings → Fetching card** (online-only when `server_role === "active"`) & **System Health**:
     - Segmented control / radio for `fetch_mode`: **Automatic** (`auto`) | **Manual** (`manual`) | **Off** (`off`), calling `PATCH /api/v1/settings`.
     - Explicit **"Fetch now"** button (`data-testid="fetch-now-btn"`, disabled when `fetch_mode === "off"` or `!isOnline` or `fetchInProgress`), calling `POST /api/v1/system/fetch-now`.
     - Displays `Fetching… (X/Y)` while `fetchInProgress` is true; otherwise displays `Last fetch: <relative time>` from **`last_fetch_at`** (the last confirmed successful poll, or `"Never"` if never succeeded) alongside outcome pill (`"Partial: 22/25"`, `"Failed"`, `"No internet"`, `"Captive portal detected"` with `last_fetch_error` tooltip and `last_fetch_attempt_at` timestamp when the latest attempt failed, `VH-04`).
   - **TopBar quick control (when `serverMode === "vacation"` OR `fetch_mode !== "auto"`)**:
     - Compact cluster (`data-testid="topbar-fetch-control"`) showing mode + live `"Fetching…"` or `last_fetch_at` age (`Manual · 2h ago`, `Manual · Never`, or `Fetching off`) + outcome indicator and a 1-click **`Fetch now`** button (hidden in `off` mode), surfacing inline feedback if `"Fetch now"` returns `no_internet` or `captive_portal`.

---

## 12. Critical Modules & Coverage Gates (`T3`)

Add to `CRITICAL_MODULES` (`>= 90%` line + branch coverage) in `scripts/check-critical-coverage.py`:
- `src/smartrss/handoff/service.py` (freeze, cancel-return, activate-vacation, verify-return, activate-home, reclaim, manifest validation, per-machine settings save/restore)
- `src/smartrss/security/connectivity.py` (`ConnectivityChecker`, coalesced forced probes, captive-portal & two-endpoint classification)
- `src/smartrss/worker/sleep_monitor.py` (`SleepResumeMonitor` wall-vs-monotonic jump detection & recovery actions)

Existing critical modules updated and kept `>= 90%`:
- Backend: `security/middleware.py`, `db/sync_log.py`, `jobs/queue.py`, `sync/service.py`, `worker/stages/poll_feed.py`, `worker/stages/extract_content.py`, `worker/stages/mini_research.py`, `worker/stages/fetch_audio.py`, `llm/config_service.py`
- Frontend (`CRITICAL_90` in `scripts/check-frontend-coverage.mjs`): `src/sync/engine.ts`, `src/sync/outbox.ts`, `src/sync/probe.ts`

---

## 13. Verification & Test Plan (`VM-T01`–`VM-T19`, `VH-15`, `VH-16`)

Every automated test-matrix row (`VM-T01`–`VM-T18`) maps to at least one automated test run by `make check`, `make test-e2e`, or **`make test-vacation-docker`** (`T2`, `VH-15-F1`); `VM-T19` is the pre-trip real-hardware manual acceptance check (`VH-15`). Real PostgreSQL 16 (`db-test`) is used for all DB/sync/handoff integration tests; HTTP/probe boundaries use deterministic fixtures raising real `httpcore` / `SafeHttpError` classes (`T7`).

### 13.1 Full Round-Trip, Reclaim, Cancel-Return & Interrupted Return/Activation Tests *(Mandatory)*

| ID | Scenario | Layer | Key Assertions |
| :--- | :--- | :--- | :--- |
| **`VM-T01`** | **Full round-trip handoff → away → return** | Real-PG integration (2 isolated PG databases + real `pg_dump`/`pg_restore`) | Home seeds feeds, items, embeddings, clusters, feedback, saved settings (`qwen3.5`, `num_ctx=32768`, `fetch_mode='auto'`) + active `model_ab_trials`. Home freezes (`V-1`) → dumps + manifest → laptop validates manifest (`V-6`) → restores → activates vacation (`fetch_mode='manual'`, model/ctx `NULL`, trial paused, epoch rotated `E_vac`). While away, laptop runs `"Fetch now"` ingesting new items, enriches with `gemma4:26b`, marks reads/stars/feedback/notes, freezes for return (fresh `return_freeze_id`) → dumps + manifest → home verifies `handoff_id` & `current_seq == frozen_at_seq` → restores into `smartrss_return_<H8>` → verifies `DRILL_TABLES` + `pgvector` → activates home (`E_ret`, home's `qwen3.5`/`32768`/`auto` restored, `llm_config_audit` boundary recorded) → swaps DB keeping `smartrss_pre_return_<H8>` → all pre-trip + vacation items/enrichments/votes present, transfer dumps deleted (`V-7`). |
| **`VM-T02`** | **Emergency reclaim, device revocation & stale-return refusal (`VM-Q3`, `VH-14`)** | Real-PG integration | Home freezes (`H`) → laptop activates & diverges → home runs `handoff reclaim --confirm-loss --revoke-device <laptop_dev>` → home returns to `active` (`mode='home'`, `handoff_id=NULL`, `handoff_events.status='reclaimed'`, `instance_epoch` **preserved**, pre-trip data intact, lost laptop token revoked, remaining active devices printed). Later attempting `verify-return` / `return` with the laptop's dump for `H` is **refused** loudly with zero change to home. |
| **`VM-T03`** | **Interrupted return/activation, `cancel-return`, `rollback` & freeze/dump failure recovery (`VH-01`, `VH-01-F1`, `VH-01-F2`, `VH-01-F3`, `VH-06-F1`, `VH-09`, `VH-09-F1`, `VH-09-F2`)** | Real-PG integration + script test | **(a)** Return interrupted at pre-flight (corrupted SHA-256 or mismatched `handoff_id`/dump-vs-manifest `return_freeze_id`), **(b)** mid-`pg_restore` into `smartrss_return_<H8>`, **(c)** after `activate-home` before DB swap, **(d)** *between* the two `ALTER DATABASE` renames (`$POSTGRES_DB` missing while `smartrss_pre_return_<H8>` and `smartrss_return_<H8>` both exist) **AND** *after* the second rename before `docker compose up -d --wait` (containers still stopped while `$POSTGRES_DB` is already `returned`, `VH-09-F2`): verify home stays untouched in (a)–(c) and re-running `return` starts the stack via Step 5 and succeeds in all cases. **(e) `cancel-return` (`VH-01`, `VH-01-F1`)**: laptop `freeze-return` → `cancel-return --confirm-home-not-returned` → local return dumps deleted → laptop fetches/mutates → `freeze-return` (new `return_freeze_id`) → `return` prints freeze timestamp & prompts for confirmation → succeeds; verify mismatched dump/manifest `return_freeze_id` AND any dump attempted after a completed return are refused. **(f) `rollback` & `resume-aborted-return` recovery (`VH-01`, `VH-01-F2`, `VH-01-F3`)**: `return` → `rollback` → verify `resume-aborted-return <H>` **refuses without `--confirm-laptop-still-frozen`** (non-zero exit with split-brain warning, home stays frozen, `VH-01-F3`), then both `(i)` `resume-aborted-return <H> --confirm-laptop-still-frozen` AND `(ii)` `export-return` on laptop → `return` again succeed with all trip data present; verify interrupted `rollback` (between renames), interrupted `resume-aborted-return` (between renames), and a second `rollback` when `smartrss_aborted_return_<H8>` already exists all recover cleanly. **(g) Activation protection & recovery (`VH-09`, `VH-09-F1`, `VH-09-F2`)**: interrupted `activate` between renames recovers cleanly; interrupted `activate` *after* the second rename before `docker compose up -d --wait` (containers still stopped while `$POSTGRES_DB` is already `active/vacation` for `H`) hits Step 1(a) → Step 5, starts the stack, verifies health + loopback port, and succeeds (`VH-09-F2`); interrupted `activate` after Step 4 (stack already up, before Step 5) skips restore and completes Step 5 idempotently (`active/vacation` + matching `handoff_id`); repeated `activate` with a *different* `handoff_id` or `frozen/vacation` is refused citing `wipe-laptop`; pre-existing non-vacation DB is renamed, never silently dropped. **(h) Refused freeze / failed dump (`VH-06-F1`)**: refused `leave`/`freeze-return` (e.g., `LOCK_RUN_ONCE` held) restarts previously running `api`/`worker`; failed `pg_dump` after `freeze` committed restarts only `api` and recovers via `export-leave` / `export-return`. |

### 13.2 Sleep / Suspend-Resume & Offline / Bad-Network / Captive-Portal Tests *(Mandatory)*

| ID | Scenario | Layer | Key Assertions |
| :--- | :--- | :--- | :--- |
| **`VM-T04`** | **Laptop sleep / suspend-resume recovery (incl. reaper-first race & wave settlement, `VH-10`, `VH-04-F1`)** | Backend unit + real-PG daemon integration (injectable wall & monotonic clocks) | Daemon runs with active `SafeHttpClient` pool, cached `online` connectivity check, active `manual` fetch wave, open `scheduler_window` row, and in-flight jobs. Advance wall clock by `+6 h` while monotonic clock advances `+0.1 s`: **(a)** invoke `_reaper_loop` pass *before* any supervisor tick runs (`VH-10`) → `SleepResumeMonitor` detects sleep immediately and refunds attempts on own expired leases (zero false dead-letters); **(b)** verify `SafeHttpClient` pools recycled (`L11`), `ConnectivityChecker` cache invalidated, `settle_active_fetch_wave(reason="host_sleep")` clears `active_fetch_wave_id` + `active_fetch_wave_expires_at`, sets outcome, emits `app_settings` sync event (so `"Fetch now"` becomes usable again, `VH-04-F1`), and advances `manual_fetch_cutoff_at` (pre-sleep wave and interactive jobs do NOT auto-resume on wake), pre-sleep `pipeline_runs` `finished_at` capped at `window_end` with `host_sleep` note, and zero feed `consecutive_errors`. |
| **`VM-T05`** | **Offline startup, poor Wi-Fi, home no-probe (`VM-Q2`) & cross-container wave backoff reset (`VH-05`)** | Backend unit + real-PG worker integration | **(a) `VM-Q2` home mode**: while `server_mode='home'` and feeds succeed, scheduler dispatches polls with **zero** connectivity probe requests issued; when a feed fails connectivity, probe fires once and protects feeds. **(b) Vacation offline**: both probe URLs fail DNS/connect → scheduler dispatches `0` polls; `"Fetch now"` returns `{status: "no_internet", enqueued_polls: 0}`, updates `last_fetch_attempt_at` and `last_fetch_outcome='no_internet'` while leaving `last_fetch_at` unchanged (`VH-04`), `0` feed errors. **(c) Mid-wave drop**: feed #1 succeeds, Wi-Fi drops before feed #2 → coalesced forced check sees `no_internet` → feed #2 `consecutive_errors=0`, `health_state='healthy'`, `next_fetch_at` unchanged, job released without attempt (`L9`), `stage_metrics.status='skipped'`, manual wave cleared. **(d) Catch-up & `VH-05` cross-container reset**: two separate `ConnectivityChecker` instances (API + worker), worker in 300 s backoff; API's `"Fetch now"` writes new `active_fetch_wave_id` → worker resets backoff and claims wave on the very next tick. **(e)** Single-feed timeout while probe is `online` still increments `consecutive_errors`; single probe URL down while second returns `204` stays `online`. |
| **`VM-T06`** | **Captive portal interception (`V-4`, `VH-03`, `VH-16`)** | Backend unit + real-PG integration | Test all captive-portal paths using `SafeHttpClient(max_redirects=0)`: **(a)** probe `302` → `TooManyRedirectsError` → `captive_portal`, **(b)** probe DNS hijacked to `192.168.1.1` → `SSRFBlockedError` → `captive_portal`, **(c)** probe `200 text/html` login page, **(d)** mid-wave feed errors: private-IP DNS hijack (`SSRFBlockedError`), redirect to private login page (`SSRFBlockedError`), HTTP `511` / `403`, `TooManyRedirectsError`, and malformed portal HTML (`http://` & `https://`) — verify 4 concurrent failing slots coalesce onto 1 forced probe, `last_fetch_outcome='captive_portal'`, `0` feed error bumps, feed title/URL untouched, zero SSRF leaks (`S2`). **(e) Online counterpart (`VH-03`)**: when forced check returns `online`, a feed that genuinely triggers `SSRFBlockedError` or `403` STILL increments `consecutive_errors` and backs off normally. |
| **`VM-T07`** | **Outbound stage drop in `extract_content`, `mini_research`, `fetch_audio` (`V-4`, `VH-03`)** | Real-PG integration | Mid-wave network loss or captive portal (`SSRFConnectionError`, `SafeHttpTimeoutError`, `SSRFBlockedError`, `511`) during `extract_content`, `mini_research`, and `fetch_audio` releases jobs without consuming attempts and preserves `extraction_status`, prior `ok` `research_sources` (`D9`), and `transcript_status`. |

### 13.3 Read-Only Other Clients (`Q8`), Pre-Push Epoch Safety (`V-2`, `VH-08`, `VH-11`) & Role Guard (`V-1`, `VH-06`, `VH-07`, `VH-12`)

| ID | Scenario | Layer | Key Assertions |
| :--- | :--- | :--- | :--- |
| **`VM-T08`** | **Other client read-only while frozen + post-return replay (incl. bootstrap-first & `>5,000` cap, `Q8`, `V-2`, `VH-08`)** | Backend PG integration + Frontend Vitest (`engine.ts`/`outbox.ts`) | **(a)** Other client synced at `(E_home, seq=100)`. Home freezes → client enters `server_frozen` (zero errors, zero quarantine, zero `attempts` bump), can still pull deltas up to `frozen_at_seq` & search. User queues `item_set_state`, `item_set_starred`, scoped `item_mark_bulk_read` (`scope='feed'`, `epoch=E_home`, `captured_item_ids=[D, E]`), `item_feedback`, `feed_instruction_add`, and `feed_set_field`. Home returns with `E_ret` (including new vacation articles `F, G` and laptop edits). Client sends `expected_epoch=E_home` → `409 epoch_mismatch` (zero drops) → `prepareOutboxForRestore` (rewrites scoped bulk read to `scope='items'` `[D, E]`) + `bootstrap (E_ret)` + `flushOutbox (expected_epoch=E_ret)` → LWW merges cleanly, new articles `F, G` remain `unread`. **(b) Bootstrap-first path (`VH-08`)**: pending forced resync / interrupted bootstrap runs before `flushOutbox` when epoch changes `E_home → E_ret` → `runStreamingBootstrap` still runs `prepareOutboxForRestore`, preserving the scoped bulk mark-read! **(c) `> 5,000` IDs cap (`VH-08`)**: scoped bulk mark-read with `> 5,000` captured IDs is cleared with an informational toast and does not fail sync. |
| **`VM-T09`** | **Wrong-order laptop client switch (`V-2`) & un-upgraded `1.0` client protection (`VH-11`)** | Frontend Vitest + Backend PG integration | **(a)** Laptop client has un-flushed mutation for laptop-only item `F`, switches to still-frozen home → `503 server_frozen` preserves outbox intact. **(b)** Home runs return (`E_ret`, containing `F`) → `409 epoch_mismatch` → bootstrap → flushes `F` cleanly. **(c)** Home reclaims instead (`E_home`, no `F`) → `409` → bootstrap → pre-trip mutations apply, `F` cleanly rolls back with toast. **(d) `1.0` client omitting `expected_epoch` (`VH-11`)**: `POST /api/v1/sync/push` returns `422` requiring upgrade, and a `1.0`-style outbox (1 row or N rows) halts in `sync_error` with zero rows quarantined or deleted. |
| **`VM-T10`** | **V-1 freeze enforcement, non-synced serialization (`VH-06`), default-deny CLI (`VH-07`, `VH-07-F1`) & unauthenticated `503` (`VH-12`)** | Real-PG concurrency + CLI introspection + script test | **(a)** Barrier-forced overlap between in-flight `SyncLogWriter.record()` AND non-synced `POST /api/v1/devices/{id}/revoke` (`VH-06`) vs `handoff freeze` (retries disabled): every mutation commits before freeze (present in dump) or aborts with `503 server_frozen`; `LOCK_RUN_ONCE` held refuses `freeze` cleanly (`EX_TEMPFAIL`). **(b)** Unauthenticated `POST` while frozen returns `503` containing `error_code`, `server_role`, `server_mode` and **neither** `handoff_id` nor `frozen_for_host` (`VH-12`). **(c)** All frozen write surfaces verified: `GET` auth skips `devices.last_seen_at` (`C6`), `claim_next_job` returns `None`, `run_scheduler_tick` enqueues `0`, `run_worker_once` exits `0` (`skipped_frozen`) with `0` `pipeline_runs` rows, `_run_window_loop` inserts `0` rows. **(d) CLI introspection, `db migrate` & `setup-server.sh` (`VH-07`, `VH-07-F1`)**: walk every registered Typer command in `cli.app` verifying every non-allow-listed command fails `75` on frozen DB; verify `db migrate` exits `0` at head, refuses pending migrations without `--allow-frozen-upgrade`, and with `--allow-frozen-upgrade` upgrades schema while preserving `server_role='frozen'` and `current_seq == frozen_at_seq`; run `setup-server.sh` against a frozen DB verifying backfills are skipped and services start cleanly. |

### 13.4 Fetch Control (`§5.1`, `VH-02`, `VH-04`, `VH-04-F1`), Per-Machine Settings (`V-5`), Security (`V-3`/`V-6`/`V-7`/`VH-13`/`VH-14`), UI & Real-Compose E2E (`VH-15`, `VH-15-F1`)

| ID | Scenario | Layer | Key Assertions |
| :--- | :--- | :--- | :--- |
| **`VM-T11`** | **`fetch_mode` gating, unified manual authorization (`VH-02`) & unified wave settlement (`VH-04`, `VH-04-F1`)** | Real-PG integration | **(a)** `manual` blocks background `poll_feed` and pre-cutoff/expired outbound jobs while allowing `"Fetch now"` wave propagation (`poll_feed → extract_content → cluster_item → mini_research`) and local LLM/embedding/expiration stages; `off` hard-blocks all 4 `OUTBOUND_FETCH_JOB_TYPES` and rejects `POST /system/fetch-now` with `409 fetch_mode_off` while local LLM continues; `fetch_mode` survives restart. **(b) `VH-02` stranding fixes**: an explicit `Dig Deeper` (`user_request`) and `Transcribe episode` (`fetch_audio`) job goes offline past 15 min (or past `manual_fetch_cutoff_at`) — verify BOTH `(i)` clicking the action again (merge into queued + rerun on running) AND `(ii)` clicking `"Fetch now"` re-authorize and run the job. **(c) `VH-04` & `VH-04-F1` unified wave settlement**: verify (i) wave where all feeds fail (`last_fetch_at` unchanged, `outcome='failed'`, `active_fetch_wave_expires_at=NULL`, sync event emitted), (ii) wave where some feeds fail (`last_fetch_at` updated, `outcome='partial'` with counts), (iii) wave with skipped/paused feeds (`active_fetch_wave_skipped` settles wave immediately without waiting 30 min), (iv) worker restart settles pre-restart wave and emits sync event, (v) switching `fetch_mode` to `'off'` mid-wave settles wave and clears `active_fetch_wave_expires_at`, (vi) wave with worker stopped (`active_fetch_wave_expires_at` non-null, `last_fetch_at` unchanged, settles `failed` on expiry), and (vii) offline attempt (`last_fetch_at` unchanged, `last_fetch_attempt_at` updated, `outcome='no_internet'`). |
| **`VM-T12`** | **Per-machine settings & `llm_config_audit` revert boundary (`V-5`)** | Real-PG integration | Home with `llm_chat_model='qwen3.5'`, `llm_num_ctx=32768`, `fetch_mode='auto'` and active `model_ab_trials` → laptop activates with `NULL`/`NULL`/`manual` (inheriting laptop `.env` `gemma4:26b`/`8192`) and trial paused (`vacation_handoff`). User changes laptop model in Settings (`set` audit row). On return home, `qwen3.5`/`32768`/`auto` are restored, `vacation_return` audit row written, and `get_llm_config_state().can_revert` is `False` (never reverts across machines). |
| **`VM-T13`** | **Loopback binding & Docker Engine `>= 28.0.0` gate (`V-3`, `VH-13`)** | Unit + shell script tests (`T10`) | `Settings` & `_render_env.py` accept valid IPv4/IPv6 `LAN_BIND_ADDR`, reject invalid strings/ports; `setup-server.sh --vacation` sets `127.0.0.1` + loopback `ALLOWED_HOSTS`/`CORS_ALLOW_ORIGINS` and rejects non-loopback; `vacation.sh activate` refuses non-loopback `.env`, refuses stubbed Docker Engine `27.5.1` (`VH-13`, accepts `28.0.0`/`29.1.3`), and fails if `docker compose port web 80` reports `0.0.0.0`. |
| **`VM-T14`** | **Version, Alembic head, checksum & embed-model parity (`V-6`, `VM-Q1`)** | Unit + integration | Refuses leave/return manifest on: exact version mismatch (`1.1.0` vs `1.1.1` or `1.2.0`), Alembic head mismatch, SHA-256 mismatch, missing/mismatched `return_freeze_id`, wrong `direction`, or `LLM_EMBED_MODEL` mismatch; zero mutation to target DB. |
| **`VM-T15`** | **Dump security hygiene, auto-cleanup & `wipe-laptop` (`V-7`, `VH-14`, `VH-09-F1`, `S3`)** | Shell script tests | Verifies `./handoffs` created `0700`, `.dump`/`.manifest.json` created `0600`, zero DB URL/password in `ps`/argv (`S3`), automatic dump removal on verified activate/return, `doctor.sh` warning on leftover dumps, `vacation.sh wipe-laptop --confirm-returned` refusing `active/vacation` while cleanly wiping `frozen/vacation` volume + handoffs, and `vacation.sh wipe-laptop --confirm-reclaimed` cleanly wiping a recovered `active/vacation` laptop after home emergency reclaim (`VH-09-F1`). |
| **`VM-T16`** | **Restore drill & migration `0013` reversibility (`T9`)** | Real-PG integration + `restore-drill.sh` test | `alembic upgrade head` → `downgrade 0012` → `upgrade head` clean; `restore-drill.sh` verifies `handoff_events` non-empty restoration and fails loudly if `handoff_events` is emptied. |
| **`VM-T17`** | **Client UI: Vacation badge, mode-aware frozen banner & Fetch controls (`FR-VAC-07`, `VH-04`, `VH-04-F1`, `VH-04-F2`, `VH-16`)** | Frontend Vitest + Playwright E2E | Verifies `"Vacation server"` badge in TopBar & System Health, mode-aware frozen banner (`Home server` vs `Vacation server`, `VH-16`) + `"Frozen (Read-Only)"` pill with online-only controls disabled and offline actions queueing, TopBar + Settings `fetch_mode` / `"Fetch now"` / `"Fetching…"` / `last_fetch_at` / outcome display, clock-driven client re-enabling of `"Fetch now"` when `active_fetch_wave_expires_at` passes with a stopped worker — including **both a slow client clock (`clockDriftMs = -600_000`, 10 min behind server) and a fast client clock (`clockDriftMs = +1_200_000`, 20 min ahead of server)** proving `nowMs - clockDriftMs` matches server time without doubling skew (`VH-04-F2`) — AND immediate re-enabling when settlement clears `active_fetch_wave_expires_at` (sleep, restart, `off`, completion, `VH-04-F1`), and full Playwright E2E flow: frozen home → read & queue changes → home returns with new epoch → automatic recovery & zero lost mutations. |
| **`VM-T18`** | **End-to-end `vacation.sh` round trip on two isolated Compose projects (`VH-15`, `VH-15-F1`, `T10`)** | Real-Docker integration via **`make test-vacation-docker`** (2 throwaway Compose projects, isolated volumes & ports; **required before implementation approval and before any release touching `scripts/vacation.sh` or `docker-compose.yml`**) | Runs the real `scripts/vacation.sh` commands (`leave` → `activate` [incl. real `docker compose port web 80` loopback check] → `freeze-return` → `return --yes` [real container stops, DB renames, health wait, dump deletion] → `cleanup-rollback` → `wipe-laptop --confirm-returned`; plus a second `leave` → `reclaim` → `wipe-laptop --confirm-reclaimed` cycle) against two isolated Compose stacks without touching any live project containers or volumes (`T10`). |
| **`VM-T19`** | **Pre-trip real-hardware manual acceptance rehearsal (`VH-15`)** | Manual acceptance gate (before first real trip) | Operator executes one end-to-end dry run on `loveland` (home) and `colombo` (laptop): `leave` → `activate` → real lid-close suspend & wake → airplane-mode / hotspot test → `freeze-return` → `return` → verify client resync → `cleanup-rollback` → `wipe-laptop`. |

---

## 14. Review Checklist Self-Check & Owner Decisions

### 14.1 Self-Check Against `docs/review-checklist.md`
- **Security (`S1`–`S6`)**: Connectivity probe uses dedicated `SafeHttpClient(max_redirects=0)` (`S2`, `VH-16`), probe URLs and `LAN_BIND_ADDR` validated (`S4`), zero secrets in argv/manifests (`S3`), unauthenticated `503` omits `handoff_id`/`frozen_for_host` (`VH-12`), Docker Engine `>= 28.0.0` enforced for loopback publishing (`VH-13`), `/api/v1/health` body stays tiny (`S6`).
- **Concurrency (`C1`–`C13`)**: `freeze` serialized against synced writes via `sync_state FOR UPDATE`, non-synced API writes via `FOR SHARE` + `stop worker api`, and cron via non-blocking `LOCK_RUN_ONCE` (`C1`, `C10`, `VH-06`); `GET` auth touch suppressed while frozen (`C6`); unified `fetch_authorized_at`/`fetch_authorized_until` refreshed across all enqueue/merge/rerun paths and `"Fetch now"` (`C12`, `VH-02`).
- **Long-running processes (`L1`–`L12`)**: Dual-endpoint connectivity probe with coalesced forced checks prevents single-provider wedge (`L7`/`L10`, `VH-03`); mid-wave offline releases jobs with backoff (`L9`); cross-container wave ID resets worker backoff (`VH-05`); `SleepResumeMonitor` runs before every reaper pass and error handler (`VH-10`) and recycles `SafeHttpClient` pools (`L11`).
- **Database (`D1`–`D11`)**: `server_role`/`server_mode` and `last_fetch_at`/`last_fetch_attempt_at` split into single-purpose columns (`D4`, `VH-04`); `handoff_events` added to `restore-drill.sh` (`T9`); failed offline/captive-portal fetches preserve existing feed metadata and `ok` research sources (`D9`).
- **Browser client (`B1`–`B8`)**: `server_frozen` preserves `base ⊕ fold(outbox)` (`B1`); `409 epoch_mismatch`, `503 server_frozen`, and bootstrap-induced epoch changes preserve queued outbox and scoped bulk mark-reads without quarantine or wedge (`B6`, `VH-08`, `VH-11`).

### 14.2 Owner Decisions & Accepted Residual Risks (`2027-01-01`)
All design questions (`VM-Q1`–`VM-Q3`) were decided by the project owner on 2027-01-01 in [`2027-01-01-vacation-mode-step1-design-review.md`](../reviews/2027-01-01-vacation-mode-step1-design-review.md):
1. **`VM-Q1` (Exact release parity on `V-6`)**: **Decided — exact `smartrss.__version__` + `alembic_head` match** on both handoffs, with mid-trip upgrade procedure documented in §9.2 (`VH-07`, `VH-07-F1`).
2. **`VM-Q2` (Default connectivity probe URLs for `V-4`)**: **Decided — Cloudflare + Google defaults accepted, with mode split**: in `home` mode, probe **only after a fetch fails** (and on explicit `"Fetch now"`), keeping zero probe traffic while home feeds succeed; pre-dispatch probing stays in `vacation` mode (§6.1, §6.2, `VM-T05`).
3. **`VM-Q3` (Emergency reclaim `instance_epoch` retention)**: **Decided — keep home's existing `instance_epoch`** on reclaim so other home clients resume without re-bootstrapping while any recovered laptop client (`E_vac`) still re-bootstraps cleanly (§5.3, §10.1, `VM-T02`).

**Accepted residual risks (owner-accepted 2027-01-01):**
- **Cancelled return dump copy (`VH-01-F1`)**: Because home cannot observe a disconnected `cancel-return` on the laptop, a pre-cancel dump copy retained elsewhere could still pass `return` verification if manually supplied; mitigated by `cancel-return` deleting local return dumps and `return` displaying the freeze timestamp and prompting for confirmation before restoring.
- **Scoped bulk mark-read `> 5,000` articles (`VH-08`)**: Queued scoped bulk mark-reads exceeding 5,000 captured items are dropped with an informational toast on epoch-change restore recovery (existing `P-11-F1` limit).
