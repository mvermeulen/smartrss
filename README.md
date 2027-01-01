# SmartRSS

Self-hosted, single-user, LAN-first RSS reader with an SSRF-hardened backend, commit-ordered sync engine + PostgreSQL FTS search, and a local-first Ubuntu SPA with Service Worker offline reload survival.

> **Release 1.0** (tag `v1.0`, 2026-12-07; current fix release `v1.0.5`, 2026-12-21) — Phase 1 is complete: milestones `1a`–`1c`, `1d-ops`, `1d`–`1i`, `1k` & `1l` are `Implemented & Approved`. See the [changelog](CHANGELOG.md) for what changed since `v0.9` and how to upgrade. Milestone `1j` (automatic transcription) and the Phase 2 Android client are not part of 1.0. Post-1.0: [daemon pipeline run windows](docs/design/daemon-pipeline-run-windows.md) (System Health run history in daemon mode) is `Implemented & Approved` (2026-12-21) and shipped in `v1.0.4`; [client/server version display](docs/design/client-server-version-display.md) (System Health client/server versions, `smartrss --version`) is `Implemented & Approved` (2026-12-21) and shipped in `v1.0.5`; [vacation mode step 1 — server handoff](docs/design/vacation-mode-step1-handoff.md) is `In Design Review` (2027-01-01).
>
> **Included:** Backend Foundation & Extraction ([`1a`](docs/design/1a-backend-ingestion-and-security.md)), Sync Engine & Search ([`1b`](docs/design/1b-sync-protocol-and-search.md)), Local-First Ubuntu Reader UI, Detached Offline Shell & System Health ([`1c`](docs/design/1c-client-ui-and-offline-shell.md)), Guided Server Setup, Headless Feed CLI, Backup OPML & Sync Resync Fencing ([`1d-ops`](docs/design/1d-ops-setup-and-cli.md)), Local LLM Adapter, Structured Enrichment, Prompt/Profile Config & Scheduling ([`1d`](docs/design/1d-llm-adapter-and-enrichment.md)), Deduplication, Versioned Embeddings & Story Clustering ([`1e`](docs/design/1e-deduplication-and-clustering.md)), Mini-Research & Sandboxed PDFs ([`1f`](docs/design/1f-mini-research-and-pdfs.md)), Explicit Feedback Loop, Feed Instructions & Offline Relevance Evaluation ([`1g`](docs/design/1g-feedback-and-evaluation.md)), Digests, Newsletters & Podcast Show Notes ([`1h`](docs/design/1h-digests-newsletters-and-podcasts.md)), Podcast Audio & Transcripts on Request ([`1i`](docs/design/1i-podcast-audio-and-transcripts.md)), Model Catalog, GPU Fit & Runtime Model Settings ([`1k`](docs/design/1k-model-catalog-and-settings.md)), and Model Evaluation ([`1l`](docs/design/1l-model-evaluation.md)).

## Guided First-Time Setup (`make setup`)

For a fresh LAN server (Ubuntu / Debian with Docker and Docker Compose v2 installed and your user in the `docker` group), run the idempotent guided setup script:

```bash
make setup
```

`make setup` (wrapping [`scripts/setup-server.sh`](scripts/setup-server.sh)) never invokes `sudo` and performs:
1. Prerequisite checks (`docker`, `docker compose`, daemon access) with actionable hints on failure.
2. Safe `.env` creation (mode `0600`, atomic `O_EXCL` + `os.link`) with a freshly generated `POSTGRES_PASSWORD`, auto-detected LAN IPv4 (and resolvable `.local` mDNS hostname if active) in `ALLOWED_HOSTS` / `CORS_ALLOW_ORIGINS`, and `WORKER_MODE` (`daemon` or `cron`). Re-running `make setup` preserves an existing `.env` byte-for-byte.
3. Ordered startup (`Y-09`, `Y-09-F1`): builds the shared `smartrss-backend:local` image and `web` image (`docker compose build api web`), stops any running `worker` (`docker compose stop worker`), starts `db`, applies Alembic migrations (`docker compose run --rm -T api smartrss db migrate`) **before** starting `api`, `worker`, or `web`, starts `api` to enqueue idempotent backfills, starts the remaining services, and polls `/api/v1/health` through the `web` reverse proxy.
4. Optional user `systemd` worker timer installation (`--worker-mode cron --install-worker-timer`), optional OPML seeding (`--opml feeds.opml`), and prints a fresh pairing code plus the exact `make install-client API_ORIGIN=...` command for your laptop.

