# Design Review: Vacation Mode Step 1 — Server Handoff

- **Date:** 2027-01-01
- **Scope:** [`docs/design/vacation-mode-step1-handoff.md`](../design/vacation-mode-step1-handoff.md) and [ADR 0009](../decisions/0009-single-active-server-vacation-handoff.md) at `a93fb83` on branch `milestone/vacation-mode`, with the matching drafts in `requirements.md` §4.11, `architecture.md` §4.3 and `data-model.md`
- **Specs checked:** [investigation](../investigations/2026-12-30-vacation-mode.md) (`Q1`–`Q8`, `V-1`–`V-7`, §5.1), ADRs 0002/0004/0006, `development-process.md`, `review-checklist.md`. Code read against the design: `sync/engine.ts`, `sync/outbox.ts`, `sync/reconciliation.ts`, `sync/service.py`, `db/sync_log.py`, `jobs/queue.py`, `jobs/locks.py`, `security/safe_http.py`, `worker/runner.py`, `worker/stages/poll_feed.py`, `api/app.py`, `docker-compose.yml`, `Makefile`, `scripts/setup-server.sh`, `scripts/backup.sh`, `scripts/restore-drill.sh`
- **Reviewer:** Claude Code (Opus 5.6)
- **Finding prefix:** `VH-`
- **Status:** Verified (2027-01-01) — all `VH-01`–`VH-16` and their follow-ups resolved over 3 passes; design **Approved** and ADR 0009 **Accepted** by the project owner 2027-01-01 *(owner decisions `VM-Q1`–`VM-Q3` and 2 residual risks recorded 2027-01-01)*

---

## Review outcome

**What's solid.** The design follows all eight owner decisions and addresses each of `V-1` to `V-7`. The hardest parts are right:
- The role is stored in the database. `freeze` and `SyncLogWriter.record()` take the same `sync_state FOR UPDATE` lock, so a synced write either gets into the dump or is refused.
- `expected_epoch` is checked before any mutation. It fixes `V-2` where the loss happens today: `executeSingleCycle` flushes the outbox before it pulls.
- The return restores into a new database and swaps by rename, so home stays untouched until the last step. The gap between the two renames has a recovery path.
- Changes queued by other clients replay by the existing per-field rules, and new vacation articles are not marked read by an old bulk action.

**Main risks.** They are in the recovery and bad-network paths:
1. Once the laptop is frozen for return, no command makes it active again. A rollback at home leaves both servers frozen (`VH-01`).
2. A Dig Deeper or Transcribe request interrupted by bad Wi-Fi can stay queued forever in manual mode (`VH-02`).
3. Some captive-portal failures are still counted against feeds (`VH-03`).
4. "Last fetch" can report a recent, successful fetch when nothing was fetched (`VH-04`).

| Severity | Count | IDs |
| :--- | :---: | :--- |
| Blocker | 0 | — |
| Major | 4 | `VH-01`–`VH-04` |
| Minor | 11 | `VH-05`–`VH-15` |
| Nit | 1 | `VH-16` |

**Recommendation:** Do not approve yet. Resolve `VH-01`–`VH-04`, and fix or track the Minors. The overall approach and ADR 0009 need no rethink.

### Claims verified vs. inferred
- **Verified in code:** the push-before-pull order; `409` is not bisectable (`outbox.ts:929`); a changed address keeps the sync cursor and epoch; tokens and `sync_mutations` travel in the dump; the advisory locks named in §10.1 exist; the reaper runs on its own timer (`runner.py:1269`).
- **Verified by running:** Compose 2.40.3 parses both `::1` and `[::1]` in the proposed `ports` form (`docker compose config`).
- **Verified in documentation:** see `VH-13`.
- **Inferred, not run:** every failure scenario below comes from reading the design and code. There is no implementation to reproduce against.
- **`make check` was not run:** the branch changes documentation only.

---

## Major

### VH-01 — A server frozen for return can't be made active again, and rollback leaves both servers frozen
**Location:** §2.1 state diagram; §10.1 (`freeze`, `reclaim`); §10.2 steps 3–5 and Rollback; §9.3 dump deletion.

**Problem.** `vac_frozen` has one exit: a completed return at home. `reclaim` requires `server_mode == 'home'`, and `freeze` refuses a database that is already frozen, so it can't produce a second dump either.

**Failure scenarios.**
- The user runs `freeze-return`, then the trip is extended or home turns out to be down. The laptop is read-only with no supported way back.
- The return succeeds and its dumps are deleted (step 5). The user finds a problem and runs `rollback`. Home is now frozen in its pre-return state, the laptop is frozen, and the dump is gone. The only supported exit is `reclaim`, which abandons the trip. The data still exists in `smartrss_aborted_return_<H8>`, but no command uses it.

**Suggested fix.**
- Add `handoff cancel-return` on the laptop: `frozen/vacation` → `active/vacation`, event back to `active_vacation`. Require confirmation that home has not completed the return, and refuse the old return dump afterwards. Comparing the manifest's `frozen_at_seq` alone is not enough, because home can't see the cancel. Use a fresh return ID per freeze, or state the residual risk clearly.
- Let the laptop write its return dump again while frozen, without a new freeze.
- Define what follows `rollback`: retry from a new dump, or swap the aborted database back.
- Keep the laptop's own return dump until `cleanup-rollback`, or say why not.

**Test.** Extend `VM-T03`: freeze → cancel → fetch → freeze → return; and return → rollback → return again, with all trip data present.

### VH-02 — Explicit requests can be stranded in manual mode
**Location:** §6.1 table (`manual` row), invariant 3 step 3, §6.2 item 5.

**Problem.** In `manual`, a job outside a wave is claimable only if it is a "recent explicit `fetch_interactive` action (`<= 15 min`)". "Fetch now" re-stamps interrupted `extract_content` and automated `mini_research` rows, but explicitly skips `trigger_reason = 'user_request'` and never mentions `fetch_audio`. The marker itself is not defined: no payload field, no timestamp, and no rule for merging it.

**Failure scenario.** The user clicks Dig Deeper and the Wi-Fi drops. The job is released without using an attempt. Wi-Fi returns 20 minutes later: the job is past its window, no wave picks it up, and it stays `queued` while manual mode lasts. Clicking again doesn't help as specified: the request merges into the queued row, and `_enqueue_or_merge_queued_research` copies only a fixed list of payload keys (`jobs/queue.py:311-344`), so a new marker would be dropped. This is checklist class `C12`. Requests queued at home just before departure are affected too.

