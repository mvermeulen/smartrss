# Design Review: Milestone `1g` Component Design (Explicit Feedback Loop, Feed Instructions & Offline Evaluation)

- **Date**: 2026-12-01
- **Scope**: [`docs/design/1g-feedback-and-evaluation.md`](../design/1g-feedback-and-evaluation.md) (`In Design Review`, commit `d38470c` on `milestone/1g`).
  - **Specs checked against:**
    - [`requirements.md`](../requirements.md) (`FR-FB-01`–`03`, `FR-FEED-06`, `FR-LLM-02`, `FR-SYNC-*`, `NFR-SEC-03`, `NFR-LLM-01`);
    - [`data-model.md`](../data-model.md) §4.8, §5 and §6.3;
    - [ADR 0004](../decisions/0004-sync-watermark-aggregates-and-restore-epoch.md) and [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md);
    - the `1b`–`1f` designs.
  - **Code on `main` it builds on:**
    - `sync/{schemas,service}.py`, `domain/sync_merge.py`, `db/sync_log.py`;
    - `llm/prompts.py`, `worker/stages/enrich_item.py`, `worker/llm_slot.py`, `jobs/locks.py`;
    - `feeds/service.py`, `api/routes/feeds.py`;
    - `frontend/src/sync/{outbox,reconciliation}.ts`, `hooks/useKeyboardShortcuts.ts`.
  - **Also checked against:** the live `1f` trial findings ([`2026-11-30-1f-user-trial-review.md`](2026-11-30-1f-user-trial-review.md), branch `review/1f-user-trial`) and [`review-checklist.md`](../review-checklist.md).
- **Reviewer**: Claude Code (Opus 5.5), at the project owner's request
- **Finding prefix**: `GD-`
- **Status**: `Verified (2026-12-01)` — pass 1 resolved 12 of `GD-01`–`GD-14`; pass 2 resolved `GD-01`/`GD-03` via follow-ups `GD-01-F1`, `GD-03-F1`, `GD-15`, `GD-16`, `GD-17`; owner decisions recorded 2026-12-01 (`Q-1`–`Q-5` Option A; `OQ-1` keep `calibration_enabled = TRUE`; `OQ-2` fold `1f` trial findings into `1g`; `TR-04` Option B). **`1g` design Approved by project owner 2026-12-01.**

## Review outcome

The design is well grounded in the existing code. Every helper and constant it builds on exists where it says:
- `compute_feed_instructions_hash` (`prompts.py:320`);
- the `calibration_examples` parameter and `{{calibration_examples}}` placeholder;
- `ReservedFutureMutation`;
- `clamp_client_timestamp` and `compute_online_lww_timestamp`;
- `HYDRATION_CHUNK_SIZE`, `_build_replay_snapshot`, `mintFreshMutationIdsOnRepair`;
- `applyOutboxTo*` and `re_enrich_feed_unread`;
- the 8-level `1f` lock hierarchy.

**What's strong:**
- **Append-only events:** `feedback_events` with a separate `effective_ts` conflict clock is a sound model.
- **Snapshot hydration:** the invariant in §4.2 heads off the `user_feedback` / `active_feed_instructions` wipe that a `model_validate(orm)` snapshot would cause.
- **Offline add and archive:** a client-minted `instruction_id` lets them compose offline.
- **Calibration prompt-injection:** the threat model in §2 (nonce fence, per-field caps, the safety suffix naming the tag) is correct and testable.
- **Evaluation:** the harness is pure, has no side effects, guards against leakage, and supports before/after diffs. It is the right foundation for "measure before adopting".
- **Exact-URL inheritance (`Q-2`):** the guard closes a real cross-feed leak.

**The main risk:**
- **`GD-01` (verified by reproduction):** the headline feature of `1g` can silently do nothing. Inline feed notes are appended after the standing `curation_instructions` and the result is cut from the end to fit 450 tokens, so the newest notes are the first to be dropped. With 1,200 characters of standing instructions, only 1 or 2 of 10 short notes reach the prompt. The 20-note cap allows about 6× the budget (20 × 500 characters ≈ 2,874 tokens). Nothing tells the user that a note was dropped.

**Minors (contract details to fix in the spec):**
- the vote tie-break overrides a single device's last action when timestamps are clamped (`GD-02`);
- the lock hierarchy contradicts the push flow (`GD-03`);
- `feed_instruction_add` isn't idempotent once mutation IDs are re-minted (`GD-04`);
- eval leakage through duplicate items (`GD-05`);
- the eval run's LLM-slot behaviour is unspecified (`GD-06`);
- no record of which calibration examples an enrichment used (`GD-07`);
- the feed-notes "Re-enrich Unread" button misses the item being read, as seen in the trial (`GD-08`);
- the `fetch_pdfs` audit misses feed creation (`GD-09`);
- `data-model.md` drift (`GD-10`).

| Severity | Findings |
| :--- | :--- |
| Blocker | — |
| Major | `GD-01` |
| Minor | `GD-02`, `GD-03`, `GD-04`, `GD-05`, `GD-06`, `GD-07`, `GD-08`, `GD-09`, `GD-10` |
| Nit | `GD-11`, `GD-12`, `GD-13`, `GD-14` |

**Recommendation:** fix `GD-01` in the design before approval. It changes the write-time contract for notes, covering both push and REST, and the reader UI. The Minors are small spec edits and can be made in the same pass.

I agree with Option A for `Q-1`–`Q-5`. The owner also has one new question (`OQ-1`, §Questions) and a scope question about the `1f` trial findings (`OQ-2`).

---

## Major

### GD-01: Inline feed notes are silently cut from the prompt, newest first (verified by reproduction)

**Location:**
- §5.1 steps 1–2;
- §2.2 (`MAX_ACTIVE_FEED_INSTRUCTIONS = 20`, 500-character notes);
- §8.2 item 1 (Feed Notes drawer);
- `llm/prompts.py:232` `truncate_head_to_tokens`.

**Problem:** `format_feed_instructions_section` renders the standing `curation_instructions` first and then the notes in `created_at ASC` order. The combined text is then budgeted with `truncate_head_to_tokens(…, 450)`, which keeps the **beginning** and cuts the end. So:

- **The most recent note is always the first one dropped.** That's exactly the note the user just wrote while reading.
- **The 20-note cap is meaningless against the budget.** One 500-character note is about 143 estimated tokens, so 20 of them are about 2,874 tokens, roughly 6.4× the budget.
- **Standing instructions can crowd out all notes.** `FeedUpdateRequest.curation_instructions` (`api/schemas.py:115`) has **no length limit**. Promote (§7.1.7) caps it at 8,000 characters, about 2,000 tokens, which is more than 4× the budget.
- **The only signal is `prompt_truncated = True`** on the enrichment. The Feed Notes drawer disables the input only at 20 notes, not when the budget is full.

