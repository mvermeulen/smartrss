# Implementation Review — Milestone `1l`: Model Evaluation

- **Date**: 2026-12-06
- **Scope**: `milestone/1l` at `c94c764` (`feat(1l): implement Milestone 1l model evaluation, eval-hhem profile, Compare UI & first 96 GiB decision record`), diffed against `main` at `2835277` (65 files, +15,708). Checked against the approved design [`docs/design/1l-model-evaluation.md`](../design/1l-model-evaluation.md), ADR 0008, `requirements.md` §4.10 and [`review-checklist.md`](../review-checklist.md).
- **Reviewer**: Claude Code (Opus 5.5)
- **Status**: Verified (2026-12-07) — 17 of 19 findings resolved plus seven follow-ups (`EV-01-F1`, `EV-01-F2`, `EV-02-F1`, `EV-03-F1`, `EV-04-F1`, `EV-05-F1`, `EV-18-F1`) over 2 passes; `EV-14` and `EV-15` accepted by the project owner as residual risks
- **Owner decision**: Milestone `1l` implementation **Approved** by the project owner on 2026-12-07 (`Implementation Approved`).

## Review outcome

`make check` is green and the implementation follows the design closely. No blockers.

What is solid:

- **Shadow isolation.** The database `CHECK`, the `sync_log` skip, the `trial_id IS NULL` filters in `jobs/metrics.py` and `enrich_item.py`, and both `RESTRICT` foreign keys are in place as designed.
- **Shadow stage.** Three phases with no transaction open during the LLM call, a post-I/O re-check under `items → model_ab_trials → jobs`, NULL-safe parity, and the bounded failure classification from `ME-06-F1`.
- **Classifier service.** The loader matches the upstream code at the pinned revision: same prompt, first-token logits, class 1 probability, `strict=True` load, no `trust_remote_code`. The container runs as non-root, read-only, with no published port.
- **Trial API.** Two-phase creation, canonical names, `pair_token` with constant-time compare, the absolute tier mapping, and existing-vote preservation match the owner decisions.
- **Bake-off pre-flight.** Cooperative runs are refused for non-active models and re-check the active configuration on every slot acquisition.
- **Compare view.** No raw HTML rendering; links go through the safe-URL helper; shortcuts ignore form fields.

The main problems:

1. The decision rule accepts evidence that does not belong to the comparison (`EV-01`).
2. Peak memory and baseline load time are wrong in the first real report (`EV-02`).
3. Several rows of the design's test matrix are not exercised, including the resume guard and half of the blind-order mapping (`EV-03`).

| Severity | Findings |
| :--- | :--- |
| Blocker | — |
| Major | `EV-01`–`EV-03` |
| Minor | `EV-04`–`EV-11`, `EV-18`–`EV-19` (owner decisions) |
| Nit | `EV-12`–`EV-17` |

**Recommendation:** fix `EV-01`–`EV-03` before approval. `EV-04`–`EV-08` are cheap and close real gaps. The owner decisions of 2026-12-06 on the first decision record are in §4 (`EV-18`, `EV-19`).

## 1. Major

### EV-01 — The decision rule accepts an incomplete bake-off, another trial's votes and any tier

- **Location**: `backend/src/smartrss/domain/bakeoff.py` (`evaluate_promotion_decision`), `backend/src/smartrss/cli.py:3471` (`eval_decide_cmd`).
- **Verified by reproduction** (§5).
- **Problem**: the rule checks only that both model names are keys in the bake-off report. It does not check that:
  - the bake-off report is `completed`;
  - the A/B report's `(baseline_model, baseline_num_ctx, candidate_model, candidate_num_ctx)` are the ones being decided;
  - the judge report was produced from this bake-off report and these models;
  - the baseline run is the one marked `is_baseline` and has a second pass;
  - `--tier` has any relation to the host or context the evidence was measured on.
- **Failure scenario**: the owner runs `eval decide --ab-report` with the export of an earlier trial of a different candidate. Gate `G4` passes on those votes. With `--promote` the catalog preset for that tier changes for every install. In the reproduction, `G4` passed with a report for `gemma4:26b` vs another model, on an interrupted bake-off, labelled as the 16 GiB tier.
- **Suggested fix**: the invariant is that every piece of evidence counted by a gate was measured on exactly the `(baseline, candidate)` pair and contexts being decided, and is complete. Reject with exit 2 when: the bake-off is not `completed`; the baseline run is not `is_baseline` or lacks pass 2 (unless an explicit override is given); the A/B report's canonical models and contexts differ from the bake-off runs; the judge report's models or bake-off SHA-256 differ. Record the measured GPU budget in the bake-off provenance and refuse a `--tier` that does not match it.
- **Test**: one case per mismatch in `1l-T04`/`1l-T12`, each failing without its check.

### EV-02 — Peak memory and baseline load time are wrong

- **Location**: `backend/src/smartrss/llm/bakeoff_runner.py:953-1000` (exclusive path), `:579-602` (`_sample_peak_memory`).
- **Verified in the real report** `eval-artifacts/bakeoff_96gib.json`: `peak_memory_gib` is `0.7` for `qwen3.5:35b-a3b-q8_0` and `0.0` for `qwen4:35b-a3b`. The recorded `/api/ps` fixture shows about 34 GiB for the first model. `load_time_ms` is `1` for the baseline and `70287` for the candidate.
- **Problem**:
  1. When the first model is the active one, it is not unloaded, so the sysfs baseline is read with the model already loaded. The delta is near zero and the load time is a warm load.
  2. For the next model, the previous one is unloaded and the baseline is read immediately. The unload is asynchronous in the runtime, so the baseline still includes the old model and the delta for the new one is again near zero.
  3. In cooperative mode the baseline is `None`, so the figure is the card's total use, not a delta.
- **Impact**: `FR-EVAL-02` requires peak memory and load time. Both are wrong on every run and nothing flags it. Anyone using the report to judge fit on a smaller tier is misled.
- **Suggested fix**: the invariant is that the baseline is read while no chat model is loaded, and each model is measured from a cold load. In exclusive mode unload every loaded chat model first (ask `/api/ps`, do not assume only the active model is loaded), wait until `/api/ps` reports none, then read the baseline, and do the same between models. In cooperative mode report `ollama_ps` or `unavailable`, not card totals. Record `null` when a clean baseline could not be established.
- **Test**: a runner test with a fake sysfs that changes only after `/api/ps` shows the model gone; assert the delta equals the model size for both the active and a non-active model.

### EV-03 — Rows of the design test matrix are not exercised

- **Location**: `backend/tests/integration/test_1l_model_evaluation.py`; coverage of `api/routes/eval.py` is 74%.
- **Verified from the coverage report** (uncovered lines) and by searching the tests for each behaviour.
- **Problem**: these behaviours from `1l-T07`, `1l-T09` and `1l-T10` have no test:
  | Behaviour | Evidence |
  | :--- | :--- |
  | Resume a paused trial, including `409 baseline_mismatch` (`ME-02`, owner decision) | `eval.py:679-702` never executed; `baseline_mismatch` appears in no test |
  | Blind order mapping for one of the two orders, and the post-vote reveal for the other | `eval.py:940-941`, `1047-1048` uncovered |
  | `same` and `both_bad` votes; `better_tier_choice` resolution | `eval.py:948-951`, `968-977` uncovered |
  | Duplicate vote → `409 already_voted` | `eval.py:1010-1012` uncovered |
  | Same canonical model and context rejected (`ME-15`); second active trial via the API | `same_model_and_ctx` and `trial_already_active` appear in no test |
  | `SIGTERM` clean release with a partial report (`L2`) | `bakeoff_runner.py:1129-1131` uncovered |
  | Shadow rows absent from sync bootstrap, `re-enrich-estimate` and `readiness_lag_ms` (`1l-T08`) | none of the three appears in the 1l tests |
- **Impact**: the order mapping decides which model a vote is credited to. A swapped branch would invert results for about half the items and the suite would stay green.
- **Suggested fix**: add the missing cases. For the order mapping, pick items that produce each `presented_order` and assert the stored `winner` and the revealed models for both. Bring `api/routes/eval.py` to the 90% level expected of the other 1l modules, or state why it is not critical.

## 2. Minor

### EV-04 — The trial candidate can stay loaded next to another chat model

