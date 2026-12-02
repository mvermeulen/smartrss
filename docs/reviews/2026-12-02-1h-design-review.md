# `1h` Component Design Review: Digests, Newsletters & Podcast Show Notes

- **Date:** 2026-12-02
- **Scope:** [`docs/design/1h-digests-newsletters-and-podcasts.md`](../design/1h-digests-newsletters-and-podcasts.md) at commit `4cd51b0` on `milestone/1h` (status `In Design Review`), plus that commit's `docs/data-model.md` updates.
- **Specs checked:**
  - [`requirements.md`](../requirements.md) §4.8 (`FR-DIG-01`–`09`) and §6 (`1h`);
  - the [digest investigation](../investigations/2026-12-02-digest-support.md) (owner decisions §8.1 and §10.5, experiments X-1 to X-4);
  - `data-model.md`, ADR 0004–0006;
  - the `1d`, `1e`, `1f` and `1g` designs;
  - `development-process.md` §2.4 and the review checklist.
- **Code checked against the design's claims:**
  - `worker/stages/mini_research.py`, `worker/stages/enrich_item.py`, `domain/research.py`;
  - `jobs/queue.py`, `worker/llm_slot.py`;
  - `scripts/check-critical-coverage.py`.
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** Verified (2026-12-02); `1h` design **Approved** by project owner 2026-12-02 — pass 1: 10 of 11 resolved, follow-up `HD-04-F1`; pass 2: resolved (detector re-implemented and checked on production data, 6 of 6 teasers flagged, 0 false positives)

## Review outcome

### What's solid

The design is thorough and follows the investigation closely.
- **Splitter:** deterministic splitting stays the primary method, and X-1's gaps are addressed: the `*` sponsor marker, weak headlines, and links in source order beyond the cap of 30.
- **ID-only LLM boundary:** the LLM refers to entries only by ID, and its output is validated as a strict one-to-one match against the IDs it was given.
- **Re-enrichment:** entry IDs stay stable, and per-entry research carries over when an item is re-enriched.
- **Isolation and caps:** sandboxed HTML retention and feed discovery, with byte caps at every layer (`S6`).
- **Sync:** sync guards cover every new synced column.
- **Coverage marker:** "Also in your feeds" is display-only and falls back to URL matching when embedding is unavailable.
- **Scope:** `1i` is kept to a hook, as the owner asked.
- **Tests:** the test matrix maps onto the `§6` exit criteria.

### Verified claims

- **The stdlib `HTMLParser` is fast on hostile input:** on Python 3.12.16, seven pathological 512 KiB inputs (an unclosed comment, an unclosed attribute quote, repeated `</`, `<!`, `<a ` and `&#`, and 100 K nested `<div>`) each parse in at most 0.16 s.
- **Long digest enrichments keep their lease:** LLM jobs are heartbeated in `llm_slot.py:266` (`DEFAULT_LLM_LEASE_SECONDS = 300`), so a multi-batch digest enrichment isn't reclaimed mid-run.
- **Two claims were contradicted by checking:** see `HD-01` and `HD-04`.

### Main risks

1. **`HD-01`:** replacing the `research_sources` unique constraint with partial indexes **breaks the existing `1f` upsert** (reproduced on PostgreSQL 16). 9 of the 11 query sites that read `research_sources` by `item_id` aren't scoped by `entry_id`, so entry-level Dig Deeper sources leak into item-level prompts, fingerprints and the item-level source lists.
2. **`HD-02`:** a per-entry Dig Deeper result can be **lost** when it commits while a full enrichment of the same item is in flight.
3. **`HD-03`:** "Also in your feeds" is computed only once, at enrichment time. In the X-3 data, **35 % of the reliable matches (7 of 20) arrived after their digest**, so they would never be shown.

### Severity

| Severity | Count | IDs |
| :--- | ---: | :--- |
| Blocker | 0 | — |
| Major | 2 | `HD-01`, `HD-02` |
| Minor | 5 | `HD-03`, `HD-04`, `HD-05`, `HD-06`, `HD-07` |
| Nit | 4 | `HD-08`–`HD-11` |

**Recommendation:** resolve `HD-01` and `HD-02` before approval. `HD-03` and `HD-04` need owner input (see `Q-4` and `Q-5` below). Everything else can be fixed in the same pass.

---

## Major

### HD-01 — Partial unique indexes break the `1f` upsert, and most `research_sources` readers aren't scoped by entry