**Reproduction** (`uv run python`, real `estimate_tokens` / `truncate_head_to_tokens`):
- 1,200 characters of standing text (343 tokens) plus 10 notes of 200 characters (about 59 tokens each);
- result: `truncated=True`, notes surviving `[1, 2]`; notes 3–10 are dropped.

**Failure scenario:**
1. The user has a moderately detailed standing instruction.
2. While reading, they press `n` and add "ignore webinar recaps in this feed".
3. They click Re-enrich Unread.
4. The note shows as active in the drawer and syncs to every device, but it never reaches the model. Tiers don't move. The user concludes that notes don't work.

This is the core loop of `FR-FB-01`/`FR-FB-02`.

**Suggested fix.** The invariant to state: *every note the UI shows as active is in the prompt verbatim, or the user is told at write time that it won't fit.* Concretely:
1. **Enforce one shared budget at write time:**
   - Reject `feed_instruction_add` (push: `rejected` with reason `feed_instructions_budget_exceeded` and a `SyncPushFeedSnapshot`; REST: `422`) when `estimate_tokens(format_feed_instructions_section(standing, active + [new]))` would exceed `FEED_INSTRUCTIONS_BUDGET_TOKENS`.
   - Give `PATCH /feeds/{id}` `curation_instructions` and promote the same check. A PATCH can't drop notes, so it must check the combined total too.
   - Keep the 20-note cap only as a secondary bound, or derive it from the budget.
2. **Make the client warn before the server rejects:**
   - The drawer and the Feed Manager compute the same estimate from `base ⊕ fold(outbox)`.
   - The input shows the remaining budget and disables when full, with "promote or archive notes first".
   - An offline add that is later rejected rolls back through the existing rejection path, with a humanized message.
3. **Optional defence in depth:** if the budget is still exceeded at prompt time, for example after a legacy oversized `curation_instructions`, truncate the **standing** text and keep the notes. Notes are the newer, more specific signal. Log at `warning`.

**Tests:**
- Extend `1g-T02`/`1g-T10`: push and REST reject an add over budget, and PATCH/promote reject a combined total over budget.
- Extend `1g-T06`/`1g-T08`: with standing text at its limit plus the maximum allowed notes, every active note appears verbatim in the built prompt.
- Extend `1g-T14`: the client disables at the budget, and an offline add that is rejected rolls back.
- Extend `1g-T01`/data-model if you add a `CHECK` on `curation_instructions` length.

---

## Minor

### GD-02: When timestamps are clamped, the vote tie-break overrides a device's own latest action

**Location:** §4.1 total order; §3.1 "Why `effective_ts`…".

**Problem:**
- **Clamping produces ties.** Offline `effective_ts = min(client_ts, server_now + 5m)` (`clamp_client_timestamp`). The design notes that mutations flushed in one push share `server_now`. If a device's clock runs more than 5 minutes ahead, **every** vote in its batch clamps to the same `server_now + 5m`.
- **The tie-break ignores order.** The tie is then broken by `VOTE_TYPE_RANK` (`thumbs_up > thumbs_down > clear_vote`), so the order of that device's own actions is ignored.
- **Example:** the user votes 👍, then clicks 👍 again to clear it (`clear_vote`). The server keeps 👍.
- **Visible flicker:** the client overlay folds by `local_seq`, so it shows "no vote" until the push is acknowledged. The next pull then flips the item back to 👍.
- **Equal millisecond timestamps** (`Date.now()` on rapid key repeat of `u`) hit the same path.

The property test planned in `1g-T03` would certify this as correct, because it only checks convergence across devices, not intent.

**Suggested fix:**
- **Invariant:** *for the same device, a later vote always beats an earlier one; across devices, the outcome is still independent of arrival order.*
- **Option A:** before `VOTE_TYPE_RANK`, break ties by a per-device monotonic sequence. Add `client_seq` to `ItemFeedbackMutation`, taken from the outbox `local_seq`, and store it in `payload` or a column.
- **Option B:** have the client guarantee strictly increasing `client_timestamp` per device (`max(now, last + 1 ms)`), and make the server clamp preserve order within a batch (for example `server_now + 5m + batch_index µs`).

Either way, `1g-T03` gains a case where one device's batch is clamped and must resolve to its last action.

### GD-03: The lock hierarchy places `feedback_events` before `clusters`, but the push writes it after

**Location:** §3.5; §4.5.1; `sync/service.py:850–991`.

**Problem:**
- **The design's order:** `items → feedback_events → clusters → jobs`.
- **What the push actually does:** `sync_push` locks every target in Step 3 (`3b` feeds, `3c` items, `3d` clusters) and only then runs the mutations in Step 4. So every `feedback_events` write and archive update inside a push happens **after** the cluster locks.
- **The design agrees with the push elsewhere:** §3.5's own rule says the `split_cluster` audit row is written "after `items` and `clusters` are already locked".
- **The test would contradict the spec:** `1g-T09` asserts a SQL lock order, so the implementation will either follow the spec and fail the test, or fail the spec.

No code path locks `feedback_events` rows and then `clusters`, so the real order is `clusters → feedback_events → jobs`.

**Suggested fix:**
- Move `feedback_events` below `clusters` (and above `jobs`) in §3.5.
- State that row locks on `feedback_events` (archive and promote updates) are only taken after the parent `feeds`/`items` lock.
- Update `1g-T09`'s expected order to match.

### GD-04: `feed_instruction_add` isn't idempotent once its mutation ID is re-minted

**Location:** §4.3 (`instruction_id_conflict`); §8.1 (`mintFreshMutationIdsOnRepair`, `replay_journal`); `frontend/src/sync/outbox.ts:1059`.

**Problem:**
- **Re-minting defeats the normal dedup:** re-pairing re-mints `client_mutation_id` in **both** the outbox and the replay journal, but keeps `instruction_id`.
- **The server then sees a conflict** whenever an add was applied but its acknowledgement was lost (a network drop, then `auth_revoked`, then re-pairing). It also happens when a journal replay after a restore targets a backup that already contains the note. The new mutation ID bypasses `sync_mutations` deduplication, and `feedback_events.id == instruction_id` already exists, so the add is rejected with `instruction_id_conflict`.
- **The user sees a spurious error:** the client rolls back the overlay and shows a rejection for a note that does exist. The next pull then brings it back.

**Suggested fix:**
- **Invariant:** *re-sending the same note is a no-op.*
- If the existing row has the same `id`, `target_id` and `feedback_type = 'feed_instruction'`, and the same normalized `reason_text`, return `superseded` with `SyncPushFeedSnapshot`. Reserve `instruction_id_conflict` for a mismatch: different feed or different text.
- Add the re-pair and restore-replay case to `1g-T02` and `1g-T14`.