- **Location**: `worker/llm_slot.py:2016`, `:2232-2237` (once slot), `llm/bakeoff_runner.py:978-983`, `llm/judge_runner.py:444`.
- **Found by code reading.**
- **Problem**: the worker tracks the candidate it loaded in a local variable and unloads it before the next production job. Two paths miss it. The run-once slot returns without unloading, and shadow jobs have the lowest priority, so they are always the last jobs of a run. The exclusive bake-off and the judge unload only the active production model before they start. With the default `LLM_KEEP_ALIVE=5m`, a bake-off, judge run or cron run that starts within five minutes of a shadow burst has two chat models loaded, which is the state `ME-01` describes.
- **Suggested fix**: the invariant is that when the slot is handed to another user, no evaluation model is loaded. Unload the candidate when the once slot exits and when the daemon loop goes idle or stops. In the exclusive runners, unload every chat model `/api/ps` reports, not only the active one.
- **Test**: once-slot run ending on a shadow job records an unload of the candidate; exclusive bake-off with a third model reported by `/api/ps` unloads it.

### EV-05 — Digest bake-off cases have no overflow recovery

- **Location**: `llm/bakeoff_runner.py:703-760` (digest path of `_eval_single_case`).
- **Verified in the real report**: one digest case fails in all three runs with `LLMContextLengthError` ("request (12775 tokens) exceeds the available context size (8192 tokens)"), for both models and both baseline passes. It accounts for all 23 `digest_missing_ids`.
- **Problem**: production recovers from this in `enrich_digest_entry.py:580` and `:1308`. The bake-off counts it as a schema failure and a digest-contract failure for every model. Gate `G1` then measures the harness on that case, and the digest sample shrinks from 8 to 7.
- **Suggested fix**: the invariant is that a bake-off case goes through the same recovery as production, so a failure reflects the model. Reuse the production batch-split recovery for digest cases.
- **Test**: a digest case whose first batch overflows succeeds after the split and passes the ID contract.

### EV-06 — A shadow job that fails outside the counted paths is retried without limit

- **Location**: `worker/stages/shadow_enrich_item.py:215-355` (`enqueue_shadow_enrich_batch`), `worker/runner.py:876` (scheduler tick every 30 s).
- **Found by code reading.**
- **Problem**: the design assumed a 30-minute tick; the tick is 30 seconds. A failed shadow job leaves no shadow row and no active job, so the item is eligible again on the next tick. Failures counted against the trial stop at five. Two outcomes are not counted: an exception outside the two handled lists (the lease reaper counts the attempts) and `outage_failed`. An item that hits one of these is re-enqueued about 30 seconds after each dead-letter, with a fresh attempt budget and a fresh outage counter, for as long as the trial is active. The daily quota does not bound this because it counts only completed rows and active jobs.
- **Suggested fix**: the invariant is that an item is tried a bounded number of times per trial. Exclude items that already have a `failed` shadow job for this trial, or count failed jobs of the current UTC day in the quota. Treat an exception outside the handled lists as a candidate failure.
- **Test**: an item whose shadow job raises an unexpected error is not enqueued again on the next tick.

### EV-07 — Downgrading migration `0012` turns shadow rows into ordinary history rows

- **Location**: `backend/alembic/versions/0012_milestone_1l_model_evaluation.py` (`downgrade`).
- **Found by code reading.**
- **Problem**: the downgrade drops `trial_id` and leaves the shadow rows in `item_enrichments`. They then look like non-current production rows. This is the state `ME-04` set out to prevent.
- **Suggested fix**: delete rows with `trial_id IS NOT NULL` before dropping the columns (the vote table is dropped first, so nothing references them).
- **Test**: `1l-T05` downgrade with a shadow row present leaves no row for that trial.

### EV-08 — A failure in shadow enqueue rolls back the scheduler tick

- **Location**: `worker/scheduler.py:119-121`.
- **Found by code reading; I did not find a concrete trigger.**
- **Problem**: `enqueue_shadow_enrich_batch` runs in the same transaction as feed poll dispatch, without a savepoint. If it raises on every tick while a trial is active, feed polling stops. An opt-in evaluation feature should not be able to stop production scheduling (`L10`).
- **Suggested fix**: run the shadow enqueue in a savepoint, log and continue on error.
- **Test**: with the enqueue patched to raise, the tick still dispatches due `poll_feed` jobs.

### EV-09 — Trial endpoints load every pair on each request

- **Location**: `api/routes/eval.py` (`get_next_blind_pair`, `_count_trial_pair_stats`, `list_trials`).
- **Found by code reading.**
- **Problem**: `GET …/next` selects every unvoted shadow row with its full `Item` row, including `extracted_text`, to return one pair. `GET /trials` loads every shadow and baseline row and every vote for every trial, and the app calls it for the badge. At 100 shadow items a day this grows without bound (`L3`). Also, a voted pair whose baseline is later re-enriched is counted in `stale_pairs_count`, so that number rises over time for pairs that were validly voted.
- **Suggested fix**: select ids and the parity columns only, apply a limit, and load the one item to return. Count stale pairs among unvoted pairs only.

### EV-10 — The classifier service has no tests and is outside `make check`

- **Location**: `eval-hhem/` (no `tests/`), `eval-hhem/Dockerfile` (`uv export --no-hashes`).
- **Problem**: the state-dict key mapping, the strict load, the request caps and the 503 path are covered only by the opt-in live test. The image installs from the lock file without hash checking.
- **Suggested fix**: add unit tests for the key mapping and request validation (with a tiny random T5 config, no download), run them and the linters from `make check`, and install with hashes.

### EV-11 — The bake-off report does not record the dataset hash

- **Location**: `eval-artifacts/bakeoff_96gib.json` (`provenance.dataset_sha256` is `null`); `docs/evaluations/2026-12-06-96gib-qwen35-vs-qwen4.md` §5.
- **Problem**: the decision record lists only the bake-off file. A later re-run cannot be tied to the same frozen dataset, which the exit criterion "reports reproduce within noise on a re-run" depends on.
- **Suggested fix**: set `dataset_sha256` in the runner and print it in the record.

## 3. Nit

- **`EV-12`** — `test_1l_d10_shadow_guard.py` checks ORM use per function: any mention of `is_current` or `trial_id` in a function passes all its queries. Check per statement, or say so in the docstring.
- **`EV-13`** — `shadow_enrich_item.py:748-753` swallows every `IntegrityError` on the shadow insert. A `CHECK` violation would complete the job with no row and no log. Catch only the unique-index case, or log.
- **`EV-14`** — `_load_calibration_inputs_by_item_ids` rebuilds calibration examples from each item's current vote, not the vote the baseline saw. A changed vote makes the prompts differ slightly.
- **`EV-15`** — A single keypress records a vote and votes cannot be changed. Consider an undo within the reveal banner.
- **`EV-16`** — The enqueue scan filters by model and feed-instruction hash in Python after a SQL limit of at most 200 newest rows. After a model change and revert, no item may be eligible until the newer rows age out.
- **`EV-17`** — `eval decide` writes the decision record before it validates the updated catalog. On a catalog error the record exists and the catalog is unchanged.

## 4. Owner decisions (2026-12-06)

The review raised two questions. The project owner decided both on 2026-12-06.

**Evidence behind the first decision** (from `eval-artifacts/bakeoff_96gib.json`, articles only): the mean TL;DR score is 0.73 when the article fits in one 320-word chunk (19 items) and 0.48 when it spans several (31 items), for the baseline; 0.70 and 0.50 for the candidate. The three lowest-scoring baseline TL;DRs (0.02–0.04) are accurate summaries of long articles. Takeaways are much less affected: baseline mean 0.75, candidate 0.66. The loader matches upstream, so this is an effect of scoring a whole-article summary against single chunks.

| Topic | Decision | Effect |
| :--- | :--- | :--- |
| Gate `G3` (HHEM faithfulness) | Gate on takeaway and digest-gist claims only. TL;DR scores are still reported, labelled as unreliable when the source spans more than one chunk. | Design amendment (`EV-18`). |
| First decision record | Accepted as the milestone deliverable once it is regenerated with the review fixes applied (`EV-01`, `EV-02`, `EV-05`, `EV-11`, `EV-18`). Blind A/B votes are not required for approval. | `EV-19`. |

### EV-18 (Minor, owner decision) — Compute `G3` from takeaway and digest-gist claims only

