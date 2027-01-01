# System Architecture

> **Status:** Approved *(2026-11-23, by project owner; Vacation Mode Step 1 topology, loopback binding, role guard, fetch control & sleep/offline resilience additions: **Draft — In Design Review** 2027-01-01)*

## 1. High-Level Overview
SmartRSS uses a **containerized home-LAN backend** paired with **local-first clients** that run from a stable secure origin (`localhost` on Ubuntu laptops in Phase 1; native/Capacitor shell on Android in Phase 2), cache curated items/metadata locally, and queue offline mutations when detached from the home network.

All client traffic enters through a **single LAN reverse-proxy entry point** (`web`, which serves the connected SPA fallback and reverse-proxies `/api/` to `api`). Outbound server fetches pass through a shared SSRF-hardened `SafeHttpClient`, and untrusted HTML/PDF parsing runs inside a resource-bounded subprocess. The local LLM runtime (`Ollama` or `llama.cpp`) runs natively on the Ubuntu host—restricted to the Docker bridge / firewall allow-list—to leverage Ryzen AI Max+ 395 unified-memory acceleration cleanly.

```mermaid
flowchart LR
    subgraph Internet["External Internet"]
        Feeds["RSS / Atom Feeds"]
        WebPages["Article URLs & PDFs / Papers"]
    end

    subgraph Host["Ubuntu Home Server (Ryzen 395+ / 128 GB)"]
        LLM["Host-Native LLM Runtime\n(Ollama / llama.cpp)\nBound to Docker bridge / FW-restricted"]
        Whisper["Host-Native Transcriber (1i)\n(whisper-server, pinned)\nBound to Docker bridge / FW-restricted"]

        subgraph Docker["Docker Compose Stack"]
            Proxy["Reverse Proxy / Web\n(Single LAN Entry Point)"]
            API["API Server\n(Python / FastAPI\nBearer Auth, Host/CORS)"]
            Worker["Background Worker\n(SafeHttpClient + Isolated Extractor\n+ LLMAdapter + TranscriberAdapter + Job Queue)"]
            DB[("PostgreSQL 16 + pgvector\n(Data, FTS, Vectors, Transcripts, Sync Log, Jobs)")]
            AudioVol[("Rebuildable Audio Cache Volume (1i)\n(Excluded from backups; never served to clients)")]
        end
    end

    subgraph LAN["Home Wi-Fi / LAN Clients"]
        UbuntuClient["Phase 1: Ubuntu Laptop\n(localhost SPA / Tauri + Dexie.js\n+ Service Worker + Outbox)"]
        AndroidClient["Phase 2: Android Client\n(Local Cache + WorkManager Wi-Fi Sync)"]
    end

    Feeds -->|"SafeHttpClient"| Worker
    WebPages -->|"SafeHttpClient"| Worker
    Worker <-->|"LLMAdapter\n(Docker bridge)"| LLM
    Worker <-->|"TranscriberAdapter\n(Docker bridge, 1i)"| Whisper
    Worker <-->|"Streaming Cache (1i)"| AudioVol
    Worker <--> DB
    API <--> DB
    Proxy -->|"/api/v1/*"| API

    UbuntuClient <-->|"LAN HTTP + Bearer Token\n(CORS allow-list)"| Proxy
    AndroidClient <-->|"LAN HTTP + Bearer Token"| Proxy
    UbuntuClient -.->|"Open Article / PDF\n(Direct Internet)"| WebPages
    AndroidClient -.->|"Open Article / PDF\n(Direct Internet)"| WebPages
```

## 2. Tech Stack & Rationale

| Layer | Choice | Rationale |
| :--- | :--- | :--- |
| **API Server** | Python 3.12+ / FastAPI / Pydantic v2 / SQLAlchemy + Alembic | Strong typing, OpenAPI contract generation for Web and Android clients, reversible SQL migrations. |
| **Background Worker** | Python async worker + PostgreSQL `SKIP LOCKED` queue | Reuses domain models/DB layer; eliminates Redis/Celery overhead while supporting dedupe keys, leases, priorities, advisory-lock scheduling, and dead-letter inspection ([ADR 0003](decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md)). |
| **Safe Fetching & Extraction** | Shared `SafeHttpClient` (`httpx` + DNS/IP pinning), `feedparser`, `trafilatura`, `pymupdf` in bounded subprocess | Protects the home LAN from SSRF across all fetchers and isolates C-level PDF/HTML parsers from crashing or exhausting the worker ([ADR 0006](decisions/0006-lan-security-ssrf-and-content-isolation.md)). |
| **Database & Search** | PostgreSQL 16+ with `pgvector` and `tsvector` FTS | Single containerized datastore for relational state, commit-ordered `sync_changes` log, full-text search, versioned vector embeddings, and job queue ([ADR 0001](decisions/0001-tech-stack-and-container-topology.md), [ADR 0004](decisions/0004-sync-watermark-aggregates-and-restore-epoch.md)). |
| **Local LLM Adapter** | Internal `LLMAdapter` with runtime capability profiles (`Ollama` & `llama.cpp`) | Handles runtime differences in structured JSON-schema output (`format` vs `response_format`/GBNF), reasoning-model `<think>` output, and embedding batching/normalization rather than assuming uniform OpenAI compatibility. |
| **Phase 1 Client (Ubuntu Laptop)** | React + TypeScript (`strict: true`) + Vite + **Dexie.js** + **DOMPurify**, served from fixed `localhost` origin (local runner or Tauri shell) | Guarantees a secure context for Service Workers and `navigator.storage.persist()` when the laptop leaves the LAN, avoids LAN CA/cert friction, and prevents XSS ([ADR 0005](decisions/0005-phase1-client-origin-and-offline-shell.md)). |
| **Phase 2 Client (Android)** | Capacitor (native HTTP plugin) or native Kotlin consuming `/api/v1/sync/*` | Handles Android 9+ cleartext `networkSecurityConfig`, avoids WebView mixed-content blocks, and enables `WorkManager` background sync on home Wi-Fi ([ADR 0002](decisions/0002-native-sync-api-and-detached-client-model.md)). |
| **Packaging** | Docker Compose (`web`, `api`, `worker`, `db`) | Reproducible Ubuntu homelab deployment through a single LAN entry point. |