### GD-05: `leave_one_out` evaluation leaks labels through duplicate and clustered items

**Location:** §6.2 calibration modes; §5.2 self-exclusion invariant.

**Problem:**
- **Only the item itself is excluded.** Each `case_i.item_id` is left out of its own calibration pool, nothing more.
- **Duplicates and cluster peers are near-identical items.** The same story in two feeds (exact-URL duplicates, `1e`), or members of one cluster, are routinely voted the same way. Their title and label then appear as a calibration example for the other, and the model is effectively shown the answer.
- **Metrics are inflated.** Concordance and correction rate go up, and the inflation grows with how much the user's feeds overlap. That undermines the "before/after" comparison `FR-FB-03` exists for.

**Suggested fix:**
- In the eval modes (`leave_one_out` and `temporal`), exclude every candidate that shares the case's canonical URL or `cluster_id` at export time. Record `canonical_url` / `cluster_id` in `EvalCase`.
- Production enrichment can keep its current rule. There, showing a peer's vote is legitimate preference, but say so explicitly in §5.2.
- **Test:** add a pair of duplicate cases to the fixture corpus, and have `1g-T12` assert that neither appears in the other's prompt.

### GD-06: The eval runner's use of `LOCK_LLM_SLOT` is unspecified (whole run or per case) and may starve or stall

**Location:** §6.2 "Global Concurrency-1 Cooperation"; `worker/llm_slot.py:846`; `cluster_item.py:1721` (the `reembed` precedent).

**Problem:** the worker takes `pg_try_advisory_lock` once per claim-and-execute cycle and retries immediately once the job finishes. The design says the eval runner acquires the slot, polling for up to `--lock-wait-seconds` (30 s), but not for how long it holds it.
- **If it holds the slot for the whole run:** 200 cases at 10–30 s each is up to about 1.5 h with no enrichment for newly polled items. That may be acceptable, but the owner should know.
- **If it acquires per case:** the runner sleeps between polls while the worker re-acquires instantly whenever it has backlog. The runner can then time out after 30 s, failing partway through a run, or make progress only in the worker's idle gaps.

**Suggested fix:**
- **Specify the behaviour:** per case, as `llm reembed` does per batch, with a per-case wait and an overall run deadline. Write partial `EvalReport` results on abort. Note that the run makes progress only when the worker has no LLM backlog.
- **Alternatively:** offer `--exclusive`, which holds the slot for the whole run and warns how long enrichment will pause.
- **Test:** cover both behaviours in `1g-T12` (contention, a mid-run abort, and a partial report).

### GD-07: Enrichments don't record which calibration examples shaped their tier

**Location:** §5.3 step 4 (only `calibration_examples_count`, and only in logs); §4.4 feedback snapshot; `FR-FB-03`.

**Problem:**
- **Calibration is now part of every prompt,** and it changes whenever any vote anywhere changes. Yet `item_enrichments` doesn't persist which examples were injected, or a hash of them.
- **Tier shifts become inexplicable.** When a tier moves after a re-enrichment, neither the user (UI transparency) nor the evaluation (comparing against `baseline_snapshot`) can tell whether the cause was a feed note, the profile, the model, or the calibration set.
- **The requirement isn't fully met.** `FR-FB-03` asks to record "the active prompt… at feedback time", and the calibration block is part of that prompt.

**Suggested fix:**
- Persist `calibration_examples_hash` and `calibration_example_item_ids` (a bounded list of at most 12) on `item_enrichments` (migration `0008`), and copy both into the `feedback_events.payload` snapshot.
- Show the count in the enrichment detail view.
- **Tests:** `1g-T06` checks the columns are written, and `1g-T01` checks the migration.

### GD-08: The Feed Notes "Re-enrich Unread" quick button misses the item being read (seen in the `1f` trial)

**Location:** §8.2 item 1 (Feed Notes drawer quick button). Trial findings `TR-05` and `TR-07` in [`2026-11-30-1f-user-trial-review.md`](2026-11-30-1f-user-trial-review.md).

**Problem:**
- **The item being read is excluded.** The drawer is opened from an item the user is reading, which by then is `read`. `re_enrich_feed_unread` only selects **unread** items, so the item that prompted the note is never re-enriched.
- **The button can match nothing.** In feeds the user has read through, the trial saw `/re-enrich-unread` match **0** items (`TR-05`: 10 read, 15 expired), with no feedback in the UI.
- **The action bar gets more crowded.** `1g` also adds three controls next to Re-enrich and Dig Deeper (👍, 👎, Feed Notes). The trial found the user clicked Re-enrich instead of Dig Deeper three times (`TR-07`).

**Suggested fix:**
- **The invariant:** *after adding a note, the user can immediately see its effect on the item in front of them.*
- **Offer "Re-enrich this item + unread"** in the drawer (the current item at `priority = 10` plus unread), and show the result count ("re-enriching 1 + 0 unread").
- **Settle the action-bar layout** together with the `TR-07` labelling fix: group the feedback controls separately from the enrichment actions.
- **Test:** add the flow to `1g-T15`.

### GD-09: The `config_fetch_pdfs_audit` row isn't written when a feed is created with PDF fetching on

**Location:** §4.5.2; `api/routes/feeds.py:139` (`POST /feeds` accepts `research_policy`); `data-model.md` §4.8 note.

**Problem:**
- **Only two paths are audited:** the `research_policy.fetch_pdfs` change through `feed_set_field` (push) and through `PATCH`.
- **Feed creation isn't one of them.** `POST /api/v1/feeds` with `research_policy.fetch_pdfs = true` turns PDF fetching on without writing an audit row.
- **This path will become common.** It is the fix proposed for `TR-05` (the Add Feed form sending `research_policy`). The audit history would then start with feeds whose PDF fetching "was never turned on".

**Suggested fix:**
- **Invariant:** *every transition of `fetch_pdfs`, including an initial `true` at creation, writes exactly one audit row in the same transaction.*
- Add the creation path (`old_value: false`, `source: "create"`). Also cover CLI and OPML import if they ever set `research_policy`.
- **Test:** extend `1g-T04`.

### GD-10: `data-model.md` no longer matches the new contract

**Location:** `data-model.md` §4.8 (line 236), §5 conflict table (line 290), line 238.

**Problem:** the design changes the data-model contract, but `data-model.md` is only listed under Slice 4 doc sync. `development-process.md` requires updating specs before code when contracts change. Specifically, `data-model.md`:
- lacks `clear_vote`, `effective_ts`, the coupling and reason constraints, and the `app_settings` calibration columns;
- describes the vote winner as "latest event per item", where the design uses the §4.1 total order;
- names the PDF shortcut a `feed_config_update` mutation, where the real mutation is `feed_set_field`.