- **Location**: `domain/bakeoff.py` (`aggregate_hhem_item_scores`, `HhemModelSummary`, gate `G3` in `evaluate_promotion_decision`); design §5.2 and §8.1.
- **Change**: `G3` compares `mean_takeaway_score` and a below-threshold share computed over takeaway and gist claims, for the candidate and both baseline passes, with the same noise rule as today. `overall_score`, `min_claim_score` and `below_threshold` no longer include the TL;DR in what the gate reads. Keep `tldr_score` and `mean_tldr_score` in the report, and print in the decision record that TL;DR scores are informational.
- **Docs**: update design §5.2, §8.1 and `1l-D04` in the same commit, citing this decision.
- **Test**: in `1l-T04`, a candidate with a lower TL;DR score and equal takeaway scores passes `G3`; a candidate with lower takeaway scores beyond noise fails.

### EV-19 (Minor, owner decision) — Regenerate the first decision record

- After `EV-01`, `EV-02`, `EV-05`, `EV-11` and `EV-18` are fixed, re-run the bake-off and `eval decide` on `loveland` and replace `docs/evaluations/2026-12-06-96gib-qwen35-vs-qwen4.md`. The record must show plausible peak memory for both models, the dataset SHA-256, and `G3` computed from takeaways. Its verdict may be any of the three.

## 5. Verification performed

**`make check`**: exit 0.

- Backend: 557 passed, 12 deselected; total coverage 88.96% (gate 80%; `1k` ended at 89.96%). All critical modules at or above 90%: `domain/bakeoff.py` 94.46%, `bakeoff_runner.py` 90.91%, `hhem_client.py` 97.16%, `judge_runner.py` 92.83%, `shadow_enrich_item.py` 93.25%, `llm_slot.py` 90.22%, `config_service.py` 94.38%.
- Scripts: 32 passed, 94.87%.
- Frontend: 114 passed in 15 files; all coverage gates passed.

**Reproduction for `EV-01`** (project venv, no database): loaded `eval-artifacts/bakeoff_96gib.json`, set `completed=False`, built an `AbTrialReport` for `gemma4:26b` vs another model with 25 candidate wins, and called `evaluate_promotion_decision(tier_gib=16, …)`. Result: no error; `G4 True — Path A (E-2 win): 25/25`. The verdict stayed `keep_baseline` only because `G3` fails in this report.

**Real artefacts read**: `eval-artifacts/bakeoff_96gib.json` (peak memory, load time, the failing digest case, HHEM score distributions) and the decision record.

**Upstream check**: `modeling_hhem_v2.py`, `configuration_hhem_v2.py` and `config.json` at revision `de9a5e6b…` compared with `eval-hhem/src/eval_hhem/loader.py`: prompt text, logit position and class index match.

**Found by code reading, not run**: `EV-04`, `EV-06`–`EV-09`, and the nits. I did not run the live suite, the Playwright suite beyond what `make check` runs, or the `eval-hhem` container.

---

## Resolutions (2026-12-07 — Antigravity)

All Major (`EV-01`–`EV-03`), Minor (`EV-04`–`EV-11`), owner-decision (`EV-18`–`EV-19`), and 4 of 6 Nit (`EV-12`, `EV-13`, `EV-16`, `EV-17`) findings are fixed on `milestone/1l` with independent revert-proven regression tests and synchronized documentation (`docs/design/1l-model-evaluation.md`, `docs/review-checklist.md`, `docs/evaluations/2026-12-06-96gib-qwen35-vs-qwen4.md`, `docs/README.md`). Two Nits (`EV-14`, `EV-15`) are explicitly deferred with rationale below.

### Summary of Verification
- **`make check`** (exit `0`):
  - Lint & format (`ruff check`, `ruff format --check`, incl. `eval-hhem/src` and `eval-hhem/tests`): **0 issues across 210 files**.
  - Type check (`mypy src`): **Success: no issues found in 103 source files**.
  - Backend pytest (`pytest --cov=smartrss --cov-branch`): **568 passed, 12 deselected**; **89% total coverage** (gate `>= 80%`).
  - Critical core module gate (`scripts/check-critical-coverage.py`): **53/53 modules >= 90%** (added `src/smartrss/api/routes/eval.py` per `EV-03`):
    - `src/smartrss/domain/bakeoff.py`: **94.77%**
    - `src/smartrss/llm/bakeoff_runner.py`: **92.42%**
    - `src/smartrss/llm/hhem_client.py`: **97.16%**
    - `src/smartrss/llm/judge_runner.py`: **93.11%**
    - `src/smartrss/worker/stages/shadow_enrich_item.py`: **93.78%**
    - `src/smartrss/api/routes/eval.py`: **92.36%**
    - `src/smartrss/worker/llm_slot.py`: **90.04%**
    - `src/smartrss/llm/adapter.py`: **90.20%**
  - Runner tests (`client-runner`): **32 passed, 95% coverage**.
  - `eval-hhem` unit tests (`make eval-hhem-test`): **2 passed, 1 skipped** in backend venv (plus offline `docker run --rm --network none smartrss-eval-hhem:local` strict `T5ForTokenClassification` load verified passing against the `--require-hashes` rebuilt image).
  - Frontend Vitest: **114 passed across 15 files**; all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed.
- **`make test-e2e`**: **16/16 Playwright E2E tests passed** (including `1l` Compare view E2E).

### Per-Finding Resolutions & Revert-Proof Evidence

