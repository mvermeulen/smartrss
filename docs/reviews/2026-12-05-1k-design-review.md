# `1k` Component Design Review: Model Catalog, GPU Fit & Runtime Model Settings

- **Date:** 2026-12-05
- **Scope:** [`docs/design/1k-model-catalog-and-settings.md`](../design/1k-model-catalog-and-settings.md) at commit `d378820` on `milestone/1k` (status `In Design Review`), plus that commit's `docs/architecture.md`, `docs/data-model.md` and index updates.
- **Specs checked:**
  - [`requirements.md`](../requirements.md) §4.10 (`FR-MOD-01`–`06`), §5 (`NFR-SEC-06`) and §6 (`1k` exit criteria);
  - the [model selection investigation](../investigations/2026-12-05-llm-model-selection-and-evaluation.md) (owner decisions R1–R4, Q-A–Q-G);
  - ADR 0001, 0004–0006; the `1d`, `1g`, `1h` and `1i` designs; `development-process.md` §2.4; the review checklist.
- **Code checked against the design's claims:**
  - `llm/adapter.py`, `llm/prompts.py`, `worker/llm_slot.py`;
  - `api/routes/{prompts,settings,system}.py`, `cli.py`, `db/sync_log.py`, `sync/service.py`, `config.py`;
  - every caller of `resolve_effective_model`.
- **Live checks:** the host Ollama `/api/tags` (0.40.21, 82 tags) and sysfs inside the `worker` container.
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** Verified (2026-12-05) — 11 of 11 resolved plus follow-up `MC-03-F1` (2 passes); owner decisions `1k-Q1`–`Q4` recorded; `1k` design **Approved** by project owner 2026-12-05

## Review outcome

### What's solid

- **Every `FR-MOD-*` requirement maps to a section and a test** (`1k-T01`–`T18`). The `1l` boundary is held: no bake-off, HHEM, A/B or judge work leaks in.
- **The fit model is grounded in measurement, not guesses.**
  - X-L3 measured 4 models × 2 contexts against `amd-smi` and found that `/api/ps` under-reports by up to 1.5 GiB. That is a real catch.
  - X-L1 measured a ~22 s reload on every `num_ctx` change, which justifies Q-B (one context value).
- **The `NFR-SEC-06` bypass is found and closed.** Today `prompt_configs.model_override` accepts any string up to 200 characters, with only a non-blocking post-commit warning (`api/routes/prompts.py:177–215`). Folding it into one validated, audited path (`1k-D02`) is the right call.
- **Per-job snapshot and per-model thinking cache (`1k-D07`) fix real latent bugs:**
  - Today `num_ctx` is read from process-wide settings (`adapter.py:352`, `:463`, `:1172`).
  - The thinking fallback is one process-wide boolean (`adapter.py:276`, `:629`). Today a single HTTP 400 from one model would turn off `think:false` for every later model.
- **A dedicated audit table beats overloading `feedback_events`** (`1k-D03`), and it is in the restore drill.
- **Validation follows the established pattern:** reject on write, clamp at runtime with a warning (`1i-D09`). Out-of-transaction probes (C1/C6) are used for the live runtime check.

### Verified claims