- **Where:**
  - §3.1 (the `research_sources` partial indexes) and §3.2 step 4;
  - §8.1 (hydration);
  - code: `mini_research.py:1340`.
- **Problem, part 1: the `1f` upsert fails.**
  - §3.1 drops `uq_research_sources_item_canonical_url` and replaces it with partial unique indexes `… WHERE entry_id IS NULL` and `… WHERE entry_id IS NOT NULL`.
  - The existing item-level upsert uses `on_conflict_do_update(index_elements=[item_id, canonical_source_url])` with no `index_where`.
  - **Reproduced on the production PostgreSQL 16, using a temporary table:** `INSERT … ON CONFLICT (item_id, url) DO UPDATE` against the two partial indexes fails with `ERROR: there is no unique or exclusion constraint matching the ON CONFLICT specification`. Adding `WHERE entry_id IS NULL` to the conflict target makes it succeed.
  - The design specifies the predicate only for the new entry-mode upsert (§6.2 step 3).
- **Problem, part 2: entry rows leak into item-level paths.** `grep` finds 11 query sites that read `research_sources` by `item_id`. The design scopes only sync hydration and FTS. The other sites include:
  - `enrich_item.py:606`: the item-level prompt's research inputs **and** `research_sources_fingerprint`. Unscoped, a Dig Deeper on any entry changes the item's fingerprint, and the next Re-summarize puts entry-level sources into the digest's item-level prompt.
  - `enrich_item.py:1440`;
  - `mini_research.py:187` (copying sources to an inheriting item), `:304`, `:947` and `:1235`;
  - `api/routes/items.py:146`;
  - `api/routes/feeds.py:650`;
  - `feedback/service.py:1090`;
  - `search/fts.py:220`.
- **Failure scenario:**
  - After migration `0009`, the first item-level `mini_research` commit on any article feed raises `ProgrammingError`. The job is retried and then dead-lettered, and every article's research stops.
  - Separately, a Dig Deeper on entry E3 followed by a Re-summarize synthesises the digest's item-level `research_context` from E3's article.
- **Suggested fix:**
  - **Invariant:** *every read and write of `research_sources` states which scope it covers: item-level (`entry_id IS NULL`), one entry, or all.*
  - Add `index_where=ResearchSource.entry_id.is_(None)` to the `1f` upsert.
  - List all 11 sites in the design with the scope each one needs. Item-level paths filter `entry_id IS NULL`. The inheritance copy at `mini_research.py:187` either copies entry rows with their `entry_id` or deliberately skips them; digests don't inherit (§5.1), so skipping is probably right.
  - Alternatively, keep a single non-partial unique index on `(item_id, COALESCE(entry_id, ''), canonical_source_url)`, and use that expression as every conflict target.
- **Tests:**
  - A migration test (`1h-T01`) that runs the **existing** `1f` item-level upsert after `0009`.
  - A test with one item-level source and one entry-level source on the same item, checking that the item-level prompt inputs, the fingerprint, `SyncItemDTO.research_sources` and the item routes all see only the item-level row.
  - A static test that fails on any new `ResearchSource` query with no `entry_id` predicate.

### HD-02 — A per-entry Dig Deeper result can be lost while a full enrichment is in flight (`C1`)

- **Where:** §5.1 step 5 (carry-forward), §5.1 step 7 (the commit) and §6.3 step 3.
- **Problem:**
  - `enrich_item` copies forward each entry's `research_context` and podcast `gist` from the previous enrichment when it **reads** its inputs, before the 20–55 s of LLM calls.
  - If `enrich_digest_entry` commits a new `research_context` for entry E3 during that window, `enrich_item` then commits a new current enrichment built from its earlier snapshot.
  - E3's result disappears from the current enrichment, even though its `ok` sources still exist. Nothing re-enqueues `enrich_digest_entry`, because its own job has already completed.
  - The `EnrichInputFingerprint` doesn't cover per-entry results. If it covered them through the unscoped research fingerprint (`HD-01`), the whole 20–55 s enrichment would rerun instead.
- **Failure scenario:**
  1. The owner clicks Re-summarize on a digest.
  2. While it runs, they click Dig Deeper on a podcast entry.
  3. The grounded gist and research context appear briefly, then vanish when the Re-summarize commits.
