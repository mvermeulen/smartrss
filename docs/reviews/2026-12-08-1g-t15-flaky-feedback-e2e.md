# Bug Report — Flaky E2E Test `1g-T15`: the Feed Notes Drawer Steals Keyboard Focus After Any Item Selection

- **Date**: 2026-12-08
- **Scope**: `main` at `9eec35b` (tag `v1.0.1`). Found while running `make test-e2e` for the `v1.0.1` release.
- **Checked against**: [`1g` design](../design/1g-feedback-and-evaluation.md) §8.2 (Feed Notes drawer, `n` shortcut) and [`1c` design](../design/1c-client-ui-and-offline-shell.md) §10.6 (keyboard shortcuts).
- **Reviewer**: Claude Code (Opus 5.5), at the project owner's request. The reviewer did not change any code.
- **Finding prefix**: `FT-`
- **Status**: `Verified (2026-12-08)` — `FT-01` and `FT-02` resolved in one pass. **Fix approved by the project owner 2026-12-08.**

## Summary

| Severity | Count | IDs |
| :--- | :--- | :--- |
| Minor | 2 | `FT-01`, `FT-02` |

The Playwright test `1g-T15` (`frontend/src/test/e2e/feedback_1g.spec.ts`) fails about one run in four at line 113. The cause is a bug in the app, not only in the test: once the `n` shortcut has been used, every later item selection re-opens the Feed Notes drawer and moves keyboard focus into its text box, so the next keyboard shortcut is ignored.

**Failure rate (isolated runs of `1g-T15` on `loveland`):**

| Build | Passed | Failed |
| :--- | :--- | :--- |
| `release/v1.0.1` (now `main`) | 9 | 3 |
| `v1.0` frontend source | 10 | 2 |
| Instrumented copy (below) | 9 | 5 |

It is not caused by the `v1.0.1` changes. Every failure is the same assertion:

```text
feedback_1g.spec.ts:113  expect(getByTestId('feedback-thumbs-down-btn')).toHaveAttribute("aria-pressed", "true")
Received: "false"   (28 polls over 12 s)
```

---

## Minor

### FT-01 — After `n` is pressed once, selecting any item re-opens the Feed Notes drawer and focuses its input, so keyboard shortcuts stop working (*reproduced through the instrumented test; re-open after a manual close is from code reading*)

**Where:** [`frontend/src/components/reader/ReadingPane.tsx:185-192`](../../frontend/src/components/reader/ReadingPane.tsx), added in `f739c31` (`1g`):

```tsx
useEffect(() => {
  if (feedNotesOpenTrigger && feedNotesOpenTrigger > 0 && item && feed) {
    setFeedNotesOpen(true);
    window.setTimeout(() => {
      feedNoteInputRef.current?.focus();
    }, 0);
  }
}, [feedNotesOpenTrigger, item, feed]);
```

**Cause**

- `feedNotesOpenTrigger` is a counter that `App` increments on each `n` press. It never returns to 0, so after the first press the condition is true for the rest of the session.
- The effect also depends on `item` and `feed`. It therefore re-runs whenever the selected item changes, and whenever the `item` or `feed` object is replaced (for example by a sync pull or an outbox overlay). Each run opens the drawer and, one timer tick later, focuses the note input.
- `useKeyboardShortcuts` ignores every key except `Escape` while focus is in an `input` (`isEditableTarget`). So a shortcut pressed after the focus moves does nothing.

**Evidence** — a temporary copy of the test recorded `document.activeElement` and the outbox after the click on the second item, in 14 runs (the copy was deleted afterwards):

| Runs | Focus just before `d` | Vote recorded (outbox) |
| :--- | :--- | :--- |
| 9 | `BODY` | yes, `item_feedback:thumbs_down` for the clicked item |
| 3 | `INPUT[add-feed-note-input]` | no, outbox empty |
| 2 | `BODY` | no, outbox empty |

- In the 3 runs with focus on the input, the click on the item row had already triggered the effect and its timer had fired.
- In the 2 runs with `BODY` and no vote, the timer fired between the focus check and the key press.
- In no run did the vote go to the wrong item, and the drawer was open in all 14 runs.