**Suggested fix.** Define the marker (for example `fetch_authorized_until`) and refresh it in every enqueue, merge and rerun path. Have "Fetch now" re-authorize **all** queued outbound jobs, including user requests and `fetch_audio`.

**Test.** In `VM-T11`: a user request goes offline past its window; then (a) a second click and (b) "Fetch now" each make it claimable. Cover research and audio.

### VH-03 — Several captive-portal failures still count against feeds
**Location:** §6.2 item 5 ("In `poll_feed.py`" and the other stages); `FR-VAC-05`.

**Problem.** The forced connectivity check runs only on `SSRFConnectionError`, `SafeHttpTimeoutError`, or malformed XML from an `http://` feed. Other portal outcomes reach `_record_feed_poll_error` directly:
- **`SSRFBlockedError`**, when the portal resolves a feed's host to a private address or redirects to a private login page. The checker treats this same error as a captive portal, but the poller doesn't. `poll_feed.py:407` handles every `SafeHttpError` the same way.
- **HTTP error statuses**, such as `511` or `403` from the gateway (`poll_feed.py:605`), and `TooManyRedirectsError`.

The extraction, research and audio stages have the same gap, where the result may be a failed extraction rather than a feed error.

**Failure scenario.** A portal session expires mid-wave. Each remaining feed resolves to `192.168.1.1`, gains an error and is backed off, which is what `V-4` was meant to prevent.

**Suggested fix.** Run the forced check before recording **any** fetch failure that could come from the network path: all `SafeHttpError` types, non-2xx statuses other than `304`/`410`/`429`, and malformed bodies. The 15-second cache must not satisfy it, but failures within one outage should share one probe. If online, keep today's accounting, including for feeds that really do point at a private address.

**Test.** Extend `VM-T06` with a mid-wave private-address hijack, a redirect to a private login page, and a `511`; assert zero feed errors. Add the online counterpart, where `SSRFBlockedError` still counts.

### VH-04 — "Last fetch" can claim success when nothing was fetched
**Location:** §3.3 (`last_fetch_at`, `last_fetch_outcome`); §6.1 invariant 3 step 3 and "`last_fetch_at` updates"; `Q7`.

**Problem.**
- "Fetch now" writes `last_fetch_at = now()` and `last_fetch_outcome = 'ok'` when it **queues** the polls, before any has run.
- `last_fetch_at` also moves on a transition to `no_internet` or `captive_portal`, when nothing was fetched.
- `partial` and `skipped_off` are allowed values, but nothing in the design sets them.

**Failure scenario.** The worker is stopped, or every feed fails for its own reasons. The top bar shows "Manual · 1m ago" with an `ok` outcome, though no article has arrived for two days. The owner asked for this time in `Q7` because manual fetching makes gaps more likely, and §5.1 of the investigation says the client should show when the last fetch happened.

**Suggested fix.** Separate attempt from success: `last_fetch_attempt_at`, and `last_fetch_at` set only when a poll succeeds (`200` or `304`). Settle the outcome when the wave finishes or expires: `ok`, `partial` (with counts), or the network reason. Show "Fetching…" while a wave is open. Remove any value with no writer.

**Test.** A wave where all feeds fail, one where some fail, one with the worker stopped, and an offline attempt; assert the displayed time and outcome in each.

---

## Minor

### VH-05 — "Fetch now" can't reset the worker's offline backoff
**Location:** §6.2 item 4.

**Problem.** The connectivity backoff is "process-local" and "reset immediately by Fetch now". But "Fetch now" runs in the `api` container, while polls run in `worker`. The worker can stay in its 300-second backoff after the API has confirmed the network is back, so the wave starts up to 5 minutes late. The reverse also applies: `SleepResumeMonitor` runs only in the worker, so the API's own HTTP pool and cache are not reset on wake.

**Suggested fix.** Have the worker invalidate its checker when it sees a new `active_fetch_wave_id`, as it already does for LLM config changes (`reset_for_config_change`). Force a fresh check for API-side fetches. **Test:** two checker instances, with the worker's in backoff; a new wave is claimed on the next tick.

### VH-06 — An unchanged `current_seq` doesn't prove that nothing was written at home
**Location:** §4.1, §4.2, §10.1 `freeze` and `verify-return`; ADR 0009 ("proving zero home divergence").

**Problem.** Only synced writes advance `current_seq` or pass through `SyncLogWriter`. Pairing, device revocation and prompt edits do neither. The middleware reads the role before the handler runs, so such a request can pass the check, then commit after the freeze and the dump. Return then silently discards it. For a device revocation, that would restore a revoked token.

Cron mode has a related gap: `docker compose stop worker` doesn't stop a one-off `docker compose run worker … run-once` container. The design doesn't say whether `freeze` waits for `LOCK_RUN_ONCE` or refuses.

**Suggested fix.** Stop `api` along with `worker` before the freeze and restart it once the freeze commits. Refuse with a clear message if `LOCK_RUN_ONCE` is held. Reword the "proves" claim. **Test:** hold a device-revoke request open across a freeze; it must be in the dump or refused.

### VH-07 — `make setup` fails on a frozen home, and the CLI guard list is incomplete
**Location:** §4.4.

**Problem.**
- `setup-server.sh:538-541` runs `cluster backfill` and `llm backfill` under `set -e`. Both write, so the new guard exits `75` and setup aborts before it starts `web` or checks health. The design says setup leaves the services running cleanly.
- The listed commands omit `db recanonicalize`, `db repair-boilerplate`, `digest reprocess`, `research run`, `feeds set-kind`, `feeds set-audio`, `cluster backfill`, `llm backfill`, `audio evict` and `audio config set`.
- `make up`, `make migrate` and setup run `db migrate`, which changes the schema of a frozen database. Upgrading home mid-trip then makes the return fail the exact version check.

**Suggested fix.** Skip the backfills when frozen. Guard CLI commands by default with an explicit read-only allow-list, backed by a test that walks every registered command. Refuse, or require a flag for, a pending migration on a frozen database, and document how to upgrade both machines mid-trip. **Test:** run the setup script against a frozen database.

### VH-08 — Two paths still lose a queued bulk mark-read
**Location:** §5.2, §5.3; `FR-VAC-03`.

**Problem.** The design promises that queued changes survive the return, with two exceptions:
- **More than 5,000 articles:** the action is dropped with a notice (`MAX_RESTORE_REWRITE_IDS`). This is documented in §5.3 but contradicts "zero lost".
- **A bootstrap that runs first:** if a forced resync or an interrupted bootstrap is pending when home returns, `executeSingleCycle` bootstraps before it flushes. That updates the local epoch, so `expected_epoch` matches and no `409` occurs. `prepareOutboxForRestore` never runs, and the old bulk action is rejected with `epoch_mismatch` (`sync/service.py:2104`).