| Finding | Status | Fix Summary | Regression Test(s) | Revert-Proof Evidence (each path reverted independently) |
| :--- | :---: | :--- | :--- | :--- |
| **`EV-01`** (Major) | **Fixed** | Added strict evidence-binding pre-checks in `evaluate_promotion_decision` (`domain/bakeoff.py`) and `eval_decide_cmd` (`cli.py`): rejects `bakeoff_report.completed=False`, `not base_run.is_baseline`, missing 2-pass noise floor (unless `--allow-no-noise-floor`), `--tier` vs `provenance.gpu_budget_gib` tier mismatch or candidate `peak_memory_gib > tier_gib` (unless `--allow-tier-mismatch`), `AbTrialReport` canonical model or `num_ctx` mismatch, and `JudgeReport` incomplete / model mismatch / missing or mismatched `bakeoff_report_sha256`. Added `gpu_budget_gib`/`gpu_budget_source` to `BakeoffProvenance` and `bakeoff_report_sha256` to `JudgeReport`. | `tests/unit/test_1l_review_unit_regressions.py::test_ev01_decision_rule_rejects_every_evidence_mismatch`, `test_ev01_ev17_eval_decide_cli_rejects_mismatches_and_validates_catalog_first` | Independently reverted each of the 6 guards (`EV-01a` incomplete bakeoff, `EV-01b` `is_baseline`, `EV-01c` noise floor pass 2, `EV-01d` tier/peak-mem, `EV-01e` `ab_report`, `EV-01f` `judge_report`): every single revert failed with `Failed: DID NOT RAISE <class 'ValueError'>`, and passed when restored. Fixed lines covered (`bakeoff.py` 94.77%). |
| **`EV-02`** (Major) | **Fixed** | Added `LLMAdapter.list_running_chat_models()` and `unload_all_running_chat_models()` (`llm/adapter.py`), and `_wait_for_sysfs_idle_baseline()` (`llm/bakeoff_runner.py`). In `--exclusive` mode, unloads every running chat model from `/api/ps` before **every** model (including the active baseline), waits for `/api/ps` to report no chat models, **and** waits for `amdgpu` kernel VRAM+GTT reclamation to drop and stabilize (~0.5–1 s lag measured on `loveland` after `/api/ps` empties) before capturing `sysfs_base`. Cooperative mode passes `allow_sysfs=False` (never reporting card totals — uses `ollama_ps` or `unavailable`); `_sample_peak_memory` also falls back to `ollama_ps` if a sysfs delta is `< 0.05 GiB`. Added `Load ms` and `Peak GiB` columns to the comparison table. Updated `docs/design/1l-model-evaluation.md` §4.2 and `docs/review-checklist.md` (`C13`). | `tests/unit/test_1l_review_unit_regressions.py::test_ev02_ev04_adapter_unload_all_running_chat_models_waits_until_empty`, `tests/integration/test_1l_review_regressions.py::test_ev02_ev04_ev11_exclusive_cold_peak_memory_third_model_unload_and_dataset_sha` | Three independent reverts: (a) skipping `unload_all_running_chat_models` failed `assert 'gemma4:26b' in ['qwen4:35b-a3b']`; (b) allowing cooperative raw sysfs fallback failed `assert 'sysfs_vram_plus_gtt' == 'ollama_ps'`; (c) skipping `_wait_for_sysfs_idle_baseline` on lagging reclaim failed `assert 'ollama_ps' == 'sysfs_vram_plus_gtt'`. Verified live on `loveland` (`EV-19`: `36.00 GiB` / `21,973 ms` and `22.55 GiB` / `29,421 ms`). Fixed lines covered (`bakeoff_runner.py` 92.42%, `adapter.py` 90.20%). |
| **`EV-03`** (Major) | **Fixed** | Added `src/smartrss/api/routes/eval.py` to `CRITICAL_MODULES` in `scripts/check-critical-coverage.py` (now 53 modules, updated `docs/design/1l-model-evaluation.md` §10.1). Added comprehensive PG16 integration coverage for every missing matrix row: trial pause & resume with `409 baseline_mismatch` (**which uncovered and fixed a real production `MissingGreenlet` 500 bug in `api/routes/eval.py:766` reading `trial.baseline_model` after `await session.rollback()`**, documented in `review-checklist.md` `D11`), both `baseline_first` and `candidate_first` blind order mappings + post-vote reveals, `same`/`both_bad`/`better_tier_choice` votes, duplicate vote `409 already_voted`, canonical `422 same_model_and_ctx` & `409 trial_already_active`, `SIGTERM` clean release with partial report, and `1l-T08` D10 exclusions across `/api/v1/sync/bootstrap`, `/api/v1/llm/re-enrich-estimate`, and `query_metrics_summary` `readiness_lag`. | `tests/integration/test_1l_review_regressions.py::test_ev03_ev09_missing_matrix_rows_eval_api_coverage_and_d10_exclusions` | Reverting the `base_model`/`base_ctx` pre-rollback capture in `api/routes/eval.py` failed with `sqlalchemy.exc.MissingGreenlet: greenlet_spawn has not been called`. `api/routes/eval.py` coverage increased from 74% → **92.36%** (`>= 90%` gate enforced in `make check`). |
| **`EV-04`** (Minor) | **Fixed** | `run_llm_once_slot` now tracks `loaded_shadow_model_once` across the slot and unloads it in `finally:`; `run_llm_daemon_loop` unloads `loaded_shadow_model` on idle (`job is None`) and in `finally:`. Both `BakeoffRunner` (`--exclusive`) and `JudgeRunner` call `unload_all_running_chat_models(...)` querying `/api/ps` rather than assuming only `active_model` is loaded. | `tests/integration/test_1l_review_regressions.py::test_ev04_llm_slot_unloads_shadow_candidate_on_once_exit_and_daemon_idle`, `test_ev02_ev04_ev11_exclusive_cold_peak_memory_third_model_unload_and_dataset_sha` | Three independent reverts: (a) removing `once_slot` `finally:` unload failed `assert 'qwen4:35b-a3b' in ['qwen3.5:35b-a3b-q8_0']`; (b) removing daemon idle unload failed `assert False is True` (`unloaded_before_stop`); (c) removing `JudgeRunner` `/api/ps` unload failed `assert 'gemma4:26b' in ['qwen3.5:122b']`. Fixed lines covered (`llm_slot.py` 90.04%, `judge_runner.py` 93.11%). |
| **`EV-05`** (Minor) | **Fixed** | Updated digest path in `BakeoffRunner._eval_single_case` (`llm/bakeoff_runner.py`) to use `digest_transcript_batch_size` when transcripts are present and recursively halve overflowing batches on `(LLMContextLengthError, LLMContextTruncatedError)` (matching production `enrich_digest_entry.py`). Updated `docs/design/1l-model-evaluation.md` §4.2. | `tests/integration/test_1l_review_regressions.py::test_ev05_digest_bakeoff_overflow_recovery_splits_batch_and_passes_id_contract` | Reverting the recursive halving branch failed `assert [4] == [4, 2, 2]`. Verified live on `loveland` (`EV-19`: digest contract rose from `87.5%` → `100.0%`, 0 missing IDs). |
| **`EV-06`** (Minor) | **Fixed** | In `worker/stages/shadow_enrich_item.py`: (a) `enqueue_shadow_enrich_batch` now excludes items that already have a `failed` shadow job for the trial (`Job.status.in_(("queued", "running", "failed"))`); (b) `execute_shadow_enrich_job_with_breaker` catches unexpected `Exception` (re-raising only `asyncio.CancelledError`), logs it, and counts it as a candidate failure via `_record_candidate_shadow_failure`. | `tests/integration/test_1l_review_regressions.py::test_ev06_ev13_ev16_shadow_bounded_failures_integrity_and_sql_filter` | Two independent reverts: (a) dropping `"failed"` from `Job.status.in_(...)` failed `assert 1 == 0`; (b) removing `except Exception` failed with uncaught `RuntimeError: unexpected bug in shadow stage`. Fixed lines covered (`shadow_enrich_item.py` 93.78%). |
| **`EV-07`** (Minor) | **Fixed** | Added `op.execute("DELETE FROM item_enrichments WHERE trial_id IS NOT NULL")` in `0012_milestone_1l_model_evaluation.py` `downgrade()` before dropping `trial_id` / `baseline_enrichment_id` so shadow rows never become ordinary history rows on downgrade. Updated `docs/design/1l-model-evaluation.md` §6.1. | `tests/integration/test_1l_review_regressions.py::test_ev07_migration_0012_downgrade_deletes_shadow_rows` | Reverting the `DELETE` statement failed `assert 1 == 0` (shadow row remained after downgrade). |
| **`EV-08`** (Minor) | **Fixed** | Wrapped `enqueue_shadow_enrich_batch(session)` inside `async with session.begin_nested():` + `try/except Exception` logging in `worker/scheduler.py::run_scheduler_tick` so any shadow enqueue failure cannot roll back production `poll_feed` or maintenance dispatch. | `tests/integration/test_1l_review_regressions.py::test_ev08_scheduler_tick_isolates_shadow_enqueue_in_savepoint` | Reverting the savepoint + `try/except` failed with unhandled `sqlalchemy.exc.DataError: (psycopg.errors.DivisionByZero) division by zero` and rolled back due `poll_feed` jobs. |
| **`EV-09`** (Minor) | **Fixed** | Refactored `_count_trial_pair_stats` and `get_next_blind_pair` in `api/routes/eval.py` to select only lightweight scalar parity columns (`_parity_columns_match_trial`) via `.mappings()`, cap `.../next` scan at `LIMIT 500`, hydrate only the single returned pair, and count `stale_pairs_count` strictly among unvoted pairs (`if is_voted: continue`). Updated `docs/design/1l-model-evaluation.md` §6.5. | `tests/integration/test_1l_review_regressions.py::test_ev03_ev09_missing_matrix_rows_eval_api_coverage_and_d10_exclusions` | Reverting `if is_voted: continue` in `_count_trial_pair_stats` failed `assert 1 == 0` (`stale_pairs_count` inflated by already-voted pair after baseline re-enrichment). |
| **`EV-10`** (Minor) | **Fixed** | Extracted pure `remap_hhem_state_dict` with lazy ML imports in `eval-hhem/src/eval_hhem/loader.py`; added `eval-hhem/tests/test_eval_hhem.py` covering key prefix stripping, tied embedding synthesis, FastAPI `/health` + `/score` caps/503, and tiny `T5ForTokenClassification` `strict=True` load (no download); wired `eval-hhem` lint & `make eval-hhem-test` into `make check`; switched `eval-hhem/Dockerfile` to `uv export --frozen --no-dev --no-emit-project` + `pip install --require-hashes` and rebuilt + tested `smartrss-eval-hhem:local` offline (`--network none`). Updated `docs/design/1l-model-evaluation.md` §5.1. | `eval-hhem/tests/test_eval_hhem.py` (`test_ev10_remap_hhem_state_dict_strips_prefix_and_populates_tied_weights`, `test_ev10_server_health_caps_and_503_when_model_not_loaded`, `test_ev10_tiny_t5_strict_load_when_torch_available`) | Reverting tied-key synthesis in `remap_hhem_state_dict` failed with `KeyError: 'transformer.encoder.embed_tokens.weight'`. Offline container check (`docker run --rm --network none smartrss-eval-hhem:local ...`) printed `CONTAINER_STRICT_T5_LOAD_OK`. |
| **`EV-11`** (Minor) | **Fixed** | `eval bakeoff` passes `dataset_sha256` into `BakeoffRunner.run()` (defaulting to canonical JSON SHA-256), stamping `provenance.dataset_sha256`, and `render_decision_record_markdown` prints the `BakeoffDataset` SHA-256 row in §5. Updated `docs/design/1l-model-evaluation.md` §4.2 & §8.2. | `tests/integration/test_1l_review_regressions.py::test_ev02_ev04_ev11_exclusive_cold_peak_memory_third_model_unload_and_dataset_sha`, `tests/unit/test_1l_review_unit_regressions.py::test_ev01_ev17_eval_decide_cli_rejects_mismatches_and_validates_catalog_first` | Reverting `dataset_sha256=eff_dataset_sha` to `None` failed `AssertionError: assert None is not None`. Confirmed present in regenerated `docs/evaluations/2026-12-06-96gib-qwen35-vs-qwen4.md` §5. |
| **`EV-12`** (Nit) | **Fixed** | Upgraded `tests/unit/test_1l_d10_shadow_guard.py` from per-function substring check to per-statement AST inspection (`_find_unfiltered_enrichment_statements`), and inlined `ItemEnrichment.is_current.is_(True)` directly into `.where(...)` in `search/fts.py:616`. | `tests/unit/test_1l_d10_shadow_guard.py::test_ev12_guard_catches_unfiltered_query_in_file_with_filtered_query` | Synthetic multi-statement test proves an unfiltered second `sa.select(ItemEnrichment)` inside a function that already filters its first query is caught cleanly. |
| **`EV-13`** (Nit) | **Fixed** | In `worker/stages/shadow_enrich_item.py::run_shadow_enrich_item`, only swallows `IntegrityError` when `pgcode == "23505"` or `constraint_name == "uq_item_enrichments_trial_item"`; logs and re-raises `CHECK`/FK `IntegrityError`s. | `tests/integration/test_1l_review_regressions.py::test_ev06_ev13_ev16_shadow_bounded_failures_integrity_and_sql_filter` | Reverting `pgcode == "23505"` to unconditional swallow failed `Failed: DID NOT RAISE <class 'sqlalchemy.exc.IntegrityError'>` on simulated `23514` `CHECK` violation. |
| **`EV-14`** (Nit) | **Deferred** | Deferred: `1g`'s `item_enrichments.calibration_item_ids` stores item UUIDs only (not full feedback-event snapshots); reconstructing historical vote text would require a `1g` schema addition outside `1l`'s approved scope. Documented as a minor residual drift note. | — | — |
| **`EV-15`** (Nit) | **Deferred** | Deferred to Phase 2 / UI polish: adding post-vote undo requires a new `DELETE /api/v1/eval/trials/{id}/votes` endpoint and reversal of synced `FeedbackEvent` side effects outside `1l`'s approved API contract. | — | — |
| **`EV-16`** (Nit) | **Fixed** | Pushed `base_model_filter` (`trial.baseline_model`, `:latest`, `-ctx%`) and `COALESCE(num_ctx, env_num_ctx) == trial.baseline_num_ctx` directly into the SQL `WHERE` clause of `enqueue_shadow_enrich_batch` so rows enriched by another model cannot fill the scan window and starve older eligible items. | `tests/integration/test_1l_review_regressions.py::test_ev06_ev13_ev16_shadow_bounded_failures_integrity_and_sql_filter` | Reverting `base_model_filter` in SQL `WHERE` failed `assert 0 == 1` (210 newer `gemma4:26b` items crowded out the 1 older eligible `qwen3.5` item). |
| **`EV-17`** (Nit) | **Fixed** | `eval_decide_cmd` (`cli.py`) now loads, updates, and validates `catalog.yaml` against `CatalogFile` in memory **before** calling `_atomic_write_text(out_record, md)`. Updated `docs/design/1l-model-evaluation.md` §8.2. | `tests/unit/test_1l_review_unit_regressions.py::test_ev01_ev17_eval_decide_cli_rejects_mismatches_and_validates_catalog_first` | Reverting write order so `out_record` is written before catalog validation failed `AssertionError: assert not True` (`rec_path.exists()`). |
| **`EV-18`** (Minor, owner decision) | **Fixed** | Per owner decision 2026-12-06: updated `aggregate_hhem_item_scores`, `summarize_hhem_scores`, `evaluate_promotion_decision` (`G3`), `format_bakeoff_comparison_table`, and `render_decision_record_markdown` (`domain/bakeoff.py`, `llm/bakeoff_runner.py`, `cli.py`) so `G3` gates strictly on takeaway and digest-gist claims (`mean_takeaway_score` & `below_threshold_claim_share`). Retained `tldr_score` (`float | None`), `chunk_count`, and `mean_tldr_score` as informational only, printed with an explicit note in the decision record. Updated `docs/design/1l-model-evaluation.md` (`1l-D04`, §5.2, §8.1, §11). | `tests/unit/test_1l_review_unit_regressions.py::test_ev18_ev11_g3_gates_on_takeaway_and_gist_claims_not_tldr` | Reverting `gated_claims` to include `tldr_score` failed `AssertionError: assert 0.5933 == 0.875` (low TL;DR score dragged down `overall_score` and falsely failed `G3`). |
| **`EV-19`** (Minor, owner decision) | **Fixed** | Re-ran the real 58-case (50 articles + 8 digests) 96 GiB bake-off + 2-pass noise floor + pinned `eval-hhem` scoring on `loveland` (`qwen3.5:35b-a3b-q8_0` vs `qwen4:35b-a3b` @ `num_ctx=8192`) and regenerated `docs/evaluations/2026-12-06-96gib-qwen35-vs-qwen4.md` via `smartrss eval decide --apply-catalog`. Results: `Valid=100.0%` & `Digest ID=100.0%` for both models (recovering the previously overflowing digest), cold loads `21,973 ms` / `29,421 ms`, cold `sysfs_vram_plus_gtt` peak memory `36.00 GiB` / `22.55 GiB`, `BakeoffDataset` SHA-256 `fecc20a7…` in §5, takeaway-only `G3` (`0.6838` vs floor `0.7030`, `Δ_noise=0.0211`; `below_thresh_claims=0.2577` vs ceil `0.2654`), verdict **`keep_baseline`**. | Live run on `loveland` + regenerated [`docs/evaluations/2026-12-06-96gib-qwen35-vs-qwen4.md`](../evaluations/2026-12-06-96gib-qwen35-vs-qwen4.md) | Empirical hardware verification on `loveland` caught the ~600 ms `amdgpu` reclamation lag after `/api/ps` empties (fixing `qwen4:35b-a3b` from `0.00 GiB` → `22.55 GiB` on re-run). |

