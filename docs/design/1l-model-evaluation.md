# Component Design — Milestone `1l`: Model Evaluation

> **Status:** **Implemented & Approved** *(implementation **Approved** by the project owner 2026-12-07 after implementation review [`EV-01`–`EV-19`](../reviews/2026-12-06-1l-implementation-review.md) and follow-ups `EV-01-F1`, `EV-01-F2`, `EV-02-F1`, `EV-03-F1`, `EV-04-F1`, `EV-05-F1`, `EV-18-F1` Verified over 2 passes, with `EV-14` and `EV-15` accepted as residual risks; design **Approved** 2026-12-06 by project owner; design review [Verified](../reviews/2026-12-06-1l-design-review.md) — `ME-01`–`ME-19` and follow-ups `ME-01-F1`, `ME-02-F1`, `ME-02-F2`, `ME-06-F1` resolved over 2 passes; owner decisions recorded in §11; implemented 2026-12-06 on `milestone/1l`)*
> **Requirements Covered:** `FR-EVAL-01`–`FR-EVAL-06`, `NFR-OPS-04`, `NFR-SEC-06` ([docs/requirements.md](../requirements.md) §4.10, §5, §6)
> **Background & Approved Decisions:** [docs/investigations/2026-12-05-llm-model-selection-and-evaluation.md](../investigations/2026-12-05-llm-model-selection-and-evaluation.md) (§5.2, §6, §8.1 `X-L0`, §10.2–§10.4)
> **Dependencies:** Builds on Milestone `1g` ([`1g-feedback-and-evaluation.md`](1g-feedback-and-evaluation.md)), Milestone `1h` ([`1h-digests-newsletters-and-podcasts.md`](1h-digests-newsletters-and-podcasts.md)), Milestone `1i` ([`1i-podcast-audio-and-transcripts.md`](1i-podcast-audio-and-transcripts.md)), and Milestone `1k` ([`1k-model-catalog-and-settings.md`](1k-model-catalog-and-settings.md))
> **Related ADRs:** [ADR 0001](../decisions/0001-tech-stack-and-container-topology.md), [ADR 0003](../decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md), [ADR 0004](../decisions/0004-sync-watermark-aggregates-and-restore-epoch.md), [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md), [ADR 0008](../decisions/0008-opt-in-eval-classifier-profile.md) *(Accepted)*

---

## 1. Scope, Boundaries & Key Design Decisions

### 1.1 In Scope for `1l`
1. **Frozen, Stratified, Zero-Label Bake-Off Dataset (`FR-EVAL-01`)**:
   - `smartrss eval bakeoff-export` exports recent non-muted, non-unsubscribed items stratified by feed, `content_kind`, and `depth_type`, including both standard articles and `1h`/`1i` digest/podcast items with frozen deterministic entry lists.
   - Freezes per-case calibration examples (`Q-G`) using production `select_calibration_examples(...)` at export time (or `[]` with `--calibration off`), freezes the active prompt templates & Interest Profile snapshot (`ME-07`), scales the extracted-text cap to `--max-num-ctx` (`ME-08`), and captures a measured daily volume snapshot from `stage_metrics` (`ME-04`).
   - Zero labels required; portable JSON (`schema_version = "1l-bakeoff-v1"`); every candidate model sees the identical frozen prompt inputs.
2. **Objective Bake-Off Runner & Self-Consistency Noise Floor (`FR-EVAL-02`, `NFR-OPS-04`)**:
   - `smartrss eval bakeoff --dataset <path> --models a,b[,c]` reuses `1g`'s zero-mutation runner and `LOCK_LLM_SLOT` rules: cooperative per-case yield is permitted **only** when every evaluated model canonically matches the active production model at its active `num_ctx`; evaluating any non-active model or alternate context requires `--exclusive` so two chat models are never co-loaded (`ME-01`). `--exclusive` logs structured pause start/end events and unloads every candidate before releasing `LOCK_LLM_SLOT`.
   - Runs a 2-pass self-consistency noise floor (`M_base` pass 1 vs. pass 2 on identical inputs) covering tier agreement, validity, and HHEM faithfulness (`ME-09`) alongside stored-baseline comparison.
   - Reports all investigation §6.1 metrics: **validity** (schema rate, parse retries, enum/range violations, `1h` digest ID contract, invented URLs, output truncation), **behaviour** (tier histogram, tier-5 share, exact/±1/quadratic-weighted κ vs. baseline & noise floor, depth shift, verbosity/takeaway stats), **cost & headroom** (`p50`/`p95` latency, prefill/generation tok/s, cold load time, peak VRAM+GTT via sysfs or Ollama `/api/ps` `ME-18`, and daily volume headroom after whisper), and optional **HHEM faithfulness**.
   - Extends `smartrss eval compare` to diff both `1g-eval-v1` reports and `1l-bakeoff-v1` reports (flagging prompt/profile SHA mismatches, `ME-07`).
3. **Opt-In Faithfulness Classifier (`FR-EVAL-03`, HHEM-2.1-open, [ADR 0008](../decisions/0008-opt-in-eval-classifier-profile.md))**:
   - Dedicated opt-in Docker Compose profile `eval` (`eval-hhem` container, CPU-only, `mem_limit: 2g`, `read_only: true`, rebuildable `hhem_cache` volume, never started by default `make up`).
   - Production `api`/`worker`/`web`/`db` images and `backend/pyproject.toml` remain completely untouched (zero `torch`/`transformers` in production).
   - Pinned Hugging Face commit SHAs for `vectara/hallucination_evaluation_model` (`de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8`) and `google/flan-t5-base` (`7bcac572ce56db69c1ea7c8af255c5d7c9672fc2`), loaded directly into `T5ForTokenClassification` from `model.safetensors` with **zero `trust_remote_code=True`** (`1l-Q1` Option A, approved 2026-12-06) and deterministic overlapping source chunking.
   - Wired via `smartrss eval hhem` and `smartrss eval bakeoff --hhem`.
4. **Blind A/B Shadow Enrichment, Votes & Online-Only Compare View (`FR-EVAL-04`, `NFR-OPS-04`, `D10`)**:
   - Database tables `model_ab_trials` (singleton active trial) and `model_comparison_votes` (recording `item_was_read` for read/unread stratification `ME-11`), plus nullable `item_enrichments.trial_id` (`ON DELETE RESTRICT`, `ME-04`) and `item_enrichments.baseline_enrichment_id` (`ME-02`) with DB-enforced `CHECK (trial_id IS NULL OR (is_current = FALSE AND baseline_enrichment_id IS NOT NULL))` and complete ORM + raw-SQL `D10` call-site isolation (`ME-04`).
   - Scoped to `content_kind == "article"` items (`1l-Q2` Option A, approved 2026-12-06).
   - New lowest-priority (`120`) LLM job type `shadow_enrich_item` (default off; enqueued strictly in scheduler-tick bursts when a trial is `active`, `ME-14`/`ME-17`), gated on claimable production LLM queue depth (`ME-05`), production `chat_breaker` closed (`ME-06`), daily quota (`default 10`), candidate-only failure counter (`ME-06`, `L10`), and slot-held model unload (`MC-05`).
   - Level-2 model/context changes (`PATCH /api/v1/llm/config` and `/revert`) succeed and auto-pause any active trial in the same transaction (`ME-02`, owner decision 2026-12-06); resume requires the effective `(model, num_ctx)` to match the trial's baseline again.
   - Online-only authenticated `/api/v1/eval/trials/*` API stripping all model/runtime identifiers from unvoted pairs (deterministic HMAC order, opaque `pair_token` preventing stale-row voting `ME-02`, unread-first ordering `ME-11`) and a **Compare** view in the React SPA.
   - Optional tier picks record an ordinary `FeedbackEvent` using `1g`'s absolute mapping (tier 3–5 → `thumbs_up`, tier 1–2 → `thumbs_down`), preserving any existing thumbs vote on the item without overwriting it (`ME-03`, owner decision 2026-12-06).
   - Report calculates decisive win rate, ties-split win rate, Wilson 95% confidence interval (`(0.0, 1.0)` at `n = 0`), exact two-sided binomial p-value, read/unread split, and early-stop readiness.
5. **Larger-Model Pairwise Judge Behind Agreement Gate (`FR-EVAL-05`, `NFR-OPS-04`)**:
   - `smartrss eval judge` runs a pairwise judge (default `qwen3.5:122b`, configurable, restricted to `>= 90 GiB` GPU tier) in `--exclusive` mode only, logging pause start/end and unloading the judge in `finally`.
   - Scores faithfulness and usefulness against the source text in **both orders** `(A,B)` and `(B,A)` under a fixed versioned nonce-fenced rubric (`1l-judge-v1`), turning position flips into explicit `inconsistent_tie` outcomes.
   - Enforces the agreement gate: judge preference counts toward a decision **only** when unweighted Cohen's κ against **both** HHEM faithfulness differences and owner E-2 blind A/B votes is defined (`not None`) and `>= --kappa-threshold` (default `0.60`) over `>= --min-overlap` (default `30`, `ME-10`).
6. **Decision Rule & Catalog Decision Records (`FR-EVAL-06`)**:
   - Pure §6.4 decision evaluator (`evaluate_promotion_decision`) using measured baseline noise floors for `G1` and `G3` (`ME-09`) and `smartrss eval decide` CLI (run from a git checkout, `ME-12`) generating Markdown decision records under `docs/evaluations/` and updating `backend/src/smartrss/llm/catalog.yaml` (`eval_report` link; `status`/`presets` only when all §6.4 gates pass).
   - **First Decision Record (Milestone Deliverable, `ME-19`, owner decision 2026-12-06)**: implementation approval requires one real decision record (`qwen3.5:35b-a3b-q8_0` vs. `qwen4:35b-a3b`, 96 GiB tier) written through the real `1l` workflow with the evidence available at review time; its verdict may be `inconclusive`, with a conclusive promotion/keep record following later as an ordinary catalog update once enough owner blind A/B votes accumulate.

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
| **`1l-D01`** | **Freeze per-case calibration examples, prompt templates, and Interest Profile inside `BakeoffDataset` (`ME-07`, `ME-08`)** | Guarantees every candidate model and every future re-run evaluates the exact same prompt (`Q-G`), even if templates, Interest Profile, or feedback change later. `--max-num-ctx` scales the exported source-text cap so high-context bake-offs match production. |
| **`1l-D02`** | **True 2-pass self-consistency noise floor covering tiers, validity, and HHEM (`ME-09`)** | Running `M_base` twice on identical frozen inputs isolates stochastic variance (`κ_self` plus pass-to-pass spread `Δ_noise` for validity `G1` and faithfulness `G3`), while reporting `stored vs. pass_1` drift separately. |
| **`1l-D03`** | **Direct `T5ForTokenClassification` loading of pinned HHEM `model.safetensors` (`1l-Q1` Option A, ADR 0008)** | Verified from `vectara/hallucination_evaluation_model@de9a5e6b`'s 30-line `modeling_hhem_v2.py`: it wraps standard `T5ForTokenClassification` (`google/flan-t5-base@7bcac572`). Direct loading eliminates `trust_remote_code=True`, enforces `truncation=True, max_length=1024`, and enables `local_files_only=True` at scoring time. |
| **`1l-D04`** | **Per-claim max-over-chunks HHEM aggregation; `G3` gated on takeaways & digest gists (`EV-18`, owner decision 2026-12-06)** | A single factual claim in a takeaway or digest gist need only be supported by the chunk of a long article where that fact appears; averaging across non-relevant chunks would falsely penalize long articles. Per owner decision 2026-12-06 (`EV-18`), whole-article TL;DRs often span multiple 320-word chunks and score artificially low even when accurate, so `G3` gates strictly on takeaway and digest-gist claims (`mean_takeaway_score` and `below_threshold_claim_share`), while `tldr_score` / `mean_tldr_score` remain reported as informational only. |
| **`1l-D05`** | **Shadow rows live in `item_enrichments` with DB-enforced `is_current = FALSE`, `baseline_enrichment_id`, `ON DELETE RESTRICT`, and ORM+SQL `D10` guard (`ME-02`, `ME-04`)** | Reuses `ItemEnrichment`'s 25-column schema without duplication; `CHECK (trial_id IS NULL OR (is_current = FALSE AND baseline_enrichment_id IS NOT NULL))`, `ON DELETE RESTRICT`, `sync_log.py` bypass, `jobs/metrics.py` `trial_id IS NULL` filter, `enrich_item.py` `prior_enriched` filter, and ORM+raw-SQL static guard prevent any shadow leakage. |
| **`1l-D06`** | **Single-model-loaded bake-off invariant (`ME-01`) & scheduler-batched priority-`120` shadow enrichment (`ME-05`, `ME-06`, `ME-14`)** | Cooperative bake-offs run only on the active model at active `num_ctx`; non-active models require `--exclusive` with unload before/after. Shadow enrichment enqueues in scheduler-tick bursts (`FOR UPDATE` quota check, `ME-17`), gates on claimable production LLM jobs (`ME-05`) and closed `chat_breaker` (`ME-06`), and counts only candidate-specific failures toward auto-pause (`L10`). |
| **`1l-D07`** | **Deterministic server-side HMAC panel order + stripped blind DTO + opaque `pair_token` (`ME-02`, `ME-11`)** | `presented_order` is derived via HMAC-SHA256 of `(trial_id, item_id)` with per-trial `order_salt`; unvoted `GET .../next` strips all model/enrichment/timing identifiers and binds an HMAC `pair_token` verified on `POST .../votes` (`409 pair_changed`). **Inherent blindness limit (`ME-11`)**: because the baseline panel is the item's current enrichment, the owner may recognize it on items already read in the reader or local cache; Compare therefore serves unread items first and records `item_was_read` so reports display both all-votes and unread-only win rates. |
| **`1l-D08`** | **Wilson 95% CI on decisive votes + exact binomial p-value (`ME-10`)** | Well-behaved for small `n = 10..50` and boundary proportions (`0%`/`100%`), defined as `(0.0, 1.0)` at `n = 0`; ties-split win rate is reported alongside decisive win rate. |
| **`1l-D09`** | **Strict dual-order judge with `inconsistent_tie` + dual-anchor κ gate (`ME-10`)** | Both `(A,B)` and `(B,A)` orders must agree for a win; flips become `inconsistent_tie`. Judge verdicts unlock only when **both** `κ(judge_faithfulness, hhem)` and `κ(judge_overall, owner_ab)` are defined (`not None`) and `>= 0.60` over `>= 30` shared items each; G4 Path B evaluates judge `decisive_votes >= 20` over the frozen bake-off item set. |