Non-interactive / flag-driven example:
```bash
make setup SETUP_ARGS="--non-interactive --worker-mode cron --install-worker-timer --lan-host 192.168.1.50 --opml ./feeds.opml"
```

- **Deployment status check (`make doctor`, server host)**: Run `make doctor` (wrapping [`scripts/doctor.sh`](scripts/doctor.sh)) on the server host at any time for a read-only, secret-free summary of checkout vs. running API version (flagging pending upgrades), `.env` permissions / `pgdata` / container state, Compose and user `systemd` services, `smartrss llm health`, localhost client `ALLOWED_HOSTS`/`CORS_ALLOW_ORIGINS` alignment, and newest backup age. Exits non-zero if anything needs attention (it is a server-host tool; on a client-only laptop, server checks report failures).
- **Upgrading & checkout hygiene**: Upgrade an existing checkout in place (`git pull && make backup && make up`, then `make doctor`). Both `.env` and the default `BACKUP_DIR=./backups` are **untracked** inside the repo checkout and will be lost if you delete and re-clone the directory — consider setting `BACKUP_DIR` outside the repo (e.g., `/var/backups/smartrss`) and configuring `BACKUP_RSYNC_TARGET`. If `.env` is accidentally lost while your containers and `pgdata` volume still exist, run `make recover-env` (`scripts/setup-server.sh --recover-env`) to rebuild a verified mode-`0600` `.env` from the existing containers before running `make backup && make up`.
- **LAN IP changes**: Assign a router DHCP reservation for the server. If the server's LAN IP changes later, edit `ALLOWED_HOSTS` and `CORS_ALLOW_ORIGINS` in your existing `.env` and restart with `make up`.
- **Upgrading from pre-`1d-ops` builds**: `api` and `worker` now share the single local image tag `smartrss-backend:local`. You can remove legacy duplicate image tags after upgrading with `docker image rm smartrss-api smartrss-worker`.

## Advanced Manual Quickstart (Docker Compose)

1. Copy `.env.example` to `.env` and set `POSTGRES_PASSWORD`, `ALLOWED_HOSTS`, and `CORS_ALLOW_ORIGINS` for your LAN host:
   ```bash
   cp .env.example .env
   ```
   *(If your home router has port-forwards exposing services on your WAN IPv4 or your host has a global IPv6 address you want unreachable from feed/article fetches, add your home WAN IPv4 `/32` and host global IPv6 prefix to `SSRF_BLOCKED_CIDRS` in `.env`.)*

2. Build, stop any running worker, apply database migrations, and start the stack (no worker runs while migrations apply; `make migrate` remains available for standalone migrations):
   ```bash
   make up
   ```

3. Pair your first device via CLI:
   ```bash
   docker compose exec api smartrss pair create --name "ThinkPad" --platform ubuntu
   ```
   Exchange the returned one-time code (`XXXX-XXXX-XXXX-XXXX`, valid 5 minutes) via:
   ```bash
   curl -X POST http://localhost:8080/api/v1/auth/pair \
     -H 'Content-Type: application/json' \
     -d '{"code":"XXXX-XXXX-XXXX-XXXX","device_name":"ThinkPad","platform":"ubuntu"}'
   ```

4. Check health:
   ```bash
   curl http://localhost:8080/api/v1/health
   ```

## Worker Execution Modes

SmartRSS supports two mutually exclusive worker modes (`WORKER_MODE=daemon` or `WORKER_MODE=cron`):

