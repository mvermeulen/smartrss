# Design Review — Milestone `1f` Component Design (Mini-Research & Sandboxed PDFs)

- **Date**: 2026-11-30
- **Scope**: [`docs/design/1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) (`In Design Review`, commit `4f971b1`), checked against [`requirements.md`](../requirements.md) (`FR-RES-01`–`03`, `FR-FEED-06`, `US-03`, `NFR-SEC-02`/`03`), [`architecture.md`](../architecture.md) §3–§5, [`data-model.md`](../data-model.md) §4.8, [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md), the `1d` and `1e` designs, the code on `main` it builds on (`jobs/queue.py`, `worker/runner.py`, `worker/stages/{cluster_item,enrich_item,extract_content}.py`, `extract/{client,runner}.py`, `security/safe_http.py`, `frontend/src/reader/clusterGrouping.ts`), and [`review-checklist.md`](../review-checklist.md)
- **Reviewer**: Claude Code (Opus 5.5), at the project owner's request
- **Finding prefix**: `F-`
- **Status**: `Verified (2026-11-30)` — all `F-01`–`F-14` resolved in the design (verification pass 1); **`1f` design Approved by project owner 2026-11-30** (owner decisions recorded 2026-11-30: `Q-1`–`Q-3` Option A; `Q-4` AGPL accepted, pin 1.28.x; `Q-5` Re-enrich reuses existing sources)

## Review outcome

The design is thorough and mostly well-founded. It reuses the patterns that held up in `1a`–`1e`:
- short read → lock-free I/O → short fenced write transactions;
- a strict lock order ending in `sync_state`;
- `SafeHttpClient` for every fetch;
- parsing inside the isolated subprocess, with static guard tests;
- parent `item` upserts for every aggregate change.

The scoping is sensible. Research is opt-in per feed, plus "Dig Deeper" on demand. The domain logic is pure and deterministic, and the excerpts stay server-only. It handles hops and cycles explicitly. Research can never strand an item unenriched (`C12`). The test matrix is broad.

The main risks are in two places: the resource budget for the PDF parser, and how user requests merge into jobs that already exist.

- **`F-01` (verified by reproduction):** two PDF parsers at their 1,536 MiB limit don't fit in the worker's 2 GiB container. The design's text-size cap can't stop a single-page "text bomb", because PyMuPDF builds a page's entire text before the cap is checked. A 3.1 MB PDF reached 1,474 MiB of real memory.
- **`F-02` (code reading of `jobs/queue.py`):** the design says concurrent "Dig Deeper" requests are never lost, but the queue functions it names can't merge a request's options into an existing job. If a research job is already queued, its payload is left unchanged. If one is running, only `rerun_requested` is set. Either way, "Enable PDFs for this feed & Dig Deeper" can silently run without PDFs and without the forced re-enrichment.
- **Minor:**
  - a stale PyMuPDF pin (`F-03`);
  - three enrichment entry points that skip research (`F-04`);
  - duplicates that ignore their own feed's research policy (`F-05`);
  - inherited source lists that don't send a sync event (`F-06`);
  - overflow recovery that contradicts the `Y-10` code (`F-07`);
  - a client comparator left out of scope (`F-08`).

| Severity | Findings |
| :--- | :--- |
| Blocker | — |
| Major | `F-01`, `F-02` |
| Minor | `F-03`, `F-04`, `F-05`, `F-06`, `F-07`, `F-08` |
| Nit | `F-09`, `F-10`, `F-11`, `F-12`, `F-13`, `F-14` (owner-requested) |

**Recommendation:** fix `F-01` and `F-02` in the design before approval. Both change contracts that the implementation and its tests will be built around: the subprocess memory budget, and the queue API for merging requests. The Minors are small edits to the spec. The owner's answers to `Q-1`–`Q-3` and the two new questions (§5) can be given at the same time.

---

## 1. Major

### F-01 — The PDF subprocess memory budget doesn't fit in the worker container, and the text-explosion cap doesn't bound memory

- **Where:** §2.1 (`MAX_CONCURRENT_PDF_SUBPROCESSES = 2`), §2.2.3 and §4.2.3 (`RLIMIT_AS` 1,536 MiB, "container `mem_limit: 2g` enforces hard RSS"), §4.3 step 5 (cumulative 250,000-character / 500,000-byte cap); `docker-compose.yml:111` (`worker` `mem_limit: 2g`); `extract/runner.py:19` (the existing HTML limit is 512 MiB).
- **Problem:**
  1. **The budget doesn't add up.** `RLIMIT_AS` limits each process's *virtual* size, while the container's `mem_limit` is one cgroup limit shared by every process in the worker container. With two PDF parsers at 1,536 MiB each (3 GiB), plus up to two HTML extraction subprocesses (512 MiB each), plus the worker itself and its buffered response bodies, the possible total is well over 2 GiB. A cgroup out-of-memory kill isn't a per-subprocess guardrail: the kernel picks a victim inside the container, and that can be the daemon process itself, which takes down every in-flight job and the LLM slot. `mem_limit` is a backstop, not something the design can count on.
  2. **The text cap can't bound memory.** Step 5 counts characters *after* `page.get_text("text")` returns, but that call builds the whole page's text structure in memory first. A single page whose compressed content stream expands to gigabytes of text operators reaches the `RLIMIT_AS` ceiling before the cap is ever checked.
- **Reproduction:** PyMuPDF 1.28.2, in a scratch virtualenv outside the repo. Two hand-built PDFs were each parsed under `RLIMIT_AS` in a subprocess, the same way as `extract/runner.py`:

  | Input | `RLIMIT_AS` | Result | Peak RSS |
  | :--- | :--- | :--- | :--- |
  | 3.1 MB PDF, one page, Flate content stream expanding to 1 GiB of text operators | 512 MiB | `RuntimeError: calloc … failed` | 451 MiB |
  | the same | 1,536 MiB | `RuntimeError: calloc … failed` | **1,474 MiB** |
  | 2.1 MB PDF, one page, expanding to 2 GiB of whitespace | 1,536 MiB | `ok`, 0 chars | 54 MiB |
  | 0.2 MB, 200 pages of normal text (1.0 M chars) | 256 MiB | `ok` | 54 MiB |

  So the address-space limit does stop the bomb, but only after the process has *really used* almost all of it. Normal papers need a small fraction of 512 MiB. Note also that PyMuPDF reports the allocation failure as `RuntimeError`, not `MemoryError`.
- **Failure scenario:** two `mini_research` jobs, for example from a linkblog post linking two hostile "papers", parse at the same time. Each grows to about 1.5 GiB, and the cgroup kills a process in the `worker` container. If that's the daemon, every running job's lease is lost and work restarts after the reaper runs. A hostile feed can repeat this on every poll.
- **Suggested fix (invariant: the sum of the `RLIMIT_AS` limits of every subprocess that can run at once, plus the worker's own peak, stays below the container's `mem_limit` with margin, so a hostile document can only kill its own subprocess):**
  - Set the PDF `RLIMIT_AS` from a stated budget formula rather than a fixed 1,536 MiB. For example 512–768 MiB, which the measurements above show is ample for real papers. Or run a single PDF parser at a time. Or raise the worker's `mem_limit` along with the formula. State the formula in §2.1 and check it in a test against the values in `docker-compose.yml`.
  - Restate §4.3 step 5 honestly: the character cap bounds *output* size, and `RLIMIT_AS` is the only memory bound. Optionally, skip pages whose raw content stream is suspiciously large compared with the file size before calling `get_text`.
  - Map `RuntimeError` / `MemoryError` from PyMuPDF to `fetch_status='failed'` (`"PDF exceeded memory limit"`).
- **Tests:** add a text-bomb fixture to `1f-T04`, built in the test like the one above. Assert: `failed` within the time limit; peak RSS of the child no higher than its `RLIMIT_AS`; the worker process unaffected. Add a unit test of the budget formula against the compose file.

### F-02 — "Dig Deeper" requests are lost when a research job is already queued or running

- **Where:** §6.1 (`rerun_requested`, "upgrading `trigger_reason` … `force_refetch`"), §6.2 step 3 ("read `rerun_requested` (and any upgraded `trigger_reason`/`force_refetch`/`include_pdfs_override`) … so concurrent 'Dig Deeper' requests are never lost (`C4`)"), §8.1.1 (`202` with `status: "queued" | "rerun_marked"`), §9.1.1 ("Enable PDFs for this feed & Dig Deeper").
- **Problem (code reading, `jobs/queue.py:92-149`):**
  - **Queued job:** `enqueue_or_mark_rerun` → `enqueue_job(bump_existing=True)` hits `ON CONFLICT … DO UPDATE SET priority = LEAST(...), run_after = LEAST(...)`. The existing *payload* is not touched. An automated job queued by `cluster_item`, with `trigger_reason='heuristic'`, `force_refetch=false` and `include_pdfs_override=false`, keeps those values. The user's `include_pdfs=true` and `force_refetch=true` are dropped, and the job still finishes as an automated run, so the priority-10 forced re-enrichment in §6.2 step 3 never happens. The API still answers `202 "queued"`.
  - **Running job:** `mark_running_job_rerun` merges only `rerun_requested` and `rerun_priority` into the payload. It can't record `trigger_reason`, `force_refetch` or `include_pdfs_override`. So the rerun that §6.2 step 3 enqueues can't know it was a user request with PDFs.
  - **When it happens:** a backlog is exactly when research jobs sit queued at priority 50. The user's natural reaction to a "PDF skipped" pill (§9.1.1) is to click the button that does this.
- **Failure scenario:**
  1. An HN item has a `skipped_guardrail` arXiv pill.
  2. The user clicks "Enable PDFs for this feed & Dig Deeper" while the item's automated `mini_research` job is still queued.
  3. The outbox `feed_set_field` hasn't been pushed yet, and the job's payload still says `include_pdfs_override=false`.
  4. The job runs, skips the PDF again, and chains a normal priority-50 enrichment.
  5. The user sees no change and no error.
- **Suggested fix (invariant: a "Dig Deeper" request that the API accepts is always honoured with at least the options it carried, whatever state the item's research job is in):**
  - Specify a queue operation that *merges* request options into an existing queued or running job, under the job-row lock:
    - `trigger_reason` upgrades to `user_request`;
    - `force_refetch` and `include_pdfs_override` are OR-ed;
    - priority is `LEAST`.

    This is either a new `enqueue_or_merge_payload` or a `payload_merge` argument on `enqueue_or_mark_rerun` and `mark_running_job_rerun`, used by the research endpoint and the CLI.
  - The worker must read the *post-lock* payload in Step 3, as the design already says, and the rerun must carry the merged options.
- **Tests:** add `1f-T08(d′)`:
  1. "Dig Deeper" (`include_pdfs=true`) against a **queued** automated job → that job runs with `include_pdfs_override=true` and chains a priority-10 enrichment.
  2. The same against a **running** job → its rerun carries `user_request` and `include_pdfs_override=true`.

  Each path needs its own revert check.

---

## 2. Minor

### F-03 — The PyMuPDF pin installs a year-old release, and the current major version adds about 200 MB of dependencies

- **Where:** §2.1 (`pymupdf>=1.25.0,<1.27.0`, "keeping `backend/Dockerfile` lean").
- **Facts (verified against PyPI on 2026-11-30, installed in a scratch virtualenv):**
  - The pin resolves to **1.26.7, released 2025-12-11**.
  - Later releases: **1.28.2** (2026-08-06), **2.0** (2026-10-19) and **2.2** (2026-11-25).
  - 1.28.2 is self-contained, at 60 MB installed.
  - **2.x now hard-requires** `onnxruntime`, `numpy`, `networkx`, `pymupdf-layout`, `pymupdf4llm`, `psutil`, `pyyaml` and `tabulate`: 256 MB installed. That's not "lean", and it's more native code inside the parser sandbox.
  - The package licence is "Dual Licensed — GNU AGPL 3.0 or Artifex Commercial".
- **Why it matters:** ADR 0006 says to "keep `pymupdf` pinned and regularly patched". MuPDF is a C parser fed hostile input, so a pin that excludes a year of upstream fixes works against the sandbox.
- **Suggested fix:** pin the current self-contained line, for example `pymupdf>=1.28.2,<1.29`. Record why 2.x is deferred (its dependency footprint), and when the pin should be reviewed (with routine dependency updates). Note the AGPL licence in §2.1. See the owner question in §5.
- **Test:** `1f-T04` runs against the pinned wheel (already planned). Add a static check that `uv.lock` resolves `pymupdf` inside the documented range.

### F-04 — Only one of four automated enrichment entry points goes through research

- **Where:** §1 item 4 and §5.2 ("`cluster_item` chains `mini_research` (instead of directly `enrich_item`)"). In the code, `enrich_item` jobs are enqueued from:
  - `cluster_item` on success (`cluster_item.py:1184`);
  - `mark_cluster_item_failed` / dead-letter (`cluster_item.py:1414`);
  - the feed enrichment backfill (`api/routes/feeds.py:362`);
  - `smartrss llm backfill` (`cli.py:988`);
  - Re-enrich (`api/routes/items.py:88`).
- **Problem:** the design reroutes only the first. An item whose `cluster_item` dead-letters, or one enriched through either backfill path, gets enriched without research, even on a feed with `research_policy.fetch_pdfs = true`. Re-enrich skipping research is probably intended, because "Dig Deeper" exists, but the design should say so.
- **Suggested fix (invariant: on a research-eligible feed, every automated path to an item's first enrichment goes through `mini_research`):**
  - Route the dead-letter and backfill paths through one helper, `chain_research_or_enrich(...)`, which applies `should_auto_research`.
  - State explicitly that Re-enrich reuses existing `research_sources` and doesn't refetch.
- **Test:** a parametrised integration test over the four automated entry points on an opted-in feed asserts that a `mini_research` job is enqueued before `enrich_item`.

### F-05 — Exact-URL duplicates: the duplicate's own feed policy is ignored, and enrichment doesn't wait for the primary's research

- **Where:** §5.2 step 5, §7.4.2; `enrich_item.py:568-590` (lazy inheritance; `primary_has_active_job` looks only for `enrich_item` jobs).
- **Problem:**
  - **(a) Duplicate's policy ignored:** step 5 skips research for a non-commentary duplicate `B` whenever primary `A` is enriched or has active work, regardless of whether `A` was researched. Take `A` from HN (no research policy) and `B` the same arXiv URL from an ML-papers feed with `fetch_pdfs=true`. `B` inherits `A`'s enrichment with no research. The feed the user opted in for never gets the paper synthesis, and the inheritance only refreshes when `A` is re-enriched.
  - **(b) No wait for the primary's research:** when `A` is still in `mini_research`, step 5 chains `enrich_item(B)` expecting to inherit. But `enrich_item` defers only while `A` has an active **`enrich_item`** job. `A`'s queued or running `mini_research` doesn't count, so `B` falls through to its own full LLM enrichment, without research. That's duplicate GPU work, and `B` never inherits `A`'s later research context.
- **Suggested fix (invariant: a duplicate inherits only an enrichment that satisfies its own feed's research policy; otherwise it is researched and enriched in its own right):**
  - Skip research for `B` only if `A`'s current enrichment came from an equal or broader research policy (`A` has `ok` sources, or `B`'s feed has no research policy).
  - Count `A`'s active `mini_research` job in the `enrich_item` inheritance deferral, the same way it counts `A`'s `enrich_item`.
- **Tests:** `1f-T11(d)`: a duplicate on an opted-in feed with an unresearched primary → research runs for `B`. `1f-T11(e)`: `B` enqueued while `A`'s `mini_research` is running → `B` defers and then inherits, with 1 LLM call in total.

### F-06 — An inherited duplicate's source list changes without a sync event

- **Where:** §7.4.2 and §8.2 (inherited `B` shows `A`'s `ResearchSourceDTO[]`, resolved at read time); §3.5 (`ResearchSource` writes emit only the parent `item` `upsert`, which is `A`'s).
- **Problem:** `B`'s synced aggregate now depends on rows of `A`'s. When `mini_research(A)` rewrites `A`'s sources, only `A` is upserted. Clients that already hold `B` keep the old source list until something else upserts `B`. That's usually `A`'s re-enrichment refreshing inherited peers (`enrich_item.py:1030-1060`), but it doesn't happen when the chained `enrich_item(A)` isn't run (feed not `active`, or `research_enabled` toggled), when it fails, or before it runs. The `1e` checklist rule `D2` (every change to an aggregate's synced content emits that aggregate's upsert) is broken for `B`.
- **Suggested fix (invariant: any change to the research sources an item *displays* emits an `upsert` for that item):** in `mini_research` Step 3, also emit `SyncEvent("item", peer, "upsert")` for each current `inherited` peer of the item, found and locked in `id ASC` order exactly as `enrich_item` does. Add the peer case to the §3.5 `SyncLogWriter` rule.
- **Test:** `1f-T11(a′)`: re-research `A` with `enrich_item` disabled → `sync/pull` returns `B` with the updated source list.

### F-07 — The context-overflow recovery in §7.3 contradicts the `Y-10` implementation it extends

- **Where:** §7.3 ("scale both by `(actual_limit / reported_prompt_tokens) * 0.90` on retry 1; retry 2 drop research; retry 3 `summary_only`"). As built (`enrich_item.py:709-860`, `prompts.py` `compute_overflow_retry_article_budget`), the sequence is:
  1. one shrunk retry scaled by `estimated / actual × 0.90`;
  2. summary only;
  3. metadata only;
  4. then `LLMConfigOverflowError`.
- **Problem:** the formula and the sequence differ from the `Y-10` code: different ratio, an extra step, and a different order. If the implementer follows §7.3 literally, they will rewrite the recovery that pass 3 verified. Following the code instead leaves "drop the research excerpts first" undefined.
- **Suggested fix (invariant: research excerpts are dropped before any article text is cut further, and the item still ends `completed` within one job attempt):** restate §7.3 as an extension of the as-built sequence. Step 1 scales the article *and* research budgets with the existing formula. A new step 1b drops the research excerpts and keeps the article budget. Then summary only, metadata only and config overflow, unchanged. Cite `Y-10` and `1d` §6.4.
- **Test:** extend `1f-T10(e)` to assert the exact budget sequence on repeated `400` responses, and that a research-free retry precedes `summary_only`.

### F-08 — The client's cluster-representative comparator isn't in scope

- **Where:** §7.4.4 changes `select_cluster_representative`. `frontend/src/reader/clusterGrouping.ts:63-80` holds a comparator documented as "aligned verbatim with backend `1e` §5.5", which the client uses when the server-chosen representative isn't visible locally (`1e` line 639). §9 doesn't mention it.
- **Problem:** after `1f`, the server ranks a researched item ahead of an extracted one, but the client still ranks by extraction status. In detached mode, or when the representative is filtered out, the grouped view picks a different lead item than the server.
- **Suggested fix (invariant: the client and server comparators stay identical):**
  - Add `has_research_context` to the client comparator, derived from `enrichment.research_context` being non-empty, and put it in §9.
  - Add a shared test vector to both the backend and frontend comparator tests, so any future drift fails both.
- **Test:** a `1f-T14` row for `clusterGrouping.ts` using the same member fixtures as `1f-T11(c)`.

---

## 3. Nit

### F-09 — Three different time budgets per item

The design states three per-item budgets:
- §5.4: `max(research_timeout_seconds × 2, 45)`;
- §6.2 step 2: `min(research_timeout_seconds × max_sources + 15, 180)`;
- the per-source `research_timeout_seconds` (up to 120).

Pick one formula, and say how it interacts with the I/O lease (`DEFAULT_LEASE_SECONDS = 120`, `jobs/queue.py:24`) and the heartbeat. The heartbeat must run for any budget over 120 s.

### F-10 — The 7-day cache renews itself

§6.2 step 2 copies a cache hit and sets `fetched_at = db_now`, and the cache lookup orders by `fetched_at DESC`. An excerpt that's linked from new items at least weekly is therefore never refetched, so a revised paper (`v2`) stays stale indefinitely. Keep the original download time on copies (for example `content_fetched_at`, carried over from the row copied), and apply the 7-day window to that.

### F-11 — Content-type edge cases

- The octet-stream sniff checks "the first streamed chunk", which can be shorter than 1,024 bytes. Buffer until 1,024 bytes or the end of the body.
- Define behaviour for a missing or empty `Content-Type` header: treat it as octet-stream, with sniffing allowed only for expected-PDF URLs.

### F-12 — Use the bounded standard-library parser for `raw_summary` links

§4.4 parses `raw_summary` links in-process, through `asyncio.to_thread`, without naming the parser. Specify the bounded standard-library `HTMLParser` approach that `strip_html_to_plain_text` already uses (`domain/fts_text.py:88`, `MAX_HTML_PARSE_CHARS`). That keeps `lxml` and `trafilatura` inside the subprocess, per ADR 0006.

### F-13 — Politeness and docs drift

- **Politeness:** give `arxiv.org` a per-host minimum interval of about 3 s (its published guidance for automated access) and send the existing identifiable User-Agent.
- **Docs drift to fix in the same commit:**
  - `architecture.md` §5.2 says research gets "up to ~4,000 additional tokens", while the design caps it at 2,400;
  - `data-model.md` §4.8 lacks `canonical_source_url`, `hop_depth`, `truncated`, `created_at` and `updated_at`;
  - `data-model.md` lists a `mini_research` `prompt_configs` name that the design doesn't use. Remove it, or say it's reserved.

---

### F-14 — Record the AGPL dependency and the planned MIT project licence (owner-requested, 2026-11-30)

- **Where:** §2.1 (Dependency & Container Footprint); also `README.md`, when the licence is added.
- **What to add:**
  - PyMuPDF is dual-licensed **AGPL-3.0 / Artifex commercial**. The owner accepted AGPL for this single-user, self-hosted, non-distributed system (`Q-4`).
  - The owner plans to license SmartRSS itself under **MIT**. SmartRSS's own files can be MIT-licensed, because MIT can be combined with AGPL. But anyone who *distributes* SmartRSS together with PyMuPDF, such as a published Docker image or a bundled package, distributes an AGPL component and must meet AGPL terms for the combined work: offer the source, and keep the licence compatible.
  - `extract/runner.py` imports PyMuPDF directly, so running it in a separate process doesn't change this.
  - **When to revisit:** if prebuilt images or packages are ever published, or if a fully permissive distribution is wanted, swap the PDF backend for **`pypdfium2`** (Apache-2.0/BSD). The isolated `extract_pdf` subprocess interface (§4.2) keeps that swap contained.
- **Docs:** when the MIT `LICENSE` is added, the README should state that the PDF backend (PyMuPDF) is AGPL-3.0, so the effective terms of a full distribution are clear.

## 4. Claims checked

| Claim | How checked | Result |
| :--- | :--- | :--- |
| An encrypted PDF with an empty user password (permissions only) isn't falsely skipped by `needs_pass or is_encrypted` | Generated both kinds with PyMuPDF 1.28.2 | ✅ Permissions-only: `needs_pass=0`, `is_encrypted=False`, text extracted. User password: `needs_pass=1`, `is_encrypted=True`. |
| `RLIMIT_AS` bounds a hostile PDF | Flate text-bomb, measured as above | ⚠️ Bounded, but only at the limit: peak RSS 1,474 MiB under 1,536 MiB (`F-01`) |
| The 250,000-character cap limits decompression | Code-path reasoning plus the bomb test | ❌ `get_text` materialises the whole page first (`F-01`) |
| `SafeHttpClient` caps decompressed bytes | Read `security/safe_http.py:412-515` | ✅ Wire and decoded totals are both capped for gzip and deflate; the per-media-type extension slots in cleanly |
| "PyMuPDF ships self-contained wheels" | Installed 1.28.2 and 2.2 | ✅ for 1.x; ❌ for 2.x (`F-03`) |
| Concurrent "Dig Deeper" requests are never lost | Read `jobs/queue.py` | ❌ (`F-02`) |
| `cluster_item` is the enrichment entry point to reroute | Searched every `job_type="enrich_item"` enqueue | ⚠️ Four other paths exist (`F-04`) |
| Lazy inheritance waits for the primary's research | Read `enrich_item.py:568-590` | ❌ It waits only for `enrich_item` (`F-05`) |
| Inherited peers are refreshed with sync events | Read `enrich_item.py:1030-1060` | ✅ On the primary's re-enrichment only (`F-06`) |
| A user-requested enrichment skips inheritance | `enrich_item.py:569` (`job.priority != 10`) | ✅ As long as the "Dig Deeper" enrichment really is priority 10. Worth a comment in §6.2, since the coupling is implicit. |

**Inferred, not checked:** the media-type behaviour of real arXiv, OpenReview and ACL servers; `RLIMIT_AS` headroom for very image-heavy PDFs (`get_text` doesn't rasterise, so this should be small); and how the Docker cgroup's out-of-memory killer picks its victim.

## 5. Owner decisions

**Decided by the project owner (2026-11-30):**
- `Q-1`, `Q-2` and `Q-3`: **Option A** for all three. For `Q-2` this depends on the `F-01` memory fix; for `Q-3`, on the `F-10` cache-age fix.
- `Q-4`: the **AGPL-3.0 licence is accepted**, and PyMuPDF is **pinned to the 1.28.x line** (2.x deferred).
- **Project licence (owner, 2026-11-30):** the owner expects to add an **MIT licence** to the project as a whole. The design must record the AGPL dependency and what MIT licensing implies for it (`F-14`).
- `Q-5`: **Re-enrich reuses the item's existing `research_sources`** and does not refetch; "Dig Deeper" stays the way to re-run research (as assumed in `F-04`; state it in the design).

Decisions the design already asks for:
- **`Q-1` (heuristic research on by default?):** I agree with **Option A** (off by default). Feed opt-in plus "Dig Deeper" covers `US-03` without unexpected outbound traffic.
- **`Q-2` (PDFs between 50 and 500 pages):** I agree with **Option A** (bounded head and tail pages, `truncated`), provided `F-01` is fixed so the parser's memory is bounded however many pages there are.
- **`Q-3` (7-day cross-item reuse):** I agree with **Option A**, with the `F-10` fix so cached copies don't renew themselves.

New questions:
- **`Q-4` (PyMuPDF licence and version line):** PyMuPDF is AGPL-3.0 (or commercial). For a self-hosted, single-user system that isn't distributed, AGPL is normally unproblematic, but it's worth recording that you accept it. Do you agree with pinning the self-contained 1.28.x line and deferring 2.x, because of its `onnxruntime` and `numpy` dependencies (`F-03`)?
- **`Q-5` (Re-enrich and research):** should Re-enrich reuse the item's existing research sources without refetching (my assumption in `F-04`), or also re-run research the way "Dig Deeper" does?

## Next step

Antigravity has addressed `F-01`–`F-14` and incorporated owner decisions `Q-1`–`Q-5`. Ready for Claude Code's verification pass (`verify-review-resolution`), after which the project owner may approve `1f` for implementation.

---

## Resolutions (2026-11-30)

All 14 findings (`F-01`–`F-14`) and all 5 recorded owner decisions (`Q-1`–`Q-5`) have been incorporated into [`docs/design/1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) and synced across [`docs/architecture.md`](../architecture.md), [`docs/data-model.md`](../data-model.md), [`docs/design/README.md`](../design/README.md), and [`docs/README.md`](../README.md). *(Design-only milestone review; no `1f` application code written pending design approval.)*

