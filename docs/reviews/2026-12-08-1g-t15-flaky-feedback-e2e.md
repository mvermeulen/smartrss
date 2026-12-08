# Bug Report — Flaky E2E Test `1g-T15`: the Feed Notes Drawer Steals Keyboard Focus After Any Item Selection

- **Date**: 2026-12-08
- **Scope**: `main` at `9eec35b` (tag `v1.0.1`). Found while running `make test-e2e` for the `v1.0.1` release.
- **Checked against**: [`1g` design](../design/1g-feedback-and-evaluation.md) §8.2 (Feed Notes drawer, `n` shortcut) and [`1c` design](../design/1c-client-ui-and-offline-shell.md) §10.6 (keyboard shortcuts).
- **Reviewer**: Claude Code (Opus 5.5), at the project owner's request. The reviewer did not change any code.
- **Finding prefix**: `FT-`
- **Status**: `Open` — for Antigravity (`address-review-findings`).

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