- **Daemon mode (default)**: Keep `WORKER_MODE=daemon` and `COMPOSE_PROFILES=daemon` in `.env`. Docker Compose runs the `worker` container continuously, recording aligned UTC `scheduler_window` rows in `pipeline_runs` every `WORKER_RUN_WINDOW_MINUTES` (default `60`; allowed divisors of `1440` in `[5, 1440]`), checkpointed every 60 s and visible live in System Health → **Recent Pipeline Runs**.
- **External cron / systemd timer mode**: Set `WORKER_MODE=cron` and `COMPOSE_PROFILES=` (empty) in `.env` so `docker compose up` does not start the daemon container. Invoke batches either via the shipped user `systemd` units ([`deploy/systemd/smartrss-worker.service`](deploy/systemd/smartrss-worker.service) + [`deploy/systemd/smartrss-worker.timer`](deploy/systemd/smartrss-worker.timer), installed by `make setup SETUP_ARGS="--worker-mode cron --install-worker-timer"`; enable boot persistence with `sudo loginctl enable-linger "$USER"`) **or** via host `cron` — do not enable both simultaneously. Both use the same shared `~/.local/state/smartrss/worker.lock` path (`flock -n -E 75` with `SuccessExitStatus=75` in systemd so overlapping runs skip cleanly without failing the unit):
  ```cron
  */15 * * * * cd /path/to/smartrss && /usr/bin/flock -n ~/.local/state/smartrss/worker.lock /usr/bin/docker compose run --rm -T worker smartrss worker run-once --stage all --max-duration 840 --json >> ~/.local/state/smartrss/worker.log 2>&1
  ```
  - Note: `--json` leaves Python logging unconfigured so stdout stays machine-readable JSON; any unexpected stderr warnings or tracebacks will interleave when redirecting `2>&1` (redirect stderr to a separate file if parsing `worker.log` strictly as JSONL).
  - Rotate `worker.log` via `logrotate` (or invoke the command from a `systemd` timer so output is rotated automatically by `journald`):
    ```text
    /home/<user>/.local/state/smartrss/worker.log {
        weekly
        rotate 8
        compress
        missingok
        notifempty
        copytruncate
    }
    ```

## Headless Feed CLI (`1d-ops`)

Manage subscriptions directly from the server shell without needing a browser or container bind mounts (all commands share the same transactional validation, SSRF checks, and `SyncLogWriter` path as the REST API):
```bash
# List feeds (optional --status active|paused|muted|unsubscribed, --health, --json)
docker compose exec api smartrss feeds list

# Subscribe to a feed (--create-category opts into creating a new category;
# --if-not-exists exits 0 when already active, or exit 3 with status when paused/muted)
docker compose exec api smartrss feeds add https://lwn.net/headlines/rss \
  --title "LWN.net" --category Linux --create-category --if-not-exists

# Import OPML from stdin (capped at 2 MiB; no host bind mount required)
docker compose exec -T api smartrss feeds import-opml - < ./feeds.opml

# Export pure OPML 2.0 XML to stdout (zero log noise) or atomic mode-0600 file
docker compose exec -T api smartrss feeds export-opml > ./feeds-export.opml
```

## Settings, Mini-Research & Offline Evaluation CLI (`1a` / `1d` / `1f` / `1g`)

Initial `DEFAULT_*` env vars seed `app_settings` only during the first migration; the database is authoritative thereafter:
```bash
docker compose exec api smartrss settings get
docker compose exec api smartrss settings set backfill_cap 15
docker compose exec api smartrss settings set default_expiration_days 30
docker compose exec api smartrss settings set default_poll_interval_minutes 60
# Milestone 1d LLM pause, daemon-only quiet hours, and cron-window scheduling controls
docker compose exec api smartrss settings set llm_paused true          # also sends Ollama keep_alive=0 unload
docker compose exec api smartrss settings set llm_quiet_hours_enabled true
docker compose exec api smartrss settings set llm_quiet_hours_start 9
docker compose exec api smartrss settings set llm_quiet_hours_end 17
docker compose exec api smartrss settings set enrichment_schedule_mode cron_window
docker compose exec api smartrss settings set enrichment_cron_expression "0 */2 * * *"
docker compose exec api smartrss settings set enrichment_window_minutes 60
docker compose exec api smartrss settings set enrichment_timezone America/Denver
# Milestone 1f mini-research guardrails and on-demand "Dig Deeper"
docker compose exec api smartrss settings set research_enabled true
docker compose exec api smartrss settings set research_auto_heuristic_enabled false
docker compose exec api smartrss settings set research_max_sources_per_item 2
docker compose exec api smartrss settings set research_max_pdf_mb 20
docker compose exec api smartrss settings set research_max_html_mb 5
docker compose exec api smartrss settings set research_max_pdf_pages 50
docker compose exec api smartrss settings set research_max_hops_cap 1
# research_timeout_seconds is the per-source download stall timeout (resets while bytes arrive;
# wall-clock ceilings remain bounded at 60–180 s for HTML, up to 180 s for PDF, and 300 s/item).
docker compose exec api smartrss settings set research_timeout_seconds 30
# Milestone 1g feedback calibration controls (calibration_enabled defaults to true, 0..12 examples)
docker compose exec api smartrss settings set calibration_enabled true
docker compose exec api smartrss settings set calibration_max_examples 6
# On-demand "Dig Deeper" defaults to --include-pdfs for that item without mutating feed fetch_pdfs
docker compose exec api smartrss research run <item_id> --force-refetch
# Worker-container-only immediate execution (`--execute` launches parser subprocesses; never pass on `api`)
docker compose run --rm -T worker smartrss research run <item_id> --execute
docker compose run --rm -T worker smartrss worker run-once --stage research --json
# Milestone 1g explicit feedback summary & zero-mutation offline relevance evaluation
docker compose exec api smartrss feedback summary
docker compose exec api smartrss eval export --out /tmp/eval-dataset.json
docker compose exec api smartrss eval run --dataset /tmp/eval-dataset.json --calibration-mode off --out /tmp/baseline.json
docker compose exec api smartrss eval run --dataset /tmp/eval-dataset.json --calibration-mode leave_one_out --out /tmp/calibrated.json
docker compose exec api smartrss eval compare /tmp/baseline.json /tmp/calibrated.json
```