**Suggested fix.** Run `prepareOutboxForRestore` whenever a bootstrap changes the stored epoch. Either split larger actions into more chunks, or state the limit in `FR-VAC-03`. **Test:** both cases in `VM-T08`.

### VH-09 — Laptop activation has no interruption or re-run protection
**Location:** §10.2 step 2.

**Problem.** Return has a five-step recovery table; activation has none. An interruption between its renames leaves the laptop without `$POSTGRES_DB`. Running `activate` again mid-trip with a leftover departure dump offers to drop the "old local DB", which is the live trip, behind a generic confirmation.

**Suggested fix.** Give activation the same recovery detection. Refuse outright if the local database is `active/vacation`, or is frozen for a return that hasn't completed. Rename the old database rather than dropping it. **Test:** an interrupted activation, and a repeated one mid-trip.

### VH-10 — The reaper can run before the sleep is detected
**Location:** §7.1 items 1 and 6.

**Problem.** The reaper refunds an attempt only if the sleep was already noticed "within the last 15 s". It runs on its own timer, and detection runs on a tick of up to 5 seconds. On wake the reaper may go first, see expired leases, and charge or dead-letter the jobs.

**Suggested fix.** Call the monitor's check at the start of every reaper pass and before handling a job error. **Test:** advance the clock and run the reaper before any supervisor tick.

### VH-11 — Clients still on 1.0 keep the `V-2` data loss
**Location:** §5.1 item 3; Release Compatibility.

**Problem.** `expected_epoch` is optional, so a 1.0 client that reconnects after the return pushes without it, and its stale bulk actions are rejected and removed as today. The minor release allows the incompatibility, but nothing warns the user.

**Suggested fix.** Make updating **every** client a departure step. Record the client version if it is cheap to do so, and have `leave` warn about old ones; otherwise print the reminder. Consider refusing pushes without `expected_epoch` in 1.1.

### VH-12 — The frozen response reveals the handoff ID without authentication
**Location:** §4.1 (503 body) and §5.1 item 1.

**Problem.** §5.1 says `handoff_id` is never exposed unauthenticated. The role guard is middleware and runs before bearer authentication, and its 503 body includes `handoff_id` and `frozen_for_host`. Any device on the LAN can read them with an empty `POST`.

**Suggested fix.** Return only `error_code`, `server_role` and `server_mode`; clients get the rest from `/api/v1/system/health`. **Test:** an unauthenticated `POST` while frozen contains neither field.

### VH-13 — Loopback publishing isn't enough on Docker older than 28
**Location:** §9.1; `NFR-SEC-07`.

**Problem.** Docker's [port-publishing documentation](https://docs.docker.com/engine/network/port-publishing/) says that before 28.0.0, hosts on the same network segment could reach ports published to localhost. That is the hotel Wi-Fi case. `docker compose port` would still report `127.0.0.1`, so the planned check would pass.

**Suggested fix.** Have `activate` and `doctor` require Docker Engine 28.0.0 or later in vacation mode. The machine used for this review has 29.1.3. **Test:** a stubbed older version is refused.

### VH-14 — A lost laptop keeps a valid token, and a returned one keeps the full database
**Location:** §9.3, §10.1 `reclaim`; `V-7`.

**Problem.** After `reclaim`, the lost laptop's client token still works against home, and the design doesn't mention revoking it. After a normal return, only the dumps are deleted; the laptop keeps the whole frozen database, with reading history and token hashes, until the next trip.

**Suggested fix.** Have `reclaim` list the paired devices and offer to revoke the laptop's. Add a `vacation.sh` command that removes the laptop database once home confirms the return.

### VH-15 — The test plan doesn't run the real scripts end to end
**Location:** §13.1 (`VM-T01`, `VM-T03`).

**Problem.** `VM-T01` simulates both servers as two databases in one PostgreSQL instance. The container stops, renames, health waits, port check and dump deletion live in `vacation.sh`, and only the interruption cases have a "script test". The investigation notes that the freeze, return and reclaim have never been exercised.

**Suggested fix.** Add one automated round trip that runs `vacation.sh` against two isolated Compose projects. Add a manual acceptance step: a rehearsal on the real machines, including a lid-close suspend, before the first trip.

---

## Nit

### VH-16 — Cleanup
- §13 is titled `VM-T01`–`VM-T24`, but only `VM-T01`–`VM-T17` exist.
- §3.4's downgrade rule still contains its drafting debate ("or fail cleanly? … No —"). Keep only the decision.
- §1.3 item 9 calls the manifest "signed". It holds an unsigned SHA-256, which detects corruption, not tampering.
- §6.2 passes `follow_redirects=False` per request, but `SafeHttpClient.fetch` has no such option and follows up to 5 redirects. Specify a client with `max_redirects=0`, and how its error maps to `captive_portal`.
- §11's banner says "Home server is frozen" even when the client is connected to a frozen laptop. Choose the text from `server_mode`.

---

## Owner decisions (2027-01-01)

| # | Question | Decision |
| :--- | :--- | :--- |
| `VM-Q1` | Require the exact same release on both machines? | **Yes, exact match.** Document how to upgrade both mid-trip (`VH-07`). |
| `VM-Q2` | Use Cloudflare and Google as the default connectivity probes? | **Yes, with a change:** in home mode, probe only after a fetch fails. The check before polling stays in vacation mode. |
| `VM-Q3` | Keep home's `instance_epoch` after an emergency reclaim? | **Yes, keep it.** |

**For the designer:** `VM-Q2` changes the design. Update §6.1 (`auto` row), §6.2 item 5 ("Pre-dispatch") and `FR-VAC-05`, and add a test that home mode sends no probe while fetches succeed. Record all three decisions in §14.2.

---

## Resolutions (2027-01-01 — Antigravity)

All 16 findings (`VH-01`–`VH-16`) and all 3 owner decisions (`VM-Q1`–`VM-Q3`) have been addressed across [`docs/design/vacation-mode-step1-handoff.md`](../design/vacation-mode-step1-handoff.md), [`docs/decisions/0009-single-active-server-vacation-handoff.md`](../decisions/0009-single-active-server-vacation-handoff.md), [`docs/requirements.md`](../requirements.md), [`docs/data-model.md`](../data-model.md), and [`docs/architecture.md`](../architecture.md). (Design-only pass; no application code modified.)

