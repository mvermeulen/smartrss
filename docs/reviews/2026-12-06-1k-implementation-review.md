# Code Review — Milestone `1k` Implementation

- **Date**: 2026-12-06
- **Scope**: Branch `milestone/1k` at `7e7c649` (implementation commit) against base `main` at `8290e6c`: 72 files, +14,849 / −326. Covers `backend/` (catalog, fit engine, config service, `/api/v1/llm/*` routes, adapter, worker slot and stages, migration `0011`, CLI), `scripts/` (`_render_env.py`, `setup-server.sh`, `sync_model_catalog.py`), `frontend/` (Model card, Health card) and the docs. Checked against the approved design [`1k-model-catalog-and-settings.md`](../design/1k-model-catalog-and-settings.md), `requirements.md` §4.10, ADRs `0001`–`0006`, and [`review-checklist.md`](../review-checklist.md).
- **Reviewer**: Claude Code (Opus 5.5)
- **Status**: Verified (2026-12-06, pass 3)
- **Owner decision:** The project owner approved the `1k` implementation on 2026-12-06 (**Implementation Approved**). No residual risks needed acceptance.

## Review outcome

The implementation follows the approved design closely. `make check` is green (§5).

What is solid:

- **Write path.** `apply_llm_config_change` and `revert_llm_config_change` close the read transaction before the runtime probe, re-lock `app_settings`, and fence on the Phase-1 snapshot (`MC-01`). Disabling the fence makes `1k-T05` fail.
- **Fit policy.** Only an env budget hard-blocks `does_not_fit`; a detected budget asks for confirmation; `tight` and `unknown` ask for confirmation (`1k-Q2`, `1k-Q4`). Sysfs detection takes the largest single card.
- **Hot switch.** Jobs snapshot `(model, num_ctx, thinking_mode)` at start, the slot unloads the previous model before the next claim, and the breaker backoff resets on a config change. Disabling either the unload or the reset makes `1k-T07` fail.
- **Security surface.** No `/api/pull`, `/api/delete`, `/api/create` or `/api/copy` calls, no `yaml.load(`, and no remaining `resolve_effective_model` callers in `backend/src`. `PUT /api/v1/prompts/{name}` rejects a non-null `model_override`.
- **Budgets.** `compute_context_scaled_budgets` matches the design table at every row I computed (2K–131K), and 8,192 is unchanged.
- **Live check.** `1k-T18` passes against the local Ollama (61.9 s).

The main risks are two places where the new settings do not reach a consumer, or reach it inconsistently:

1. `smartrss eval run` still uses the env context length and the default thinking mode, so evaluation no longer measures what production runs (`MI-01`).
2. On llama.cpp, the write path's "is this model installed?" check disagrees with the health probe, so a context-only change and "Revert to previous" both fail with `422` in the common single-model setup (`MI-02`).

| Severity | Findings |
| :--- | :--- |
| Blocker | — |
| Major | `MI-01`, `MI-02` |
| Minor | `MI-03`–`MI-09`, `MI-14` |
| Nit | `MI-10`–`MI-13` |

**Recommendation:** fix `MI-01` and `MI-02` with regression tests before `1k` is `Implementation Approved`. The minors can go in the same pass or be tracked; `MI-04` and `MI-05` are the ones a user would notice first. The owner decisions of 2026-12-06 are recorded in §4; one of them adds `MI-14`.

## 1. Major

### MI-01 — `eval run` ignores the Level-2 context length and thinking mode

- **Location**: `backend/src/smartrss/llm/eval_runner.py:387`, `:590`, `:645`; `backend/src/smartrss/cli.py:2549`.
- **Found by**: code reading.
- **Problem**: the CLI resolves the effective config but passes only `chat_model` to `EvalRunner`. Inside the runner:
  - the enrichment path never passes `effective_num_ctx` to `_call_adapter_with_overflow_recovery`, so it falls back to `llm_adapter.effective_num_ctx`, which is the env `LLM_NUM_CTX`;
  - the digest path builds prompts and batch sizes from `self.llm_adapter.effective_num_ctx`;
  - no call passes `thinking_mode`, so the adapter uses the runtime default instead of the catalog entry's mode.
- **Design**: §7 says `eval_runner.py` uses the same budgets "so evaluation and production stay identical (`Q-G`)".
- **Failure scenario**: the owner sets 32,768 in Settings. Production enriches with a 15,200-token article budget and digest batches of 30. `smartrss eval run` sends `num_ctx=8192` with a 3,800-token budget and batches of 12. On Ollama it also forces a ~22 s reload each way (`X-L1`). With `gpt-oss:20b` (`think_low`), eval sends `think: false` where production sends `think: "low"`. The regression report then describes a configuration nobody runs, and `1l` builds on this runner.
- **Suggested fix**: the invariant is that every eval LLM call uses the `(model, num_ctx, thinking_mode)` and the context-scaled budgets that a worker job claimed at the same moment would use, unless a flag overrides them explicitly. Resolve `EffectiveLLMConfig` once in the CLI and pass all three into `EvalRunner.run`.
- **Test**: with `app_settings.llm_num_ctx = 32768` and a catalog model with `think_low`, run the eval runner against a mock transport and assert `options.num_ctx == 32768`, `think == "low"`, and a digest batch larger than 12.

### MI-02 — llama.cpp: the write path rejects models the health probe accepts

- **Location**: `backend/src/smartrss/llm/config_service.py:248-286` (`_match_runtime_model_for_write`), compared with the `H-01-F2` policy in `backend/src/smartrss/llm/adapter.py:1364-1373`.
- **Found by**: reproduction. `_match_runtime_model_for_write("qwen3.5:35b-a3b-q8_0-ctx256k", [<the id in tests/fixtures/llm/llamacpp_models.json>], runtime="llamacpp")` returns `None`. The same call with an unvetted GGUF path and any other name also returns `None`.
- **Problem**: a single-model `llama-server` ignores the request's model name. The health probe therefore reports `ok` with a warning when the name does not match. The write path instead requires an exact, alias or same-catalog-entry match. The recorded real server reports an Ollama blob path as its id, which matches nothing.
- **Failure scenario** (llama.cpp, default `LLM_CHAT_MODEL`, health `ok`):
  1. `smartrss llm config set --num-ctx 4096` returns `422 Model '…' is not installed`, because the effective model is the env name.
  2. The user selects the listed row (the blob-path id) with a new context. That works, since the id matches itself.
  3. "Revert to previous" targets `(NULL, NULL)`, which resolves to the env name again, and fails with `422`. The one-click rollback required by `FR-MOD-03` cannot succeed.
- **Suggested fix**: the invariant is that, for the same runtime and model name, "installed" on the write path agrees with "served" on the health probe. On a single-model `llama-server`, treat any effective name as served by the sole model (and use that model for the fit and ceiling checks). Keep the strict match for multi-model servers and for Ollama.
- **Test**: with the recorded `llamacpp_models.json` and `llamacpp_props.json`, assert that a context-only `PATCH` succeeds under the default `LLM_CHAT_MODEL`, and that select-then-revert returns `200`. Add the multi-model case that still returns `422`.