## Local LLM Enrichment & Runtime Model Settings (`1d` / `1k`)

LLM enrichment is **opt-in** (`LLM_BASE_URL` defaults to empty so ingestion and reading work immediately without an LLM running). SmartRSS communicates with a host-native **Ollama** or **llama.cpp** server via the internal `LLMAdapter` over the Docker bridge (`host.docker.internal`) with global LLM concurrency = `1`.

1. **Bind host Ollama / llama.cpp safely (Docker bridge only — never unrestricted `0.0.0.0`)**:
   - Inspect your Docker bridge gateway IP (typically `172.17.0.1` or your Compose network gateway) and restrict the port with `ufw` to Docker bridge subnets only (e.g., `sudo ufw allow in on docker0 to any port 11434 proto tcp` and `sudo ufw deny 11434/tcp`), or bind `OLLAMA_HOST=<docker-bridge-ip>:11434`.
   - Set in `.env` and restart `api` + `worker`:
     ```env
     LLM_RUNTIME=ollama
     LLM_BASE_URL=http://host.docker.internal:11434
     LLM_CHAT_MODEL=qwen3.5:35b-a3b-q8_0-ctx256k
     LLM_NUM_CTX=8192
     LLM_DISABLE_THINKING=true
     LLM_KEEP_ALIVE=5m
     ```
   - *(If your host does not have the custom `qwen3.5:35b-a3b-q8_0-ctx256k` Modelfile tag, pull the registry default `ollama pull qwen3.5:35b-a3b` and set `LLM_CHAT_MODEL=qwen3.5:35b-a3b`, or create the custom tag with `FROM qwen3.5:35b-a3b-q8_0` + `PARAMETER num_ctx 262144`.)*
   - For `llama.cpp` (`llama-server`), set `LLM_RUNTIME=llamacpp` and `LLM_BASE_URL=http://host.docker.internal:8081`. **Start `llama-server` with an explicit `-c` of at least `LLM_NUM_CTX` (e.g., `-c 8192`), `-np 1`, and `-a <LLM_CHAT_MODEL>`** — SmartRSS enrichment runs at concurrency `1`, so extra slots only waste KV memory or shrink per-slot context. In single-model mode, if `-a` is omitted (`llama-server` lists its GGUF path in `/v1/models`), SmartRSS still treats the server as `ok` and emits an actionable warning rather than wedging the circuit breaker (it also warns whenever server per-slot `n_ctx < LLM_NUM_CTX`).

2. **Verify connectivity, run enrichment & backfill pre-upgrade unread items**:
   ```bash
   # Verify LLM reachability and model availability (exit 0 when ok, exit 1 otherwise)
   docker compose exec api smartrss llm health

   # Enqueue all existing unenriched unread items after upgrading from 1c / 1d-ops (idempotent, priority 90)
   docker compose exec api smartrss llm backfill --state unread

   # Run enrichment stage once (useful for cron/systemd mode or ad-hoc drain)
   docker compose run --rm worker smartrss worker run-once --stage enrich --json
   ```

