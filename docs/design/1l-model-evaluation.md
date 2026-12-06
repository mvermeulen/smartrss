# Component Design — Milestone `1l`: Model Evaluation

> **Status:** In Design Review *(drafted 2026-12-06 on `milestone/1l`)*
> **Requirements Covered:** `FR-EVAL-01`–`FR-EVAL-06`, `NFR-OPS-04`, `NFR-SEC-06` ([docs/requirements.md](../requirements.md) §4.10, §5, §6)
> **Background & Approved Decisions:** [docs/investigations/2026-12-05-llm-model-selection-and-evaluation.md](../investigations/2026-12-05-llm-model-selection-and-evaluation.md) (§5.2, §6, §8.1 `X-L0`, §10.2–§10.4)
> **Dependencies:** Builds on Milestone `1g` ([`1g-feedback-and-evaluation.md`](1g-feedback-and-evaluation.md)), Milestone `1h` ([`1h-digests-newsletters-and-podcasts.md`](1h-digests-newsletters-and-podcasts.md)), Milestone `1i` ([`1i-podcast-audio-and-transcripts.md`](1i-podcast-audio-and-transcripts.md)), and Milestone `1k` ([`1k-model-catalog-and-settings.md`](1k-model-catalog-and-settings.md))
> **Related ADRs:** [ADR 0001](../decisions/0001-tech-stack-and-container-topology.md), [ADR 0003](../decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md), [ADR 0004](../decisions/0004-sync-watermark-aggregates-and-restore-epoch.md), [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md)

---

## 1. Scope, Boundaries & Key Design Decisions

### 1.1 In Scope for `1l`
1. **Frozen, Stratified, Zero-Label Bake-Off Dataset (`FR-EVAL-01`)**:
   - `smartrss eval bakeoff-export` exports recent non-muted, non-unsubscribed items stratified by feed, `content_kind`, and `depth_type`, including both standard articles and `1h`/`1i` digest/podcast items with frozen deterministic entry lists.
   - Freezes per-case calibration examples (`Q-G`) using production `select_calibration_examples(...)` at export time (or `[]` with `--calibration off`), plus a measured daily volume snapshot (`items_per_day`, `transcriber_gpu_minutes_per_day`) for headroom math.
   - Zero labels required; portable JSON (`schema_version = "1l-bakeoff-v1"`); every candidate model sees the identical frozen prompt inputs.
2. **Objective Bake-Off Runner & Self-Consistency Noise Floor (`FR-EVAL-02`, `NFR-OPS-04`)**:
   - `smartrss eval bakeoff --dataset <path> --models a,b[,c]` reuses `1g`'s zero-mutation runner and `LOCK_LLM_SLOT` cooperation (cooperative per-case yield by default; `--exclusive` logs structured pause start/end events and holds the slot for the run).
   - Runs a self-consistency noise floor (`M_base` pass 1 vs. pass 2 on identical inputs) alongside stored-baseline comparison.
   - Reports all investigation §6.1 metrics: **validity** (schema rate, parse retries, enum/range violations, `1h` digest ID contract, invented URLs, output truncation), **behaviour** (tier histogram, tier-5 share, exact/±1/quadratic-weighted κ vs. baseline & noise floor, depth shift, verbosity/takeaway stats), **cost & headroom** (`p50`/`p95` latency, prefill/generation tok/s, cold load time, peak VRAM via sysfs/Ollama `/api/ps`, and daily volume headroom after whisper), and optional **HHEM faithfulness**.
   - Extends `smartrss eval compare` to diff both `1g-eval-v1` reports and `1l-bakeoff-v1` reports.
3. **Opt-In Faithfulness Classifier (`FR-EVAL-03`, HHEM-2.1-open)**:
   - Dedicated opt-in Docker Compose profile `eval` (`eval-hhem` container, CPU-only, `mem_limit: 2g`, `read_only: true`, rebuildable `hhem_cache` volume, never started by default `make up`).
   - Production `api`/`worker`/`web`/`db` images and `backend/pyproject.toml` remain completely untouched (zero `torch`/`transformers` in production).
   - Pinned Hugging Face commit SHAs for `vectara/hallucination_evaluation_model` (`de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8`) and `google/flan-t5-base` (`7bcac572ce56db69c1ea7c8af255c5d7c9672fc2`), loaded directly into `T5ForTokenClassification` from `model.safetensors` with **zero `trust_remote_code=True`** (`1l-Q1`) and deterministic overlapping source chunking.
   - Wired via `smartrss eval hhem` and `smartrss eval bakeoff --hhem`.
4. **Blind A/B Shadow Enrichment, Votes & Online-Only Compare View (`FR-EVAL-04`, `NFR-OPS-04`, `D10`)**:
   - Database tables `model_ab_trials` (singleton active trial) and `model_comparison_votes`, plus nullable `item_enrichments.trial_id` with DB constraint `CHECK (trial_id IS NULL OR is_current = FALSE)` and complete `D10` call-site isolation.
   - New lowest-priority (`120`) LLM job type `shadow_enrich_item` (default off; runs only when a trial is `active`), strictly subject to `LOCK_LLM_SLOT`, daily quota (`default 10`), pending production queue pause threshold (`default 20`, `NFR-OPS-04`), isolated failure counter (never opening production `chat_breaker`, `L10`), and slot-held model unload (`MC-05`).
   - Online-only authenticated `/api/v1/eval/trials/*` API stripping all model/runtime identifiers from unvoted pairs (deterministic HMAC per-pair order so reloads never reshuffle or leak labels) and a **Compare** view in the React SPA.
   - Optional tier picks record an ordinary `FeedbackEvent` via `record_item_feedback_online()` (`C7`, `C10`) so `1g`'s labeled dataset grows automatically.
   - Report calculates decisive win rate, ties-split win rate, Wilson 95% confidence interval, exact two-sided binomial p-value, and early-stop readiness.
5. **Larger-Model Pairwise Judge Behind Agreement Gate (`FR-EVAL-05`, `NFR-OPS-04`)**:
   - `smartrss eval judge` runs a pairwise judge (default `qwen3.5:122b`, configurable, restricted to `>= 90 GiB` GPU tier) in `--exclusive` mode only, logging pause start/end and unloading the judge in `finally`.
   - Scores faithfulness and usefulness against the source text in **both orders** `(A,B)` and `(B,A)` under a fixed versioned nonce-fenced rubric (`1l-judge-v1`), turning position flips into explicit `inconsistent_tie` outcomes.
   - Enforces the agreement gate: judge preference counts toward a decision **only** when unweighted Cohen's κ against **both** HHEM faithfulness differences and owner E-2 blind A/B votes meets `--kappa-threshold` (default `0.60`) over minimum overlap.
6. **Decision Rule & Catalog Decision Records (`FR-EVAL-06`)**:
   - Pure §6.4 decision evaluator (`evaluate_promotion_decision`) and `smartrss eval decide` CLI generating Markdown decision records under `docs/evaluations/` and updating `backend/src/smartrss/llm/catalog.yaml` (`eval_report` link; `status`/`presets` only when all §6.4 gates pass).
   - **First Decision Record**: run the full `1l` workflow on `loveland` (`qwen3.5:35b-a3b-q8_0` vs. `qwen4:35b-a3b` on the 96 GiB tier) and commit the resulting decision record linked from `catalog.yaml`.

### 1.2 Explicitly Out of Scope (Non-Goals)
- **No model pulling, deletion, or arbitrary weight paths** from API or UI (`NFR-SEC-06`).
- **No separate owner-labelling session** as an evaluation source (owner judgment comes exclusively from blind A/B and organic thumbs feedback).
- **No public leaderboard scores in decisions** (public links stay informational only).
- **No automatic re-enrichment** after promoting a model (`FR-MOD-05`).
- **No embedding or transcription model evaluation** (`FR-EVAL-*` evaluates chat models only).
- **No offline Compare voting**: blind A/B Compare is strictly online-only (matches Settings → Model card).