## 2. Minor

### MI-03 — The previous model can stay loaded for the first job on the new model

- **Location**: `backend/src/smartrss/worker/llm_slot.py:1373-1396` (detection), `:1495-1499` (unload), and each stage's own config read (for example `enrich_item.py:1009`).
- **Found by**: code reading.
- **Problem**: the loop reads the config at the top, then runs breaker probes and gate checks, then claims a job. The stage reads the config again. A change that commits between the two reads means the job runs on model B while the slot still believes the model is A. The unload of A happens one iteration later, after B has loaded beside it.
- **Impact**: `MC-05` exists for tight budgets, which is where the overlap hurts. The window is short (probes and gate queries), so this is unlikely, not impossible.
- **Suggested fix**: the invariant is that the config the slot used to decide on the unload is the config the job runs with. Either pass the slot's snapshot into the stage, or re-read after the claim and unload before running if it changed.
- **Test**: a barrier between the slot's read and the claim, a config change behind it, then assert the unload precedes the first chat call on the new model.

### MI-04 — Re-enrich banner counts all eligible items but queues at most 200, once

- **Location**: `frontend/src/components/settings/ModelSettingsPanel.tsx:203-207`, `:361-371`, `:912-913`.
- **Found by**: code reading.
- **Problem**: the banner shows `eligible_count` next to `estimated_seconds`, but the estimate is for `capped_count` (limit 200). The button also sends `limit: 200`, and the banner closes after one click.
- **Failure scenario**: 1,500 unread items are stale. The banner says "1500 unread items (~40 min)", where 40 minutes is the time for 200. One click queues 200, the banner disappears, and the Model card offers no way to queue the other 1,300.
- **Suggested fix**: the invariant is that the count shown, the time shown and the number queued describe the same set. **Owner decision (2026-12-06):** show the capped count against the total ("200 of 1,500") with the estimate for those 200, and keep the banner until nothing is eligible, so each click queues the next batch. Do not queue the whole set in one click.
- **Test**: a Vitest case with `eligible_count > capped_count` that asserts the label, that the banner stays after the first click with a refreshed count, and that it closes once `eligible_count` is 0.

### MI-05 — Context lengths the active prompts cannot run at are accepted

- **Location**: `backend/src/smartrss/llm/config_service.py:718-724`; `frontend/.../ModelSettingsPanel.tsx:797` (numeric input from 2,048).
- **Found by**: reproduction of the prompt builder; the worker consequence is from code reading.
- **Problem**: `build_enrichment_prompt` with the default templates at `num_ctx=2048` and the default 1,024 output tokens raises `PromptConfigOverflowError` ("Fixed prompt sections (1051 est. tokens) exceed available context budget (368 tokens)"). 3,072 and 4,096 work. The write path accepts 2,048 and reports `fits`.
- **Impact**: every `enrich_item` job then raises `LLMConfigOverflowError` (`enrich_item.py:1231`), so enrichment stops until the value is raised. The env floor allowed this before `1k`, but it now takes one field in Settings and no restart.
- **Suggested fix**: the invariant is that an accepted `num_ctx` can assemble the active enrichment prompt with an empty article. Check that at write time and return `422` (or require confirmation) naming the smallest workable value.
- **Test**: `PATCH num_ctx=2048` with default prompts is rejected; 4,096 is accepted.

### MI-06 — Staleness check ignores the llama.cpp server clamp

- **Location**: `backend/src/smartrss/llm/config_service.py:1176`.
- **Found by**: code reading.
- **Problem**: the worker records the clamped `num_ctx` (it resolves with `server_n_ctx`). The re-enrich estimator resolves without `server_n_ctx`. If `llama-server` restarts with a smaller `-c` than the stored value, every completed row has the clamped value and never equals the unclamped current value.
- **Impact**: all unread items stay "stale" however often they are re-enriched.
- **Suggested fix**: compare against the same effective `num_ctx` the worker would record; pass the adapter's `server_n_ctx` into the resolver here.
- **Test**: stored 32,768, `server_n_ctx` 8,192, a completed row at 8,192, expect zero eligible.

### MI-07 — Three separate fit computations disagree for the active model

- **Location**: `backend/src/smartrss/api/routes/system.py:218-234`, `backend/src/smartrss/cli.py` (`llm health`), `config_service.py:648-658` (`get_llm_config_state`), versus `discover_models`.
- **Found by**: code reading.
- **Problem**: Health, `llm health` and `GET /llm/config` compute fit from the catalog entry only. `GET /llm/models` also uses the installed size from `/api/tags` and the installed embedder size.
- **Failure scenario**: an unvetted Ollama model is active. The Model card row shows `fits`, while System Health and the summary show `unknown`.
- **Suggested fix**: one function computes the fit of the active config, and every surface calls it.
- **Test**: parity assertion between `/system/health`, `/llm/config` and the active row of `/llm/models` for an unvetted active model.

### MI-08 — Fresh setup writes the preset model without saying it must be pulled

- **Location**: `scripts/setup-server.sh` (preset block that sets `PRESET_MODEL`).
- **Found by**: code reading.
- **Problem**: on a fresh install the script writes `LLM_CHAT_MODEL=<preset>` and prints nothing about installing it. `smartrss llm models --suggest` prints the `ollama pull` hint; setup does not.
- **Impact**: a new 16 GiB host gets `qwen3.5:9b` in `.env`; if it is not pulled, the worker starts in a `model_missing` outage.
- **Suggested fix**: print `ollama pull <model>` after applying a preset (setup stays read-only towards the runtime).
- **Test**: extend `1k-T13` to assert the hint in the output.

### MI-09 — The revert fencing path has no test

- **Location**: `backend/src/smartrss/llm/config_service.py:1062`, `:1074-1081` (coverage `Missing`: `1062, 1078-1079`).
- **Found by**: coverage report.
- **Problem**: `revert_llm_config_change` has its own fence (latest audit id and snapshot). No test drives `before_phase2_hook` on revert, so removing the check leaves the suite green. `MC-01` applies to both write paths.
- **Suggested fix**: a barrier test as in `1k-T05`: a revert and a set overlap, exactly one succeeds, and the other gets `409 config_changed`.

### MI-14 — Setup turns a detected GPU budget into a hard limit (owner decision)