## 3. Components & Responsibilities

### 3.1 Reverse Proxy / Web (`web`) & Phase 1 Localhost Client Runner
- **`web` container**: Single exposed LAN entry point (configurable `${LAN_BIND_ADDR:-0.0.0.0}:${LAN_PORT:-8080}:80`; **Vacation Mode Step 1 *(In Design Review)*** enforces `LAN_BIND_ADDR=127.0.0.1` or `::1` on the vacation laptop so plain-HTTP SmartRSS is never exposed on untrusted Wi-Fi, `V-3`), built via multi-stage `frontend/Dockerfile` (`node:22-alpine` → `nginx:1.27-alpine`). Reverse-proxies `/api/` to `api` (preserving `Host` and forwarding client headers) and serves the compiled Vite React SPA bundle with shared `deploy/nginx/security-headers.conf` (`Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`) as a full connected LAN fallback (including reads and mutations via `crypto.getRandomValues` UUIDv4 and fenced IndexedDB lease locking).
- **Phase 1 Ubuntu localhost runner (`client-runner/smartrss_client_runner.py`)**: Zero-dependency Python 3.12 stdlib static server bound to `127.0.0.1:4180` (installed via `scripts/install-client.sh` + user `systemd` service + `.desktop` launcher) that serves the compiled SPA on a fixed `http://localhost:4180` secure origin for Service Worker offline reload survival, pins CSP `connect-src` to `SMARTRSS_API_ORIGIN`, and requires `http://localhost:4180` in the server's `CORS_ALLOW_ORIGINS` (enabled by default alongside `http://localhost:8080`).

### 3.2 API Server (`api`)
- Exposes versioned REST/JSON endpoints (`/api/v1/...`).
- **Security Middleware**: Enforces `Host` allow-list, strict CORS allow-list, JSON-only mutation `Content-Type`, schema-version guard (`503` when behind), **server-role guard** *(Vacation Mode Step 1 — In Design Review: rejects all `POST`/`PUT`/`PATCH`/`DELETE` with `503 server_frozen` when `sync_state.server_role = 'frozen'` while allowing read-only `GET`s and suppressing `devices.last_seen_at` writes, `V-1`, `Q8`)*, and per-device `Authorization: Bearer <token>` validation on all routes except `/api/v1/health` and `/api/v1/auth/pair`.
- **Device Pairing**: CLI-bootstrapped (and paired-device UI/QR) one-time pairing codes exchanged for individually revocable per-device bearer tokens.
- **Sync Endpoints** ([ADR 0004](decisions/0004-sync-watermark-aggregates-and-restore-epoch.md)):
  - `GET /api/v1/sync/bootstrap`: Returns active working set + `watermark` + `instance_epoch`.
  - `GET /api/v1/sync/pull?since_seq=<N>&limit=<K>`: Returns strictly commit-ordered aggregate upserts & tombstones from `sync_changes`, plus `watermark` and `instance_epoch`.
  - `POST /api/v1/sync/push`: Applies idempotent client mutations (`client_mutation_id`), returning per-mutation `{status: applied|superseded|rejected, reason?, server_state?}`.
- **Interactive / Management Endpoints**: Feed CRUD (online-only add/OPML, per-feed `research_policy` and `research-recent` backfill), Feed Health, server-side full-archive FTS search, versioned prompt/Interest Profile & standing feed-instruction editor, explicit feedback & feed-instruction notes (`GET /api/v1/feedback`, `GET /api/v1/feedback/summary`, `POST /api/v1/items/{id}/feedback`, `GET/POST/DELETE /api/v1/feeds/{id}/instructions`, atomic `POST /api/v1/feeds/{id}/instructions/promote`), manual re-process / on-demand mini-research ("Dig Deeper") / batch pipeline trigger, audited installed-only LLM model & context settings (`/api/v1/llm/{models,config,config/revert,re-enrich-estimate,re-enrich-unread}`, Milestone `1k` — Implemented & Approved 2026-12-06), blind A/B evaluation trials & Compare voting (`/api/v1/eval/trials*`, Milestone `1l` — Implemented & Approved 2026-12-07), and System Health + Pipeline Performance Metrics / dead-letter queue management.