### 1.3 Key Design Decisions
| ID | Decision | Rationale |
| :--- | :--- | :--- |
| **`1l-D01`** | **Freeze per-case calibration examples inside `BakeoffDataset`** | Guarantees every candidate model and every future re-run evaluates the exact same prompt (`Q-G`), even if new feedback arrives later or the run executes without DB reads. |
| **`1l-D02`** | **True self-consistency noise floor via 2 fresh baseline passes** | `X-L0` showed stored production rows can differ due to historical prompt/calibration drift. Running `M_base` twice on the same frozen inputs isolates pure stochastic noise (`κ_self`), while still reporting `stored vs. pass_1` drift separately. |
| **`1l-D03`** | **Direct `T5ForTokenClassification` loading of pinned HHEM `model.safetensors` (`1l-Q1`)** | Verified from `vectara/hallucination_evaluation_model@de9a5e6b`'s 30-line `modeling_hhem_v2.py`: it wraps standard `T5ForTokenClassification` (`google/flan-t5-base@7bcac572`). Direct loading eliminates `trust_remote_code=True`, enforces `truncation=True, max_length=1024`, and enables `local_files_only=True` at scoring time. |
| **`1l-D04`** | **Per-claim max-over-chunks HHEM aggregation** | A single factual claim in a TL;DR or takeaway need only be supported by the chunk of a long article where that fact appears; averaging across non-relevant chunks would falsely penalize long articles. Item summary reports `tldr_score`, per-takeaway scores, `mean`, `min`, and `below_threshold` share. |
| **`1l-D05`** | **Shadow rows live in `item_enrichments` with DB-enforced `is_current = FALSE` + `D10` isolation** | Directly fulfills `FR-EVAL-04` without duplicating the 25-column `ItemEnrichment` schema; `CHECK (trial_id IS NULL OR is_current = FALSE)` + `sync_log.py` bypass + AST guard guarantee zero leakage into normal reading, FTS, clustering, sync, or readiness-lag metrics. |
| **`1l-D06`** | **Lowest-priority (`120`) `shadow_enrich_item` + queue-depth claim gate + isolated trial error counter** | Drains production queues first (batching shadow calls into one contiguous burst per cycle to avoid model-reload ping-pong), pauses cleanly when `pending_prod_jobs >= queue_pause_threshold` (`NFR-OPS-04`, `L9`), and auto-pauses a broken candidate trial after 5 consecutive failures without opening production `chat_breaker` (`L10`). |
| **`1l-D07`** | **Deterministic server-side HMAC panel order + stripped blind DTO** | `presented_order` is derived via HMAC-SHA256 of `(trial_id, item_id)` with a per-trial server secret (or `trial_id || item_id` salt); unvoted `GET .../next` strips `model_name`, `num_ctx`, `enrichment_id`, and timing metrics so neither reloads nor DevTools leak which panel is A vs. B before voting. |
| **`1l-D08`** | **Wilson 95% CI on decisive votes + exact binomial p-value** | Well-behaved for small `n = 10..50` and boundary proportions (`0%`/`100%`); ties-split win rate is reported alongside decisive win rate for transparency. |
| **`1l-D09`** | **Strict dual-order judge with `inconsistent_tie` + dual-anchor κ gate** | Both `(A,B)` and `(B,A)` orders must agree for a win; flips become `inconsistent_tie` and degrade `position_consistency_rate`. Judge verdicts unlock only when **both** `κ(judge_faithfulness, hhem) >= 0.60` and `κ(judge_overall, owner_ab) >= 0.60` over `>= 10` shared items each. |

---

## 2. Pre-Design Verification on `loveland` (2026-12-06)

Before drafting this spec, we verified the live runtime and upstream model artifacts on `loveland`:
1. **Installed Ollama models (`127.0.0.1:11434`)**: confirmed `qwen3.5:35b-a3b-q8_0` (baseline), `qwen4:35b-a3b` (first bake-off candidate), and `qwen3.5:122b` (default pairwise judge) are installed on `loveland` alongside `32 GiB` and `16 GiB` candidates (`qwen3.6:35b`, `gemma4:26b`, `qwen3.5:9b`, `gemma4:12b`, `gpt-oss:20b`, `llama3.2:3b`).
2. **HHEM-2.1-open pinned upstream inspection** (`https://huggingface.co/api/models/vectara/hallucination_evaluation_model`):
   - Exact model commit SHA: **`de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8`** (`lastModified: 2026-10-06T18:53:37Z`).
   - Exact foundation commit SHA (`google/flan-t5-base`): **`7bcac572ce56db69c1ea7c8af255c5d7c9672fc2`**.
   - Audited `configuration_hhem_v2.py` and `modeling_hhem_v2.py` verbatim:
     - Prompt format: `"<pad> Determine if the hypothesis is true given the premise?\n\nPremise: {text1}\n\nHypothesis: {text2}"`.
     - Architecture: `T5ForTokenClassification` initialized from `google/flan-t5-base`, weights stored in `model.safetensors` under `t5.*`, score = `softmax(outputs.logits[:, 0, :], dim=-1)[:, 1]` (`id2label = {"0": "hallucinated", "1": "consistent"}`).
     - **Bug avoided**: Vectara's `predict()` calls `tokenizer(..., padding=True)` with **no `truncation=True` or `max_length`**, which causes `O(L^2)` memory blow-up on long news articles. Our `eval-hhem` service enforces explicit chunking + `truncation=True, max_length=1024`.
3. **Implementation-time empirical verification (`X-L2`)**: during implementation, build `--profile eval` on `loveland`, score the 50-item `X-L0` / bake-off sample with `eval-hhem`, verify CPU wall time and peak container RSS stay well within `mem_limit: 2g`, and record verbatim contract fixtures (`hhem_health.json`, `hhem_score.json`, `ollama_judge_pair.json`, `ollama_ps.json`) per `T8`.

---

## 3. Security Boundaries & Guardrails (`NFR-SEC-06`, `NFR-OPS-04`, `S1`–`S6`)

| Guardrail | Enforcement in `1l` |
| :--- | :--- |
| **`NFR-SEC-06` Installed-only trials & evaluation** | `POST /api/v1/eval/trials`, `smartrss eval bakeoff`, and `smartrss eval judge` validate every target model against a live (`force=True`) runtime probe (`list_installed_models`), reject embedding models and path-like strings with `422`, enforce GPU fit rules (env budget `does_not_fit` hard-blocked; detected `does_not_fit`/`tight`/`unknown` require explicit `confirm_fit`), and NEVER call pull/delete/create APIs. |
| **`NFR-SEC-03` Untrusted content & prompt delimitation** | The pairwise judge prompt wraps article source text, summary A, and summary B inside unique per-call nonce-fenced XML tags (`<untrusted_source_{nonce}>`, `<untrusted_summary_a_{nonce}>`, `<untrusted_summary_b_{nonce}>`) with an explicit instruction-ignoring security rule. The Compare UI renders all LLM text (TL;DR, takeaways, rationale, research context, article excerpt) strictly as React text nodes (never `dangerouslySetInnerHTML`) and validates external article links through `safeExternalUrl()` (`S4`). |
| **`S1` Zero remote code execution in `eval-hhem`** | `eval-hhem` loads `model.safetensors` directly into `transformers.T5ForTokenClassification` with pinned HF commit SHAs (`de9a5e6b…` / `7bcac572…`), `strict=True`, and `trust_remote_code=False`. Scoring mode runs with `local_files_only=True` after explicit weight download into the `hhem_cache` volume. |
| **`S2` Internal HTTP client boundary** | `HhemClient` (`backend/src/smartrss/llm/hhem_client.py`) follows the same operator-configured internal transport boundary as `LLMAdapter` and `TranscriberAdapter`: `follow_redirects=False`, `trust_env=False`, `MAX_HHEM_RESPONSE_BYTES = 1 MiB` streaming cap, explicit `HHEM_BASE_URL` env var (empty = disabled). `eval-hhem` binds only to Docker internal network port `8180` (never published on `0.0.0.0`). |
| **`S3` Zero secret leakage** | `HHEM_BASE_URL`, `LLM_API_KEY`, and `DATABASE_URL` are never written into `BakeoffDataset`, `BakeoffReport`, `AbTrialReport`, `JudgeReport`, or Markdown decision records. CLI commands read DB URLs strictly from environment variables (`--database-url-env` / `DATABASE_URL`). |
| **`S5` / `S6` Bounded request/payload caps** | `eval-hhem` `/score` enforces `len(pairs) <= 64`, `len(premise) <= 8_192` chars, `len(hypothesis) <= 2_048` chars, `max_length = 1024` tokens, and `max_chunks = 16` per item. Bake-off dataset caps `extracted_text <= 24_000` chars and `raw_summary <= 32_768` chars. CLI report loaders (`compare`, `hhem`, `judge`, `decide`) enforce `MAX_EVAL_REPORT_BYTES = 50 MiB` before JSON parsing; `decide --apply-catalog` rejects `--out-record` paths resolving outside the repository root. Vote `notes <= 500` chars. |
| **`NFR-OPS-04` Production non-starvation** | `shadow_enrich_item` uses priority `120` (below all production jobs), pauses enqueue and claim whenever `pending_prod_jobs >= queue_pause_threshold` (default `20`), and enforces `daily_shadow_quota` (default `10`). Exclusive bake-offs and judge runs log structured `eval_exclusive_pause_started` / `eval_exclusive_pause_finished` events and release `LOCK_LLM_SLOT` on `SIGTERM`/`SIGINT` (`L2`). |

---

## 4. Frozen Bake-Off Dataset & Objective Bake-Off (`FR-EVAL-01`, `FR-EVAL-02`)

### 4.1 Pure Domain Module (`backend/src/smartrss/domain/bakeoff.py`)
Added to `CRITICAL_MODULES` (`>= 90%` branch+line coverage, `T3`). Pure Pydantic models and math with zero I/O or DB dependencies:

```python
BAKEOFF_SCHEMA_VERSION = "1l-bakeoff-v1"
JUDGE_SCHEMA_VERSION = "1l-judge-v1"
JUDGE_RUBRIC_VERSION = "1l-judge-v1"
AB_REPORT_SCHEMA_VERSION = "1l-ab-v1"
HHEM_MODEL_ID = "vectara/hallucination_evaluation_model"
HHEM_MODEL_REVISION = "de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8"
HHEM_FOUNDATION_ID = "google/flan-t5-base"
HHEM_FOUNDATION_REVISION = "7bcac572ce56db69c1ea7c8af255c5d7c9672fc2"
```

