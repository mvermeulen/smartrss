# Investigation: Choosing, Evaluating and Configuring the LLM

- **Date:** 2026-12-05
- **Author:** Claude Code (Opus 5.5), at the project owner's request
- **Status:** Complete (2026-12-05). Owner answers from rounds 1–3 are recorded in §2. X-L0 ran (§8.1): `qwen4` is a safe drop-in but not shown to be better, so production stays on `qwen3.5` (Q-E). The §10 requirements were **approved by the owner and applied to `requirements.md` §4.10, §5 and §6 on 2026-12-05**. Next: the `1k` component design (Antigravity), then `1l`. X-L1 to X-L4 are still to run, during design.
- **Starting points from the owner:**
  1. Pick from a **predefined set of LLMs**, so SmartRSS is easier to set up on systems with different amounts of GPU memory (for example 32 GB). Candidate lists and memory sizes are in `~/source/2604`.
  2. **Evaluate how well the choices perform.** Example: `qwen4` just came out and is installed on loveland. Is it better, or do we keep what we have?
  3. **Set the choices from Settings**, including the LLM and the context length.
- **Related:**
  - [`1d` design](../design/1d-llm-adapter-and-enrichment.md): `LLMAdapter`, the `LLM_*` settings, overflow recovery.
  - [`1g` design](../design/1g-feedback-and-evaluation.md): `smartrss eval export|run|compare`, which already has `--model`.
  - `FR-AUD-09` in [`requirements.md`](../requirements.md): the three-level settings pattern (environment, app settings, per feed).
  - [ADR 0001](../decisions/0001-tech-stack-and-container-topology.md): host-native inference and a single LLM slot.
  - [Audio investigation](2026-12-03-audio-podcast-support.md) §12.5: `1j` wants one long call per episode, which needs a larger context.

---

## 1. The problem in one paragraph

SmartRSS has one chat model, set in the environment:
- `LLM_CHAT_MODEL=qwen3.5:35b-a3b-q8_0-ctx256k`;
- `LLM_NUM_CTX=8192` (validated to 2,048–65,536).

Changing either means editing `.env` and restarting the stack. Nothing tells you whether a model fits a given GPU, and nothing says whether a new model is better. The existing evaluation (`smartrss eval run --model …`) scores tiers against thumbs up/down. **Production has only 5 labelled items (2 up, 3 down)**, which is far too few to separate two good models.

So the three asks depend on each other:
- the catalog needs fit data;
- settings need the catalog, so they only offer safe choices;
- choosing between catalog entries needs an evaluation with some source of ground truth.

## 2. Owner decisions so far (2026-12-05)

| # | Question | Answer | Consequence |
|---|---|---|---|
| R1 | Where does the model list come from? | **A curated catalog plus discovery.** The owner also asked about public ratings and deployable benchmarks with ground truth, which §5 answers. | A checked-in catalog of vetted models, refreshed from `2604`; installed models outside it show as "unvetted". |
| R2 | Which systems need presets? | **The 128 GB APU (395/495), the 64 GB APU (about 32 GiB GPU), and later a GPU with about 16 GiB.** | Three tiers: 96, 32 and 16 GiB GPU. |
| R3 | What decides "is the model better"? | **Objective checks, a blind A/B in the app, and a bigger model as judge.** Not a labelling session. | §6 is built on these three, plus a local faithfulness classifier as a cheap check that is trained on human labels (§5.2). |
| R4 | What can Settings change? | **The chat model and the context length.** The embedding and transcription models stay in the environment and CLI. | This changes the `1d` rule that LLM settings are environment-only (§4.3). |
| Q-A | May X-L0 run now? | **Yes, now, holding the LLM slot** (production enrichment pauses). | Ran 2026-12-05 (§8). |
| Q-B | One context length or one per task? | **One value now.** A separate long-call value comes with `1j`. | S2 has a single `num_ctx`, and budgets scale with it. |
| Q-C | Order relative to Android Phase 2? | **All of this before Android.** | `1k`, then `1l`, then Phase 2 `2A`. The Android investigation is paused at its checkpoint. |
| Q-D | Is a heavy optional evaluation container acceptable for HHEM? | **Yes, as an opt-in compose profile.** | S4 is in scope; the production images don't change. |
| Q-E | What happens in production after X-L0? | **Keep `qwen3.5:35b-a3b-q8_0` until the `1l` blind A/B and HHEM decide.** | No production change. `qwen4` stays installed as the first candidate. |
| Q-F | How do the draft requirements proceed? | **The owner reviews §10, then they are applied** to `requirements.md` after approval. | Nothing is applied yet. |
| Q-G | Calibration examples in bake-offs? | **Match production by default** (same calibration examples as production would use), with an option to turn them off. | Added to `FR-EVAL-02`. X-L0 ran with them off, which is a known limit of §8.1. |