### 3.3 Background Worker (`worker`)
Supports **two complementary execution modes** sharing the same PostgreSQL job queue, advisory locks (`pg_try_advisory_lock`), `dedupe_key` uniqueness, and `SKIP LOCKED` lease heartbeats:
- **Daemon mode (default)**: Runs continuously inside Docker Compose, dispatching due feeds and processing stages automatically (with configurable **enrichment schedule / cron windows** and optional quiet hours so metadata is pre-built ahead of reading time).
- **Cron-friendly one-shot batch mode (`smartrss worker run-once [--stage all|poll|enrich] [--feed <id>]`)**: Designed for users who prefer driving periodic metadata generation from a host `cron` script or `systemd` timer (or on-demand CLI/API trigger). It dispatches due work, drains queued jobs for the requested stage(s), records a `pipeline_runs` summary + `stage_metrics` timings, prints a concise timing/throughput summary to stdout, and exits cleanly—safe even if overlapping invocations fire (protected by advisory locks and dedupe keys).

The worker executes six idempotent stages, recording per-stage `queue_wait_ms` and `duration_ms` metrics in `stage_metrics` on every job completion:
1. **Feed Poller (`poll_feed`)**: Uses `SafeHttpClient`, conditional HTTP (`ETag`, `Last-Modified`), `304`/`301`/`410`/`429` (`Retry-After`), jitter, and exponential backoff; enforces backfill cap (`N = 10` default) on newly subscribed feeds; separates `status` (user intent) from `health_state`.
2. **Isolated Content Extractor (`extract_content`)**: Fetches full linked HTML via `SafeHttpClient` (with per-domain rate limiting) and extracts text (`trafilatura`) inside a resource-bounded subprocess (CPU, RAM, wall-clock caps); falls back cleanly to RSS summary on block/error.
3. **Pre-Enrichment Dedup & Story Clusterer (`cluster_item`)**: Runs **before** LLM enrichment to avoid redundant LLM calls on exact duplicates. Matches exact `canonical_url` first, then computes a normalized embedding (`title + lead_excerpt`) using the active embedding model and queries active in-window clusters via `pgvector`. Assigns cluster membership (and records a `sync_changes` event).
4. **Mini-Research Fetcher (`mini_research`)**: Triggered by per-feed `research_policy`, primary-source link heuristics (PDF/arXiv/report links, excluding nav/profile/search/signup/shortener noise per `1g` `TR-01`), or explicit user request ("Dig Deeper", defaulting to `include_pdfs = True` for that item per `TR-04` Option B; also supports per-entry `entry_id` mode on `digest`/`podcast` items in `1h`, chaining priority-10 `enrich_digest_entry`). Fetches primary sources via `SafeHttpClient` within strict guardrails (default 1 hop, 20 MB PDF / 5 MB HTML, max 50 pages, idle/stall streaming timeout `research_timeout_seconds` paired with wall-clock ceilings up to 180 s per source and 300 s per item per `TR-06`) and extracts text (`pymupdf` / `trafilatura`) inside the isolated extraction subprocess.
5. **Cluster-Aware LLM Enricher (`enrich_item`) & Digest/Podcast Workers (`enrich_digest_entry`, `refresh_digest_coverage`)**: Acquires the global LLM concurrency slot (`concurrency = 1`), builds a token-budgeted, prompt-injection-delimited prompt (system rubric `1g-v1` + **per-feed `curation_instructions` & active written feed feedback notes** within a shared write-time 450-token budget + global Interest Profile + nonce-fenced bounded diverse feedback calibration examples prioritizing the same feed + item metadata + article text + mini-research excerpts), calls `LLMAdapter`, validates structured JSON output via Pydantic (5 calibrated relevance tiers, rationale, TL;DR, takeaways, tags, depth, research context), persists calibration provenance (`feed_instructions_hash`, `calibration_examples_hash`, `calibration_example_item_ids`) and phase timings (`prompt_eval_ms`, `generation_ms`, tokens), updates `search_vector`, and emits an aggregate `item` upsert in `sync_changes`. Exact-URL inheritance requires matching `feed_instructions_hash` (`1g` `Q-2`). For `digest`/`podcast` feeds (`1h`), `extract_content` retains byte-capped sanitized structural HTML (`items.extracted_html <= 256 KiB` via `extract/html_ops.py` inside the isolated `512 MiB` subprocess) + pre-sanitization `page_paywall_detected`; `enrich_item` additionally runs batched ID-only per-entry LLM scoring (recording batch telemetry on `enrich_digest_entries`), two-signal display-only "Also in your feeds" matching, and schedules `+12 h`/`+48 h` embedding-only `refresh_digest_coverage` jobs; per-entry "Dig Deeper" chains `enrich_digest_entry` to patch only the targeted entry (rewriting podcast `gist` grounded in the fetched article).
6. **Audio Fetching & Local Transcription (`fetch_audio`, `transcribe_audio`, `ground_digest_transcript` — Milestone `1i`, [ADR 0007](decisions/0007-host-native-transcriber-and-audio-cache-boundary.md))**: On-demand podcast audio pipeline. Publisher show-note transcripts (`FR-AUD-03`) are parsed deterministically without downloading audio or using the GPU. When local transcription is requested (or triggered by per-entry Dig Deeper on a timestamped podcast entry), `fetch_audio` strips known analytics prefixes, streams the enclosure directly to the rebuildable `audio_cache` volume via `SafeHttpClient.fetch_to_file()` with container magic-byte verification (MP3/MP4-M4A/Ogg) and mid-stream free-space floor enforcement, then `transcribe_audio` (serialized inside `LOCK_LLM_SLOT` with an independent outage circuit breaker) checks pre-decode WAV free space, decodes the file to 16 kHz mono PCM WAV inside the isolated resource-bounded subprocess (`ffmpeg`/`ffprobe` with OS-enforced fail-closed seccomp-BPF network isolation blocking `socket()` except `AF_UNIX`, duration-scaled `RLIMIT_CPU`/wall limits, `-protocol_whitelist file`, and explicit codec allow-list, sharing `MAX_CONCURRENT_HEAVY_SUBPROCESSES = 1` to remain within `mem_limit: 2g`), streams it as a single request to host-native `whisper-server` via `TranscriberAdapter`, persists a versioned durable `item_transcripts` row in PostgreSQL, updates `items.search_vector`, and chains `ground_digest_transcript` (inside `LLM_JOB_TYPES` with `HD-02` commit-time fencing) to rewrite timestamped digest entry gists (`text_source = gist_source = "transcript"`).
7. **Maintenance Schedulers & Offline Evaluation**: `expire_items` (marks unread unstarred items past effective TTL based on `fetched_at` as `expired`, and in `1i` immediately evicts expired unstarred cached audio files), `evict_audio_cache` (retention days, 20 GB LRU cap, starred immunity, orphan/missing reconciliation), stale-lease job reaper, and retention cleanup (`jobs` > 30 days, `sync_mutations` & `sync_changes` > 90 days, `stage_metrics` & `pipeline_runs` > 180 days; `feedback_events` and `item_transcripts` are retained permanently). Separately, the zero-mutation `EvalRunner` (`smartrss eval export|run|compare|digest-export|digest-rate|digest-run`) shares the exact production prompt-assembly and calibration-selection code paths while cooperating with the worker via per-case (or `--exclusive`) `LOCK_LLM_SLOT` acquisition.