**Suggested fix:**
- Update `data-model.md` §4.8, §5 and §6.3 in the design-revision commit, so the approved design and the data model agree when coding starts.
- Record whatever `GD-01`/`GD-02`/`GD-07` change there as well.

---

## Nits

- **`GD-11`: the write-time system-prompt cap measures the shortest safety suffix.** `validate_prompt_template` uses `_format_safety_suffix('00000000')`, the variant with no research and no calibration tags. At runtime the suffix grows with the research tag (already the case in `1f`) and, from `1g`, with the calibration tag. Validate against the longest variant (`include_research=True, include_calibration=True`).
- **`GD-12`: nothing writes or reads `feedback_type = 'note'`.** It is allowed for all three target types, but no path defines it. Either define it or drop it from the `CHECK` and from `data-model.md`.
- **`GD-13`: `UserFeedbackDTO.created_at` holds `effective_ts`.** Rename it `effective_at`, or document it in the type, so the UI doesn't present it as the server write time.
- **`GD-14`: the live eval may never test the injection guard.** `1g-T16` claims the adversarial thumbs-down title "acts as a calibration example for the other 11 items". Under `leave_one_out`, with a negative quota of 3 and a cap of 2 per other feed, the deterministic selector may never choose it. Assert that it was actually selected for at least one case (via `calibration_examples_used` and the example IDs, see `GD-07`), or force it with a dedicated case.

---

## Questions for the project owner

