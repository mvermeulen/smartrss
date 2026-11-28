# `1d` Implementation Review — LLM Adapter, Enrichment, Prompt/Profile Config & Scheduling

- **Date:** 2026-11-28
- **Scope:** `milestone/1d` at `5ffe936` (base `main` = `5de122b`); 74 files, +12,975 / −433. Committed branch diff (no process deviation).
- **Specs checked:** [`1d` design](../design/1d-llm-adapter-and-enrichment.md) (Approved 2026-11-28), [`1d` design review](2026-11-28-1d-design-review.md), `data-model.md`, `architecture.md`, ADR 0001/0003/0006, [review checklist](../review-checklist.md)
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** `Addressed (2026-11-28) — awaiting verification`

## Review outcome

**What's solid**:
- The lock order (`items → jobs → sync_state`) is implemented. The `1d-T09d` test is proven able to fail: with the enrich write transaction reordered to jobs→items and the barrier between the two locks, it fails with `DeadlockDetected`; on the real code it passes.
- Lease fencing holds: `complete_job_with_payload` uses `RETURNING payload`, and Step B rolls back with zero writes when the lease is lost.
- Requeue hygiene (`W-02-F1`) is applied on all four requeue paths.
- `run-once` drain accounting is gated, `trust_env=False` is set, the 1 MiB streaming cap and refused redirects are in place, and the `advisory_session_lock` commit (`W-17`) is done.
- Prompt seeding is non-clobbering, and the XML nonce fences are code-enforced.
- The live probe resolved the `W-07-F1` residual favourably (see Verification).

**Main risk**: the slot circuit breaker closes on a health probe (`GET /api/tags`) that never exercises the failing path. As a result, the `W-01-F1` guard against a config-wide `400` only delays the dead-lettering: the whole backlog is still dead-lettered, about one item per breaker cycle.

| Severity | Count |
| :--- | :--- |
| Blocker | 0 |
| Major | 1 |
| Minor | 3 |
| Nit | 4 |

**Recommendation**: fix `H-01` (with a regression test that drives `run_llm_daemon_loop` and fails without the fix) before the owner's approval decision. `H-02`–`H-04` should be fixed in the same pass. The nits are optional.

## Major

### H-01 — Breaker closes on a healthy `/api/tags`, so a config-wide `400` still dead-letters the whole backlog (*verified by reproduction*)
- **Location:**
  - `worker/llm_slot.py:509-512`: the daemon probes `check_llm_health(force=True)`, and on `ok` calls `record_success()` and `clear_worker_llm_outage()`.
  - `LLMCircuitBreaker.record_success`: clears `last_client_error_sig` and `consecutive_failures`.
  - `llm/adapter.py:587-656`: the probe checks only `LLM_CHAT_MODEL`.
- **Problem:** design §4.3 says the client-error signature is "cleared on any successful enrichment". Instead, a passing health probe clears it, along with the backoff counter. A config-wide `400` (for example an older Ollama rejecting `format`) leaves `/api/tags` healthy, so every breaker cycle plays out the same way:
  1. The probe passes and the breaker closes.
  2. Item A gets the `400` and is dead-lettered as an "isolated" error.
  3. Item B gets the same `400`, which escalates and reopens the breaker.
  4. Next cycle, B is retried first and becomes the new "isolated" dead-letter.

  The backoff never grows past 30 s, so the backlog dead-letters at roughly 120 items/hour. Two related effects:
  - **Outage timestamp keeps resetting:** `llm_unavailable_since` is cleared and set again every cycle, so the UI's "unreachable since" time is wrong.
  - **Same 30 s churn for other errors:** a missing prompt `model_override` (the probe only checks `LLM_CHAT_MODEL`) or a chat-only `500` cycles the same way, with no backoff escalation.
- **Reproduction:**
  - **Test:** a temporary test ran `run_llm_daemon_loop` with `BREAKER_BACKOFF_SECONDS` patched to 0 and a fake adapter returning the same `400` for every item, with health `ok`.
  - **Result:** **10 of 10** queued items were dead-lettered (expected ≤ 1).
  - **Code:** saved at `/tmp/claude-1000/-home-mev-source-smartrss/d3c32f51-1f1b-44e6-a8af-874b5409cb3e/scratchpad/test_zz_review_repro.py`, then removed from the tree.
  - **Why the suite misses it:** `1d-T10d` drives `execute_enrich_job_with_breaker` by hand and never runs the probe/recovery loop.