- **Location**: `scripts/setup-server.sh:359-407` (`PRESET_GPU_BUDGET="$detected_gib"` is set before, and independently of, the preset prompt); design §9.4 and the §1 scope bullet that says setup "write[s] `LLM_GPU_BUDGET_GIB` on fresh `.env` creation".
- **Found by**: code reading. The implementation matches the approved design; the owner changed the rule on 2026-12-06 (§4).
- **Problem**: on a fresh install setup writes the detected GPU memory into `LLM_GPU_BUDGET_GIB`, also under `--non-interactive` and also when the operator answers "no" to the preset prompt (that prompt asks about the model only). The source then becomes `env`, so `does_not_fit` is a hard `422`. `1k-Q4` decided that a detected budget only asks for confirmation, because detection can be wrong on hybrid and small-carve-out hosts.
- **Failure scenario**: a hybrid host with an AMD iGPU and no `nvidia-smi` on the path is installed with `--non-interactive`. Setup writes the iGPU carve-out as the budget. Every model larger than the carve-out is then rejected with `422`, and the Settings page offers no confirmation.
- **Required fix**: the invariant is that `LLM_GPU_BUDGET_GIB` reaches `.env` only through an explicit operator act. Setup writes it when it was passed as `--gpu-budget-gib`, or when the operator confirmed the detected value at an interactive prompt that names the value and its source. In every other case (non-interactive, prompt declined, no TTY) it stays blank, so the container detects the budget and `1k-Q4` applies. The detected value may still be used to choose the tier preset. Update design §9.4 and the §1 scope bullet in the same commit.
- **Test**: extend `1k-T13`: a fresh `--non-interactive` run with a mocked detected GPU leaves `LLM_GPU_BUDGET_GIB` blank and still applies the preset; `--gpu-budget-gib` writes it; an interactive "yes" writes it and a "no" does not.

## 3. Nit

- **`MI-10`** — `config_service.py:914-950`: a no-op `PATCH` on a `tight` or `unknown` config returns `409 confirmation_required` before the no-op check runs.
- **`MI-11`** — `test_1k_model_settings.py:444-494`: the `1k-T05` concurrency block asserts only the two outcomes. The design row also asks for "a validated stored pair and `prev_*` matching the locked row".
- **`MI-12`** — `llm_catalog.py:262-270`: on llama.cpp the KV cache is fixed at `server_n_ctx`, but `max_fitting_num_ctx` is still computed by inverting the KV term, so the UI can suggest a lower context that changes nothing. Design §9.3 also says `--suggest` probes `nvidia-smi`/`amd-smi`/`rocm-smi`; the CLI uses env then sysfs only (it runs in the container). Write that back into the design.
- **`MI-13`** — `config_service.py:1181-1213`: the estimate loads every unread row into Python on each request. A SQL count for the common case would bound the work (`L3`).

## 4. Owner decisions (2026-12-06)

The review raised two questions and left one fix open. The project owner decided all three on 2026-12-06.

| Topic | Decision | Effect |
| :--- | :--- | :--- |
| Setup and the GPU budget | Setup writes `LLM_GPU_BUDGET_GIB` only when it was passed explicitly or confirmed at an interactive prompt. Otherwise it stays blank and the container detects it, so `1k-Q4` holds. | New finding `MI-14`; design §9.4 changes with the fix. |
| `MI-02` scope | Fix it in `1k`. It is not accepted as a residual risk. | `MI-02` stays a Major to resolve before approval. |
| `MI-04` behaviour | Show "200 of N" and keep the banner until nothing is eligible. No single-click queueing of the whole set. | Recorded in the `MI-04` fix. |

## 5. Verification performed

**`make check`** at `7e7c649`: exit 0.

| Gate | Result |
| :--- | :--- |
| Backend tests | 520 passed, 10 deselected |
| Backend coverage | 89.79% (gate 80%) |
| Scripts tests | 32 passed, 94.87% (gate 90%) |
| Frontend unit tests | 110 passed in 14 files |
| Frontend coverage gates | all passed |

Critical-module gate (`>= 90%`), `1k` modules and the existing modules it changed:

| Module | Coverage |
| :--- | :--- |
| `domain/llm_catalog.py` | 99.80% |
| `domain/llm_config.py` | 90.85% |
| `llm/config_service.py` | 96.62% |
| `llm/adapter.py` | 92.04% |
| `llm/prompts.py` | 92.69% |
| `worker/llm_slot.py` | 90.31% |
| `worker/stages/enrich_item.py` | 91.83% |
| `worker/stages/enrich_digest_entry.py` | 91.52% |
| `llm/eval_runner.py` | 95.30% |

**Mutation checks** (one edit at a time, file restored and `git status` clean afterwards):

| Disabled code | Test | Result |
| :--- | :--- | :--- |
| Snapshot fence in `apply_llm_config_change` | `1k-T05` | fails |
| `unload_models` before claim in the daemon loop | `1k-T07` | fails |
| `chat_breaker.reset_for_config_change()` | `1k-T07` | fails |

**Reproductions:**

- `MI-02`: direct calls to `_match_runtime_model_for_write` with the recorded llama.cpp id and with an unvetted GGUF path (both `None`).
- `MI-05`: `build_enrichment_prompt` with default templates at 2,048 / 3,072 / 4,096.
- Budget table: `compute_context_scaled_budgets` at 2,048 through 131,072.
- Host detection: `python3 scripts/_render_env.py detect-gpu` reports 160.0 GiB via `amd-smi`, tier 96, on this machine.
- Live: `pytest -m live_llm tests/live/test_1k_live_llm.py` — 1 passed in 61.9 s.

**Not run:** the Playwright E2E `1k-T16` (not part of `make check`), and anything on a discrete GPU or a live `llama-server`.

**Test matrix:** `1k-T01`–`T15`, `T17` and `T18` map to tests in `tests/unit/test_1k_catalog_and_fit.py`, `tests/integration/test_1k_model_settings.py`, `frontend/src/test/unit/model_settings_1k.test.tsx` and `tests/live/test_1k_live_llm.py`. I read `1k-T05` and `1k-T07` in full and the others by name only. Gaps are `MI-09` and `MI-11`.

---

## Resolutions (2026-12-06)

All 14 findings (`MI-01`–`MI-14`, including both Majors and all owner decisions of 2026-12-06) are resolved on branch `milestone/1k`, with 16 independent revert-proven regression paths, synced docs (`docs/design/1k-model-catalog-and-settings.md`, `docs/README.md`), and green `make check` + `make test-e2e`.

- **MI-01** — Fixed. Added `EvalRunner._resolve_eval_llm_params()` and `effective_num_ctx` / `thinking_mode` parameters to `_call_adapter_with_overflow_recovery()`, `EvalRunner.run()`, and `EvalRunner.run_digest_eval()` (`backend/src/smartrss/llm/eval_runner.py`), wiring context-scaled prompt & digest batch budgets and catalog `thinking_mode` through both enrichment and digest eval calls; updated `smartrss eval run` and `smartrss eval digest-run` (`backend/src/smartrss/cli.py`) to load `EffectiveLLMConfig` from `app_settings` and pass `(chat_model, num_ctx, thinking_mode)` into `EvalRunner`.
  Test: `test_mi01_eval_runner_and_cli_use_level2_num_ctx_and_thinking_mode` (`backend/tests/integration/test_1k_review_regressions.py`). Evidence: independently reverted 4 paths — (1) enrichment runner `effective_num_ctx`/`thinking_mode` → failed (`assert 8192 == 32768`), (2) digest runner `num_ctx`/`thinking_mode` → failed (`assert 8192 == 32768`), (3) CLI `eval run` forwarding → failed (`assert 8192 == 32768`), (4) CLI `eval digest-run` forwarding → failed (`assert 8192 == 32768`); restored all 4, passed. Fixed lines covered (`eval_runner.py` 95.49%).