### 3.4 Local-First Client (`localhost` Ubuntu Phase 1 & Phase 2 Android)
- Runs from a stable `localhost` secure origin (Phase 1) with `navigator.storage.persist()` requested on startup and a Service Worker caching the app shell for offline launch.
- Stores feeds, categories, active profile/settings, unread + starred items, and last 14 days of read items in IndexedDB (`Dexie.js`); evicts older read/expired unstarred items locally.
- Supports **detached local search** over cached working-set fields, **sortable tables/lists**, **DOMPurify** sanitization + strict CSP, and a persistent **offline mutation outbox** with rejection rollback & notification UX.
- Opens external article and PDF URLs directly in the user's browser over the client's internet connection.

## 4. Key Data Flows

### 4.1 Ingestion → Pre-Enrichment Clustering → Mini-Research → Enrichment
1. **Scheduler** dispatches `poll_feed` when `next_fetch_at <= now()`.
2. **`poll_feed`** ingests new entries (applying backfill cap on initial poll), commits `items` + `sync_changes` (so items appear immediately in clients as `pending` enrichment), and enqueues `extract_content` when `feed.fetch_full_text = true` — or directly enqueues `cluster_item` when `feed.fetch_full_text = false` (`1e` `J-02`, ensuring all feeds pass through deduplication and clustering).
3. **`extract_content`** extracts clean article text in an isolated subprocess, updates `search_vector` (preserving existing `completed`/`inherited` enrichment terms), and enqueues `cluster_item`.
4. **`cluster_item`** matches exact cross-feed `canonical_url` duplicates or computes the per-model templated embedding (`title + lead_excerpt`) and assigns/creates a cluster (degrading cleanly to URL-only + `semantic_pending_reason = 'embed_outage'` during embedding outages per `Q-2`), never writing `item_enrichments`, and chains `mini_research` (Phase `1f`) or `enrich_item` for eligible unread items.
5. **`mini_research`** fetches & extracts primary source(s) in the isolated subprocess, persists `research_sources`, and enqueues `enrich_item`.
6. **`enrich_item`** runs under the concurrency-1 LLM slot (`LOCK_LLM_SLOT`):
   - **Lazy pre-LLM exact-URL inheritance (`1e` `J-01`, `1f` `F-05`)**: Before invoking the chat LLM, checks whether an exact-URL cross-feed primary `A` in the same cluster has `status = 'completed'` (without distinct linkblog commentary) and satisfies the duplicate's own feed research policy; if so, copies `A`'s enrichment as `status = 'inherited'` (`inherited_from_item_id = A.id`, 0 LLM calls). If an earlier primary `A` has an active `mini_research` or `enrich_item` job in flight that satisfies the duplicate's policy, defers cleanly (`inherit_deferrals` cap) until `A` completes or leaves the cluster, falling back to normal LLM enrichment on any primary split/skip/failure.
   - Otherwise, runs `LLMAdapter`, validates structured JSON, persists `item_enrichments` + LLM `item_tags`, refreshes any already-`inherited` cluster peers, updates `search_vector` and cluster representative/tier, and records `item` (+ multi-item `cluster`) upserts in `sync_changes`.

