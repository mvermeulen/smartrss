# Data Model

> **Status:** Approved *(2026-11-23, by project owner; Vacation Mode Step 1 additions — `sync_state` role/handoff columns, `handoff_events`, `app_settings` fetch/network columns, and `expected_epoch`/`server_frozen` sync rules: **Draft — In Design Review** 2027-01-01)*

## 1. Core Entities
SmartRSS persists a complete historical log in PostgreSQL 16+ (`pgvector` enabled) with a commit-ordered append-only sync change log and explicit per-field conflict metadata.

1. **`devices` & `pairing_codes`**: Per-device revocable bearer tokens (stored hashed) and short-lived one-time pairing codes.
2. **`sync_state` & `sync_changes`**: Single-row serialized sync watermark + `instance_epoch`, and an append-only log of synced entity upserts and tombstones.
3. **`categories`**: User-defined folders for organizing feeds.
4. **`feeds`**: Subscribed feeds with separated user intent (`status`) and server health (`health_state`), HTTP polling headers, backfill tracking, expiration overrides, per-feed LLM guidance, and mini-research policy.
5. **`items`**: Canonical ingested articles, raw & extracted text, per-field state timestamps (`read_state_updated_at`, `starred_updated_at`), cluster membership, and FTS `search_vector`.
6. **`item_enrichments`**: Versioned local LLM outputs (TL;DR, takeaways, depth, 5-tier calibrated relevance + rationale, research context) tied to exact prompt version and model.
7. **`item_embeddings`**: Model-versioned vector embeddings keyed by `(item_id, model_name)` so model/dimension upgrades never corrupt or block history.
8. **`research_sources`**: Primary referenced documents (PDFs, arXiv papers, reports) fetched during mini-research.
9. **`tags` & `item_tags`**: LLM-generated topic tags (Phase 1 is LLM-only; manual per-item tagging deferred).
10. **`clusters`**: Cross-feed story groups with representative item, activity window, and merge/split tracking.
11. **`feedback_events`**: Explicit user feedback on items (`thumbs_up`/`thumbs_down`), **per-feed written instructions/feedback** (`feed_instruction`), cluster splits, and feed config audit events.
12. **`prompt_configs` & `interest_profiles`**: Versioned, seeded-default + user-edited LLM prompt templates and editable Interest Profile.
13. **`sync_mutations`**: Idempotency log of applied/superseded/rejected client mutations.
14. **`jobs`, `pipeline_runs` & `stage_metrics`**: Operational PostgreSQL job queue (dedupe keys, leases/heartbeats, priorities, dead-letter state), batch/cron run summaries, and per-stage execution timing/token telemetry for pipeline fine-tuning.
15. **`audio_assets` & `item_transcripts` *(Milestone `1i` — Implemented & Approved 2026-12-03)***: Rebuildable server-only audio cache metadata (`audio_assets`, excluded from backups) and durable versioned episode transcripts (`item_transcripts`, permanent history, backed up & restore-drilled, summary-only client sync with on-demand full text fetch).
16. **`app_settings`**: Global defaults (default expiration days, backfill cap, default poll interval, built-in cron windows / quiet hours, LLM runtime/model settings, per-model similarity thresholds, mini-research guardrails, in `1i` Level-2 audio/transcription settings, and in Vacation Mode Step 1 *(In Design Review)* server-wide `fetch_mode` + `last_fetch_*`) plus internal operational timestamps (e.g., `last_retention_cleanup_at`, `llm_unavailable_since`, `embed_unavailable_since`, in `1i` `transcriber_unavailable_since`, and in Vacation Mode Step 1 `active_fetch_wave_*`, `network_unavailable_since`). *(Worker process mode — continuous daemon vs. external cron — is deployment configuration (`WORKER_MODE` env var), not a DB setting.)*
17. **`handoff_events` *(Vacation Mode Step 1 — In Design Review, [ADR 0009](decisions/0009-single-active-server-vacation-handoff.md))***: Durable server-only audit log of single-active-server vacation handoffs (`frozen_out`, `active_vacation`, `frozen_return`, `returned`, `reclaimed`), recording version/schema/embed-model parity metadata and home's saved machine-local settings (`saved_home_settings`). Permanent history; backed up & restore-drilled; never synced to clients.

## 2. Entity Relationships

```mermaid
erDiagram
    CATEGORIES ||--o{ FEEDS : organizes
    FEEDS ||--o{ ITEMS : produces
    CLUSTERS ||--o{ ITEMS : groups
    ITEMS ||--o{ ITEM_ENRICHMENTS : has
    ITEMS ||--o{ ITEM_EMBEDDINGS : embedded_by
    PROMPT_CONFIGS ||--o{ ITEM_ENRICHMENTS : produced_by
    ITEMS ||--o{ RESEARCH_SOURCES : references
    ITEMS ||--o{ ITEM_TAGS : tagged_with
    TAGS ||--o{ ITEM_TAGS : applied_to
    ITEMS ||--o{ FEEDBACK_EVENTS : receives
    FEEDS ||--o{ FEEDBACK_EVENTS : receives
    DEVICES ||--o{ SYNC_MUTATIONS : submits
```

## 3. State Machines

### 3.1 Item State Machine (`items.state` + independent `items.is_starred`)
- `is_starred` is orthogonal to `state`: starring an item never alters `state`, **except** starring an `expired` item leaves it visible in the Starred/Saved view and prevents future expiration.
- Un-starring an old `unread` item does **not** immediately expire it on the client; the next server `expire_items` sweep will transition it to `expired` if its age exceeds `effective_ttl`.
- Opening/viewing an `expired` item in the History/Archive view marks it `read` (if the user reads/opens it) or lets the user explicitly mark it `unread` (which resets its expiration grace clock via `unexpired_at` / `read_state_updated_at`).
- Items ingested from a `muted` feed (within backfill cap `N`) enter directly as `state = 'read'` with `read_at = fetched_at` and `read_state_updated_at = fetched_at` (still extracted for archive/search/dedup; LLM enrichment skipped by default in `1d` to conserve GPU time).
- Read state is tracked **per item**; exact duplicates and clustered stories render grouped in the UI, and **"Mark cluster read"** expands on the client into an explicit list of known `item_ids`.

```mermaid
stateDiagram-v2
    [*] --> unread : Ingested from active feed (within backfill cap N)
    [*] --> read : Ingested from muted feed (within backfill cap N; read_state_updated_at = fetched_at)
    [*] --> expired : Backfilled beyond cap N on subscribe/OPML (expired_at = read_state_updated_at = fetched_at)
    unread --> read : User marks read / opens / bulk mark-read
    read --> unread : User marks unread
    unread --> expired : Server expire_items sweep (not is_starred & age > effective_ttl)
    expired --> read : User opens or marks read in Archive
    expired --> unread : User explicitly marks unread (restores to inbox)
```

### 3.2 Feed Lifecycle: User Intent (`status`) vs. Server Health (`health_state`)
Separating user intent from server health ensures a broken feed never overwrites user mute/pause choices and vice versa.

- **User intent (`feeds.status`)**:
  - `active`: Polled normally; items appear in unread/relevance views.
  - `paused`: Polling suspended by user; existing items remain visible in views/history.
  - `muted`: Still polled, extracted, and archived into history (so deduplication/search stay complete), with new items auto-marked `read` at ingest time (`state = 'read'`, `read_at = fetched_at`, `read_state_updated_at = fetched_at`; LLM enrichment skipped by default in `1d`) until unmuted.
  - `unsubscribed`: Polling stopped; **existing unread non-starred items are hidden from active inbox views** (still retained in historical log and Starred view). Re-subscribing to the same `feed_url` reactivates the existing feed row (`status = 'active'`), clears conditional HTTP headers (`etag`, `last_modified`), deduplicates against existing items, and applies the standard backfill cap (`N`) only to newly fetched entries.
- **Server health (`feeds.health_state`)**:
  - `healthy`: Last poll succeeded (`consecutive_errors = 0`).
  - `degraded`: Transient errors (`1 <= consecutive_errors < 5`); exponential backoff applied.
  - `broken`: Persistent failure (`consecutive_errors >= 5`); polled at max backoff (e.g., 24h) and flagged in Feed Health UI.
  - `gone`: Server received HTTP `410 Gone`; polling suspended automatically until user intervenes.

```mermaid
stateDiagram-v2
    state "User Intent (feeds.status)" as Intent {
        [*] --> active
        active --> paused : User pauses
        paused --> active : User resumes
        active --> muted : User mutes
        muted --> active : User unmutes
        active --> unsubscribed : User unsubscribes
        paused --> unsubscribed : User unsubscribes
        muted --> unsubscribed : User unsubscribes
        unsubscribed --> active : User re-subscribes
    }
    state "Server Health (feeds.health_state)" as Health {
        [*] --> healthy
        healthy --> degraded : Poll error (1..4)
        degraded --> healthy : Poll succeeds
        degraded --> broken : Errors >= 5
        broken --> healthy : Poll succeeds
        healthy --> gone : HTTP 410 Gone
        degraded --> gone : HTTP 410 Gone
        gone --> healthy : User edits URL & poll succeeds
    }
```

