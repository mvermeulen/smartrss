# Design Review — Milestone `1l`: Model Evaluation

- **Date**: 2026-12-06
- **Scope**: [`docs/design/1l-model-evaluation.md`](../design/1l-model-evaluation.md), status `In Design Review`, on `milestone/1l` at `16042d8`. Checked against `requirements.md` §4.10 (`FR-EVAL-01`–`06`), `NFR-OPS-04`, `NFR-SEC-06`, the [model selection investigation](../investigations/2026-12-05-llm-model-selection-and-evaluation.md) §6, the `1g` and `1k` designs, ADRs `0001`–`0006`, and [`review-checklist.md`](../review-checklist.md). Code claims were checked against `main` at `2835277`.
- **Reviewer**: Claude Code (Opus 5.5)
- **Status**: Verified (2026-12-06) — 19 of 19 resolved plus follow-ups `ME-01-F1`, `ME-02-F1`, `ME-02-F2`, `ME-06-F1` (2 passes); owner decisions recorded; `1l` design **Approved** by project owner 2026-12-06

## Review outcome

The design covers all six requirements and maps each to a module, a CLI command and a test. The structure is sound: pure maths in one domain module, a separate CPU container for the classifier, and shadow rows guarded by a database constraint.

What is solid:

- **HHEM loading (`1l-D03`, `1l-Q1`).** The pinned revisions and the loading path match upstream (verified, §5). No `trust_remote_code`, and scoring runs offline.
- **Shadow isolation at the database.** `CHECK (trial_id IS NULL OR is_current = FALSE)` makes every `is_current = TRUE` reader safe without a code change, and the two readers that do not filter on `is_current` in the ORM are named.
- **Worker integration.** Capability gating instead of claim-and-release (`L9`), an isolated failure counter (`L10`), the post-I/O re-check (`C1`), and the `MI-03-F3` handler are all carried over correctly.
- **Statistics.** Wilson intervals on decisive votes and an exact binomial test are the right tools at `n = 10..50`. Judging in both orders turns position bias into explicit ties.
- **Decision rule.** `evaluate_promotion_decision` is pure and follows investigation §6.4 gate by gate.

The main risks are in what the evidence actually measures:

1. A cooperative bake-off of a model that is not the active one leaves two chat models loaded, which distorts the cost numbers and slows production (`ME-01`).
2. The baseline side of a blind A/B pair is "whatever is current", so a model change, a re-enrichment or a prompt edit during a trial produces votes that do not compare the two trial models like for like (`ME-02`).
3. A tier pick is meant to record an ordinary feedback label, but `1g` feedback has no tier value and the mapping is not defined (`ME-03`).
4. The `item_enrichments` reader audit misses a raw-SQL reader, and the planned guard would not catch that class (`ME-04`).

| Severity | Findings |
| :--- | :--- |
| Blocker | — |
| Major | `ME-01`–`ME-04` |
| Minor | `ME-05`–`ME-13` |
| Nit | `ME-14`–`ME-19` |

**Recommendation:** resolve `ME-01`–`ME-04` in the design before approval. The minors are specification gaps that are cheap to close now and expensive to discover during the first real trial. The owner decisions of 2026-12-06 are recorded in §4.

## 1. Major

### ME-01 — A cooperative bake-off of a non-active model leaves two chat models loaded

- **Location**: §4.2 item 6 (runner: cooperative mode, "acquires `LOCK_LLM_SLOT` per case, yielding to production jobs"; unload "before starting the next model"), §4.2 item 3 (peak memory from a sysfs `mem_info_vram_used` delta).
- **Found by**: reasoning from the `1k` code. The worker unloads a model only when its own `last_seen_llm_config` changes (`worker/llm_slot.py`, `_sync_slot_llm_config_for_dispatch`). It does not know that a separate CLI process loaded another model.
- **Problem**: in cooperative mode the CLI loads the candidate and releases the slot after each case. The worker then runs a production job on the production model without unloading the candidate, and the CLI's next case runs with the production model still loaded. The fit engine in `1k` assumes one chat model at a time.
- **Failure scenario**: on a 32 GiB host, `qwen3.6:35b` (21.1 GiB) is active and `gemma4:26b` (17.4 GiB) is the candidate. Both are loaded at once and exceed the budget. Ollama evicts one or spills to CPU. The bake-off's latency, tokens per second and load time then describe the contention, not the model, and they feed gate `G2`. Production enrichment slows for the whole run, against `NFR-OPS-04`. The sysfs "delta" also includes the other model.
- **Suggested fix**: the invariant is that while a bake-off measures a model, that model is the only chat model loaded, and when the slot is handed back to production no evaluation model is left loaded. Either:
  1. allow cooperative mode only when every model in `--models` is the active production model (the noise-floor passes), and require `--exclusive` otherwise; or
  2. in cooperative mode, unload other loaded chat models on each slot acquisition and unload the evaluation model before each release, and report the reload cost separately from per-case latency.
  Option 1 is simpler and matches how the judge already works.
- **Test**: `1l-T07`: a cooperative run with a non-active model is refused (option 1), or the recorded call order shows an unload on each hand-over in both directions (option 2).

### ME-02 — The baseline side of an A/B pair is not pinned, so votes may not compare the two trial models like for like

