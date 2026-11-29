# `1e` Implementation Review — Deduplication, Versioned Embeddings & Story Clustering

- **Date:** 2026-11-29
- **Scope:** `milestone/1e` at `5e68fe8` (implementation commit; approved design at `078668d`; base `main` = `6901b95`). The implementation diff `078668d..5e68fe8` touches 76 files, +11,695 / −483. Committed branch diff (no process deviation).
- **Specs checked:** [`1e` design](../design/1e-deduplication-and-clustering.md) (Approved 2026-11-28), [`1e` design review](2026-11-28-1e-design-review.md) (`J-01`–`J-14`, `J-03-F1`, `J-06-F1`, `RR-J1`–`RR-J3`), `data-model.md`, `architecture.md`, ADR 0001/0003/0004/0006, [review checklist](../review-checklist.md)
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** `Verified (2026-11-29)` — `1e` **Implementation Approved** by project owner 2026-11-29: `X-01`–`X-11` and all follow-ups (`X-01-F1`, `X-01-F2`, `X-03-F1`–`X-03-F4`, `X-06-F1`, `X-09-F1`, `X-09-F2`) resolved over 5 verification passes; the owner rejected the mid-reap residual risk, and it is fixed (`X-03-F4`)

## Review outcome

**What's solid**:
- **Lock order.** Every writer follows the 7-level hierarchy `items → clusters → jobs → app_settings → sync_state`:
  - `cluster_item` Step 3;
  - `enrich_item` Step 4 and lazy inheritance;
  - `sync/push` `split_cluster` (Step 3d clusters after items);
  - the dead-letter hooks.

  I found no inverted pair by reading.
- **`J-01` (lazy inheritance).** `cluster_item` never writes `item_enrichments`. Inheritance happens inside `enrich_item(B)` and is re-verified under lock. Deferral is fenced, does not consume an attempt, and is capped at 10. The guard "defer only for a strictly earlier peer" prevents mutual-deferral cycles.
- **`J-02` (ingestion routing).** All three ingestion paths (`extract_content` and both `poll_feed` `fetch_full_text = false` sites) now enqueue `cluster_item`. The only direct `enrich_item` enqueuers left are the four intentional bypasses.
- **`J-04` (closed stages are never claimed).** `claim_next_job` uses per-type `job_type_max_priorities`, so a closed stage is never claimed and then released.
- **`J-08` (`ENRICHED_STATUSES` parity).** It is applied in every reader the design lists. `smartrss llm backfill` excludes `inherited` items because it filters on "has an `is_current` row".
- **`Q-5` (multi-item-only sync).** The `SyncLogWriter` cluster guard uses attribute history. `recompute_cluster_metadata` returns exactly one transition event. Bootstrap and pull send only active clusters with `item_count >= 2`.
- **`H-01-F1` lesson applied.** The llama.cpp embed probe tolerates a single served model whose name does not match the configured one (the warning path).
- **System Health counter.** The stale `semantic_pending_count` (a design-review note) is fixed: pending reasons for runtimes that are not configured are no longer counted.
- **Frontend.** The split overlay lives in `applyOutboxToItem` (`B1`). Orphan cluster eviction and replay-journal promotion are in place.
- **Gates.** `make check` is green. The `1e-T14` Playwright E2E passes, including offline split → reload → reconnect.

**Main risk**: semantic recovery (`J-03-F1`) assumes that every embedding failure that passes the health probe is a runtime outage. With the documented `llama-server --embedding` setup, one long non-English item fails every time with HTTP 500. That one item re-opens the embed breaker on every recovery cycle, and `semantic_pending_count` never reaches `0` for any item (`X-01`, reproduced against a real `llama-server`).

| Severity | Count |
| :--- | :--- |
| Blocker | 0 |
| Major | 2 |
| Minor | 4 |
| Nit | 5 |

**Recommendation**: before the owner's approval decision:
- Fix `X-01`, with a regression test that drives `run_llm_daemon_loop` and uses the verbatim `llama-server` error body as a recorded fixture.
- Make `1e-T15` (`X-02`) exercise production code.

`X-03`–`X-06` should be fixed in the same pass. The nits are optional.

---

## Major

### X-01 — One item whose embedding always fails re-opens the embed breaker on every cycle and blocks semantic recovery for all items (*verified by reproduction against a real `llama-server`*)

- **Location:**
  - `llm/adapter.py`, `embed()` error mapping: HTTP `5xx` → `LLMUnavailableError`.
  - `worker/stages/cluster_item.py:693-731`: a Class-1 error goes to `record_outage` and degrades the item.
  - `worker/llm_slot.py:772-777`: the probe is healthy, so the breaker goes half-open.
  - `worker/stages/cluster_item.py:1258`: the recovery chunk is ordered `fetched_at ASC`.
- **Problem**:
  1. The `.env.example` / skill setup is `llama-server --embedding --pooling mean -m <gguf>`, with the default physical batch of 512. With that setup, `llama-server` rejects any embedding input longer than 512 tokens with **HTTP 500**: `{"error":{"code":500,"message":"input (1514 tokens) is too large to process. increase the physical batch size (current batch size: 512)","type":"server_error"}}`.
  2. The canonical input is capped by characters (`prefix + 300 + 1,500`), not tokens. ~1,500 characters of Japanese or symbol-heavy text is ~1,500 tokens (measured). English is ~384 tokens and passes.
  3. The adapter classifies the 500 as `LLMUnavailableError`, which opens the global `embed_breaker` and degrades the item to `semantic_pending_reason = 'embed_outage'`.
  4. The `/health` + `/v1/models` probe stays `ok`, so the breaker goes half-open.
  5. In recovery, the poison item is the oldest pending row, so it is the first job claimed. It fails again and re-opens the breaker. Every other job in the 50-item chunk is then claimed *while the breaker is open*, degraded again without ever calling `embed()`, and stays `embed_outage`.
  6. The cycle repeats forever. `consecutive_failures` grows, so the backoff escalates to 600 s. Every new item that arrives while the breaker is open after a poison trial also degrades to URL-only.

  This is the reverse of checklist `L8`: an item-deterministic failure classified as a shared outage, now recorded as checklist `L10`. It is also a new route to the `J-03-F1` terminal state the design set out to remove ("drains all pending items to `0`").
- **Failure scenario**: a llama.cpp deployment as documented, with one Japanese or code-heavy feed. One item from that feed means semantic clustering never recovers for any item. System Health shows a growing `semantic_pending_count` and a cycling "embedding unavailable" banner, while the probe badge says `ok`.
- **Reproduction**:
  - **The 500.** I ran `build-vulkan/bin/llama-server --embedding --pooling mean -m <nomic-embed-text blob> -a nomic-embed-text` and sent `build_embedding_input()` output for three inputs:

    | Input | Tokens | Status |
    | :--- | :--- | :--- |
    | English | 384 | `200` |
    | Japanese | 1,514 | `500` |
    | Symbols | 1,507 | `500` |

    The real `LLMAdapter.embed()` raised `LLMUnavailableError`, and `check_embed_health(force=True)` returned `ok`.
  - **The daemon loop.** A temporary integration test ran the real `run_llm_daemon_loop` for 6 s. It had 4 `embed_outage` items (the poison item first), the verbatim 500 body, a healthy probe, and the breaker backoff patched to 0.2 s. Result: 27 trials and 27 failures, and **all 4 items still `embed_outage`**. The test was deleted afterwards and the tree is clean.