## 3. What exists today

| Area | Today | Gap |
|---|---|---|
| Model choice | `LLM_CHAT_MODEL` from the environment. There is also a DB-level override: the active `enrichment_system` or `enrichment_user` prompt config's `model_override` wins over the environment (`resolve_effective_model`, `prompts.py:31`). | No list of choices, no fit check. The existing `model_override` precedent should be folded into the S2 design, so there is one documented precedence order, not two. |
| Context | `LLM_NUM_CTX` (default 8,192, maximum 65,536), sent as `options.num_ctx` on each Ollama request. llama.cpp caps it at the server's `n_ctx` (`adapter.py:350`). | The `-ctx256k` in the model tag doesn't matter, because SmartRSS sends its own `num_ctx`. Prompt budgets (`MAX_RESEARCH_TOKENS = 2400`, `MIN_ARTICLE_CONTENT_TOKENS = 512`) are fixed and not scaled to the context. |
| Provenance | Every `item_enrichments` row stores `model_name`, prompt IDs, profile version, latency, tokens and `parse_retries` | Good: you can already compare models' behaviour from the table. |
| Evaluation | `smartrss eval export/run/compare` (tier alignment with thumbs, pairwise concordance, tier histogram, parse retries, p50/p95 latency), plus the `1i` digest-entry evaluation against owner-rated entries | Ground truth is 5 thumbs. Nothing measures summary faithfulness or usefulness. |
| Runtime facts | Ollama 0.40.21. `qwen4:35b-a3b` (34.4 GiB) is installed next to `qwen3.5:35b-a3b-q8_0` (35.2 GiB). The embedder is `nomic-embed-text` (0.3 GiB), and whisper shares the GPU (`1i`). | — |
| `~/source/2604` | `models.txt` (about 45 models), `model_meta.json` (size and attention layout from the GGUF header), `model_tiers.tsv` (largest context that fits at each tier from 8 to 160 GiB, q8_0 KV), `variants.tsv`, plus Modelfiles and llama.cpp presets for each tier | Built for a general workstation. Its "fit" means the model's *full* context, but SmartRSS runs at 8K, so many more models fit for SmartRSS than the table suggests. |

## 4. Alternatives and trade-offs

### 4.1 The catalog (R1)

| Option | For | Against |
|---|---|---|
| **A checked-in catalog plus discovery (chosen).** `backend/src/smartrss/llm/catalog.yaml`, generated from `2604` by a script and then curated by hand. | Versioned with the prompts it was vetted against, reviewable, and works on a fresh machine without `2604`. | It must be refreshed when `2604` changes (a script plus a CI check that it parses). |
| Read `2604` at runtime | No duplication | Couples SmartRSS to a personal repository and its file layout. |
| Discovery only | No upkeep | No recommendations, so it doesn't answer "what should a 32 GiB box use?" |

**A catalog entry (sketch):**
- `name` (the runtime tag) and `family`;
- `size_gib` and `kv_mib_per_1k` (both from `2604`);
- `trained_ctx` and `runtimes` (`ollama`, `llamacpp`);
- `thinking` handling: `think=false` works, or the model needs `chat_template_kwargs`, or it can't disable thinking;
- `vetted` (`yes`, or `experimental` with a date);
- `recommended_for_tiers`, for example `[96]`;
- `eval_report` (the path or ID of the last bake-off report);
- `public` (informational links and scores, §5.1).

**Fit estimate:** `size_gib + kv_mib_per_1k × num_ctx / 1024 / 1024 + co-resident models (the embedder, plus whisper if on the same GPU) + headroom`.

It is checked against a **GPU budget**: `LLM_GPU_BUDGET_GIB` (environment), or detected the way `2604/query_gpu.sh` does it.

The UI shows three states: fits, tight, or doesn't fit. "Doesn't fit" can't be selected.