### 3.3 Feed Polling & Edge-Case Policies
- **HTTP `301 Permanent Redirect`**: Update `feed_url` to the new canonical URL **unless** another row already owns that `feed_url`—in which case flag the feed as `health_state = 'broken'` with a clear duplicate-redirect diagnostic rather than crashing on the `UNIQUE` constraint.
- **HTTP `429 Too Many Requests` & `Cache-Control`**: Respect `Retry-After` headers and `Cache-Control: max-age` lower bounds, adding small random jitter (e.g., ±10%) to avoid thundering herds.
- **Per-Domain Article Fetch Politeness**: Enforce per-domain concurrency (`1`) and minimum delay (e.g., 1–2s) across `extract_content` and `mini_research` fetches.
- **Updated Entries (`entry_hash` change)**: If an already-ingested `(feed_id, guid)` returns a materially changed feed-entry `entry_hash` (SHA-256 of normalized feed `title + raw_summary`, never overwritten by extraction) while still `unread` (and within 7 days), update text, re-extract, and enqueue one re-enrichment; never flip a `read` or `expired` item back to `unread`.
- **Unstable GUIDs**: Match `(feed_id, guid)` first; if missing or mutated, fall back to matching `(feed_id, canonical_url)` within the feed before creating a new item — **only** when the fallback is unambiguous: exactly one existing item and exactly one incoming entry share that `canonical_url`, and the matched item's `guid` is absent from the current fetch (i.e., the GUID genuinely changed). Feeds whose entries share a link (comics, podcasts, "latest" pages) therefore never have new entries swallowed or older items overwritten.

## 4. Schema Details

### 4.1 `devices` & `pairing_codes`
- `devices`: `id (UUID PK)`, `name (TEXT)`, `platform (TEXT: ubuntu|android|web)`, `token_hash (TEXT UNIQUE NOT NULL)`, `created_at`, `last_seen_at`, `revoked_at (TIMESTAMPTZ NULL)`.
- `pairing_codes`: `id (UUID PK)`, `code_hash (TEXT UNIQUE NOT NULL)`, `device_name (TEXT)`, `expires_at (TIMESTAMPTZ NOT NULL)`, `consumed_at (TIMESTAMPTZ NULL)`, `created_by_device_id (UUID NULL)`.

### 4.2 `sync_state` & `sync_changes`
- `sync_state`: Single row (`id SMALLINT PK CHECK (id = 1)`), `current_seq BIGINT NOT NULL DEFAULT 0`, `pruned_through_seq BIGINT NOT NULL DEFAULT 0` (`CHECK >= 0`; exact contiguous retention boundary for `cursor_pruned`), `instance_epoch UUID NOT NULL`, `updated_at TIMESTAMPTZ`.
  - *Vacation Mode Step 1 additions (In Design Review, migration `0013`)*: `server_role TEXT NOT NULL DEFAULT 'active' CHECK (server_role IN ('active', 'frozen'))`, `server_mode TEXT NOT NULL DEFAULT 'home' CHECK (server_mode IN ('home', 'vacation'))`, `handoff_id UUID NULL`, `return_freeze_id UUID NULL` *(minted fresh on each vacation return freeze, `VH-01`)*, `frozen_at TIMESTAMPTZ NULL`, `frozen_at_seq BIGINT NULL`, `frozen_for_host TEXT NULL CHECK (char_length <= 128)`, with table-level `CHECK` constraints coupling `frozen` ↔ non-null `(handoff_id, frozen_at, frozen_at_seq)` (and non-null `return_freeze_id` iff `frozen/vacation`) and prohibiting `active + home + handoff_id IS NOT NULL`. Enforced inside `SyncLogWriter.record()` under `SELECT ... FROM sync_state WHERE id = 1 FOR UPDATE`, non-synced API writes under `FOR SHARE`, API `ServerRoleGuardMiddleware`, worker `claim_next_job`, and default-deny CLI write guards (`V-1`).
- `sync_changes`:
  - `seq BIGINT PK` (allocated under `SELECT ... FROM sync_state WHERE id = 1 FOR UPDATE` at transaction end—see [ADR 0004](decisions/0004-sync-watermark-aggregates-and-restore-epoch.md))
  - `entity_type TEXT NOT NULL` (`category`, `feed`, `item`, `cluster`, `interest_profile`, `app_settings`)
  - `entity_id UUID NOT NULL`
  - `op TEXT NOT NULL` (`upsert`, `delete`)
  - `changed_at TIMESTAMPTZ NOT NULL DEFAULT now()`
  - **Singleton entity sentinel UUIDs**: Because `app_settings` uses a `SMALLINT = 1` PK and `interest_profile` syncs as a single logical active document, `sync_changes.entity_id` uses fixed deterministic UUID constants for singleton entity types:
    - `app_settings`: `00000000-0000-0000-0000-000000000001` (`APP_SETTINGS_ENTITY_ID`)
    - `interest_profile`: `00000000-0000-0000-0000-000000000002` (`INTEREST_PROFILE_ENTITY_ID`)
  - Index on `(entity_type, entity_id)` for optional compaction/lookup; retention pruned after 90 days.

### 4.3 `categories`
| Column | Type | Notes |
| :--- | :--- | :--- |
| `id` | `UUID` (PK) | |
| `name` | `TEXT` (NOT NULL) | Unique partial index `WHERE deleted_at IS NULL` |
| `sort_order` | `INT` (DEFAULT 0) | |
| `updated_at` | `TIMESTAMPTZ` | |
| `deleted_at` | `TIMESTAMPTZ` (NULL) | Emits `delete` tombstone in `sync_changes` |

### 4.4 `feeds`
| Column | Type | Notes |
| :--- | :--- | :--- |
| `id` | `UUID` (PK) | |
| `category_id` | `UUID` (FK → `categories.id`, NULL) | |
| `feed_url` | `TEXT` (UNIQUE, NOT NULL) | |
| `site_url` | `TEXT` | |
| `title` | `TEXT` (NOT NULL) | |
| `status` | `TEXT` (`active`, `paused`, `muted`, `unsubscribed`) | User intent |
| `health_state` | `TEXT` (`healthy`, `degraded`, `broken`, `gone`) | Server polling health |
| `poll_interval_minutes` | `INT` (DEFAULT 60) | |
| `etag` / `last_modified` | `TEXT` | Conditional HTTP headers |
| `last_fetched_at` / `last_success_at` / `next_fetch_at` | `TIMESTAMPTZ` | `next_fetch_at` indexed |
| `consecutive_errors` | `INT` (DEFAULT 0) | |
| `last_error` | `TEXT` | |
| `initial_backfill_done` | `BOOLEAN` (DEFAULT FALSE) | Drives `N`-item backfill cap on first poll |
| `expiration_days_override` | `INT` (NULL) | `NULL` = global default; `0` = never expire |
| `fetch_full_text` | `BOOLEAN` (DEFAULT TRUE) | |
| `content_kind` | `TEXT` (NOT NULL DEFAULT `'article'`) | `article`, `digest`, `podcast` (`1h` `FR-DIG-01`; owner-controlled, synced, offline LWW via `field_updated_at`) |
| `suggested_content_kind` | `TEXT` (NULL) | `'digest'` or `'podcast'` server suggestion when `content_kind = 'article'` and not dismissed (`1h` `FR-DIG-01`; never auto-changes `content_kind`) |
| `content_kind_suggestion_dismissed` | `BOOLEAN` (NOT NULL DEFAULT FALSE) | Owner dismissed digest/podcast suggestion (`1h`; synced, offline LWW via `field_updated_at`) |
| `research_policy` | `JSONB` | `{enabled, fetch_pdfs, guidance, max_hops}` |
| `audio_policy` | `JSONB` *(1i)* | `{mode: 'off'\|'on_demand', language: str\|null, keep_audio_days: int\|null}` (`'auto'` reserved for `1j`; synced, offline LWW via `field_updated_at['audio_policy.*']`; every change including create/reactivate writes 1 `config_audio_policy_audit` row) |
| `curation_instructions` | `TEXT` | Standing per-feed natural-language LLM directives (e.g., *"look for topic X"*, *"skip weekly roundups"*); online-only optimistic-versioned edit (`config_version`) |
| `field_updated_at` | `JSONB` (NOT NULL DEFAULT `'{}'`) | Per-field LWW timestamps (`status`, `category_id`, `title`, `expiration_days_override`, `poll_interval_minutes`, `content_kind`, `content_kind_suggestion_dismissed`, granular `research_policy.enabled` and `research_policy.fetch_pdfs`, etc.) |
| `config_version` | `INT` (DEFAULT 1) | Optimistic concurrency token; increments **only** on `curation_instructions` writes (independent of `field_updated_at` LWW fields) |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | |

### 4.5 `items`
| Column | Type | Notes |
| :--- | :--- | :--- |
| `id` | `UUID` (PK) | |
| `feed_id` | `UUID` (FK → `feeds.id`, NOT NULL) | |
| `cluster_id` | `UUID` (FK → `clusters.id`, NULL) | Assigned story cluster |
| `guid` | `TEXT` (NOT NULL) | Unique constraint `(feed_id, guid)` |
| `raw_url` | `TEXT` (NOT NULL) | |
| `canonical_url` | `TEXT` (indexed) | Normalized URL: lowercase scheme/host, default ports (`80`/`443`) removed, fragments stripped, trailing non-root slash removed, query params sorted, and tracking params stripped (prefixes `utm_`, `mtm_`, `pk_`; explicit names including `fbclid`, `gclid`, `dclid`, `gbraid`, `wbraid`, `mc_cid`, `mc_eid`, `ref`, `ref_src`, `ref_url`, `source`, `igshid`, `si`, `spm`, `yclid`, `_hsenc`, `_hsmi`, `mkt_tok`, `oly_anon_id`, `oly_enc_id`, `vero_id`, `s_cid`, and AT Internet / Piano Analytics `at_medium`, `at_campaign`, `at_campaign_type`, `at_custom1`–`at_custom4`, `at_format`, `at_link`, `at_link_id`, `at_link_type`, `at_link_origin`, `at_ptr_name`, `at_bbc_team`, `at_creation`, `at_variant` — explicit names only, never bare `at_`) |
| `title` | `TEXT` (NOT NULL) | |
| `author` | `TEXT` | |
| `published_at` | `TIMESTAMPTZ` | Display timestamp, clamped to `<= fetched_at` |
| `fetched_at` | `TIMESTAMPTZ` (NOT NULL, indexed) | Authoritative clock for unread expiration |
| `raw_summary` | `TEXT` | Untrusted RSS HTML (sanitized on client) |
| `extracted_text` | `TEXT` | Server-extracted plain text (`NULL` unless `extraction_status = 'ok'`; all downstream readers gate on `extraction_status = 'ok'`, `Y-05`) |
| `extracted_html` | `TEXT` (NULL) | Server-only (never client-synced; `1h` `FR-DIG-02`). Structurally sanitized, byte-capped (`<= 256 KiB` UTF-8) page HTML produced inside the isolated extractor subprocess and kept only for `digest`/`podcast` feeds when `extraction_status = 'ok'`; cleared to `NULL` on `Y-05` or short-extraction `fallback_rss` downgrade. |
| `page_paywall_detected` | `BOOLEAN` (NOT NULL DEFAULT FALSE) | Server-only (never client-synced; `1h` `HD-04-F1`). Detected pre-sanitization on the raw fetched page inside the isolated subprocess; preserved across short-extraction `fallback_rss` downgrades so paid-post markers survive clearing `extracted_html`. |
| `enclosure_url` | `TEXT` (NULL) | Validated `http(s)` podcast audio enclosure URL (`<= 2048` chars; `1h` `FR-DIG-08`, synced) |
| `enclosure_type` | `TEXT` (NULL) | Audio MIME type (e.g. `audio/mpeg`, `<= 128` chars; `1h` `FR-DIG-08`, synced) |
| `transcript_status` | `TEXT` (NOT NULL DEFAULT `'none'`, *1i*) | `none`, `queued`, `downloading`, `transcribing`, `ready`, `failed` (`FR-AUD-01`, synced via `SyncItemDTO.transcript`) |
| `transcript_error` | `TEXT` (NULL, *1i*) | Short sanitized error/waiting reason (`<= 300` chars; `FR-AUD-01`, synced via `SyncItemDTO.transcript`) |
| `extracted_body_hash` | `TEXT` (NULL, partial-indexed) | Server-only (never client-synced) SHA-256 of whitespace-normalized extracted body excluding title; retained across `fallback_rss` downgrades so repeated cross-item boilerplate/paywall/sidebar extractions are rejected on arrival (`Y-05`) |
| `extracted_links` | `JSONB` (NOT NULL DEFAULT `'[]'`) | Server-only (never client-synced; `1f`/`1h`). Sanitized outbound `http(s)` link candidates (`{url, anchor_text, context_snippet}`) harvested during `extract_content`: up to 30 (`<= 32 KiB`, arXiv-first) for `article` feeds, or up to 120 (`<= 128 KiB`, source order) for `digest`/`podcast` feeds; cleared to `'[]'` on `Y-05` `fallback_rss` downgrade. |
| `extraction_status` | `TEXT` (`pending`, `ok`, `fallback_rss`, `failed`) | Set to `fallback_rss` (and earlier `ok` holders downgraded) if `extracted_body_hash` collides across distinct `canonical_url`s on the same feed or site within `±cluster_window_hours` (`Y-05`) |
| `entry_hash` | `TEXT` | SHA-256 of normalized feed-entry `title + "\n" + raw_summary`; owned by `poll_feed` for update detection (never overwritten by extraction) |
| `content_hash` | `TEXT` | SHA-256 of normalized `title + "\n" + (extracted_text or raw_summary)`; updated by `extract_content` on `ok` and used for `1e` content dedup |
| `state` | `TEXT` (`unread`, `read`, `expired`) | |
| `is_starred` | `BOOLEAN` (DEFAULT FALSE) | Orthogonal to `state`; never expires |
| `read_at` / `starred_at` / `expired_at` | `TIMESTAMPTZ` (NULL) | |
| `read_state_updated_at` | `TIMESTAMPTZ` (NOT NULL) | Independent LWW timestamp for `state` (initialized to `fetched_at` on insert) |
| `starred_updated_at` | `TIMESTAMPTZ` (NOT NULL) | Independent LWW timestamp for `is_starred` (initialized to `fetched_at` on insert) |
| `unexpired_at` | `TIMESTAMPTZ` (NULL) | Set if user restores an `expired` item to `unread` |
| `ingest_sync_seq` | `BIGINT` (NOT NULL DEFAULT 0) | Commit-ordered `sync_changes.seq` allocated at initial ingest (`poll_feed`); indexed for pruning-proof bounded `mark_bulk_read` |
| `search_vector` | `TSVECTOR` (GIN indexed) | Rebuilt in application code on item/enrichment/tag/digest-entry/transcript update (`D7`); configurable language (`english`); `extracted_text` sliced to first 64 KB, non-sponsored `digest_entries` headlines/gists/research sliced to 16 KB, and in `1i` current `item_transcripts.text` sliced to 250 KB at weight `'D'` (well under Postgres 1 MB limit) |
| `semantic_pending_reason` | `TEXT` (NULL, partial-indexed) | Server-only (`'embed_outage'` \| `'chat_outage'`; never client-synced, zero `sync_changes`). Marks items degraded to URL-only clustering during an embedding or borderline chat outage for bounded steady-state recovery (`1e` `Q-2`, `J-03-F1`). |
| `cluster_match_reason` | `TEXT` (NULL) | Server-only merge provenance (`'exact_url'`, `'embedding_auto'`, `'embedding_llm_confirmed'`, `'singleton'`, `'user_split'`); exposed via `GET /api/v1/clusters/{id}` (`1e` `J-14`). |
| `cluster_match_similarity` | `DOUBLE PRECISION` (NULL) | Server-only cosine similarity score for semantic matches (`1e` `J-14`). |
| `cluster_matched_at` | `TIMESTAMPTZ` (NULL) | Server-only timestamp of last cluster assignment (`1e` `J-14`). |

