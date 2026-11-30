# `1f` Implementation Review — Mini-Research & Sandboxed PDFs

- **Date:** 2026-11-30
- **Scope:** `milestone/1f` at `7d141a8` (implementation commit). The design was approved at `917ea62`, and `main` (`cc1ac6e`) was merged in at `ad25e54`. The branch diff `main...milestone/1f` touches 70 files, +12,864 / −350 (including the design and its review). This is a committed branch diff, so there is no process deviation.
- **Specs checked:**
  - the [`1f` design](../design/1f-mini-research-and-pdfs.md) (Approved 2026-11-30);
  - the [`1f` design review](2026-11-30-1f-design-review.md) (`F-01`–`F-14`, `Q-1`–`Q-5`);
  - `data-model.md` and `architecture.md`;
  - ADRs 0001, 0003, 0004, 0005 and 0006;
  - the [review checklist](../review-checklist.md).
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** `Verified (2026-11-30)` — all `Z-01`–`Z-08` and follow-ups `Z-01-F1`, `Z-02-F1`, `Z-03-F1` resolved over 2 verification passes; `1f` **Implementation Approved** by project owner 2026-11-30

## Review outcome

**What's solid**:
- **Sandbox and memory budget (`F-01`).** PDF parsing happens only in `extract/runner.py`, using `pymupdf.open(stream=…, filetype="pdf")`, behind a binary-framed stdin protocol.
  - The child process is limited by `RLIMIT_AS`/`RLIMIT_CPU`/`RLIMIT_FSIZE=0`/`RLIMIT_NOFILE` and killed as a whole process group.
  - The text bomb fails through the runner's memory path: "PDF exceeded memory limit" in 0.67 s.
  - I checked the budget at the **maximum** setting, `research_max_pdf_mb = 50` (the design-review carry-over):
    - A 48.7 MiB, 47-page PDF parses `ok` in the real runner, peaking at **163 MiB RSS** (limit 512 MiB). A 19.7 MiB PDF peaks at 104 MiB.
    - On the parent side, the worker's import graph takes 77 MiB RSS. Holding four concurrently buffered 48 MiB bodies reaches an HWM of 368 MiB. That figure includes a 48 MiB copy held by my harness, so the real peak is about 320 MiB, inside the 384 MiB `WORKER_OVERHEAD_MIB` allowance. The formula holds at the default `WORKER_IO_CONCURRENCY = 4`; `Z-06` covers higher values.
- **SafeHttp gating (`F-11`, `F-13`).**
  - Media types are checked when the headers arrive.
  - The byte cap depends on the media type and is enforced against both `Content-Length` and the streamed bytes.
  - Missing or empty `Content-Type` is treated as `application/octet-stream`. Such a response is accepted only for expected-PDF URLs, and only after a `%PDF-` sniff of at least 1,024 bytes; the same sniff runs on gzip and deflate output.
  - The 3 s politeness interval for arXiv hosts is in place.
  - Every research fetch goes through `SafeHttpClient`. `mini_research.py` imports `httpx` only for its exception types.
- **Atomic payload merge (`F-02`).**
  - A request that lands on a queued job merges its options under the job's row lock.
  - A request that lands on a running job records `rerun_*` fields, and `_strip_rerun_payload_expr` promotes them if the job is released back to the queue.
  - Step 3 reads the payload after taking the row lock (`RETURNING payload`).
  - `Z-02` is a narrower hole in the same area.
- **Lock order (`C10`).** Step 3 locks `items (id ASC, incl. inherited peers) → research_sources → jobs → sync_state`. The `1f-T08` SQL-trace test asserts exactly this sequence.
- **Sync surface.**
  - `ResearchSourceDTO` never carries `extracted_excerpt`.
  - Hydration is batched in chunks of 500, and an inherited item falls back read-only to its primary's sources.
  - Every `research_sources` write emits `item` upserts for the item and for its locked inherited peers (`F-06`).
  - Sync push still accepts only the boolean `research_policy.enabled` and `research_policy.fetch_pdfs` fields, and `max_hops` is clamped to the range 0–2 and to the global cap.
- **`D7` (search index).** Every `search_vector` writer preserves `research_context` (weight B) and the source titles (weight C), including inherited items:
  - `poll_feed`, both single-item and batch;
  - `extract_content`;
  - `mini_research`, for the item and its peers;
  - `enrich_item`, for normal, inherited and peer writes;
  - `reindex_all_items`.

  `1f-T11a` exercises poll, extract and reindex.
- **Other points:**
  - The `F-07` overflow sequence keeps the `Y-10` order and adds a research-free step (1b).
  - The 7-day cache keeps its original download time, so cached copies never renew themselves (`F-10`).
  - All four automated entry points route through `chain_research_or_enrich` (`F-04`).
  - The README states that PyMuPDF is AGPL (`F-14`).
- **Gates.**
  - `make check` is green, and `make test-e2e` passes 11/11, including `1f-T15`.
  - The opt-in live test `1f-T16` passes against the local Ollama (details under Verification performed).

**Main risk**: research results can only get worse when **"Dig Deeper"** is used. A re-fetch that fails for any reason (a 403 bot-check, a 404, an arXiv 429/503 on the second attempt) **overwrites** the item's previously fetched `ok` source: the excerpt and `content_fetched_at` are wiped. The priority-10 forced re-enrichment that follows then has no research input, so it replaces the item's `research_context` with `NULL` (`Z-01`, reproduced). The user loses exactly the content they asked to deepen.

| Severity | Count | IDs |
| :--- | :--- | :--- |
| Blocker | 0 | — |
| Major | 1 | `Z-01` |
| Minor | 4 | `Z-02`, `Z-03`, `Z-04`, `Z-05` |
| Nit | 3 | `Z-06`, `Z-07`, `Z-08` |

**Recommendation**: fix `Z-01` before approval. Fix `Z-02`–`Z-05` in the same pass; each is small and comes with a reproduction or a coverage line. The nits are optional.

---

## Major

### Z-01 — A failed re-fetch overwrites a previously fetched `ok` source, and the forced re-enrichment then wipes `research_context` (*verified by reproduction*)

