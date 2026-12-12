# Investigation: Triage for High-Volume Paper Feeds (arXiv cs.AI)

- **Date:** 2026-12-11
- **Author:** Claude Code (Opus 5.5), at the project owner's request
- **Status:** Open: proposal for the owner. No requirement or design is changed yet. The owner answers §8; the chosen options then become requirement changes, which the owner approves before Antigravity designs them.
- **Example:** the *arXiv cs.AI* feed (`https://rss.arxiv.org/rss/cs.AI`), polled once a day on `klamath` (v1.0.3).
- **Related:**
  - [arXiv research link selection bug report](../reviews/2026-12-11-v1.0.3-arxiv-research-link-selection.md) (`AR-01`–`AR-03`, branch `review/v1.0.3-arxiv-research-link-selection`);
  - [`1d` enrichment](../design/1d-llm-adapter-and-enrichment.md), [`1e` clustering & embeddings](../design/1e-deduplication-and-clustering.md), [`1f` mini-research](../design/1f-mini-research-and-pdfs.md), [`1g` feedback](../design/1g-feedback-and-evaluation.md);
  - [Digest support investigation](2026-12-02-digest-support.md), which faced the same "many things, few worth reading" problem inside one item.

---

## 1. The problem in one paragraph

A paper feed such as arXiv cs.AI publishes **300–400 items a day**. The owner wants to find the few key papers quickly. Today SmartRSS gives every paper the same full pipeline, and only then rates it: full-text fetch, optional research (PDF), then an LLM summary and tier. At that volume this costs hours of GPU time a day. And because the shipped default interest profile matches almost any AI paper, the ratings come out nearly all "High" or "Must Read". The ranking then can't separate the papers. What the owner wants is a **cheap first pass that narrows each day's list to the papers worth a look**, with the expensive work saved for those.

## 2. What arrives each day

The first poll (2026-12-11 13:20 UTC) took in the whole list, 403 items. This is the `announce_type` breakdown of the same list, downloaded at about 00:17 UTC on 2026-12-12:

| `arxiv:announce_type` | Count | Meaning |
|---|---|---|
| `new` | 89 | New submissions to cs.AI |
| `cross` | 171 | New papers from other categories that are cross-listed to cs.AI |
| `replace` | 48 | New versions of older cs.AI papers |
| `replace-cross` | 95 | New versions of older cross-listed papers |

- Each item's GUID carries the version (`oai:arXiv.org:2612.15599v1`), so a replacement is a new item to SmartRSS.
- The feed's description field holds the full abstract, prefixed with `arXiv:<id> Announce Type: <type>`.
- **Polling:** arXiv sends `Cache-Control: max-age` of about 24 h. SmartRSS uses it as the minimum wait and ignores the `Age` header (see §9). So the feed is polled once a day, a few hours after arXiv publishes at about 05:00 UTC. The owner says once a day is fine.
- **First poll:** only `backfill_cap` (10) items stayed unread; the other 393 were stored as `expired` (`1a`, `FR-FEED-05`). From the second poll on, every new item arrives unread.

## 3. What SmartRSS does today (measured on `klamath`, 2026-12-11)