- **Fix:**
  - **Half-open trial:** after a passing probe, let exactly one trial job through. Call `record_success()` (and clear the outage columns) only when an enrichment actually succeeds.
  - **Keep the escalation state:** preserve `last_client_error_sig` and `consecutive_failures` across probes, so a repeat failure escalates the backoff instead of dead-lettering.
  - **Probe the effective model:** check `LLM_CHAT_MODEL` and any active `model_override`.
- **Regression test:** daemon-loop scenarios for an identical `400` (≤ 1 dead-letter across ≥ 3 breaker cycles, backoff increasing), a missing override model, and a chat-only `500`; `llm_unavailable_since` must stay stable across cycles.

## Minor

### H-02 — An unbounded `enrichment_user` template (or a small server `n_ctx`) dead-letters every item as "item-deterministic" (*verified live*)
- **Location:**
  - `llm/prompts.py:177-197`: `validate_prompt_template` checks only placeholders for `enrichment_user`.
  - `api/routes/prompts.py:38`: shows a 300-token `budget_tokens` but never enforces it.
- **Problem:**
  - **Template path:** the template text is never truncated. A template of more than about 5,000 tokens pushes every prompt past `num_ctx − max_output`. `LLMContextTruncatedError` and `LLMContextLengthError` are Class 2 (`permanent=True`), so every item dead-letters in one attempt. That is the backlog-wide dead-letter the owner's `Q-4` decision ruled out, here caused by configuration rather than an outage.
  - **Small server context:** the same thing happens when llama-server reports a small per-slot `n_ctx` (for example `-c 4096 -np 4`). In that case `prompt_budget` is clamped to 1024 and the fixed sections alone overflow.
  - **System cap:** the cap covers `template_text` only, not "template + suffix" as §5.3 states.
- **Reproduction:** run against the local Ollama 0.40.18 with `qwen3.5:35b-a3b-q8_0-ctx256k`, using a padded user template. Ollama truncated the prompt to 7,294 tokens and the adapter raised `LLMContextTruncatedError` (threshold 7168).
- **Fix:**
  - **Write-time cap:** have `PUT /api/v1/prompts/enrichment_user` return `422` when the template's non-placeholder text exceeds `USER_TEMPLATE_GUIDANCE_TOKENS`.
  - **Classify overflow by cause:** when the fixed sections (system + template + instructions + profile + metadata) already exceed the budget before any article text, treat it as Class 1 `client_error`/config, not a per-item failure.
- **Tests:** a `422` API test, and a test that a fixed-section overflow does not dead-letter.

### H-03 — Poll-time item updates rebuild `search_vector` without the enrichment terms (*found by code reading*)
- **Location:** `worker/stages/poll_feed.py` (existing-entry update, around line 806). It builds `SearchVectorInput(...)` without `tldr`/`takeaways`/`tags`, and `rebuild_items_search_vectors_batch` (`search/fts.py:188`) doesn't load them.
- **Problem:** when the `entry_hash` of an enriched item changes, its TL;DR, takeaways and tags drop out of FTS. If the item is read, or its feed is muted, the background re-enrich is skipped (§6.4 `Q-2`), so the terms stay lost until `smartrss search reindex`. `_set_extraction_status` and `reindex_all_items` both preserve the terms; this path doesn't. `1d-T12` doesn't cover it.
- **Fix:** batch-load the current enrichment and tags (reuse `_load_batch_enrichment_and_tags`) in the poll update path.
- **Test:** enrich an item, poll an updated entry, and assert that an FTS search for a tag or `tldr` term still matches.

### H-04 — `1d-T05` fixtures are hand-authored, and `1d-T16` results and host hardware aren't recorded
- **Problem:**
  - **Fixtures:** §10.2 requires `1d-T05` fixtures "recorded from real servers" (`T7`). The boundary tests build inline `MockTransport` payloads, and `backend/tests/fixtures/` has no Ollama or llama.cpp recordings, so the llama.cpp `timings`/`usage`/`/props` shapes are still assumptions.
  - **Benchmark record:** the commit message claims `1d-T16` passed (10/10, 47.9 tok/s, 25.8 min/day). Neither the design nor the README records the result, and `test_1d_live_llm.py` doesn't capture the host CPU/GPU, which the owner's test-hardware note (§11) requires. The planned parse-retry call is also absent.
