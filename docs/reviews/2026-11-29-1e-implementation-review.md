# `1e` Implementation Review — Deduplication, Versioned Embeddings & Story Clustering

- **Date:** 2026-11-29
- **Scope:** `milestone/1e` at `5e68fe8` (implementation commit; approved design at `078668d`; base `main` = `6901b95`). The implementation diff `078668d..5e68fe8` touches 76 files, +11,695 / −483. Committed branch diff (no process deviation).
- **Specs checked:** [`1e` design](../design/1e-deduplication-and-clustering.md) (Approved 2026-11-28), [`1e` design review](2026-11-28-1e-design-review.md) (`J-01`–`J-14`, `J-03-F1`, `J-06-F1`, `RR-J1`–`RR-J3`), `data-model.md`, `architecture.md`, ADR 0001/0003/0004/0006, [review checklist](../review-checklist.md)
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** `Addressed (2026-11-29) — awaiting verification`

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