| Claim | Result |
| :--- | :--- |
| Ollama `-ctx*k` aliases expose `details.parent_model` = the base tag | ✅ `qwen3.5:35b-a3b-q8_0-ctx256k` → `parent_model: qwen3.5:35b-a3b-q8_0` (live `/api/tags`) |
| Embedding models are filtered by `capabilities` | ✅ `nomic-embed-text` reports `["embedding"]`; `qwen3-embedding:8b-q8_0` reports `["tools","embedding"]` with no `completion`, so the §5.3 rule filters it |
| `size_gib` for `qwen3.5:35b-a3b-q8_0` = 35.21 | ✅ 37,802,423,738 B / 2³⁰ = 35.21 |
| 82 tags on `loveland` | ✅ |
| `model_override` is only writable via `PUT /api/v1/prompts/{name}` | ✅ `prompts.py:177–189`. Other writers are the seed copy at `llm/prompts.py:986` (copies the *active* row's value) and default seeding at `:957` (`None`), so clearing the active rows in `0011` is enough. `reset-default` re-activates only `origin='default'` rows. |
| Adding `llm_chat_model`/`llm_num_ctx` to `APP_SETTINGS_SYNCED_COLUMNS` opens no write path | ✅ `sync/push` has no `app_settings` mutation, and `PATCH /api/v1/settings` iterates the `_PATCHABLE_FIELDS` allow-list (`settings.py:30`, `:108`) |
| Budget scaling table (§7) | ✅ recomputed from the code in §7 at 4K, 8K, 16K, 32K, 64K and 131K; every cell matches |
| The 8,192 floor stays safe, because the prompt builder still fits sections into the remaining context | ✅ `prompts.py:742–812` derives `remaining_content_tokens` from `effective_num_ctx`, so raised caps can't overflow |
| Containers cannot see GPU memory, so the budget must come from `.env` (`1k-D09`) | ❌ `/sys/class/drm/card1/device/mem_info_vram_total` is readable inside the `worker` container (171,798,691,840 B = 160 GiB). See `MC-03`. |
| X-L1 reload cost, X-L3 memory deltas | Not re-measured (inferred from the recorded tables) |

### Main risks

1. **`PATCH /api/v1/llm/config` can write a model and context pair that was never validated** (`MC-01`). It also records a wrong `prev_*` in the audit row.
2. **The GPU-tier picker misses real 16 GB and 32 GB cards** (`MC-02`). Drivers report slightly less than the nominal size, so a strict `<=` against 16 and 32 drops them a tier, or to no preset at all.
3. **Inputs that make a fit verdict unreliable:**
   - The calibration is in-sample on one APU (`MC-04`).
   - The previous model stays resident after a switch (`MC-05`).

### Severity

| Severity | Count | IDs |
| :--- | :---: | :--- |
| Blocker | 0 | — |
| Major | 2 | `MC-01`, `MC-02` |
| Minor | 7 | `MC-03`–`MC-09` |
| Nit | 2 | `MC-10`, `MC-11` |

**Recommendation:** approve after `MC-01` and `MC-02` are fixed and the Minors are addressed or explicitly deferred. The architecture needs no change.

---

## Major

### MC-01 — `apply_llm_config_change` validates one snapshot and writes another

**Location:** §6.4 step 1 (Phase 1 / Phase 2).

**Problem:**

- **Phase 1:**
  - Reads `app_settings` and closes the transaction.
  - Computes the target pair from the request plus the snapshot. A field the request doesn't set keeps its snapshot value.
  - Validates that pair against the live runtime and the fit estimate.
- **Phase 2:**
  - Takes `FOR UPDATE`.
  - Checks only whether the row already equals the target (no-op).
  - Writes the pair computed in Phase 1.
- **Nothing re-checks the row against the Phase 1 snapshot.** Revert has this guard (the latest audit `id`); set does not.

**Failure scenario** (two writers: the Settings card and the CLI, or two browser tabs):

1. On a 32 GiB budget the effective config is `qwen3.6:35b @ 8192`.
2. Request A, `PATCH {num_ctx: 65536}`, reads the snapshot (model = `qwen3.6:35b`, 11 MiB/1K KV) and validates `qwen3.6:35b @ 64K` as *fits*. It then waits on the ~5 s `/api/tags` probe.
3. Request B, `PATCH {chat_model: "mistral-small:24b"}`, validates `mistral-small @ 8192` and commits.
4. Request A's Phase 2 writes `(llm_chat_model = 'qwen3.6:35b', llm_num_ctx = 65536)`. That silently reverts B's model change, and its audit `prev_*` describes a row that no longer existed.
5. A variant of step 4: if Phase 2 writes only the fields that were set, the stored pair becomes `mistral-small @ 64K`. That pair was never validated: it exceeds mistral's `trained_ctx` of 32,768 and needs about 5.3 GiB more KV. It breaks the `NFR-SEC-06` "rejected when they break any level 1 ceiling" rule, and the runtime clamp then hides it.

**Suggested fix:**

- Carry the Phase 1 snapshot of `(llm_chat_model, llm_num_ctx)`, or a row version, into Phase 2. Under `FOR UPDATE`, if the row differs, return `409 config_changed` (the client re-fetches), as revert already does.
- Write `prev_*` from the locked row, not from the snapshot.

**Test:** add to `1k-T05` a barrier test like `1k-T07`. Two concurrent PATCHes, one setting only the model and one setting only `num_ctx`. Expect exactly one `200` and one `409`, a stored pair that went through validation, and an audit `prev_*` equal to the row as it was before.

### MC-02 — Tier selection with a strict `<=` misses real 16 GB and 32 GB GPUs; a budget below 16 is undefined

**Location:** §9.3 item 1 ("selects the highest preset tier `<= budget`"), §9.4, and §4.1 invariant 2.

**Problem:**

- Drivers report total memory a little below the nominal size.
  - Typical `nvidia-smi` totals: 16 GB cards report about 16,376 MiB (15.99 GiB), and 32 GB cards about 32,607 MiB (31.84 GiB).
  - These figures are inferred from common driver output and not measured here.
- If `LLM_GPU_BUDGET_GIB` is written from the detected value, then:
  - a 16 GB card gets **no preset**;
  - a 32 GB card gets the **16 GiB** preset (`qwen3.5:9b`) instead of `qwen3.6:35b`.
- The design does not say what happens when the budget is below 16 GiB (for example, a 12 GB card).
- Invariant 2 checks each preset against a budget of exactly `tier_gib`, but no real card in that tier reports that much.

**Suggested fix:**

- Map the budget to a tier with a tolerance, for example `budget >= 0.95 × tier_gib`. Or define each tier as a range: 16 = [15, 31), 32 = [31, 90), 96 = [90, ∞).
- Validate invariant 2 at the bottom of each range (for example 15.0 / 31.0 / 90.0), not at `tier_gib`.
- Define the below-16 case: print "no preset; showing models that fit", and leave the `.env` model unchanged.

**Test:** add to `1k-T12` and `1k-T13` the budgets 15.99, 31.84, 95.5, 160 and 11.7, and assert the tier chosen for each (16, 32, 96, 96, none).

---

## Minor

### MC-03 — On AMD, the GPU budget can be detected inside the container (`1k-D09` premise)

**Location:** `1k-D09`, `1k-Q2`, §9.1 (`gpu_budget_source: "detected"`).

**Problem:**

- `FR-MOD-02` says the budget is "`LLM_GPU_BUDGET_GIB`, or the detected value".
- The design assumes containers cannot detect it, so an upgraded `loveland` (whose `.env` has no budget) shows every model as `unknown`. Every switch then needs confirmation.
- The health enum `gpu_budget_source: "detected"` is never produced.
- In fact sysfs is readable in the `worker` container today: `mem_info_vram_total` = 160 GiB. This doesn't add GPU passthrough. It is a read-only sysfs file, so ADR 0001 still holds.

**Suggested fix:**

- Use this precedence: `LLM_GPU_BUDGET_GIB`, then container sysfs `mem_info_vram_total` (AMD, `source="detected"`), then `unknown` (for example NVIDIA, where sysfs doesn't expose it).
- Document that on APUs the carve-out (the VRAM total) is the budget, and that the GTT spill is excluded on purpose.
- This mostly answers `1k-Q2`: the `unknown` path is left for NVIDIA hosts only.

**Test:** add a fake sysfs root to `1k-T03` and `1k-T11`, with cases for env set, sysfs only, and neither.

### MC-04 — The X-L3 calibration is in-sample, on one platform, and the "Formula Total" column is not the production formula

**Location:** §2.2, `1k-D05`, `1k-T03`.

**Problem:**

- **In-sample fit:** `0.50 + 0.02 × size_gib` was fitted to the same 8 points it is then said to "verify". `1k-T03` asserts the formula against those same points, so the test is circular.
- **Headline column uses a different formula:** "Formula Total" is `chat + 1.5 + 0.8`, but the production formula is `chat + 0.35 (embed) + 1.50 (whisper) + 1.50 (headroom)`. The headline error figures don't describe what ships.
- **Unmeasured:** the 1.50 GiB whisper figure was not measured on its own.
- **Load-time sample, not peak:** every point was sampled after a 2-token request, which shows what was allocated at load rather than the peak during a full-context prefill.
- **One platform:** all points are Vulkan on a unified-memory APU. The 16 and 32 GiB tiers are mostly discrete-GPU (CUDA/ROCm) targets, with different context and graph overheads.

**Suggested fix:**

- Add one held-out model, `gemma4:26b` or `gpt-oss:20b`, and one full-context prefill at 32K.
- Measure `whisper-server` alone.
- Relabel the §2.2 column as "chat_est vs measured delta", and give the shipped total formula separately.
- Mark the presets for the 16 and 32 GiB tiers *provisional (APU-calibrated)* until they are checked on a discrete GPU.
- Make `1k-T03` assert against the held-out point as well.

### MC-05 — The previous model stays resident after a switch (`1k-D10`)

**Location:** `1k-D10`, §8.2.

**Problem:**

- The rationale for not unloading the old model is that "an in-flight job may still be using the previous model".
- But LLM concurrency is 1, and every LLM job holds `LOCK_LLM_SLOT`. When the worker's slot loop sees the config change (`1k-D08`), no job is running on the old model.
- With `LLM_KEEP_ALIVE=5m` (`config.py:82`), the old model stays loaded alongside the new one. The fit estimate assumes one chat model is resident, so on a *tight* budget the next load can fail or spill (to GTT on an APU).
- Ollama's own eviction decisions rely on `/api/ps`-style estimates. X-L3 showed these under-count by up to 1.5 GiB.
- Switching between a base tag and its `-ctx*k` alias is a different model name to Ollama, so it also triggers the X-L1 ~22 s load.

**Suggested fix:**

- In the `1k-D08` branch, while holding the slot, call the existing `unload_models([previous_model])` (best effort, Ollama only) before the first job on the new config.
- Note the alias reload cost in the UI hint.

**Test:** extend `1k-T07`. After the switch, the recorded adapter fixture sees `keep_alive: 0` for model A before the first request for model B.

### MC-06 — Context scaling overrides the owner's `calibration_max_examples` setting

**Location:** §7 (`calib_max_ex`), table column `calibration_max_examples`.

**Problem:**

- `calibration_max_examples` is a user setting: 0–12 with a `CHECK`, default 6, `1g`.
- The design multiplies it by `ex_scale` (up to 18), so a user who chose 6 silently gets 10 at 32K. That goes past the column's own maximum of 12, and the Settings value no longer says what runs.
- `FR-MOD-04` asks only for the calibration *budget* (tokens) to scale.
- It also changes what Q-G "calibration matches production" means for `1l`.

**Suggested fix:**

- Scale only `calibration_budget_tokens`, and keep the example count equal to the user's setting.
- Or treat the setting as a ceiling (`min(user_value, scaled)`), and document this in the Settings help text.

**Test:** add to `1k-T08` that `calibration_max_examples=6` at 32K yields 6 (or ≤ 6).

### MC-07 — "Only stale model" re-enrichment treats every pre-`1k` row as stale and misreads aliases

**Location:** §9.1 `re-enrich-estimate` / `re-enrich-unread` (`only_stale_model=true`), `1k-T10`.

**Problem:**

- The design doesn't define how stale is decided.
- Pre-`1k` rows have `num_ctx IS NULL`, and their `model_name` is the alias `qwen3.5:35b-a3b-q8_0-ctx256k`.
- After an upgrade with no change, or after selecting the collapsed base tag `qwen3.5:35b-a3b-q8_0` (the same weights), a raw comparison marks every unread item stale. The estimate then offers to re-enrich hundreds of items for nothing.

**Suggested fix:**

- Compare by the **catalog-canonical** name, using `match_catalog_entry` and falling back to the raw name.
- Treat `num_ctx IS NULL` as the `LLM_NUM_CTX` in force before `1k` (8192).
- State this in §9.1.

**Test:** add to `1k-T10` a pre-`1k` row (alias, `NULL`), with the effective config set to the base tag at 8192. Expect 0 eligible.

### MC-08 — Migration `0011` and the fold need a complete call-site list and a defined downgrade

**Location:** §6.3 items 4–5, §8.2.

**Problems:**

1. The migration's audit row has `NOT NULL` columns: `prev_effective_chat_model` and `prev/new_effective_num_ctx`. The migration needs `LLM_CHAT_MODEL` and `LLM_NUM_CTX` for them. Say where these come from (Alembic runs through `smartrss db migrate` with `Settings` loaded), or make those columns nullable for `action='migrated_prompt_override'`.
2. `downgrade()` drops `app_settings.llm_chat_model` without writing the value back to the active prompt's `model_override`. A downgrade therefore silently changes the effective model. Either restore it (when the latest audit is `migrated_prompt_override` or a later `set`), or document that a downgrade loses the Level-2 choice.
3. The fold replaces `resolve_effective_model` everywhere. List every call site so none is missed:
   - `worker/stages/enrich_item.py:1161`;
   - `enrich_digest_entry.py:502` and `:1229`;
   - `worker/llm_slot.py:243`;
   - `worker/runner.py:926` (startup health);
   - `api/routes/system.py:178`;
   - `api/routes/settings.py:132` (pause unload);
   - `cli.py:500`, `:1462` and `:2125`.

   §8.2 names only some of these. A missed site keeps reading the cleared `model_override` and falls back to the env model, so the health card and the worker disagree.

**Test:** in `1k-T09`, add downgrade → upgrade with an override present. Add a static guard: `resolve_effective_model` has no remaining callers, or it is deleted.

### MC-09 — llama.cpp behaviour is under-specified for fit and `num_ctx`

**Location:** §5.3 llama.cpp path, §10 context control.

**Problems:**

- On llama.cpp, `InstalledRuntimeModel.size_bytes` is `None`, so the fit estimate for an *unvetted* llama.cpp model has no weights term. The design doesn't say whether that is `unknown` or an error.
- On llama.cpp the server's `-c` fixes the KV cache. The Level-2 `num_ctx` only changes prompt budgets (and is capped at `server_n_ctx`). A "live fit preview" that raises `num_ctx` there is misleading.

**Suggested fix:**

- An unvetted model with no size gets `fit_status="unknown"` and needs confirmation.
- On llama.cpp, compute fit at `server_n_ctx`, whatever `num_ctx` is.
- The UI states that `num_ctx` sets prompt budgets only, and that memory follows the server's `-c`.

**Test:** add these cases to `1k-T04` and `1k-T15`.

---

## Nit

### MC-10 — Revert semantics and input bounds

- **Revert toggles.** Reverting a `revert` row undoes it, so repeated clicks switch between two configs. That is fine, but say so, and have the button label show the target, as §10 already plans.
- **Revert can undo the migration.** `migrated_prompt_override` is a revert target, so the first "Revert to previous" after the upgrade switches to the env model. Either exclude it or state it.
- **Missing bounds:**
  - give `notes` a maximum length (for example 500);
  - bound `GET /api/v1/llm/models?num_ctx=` to `2048..LLM_MAX_NUM_CTX`;
  - rate-limit or cache `?refresh=true`, since each call can trigger up to 8 `/api/show` requests.

### MC-11 — Text fixes

- **§1.1 item 3:** `confirm_tight` also covers `unknown`. Name the request field `confirm` or `confirm_fit` so the 409 body and the UI don't mislabel the unknown case as "tight".
- **`1k-D07`:** drop the exclamation marks in the design prose (the doc style elsewhere is plain).
- **§6.2 item 3:** "operator opt-out `LLM_DISABLE_THINKING=false`" reads as a double negative. Say "when thinking suppression is turned off".

---

## Questions for the project owner

| # | Question | Reviewer view |
| :--- | :--- | :--- |
| `1k-Q1` | Fold `model_override` into `app_settings.llm_chat_model`? | **Agree: fold.** I verified that `PUT /prompts` is the only writer, so a `422` there plus clearing the active rows closes the bypass. Needs `MC-08`. |
| `1k-Q2` | No GPU budget inside the container: allow with confirmation, or block? | **Allow with confirmation**, but `MC-03` makes this rare: AMD hosts detect it through sysfs, so only NVIDIA hosts without an env budget reach `unknown`. |
| `1k-Q3` | Collapse redundant `-ctx*k` siblings? | **Agree: collapse.** I verified that `parent_model` on the live tags makes matching reliable. See `MC-05` and `MC-07` for alias side-effects. |

---

## Resolutions (2026-12-05)

All 11 findings (`MC-01`–`MC-11`, 2 Major / 7 Minor / 2 Nit) have been addressed in [`docs/design/1k-model-catalog-and-settings.md`](../design/1k-model-catalog-and-settings.md) and synced in [`docs/design/README.md`](../design/README.md) and [`docs/README.md`](../README.md).

- **`MC-01` (Major)** — Fixed. `apply_llm_config_change` (§6.4 step 1) now carries the Phase-1 `(snap_chat_model, snap_num_ctx)` snapshot into Phase 2 under `SELECT ... FROM app_settings WHERE id = 1 FOR UPDATE`, rejects concurrent changes with `409 config_changed` (matching `revert_llm_config_change`), and writes all `prev_*` audit columns strictly from the locked row. Added barrier-forced concurrent-PATCH test (`T6`) to `1k-T05` and `409 config_changed` UI handling to §10 / `1k-T15`.
- **`MC-02` (Major)** — Fixed. Replaced strict `<=` tier matching with contiguous driver-tolerant tier ranges `GPU_TIER_MIN_GIB` (`16`: `[15.0, 30.0)`, `32`: `[30.0, 90.0)`, `96`: `[90.0, ∞)`, `< 15.0`: `None` — no preset; `1k-D10`, §4.1, §4.2, §9.3, §9.4). Updated Catalog Invariant 2 to validate every preset at its range floor (`15.0` / `30.0` / `90.0` GiB; all three presets pass `fits` with `+4.80` / `+4.57` / `+50.15` GiB margins). Preserved 2-decimal GiB precision in `scripts/_render_env.py` and defined `< 15 GiB` behavior (list fitting models in CLI; leave `.env` model unchanged in `make setup`). Added `{15.99, 31.84, 95.5, 160, 11.7}` tier cases to `1k-T12`, `1k-T13`, and floor checks to `1k-T01`.
- **`MC-03` (Minor)** — Fixed. Empirically confirmed `/sys/class/drm/card1/device/mem_info_vram_total = 171798691840` (`160.0 GiB`) is readable inside **both** `smartrss-api` and `smartrss-worker` containers with zero GPU passthrough (`ADR 0001` intact). Updated `1k-D09` and §5.2 (`detect_gpu_budget_gib`) to resolve in order: `LLM_GPU_BUDGET_GIB` (`"env"`) → read-only container sysfs `mem_info_vram_total` (`"detected"`, documenting that APU VRAM carve-out is the budget and GTT spill is excluded) → `None` (`"unconfigured"`, NVIDIA inside Docker without env budget). Added fake-sysfs root tests covering all three branches to `1k-T03` and `1k-T11`.
- **`MC-04` (Minor)** — Fixed with live out-of-sample measurements on `loveland` (2026-12-05, §2.2):
  - **Isolated `whisper-server`** (`amd-smi process`, PID `303514`): `1.2 GB` (`1.12 GiB`) `VRAM_MEM` / `1.4 GB` (`1.30 GiB`) total `MEM_USAGE`, confirming `LLM_TRANSCRIBER_VRAM_GIB = 1.50 GiB` is conservative with `+0.20–0.38 GiB` transcription buffer headroom.
  - **5 held-out points** (zero constant re-fitting, 0.25 s `amd-smi` peak polling): `gemma4:26b` @ 8K short (`18.83 GiB` vs `18.39` = `-2.3%`), `gemma4:26b` @ 32K short (`19.41 GiB` vs `18.70` = `-3.7%`), `gemma4:26b` @ 32K **32,020-token full-context prefill** (`19.79 GiB` peak vs `18.70` = `-5.5%`, only `+0.38 GiB` above load-time idle), `gpt-oss:20b` @ 8K `think="low"` (`12.53 GiB` vs `13.71` = `+9.4%`), and `gpt-oss:20b` @ 32K `think="low"` (`12.88 GiB` vs `14.01` = `+8.8%`). Also confirmed `/api/ps` misreports `gemma4:26b` as `1.07 GiB`.
  - Relabeled §2.2 columns to separate `chat_est` vs. measured delta from the shipped total formula (`chat_est + 0.35 + 1.50 + 1.50`), fixed §4.2 table totals to match `embed_gib = 0.35`, marked 16 & 32 GiB presets **provisional (APU-calibrated)** (`TierPreset.provisional = True`) until discrete-GPU verification, and added all 5 held-out points to `1k-T03`.
- **`MC-05` (Minor)** — Fixed. Updated `1k-D08` and §8.2 so the worker's `llm_slot` loop — while holding `LOCK_LLM_SLOT` (zero in-flight jobs) — calls best-effort `unload_models([prev_model])` (Ollama `keep_alive=0`) when `prev_model != eff_cfg.chat_model` before executing the first job on the new model (while API `PATCH /api/v1/llm/config` still does not unload mid-flight). Added alias reload hint to §10 and `keep_alive: 0` ordering assertion to `1k-T07`.
- **`MC-06` (Minor)** — Fixed. Removed `calibration_max_examples` scaling from `compute_context_scaled_budgets()` (§7); only `calibration_budget_tokens` scales (`700` → `2,100` cap) while the example count remains strictly equal to the user's `app_settings.calibration_max_examples` setting (`0..12`, default `6`). Added explicit `calibration_max_examples=6` at 32K assertion to `1k-T08`.
- **`MC-07` (Minor)** — Fixed. Defined canonical staleness in §9.1 (`only_stale_model=true`): compares catalog-canonical model names via `match_catalog_entry` (falling back to normalized raw name) and treats pre-`1k` `item_enrichments.num_ctx IS NULL` as `env_settings.llm_num_ctx` (default `8192`). Added explicit pre-`1k` alias/`NULL` test case (`eligible_count == 0`) to `1k-T10`.
- **`MC-08` (Minor)** — Fixed. Specified `os.environ` (`LLM_CHAT_MODEL`/`LLM_NUM_CTX`) defaults for the migration `0011` `migrated_prompt_override` audit row (§6.3 item 4), specified `downgrade()` restoring non-null `app_settings.llm_chat_model` back onto active `enrichment_system.model_override` (§6.3 item 5), enumerated all 10 call sites in §8.2 (deleting `resolve_effective_model`), added `upgrade → downgrade → upgrade` override preservation to `1k-T09`, and added a zero-caller static guard for `resolve_effective_model` to `1k-T17`.
- **`MC-09` (Minor)** — Fixed. Defined llama.cpp fit semantics in §5.1, §5.3, §6.4, and §10: unvetted llama.cpp models with `size_bytes=None` yield `fit_status="unknown"` (`estimated_memory_gib=None`, requiring `confirm_fit=true`); KV cache is always computed at `kv_ctx = server_n_ctx` regardless of Level-2 `num_ctx`; UI banner states `num_ctx` adjusts prompt budgets only and VRAM follows server `-c`. Added cases to `1k-T04` and `1k-T15`.
- **`MC-10` (Nit)** — Fixed. Documented revert toggle behavior and exact button target label, excluded `action='migrated_prompt_override'` from revert targets (`WHERE action IN ('set', 'revert')`), capped `notes` at `500` chars (API + DB `CHECK`), bounded `GET /api/v1/llm/models?num_ctx=` to `2048..LLM_MAX_NUM_CTX`, and added `REFRESH_COOLDOWN_SECONDS = 5.0` cooldown on `?refresh=true` (§3, §6.3, §6.4, §9.1, `1k-T04`, `1k-T05`, `1k-T06`).
- **`MC-11` (Nit)** — Fixed. Renamed `confirm_tight` → `confirm_fit` (`--confirm-fit` in CLI) across API, service, CLI, and UI; removed all stray exclamation marks from `docs/design/1k-model-catalog-and-settings.md`; rephrased §6.2 item 3 to `"when thinking suppression is turned off (LLM_DISABLE_THINKING=false)"`.

### Owner Decisions Needed
- **`1k-Q1`–`1k-Q3`**: Reviewer agrees with all three proposed defaults (fold `model_override` into `app_settings.llm_chat_model`, allow `unknown` budget switches with `confirm_fit=true` + warning for non-sysfs hosts, and collapse redundant `-ctx*k` siblings). Ready for owner sign-off alongside Claude Code's verification pass.

---

## Owner decisions (2026-12-05)

| # | Decision |
| :--- | :--- |
| `1k-Q1` | **Fold** `prompt_configs.model_override` into `app_settings.llm_chat_model` (`1k-D02` as written, plus `MC-08`). |
| `1k-Q2` | **Allow with confirmation**: when the budget is `unknown` (no env value, no sysfs value), a switch needs `confirm_fit=true`, and Health/Settings warn. |
| `1k-Q3` | **Collapse** redundant `-ctx*k` siblings when the base tag is installed; always show the active tag; the CLI `--all-variants` shows everything. |
| `1k-Q4` *(raised in verification, see `MC-03-F1`)* | **A detected budget asks for confirmation; it never hard-blocks.** When the budget comes from sysfs (`source="detected"`), a `does_not_fit` verdict needs `confirm_fit=true` instead of a `422`. Only an env budget (`LLM_GPU_BUDGET_GIB`) hard-blocks `does_not_fit`. Detection uses the largest single card, not the sum. |

## Verification pass (2026-12-05)

**Scope:** the design at `7216667` (`docs(1k): address design review findings MC-01..MC-11`), diffed against `d378820`, plus the `docs/README.md` and `docs/design/README.md` updates.

**`make check`:** exit 0. Backend 502 passed / 9 deselected, 89.48 % total, all critical modules ≥ 90 %; runner 32 passed (94.87 %); frontend 106 passed, all gates green. This is unchanged from the `1i` baseline, as expected for a docs-only change. This is a design review, so the revert-the-fix check does not apply. Each fix was checked by reading the revised text and re-deriving its numbers.

| Finding | Verdict | Evidence |
| :--- | :---: | :--- |
| `MC-01` (Major) | ✅ | §6.4 Phase 2 compares the locked row with `(snap_chat_model, snap_num_ctx)` and returns `409 config_changed`; `prev_*` comes from the locked row. Revert has the same snapshot check *and* the latest-audit-id guard (§6.4 item 2). `1k-T05` adds a barrier test (chat-model-only PATCH vs `num_ctx`-only PATCH → one `200`, one `409`). The UI and `1k-T15` handle `config_changed`. |
| `MC-02` (Major) | ✅ | `GPU_TIER_MIN_GIB` ranges `[15,30)`, `[30,90)`, `[90,∞)`; `< 15` → no preset, with defined CLI and `make setup` behaviour. Invariant 2 is now checked at the range floor. Re-derived: 16 tier 15.0 − 10.20 = **+4.80** ≥ 2.0; 32 tier 30.0 − 25.43 = **+4.57** ≥ max(2.0, 1.5); 96 tier +50.15. All `fits`. Two-decimal GiB precision is kept in `_render_env.py`. Tests: `1k-T01`/`T12`/`T13` with {15.99, 31.84, 95.5, 160, 11.7}. |
| `MC-03` (Minor) | ⚠️ | Env → sysfs (`detected`) → `unconfigured` resolver (`1k-D09`, §5.2), with fake-sysfs tests in `1k-T03`/`T11`. Two gaps: (1) §5.2 **sums** `mem_info_vram_total` across all DRM cards; (2) a detected budget feeds the hard `does_not_fit` → `422`. See `MC-03-F1`, and owner decision `1k-Q4`. |
| `MC-04` (Minor) | ✅ | 5 held-out points with no re-fitting, including a 32,020-token full prefill and `whisper-server` measured alone (1.30 GiB ≤ 1.50). Re-derived `chat_est`: `gemma4:26b` 8K 18.39, 32K 18.70; `gpt-oss:20b` 8K 13.71; errors −5.5 % … +9.4 %, matching the table. The columns are relabelled (`chat_est` vs the shipped total), the 16/32 presets are `provisional`, and `1k-T03` includes the held-out points. Note: the formula now **under**-predicts `gemma4:26b` by up to 1.09 GiB. That is absorbed by the 1.50 GiB reserve plus the 2.0 GiB tight margin, and the design has dropped its earlier claim that the formula never under-predicts. Accepted as is. |
| `MC-05` (Minor) | ✅ | `1k-D08` and §8.2: when the model changes, the worker unloads the previous model while holding `LOCK_LLM_SLOT`, before the first job on the new one. The API still never unloads mid-flight. `1k-T07` asserts `keep_alive: 0` happens before the first request to model B. The alias reload hint is in §10. |
| `MC-06` (Minor) | ✅ | §7 drops the example-count scaling; only `calibration_budget_tokens` scales. `enrich_item` passes the user's `calibration_max_examples` through unchanged. `1k-T08` asserts 6 at 32K. |
| `MC-07` (Minor) | ✅ | §9.1 defines the staleness rule: canonical names via `match_catalog_entry`, and `COALESCE(num_ctx, LLM_NUM_CTX)`. `1k-T10` covers the pre-`1k` alias/`NULL` case → 0 eligible. |
| `MC-08` (Minor) | ✅ | The migration reads `LLM_CHAT_MODEL`/`LLM_NUM_CTX` from `os.environ` with `Settings` defaults (the `api` container that runs `smartrss db migrate` has the `.env`). `downgrade()` writes `llm_chat_model` back to the active `enrichment_system.model_override`. The §8.2 call-site table was checked against `grep` for `load_effective_model\|resolve_effective_model\|.model_override` in `backend/src`: every caller is listed (`llm_slot.py:243/1389/1776`, `runner.py:923`, `system.py:93`, `cluster_item.py:856`, `enrich_item.py:1161`, `enrich_digest_entry.py:502/1229`, `settings.py:132`, `cli.py:500/1470/2016/2125`, `prompts.py:987`, `api/routes/prompts.py:177`). The remaining hits (`prompts.py:68/161`) are read-only response DTOs for the kept column. `1k-T09` covers up → down → up; `1k-T17` adds a zero-caller guard. |
| `MC-09` (Minor) | ✅ | §5.1 items 1–2: on llama.cpp an unvetted model with no size → `unknown`; KV is computed at `kv_ctx = server_n_ctx`. §10 adds a banner that `num_ctx` sets prompt budgets only. `1k-T04`/`T15`. |
| `MC-10` (Nit) | ✅ | Revert toggles and its button labels the target; `migrated_prompt_override` is excluded from revert targets (`1k-T06` → `404`); `notes` ≤ 500 (API and `CHECK`); the `num_ctx` query is bounded; there is a 5 s cooldown on `?refresh=true`. |
| `MC-11` (Nit) | ✅ | No `confirm_tight` is left in the design, architecture, data-model or index docs (`grep` → 0); the field is now `confirm_fit` / `--confirm-fit`; the exclamation marks are gone; §6.2 item 3 is reworded. |

**Drift checks:** `docs/README.md` has one `1k` review row and one design row, and `docs/design/README.md` has one `1k` entry; the status texts agree ("In Design Review", findings addressed). The root `README.md` "Current Implementation" line correctly omits `1k`. No new untracked files apart from the owner's pre-existing `.env.1a-1c`.

### Follow-ups

- **`MC-03-F1` (Minor) — sysfs detection can read too low and hard-block valid switches.**
  - **Problem:**
    - §5.2 sums `mem_info_vram_total` across every DRM card, and a detected budget is then treated like an env budget: `does_not_fit` → `422` (§6.4).
    - **Case 1: AMD iGPU next to an NVIDIA dGPU.** sysfs shows only the iGPU carve-out (for example 4–8 GiB), but the model runs on the NVIDIA card. Every real model then shows as `does_not_fit` and cannot be selected.
    - **Case 2: APU with a small BIOS carve-out.** Ollama on Vulkan RADV actually allocates GTT, so the same thing happens.
  - **Fix (per owner decision `1k-Q4`):**
    - (a) Take the **largest single card**, not the sum.
    - (b) When `gpu_budget_source == "detected"`, downgrade a hard `does_not_fit` rejection to `409 confirmation_required` (`confirm_fit=true`), with the reason "detected budget may be inaccurate; set `LLM_GPU_BUDGET_GIB`". Only `source == "env"` hard-blocks.
    - (c) Show the source next to the fit badge in Settings and Health.
    - (d) Record owner decisions `1k-Q1`–`Q4` in design §12 / `1k-D02`/`D06`/`D09`.
  - **Tests:** extend `1k-T03` (two-card fake sysfs → max) and `1k-T05` (detected budget + `does_not_fit` → `409`, then `200` with `confirm_fit`; env budget + `does_not_fit` → `422`).

### Residual risks (for owner awareness)

- The calibration is still APU/Vulkan-only. The 16/32 GiB presets are flagged `provisional` until they are checked on a discrete GPU.

---

## Follow-Up Resolutions (2026-12-05, pass 2)

- **`MC-03-F1` (Minor)** — Fixed per owner decision `1k-Q4` in [`docs/design/1k-model-catalog-and-settings.md`](../design/1k-model-catalog-and-settings.md):
  - **(a) Largest single card**: Updated `detect_gpu_budget_gib` (§5.2) and the host sysfs fallback in `scripts/_render_env.py` (§9.4) to take `max(card_bytes)` across DRM cards instead of summing across cards.
  - **(b) Detected budget confirms rather than hard-blocks**: Updated §1.1 item 3, `1k-D09`, §6.4 (`apply_llm_config_change` & `revert_llm_config_change`), §9.1, and §10 so only `gpu_budget_source == "env"` (`LLM_GPU_BUDGET_GIB`) hard-blocks `does_not_fit` (`422` and disabled UI rows); `gpu_budget_source == "detected"` downgrades `does_not_fit` to `409 confirmation_required` (`confirm_fit=true`) with the message `"Detected GPU budget ({gpu_budget_gib} GiB from sysfs) may be inaccurate; set LLM_GPU_BUDGET_GIB in .env to enforce hard fit limits."`
  - **(c) Source shown next to fit badge**: Updated §10 (`ModelSettingsPanel` and `SystemHealthView` `llm-health-card`) to pair `gpu_budget_source` next to every fit badge (`fits (env)`, `does not fit (detected)`, `unknown (unconfigured)`).
  - **(d) Owner decisions recorded**: Recorded `1k-Q1`–`1k-Q4` in design §12 and cited them in `1k-D02`, `1k-D06`, and `1k-D09`.
  - **Tests updated**: `1k-T03` (two-card fake sysfs `4 GiB` + `160 GiB` → `160.0 GiB` max), `1k-T05` (`detected` + `does_not_fit` → `409` then `200` with `confirm_fit=true`; `env` + `does_not_fit` → `422` even with `confirm_fit=true`), and `1k-T15` (fit badge paired with `gpu_budget_source`, `does_not_fit` disabled only under `env`).

## Verification pass 2 (2026-12-05)

**Scope:** `3c306f7` (`docs(1k): address verification follow-up MC-03-F1 and record 1k-Q1..Q4`), diffed against `7216667`.

**`make check`:** exit 0. Backend 502 passed / 9 deselected, 89.49 % total, all critical modules ≥ 90 %; runner 32 passed (94.87 %); frontend 106 passed, all gates green.

| Finding | Verdict | Evidence |
| :--- | :---: | :--- |
| `MC-03-F1` (Minor) | ✅ | (a) §5.2 `detect_gpu_budget_gib` and the §9.4 host sysfs fallback both take `max(card_bytes)`, not the sum. (b) §6.4 `does_not_fit` is a `422` only when `gpu_budget_source == "env"`, and a `409 confirmation_required` with the "set `LLM_GPU_BUDGET_GIB`" message when it is `"detected"`. The same rule covers revert, the CLI (shared `config_service`) and `max_fitting_num_ctx` as a ceiling (§1.1 item 3). Hard ceilings (`LLM_MAX_NUM_CTX`, `trained_ctx`, `server_n_ctx`) stay `422` whatever the source, so `NFR-SEC-06` "level 1 ceilings" still hold. (c) The §10 Settings rows and the Health card pair every fit badge with its source; rows are disabled only under `env`. (d) §12 records `1k-Q1`–`Q4`, cited from `1k-D02`/`D06`/`D09`. Tests: `1k-T03` (4 + 160 GiB → 160.0), `1k-T05` (detected → `409` → `200` with `confirm_fit`; env → `422` even with `confirm_fit`), `1k-T15`. |

**Drift checks:** one `1k` row each in `docs/README.md` and `docs/design/README.md`; the design status header, the design index and the review agree. Pass 1 text in this review is unchanged. No new untracked files apart from the owner's pre-existing `.env.1a-1c`.

**Result:** all 11 findings (`MC-01`–`MC-11`) and follow-up `MC-03-F1` are resolved, and owner decisions `1k-Q1`–`Q4` are recorded in the design. **Verified.** Approving the `1k` design is the project owner's decision.

**Residual risk (owner awareness, unchanged):** the fit calibration is APU/Vulkan only. The 16 and 32 GiB presets stay `provisional` until they are checked on a discrete GPU.

**Owner decision (2026-12-05):** the project owner approved the `1k` component design. Implementation may begin on `milestone/1k`.