### 4.6 `item_enrichments`
| Column | Type | Notes |
| :--- | :--- | :--- |
| `id` | `UUID` (PK) | |
| `item_id` | `UUID` (FK → `items.id`, indexed) | |
| `is_current` | `BOOLEAN` (DEFAULT TRUE) | Unique partial index `(item_id) WHERE is_current` |
| `status` | `TEXT` (`pending`, `completed`, `inherited`, `failed`) | `inherited` = exact-URL duplicate referencing cluster primary; awaiting-enrichment items have no `is_current` row in `1d` and `1e` (`cluster_item` never writes `item_enrichments`, and lazy inheritance resolves inside `enrich_item` — `J-01`) |
| `inherited_from_item_id` | `UUID` (NULL, FK → `items.id` ON DELETE SET NULL, partial-indexed) | Root primary item ID when `status = 'inherited'` (`1e`, max depth 1) |
| `prompt_config_id` | `UUID` (NULL, FK → `prompt_configs.id`) | Exact `enrichment_system` prompt version |
| `user_prompt_config_id` | `UUID` (NULL, FK → `prompt_configs.id`) | Exact `enrichment_user` prompt version (`1d`) |
| `interest_profile_version` | `INT` (NULL) | Active `interest_profiles.version` used during enrichment (`1d`) |
| `model_name` | `TEXT` | e.g., `qwen3.5:35b-a3b-q8_0-ctx256k` |
| `num_ctx` | `INT` (NULL) | *(Milestone `1k` — Implemented & Approved 2026-12-06)* Effective context window used for this enrichment (alongside `model_name`, for provenance & stale-context re-enrichment detection; `NULL` on pre-`1k` rows) |
| `trial_id` | `UUID` (NULL, FK → `model_ab_trials.id` ON DELETE RESTRICT) | *(Milestone `1l` — Implemented & Approved 2026-12-07)* Non-null only for blind A/B shadow enrichments; guarded by `CHECK (trial_id IS NULL OR (is_current = FALSE AND baseline_enrichment_id IS NOT NULL))` and unique partial index `(trial_id, item_id) WHERE trial_id IS NOT NULL`; never synced, indexed in FTS, counted in System Health retry rates, or shown in normal reading (`D10`) |
| `baseline_enrichment_id` | `UUID` (NULL, FK → `item_enrichments.id` ON DELETE RESTRICT) | *(Milestone `1l` — Implemented & Approved 2026-12-07)* Pins every shadow enrichment to the exact baseline `ItemEnrichment.id` whose prompt inputs it matched (`ME-02`) |
| `tldr` | `TEXT` | Concise summary |
| `takeaways` | `JSONB` | Array of 2–5 bullet strings |
| `depth_type` | `TEXT` | `news-brief`, `deep-dive`, `paper-report`, `opinion`, `release-notes`, `discussion` |
| `relevance_tier` | `SMALLINT` (`CHECK (relevance_tier BETWEEN 1 AND 5)`) | `1=Skip`, `2=Low`, `3=Worth a Look`, `4=High`, `5=Must Read` |
| `relevance_rationale` | `TEXT` | Concise "why" explanation |
| `research_context` | `TEXT` (NULL) | Synthesized primary-source context |
| `digest_entries` | `JSONB` (NULL) | Ordered digest/podcast sub-story array (`1h` `M-a`, `CHECK` array length `<= 80`, serialized `<= 128 KiB`): `[{entry_id, ordinal, section, headline, source_excerpt, gist, relevance_tier, relevance_rationale, links[{url, canonical_url, domain, anchor}], timestamp, timestamp_seconds, sponsored, text_source, gist_source, research_context, also_in_feeds[{item_id, feed_id, match_type, similarity}]}]`; `NULL` for `article` feeds (live coverage titles & entry `research_sources` hydrated on DTO projection, `HD-07`) |
| `digest_teaser_kind` | `TEXT` (NULL) | `CHECK (digest_teaser_kind IS NULL OR digest_teaser_kind IN ('paid_paywall', 'feed_teaser'))` (`1h` `HD-04`, `HD-04-F1`, `Q-4`); synced on `ItemEnrichmentDTO` |
| `feed_instructions_hash` | `TEXT` (NULL) | SHA-256 of effective `curation_instructions` + active `feed_instruction` notes used during enrichment (for UI transparency & offline eval) |
| `calibration_examples_hash` | `TEXT` (NULL) | Canonical SHA-256 of the ordered calibration examples actually injected into the prompt (`NULL` when 0 examples used; `1g` `GD-07`) |
| `calibration_example_item_ids` | `JSONB` (NOT NULL DEFAULT `'[]'`) | Ordered list of item UUID strings injected as calibration examples (`CHECK jsonb_array_length <= 12`; `1g` `GD-07`) |
| `prompt_truncated` | `BOOLEAN` (NOT NULL DEFAULT FALSE) | `TRUE` when user-written `feed_instructions` or `interest_profile` exceeded its token budget (`1d`) |
| `prompt_eval_ms` / `generation_ms` | `INT` (NULL) | Runtime-reported prompt evaluation & token generation durations (when provided by Ollama/`llama.cpp`) |
| `latency_ms` / `prompt_tokens` / `completion_tokens` | `INT` | Total LLM call wall-clock latency and token counts |
| `parse_retries` | `SMALLINT` (DEFAULT 0) | Number of JSON schema recovery retries required |
| `error_message` | `TEXT` (NULL) | |
| `created_at` | `TIMESTAMPTZ` | |

### 4.7 `item_embeddings` (Model-Versioned)
Separates vector storage from `item_enrichments` so changing the embedding model or dimension never breaks existing rows or mixes vector spaces:
- `item_id (UUID FK → items.id ON DELETE CASCADE)`, `model_name (TEXT)`, `dimensions (INT)`, `input_kind (TEXT NOT NULL DEFAULT 'nomic_clustering_v1')`, `input_hash (TEXT NOT NULL)`, `embedding (VECTOR NOT NULL)` (stored L2-normalized, guarded by `CHECK (vector_dims(embedding) = dimensions)`, `J-13`), `created_at (TIMESTAMPTZ)`.
- Composite PK: `(item_id, model_name)`.
- Canonical embedding input: per-model fixed template (`nomic_clustering_v1`: `"clustering: {title}\n\n{excerpt}"` for `nomic-embed-text*`; `qwen3_story_v1` for `qwen3-embedding*`; `plain_v1` fallback) over `title + first 1,500 chars of extracted_text (only when extraction_status = 'ok', else raw_summary, Y-05)`, with `input_kind` baked into `input_hash` (`J-06`).
- Milestone `1e` executes exact window-scoped cosine scans filtered strictly to `model_name = :active_model` and items within `±cluster_window_hours` (`Q-6`, `J-05`); partial HNSW indexes are deferred to Phase 3 (semantic archive search).
- Similarity thresholds (`auto_merge_threshold`, `borderline_threshold`) are stored per embedding model in `app_settings.cluster_model_thresholds`. Switching embedding models uses `smartrss cluster re-embed` and the documented `.agents/skills/re-embed-and-recluster/SKILL.md` runbook.