**Location:** `backend/src/smartrss/worker/stages/mini_research.py:1236-1289`. The Step 3 upsert's `ON CONFLICT (item_id, canonical_source_url) DO UPDATE` unconditionally overwrites `fetch_status`, `extracted_excerpt`, `content_fetched_at`, `page_count` and `title` with the new outcome.

**Problem:**
- "Dig Deeper" defaults to `force_refetch = true` (`TriggerResearchRequest`, `smartrss research run`), so an existing fresh `ok` row is re-fetched rather than skipped.
- If that re-fetch ends in anything other than `ok`, the upsert replaces the good row:
  - `skipped_guardrail`: 401/402/403/451, a media-type or size guard, or a PDF blocked by policy;
  - `failed`: 404/410, or 429/5xx/timeout on the second attempt.
- Step 3 then chains `enrich_item` at priority 10 with `force: true`. That enrichment sees no `ok` research rows, builds a prompt without research, and stores `research_context = NULL` (`enrich_item.py`, `research_context=output.research_context if built.has_research_sources else None`).

**Failure scenario (reproduced):**
1. An opted-in feed item links an arXiv paper. Automated research stores it as `ok`, with the excerpt and `content_fetched_at` set.
2. The user clicks "Dig Deeper" while arXiv is answering 403.
3. Afterwards the row is `skipped_guardrail` with `extracted_excerpt = NULL` and `content_fetched_at = NULL`. With 404 it is `failed`, also with `NULL`.

A transient 503/429 does the same on attempt 2, after the one allowed release. arXiv rate-limiting automated clients is a realistic trigger. The lost excerpt also drops out of the 7-day cross-item cache, which only reads `ok` rows.

**Fix — invariant:** *only a successful fetch replaces a stored excerpt.*
- A non-`ok` outcome for a canonical URL that already has an `ok` row for this item must leave the excerpt, title, page count, `content_fetched_at` and `fetch_status` untouched. It is logged, and at most it updates a separate last-error field or `fetched_at`.
- The forced re-enrichment then still sees the source.
- One way to do this: `ON CONFLICT … DO UPDATE … WHERE EXCLUDED.fetch_status = 'ok' OR research_sources.fetch_status <> 'ok'`. Rows not written this way must not count towards `rows_written` or the sync events.
- The design has no rule for the policy-blocked case, where the feed's `fetch_pdfs` was later turned off. I recommend keeping the content there too, because it was fetched legitimately. If the owner prefers that turning PDFs off drops stored PDF excerpts, that is a separate, explicit cleanup, not a side effect of a fetch.

**Regression test:** parametrize over 403, 404, 503 on both attempts, and a policy-blocked PDF:
1. Seed an `ok` row by running research once.
2. Run a `user_request` job with `force_refetch = true` against a failing source.
3. Assert that the row is still `ok` with its excerpt and original `content_fetched_at`.
4. Assert that the chained priority-10 enrichment's prompt includes the research block (`has_research_sources`).

---

## Minor

### Z-02 — An automated research request merged into a running "Dig Deeper" job replaces its forced priority-10 enrichment with an automated priority-50 rerun (*verified by reproduction up to the queued priority-50 job; the final skip found by code reading*)

**Location:** `mini_research.py:1329-1358`. When `rerun_requested` is set, Step 3 re-enqueues `mini_research` using only the merged `rerun_*` fields (`rerun_trigger_reason`, `rerun_priority`). The `elif trigger_reason == "user_request"` branch at `:1359`, which chains `enrich_item` at priority 10 with `force` and `skip_inheritance`, is skipped.

**Failure scenario (reproduced):**
1. A "Dig Deeper" job is running for an item the user has already read.
2. During Step 2, an automated path calls `enqueue_or_merge_research_job(trigger_reason="feed_policy", priority=50)`. The automated paths are `cluster_item` completion, feed backfill and `smartrss llm backfill`.
3. The Dig Deeper run completes. The only follow-up job is `mini_research` at priority 50 with `trigger_reason = feed_policy`, `force_refetch = false` and no `force`.
4. That run skips the sources it just fetched and chains `enrich_item` at priority 50 without `force`. For a read item, `enrich_item.py:717` (`job.priority >= 50 and … state != 'unread'`) skips it.

The Dig Deeper's sources are stored, but its synthesis is never produced. This breaks the `F-02` invariant ("every accepted Dig Deeper request MUST be honoured with at least the options it carried").

**Fix — invariant:** *a run that was itself a `user_request` always ends with a priority-10 forced enrichment that sees its sources, whatever reruns were merged into it.*
- When the completing run's trigger is `user_request`, merge its own options into the rerun: trigger `user_request`, priority `LEAST(10, rerun_priority)`, and `force`/`skip_inheritance` on the eventual enrichment.
- Alternatively, chain the priority-10 forced enrichment and drop an automated rerun that asks for nothing stronger than what just ran.

**Regression test:** a running `user_request` job with an automated merge injected through `on_after_step2_io`. Drain the follow-ups and assert that a priority-10 `enrich_item` with `force` is queued.

### Z-03 — PDF candidates blocked by policy use up `research_max_sources_per_item`, so fetchable HTML and repo sources are never tried (*verified by reproduction*)

**Location:** `domain/research.py:618` (`ranked[:max_sources]`). The policy block itself is at `mini_research.py:480`.

**Problem:**
- With `effective_fetch_pdfs = False`, direct `.pdf` candidates keep their Tier-A score (120). `discover_candidates` returns them in the top `max_sources`, and `_fetch_single_candidate` immediately records them as `skipped_guardrail`.
- The design (§5.1) says that *"the top blocked PDF candidate is recorded"*. That means one record that tells the user why; the remaining slots should go to fetchable sources (§5.2 step 4: *"HTML/abstract/repo sources are fetched and direct PDFs are recorded as `skipped_guardrail`"*).

**Failure scenario (reproduced):**
- Setup: `research_policy = {enabled: true, fetch_pdfs: false}` and `max_sources = 2`. The post links two PDFs and `github.com/acme/model` (anchor text "source code repository").
- `discover_candidates` returns the two PDFs only. Both are skipped, the repository is never fetched, and the item gets zero `ok` sources.

**Fix — invariant:** *when PDFs are blocked, at most one blocked PDF candidate is recorded, and it does not use up a fetch slot.* The `max_sources` slots go to candidates that can actually be fetched.