- **`Q-1`–`Q-5` (the design's own questions):** the reviewer recommends **Option A** for all five. **Owner decision (2026-12-01): Option A for all five** — `Q-1` add `clear_vote`; `Q-2` require matching feed-instruction hashes before exact-URL inheritance; `Q-3` deterministic SQL + domain scoring, no embeddings; `Q-4` `leave_one_out` default; `Q-5` online atomic promote with editable preview and `409` diff. Antigravity should mark these decided in design §9 and drop the "awaiting owner decisions" wording from the status header.
  - **`Q-3`:** calibrating without embeddings avoids coupling to embedding outages (`J-03`).
  - **`Q-5`:** the editable preview plus the `409` diff is the right protection. Make sure the preview also shows the remaining budget from `GD-01`.
- **`OQ-1`: should `calibration_enabled` default to `TRUE` (as designed) or `FALSE`?**
  - **For `FALSE`:** the milestone's premise is to measure changes before adopting them. Calibration changes every enrichment prompt from the first vote onward, and its benefit is unproven on real data until the owner has enough votes to run `smartrss eval run --calibration-mode off` against `leave_one_out`.
  - **For `TRUE`:** feedback starts working right away, which makes for a better first impression.
  - **Suggestion:** if `TRUE`, the Settings card should say so and show the eval-readiness count.
  - **Owner decision (2026-12-01): keep `calibration_enabled = TRUE` by default** (as designed). The design should still make it visible: the Settings card states that calibration is on, shows the eval-readiness count, and links the `--calibration-mode off` vs `leave_one_out` comparison command, so the owner can check the benefit once enough votes exist.
- **`OQ-2`: are the `1f` trial findings in `1g` scope?** `GD-08` folds in part of `TR-05`/`TR-07`. The others (`TR-01` navigation-page sources, `TR-02` filler synthesis, `TR-05` Add Feed `research_policy`, `TR-06` the fixed download budget, `TR-07` labels) aren't mentioned in the design. Should they become a `1f` follow-up or join `1g`? If they join `1g`, add them to §1 and the test matrix before approval.
  - **Owner decision (2026-12-01): add the trial findings to `1g`.** The design revision should, for each of `TR-01`, `TR-02`, `TR-03`, `TR-05`, `TR-06` and `TR-07`, add a scope item in §1, the contract change, and a row in the §10.2 test matrix (with a recorded fixture reproducing the trial case where one exists). The source is [`2026-11-30-1f-user-trial-review.md`](2026-11-30-1f-user-trial-review.md), which currently lives only on branch `review/1f-user-trial` (commit `bdffb5a`); bring it onto `milestone/1g` so the design can link it. In outline:
    - `TR-01`: reject navigation and platform pages (site roots, author profiles, search pages, newsletter and sign-up forms, link shorteners) as research candidates, at least for `user_request` research.
    - `TR-02`: return no synthesis, rather than filler, when no source has substantive content.
    - `TR-03` (watch): add diagnostics (log why the synthesis was `NULL`) so a recurrence can be explained.
    - `TR-05`: the Add Feed form sends `research_policy`, and a new feed's first batch can be researched (for example "Research recent items" on the feed, not limited to unread).
    - `TR-06`: replace the fixed per-source total timeout with a stall (idle-read) timeout plus a larger overall cap, and report a readable reason instead of a bare `TimeoutError:`.
    - `TR-07`: distinct labels and placement for Re-enrich and Dig Deeper, and a "Retry with Dig Deeper" hint on failed source pills; settle this together with the `1g` action-bar additions (`GD-08`).
  - `TR-04`: **owner decision (2026-12-01): Option B** — an explicit Dig Deeper (`user_request`) fetches PDFs for that item by default without changing the feed's `fetch_pdfs`; feed-policy and heuristic research still honour `fetch_pdfs`, and the global size/page caps and sandbox still apply. Details in the trial review's `TR-04` section.

---

## Verification performed

- **Spec cross-check:** all ten sections checked against `requirements.md`, `data-model.md` §4.8/§5/§6.3 and the `1f` design's §3.6 lock hierarchy.
- **Code anchors confirmed on `main`:**
  - `prompts.py:149` `_format_safety_suffix` (research flag only today);
  - `prompts.py:232` `truncate_head_to_tokens` (keeps the start);
  - `prompts.py:320` `compute_feed_instructions_hash`;
  - `prompts.py:442` `build_enrichment_prompt` (`calibration_examples: str` already accepted);
  - `sync/schemas.py:306` `ReservedFutureMutation`;
  - `sync/service.py:850–991` push lock steps 3a–3d before Step 4;
  - `domain/sync_merge.py:68` clamp (−90 days / +5 minutes);
  - `worker/llm_slot.py:846` per-cycle `LOCK_LLM_SLOT` try-lock;
  - `api/schemas.py:115` uncapped `curation_instructions`;
  - `api/routes/feeds.py:139` creation accepts `research_policy`;
  - `outbox.ts:1059` re-pair re-mints mutation IDs in the outbox and the journal;
  - `useKeyboardShortcuts.ts`: `u`/`d`/`n` don't collide with the existing `j k m M s o r A`.
- **`GD-01` reproduction:** `estimate_tokens` / `truncate_head_to_tokens` from `smartrss.llm.prompts`, run with `uv run python`:
  - standing text 343 tokens, one 200-character note 59 tokens, one 500-character note 143 tokens;
  - 20 × 500-character notes = 2,874 tokens against a budget of 450;
  - standing text plus 10 notes → `truncated=True`, notes surviving `[1, 2]`.
- **Found by reading code** (not reproduced): `GD-02` to `GD-14`.
- **`make check` not run:** this is a design review, and the branch contains documentation only.

---

## Resolutions (2026-12-01, Antigravity)

All 14 design findings (`GD-01`–`GD-14`) and all recorded owner decisions (`Q-1`–`Q-5`, `OQ-1`, `OQ-2`, `TR-01`–`TR-07`) have been incorporated into [`docs/design/1g-feedback-and-evaluation.md`](../design/1g-feedback-and-evaluation.md) and synced to [`docs/data-model.md`](../data-model.md) ahead of implementation, linking directly to [`docs/reviews/2026-11-30-1f-user-trial-review.md`](2026-11-30-1f-user-trial-review.md) (merged onto `milestone/1g` at `8aa2325`).

- **`GD-01` (Major)** — **Resolved.** Enforced one shared write-time `FEED_INSTRUCTIONS_BUDGET_TOKENS = 450` validator (`validate_feed_instructions_budget`) across `sync/push` `feed_instruction_add` (rejecting `feed_instructions_budget_exceeded` with `SyncPushFeedSnapshot`), online `POST /api/v1/feeds/{id}/instructions` (`422`), `POST/PATCH /api/v1/feeds` (`curation_instructions` `max_length = 4000` + 450-token combined check; unrelated `PATCH` fields unblocked on legacy feeds), and `POST /api/v1/feeds/{id}/instructions/promote` (over `new_curation_instructions` + remaining unpromoted notes) (`1g` §2, §4.3, §5.1, §7.1). Ported backend density-aware `estimateTokens()` and `formatFeedInstructionsSection()` to `frontend/src/api/normalize.ts` so Feed Notes drawer, FeedManager, and Promote preview display live remaining tokens and disable at budget (`1g` §8.1–§8.2). Added defense-in-depth prompt-time fallback preserving active notes first and truncating legacy oversized standing text (`warning` log, `1g` §5.1). Tests added to `1g-T02`, `1g-T06`, `1g-T08`, `1g-T10`, `1g-T14`.
- **`GD-02` (Minor)** — **Resolved.** Added `device_id` and `client_seq` columns to `feedback_events` (`1g` §3.1), `client_seq` on `ItemFeedbackMutation` (allocated monotonically alongside strictly increasing `client_timestamp = max(now, last + 1ms)` in Dexie `client_meta`, `1g` §8.1), and replaced single-pass ordering with a two-stage resolution rule (`1g` §4.1): Stage 1 reduces each device to its latest row by `(effective_ts DESC, client_seq DESC NULLS LAST, created_at DESC, id DESC)`, and Stage 2 picks the cross-device arrival-order-independent winner by `(effective_ts DESC, VOTE_TYPE_RANK DESC, COALESCE(reason_text, '') DESC, client_mutation_id DESC NULLS LAST, id DESC)`. Extended `1g-T03` and `1g-T14` with single-device `+5m` clamped batch and rapid equal-ms double-tap cases.
- **`GD-03` (Minor)** — **Resolved.** Moved `feedback_events` below `clusters` and above `jobs` in the 9-level lock hierarchy (`categories → feeds → items → research_sources → clusters → feedback_events → jobs → app_settings → sync_state`, `1g` §3.5), aligning the spec with `sync_push`'s Step 3 pre-lock → Step 4 execution flow and updating `1g-T09`'s asserted SQL lock order.
- **`GD-04` (Minor)** — **Resolved.** Made `feed_instruction_add` idempotent on exact re-send (`1g` §4.3): if `feedback_events.id == instruction_id` already exists with identical `(target_type='feed', target_id=feed_id, feedback_type='feed_instruction', reason_text=cleaned)`, returns `outcome = "superseded"`, `reason = None` with `_build_push_feed_snapshot` (whether active or already archived), reserving `instruction_id_conflict` strictly for feed/type/text mismatches. Extended `1g-T02` and `1g-T14`.
- **`GD-05` (Minor)** — **Resolved.** Added `canonical_url` and `cluster_id` to `EvalCase` and `CalibrationCandidate` (`1g` §5.2, §6.1), excluded candidates sharing a dedupable `canonical_url` or `cluster_id` in `EvalRunner`'s `leave_one_out` and `temporal` modes (`1g` §6.2), explicitly documented that production `enrich_item` retains self-only exclusion (`1g` §5.2), and added a duplicate/cluster pair to `eval_corpus.json` asserted in `1g-T12`.
- **`GD-06` (Minor)** — **Resolved.** Specified per-case `LOCK_LLM_SLOT` acquisition as the `EvalRunner` default (`--lock-wait-seconds 60`, polite polling yielding to live daemon backlog between jobs), added `--exclusive` (whole-run lock with prominent enrichment-pause warning) and `--max-duration-seconds`, and required partial `EvalReport` persistence (`completed = False`, `abort_reason = "lock_timeout" | "max_duration" | "interrupted"`) with clean lock release and exit codes `75` / `130` (`1g` §6.1, §6.2, §7.2). Covered both modes and partial abort in `1g-T12`.
- **`GD-07` (Minor)** — **Resolved.** Added `calibration_examples_hash` and `calibration_example_item_ids` (`JSONB`, `CHECK array_length <= 12`) to `item_enrichments` in migration `0008` (`1g` §3.2, §3.3), copied both into `inherited` peer enrichments and into `feedback_events.payload` snapshots (`1g` §4.4, §5.3), exposed `calibration_examples_count` on `ItemEnrichmentDTO` for the ReadingPane enrichment footer (`1g` §4.2, §8.2), and exposed `calibration_example_item_ids` + `calibration_examples_hash` on `EvalCasePrediction` (`1g` §6.1). Covered in `1g-T01`, `1g-T05`, `1g-T06`, `1g-T16`.
- **`GD-08` (Minor)** — **Resolved.** Replaced the Feed Notes drawer's `"Re-enrich Unread"` button with `"Re-enrich this item + unread"` (queuing the viewed item at `priority = 10` even if already `read`, plus feed unread items, with explicit count toast `"Queued re-enrichment for this item + N unread"`, `1g` §8.2), and separated `1g` Curation Feedback controls (`👍`/`👎`/`Feed Notes`) into a dedicated strip below the enrichment card alongside `TR-07`'s action-bar cleanup (`1g` §8.2). Covered in `1g-T15`.
- **`GD-09` (Minor)** — **Resolved.** Routed every `research_policy.fetch_pdfs` transition through shared `maybe_record_fetch_pdfs_audit(...)` across `sync/push` `feed_set_field`, online `PATCH /api/v1/feeds/{id}`, AND feed creation/reactivation in `feeds/service.py` `create_or_reactivate_feed(...)` (`source = "create"` / `"reactivate"`, covering `POST /api/v1/feeds`, CLI `smartrss feeds add`, and OPML import, `1g` §4.5.2). Covered in `1g-T04`.
- **`GD-10` (Minor)** — **Resolved.** Synced [`docs/data-model.md`](../data-model.md) (§4.6, §4.8, §4.9, §5.2, §6.2) in this same design-revision commit so `data-model.md` and `1g` agree before coding starts.
- **`GD-11` (Nit)** — **Resolved.** Specified validating `enrichment_system` in `validate_prompt_template` against the longest safety suffix variant (`include_research=True, include_calibration=True`, `1g` §2, §5.1). Covered in `1g-T08`.
- **`GD-12` (Nit)** — **Resolved.** Removed unused `'note'` from `feedback_events.feedback_type` `CHECK` constraints (`1g` §3.1) and `docs/data-model.md` §4.8. Covered in `1g-T01`.
- **`GD-13` (Nit)** — **Resolved.** Documented `UserFeedbackDTO.created_at` explicitly in both Python and TypeScript schemas as the effective vote timestamp (clamped client or monotonic online timestamp, not server insert time, retaining the wire key for `1c` compatibility) and specified `"Rated <time>"` UI copy (`1g` §4.2, §8.1–§8.2).
- **`GD-14` (Nit)** — **Resolved.** Structured the adversarial thumbs-down item in `eval_corpus.json` on a unique feed with explicit `reason_text`, `baseline_tier = 5` (`is_corrective = 1`), and newest `feedback_effective_ts`, and required `1g-T16` to assert directly that its UUID appears in `prediction.calibration_example_item_ids` for `>= 1` evaluated case with zero tier-5 injection (`1g` §6.3, §10.2).
- **Owner decisions (`Q-1`–`Q-5`, `OQ-1`, `OQ-2`, `TR-01`–`TR-07`)** — **Incorporated.** Recorded all owner decisions in `1g` §9 and dropped "awaiting owner decisions" from the design status header; kept `calibration_enabled = TRUE` with prominent Settings status + copyable `--calibration-mode off` vs `leave_one_out` comparison commands (`OQ-1`, `1g` §8.2); added `1f` live-trial findings `TR-01`, `TR-02` (`1g-v1` non-filler system prompt), `TR-03` (`enrich_research_context_omitted` log), `TR-04` (Option B: Dig Deeper defaults to `include_pdfs = True` per item without changing feed policy), `TR-05` (Add Feed `research_policy` toggles + `POST /api/v1/feeds/{id}/research-recent` including `read` items), `TR-06` (stall/idle-read timeout + throughput-scaled overall ceiling + descriptive timeout error messages), and `TR-07` (`"Re-summarize"` vs `"Dig Deeper"` labels + failed-source retry hints) across `1g` §1, §5.1, §5.3, §7.1–§7.3, §8.2, and test matrix rows `1g-T17`–`1g-T21`.

*`make check` not run (design-only documentation revision; zero application code modified).*

---

## Verification pass (2026-12-01)

- **Verified by:** Claude Code (Opus 5.5).
- **Scope:** the resolution commit `28532e0` on `milestone/1g`. I re-read the whole revised design (761 lines) and the `data-model.md` diff, and checked the code each fix touches on `main`:
  - `feeds/service.py` (`create_or_reactivate_feed`, `_apply_opml_reactivation`, `import_opml_subscriptions`);
  - `jobs/queue.py` `enqueue_or_merge_research_job`;
  - `worker/stages/{mini_research,enrich_item}.py`;
  - `worker/llm_slot.py`;
  - `api/routes/items.py` (`/re-enrich`, `/research`);
  - `api/schemas.py` `TriggerResearchRequest`;
  - `db/models.py` `Device`;
  - `frontend/src/components/reader/ReadingPane.tsx`.
- **`make check` not run:** the branch changes documentation only.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `GD-01` (Major) | ⚠️ partially resolved | The invariant is stated (§2.2), with one validator for push add, REST add, `POST`/`PATCH` feeds and promote. Notes are checked first for idempotency, then the cap, then the budget. The client mirrors the estimate and the drawer disables at the budget. At prompt time, legacy standing text is truncated and notes are kept. **Gap:** reactivating a feed (`feeds/service.py:239–241`, reached from `POST /feeds` and CLI `feeds add`) overwrites `curation_instructions` on a feed that may still have active notes. The feed row is only locked inside the service (`:329`), but the design places the check at the route. See `GD-01-F1`. |
| `GD-02` | ✅ | `device_id` + `client_seq` with a two-stage rule (§4.1). Within one device, `effective_ts` stays monotonic: the client timestamp strictly increases, the clamp keeps order, and later pushes have a later `server_now`. Stage 1 therefore follows `client_seq`, and Stage 2 never compares sequences across devices. Devices are never hard-deleted (no delete path in the code), so `ON DELETE SET NULL` is harmless. Test cases are in `1g-T03`/`T14`. |
| `GD-03` | ⚠️ partially resolved | §3.5 now has `clusters → feedback_events → jobs`, which matches `sync_push`. **Gap:** `1g-T09` asserts the lock order `feeds → clusters → feedback_events → jobs → sync_state` for **promote**, but promote never locks `clusters` (§7.1.7 lists `feeds → feedback_events → jobs → sync_state`). As written, the test can't pass. See `GD-03-F1`. |
| `GD-04` | ✅ | An identical `(id, feed, type, text)` returns `superseded` with a hydrated snapshot (active or archived). A mismatch returns `instruction_id_conflict`. This check runs before the cap and budget checks, so a re-send never hits a budget rejection. Tests in `1g-T02`/`T14`. |
| `GD-05` | ✅ | `canonical_url`/`cluster_id` added to `EvalCase` and `CalibrationCandidate`; `is_same_story_or_self` in both eval modes; production keeps excluding only the item itself, as now stated (§5.2); the corpus pair is asserted in `1g-T12`. |
| `GD-06` | ✅ | The lock is now taken per case (0.5 s polling, 60 s wait per case), with `--exclusive`, `--max-duration-seconds`, a partial `EvalReport` and exit codes `75`/`130`. Starvation under worker backlog is documented, consistent with the worker's per-cycle try-lock (`llm_slot.py:846`). |
| `GD-07` | ✅ | Columns with a `CHECK` (§3.2), migration steps (§3.3), copied onto inherited peers and into the feedback payload, `calibration_examples_count` on the DTO, the UI footer, and the eval prediction fields. |
| `GD-08` | ✅ | "Re-enrich this item + unread" uses the existing `POST /items/{id}/re-enrich` (priority 10, `items.py:89`) plus `re-enrich-unread`, with a count toast. The feedback strip is separated from the action bar. Tests in `1g-T15`. |
| `GD-09` | ✅ (text nit `GD-17`) | One shared `maybe_record_fetch_pdfs_audit` covers push, `PATCH` and create/reactivate. OPML import creates feeds with `DEFAULT_RESEARCH_POLICY` (`fetch_pdfs = false`), so it never makes a transition and the invariant holds. The claim that OPML goes through `create_or_reactivate_feed` is inaccurate, though. |
| `GD-10` | ✅ | `data-model.md` §4.6/§4.8/§4.9/§5.2 updated in the same commit: `clear_vote`, `device_id`/`client_seq`, the two-stage rule, the audit rules, calibration columns, the replay journal, and `feed_set_field` (no longer `feed_config_update`). |
| `GD-11` | ✅ | Validated against the longest suffix (§2.2, §5.1), tested in `1g-T08`. |
| `GD-12` | ✅ | `'note'` removed from the `CHECK` constraint and from `data-model.md`. |
| `GD-13` | ✅ | Documented in the Python/TS types; the UI shows "Rated <time>". |
| `GD-14` | ✅ | The adversarial item is on a unique feed, with a reason, `baseline_tier = 5` and the newest timestamp. Pass 1 takes at most 2 same-feed negatives out of a quota of 3, so Pass 2 always picks the top `other_neg`. `1g-T16` also asserts this directly. |
| `OQ-2`/`TR-*` incorporation | ⚠️ (new `GD-15`) | `TR-01`/`02`/`03`/`04`/`06`/`07` specified with invariants and tests `1g-T17`–`T21`. `TR-05` "Research Recent" depends on a `force_enrich` option that doesn't exist. See `GD-15`. |

### Follow-ups

- **`GD-01-F1` (Minor): the budget check must also cover reactivation, inside the service and under the feed lock.**
  - **Problem:** `create_or_reactivate_feed` → `_reactivate_or_raise` sets `existing.curation_instructions = curation_instructions` (`feeds/service.py:239–241`) on a previously unsubscribed feed whose `feed_instruction` notes are still active. The `Feed` row is locked inside the service (`:329`, `:388`), so a check at the route can't see those notes under the lock.
  - **Fix:** move `validate_feed_instructions_budget(new_standing, active_notes)` into the shared service write paths (`create_or_reactivate_feed`/`_reactivate_or_raise`, and the `PATCH` handler's apply step), after the `FOR UPDATE` lock, loading that feed's active notes. The invariant stays "every write path to `curation_instructions` validates the combined total under the parent `Feed` lock".
  - **Test:** add to `1g-T10`. An unsubscribed feed with active notes, reactivated through `POST /api/v1/feeds` with standing text that would exceed 450 tokens in total, returns `422` and writes nothing. The CLI `feeds add` reactivation path gets the same check.
- **`GD-03-F1` (Nit): fix the expected lock order in `1g-T09`.**
  - Promote's expected order should be `feeds → feedback_events → jobs → sync_state`.
  - Assert `clusters → feedback_events` separately on a `sync/push` batch that contains `split_cluster` and `item_feedback`, which is the path where both locks are taken.
- **`GD-15` (Minor): "Research Recent" (`TR-05`) needs a new force-enrich option on research jobs that the design doesn't specify.**
  - **Problem:** §7.1.9 calls `enqueue_or_merge_research_job(..., force_enrich=True)`, but that function has no such parameter (`jobs/queue.py:399`). Nor does its `F-02` merge path into queued or running jobs.
  - **Why it matters:** when a `feed_policy` research job finishes, it chains `enrich_item` at priority 50 (or 90 for backfill) without `force` (`mini_research.py:1410–1429`). `enrich_item` then skips priority ≥ 50 jobs for non-`unread` items (`enrich_item.py:717`). The case `TR-05` exists for, already-`read` first-batch items, would therefore get research sources but no researched summary.
  - **Fix:** specify the new payload flag:
    - `force_enrich` on `mini_research` jobs, with an OR-merge into existing queued and running jobs, like `include_pdfs_override` (`F-02`);
    - when it's set, the completion branch chains `enrich_item` with `force: True` at priority 30, as the `cluster_item` `force_enrich` path does (`cluster_item.py:1181–1217`);
    - add `jobs/queue.py` to the Slice 2/3 file list.
  - **Invariant:** *every item queued by Research Recent ends with a current enrichment built from its new sources, whatever its read state.* `1g-T19(b)` should assert the final `research_context` on a `read` item, not only that the job was enqueued.
- **`GD-16` (Nit): `research_timeout_seconds` changes meaning, so its label and docs need to change too.** `TR-06` turns `app_settings.research_timeout_seconds` from a total time limit per source into a limit on how long a download may stall. The owner's live value is 90 s (set during the trial as a total-time workaround). Update the Settings label and help text ("stall timeout"), the `data-model.md` comment and the env/setup docs, and give the new overall limits from §7.3.3 in the help text.
- **`GD-17` (Nit): correct the OPML statement in §4.5.2.** OPML import (`import_opml_subscriptions`) doesn't go through `create_or_reactivate_feed`. It creates feeds with the default research policy, so it writes no audit row. State that, and add an audit call if OPML ever imports `research_policy`.

### Owner notes (not findings)

- **`TR-01` rejects link shorteners outright.** In the trial, the `lnkd.in` link was the relevant LinkedIn commentary. Rejecting shorteners loses some real sources. That's a reasonable trade-off, because the destination can't be known before fetching.
- **`TR-01` also requires a positive content signal even for an explicit Dig Deeper.** A blog post that links only to another blog post may then find no sources at all. The UI should say "no primary sources found" rather than appear to do nothing.

### Status

**`Addressed — verification found follow-ups`.** There are 2 Minors (`GD-01-F1`, `GD-15`) and 3 Nits (`GD-03-F1`, `GD-16`, `GD-17`). All are small spec edits. Back to Antigravity (`address-review-findings`), then a second verification pass.

---

## Pass-2 Resolutions (2026-12-01, Antigravity)

All 5 verification-pass follow-ups (`GD-01-F1`, `GD-03-F1`, `GD-15`, `GD-16`, `GD-17`) and the empty-sources UI owner note have been resolved in [`docs/design/1g-feedback-and-evaluation.md`](../design/1g-feedback-and-evaluation.md) and [`docs/data-model.md`](../data-model.md):

- **`GD-01-F1` (Minor)** — **Resolved.** Moved write-time `validate_feed_instructions_budget(new_standing, active_notes) <= 450` into the shared service/apply write paths **after acquiring `Feed FOR UPDATE`**: `feeds/service.py` `create_or_reactivate_feed` / `_reactivate_or_raise` (loading existing active notes on reactivation and raising `FeedValidationError` → `422` on `POST /api/v1/feeds` and non-zero exit on CLI `smartrss feeds add`, writing nothing) and `PATCH /api/v1/feeds/{feed_id}` apply step (`1g` §2, §5.1, §7.1.8, §11 Slice 2). Added the unsubscribed-feed reactivation case (REST `POST /api/v1/feeds` + CLI `smartrss feeds add`) to `1g-T10`.
- **`GD-03-F1` (Nit)** — **Resolved.** Updated `1g-T09` to split the lock-order assertions accurately: (a) `POST /api/v1/feeds/{id}/instructions/promote` asserts `feeds → feedback_events → jobs → sync_state`, and (b) a `sync/push` batch combining `split_cluster` + `item_feedback` asserts `items → clusters → feedback_events → sync_state`.
- **`GD-15` (Minor)** — **Resolved.** Specified the new `force_enrich: bool = False` payload flag across `jobs/queue.py` (`enqueue_or_merge_research_job`, `_enqueue_or_merge_queued_research`, `mark_running_research_job_rerun` — OR-merging `force_enrich` into queued jobs and `rerun_force_enrich` into running jobs per `F-02`) and `worker/stages/mini_research.py` (when `trigger_reason != "user_request"` and `payload_force_enrich` is `True`, chains `enrich_item` at `priority = 30` with `force = True` and `bump_existing = True`, bypassing `enrich_item.py:717`'s unread-only guard) (`1g` §7.1.9, §11 Slice 3). Updated `1g-T19` to assert both end-to-end `research_context` on an already-`read` item and `force_enrich` OR-merge on queued and running jobs.
- **`GD-16` (Nit)** — **Resolved.** Updated `research_timeout_seconds` documentation and Settings UX (`1g` §7.3.3, §8.2 item 4, `docs/data-model.md` §4.9) to label it **"Download stall timeout (s)"** with help text explaining the idle-stall semantics and overall per-source (`60–180 s` HTML / up to `180 s` PDF) and per-item (`<= 300 s`) ceilings.
- **`GD-17` (Nit)** — **Resolved.** Corrected `1g` §4.5.2 to state accurately that `import_opml_subscriptions` does not route through `create_or_reactivate_feed`, creates feeds strictly with `DEFAULT_RESEARCH_POLICY` (`fetch_pdfs = False`), writes no audit row, and must invoke `maybe_record_fetch_pdfs_audit` if OPML ever imports `research_policy`.
- **Owner note (zero sources on Dig Deeper)** — Added explicit UI guidance in `1g` §8.2 item 1 to display `"No primary sources found for this item"` when a user-triggered Dig Deeper finds 0 eligible candidates under `TR-01`.

*`make check` not run (design-only documentation revision; zero application code modified).*

---

## Verification pass 2 (2026-12-01)

- **Verified by:** Claude Code (Opus 5.5).
- **Scope:** commit `0db989c` (design, `data-model.md` and review diffs). I checked the follow-up fixes against `feeds/service.py` (`create_or_reactivate_feed`, `_reactivate_or_raise`, `FOR UPDATE` at `:329`/`:388`), `jobs/queue.py` (`_enqueue_or_merge_queued_research:256`, `mark_running_research_job_rerun:338`, `enqueue_or_merge_research_job:399`, `_strip_rerun_payload_expr:63`) and `worker/stages/mini_research.py:1410–1429`.
- **`make check` not run:** the branch changes documentation only.

| Follow-up | Verdict | Evidence |
| :--- | :--- | :--- |
| `GD-01-F1` (Minor) | ✅ | The budget check now runs inside `create_or_reactivate_feed` / `_reactivate_or_raise` and the `PATCH` apply step, **after** `Feed FOR UPDATE`. On reactivation it loads the locked feed's active notes. It returns `FeedValidationError` → `422` on REST and a non-zero exit on CLI `feeds add`, and writes nothing (§2.2, §5.1, §7.1.8). `1g-T10` covers reactivating an unsubscribed feed that still has active notes, through both REST and CLI. Every writer of `curation_instructions` (`api/routes/feeds.py:142/220`, `feeds/service.py:240/342/373/402`) now goes through a checked path. The one exception, OPML's `curation_instructions=""` (`:563`), writes empty text and can't exceed the budget. |
| `GD-03-F1` (Nit) | ✅ | `1g-T09` now splits the assertions: promote checks `feeds → feedback_events → jobs → sync_state`, and a push batch with `split_cluster` + `item_feedback` checks `items → clusters → feedback_events → sync_state`. Both are orders the code actually takes. |
| `GD-15` (Minor) | ✅ | `force_enrich` is specified on all three queue functions (names checked against `jobs/queue.py`), with OR-merge into queued jobs, `rerun_force_enrich` for running jobs, and promotion on requeue. When it's set, the completion branch chains `enrich_item` at priority 30 with `force: True`, which bypasses the `enrich_item.py:717` guard, as `cluster_item.py:1181–1217` does. The invariant is stated. `1g-T19(b)` now asserts a non-null `research_context` on a `read` item, and `(c)` asserts the merge into both queued and running jobs. |
| `GD-16` (Nit) | ✅ | Label "Download stall timeout (s)" with help text naming the overall limits (§7.1.9, §8.2.4). `data-model.md` §4.9 is annotated. README and CLI help are updated in Slice 4, including a note that operators who raised it to 90 s can return it to 30 s. |
| `GD-17` (Nit) | ✅ | §4.5.2 now says OPML import doesn't go through `create_or_reactivate_feed`, uses `DEFAULT_RESEARCH_POLICY` and writes no audit row, and must call the audit helper if it ever imports `research_policy`. |
| Owner note (Dig Deeper finds zero sources) | ✅ | §8.2.1 shows "No primary sources found for this item". |

**Note for the implementation review (not a follow-up):**
- `rerun_force_enrich` has to be added to **both** the promotion `CASE` and the strip list in `_strip_rerun_payload_expr` (`jobs/queue.py:63–107`), next to `rerun_include_pdfs_override`. Otherwise a merge into a running job is recorded but never acted on.
- `1g-T19(c)` asserts only the merge. The implementation should also show that the follow-up rerun produces the forced enrichment.

**Repo-wide drift:**
- The status lines agree: the design header, `docs/design/README.md`, `docs/README.md`, the `AGENTS.md` phase line ("`1g` In Design Review") and the root `README.md` line.
- `data-model.md` matches the design.
- The only untracked file is `.env.1a-1c`, which stays out of git.

### Status

**`Verified (2026-12-01)`.**
- Pass 1: 12 of `GD-01`–`GD-14` resolved.
- Pass 2: the remaining `GD-01`/`GD-03` and the follow-ups `GD-01-F1`, `GD-03-F1`, `GD-15`, `GD-16`, `GD-17` resolved.
- No residual risks need owner acceptance.

The `1g` design is ready for the owner's approval decision.
