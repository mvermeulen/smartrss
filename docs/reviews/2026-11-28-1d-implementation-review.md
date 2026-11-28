# `1d` Implementation Review — LLM Adapter, Enrichment, Prompt/Profile Config & Scheduling

- **Date:** 2026-11-28
- **Scope:** `milestone/1d` at `5ffe936` (base `main` = `5de122b`); 74 files, +12,975 / −433. Committed branch diff (no process deviation).
- **Specs checked:** [`1d` design](../design/1d-llm-adapter-and-enrichment.md) (Approved 2026-11-28), [`1d` design review](2026-11-28-1d-design-review.md), `data-model.md`, `architecture.md`, ADR 0001/0003/0006, [review checklist](../review-checklist.md)
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** `Verified (2026-11-28)` — project owner marked the `1d` implementation **`Implementation Approved`** on 2026-11-28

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

## Verification pass (2026-11-28)

Verified at `0946533` by Claude Code (Opus 5.5), in a fresh session.

**`make check`** (exit 0, run on its own; an earlier run was invalidated by a concurrent reviewer test sharing the test DB):
- **Backend:** 259 passed, 1 deselected (`live_llm`); total coverage 92.67%; all 24 critical modules ≥ 90% (`llm_slot.py` 94.01%, `adapter.py` 94.13%, `prompts.py` 94.59%, `enrich_item.py` 93.31%, `poll_feed.py` 92.14%, `locks.py` 100%).
- **Client-runner:** 32 passed, 94.87% coverage.
- **Frontend:** 67 passed; all gates pass.
- These match the resolution's recorded numbers.

**Revert-the-fix checks** (one path at a time; each file restored from a copy and confirmed with `git diff --quiet`):

| Finding / path | Mutation | Cited test with fix reverted | Restored |
| :--- | :--- | :--- | :--- |
| `H-01` half-open | `enter_half_open()` replaced by `record_success()` + `clear_worker_llm_outage()` | `test_h01` **FAILED** | ✅ |
| `H-01` override probe | `extra_models=active_overrides` dropped | `test_h01` **FAILED** | ✅ |
| `H-02` user cap | 300-token check disabled | `test_h02` **FAILED** | ✅ |
| `H-02` system + suffix | cap computed on template only | `test_h02` **FAILED** | ✅ |
| `H-02` Class 1 | `PromptConfigOverflowError` re-raised untranslated | `test_h02` **FAILED** | ✅ |
| `H-03` | `tldr`/`takeaways`/`tags` dropped from `SearchVectorInput` | `test_h03` **FAILED** | ✅ |
| `H-05` | `session.rollback()` before the probe removed | `test_h05` **FAILED** | ✅ |
| `H-07` profile | `advisory_xact_lock` removed in `interest_profile.py` | `test_h07` **FAILED** | ✅ |
| `H-07` prompts | `advisory_xact_lock` removed in `PUT /prompts/{name}` | `test_h07` **FAILED** | ✅ |

**Original reproduction re-run:** the reviewer's daemon-loop test (same `400` for every item, healthy probe, zero backoff) now dead-letters **1 of 10** items (was 10/10). That is the design's allowed maximum.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `H-01` (Major) | ⚠️ partially resolved | The core bug is fixed: the half-open trial keeps escalation state, and the repro now dead-letters 1/10. Both paths are revert-proven. However, the new override probe introduces follow-up `H-01-F1`. |
| `H-02` (Minor) | ✅ resolved | Write-time caps on `enrichment_user` (300 tokens) and `enrichment_system` + suffix (1200) return `422`; fixed-section overflow → `LLMConfigOverflowError` (Class 1, 0 dead-letters). All 3 paths are revert-proven. |
| `H-03` (Minor) | ✅ resolved | The poll update path batch-loads the current enrichment and tags; revert-proven. |
| `H-04` (Minor) | ⚠️ partially resolved (follow-up `H-04-F1`) | Real Ollama 0.40.18 fixtures recorded and loaded by `1d-T05`. `1d-T16` prints the host CPU/GPU and runs a parse-retry probe; its provisional 495 results are in design §11 and `README.md`. llama.cpp fixtures are upstream-shaped, not recorded; the owner's real build is available, so they are to be re-recorded (`H-04-F1`). |
| `H-05` (Nit) | ✅ resolved | DTO fields are materialized and the transaction rolled back before the probe; revert-proven via `pg_stat_activity`. |
| `H-06` (Nit) | ✅ resolved | Design §6.2 now documents the direct `poll_feed` → `enrich_item` enqueue. |
| `H-07` (Nit) | ✅ resolved | Advisory transaction locks on both PUTs and on reset-default; both paths revert-proven. |
| `H-08` (Nit) | ✅ resolved | `test_h08` covers run-once cancellation release and daemon transient-error survival; `llm_slot.py` is at 94.01%. |