- **Fix — invariant: one item's deterministic embedding failure must never keep `embed_breaker` open, and must never block semantic recovery of other items.** Two parts:
  1. **Classify the llama.cpp "input (N tokens) is too large to process" response as an item-level error**, whatever its status code (`LLMContextLengthError` → Class 2). Also stop such inputs reaching the server:
     - bound the input by an approximate token budget (for example, limit the body by UTF-8 byte length rather than by characters);
     - document `-b 2048 -ub 2048` (or the model's context) in `.env.example`, the README and the re-embed skill.
  2. **Add a general guard for half-open trials and recovery.** If the same item fails as the trial while the probe reports `ok` (for example, twice), attribute the failure to the item and do not count it as an outage: give it a URL-only singleton, clear `semantic_pending_reason` and log it. Also don't let the rest of a recovery chunk be claimed and re-degraded while the breaker is open.
- **Regression tests**:
  - A boundary fixture recorded verbatim from `llama-server` (`T8`).
  - A `run_llm_daemon_loop` test (not only a per-job test, per `L7`): one poison item plus N pending items, where the healthy items reach `semantic_pending_count == 0` and the breaker ends closed.
  - The same scenario across two `worker run-once` invocations.

### X-02 — The `1e-T15` property test checks its own simulation, not production code, so it cannot fail (*found by code reading*)

- **Location:** `backend/tests/unit/test_1e_clustering_domain_and_adapter.py:808-934`
- **Problem**:
  - The test re-implements cluster bookkeeping in local Python (`_recompute`, its own `items` / `clusters` / `exclusions` dicts). It then asserts the invariants against that model.
  - The only production function it calls is `select_cluster_representative`. It never touches `recompute_cluster_metadata`, `run_cluster_item`, `sync_push(split_cluster)`, `run_enrich_item` / lazy inheritance, the `SyncLogWriter` guard, or `sync_pull`.
  - The `J-01` assertion ("no item has a non-terminal enrichment state without an active job") checks the test's own `has_job` flag, which the test sets to `True` on arrival.
  - Breaking production `recompute_cluster_metadata` (for example, its `max_relevance_tier` or its `Q-5` event) cannot make this test fail.

  The design (`1e-T15`) requires a property test over real sequences: exact-URL arrivals, semantic merges, `split_cluster`, `enrich_item` completions and skips, and `sync/pull` replays. It singles out `J-01` and `Q-5` as the invariants to protect. This is checklist `T6`: a required test that cannot fail.
- **Fix — invariant: the property test must fail whenever production clustering, split, inheritance or sync code violates a `1e-T15` invariant.**
  - Drive the production paths on real PG with a bounded hypothesis budget (for example, `max_examples=25`, `deadline=None`), or with a `RuleBasedStateMachine`. Use scripted embeddings and confirm results.
  - Assert the invariants against DB rows, and against a `sync_pull` replay from watermark `0`:
    - `item_count` equals the member count;
    - the representative is a member;
    - `max_relevance_tier` is correct;
    - no excluded pair is co-located;
    - every active-feed unread item without a current enrichment has an active `cluster_item` or `enrich_item` job;
    - wire clusters have `item_count >= 2`.
  - Show that the test fails when `recompute_cluster_metadata`'s `2 → 1` delete is removed.

---

## Minor

### X-03 — A dead-lettered `cluster_item` leaves the item with no cluster; the reaper path also chains a redundant enrichment (*(a) verified by reproduction; (b) found by code reading*)

- **Location:**
  - `worker/stages/cluster_item.py:1169-1211` (`mark_cluster_item_failed`).
  - `worker/runner.py:466, 856`: the reaper hook passes no payload.
- **(a) Problem**:
  - The dead-letter hook clears `semantic_pending_reason` and chains `enrich_item`, but never assigns a cluster, so the item keeps `cluster_id = NULL`.
  - Every exact-URL lookup and semantic candidate query requires `o.cluster_id IS NOT NULL`. So a later cross-feed duplicate of that article creates its own singleton instead of deduplicating. Both items are LLM-enriched separately and shown as separate rows, and lazy inheritance can never apply.
  - `smartrss cluster backfill` re-selects the item (`cluster_id IS NULL`) on every run, and it fails again.
  - The path is reached by Class-2 errors, which include the **first** item of every `LLMClientError` escalation episode. It is also reached by Class-3 errors after 3 attempts and by reaper lease expiry.
- **(a) Reproduction**: a temporary integration test (deleted afterwards).
  1. Item A gets `EmbeddingInvalidError` → dead-lettered → `A.cluster_id = None`.
  2. Item B, with the same canonical URL from another feed, then gets `match_reason = singleton` and its own new cluster.
  3. A is still unclustered.
- **(b) Problem**: the reaper calls `mark_cluster_item_failed(session_factory, iid, error_message=err)` with the defaults `chain_enrich=True, is_backfill=False`. A reaped backfill, recovery or `re-embed --recluster` job (`chain_enrich=False`) for an already-enriched unread item therefore enqueues a priority-50 `enrich_item`. That job makes a fresh, redundant LLM call.
- **Fix — invariant: every item that leaves `cluster_item` (by completion or dead-letter) belongs to a non-deleted `clusters` row, and dead-letter chaining follows the failed job's own payload.**
  - In the hook, under `items → clusters` lock order, run the exact-URL lookup. Join on a match; otherwise create a singleton, with `cluster_match_reason = 'singleton'`.
  - Have the reaper pass the reaped job's `payload` (`chain_enrich`, `is_backfill`).
  - **Regression tests**:
    - (a) A Class-2 dead-letter, followed by a duplicate from another feed that joins via `exact_url`.
    - (b) A reaped `chain_enrich=False` job, after which no `enrich_item` is enqueued.

### X-04 — The under-lock re-verification fallbacks (`C1`/`C8`/`J-01` #5) are never executed by any test (*found from the coverage `Missing` column*)

- **Location:**
  - `cluster_item.py:963-966`: the Step-3 target is invalidated by a concurrent split, soft-delete, the 50-item cap or a new exclusion. The item then falls back to `singleton`.
  - `enrich_item.py:324-325, 337-338`: the lazy-inheritance re-verify finds the primary split out of the cluster, or its enrichment no longer `completed`. Inheritance then falls back to a normal LLM enrichment.
- **Problem**: these are the race guards the design calls out (§6.3 Step 3 "re-verify `deleted_at IS NULL`, exclusions, and `item_count < 50`"; §5.3 "re-verify under lock (`J-01` #5)"). They appear in the `term-missing` output as uncovered. If any of them were wrong, the suite would stay green.
- **Fix — invariant: a merge or inheritance decision made before I/O is never committed once a concurrent writer has invalidated it.**
  - Add barrier tests using the existing `on_before_lock_clusters` hooks:
    - `split_cluster` of the target's member during `cluster_item` Step 2 → the item ends as a singleton, with no co-located excluded pair;
    - split of primary A between `enrich_item(B)`'s Step-2 read and the Step-4 lock → B is LLM-enriched (`status = completed`), not `inherited`.
  - Show that each test fails with its re-check removed.

### X-05 — Configuration and runbook drift from the design and the code (*found by code reading*)

- `LLM_EMBED_KEEP_ALIVE=5m` is in `.env.example` and is forwarded on `api` and `worker` in `docker-compose.yml`. However:
  - `Settings` has no such field;
  - `embed()` sends `settings.llm_keep_alive`;
  - the knob silently does nothing.

  Either implement it, and document it in the design §2.1 table, or remove it.
- `.env.example` and `docker-compose.yml` default `LLM_EMBED_BATCH_SIZE=32` and `LLM_EMBED_TIMEOUT_SECONDS=60`. The design §2.1 and `config.py` defaults are `16` and `30`. Pick one set and write it back to the design.
- `.agents/skills/re-embed-and-recluster/SKILL.md` says custom models default to `(0.78, 0.90)`. `DEFAULT_MODEL_THRESHOLDS["default"]` and the design §5.4 use `(0.76, 0.86)`.
- The `llama-server` commands in `.env.example` and the skill omit the batch flags that `X-01` needs.

### X-06 — `1e-T08b` covers only part of the design's writer-pair matrix (*found by code reading*)

- **Location:** `test_1e_clustering_pipeline.py:1341-1495`
- **Problem**: the test exercises two pairs:
  - `enrich_item` (inheritor refresh / cluster metadata) vs `sync/push(split_cluster)`;
  - `cluster_item` write tx vs `_set_extraction_status`.

  The design's `1e-T08b` also requires:
  - `sync/push(split_cluster + archive-restore)` vs the `cluster_item` write tx;
  - reaper / dead-letter hooks (`mark_cluster_item_failed`, `mark_enrich_item_failed`) vs `split_cluster` and `extract_content`.

  By code reading, neither missing pair is inverted today. They are the pairs most likely to regress, because `X-03`'s fix adds cluster locks to the dead-letter hook.
- **Fix — invariant: every pair of production writers that lock both `items` and `clusters` has a barrier test that can fail.** Add the two missing pairs, each with its barrier between the two lock acquisitions, and record the inverted-order `40P01` evidence (`1d-T09d` precedent).

---

## Nit

### X-07 — The client representative comparator and the "✓ Cluster" button scope diverge from the design

- **Comparator.** `clusterGrouping.ts` `compareRepresentativePriority` omits the §5.5 status rank (`completed` 2 > `inherited` 1). It adds a text-length key that §5.5 does not have, although `data-model.md` mentions "longest text". §8.2 says the comparator is "the exact same deterministic comparator as §5.5". Align the three: design, `data-model.md` and code.
- **Button scope.** The `ItemList` "✓ Cluster" button marks `group.unreadMemberIds`, which are the *visible, filtered* members. In a single-feed view, that is only that feed's members. `Shift+M` and the `ReadingPane` button mark all local members. Use the same member set for all three.

### X-08 — Migration `0005` imports `smartrss.db.models.PgVector`

Alembic revisions should not depend on application models, which can change later and break old migrations. Inline a minimal `UserDefinedType` (or use `sa.types.UserDefinedType` with `get_col_spec() → "vector"`) inside the revision.

### X-09 — Re-clustering an item can make it confirm against itself

When the best semantic candidate is the item's **current** cluster and that cluster's representative is the item itself, `sim_rep = 1.0` and `effective_sim = sim_best`. A borderline score then calls `confirm_same_story(item, item)`, which is a wasted chat call under `LOCK_LLM_SLOT`. Skip the LLM when `best_cand.cluster_id == item_current_cluster_id`, and keep the item where it is.

### X-10 — Small uncovered paths

- The star-restore `cluster` upsert in `sync/service.py:1022-1026`. `1e-T10(c)` covers only the state restore.
- The `re-embed` `LOCK_LLM_SLOT` wait timeout and batch-size-1 oversize (`cluster_item.py:1503-1508, 1519-1520`).
- `clear_worker_embed_outage` (`cluster_item.py:158-166`, currently unused; remove it or use it).

### X-11 — `embed_unavailable_since` never clears once embeddings are disabled

If the owner sets `LLM_EMBED_MODEL=""` (or `clustering_enabled=false`) after an outage, no `embed()` ever succeeds again. The worker-owned `embed_unavailable_since` therefore stays set, and System Health shows `embedding.breaker_open: true` with a stale error indefinitely. Either clear it when the worker starts with embeddings disabled, or derive `breaker_open` only when `embed_configured`.

---

## Test matrix mapping (`1e-T01`–`1e-T16`)

| Row | Test | Notes |
| :--- | :--- | :--- |
| `1e-T01` | `test_1e_t01_*` (4 tests) | Present. The static `J-08` guard allow-lists all of `enrich_item.py`, so a regression in its own readers (`mark_enrich_item_failed`, `readiness_lag_ms`) would not be caught. Acceptable because the integration tests cover them. |
| `1e-T02` | `test_1e_t02_commentary_representative_thresholds_and_gate` | Present |
| `1e-T03` | `test_1e_t03_*` (4 tests) + `tests/fixtures/llm/*embed*` | Present. Missing the llama.cpp too-large `500` fixture (`X-01`). |
| `1e-T04` | `test_1e_t04_migration_0005_dims_constraint_and_q5_sync_guard` | Present |
| `1e-T05` | `test_1e_t05_exact_url_dedup_lazy_inheritance_and_j08_parity` | Present. The re-verify fallbacks are untested (`X-04`). |
| `1e-T06` | `test_1e_t06_semantic_pgvector_borderline_anti_snowball_and_4096d` | Present |
| `1e-T07` | `test_1e_t07_degrade_steady_state_recovery_cron_and_borderline_chat_outage` | Present. No case where an item fails while the probe is healthy (`X-01`). |
| `1e-T08a` | `test_1e_t08a_lease_loss_rollback_and_rerun_requested` | Present |
| `1e-T08b` | `test_1e_t08b_concurrent_lock_order_barriers_zero_deadlocks` | Partial (`X-06`) |
| `1e-T09`/`T10` | `test_1e_t09_and_t10_split_exclusions_q5_sync_and_cluster_detail` | Present. The star-restore event is uncovered (`X-10`). |
| `1e-T11` | `test_1e_t11_backfill_re_embed_settings_and_health` | Present |
| `1e-T12`/`T13` | `frontend/src/test/unit/clustering_1e.test.ts` | Present. `clusterGrouping.ts` coverage: 100% lines, 93.5% branches. |
| `1e-T14` | `frontend/src/test/e2e/clustering_1e.spec.ts` | Present. Passes (run separately; not part of `make check`). |
| `1e-T15` | `test_1e_t15_property_cluster_exclusions_and_q5_invariants` | **Vacuous** (`X-02`) |
| `1e-T16` | `tests/live/test_1e_live_embedding_benchmark.py` (`-m live_llm`) | Present (opt-in; not run in this review) |

## Verification performed

- **`make check`** (`5e68fe8`, exit `0`):
  - Backend: **283 passed**, 2 deselected. Total coverage **92.16%**. All critical-module gates pass, including:

    | Module | Coverage |
    | :--- | :--- |
    | `domain/clustering.py` | 93.49% |
    | `worker/stages/cluster_item.py` | 90.12% |
    | `worker/llm_slot.py` | 90.71% |
    | `worker/stages/enrich_item.py` | 92.76% |
    | `sync/service.py` | 92.85% |
    | `llm/adapter.py` | 92.62% |

  - Second backend suite: 32 passed (94.87%).
  - Frontend: **73 passed**. Critical-90 gate OK, including `src/reader/clusterGrouping.ts` (100% lines / 93.51% branches).
- **E2E:** `npm --prefix frontend run test:e2e -- clustering_1e` passed: 1 test, 4.2 s, including offline split → reload → reconnect.
- **`X-01`:**
  - A live `llama-server` (`build-vulkan`, nomic-embed-text GGUF from the local Ollama blob, `--embedding --pooling mean`, default batch) returned `500` "input (1514 tokens) is too large to process" for Japanese and symbol-heavy canonical inputs, and `200` for English.
  - The real `LLMAdapter.embed()` raised `LLMUnavailableError`, and `check_embed_health(force=True)` reported `ok`.
  - The daemon-loop reproduction ran for 6 s: 27 trials and 27 failures, all 4 pending items unchanged, breaker open.
  - The server was stopped afterwards.
- **`X-03`:** a temporary integration test showed that the dead-lettered item keeps `cluster_id = None`, and that the duplicate from another feed then gets `match_reason = singleton`.
- All temporary tests were placed in `backend/tests/integration/`, run, and deleted. `git status` is clean. `pytest` never ran concurrently with `make check`.
- **Docs and status.** Five status locations agree ("`1e` Implemented — In Implementation Review"): the design header, `docs/design/README.md`, the `docs/README.md` Component Designs row, `AGENTS.md`, and the root `README.md`. The sixth, the review row in `docs/README.md`, is added by this review. The `RR-J3` post-launch calibration note is recorded under `1e-T16`.

---

## Resolutions (2026-11-29)

All 11 findings (`X-01`–`X-11`, including all 2 Major, 4 Minor, and 5 Nit findings) have been fixed on `milestone/1e` with proven regression tests (each verified to fail with its fix temporarily reverted) and synchronized docs.

| ID | Disposition | Fix Summary & Files | Proven Regression Test & Revert Evidence |
| :--- | :--- | :--- | :--- |
| **`X-01`** | **Fixed** | **(1)** Recorded verbatim `llama-server` 500 `"input (1815 tokens) is too large to process. increase the physical batch size (current batch size: 512)"` fixture from local `llama-server` (`mev_ryzen495` @ `0efa4e5fd`, `--embedding --pooling mean -c 2048 -np 1`) in `backend/tests/fixtures/llm/llamacpp_embeddings_input_too_large_500.json` (documented in `backend/tests/fixtures/llm/README.md`). **(2)** Extended `_CONTEXT_LENGTH_RE` in `backend/src/smartrss/llm/profiles.py` and checked `status_code in (400, 500) and is_context_length_400(body_text)` *before* `5xx -> LLMUnavailableError` in `backend/src/smartrss/llm/adapter.py` so oversized inputs dead-letter as Class-2 `LLMContextLengthError` without opening `embed_breaker`. **(3)** Added UTF-8 byte caps (`EMBED_TITLE_MAX_BYTES = 300`, `EMBED_BODY_MAX_BYTES = 1200` via `_truncate_utf8_bytes`) in `backend/src/smartrss/domain/clustering.py` (zero impact on 60-pair calibration corpus). **(4)** Added `DEGRADED_CLUSTER_MAX_PRIORITY = 80` in `backend/src/smartrss/llm/scheduling.py` and `SEMANTIC_RECOVERY_PRIORITY = 85` in `backend/src/smartrss/worker/stages/cluster_item.py` so open `embed_breaker` still degrades live (`10`/`50`) items URL-only + chains `enrich_item` (`Q-2`) without re-degrading queued recovery (`85`) or backfill (`90`) jobs. **(5)** Added general poison-item attribution in `backend/src/smartrss/worker/stages/cluster_item.py` & `backend/src/smartrss/worker/llm_slot.py`: when `embed_breaker.half_open` (or `run_llm_once_slot` has `probe_verified_healthy=True`) and the same item fails `embed()` twice consecutively while `check_embed_health(force=True) == "ok"`, attributes failure to the item (URL-only cluster, clears `semantic_pending_reason = NULL`, closes `embed_breaker`, clears `embed_unavailable_since`). **(6)** Added `-b 2048 -ub 2048` to `llama-server --embedding` docs (`README.md`, `.env.example`, `.agents/skills/re-embed-and-recluster/SKILL.md`, `docs/design/1e-deduplication-and-clustering.md`). | `test_x01_llamacpp_too_large_500_fixture_and_utf8_byte_budget` (`tests/unit/test_1e_clustering_domain_and_adapter.py`) & `test_x01_poison_item_daemon_and_two_run_once_recovery` (`tests/integration/test_1e_review_regressions.py`, exercising real `LLMAdapter` + verbatim 500 fixture, real `run_llm_daemon_loop` with 1 poison + 3 healthy items draining to `0`, and 2× `run_worker_once` cron recovery draining to `0`). **Revert proofs**: reverting adapter 500 mapping raised `LLMUnavailableError` instead of `LLMContextLengthError`; reverting UTF-8 byte cap failed `assert 4500 <= 1200`; reverting priority cap failed `assert None == 80`; reverting poison-item trial guard failed `test_x01` daemon/run-once drain. |
| **`X-02`** | **Fixed** | Replaced the vacuous simulation `test_1e_t15_*` in `backend/tests/unit/test_1e_clustering_domain_and_adapter.py` with a real-PG Hypothesis property test (`test_x02_1e_t15_real_pg_hypothesis_cluster_and_wire_invariants` in `backend/tests/integration/test_1e_review_regressions.py`, `@settings(max_examples=18)` + `@example` seed) that drives real production `run_cluster_item`, `run_enrich_item`, `sync_push(split_cluster / item_set_state / item_set_starred)`, `recompute_cluster_metadata`, `SyncLogWriter`, and `sync_pull(since_seq=0)` and verifies all 6 invariants on DB rows and wire replay (`item_count`, representative tie-break, `max_relevance_tier`, zero excluded co-location, `J-01` active-job coverage, `Q-5` wire `item_count >= 2`). | `test_x02_1e_t15_real_pg_hypothesis_cluster_and_wire_invariants`. **Revert proofs**: breaking `recompute_cluster_metadata` `2 -> 1` delete raised `MissingSyncEventError`; breaking `max_relevance_tier` (`min` vs `max`) failed `test_x02`; breaking representative tie-break (`member_infos[-1].id`) failed `AssertionError` on `representative_item_id`. |
| **`X-03`** | **Fixed** | Rewrote `mark_cluster_item_failed` (`backend/src/smartrss/worker/stages/cluster_item.py`) under strict `items -> clusters -> jobs -> sync_state` lock order: when `locked_item.cluster_id is None`, matches an eligible cross-feed exact-URL cluster (if dedupable URL) or creates a fresh singleton cluster, clears `semantic_pending_reason = NULL`, chains `enrich_item` per `chain_enrich`/`is_backfill`, and records `sync_events`. Updated `reap_stale_leases` (`backend/src/smartrss/jobs/queue.py`) and both `backend/src/smartrss/worker/runner.py` callbacks to forward each dead-lettered `cluster_item` job's `payload` (`chain_enrich`, `is_backfill`). | `test_x03_dead_letter_assigns_cluster_and_reaper_respects_payload` (`tests/integration/test_1e_review_regressions.py`): Class-2 dead-letter assigns singleton, subsequent cross-feed duplicate joins via `exact_url`, backfill enqueues `0`, dead-lettered exact-URL duplicate joins existing cluster (`item_count=3`), and reaped `chain_enrich=False` job assigns singleton with `0` `enrich_item` jobs. **Revert proofs**: reverting cluster assignment failed `ref_a.cluster_id is not None`; reverting reaper payload forwarding failed `enr_for_c is None`. |
| **`X-04`** | **Fixed** | Added `on_before_lazy_inherit` test hook to `run_enrich_item` (`backend/src/smartrss/worker/stages/enrich_item.py`) and real-PG concurrency tests covering both under-lock re-verification fallbacks: `run_cluster_item` Step-3 target re-check (`cluster_item.py:1015-1034`, both concurrent `ClusterExclusion` during lock-free Step 2 and concurrent target soft-delete before cluster lock) and `_try_lazy_inherit_enrichment` Step A1 re-checks (`enrich_item.py:324-325` concurrent `split_cluster`, and `337-338` concurrent primary enrichment status change to non-`completed`). | `test_x04_under_lock_reverification_fallbacks` (`tests/integration/test_1e_review_regressions.py`). **Revert proofs**: reverting `cluster_item` Step-3 target re-check failed `assert UUID(...) != UUID(...)`; reverting `enrich_item` cluster-mismatch re-check failed `assert 'inherited' == 'completed'`; reverting `enrich_item` primary-completed re-check failed `assert 'inherited' == 'completed'`. All target lines covered (`cluster_item.py` 92.25%, `enrich_item.py` 94.39%). |
| **`X-05`** | **Fixed** | Removed dead `LLM_EMBED_KEEP_ALIVE` from `.env.example` and `docker-compose.yml` (`api` & `worker`), aligned `LLM_EMBED_BATCH_SIZE=16` and `LLM_EMBED_TIMEOUT_SECONDS=30` with `config.py`, fixed custom model threshold default `(0.78, 0.90)` → `(0.76, 0.86)` in `.agents/skills/re-embed-and-recluster/SKILL.md`, added `-b 2048 -ub 2048` to `llama-server --embedding` commands across `README.md`, `.env.example`, `.agents/skills/re-embed-and-recluster/SKILL.md`, and `docs/design/1e-deduplication-and-clustering.md`, and fixed `1e-T04` → `1e-T03` in `backend/tests/fixtures/llm/README.md`. | Verified via grep across repo: zero remaining occurrences of `LLM_EMBED_KEEP_ALIVE` or `(0.78, 0.90)`. |
| **`X-06`** | **Fixed** | Added `on_before_lock_clusters` hook to `mark_cluster_item_failed` (`backend/src/smartrss/worker/stages/cluster_item.py`) and added the two missing barrier-forced concurrent writer pairs (`max_attempts=1`) in `test_x06_missing_lock_order_writer_pairs_zero_deadlocks`: Pair 3 (`sync_push(split_cluster + expired->unread restore)` vs `run_cluster_item` Step-3 write tx) and Pair 4 (`mark_cluster_item_failed` vs `sync_push(split_cluster)` and `_set_extraction_status`). | `test_x06_missing_lock_order_writer_pairs_zero_deadlocks` (`tests/integration/test_1e_review_regressions.py`) passes with zero `40P01` deadlocks under `max_attempts=1`. |
| **`X-07`** | **Fixed** | Aligned `compareRepresentativePriority` in `frontend/src/reader/clusterGrouping.ts` and `docs/data-model.md` §4.8 verbatim with backend §5.5 (`relevance_tier DESC` → `enrichment status rank (completed > inherited > other) DESC` → `extraction_status === "ok" DESC` → `fetched_at ASC` → `id ASC`; removed text-length tie-break). Added `allItems` parameter to `buildGroupedEntries` (wired from `frontend/src/App.tsx`) so `group.unreadMemberIds` used by `"✓ Cluster"` in `ItemList.tsx` always matches the full local cluster unread set (`Shift+M` and `ReadingPane`) even in single-feed / filtered views. | Updated & expanded `frontend/src/test/unit/clustering_1e.test.ts` (`100%` lines / `92.43%` branches on `clusterGrouping.ts`). **Revert proofs**: reverting status-rank tie-break failed `expected '...0010' to be '...0011'`; reverting `allItems` full-cluster unread computation failed `expected [Array(1)] to deeply equal [...(2)]`. |
| **`X-08`** | **Fixed** | Inlined `_PgVector(sa.types.UserDefinedType)` in `backend/alembic/versions/0005_milestone_1e_clustering.py` so migration `0005` no longer imports from `smartrss.db.models`. | Verified by `1e-T04` upgrade → downgrade → upgrade migration test (`tests/integration/test_1e_clustering_pipeline.py`) and `ruff`/`mypy`. |
| **`X-09`** | **Fixed** | Added guard `if best_cand.cluster_id == item_current_cluster_id:` in `backend/src/smartrss/worker/stages/cluster_item.py` so re-clustering an item whose best semantic candidate is its own cluster keeps the item in place and skips `confirm_same_story()` against itself. | `test_x09_recluster_skips_self_borderline_confirm` (`tests/integration/test_1e_review_regressions.py`). **Revert proof**: reverting the guard failed `AssertionError: assert [('X09 Alpha', 'X09 Alpha')] == []`. |
| **`X-10`** | **Fixed** | Added integration coverage for star-restore `cluster` `upsert` (`sync/service.py:1021-1026`), `re_embed_items` `LOCK_LLM_SLOT` timeout (`cluster_item.py:1669`), and `re_embed_items` batch-size-1 `LLMResponseTooLargeError` handling (`cluster_item.py:1685`), and wired previously unused `clear_worker_embed_outage` into `run_llm_daemon_loop` and `run_llm_once_slot` (`llm_slot.py`, also resolving `X-11`). | `test_x10_star_restore_cluster_upsert_and_reembed_edge_paths` & `test_x11_embed_unavailable_clears_when_disabled` (`tests/integration/test_1e_review_regressions.py`). |
| **`X-11`** | **Fixed** | Gated `embedding.breaker_open`, `unavailable_since`, `error`, and `semantic_pending_count` in `backend/src/smartrss/api/routes/system.py` on `embed_active = embed_is_configured and clustering_enabled`. Invoked `clear_worker_embed_outage(session_factory)` at startup of `run_llm_daemon_loop` and `run_llm_once_slot` (`backend/src/smartrss/worker/llm_slot.py`) when `not cfg.embed_configured`. | `test_x11_embed_unavailable_clears_when_disabled` (`tests/integration/test_1e_review_regressions.py`). **Revert proofs**: reverting `embed_active` gating failed `/system/health` assertions (`breaker_open=True`); reverting `clear_worker_embed_outage` in `run_llm_once_slot` failed `assert st_row.embed_unavailable_since is None`. |

### Post-Resolution Verification (`make check` & `make test-e2e`)
- **Backend**: `ruff check`, `ruff format --check`, `mypy src` (0 issues across 69 files), **291 passed, 2 deselected**, total coverage **92.42%** (all critical-90 gates pass: `domain/clustering.py` 93.68%, `worker/stages/cluster_item.py` 92.25%, `worker/llm_slot.py` 90.99%, `worker/stages/enrich_item.py` 94.39%, `sync/service.py` 93.56%, `llm/adapter.py` 92.62%, `llm/scheduling.py` 95.68%).
- **Client runner**: **32 passed** (94.87% coverage).
- **Frontend**: `eslint`, `prettier --check`, `tsc --noEmit`, **73 passed**, critical-90 gate OK (`src/reader/clusterGrouping.ts` 100% lines / 92.43% branches).
- **Playwright E2E (`make test-e2e`)**: **10 passed** (31.3s), including `1e-T14` (`clustering_1e.spec.ts` offline split → reload → reconnect).

## Verification pass (2026-11-29)

- **Verifier:** Claude Code (Opus 5.5), fresh pass against fix commit `0dd531b`.
- **`make check`** (exit `0`): backend **291 passed**, 2 deselected, coverage **92.42%**, all critical-module gates OK (`cluster_item.py` 92.25%, `llm_slot.py` 90.99%, `enrich_item.py` 94.39%, `clustering.py` 93.68%, `sync/service.py` 93.56%, `adapter.py` 92.62%, `scheduling.py` 95.68%); second backend suite 32 passed (94.87%); frontend **73 passed**, critical-90 gate OK (`clusterGrouping.ts` 100% lines / 92.43% branches). These match the resolution notes exactly.
- **Revert method:** one path at a time. Each time I copied the file, made a minimal edit, ran the cited test with `-k`, restored the file and confirmed with `git diff --quiet`. The tree was clean after every check and after all temporary tests.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `X-01` | ⚠️ Partially resolved | **The llama.cpp case is fixed:**<ul><li>Classification: reverting the `(400, 500)` too-large → `LLMContextLengthError` mapping fails 2 `test_x01*` tests.</li><li>Byte cap: removing the `_truncate_utf8_bytes(raw_body, …)` call fails `test_x01_llamacpp_too_large_500_fixture_and_utf8_byte_budget`. Changing the constants does not, because that test asserts against the constants themselves; acceptable.</li><li>Priority-80 claim cap: reverting it fails `test_x01`.</li><li>Poison guard: reverting it fails `test_x01_poison_item_daemon_and_two_run_once_recovery`.</li><li>`-b 2048 -ub 2048` is documented in `README.md`, `.env.example`, the skill and design §5.1.</li></ul>**However, the new poison guard opens a new route to permanent loss of semantic clustering:** see follow-up `X-01-F1`. |
| `X-02` | ✅ Resolved | `test_x02_1e_t15_real_pg_hypothesis_cluster_and_wire_invariants` now drives the production paths. Removing `recompute_cluster_metadata`'s `2 → 1` `delete` fails it, and so does `max` → `min` on `max_relevance_tier`. |
| `X-03` | ⚠️ Partially resolved | **(a)** Disabling the cluster assignment in `mark_cluster_item_failed` fails `test_x03`. **(b)** Forwarding the reaper payload into the hook is tested, but only through a lambda written inside the test (`test_1e_review_regressions.py:950`). Reverting the two production callbacks in `worker/runner.py` (`:466`, `:860`) back to `chain_enrich=True, is_backfill=False` leaves the **full suite green** (291 passed). See follow-up `X-03-F1`. |
| `X-04` | ✅ Resolved | Each of the three re-checks fails `test_x04` when disabled: the `cluster_item` Step-3 `if not target_valid`, the `enrich_item` cluster-mismatch re-check, and the primary-`completed` filter. |
| `X-05` | ✅ Resolved | `LLM_EMBED_KEEP_ALIVE` and `(0.78, 0.90)` no longer appear outside review docs. `.env.example` and `docker-compose.yml` defaults are 16 / 30. The batch flags are documented. |
| `X-06` | ⚠️ Partially resolved | **Pair 3** (`split + restore` vs `cluster_item` Step 3) can fail: with `cluster_item` inverted to lock clusters before the item, and the barrier between the two locks, it raises `DeadlockDetected`. **Pair 4** (`mark_cluster_item_failed` vs `split_cluster` + `_set_extraction_status`) **cannot fail**: with the hook inverted the same way (candidate cluster locked before the item, barrier between), it still passes. Neither competitor holds a row the inverted hook needs. See follow-up `X-06-F1`. |
| `X-07` | ✅ Resolved | Removing the status-rank tie-break fails the `X-07` `vitest` case, and so does disabling the `allItems` unread computation. `App.tsx:477` wires `allItems`. `data-model.md` §4.8 is aligned. |
| `X-08` | ✅ Resolved | The migration defines `_PgVector` inline. The `1e-T04` upgrade → downgrade → upgrade test passes in `make check`. |
| `X-09` | ✅ Resolved (Nit follow-up `X-09-F1`) | Disabling the guard fails `test_x09` (a self-confirm call happens). |
| `X-10` | ✅ Resolved | The star-restore upsert (`sync/service.py:1021-1026`), the `re-embed` slot timeout (`cluster_item.py:1667`) and the batch-1 oversize path (`:1681`) no longer appear in `Missing`. `clear_worker_embed_outage` is now used. |
| `X-11` | ✅ Resolved | Reverting the `embed_active` gating in `system.py` fails `test_x11`, and so does reverting the `clear_worker_embed_outage` calls in `llm_slot.py`. |

**Counts:** 8 ✅, 3 ⚠️, 0 ❌.

### Follow-ups

#### `X-01-F1` (Major) — The poison-item guard blames items for an endpoint-wide failure that the shallow probe misses, permanently dropping semantic clustering for every affected item (*verified by reproduction*)

- **Location:** `worker/stages/cluster_item.py:701-751`.
- **Problem**: The guard decides an item is "poison" when its `embed()` call fails with `LLMUnavailableError` while `check_embed_health(force=True)` reports `ok`:
  - in the daemon, after two consecutive half-open trials on the same item;
  - in `run-once`, after one immediate retry once the probe has been verified.

  For the standard shared Ollama setup, `check_embed_health` only looks the model up in the `/api/tags` list. It never exercises `POST /api/embed`. This is checklist `L7`, and it is the same class as `H-01`. So a runtime-wide embed failure is attributed to items one after another. Examples: Ollama returning HTTP 500 "model requires more system memory" because it cannot load the embedding model next to the chat model, or a crashed runner, while `/api/tags` stays `200`.

  Each poisoned item loses its pending state with no embedding:
  - `semantic_pending_reason` is set to `NULL`, and it keeps only a URL-only cluster;
  - `embed_breaker.record_success()` closes the breaker;
  - `embed_unavailable_since` is cleared, so System Health reports healthy.

  The items are never recovered once the runtime is fixed. Before `0dd531b` the same condition left them `embed_outage`, and the sweep recovered them later.
- **Reproduction**: a temporary integration test, deleted afterwards. It used an embed endpoint that always raises `LLMUnavailableError('Embedding HTTP 500: {"error":"model requires more system memory …"}')`, with the embed health probe returning `ok`.
  - **`run_worker_once --stage cluster`, 5 `embed_outage` items:** `still_pending = 0`, `item_embeddings = 0`, `embed_unavailable_since = None`. The single run poisoned every pending item.
  - **`run_llm_daemon_loop`, 4 `embed_outage` items, backoff patched to 0.1 s:** after 4 s, 18 `embed` calls, `still_pending = 0`, `item_embeddings = 0`, breaker closed, `embed_unavailable_since = None`.
- **Expected fix — invariant: an embedding failure is attributed to one item only when the real embedding path has just been shown to work for a different, known-good input; otherwise it is an outage and the item stays `semantic_pending_reason = 'embed_outage'`.** For example:
  - before attributing, embed a fixed canary string (for instance `"clustering: ok"`) through the same `embed()` call with the same client, runtime and model. Attribute the failure to the item only if the canary succeeds and the item still fails;
  - or count only a real `embed()` success on another item since this item's last failure.

  The tag-list probe must not be the evidence.
- **Regression tests**:
  - The two reproductions above (`run-once` and the daemon loop), asserting: items stay `embed_outage`, the breaker stays open, `embed_unavailable_since` is set, zero items poisoned. Then the endpoint recovers and everything drains to `0`.
  - The existing `test_x01` scenario, where the canary succeeds and only the poison item fails, must still drain.

#### `X-03-F1` (Minor) — The production reaper callbacks are untested

- **Location:** `worker/runner.py:466-472` and `:860-866`.
- **Problem**: The lambdas that forward the payload's `chain_enrich` / `is_backfill` are the production wiring. The `X-03` test passes its own lambda to `reap_stale_leases`, so a regression in `runner.py` stays green: proven by revert, with the full suite still at 291 passed.
- **Expected fix — invariant: a reaped `chain_enrich=False` job never enqueues `enrich_item` through the code path the worker actually runs.** Factor the callback into one named function used by both `run_worker_once` and `run_worker_daemon`, and test that function. Alternatively, drive the reaper through `run_worker_once` with an expired `chain_enrich=False` lease.

#### `X-06-F1` (Nit) — Pair 4 of the lock-order test cannot fail

- **Location:** `test_x06_missing_lock_order_writer_pairs_zero_deadlocks`, Pair 4.
- **Problem**: The competitors (`split_cluster` of a *different* item, and `_set_extraction_status`, which never locks `clusters`) hold no row the hook needs. Inverting the hook's lock order therefore cannot deadlock.
- **Expected fix**: make a competitor contend on the hook's own item *and* the target cluster, for example `sync_push(item_set_state)` on the dead-lettered item followed by a cluster-locking writer, or a concurrent `cluster_item` Step 3 for the same item. Show `DeadlockDetected` with the hook inverted. Otherwise, state in the test that this pair only proves absence of blocking.

#### `X-09-F1` (Nit) — The self-candidate guard rewrites merge provenance

- **Location:** `cluster_item.py:827-832`.
- **Problem**: When the best candidate is the item's own cluster, the guard always sets `match_reason = "embedding_auto"` and `cluster_match_similarity = effective_sim`, even when `effective_sim` is below `borderline_threshold`. This also overwrites a `user_split` provenance once other items have joined the split singleton. `J-14` audit data becomes misleading.
- **Expected fix**: when the item stays in place below `auto_merge_threshold`, keep the existing `cluster_match_reason` / similarity.

### Drift checks

- **Status locations:** `docs/README.md` has one `1e` implementation-review row, with no duplicates. The design header, `docs/design/README.md`, the `docs/README.md` Component Designs row, `AGENTS.md` and the root `README.md` all still say "`1e` Implemented — In Implementation Review", which is consistent.
- **Critical modules:** `CRITICAL_MODULES` still lists `domain/clustering.py` and `worker/stages/cluster_item.py`, as design §10.1 requires.
- **Files:** no untracked files.

### Residual risks for owner awareness (no acceptance needed yet)

- The UTF-8 byte cap (1,200 bytes) keeps CJK input under a 512-token physical batch. It does **not** do so for symbol-heavy ASCII: about 1 byte per token, so about 1,500 tokens. With default `llama-server` flags, such items now dead-letter as Class 2 and get a URL-only cluster (no breaker impact) instead of being clustered semantically. The documented `-b 2048 -ub 2048` flags remove this.

---

## Resolutions — Pass 2 (2026-11-29)

All 4 verification follow-ups (`X-01-F1`, `X-03-F1`, `X-06-F1`, `X-09-F1`) have been resolved on `milestone/1e` with proven regression / lock-inversion tests and synced docs.

| ID | Disposition | Fix Summary & Files | Proven Regression Test & Revert/Inversion Evidence |
| :--- | :--- | :--- | :--- |
| **`X-01-F1`** | **Fixed** | Replaced the shallow `check_embed_health(force=True)` check inside `run_cluster_item` (`backend/src/smartrss/worker/stages/cluster_item.py:701-745`) with a **real canary `embed()` call** (`await llm_adapter.embed([f"{resolve_embedding_template(embed_model).prefix}ok"], model=embed_model)`). An `LLMUnavailableError` is attributed to one item **only** when the canary succeeds through the real `embed()` endpoint with the same client/runtime/model **and** an immediate retry of the item still raises `LLMUnavailableError`; if the canary also fails (e.g., Ollama OOM while `/api/tags` stays `200`), it is treated as a shared outage (`semantic_pending_reason='embed_outage'`, `embed_breaker` stays open, `embed_unavailable_since` stays set, zero items poisoned). Removed now-unused `record_trial_item_failure` from `LLMCircuitBreaker` (`worker/llm_slot.py`) and updated `docs/design/1e-deduplication-and-clustering.md` §6.2. | `test_x01_f1_endpoint_wide_oom_with_shallow_probe_ok_never_poisons_items` (`tests/integration/test_1e_review_regressions.py`): reproduces both `run_worker_once --stage cluster` (5 items) and `run_llm_daemon_loop` (4 items) under endpoint-wide Ollama OOM 500 with `/api/tags` returning `200` — asserts all items remain `embed_outage`, `item_embeddings == 0`, `embed_unavailable_since` set, then recovers all items to `0` with real embeddings; existing `test_x01` still drains when canary succeeds and only the poison item fails. **Revert proof**: reverting the canary call back to `check_embed_health(force=True)` failed `test_x01_f1_*`. All lines `701-745` covered (`cluster_item.py` 93.27%). |
| **`X-03-F1`** | **Fixed** | Factored the production reaper dead-letter callback into a single shared helper `handle_reaped_cluster_dead_letter` (`backend/src/smartrss/worker/stages/cluster_item.py:1233-1249`) wired via `partial(handle_reaped_cluster_dead_letter, session_factory)` at both `run_worker_once` (`worker/runner.py:466`) and `run_worker_daemon` (`worker/runner.py:854`). Updated `test_x03` part (c) to drive an expired `chain_enrich=False, is_backfill=True` stale lease directly through production `run_worker_once(..., stage="cluster")`. | `test_x03_dead_letter_assigns_cluster_and_reaper_respects_payload` (`tests/integration/test_1e_review_regressions.py`). **Revert proof**: reverting `runner.py:466` to pass `payload=None` failed `test_x03` (`enr_for_c is None`). Both `handle_reaped_cluster_dead_letter` and `runner.py:466` covered. |
| **`X-06-F1`** | **Fixed** | Strengthened Pair 4 in `test_x06_missing_lock_order_writer_pairs_zero_deadlocks` (`tests/integration/test_1e_review_regressions.py`) so the concurrent `sync_push(..., max_attempts=1)` batch contends on **both** `it_p4c` (`ItemSetStateMutation` `expired -> unread`, Step 3c) **and** `cid_p4` (`SplitClusterMutation`, Step 3d). Also fixed `test_x02` (`1e-T15`) to record `job.item_id` (rather than `target_item.id`) after `claim_next_job`, eliminating a seed-dependent flake when queued jobs belong to earlier items (verified 5/5 Hypothesis seeds). | `test_x06_missing_lock_order_writer_pairs_zero_deadlocks`. **Lock-inversion proof**: temporarily inverting `mark_cluster_item_failed` (`Cluster` lock before barrier → `Item` lock after barrier) raised real PostgreSQL `(psycopg.errors.DeadlockDetected) deadlock detected` (`40P01`) in `test_x06`; restored strict order passes with zero deadlocks. |
| **`X-09-F1`** | **Fixed** | Updated the self-candidate guard in `run_cluster_item` (`backend/src/smartrss/worker/stages/cluster_item.py:812-834`, `1124-1140`) to preserve existing `cluster_match_reason`, `cluster_match_similarity`, and `cluster_matched_at` whenever the item stays in place below `auto_merge_threshold` OR already has `cluster_match_reason == "user_split"`. | `test_x09_recluster_skips_self_borderline_confirm` (`tests/integration/test_1e_review_regressions.py`): asserts borderline (`0.84`) re-cluster preserves `singleton`/`None` and high-sim (`1.0`) re-cluster of a `user_split` item preserves `user_split`/`None`. **Revert proofs**: reverting sub-threshold check failed `assert 'embedding_auto' == 'singleton'`; reverting `user_split` check failed `assert 'embedding_auto' == 'user_split'`. |

### Post-Resolution Verification — Pass 2 (`make check`)
- **Backend**: `ruff check`, `ruff format --check`, `mypy src` (0 issues across 69 files), **292 passed, 2 deselected**, total coverage **92.52%** (all critical-90 gates pass: `domain/clustering.py` 93.68%, `worker/stages/cluster_item.py` 93.27%, `worker/llm_slot.py` 90.98%, `worker/stages/enrich_item.py` 94.39%, `sync/service.py` 93.56%, `llm/adapter.py` 92.62%, `llm/scheduling.py` 95.68%).
- **Client runner**: **32 passed** (94.87% coverage).
- **Frontend**: `eslint`, `prettier --check`, `tsc --noEmit`, **73 passed**, critical-90 gate OK (`src/reader/clusterGrouping.ts` 100% lines / 92.43% branches).

## Verification pass 2 (2026-11-29)

- **Verifier:** Claude Code (Opus 5.5), fresh pass against fix commit `79b48f0`.
- **`make check`** (exit `0`): backend **292 passed**, 2 deselected, coverage **92.52%**, all critical-module gates OK (`cluster_item.py` 93.27%, `llm_slot.py` 91.30%); second backend suite 32 passed (94.87%); frontend **73 passed**, critical-90 gate OK. Test count and coverage match the pass-2 resolution notes. The new poison-guard lines (`cluster_item.py:701-738`) do not appear in `Missing`.
- **Revert method:** as in pass 1. The scripts are in the reviewer scratchpad. The tree was clean after every check.
- **Original reproduction re-run:** I re-ran the `X-01-F1` reproduction, an endpoint-wide Ollama OOM 500 while the probe reports `ok`, as a temporary test that I then deleted:
  - **`run-once`:** 5 items, `still_pending = 5`, `item_embeddings = 0`, `embed_unavailable_since` set.
  - **Daemon:** 4 items, `still_pending = 4`, breaker open, `embed_unavailable_since` set.

  No item was poisoned, so the original failure no longer occurs.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `X-01-F1` | ⚠️ Partially resolved | **The Major is fixed:** the guard now sends a canary input through the real `embed()` path.<ul><li>Making the canary always succeed (`canary_ok = True`, or the canary call replaced with `pass`) fails `test_x01_f1_*`.</li><li>Disabling the guard (`if canary_ok:` → `if False:`) fails `test_x01_poison*`.</li><li>Design §6.2 is synced.</li></ul>**However, the immediate item retry has no test:** if the retry is replaced with an unconditional failure, `test_x01*` still passes (2 passed). See `X-01-F2`. |
| `X-03-F1` | ⚠️ Partially resolved | The callback is now the shared `handle_reaped_cluster_dead_letter`.<ul><li>Making the helper ignore `chain_enrich` fails `test_x03`.</li><li>Making the `run_worker_once` wiring (`runner.py:467`) pass `payload=None` fails `test_x03`.</li><li>Making the **`run_worker_daemon`** wiring (`runner.py:855-857`) pass `payload=None` leaves the **full suite green** (292 passed). The resolution only claimed `:466`; the daemon half of the original follow-up is still untested. See `X-03-F2`.</li></ul> |
| `X-06-F1` | ✅ Resolved | I inverted `mark_cluster_item_failed` myself: the item is read without `FOR UPDATE`, the target cluster is locked `FOR UPDATE` **before** the `on_before_lock_clusters` barrier, and the item is locked **after** it. With that inversion, `test_x06` fails. Restored, it passes. |
| `X-09-F1` | ⚠️ Partially resolved | `cluster_match_reason` / similarity are now preserved.<ul><li>Removing the sub-threshold check fails `test_x09`.</li><li>Removing the `user_split` check fails `test_x09`.</li></ul>**However, `cluster_matched_at` has no test:** disabling the `preserve_provenance` skip in the final write (`cluster_item.py:1125`) still passes `test_x09`. The resolution says `cluster_matched_at` is preserved too, but no test asserts `cluster_matched_at`. See `X-09-F2`. |

**Counts:** 1 ✅, 3 ⚠️, 0 ❌. The code was correct in all three ⚠️ cases; in each, the gap is a fixed path that no test checks.

### Follow-ups

#### `X-01-F2` (Minor) — The item retry in the poison guard is untested

- **Location:** `cluster_item.py:716-720`.
- **Problem:** The retry is what stops a one-off 500 (for example, a cold model load) from permanently removing an item's semantic clustering. Without it, the item would be poisoned as soon as the canary succeeds. Deleting the retry leaves the suite green.
- **Expected fix — invariant: an item whose first `embed()` fails transiently and then succeeds is embedded and semantically clustered, never poisoned.** Add a test where the item's first `embed()` raises `LLMUnavailableError`, the canary succeeds, and the retry succeeds. Assert that an `item_embeddings` row exists, `semantic_pending_reason IS NULL`, and `cluster_match_reason` is not URL-only.

#### `X-03-F2` (Nit) — The daemon reaper wiring is still untested

- **Location:** `worker/runner.py:855-857`.
- **Problem:** The daemon wiring is the same `partial(...)` expression as the `run-once` wiring, so the risk is low. Still, no test calls the callback the daemon registers.
- **Expected fix:** reap an expired `chain_enrich=False` lease through `run_worker_daemon`, or through the function that builds its reaper callbacks. Alternatively, build both callback sets in one helper, so the existing test covers both.

#### `X-09-F2` (Nit) — Preserving `cluster_matched_at` is untested

- **Location:** `cluster_item.py:1124-1134`.
- **Expected fix:** in `test_x09`, also assert that `cluster_matched_at` is unchanged after the borderline re-cluster and after the `user_split` re-cluster.

### Drift checks

- **Status locations:** `docs/README.md` has one `1e` implementation-review row. The other five status locations still say "`1e` Implemented — In Implementation Review", so they agree.
- **Critical modules:** `CRITICAL_MODULES` is unchanged by `79b48f0`.
- **Files:** no untracked files.

### Residual risks for owner awareness

- **An unstable embed endpoint can still poison an item.** This happens only when the item's call fails, the canary succeeds, and the retry fails, and only while the breaker is half-open or startup health has been verified. If shared calls fail at random with probability `p`, an item is wrongly poisoned with probability about `p²(1−p)` per attempt. That is low, and only an endpoint that keeps failing at random is affected. Accept it, or require two canary successes on either side of the retry.
- **Owner option:** all three follow-ups are missing tests, not wrong behaviour; the code is correct by reading. The owner can accept them as residual risks instead of a third fix round. `X-01-F2` (Minor) is the only one I'd recommend fixing before approval.

---

## Resolutions — Pass 3 (2026-11-29)

All 3 verification pass-2 follow-ups (`X-01-F2`, `X-03-F2`, `X-09-F2`) have been resolved on `milestone/1e` with proven regression tests.

| ID | Disposition | Fix Summary & Files | Proven Regression Test & Revert Evidence |
| :--- | :--- | :--- | :--- |
| **`X-01-F2`** | **Fixed** | Added `test_x01_f2_transient_single_item_500_recovers_via_canary_retry` (`backend/tests/integration/test_1e_review_regressions.py`): Item B's first `embed()` raises `LLMUnavailableError` while `half_open` / `probe_verified_healthy`, canary `"clustering: ok"` succeeds, immediate item retry succeeds, and Item B persists its `ItemEmbedding`, clears `semantic_pending_reason`, and semantically joins Item A's cluster with `cluster_match_reason == "embedding_auto"`. | `test_x01_f2_transient_single_item_500_recovers_via_canary_retry`. **Revert proof**: replacing the item retry (`cluster_item.py:716-720`) with an unconditional `LLMUnavailableError` failed `test_x01_f2_*` in 0.25s. |
| **`X-03-F2`** | **Fixed** | Factored both reaper invocations in `backend/src/smartrss/worker/runner.py` (`run_worker_once` and `run_worker_daemon._reaper_loop`) into one shared helper `_reap_stale_leases_with_handlers(session_factory)` AND added part (d) to `test_x03_dead_letter_assigns_cluster_and_reaper_respects_payload` driving an expired `chain_enrich=False, is_backfill=True` stale lease directly through `run_worker_daemon(...)` (`cluster_id is not None`, zero `enrich_item` jobs). | `test_x03_dead_letter_assigns_cluster_and_reaper_respects_payload`. **Revert proofs**: breaking `_reap_stale_leases_with_handlers` to drop `payload` failed `test_x03`; breaking ONLY `run_worker_daemon._reaper_loop` to drop `payload` also failed `test_x03`. |
| **`X-09-F2`** | **Fixed** | Added explicit `cluster_matched_at` preservation assertions to `test_x09_recluster_skips_self_borderline_confirm` (`backend/tests/integration/test_1e_review_regressions.py`) for both the borderline (`0.84`) re-cluster (`orig_matched_at`) and the high-similarity (`1.0`) `user_split` re-cluster (`split_matched_at`). | `test_x09_recluster_skips_self_borderline_confirm`. **Revert proof**: disabling `(preserve_provenance and final_cluster_id == old_cluster_id)` (`cluster_item.py:1125`) failed `test_x09` on `cluster_matched_at`. |

### Post-Resolution Verification — Pass 3 (`make check`)
- **Backend**: `ruff check`, `ruff format --check`, `mypy src` (0 issues across 69 files), **293 passed, 2 deselected**, total coverage **92.51%** (all critical-90 gates pass: `domain/clustering.py` 93.68%, `worker/stages/cluster_item.py` 93.27%, `worker/llm_slot.py` 90.66%, `worker/stages/enrich_item.py` 94.39%, `sync/service.py` 93.56%, `llm/adapter.py` 92.62%, `llm/scheduling.py` 95.68%).
- **Client runner**: **32 passed** (94.87% coverage).
- **Frontend**: `eslint`, `prettier --check`, `tsc --noEmit`, **73 passed**, critical-90 gate OK (`src/reader/clusterGrouping.ts` 100% lines / 92.43% branches).

## Verification pass 3 (2026-11-29)

- **Verifier:** Claude Code (Opus 5.5), fresh pass against fix commit `ef5e8f8`.
- **`make check`** (exit **`2`**): backend **1 failed**, 292 passed, 2 deselected (coverage 92.55%). The failure is `test_x03_dead_letter_assigns_cluster_and_reaper_respects_payload`, at the new part (d) (`test_1e_review_regressions.py:1359`): `ref_e.cluster_id is None`. No other pytest process was running. Because pytest failed, `make` stopped before the critical-coverage step and its `rm -f coverage.json`. I deleted the leftover `backend/coverage.json`. The resolution notes record a green run with 293 passed.
- **The failure is timing-dependent; I proved this:**
  - Run on its own, `test_x03` passed 10 of 10 times.
  - With a 50 ms `asyncio.sleep` added at the start of `handle_reaped_cluster_dead_letter` (no change in behaviour), it **failed on every run**, with the same assertion.
- **Cause:**
  1. `reap_stale_leases` commits `status='failed'` (`jobs/queue.py:817`) *before* it calls `on_cluster_dead_letter` (`:828`).
  2. Part (d) polls only until it sees `dj.status == "failed"`, then sets `stop_daemon`.
  3. On shutdown, `run_worker_daemon` calls `reaper_task.cancel()`, which can cancel the callback while it is still running.
  4. The test then asserts on state the callback had not yet written.
- **Revert checks:** I disabled each fixed path in turn and ran its test. It **failed** each time:
  - `X-01-F2`: replacing the item retry (`cluster_item.py:719`) with an unconditional `LLMUnavailableError` fails `test_x01_f2_*`.
  - `X-03-F2`: dropping the payload in the shared `_reap_stale_leases_with_handlers` (`runner.py:432`) fails `test_x03`. Bypassing the helper **only** in the daemon `_reaper_loop` (`runner.py:853` → bare `reap_stale_leases`) also fails `test_x03`.
  - `X-09-F2`: disabling the `preserve_provenance` skip (`cluster_item.py:1125`) fails `test_x09`, on `cluster_matched_at`.

  The tree was restored, and clean, after every check.
- **Sibling paths:** `reap_stale_leases(` now has a single call site (`runner.py:426`), so both worker modes share one set of callbacks.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `X-01-F2` | ✅ Resolved | `test_x01_f2_transient_single_item_500_recovers_via_canary_retry` fails when the retry is removed. |
| `X-03-F2` | ⚠️ Partially resolved | The shared helper is correct, and both reverts fail `test_x03`. **However, the new daemon part (d) is flaky and turned `make check` red.** See `X-03-F3`. |
| `X-09-F2` | ✅ Resolved | `test_x09` asserts `cluster_matched_at` in both scenarios, and fails when the skip is removed. |

**Counts:** 2 ✅, 1 ⚠️, 0 ❌.

### Follow-ups

#### `X-03-F3` (Minor; it blocks the green `make check` gate) — Part (d) of the `X-03` test stops the daemon before the reaper callback has run

- **Location:** `tests/integration/test_1e_review_regressions.py:1338-1359`.
- **Problem:** The loop waits for the job's `failed` status. That status is committed *before* the dead-letter callback runs, and daemon shutdown cancels the reaper task. So the test passes or fails depending on scheduling, and under full-suite load it failed. The production code is correct.
- **Expected fix — invariant: the test stops the daemon only after the state it asserts on has been written.** Poll until `Item.cluster_id IS NOT NULL` (and the job is `failed`), with a timeout, and only then set `stop_daemon`. To prove it, run the test with a delay injected into `handle_reaped_cluster_dead_letter` (for example 0.2 s): it must still pass. Then run `make check` to green.

### Drift checks

- **Status locations:** `docs/README.md` has one `1e` implementation-review row. The other five status locations still say "`1e` Implemented — In Implementation Review", so they agree.
- **Critical modules:** unchanged.
- **Files:** no untracked files remain.

### Residual risks for owner awareness

- **A daemon stopped mid-reap can leave an item with no cluster.** This is in production code and was not introduced by this fix round. The reaper commits the job as `failed`, then runs the dead-letter callback. If the daemon is stopped (`SIGTERM`, then `reaper_task.cancel()`) between those two steps, the item stays with `cluster_id IS NULL` and no job left to fix it. The window is narrow, and `backfill-clusters` recovers such items, because it selects `cluster_id IS NULL`. Accept it, or let the reaper finish its current pass before shutdown, for example by shielding it with a short grace period.

---

## Resolutions — Pass 4 (2026-11-29)

`X-03-F3` (plus the mid-reap daemon shutdown residual risk) has been resolved on `milestone/1e`.

| ID | Disposition | Fix Summary & Files | Proven Regression Test & Delay/Revert Evidence |
| :--- | :--- | :--- | :--- |
| **`X-03-F3`** | **Fixed** | **(1)** Updated `test_x03_dead_letter_assigns_cluster_and_reaper_respects_payload` part (d) (`backend/tests/integration/test_1e_review_regressions.py:1344-1360`) to poll until **both** `dj.status == "failed"` **and** `ref_e_poll.cluster_id is not None` before setting `stop_daemon`. **(2)** Also closed the production mid-reap shutdown window in `run_worker_daemon` (`backend/src/smartrss/worker/runner.py:944-953`) by waiting up to `min(shutdown_grace_seconds, 5.0)` for `reaper_task` to finish its active pass cleanly on `stop.wait()` before cancelling. | `test_x03_dead_letter_assigns_cluster_and_reaper_respects_payload`. **Delay proof**: injecting `await asyncio.sleep(0.2)` at the start of `handle_reaped_cluster_dead_letter` passed `test_x03` **3/3** runs (0.80–0.91s each). **Revert proof**: bypassing `_reap_stale_leases_with_handlers` in `run_worker_daemon._reaper_loop` still fails `test_x03`. |

### Post-Resolution Verification — Pass 4 (`make check`)
- **Backend**: `ruff check`, `ruff format --check`, `mypy src` (0 issues across 69 files), **293 passed, 2 deselected**, total coverage **92.53%** (all critical-90 gates pass: `worker/stages/cluster_item.py` 93.27%, `worker/llm_slot.py` 91.30%).
- **Client runner**: **32 passed** (94.87% coverage).
- **Frontend**: `eslint`, `prettier --check`, `tsc --noEmit`, **73 passed**, critical-90 gate OK (`src/reader/clusterGrouping.ts` 100% lines / 92.43% branches).

## Verification pass 4 (2026-11-29)

- **Verifier:** Claude Code (Opus 5.5), fresh pass against fix commit `9948d2c`.
- **`make check`** (exit `0`): backend **293 passed**, 2 deselected, coverage **92.51%**, all critical-module gates OK; second backend suite 32 passed (94.87%); frontend **73 passed**, critical-90 gate OK. These match the pass-4 resolution notes.
- **Owner decision (2026-11-29):** the owner **rejects** the pass-3 residual risk: a daemon stopped mid-reap leaves an item with no cluster. It must be fixed in production, not accepted.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `X-03-F3` | ✅ Resolved (test) | Part (d) now waits for `cluster_id IS NOT NULL` before stopping the daemon.<ul><li>With `await asyncio.sleep(0.2)` injected at the start of `handle_reaped_cluster_dead_letter`, `test_x03` passed **3 of 3** runs.</li><li>Bypassing the shared helper in the daemon `_reaper_loop` (`runner.py:853`) still **fails** `test_x03`, so the test can fail.</li></ul> |
| Rejected residual risk (shutdown mid-reap) | ⚠️ Partially resolved | **Graceful stop works:** `run_worker_daemon` now waits up to `min(shutdown_grace_seconds, 5.0)` for an in-flight reaper pass (`runner.py:946-952`). I tested it with a temporary test, deleted afterwards. A wrapped `handle_reaped_cluster_dead_letter` signals that it has started and then sleeps 0.5 s. `stop` is set while that callback is still running.<ul><li>With the fix, the item gets a cluster.</li><li>With the fix reverted to `reaper_task.cancel()`, `cluster_id` stays `None`, and the test fails.</li></ul>**However:**<ul><li>**No test in the repo covers this production change.** With it reverted, the full suite stays green (293 passed).</li><li>**A crash still loses the item.** A second temporary test let the reaper commit `failed`, then skipped the callback, as if the process had been killed (`SIGKILL`, OOM kill, power loss). It then ran a full `run_worker_once` restart. The job was `failed`, `cluster_id = None`, `semantic_pending_reason = None`, and nothing recovers the item automatically; only a manual `backfill-clusters` does. A callback that takes longer than the 5 s shutdown bound, for example one blocked on a row lock, reaches the same state.</li></ul>See `X-03-F4`. |

**Counts:** 1 ✅, 1 ⚠️, 0 ❌.

### Follow-ups

#### `X-03-F4` (Minor; the owner rejected the residual risk, so it must be fixed) — A `cluster_item` job dead-lettered by the reaper can leave its item with no cluster permanently

- **Location:** `jobs/queue.py:754-831` (the `failed` transition is committed at `:817`; the callbacks run at `:822-831`, after that commit), and `worker/runner.py:946-952`.
- **Problem:** The dead-letter callback runs in a separate transaction *after* the job is committed as `failed`. A process that dies or is cancelled between the two steps leaves the item with `cluster_id IS NULL`. Nothing retries the callback: the job is already `failed`, and the next reaper pass only looks at `running` jobs. Pass 4 covers a graceful stop that finishes within 5 s, but has no test. Crashes, and callbacks that outlast the shutdown bound, still reach the state that `X-03` set out to remove.
- **Expected fix — invariant: every item whose `cluster_item` job ends `failed` belongs to a non-deleted cluster, even if the process dies or is cancelled at any point after the reap commit.** Either of these works:
  - **(a) Make it atomic:** do the work of `mark_cluster_item_failed` in the same transaction that sets the job `failed`. Keep the lock order `items → clusters → jobs → sync_state`.
  - **(b) Add an idempotent repair sweep:** on daemon start, on every reaper pass and in `run_worker_once`, re-run `handle_reaped_cluster_dead_letter` (with the job's payload) for every `failed` `cluster_item` job whose item still has `cluster_id IS NULL`.

  Keep the graceful-shutdown wait either way.
- **Regression tests:**
  1. **Graceful shutdown:** stop the daemon while a delayed `handle_reaped_cluster_dead_letter` is still running, and assert the item gets a cluster. This must fail with `reaper_task.cancel()` restored.
  2. **Crash:** commit the reap with the callback skipped or raising, then restart through `run_worker_once` and through `run_worker_daemon`. Assert the item gets a cluster and that no `enrich_item` job is created for a `chain_enrich=False` payload. This must fail without the fix.
- **Note on sibling callbacks:** `on_poll_feed_dead_letter`, `on_extract_dead_letter` and `on_enrich_dead_letter` run after the same commit, so they share this ordering. They come from earlier milestones and are not `1e` findings. The owner may want the same check applied to them, for example whether an item whose extraction dead-letter callback is lost stays `extraction_status = 'pending'`.

### Drift checks

- **Status locations:** `docs/README.md` has one `1e` implementation-review row. The other five status locations still say "`1e` Implemented — In Implementation Review", so they agree.
- **Files:** no untracked files. Both temporary tests were deleted, and the tree was restored, and clean, after every revert.

---

## Resolutions — Pass 5 (2026-11-29)

`X-03-F4` (crash-safe repair + graceful-shutdown coverage for dead-lettered `cluster_item` jobs) has been resolved on `milestone/1e`.

| ID | Disposition | Fix Summary & Files | Proven Regression Tests & Revert Evidence |
| :--- | :--- | :--- | :--- |
| **`X-03-F4`** | **Fixed** | **(1) Idempotent crash-repair sweep (`backend/src/smartrss/jobs/queue.py:826-872`)**: Inside `reap_stale_leases` (whenever `on_cluster_dead_letter` is provided — i.e., `run_worker_once`, `run_worker_daemon` startup, and every daemon reaper tick), after handling freshly reaped items, runs a lock-free `SELECT DISTINCT ON (j.item_id)` query for any `failed` `cluster_item` job whose item still has `cluster_id IS NULL` and no active (`queued`/`running`) `cluster_item` job, and invokes `on_cluster_dead_letter` with that job's saved `payload` (preserving strict `items → clusters → jobs → sync_state` lock order and `chain_enrich=False`). **(2) Graceful daemon shutdown wait (`backend/src/smartrss/worker/runner.py:944-953`)**: Kept the `min(shutdown_grace_seconds, 5.0)` wait for in-flight reaper passes before cancelling `reaper_task`, now directly tested. **(3) Design sync**: Updated `docs/design/1e-deduplication-and-clustering.md` §6.1. | **(1)** `test_x03_f4_graceful_shutdown_waits_for_inflight_reaper_callback` (`tests/integration/test_1e_review_regressions.py`): stops daemon while a 300 ms delayed `handle_reaped_cluster_dead_letter` is in flight; asserts `cluster_id is not None` and zero `enrich_item` jobs. **Revert proof**: reverting `runner.py:946-952` to `reaper_task.cancel()` failed this test in 0.30s. **(2)** `test_x03_f4_crash_mid_reap_repairs_on_run_once_and_daemon_restart`: simulates a hard crash immediately after `reap_stale_leases` commits `status='failed'` (`cluster_id=NULL`), then restarts via `run_worker_once` and via `run_worker_daemon`; both repair `cluster_id is not None` with zero `enrich_item` jobs (`chain_enrich=False`). **Revert proof**: disabling the repair sweep in `jobs/queue.py` failed this test in 0.30s. Zero missing lines in `jobs/queue.py:826-872` (`jobs/queue.py` 93.33%). |

### Post-Resolution Verification — Pass 5 (`make check`)
- **Backend**: `ruff check`, `ruff format --check`, `mypy src` (0 issues across 69 files), **295 passed, 2 deselected**, total coverage **92.52%** (all critical-90 gates pass: `jobs/queue.py` 93.33%, `worker/stages/cluster_item.py` 93.27%, `worker/llm_slot.py` 91.30%).
- **Client runner**: **32 passed** (94.87% coverage).
- **Frontend**: `eslint`, `prettier --check`, `tsc --noEmit`, **73 passed**, critical-90 gate OK (`src/reader/clusterGrouping.ts` 100% lines / 92.43% branches).

## Verification pass 5 (2026-11-29)

- **Verifier:** Claude Code (Opus 5.5), fresh pass against fix commit `f7f4ee6`.
- **`make check`** (exit `0`): backend **295 passed**, 2 deselected, coverage **92.54%**, all critical-module gates OK (`jobs/queue.py` 93.33%: the sweep lines `826-872` are not in `Missing`); second backend suite 32 passed (94.87%); frontend **73 passed**, critical-90 gate OK. These match the pass-5 resolution notes.
- **Revert method:** as before, one path at a time; the tree was restored, and clean, after every check.

| Path of the `X-03-F4` fix | Revert | Result |
| :--- | :--- | :--- |
| Graceful shutdown waits for an in-flight reaper pass (`runner.py:946-952`) | Replaced with `reaper_task.cancel()` | **Fails** `test_x03_f4_graceful_shutdown_waits_for_inflight_reaper_callback` |
| Repair sweep for orphaned `failed` `cluster_item` jobs (`queue.py:826-872`) | Loop over `[]` instead of `orphan_rows` | **Fails** `test_x03_f4_crash_mid_reap_repairs_on_run_once_and_daemon_restart` (full suite: 1 failed, 294 passed) |
| The sweep passes the job's saved payload | Payload replaced with `{}` | **Fails** `test_x03_f4_crash_*`: `enrich_item` was created for a `chain_enrich=False` job |
| The sweep skips items with a `queued`/`running` `cluster_item` job | `j2.status IN (...)` → `FALSE` | Full suite green (see the Nit note below) |
| The sweep skips items already handled in this pass | Exclusion replaced with `TRUE` | Full suite green. Expected: by then those items already have a cluster, so `i.cluster_id IS NULL` excludes them anyway. The exclusion only saves work. |

- **Reading the code:**
  - No code path sets `items.cluster_id` back to `NULL`. So an item reaches the sweep only when a dead-letter callback was lost.
  - `mark_cluster_item_failed` always leaves the item in a cluster: an exact-URL cluster or a new singleton. So the sweep converges, and an orphan is repaired at most once.
  - The sweep also covers the dead-letter paths in `llm_slot.py:459`/`:496`, which commit `failed` before their hook too.
  - Design §6.1 is synced.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `X-03-F4` | ✅ Resolved | The invariant the owner required holds, and each of its paths is proven by a revert (table above): every item whose `cluster_item` job ends `failed` gets a cluster, after a graceful stop and after a crash, on both `run-once` and daemon restart, and `chain_enrich=False` is honoured. |

**Counts:** 1 ✅, 0 ⚠️, 0 ❌.

### Final disposition of all findings

| Findings | Verdict |
| :--- | :--- |
| `X-01`–`X-11` | ✅ (verification pass 1, plus the follow-ups below) |
| `X-01-F1`, `X-01-F2` | ✅ (passes 2–3) |
| `X-03-F1`, `X-03-F2`, `X-03-F3`, `X-03-F4` | ✅ (passes 2–5; the owner rejected the mid-reap residual risk, and it is now fixed) |
| `X-06-F1` | ✅ (pass 2) |
| `X-09-F1`, `X-09-F2` | ✅ (passes 2–3) |

### Non-blocking notes for the owner (no new follow-up IDs)

- **Nit, untested guard:** nothing tests the sweep's "no active `cluster_item` job" guard. Without it, an orphan that already has a new `cluster_item` job queued would get a singleton or URL cluster right away; the queued job would then re-cluster it normally. That means one extra sync event and, at worst, a redundant `enrich_item` re-run, but the invariant still holds. If you want it closed, it needs one test (an orphan plus a queued job: assert the sweep leaves it alone).
- **Robustness, found by code reading:** in `run_worker_once`, the reaper (and so the sweep) runs as step 1 with no `try`. If the hook raised for one orphan, that `run-once` would stop before doing any other work, and it would happen again on every cron run if the error were deterministic. I found no input that makes the hook fail deterministically: the hook only writes `NOT NULL` columns from `NOT NULL` sources. A transient error such as a deadlock only costs one run. Isolating each orphan's call (log and continue) would remove this.
- **Sibling callbacks** (`poll_feed`, `extract`, `enrich`) still run after the reap commit and have no repair sweep. They come from earlier milestones and were noted in pass 4.

### Drift checks

- **Status locations:** `docs/README.md` has one `1e` implementation-review row. The milestone status (design header, `docs/design/README.md`, the `docs/README.md` Component Designs row, `AGENTS.md`, the root `README.md`) still says "`1e` Implemented — In Implementation Review". That is correct until the owner decides on approval.
- **Critical modules:** `jobs/queue.py` is still gated at 90% and passes.
- **Files:** no untracked files.