- **MI-02** — Fixed. Updated `_match_runtime_model_for_write()` (`backend/src/smartrss/llm/config_service.py`) to match the `H-01-F2` health-probe invariant on single-model `llama-server` (`runtime == "llamacpp" and len(chat_models) == 1` returns `chat_models[0]`, falling back to catalog lookup on `eff_model` when the served ID is a blob path), while preserving strict matching for multi-model `llama-server` and Ollama and rejecting installed embedding models (`422`).
  Test: `test_mi02_llamacpp_single_model_write_and_revert_parity` (`backend/tests/integration/test_1k_review_regressions.py`, using recorded verbatim `llamacpp_models.json` + `llamacpp_props.json`). Evidence: reverted single-model fallback → failed (`422 validation_error: Model 'qwen3.5:35b-a3b-q8_0-ctx256k' is not installed`); restored, passed (context-only PATCH `200`, blob-id select `200`, revert `200`, multi-model unknown `422`). Fixed lines covered (`config_service.py` 94.25%).
- **MI-03** — Fixed. Added `_sync_slot_llm_config_for_dispatch()` in `backend/src/smartrss/worker/llm_slot.py` called inside `LOCK_LLM_SLOT` after `claim_next_job` and before stage dispatch in both `run_llm_daemon_loop` and `run_llm_slot_once`, unloading any previous model before passing that exact `EffectiveLLMConfig` snapshot into `run_enrich_item`, `run_cluster_item`, `run_enrich_digest_entry`, and `run_ground_digest_transcript` (`enrich_item.py`, `cluster_item.py`, `enrich_digest_entry.py`) so the unload check and stage execution share one snapshot with zero gap.
  Test: `test_mi03_slot_unloads_previous_model_when_config_changes_before_claim` (`backend/tests/integration/test_1k_review_regressions.py`, barrier via `before_claim_hook`). Evidence: bypassed post-claim `_sync_slot_llm_config_for_dispatch` → failed (missing `('unload', 'mistral-small:24b', 0)` before `('chat', 'gemma4:26b', 32768)`); restored, passed. Fixed lines covered (`llm_slot.py` 90.32%).
- **MI-04** — Fixed (per 2026-12-06 owner decision). Updated `ModelSettingsPanel.tsx` to display `"{capped_count} of {eligible_count} unread items ({duration})"` when `eligible_count > capped_count`, refresh the remaining estimate after each click, and keep the banner open until `eligible_count === 0` (or dismissed). Updated `_count_eligible_unread_items_sql()` and `enqueue_unread_re_enrich()` (`backend/src/smartrss/llm/config_service.py`) to exclude items already holding an active (`queued`/`running`) `enrich_item` job from the next 200-item batch and remaining `eligible_count`, while preserving `already_active_count` reporting so repeated clicks advance through the full backlog and converge to `0`. Synced `docs/design/1k-model-catalog-and-settings.md` §10 & §12 (`1k-Q6`).
  Tests: `MI-04: re-enrich banner displays capped of total, stays open on batch click, and closes when 0 remain` (`frontend/src/test/unit/model_settings_1k.test.tsx`) and `test_mi06_and_mi13_staleness_respects_llamacpp_server_clamp_and_batched_queue` (`backend/tests/integration/test_1k_review_regressions.py`). Evidence: (1) reverted frontend unconditional `setShowReEnrichBanner(false)` → Vitest `MI-04` test failed; (2) removed backend `sa.not_(has_active_job_expr)` → failed (`assert 0 == 2` on second batch click); restored both, passed. Fixed lines covered.
- **MI-05** — Fixed. Added `_snapshot_active_prompt_inputs()` and `_validate_prompt_floor_for_num_ctx()` in `backend/src/smartrss/llm/config_service.py` (invoked on both `apply_llm_config_change` and `revert_llm_config_change`), testing `build_enrichment_prompt()` with the active `enrichment_system`/`enrichment_user` templates and active `interest_profile` against an empty article and rejecting unworkable `num_ctx` values with `422` naming the exact binary-searched `minimum workable num_ctx`. Synced `docs/design/1k-model-catalog-and-settings.md` §6.4.
  Test: `test_mi05_rejects_num_ctx_below_active_prompt_floor` (`backend/tests/integration/test_1k_review_regressions.py`). Evidence: disabled `_validate_prompt_floor_for_num_ctx` → failed (`assert 200 == 422`); restored, passed (rejects `2048` on default prompts, accepts `4096`, rejects `3072` with large active `InterestProfile`). Fixed lines covered.
- **MI-06** — Fixed. Added `_resolve_re_enrich_effective_config()` in `backend/src/smartrss/llm/config_service.py` passing `llm_adapter` (from `backend/src/smartrss/api/routes/llm.py`) and its `server_n_ctx` (probing cached `list_installed_models(force=False)` on llama.cpp when not yet populated) into `resolve_effective_llm_config()` for both `estimate_unread_re_enrich` and `enqueue_unread_re_enrich`.
  Test: `test_mi06_and_mi13_staleness_respects_llamacpp_server_clamp_and_batched_queue` (`backend/tests/integration/test_1k_review_regressions.py`). Evidence: omitted `server_n_ctx=eff_server_n_ctx` → failed (`assert 32768 == 8192`); restored, passed (`eligible_count == 0` for completed `8192` row under stored `32768` clamped to `server_n_ctx=8192`). Fixed lines covered.
- **MI-07** — Fixed. Extracted one shared `compute_active_llm_fit()` in `backend/src/smartrss/llm/config_service.py` (using cached runtime model size, `/api/show` KV metadata, `server_n_ctx`, and installed embedder size via `_compute_model_fit_for_env()`, matching `discover_models`) and wired `get_llm_config_state()`, `GET /api/v1/system/health` (`backend/src/smartrss/api/routes/system.py`), and `smartrss llm health` (`backend/src/smartrss/cli.py`) to call it. Also overrode `FakeLLMAdapter.list_installed_models()` in `backend/tests/integration/test_1d_enrichment_pipeline.py` so legacy integration test doubles stay strictly in-memory.
  Test: `test_mi07_active_fit_parity_across_health_config_models_and_cli` (`backend/tests/integration/test_1k_review_regressions.py`). Evidence: disabled runtime snapshot lookup in `compute_active_llm_fit()` → failed (`assert 'unknown' == 'fits'`); restored, passed with identical `fit_status` and `estimated_memory_gib` across `/api/v1/system/health`, `/api/v1/llm/config`, `/api/v1/llm/models`, and `smartrss llm health --json` for an active unvetted model. Fixed lines covered.