**What the user sees**

1. Press `n` on an item (or do so at any earlier point in the session).
2. Click another item, or move to it with `j` / `k`.
3. The Feed Notes drawer opens for the new item and the cursor is in "add note". `j`, `k`, `m`, `s`, `u`, `d` and the other shortcuts are ignored until the user presses `Escape` or clicks elsewhere. After the next selection it happens again.
4. From code reading: closing the drawer with its toggle button does not stop this; the next selection opens it again. A background sync that replaces the selected item or its feed would do the same while the user is reading.

**Why it matters:** keyboard reading (`j` / `k` / `m`) is a core flow (`FR-UI-01`), and one use of `n` breaks it for the session. No data is lost or changed.

**Suggested fix**

- Open and focus only when the trigger value changes, not when `item` or `feed` changes. For example keep the last handled trigger value in a ref and return early when it is unchanged, or have `App` pass a one-shot signal that it clears.
- Decide and state in `1g` §8.2 whether the drawer stays open when the selection changes. Whichever is chosen, a selection change should not move focus into the input.

**Tests to add**

- A component test of `ReadingPane` (in the `make check` suite): raise the trigger once, then change `item`; assert the input is not focused and the drawer state matches the chosen rule. It must fail with the current effect.
- A test that a new object for the same `item` / `feed` (as a sync update produces) does not re-open the drawer or move focus.

### FT-02 — `1g-T15` presses a shortcut immediately after a click while the drawer is open, so it races the focus timer (*reproduced*)

**Where:** [`frontend/src/test/e2e/feedback_1g.spec.ts:111-116`](../../frontend/src/test/e2e/feedback_1g.spec.ts). Step 3 opens the drawer with `n` and never closes it; step 4 clicks the second item and presses `d` at once.

- **Why it matters:** `make test-e2e` fails about one run in four for a reason unrelated to the change under test. It hid nothing this time, but an intermittent red suite makes real failures easy to dismiss, and E2E is not part of `make check`.
- **Suggested fix:** once `FT-01` is fixed the race is gone and the step should pass every time; keep the step as it is, since it is the only place this path is exercised end to end, and add an assertion that focus is not in the note input after the selection. Confirm with at least 20 consecutive isolated runs and record the count in the resolution.

---

## How this was checked

- `make test-e2e` on `release/v1.0.1`: 16 of 17, failing `1g-T15` at line 113; the four earlier full runs the same day passed.
- 12 isolated runs each on the current build and on a build of the `v1.0` frontend source (table above).
- 14 runs of an instrumented copy that logged focus, drawer state and the IndexedDB outbox. The copy was removed and the tree is clean.
- The manual steps under "What the user sees" were not tried in a browser by hand; steps 1–3 follow from the instrumented runs, step 4 from the code.

---

## Resolutions

### Implemented (2026-12-08)