**Regression test:** the setup above. Assert one `skipped_guardrail` PDF row plus a fetched repo row.

### Z-04 — With the heuristic trigger on, `raw_summary` is parsed synchronously on the event loop at every automated entry point (*verified by measurement*)

**Location:**
- `domain/research.py:724`: `should_auto_research` calls `extract_links_from_summary_html` inline.
- Callers:
  - `mini_research.py:280` (`chain_research_or_enrich`), which serves `cluster_item.py:1185` and `:1415`, `enrich_item.py:1481` (`llm backfill`) and `api/routes/feeds.py:364` (feed backfill, ≤ 200 items per request);
  - `enrich_item.py:615` (the inheritance check).

**Problem:** the design (`F-12`, `L3`) requires `raw_summary` link parsing to run in `asyncio.to_thread`. Step 1 of `mini_research` does this, but `should_auto_research` does not. A 256 KiB link-dense summary (the `MAX_HTML_PARSE_CHARS` cap) takes **~96 ms** per call. A 200-item feed backfill on the API therefore blocks the API event loop for up to about 19 s in the worst case. Realistic summaries cost 1–2 ms each.

This only happens when `research_auto_heuristic_enabled = True`, which is not the default (`Q-1`).

**Fix — invariant:** *no `raw_summary` HTML parsing on the event loop.* Either let `should_auto_research` take pre-parsed summary links (callers parse them with `asyncio.to_thread`, batching the parse once per backfill request), or make the helper async and offload the parse.

**Regression test:** spy on `extract_links_from_summary_html` and assert that it never runs on the event-loop thread when `chain_research_or_enrich` and the feed-backfill route run with the heuristic enabled.

### Z-05 — Several `F-01` and `C3` error paths are never run by a test (*found from the coverage `Missing` column*)

`make check` shows these lines uncovered:
- **`extract/client.py:318-324`**: a non-zero exit or signal from the PDF child (SIGKILL, SIGSEGV, SIGXCPU, the `134`/`137`/`139` codes) is mapped to `failed` / "PDF exceeded memory limit".

  `F-01` makes this mapping the safety net for a child that dies without reaching the runner's `RuntimeError`/`MemoryError` handler. The text-bomb test exercises only the runner-side path.
- **`mini_research.py:1321-1322`**: the lease is lost at the **fenced completion** after `research_sources` were already upserted. The test must show that rolling back discards the rows, the search-index rebuild and the sync events (`C2`/`C3`).

  `1f-T08(a)` only reaches the earlier unlocked pre-check at `:1201`, which aborts before any write.
- **`mini_research.py:851-852`**: the lease is lost on the research-disabled short-circuit.
- **`mini_research.py:1186-1187`, `:1456-1457` and `:1458→1472`**: the item disappears before Step 3, and the dead-letter hook runs for a missing item or an inactive feed.

**Fix:** add tests for each path.
- Use a stub runner module that kills itself with SIGKILL or SIGSEGV for the client mapping. `extract_pdf_isolated` already accepts `runner_module`.
- Use a `before_cursor_execute` or `on_after_step2_io` hook that steals the lease between the upserts and the fenced `UPDATE jobs`, then assert that there are zero `research_sources` rows and zero `sync_changes`.

---

## Nit

### Z-06 — The `F-01` formula assumes ≤ 4 buffered bodies, but `WORKER_IO_CONCURRENCY` can be set as high as 64

`WORKER_OVERHEAD_MIB = 384` includes "≤ 4 buffered bodies", and at the default the measurement above confirms it. At `research_max_pdf_mb = 50`, each I/O task can hold one body of about 50 MiB, plus a transient copy of the same size during `b"".join`.

With `WORKER_IO_CONCURRENCY = 8`, the buffered bodies alone reach about 400 MiB, and the 1,920 MiB ceiling no longer holds. The `1f-T04(j)` formula test does not include this term.

**Fix:** either include `WORKER_IO_CONCURRENCY × research_max_pdf_mb` in the formula and its test, or document the limit next to `WORKER_IO_CONCURRENCY` in `.env.example` and `docker-compose.yml`.

### Z-07 — `smartrss research run --execute` parses PDFs in whichever container runs the CLI

`cli.py:1195`: `--execute` calls `run_worker_once(stage="research")` in the same process. The README shows `docker compose exec api smartrss research run …`, so adding `--execute` there would run PDF subprocesses inside the `api` container. §2.1 says extraction subprocesses run *"exclusively … from the worker process (never from `api`)"*.

**Fix:** document `--execute` as worker-container-only, using `docker compose run --rm -T worker …`, or drop the flag.

### Z-08 — Legacy arXiv IDs with a subject subclass are not rewritten

`_ARXIV_ID_RE` (`research.py:26`) matches `hep-th/9901001` but not `math.GT/0309136`, because the class pattern `[a-z\-]+` excludes `.`. `https://arxiv.org/abs/math.GT/0309136` stays an HTML abstract page and is not rewritten to `/pdf/math.GT/0309136.pdf`. Old papers are rarely linked from current feeds, so this is a nit.

**Fix:** allow `[a-z\-]+(?:\.[A-Z]{2})?/\d{7}`, with a unit case.

---

## Test matrix mapping (`1f-T01`–`1f-T16`)