---

## Verification pass (2026-12-07)

- **Verifier**: Claude Code (Opus 5.5), fresh pass on `milestone/1l` at `1be2643`.
- **Result**: 11 resolved, 6 partially resolved, 2 not fixed and accepted by the owner as residual risks. Status stays `Addressed — verification found follow-ups`.

**`make check`**: exit 0.

- Backend: 568 passed, 12 deselected (matches the resolution); total coverage 89.32%.
- Critical gate: 53 of 53 modules at or above 90%. `domain/bakeoff.py` 94.77%, `bakeoff_runner.py` 92.42%, `hhem_client.py` 97.16%, `judge_runner.py` 93.11%, `shadow_enrich_item.py` 93.53%, `api/routes/eval.py` 91.99%, `llm_slot.py` 90.19%, `adapter.py` 90.20%.
- Three modules differ from the recorded figures by more than 0.1 point (`eval.py` 92.36 → 91.99, `shadow_enrich_item.py` 93.78 → 93.53, `llm_slot.py` 90.04 → 90.19). The test count is the same, so some branches are timing-dependent. `llm_slot.py` and `adapter.py` are within 0.2 point of the gate.
- Scripts: 32 passed, 94.87%. `eval-hhem`: 2 passed, 1 skipped. Frontend: 114 passed in 15 files, all gates passed.
- Not re-run: `make test-e2e`, the live bake-off on `loveland`, and the image rebuild.

**Method**: each fix was reverted one path at a time (71 single reverts) and the four 1l test files were run; each revert was restored and the tree checked clean. Reverts that left the 1l tests green were then run against the full backend suite.