### Major
- **`VH-01`** — Fixed. Added `return_freeze_id` on `sync_state`, `handoff_events`, and return manifests (rotated fresh on each vacation return freeze); added `smartrss handoff cancel-return --confirm-home-not-returned` + `scripts/vacation.sh cancel-return` (re-activating `frozen/vacation` → `active/vacation` and deleting local return dumps; documented the single-user disconnected residual risk not to transfer a cancelled dump); added `scripts/vacation.sh export-return` to re-dump an already-frozen vacation DB; added `scripts/vacation.sh resume-aborted-return <H>` and documented all three post-`rollback` exits (`resume-aborted-return`, `export-return` → `return`, or `cancel-return`). Updated §2.1 state diagram, §3.1/§3.2, §9.2/§9.3, §10.1/§10.2, `FR-VAC-02`, ADR 0009, `data-model.md`, and `architecture.md`. Test coverage: extended `VM-T03(e)`–`(f)`.
- **`VH-02`** — Fixed. Defined unified manual-mode payload authorization (`fetch_authorized_at`, `fetch_authorized_until`: 30 min wave / 15 min interactive) paired with `app_settings.manual_fetch_cutoff_at` (advanced on startup/sleep/outage/`off`). Explicitly specified refreshing `fetch_authorized_at` / `fetch_authorized_until` across every enqueue, merge, and rerun path (`enqueue_job`, `_enqueue_or_merge_queued_research`, `mark_running_research_job_rerun`, `_strip_rerun_payload_expr`, `enqueue_or_merge_audio_job`), and updated `"Fetch now"` to re-authorize **all** queued `OUTBOUND_FETCH_JOB_TYPES` rows including `mini_research` (`trigger_reason='user_request'`) and `fetch_audio`. Updated §3.3, §6.1, `FR-VAC-04`, `data-model.md`. Test coverage: extended `VM-T11(b)` covering research and audio on both re-click and `"Fetch now"`.
- **`VH-03`** — Fixed. Expanded post-failure coalesced forced connectivity checks (`asyncio.Lock` + 2 s outage-sharing window, bypassing the 15 s online cache) across all four outbound stages (`poll_feed`, `extract_content`, `mini_research`, `fetch_audio`) to cover all `SafeHttpError` subclasses except `ResponseTooLargeError` (including `SSRFBlockedError` and `TooManyRedirectsError`), all non-2xx statuses other than `304`/`410`/`429` (including `511`/`403`/`407`), and malformed feed XML regardless of scheme; when online, existing error/backoff accounting (including genuine private-IP `SSRFBlockedError`) is unchanged. Updated §6.2 item 4–5, `FR-VAC-05`. Test coverage: extended `VM-T06(d)`–`(e)` and `VM-T07` including the online `SSRFBlockedError` counterpart and 4-slot probe coalescing.
- **`VH-04`** — Fixed. Split `last_fetch_at` (updated **only** on confirmed `2xx`/`304` `poll_feed` success) from `last_fetch_attempt_at`; removed unused `skipped_off` and added `'failed'`; added internal wave progress counters (`active_fetch_wave_total_polls`, `active_fetch_wave_succeeded`, `active_fetch_wave_failed`) and derived `fetch_in_progress` / `active_fetch_wave_progress` so `"Fetch now"` never claims success at enqueue time and settles cleanly to `'ok'`, `'partial'` (with counts), `'failed'`, `'no_internet'`, or `'captive_portal'`. Updated §3.3, §6.1 item 4, §11 item 3, `FR-VAC-04`, `data-model.md`. Test coverage: extended `VM-T11(c)` and `VM-T05(b)` covering all-failed, partial, worker-stopped, and offline attempts.

