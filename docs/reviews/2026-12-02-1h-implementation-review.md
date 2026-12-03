# `1h` Implementation Review — Digests, Newsletters & Podcast Show Notes

- **Date:** 2026-12-02
- **Scope:** `milestone/1h` at `4d54def` (implementation commit), on top of the approved design at `a220ed2`. Base is `main` at `9cd284e`. The branch diff `main...milestone/1h` touches 79 files, +16,768 / −302, including the design, its review, and the investigation-era docs. The implementation is the single commit `4d54def`. This is a committed branch diff, so there is no process deviation.
- **Specs checked:**
  - the [`1h` design](../design/1h-digests-newsletters-and-podcasts.md) (Approved 2026-12-02);
  - the [`1h` design review](2026-12-02-1h-design-review.md) (`HD-01`–`HD-11`, `HD-04-F1`, `1h-Q1`–`Q3`, `Q-4`, `Q-5`);
  - `requirements.md` §4.8 (`FR-DIG-01`–`09`) and the §6 exit criteria;
  - `data-model.md` and `architecture.md`;
  - ADRs 0001, 0003, 0004, 0005 and 0006;
  - the [review checklist](../review-checklist.md).
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** `Verified (2026-12-02)` — pass 1: 5 of 7 resolved, follow-ups `HI-02-F1`, `HI-05-F1`; pass 2: both resolved; owner approved the implementation 2026-12-02

## Review outcome

**What's solid**:
- **`HD-01` scope fixes are in place.**
  - All 13 `research_sources` sites state their `entry_id` scope.
  - Both `ON CONFLICT` upserts pass the matching `index_where`, and entry-mode upserts are sorted by `canonical_source_url` (`C10`).
  - Sync hydration partitions item-level and entry-level rows in one chunked query.
  - The `reap_stale_leases` dead-letter recovery query and `handle_reaped_research_dead_letter` both skip entry-scoped jobs.
- **`HD-02` carry-forward happens at commit time.**
  - `enrich_item` re-reads the current `digest_entries` and the entry IDs with `ok` sources inside the Step 4 `Item FOR UPDATE` transaction.
  - The barrier test (`on_before_commit_lock`) commits a concurrent Dig Deeper result between the LLM calls and the commit, then shows that result survives.
- **The trust boundary for per-entry scoring holds.**
  - The LLM sees only `E0`..`E11`, bare domains, and nonce-fenced, escaped text.
  - `extract_and_validate_digest_batch` enforces an exact ID bijection.
  - The recursive parse-split and the `Y-10` halving ladder are bounded and end in the right error classes: `EnrichmentParseError` consumes an attempt, and only `LLMConfigOverflowError` opens the breaker.