### Major
- **`F-01`** — **Fixed.** Replaced the `2 × 1,536 MiB` PDF budget with an explicit cgroup-safe memory budget formula in [`1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) §2.1, §2.2.3, §4.2.3 (`WORKER_OVERHEAD_MIB (384) + 2 × HTML_RLIMIT_AS_MIB (512) + 1 × PDF_RLIMIT_AS_MIB (512) = 1,920 MiB <= 2,048 MiB` worker `mem_limit: 2g`, with `128 MiB` cgroup margin), enforced via `Semaphore(2)` for HTML and `Semaphore(1)` for PDF subprocesses in `extract/client.py`. Restated §4.3 step 5 honestly: `RLIMIT_AS = 512 MiB` is the sole hard memory bound against single-page Flate text bombs, while `250_000` chars / `500_000` bytes bounds cumulative multi-page output; mapped PyMuPDF `RuntimeError` / `MemoryError` and child OOM/`SIGKILL`/`SIGSEGV` exits cleanly to `fetch_status='failed'` (`"PDF exceeded memory limit"`). Added Flate text-bomb RSS test and `docker-compose.yml` budget-formula unit test to `1f-T04`.
- **`F-02`** — **Fixed.** Specified an atomic queue payload-merge contract (`enqueue_or_merge_research_job` / merged `ON CONFLICT … DO UPDATE WHERE status = 'queued'` + merged `rerun_*` fields in `mark_running_job_rerun`) in [`1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) §6.1, §6.2 Step 3, and §8.1.1: `trigger_reason` upgrades monotonically (`user_request > feed_policy > heuristic`), `force_refetch` and `include_pdfs_override` are OR-ed, `priority` takes `LEAST`, post-lock `RETURNING payload` drives follow-up reruns, and `_strip_rerun_payload_expr()` promotes merged `rerun_*` fields on release/requeue so no exit path drops user options. Added separate queued-merge and running-rerun revert-proven test paths in `1f-T08(d′)`.

