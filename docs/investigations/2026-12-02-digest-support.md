# Investigation: Better Support for Digest Newsletters and Podcasts

- **Date:** 2026-12-02
- **Author:** Claude Code (Opus 5.5), at the project owner's request
- **Status:** Exploration. This is not a spec or a requirement, and nothing here is approved. It is a starting point for the owner to decide the direction. After that, the normal path is a requirements update, then a component design, a design review, implementation, and an implementation review.
- **Examples:**
  - *Last Week in AI* (`lastweekin.ai`): the weekly newsletter plus the podcast show notes, for example [LWiAI Podcast #258](https://lastweekin.ai/p/lwiai-podcast-258-opus-55-sol-and).
  - *The Neuron* ([theneurondaily.com](https://www.theneurondaily.com/)): a daily newsletter.
- **Related:**
  - [`1f` mini-research](../design/1f-mini-research-and-pdfs.md) and [`1e` clustering](../design/1e-deduplication-and-clustering.md);
  - `FD-1` (per-category profiles) and `FD-2` (podcasts) in the [`1a`–`1e` user-test review](../reviews/2026-11-29-1a-1e-user-test-review.md).

---

## 1. The problem in one paragraph

A **digest** is one feed item that contains many sub-stories. Each sub-story has a headline, a sentence or two of commentary, and one or more links out. Today SmartRSS treats a digest the same way it treats an article:
- one TL;DR;
- 2–5 takeaways, with no links;
- one relevance tier;
- research on up to two links, which it uses to check the item's claims.

What the owner wants instead is a **map of the digest**: every sub-story listed with its own link(s), the interesting ones highlighted, and a way to drill into any one of them.

## 2. What the two examples look like

| | Last Week in AI: newsletter (#347–#349) | Last Week in AI: podcast (#258) | The Neuron |
| :--- | :--- | :--- | :--- |
| **Platform** | Substack | Substack | beehiiv |
| **RSS** | `https://lastweekin.ai/feed` (subscribed) | the same feed | **The feed exists**: `https://rss.beehiiv.com/feeds/N4eCstxvgX.xml`, linked only in the page footer. `theneurondaily.com/feed` and `/rss` return the site's 404 page. |
| **Full content in feed** | Yes, `content:encoded` with headings, lists and links | Yes (show notes only) | Yes, `content:encoded` (the feed is about 593 KB) |
| **Structure** | `h3` sections, then `h4` story headlines, each with a "Sources:" list of 1–6 links | 5 categories (Tools & Apps, Applications & Business, Projects & Open Source, Policy & Safety, Research & Advancements). Each sub-story is `(HH:MM:SS) [Headline \| Source](url)`. | A lead story (3–4 paragraphs plus "Why this matters"), then "Around the Horn" (about 6 linked one-liners), "Treats to Try" (about 8 tools), "Midweek Wisdom" (about 4) and more |
| **Size** | 40–72 links in the feed HTML; 30–41 K characters | 17 sub-stories with 20 story links, plus about 10 sponsor and site links | About 20 short items plus 1 lead story; about 40–45 links |
| **Noise** | Self-links | Sponsor links (odsc.ai, langfuse, box, notion, factormeals) | Sections marked "FROM OUR PARTNERS"; the first "Treats" item can be sponsored (marked `*`); sponsor links carry different UTM values |
| **Transcript** | — | None on the page | — |
| **Archive** | Substack archive | — | `/archive?page=N`, about 98 pages; issues at `/p/<slug>` |

`robots.txt` for The Neuron doesn't block general crawlers. It only blocks Amazonbot and Nutch.

**Takeaway:** both publishers are on newsletter platforms that publish full-content RSS. The "no RSS" problem for The Neuron is really a **feed discovery** problem, and the owner can subscribe to the beehiiv URL today.

## 3. What SmartRSS does today (measured on production, 2026-12-02)

The Last Week in AI feed has `research_policy = {"enabled": true, "max_hops": 1, "fetch_pdfs": false}` and `research_max_sources_per_item = 2`.

| Item | Characters in feed HTML | `extracted_text` | Links in feed HTML / links kept | Enrichment | Research |
| :--- | ---: | ---: | :--- | :--- | :--- |
| #349 newsletter | 29,808 | 12,301 | 40 / 30 | `news-brief`, tier 4, 5 takeaways | 2 arXiv papers |
| #348 newsletter | 35,010 | 17,431 | 58 / 30 | `news-brief`, tier 4 | 1 arXiv paper and 1 Ars Technica article |
| #347 newsletter | 41,180 | 19,378 | 72 / 30 | `news-brief`, tier 4 | 2 arXiv papers |
| #346 newsletter | 3,163 | **365** | 7 / 16 | `news-brief`, tier 4 | 1 repository |
| Podcast #258 | 10,494 | 4,843 | 27 / 30 | `discussion`, tier 4 | 2 arXiv papers |

The takeaways and TL;DR for these items read well. The gap is in how they are structured, not in how accurate they are.

### Root causes

1. **R1: the enrichment schema has the shape of a single article** (`llm/schema.py:78`, `llm/prompts.py:83`).
   - Output is a `tldr`, 2–5 `takeaways` as plain strings, and one `relevance_tier`.
   - There is nowhere to put a link or a sub-story, so a 17-story episode is compressed into 5 bullets.
2. **R2: the LLM reads text with the links removed.**
   - Enrichment uses `extracted_text`, which is trafilatura's plain text of the web page. This drops the links and often half the content: #349 kept 12.3 K of 29.8 K characters.
   - #346 kept only 365 characters. That is an extraction failure the boilerplate check (`Y-05`) didn't catch.
3. **R3: the links are captured but not used for this.**
   - `items.extracted_links` (`extract/runner.py:37`) already holds `{url, anchor_text, context_snippet}` for each link.
   - For the podcast, `context_snippet` is exactly the sub-story line, for example `(00:44:34) DeepSeek-V4.1-Flash: Pushing the Limits of KV Cache Compression`.
   - However:
     - it is **capped at 30 links** and sorted with arXiv first (`_bound_links_serialized`), so the digests with 40–72 links lose stories;
     - it comes from the **web page**, not the feed HTML;
     - sponsor links take up slots: 10 of the 30 in #258;
     - it is used **only to choose research candidates**. It isn't sent to the client.
4. **R4: research is built to verify, not to map.**
   - `1f` picks the 1–2 best *primary sources* (`max_sources=2`, arXiv first).
   - It writes them up as a single `research_context` paragraph that confirms the article.
   - For a digest, that means 2 sub-stories out of 17 get looked at, chosen by link type rather than by interest.
5. **R5: the client shows the original, but without structure.**
   - The reading pane renders the sanitised feed HTML (`SafeHtml`, `ReadingPane.tsx:1185`), so the links are there to read.
   - But the HTML is cut at 32,768 characters when it syncs (`MAX_RAW_SUMMARY_CHARS`), so the end of #347 (41 K characters) is missing on the client.
   - Nothing on the client highlights entries, ranks them, or ties them to the rest of your feeds.
6. **R6: digests aren't connected to clustering.**
   - Clustering embeds the whole digest as one item, so the digest can't join the clusters for the stories it mentions.
   - Many of these sub-stories are probably already in your other feeds (TechCrunch, The Verge, arXiv). Today you can't tell which.

## 4. The design space

Each dimension below can be decided mostly on its own. Section 5 then combines them into end-to-end options.

### 4.1 Detecting a digest

| Option | How | Notes |
| :--- | :--- | :--- |
| **D-a: per-feed setting** | `feed.content_kind = article \| digest \| podcast`, set in the Feeds tab, the same way `research_policy` is | Explicit and predictable, and it matches the per-feed controls from `1f`/`1g`. The owner sets it once per feed. |
| D-b: heuristic | Many links, repeated list or heading blocks, a "Sources:" pattern, timestamp lines | Can *suggest* turning on D-a; it doesn't need to decide on its own. |
| D-c: LLM label | Add `depth_type = "digest"` to the enrichment output | Comes almost free, but the digest pass needs to know the kind *before* the LLM call. Most useful as a second check. |

**Leaning:** D-a, with D-b offering suggestions ("this feed looks like a digest. Turn on digest mode?").

### 4.2 Splitting a digest into entries

| Option | How | Strengths | Weaknesses |
| :--- | :--- | :--- | :--- |
| **S-a: deterministic HTML splitting** | Parse the feed's `content:encoded`, not the web page, into blocks at headings, `li` with links, and "Sources:" lists. Small per-platform rules for Substack and beehiiv. | Exact links and no hallucination. No LLM cost. Easy to test with recorded fixtures. Keeps the timestamps. | Breaks when templates change. Each new publisher may need a rule. Can't write a summary. |
| S-b: LLM splitting | Number the links in the text (`[L7]`) and ask for `[{section, headline, gist, link_ids[], sponsored}]` | Works with any publisher. Writes a gist for each entry. | 30–70 K characters is roughly 8–18 K tokens on one GPU with concurrency 1. The model can merge or drop entries. Needs a bigger output budget than `LLM_MAX_OUTPUT_TOKENS = 1024`. |
| **S-c: hybrid** | S-a proposes the blocks and their exact links. The LLM, in batches, writes a one-line gist and a tier for each entry and flags sponsors. If S-a finds no structure, fall back to S-b. | Links stay exact, because the LLM can only refer to link IDs. LLM work is limited and can be resumed. | Two parts to build. |

**Shared rule for any option:** the LLM never writes URLs. It refers to links by ID, and the server keeps only IDs that exist in that item. This is the same trust boundary as `1f` (ADR 0006: untrusted content, safe rendering).

### 4.3 Where entries live (data model and sync)

| Option | Shape | Sync and lifecycle impact |
| :--- | :--- | :--- |
| **M-a: a field on the enrichment** | `item_enrichments.digest_entries jsonb`: `[{entry_id, section, headline, gist, links[{url, domain, sponsored}], timestamp?, tier?}]` | Smallest change. It travels with the enrichment aggregate that already syncs, and is replaced when the item is re-enriched. No read state or feedback per entry. |
| M-b: a child table | `item_entries(id, item_id, ordinal, …)` with its own tier, embedding and cluster link | Allows Dig Deeper, votes and cluster links per entry. It's a new sync aggregate, so per-field LWW and ADR 0004 apply, plus restore and expiry rules. |
| M-c: turn entries into items | Each entry becomes a synthetic `item` (with `parent_item_id`) pointing at the external URL | Reuses everything: ranking, read state, feedback, dedup, clustering and research. But it floods the unread list, makes `guid`, expiry and backfill harder, and blurs what a feed item means. It also changes the `data-model.md` invariants the most. |

**Leaning:** M-a first, using stable `entry_id`s (a hash of section and canonical link set) so that M-b can be added later without changing the client.

### 4.4 Showing it in the client

A **Digest** tab in the reading pane, next to "Summary", "Extracted" and "Original":
- entries grouped by section, each with its headline, a one-line gist, source domains as links, a podcast timestamp, and a relevance badge;
- entries at or above a chosen tier highlighted, and optionally sorted to the top;
- an **"Also in your feeds"** marker when an entry matches an existing cluster (see §4.6), with a link to it;
- sponsor entries greyed out or hidden;
- one action per entry: open the link, or **Dig Deeper on this entry** (§4.5);
- the list view shows the count, for example "17 stories · 4 highlighted".

This works offline: everything except opening links is metadata that has already synced. That fits ADR 0005's rule of caching metadata only.

### 4.5 Research for each entry

| Option | Behaviour |
| :--- | :--- |
| **R-a: on demand only** | "Dig Deeper" on one entry runs `1f` with that entry's links as the candidates. The result is a `research_context` for that entry. |
| R-b: automatic top-K | After splitting, research the K highest-tier entries automatically (for example K = 3), using the feed's research policy |
| R-c: research every entry | Too expensive with one local GPU. Rejected. |

**Leaning:** R-a, then R-b once the tiers for each entry prove reliable. Either way, sponsor links and self-links are dropped before any candidate is scored. The `1f` ordering that ranks arXiv first should not apply to digests.

### 4.6 Connecting digests to clustering

Embed each entry's `headline + gist` with the existing embedding model and compare it with recent clusters (the same 72 h exact scan as `1e`):
- **Show only:** mark the entry "covered by *N* items in your feeds". This doesn't change the clusters, so it's cheap and safe.
- **Attach:** add the entry to the cluster, which requires M-b. Then the cluster view can show "also discussed in Last Week in AI #349, at 00:44:34".

This is likely the biggest benefit beyond what was asked for. A weekly digest is mostly a recap of stories you may already have read. Marking those lets the digest point you to the stories you *missed*.

### 4.7 Sources without (visible) RSS

| Option | Effort | Notes |
| :--- | :--- | :--- |
| **F-a: better feed discovery** | Small | When subscribing, also look at footer links and try platform patterns: Substack `/feed`, beehiiv `rss.beehiiv.com/feeds/<id>.xml`, Ghost `/rss/`, Buttondown `/rss`, WordPress `/feed/`. All fetches go through `SafeHttpClient`. This alone fixes The Neuron. |
| F-b: an HTML "archive" source | Medium | A new kind of feed that turns a listing page (`/archive`) into items using CSS selectors. Polling stays polite and follows `robots.txt`. It breaks when the site changes its template. |
| F-c: email ingestion | Large | A dedicated IMAP mailbox, with emails turned into items. Covers newsletters that only arrive by email. But it's a new attack surface (email HTML, tracking redirects, credential storage), so it needs an ADR. |
| F-d: self-hosted RSS-Bridge | Medium (operations) | A separate container that makes feeds for sites without one. It's a third-party dependency that does its own fetching *outside* `SafeHttpClient`, which conflicts with ADR 0006. |
| F-e: hosted converters (kill-the-newsletter, rss.app) | Small | Sends the owner's subscriptions to a third party. Conflicts with the project's privacy and LAN-first stance. Not recommended. |

**Leaning:** F-a now. Keep F-c as a possible Phase 3 item, and only if a newsletter the owner wants turns out to be email-only.

### 4.8 Podcasts (ties to `FD-2`)

Show notes with timestamps fit into M-a as `timestamp` fields. If the feed's `enclosure` URL is kept, an entry could link to `audio#t=2674`.

There is no transcript, so the summaries for each entry come from the show notes and the linked articles, not from the audio. Transcription (for example with a local Whisper model) is a separate, much larger feature. It belongs under `FD-2`.

## 5. End-to-end options

| | **Option 1: Digest lens** | **Option 2: Digest entries as first-class records** | **Option 3: Explode into items** |
| :--- | :--- | :--- | :--- |
| **Pieces** | D-a, S-c, M-a, §4.4 view, R-a (with the entry's links passed to the existing Dig Deeper), §4.6 show-only matching, F-a | Option 1 plus M-b: per-entry tier, votes, Dig Deeper results, and clusters it can join | D-a, S-c, M-c |
| **New sync surface** | One new field on the enrichment | A new aggregate | None, but the volume of items grows a lot |
| **LLM cost for each digest** | Batched gists and tiers for about 20–70 entries (estimate: 1–3 extra calls) | The same, plus embeddings for each entry | One full enrichment for each entry (about 20–70 calls), and research on top of that |
| **Benefit** | Covers the request: entries, links, highlights, drill-in | Also connects a digest to the rest of your reading, and feedback for each entry improves ranking | Everything comes free, but the unread list becomes noisy |
| **Risk** | Low | Medium (ADR 0004 sync rules, restore) | High (`data-model.md` invariants, expiry, UI noise) |

**Recommendation:** build Option 1, designed so it can grow into Option 2. Stable `entry_id`s and a schema that M-b can take over without a client change are what make that possible.

## 6. Quick wins (don't depend on the choice above)

1. **Subscribe to The Neuron now** using `https://rss.beehiiv.com/feeds/N4eCstxvgX.xml`, and put it in the same category as Last Week in AI.
2. **Take links from the feed HTML as well as the page.** `raw_summary` often has the better structure, and `1f` already reads `summary_links` from it as a fallback.
3. **Make the link cap and its ordering configurable for each feed.** A digest needs 60–80 links in source order. The arXiv-first ordering suits verifying a single article.
4. **Filter out sponsor links and self-links** (by publisher domain, "partners" markers, and sponsor-style UTM parameters) before links are kept or researched.
5. **Report extraction that drops content.** When `extracted_text` is much shorter than `raw_summary`'s text (as with #346: 365 characters against 3,163), fall back to the feed HTML. This is a close relative of `Y-05`.

## 7. Suggested exploration experiments

These can all run with no schema change, as scripts or using the `smartrss eval` harness:

| # | Experiment | Question it answers |
| :--- | :--- | :--- |
| X-1 | Run S-a on the 5 Last Week in AI items in the database and about 3 issues of The Neuron | How many entries and links does deterministic splitting recover, compared with a hand count (17 sub-stories and 20 links for #258)? |
| X-2 | Run S-c's LLM step on those entries with the production model | Time and tokens for each digest. Do the per-entry tiers agree with the owner's judgement? |
| X-3 | Embed each entry and match it against the last 7 days of clusters | What share of digest entries is already covered by other feeds? This decides whether §4.6 is worth building. |
| X-4 | Build a static mock of the Digest tab using X-1/X-2 output | Is this the reading experience the owner wants, before any client code is written? |

## 8. Questions for the owner

1. **Goal:** is the main use *triage* (which of these 17 should I open?) or *coverage* (what did I miss from my other feeds?). The first points to per-entry tiers, the second to §4.6 matching.
2. **Feedback for each entry:** should 👍/👎 on an entry feed calibration (`1g`)? If yes, that's Option 2.
3. **Unread semantics:** does reading the digest mark all its entries as seen? Should a highlighted entry stay visible after the digest is read?
4. **Automatic research:** on demand only (R-a), or automatic research of the top-K entries (R-b)?
5. **Sources without RSS:** is F-a (discovery) enough for now, or is there an email-only newsletter that would justify F-c?
6. **Podcasts:** are timestamps and links enough, or should transcripts (`FD-2`) be in scope?
7. **Phase:** should this be a Phase 1 follow-on milestone (`1h`) or Phase 3 work? A new requirement group (for example `FR-DIG-01…`) is needed either way.

## 9. Next steps

1. The owner reads this, answers §8, and chooses which §7 experiments to run.
2. Claude Code or Antigravity runs the chosen experiments and adds the results here.
3. Update `requirements.md` with digest requirements, then write a component design (Antigravity) and run the normal design review.