- **MI-08** — Fixed. Added an explicit `ollama pull <PRESET_MODEL>` hint after `.env` creation in `scripts/setup-server.sh` whenever a tier preset model is written, keeping setup strictly read-only toward the runtime. Synced `docs/design/1k-model-catalog-and-settings.md` §1.1 & §9.4.
  Test: `test_mi08_mi14_setup_server_gpu_budget_and_pull_hint` (`backend/tests/unit/test_1k_catalog_and_fit.py`). Evidence: removed pull hint echo → failed (`AssertionError: assert 'ollama pull qwen3.6:35b' in ...`); restored, passed.
- **MI-09** — Fixed. Added barrier-forced concurrency test overlapping `apply_llm_config_change` and `revert_llm_config_change` via `before_phase2_hook`, proving `revert_llm_config_change`'s audit-ID + snapshot fence rejects the stale revert with `LLMConfigConcurrentChangeError` (`409 config_changed`).
  Test: `test_mi09_revert_concurrent_with_set_fencing` (`backend/tests/integration/test_1k_review_regressions.py`). Evidence: disabled `if current_latest_id != latest_id or ...` fence in `revert_llm_config_change()` → failed (`assert 'ok' == 'conflict'`); restored, passed. Fixed lines covered (`config_service.py` revert fence lines no longer in `Missing`).
- **MI-10** — Fixed. In `apply_llm_config_change()` (`backend/src/smartrss/llm/config_service.py`), computed `is_noop = (target_chat_model, target_num_ctx) == (snap_chat_model, snap_num_ctx)` and passed `confirm_fit=(confirm_fit or is_noop)` into Phase-1 validation while keeping Phase-2 `FOR UPDATE` snapshot fencing so concurrent changes still return `409 config_changed` rather than writing unconfirmed. Synced `docs/design/1k-model-catalog-and-settings.md` §6.4.
  Test: `test_mi10_noop_patch_on_tight_or_unknown_does_not_require_confirm` (`backend/tests/integration/test_1k_review_regressions.py`). Evidence: reverted `confirm_fit=(confirm_fit or is_noop)` to `confirm_fit=confirm_fit` → failed (`409 confirmation_required`); restored, passed (`200 changed=False`). Fixed lines covered.
- **MI-11** — Fixed. Extended the `1k-T05` barrier-forced concurrency block (`backend/tests/integration/test_1k_model_settings.py`) to assert that the stored `(app_settings.llm_chat_model, app_settings.llm_num_ctx)` equals the exact validated winning pair, exactly 1 audit row was inserted, and `prev_chat_model`/`prev_num_ctx` match the locked pre-race row.
  Test: `test_1k_t05_patch_llm_config_validation_fit_audit_sync_and_concurrency`.
- **MI-12** — Fixed. Updated `estimate_model_fit()` (`backend/src/smartrss/domain/llm_catalog.py`) so on `runtime == "llamacpp"` with `server_n_ctx` set, `max_fitting_num_ctx` is `min(trained_ctx, server_n_ctx, max_num_ctx_ceiling)` when fitting or `None` (`effective_max_num_ctx = 0`, `limiting_factor = "gpu_fit"`) when `does_not_fit`, instead of inverting the KV formula. Updated `docs/design/1k-model-catalog-and-settings.md` §1.1, §6.4 & §9.3 to document container-only sysfs detection in `smartrss llm models --suggest` vs host tool probing in `make setup`.
  Test: `test_mi12_llamacpp_max_fitting_num_ctx_respects_fixed_server_kv` (`backend/tests/unit/test_1k_catalog_and_fit.py`). Evidence: disabled `if runtime == "llamacpp" and server_n_ctx is not None:` branch → failed (`assert 262144 == 16384`); restored, passed. Fixed lines covered (`llm_catalog.py` 99.81%, 0 missed statements).
- **MI-13** — Fixed. Replaced the full unread-row scan in `estimate_unread_re_enrich()` and `enqueue_unread_re_enrich()` (`backend/src/smartrss/llm/config_service.py`) with a SQL `GROUP BY (status, model_name, num_ctx, has_active_job)` aggregate query (`_count_eligible_unread_items_sql`) and a SQL `LIMIT bounded_limit` filtered query for enqueueing, bounding Python memory to `O(distinct model/ctx groups)` on estimate and `<= 500` rows on enqueue (`L3`).
  Test: `test_mi06_and_mi13_staleness_respects_llamacpp_server_clamp_and_batched_queue` (`backend/tests/integration/test_1k_review_regressions.py`). Fixed lines covered.
- **MI-14** — Fixed (per 2026-12-06 owner decision). Updated `scripts/setup-server.sh` so `LLM_GPU_BUDGET_GIB` is written to fresh `.env` **only** when passed via `--gpu-budget-gib` or explicitly confirmed (`[y/N]`, default No) at an interactive prompt naming the detected value and source; in `--non-interactive`, declined, or non-TTY runs it stays blank so container sysfs detection (`1k-Q4`) applies while the detected value still selects the tier preset. Updated `docs/design/1k-model-catalog-and-settings.md` §1.1, §9.4 & §12 (`1k-Q5`).
  Test: `test_mi08_mi14_setup_server_gpu_budget_and_pull_hint` (`backend/tests/unit/test_1k_catalog_and_fit.py`, testing `--non-interactive`, `--gpu-budget-gib 32`, and real PTY interactive `"y"` and `"n"` flows). Evidence: restored unconditional `PRESET_GPU_BUDGET="$detected_gib"` → failed (`assert '32' == ''`); restored fix, passed.

### Verification summary (`make check` & `make test-e2e`)
- **`make check`**: exit `0`
  - Backend: **530 passed**, 10 `live_llm` deselected; total coverage **89.96%** (gate 80%); **47/47** critical modules `>= 90%` (`llm_catalog.py` **99.81%**, `eval_runner.py` **95.49%**, `config_service.py` **94.25%**, `adapter.py` **92.11%**, `llm_config.py` **90.85%**, `llm_slot.py` **90.32%**; lowest overall: `extract_content.py` **90.14%**).
  - Client runner: **32 passed**, **94.87%** (gate 90%).
  - Frontend: **111 passed** across 14 files; all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed; `eslint`, `prettier`, and `tsc --noEmit` clean.
- **`make test-e2e`**: **15/15** Playwright E2E specs passed in 57.5 s (including `1k-T16`).

## Verification pass (2026-12-06)

Verifier: Claude Code (Opus 5.5), on `milestone/1k` at `83faeac`. Every finding has a resolution entry.

**`make check`**: exit 0. Backend 530 passed, 10 deselected, 89.95% (the resolution records 89.96%). Scripts 32 passed, 94.87%. Frontend 111 passed in 14 files, all coverage gates passed. Critical modules: `llm_catalog` 99.81%, `llm_config` 90.85%, `config_service` 94.25%, `adapter` 92.11%, `prompts` 92.69%, `llm_slot` 90.32%, `enrich_item` 91.83%, `enrich_digest_entry` 91.52%, `eval_runner` 95.49%. These match the resolution's numbers.

**`make test-e2e`**: exit 0, 15 passed in 56.9 s, including `1k-T16`.