- **Fix:**
  - **Fixtures:** record at least one success and one warm-cache response per runtime into `tests/fixtures/llm/` and load them in `1d-T05`.
  - **Benchmark record:** make `1d-T16` print the host CPU/GPU, and record its results (marked "provisional on the 495") in the design's §11 or §10.2.

## Nits

- **H-05:** `GET /api/v1/system/health` (`api/routes/system.py`) awaits `check_llm_health()`, which can mean up to 3 × 5 s llama.cpp requests on a cache miss, after `session.get(AppSettings)` has already started a transaction. The connection sits idle in transaction for that time. Read the row and end the transaction before probing, or probe first.
- **H-06:** design §6.2 says only `extract_content` chains to `enrich_item`. The implementation also enqueues `enrich_item` directly from `poll_feed`, both for new items in feeds with `fetch_full_text=false` and for updated existing items. That behaviour is correct but undocumented; write it back into §6.2.
- **H-07:** concurrent `PUT /api/v1/interest-profile` (and `PUT /api/v1/prompts/{name}`) calls lock the active row `FOR UPDATE`. Under READ COMMITTED, the waiting request re-checks `is_active` after the first commits, finds nothing, and returns `404` instead of `409`. Re-select the active row on a miss, or lock by name/id, so the loser gets a `409` conflict.
- **H-08:** the run-once LLM-slot cancellation release (`llm_slot.py:678-687`) and the daemon's transient-error branch (`581-584`) are uncovered. Add a signal or cancel test that asserts the job returns to `queued` with its attempts unchanged.

## Verification performed

- **`make check`** (exit 0):
  - **Backend:** ruff, mypy and 251 tests passed, with 1 test deselected (the `live_llm` test); 92.41% total coverage; all 24 critical modules ≥ 90%, including `llm_slot.py` at 90.62%, `adapter.py` 92.61% and `enrich_item.py` 93.22%.
  - **Client-runner:** 32 tests passed, 94.87% coverage.
  - **Frontend:** 67 tests passed; critical and core gates pass. These numbers match the commit message.