3. **Pause, quiet hours & cron-mode scheduling**:
   - Setting `llm_paused=true` (via Settings UI or `smartrss settings set llm_paused true`) stops **both** daemon and `run-once` enrichment and triggers a best-effort post-commit Ollama `keep_alive: 0` unload of the active chat model.
   - **Quiet hours and `cron_window` apply only to `worker run` (daemon mode)**; `worker run-once` intentionally bypasses both so explicit/scheduled batch runs drain immediately. In `WORKER_MODE=cron`, configure quiet hours directly in your systemd timer `OnCalendar=` or crontab schedule.

4. **Runtime Model Catalog, GPU Fit & Hot-Switch CLI (`1k`)**:
   - Level-1 ceilings live in `.env` (`LLM_GPU_BUDGET_GIB`, `LLM_MAX_NUM_CTX`, `LLM_KV_CACHE_TYPE`, `LLM_TRANSCRIBER_VRAM_GIB`); Level-2 active model and `num_ctx` live in `app_settings` and can be switched without restarting containers via Settings → **Model** or the CLI (`make setup SETUP_ARGS="--gpu-budget-gib 32"` auto-selects a `96`/`32`/`16` GiB tier preset on fresh `.env` creation):
   ```bash
   # Discover installed chat models with GPU-fit estimates and tier preset suggestion
   docker compose exec api smartrss llm models --suggest

   # Inspect effective model, num_ctx, provenance, scaled prompt budgets, and revert target
   docker compose exec api smartrss llm config get

   # Switch active chat model / num_ctx live (validated against installed models, ceilings & fit)
   docker compose exec api smartrss llm config set --model gemma4:26b --num-ctx 32768

   # One-command live-validated rollback to previous audited model/context
   docker compose exec api smartrss llm config revert
   ```

5. **Opt-in live LLM & embedding benchmarks (`1d-T16`, `1e-T16`, `1k-T18`)**:
   ```bash
   LLM_BASE_URL=http://127.0.0.1:11434 uv run --directory backend pytest -m live_llm -s
   ```
   *(Provisional 2026-11-28 results on AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S: **`1d-T16`** `qwen3.5:35b-a3b-q8_0` — Ollama `0.40.18` `10/10` valid, `0` parse retries, `48.0 tok/s`, `17.5 min/day` warm; llama.cpp `mev_ryzen495` ROCm `-c 8192 -np 1` `10/10` valid, `49.2 tok/s`, `17.2 min/day` warm. **`1e-T16`** `nomic-embed-text:latest` on Ollama `0.40.18` — single-item p50 `9.7 ms`, 60-pair calibration `same_story` min `0.8905` vs negative max `0.8241` (`100%` separation at `(0.81, 0.88)`), borderline `confirm_same_story` `2/2` accurate (`1.4 s` warm). Re-run on the Ryzen AI Max+ 395 target server before treating capacity or threshold calibration figures as final.)*

## Story Clustering & Local Embeddings (`1e`)

SmartRSS deduplicates cross-feed URL reposts and groups overlapping story coverage before LLM enrichment (`cluster_item` → `enrich_item`):

1. **Embedding runtime configuration (`.env`)**:
   - **Ollama (recommended single-server setup)**: Pull `ollama pull nomic-embed-text` on the host. Leave `LLM_EMBED_RUNTIME` and `LLM_EMBED_BASE_URL` blank to reuse `LLM_RUNTIME` / `LLM_BASE_URL`; `LLM_EMBED_MODEL` defaults to `nomic-embed-text:latest` (set `LLM_EMBED_MODEL=` empty to run exact-URL dedup only).
   - **`llama.cpp` (`llama-server`)**: Because a single `llama-server` process cannot serve chat and `--embedding` simultaneously, start a lightweight second server (`llama-server --embedding --pooling mean -b 2048 -ub 2048 -m <embed.gguf> --port 8082 -a nomic-embed-text:latest`) and set:
     ```env
     LLM_EMBED_RUNTIME=llamacpp
     LLM_EMBED_BASE_URL=http://host.docker.internal:8082
     LLM_EMBED_MODEL=nomic-embed-text:latest
     ```
