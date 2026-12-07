# User-Trial Review — Milestone `1f` (Mini-Research & Sandboxed PDFs) on the Live Deployment

- **Date**: opened 2026-11-30 (16:10 MST); closed 2026-12-07 (no entries after 2026-11-30).
- **Scope**: `main` at `4818abb` (the merge of PR #10, `milestone/1f`), on the same host as the [`1a`–`1e` user test](2026-11-29-1a-1e-user-test-review.md): `loveland`, LAN `10.0.0.64`, Docker 29.1.3, Compose 2.40.3.
  - **Upgrade path:** the existing `1e` database (23 active feeds, about 2,160 items). Backup `smartrss-20261130T231029Z.dump` was taken first; then `make up` applied migration `0007_milestone_1f_mini_research` and seeded the `1f-v1` default prompts ("default prompts added: 2").
  - **LLM:** host Ollama 0.40.18 with `qwen3.5:35b-a3b-q8_0-ctx256k`, `LLM_NUM_CTX = 8192`. The containers reach it through the user-level relay, which listens only on the Docker bridge (`172.17.0.1:11434`).
  - **Clients:** the localhost runner on `loveland` ("Ubuntu Test") and on `andorra` ("andorra (localhost runner)"), both rebuilt to bundle `main-iRno_udi.js`. The old `andorra` LAN web-UI pairing was revoked by the owner at 23:15:58 UTC.
  - **Settings:** the `1f` defaults (`research_enabled = true`, `research_auto_heuristic_enabled = false`, 2 sources per item, 20 MiB PDFs, 50 pages, hop cap 1, 30 s timeout). No feed has `research_policy.enabled` or `fetch_pdfs` set.
- **Checked against**: the [`1f` design](../design/1f-mini-research-and-pdfs.md) and its [implementation review](2026-11-30-1f-implementation-review.md).
- **Reviewer**: Claude Code (Opus 5.5), at the project owner's request.
- **Finding prefix**: `TR-`
- **Status**: `Closed (2026-12-07)` — closed at the `v1.0` release. The trial produced no entries after 2026-11-30. On 2026-12-01 the owner added `TR-01`–`TR-03` and `TR-05`–`TR-07` to milestone `1g` and decided `TR-04` (Option B) ([`1g` design review](2026-12-01-1g-design-review.md), `OQ-2`). They were implemented with tests `1g-T17`–`1g-T21` and checked in the [`1g` implementation review](2026-12-01-1g-implementation-review.md), which is `Verified`. This review was never marked `Addressed` or verified on its own; the text below is the record as it stood when the trial stopped.

## Review outcome (so far)

**What works:**
- **Upgrade and restart.**
  - Migration `0007` applied cleanly to the live `1e` data, and all four services came up healthy.
  - Both clients reloaded onto the new bundle and caught up from the server's sync log with `200`s only (loveland from change 4423, andorra from 4499).
- **"Dig Deeper" mechanics.** Five requests from loveland (23:28–23:36 UTC) each produced:
  - `202` → one `mini_research` job at priority 10 (`user_request`) → a chained `enrich_item` at priority 10 with `force`;
  - research taking 1.7–4.6 s with under 1 s queue wait, and the re-summary taking 12–18 s;
  - no retries, no errors, and `stage_metrics` status `ok` for all five.

  The items were already read, and they were still re-enriched (the `Z-02` fix in practice).
- **Grounded syntheses.** "GPT-6 Astra, Looped Transformers…" (Ahead of AI) cites both arXiv papers it fetched and ties them to the article's claim. "AI has helped crack the No. 1 problem in math" (MIT Tech Review - AI) uses the fetched LinkedIn commentary accurately.
- **`Z-03` live.** With PDFs blocked by policy, the MIT item recorded exactly one `skipped_guardrail` PDF and still fetched two HTML sources.

**Main issue so far:** "Dig Deeper" readily chooses navigation and platform links (home pages, author profiles, search pages, newsletter sign-ups) when an item has no strong primary source (`TR-01`). The synthesis then either fills itself with meta-commentary (`TR-02`) or is built from weaker sources while the real primary source (a paper PDF) sits skipped (`TR-04`).

| Severity | Count | IDs |
| :--- | :--- | :--- |
| Blocker | 0 | — |
| Major | 0 | — |
| Minor | 5 | `TR-01`, `TR-02`, `TR-05`, `TR-06`, `TR-07` |
| Watch | 1 | `TR-03` |
| Owner question | 1 | `TR-04` (decided 2026-12-01: Option B) |

## Session log

- **23:10 UTC — Restart.**
  - Ollama relay re-enabled.
  - `db` started and backup `smartrss-20261130T231029Z.dump` (plus OPML snapshot) taken.
  - `make up` built the images, ran migration `0006 → 0007`, seeded 2 default prompts, and started `api`, `worker` and `web`, all healthy.
  - The worker reaches Ollama (`/api/version` → 0.40.18), and `/api/v1/health` reports `db`, `schema` = `ok`.
- **23:13–23:15 — Clients.**
  - `make install-client` on loveland, and by the owner on andorra; both kept their `config.env` and pairing.
  - After reloading, both clients synced. Each also made its two expected unauthenticated `401` probes of `/api/v1/devices`, and there were two harmless nginx "buffered to a temporary file" warnings during andorra's catch-up.
- **23:16 — Research status before any use.**
  - Nothing had run, as expected under the defaults.
  - `extract_content` had stored outbound links for 61 of the 73 items extracted since the restart.
  - Feeds whose stored links point to papers or repos: Ars Technica, Latent Space, huggingface blog, Interconnects, MIT Tech Review - AI, Simon Willison's Weblog, Nvidia blog.
- **23:24–23:25 — UI discoverability.** The owner looked for "Dig Deeper" and clicked **Re-enrich** on 11 Interconnects items instead. Re-enrich correctly reuses existing sources and does not research (`Q-5`), so those runs produced no research.

  The owner then found the button, which sits immediately right of Re-enrich and wraps to a second row in narrow windows. This is noted for `1g` UI polish, not as a defect.
- **23:28–23:36 — Five "Dig Deeper" runs:**

  | Item (feed) | Sources (status, type) | Useful? | Synthesis |
  | :--- | :--- | :--- | :--- |
  | AMD Server Performance Up 200x… (Phoronix) | `phoronix.com/review/amd-epyc-9006-7601` (ok, html, 3,275 chars); `phoronix.com/search/EPYC+9006` (ok, html, **114 chars**) | first yes; second **no** (a search page) | grounded in the earlier review's figures |
  | GPT-6 Astra, Looped Transformers… (Ahead of AI) | arXiv `2502.05171`, `2510.25741` (ok, arxiv abstract pages, about 2.7–3.0k chars) | yes, both | **grounded, cites both papers** |
  | Using Local Coding Agents (Ahead of AI) | arXiv `2605.24220` (ok); `github.com/earendil-works/pi` (ok, repo, 8,271 chars) | yes, both | **`NULL`**, see `TR-03` |
  | AMD's Zen 6 Family (Chips and Cheese) | `substack.com/` (ok, 1,384 chars); `substack.com/@cheesecake16` (ok, 357 chars) | **no**, home page and author profile | filler: "sources confirm the author's identity and platform…" (`TR-02`) |
  | AI has helped crack the No. 1 problem in math (MIT Tech Review - AI) | `forms.technologyreview.com/newsletters/…` (ok, 283 chars); `lnkd.in/p/eCBwxQy9` (ok, 910 chars); `alpo.ge/remark.pdf` (**`skipped_guardrail`**, PDFs off for the feed) | sign-up form **no**; LinkedIn commentary yes; the PDF was probably the primary source | grounded in the LinkedIn commentary (`TR-04`) |

- **23:38 — Feed policy enabled.** The owner turned on mini-research for **MIT Tech Review - AI**: `research_policy = {"enabled": true, "fetch_pdfs": false, "max_hops": 1, "guidance": ""}`, with `field_updated_at["research_policy.enabled"]` stamped 23:38:00 UTC.
  - Only items ingested after this point are researched automatically (`cluster_item` → `chain_research_or_enrich` → `mini_research` → `enrich_item`). Existing items need "Dig Deeper".
  - The feed polls every 60 minutes; its last poll was 23:11 UTC, so the next is around 00:11 UTC.
  - With `fetch_pdfs = false`, linked PDFs are recorded as `skipped_guardrail`, not parsed.

- **23:44–23:46 — Two paper-heavy feeds added.** The owner added **Import AI** (`https://jack-clark.net/feed/`, weekly, arXiv-heavy) at 23:44:12 and **BIS Working Papers** (`https://www.bis.org/doclist/wppubls.rss`, a PDF link in every item) at 23:44:53. Each then got `research_policy = {enabled: true, fetch_pdfs: true}` through Edit Feed, at 23:45:36 and 23:46:12.

  The first polls had already finished clustering by then (Import AI 23:44:17–23:44:37; BIS 23:45:00–23:45:22). So all 20 first-batch items went `cluster_item → enrich_item` with **no research**, because the policy was still off when `chain_research_or_enrich` ran (`TR-05`). The pipeline behaved as designed; the gap is in how new feeds are set up.

- **23:51 — First real PDF (BIS).** The owner ran **Dig Deeper** on "MaRCo@BIS: AI-agentic econometric analysis for central bankers".
  - Research took 31.1 s; the repo source was `ok`, and the 4.5 MiB paper PDF was `failed` with "TimeoutError:" (`TR-06`).
  - The re-summary ran at priority 10, and the relevance tier updated, which the owner noted as a plus.
  - Downloaded by hand and run through the sandboxed runner, the same PDF parses cleanly: 36 pages in 0.17 s at 72 MiB.

- **23:56 — Retry with a longer timeout.**
  - The owner raised `research_timeout_seconds` from 30 to 90 (`PATCH /api/v1/settings` at 23:56:07), then clicked **Re-enrich** instead of Dig Deeper (23:56:18). That re-summarized with the existing sources and did not retry the PDF (`TR-07`).
  - The reviewer queued the intended Dig Deeper with `smartrss research run d9a6a64f-… --json` (job 2822, `user_request`, `force_refetch`). Research finished in **9.2 s**: the PDF was `ok` (36 pages, 4,707,898 bytes, excerpt 31,899 chars, `truncated`), and the repo `ok`.
  - The download was far faster than the earlier 30 s timeout and the 43 s manual `curl`. bis.org's transfer speed varies widely, possibly cached after the manual download, which is a further reason a fixed wall-clock budget is fragile (`TR-06`).
  - Re-summary completed at 23:57:04, tier 4. **The synthesis is grounded in both sources**: the 7-stage workflow with human-in-the-loop checkpoints, the reference Python library with over 1,000 tests, the canonical model dictionary, and price-puzzle and weak-instrument flagging. This is the first end-to-end result with a real PDF.

---

## Minor

### TR-01 — "Dig Deeper" accepts navigation and platform pages as primary sources (*observed live in 3 of 5 runs; cause found by code reading*)

**Observed:**
- `substack.com/` and `substack.com/@cheesecake16` (Chips and Cheese is hosted on Substack);
- `phoronix.com/search/EPYC+9006`;
- `forms.technologyreview.com/newsletters/ai-demystified-the-algorithm/`.

Each was fetched as an `ok` source and fed to the LLM, taking one of the item's two source slots.

**Cause** (`domain/research.py`, §5.3): for `user_request` the minimum candidate score relaxes to `USER_REQUEST_MIN_CANDIDATE_SCORE = 15`, and the external-domain bonus alone is `+15`, so any link to another host qualifies. The navigation filter (`_SAME_SITE_NAV_SEGMENTS`) covers `/author/`, `/tag/`, `/login` and similar, but not:
- `/@user` profiles;
- bare host roots (`/`);
- `/search`;
- `/newsletter(s)`;
- `forms.`/`subscribe.` hosts;
- links from a custom domain to its hosting platform (Substack, Medium, Ghost).

The Phoronix search link is on the same host and should already lose the bonus, so its score needs checking when this is fixed.

**Expected — invariant:** *a fetched research source must be a content page about the item's subject, never site or platform navigation.*
- Drop bare host roots, `/@user`, `/search`, newsletter and sign-up pages, and links to the item's own hosting platform.
- Require at least one content signal (a Tier A or B host, an anchor or context cue, or a guidance match) in addition to the external-domain bonus, even for `user_request`.

**Regression test:** a unit case for `discover_candidates` using the observed links. Assert that none are selected, and that a genuine external article link still is.

### TR-02 — Sources with no useful content produce a filler synthesis instead of none (*observed live*)

**Observed:** for "AMD's Zen 6 Family", with two junk sources (see `TR-01`), `research_context` reads: *"…The provided research sources confirm the author's identity and platform but do not contain additional technical data to corroborate or contradict…"*. That text is shown to the user and indexed for search (weight B), but tells them nothing.

**Expected — invariant:** *`research_context` is either a synthesis of substantive primary-source content, or `NULL`.*
- The `1f-v1` system prompt asks the model to omit the field when no research sources are provided. Extend this to "when the sources add nothing substantive about the article's subject".
- Optionally, reject syntheses that only describe the sources' nature or authorship.
- Fixing `TR-01` removes most triggers.

**Regression test:** a prompt-contract unit test that the instruction is present. A live (`live_llm`) case with non-substantive excerpts asserting a `null` synthesis.

### TR-05 — A new feed's first batch of items can never be researched from the UI (*observed live; cause found by code reading*)

**Observed:** Import AI and BIS Working Papers were added at 23:44, then opted into research about 80 s later. Every first-poll item had already been clustered (within 5–30 s) and was enriched without research.

**Cause:**
- `POST /api/v1/feeds` accepts `research_policy` (`api/schemas.py` `FeedCreateRequest`), but the UI's Add Feed form (`FeedManagerView.tsx` `handleAddFeed`) sends only `feed_url`, `title` and `category_id`.
- The new feed's first poll is queued immediately.
- Research policy is applied only when an item finishes clustering, and turning it on later does not research items that were already enriched.

The only ways to research those items afterwards are **Re-enrich Unread** in Feed Manager (feed backfill, which routes through `chain_research_or_enrich`) or **Dig Deeper** on each item. Neither is discoverable as the fix.

**Confirmed at 23:49:10:** the owner clicked **Re-enrich Unread** on BIS Working Papers. `POST …/re-enrich-unread` returned `200` but matched **0 items**: the feed had 10 `read` items (opened by the owner to inspect them) and 15 `expired` (past the new-feed backfill cap). No `mini_research` jobs ran. Only 4 of the 10 read items have an enrichment; the other 6 background `enrich_item` jobs were skipped under the existing guard for read items (`job.priority >= 50`). So the workaround fails in exactly the common case of opening a new feed's items to see what they are. **Dig Deeper**, or `smartrss research run <item_id>`, per item is the only route.

**Expected — invariant:** *a feed that the user opts into research when they add it gets its first batch researched.* Either:
- add the research controls (Enable automatic mini-research, Fetch & parse linked PDFs) to the Add Feed form and send `research_policy` in the create call; or
- when research is turned on for a feed, offer (or automatically queue) research for its unread items that have no sources yet.

**Regression test:** a frontend unit test that Add Feed sends `research_policy` when the toggles are set. An integration test that a feed created with `research_policy.enabled` routes its first-poll items through `mini_research`.

### TR-06 — The 30 s per-source budget fails real papers from slow hosts, and the error says only "TimeoutError:" (*observed live; reproduced*)

**Observed (23:51):** the owner ran **Dig Deeper** on "MaRCo@BIS: AI-agentic econometric analysis for central bankers" (BIS Working Papers).
- The GitHub repo source succeeded (`bis-med-it/marco-BIS`, 19,804 chars).
- The paper PDF (`…working-paper-1395-….pdf`) was stored as `failed` with `error_message = "TimeoutError:"`. The request got `200 application/pdf` at 23:51:14, and the job ended at 23:51:44, exactly the 30 s `research_timeout_seconds`.
- The owner could open the PDF in a browser. The re-summary still ran, and the relevance tier updated, which the owner noted as a plus.

**Reproduced:**
- `curl` from the host: 4.49 MiB (4,707,898 bytes) at about 107 KiB/s, time to first byte 0.54 s, **total 43.1 s**. bis.org is simply slow.
- The same bytes through the real runner (`python -m smartrss.extract.runner`, PDF mode): `ok`, title "MaRCo@BIS: AI-agentic econometric analysis for central bankers", 36/36 pages, excerpt 31,899 chars (head and tail, `truncated`), **0.17 s, 72 MiB peak RSS**.

So the sandbox and parser are fine; only the transfer budget is too short.

**Problems:**
1. **Time budget.** One wall-clock limit covers the whole transfer. A steadily progressing 4.5 MiB download from a slow host fails, even though it is well within `research_max_pdf_mb = 20`. Retrying does not help, because the next run hits the same limit.
2. **Error message.** `str(TimeoutError())` is empty, so the user sees "TimeoutError:" with no explanation (`mini_research.py`, `_fetch_single_candidate`, the transient-error branch).

**Expected:**
- *A download that keeps making progress is not cut off by a budget sized for small pages.* Options:
  - apply a stall or idle timeout (no bytes for N seconds) as well as an overall cap derived from the size limit and a minimum throughput;
  - or raise the default `research_timeout_seconds` and its per-item deadline for PDFs.

  Either way, keep the `asyncio.timeout` hard ceiling and the lease heartbeat.
- *Failure messages name what happened*, for example "Download timed out after 30 s (2.9 of 4.5 MB received)".

**Regression test:** a `MockTransport` stream that sends a PDF slowly but steadily (for example 4 MiB over 40 s, simulated with a fake clock) and succeeds, while a stalled stream fails with a descriptive message.

**Workaround meanwhile:** raise **Settings → Curation → Mini-Research & PDF Guardrails → timeout** (allowed range 5–120 s) to 90 s. The per-item deadline becomes `min(90 × 2 + 15, 180) = 180 s`.

### TR-07 — "Re-enrich" and "Dig Deeper" are easy to confuse, and Re-enrich silently does not retry failed sources (*observed live, three times*)

**Observed:** the owner clicked **Re-enrich** when intending to research:
- 11 Interconnects items at 23:24–23:25, before finding Dig Deeper;
- MaRCo@BIS at 23:51:03, just before Dig Deeper;
- MaRCo@BIS again at 23:56:18, to retry the failed PDF after raising the timeout.

The two buttons sit side by side with similar styling. Re-enrich reuses the stored sources as designed (`Q-5`), so a `failed` or `skipped_guardrail` source stays failed and nothing tells the user that.

**Expected:** *the UI makes clear which action re-fetches sources.* For example:
- clearer labels or tooltips ("Re-summarize" versus "Research sources");
- a hint on non-`ok` source pills ("Retry with Dig Deeper");
- or a toast after Re-enrich on an item with failed or skipped sources that points to Dig Deeper.

This is UI polish, so it could go with `1g`.

## Watch

### TR-03 — No synthesis despite two relevant sources (*observed once*)

"Using Local Coding Agents" had two relevant `ok` sources: arXiv `2605.24220` "Polar: Agentic RL on Any Harness at Scale", and the `earendil-works/pi` agent-toolkit repository (8,271 chars). Yet the re-summary stored `research_context = NULL`. The enrichment was `completed`, not truncated (`prompt_truncated = false`), and the schema did request the field.

This may be a legitimate judgement by the model, since the paper is only loosely related to the post. **Action:** track how often it happens over the trial. If relevant sources often produce no synthesis, review the `1f-v1` wording, which may push the model too hard towards omission.

## Owner question

### TR-04 — Should "Dig Deeper" fetch PDFs for that one item by default?

On "AI has helped crack the No. 1 problem in math", the most promising link, `alpo.ge/remark.pdf`, was recorded as `skipped_guardrail` because the feed has `fetch_pdfs = false`. Meanwhile, a newsletter sign-up page took one of the two fetch slots.

As designed (§8.1), "Dig Deeper" sends `include_pdfs: false` unless the user takes the amber pill's **"Enable PDFs for this feed & Dig Deeper"** action, which also changes the feed's setting permanently.

- **Option A (current):** keep it as is. PDFs only when the feed allows them, or through the one-click action.
- **Option B:** an explicit "Dig Deeper" implies `include_pdfs` for that item only, leaving the feed setting unchanged. The sandbox and size and page caps still apply. This matches what the user asked for ("dig deeper on this item") without opting the whole feed in.

**Owner decision (2026-12-01): Option B.** "Dig Deeper" fetches PDFs for that item by default; the feed's `fetch_pdfs` setting is unchanged. Folded into `1g` scope with the other trial findings ([`1g` design review](2026-12-01-1g-design-review.md) `OQ-2`). Points for the design revision:
- **Scope:** only explicit user requests (`trigger_reason = 'user_request'`) imply PDFs. Feed-policy and heuristic research keep honouring `fetch_pdfs`.
- **Unchanged guardrails:** the global `research_max_pdf_mb` / `research_max_pdf_pages` caps, the sandboxed parser, and any global PDF kill switch still apply. If a global switch turns PDFs off, Dig Deeper must not override it.
- **UI:** the amber pill's "Enable PDFs for this feed & Dig Deeper" action stays, for opting the whole feed in; the plain "Dig Deeper" no longer needs it to reach a PDF.
- **Test:** a `user_request` run on a feed with `fetch_pdfs = false` fetches the PDF candidate; a `feed_policy` run on the same feed still records it `skipped_guardrail`.

---

**Next:** continue the trial. Record further `TR-` findings here, along with other live checks: research with feed policies enabled, PDF parsing on real papers, extraction latency under `Semaphore(2)`, and System Health.
