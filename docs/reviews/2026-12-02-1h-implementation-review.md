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
- **Status:** `Addressed (2026-12-02) — awaiting verification`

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