---

## 2. Pre-Design Verification on `loveland` (2026-12-06)

Before finalizing this spec, we verified the live runtime and upstream model artifacts on `loveland`:
1. **Installed Ollama models (`127.0.0.1:11434`)**: confirmed `qwen3.5:35b-a3b-q8_0` (baseline), `qwen4:35b-a3b` (first bake-off candidate), and `qwen3.5:122b` (default pairwise judge) are installed on `loveland` alongside `32 GiB` and `16 GiB` candidates (`qwen3.6:35b`, `gemma4:26b`, `qwen3.5:9b`, `gemma4:12b`, `gpt-oss:20b`, `llama3.2:3b`).
2. **HHEM-2.1-open pinned upstream inspection** (`https://huggingface.co/api/models/vectara/hallucination_evaluation_model`):
   - Exact model commit SHA: **`de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8`** (`lastModified: 2026-10-06T18:53:37Z`).
   - Exact foundation commit SHA (`google/flan-t5-base`): **`7bcac572ce56db69c1ea7c8af255c5d7c9672fc2`**.
   - Audited `configuration_hhem_v2.py` and `modeling_hhem_v2.py` verbatim:
     - Prompt format: `"<pad> Determine if the hypothesis is true given the premise?\n\nPremise: {text1}\n\nHypothesis: {text2}"`.
     - Architecture: `T5ForTokenClassification` initialized from `google/flan-t5-base`, weights stored in `model.safetensors` under `t5.*`, score = `softmax(outputs.logits[:, 0, :], dim=-1)[:, 1]` (`id2label = {"0": "hallucinated", "1": "consistent"}`).
     - **Bug avoided**: Vectara's `predict()` calls `tokenizer(..., padding=True)` with **no `truncation=True` or `max_length`**, which causes `O(L^2)` memory blow-up on long news articles. Our `eval-hhem` service enforces explicit chunking + `truncation=True, max_length=1024`.
3. **Implementation-time empirical verification (`X-L2`)**: during implementation, build `--profile eval` on `loveland`, score the 50-item bake-off sample with `eval-hhem`, verify CPU wall time and peak container RSS stay well within `mem_limit: 2g`, and record verbatim contract fixtures (`hhem_health.json`, `hhem_score.json`, `ollama_judge_pair.json`, `ollama_ps.json`) per `T8`.

---

## 3. Security Boundaries & Guardrails (`NFR-SEC-06`, `NFR-OPS-04`, `S1`–`S6`)

| Guardrail | Enforcement in `1l` |
| :--- | :--- |
| **`NFR-SEC-06` Installed-only trials & evaluation** | `POST /api/v1/eval/trials`, `smartrss eval bakeoff`, and `smartrss eval judge` validate every target model against a live (`force=True`) runtime probe (`list_installed_models`), reject embedding models and path-like strings with `422`, enforce GPU fit rules (env budget `does_not_fit` hard-blocked; detected `does_not_fit`/`tight`/`unknown` require explicit `confirm_fit`), and NEVER call pull/delete/create APIs. |
| **`NFR-SEC-03` Untrusted content & prompt delimitation** | The pairwise judge prompt wraps article source text, summary A, and summary B inside unique per-call nonce-fenced XML tags (`<untrusted_source_{nonce}>`, `<untrusted_summary_a_{nonce}>`, `<untrusted_summary_b_{nonce}>`) with an explicit instruction-ignoring security rule. The Compare UI renders all LLM text (TL;DR, takeaways, rationale, research context, article excerpt) strictly as React text nodes (never `dangerouslySetInnerHTML`) and validates external article links through `safeExternalUrl()` (`S4`). |
| **`S1` Zero remote code execution in `eval-hhem`** | `eval-hhem` loads `model.safetensors` directly into `transformers.T5ForTokenClassification` with pinned HF commit SHAs (`de9a5e6b…` / `7bcac572…`), `strict=True`, and `trust_remote_code=False`. Scoring mode runs with `local_files_only=True` after explicit weight download into the `hhem_cache` volume ([ADR 0008](../decisions/0008-opt-in-eval-classifier-profile.md)). |
| **`S2` Internal HTTP client boundary** | `HhemClient` (`backend/src/smartrss/llm/hhem_client.py`) follows the same operator-configured internal transport boundary as `LLMAdapter` and `TranscriberAdapter`: `follow_redirects=False`, `trust_env=False`, `MAX_HHEM_RESPONSE_BYTES = 1 MiB` streaming cap, explicit `HHEM_BASE_URL` env var (empty = disabled). `eval-hhem` binds only to Docker internal network port `8180` (never published on `0.0.0.0`). |
| **`S3` Zero secret leakage** | `HHEM_BASE_URL`, `LLM_API_KEY`, and `DATABASE_URL` are never written into `BakeoffDataset`, `BakeoffReport`, `AbTrialReport`, `JudgeReport`, or Markdown decision records. CLI commands read DB URLs strictly from environment variables (`--database-url-env` / `DATABASE_URL`). |
| **`S5` / `S6` Bounded request/payload caps** | `eval-hhem` `/score` enforces `len(pairs) <= 64`, `len(premise) <= 8_192` chars, `len(hypothesis) <= 2_048` chars, `max_length = 1024` tokens, and `max_chunks = 16` per item. Bake-off dataset caps `extracted_text` at `max_extracted_chars = max(24_000, compute_context_scaled_budgets(supported_max_num_ctx).max_article_content_tokens * 5)` (`ME-08`) and `raw_summary <= 32_768` chars. CLI report loaders (`compare`, `hhem`, `judge`, `decide`) enforce `MAX_EVAL_REPORT_BYTES = 50 MiB` before JSON parsing; `decide --apply-catalog` rejects `--out-record` paths resolving outside the repository root. Vote `notes <= 500` chars. |
| **`NFR-OPS-04` Production non-starvation** | `shadow_enrich_item` uses priority `120` (below all production jobs), pauses enqueue and claim whenever `count_claimable_prod_llm_jobs >= queue_pause_threshold` (default `20`, `ME-05`) or production `chat_breaker` is open/half-open (`ME-06`), and enforces `daily_shadow_quota` (default `10`). Non-active bake-offs (`ME-01`) and judge runs require `--exclusive`, log structured `eval_exclusive_pause_started` / `eval_exclusive_pause_finished` events, unload candidate/judge models before release, and release `LOCK_LLM_SLOT` on `SIGTERM`/`SIGINT` (`L2`). |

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

#### Dataset Schemas (`FR-EVAL-01`, `ME-04`, `ME-07`, `ME-08`)
- **`DailyVolumeSnapshot`** (`ME-04`):
  - Computed strictly from production `stage_metrics` (`status = 'ok'`) over the last `window_days` (default `14`), completely excluding shadow rows (`job_type = 'shadow_enrich_item'`), historical re-enrichments of non-current rows, and 0-LLM-call `inherited` duplicates:
  - `window_days: int` (default `14`)
  - `items_per_day: float` (`COUNT(*)` where `job_type = 'enrich_item' AND status = 'ok'` ÷ `window_days`, floor `0.0`)
  - `digests_per_day: float` (`COUNT(*)` where `job_type = 'enrich_digest_entries' AND status = 'ok'` ÷ `window_days`, floor `0.0`)
  - `transcriber_gpu_minutes_per_day: float` (`SUM(duration_ms)` where `job_type = 'transcribe_audio' AND status = 'ok'` ÷ `60_000` ÷ `window_days`)
- **`BakeoffPromptsSnapshot`** (`ME-07`):
  - `system_prompt_id: uuid.UUID | None`, `system_prompt_sha256: str`, `system_template: str`
  - `user_prompt_id: uuid.UUID | None`, `user_prompt_sha256: str`, `user_template: str`
  - `interest_profile_version: int | None`, `interest_profile_sha256: str`, `interest_profile_markdown: str`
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
  - `extraction_status: str`, `extracted_text: str | None` (capped at `dataset.max_extracted_chars`, `ME-08`), `raw_summary: str | None` (`<= 32_768` chars)
  - `research_sources: list[EvalResearchSource]`
  - `digest_entries_input: list[BakeoffDigestEntryInput]` (non-empty for `case_kind == "digest"`)
  - `feed_curation_instructions: str`, `active_feed_notes: list[str]`
  - `calibration_examples: list[BakeoffCalibrationExample]` (frozen production calibration slice per `Q-G`; `[]` if exported with `--calibration off`)
  - `baseline_snapshot: BakeoffBaselineSnapshot`
- **`BakeoffDataset`**:
  - `schema_version: Literal["1l-bakeoff-v1"] = "1l-bakeoff-v1"`, `exported_at: datetime`, `source: Literal["database", "fixture"]`, `seed: int`, `calibration_mode: Literal["production", "off"]`, `supported_max_num_ctx: int` (set by `--max-num-ctx`, default = current effective `num_ctx`, `ME-08`), `max_extracted_chars: int`, `prompts_snapshot: BakeoffPromptsSnapshot` (`ME-07`), `measured_daily_volume: DailyVolumeSnapshot`, `cases: list[BakeoffCase]`

#### Stratified Selection (`select_stratified_bakeoff_cases`)
Pure deterministic selector taking candidate pool + `(article_target=50, digest_target=10, max_per_feed=3, seed=42)`:
1. Pool query selects recent items (`fetched_at >= now - days`, active non-muted feeds) with a current `completed` `ItemEnrichment` (`is_current = TRUE` and `trial_id IS NULL`) and substantive text (`len >= 400` extracted or `>= 200` summary, or `>= 1` non-teaser `digest_entries`). When `--include-trial <trial_id>` is passed, all owner-voted items from `<trial_id>` are seeded first before filling remaining quota.
2. Partition pool into `articles` (`case_kind == "article"`) and `digests` (`case_kind == "digest"` with `len(digest_entries_input) >= 1`).
3. For `articles`: group by `(depth_type or "unknown", feed_id)`, sort keys deterministically, shuffle within each bucket using `random.Random(seed)`, and pick round-robin across `depth_type` strata while advancing across feeds and enforcing `per_feed_count[feed_id] < max_per_feed` until `article_target` is reached (relaxing `max_per_feed` only on a second pass if the entire pool has fewer distinct feeds than needed, recording `stratification_relaxed = True`).
4. For `digests`: group by `feed_id`, shuffle within feed with `random.Random(seed + 1)`, pick round-robin respecting `max_per_feed` until `digest_target` (or all available digests) are selected.