- **The splitter and teaser detector are accurate on production data.** I ran the shipped `extract_digest_entries` on the 64 exported production digests from X-1:
  - splitting: 9 of 16 counts exact, every count within ±1, sum |Δ| = 7, the same as X-1;
  - `detect_feed_teaser_truncation`: 6 of 6 LWiAI teasers (#341–#346) flagged and 0 of 58 false positives.

  I also ran `detect_page_paywall_markers` on the real pages fetched today. It returns `True` for paid #344 and #346 (matching "Continue reading this post for free" and "Claim my free post") and `False` for free #348 and #349.
- **Isolation and caps.**
  - The digest sanitizer, the paywall detector and discovery link extraction run only inside `extract/runner.py` (`HD-05`).
  - `html_ops.py` is iterative, depth-capped, and reserves closing tags against the byte cap.
  - Discovery uses `SafeHttpClient` for every hop and `feedparser.parse(io.BytesIO(...))` off the event loop.
- **Side-effect LWW stamping (`HD-06`)** works on all three paths: online `PATCH` (one monotonic timestamp for both fields), `sync/push` (`merge_feed_field` with the mutation's `effective_ts`), and the client fold in `applyOutboxToFeed`. The `[A, B]` / `[B, A]` permutation test is real-PG.
- **Gates.**
  - `make check` passes: 445 backend tests at 91.27 % coverage, all 36 critical modules at ≥ 90 %, 32 client-runner tests, and 100 frontend tests.
  - `make test-e2e` passes: 13 tests, including `digest_1h.spec.ts`.

**Main risks**:
- **A coverage refresh during an embedding outage permanently erases earlier matches** (`HI-01`).
- **A failed Dig Deeper re-fetch still makes an LLM call** (`HI-02`).
- **Tests miss two exit-criteria flows:**
  - The `HD-01` commit-time scope fix can be removed without any test failing, and the static guard can't catch it (`HI-03`).
  - Two exit-criteria rows in the test matrix are only partly covered (`HI-04`).

| Severity | Count | IDs |
| :--- | ---: | :--- |
| Blocker | 0 | — |
| Major | 0 | — |
| Minor | 5 | `HI-01`–`HI-05` |
| Nit | 2 | `HI-06`, `HI-07` |

**Recommendation:** no Blocker or Major. `HI-01`, `HI-02` and `HI-03` should be fixed before approval: two are reproduced behaviour bugs, and the third is a missing regression test for a fix the design review required. `HI-04` and `HI-05` are cheap and should be fixed in the same pass. The Nits are optional.

---

## Minor

### HI-01 — `refresh_digest_coverage` during an embedding outage erases earlier embedding matches

- **Where:** `backend/src/smartrss/worker/stages/enrich_digest_entry.py:138` and `:884–893`.
- **Problem:**
  - `compute_digest_coverage_matches` creates a key in `candidates_by_entry` for every editorial entry, so every entry appears in the returned map, even when Signal 2 never ran.
  - `run_refresh_digest_coverage` then replaces each entry's whole `also_in_feeds` with that map: `if eid not in matches_by_entry: continue` never skips an entry.
  - Signal 2 is skipped when the embed breaker is open, when `embed()` raises, or when `clustering_enabled` is false. In each case the refresh rewrites every entry to exact-URL matches only, deletes the embedding matches found by `enrich_item` or by pass 1, and emits an `item` upsert.
  - This contradicts §5.2: "degrades gracefully … keeps Signal 1 exact-URL matches". Degrading should mean *not adding* new embedding matches, not deleting the ones already stored.
- **Failure scenario:**
  1. Pass 1 at +12 h stores the "Also in Database Internals Blog" match (similarity 0.91).
  2. At +48 h Ollama is restarting, so the embed breaker is open.
  3. Pass 2 runs, `also_in_feeds` becomes `[]`, and the change syncs to every client.
  4. No pass 3 exists, so the match is gone for good.

  The +48 h pass is the one most likely to coincide with a model swap or a host reboot.
- **Evidence:** verified by reproduction. In a copy of `1h-T07`, after the existing two `ok_llm` refreshes, I ran a third refresh with `_StubDigestLLMAdapter(embed_fail=True)`:
  - result: `embed_skipped=True`, `entries_updated=1`, `e_sem.also_in_feeds == []`;
  - assertion "embedding outage refresh erased prior embedding match" failed.

  The temporary test was deleted.
- **Fix:**
  - **Invariant:** *a refresh may only replace matches of a signal that actually ran in that refresh; matches from a skipped signal are kept as stored.*
  - **Mechanism:** have the matcher report which signals ran. When Signal 2 was skipped, merge the new exact-URL candidates with the entry's stored `embedding` matches, re-rank, and cap, instead of overwriting. The diff gate then emits nothing when nothing changed.
  - Decide explicitly whether `clustering_enabled = false` should also preserve stored matches. I recommend yes: the toggle stops *new* embedding work.
  - **Regression test:** extend `1h-T07` with the outage refresh above, asserting that `e_sem` keeps its embedding match and that `sync_state.current_seq` is unchanged. Also test the `embed_breaker_open=True` path.

### HI-02 — A failed Dig Deeper re-fetch still makes an `enrich_digest_entry` LLM call

- **Where:** `backend/src/smartrss/worker/stages/mini_research.py:1584–1612`, together with `enrich_digest_entry.py:664`.
- **Problem:**
  - Entry mode chains `enrich_digest_entry` whenever `(item_id, entry_id)` has ≥ 1 `ok` row *after* the upsert.
  - When a re-run's fetch fails permanently, `Z-01` correctly keeps the earlier `ok` row. The `ok` check then succeeds on that unchanged row, and a priority-10 LLM call is queued over exactly the same sources.
  - That call writes `entry["research_context"] = output.research_context` unconditionally. Since the schema allows `null` ("sources add nothing"), a failed re-fetch can blank a good `research_context`.
  - §6.2 says "If `0` `ok` sources: does NOT enqueue … zero wasted LLM call, and any prior `ok` `research_context` is untouched", and `1h-T08`(d) requires "0 wasted LLM calls".
- **Failure scenario:**
  1. The owner clicks Dig Deeper on entry E1 and gets a good research context.
  2. A week later they click it again; the publisher returns 404.
  3. The failed row is not written over the `ok` row, but `enrich_digest_entry` runs again (2–4 s of GPU).
  4. The new non-deterministic synthesis replaces the context, possibly with `null`.
- **Evidence:** verified by reproduction. In a copy of `1h-T08/T09` I changed the re-fetch response from 500 to a permanent 404:
  - `run_mini_research` returned `sources_ok=1` (the preserved row);
  - a new `queued` `enrich_digest_entry` job for `ep_e1` appeared.

  The existing test uses HTTP 500, which is retryable: the job goes back to the queue without completing, so the chaining branch never runs. That is why the suite misses this.
- **Fix:**
  - **Invariant:** *`enrich_digest_entry` is chained only when this run changed the entry's `ok`-source set or content; that is, when the entry's `ok`-source fingerprint after the upsert differs from the fingerprint taken in Step 1.*
  - Optionally, `enrich_digest_entry` should not replace a non-null `research_context` with `null`. This mirrors the item-level `TR-02` behaviour.
  - **Regression test:** the 404 re-fetch variant, asserting that no new `enrich_digest_entry` job is queued and that `research_context` is unchanged. Add a positive case: a re-fetch that returns *new* `ok` content still chains.

### HI-03 — The `HD-01` commit-time fingerprint scope is untested, and the static guard cannot fail for it

- **Where:**
  - `backend/src/smartrss/worker/stages/enrich_item.py:1876`, the Step 4 `research_sources_fingerprint` query, site #8 in the design's §3.1 table;
  - `backend/tests/unit/test_1h_digest_domain.py:1009` (`test_1h_t08_static_research_source_entry_id_scope_guard`).
- **Problem:**
  - Removing `ResearchSource.entry_id.is_(None)` from the Step 4 query leaves the **full backend suite green (445 passed)**.
  - The static guard checks at *function* granularity. Any scope token anywhere in `run_enrich_item` (Step 2 has one, and so does the carry-forward query) satisfies it for every query in the function.
  - With the predicate gone, a Dig Deeper that commits during a 20–55 s digest enrichment changes the commit-time fingerprint and forces a full re-enrichment (`rerun`). That is exactly the `HD-01`/`HD-02` waste the design closed.
  - The `HD-02` barrier test commits an entry-level `ok` source mid-flight, but it never asserts that no rerun was queued.
- **Evidence:** verified by revert. I deleted the line, ran the three `test_1h_*` files (24 passed) and the full suite (445 passed), then restored the file and confirmed with `git status`.
- **Fix:**
  - In the `HD-02` barrier test, assert that `outcome_2.rerun_enqueued is False` and that no new `enrich_item` job exists for the item. Check that this fails with the predicate reverted.
  - Make the static guard check each `select(ResearchSource…)`, `insert(ResearchSource)` and `update(ResearchSource…)` *call expression* (AST `Call` nodes), requiring a scope token within that call or a `# research_source_scope:` marker on its line.
  - **Invariant for the guard:** *every individual `ResearchSource` statement carries its own scope.* Prove it by reverting one of the two `run_enrich_item` sites and seeing the guard fail.

### HI-04 — Two exit-criteria rows in the test matrix are only partly covered (`1h-T14`, `1h-T16`)

- **Where:**
  - `backend/tests/integration/test_1h_sync_fts_api_cli.py:805`;
  - `frontend/src/test/e2e/digest_1h.spec.ts`.
- **Problem:**
  - **`1h-T14` restore drill:** the test only checks that `scripts/restore-drill.sh` exists and contains `pg_restore`. The design requires showing that `feeds.content_kind`, `items.enclosure_url`, `item_enrichments.digest_entries`, `digest_teaser_kind` and `research_sources.entry_id` survive a backup and restore (`T9`).
  - **`1h-T16` E2E:** the spec covers the Digest tab, filters, the "Also in" jump, the teaser banner, offline reload and offline suggestion acceptance. Three flows from the §10.3 row are missing:
    - (a) discovering a beehiiv feed from a site URL and subscribing in Digest mode (the test only checks that the "Discover Feed" button is visible);
    - (b) triggering Dig Deeper online and seeing the entry's `research_context` render;
    - (c) offline local search finding a digest sub-story.

    These are the §6 exit-criterion flows for `FR-DIG-05`, `FR-DIG-07` and `FR-STATE-04`.
- **Evidence:** found by code reading. I confirmed `make test-e2e` passes: 13 tests.
- **Fix:**
  - **`1h-T14`:** add the five digest columns to the restore-drill integration assertion, using the same pattern as the existing `1f`/`1g` drill checks.
  - **`1h-T16`:** extend the E2E spec with (a), against a mock HTTP site served by `e2e_backend.py`; (b), with a stubbed fetch and LLM; and (c), searching offline for a headline that appears only in `digest_entries`.

### HI-05 — Feed discovery ignores the per-request timeout, and the wall timeout throws away feeds it already verified

- **Where:** `backend/src/smartrss/feeds/discovery.py:39`, `:277`, `:339` and `:377`.
- **Problem:**
  - `DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS = 8.0` is defined but never passed to `http_client.fetch(...)`, which accepts `total_timeout`. §2.5 and §7.1 specify an 8 s per-fetch timeout.
  - One stalling probe can therefore use the whole 15 s budget.
  - When `asyncio.timeout(15)` fires, the outer `except TimeoutError` raises `FeedDiscoveryUnreachableError` (HTTP 502) and discards the `discovered` list, even if a valid feed was already verified.
- **Failure scenario:**
  1. A WordPress site's `<link rel="alternate">` feed verifies in 1 s.
  2. The next probe, the generic fallback `/atom.xml`, hangs behind a slow CDN.
  3. At 15 s the user gets "Unable to reach … timed out" (502) instead of the feed already found.
- **Evidence:** found by code reading.
- **Fix:**
  - **Invariant:** *each discovery fetch is bounded by the per-request timeout, and reaching the overall deadline returns the candidates verified so far, raising 502 only when the input URL itself was unreachable.*
  - Pass `total_timeout=min(8.0, remaining)` and catch the deadline around the probe loop.
  - **Regression test:** a mock transport whose second candidate stalls returns the first candidate, not a 502.

---

## Nit

### HI-06 — The paywall detector gathers text out of document order

- **Where:** `backend/src/smartrss/extract/html_ops.py:269–282`.
- **Problem:**
  - The detector appends `elem.text`, then appends the children's `tail` text in *reverse* order, before visiting the children.
  - A marker phrase split across inline elements, such as `Continue reading <b>this post</b> for free`, is therefore joined out of order and missed.
  - Single-node markers work, and so do today's real Substack pages (verified above).
- **Fix:** collect text with the same enter/exit traversal the sanitizer uses: text on enter, tail on exit. Add a fixture where the CTA phrase spans an inline tag.

### HI-07 — `enrich_digest_entry` doesn't re-check `content_kind` at commit time

- **Where:** `backend/src/smartrss/worker/stages/enrich_digest_entry.py:583–676`.
- **Problem:**
  - Step 1 decides between podcast and digest behaviour from `feed.content_kind`.
  - If the owner switches the feed from `podcast` to `article` during the LLM call, Step 3 still patches the entry. It rewrites the `gist` with `gist_source = "dig_deeper"`, even though digest mode is off.
  - This is harmless for display, because the next full enrichment of an `article` item writes `digest_entries = NULL`.
- **Fix:** re-read `Feed.content_kind` in Step 3 and complete as `skipped` when it is no longer `digest` or `podcast`. A test is optional.

---

## Spec conformance and test-matrix mapping

| Row | Status |
| :--- | :--- |
| `1h-T01` | ✅ Real-PG partial indexes, plus the `1f` item-level upsert after `0009`. The round-trip test asserts `seq == 6`. |
| `1h-T02` | ✅ Subprocess sanitizer, paywall detection, and the short-extraction fallback keeping `page_paywall_detected`. |
| `1h-T03` | ✅ Fixtures for 4 publishers. Also checked on production data (above). |
| `1h-T04` | ✅ |
| `1h-T05` | ✅ |
| `1h-T06` | ✅ The barrier test exists. It doesn't assert the absence of a rerun (`HI-03`). |
| `1h-T07` | ⚠️ The outage test covers the *first* enrichment, not a refresh after earlier embedding matches (`HI-01`). |
| `1h-T08` | ⚠️ (d) uses retryable HTTP 500, which never reaches the chaining branch (`HI-02`). (g) guard granularity (`HI-03`). |
| `1h-T09` | ✅ Lock order is checked by SQL statement order rather than a barrier between lock acquisitions. That is acceptable here: this path takes only one item lock per transaction. |
| `1h-T10` | ✅ No test for a stalled probe (`HI-05`). |
| `1h-T11`–`1h-T13` | ✅ |
| `1h-T14` | ⚠️ Restore drill not exercised (`HI-04`). |
| `1h-T15` | ✅ |
| `1h-T16` | ⚠️ Discovery, online Dig Deeper and offline digest search are missing (`HI-04`). |
| `1h-T17` | Not re-run by the reviewer. The production worker shares the GPU, and the implementer's run is recorded in design §12. |
| `1h-T18` | ✅ |

Deviations from the design that are not written back: none beyond those listed above. The status headers (design, `docs/design/README.md`, `docs/README.md`, `AGENTS.md`, `README.md`) consistently say "In Implementation Review".

## Verification performed

- **`make check`:** exit 0.
  - `ruff` and `mypy` clean;
  - **445 passed**, 6 deselected (live), total coverage **91.27 %**;
  - critical gate: **36/36 ≥ 90 %** (`domain/digest.py` 92.71 %, `extract/html_ops.py` 96.29 %, `feeds/discovery.py` 94.50 %, `worker/stages/enrich_digest_entry.py` 90.30 %);
  - client runner: 32 passed, 94.87 %;
  - frontend: 100 passed across 12 files; all critical and core gates pass.
- **`make test-e2e`:** exit 0, **13 passed** (46.9 s).
- **`HI-01` reproduction:** a temporary copy of `1h-T07` with an outage refresh. It failed as predicted, with `e_sem.also_in_feeds == []`. The file was deleted.
- **`HI-02` reproduction:** a temporary copy of `1h-T08/T09` with a 404 re-fetch. A new `queued` `enrich_digest_entry` job appeared. With the original HTTP 500, the job is retried rather than completed, so no chaining happens. The file was deleted.
- **`HI-03` revert:** removed `entry_id.is_(None)` at `enrich_item.py:1876`:
  - `test_1h_*` files: 24 passed;
  - full suite: 445 passed;
  - restored from a scratchpad copy, and `git status` was clean.
- **Production-data checks** (exports in the git-ignored `experiments/digest/data/`, read-only):
  - `extract_digest_entries` against `ground_truth.json`: 9 of 16 exact, sum |Δ| = 7;
  - `detect_feed_teaser_truncation`: 6 of 6 teasers, 0 of 58 false positives;
  - `detect_page_paywall_markers` on 4 real LWiAI pages fetched 2026-12-02: paid #344 and #346 `True`, free #348 and #349 `False`.

  The fetched pages stay in the session scratchpad only.

---

## Resolutions (2026-12-02)

All 7 findings (`HI-01`–`HI-05` Minor, `HI-06`–`HI-07` Nit) have been fixed on branch `milestone/1h` with independent revert-proven regression tests and full coverage verification:

- **`HI-01` (Minor)** — Fixed. `compute_digest_coverage_matches` now tracks `signal2_ran` explicitly and sets `embed_skipped = not signal2_ran` whenever Signal 2 did not complete (`LLMAdapterError`, `embed_breaker_open=True`, or `clustering_enabled=False`; `backend/src/smartrss/worker/stages/enrich_digest_entry.py:200-313`). In `run_refresh_digest_coverage`, whenever `embed_skipped` is `True`, freshly computed Signal 1 exact-URL matches are merged with each entry's previously stored Signal 2 `embedding` matches and re-ranked/capped via `rank_coverage_matches`, so skipped refreshes never erase earlier embedding matches or emit spurious `item` upserts (`enrich_digest_entry.py:926-977`). Decided explicitly that `clustering_enabled=False` preserves stored matches (stopping new embedding work without wiping history).
  - **Test:** `test_hi01_refresh_digest_coverage_preserves_embedding_matches_when_signal2_skipped` (`backend/tests/integration/test_1h_digest_pipeline.py`) covering all three skip paths (`embed_fail=True`, `embed_breaker_open=True`, and `clustering_enabled=False`) alongside a Signal 1 exact-URL match and `sync_state.current_seq` stability.
  - **Evidence:** Reverted `enrich_digest_entry.py` to `4d54def` → test FAILED (`assert out_outage.entries_updated == 0` failed with `1 == 0`, erasing the stored embedding match); restored → PASSED. All fixed lines (`200-313`, `926-977`) covered (`enrich_digest_entry.py` `90.11%`).

- **`HI-02` (Minor)** — Fixed on both paths.
  1. In `backend/src/smartrss/worker/stages/mini_research.py` (entry mode): Step 1 snapshots `pre_entry_ok_fp` via `compute_research_sources_fingerprint` over `(item_id, entry_id, fetch_status='ok')` (`mini_research.py:1018-1041`), and Step 3 chains priority-10 `enrich_digest_entry` ONLY when `post_entry_ok_rows` is non-empty AND `post_entry_ok_fp != pre_entry_ok_fp` (`mini_research.py:1606-1635`). Permanent 404/410 re-fetches where `Z-01` preserves the prior `ok` source now queue zero `enrich_digest_entry` jobs; re-fetches returning updated `ok` content continue to chain cleanly.
  2. In `backend/src/smartrss/worker/stages/enrich_digest_entry.py:699-702`: when `call_result.output.research_context is None`, an already non-null `entry["research_context"]` is preserved instead of blanked.
  - **Test:** `test_hi02_failed_404_refetch_skips_llm_and_preserves_research_context` (`backend/tests/integration/test_1h_digest_pipeline.py`) testing (1) permanent HTTP 404 re-fetch → `queued_ede == []` + `Z-01` row preserved, (2) positive HTTP 200 updated-content re-fetch → chains `enrich_digest_entry`, and (3) `research_context=None` synthesis preserving existing non-null `research_context`.
  - **Evidence:** Independently revert-proven on BOTH paths: (a) reverted `mini_research.py` → FAILED (`assert queued_ede == []` found 1 queued job); (b) disabled non-null preservation guard in `enrich_digest_entry.py` → FAILED (`assert None == 'Existing high-value primary context.'`); restored → PASSED. Fixed lines covered in both modules (`mini_research.py` `94.98%`, `enrich_digest_entry.py` `90.11%`).

- **`HI-03` (Minor)** — Fixed on both runtime and static guards.
  1. Extended the `HD-02` barrier test `test_1h_t05_t06_enrich_digest_parse_split_overflow_hd11_and_hd02_carry_forward` (`backend/tests/integration/test_1h_digest_pipeline.py:646-660`) to assert `outcome_2.rerun_enqueued is False` and zero queued `enrich_item` jobs after an entry-level `ResearchSource` commits mid-flight.
  2. Rewrote `test_1h_t08_static_research_source_entry_id_scope_guard` (`backend/tests/unit/test_1h_digest_domain.py:1009-1097`) to walk AST `Call` nodes (`select`/`delete`/`update`/`pg_insert`/`insert`) referencing `ResearchSource`, ascending to each individual chained SQLAlchemy expression and requiring an explicit `entry_id` filter/conflict predicate or `# research_source_scope:` marker per call (checking `>= 16` individual calls; added explicit `# research_source_scope: entry_id` on `mini_research.py:1437`'s multi-statement upsert builder).
  - **Evidence:** Temporarily deleted `ResearchSource.entry_id.is_(None)` at `backend/src/smartrss/worker/stages/enrich_item.py:1876` → BOTH tests FAILED immediately (`test_1h_t08_static_research_source_entry_id_scope_guard` flagged `enrich_item.py:1870`, and `test_1h_t05_t06_...` failed `assert outcome_2.rerun_enqueued is False` with `True is False`); restored → BOTH PASSED.

- **`HI-04` (Minor)** — Fixed for both `1h-T14` and `1h-T16`.
  1. **`1h-T14` restore drill**: Added `test_hi04_1h_t14_restore_drill_preserves_digest_columns` (`backend/tests/integration/test_1h_sync_fts_api_cli.py`) which seeds a podcast feed/item/enrichment/entry-scoped `ResearchSource`, runs real `pg_dump -Fc` against `db-test`, runs `scripts/restore-drill.sh` (`[restore-drill] PASS`, `research_sources=1`), and restores into an inspectable temp DB via `pg_restore` asserting exact preservation of all 5 columns (`feeds.content_kind`, `items.enclosure_url`, `item_enrichments.digest_entries`, `item_enrichments.digest_teaser_kind`, and `research_sources.entry_id`).
  2. **`1h-T16` E2E**: Extended `frontend/src/test/e2e/digest_1h.spec.ts` (plus `complete-entry-dig-deeper` helper in `e2e_backend.py` / `helpers.ts`) to cover all three missing flows: (a) discovering a beehiiv feed from a site URL and subscribing in Digest mode (verified persisted in PostgreSQL — this also caught and fixed a real bug in `frontend/src/components/feeds/FeedManagerView.tsx` where `handleAddFeed` previously sent `discover: true` even for already-discovered or direct feed URLs instead of only bare site URLs per §9); (b) triggering per-entry Dig Deeper online, verifying the real `mini_research` job in PostgreSQL, completing synthesis, syncing, and asserting `research_context` + source pill render; and (c) offline local search matching `"NVMe"` (a term appearing exclusively inside `digest_entries`).

- **`HI-05` (Minor)** — Fixed. `discover_feeds` (`backend/src/smartrss/feeds/discovery.py:277-395`) now tracks a monotonic wall deadline (`DISCOVERY_WALL_TIMEOUT_SECONDS`), passes `total_timeout=min(DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS, remaining)` (wrapped in `asyncio.timeout(...)`) on both the initial fetch and every candidate probe, raises `FeedDiscoveryUnreachableError` (502) only if the input URL itself is unreachable/times out, and breaks out of the probe loop returning all candidates already verified if a secondary probe stalls or the wall deadline expires.
  - **Test:** `test_hi05_discovery_per_request_timeout_and_partial_results_on_wall_deadline` (`backend/tests/boundary/test_1h_extract_and_discovery.py`).
  - **Evidence:** Reverted `discovery.py` to `4d54def` → test FAILED (`FeedDiscoveryUnreachableError: Feed discovery timed out` discarding the verified fast feed); restored → PASSED. Fixed lines covered (`discovery.py` `93.55%`).

- **`HI-06` (Nit)** — Fixed. Rewrote `detect_page_paywall_markers` (`backend/src/smartrss/extract/html_ops.py:258-296`) to use an iterative enter/exit stack (appending `elem.text` on enter and `elem.tail` on exit in strict document order, preserving parent tail text after skipped `<nav>`/`<aside>` siblings).
  - **Test:** `test_hi06_paywall_detector_preserves_document_order_across_inline_tags` (`backend/tests/unit/test_1h_digest_domain.py`) testing paywall CTAs split across `<b>`/`<em>`/`<span>` and skipped `<nav>`/`<aside>` tags.
  - **Evidence:** Reverted `html_ops.py` to `4d54def` → test FAILED (`assert False is True` on `Continue reading <b>this post</b> for free`); restored → PASSED. Fixed lines covered (`html_ops.py` `96.20%`).

- **`HI-07` (Nit)** — Fixed. Step 3 of `run_enrich_digest_entry` (`backend/src/smartrss/worker/stages/enrich_digest_entry.py:596-628`) re-reads `Feed.content_kind` under the commit transaction and completes the job as `skipped` without patching `digest_entries` or emitting `sync_changes` when the feed has reverted to `'article'` mid-flight.
  - **Test:** `test_hi07_enrich_digest_entry_rechecks_content_kind_at_commit` (`backend/tests/integration/test_1h_digest_pipeline.py`).
  - **Evidence:** Reverted `enrich_digest_entry.py` to `4d54def` → test FAILED (`assert 'ok' == 'skipped'`, overwriting podcast gist despite revert to article); restored → PASSED. Fixed lines covered (`enrich_digest_entry.py` `90.11%`).

### Post-Fix Verification Summary (2026-12-02)
- **`make check`**: **PASS**
  - `ruff check` / `ruff format --check` (162 files) & `mypy src` (82 files): clean.
  - Backend: **451 passed** (6 live deselected), total branch+line coverage **91.26%** (`>= 80%`).
  - Critical coverage gate: **36 / 36 modules `>= 90%`** (lowest: `enrich_digest_entry.py` `90.11%`, `poll_feed.py` `90.25%`; `domain/digest.py` `92.71%`, `extract/html_ops.py` `96.20%`, `feeds/discovery.py` `93.55%`, `mini_research.py` `94.98%`).
  - Client-runner: **32 passed**, coverage **94.87%**.
  - Frontend: `eslint`, `prettier --check`, `tsc --noEmit` clean; **100 passed** across 12 test files (`90.78%` lines), all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed.
- **`make test-e2e`**: **PASS** — **13 passed** in 53.3s (including expanded `digest_1h.spec.ts` covering beehiiv discovery + Digest subscribe, online per-entry Dig Deeper + `research_context`, and offline sub-story search).

---

## Verification pass (2026-12-02)

- **Verifier:** Claude Code (Opus 5.5), fresh pass over fix commit `7c5ad17` on `milestone/1h`.
- **Result:** 5 of 7 resolved; 2 partially resolved, with follow-ups `HI-02-F1` (Minor, a regression introduced by the `HI-02` fix) and `HI-05-F1` (Nit, a fix path with no test).

### Gates

- **`make check`:** exit 0.
  - Backend: 451 passed, 6 live deselected. This matches the resolution's count: the 445 tests from the review plus 6 new regression tests. Total coverage 91.26 %.
  - Critical gate: 36 / 36. Relevant modules: `enrich_digest_entry.py` 90.11 %, `mini_research.py` 94.98 %, `discovery.py` 93.55 %, `html_ops.py` 96.20 %, `domain/digest.py` 92.71 %.
  - Runner: 32 passed, 94.87 %. Frontend: 100 passed; critical and core gates OK.
- **`make test-e2e`:** exit 0, 13 passed, including the expanded `digest_1h.spec.ts`.

### Per-finding verdicts

Each revert was done by copying the file to the scratchpad, making a minimal edit that disables one fixed path, running the cited test with `-k`, then restoring and confirming `git diff --quiet`. The tree was clean after every case.

| Finding | Verdict | Evidence |
|---|---|---|
| `HI-01` (Minor) | ✅ resolved | `run_refresh_digest_coverage` merges stored `embedding` matches whenever `embed_skipped` (now `not signal2_ran`, so it also covers the breaker-open and `clustering_enabled=False` paths). Revert (`if embed_skipped:` → `if False:`): `test_hi01_…` **fails**; restored, it passes. Invariant met: a refresh replaces only the matches of a signal that ran. Note: with `clustering_enabled=False`, stored embedding matches are now kept indefinitely. That is a reasonable choice, recorded only in the resolution notes. |
| `HI-02` (Minor) | ⚠️ partially resolved | The original 404 reproduction no longer chains a job. Path (a), the fingerprint gate (`should_chain_entry_enrich = True`): `test_hi02_…` **fails**. Path (b), the non-null `research_context` preserve (`if True or …`): **fails**. Both pass when restored. **But the fingerprint gate opens a new route to a permanently empty `research_context`; see `HI-02-F1`.** |
| `HI-03` (Minor) | ✅ resolved | With `ResearchSource.entry_id.is_(None)` removed at `enrich_item.py:1876`, **both** `test_1h_t05_t06_…hd02_carry_forward` (`rerun_enqueued is False`) and `test_1h_t08_static_research_source_entry_id_scope_guard` (now per call expression) fail; restored, both pass. No `select_from(ResearchSource)` or `join(ResearchSource)` forms exist in `src/` that the AST guard could miss. |
| `HI-04` (Minor) | ✅ resolved | `test_hi04_1h_t14_restore_drill_preserves_digest_columns` runs real `pg_dump -Fc`, `restore-drill.sh` and `pg_restore`, with no skip path, and asserts all 5 columns. `1h-T16` now covers discovery and Digest subscribe (checked in PG), online Dig Deeper (real `mini_research` job checked in PG; the worker's completion is simulated by `e2e_backend.py complete-entry-dig-deeper`, then sync renders `research_context` and the source pill), and offline search on an entry-only term. The `FeedManagerView` change (`discover` only for bare site URLs) matches design §9 and `1h-D06`. |
| `HI-05` (Minor) | ⚠️ partially resolved | The fix is correct by reading: every fetch gets `min(8 s, remaining)`, the initial fetch alone can 502, and the probe loop `break`s and returns the verified candidates. The per-request path is revert-proven (`probe_timeout = remaining`: `test_hi05_…` **fails**). The wall-deadline path is **not tested**; see `HI-05-F1`. |
| `HI-06` (Nit) | ✅ resolved | Reverting `html_ops.py` to `4d54def`: `test_hi06_…` **fails**; restored, it passes. |
| `HI-07` (Nit) | ✅ resolved | Revert (`if cur_feed_kind not in (…)` → `if False:`): `test_hi07_…` **fails**; restored, it passes. |

### Follow-ups

#### `HI-02-F1` (Minor) — a Dig Deeper retry after a failed synthesis never re-synthesizes

- **Location:** `backend/src/smartrss/worker/stages/mini_research.py:1606-1635`. Step 3 chains `enrich_digest_entry` only when `post_entry_ok_fp != pre_entry_ok_fp`.
- **Problem:** the fingerprint covers `(canonical_source_url, fetch_status, extracted_excerpt)`. When the first `enrich_digest_entry` fails, the entry has `ok` sources but `research_context` is still null. Failures include `EnrichmentParseError` / `LLMResponseTooLargeError` / `LLMClientError` → `fail_job_with_payload` → `failed` after `max_attempts`. When the user then clicks Dig Deeper again, the re-fetch returns the same page (or the 7-day cache hit), so the fingerprint is unchanged and **no** synthesis is queued. The story can never get a research context unless the source page itself changes. This holds even with `force_refetch=True`. The UI shows the source pills without a context, and retrying does nothing.
- **Reproduced:** a temporary integration test (since deleted):
  1. Click 1: `mini_research` with HTTP 200 chains one `enrich_digest_entry`.
  2. That job is marked `failed`.
  3. Click 2: `mini_research` with `force_refetch=True` and identical HTML leaves **0** queued `enrich_digest_entry` jobs.

  The same test **passes** against `mini_research.py` at `4d54def`, so the regression comes from the `HI-02` fix. (The original review's suggested fix — "chain only when the fingerprint changed" — was itself too narrow.)
- **Invariant for the fix:** *a Dig Deeper run must chain synthesis whenever the entry has at least one `ok` source and does not already have a `research_context` produced from the current `ok`-source set.* Skip only when the sources are unchanged **and** a context already exists for them. For example: chain if the fingerprint changed **or** the entry's `research_context` is null. Better still, store the source fingerprint that produced the context on the entry (for example `research_sources_fp`) and compare against it.
- **Regression test:** the scenario above (click → chained job fails → click again with identical content → exactly one queued `enrich_digest_entry`), plus the existing 404 case, which must still queue 0 when a context exists.
- **Related:** path (b) keeps the old `research_context` when a re-synthesis over **changed** sources returns `None`, so the context can describe v1 sources while the pills show v2. With a stored source fingerprint, the UI or the stage could tell that the context is stale. Decide alongside `HI-02-F1`.

#### `HI-05-F1` (Nit) — the wall-deadline partial-result path is untested

- **Location:** `backend/src/smartrss/feeds/discovery.py:354-355` (`if remaining <= 0: break`). Coverage reports line 355 as missing.
- **Problem:** `test_hi05_…` sets the per-request limit to 0.25 s and the wall limit to 2.0 s. The slow probe therefore always times out on its per-request limit and the loop ends normally. The wall-deadline branch never runs. Replacing the `break` with `raise FeedDiscoveryUnreachableError(...)` (the original `HI-05` behaviour of discarding verified feeds) leaves the test **green**.
- **Fix:** add a test whose wall deadline expires before a later probe starts, with a per-request limit greater than the wall limit and at least 3 candidates. Assert that the already-verified candidate is returned and that the `break` line is covered.

### Drift checks

- `docs/README.md`: a single `1h` implementation-review row; it is updated with this pass.
- The status lines agree: root `README.md` `Current Implementation`, `AGENTS.md`, and `docs/design/README.md` all say `1h` is "In Implementation Review".
- `CRITICAL_MODULES` includes `domain/digest.py`, `extract/html_ops.py`, `feeds/discovery.py` and `enrich_digest_entry.py`, matching design §10.1.
- Untracked files: only `.env.1a-1c` (old secrets; must stay out of git).

**Status:** `Addressed — verification found follow-ups (HI-02-F1, HI-05-F1)`. Hand back to Antigravity (`address-review-findings`).

---

## Follow-up Resolutions (2026-12-02)

Both verification-pass follow-ups (`HI-02-F1` Minor, `HI-05-F1` Nit) have been fixed on branch `milestone/1h` with independent revert-proven regression tests and verified line coverage:

- **`HI-02-F1` (Minor)** — Fixed.
  1. `enrich_digest_entry.py:699-705`: whenever synthesis produces a non-null `research_context`, it writes both `entry["research_context"]` and internal JSONB metadata `entry["research_sources_fp"] = cur_fp` (ignored by `build_digest_entry_dtos_from_raw` in `sync/service.py`, so zero wire/DTO churn). When synthesis returns `None`, any existing non-null `research_context` is preserved **without** advancing `research_sources_fp` (explicit decision on the *Related* note: avoids blanking verified context on a spurious local-LLM `None` while accurately keeping `research_sources_fp` at `fp_v1 != fp_v2` so a future retry over updated v2 sources still chains synthesis).
  2. `domain/digest.py:1480-1484`: `carry_forward_entry_research` carries forward `research_sources_fp` alongside `research_context` across full re-enrichments (`HD-02`).
  3. `mini_research.py:1390-1406` & `:1611-1650`: Step 3 inspects the locked entry dict (`cur_entry_dict`) and chains priority-10 `enrich_digest_entry` whenever the entry has `>= 1` `ok` source and does **not** already have a non-null `research_context` whose `research_sources_fp == post_entry_ok_fp` (for legacy/pre-fingerprint rows without `research_sources_fp`, falls back to `has_research_context and post_entry_ok_fp == pre_entry_ok_fp`). Retrying Dig Deeper after a failed synthesis (with identical HTML or cache hit) or after a stale v1 context over v2 sources now always chains synthesis, while permanent 404 re-fetches after successful synthesis still queue `0` jobs.
  - **Test:** `test_hi02_f1_retry_after_failed_synthesis_and_fingerprint_tracking` (`backend/tests/integration/test_1h_digest_pipeline.py`) covering: (1) click → HTTP 200 → chained `enrich_digest_entry` marked `failed` → click again with `force_refetch=True` and identical HTML → queues 1 `enrich_digest_entry`; (2) successful synthesis records `research_sources_fp` and `carry_forward_entry_research` preserves it; (3) subsequent permanent 404 re-fetch still queues `0` jobs; (4) updated v2 HTML → v2 synthesis fails (leaving v1 context + `fp_v1`) → retry with identical v2 HTML still queues 1 `enrich_digest_entry`.
  - **Evidence:** Independently revert-proven on all 3 paths:
    1. Reverted `mini_research.py` chaining to `7c5ad17` (`post_entry_ok_fp != pre_entry_ok_fp`) → FAILED (`AssertionError: HI-02-F1: retry after failed synthesis must queue synthesis`).
    2. Disabled `entry["research_sources_fp"] = cur_fp` in `enrich_digest_entry.py` → FAILED (`assert isinstance(None, str)`).
    3. Disabled the `synthesized_fp` check branch (`if False:`) in `mini_research.py` → FAILED (`AssertionError: Stale v1 context with research_sources_fp != fp_v2 must chain synthesis on v2 retry`).
    Restored all → PASSED. Fixed lines covered in all three modules (`mini_research.py` `94.82%`, `enrich_digest_entry.py` `90.13%`, `domain/digest.py` `92.82%`).

- **`HI-05-F1` (Nit)** — Fixed (test added). Added `test_hi05_f1_discovery_wall_deadline_returns_verified_candidates_before_later_probes` (`backend/tests/boundary/test_1h_extract_and_discovery.py`) with `DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS = 5.0 > DISCOVERY_WALL_TIMEOUT_SECONDS = 1.5` and 3 `<link rel="alternate">` candidates (`/fast.xml`, `/slow-stall.xml` sleeping `3.0s`, `/third.xml`), asserting that `/fast.xml` is returned and `/third.xml` is never probed.
  - **Evidence:** Replaced `discovery.py:355` `break` with `raise FeedDiscoveryUnreachableError("wall deadline")` → FAILED (`FeedDiscoveryUnreachableError: wall deadline`); restored → PASSED. Line 354–355 now covered (`feeds/discovery.py` `94.13%`, up from `93.55%`, line 355 no longer in missing lines).

### Post-Follow-Up Verification Summary (2026-12-02)
- **`make check`**: **PASS**
  - `ruff check` / `ruff format --check` (162 files) & `mypy src` (82 files): clean.
  - Backend: **453 passed** (6 live deselected), total branch+line coverage **91.28%** (`>= 80%`).
  - Critical coverage gate: **36 / 36 modules `>= 90%`** (`domain/digest.py` `92.82%`, `extract/html_ops.py` `96.20%`, `feeds/discovery.py` `94.13%`, `worker/stages/enrich_digest_entry.py` `90.13%`, `worker/stages/mini_research.py` `94.82%`).
  - Client-runner: **32 passed**, coverage **94.87%**.
  - Frontend: `eslint`, `prettier --check`, `tsc --noEmit` clean; **100 passed** across 12 test files (`90.78%` lines), all critical & core gates passed.
- **Status:** `Addressed (2026-12-02) — awaiting verification`.

---

## Verification pass 2 (2026-12-02)

- **Verifier:** Claude Code (Opus 5.5), checking fix commit `810616a` on `milestone/1h` (follow-ups `HI-02-F1` and `HI-05-F1`).
- **Result:** both follow-ups resolved. All findings `HI-01`–`HI-07` are now resolved.

### Gates

- **`make check`:** exit 0.
  - Backend: 453 passed, 6 live deselected. That is 451 plus the 2 new follow-up tests, matching the resolution. Total coverage 91.28 %.
  - Critical gate: 36 / 36 (`enrich_digest_entry.py` 90.13 %, `mini_research.py` 94.82 %, `discovery.py` 94.13 %, `domain/digest.py` 92.82 %).
  - Runner: 32 passed. Frontend: 100 passed.
- **`make test-e2e`:** exit 0, 13 passed.

### Per-finding verdicts

| Finding | Verdict | Evidence |
|---|---|---|
| `HI-02-F1` (Minor) | ✅ resolved | `mini_research` now chains synthesis unless the entry already has a non-empty `research_context` whose stored `research_sources_fp` equals the current `ok`-source fingerprint. This is the invariant stated in pass 1. For entries from before this change, which have no stored fingerprint, it falls back to "context exists and the sources didn't change". `enrich_digest_entry` records `research_sources_fp = cur_fp` only when it writes a non-null context. `cur_fp` is computed exactly like `mini_research`'s fingerprint (`ok` rows, `entry_id`-scoped, sorted). `carry_forward_entry_research` copies the fingerprint along with the context, so a full re-enrichment doesn't lose it. The fingerprint is internal and not exposed to clients: `sync/service.py` builds the entry DTO field by field. `test_hi02_f1_retry_after_failed_synthesis_and_fingerprint_tracking` covers my pass-1 reproduction (click, failed synthesis, identical retry → one job), a 404 after a successful synthesis (→ 0 jobs), and a failed v2 synthesis followed by a retry (→ chains because the stored v1 context is stale). **Reverts, one path at a time:** (a) chain rule back to the pass-1 rule (`post_fp != pre_fp`): **fails**; (b) chain rule set to `True`: both `test_hi02_failed_404_…` and `test_hi02_f1_…` **fail**, so the original `HI-02` gate is still proven; (c) `research_sources_fp` assignment in `enrich_digest_entry` removed: **fails**; (d) fingerprint copy in `carry_forward_entry_research` removed: **fails**. Everything passes once restored, and the tree is clean. |
| `HI-05-F1` (Nit) | ✅ resolved | `test_hi05_f1_discovery_wall_deadline_returns_verified_candidates_before_later_probes` uses a per-request limit (5.0 s) longer than the wall limit (1.5 s) and 3 candidates. **Revert** (`break` → `raise FeedDiscoveryUnreachableError`): the new test **fails**; restored, it passes. `discovery.py:355` is no longer in the coverage `Missing` column. |

### Drift checks

- `docs/README.md`: a single `1h` implementation-review row, updated to `Verified` here.
- Design §12 records the follow-ups and the new gate numbers.
- The status lines (root `README.md`, `AGENTS.md`, `docs/design/README.md`) still say "In Implementation Review", which is correct until the owner decides.
- Untracked files: only `.env.1a-1c` (old secrets; must stay out of git).

### Residual risks for owner awareness (none blocking)

- An entry whose synthesis keeps returning `research_context = null` never stores a fingerprint, so every Dig Deeper click on it makes one LLM call. Each call is user-initiated and at priority 10; acceptable.
- With `clustering_enabled=False`, stored "Also in your feeds" embedding matches are kept rather than cleared (`HI-01` decision).
- `1h-T17` (live Ollama) was not re-run by the verifier because the production worker shares the GPU. The implementer's passing run is recorded in design §12.

**Status:** `Verified (2026-12-02)`. The milestone is ready for the owner's `Implementation Approved` decision.

**Owner decision (2026-12-02):** the project owner approved the `1h` implementation after verification pass 2 (`1h` **Implementation Approved**).