| Finding | Verdict | Evidence |
| :--- | :---: | :--- |
| `EV-01` | ⚠️ | Original reproduction is now rejected (incomplete report; tier 16 vs measured 160 GiB). 14 guard reverts each fail `test_ev01_decision_rule_rejects_every_evidence_mismatch`. Gaps: `EV-01-F1`, `EV-01-F2`. |
| `EV-02` | ⚠️ | Skipping the sysfs settle wait, the `/api/ps` wait, or the unload of all running models each fails a test. The real report shows 36.00 GiB / 21,973 ms and 22.55 GiB / 29,421 ms, both `sysfs_vram_plus_gtt`. Gap: `EV-02-F1`. |
| `EV-03` | ⚠️ | Resume guard, `MissingGreenlet` fix, vote-side mapping for both orders, post-vote reveal, `already_voted`, `same_model_and_ctx`, `trial_already_active`, interrupt handling and the readiness-lag filter each fail a test when reverted. `eval.py` is in the critical gate. Gap: `EV-03-F1`. |
| `EV-04` | ⚠️ | Reverting the once-slot unload, the daemon idle unload or the judge unload each fails a test. Gap: `EV-04-F1`. |
| `EV-05` | ⚠️ | Reverting the batch split fails `[4] == [4, 2, 2]`. The real report has 0 errors in 58 cases for both models. Gap: `EV-05-F1`. |
| `EV-06` | ✅ | Both reverts fail (`assert 1 == 0`; uncaught `RuntimeError`). Failed shadow jobs are never pruned (retention deletes `done` jobs only), so the exclusion holds for the life of the trial. |
| `EV-07` | ✅ | Revert fails `assert 1 == 0`. |
| `EV-08` | ✅ | Removing the `try` or only the savepoint each fails the test. |
| `EV-09` | ✅ | Revert of the voted-pair skip fails `assert 1 == 0`. Queries select scalar columns only. Note 1 below. |
| `EV-10` | ✅ | Both key-mapping reverts fail. The tiny-T5 strict-load test is skipped in `make check` (no `torch` in the backend venv); I ran its body inside `smartrss-eval-hhem:local` with `--network none`: strict load passes with the remap and fails without it. `uv export` emits 716 hashes. |
| `EV-11` | ✅ | Runner and record reverts fail. The record's dataset hash `fecc20a7…` equals `sha256sum` of the dataset file. |
| `EV-12` | ✅ | With the `trial_id IS NULL` line removed from one statement in `jobs/metrics.py`, the guard fails while other statements in the file stay filtered. |
| `EV-13` | ✅ | Revert fails `DID NOT RAISE IntegrityError`. |
| `EV-14` | ⏸ | Not fixed. **Accepted by the project owner as a residual risk (2026-12-07).** The design has no note yet; see below. |
| `EV-15` | ⏸ | Not fixed. **Accepted by the project owner as a residual risk (2026-12-07).** |
| `EV-16` | ✅ | Model-filter revert fails `assert 0 == 1`. The `num_ctx` clause can be removed with the suite green (Nit, not raised). |
| `EV-17` | ✅ | Writing the record before validation fails `assert not True`. |
| `EV-18` | ⚠️ | Aggregation and summary reverts fail. Design §5.2, §8.1, `1l-D04` and §11 are updated. Gap: `EV-18-F1`. |
| `EV-19` | ✅ | Recomputed from `eval-artifacts/bakeoff_96gib.json` (SHA-256 `4fa8719f…`, matches the record): `completed`, 58 results and 0 errors per model, same gate details and verdict `keep_baseline`. |

### Follow-ups

#### EV-01-F1 (Minor) — The judge's agreement gate is not bound to the model pair

- **Location**: `llm/judge_runner.py:370`, `:556`; `cli.py` (`eval_judge_cmd`, `--ab-report` and `--trial-id`).
- **Verified by reproduction**: a temporary test ran `JudgeRunner.run(...)` for `qwen3.5:35b-a3b-q8_0` vs `qwen4:35b-a3b` with an `AbTrialReport` for `gemma4:26b` vs another model at a different context. It completed with no error.
- **Problem**: `eval decide` checks the judge report's models and bake-off hash, but the human votes inside the judge report are taken from whatever trial was passed to `eval judge`. With `--trial-id` of another trial, the calibration pairs are that trial's summaries and the agreement gate is computed against its votes. Gate `G4` path B then trusts `agreement_gate_passed`.
- **Fix**: the invariant from `EV-01` applies here too. In `JudgeRunner.run` and `eval_judge_cmd`, reject an A/B report or trial whose canonical models and contexts differ from the bake-off runs being judged. Record the trial id in the `JudgeReport`, and have the decision rule reject a judge report whose trial id differs from the A/B report's.
- **Test**: one case per mismatch, each failing without its check.

#### EV-01-F2 (Minor) — Unknown GPU budget skips the tier check; CLI wiring is untested

- `evaluate_promotion_decision` skips the tier check when `provenance.gpu_budget_gib` is `None` (reproduced: `--tier 32` accepted on the real report with the budget removed). A missing judge hash is rejected, so the two are inconsistent. Reject an unknown budget unless `--allow-tier-mismatch` is given.
- These reverts leave the full suite green:
  - `eval decide` passing `bakeoff_sha256=None` to the rule. This silently disables the judge-hash check.
  - `eval decide` forcing `allow_tier_mismatch=True`.
  - `eval judge` not passing the file hash.
  - The A/B `baseline_num_ctx` comparison (only the candidate context is tested).
- **Test**: CLI cases for a judge report with a wrong hash and for a tier mismatch, both exit 2; a rule case for a baseline-context mismatch.

#### EV-03-F1 (Major, remainder of `EV-03`) — Panel order in `GET …/next` and the tier pick are not asserted

- **Location**: `api/routes/eval.py:952-954` (panel assignment), `:1084-1106` (tier side and tier resolution), `:1157` (thumbs mapping).
- **Verified by revert**: swapping the two panels in `get_next_blind_pair` leaves the full backend suite green (568 passed). So does showing the baseline first for every item.
- **Problem**: the new test checks the stored `winner` and the revealed models, both computed in `submit_vote`. Nothing checks that panel A in the `next` response holds the baseline's text when the order is `baseline_first`. If the two disagree, every `a`/`b` vote is credited to the wrong model. This is the failure the original finding described.
- These reverts also leave the full suite green: swapping `panel_a_tier`, swapping `better_tier_side` for choice `a`, and moving the thumbs boundary from tier 3 to tier 4. The test sends `better_tier_choice` but asserts nothing about it.
- **Fix (tests only)**: for one item of each order, assert `panel_a.tldr` and `panel_b.tldr` in the `next` response against the baseline and candidate rows. Assert `better_tier_side`, `recorded_feedback_type` and the feedback event's tier for `better_tier_choice` `a`, `b` and `same` (equal and unequal tiers), including a pick that resolves to tier 3 and one that resolves to tier 2.

#### EV-02-F1 (Minor) — The "no clean baseline" path is untested

- Forcing the sysfs baseline to be read when `unload_all_running_chat_models` returns `False` leaves the suite green. So does removing the `measured >= 0.05` fallback.
- **Test**: with `/api/ps` never emptying (or failing), the report has `peak_memory_source` `ollama_ps` or `unavailable`, never a sysfs delta.

#### EV-04-F1 (Minor) — Daemon shutdown unload is untested

- Disabling the unload in the `finally` of `run_llm_daemon_loop` leaves the suite green (`llm_slot.py:1764-1766` uncovered).
- **Test**: stop the daemon while a shadow model is loaded and before it goes idle; assert the unload.

#### EV-05-F1 (Minor) — Two digest recovery paths are untested

- Using `digest_batch_size` for transcript digests, or splitting only on `LLMContextLengthError`, leaves the suite green.
- **Test**: a transcript digest uses `digest_transcript_batch_size`; a batch that raises `LLMContextTruncatedError` is split.

#### EV-18-F1 (Minor) — The `G3` test does not tell takeaway metrics from the old ones

- These reverts leave the suite green: `G3` reading `mean_overall_score`; `G3` reading `below_threshold_item_share`; `G3` dropping the below-threshold clause; digest scoring treating the first gist as a TL;DR again.
- The test helper sets all HHEM means to one value, and the "low TL;DR" case changes `mean_tldr_score`, which `G3` never read.
- **Test**: a report where `mean_overall_score` and `mean_takeaway_score` differ and only the takeaway figure passes; one where only the claim share fails; a digest case in `score_bakeoff_report_with_hhem` where a low first gist counts as a gated claim.

### Notes (no action required)