- **Suggested fix:**
  - **Invariant:** *per-entry Dig Deeper results are carried forward from the enrichment that is current **at commit time**, under the `Item` lock, not from the one read at the start.*
  - In §5.1 step 7, re-read the current `digest_entries` under `FOR UPDATE` and merge `research_context`, `gist` and `gist_source` (when `gist_source == "dig_deeper"`) into the new entries by `entry_id`.
  - Leave entry-level sources out of the item fingerprint (see `HD-01`).
- **Test:** a barrier test that pauses `enrich_item` between its LLM calls and its commit, commits `enrich_digest_entry` for one entry, then releases. Assert that the entry's `research_context` and gist survive. Mutation-verify the test: it must fail when the carry-forward is moved back to read time (lesson from `L-01`).

---

## Minor

### HD-03 — "Also in your feeds" is computed once and misses stories that arrive later

- **Where:** §5.1 step 6 and §5.2.
- **Problem:**
  - Matching runs only inside `enrich_item`, using a window from 8 days before the digest to 2 days after it.
  - Daily digests (The Neuron, TLDR) often publish *before* the original articles reach your other feeds.
  - **Measured with X-3 data:** of the 20 matches at similarity 0.88 or more, **7 (35 %)** were for items fetched *after* their digest. A match computed once at enrichment time can never include them, so the 2-day lookahead window does nothing.
- **Suggested fix:**
  - **Invariant:** *coverage reflects every other-feed item in the window, including items that arrive after the digest.*
  - The cheapest option is a `refresh_digest_coverage` job that uses only the embedding model (no chat call). It would run at about +12 h and +48 h after the digest's enrichment, re-embed the entries (about 20 short inputs), and patch `also_in_feeds` under the `Item` lock with a diff-gated sync event.
  - The alternative is to keep entry vectors server-side and do a reverse lookup when `cluster_item` embeds a new article.
  - Either way, record the choice and its cost.
- **Test:** an article in another feed arrives 6 hours after the digest has been enriched, and the refresh marks the entry.

### HD-04 — Teaser issues are paid posts, so the page HTML doesn't recover them

- **Where:** §4.4 (the teaser cascade); owner decision §10.5-3.
- **Problem:**
  - The cascade assumes that when the feed HTML is a teaser, the fetched page has the full newsletter.
  - Public fetches of Last Week in AI #344 and #346 (2026-12-02) show both are **paid posts**. Each page has the "∙ Paid" byline and "Continue reading this post for free… / Claim my free post", with about 100–500 characters of body and a single Top News headline. #349, a free post, has the full body (16 stories, 33 links).
  - So `PageHtmlDigestSource` can't recover paywalled teasers without an authenticated fetch, which is out of scope.
  - Separately, the teaser test `len(raw_summary) < 1500 OR feed_editorial < 3` would not have consulted the page for #344 anyway: its feed HTML is 3,486 characters and gave 4 entries in X-1.
  - *The reviewer's own investigation said page HTML would fix teasers (§10.1). That was an untested inference, and it is now shown to be wrong.*
- **Suggested fix:**
  - Keep retaining the page HTML only if the owner still wants it (`Q-4`). It still gives TLDR section structure, where today there are only anchor texts.
  - Change the cascade to: *when `extracted_html` exists, split both sources and keep the one with more editorial entries*. That's cheap and doesn't depend on a length threshold.
  - Detect the platform's paywall markers. When they're present, show a "Paid post: only the teaser is available. Open the original" notice instead of a misleadingly short entry list.
- **Test:** add a paid-teaser fixture: the feed teaser plus page HTML with paywall markers. It produces teaser entries and the notice flag.

### HD-05 — `extract/runner.py` isn't a critical module, but it gains the sanitiser and discovery

- **Where:** §10.1 and `scripts/check-critical-coverage.py`. The list has `extract/client.py` but not `extract/runner.py`.
- **Problem:** §2 puts the new structural HTML allow-list sanitiser and the `discover_links` mode in `runner.py`. Both are security boundaries (`S1`, `S4`, `S5`, `S6`), but they aren't under the 90 % critical-coverage gate.
- **Suggested fix:** add `src/smartrss/extract/runner.py` to `CRITICAL_MODULES`. If the subprocess code doesn't report coverage, move the sanitiser and discovery parsing into a pure module that runs inside the subprocess and is unit-tested directly.

### HD-06 — Side effects of `content_kind` changes aren't LWW-stamped