2. **Clustering CLI commands**:
   ```bash
   # Check both chat and embedding runtime health (prints pull hint on model_missing)
   docker compose exec api smartrss llm health

   # Backfill unclustered working-set items (idempotent; preserves existing enrichments)
   docker compose exec api smartrss cluster backfill --scope working-set

   # Run clustering stage once (useful in cron mode or to drain semantic-pending items)
   docker compose run --rm worker smartrss worker run-once --stage cluster --json

   # Switch embedding models safely (batch-halving under LOCK_LLM_SLOT, preserves exclusions)
   docker compose exec api smartrss cluster re-embed --model qwen3-embedding:8b-q8_0 --since-days 30 --recluster
   ```
   See [`.agents/skills/re-embed-and-recluster/SKILL.md`](.agents/skills/re-embed-and-recluster/SKILL.md) for the full model-switching runbook.

## Digests, Newsletters & Podcast Show Notes (`1h`)

Feeds whose items are round-ups (newsletters such as TLDR, or podcast show notes) can be split into separately triaged entries. Each feed has a content kind, `article` (default), `digest` or `podcast`; the server suggests a kind in Edit Feed, and you can set it there or from the CLI:
```bash
# Find the RSS/Atom feeds behind a site URL (SSRF-checked like every other fetch)
docker compose exec api smartrss feeds discover https://example.com/newsletter

# Subscribe as a digest, or change an existing feed and reprocess its 10 newest items
docker compose exec api smartrss feeds add https://example.com/feed.xml --content-kind digest
docker compose exec api smartrss feeds set-kind <feed_id> digest --reprocess-recent 10

# Re-run entry extraction and enrichment for a digest/podcast feed's recent items
docker compose exec api smartrss digest reprocess --feed <feed_id> --limit 10
```
Entries get their own tier, summary and "Dig Deeper"; "Also in your feeds" links an entry to matching items you already have. `feed_id` values come from `smartrss feeds list`.

## Podcast Transcripts on Request (`1i`)

"Transcribe episode" on an audio item first looks for a publisher transcript in the show notes. Without one, the worker downloads the audio and sends it to a host-native **`whisper.cpp`** `whisper-server`. Transcription is **opt-in**: with `TRANSCRIBER_BASE_URL` empty (the default), only publisher transcripts are used.

1. **Run `whisper-server` on the host, bound to the Docker bridge only** (it has no built-in HTTP auth — never `0.0.0.0`):
   ```bash
   make install-whisper    # or: make setup SETUP_ARGS="--install-whisper-service"
   ```
   This installs the user unit [`deploy/systemd/smartrss-whisper.service`](deploy/systemd/smartrss-whisper.service) and, on first run, `~/.config/smartrss-whisper/whisper.env`. Edit that file so `WHISPER_SERVER_BIN`, `WHISPER_MODEL` and `WHISPER_VAD_MODEL` point at your `whisper.cpp` build and model files, then `systemctl --user restart smartrss-whisper.service`. User units stop at logout unless you run `sudo loginctl enable-linger "$USER"`.
2. **Point SmartRSS at it** in `.env`, then `make up`:
   ```env
   TRANSCRIBER_BASE_URL=http://host.docker.internal:8178
   ```
   Allow the port from the Docker bridge only, as for Ollama (`sudo ufw allow in on docker0 to any port 8178 proto tcp`).
3. **Check and use it**:
   ```bash
   docker compose exec api smartrss audio health            # transcriber, cache usage, effective settings
   docker compose exec api smartrss audio transcribe <item_id>
   docker compose exec api smartrss audio config get        # Level-2 settings with provenance and ceilings
   docker compose exec api smartrss feeds set-audio <feed_id> --mode off   # per-feed: off | on_demand (default)
   docker compose exec -T worker smartrss audio evict --dry-run
   ```
   The audio cache (`audio_cache` volume) is rebuildable and is not part of `make backup`; its hard limits are the `AUDIO_CEILING_*` values in `.env`.

## Model Evaluation (`1l`)

