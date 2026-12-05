# Component Design 1k: Model Catalog, GPU Fit & Runtime Model Settings

> **Status:** **In Design Review** *(drafted 2026-12-05 on branch `milestone/1k`; empirical experiments `X-L1` and `X-L3` completed on `loveland`)*
> **Milestone:** `1k` — Model Catalog & Settings ([Requirements §4.10, §5 & §6](../requirements.md#410-model-selection--evaluation-approved-2026-12-05-by-project-owner-milestones-1k-and-1l))
> **Requirements Covered:** `FR-MOD-01`, `FR-MOD-02`, `FR-MOD-03`, `FR-MOD-04`, `FR-MOD-05`, `FR-MOD-06`, `NFR-SEC-06` *(plus cross-cutting `FR-LLM-01`–`05`, `FR-FB-02`, `FR-DIG-03`, `FR-SYNC-01`–`04`, `NFR-SEC-01`, `NFR-SEC-04`, `NFR-LLM-01`, `NFR-OPS-01`, `NFR-OPS-02`)*
> **Related ADRs:** [ADR 0001](../decisions/0001-tech-stack-and-container-topology.md), [ADR 0002](../decisions/0002-native-sync-api-and-detached-client-model.md), [ADR 0003](../decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md), [ADR 0004](../decisions/0004-sync-watermark-aggregates-and-restore-epoch.md), [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md), [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md)
> **Prerequisite Specs:** [`1a`](1a-backend-ingestion-and-security.md), [`1b`](1b-sync-protocol-and-search.md), [`1c`](1c-client-ui-and-offline-shell.md), [`1d-ops`](1d-ops-setup-and-cli.md), [`1d`](1d-llm-adapter-and-enrichment.md), [`1e`](1e-deduplication-and-clustering.md), [`1f`](1f-mini-research-and-pdfs.md), [`1g`](1g-feedback-and-evaluation.md), [`1h`](1h-digests-newsletters-and-podcasts.md), [`1i`](1i-podcast-audio-and-transcripts.md)
> **Source Investigation:** [`docs/investigations/2026-12-05-llm-model-selection-and-evaluation.md`](../investigations/2026-12-05-llm-model-selection-and-evaluation.md) *(owner decisions `R1`–`R4`, `Q-A`–`Q-G`; experiment `X-L0`; experiments `X-L1` and `X-L3` recorded in §2 below)*

---

## 1. Scope, Boundaries & Key Design Decisions

Milestone `1k` replaces `.env`-only chat model and context configuration with a **checked-in curated model catalog**, **live runtime discovery with empirically calibrated GPU-fit estimation**, **validated, audited, reversible Settings & CLI controls** (changing chat model and `num_ctx` without restarting containers), **context-scaled prompt budgets**, **optional post-change unread re-enrichment**, and **96 / 32 / 16 GiB GPU tier presets** integrated into `make setup` and `smartrss llm models --suggest`.

### 1.1 In Scope for `1k`
1. **Curated Model Catalog & `2604` Generator (`FR-MOD-01`)**:
   - Checked-in YAML catalog (`backend/src/smartrss/llm/catalog.yaml`), bundled in the backend wheel and validated on load via Pydantic v2 (`smartrss/domain/llm_catalog.py`) with `yaml.safe_load()` and a `256 KiB` byte cap (`S1`/`S5`).
   - Generator script (`scripts/sync_model_catalog.py`) ingesting `~/source/2604/model_meta.json` and `~/source/2604/model_tiers.tsv`, preserving hand-curated fields (`status`, `status_date`, `thinking_mode`, `recommended_for_tiers`, `eval_report`, `public_links`, `notes`, `presets`), and failing loudly (non-zero exit) when any catalog entry lacks weight size, KV attention metadata, or `trained_ctx`, or diverges from `model_tiers.tsv`.
   - Public references stored strictly as validated `http(s)` informational links (`S4`) — never consulted by ranking, selection, or fit logic.
2. **Live Runtime Discovery & Empirically Calibrated Fit Engine (`FR-MOD-02`, `X-L3`)**:
   - Discovery via `LLMAdapter.list_installed_models()` (Ollama `GET /api/tags` + bounded cached `POST /api/show` for unvetted models; llama.cpp `GET /v1/models` + `GET /props`).
   - Filters out embedding-only models, matches `2604` `-ctx<N>k` Modelfile aliases via `details.parent_model` or suffix to their catalog entry, and collapses redundant `-ctx*k` sibling tags when the base tag is also installed (unless currently active).
   - Computes total memory need (`weights + KV(num_ctx) + compute_overhead + co-resident embedder + co-resident transcriber + headroom`) calibrated against real `amd-smi` peak GPU deltas on 4 models at 8K and 32K (`+0.7%` to `+5.5%` error, strictly inside the 10% exit criterion; §2.2), classifying each `(model, num_ctx)` as `fits`, `tight`, `does_not_fit`, or `unknown` (when `LLM_GPU_BUDGET_GIB` is unset in a container).
   - `smartrss llm models` CLI and `GET /api/v1/llm/models` return the exact same ordered list (catalog entries first, then `unvetted`).
3. **Two-Level Model & Context Settings, Folding `model_override`, Audit & Rollback (`FR-MOD-03`, `NFR-SEC-06`)**:
   - **Level 1 (`.env` / `Settings` only, never API-writable)**: existing LLM & embedding endpoint vars plus `LLM_GPU_BUDGET_GIB`, `LLM_MAX_NUM_CTX` (replacing hard-coded `65,536`), `LLM_KV_CACHE_TYPE` (`q8_0` | `f16`), and `LLM_TRANSCRIBER_VRAM_GIB`.
   - **Level 2 (`app_settings.llm_chat_model`, `app_settings.llm_num_ctx`, Settings → "Model" card, `smartrss llm config get|set|revert`, online-only)**:
     - Accepts ONLY models reported as installed by a live (`force=True`) runtime probe that are not `does_not_fit`; requires explicit `confirm_tight = true` (`409 confirmation_required` otherwise) for `tight` or `unknown`-budget selections.
     - Enforces `2048 <= num_ctx <= min(LLM_MAX_NUM_CTX, trained_ctx, server_n_ctx, max_fitting_num_ctx)` — rejecting out-of-range or above-ceiling writes with `422` naming the exact ceiling (never silently clamping writes).
     - Folds `prompt_configs.model_override` into `app_settings.llm_chat_model` (migrated automatically in Alembic `0011`; `PUT /api/v1/prompts/{name}` rejects non-null `model_override` with `422`), establishing one documented precedence order (`app_setting` → `env` → `default`) and closing any `NFR-SEC-06` bypass via prompt editing.
     - Takes effect immediately on the next claimed worker job without container restart (while in-flight jobs finish with the `(model, num_ctx, thinking_mode)` snapshot they started with) and resets worker breaker backoff when config changes (`L7`).
     - Every change (and every revert) atomically inserts an append-only `llm_config_audit` row (backed up & covered by `scripts/restore-drill.sh`, `T9`). One-click **"Revert to previous"** (`POST /api/v1/llm/config/revert` and `smartrss llm config revert`) re-validates against live runtime & ceilings before applying.
     - Zero model pull, delete, or arbitrary weight path endpoints (`NFR-SEC-06`).
4. **Context-Scaled Prompt Budgets (`FR-MOD-04`)**:
   - Pure `compute_context_scaled_budgets()` in `smartrss/llm/prompts.py` scales article content, research excerpts, calibration budget/examples, and digest batch sizes (plain & transcript) monotonically above `8,192`, keeping existing `8,192` constants as exact floors (pinned by regression test `1k-T08`) and preserving all `Y-10` overflow recovery paths.
   - Records `item_enrichments.num_ctx` alongside `model_name` for provenance and stale-model detection.
5. **Optional Post-Change Unread Re-Enrichment (`FR-MOD-05`)**:
   - After a model or context change, Settings offers an optional banner ("Re-enrich unread items", all active feeds or one feed) showing eligible count and p50 time estimate (`GET /api/v1/llm/re-enrich-estimate`) and enqueuing priority-90 backfill jobs (`POST /api/v1/llm/re-enrich-unread`) via the existing `1g` path. Never runs automatically.
6. **GPU Tier Presets & Setup Integration (`FR-MOD-06`)**:
   - `catalog.yaml` defines recommended `(model, num_ctx)` presets for the `96`, `32`, and `16` GiB GPU tiers.
   - `smartrss llm models --suggest` and `scripts/setup-server.sh` (`make setup`) detect host GPU memory (via `nvidia-smi` → `amd-smi` → `rocm-smi` → `/sys/class/drm` sysfs, never `sudo`) and propose the matching tier preset + write `LLM_GPU_BUDGET_GIB` on fresh `.env` creation (preserving existing `.env` per `NFR-OPS-02`).

### 1.2 Explicitly Out of Scope (Non-Goals & Milestone `1l` Boundary)
- **Deferred to `1l`**: Frozen bake-off dataset export (`FR-EVAL-01`), multi-model objective bake-off runner (`FR-EVAL-02`), opt-in HHEM-2.1-open faithfulness compose profile (`FR-EVAL-03`), blind A/B shadow enrichment & Compare view (`FR-EVAL-04`), larger-model pairwise judge (`FR-EVAL-05`), and formal promotion decision records (`FR-EVAL-06`).
- **Deferred to `1j`**: Separate per-task `num_ctx` (e.g., long-call episode summary context; `Q-B`, corroborated by `X-L1`'s 22 s Ollama context-switch reload penalty).
- **Permanent `1k`/`1l` non-goals**:
  - Pulling, deleting, or naming arbitrary weights from the UI or REST API (`NFR-SEC-06`).
  - Moving `LLM_EMBED_MODEL` or `TRANSCRIBER_MODEL` into Settings (both stay Level-1 environment/CLI config per `R4`).
  - Automatic re-enrichment on model/context change (`FR-MOD-05`).
  - Using public leaderboard ratings for any ranking or promotion decision (`FR-MOD-01`).

### 1.3 Key Design Decisions

| ID | Topic | Decision | Rationale |
| :--- | :--- | :--- | :--- |
| **`1k-D01`** | Checked-in `catalog.yaml` + `PyYAML` (`yaml.safe_load`) | Store catalog in `backend/src/smartrss/llm/catalog.yaml` (bundled in wheel), add `pyyaml>=6.0.2,<7.0` (MIT) to `backend/pyproject.toml`, parse with `yaml.safe_load()` under a `256 KiB` cap (`S1`/`S5`), and provide a zero-dep stdlib preset reader in `scripts/_render_env.py` (parity-tested against `yaml.safe_load`) for host-side `make setup`. | YAML supports comments and clean diffs for hand curation (`FR-MOD-01`), while `scripts/setup-server.sh` continues to run on bare Ubuntu LTS Python 3 stdlib without host `pip` installs (`NFR-OPS-02`). |
| **`1k-D02`** | Fold `prompt_configs.model_override` into `app_settings.llm_chat_model` (`FR-MOD-03`, `NFR-SEC-06`) | Migrate any active prompt `model_override` into `app_settings.llm_chat_model` (plus an audit row) in migration `0011`, reject non-null `model_override` on `PUT /api/v1/prompts/{name}` (`422`), remove the free-text override field from Prompt Editor UI, and keep the column nullable for historical version rows. | Explicitly invited by `FR-MOD-03`; eliminates split-brain precedence AND closes a `NFR-SEC-06` loophole where arbitrary unvalidated model strings could bypass installed-model, fit, ceiling, and audit checks. *(Pending owner confirmation in `1k-Q1`.)* |
| **`1k-D03`** | Dedicated `llm_config_audit` table (not `feedback_events`) | Add durable append-only `llm_config_audit` table storing both raw nullable `app_settings` values and resolved effective values (`prev_*`/`new_*`), `action` (`set` \| `revert` \| `migrated_prompt_override`), `actor_type`, `device_id`, `fit_status`, `reverted_from_audit_id`, and `notes`. Include in `scripts/restore-drill.sh` `DRILL_TABLES` (`T9`). | Cleanly models rollback back to `NULL` (env default) vs explicit overrides, keeps `feedback_events` scoped to curation feedback without modifying its sync triggers or `CHECK` constraints, and preserves immutable audit history across repeated reverts. |
| **`1k-D04`** | Dedicated `/api/v1/llm/*` routes (separate from `PATCH /api/v1/settings`) | Serve discovery, config get/set/revert, and unread re-enrich estimate/trigger under `/api/v1/llm/{models,config,config/revert,re-enrich-estimate,re-enrich-unread}`. Do NOT add `llm_chat_model`/`llm_num_ctx` to `_PATCHABLE_FIELDS` on `PATCH /api/v1/settings`. | Model changes require live out-of-transaction runtime probes (`C1`/`C6`), `409 confirmation_required` flows for `tight` fits, and mandatory audit rows — keeping `PATCH /api/v1/settings` simple and preventing unvalidated writes to `llm_chat_model`/`llm_num_ctx`. |
| **`1k-D05`** | Empirically calibrated fit formula (`X-L3`) & co-resident host matching | `est_gib = size_gib + (kv_mib_per_1k * kv_scale * num_ctx / 1024 / 1024) + (0.50 + 0.02 * size_gib) + embed_gib + transcriber_gib + 1.50`. Count `embed_gib` and `transcriber_gib` ONLY when enabled and sharing the same host group as `LLM_BASE_URL`. Classify `fits` (`margin >= max(2.0, 0.05 * budget)`), `tight` (`0 <= margin < threshold`), `does_not_fit` (`margin < 0`). | Verified against real `amd-smi` peak GPU deltas on 4 models × 2 contexts (`X-L3` §2.2): `+0.7%` to `+5.5%` error (all conservative, well inside 10%), and matches `gpt-oss:20b` = `tight` on 16 GiB without whisper / `does_not_fit` with whisper. |
| **`1k-D06`** | Alias matching & `-ctx*k` sibling collapsing (`2604` compatibility) | Match installed tags to `catalog.yaml` by exact normalized name, then `details.parent_model`, then stripping `-ctx\d+[km]` suffix. When both base tag and `-ctx*k` variant are installed in Ollama, hide redundant `-ctx*k` siblings unless currently active (CLI `--all-variants` reveals all). | Prevents `qwen3.5:35b-a3b-q8_0-ctx256k` (current production `.env`) from showing as `unvetted` and shrinks 82-tag `2604` Ollama installations to a clean ~40-entry list without losing compatibility. |
| **`1k-D07`** | Per-job `(model, num_ctx, thinking_mode)` snapshot & per-model thinking cache | Worker stages resolve `EffectiveLLMConfig` once at job start and pass `model`, `num_ctx`, and `thinking_mode` explicitly into `LLMAdapter` calls. Replace process-wide `LLMAdapter._supports_think_param` boolean with a bounded per-model dict (`max 64`, `L4`) seeded from `catalog.yaml` `thinking_mode`. | Guarantees running jobs finish on the model/context they started with while the next job picks up Settings changes without restart (`FR-MOD-03`), and prevents switching from a non-thinking model (e.g. `mistral-small`) to a thinking model (`qwen3.5`/`qwen4`) from silently disabling `think: false`! |
| **`1k-D08`** | Immediate breaker backoff reset on LLM config change (`L7`) | Worker `LLMSlot` tracks `last_seen_llm_config = (effective_model, effective_num_ctx)`; whenever it changes, reset `llm_breaker.next_probe_mono = 0.0` (and clear stale `last_client_error_sig`) so the new model is probed and tried immediately. | If an operator fixes a `model_missing` or broken-model outage by switching models in Settings, enrichment resumes on the next tick instead of waiting up to 10 minutes for breaker backoff. |
| **`1k-D09`** | Graceful `gpu_budget_gib = None` handling inside containers | Because Docker containers have no GPU passthrough (`ADR 0001`), host `make setup` writes `LLM_GPU_BUDGET_GIB` to `.env`. On upgraded pre-`1k` `.env` files where it is unset, fit status is `"unknown"` (requiring `confirm_tight = true` to switch models, while still enforcing `LLM_MAX_NUM_CTX`, `trained_ctx`, and `server_n_ctx`) and Health/Settings display a warning to set `LLM_GPU_BUDGET_GIB`. | Prevents breaking existing `1i` deployments immediately after upgrade while still gating risky blind switches behind explicit confirmation. |
| **`1k-D10`** | Do NOT force-unload old model on Settings change | Unlike `llm_paused = true` (`1d` `Q-7`), `PATCH /api/v1/llm/config` does NOT send `keep_alive=0` for the previous model. | An in-flight worker job may still be using the previous model (`FR-MOD-03`); Ollama's `OLLAMA_MAX_LOADED_MODELS` / `LLM_KEEP_ALIVE` naturally evicts the old model when the next job loads the new one. |

---

## 2. Empirical Design Experiments (`X-L1` and `X-L3`)

Both `1k`-scoped design experiments from [`docs/investigations/2026-12-05-llm-model-selection-and-evaluation.md` §8](../investigations/2026-12-05-llm-model-selection-and-evaluation.md#8-experiments) were executed on `loveland` on **2026-12-05** against the live host runtime (**Ollama `0.40.21`**, Vulkan RADV on AMD Ryzen AI Max+ PRO 495, `163,840 MiB` unified GPU carve-out, `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `OLLAMA_NUM_PARALLEL=1`, `whisper-server` resident on `172.17.0.1:8178` with `ggml-large-v3-turbo-q8_0.bin`).

### 2.1 Experiment `X-L1`: Context-Switch Reload Cost on Ollama `0.40.21`
Sending single-token `/api/chat` requests (`num_predict=2`, `think=false`) to `qwen3.5:35b-a3b-q8_0-ctx256k` while alternating `options.num_ctx`:

| Transition | `num_ctx` | Wall time (s) | Ollama `load_duration` (s) | `/api/ps` `context_length` | Result |
| :--- | :---: | :---: | :---: | :---: | :--- |
| Cold / initial load | `8,192` | `22.17` | `22.02` | `8,192` | Full model load |
| Switch up `8K → 32K` | `32,768` | `22.38` | `22.24` | `32,768` | **Full 22.2 s model reload** |
| Switch down `32K → 8K` | `8,192` | `22.66` | `22.51` | `8,192` | **Full 22.5 s model reload** |

**Design consequence**: Changing `options.num_ctx` between requests on Ollama `0.40.21` triggers a full **~22 s** reload (identical to cold load). This empirically confirms `Q-B`: `1k` exposes a **single** `num_ctx` across all steady-state tasks (`enrich_item`, `enrich_digest_entries`, `enrich_digest_entry`, `ground_digest_transcript`, `confirm_same_story`) so Ollama stays warm between jobs.

### 2.2 Experiment `X-L3`: Peak Memory vs. Fit Formula Across 4 Models at 8K & 32K
Measured real GPU memory delta (`amd-smi metric --mem-usage` `USED_VRAM` minus baseline `2,341 MiB = 2.29 GiB` with `whisper-server` + desktop resident and 0 Ollama models loaded) and Ollama `/api/ps` `size_vram` across 4 models spanning all three GPU tiers (`16`, `32`, `96` GiB) and both low-KV hybrid MoE (`11–17 MiB/1K`) and high-KV dense (`85 MiB/1K`) architectures:

| Model | Tier | `2604` Weights (`size_gib`) | `2604` KV (`MiB/1K`, q8_0) | `num_ctx` | `/api/ps` `size_vram` (GiB) | Real `amd-smi` Delta (GiB) | Formula `chat_est` (GiB) | Error vs `amd-smi` Delta | Real `amd-smi` Total (+whisper+desktop, GiB) | Formula Total (`chat + 1.5 + 0.8`, GiB) | Error vs Total |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `qwen3.5:9b` | 16 GiB | `6.10` | `17` | `8,192` | `5.34` | `6.50` | `6.85` | **+5.5%** | `8.79` | `9.15` | **+4.2%** |
| `qwen3.5:9b` | 16 GiB | `6.10` | `17` | `32,768` | `5.84` | `6.99` | `7.25` | **+3.8%** | `9.28` | `9.55` | **+2.9%** |
| `mistral-small:24b` | 32 GiB | `13.35` | `85` | `8,192` | `14.13` | `14.41` | `14.78` | **+2.6%** | `16.69` | `17.08` | **+2.3%** |
| `mistral-small:24b` | 32 GiB | `13.35` | `85` | `32,768` | `15.91` | `16.17` | `16.77` | **+3.7%** | `18.46` | `19.07` | **+3.3%** |
| `qwen3.6:35b` | 32 GiB | `21.07` | `11` | `8,192` | `20.39` | `21.84` | `22.08` | **+1.1%** | `24.12` | `24.38` | **+1.1%** |
| `qwen3.6:35b` | 32 GiB | `21.07` | `11` | `32,768` | `20.47` | `22.17` | `22.34` | **+0.7%** | `24.46` | `24.64` | **+0.7%** |
| `qwen3.5:35b-a3b-q8_0` | 96 GiB | `35.21` | `11` | `8,192` | `34.35` | `35.50` | `36.50` | **+2.8%** | `37.79` | `38.80` | **+2.7%** |
| `qwen3.5:35b-a3b-q8_0` | 96 GiB | `35.21` | `11` | `32,768` | `34.64` | `35.79` | `36.76` | **+2.7%** | `38.07` | `39.06` | **+2.6%** |

**Findings**:
1. `/api/ps` `size_vram` under-reports actual Vulkan GPU allocation by `0.3–1.5 GiB` (e.g., `qwen3.5:9b` reported `5.34 GiB` in `/api/ps` while actually consuming `6.50 GiB` on `amd-smi`); calibrating against real `amd-smi` prevents false-positive fits on 16 GiB GPUs.
2. With `chat_est = size_gib + kv_gib + (0.50 + 0.02 * size_gib)`, **every single one of the 8 measurements is within `+0.7%` to `+5.5%`** (strictly conservative — never under-predicts — and comfortably inside the `1k` exit criterion of `<= 10%`).
3. Adding production system reserve `headroom_gib = 1.50` (matching `2604` `RESERVE_GIB`) plus co-resident `embed_gib` (measured `+0.64 GiB` `amd-smi` / `0.31 GiB` `/api/ps` for `nomic-embed-text:latest`, using `0.35 GiB` default or exact `/api/tags` size + `0.15 GiB` runtime overhead) and `transcriber_gib` (`1.50 GiB` default for `whisper-server` `large-v3-turbo-q8_0`) reproduces the expected `96` / `32` / `16` GiB tier boundaries cleanly.

---

## 3. Security Boundaries & Guardrails (`NFR-SEC-06`, `S1`–`S6`)

| Guardrail | Enforcement in `1k` |
| :--- | :--- |
| **`NFR-SEC-06` Installed-only selection** | `PATCH /api/v1/llm/config` and `POST /api/v1/llm/config/revert` ALWAYS run a live (`force=True`) runtime model probe (`GET /api/tags` on Ollama; `GET /v1/models` on llama.cpp) before allowing any selection. If the runtime is unreachable or unconfigured, writes fail closed with `503`. Embedding-only models, unknown model names, filesystem paths, and URLs are rejected with `422`. |
| **`NFR-SEC-06` Zero pull/delete surface** | No API endpoint or UI control ever calls Ollama `POST /api/pull`, `DELETE /api/delete`, `POST /api/create`, or `POST /api/copy`, nor `llama-server` model-loading endpoints. Non-installed catalog entries render as read-only rows with copyable host shell hints (`ollama pull <name>`). |
| **`NFR-SEC-06` Authenticated, audited, ceiling-enforced** | All `/api/v1/llm/*` routes require `get_current_device` (per-device Bearer auth) plus existing `Host` allow-list, CORS allow-list, and JSON-only mutation middleware (`ADR 0006`). Every write and revert rejects Level-1 ceiling violations (`LLM_MAX_NUM_CTX`) with `422` and writes an immutable `llm_config_audit` row in the same DB transaction. |
| **`NFR-SEC-06` Close `model_override` bypass (`1k-D02`)** | `PUT /api/v1/prompts/{name}` rejects any non-null `model_override` with `422`, ensuring no authenticated endpoint can set an unvalidated or unaudited chat model name. |
| **`S1` / `S5` Safe catalog loading** | `catalog.yaml` is read from bundled package resources (`importlib.resources.files("smartrss.llm") / "catalog.yaml"`) with a strict `MAX_CATALOG_BYTES = 262_144` check and parsed strictly with `yaml.safe_load()` (never `yaml.load`). A static guard test asserts zero `yaml.load(` calls in `backend/src/`. |
| **`S2` No outbound HTTP outside `LLMAdapter`** | Runtime discovery (`GET /api/tags`, `POST /api/show`, `GET /v1/models`, `GET /props`) stays strictly inside `LLMAdapter` (`follow_redirects=False`, `trust_env=False`, `MAX_LLM_RESPONSE_BYTES = 1 MiB` streaming cap). |
| **`S3` Zero secret leakage** | `LLM_API_KEY` and `LLM_EMBED_API_KEY` are never returned in `/api/v1/llm/*`, `/api/v1/system/health`, `llm_config_audit`, or CLI output; all runtime error messages pass through `LLMAdapter._redact()`. |
| **`S4` Validated informational URLs** | Every `public_links[].url` in `catalog.yaml` is validated as `http://` or `https://` with valid host and no credentials/control chars on catalog load and in `scripts/sync_model_catalog.py`. Frontend renders them with `rel="noopener noreferrer"` and plain-text labels. |
| **`S5` / `L4` Bounded discovery & fallback caches** | `/api/show` lookups for unvetted models are capped at `MAX_UNVETTED_SHOW_PROBES = 8` per discovery request (`timeout = 5.0 s` each) and cached in an LRU dict bounded to `128` entries keyed by `(name, digest)`. Per-model thinking fallback cache is bounded to `64` entries. |

---

## 4. Model Catalog & `2604` Generator (`FR-MOD-01`, `FR-MOD-06`)

### 4.1 Catalog File Schema (`backend/src/smartrss/llm/catalog.yaml`)
Parsed and validated by new **critical pure module** `backend/src/smartrss/domain/llm_catalog.py`:

```python
CatalogStatus = Literal["vetted", "experimental", "retired"]
ThinkingMode = Literal[
    "think_false",          # Ollama: think=false; llama.cpp: chat_template_kwargs={enable_thinking:false}
    "think_low",            # Ollama: think="low" (reasoning-effort models e.g. gpt-oss); llama.cpp: strip <think>
    "chat_template_kwargs", # llama.cpp: chat_template_kwargs={enable_thinking:false}; Ollama: omit think
    "none",                 # Non-thinking model: omit think & chat_template_kwargs
    "always_on",            # Thinking cannot be disabled: omit param, rely on <think> stripping + warn
]
GpuTierGiB = Literal[16, 32, 96]

class PublicReference(BaseModel):
    source: str                 # e.g. "Vectara Hallucination Leaderboard", "Artificial Analysis"
    url: str                    # Validated http(s):// only (S4)
    note: str = ""              # Short informational caveat (max 240 chars)

class CatalogModelEntry(BaseModel):
    name: str                   # Canonical base tag, e.g. "qwen3.5:35b-a3b-q8_0"
    family: str                 # e.g. "qwen3.5", "qwen4", "gemma4", "mistral"
    size_gib: float             # > 0, <= 512.0 (from 2604 model_meta.json bytes / 2**30)
    kv_mib_per_1k: float        # > 0, <= 4096.0 (q8_0 KV MiB per 1,024 tokens from 2604 GGUF formula)
    trained_ctx: int            # >= 2048, <= 2_097_152 (from 2604 model_tiers.tsv max_ctx)
    runtimes: list[Literal["ollama", "llamacpp"]]  # non-empty, unique
    thinking_mode: ThinkingMode
    status: CatalogStatus
    status_date: date           # ISO YYYY-MM-DD of status assignment
    recommended_for_tiers: list[GpuTierGiB] = Field(default_factory=list)
    eval_report: str | None = None  # Repo-relative doc path or report ID
    public_links: list[PublicReference] = Field(default_factory=list)
    notes: str = ""             # Concise operational note (max 300 chars)

class TierPreset(BaseModel):
    tier_gib: GpuTierGiB
    label: str
    recommended_model: str      # Must match an entry in CatalogFile.models with status != "retired"
    recommended_num_ctx: int    # >= 2048, must fit tier_gib with default co-resident models
    notes: str = ""

class CatalogFile(BaseModel):
    schema_version: Literal[1]
    generated_from: dict[str, str]  # source_repo, kv_cache_type, generated_at
    presets: list[TierPreset]       # Must contain exactly tiers {16, 32, 96}
    models: list[CatalogModelEntry] # Unique normalized names; non-empty
```

**Cross-field schema invariants** (enforced by `@model_validator` on `CatalogFile` and tested on every `make check` in `1k-T01`):
1. `presets` contains exactly one entry for each of `96`, `32`, and `16` GiB.
2. Every preset's `recommended_model` exists in `models`, has `status != "retired"`, includes `preset.tier_gib` in `recommended_for_tiers`, and passes `estimate_model_fit(entry, num_ctx=preset.recommended_num_ctx, gpu_budget_gib=preset.tier_gib, embed_gib=0.35, transcriber_gib=1.50).fit_status == "fits"`.
3. Every `models[].name` is unique (after Ollama `:latest` normalization).
4. Every `public_links[].url` passes `http(s)` URL validation (`S4`).

### 4.2 Initial Curated Catalog Contents (from `~/source/2604`, 2026-12-05)
Excludes embedding models (`nomic-embed-text`, `qwen3-embedding`), OCR-only models (`deepseek-ocr`, `glm-ocr`), translation-only models (`translategemma`), and base non-instruct models (`qwen2.5-coder:1.5b-base`).

#### Tier Presets (`FR-MOD-06`)
| Tier (`tier_gib`) | Label | `recommended_model` | `recommended_num_ctx` | Est. Total @ 8K (with embed+whisper) | Notes |
| :---: | :--- | :--- | :---: | :---: | :--- |
| **`96`** | `96 GiB (128 GB APU / workstation)` | `qwen3.5:35b-a3b-q8_0` | `8192` | `39.79 GiB` (`fits`) | Production-vetted MoE (`X-L0`: 7.9 s p50, 0 retries; kept until `1l` blind A/B decides vs `qwen4:35b-a3b`). |
| **`32`** | `32 GiB (64 GB APU / 32 GB dGPU)` | `qwen3.6:35b` | `8192` | `25.41 GiB` (`fits`) | Primary 32 GiB Q4 MoE candidate; pending `1l` bake-off confirmation. |
| **`16`** | `16 GiB (16 GB dGPU)` | `qwen3.5:9b` | `8192` | `10.15 GiB` (`fits`) | Primary 16 GiB candidate; leaves comfortable headroom even with co-resident whisper. |

#### Initial Curated Chat Models (20 Entries)
| Model | Family | `size_gib` | `kv_mib_per_1k` (q8_0) | `trained_ctx` | `runtimes` | `thinking_mode` | `status` | `recommended_for_tiers` | `eval_report` |
| :--- | :--- | :---: | :---: | :---: | :--- | :--- | :--- | :---: | :--- |
| `qwen3.5:35b-a3b-q8_0` | `qwen3.5` | `35.21` | `11` | `262144` | `ollama, llamacpp` | `think_false` | `vetted` | `[96]` | `docs/investigations/2026-12-05-llm-model-selection-and-evaluation.md#81-x-l0-results-2026-12-05-qwen3535b-a3b-q8_0-vs-qwen435b-a3b` |
| `qwen4:35b-a3b` | `qwen4` | `34.44` | `12` | `1048576` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `docs/investigations/2026-12-05-llm-model-selection-and-evaluation.md#81-x-l0-results-2026-12-05-qwen3535b-a3b-q8_0-vs-qwen435b-a3b` |
| `qwen3.5:122b` | `qwen3.5` | `75.78` | `13` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `qwen3-coder-next:q4_K_M` | `qwen3` | `48.19` | `13` | `262144` | `ollama, llamacpp` | `none` | `experimental` | `[]` | `null` |
| `glm-4.5-air:106b` | `glm4` | `67.96` | `100` | `131072` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `qwen3.6:35b` | `qwen3.6` | `21.07` | `11` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[32]` | `null` |
| `gemma4:26b` | `gemma4` | `17.44` | `13` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `qwen3.8:27b-mtp-q4_K_M` | `qwen3.8` | `16.52` | `34` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `flint:40b` | `flint` | `21.29` | `15` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `inkling-2-mini:latest` | `inkling` | `17.02` | `9` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `mistral-small:24b` | `mistral` | `13.35` | `85` | `32768` | `ollama, llamacpp` | `none` | `experimental` | `[]` | `null` |
| `glm-4.7-flash:latest` | `glm4` | `17.71` | `28` | `202752` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `qwen3.5:9b` | `qwen3.5` | `6.10` | `17` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[16]` | `null` |
| `gemma4:12b` | `gemma4` | `7.47` | `12` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `mimo-v2.6:9b` | `mimo` | `6.10` | `17` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `ornith-1.5:9b` | `ornith` | `6.24` | `17` | `262144` | `ollama, llamacpp` | `think_false` | `experimental` | `[]` | `null` |
| `gpt-oss:20b` | `gpt-oss` | `12.85` | `13` | `131072` | `ollama, llamacpp` | `think_low` | `experimental` | `[]` | `null` |
| `mistral-nemo:12b` | `mistral` | `6.59` | `85` | `131072` | `ollama, llamacpp` | `none` | `experimental` | `[]` | `null` |
| `phi4-mini:latest` | `phi4` | `2.32` | `68` | `131072` | `ollama, llamacpp` | `none` | `experimental` | `[]` | `null` |
| `llama3.2:3b` | `llama3` | `1.88` | `60` | `131072` | `ollama, llamacpp` | `none` | `experimental` | `[]` | `null` |

*(Public informational links on `qwen3.5:35b-a3b-q8_0` and `qwen4:35b-a3b` link to Vectara Hallucination Leaderboard and Artificial Analysis coverage per investigation §5.1, strictly marked informational.)*

### 4.3 Generator Script (`scripts/sync_model_catalog.py`)
- **CLI**: `uv run --directory backend python ../scripts/sync_model_catalog.py [--source-dir ~/source/2604] [--catalog backend/src/smartrss/llm/catalog.yaml] [--check]`
- **Behavior**:
  1. Reads `<source-dir>/model_meta.json` and `<source-dir>/model_tiers.tsv` plus the existing `catalog.yaml` (for hand-curated fields and curated model list; `--add <model>` appends a new `2604` model with `status: experimental`).
  2. Recomputes `size_gib = round(meta["bytes"] / 2**30, 2)` and `kv_mib_per_1k` via the ported pure `compute_kv_mib_per_1k_from_gguf(arch, kv_dict, elem_bytes=34/32)` function in `smartrss/domain/llm_catalog.py` (which also handles unvetted `/api/show` `model_info` at runtime!).
  3. **Loud failure rules (`FR-MOD-01`)**: exits non-zero with an itemized error list if ANY catalog entry:
     - is missing from `model_meta.json` or `model_tiers.tsv`;
     - has missing/non-positive `bytes` (`size_gib <= 0`);
     - has missing attention metadata (`block_count`, `head_count`, or computed `kv_mib_per_1k <= 0`);
     - has missing or invalid `trained_ctx < 2048`;
     - differs from `model_tiers.tsv`'s `size_gib` by `> 0.2 GiB` or `kv_mib_per_1k` by `> max(2.0, 5%)` (catching formula drift against `2604`!).
  4. Validates the resulting document against `CatalogFile` Pydantic schema.
  5. With `--check`: exits `0` if valid and in sync, non-zero otherwise (no disk write). Without `--check`: writes `catalog.yaml` atomically (`tmp` + `os.replace`).

---

## 5. Runtime Discovery, Alias Matching & GPU Fit Engine (`FR-MOD-02`)

### 5.1 Pure Fit Formula (`smartrss/domain/llm_catalog.py`)
Zero I/O, zero DB access, covered by `>= 90%` branch+line gate:

```python
COMPUTE_OVERHEAD_BASE_GIB = 0.50
COMPUTE_OVERHEAD_WEIGHT_FRAC = 0.02
SYSTEM_HEADROOM_GIB = 1.50
DEFAULT_EMBED_GIB = 0.35          # nomic-embed-text:latest (0.26 GiB weights + runtime overhead)
DEFAULT_UNKNOWN_KV_MIB_PER_1K = 64.0  # conservative dense q8_0 fallback when /api/show lacks KV headers
KV_F16_OVER_Q8_SCALE = 2.0 / (34.0 / 32.0)  # 1.8823529...
TIGHT_MARGIN_FLOOR_GIB = 2.0
TIGHT_MARGIN_BUDGET_FRAC = 0.05   # max(2.0 GiB, 5% of GPU budget)
MIN_NUM_CTX = 2048

FitStatus = Literal["fits", "tight", "does_not_fit", "unknown"]

@dataclass(frozen=True, slots=True)
class FitBreakdown:
    weights_gib: float
    kv_gib: float
    compute_overhead_gib: float
    embed_gib: float
    transcriber_gib: float
    headroom_gib: float

@dataclass(frozen=True, slots=True)
class ModelFitEstimate:
    estimated_memory_gib: float
    gpu_budget_gib: float | None
    margin_gib: float | None
    fit_status: FitStatus
    max_fitting_num_ctx: int | None      # None when gpu_budget_gib is None; 0 when weights alone don't fit
    effective_max_num_ctx: int           # min(LLM_MAX_NUM_CTX, trained_ctx, server_n_ctx?, max_fitting_num_ctx?)
    limiting_factor: Literal["env_ceiling", "trained_ctx", "server_n_ctx", "gpu_fit"]
    breakdown: FitBreakdown
```

**Exact calculations**:
1. `kv_scale = 1.0 if kv_cache_type == "q8_0" else KV_F16_OVER_Q8_SCALE`
2. `kv_gib = (kv_mib_per_1k * kv_scale * (num_ctx / 1024.0)) / 1024.0`
3. `compute_overhead_gib = COMPUTE_OVERHEAD_BASE_GIB + COMPUTE_OVERHEAD_WEIGHT_FRAC * size_gib`
4. `fixed_gib = size_gib + compute_overhead_gib + embed_gib + transcriber_gib + SYSTEM_HEADROOM_GIB`
5. `estimated_memory_gib = round(fixed_gib + kv_gib, 2)`
6. If `gpu_budget_gib is None`:
   - `fit_status = "unknown"`, `margin_gib = None`, `max_fitting_num_ctx = None`.
7. Else:
   - `margin_gib = round(gpu_budget_gib - estimated_memory_gib, 2)`
   - `tight_threshold = max(TIGHT_MARGIN_FLOOR_GIB, TIGHT_MARGIN_BUDGET_FRAC * gpu_budget_gib)`
   - `fit_status`: `"fits"` if `margin_gib >= tight_threshold`, `"tight"` if `0.0 <= margin_gib < tight_threshold`, else `"does_not_fit"`.
   - `avail_kv_gib = gpu_budget_gib - fixed_gib`:
     - If `avail_kv_gib <= 0`: `max_fitting_num_ctx = 0`.
     - Else: `raw = int((avail_kv_gib * 1024.0 / (kv_mib_per_1k * kv_scale)) * 1024)`; floor to multiple of `1024`; if `< MIN_NUM_CTX`, clamp to `0`; else cap at `trained_ctx`.
8. `effective_max_num_ctx`: minimum across `(max_num_ctx_ceiling, trained_ctx, server_n_ctx if present, max_fitting_num_ctx if gpu_budget_gib is not None)` (reporting the binding `limiting_factor`!).

### 5.2 Co-Resident Model Accounting (`FR-MOD-02`)
Pure helper `compute_coresident_vram_gib(env_settings, app_settings, installed_embed_size_gib=None) -> tuple[float, float]`:
- **Host equivalence**: `_normalize_local_host(url)` maps `127.0.0.1`, `localhost`, `::1`, `host.docker.internal`, and `172.17.0.1` to a shared sentinel `"__local_host__"`; any other hostname compares case-insensitively.
- **`embed_gib`**:
  - `0.0` if `not env_settings.embed_configured` or `app_settings.clustering_enabled is False` or `_normalize_local_host(effective_embed_base_url) != _normalize_local_host(llm_base_url)`.
  - Else if `installed_embed_size_gib` was seen in Ollama `/api/tags` for `LLM_EMBED_MODEL`: `round(installed_embed_size_gib + 0.10, 2)`.
  - Else lookup table (`nomic-embed-text` → `0.35`, `qwen3-embedding:8b` → `7.65`, fallback `0.50`).
- **`transcriber_gib`**:
  - `0.0` if `not env_settings.transcriber_configured` or `app_settings.audio_enabled is False` or `_normalize_local_host(transcriber_base_url) != _normalize_local_host(llm_base_url)`.
  - Else `env_settings.llm_transcriber_vram_gib` (default `1.50 GiB`, matching `whisper-server` with `ggml-large-v3-turbo-q8_0.bin`).

### 5.3 Runtime Discovery (`LLMAdapter.list_installed_models()`)
Extended in `backend/src/smartrss/llm/adapter.py`:

```python
@dataclass(frozen=True, slots=True)
class InstalledRuntimeModel:
    name: str                        # Exact tag/id returned by runtime
    size_bytes: int | None           # Exact disk/blob size from /api/tags (Ollama) or None (llama.cpp)
    digest: str | None
    parent_model: str | None         # details.parent_model (Ollama)
    family: str | None               # details.family
    parameter_size: str | None
    quantization_level: str | None
    context_length: int | None       # details.context_length or model_info
    capabilities: tuple[str, ...]    # e.g. ("completion", "thinking", "tools") or ("embedding",)
    aliases: tuple[str, ...] = ()    # llama.cpp /v1/models aliases
    kv_mib_per_1k: float | None = None  # Populated via cached /api/show for unvetted Ollama models
    kv_estimated: bool = False
    is_embedding: bool = False
```

- **Ollama path**:
  1. Single `GET /api/tags` (`timeout = 5.0 s`, `MAX_LLM_RESPONSE_BYTES`).
  2. Parses `name`, `size`, `digest`, `details` (`parent_model`, `family`, `parameter_size`, `quantization_level`, `context_length`), and `capabilities`.
  3. Marks `is_embedding = True` when `"embedding"` is in `capabilities` and `"completion"` is not in `capabilities`, OR normalized `name == normalize_ollama_model_tag(cfg.llm_embed_model)`, OR `family` is in `{"nomic-bert", "bert", "bge", "mxbai-embed"}`, OR (`not capabilities` and `"embed"` in `name.lower()`).
  4. For non-embedding models that do NOT match any `catalog.yaml` entry (unvetted), runs up to `MAX_UNVETTED_SHOW_PROBES = 8` on-demand `POST /api/show` requests (cached in `self._show_meta_cache` bounded to `128` entries by `(name, digest)`) to extract `model_info` and compute exact `kv_mib_per_1k` and `trained_ctx` using `compute_kv_mib_per_1k_from_gguf()`; falls back to `DEFAULT_UNKNOWN_KV_MIB_PER_1K = 64.0` with `kv_estimated = True` if `model_info` is missing or the cap is reached.
- **llama.cpp path**:
  1. Reuses `GET /health` + `GET /v1/models` + `GET /props`.
  2. Extracts `id`, `aliases`, `meta.n_ctx` / `default_generation_settings.n_ctx` (`server_n_ctx`), and `meta.n_ctx_train` (if present).
  3. Matches each entry's `id`, basename (stripping directory and `.gguf`), and `aliases` against `catalog.yaml` (handling `H-01-F2` GGUF path IDs cleanly).
- **Catalog alias matching & `-ctx*k` sibling collapsing (`1k-D06`)**:
  - Pure `match_catalog_entry(model_name, parent_model, aliases, catalog) -> tuple[CatalogModelEntry | None, bool]` (returns `(entry, is_variant_alias)`):
    1. Exact normalized match on `model_name` or any entry in `aliases`.
    2. Normalized match on `parent_model`.
    3. Regex strip trailing `-ctx\d+[km]$` (case-insensitive) from `model_name` and match normalized catalog name.
  - When rendering discovery lists (`collapse_ctx_variants=True`, default): if a `-ctx*k` variant maps to catalog entry `E` AND the canonical base tag `E.name` is ALSO installed AND the variant is NOT the currently active effective model, omit the redundant `-ctx*k` duplicate (recording `collapsed_variants_count` in the response for transparency; `--all-variants` in CLI disables collapsing).
  - **Ordering**:
    1. Installed catalog models matching `recommended_for_tiers` for the host's GPU tier.
    2. Remaining installed catalog models sorted by status rank (`vetted` → `experimental` → `retired`) then `name ASC`.
    3. Installed `unvetted` chat models sorted by `name ASC`.
    4. *(Only when `include_catalog=true`)* Non-installed catalog models (`installed=False`, non-selectable) sorted by tier recommendation → status rank → `name ASC`.

---

## 6. Two-Level Model & Context Settings, Precedence, Audit & Rollback (`FR-MOD-03`, `NFR-SEC-06`)

### 6.1 Level 1 — Infrastructure & Hard Ceilings (`.env` / `Settings` Only)
Added to `backend/src/smartrss/config.py`, `.env.example`, and `docker-compose.yml` (`api` & `worker` services):

| Env Variable | Type & Default | Valid Range | Purpose |
| :--- | :--- | :--- | :--- |
| `LLM_GPU_BUDGET_GIB` | `float \| None = None` | `4.0..512.0` (when set) | Host GPU memory budget in GiB for fit checks (`make setup` auto-populates on fresh install). |
| `LLM_MAX_NUM_CTX` | `int = 65536` | `2048..1048576` | Hard Level-1 context ceiling replacing hard-coded `le=65536` on `LLM_NUM_CTX`. |
| `LLM_KV_CACHE_TYPE` | `Literal["q8_0", "f16"] = "q8_0"` | `q8_0 \| f16` | KV cache precision assumed by fit estimates (matches `OLLAMA_KV_CACHE_TYPE`). |
| `LLM_TRANSCRIBER_VRAM_GIB` | `float = 1.5` | `0.0..32.0` | Co-resident `whisper-server` VRAM footprint when sharing the GPU host. |
| `LLM_NUM_CTX` *(updated)* | `int = 8192` | `2048..LLM_MAX_NUM_CTX` | Level-1 default context length (cross-validated `<= llm_max_num_ctx`). |
| `LLM_CHAT_MODEL` *(unchanged)* | `str = "qwen3.5:35b-a3b-q8_0-ctx256k"` | `1..200` chars | Level-1 default chat model when `app_settings.llm_chat_model IS NULL`. |

Unchanged Level-1-only settings: `LLM_RUNTIME`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_EMBED_MODEL`, `LLM_EMBED_RUNTIME`, `LLM_EMBED_BASE_URL`, `LLM_EMBED_API_KEY`, `LLM_KEEP_ALIVE`, `LLM_TIMEOUT_SECONDS`, `LLM_TEMPERATURE`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_DISABLE_THINKING`.

### 6.2 Level 2 — App Settings & Single Documented Precedence (`smartrss/domain/llm_config.py`)
New **critical pure module** `backend/src/smartrss/domain/llm_config.py` (mirroring `smartrss/domain/audio_config.py`):

**Single Precedence Order (after folding `prompt_configs.model_override` per `1k-D02`)**:
1. **`chat_model`**:
   - If `app_settings.llm_chat_model` is non-null/non-empty → `value = app_settings.llm_chat_model`, `source = "app_setting"`.
   - Else → `value = env_settings.llm_chat_model`, `source = "env"` (if `LLM_CHAT_MODEL` set in env) or `"default"`.
2. **`num_ctx`**:
   - Start with `requested = app_settings.llm_num_ctx` (`source = "app_setting"`) if non-null, else `env_settings.llm_num_ctx` (`"env"` or `"default"`).
   - Apply runtime ceilings in deterministic order (matching `1i-D09` lowered-ceiling safety):
     1. If `requested > env_settings.llm_max_num_ctx` → clamp to `llm_max_num_ctx`, `source = "env_ceiling"`, emit warning.
     2. If `model_trained_ctx is not None` and `effective > model_trained_ctx` → clamp to `model_trained_ctx`, `source = "model_limit"`, emit warning.
     3. If `server_n_ctx is not None` and `effective > server_n_ctx` → clamp to `server_n_ctx`, `source = "server_limit"`, emit warning.
   - **Write-time vs runtime rule (`1i-D09`)**: Write paths (`PATCH /api/v1/llm/config`, `POST /api/v1/llm/config/revert`, `smartrss llm config set|revert`) **ALWAYS reject** values violating any ceiling (`422`, never silently clamp). Runtime clamping ONLY guards against an operator later lowering `LLM_MAX_NUM_CTX` in `.env` or restarting `llama-server` with a smaller `-c` than an already-stored DB row, and always surfaces a warning in Health & Model card.
3. **`thinking_mode`**:
   - If `not env_settings.llm_disable_thinking` → `"none"` (respects operator opt-out `LLM_DISABLE_THINKING=false`).
   - Else if effective `chat_model` matches a `catalog.yaml` entry → use `entry.thinking_mode`.
   - Else (unvetted model) → `"think_false"` on Ollama / `"chat_template_kwargs"` on llama.cpp with automatic body-matched HTTP 400 fallback cached per model (`L4`).

### 6.3 Database Schema & Reversible Migration `0011_milestone_1k_model_settings.py`
1. **`app_settings` (2 additive nullable columns, synced via `APP_SETTINGS_SYNCED_COLUMNS`)**:
   - `llm_chat_model TEXT NULL DEFAULT NULL`
   - `llm_num_ctx INTEGER NULL DEFAULT NULL` with `CHECK (llm_num_ctx IS NULL OR llm_num_ctx >= 2048)`
2. **`item_enrichments` (1 additive nullable provenance column)**:
   - `num_ctx INTEGER NULL DEFAULT NULL` (records exact `effective_num_ctx` used for each enrichment row, alongside `model_name`).
3. **New durable table `llm_config_audit`** *(added to `DRILL_TABLES` in `scripts/restore-drill.sh`, `T9`)*:
   ```sql
   CREATE TABLE llm_config_audit (
       id                        UUID PRIMARY KEY,
       created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
       actor_type                TEXT NOT NULL CHECK (actor_type IN ('api', 'cli', 'migration')),
       device_id                 UUID NULL REFERENCES devices(id) ON DELETE SET NULL,
       action                    TEXT NOT NULL CHECK (action IN ('set', 'revert', 'migrated_prompt_override')),
       prev_chat_model           TEXT NULL,
       new_chat_model            TEXT NULL,
       prev_num_ctx              INTEGER NULL,
       new_num_ctx               INTEGER NULL,
       prev_effective_chat_model TEXT NOT NULL,
       new_effective_chat_model  TEXT NOT NULL,
       prev_effective_num_ctx    INTEGER NOT NULL,
       new_effective_num_ctx     INTEGER NOT NULL,
       fit_status                TEXT NULL CHECK (fit_status IS NULL OR fit_status IN ('fits', 'tight', 'does_not_fit', 'unknown')),
       estimated_memory_gib      DOUBLE PRECISION NULL,
       gpu_budget_gib            DOUBLE PRECISION NULL,
       reverted_from_audit_id    UUID NULL REFERENCES llm_config_audit(id) ON DELETE SET NULL,
       notes                     TEXT NOT NULL DEFAULT ''
   );
   CREATE INDEX ix_llm_config_audit_created_at ON llm_config_audit (created_at DESC, id DESC);
   ```
4. **Data migration inside `0011` `upgrade()` (`1k-D02`)**:
   - Checks active `prompt_configs` rows for `name IN ('enrichment_system', 'enrichment_user')` with non-empty `model_override`.
   - If found (preferring `enrichment_system` over `enrichment_user`, matching `1d` precedence): sets `app_settings.llm_chat_model = <override>`, inserts one `llm_config_audit` row (`actor_type = 'migration'`, `action = 'migrated_prompt_override'`), and clears `model_override = NULL` on those active rows (leaving historical inactive versions untouched).
5. **Reversible `downgrade()`**:
   - Drops `llm_config_audit`, drops `item_enrichments.num_ctx`, drops `app_settings.llm_num_ctx` and `app_settings.llm_chat_model`.
6. **Lock hierarchy (`C10`)**:
   - `llm_config_audit` is only ever inserted inside the same short transaction as `app_settings FOR UPDATE` (immediately before `sync_state FOR UPDATE`): `app_settings` → `llm_config_audit` → `sync_state`. Zero interaction with `items`/`jobs` locks!

### 6.4 Shared Transactional Config Service (`smartrss/llm/config_service.py`)
New **critical module** (`>= 90%` coverage gate) shared by REST API routes AND `smartrss llm config set|revert` CLI so both enforce identical validation, fit checks, audit writes, and sync events:

1. **`apply_llm_config_change(session, llm_adapter, env_settings, *, chat_model, set_chat_model, num_ctx, set_num_ctx, confirm_tight, actor_type, device_id, notes)`**:
   - **Phase 1 (no DB write lock held, `C1`/`C6`)**:
     - Read current `app_settings` snapshot (read-only) and rollback/close read tx before network I/O.
     - Compute target raw `(target_chat_model, target_num_ctx)` and target effective `(eff_model, eff_num_ctx_raw)`.
     - Call `await llm_adapter.list_installed_models(force=True)` (live runtime verification; raises `LLMConfigRuntimeUnavailableError` → `503` if runtime is unconfigured or unreachable).
     - Verify `eff_model` is in the runtime's installed non-embedding chat models (exact match, normalized Ollama tag match, or llama.cpp alias/single-model match — rejecting non-installed names, embedding models, and arbitrary paths with `LLMConfigValidationError` → `422`).
     - Validate `eff_num_ctx_raw >= 2048` and `<= env_settings.llm_max_num_ctx` (reject naming `LLM_MAX_NUM_CTX`), `<= model.trained_ctx` (reject naming `trained_ctx`), and on llama.cpp `<= server_n_ctx` (reject naming `server_n_ctx`).
     - Compute `fit = estimate_model_fit(...)`:
       - If `fit.fit_status == "does_not_fit"` → reject `422` naming `estimated_memory_gib`, `gpu_budget_gib`, and `max_fitting_num_ctx`.
       - If `fit.fit_status in ("tight", "unknown")` and `not confirm_tight` → raise `LLMConfigConfirmationRequiredError` → `409` with full breakdown.
   - **Phase 2 (short atomic DB transaction)**:
     - `SELECT ... FROM app_settings WHERE id = 1 FOR UPDATE`.
     - If `(row.llm_chat_model, row.llm_num_ctx) == (target_chat_model, target_num_ctx)`: return `changed=False` (no-op, zero duplicate audit rows or sync events).
     - Update `row.llm_chat_model`, `row.llm_num_ctx`, `row.updated_at = db_now`.
     - Insert `LlmConfigAudit(action="set", ...)`.
     - Record `SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")` (`D2`).
     - Commit.
   - **Phase 3 (post-commit, `C6`)**:
     - Call `llm_adapter.invalidate_health_cache()` so the next `/api/v1/system/health` immediately reflects the new model/context.
2. **`revert_llm_config_change(session, llm_adapter, env_settings, *, confirm_tight, actor_type, device_id)`**:
   - Reads the latest `llm_config_audit` row (`ORDER BY created_at DESC, id DESC LIMIT 1`); if none → `LLMConfigRevertNotFoundError` (`404`).
   - Invokes the exact same live-probe + ceiling + fit validation against `(latest.prev_chat_model, latest.prev_num_ctx)`.
   - Inside `app_settings FOR UPDATE`: verifies `latest.id` is still the latest audit row (concurrency guard: raises `409` if another change raced between read and write!), applies `(prev_chat_model, prev_num_ctx)`, inserts new `LlmConfigAudit(action="revert", reverted_from_audit_id=latest.id, ...)`, records `app_settings` sync upsert, commits, and invalidates health cache.

---

## 7. Context-Scaled Prompt Budgets (`FR-MOD-04`)

Added to critical module `backend/src/smartrss/llm/prompts.py`:

```python
MAX_ARTICLE_CONTENT_TOKENS_CAP = 32000
MAX_RESEARCH_TOKENS_CAP = 16000
MAX_CALIBRATION_BUDGET_TOKENS_CAP = 2100
MAX_CALIBRATION_EXAMPLES_CAP = 18
MAX_DIGEST_BATCH_SIZE_CAP = 36
MAX_DIGEST_TRANSCRIPT_BATCH_SIZE_CAP = 16
MAX_DIGEST_OUTPUT_TOKENS_CAP = 6144

@dataclass(frozen=True, slots=True)
class PromptTokenBudgets:
    effective_num_ctx: int
    max_article_content_tokens: int
    max_research_tokens: int
    calibration_budget_tokens: int
    calibration_max_examples: int
    digest_batch_size: int
    digest_transcript_batch_size: int
    digest_max_output_tokens: int

def compute_context_scaled_budgets(
    effective_num_ctx: int,
    *,
    base_calibration_max_examples: int = 6,
    base_max_output_tokens: int = 1024,
) -> PromptTokenBudgets:
    scale = max(1.0, effective_num_ctx / 8192.0)
    gentle = 1.0 + 0.5 * (scale - 1.0)
    ex_scale = 1.0 + 0.25 * (scale - 1.0)

    max_article = min(MAX_ARTICLE_CONTENT_TOKENS_CAP, int(MAX_ARTICLE_CONTENT_TOKENS * scale))
    max_research = min(MAX_RESEARCH_TOKENS_CAP, int(MAX_RESEARCH_TOKENS * scale))
    calib_budget = min(MAX_CALIBRATION_BUDGET_TOKENS_CAP, int(CALIBRATION_BUDGET_TOKENS * gentle))
    calib_max_ex = (
        0
        if base_calibration_max_examples <= 0
        else min(MAX_CALIBRATION_EXAMPLES_CAP, int(base_calibration_max_examples * ex_scale))
    )
    digest_batch = min(MAX_DIGEST_BATCH_SIZE_CAP, int(DIGEST_LLM_BATCH_SIZE * gentle))
    digest_tr_batch = min(
        MAX_DIGEST_TRANSCRIPT_BATCH_SIZE_CAP,
        int(DIGEST_TRANSCRIPT_LLM_BATCH_SIZE * gentle),
    )
    raw_digest_out = max(base_max_output_tokens, int(2048 * (digest_batch / 12.0)), 2048)
    digest_max_out = min(
        MAX_DIGEST_OUTPUT_TOKENS_CAP,
        raw_digest_out,
        max(256, effective_num_ctx // 2),
    )
    return PromptTokenBudgets(
        effective_num_ctx=effective_num_ctx,
        max_article_content_tokens=max_article,
        max_research_tokens=max_research,
        calibration_budget_tokens=calib_budget,
        calibration_max_examples=calib_max_ex,
        digest_batch_size=digest_batch,
        digest_transcript_batch_size=digest_tr_batch,
        digest_max_output_tokens=digest_max_out,
    )
```

### Budget Scaling Table (Pinned Regression Invariants)
| `effective_num_ctx` | `max_article_content_tokens` | `max_research_tokens` | `calibration_budget_tokens` | `calibration_max_examples` (base=6) | `digest_batch_size` | `digest_transcript_batch_size` | `digest_max_output_tokens` |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`4,096`** | `3,800` *(shrunk by `remaining`)* | `2,400` *(shrunk by `remaining`)* | `700` | `6` | `12` | `4` | `2,048` |
| **`8,192` (floor, exact `1g`/`1h`/`1i` parity)** | **`3,800`** | **`2,400`** | **`700`** | **`6`** | **`12`** | **`4`** | **`2,048`** |
| **`16,384`** | `7,600` | `4,800` | `1,050` | `7` | `18` | `6` | `3,072` |
| **`32,768`** | `15,200` | `9,600` | `1,750` | `10` | `30` | `10` | `5,120` |
| **`65,536`** | `30,400` | `16,000` | `2,100` | `16` | `36` | `16` | `6,144` |
| **`131,072+`** | `32,000` *(cap)* | `16,000` *(cap)* | `2,100` *(cap)* | `18` *(cap)* | `36` *(cap)* | `16` *(cap)* | `6,144` *(cap)* |

**Integration points**:
- `build_enrichment_prompt()` calls `compute_context_scaled_budgets(effective_num_ctx)` internally instead of reading fixed `MAX_ARTICLE_CONTENT_TOKENS`, `MAX_RESEARCH_TOKENS`, and `CALIBRATION_BUDGET_TOKENS` constants directly.
- `build_digest_entry_research_prompt()` uses `budgets.max_research_tokens`.
- `enrich_item.py` uses `budgets.calibration_max_examples` (when `calibration_enabled` is true), `budgets.digest_batch_size`, `budgets.digest_transcript_batch_size`, and `budgets.digest_max_output_tokens`.
- `enrich_digest_entry.py` (`ground_digest_transcript`) uses `budgets.digest_transcript_batch_size` and `budgets.digest_max_output_tokens`.
- `eval_runner.py` uses the exact same `compute_context_scaled_budgets()` so evaluation and production stay identical (`Q-G`).
- `Y-10` overflow recovery (`compute_overflow_retry_article_budget`, `compute_overflow_retry_research_budget`, digest recursive split-on-overflow) receives the job's `eff_cfg.num_ctx` and continues shrinking gracefully from the scaled budget.

---

## 8. Worker, `LLMAdapter` & Circuit Breaker Integration (`FR-MOD-03`, `L7`, `C1`)

### 8.1 Per-Call `num_ctx` & Per-Model Thinking Handling on `LLMAdapter`
- Extend `LLMAdapter` methods (`_build_chat_payload`, `_single_chat_turn`, `_verify_attempt0_prompt_tokens`, `enrich`, `score_digest_entries`, `synthesize_digest_entry_research`, `confirm_same_story`) to accept optional `num_ctx: int | None = None` and `thinking_mode: ThinkingMode | None = None`:
  - Effective request `num_ctx = min(num_ctx or self._settings.llm_num_ctx, self._server_n_ctx)` when `self._server_n_ctx` is known, else `num_ctx or self._settings.llm_num_ctx`.
  - On Ollama, `"options": {"num_ctx": eff_num_ctx, ...}` sends the job's exact `eff_num_ctx`.
  - Truncation guard `_verify_attempt0_prompt_tokens` checks `eff_num_ctx - eff_max_output` (using the job's `eff_num_ctx`, not stale `self._settings.llm_num_ctx`!).
  - Thinking parameter dispatch (`_resolve_think_payload(model, thinking_mode)`):
    - If `not self._settings.llm_disable_thinking` or `model` is in `self._think_unsupported_models` (bounded LRU dict max `64`, `L4`) → omit thinking parameter.
    - Else based on `thinking_mode`:
      - `"think_false"`: Ollama `"think": False`; llama.cpp `"chat_template_kwargs": {"enable_thinking": False}`.
      - `"think_low"`: Ollama `"think": "low"`; llama.cpp omit (rely on `<think>` stripping).
      - `"chat_template_kwargs"`: Ollama omit; llama.cpp `"chat_template_kwargs": {"enable_thinking": False}`.
      - `"none"` | `"always_on"`: omit on both runtimes.
    - Body-matched HTTP 400 fallback (`W-18`) marks ONLY `self._think_unsupported_models[model] = True` (never poisoning other models!).
- Extend `LLMAdapter.check_llm_health(force=False, model=None, num_ctx=None)`:
  - Compares `server_n_ctx < eff_num_ctx` (using the resolved effective `num_ctx`, not `self._settings.llm_num_ctx`).
  - Cache key includes `(effective_model, eff_num_ctx)`.
  - Expose `invalidate_health_cache()` to clear cached health & tags immediately after a Settings change.

### 8.2 Snapshot-Per-Job Execution & Immediate Breaker Recovery
- `worker/llm_slot.py`:
  - `load_effective_llm_config(session, cfg, *, server_n_ctx=None) -> EffectiveLLMConfig` loads `AppSettings` (id=1) and calls `resolve_effective_llm_config()`.
  - Before claiming/probing in each `llm_slot` iteration (daemon & `run-once`), resolves `(eff_cfg.chat_model, eff_cfg.num_ctx)`.
  - If `last_seen_llm_config is not None and last_seen_llm_config != (eff_cfg.chat_model, eff_cfg.num_ctx)`:
    - Logs `llm_config_changed_detected`, updates `last_seen_llm_config`, resets `llm_breaker.next_probe_mono = 0.0`, clears `llm_breaker.last_client_error_sig`, and calls `llm_adapter.invalidate_health_cache()` so recovery is immediate (`1k-D08`, `L7`).
  - Every LLM worker stage (`enrich_item`, `enrich_digest_entry`, `ground_digest_transcript`, `cluster_item` borderline confirmation) snapshots `eff_cfg` inside its Step 2 DB read transaction and passes `(eff_cfg.chat_model, eff_cfg.num_ctx, eff_cfg.thinking_mode)` to all `LLMAdapter` calls for that job:
    - **In-flight job isolation (`FR-MOD-03`)**: A Settings change while a job is running does NOT alter that job's retries or digest batches; the job finishes cleanly on the model/context it started with and records that exact `(model_name, num_ctx)` on `item_enrichments`.
    - **Immediate pickup**: The very next claimed job reads the updated `app_settings` row and runs on the new model/context with zero restart.
  - Pause unload (`api/routes/settings.py` & `cli.py`): When `llm_paused` flips `False → True`, unloads the current effective `chat_model` (from `app_settings.llm_chat_model` or `cfg.llm_chat_model`), replacing the old `PromptConfig.model_override` query.

---

## 9. REST API, Sync Wire Contract, CLI & `make setup` Presets

### 9.1 REST API Endpoints (`backend/src/smartrss/api/routes/llm.py`, Online-Only, Paired Auth)

| Method & Path | Purpose | Responses & Error Codes |
| :--- | :--- | :--- |
| **`GET /api/v1/llm/models`** | List installed chat models (catalog first, then `unvetted`, optional `?include_catalog=true`, `?num_ctx=<int>`, `?refresh=false`) with GPU fit estimates, effective config, and tier preset. | `200 LLMModelsResponse` (degrades gracefully with `runtime_status="unreachable"` if runtime offline; never `500`). |
| **`GET /api/v1/llm/config`** | Return effective Level-1 + Level-2 LLM config with provenance, active context-scaled prompt budgets, `can_revert` / `revert_target`, and recent `llm_config_audit` entries (`?audit_limit=20`). | `200 LLMConfigResponse`. |
| **`PATCH /api/v1/llm/config`** | Update Level-2 `chat_model` and/or `num_ctx` (`null` resets field to Level-1 env default). Body: `{chat_model?, num_ctx?, confirm_tight?: bool, notes?: str}`. | `200 LLMConfigUpdateResponse`; `409 confirmation_required` (`tight` or `unknown` GPU budget without `confirm_tight=true`); `422` (uninstalled, embedding model, `does_not_fit`, above ceiling, `< 2048`); `503` (runtime unconfigured/unreachable). |
| **`POST /api/v1/llm/config/revert`** | One-action rollback to `(prev_chat_model, prev_num_ctx)` from latest `llm_config_audit` row, re-validated live. Body: `{confirm_tight?: bool}`. | `200 LLMConfigUpdateResponse`; `404` (no prior audit row); `409` (`tight` confirmation required or concurrent config change); `422` (previous model uninstalled / no longer fits / breaks lowered ceiling); `503` (runtime unreachable). |
| **`GET /api/v1/llm/re-enrich-estimate`** | Return eligible unread count & estimated duration (`?feed_id=<uuid>`, `?limit=200`, `?only_stale_model=true`) using 7-day p50 `stage_metrics` (`enrich_item`, fallback `12.0 s`/item). | `200 ReEnrichEstimateResponse` (`404` if unknown `feed_id`). |
| **`POST /api/v1/llm/re-enrich-unread`** | Explicitly enqueue priority-90 backfill re-enrichment for unread items (one feed or all active feeds, `limit` `1..500`, `only_stale_model=true` default). Reuses `1g` dedupe/chunking (`D1`). | `200 ReEnrichBulkResponse {eligible_count, enqueued_count, already_active_count, estimated_seconds}`. |

**Updated existing endpoints**:
- **`GET /api/v1/system/health`** (`LLMHealthResponse`): adds additive fields `effective_num_ctx: int`, `chat_model_source: ConfigSource`, `num_ctx_source: ConfigSource`, `gpu_budget_gib: float | None`, `gpu_budget_source: Literal["env", "detected", "unconfigured"]`, `fit_status: FitStatus`, `estimated_memory_gib: float | None`, `effective_llm_config: list[EffectiveLLMConfigEntryDTO]`.
- **`GET /api/v1/settings`** (`AppSettingsResponse`): includes `llm_chat_model: str | None`, `llm_num_ctx: int | None` (read-only here; edited via `PATCH /api/v1/llm/config`).
- **`PUT /api/v1/prompts/{name}`**: rejects non-null `model_override` with `422` (`1k-D02`).

### 9.2 Sync Wire Contract (`ADR 0004`, `ADR 0005`)
- Add `llm_chat_model: str | None = None` and `llm_num_ctx: int | None = None` to `SyncAppSettingsDTO` and `APP_SETTINGS_SYNCED_COLUMNS` (`smartrss/db/sync_log.py`) so detached clients display the last-synced model & context read-only in Settings (`FR-MOD-03`).
- `llm_config_audit` is server-only (online inspection in Settings → Model card), never synced to IndexedDB.
- No Dexie schema bump required (`app_settings` stores the JSON object directly; `DEFAULT_APP_SETTINGS` adds `llm_chat_model: null, llm_num_ctx: null`).

### 9.3 CLI Commands (`backend/src/smartrss/cli.py`)
Extending the existing `smartrss llm` command group (`health`, `backfill`):
1. **`smartrss llm models [--suggest] [--num-ctx <int>] [--gpu-budget <float>] [--all-catalog] [--all-variants] [--json]`**:
   - Prints table of installed chat models (catalog first, then `unvetted`) with `Status`, `Weights`, `KV/1K`, `Est. Mem`, `Fit`, `Max Ctx`, and active marker (`*`).
   - With `--suggest`: detects GPU budget (`--gpu-budget` → `LLM_GPU_BUDGET_GIB` → host GPU probe `nvidia-smi`/`amd-smi`/`rocm-smi`/`/sys/class/drm`), selects the highest preset tier `<= budget` (`96`, `32`, or `16`), and prints the recommended model, `num_ctx`, installed status, and host pull command if missing.
2. **`smartrss llm config get [--json]`**:
   - Prints Level-1 + Level-2 effective LLM settings with provenance, active context-scaled prompt budgets, and `revert_target`.
3. **`smartrss llm config set [--model <name>] [--num-ctx <int>] [--reset-model] [--reset-num-ctx] [--confirm-tight] [--notes <str>] [--json]`**:
   - Calls `apply_llm_config_change(..., actor_type="cli")`. Exits non-zero with clear reason on `422`/`409`/`503` equivalents.
4. **`smartrss llm config revert [--confirm-tight] [--json]`**:
   - Calls `revert_llm_config_change(..., actor_type="cli")`. Exits non-zero if no previous audit entry or validation fails.
5. **`smartrss llm health [--json]`**:
   - Updated to print `effective_num_ctx`, provenance (`chat_model_source`, `num_ctx_source`), `gpu_budget_gib`, and `fit_status`.

### 9.4 `make setup` / `scripts/setup-server.sh` Tier Preset Integration (`FR-MOD-06`, `NFR-OPS-02`)
- Add stdlib-only host GPU detector `detect_host_gpu_gib()` and stdlib preset reader `load_catalog_presets_stdlib(catalog_path)` in `scripts/_render_env.py`:
  - Probe order (exact parity with `~/source/2604/query_gpu.sh`, zero `sudo`): `nvidia-smi` → `amd-smi` → `rocm-smi` → `/sys/class/drm/card*/device/mem_info_vram_total` sysfs (bytes → MiB → GiB).
  - Never fails setup if no GPU tool is found (prints info note and leaves `LLM_GPU_BUDGET_GIB=` blank).
- Add `--gpu-budget-gib <float>` option to `scripts/setup-server.sh` (validated upfront before touching disk/Docker, checked for conflict against preserved `.env` per `G-01`).
- On fresh `.env` generation (only when `.env` does NOT exist):
  - Detects GPU memory (or uses `--gpu-budget-gib`), picks matching tier preset (`96` / `32` / `16` GiB) from `catalog.yaml`.
  - In interactive mode: displays `"Detected ~{gib} GiB GPU -> recommended preset: {model} @ {ctx} ctx (tier {tier} GiB). Use preset? [Y/n]"` (or applies directly under `--non-interactive`).
  - Writes `LLM_GPU_BUDGET_GIB`, `LLM_CHAT_MODEL`, and `LLM_NUM_CTX` into the newly generated mode-`0600` `.env`.
- On re-run with an existing `.env`:
  - Never modifies `.env` (`NFR-OPS-02`); prints the detected GPU tier preset as an informational hint (and warns if `LLM_GPU_BUDGET_GIB` is absent from `.env`).

---

## 10. Frontend UI (`FR-MOD-02`, `FR-MOD-03`, `FR-MOD-05`)

1. **New `frontend/src/components/settings/ModelSettingsPanel.tsx`** mounted in `SettingsDevicesView.tsx` (above `CurationSettingsPanel`, matching `AudioSettingsPanel` styling and `B1`/`B3` detached handling):
   - **Detached mode**: Displays last-synced `appSettings.llm_chat_model` / `appSettings.llm_num_ctx` read-only with `"Connect to home LAN to discover installed models and change model/context settings"`.
   - **Online mode**:
     - Fetches `GET /api/v1/llm/models?include_catalog=true` and `GET /api/v1/llm/config`.
     - **Effective Summary Card**: Shows active `chat_model` + provenance pill (`data-testid="llm-provenance-chat_model"`), active `num_ctx` + provenance pill (`data-testid="llm-provenance-num_ctx"`), GPU budget (`96 GiB (env)` or warning when unconfigured), live context-scaled prompt budgets summary (`Article`, `Research`, `Calibration`, `Digest batch`), and 1-click **"Revert to previous"** button (`data-testid="llm-config-revert-btn"`) showing exact target `(model @ ctx)` when `can_revert` is true.
     - **Tier Preset Suggestion Strip**: Shows recommended preset for the detected/configured GPU tier with 1-click **"Select preset"** (if installed) or copyable host pull hint (`ollama pull <model>`) if not installed.
     - **Installed Chat Models Selector (`data-testid="llm-models-table"`)**: Radio/row selector with catalog entries first (`vetted` / `experimental` / `retired`) and `unvetted` models below; displays weights, KV/1K, estimated total memory (with expandable breakdown), fit badge (`fits` / `tight` / `does not fit` / `unknown`), max fitting `num_ctx`, eval report reference, and informational public links (explicitly badged `"Informational"`). Rows with `fit_status === "does_not_fit"` are disabled.
     - **Context Length Control (`data-testid="llm-num-ctx-input"`)**: Quick buttons (`4K`, `8K`, `16K`, `32K`, `64K`, disabled when `> effective_max_num_ctx`) + numeric input (`2048..effective_max_num_ctx`), live-recomputing fit preview on change (`GET /api/v1/llm/models?num_ctx=...` debounced), plus an explicit `llama.cpp` server `n_ctx` banner when `runtime === "llamacpp"`.
     - **Apply + Tight Confirmation Flow**: Submits `PATCH /api/v1/llm/config`; on `409 confirmation_required`, opens inline confirmation prompt (`data-testid="llm-tight-confirm-panel"`) displaying exact estimated memory vs budget and `"Confirm & Apply"` (`confirm_tight: true`).
     - **Post-Change Optional Re-Enrichment Banner (`FR-MOD-05`, `data-testid="llm-post-change-reenrich"`)**: Appears ONLY after a successful model/context change or revert. Offers scope selector (`All active feeds` or specific feed), displays live estimate from `GET /api/v1/llm/re-enrich-estimate` (`"N unread items (~M min)"`), and explicit **"Re-enrich unread items"** / **"Dismiss"** buttons. Never triggers automatically.
     - **Not Installed (Catalog) & Recent Changes (Audit)**: Collapsible read-only drawers showing non-installed catalog models (with host pull hints, zero pull buttons) and the last 10 `llm_config_audit` entries.
2. **Updated `CurationSettingsPanel.tsx`**:
   - Removes the editable `model_override` input in the Prompt Template editor, displaying a subtle read-only note directing the user to the **Model** card above (`1k-D02`).
3. **Updated `SystemHealthView.tsx` (`llm-health-card`)**:
   - Displays effective `model_name` + provenance pill, effective `num_ctx` + provenance pill, GPU budget + fit status badge (`fits` / `tight` / `does not fit` / `unknown`), and any LLM config warnings (`FR-MOD-03`).

---

## 11. Verification & Test Plan (`T2`, `T3`, `T8`, `T9`)

### 11.1 Critical Modules Added to `scripts/check-critical-coverage.py` (`>= 90%` Branch+Line Gate, `T3`)
- `src/smartrss/domain/llm_catalog.py` — catalog YAML safe loader, Pydantic schema invariants, GGUF KV math, alias matching, fit formula, co-resident VRAM accounting, tier preset resolver
- `src/smartrss/domain/llm_config.py` — effective `(chat_model, num_ctx, thinking_mode)` resolver, provenance builder, Level-1 ceiling enforcement
- `src/smartrss/llm/config_service.py` — transactional live-validated config set/revert/audit/sync service & unread re-enrich estimator
*(Existing critical modules `src/smartrss/llm/prompts.py`, `src/smartrss/llm/adapter.py`, `src/smartrss/worker/llm_slot.py`, `src/smartrss/worker/stages/enrich_item.py`, `src/smartrss/worker/stages/enrich_digest_entry.py`, `src/smartrss/llm/eval_runner.py` remain in `CRITICAL_MODULES` at `>= 90%`.)*

### 11.2 Recorded Fixture Provenance Plan (`T8`)
Record verbatim fixtures from `loveland` in `backend/tests/fixtures/llm/` with provenance documented in `backend/tests/fixtures/llm/README.md`:
- `ollama_tags_live.json` — real Ollama `0.40.21` `GET /api/tags` payload (containing catalog chat models, `-ctx*k` Modelfile variants with `parent_model`, `nomic-embed-text:latest` and `qwen3-embedding:8b-q8_0` with `capabilities: ["embedding"]`, plus unvetted custom variant `gemma4:asst`).
- `ollama_show_unvetted.json` — real Ollama `0.40.21` `POST /api/show` payload for an unvetted model with `model_info` attention headers.
- `llamacpp_models_and_props.json` — real `llama-server` `GET /v1/models` and `GET /props` responses (`server_n_ctx`, GGUF path `id`, aliases).
- `2604_sample/` — minimal synthetic & real-slice `model_meta.json` + `model_tiers.tsv` fixtures (valid + missing-size + missing-KV + mismatched-KV failure fixtures for `sync_model_catalog.py`).

### 11.3 Mandatory Test Matrix (`1k-T01`–`1k-T18`)

| Test ID | Layer | Invariant / Requirement Proved |
| :--- | :--- | :--- |
| **`1k-T01`** | Unit | Checked-in `backend/src/smartrss/llm/catalog.yaml` loads via `yaml.safe_load`, passes `CatalogFile` schema, has all 3 tier presets (`96`/`32`/`16`) fitting their tiers, unique names, valid `http(s)` public links (`S4`), and static guard confirms zero `yaml.load(` calls (`S1`/`S5`, `FR-MOD-01`, `FR-MOD-06`). |
| **`1k-T02`** | Unit | `scripts/sync_model_catalog.py` generates/updates catalog cleanly from `2604` fixtures while preserving curated fields, AND exits non-zero loudly when size, KV attention headers, or `trained_ctx` are missing or inconsistent (`FR-MOD-01`). |
| **`1k-T03`** | Unit | Fit formula (`estimate_model_fit`) matches all 8 real `X-L3` `amd-smi` measurements (4 models × 8K & 32K) within `<= 10%` (exact `+0.7%..+5.5%`), handles `q8_0` vs `f16` KV scale, co-resident embedder & transcriber same-host vs remote-host toggle, `fits`/`tight`/`does_not_fit`/`unknown`, and `max_fitting_num_ctx` inversion (`FR-MOD-02`). |
| **`1k-T04`** | Unit / Contract | Ollama & llama.cpp discovery against recorded fixtures (`T8`): filters out `nomic-embed-text` & `qwen3-embedding`, matches `-ctx*k` aliases (`qwen3.5:35b-a3b-q8_0-ctx256k` → `qwen3.5:35b-a3b-q8_0`), collapses redundant `-ctx*k` siblings unless active, orders catalog before `unvetted`, probes `/api/show` (bounded & cached `L4`), and flags `kv_estimated` fallback (`FR-MOD-02`). |
| **`1k-T05`** | Integration (PG16) | `PATCH /api/v1/llm/config` full `NFR-SEC-06` & `FR-MOD-03` boundary suite: rejects unauthenticated (`401`), runtime unreachable (`503`), uninstalled model (`422`), embedding model (`422`), arbitrary weight path (`422`), `does_not_fit` (`422`), `num_ctx < 2048` (`422`), `num_ctx > LLM_MAX_NUM_CTX` (`422` naming ceiling), `> trained_ctx` (`422`), `> server_n_ctx` (`422`), `tight` without `confirm_tight` (`409` → succeeds with `confirm_tight=true`); writes 1 `llm_config_audit` row + 1 `app_settings` `sync_changes` event (`D2`). |
| **`1k-T06`** | Integration (PG16) | `POST /api/v1/llm/config/revert` restores previous `(chat_model, num_ctx)` including reverting back to `NULL` (env default), appends a new `action='revert'` audit row (`reverted_from_audit_id`), returns `404` when no audit exists, and rejects (`422`) if previous model was uninstalled or violates a lowered `LLM_MAX_NUM_CTX` (`FR-MOD-03`, `NFR-SEC-06`). |
| **`1k-T07`** | Integration (PG16) | Dynamic hot-switch & in-flight isolation (`FR-MOD-03`, `C1`, `L7`): job 1 starts on model A @ 8K, `PATCH /api/v1/llm/config` switches to model B @ 32K mid-flight (behind an async barrier) → job 1 finishes and records `(model A, num_ctx=8192)`, while job 2 immediately runs on `(model B, num_ctx=32768)` without restart; also proves switching from a non-thinking model to a thinking model still sends `think: false` (`1k-D07`) and resets an open breaker's backoff (`1k-D08`). |
| **`1k-T08`** | Unit | Context-scaled prompt budgets regression (`FR-MOD-04`): pins exact `8,192` parity for article (`3,800`), research (`2,400`), calibration (`700` / `6`), digest batch (`12` / `4`), and digest output (`2,048`); proves monotonic scaling at `16K`, `32K`, `64K`, and hard caps at `131K+`; proves `4K` small-context and `Y-10` overflow recovery still pass. |
| **`1k-T09`** | Integration (PG16) | Migration `0011` (`upgrade` → `downgrade` → `upgrade`): proves active `prompt_configs.model_override` migrates into `app_settings.llm_chat_model` with a `migrated_prompt_override` audit row, and `PUT /api/v1/prompts/{name}` rejects non-null `model_override` with `422` (`1k-D02`). |
| **`1k-T10`** | Integration (PG16) | Optional re-enrichment (`FR-MOD-05`): `PATCH /api/v1/llm/config` enqueues `0` jobs automatically; `GET /api/v1/llm/re-enrich-estimate` returns accurate eligible count & p50 estimate (all feeds & single feed, filtering stale `(model_name, num_ctx)`); `POST /api/v1/llm/re-enrich-unread` idempotently enqueues priority-90 jobs without duplicating active jobs. |
| **`1k-T11`** | Integration (PG16) | Lowered Level-1 ceiling runtime clamping (`1i-D09`) & System Health provenance (`FR-MOD-03`): when `LLM_MAX_NUM_CTX` is lowered below stored `app_settings.llm_num_ctx`, runtime uses `LLM_MAX_NUM_CTX` with `num_ctx_source = "env_ceiling"` and surfaces warning in `GET /api/v1/system/health` and `GET /api/v1/llm/config`. |
| **`1k-T12`** | Unit / CLI | `smartrss llm models`, `smartrss llm models --suggest --gpu-budget {16,32,96}`, `smartrss llm config get|set|revert`, and `smartrss llm health --json` parity against API service, including non-zero exits on invalid/uninstalled/tight-unconfirmed writes (`FR-MOD-02`, `FR-MOD-03`, `FR-MOD-06`). |
| **`1k-T13`** | Unit / Script | `scripts/_render_env.py` host GPU detector (mocked `nvidia-smi`, `amd-smi`, `rocm-smi`, `/sys/class/drm`, and no-GPU fallback) + stdlib catalog preset reader parity against `yaml.safe_load` + `scripts/setup-server.sh` `--gpu-budget-gib` validation, fresh preset `.env` generation, and preserved-`.env` non-overwrite (`FR-MOD-06`, `G-01`). |
| **`1k-T14`** | Integration (PG16) | `scripts/restore-drill.sh` covers `llm_config_audit` (both passing restore and forced-empty failure test, `T9`). |
| **`1k-T15`** | Frontend Unit (Vitest) | `ModelSettingsPanel` renders installed catalog + `unvetted` rows, disables `does_not_fit`, handles `409` tight confirmation dialog, triggers 1-click revert, shows optional post-change re-enrich banner (never auto-triggers), renders detached read-only fallback cleanly, and `SystemHealthView` displays effective model, `num_ctx`, provenance pills, and fit badge. |
| **`1k-T16`** | E2E (Playwright) | Full Settings flow: open Settings → Model card → select fitting model & raise `num_ctx` → apply → confirm effective badge + audit row + optional re-enrich banner → click Revert to previous → confirm restored values & System Health parity. |
| **`1k-T17`** | Security / Static | Static guard asserting zero `/api/pull`, `/api/delete`, `/api/create`, `/api/copy` calls in `backend/src/`, zero `yaml.load(` calls, and `PATCH /api/v1/settings` rejects `llm_chat_model`/`llm_num_ctx` (`NFR-SEC-06`, `S1`). |
| **`1k-T18`** | `live_llm` (opt-in) | Live Ollama verification on `loveland`: `smartrss llm models --json` discovers real catalog + unvetted models, confirms `X-L3` fit estimates, and runs a 1-item enrichment at `8192` vs `32768` verifying `num_ctx` scaling & valid schema output. |

---

## 12. Open Questions for the Project Owner / Reviewer

| # | Question | Proposed Default |
| :--- | :--- | :--- |
| **`1k-Q1`** | **Folding `prompt_configs.model_override` into `app_settings.llm_chat_model` (`1k-D02`)**: `FR-MOD-03` notes *"The design may fold `model_override` into the app setting."* Should we fold it (migrate any active override in `0011`, reject new non-null `model_override` on `PUT /api/v1/prompts/{name}` with `422` so `NFR-SEC-06` has a single validated/audited path), OR keep `model_override` writable with the same installed+fit+audit validation? | **Fold into `app_settings.llm_chat_model`** (single unambiguous precedence, zero `NFR-SEC-06` split-brain). |
| **`1k-Q2`** | **Behavior when `LLM_GPU_BUDGET_GIB` is unset inside a container (`1k-D09`)**: On an upgraded pre-`1k` `.env` without `LLM_GPU_BUDGET_GIB`, should Settings allow switching installed models with explicit confirmation (`fit_status = "unknown"`, `confirm_tight = true`) plus a prominent Health/Settings warning, OR hard-block all model switches until `LLM_GPU_BUDGET_GIB` is added to `.env`? | **Allow with explicit confirmation (`unknown` behaves like `tight`) + warning** so existing `1i` installs aren't locked out on upgrade while still warning clearly. |
| **`1k-Q3`** | **Collapsing redundant `2604` `-ctx*k` Modelfile variants (`1k-D06`)**: On `loveland`, Ollama lists both `qwen3.5:35b-a3b-q8_0` and `qwen3.5:35b-a3b-q8_0-ctx256k` (82 tags total, ~half `-ctx*k` aliases). Should discovery collapse redundant `-ctx*k` siblings when the base tag is installed (always showing the active tag and offering `--all-variants` in CLI), OR list all 82 tags? | **Collapse redundant `-ctx*k` siblings** (match active `-ctx*k` tag to its catalog entry so production `.env` never appears `unvetted`). |