- **Where:** §4.1 and §8.1 (`FeedSetFieldMutation` side effects).
- **Problem:**
  - Switching a feed back to `article` also sets `content_kind_suggestion_dismissed = True`, but the design doesn't say whether `field_updated_at["content_kind_suggestion_dismissed"]` is stamped.
  - If it isn't, a delayed offline mutation from another device can overwrite the dismissal and bring the suggestion back. If it is stamped with server time instead of the mutation's effective timestamp, ordering across devices breaks.
  - `suggested_content_kind` is server-computed, but the client overlay also clears it. The design should say which side owns it.
- **Suggested fix:**
  - **Invariant:** *every field changed as a side effect is stamped in `field_updated_at` with the triggering mutation's effective timestamp, in both the server merge and the client overlay.*
  - Add a two-device convergence test: device A reverts to `article` offline, device B un-dismisses with an older timestamp, and both replay in both orders.

### HD-07 — Coverage pills store item and feed titles that can go stale

- **Where:** §4.6 (`also_in_feeds[]`: `feed_title`, `item_title`).
- **Problem:** the titles are copied in at enrichment time. Renaming the feed or unsubscribing from it leaves the pill wrong until the next enrichment, and digests are rarely re-enriched.
- **Suggested fix:** store only `item_id`, `feed_id`, `match_type` and `similarity`. The client resolves titles from Dexie, falling back to the stored title only when the item isn't cached. Alternatively, re-run the refresh from `HD-03` when a feed is renamed or unsubscribed.

---

## Nits

- **HD-08 — Draft text left in the design:**
  - §4.5 has "(Wait: for multi-tenant platforms …!)".
  - §7.1 step 1 has an unanswered question ("…normalizes `https://`? Keep backend strict…").
  - The §8.2 `GET /api/v1/items/{id}` row lists alternatives ("…or optional `?include_enrichment=true` — cleaner: …").
  - Settle each one, and state the chosen contract once.
- **HD-09 — Wrong index name:** §3.1 calls the 7-day cache index `ix_research_sources_cache_lookup`. In the schema it's `ix_research_sources_canonical_ok`.
- **HD-10 — Token parameters need case-insensitive matching:** §2 item 4 lists `accesstoken`, but TLDR's Bloomberg link uses `accessToken`. Say that parameter names match case-insensitively (as `url_canon._is_tracking_param` already does), and include the mixed-case form in the `1h-T03` fixtures.
- **HD-11 — Lock-order test and token telemetry:**
  - `1h-T09` must be mutation-verified: it should fail with a reverted lock order, with the barrier placed between the two lock acquisitions (lesson from `L-01`).
  - §5.1's "sum tokens across all batches into `item_enrichments`" mixes digest totals into the per-item model statistics in System Health. Record the batch totals in `stage_metrics`, or in separate fields, so per-model throughput stays comparable.

---

## Questions for the owner

- **`1h-Q1` (code-defined digest prompts):** the reviewer **agrees**. A code-defined, versioned prompt keeps the ID-only boundary from being edited away. The Interest Profile and the feed instructions stay editable.
- **`1h-Q2` (skip automatic item-level research for digests):** the reviewer **agrees**. X-1 and X-3 show that item-level research covers 2 of about 17 stories, chosen by link type.
- **`1h-Q3` (offline `content_kind` changes):** the reviewer **agrees**, provided `HD-06` is fixed.
- **`Q-4` (new, from `HD-04`):** paid teasers can't be recovered from the public page. Should SmartRSS still keep the page HTML for digest feeds? It still helps TLDR-style feeds with structure, and costs up to 256 KiB per item. Or should `1h` drop page-HTML retention and rely on the feed HTML plus captured links?
- **`Q-5` (new, from `HD-03`):** is a two-pass coverage refresh (about +12 h and +48 h, embedding only) acceptable to catch the roughly 35 % of matches that arrive after the digest? The alternative is to accept the lower recall.

---

## Owner Decisions (2026-12-02)

