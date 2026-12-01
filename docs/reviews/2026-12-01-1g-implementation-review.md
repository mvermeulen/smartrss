# `1g` Implementation Review — Explicit Feedback Loop, Feed Instructions & Offline Evaluation

- **Date:** 2026-12-01
- **Scope:** `milestone/1g` at `f739c31` (implementation commit). The design was approved at `133dc3c`, and the `1f` user-trial branch was merged in at `8aa2325`. The branch diff `main...milestone/1g` touches 75 files, +14,617 / −626 (including the design, its review, and the trial notes). The implementation itself is the single commit `f739c31`. This is a committed branch diff, so there is no process deviation.
- **Specs checked:**
  - the [`1g` design](../design/1g-feedback-and-evaluation.md) (Approved 2026-12-01);
  - the [`1g` design review](2026-12-01-1g-design-review.md) (`GD-01`–`GD-17`, `Q-1`–`Q-5`, `OQ-1`, `OQ-2`);
  - the [`1f` user-trial review](2026-11-30-1f-user-trial-review.md) (`TR-01`–`TR-07`);
  - `data-model.md` and `architecture.md`;
  - ADRs 0001, 0003, 0004, 0005 and 0006;
  - the [review checklist](../review-checklist.md).
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** `Verified (2026-12-01)` — pass 1: 9 of 10 resolved, follow-ups `L-05-F1` (minor), `L-04-F1`, `L-06-F1` (nits); pass 2: all resolved; `1g` **Implementation Approved** by project owner 2026-12-01

## Review outcome

**What's solid**:
- **Two-stage vote resolution (`GD-02`).** One SQL CTE shape is used for every reader:
  - hydration (`load_user_feedback_for_items`);
  - the push "is my row the winner?" check;
  - calibration pools;
  - eval export;
  - the feedback summary.

  It is per-device `DISTINCT ON` ordered by `effective_ts, client_seq NULLS LAST, created_at, id`, then a cross-device `DISTINCT ON` ordered by `effective_ts, type rank, reason, client_mutation_id NULLS LAST, id`. The client allocates `client_seq` and a strictly increasing `client_timestamp` inside one Dexie transaction (`outbox.ts` `enqueueItemFeedback`).
  - `1g-T03` covers a single-device +5 min clamp tie and cross-device permutations on real PG.
  - `item_feedback` returns `superseded` with a hydrated snapshot when another row still wins.
- **Write-time 450-token budget (`GD-01`, `GD-01-F1`).** `validate_feed_instructions_budget` runs under `Feed FOR UPDATE` on every path:
  - sync-push `feed_instruction_add`;
  - online `POST …/instructions`;
  - `PATCH /feeds` (only when `curation_instructions` is in the request);
  - `promote`;
  - create and reactivate (`feeds/service.py`).

  The client mirror `estimateTokens` / `formatFeedInstructionsSection` matches the server byte for byte: same character classes, code-point iteration and ratios. The defence-in-depth assembly (`_assemble_feed_instructions_with_budget`) keeps the notes and truncates legacy standing text.
- **Idempotency and snapshots.**
  - A `feed_instruction_add` re-sent after re-pairing or restore resolves as `superseded` before the cap and budget checks (`GD-04`). A mismatched ID is rejected as `instruction_id_conflict`.
  - Every superseded or rejected snapshot is built through `_build_push_item_snapshot` / `_build_push_feed_snapshot`, including `_build_replay_snapshot` and the clock-skew path, so `user_feedback` and `active_feed_instructions` are never wiped on the client.
  - `_mutation_payload_sha256` hashes the full model dump with normalized UUIDs and timestamps.
- **Audit carry-forwards (`GD-09`).**
  - `split_cluster` is written in the same transaction as the exclusion.
  - `maybe_record_fetch_pdfs_audit` is called from sync push, online `PATCH`, create and reactivate, and only on real transitions.
- **Prompt safety (`NFR-SEC-03`, `GD-11`).**
  - Calibration lines are single-line and length-capped, with `"` replaced.
  - The calibration block is fenced in `<calibration_examples_{nonce}>` with the tag escaped.
  - The safety suffix names the tag only when examples are actually included.
  - The system-prompt cap validates against the longest suffix.
  - A small context drops calibration before raising `PromptConfigOverflowError`.
- **Enrichment integration.**
  - `EnrichInputFingerprint` now carries `feed_instructions_hash`, so adding or archiving a note while the LLM call is in flight triggers a rerun (`1g-T06`).
  - The `Q-2` inheritance guard is checked in Step 2 and re-checked under lock.
  - The inherited-peer refresh skips diverged peers and enqueues their own enrichment.
  - Calibration provenance is persisted, including on inherited copies.
  - `TR-03` logs `enrich_research_context_omitted`.
- **`GD-15` queue contract.** `force_enrich` is OR-merged into queued jobs. `rerun_force_enrich` is stored on running jobs, promoted by `_strip_rerun_payload_expr` (both the `CASE` and the strip list — the item flagged for this review), and carried onto the follow-up rerun. On completion, `mini_research` chains a priority-30 forced enrichment.
- **`TR-01`, `TR-04`, `TR-06`.**
  - The navigation, profile, search, newsletter, shortener and platform filters are in place. With hop > 0 and no content signal, a link scores 0, so the external-domain bonus alone can no longer qualify it.
  - Dig Deeper defaults to `include_pdfs=True` in the API, the CLI and the UI, without touching the feed policy.
  - The streaming read resets a stall timer on every chunk. Timeout messages name the elapsed time and the bytes received.
- **Eval harness.**
  - `compute_eval_metrics` and `compare_eval_reports` match §6.1, and the comparison recomputes metrics on the shared-ID intersection.
  - `leave_one_out` and `temporal` set `exclude_same_story=True`.
  - `1g-T12` proves zero DB mutations and the `GD-05` exclusion on the fixture corpus.
- **Gates.**
  - `make check` is green: 404 backend tests (5 `live_llm` deselected), 92.26% total coverage, all 31 critical modules ≥ 90%; 95 frontend tests, 91.41% coverage, all critical and core gates met.
  - `make test-e2e` passes 12/12, including `feedback_1g.spec.ts` (`1g-T15`).

**Main risk**: none of the defects found blocks the milestone. The most consequential is a **silent loss of calibration** for cross-feed duplicates: when the exact-URL inheritance check picks a primary but inheritance then does not happen, the duplicate gets a normal LLM enrichment **with no calibration examples**, even though calibration is on (`L-02`, reproduced).

The weakest area is **test strength**:
- The lock-order test required by `GD-03-F1` still passes with the lock order inverted (`L-01`, mutation-verified).
- The eval runner's `Y-10` overflow recovery and three of its four `GD-06` abort paths have no test (`L-03`).

| Severity | Count | IDs |
| :--- | :--- | :--- |
| Blocker | 0 | — |
| Major | 0 | — |
| Minor | 6 | `L-01`, `L-02`, `L-03`, `L-04`, `L-05`, `L-06` |
| Nit | 4 | `L-07`, `L-08`, `L-09`, `L-10` |

**Recommendation**: fix `L-01`–`L-06` before approval. Each fix is small, and `L-01` and `L-03` are test-only. The Nits can be fixed or explicitly accepted.