| ID | Test(s) | Verdict |
| :--- | :--- | :--- |
| `1f-T01` | `test_1f_t01_schema_constraints_app_settings_and_synclog_guard` | ✅ |
| `1f-T02` | `test_1f_t02_safe_http_media_type_header_gating_and_byte_caps`, `test_1f_t02_domain_rate_limiter_arxiv_politeness` | ✅ (SSRF on redirects is inherited from `SafeHttpClient`, which every research fetch uses) |
| `1f-T03` | `test_1f_t03_static_pymupdf_lxml_and_uv_lock_pin_guards` | ✅ |
| `1f-T04` | `…_sandboxed_pdf_clean_encrypted_scanned_pages_corrupt` (a–f), `…_flate_text_bomb_bounded_by_rlimit_as` (g), `…_rlimit_fsize_zero_forbids_disk_writes` (i), `…_container_memory_budget_formula_matches_docker_compose` (j) | ⚠️ (h) relies on the shared subprocess timeout tests from `1a`; the client-side signal/OOM mapping is uncovered (`Z-05`); the formula omits buffered bodies (`Z-06`) |
| `1f-T05` | `test_1f_t05_html_link_harvesting_depth_cap_and_filtering`, `test_1f_t05_extract_content_persists_and_y05_boilerplate_clears_extracted_links` | ✅ |
| `1f-T06` | four `test_1f_t06_*` unit tests, including the Hypothesis property test `…_property_discover_candidates_deduped_bounded_and_acyclic` | ✅ (did not catch `Z-03`) |
| `1f-T07` | `…_t07a_run_once_research_stage…`, `…_t07b_all_four_automated_entry_points…` (parametrized ×4), `…_t07c_manual_re_enrich_reuses…` | ✅ |
| `1f-T08` | `…_t08_d_prime_queued_and_running_payload_merge_f02`, `…_t08_lease_loss_dead_letter_fingerprint_and_lock_order`, `…_t08c_concurrent_research_commit…`, `…_chain_policy_timeout_and_midflight_pdf_toggle` | ⚠️ (a) covers only the pre-check abort (`Z-05`); the merge into a running `user_request` job is untested (`Z-02`) |
| `1f-T09` | `test_1f_t09_non_self_renewing_7day_cache_and_idempotency` | ✅ (no case where a re-fetch fails after an `ok` row exists, `Z-01`) |
| `1f-T10` | `test_1f_t10a…`, `t10b`, `t10c`, `t10d`, `test_1f_t10e_y10_f07_context_overflow_exact_recovery_sequence`, `…_budget_split_tiny_context…` | ✅ |
| `1f-T11` | `test_1f_t11a_inherited_hydration_peer_sync_and_fts_preservation`, `t11c` (shared vector), `t11d`, `t11e` | ✅ |
| `1f-T12` | `test_1f_t12_api_contracts_settings_bounds_and_sync_guard` | ✅ |
| `1f-T13` | `test_1f_t13_cli_research_settings_and_restore_drill_parity` | ✅ |
| `1f-T14` | `frontend/src/test/unit/research_1f.test.tsx` (11 tests, including the shared representative vector) | ✅ |
| `1f-T15` | `frontend/src/test/e2e/research_1f.spec.ts` | ✅ (passed in `make test-e2e`) |
| `1f-T16` | `tests/live/test_1f_live_llm_research.py` | ✅ (re-run live, see below) |

## Design-review carry-over checks

- **`F-01` budget at maximum settings**: verified (see Review outcome). It holds at the default I/O concurrency; `Z-06` covers higher settings.
- **`Semaphore(2)` for HTML subprocesses**: this applies to all HTML extraction in the worker, including `extract_content`, which previously ran up to 4 at a time. This is the accepted `F-01` trade-off; I'm noting it here rather than raising a finding. Watch `extract_content` queue latency (`stage_metrics` p95) during the next live trial.
- **`F-14` README reference**: the README License section now names PyMuPDF `>=1.28.2,<1.29` as the `1f` PDF backend under AGPL-3.0 ✅.

## Docs

The status headers agree everywhere ("Implemented — In Implementation Review"):
- the design header;
- `docs/design/README.md`;
- the `docs/README.md` Component Designs row;
- the `AGENTS.md` Current Phase line;
- the root `README.md` Current Implementation line.

`data-model.md` (`research_sources`, `items.extracted_links`, the eight `app_settings` columns) and `architecture.md` (research budget, `F-05` inheritance) are updated. There are no new environment variables, as the design said. This review adds its own `docs/README.md` row.

## Verification performed

- **`make check`** (at `7d141a8`): exit 0.
  - Backend: ruff, format and mypy are clean. **364 passed**, 3 deselected (`live_llm`), up from 324 at the `1a`–`1e` close-out. Total coverage **92.87%**.
  - All **28** critical modules are ≥ 90%. The new ones are `domain/research.py` at 96.57% and `worker/stages/mini_research.py` at 93.64%; `extract/client.py` is at 91.71%.
  - Client runner: 32 passed, 94.87%.
  - Frontend: lint and typecheck are clean; **88 passed** (10 files); all critical and core gates pass.
- **`make test-e2e`**: **11 passed**, including `1f-T15`.
- **Live `1f-T16`** (`pytest -m live_llm`, local Ollama `qwen3.5:35b-a3b-q8_0-ctx256k`, `LLM_NUM_CTX = 8192`): passed. `wall_ms = 32357`, `prompt_tokens = 1293`, `completion_tokens = 453`; the `research_context` was grounded in the extracted metrics, and the injection probe was not followed.
- **PDF memory at the maximum setting**: I generated 19.7 MiB and 48.7 MiB image-heavy PDFs with PyMuPDF and fed them to `python -m smartrss.extract.runner` through the real binary-framed header. Both returned `ok`, peaking at 104 MiB and 163 MiB RSS respectively (`/usr/bin/time -f %M`).
- **Parent buffering**: the worker's import graph takes 77 MiB RSS. Four concurrent `_read_bounded_body` calls of 48 MiB with PDF sniffing reached an HWM of 368 MiB; the harness held its own 48 MiB copy.
- **Text bomb**: `_make_flate_text_bomb_pdf(700)` → `failed`, "PDF exceeded memory limit" in 0.67 s, through the runner-side handler.
- **`Z-01`**: a temporary integration test, since deleted, parametrized over 403 and 404:
  1. Run research once, giving `ok` with an excerpt.
  2. Run a `user_request` job with `force_refetch` against a failing source.
  3. The row became `skipped_guardrail` (403) or `failed` (404), with `extracted_excerpt = NULL` and `content_fetched_at = NULL`.
- **`Z-02`**: a temporary integration test, since deleted. A running `user_request` job on a read item, with a `feed_policy` merge injected through `on_after_step2_io`.
  - The follow-up was `mini_research` at priority 50 (`feed_policy`, `force_refetch = false`), and no priority-10 `enrich_item` was chained.
  - Draining that follow-up queued `enrich_item` at priority 50 without `force`, which the guard at `enrich_item.py:717` skips for read items.