Compare a candidate chat model with the current one before switching (`smartrss llm config set`, above). Raw artefacts contain article text and go under `eval-artifacts/`, which is git-ignored; only the sanitized decision record in [`docs/evaluations/`](docs/evaluations/) is committed.
```bash
mkdir -p eval-artifacts
sr_eval() { docker compose run --rm -v "$PWD/eval-artifacts:/eval-artifacts" api smartrss eval "$@"; }

# 1. Freeze a dataset (prompts, profile and calibration examples are frozen with it)
sr_eval bakeoff-export -o /eval-artifacts/dataset.json

# 2. Objective bake-off. --exclusive holds the LLM slot, so normal enrichment pauses until it ends;
#    it is required for a model that is not the active one.
sr_eval bakeoff -d /eval-artifacts/dataset.json -m qwen3.5:35b-a3b-q8_0,qwen4:35b-a3b \
  --exclusive -o /eval-artifacts/bakeoff.json

# 3. Optional faithfulness scoring (CPU-only HHEM-2.1-open; see below)
sr_eval hhem -r /eval-artifacts/bakeoff.json -d /eval-artifacts/dataset.json

# 4. Apply the decision rule and write the decision record. This step runs from the git checkout
#    (add --apply-catalog to record the result in catalog.yaml).
uv run --directory backend smartrss eval decide --tier 96 \
  --baseline qwen3.5:35b-a3b-q8_0 --candidate qwen4:35b-a3b \
  --bakeoff ../eval-artifacts/bakeoff.json -o ../docs/evaluations/<date>-<name>.md
```
- **`eval-hhem` profile (opt-in, [ADR 0008](docs/decisions/0008-opt-in-eval-classifier-profile.md)):** `make up` never starts it. Populate the weight cache once with `HHEM_ALLOW_DOWNLOAD=1 docker compose --profile eval up -d eval-hhem`, set `HHEM_BASE_URL=http://eval-hhem:8180` in `.env`, and restart `api` / `worker`. Later starts need no network access.
- **Blind A/B and judge:** **Start Trial** in the **Compare** view shadow-enriches new items with the candidate and shows the two results unlabelled for you to vote on; export the result with `smartrss eval ab-report`. On a 96 GiB host, `smartrss eval judge` adds a larger-model pairwise judge, accepted only when it agrees with HHEM and your votes. Pass either report to `eval decide` with `--ab-report` / `--judge`.

The full runbook is [`1l` §8.3](docs/design/1l-model-evaluation.md).

## Backups & Restore Runbook

### Automated Nightly Backups
- Run manually: `make backup` (default `BACKUP_DIR=./backups` lives inside the repo checkout and is untracked — set `BACKUP_DIR` outside the checkout and/or configure `BACKUP_RSYNC_TARGET` so deleting/replacing the checkout never loses backups)
- Install the example `systemd` units in `deploy/systemd/` (`smartrss-backup.service` + `smartrss-backup.timer`) or add a host cron entry:
  ```cron
  15 3 * * * cd /opt/smartrss && /usr/bin/make backup >> /var/log/smartrss-backup.log 2>&1
  ```
- Backups are created with `umask 077` (`0600`), verified with `pg_restore --list`, paired with a verified mode-`0600` OPML 2.0 **portability snapshot** (`smartrss-feeds-<timestamp>.opml`, containing subscriptions and categories; `pg_dump` remains authoritative for feed `paused`/`muted` statuses and per-feed settings), rotated locally after 14 days (dumps and OPMLs pruned independently), and optionally copied off-host via `BACKUP_RSYNC_TARGET` (never using `--delete`, with independent remote retention via `BACKUP_REMOTE_RETENTION_DAYS`). If OPML export fails, off-host `rsync` of the verified database dump still completes before `backup.sh` exits `1` so cron/systemd alerts.

### Automated Restore Drill
Verify your latest backup restores cleanly and rotates `sync_state.instance_epoch` without touching production:
```bash
make restore-drill
```

### Production Restore Runbook
1. **Stop writers & API**:
   ```bash
   docker compose stop api worker
   ```
2. **Restore dump into a fresh database** (variables expand inside the `db` container so host-shell `.env` export is not required):
   ```bash
   docker compose exec -T db sh -c 'dropdb -U "$POSTGRES_USER" --if-exists "$POSTGRES_DB"'
   docker compose exec -T db sh -c 'createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'
   docker compose exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner' < backups/smartrss-<timestamp>.dump
   ```
3. **Rotate `instance_epoch` BEFORE serving traffic** (forces paired clients to re-bootstrap while keeping pending offline outbox mutations; `--database-url-env` reads `DATABASE_URL` inside the container):
   ```bash
   docker compose run --rm api smartrss db rotate-epoch --database-url-env DATABASE_URL
   ```
4. **Review & re-apply post-backup device revocations**:
   ```bash
   docker compose run --rm api smartrss devices list
   docker compose run --rm api smartrss devices revoke <device_id>
   ```
5. **Apply any newer migrations**:
   ```bash
   docker compose run --rm api smartrss db migrate
   ```