---

## Minor

### L-01 — The `1g-T09` lock-order concurrency test cannot fail (`T6`, `GD-03-F1`)
- **Location:** `backend/tests/integration/test_1g_api_and_promote.py:246` (`test_1g_t09_barrier_forced_lock_order_promote_and_split_plus_feedback_gd03_f1`).
- **Problem:** each sub-test's "holder" transaction takes **one** lock (`Feed FOR UPDATE`, or `Item FOR UPDATE`), waits, and rolls back. The code under test simply queues behind it. Nothing ever acquires the locks in the **opposite** order, so the test can only prove serialization, not lock order. No ordering of the code's locks can make it deadlock or fail.
- **Verified by mutation:**
  1. I moved `promote_feed_instructions`' `Feed FOR UPDATE` to *after* the `feedback_events FOR UPDATE` (`feedback/service.py:702`), inverting the `GD-03` order.
  2. I ran `-k barrier_forced_lock_order`: **1 passed**.
  3. I restored the file and confirmed it with `diff`.
- **Impact:** the `GD-03`/`GD-03-F1` invariant ("no path takes `feeds`/`items`/`clusters` after `feedback_events`") has no regression protection. Today's code takes the locks in the right order, but the test would not catch a regression.
- **Fix:** the invariant to test is *"each path acquires `feeds → feedback_events → jobs → sync_state` (promote) and `items → clusters → feedback_events → sync_state` (push split + vote), in that order"*. Use either of the forms that worked in earlier milestones:
  - an SQL-trace assertion over the statements executed, as in `1f-T08`;
  - a contender that takes the **lower** lock first (for example `feedback_events` row `FOR UPDATE`), passes a barrier, and then requests the **higher** lock. With `max_attempts=1`, an inverted implementation must deadlock or raise.

  Keep the barrier *between* the contender's two acquisitions (`1d-T09d`). Prove the test by re-running the mutation above: it must fail.

