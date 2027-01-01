# 0009: Single-Active-Server Vacation Mode via Explicit Handoff

- **Status**: Proposed
- **Date**: 2027-01-01
- **Related**: [Investigation: Vacation Mode](../investigations/2026-12-30-vacation-mode.md) (owner decisions `Q1`–`Q8`), [ADR 0002](0002-native-sync-api-and-detached-client-model.md), [ADR 0004](0004-sync-watermark-aggregates-and-restore-epoch.md), [ADR 0005](0005-phase1-client-origin-and-offline-shell.md), [ADR 0006](0006-lan-security-ssrf-and-content-isolation.md), [Component Design: Vacation Mode Step 1](../design/vacation-mode-step1-handoff.md)

## Context

SmartRSS runs one backend server on the home LAN while local-first clients detach and reconnect over home Wi-Fi ([ADR 0002](0002-native-sync-api-and-detached-client-model.md), [ADR 0005](0005-phase1-client-origin-and-offline-shell.md)). On a long trip away from home Wi-Fi, a detached client only sees items synced before departure, cannot fetch new articles, risks losing pre-trip items to home's 30-day unread expiration, and hits the 90-day `clock_skew` / `sync_changes` pruning limits on very long absences.

The [vacation mode investigation](../investigations/2026-12-30-vacation-mode.md) evaluated five approaches and validated the laptop hardware (`colombo`, 32 GiB VRAM, `gemma4:26b`) in a rehearsal:

- **Option A — Server handoff (single active server)**: Freeze home, copy the database to the vacation laptop, run the normal SmartRSS server stack on loopback (`127.0.0.1`), and copy the database back to home on return.
- **Option B — Fork and merge**: Run two independent active servers and merge on return. Rejected: `poll_feed` generates independent `uuid4()` item IDs on each side, so merging requires remapping IDs across enrichments, embeddings, tags, transcripts, research sources, feedback, clusters, digests, and settings — multi-master complexity for one user who is only in one place.
- **Option C — Handoff + home collector**: Option A plus home continuing to collect raw articles while frozen to eliminate gaps during long laptop shutdowns. Deferred to an optional Step 2 (`Q6`): the rehearsal missed zero articles across a 10½-hour shutdown, and revisiting after a real trip keeps Step 1 small and safe.
- **Option D — VPN / tunnel to home**: Rejected (`Q1`): conflicts with the permanent no-public-internet / no-VPN non-goal and fails if home loses power or internet.
- **Option E — Browser client fetches feeds directly**: Rejected: CORS blocks cross-origin fetches and browsers lack extraction, clustering, mini-research, and local LLM enrichment.

## Decision

Adopt **Option A (single-active-server handoff)** as Vacation Mode Step 1, enforcing a strict single-writer invariant across home and vacation servers:

1. **Database-persisted server role (`V-1`)**:
   - Store `server_role` (`active` | `frozen`), `server_mode` (`home` | `vacation`), `handoff_id`, `frozen_at`, and `frozen_at_seq` in PostgreSQL (`sync_state`) alongside a permanent `handoff_events` audit table.
   - Enforce `server_role = 'active'` at every write boundary: API mutation middleware (`503 server_frozen`), `SyncLogWriter.record()` under `sync_state FOR UPDATE`, worker `claim_next_job` / scheduler / reaper / `run-once`, and CLI write commands. Stopping containers alone is never relied upon as the safety guard.
2. **Explicit handoff, verified atomic return, and emergency reclaim**:
   - **Departure (planned trips only, `Q4`)**: Freeze home (`server_role = 'frozen'`, recording `handoff_id`, `frozen_at_seq`, and home's saved per-machine settings), dump PostgreSQL + a SHA-256/version/schema/embed-model manifest (`V-6`), restore onto the laptop, clear DB model/context overrides to inherit the laptop's `.env` (`V-5`), default `fetch_mode` to `manual` (`Q7`), rotate `instance_epoch`, and activate (`server_role = 'active'`, `server_mode = 'vacation'`).
   - **Return**: Freeze the vacation server, verify on home that `server_role = 'frozen'`, `handoff_id` matches, and `current_seq == frozen_at_seq` (proving zero home divergence), restore into a **new** PostgreSQL database, verify durable tables and `pgvector`, restore home's saved per-machine settings (`V-5`), rotate `instance_epoch`, activate, and swap databases while keeping the pre-return home DB for rollback. Delete transfer dumps immediately after verified activation/return (`V-7`).
   - **Emergency reclaim**: If the laptop is lost or broken, home can reclaim `active` status (keeping all pre-departure history and recording the abandoned `handoff_id` as `reclaimed` so a stale return dump is refused).
   - Strictly one active server at any time (`Q5`); no second vacation server.
3. **Zero-loss pre-push epoch safety (`V-2`) and read-only other clients (`Q8`)**:
   - Add optional `expected_epoch` to `POST /api/v1/sync/push` returning HTTP `409 epoch_mismatch` before evaluating any mutation when the server's epoch changed, and return HTTP `503 server_frozen` when frozen.
   - While home is frozen, other clients enter a read-only `server_frozen` state: reads and `GET` sync continue, local mutations stay queued in the Dexie outbox without failing or quarantining, and after home returns and rotates `instance_epoch`, `409 epoch_mismatch` triggers `prepareOutboxForRestore` (rewriting scoped bulk mark-reads into chunked `scope='items'`) + `bootstrap` + per-field LWW outbox flush.
4. **Loopback-only vacation network exposure (`V-3`)**:
   - Add `LAN_BIND_ADDR` (default `0.0.0.0` on home; required `127.0.0.1` or `::1` in vacation mode) so Docker-published `web` ports never expose plain-HTTP SmartRSS on untrusted Wi-Fi. Host-native Ollama stays bound to the Docker bridge per [ADR 0006](0006-lan-security-ssrf-and-content-isolation.md).
5. **Server-wide fetch control (`§5.1`, `Q7`) and bad-network / sleep resilience (`V-4`)**:
   - Add synced `app_settings.fetch_mode` (`auto` | `manual` | `off`), defaulting to `manual` on vacation activation, governing all outbound internet stages (`poll_feed`, `extract_content`, `mini_research`, `fetch_audio`) while allowing local LLM/embedding/reading work to continue unimpeded.
   - Add a `SafeHttpClient`-backed connectivity pre-check (`V-4`) and wall-vs-monotonic clock sleep-resume detector so offline periods, captive portals, and laptop suspend/resume never falsely mark feeds `broken` or resume stale manual fetch waves on unexpected Wi-Fi.

## Consequences

- **Easier**: Zero multi-master merge conflicts; every SmartRSS feature (including adding feeds, clustering, Dig Deeper, and local LLM enrichment on `gemma4:26b`) works identically while away; reuses existing `pg_dump`/`pg_restore`, `instance_epoch` recovery, device token hashes, and client origin-switching; home collector (Option C) and unplanned-trip support remain clean additive follow-ups because home makes zero user writes while frozen.
- **Harder**: Requires an explicit pre-departure handoff on home LAN and matching SmartRSS releases on both machines (`V-6`); adds migration `0013` and new sync fields, requiring a minor release (`v1.1`, `development-process.md` §4.4); articles published during long laptop shutdowns or long gaps between manual `"Fetch now"` runs can roll off short RSS feeds until optional Step 2 (home collector) is built; laptop carries full reading history and hashed device tokens so full-disk encryption is strongly recommended (`V-7`).