Revert checks were done one edit at a time; each file was restored from a copy and `git status` was clean afterwards.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `MI-01` | ✅ resolved | Four separate reverts (runner enrichment call, runner digest path, CLI `eval run` forwarding, CLI `eval digest-run` forwarding) each fail `test_mi01_…` with `assert 8192 == 32768`. |
| `MI-02` | ✅ resolved | Disabling the single-model branch fails `test_mi02_…` with the original `422 … is not installed`. The original direct reproduction now returns the sole model; multi-model llama.cpp and Ollama still return `None`. |
| `MI-03` | ⚠️ partially resolved | Bypassing the post-claim sync in the daemon loop fails `test_mi03_…` (the unload is missing before the first chat on the new model). The same bypass in `run_llm_once_slot` leaves 191 selected slot and `1k` tests green (`MI-03-F2`). The new step also opens a window in which a claimed job is not released (`MI-03-F1`). |
| `MI-04` | ✅ resolved | Frontend: forcing the banner closed, and forcing the old label, each fail the Vitest `MI-04` case. Backend: removing the active-job exclusion fails `test_mi06_and_mi13_…`. One edge noted as `MI-04-F1` (Nit). |
| `MI-05` | ⚠️ partially resolved | Disabling the floor on the apply path fails `test_mi05_…`. Disabling it on the revert path leaves the full suite green, 530 passed (`MI-05-F1`). The original reproduction now returns `422 … minimum workable num_ctx is 2589`; 3,072 and 4,096 pass. |
| `MI-06` | ✅ resolved | Removing `llm_adapter` from the estimate route, and separately from the enqueue route, each fail `test_mi06_and_mi13_…`. |
| `MI-07` | ✅ resolved | Disabling the runtime-model lookup in `compute_active_llm_fit` fails `test_mi07_…`. Health, config state and the CLI all call the one function. |
| `MI-08` | ✅ resolved | Disabling the hint fails `test_mi08_mi14_…` (`'ollama pull qwen3.6:35b'` missing). |
| `MI-09` | ✅ resolved | Disabling the revert fence fails `test_mi09_…` (`'ok' == 'conflict'`). |
| `MI-10` | ✅ resolved | Reverting to `confirm_fit=confirm_fit` fails `test_mi10_…`. |
| `MI-11` | ✅ resolved | Read: `1k-T05` now asserts the stored pair, one new audit row and its `prev_*` values. No revert check (test-only change). |
| `MI-12` | ✅ resolved | Disabling the llama.cpp branch fails `test_mi12_…` (`262144 == 16384`). Design §9.3 now describes the container-only probe. |
| `MI-13` | ✅ resolved | Read: the estimate uses a grouped count and the enqueue a `LIMIT` query. No revert check (performance change; behaviour covered by `test_mi06_and_mi13_…`). |
| `MI-14` | ✅ resolved | Writing the detected value in the non-interactive branch, and separately accepting any prompt answer, each fail `test_mi08_mi14_…` (`'32' == ''`). Design §9.4 and `1k-Q5` are updated. |

### Follow-ups

**`MI-03-F1` (Minor) — a claimed job is not released if the worker is cancelled or errors during the new post-claim sync.**

- **Location**: `backend/src/smartrss/worker/llm_slot.py:1583-1597` (daemon loop) and `:2013-2019` (`run_llm_once_slot`). Both calls to `_sync_slot_llm_config_for_dispatch` sit after the claim is committed and before the `try` that releases the job on `CancelledError`.
- **Found by**: reproduction. A temporary test replaced the helper with a slow coroutine, cancelled the task inside it, and read the job. In both modes the job was `('running', attempts=1)`; `H-08` requires `('queued', 0)`. The real helper awaits a DB read and, after a model change, an unload HTTP call, so the window is real; it is longest right after a model switch.
- **Impact**: on shutdown or a transient DB error in that window, the job stays `running` until its lease expires and has used one attempt. Before the fix there was no await between the claim and the `try`.
- **Expected fix**: the invariant is that every await between a committed claim and the end of the job is covered by the same release-on-cancel and error handling as the stage call. Move the sync inside the `try`, or do it before the claim under `LOCK_LLM_SLOT` and pass the snapshot on.
- **Test**: cancel during the post-claim sync in both loops and assert `('queued', 0)`; raise from it in the daemon loop and assert the job is not left `running`.

**`MI-03-F2` (Minor) — the `run_llm_once_slot` half of the fix has no test.** Bypassing the call at `llm_slot.py:2013` leaves the selected suite green. Add the `test_mi03_…` scenario for the once slot (cron mode): a config change between the top-of-loop read and the claim, asserting the unload precedes the first chat on the new model.

**`MI-05-F1` (Minor) — the prompt floor on the revert path has no test.** With `prompt_inputs=None` in `revert_llm_config_change` (`config_service.py:1291`), the full suite stays green. Add a case where the revert target is below the floor (for example: set 4,096, grow the active interest profile, set 8,192, then revert) and assert `422` naming the minimum.

**`MI-04-F1` (Nit) — the count and the enqueue query disagree for a `completed` row with a NULL `model_name`.** The Python count treats it as stale; the SQL filter `NOT (status IN … AND model_name IN … AND ctx = …)` evaluates to NULL and drops it. Reproduced with one such row: estimate 1, enqueued 0, estimate still 1, so the banner would not close. No current writer produces a completed row without a model name, so this needs old or hand-edited data. Fix by making the SQL predicate NULL-safe (`model_name IS NULL OR …`).

### Notes (no action required)

- **`MI-02`**: on a single-model `llama-server` the write path now accepts any non-embedding name, including an explicit new `chat_model`. That is the invariant the finding asked for and matches the health probe, which warns on the mismatch. The name is stored and shown but never used as a path.
- **`MI-01`**: `eval run --no-lock` with `--model` and all three prompt and profile overrides opens no database, so it uses the env context length. Every other combination reads the Settings values.

### Repo-wide checks

- `docs/README.md` has one row for this review; the design, `docs/design/README.md`, root `README.md` and `AGENTS.md` all say `In Implementation Review`.
- Untracked: `.env.1a-1c` only (must stay uncommitted).

### Outcome

11 resolved, 2 partially resolved (`MI-03`, `MI-05`), 1 resolved with an optional nit (`MI-04`). Both Majors are resolved. The review stays at `Addressed — verification found follow-ups` until `MI-03-F1`, `MI-03-F2` and `MI-05-F1` are addressed or accepted by the owner.

## Follow-up resolutions (2026-12-06)

Addressed all 4 pass-1 verification follow-ups (`MI-03-F1`, `MI-03-F2`, `MI-05-F1`, `MI-04-F1`) on branch `milestone/1k`:

- **`MI-03-F1`** — Fixed. Moved `_sync_slot_llm_config_for_dispatch(...)` inside the post-claim `try:` block in both `run_llm_daemon_loop()` (`backend/src/smartrss/worker/llm_slot.py:1584-1601`) and `run_llm_once_slot()` (`backend/src/smartrss/worker/llm_slot.py:2019-2032`), and widened the claim-release handler in both loops from `except asyncio.CancelledError:` to `except BaseException:` (`llm_slot.py:1671-1680` and `:2156-2164`) so any cancellation or unexpected error during post-claim config sync or before stage completion runs fenced `release_job_on_shutdown(...)` (restoring `('queued', attempts - 1)` when `status='running'`).
  Test: `test_mi03_f1_cancel_and_error_during_post_claim_sync_release_job` (`backend/tests/integration/test_1k_review_regressions.py`), exercising all 4 paths (daemon cancel, once-slot cancel, daemon `RuntimeError`, once-slot `RuntimeError`) and asserting `('queued', 0)` on each.
  Evidence (4 independent reverts):
  1. Moved daemon `_sync_slot_llm_config_for_dispatch` back outside `try:` → failed (`('running', 1) == ('queued', 0)`); restored, passed.
  2. Reverted daemon `except BaseException:` to `except asyncio.CancelledError:` → failed (`('running', 1) == ('queued', 0)`); restored, passed.
  3. Moved once-slot `_sync_slot_llm_config_for_dispatch` back outside `try:` → failed (`('running', 1) == ('queued', 0)`); restored, passed.
  4. Reverted once-slot `except BaseException:` to `except asyncio.CancelledError:` → failed (`('running', 1) == ('queued', 0)`); restored, passed.
  Fixed lines covered (`llm_slot.py` **90.19%**, lines `1584-1601`, `1671-1680`, `2019-2032`, `2156-2164` not in `Missing`).
- **`MI-03-F2`** — Fixed. Added optional `before_claim_hook` to `run_llm_once_slot()` (`backend/src/smartrss/worker/llm_slot.py:1738, 1971-1972`) and added `test_mi03_f2_run_llm_once_slot_unloads_previous_model_on_mid_claim_config_change` (`backend/tests/integration/test_1k_review_regressions.py`), changing `app_settings` between the top-of-loop read and `claim_next_job` in cron/run-once mode and asserting `("unload", "mistral-small:24b", 0)` precedes `("chat", "gemma4:26b", 32768)`.
  Evidence: bypassed `_sync_slot_llm_config_for_dispatch` in `run_llm_once_slot` (`dispatch_eff_cfg = None`) → failed (`('chat', 'gemma4:26b', 32768) != ('unload', 'mistral-small:24b', 0)`); restored, passed. Fixed lines covered (`llm_slot.py` `1971-1972`, `2019-2032`).
- **`MI-05-F1`** — Fixed. Added `test_mi05_f1_revert_rejects_target_below_active_prompt_floor` (`backend/tests/integration/test_1k_review_regressions.py`): sets `num_ctx=3072` under an empty profile, grows the active `InterestProfile`, raises `num_ctx` to `4096`, then calls `POST /api/v1/llm/config/revert` and asserts HTTP `422` naming `minimum workable num_ctx`.
  Evidence: passed `prompt_inputs=None` in `revert_llm_config_change()` (`backend/src/smartrss/llm/config_service.py:1291`) → failed (`assert 200 == 422`); restored, passed. Fixed lines covered (`config_service.py` **94.25%**, lines `1276-1292` not in `Missing`).
- **`MI-04-F1`** — Fixed. Made the SQL freshness exclusion in `enqueue_unread_re_enrich()` (`backend/src/smartrss/llm/config_service.py:1634-1643`) NULL-safe by adding `ItemEnrichment.status.is_(None)` and `ItemEnrichment.model_name.is_(None)` to the `sa.or_(...)` predicate so `completed` rows with `model_name IS NULL` match `_count_eligible_unread_items_sql()` instead of being dropped by SQL three-valued `NOT (NULL)`.
  Test: `test_mi04_f1_completed_row_with_null_model_name_is_enqueued` (`backend/tests/integration/test_1k_review_regressions.py`), asserting estimate `1` → enqueue `1` → estimate `0`.
  Evidence: reverted `sa.or_(...)` to `sa.or_(ItemEnrichment.id.is_(None), sa.not_(is_fresh_expr))` → failed (`assert 0 == 1`); restored, passed. Fixed lines covered (`config_service.py` `1634-1643` not in `Missing`).

### Follow-up verification summary (`make check`)
- **`make check`**: exit `0`
  - Backend: **534 passed**, 10 `live_llm` deselected; total coverage **89.95%** (gate 80%); **47/47** critical modules `>= 90%` (`llm_catalog.py` **99.81%**, `eval_runner.py` **95.49%**, `config_service.py` **94.25%**, `adapter.py` **92.11%**, `llm_config.py` **90.85%**, `llm_slot.py` **90.19%**; lowest overall: `extract_content.py` **90.14%**).
  - Client runner: **32 passed**, **94.87%** (gate 90%).
  - Frontend: **111 passed** across 14 files (`89.42%` statements/lines); all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed; `eslint`, `prettier`, and `tsc --noEmit` clean.

## Verification pass 2 (2026-12-06)

Verifier: Claude Code (Opus 5.5), on `milestone/1k` at `7dc99cc`. Scope: the four pass-1 follow-ups.

**`make check`**: exit 0. Backend 534 passed, 10 deselected, 89.95%. Scripts 32 passed, 94.87%. Frontend 111 passed in 14 files, all coverage gates passed. `llm_slot` 90.35%, `config_service` 94.25%; the other critical modules are unchanged from pass 1. The test count matches the follow-up resolution (530 + 4).

Revert checks were done one edit at a time; `git status` was clean afterwards.

| Follow-up | Verdict | Evidence |
| :--- | :--- | :--- |
| `MI-03-F1` | ⚠️ partially resolved | An extra sync call placed outside the `try` fails `test_mi03_f1_…` in the daemon loop and, separately, in the once slot (`'running' != 'queued'`). Narrowing `except BaseException` back to `CancelledError` fails it in each loop. The cancellation leak is closed. The handler is now wider than the follow-up asked for (`MI-03-F3`). |
| `MI-03-F2` | ✅ resolved | Bypassing the sync in `run_llm_once_slot` fails `test_mi03_f2_…` (the unload is missing before the chat on the new model). |
| `MI-05-F1` | ✅ resolved | `prompt_inputs=None` in `revert_llm_config_change` fails `test_mi05_f1_…`. |
| `MI-04-F1` | ✅ resolved | Removing the two `IS NULL` terms fails `test_mi04_f1_…` (`assert 0 == 1`). The pass-1 reproduction now gives estimate 1, enqueued 1, estimate 0. |

### Follow-up

**`MI-03-F3` (Minor) — an error that escapes a stage executor now retries forever without using an attempt.**