### 4.2 Detached Reading, Reconnect Sync & Restore Recovery
1. On home Wi-Fi, client checks `/api/v1/health`, flushes any pending outbox via `POST /api/v1/sync/push` (processing per-mutation `applied`/`superseded`/`rejected` responses), and pulls `GET /api/v1/sync/pull?since_seq=<cursor>`.
2. If `instance_epoch` differs from the client's stored epoch, `cursor > watermark`, or the server returns `resync_required` (offline past `sync_changes` retention), the client keeps any unsynced outbox items intact, calls `GET /api/v1/sync/bootstrap` to rebuild its local cache, and then flushes the outbox.
3. Away from home Wi-Fi, probe fails cleanly → `Detached` badge shown → user reads, searches locally, opens external URLs in browser, marks read/starred/bulk-read, gives feedback, or mutes/unsubscribes feeds → all edits apply optimistically to Dexie and persist in the outbox.

### 4.3 Vacation Mode Step 1 — Single-Active-Server Handoff *(In Design Review 2027-01-01, [ADR 0009](decisions/0009-single-active-server-vacation-handoff.md))*
1. **Departure (planned trips only, `Q4`)**: Home stops both `worker` and `api` (refusing if cron `LOCK_RUN_ONCE` is active; restarting previously running services if freeze refuses), freezes (`sync_state.server_role = 'frozen'`, recording `handoff_id`, `frozen_at_seq`, and `saved_home_settings`), exports a mode-`0600` dump + SHA-256/version/schema/embed-model manifest (`V-6`, `V-7`; `export-leave` retries dump if needed after freeze), and restarts `api` read-only. The vacation laptop verifies the manifest, Docker Engine `>= 28.0.0` (`VH-13`), and loopback `LAN_BIND_ADDR=127.0.0.1` (`V-3`), stage-restores the dump (resuming Step 5 idempotently for the same `handoff_id` and refusing to overwrite a different trip or frozen vacation DB), clears DB model/ctx overrides to inherit its `.env` (`gemma4:26b`, `V-5`), defaults `app_settings.fetch_mode = 'manual'` (`Q7`), rotates `instance_epoch`, and activates (`server_role = 'active'`, `server_mode = 'vacation'`).
2. **Away operation**: The laptop client points `SMARTRSS_API_ORIGIN` to `http://localhost:8080` and displays a `"Vacation server"` badge. All outbound internet stages (`poll_feed`, `extract_content`, `mini_research`, `fetch_audio`) obey `fetch_mode` (`auto` | `manual` | `off`, with unified `fetch_authorized_at`/`fetch_authorized_until` + `manual_fetch_cutoff_at` authorization and unified `settle_active_fetch_wave()` across completion, skipped polls, outage, sleep, startup, `off`, and expiry) and `SafeHttpClient(max_redirects=0)`-backed `ConnectivityChecker` (`V-4`; pre-dispatch in `vacation` mode, failure-triggered only in `home` mode per `VM-Q2`), while local LLM/embedding/reading work runs unconditionally. `SleepResumeMonitor` (checked on ticks, before every reaper pass, and before job error handling) detects Linux suspend wall-clock jumps (`>= 30 s`), recycles `SafeHttpClient` HTTP pools (`L11`), invalidates cached connectivity, settles/invalidates manual fetch authorizations, caps pre-sleep `pipeline_runs` durations, and preserves attempts on sleep-interrupted jobs.
3. **Frozen home & other clients (`Q8`, `V-2`)**: Home remains reachable read-only on LAN (`GET` endpoints + `sync/pull`/`bootstrap` up to `frozen_at_seq`); all write endpoints return `503 server_frozen` (without exposing `handoff_id` unauthenticated). Other clients enter read-only `server_frozen` state and keep local mutations safely queued.
4. **Atomic return, cancel-return or emergency reclaim**: On return, the laptop stops `worker` and `api`, freezes (minting a fresh `return_freeze_id`), and exports its dump + manifest (`cancel-return` and `export-return` allow resuming the laptop or re-dumping if needed). Home verifies `handoff_id`, `return_freeze_id`, and `current_seq == frozen_at_seq`, restores into a **new** PostgreSQL database, verifies durable tables + `pgvector`, restores `saved_home_settings`, rotates `instance_epoch`, swaps the new database into place (keeping the pre-return DB for rollback + `resume-aborted-return`), and deletes transfer dumps (`V-7`; post-return `wipe-laptop` removes the laptop's frozen DB volume once confirmed). Other clients' queued mutations hit `409 epoch_mismatch` on required `expected_epoch` (or bootstrap-induced epoch change), rewrite scoped bulk reads (`<= 5,000` items) into chunked `scope='items'`, re-bootstrap, and flush via per-field LWW. If the laptop is lost/broken, `smartrss handoff reclaim --confirm-loss` unfreezes home keeping its existing `instance_epoch` (`VM-Q3`), offers laptop device token revocation, and refuses stale returns for that `handoff_id`. *(Step 2 home collector `Q6` and unplanned trips `Q4` are out of scope.)*

## 5. LLM Capacity, Context Budget & Runtime Contract

### 5.1 Capacity Budget (Ryzen AI Max+ 395 / 128 GB, MoE-Optimized)
- **Target Steady State**: ~200 items/day (~8.3 items/hour average; bursts up to ~40 items/hour).
- **Model Profile**: Configurable chat & embedding models with strong preference for **Mixture-of-Experts (MoE)** chat models (e.g., 20B–35B total / ~3B active parameters running at ~30–60+ tok/s generation and fast prompt eval on Ryzen 395+ GPU/unified memory) paired with a fast dedicated embedding model (`< 50 ms`/item).
- **Estimated Per-Item Cost**: ~2,500–6,000 prompt tokens + ~350–500 structured output tokens → **~10–25 seconds/item** on a fast MoE model → ~200 items/day takes **~35–85 minutes of total GPU time per day** (< 6% daily utilization).
- **Backfill Drain**: With the `N = 10` per-feed backfill cap across 25 feeds (~250 items max), an initial OPML import drains in **~45–90 minutes** instead of days.

### 5.2 Per-Stage Token Budgets, Prompt Precedence & Truncation Policy
- **Embedding input**: Canonical `title + first 1,500 chars of extracted_text (or raw_summary)` (~400 tokens).
- **Standard enrichment prompt budget** (default `8,192` floor; in Milestone `1k` — Implemented & Approved 2026-12-06, article, research-excerpt, calibration, and digest batch budgets scale monotonically with effective `num_ctx` via `compute_context_scaled_budgets()` while preserving exact `8,192` behavior):
  - System rubric + JSON schema + untrusted-content rules: ~600 tokens
  - **Per-feed curation instructions & active written feedback notes** (`feeds.curation_instructions` + active `feed_instruction` events): capped at ~450 tokens
  - Global Interest Profile: capped at ~800 tokens
  - Calibration feedback examples (up to 6 diverse examples, prioritizing same-feed examples): capped at ~700 tokens
  - Item metadata (feed title, author, URL, date): ~150 tokens
  - Article text: capped at ~4,200 tokens (head + tail truncation preserving intro and conclusion).
- **Mini-research excerpt budget (`1f`, `F-13`)**: Up to `2,400` tokens (`MAX_RESEARCH_TOKENS = 2400`, dynamically split at 45% of remaining content budget alongside article text within the 8K default `LLM_NUM_CTX`, degrading cleanly via `Y-10` overflow recovery by dropping research excerpts before article summary fallback) extracted from primary source(s) (for PDFs: title/abstract + introduction + key findings/conclusion prioritized, capped at `research_max_pdf_pages = 50` parsed pages — head 80% + tail 20% for 51–500 page PDFs per `Q-2` — before section truncation).
- **Prompt Instruction Precedence** (explicitly stated in the system prompt):
  1. System rubric, output JSON schema, and prompt-injection safety rules *(immutable; untrusted article/PDF text can never override)*.
  2. **Per-feed curation instructions & active feed written feedback** *(authoritative feed-scoped directives such as "look for topic X" or "skip sponsor recaps"; refine or override generic preferences for this feed)*.
  3. **Global Interest Profile** *(baseline user priorities across all feeds)*.
  4. **Historical thumbs-up/down examples** *(few-shot calibration of edge cases, favoring same-feed examples first)*.
  5. **Untrusted article & primary-source content** *(strictly fenced/XML-delimited data only)*.
  *(Note: `research_policy.guidance` complements `curation_instructions` by steering when/what primary sources to fetch and emphasize during `mini_research`.)*

### 5.3 Concurrency, Scheduling Modes & Shared-Host Controls
- **Global LLM concurrency = `1`** (prevents thrashing unified memory/GPU).
- **Job priorities**: `10` (user-triggered "Dig Deeper" / manual re-enrich) > `50` (steady-state new items / scheduled batch runs) > `90` (initial backfill / bulk re-enrich / re-embed).
- **Flexible scheduling & shared-host friendliness**:
  - **Continuous mode** (default): Enriches items as they arrive, with a UI pause toggle and optional **quiet hours** (pausing priority `>= 50` during active desktop/host sessions).
  - **Built-in cron window mode**: Polls feeds lightly on interval (or on schedule) and runs LLM enrichment only during configured cron schedule/windows (e.g., every 2 hours or 05:00 before morning triage).
  - **External cron mode**: Host `cron` / `systemd` timer invokes `smartrss worker run-once` on whatever schedule the user prefers (with optional `--stage poll|enrich|all`), draining work deterministically and printing a timing report for cron logs.

### 5.4 `LLMAdapter` Runtime Contract (`Ollama` & `llama.cpp`)
Because Ollama and `llama.cpp` diverge on structured-output parameters, reasoning tags, embeddings, and timing fields:
- Define an internal `LLMAdapter` abstraction with explicit runtime profiles (`ollama`, `llamacpp`) and capability flags (`structured_output_mode`, `disable_thinking_param`, `strip_think_tags`, `max_embed_batch`, `normalize_embeddings`). In Milestone `1k` *(Implemented & Approved 2026-12-06)*, `LLMAdapter` also provides live installed-model discovery (`GET /api/tags` + bounded cached `POST /api/show` on Ollama; `GET /v1/models` + `GET /props` on `llama.cpp`), per-call `num_ctx` and per-model `thinking_mode` dispatch seeded from the checked-in `catalog.yaml`, and strictly enforces the `NFR-SEC-06` boundary (zero pull/delete operations).
- Normalize runtime telemetry into a uniform `LLMCallMetrics` struct (`prompt_tokens`, `completion_tokens`, `prompt_eval_ms`, `generation_ms`, `total_latency_ms`, derived `tokens_per_sec`), parsing Ollama's `prompt_eval_duration`/`eval_duration` and `llama.cpp`'s `timings.prompt_ms`/`timings.predicted_ms` with wall-clock fallback.
- Both runtimes are covered by recorded contract-test fixtures (valid JSON, malformed JSON recovery, `<think>` stripping, timing telemetry parsing, embedding L2 normalization, timeouts, HTTP 503).

## 6. Security, Networking & Failure Modes

### 6.1 Host-Native LLM Networking
- Never bind `Ollama` or `llama.cpp` to unrestricted `0.0.0.0` on the LAN.
- **Supported setup**: Bind the LLM server strictly to the Docker bridge gateway IP (e.g., `172.17.0.1` or custom compose bridge subnet) OR bind with an explicit host firewall rule (`ufw`/`nftables`) allowing only the SmartRSS Docker subnet to reach the LLM port.
- Worker performs a startup LLM health & model-availability check surfaced in System Health.

### 6.2 Failure Modes & Mitigations

| Failure Mode | Mitigation |
| :--- | :--- |
| **SSRF via feed / article / redirect URL** | Shared `SafeHttpClient` resolves DNS, rejects private/loopback/link-local/CGNAT/Docker IPs and non-HTTP(S) schemes, re-checks every redirect hop, and pins the resolved IP ([ADR 0006](decisions/0006-lan-security-ssrf-and-content-isolation.md)). |
| **LAN CSRF / DNS rebinding / unauthorized device** | Per-device bearer token (one-time pairing), strict `Host` allow-list, strict CORS allow-list, JSON-only mutations ([ADR 0006](decisions/0006-lan-security-ssrf-and-content-isolation.md)). |
| **XSS in feed HTML or LLM output** | DOMPurify allow-list sanitization, strict SPA CSP, plain-text/safe-Markdown rendering for LLM fields. |
| **Crafted PDF / HTML / audio bomb (`NFR-SEC-05`)** | Isolated extraction subprocess with CPU/RAM/wall-clock/fsize limits (`RLIMIT_AS = 512 MiB`, shared heavy semaphore preserving `<= 2 GiB` worker ceiling), 20 MB / 50-page PDF caps, pinned `pymupdf`, and for audio (`1i`) OS-enforced fail-closed seccomp-BPF network isolation (blocking `socket()` except `AF_UNIX`), duration-scaled `RLIMIT_CPU`/wall limits, `-protocol_whitelist file`, explicit MP3/AAC-M4A/Ogg-Opus container/codec allow-list, and streaming-to-file downloads with magic-byte sniffing. |
| **Host-native transcriber exposure (`1i`, `NFR-SEC-05`)** | `whisper-server` bound strictly to Docker bridge gateway IP (`172.17.0.1:8178`) or firewall-restricted host port (never `0.0.0.0`, protecting unauthenticated `POST /load`; note `whisper-server` has no built-in HTTP auth), launched without `--convert`, with `--public` pointing at an empty mode-`0700` directory and `Restart=on-failure`, and with `TranscriberAdapter` enforcing `follow_redirects=False` and `trust_env=False`. |
| **Prompt injection in article/PDF** | System-prompt rubric, explicit XML/fence delimiters around untrusted content, strict Pydantic schema validation. |
| **Flaky / down / 410 / 429 RSS feed** | `ETag`/`Last-Modified`, `Retry-After`, jitter, exponential backoff, separate `health_state` in Feed Health UI. |
| **Local LLM offline or saturated** | Items appear immediately in `pending` state; `enrich_item` retries with backoff; UI remains fully usable. |
| **Backup restore rewinds DB sequence** | Restore procedure rotates `instance_epoch`; clients detect mismatch and cleanly re-bootstrap while preserving unsynced outbox. |
| **Vacation split-brain / hotel Wi-Fi exposure / bad network (`V-1`–`V-7`, *In Design Review*)** | DB-persisted `sync_state.server_role` blocks writes/workers on frozen server (`V-1`); `expected_epoch` `409` + `503 server_frozen` prevent outbox loss (`V-2`, `Q8`); `LAN_BIND_ADDR=127.0.0.1` prevents hotel Wi-Fi exposure (`V-3`); `SafeHttpClient`-backed `ConnectivityChecker` + `fetch_mode` prevent offline/captive-portal false `broken` feeds (`V-4`, `§5.1`); `SleepResumeMonitor` recycles stale HTTP pools after suspend; `saved_home_settings` + manifest parity + mode-`0600` auto-deleted dumps protect models, schema, and privacy (`V-5`–`V-7`). |

## 7. Deployment, Backups & Operations
- **Docker Compose Services**:
  - `db`: `pgvector/pgvector:pg16` with named persistent volume (`pgdata`).
  - `api`: FastAPI container (uvicorn) connecting to `db`.
  - `worker`: Same Python image as `api` (worker entrypoint) with bounded extraction subprocess limits, connecting to `db` and host LLM over the Docker bridge gateway.
  - `web`: Multi-stage `frontend/Dockerfile` (`nginx:1.27-alpine`) single LAN entry point serving the compiled Vite SPA fallback (with `/client-config.json` and `deploy/nginx/security-headers.conf`) + reverse-proxying `/api/` to `api`.
  - `eval-hhem` *(opt-in `eval` Compose profile, Milestone `1l` — Implemented & Approved 2026-12-07, [ADR 0008](decisions/0008-opt-in-eval-classifier-profile.md))*: CPU-only container (`mem_limit: 2g`, separate `uv.lock`, internal network port `8180`, rebuildable `hhem_cache` volume) running pinned `HHEM-2.1-open` faithfulness scoring directly in `T5ForTokenClassification` (`trust_remote_code=False`, offline at scoring time) without adding `torch`/`transformers` to production images.
- **Configuration**: `.env` for infrastructure (DB credentials, LAN port, `ALLOWED_HOSTS`, `CORS_ALLOW_ORIGINS` defaulting to `http://localhost:8080,http://localhost:4180`, LLM URL/runtime/models) + database `app_settings` & `prompt_configs` for user-tunable behavior. On Ubuntu laptops, `~/.config/smartrss-client/config.env` sets `SMARTRSS_API_ORIGIN` for the user `systemd` localhost runner.
- **Backups & Restore Drill**:
  - Simple scheduled nightly `pg_dump` (compressed custom format) written to a host backup directory with **14-day local rotation**.
  - Optional simple `rsync`/SSH copy hook to another machine on the home LAN (configured via env/script; more elaborate backup tooling deferred to a later phase).
  - Documented & tested **restore drill** script: restores dump into a fresh DB, rotates `sync_state.instance_epoch`, verifies health, and confirms paired clients cleanly resync without losing pending outbox mutations.
- **Observability & Pipeline Tuning Metrics**:
  - Structured JSON logs (`stdout`) + clean human/JSON run summary output on `smartrss worker run-once` (ideal for cron email/journald logs).
  - System Health & Performance Metrics UI tab backed by `stage_metrics`, `pipeline_runs`, and `item_enrichments`:
    - **Per-stage latency (`p50`, `p95`, `avg`, `max`) & failure rates** across `poll_feed`, `extract_content`, `cluster_item`, `mini_research`, and `enrich_item` (including queue wait vs. execution time) over 24h / 7d / 30d windows.
    - **End-to-end item readiness lag** (`items.fetched_at` → `item_enrichments.created_at`) to verify metadata is ready within desired windows.
    - **LLM throughput breakdown** by `model_name` & `prompt_config_id` (`prompt_tokens`, `completion_tokens`, `prompt_eval_ms`, `generation_ms`, tok/s, parse-retry rate, standard vs. mini-research cost).
    - **Per-feed processing cost attribution** (items/day, avg extract/research/enrich duration, total daily GPU seconds) to spot feeds consuming disproportionate cron/GPU time.
    - **Batch / Cron Run History** (`pipeline_runs`): elapsed wall time, stage counts, failures, and total LLM time per scheduled/cron run.
    - LLM connectivity status, job queue depth, and dead-letter queue with manual retry/dismiss.