- **`Z-03`**: called `discover_candidates` directly with two `.pdf` links and a GitHub repository, `fetch_pdfs = False` and `max_sources = 2`. It returned only the two PDFs, at score 120 each.
- **`Z-04`**: `should_auto_research` with the heuristic on and a 256 KiB link-dense summary took 95.9 ms per call (10 calls).
- **`Z-08`**: `rewrite_primary_source_url("https://arxiv.org/abs/math.GT/0309136")` returned the URL unchanged (`is_pdf = False`).
- The working tree was restored after the reproductions. `git status` shows only the untracked `.env.1a-1c`.

---

## Resolutions (2026-11-30)

All 8 findings (`Z-01`–`Z-08`) have been fixed on `milestone/1f` with revert-proven regression tests, coverage verification, and synced docs (`docs/design/1f-mini-research-and-pdfs.md`, `docs/review-checklist.md` `D9`, `.env.example`, `docker-compose.yml`, `README.md`, `docs/README.md`).

- **Z-01 (Major)** — Fixed. Guarded the Step 3 `research_sources` `ON CONFLICT (item_id, canonical_source_url) DO UPDATE` with `where=sa.or_(ins_stmt.excluded.fetch_status == "ok", ResearchSource.fetch_status != "ok")` and `.returning(ResearchSource.id)` (`backend/src/smartrss/worker/stages/mini_research.py:1237-1305`), so non-`ok` re-fetches never overwrite an existing `ok` row's excerpt, title, page count, `content_fetched_at`, or `fetch_status`, emit zero redundant `item` `sync_changes` events, and log `mini_research_preserved_existing_ok_source`. Added checklist item `D9` to `docs/review-checklist.md`.
  - Test: `test_z01_failed_refetch_preserves_ok_source_and_research_context` (`backend/tests/integration/test_1f_review_regressions.py`, parametrized over `403`, `404`, `503` on both attempts, and `policy_blocked_pdf`).
  - Evidence: Reverted the `where=` guard → all 4 parametrized cases failed (`AssertionError: assert 'skipped_guardrail' == 'ok'` / `assert 'failed' == 'ok'`); restored → 4/4 passed (verifying preserved excerpt + `content_fetched_at`, zero extra `sync_changes`, and chained P10 forced enrichment receives `include_research_context=True` with the preserved excerpt). Fixed lines covered (`mini_research.py` 96.03%).
- **Z-02 (Minor)** — Fixed. Preserved `user_request` semantics (`trigger_reason="user_request"`, `priority=min(rerun_prio, 10)`, `include_pdfs_override`, `skip_inheritance`) whenever a completing `user_request` run schedules a merged rerun (`backend/src/smartrss/worker/stages/mini_research.py:1347-1388`), and propagated `rerun_skip_inheritance` through `mark_running_research_job_rerun` and `_strip_rerun_payload_expr` (`backend/src/smartrss/jobs/queue.py:70-108,338-395`).
  - Test: `test_z02_automated_merge_into_running_dig_deeper_preserves_forced_enrichment` (`backend/tests/integration/test_1f_review_regressions.py`, on an already-`read` item with an automated `feed_policy` priority-50 merge injected via `on_after_step2_io`).
  - Evidence: Reverted `trigger_reason == "user_request"` promotion in Step 3 → test failed (`assert 50 == 10` on follow-up `mini_research` job); restored → passed (follow-up runs at P10 with 0 redundant HTTP fetches and chains P10 `force=True` `enrich_item` that enriches the read item with `research_context`). Fixed lines covered.
- **Z-03 (Minor)** — Fixed. When `effective_fetch_pdfs` is `False`, `discover_candidates` reserves all `max_sources` slots for fetchable non-PDF candidates and appends at most one top blocked PDF candidate (`backend/src/smartrss/domain/research.py:616-629`), and Step 2 Hop-2 slot accounting excludes policy-blocked PDF records (`backend/src/smartrss/worker/stages/mini_research.py:1030-1079`). Updated the `1f-T06` Hypothesis property test to assert the stronger invariant.
  - Tests: `test_z03_blocked_pdfs_do_not_consume_fetch_slots` (`backend/tests/unit/test_1f_research_domain.py`) and `test_z03_pipeline_blocked_pdfs_still_fetch_repo_source` (`backend/tests/integration/test_1f_review_regressions.py`).
  - Evidence: Reverted `discover_candidates` slice → unit test failed (`AssertionError: assert 2 == 1`) and integration test failed (`AssertionError: assert 'skipped' == 'ok'`); restored → both passed (1 `skipped_guardrail` PDF + 1 `ok` GitHub repo row). Fixed lines covered (`domain/research.py` 95.89%, `mini_research.py` 96.03%).
- **Z-04 (Minor)** — Fixed. Added optional `summary_links` to `should_auto_research` and added `should_auto_research_async` offloading `extract_links_from_summary_html` via `asyncio.to_thread` (`backend/src/smartrss/domain/research.py:710-805`). Updated all async callers: `chain_research_or_enrich` (`backend/src/smartrss/worker/stages/mini_research.py:253-301`), `run_enrich_item` lazy inheritance check (`backend/src/smartrss/worker/stages/enrich_item.py:615-638`), and single-batch `asyncio.to_thread` pre-parsing in `POST /api/v1/feeds/{feed_id}/re-enrich-unread` (`backend/src/smartrss/api/routes/feeds.py:357-405`).
  - Test: `test_z04_heuristic_summary_parsing_never_runs_on_event_loop_thread` (`backend/tests/integration/test_1f_review_regressions.py`), spying on `extract_links_from_summary_html` across all 3 paths (`chain_research_or_enrich`, feed backfill API route, and `enrich_item` lazy inheritance).
  - Evidence: Reverted each of the 3 paths independently: (1) reverted `asyncio.to_thread` in `should_auto_research_async` → failed at line 677 (`assert <loop_tid> != <loop_tid>`); (2) reverted `asyncio.to_thread` in `api/routes/feeds.py` → failed at line 701 (`assert <loop_tid> != <loop_tid>`); (3) reverted `enrich_item.py` to sync `should_auto_research` → failed at line 792 (`assert <loop_tid> != <loop_tid>`); restored all 3 → passed. Fixed lines covered.