- **Location**: §6.1 (`model_ab_trials` stores `baseline_model` and `baseline_num_ctx` once), §6.3 item 2 (enqueue matches the current row's model name only), §6.3 item 4 (prompt assembly), §6.5 (`GET …/next`, `POST …/votes`: "reads `model_ab_trials` + both enrichments").
- **Found by**: reading the design against `1k` (the active model and context are now changeable online at any time).
- **Problem**: three gaps with the same root. The pair is defined as "the item's current enrichment vs the shadow row", but nothing ties the current row to the trial's baseline or to the inputs the shadow run used.
  1. **Model or context change during a trial.** Nothing says what happens to an active trial when `PATCH /api/v1/llm/config` changes the model or context. After the change, current rows come from a different model, possibly the candidate itself, and votes are still counted for `trial.baseline_model`.
  2. **Baseline replaced between shadow, display and vote.** A re-enrichment (a research pass completing, a manual re-enrich, the `1k` re-enrich banner) replaces the current row. `GET …/next` then shows a baseline the shadow run was not matched to. If it happens between `GET` and `POST`, the vote is stored against a row the owner did not see: the blind DTO carries no enrichment ids, so the server cannot tell.
  3. **Different prompt inputs.** The shadow run reuses the baseline's calibration item ids, but uses the prompt templates, interest profile and feed instructions that are active when it runs. The periodic trigger picks items up to 72 hours old. The design does not say whether research sources are included, and `research_context` is a visible panel field. `1l-D02` exists because `X-L0` showed that this kind of drift moves tiers; the same drift here is attributed to the candidate.
- **Failure scenario**: the owner edits the interest profile on day 2 of a trial. Shadow rows created afterwards for day-1 items use the new profile; their baselines used the old one. The candidate's tiers look better matched to the owner's current interests, and the candidate wins votes because of the profile edit.
- **Suggested fix**: the invariant is that every counted vote compares two rows that were produced from the same prompt inputs by exactly `(baseline_model, baseline_num_ctx)` and `(candidate_model, candidate_num_ctx)`, and that the owner voted on the rows the server records.
  - Store `baseline_enrichment_id` on the shadow row (or in a pair table) when the shadow run starts. A pair is eligible for Compare only while that row's canonical model and `num_ctx` equal the trial's baseline and its `prompt_config_id`, `user_prompt_config_id` and `interest_profile_version` equal those the shadow run used. Otherwise the shadow job is skipped, or the pair is excluded and counted as `stale_pairs` in the report.
  - Give the shadow run the same research sources as the baseline row, or exclude `research_context` from both panels.
  - `GET …/next` returns an opaque pair token (for example an HMAC over the two enrichment ids with `order_salt`); `POST …/votes` requires it and returns `409 pair_changed` on mismatch.
  - **Owner decision (2026-12-06):** a Level-2 model or context change succeeds and auto-pauses the active trial, with a `pause_reason` naming the change. The trial can be resumed only while the effective model and context again equal `(baseline_model, baseline_num_ctx)`; otherwise resume returns `409`. Do this in the same transaction as the settings write, so no shadow job is claimed against the new configuration.
- **Test**: `1l-T09`/`1l-T10`: a profile or template change between baseline and shadow yields no eligible pair; a re-enrichment between `GET` and `POST` yields `409 pair_changed`; a model or context change during a trial pauses it with the reason set, resume is refused until the baseline matches again, and no vote is attributed to the wrong model.

### ME-03 — The tier pick has no defined mapping to a `1g` feedback label

- **Location**: §1.1 item 4, §6.1 (`better_tier_side`, `chosen_tier`, `feedback_event_id`), §6.5 (`POST …/votes`: "If `chosen_tier` or `better_tier_choice` resolves to a single tier `1..5`, calls `record_item_feedback_online()`", response field `recorded_feedback_type`).
- **Found by**: verified against the code. `record_item_feedback_online` accepts only `thumbs_up`, `thumbs_down` and `clear_vote` (`feedback/service.py:513-518`, `domain/feedback.py:22`). A feedback event has no tier field.
- **Problem**: `FR-EVAL-04` says "a tier pick also records an ordinary feedback label, so the `1g` dataset grows". The design names the call but not which label a tier produces, against which tier it is compared, or what happens when the item already has a vote.
- **Failure scenarios**:
  1. The owner picks tier 4 where the current row says 3. One implementer records `thumbs_up` (the item deserved more); another records `thumbs_down` (the current tier was wrong). The `1g` evaluation scores those two labels in opposite directions.
  2. The owner had already given the item a thumbs down in the reader. The vote silently overwrites it, or fails.
  3. The owner picks the candidate's tier as better. The feedback snapshot is taken from the current (baseline) row, so the label says nothing about the tier that was chosen.
- **Suggested fix**: write the mapping as a table in §6.5. The invariant is that the recorded label means the same thing as a thumbs vote given in the reader, which `1g` scores as absolute: `thumbs_up` aligns with tier ≥ 3 and `thumbs_down` with tier ≤ 2 (`domain/evaluation.py:194`).
  - **Owner decision (2026-12-06):** the resolved tier decides the label: tier 3–5 records `thumbs_up`, tier 1–2 records `thumbs_down`. If the item already has a thumbs vote, keep it and record no new event; the vote response says so (`recorded_feedback_type = null`, with a reason).
  - Also state what `reason_text` is set to, so these labels can be told apart from reader votes later. *(An earlier draft of this finding gave a mapping relative to the current tier as an example. That would contradict the `1g` scoring and is withdrawn.)*
- **Test**: `1l-T10`: tiers 1 to 5 each produce the decided label; an item with an existing vote keeps it and gets no new event; assert the event type, the snapshot tier and the sync event.

### ME-04 — The `item_enrichments` reader audit misses raw SQL, and the planned guard would not catch it

- **Location**: §6.2 (audit table and static guard `1l-T08`), §6.1 (`trial_id … ON DELETE SET NULL`), §4.1 (`DailyVolumeSnapshot.items_per_day`).
- **Found by**: verified against the code.
- **Problem**:
  1. `jobs/metrics.py:306-320` aggregates `FROM item_enrichments WHERE created_at >= :since AND model_name IS NOT NULL` with no `is_current` filter. Shadow rows would be counted in the per-model parse-retry rate shown on System Health. It is not in the audit table.
  2. The guard is described as an AST test over queries that reference `ItemEnrichment`. Raw `sa.text` SQL (`jobs/metrics.py:315`, `jobs/queue.py:1273`, `worker/stages/cluster_item.py:298`) does not reference that name. Two of those three filter on `is_current`; the guard would not have noticed if they did not.
  3. `ON DELETE SET NULL` on `item_enrichments.trial_id` removes the tag when a trial row is deleted. The former shadow rows then look like ordinary history rows, and the `prior_enriched` fix in `enrich_item.py`, which relies on `trial_id IS NULL`, stops excluding them.
  4. `items_per_day` is "total completed/inherited enrichments ÷ `window_days`" with no filter. Counted over all rows it includes history rows and shadow rows, which inflates the volume used by gate `G2`.
- **Failure scenario**: during a trial of `qwen4:35b-a3b`, System Health shows a retry rate for a model that is not the active one, and after the trial the daily-volume figure used for the headroom gate is higher than real production volume by the shadow quota.
- **Suggested fix**: the invariant is that every reader of `item_enrichments`, ORM or raw SQL, either selects current rows or explicitly decides how to treat `trial_id`.
  - Add `jobs/metrics.py` to the table with its decision (exclude shadow rows, or report them under a separate key).
  - Make the guard cover raw SQL: scan string literals for `item_enrichments` as well as `ItemEnrichment` references, with an explicit allow-list for reviewed exceptions.
  - Use `ON DELETE RESTRICT` (trials are never deleted, only completed or cancelled) or `CASCADE`.
  - Define `items_per_day` over current rows, or over `StageMetric(stage = 'enrich_item', status = 'ok')`.
- **Test**: `1l-T08` adds System Health metrics and `bakeoff-export`'s volume snapshot to the list of surfaces a shadow row must not affect; the guard test includes a raw-SQL fixture that it must reject.

## 2. Minor

### ME-05 — `pending_prod_jobs` counts jobs that are not waiting for the LLM

- **Location**: §6.3 item 2 ("counting `jobs` with `status IN ('queued', 'running') AND job_type <> 'shadow_enrich_item'`").
- **Found by**: verified that deferred jobs exist. `enrich_item.py:2120-2132` queues `refresh_digest_coverage` passes with `run_after` hours in the future; retries are also queued with a future `run_after`. The count also includes `poll_feed`, `extract_content` and other non-LLM jobs.
- **Problem**: `NFR-OPS-04` is about the LLM slot. As defined, 20 deferred or non-LLM jobs pause shadow enrichment while the GPU is idle, and a poll burst of 25 feeds pauses it for no reason.
- **Suggested fix**: count jobs that compete for the LLM slot now: `job_type` in the LLM slot's job types, `status = 'queued'` and `run_after <= now()`, plus `running`. State the definition once and use it for both the enqueue check and the claim gate.
- **Test**: `1l-T09`: 25 deferred `refresh_digest_coverage` jobs and 25 queued `poll_feed` jobs do not pause the trial; 20 claimable `enrich_item` jobs do.

### ME-06 — A runtime outage is counted as a candidate failure

- **Location**: §6.3 item 4, "Failure isolation (`L10`)".
- **Problem**: the counter increments on "an outage/model-missing error". If Ollama itself is down, production's breaker opens and shadow jobs fail too. Five failures later the trial is paused with a reason that blames the candidate, and it needs a manual resume (`L8`: a shared-configuration failure classified per item). The design also does not say whether shadow jobs are claimable while the production `chat_breaker` is open, or what a shadow job does after its second failed attempt.
- **Suggested fix**: the invariant is that only failures specific to the candidate count against the trial. Do not claim shadow jobs while the production chat breaker is open or half-open. Count `model_missing` and candidate-only errors; treat a runtime-unreachable error as a release without a counted failure. State the dead-letter outcome (no item state changes, no hook).
- **Test**: `1l-T09`: with the runtime unreachable, the trial stays `active` and `consecutive_failures` stays 0; with only the candidate missing, it pauses after 5.

### ME-07 — The dataset freezes calibration but not the prompt templates or the interest profile

- **Location**: `1l-D01`, §4.1 (`BakeoffDataset` fields), §4.2 item 7 (comparing two bake-off files that share `item_id`s).
- **Problem**: `1l-D01` says freezing guarantees that "every future re-run evaluates the exact same prompt". The system and user templates and the interest profile are not in the dataset, so they are read at run time. Within one run all models see the same prompt, which satisfies `FR-EVAL-01`. Across runs they may not, and the exit criterion is "bake-off reports reproduce within noise on a re-run".
- **Suggested fix**: either freeze the template texts and the profile markdown in the dataset, or record their ids, versions and a SHA-256 in every `BakeoffReport` and have `eval compare` and `eval judge` refuse (or warn loudly) when two reports differ. Correct the `1l-D01` wording to match what is frozen.
- **Test**: `1l-T07`: comparing two reports produced under different profile versions is flagged.

### ME-08 — The 24,000-character source cap makes larger-context bake-offs unlike production

- **Location**: §3 (`S5`/`S6`: "`extracted_text <= 24_000` chars"), §4.1 (`BakeoffCase.extracted_text`).
- **Found by**: verified. `1g` uses the same cap (`domain/evaluation.py:17`), but since `1k` the article budget scales with context: 15,200 tokens at 32,768 (roughly 60,000 characters), against 3,800 tokens at 8,192.
- **Problem**: a candidate evaluated at a context above about 12K sees a truncated article that production would not truncate. Latency, verbosity and faithfulness then differ from production at that context.
- **Suggested fix**: cap at the article budget of the largest context the export is meant to support (an `--max-num-ctx` option, default the current effective context), record that value in the dataset, and have the runner refuse a `--num-ctx` above it.
- **Test**: `1l-T06`: an export for 32K keeps a 50,000-character article whole; a run at a higher context than the export supports is refused.

### ME-09 — Gates `G1` and `G3` do not use the measured noise floor

- **Location**: §8.1 (`G1`: tolerance `0.0`; `G3`: fixed `0.02`), `1l-D02`.
- **Problem**: investigation §6.4 says "no worse, beyond noise". The design measures noise with two baseline passes but uses it only for tier agreement. On 60 cases one stochastic schema failure is 1.7 points, so with zero tolerance the baseline's own second pass can fail `G1` against its first. The fixed HHEM margin has no measured basis either. The error is in the safe direction (a false `keep_baseline`), but it makes the first decision depend on chance.
- **Suggested fix**: compute each gated metric for both baseline passes and define "no worse" relative to them, for example candidate ≥ min(pass 1, pass 2) minus a stated margin. Record the pass-to-pass difference next to each gate in the decision record.
- **Test**: `1l-T04`: a candidate equal to the baseline's worse pass passes `G1` and `G3`; one clearly below both fails.

### ME-10 — The agreement gate is statistically weak at its defaults and has undefined cases

- **Location**: §7.2, §6.4, §8.1 (`G4` Path B).
- **Problem**:
  1. `min_overlap = 10` with κ ≥ 0.60 on three categories is weak evidence; the interval on κ at `n = 10` is very wide. `FR-EVAL-05` fixes the κ threshold, not the overlap.
  2. Nominal κ is undefined when either rater uses one category only. With `hhem_margin = 0.05`, HHEM labels may be almost all `tie`. The design defines this case for the weighted κ (`None`) but not for `kappa_nominal`, and does not say that `None` fails the gate.
  3. Path B needs "Judge `decisive_votes >= 20`" without saying over which items: the bake-off set, the voted A/B set, or both.
  4. `wilson_ci_95` is undefined at `n = 0` (all votes "same" or "both bad"). The `tie` outcome tests `ci_low <= 0.50 <= ci_high`.
- **Suggested fix**: raise the default overlap (30 matches the A/B target) or require the lower bound of an interval on κ to clear a floor; define undefined κ as a failed gate with a named reason; name the item set for Path B; define the `n = 0` interval as `(0.0, 1.0)`.
- **Test**: `1l-T02`/`1l-T04`: all-tie labels, `n = 0`, and each Path B item set.

### ME-11 — Blindness is weaker than `1l-D07` states

- **Location**: `1l-D07` ("neither reloads nor DevTools leak which panel is A vs. B"), §6.5.
- **Problem**: the baseline panel is the item's current enrichment. The owner may already have read it in the normal view, and the client holds it in its local cache, so the baseline is recognisable by its text. If only one side has `research_context` (see `ME-02`), that also identifies it. This limits the method; it is not a server leak.
- **Suggested fix**: state the limit in the design and the decision record. Order Compare so that unread items come first, and record in each vote whether the item was already read so the report can show the win rate for unread-only votes.
- **Test**: `1l-T10`: the report includes the read/unread split.

### ME-12 — Where `eval decide --apply-catalog` runs, and where the artefacts live, is not specified

- **Location**: §8.2, §3 (`S5`/`S6`: "rejects `--out-record` paths resolving outside the repository root"), §1.1 item 6.
- **Problem**: the `smartrss` CLI normally runs inside the `api` or `worker` container, where the catalog is the packaged copy and there is no repository or `docs/` directory. The first decision record is an exit criterion and needs: a dataset and reports produced on `loveland`, an A/B export from the production database, and a catalog edit committed from a checkout. The design does not say which step runs where or how files move. The dataset and reports hold full article text and feedback reasons; nothing says they stay out of git (there is no ignore rule today).
- **Suggested fix**: add a short runbook: which commands run in the container and which from a checkout with `uv run`; the directory for datasets and reports and its `.gitignore` entry; that only the Markdown record and `catalog.yaml` are committed, with report SHA-256s in the record.
- **Test**: `1l-T12`: `decide` run from a directory that is not a checkout fails with a clear message.

### ME-13 — Documentation updates and the topology decision are not listed

- **Location**: whole document (no "docs to update" section).
- **Problem**: earlier designs list the documents that change with the implementation. This one adds two tables and a column (`data-model.md`), a new opt-in container with its own dependency set (`architecture.md`, and ADR 0001's container topology), four env vars (`.env.example`), a new navigation view, and a `docs/evaluations/` directory (`docs/README.md`). `1i` recorded its host-native transcriber in ADR 0007.
- **Suggested fix**: add the list, and either a short ADR for the `eval` profile (CPU-only classifier container, separate lockfile, never started by default) or a dated amendment to ADR 0001.

## 3. Nit

- **`ME-14`** — §6.3 item 3 says shadow jobs "automatically execute together in a single burst". With the enqueue hook at the end of each `run_enrich_item`, a quiet queue runs each shadow job right after its production item, so each one costs two model loads. State the expected number of swaps per day at the default quota, or enqueue only from the scheduler tick.
- **`ME-15`** — §6.1 `ck_model_ab_trials_distinct_target` compares raw names. `qwen3.5:35b-a3b-q8_0` and its `-ctx256k` alias are the same model; the API should compare canonical names (`canonical_model_name`).
- **`ME-16`** — §6.5 does not say whether votes are accepted on a `paused`, `completed` or `cancelled` trial.
- **`ME-17`** — §6.3 item 2: the quota check and the enqueue can run concurrently in the worker hook and the scheduler tick, so the quota can be exceeded by one. Say that this is accepted, or take the trial row lock.
- **`ME-18`** — §4.2 item 3: `mem_info_vram_used` excludes GTT. On a small-carve-out APU the peak would be under-reported; record `mem_info_gtt_used` as well, or say the figure is valid only where the carve-out holds the model.
- **`ME-19`** — `1l-T16` (c) lists "first decision record generated" as a `live_llm` test. It needs owner votes over several days, so it is a milestone deliverable, not a test. Per the owner decision of 2026-12-06 (§4), the deliverable is a record written through the real workflow whose verdict may be `inconclusive`.

## 4. Owner decisions (2026-12-06)

The design raised three questions and the review raised three more. The project owner decided all of them on 2026-12-06.

| Topic | Decision | Effect |
| :--- | :--- | :--- |
| `1l-Q1` HHEM loading | Option A: load the pinned `model.safetensors` directly into `T5ForTokenClassification`, no `trust_remote_code`, offline at scoring time. | As designed (`1l-D03`). |
| `1l-Q2` A/B scope | Option A: shadow enrichment and Compare cover `content_kind == "article"` only. Digests are evaluated by the bake-off, HHEM and the `1i` digest harness. | As designed. |
| `1l-Q3` Daily GPU budget | Option A: default `EVAL_DAILY_GPU_HOURS_BUDGET = 4.0`, overridable per run. | As designed. |
| First decision record | Implementation approval requires a record written through the real workflow with the evidence available at review time. Its verdict may be `inconclusive`. A conclusive record follows later as an ordinary catalog change. | Design §1.1 item 6 and `1l-T16` (c) state this (`ME-19`). |
| Model or context change during a trial | The change succeeds and the active trial is auto-paused with a reason. Resume only while the effective configuration matches the trial's baseline. | Recorded in `ME-02`. |
| Tier pick label | Absolute: tier 3–5 → `thumbs_up`, tier 1–2 → `thumbs_down`. An existing thumbs vote on the item is kept and no new event is recorded. | Recorded in `ME-03`. |

## 5. Verification performed

**Verified:**

- **HHEM revisions.** The Hugging Face API reports `vectara/hallucination_evaluation_model` at `de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8` (last modified 2026-10-06) and `google/flan-t5-base` at `7bcac572ce56db69c1ea7c8af255c5d7c9672fc2`. Both match §2.
- **HHEM architecture.** `modeling_hhem_v2.py` at the pinned revision builds `T5ForTokenClassification(AutoConfig.from_pretrained(config.foundation))` as `self.t5`, which supports the `t5.` prefix and the direct-loading plan. I did not read `predict()` or `configuration_hhem_v2.py` in this pass, so the prompt string and the missing truncation are as the design reports them.
- **Feedback types** (`ME-03`): `feedback/service.py:513-518`, `domain/feedback.py:22`.
- **Raw-SQL readers** (`ME-04`): `jobs/metrics.py:306-320`, `jobs/queue.py:1273`, `worker/stages/cluster_item.py:298`.
- **`sync_log` hook**: `db/sync_log.py:344-345` returns `("item", obj.item_id)` for every `ItemEnrichment`, as §6.2 says.
- **Deferred jobs** (`ME-05`): `worker/stages/enrich_item.py:2120-2132`.
- **Source cap** (`ME-08`): `domain/evaluation.py:17`.
- **No deletes of `item_enrichments`** exist in `backend/src`, so the `ON DELETE CASCADE` on the vote table's enrichment references cannot lose votes today.

**Inferred, not run:** `ME-01` (from the worker's unload logic), the memory behaviour of two co-loaded models on a 32 GiB host, and the `eval-hhem` container fitting in 2 GiB (the design defers this to `X-L2`). I did not re-check the line numbers in the §6.2 table one by one.

## Resolutions (2026-12-06)

Addressed all 19 design review findings (`ME-01`–`ME-19`) and recorded all 6 owner decisions in [`docs/design/1l-model-evaluation.md`](../design/1l-model-evaluation.md), [`docs/decisions/0008-opt-in-eval-classifier-profile.md`](../decisions/0008-opt-in-eval-classifier-profile.md), [`docs/data-model.md`](../data-model.md), [`docs/architecture.md`](../architecture.md), [`docs/design/README.md`](../design/README.md), and [`docs/README.md`](../README.md).

### Major
- **`ME-01`** — Fixed. Adopted Option 1 in `1l-model-evaluation.md` §1.1, `1l-D06`, §4.2 item 6, and `1l-T07`: cooperative mode (`LOCK_LLM_SLOT` per case) is allowed **only** when every model in `--models` canonically matches the active production model at its active `num_ctx`. Evaluating any non-active model or alternate context requires `--exclusive` (failing fast with exit `2` otherwise), which unloads the active model before the first candidate, unloads between models, and unloads the last candidate in `finally` so only one chat model is ever loaded.
- **`ME-02`** — Fixed (incorporating 2026-12-06 owner decision). Updated `1l-model-evaluation.md` §6.1, §6.3, §6.5, `1l-T05`/`1l-T09`/`1l-T10`, and `data-model.md`:
  - Added `item_enrichments.baseline_enrichment_id` (`REFERENCES item_enrichments(id) ON DELETE RESTRICT`, `CHECK (trial_id IS NULL OR (is_current = FALSE AND baseline_enrichment_id IS NOT NULL))`).
  - `shadow_enrich_item` verifies exact baseline parity (`canonical_model_name`, `num_ctx`, `prompt_config_id`, `user_prompt_config_id`, `interest_profile_version`, `feed_instructions_hash`), passes identical `ResearchSource` rows (`entry_id IS NULL AND fetch_status = 'ok' AND created_at <= baseline.created_at`, or `[]` when `baseline.research_context is None`), and re-checks post-I/O that `baseline_enrichment` is still current and `trial.status == 'active'`.
  - `GET .../next` joins directly to `shadow.baseline_enrichment_id`, excludes drifted pairs into `stale_pairs_count`, and returns an opaque HMAC `pair_token`; `POST .../votes` requires `pair_token` and returns `409 pair_changed` on mismatch.
  - `apply_llm_config_change()` and `revert_llm_config_change()` auto-pause any active trial in the same Phase-2 transaction (`pause_reason = "auto_paused_config_change: ..."`) and cancel queued shadow jobs; `PATCH /api/v1/eval/trials/{id}` resume requires effective canonical `(model, num_ctx)` to match the trial's baseline (`409 baseline_mismatch` otherwise).
- **`ME-03`** — Fixed (incorporating 2026-12-06 owner decision). Added the explicit Tier-Pick → `1g` Feedback Label mapping table in `1l-model-evaluation.md` §6.5 and `1l-T10`: resolved tier `3..5` → `thumbs_up`, `1..2` → `thumbs_down`, with `reason_text = "ab_compare:trial=<uuid>:tier=<1..5>"` via `record_item_feedback_online()` in the same transaction (`C7`, `C10`). When the item already has an active thumbs vote (`thumbs_up`/`thumbs_down`), it is preserved untouched (`recorded_feedback_type = null`, `feedback_skip_reason = "existing_item_vote_preserved"`).
- **`ME-04`** — Fixed. Updated `1l-model-evaluation.md` §4.1, §6.1, §6.2, `1l-T05`/`1l-T08`, and `data-model.md`:
  - Added raw-SQL sites (`jobs/metrics.py:307–320`, `jobs/queue.py:1273`, `worker/stages/cluster_item.py:298`) to the §6.2 audit table and required `AND trial_id IS NULL` in `jobs/metrics.py`'s `retry_sql` so shadow rows never pollute System Health parse-retry rates.
  - Extended `1l-T08` static guard to scan both ORM `ItemEnrichment` AST references and all string literals / `sa.text(...)` referencing `item_enrichments`, verified with a negative raw-SQL fixture.
  - Changed `item_enrichments.trial_id` FK from `ON DELETE SET NULL` to `ON DELETE RESTRICT`.
  - Defined `DailyVolumeSnapshot` (`items_per_day`, `digests_per_day`, `transcriber_gpu_minutes_per_day`) strictly over `stage_metrics` (`job_type IN ('enrich_item', 'enrich_digest_entries', 'transcribe_audio') AND status = 'ok'`), excluding shadow and history rows.

### Minor
- **`ME-05`** — Fixed. Defined one shared SQL helper `count_claimable_prod_llm_jobs(session)` (`job_type` in production `LLM_JOB_TYPES` excluding `shadow_enrich_item`, `status = 'running' OR (status = 'queued' AND run_after <= now())`) used by both enqueue and claim gates (`1l-model-evaluation.md` §6.3, `1l-T09`).
- **`ME-06`** — Fixed. Excluded `shadow_enrich_item` from claiming while production `chat_breaker` is open or half-open; classified runtime-unreachable/transport errors as non-counted releases (`run_after = now() + 60s`, `consecutive_failures` unchanged) while only candidate-specific errors increment `consecutive_failures`; documented dead-letter outcome (job `failed` only, zero item/sync side effects) (`1l-model-evaluation.md` §6.3, `1l-T09`).
- **`ME-07`** — Fixed. Added `BakeoffPromptsSnapshot` (`system_prompt_id/sha256/template`, `user_prompt_id/sha256/template`, `interest_profile_version/sha256/markdown`) to `BakeoffDataset`, used by default on bake-off runs (`--use-live-prompts` opt-in), stamped into `BakeoffReport.provenance`, and checked by `eval compare` and `eval judge` (refusing mismatched SHA-256s unless `--allow-prompt-mismatch`). Aligned `1l-D01` wording (`1l-model-evaluation.md` §1.3, §4.1, §4.2, §7.1, `1l-T06`/`1l-T07`).
- **`ME-08`** — Fixed. Added `--max-num-ctx` to `bakeoff-export` (default = effective `num_ctx`), deriving `max_extracted_chars = max(24_000, compute_context_scaled_budgets(supported_max_num_ctx).max_article_content_tokens * 5)`, storing `supported_max_num_ctx` in `BakeoffDataset`, and refusing `bakeoff --num-ctx > supported_max_num_ctx` (`exit 2`) (`1l-model-evaluation.md` §3, §4.1, §4.2, `1l-T06`).
- **`ME-09`** — Fixed. Scored validity and HHEM on both baseline passes (`pass_1`, `pass_2`), defined `G1` and `G3` against `min`/`max` of both passes plus pass-to-pass spread `Δ_noise`, and recorded both passes and `Δ_noise` in decision records (`1l-model-evaluation.md` §4.2, §5.2, §8.1, §8.2, `1l-T04`).
- **`ME-10`** — Fixed. Raised default `--min-overlap` to `30`, defined degenerate/single-category `kappa_nominal` → `None` as a failed agreement gate (`"kappa_undefined_single_category"`), defined G4 Path B judge `decisive_votes >= 20` strictly over the frozen `--bakeoff` item set (`bakeoff_set_summary`), and defined `wilson_ci_95(0, 0) == (0.0, 1.0)` (`1l-model-evaluation.md` §6.4, §7.1, §7.2, §8.1, `1l-T02`/`1l-T04`).
- **`ME-11`** — Fixed. Documented the inherent blindness limit on already-read items in `1l-D07` and decision records, ordered `GET .../next` with `items.state = 'unread'` first, added `model_comparison_votes.item_was_read`, and included separate `summary` (all votes) and `unread_only_summary` in `AbTrialReport` (`1l-model-evaluation.md` §1.3, §6.1, §6.4, §6.5, §8.2, `1l-T10`).
- **`ME-12`** — Fixed. Added §8.3 Execution Runbook & Artefact Hygiene: raw JSON artefacts live under git-ignored `eval-artifacts/`, `decide --apply-catalog` runs from a host git checkout and exits `2` outside a checkout, and only sanitized Markdown records (`docs/evaluations/*.md` with report SHA-256s) and `catalog.yaml` are committed (`1l-model-evaluation.md` §8.2, §8.3, `1l-T12`).
- **`ME-13`** — Fixed. Added §10.4 listing all docs and repo files updated with `1l`, and drafted [ADR 0008](../decisions/0008-opt-in-eval-classifier-profile.md) (status `Proposed`, indexed in `docs/decisions/README.md` and `docs/README.md`) covering the opt-in CPU-only `eval-hhem` Compose profile.

### Nit
- **`ME-14`** — Fixed. Removed the per-item `run_enrich_item` shadow-enqueue hook; shadow jobs enqueue strictly in batches from the periodic scheduler tick (~2 model swaps/day at default quota `10`, §6.3 item 2).
- **`ME-15`** — Fixed. `POST /api/v1/eval/trials` compares `canonical_model_name()` for baseline vs. candidate and stores canonical names in `model_ab_trials` (§6.1, §6.5, `1l-T10`).
- **`ME-16`** — Fixed. `POST /api/v1/eval/trials/{id}/votes` accepts votes on `active` and `paused` trials and rejects `completed`/`cancelled` trials with `409 trial_closed` (§6.5, `1l-T10`).
- **`ME-17`** — Fixed. Scheduler tick acquires `SELECT ... FROM model_ab_trials WHERE status = 'active' FOR UPDATE` before checking daily quota and enqueuing (§6.3 item 2, `1l-T09`).
- **`ME-18`** — Fixed. Peak memory reads `mem_info_vram_used + mem_info_gtt_used` delta on AMD sysfs (`peak_memory_source = "sysfs_vram_plus_gtt"`) so small-carve-out APUs capture GTT spillover too (§4.2 item 3).
- **`ME-19`** — Fixed (per 2026-12-06 owner decision). Moved the first decision record (`qwen3.5:35b-a3b-q8_0` vs. `qwen4:35b-a3b`, verdict may be `inconclusive`) out of `1l-T16` into an explicit Milestone Deliverable note under §10.3 and §1.1 item 6.

### Owner Decisions Recorded (§11 of `1l-model-evaluation.md`)
All 6 owner decisions of 2026-12-06 (`1l-Q1`–`1l-Q3` Option A, first decision record may be `inconclusive`, auto-pause trial on Level-2 model/ctx change, absolute tier-pick feedback mapping preserving existing votes) are recorded in `1l-model-evaluation.md` §11. No open questions remain.

## Verification pass (2026-12-06)

Verifier: Claude Code (Opus 5.5), on `milestone/1l` at `5277d56`. This is a design review, so there are no code fixes to revert. Each finding was checked by reading the revised design text and, where the fix names code, by checking that name or behaviour in `backend/src/smartrss` on this branch.

**`make check`**: exit 0. Backend 535 passed, 10 deselected, 89.95%; all critical modules at or above 90%. Scripts 32 passed, 94.87%. Frontend 111 passed in 14 files, all coverage gates passed. The test counts equal the `1k` pass-3 numbers, as expected for a docs-only change.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `ME-01` | ⚠️ | §4.2 item 6 pre-flight 3 refuses a cooperative run unless every model matches the active model and context; exclusive mode unloads before, between and after. The check runs once at start (`ME-01-F1`). |
| `ME-02` | ⚠️ | `baseline_enrichment_id` with the extended `CHECK` (§6.1), parity check and research-source rule (§6.3 item 4), `pair_token` and `409 pair_changed` (§6.5), auto-pause and guarded resume (§6.3 item 5) are all present. The research rule matches what production reads (`enrich_item.py:861-867`). Two gaps: `ME-02-F1`, `ME-02-F2`. |
| `ME-03` | ✅ | §6.5 mapping table: tier 3–5 → `thumbs_up`, 1–2 → `thumbs_down`, existing vote kept with `feedback_skip_reason`, `reason_text` prefix `ab_compare:`. Matches the owner decision and `domain/evaluation.py:194`. |
| `ME-04` | ✅ | §6.2 lists the three raw-SQL sites and requires `AND trial_id IS NULL` in `retry_sql`; the guard covers string literals with a negative fixture; both FKs are `ON DELETE RESTRICT`; volume comes from `stage_metrics`. Checked: the job types `enrich_item` and `enrich_digest_entries` exist (`enrich_item.py:1863`), inherited rows write no `ok` metric, and the System Health throughput query already filters `job_type = 'enrich_item'` (`jobs/metrics.py:299`), so shadow metrics do not appear there. |
| `ME-05` | ✅ | One helper `count_claimable_prod_llm_jobs` (§6.3 item 1), used by the enqueue tick and the claim gate. |
| `ME-06` | ⚠️ | Breaker gating, outage release and dead-letter outcome are specified. Timeouts are classified as outages (`ME-06-F1`). |
| `ME-07` | ✅ | `BakeoffPromptsSnapshot` in the dataset, used by default; SHA-256 check in `eval compare` and `eval judge`; `1l-D01` reworded. |
| `ME-08` | ✅ | `--max-num-ctx`, `supported_max_num_ctx`, `max_extracted_chars`, and pre-flight 1 refusal. `max_article_content_tokens` exists (`llm/prompts.py`). |
| `ME-09` | ✅ | §8.1 `G1` and `G3` are defined against both baseline passes and their spread; the record shows both passes. |
| `ME-10` | ✅ | Overlap default 30; undefined κ fails the gate with a named reason; Path B uses `bakeoff_set_summary`; `wilson_ci_95(0, 0) = (0.0, 1.0)`. |
| `ME-11` | ✅ | Limit stated in `1l-D07`; unread-first ordering; `item_was_read`; `unread_only_summary`. |
| `ME-12` | ✅ | §8.3 runbook; `eval-artifacts/` git-ignored; `decide --apply-catalog` exits 2 outside a checkout (`1l-T12`). |
| `ME-13` | ✅ | §10.4 list; ADR 0008 is `Proposed` and indexed in `docs/decisions/README.md` and `docs/README.md`. Accepting it is the owner's decision. |
| `ME-14` | ✅ | Enqueue only from the scheduler tick. |
| `ME-15` | ✅ | Canonical names compared and stored. |
| `ME-16` | ✅ | Votes accepted on `active` and `paused`; `409 trial_closed` otherwise. |
| `ME-17` | ✅ | Tick takes the trial row `FOR UPDATE` before the quota check. |
| `ME-18` | ✅ | VRAM plus GTT delta. |
| `ME-19` | ✅ | Moved out of `1l-T16` into a deliverable note; verdict may be `inconclusive`. |

16 resolved, 3 partially resolved. All six owner decisions are recorded in design §11 as decided.

### Follow-ups

#### ME-02-F1 (Minor) — Baseline parity must compare NULLs as equal

- **Location**: §6.3 item 2 (eligibility: "`(prompt_config_id, user_prompt_config_id, interest_profile_version, feed_instructions_hash)` equals the currently active configuration"), §6.3 item 4, §6.5 `GET …/next`.
- **Problem**: all four columns are nullable. `feed_instructions_hash` is `NULL` for every feed without curation instructions or notes (`llm/prompts.py:355-363`), which is the common case. A SQL `=` on these columns is never true for `NULL`, so most items would never be eligible and the trial would produce few or no pairs. This is the class found in `1k` as `MI-04-F1`. The design already handles it for `num_ctx` with `coalesce`, but not for these columns.
- **Expected fix**: state that parity is NULL-safe (`IS NOT DISTINCT FROM` in SQL, `==` on `None` in Python) in all three places, and add to `1l-T09`/`1l-T10` a feed with no instructions and a row with `prompt_config_id IS NULL` that must yield an eligible pair.

#### ME-02-F2 (Minor) — Whether a replaced baseline makes a pair stale is stated two ways

- **Location**: §6.4 (`stale_pairs_count`: "pinned baseline drifted or was replaced"), `1l-T10` ("rejects re-enriched item with `409 pair_changed`"), against §6.5 `GET …/next` and `POST …/votes`.
- **Problem**: the §6.5 predicates check only model, context and prompt parity of the pinned row. They do not require the pinned baseline to be current. The `pair_token` covers the pinned ids, which never change for a shadow row, so the token cannot detect a re-enrichment. As written, `1l-T10`'s `409 pair_changed` case cannot be produced by the §6.5 rules. It also matters for `ME-03`: the feedback snapshot is taken from the item's current row, which would not be the row shown.
- **Expected fix**: add "the pinned baseline row is still `is_current = TRUE`" to the eligibility predicate in `GET …/next` and to the check in `POST …/votes` (`409 pair_changed`), so the three sections agree.

#### ME-06-F1 (Minor) — A candidate that times out retries forever

- **Location**: §6.3 item 4, "Failure classification".
- **Problem**: the adapter raises `LLMUnavailableError` for request timeouts (`llm/adapter.py:553-554`). The design releases that error without counting an attempt or a trial failure. A candidate that is too slow at its context, or that fails to load, times out on every call. Each shadow job is then retried every 60 seconds without limit, and every try holds the LLM slot for the full timeout. The trial never pauses. Shadow jobs are claimed only while the production breaker is closed, so the runtime is known to be serving the production model at that point. The design also names `LLMTimeoutError` and `LLMModelMissingError`, which do not exist; the real classes are `LLMUnavailableError` and `LLMModelNotFoundError`.
- **Expected fix**: the invariant is that every shadow job runs a bounded number of times. Count a timeout as a candidate failure, or keep the release but cap non-counted releases per job (for example 3) and count the next one. Use the real class names. Add to `1l-T09`: a candidate that always times out pauses the trial after a bounded number of calls.

#### ME-01-F1 (Minor) — The cooperative check runs only at start

- **Location**: §4.2 item 6, pre-flight 3.
- **Problem**: a cooperative bake-off of the active model runs for a long time and releases the slot between cases. If the model or context is changed in Settings during the run, the worker switches to the new model and the bake-off keeps calling the old one. Two chat models are then loaded, which is the state `ME-01` describes.
- **Expected fix**: in cooperative mode, re-read the effective configuration after each slot acquisition; if it no longer matches, stop with a partial report (`abort_reason = "active_config_changed"`). Add the case to `1l-T07`.

### Notes (no action required for verification)

- `1l-T03` says `HhemClient` enforces a batch cap of 64; §5.2 says the client sends at most 32 pairs and the server accepts at most 64. Align the test row with §5.2.
- I did not re-check the line numbers in the §6.2 table one by one.

## Follow-up resolutions (2026-12-06)

Addressed all 4 pass-1 verification follow-ups (`ME-01-F1`, `ME-02-F1`, `ME-02-F2`, `ME-06-F1`) and aligned the `1l-T03` note in [`docs/design/1l-model-evaluation.md`](../design/1l-model-evaluation.md):

- **`ME-01-F1`** — Fixed. Updated `1l-model-evaluation.md` §4.2 item 6 and `1l-T07`: in cooperative mode, after **each** per-case `LOCK_LLM_SLOT` acquisition (before calling the LLM), the runner re-reads effective `(active_model, active_num_ctx)` via `load_effective_llm_config`; if it no longer canonically matches the cooperative run's `(model, eff_num_ctx)`, it releases `LOCK_LLM_SLOT` immediately, writes a partial `BakeoffReport(completed=False, abort_reason="active_config_changed")`, and exits `EX_TEMPFAIL = 75`.
- **`ME-02-F1`** — Fixed. Updated `1l-model-evaluation.md` §6.3 item 2, §6.3 item 4, §6.5 (`GET .../next` & `POST .../votes`), and `1l-T09`/`1l-T10`: all four nullable provenance columns `(prompt_config_id, user_prompt_config_id, interest_profile_version, feed_instructions_hash)` MUST be compared with NULL-safe equality (`IS NOT DISTINCT FROM` in SQL, `==` on `None` in Python — never bare SQL `=`). Added explicit `1l-T09`/`1l-T10` test cases covering `feed_instructions_hash IS NULL` and `prompt_config_id IS NULL`.
- **`ME-02-F2`** — Fixed. Updated `1l-model-evaluation.md` §6.5 (`GET .../next` and `POST .../votes`) and `1l-T10` to require `baseline.is_current = TRUE` on the pinned `shadow.baseline_enrichment_id` row in both endpoints — excluding replaced baselines into `stale_pairs_count` on `GET .../next`, and rejecting an item re-enriched between `GET` and `POST` with `409 pair_changed` (keeping §6.4, §6.5, `1l-T10`, and `ME-03`'s feedback snapshot consistent).
- **`ME-06-F1`** — Fixed. Updated `1l-model-evaluation.md` §6.3 item 4 and `1l-T09` to use the real `LLMAdapter` exception classes (`LLMUnavailableError`, `LLMModelNotFoundError`, `LLMClientError`, `LLMConfigOverflowError`, `LLMContextLengthError`, `LLMContextTruncatedError`, `EnrichmentParseError`) and enforce bounded retries: on `LLMUnavailableError`, probe `check_llm_health(force=True, model=active_prod_model)`; if the runtime is reachable (candidate timed out/hung while runtime stayed alive), immediately count it as a candidate failure (`consecutive_failures += 1`, auto-pausing at `5` without tripping production `chat_breaker`); if the runtime itself is unreachable, release with `run_after = now() + 60s` without incrementing `consecutive_failures`, capped durably at `MAX_SHADOW_OUTAGE_RELEASES = 3` (`job.payload["outage_releases"]`) before failing the attempt.
- **Note (`1l-T03`)** — Aligned `1l-T03` with §5.2: `HhemClient` batches `<= 32` pairs per HTTP request and `eval-hhem` `/score` rejects `> 64` pairs.

## Verification pass 2 (2026-12-06)

Verifier: Claude Code (Opus 5.5), on `milestone/1l` at `c0086ef`. The change since pass 1 is documentation only (design, this review, `docs/README.md`).

**`make check`**: exit 0. Backend 535 passed, 10 deselected, 89.96%; all critical modules at or above 90%. Scripts 32 passed, 94.87%. Frontend 111 passed in 14 files, all coverage gates passed. Same counts as pass 1.

| Follow-up | Verdict | Evidence |
| :--- | :--- | :--- |
| `ME-01-F1` | ✅ | §4.2 item 6: in cooperative mode the runner re-reads the effective configuration after each slot acquisition and stops with `abort_reason = "active_config_changed"` (exit 75) before calling the old model. `load_effective_llm_config` exists (`worker/llm_slot.py:230`). Case added to `1l-T07`. |
| `ME-02-F1` | ✅ | NULL-safe equality is stated in all three places: enqueue eligibility (§6.3 item 2), the pre-LLM check (§6.3 item 4) and both endpoints (§6.5). `1l-T09` and `1l-T10` add a feed with `feed_instructions_hash IS NULL` and a row with `prompt_config_id IS NULL`. |
| `ME-02-F2` | ✅ | `GET …/next` and `POST …/votes` both require the pinned baseline to be `is_current = TRUE`; a replaced baseline is counted in `stale_pairs_count` or returns `409 pair_changed`. §6.4, §6.5 and `1l-T10` now agree. |
| `ME-06-F1` | ✅ | §6.3 item 4: on `LLMUnavailableError` the stage probes the runtime. Reachable means a candidate failure (attempt consumed, counter incremented, pause at 5). Unreachable means a release, capped at 3 per job by a counter in the job payload, then the attempt fails. Every shadow job is therefore bounded. The class names match `llm/adapter.py`, and `check_llm_health(force=, model=)` and the `"unreachable"` status exist (`llm/adapter.py:1167`, `:210`). Cases added to `1l-T09`. |
| Note (`1l-T03`) | ✅ | Test row now says the client batches at most 32 pairs and the server rejects more than 64. |

All 19 findings and all 4 follow-ups are resolved. No new follow-ups. No residual risks need owner acceptance beyond the limits the design already states (blindness on already-read items, `ME-11`).

**Result:** **Verified.**

**Owner decision (2026-12-06):** the project owner approved the `1l` component design. ADR 0008, which the design depends on, is recorded as `Accepted` with it. Implementation may begin on `milestone/1l`.