### Minor
- **`F-03`** — **Fixed.** Updated [`1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) §2.1 and §10 (`Q-4`) to pin `pymupdf>=1.28.2,<1.29` (self-contained ~60 MB wheel), documented why `2.x` is deferred (~256 MB `onnxruntime`/`numpy`/layout deps expanding sandbox attack surface) and when to review the pin, and added a static `uv.lock` range check to `1f-T03`.
- **`F-04`** — **Fixed.** Specified one shared `chain_research_or_enrich(...)` helper in [`1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) §5.2 step 5 routing **all four** automated enrichment entry points (`cluster_item` normal completion, `cluster_item` dead-letter/reaper failure, feed enrichment backfill, and `smartrss llm backfill`) through `should_auto_research` (preserving `priority`, `run_id`, and `is_backfill`). Explicitly recorded `Q-5` (§5.2 step 5, §10): manual "Re-enrich" reuses existing `research_sources` without refetching. Added parametrized 4-entry-point test + Re-enrich test to `1f-T07`.
- **`F-05`** — **Fixed.** Updated [`1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) §5.2 step 5, §6.2 Step 3, §7.4.2, and [`docs/architecture.md`](../architecture.md) §4.1 item 6: (a) a non-commentary duplicate `B` skips research only when `B`'s feed requires no research or primary `A`'s completed research / active `mini_research` satisfies `B`'s feed policy (otherwise `B` runs its own `mini_research` and sets `skip_inheritance=True`); (b) `enrich_item`'s `primary_has_active_job` check now includes `Job.job_type.in_(("mini_research", "enrich_item"))` so `B` defers while `A` is researching; (c) explicitly documented the `priority == 10` + `skip_inheritance=True` coupling for `"Dig Deeper"`. Added `1f-T11(d)` and `1f-T11(e)`.
- **`F-06`** — **Fixed.** Updated [`1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) §3.5, §6.2 Step 3, and §7.4.2: when `mini_research(A)` inserts or updates `A`'s `research_sources`, Step 3 locks `A` and all current `inherited` peers `B` (having zero own `research_sources`) in `items.id ASC` order (`C10`), rebuilds `B`'s `search_vector` (`D7`), and emits `SyncEvent("item", peer_id, "upsert")` in the same transaction (`D2`). Added `1f-T11(a′)`.
- **`F-07`** — **Fixed.** Rewrote [`1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) §7.3 to extend the verified `Y-10` sequence (`1d` §6.4, `enrich_item.py:765-858`, `compute_overflow_retry_article_budget`) verbatim: Step 1 scales both article and research budgets using the existing `Y-10` ratio → Step 1b drops research excerpts (`include_research_sources=False`, `include_research_context=False`) while keeping shrunk article budget → Step 2 `summary_only` → Step 3 `metadata_only` → Step 4 `LLMConfigOverflowError`. Extended `1f-T10(e)` to assert this exact sequence.
- **`F-08`** — **Fixed.** Added [`1f-mini-research-and-pdfs.md`](../design/1f-mini-research-and-pdfs.md) §9.5 (and cross-referenced §7.4.4) bringing `compareRepresentativePriority` in `frontend/src/reader/clusterGrouping.ts` into scope with the identical `hasResearchContext` tiebreaker, backed by a shared member fixture vector across `1f-T11(c)` and `1f-T14`.

### Nit & Owner-Requested
- **`F-09`** — **Fixed.** Unified per-item time budgets across §5.4 and §6.2 to a single formula: `per_source_timeout_s = research_timeout_seconds` (`5..120s`) and `per_item_deadline_s = min(per_source_timeout_s * research_max_sources_per_item + 15, 180)`, explicitly documenting the `40s` (`DEFAULT_LEASE_SECONDS // 3`) fenced heartbeat task throughout Step 2 so budgets `> 120s` never lose their lease.
- **`F-10`** — **Fixed.** Added `content_fetched_at (TIMESTAMPTZ NULL)` to `research_sources` (§3.1, §6.2 Steps 1–3, [`docs/data-model.md`](../data-model.md) §4.8) storing the original upstream download timestamp, preserved verbatim on 7-day cross-item cache copies, and indexed/queried `ix_research_sources_canonical_ok` on `(canonical_source_url, content_fetched_at DESC)` so cached excerpts never self-renew past 7 days. Added day-6 copy + day-8 expiry verification to `1f-T09`.
- **`F-11`** — **Fixed.** Updated §4.1 (`SafeHttpClient` media types) to buffer streamed chunks up to `1,024` bytes (or EOF) before `%PDF-` magic-byte sniffing, and to treat missing or empty `Content-Type` identically to `application/octet-stream` (sniffed only on expected-PDF URLs, rejected otherwise). Extended `1f-T02`.
- **`F-12`** — **Fixed.** Updated §4.4 to specify a linear-time, non-recursive Python stdlib `html.parser.HTMLParser` subclass capped at `MAX_HTML_PARSE_CHARS` (`256 KiB`, matching `domain/fts_text.py:30,88`) via `asyncio.to_thread(...)` for in-process `raw_summary` link extraction, keeping `lxml`/`trafilatura` strictly inside the subprocess (ADR 0006). Extended `1f-T05`.
- **`F-13`** — **Fixed.** Added per-host `>= 3.0s` politeness interval for `arxiv.org` / `export.arxiv.org` with SmartRSS's identifiable `User-Agent` (§4.1, `1f-T02`). Synced docs in the same commit: [`docs/architecture.md`](../architecture.md) §5.2 (`2,400`-token mini-research excerpt budget within 8K baseline) & §4.1 item 6; [`docs/data-model.md`](../data-model.md) §4.5 (`items.extracted_links`), §4.8 (`research_sources` columns/constraints/index), and §4.9 (8 `app_settings` research columns; `mini_research` prompt name explicitly marked reserved for Phase 3).
- **`F-14`** *(owner-requested)* — **Fixed.** Recorded PyMuPDF's dual **AGPL-3.0 / Artifex Commercial** license, the owner's AGPL-3.0 acceptance (`Q-4`), the compatibility & combined-distribution implications for SmartRSS's planned **MIT** license (including that subprocess import in `extract/runner.py` does not remove AGPL scope for distributed images/packages), the `pypdfium2` (Apache-2.0/BSD) swap trigger localized behind §4.2's subprocess contract, and the `README.md` disclosure requirement when the MIT `LICENSE` is added (§2.1, §10).

### Baseline Verification (`make check`)
- Verified cleanly after all documentation updates (no code changes): `ruff check`, `ruff format --check`, `mypy src`, Backend `pytest` (`324 passed, 2 deselected`, `93%` total coverage, all critical modules ≥ 90%), Client runner (`32 passed`, `95%`), Frontend (`77 passed`, `92.29%`, all critical ≥ 90% and core ≥ 80% gates passed).

---

## Verification pass 1 (2026-11-30)

- **Scope:** `6433050` on `milestone/1f` (over `f116950`). It changes only docs: the `1f` design, `architecture.md`, `data-model.md`, `docs/design/README.md`, `docs/README.md` and this review. No code changed, so `make check` and revert checks don't apply to this design-only pass. The resolution reports `make check` green on the unchanged code.
- **Method:** I read each fix in the revised design against the finding's invariant. I checked that every name the design cites exists in the code (`_requeue_priority_expr`, `_strip_rerun_payload_expr` in `jobs/queue.py:50,61`; `compareRepresentativePriority` in `clusterGrouping.ts:68`), and searched for leftover text that contradicts the fixes. None remains: no `1,536 MiB`, `<1.27`, `actual_limit`, "retry 3", "first streamed chunk", or `fetched_at DESC` cache index.

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `F-01` | ✅ | §2.1 states the invariant and the formula: 384 MiB worker + 2 × 512 MiB HTML + 1 × 512 MiB PDF = 1,920 MiB ≤ 2,048 MiB. It's enforced by separate HTML (2) and PDF (1) semaphores, with the PDF `RLIMIT_AS` lowered to 512 MiB. In my measurements a normal 200-page paper peaked at 54 MiB, so that's ample. §4.3 now says `RLIMIT_AS` is the only hard memory bound, and maps `RuntimeError`/`MemoryError`/OOM/`SIGKILL`/`SIGSEGV` to `failed`. `1f-T04` adds the text-bomb RSS test and a check of the formula against `docker-compose.yml`. |
| `F-02` | ✅ | §6.1 states the invariant. A waiting job gets its payload merged under the row lock (`trigger_reason` upgraded monotonically, `force_refetch` and `include_pdfs_override` OR-ed, priority `LEAST`). A running job gets merged `rerun_*` fields, with a retry if it finishes in between. On release or requeue the `rerun_*` fields are promoted, never dropped. Step 3 reads the post-lock payload, and `1f-T08(d′)` tests the waiting and running paths separately. |
| `F-03` | ✅ | `pymupdf>=1.28.2,<1.29`, with the reason for deferring 2.x, when to review the pin, and a static `uv.lock` range check in `1f-T03`. |
| `F-04` | ✅ | One `chain_research_or_enrich` helper for all four automated entry points, carrying `priority`, `run_id` and `is_backfill`. `Q-5` (Re-enrich reuses sources) is stated. `1f-T07` has a parametrised test over the four entry points. |
| `F-05` | ✅ | A duplicate skips research only if the primary's research satisfies its own feed's policy; otherwise it runs its own research and sets `skip_inheritance`. The inheritance gate also skips when the duplicate has its own `ok` sources, a check on the data itself, so a `skip_inheritance` flag lost in a queue merge can't bring the bug back. Deferral now counts the primary's `mini_research` jobs. Tests: `1f-T11(d)` and `(e)`; `architecture.md` §4.1 is synced. |
| `F-06` | ✅ | Step 3 finds the current `inherited` peers that have no sources of their own, locks `[item, *peers]` in `id ASC` order, rebuilds their `search_vector`, and emits a peer `upsert`. The rule is added to §3.5. Test: `1f-T11(a′)`. |
| `F-07` | ✅ | §7.3 now extends the as-built `Y-10` sequence: shrink (article plus research) → **1b** research-free retry → summary only → metadata only → `LLMConfigOverflowError`. `1f-T10(e)` asserts the exact sequence. |
| `F-08` | ✅ | §9.5 mirrors the tiebreaker in `compareRepresentativePriority`, with a shared fixture vector across `1f-T11(c)` and `1f-T14`. |
| `F-09` | ✅ | One `per_item_deadline_s = min(timeout × max_sources + 15, 180)`, with a 40 s heartbeat for budgets over the 120 s lease. |
| `F-10` | ✅ | `content_fetched_at` is kept unchanged on cache copies, and the index and the 7-day window are keyed on it. `1f-T09` checks a day-6 copy and day-8 expiry. `data-model.md` §4.8 is synced. |
| `F-11` | ✅ | The magic-byte check buffers up to 1,024 bytes or the end of the body; a missing or empty `Content-Type` is treated as octet-stream and sniffed only for expected PDFs. |
| `F-12` | ✅ | `raw_summary` links use a stdlib `HTMLParser` bounded by `MAX_HTML_PARSE_CHARS`, run in a thread; `lxml` stays in the subprocess. |
| `F-13` | ✅ | 3 s per-host interval for arXiv with the existing User-Agent. `architecture.md` §5.2 (2,400 tokens) and `data-model.md` §4.5, §4.8 and §4.9 (`mini_research` prompt name marked reserved) are synced. |
| `F-14` | ✅ | §2.1 records the AGPL-3.0 / commercial licence, the owner's acceptance, what the planned MIT licence means for a combined distribution, that running PyMuPDF in a separate process doesn't change this, and `pypdfium2` as the permissive fallback. |

### Notes for the implementation review (not design follow-ups)

- **`F-01` budget at the maximum settings:** the 384 MiB worker allowance covers "≤ 4 buffered bodies". At the default 20 MB PDF cap that's comfortable. At the allowed maximum (`research_max_pdf_mb = 50`), four bodies plus their transient copies use most of that allowance and of the 128 MiB margin. The `1f-T04` formula test should therefore use the *maximum* allowed settings, and the implementation review should measure the daemon's real peak RSS.
- **HTML semaphore:** `Semaphore(2)` for HTML also limits `extract_content` to 2 concurrent parses, down from up to 4 today. That's fine for a single user; just note any throughput change in the implementation.
- **`F-14` README note:** the MIT `LICENSE` and the README's AGPL note have since landed on `main` (PR #9, `cc1ac6e`). When `milestone/1f` next merges `main`, §2.1's "when the MIT `LICENSE` is added" can become a reference to the README section.
- **Drift checks:** the `docs/README.md` and `docs/design/README.md` rows and the design header agree. The root `README.md` `Current Implementation` line is unchanged, which is correct while the design isn't approved. No untracked files apart from `.env.1a-1c` (secrets; stays out of git).

**Result:** 14 of 14 ✅, no follow-ups. Status: **`Verified (2026-11-30)`**. The `1f` design is ready for the owner's approval decision.

**Owner decision (2026-11-30):** the project owner approved the `1f` component design after verification pass 1. Coding of `1f` may start.