### 4.2 Validity Checks & Objective Bake-Off Metrics (`FR-EVAL-02`, `ME-01`, `ME-07`, `ME-08`, `ME-09`, `ME-18`)
1. **Invented-URL detector (`detect_invented_urls`)**:
   - Extracts all `https?://[^\s<>"')\]\}]+` matches (stripping trailing punctuation `.,;:!?`) from generated `tldr`, `takeaways`, `relevance_rationale`, `research_context`, and digest `gist`s.
   - Builds the item's allowed set from canonicalized (`canonicalize_url`) URLs present in `raw_url`, `canonical_url`, `extracted_text`, `raw_summary`, `research_sources[].source_url`, and allowed hostnames from `digest_entries_input[].link_domains`.
   - Any generated URL whose canonical form is not in the allowed URL set (and for digests, whose host is not in `link_domains`) counts as an invented URL (`invented_urls: list[str]`).
2. **Digest ID contract verification (`check_digest_id_contract`)**:
   - For each `case_kind == "digest"` case, runs production `build_digest_entries_prompt(...)` in chunks of `compute_context_scaled_budgets(eff_num_ctx).digest_batch_size` (or `digest_transcript_batch_size` when transcript windows are present) and `LLMAdapter.score_digest_entries(...)`, applying the same recursive batch-halving recovery on `(LLMContextLengthError, LLMContextTruncatedError)` as production `enrich_digest_entry.py` (`EV-05`).
   - Records exact `expected_ids`, `returned_ids`, `missing_ids`, `extra_ids`, `duplicate_ids`, and whether the batch satisfied the strict `1h` ID-only contract without error.
3. **Output truncation, load time & peak memory (`LLMAdapter` extension, `ME-18`, `EV-02`)**:
   - Extend `LLMCallMetrics` with two backward-compatible optional fields:
     - `load_duration_ms: int | None = None` (from Ollama `load_duration // 1_000_000`)
     - `output_truncated: bool = False` (`True` when Ollama `done_reason == "length"` or llama.cpp `choices[0].finish_reason == "length"`)
   - Add `LLMAdapter.get_running_model_vram_gib(model: str) -> float | None` and `LLMAdapter.unload_all_running_chat_models(...)` calling Ollama `GET /api/ps` (bounded 1 MiB, `follow_redirects=False`, `trust_env=False`).
   - Peak memory & cold load time during each model's bake-off block (`EV-02`):
     - In `--exclusive` mode, **before every model** (including the active baseline), unload every running chat model reported by `/api/ps`, poll `/api/ps` until no chat model remains loaded, and wait for kernel VRAM+GTT reclamation to drop and stabilize (`_wait_for_sysfs_idle_baseline`, accounting for the ~0.5–2 s `amdgpu` page-free lag after `/api/ps` clears) before reading the AMD sysfs pre-load baseline (`mem_info_vram_used + mem_info_gtt_used`, `ME-18`). Subsequent samples record the positive delta above that clean baseline with `peak_memory_source = "sysfs_vram_plus_gtt"`. If clean reclamation cannot be confirmed (or delta `< 0.05 GiB`), fall back to `get_running_model_vram_gib(model)` (`"ollama_ps"`) or `None` (`"unavailable"`).
     - In cooperative mode (where no clean unload baseline can be taken), never report raw card sysfs totals — use `get_running_model_vram_gib(model)` (`"ollama_ps"`) or `None` (`"unavailable"`).