6. **Restart & verify**:
   ```bash
   docker compose start api worker   # omit worker in cron mode
   curl -fsS http://localhost:8080/api/v1/health
   ```
7. **Post-upgrade backfills** (only needed when restoring a pre-`1d`/`1e` dump; run clustering first because `cluster backfill` does not chain enrichment):
   ```bash
   docker compose exec api smartrss cluster backfill --scope working-set
   docker compose exec api smartrss llm backfill --state unread
   ```

## Ubuntu Laptop Client (Localhost Offline Shell — `1c`)

For full detached offline reading, Service Worker reload survival, and `navigator.storage.persist()` on Ubuntu laptops, run the lightweight Python 3.12 stdlib static server on `http://localhost:4180` (default `CORS_ALLOW_ORIGINS` already allows `http://localhost:8080,http://localhost:4180`):

1. **Install or update** (builds `frontend/dist` and installs the runner, user `systemd` service, and `.desktop` launcher):
   ```bash
   make install-client API_ORIGIN=http://<server-lan-ip>:8080
   ```
   *(On hosts without Node.js 22+, pass `INSTALL_CLIENT_ARGS="--from-docker"` to extract the bundle from the built `web` image — snap-Docker safe via `docker cp … - | tar` — or `INSTALL_CLIENT_ARGS="--from-dist <dir>"` for a pre-built bundle.)*
   - Installs into `~/.local/share/smartrss/` (using an atomic `mv` directory swap preserving `dist.prev` for rollback), `~/.config/smartrss-client/config.env`, `~/.config/systemd/user/smartrss-client.service`, and `~/.local/share/applications/smartrss.desktop`.
   - Ensure the server's `.env` includes `<server-lan-ip>:8080` in `ALLOWED_HOSTS` and `http://localhost:4180` in `CORS_ALLOW_ORIGINS`.
   - **After an update**, an already-open app keeps running the previous version until you click **Reload** on the **"A new version of SmartRSS is ready."** banner (Service Worker updates are user-gated, `U-14`); a plain browser reload does not switch versions. If no banner appears, close every SmartRSS tab and window and reopen `http://localhost:4180`. Pairing and offline data are kept.
2. **Open the app** at `http://localhost:4180` (or launch **SmartRSS** from your desktop app menu) and paste a one-time pairing code generated via `smartrss pair create` or from another paired device's **Settings & Devices** tab.
3. **Rollback** to the previous client build if needed:
   ```bash
   ./scripts/install-client.sh --rollback
   ```
4. **LAN Fallback (`web` container)**: Opening `http://<server-lan-ip>:8080` directly in a browser on the home LAN also provides full connected reading and mutations (using `crypto.getRandomValues` UUIDs and fenced IndexedDB lease locking), without requiring the localhost runner.

## Local Development & Verification

Requires Python 3.12+ (for the backend test suite, `uv` automatically provisions Python 3.12 per `backend/.python-version`), `uv`, Node.js 22+ / npm (or `FRONTEND_RUNTIME=docker`), and Docker with daemon access (for `db-test` and Nginx `web` E2E):
```bash
make check               # prereqs + backend ruff/mypy/pytest/90% critical gate + runner-test (>=90%) + frontend lint/typecheck/vitest/90%&80% gates
make test-unit           # fast backend unit & boundary tests (no DB needed)
make test-int            # real PostgreSQL 16 (pgvector) integration tests
make runner-test         # localhost static runner unit & security tests (>= 90% branch+line coverage)
make frontend-test-cov   # frontend Vitest unit tests + two-tier 90%/80% coverage gate
make test-e2e            # Playwright E2E suite (1c-T09–1c-T15) against real API, PostgreSQL, localhost runner & Nginx web
```

## License

SmartRSS is released under the [MIT License](LICENSE).

Third-party dependencies keep their own licences. In particular, the sandboxed PDF extraction backend introduced in milestone `1f`, [PyMuPDF](https://pymupdf.readthedocs.io/) (`pymupdf>=1.28.2,<1.29`), is dual-licensed under the **GNU AGPL-3.0** or a commercial licence from Artifex. Running SmartRSS for yourself places no obligations on you. However, anyone who *distributes* SmartRSS together with PyMuPDF (for example a published Docker image or bundled package) must meet the AGPL-3.0 terms for that distribution.