- **Z-05 (Minor)** — Fixed. Added boundary and integration tests covering every previously uncovered `F-01` and `C2`/`C3` error path:
  - `test_z05_pdf_subprocess_signal_and_nonzero_exit_mapping` (`backend/tests/boundary/test_1f_safe_http_and_pdf.py` + `tests/boundary/_extractor_test_runners.py`): covers `SIGKILL`, `SIGSEGV`, exit `137` (`"PDF exceeded memory limit"`), exit `42`, and malformed JSON (`extract/client.py:318-329` now 100% covered; `extract/client.py` 91.71% → 94.74%).
  - `test_z05_fenced_lease_loss_rollback_and_edge_paths` (`backend/tests/integration/test_1f_review_regressions.py`): (a) steals lease via `before_cursor_execute` *after* `INSERT INTO research_sources` + FTS rebuild and *before* fenced `UPDATE jobs ... RETURNING payload` (`mini_research.py:1344-1345`), verifying complete rollback (0 `research_sources` rows, 0 new `sync_changes`, FTS unchanged, 0 chained `enrich_item` jobs); (b) lease loss on Step 1 `research_enabled=False` short-circuit (`:851-852`); (c) item deletion before Step 3 (`:1186-1187`); (d) `handle_reaped_research_dead_letter` skip on paused feed (`:1495->1509`). (`mini_research.py` 93.64% → 96.03%.)
- **Z-06 (Nit)** — Fixed. Split `WORKER_OVERHEAD_MIB` into `WORKER_BASE_OVERHEAD_MIB (184) + io_concurrency * max_pdf_mb` in `compute_worst_case_container_memory_mib` (`backend/src/smartrss/extract/client.py:32-89`), updated `test_1f_t04_container_memory_budget_formula_matches_docker_compose` to parse `WORKER_IO_CONCURRENCY` from `docker-compose.yml` and assert higher concurrency exceeds the 2 GiB budget, and documented the `WORKER_IO_CONCURRENCY <= 4` sizing limit in `.env.example`, `docker-compose.yml`, and `docs/design/1f-mini-research-and-pdfs.md` §2.1.
- **Z-07 (Nit)** — Fixed. Documented `smartrss research run --execute` as worker-container-only (`docker compose run --rm -T worker smartrss research run <item_id> --execute`; never run `--execute` inside `api`) in `backend/src/smartrss/cli.py:1193-1202`, `README.md`, and `docs/design/1f-mini-research-and-pdfs.md` §8.3.
- **Z-08 (Nit)** — Fixed. Updated `_ARXIV_ID_RE` (`backend/src/smartrss/domain/research.py:27`) to accept optional legacy subject subclasses (`[a-z\-]+(?:\.[a-z]{2})?/\d{7}`).
  - Test: `test_z08_legacy_arxiv_subclass_rewrite` (`backend/tests/unit/test_1f_research_domain.py`).
  - Evidence: Reverted regex → failed (`assert ('https://arxiv.org/abs/math.GT/0309136', 'arxiv', False) == ('https://arxiv.org/pdf/math.GT/0309136.pdf', 'arxiv', True)`); restored → passed. Fixed lines covered.

### Verification Summary (`make check`)
- **Backend:** `ruff check` + `ruff format --check` (136 files clean), `mypy src` (0 issues across 72 files), `pytest` **375 passed** (3 `live_llm` deselected), **93.02% total coverage**, **28/28 critical modules ≥ 90%** (`extract/client.py` **94.74%**, `domain/research.py` **95.89%**, `worker/stages/mini_research.py` **96.03%**).
- **Client runner:** **32 passed**, **94.87% coverage** (≥ 90% gate).
- **Frontend:** `eslint` + `prettier` + `tsc --noEmit` clean, Vitest **10 files / 88 passed**, **92.44% coverage**, all critical (≥ 90%) and core (≥ 80%) gates passed.

## Verification pass (2026-11-30)

**Scope:** `milestone/1f` at `4804c80` (fix commit `4804c80` on top of `7d141a8`).

**`make check`:** exit 0.
- Backend: **375 passed**, 3 deselected (`live_llm`), matching the resolution's count; total coverage **93.01%** (the resolution says 93.02%, which is within run-to-run variation).
- All 28 critical modules are ≥ 90%: `extract/client.py` 94.74%, `domain/research.py` 95.89%, `worker/stages/mini_research.py` 96.03%, `jobs/queue.py` 92.51%, `worker/stages/enrich_item.py` 94.17%.
- Client runner: 32 passed, 94.87%. Frontend: 88 passed; all gates pass.

**Revert checks.** For each fixed path I disabled the fix with a minimal edit, ran the cited test with `-k`, then restored the file and confirmed the restore by SHA-256. The tree is clean afterwards (only the untracked `.env.1a-1c`).

| Finding | Fixed path | Revert result |
| :--- | :--- | :--- |
| `Z-01` | `ON CONFLICT … DO UPDATE … WHERE EXCLUDED.fetch_status = 'ok' OR research_sources.fetch_status <> 'ok'` (`mini_research.py`) | `test_z01_…` fails 4/4 (`403`, `404`, `503`, `policy_blocked_pdf`) ✅ |
| `Z-02` | `user_request` trigger promotion on a merged rerun | `test_z02_…` fails (`assert 50 == 10`) ✅ |
| `Z-02` | `rerun_prio = min(rerun_prio, 10)` | `test_z02_…` fails (`assert 50 == 10`) ✅ |
| `Z-02` | carry `include_pdfs_override` into the rerun | `test_z02_…` fails (`assert False is True`) ✅ |
| `Z-02` | carry `rerun_skip_inheritance` into the rerun (`mini_research.py`; `queue.py` merge and requeue promotion) | **full suite stays green (375 passed)**: untested ⚠️ |
| `Z-03` | `discover_candidates` keeps fetchable slots plus ≤ 1 blocked PDF | unit and integration `test_z03_…` both fail (`assert 2 == 1`) ✅ |
| `Z-03` | hop-2 slot count excludes policy-blocked PDFs (`fetched_outcomes_count`) | **full suite stays green (375 passed)**: untested ⚠️ |
| `Z-04` | `asyncio.to_thread` in `should_auto_research_async` | `test_z04_…` fails at the `chain_research_or_enrich` assertion ✅ |
| `Z-04` | `asyncio.to_thread(_parse_batch)` in the feed backfill route | `test_z04_…` fails at the feed-route assertion ✅ |
| `Z-04` | `enrich_item` lazy-inheritance check uses the async wrapper | `test_z04_…` fails at the `enrich_item` assertion ✅ |
| `Z-05` | fenced Step 3 completion (`locked_by` / `attempts`) | `test_z05_fenced_lease_loss_rollback_and_edge_paths` fails (the run reports `ok` instead of `lease_lost`) ✅ |
| `Z-05` | client signal/OOM mapping to "PDF exceeded memory limit" | `test_z05_pdf_subprocess_signal_and_nonzero_exit_mapping` fails ✅ |
| `Z-08` | `_ARXIV_ID_RE` subclass group | `test_z08_legacy_arxiv_subclass_rewrite` fails ✅ |