### 4.8 `research_sources`, `tags`, `item_tags`, `clusters`, `cluster_exclusions`, `feedback_events`
- **`research_sources`**: `id`, `item_id (FK → items.id ON DELETE CASCADE)`, `entry_id (TEXT NULL CHECK char_length 1..64)` *(`NULL` for item-level `1f` research; stable digest `entry_id` for per-entry `1h` Dig Deeper)*, `source_url`, `canonical_source_url (TEXT NOT NULL)`, `source_type` (`pdf`, `arxiv`, `html`, `repo`, `other`), `title`, `trigger_reason` (`feed_policy`, `heuristic`, `user_request`), `fetch_status` (`pending`, `ok`, `skipped_guardrail`, `failed`; `mini_research` only writes terminal statuses so no row is stranded in `pending`), `hop_depth (SMALLINT NOT NULL DEFAULT 1 CHECK (0..2))`, `extracted_excerpt` *(server-only, never client-synced)*, `truncated (BOOLEAN NOT NULL DEFAULT FALSE)`, `page_count`, `content_bytes`, `error_message`, `content_fetched_at (TIMESTAMPTZ NULL)` *(original upstream download timestamp preserved on 7-day cross-item cache copies so excerpts never self-renew, `1f` `F-10`)*, `fetched_at`, `created_at`, `updated_at`. Two partial unique indexes: `(item_id, canonical_source_url) WHERE entry_id IS NULL` and `(item_id, entry_id, canonical_source_url) WHERE entry_id IS NOT NULL`; partial index `(item_id, entry_id) WHERE entry_id IS NOT NULL`; cache index `(canonical_source_url, content_fetched_at DESC) WHERE fetch_status = 'ok' AND content_fetched_at IS NOT NULL`.
- **`tags` & `item_tags`**: `tags(id, slug UNIQUE, display_name)`, `item_tags(item_id, tag_id, created_at)` — **LLM-generated only in Phase 1** (re-enrichment replaces an item's tags transactionally and emits an `item` upsert in `sync_changes`).
- **`clusters` & `cluster_exclusions`**:
  - **`clusters`**: `id`, `representative_item_id`, `title`, `max_relevance_tier (SMALLINT)`, `first_seen_at`, `last_seen_at`, `item_count`, `updated_at`, `deleted_at (TIMESTAMPTZ NULL)`.
  - **`cluster_exclusions`**: composite PK `(item_id UUID FK → items.id ON DELETE CASCADE, excluded_cluster_id UUID FK → clusters.id ON DELETE CASCADE)`, `created_at (TIMESTAMPTZ NOT NULL)`. Enforced bi-directionally by `cluster_item`.
  - **Representative & display tier**: Representative is selected deterministically by highest `relevance_tier` (across `completed`/`inherited`), enrichment status (`completed` > `inherited` > other), `extraction_status = 'ok'`, earliest `fetched_at`, and `id ASC`. Cluster list row displays `max_relevance_tier` and `item_count`.
  - **Anti-snowball single-item move & split rules (`J-11`)**: `cluster_item` only assigns an unclustered item or moves a **singleton** (`item_count == 1`) into a target cluster (never bulk-merging two multi-member clusters, and propagating any third-party `cluster_exclusions` targeting the vacated singleton onto the target cluster). User **"Split from cluster"** moves the chosen item into its own new single-item cluster, records `cluster_exclusions(item_id, source_cluster_id)` so it will not be re-merged, atomically logs a `split_cluster` audit event in `feedback_events` (`1g`), updates the source cluster (emitting `cluster` `delete` on `2 → 1` drop or `upsert` on `≥ 3 → ≥ 2`), and emits an `item` `upsert` in `sync_changes`.
- **`feedback_events`**: `id (UUID PK)`, `client_mutation_id (UUID UNIQUE NULL)`, `device_id (UUID NULL FK → devices.id ON DELETE SET NULL)`, `client_seq (BIGINT NULL CHECK >= 0)`, `target_type` (`item`, `feed`, `cluster`), `target_id (UUID NOT NULL)`, `feedback_type` (`thumbs_up`, `thumbs_down`, `clear_vote`, `feed_instruction`, `split_cluster`, `config_fetch_pdfs_audit`; coupled to `target_type` via `CHECK`), `reason_text (TEXT NULL CHECK char_length <= 500; required non-empty for feed_instruction; NULL for clear_vote)`, `payload (JSONB NOT NULL DEFAULT '{}')` (includes evaluation snapshot of `relevance_tier`, `depth_type`, `prompt_config_id`, `user_prompt_config_id`, `interest_profile_version`, `model_name`, `feed_instructions_hash`, `calibration_examples_hash`, `calibration_example_item_ids`, `had_research_context` at feedback time), `effective_ts (TIMESTAMPTZ NOT NULL DEFAULT now())` (clamped client timestamp or monotonic online timestamp), `archived_at (TIMESTAMPTZ NULL)`, `created_at (TIMESTAMPTZ NOT NULL DEFAULT now())`. *(Permanent historical table; never pruned.)*
  - **Per-feed written instructions (`target_type = 'feed'`, `feedback_type = 'feed_instruction'`)**: Append-only natural-language directives (e.g., *"look for topic X"*, *"ignore job posts"*) captured inline even while offline using a client-minted `instruction_id` UUIDv4. All active (`archived_at IS NULL`) `feed_instruction` rows for a feed are merged with `feeds.curation_instructions` and enforced at write time against the shared `FEED_INSTRUCTIONS_BUDGET_TOKENS = 450` cap (with a secondary 20-note ceiling) so every active note reaches the prompt verbatim (`1g` `GD-01`). Users can archive/retire a note (setting `archived_at`) or promote/consolidate notes into `feeds.curation_instructions` atomically (`expected_config_version` optimistic check) without deleting historical audit records; adding, archiving, or promoting a `feed_instruction` emits a parent `feed` `upsert` in `sync_changes`.
  - **PDF-fetching & Audio-policy audits (`config_fetch_pdfs_audit`, `config_audio_policy_audit`)**: Every transition of `research_policy.fetch_pdfs` (via push, PATCH, or create/reactivate with `fetch_pdfs = true`) atomically logs one `config_fetch_pdfs_audit` event; in `1i`, every `audio_policy` write — including initial feed creation and reactivation — atomically logs one `config_audio_policy_audit` event in the same transaction (`1g` `GD-09`, `FR-AUD-02`).
- **`audio_assets` & `item_transcripts` *(Milestone `1i` — Implemented & Approved 2026-12-03)***:
  - **`audio_assets`** *(server-only rebuildable cache metadata, never synced, audio files excluded from backups)*: `id (UUID PK)`, `item_id (UUID UNIQUE FK → items.id ON DELETE CASCADE)`, `enclosure_url`, `fetch_url` *(analytics-prefix stripped)*, `final_url`, `cache_status` (`absent`, `downloading`, `present`, `evicted`, `failed`), `storage_path` *(validated `<uuid>.(mp3|m4a|ogg)` relative to `AUDIO_CACHE_DIR`)*, `bytes`, `sha256`, `duration_s`, `container`, `codec`, `content_type`, `downloaded_at`, `last_accessed_at`, `evicted_at`, `error_message`, `created_at`, `updated_at`.
  - **`item_transcripts`** *(durable versioned permanent history, backed up & restore-drilled)*: `id (UUID PK)`, `item_id (UUID FK → items.id ON DELETE CASCADE)`, `audio_asset_id (UUID NULL FK → audio_assets.id ON DELETE SET NULL)`, `is_current (BOOLEAN, unique partial index (item_id) WHERE is_current)`, `source` (`publisher` | `local`), `engine`, `model`, `engine_build`, `vad_enabled`, `language`, `audio_duration_s`, `transcribe_wall_ms`, `word_count`, `char_count`, `segment_count`, `text`, `segments JSONB` (`[{start_ms, end_ms, text, speaker}]`, `<= 2 MiB` serialized), `quality_flags JSONB`, `created_at`. Writes emit parent `item` `upsert` in `sync_changes` (summary fields only; full text fetched on demand via `GET /api/v1/items/{id}/transcript`).
- **`model_ab_trials` & `model_comparison_votes` *(Milestone `1l` — Implemented & Approved 2026-12-07)***: Durable server-only blind A/B evaluation tables (backed up & restore-drilled; never synced to detached clients): `model_ab_trials` (singleton `active` partial unique index, canonical baseline/candidate `(model, num_ctx)`, `daily_shadow_quota`, `queue_pause_threshold`, `consecutive_failures`, `pause_reason`, `order_salt`) and `model_comparison_votes` (unique `(trial_id, item_id)`, deterministic `presented_order`, `winner`, optional `better_tier_side`/`chosen_tier`, `item_was_read`, and `feedback_event_id` linking to an ordinary `FeedbackEvent` when a tier pick is made on an item without an existing active thumbs vote).
  - **Cluster split audit (`split_cluster`)**: `SplitClusterMutation` atomically inserts one `split_cluster` row (`target_type = 'cluster'`, `target_id = source_cluster_id`) in the same transaction as `cluster_exclusions`.

### 4.9 `prompt_configs`, `interest_profiles`, `sync_mutations`, `jobs`, `pipeline_runs`, `stage_metrics`, `app_settings`
- **`prompt_configs`**: `id`, `name` (`enrichment_system`, `enrichment_user`; `mini_research` reserved for Phase 3 multi-step research, `1f` `F-13`), `version (INT)`, `origin` (`default` | `user`), `default_revision (TEXT NULL)`, `template_text`, `model_override` *(folded into `app_settings.llm_chat_model` in Milestone `1k` design `1k-D02`; kept nullable for historical rows)*, `is_active`, `notes`, `created_at`.
  - **Seeding & Upgrades**: Shipped prompt templates live in repo files (`1d-v1` frozen in migration `0004`; subsequent revisions seeded by `smartrss db migrate` under `LOCK_PROMPT_SEED`, never blocking API startup). User edits create a new active row with `origin = 'user'`; future app upgrades add new `origin = 'default'` revisions without overwriting an active `origin = 'user'` prompt (surfacing an optional "View updated default" diff in the UI).
- **`interest_profiles`**: `id`, `version (INT)`, `profile_markdown`, `is_active`, `created_at`. Online-only edit with optimistic `version` check.
- **`sync_mutations`**: `client_mutation_id (UUID PK)`, `device_id (UUID FK → devices.id)`, `mutation_type`, `entity_type`, `entity_id (UUID NULL)`, `payload_sha256 (TEXT NOT NULL)`, `client_timestamp`, `effective_timestamp`, `server_applied_at`, `outcome` (`applied`, `superseded`, `rejected`), `rejection_reason (TEXT NULL)`, `affected_count (INT NULL)`. Pruned after 90 days.
- **`jobs`**:
  - `id (BIGSERIAL PK)`, `job_type`, `dedupe_key (TEXT NOT NULL)`, `payload (JSONB)`, `feed_id (UUID NULL)`, `item_id (UUID NULL)`, `run_id (UUID NULL FK → pipeline_runs.id ON DELETE SET NULL)`, `priority (SMALLINT DEFAULT 50)`, `status` (`queued`, `running`, `done`, `failed`), `attempts (INT DEFAULT 0)`, `max_attempts (INT DEFAULT 5)`, `run_after (TIMESTAMPTZ DEFAULT now())`, `locked_by (TEXT NULL)`, `locked_at (TIMESTAMPTZ NULL)`, `started_at (TIMESTAMPTZ NULL)`, `lease_expires_at (TIMESTAMPTZ NULL)`, `heartbeat_at (TIMESTAMPTZ NULL)`, `finished_at (TIMESTAMPTZ NULL)`, `queue_wait_ms (INT NULL)`, `duration_ms (INT NULL)`, `last_error (TEXT NULL)`, `created_at`, `updated_at`.
  - **Dedupe index**: `CREATE UNIQUE INDEX uq_jobs_active_dedupe ON jobs (job_type, dedupe_key) WHERE status IN ('queued', 'running')`.
  - **Reclaim & Retention**: Reaper resets `running` jobs where `lease_expires_at < now()` back to `queued` (or `failed` dead-letter if `attempts >= max_attempts`); dead-lettered jobs can be retried/dismissed in System Health UI; `done` jobs pruned after 30 days.
  - **Stage Idempotency**: Every stage (`poll_feed`, `extract_content`, `cluster_item`, `mini_research`, `enrich_digest_entry`, `refresh_digest_coverage`, `enrich_item`, `expire_items`) uses upserts/natural keys so re-execution after a crash never duplicates records.
- **`pipeline_runs`**:
  - `id (UUID PK)`, `trigger (TEXT)` (`scheduler_window` — aligned UTC daemon run window controlled by `WORKER_RUN_WINDOW_MINUTES` | `cron_cli` — `smartrss worker run-once` batch | `manual`), `stages (TEXT[])` (configured stages for `cron_cli`; distinct production job types **claimed** during the window for `scheduler_window`, excluding `shadow_enrich_item`), `status (TEXT)` (`running` | `completed` | `partial` | `failed`), `started_at (TIMESTAMPTZ NOT NULL)`, `finished_at (TIMESTAMPTZ NULL)`, `duration_ms (INT NULL, clamped to INT4 max)`, `feeds_polled (INT NOT NULL DEFAULT 0)` (feeds successfully polled, including HTTP `304`), `feeds_not_modified (INT NOT NULL DEFAULT 0)` (subset of `feeds_polled` answered with HTTP `304 Not Modified`), `items_polled (INT DEFAULT 0)` (new items ingested by `poll_feed`; exposed in `worker run-once --json` alongside `items_ingested`), `items_extracted (INT DEFAULT 0)`, `items_clustered (INT DEFAULT 0)`, `items_researched (INT DEFAULT 0)`, `items_enriched (INT DEFAULT 0)`, `audio_fetched (INT NOT NULL DEFAULT 0)`, `audio_transcribed (INT NOT NULL DEFAULT 0)`, `jobs_failed (INT DEFAULT 0)`, `total_llm_ms (BIGINT DEFAULT 0)`, `total_audio_gpu_ms (BIGINT NOT NULL DEFAULT 0)`, `notes (TEXT NULL)` (e.g. `llm_breaker_open`, `worker_shutdown`, `io_workers_dead`, `worker_lost`, `checkpoint_failed=N`).
  - **Daemon attribution rule (`scheduler_window`)**: Counters are attributed to the window in which a job **finishes**, while `stages` records the job types **claimed** in the window (so a job spanning a boundary can appear in Window N's `stages` and Window N+1's counters). Daemon `jobs.run_id` and `stage_metrics.run_id` remain `NULL`. Tracks daemon windows and `worker run-once` batch executions so users can inspect pipeline liveness, duration, and throughput. Pruned after 180 days.
- **`stage_metrics`**:
  - `id (BIGSERIAL PK)`, `run_id (UUID NULL FK → pipeline_runs.id ON DELETE SET NULL)`, `job_type (TEXT NOT NULL)`, `feed_id (UUID NULL)`, `item_id (UUID NULL)`, `model_name (TEXT NULL)`, `prompt_config_id (UUID NULL)`, `user_prompt_config_id (UUID NULL)`, `interest_profile_version (INT NULL)`, `prompt_truncated (BOOLEAN NOT NULL DEFAULT FALSE)`, `status (TEXT NOT NULL)` (`ok` | `failed` | `skipped`; `304 Not Modified` stays `'ok'` so success-rate rollups count conditional hits as healthy), `outcome (TEXT NULL CHECK (outcome IN ('fetched', 'not_modified')))` (set by `poll_feed` on successful HTTP 2xx / 304 responses; `NULL` for errors, skips, and other job types), `http_status (SMALLINT NULL)` (final HTTP status code recorded by `poll_feed` when a response was received; `NULL` otherwise), `queue_wait_ms (INT NOT NULL)`, `duration_ms (INT NOT NULL)`, `llm_prompt_ms (INT NULL)`, `llm_gen_ms (INT NULL)`, `prompt_tokens (INT NULL)`, `completion_tokens (INT NULL)`, `readiness_lag_ms (BIGINT NULL)` (recorded on first non-backfill `enrich_item`: `enriched_at - items.fetched_at`; `NULL` on re-enrichments and backfills), `created_at (TIMESTAMPTZ NOT NULL DEFAULT now())`.
  - Indexed on `(job_type, created_at)` and `(feed_id, created_at)`. Enables fast exact SQL `p50`/`p95`/`avg` latency, tok/s, readiness lag, and per-feed GPU cost queries even after `jobs` rows are pruned at 30 days. Pruned after 180 days (~15–20 MB total at ~200 items/day).
- **`app_settings`** (single row, `id SMALLINT PK CHECK (id = 1)`):
  - `1a` columns: `default_expiration_days (INT NOT NULL DEFAULT 30)`, `backfill_cap (INT NOT NULL DEFAULT 10)`, `default_poll_interval_minutes (INT NOT NULL DEFAULT 60)`, `last_retention_cleanup_at (TIMESTAMPTZ NULL)`, `updated_at`.
  - `1d` synced columns: `llm_paused (BOOLEAN NOT NULL DEFAULT FALSE)`, `llm_quiet_hours_enabled (BOOLEAN NOT NULL DEFAULT FALSE)`, `llm_quiet_hours_start (SMALLINT NOT NULL DEFAULT 9)`, `llm_quiet_hours_end (SMALLINT NOT NULL DEFAULT 17)`, `enrichment_schedule_mode (TEXT NOT NULL DEFAULT 'continuous')`, `enrichment_cron_expression (TEXT NOT NULL DEFAULT '0 */2 * * *')`, `enrichment_window_minutes (INT NOT NULL DEFAULT 60)`, `enrichment_timezone (TEXT NOT NULL DEFAULT 'UTC')`.
  - `1e` synced columns: `clustering_enabled (BOOLEAN NOT NULL DEFAULT TRUE)`, `cluster_window_hours (INT NOT NULL DEFAULT 72)`, `cluster_max_span_hours (INT NOT NULL DEFAULT 168)`, `cluster_borderline_llm_enabled (BOOLEAN NOT NULL DEFAULT TRUE)`, `cluster_model_thresholds (JSONB NOT NULL DEFAULT '{}')`.
  - `1f` synced columns: `research_enabled (BOOLEAN NOT NULL DEFAULT TRUE)`, `research_auto_heuristic_enabled (BOOLEAN NOT NULL DEFAULT FALSE)`, `research_max_sources_per_item (SMALLINT NOT NULL DEFAULT 2)`, `research_max_pdf_mb (SMALLINT NOT NULL DEFAULT 20)`, `research_max_html_mb (SMALLINT NOT NULL DEFAULT 5)`, `research_max_pdf_pages (SMALLINT NOT NULL DEFAULT 50)`, `research_max_hops_cap (SMALLINT NOT NULL DEFAULT 1)`, `research_timeout_seconds (SMALLINT NOT NULL DEFAULT 30)` *(per-source idle/stall download timeout in `1g` `TR-06`, paired with overall per-source wall-clock caps up to `180 s` and per-item cap `<= 300 s`)*.
  - `1g` synced columns: `calibration_enabled (BOOLEAN NOT NULL DEFAULT TRUE)`, `calibration_max_examples (SMALLINT NOT NULL DEFAULT 6 CHECK (BETWEEN 0 AND 12))`.
  - `1h` synced columns: `digest_highlight_tier (SMALLINT NOT NULL DEFAULT 4 CHECK (BETWEEN 1 AND 5))`, `digest_coverage_model_thresholds (JSONB NOT NULL DEFAULT '{}')`.
  - `1i` synced Level-2 audio columns *(implemented & approved 2026-12-03, validated against Level-1 `AUDIO_CEILING_*` env vars)*: `audio_enabled`, `audio_retention_days` (default `14`), `audio_cache_max_gb` (default `20`), `audio_free_space_floor_gb` (default `5`), `audio_max_file_mb` (default `300`), `audio_max_duration_minutes` (default `240`), `audio_download_stall_seconds` (default `30`), `audio_download_wall_seconds` (default `600`), `audio_transcribe_wall_seconds` (default `900`), `audio_vad_enabled` (default `TRUE`), `audio_default_language` (default `'en'`), `audio_analytics_prefixes` (`JSONB`), `audio_prefer_publisher_transcript` (default `TRUE`), `audio_publisher_transcript_min_words` (default `200`), `audio_transcript_window_pad_seconds` (default `10`), `audio_transcript_window_max_words` (default `900`), `audio_transcript_max_segments` (default `5000`), `audio_transcript_max_chars` (default `400000`), `digest_transcript_tiers` (default `FALSE`, `FR-AUD-10`).
  - `1k` synced Level-2 model & context columns *(Milestone `1k` — Implemented & Approved 2026-12-06, validated live via `/api/v1/llm/config` against runtime installed models, GPU budget, and Level-1 `LLM_MAX_NUM_CTX`)*: `llm_chat_model (TEXT NULL DEFAULT NULL)` (`NULL` inherits Level-1 `LLM_CHAT_MODEL`), `llm_num_ctx (INT NULL DEFAULT NULL CHECK (llm_num_ctx IS NULL OR llm_num_ctx >= 2048))` (`NULL` inherits Level-1 `LLM_NUM_CTX`).
  - *Vacation Mode Step 1 synced fetch-control columns (In Design Review, migration `0013`, §5.1 / `Q7` / `VH-04` / `VH-04-F1`)*: `fetch_mode (TEXT NOT NULL DEFAULT 'auto' CHECK (fetch_mode IN ('auto', 'manual', 'off')))` (defaults to `'manual'` on vacation activation; governs all outbound internet stages `poll_feed`, `extract_content`, `mini_research`, `fetch_audio`), `last_fetch_at (TIMESTAMPTZ NULL)` *(updated only on confirmed `2xx`/`304` poll success)*, `last_fetch_attempt_at (TIMESTAMPTZ NULL)`, `last_fetch_outcome (TEXT NULL CHECK IN ('ok', 'partial', 'failed', 'no_internet', 'captive_portal'))`, `last_fetch_error (TEXT NULL CHECK char_length <= 300)`, `active_fetch_wave_expires_at (TIMESTAMPTZ NULL)` *(synced so clients derive `fetch_in_progress` locally against the clock even if the worker is stopped; cleared by unified `settle_active_fetch_wave()` on completion, skipped polls, outage, sleep, restart, `off`, or expiry)*.
  - *Vacation Mode Step 1 internal operational columns (In Design Review, never client-synced, zero `sync_changes`, `VH-02`, `VH-04`, `VH-04-F1`)*: `active_fetch_wave_id (UUID NULL)`, `active_fetch_wave_total_polls (INT NOT NULL DEFAULT 0)`, `active_fetch_wave_succeeded (INT NOT NULL DEFAULT 0)`, `active_fetch_wave_failed (INT NOT NULL DEFAULT 0)`, `active_fetch_wave_skipped (INT NOT NULL DEFAULT 0)`, `manual_fetch_cutoff_at (TIMESTAMPTZ NULL)` *(advanced on startup/sleep/outage/`off` to invalidate prior manual authorizations)*, `network_unavailable_since (TIMESTAMPTZ NULL)`, `network_last_error (TEXT NULL CHECK char_length <= 300)`.
- **`llm_config_audit`** *(Milestone `1k` — Implemented & Approved 2026-12-06; durable, backed up & restore-drilled, server-only)*: append-only audit log of every Level-2 chat model and `num_ctx` change or rollback (`id UUID PK`, `created_at TIMESTAMPTZ`, `actor_type ('api'|'cli'|'migration')`, `device_id UUID NULL FK → devices.id`, `action ('set'|'revert'|'migrated_prompt_override'`, extended in Vacation Mode Step 1 *(In Design Review)* with `'vacation_activate'|'vacation_return'` which act as revert-history boundaries so `"Revert to previous"` never crosses machines, `V-5`), `prev_chat_model`, `new_chat_model`, `prev_num_ctx`, `new_num_ctx`, `prev_effective_chat_model`, `new_effective_chat_model`, `prev_effective_num_ctx`, `new_effective_num_ctx`, `fit_status`, `estimated_memory_gib`, `gpu_budget_gib`, `reverted_from_audit_id UUID NULL FK → llm_config_audit.id`, `notes`). Powers one-click `"Revert to previous"` (`FR-MOD-03`, `NFR-SEC-06`).
- **`handoff_events`** *(Vacation Mode Step 1 — In Design Review, migration `0013`; durable, permanent history, backed up & restore-drilled, server-only)*: `handoff_id (UUID PK)`, `status ('frozen_out'|'active_vacation'|'frozen_return'|'returned'|'reclaimed')` with partial unique index `uq_handoff_events_single_open` enforcing at most one open handoff (`Q5`), `source_host`, `target_host`, `smartrss_version`, `alembic_head`, `embed_model`, `departure_seq (BIGINT)`, `return_seq (BIGINT NULL)`, `return_freeze_id (UUID NULL)`, `saved_home_settings (JSONB)` (`{llm_chat_model, llm_num_ctx, fetch_mode}` snapshot preserved across vacation trips, `V-5`), `frozen_out_at`, `activated_vacation_at`, `frozen_return_at`, `returned_at`, `reclaimed_at`, `notes`.
  - `1d`/`1e`/`1i` internal operational columns (worker-owned only — never written by `GET /api/v1/system/health`, never client-synced, no `sync_changes` event): `llm_unavailable_since (TIMESTAMPTZ NULL)`, `llm_last_error (TEXT NULL)`, `embed_unavailable_since (TIMESTAMPTZ NULL)`, `embed_last_error (TEXT NULL)`, and in `1i` `transcriber_unavailable_since (TIMESTAMPTZ NULL)`, `transcriber_last_error (TEXT NULL)`.
  - Env vars (`DEFAULT_*`) seed the row only in the initial migration; the DB is authoritative thereafter (changed via `smartrss settings set` in `1a`, and via the sync/settings API from `1b`/`1c`).
  - `last_retention_cleanup_at`, `llm_unavailable_since`, `llm_last_error`, `embed_unavailable_since`, `embed_last_error`, `transcriber_unavailable_since`, and `transcriber_last_error` are **internal operational** columns: they are never client-synced and writing them does not emit an `app_settings` sync change.