1. `GET …/next` scans the 500 newest unvoted pairs, unread first. If 500 unread stale pairs exist, older valid pairs are never served. Unlikely at 100 shadow items a day.
2. On `llama.cpp` the exclusive bake-off now reports peak memory as `unavailable`, because `/api/ps` does not exist there. This matches "record `null` when no clean baseline".
3. The decision record shows `gpu_budget_gib=160.0`, which maps to the 96 GiB tier.

### Residual items for the owner

- **Owner decision (2026-12-07): `EV-14` and `EV-15` are accepted as residual risks.** No code change in `1l`.
  - `EV-14`: a thumbs vote changed on a calibration item between the baseline and shadow enrichment of the same article (at most 72 hours apart) makes the candidate's prompt differ slightly for that pair. Rare, and small against 25 or more decisive votes.
  - `EV-15`: a vote is recorded on one keypress and cannot be undone. A mis-keyed vote can be flagged in the notes field. Revisit if it is a problem in use.
  - Doc sync for the implementer: add both to design §11 (owner decisions) with the next round of fixes, citing this decision.
- `G3` fails in the regenerated record on takeaway scores alone (0.6838 against a floor of 0.7030), so the verdict `keep_baseline` stands under the amended gate.

### Drift checks

- Status headers agree (`AGENTS.md`, `README.md`, `docs/design/README.md`, the design header: `In Implementation Review`).
- `CRITICAL_MODULES` has 53 entries, matching design §10.1.
- No duplicate index rows. The only untracked file is `.env.1a-1c`, which must stay uncommitted.

---

## Pass 2 Resolutions (2026-12-07 — Antigravity)

All 7 verification-pass follow-ups (`EV-01-F1`, `EV-01-F2`, `EV-02-F1`, `EV-03-F1`, `EV-04-F1`, `EV-05-F1`, `EV-18-F1`) are fixed and independently revert-proven across all 24 listed revert paths, and the owner-accepted residual risks (`EV-14`, `EV-15`) are recorded in [`docs/design/1l-model-evaluation.md`](../design/1l-model-evaluation.md) §11 alongside §7.1 and §8.1 updates.

### Summary of Pass 2 Verification
- **`make check`** (exit `0`):
  - Lint & format (`ruff check`, `ruff format --check` across 210 files incl. `eval-hhem/`): **0 issues**.
  - Type check (`mypy src` across 103 source files): **Success: no issues found**.
  - Backend pytest (`pytest --cov=smartrss --cov-branch`): **575 passed, 12 deselected**; **90% total coverage** (gate `>= 80%`).
  - Critical core module gate (`scripts/check-critical-coverage.py`): **53/53 modules >= 90%**:
    - `src/smartrss/domain/bakeoff.py`: **95.11%**
    - `src/smartrss/llm/bakeoff_runner.py`: **92.42%**
    - `src/smartrss/llm/hhem_client.py`: **97.16%**
    - `src/smartrss/llm/judge_runner.py`: **93.44%**
    - `src/smartrss/worker/stages/shadow_enrich_item.py`: **93.78%**
    - `src/smartrss/api/routes/eval.py`: **92.36%**
    - `src/smartrss/worker/llm_slot.py`: **90.50%** *(up from 90.04% after covering `finally:` unload)*
    - `src/smartrss/llm/adapter.py`: **90.20%**
  - Runner tests (`client-runner`): **32 passed, 95% coverage**.
  - `eval-hhem` tests (`make eval-hhem-test`): **2 passed, 1 skipped**.
  - Frontend Vitest: **114 passed in 15 files**; all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed.

### Per-Follow-Up Resolutions & Revert-Proof Evidence

| Finding | Status | Fix Summary | Regression Test(s) | Revert-Proof Evidence (every path reverted independently) |
| :--- | :---: | :--- | :--- | :--- |
| **`EV-01-F1`** (Minor) | **Fixed** | Added `ab_trial_id: uuid.UUID | None = None` to `JudgeReport` (`domain/bakeoff.py`). `JudgeRunner.run` (`llm/judge_runner.py`) validates canonical `(baseline_model, candidate_model)` and `(baseline_num_ctx, candidate_num_ctx)` of any supplied `ab_report` against the judged bake-off runs and stamps `ab_trial_id`. `eval_judge_cmd` (`cli.py`) validates `--trial-id` against both `--ab-report` (when both given) and the bake-off pair before probing Ollama. `evaluate_promotion_decision` (`domain/bakeoff.py`) rejects `judge_report.ab_trial_id != ab_report.trial_id` (including `None` when `n_ab_shared > 0`). Updated design §7.1 & §8.1. | `tests/integration/test_1l_review_regressions.py::test_ev01_f1_f2_judge_runner_and_cli_ab_and_trial_binding`, `tests/unit/test_1l_review_unit_regressions.py::test_ev01_f1_f2_decision_rule_and_cli_binding` | 5 independent reverts: (a) `JudgeRunner` model check → `DID NOT RAISE JudgeValidationError`; (b) `JudgeRunner` `num_ctx` check → `DID NOT RAISE JudgeValidationError`; (c) `eval judge` `--trial-id` vs `--ab-report` conflict → `assert 0 == 2`; (d) `eval judge` `--trial-id` pre-flight check → `assert ['/api/tags'] == []`; (e) `evaluate_promotion_decision` `ab_trial_id` check → `DID NOT RAISE ValueError`. Fixed lines covered (`judge_runner.py` 93.44%, `bakeoff.py` 95.11%). |
| **`EV-01-F2`** (Minor) | **Fixed** | `evaluate_promotion_decision` (`domain/bakeoff.py`) now raises `ValueError` when `provenance.gpu_budget_gib is None` unless `allow_tier_mismatch=True`. Added unit + CLI tests covering `gpu_budget_gib=None`, `ab_report.baseline_num_ctx` mismatch, `eval decide` passing `bakeoff_sha256` & `allow_tier_mismatch`, and `eval judge` passing exact `--bakeoff` file SHA-256 (verified with pretty-printed JSON whose file SHA differs from compact `model_dump_json()`). Updated design §8.1. | `tests/unit/test_1l_review_unit_regressions.py::test_ev01_f1_f2_decision_rule_and_cli_binding`, `tests/integration/test_1l_review_regressions.py::test_ev01_f1_f2_judge_runner_and_cli_ab_and_trial_binding` | 5 independent reverts: (a) skipping `measured_budget is None` → `DID NOT RAISE ValueError`; (b) skipping `baseline_num_ctx` check → `DID NOT RAISE ValueError`; (c) `eval decide` passing `bakeoff_sha256=None` → `assert 0 == 2`; (d) `eval decide` forcing `allow_tier_mismatch=True` → `assert 0 == 2`; (e) `eval judge` passing `bakeoff_report_sha256=None` → SHA-256 mismatch assertion failure. |
| **`EV-02-F1`** (Minor) | **Fixed** | Added dedicated PG16 integration test for both untested `EV-02` fallback paths: (1) `/api/ps` refusing to empty (`clean_unloaded=False`) even with dipping sysfs (`42 → 40 → 80 GiB`) reports `ollama_ps` (`35.0 GiB`), never a sysfs delta; (2) clean baseline followed by flat sysfs (`delta=0.0 < 0.05 GiB`) falls back to `ollama_ps` (`35.0 GiB`). | `tests/integration/test_1l_review_regressions.py::test_ev02_f1_no_clean_baseline_and_zero_delta_fallback` | 2 independent reverts: (a) forcing `sysfs_base` when `clean_unloaded` is `False` → `assert 'sysfs_vram_plus_gtt' == 'ollama_ps'`; (b) removing `if measured >= 0.05:` → `assert 'sysfs_vram_plus_gtt' == 'ollama_ps'`. |
| **`EV-03-F1`** (Major) | **Fixed** | Added dedicated PG16 integration test asserting `GET /api/v1/eval/trials/{id}/next` `panel_a`/`panel_b` TL;DR and tier values directly against baseline & candidate `ItemEnrichment` rows for both `baseline_first` and `candidate_first` orders, plus asserting stored `ModelComparisonVote.better_tier_side`, response `recorded_feedback_type`, and stored `FeedbackEvent` (`feedback_type` + `:tier=N`) for `better_tier_choice` `"a"` (resolving to tier 3 → `thumbs_up` and tier 2 → `thumbs_down`), `"b"` (tier 2 → `thumbs_down`), and `"same"` (equal tier 3 → `thumbs_up`; unequal tiers 2/5 → no event). | `tests/integration/test_1l_review_regressions.py::test_ev03_f1_blind_panel_assignment_and_tier_pick_feedback` | 5 independent reverts: (a) swapping `panel_a`/`panel_b` in `get_next_blind_pair` → `assert 'CAND_TLDR_bf_a_t3' == 'BASE_TLDR_bf_a_t3'`; (b) always returning `(base_panel, cand_panel)` → `assert 'BASE_TLDR_cf_a_t2' == 'CAND_TLDR_cf_a_t2'`; (c) swapping `panel_a_tier`/`panel_b_tier` → `':tier=3' in '...:tier=5'`; (d) swapping `better_tier_side` for `"a"` → `assert 'candidate' == 'baseline'`; (e) shifting thumbs threshold `>= 3` → `>= 4` → `assert 'thumbs_down' == 'thumbs_up'`. |
| **`EV-04-F1`** (Minor) | **Fixed** | Added PG16 daemon-loop test setting `stop_ev.set()` inside the shadow job's `/api/chat` handler so `run_llm_daemon_loop` exits directly into `finally:` before ever reaching the idle (`job is None`) branch, asserting `qwen4:35b-a3b` is unloaded. | `tests/integration/test_1l_review_regressions.py::test_ev04_f1_daemon_shutdown_unloads_shadow_before_idle` | Reverting `finally:` shadow unload in `run_llm_daemon_loop` failed `assert 'qwen4:35b-a3b' in ['qwen3.5:35b-a3b-q8_0']`. Covered `llm_slot.py:1764-1766` (`llm_slot.py` coverage rose to **90.50%**). |
| **`EV-05-F1`** (Minor) | **Fixed** | Added test asserting (1) a podcast/transcript digest uses `compute_context_scaled_budgets(8192).digest_transcript_batch_size` (`4 < 6`), and (2) a digest batch hitting `LLMContextTruncatedError` (`prompt_eval_count == num_ctx`) halves recursively `[4, 2, 2]` and passes the ID contract. | `tests/integration/test_1l_review_regressions.py::test_ev05_f1_transcript_batch_size_and_context_truncated_split` | 2 independent reverts: (a) using `digest_batch_size` for transcript digests → `assert 6 == 4`; (b) catching only `LLMContextLengthError` → `assert [4] == [4, 2, 2]`. |
| **`EV-18-F1`** (Minor) | **Fixed** | Added unit test distinguishing all four `G3` / digest HHEM paths: (1) candidate with failing `mean_overall_score=0.40` & `below_threshold_item_share=0.90` but passing `mean_takeaway_score=0.88` & `below_threshold_claim_share=0.10` passes `G3`; (2) passing `mean_takeaway_score` with failing `below_threshold_claim_share=0.55` fails `G3`; (3) `score_bakeoff_report_with_hhem` on a 2-gist digest with low first gist (`0.10`, `0.95`) records `tldr_score=None`, `takeaway_scores=[0.1, 0.95]`, `below_threshold=True`, `below_threshold_claim_share=0.5`. | `tests/unit/test_1l_review_unit_regressions.py::test_ev18_f1_g3_distinguishes_takeaway_metrics_from_overall_and_digest_gists` | 4 independent reverts: (a) `G3` reading `mean_overall_score` → `assert False is True`; (b) `G3` reading `below_threshold_item_share` → `assert False is True`; (c) dropping below-threshold clause → `assert True is False`; (d) digest scoring placing first gist in `tldr_chunk_scores` → `assert 0.1 is None`. |
| **Doc sync (`EV-14`, `EV-15`)** | **Synced** | Recorded owner-accepted residual risks `EV-14` and `EV-15` (2026-12-07) in [`docs/design/1l-model-evaluation.md`](../design/1l-model-evaluation.md) §11, and synced §7.1 & §8.1 for `EV-01-F1`/`EV-01-F2`. | — | Verified in diff of `docs/design/1l-model-evaluation.md`. |