**First-pass presets** (to confirm by bake-off; the sizes come from `model_tiers.tsv`):

| GPU tier | Default candidate | Alternatives to evaluate |
|---|---|---|
| 96 GiB (128 GB APU) | `qwen3.5:35b-a3b-q8_0` (current) | `qwen4:35b-a3b`, `qwen3.5:122b` (75.8 GiB; slower, leaves little room for whisper) |
| 32 GiB (64 GB APU) | `qwen3.6:35b` (21.1 GiB, Q4) | `qwen3.8:27b-mtp-q4_K_M` (16.5), `gemma4:26b` (17.4), `flint:40b` (21.3), `inkling-2-mini` (17.0) |
| 16 GiB | `qwen3.5:9b` (6.1) | `gemma4:12b` (7.5), `mimo-v2.6:9b` (6.1), `ornith-1.5:9b` (6.2), `gpt-oss:20b` (12.8, tight) |

> **Amendment (2026-12-06):** Following the 2026-12-06 `~/source/2604` model list refresh, the 32 GiB candidate `flint:40b` is replaced by `flint-1.1:40b-a2b` (Flint 1.1, released 2026-12-02; 22.5 GiB), and `ornith-1.5:35b` (21.1 GiB) is added as a 32 GiB candidate. (`ornith-1.5:122b`, `nemotron-3.5-super:120b`, `laguna-s-2.1:latest`, `minimax-m2.7:230b`, and `qwen3.5:4b` were also added to `catalog.yaml`; `glm-4.5-air:106b`, `flint:40b`, `mistral-small:24b`, and `mistral-nemo:12b` were removed. Tier presets are unchanged pending `1l`.)

### 4.2 Context length (R4)

- **What it buys:**
  - less truncation of long articles and PDFs;
  - more research excerpts and calibration examples;
  - more digest entries per call;
  - `1j` whole-episode summaries.
- **What it costs:**
  - KV memory (`kv_mib_per_1k`: 11–13 MiB per 1K tokens for the Qwen MoE models, 85–170 for dense Mistral and Llama);
  - prefill time;
  - with Ollama, a **model reload** whenever `num_ctx` changes between requests.
- **Budgets:** today they are mostly fixed constants, so raising `num_ctx` alone mainly helps the article text. Budgets should scale with the context: article share, research share, calibration examples and the digest batch size.
- **One context or one per task:**
  - A single `num_ctx` is simplest and avoids reloads.
  - Per-task values (enrichment, digest, long summary) fit `1j`, but each switch reloads the model on Ollama.
  - Lean: one value now, plus a separate long-call value only when `1j` arrives. See question Q-B.
- **Ceiling:** `LLM_MAX_NUM_CTX` (environment) replaces the hard-coded 65,536. Settings can't go above the ceiling, the model's trained context, or what fits the GPU budget.
- **llama.cpp:** the context is fixed when the server starts, so Settings can only go *down* from the server's `n_ctx`. The adapter already caps it. The UI should say so.

### 4.3 Settings (R4) and the `1d` environment-only rule

`1d` keeps all LLM endpoint settings in the environment only. Following the `FR-AUD-09` pattern:
- **Level 1, environment (unchanged plus ceilings):** runtime, base URL, API key, `LLM_GPU_BUDGET_GIB`, `LLM_MAX_NUM_CTX`, and the embedding model.
- **Level 2, app settings (Settings → "Model" card and `smartrss llm config get|set`):**
  - `chat_model`, chosen only from models that the runtime reports as **installed** and that **fit**;
  - `num_ctx`, within the ceilings.

  The environment value is the default until an app setting overrides it.
- **No pulling or deleting models from the UI.** That stays a host-side, CLI-only operation (`ollama pull`, `2604/pull_models.sh`). This keeps the API from becoming a way to fill the disk or pull arbitrary weights.
- **Taking effect:** new jobs use the new values without a restart. Running jobs finish on the old model. The change is audited, like `research_policy` changes.
- **Re-enrichment:** optional and never automatic. The `1g` per-feed unread re-enrichment can be offered as "re-enrich unread with the new model".
- **Rollback:** "previous model" is one click, and health shows the effective values and where each comes from.

## 5. Public ratings and deployable benchmarks (the owner's R1 question)

### 5.1 Public ratings: useful for picking candidates, not for deciding