**Docs:** status headers agree, there is one `docs/README.md` row, new checklist rows `C11` and `L7` were added, and the design §4.3 / §5.3 / §6.2 / §11 deviations are written back. The working tree is clean (no stray files).

### Follow-ups

#### H-01-F1 (Minor) — The health probe requires `LLM_CHAT_MODEL` even when an override is the effective model, so the breaker can stay open forever
- **Location:**
  - `llm/adapter.py` `_probe_health_uncached`: `required_models = [model_name, *extra_models]`.
  - `worker/llm_slot.py` `run_llm_daemon_loop`: passes every active override.
- **Problem:** enrichment uses only the *effective* model (`system.model_override or user.model_override or LLM_CHAT_MODEL`, §6.4 step 3), but the probe now requires `LLM_CHAT_MODEL` **and** every active override to be installed.
- **Failure scenario:**
  1. The operator never pulls the default `qwen3.5:35b-a3b-q8_0-ctx256k` and sets a `model_override` instead, say `gemma4:26b`. Enrichment works normally, because a closed breaker doesn't probe.
  2. After the first transient outage (Ollama restart), every probe returns `model_missing`.
  3. The breaker never reaches half-open, and enrichment stops permanently with no dead-letters and no clear cause.

  The same thing happens when the user prompt carries a stale override that the system override shadows.
- **Reproduced:** with a real `LLMAdapter` and a stubbed `/api/tags` listing only `gemma4:26b`, `check_llm_health(force=True, extra_models=["gemma4:26b"])` returned `status="model_missing"`, error "`Model 'qwen3.5:35b-a3b-q8_0-ctx256k' not found`".
- **Note:** this follows the original `H-01` fix text ("check `LLM_CHAT_MODEL` and any active `model_override`"), which was imprecise. The intent was the effective model.
- **Fix:** add a shared `resolve_effective_model(sys_prompt, usr_prompt, cfg)` helper, used by both `run_enrich_item` and the probe call sites (daemon and `/system/health`). Probe only that model, through `check_llm_health(..., models=[effective])` or the equivalent. Make the same change for llama.cpp.
- **Regression test:** with the default model absent and the override present, a breaker opened by an outage returns to half-open on the next probe, and the queued job enriches. Prove it fails with the current `required_models` list.

#### H-04-F1 (Minor, owner decision 2026-11-28) — Record the llama.cpp fixtures from the owner's real llama-server build
- **Problem:** the five `backend/tests/fixtures/llm/llamacpp_*.json` files were written from upstream `tools/server` source because `llama-server` was assumed missing. The owner keeps a build at `/home/mev/source/llama.cpp`, with per-platform branches `mev_ryzen350`/`370`/`390`/`395`/`495` and `mev_radeon6900`. The current checkout is `mev_ryzen495`, with binaries in `build-rocm/bin/llama-server` and `build-vulkan/bin/llama-server`. That branch reports the **per-slot** context (`slot_n_ctx`) in `/props` `default_generation_settings.n_ctx` and in `/v1/models` `meta.n_ctx`.
- **Fix:**
  - **Record against the real server:** start `build-rocm/bin/llama-server` with the same weights as the default Ollama model (`qwen3.5:35b-a3b-q8_0`). The owner's Modelfile `/home/mev/source/2604/modelfiles/qwen3.5-35b-a3b-q8_0-ctx256k.Modelfile` builds on that tag, and its GGUF is the Ollama blob `/models/ollama/blobs/sha256-3808866c016ab02b4adb26b873f7008a2cdd2c0704a39704050119ab0631db46` (36.9 GB). The other 0.9 GB blob is presumably the vision projector, which enrichment doesn't need. Use an explicit `-c` (≥ 8192) and `-np 1`.
  - **Capture:** record `GET /health`, `/v1/models` and `/props`, and a first and a repeat `POST /v1/chat/completions`, so the repeat response carries `timings.cache_n > 0`.
  - **Replace and fix up:** replace the five hand-written files with these recordings, and adjust `1d-T05` or the adapter wherever the real shapes differ, for example `timings`/`usage` keys, the `/props` layout, and the `/v1/models` `id` versus the GGUF path.
  - **Document the recording:** in `backend/tests/fixtures/llm/README.md`, record the branch, commit, backend (ROCm or Vulkan) and the `llama-server` command line.
  - **Development vs. deployment branch (owner note, 2026-11-28):** the fixtures are recorded on the development host's `mev_ryzen495` branch, but the Ryzen AI Max+ 395 deployment target runs the `mev_ryzen395` branch. The owner keeps these branches generally consistent, so the fixture shapes are expected to match. When `1d-T16` is re-run on the 395 target (design §11 test-hardware note), also re-run `1d-T05` against that server's real responses and note any shape difference in the fixtures README.
  - **Benchmark both runtimes:** run `1d-T16` once against llama-server too (`LLM_RUNTIME=llamacpp`) and record the provisional 495 result next to the Ollama one in design §11.