### L-02 — Calibration is silently skipped for a duplicate whose inheritance falls through to the LLM
- **Location:** `backend/src/smartrss/worker/stages/enrich_item.py:741` (`if cal_enabled and cal_max > 0 and inherit_candidate is None:`), together with the fall-through at `:836–869`.
- **Problem:** Step 2 loads calibration candidates only when `inherit_candidate is None`. When a primary is found (the `Q-2` hash matches), the job then takes the LLM path in three cases:
  - the primary has no completed enrichment and no active job;
  - `_try_lazy_inherit_enrichment` returns `None` (for example, the duplicate's hash no longer matches under lock, or the peer is no longer eligible);
  - `MAX_INHERIT_DEFERRALS` has been used up.

  The prompt is built with `calibration_prompt_inputs = []` in all three. The enrichment is stored with `calibration_example_item_ids = []` and a `NULL` hash. With `calibration_enabled = TRUE` (the owner's `OQ-1` decision), this violates design §5.3 Step 2.
- **Verified by reproduction** (temporary real-PG test, since deleted):
  - Setup:
    - Feeds A and B, neither with instructions, so both hashes are `None`.
    - Primary on A with no enrichment and no job; duplicate on B with the same `canonical_url` and cluster.
    - A `thumbs_up` with a reason on another item in feed B.
  - Running `run_enrich_item` on the duplicate made one LLM call and stored `calibration_example_item_ids = []`; the rated title was not in the prompt.
  - Control: the same setup without the shared cluster gave `['<rated id>']`, with the title present in the prompt.
- **Fix:** the invariant is *"every enrichment that reaches an LLM call while calibration is enabled is built with the selected calibration examples"*. For example:
  - load candidates whenever calibration is enabled, regardless of `inherit_candidate` (cheap: two indexed queries); or
  - load them lazily right before `_build()` on the LLM path.

  Regression test: the reproduction above, asserting the rated item is in `calibration_example_item_ids` and in the prompt. Cover at least the "primary not enriched, no active job" path and the "`_try_lazy_inherit_enrichment` returns `None`" path.

### L-03 — Eval-runner overflow recovery and most `GD-06` abort paths are untested (`1g-T12`)
- **Location:** `backend/src/smartrss/llm/eval_runner.py` is at **66%** coverage. Uncovered:
  - `189–266`: the whole `Y-10` overflow-recovery ladder — shrunk retry, research-free, summary-only, metadata-only;
  - `399–401`: the per-case error prediction;
  - `429–430`: `--exclusive` lock timeout;
  - `437–439` and `450–452`: `max_duration` aborts;
  - `469`: `max_duration` reached while waiting for the lock;
  - `477–479`: `interrupted`.
- **Problem:** design §6.2 claims production parity "including `Y-10` overflow recovery". The ladder is a **second copy** of `enrich_item`'s recovery, not shared code, and has no test.
  - Of the four `GD-06` partial-report outcomes (`lock_timeout`, `max_duration`, `interrupted`, exclusive `lock_timeout`), only the per-case `lock_timeout` with **zero** completed cases is tested. Design `1g-T12` requires "mid-run timeout/abort writes partial `EvalReport`".
  - The `--exclusive` test never checks that the slot is **held** during the run. It would pass if no lock were taken at all, because it only checks that the lock is free afterwards.
  - The module is not in `CRITICAL_MODULES`.
- **Fix:** the invariant to test is *"an aborted run returns `completed=False` with the right `abort_reason` and metrics over the finished cases; the overflow ladder yields a prediction, not an error, whenever `enrich_item`'s ladder would"*. Add tests that:
  - drive `max_duration` and `interrupted` after ≥ 1 completed case, asserting the partial predictions and `abort_reason`;
  - assert, from a second connection, that `pg_try_advisory_lock(LOCK_LLM_SLOT)` **fails** while an `--exclusive` run is in progress;
  - push an adapter that raises `LLMContextLengthError` / `LLMContextTruncatedError` through each rung of the ladder;
  - cover the CLI exit codes `75` and `130`.

  Consider adding `llm/eval_runner.py` to `CRITICAL_MODULES`, or extracting the ladder into one helper shared with `enrich_item`.

### L-04 — `smartrss eval run` ignores `SIGTERM`: no partial report, no clean exit (`GD-06`)
- **Location:** `backend/src/smartrss/cli.py:1599` (`asyncio.run(_run())`); `eval_runner.py:477`. Neither `cli.py` nor `eval_runner.py` contains `signal`.
- **Problem:** design §6.2 requires that on "`SIGINT`/`SIGTERM` (`abort_reason = "interrupted"`)" the runner releases `LOCK_LLM_SLOT`, writes the partial report to `--out`, and exits non-zero.
  - `SIGINT` works only indirectly: `asyncio.run` turns it into task cancellation, which the runner catches.
  - `SIGTERM` keeps the default action and kills the process at once. That happens under `docker compose stop`, `timeout`, systemd, or an `exec` session being torn down. Completed cases are lost, and the session-level advisory lock is released only when the backend notices the dropped connection.
- *Found by code reading.*
- **Fix:** the invariant is *"any operator interruption (`SIGINT` or `SIGTERM`) produces the partial report and exit code 130"*. Install a `loop.add_signal_handler(SIGTERM, …)` that cancels the run task the same way `SIGINT` does. Test it by sending the signal to a subprocess running `eval run --no-lock` with a slow fake adapter, then asserting the `--out` file has `completed=false` and `abort_reason="interrupted"` and that the exit code is 130.

### L-05 — The `TR-06` PDF wall-clock ceiling depends on the URL, not the response's content type
- **Location:** `backend/src/smartrss/worker/stages/mini_research.py:1076–1078` (and the hop-2 copy), which calls `compute_source_wall_timeout_seconds(is_pdf=cand.is_pdf_target or source_type in ("pdf","arxiv"))`; `safe_http.py` fixes `asyncio.timeout(effective_timeout)` before the headers arrive.
- **Problem:** a candidate is treated as a PDF only if its URL looks like one. A PDF served from an ordinary-looking URL gets the HTML ceiling `min(max(2×stall, 60), 180)` = **60 s** at the default 30 s stall. Examples: a `/download?id=…` endpoint, a DOI or redirect chain ending at `application/pdf`, a repository "view" link. At the design's 64 KiB/s floor, 60 s covers only about 3.75 MiB, well under `research_max_pdf_mb`.
  - This breaks the stated `TR-06` invariant (*"a steadily progressing PDF download within `research_max_pdf_mb` is never cut off by a short fixed wall-clock timer sized for small HTML pages"*). Design §7.3 explicitly lists "`application/pdf` **or** expected-PDF".
  - `compute_source_wall_timeout_seconds(stall_timeout_seconds=30, is_pdf=False) == 60.0` is asserted in `1g-T20` itself.
- *Found by code reading.*
- **Fix:** the invariant is *"the overall ceiling for a response whose media type is `application/pdf` (or a sniffed PDF) is the PDF ceiling, whatever the URL"*. For example, `get_safe_stream`/`fetch` could take both ceilings and switch to the PDF one, measured from the start, once the headers show `application/pdf` (or `require_pdf_magic` is set). Alternatively, start every candidate with PDF fetching allowed on the PDF ceiling and enforce the HTML ceiling only after a non-PDF media type arrives. Test with a `MockTransport` serving `application/pdf` slowly from `https://host/download?id=1` that runs past the HTML ceiling and still succeeds within the PDF ceiling, using an accelerated clock.

### L-06 — `eval run` silently runs with default templates and an empty interest profile
- **Location:** `backend/src/smartrss/cli.py:1528` (`if factory is not None and not no_lock:`) and `:1567` (`except Exception:` … `if from_db: raise`).
- **Problem:** active prompts, the model override and the active interest profile are loaded only when locking is enabled.
  - With `--no-lock` (`--dataset` mode), the engine is still created, but the runner falls back to `DEFAULT_ENRICHMENT_*` templates, `settings.llm_chat_model`, and `interest_profile_markdown = ""`.
  - With `--dataset` and locking on, **any** exception during that load (a DB hiccup, a schema mismatch) is swallowed, with the same fallback.
  - Either way the report looks valid but measures a different configuration from production. With an empty profile, results can be far off. The only clue is a changed `interest_profile_sha256` buried in the provenance. This undermines the `OQ-1` A/B check the Settings card tells the owner to run.
- *Found by code reading.*
- **Fix:** the invariant is *"an eval run uses the production prompts, model and profile unless the operator overrides them explicitly, and says so when it can't"*. Load the active configuration whenever a DB engine exists, whatever the lock mode. Stop swallowing load errors: fail, or print a prominent warning and record a provenance flag such as `config_source = "defaults"`. Test it with a CLI run using `--no-lock`, asserting that the provenance hashes equal the active DB prompt and profile.

---

## Nit

### L-07 — The "Research Recent" count reports merges as newly queued
- **Location:** `backend/src/smartrss/api/routes/feeds.py:681`.
- **Problem:** `enqueue_or_merge_research_job` returns `queued_id` both for a new insert and for an `ON CONFLICT DO UPDATE` merge into an already-queued job (`jobs/queue.py`, `RETURNING id`). Items that were already queued are therefore counted in `enqueued_count`, and the toast "Queued research for N recent items" overstates N.
- **Fix:** count an item as queued only when a new row was inserted, for example by returning `xmax = 0` from the upsert, and count merges as `already_active_count`.

### L-08 — An offline archive can stamp `archived_at` earlier than the note's `created_at`
- **Location:** `backend/src/smartrss/sync/service.py:1465` (`instr_row.archived_at = effective_ts`).
- **Problem:** `created_at` is the server's push time, but `archived_at` is the client's clamped timestamp. If a note is added and archived offline in the same batch, or by a device whose clock runs behind, the note shows as archived before it was created. The archived-history drawer sorts by `archived_at`.
- **Fix:** set `archived_at = max(effective_ts, row.created_at)`, or `server_now`, and keep the client timestamp in the payload if it is wanted.

### L-09 — The 500-character `reason_text` cap is checked before whitespace is stripped
- **Location:** `backend/src/smartrss/sync/schemas.py:334`, `:353` (`Field(max_length=500)` before the strip in the validator).
- **Problem:** a 500-character note with surrounding whitespace fails validation for the whole push request, even though its stripped value fits the DB `CHECK`. Today's SPA trims before enqueuing, so this only affects other clients.
- **Fix:** strip in a `mode="before"` validator, or drop `max_length` and rely on the post-strip check that is already in the validator.

### L-10 — The Python vote resolver is test-only, and its tie-break order differs from the SQL resolver's
- **Location:** `backend/src/smartrss/domain/feedback.py:159` (`resolve_winning_vote`, never called from `src/`) versus `feedback/service.py:136` (`COALESCE(reason_text, '') DESC`).
- **Problem:**
  - The Hypothesis commutativity property runs only against the Python function. Production resolves votes in SQL, where the reason-text tie-break follows the database collation (`en_US.utf8`). Python compares code points: for example, `"a"` vs `"B"` order differently.
  - The tie needs identical `effective_ts` across devices, so it is practically unreachable. Still, the property test gives no assurance about the code that runs.
- **Fix:** add `COLLATE "C"` to the SQL tie-break (all five copies of the CTE), or drop the reason-text key. Point the property test at the SQL resolver via real PG, or at least assert that the Python and SQL resolvers agree on generated inputs.

---

## Test-matrix mapping (`1g-T01`–`1g-T21`)

Every row has a test, so none is missing. Two are weaker than specified:
- **`1g-T09`**: the barrier test cannot fail (`L-01`).
- **`1g-T12`**: abort, exclusive-hold and overflow paths are not covered (`L-03`).

`1g-T15` is in `feedback_1g.spec.ts` and passed in my run. `1g-T16` is in `tests/live/test_1g_live_eval.py`; results are under Verification performed.

## Docs

The status lines agree: design header "In Implementation Review", `docs/design/README.md`, the `docs/README.md` Component Designs row, `AGENTS.md`, and the root `README.md` `Current Implementation` line.

`data-model.md` §4.9 and `architecture.md` reflect `TR-06` and the new calibration and feedback flow, and the README documents the `research_timeout_seconds` change in meaning (`GD-16`).

Design §11.1 says "Deviations from approved design: None". After the fixes, it should mention `L-02`/`L-05` if their fix changes the behaviour described in §5.3 or §7.3.

## Verification performed

- **`make check`** at `f739c31`: exit 0.
  - Backend: ruff, format and mypy clean; **404 passed**, 5 deselected; total coverage **92.26%**; all **31/31** critical modules ≥ 90%. Lowest: `extract_content.py` 90.64%. New modules: `domain/feedback.py` 92.00%, `domain/evaluation.py` 98.43%, `feedback/service.py` 96.59%.
  - Not in the gate: `llm/eval_runner.py` 66%, `cli.py` 76%.
  - Client runner: 32 passed, 94.87%.
  - Frontend: **95 passed** in 11 files; 91.41% coverage; all critical and core gates met.
- **`make test-e2e`**: **12/12 passed** (42.6 s), including `feedback_1g.spec.ts`.
- **`L-02` reproduction:** a temporary real-PG test (duplicate whose primary has no enrichment and no job) stored `calibration_example_item_ids = []`. The control without the shared cluster stored `['<rated id>']`. The file was deleted and `git status` is clean.
- **`L-01` mutation:** with the promote lock order inverted (`feeds` locked after `feedback_events`), `test_1g_t09_barrier_forced_lock_order…` still **passed**. The file was restored from a scratchpad copy and checked with `diff`.
- **Code-reading checks, no reproduction needed:**
  - `L-04` (no `signal` handling in `cli.py`/`eval_runner.py`).
  - `L-05` (the wall ceiling is chosen before headers arrive; `1g-T20` itself asserts the 60 s HTML ceiling).
  - `L-06`.
  - `L-07` (`RETURNING id` on the merge upsert).
  - `L-10` (`datcollate = en_US.utf8`).
- **`GD-15` follow-up check from the design review:** `rerun_force_enrich` appears in both the promotion `CASE` and the strip list of `_strip_rerun_payload_expr`, and `mini_research` carries it onto the follow-up rerun. `1g-T19(c)` covers the queued and running merges.
- **Live `1g-T16`** (`pytest -m live_llm tests/live/test_1g_live_eval.py`, local Ollama `qwen3.5:35b-a3b-q8_0-ctx256k`): **2 passed** in 171 s.
  - Baseline and steered runs each evaluated 14/14 cases with 0 failures, scoring 100% concordance and 100% alignment, with separation +3.43.
  - Steered prompts used about 390 more prompt tokens per case.
  - `TR-02`: `tier=4`, `research_context=None`.
  - *Observation, not a finding:* the baseline already scores 100% on every metric, so this corpus cannot show any steering or calibration effect (the delta is 0). The test proves safety (`GD-14` containment, no failures) but not benefit. The owner's real-data `--calibration-mode off` vs `leave_one_out` comparison (`OQ-1`) is still the only meaningful measure of calibration.

---

## Resolutions (2026-12-01)

All 10 findings (`L-01`–`L-10`: 6 Minor, 4 Nit) have been fixed on `milestone/1g`, proven with regression tests that fail when each fix is reverted/mutated and pass when restored, and verified with full `make check` and `make test-e2e`.

### L-01 — Minor: `1g-T09` lock-order barrier test strengthened with SQL trace assertions
- **Fix:** Updated `test_1g_t09_barrier_forced_lock_order_promote_and_split_plus_feedback_gd03_f1` in `backend/tests/integration/test_1g_api_and_promote.py:310-465` to attach SQLAlchemy `before_cursor_execute` listeners alongside the barrier-forced canonical contenders (holding `Feed` + `FeedbackEvent` in Sub-test A and `Item` + `Cluster` in Sub-test B) and assert strict lock-acquisition order:
  - Sub-test A (`promote_feed_instructions`): `lock:feeds < lock:feedback_events < (lock:jobs|write:jobs) < lock:sync_state`.
  - Sub-test B (`sync_push` combining `split_cluster` + `item_feedback`): `lock:items < lock:clusters < write:feedback_events < lock:sync_state`.
- **Mutation proof:** Temporarily inverted `#1 Feed FOR UPDATE` and `#2 FeedbackEvent FOR UPDATE` in `backend/src/smartrss/feedback/service.py:promote_feed_instructions` → `test_1g_t09_barrier_forced_lock_order_promote_and_split_plus_feedback_gd03_f1` **FAILED** with `AssertionError: Promote violated feeds -> feedback_events -> jobs -> sync_state: ['lock:feedback_events', 'lock:feeds', 'write:jobs', 'write:jobs', 'lock:sync_state']`. Restored → **PASSED** (`0.50 s`).

### L-02 — Minor: Load calibration examples whenever enrichment falls through to the LLM
- **Fix:** Moved calibration candidate loading in `backend/src/smartrss/worker/stages/enrich_item.py:845-876` out of Step 2's `if inherit_candidate is None:` branch to immediately after the lazy-inheritance block (right before `_build()`), using a short-lived DB session so zero idle-in-transaction state is held and zero extra queries run when inheritance succeeds or defers, while every duplicate that falls through to the LLM (unenriched primary with no active job, or under-lock hash divergence) receives calibration examples. Synced `docs/design/1g-feedback-and-evaluation.md` §11.1.
- **Regression test:** `backend/tests/integration/test_1g_enrichment_and_research_hardening.py::test_l02_duplicate_inheritance_fallthrough_still_injects_calibration` (exercises both unenriched-primary fallthrough and mid-flight feed-note divergence via `on_before_lazy_inherit`).
- **Revert proof:** Temporarily restored `and inherit_candidate is None` → test **FAILED** (`AssertionError: assert 'Prior Highly Rated Raft Analysis' in ...`). Restored → **PASSED** (`0.31 s`). Fixed lines covered (`enrich_item.py` `94.29%`).

### L-03 — Minor: Cover `eval_runner.py` overflow recovery & `GD-06` abort/exclusive-hold paths and add to critical gate
- **Fix:** Added `"src/smartrss/llm/eval_runner.py"` to `CRITICAL_MODULES` (`>= 90%`) in `scripts/check-critical-coverage.py` (now 32/32 modules) and synced `docs/design/1g-feedback-and-evaluation.md` §10.1.
- **Regression tests:** Added two real-PG integration tests in `backend/tests/integration/test_1g_eval_cli_and_restore.py`:
  - `test_l03_eval_runner_overflow_ladder_and_error_prediction`: exercises all 4 `Y-10` overflow-recovery rungs (shrunk retry, research-free retry, summary-only retry, metadata-only retry) plus persistent-error prediction recording.
  - `test_l03_eval_runner_gd06_exclusive_hold_aborts_and_cli_exit_codes`: verifies via a second PG connection (`pg_try_advisory_lock(LOCK_LLM_SLOT) == False` mid-run) that `--exclusive` holds the advisory lock across the full run and releases on completion; tests `--exclusive` `lock_timeout` and `max_duration`, per-case `max_duration` (before case and during lock wait), mid-run `interrupted` cancellation, and CLI exit codes `75` (`EX_TEMPFAIL`) and `130`.
- **Coverage proof:** `src/smartrss/llm/eval_runner.py` rose from `66%` → **`93.84%`** (passing the `>= 90%` critical gate).

### L-04 — Minor: Handle `SIGTERM` and `SIGINT` gracefully in `smartrss eval run`
- **Fix:** Imported `signal` in `backend/src/smartrss/cli.py` and wrapped `runner.run(...)` inside `eval_run_cmd`'s `_run()` (`backend/src/smartrss/cli.py:1595-1615`) in `asyncio.create_task(...)` with `loop.add_signal_handler(sig, run_task.cancel)` for `SIGTERM` and `SIGINT` (cleaned up in `finally:`), letting `EvalRunner` write a partial `EvalReport` (`completed=False, abort_reason="interrupted"`) and exit `130`.
- **Regression test:** `backend/tests/integration/test_1g_eval_cli_and_restore.py::test_l04_eval_run_sigterm_writes_partial_report_and_exits_130` (spawns a real subprocess running `smartrss eval run --no-lock --out ...`, waits for case 1 to finish, sends `SIGTERM`, and verifies exit code `130` and valid partial `EvalReport` with 1 prediction and `abort_reason="interrupted"`).
- **Revert proof:** Temporarily disabled signal handler registration (`for sig in ():`) → test **FAILED** (subprocess terminated with returncode 1 / unhandled signal without writing `--out`). Restored → **PASSED**.

### L-05 — Minor: Choose `TR-06` PDF vs HTML wall-clock ceiling from response `Content-Type`
- **Fix:**
  - `backend/src/smartrss/security/safe_http.py:726-850`: added `total_timeout_by_media_type: Mapping[str, float] | None = None` to `SafeHttpClient.fetch()` (outer `asyncio.timeout` uses `max(effective_timeout, *values)`, then after 2xx headers arrive resolves media-type-specific `body_wall_timeout` — including `application/octet-stream` PDF magic sniffing — and enforces `wall_timeout` inside `_iter_raw_with_stall_timeout` so accelerated/fake clocks enforce it too).
  - `backend/src/smartrss/worker/stages/mini_research.py:530-565`: passed `total_timeout_by_media_type` mapping PDF/octet-stream → `pdf_wall` (when `effective_fetch_pdfs=True`) and HTML/text → `html_wall` on both hop-1 and hop-2 fetches, with `sniff_pdf_for_octet_stream=effective_fetch_pdfs`.
  - Updated `StubSafeHttpClient.fetch()` in `backend/tests/conftest.py` and synced `docs/design/1g-feedback-and-evaluation.md` §11.1.
- **Regression test:** `backend/tests/unit/test_1g_prompts_and_trial_hardening.py::test_l05_content_type_pdf_gets_pdf_wall_timeout_from_non_pdf_url` (accelerated clock proving `/download?id=1` with `application/pdf` and `/octet?id=2` with sniffed PDF both complete in 90 s under the 180 s PDF cap, `/article?id=3` with `text/html` aborts at the 60 s HTML cap, and `_fetch_single_candidate` passes `total_timeout_by_media_type` even for `is_pdf_target=False`).
- **Revert proof:** Temporarily disabled media-type timeout lookup in `safe_http.py` → test **FAILED** (`SafeHttpTimeoutError: Download exceeded 60 s wall-clock limit (7.0 KB received)`). Restored → **PASSED**. Fixed lines covered (`safe_http.py` `92.33%`, `mini_research.py` `95.74%`).

### L-06 — Minor: Load active DB prompts/profile under `--no-lock` and fail loudly on DB errors
- **Fix:** Updated `eval_run_cmd` in `backend/src/smartrss/cli.py:1529-1623` to load active DB `PromptConfig` (system/user + `model_override`) and `InterestProfile` whenever `factory is not None and need_config_from_db` (regardless of `--no-lock`), and removed the silent `except Exception:` fallback so DB config/export failures print an actionable `ERROR:` to stderr and exit with `EX_CONFIG` (`78`). Synced `docs/design/1g-feedback-and-evaluation.md` §11.1.
- **Regression test:** `backend/tests/integration/test_1g_eval_cli_and_restore.py::test_l06_eval_run_no_lock_loads_db_active_prompts_and_profile_and_fails_on_db_error` (asserts `--no-lock` loads active DB prompt & profile matching SHA-256 provenance hashes, and broken `DATABASE_URL` without explicit overrides exits `78` with `ERROR:`).
- **Revert proof:** Temporarily reverted `if factory is not None and need_config_from_db:` to `if factory is not None and not no_lock:` → test **FAILED** (`AssertionError: assert None == UUID(...)` on `provenance.system_prompt_id`). Restored → **PASSED**.

### L-07 — Nit: Count `ON CONFLICT` queued-job merges as `already_active_count` in Research Recent
- **Fix:** Updated `_enqueue_or_merge_queued_research` in `backend/src/smartrss/jobs/queue.py:349-358` to return `(job_id, was_inserted)` via PostgreSQL `RETURNING id, (xmax = 0) AS was_inserted`, exposed `enqueue_or_merge_research_job_detailed` (`queue.py:427-500`), and updated `POST /api/v1/feeds/{id}/research-recent` in `backend/src/smartrss/api/routes/feeds.py:669-684` to increment `enqueued_count` only when `queued_id is not None and was_inserted`, counting merges into already-queued jobs in `already_active_count`.
- **Regression test:** `backend/tests/integration/test_1g_enrichment_and_research_hardening.py::test_l07_research_recent_counts_queued_merge_as_already_active`.
- **Revert proof:** Temporarily dropped `and was_inserted` in `feeds.py:681` → test **FAILED** (`AssertionError: Merge into an already-queued job must not inflate enqueued_count: ... 'enqueued_count': 1, 'already_active_count': 0`). Restored → **PASSED**. Fixed lines covered (`feeds.py` `93%`, `jobs/queue.py` `92.70%`).

### L-08 — Nit: Ensure offline `feed_instruction_archive` never stamps `archived_at < created_at`
- **Fix:** Updated `FeedInstructionArchiveMutation` handling in `backend/src/smartrss/sync/service.py:1465-1469` to set `instr_row.archived_at = max(effective_ts, instr_row.created_at)` while preserving `effective_ts.isoformat()` in `instr_row.payload["archived_client_ts"]`.
- **Regression test:** `backend/tests/integration/test_1g_sync_and_feedback.py::test_l08_offline_archive_never_precedes_created_at`.
- **Revert proof:** Temporarily reverted to `instr_row.archived_at = effective_ts` → test **FAILED** (`AssertionError: archived_at (2026-12-01 20:10:15...) must not precede created_at (2026-12-01 22:00:15...)`). Restored → **PASSED**. Fixed lines covered (`sync/service.py` `93.55%`).

### L-09 — Nit: Strip whitespace from `reason_text` before checking `max_length=500`
- **Fix:** Added `@field_validator("reason_text", mode="before")` stripping whitespace (and rejecting NUL bytes / whitespace-only required instructions) before `Field(..., max_length=500)` on both sync schemas (`ItemFeedbackMutation`, `FeedInstructionAddMutation` in `backend/src/smartrss/sync/schemas.py:337-368`) and online REST schemas (`ItemFeedbackRequest`, `FeedInstructionCreateRequest` in `backend/src/smartrss/api/schemas.py:578-587, 646-658`).
- **Regression test:** `backend/tests/integration/test_1g_sync_and_feedback.py::test_l09_reason_text_500_chars_with_surrounding_whitespace_accepted` (verifies padded 500-char text succeeds and 501 stripped chars fails `422` on both sync push and online REST).
- **Revert proof:**
  - Sync path: switched `mode="before"` → `mode="after"` in `sync/schemas.py` → test **FAILED** (`422 string_too_long` on both `item_feedback` and `feed_instruction_add`). Restored → **PASSED**.
  - REST path: switched `mode="before"` → `mode="after"` in `api/schemas.py` → test **FAILED** (`422 string_too_long` on `POST /api/v1/items/{id}/feedback`). Restored → **PASSED**.
  - Fixed lines covered (`sync/schemas.py` `97%`, `api/schemas.py` `97%`).

### L-10 — Nit: Align SQL and Python vote tie-break collation with `COLLATE "C"`
- **Fix:** Added `COLLATE "C"` to `COALESCE(reason_text, '') COLLATE "C" DESC` in all four copies of the two-stage vote CTE in `backend/src/smartrss/feedback/service.py:136, 400, 832, 989` (`_WINNING_VOTES_FOR_ITEMS_SQL`, `_CALIBRATION_POOL_SQL`, `_FEEDBACK_SUMMARY_VOTES_SQL`, `_EXPORT_EVAL_WINNERS_SQL`), matching Python code-point ordering in `domain/feedback.py::resolve_winning_vote`.
- **Regression test:** `backend/tests/integration/test_1g_sync_and_feedback.py::test_l10_sql_and_python_vote_resolver_agree_under_c_collation` (verifies explicit mixed-case pairs `"a"` vs `"B"`, `"alpha"` vs `"BETA"`, `"z"` vs `"A"`, `"cafe"` vs `"CAFÉ"` plus a 20-item multi-device equal-`effective_ts` fuzz matrix across all 4 SQL CTEs against Python `resolve_winning_vote` on real PG `en_US.utf8`).
- **Revert proof:** Temporarily removed `COLLATE "C"` from `feedback/service.py` → test **FAILED** (`AssertionError: SQL vs Python tie-break mismatch ...: sql=(thumbs_up, 'B') vs py=(thumbs_up, 'a')`). Restored → **PASSED**. Fixed lines covered (`feedback/service.py` `96.59%`).

### Post-Fix Verification
- **`make check`**: exit `0`
  - Backend: `ruff check`, `ruff format --check`, `mypy src` (78 files) clean; **`414 passed`**, 5 deselected; total coverage **`92.72%`**; all **`32/32`** critical modules `>= 90%` (including `llm/eval_runner.py` **`93.84%`**).
  - Client runner: **`32 passed`**, **`94.87%`** coverage.
  - Frontend: `eslint`, `prettier`, `tsc --noEmit` clean; **`95 passed`** across 11 files; **`91.41%`** coverage; all critical (`>= 90%`) and core (`>= 80%`) gates green.
- **`make test-e2e`**: **`12/12 passed`** (`42.4 s`).

---

## Verification pass (2026-12-01)

- **Verifier:** Claude Code (Opus 5.5).
- **Scope:** fixes in `25d0ddb` on `milestone/1g`. All 10 findings have a resolution entry.
- **Method:** every Minor and Nit fix was reverted or mutated in the working tree, one path at a time. The cited test was run with `-k`, the file was restored, and the restore was confirmed clean with `git diff --quiet`. The tree was left clean.

### `make check` (exit `0`)
- **Backend:** `ruff`, `ruff format --check` and `mypy` are clean.
  - **`414 passed`**, 5 deselected. That is +10 tests, matching the resolution notes.
  - Total coverage **`92.70%`** (resolution notes: `92.72%`; within run-to-run variation).
  - **32/32** critical modules at `>= 90%`, including `llm/eval_runner.py` at **`93.84%`**.
- **Client runner:** `32 passed`.
- **Frontend:** `95 passed`, **`91.41%`**; all gates green.
- **`make test-e2e`:** not re-run. No frontend files changed in `25d0ddb`.

### Verdicts

| Finding | Verdict | Evidence |
|---|---|---|
| `L-01` | ✅ | Moved `promote_feed_instructions`' `Feed FOR UPDATE` after the `feedback_events FOR UPDATE`, the same mutation as in the review → `-k barrier_forced_lock_order` **failed** (`['lock:feedback_events', 'lock:feeds', …]`). Restored → passed. *Observation (no follow-up):* the trace asserts on the **first** occurrence of each tag (`list.index`), so a later re-lock of `feeds`/`items` after `feedback_events` would not be caught. Asserting `max(idx of higher locks) < min(idx of feedback_events)` would state the `GD-03` invariant exactly. |
| `L-02` | ✅ | Reverted each fall-through path separately with `test_l02_duplicate_inheritance_fallthrough_still_injects_calibration`. **Failed** both times (the rated title was missing from the prompt). Restored → passed. The new load runs in its own short session after the inherit/defer returns, so only paths that reach the LLM pay for it. |
| `L-03` | ✅ | Coverage `66%` → `93.84%`; the module is now in `CRITICAL_MODULES` and design §10.1. Mutation: the `--exclusive` branch takes no lock (`_acquire_llm_slot_with_wait(None, …)`) → `test_l03_eval_runner_gd06_exclusive_hold_aborts_and_cli_exit_codes` **failed** (`LOCK_LLM_SLOT must be held during --exclusive run`). Restored → passed. |
| `L-04` | ✅ | Two reverts, each run with `test_l04_eval_run_sigterm_writes_partial_report_and_exits_130`: <br>(a) `SIGTERM` dropped from the handler tuple; <br>(b) no handlers at all. <br>Both **failed** (`returncode -15 != 130`). Restored → passed. See `L-04-F1` for test isolation. |
| `L-05` | ⚠️ | The ceiling fix is correct. Three reverts each **failed** `test_l05_content_type_pdf_gets_pdf_wall_timeout_from_non_pdf_url`, and each restore passed: <br>(a) media-type lookup disabled in `safe_http.fetch`; <br>(b) the sniffed-`octet-stream` branch disabled; <br>(c) `mini_research` passing `total_timeout_by_media_type=None`. <br>**But the fix reduces the PDF parse budget to the 2 s floor** after any PDF download longer than about 58 s, `.pdf` URLs included. **Reproduced.** See `L-05-F1`. |
| `L-06` | ✅ | Two reverts, each run with `test_l06_eval_run_no_lock_loads_db_active_prompts_and_profile_and_fails_on_db_error`: <br>(a) DB config load gated on `not no_lock` again → **failed** (`provenance.system_prompt_id is None`); <br>(b) DB load wrapped in `try/except Exception: pass` → **failed** (`exit_code 0 != 78`). <br>Both restores passed. *Observation:* the new `except Exception` around `asyncio.run(_run())` reports **any** setup exception (for example `LLMAdapter` failing to reach Ollama) as a "DB config/export error" with exit `78`. This is cosmetic; see `L-06-F1`. |
| `L-07` | ✅ | Dropped `and was_inserted` → `test_l07_research_recent_counts_queued_merge_as_already_active` **failed** (`enqueued_count 1`). Restored → passed. |
| `L-08` | ✅ | Reverted to `archived_at = effective_ts` → `test_l08_offline_archive_never_precedes_created_at` **failed**. Restored → passed. The client timestamp is preserved in `payload.archived_client_ts`. |
| `L-09` | ✅ | Validators switched back to `mode="after"`, run with `test_l09_reason_text_500_chars_with_surrounding_whitespace_accepted`: <br>(a) in `sync/schemas.py` → **failed** (`422 string_too_long` for both mutation types); <br>(b) in `api/schemas.py` → **failed** (`422` on REST). <br>Both restores passed. |
| `L-10` | ✅ | Removed `COLLATE "C"` from all 4 CTEs → `test_l10_sql_and_python_vote_resolver_agree_under_c_collation` **failed** (`sql='B' vs py='a'`). Restored → passed. The Python resolver now serves as the test oracle for all 4 SQL copies, which resolves the "test-only" half of the finding. |

**Totals:** 9 ✅, 1 ⚠️ (`L-05`), 0 ❌.

### Follow-ups

#### `L-05-F1` — Minor: the `L-05` fix cuts the PDF parse budget to the 2 s floor after a slow PDF download (regression)
- **Location:** `backend/src/smartrss/worker/stages/mini_research.py:650`. The line `remaining_parse_timeout = max(2.0, per_source_timeout_s - elapsed_fetch)` feeds `extract_pdf_isolated(timeout_seconds=…)` at `:672`.
- **Problem:** the `L-05` fix now passes `per_source_timeout_s = min(html_wall_s, remaining)` for **every** candidate. That value is the 60 s HTML ceiling at the default 30 s stall. The PDF ceiling travels separately in `pdf_wall_timeout_s`, but the parse budget is still computed from `per_source_timeout_s`.
  - Before the fix, a `.pdf`/arXiv candidate got `per_source_timeout_s` = the PDF ceiling (up to 180 s). A 90 s download then left 90 s for parsing.
  - Now any PDF download over about 58 s leaves **2 s** for the isolated parse, which includes subprocess start-up. This is exactly the slow-host, large-PDF case `TR-06` exists for. The download now succeeds, but the extraction times out.
- **Verified by reproduction:** temporary unit test, since deleted.
  - Setup: a stub `http_client.fetch` advances `mini_research.time.monotonic` by 90 s and returns a valid `application/pdf` body; `extract_pdf_isolated` is patched to capture `timeout_seconds`.
  - Result: `timeout_seconds == 2.0`, both for `is_pdf_target=True` (`…/paper.pdf`) and for `is_pdf_target=False` (`…/dl?id=1`).
  - At `f739c31`, the `.pdf` case received `max(2, 180 − 90) = 90 s`.
- **Fix:** the invariant to test is *"a PDF's parse budget is what is left of the **PDF** ceiling after the download, whatever its URL"*. For example:
  - compute `remaining_parse_timeout` from `pdf_wall_timeout_s` when `media_type in PDF_MEDIA_TYPES`, and from the HTML ceiling otherwise; or
  - give the PDF parse its own floor (for example `>= research_timeout_seconds`), capped by the per-item deadline.
- **Regression test:** the reproduction above. Assert that the parse timeout is `>= 60 s` after a 90 s PDF download for both URL shapes. Prove it fails with the fix reverted.

#### `L-04-F1` — Nit: `test_l04_…` cannot be run on its own
- **Problem:** `pytest -k test_l04` (or the node ID alone) **errors in setup** with `RuntimeError: This event loop is already running`. The autouse `_clean_db_for_integration` fixture fetches `db_engine` lazily through `request.getfixturevalue` inside an async fixture, and this test is the first to need `db_engine` when it runs alone. In the full suite, or after any test that requests `db_engine` directly, it passes.
- **Impact:** the revert-the-fix proof (`development-process.md` §7) has to select a companion test. The resolution's "revert proof" for `L-04` must have been run that way or in the full suite.
- **Fix:** have the test (or `_clean_db_for_integration`) request `db_engine` as a direct fixture argument. Confirm with `pytest -k test_l04` alone.

#### `L-06-F1` — Nit: the `eval run` error message calls every setup failure a DB error
- **Location:** `backend/src/smartrss/cli.py:1616–1624`.
- **Problem:** the `except Exception` around `asyncio.run(_run())` also catches failures that have nothing to do with the DB, such as `LLMAdapter` start-up, dataset I/O, or a runner bug. It labels them all "DB config/export error" and exits `78`.
- **Fix:** narrow the handler to the DB config-load and export block (`SQLAlchemyError` / `OSError` from engine connect). Let other exceptions keep their own message and exit code.

### Repo-wide drift checks
- `docs/README.md`: one `1g` implementation-review row, with no duplicates.
- `docs/design/README.md`, the design header, the root `README.md` "Current Implementation" line and `AGENTS.md` all consistently say `1g` is "In Implementation Review".
- `CRITICAL_MODULES` (32 entries) matches design §10.1, which now lists `llm/eval_runner.py`.
- Untracked files: only `.env.1a-1c` (old settings with secrets). It must stay out of git.
- Design §11.1 records the `L-02`, `L-05` and `L-06` behaviour changes. When `L-05-F1` is fixed, its `L-05` bullet should mention the parse budget.

### Residual risks for owner awareness
- The live `1g-T16` corpus is at its ceiling: the baseline already scores 100%, so it cannot show a calibration benefit. The real-data A/B comparison (`OQ-1`) remains the owner's check.

**Status:** `Addressed — verification found follow-ups` (`L-05-F1` Minor; `L-04-F1` and `L-06-F1` Nits). Hand back to Antigravity (`address-review-findings`).

---

## Follow-up Resolutions (Pass 1, 2026-12-01)

All three Pass 1 follow-ups (`L-05-F1`, `L-04-F1`, `L-06-F1`) have been fixed, revert-proven, and verified with full `make check`.

### `L-05-F1` — Minor: Compute PDF parse timeout budget from `pdf_wall` instead of HTML `per_source_timeout_s`
- **Fix:** Updated `backend/src/smartrss/worker/stages/mini_research.py:648-653` to compute `source_wall_budget_s = pdf_wall if (media_type in PDF_MEDIA_TYPES and effective_fetch_pdfs) else html_wall` and `remaining_parse_timeout = max(2.0, source_wall_budget_s - elapsed_fetch)`, so isolated PDF parsing receives the remaining PDF wall-clock budget regardless of URL shape (`.pdf`, non-`.pdf`, or sniffed `application/octet-stream`). Synced `docs/design/1g-feedback-and-evaluation.md` §11.1.
- **Regression test:** `backend/tests/unit/test_1g_prompts_and_trial_hardening.py::test_l05_f1_slow_pdf_download_preserves_pdf_parse_timeout_budget` (advances fake `mini_research.time.monotonic` by 90 s during download and asserts `extract_pdf_isolated(..., timeout_seconds=...)` receives `90.0 s >= 60.0 s` across `.pdf` URL, non-`.pdf` `application/pdf` URL, and sniffed `application/octet-stream` PDF).
- **Revert proof:** Temporarily reverted to `max(2.0, per_source_timeout_s - elapsed_fetch)` → test **FAILED** (`AssertionError: Case 0 PDF parse timeout collapsed to 2.0 s after 90 s download`). Restored → **PASSED** (`0.12 s`). Fixed lines covered (`mini_research.py` `95.75%`).

### `L-04-F1` — Nit: Make `test_l04` runnable standalone
- **Fix:** Added `db_engine: AsyncEngine` directly to `test_l04_eval_run_sigterm_writes_partial_report_and_exits_130`'s fixture signature in `backend/tests/integration/test_1g_eval_cli_and_restore.py:763-770` so `db_engine` initializes before the autouse `_clean_db_for_integration` fixture.
- **Verification:** Reproduced `RuntimeError: This event loop is already running` with `pytest -q tests/integration/test_1g_eval_cli_and_restore.py -k test_l04` before the fix; after the fix, standalone `pytest -q tests/integration/test_1g_eval_cli_and_restore.py -k test_l04` **PASSED** (`1 passed in 0.81 s`).

### `L-06-F1` — Nit: Narrow `eval run` DB error handler to DB engine/export/config queries
- **Fix:** Introduced a local `_EvalDbConfigError` inside `eval_run_cmd` (`backend/src/smartrss/cli.py:1490-1638`) wrapping only `build_engine`, `export_eval_dataset`, and active `PromptConfig`/`InterestProfile` DB queries on `(sa.exc.SQLAlchemyError, OSError)` → `EX_CONFIG` (`78`). Non-DB setup/runtime failures (e.g. `LLMAdapter` unreachable) now propagate with their own exception and exit code instead of being mislabeled as DB errors. Synced `docs/design/1g-feedback-and-evaluation.md` §11.1.
- **Regression test:** Extended `backend/tests/integration/test_1g_eval_cli_and_restore.py::test_l06_eval_run_no_lock_loads_db_active_prompts_and_profile_and_fails_on_db_error` to assert that an `LLMAdapter` `RuntimeError("Ollama unreachable on 11434")` against a healthy DB does **not** exit `78`, does **not** print `"DB config"`, and preserves the `RuntimeError`.
- **Revert proof:** Temporarily widened `except _EvalDbConfigError` back to `except Exception` → test **FAILED** (`AssertionError: Non-DB error must not be mapped to EX_CONFIG (78): ERROR: Failed to load evaluation DB config/dataset (Ollama unreachable on 11434)...`). Restored → **PASSED** (`0.28 s`).

### Post-Follow-Up Verification
- **`make check`**: exit `0`
  - Backend: `ruff check`, `ruff format --check`, `mypy src` (78 files) clean; **`415 passed`**, 5 deselected; total coverage **`92.69%`**; all **`32/32`** critical modules `>= 90%` (`mini_research.py` **`95.75%`**, `llm/eval_runner.py` **`93.84%`**).
  - Client runner: **`32 passed`**, **`94.87%`** coverage.
  - Frontend: `eslint`, `prettier`, `tsc --noEmit` clean; **`95 passed`** across 11 files; **`91.41%`** coverage; all critical/core gates green (no frontend files changed since `make test-e2e` 12/12 green).

---

## Verification pass 2 (2026-12-01)

- **Verifier:** Claude Code (Opus 5.5).
- **Scope:** follow-up fixes in `edf30e5` on `milestone/1g`. All 3 follow-ups have a resolution entry.
- **Method:** same as pass 1. Each fixed path was mutated one at a time, the cited test run with `-k`, the file restored, and the restore confirmed with `git diff --quiet`. The tree was left clean.

### `make check` (exit `0`)
- **Backend:** clean.
  - **`415 passed`**, 5 deselected (+1 test, matching the resolution notes).
  - Total coverage **`92.67%`** (resolution notes: `92.69%`; within variation).
  - **32/32** critical modules at `>= 90%` (`mini_research.py` `95.75%`).
- **Client runner:** `32 passed`.
- **Frontend:** `95 passed`, `91.41%`.
- **`make test-e2e`:** not re-run. No frontend files changed since pass 1.

### Verdicts

| Finding | Verdict | Evidence |
|---|---|---|
| `L-05-F1` | ✅ | The fix (`mini_research.py:650–653`) bases the parse budget on `pdf_wall` for `PDF_MEDIA_TYPES` when PDF fetching is on. `PDF_MEDIA_TYPES` includes `application/octet-stream`, which covers sniffed PDFs. Two mutations, each run with `test_l05_f1_slow_pdf_download_preserves_pdf_parse_timeout_budget`: <br>(a) budget back to `per_source_timeout_s` → **failed** (`Case 0 … collapsed to 2.0 s`); <br>(b) `octet-stream` dropped from the PDF budget → **failed** (`Case 2 … collapsed to 2.0 s`). <br>Both restores passed. The test drives all three URL/media shapes from my pass-1 reproduction, with the 90 s download now leaving a 90 s parse budget. |
| `L-04-F1` | ✅ | `pytest -k test_l04` alone: **1 passed**. The `L-04` revert (`SIGTERM` removed from the handlers) also fails standalone now (`-15 != 130`), so the revert proof no longer needs a companion test. |
| `L-06-F1` | ✅ | Two mutations, each run with `test_l06_…`: <br>(a) handler widened back to `except Exception` → **failed** (`Non-DB error must not be mapped to EX_CONFIG (78)`); <br>(b) config-load wrapper made to catch nothing (`except ZeroDivisionError`) → **failed** (`exit_code 1 != 78`, raw `OperationalError`). <br>Both restores passed. |

**Totals:** 3 ✅, 0 ⚠️, 0 ❌. Combined with pass 1, all `L-01`–`L-10` and `L-04-F1`, `L-05-F1`, `L-06-F1` are resolved.

### Observations (no follow-up opened)
- **`cli.py:1506–1507` and `:1520–1527` are uncovered.** These are the `build_engine` wrapper and the whole `eval run --from-db` export block. No CLI test runs `eval run --from-db`; the export function itself is covered via `export_eval_dataset` and `eval export` tests. Worth adding in a later milestone. It is not a regression.
- **`L-01` trace assertion (repeated from pass 1):** it uses first occurrences, so it does not catch a later re-lock of a higher table after `feedback_events`. This is optional hardening.

### Drift checks
- Each `1g` review appears once in `docs/README.md`.
- The design §11.1 `L-05`/`L-06` bullets now mention `L-05-F1` and `L-06-F1`.
- The status lines for `1g` (design header, `docs/design/README.md`, root `README.md`, `AGENTS.md`) consistently read "In Implementation Review".
- `CRITICAL_MODULES` is 32/32, matching design §10.1.
- The only untracked file is `.env.1a-1c` (old settings with secrets), which must stay out of git.

### Residual risks for owner awareness
- The live `1g-T16` corpus is at its ceiling (the baseline already scores 100%), so the benefit of calibration is still unproven. The real-data A/B comparison (`OQ-1`) remains the owner's check.

**Status:** `Verified (2026-12-01)`. Milestone `1g` is ready for the owner's `Implementation Approved` decision.

**Owner decision (2026-12-01):** the project owner approved the `1g` implementation after verification pass 2 (`1g` **Implementation Approved**).