| Source | What it measures | Usefulness for SmartRSS |
|---|---|---|
| [Vectara hallucination leaderboard](https://github.com/vectara/hallucination-leaderboard) (README updated 2026-11-30) | The hallucination rate when summarising short documents, judged by the HHEM model. It lists Qwen3.5 Flash and Plus (about 10.5–10.7 %) but **no Qwen4 yet**. | The closest public match to TL;DR faithfulness. But it tests API or full-precision versions, not the local Q4/Q8 GGUFs with thinking off at 8K. |
| [FaithJudge](https://github.com/vectara/FaithJudge) (EMNLP 2025) | Faithfulness in summarisation, question answering and data-to-text, judged by an LLM against human-labelled examples | The same caveat. Mostly older open models. |
| [LLM-AggreFact](https://llm-aggrefact.github.io/blog) | How well models *check* claims against a grounding document | Relevant if a model is used as a judge, not for picking the enrichment model. |
| Artificial Analysis Intelligence Index | General ability; scores `qwen4-35b-a3b` 25 on v5.0.2 and flags **severe verbosity** ([coverage](https://www.cometapi.com/qwen4-35b-a3b-released/)) | Verbosity matters here: SmartRSS caps output at `LLM_MAX_OUTPUT_TOKENS=1024` and has a throughput budget. The bake-off should watch completion tokens and truncation. |
| Qwen4 launch charts ([coverage](https://neurohive.io/en/news/qwen4-35b-a3b-open-model/)) | Coding and agentic benchmarks against Qwen3.8 | Not the SmartRSS task. There is no published head-to-head with Qwen3.5 or 3.6-35B-A3B. |
| [JSONSchemaBench](https://arxiv.org/pdf/2501.10868) | Following a JSON schema | SmartRSS uses schema-validated JSON, but Ollama's `format` constrained decoding makes this mostly a non-issue. Measure parse retries locally instead. |

**Conclusion:**
- Public ratings narrow down which models to try and give warnings (such as Qwen4's verbosity), but none of them measures SmartRSS's task on SmartRSS's quantised models.
- Store them in the catalog as **informational links**, not as scores used for decisions.

### 5.2 Deployable benchmarks with ground truth

| Candidate | Ground truth | Fit | Lean |
|---|---|---|---|
| **HHEM-2.1-open** (Vectara's open faithfulness classifier, on Hugging Face). It scores whether a summary is supported by its source. | Trained on human faithfulness labels. The public leaderboard uses it. | Runs on the **CPU**, so it doesn't compete with the LLM slot. It scores SmartRSS's own TL;DR and takeaways against `extracted_text`. Needs `transformers` and `torch` (heavy), so put it in an **optional evaluation container or profile**, not the API or worker image. Long articles need chunking. | **Adopt** as the automatic faithfulness metric in the bake-off. |
| A Vectara-style mini run: summarise a public document set and score it with HHEM | The same as above, plus comparability with the public board | Gives "our Q4 qwen4 vs the published Qwen3.5 numbers". Check whether the current leaderboard dataset is public; the original one was. | Optional, run once per new family. |
| LLM-AggreFact datasets | Human claim labels | Tests a model as a *judge*. Use it to check the judge in §6.3 before trusting it. | Use it to validate the judge, not to choose the enrichment model. |
| MIND (Microsoft News clicks) | Click logs from about 1M users | Clicks from other people with other interests. The tier task depends on *your* profile. | Reject. |
| IFEval-style checks | Programmatic | SmartRSS's own instructions (2–5 takeaways, depth-type enum, ID-only digest references, no invented links) can be checked directly. | Fold into the objective checks (§6.1). |

## 6. Evaluation design (R3)

All of this builds on `1g`'s zero-mutation runner and the `LOCK_LLM_SLOT` handling:
- `--exclusive` for overnight runs;
- otherwise it yields the slot to production work.

### 6.1 E-1: Objective bake-off (no labels)

`smartrss llm bakeoff --models a,b[,c] --sample N [--num-ctx K] --out report.json`

It replays a frozen sample with the production prompts. The sample is recent items stratified by feed, content kind and depth, digests included, exported once so every model sees the same input. Per model it reports:

| Group | Measures |
|---|---|
| **Validity** | Schema-valid rate; parse retries; enum and range violations; for digests: missing, extra or duplicate entry IDs (the `1h` ID-only contract); invented URLs in takeaways or rationale; output truncated at the token cap |
| **Behaviour** | Tier histogram and tier-5 share; agreement with the current model (exact and ±1, Cohen's κ); completion tokens (verbosity); takeaway count and length |
| **Cost** | p50/p95 latency; prefill and generation tokens per second; load time; peak memory (from `ollama ps` or the runtime); **headroom against the daily volume**: items per day × p50 must fit in the GPU hours left after whisper |
| **Faithfulness** | HHEM score distribution and the share below a threshold (§5.2) |

### 6.2 E-2: Blind A/B in the app

- **Shadow enrichment:** a candidate model enriches a small daily quota (for example 10 items) as **non-current** `item_enrichments` rows, marked `trial_id`. They are never shown in normal reading and never synced as current.
- **A "Compare" view** (online only): two TL;DR, takeaway and tier panels, in random order, with labels hidden. You pick A, B, "same", or "both bad", and can optionally pick the better tier.
- **Storage:** votes go into a `model_comparison_votes` table. Each vote is also turned into a thumbs-style tier label, so the `1g` dataset grows as a side effect.
- **Result:** a win rate with a confidence interval after about 30–50 votes. Stop early when the interval excludes 50 %.

### 6.3 E-3: A bigger model as judge

- **Judge:** `qwen3.5:122b` (75.8 GiB; on the 96 GiB tier only).
- **Comparison:** pairwise faithfulness and usefulness against the source text, in both orders (A/B and B/A) to cancel position bias, with a fixed rubric.
- **Scheduling:** it only runs overnight with `--exclusive`, because it occupies the GPU.
- **Before trusting it:**
  - its agreement with HHEM and with the owner's E-2 votes must be at least a set threshold (for example κ ≥ 0.6);
  - optionally, check it on a slice of LLM-AggreFact.
- **On smaller tiers:** there is no local judge, so they rely on E-1 and E-2, or a report brought over from the big host.

### 6.4 Decision rule (lean, for owner approval)

Promote a candidate to `recommended` for a tier when all of these hold:
- E-1 validity is no worse than the current model, and it is within the throughput budget;
- HHEM faithfulness is no worse, beyond noise;
- **and** either the E-2 win rate is above 50 % with its confidence interval clear of 50 %, or E-2 is a tie and E-3 prefers the candidate.

The promotion and its report are recorded in the catalog entry.

## 7. Proposed small steps

| Step | Scope | Depends on | Answers |
|---|---|---|---|
| **X-L0 Quick `qwen4` check (experiment, now)** | Run E-1 by hand with a script in `experiments/` over about 50 frozen items: `qwen3.5:35b-a3b-q8_0` vs `qwen4:35b-a3b`, at 8K, `--exclusive` overnight | GPU time only | The owner's `qwen4` question, before any milestone |
| **S1 Catalog and fit estimate** | `catalog.yaml` plus the generator from `2604`; discovery from the runtime (`/api/tags`, `/api/show`); fit estimate; `smartrss llm models` (a CLI listing with fit); health shows the effective model and context | — | R1, R2 |
| **S2 Settings: model and context** | Level 1 ceilings; level 2 `chat_model` and `num_ctx` (CLI plus a Settings card; installed and fitting models only); audit; takes effect without a restart; rollback; budgets scaled to the context | S1 | R4 |
| **S3 Objective bake-off** | `smartrss llm bakeoff`, a frozen dataset, the §6.1 metrics, and a comparison table (extends `eval compare`) | S1 | R3 (objective) |
| **S4 Faithfulness classifier** | An optional evaluation profile with HHEM-2.1-open on the CPU; wired into the bake-off | S3 | R3, R1 question |
| **S5 Blind A/B** | Shadow-enrichment quota, `trial_id`, the Compare view, votes, win-rate report | S2 (choosing the trial model) | R3 (owner) |
| **S6 LLM judge** | Pairwise judge in both orders, its agreement check, overnight scheduling | S3, S5 (for the agreement check) | R3 (judge) |
| **S7 Presets for each tier** | Run S3, S4 and S6 on the 96 GiB tier, and S3 on 32 and 16 GiB (smaller models on loveland under a fake budget, then confirmed on real hardware later); record the recommendations in the catalog; `make setup` suggests a preset from the detected GPU | S1–S6 | R2 |

**Possible milestone grouping** (to settle in round 2):
- **`1k` Model Catalog and Settings:** S1 and S2.
- **`1l` Model Evaluation:** S3 to S6.
- **S7:** operational follow-up work, not a milestone.

## 8. Experiments

| ID | Experiment | Answers |
|---|---|---|
| X-L0 | E-1 by hand: `qwen3.5:35b-a3b-q8_0` vs `qwen4:35b-a3b` on about 50 frozen recent items (articles plus 5 digests), at 8K, thinking off | Validity, verbosity, latency, tier agreement, and whether Qwen4 accepts `think=false` |
| X-L1 | Does changing `num_ctx` reload the model on Ollama 0.40.21, and how long does it take? | How costly per-task contexts are |
| X-L2 | Install HHEM-2.1-open in a throwaway virtual environment; score 50 TL;DRs; check CPU time and how it handles long `extracted_text` | Whether S4 is feasible, and how much chunking it needs |
| X-L3 | Measured peak memory against the fit formula, for 3 models at 8K and 32K | Whether the fit estimate can be trusted |
| X-L4 | Is the current Vectara leaderboard dataset public? | Whether the mini run in §5.2 is possible |

### 8.1 X-L0 results (2026-12-05): `qwen3.5:35b-a3b-q8_0` vs `qwen4:35b-a3b`

- **Setup:** `experiments/llm/xl0_bakeoff.py` and `xl0_summarize.py`.
  - 50 recent articles from 25 feeds (at most 3 per feed, fetched in the last 10 days, with at least 1,500 characters of extracted text or a 400-character summary); digests are not included.
  - Production prompts and profile, `num_ctx` 8,192, `max_output_tokens` 1,024, thinking off, calibration examples off.
  - Run with the LLM slot held for 14.5 minutes. Both models run on Ollama 0.40.21.
  - "Production" means the stored current enrichment, made by `qwen3.5` *with* calibration examples.

| Model | OK | Errors | Parse retries | p50 / p95 latency (s) | p50 prefill (s) | p50 gen tok/s | p50 / p95 completion tokens | TL;DR chars (mean) | Takeaways (mean) | Warm-up (s) |
|---|---|---|---|---|---|---|---|---|---|---|
| `qwen3.5:35b-a3b-q8_0` (re-run) | 50 | 0 | 0 | 7.9 / 11.6 | 1.5 | 50.5 | 307 / 408 | 310 | 4.5 | 28.6 |
| `qwen4:35b-a3b` | 50 | 0 | 0 | 8.2 / 12.8 | 1.7 | 53.8 | 341 / 461 | 288 | 4.7 | 30.5 |

| Tiers 1–5 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|
| Production (stored) | 10 | 15 | 6 | 17 | 2 |
| `qwen3.5` re-run | 14 | 11 | 6 | 19 | 0 |
| `qwen4` | 15 | 14 | 8 | 13 | 0 |

| Agreement | Exact | Within ±1 | Weighted κ |
|---|---|---|---|
| Production vs `qwen3.5` re-run (the noise floor, including the effect of calibration being off) | 0.84 | 1.00 | 0.95 |
| Production vs `qwen4` | 0.62 | 1.00 | 0.87 |
| `qwen3.5` re-run vs `qwen4` (the fair comparison) | 0.70 | 1.00 | 0.90 |

**Findings:**
1. **Validity and cost are equal.**
   - Both models had no errors and no parse retries.
   - Latency is about the same (`qwen4` is 4 % slower at p50 and generates about 7 % faster).
   - At 264 enrichments per day, either model uses about **35 GPU minutes per day**, so throughput is not a deciding factor on the 96 GiB tier.
2. **No verbosity problem in this task.** The verbosity flagged publicly doesn't show up with schema-constrained JSON and thinking off: completion tokens are +11 %, and TL;DRs are *shorter*.
3. **`qwen4` tiers about one item in three differently, always by one step, and mostly *down*.**
   - Tier 4 drops from 19 to 13. The items that move are security and industry news (both Krebs items, Nvidia chip tracking, the PyTorch KubeCon recap) and a kernel news brief.
   - Off-profile items stay at 1–2 with both models.
   - Whether the downgrade of *security* news is right is exactly what the owner's A/B (E-2) has to decide. Security is a high-priority interest in the profile.
4. **`qwen4` writes more concrete TL;DRs and rationales.** They have more numbers, names and specifics (for example the BVH memory 80 GB → 1.7 GB, and `VK_AMDX_…`). Its rationales also say *why not* more often. This is a quality signal for HHEM and the A/B, not a decision.
5. **Depth labels shift:** `qwen4` calls detailed vendor and technical announcements `deep-dive` where `qwen3.5` says `release-notes` (release-notes 9 → 1, deep-dive 5 → 13). This changes the depth filter, and is arguably more accurate for the ROCm and GPUOpen posts.
6. **Neither re-run gave tier 5.** Production's two tier-5 items (Karpathy, MolmoWeb 2) came out as 4 from both models. Calibration examples being off may explain this.
7. **Verdict from the objective checks:** `qwen4` is a **safe drop-in** (valid, fast, fits), but **not shown to be better**. The difference is in judgment and style, which needs the E-2 A/B and HHEM.
   - Side by side for reading: `experiments/llm/out/xl0_side_by_side.md` (git-ignored).
   - Digests were not covered by this run.

## 9. Open questions for the owner

Rounds 1–3 are answered (§2). The §10 requirements were approved on 2026-12-05. No questions are open.

## 10. Requirements (approved by the owner 2026-12-05, applied to `requirements.md` §4.10, §5 and §6)

These would become a new `requirements.md` §4.10 plus §5 and §6 entries. IDs: `FR-MOD-*` (catalog and settings, milestone `1k`) and `FR-EVAL-*` (evaluation, milestone `1l`).

### 10.1 Functional requirements, milestone `1k`: Model Catalog and Settings

- **`FR-MOD-01` Model catalog** (R1):
  - A checked-in catalog of chat models, generated from `~/source/2604` (`model_meta.json`, `model_tiers.tsv`) by a script, then curated by hand.
  - Each entry has:
    - its name and family;
    - weight size and KV cost per 1K tokens;
    - trained context;
    - supported runtimes and how to disable thinking;
    - status (`vetted`, `experimental` or `retired`, with a date);
    - the GPU tiers it is recommended for;
    - a link to its last evaluation report;
    - informational public links (§5.1). These are never used to make decisions.
  - The script fails loudly when an entry is missing size or KV data.
- **`FR-MOD-02` Discovery and fit:**
  - SmartRSS lists the chat models the runtime reports as installed. Catalog entries come first, and anything else is labelled `unvetted`.
  - For each model and context it shows an **estimated memory need** and compares it with the **GPU budget**. The estimate is weights plus KV at the context, plus co-resident models (the embedder, and the transcriber when it shares the GPU), plus headroom. The budget is `LLM_GPU_BUDGET_GIB`, or the detected value.
  - Each model shows as *fits*, *tight* or *does not fit*.
  - `smartrss llm models` prints the same list.
- **`FR-MOD-03` Model and context settings** (R4, Q-B):
  - **Level 1, environment (unchanged plus ceilings):**
    - runtime, base URL and API key;
    - the embedding model;
    - `LLM_GPU_BUDGET_GIB`;
    - `LLM_MAX_NUM_CTX` (replacing the hard-coded 65,536).
  - **Level 2, app settings** (a "Model" card in Settings plus `smartrss llm config get|set`; online-only edits):
    - `chat_model`: only models that are installed and do not fall in *does not fit*. *Tight* asks for confirmation.
    - `num_ctx`: one value, between 2,048 and the smallest of `LLM_MAX_NUM_CTX`, the model's trained context, the server's `n_ctx` (on llama.cpp) and the largest that fits.
  - **Precedence** (documented once): active prompt-config `model_override` → app setting → environment. The design may fold `model_override` into the app setting.
  - **Taking effect:** changes apply to new LLM jobs without a restart. Running jobs finish with the model they started with.
  - **Audit and rollback:** each change writes an audit row. "Revert to previous" is one action.
  - **Health and the card** show the effective model and context and where each comes from.
  - **No pulling or deleting** models through the API or UI.
- **`FR-MOD-04` Prompt budgets scaled to the context:** the article, research-excerpt and calibration budgets, and the digest batch size, scale with the effective `num_ctx`. The constants become floors. Behaviour at 8,192 is unchanged (a regression test pins it).
- **`FR-MOD-05` Optional re-enrichment after a change:** after a model change, Settings offers "re-enrich unread items" (all feeds or one feed, with a count and time estimate), reusing the `1g` re-enrichment path. It never happens automatically.
- **`FR-MOD-06` Presets for each GPU tier** (R2): the catalog names a recommended model and context for the 96, 32 and 16 GiB tiers. `make setup` and `smartrss llm models --suggest` propose the preset for the detected or configured budget.

### 10.2 Functional requirements, milestone `1l`: Model Evaluation

- **`FR-EVAL-01` Frozen bake-off dataset:**
  - `smartrss eval bakeoff-export` writes a portable dataset of recent items, stratified by feed, content kind and depth. Digests are included.
  - It needs no labels.
  - Every candidate is scored on the same frozen input.
  - By default each case uses the calibration examples production would use at that time (Q-G), so the comparison is like-for-like. `--calibration off` is an option.
- **`FR-EVAL-02` Objective bake-off** (`smartrss eval bakeoff --models a,b[,c]`):
  - It reuses the `1g` zero-mutation runner and the `LOCK_LLM_SLOT` rules: `--exclusive` runs, or yielding to production work.
  - It reports, for each model, the §6.1 metrics:
    - validity (including the digest ID contract and invented URLs);
    - behaviour, including tier agreement with the current model and a **self-consistency noise floor** from re-running the current model;
    - cost (latency, tokens per second, load time, peak memory, and **headroom against the measured daily volume**).
  - `eval compare` extends to bake-off reports.
- **`FR-EVAL-03` Faithfulness classifier:**
  - An opt-in compose profile (`eval`) runs HHEM-2.1-open on the CPU and scores TL;DR and takeaways against the source text.
  - Long sources are chunked. The model version is pinned and recorded in the report.
  - The production images and dependencies don't change.
- **`FR-EVAL-04` Blind A/B in the app:**
  - A trial names one candidate model and a daily shadow quota (default 10 items, configurable, default off).
  - Shadow enrichments are stored as non-current `item_enrichments` rows tagged with the trial. They are never shown in normal reading and never become current.
  - An online-only **Compare** view shows the current and candidate results in random order with the models hidden.
  - The owner votes A, B, "same" or "both bad", and can also pick the better tier.
  - Votes are stored, and the report shows the win rate with a 95 % interval.
  - A tier pick also records an ordinary feedback label, so the `1g` dataset grows.
- **`FR-EVAL-05` A larger model as judge:**
  - A pairwise judge (default `qwen3.5:122b`, configurable, 96 GiB tier only) scores faithfulness and usefulness against the source, in both orders, with a fixed versioned rubric.
  - It runs only in exclusive windows.
  - Its verdicts count toward a decision only after its agreement with HHEM and with the owner's A/B votes reaches the threshold (default κ ≥ 0.6).
- **`FR-EVAL-06` Decision record:**
  - Promoting a model to `vetted` or `recommended` for a tier follows §6.4.
  - The record lists the reports used (bake-off, HHEM, A/B, judge), and the catalog entry links to it.

### 10.3 Non-functional requirements

- **`NFR-SEC-06` Model choice boundary:**
  - The API can only select among models the runtime already has. It can't pull, delete or name arbitrary weights.
  - Model and context changes need an authenticated, paired device. They are audited and rejected when they break any level 1 ceiling.
- **`NFR-OPS-04` Evaluation must not starve production:**
  - Shadow enrichment counts against the LLM slot like normal work and stops when the pending queue is above a threshold.
  - Judge runs and `--exclusive` bake-offs log the pause at the start and at the end.

### 10.4 Milestone rows (§6)

| Milestone | Scope | Exit criteria (draft) |
|---|---|---|
| **`1k` Model Catalog and Settings** | `FR-MOD-01`–`06`, `NFR-SEC-06` | The catalog is generated from `2604` and passes its schema checks. Fit estimates are within 10 % of measured peak memory for 3 models (X-L3). Switching the model or context in Settings takes effect for the next job without a restart, and is audited and reversible. Budgets are unchanged at 8K and scale at 32K. Presets exist for the 96, 32 and 16 GiB tiers. |
| **`1l` Model Evaluation** | `FR-EVAL-01`–`06`, `NFR-OPS-04` | Bake-off reports reproduce within noise on a re-run. The HHEM profile scores a 50-item sample. Blind A/B collects votes, and its win-rate interval is correct on fixtures. The judge's agreement gate is enforced. The first decision record (current model vs `qwen4`) is written. |