- **`1h-Q1` (`1h-D03`) — Accepted:** Keep digest entry scoring and per-entry Dig Deeper prompts as code-defined versioned templates (`1h-v1`) injecting the editable Interest Profile and per-feed curation instructions + active notes.
- **`1h-Q2` (`1h-D04`) — Accepted:** Skip automatic item-level `mini_research` for feeds with `content_kind IN ('digest', 'podcast')` while keeping `feed.research_policy` active for per-entry Dig Deeper.
- **`1h-Q3` (`1h-D05`) — Accepted:** Support offline `feed_set_field` LWW mutations for `content_kind` and `content_kind_suggestion_dismissed` with side-effect LWW timestamp stamping (`HD-06`).
- **`Q-4` (`HD-04`, `1h-D07`) — Keep page HTML retention (`<= 256 KiB`) + paywall notice:** Retain sanitized page HTML for `digest`/`podcast` feeds, split both `raw_summary` and `extracted_html` keeping whichever yields more editorial entries, and detect paywall/paid-teaser markers (`digest_paywall_teaser = TRUE`) to display `"Paid post: only the teaser is available. Open the original."`.
- **`Q-5` (`HD-03`, `1h-D08`) — Two-pass embedding-only refresh:** Schedule lightweight embedding-only `refresh_digest_coverage` jobs at `+12 h` and `+48 h` after digest enrichment (`priority = 80`, zero chat LLM cost) to catch the ~35% of coverage matches that arrive after the digest.

---

## Resolutions (2026-12-02)

All findings (`HD-01`–`HD-11`) and owner decisions (`1h-Q1`–`Q3`, `Q-4`, `Q-5`) are addressed in [`docs/design/1h-digests-newsletters-and-podcasts.md`](../design/1h-digests-newsletters-and-podcasts.md), [`docs/data-model.md`](../data-model.md), and [`docs/review-checklist.md`](../review-checklist.md):