- **`FT-01` (Minor)** — **Fixed.** Replaced the `feedNotesOpenTrigger` effect in [`frontend/src/components/reader/ReadingPane.tsx`](../../frontend/src/components/reader/ReadingPane.tsx) (`:165-168`, `:189-219`):
  - Track the last handled trigger value in `lastHandledFeedNotesTriggerRef` initialized to `feedNotesOpenTrigger ?? 0` (so remounting `ReadingPane` after returning from another tab never replays a stale non-zero trigger).
  - Key the trigger `useEffect` strictly on `[feedNotesOpenTrigger]` (reading `Boolean(item && feed)` from `canOpenFeedNotesRef`), open the drawer and focus `feedNoteInputRef` only when `trigger > 0 && trigger !== lastHandledFeedNotesTriggerRef.current`, and clear `feedNotesFocusTimerRef` in effect cleanup.
  - Added a dedicated `[item?.id]` `useEffect` (`:189-195`) that cancels any pending focus timer and closes `feedNotesOpen` whenever the selected item changes (matching `feedMenuOpen` and `newFeedNoteText` reset behavior; sync/outbox object refreshes for the same `item.id` do not touch drawer state or focus).
  - Audited all `.focus()` calls and `*Trigger` props across `frontend/src/`; no other component had this pattern.
  - **Tests (`make check` unit suite, [`frontend/src/test/unit/feedback_1g.test.tsx`](../../frontend/src/test/unit/feedback_1g.test.tsx)):**
    - `test_ft01_feed_notes_trigger_opens_once_and_item_switch_closes_without_stealing_focus` (covers `n` trigger opening & focusing, item switch closing drawer without focusing `<input>`, same-tick trigger → item switch cancelling the pending timer, and a subsequent `n` press opening & focusing again).
    - `test_ft01_sync_object_refresh_and_remount_do_not_reopen_or_steal_focus` (covers cloned `{ ...item }` / `{ ...feed }` sync refreshes while drawer is open and after manual close, plus unmount/remount with stale non-zero `feedNotesOpenTrigger`).
  - **Independent revert-proof evidence (full frontend unit suite per path):**
    1. Reverted to original buggy effect (`[feedNotesOpenTrigger, item, feed]`, no close on item switch) → failed both `test_ft01_feed_notes_trigger_opens_once_and_item_switch_closes_without_stealing_focus` (`expected <div> to be null`) and `test_ft01_sync_object_refresh_and_remount_do_not_reopen_or_steal_focus` (`Received element with focus: <input>`); restored, passed.
    2. Removed `setFeedNotesOpen(false)` from the `[item?.id]` effect → failed `test_ft01_feed_notes_trigger_opens_once_and_item_switch_closes_without_stealing_focus` (`expected <div> to be null`); restored, passed.
    3. Removed `lastHandledFeedNotesTriggerRef` dedupe and re-added `item, feed` to deps → failed both `FT-01` tests (`expected <div> to be null`, `Received element with focus: <input>`); restored, passed.
    4. Changed `lastHandledFeedNotesTriggerRef` initialization from `useRef(feedNotesOpenTrigger ?? 0)` to `useRef(0)` → failed `test_ft01_sync_object_refresh_and_remount_do_not_reopen_or_steal_focus` on remount (`expected <div> to be null`); restored, passed.

- **`FT-02` (Minor)** — **Fixed.** Kept step 4 of `1g-T15` in [`frontend/src/test/e2e/feedback_1g.spec.ts:111-127`](../../frontend/src/test/e2e/feedback_1g.spec.ts) exercising item selection immediately followed by `d`, and added explicit assertions that `feed-notes-drawer` is closed and `document.activeElement` is not `add-feed-note-input` after selecting `item1`, plus assertions that pressing `n` on `item1` opens the drawer and focuses `add-feed-note-input`.
  - **Consecutive isolated E2E runs (`playwright test src/test/e2e/feedback_1g.spec.ts --repeat-each=20`):** **20 / 20 passed** (0 failures, 1.9m total, 5.2–5.5 s per run).

### Docs Synced

- [`docs/design/1g-feedback-and-evaluation.md`](../design/1g-feedback-and-evaluation.md) §8.2: documented that the Feed Notes drawer closes when selecting a different item and that `n` is a one-shot trigger that never re-opens or steals focus on item change, sync refresh, or remount (`FT-01`).
- [`docs/review-checklist.md`](../review-checklist.md): added recurring browser-client failure class **`B8`** (*One-shot UI triggers re-firing on reactive entity updates*).
- [`docs/README.md`](../README.md): updated this review's row to `Addressed (2026-12-08) — awaiting verification`.

### Verification Runs

- **`make check`** (exit `0`):
  - Backend: `ruff check`, `ruff format --check`, `mypy` clean; **577 passed** (12 deselected), total coverage **90%**, all critical core modules meet `>= 90%`.
  - Client runner: **32 passed**, coverage **95%**.
  - `eval-hhem`: **2 passed, 1 skipped**.
  - Frontend: `eslint`, `prettier --check`, `tsc --noEmit` clean; **129 passed** across 16 test files, total core coverage **89.75%** lines / **89.95%** branches; all `CRITICAL_90` and `CORE_80` gates passed.