## 5. Sync Surface, Conflict Resolution & Bulk Semantics

### 5.1 Sync Surface Table (Downstream)
| Entity (`sync_changes.entity_type`) | Synced Representation | Change Signal (`upsert`) | Removal Signal (`delete`) |
| :--- | :--- | :--- | :--- |
| `category` | Category row (`id`, `name`, `sort_order`) | Insert/update emits `category` `upsert` | Soft-delete (`deleted_at`) emits `category` `delete` |
| `feed` | Feed row + `status`, `health_state`, `poll_interval_minutes`, `expiration_days_override`, `content_kind`, `suggested_content_kind`, `content_kind_suggestion_dismissed`, `research_policy`, `audio_policy` *(1i)*, `curation_instructions`, **embedded `active_feed_instructions[]`** (active non-archived `feed_instruction` notes), `config_version`, `field_updated_at` *(omits online-only `last_fetched_at`/`last_success_at`)* | Poll health change, suggestion update, config edit, or feed instruction add/archive emits `feed` `upsert` | Never hard-deleted (unsubscribe emits `feed` `upsert` with `status='unsubscribed'`) |
| `cluster` | Active **multi-item** cluster row (`item_count >= 2`: `id`, `representative_item_id`, `title`, `max_relevance_tier`, `item_count`, `last_seen_at`; singletons stay server-only per `1e` `Q-5`) | Growth `1 → 2` or metadata/member update while `item_count >= 2` (and archive-restore of a member in a `>= 2` cluster) emits `cluster` `upsert` | Drop `2 → 1` or soft-delete (`deleted_at`) emits `cluster` `delete` |
| `item` *(Aggregate)* | Item core fields + `state`, `is_starred`, `cluster_id`, `enclosure_url`, `enclosure_type` + **embedded** current `item_enrichment` (including `digest_entries[]` with hydrated per-entry `research_sources[]`), LLM `tags[]`, item-level `research_sources[]` summaries (url/title/type/status), `transcript` summary (`has_transcript`, `source`, `word_count`, `language`, `status`, `error_summary`; *1i*, omits full text/segments), and current user item vote (`thumbs_up`/`thumbs_down`/reason) *(omits server-only `extracted_html`)* | Item ingest, state/star change, extraction, enrichment, digest entry research update, transcript status/completion update, tag replacement, research update, cluster reassignment, or item feedback emits parent `item` `upsert` | Items are permanent history (evicted locally by client window, never deleted on server) |
| `interest_profile` | Active `interest_profiles` row (`version`, `profile_markdown`) | New active version emits `interest_profile` `upsert` | N/A (always one active profile) |
| `app_settings` | Public client-relevant settings (`default_expiration_days`, `backfill_cap`, etc.) | Update emits `app_settings` `upsert` | N/A |