#### H-02-F1 (Nit) — Warn when the server's per-slot context is below `LLM_NUM_CTX`
- **Problem:** on llama.cpp, SmartRSS uses `min(LLM_NUM_CTX, server per-slot n_ctx)` without saying so. A server whose per-slot context shrinks (see R-1) only shows up as slow, stalled enrichment.
- **Fix:** have `check_llm_health` / `smartrss llm health` (and the System Health UI) report a warning when `server_n_ctx < LLM_NUM_CTX`. Show it as a warning, not as `status != "ok"`, so the breaker isn't affected. Add a unit test against the `/props` fixture.

### Residual risks (accepted by owner 2026-11-28)
- **R-1 (`H-02`): a small per-slot llama.cpp context makes per-feed overflow act as a slot-wide stall.** Effectively moot for the planned deployments (long contexts; the default Ollama model's Modelfile sets `num_ctx 262144`).
  - **Why the default is safe:** SmartRSS sizes every request to `LLM_NUM_CTX` (default 8192, sent to Ollama as `options.num_ctx`), not to the model's full context. At 8192 or more, the capped fixed prompt sections (≈ 3,600 tokens max) can never overflow, and raising `LLM_NUM_CTX` only adds headroom.
  - **When it can happen:** only on llama.cpp, whose context is fixed at server start (read from `/props`), and only if the **per-slot** context is below about 5k. In the `mev_ryzen495` build that happens in two ways:
    - an explicit small context split across slots, such as `-c 8192 -np 4` without a unified KV cache, which gives 2048 per slot. The default `-np auto` means 4 slots sharing one KV cache, so each slot can use the full context.
    - `--fit` (on by default) shrinking an unset context to fit memory, down to its 4096 floor (`fit_params_min_ctx`). This is plausible on smaller deployment platforms.
  - **Effect:** items from feeds with long `curation_instructions` raise `config_overflow`. They never dead-letter, but each retry pauses the LLM slot for one breaker backoff.
  - **Deployment guidance (to add to `README.md` with `H-02-F1`):** start `llama-server` with an explicit `-c` of at least `LLM_NUM_CTX` and `-np 1`; SmartRSS enrichment is concurrency-1, so extra slots only waste KV memory. `H-02-F1` makes a violation visible.

---

## Follow-up Resolutions — Pass 2 (2026-11-28)

All three follow-ups (`H-01-F1`, `H-04-F1`, `H-02-F1`) from the verification pass have been resolved on branch `milestone/1d` with revert-proven tests, real `llama-server` recordings & benchmark, doc sync, and a clean `make check` run.

- **`H-01-F1` (Minor) — Resolved (Shared `resolve_effective_model` & effective-model-only probing):**
  - **Code:**
    - `backend/src/smartrss/llm/prompts.py:23-42`: added shared `resolve_effective_model(sys_prompt, usr_prompt, cfg)` helper (`enrichment_system.model_override → enrichment_user.model_override → cfg.llm_chat_model`), used by `backend/src/smartrss/worker/stages/enrich_item.py:290` and `backend/src/smartrss/worker/llm_slot.py:174-197` (`load_effective_model`).
    - `backend/src/smartrss/llm/adapter.py:203-206,579-786`: changed `check_llm_health(force=..., model=...)` and `_probe_health_uncached(model=...)` to probe **only** the resolved effective model (and report it as `model_name`, keying the 1-entry cache by effective model) for both Ollama and llama.cpp (matching `/v1/models` `id` and `aliases`).
    - `backend/src/smartrss/worker/llm_slot.py:557-558` and `backend/src/smartrss/api/routes/system.py:67,77`: call `load_effective_model` and pass `model=effective_model` to `check_llm_health`.
    - Also fixed `backend/tests/conftest.py:120` to reset `prompt_configs.model_override = NULL` between integration tests.
  - **Docs:** updated `docs/design/1d-llm-adapter-and-enrichment.md` §4.3.
  - **Regression tests:**
    - `backend/tests/integration/test_1d_review_regressions.py::test_h01_f1_effective_override_model_recovers_breaker_when_default_absent` (real `LLMAdapter` on Ollama with default `LLM_CHAT_MODEL` absent, `enrichment_system.model_override="gemma4:26b"` present, and a stale shadowed `enrichment_user.model_override`: open breaker recovers to half-open, enriches the queued job using `gemma4:26b`, and `GET /api/v1/system/health` reports `status="ok"` with `model_name="gemma4:26b"`).
    - `backend/tests/boundary/test_1d_llm_adapter.py::test_1d_t05_recorded_ollama_and_llamacpp_contract_fixtures` (real `LLMAdapter` on llama.cpp with absent default `LLM_CHAT_MODEL` and `model=recorded_lc_model` returns `status="ok"`).
  - **Revert proofs (each runtime reverted independently in `adapter.py`):**
    - Requiring `{self._settings.llm_chat_model, model_name}` on Ollama: `test_h01_f1` FAILED (`AssertionError: assert [] == ['gemma4:26b']`).
    - Requiring `{self._settings.llm_chat_model, model_name}` on llama.cpp: `test_1d_t05_recorded_ollama_and_llamacpp_contract_fixtures` FAILED (`AssertionError: assert 'model_missing' == 'ok'`).
  - **Coverage:** all fixed lines in `prompts.py` (94.78%), `llm_slot.py` (94.05%), `enrich_item.py` (93.31%), `adapter.py` (93.32%), and `system.py` (95%) are covered.

- **`H-04-F1` (Minor, owner decision 2026-11-28) — Resolved (Real `mev_ryzen495` ROCm `llama-server` fixtures + `1d-T16` benchmark):**
  - **Recordings:** started `/home/mev/source/llama.cpp/build-rocm/bin/llama-server` (`mev_ryzen495` @ `0efa4e5fd`, ROCm) with GGUF `/models/ollama/blobs/sha256-3808866c016ab02b4adb26b873f7008a2cdd2c0704a39704050119ab0631db46` (`-c 8192 -np 1 -ngl 99`), captured verbatim JSON responses into all 5 `backend/tests/fixtures/llm/llamacpp_*.json` files (`llamacpp_health.json`, `llamacpp_models.json` with GGUF `id` / `aliases` / `meta.n_ctx=8192`, `llamacpp_props.json` with `default_generation_settings.n_ctx=8192`, `llamacpp_chat_cold.json` with `cache_n=0, prompt_n=664, prompt_ms=735.143`, `llamacpp_chat_warm.json` with `cache_n=660, prompt_n=4, prompt_ms=49.848, usage.prompt_tokens=664`), and stopped the temporary server cleanly.
  - **Adapter & test alignment:** updated `adapter.py:710-752` to match `/v1/models` `id` and `aliases` and fall back to `meta.n_ctx` if `/props` fails; updated `backend/tests/boundary/test_1d_llm_adapter.py::test_1d_t05_recorded_ollama_and_llamacpp_contract_fixtures` to assert against the real recorded payloads.
  - **Live `1d-T16` benchmark on `llama-server` (`LLM_RUNTIME=llamacpp`):**
    - Host: `AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S` / `AMD/ATI Strix Halo [Radeon Graphics / 8050S / 8060S]` (provisional on 495).
    - Results: `10/10` valid JSON, `parse_retries=0`, `think_param_supported=True`, `avg_wall_ms=5175`, `p50_wall_ms=5330`, `avg_prompt_ms=500`, `avg_gen_ms=4654`, `avg_tokens_per_sec=49.2`, `kv_cache_probe: cold=281 (299ms), warm=4 (52ms)`, `parse_retry_probe: prompt_tokens=320, gen_ms=5269, valid=True`, projected 200 items/day = **`17.2 min/day`** warm (vs. `< 85.0 min/day` budget).
  - **Docs:** updated `backend/tests/fixtures/llm/README.md` (branch, commit, backend, CLI), `docs/design/1d-llm-adapter-and-enrichment.md` §11, and `README.md`.

- **`H-02-F1` (Nit) — Resolved (Warn when `server_n_ctx < LLM_NUM_CTX` without affecting `status="ok"`):**
  - **Code:**
    - `backend/src/smartrss/llm/adapter.py:148,753-786`: added `warnings: list[str]` to `LLMHealthStatus`; emits an actionable warning recommending `-c <LLM_NUM_CTX> -np 1` whenever `server_n_ctx < LLM_NUM_CTX` while keeping `status="ok"` (circuit breaker unaffected).
    - `backend/src/smartrss/api/schemas.py:257`, `backend/src/smartrss/api/routes/system.py:99`, `backend/src/smartrss/cli.py:851,864-867`: surfaced `warnings` in `GET /api/v1/system/health` and `smartrss llm health` (both `--json` and human-readable `WARNING:` lines, exit code `0`).
    - `frontend/src/types/api.ts:228`, `frontend/src/api/normalize.ts:386`, `frontend/src/components/health/SystemHealthView.tsx:237-246`: typed, normalized, and rendered `llm.warnings` as an amber callout (`data-testid="llm-health-warnings"`) inside the Local LLM Runtime card.
  - **Docs:** added `-c <LLM_NUM_CTX> -np 1` deployment guidance to `README.md` and `docs/design/1d-llm-adapter-and-enrichment.md` §4.3.
  - **Regression tests:** `backend/tests/boundary/test_1d_llm_adapter.py::test_1d_t05_recorded_ollama_and_llamacpp_contract_fixtures`, `backend/tests/integration/test_1d_review_regressions.py::test_h02_f1_small_server_n_ctx_warns_in_api_and_cli_while_status_ok`, and `frontend/src/test/unit/enrichment_1d.test.ts` (`normalizeSystemHealth` warnings test).
  - **Revert proof:** disabling the `server_n_ctx < self._settings.llm_num_ctx` warning check in `adapter.py` caused `test_h02_f1` to FAIL (`assert 0 == 1` on `len(llm_data["warnings"])`).
  - **Coverage:** all fixed lines in `adapter.py`, `system.py`, `cli.py`, and `normalize.ts` are covered.

### Verification (`make check` after pass-2 follow-ups)
- **`make check`** (exit `0`):
  - **Backend lint & typecheck:** `ruff check`, `ruff format --check` (111 files), `mypy src` (66 files) — all passed.
  - **Backend tests:** `261 passed, 1 deselected` (`live_llm`), **92.67%** total coverage; all 24 critical modules `>= 90%` (`llm_slot.py` 94.05%, `adapter.py` 93.32%, `prompts.py` 94.78%, `schema.py` 99.48%, `scheduling.py` 94.00%, `enrich_item.py` 93.31%, `poll_feed.py` 92.14%, `locks.py` 100.00%).
  - **Client-runner:** `32 passed`, **94.87%** coverage (`>= 90%`).
  - **Frontend:** `eslint`, `prettier`, `tsc --noEmit`, `67 passed`; all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed.
- **Live LLM smoke (`1d-T16`, llama.cpp):** `LLM_RUNTIME=llamacpp ... pytest -m live_llm -s tests/live/test_1d_live_llm.py` — `1 passed` (provisional on Ryzen AI Max+ PRO 495).

## Verification pass 2 (2026-11-28)

Verified at `b5feae1` by Claude Code (Opus 5.5).

**`make check`** (exit 0):
- **Backend:** 261 passed, 1 deselected; total coverage 92.67%; all 24 critical modules ≥ 90% (`adapter.py` 93.32%, `prompts.py` 94.78%, `llm_slot.py` 93.51%).
- **Client-runner:** 32 passed, 94.87% coverage.
- **Frontend:** 67 passed; all gates pass.
- **Coverage note:** `llm_slot.py` measured 93.51% here against the recorded 94.05%. The test count matches, so this looks like timing-dependent branches in the daemon-loop tests, not a regression.

**No stray process:** no `llama-server` process was left running after the recordings.

**Revert-the-fix checks** (each file restored and confirmed with `git diff --quiet`):

| Path | Mutation | Cited test with fix reverted | Restored |
| :--- | :--- | :--- | :--- |
| `H-01-F1` Ollama probe | also require `LLM_CHAT_MODEL` in `/api/tags` | `test_h01_f1` **FAILED** | ✅ |
| `H-01-F1` llama.cpp probe | also require `LLM_CHAT_MODEL` in `/v1/models` | `test_1d_t05_recorded_…` **FAILED** | ✅ |
| `H-01-F1` daemon wiring | `model=effective_model` dropped from the breaker probe | `test_h01_f1` **FAILED** | ✅ |
| `H-02-F1` | `server_n_ctx < LLM_NUM_CTX` warning disabled | `test_h02_f1` **FAILED** | ✅ |

| Follow-up | Verdict | Evidence |
| :--- | :--- | :--- |
| `H-01-F1` (Minor) | ✅ resolved | A shared `resolve_effective_model()` is used by `run_enrich_item`, the daemon breaker probe and `/system/health`; the probe checks only the effective model on both runtimes. Revert-proven on all three paths. |
| `H-04-F1` (Minor) | ✅ resolved | All five `llamacpp_*.json` fixtures were recorded verbatim from `mev_ryzen495` @ `0efa4e5fd` (`build-rocm/bin/llama-server -c 8192 -np 1 -ngl 99`, the default-model GGUF blob). The fixtures README records branch, commit, backend and command line. Fixtures contain no secrets. `1d-T16` on llama.cpp: 10/10 valid, 49.2 tok/s, 17.2 min/day for 200 items, recorded in design §11 and `README.md`. |
| `H-02-F1` (Nit) | ✅ resolved | `LLMHealthStatus.warnings` is surfaced in `/system/health`, `smartrss llm health` and the System Health UI, while `status` stays `"ok"`; revert-proven. `-c <LLM_NUM_CTX> -np 1` guidance is added to `README.md` and design §4.3. |

### Follow-ups

#### H-01-F2 (Minor) — On llama.cpp the default `LLM_CHAT_MODEL` never matches `/v1/models`, so the breaker can stay open forever; the CLI probes the wrong model
- **Found via the real fixtures:** llama-server (single-model mode, `mev_ryzen495`) lists the model in `/v1/models` by its **GGUF path** (`id`), plus any `-a/--alias` names. The recorded `aliases` list is empty. Per the server source, it does **not** reject chat requests whose `model` field doesn't match.
- **Failure scenario:**
  1. The operator follows the documented command line (no `-a`) with `LLM_RUNTIME=llamacpp` and leaves `LLM_CHAT_MODEL` at its default `qwen3.5:35b-a3b-q8_0-ctx256k`, or any Ollama-style name.
  2. Enrichment works, because the server ignores the name, but System Health shows `model_missing` permanently.
  3. After the first transient outage, every breaker probe returns `model_missing`, the breaker never reaches half-open, and enrichment stops for good. This is the same terminal state as `H-01-F1`, reached through the llama.cpp runtime.
- **Reproduced:** a real `LLMAdapter` (`LLM_RUNTIME=llamacpp`, default `LLM_CHAT_MODEL`) served the recorded `llamacpp_health/models/props.json` fixtures. Result: `status="model_missing"`, "`Model 'qwen3.5:35b-a3b-q8_0-ctx256k' not listed in llama.cpp /v1/models`".
- **Related nit:**
  - `smartrss llm health` (`cli.py:841`) still calls `check_llm_health(force=True)` without the effective model. When an override is the effective model and the default isn't installed, the CLI reports `model_missing` and exits 1, while `/system/health` says `ok`.
  - The worker's `llm_startup_health` log (`runner.py:759`) has the same issue.
- **Fix:**
  1. **Pick one llama.cpp policy** and document it in design §4.1/§4.3, `.env.example` and `README.md`:
     - **(a)** require `llama-server -a <LLM_CHAT_MODEL>`, and add `-a` to the documented command line; or
     - **(b)** in single-model mode (exactly one `/v1/models` entry), treat the served model as present when the name doesn't match, and return a `warnings` entry ("model name not matched; llama-server serves `<id>`") instead of `model_missing`.

     Recommendation: **(b) plus the `-a` guidance.** The server ignores the name, so a mismatch must not wedge the breaker.
  2. **Use the effective model everywhere:** `smartrss llm health` and the startup log should probe via `load_effective_model()`.
- **Regression tests:**
  - On the recorded llama.cpp fixtures with the default `LLM_CHAT_MODEL`: the probe is `ok` with a warning (or, under policy (a), the documented `-a` is asserted), and a breaker opened by an outage recovers to half-open.
  - The CLI `llm health` with an effective override reports that override.

---

## Follow-up Resolution — Pass 3 (2026-11-28)

Follow-up `H-01-F2` from verification pass 2 has been resolved on branch `milestone/1d` with revert-proven tests across all three fixed paths, synchronized documentation, and a clean `make check` run.

- **`H-01-F2` (Minor) — Resolved (llama.cpp single-model policy (b) + `-a` guidance; effective-model probing in CLI & worker startup):**
  - **Code:**
    - `backend/src/smartrss/llm/adapter.py:762-787`: adopted **policy (b)** — when `runtime == "llamacpp"` and `/v1/models` returns **single-model mode** (`len(names) == 1`) with an unmatched `model_name` (such as the default `LLM_CHAT_MODEL` when `llama-server` was started without `-a`), `check_llm_health` keeps `status="ok"` (so the circuit breaker never wedges) and appends an actionable warning naming the served model and recommending `-a '<model_name>'`. In **multi-model mode** (`len(names) > 1`), an unmatched model name still returns `status="model_missing"`.
    - `backend/src/smartrss/cli.py:43,841-857`: `smartrss llm health` resolves the effective model via `load_effective_model(session, cfg)` (best-effort DB read falling back to `cfg.llm_chat_model` so it still works pre-migration) and probes `adapter.check_llm_health(force=True, model=effective_model)`.
    - `backend/src/smartrss/worker/runner.py:44,759-778`: `run_worker_daemon` resolves the effective model via `load_effective_model(session, cfg)` before calling `active_adapter.check_llm_health(force=True, model=effective_model)` and logs `warnings` alongside `status` in `llm_startup_health`.
  - **Docs:** documented Policy (b) and `-a <LLM_CHAT_MODEL>` guidance in `docs/design/1d-llm-adapter-and-enrichment.md` §4.1 & §4.3, `.env.example`, and `README.md`.
  - **Regression tests:**
    - `backend/tests/boundary/test_1d_llm_adapter.py::test_1d_t05_recorded_ollama_and_llamacpp_contract_fixtures` (single-model mismatch → `status="ok"` with warning citing `-a` and served GGUF path; multi-model `/v1/models` → alias match succeeds and unmatched model returns `status="model_missing"`).
    - `backend/tests/integration/test_1d_review_regressions.py::test_h01_f2_llamacpp_single_model_mismatch_warns_and_recovers_breaker` (real recorded `llamacpp_*.json` fixtures + default `LLM_CHAT_MODEL`: probe returns `ok` with warning, and a breaker opened by a transient outage recovers to half-open and enriches the queued job).
    - `backend/tests/integration/test_1d_review_regressions.py::test_h01_f2_cli_health_and_worker_startup_probe_effective_override_model` (with `enrichment_system.model_override="gemma4:26b"` and default `LLM_CHAT_MODEL` absent from Ollama `/api/tags`, `smartrss llm health --json` exits `0` with `status="ok", model_name="gemma4:26b"` and `run_worker_daemon` probes `model="gemma4:26b"`).
  - **Revert proofs (each path reverted independently):**
    - Disabling single-model `len(names) == 1` branch in `adapter.py`: `test_h01_f2_llamacpp_...` FAILED (`AssertionError: assert 'model_missing' == 'ok'`).
    - Dropping `model=effective_model` in `cli.py`: `test_h01_f2_cli_...` FAILED (`exit_code=1`, `model_name="qwen3.5:35b-a3b-q8_0-ctx256k"`, `status="model_missing"`).
    - Dropping `model=effective_model` in `runner.py`: `test_h01_f2_cli_...` FAILED (`assert [(None, 'model_missing')] == [('gemma4:26b', 'ok')]`).
  - **Coverage:** all fixed lines in `adapter.py` (93.37%), `cli.py`, and `runner.py` are covered in `--cov-report=term-missing`.

### Verification (`make check` after pass-3 follow-up)
- **`make check`** (exit `0`):
  - **Backend lint & typecheck:** `ruff check`, `ruff format --check` (111 files), `mypy src` (66 files) — all passed.
  - **Backend tests:** `263 passed, 1 deselected` (`live_llm`), **92.69%** total coverage; all 24 critical modules `>= 90%` (`adapter.py` 93.37%, `prompts.py` 94.78%, `llm_slot.py` 94.05%, `enrich_item.py` 93.31%, `poll_feed.py` 92.14%, `locks.py` 100.00%).
  - **Client-runner:** `32 passed`, **94.87%** coverage (`>= 90%`).
  - **Frontend:** `eslint`, `prettier`, `tsc --noEmit`, `67 passed`; all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed.

## Verification pass 3 (2026-11-28)

Verified at `8efe2aa` by Claude Code (Opus 5.5).

**`make check`** (exit 0):
- **Backend:** 263 passed, 1 deselected; total coverage 92.67%; all 24 critical modules ≥ 90% (`adapter.py` 93.37%, `llm_slot.py` 93.51%).
- **Client-runner:** 32 passed, 94.87% coverage.
- **Frontend:** 67 passed; all gates pass.
- The test count matches the resolution's.

**Revert-the-fix checks** (each file restored and confirmed with `git diff --quiet`):

| Path | Mutation | Cited test with fix reverted | Restored |
| :--- | :--- | :--- | :--- |
| `H-01-F2` single-model policy (b) | `len(names) == 1` branch disabled | `test_h01_f2_llamacpp_…` **FAILED**; `test_1d_t05_recorded_…` **FAILED** | ✅ |
| `H-01-F2` CLI | `model=effective_model` dropped in `cli.py` | `test_h01_f2_cli_…` **FAILED** | ✅ |
| `H-01-F2` worker startup | `model=effective_model` dropped in `runner.py` | `test_h01_f2_cli_…` **FAILED** | ✅ |

**Original reproduction re-run:** a real `LLMAdapter` (`LLM_RUNTIME=llamacpp`, default `LLM_CHAT_MODEL`) against the recorded `mev_ryzen495` fixtures now returns `status="ok"` (was `model_missing`), with the `-a` warning. Multi-model `/v1/models` still returns `model_missing` for an unmatched name, which is correct because a router-mode server selects the model by name.

| Follow-up | Verdict | Evidence |
| :--- | :--- | :--- |
| `H-01-F2` (Minor) | ✅ resolved | Policy (b) plus the `-a <LLM_CHAT_MODEL>` guidance are documented in design §4.1/§4.3, `.env.example` and `README.md`. The CLI `llm health` and the worker's `llm_startup_health` probe use the effective model through `load_effective_model()`, with a best-effort fallback to `LLM_CHAT_MODEL` before migration. All three paths are revert-proven. |

**Repo drift checks:**
- There is exactly one `docs/README.md` row for this review.
- `AGENTS.md`, `docs/README.md`, `docs/design/README.md` and the design header agree ("Implemented — In Implementation Review").
- `CRITICAL_MODULES` still lists all 7 `1d` modules from design §10.1.
- The working tree had no untracked or stray files.

**Final status:**
- Every finding (`H-01`–`H-08`) and follow-up (`H-01-F1`, `H-01-F2`, `H-02-F1`, `H-04-F1`) is resolved.
- Accepted residual risk R-1 is unchanged. It is further mitigated by the `H-02-F1` warning and the `-c <LLM_NUM_CTX> -np 1 -a <LLM_CHAT_MODEL>` guidance.
- Status → **Verified**. The `1d` implementation is ready for the owner's approval decision.

## Owner decision (2026-11-28)

The project owner marked the `1d` implementation **`Implementation Approved`** on 2026-11-28. Residual risk R-1 is accepted. The `1d-T16` benchmarks recorded on the Ryzen AI Max+ PRO 495 remain provisional until they are re-run on the 395 deployment target (`mev_ryzen395` llama.cpp branch).