4. **Tier Agreement & 2-Pass Self-Consistency Noise Floor (`ME-09`)**:
   - `compute_tier_agreement(tiers_a, tiers_b) -> TierAgreementMetrics`: returns `n_shared`, `exact`, `within_one`, `weighted_kappa` (quadratic-weighted Cohen's κ over tiers `1..5`, returning `None` if `n_shared < 2` or expected disagreement `e == 0`), and `mean_tier_delta` (`mean(b - a)`).
   - **Self-consistency noise floor (`--noise-floor`, default ON)**:
     - The baseline model `M_base` (defaults to current effective active model from `load_effective_llm_config`; overridable via `--baseline`) is run twice: `pass_1` (authoritative baseline run) and `pass_2` (second independent pass over the exact same frozen dataset, prompts, and calibration).
     - `BakeoffReport` stores BOTH `pass_1` and `pass_2` full predictions and per-pass metrics (validity, behaviour, cost, and HHEM faithfulness when scored via `FR-EVAL-03`), plus `self_consistency = compute_tier_agreement(pass_1_tiers, pass_2_tiers)` and `agreement_vs_stored_production = compute_tier_agreement(stored_tiers, pass_1_tiers)`.
     - Gate `G1` and Gate `G3` use `min`/`max` and `Δ_noise = |metric(pass_1) - metric(pass_2)|` across the two baseline passes (§8.1, `ME-09`).
5. **Daily Volume Headroom (`compute_daily_headroom`)**:
   - `estimated_daily_enrichment_gpu_minutes = (items_per_day * (article_p50_ms / 1000.0) + digests_per_day * (digest_p50_ms / 1000.0)) / 60.0` (falling back to overall `p50_latency_ms` when `digests_per_day == 0`).
   - `available_daily_gpu_minutes = max(0.0, daily_gpu_hours_budget * 60.0 - measured_transcriber_gpu_minutes_per_day)` (`daily_gpu_hours_budget` defaults to `EVAL_DAILY_GPU_HOURS_BUDGET = 4.0`, `1l-Q3` Option A approved 2026-12-06).
   - `headroom_ratio = estimated_daily_enrichment_gpu_minutes / available_daily_gpu_minutes` (or `None` if `available_daily_gpu_minutes == 0`).
   - `within_budget = (available_daily_gpu_minutes > 0) and (estimated_daily_enrichment_gpu_minutes <= available_daily_gpu_minutes)`.
6. **Zero-Mutation Runner & Single-Loaded-Model Invariant (`backend/src/smartrss/llm/bakeoff_runner.py`, `ME-01`, `ME-07`, `ME-08`)**:
   - Added to `CRITICAL_MODULES` (`>= 90%`).
   - **Pre-flight checks**:
     1. Reject `--num-ctx > dataset.supported_max_num_ctx` with exit `2` (`ME-08`).
     2. Validate all models in `--models` are installed (`list_installed_models(force=True)`, `NFR-SEC-06`) and not embedding models.
     3. **Single-loaded-model invariant (`ME-01`)**: load active production `(active_model, active_num_ctx)` from DB/env. If `--exclusive` is **not** set, allow the run **only** when every model in `--models` canonically matches `active_model` AND `eff_num_ctx == active_num_ctx`; otherwise fail fast with exit `2` (`"Evaluating non-active model(s) or alternate num_ctx requires --exclusive so two chat models are not co-loaded"`).
     4. By default uses `dataset.prompts_snapshot` (`ME-07`); `--use-live-prompts` opts into active DB prompts and stamps the live SHA-256s in `BakeoffReport.provenance`.
   - **Execution & unload**:
     - Reuses `_call_adapter_with_overflow_recovery` (`Y-10` overflow ladder) and `_acquire_llm_slot_with_wait` from `eval_runner.py`.
     - **Cooperative mode mid-run re-check (`ME-01-F1`)**: after **each** per-case `LOCK_LLM_SLOT` acquisition (before calling the LLM), re-reads effective `(active_model, active_num_ctx)` from DB/env (`load_effective_llm_config`); if it no longer canonically matches the cooperative run's `(model, eff_num_ctx)`, releases `LOCK_LLM_SLOT` immediately without calling the old model, writes a partial `BakeoffReport(completed=False, abort_reason="active_config_changed")`, and exits `EX_TEMPFAIL = 75`.
     - In `--exclusive` mode: acquires `LOCK_LLM_SLOT` once, logs `eval_exclusive_pause_started` (`command="bakeoff"`, `models`, `started_at`), calls `unload_all_running_chat_models(...)` (querying `/api/ps` rather than assuming only `active_model` is loaded) before every model including the baseline (`EV-02`, `EV-04`), unloads each finished model before starting the next (`MC-05`), and in `finally` unloads the last evaluated model if it differs from `active_model`, logs `eval_exclusive_pause_finished`, and releases `LOCK_LLM_SLOT`.
     - Stamps `provenance.dataset_sha256` (file digest or canonical JSON digest, `EV-11`) and host `provenance.gpu_budget_gib` / `gpu_budget_source` (`EV-01`) into every `BakeoffReport`.
     - Installs `SIGTERM`/`SIGINT` handlers (`L2`) that cancel cleanly, unload any non-active model, release `LOCK_LLM_SLOT`, write a partial `BakeoffReport(completed=False, abort_reason="interrupted")`, and exit `130` (`EX_TEMPFAIL = 75` on `lock_timeout` / `max_duration` / `active_config_changed`).
7. **Extended `smartrss eval compare` (`ME-07`)**:
   - Reads `schema_version` (enforcing `MAX_EVAL_REPORT_BYTES = 50 MiB`):
     - Two `"1g-eval-v1"` files → existing `compare_eval_reports()` (unchanged).
     - One multi-model `"1l-bakeoff-v1"` file (or two `"1l-bakeoff-v1"` files sharing `item_id`s) → `compare_bakeoff_reports()`. When comparing two separate bake-off files, verifies `system_prompt_sha256`, `user_prompt_sha256`, and `interest_profile_sha256` match — refusing with exit `2` (unless `--allow-prompt-mismatch` is explicitly passed, which prints a loud mismatch warning) (`ME-07`).

---

## 5. Opt-In Faithfulness Classifier (`FR-EVAL-03`, HHEM-2.1-open, ADR 0008)

### 5.1 Isolation & Docker Compose Profile (`eval`)
Production containers (`api`, `worker`, `web`, `db`) and `backend/pyproject.toml` are **not modified** to depend on `torch` or `transformers` ([ADR 0008](../decisions/0008-opt-in-eval-classifier-profile.md)).

- New directory `eval-hhem/`:
  - `eval-hhem/pyproject.toml` + `eval-hhem/uv.lock` (`T5` reproducible frozen build): pins CPU-only `torch` (from PyTorch CPU wheel index), `transformers`, `safetensors`, `sentencepiece`, `fastapi`, `uvicorn`, `huggingface-hub`.
  - `eval-hhem/Dockerfile`: multi-stage Python 3.12-slim image exporting pinned hashes from `eval-hhem/uv.lock` (`uv export --frozen --no-dev --no-emit-project`) and installing with `pip install --require-hashes` (`EV-10`), non-root user (`app`), exposing internal port `8180`. `eval-hhem/tests/` (state-dict key remapping, tiny random `T5ForTokenClassification` `strict=True` load, FastAPI `/health` + `/score` caps & 503 path) and `eval-hhem/` lint run inside `make check`.
  - `eval-hhem/src/eval_hhem/loader.py`:
    - Pins exact constants: `HHEM_MODEL_ID = "vectara/hallucination_evaluation_model"`, `HHEM_MODEL_REVISION = "de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8"`, `HHEM_FOUNDATION_ID = "google/flan-t5-base"`, `HHEM_FOUNDATION_REVISION = "7bcac572ce56db69c1ea7c8af255c5d7c9672fc2"`.
    - `download_weights(cache_dir)` (explicit CLI `python -m eval_hhem.download`): downloads pinned revisions into `HHEM_CACHE_DIR` (`/var/cache/hhem`).
    - `load_hhem_model(cache_dir)`: loads `T5Config` + `AutoTokenizer` from `google/flan-t5-base@7bcac572…` (`local_files_only=True`), constructs `T5ForTokenClassification(config)`, loads `model.safetensors` from `vectara/hallucination_evaluation_model@de9a5e6b…` via `safetensors.torch.load_file()`, strips the `t5.` key prefix, calls `model.load_state_dict(stripped, strict=True)`, sets `model.eval()` on CPU — **zero `trust_remote_code=True`** (`S1`, `1l-Q1` Option A).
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
  - No `ports:` published on `0.0.0.0` (`S2`). Accessible inside Docker Compose at `http://eval-hhem:8180`. `hhem_cache` is a rebuildable volume excluded from DB backups.

### 5.2 Chunking, Aggregation & Client (`HhemClient`)
- **Pure chunking (`chunk_source_for_hhem` in `domain/bakeoff.py`)**:
  - Builds item source text from `extracted_text` (or `raw_summary` when fallback) plus any `research_sources[].excerpt` (for articles), or `headline + source_excerpt + transcript_window` (for each digest entry).
  - Splits into overlapping word windows (`chunk_words = 320`, `overlap_words = 48`, `max_chunks = 16` → covers up to ~4,400 words ≈ 5,800 tokens with guaranteed `<= 16` chunks per claim).
- **Aggregation (`aggregate_hhem_item_scores`, amended 2026-12-06 per owner decision `EV-18`)**:
  - For each hypothesis claim (`tldr`, each bullet in `takeaways`, or each digest entry `gist`): `claim_score = max(chunk_scores)` across all source chunks.
  - Per owner decision 2026-12-06 (`EV-18`), **gated item metrics** (`overall_score`, `min_claim_score`, `below_threshold`) are computed strictly over **takeaway and digest-gist claims** (`takeaway_scores`), because whole-article TL;DRs spanning multiple 320-word chunks score artificially low even when faithful. `tldr_score` (nullable for digests), `chunk_count`, and `mean_tldr_score` are preserved in the report as **informational only** (labelled unreliable when `chunk_count > 1`) and never fail `G3`.
  - Per model/pass (`HhemModelSummary`): `model_id`, `model_revision`, `threshold`, `scored_items`, `mean_overall_score`, `mean_tldr_score` *(informational)*, `p10_overall_score`, `mean_takeaway_score`, `below_threshold_item_share`, `below_threshold_claim_share`. Both baseline `pass_1` and `pass_2` are scored so `G3` measures baseline HHEM noise (`ME-09`).
- **Client (`backend/src/smartrss/llm/hhem_client.py`, added to `CRITICAL_MODULES`)**:
  - Configured via `HHEM_BASE_URL` (default `""` = disabled; `--hhem-url` CLI override).
  - Enforces `follow_redirects=False`, `trust_env=False`, `MAX_HHEM_RESPONSE_BYTES = 1 MiB` (`S2`), batching `<= 32` pairs per HTTP request, timeout `120 s` per batch.
  - Verifies `/health` reports non-empty `model_id` and `model_revision`, and stamps them into the `BakeoffReport` (`FR-EVAL-03`). Never acquires `LOCK_LLM_SLOT`.

---

## 6. Blind A/B Shadow Enrichment, Votes & Compare View (`FR-EVAL-04`, `NFR-OPS-04`, `D10`)

### 6.1 Database Schema & Reversible Migration `0012_milestone_1l_model_evaluation.py`
All new durable tables (`model_ab_trials`, `model_comparison_votes`) are added to `DRILL_TABLES` in `scripts/restore-drill.sh` (`T9`).

1. **`model_ab_trials`** (`ME-15` canonical names stored):
   ```sql
   CREATE TABLE model_ab_trials (
       id UUID PRIMARY KEY,
       name TEXT NOT NULL,
       status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'completed', 'cancelled')),
       baseline_model TEXT NOT NULL,           -- canonical_model_name stored (ME-15)
       baseline_num_ctx INTEGER NOT NULL CHECK (baseline_num_ctx >= 2048),
       candidate_model TEXT NOT NULL,          -- canonical_model_name stored (ME-15)
       candidate_num_ctx INTEGER NOT NULL CHECK (candidate_num_ctx >= 2048),
       daily_shadow_quota INTEGER NOT NULL DEFAULT 10 CHECK (daily_shadow_quota BETWEEN 1 AND 100),
       queue_pause_threshold INTEGER NOT NULL DEFAULT 20 CHECK (queue_pause_threshold BETWEEN 1 AND 500),
       consecutive_failures SMALLINT NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
       pause_reason TEXT NULL,
       order_salt TEXT NOT NULL,               -- 32-byte hex secret per trial for HMAC blind ordering & pair_token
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
2. **`item_enrichments.trial_id` & `baseline_enrichment_id` additions (`ME-02`, `ME-04`)**:
   ```sql
   ALTER TABLE item_enrichments
       ADD COLUMN trial_id UUID NULL REFERENCES model_ab_trials(id) ON DELETE RESTRICT,
       ADD COLUMN baseline_enrichment_id UUID NULL REFERENCES item_enrichments(id) ON DELETE RESTRICT;
   ALTER TABLE item_enrichments
       ADD CONSTRAINT ck_item_enrichments_trial_non_current
           CHECK (trial_id IS NULL OR (is_current = FALSE AND baseline_enrichment_id IS NOT NULL));
   CREATE UNIQUE INDEX uq_item_enrichments_trial_item
       ON item_enrichments (trial_id, item_id) WHERE trial_id IS NOT NULL;
   CREATE INDEX ix_item_enrichments_trial_created
       ON item_enrichments (trial_id, created_at DESC) WHERE trial_id IS NOT NULL;
   ```
   - `ON DELETE RESTRICT` (`ME-04`): trials and enrichments are never deleted (trials transition to `completed`/`cancelled`), so a shadow row can never lose its `trial_id` tag and masquerade as normal history. Migration `0012` `downgrade()` explicitly executes `DELETE FROM item_enrichments WHERE trial_id IS NOT NULL` before dropping `trial_id` so a downgrade never leaves shadow rows behind as ordinary history (`EV-07`).
   - `baseline_enrichment_id` (`ME-02`): pins every shadow row to the exact baseline `ItemEnrichment.id` whose inputs (templates, profile version, feed instructions, calibration examples, research sources) it matched.
3. **`model_comparison_votes`** (`ME-11` `item_was_read`):
   ```sql
   CREATE TABLE model_comparison_votes (
       id UUID PRIMARY KEY,
       trial_id UUID NOT NULL REFERENCES model_ab_trials(id) ON DELETE RESTRICT,
       item_id UUID NOT NULL REFERENCES items(id) ON DELETE CASCADE,
       baseline_enrichment_id UUID NOT NULL REFERENCES item_enrichments(id) ON DELETE RESTRICT,
       candidate_enrichment_id UUID NOT NULL REFERENCES item_enrichments(id) ON DELETE RESTRICT,
       presented_order TEXT NOT NULL CHECK (presented_order IN ('baseline_first', 'candidate_first')),
       winner TEXT NOT NULL CHECK (winner IN ('baseline', 'candidate', 'tie', 'both_bad')),
       better_tier_side TEXT NULL CHECK (better_tier_side IN ('baseline', 'candidate', 'same')),
       chosen_tier SMALLINT NULL CHECK (chosen_tier BETWEEN 1 AND 5),
       item_was_read BOOLEAN NOT NULL DEFAULT FALSE,
       feedback_event_id UUID NULL REFERENCES feedback_events(id) ON DELETE SET NULL,
       device_id UUID NULL REFERENCES devices(id) ON DELETE SET NULL,
       notes TEXT NULL,
       created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
       CONSTRAINT uq_model_comparison_votes_trial_item UNIQUE (trial_id, item_id)
   );
   CREATE INDEX ix_model_comparison_votes_trial_created
       ON model_comparison_votes (trial_id, created_at DESC);
   ```
4. **Reversible downgrade**: drops `model_comparison_votes`, drops `ix_item_enrichments_trial_created`, `uq_item_enrichments_trial_item`, `ck_item_enrichments_trial_non_current`, `item_enrichments.baseline_enrichment_id`, and `item_enrichments.trial_id`, then drops `uq_model_ab_trials_single_active` and `model_ab_trials`.

### 6.2 Exhaustive `item_enrichments` Reader/Writer Audit — ORM + Raw SQL (`D10`, `ME-04`)
Every reader and writer of `item_enrichments` across `backend/src/smartrss/` (both ORM `ItemEnrichment` and raw SQL `sa.text` / string literals):

| Module | Sites | Query Type | Current Predicate | `1l` Action |
| :--- | :--- | :--- | :--- | :--- |
| `sync/service.py` | L528, L1558 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `api/routes/items.py` | L332, L486, L703 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `search/fts.py` | L409, L607 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `feedback/service.py` | L267 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `audio/transcript_store.py` | L85 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `llm/config_service.py` | L1496, L1617 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `llm/eval_runner.py` | L875 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `cli.py` | L2162, L2982 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/cluster_item.py` | L211, L1133, L1390 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/cluster_item.py` | **L298** | **Raw SQL** | `ie.is_current = TRUE` | Safe via DB `CHECK` |
| `jobs/queue.py` | **L1273** | **Raw SQL** | `ie.is_current IS TRUE` | Safe via DB `CHECK` |
| `worker/stages/extract_content.py` | L123, L200 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/mini_research.py` | L434, L906, L1328, L1396 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/transcribe_audio.py` | L597 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/enrich_digest_entry.py` | L374, L682, L893, L977, L1125, L1378 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| `worker/stages/enrich_item.py` | L500, L539, L614, L700, L877, L909, L1660, L1773, L1804, L1929, L1960, L2180, L2257 | ORM | `is_current = TRUE` | Safe via DB `CHECK` |
| **`jobs/metrics.py`** | **L307–320** (`retry_sql`) | **Raw SQL** | **Omitted `is_current` & `trial_id`!** | **MUST add `AND trial_id IS NULL`** so shadow rows never pollute System Health per-model parse-retry rates (`ME-04`)! |
| **`worker/stages/enrich_item.py`** | **L650, L1704** (`prior_enriched`) | ORM | **Omitted `is_current` & `trial_id`!** | **MUST add `ItemEnrichment.trial_id.is_(None)`** so shadow rows never suppress `readiness_lag_ms`! |
| **`db/sync_log.py`** | **L344** (`_entity_requires_sync`) | ORM hook | Unconditionally returns `("item", obj.item_id)` | **MUST return `None` when `obj.trial_id is not None`** so shadow inserts emit zero `sync_changes`! |

- **Static guard test (`1l-T08`, `D10`, `ME-04`)**: scans `backend/src/smartrss/` for **both** ORM AST references to `ItemEnrichment` **and** every string literal / `sa.text(...)` containing `item_enrichments` (with an explicit reviewed allow-list only for model/schema metadata and intentional shadow-aware functions), asserting every query filters on `is_current` or `trial_id`. Includes a negative fixture test verifying an unscoped raw-SQL `SELECT ... FROM item_enrichments` is rejected!

### 6.3 Shadow Enrichment Pipeline (`worker/stages/shadow_enrich_item.py`, `NFR-OPS-04`, `ME-02`, `ME-05`, `ME-06`, `ME-14`, `ME-17`)
Added to `CRITICAL_MODULES` (`>= 90%`).

1. **Job type & shared production-backlog helper (`ME-05`)**:
   - Add `"shadow_enrich_item"` to `LLM_JOB_TYPES` in `worker/llm_slot.py` and `jobs/queue.py` (`dedupe_key = f"shadow:{trial_id}:{item_id}"`, `priority = 120`, `max_attempts = 2`).
   - Single authoritative helper `count_claimable_prod_llm_jobs(session)` used by **both** the enqueue tick and the slot claim gate (`ME-05`):
     ```sql
     SELECT COUNT(*) FROM jobs
     WHERE job_type = ANY(CAST(:prod_llm_types AS text[]))  -- LLM_JOB_TYPES minus 'shadow_enrich_item'
       AND (status = 'running' OR (status = 'queued' AND run_after <= now()))
     ```
     (Excludes non-LLM jobs like `poll_feed`/`extract_content` and future-deferred jobs like `+12h`/`+48h` `refresh_digest_coverage`.)
2. **Batch scheduler-tick enqueue only (`ME-14`, `ME-17`, `1l-Q2`)**:
   - Shadow enrichment is **strictly opt-in** (default off) and enqueued **only from the periodic scheduler tick** (default every 30 min, never per-item inside `run_enrich_item`) so queued shadow jobs execute together in one contiguous burst (~2 model swaps/day at default quota `10`, `ME-14`).
   - Inside one transaction, acquires `SELECT ... FROM model_ab_trials WHERE status = 'active' FOR UPDATE` (`ME-17` — prevents concurrent tick over-enqueue), verifies `count_claimable_prod_llm_jobs(session) < trial.queue_pause_threshold`, computes remaining daily budget (`trial.daily_shadow_quota` minus today's UTC `item_enrichments` with `trial_id = trial.id` and active `shadow_enrich_item` jobs for `trial.id`, using DB `now()`, `C5`), and enqueues up to `remaining` eligible items:
     - `content_kind == "article"` (`1l-Q2` Option A), fetched within the last `72 h`, prioritizing `items.state == 'unread'` (`ME-11`), with a current `completed` `ItemEnrichment` (`trial_id IS NULL`) whose canonical `(model_name, coalesce(num_ctx, env_num_ctx))` equals `(trial.baseline_model, trial.baseline_num_ctx)` and whose nullable provenance columns `(prompt_config_id, user_prompt_config_id, interest_profile_version, feed_instructions_hash)` match the currently active configuration using **NULL-safe equality** (`IS NOT DISTINCT FROM` in SQL, `==` on `None` in Python — never bare SQL `=`, `ME-02`, `ME-02-F1`), and lacking any existing shadow row or active shadow job for `trial.id`.
3. **LLM slot claiming & breaker isolation (`NFR-OPS-04`, `L9`, `ME-05`, `ME-06`, `MC-05`)**:
   - In both `run_llm_daemon_loop` and `run_llm_once_slot`, before `claim_next_job`:
     - Exclude `"shadow_enrich_item"` from `claim_job_types` whenever: (a) no `active` trial exists, (b) `count_claimable_prod_llm_jobs(session) >= trial.queue_pause_threshold`, OR (c) production `chat_breaker.is_open` or `chat_breaker.half_open` (`ME-06`, `L9`).
   - Because `priority = 120` is strictly lower than all production jobs (`10`, `50`, `100`), queued shadow jobs run contiguously after production work drains.
   - Before invoking `run_shadow_enrich_item`, if `trial.candidate_model != last_seen_llm_config[0]`, unload the previous model under `LOCK_LLM_SLOT` and update `last_seen_llm_config = (trial.candidate_model, trial.candidate_num_ctx)` so the next production job cleanly unloads the candidate model before resuming (`MC-05`).
4. **Like-for-like prompt assembly, post-I/O re-check & failure isolation (`ME-02`, `ME-02-F1`, `ME-06`, `ME-06-F1`, `C1`, `C3`, `L10`)**:
   - Pre-LLM check: loads `trial` (`status == 'active'`), item's current `completed` `baseline_enrichment`, and active templates/profile/feed-instructions. Verifies exact baseline parity (`canonical_model_name`, `coalesce(num_ctx, env_num_ctx)`, and NULL-safe `==` on `(prompt_config_id, user_prompt_config_id, interest_profile_version, feed_instructions_hash)`, `ME-02-F1`); if any drifted, completes the job as `skipped_input_drift` without calling the LLM (`ME-02`).
   - **Research sources parity (`ME-02`)**: passes `ResearchSource` rows for `item_id` with `entry_id IS NULL AND fetch_status = 'ok' AND created_at <= baseline_enrichment.created_at` (or `[]` if `baseline_enrichment.research_context is None`) so baseline and candidate always see identical research inputs. Reuses `baseline_enrichment.calibration_example_item_ids` and full `Y-10` overflow recovery.
   - **Post-I/O re-check (`C1`)**: after the LLM call returns, locks `items` (`FOR SHARE`) and `model_ab_trials` (`FOR SHARE`) before writing; if the item was deleted, `trial.status != 'active'`, or `baseline_enrichment` is no longer `is_current = TRUE`, discards the output and completes the job cleanly as a no-op. Otherwise commits ONLY `ItemEnrichment(item_id=item.id, is_current=False, trial_id=trial.id, baseline_enrichment_id=baseline_enrichment.id, status="completed", ...)` + `StageMetric(job_type="shadow_enrich_item", ...)` + lease-fenced `complete_job` (lock order `items` → `model_ab_trials` → `jobs`, `C10`). Zero `item_tags`, zero `search_vector`, zero `clusters`, zero `sync_changes`!
   - **Cancellation & stage-error parity (`H-08`, `MI-03-F3`)**: cancellation releases the job (`('queued', attempts-1)`); unexpected stage errors count an attempt.
   - **Failure classification & bounded retry invariant (`ME-06`, `ME-06-F1`, `L8`, `L10`)**: uses the real `LLMAdapter` exception hierarchy (`smartrss/llm/adapter.py`):
     - On **`LLMUnavailableError`** (which covers both transport errors and request timeouts): run a fast health probe `check_llm_health(force=True, model=active_prod_model)`.
       - If the runtime itself is **unreachable** (`status == "unreachable"`): increment durable `job.payload["outage_releases"]`. While `outage_releases <= MAX_SHADOW_OUTAGE_RELEASES` (`3`), release the job without consuming an attempt (`run_after = now() + 60s`) and do **NOT** increment `model_ab_trials.consecutive_failures`. Once `outage_releases > 3`, fail the job attempt (guaranteeing every shadow job terminates in bounded attempts and never loops forever).
       - If the runtime **is reachable** (`status != "unreachable"`, i.e. the candidate timed out or hung while the runtime remained healthy): classify as a **candidate-specific failure** — consume an attempt and increment `model_ab_trials.consecutive_failures` (auto-pausing the trial at `>= 5` consecutive candidate failures without opening production `chat_breaker`).
     - On candidate-specific errors (**`LLMModelNotFoundError`**, **`LLMClientError`**, **`LLMConfigOverflowError`**, **`LLMContextLengthError`**, **`LLMContextTruncatedError`**, **`EnrichmentParseError`**): do **NOT** open production `chat_breaker`; increment `model_ab_trials.consecutive_failures` (reset to `0` on any shadow success) and fail the job attempt. At `>= 5` consecutive candidate failures, auto-pause the trial (`status = 'paused'`, redacted `pause_reason`) and delete remaining `queued` `shadow_enrich_item` jobs for that trial.
     - Dead-letter outcome (`attempts >= max_attempts = 2`): marks the `shadow_enrich_item` job `failed` only — zero `items` state changes, zero `item_enrichments` `is_current` writes, zero `sync_changes`, zero follow-up hooks (`ME-06`).
5. **Auto-pause on Level-2 model/context change (`ME-02`, owner decision 2026-12-06)**:
   - Inside `apply_llm_config_change()` and `revert_llm_config_change()` (`llm/config_service.py`), in the **same Phase-2 DB transaction** right after updating `app_settings` (whenever effective canonical `(chat_model, num_ctx)` changes): lock any `active` `model_ab_trials` row (`FOR UPDATE`), set `status = 'paused'`, `pause_reason = f"auto_paused_config_change: active config changed to {eff_model} @ {eff_num_ctx}"`, `updated_at = db_now`, and delete pending `queued` `shadow_enrich_item` jobs for that trial.
   - Resuming a paused trial (`PATCH /api/v1/eval/trials/{id}` with `status = "active"`) checks under `app_settings FOR SHARE` that effective canonical `(chat_model, num_ctx)` matches `(trial.baseline_model, trial.baseline_num_ctx)`; otherwise rejects with **`409 baseline_mismatch`**.

### 6.4 Blind A/B Statistics (`compute_ab_trial_summary` in `domain/bakeoff.py`, `ME-10`, `ME-11`)
- Given `votes: Sequence[AbVoteRecord]`:
  - `candidate_wins`, `baseline_wins`, `ties`, `both_bad`, `total_votes`, `decisive_votes = candidate_wins + baseline_wins`.
  - `win_rate_decisive = candidate_wins / decisive_votes` (or `None` if `decisive_votes == 0`).
  - `win_rate_ties_split = (candidate_wins + 0.5 * ties) / (decisive_votes + ties)` (or `None` if denominator `0`).
  - **Wilson 95% CI** (`wilson_ci_95(k, n, z=1.959963984540054)`):
    - When `n == 0`: returns **`(0.0, 1.0)`** (`ME-10`).
    - When `n > 0`:
      ```text
      p̂ = k / n,   denom = 1 + z²/n
      center = (p̂ + z²/(2n)) / denom
      half   = (z * sqrt((p̂(1 - p̂) + z²/(4n)) / n)) / denom
      ci = (max(0.0, center - half), min(1.0, center + half))
      ```
  - **Exact two-sided binomial p-value** (`binom_two_sided_pvalue(k, n)` via `math.comb`; returns `1.0` at `n == 0`).
  - `outcome`:
    - `"candidate_preferred"` if `decisive_votes >= min_decisive_votes` (default `20`) and `ci_low > 0.50`
    - `"baseline_preferred"` if `decisive_votes >= min_decisive_votes` and `ci_high < 0.50`
    - `"tie"` if `total_votes >= target_votes` (default `30`) and `ci_low <= 0.50 <= ci_high`
    - `"insufficient_data"` otherwise.
  - `early_stop_ready = outcome in ("candidate_preferred", "baseline_preferred")`.
  - `AbTrialReport` includes `summary` (all votes), `unread_only_summary` (votes with `item_was_read == False`, `ME-11`), and `stale_pairs_count` (shadow rows excluded because their pinned baseline drifted or was replaced, `ME-02`).

### 6.5 REST API, Tier-Pick Feedback Mapping & Online-Only Compare View (`ME-02`, `ME-03`, `ME-11`, `ME-15`, `ME-16`)
All routes under `/api/v1/eval/trials` (`backend/src/smartrss/api/routes/eval.py`) require `get_current_device`, strict `Host`/CORS, JSON-only mutations (`ADR 0006`, `NFR-SEC-06`).

| Endpoint | Behavior |
| :--- | :--- |
| `GET /api/v1/eval/trials` | Lists trials ordered by `created_at DESC` with `status`, canonical models/ctx, quotas, `pause_reason`, `shadow_completed_count`, `pending_pairs_count`, `stale_pairs_count`, `votes_summary`. Pair counts read lightweight scalar parity columns only (never hydrating `tldr`/`takeaways`/`extracted_text`) and count `stale_pairs_count` strictly among unvoted pairs (`EV-09`). |
| `POST /api/v1/eval/trials` | Starts a trial (`candidate_model`, optional `candidate_num_ctx`, `daily_shadow_quota`, `queue_pause_threshold`, `name`, `notes`, `confirm_fit`). **Two-phase `MC-01`/`C1` pattern**: Phase 1 reads `app_settings` baseline snapshot and rolls back before live `list_installed_models(force=True)` + GPU fit validation (`NFR-SEC-06`); Phase 2 locks `app_settings` (`FOR SHARE`), re-verifies baseline did not change concurrently (`409 config_changed`), compares canonical names (`canonical_model_name`, `ME-15`) rejecting identical `(canonical_model, num_ctx)` with `422`, rejects duplicate active trial (`409 trial_already_active`), and stores canonical model names + fresh 32-byte `order_salt`. |
| `PATCH /api/v1/eval/trials/{id}` | Pause / resume / complete / cancel trial, or update `daily_shadow_quota` / `queue_pause_threshold`. Resuming (`status = "active"`) verifies under `app_settings FOR SHARE` that no other trial is active (`409 trial_already_active`) AND effective canonical `(model, num_ctx)` equals `(trial.baseline_model, trial.baseline_num_ctx)` (`409 baseline_mismatch`, `ME-02`). Pausing/completing/cancelling deletes pending `queued` `shadow_enrich_item` jobs for that trial. |
| `GET /api/v1/eval/trials/{id}/next` | Returns `200` with next eligible unvoted pair (or `{pair: null, pending_pairs_count: 0, summary}`). Joins `shadow` directly to `shadow.baseline_enrichment_id` (`ME-02`), requiring: (a) **`baseline.is_current = TRUE`** (`ME-02-F2`), (b) baseline still matches canonical `(trial.baseline_model, trial.baseline_num_ctx)`, and (c) `(prompt_config_id, user_prompt_config_id, interest_profile_version, feed_instructions_hash)` match the shadow row via **NULL-safe equality** (`IS NOT DISTINCT FROM` in SQL, `ME-02-F1`); any shadow row failing (a)–(c) is skipped and counted in `stale_pairs_count`. Orders **`items.state = 'unread'` FIRST** (`ME-11`). **Blindness**: `panel_a`/`panel_b` (`BlindPanelDTO`) expose ONLY `tldr`, `takeaways`, `depth_type`, `relevance_tier`, `relevance_rationale`, `research_context` — zero `model_name`, `num_ctx`, `enrichment_id`, or timing fields. Computes deterministic `presented_order = hmac(order_salt, item_id)` and opaque `pair_token = hmac(order_salt, f"{trial_id}:{item_id}:{baseline_id}:{candidate_id}")` (`ME-02`). |
| `POST /api/v1/eval/trials/{id}/votes` | Accepts `{item_id, pair_token, choice: "a"\|"b"\|"same"\|"both_bad", better_tier_choice?: "a"\|"b"\|"same", chosen_tier?: 1..5, notes?}`. **Allowed trial states (`ME-16`)**: accepted on **`active` and `paused`** trials; rejected on **`completed` or `cancelled`** trials with **`409 trial_closed`**. Locks `items` `FOR UPDATE` → reads `model_ab_trials` (`FOR SHARE`) + shadow & pinned baseline rows → verifies `pair_token`, **`baseline.is_current = TRUE`** (`ME-02-F2`, ensuring the item was not re-enriched between `GET` and `POST` and that `ME-03`'s feedback snapshot matches the baseline row shown), and NULL-safe baseline parity (`ME-02-F1`), returning **`409 pair_changed`** on any mismatch (`ME-02`) → resolves `winner` & `better_tier_side` via `presented_order` → captures `item_was_read = (item.state == 'read')` (`ME-11`) → inserts `model_comparison_votes` (`409 already_voted` on duplicate) → applies tier-pick feedback table below (`ME-03`) → returns post-vote reveal `{panel_a_model, panel_b_model, winner, recorded_feedback_type, feedback_skip_reason, summary}`. |
| `GET /api/v1/eval/trials/{id}/report` | Returns full `AbTrialReport` JSON (per-vote records with `item_id`, `winner`, `chosen_tier`, `item_was_read`, `baseline_tier`, `candidate_tier`, `summary`, `unread_only_summary`, `stale_pairs_count`, per-feed breakdown). |

#### Tier-Pick → `1g` Feedback Label Mapping (`ME-03`, owner decision 2026-12-06)
| Vote Input | Resolved Tier | Existing Active Item Thumbs Vote? | Action in Same Transaction (`C7`, `C10`) | Response Fields |
| :--- | :---: | :---: | :--- | :--- |
| `chosen_tier` in `{3, 4, 5}`, OR `better_tier_choice` points to a panel with tier in `{3, 4, 5}` (incl. `"same"` when both panels share that tier) | `3`, `4`, or `5` | No *(none or latest is `clear_vote`)* | Call `record_item_feedback_online(..., feedback_type="thumbs_up", reason_text=f"ab_compare:trial={trial_id}:tier={resolved_tier}")` + link `feedback_event_id` + emit `item` sync event | `recorded_feedback_type = "thumbs_up"`, `feedback_skip_reason = null` |
| `chosen_tier` in `{1, 2}`, OR `better_tier_choice` points to a panel with tier in `{1, 2}` (incl. `"same"` when both panels share that tier) | `1` or `2` | No *(none or latest is `clear_vote`)* | Call `record_item_feedback_online(..., feedback_type="thumbs_down", reason_text=f"ab_compare:trial={trial_id}:tier={resolved_tier}")` + link `feedback_event_id` + emit `item` sync event | `recorded_feedback_type = "thumbs_down"`, `feedback_skip_reason = null` |
| Any resolved tier `1..5` | `1..5` | **Yes** *(latest is `thumbs_up` or `thumbs_down`)* | **Keep existing vote untouched**; insert NO new `FeedbackEvent`; `feedback_event_id = NULL` | `recorded_feedback_type = null`, `feedback_skip_reason = "existing_item_vote_preserved"` |
| Neither `chosen_tier` nor `better_tier_choice` (or `"same"` when A & B have different tiers) | `None` | Any | No `FeedbackEvent` recorded; `feedback_event_id = NULL` | `recorded_feedback_type = null`, `feedback_skip_reason = null` |

- **Frontend Compare View (`frontend/src/components/eval/CompareView.tsx`)**:
  - Adds `"compare"` (`Compare`) to `AppView` navigation in `App.tsx`, with a badge showing `pending_pairs_count` when online and an active/paused trial has pairs waiting.
  - When detached/offline (`!isOnline`): displays an explicit `"Compare requires a home LAN connection"` banner (zero outbox queueing).
  - When online: trial selector/status & collapsible **Manage Trial** panel; article title + external link (`safeExternalUrl`, `S4`) + collapsible plain-text excerpt; side-by-side **Option A** / **Option B** cards (TL;DR, takeaways, depth, tier + rationale, research context); 4 vote buttons + optional tier picker + keyboard shortcuts (`a`/`b`/`s`/`x` scoped strictly to `activeView === "compare"`). Handles `409 pair_changed` by notifying and refreshing `GET .../next`. Post-vote reveal banner displays both models, any `recorded_feedback_type` / `feedback_skip_reason`, and live Wilson 95% CI (all votes + unread-only).

---

## 7. Larger-Model Pairwise Judge & Agreement Gate (`FR-EVAL-05`, `NFR-OPS-04`, `ME-10`)

### 7.1 Execution, Hardware Gate & Rubric (`backend/src/smartrss/llm/judge_runner.py`, added to `CRITICAL_MODULES`)
1. **CLI**: `smartrss eval judge --bakeoff <bakeoff_report.json> --dataset <bakeoff_dataset.json> --models <baseline>,<candidate> [--judge-model qwen3.5:122b] [--judge-num-ctx 16384] [--ab-report <ab_report.json> | --trial-id <uuid>] [--kappa-threshold 0.60] [--min-overlap 30] [--out <judge_report.json>] [--max-duration-seconds N]`
2. **Pre-flight gates**:
   - **96 GiB tier gate (`FR-EVAL-05`)**: calls `resolve_gpu_budget()` (env or sysfs); rejects with exit `2` if `gpu_budget_gib is None or gpu_budget_gib < 90.0`.
   - **Installed & fit gate (`NFR-SEC-06`)**: verifies `judge_model` is installed via `list_installed_models(force=True)` and fits at `judge_num_ctx`.
   - **Prompt/dataset consistency (`ME-07`)**: verifies `--bakeoff` prompt/profile SHA-256s match `--dataset` (failing with exit `2` unless `--allow-prompt-mismatch`).
   - **A/B & trial binding (`EV-01-F1`)**: verifies any supplied `--ab-report` or `--trial-id` matches the judged bake-off's canonical `(baseline_model, candidate_model)` and `(baseline_num_ctx, candidate_num_ctx)` (and each other when both are supplied), failing with exit `2` on mismatch, and stamps `ab_trial_id` and the `--bakeoff` file SHA-256 (`bakeoff_report_sha256`) into `JudgeReport`.
   - **Exclusive lock (`FR-EVAL-05`, `NFR-OPS-04`)**: ALWAYS acquires `LOCK_LLM_SLOT` exclusively, logs `eval_exclusive_pause_started`, unloads every running chat model from `/api/ps` (`EV-04`), and in `finally` unloads `judge_model`, logs `eval_exclusive_pause_finished`, and releases `LOCK_LLM_SLOT`.
3. **Versioned Nonce-Fenced Rubric (`JUDGE_RUBRIC_VERSION = "1l-judge-v1"`, `sha256` recorded in report)**:
   - Wraps bounded source text (`judge_num_ctx - 2048` tokens), Summary A, and Summary B in distinct nonce-fenced tags (`<untrusted_source_{nonce}>`, `<untrusted_summary_a_{nonce}>`, `<untrusted_summary_b_{nonce}>`).
   - Structured JSON output (`JudgePairwiseOutput`): `faithfulness_winner`, `usefulness_winner`, `overall_winner` (`Literal["A", "B", "tie"]`), `rationale` (`<= 400` chars). Called at `temperature = 0.0`, `max_output_tokens = 512`.
4. **Dual-Order Position-Bias Cancellation**:
   - Every item is judged in **both orders**: `forward` (`A=baseline, B=candidate`) and `reverse` (`A=candidate, B=baseline`).
   - `reconcile_dual_order_verdict`: matching mapped verdicts return `(verdict, consistent=True)`; flips return `("inconsistent_tie", consistent=False)`.
   - Tracks `bakeoff_set_summary` (over the frozen `--bakeoff` item set, used by G4 Path B, `ME-10`) separately from `ab_calibration_set_summary` (over any additional owner-voted `--trial-id` / `--ab-report` items judged for `kappa_vs_ab`).

### 7.2 Mandatory Agreement Gate (`evaluate_judge_agreement_gate` in `domain/bakeoff.py`, `ME-10`)
- `smartrss eval bakeoff-export --include-trial <trial_id>` seeds voted items into `BakeoffDataset`, AND `smartrss eval judge --trial-id <uuid>` additionally judges any owner-voted trial pairs not in `--bakeoff` using their stored `(baseline_enrichment, candidate_enrichment)` rows so `kappa_vs_ab` always has full overlap.
- Unweighted nominal Cohen's κ (`kappa_nominal(labels_a, labels_b)`) returns **`None`** whenever `len(pairs) < 2` OR expected agreement `p_e >= 1.0 - 1e-12` (degenerate single-category rater, e.g., all HHEM labels are `"tie"`, `ME-10`).
- **Two mandatory anchor checks** (default `min_overlap = 30`, `kappa_threshold = 0.60`, `ME-10`):
  1. **Judge vs. HHEM (`kappa_vs_hhem`)**: over items in both judge run and HHEM-scored bake-off report (`hhem_margin = 0.05` → `"candidate"` / `"baseline"` / `"tie"` vs. judge `faithfulness_verdict` mapping `"inconsistent_tie"` → `"tie"`). Passes iff `n_hhem_shared >= min_overlap` AND `kappa_vs_hhem is not None` AND `kappa_vs_hhem >= kappa_threshold`.
  2. **Judge vs. Owner E-2 Blind A/B (`kappa_vs_ab`)**: over items in both judge run and owner votes (excluding `both_bad`). Passes iff `n_ab_shared >= min_overlap` AND `kappa_vs_ab is not None` AND `kappa_vs_ab >= kappa_threshold`.
- `agreement_gate_passed = hhem_gate_ok and ab_gate_ok`. Any `None` κ or insufficient overlap explicitly fails the gate with named reason(s) (`"kappa_undefined_single_category"`, `"insufficient_overlap"`, `"kappa_below_threshold"`), and `evaluate_promotion_decision()` ignores the judge's preference completely (`FR-EVAL-05`).

---

## 8. Decision Rule, Catalog Decision Records & Runbook (`FR-EVAL-06`, `ME-09`, `ME-12`)

### 8.1 Pure Promotion Rule (`evaluate_promotion_decision` in `domain/bakeoff.py`, `ME-09`, `ME-10`, `EV-01`, `EV-18`)
Implements investigation §6.4 deterministically using the measured 2-pass baseline noise floor.

**Mandatory evidence-binding pre-checks (`EV-01`, `EV-01-F1`, `EV-01-F2`)** — raises `ValueError` (CLI exit `2`, no record written) if any check fails:
- `bakeoff_report.completed` must be `True`.
- `baseline_model` must be marked `is_baseline=True` in `bakeoff_report.runs` and have a 2-pass noise floor (`noise_floor_pass2_summary is not None`, unless `--allow-no-noise-floor` is explicitly passed).
- `provenance.gpu_budget_gib` must be present and map via `select_gpu_tier(...)` to requested `--tier`, and candidate measured `peak_memory_gib` must not exceed `--tier` (unless `--allow-tier-mismatch` is explicitly passed, `EV-01-F2`).
- If `ab_report` is supplied, its canonical `(baseline_model, candidate_model)` and `(baseline_num_ctx, candidate_num_ctx)` must exactly match the bake-off runs.
- If `judge_report` is supplied, it must be `completed=True`, match canonical `(baseline_model, candidate_model)`, carry a `bakeoff_report_sha256` matching the bake-off report SHA-256, and (when `ab_report` is supplied and `judge_report.ab_trial_id` is set or `n_ab_shared > 0`) carry `ab_trial_id == ab_report.trial_id` (`EV-01-F1`).

| Gate | Requirement |
| :--- | :--- |
| **G1 — Validity (noise-aware, `ME-09`)** | Let `Δ_valid = |schema_valid(p1) - schema_valid(p2)|`, `Δ_dig = |digest_id(p1) - digest_id(p2)|`, `Δ_url = |invented_url(p1) - invented_url(p2)|` (each `0.0` if 1 pass). Candidate satisfies `schema_valid_rate >= min(p1, p2) - Δ_valid`, `digest_id_contract_pass_rate >= min(p1, p2) - Δ_dig`, and `invented_url_rate <= max(p1, p2) + Δ_url`. |
| **G2 — Throughput Headroom** | Candidate `headroom.within_budget is True` (measured production daily volume × p50 fits within available daily GPU minutes after whisper). |
| **G3 — Faithfulness (HHEM takeaways & digest gists, noise-aware, `ME-09`, `EV-18`)** | Bake-off report includes pinned HHEM scores (`model_revision` non-empty) on candidate and baseline passes. Per owner decision 2026-12-06 (`EV-18`), `G3` compares takeaway & digest-gist claim metrics only (`mean_takeaway_score` and `below_threshold_claim_share`; article TL;DR scores are informational only). Let `Δ_mean = max(0.01, |mean_tk(p1) - mean_tk(p2)|)` and `Δ_below = max(0.01, |below_claims(p1) - below_claims(p2)|)`. Candidate satisfies `mean_takeaway_score >= min(p1, p2) - Δ_mean` and `below_threshold_claim_share <= max(p1, p2) + Δ_below`. |
| **G4 — Preference (E-2 / gated E-3, `ME-10`)** | **Path A**: Blind A/B `decisive_votes >= 20` AND `wilson_ci_95.low > 0.50`; **OR Path B**: Blind A/B `outcome == "tie"` (`total_votes >= 30`, CI straddles `0.50`) AND Judge `agreement_gate_passed is True` AND Judge `bakeoff_set_summary.decisive_votes >= 20` AND `bakeoff_set_summary.wilson_ci_95.low > 0.50`. |

- **Verdict**:
  - `"promote"` iff `G1 ∧ G2 ∧ G3 ∧ G4` all pass.
  - `"keep_baseline"` if any of `G1`, `G2`, `G3` fails, OR blind A/B prefers baseline (`decisive_votes >= 20` and `wilson_ci_95.high < 0.50`), OR blind A/B is a tie and gated judge does not prefer candidate.
  - `"inconclusive"` if `G1 ∧ G2 ∧ G3` pass but blind A/B has `"insufficient_data"` (or is a tie with no gated judge report).

### 8.2 Decision Record CLI & Catalog Integration (`smartrss eval decide`)
- **CLI**: `smartrss eval decide --tier 96|32|16 --baseline <model> --candidate <model> --bakeoff <path> --ab-report <path> [--judge <path>] --out-record docs/evaluations/YYYY-MM-DD-<tier>-<base>-vs-<cand>.md [--apply-catalog] [--promote] [--catalog backend/src/smartrss/llm/catalog.yaml]`
- Writes a Markdown decision record containing:
  - Tier, baseline/candidate models & `num_ctx`, date, verdict (`promote` / `keep_baseline` / `inconclusive`).
  - Gate-by-gate table (`G1`–`G4`) showing baseline `pass_1` vs. `pass_2` values, `Δ_noise`, candidate values, Wilson 95% CIs (both all-votes and unread-only `ME-11`), and judge κ agreement gate results.
  - Explicit blindness note (`ME-11`) documenting read vs. unread vote counts.
  - Report provenance table: filename, `schema_version`, SHA-256 digest of each JSON report **plus `BakeoffDataset` SHA-256 (`EV-11`)**, HHEM pinned model+revision, judge rubric version+SHA (zero article bodies or secrets), plus an explicit note that article TL;DR HHEM scores are informational only (`EV-18`).
- With `--apply-catalog`:
  - Verifies it is running from a SmartRSS git checkout (`catalog.yaml` and `docs/` exist under repo root; rejects `--out-record` resolving outside repo root with exit `2`, `ME-12`), and validates the updated `catalog.yaml` in memory against `CatalogFile` **before** writing `out_record` so a catalog error never leaves an orphan decision record on disk (`EV-17`).
  - Updates `candidate.eval_report = <repo-relative path to out_record>` in `catalog.yaml` using `_IndentedSafeDumper` (preserving `1k-T13` stdlib preset parity and `CatalogFile` validation).
  - With `--promote`: promotes `candidate.status = "vetted"`, updates `status_date`, updates `recommended_for_tiers` and `presets[tier]`, ONLY when `verdict == "promote"` (otherwise exits `1` without mutating `catalog.yaml`).

### 8.3 Execution Runbook & Artefact Hygiene (`ME-12`)
1. **Where artefacts live**: all raw JSON evaluation artefacts (`BakeoffDataset`, `BakeoffReport`, `AbTrialReport`, `JudgeReport` — which contain article text and feedback notes) are written under `eval-artifacts/` (added to `.gitignore` in `1l` and NEVER committed to git).
2. **Where each command runs**:
   - **Data export, bake-off, HHEM, A/B report, judge** (need DB + Ollama + optional `eval-hhem`): run either from the host checkout (`uv run --directory backend smartrss eval ... --out eval-artifacts/...`, using `DATABASE_URL` and `HHEM_BASE_URL` from `.env`) OR inside the container with `./eval-artifacts:/eval-artifacts` bind-mounted (`docker compose run --rm -v "$PWD/eval-artifacts:/eval-artifacts" api smartrss eval ...`).
   - **Decision record & catalog update (`smartrss eval decide --apply-catalog`)**: always runs from a host git checkout (`uv run --directory backend smartrss eval decide ... --out-record docs/evaluations/... --apply-catalog`) so it can write `docs/evaluations/*.md` and `backend/src/smartrss/llm/catalog.yaml` directly into the working tree. Running `--apply-catalog` inside a container (no repo checkout / `docs/`) fails cleanly with exit `2`.
3. **What is committed**: ONLY the sanitized Markdown decision record (`docs/evaluations/YYYY-MM-DD-....md`, containing metrics & report SHA-256 digests, no article text) and `backend/src/smartrss/llm/catalog.yaml`.

---

## 9. CLI & Configuration Summary

### 9.1 New/Extended `smartrss eval` Subcommands (`backend/src/smartrss/cli.py`)
| Command | Purpose |
| :--- | :--- |
| `smartrss eval bakeoff-export` | Export stratified zero-label `BakeoffDataset` (`1l-bakeoff-v1`) with frozen calibration (`--calibration production\|off`), frozen prompts/profile (`ME-07`), `--max-num-ctx` source cap (`ME-08`), optional `--include-trial <uuid>`, and `stage_metrics` daily volume snapshot (`ME-04`). |
| `smartrss eval bakeoff` | Run zero-mutation objective bake-off across `--models a,b[,c]` with 2-pass self-consistency noise floor, `--exclusive` enforcement for non-active models (`ME-01`), sysfs VRAM+GTT peak memory (`ME-18`), and optional inline `--hhem`. |
| `smartrss eval hhem` | Score an existing `BakeoffReport` (including both baseline passes) against `eval-hhem` (CPU, pinned HHEM-2.1-open) and write an updated report. |
| `smartrss eval compare` | Extended: auto-detects `"1g-eval-v1"` vs. `"1l-bakeoff-v1"` reports, verifies prompt/profile SHA parity (`ME-07`), and prints side-by-side deltas. |
| `smartrss eval ab-report` | Export `AbTrialReport` JSON (or Markdown table) for a blind A/B trial from PostgreSQL (`--trial-id` or latest trial), including all-votes and unread-only summaries (`ME-11`). |
| `smartrss eval judge` | Run exclusive dual-order pairwise judge (96+ GiB tier only) with mandatory HHEM + owner A/B κ ≥ 0.60 (`min_overlap = 30`) agreement gate (`ME-10`). |
| `smartrss eval decide` | Evaluate noise-aware §6.4 decision rule (`ME-09`), write Markdown decision record under `docs/evaluations/`, and optionally update `catalog.yaml` from a host checkout (`ME-12`). |

### 9.2 New Level-1 Environment Variables (`.env.example` & `config.py`)
| Env Var | Default | Purpose |
| :--- | :--- | :--- |
| `HHEM_BASE_URL` | `""` *(disabled)* | Internal URL for opt-in `eval-hhem` container (e.g., `http://eval-hhem:8180`). |
| `HHEM_TIMEOUT_SECONDS` | `120` | Per-batch HTTP timeout for `HhemClient`. |
| `EVAL_DAILY_GPU_HOURS_BUDGET` | `4.0` | Default daily GPU hours budget for bake-off headroom math (`1l-Q3` Option A). |
| `EVAL_DEFAULT_JUDGE_MODEL` | `qwen3.5:122b` | Default pairwise judge model on 96+ GiB hosts. |

---

## 10. Verification, Test Plan & Documentation Updates (`T2`, `T3`, `T8`, `T9`, `ME-13`)

### 10.1 Critical Modules Added to `scripts/check-critical-coverage.py` (`>= 90%` Branch+Line Gate, `T3`)
Add these 6 new `1l` modules to `CRITICAL_MODULES` (bringing the gate from 47 → **53** modules, `EV-03`):
1. `src/smartrss/domain/bakeoff.py`
2. `src/smartrss/llm/bakeoff_runner.py`
3. `src/smartrss/llm/hhem_client.py`
4. `src/smartrss/llm/judge_runner.py`
5. `src/smartrss/worker/stages/shadow_enrich_item.py`
6. `src/smartrss/api/routes/eval.py`

Plus existing `src/smartrss/worker/llm_slot.py`, `src/smartrss/db/sync_log.py`, `src/smartrss/worker/stages/enrich_item.py`, `src/smartrss/llm/config_service.py`, and `src/smartrss/llm/adapter.py` remain `>= 90%`.

### 10.2 Recorded Fixture Provenance Plan (`T8`)
Record verbatim fixtures from `loveland` into `backend/tests/fixtures/llm/` (documented in `backend/tests/fixtures/llm/README.md`) during implementation:
- `ollama_ps.json`: verbatim `GET /api/ps` response from Ollama on `loveland`.
- `ollama_judge_pair.json`: verbatim `POST /api/chat` structured `JudgePairwiseOutput` response from `qwen3.5:122b` on `loveland`.
- `hhem_health.json` & `hhem_score.json`: verbatim `GET /health` and `POST /score` responses from the pinned `eval-hhem` container running on `loveland` (`vectara/hallucination_evaluation_model@de9a5e6b…`).

### 10.3 Mandatory Test Matrix (`1l-T01`–`1l-T16`) & Milestone Deliverable (`ME-19`)
| Test ID | Layer | Invariant / Behaviour Proven |
| :--- | :--- | :--- |
| **`1l-T01`** | Unit | Stratified sampling (`select_stratified_bakeoff_cases`) respects `max_per_feed`, depth strata, digest inclusion, `--include-trial` seeding, and determinism by `seed`; invented-URL detector catches fabricated URLs while allowing canonicalized source/research/digest links; digest ID contract catches missing/extra/duplicate IDs. |
| **`1l-T02`** | Unit | Statistics math: quadratic-weighted κ, nominal κ (incl. degenerate single-category → `None`), Wilson 95% CI (incl. `n = 0` → `(0.0, 1.0)`, `0/10`, `10/10`, `25/50`, `35/45`, `ME-10`), exact two-sided binomial p-value, early-stop classification, and daily GPU headroom (subtracting whisper daily GPU minutes). |
| **`1l-T03`** | Unit | HHEM chunking (`chunk_source_for_hhem` windowing, overlap, `max_chunks=16` cap) and per-claim max-over-chunks aggregation; `HhemClient` enforces `follow_redirects=False`, `trust_env=False`, 1 MiB response cap, client request batching `<= 32` pairs (with `eval-hhem` `/score` rejecting `> 64` pairs), and pinned `model_revision` recording (`S2`, `S5`). |
| **`1l-T04`** | Unit | Dual-order judge reconciliation (`(A,B)` + `(B,A)` consistent wins vs. `inconsistent_tie` on flips), judge agreement gate (fails on `kappa = None` with `"kappa_undefined_single_category"`, `kappa < 0.6`, or overlap `< 30`; passes only when both HHEM & A/B anchors pass, `ME-10`), and noise-aware §6.4 `evaluate_promotion_decision` (candidate matching worse baseline pass passes `G1`/`G3`; candidate below fails, `ME-09`; Path B checks `bakeoff_set_summary.decisive_votes >= 20`). |
| **`1l-T05`** | Integration (PG16) | `0012_milestone_1l_model_evaluation` upgrade + downgrade + re-upgrade cleanly; `ck_item_enrichments_trial_non_current` rejects `(trial_id NOT NULL, is_current=TRUE)` and `(trial_id NOT NULL, baseline_enrichment_id IS NULL)` with `CheckViolation`; `ON DELETE RESTRICT` prevents deleting a referenced trial (`ME-04`); `uq_model_ab_trials_single_active` rejects a second active trial; unique constraints on `(trial_id, item_id)` enforced. |
| **`1l-T06`** | Integration (PG16) | `smartrss eval bakeoff-export` exports stratified recent articles + digests with frozen production calibration (`Q-G`) and `--calibration off`, frozen `prompts_snapshot` (`ME-07`), `--max-num-ctx 32768` keeping a 50,000-char article whole while refusing a bake-off at `num_ctx = 65536` (`ME-08`), and `stage_metrics`-based `DailyVolumeSnapshot` unaffected by shadow rows (`ME-04`). |
| **`1l-T07`** | Integration (PG16) | `smartrss eval bakeoff`: zero-mutation proof (all table row counts unchanged), cooperative mode refused for non-active model (`exit 2`, `ME-01`), cooperative mode allowed for active model only and aborts with `abort_reason="active_config_changed"` if `app_settings` changes mid-run (`ME-01-F1`), `--exclusive` pause start/end logs + `unload(active) → candidate_1 → unload(candidate_1) → … → unload(last)`, 2-pass self-consistency noise floor, `SIGTERM` clean release + partial report (`L2`), and `eval compare` rejecting/flagging mismatched prompt/profile SHA-256s (`ME-07`). |
| **`1l-T08`** | Static + Integration (PG16) | **`D10` shadow isolation (`ME-04`)**: static guard scans both ORM `ItemEnrichment` AST references AND raw-SQL `item_enrichments` string literals (proven against a negative raw-SQL fixture!); integration proves shadow rows NEVER appear in `/api/v1/sync/pull`, `/api/v1/sync/bootstrap`, `/api/v1/items`, FTS `/api/v1/search`, System Health `jobs/metrics.py` retry rates, `bakeoff-export` daily volume, `cluster_item`, `re-enrich-estimate`, or `readiness_lag_ms`, and emit **zero** `sync_changes`. |
| **`1l-T09`** | Integration (PG16) | `shadow_enrich_item` worker stage & non-starvation (`NFR-OPS-04`, `ME-02`, `ME-02-F1`, `ME-05`, `ME-06`, `ME-06-F1`, `ME-14`, `ME-17`): 25 deferred `refresh_digest_coverage` + 25 `poll_feed` jobs do NOT pause shadow enrichment while 20 claimable `enrich_item` jobs DO (`ME-05`); scheduler tick enforces `daily_shadow_quota` under `FOR UPDATE`; feeds with `feed_instructions_hash IS NULL` and rows with `prompt_config_id IS NULL` ARE eligible via NULL-safe parity (`ME-02-F1`); skips shadow when profile/templates/feed-instructions drifted from baseline (`ME-02`); unreachable runtime keeps trial `active` with `consecutive_failures == 0` up to bounded `MAX_SHADOW_OUTAGE_RELEASES = 3` then terminates cleanly, while a candidate that always times out (`LLMUnavailableError` with healthy runtime probe) or returns `LLMModelNotFoundError` auto-pauses the trial after 5 failures WITHOUT opening production `chat_breaker` (`ME-06`, `ME-06-F1`); dead-letter leaves item state untouched; `PATCH /api/v1/llm/config` & `/revert` auto-pause active trial in same tx and block resume until baseline matches (`ME-02`). |
| **`1l-T10`** | Integration (PG16) | Blind A/B REST API (`/api/v1/eval/trials*`): paired auth (`401`), two-phase `C1` creation + installed-only/fit validation + canonical same-model rejection (`ME-15`), `GET .../next` strips all model/enrichment/timing IDs, serves unread items before read items (`ME-11`), accepts NULL `feed_instructions_hash` / `prompt_config_id` (`ME-02-F1`), returns `pair_token`, and excludes pairs whose pinned baseline is no longer `is_current = TRUE` or drifted (`ME-02`, `ME-02-F2`); `POST .../votes` accepts on `active`/`paused`, rejects `completed`/`cancelled` (`409 trial_closed`, `ME-16`), rejects an item re-enriched between `GET` and `POST` (`baseline.is_current = FALSE`) with `409 pair_changed` (`ME-02-F2`), maps tiers 1–2 → `thumbs_down` and 3–5 → `thumbs_up` with `"ab_compare:..."` `reason_text` + sync event while preserving any existing thumbs vote (`ME-03`), and `AbTrialReport` includes `summary`, `unread_only_summary`, and `stale_pairs_count`. |
| **`1l-T11`** | Integration (PG16) | `smartrss eval judge` integration: rejects `< 90 GiB` tier (`exit 2`), holds exclusive `LOCK_LLM_SLOT` with pause start/end logs, runs both `(A,B)` and `(B,A)` orders against recorded `ollama_judge_pair.json`, unloads judge model in `finally`, and enforces agreement gate against both HHEM and A/B votes (including `--trial-id` overlap). |
| **`1l-T12`** | Unit + Integration | `smartrss eval decide`: writes Markdown decision record with report SHA-256s, baseline noise floors, and read/unread split; refuses `--apply-catalog` outside a git checkout (`exit 2`, `ME-12`); `--apply-catalog` updates `eval_report` and preserves `1k-T13` stdlib preset parity; refuses `--promote` when any §6.4 gate fails; promotes `status: vetted` + tier preset when all 4 gates pass. |
| **`1l-T13`** | Integration (PG16 + Docker) | Restore drill (`scripts/restore-drill.sh`, `T9`): verifies `model_ab_trials`, `model_comparison_votes`, `item_enrichments.trial_id`, and `item_enrichments.baseline_enrichment_id` survive backup/restore with exact row counts. |
| **`1l-T14`** | Frontend (Vitest) | `CompareView`: renders detached LAN-only notice offline; renders blind Option A / Option B cards with zero model names pre-vote; renders untrusted text safely (no XSS, `safeExternalUrl`); submits `pair_token` + vote + optional tier pick; handles `409 pair_changed`; reveals models + feedback status post-vote; displays all-votes and unread-only Wilson CI; supports trial start/pause/resume/complete. |
| **`1l-T15`** | Frontend (Playwright E2E) | End-to-end Compare workflow: paired browser opens Compare tab → votes on a blind pair with tier pick → sees reveal + updated Wilson CI → reloads cleanly with zero duplicate votes. |
| **`1l-T16`** | Live (`pytest -m live_llm`) | Live verification on `loveland`: (a) `eval-hhem` CPU container scores a 50-item bake-off sample within `mem_limit: 2g` and reproduces within `0.001`; (b) 2-pass bake-off on `qwen3.5:35b-a3b-q8_0` reproduces within measured self-consistency noise floor. |

- **Milestone `1l` Deliverable (not a `pytest` test, `ME-19`, owner decision 2026-12-06)**: Before requesting `1l` implementation approval, execute the real `1l` workflow on `loveland` comparing `qwen3.5:35b-a3b-q8_0` vs. `qwen4:35b-a3b` (96 GiB tier) and commit the resulting Markdown decision record under `docs/evaluations/` linked from `catalog.yaml` (verdict may be `inconclusive` pending multi-day owner blind A/B votes; a conclusive update follows later as an ordinary catalog PR).

### 10.4 Documentation & Repo Files Updated With `1l` Implementation (`ME-13`, `T4`)
- `docs/design/1l-model-evaluation.md` & `docs/design/README.md` (status → `In Implementation Review` → `Implemented & Approved`)
- `docs/data-model.md` (§4.6 `item_enrichments.trial_id`/`baseline_enrichment_id`, §4.8 `model_ab_trials`/`model_comparison_votes`)
- `docs/architecture.md` (§3.2 `/api/v1/eval/trials*`, §7 opt-in `eval-hhem` service)
- `docs/decisions/0008-opt-in-eval-classifier-profile.md` & `docs/decisions/README.md`
- `docs/evaluations/<date>-96gib-qwen35-vs-qwen4.md` & `docs/README.md` (index `docs/evaluations/` and `1l` review rows)
- `.env.example` (4 new Level-1 env vars from §9.2) & `.gitignore` (`eval-artifacts/`)
- `backend/tests/fixtures/llm/README.md` (provenance for `ollama_ps.json`, `ollama_judge_pair.json`, `hhem_health.json`, `hhem_score.json`)
- `scripts/check-critical-coverage.py` (47 → 53 critical modules) & `scripts/restore-drill.sh` (`DRILL_TABLES` += `model_ab_trials`, `model_comparison_votes`)
- `README.md` & `AGENTS.md` (milestone status once `1l` is implemented & approved)

---

## 11. Recorded Owner Decisions (2026-12-06 – 2026-12-07)

All open questions from the initial draft (`1l-Q1`–`1l-Q3`), design review ([`2026-12-06-1l-design-review.md`](../reviews/2026-12-06-1l-design-review.md) §4), and implementation review ([`2026-12-06-1l-implementation-review.md`](../reviews/2026-12-06-1l-implementation-review.md) §4 & verification pass) were decided by the project owner:

| ID / Topic | Decision | Spec Reference |
| :--- | :--- | :--- |
| **`1l-Q1` HHEM weight loading** | **Option A**: Load pinned `model.safetensors` (`vectara/hallucination_evaluation_model@de9a5e6b…`) directly into `T5ForTokenClassification` (`google/flan-t5-base@7bcac572…`) with `trust_remote_code=False` and `local_files_only=True` during scoring. | `1l-D03`, §5.1, [ADR 0008](../decisions/0008-opt-in-eval-classifier-profile.md) |
| **`1l-Q2` Blind A/B scope** | **Option A**: Shadow enrichment and Compare view cover `content_kind == "article"` items only; digests are evaluated by the bake-off, HHEM, and `1i`'s `digest-run` harness. | §1.1, §6.3 |
| **`1l-Q3` Daily GPU-hours budget** | **Option A**: Default `EVAL_DAILY_GPU_HOURS_BUDGET = 4.0` hours/day (`240` min/day minus measured `transcribe_audio` daily GPU minutes), overridable via `--daily-gpu-hours-budget`. | §4.2, §9.2 |
| **First decision record (`ME-19`)** | Implementation approval requires a real decision record written through the `1l` workflow with the evidence available at review time; its verdict may be `inconclusive`. A conclusive record follows later as an ordinary catalog update. | §1.1, §10.3 |
| **Model/context change during a trial (`ME-02`)** | `PATCH /api/v1/llm/config` and `/revert` succeed and auto-pause any active trial in the same transaction with `pause_reason` naming the change. Resume succeeds only while effective canonical `(model, num_ctx)` matches the trial's baseline (`409 baseline_mismatch` otherwise). | §6.3 item 5, §6.5 |
| **Tier-pick feedback label (`ME-03`)** | Absolute mapping matching `1g`: resolved tier `3..5` → `thumbs_up`, `1..2` → `thumbs_down`, with `reason_text = "ab_compare:trial=<uuid>:tier=<1..5>"`. If the item already has an active thumbs vote, keep it untouched and record no new event (`recorded_feedback_type = null`, `feedback_skip_reason = "existing_item_vote_preserved"`). | §6.5 |
| **Gate `G3` faithfulness claims (`EV-18`)** | Gate `G3` on takeaway and digest-gist claims only (`mean_takeaway_score` & `below_threshold_claim_share`). Keep article TL;DR scores in the report and decision record, labelled as informational / unreliable when the source spans more than one 320-word chunk. | `1l-D04`, §5.2, §8.1 |
| **Regenerate first decision record (`EV-19`)** | First decision record is accepted as the milestone deliverable once regenerated on `loveland` with `EV-01`, `EV-02`, `EV-05`, `EV-11`, and `EV-18` applied (plausible cold peak memory & load time for both models, dataset SHA-256, and takeaway-only `G3`). Blind A/B votes are not required for approval; verdict may be any of the three. | §1.1, §10.3 |
| **Calibration vote drift during shadow (`EV-14`, 2026-12-07)** | **Accepted as residual risk** (no code change in `1l`): rebuilding calibration examples from current item votes can differ slightly if an owner changes a thumbs vote within the 72-hour window between baseline and shadow enrichment; rare and negligible across `>= 25` decisive votes. | §6.3, [`2026-12-06-1l-implementation-review.md`](../reviews/2026-12-06-1l-implementation-review.md) |
| **Single-keypress Compare vote undo (`EV-15`, 2026-12-07)** | **Accepted as residual risk** (no code change in `1l`): a vote is recorded on one keypress without post-vote undo; mis-keyed votes can be flagged in the notes field and revisited later if needed in practice. | §6.5, [`2026-12-06-1l-implementation-review.md`](../reviews/2026-12-06-1l-implementation-review.md) |