- **Location**: `backend/src/smartrss/worker/llm_slot.py:1671-1681` (daemon loop) and `:2156-2165` (`run_llm_once_slot`). The `except BaseException` covers the whole dispatch, not only the post-claim sync, and calls `release_job_on_shutdown`, which requeues with `attempts - 1` and no delay.
- **Found by**: reproduction. A temporary test made `execute_enrich_job_with_breaker` raise `RuntimeError` and ran the daemon loop for 1.5 s with a 0.02 s idle poll. The executor was called 43 times and the job ended `('queued', attempts=0)` of 5. At `83faeac` the same error left the job `running`, so the lease reaper counted the attempt and the job could dead-letter.
- **Reach**: every executor catches `Exception` itself, so this needs an error raised in an executor's own failure handler or before its `try`. I did not find a natural trigger. A transient cause (a database blip while recording a failure) just retries, which is fine. A deterministic one would repeat at each idle poll and never dead-letter; since the same job is claimed again first, I expect it to hold the LLM slot (inferred from the claim order, not reproduced).
- **Expected fix**: the invariant is that a job is released without using an attempt only for cancellation, or for a failure of the config sync step, which is about shared configuration and not about the job. An error raised by the stage dispatch must use an attempt, as it did before. For example: keep `except asyncio.CancelledError` around the dispatch and give the sync call its own release-on-error handling.
- **Test**: an executor that always raises is not dispatched repeatedly with `attempts` staying at 0; the job reaches the state it had before `7dc99cc` (attempt counted). Keep the four `test_mi03_f1_…` cases green.

### Outcome

Three of the four follow-ups are resolved. `MI-03-F1` closed the cancellation leak but its error handling is too broad (`MI-03-F3`, Minor). All 14 original findings are otherwise resolved, including both Majors. The review stays at `Addressed — verification found follow-ups` until `MI-03-F3` is fixed or accepted by the owner as a residual risk.

## Pass-2 follow-up resolution (2026-12-06)

Addressed `MI-03-F3` on branch `milestone/1k`:

- **`MI-03-F3`** — Fixed. Extracted `_release_claimed_job()` (`backend/src/smartrss/worker/llm_slot.py:1370-1386`) and narrowed the post-claim error handling in both `run_llm_daemon_loop()` (`llm_slot.py:1604-1710`) and `run_llm_once_slot()` (`llm_slot.py:2046-2200`):
  - Only `_sync_slot_llm_config_for_dispatch(...)` is wrapped in an inner `try / except Exception:` calling `_release_claimed_job(...)` (shared-config sync error, not a job failure).
  - The outer dispatch `try` catches only `except asyncio.CancelledError:` (`llm_slot.py:1699` and `:2192`), so any unexpected `Exception` escaping a stage executor is **not** released with `attempts - 1` and stays `('running', attempts=1)` for the lease reaper to count the attempt and eventually dead-letter.
  - Tests: added `test_mi03_f3_stage_executor_error_counts_attempt_and_does_not_spin` (`backend/tests/integration/test_1k_review_regressions.py`), exercising both `run_llm_daemon_loop` (multiple idle-poll cycles assert `daemon_calls == 1` and `('running', 1)`) and `run_llm_once_slot` (`('running', 1)`), while keeping all four `test_mi03_f1_cancel_and_error_during_post_claim_sync_release_job` cases green.
  - Evidence (6 independent reverts):
    1. Widened daemon outer `except asyncio.CancelledError:` back to `except BaseException:` → `test_mi03_f3_…` failed (`assert 8 == 1`, hot-spinning); restored, passed.
    2. Widened once-slot outer `except asyncio.CancelledError:` back to `except BaseException:` → `test_mi03_f3_…` failed (`('queued', 0) == ('running', 1)`); restored, passed.
    3. Removed daemon inner `except Exception:` release around `_sync_slot_llm_config_for_dispatch` → `test_mi03_f1_…` failed (`('running', 1) == ('queued', 0)`); restored, passed.
    4. Removed once-slot inner `except Exception:` release around `_sync_slot_llm_config_for_dispatch` → `test_mi03_f1_…` failed (`('running', 1) == ('queued', 0)`); restored, passed.
    5. Moved daemon `_sync_slot_llm_config_for_dispatch` outside outer cancel `try:` → `test_mi03_f1_…` failed (`('running', 1) == ('queued', 0)`); restored, passed.
    6. Moved once-slot `_sync_slot_llm_config_for_dispatch` outside outer cancel `try:` → `test_mi03_f1_…` failed (`('running', 1) == ('queued', 0)`); restored, passed.
  - Fixed lines covered (`llm_slot.py` **90.41%**, none of lines `1370-1386`, `1604-1629`, `1699-1710`, `2046-2069`, `2192-2200` in `Missing`).

### Pass-2 follow-up verification summary (`make check`)
- **`make check`**: exit `0`
  - Backend: **535 passed**, 10 `live_llm` deselected; total coverage **89.96%** (gate 80%); **47/47** critical modules `>= 90%` (`llm_slot.py` **90.41%**, `config_service.py` **94.25%**).
  - Client runner: **32 passed**, **94.87%** (gate 90%).
  - Frontend: **111 passed** across 14 files (`89.42%` statements/lines); all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed; `eslint`, `prettier`, and `tsc --noEmit` clean.

## Verification pass 3 (2026-12-06)

Verifier: Claude Code (Opus 5.5), on `milestone/1k` at `4f94fcb`. Scope: `MI-03-F3`, plus a re-check that the `MI-03-F1` behaviour still holds.

**`make check`**: exit 0. Backend 535 passed, 10 deselected, 89.96%. Scripts 32 passed, 94.87%. Frontend 111 passed in 14 files, all coverage gates passed. `llm_slot` 90.41%, `config_service` 94.25%. These match the resolution's numbers (534 + 1 test). `make test-e2e` was not re-run: nothing in `frontend/` or the API changed since pass 1, where it passed.

Revert checks were done one edit at a time; `git status` was clean afterwards and the four `mi03` tests pass on the restored tree.

| Follow-up | Verdict | Evidence |
| :--- | :--- | :--- |
| `MI-03-F3` | ✅ resolved | The dispatch is again covered by `except asyncio.CancelledError` only; the sync step has its own `except Exception` release. Widening the daemon handler back to `BaseException` fails `test_mi03_f3_…` (`assert 8 == 1`, the hot loop); widening the once-slot handler fails it (`('queued', 0) == ('running', 1)`). |
| `MI-03-F1` (re-check) | ✅ still resolved | Disabling the inner release in the daemon loop, and separately in the once slot, fails `test_mi03_f1_…` (`('running', 1) == ('queued', 0)`). An extra sync call outside the `try` fails it in each loop. |

The pass-2 reproduction (an executor that always raises) now gives one call and `('running', attempts=1)`, the state before `7dc99cc`, so the lease reaper counts the attempt.

### Outcome

All 14 findings (`MI-01`–`MI-14`) and all five follow-ups (`MI-03-F1`, `MI-03-F2`, `MI-03-F3`, `MI-04-F1`, `MI-05-F1`) are resolved. No finding is deferred and no residual risk needs owner acceptance. The two notes from pass 1 (llama.cpp single-model name acceptance; `eval run --no-lock` with every override) describe intended behaviour.

Not verified by this review: behaviour on a discrete GPU and against a live `llama-server` (the 16 and 32 GiB presets stay provisional, as the design says).

The review is `Verified`. The project owner approved the `1k` implementation on 2026-12-06 (**Implementation Approved**).