- **Isolated `1g-T15` stability loop** (`--repeat-each=20`): **20 / 20 passed** (1.9m).
- **`make test-e2e`** (exit `0`): **17 / 17 passed** (1.1m).

---

## Verification pass (2026-12-08)

- **Verifier**: Claude Code (Opus 5.5), on `review/1g-t15-flaky-feed-notes-focus` at `9c0f92b`. No code was changed; every revert was restored and the tree is clean.
- **`make check`**: exit `0`. Backend 577 passed (12 deselected), 89.58% total, all critical modules ≥ 90%. Client runner 32 passed, 94.87%. `eval-hhem` 2 passed, 1 skipped. Frontend 129 passed in 16 files, 89.75% lines / 89.96% branches; both gates passed. The test counts match the resolution notes.
- **`make test-e2e`**: exit `0`, 17 passed.
- **Stability:** `playwright test src/test/e2e/feedback_1g.spec.ts --repeat-each=25`: 25 of 25 passed. Before the fix the same test failed 3 of 12 and 5 of 14.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `FT-01` (Minor) | ✅ resolved | The trigger effect now depends on `feedNotesOpenTrigger` only and skips a value it has already handled; a separate `[item?.id]` effect closes the drawer on selection change. Selecting an item, a refreshed `item` / `feed` object, and a remount no longer open the drawer or move focus. |
| `FT-02` (Minor) | ✅ resolved | The E2E step is unchanged and now asserts that the drawer is closed and focus is not in the note input after the selection, and that `n` opens and focuses it. With the pre-fix `ReadingPane.tsx` restored, the test fails at `feedback_1g.spec.ts:113` on the first run (drawer count), so the failure is now deterministic rather than intermittent. |

**Revert checks (each against the full frontend unit suite, one path at a time).**

| Reverted path | Result |
| :--- | :--- |
| `setFeedNotesOpen(false)` in the `[item?.id]` effect | fails `test_ft01_feed_notes_trigger_opens_once_and_item_switch_closes_without_stealing_focus` |
| handled-trigger check (`trigger === lastHandledFeedNotesTriggerRef.current`) | fails `test_ft01_sync_object_refresh_and_remount_do_not_reopen_or_steal_focus` |
| handled-trigger check removed and `item, feed` back in the deps (the original bug) | fails both `FT-01` tests |
| `useRef(feedNotesOpenTrigger ?? 0)` → `useRef(0)` (remount) | fails the sync-refresh / remount test |
| the `focus()` call | fails both `FT-01` tests |
| `item, feed` added back to the deps, handled-trigger check kept | suite stays green. Expected: the check alone prevents the replay, so this edit does not bring the bug back. |
| timer cancel in the `[item?.id]` effect | suite stays green. See observation 1. |
| `canOpenFeedNotesRef` guard | suite stays green. See observation 2. |

**Docs and drift.** `1g` §8.2 states that the drawer closes on selection change and that `n` is one-shot; `review-checklist.md` has `B8`; `docs/README.md` has one row for this review. No untracked files.

### Observations (no follow-up)

1. The resolution says the first `FT-01` test covers "same-tick trigger → item switch cancelling the pending timer". Removing that cancel leaves the test green. The cancel has no visible effect: when the item changes the drawer closes, the input unmounts, and the timer's `focus()` call does nothing. The line is harmless; the claim that it is tested is not accurate.
2. The `canOpenFeedNotesRef` guard (pressing `n` when the item has no feed loaded) has no test. `App` already ignores `n` without a selected item, and the drawer renders only when a feed exists, so the worst case is the drawer appearing, unfocused, once the feed arrives.

**Behaviour change to be aware of:** the Feed Notes drawer now closes whenever a different item is selected. Before, it stayed open (and took focus). This is the rule the report asked to be decided, and it is recorded in `1g` §8.2.

**Status:** `Verified (2026-12-08)`. Ready for the project owner's approval decision.

**Owner approval (2026-12-08):** the project owner approved the `FT-01` / `FT-02` fix and its merge to `main`.