#### Dataset Schemas (`FR-EVAL-01`)
- **`DailyVolumeSnapshot`**:
  - `window_days: int` (default `14`)
  - `items_per_day: float` (total completed/inherited enrichments ÷ `window_days`, floor `0.0`)
  - `articles_per_day: float`, `digests_per_day: float`
  - `transcriber_gpu_minutes_per_day: float` (from `stage_metrics` where `stage = 'transcribe_audio'`, `status = 'ok'`)
- **`BakeoffDigestEntryInput`**:
  - `entry_id: str`, `section: str | None`, `headline: str`, `source_excerpt: str`, `link_domains: list[str]`, `timestamp_seconds: int | None`, `transcript_window: str = ""`
- **`BakeoffCalibrationExample`**:
  - Mirrors `CalibrationExamplePromptInput` (`feed_title`, `item_title`, `feedback_type`, `reason_text`, `snapshot_tier`) so frozen prompts require zero DB lookups at run time.
- **`BakeoffBaselineSnapshot`**:
  - `model_name: str | None`, `num_ctx: int | None`, `tldr: str | None`, `takeaways: list[str]`, `depth_type: str | None`, `relevance_tier: int | None`, `relevance_rationale: str | None`, `digest_entry_tiers: dict[str, int]`, `completion_tokens: int | None`, `latency_ms: int | None`
- **`BakeoffCase`**:
  - `case_kind: Literal["article", "digest"]`
  - `item_id: uuid.UUID`, `feed_id: uuid.UUID`, `feed_title: str`, `content_kind: Literal["article", "digest", "podcast"]`
  - `title: str`, `author: str | None`, `raw_url: str`, `canonical_url: str`, `cluster_id: uuid.UUID | None`, `published_at: datetime | None`, `fetched_at: datetime`
  - `extraction_status: str`, `extracted_text: str | None` (`<= 24_000` chars), `raw_summary: str | None` (`<= 32_768` chars)
  - `research_sources: list[EvalResearchSource]`
  - `digest_entries_input: list[BakeoffDigestEntryInput]` (non-empty for `case_kind == "digest"`)
  - `feed_curation_instructions: str`, `active_feed_notes: list[str]`
  - `calibration_examples: list[BakeoffCalibrationExample]` (frozen production calibration slice per `Q-G`; `[]` if exported with `--calibration off`)
  - `baseline_snapshot: BakeoffBaselineSnapshot`
- **`BakeoffDataset`**:
  - `schema_version: Literal["1l-bakeoff-v1"] = "1l-bakeoff-v1"`, `exported_at: datetime`, `source: Literal["database", "fixture"]`, `seed: int`, `calibration_mode: Literal["production", "off"]`, `measured_daily_volume: DailyVolumeSnapshot`, `cases: list[BakeoffCase]`

#### Stratified Selection (`select_stratified_bakeoff_cases`)
Pure deterministic selector taking candidate pool + `(article_target=50, digest_target=10, max_per_feed=3, seed=42)`:
1. Partition pool into `articles` (`case_kind == "article"`) and `digests` (`case_kind == "digest"` with `len(digest_entries_input) >= 1`).
2. For `articles`: group by `(depth_type or "unknown", feed_id)`, sort keys deterministically, shuffle within each bucket using `random.Random(seed)`, and pick round-robin across `depth_type` strata while advancing across feeds and enforcing `per_feed_count[feed_id] < max_per_feed` until `article_target` is reached (relaxing `max_per_feed` only on a second pass if the entire pool has fewer distinct feeds than needed, while flagging `stratification_relaxed = True` in export metadata).
3. For `digests`: group by `feed_id`, shuffle within feed with `random.Random(seed + 1)`, pick round-robin respecting `max_per_feed` until `digest_target` (or all available digests) are selected.

### 4.2 Validity Checks & Objective Bake-Off Metrics (`FR-EVAL-02`)
1. **Invented-URL detector (`detect_invented_urls`)**:
   - Extracts all `https?://[^\s<>"')\]\}]+` matches (stripping trailing punctuation `.,;:!?`) from generated `tldr`, `takeaways`, `relevance_rationale`, `research_context`, and digest `gist`s.
   - Builds the item's allowed set from canonicalized (`canonicalize_url`) URLs present in `raw_url`, `canonical_url`, `extracted_text`, `raw_summary`, `research_sources[].source_url`, and allowed hostnames from `digest_entries_input[].link_domains`.
   - Any generated URL whose canonical form is not in the allowed URL set (and for digests, whose host is not in `link_domains`) counts as an invented URL (`invented_urls: list[str]`).
2. **Digest ID contract verification (`check_digest_id_contract`)**:
   - For each `case_kind == "digest"` case, runs production `build_digest_entries_prompt(...)` in chunks of `compute_context_scaled_budgets(eff_num_ctx).digest_batch_size` and `LLMAdapter.enrich_digest_entries(...)`.
   - Records exact `expected_ids`, `returned_ids`, `missing_ids`, `extra_ids`, `duplicate_ids`, and whether the batch satisfied the strict `1h` ID-only contract without error.