*(Internal tables `jobs`, `pipeline_runs`, `stage_metrics`, `sync_mutations`, `item_embeddings`, `audio_assets`, `devices`, `pairing_codes`, `prompt_configs`, `llm_config_audit` (`1k`), `model_ab_trials` / `model_comparison_votes` (`1l`), and `handoff_events` *(Vacation Mode Step 1 — In Design Review)* are **not** pushed down via `sync_changes`; `prompt_configs`, full `item_transcripts`, LLM model discovery/audit, blind A/B trials, and pipeline metrics are accessed online-only via dedicated endpoints.)*

### 5.2 Per-Field Conflict Resolution & Merge Table (Upstream `sync/push`)
- **Clock-Skew Clamping & Dead-RTC Lower Bound**: For every client mutation, the server rejects timestamps older than `server_now - 90 days` (`reason = "clock_skew"`) and clamps future timestamps to `effective_ts = LEAST(client_timestamp, server_now + INTERVAL '5 minutes')`. Every `bootstrap`, `pull`, and `push` response includes `server_now` so clients can surface clock-drift warnings (`|client_now - server_now| > 5m`) without penalizing multi-day offline travel.
- **Push Response Contract & Pre-Push Epoch/Freeze Safety (`V-2`, `Q8`, `VH-08`, `VH-11` — Vacation Mode Step 1, In Design Review)**: `POST /api/v1/sync/push` **requires** `expected_epoch` (`UUID`, `v1.1+`; un-upgraded `1.0.*` clients omit it, receive `422`, and pause in `sync_error` without quarantining their outbox) and returns `{instance_epoch, server_now, results: [{client_mutation_id, outcome: "applied" | "superseded" | "rejected", reason?, affected_count?, current_entity_type?, current_entity?}]}` (deliberately omitting `watermark`) so the client removes applied/superseded items from the outbox and rolls back + notifies the user on `rejected`.
  - When `sync_state.server_role = 'frozen'`, `ServerRoleGuardMiddleware` rejects `POST /api/v1/sync/push` (and all other mutations) with HTTP **`503`** (`error_code = "server_frozen"`, omitting `handoff_id`/`frozen_for_host` unauthenticated): clients enter read-only `server_frozen` state and keep their local outbox untouched (zero `attempts` increment, zero quarantine).
  - When `expected_epoch != sync_state.instance_epoch`, the server rejects the entire batch atomically with HTTP **`409`** (`error_code = "epoch_mismatch"`) before evaluating any mutation: clients run `prepareOutboxForRestore` (rewriting pending scoped `item_mark_bulk_read` up to 5,000 captured items into chunked `scope='items'`, also run whenever a streaming `bootstrap` changes the stored epoch) + `bootstrap` from the new epoch, and then flush the outbox under normal per-field LWW / two-stage feedback rules (`V-2`, `Q8`, `VH-08`).

