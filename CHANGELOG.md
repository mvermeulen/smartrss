# Changelog

Notable changes to SmartRSS, newest first. Versions are git tags: `vMAJOR.MINOR` for a feature release and `vMAJOR.MINOR.PATCH` for a fix release. The backend (`smartrss.__version__`, reported by `/api/v1/health`) and the frontend package carry the matching `MAJOR.MINOR.PATCH`. Any client `X.Y.*` works with any server `X.Y.*`. A change that breaks that goes under a `### Requires minor release` heading in `## Unreleased` ([development-process.md §4.4](docs/development-process.md#44-versioning--clientserver-compatibility)).

Each milestone has a component design in [`docs/design/`](docs/design/README.md) and recorded design and implementation reviews in [`docs/reviews/`](docs/reviews/).

## Unreleased

## 1.0.5 — 2026-12-21

Fix release for 1.0: the running client and server versions are now shown in System Health, and the CLI gains `smartrss --version`. No database migration, no configuration change, and no API or sync-protocol change: any `1.0.*` client works with any `1.0.*` server. The browser app changed, so clients should be reinstalled.

### Added

- **Client & server version display** — the System Health header now shows the running client bundle version + 12-char build hash alongside the server version observed from `/api/v1/health` (e.g., `Client v1.0.4 (a1b2c3d4e5f6) · Server v1.0.4`), with an inline amber `Version mismatch` badge + tooltip when `MAJOR.MINOR` differs (patch differences stay clean). Server version is persisted locally in Dexie `client_meta["server_version"]` (zero DB migration, zero Dexie schema bump), refreshed independently of sync state (including `sync_error`, `auth_revoked`, `visibilitychange`, manual **Refresh**, and the 60 s running-row tick), and annotated with `(last seen <rel>)` when the latest check failed or `(checked <rel>)` after 5 minutes. Design: [`client-server-version-display.md`](docs/design/client-server-version-display.md); reviews: [`VR-01`–`VR-09`](docs/reviews/2026-12-21-version-display-design-review.md), [`VI-01`–`VI-06`, `VI-02-F1`](docs/reviews/2026-12-21-version-display-implementation-review.md).
- **`smartrss --version` / `-V` CLI flag** — prints `smartrss.__version__` eagerly and exits `0` without requiring `.env` or a database connection (for example `docker compose exec api smartrss --version`). Design `VD-Q4`.

### Changed

- Frontend Vite production builds now sort emitted bundle entries deterministically before computing the 12-char `__SMARTRSS_BUILD_HASH__` and inject that shared hash into both `dist/sw.js` and application JS chunks (failing loudly if either injection misses). Because bundle ordering is now deterministic, upgrading triggers one normal Service Worker cache-name change (`"A new version of SmartRSS is ready"` → **Reload**).
- **Client/server compatibility rule** (process): any client `X.Y.*` must work with any server `X.Y.*`. Changes that break this are flagged under `### Requires minor release` in this changelog and force a minor release ([development-process.md §4.4](docs/development-process.md#44-versioning--clientserver-compatibility)).

### Upgrading from 1.0.4

1. `make backup`
2. `git pull` (or check out `v1.0.5`), then `make up`. `/api/v1/health` then reports `"version": "1.0.5"`, and on the server host `docker compose exec api smartrss --version` prints `1.0.5`.
3. `make doctor` on the server should print only `[OK]` lines.
4. Clients: `make install-client API_ORIGIN=http://<server-lan-ip>:8080`, then **Reload** on the update banner. (The Service Worker cache name changes once on this upgrade because the build hash is now computed deterministically; that is expected.)
5. Check in the UI: open **System Health**. Its header should read `Client v1.0.5 (<build-hash>) · Server v1.0.5` with no amber **Version mismatch** badge. (A 1.0.4 client has no version line; it appears after step 4.)

## 1.0.4 — 2026-12-21

Fix release for 1.0: System Health run history in daemon mode, and arXiv mini-research source selection. No database migration and no required configuration change (the new `WORKER_RUN_WINDOW_MINUTES` defaults to `60`). The browser app changed (System Health panel), so clients should be reinstalled.

### Added

- **Daemon pipeline run windows** — continuous daemon mode (`WORKER_MODE=daemon`, `smartrss worker run`) now populates the System Health run history by writing one aligned UTC `pipeline_runs` row per window (`trigger='scheduler_window'`, default 60 minutes, configurable via `WORKER_RUN_WINDOW_MINUTES` for divisors of `1440` in `[5, 1440]`). No database migration is required. Design: [`daemon-pipeline-run-windows.md`](docs/design/daemon-pipeline-run-windows.md); reviews: [`DW-01`–`DW-11`](docs/reviews/2026-12-20-daemon-run-windows-design-review.md), [`RW-01`–`RW-04`](docs/reviews/2026-12-20-daemon-run-windows-implementation-review.md):
  - Opens a live `running` row on startup, checkpoints counters/stages/notes every 60 s, and rolls over atomically at UTC window boundaries (writing zero-count `completed` rows when idle so a gap strictly indicates downtime or `schema_behind`).
  - Counts all I/O and production LLM stages with `cron_cli` parity (`shadow_enrich_item` excluded), marks windows `partial` when `chat_breaker`/`embed_breaker` open (`llm_breaker_open`) or `schema_behind` interrupts an active window, preserves snapshots across `CancelledError` and multi-window DB outages up to 24 h via a bounded FIFO retry queue, and sweeps orphaned `running` daemon rows on startup and inside a `SAVEPOINT`-isolated reaper pass (both daemon and `run-once`).
  - Finalizes clean `SIGTERM`/`SIGINT` stops as `partial` / `worker_shutdown` and abnormal `all_io_dead` crashes as `failed` / `io_workers_dead`, with all shutdown teardown steps (including pre-drain checkpoint and `engine.dispose()`) hard-bounded within Docker's `40s` `stop_grace_period`.

### Fixed

- `smartrss worker run-once` fatal-error finalization now records `items_researched`, `audio_fetched`, `audio_transcribed`, `total_audio_gpu_ms`, and `notes` on both the finalized `pipeline_runs` row and the returned `RunOnceSummary` (sharing one counter-serialization helper across all run finalizers).
- Cancelled daemon I/O and LLM worker slots now keep unreleased jobs in `in_flight` when shutdown release raises or times out so the supervisor's bounded fallback release can requeue them (`RW-02`).
- Mini-research for arXiv feed items (and other paper/repository hosts) now reliably selects and fetches the paper PDF (or `/html/` full text when PDFs are disabled) instead of wasting source slots on login-only `/auth/show-endorsers/` pages, Hugging Face docs/org links, or the paper's self-referential DOI abstract. Report: [`AR-01`–`AR-03`](docs/reviews/2026-12-11-v1.0.3-arxiv-research-link-selection.md):
  - Restricted Tier-A paper scoring to recognized paper URL patterns on `arxiv.org`, `openreview.net`, `aclanthology.org`, `biorxiv.org`, `medrxiv.org`, `papers.ssrn.com`, and `doi.org`, and Tier-B repository scoring to concrete repository paths on `github.com`, `gitlab.com`, `codeberg.org`, and `huggingface.co`, dropping non-paper/non-repo navigation and docs pages on those hosts.
  - Ranked an item's own paper PDF (hop 0) first ahead of outbound links when PDFs are allowed, and broke equal-score ties in favor of PDF targets before URL order.
  - Rewrote arXiv-issued DOIs (`doi.org/10.48550/arXiv.<id>`) to the canonical arXiv paper URL, added post-fetch self-duplicate detection (final URL and normalized body hash, covering hops 1 and 2) recorded as `skipped_guardrail` without consuming a source slot, and pruned obsolete `research_sources` rows on forced re-fetches ("Dig Deeper") once a new `ok` source succeeds (preserving prior `ok` rows on total failure).
  - Deduplicated versioned and unversioned links to the same arXiv paper ID and content variant (`pdf` / `html` / `abs`), keeping the item's own version or unversioned URL while keeping arXiv `/html/` full-text renderings available when PDF fetching is disabled.

### Changed

- System Health's **Recent Pipeline Runs** table (renamed from "Recent Pipeline / Cron Runs") now displays human-friendly trigger labels (`daemon window`, `cron`, `manual`), rounded human-readable durations (including live-ticking `<elapsed> so far` with 15 s ticks and 60 s visibility-gated health refreshes while a run is active), `—` for empty stage lists, and subtle `run.notes` sub-lines under Status (`llm_breaker_open`, `schema_behind`, `worker_shutdown`, `io_workers_dead`, `worker_lost`, `checkpoint_failed=N`). Clients need `make install-client` and **Reload** on the update banner to pick up the UI changes.
- Research token budgets in enrichment prompts (`_format_research_sources_block`) are now shared by need (water-filling) rather than split evenly, so unused tokens from short sources are redistributed to longer sources such as PDFs while staying within `research_budget` (`AR-02`).

### Upgrading from 1.0.3

1. `make backup`
2. `git pull` (or check out `v1.0.4`), then `make up`. `/api/v1/health` then reports `"version": "1.0.4"`. On a daemon deployment, System Health → **Recent Pipeline Runs** shows a `daemon window` row marked `running` within a minute of the worker starting.
3. `make doctor` on the server should print only `[OK]` lines.
4. Clients: `make install-client API_ORIGIN=http://<server-lan-ip>:8080`, then **Reload** on the update banner, to get the new System Health panel.
5. Optional: arXiv items researched before this release keep their old sources. Use **Dig Deeper** on an item to refetch its sources with the new selection; it also removes the obsolete DOI and endorsers-page rows.

## 1.0.3 — 2026-12-08

Fix release for 1.0: deploy and client-install scripts. No database migration, no configuration change, and no change to the application itself apart from the version number.

### Fixed

- `make install-client INSTALL_CLIENT_ARGS="--from-docker"` no longer issues invalid `docker compose create --no-deps web`, never resolves or removes a live `web` container (uses `docker create` / `docker rm` on an owned temporary container), and streams files via `docker cp … - | tar -x` so snap-packaged Docker works cleanly. Report: [`DP-01`–`DP-03`](docs/reviews/2026-12-08-v1.0.2-deploy-and-client-install-scripts.md).
- `scripts/check-prereqs.sh` now suggests `--from-docker` and `--from-dist` when Node/npm are missing or `< 22` in `--mode client`, and emits a `NOTE:` when `docker` resolves under `/snap/` (`DP-06`).

### Added

- `make recover-env` (`scripts/setup-server.sh --recover-env`) to rebuild a verified, mode-`0600` `.env` from existing Compose containers without printing secrets if `.env` is lost beside a running stack (`DP-04`).
- `make doctor` (`scripts/doctor.sh`), a read-only server-host deployment status summary checking checkout vs. running API version, `.env`/`pgdata`/containers, Compose and `systemd` units, `smartrss llm health`, client `ALLOWED_HOSTS`/`CORS_ALLOW_ORIGINS` alignment, and newest backup age (`DP-05`).

### Upgrading from 1.0.2

1. `make backup`
2. `git pull` (or check out `v1.0.3`), then `make up`. `/api/v1/health` then reports `"version": "1.0.3"`.
3. `make doctor` on the server should print only `[OK]` lines.
4. Clients: optional. The browser app is unchanged from 1.0.2 except for its version number; `make install-client API_ORIGIN=http://<server-lan-ip>:8080` followed by **Reload** on the banner keeps it in step.

## 1.0.2 — 2026-12-08

Fix release for 1.0. No database migration and no configuration change.

### Fixed

- After the `n` shortcut (Feed Notes) had been used once, selecting any other item re-opened the Feed Notes drawer and moved keyboard focus into its input, so `j`, `k`, `m`, `s`, `u`, `d` and the other shortcuts were ignored until `Escape`. The drawer now opens and takes focus only when `n` is pressed, and closes when a different item is selected. Report: [`FT-01`, `FT-02`](docs/reviews/2026-12-08-1g-t15-flaky-feedback-e2e.md). Client-side: needs `make install-client` and the **Reload** banner.

### Changed

- The Feed Notes drawer now closes when a different item is selected. Before, it stayed open.

### Upgrading from 1.0.1

1. `make backup`
2. `git pull` (or check out `v1.0.2`), then `make up`. `/api/v1/health` then reports `"version": "1.0.2"`.
3. On each client machine: `make install-client API_ORIGIN=http://<server-lan-ip>:8080`, then click **Reload** on the "A new version of SmartRSS is ready." banner. The fix is in the client.

## 1.0.1 — 2026-12-08

Fix release for 1.0. No database migration and no configuration change.

### Fixed

- "Mark all in view read" (and `Shift+A`) marked every unread item in the sidebar scope, ignoring the tag, tier and depth filters, the Starred view and the Starred read-state filter. It now marks only the items shown, and the confirmation states how many items and which filters apply. Unread items of unsubscribed feeds, which these views hide, are no longer marked. `Shift+A` is disabled in search and Expired / Archive views. Report: [`BR-01`, `BR-02`](docs/reviews/2026-12-08-v1.0-bulk-read-ignores-filters.md). Clients need `make install-client` and the **Reload** banner to pick this up.
- `web` kept proxying `/api/` to the old container IP after `api` was recreated (for example `make up` after editing `.env`), so the UI loaded but every API call, including pairing, returned `502` until `docker compose restart web`. nginx now re-resolves `api` through Docker's DNS on each request, so no restart is needed.

### Upgrading from 1.0

1. `make backup`
2. `git pull` (or check out `v1.0.1`), then `make up`. `/api/v1/health` then reports `"version": "1.0.1"`.
3. On each client machine: `make install-client API_ORIGIN=http://<server-lan-ip>:8080`, then click **Reload** on the "A new version of SmartRSS is ready." banner. The bulk mark-read fix is in the client, so a client that is not updated keeps the bug.

## 1.0.0 — 2026-12-07

Phase 1 (Ubuntu server and local-first laptop client) is complete: every Phase 1 milestone with approved requirements is implemented and approved. Milestone `1j` (automatic transcription and whole-episode summaries) was only noted in the requirements and is not part of 1.0.

### Added since 0.9

- **Digests, newsletters and podcast show notes (`1h`)** — per-feed content kind (`article` / `digest` / `podcast`) with server suggestions, deterministic per-entry extraction and triage for digest issues, per-entry "Dig Deeper", "Also in your feeds" coverage, and feed discovery from a site URL (`smartrss feeds discover`). Design: [`1h`](docs/design/1h-digests-newsletters-and-podcasts.md).
- **Podcast audio and transcripts on request (`1i`)** — "Transcribe episode" on any audio item, publisher-transcript parsing, a host-native `whisper.cpp` transcriber behind the Docker bridge, a bounded rebuildable audio cache, transcript-grounded digest entries and transcript search. Design: [`1i`](docs/design/1i-podcast-audio-and-transcripts.md), [ADR 0007](docs/decisions/0007-host-native-transcriber-and-audio-cache-boundary.md).
- **Model catalog, GPU fit and runtime model settings (`1k`)** — a checked-in chat model catalog, GPU-fit estimates for installed models with 96 / 32 / 16 GiB tier presets, and switching the chat model and `num_ctx` from Settings → Model or `smartrss llm config` without restarting containers, with audit and one-command revert. Design: [`1k`](docs/design/1k-model-catalog-and-settings.md).
- **Model evaluation (`1l`)** — frozen bake-off datasets, an objective bake-off with a self-consistency noise floor, the opt-in `eval-hhem` faithfulness profile, blind A/B shadow enrichment with a Compare view, a larger-model judge behind an agreement gate, and decision records under [`docs/evaluations/`](docs/evaluations/). Design: [`1l`](docs/design/1l-model-evaluation.md), [ADR 0008](docs/decisions/0008-opt-in-eval-classifier-profile.md).
- Model catalog refreshed from the 2026-12-06 upstream update.

### Fixed in this release

- `deploy/systemd/smartrss-whisper.service` could not start on a fresh install: `ExecStart=${WHISPER_SERVER_BIN} …` fails with "Command ${WHISPER_SERVER_BIN} is not executable" because systemd does not expand a variable in the executable position. The unit now runs `/usr/bin/env ${WHISPER_SERVER_BIN} …`. Re-run `make install-whisper` to pick it up (an existing `whisper.env` is kept).

### Upgrading from 0.9

1. `make backup`
2. `git pull` (or check out `v1.0`), then `make up`. This rebuilds the images, stops the worker, applies migrations `0009`–`0012`, and restarts the stack.
3. `curl http://localhost:8080/api/v1/health` (reports `"version": "1.0.0"`) and `docker compose exec api smartrss llm health`.
4. On each client machine: `make install-client API_ORIGIN=http://<server-lan-ip>:8080`, then click **Reload** on the "A new version of SmartRSS is ready." banner.
5. Optional, per feature:
   - digest or podcast feeds: `smartrss feeds set-kind <feed_id> digest --reprocess-recent 10`;
   - transcription: set `TRANSCRIBER_BASE_URL` in `.env` and run `make install-whisper`;
   - model evaluation: `docker compose --profile eval up -d eval-hhem` and set `HHEM_BASE_URL`. `make up` does not start this profile.

See the [README](README.md) for the full commands.

### Known limitations

- Benchmark and threshold figures in the README were measured on the Ryzen AI Max+ PRO 495 development host; they have not been re-run on the Ryzen AI Max+ 395 target.
- PyMuPDF is AGPL-3.0 / commercial. This matters only to someone who redistributes SmartRSS together with it; see [License](README.md#license).

## 0.9.0 — 2026-12-01

First tagged release: milestones `1a`–`1g` and `1d-ops`.

- **`1a`** backend foundation: Docker Compose stack, PostgreSQL job queue, device pairing and `Host` / CORS hardening, the SSRF-safe `SafeHttpClient`, polite polling and sandboxed full-text extraction.
- **`1b`** commit-ordered sync (`bootstrap` / `pull` / `push`, `instance_epoch` restore detection, per-field last-writer-wins) and PostgreSQL full-text search.
- **`1c`** local-first React + Dexie.js reader served from `localhost`, Service Worker offline shell, mutation outbox and detached local search.
- **`1d-ops`** guided `make setup`, headless feed CLI, OPML backup snapshot, fenced full resync.
- **`1d`** local LLM adapter (Ollama and `llama.cpp`), structured enrichment, prompt and Interest Profile editor, pause / quiet hours / cron-window scheduling.
- **`1e`** exact-URL deduplication, versioned embeddings and story clustering.
- **`1f`** mini-research with sandboxed PDF and HTML extraction, and "Dig Deeper".
- **`1g`** thumbs up / down feedback, per-feed instruction notes, calibration examples and offline relevance evaluation.