3. **Output truncation & load time (`LLMAdapter` extension)**:
   - Extend `LLMCallMetrics` with two backward-compatible optional fields:
     - `load_duration_ms: int | None = None` (from Ollama `load_duration // 1_000_000`)
     - `output_truncated: bool = False` (`True` when Ollama `done_reason == "length"` or llama.cpp `choices[0].finish_reason == "length"`)
   - Add `LLMAdapter.get_running_model_vram_gib(model: str) -> float | None` calling Ollama `GET /api/ps` (bounded 1 MiB, `follow_redirects=False`, `trust_env=False`).
   - Peak memory during each model's bake-off block is sampled after warm-up:
     - First try AMD sysfs `mem_info_vram_used` delta (reusing `1k`'s largest-single-card sysfs reader; avoids Ollama `/api/ps` misreporting observed in `X-L3` for `gemma4:26b`), falling back to `get_running_model_vram_gib(model)`, recording `peak_memory_gib` and `peak_memory_source: Literal["sysfs_vram_used", "ollama_ps", "unavailable"]`.
4. **Tier Agreement & Self-Consistency Noise Floor**:
   - `compute_tier_agreement(tiers_a, tiers_b) -> TierAgreementMetrics`: returns `n_shared`, `exact`, `within_one`, `weighted_kappa` (quadratic-weighted Cohen's κ over tiers `1..5`, returning `None` if `n_shared < 2` or expected disagreement `e == 0`), and `mean_tier_delta` (`mean(b - a)`).
   - **Self-consistency noise floor (`--noise-floor`, default ON)**:
     - The baseline model `M_base` (defaults to current effective active model from `load_effective_llm_config`; overridable via `--baseline`) is run twice: `pass_1` (the authoritative baseline run against which every candidate is compared) and `pass_2` (a second independent pass over the same frozen dataset with the same prompts & calibration).
     - `self_consistency = compute_tier_agreement(pass_1_tiers, pass_2_tiers)` is recorded on the baseline model's `BakeoffModelSummary` (alongside `agreement_vs_stored_production = compute_tier_agreement(stored_tiers, pass_1_tiers)`).
     - Candidate `agreement_vs_baseline` compares `pass_1_tiers` vs. `candidate_tiers`.
5. **Daily Volume Headroom (`compute_daily_headroom`)**:
   - `estimated_daily_enrichment_gpu_minutes = (measured_items_per_day * (p50_latency_ms / 1000.0)) / 60.0` (if `digests_per_day > 0` and digest `p50_latency_ms` is measured, computes articles and digests separately and sums them!).
   - `available_daily_gpu_minutes = max(0.0, daily_gpu_hours_budget * 60.0 - measured_transcriber_gpu_minutes_per_day)`.
   - `headroom_ratio = estimated_daily_enrichment_gpu_minutes / available_daily_gpu_minutes` (or `None` if `available_daily_gpu_minutes == 0`).
   - `within_budget = (available_daily_gpu_minutes > 0) and (estimated_daily_enrichment_gpu_minutes <= available_daily_gpu_minutes)`.
6. **Zero-Mutation Runner (`backend/src/smartrss/llm/bakeoff_runner.py`, added to `CRITICAL_MODULES`)**:
   - Reuses `_call_adapter_with_overflow_recovery` (`Y-10` overflow ladder) and `_acquire_llm_slot_with_wait` from `eval_runner.py`.
   - Processes each model sequentially (paying cold load once per model), unloading the previous model via `await llm_adapter.unload_models([prev_model])` under `LOCK_LLM_SLOT` before starting the next model, and unloading the last candidate model on exit if it differs from the active production model (`MC-05`).
   - Supports `--exclusive` (acquires `LOCK_LLM_SLOT` once, emits `eval_exclusive_pause_started` / `eval_exclusive_pause_finished`, `NFR-OPS-04`) and cooperative mode (acquires `LOCK_LLM_SLOT` per case, yielding to production jobs).
   - Installs `SIGTERM`/`SIGINT` handlers (`L2`) that cancel cleanly, release `LOCK_LLM_SLOT`, write a partial `BakeoffReport(completed=False, abort_reason="interrupted")`, and exit `130` (`EX_TEMPFAIL = 75` on `lock_timeout` / `max_duration`).
7. **Extended `smartrss eval compare`**:
   - Reads `schema_version` from the input JSON(s):
     - Two `"1g-eval-v1"` files → existing `compare_eval_reports()` (unchanged).
     - One multi-model `"1l-bakeoff-v1"` file (or two `"1l-bakeoff-v1"` files sharing `item_id`s) → `compare_bakeoff_reports()` printing Markdown/JSON comparison of validity, noise floor vs. candidate agreement, verbosity, latency/tok/s, headroom, and HHEM faithfulness deltas.

---

## 5. Opt-In Faithfulness Classifier (`FR-EVAL-03`, HHEM-2.1-open)

### 5.1 Isolation & Docker Compose Profile (`eval`)
Production containers (`api`, `worker`, `web`, `db`) and `backend/pyproject.toml` are **not modified** to depend on `torch` or `transformers`.

- New directory `eval-hhem/`:
  - `eval-hhem/pyproject.toml` + `eval-hhem/uv.lock` (`T5` reproducible frozen build): pins CPU-only `torch` (from PyTorch CPU wheel index), `transformers`, `safetensors`, `sentencepiece`, `fastapi`, `uvicorn`, `huggingface-hub`.
  - `eval-hhem/Dockerfile`: multi-stage Python 3.12-slim image installing from `eval-hhem/uv.lock` (`uv sync --frozen --no-dev`), non-root user (`app`), exposing internal port `8180`.
  - `eval-hhem/src/eval_hhem/loader.py`:
    - Pins exact constants: `HHEM_MODEL_ID = "vectara/hallucination_evaluation_model"`, `HHEM_MODEL_REVISION = "de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8"`, `HHEM_FOUNDATION_ID = "google/flan-t5-base"`, `HHEM_FOUNDATION_REVISION = "7bcac572ce56db69c1ea7c8af255c5d7c9672fc2"`.
    - `download_weights(cache_dir)` (explicit CLI `python -m eval_hhem.download`): downloads pinned revisions into `HHEM_CACHE_DIR` (`/var/cache/hhem`).
    - `load_hhem_model(cache_dir)`: loads `T5Config` + `AutoTokenizer` from `google/flan-t5-base@7bcac572…` (`local_files_only=True`), constructs `T5ForTokenClassification(config)`, loads `model.safetensors` from `vectara/hallucination_evaluation_model@de9a5e6b…` via `safetensors.torch.load_file()`, strips the `t5.` key prefix, calls `model.load_state_dict(stripped, strict=True)`, sets `model.eval()` on CPU — **zero `trust_remote_code=True`** (`S1`, `1l-Q1`).
  - `eval-hhem/src/eval_hhem/server.py`: FastAPI service with:
    - `GET /health` → returns `{status: "ok", model_id, model_revision, foundation_id, foundation_revision, device: "cpu"}`.
    - `POST /score` → accepts `{pairs: list[{premise: str, hypothesis: str}]}` (`1 <= len(pairs) <= 64`, `len(premise) <= 8192`, `len(hypothesis) <= 2048`), tokenizes with `truncation=True, max_length=1024, padding=True`, runs `torch.no_grad()` inference off the event loop (`asyncio.to_thread`, `L3`) in micro-batches of `8`, returns `{scores: list[float], model_id, model_revision}`.
- `docker-compose.yml` addition:
  ```yaml
  eval-hhem:
    image: smartrss-eval-hhem:local
    build:
      context: ./eval-hhem
    profiles:
      - eval
    logging: *default-logging
    environment:
      HHEM_CACHE_DIR: /var/cache/hhem
      HHEM_ALLOW_DOWNLOAD: ${HHEM_ALLOW_DOWNLOAD:-0}
      OMP_NUM_THREADS: ${HHEM_CPU_THREADS:-4}
    volumes:
      - hhem_cache:/var/cache/hhem
    mem_limit: 2g
    pids_limit: 64
    read_only: true
    tmpfs:
      - /tmp
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8180/health', timeout=3)"]
      interval: 15s
      timeout: 5s
      retries: 10
      start_period: 30s
  ```
  - No `ports:` published on `0.0.0.0` (`S2`). Accessible to `api`/`worker`/one-shot CLI containers on the Compose network at `http://eval-hhem:8180`. `hhem_cache` is a rebuildable volume excluded from DB backups.

### 5.2 Chunking, Aggregation & Client (`HhemClient`)
- **Pure chunking (`chunk_source_for_hhem` in `domain/bakeoff.py`)**:
  - Builds item source text from `extracted_text` (or `raw_summary` when fallback) plus any `research_sources[].excerpt` (for articles), or `headline + source_excerpt + transcript_window` (for each digest entry).
  - Splits into overlapping word windows (`chunk_words = 320`, `overlap_words = 48`, `max_chunks = 16` → covers up to ~4,400 words ≈ 5,800 tokens with guaranteed `<= 16` chunks per claim).
- **Aggregation (`aggregate_hhem_item_scores`)**:
  - For each hypothesis claim (`tldr`, each bullet in `takeaways`, or each digest entry `gist`):
    - `claim_score = max(chunk_scores)` across all source chunks (a claim supported by any chunk in the article is faithful).
  - Per item:
    - `tldr_score: float`
    - `takeaway_scores: list[float]`
    - `mean_takeaway_score: float | None`, `min_takeaway_score: float | None`
    - `overall_score = mean([tldr_score, *takeaway_scores])`
    - `min_claim_score = min([tldr_score, *takeaway_scores])`
    - `below_threshold = (min_claim_score < threshold)` (default `threshold = 0.50`)
  - Per model (`HhemModelSummary`): `model_id`, `model_revision`, `threshold`, `scored_items`, `mean_overall_score`, `mean_tldr_score`, `p10_overall_score`, `mean_takeaway_score`, `below_threshold_item_share`, `below_threshold_claim_share`.
- **Client (`backend/src/smartrss/llm/hhem_client.py`, added to `CRITICAL_MODULES`)**:
  - Configured via `HHEM_BASE_URL` (default `""` = disabled; `--hhem-url` CLI override).
  - Enforces `follow_redirects=False`, `trust_env=False`, `MAX_HHEM_RESPONSE_BYTES = 1 MiB` (`S2`), batching `<= 32` pairs per HTTP request, timeout `120 s` per batch.
  - Verifies `/health` reports non-empty `model_id` and `model_revision`, and stamps them into the `BakeoffReport` (`FR-EVAL-03`).
  - Never acquires `LOCK_LLM_SLOT` (runs purely on CPU!).

---

## 6. Blind A/B Shadow Enrichment, Votes & Compare View (`FR-EVAL-04`, `NFR-OPS-04`, `D10`)

### 6.1 Database Schema & Reversible Migration `0012_milestone_1l_model_evaluation.py`
All new durable tables (`model_ab_trials`, `model_comparison_votes`) are added to `DRILL_TABLES` in `scripts/restore-drill.sh` (`T9`).

1. **`model_ab_trials`**:
   ```sql
   CREATE TABLE model_ab_trials (
       id UUID PRIMARY KEY,
       name TEXT NOT NULL,
       status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'completed', 'cancelled')),
       baseline_model TEXT NOT NULL,
       baseline_num_ctx INTEGER NOT NULL CHECK (baseline_num_ctx >= 2048),
       candidate_model TEXT NOT NULL,
       candidate_num_ctx INTEGER NOT NULL CHECK (candidate_num_ctx >= 2048),
       daily_shadow_quota INTEGER NOT NULL DEFAULT 10 CHECK (daily_shadow_quota BETWEEN 1 AND 100),
       queue_pause_threshold INTEGER NOT NULL DEFAULT 20 CHECK (queue_pause_threshold BETWEEN 1 AND 500),
       consecutive_failures SMALLINT NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
       pause_reason TEXT NULL,
       order_salt TEXT NOT NULL,  -- 32-byte hex secret per trial for HMAC blind ordering
       notes TEXT NOT NULL DEFAULT '',
       started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
       ended_at TIMESTAMPTZ NULL,
       created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
       updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
       CONSTRAINT ck_model_ab_trials_distinct_target
           CHECK (baseline_model <> candidate_model OR baseline_num_ctx <> candidate_num_ctx)
   );
   CREATE UNIQUE INDEX uq_model_ab_trials_single_active
       ON model_ab_trials ((1)) WHERE status = 'active';
   ```
2. **`item_enrichments.trial_id` addition (with DB-enforced non-current invariant)**:
   ```sql
   ALTER TABLE item_enrichments
       ADD COLUMN trial_id UUID NULL REFERENCES model_ab_trials(id) ON DELETE SET NULL;
   ALTER TABLE item_enrichments
       ADD CONSTRAINT ck_item_enrichments_trial_non_current
           CHECK (trial_id IS NULL OR is_current = FALSE);
   CREATE UNIQUE INDEX uq_item_enrichments_trial_item
       ON item_enrichments (trial_id, item_id) WHERE trial_id IS NOT NULL;
   CREATE INDEX ix_item_enrichments_trial_created
       ON item_enrichments (trial_id, created_at DESC) WHERE trial_id IS NOT NULL;
   ```
3. **`model_comparison_votes`**:
   ```sql
   CREATE TABLE model_comparison_votes (
       id UUID PRIMARY KEY,
       trial_id UUID NOT NULL REFERENCES model_ab_trials(id) ON DELETE CASCADE,
       item_id UUID NOT NULL REFERENCES items(id) ON DELETE CASCADE,
       baseline_enrichment_id UUID NOT NULL REFERENCES item_enrichments(id) ON DELETE CASCADE,
       candidate_enrichment_id UUID NOT NULL REFERENCES item_enrichments(id) ON DELETE CASCADE,
       presented_order TEXT NOT NULL CHECK (presented_order IN ('baseline_first', 'candidate_first')),
       winner TEXT NOT NULL CHECK (winner IN ('baseline', 'candidate', 'tie', 'both_bad')),
       better_tier_side TEXT NULL CHECK (better_tier_side IN ('baseline', 'candidate', 'same')),
       chosen_tier SMALLINT NULL CHECK (chosen_tier BETWEEN 1 AND 5),
       feedback_event_id UUID NULL REFERENCES feedback_events(id) ON DELETE SET NULL,
       device_id UUID NULL REFERENCES devices(id) ON DELETE SET NULL,
       notes TEXT NULL,
       created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
       CONSTRAINT uq_model_comparison_votes_trial_item UNIQUE (trial_id, item_id)
   );
   CREATE INDEX ix_model_comparison_votes_trial_created
       ON model_comparison_votes (trial_id, created_at DESC);
   ```
4. **Reversible downgrade**: drops `model_comparison_votes`, drops `ix_item_enrichments_trial_created`, `uq_item_enrichments_trial_item`, `ck_item_enrichments_trial_non_current`, and `item_enrichments.trial_id`, then drops `uq_model_ab_trials_single_active` and `model_ab_trials`.

### 6.2 Exhaustive `item_enrichments` Reader/Writer Audit (`D10`)
Adding nullable `trial_id` to `item_enrichments` requires auditing EVERY existing query/write site in `backend/src/smartrss/`:

| Module | Sites | Current Predicate | `1l` Action |
| :--- | :--- | :--- | :--- |
| `sync/service.py` | L528, L1558 | `is_current = TRUE` | Safe via DB `CHECK (trial_id IS NULL OR is_current = FALSE)` |
| `api/routes/items.py` | L332, L486, L703 | `is_current = TRUE` | Safe via DB `CHECK` |
| `search/fts.py` | L409, L607 | `is_current = TRUE` | Safe via DB `CHECK` |
| `feedback/service.py` | L267 | `is_current = TRUE` | Safe via DB `CHECK` |
| `audio/transcript_store.py` | L85 | `is_current = TRUE` | Safe via DB `CHECK` |
| `llm/config_service.py` | L1496, L1617 | `is_current = TRUE` | Safe via DB `CHECK` |
| `llm/eval_runner.py` | L875 | `is_current = TRUE` | Safe via DB `CHECK` |
| `cli.py` | L2162, L2982 | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/cluster_item.py` | L211, L298, L1133, L1390 | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/extract_content.py` | L123, L200 | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/mini_research.py` | L434, L906, L1328, L1396 | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/transcribe_audio.py` | L597 | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/enrich_digest_entry.py` | L374, L682, L893, L977, L1125, L1378 | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/enrich_item.py` | L500, L539, L614, L700, L877, L909, L1660, L1773, L1804, L1929, L1960, L2180, L2257 | `is_current = TRUE` | Safe via DB `CHECK` |
| **`worker/stages/enrich_item.py`** | **L650, L1704** (`prior_enriched` readiness-lag check) | **`is_current` omitted!** | **MUST add `ItemEnrichment.trial_id.is_(None)`** so shadow rows never suppress `readiness_lag_ms`! |
| **`db/sync_log.py`** | **L344** (`_entity_requires_sync`) | Unconditionally returns `("item", obj.item_id)` | **MUST return `None` when `obj.trial_id is not None`** so shadow inserts emit zero `sync_changes`! |

- **Static guard test (`1l-T08`, `D10`)**: AST test scanning `backend/src/smartrss/` asserting every SQL query referencing `ItemEnrichment` includes either `is_current` or `trial_id`.

### 6.3 Shadow Enrichment Pipeline (`worker/stages/shadow_enrich_item.py`, `NFR-OPS-04`)
Added to `CRITICAL_MODULES` (`>= 90%`).

1. **Job type & priority**:
   - Add `"shadow_enrich_item"` to `LLM_JOB_TYPES` in `worker/llm_slot.py` and `jobs/queue.py` (`dedupe_key = f"shadow:{trial_id}:{item_id}"`, `priority = 120`, `max_attempts = 2`).
2. **Enqueue triggers (strictly opt-in, default off)**:
   - Hooked at the end of `run_enrich_item` (after a normal `completed` article enrichment commits) AND on the periodic scheduler tick (selecting recent `<= 72 h` unread/read `content_kind == "article"` items with a current `completed` enrichment whose canonical `model_name` matches `trial.baseline_model` and that lack a shadow row or active job for `trial.id`).
   - Enqueue checks in one query:
     1. An `active` `model_ab_trials` row exists.
     2. `pending_prod_jobs < trial.queue_pause_threshold` (counting `jobs` with `status IN ('queued', 'running') AND job_type <> 'shadow_enrich_item'`).
     3. Today's shadow count (`item_enrichments` with `trial_id = trial.id AND created_at >= date_trunc('day', now() AT TIME ZONE 'UTC')` plus active `queued`/`running` `shadow_enrich_item` jobs for `trial.id`) `< trial.daily_shadow_quota`.
3. **LLM slot claiming & non-starvation (`NFR-OPS-04`, `L9`, `MC-05`)**:
   - In both `run_llm_daemon_loop` and `run_llm_once_slot`, before `claim_next_job`:
     - Check whether an `active` trial exists and `pending_prod_jobs < trial.queue_pause_threshold`.
     - If not (no active trial OR production backlog `>= queue_pause_threshold`), exclude `"shadow_enrich_item"` from `claim_job_types` (capability gating — never claim and release at the head of the queue, `L9`!).
   - Because `priority = 120` is strictly lower than all production jobs (`10`, `50`, `100`), queued shadow jobs automatically execute together in a single burst after production jobs drain (1 model load instead of ping-ponging!).
   - Before invoking `run_shadow_enrich_item`, if `trial.candidate_model != last_seen_llm_config[0]`, unload the previous model under `LOCK_LLM_SLOT` and update `last_seen_llm_config = (trial.candidate_model, trial.candidate_num_ctx)` so the next production job cleanly unloads the candidate model before resuming (`MC-05`).
4. **Execution & Failure Isolation (`L10`, `C1`, `C3`)**:
   - Re-reads `model_ab_trials` row before LLM call; if trial is no longer `active`, completes the job as a clean no-op (`skipped_trial_inactive`) without calling the LLM.
   - Assembles the exact production prompt (`build_enrichment_prompt` with `compute_context_scaled_budgets(trial.candidate_num_ctx)`), reusing the baseline enrichment's `calibration_example_item_ids` (for like-for-like comparison) and active feed instructions, plus full `Y-10` overflow recovery.
   - **Post-I/O re-check (`C1`)**: after the LLM call returns, locks `items` (`FOR SHARE`) and `model_ab_trials` (`FOR SHARE`) before writing; if the item was deleted or `trial.status != 'active'`, discards the LLM output and lease-fences `complete_job` cleanly without inserting a row. Otherwise commits ONLY `ItemEnrichment(item_id=item.id, is_current=False, trial_id=trial.id, status="completed", ...)` + `StageMetric(stage="shadow_enrich_item", ...)` + lease-fenced `complete_job` (strict lock order `items` → `model_ab_trials` → `jobs`, `C10`). Zero `item_tags`, zero `search_vector`, zero `clusters`, zero `sync_changes`!
   - **Cancellation & stage-error parity (`H-08`, `MI-03-F3`)**: inherits `llm_slot.py`'s scoped handler — cancellation releases the job (`('queued', attempts-1)`), while unexpected stage errors count an attempt.
   - **Failure isolation (`L10`)**: If `LLMAdapter` raises an outage/model-missing error during `shadow_enrich_item`, **do NOT trip production `chat_breaker`**. Instead increment `model_ab_trials.consecutive_failures`; on `>= 5` consecutive failures, automatically transition the trial to `status = 'paused'`, set `pause_reason` (redacted via `LLMAdapter._redact`), and cancel remaining `queued` `shadow_enrich_item` jobs for that trial. A successful shadow enrichment resets `consecutive_failures = 0`.

### 6.4 Blind A/B Statistics (`compute_ab_trial_summary` in `domain/bakeoff.py`)
- Given `votes: Sequence[AbVoteRecord]`:
  - `candidate_wins`, `baseline_wins`, `ties`, `both_bad`, `total_votes`, `decisive_votes = candidate_wins + baseline_wins`.
  - `win_rate_decisive = candidate_wins / decisive_votes` (or `None` if `decisive_votes == 0`).
  - `win_rate_ties_split = (candidate_wins + 0.5 * ties) / (decisive_votes + ties)` (or `None` if denominator `0`).
  - **Wilson 95% confidence interval** (`wilson_ci_95(k=candidate_wins, n=decisive_votes, z=1.959963984540054)`):
    ```text
    p̂ = k / n,   denom = 1 + z²/n
    center = (p̂ + z²/(2n)) / denom
    half   = (z * sqrt((p̂(1 - p̂) + z²/(4n)) / n)) / denom
    ci = (max(0.0, center - half), min(1.0, center + half))
    ```
  - **Exact two-sided binomial p-value** (`binom_two_sided_pvalue(k=candidate_wins, n=decisive_votes)` using `math.comb` — zero `scipy` dependency!).
  - `outcome`:
    - `"candidate_preferred"` if `decisive_votes >= min_decisive_votes` (default `20`) and `ci_low > 0.50`
    - `"baseline_preferred"` if `decisive_votes >= min_decisive_votes` and `ci_high < 0.50`
    - `"tie"` if `total_votes >= target_votes` (default `30`) and `ci_low <= 0.50 <= ci_high`
    - `"insufficient_data"` otherwise.
  - `early_stop_ready = outcome in ("candidate_preferred", "baseline_preferred")`.

### 6.5 REST API & Online-Only Compare View (`backend/src/smartrss/api/routes/eval.py`, `frontend/src/components/eval/CompareView.tsx`)
All routes require `get_current_device` (paired Bearer token), strict `Host`/CORS, JSON-only mutations (`ADR 0006`, `NFR-SEC-06`).

| Endpoint | Behavior |
| :--- | :--- |
| `GET /api/v1/eval/trials` | Lists trials ordered by `created_at DESC` with `status`, models/ctx, quotas, `pause_reason`, `shadow_completed_count`, `pending_pairs_count`, `votes_summary` (`win_rate_decisive`, `wilson_ci_95`, `outcome`). |
| `POST /api/v1/eval/trials` | Starts a trial (`candidate_model`, optional `candidate_num_ctx`, `daily_shadow_quota`, `queue_pause_threshold`, `name`, `notes`, `confirm_fit`). Uses the **two-phase `MC-01`/`C1` transaction pattern**: Phase 1 reads `app_settings` baseline snapshot and rolls back before live `list_installed_models(force=True)` + GPU fit validation (reusing `1k`'s `_validate_candidate_against_runtime` — `NFR-SEC-06`); Phase 2 locks `app_settings` (`FOR SHARE`), re-verifies the baseline snapshot did not change concurrently (`409 config_changed`), rejects `candidate == baseline` (`422`), rejects duplicate active trial (`409 trial_already_active` backed by `uq_model_ab_trials_single_active`), and inserts `model_ab_trials` with a fresh 32-byte random `order_salt`. |
| `PATCH /api/v1/eval/trials/{id}` | Pause / resume (`409` if another trial is active) / complete / cancel trial, or update `daily_shadow_quota` / `queue_pause_threshold`. Pausing/completing/cancelling deletes pending `queued` `shadow_enrich_item` jobs for that trial. |
| `GET /api/v1/eval/trials/{id}/next` | Returns `200` with next unvoted pair (or `{pair: null, pending_pairs_count: 0, summary}`). **Blindness guarantee**: `panel_a` and `panel_b` (`BlindPanelDTO`) contain ONLY `tldr`, `takeaways`, `depth_type`, `relevance_tier`, `relevance_rationale`, `research_context` — ZERO `model_name`, `num_ctx`, `enrichment_id`, or timing fields! `presented_order` is computed deterministically via `hmac.new(trial.order_salt, str(item_id), sha256)` (`bit0 == 0` → `baseline_first`, else `candidate_first`). Article payload includes `item_id`, `feed_title`, `title`, `raw_url` (`S4` validated), `published_at`, and plain-text `source_excerpt` (capped at 4,000 chars). |
| `POST /api/v1/eval/trials/{id}/votes` | Accepts `{item_id, choice: "a"\|"b"\|"same"\|"both_bad", better_tier_choice?: "a"\|"b"\|"same", chosen_tier?: 1..5, notes?}`. Locks `items` `FOR UPDATE` → reads `model_ab_trials` + both enrichments → resolves `winner` & `better_tier_side` via `presented_order` → inserts `model_comparison_votes` (`409 already_voted` on duplicate `(trial_id, item_id)`). If `chosen_tier` or `better_tier_choice` resolves to a single tier `1..5`, calls `record_item_feedback_online()` in the same transaction (`C7`, `C10`, emitting `item` sync event) and links `feedback_event_id`. Returns post-vote reveal `{panel_a_model, panel_b_model, winner, recorded_feedback_type, summary}`. |
| `GET /api/v1/eval/trials/{id}/report` | Returns full `AbTrialReport` JSON (including per-vote anonymized records with `item_id`, `winner`, `chosen_tier`, `baseline_tier`, `candidate_tier`, `summary`, per-feed breakdown) consumable by `smartrss eval judge --ab-report` and `smartrss eval decide --ab-report`. |

- **Frontend Compare View (`frontend/src/components/eval/CompareView.tsx`)**:
  - Adds `"compare"` (`Compare`) to `AppView` navigation in `App.tsx`, with a badge showing `pending_pairs_count` when online and an active trial has pairs waiting.
  - When detached/offline (`!isOnline`): displays an explicit `"Compare requires a home LAN connection"` banner (zero outbox queueing).
  - When online:
    - Top bar: active trial selector/status, live progress (`N` votes, win rate + Wilson 95% CI, early-stop banner), and collapsible **Manage Trial** panel (pick installed model from `GET /api/v1/llm/models`, set daily quota, pause/resume/complete).
    - Main area: article title + external link (`safeExternalUrl`, `S4`) + collapsible plain-text excerpt; side-by-side **Option A** and **Option B** cards (TL;DR, takeaways, depth badge, tier + rationale, research context); 4 vote buttons (`A is better`, `B is better`, `Same`, `Both bad`) + optional tier selector (`A's tier`, `B's tier`, `Same`, or `1–5`) + keyboard shortcuts (`a`/`b`/`s`/`x` scoped strictly to `activeView === "compare"`!).
    - Post-vote banner reveals which model was A vs. B and loads the next unvoted pair.

---

## 7. Larger-Model Pairwise Judge & Agreement Gate (`FR-EVAL-05`, `NFR-OPS-04`)

### 7.1 Execution, Hardware Gate & Rubric (`backend/src/smartrss/llm/judge_runner.py`, added to `CRITICAL_MODULES`)
1. **CLI**: `smartrss eval judge --bakeoff <bakeoff_report.json> --dataset <bakeoff_dataset.json> --models <baseline>,<candidate> [--judge-model qwen3.5:122b] [--judge-num-ctx 16384] [--ab-report <ab_report.json> | --trial-id <uuid>] [--kappa-threshold 0.60] [--min-overlap 10] [--out <judge_report.json>] [--max-duration-seconds N]`
2. **Pre-flight gates**:
   - **96 GiB tier gate (`FR-EVAL-05`)**: calls `resolve_gpu_budget()` (env or sysfs); rejects with exit `2` if `gpu_budget_gib is None or gpu_budget_gib < 90.0` (`"Pairwise judge requires a 96+ GiB host; on smaller tiers rely on bake-off + blind A/B or import a report"`).
   - **Installed & fit gate (`NFR-SEC-06`)**: verifies `judge_model` is installed via `list_installed_models(force=True)` and fits at `judge_num_ctx` (`estimate_model_fit().fit_status != "does_not_fit"`).
   - **Exclusive lock (`FR-EVAL-05`, `NFR-OPS-04`)**: ALWAYS acquires `LOCK_LLM_SLOT` exclusively (`--exclusive` is mandatory/implicit; no cooperative mode), logs `eval_exclusive_pause_started` (`command="judge"`, `judge_model`), unloads the currently loaded model before starting, and in `finally` unloads `judge_model` (`unload_models([judge_model])`), logs `eval_exclusive_pause_finished`, and releases `LOCK_LLM_SLOT`.
3. **Versioned Nonce-Fenced Rubric (`JUDGE_RUBRIC_VERSION = "1l-judge-v1"`, `sha256` recorded in report)**:
   - Prompt inputs: article title, bounded source text (`extracted_text` / `raw_summary` + `research_sources` excerpts, capped dynamically to `judge_num_ctx - 2048` tokens), Summary A (`tldr` + `takeaways` + `relevance_tier` + `relevance_rationale`), Summary B (`tldr` + `takeaways` + `relevance_tier` + `relevance_rationale`), all inside distinct nonce-fenced tags (`<untrusted_source_{nonce}>`, `<untrusted_summary_a_{nonce}>`, `<untrusted_summary_b_{nonce}>`).
   - Structured JSON output (`JudgePairwiseOutput`):
     - `faithfulness_winner: Literal["A", "B", "tie"]`
     - `usefulness_winner: Literal["A", "B", "tie"]`
     - `overall_winner: Literal["A", "B", "tie"]`
     - `rationale: str` (`max_length = 400`)
   - Called with `temperature = 0.0`, `max_output_tokens = 512`, `thinking_mode` resolved from `catalog.yaml` (`qwen3.5:122b` → `think_false`).
4. **Dual-Order Position-Bias Cancellation**:
   - Every shared item is judged in **both orders**: `forward` (`A=baseline, B=candidate`) and `reverse` (`A=candidate, B=baseline`).
   - Mapping helper `reconcile_dual_order_verdict(forward_raw, reverse_raw)`:
     - Maps `forward_raw` (`"A"` → `"baseline"`, `"B"` → `"candidate"`, `"tie"` → `"tie"`) and `reverse_raw` (`"A"` → `"candidate"`, `"B"` → `"baseline"`, `"tie"` → `"tie"`).
     - If `forward_mapped == reverse_mapped` → returns `(forward_mapped, consistent=True)`.
     - Otherwise → returns `("inconsistent_tie", consistent=False)`.
   - Reports `position_consistency_rate` for each of `faithfulness`, `usefulness`, and `overall`, plus `wilson_ci_95` on consistent decisive wins (`candidate_wins` vs. `baseline_wins`).

### 7.2 Mandatory Agreement Gate (`evaluate_judge_agreement_gate` in `domain/bakeoff.py`)
To guarantee sufficient item overlap regardless of whether the bake-off runs before or after blind A/B voting:
- `smartrss eval bakeoff-export --include-trial <trial_id>` includes voted items from `<trial_id>` in the exported `BakeoffDataset`; AND
- `smartrss eval judge` accepts `--bakeoff <bakeoff_report.json>` (for judging bake-off pairs & anchoring against HHEM) **plus** `--ab-report <ab_report.json>` or `--trial-id <uuid>` (automatically judging any owner-voted trial pairs not already in the bake-off set using their stored `(baseline_enrichment, candidate_enrichment)` rows so `kappa_vs_ab` always has full overlap against the owner's A/B votes!).

The judge report computes two independent unweighted Cohen's κ scores (`kappa_nominal`):
1. **Judge vs. HHEM (`kappa_vs_hhem`)**:
   - Over items present in both the judge run and the HHEM-scored bake-off report:
     - HHEM pairwise faithfulness label (`hhem_margin = 0.05` default):
       - `"candidate"` if `hhem_cand.overall_score - hhem_base.overall_score >= hhem_margin`
       - `"baseline"` if `hhem_base.overall_score - hhem_cand.overall_score >= hhem_margin`
       - `"tie"` otherwise.
     - Judge faithfulness label: `faithfulness_verdict` mapping `"inconsistent_tie"` → `"tie"`.
   - Requires `n_hhem_shared >= min_overlap` (default `10`) and `kappa_vs_hhem >= kappa_threshold` (default `0.60`).
2. **Judge vs. Owner E-2 Blind A/B (`kappa_vs_ab`)**:
   - Over items present in both the judge run and the owner's A/B votes (`AbTrialReport` or DB `--trial-id`, excluding `both_bad` votes):
     - Owner label: `vote.winner` (`"baseline" | "candidate" | "tie"`).
     - Judge label: `overall_verdict` mapping `"inconsistent_tie"` → `"tie"`.
   - Requires `n_ab_shared >= min_overlap` (default `10`) and `kappa_vs_ab >= kappa_threshold` (default `0.60`).
3. **Gate outcome**:
   - `agreement_gate_passed = hhem_gate_ok and ab_gate_ok`.
   - Whenever `agreement_gate_passed` is `False`, `gate_failure_reasons` lists the exact failing anchor(s) and κ/overlap numbers, and `evaluate_promotion_decision()` ignores the judge's preference completely (`FR-EVAL-05`).

---

## 8. Decision Rule & Catalog Decision Records (`FR-EVAL-06`)

### 8.1 Pure Promotion Rule (`evaluate_promotion_decision` in `domain/bakeoff.py`)
Implements investigation §6.4 deterministically:

| Gate | Requirement |
| :--- | :--- |
| **G1 — Validity** | Candidate `schema_valid_rate >= baseline.schema_valid_rate`, `digest_id_contract_pass_rate >= baseline.digest_id_contract_pass_rate`, and `invented_url_rate <= baseline.invented_url_rate` (default tolerance `0.0`). |
| **G2 — Throughput Headroom** | Candidate `headroom.within_budget is True` (daily volume × p50 fits within available daily GPU minutes after whisper). |
| **G3 — Faithfulness (HHEM)** | Bake-off report includes pinned HHEM scores (`model_revision` non-empty); candidate `mean_overall_score >= baseline.mean_overall_score - 0.02` and `below_threshold_item_share <= baseline.below_threshold_item_share + 0.02`. |
| **G4 — Preference (E-2 / gated E-3)** | **Path A**: Blind A/B `decisive_votes >= 20` AND `wilson_ci_95.low > 0.50`; **OR Path B**: Blind A/B `outcome == "tie"` (`total_votes >= 30`, CI straddles `0.50`) AND Judge `agreement_gate_passed is True` AND Judge `decisive_votes >= 20` AND Judge `wilson_ci_95.low > 0.50`. |

- **Verdict**:
  - `"promote"` iff `G1 ∧ G2 ∧ G3 ∧ G4` all pass.
  - `"keep_baseline"` if any of `G1`, `G2`, `G3` fails, OR blind A/B prefers baseline (`wilson_ci_95.high < 0.50`), OR blind A/B is a tie and gated judge does not prefer candidate.
  - `"inconclusive"` if `G1 ∧ G2 ∧ G3` pass but blind A/B has `"insufficient_data"` (or is a tie with no gated judge report).

### 8.2 Decision Record CLI & Catalog Integration (`smartrss eval decide`)
- **CLI**: `smartrss eval decide --tier 96|32|16 --baseline <model> --candidate <model> --bakeoff <path> --ab-report <path> [--judge <path>] --out-record <docs/evaluations/YYYY-MM-DD-....md> [--apply-catalog] [--catalog backend/src/smartrss/llm/catalog.yaml]`
- Writes a human-readable Markdown decision record containing:
  - Tier, baseline/candidate models & `num_ctx`, date, verdict (`promote` / `keep_baseline` / `inconclusive`).
  - Gate-by-gate table (`G1`–`G4`) with exact metrics, Wilson 95% CIs, noise floor (`κ_self`), and judge agreement κ values.
  - Report provenance table: file path, `schema_version`, SHA-256 digest of each JSON report, HHEM pinned model+revision, judge rubric version+SHA.
- With `--apply-catalog`:
  - Updates `candidate.eval_report = <repo-relative path to out_record>` in `catalog.yaml` (using `_IndentedSafeDumper` so `1k-T13` stdlib preset parity stays intact, validated by `CatalogFile`).
  - Promotes `candidate.status = "vetted"`, updates `status_date = today`, adds `tier` to `recommended_for_tiers` (removing `tier` from the previous tier preset model's `recommended_for_tiers`), and updates `presets[tier].recommended_model` + `provisional = False` (on 96 GiB) **ONLY when `verdict == "promote"`**. If `--promote` is requested when `verdict != "promote"`, exits non-zero (`exit 1`) without mutating `catalog.yaml`.

---

## 9. CLI & Configuration Summary

### 9.1 New/Extended `smartrss eval` Subcommands (`backend/src/smartrss/cli.py`)
| Command | Purpose |
| :--- | :--- |
| `smartrss eval bakeoff-export` | Export stratified zero-label `BakeoffDataset` (`1l-bakeoff-v1`) with frozen production calibration (`--calibration production\|off`) and daily volume snapshot. |
| `smartrss eval bakeoff` | Run zero-mutation objective bake-off across `--models a,b[,c]` with self-consistency noise floor, `LOCK_LLM_SLOT` cooperation/`--exclusive`, and optional inline `--hhem`. |
| `smartrss eval hhem` | Score an existing `BakeoffReport` against `eval-hhem` (CPU, pinned HHEM-2.1-open) and write an updated report. |
| `smartrss eval compare` | Extended: auto-detects `"1g-eval-v1"` vs. `"1l-bakeoff-v1"` reports and prints side-by-side deltas. |
| `smartrss eval ab-report` | Export `AbTrialReport` JSON (or Markdown table) for a blind A/B trial from PostgreSQL (`--trial-id` or latest active/completed trial). |
| `smartrss eval judge` | Run exclusive dual-order pairwise judge (96+ GiB tier only) with mandatory HHEM + owner A/B κ agreement gate. |
| `smartrss eval decide` | Evaluate §6.4 decision rule, write Markdown decision record under `docs/evaluations/`, and optionally update `catalog.yaml`. |

### 9.2 New Level-1 Environment Variables (`.env.example` & `config.py`)
| Env Var | Default | Purpose |
| :--- | :--- | :--- |
| `HHEM_BASE_URL` | `""` *(disabled)* | Internal URL for opt-in `eval-hhem` container (e.g., `http://eval-hhem:8180`). |
| `HHEM_TIMEOUT_SECONDS` | `120` | Per-batch HTTP timeout for `HhemClient`. |
| `EVAL_DAILY_GPU_HOURS_BUDGET` | `4.0` | Default daily GPU hours budget for bake-off headroom math (`1l-Q3`). |
| `EVAL_DEFAULT_JUDGE_MODEL` | `qwen3.5:122b` | Default pairwise judge model on 96+ GiB hosts. |

---

## 10. Verification & Test Plan (`T2`, `T3`, `T8`, `T9`)

### 10.1 Critical Modules Added to `scripts/check-critical-coverage.py` (`>= 90%` Branch+Line Gate, `T3`)
Add these 5 new `1l` modules to `CRITICAL_MODULES` (bringing the gate from 47 → **52** modules):
1. `src/smartrss/domain/bakeoff.py` (stratification, invented-URL detection, digest ID contract checks, Cohen's κ, Wilson 95% CI, exact binomial p-value, HHEM chunking/aggregation, dual-order judge reconciliation, agreement gate, §6.4 decision rule)
2. `src/smartrss/llm/bakeoff_runner.py` (zero-mutation bake-off runner, noise floor, `LOCK_LLM_SLOT` cooperation/exclusive pause logging, `SIGTERM` release)
3. `src/smartrss/llm/hhem_client.py` (bounded internal HTTP client for `eval-hhem`, pinned revision validation)
4. `src/smartrss/llm/judge_runner.py` (96 GiB gate, exclusive lock + unload, dual-order judge, agreement gate)
5. `src/smartrss/worker/stages/shadow_enrich_item.py` (shadow enrichment stage, queue-depth pause gate, daily quota, isolated failure counter, zero sync/tag/FTS side effects)

Plus existing `src/smartrss/worker/llm_slot.py`, `src/smartrss/db/sync_log.py`, `src/smartrss/worker/stages/enrich_item.py`, and `src/smartrss/llm/adapter.py` remain `>= 90%`.

### 10.2 Recorded Fixture Provenance Plan (`T8`)
Record verbatim fixtures from `loveland` into `backend/tests/fixtures/llm/` (documented in `backend/tests/fixtures/llm/README.md`) during implementation:
- `ollama_ps.json`: verbatim `GET /api/ps` response from Ollama on `loveland`.
- `ollama_judge_pair.json`: verbatim `POST /api/chat` structured `JudgePairwiseOutput` response from `qwen3.5:122b` on `loveland`.
- `hhem_health.json` & `hhem_score.json`: verbatim `GET /health` and `POST /score` responses from the pinned `eval-hhem` container running on `loveland` (`vectara/hallucination_evaluation_model@de9a5e6b…`).

### 10.3 Mandatory Test Matrix (`1l-T01`–`1l-T16`)
| Test ID | Layer | Invariant / Behaviour Proven |
| :--- | :--- | :--- |
| **`1l-T01`** | Unit | Stratified sampling (`select_stratified_bakeoff_cases`) respects `max_per_feed`, depth strata, digest inclusion, and determinism by `seed`; invented-URL detector catches fabricated URLs while allowing canonicalized source/research/digest links; digest ID contract catches missing/extra/duplicate IDs. |
| **`1l-T02`** | Unit | Statistics math: quadratic-weighted κ, nominal κ, Wilson 95% CI (including `0/10`, `10/10`, `25/50`, `35/45`), exact two-sided binomial p-value, early-stop classification, and daily GPU headroom (subtracting whisper daily GPU minutes). |
| **`1l-T03`** | Unit | HHEM chunking (`chunk_source_for_hhem` windowing, overlap, `max_chunks=16` cap) and per-claim max-over-chunks aggregation; `HhemClient` enforces `follow_redirects=False`, `trust_env=False`, 1 MiB response cap, batch cap `<= 64`, and pinned `model_revision` recording (`S2`, `S5`). |
| **`1l-T04`** | Unit | Dual-order judge reconciliation (`(A,B)` + `(B,A)` consistent wins vs. `inconsistent_tie` on flips), judge agreement gate (fails if either `κ_hhem < 0.6`, `κ_ab < 0.6`, or overlap `< 10`; passes only when both pass), and §6.4 `evaluate_promotion_decision` across all 4 gates (`G1`–`G4`, including E-2 win, E-2 tie + gated judge win, E-2 tie + ungated judge blocked, validity/headroom/HHEM failure). |
| **`1l-T05`** | Integration (PG16) | `0012_milestone_1l_model_evaluation` upgrade + downgrade + re-upgrade cleanly; `ck_item_enrichments_trial_non_current` rejects `INSERT` of `(trial_id NOT NULL, is_current=TRUE)` with `CheckViolation`; `uq_model_ab_trials_single_active` rejects a second concurrent `active` trial; `uq_item_enrichments_trial_item` and `uq_model_comparison_votes_trial_item` enforce uniqueness. |
| **`1l-T06`** | Integration (PG16) | `smartrss eval bakeoff-export` exports stratified recent articles + digests with frozen production calibration examples (`Q-G`) and `--calibration off`, plus measured `DailyVolumeSnapshot` from `item_enrichments` and `stage_metrics`. |
| **`1l-T07`** | Integration (PG16) | `smartrss eval bakeoff` zero-mutation proof (all table row counts unchanged before/after), self-consistency noise floor (`pass_1` vs. `pass_2`), `LOCK_LLM_SLOT` cooperative yield + `--exclusive` pause start/end logs (`NFR-OPS-04`), slot-held unload between models (`MC-05`), `SIGTERM` clean release + partial report (`L2`), and extended `eval compare` on bake-off reports. |
| **`1l-T08`** | Static + Integration (PG16) | **`D10` shadow isolation**: AST guard confirms every `ItemEnrichment` query filters `is_current` or `trial_id`; end-to-end integration proves a shadow enrichment NEVER appears in `/api/v1/sync/pull`, `/api/v1/sync/bootstrap`, `/api/v1/items`, FTS `/api/v1/search`, `cluster_item`, `re-enrich-estimate`, or `readiness_lag_ms`, and emits **zero** `sync_changes` rows. |
| **`1l-T09`** | Integration (PG16) | `shadow_enrich_item` worker stage & non-starvation (`NFR-OPS-04`, `L9`, `L10`): pauses enqueue and claim when `pending_prod_jobs >= queue_pause_threshold`; enforces `daily_shadow_quota`; drains production jobs before shadow burst (priority `120`); unloads/switches models cleanly; 5 consecutive candidate failures auto-pause the trial WITHOUT opening production `chat_breaker`. |
| **`1l-T10`** | Integration (PG16) | Blind A/B REST API (`/api/v1/eval/trials*`): paired auth (`401`), installed-only & fit validation (`422`/`409`, `NFR-SEC-06`), `GET .../next` strips all model/enrichment/timing identifiers and preserves deterministic HMAC order across reloads, `POST .../votes` maps A/B through `presented_order`, prevents double voting (`409`), records an ordinary `FeedbackEvent` + `item` sync event on tier pick (`C7`, `C10`), and returns post-vote reveal + `AbTrialReport`. |
| **`1l-T11`** | Integration (PG16) | `smartrss eval judge` integration: rejects `< 90 GiB` tier (`exit 2`), holds exclusive `LOCK_LLM_SLOT` with pause start/end logs, runs both `(A,B)` and `(B,A)` orders against recorded `ollama_judge_pair.json`, unloads judge model in `finally`, and enforces agreement gate against both HHEM and A/B votes. |
| **`1l-T12`** | Unit + Integration | `smartrss eval decide`: writes Markdown decision record with report SHA-256s; `--apply-catalog` updates `eval_report` and preserves `1k-T13` stdlib preset parity; refuses `--promote` when any §6.4 gate fails; promotes `status: vetted` + tier preset when all 4 gates pass. |
| **`1l-T13`** | Integration (PG16 + Docker) | Restore drill (`scripts/restore-drill.sh`, `T9`): verifies `model_ab_trials`, `model_comparison_votes`, and `item_enrichments.trial_id` survive backup/restore with exact row counts. |
| **`1l-T14`** | Frontend (Vitest) | `CompareView`: renders detached LAN-only notice offline; renders blind Option A / Option B cards with zero model names pre-vote; renders untrusted text safely (no XSS, `safeExternalUrl`); submits vote + optional tier pick; reveals models post-vote; advances to next pair; supports trial start/pause/complete. |
| **`1l-T15`** | Frontend (Playwright E2E) | End-to-end Compare workflow: paired browser opens Compare tab → votes on a blind pair with tier pick → sees reveal + updated Wilson CI → reloads cleanly with zero duplicate votes. |
| **`1l-T16`** | Live (`pytest -m live_llm`) | Live run on `loveland`: (a) `eval-hhem` CPU container scores a 50-item bake-off sample within `mem_limit: 2g` and reproduces within `0.001`; (b) bake-off re-run on `qwen3.5:35b-a3b-q8_0` reproduces within noise floor; (c) first decision record (`qwen3.5:35b-a3b-q8_0` vs. `qwen4:35b-a3b`, 96 GiB) generated and linked from `catalog.yaml`. |

---

## 11. Open Design Questions for the Project Owner

1. **`1l-Q1` — HHEM-2.1-open weight loading inside `eval-hhem` container**:
   - **Option A (Recommended)**: Load pinned `model.safetensors` (`vectara/hallucination_evaluation_model@de9a5e6b…`) directly into `transformers.T5ForTokenClassification` (`google/flan-t5-base@7bcac572…`) with **`trust_remote_code=False`** and `local_files_only=True` during scoring (after an explicit one-time weight download into `hhem_cache`).
   - **Option B**: Load via `AutoModelForSequenceClassification.from_pretrained(..., revision=..., trust_remote_code=True)`.
2. **`1l-Q2` — Blind A/B shadow enrichment & Compare UI scope**:
   - **Option A (Recommended)**: Scope `FR-EVAL-04` shadow enrichment and the Compare UI to `content_kind == "article"` items (side-by-side TL;DR + takeaways + tier + rationale), while digests are evaluated via `FR-EVAL-01`/`02` bake-off + HHEM + `1i`'s `digest-run` harness.
   - **Option B**: Include `digest`/`podcast` items in shadow enrichment and add a second multi-entry Compare UI layout.
3. **`1l-Q3` — Default daily GPU-hours budget for bake-off headroom (`FR-EVAL-02`)**:
   - **Option A (Recommended)**: Default `EVAL_DAILY_GPU_HOURS_BUDGET = 4.0` hours/day (`240` min/day minus measured `transcribe_audio` daily GPU minutes), overridable via `--daily-gpu-hours-budget`.
   - **Option B**: Require `--daily-gpu-hours-budget` explicitly on every bake-off run.