| Mutable Field / Action | Offline Allowed? | Conflict Policy & Authority | Interaction with `expired` |
| :--- | :--- | :--- | :--- |
| `items.state` (`read` / `unread`) | Yes | Per-field LWW comparing `effective_ts` against `items.read_state_updated_at`. | Server expiration writes `read_state_updated_at = expired_at`. A later client `read` or `unread` wins; an *older* offline `unread` made before expiration is `superseded` (or if client explicitly restores from Archive, timestamp is newer and wins). |
| `items.is_starred` | Yes | Per-field LWW comparing `effective_ts` against `items.starred_updated_at` (independent of `state`). | Starring an `expired` item succeeds and preserves it in Starred view (`state` unchanged unless also opened/restored). |
| `mark_cluster_read` | Yes | Expands on client to explicit `item_ids[]` known at action time; applies per-item `state='read'` LWW. | Items added to the cluster *after* the offline action remain `unread`. |
| `mark_bulk_read` (feed/category/all/older-than-X) | Yes | Two-tier semantics: explicit `scope='items'` (`item_ids[]`) applies true per-item LWW over `state IN ('unread', 'read')` (epoch-agnostic); scoped modes (`all`/`feed`/`category`) are bounded by `{scope, up_to_sync_seq, epoch, older_than_ts?}`, reject stale `epoch != instance_epoch` (`epoch_mismatch`), and filter `state = 'unread'` + `ingest_sync_seq <= up_to_sync_seq` (owner-accepted non-commuting carve-out `RR-1`). | Never marks unseen items (including post-restore items); `expired` items are excluded in all modes (`RR-2`). |
| `feeds.status`, `category_id`, `expiration_days_override`, `content_kind`, `content_kind_suggestion_dismissed`, `research_policy.fetch_pdfs`, `research_policy.enabled`, `audio_policy.mode`, `audio_policy.language`, `audio_policy.keep_audio_days` *(1i)* | Yes | Per-field LWW via `feeds.field_updated_at[field_name]` (`content_kind` rank `podcast > digest > article`; reverting to `'article'` merges `content_kind_suggestion_dismissed = True` with the triggering mutation's `effective_ts` per `HD-06`; server-owned `suggested_content_kind` clears on non-article or dismiss; `audio_policy.mode` rank `on_demand > off`, `audio_policy.keep_audio_days` validated against `AUDIO_CEILING_MAX_RETENTION_DAYS`). | N/A |
| Item feedback (`thumbs_up` / `thumbs_down` / `clear_vote` / `reason`) | Yes | Append-only in `feedback_events` (deduped by `client_mutation_id`); two-stage deterministic resolution: Stage 1 selects each device's latest row by `(effective_ts DESC, client_seq DESC NULLS LAST, created_at DESC, id DESC)` (preserving single-device intent even under `+5m` clamping), and Stage 2 selects the cross-device winner by `(effective_ts DESC, vote_rank DESC, COALESCE(reason_text, '') DESC, client_mutation_id DESC NULLS LAST, id DESC)` (`thumbs_up > thumbs_down > clear_vote`; `clear_vote` clears displayed vote, `1g` `GD-02`). | Allowed on expired items. |
| Feed written instruction (`feed_instruction_add` / `feed_instruction_archive`) | Yes | Append-only creation in `feedback_events` with client-minted `instruction_id` (deduped by `client_mutation_id`, plus idempotent `superseded` on re-sending the identical `(instruction_id, feed_id, reason_text)` after re-pairing/restore replay, `GD-04`); write-time validated against the shared 450-token combined budget (`feed_instructions_budget_exceeded`, `GD-01`) and 20-note cap; archiving sets `archived_at` idempotently by `feedback_event_id`. Emits parent `feed` `upsert`. | N/A |
| `split_cluster` | Yes | Idempotent per `(item_id, source_cluster_id)`; ignored (`superseded`) if item already left that cluster. | Allowed. |
| Feed add / OPML import / standing `feeds.curation_instructions` / `interest_profiles` / `prompt_configs` | **No (Online-only)** | Optimistic version check (`expected_version`); returns `409 Conflict` with server version so full free-text block edits are never silently overwritten. | N/A |

## 6. Expiration, Backfill, Bootstrap & Storage Lifecycle

### 6.1 Exact Unread Expiration Formula (`expire_items`)
Expiration is measured strictly from **`items.fetched_at`** (or `items.unexpired_at` if the user manually restored an expired item to `unread`), preventing missing, backfilled, or future-dated RSS `<pubDate>` values from misbehaving:
```text
effective_ttl_days(item, feed, settings):
  if item.is_starred:
    return NEVER
  if feed.expiration_days_override == 0:
    return NEVER
  if feed.expiration_days_override is not NULL:
    ttl = feed.expiration_days_override
  else:
    ttl = settings.default_expiration_days  # default 30

  age_anchor = COALESCE(item.unexpired_at, item.fetched_at)
  expire if item.state == 'unread' AND age_anchor < (now() - ttl days)
```

### 6.2 Client Bootstrap, Server-Base Overlay, Cache Window & Eviction
- **Bootstrap**: `GET /api/v1/sync/bootstrap` returns feeds, categories, active `interest_profile`, client `app_settings`, active **multi-item** (`item_count >= 2`, `Q-5`) working-set clusters, and items matching `state = 'unread' OR is_starred = TRUE OR (state = 'read' AND read_at >= now() - INTERVAL '14 days')`, plus `{watermark, instance_epoch}`. Clients stream bootstrap pages into a resumable staging area and keep server-confirmed base records (`items_base`/`feeds_base`) separate from displayed records (`display = base ⊕ fold(outbox)`), so pull updates and rejected-mutation rollbacks never restore stale local snapshots.
- **48-Hour Acknowledged Replay Journal**: Clients retain server-acknowledged replayable mutations (`item_set_state`, `item_set_starred`, `item_feedback`, `split_cluster`, `feed_set_field`, `feed_instruction_add`, `feed_instruction_archive`, `scope='items'` bulk mark-read, plus chunked `scope='items'` rewrites of applied scoped bulk reads with `<= 5,000` captured IDs) for a rolling 48-hour window and promote them into the outbox on both `epoch_mismatch` and `cursor_ahead` restore recovery.
- **Local Eviction**: After each pull, the client evicts local items (from both base and display tables) where `is_starred == false` and `(state == 'expired' OR (state == 'read' AND read_at < now() - 14 days))` unless referenced by any pending outbox mutation, and then deletes any orphan `clusters` rows referenced by zero remaining local items and zero pending `split_cluster` outbox mutations. Incoming deltas for already-evicted out-of-window items are ignored unless the delta transitions `state` to `unread` or `is_starred` to `true`.

### 6.3 Realistic Storage & Retention Estimates (~200 items/day ≈ 73k items/year)
- `items` (including `extracted_text` avg ~20–30 KB + `raw_summary`): ~2.0–2.5 GB/year (compressed TOAST in Postgres typically brings this down ~2–3× to ~1.0–1.5 GB/year).
- `research_sources` excerpts (~15% of items): ~0.3–0.5 GB/year.
- `item_enrichments` + `item_embeddings` (768–1024 dim vectors + HNSW index) + `search_vector` GIN index: ~1.5–3.0 GB/year.
- **Total estimated DB footprint**: **~3–6 GB/year** (comfortably negligible on a 128 GB Ryzen host).
- **Operational Retention Cleanup**:
  - `jobs` (`status = 'done'`): pruned after **30 days**.
  - `sync_mutations` & `sync_changes`: pruned after **90 days** (clients detached > 90 days receive `resync_required` and seamlessly run `bootstrap`).
  - `stage_metrics` & `pipeline_runs`: pruned after **180 days** (~15–20 MB total footprint; retains 6 months of per-stage/per-feed/per-model timing history for schedule and model tuning).
  - Historical domain tables (`items`, `item_enrichments`, `item_transcripts`, `research_sources`, `clusters`, `feedback_events`, `llm_config_audit` *(1k)*, `model_ab_trials` & `model_comparison_votes` *(1l)*, `handoff_events` *(Vacation Mode Step 1 — In Design Review)*): retained permanently. *(Rebuildable cached audio files on `audio_cache` follow retention days / 20 GB LRU cap / immediate eviction on expiry with starred immunity and are excluded from backups.)*
