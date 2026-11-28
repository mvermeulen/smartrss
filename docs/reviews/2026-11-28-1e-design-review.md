# Design Review — Milestone `1e` Component Design (Deduplication, Versioned Embeddings & Story Clustering)

- **Date**: 2026-11-28
- **Scope**: [`docs/design/1e-deduplication-and-clustering.md`](../design/1e-deduplication-and-clustering.md) (status `In Design Review`, commit `fe1276d` on branch `milestone/1e`). The review also covers the existing code the design changes or depends on: `worker/stages/extract_content.py`, `worker/stages/poll_feed.py`, `worker/stages/enrich_item.py`, `worker/llm_slot.py`, `jobs/queue.py`, `search/fts.py`, `sync/schemas.py`, `sync/service.py`, `api/routes/items.py`, `api/routes/feeds.py`, and `frontend/src/db/schema.ts` / `types/sync.ts`.
- **Specs checked against**:
  - `requirements.md` (`FR-LLM-03`, `FR-STATE-03`, `FR-STATE-04`, `FR-SYNC-01`, `FR-SYNC-03`, `FR-SYNC-04`, `FR-UI-01`, `FR-UI-02`, `NFR-SEC-03`, `NFR-SYNC-02`, `NFR-LLM-01`, `NFR-OPS-01`, §6 `1e` row, §7 #3);
  - `data-model.md` (§3.1, §3.2, §3.3, §4.5–§4.9, §5.1, §5.2, §6.2);
  - `architecture.md` §4.1;
  - ADRs `0003`, `0004` and `0006`;
  - `development-process.md` §2.4 and §7, and `review-checklist.md`;
  - the `1b`, `1c` and `1d` designs.
- **Reviewer**: Claude Code (Claude Opus 5.5)
- **Finding prefix**: `J` (`J-01`–`J-14`)
- **Status**: `Verified (2026-11-28)` — pass 1: 12 resolved, 2 partial → follow-ups `J-03-F1`, `J-06-F1`; pass 2: both resolved; owner decisions `Q-1`–`Q-6` incorporated; residual risks `RR-J1`–`RR-J3` accepted by owner 2026-11-28 (`RR-J3` with a post-launch calibration check) — project owner marked the `1e` design **`Approved`** on 2026-11-28

## Review outcome

The design is ambitious and mostly well aligned with the existing code. Its strongest parts:

- **Clustering runs before enrichment.** Exact-URL duplicates are found before any LLM call, and `cluster_item` sorts ahead of `enrich_item` at equal priority. This is the right shape for `FR-LLM-03`'s "collapse pre-enrichment" exit criterion.
- **Embeddings are versioned by model.** `item_embeddings` is keyed by `(item_id, model_name)` with an explicit `dimensions` column and an `input_hash`. A model switch never mixes vector spaces, and re-embedding is idempotent.
- **Anti-snowball guard.** `effective_sim = min(sim_best, sim_rep)` plus `MAX_AUTO_CLUSTER_SIZE` and a max span stop A–B–C chaining. Moving an item out of a multi-member cluster moves only that item, never the cluster.
- **Exclusions work in both directions.** The `cluster_exclusions` check covers both "B back into C1" and "a C1 member into B's new cluster".
- **The client side reuses proven machinery.** `split_cluster` is folded into the pure `applyOutboxToItem` overlay, "Mark cluster read" delegates to the existing `scope='items'` bulk read, the Dexie schema already has `clusters` and `items.cluster_id` (verified), and the 48 h replay journal covers both.
- **The security boundary stays narrow.** Embedding endpoints come only from env vars, the adapter keeps `follow_redirects=False` / `trust_env=False`, vectors are validated and normalised, and the borderline prompt reuses the nonce fences.

**Main risks:**

1. **Items can be left `pending` forever, and enrichment can stall entirely** (`J-01`, `J-03`). The "pending inheritor" mechanism keeps an inheritor waiting for its primary's enrichment. Several paths never wake it up: the primary is split out of the cluster, or the primary's job ends through a skip path that doesn't promote. The `1d` backfill then can't rescue it either. Separately, `enrich_item` is only ever chained after `cluster_item` finishes. So an embedding outage, or a default embedding model that was never pulled, holds back enrichment of **every new item**. That is a regression from `1d`.
2. **One borderline item can block all clustering while the chat LLM is down** (`J-04`). The design releases a borderline `cluster_item` without consuming an attempt when `confirm_same_story()` hits a chat outage. The embedding isn't persisted on release, and the same job is first in claim order again. The loop re-embeds and re-releases it forever, and every other `cluster_item` waits behind it.
3. **Items from feeds with `fetch_full_text = false` skip clustering entirely** (`J-02`). `poll_feed` enqueues `enrich_item` for them directly, at two call sites the design doesn't mention.

| Severity | Count | IDs |
| :--- | :--- | :--- |
| Blocker | 0 | — |
| Major | 4 | `J-01`–`J-04` |
| Minor | 7 | `J-05`–`J-11` |
| Nit | 3 | `J-12`–`J-14` |

**Recommendation:** resolve `J-01`–`J-04` in the design text and test matrix before approval. `J-01` has a simpler alternative that removes the `pending` rows entirely (inherit lazily inside `enrich_item(B)`). `J-03` and `J-04` need an explicit "embedding/chat unavailable" degradation rule rather than "hold". Of the Minors, `J-05` (drop HNSW for `1e`) and `J-06` (fix the embedding input template, then calibrate thresholds) are the most worth doing now: both shrink the implementation, and `J-06` changes defaults the owner is being asked to approve in `Q-1`.

### Claims verified vs. inferred

| Claim in design | Result |
| :--- | :--- |
| `pgvector 0.8.7` in `pgvector/pgvector:pg16` | **Verified** on the `db-test` container (PG 16.16, `pg_available_extensions.default_version = 0.8.7`). The compose image tag is unpinned (`pgvector/pgvector:pg16`), so the version can drift on a future pull. |
| HNSW caps: 2000 dims for `vector`, 4000 for `halfvec` | **Verified** for `halfvec`: `CREATE INDEX … USING hnsw ((CAST(e AS halfvec(4096))) halfvec_cosine_ops)` → `ERROR: column cannot have more than 4000 dimensions for hnsw index`; `halfvec(4000)` succeeds. |
| Partial expression HNSW index is used by the similarity query | **Only with literal predicates.** With literal `model_name`/`dimensions` the plan is `Index Scan using ix_h`. With bound parameters under `plan_cache_mode = force_generic_plan` it is `Seq Scan` + `Sort` (`J-05`). |
| `CREATE INDEX CONCURRENTLY IF NOT EXISTS` is safe to call lazily | **Refuted.** A build cancelled by `statement_timeout` leaves `indisvalid = false`. The next `IF NOT EXISTS` call prints `already exists, skipping`, and the invalid index still appears in `pg_indexes` (`J-05`). |
| Exact window scan is "< 5 ms" | **Verified (roughly).** 73,000 random 768-dim rows (one year at 200/day), 599 inside a 72 h window: exact `ORDER BY embedding <=> q LIMIT 10` took 5.8 ms (`J-05`). |
| Default thresholds `0.86` / `0.78` (nomic) and `0.85` / `0.76` (qwen3-embedding) | **Partly refuted** on a small hand-written sample against local Ollama 0.40.18 (`J-06`). |
| Ollama unloads an embedding model with `{"model": m, "input": "", "keep_alive": 0}` | **Verified.** Returns `{"model": …, "embeddings": []}`. `input: []` behaves the same. |
| 4 MiB response cap "comfortably accommodates" 64 × 4096-dim vectors | **Verified but tight.** A real `qwen3-embedding:8b-q8_0` response is ~52 KB per vector, so 64 vectors ≈ 3.3 MB (80 % of the cap). Larger dimensions, which the design accepts up to 16,000, do not fit (`J-12`). |
| `extract_content` is the only place that chains into `enrich_item` | **Refuted.** `poll_feed.py:853` (updated entry) and `poll_feed.py:984` (new entry) enqueue `enrich_item` directly when `fetch_full_text = false` (`J-02`). |
| Frontend needs no Dexie version bump | **Verified.** `db/schema.ts:158` already declares `clusters: "id, max_relevance_tier, last_seen_at"`, and `items` indexes `cluster_id`. |
| `split_cluster` exists as a reserved mutation | **Verified** (`sync/schemas.py:258`). |
| "`clustering:` task prefix" requirement for `nomic-embed-text` | **Inferred** from the upstream model card as I know it. The measured shift in `J-06` shows that the prefix changes scores materially either way. |

---

## 1. Major

### J-01 — The `pending` inheritor mechanism can leave items unenriched forever, and nothing sweeps them up

**Location:** §5.3 Case B (lines 325–328), §5.5 step 3 (line 386), §6.3 `run_enrich_item` update (lines 430–434); `worker/stages/enrich_item.py:190-255` (skip paths), `:499-565` (`mark_enrich_item_failed`), `:568-640` (`backfill_unenriched_items`).

**Problem:** in Case B, `B` gets `ItemEnrichment(is_current=TRUE, status='pending', inherited_from_item_id=A.id)` and no `enrich_item(B)` job. From then on, B depends on some later event on A to either materialise its enrichment or promote it. Several paths never deliver that event:

1. **The primary is split away.** Propagation in `enrich_item(A)` only covers inheritors "still in `A.cluster_id`" (line 327). If the user splits `A` (not `B`) out of the cluster, `A.cluster_id` becomes the new cluster and `B` is no longer covered. The split logic (line 386) only clears pending inheritance on the *split item itself*, never on items that inherit *from* it. `B` stays `pending` forever.
2. **Skip paths other than "read / muted".** `run_enrich_item` completes the job and returns `skipped` in at least two places: item or feed missing (`enrich_item.py:190-211`), and background priority with non-active feed or non-unread item (`:234-255`). There is also the `locked_item is None` path after Step B (`:371-377`). The design says to promote "if `enrich_item(A)` skips", but doesn't enumerate these paths. Today, the skip path at `:234-255` calls `complete_job_with_payload` **without locking any item**. Adding promotion there (lock B1..Bk → enqueue into `jobs`) after the job is completed takes `jobs` before `items`, which is the `C10` inversion `W-03` reproduced.
3. **Dead-letter with `rerun_requested`.** `_maybe_enqueue_dead_letter_rerun` (`llm_slot.py:270-290`) re-enqueues `enrich_item(A)` right after a dead-letter. If promotion has already moved B's waiters to `B1`, there are now two independent enrichments. If it hasn't, it's unclear which hook runs first.
4. **No safety net.** `backfill_unenriched_items` (`enrich_item.py:590-602`) skips any item with an `is_current` row, so a stranded `pending` row is invisible to `smartrss llm backfill`. The design also breaks the `data-model.md` §4.6 invariant this relies on ("awaiting-enrichment items have no `is_current` row in `1d`") without listing it in §12.
5. **The case decision is made before the locks.** §6.3 step 1 checks exact-URL candidates in the short read transaction. The write transaction (step 3) locks A but doesn't say that Case A/B/C is **re-decided** after the lock. If A's enrichment committed in between (only possible today through the reaper or a re-enrich path, because both stages share `LOCK_LLM_SLOT`), Case B inserts a `pending` row for a primary whose job is already `done`.

**Failure scenario:** two feeds post the same article. `A` (feed 1) gets an `enrich_item` job, and `B` (feed 2) gets `pending` from A. The user opens the cluster, decides A's feed copy is a different story, and clicks "Split from cluster" on **A**. `enrich_item(A)` completes into A's new cluster. B's row is outside the propagation filter, B never gets an `enrich_item` job, and `llm backfill` skips it. B shows "pending" in the reader indefinitely.

**Suggested fix (simpler design):** drop `pending` inheritor rows and do the inheritance lazily inside `enrich_item(B)`:

- `cluster_item(B)` always chains `enrich_item(B)` (same priority as A's). Claim order already puts A's earlier job first.
- At the start of `enrich_item(B)`, before any LLM call: if B has an exact-URL primary `A` in the same cluster with a current `completed` enrichment and `not has_distinct_commentary(B, A)`, copy it (`status='inherited'`) and complete the job with no LLM call.
- If `A` still has an active `enrich_item` job, release B's job without an attempt and with `run_after = now() + 60 s`, up to a bounded number of deferrals (for example 10). After that, enrich B itself.
- Otherwise, enrich B normally.

This removes promotion, repointing, the split special case and the inheritor lock set in Step A1. Every B always has a live job until it has a result, so the `1d` backfill and dead-letter machinery keep working unchanged. Keep "re-copy on A's re-enrichment" for rows already `inherited`, which is an update to existing rows rather than a liveness dependency: enqueue `enrich_item(B)` for each, or update them in A's transaction.

**Tests to add:** in `1e-T05`/`1e-T09`, split the **primary** while it is queued, then assert the inheritor ends `inherited` or `completed`. Also exercise each `enrich_item` skip path with a waiting inheritor, and assert "no item has a non-terminal enrichment state without an active job" as a `1e-T15` property.

### J-02 — Items from feeds with `fetch_full_text = false` never reach `cluster_item`

**Location:** §6.1 (lines 394–398); `worker/stages/poll_feed.py:842-865` and `:979-996`.

**Problem:** the design re-chains only `extract_content._set_extraction_status` → `cluster_item`. Two `poll_feed` call sites enqueue `enrich_item` directly when the feed has `fetch_full_text = false`: one for new entries and one for updated entries. Items from those feeds never get a `cluster_id`, are never URL-deduplicated or semantically clustered, and always get their own LLM enrichment. In the grouped UI they appear as standalone rows next to the cluster they belong to. The upgrade backfill (`cluster_id IS NULL`) would pick up the existing ones once, but new ones keep arriving unclustered.

**Failure scenario:** the owner turns off full text for a paywalled news feed (a common reason to use the toggle). Every story that feed shares with other feeds is enriched twice and listed twice, which is exactly what `1e` is meant to prevent.

**Suggested fix:** route both `poll_feed` paths through `cluster_item` with the same payload as `extract_content` (`chain_enrich=True`, `is_backfill` preserved), and state in §6.1 that `cluster_item` is the **only** stage that chains into `enrich_item` for new or updated content. Check the remaining direct enqueuers (`api/routes/items.py:88` re-enrich, `api/routes/feeds.py:362` feed re-enrich, `enrich_item.py:629` backfill, `llm_slot.py:279` dead-letter rerun) and say explicitly that they bypass clustering by design. **Test:** a `fetch_full_text=false` feed in `1e-T05`(a) and (f).

### J-03 — An embedding outage, or an embedding model that was never pulled, stops enrichment of every new item

**Location:** §2.1 (`LLM_EMBED_MODEL` default `nomic-embed-text:latest`, line 56), §6.1 (enrich is chained only from `cluster_item`, line 397), §6.2 (line 412), §11 `Q-2` (line 599).

**Problem:** with embeddings configured, `cluster_item` obeys `embed_breaker`, and a `404` or an outage releases it without an attempt ("hold"). `enrich_item` is enqueued **only** when `cluster_item` finishes, or when it dead-letters. A held `cluster_item` does neither, so no new item reaches `enrich_item`. The design's claim that an embedding failure "must never stall `enrich_item`" holds only for items that were *already* clustered.

The default makes this the expected upgrade path rather than an edge case. `LLM_EMBED_MODEL` defaults to `nomic-embed-text:latest` in `Settings`, not just in `.env.example`, so a `1d` user who upgrades without running `ollama pull nomic-embed-text` gets `model_missing`. `scripts/setup-server.sh` doesn't pull host-native models. A dedicated `llama-server --embedding` that is down has the same effect.

**Failure scenario:** the owner upgrades from `1d` to `1e` and runs `make setup`. Feeds keep polling, and items appear unenriched (still within `NFR-SYNC-02`). No item gets a TL;DR or tier until someone notices the System Health card. In `1d` the same setup enriched everything.

**Suggested fix:** make degradation explicit and recommend the `Q-2` alternative, scoped more narrowly. When the embedding capability is unavailable (breaker open or `model_missing`), `cluster_item` still runs exact-URL dedup, chains `enrich_item`, and records `semantic_pending = true` in the job payload or on the item. A later `smartrss cluster backfill --semantic-pending` (or the half-open recovery) re-clusters those items. Embedding health stays visible in System Health. Optionally, have `setup-server.sh` probe the embedding model and print the `ollama pull` hint. **Test:** extend `1e-T07`(c) to assert that *new* items arriving during an embedding outage are still enriched, and are semantically clustered after recovery.

### J-04 — A borderline item during a chat outage spins the LLM slot and blocks all clustering behind it

**Location:** §4.3 failure policy (line 254), §6.2 (lines 410–419); `worker/llm_slot.py:544-636` (single loop, one breaker gate at step 1, one `gate.allow_any`, one `claim_next_job(job_types=LLM_JOB_TYPES)`).

**Problem:** the design asks for two independent breakers and per-stage gates but doesn't say how the single daemon loop uses them. Today the loop checks one breaker, then one gate, and claims any job in `LLM_JOB_TYPES`. Two concrete consequences:

1. **Head-of-line spin.** If `confirm_same_story()` hits a chat outage, `cluster_item` is released without an attempt and `chat_breaker` opens. The design still allows `cluster_item` while the chat breaker is open, which it has to, to honour "a chat outage must never prevent exact-URL or non-borderline clustering". The released job keeps its `priority`/`run_after`/`id`, so it is first in `claim_next_job` order again. The embedding was computed but only persisted in the write transaction, which didn't happen. The next cycle re-embeds the same item, hits the borderline band again, and releases again. That repeats every cycle, and every other queued `cluster_item` waits behind it. The loop can't know a job is borderline before embedding it, so it can't skip it either.
2. **Unspecified claim filtering.** With the chat breaker open, the loop must not claim `enrich_item`. With the embed breaker open, it must not claim embedding-mode `cluster_item`. The design doesn't say that `job_types` (and `max_priority`) are computed per cycle from both breakers and both gates. It also doesn't say how the single probe step (`check_llm_health`) becomes two probes. Without that, either one breaker blocks both stages, which contradicts §6.2, or a claimed job of the blocked type has to be released, which risks the same spin.

**Suggested fix:**

- Persist the embedding (and `input_hash`) in a short transaction as soon as `embed()` succeeds, before any borderline confirmation, so a retry never re-embeds.
- When the chat capability is unavailable, decide a borderline candidate conservatively. Either treat it as "no match" and mark the item `borderline_recheck` for a later pass, or requeue **only that job** with `run_after = now() + backoff`, so it leaves the head of the queue.
- Specify the per-cycle computation: `allowed = {cluster_item if cluster gate ∧ (URL-only ∨ embed breaker closed)} ∪ {enrich_item if enrich gate ∧ chat breaker closed}`, passed to `claim_next_job`, with each breaker probed independently.

**Test:** in `1e-T07`, put a chat outage on a borderline pair with 3 more queued `cluster_item` jobs. Assert the other 3 complete, the borderline job doesn't run `embed()` more than once, and nothing spins (bounded number of claims).

---

## 2. Minor

### J-05 — The dynamic partial HNSW index adds fragile machinery for no benefit at the target scale (verified)

**Location:** §3.2 (lines 137–157), §4.4, §7.2 `system/health` (`hnsw_index_present`), §10.2 `1e-T06`(e)/(f).

**Problem:** all clustering queries filter to a 72 h window (default; max 720 h), which is about 600 rows at 200 items/day. I measured the exact cosine scan on 73,000 random 768-dim rows with 599 in the window at **5.8 ms**. The HNSW path brings several verified hazards for that saving:

- **The planner can't prove a partial-index predicate from bound parameters.** With `$1`/`$2` and a generic plan, the plan is `Seq Scan` + `Sort`. psycopg 3 server-side prepares after 5 executions, and whether PostgreSQL then keeps custom plans is a cost heuristic.
- **`CREATE INDEX CONCURRENTLY IF NOT EXISTS` never repairs an interrupted build.** I cancelled a build with `statement_timeout`: `indisvalid = false`, the next call printed `already exists, skipping`, and the index is still listed in `pg_indexes`. System Health would report `hnsw_index_present = true` for an index that's never used.
- **CIC blocks the LLM slot.** It waits for every transaction holding an older snapshot (for example a paginated `REPEATABLE READ` bootstrap) while the worker holds `LOCK_LLM_SLOT`.
- **Extra scope for little gain:** `iterative_scan = 'relaxed_order'` can return rows slightly out of distance order, which needs a re-sort. On top of that come the advisory lock, the 32-entry process cache, dynamic DDL naming, discovery in `downgrade()`, and two test cases.

**Suggested fix:** use the exact, window-scoped scan for **all** dimensions in `1e`, driven by `items.fetched_at`, which is already indexed. Defer HNSW to Phase 3 semantic archive search, where it is actually needed; the versioned table already supports adding it later. If HNSW is kept, check `indisvalid` and `DROP INDEX CONCURRENTLY` + recreate when invalid, inline `model_name`/`dimensions` as literals via `psycopg.sql` in the query as well as the DDL, and report `hnsw_index_valid` rather than mere presence.

### J-06 — Embedding input template and default thresholds are unspecified or uncalibrated (measured)

**Location:** §5.1 (line 274), §5.4 step 1 (lines 336–342), §11 `Q-1`, `1e-T16`.

**Problem:** I embedded 3 same-story, 3 same-topic/different-story and 2 unrelated hand-written news pairs on local Ollama 0.40.18:

| Model / input | Same story | Same topic, different story | Unrelated |
| :--- | :--- | :--- | :--- |
| `nomic-embed-text:latest`, no prefix | 0.939, 0.802, 0.888 | 0.625, 0.710, 0.623 | 0.398, 0.371 |
| `nomic-embed-text:latest`, `clustering: ` prefix | 0.966, 0.877, 0.929 | 0.739, **0.799**, 0.750 | 0.594, 0.574 |
| `qwen3-embedding:8b-q8_0`, no prefix | 0.917, **0.714**, 0.800 | 0.471, 0.513, 0.557 | 0.193, 0.138 |

- With the qwen3 defaults (`0.85` / `0.76`), the Fed pair (0.714) is never considered and the earthquake pair (0.800) needs the LLM. Same-story recall is poor.
- `nomic-embed-text` is trained with task prefixes. Adding `clustering: ` lifts every score by 0.03–0.2, and puts the Fed/ECB "different story" pair (0.799) into the borderline band. The thresholds are therefore meaningless until the input template is fixed.
- The sample is tiny and not a calibration. It is enough to show the defaults weren't derived from data.

**Suggested fix:** make the per-model input template (prefix or instruction) part of the contract. Make it part of `input_kind`, and therefore of `input_hash`, so a template change triggers re-embedding. Run `1e-T16` on a curated set of at least ~50 pairs **before** the owner approves `Q-1` and the defaults, and record the observed distributions in the design. Pick the qwen3 thresholds from data or drop that built-in entry.

### J-07 — Inheritance overwrites an item's own completed enrichment during backfill or re-clustering

**Location:** §5.3 (line 318: the eligibility check looks only at `B.state` and `feed.status`), §6.4 `cluster backfill`, `--recluster`.

**Problem:** `smartrss cluster backfill` (wired into `setup-server.sh`) runs `cluster_item` over the working set, which after a `1d` upgrade is mostly already enriched. For an unread `B` with its own `completed` enrichment that exact-URL-matches `A`:

- in Case A, B's own result is flipped `is_current = FALSE` and replaced by a copy of A's;
- in Case B, it is replaced by a `pending` row, so the reader shows an enriched item regressing to "pending".

`--recluster` after a model switch does the same.

**Suggested fix:** only inherit when B has no current `completed` row, or skip inheritance for `chain_enrich = False` / backfill jobs. With the `J-01` alternative this falls out naturally, because inheritance only happens inside `enrich_item(B)`. **Test:** in `1e-T11`, a backfill over an already-enriched duplicate pair leaves both enrichments unchanged.

### J-08 — Several readers still treat only `completed` as enriched (`D7` class)

**Location:** §5.3 step 4 (line 332), §8.2.

**Problem:** the design lists `poll_feed`, `extract_content` and `reindex_all_items`. A grep for `status == "completed"` finds more:

- `search/fts.py:393` — server search filters `depth=` / `min_tier=` silently exclude every inherited item.
- `worker/stages/enrich_item.py:527` — `mark_enrich_item_failed` preserves only `completed`. If the user clicks re-enrich on an inherited item and the LLM then fails permanently, the inherited enrichment is replaced by a `failed` current row.
- `enrich_item.py:328` — the readiness-lag check. Inherited items never record `readiness_lag_ms`, so readiness metrics undercount exactly the items `1e` speeds up.

**Suggested fix:** replace the list in §5.3 step 4 with "every reader of `ItemEnrichment.status`", name the three above, and add a static test that fails on new bare `== "completed"` comparisons against enrichment status outside an allow-list. **Test:** in `1e-T05`(g), add the search filter and the failed re-enrich of an inherited item.

### J-09 — One cluster row per item roughly doubles sync traffic, and bootstrap page 1 carries all working-set clusters unpaginated

**Location:** §3.1 (lines 115–117), §7.1 step 3 (lines 460–472); `sync/service.py:261-265` (items are paginated by `limit`).

**Problem:** every processed item creates a singleton cluster, about 73k rows a year. Each one is a synced entity, so each ingest emits an `item` + `cluster` upsert, and each enrichment emits another `cluster` upsert, because the tier and representative change. Bootstrap page 1 returns every working-set cluster in one response. At the default 30-day expiry that is roughly 6–9k rows, plus one per starred item forever, while items are carefully paginated. The rationale (exclusions stay valid after a 2 → 1+1 split) doesn't need singleton rows: after the split, `B` stays in `C1` (count 1) and `A` gets a new cluster, or `cluster_id = NULL`, with exclusion `(A, C1)`.

**Suggested fix:** either (a) page clusters with the items that reference them (send the clusters for each item page), or (b) sync only clusters with `item_count >= 2`. In (b) the client treats a missing cluster as standalone, and the server emits `cluster` `delete` when a cluster drops to 1. Option (b) also keeps Dexie small. Whichever is chosen, update `data-model.md` §5.1 / §6.2. **Test:** in `1e-T10`, bootstrap a working set of more than `limit` items in multiple clusters, with page sizes bounded.

### J-10 — The lock-order test targets an interleaving production can't produce, and misses the ones it can

**Location:** §3.5 (lines 196–201), §10.2 `1e-T08b` (line 580).

**Problem:** `cluster_item` and `enrich_item` both run under `LOCK_LLM_SLOT`, concurrency `1` across the daemon and `run-once`, so their write transactions never overlap. `1e-T08b`'s headline case ("proven to deadlock if `enrich_item` locks `clusters` after `jobs`") is therefore only reachable by bypassing the slot. The writers that *do* run concurrently with slot jobs are:

- `sync/push` (`split_cluster`, state changes that emit cluster upserts) against `enrich_item(A)` propagation and the `cluster_item` write;
- `extract_content` / `poll_feed` (I/O pool) re-enqueueing `cluster_item(X)` via `enqueue_or_mark_rerun` while `cluster_item(X)` is running;
- the reaper and dead-letter hooks (`mark_cluster_item_failed`, `mark_enrich_item_failed` + promotion) running in fresh transactions.

The promotion-in-skip-path ordering (`J-01` item 2) is one of these.

**Suggested fix:** rewrite `1e-T08b` around those real pairs, using barriers between lock acquisitions and `max_attempts=1` (`T6`). Keep the slot-bypassing test only as an extra.

### J-11 — Design deviations from `data-model.md` / `architecture.md` are missing from the §12 sync plan

**Location:** §12 (lines 605–614).

**Problem:** the design changes approved specs in ways §12 doesn't list:

- **Merging.** `data-model.md` §4.8 says "Merging cluster B into A reassigns B's items to A". The design never merges multi-member clusters, only single items (§5.5 step 2). That is the right call for anti-snowball, but two clusters of the same story that formed separately (for example during an embedding outage) are never consolidated.
- **`pending` current rows** contradict §4.6 ("awaiting-enrichment items have no `is_current` row"); see `J-01`.
- **`cluster_exclusions`** isn't in the §4.8 entity list, and the `1g` `feedback_events` audit is deferred.
- **Pipeline wording.** `architecture.md` §4.1 says that inheritance applies to "an already-enriched item". The design extends it to in-flight primaries.

**Suggested fix:** list each item in §12 with the target section. State the "no multi-member merge" rule as a decision, and either add a re-cluster consolidation pass to `smartrss cluster backfill` or accept the limitation explicitly.

---

## 3. Nit

### J-12 — The embedding response cap doesn't scale with batch size or dimensions, and overflow is classified as item-specific

**Location:** §2.2 (line 73), §2.1 `LLM_EMBED_BATCH_SIZE`, §4.2 step 1 (`dim <= 16000`), §6.2 Class 2.

The measured ~52 KB per 4096-dim vector means `64 × 8192` dims ≈ 6.7 MB and `64 × 16000` ≈ 13 MB, both over the 4 MiB cap. An oversized **batch** in `re-embed` is a configuration problem (`L8`), not a property of one item. Derive the cap from `batch × dims × ~13 bytes`, or cap accepted dimensions at 4096 in `1e`, and treat a batch overflow as a config error that halves the batch.

### J-13 — No check that stored vectors match `dimensions`

**Location:** §3.2 DDL (lines 121–130).

The column is untyped `VECTOR`, so a row whose `embedding` length disagrees with `dimensions` is accepted. Add `CHECK (vector_dims(embedding) = dimensions)`. It's cheap, and it guarantees the casts in any future partial index never fail on a bad row.

### J-14 — Merge decisions aren't recorded anywhere

**Location:** §5.4 (`match_reason`), §4.3 (`reason`).

`match_reason`, the similarity, and the borderline `reason` are computed but have no column or metric. Without them the owner can't audit a bad merge or tune thresholds from production data. Store `cluster_match_reason`, `cluster_match_similarity` and `cluster_matched_at` on `items` (server-only), or in `stage_metrics`, and surface them in the Story Cluster panel or System Health.

---

## Owner questions

| ID | Question | Reviewer view |
| :--- | :--- | :--- |
| `Q-1` | Default embedding model | `nomic-embed-text:latest` looks reasonable (small, fast, and on this small sample it separated better than the defaults assumed), but decide it **after** `J-06` fixes the input template and `1e-T16` records real distributions. |
| `Q-2` | Behaviour on embedding `404` / outage | Prefer the alternative, refined as in `J-03`: degrade to exact-URL dedup, keep enriching, and re-cluster semantically on recovery. "Hold" stalls all new enrichment. |
| `Q-3` | Borderline LLM confirmation default | Enabled is fine, provided `J-04` is fixed. Otherwise a chat outage turns every borderline item into a slot spin. |
| `Q-4` | Upgrade backfill scope | The working set is fine, provided `J-07` is fixed so backfill never overwrites existing enrichments. |
| `Q-5` *(new)* | Singleton clusters on the wire (`J-09`) | Recommend syncing only clusters with `item_count >= 2`. |
| `Q-6` *(new)* | HNSW in `1e` (`J-05`) | Recommend deferring HNSW to Phase 3 and using exact window scans in `1e`. |

### Owner decisions (2026-11-28)

The project owner answered all six questions. The implementer folds these into the design together with the `J-` findings:

- **`Q-1` — Default embedding model:** `nomic-embed-text:latest`. The input template (task prefix) is fixed first (`J-06`), and `1e-T16` records real similarity distributions, from which the default thresholds are set, before implementation. Record the decision in `requirements.md` §7 #3.
- **`Q-2` — Embedding `404` / outage:** **degrade and keep enriching.** `cluster_item` still runs exact-URL dedup and chains `enrich_item`, flags the item for semantic re-clustering, and the item is re-clustered once embeddings recover. The problem stays visible in System Health (`J-03`). The draft's "hold" behaviour is dropped.
- **`Q-3` — Borderline LLM confirmation:** **enabled by default** (`cluster_borderline_llm_enabled = TRUE`), toggleable in Settings, with the `J-04` chat-outage handling fixed.
- **`Q-4` — Upgrade backfill scope:** **working set** (unread + starred + read in the last 14 days), wired into `setup-server.sh`. Backfill must never overwrite an item's existing enrichment (`J-07`).
- **`Q-5` — Singleton clusters on the wire:** **sync only clusters with `item_count >= 2`.** The client treats a missing cluster as a standalone item. The server emits a `cluster` `delete` when a cluster drops to one member, and an `upsert` when it reaches two. Bootstrap only carries multi-item clusters (`J-09`). Update `data-model.md` §5.1 / §6.2.
- **`Q-6` — HNSW in `1e`:** **deferred to Phase 3** (semantic archive search). `1e` uses exact, window-scoped cosine scans for every model and dimension. This removes `ensure_embedding_hnsw_index`, `LOCK_EMBED_INDEX`, the dynamic DDL and its `downgrade()` discovery, `hnsw_index_present` from System Health, and `1e-T06`(e) (`J-05`).

---

## Resolutions (2026-11-28)

All 14 findings (`J-01`–`J-14`) and all 6 owner decisions (`Q-1`–`Q-6`) have been addressed in [`docs/design/1e-deduplication-and-clustering.md`](../design/1e-deduplication-and-clustering.md) and [`docs/requirements.md`](../requirements.md) §7 #3 (doc-only design commit; no application code modified).

### Major Findings
- **`J-01`** — **Fixed.** Dropped `status = 'pending'` inheritor rows, promotion, repointing, and split special-casing completely; moved exact-URL inheritance to a **lazy pre-LLM check inside `run_enrich_item(B)`** (§5.3, §6.3). `cluster_item` now always chains `enrich_item(B)` so every awaiting item has a live job and preserves `1d`'s invariant (*"awaiting-enrichment items have no `is_current` row"*). Under lock in Step 4, `run_enrich_item(B)` re-verifies that `A` and `B` remain in the same cluster and `A` still has `status = 'completed'`; if `A` has an active `enrich_item` job, `B` defers cleanly via fenced `defer_job_for_inheritance` (capped at `MAX_INHERIT_DEFERRALS = 10` × 60s, applying `W-02-F1` priority carry-over & rerun-flag stripping) so primary splits, skips, or dead-letters can never strand `B`. Primary re-enrichment refreshes already-`inherited` peers only (no liveness dependency). Tests updated in `1e-T05`(c), `1e-T09`(e), and `1e-T15` (property: no item has a non-terminal enrichment state without an active job).
- **`J-02`** — **Fixed.** Updated §6.1 to route **both** `poll_feed.py` `fetch_full_text = false` paths (`:853` updated entries and `:984` new entries, covering both `active` `unread` and `muted` `read` items) through `cluster_item` (`chain_enrich = True`), making `cluster_item` the sole ingestion-pipeline stage that chains into `enrich_item`. Explicitly enumerated the 4 non-ingestion direct `enrich_item` enqueuers (`items.py:88`, `feeds.py:362`, `enrich_item.py:629`, `llm_slot.py:279`) that bypass clustering by design. Test added in `1e-T05`(a) and (f).
- **`J-03`** *(+ Owner Decision **`Q-2`**)* — **Fixed.** Removed the "hold" behavior on embedding outages / `404 model_missing` (§2.1, §3.3, §6.2, §6.3, §6.4). On embedding outage or `model_missing`, `cluster_item` still performs exact-URL deduplication, records the outage on `embed_breaker` + worker-owned `app_settings.embed_unavailable_since`/`embed_last_error`, sets internal server-only `items.semantic_cluster_pending = TRUE`, and **immediately chains `enrich_item`** (`outcome = "degraded_url_only"`). On `embed_breaker` half-open recovery (and via `smartrss cluster backfill --semantic-pending`), pending items are automatically re-clustered semantically. `scripts/setup-server.sh` runs non-fatal `smartrss llm health` and prints an `ollama pull nomic-embed-text` hint when missing (§6.4, §12). Test updated in `1e-T07`(c).
- **`J-04`** *(+ Owner Decision **`Q-3`**)* — **Fixed.** Three-part resolution (§4.3, §6.2, §6.3): (1) persist `item_embeddings` immediately in a short standalone transaction right after `embed()` succeeds (before any borderline call) so a retry/re-cluster never re-embeds; (2) when `chat_breaker.is_open` or `confirm_same_story()` hits a Class-1 chat outage, record on `chat_breaker`, conservatively decline the merge, set `items.semantic_cluster_pending = TRUE`, chain `enrich_item`, and complete `cluster_item` (`outcome = "borderline_deferred"`) — zero head-of-line spin, zero blocked clustering; (3) explicitly specified the per-cycle dual-breaker probe and per-type SQL `job_type_max_priorities` claim-filtering algorithm in `worker/llm_slot.py`, plus semantic recovery enqueue when `chat_breaker` closes on trial success. Test added in `1e-T07`(d).

### Minor Findings
- **`J-05`** *(+ Owner Decision **`Q-6`**)* — **Fixed.** Deferred dynamic partial HNSW indexes to Phase 3 semantic archive search (§1, §3.2, §5.4, §7.2, §11, §12). Removed `ensure_embedding_hnsw_index`, `LOCK_EMBED_INDEX`, the 32-entry process cache, `CREATE INDEX CONCURRENTLY`, `hnsw.iterative_scan`, `downgrade()` dynamic index discovery, `hnsw_index_present`, and `1e-T06`(e). All `1e` semantic clustering uses exact window-scoped cosine scans driven by `ix_items_fetched_at_clustered` for all models/dimensions.
- **`J-06`** *(+ Owner Decision **`Q-1`**)* — **Fixed.** Defined the versioned per-model input template contract (`resolve_embedding_template()` returning `EmbeddingTemplate(input_kind, prefix)` baked into `input_hash` so template changes trigger re-embedding, §5.1): `nomic-embed-text*` → `nomic_clustering_v1` (`"clustering: "`), `qwen3-embedding*` → `qwen3_story_v1` (`"Instruct: Identify news articles covering the same underlying event, release, or paper\nQuery: "`), generic → `plain_v1` (`""`). Executed a 60-pair empirical calibration (20 `same_story`, 20 `same_topic_diff`, 20 `unrelated`) on local Ollama `0.40.18` (AMD Ryzen AI Max+ PRO 495, provisional pending 395 re-run) and recorded full distributions and empirically derived defaults in §5.4: `nomic-embed-text:latest` `(0.81, 0.88)` (warm latency `8.6 ms` avg; `same_story` `0.890..0.964`, `same_topic_diff` `0.652..0.824`, `unrelated` `0.496..0.610` → `20/20` auto, `0/40` auto-FP, `3/40` borderline LLM) and `qwen3-embedding:8b-q8_0` `(0.65, 0.78)` (warm latency `98.2 ms` avg; `same_story` `0.758..0.933`, `same_topic_diff` `0.233..0.541`, `unrelated` `0.108..0.275` → `19/20` auto, `1/20` borderline, `0/40` FP). Recorded `Q-1` in [`docs/requirements.md`](../requirements.md) §7 #3.
- **`J-07`** *(+ Owner Decision **`Q-4`**)* — **Fixed.** Because `cluster_item` never writes `item_enrichments` (`J-01`) and `smartrss cluster backfill` / `--recluster` run with `chain_enrich = False` (and lazy inheritance in `enrich_item` skips items that already have a current `completed` row), backfill and re-clustering can never overwrite existing enrichments (§5.3, §6.4). Test added in `1e-T11`.
- **`J-08`** — **Fixed.** Defined shared `ENRICHED_STATUSES = ("completed", "inherited")` and explicitly audited every backend & frontend reader (§5.3, §8.2), specifically naming `search/fts.py:393` (`depth`/`min_tier` filters), `enrich_item.py:527` (`mark_enrich_item_failed` preserving inherited rows), and `enrich_item.py:328` (`readiness_lag_ms` recorded on first non-backfill inherited enrichment). Added a static guard test in `1e-T01` (failing on bare `ItemEnrichment.status == "completed"` outside an explicit allow-list) and integration coverage in `1e-T05`(g).
- **`J-09`** *(+ Owner Decision **`Q-5`**)* — **Fixed.** Switched sync wire representation to **multi-item clusters (`item_count >= 2 AND deleted_at IS NULL`) only** (§3.1, §3.4, §5.5, §7.1, §8.2). Singleton creation/updates emit zero `cluster` sync events; `1 → 2` emits `cluster` `upsert`; `2 → 1` or soft-delete emits `cluster` `delete`; `bootstrap` Page 1 returns only multi-item working-set clusters; `SyncLogWriter` enforces transition-aware `Cluster` checks; clients treat absent clusters as standalone items. Added bounded pagination & tombstone test in `1e-T10`, and added `data-model.md` §5.1 / §6.2 sync to §12.
- **`J-10`** — **Fixed.** Rewrote `1e-T08b` around the 3 **real concurrent production writer pairs** with barriers and `max_attempts=1`: (1) `sync/push(split_cluster + archive-restore)` vs. `enrich_item` and vs. `cluster_item` write tx; (2) I/O pool `extract_content`/`poll_feed` `enqueue_or_mark_rerun("cluster_item")` vs. `cluster_item` write tx; (3) reaper/dead-letter hooks (`mark_cluster_item_failed`, `mark_enrich_item_failed`) vs. `sync/push(split_cluster)` and `extract_content`. Direct `cluster_item` vs. `enrich_item` order assertion kept only as secondary defense-in-depth.
- **`J-11`** — **Fixed.** Expanded §12 with explicit section-by-section doc sync targets for `docs/data-model.md` (§4.5, §4.6, §4.7, §4.8, §4.9, §5.1, §6.2), `docs/architecture.md` (§4.1), and `docs/requirements.md` (§7 #3), and documented the anti-snowball single-item move / no multi-member merge rule as an explicit design decision in §5.5 #2.

### Nits
- **`J-12`** — **Fixed.** Capped `1e` embedding dimensions at `4096` (`CHECK (dimensions > 0 AND dimensions <= 4096)`), scaled streaming byte limit dynamically with batch size (`compute_embed_max_bytes(batch_len) = min(16 MiB, max(1 MiB, batch_len * 96_000))`), and classified `re-embed` batch `LLMResponseTooLargeError` (`batch_size > 1`) as a config error (`L8`) that automatically halves the batch size down to `1` (§2.2, §4.2, §6.4, `1e-T01`, `1e-T03`, `1e-T11`).
- **`J-13`** — **Fixed.** Added `CONSTRAINT ck_item_embeddings_dims_match CHECK (vector_dims(embedding) = dimensions)` to `item_embeddings` DDL in §3.2 and verified in `1e-T04`.
- **`J-14`** — **Fixed.** Added server-only merge provenance columns on `items` (`cluster_match_reason`, `cluster_match_similarity`, `cluster_matched_at`), exposed `cluster_match_reason` + `cluster_match_similarity` on `GET /api/v1/clusters/{cluster_id}`, and logged borderline LLM `reason` in worker structured logs (§3.3, §4.3, §5.4, §6.3, §7.2, `1e-T06`, `1e-T10`).

### Owner Decisions Incorporated
- `Q-1`–`Q-6` recorded in [`1e-deduplication-and-clustering.md`](../design/1e-deduplication-and-clustering.md) §11 (and `Q-1` recorded in [`docs/requirements.md`](../requirements.md) §7 #3).
- `make check`: n/a (doc-only design revision; zero application code touched).

## Verification pass (2026-11-28)

- **Verifier**: Claude Code (Claude Opus 5.5), fresh session against `8cb0a02` (`docs(1e): address design review findings J-01..J-14 and owner decisions Q-1..Q-6`).
- **Scope**: design-only resolution (no application code changed), so no revert-the-fix checks apply. Each resolution was read against the revised design text and the existing code it changes. The new claims were re-measured where that was cheap.
- **`make check`**: exit `0`. Backend: 263 passed, 1 deselected, total coverage 92.67%. Second backend suite: 32 passed, 94.87%. Frontend: 67 passed, all `CRITICAL_90` / core-80 gates `OK`. Identical to the `1d` approval baseline, as expected for a docs-only change.

### Re-checks run in this pass

| Claim in the revised design | Result |
| :--- | :--- |
| `CHECK (vector_dims(embedding) = dimensions)` works on an untyped `vector` column (`J-13`) | **Verified** on PG 16.16 / `pgvector 0.8.7` (scratch DB, dropped afterwards): `(3, '[1,2,3]')` accepted, `(4, '[1,2,3]')` rejected with `violates check constraint`. |
| Calibrated templates/thresholds separate same-story from same-topic pairs (`J-06`) | **Consistent** on the reviewer's independent 8-pair sample (local Ollama 0.40.18). `nomic-embed-text` + `clustering: ` with `(0.81, 0.88)`: same-story 0.966 / 0.877 / 0.929 → 2 auto + 1 borderline LLM; same-topic 0.739 / 0.799 / 0.750 → no match. `qwen3-embedding:8b-q8_0` + `qwen3_story_v1` with `(0.65, 0.78)`: same-story 0.898 / 0.799 / 0.821 → all auto; same-topic 0.433 / 0.504 / 0.525 → no match. |
| The 60-pair calibration corpus behind §5.4 can be re-run by `1e-T16` | **Not found.** There is no corpus or raw-score file in the repository (`J-06-F1`). |
| No HNSW machinery remains (`J-05`) | **Verified.** The only `hnsw` mentions in the design are the Phase 3 deferral notes (§1, §3.2, §7.2, §11, §12). |
| All `poll_feed` `fetch_full_text = false` paths route through `cluster_item` (`J-02`) | **Verified** against `poll_feed.py:842-865` and `:979-996`. Both sites are named in §6.1, and the four intentional direct `enrich_item` enqueuers match the code (`items.py:88`, `feeds.py:362`, `enrich_item.py:629`, `llm_slot.py:279`). |

### Verdicts

| Finding | Severity | Verdict | Evidence |
| :--- | :--- | :--- | :--- |
| `J-01` | Major | ✅ resolved | §5.3 drops `pending` rows. `cluster_item` always chains `enrich_item(B)`, and inheritance is decided lazily in `enrich_item(B)`, re-verified under the `{A, B}` + cluster locks. Case 2 defers through a fenced requeue with no attempt consumed, bounded at 10 × 60 s. A primary that is split, skipped or dead-lettered no longer qualifies on wake-up. The `1d` "no `is_current` row while awaiting" invariant is restored (§3.3), so `llm backfill` can see such items again. `1e-T05`(c), `1e-T09`(e) and the `1e-T15` property cover it. Residual behaviour, not a defect: if A's job sits at backfill priority 90 behind a long queue, B enriches itself after ~10 min, costing one duplicate LLM call. |
| `J-02` | Major | ✅ resolved | §6.1 makes `cluster_item` the sole ingestion-path chainer and enumerates both `poll_feed` sites plus the four intentional bypasses. Tested in `1e-T05`(a)/(f). |
| `J-03` | Major | ⚠️ partially resolved | Keep-enriching degradation is specified correctly (§6.2 step 2, §6.3 step 2). The "re-cluster once embeddings recover" half of `Q-2` is not reliable → `J-03-F1`. |
| `J-04` | Major | ✅ resolved | The embedding is persisted before any borderline call (§6.3 step 2). A chat outage declines conservatively, completes the job and chains enrich (§4.3, §6.3). Per-type claim filtering means a closed stage is never claimed (§6.2 step 3). `1e-T07`(d) asserts `embed()` runs once and the 3 other jobs complete. Recovery of the deferred borderline items shares the `J-03-F1` gap. |
| `J-05` | Minor | ✅ resolved | HNSW is deferred (§3.2), and an exact scan over the `ix_items_fetched_at_clustered` window replaces it. All DDL, cache, lock and health-indicator pieces are removed. |
| `J-06` | Minor | ⚠️ partially resolved | The template contract is part of `input_kind` / `input_hash` (§5.1), and the calibrated thresholds are consistent with the reviewer's spot check. The corpus isn't committed → `J-06-F1`. |
| `J-07` | Minor | ✅ resolved | `cluster_item` never writes `item_enrichments`. Lazy inheritance skips items that already have a current `completed` row. `1e-T11` covers the already-enriched duplicate pair. |
| `J-08` | Minor | ✅ resolved | `ENRICHED_STATUSES` is defined. All three named readers (`fts.py:393`, `enrich_item.py:527`, `:328`) are listed, a static guard is added in `1e-T01`, and integration coverage is in `1e-T05`(g). |
| `J-09` | Minor | ✅ resolved | Wire sync is `item_count >= 2` only, with explicit `1 → 2` upsert and `2 → 1` / soft-delete tombstones (§3.1, §5.5, §7.1). There is a transition-aware `SyncLogWriter` guard (§3.4), pull emits `delete` for `item_count < 2`, and the client treats an absent cluster as a standalone item (§8.2). `1e-T04`/`T10`/`T12`/`T15` cover it. |
| `J-10` | Minor | ✅ resolved | `1e-T08b` is rewritten around the three real concurrent writer pairs, with barriers and `max_attempts=1`. |
| `J-11` | Minor | ✅ resolved | §12 lists the `data-model.md` §4.5–§4.9 / §5.1 / §6.2, `architecture.md` §4.1 and `requirements.md` §7 #3 targets. The no-multi-member-merge rule is stated as a decision, and outage-fragmented singletons are consolidated through the recovery pass (§5.5 #2). |
| `J-12` | Nit | ✅ resolved | Dimensions capped at 4096. `compute_embed_max_bytes` scales with the batch (64 × 96 KB ≈ 6.1 MB against ~3.3 MB measured at 4096 dims). A batch overflow halves the batch size (`L8`). |
| `J-13` | Nit | ✅ resolved | `ck_item_embeddings_dims_match` is added; the constraint was verified on PG16 in this pass. |
| `J-14` | Nit | ✅ resolved | Server-only `cluster_match_reason` / `_similarity` / `_matched_at` on `items`, exposed on `GET /api/v1/clusters/{id}`. The borderline `reason` is logged. |
| `Q-1`–`Q-6` | Owner | ✅ incorporated | §11 table. `Q-1` is recorded in `requirements.md` §7 #3. |

**Counts:** 12 resolved, 2 partially resolved (`J-03`, `J-06`), 0 not resolved.

### Follow-ups

#### `J-03-F1` (Minor) — Semantic re-clustering after an outage is capped at 50 items and never happens in cron mode

**Location:** §6.2 steps 1 and 4 (`_enqueue_semantic_recovery_batch(session_factory, limit=50)`), §6.2 step 5 (`run-once`), §6.4 `--semantic-pending`.

**Problem:** recovery is triggered only on a breaker *state transition* inside the daemon loop: `embed_breaker` half-open after a healthy probe, or `chat_breaker` `half_open → closed`. Each transition enqueues at most 50 items. Two consequences:

- **Long outages lose most of their recovery.** After a day with the embedding model unpulled (~200 items), only 50 are ever re-clustered automatically. The rest stay `semantic_cluster_pending = TRUE` until someone runs `smartrss cluster backfill --semantic-pending` by hand.
- **Cron mode never recovers.** Breakers are process-local. With `WORKER_MODE=cron`, `run-once` trips the breaker in one run and exits. The next run starts with a closed breaker, so no transition ever happens and nothing is enqueued.

The same applies to borderline items deferred during a chat outage (`J-04`). This doesn't strand enrichment, but `Q-2`'s "re-clustered once embeddings recover" isn't met.

**Expected fix:** make recovery a steady-state sweep rather than an edge-triggered batch. On each daemon cycle, and at the start of each `run-once`, when the embedding capability (and, for borderline-deferred items, chat) is healthy and the cluster gate allows it, enqueue the next chunk of `semantic_cluster_pending = TRUE` items (for example 50, ordered by `fetched_at DESC`, priority 90, `chain_enrich=False`). The dedupe key keeps this idempotent. Repeat until the count reaches 0. **Test:** in `1e-T07`(c)/(d), accumulate more than 50 pending items, recover, and assert all are re-clustered. Also run two consecutive `run-once` invocations across an outage and assert the second one re-clusters the first one's pending items.

#### `J-06-F1` (Minor) — The calibration corpus and raw scores behind §5.4 aren't in the repository

**Location:** §5.4 calibration table, `1e-T16` ("the full >= 60-pair curated corpus").

**Problem:** the calibrated thresholds `(0.81, 0.88)` and `(0.65, 0.78)` come from a 60-pair run, but neither the pairs nor the per-pair scores are committed. `1e-T16` therefore names a corpus that doesn't exist. The owner can't reproduce the numbers on the target Ryzen AI Max+ 395, and a future template or threshold change has nothing to compare against (`T8` spirit: record the evidence, not just the conclusion).

**Expected fix:** commit the corpus (for example `backend/tests/fixtures/clustering/calibration_pairs.json`, labelled `same_story` / `same_topic_diff` / `unrelated`, using hand-written or public-domain text only), the per-pair similarity results per `(model, input_kind)`, and the Ollama version and host they were measured on. Point §5.4 and `1e-T16` at the file. Either do this before design approval, or have the owner explicitly accept it as an implementation-phase `1e-T16` deliverable.

### Residual risks for owner acceptance

- **`RR-J1` — Duplicate LLM calls when the primary is queued far behind.** With lazy inheritance (`J-01`), a duplicate whose primary sits behind a long backfill queue enriches itself after 10 deferrals (~10 min). This is a deliberate, bounded cost-for-liveness trade.
- **`RR-J2` — Same-story clusters formed separately never merge as wholes.** Merges are always single-item moves (`J-11`), so two multi-member clusters of the same story stay separate. Only pending singletons are consolidated by the recovery pass.

### Status

`Addressed — awaiting verification pass 2` (2026-11-28).

---

## Follow-up Resolutions (2026-11-28)

- **`J-03-F1`** — **Fixed.** Replaced edge-triggered 50-item breaker-transition recovery with a **steady-state chunked recovery sweep** (`enqueue_semantic_recovery_chunk`) shared by both daemon mode and cron `worker run-once` mode ([`1e-deduplication-and-clustering.md`](../design/1e-deduplication-and-clustering.md) §3.3, §5.4, §6.1, §6.2, §6.3, §7.2):
  - Replaced boolean `semantic_cluster_pending` with server-only `items.semantic_pending_reason TEXT NULL CHECK (semantic_pending_reason IN ('embed_outage', 'chat_outage'))` (partial index `ix_items_semantic_pending ON items (fetched_at ASC, id) WHERE semantic_pending_reason IS NOT NULL`), keeping embed-outage and borderline chat-outage deferrals distinct so `'chat_outage'` items are never re-swept while `chat_breaker.is_open`.
  - In `run_llm_daemon_loop`: whenever no higher-priority work is claimed and `eligible_reasons` is non-empty, enqueues the next chunk (`limit = 1` when `half_open` for a single trial, `limit = 50` when closed/healthy, `ORDER BY fetched_at ASC, id ASC`, priority `90`, `chain_enrich = False`), repeating until `COUNT(*) WHERE semantic_pending_reason IS NOT NULL` reaches `0`.
  - In `run_llm_once_slot` (`WORKER_MODE=cron`): checks pending rows at start and whenever the `cluster_item` queue empties before `deadline`, probes health once before the first recovery chunk in a fresh process (opening the breaker immediately if still unhealthy), and sweeps 50-item chunks until `0` or `deadline`.
  - `mark_cluster_item_failed` clears `semantic_pending_reason = NULL` so permanently un-embeddable poison items cannot loop forever.
  - Updated `1e-T07`(c)/(d) to accumulate `> 50` (e.g. `65`) pending items and verify full drain to `0`, plus two consecutive `worker run-once` runs across an outage verifying cron-mode recovery.
- **`J-06-F1`** — **Fixed.** Committed the complete 60-pair synthetic hand-written calibration corpus and verbatim local Ollama `0.40.18` results (AMD Ryzen AI Max+ PRO 495, provisional pending target 395 re-run) into the repository and linked them from §5.4 and `1e-T16`:
  - [`backend/tests/fixtures/clustering/calibration_pairs.json`](../../backend/tests/fixtures/clustering/calibration_pairs.json) — 60 labelled pairs (`20 same_story`, `20 same_topic_diff`, `20 unrelated`), original synthetic text only.
  - [`backend/tests/fixtures/clustering/calibration_results_ollama_495.json`](../../backend/tests/fixtures/clustering/calibration_results_ollama_495.json) — verbatim per-pair cosine similarities, quantiles, warm latencies, and calibrated confusion matrices for `nomic-embed-text:latest` (`nomic_clustering_v1` & `plain_v1`) and `qwen3-embedding:8b-q8_0` (`qwen3_story_v1` & `plain_v1`), with Ollama `0.40.18` and host provenance.
  - [`backend/tests/fixtures/clustering/README.md`](../../backend/tests/fixtures/clustering/README.md) — fixture provenance and reproduction notes.
- **Residual risks (`RR-J1`, `RR-J2`)**: Noted for explicit project owner acknowledgement alongside Design Approval.


## Verification pass 2 (2026-11-28)

- **Verifier**: Claude Code (Claude Opus 5.5), fresh session against `288cc15` (`docs(1e): address verification follow-ups J-03-F1 and J-06-F1`).
- **Scope**: the two pass-1 follow-ups. This is a design-only resolution plus test fixtures; no application code changed, so no revert-the-fix checks apply.
- **`make check`**: exit `0`. Backend: 263 passed, 1 deselected, total coverage 92.68% (pass 1: 92.67%, within run-to-run variation). Second backend suite: 32 passed, 94.87%. Frontend: 67 passed, all gates `OK`. Test counts unchanged; the new JSON fixtures are not collected as tests.

### Re-checks run in this pass

| Claim | Result |
| :--- | :--- |
| The committed corpus is original synthetic text (`J-06-F1`) | **Consistent.** `calibration_pairs.json` declares `license_and_origin: "Original synthetic hand-written text created for SmartRSS tests"`, has 60 labelled pairs (20 / 20 / 20), and the sampled pairs read as hand-written. |
| The recorded per-pair scores are reproducible (`J-06-F1`) | **Verified.** I re-embedded all 60 pairs on local Ollama 0.40.18 with the §5.1 template (`prefix + title[:300] + "\n\n" + body[:1500]`). `nomic-embed-text:latest` / `nomic_clustering_v1`: max \|reviewer − recorded\| = **0.0000**. `qwen3-embedding:8b-q8_0` / `qwen3_story_v1`: max \|Δ\| = **0.0022**. |
| §5.4 distributions and band counts match the fixtures (`J-06-F1`) | **Verified.** Recomputed from `per_pair`. nomic at `(0.81, 0.88)`: same-story 20/20 auto; same-topic 3 borderline, 17 none; unrelated 20 none. qwen3 at `(0.65, 0.78)`: same-story 19 auto, 1 borderline; same-topic and unrelated 40/40 none. Both match the design table, and min/max match to 3 decimals. (The qwen3 same-topic p50 differs slightly, 0.446 vs 0.420; that is a median convention on an even-sized set and has no effect on bands.) |
| Recovery drains every pending item, in daemon and cron mode (`J-03-F1`) | **Specified.** §6.2 replaces the edge-triggered 50-item batch with `enqueue_semantic_recovery_chunk`. It runs whenever the daemon's claim finds no ready work, and at the start of each `run-once` and whenever the cluster queue empties before the deadline. It sweeps 50-item chunks (1 during half-open) until the count reaches `0`. `'embed_outage'` and `'chat_outage'` rows have separate eligibility, so chat-deferred items are never re-swept while chat is down. A fresh `run-once` process probes health once before its first chunk. `1e-T07`(c)/(d) now cover more than 50 items and two consecutive `run-once` runs. |
| The sweep can't loop forever on one item (`J-03-F1`, new-code check) | **Verified in the spec.** Every normal `cluster_item` completion goes through Step 3, which sets `semantic_pending_reason` from this run's flags or clears it to `NULL` (§6.3). That includes `clustering_enabled = FALSE` and exact-URL matches. A permanently failing item is cleared by `mark_cluster_item_failed` (§6.1). A Class 1 re-failure re-opens the breaker, which makes the reason ineligible until recovery. |

### Verdicts

| Finding | Severity | Verdict | Evidence |
| :--- | :--- | :--- | :--- |
| `J-03-F1` | Minor | ✅ resolved | Steady-state chunked sweep in both modes (§6.2), separate `embed_outage` / `chat_outage` reasons (§3.3), poison clearing (§6.1), and the `1e-T07`(c)/(d) drain-to-zero and cross-run cases. Pass-1 `J-03` is therefore ✅. |
| `J-06-F1` | Minor | ✅ resolved | Corpus, verbatim results and provenance are committed under `backend/tests/fixtures/clustering/` and linked from §5.4 and `1e-T16`. Scores reproduced independently (max \|Δ\| 0.0022). Pass-1 `J-06` is therefore ✅. |

**Totals across both passes:** `J-01`–`J-14` and follow-ups `J-03-F1` and `J-06-F1` are all resolved. Owner decisions `Q-1`–`Q-6` are incorporated.

### Non-blocking notes for the implementation review

- **Stale pending count after a config change.** `'embed_outage'` rows are only eligible while `settings.embed_configured`, and `'chat_outage'` rows only while `llm_adapter.configured`. If the owner later sets `LLM_EMBED_MODEL=""` or `LLM_BASE_URL=""`, those rows are never swept or cleared. The only effect is a permanently non-zero `semantic_pending_count` in System Health. Clear them, or exclude them from the count, when the corresponding capability is unconfigured.
- **Window asymmetry.** The §5.4 semantic window is now symmetric (`±window_hours`), while the §5.2 exact-URL lookup keeps a lower bound only. That's harmless, but worth one sentence in the design or a matching change during implementation.

### Residual risks for owner acceptance

- **`RR-J1`** and **`RR-J2`** (pass 1) still stand.
- **`RR-J3` — Thresholds are calibrated on synthetic pairs written by the implementer.** The corpus is clean and reproducible, but real feeds are noisier: syndicated rewrites, live blogs, roundups. The `(0.81, 0.88)` defaults may separate less well in production. Mitigations already in the design: the borderline LLM check is on by default (`Q-3`), merge provenance is recorded (`J-14`), and thresholds are editable per model. Suggestion: after the first week of real traffic, review `cluster_match_similarity` on merged and unmerged pairs, then re-run `1e-T16` on the target 395.

### Status

`Verified (2026-11-28)`. No follow-ups remain. The `1e` design is ready for the project owner's approval decision, including acceptance of `RR-J1`–`RR-J3`.

### Owner decisions on residual risks (2026-11-28)

- **`RR-J1` — accepted as designed.** A duplicate whose primary is queued far behind defers at most `MAX_INHERIT_DEFERRALS = 10` × 60 s, then enriches itself. The bounded duplicate LLM call is an accepted price for liveness.
- **`RR-J2` — accepted as designed.** `1e` never merges two multi-member clusters. Only single items move, and the recovery sweep consolidates outage singletons. Two grouped rows for one story is an accepted, rare outcome.
- **`RR-J3` — accepted, with a post-launch check.** The synthetic-corpus calibration is accepted for the defaults. The implementer adds a `1e` exit task to the design's test plan / §12 when implementation starts: after ~1 week of real traffic, review `cluster_match_similarity` on merged and unmerged pairs, re-run `1e-T16` on the target Ryzen AI Max+ 395, and adjust the default thresholds if needed (recording the result in §5.4 and the fixtures).

### Owner approval (2026-11-28)

The project owner approved the `1e` component design on 2026-11-28. `1e` implementation may start on `milestone/1e`.