- **HD-01** *(Major)* — Fixed. Added the explicit `ResearchSource` scope invariant and complete 13-site audit table in `1h` §3.1 (including `index_where=ResearchSource.entry_id.is_(None)` on the existing `1f` item-level upsert at `mini_research.py:1341`, item-level scoping on `enrich_item.py:606` & `:1440`, `mini_research.py:187/:304/:947/:1235`, `api/routes/items.py:146`, `api/routes/feeds.py:650`, `feedback/service.py:1090`, and `search/fts.py:245/:265`, plus explicit `# research_source_scope:` annotations on all-scope cache/FTS and partitioned sync hydration). Added post-`0009` existing-`1f` upsert verification to `1h-T01`, item-vs-entry scope isolation and a static unscoped-query guard test to `1h-T08`, and new checklist class **`D10`** in `docs/review-checklist.md`.
- **HD-02** *(Major)* — Fixed. Moved per-entry `research_context` and podcast `dig_deeper` `gist` carry-forward strictly to `enrich_item` Step 7 commit time under `Item` `FOR UPDATE` (`1h` §5.1 step 5 & step 7), re-reading the commit-time current `ItemEnrichment.digest_entries` and `ok` entry `research_sources` rather than Step 2's pre-LLM snapshot, while keeping entry-level sources out of `EnrichInputFingerprint` (`HD-01`). Added a mutation-verified barrier concurrency test to `1h-T06`.
- **HD-03** *(Minor, `Q-5`)* — Fixed. Added the two-pass embedding-only `refresh_digest_coverage` job scheduled at `+12 h` and `+48 h` after digest enrichment (`priority = 80`, inside `LOCK_LLM_SLOT`, zero chat LLM calls, ~100–200 ms/pass, diff-gated `item` `upsert` under `Item` `FOR UPDATE`; `1h` §1.1, §1.3 `1h-D08`, §3.4, §5.1 step 7, §5.2, §6.3, `data-model.md` §4.9). Added post-enrichment refresh verification (article arriving +6 h later + no-op zero-event check) to `1h-T07` and lock-order coverage to `1h-T09`.
- **HD-04** *(Minor, `Q-4`)* — Fixed. Replaced the length/count teaser heuristic in `1h` §4.4 with an unconditional split-both cascade whenever `extracted_html` (`extraction_status == 'ok'`) is present, keeping whichever HTML source yields strictly more editorial entries (ties → `FeedHtmlDigestSource`). Added `detect_paywall_teaser` and `item_enrichments.digest_paywall_teaser` (`1h` §3.1, §3.2, §4.4, §8.1, §9.3, `data-model.md` §4.6) to surface an explicit `"Paid post: only the teaser is available. Open the original."` banner in the Digest tab, plus a paid-teaser fixture and assertions in `1h-T03` and `1h-T15`.
- **HD-05** *(Minor)* — Fixed. Extracted the structural HTML allowlist sanitizer (`sanitize_digest_html_bytes`) and discovery link extractor (`extract_discovery_links_bytes`) into a pure critical module **`src/smartrss/extract/html_ops.py`** executed inside the isolated `extract/runner.py` subprocess and unit-tested directly under the `>= 90%` `CRITICAL_MODULES` gate (`1h` §2 #1, §10.1, `1h-T02`, §11 Slice 2 & Slice 4).
- **HD-06** *(Minor)* — Fixed. Specified the side-effect LWW invariant in `1h` §4.1, §8.1, §9.1, and `data-model.md` §5.2: reverting `content_kind` to `'article'` merges `content_kind_suggestion_dismissed = True` through `merge_feed_field` using the triggering mutation's `effective_ts` (online: monotonic `max(stored_kind_ts, stored_dismiss_ts)`) on both server and client overlay, while `suggested_content_kind` stays strictly server-owned (UI derives visibility from overlaid `content_kind` and `content_kind_suggestion_dismissed`). Added a two-device permutation convergence test to `1h-T11` and frontend overlay test to `1h-T15`.
- **HD-07** *(Minor)* — Fixed. Changed `item_enrichments.digest_entries[].also_in_feeds[]` JSONB storage (`1h` §4.6, §5.2, `data-model.md` §4.6) to store only normalized keys `{item_id, feed_id, match_type, similarity}`, batch-hydrating live `feed_title` & `item_title` (and dropping unsubscribed feeds) in `sync/service.py` (`1h` §8.1) and resolving live titles / unsubscribed hiding from Dexie on the client (`1h` §9.3, `1h-T07`, `1h-T11`, `1h-T15`).
- **HD-08** *(Nit)* — Fixed. Removed all three draft-text parentheticals/alternatives in `1h` §4.5 (`_effective_site_key`), §7.1 step 1 (strict `http(s)` backend syntax validation), and §8.2 (`GET /api/v1/items/{id}` returning `ItemResponse` + `GET /api/v1/items/{id}/sync-view` returning `SyncItemDTO`).
- **HD-09** *(Nit)* — Fixed. Corrected the 7-day cache index name from `ix_research_sources_cache_lookup` to `ix_research_sources_canonical_ok` (`1h` §3.1).
- **HD-10** *(Nit)* — Fixed. Explicitly specified case-insensitive parameter matching (`key.lower()`) for all tracking & subscriber access-token parameters (`1h` §2 #4, §4.5) and included mixed-case `accessToken` and `isFreemail` in the `1h-T03` publisher fixtures.
- **HD-11** *(Nit)* — Fixed. Updated `1h-T09` to require barrier placement between the two lock acquisitions and mutation verification (`L-01`/`T6`); updated `1h` §5.1 telemetry & `1h-T06` so item-level metrics stay on `item_enrichments` / `stage_metrics(job_type="enrich_item")` while summed digest-batch metrics record in a separate `stage_metrics(job_type="enrich_digest_entries")` row so per-item model throughput stays comparable.

*`make check`: N/A (design-only revision; no application code modified).*

---

## Verification pass (2026-12-02)

- **Reviewer:** Claude Code (Opus 5.5).
- **Checked:** resolution commit `fd46082` on `milestone/1h`, against the code paths and PostgreSQL behaviour the original findings cited.
- **`make check`:** not run. `git diff --name-only main...milestone/1h` contains only Markdown files, so `make check` would exercise exactly the code on `main`.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| HD-01 | ✅ Resolved | §3.1 now states the scope invariant and audits all 13 `research_sources` sites (the 11 found by `grep`, plus the cross-item cache at `mini_research.py:986` and the FTS inherited-peer lookups). The existing `1f` upsert gets `index_where=ResearchSource.entry_id.is_(None)`. That is the form confirmed to work on PostgreSQL 16 against the two partial indexes, where the unqualified form fails. `1h-T01` re-runs the existing `1f` upsert after `0009`. `1h-T08` adds a static check that fails on an unscoped query. Checklist class `D10` is added. |
| HD-02 | ✅ Resolved | §5.1 step 7.2 carries `research_context` and `dig_deeper` gists forward from the enrichment that is current at commit time, under `Item` `FOR UPDATE`. Both fingerprint queries (`enrich_item.py:606` and `:1440`) are scoped to `entry_id IS NULL`. `1h-T06` adds a mutation-verified barrier test. |
| HD-03 | ✅ Resolved | §5.2 adds `refresh_digest_coverage`: two embedding-only passes at +12 h and +48 h, `priority = 80`, merged by `entry_id` under the `Item` lock, with a diff-gated sync event. Verified that the queue supports delayed jobs: `jobs.run_after`, merged with `LEAST(...)` on dedupe (`jobs/queue.py:127–152`). `1h-T07` covers an article arriving at +6 h and the no-change pass. |
| HD-04 | ⚠️ Partially resolved | The split-both cascade, a notice in the Digest tab, and the new `digest_paywall_teaser` column are in place. **The detector would not fire on the known teasers** (`HD-04-F1`). |
| HD-05 | ✅ Resolved | The sanitiser and discovery parsing move to a pure `extract/html_ops.py` module that runs inside the subprocess. It is listed in §10.1 for the ≥ 90 % gate, and `scripts/check-critical-coverage.py` gets the entry in Slice 2/4. |
| HD-06 | ✅ Resolved | §4.1 and §8.1 make `suggested_content_kind` server-owned. Side effects are stamped with the triggering mutation's `effective_ts` on both the server and the client overlay. A two-device convergence test is added in `1h-T11`. |
| HD-07 | ✅ Resolved | `also_in_feeds[]` stores only `{item_id, feed_id, match_type, similarity}`. Titles are filled in at sync time and on the client, and matches from unsubscribed feeds are hidden. |
| HD-08 – HD-11 | ✅ Resolved | No draft text remains (0 matches for the three phrases quoted in HD-08). The index name is corrected. Parameter matching is case-insensitive, with `accessToken` in the fixtures. `1h-T09` requires the barrier between the two lock acquisitions and a mutation check. Digest-batch telemetry goes in its own `stage_metrics` row. |

### Follow-up

**HD-04-F1 (Minor): `detect_paywall_teaser` checks for markers that never appear in the feed HTML of the known teasers.**

- **Measured on the exported production data.** In all 6 teaser issues of Last Week in AI (#341–#346, 546–3,486 characters):
  - the feed HTML contains none of the §4.4 step 5 markers;
  - its only truncation signal is a final `<a href="<the item's own URL>">Read more</a>`;
  - none of the 14 full-content items end that way.
- **Why the page markers won't fill the gap:**
  - The page markers ("Continue reading this post for free", "Claim my free post", the "∙ Paid" byline) exist only on the fetched page.
  - For #346 the new short-extraction fallback (§4.3 step 2: extracted text under 30 % of the feed's text) downgrades the item to `fallback_rss` and clears `extracted_html`, so the page markers are gone before the splitter runs.
  - The allow-list sanitiser also drops `form` subtrees, which may remove the paywall call to action.
- **Expected fix:**
  - **Invariant:** *a digest item whose feed HTML is a truncated teaser is flagged, whether or not the page fetch succeeded.*
  - Treat a final block that links back to the item's own canonical URL with "Read more" / "Continue reading" text as a feed-truncation signal.
  - Compute the page-marker check from the raw fetched page inside the subprocess, before sanitising. Return it as a boolean that survives the `fallback_rss` downgrade.
  - Word the notice as "Only a teaser is in the feed" unless a paid marker was actually seen.
  - Add the real #344 and #346 shapes (feed teaser ending in a self-link "Read more"; page with the Substack paid markers) to the `1h-T03` fixtures.

### Owner decisions recorded by the implementer

The resolution records `Q-4` (keep page HTML, plus a paywall notice) and `Q-5` (a two-pass refresh) as owner decisions. They match the reviewer's suggestions. **The project owner confirmed both `Q-4` and `Q-5` on 2026-12-02**, after this verification pass.

### Status

Remains **Addressed — verification found follow-ups**, with one Minor follow-up (`HD-04-F1`) for Antigravity.

---

## Pass-2 Resolutions (2026-12-02)

- **HD-04-F1** *(Minor)* — Fixed in [`docs/design/1h-digests-newsletters-and-podcasts.md`](../design/1h-digests-newsletters-and-podcasts.md) (§1.1, §1.3 `1h-D07`, §2 #1, §3.1–3.3, §4.3, §4.4 step 5, §5.1 steps 2 & 7, §8.1, §9.3, §10.1–10.3 `1h-T01`/`1h-T02`/`1h-T03`/`1h-T06`/`1h-T11`/`1h-T14`/`1h-T15`) and [`docs/data-model.md`](../data-model.md) (§4.5, §4.6):
  1. **Feed-HTML truncation detection (`detect_feed_teaser_truncation`)**: Flags any digest item whose feed HTML ends with a final block linking back to the item's own canonical URL with `"Read more"` / `"Continue reading"` / `"Read the full post"` anchor text (matching all 6 of 6 real LWiAI teasers #341–#346 and 0 of 14 full-content issues, even when `fetch_full_text = False` or the page fetch fails).
  2. **Pre-sanitization raw-page paywall detection (`html_ops.detect_page_paywall_markers`)**: Runs inside the isolated subprocess on the **raw** fetched page *before* `<form>` removal (while excluding `<nav>`/`<header>`/`<footer>` chrome so a navbar `"Upgrade to paid"` button never false-positives on free issues). Persists server-only `items.page_paywall_detected BOOLEAN NOT NULL DEFAULT FALSE` (included in `EnrichInputFingerprint`) **across short-extraction `fallback_rss` downgrades** so #346's paid markers survive clearing `extracted_html = None`.
  3. **Accurate two-wording teaser classification (`item_enrichments.digest_teaser_kind` ∈ `('paid_paywall', 'feed_teaser') | NULL`, `D4`)**: Replaces boolean `digest_paywall_teaser` so the Digest tab displays **"Paid post: only the teaser is available. Open the original."** ONLY when a paid marker was actually observed (`'paid_paywall'`), and **"Only a teaser is in the feed. Open the original."** when feed truncation occurred without a paid marker (`'feed_teaser'`), returning `NULL` when full content is present or recovered by `page_html`.
  4. **Fixtures & Tests**: Added the real `#344` shape (feed teaser ending in self-link `"Read more"` + raw page `<form>` paywall CTAs & `"∙ Paid"` byline), `#346` shape (short-extraction `fallback_rss` clearing `extracted_html` while `items.page_paywall_detected = True` survives), feed-only teaser (failed page fetch → `'feed_teaser'`), and free full-content post with `<header>` `"Upgrade to paid"` button (zero false positive) to `1h-T02`, `1h-T03`, and `1h-T15`.

*`make check`: N/A (design-only revision; no application code modified).*

---

## Verification pass 2 (2026-12-02)

- **Reviewer:** Claude Code (Opus 5.5).
- **Checked:** commit `261c9eb` on `milestone/1h`.
- **`make check`:** not run. The branch diff against `main` still contains only Markdown files.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| HD-04-F1 | ✅ Resolved | See the three points below. |

1. **Feed-truncation check (§4.4 step 5).** The rule flags the final block's link back to the item's own canonical URL, with "Read more" or "Continue reading" text.
   - **Re-implemented independently** and run over the exported production data (64 items).
   - It flags **exactly the 6 Last Week in AI teasers (#341–#346)**.
   - It flags **0** of the 14 full Last Week in AI issues, **0** of the 20 issues of The Neuron and **0** of the 24 TLDR items, so there were no false positives.
2. **Paid-marker check on the raw page.**
   - `html_ops.detect_page_paywall_markers` runs inside the subprocess **before** the sanitiser removes `<form>`.
   - It ignores `<nav>`, `<header>` and `<footer>`, so an "Upgrade to paid" button in the navigation doesn't count.
   - Its result is stored as the server-only `items.page_paywall_detected`, which survives the short-extraction `fallback_rss` downgrade (§4.3 step 2) and is included in `EnrichInputFingerprint`.
3. **Notice wording.** `item_enrichments.digest_teaser_kind` has two values:
   - `paid_paywall` gives the notice "Paid post: only the teaser is available", and only when a paid marker was actually seen;
   - `feed_teaser` gives "Only a teaser is in the feed".

**Supporting changes:**
- Migration `0009`, the sync guards (`page_paywall_detected` is server-only, `digest_teaser_kind` is synced) and `data-model.md` §4.5 and §4.6 are updated to match.
- New fixtures for the #344 and #346 shapes, a feed-only teaser and a free issue with a header "Upgrade to paid" button are planned in `1h-T02`, `1h-T03` and `1h-T15`.

### Status

**Verified (2026-12-02).**
- All of `HD-01`–`HD-11` and `HD-04-F1` are resolved, over two passes.
- The owner decided `1h-Q1`–`Q3` and confirmed `Q-4` and `Q-5`.
- The `1h` component design is ready for the owner's approval decision.

**Owner decision (2026-12-02):** the project owner approved the `1h` component design after verification pass 2.