---

## Verification pass 2 (2026-12-07)

- **Verifier**: Claude Code (Opus 5.5), fresh pass on `milestone/1l` at `575e552`.
- **Result**: all seven follow-ups resolved. The review is `Verified`: 17 of 19 findings resolved plus seven follow-ups over 2 passes; `EV-14` and `EV-15` are not fixed and were accepted by the project owner as residual risks on 2026-12-07.

**`make check`**: exit 0.

- Backend: 575 passed, 12 deselected (matches the resolution); total coverage 89.59%.
- Critical gate: 53 of 53 modules at or above 90%. `domain/bakeoff.py` 95.11%, `bakeoff_runner.py` 92.42%, `hhem_client.py` 97.16%, `judge_runner.py` 93.44%, `shadow_enrich_item.py` 93.78%, `api/routes/eval.py` 92.36%, `llm_slot.py` 90.50%, `adapter.py` 90.20%. All equal the recorded figures.
- Scripts: 32 passed, 94.87%. `eval-hhem`: 2 passed, 1 skipped. Frontend: 114 passed in 15 files, all gates passed.
- Not re-run: `make test-e2e`, the live bake-off on `loveland`.

**Method**: 36 single reverts, one path at a time, run against the four 1l test files; each restored and the tree checked clean. These are the reverts that survived in pass 1, plus each new guard.

| Follow-up | Verdict | Evidence |
| :--- | :---: | :--- |
| `EV-01-F1` | ✅ | `JudgeRunner.run` rejects an A/B report with a different model pair or context; the pass-1 reproduction is now a `JudgeValidationError`. Reverting the baseline-model half, the candidate-model half, either context half, or the `ab_trial_id` stamp each fails `test_ev01_f1_f2_judge_runner_and_cli_ab_and_trial_binding`. Reverting the CLI `--trial-id` vs `--ab-report` check, the trial-model check or the trial-context check each fails the same test. Reverting the decision rule's `ab_trial_id` check, or its `n_ab_shared > 0` arm, fails `test_ev01_f1_f2_decision_rule_and_cli_binding`. Design §7.1 and §8.1 updated. |
| `EV-01-F2` | ✅ | An unknown budget is rejected (re-run on the real report with the budget removed: "missing gpu_budget_gib"). Reverts of the unknown-budget guard, the A/B baseline-context check, `eval decide` passing no hash, `eval decide` forcing the tier override, and `eval judge` passing no hash each fail a test. |
| `EV-02-F1` | ✅ | Both reverts fail `'sysfs_vram_plus_gtt' == 'ollama_ps'` in `test_ev02_f1_no_clean_baseline_and_zero_delta_fallback`. |
| `EV-03-F1` | ✅ | In `test_ev03_f1_blind_panel_assignment_and_tier_pick_feedback`: swapping the panels, always showing the baseline first, and always showing the candidate first each fail on the panel text. Swapping `panel_a_tier`, swapping `panel_b_tier`, swapping the tier side for `a` and for `b`, dropping the equal-tier condition for `same`, and moving the thumbs boundary to tier 4 or to tier 2 each fail. |
| `EV-04-F1` | ✅ | Revert fails `'qwen4:35b-a3b' in [...]`; `llm_slot.py:1764-1766` is covered. |
| `EV-05-F1` | ✅ | Reverts fail `6 == 4` and `[4] == [4, 2, 2]`. |
| `EV-18-F1` | ✅ | All four reverts fail `test_ev18_f1_g3_distinguishes_takeaway_metrics_from_overall_and_digest_gists`. |
| `EV-14`, `EV-15` | ⏸ | Owner-accepted residual risks, now recorded in design §11. |

**Decision record**: recomputed from `eval-artifacts/bakeoff_96gib.json` (SHA-256 `4fa8719f…`, unchanged) with the amended rule: `G1` pass, `G2` pass, `G3` fail, `G4` pending, verdict `keep_baseline`. The record is unchanged and still correct.

**Note (Nit, not raised)**: forcing `allow_no_noise_floor=True` in `eval decide` leaves the suite green. The rule-level guard is tested; only the flag's CLI wiring is not.

**Drift checks**: status headers agree (`In Implementation Review` in `AGENTS.md`, `README.md`, `docs/design/README.md` and the design header); one index row for this review; 53 critical modules as in design §10.1; the only untracked file is `.env.1a-1c`.

**Next step**: the milestone is ready for the project owner's approval decision.

**Owner decision (2026-12-07)**: the project owner approved the `1l` implementation. Status locations updated in the same commit.