**Verdicts:**

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `Z-01` (Major) | ✅ resolved | The guard reverts as shown above. The test also asserts that the excerpt and `content_fetched_at` are kept, that no `sync_changes` are emitted, and that the priority-10 enrichment receives the research block. `research_sources` has no other writer. The transient path persists only on attempt 2, so it goes through the same guard. The `needs_rerun` path already persists only `ok` outcomes. One telemetry side effect is recorded as `Z-01-F1` (Nit). |
| `Z-02` (Minor) | ⚠️ partially resolved | The trigger, priority and `include_pdfs` carries are each proven. The `rerun_skip_inheritance` carry is untested (`Z-02-F1`). The release path keeps `user_request` through `_strip_rerun_payload_expr`, and `_requeue_priority_expr` takes `LEAST(priority, rerun_priority)`; both read correctly. |
| `Z-03` (Minor) | ⚠️ partially resolved | The candidate-selection fix is proven by unit and integration tests. The hop-2 accounting change is untested (`Z-03-F1`). |
| `Z-04` (Minor) | ✅ resolved | All three paths are proven. No synchronous `extract_links_from_summary_html` call remains on an async path: the only callers left are inside `asyncio.to_thread` and the synchronous `should_auto_research`, which every async caller now reaches with pre-parsed links. |
| `Z-05` (Minor) | ✅ resolved | `extract/client.py:318-329` is covered. The fenced-completion rollback test fails when the fence is removed. The `Missing` column no longer lists `mini_research.py:851-852`, `1186-1187` or `1321-1322`. |
| `Z-06` (Nit) | ✅ resolved | `WORKER_BASE_OVERHEAD_MIB (184) + WORKER_IO_CONCURRENCY × 50` is in the formula. The `1f-T04` test reads `WORKER_IO_CONCURRENCY` from `docker-compose.yml`. Sizing is documented in `.env.example`, `docker-compose.yml` and design §2.1. The measured baseline (77 MiB) is well under 184. |
| `Z-07` (Nit) | ✅ resolved | `--execute` is documented as worker-container-only in the CLI help, the README (`docker compose run --rm -T worker …`) and design §8.3. |
| `Z-08` (Nit) | ✅ resolved | Revert-proven, as shown above. |

### Follow-ups