- **H-01 reproduction:** daemon-loop test, **10/10** items dead-lettered with a config-wide `400` and a healthy probe.
- **Live Ollama probe** (0.40.18, `qwen3.5:35b-a3b-q8_0-ctx256k`, owner's Ryzen AI Max+ 495):
  - **Back-to-back calls:** the same prompt sent twice reported `prompt_eval_count` = 1246 both times, while prompt-eval time fell from 961 ms to 53 ms. On this Ollama version a warm KV cache still reports the full prompt count, so the drift and truncation check works and the `W-07-F1` concern doesn't arise in practice. The low-count heuristic is harmless.
  - **Oversized prompt:** truncated to 7,294 tokens and raised `LLMContextTruncatedError` (the H-02 evidence).
- **T6 revert check (`1d-T09d`):**
  - **Old order:** with the enrich write transaction reordered to jobs→items and the barrier between the locks, the test fails with `DeadlockDetected`.
  - **Restored:** the restored file is confirmed clean with `git diff --quiet`, and the test passes.
  - **Caveat:** a naive reorder that leaves the barrier before both locks still passes, because the test's barrier only works for the order it was written against.
- **Static checks:**
  - **`httpx` boundary:** outside `safe_http.py` and `adapter.py`, `httpx` is used only for exception types.
  - **Frontend rendering:** no `dangerouslySetInnerHTML` in the new frontend code.
  - **Migration:** `0004` foreign keys cascade, or set NULL for prompt references.
- **Docs:** status headers in `AGENTS.md`, `docs/README.md`, `docs/design/README.md` and the design header all agree on "Implemented — In Implementation Review". H-06 is a gap in the design text.

---

## Resolutions (2026-11-28)

All 8 findings (`H-01` Major, `H-02`–`H-04` Minors, `H-05`–`H-08` Nits) have been fixed on branch `milestone/1d`, verified with revert-proven regression tests, synced in documentation (including two new checklist items `C11` and `L7` in `docs/review-checklist.md`), and validated with `make check` (exit 0) and live `1d-T16`.

- **H-01 (Major) — Resolved (Half-open breaker trial + active override probing):**
  - **Code:**
    - `backend/src/smartrss/worker/llm_slot.py:66-126,173-190,328-355,539-560`: added `half_open: bool` and `enter_half_open()` on `LLMCircuitBreaker` (allows one trial enrichment after a passing health probe while preserving `consecutive_failures`, `last_client_error_sig`, `last_client_error_item_id`, and `app_settings.llm_unavailable_since`); `check_client_error_escalation()` escalates when the same normalized HTTP `400` signature repeats on a 2nd distinct item OR during `half_open`; `run_llm_daemon_loop` loads active prompt `model_override`s via `load_active_model_overrides()` and probes `check_llm_health(force=True, extra_models=active_overrides)`; `execute_enrich_job_with_breaker` calls `breaker.record_success()` and `clear_worker_llm_outage()` **only** after a real enrichment succeeds.
    - `backend/src/smartrss/llm/adapter.py:570-613,664-689,746-760`: added `extra_models: Sequence[str] = ()` to `check_llm_health()` and `_probe_health_uncached()` (cache key includes normalized `extra_models`, bounded to 1 entry `L4`), checking both `LLM_CHAT_MODEL` and active `model_override`s on Ollama and llama.cpp and returning `status="model_missing"` when any is missing.
  - **Docs:** updated `docs/design/1d-llm-adapter-and-enrichment.md` §4.3 and added `L7` to `docs/review-checklist.md`.
  - **Regression tests:** `backend/tests/integration/test_1d_review_regressions.py::test_h01_daemon_half_open_breaker_protects_backlog_on_400_override_and_500` (tests identical `400` across ≥ 3 breaker cycles with `≤ 1` dead-letter, escalating `consecutive_failures`, stable `llm_unavailable_since`; missing `model_override` probed & never churning `/api/chat`; chat-only `500` escalating with stable `llm_unavailable_since` until a real enrichment succeeds) and `backend/tests/boundary/test_1d_llm_adapter.py::test_1d_t05_recorded_ollama_and_llamacpp_contract_fixtures` (llama.cpp `extra_models` cache-key & `model_missing` check).
  - **Revert proofs (each path reverted independently):**
    - Reverting `enter_half_open()` → `record_success()` + `clear_worker_llm_outage()` in `llm_slot.py`: `test_h01` FAILED (`assert 0 >= 4` on `consecutive_failures` / dead-letter escalation).
    - Reverting `extra_models=active_overrides` in `run_llm_daemon_loop`: `test_h01` FAILED (`assert False` on `all('missing-override:7b' in ex for ex in seen_extra_models)`).
  - **Coverage:** all fixed lines in `llm_slot.py` (94.01%) and `adapter.py` (94.13%) are covered in `--cov-report=term-missing`.

- **H-02 (Minor) — Resolved (Write-time prompt caps + Class 1 fixed-section overflow):**
  - **Code:**
    - `backend/src/smartrss/llm/prompts.py:91-106,192-219,259-318`: added `PromptConfigOverflowError` and `_format_safety_suffix()`; `validate_prompt_template("enrichment_system", ...)` enforces `template_text + safety_suffix <= SYSTEM_PROMPT_MAX_TOKENS (1200)`; `validate_prompt_template("enrichment_user", ...)` strips placeholders and enforces non-placeholder text `<= USER_TEMPLATE_GUIDANCE_TOKENS (300)` (returning HTTP `422` via `PUT /api/v1/prompts/enrichment_user`); `build_enrichment_prompt` removed the silent `max(1024, ...)` clamp and raises `PromptConfigOverflowError` whenever `prompt_budget <= 0` or `remaining_for_article < 64`.
    - `backend/src/smartrss/llm/adapter.py:64-67`, `backend/src/smartrss/worker/stages/enrich_item.py:267-285`, `backend/src/smartrss/worker/llm_slot.py:337-355`: added `LLMConfigOverflowError`, translated `PromptConfigOverflowError` → `LLMConfigOverflowError`, and classified it as Class 1 (`reason="config_overflow"`, releases job without consuming attempt, opens breaker, `0` dead-letters).
  - **Docs:** updated `docs/design/1d-llm-adapter-and-enrichment.md` §4.3 & §5.3.
  - **Regression test:** `backend/tests/integration/test_1d_review_regressions.py::test_h02_prompt_caps_and_fixed_section_overflow_does_not_dead_letter`.
  - **Revert proofs (each path reverted independently):**
    - Reverting `enrichment_user` 300-token cap: `test_h02` FAILED (`assert 200 == 422`).
    - Reverting `enrichment_system` safety-suffix inclusion: `test_h02` FAILED (`DID NOT RAISE PromptValidationError`).
    - Reverting `PromptConfigOverflowError` → `LLMConfigOverflowError` Class 1 classification: `test_h02` FAILED (`assert None == 'config_overflow'`).
  - **Coverage:** all fixed lines in `prompts.py` (94.59%), `enrich_item.py` (93.31%), `llm_slot.py` (94.01%), and `adapter.py` (94.13%) are covered.

- **H-03 (Minor) — Resolved (Preserve enrichment & tag FTS terms on poll-time item updates):**
  - **Code:** `backend/src/smartrss/worker/stages/poll_feed.py:35-40,780-865`: batch-loads current `ItemEnrichment` and `Tag` slugs via `_load_batch_enrichment_and_tags(session, updated_item_ids)` before building `SearchVectorInput` for updated existing entries (verified by grep that `poll_feed.py` was the only `rebuild_item*` caller omitting enrichment terms).
  - **Regression test:** `backend/tests/integration/test_1d_review_regressions.py::test_h03_poll_update_preserves_enrichment_and_tag_fts_terms`.
  - **Revert proof:** omitting `tldr`/`takeaways`/`tags` from `SearchVectorInput` in `poll_feed.py` caused `test_h03` to FAIL (`assert (200 == 200 and 0 == 1)` on searching `"comptime"`).
  - **Coverage:** all fixed lines in `poll_feed.py` (92.14%) are covered.

- **H-04 (Minor) — Resolved (Recorded `1d-T05` fixtures + `1d-T16` hardware & parse-retry benchmark record):**
  - **Fixtures & boundary test:** recorded verbatim `Ollama 0.40.18` HTTP JSON responses from `http://127.0.0.1:11434` (`qwen3.5:35b-a3b-q8_0-ctx256k`, AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S) into `backend/tests/fixtures/llm/` (`ollama_tags.json`, `ollama_chat_cold.json`, `ollama_chat_warm.json`) plus `llama.cpp` `tools/server` contract fixtures (`llamacpp_health.json`, `llamacpp_models.json`, `llamacpp_props.json`, `llamacpp_chat_cold.json`, `llamacpp_chat_warm.json`) documented in `backend/tests/fixtures/llm/README.md` (explicitly noting `llama-server` is not installed on this host, so llama.cpp fixtures match upstream `llama.cpp/tools/server` JSON contracts). Added `backend/tests/boundary/test_1d_llm_adapter.py::test_1d_t05_recorded_ollama_and_llamacpp_contract_fixtures` loading and asserting against all fixture files.
  - **Live benchmark (`1d-T16`):** updated `backend/tests/live/test_1d_live_llm.py` to detect and print host CPU/GPU and run a 1-turn parse-retry probe, executed live against host `Ollama 0.40.18`:
    - Host: `AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S` / `AMD/ATI Strix Halo [Radeon Graphics / 8050S / 8060S]` (provisional on 495 — re-run on target Minisforum MS-S1 Max once provisioned).
    - Results: `10/10` valid JSON, `parse_retries=0`, `think_param_supported=True`, `avg_wall_ms=5258`, `p50_wall_ms=5372`, `avg_prompt_ms=510`, `avg_gen_ms=4723`, `avg_tokens_per_sec=48.0`, `kv_cache_probe: cold=739 (287ms), warm=739 (49ms)`, `parse_retry_probe: prompt_tokens=778, gen_ms=5418, valid=True`, projected 200 items/day = `17.5 min/day` warm (`25.8 min/day` incl. cold load) vs. `< 85.0 min/day` budget.
  - **Docs:** recorded provisional benchmark results & hardware note in `docs/design/1d-llm-adapter-and-enrichment.md` §11 and `README.md`.

- **H-05 (Nit) — Resolved (Close DB transaction before LLM probe in `GET /api/v1/system/health`):**
  - **Code:** `backend/src/smartrss/api/routes/system.py:67-88`: loads all DB reads (including `load_active_model_overrides(session)`), materializes DTO fields, and calls `await session.rollback()` to close the read-only transaction before awaiting `llm_adapter.check_llm_health(force=False, extra_models=active_overrides)`.
  - **Docs:** documented in `docs/design/1d-llm-adapter-and-enrichment.md` §4.3.
  - **Regression test:** `backend/tests/integration/test_1d_review_regressions.py::test_h05_system_health_closes_db_tx_before_llm_probe` (queries `pg_stat_activity` for `state = 'idle in transaction'` inside the LLM probe).
  - **Revert proof:** removing `await session.rollback()` in `system.py` caused `test_h05` to FAIL (`DB tx remained open during LLM probe: [1]`).
  - **Coverage:** all fixed lines in `system.py` (95%) are covered.

- **H-06 (Nit) — Resolved (Document `poll_feed` direct `enrich_item` enqueue):**
  - **Docs:** updated `docs/design/1d-llm-adapter-and-enrichment.md` §6.2 to document direct `enrich_item` enqueue from `poll_feed` for active feeds with `fetch_full_text=False` (both new and updated entries).

- **H-07 (Nit) — Resolved (Serialize concurrent versioned PUTs so losers get `409`, never `404`):**
  - **Code:** `backend/src/smartrss/jobs/locks.py:19-24` (added `LOCK_INTEREST_PROFILE = 0x5352_0006` and `advisory_xact_lock()`), `backend/src/smartrss/api/routes/interest_profile.py:53-55`, and `backend/src/smartrss/api/routes/prompts.py:142-143,227-228` (acquire transaction-scoped advisory lock before `SELECT ... WHERE is_active = TRUE FOR UPDATE` on `PUT /interest-profile`, `PUT /prompts/{name}`, and `POST /prompts/{name}/reset-default`).
  - **Docs:** added `C11` to `docs/review-checklist.md`.
  - **Regression test:** `backend/tests/integration/test_1d_review_regressions.py::test_h07_concurrent_interest_profile_and_prompt_updates_return_409_not_404`.
  - **Revert proofs (each path reverted independently):**
    - Removing `advisory_xact_lock` in `interest_profile.py`: `test_h07` FAILED (`assert [200, 404] == [200, 409]`).
    - Removing `advisory_xact_lock` in `prompts.py`: `test_h07` FAILED (`assert [200, 404] == [200, 409]`).
  - **Coverage:** all fixed lines in `locks.py` (100.00%), `interest_profile.py` (90%), and `prompts.py` (85%) are covered.

- **H-08 (Nit) — Resolved (Cover `run_llm_once_slot` cancellation release & daemon transient-error survival):**
  - **Test:** `backend/tests/integration/test_1d_review_regressions.py::test_h08_run_once_llm_slot_cancel_and_daemon_transient_error` cancels an in-flight `run_llm_once_slot` call and asserts the job returns to `queued` with `attempts == 0`, and injects a transient error in `load_enrichment_gate` to prove `run_llm_daemon_loop` survives and completes the job (`llm_slot.py` coverage increased from 90.62% → 94.01%, covering lines `678-687` and `581-584`).

### Verification (`make check` after all fixes)
- **`make check`** (exit `0`):
  - **Backend lint & typecheck:** `ruff check`, `ruff format --check` (111 files), `mypy src` (66 files) — all passed.
  - **Backend tests:** `259 passed, 1 deselected` (`live_llm`), **92.66%** total coverage; all 24 critical modules `>= 90%` (`llm_slot.py` 94.01%, `adapter.py` 94.13%, `prompts.py` 94.59%, `schema.py` 99.48%, `scheduling.py` 94.00%, `enrich_item.py` 93.31%, `poll_feed.py` 92.14%, `locks.py` 100.00%).
  - **Client-runner:** `32 passed`, **94.87%** coverage (`>= 90%`).
  - **Frontend:** `eslint`, `prettier`, `tsc --noEmit`, `67 passed`; all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed.
- **Live LLM smoke (`1d-T16`):** `pytest -m live_llm -s tests/live/test_1d_live_llm.py` — `1 passed` (provisional on Ryzen AI Max+ PRO 495).