**Pipeline order.** Each item goes `extract_content` → `cluster_item` (embedding) → `mini_research` (if the feed's policy allows) → `enrich_item` (summary, tags, depth, tier). The tier is the last thing computed.

**Cost per paper** (`stage_metrics` for this feed; mostly at `num_ctx` 8k/16k, with research on):

| Stage | Runs | Average | Notes |
|---|---|---|---|
| `extract_content` | 10 | 9.2 s | Fetches the `arxiv.org/abs/` page |
| `cluster_item` | 10 | 0.1 s | One embedding call (`nomic-embed-text`) |
| `mini_research` | 12 | 10.7 s | DOI, endorsers and PDF links (`AR-01`–`AR-03`) |
| `enrich_item` | 18 | 27.7 s | Average prompt about 2,800 tokens |

That is about 48 s a paper, or about **4–5 hours a day** at 300–400 papers. These are estimates from 10 papers. With research on at `num_ctx` 64k, one Dig Deeper run took 49.9 s for the summary alone (8,959 prompt tokens). The owner has since **turned automatic research off** for this feed (`research_policy.enabled = false`; Dig Deeper still works on demand).

**The tier does not separate papers.** All 18 arXiv enrichments so far are tier 4 (13) or 5 (5). The active interest profile is the shipped default ("Local LLMs, systems programming, databases, security, and practical developer tooling" as high priority), and nearly every cs.AI abstract fits it. The feed has no `curation_instructions`, and there are only 3 feedback events in the whole database, so the `1g` calibration has no examples to work with.

**The full-text fetch adds little for arXiv.** The feed already carries the abstract. The `abs` page gives the same abstract plus page furniture (about 3,000–3,500 characters). `AR-02` found the DOI page identical to the item text for all 10 papers. When extraction succeeds, `build_enrichment_messages` uses `extracted_text` instead of `raw_summary` (`backend/src/smartrss/llm/prompts.py:777-786`). So the LLM **never sees the `Announce Type:` line**: 0 of the 10 extracted texts contain it.

**Pieces that already exist and could be reused:**
- Every item that is not expired gets an embedding in `item_embeddings` (`1e`), in about 0.1 s. Nothing uses embeddings for ranking yet.
- The reader has a minimum-tier filter (`min_tier`, `frontend/src/App.tsx:80`), so a good tier is directly useful.
- Feed `curation_instructions`, `feed_instruction` notes, and thumbs-up/down calibration examples are injected into the enrichment prompt (`FR-FB-01`, `FR-FB-02`).
- The `1l` evaluation harness can replay a labelled set against prompt or model changes (`FR-FB-03`).

## 4. How others approach it

Every system found uses the same overall shape: **a cheap filter narrows the pool, an LLM judges the title and abstract of what is left, and only the winners get full reading.**

- **Scholar Inbox** (Tübingen; ACL 2025 demo, [arXiv:2504.08385](https://arxiv.org/abs/2504.08385)) is a free service. A per-user content-based recommender is trained on the user's positive and negative ratings and sends a daily digest from arXiv, bioRxiv and other archives. It handles cold start with a "map of science" plus active learning: it asks the user to rate selected papers. Its evaluation uses a released dataset of about 800k ratings.
- **IArxiv** ([arXiv:2002.02460](https://arxiv.org/abs/2002.02460), 2020) learns topic preferences from papers the user registers. It sorts each day's release by the inner product with the user's profile. No LLM is involved.
- **ArXplorer** ([GitHub](https://github.com/billxbf/arxplorer)) scrapes the daily new-listings page and ranks in two stages against a natural-language interest prompt.
- **arxivdigest** ([GitHub](https://github.com/omarmahamid/arxivdigest)) asks GPT to rate each day's abstracts against a written interest statement and emails the result.
- **Research designs** with the same shape:
  - BM25, then embedding re-rank, then an LLM assigning one of four relevance classes ([MDPI 2025](https://www.mdpi.com/2078-2489/17/11/1072));
  - an embedding top-N, then an LLM re-ranker ([arXiv:2506.22026](https://arxiv.org/pdf/2506.22026));
  - an embedding filter, then a binary LLM gate that **fails open**, keeping a paper when the LLM's answer can't be parsed ([arXiv:2607.22574](https://arxiv.org/pdf/2607.22574));
  - an LLM choosing from numbered lists of abstracts, with the order shuffled across runs to reduce position bias ([arXiv:2610.00891](https://arxiv.org/pdf/2610.00891)).

These were found by web search on 2026-12-11. Only the descriptions above were read; none of the tools was run.

## 5. Options

Options P-1 and P-2 are settings the owner can change today. P-3 to P-7 need requirement and design work.

### P-1. Skip the full-text fetch for arXiv (setting only)

Set `fetch_full_text = false` on the feed. The enrichment then reads the feed's own abstract (`raw_summary`), which saves about 9 s a paper and one request to arxiv.org per paper. It also makes `Announce Type:` visible to the LLM, so P-2's instructions can use it. Research and Dig Deeper are unaffected: research reads the item's links, not `extracted_text`. *Not yet tried on this feed.* After the change, check that items still reach `enrich_item` and that summaries are no worse.

### P-2. Write arXiv-specific instructions and give feedback (setting only)

This is the biggest lever available today, because the tier inflation in §3 comes from the prompt, not the model.
- Put arXiv-specific `curation_instructions` on the feed. They should say what makes a paper "Must Read" for the owner and what to rate low: for example, surveys, leaderboard-only benchmark papers, and `replace` / `replace-cross` items (which needs P-1).
- Make the global interest profile less generic, or keep it general and let the feed instructions narrow it.
- Give thumbs up/down on the first few days of papers, so `FR-FB-02` calibration has examples. About 10–20 of each is a reasonable start; this number is a guess, not measured.
- Then use the reader's minimum-tier filter.

### P-3. Use arXiv's announce type (code)

- Parse `arxiv:announce_type` (or the `Announce Type:` prefix) into item metadata.
- Let a feed choose to drop or demote `replace` and `replace-cross` items. Those 143 of 403 items are papers already announced; the owner may have seen an earlier version.
- Possibly show the type as a badge.

This is small and specific to arXiv. It could be framed more generally as "per-feed rules on item metadata". The owner should decide whether that generality is wanted (§8, Q2).

### P-4. Rank by similarity to liked papers (code)

Embeddings already exist for every new item. An **affinity score** could be computed in `cluster_item` at no extra LLM cost, as either:
- the similarity to the centroid (or the nearest *k*) of the owner's thumbs-up items for that feed or category; or
- a small linear classifier on embeddings, trained on thumbs up versus down, which is what Scholar Inbox and IArxiv do.

The score could then:
- (a) only sort the list;
- (b) also be given to the LLM as a hint; or
- (c) gate the expensive stages, so that low-affinity papers get a summary-only enrichment or none until opened.

Points to settle:
- **Cold start:** there are 3 feedback events today. It needs a fallback, such as a written interest statement embedded as a pseudo-example, or Scholar Inbox-style "rate these 10".
- **Fail open:** if no score can be computed, the paper is treated normally.
- **Whether `nomic-embed-text` separates papers within one field well enough.** This is the main unknown; experiment X-2 measures it.

### P-5. Rate first, research after (code)

For feeds where it is enabled:
1. enrich from the abstract only;
2. run `mini_research` automatically only when the tier is at or above a threshold (for example 4);
3. re-enrich with the research.

This reverses today's order for high-volume feeds. It roughly doubles the LLM calls for the top papers but removes research from the rest. It touches `FR-RES-01` (triggers) and the `1f` job chaining. The `1g`/`1f` rules for Dig Deeper priority and reuse of existing sources apply.

### P-6. Rate several abstracts per LLM call (code)

Rate a batch of, say, 10–20 abstracts in one call that returns only a tier and a short reason per paper. A full summary follows only for papers rated at or above a threshold, or when one is opened. This could cut triage time by a large factor, because most of today's 28 s is spent generating the summary, takeaways and tags.

The risks are position bias (see the shuffling in §4), schema failures that affect a whole batch, and the calibration examples taking prompt space. The `1h` per-entry digest scoring is the closest existing pattern. In the digest investigation (§10.2 X-2), batches of 12 entries on this model took a median of 17 s per call, with 114 of 114 entries validly scored and a real spread of tiers. That suggests batching works, though digest entries are shorter than abstracts.

### P-7. A "top N today" view for high-volume feeds (code, client)

Show the best N unread papers of the day for a feed (by tier, then affinity), plus a "mark the rest read" action. The list stays in the database and remains searchable. This mostly reuses the existing tier filter and bulk mark-read (with the `v1.0` bulk-read fix), so it may need very little new code.

## 6. Suggested path

1. **Now (owner, settings):** P-1 and P-2. Watch the next two or three daily polls.
2. **Measure:** experiments X-1 and X-2 (§7), using the papers that arrive anyway.
3. **First code (small):** P-3, plus P-7 if the tier filter alone is not enough.
4. **Then, depending on X-2 and X-3:** P-4 (if embeddings separate papers well) and P-5 (if the owner wants research to happen automatically again). Choose P-6 instead of, or as well as, P-4 if X-3 shows the summary step is still the bottleneck.

## 7. Suggested experiments

- **X-1. Does P-2 spread the tiers?** After the instructions are written, compare the tier distribution of one daily batch with today's 18/18 at tier 4–5. Success: a clear minority at tier 4–5, and the owner agrees with a sample of 20.
- **X-2. Do embeddings separate the owner's papers?** The owner marks about 20 papers from a daily batch as wanted or not. Rank the batch by cosine similarity to the "wanted" set (leave-one-out) and measure how many of the owner's picks fall in the top 10–15%. This runs offline from `item_embeddings`, with no LLM.
- **X-3. What does triage cost without summaries?** Time a tier-only prompt for one abstract, and a batch of 10–20 (P-6), against today's full enrichment (27.7 s). Check agreement with the full enrichment's tier on the same papers.
- **X-4. Is P-1 neutral?** Re-enrich 10 papers with `fetch_full_text = false` and compare summaries and tiers with the extracted-text versions.

## 8. Questions for the owner

1. **Scale target:** how many papers a day do you want to look at? 10? 20? (This sets N for P-7 and the thresholds.)
2. **Replacements:** drop `replace` / `replace-cross` items, or keep them but rate them low? Should this be arXiv-specific or a general per-feed metadata rule (P-3)?
3. **Automatic research:** off for this feed for good (Dig Deeper only), or back on for top-tier papers only (P-5)?
4. **Learning from feedback:** are you willing to rate a starter set (about 20 papers) so P-4 has examples, or should it start from a written interest statement?
5. **Unrated papers:** should papers below the threshold still get a full summary in the background (slower, uses GPU overnight), or only when opened?
6. **Other high-volume feeds:** should the design target arXiv only, or any feed over some daily volume (for example, other arXiv categories later)?

## 9. Related findings not covered here

- **`Cache-Control` freshness ignores `Age`.** `compute_next_poll_delay` (`backend/src/smartrss/domain/backoff.py:76`) takes `max-age` as the minimum wait but ignores the `Age` header.
  - On 2026-12-12 at about 00:17 UTC, arXiv sent `max-age=85707` with `age=68722`, so the cached copy actually expired at about 05:00 UTC.
  - The next poll was scheduled for 12:17 UTC instead, about 7 hours late, every day.
  - The specs (`data-model.md` §3.3 "Respect … `Cache-Control: max-age` lower bounds"; `1a` §9.1 `poll_feed`) don't mention `Age`.
  - The owner says a once-a-day poll is acceptable, so this is recorded here and not filed as a bug for now.
- **arXiv research link selection** (`AR-01`–`AR-03`) is filed separately. P-5 depends on it being fixed.