### Minor
- **`VH-05`** — Fixed. Added cross-container wave-ID backoff reset in the worker (`last_seen_wave_id` detecting a new `app_settings.active_fetch_wave_id` written by `api`), forced fresh checks for API-side fetches, and wall-vs-monotonic pool-reset check on `api`'s `SafeHttpClient`. Updated §6.2 item 4, §7.1. Test coverage: extended `VM-T05(d)`.
- **`VH-06`** — Fixed. `scripts/vacation.sh leave` and `freeze-return` now stop **both `worker` and `api`** before running `smartrss handoff freeze`, then restart `api` read-only after commit; added `assert_server_active_in_tx` (`SELECT server_role FROM sync_state WHERE id = 1 FOR SHARE`) on non-synced API write routes (`pair`, `devices revoke`, `prompts`, `eval`, etc.); `handoff freeze` acquires non-blocking `pg_try_advisory_lock(LOCK_RUN_ONCE)` and refuses (`EX_TEMPFAIL = 75`) if a cron `run-once` container is active; reworded divergence wording in ADR 0009, `FR-VAC-02`, and design §4.2/§10.1/§10.2. Test coverage: extended `VM-T10(a)` with open `devices/revoke` across freeze and `LOCK_RUN_ONCE` refusal.
- **`VH-07`** — Fixed. `scripts/setup-server.sh` checks `/api/v1/health` and skips `cluster backfill` / `llm backfill` when `server_role == 'frozen'`; replaced ad-hoc CLI write list with a **default-deny CLI frozen guard** backed by an explicit `READ_ONLY_OR_FROZEN_SAFE_COMMANDS` allow-list; `smartrss db migrate` exits `0` at head on a frozen DB and refuses pending migrations without `--allow-frozen-upgrade`; documented the mid-trip upgrade procedure (`VM-Q1`) in §9.2. Updated §4.4, §9.2, `FR-VAC-01`. Test coverage: extended `VM-T10(d)` walking every registered Typer command on `cli.app`, testing `db migrate` on frozen DB, and running `setup-server.sh` against a frozen DB.
- **`VH-08`** — Fixed. Added `prepareOutboxForRestore` invocation inside `runStreamingBootstrap()` whenever a bootstrap changes a non-null stored `instance_epoch` (covering forced resync / interrupted bootstrap running before `flushOutbox`); explicitly stated the existing `5,000`-item scoped bulk mark-read restore cap (`P-11-F1`) in `FR-VAC-03`, §5.3, `data-model.md`, and ADR 0009. Test coverage: extended `VM-T08(b)`–`(c)`.
- **`VH-09`** — Fixed. Gave `scripts/vacation.sh activate` the same 5-step interruption-recovery table as `return` (including between-renames detection), refused outright if the laptop's existing DB has `server_mode == 'vacation'` (active or frozen for return), and renamed any pre-existing non-vacation DB to `smartrss_pre_activate_<H8>` instead of dropping it. Updated §10.2 step 2, `FR-VAC-02`. Test coverage: extended `VM-T03(g)`.
- **`VH-10`** — Fixed. Required calling `sleep_monitor.check_now()` at the top of every `_reaper_loop` pass (before querying stale leases) and before handling any job I/O, LLM, or lease-lost error. Updated §7.1, `NFR-OPS-05`. Test coverage: extended `VM-T04(a)` invoking the reaper pass before any supervisor tick after a `+6 h` jump.
- **`VH-11`** — Fixed. Made `expected_epoch` **required** on `POST /api/v1/sync/push` in `v1.1+` (un-upgraded `1.0.*` clients receive `422` and halt in `sync_error` with zero rows quarantined/deleted via `outbox.ts`'s `skewDisproven === false` guard), and added an explicit pre-departure reminder listing all paired devices in `vacation.sh leave`. Updated §5.1 item 3, §10.2 step 1, `FR-VAC-03`, ADR 0009, `data-model.md`. Test coverage: extended `VM-T09(d)`.
- **`VH-12`** — Fixed. Removed `handoff_id` and `frozen_for_host` from `ServerRoleGuardMiddleware`'s unauthenticated `503` response (returning only `detail`, `error_code`, `server_role`, `server_mode`); authenticated clients read handoff details from `/api/v1/system/health`. Updated §4.1, `FR-VAC-01`, `data-model.md`, `architecture.md`. Test coverage: extended `VM-T10(b)`.
- **`VH-13`** — Fixed. Required Docker Engine `>= 28.0.0` in `scripts/vacation.sh activate` and `scripts/doctor.sh` when `server_mode == 'vacation'`. Updated §9.1, `NFR-SEC-07`, ADR 0009, `architecture.md`. Test coverage: extended `VM-T13` with stubbed Docker Engine `27.5.1` refusal.
- **`VH-14`** — Fixed. Extended `smartrss handoff reclaim --confirm-loss` to list all active paired devices and support atomic `--revoke-device <uuid>` (or print exact `smartrss devices revoke` command); added `scripts/vacation.sh wipe-laptop --confirm-returned` (refusing `active/vacation`, removing laptop's frozen `pgdata` volume and leftover `./handoffs/*` files once home confirms return). Updated §9.3, §10.1, §10.2 step 5, `FR-VAC-02`, `NFR-SEC-07`, ADR 0009. Test coverage: extended `VM-T02` and `VM-T15`.
- **`VH-15`** — Fixed. Added **`VM-T18`** (automated end-to-end `scripts/vacation.sh` round trip against two isolated throwaway Compose projects, `T10`) and **`VM-T19`** (mandatory pre-trip real-hardware acceptance rehearsal on `loveland` + `colombo` including lid-close suspend). Updated §13.4, `NFR-OPS-05`, `requirements.md` §6.

### Nit
- **`VH-16`** — Fixed. Corrected §13 heading to `VM-T01`–`VM-T19`; cleaned up §3.4 downgrade wording (removed drafting debate); replaced "signed-checksum" with "SHA-256-checksummed (detects corruption/truncation, not tampering)" in §1.3 & §9.2; specified dedicated `SafeHttpClient(policy=ssrf_policy, max_redirects=0)` with `TooManyRedirectsError → captive_portal` in §6.2; made §11 frozen banner copy mode-aware (`Home server` vs `Vacation server`).

### Owner Decisions Applied (`2027-01-01`)
- **`VM-Q1`** — Recorded in §1.2 and §14.2; exact `smartrss.__version__` + `alembic_head` parity enforced and mid-trip upgrade procedure documented in §9.2 (`VH-07`).
- **`VM-Q2`** — Recorded in §1.2 and §14.2; updated §6.1 (`auto` row), §6.2 item 5 ("Pre-dispatch"), `FR-VAC-05`, `architecture.md`, and ADR 0009 so `home` mode issues zero connectivity probes while feeds succeed (probing only after a fetch fails or on explicit `"Fetch now"`), while `vacation` mode keeps pre-dispatch probing. Added explicit test in `VM-T05(a)`.
- **`VM-Q3`** — Recorded in §1.2 and §14.2; `reclaim` keeps home's existing `instance_epoch` (§5.3, §10.1, `FR-VAC-02`, `VM-T02`).

### Verification (`make check`)
- `make check`: `633` backend passed (total `90%`, critical gate OK `53/53 >= 90%`), `33` runner passed (`95%`), `2` `eval-hhem` passed (`1` skipped), `154` frontend passed (`90.46%` lines / `90.83%` branches, critical gate OK `10/10 >= 90%`, core `5/5 >= 80%`). *(Docs-only branch; no application code modified.)*

---

## Verification pass (2027-01-01)

- **Verifier:** Claude Code (Opus 5.6), at `25b792d`. This pass ran in the same session that wrote the review, not in a fresh one as `development-process.md` §7.3 asks. The verifier did not write the fixes.
- **Method:** read the full design diff and the matching changes in the ADR, requirements, architecture and data model, and checked the code facts the fixes rely on. No application code changed, so there are no fixes to revert and no regression tests to run.
- **`make check`:** exit 0. 633 backend tests passed (90% coverage), 33 runner, 2 `eval-hhem` (1 skipped), 154 frontend (90.46% lines, 90.83% branches); critical gates OK. These match the numbers in the resolutions.
- **Result:** 10 of 16 resolved, 6 partially resolved. 7 follow-ups: 1 major, 4 minor, 2 nits.

| Finding | Verdict | Evidence |
| :--- | :---: | :--- |
| `VH-01` | ⚠️ | `cancel-return`, `export-return` and `resume-aborted-return` remove the dead ends. See `VH-01-F1`, `VH-01-F2`. |
| `VH-02` | ✅ | Authorization fields are defined and refreshed on every enqueue, merge and rerun path. "Fetch now" covers all four job types, including user requests. |
| `VH-03` | ✅ | The forced check covers `SSRFBlockedError`, redirects, non-2xx statuses and malformed XML in all four stages, with the online counterpart tested. |
| `VH-04` | ⚠️ | Attempt and success are now separate, and every outcome has a writer. See `VH-04-F1`. |
| `VH-05` | ✅ | The worker resets its backoff when it sees a new wave ID. |
| `VH-06` | ⚠️ | `api` is stopped for the freeze, and unsynced writes take `FOR SHARE`. See `VH-06-F1`. |
| `VH-07` | ⚠️ | Default-deny CLI guard, skipped backfills and guarded migrations are specified. See `VH-07-F1`. |
| `VH-08` | ✅ | The outbox is rewritten whenever a bootstrap changes the epoch. The 5,000-article limit is now stated in `FR-VAC-03`. |
| `VH-09` | ⚠️ | Live trips are protected and old databases are renamed. See `VH-09-F1`. |
| `VH-10` | ✅ | The sleep check runs before every reaper pass and before error handling. |
| `VH-11` | ✅ | `expected_epoch` is required. `outbox.ts:994` confirms that a 1.0 client whose every push gets `422` quarantines nothing. |
| `VH-12` | ✅ | Both fields are gone from the unauthenticated response. |
| `VH-13` | ✅ | Docker Engine 28 or later is required by `activate` and `doctor`. |
| `VH-14` | ✅ | Token revocation on reclaim, and `wipe-laptop`. |
| `VH-15` | ⚠️ | `VM-T18` and `VM-T19` added. See `VH-15-F1`. |
| `VH-16` | ✅ | All five points fixed. The new drafting text in §6.1 is covered by `VH-04-F1`. |

`VM-Q1`–`VM-Q3` are applied consistently across the design, ADR 0009 and requirements.

### Follow-ups

#### VH-04-F1 (Major) — The client can show "Fetching…" and keep "Fetch now" disabled long after a wave has stopped
**Location:** §3.3 note, §6.1 item 4 (Settlement), §7.1 step 4, §11 item 3.

"Fetch now" is disabled while `fetch_in_progress` is true. Clients get that value through sync, but several ways of ending a wave never update it:
- **Sleep:** §7.1 clears the wave without setting an outcome or emitting a sync event. Clients keep the old `true` until some other settings change syncs, and the previous outcome stays on display.
- **Worker restart, or switching to `off`:** the cutoff moves, so the wave's jobs can no longer be claimed, but the wave itself isn't ended. The button stays disabled for up to 30 minutes.
- **Worker stopped:** the value depends on the clock, but nothing emits an event when the wave expires, so the synced copy stays `true`.
- **Skipped polls:** `poll_feed` can return `skipped` (for example, a feed paused or edited mid-wave, `poll_feed.py:372-725`). Neither counter moves, so the wave waits for its full 30 minutes.

The Settlement paragraph also still contains an unresolved drafting question ("…when `server_role == 'active'`? Wait: to keep `GET` strictly read-only…").

**Expected fix.** Use one settle operation for every way a wave can end: it sets the outcome, clears the wave and emits the event. Call it from sleep, startup, `off`, outage, expiry and completion. Count skipped polls as completed. Sync the expiry time and let the client work out "in progress", so a stopped worker can't leave it stuck. Replace the drafting text with the decision. Extend `VM-T04`, `VM-T11(c)` and `VM-T17` with each case, asserting that the button becomes usable again.

#### VH-01-F1 (Minor) — `VM-T03(e)` expects home to refuse a cancelled dump, which it can't do
§10.1 correctly says that home can't see a cancel on the laptop. A cancelled dump and its own manifest carry the same `return_freeze_id`, so home would accept them. The test says the stale dump is "refused".

**Expected fix.** Test only what can be enforced: a mismatched dump and manifest, and any dump after a completed return. Before restoring, have `return` show the freeze time and ask for confirmation. The owner has accepted the remaining risk (below).

#### VH-01-F2 (Minor) — `rollback` and `resume-aborted-return` have no interruption recovery
Both rename two databases. If interrupted in between, `$POSTGRES_DB` is missing, and the `return` detector looks for `smartrss_return_<H8>`, which doesn't exist in this case. A second rollback would also collide with an existing `smartrss_aborted_return_<H8>`.

**Expected fix.** Give both commands the same detection as `return`, define what happens to an older aborted database, and add both cases to `VM-T03(f)`.

#### VH-06-F1 (Minor) — A refused freeze leaves the server stopped
`leave` and `freeze-return` stop `worker` and `api` before the freeze. If the freeze refuses (a cron run is active, or jobs are running) or the dump fails, the design doesn't say that they are started again.

**Expected fix.** Restart what was running on every failure path. If the freeze committed but the dump failed, start only `api` and explain how to retry. At home there is no equivalent of `export-return`, so the departure dump needs one. Add both cases to the script tests.

#### VH-09-F1 (Minor) — The new activation guard blocks its own recovery
Step 1 refuses whenever the local database is in vacation mode. After the swap in step 4, that is always true, so an interruption before step 5 finishes can't reach the promised "idempotent re-check". A laptop recovered after home has reclaimed is also stuck: `activate` refuses it, and `wipe-laptop` refuses an active database.

**Expected fix.** If the local database is `active/vacation` with the **same** `handoff_id`, skip the restore and go to step 5. Document or add a way to wipe a reclaimed laptop. Say in the refusal message that `wipe-laptop` is needed between trips. Extend `VM-T03(g)`.

#### VH-07-F1 (Nit) — The mid-trip upgrade step gives two alternatives
§9.2 step 3 offers `return` against the old schema "or" a manual migration first. The first relies on new code reading an old schema. Pick the explicit `--allow-frozen-upgrade` migration and test it.

#### VH-15-F1 (Nit) — `VM-T18` has no command that runs it
It is assigned to a "real-Docker script suite" that isn't defined. Name a `make` target and say when it must be run, for example before implementation approval and each release that touches `vacation.sh`.

### Accepted residual risks

Accepted by the project owner on 2027-01-01:
- **A cancelled return dump could still be restored at home** if a copy was made before `cancel-return`. Later laptop changes would then be missing from home until the newer return is done. The risk is limited by the confirmation prompt in `VH-01-F1`.
- **A bulk mark-read of more than 5,000 articles** queued while home is frozen is dropped with a notice. This is the existing limit for restores.

---

## Resolutions — Pass 2 (2027-01-01 — Antigravity)

All 7 pass-1 follow-ups (`VH-04-F1`, `VH-01-F1`, `VH-01-F2`, `VH-06-F1`, `VH-09-F1`, `VH-07-F1`, `VH-15-F1`) have been addressed across [`docs/design/vacation-mode-step1-handoff.md`](../design/vacation-mode-step1-handoff.md), [`docs/data-model.md`](../data-model.md), [`docs/requirements.md`](../requirements.md), and [`docs/architecture.md`](../architecture.md), and the 2 owner-accepted residual risks are recorded in design §14.2. (Design-only pass; no application code modified.)

### Major
- **`VH-04-F1`** — Fixed. Replaced ad-hoc wave clearing with one unified `settle_active_fetch_wave(session, *, reason, outcome_override=None, error_override=None)` operation called on every wave-ending transition (completion, skipped polls via new `active_fetch_wave_skipped` counter, mid-wave outage, detected host sleep/resume, worker startup, switching `fetch_mode` to `'off'`, and expiry sweep) that sets `last_fetch_outcome`/`last_fetch_error`, clears `active_fetch_wave_id` + `active_fetch_wave_expires_at`, and emits `SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")`. Moved `active_fetch_wave_expires_at` into `APP_SETTINGS_SYNCED_COLUMNS` / `SyncAppSettingsDTO` so clients derive `fetchInProgress` locally against the clock even if the worker is stopped. Removed the unresolved drafting question from §6.1. Updated §3.3, §6.1, §6.2, §7.1, §11, `data-model.md`, and `architecture.md`. Test coverage: extended `VM-T04`, `VM-T11(c)`, and `VM-T17` covering completion, skipped polls, sleep, worker restart, `off`, and stopped-worker clock expiry.

### Minor
- **`VH-01-F1`** — Fixed. Updated `scripts/vacation.sh return` Step 1 to print `source_host`, `handoff_id`, `return_freeze_id`, `frozen_at`, and `frozen_at_seq` and prompt for interactive confirmation (`[y/N]`, `--yes` in automated tests). Narrowed `VM-T03(e)` to assert only what home can enforce (dump-vs-manifest `return_freeze_id` mismatch and any dump after a completed return) and recorded the owner-accepted residual risk in §14.2. Updated §10.2 step 4, §13.1 `VM-T03(e)`, §14.2, and `FR-VAC-02`.
- **`VH-01-F2`** — Fixed. Added between-renames recovery detection and idempotent already-completed checks to both `scripts/vacation.sh rollback <H>` and `scripts/vacation.sh resume-aborted-return <H>`, and defined safe cleanup of an older `smartrss_aborted_return_<H8>` before renaming (only when both `$POSTGRES_DB` and `smartrss_pre_return_<H8>` exist) so a second rollback never collides or loses data. Updated §10.2 step 5, `FR-VAC-02`, and extended `VM-T03(f)` with interrupted `rollback`, interrupted `resume-aborted-return`, and second-rollback collision tests.
- **`VH-06-F1`** — Fixed. Updated `scripts/vacation.sh leave` and `freeze-return` to record running `api`/`worker` services before stopping them, automatically restart whatever was running if `handoff freeze` refuses, and start only `api` if dumping fails *after* `freeze` committed while printing the exact re-export command. Added symmetric **`scripts/vacation.sh export-leave`** (`Makefile` target `vacation-export-leave`) for re-exporting a departure dump from an already-`frozen/home` DB. Updated §10.2 steps 1 & 3, `FR-VAC-02`, `architecture.md`, and added `VM-T03(h)`.
- **`VH-09-F1`** — Fixed. Updated `scripts/vacation.sh activate` Step 1 so an existing `active/vacation` DB with the **same** `handoff_id` skips Steps 2–4 and jumps directly to Step 5 (preserving idempotent post-swap recovery), while a different `handoff_id` or `frozen/vacation` refuses explicitly citing `wipe-laptop`. Added **`scripts/vacation.sh wipe-laptop --confirm-reclaimed`** (accepting `active/vacation` or `frozen/vacation` with a permanent-deletion warning) so a recovered laptop can be wiped after home emergency reclaim. Updated §9.3, §10.2 steps 2 & 5, `FR-VAC-02`, `VM-T03(g)`, and `VM-T15`.

### Nit
- **`VH-07-F1`** — Fixed. Collapsed §9.2 Mid-Trip Upgrade Procedure step 3 to the single explicit `smartrss db migrate --allow-frozen-upgrade` path on home before `vacation.sh return`, and added the corresponding test assertion to `VM-T10(d)`.
- **`VH-15-F1`** — Fixed. Named the exact `Makefile` target **`make test-vacation-docker`** for `VM-T18` and specified that it must run before implementation approval and before any release touching `scripts/vacation.sh` or `docker-compose.yml` (§13, §13.4 `VM-T18`, `NFR-OPS-05`).

### Verification — Pass 2 (`make check`)
- `make check`: `633` backend passed (total `90%`, critical gate OK `53/53 >= 90%`), `33` runner passed (`95%`), `2` `eval-hhem` passed (`1` skipped), `154` frontend passed (`90.46%` lines / `90.83%` branches, critical gate OK `10/10 >= 90%`, core `5/5 >= 80%`). *(Docs-only branch; no application code modified.)*

---

## Verification pass 2 (2027-01-01)

- **Verifier:** Claude Code (Opus 5.6), at `4be730a`. As in pass 1, this ran in the session that wrote the review, not a fresh one. The verifier did not write the fixes.
- **Method:** read the full diff since `e65d2c9` and checked the code facts the fixes rely on. There is no application code to revert or test.
- **`make check`:** exit 0. 633 backend, 33 runner, 2 `eval-hhem` (1 skipped) and 154 frontend tests passed; coverage gates OK. Unchanged from pass 1.
- **Result:** 5 of 7 follow-ups resolved, 2 partially resolved. No Blocker or Major remains. 3 new follow-ups, all minor.

| Follow-up | Verdict | Evidence |
| :--- | :---: | :--- |
| `VH-04-F1` (Major) | ⚠️ | The stuck button is fixed: one settle operation covers completion, skipped polls, outage, sleep, startup, `off` and expiry, and each emits a sync event. The client can also expire a wave by itself. That formula has the wrong sign: `VH-04-F2`. |
| `VH-01-F1` | ✅ | `return` shows the freeze time and asks for confirmation. `VM-T03(e)` tests only what home can enforce. |
| `VH-01-F2` | ✅ | Both commands detect an interruption between renames, and a second rollback can't collide. A separate hazard in `resume-aborted-return` is `VH-01-F3`. |
| `VH-06-F1` | ✅ | Every failure path restarts the right services, and `export-leave` retries a failed departure dump. |
| `VH-09-F1` | ⚠️ | Re-running `activate` for the same handoff is allowed, and a reclaimed laptop can be wiped. The resumed step may find the stack stopped: `VH-09-F2`. |
| `VH-07-F1` | ✅ | One explicit `--allow-frozen-upgrade` path, tested in `VM-T10(d)`. |
| `VH-15-F1` | ✅ | `make test-vacation-docker`, with a rule for when it must run. |

Both accepted residual risks are recorded in design §14.2.

### Follow-ups

#### VH-04-F2 (Minor) — The client's expiry formula corrects clock drift in the wrong direction
**Location:** §3.3 (`now + clockDrift`), §6.1 "Worker-stopped safety", §11 item 3 (`nowMs + clockDriftMs`).

`computeClockDriftMs` returns **client minus server** (`reconciliation.ts:333`), so server time is `nowMs - clockDriftMs`. Adding the drift doubles the error. A client 10 minutes slow would keep "Fetch now" disabled about 20 minutes too long when the worker is stopped; one 15 or more minutes fast would never show "Fetching…".

**Expected fix.** Use `nowMs - clockDriftMs` in all three places. Add a slow-clock and a fast-clock case to `VM-T17`.

#### VH-09-F2 (Minor) — Resuming at step 5 doesn't start the stack
**Location:** §10.2 step 2 (Step 1(a)) and step 4 (Recovery detector).

Step 4 stops `api` and `worker`, renames the databases, then runs `docker compose up`. If it is interrupted after the second rename but before `up` finishes, a re-run jumps to step 5, which only checks health. The containers are still stopped, so the check fails on every retry. `return` has the same gap when it finds the handoff already `returned`.

**Expected fix.** Start step 5 with `docker compose up -d --wait` in both commands. Add an interruption between the second rename and `up` to `VM-T03(d)` and `(g)`.

#### VH-01-F3 (Minor) — `resume-aborted-return` can leave two active servers
**Location:** §10.2 step 5.

After a rollback, the script offers `cancel-return` on the laptop as option 3. If the user takes it and later runs `resume-aborted-return` at home, both servers are active and their histories diverge silently, which is the `V-1` risk. Home can't detect this, and the command gives no warning.

**Expected fix.** Require an explicit flag, such as `--confirm-laptop-still-frozen`, with a message explaining why, as `cancel-return` already does. Add the refusal without the flag to `VM-T03(f)`.

### Notes for implementation (no design change required)
- **N-1:** "Worker startup" must mean the daemon only. If `worker run-once` also settled the wave at startup, "Fetch now" would never work in cron mode.
- **N-2:** A poll that returns `skipped` with `repoll_needed=True` runs again. Count only its final result, or the wave can settle early.

---

## Resolutions — Pass 3 (2027-01-01 — Antigravity)

All 3 minor pass-2 follow-ups (`VH-04-F2`, `VH-09-F2`, `VH-01-F3`) have been addressed across [`docs/design/vacation-mode-step1-handoff.md`](../design/vacation-mode-step1-handoff.md) and [`docs/requirements.md`](../requirements.md), and implementation notes `N-1` and `N-2` have also been clarified in §6.1. (Design-only pass; no application code modified.)

### Minor
- **`VH-04-F2`** — Fixed. Corrected the client wave-expiry formula from `now + clockDrift` / `nowMs + clockDriftMs` to **`now - clockDrift`** / **`nowMs - clockDriftMs`** in §3.3, §6.1 ("Worker-stopped safety"), and §11 item 3, explicitly noting that `computeClockDriftMs` (`frontend/src/sync/reconciliation.ts:333`) returns `client - server` so `nowMs - clockDriftMs` is estimated server time. Extended `VM-T17` with both slow-clock (`clockDriftMs = -600_000`, 10 min behind server) and fast-clock (`clockDriftMs = +1_200_000`, 20 min ahead of server) test cases.
- **`VH-09-F2`** — Fixed. Updated Step 5 of both `scripts/vacation.sh activate` (§10.2 step 2) and `scripts/vacation.sh return` (§10.2 step 4) to start with **`docker compose up -d --wait`** (idempotent when already up) before `/api/v1/health` verification, and updated Step 1(a) / Step 4 recovery text accordingly. Extended `VM-T03(d)` (return) and `VM-T03(g)` (activate) with interruption-after-second-rename-before-`up` test cases.
- **`VH-01-F3`** — Fixed. Required an explicit **`--confirm-laptop-still-frozen`** flag on `scripts/vacation.sh resume-aborted-return <handoff_id> --confirm-laptop-still-frozen` (§10.2 step 5, rollback option 1 text, and `FR-VAC-02`), refusing non-zero without the flag with an explicit `V-1` split-brain warning explaining that home cannot observe whether `cancel-return` was run on the laptop. Extended `VM-T03(f)` with the refusal-without-flag test case.

### Notes acknowledged for implementation
- **`N-1` & `N-2`** — Clarified in §6.1: startup wave settlement runs in worker daemon startup only (never `worker run-once`), and `active_fetch_wave_skipped` counts only a poll's final result after any `repoll_needed=True` retry.

### Verification — Pass 3 (`make check`)
- `make check`: `633` backend passed (total `90%`, critical gate OK `53/53 >= 90%`), `33` runner passed (`95%`), `2` `eval-hhem` passed (`1` skipped), `154` frontend passed (`90.46%` lines / `90.83%` branches, critical gate OK `10/10 >= 90%`, core `5/5 >= 80%`). *(Docs-only branch; no application code modified.)*

---

## Verification pass 3 (2027-01-01)

- **Verifier:** Claude Code (Opus 5.6), at `122d274`. As in passes 1 and 2, this ran in the session that wrote the review, not a fresh one. The verifier did not write the fixes.
- **Method:** read the full diff since `4be730a` and searched for remaining uses of the old drift formula. There is no application code to revert or test.
- **`make check`:** exit 0. 633 backend, 33 runner, 2 `eval-hhem` (1 skipped) and 154 frontend tests passed; coverage gates OK. Unchanged from pass 2.
- **Result:** 3 of 3 resolved. Nothing remains open.

| Follow-up | Verdict | Evidence |
| :--- | :---: | :--- |
| `VH-04-F2` | ✅ | All three formulas now subtract the drift, which matches `reconciliation.ts:333`. `VM-T17` covers a slow and a fast clock. This also closes `VH-04-F1`. |
| `VH-09-F2` | ✅ | Step 5 of both `activate` and `return` starts the stack before checking health. `VM-T03(d)` and `(g)` cover the interruption. This also closes `VH-09-F1`. |
| `VH-01-F3` | ✅ | `resume-aborted-return` refuses without `--confirm-laptop-still-frozen` and explains the risk. `FR-VAC-02` and `VM-T03(f)` are updated. |

**Carry into implementation:** `N-1` is now stated for settling a wave, but the same limit applies to `manual_fetch_cutoff_at` (§3.3, §6.1 "Cutoff invalidation"). Only daemon startup may advance it, not `worker run-once`; otherwise "Fetch now" would not work in cron mode. Check this in the implementation review.

### Owner decision (2027-01-01)

The project owner **approved** the vacation mode step 1 design and **accepted** ADR 0009. Implementation may start.