- **`Z-02-F1` (Minor, test gap):** the `rerun_skip_inheritance` carry has no test. It covers `mark_running_research_job_rerun`, the requeue promotion in `_strip_rerun_payload_expr`, and the Step 3 merge.
  - The case it protects: a `chain_research_or_enrich` request with `skip_inheritance = true` (an opted-in duplicate `B` whose primary does not meet `B`'s policy, `F-05`) is merged into a running automated job for `B` that has `skip_inheritance = false`.
  - **Expected test:** inject that merge with `on_after_step2_io` and drain the follow-up with no `ok` source. Assert that the rerun payload, and the `enrich_item` it chains, carry `skip_inheritance = true`. Then repeat through a transient release to cover the promotion SQL.
  - Each piece must fail when reverted on its own.
- **`Z-03-F1` (Minor, test gap):** hop-2 slot accounting (`total_sources_after = … + fetched_outcomes_count`) has no test.
  - **Expected test:** `fetch_pdfs = false`, `max_hops = 2` (cap 2), `max_sources = 2`. The item links one blocked PDF and one HTML landing page whose harvested links include a Tier-A target. Assert that the hop-2 fetch happens, which it would not if the blocked PDF counted against the slots.
- **`Z-01-F1` (Nit, introduced by the fix):** a failed re-fetch that preserves an existing `ok` row is still counted in `persisted_failed` (`mini_research.py:1431-1438`).
  - Effect: the run records `stage_metrics.status = 'failed'`, reports `sources_failed`, and does not increment `items_researched`, although the item ends with an `ok` source. Design §6.2 `E2` defines `ok` as *"at least one source ended with `fetch_status == 'ok'`"*.
  - **Expected fix:** count preserved rows as `ok` for the metric (or exclude them from `persisted_failed`), and assert the metric in `test_z01_…`.

**Drift checks:**
- One `docs/README.md` row for this review.
- The status headers agree: the design header, `docs/design/README.md`, `AGENTS.md` and the root `README.md` all say "Implemented — In Implementation Review".
- `CRITICAL_MODULES` is unchanged at 28 and matches design §11.1.
- `docs/review-checklist.md` gained `D9`.
- No new untracked files.

**Residual risks:** none need owner acceptance. All three follow-ups are test gaps or telemetry; behaviour, as I read it, is correct.

**Status:** `Addressed — verification found follow-ups` (`Z-02-F1`, `Z-03-F1`, `Z-01-F1`).

---

## Follow-up Resolutions (2026-11-30)

All 3 pass-1 follow-ups (`Z-02-F1`, `Z-03-F1`, `Z-01-F1`) have been addressed with 5 independent revert-proven checks:

- **`Z-01-F1` (Nit)** — Fixed. Tracked actually written rows (`written_outcomes`) separately from `preserved_existing_ok` in Step 3 of `run_mini_research` (`backend/src/smartrss/worker/stages/mini_research.py:1242,1303,1434-1474`), counting `preserved_existing_ok` in `persisted_ok` (`sources_ok`) and excluding preserved rows from `persisted_failed`/`persisted_skipped` so `StageMetric.status == 'ok'` and `items_researched` increments per Design §6.2 `E2`.
  - Test: `test_z01_failed_refetch_preserves_ok_source_and_research_context` (`backend/tests/integration/test_1f_review_regressions.py`, parametrized over `403`, `404`, `503` ×2, `policy_blocked_pdf`), asserting `final_out.metric_status == "ok"`, `sources_ok == 1`, `sources_failed == 0`, `sources_skipped == 0`, and latest `StageMetric.status == "ok"`.
  - Evidence: Reverted `persisted_ok`/`persisted_failed` to count over raw `outcomes_to_persist` → all 4 parametrized cases failed (`assert 'skipped' == 'ok'` / `assert 'failed' == 'ok'`); restored → 4/4 passed. Fixed lines covered (`mini_research.py` 96.22%).
- **`Z-02-F1` (Minor, test gap)** — Fixed. Added `test_z02_f1_rerun_skip_inheritance_carry_and_transient_requeue_promotion` (`backend/tests/integration/test_1f_review_regressions.py`) covering both Step 3 rerun carry (Part A) and transient 503 release/requeue promotion via `_strip_rerun_payload_expr` (Part B), draining with 0 `ok` sources and asserting `skip_inheritance is True` on both the rerun/requeued `mini_research` job and the chained `enrich_item` job.
  - Evidence (3 independent revert checks):
    1. Reverted `rerun_skip_inheritance` write in `mark_running_research_job_rerun` (`jobs/queue.py`) → `test_z02_f1` failed at line 1168 (`assert False is True`); restored → passed.
    2. Reverted `post_payload.get("rerun_skip_inheritance", False)` read in Step 3 (`mini_research.py`) → `test_z02_f1` failed at line 1168 (`assert False is True`); restored → passed.
    3. Reverted `rerun_skip_inheritance` promotion/strip in `_strip_rerun_payload_expr` (`jobs/queue.py`) → `test_z02_f1` failed at line 1251 (`assert False is True`); restored → passed.
- **`Z-03-F1` (Minor, test gap)** — Fixed. Added `test_z03_f1_hop2_slot_count_excludes_policy_blocked_pdf` (`backend/tests/integration/test_1f_review_regressions.py`) with `fetch_pdfs=False`, `max_hops=2` (cap 2), `max_sources=2`, 1 blocked PDF + 1 HTML project landing page linking a Tier-A arXiv abstract page, asserting all 3 rows persist (1 `skipped_guardrail` hop-1 PDF + 1 `ok` hop-1 HTML + 1 `ok` hop-2 arXiv).
  - Evidence: Reverted `fetched_outcomes_count` → `len(outcomes)` at `mini_research.py:1076` → `test_z03_f1` failed at line 1380 (`assert 1 == 2`, hop-2 skipped); restored → passed. Fixed lines covered.

### Pass-2 Verification Summary (`make check`)
- **Backend:** `ruff check` + `ruff format --check` (136 files clean), `mypy src` (0 issues across 72 files), `pytest` **377 passed** (3 `live_llm` deselected), **93.00% total coverage**, **28/28 critical modules ≥ 90%** (`worker/stages/mini_research.py` **96.22%**, `domain/research.py` **95.89%**, `extract/client.py` **94.74%**, `jobs/queue.py` **92.51%**).
- **Client runner:** **32 passed**, **94.87% coverage**.
- **Frontend:** `eslint` + `prettier` + `tsc --noEmit` clean, Vitest **10 files / 88 passed**, **92.44% coverage**, all critical/core gates passed.

## Verification pass 2 (2026-11-30)

**Scope:** `milestone/1f` at `b3bdf54`, the follow-up fix on top of `4804c80`.

**`make check`:** exit 0.
- Backend: **377 passed**, 3 deselected; the count matches the resolution (375 plus the two new tests). Total coverage **93.02%**.
- All 28 critical modules are ≥ 90%; `worker/stages/mini_research.py` is at 96.22%.
- Client runner: 32 passed, 94.87%. Frontend: 88 passed; all gates pass.

**Revert checks.** I disabled one piece at a time, ran the named test with `-k`, then restored the file and confirmed the restore by SHA-256. The tree is clean afterwards.

| Follow-up | Fixed piece | Revert result |
| :--- | :--- | :--- |
| `Z-01-F1` | preserved `ok` rows counted in `persisted_ok` | `test_z01_…` fails 4/4 ✅ |
| `Z-01-F1` | preserved rows excluded from `persisted_failed` | `test_z01_…` fails for `404` and `503`. It passes for `403` and `policy_blocked_pdf`, as expected: those outcomes are `skipped_guardrail`, not `failed` ✅ |
| `Z-02-F1` | `rerun_skip_inheritance` OR in `mark_running_research_job_rerun` | `test_z02_f1_…` fails (part A, `:1168`) ✅ |
| `Z-02-F1` | Step 3 rerun carry | `test_z02_f1_…` fails (part A, `:1168`) ✅ |
| `Z-02-F1` | promotion in `_strip_rerun_payload_expr` on transient requeue | `test_z02_f1_…` fails (part B, `:1251`) ✅ |
| `Z-03-F1` | hop-2 slot count excludes policy-blocked PDFs | `test_z03_f1_hop2_slot_count_excludes_policy_blocked_pdf` fails (no hop-2 fetch) ✅ |

**Verdicts:**
- `Z-01-F1` ✅ resolved.
- `Z-02-F1` ✅ resolved, so `Z-02` is now ✅.
- `Z-03-F1` ✅ resolved, so `Z-03` is now ✅.
- Together with pass 1, all of `Z-01`–`Z-08` are resolved.

**Drift checks:**
- One `docs/README.md` row for this review.
- The status headers agree ("Implemented — In Implementation Review") in the design header, `docs/design/README.md`, `AGENTS.md` and the root `README.md`.
- `CRITICAL_MODULES` is unchanged at 28.
- The only untracked file is `.env.1a-1c`.

**Residual risks:** none need owner acceptance.

**Status:** `Verified (2026-11-30)`. `1f` is ready for the project owner's implementation-approval decision.

**Owner decision (2026-11-30):** the project owner approved the `1f` implementation after verification pass 2 (`1f` **Implementation Approved**).
