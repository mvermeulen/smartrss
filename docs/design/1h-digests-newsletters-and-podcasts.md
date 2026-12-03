# Component Design 1h: Digests, Newsletters & Podcast Show Notes

> **Status:** **Implemented & Approved** *(implementation **Approved** by the project owner 2026-12-02 after implementation review [`HI-01`–`HI-07`](../reviews/2026-12-02-1h-implementation-review.md) and follow-ups `HI-02-F1`, `HI-05-F1` verified over 2 passes; implementation complete on branch `milestone/1h` 2026-12-02; design **Approved** by the project owner 2026-12-02 after design review [`HD-01`–`HD-11`](../reviews/2026-12-02-1h-design-review.md) and follow-up `HD-04-F1` Verified over two passes; requirements `FR-DIG-01`–`09` approved by the project owner 2026-12-02)*
> **Milestone:** `1h` — Digests, Newsletters & Podcast Show Notes ([Requirements §4.8 & §6](../requirements.md#48-digests-newsletters--podcasts-approved-2026-12-02-by-project-owner-milestone-1h-with-fr-dig-09-noted-for-1i))
> **Requirements Covered:** `FR-DIG-01`, `FR-DIG-02`, `FR-DIG-03`, `FR-DIG-04`, `FR-DIG-05`, `FR-DIG-06`, `FR-DIG-07`, `FR-DIG-08` *(and forward-compatible boundary for `FR-DIG-09` in `1i`)*, `FR-FEED-01`, `FR-RES-01`–`03`, `FR-LLM-01`–`03`, `FR-STATE-04`, `FR-SYNC-01`–`04`, `FR-UI-01`, `NFR-SEC-02`, `NFR-SEC-03`, `NFR-SYNC-01`, `NFR-SYNC-02`, `NFR-LLM-01`, `NFR-OPS-01`
> **Related ADRs:** [ADR 0001](../decisions/0001-tech-stack-and-container-topology.md), [ADR 0002](../decisions/0002-native-sync-api-and-detached-client-model.md), [ADR 0003](../decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md), [ADR 0004](../decisions/0004-sync-watermark-aggregates-and-restore-epoch.md), [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md)
> **Prerequisite Specs:** [`1a-backend-ingestion-and-security.md`](1a-backend-ingestion-and-security.md), [`1b-sync-protocol-and-search.md`](1b-sync-protocol-and-search.md), [`1c-client-ui-and-offline-shell.md`](1c-client-ui-and-offline-shell.md), [`1d-llm-adapter-and-enrichment.md`](1d-llm-adapter-and-enrichment.md), [`1e-deduplication-and-clustering.md`](1e-deduplication-and-clustering.md), [`1f-mini-research-and-pdfs.md`](1f-mini-research-and-pdfs.md), [`1g-feedback-and-evaluation.md`](1g-feedback-and-evaluation.md)
> **Source Investigation:** [`docs/investigations/2026-12-02-digest-support.md`](../investigations/2026-12-02-digest-support.md) *(owner decisions §8.1 & §10.5, experiments X-1–X-4)*

---

## 1. Scope, Boundaries & Key Design Decisions

Milestone `1h` gives SmartRSS first-class support for **digest newsletters and podcast show notes** (e.g., *Last Week in AI* newsletter & podcast, *The Neuron*, *TLDR*): turning a multi-story digest item into a structured, link-exact, relevance-highlighted **map of sub-stories** that syncs cleanly for detached reading, surfaces overlap with the owner's other feeds, supports per-entry on-demand **"Dig Deeper"** research, and discovers newsletter RSS feeds from plain site URLs.

### 1.1 In Scope for `1h`
1. **Per-Feed Content Kind & Non-Intrusive Suggestions (`FR-DIG-01`)**:
   - Explicit `feeds.content_kind` ∈ `('article', 'digest', 'podcast')` (default `'article'`), editable via Feeds tab, ReadingPane suggestion banner, `PATCH /api/v1/feeds/{id}`, offline `feed_set_field` LWW mutation, and feed CLI (`smartrss feeds add --content-kind`, `smartrss feeds set-kind`).
   - Deterministic server-side suggestion (`feeds.suggested_content_kind` ∈ `('digest', 'podcast') | NULL`) computed over recent items when `content_kind == 'article'` and not dismissed (`feeds.content_kind_suggestion_dismissed`). The server **never** auto-changes `content_kind`.
   - Online `POST /api/v1/feeds/{id}/reprocess-digest` action (and CLI `smartrss digest reprocess`) to re-extract & re-enrich recent items (default `10`, including `read` items) after enabling digest/podcast mode on an existing feed.
2. **Sandboxed Page HTML Retention & Deterministic Pluggable Entry Extraction (`FR-DIG-02`, `FR-DIG-08`, `HD-04`, `HD-05`, `Q-4`)**:
   - For `digest` and `podcast` feeds, `extract_content` retains structurally sanitized, byte-capped page HTML (`items.extracted_html`, server-only, `<= 256 KiB` UTF-8) produced via `smartrss/extract/html_ops.py` strictly inside the isolated `512 MiB` `extract/runner.py` subprocess, and captures up to `120` source-ordered outbound links (`<= 128 KiB` serialized JSON) instead of the `30`-link arXiv-first cap used for articles.
   - `poll_feed` extracts and validates podcast audio enclosures (`items.enclosure_url`, `items.enclosure_type`, synced metadata).
   - Pure deterministic splitter (`smartrss/domain/digest.py`) behind a pluggable `DigestTextSource` protocol (`FeedHtmlDigestSource` + `PageHtmlDigestSource` — splitting both when `extracted_html` is present and keeping whichever yields more editorial entries — then `CapturedLinksDigestSource`, leaving a clean `enrich_entry_text` hook for milestone `1i`'s `TranscriptDigestSource` without schema changes).
   - Detects truncated feed teasers (final self-link `"Read more"` / `"Continue reading"` in `raw_summary`) AND raw-page paywall markers inside the isolated subprocess *before* allowlist sanitization (persisted as server-only `items.page_paywall_detected` surviving `fallback_rss` downgrades), classifying into `item_enrichments.digest_teaser_kind` ∈ `('paid_paywall', 'feed_teaser') | NULL` so the Digest tab renders the exact accurate notice (`"Paid post: only the teaser is available"` when paid markers were seen vs `"Only a teaser is in the feed"` otherwise; `HD-04`, `HD-04-F1`).
   - Produces ordered entries with stable, collision-safe `entry_id`s, `section`, `headline`, `source_excerpt`, source-ordered exact editorial `links[]` (with case-insensitive tracking params & subscriber access tokens stripped, `HD-10`), optional `timestamp` + `timestamp_seconds`, and `sponsored` flag (including leading/trailing `*` sponsor markers missed in X-1), bounded to `<= 80` entries/item, `<= 8` links/entry, and `<= 128 KiB` serialized JSON.
3. **Batched Per-Entry LLM Gist & Relevance Tier (`FR-DIG-03`, `HD-02`, `HD-11`)**:
   - Inside `enrich_item` (keeping global LLM concurrency = `1` under `LOCK_LLM_SLOT`), `digest`/`podcast` items keep their unchanged item-level `tldr`/`takeaways`/`tags`/`depth_type`/`relevance_tier`/`relevance_rationale` AND run batched per-entry scoring (`12` non-sponsored entries/batch) using the global Interest Profile and per-feed curation instructions + active notes.
   - Strict ID-only trust boundary: the LLM sees only batch-local IDs (`E0`..`E11`), bare domain names, and nonce-fenced untrusted entry text; it never writes URLs; output validation enforces a strict 1-to-1 bijection on IDs (zero missing, zero extra) with bounded parse-retry, half-batch split fallback, and `Y-10` context-overflow recovery.
   - Persists entries in `item_enrichments.digest_entries JSONB` (`M-a`), carrying forward any existing per-entry `research_context` and podcast Dig Deeper `gist` from the **commit-time** current enrichment under `Item` `FOR UPDATE` (`HD-02`) so concurrent Dig Deeper results are never lost. Batch LLM telemetry is recorded in a dedicated `stage_metrics` row (`job_type = "enrich_digest_entries"`) so per-item model throughput stays comparable (`HD-11`).
4. **"Also in Your Feeds" Display-Only Coverage Matching & Two-Pass Refresh (`FR-DIG-06`, `HD-03`, `HD-07`, `Q-5`)**:
   - Two-signal display-only matcher run during `enrich_item` AND refreshed via a lightweight embedding-only **`refresh_digest_coverage`** job at **`+12 h`** and **`+48 h`** after digest enrichment (`Q-5`, recovering the ~35% of matches that arrive after the digest with zero chat LLM cost): (1) batched exact `canonical_url` match across entry links; (2) batched entry-length embedding similarity (`LLMAdapter.embed()`, `<= 32`/call) against `item_embeddings` of other `article` feeds via exact `pgvector` `LATERAL` scan, gated on per-model calibrated `app_settings.digest_coverage_model_thresholds` (default `0.88` for `nomic-embed-text*`, calibrated to `>= 85%` precision on a committed labeled corpus).
   - Stores only normalized keys `{item_id, feed_id, match_type, similarity}` in JSONB (`HD-07`), resolving fresh live `feed_title`/`item_title` (and filtering out unsubscribed feeds) at hydration time and on the client.
   - Never alters `clusters`, `items.cluster_id`, or `cluster_exclusions`; degrades gracefully to exact-URL matching if the embedding runtime is offline.
5. **Per-Entry On-Demand "Dig Deeper" & Podcast Article Grounding (`FR-DIG-05`, `FR-DIG-08`)**:
   - `POST /api/v1/items/{item_id}/entries/{entry_id}/research` queues entry-scoped `mini_research` (`dedupe_key = f"item:{item_id}:entry:{entry_id}"`) using **only** that entry's links in source order (enforcing universal `TR-01` noise rejection, `feed.research_policy`, global guardrails, `SafeHttpClient`, `512 MiB` PDF/HTML sandbox, 7-day cross-item cache, and `D9`/`Z-01` non-destructive upsert on `research_sources.entry_id`).
   - When `>= 1` `ok` source is fetched, chains an interactive `priority = 10` `enrich_digest_entry` job (inside `LOCK_LLM_SLOT`) that synthesizes `entry.research_context` — and for `podcast` feeds rewrites `entry.gist` grounded in the fetched linked article (`gist_source = "dig_deeper"`) — via an atomic `Item` `FOR UPDATE` read-modify-write on `item_enrichments.digest_entries` without re-scoring sibling entries.
   - Automatic item-level `mini_research` is skipped for `digest`/`podcast` feeds (`FR-DIG-05`: automatic entry research is out of scope).
6. **Feed Discovery on Subscribe (`FR-DIG-07`)**:
   - `POST /api/v1/feeds/discover` (plus optional `discover: bool = False` on `POST /api/v1/feeds` and `smartrss feeds discover` / `feeds add --discover`): fetches the site URL strictly via `SafeHttpClient`, extracts `<link rel="alternate">`, page & **footer** `<a>` feed links, and newsletter platform fingerprints (Substack, beehiiv `rss.beehiiv.com/feeds/<id>.xml`, Ghost, Buttondown, WordPress) inside the isolated `extract/runner.py` subprocess, and verifies up to `6` candidate feeds via `feedparser.parse(io.BytesIO(...))` within a `15 s` budget.
7. **Sync, FTS & Local-First Digest Tab UI (`FR-DIG-04`, `FR-DIG-06`, `FR-DIG-08`, `FR-STATE-04`)**:
   - Zero Dexie schema version bump; `digest_entries` sync inside `ItemEnrichmentDTO` (with per-entry `research_sources` batch-hydrated from `research_sources WHERE entry_id IS NOT NULL`), `enclosure_url`/`enclosure_type` sync on `SyncItemDTO`, and `content_kind`/`suggested_content_kind`/`content_kind_suggestion_dismissed` sync on `SyncFeedDTO`.
   - `items.search_vector` (`D7`) and offline MiniSearch (`localSearch.ts`) index non-sponsored digest entry headlines, gists, and `research_context`.
   - ReadingPane **Digest tab** (default view when entries exist): section-grouped cards, tier badge + configurable highlight threshold (`app_settings.digest_highlight_tier`, default `4`), `"Only highlighted"`, `"Hide stories already in my feeds"`, `"Show sponsored (K)"` (hidden by default), clickable podcast `▶ HH:MM:SS` audio `#t=` links, clickable `"Also in <Feed>"` item navigation (offline cache + online archive fallback), per-entry `"Dig Deeper"` + inline research context & source retry pills, ItemList story-count badge, FeedManager content kind / suggestion / discovery picker / reprocess controls, and Settings Digests card.

### 1.2 Explicitly Out of Scope (Non-Goals & Milestone `1i` Boundary)
- **Per-entry votes, read state, or stars**: Entries share the parent digest item's read/star/vote state (`FR-DIG-04`, owner Q2/Q3). Stable `entry_id`s preserve forward compatibility for a future child-table (`M-b`) upgrade without changing client DTO shape.
- **Automatic research of digest entries**: On-demand per-entry Dig Deeper only (`FR-DIG-05`, owner Q4).
- **Email/IMAP ingestion & HTML archive-page scraping**: Deferred unless an email-only newsletter justifies an ADR (`FR-DIG-07`, owner Q5).
- **Turning digest entries into synthetic `items` rows**: Explicitly rejected (`M-c` non-goal).
- **Podcast audio downloading & local transcription (`FR-DIG-09`)**: Reserved for milestone **`1i`** (noted only). `1h` stores `items.enclosure_url`/`enclosure_type`, preserves `timestamp`/`timestamp_seconds`, and defines the pluggable `DigestTextSource` hook so `1i` requires zero schema changes to `digest_entries`.

### 1.3 Key Design Decisions & Recorded Owner Decisions (2026-12-02)

| ID | Topic | Decision | Rationale |
| :--- | :--- | :--- | :--- |
| **`1h-D01`** | Entry storage (`M-a`) + entry research hydration (`HD-01`) | Store entries in `item_enrichments.digest_entries JSONB`; store per-entry fetched primary sources in `research_sources` with nullable `entry_id TEXT NULL` (all 13 query/write sites explicitly scoped by `entry_id`, `HD-01`) and batch-hydrate into `DigestEntryDTO.research_sources` at DTO projection time. | Honors owner Q2 (`M-a`), reuses 7-day cross-item cache & `D9`/`Z-01` non-destructive upsert automatically, avoids duplicating source metadata in JSONB, and surfaces failed/skipped Dig Deeper sources immediately without an LLM call. |
| **`1h-D02`** | Per-entry Dig Deeper LLM synthesis | Dedicated `enrich_digest_entry` job (`priority = 10`, `dedupe_key = f"item:{item_id}:entry:{entry_id}"`) inside `LOCK_LLM_SLOT`, patching only that `entry_id` under `Item` `FOR UPDATE`. | Takes 1 small call (~2–4 s) instead of re-scoring all 20–50 entries (20–55 s), allows parallel Dig Deeper clicks on distinct entries without queue collision, and maintains strict global LLM concurrency = `1`. |
| **`1h-D03`** | Digest LLM prompt versioning (`1h-Q1` — **Accepted 2026-12-02**) | Code-defined, versioned system prompt constants (`DIGEST_ENTRIES_PROMPT_VERSION = "1h-v1"`, `DIGEST_ENTRY_RESEARCH_PROMPT_VERSION = "1h-v1"`) that inject the user-editable global Interest Profile & per-feed curation instructions + active notes, rather than adding a 3rd editable `prompt_configs` row. | Matches `1e`'s `confirm_same_story` pattern, guarantees the ID-only trust boundary cannot be edited away, and keeps `H-01-F1`'s single effective chat model probe clean. |
| **`1h-D04`** | Automatic item-level `mini_research` on digests (`1h-Q2` — **Accepted 2026-12-02**) | `chain_research_or_enrich` skips automatic item-level `mini_research` for feeds with `content_kind IN ('digest', 'podcast')`. | Prevents `1f` from wasting fetches on 2 arbitrary arXiv links out of 17 sub-stories (`R4`) and aligns with `FR-DIG-05` ("automatic research of entries is out of scope"). `feed.research_policy` continues governing per-entry Dig Deeper. |
| **`1h-D05`** | Offline mutability of `content_kind` (`1h-Q3` — **Accepted 2026-12-02**, `HD-06`) | Support `content_kind` and `content_kind_suggestion_dismissed` in both online `PATCH /api/v1/feeds/{id}` and offline `FeedSetFieldMutation` (per-field LWW via `field_updated_at`, stamping side-effect `content_kind_suggestion_dismissed` with the triggering mutation's `effective_ts` per `HD-06`). | Simple scalar enum/boolean matching `status`, `category_id`, and `research_policy.fetch_pdfs`; allows accepting or dismissing a digest suggestion while detached on a laptop with strict multi-device commutativity. |
| **`1h-D06`** | Backward-compatible feed discovery on `POST /api/v1/feeds` | Dedicated `POST /api/v1/feeds/discover` endpoint + opt-in `discover: bool = False` on `POST /api/v1/feeds` (`--discover` on CLI); Frontend Add Feed auto-discovers bare site URLs and offers an explicit `"Discover Feed"` button. | Keeps `POST /api/v1/feeds` fast & deterministic for direct RSS URLs and existing tests, avoids network I/O on OPML import (`E3`), and provides a multi-candidate picker when a site exposes both newsletter and podcast feeds. |
| **`1h-D07`** | Page HTML retention & teaser/paywall detection (`Q-4` / `HD-04` / `HD-04-F1` — **Owner Decided 2026-12-02**) | Keep sanitized page HTML retention (`<= 256 KiB`) for `digest`/`podcast` feeds, split both `raw_summary` and `extracted_html` keeping whichever yields more editorial entries, detect feed-HTML truncation (final self-link `"Read more"`/`"Continue reading"`) AND raw-page paywall markers pre-sanitization (`items.page_paywall_detected` surviving `fallback_rss`), and classify `item_enrichments.digest_teaser_kind` (`'paid_paywall'` vs `'feed_teaser'`). | Public fetches showed paid LWiAI teasers are paywalled on the web page too and their feed HTML only ends in a self-link `"Read more"`, while page HTML still recovers section structure for TLDR-style link-only feeds; pre-sanitization page detection + feed-truncation detection guarantees teasers are always flagged accurately. |
| **`1h-D08`** | Two-pass post-enrichment coverage refresh (`Q-5` / `HD-03` — **Owner Decided 2026-12-02**) | Schedule lightweight embedding-only `refresh_digest_coverage` jobs at `+12 h` and `+48 h` after digest enrichment (`priority = 80`, zero chat LLM calls, ~100–200 ms/pass). | X-3 showed 35% (7/20) of reliable coverage matches arrive after their digest; two cheap embedding passes recover them with diff-gated sync events. |

---

## 2. Security Boundaries, Sandboxing & Size Caps (`S1`–`S6`, `NFR-SEC-02`, `NFR-SEC-03`)

Every new parsing, network, LLM, and UI surface introduced by `1h` strictly obeys [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md) and [`docs/review-checklist.md`](../review-checklist.md) `S1`–`S6`:

1. **Untrusted External Web HTML Parsed Strictly Inside Isolated Subprocess (`S1`, `S5`, `NFR-SEC-03`, `HD-05`)**:
   - **Pure critical module `smartrss/extract/html_ops.py` executed inside `extract/runner.py` (`HD-05`, `HD-04-F1`)**: The structural HTML allowlist sanitizer (`sanitize_digest_html_bytes`), the pre-sanitization raw-page paywall detector (`detect_page_paywall_markers`), and the discovery link extractor (`extract_discovery_links_bytes`) live in `smartrss/extract/html_ops.py`, which is imported and executed strictly inside the isolated `512 MiB` `extract/runner.py` subprocess at runtime AND directly unit-tested under the `>= 90%` `CRITICAL_MODULES` coverage gate (§10.1).
   - **Fetched digest page HTML (`extract_content`)**: `smartrss/extract/runner.py` (`mode="html"`, `keep_digest_html=True`) runs `html_ops.detect_page_paywall_markers(...)` on the raw fetched page **before** sanitization (so paywall CTAs inside `<form>` subtrees are inspected before `<form>` is dropped, `HD-04-F1`), then invokes `html_ops.sanitize_digest_html_bytes(...)` via `lxml.html.parse(io.BytesIO(html_bytes), HTMLParser(remove_comments=True, recover=True))` under `RLIMIT_AS = 512 MiB`, `RLIMIT_CPU = 15 s`, `RLIMIT_FSIZE = 0`, `NOFILE = 64`, `start_new_session=True`, and iterative DFS capped at `MAX_DOM_DEPTH = 128` (zero recursion, zero `iterancestors()`).
   - **Structural allowlist sanitizer (`html_ops.sanitize_digest_html_bytes`)**: Produces `sanitized_html` using pure `html.escape` serialization (zero new dependencies) keeping ONLY safe structural tags (`h1`–`h6`, `p`, `ul`, `ol`, `li`, `a`, `hr`, `blockquote`, `strong`, `em`, `b`, `i`, `br`, `div`, `section`, `article`, `span`), discarding non-editorial subtrees (`script`, `style`, `noscript`, `iframe`, `object`, `embed`, `svg`, `canvas`, `form`, `nav`, `header`, `footer`, `aside`, `template`), stripping **all** attributes except `<a href="...">` resolved via `urljoin(base_url, href)` and validated strictly to `http://` or `https://` with credentials/control chars rejected (`S4`). Stops cleanly at tag boundaries at **`MAX_EXTRACTED_HTML_BYTES = 262_144`** (256 KiB UTF-8).
   - **Stdout cap preservation (`S6`)**: When `keep_digest_html=True`, `runner.py` caps `text` at `500_000` UTF-8 bytes, `sanitized_html` at `262_144` UTF-8 bytes, and `links` at `131_072` UTF-8 bytes (`120` source-ordered links), guaranteeing the final JSON stdout stays strictly within `DEFAULT_MAX_STDOUT_BYTES = 1_048_576` (1 MiB) — even for multi-byte CJK/JSON-escaped text (`S6`).
   - **Fetched site HTML during feed discovery (`runner.py` `mode="discover_links"` → `html_ops.extract_discovery_links_bytes`)**: Raw HTML from `POST /api/v1/feeds/discover` is NEVER parsed with `lxml` in the API process; it runs through `extract_discovery_links_isolated(...)` in `extract/runner.py` (same `512 MiB` / `15 s` / `MAX_DOM_DEPTH = 128` sandbox, inspecting `<head>`, `<body>`, AND `<footer>`).
   - **In-process deterministic HTML splitting (`smartrss/domain/digest.py`)**: Uses a linear-time, stack-based, non-recursive Python stdlib `HTMLParser` (depth-capped at `MAX_DOM_DEPTH = 128`, input-capped at `MAX_DIGEST_HTML_PARSE_CHARS = 512 * 1024`, skipping `script`/`style`/`noscript`/`nav`/`header`/`footer`/`aside`), offloaded via `asyncio.to_thread(...)` (`L3`). Zero `lxml` calls on untrusted HTML in the parent worker or API process (`S1`/`S5`).
2. **Every Outbound Fetch Uses `SafeHttpClient` (`S2`, `NFR-SEC-02`)**:
   - Feed discovery (`smartrss/feeds/discovery.py`) routes the initial site fetch and every candidate feed probe through the shared `SafeHttpClient` (DNS resolution check + IP pinning on every hop, private/loopback/link-local/CGNAT/Docker ranges blocked, non-HTTP(S) schemes rejected).
   - Every candidate XML feed response in discovery is parsed strictly via `feedparser.parse(io.BytesIO(body_bytes), response_headers=...)` (`S1`). Extend the static guard test (`I-01`) to cover `smartrss/feeds/discovery.py` and `smartrss/domain/digest.py`.
   - Per-entry Dig Deeper reuses `mini_research.py` + `SafeHttpClient` + `extract_html_isolated` / `extract_pdf_isolated` with the exact `1f`/`1g` `512 MiB` worker memory budget formula (`compute_worst_case_container_memory_mib() <= 2,048 MiB`).
3. **LLM Trust Boundary & Prompt-Injection Isolation (`FR-DIG-03`, `NFR-SEC-03`)**:
   - **ID-only references**: Batched digest entry prompts pass batch-local positional IDs (`E0`..`E11`), section name (`<= 80` chars), headline (`<= 220` chars), source excerpt (`<= 320` chars), and bare link domains (`<= 120` chars) — **never raw URLs**.
   - **Randomized nonce fencing**: All untrusted entry text is escaped via `_escape_untrusted_text(...)` (neutralizing closing tags, control chars, and NUL bytes) and enclosed in `<untrusted_digest_entries_{nonce}>...</untrusted_digest_entries_{nonce}>` with an explicit `SECURITY RULE` safety suffix naming that exact tag.
   - **Per-entry Dig Deeper synthesis**: Fences the entry headline/excerpt in `<untrusted_entry_{nonce}>` and fetched primary source excerpts in `<untrusted_research_sources_{nonce}>` with the same `SECURITY RULE` suffix.
   - **Never accepts LLM-written URLs**: Entry links remain verbatim from deterministic extraction; `DigestEntryBatchOutput` schema contains only `{id, gist, tier, why}`.
4. **URL Validation & Case-Insensitive Subscriber Token Stripping (`S3`, `S4`, `FR-DIG-02`, `HD-10`)**:
   - Every stored digest entry link, discovered feed URL, `enclosure_url`, and `<a href>` in `extracted_html` is strictly `http://` or `https://` with embedded credentials (`user:pass@`), fragments, and control characters stripped (`S4`).
   - Strip tracking and newsletter subscriber/access-token query parameters on stored digest links (`sanitize_digest_link_url`), matching **all parameter names case-insensitively (`key.lower()`)** (matching `url_canon._is_tracking_param`, `HD-10`): all `TRACKING_PARAM_PREFIXES` (`utm_`, `mtm_`, `pk_`) and `TRACKING_PARAM_NAMES` from `url_canon.py`, PLUS explicit newsletter/token parameters: `triedredirect`, `accesstoken` (covering mixed-case `accessToken` as in Bloomberg/TLDR links), `access_token`, `auth_token`, `email_token`, `subscriber_token`, `jwt`, `_bhlid` (beehiiv click ID), `isfreemail` (`isFreemail`), and Substack's `r` when paired with `isfreemail` or `triedredirect` (`S3`).
   - Note: `enclosure_url` preserves non-tracking signed CDN query parameters required by podcast audio hosts (stripping only fragments and validating `http(s)` scheme/host/no-credentials/no-control-chars, `<= 2048` chars).
5. **Encoded & Serialized Size Caps (`S5`, `S6`)**:
   - `items.extracted_html`: `<= 262_144` UTF-8 bytes (server-only; never synced).
   - `items.extracted_links`: `<= 30` / `32 KiB` for `article` feeds (unchanged); `<= 120` / `131_072` UTF-8 bytes serialized JSON in source order for `digest`/`podcast` feeds.
   - `item_enrichments.digest_entries`: `<= 80` entries/item, `<= 8` links/entry, `<= 3` `also_in_feeds` matches/entry, and **`<= 131_072` UTF-8 bytes** (`128 KiB`) final serialized JSON (`json.dumps(..., separators=(",", ":"))`) enforced before DB write (`S6`).
   - Discovery limits: `MAX_DISCOVERY_HTML_BYTES = 2_000_000`, `MAX_DISCOVERY_FEED_BYTES = 2_000_000`, `MAX_DISCOVERY_PROBES = 6`, per-fetch timeout `8.0 s`, overall wall deadline `15.0 s`.
6. **Client Rendering Safety (`NFR-SEC-03`, `B4`)**:
   - All digest entry fields (`section`, `headline`, `source_excerpt`, `gist`, `relevance_rationale`, `research_context`, `also_in_feeds[].*`) render strictly as plain React text nodes (never `dangerouslySetInnerHTML`).
   - Every clickable link (`entry.links[].url`, podcast `enclosure_url#t=...`, `entry.research_sources[].source_url`) passes through `safeExternalHref(...)` (`http:` / `https:` only) with `target="_blank" rel="noopener noreferrer"`.

---

## 3. Database Schema, Reversible Migration `0009`, Sync Guards & Lock Hierarchy

### 3.1 Schema Additions (Zero New Durable Tables — `M-a`)

#### `feeds` Additions
| Column | Type | Default | Constraint | Synced? | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `content_kind` | `TEXT` | `'article'` | `NOT NULL CHECK (content_kind IN ('article', 'digest', 'podcast'))` | Yes | Owner-controlled feed mode (`FR-DIG-01`) |
| `suggested_content_kind` | `TEXT` | `NULL` | `CHECK (suggested_content_kind IS NULL OR suggested_content_kind IN ('digest', 'podcast'))` | Yes | Server suggestion when `content_kind = 'article'` and not dismissed (`FR-DIG-01`) |
| `content_kind_suggestion_dismissed` | `BOOLEAN` | `FALSE` | `NOT NULL` | Yes | Owner dismissed server suggestion; suppresses future suggestions unless reset |

#### `items` Additions
| Column | Type | Default | Constraint | Synced? | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `extracted_html` | `TEXT` | `NULL` | `CHECK (extracted_html IS NULL OR octet_length(extracted_html) <= 262144)` | **No** (server-only) | Sanitized, size-capped page HTML kept only for `digest`/`podcast` feeds when `extraction_status = 'ok'` (`FR-DIG-02`, owner §10.5-3) |
| `page_paywall_detected` | `BOOLEAN` | `FALSE` | `NOT NULL` | **No** (server-only) | Computed pre-sanitization on the raw fetched page inside the isolated subprocess (`html_ops.detect_page_paywall_markers`); **persisted even across short-extraction `fallback_rss` downgrades** so paid-post markers survive clearing `extracted_html` (`HD-04-F1`) |
| `enclosure_url` | `TEXT` | `NULL` | `CHECK (enclosure_url IS NULL OR char_length(enclosure_url) <= 2048)` | Yes | Validated `http(s)` podcast audio enclosure URL (`FR-DIG-08`) |
| `enclosure_type` | `TEXT` | `NULL` | `CHECK (enclosure_type IS NULL OR char_length(enclosure_type) <= 128)` | Yes | Audio MIME type (e.g. `audio/mpeg`, `FR-DIG-08`) |

#### `item_enrichments` Additions
| Column | Type | Default | Constraint | Synced? | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `digest_entries` | `JSONB` | `NULL` | `CHECK (digest_entries IS NULL OR (jsonb_typeof(digest_entries) = 'array' AND jsonb_array_length(digest_entries) <= 80))` | Yes (via `ItemEnrichmentDTO`) | Ordered digest/podcast sub-story array (`M-a`, `NULL` for `article` feeds; `[]` for 0-entry items on digest feeds) |
| `digest_teaser_kind` | `TEXT` | `NULL` | `CHECK (digest_teaser_kind IS NULL OR digest_teaser_kind IN ('paid_paywall', 'feed_teaser'))` | Yes (via `ItemEnrichmentDTO`) | `NULL` for full digests; `'paid_paywall'` when a paid/paywall marker was actually seen (raw page or feed); `'feed_teaser'` when the feed HTML ended in a truncation self-link without a paid marker (`HD-04`, `HD-04-F1`, `Q-4`, `D4`) |

#### `research_sources` Addition, Partial Unique Indexes & Scope Invariant (`HD-01`, `HD-09`)
| Column | Type | Default | Constraint | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `entry_id` | `TEXT` | `NULL` | `CHECK (entry_id IS NULL OR (char_length(entry_id) BETWEEN 1 AND 64))` | `NULL` for item-level `1f` research; `entry_id` (16-hex-char stable digest entry ID) for per-entry `1h` Dig Deeper (`FR-DIG-05`) |

Replace `uq_research_sources_item_canonical_url` `(item_id, canonical_source_url)` with two partial unique indexes so item-level research and entry-level research coexist cleanly and allow the same URL to be linked from two distinct entries (or item + entry) without conflict:
```sql
CREATE UNIQUE INDEX uq_research_sources_item_canonical_url_null
    ON research_sources (item_id, canonical_source_url)
    WHERE entry_id IS NULL;

CREATE UNIQUE INDEX uq_research_sources_item_entry_canonical_url
    ON research_sources (item_id, entry_id, canonical_source_url)
    WHERE entry_id IS NOT NULL;

CREATE INDEX ix_research_sources_item_entry
    ON research_sources (item_id, entry_id)
    WHERE entry_id IS NOT NULL;
```
The existing 7-day cache index **`ix_research_sources_canonical_ok`** (`0007`, `HD-09`) on `(canonical_source_url, content_fetched_at DESC) WHERE fetch_status = 'ok' AND content_fetched_at IS NOT NULL` automatically serves both item-level and entry-level research.

**`ResearchSource` Scope Invariant (`HD-01`, Checklist `D10`)**: *Every read and write of `research_sources` MUST explicitly state and enforce its `entry_id` scope — item-level (`entry_id IS NULL`), single entry (`entry_id = :eid`), or explicitly marked all-scope/partitioned — and the existing `1f` item-level upsert MUST pass `index_where=ResearchSource.entry_id.is_(None)`.* All 13 existing query/write sites in `backend/src/smartrss/` are audited below (guarded by a static AST/regex test in `1h-T08`):

| # | Site | Required `entry_id` Scope | Rationale |
| :--- | :--- | :--- | :--- |
| 1 | `worker/stages/mini_research.py:187` (`primary_satisfies_duplicate_research_policy`) | `ResearchSource.entry_id.is_(None)` | Digests never inherit; entry-level sources must never satisfy an article duplicate's policy. |
| 2 | `worker/stages/mini_research.py:304` (`chain_research_or_enrich` existing-ok check) | `ResearchSource.entry_id.is_(None)` | Item-level auto-research check only. |
| 3 | `worker/stages/mini_research.py:947` (`run_mini_research` fresh-own-sources check) | Mode-scoped: `entry_id.is_(None)` when `entry_id is None`, else `entry_id == entry_id` | Prevents an entry's source from skipping item-level fetch or another entry's fetch. |
| 4 | `worker/stages/mini_research.py:986` (`run_mini_research` 7-day cross-item cache) | All scopes (`# research_source_scope: all`) | Cross-item cache (`ix_research_sources_canonical_ok`) intentionally reuses any `ok` excerpt by `canonical_source_url`. |
| 5 | `worker/stages/mini_research.py:1235` (`run_mini_research` inherited-peer fanout) | `ResearchSource.entry_id.is_(None)` (and runs only when `entry_id is None`) | Digests never inherit; entry-level Dig Deeper never fans out to inherited peers. |
| 6 | `worker/stages/mini_research.py:1341` (`run_mini_research` `ON CONFLICT` upsert) | Mode-scoped: item-level passes `index_elements=[item_id, canonical_source_url], index_where=ResearchSource.entry_id.is_(None)`; entry-level passes `index_elements=[item_id, entry_id, canonical_source_url], index_where=ResearchSource.entry_id.is_not(None)` | Required by PostgreSQL 16 partial unique indexes (`HD-01`); both retain the `D9`/`Z-01` `WHERE EXCLUDED.fetch_status = 'ok' OR research_sources.fetch_status <> 'ok'` guard. |
| 7 | `worker/stages/enrich_item.py:606` (Step 2 item-level prompt & `research_sources_fingerprint`) | `ResearchSource.entry_id.is_(None)` | Prevents entry-level Dig Deeper rows from leaking into item-level prompts or invalidating `EnrichInputFingerprint` (`HD-01`, `HD-02`). |
| 8 | `worker/stages/enrich_item.py:1440` (Step 4 commit-time `research_sources_fingerprint`) | `ResearchSource.entry_id.is_(None)` | Matches Step 2; concurrent entry Dig Deeper never invalidates a full digest enrichment (`HD-02`). |
| 9 | `sync/service.py:214` (`_fetch_own_research_sources_chunked`) | Partitioned (`# research_source_scope: partitioned`): `entry_id IS NULL` → `SyncItemDTO.research_sources`; `entry_id IS NOT NULL` → `DigestEntryDTO.research_sources` | Keeps item-level and entry-level source lists cleanly separated across `bootstrap`, `pull`, `search`, `clusters`, and `sync-view`. |
| 10 | `api/routes/items.py:146` (`_fetch_research_source_details`) | `ResearchSource.entry_id.is_(None)` by default; `ResearchSource.entry_id == entry_id` when optional `?entry_id=` query param is passed | Item-level route returns item-level sources only unless an entry is explicitly requested. |
| 11 | `api/routes/feeds.py:650` (`POST /feeds/{id}/research-recent`) | `ResearchSource.entry_id.is_(None)` | Checks whether an item already has item-level `ok` sources. |
| 12 | `feedback/service.py:1090` (`export_eval_dataset`) | `ResearchSource.entry_id.is_(None)` | Offline item-level relevance eval reproduces item-level enrichment inputs only. |
| 13 | `search/fts.py:220`, `:245`, `:265` (`load_research_source_titles_batch`) | `:220` own titles: all scopes (`# research_source_scope: all`) so FTS indexes both item & entry source titles; `:245` & `:265` inherited-peer fallback: `ResearchSource.entry_id.is_(None)` | Inherited peers are articles; own FTS indexes all fetched primary source titles. |

#### `app_settings` Additions
| Column | Type | Default | Constraint | Synced? | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `digest_highlight_tier` | `SMALLINT` | `4` | `NOT NULL CHECK (digest_highlight_tier BETWEEN 1 AND 5)` | Yes | Default highlight threshold in Digest tab (`FR-DIG-04`, owner §10.5-1) |
| `digest_coverage_model_thresholds` | `JSONB` | `'{}'::jsonb` | `NOT NULL CHECK (jsonb_typeof(digest_coverage_model_thresholds) = 'object')` | Yes | Per-embedding-model threshold overrides for "Also in your feeds" (`FR-DIG-06`) |

### 3.2 Reversible Migration `0009_milestone_1h_digests.py` (`D1`/`D5`)
- `revision = "0009_milestone_1h_digests"`, `down_revision = "0008_milestone_1g_feedback"`.
- `upgrade()`:
  1. Adds `content_kind`, `suggested_content_kind`, `content_kind_suggestion_dismissed` + `CHECK` constraints to `feeds`.
  2. Adds `extracted_html`, `page_paywall_detected`, `enclosure_url`, `enclosure_type` + `CHECK` constraints to `items`.
  3. Adds `digest_entries` + `CHECK` constraint and `digest_teaser_kind` (`TEXT NULL CHECK (... IN ('paid_paywall', 'feed_teaser'))`) to `item_enrichments`.
  4. Adds `entry_id` + `CHECK` constraint to `research_sources`, drops `uq_research_sources_item_canonical_url`, and creates `uq_research_sources_item_canonical_url_null`, `uq_research_sources_item_entry_canonical_url`, and `ix_research_sources_item_entry`.
  5. Adds `digest_highlight_tier` and `digest_coverage_model_thresholds` + `CHECK` constraints to `app_settings`.
  6. If `app_settings` row `1` exists, acquires `sync_state` (`id = 1`), advances `current_seq` by `1`, and inserts `('app_settings', APP_SETTINGS_ENTITY_ID, 'upsert')` into `sync_changes` so upgraded clients receive the new defaults automatically on their next `sync/pull`.
- `downgrade()`:
  1. Drops `digest_coverage_model_thresholds` and `digest_highlight_tier` from `app_settings`.
  2. Deletes any `research_sources WHERE entry_id IS NOT NULL`, drops the 3 new partial indexes and `entry_id` column, and recreates `uq_research_sources_item_canonical_url (item_id, canonical_source_url)`.
  3. Drops `digest_teaser_kind` and `digest_entries` from `item_enrichments`.
  4. Drops `enclosure_type`, `enclosure_url`, `page_paywall_detected`, `extracted_html` from `items`.
  5. Drops `content_kind_suggestion_dismissed`, `suggested_content_kind`, `content_kind` from `feeds`.
- Verified via full `upgrade → downgrade → upgrade` roundtrip on real PostgreSQL (`1h-T01`).

### 3.3 `SyncLogWriter` Guards & Restore Drill (`D2`, `T9`)
- **`FEED_SYNCED_COLUMNS`**: add `"content_kind"`, `"suggested_content_kind"`, `"content_kind_suggestion_dismissed"`.
- **`ITEM_SYNCED_COLUMNS`**: add `"enclosure_url"`, `"enclosure_type"`. *(Do **NOT** add `"extracted_html"` or `"page_paywall_detected"` — both are strictly server-only; writing them alone never requires a sync event, while `extract_content` already emits `item` `upsert` on `extraction_status` / `extracted_text` updates.)*
- **`APP_SETTINGS_SYNCED_COLUMNS`**: add `"digest_highlight_tier"`, `"digest_coverage_model_thresholds"`.
- **`ItemEnrichment` & `ResearchSource`**: already in `SYNCED_TABLES`; every write to `ItemEnrichment.digest_entries` (in `enrich_item` or `enrich_digest_entry`) and every write to `ResearchSource` with `entry_id IS NOT NULL` (in `mini_research`) MUST emit `SyncEvent("item", item_id, "upsert")` in the same transaction (`D2`).
- **`scripts/restore-drill.sh` (`T9`)**: All modified durable tables (`feeds`, `items`, `item_enrichments`, `research_sources`) are already in `DRILL_TABLES`. Extend the restore-drill integration test (`1h-T14`) to assert that `feeds.content_kind`, `items.enclosure_url`, `item_enrichments.digest_entries`, and `research_sources.entry_id` survive backup/restore intact.

### 3.4 Global 9-Level Lock Hierarchy (`C10`)
Milestone `1h` preserves the exact existing 9-level hierarchy without introducing any new lock level:
```text
categories (id ASC)
  → feeds (id ASC)
    → items (id ASC)
      → research_sources (item_id ASC, COALESCE(entry_id, '') ASC, canonical_source_url ASC)
        → clusters (id ASC)
          → feedback_events
            → jobs
              → app_settings (id = 1)
                → sync_state (id = 1)
```
**Stage adherence**:
- `extract_content` (digest/podcast mode): `items (UPDATE)` → `jobs (enqueue cluster_item)` → `sync_state`.
- `poll_feed` (suggestion update): already holds `feeds (FOR UPDATE)` before inserting `items` and `jobs`, then `sync_state`.
- `mini_research` (entry mode): `items (FOR UPDATE)` → `research_sources (sorted upsert)` → `jobs (enqueue enrich_digest_entry)` → `sync_state`.
- `enrich_digest_entry`: `items (FOR UPDATE)` → `item_enrichments (UPDATE digest_entries)` → `items.search_vector` → `jobs (fenced complete)` → `sync_state`.
- `refresh_digest_coverage`: `items (FOR UPDATE)` → `item_enrichments (diff-gated UPDATE digest_entries)` → `jobs (fenced complete)` → `sync_state` (only if `also_in_feeds` changed).
- `POST /api/v1/feeds/{id}/reprocess-digest`: `feeds (FOR UPDATE)` → `items (SELECT recent)` → `jobs (enqueue extract_content / enrich_item)` → commit (zero `sync_state` lock).

---

## 4. Content Kind, Suggestions & Deterministic Entry Extraction (`FR-DIG-01`, `FR-DIG-02`, `FR-DIG-08`)

### 4.1 `content_kind` & Deterministic Server Suggestions (`FR-DIG-01`)
New pure module `backend/src/smartrss/domain/digest.py`:
- `ContentKind = Literal["article", "digest", "podcast"]`
- `CONTENT_KIND_RANK: dict[str, int] = {"article": 1, "digest": 2, "podcast": 3}` (used for deterministic LWW tie-breaking in `sync_merge.py` when two offline devices set `content_kind` at the identical effective timestamp).
- **Suggestion evaluator `suggest_feed_content_kind(recent_items: Sequence[FeedSuggestionSample]) -> Literal["digest", "podcast"] | None`**:
  - Evaluated ONLY when `feed.content_kind == "article"`, `feed.content_kind_suggestion_dismissed is False`, and `feed.status == "active"`.
  - Examines up to the `5` newest non-expired items of the feed (using `raw_summary`, `enclosure_url`, `enclosure_type`, and `extracted_links`), executed off the event loop via `asyncio.to_thread(...)` (`L3`) after `poll_feed` inserts new items (and after `extract_content` completes on an article feed whose `raw_summary` was empty, catching link-only digests like TLDR!).
  - **Podcast threshold**:
    - An item is a *podcast show-notes sample* if `(has_audio_enclosure and timestamp_entry_count >= 3)` OR `(timestamp_entry_count >= 5 and editorial_link_count >= 5)`.
    - Suggest `'podcast'` when `>= 2` of the last 5 items match (or `>= 1` when the feed has only 1–2 items total and that item has BOTH an audio enclosure AND `>= 5` timestamped entries).
  - **Digest threshold**:
    - An item is a *digest sample* if deterministic splitting yields `>= 6` non-sponsored editorial entries AND `>= 10` editorial links across `>= 4` distinct non-boilerplate external domains.
    - Suggest `'digest'` when `>= 2` of the last 5 items match.
  - **Diff-gated persistence (`D2`, `C1`)**:
    - Re-checks `Feed` `FOR UPDATE` (`content_kind == 'article' and not content_kind_suggestion_dismissed`).
    - Updates `feed.suggested_content_kind` and emits `SyncEvent("feed", feed.id, "upsert")` **only** when the value changes (`None → 'digest'`, `None → 'podcast'`, or `'digest' → 'podcast'`).
    - Never auto-mutates `feed.content_kind`.
    - **Ownership & LWW stamping (`HD-06`)**: `suggested_content_kind` is strictly **server-owned** (never mutated as an LWW field by clients; clients only suppress the suggestion UI when overlaid `content_kind !== "article"` or overlaid `content_kind_suggestion_dismissed === true`). Whenever `content_kind` transitions to `'digest'`/`'podcast'` or `content_kind_suggestion_dismissed` becomes `True`, the server clears `suggested_content_kind = None`. When the owner reverts `content_kind` from `'digest'`/`'podcast'` back to `'article'`, the server applies `content_kind_suggestion_dismissed = True` through the **exact same LWW rule** stamped with the triggering mutation's `effective_ts` (online: `compute_online_lww_timestamp(db_now, max(stored_kind_ts, stored_dismiss_ts))`; offline `sync/push`: `merge_feed_field(..., "content_kind_suggestion_dismissed", True, effective_ts)`), ensuring strict multi-device commutativity (`HD-06`).

### 4.2 Podcast Audio Enclosure Extraction in `poll_feed.py` (`FR-DIG-08`)
Extend `ParsedEntry` and `_parse_feed_bytes(...)` in `backend/src/smartrss/worker/stages/poll_feed.py`:
- Helper `_extract_audio_enclosure(entry: Any) -> tuple[str | None, str | None]`:
  - Inspects `entry.get("enclosures") or []` plus `[l for l in (entry.get("links") or []) if l.get("rel") == "enclosure"]`.
  - Accepts the first enclosure whose normalized MIME type starts with `"audio/"` OR whose URL path ends with an audio extension (`.mp3`, `.m4a`, `.aac`, `.ogg`, `.opus`, `.wav`, `.flac`) when `type` is missing or `application/octet-stream`.
  - Validates the URL strictly via `sanitize_enclosure_url(href)` (`http://` or `https://` only, valid hostname, rejects embedded credentials and ASCII control chars, strips `#fragment`, max `2048` chars; preserves CDN query tokens so signed podcast MP3 URLs keep working, `S4`).
  - Returns `(enclosure_url, enclosure_type[:128] or None)`.
- Persists `enclosure_url` and `enclosure_type` on initial insert AND backfills/updates them when a feed update changes `entry_hash` or adds an enclosure to an existing item (emitting `item` `upsert` diff-gated, `D2`).
- Note: `INSERT_CHUNK_SIZE = 500` stays well within PostgreSQL's 65,535 bind-parameter cap (`500 × 26 = 13,000`, `D1`).

### 4.3 `extract_content.py` & `extract/runner.py` Digest/Podcast Extensions (`FR-DIG-02`, `Y-05`)
When `extract_content` runs for an item whose parent feed has `feed.content_kind in ("digest", "podcast")`:
1. Calls `extract_html_isolated(..., extract_links=True, max_links=120, max_links_bytes=131_072, preserve_link_order=True, keep_digest_html=True, max_digest_html_bytes=262_144, max_chars=500_000)`:
   - `extract/runner.py` invokes `html_ops.detect_page_paywall_markers(...)` on the **raw** fetched page (before allowlist sanitization drops `<form>` CTAs, excluding `<nav>`/`<header>`/`<footer>` chrome so a generic navbar `"Upgrade to paid"` button never false-positives on free issues, `HD-04-F1`), returning `ExtractionResult.page_paywall_detected: bool`.
   - `extract/runner.py` harvests up to `120` unique outbound `http(s)` links **in exact document order** (skipping `_link_priority_key`'s arXiv-first sort when `preserve_link_order=True`, `FR-DIG-02`), bounded at `131_072` UTF-8 serialized bytes (`S6`).
   - `extract/runner.py` also generates `sanitized_html` (`<= 262_144` UTF-8 bytes) via `html_ops.sanitize_digest_html_bytes(...)` over `<article>` / `<main>` / `[role="main"]` / `<body>`.
2. **Short-extraction fallback preserving `page_paywall_detected` (Investigation Quick Win #5, `Y-05` sibling, `HD-04-F1`)**:
   - Before accepting `extraction_status = "ok"`, for `digest`/`podcast` feeds, compute `raw_plain_len = len(strip_html_to_plain_text(row.raw_summary))`. If `raw_plain_len >= 1_000` and `len(extracted_text) < int(raw_plain_len * 0.30)` (e.g., LWiAI #346 where page extraction kept only 365 chars of a 3,163-char newsletter), downgrade cleanly to `extraction_status = "fallback_rss"` with `extracted_text = None`, `extracted_html = None`, `extracted_links = []`, **while persisting `items.page_paywall_detected = result.page_paywall_detected`** so paid-post markers from the raw page survive the downgrade (`HD-04-F1`)!
3. **`Y-05` Boilerplate Downgrade Parity (`E4`)**:
   - In `_downgrade_boilerplate_holders(...)` (and when `fetch_full_text = False`): clear `extracted_html = None` and `page_paywall_detected = False` alongside `extracted_text = None` and `extracted_links = []`.
4. **`force_enrich` payload support (`reprocess-digest` on `read` items, `GD-15` parity)**: When `extract_content` is enqueued with `payload={"force_enrich": True}` (used by `POST /api/v1/feeds/{id}/reprocess-digest` for already-`read` items missing `extracted_html`), `_set_extraction_status` chains `enrich_item` at `priority = 30`, `payload={"is_backfill": False, "force": True}` even when `item.state == "read"`.
5. For `article` feeds (`content_kind == "article"`): behavior is **100% unchanged** (`max_links=30`, `32 KiB`, arXiv-first, `keep_digest_html=False`, `extracted_html = None`, `page_paywall_detected = False`).

### 4.4 Pluggable `DigestTextSource` Pipeline (`FR-DIG-02`, `FR-DIG-08`, `1i` Hook)
In `backend/src/smartrss/domain/digest.py`:
```python
TextSourceKind = Literal["feed_html", "page_html", "captured_links", "transcript"]
GistSourceKind = Literal["llm_batch", "dig_deeper", "transcript"]

@dataclass(frozen=True, slots=True)
class DigestSourceContext:
    item_url: str
    content_kind: Literal["digest", "podcast"]
    raw_summary: str | None
    extracted_html: str | None          # Only populated when extraction_status == 'ok' (Y-05)
    extracted_links: Sequence[Mapping[str, str]]  # Only populated when extraction_status == 'ok'
    page_paywall_detected: bool = False # Computed pre-sanitization in subprocess; survives fallback_rss (HD-04-F1)
    enclosure_url: str | None = None    # Available for future 1i TranscriptDigestSource

class DigestTextSource(Protocol):
    source_name: TextSourceKind
    def extract_entries(self, ctx: DigestSourceContext) -> list[DigestEntryDraft]: ...
    def enrich_entry_text(
        self,
        entries: list[DigestEntryDraft],
        ctx: DigestSourceContext,
    ) -> list[DigestEntryDraft]: ...
```
- **1h built-in sources**:
  1. `FeedHtmlDigestSource` (`source_name = "feed_html"`): splits `ctx.raw_summary`.
  2. `PageHtmlDigestSource` (`source_name = "page_html"`): splits `ctx.extracted_html` (strictly gated on `extraction_status == "ok"`, `E4`).
  3. `CapturedLinksDigestSource` (`source_name = "captured_links"`): converts `ctx.extracted_links` (each editorial link with `len(anchor_text) >= 25` chars) into entries (TLDR-style link-only digests).
- **1h 3-tier cascade (`extract_digest_entries(ctx, extra_sources=())`, `HD-04`, `Q-4`)**:
  1. Run `FeedHtmlDigestSource` when `ctx.raw_summary` is non-empty, producing `feed_entries` (and `feed_editorial_count`).
  2. Whenever `ctx.extracted_html` is present (strictly gated on `extraction_status == "ok"`), **always** run `PageHtmlDigestSource` as well (each pure-Python pass takes `< 5 ms`, eliminating any fragile length/count threshold, `HD-04`), producing `page_entries` (and `page_editorial_count`).
  3. Keep `page_entries` if `page_editorial_count > feed_editorial_count`; otherwise keep `feed_entries` (ties go to `FeedHtmlDigestSource`).
  4. If both HTML sources yield `0` entries AND `ctx.extracted_links` is non-empty, fall back to `CapturedLinksDigestSource`.
  5. **Feed truncation & paywall teaser classification (`classify_digest_teaser`, `HD-04`, `HD-04-F1`)**:
     - **Invariant**: *a digest item whose feed HTML is a truncated teaser is flagged, whether or not the page fetch succeeded.*
     - **Feed-HTML truncation check (`detect_feed_teaser_truncation(raw_summary, item_canonical_url)`)**: parses the feed HTML blocks and returns `True` when the **final non-empty block** contains a link whose canonicalized URL matches `item_canonical_url` with anchor text matching `^(read more|continue reading|read the full (post|story|issue|article)|view full post)\b` (case-insensitive, stripped of trailing punctuation/`…`/`→`) — matching all 6 of 6 real LWiAI teaser issues (#341–#346) and 0 of 14 full-content issues, even when `fetch_full_text = False` or the page fetch fails.
     - **Explicit paid-marker check**: `paid_marker_seen = ctx.page_paywall_detected or has_explicit_feed_paywall_marker(ctx.raw_summary)`, where `ctx.page_paywall_detected` was computed on the **raw** fetched page inside the subprocess *before* allowlist sanitization (so `<form>` CTAs like `"Continue reading this post for free"` / `"Claim my free post"` and `"∙ Paid"` bylines are detected and survive `fallback_rss` downgrades, while `<nav>`/`<header>`/`<footer>` chrome is excluded so free-issue `"Upgrade to paid"` navbar buttons never false-positive).
     - **Classification (`digest_teaser_kind: Literal["paid_paywall", "feed_teaser"] | None`)**:
       - If `chosen_source == "page_html"` and `page_editorial_count > feed_editorial_count` and `not paid_marker_seen` → `None` (the fetched page recovered the full digest).
       - Else if `paid_marker_seen` and (`feed_truncated` or `chosen_editorial_count <= 4`) → **`"paid_paywall"`**.
       - Else if `feed_truncated` → **`"feed_teaser"`** (notice worded `"Only a teaser is in the feed"` because no paid marker was actually seen).
       - Else → **`None`**.
     - Returns `DigestExtractionResult(entries=..., teaser_kind=...)` persisted as `item_enrichments.digest_teaser_kind`.
  6. Pass the resulting `entries` sequentially through `src.enrich_entry_text(entries, ctx)` for any registered `extra_sources` (empty tuple in `1h`; milestone `1i`'s `TranscriptDigestSource` plugs in right here, matching `timestamp_seconds` windows and setting `text_source = "transcript"` without changing a single column or DTO field!).

### 4.5 Deterministic HTML Block Walker & Sponsor/Boilerplate Rules (`FR-DIG-02`, X-1 Improvements)
Built on experiment X-1 (`98%` accuracy, every item within `±1` of hand count across Substack newsletters, Substack podcast show notes, beehiiv, and TLDR) with every X-1 gap resolved:
1. **Linear-time depth-capped `HTMLParser` (`_parse_html_blocks`)**:
   - Caps input at `MAX_DIGEST_HTML_PARSE_CHARS = 512 * 1024` and DOM nesting at `MAX_DOM_DEPTH = 128` (`S5`).
   - Skips `script`, `style`, `noscript`, `iframe`, `svg`, `nav`, `header`, `footer`, `aside` subtrees.
   - Emits ordered `Block(tag, text, links, lead_link, timestamp, timestamp_seconds, has_leading_asterisk)` for `h1`–`h6`, `p` (ignoring `<p>` nested inside `<li>`), leaf `<li>` (splitting wrapper category `<li>` that contains nested `<ul>`/`<ol>` into a `label` block with its own label text), and `<hr>`.
   - Parses timestamps matching `^\(?(\d{1,2}:\d{2}(?::\d{2})?)\)?\s*` (supporting both `(00:44:34)` and `(12:34)` formats) into normalized `timestamp` + integer `timestamp_seconds`.
   - Promotes short unlinked `<li>` (`<= 60` chars, no links, no timestamp) to `label` when any of the next 3 blocks has a timestamp (podcast category labels).
2. **Block-to-entry state machine (`split_blocks_to_entries`)**:
   - Recognizes all 5 generic digest layouts (zero fragile per-publisher CSS selectors required):
     1. **Story heading + `"Sources:"` list or narrative body (`>= 180` chars)**: collects subsequent body/sub-list editorial links and takes first narrative paragraph (`>= 60` chars) as `source_excerpt`.
     2. **Timestamped podcast segments**: skips non-story housekeeping timestamps (`intro`, `news preview`, `sponsors`, `ad break`, `response to listener`, `outro`, `conclusion`); uses primary link anchor when informative or cleaned body text as headline, preserving `timestamp` & `timestamp_seconds`.
     3. **Paragraphs leading with a link (`lead-paragraph`)** + trailing sub-bullets attaching links to the open entry.
     4. **Linked list items (`list-item`)** under a section heading.
     5. **Captured links fallback (`CapturedLinksDigestSource`)** when no HTML structure exists.
   - **Weak-headline improvement (from X-1 §10.1)**:
     - For `lead-paragraph` and `list-item`, use `anchor` as `headline` ONLY when `len(anchor) >= 20` AND either the text immediately after `anchor` begins with a headline delimiter (`:`, `—`, `–`, `-`, `|`, `(`) OR `len(anchor) >= 0.65 * len(first_sentence)`. Otherwise use `_first_sentence(block.text)` as `headline` and the remaining text as `source_excerpt` (fixing short partial-phrase anchors like `"Authorities in Belgium's Wallonia region"`).
   - **Sponsor detection (fixing X-1's `*` miss)**:
     - Block-level sponsor state machine (`SPONSOR_MARKER_RE`: `sponsored by`, `from our partners`, `(a) thank(s| you) to our (current) sponsors`, `together with`, `presented by`, `brought to you by`, `partner spotlight`, `in partnership with`), reset on `<hr>` or next non-sponsor heading/section.
     - Inline sponsor markers (`SPONSOR_INLINE_RE`: `(sponsor)`, `(sponsored)`, `(partner)`, `[sponsored]`, `[ad]`, `— sponsor`).
     - **Leading/trailing asterisk sponsor marker (X-1 fix)**: Flag a `list-item` or `lead-paragraph` as `sponsored = True` when its raw text starts with a literal `*` (`^\*\s*\S`) or its lead anchor ends with `*` (`anchor.endswith("*")`), AND/OR when any of the entry's raw pre-stripped link URLs carries sponsor UTM values (`utm_medium` / `utm_content` / `utm_campaign` containing `sponsor` or `partner`).
   - **Boilerplate & publisher self-link filtering**:
     - Drops links to the publisher's own site using `_effective_site_key(host)`: compares the full hostname for multi-tenant publishing hosts (`substack.com`, `beehiiv.com`, `medium.com`, `github.io`, `wordpress.com`, `blogspot.com`, `ghost.io`, `buttondown.email`) so links to *other* publications on the same platform are preserved, and compares the registrable root domain (preserving common two-part public suffixes such as `.co.uk`, `.com.au`, `.org.uk`) otherwise (`HD-08`).
     - Drops social/newsletter boilerplate hosts (`substack.com` apex, `beehiiv.com` apex, `typeform.com`, `twitter.com`, `x.com`, `facebook.com`, `linkedin.com`, `instagram.com`, `spotify.com`, `podcasts.apple.com`, `link.chtbl.com`) and boilerplate CTA anchors (`unsubscribe`, `update your preferences`, `view in browser`, `advertise`, `fill out the poll`, `share this`, `subscribe now`, `read online`).
   - **Link sanitization & deduplication**:
     - Deduplicates links within an entry by `canonical_url` while **preserving exact source order**, strips tracking & subscriber access-token parameters case-insensitively (`key.lower()`, §2 #4, `HD-10`), and caps at `MAX_DIGEST_LINKS_PER_ENTRY = 8`.
3. **Stable, Collision-Safe `entry_id` Derivation (`FR-DIG-02`, `FR-DIG-08`)**:
   - Base basis:
     - If entry has `>= 1` editorial links: `"\n".join([norm_section, *sorted({l.canonical_url for l in entry.links})])`.
     - Else (linkless story heading): `f"{norm_section}\n{norm_headline}"`.
   - If multiple entries in the same digest share the exact same base basis (e.g., two segments citing the same URL), append `f"\n#{occurrence}"` (`occurrence = 2, 3, ...`) so every entry in the digest has a strictly unique 16-hex-char `sha256(basis)[:16]` `entry_id`.
   - Because `entry_id` depends only on deterministic extraction inputs (never LLM output), it stays invariant across re-enrichment, prompt/profile updates, and future `1i` transcript enrichment.
4. **Caps & Final Serialized Bound (`FR-DIG-02`, `S6`)**:
   - Cap entry list at `MAX_DIGEST_ENTRIES_PER_ITEM = 80` (preferring editorial entries over trailing sponsor entries if an issue exceeds 80).
   - Enforce `bound_digest_entries_serialized(entries, max_bytes=131_072)` before writing to PostgreSQL (progressively trimming `source_excerpt` / trailing entries if serialized UTF-8 JSON would ever exceed `128 KiB`).

### 4.6 Canonical `item_enrichments.digest_entries` Element Schema (`M-a`)
Each element in `item_enrichments.digest_entries` (and `DigestEntryDTO` on the wire) has the exact shape:
```json
{
  "entry_id": "a1b2c3d4e5f67890",
  "ordinal": 0,
  "section": "Research & Advancements",
  "headline": "DeepSeek-V4.1-Flash: Pushing the Limits of KV Cache Compression",
  "source_excerpt": "New attention compression cuts KV cache memory by 4x at 128K context...",
  "gist": "DeepSeek-V4.1-Flash reduces long-context KV cache memory 4x using low-rank projection.",
  "relevance_tier": 5,
  "relevance_rationale": "Directly matches local LLM inference & MoE efficiency interests.",
  "links": [
    {
      "url": "https://arxiv.org/abs/2611.12345",
      "canonical_url": "https://arxiv.org/abs/2611.12345",
      "domain": "arxiv.org",
      "anchor": "arXiv paper"
    }
  ],
  "timestamp": "00:44:34",
  "timestamp_seconds": 2674,
  "sponsored": false,
  "text_source": "feed_html",
  "gist_source": "llm_batch",
  "research_context": null,
  "also_in_feeds": [
    {
      "item_id": "11111111-2222-3333-4444-555555555555",
      "feed_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
      "match_type": "embedding",
      "similarity": 0.91
    }
  ]
}
```
*(Notes: `research_sources: list[ResearchSourceDTO]` is NOT duplicated in JSONB; it is hydrated onto each `DigestEntryDTO` from `research_sources WHERE entry_id IS NOT NULL` in `sync/service.py` and `search/fts.py`, keeping `D9`/`Z-01` authoritative. Likewise, `also_in_feeds[]` stores ONLY normalized keys `{item_id, feed_id, match_type, similarity}` in JSONB (`HD-07`): live `feed_title` and `item_title` are batch-hydrated on the wire `DigestCoverageMatchDTO` — automatically omitting matches from unsubscribed feeds — and resolved live from Dexie on the client so feed renames and unsubscribes never leave stale pills.)*

---

## 5. Batched Per-Entry LLM Scoring & "Also in Your Feeds" Coverage (`FR-DIG-03`, `FR-DIG-06`)

### 5.1 `enrich_item` Flow for `digest` & `podcast` Feeds
`enrich_item` executes strictly inside the single-concurrency `LOCK_LLM_SLOT` (`NFR-LLM-01`), preserving all `1d`–`1g` invariants (`C1`, `C3`, `C10`, `L7`–`L10`, `E5`):

1. **Pre-LLM routing & inheritance guards (`1h-D04`, `1e` `Q-2`, `1g` `Q-2`)**:
   - `chain_research_or_enrich` in `mini_research.py` checks `feed.content_kind`: if `content_kind in ("digest", "podcast")`, it **never** auto-enqueues item-level `mini_research`, routing directly to `enrich_item`.
   - `_find_inheritance_primary` in `enrich_item.py` skips lazy exact-URL inheritance whenever `feed.content_kind != "article"` (digests/podcasts always run their own item + entry pipeline).
2. **`EnrichInputFingerprint` extension (`C1`, `W-02`, `HD-04-F1`)**:
   - Add `feed_content_kind: str`, `extracted_html_hash: str | None` (`sha256(extracted_html)` when `extraction_status == "ok"` else `None`), and `page_paywall_detected: bool` to `EnrichInputFingerprint`.
   - If the owner toggles `feed.content_kind` or `extract_content` refreshes `extracted_html` / `page_paywall_detected` mid-enrichment, Step 4 detects the mismatch under `Item` `FOR UPDATE` and re-enqueues cleanly.
3. **Item-level enrichment (unchanged, `FR-DIG-03`)**:
   - Runs the exact existing `LLMAdapter.enrich(...)` call with `Y-10` overflow recovery, producing the digest's overall `tldr`, `takeaways`, `tags`, `depth_type`, `relevance_tier`, and `relevance_rationale` (including active feed instructions and calibration examples).
4. **Deterministic entry extraction (off event loop, `L3`)**:
   - Calls `await asyncio.to_thread(extract_digest_entries, DigestSourceContext(...))`.
   - If `len(drafts) == 0` (e.g., a livestream announcement in a digest feed): sets `digest_entries = []`, skips Steps 5–6, and commits normally.
5. **Batched per-entry LLM scoring (`FR-DIG-03`, X-2 validated)**:
   - Separates `editorial_drafts` (`sponsored == False`) from `sponsored_drafts` (`sponsored == True`). Sponsored entries are never sent to the LLM (`gist = None`, `relevance_tier = None`, `relevance_rationale = None`, `gist_source = None`).
   - *(Per-entry `research_context` and podcast Dig Deeper `gist` carry-forward is performed **strictly at Step 7 commit time** under `Item` `FOR UPDATE` — NEVER from Step 2's pre-LLM read — so a concurrent `enrich_digest_entry` commit during the 20–55 s LLM calls can never be lost, `HD-02`.)*
   - Chunks `editorial_drafts` into batches of **`DIGEST_LLM_BATCH_SIZE = 12`** (`<= 7` calls even at the 80-entry cap; typical 17–24 entry digest = 2 calls, ~20–35 s).
   - **Prompt construction (`build_digest_entries_prompt` in `smartrss/llm/prompts.py`)**:
     - System message: `DIGEST_ENTRIES_SYSTEM_TEMPLATE` (`1h-v1`, instructing exact JSON `{"entries": [{"id", "gist", "tier", "why"}]}`, one object per input entry, concise `<= 30`-word concrete gist, 1–5 tier calibrated to Interest Profile + feed instructions, `<= 15`-word `why`, no URLs) + randomized `SECURITY RULE` safety suffix naming `<untrusted_digest_entries_{nonce}>`.
     - User message:
       - `## Per-Feed Curation Instructions` (merged standing + active notes, `<= 450` tokens)
       - `## Global Interest Profile` (`<= 800` tokens)
       - `## Digest Title` (escaped, `<= 200` chars)
       - `## Entries (untrusted data)` fenced inside `<untrusted_digest_entries_{nonce}>...\n</untrusted_digest_entries_{nonce}>`, one line per entry:
         `[E{k}] | section: ... | headline: ... | text: ... | sources: domain1, domain2` (all text stripped of control chars/newlines and escaped via `_escape_untrusted_text`, zero raw URLs).
     - Strict JSON Schema (`digest_entries_json_schema()`) passed via Ollama `format` / `llama.cpp` `response_format` with `max_output_tokens = max(cfg.llm_max_output_tokens, 2048)` (clamped to available context room).
   - **Strict output validation (`extract_and_validate_digest_batch` in `smartrss/llm/schema.py`)**:
     - Strips `<think>` / Markdown fences, parses JSON, validates Pydantic `DigestEntryBatchOutput` (`id: str`, `gist: str (1..300)`, `tier: int (1..5, strict no bool/float)`, `why: str (1..200)`).
     - Enforces exact 1-to-1 bijection: `len(entries) == len(expected_ids)`, no duplicate IDs, `set(got_ids) == set(expected_ids)`. Any missing or extra ID raises `ValidationError` naming the exact missing/extra IDs.
   - **Recovery & error classification (`L7`–`L10`, `E5`)**:
     - **Parse/ID mismatch**: `LLMAdapter.score_digest_entries(...)` performs up to `MAX_PARSE_RETRIES = 2` corrective turns listing missing/extra IDs. If a batch of `>= 2` entries still fails validation, `enrich_item` splits that single batch in half once (`12 → 6 + 6`) and retries each half (with `1` corrective retry). If still invalid, raises `EnrichmentParseError` (item-deterministic attempt consumption, never opens breaker, `L10`).
     - **Context overflow (`LLMContextLengthError` / `LLMContextTruncatedError`, `Y-10`/`E5`)**: logs `llm_prompt_token_estimate_drift` and recursively halves the batch size (`12 → 6 → 3 → 1`) and trims per-entry `source_excerpt` (`320 → 120 → 0`). Only if a single headline-only entry overflows fixed sections does it escalate to Class 1 `LLMConfigOverflowError` (`L8`).
     - **Slot-level outage (`LLMUnavailableError`, `LLMModelNotFoundError`, `LLMAuthError`, `LLMConfigOverflowError`)**: immediately propagates to `llm_slot.py`, releasing the job without consuming an attempt and opening the circuit breaker (`L7`, `L8`, `L9`).
     - **Cancellation (`L2`)**: checks `asyncio.CancelledError` between batches; releases lease cleanly on `SIGTERM`.
   - **Telemetry (`NFR-OPS-01`, `HD-11`)**: Keep `item_enrichments` (`prompt_tokens`, `completion_tokens`, `prompt_eval_ms`, `generation_ms`, `latency_ms`, `parse_retries`) and the `job_type = "enrich_item"` `stage_metrics` row recording **only the item-level enrichment call** so per-item model latency/throughput distributions in System Health stay comparable 1:1 with article items. Record the summed digest-batch metrics in a separate `stage_metrics` row with **`job_type = "enrich_digest_entries"`** (`feed_id`, `item_id`, `model_name`, `duration_ms`, `llm_prompt_ms`, `llm_gen_ms`, `prompt_tokens`, `completion_tokens`) so per-feed GPU cost rollups still account for 100% of digest GPU time!
6. **"Also in Your Feeds" coverage matching (`FR-DIG-06`, §5.2 below)**:
   - Runs after scoring completes (using `headline + (gist or source_excerpt)` for embedding input) and attaches normalized `also_in_feeds[]` keys (`{item_id, feed_id, match_type, similarity}`, `HD-07`) to each editorial entry.
7. **Atomic commit & commit-time carry-forward (`C3`, `C10`, `D2`, `D7`, `HD-02`, `HD-03`)**:
   - Under `Item` `FOR UPDATE`:
     1. Verifies `EnrichInputFingerprint` (whose `research_sources_fingerprint` queries `entry_id IS NULL` only, `HD-01`, so concurrent entry Dig Deeper never invalidates a full enrichment).
     2. **Commit-time carry-forward (`HD-02`)**: Re-reads the currently active `ItemEnrichment.digest_entries` (and queries which `entry_id`s currently have `ok` `research_sources WHERE entry_id IS NOT NULL` for `item_id`). For every entry in the newly built `digest_entries` whose `entry_id` has `ok` entry sources and a prior entry in the commit-time current enrichment, merges `research_context` — and when `prev_entry.get("gist_source") == "dig_deeper"`, also preserves `gist` and `gist_source = "dig_deeper"`.
     3. Bounds serialized `digest_entries <= 128 KiB` (`S6`), persists new `is_current = True` `ItemEnrichment` with `digest_entries` + `digest_teaser_kind`, writes the separate `job_type = "enrich_digest_entries"` `stage_metrics` row (`HD-11`), replaces `item_tags`, updates cluster representative if needed, and rebuilds `items.search_vector` including digest entry text (`D7`).
     4. If `len(editorial_entries) > 0` and `(item.published_at or item.fetched_at) >= now() - INTERVAL '48 hours'`, schedules the two post-enrichment embedding-only `refresh_digest_coverage` passes (`+12 h` and `+48 h`, `HD-03`/`Q-5`).
     5. Completes job via fenced `complete_job_with_payload` (`C3`) and records `SyncEvent("item", item_id, "upsert")` (`D2`).

### 5.2 "Also in Your Feeds" Two-Signal Coverage Matcher & Post-Enrichment Refresh (`FR-DIG-06`, `HD-03`, `HD-07`, `Q-5`)
Implemented cleanly in `smartrss/domain/digest.py` (pure threshold & ranking logic) + `smartrss/worker/stages/enrich_item.py` & `smartrss/worker/stages/enrich_digest_entry.py` (shared coverage helper, DB queries, `LLMAdapter.embed()`, and `refresh_digest_coverage` handler):
- **Constants & calibrated defaults**:
  ```python
  DIGEST_COVERAGE_LOOKBACK_DAYS = 8
  DIGEST_COVERAGE_LOOKAHEAD_DAYS = 2
  DIGEST_COVERAGE_REFRESH_DELAYS_HOURS: tuple[int, ...] = (12, 48)  # Q-5 / HD-03
  MAX_ALSO_IN_FEEDS_PER_ENTRY = 3
  DIGEST_EMBED_BATCH_SIZE = 32

  DEFAULT_DIGEST_COVERAGE_THRESHOLDS: dict[str, float] = {
      "nomic-embed-text:latest": 0.88,   # X-3: ~90% precision vs ~25% in 0.81-0.88
      "nomic-embed-text": 0.88,
      "qwen3-embedding:8b-q8_0": 0.80,
      "qwen3-embedding": 0.80,
      "default": 0.88,
  }
  ```
  `resolve_digest_coverage_threshold(model_name, app_settings.digest_coverage_model_thresholds)` checks exact model key → base model name (before `:`) → `DEFAULT_DIGEST_COVERAGE_THRESHOLDS` → `0.88`, clamped strictly to `[0.50, 0.99]`.
- **Time window**: `anchor = item.published_at or item.fetched_at`; `lo = anchor - 8 days`, `hi = anchor + 2 days`.
- **Signal 1 — Exact Canonical URL Match** (always runs; zero embedding cost):
  - Collect all `is_dedupable_canonical_url(link.canonical_url)` across all editorial entries.
  - One chunked (`<= 500` URLs/chunk, `D1`/`D5`) query:
    ```sql
    SELECT i.id, i.feed_id, i.canonical_url, COALESCE(i.published_at, i.fetched_at) AS eff_ts
    FROM items i
    JOIN feeds f ON f.id = i.feed_id
    WHERE i.canonical_url = ANY(CAST(:urls AS text[]))
      AND i.feed_id <> :digest_feed_id
      AND f.status <> 'unsubscribed'
      AND COALESCE(i.published_at, i.fetched_at) BETWEEN :lo AND :hi
    ORDER BY eff_ts DESC, i.id ASC
    ```
  - Every matching entry gets normalized key `{item_id, feed_id, match_type: "exact_url", similarity: None}` (`HD-07`).
- **Signal 2 — Entry-Length Embedding Match** (runs when `app_settings.clustering_enabled` is true and `cfg.llm_embed_model` is non-empty):
  - Build entry embedding inputs using `resolve_embedding_template(embed_model)` (same prefix as `1e`: `"clustering: {headline}\n\n{excerpt}"` for `nomic-embed-text*`, UTF-8 byte-bounded per `X-01`).
  - Embed all editorial entries in batches of `<= 32` via `LLMAdapter.embed(...)` (strictly inside the already-held `LOCK_LLM_SLOT`, honoring `NFR-LLM-01`).
  - Run ONE PostgreSQL `LATERAL` exact cosine scan per digest against `item_embeddings` for `model_name = :active_embed_model` and `dimensions = :embed_dims`, filtering strictly to `i.feed_id <> :digest_feed_id AND f.status <> 'unsubscribed' AND f.content_kind = 'article' AND COALESCE(i.published_at, i.fetched_at) BETWEEN :lo AND :hi` and `1.0 - (ie.embedding <=> v.vec) >= :threshold`, returning top 3 matches per entry ordered by similarity DESC.
    *(Filtering embedding matches to `f.content_kind = 'article'` prevents whole-digest vectors from falsely matching individual sub-stories, while exact URL matches check all non-unsubscribed feeds.)*
  - **Graceful outage degradation (`1e` `Q-2`, `L10`)**: If `LLMAdapter.embed()` raises any `LLMAdapterError` (embedding runtime down, model missing, input batch error), log a structured warning `digest_coverage_embed_skipped`, keep all Signal 1 exact-URL matches, and complete `enrich_item` cleanly — **never** failing the digest enrichment or opening the chat breaker.
- **Ranking, deduplication & zero stale titles (`HD-07`)**: For each entry, merge Signal 1 + Signal 2 matches, deduplicate by `feed_id` (keeping `exact_url` over `embedding`, then highest `similarity`, then newest `item_id`), cap at `MAX_ALSO_IN_FEEDS_PER_ENTRY = 3`, and store ONLY `{item_id, feed_id, match_type, similarity}` in JSONB. Live `feed_title` and `item_title` are hydrated at projection time in `sync/service.py` / `search/fts.py` (dropping any match whose feed is now `unsubscribed`) and resolved live from Dexie on the client.
- **Two-pass post-enrichment coverage refresh (`refresh_digest_coverage`, `HD-03`, `Q-5`)**:
  - **Why**: X-3 showed 35% (7 of 20) of reliable `>= 0.88` matches arrive *after* their digest is enriched (e.g., daily digests published before the original stories hit other feeds).
  - **Scheduling**: On commit of a `digest`/`podcast` enrichment with `>= 1` editorial entry and `(item.published_at or item.fetched_at) >= now() - INTERVAL '48 hours'`, `enrich_item` enqueues two low-priority (`priority = 80`, `max_attempts = 2`) embedding-only jobs:
    - Pass 1: `job_type = "refresh_digest_coverage"`, `dedupe_key = f"item:{item_id}:pass:1"`, `run_after = now() + INTERVAL '12 hours'`, `payload = {"pass_number": 1}`.
    - Pass 2: `job_type = "refresh_digest_coverage"`, `dedupe_key = f"item:{item_id}:pass:2"`, `run_after = now() + INTERVAL '48 hours'`, `payload = {"pass_number": 2}`.
  - **Execution (`worker/stages/enrich_digest_entry.py` inside `LOCK_LLM_SLOT`, zero chat LLM calls)**:
    - Loads `Item`, `Feed`, `AppSettings`, current `ItemEnrichment.digest_entries`. Skips cleanly if `feed.content_kind not in ("digest", "podcast")`, `item.state == "expired"`, or `0` editorial entries exist.
    - Runs the shared Signal 1 + Signal 2 matcher (~100–200 ms on `nomic-embed-text:latest` for ~20 entries; < 0.5 s total across both passes per digest, zero chat GPU time). If the embed breaker is open or `embed()` fails transiently, keeps Signal 1 exact-URL matches without opening the chat breaker (`L10`).
    - Under `Item` `FOR UPDATE` (`C1`, `C10`): re-reads current `ItemEnrichment.digest_entries`, merges updated `also_in_feeds[]` by `entry_id` (preserving every other field including any concurrent `research_context` / `dig_deeper` `gist`), and **diff-gates** the write: updates `digest_entries` and emits `SyncEvent("item", item_id, "upsert")` **only** if `also_in_feeds` changed (`D2`).
    - Completes job via fenced `complete_job_with_payload` (`C3`) and records `stage_metrics` (`job_type = "refresh_digest_coverage"`).
- **Display-only invariant (`FR-DIG-06`)**: Never reads or mutates `clusters`, `items.cluster_id`, or `cluster_exclusions`.

### 5.3 Full-Text Search Indexing Parity (`D7`, `H-03`)
- Extend `SearchVectorInput` in `backend/src/smartrss/search/fts.py` with `digest_entries_text: str | None = None`.
- Helper `build_digest_entries_fts_text(digest_entries: Sequence[Mapping[str, Any]] | None, *, max_chars: int = 16_384) -> str`:
  - Concatenates `headline`, `gist` (or `source_excerpt` if unscored), and `research_context` of all non-sponsored entries, truncated to `16_384` chars and appended to `weight_c` in `_build_vector_params`.
- Extend `_load_batch_enrichment_and_tags(...)` and `_rebuild_item_fts_preserving_enrichment(...)` to load `ItemEnrichment.digest_entries` alongside `tldr`/`takeaways`/`research_context` so **all 6** `search_vector` writers (`poll_feed`, `extract_content`, `mini_research`, `enrich_item`, `enrich_digest_entry`, `reindex_search_vectors`) preserve digest entry FTS terms identically (`D7`).

---

## 6. Per-Entry "Dig Deeper" Mini-Research & Podcast Article Grounding (`FR-DIG-05`, `FR-DIG-08`)

### 6.1 Trigger API & Job Deduplication (`C4`, `F-02`, `TR-04`)
- **Endpoint**: `POST /api/v1/items/{item_id}/entries/{entry_id}/research` (`202 Accepted`):
  - Request body: `TriggerResearchRequest` (`force_refetch: bool = False`, `include_pdfs: bool = True` — matching `1g` `TR-04` Option B so clicking Dig Deeper on a paper entry fetches its PDF for that entry without mutating `feed.research_policy.fetch_pdfs`).
  - Validations:
    - Item exists → else `404`.
    - `app_settings.research_enabled` is true → else `409 Conflict`.
    - Item has a current `ItemEnrichment` whose `digest_entries` contains `entry_id` → else `404` (`"Digest entry not found on current enrichment"`).
    - Entry has `>= 1` non-empty link → else `422` (`"This digest entry has no outbound links to research"`).
  - Enqueues via `enqueue_or_merge_research_job(..., entry_id=entry_id, trigger_reason="user_request", force_refetch=body.force_refetch, include_pdfs_override=body.include_pdfs, priority=10)`:
    - `dedupe_key = f"item:{item_id}:entry:{entry_id}"` (distinct from item-level `f"item:{item_id}"` and from sibling entries `E7` vs `E12`!).
    - `payload` includes `"entry_id": entry_id` and supports `F-02` atomic OR-merge on both queued and running jobs (`rerun_force_refetch`, `rerun_include_pdfs_override`).
  - Response: `TriggerEntryResearchResponse(item_id, entry_id, job_id, status="queued"|"rerun_marked", force_refetch)`.

### 6.2 Entry-Scoped Candidate Selection & Fetch (`domain/research.py`, `mini_research.py`)
When `run_mini_research` executes a job with `entry_id = payload.get("entry_id")`:
1. **Step 1 (Read & Fingerprint, `C1`)**:
   - Loads `Item`, `Feed`, `AppSettings`, and current `ItemEnrichment.digest_entries`.
   - Locates the exact entry matching `entry_id`; if missing or `feed.content_kind not in ("digest", "podcast")` or `not app_settings.research_enabled`, completes cleanly with `metric_status = "skipped"`.
   - Builds entry-scoped candidate list strictly via `discover_entry_candidates(entry_links, item_canonical_url=..., feed_research_policy=..., effective_fetch_pdfs=..., max_sources=app_settings.research_max_sources_per_item)` in `smartrss/domain/research.py`:
     - Uses **ONLY** `entry["links"]` (never other entries' links, never `item.extracted_links`, never `item.raw_summary`).
     - Applies universal `TR-01` noise filters (rejects bare host roots, `/@author` profiles, `/search`, `/subscribe`, link shorteners, generic platform roots, asset extensions) and `1f` URL rewrites (`arxiv.org/abs/...` → `arxiv.org/pdf/...` when `effective_fetch_pdfs=True`, `huggingface.co/papers/...` → arXiv).
     - **Source-order ranking**: Keeps eligible editorial links in **exact entry source order** (NOT forced arXiv-first, per investigation §4.5 & `FR-DIG-05`), capped at `app_settings.research_max_sources_per_item` (default `2`).
     - Unlike article-mode `TR-01`, non-noise editorial news/blog/article links (e.g., TechCrunch, Ars Technica, Anthropic blog) qualify directly without requiring an academic keyword cue — essential for podcast entries whose single link is the news article (`FR-DIG-05`)!
   - Snapshots `ResearchInputFingerprint(raw_url, research_enabled, effective_fetch_pdfs, effective_max_hops, entry_id=entry_id)`.
2. **Step 2 (Fetch & Extract, Zero DB Locks Held)**:
   - Reuses `_fetch_single_candidate(...)` verbatim: 7-day cross-item cache lookup (`canonical_source_url`), `SafeHttpClient` with `TR-06` two-tier stall + media-type wall-clock timeout (`L-05`), `arxiv.org` politeness (`>= 3 s`), `extract_html_isolated` / `extract_pdf_isolated` (`512 MiB` sandbox), and optional Hop-2 discovery when `effective_max_hops >= 2` (capped by `app_settings.research_max_hops_cap`).
3. **Step 3 (Atomic Commit under `Item` `FOR UPDATE`, `C1`, `C10`, `D9`/`Z-01`)**:
   - Locks `Item` `FOR UPDATE`, re-verifies fingerprint & current `entry_id` existence.
   - Upserts each fetched source into `research_sources` with `entry_id = entry_id` using the partial unique index `uq_research_sources_item_entry_canonical_url` and the **`D9`/`Z-01` non-destructive guard**:
     `ON CONFLICT (item_id, entry_id, canonical_source_url) WHERE entry_id IS NOT NULL DO UPDATE ... WHERE EXCLUDED.fetch_status = 'ok' OR research_sources.fetch_status <> 'ok'`.
   - Emits `SyncEvent("item", item_id, "upsert")` whenever any row was inserted/updated (`D2`).
   - Checks whether `(item_id, entry_id)` now has `>= 1` `fetch_status == 'ok'` row:
     - **If `>= 1` `ok` source**: enqueues `enrich_digest_entry` (`dedupe_key = f"item:{item_id}:entry:{entry_id}"`, `priority = 10`, `max_attempts = DEFAULT_ENRICH_MAX_ATTEMPTS`, `payload = {"entry_id": entry_id, "content_kind": feed.content_kind}`) inside the same transaction (`items → research_sources → jobs → sync_state`, `C10`)!
     - **If `0` `ok` sources**: does NOT enqueue `enrich_digest_entry` (zero wasted LLM call, and any prior `ok` `research_context` is untouched, `Z-01`!). The failed/skipped `research_sources` rows sync immediately to the client via the `item` `upsert`.

### 6.3 Dedicated `enrich_digest_entry` & `refresh_digest_coverage` Stages (`worker/stages/enrich_digest_entry.py`)
Runs inside `worker/llm_slot.py` alongside `cluster_item` and `enrich_item` under `LOCK_LLM_SLOT` (global concurrency = `1`, `LLM_JOB_TYPES = ("cluster_item", "enrich_digest_entry", "refresh_digest_coverage", "enrich_item")`):
1. **Step 1 (Read & Fingerprint, no LLM lock contention beyond slot)**:
   - Loads `Item`, `Feed`, active `InterestProfile`, effective feed instructions (`curation_instructions` + active notes), current `ItemEnrichment`, and `ok` `research_sources` rows for `(item_id, entry_id)`.
   - If item/enrichment/`entry_id` is missing, or `feed.content_kind not in ("digest", "podcast")`, or `0` `ok` sources exist for `(item_id, entry_id)`: completes job cleanly (`metric_status = "skipped"`).
   - Computes `entry_sources_fingerprint = compute_research_sources_fingerprint(ok_sources)`.
2. **Step 2 (Single Compact LLM Call via `LLMAdapter.synthesize_digest_entry_research(...)`)**:
   - Prompt (`DIGEST_ENTRY_RESEARCH_SYSTEM_TEMPLATE`, version `1h-v1`):
     - Input: feed instructions (`<= 450` tok), Interest Profile (`<= 800` tok), nonce-fenced `<untrusted_entry_{nonce}>` (section, headline, current gist/excerpt, podcast timestamp), and nonce-fenced `<untrusted_research_sources_{nonce}>` (`<= 2,400` tok across `ok` sources for this entry).
     - Strict JSON Schema (`DigestEntryResearchOutput`):
       - `research_context: str | None` (`<= 1,200` chars; `null` if sources add nothing substantive, `TR-02`).
       - `grounded_gist: str | None` (`<= 300` chars; **required non-null for `podcast` feeds** per `FR-DIG-05`: *"for podcast entries, Dig Deeper fetches the linked article and writes the entry's gist from it"*; optional/ignored for `digest` feeds unless existing `gist` was empty).
     - Full `Y-10` context-overflow retry ladder (shrinking source excerpt budget before escalating to `LLMConfigOverflowError`, `E5`/`L8`) and shared `LLMCircuitBreaker` classification (`L7`–`L10`).
3. **Step 3 (Atomic Single-Entry Patch under `Item` `FOR UPDATE`, `C1`, `C3`, `C10`, `D2`, `D7`)**:
   - Locks `Item` `FOR UPDATE`, reloads current `ItemEnrichment` and `ok` `research_sources` for `(item_id, entry_id)`.
   - Re-verifies `entry_sources_fingerprint` (if a newer Dig Deeper fetch arrived mid-LLM, marks rerun and exits cleanly, `C1`).
   - Locates `entry_id` in current `ItemEnrichment.digest_entries` (note: even if a full item Re-summarize committed a new `ItemEnrichment` while `enrich_digest_entry` was running, stable `entry_id` lets us cleanly patch the new `ItemEnrichment`!).
   - Updates ONLY that entry dict (shallow-cloning the JSONB list so SQLAlchemy tracks mutation cleanly):
     - Sets `entry["research_context"] = output.research_context`.
     - If `feed.content_kind == "podcast"` and `output.grounded_gist`: sets `entry["gist"] = output.grounded_gist` and `entry["gist_source"] = "dig_deeper"`.
   - Re-checks `bound_digest_entries_serialized(..., max_bytes=131_072)` (`S6`).
   - Rebuilds `items.search_vector` (`D7`), completes job via fenced `complete_job_with_payload` (`C3`), inserts `stage_metrics` row (`job_type = "enrich_digest_entry"`), and records `SyncEvent("item", item_id, "upsert")` (`D2`).
4. **Dead-letter & Batch Run Parity (`C12`, `HD-03`)**:
   - Add `"enrich_digest_entry"` and `"refresh_digest_coverage"` to `LLM_JOB_TYPES`, `STAGE_TO_JOB_TYPES["enrich"]`, `STAGE_TO_JOB_TYPES["all"]`, and `reap_stale_leases` (recording a clean failure log on dead-letter without corrupting existing `digest_entries`).
   - **Entry-mode `mini_research` dead-letter guard**: In `handle_reaped_research_dead_letter(...)`, when `job_payload.get("entry_id")` is non-empty, log `mini_research_entry_dead_letter` and **do NOT** chain a full-item `enrich_item(force=True)` (the parent digest already holds its current enrichment; re-scoring the whole digest on one entry's fetch failure would waste 20–55 s of GPU time). Any prior `ok` `research_sources` for that entry remain intact (`D9`/`Z-01`).

---

## 7. Feed Discovery on Subscribe (`FR-DIG-07`)

New module `backend/src/smartrss/feeds/discovery.py` + `runner.py` `mode="discover_links"`:

### 7.1 Discovery Pipeline (Strict `SafeHttpClient` + Isolated Subprocess, Zero DB Locks)
Given an input URL `raw_url`:
1. **Normalize & validate syntax (`HD-08`)**: Trim whitespace and require an explicit `http://` or `https://` scheme via `validate_feed_url_syntax` (preserving `E-10` strict backend validation; frontend `cleanPastedFeedUrl` strips Markdown links and angle brackets before submitting).
2. **Budget**: Overall wall deadline `asyncio.timeout(15.0)`, max `MAX_DISCOVERY_PROBES = 6` candidate probes, `MAX_DISCOVERY_HTML_BYTES = 2_000_000`, `MAX_DISCOVERY_FEED_BYTES = 2_000_000`, per-request timeout `8.0 s`. Every single HTTP fetch goes through `SafeHttpClient.fetch(...)` (`S2`, `NFR-SEC-02`).
3. **Direct feed check**:
   - Fetch `raw_url`. If response is 2xx and `_try_parse_feed(body, final_url, content_type)` (using `feedparser.parse(io.BytesIO(body), response_headers=...)`, `S1`, offloaded via `asyncio.to_thread`, `L3`) succeeds (`entries` non-empty OR valid `rss`/`atom`/`rdf` version with `feed.title`):
     - Return `[DiscoveredFeedCandidate(feed_url=final_url, title=..., feed_type=..., source="direct", platform=detect_platform_from_url(final_url), suggested_content_kind=suggest_kind_from_parsed_feed(parsed))]`.
4. **Isolated HTML inspection (`extract_discovery_links_isolated` in `extract/runner.py`, `mode="discover_links"`)**:
   - Runs inside the `512 MiB` / `15 s` / `MAX_DOM_DEPTH = 128` subprocess (`S1`, `S5`).
   - Collects (with all `href`s resolved via `urljoin(final_url, href)` and strictly `http(s)` scheme-validated, `S4`):
     1. **`<link rel="alternate">` candidates**: `type` in `application/rss+xml`, `application/atom+xml`, `application/xml`, `text/xml`, `application/feed+json` (excluding comment feeds `/comments/feed` unless no other feed exists).
     2. **Page & footer `<a>` candidates (`FR-DIG-07`)**: scans the **entire** document including `<footer>` (never skipping `<footer>`!) for `<a href>` matching:
        - known feed host/path patterns (`rss.beehiiv.com/feeds/<id>.xml`, `/feed`, `/feed/`, `/rss`, `/rss/`, `/rss.xml`, `/atom.xml`, `/feed.xml`, `/index.xml`, `feeds.feedburner.com/...`, `feeds.transistor.fm/...`, `feeds.simplecast.com/...`, `feeds.megaphone.fm/...`, `anchor.fm/s/.../podcast/rss`); OR
        - link text / `aria-label` / `title` containing `\b(rss|atom|xml\s+feed|rss\s+feed)\b`.
     3. **Newsletter platform fingerprints (`FR-DIG-07`)**:
        - **Substack**: `substackcdn.com` / `substack.com` meta/scripts or `*.substack.com` host → probe `<origin>/feed`.
        - **beehiiv**: `beehiiv.com` / `media.beehiiv.com` / `rss.beehiiv.com/feeds/<id>.xml` (extracting `<id>` from footer links or HTML metadata) → probe `https://rss.beehiiv.com/feeds/<id>.xml` (plus `<origin>/feed` fallback).
        - **Ghost**: `<meta name="generator" content="Ghost ...">` or `ghost-portal` / `/ghost/api/` → probe `<origin>/rss/`.
        - **Buttondown**: `buttondown.com` / `buttondown.email` → probe `<origin>/rss` (or `<origin>/<slug>/rss` when hosted on `buttondown.com/<slug>`).
        - **WordPress**: `<meta name="generator" content="WordPress ...">` or `/wp-content/` → probe `<origin>/feed/`.
        - **Generic fallback** (only if fewer than 2 candidates queued): `<origin>/feed`, `<origin>/rss.xml`, `<origin>/atom.xml`.
5. **Candidate prioritization, dedup & verification**:
   - Deduplicate candidates by `canonicalize_url(candidate_url)` in priority order: `html_link_alternate` → `html_anchor` (beehiiv/platform URLs first) → `platform_pattern` → `generic_fallback`.
   - Probe up to `MAX_DISCOVERY_PROBES = 6` unique URLs sequentially (skipping SSRF-blocked or HTTP error responses cleanly without failing the whole discovery).
   - For each valid parsed feed, return `DiscoveredFeedCandidate(feed_url=final_url, title, feed_type, source, platform, suggested_content_kind)` deduplicated by final redirected canonical URL!
   - If the input URL itself is SSRF-blocked (`SSRFBlockedError`) or invalid syntax, raise `FeedValidationError` (`422`).

### 7.2 Discovery API & Subscribe Integration
- **`POST /api/v1/feeds/discover`**:
  - Request: `FeedDiscoverRequest(url: str)` (authenticated via `get_current_device`, zero DB session needed).
  - Response: `FeedDiscoverResponse(input_url: str, candidates: list[DiscoveredFeedCandidateDTO])`.
  - Returns `200` with `candidates: []` if the site was reachable but no RSS/Atom feed was found; returns `422` if `url` is invalid syntax or SSRF-blocked; returns `502` if the input URL itself failed to connect/timed out.
- **`POST /api/v1/feeds`** (optional `discover: bool = False`, default `False`):
  - When `discover=True`: runs `discover_feeds(http_client, body.feed_url)` **strictly before** acquiring any DB transaction/locks (`C1`).
    - If `len(candidates) == 1` → subscribes to `candidates[0].feed_url` (inheriting `candidates[0].title` if `body.title` omitted).
    - If `len(candidates) > 1` → returns `422` with structured detail `{"code": "multiple_feeds_found", "message": "Multiple feeds discovered; select one to subscribe", "candidates": [...]}`.
    - If `len(candidates) == 0` → returns `422` with `"No RSS or Atom feed found at the provided URL"`.
  - When `discover=False` (default): preserves exact existing `1a`–`1g` direct-subscribe behavior.

---

## 8. Sync Protocol, REST API & CLI Surface

### 8.1 Sync Wire DTOs (`smartrss/sync/schemas.py` & `sync/service.py`)
- **`SyncFeedDTO` & `SyncPushFeedSnapshot`**:
  - Add `content_kind: Literal["article", "digest", "podcast"] = "article"`, `suggested_content_kind: Literal["digest", "podcast"] | None = None`, `content_kind_suggestion_dismissed: bool = False`.
- **`SyncItemDTO` & `SearchItemDTO` & `ClusterMemberDTO` & `ItemResponse`**:
  - Add `enclosure_url: str | None = None`, `enclosure_type: str | None = None`. *(Server-only `extracted_html` is NEVER exposed on any API/sync DTO.)*
- **`ItemEnrichmentDTO`**:
  - Add `digest_entries: list[DigestEntryDTO] | None = None` and `digest_teaser_kind: Literal["paid_paywall", "feed_teaser"] | None = None` (`HD-04`, `HD-04-F1`).
  - Typed sub-DTOs:
    - `DigestEntryLinkDTO(url: str, canonical_url: str, domain: str, anchor: str)`
    - `DigestCoverageMatchDTO(item_id: uuid.UUID, feed_id: uuid.UUID, feed_title: str, item_title: str, match_type: Literal["exact_url", "embedding"], similarity: float | None = None)`
    - `DigestEntryDTO(entry_id: str, ordinal: int, section: str | None, headline: str, source_excerpt: str, gist: str | None, relevance_tier: int | None, relevance_rationale: str | None, links: list[DigestEntryLinkDTO], timestamp: str | None, timestamp_seconds: int | None, sponsored: bool, text_source: str, gist_source: str | None, research_context: str | None, research_sources: list[ResearchSourceDTO], also_in_feeds: list[DigestCoverageMatchDTO])`
- **Chunked Hydration (`D1`, `D5`, `L3`, `HD-01`, `HD-07`)**:
  - Extend `_fetch_own_research_sources_chunked` in `sync/service.py` (`# research_source_scope: partitioned`) to query `ResearchSource.entry_id`:
    - Rows with `entry_id IS NULL` hydrate `SyncItemDTO.research_sources` (exact `1f` behavior).
    - Rows with `entry_id IS NOT NULL` are grouped by `(item_id, entry_id)` and hydrated into the matching `enrichment.digest_entries[i].research_sources` across **all 5** item projection paths (`sync/bootstrap`, `sync/pull`, `GET /api/v1/search`, `GET /api/v1/clusters/{id}`, `GET /api/v1/items/{id}/sync-view`).
  - Add chunked 500-ID helper `hydrate_digest_coverage_matches(session, enrichments_by_item)` (`HD-07`): collects all unique `item_id`s from `also_in_feeds[]` JSONB keys, runs one batch join against `items` + `feeds`, filters out any match whose feed now has `status == 'unsubscribed'`, and populates fresh live `feed_title` and `item_title` on every `DigestCoverageMatchDTO`!
- **`SyncAppSettingsDTO` & `AppSettingsResponse` & `AppSettingsUpdateRequest`**:
  - Add `digest_highlight_tier: int = Field(default=4, ge=1, le=5)` and `digest_coverage_model_thresholds: dict[str, float] = Field(default_factory=dict)` (validated identically to `cluster_model_thresholds`: `<= 20` entries, key length `<= 200`, values in `[0.50, 0.99]`).
- **`FeedSetFieldMutation` (`sync/schemas.py`, `sync/service.py`, `domain/sync_merge.py`, `HD-06`)**:
  - Extend `field` literal with `"content_kind"` and `"content_kind_suggestion_dismissed"`.
  - Validation: `"content_kind"` accepts `"article" | "digest" | "podcast"`; `"content_kind_suggestion_dismissed"` accepts strict `bool` (rejecting ints/strings).
  - LWW merge: compares `effective_ts` against `field_updated_at[field]`, tie-breaking `"content_kind"` via `CONTENT_KIND_RANK` (`podcast > digest > article`) and `"content_kind_suggestion_dismissed"` via `True > False`.
  - **Side-effect LWW invariant (`HD-06`)**: *Every LWW field changed as a side effect is merged and stamped in `field_updated_at` with the triggering mutation's `effective_ts`.* Specifically:
    - Setting `content_kind != "article"` clears server-owned `suggested_content_kind = None`.
    - Reverting `content_kind` from `'digest'`/`'podcast'` to `'article'` runs `merge_feed_field(feed, "content_kind_suggestion_dismissed", True, effective_ts)` (stamping `field_updated_at["content_kind_suggestion_dismissed"] = effective_ts` if it wins LWW) and clears `suggested_content_kind = None` if dismissed. Online `PATCH /api/v1/feeds/{id}` and `smartrss feeds set-kind` compute a single monotonic `db_ts = compute_online_lww_timestamp(db_now, max(stored_kind_ts, stored_dismiss_ts))` and stamp both fields identically (`C7`).
    - Setting `content_kind_suggestion_dismissed = True` clears server-owned `suggested_content_kind = None`.
  - Canonical `_mutation_payload_sha256` normalizes both new fields deterministically (`D6`).

### 8.2 Online REST Endpoints
| Method & Path | Purpose | Status Codes & Key Behavior |
| :--- | :--- | :--- |
| `POST /api/v1/feeds/discover` | Discover RSS/Atom feeds from a site URL (`FR-DIG-07`) | `200` (`candidates[]`), `422` (invalid/SSRF), `502` (unreachable); zero DB locks |
| `POST /api/v1/feeds` | Create/reactivate feed; adds `content_kind` (`default="article"`) and optional `discover: bool = False` | `201`, `409`, `422` (incl. `multiple_feeds_found` when `discover=True`) |
| `PATCH /api/v1/feeds/{id}` | Edit feed; adds `content_kind` & `content_kind_suggestion_dismissed` with `C7` monotonic LWW stamping | `200`, `404`, `409`, `422` |
| `POST /api/v1/feeds/{id}/reprocess-digest` | Re-extract (if `extracted_html` missing & `fetch_full_text=True`, passing `payload={"force_enrich": True}` so `extract_content` chains `priority = 30` `enrich_item(force=True)` even for already-`read` items, matching `1g` `GD-15`) or directly enqueue `priority = 30` `enrich_item(force=True)` for the newest `limit` (default `10`, max `50`) items of a `digest`/`podcast` feed (including `read` items) | `202` (`{feed_id, queued_extract, queued_enrich, skipped}`), `404`, `409` if `content_kind == 'article'` |
| `POST /api/v1/items/{item_id}/entries/{entry_id}/research` | Trigger per-entry "Dig Deeper" (`FR-DIG-05`) | `202` (`TriggerEntryResearchResponse`), `404`, `409` (research disabled), `422` (no links) |
| `GET /api/v1/items/{id}` | Existing single-item detail (`ItemResponse`), extended with `enclosure_url` & `enclosure_type` (server-only `extracted_html` omitted) (`HD-08`) | `200` (`ItemResponse`), `404` |
| `GET /api/v1/items/{id}/sync-view` | Full hydrated `SyncItemDTO` for a single item (used by online `"Also in ..."` navigation when the target item was evicted from local Dexie cache) (`HD-08`) | `200` (`SyncItemDTO`), `404` |
| `GET /api/v1/items/{id}/research-sources` | Existing research-source details; defaults to item-level (`entry_id IS NULL`) and accepts optional `?entry_id=<id>` (`HD-01`) | `200` (`ItemResearchSourcesResponse`), `404` |
| `GET/PATCH /api/v1/settings` | Manage `digest_highlight_tier` (`1..5`) and `digest_coverage_model_thresholds` | `200`, `422` |

### 8.3 CLI Commands (`backend/src/smartrss/cli.py`)
- `smartrss feeds discover <url> [--json]`: runs `discover_feeds` via `SafeHttpClient` and prints discovered candidates (URL, title, platform, source, suggested kind).
- `smartrss feeds add <url> [--title ...] [--category ...] [--content-kind article|digest|podcast] [--discover]`: supports setting `content_kind` (`FR-DIG-01`) and optional site-URL discovery (`FR-DIG-07`).
- `smartrss feeds set-kind <feed_id> <article|digest|podcast> [--reprocess-recent N]`: updates `feeds.content_kind` with `C7` LWW stamping + `SyncLogWriter` (`D2`), optionally enqueueing recent digest reprocessing.
- `smartrss digest reprocess --feed <feed_id> [--limit 10]`: enqueues extraction/enrichment for recent items on a digest/podcast feed.
- `smartrss research run <item_id> [--entry-id <entry_id>] [--force-refetch] [--include-pdfs / --no-include-pdfs] [--execute]`: supports per-entry Dig Deeper from CLI.
- `smartrss settings get` / `smartrss settings set`: supports `digest_highlight_tier` (`1..5`) and `digest_coverage_model_thresholds` (JSON object).

---

## 9. Frontend Local-First Architecture, Digest Tab & Feed Discovery UI (`B1`–`B6`, `FR-DIG-04`–`08`)

### 9.1 Dexie Schema, Normalizers & Pure Overlay (`B1`, `B2`)
- **Zero Dexie schema version bump (`B2`)**: `content_kind`, `suggested_content_kind`, `content_kind_suggestion_dismissed` are non-indexed fields on `feeds_base`/`feeds`; `enclosure_url`, `enclosure_type`, and `enrichment.digest_entries` are non-indexed fields on `items_base`/`items` (no boolean keys indexed).
- **`frontend/src/types/sync.ts` & `frontend/src/api/normalize.ts`**:
  - Add `FeedContentKind = "article" | "digest" | "podcast"`, `DigestEntryLinkDTO`, `DigestCoverageMatchDTO`, `DigestEntryDTO`, and extend `SyncFeedDTO`, `SyncPushFeedSnapshot`, `SyncItemDTO`, `ItemEnrichmentDTO`, `SyncAppSettingsDTO` (`DEFAULT_APP_SETTINGS`: `digest_highlight_tier: 4`, `digest_coverage_model_thresholds: {}`), `FeedMutableField` (`"content_kind" | "content_kind_suggestion_dismissed"`).
  - Normalize all new fields defensively in `normalizeSyncFeed`, `normalizeSyncItem`, `normalizeSearchItem`, and `normalizePushResponse`.
- **`frontend/src/sync/reconciliation.ts` & `outbox.ts` (`B1`, `HD-06`)**:
  - `applyOutboxToFeed(base, outboxRows)`: folds `feed_set_field` for `"content_kind"` and `"content_kind_suggestion_dismissed"` mirroring server LWW rules (`HD-06`): when folding `content_kind = "article"` over a non-article overlaid `content_kind`, also sets `content_kind_suggestion_dismissed = true` and stamps `field_updated_at["content_kind_suggestion_dismissed"] = m.client_timestamp` when `>= existing`. Never mutates server-owned `suggested_content_kind`; UI suggestion visibility is derived purely from `feed.content_kind === "article" && feed.suggested_content_kind != null && !feed.content_kind_suggestion_dismissed`.
  - `mergeFeedSnapshotIntoBase`: merges `content_kind`, `suggested_content_kind`, `content_kind_suggestion_dismissed` from `SyncPushFeedSnapshot`.
  - Both new `feed_set_field` mutations automatically participate in the 48-hour `replay_journal` across backup restores (`ADR 0004`).

### 9.2 Detached Local Search (`frontend/src/search/localSearch.ts`, `FR-STATE-04`)
- Extend the MiniSearch document builder with a derived `digest_text` field concatenating non-sponsored `digest_entries` `headline`, `gist` (or `source_excerpt`), and `research_context` (indexed alongside `title`, `tldr`, `takeaways`, `tags`), so detached offline search finds sub-stories inside cached digests!

### 9.3 Reader & Management UI Components
1. **`ReadingPane.tsx` — Digest Tab (`FR-DIG-04`, `FR-DIG-05`, `FR-DIG-06`, `FR-DIG-08`, X-4 validated)**:
   - **Tab bar**: When `feed?.content_kind === "digest" || feed?.content_kind === "podcast" || (item.enrichment?.digest_entries?.length ?? 0) > 0`, show **`Digest`** tab alongside `Summary`, `Original`, and `Extracted`.
   - **Default tab**: Automatically select `bodyTab = "digest"` when switching to an item with `digest_entries.length > 0` (falling back to `"summary"` when entries are pending/empty, showing a clean `"Digest entries will appear once AI enrichment completes"` or `"No individual stories detected in this issue — view Original"` notice).
   - **Teaser / Paywall Banner (`HD-04`, `HD-04-F1`, `Q-4`)**:
     - When `item.enrichment?.digest_teaser_kind === "paid_paywall"`, render an amber info banner at the top of the Digest tab: **"Paid post: only the teaser is available. Open the original."** with a direct external link button (`safeExternalHref(item.raw_url)`).
     - When `item.enrichment?.digest_teaser_kind === "feed_teaser"`, render the banner worded **"Only a teaser is in the feed. Open the original."** (avoiding claiming a paywall unless a paid marker was actually observed, `HD-04-F1`).
   - **Header & Filter Controls**:
     - Count summary: `"17 stories · 7 highlighted (tier ≥ 4) · 2 also in your feeds"`.
     - Filter toggles:
       - `Only highlighted (tier ≥ N)` checkbox (driven by `appSettings?.digest_highlight_tier ?? 4`).
       - `Hide stories already in my feeds` checkbox (`FR-DIG-06`).
       - `Show sponsored (K)` checkbox (default **off** — sponsors hidden by default, `FR-DIG-04`; only shown when `K > 0`).
   - **Section-Grouped Entry Cards**:
     - Grouped sequentially by `entry.section` (preserving source order; unsectioned entries render cleanly without an empty header).
     - Each card displays:
       - Relevance tier badge (`1`–`5`, amber/gold highlight styling when `tier >= highlightTier`; `"Ad"` pill for sponsored entries when toggled visible).
       - Plain-text `headline`, LLM `gist` (or `source_excerpt` fallback), subtle italic `— {relevance_rationale}`.
       - Podcast timestamp chip (`▶ 00:44:34`): rendered as a clickable `safeExternalHref` link to `${enclosure_url}#t=${timestamp_seconds}` when `item.enclosure_url` and `timestamp_seconds != null` (`FR-DIG-08`), else a plain tabular-nums badge.
       - Editorial source domain chips (`arxiv.org`, `techcrunch.com`, validated via `safeExternalHref`, `target="_blank" rel="noopener noreferrer"`).
       - **`"Also in <Feed Title>"` clickable pill(s)** (`FR-DIG-06`, `HD-07`): resolves `feed_title` live from `feedsById.get(match.feed_id)` (omitting the pill immediately if that feed is `unsubscribed`, online or offline!) and `item_title` live from Dexie when cached, falling back to the server-hydrated `match.feed_title` / `match.item_title` only for evicted items. Tooltip shows `item_title` + `"same link"` or cosine similarity; clicking invokes `onSelectItemId(match.item_id)` — opens immediately from Dexie if cached (works offline!), or when online fetches `GET /api/v1/items/{id}/sync-view` into archive-preview mode if evicted (showing an inline `"Not in offline cache — reconnect to view"` notice when offline & evicted).
       - **Per-entry `"Dig Deeper"` button** (`FR-DIG-05`): online-only (disabled with `"Reconnect to Dig Deeper"` when offline; disabled when entry has 0 links). Calls `POST /api/v1/items/{item.id}/entries/{entry.entry_id}/research`, tracks per-entry pending state, and displays:
         - Synthesized `entry.research_context` callout box (and for podcasts, a subtle `"Grounded from linked article"` badge when `gist_source === "dig_deeper"`).
         - Compact `entry.research_sources[]` pills (PDF/arXiv/Web badge, title/domain link, and inline `"Retry with Dig Deeper"` button on `failed`/`skipped_guardrail` pills, matching `1g` `TR-07`).
   - **Digest Suggestion Banner (`FR-DIG-01`)**:
     - When viewing an item from a feed with `feed.content_kind === "article" && feed.suggested_content_kind != null && !feed.content_kind_suggestion_dismissed`, render a compact banner: `"This feed looks like a {digest|podcast}. Enable {Digest|Podcast} mode?"` with `"Enable"` (calls `onMutateFeedField(feed, "content_kind", suggested)` — works offline too!) and `"Dismiss"` (calls `onMutateFeedField(feed, "content_kind_suggestion_dismissed", true)`).
2. **`ItemList.tsx`**:
   - For items with `enrichment?.digest_entries?.length > 0`, show a compact muted metadata chip `"N stories · M ★"` (editorial count + highlighted count at `tier >= highlightTier`).
3. **`FeedManagerView.tsx` (`FR-DIG-01`, `FR-DIG-07`)**:
   - **Add Feed form**:
     - Add **"Discover Feed"** button next to the URL input AND automatically call `POST /api/v1/feeds/discover` when the user submits a bare site URL (path `""` or `"/"` without feed-like suffixes). If `1` candidate is found, populate & subscribe (displaying `"Discovered {platform} feed"` and pre-applying `suggested_content_kind` if user left default `'article'`); if `> 1` candidates are found, display an inline radio/button picker listing each candidate's title, URL, platform, and type so the user selects one with 1 click; if `0` found, show a clear actionable error.
     - Add **"Content Kind"** `<select>` (`Article` / `Digest` / `Podcast`).
   - **Feeds Table & Edit Feed Modal**:
     - Show `Digest` / `Podcast` pill badge on non-article feeds, and an actionable `Suggested: Digest` (`Enable` / `Dismiss`) chip on suggested article feeds.
     - Edit Feed modal adds **"Content Kind"** `<select>` (`Article` / `Digest` / `Podcast`) and an online-only **"Reprocess Recent as Digest"** button (calling `POST /api/v1/feeds/{id}/reprocess-digest`, visible whenever `content_kind != "article"`), reporting exact queued counts (`"Queued extraction for X and re-enrichment for Y recent items"`).
4. **`CurationSettingsPanel.tsx` (`FR-DIG-04`, `FR-DIG-06`)**:
   - New **"Digests & Podcasts"** card with:
     - `Highlight entries at tier ≥` selector (`1`–`5`, default `4`) backed by `PATCH /api/v1/settings`.
     - Display & optional per-model threshold override editor for `digest_coverage_model_thresholds` (showing the active embedding model's effective threshold, e.g. `0.88` for `nomic-embed-text:latest`).

---

## 10. Verification, Test Matrix & Critical Modules (`T1`–`T9`)

### 10.1 Critical Core Modules (`>= 90%` Gate in `scripts/check-critical-coverage.py`)
Add the following new `1h` critical core modules to `CRITICAL_MODULES` (alongside existing `extract/client.py`, `worker/stages/extract_content.py`, `worker/stages/poll_feed.py`, `domain/research.py`, `worker/stages/mini_research.py`, `worker/stages/enrich_item.py`, `llm/prompts.py`, `llm/schema.py`, `llm/adapter.py`, `feeds/service.py`, `sync/service.py`, `db/sync_log.py`, `domain/sync_merge.py`, `search/fts.py`):
- `src/smartrss/domain/digest.py` (deterministic HTML & link entry splitter, sponsor/boilerplate filtering, case-insensitive tracking/access-token stripping, feed-truncation & teaser/paywall classification, stable collision-safe `entry_id`, suggestion heuristic, serialized size cap, coverage threshold resolution, pluggable `DigestTextSource` cascade)
- `src/smartrss/extract/html_ops.py` (structural HTML allowlist sanitizer, pre-sanitization raw-page paywall detector `HD-04-F1`, and discovery link extractor executed inside the isolated `extract/runner.py` subprocess and unit-tested directly under the `>= 90%` gate, `HD-05`)
- `src/smartrss/feeds/discovery.py` (`SafeHttpClient`-backed feed discovery across `<link rel="alternate">`, footer anchors, and Substack/beehiiv/Ghost/Buttondown/WordPress platform patterns)
- `src/smartrss/worker/stages/enrich_digest_entry.py` (per-entry Dig Deeper LLM synthesis, podcast article-grounded gist rewrite, two-pass embedding-only `refresh_digest_coverage`, `C1`/`C3`/`C10` atomic JSONB patch, `D7` FTS rebuild, `Y-10` overflow recovery)

Frontend critical coverage (`scripts/check-frontend-coverage.mjs` `>= 90%` gate) continues covering `reconciliation.ts`, `outbox.ts`, `engine.ts`, and `api/normalize.ts` (`>= 80%`) with all new `1h` feed overlay, normalization, and replay paths.

### 10.2 Recorded Fixtures & Calibration Corpora (`T8`, Requirements §6 Exit Criteria)
1. **Deterministic Splitter Fixture Set (`backend/tests/fixtures/digest/publishers/`)**:
   - Sanitized synthetic/structural fixtures modeling **at least 3 real publisher formats** (zero copyrighted full newsletter text committed, matching investigation §10 data policy):
     1. **Substack Newsletter** (`h3` sections, `h4` story headings + `"Sources:"` multi-link lists, `"SPONSORED BY"` block, self-links, tracking/access-token query params including mixed-case `accessToken` & `isFreemail`, plus the real **LWiAI #344** and **#346** paid-teaser shapes: feed HTML teaser ending in a self-link `<a href="<item_url>">Read more</a>`, raw page HTML with `<form>` paywall CTAs `"Continue reading this post for free"` / `"Claim my free post"` and `"∙ Paid"` byline, a feed-only teaser with failed page fetch, and a free full-content post with a header `"Upgrade to paid"` button to verify zero false positives, `HD-04`/`HD-04-F1`/`HD-10`).
     2. **Substack Podcast Show Notes** (category labels + `(HH:MM:SS)` timestamped links + untimestamped story links + housekeeping timestamps `Intro`/`Sponsors`/`Outro` + audio `<enclosure>`).
     3. **beehiiv Newsletter** (lead narrative story + `"Around the Horn"` lead-link paragraphs with short-phrase weak anchors + `"Treats to Try"` with leading `*` sponsored first item + `"FROM OUR PARTNERS"` block + `_bhlid` tracking links).
     4. **Link-Only Digest (TLDR-style)** (empty `raw_summary`, `extracted_links` fallback with `(Sponsor)` inline tag + mixed-case `accessToken` query param, plus a variant with structured `extracted_html` recovered by the split-both cascade, `HD-04`/`HD-10`).
   - Hand-counted expected entry counts and exact expected link lists checked in `1h-T03` (asserting entry count within `±1` — exact on all committed fixtures — and 100% exact sanitized URLs in source order).
2. **"Also in Your Feeds" Calibration Corpus (`backend/tests/fixtures/digest/coverage_calibration_corpus.json`)**:
   - Committed 40-pair labeled entry-to-article corpus (positive same-story pairs + hard negative same-topic-different-story pairs + unrelated pairs) verifying in `1h-T17` (`pytest -m live_llm`) that the calibrated threshold (`0.88` on `nomic-embed-text:latest`) achieves **`>= 85%` precision** (satisfying Requirements §6 exit criterion!).

### 10.3 Mandatory Test Matrix (`1h-T01`–`1h-T18`)

| ID | Category | What It Proves |
| :--- | :--- | :--- |
| **`1h-T01`** | Migration & `1f` Upsert Compatibility (`D1`/`D5`, `T9`, `HD-01`) | Alembic `upgrade → downgrade → upgrade` for `0009_milestone_1h_digests`; verifies `feeds` (`content_kind`, `suggested_content_kind`, `content_kind_suggestion_dismissed`), `items` (`extracted_html` `<= 256 KiB` `CHECK`, `page_paywall_detected`, `enclosure_url`, `enclosure_type`), `item_enrichments` (`digest_entries` `<= 80` `CHECK`, `digest_teaser_kind` `CHECK`), `research_sources.entry_id` partial unique indexes (explicitly executing the **existing `1f` item-level upsert** immediately after `0009` on real PG16 to prove `index_where=entry_id IS NULL` succeeds alongside entry-level upserts + `downgrade` cleanup, `HD-01`), `app_settings` (`digest_highlight_tier`, `digest_coverage_model_thresholds`), and migration-emitted `app_settings` `sync_changes` event. |
| **`1h-T02`** | Subprocess HTML Sanitization, Pre-Sanitization Paywall Detection & `extract_content` (`S1`/`S4`/`S5`/`S6`, `E4`, `Y-05`, `HD-04-F1`, `HD-05`) | Unit tests of `extract/html_ops.py` (`>= 90%`) + subprocess integration of `extract_html_isolated(..., keep_digest_html=True, preserve_link_order=True, max_links=120)`: (a) strips `<script>`/`<iframe>`/`<nav>`/`<footer>`/`<form>`/event handlers/`javascript:` URLs inside the `512 MiB` sandbox, preserves heading/list/link structure in source order (`> 30` links, `<= 120`), enforces `<= 256 KiB` HTML & `< 1 MiB` total stdout even on deeply nested (`depth > 128`) or multi-byte hostile HTML; (b) `detect_page_paywall_markers` runs on the **raw** page before `<form>` removal so Substack `#344`/`#346` paywall CTAs return `page_paywall_detected=True` while a free issue with a `<header>` `"Upgrade to paid"` button returns `False`; (c) `extract_content` stores `extracted_html` ONLY for `digest`/`podcast` feeds (never `article`), clears `extracted_html = None` on `Y-05` boilerplate downgrade AND on short-extraction fallback (`< 30%` of `raw_summary`), while **preserving `items.page_paywall_detected = True` across the short-extraction `fallback_rss` downgrade** (`#346` shape, `HD-04-F1`). |
| **`1h-T03`** | Deterministic Splitter, Teaser/Paywall Classification & Token Stripping Across 3+ Publishers (`FR-DIG-02`, `FR-DIG-08`, `S3`/`S4`/`S6`, `HD-04`, `HD-04-F1`, `HD-10`) | Runs `extract_digest_entries` on the 4 publisher fixtures (Substack newsletter; real **#344** & **#346** paid-teaser shapes — feed HTML ending in self-link `"Read more"` + raw-page `page_paywall_detected=True` even when `extracted_html=None` after `fallback_rss` → `teaser_kind="paid_paywall"`; feed-only truncated teaser with failed page fetch → `teaser_kind="feed_teaser"`; free full post with header `"Upgrade to paid"` → `teaser_kind=None`; Substack podcast notes; beehiiv with leading `*` sponsor & weak-headline sentence fallback; TLDR link-only + TLDR structured `extracted_html` split-both win); asserts entry counts within `±1` of hand counts, 100% exact source-ordered links, case-insensitive tracking & subscriber access tokens (`utm_*`, `_bhlid`, `triedredirect`, mixed-case `accessToken`, `isFreemail`+`r`, `HD-10`) stripped, sponsor & boilerplate filtering, stable collision-safe `entry_id`s across repeated runs, pluggable `DigestTextSource.enrich_entry_text` hook, and `<= 80` entries / `<= 128 KiB` serialized cap. |
| **`1h-T04`** | Podcast Enclosure & Content Kind Suggestions (`FR-DIG-01`, `FR-DIG-08`, `S4`, `D2`) | `poll_feed` extracts & scheme-validates `enclosure_url`/`enclosure_type` (preserving signed audio query params, rejecting `javascript:`/credentials); `suggest_feed_content_kind` suggests `'digest'` and `'podcast'` accurately over recent items, emits diff-gated `feed` `upsert`, NEVER auto-changes `feeds.content_kind`, respects `content_kind_suggestion_dismissed`, and sets dismissed (with `C7` LWW timestamp) when owner reverts `digest → article`. |
| **`1h-T05`** | Batched Per-Entry LLM Schema, Trust Boundary & Recovery (`FR-DIG-03`, `NFR-SEC-03`, `L7`–`L10`, `E5`) | Verifies `build_digest_entries_prompt` passes batch-local IDs (`E0`..`E11`), bare domains (zero raw URLs), Interest Profile + feed instructions + active notes, and `<untrusted_digest_entries_{nonce}>` fencing with escaped adversarial prompt-injection payloads; `extract_and_validate_digest_batch` rejects missing/extra/duplicate IDs; tests parse-retry + half-batch split fallback, `Y-10` context-overflow batch halving (`12 → 6 → 1`), and `LLMCircuitBreaker` slot-outage release vs item parse failure classification. |
| **`1h-T06`** | `enrich_item` Digest Integration, Commit-Time Carry-Forward Barrier, `C1` Fingerprint & Separate Telemetry (`FR-DIG-03`, `C1`, `HD-02`, `HD-11`) | Real-PG integration tests of `enrich_item` on a `digest` item: (a) skips automatic item-level `mini_research` & exact-URL inheritance, writes normal item-level TL;DR/tier + scored `digest_entries` (excluding sponsored entries from LLM) + `digest_teaser_kind`, records item-level metrics on `enrich_item` and batch metrics on separate `stage_metrics(job_type="enrich_digest_entries")` (`HD-11`), handles 0-entry digest items cleanly (`digest_entries = []`), and detects mid-flight `content_kind` / `extracted_html` / `page_paywall_detected` change via `EnrichInputFingerprint`; (b) **barrier-forced concurrency test (`HD-02`, mutation-verified per `L-01`)**: pauses `enrich_item` between LLM completion and Step 7 commit, runs & commits `enrich_digest_entry` for podcast entry E3, releases `enrich_item`, and asserts E3's `research_context` and `dig_deeper` `gist` survive in the new current enrichment (proving the test fails if carry-forward is moved back to read time). |
| **`1h-T07`** | "Also in Your Feeds" Two-Signal Matcher, `+12h`/`+48h` Refresh & Outage Degradation (`FR-DIG-06`, `D1`/`D5`, `L10`, `HD-03`, `HD-07`) | Real-PG (`pgvector`) integration test verifying: (a) Signal 1 exact canonical-URL match across other feeds (ignoring same feed & unsubscribed feeds); (b) Signal 2 batched `embed()` + `LATERAL` exact cosine scan gated on `digest_coverage_model_thresholds` and restricted to `article` feeds within `[-8d, +2d]`; (c) JSONB stores only `{item_id, feed_id, match_type, similarity}` while hydration returns live titles and drops newly unsubscribed feeds (`HD-07`); (d) **post-enrichment refresh (`HD-03`/`Q-5`)**: `enrich_item` schedules `+12 h` and `+48 h` `refresh_digest_coverage` jobs, an article arriving 6 h later in another feed is matched on refresh with a diff-gated `item` `upsert`, and a no-op refresh emits zero sync events; (e) display-only invariant (`clusters` & `items.cluster_id` untouched); (f) graceful degradation on `LLMAdapter.embed()` outage (Signal 1 URL matches preserved, enrichment completes, chat breaker untouched). |
| **`1h-T08`** | Per-Entry "Dig Deeper", `ResearchSource` Scope Isolation & Static Guard (`FR-DIG-05`, `FR-DIG-08`, `D9`/`Z-01`, `D10`, `C4`/`F-02`, `HD-01`) | End-to-end real-PG + static tests: (a) `POST /api/v1/items/{id}/entries/{entry_id}/research` researches ONLY that entry's links in source order (rejecting `TR-01` noise, enforcing `SafeHttpClient`, `research_policy`, global guardrails, and 7-day cache); (b) chains priority-10 `enrich_digest_entry` which patches ONLY `entry_id` under `Item` `FOR UPDATE` (for `podcast`, rewrites `gist` grounded in the fetched article with `gist_source="dig_deeper"`; for `digest`, sets `research_context`); (c) concurrent Dig Deeper on `E1` and `E2` of the same item do not collide or overwrite each other; (d) failed re-fetch on `E1` preserves prior `ok` `research_sources` & `research_context` (`D9`/`Z-01`, 0 wasted LLM calls); (e) dead-lettering an entry-mode `mini_research` job does NOT enqueue a full-item `enrich_item`; (f) **scope isolation (`HD-01`)**: an item holding BOTH one item-level `ResearchSource` (`entry_id IS NULL`) and one entry-level `ResearchSource` (`entry_id = 'e1'`) proves item-level prompt inputs, `EnrichInputFingerprint`, `SyncItemDTO.research_sources`, `GET /items/{id}/research-sources`, `POST /feeds/{id}/research-recent`, and `export_eval_dataset` see ONLY the item-level row, while `DigestEntryDTO.research_sources` sees ONLY the entry-level row; (g) **static guard test (`HD-01`/`D10`)**: AST/grep check fails if any `ResearchSource` query/upsert in `backend/src/smartrss/` omits an `entry_id` predicate and lacks an explicit `# research_source_scope:` marker. |
| **`1h-T09`** | Concurrency & Lock Order (`C10`, `T6`, `HD-11`) | Barrier-forced real-PG concurrency tests with retries disabled (`max_attempts=1`), barrier placed **between** the two lock acquisitions, + SQL statement-order assertions (mutation-verified to fail when lock order is reversed, `L-01`/`HD-11`), proving: (a) `mini_research` (entry mode) acquires `items → research_sources → jobs → sync_state`; (b) `enrich_digest_entry` and `refresh_digest_coverage` acquire `items → item_enrichments → jobs → sync_state` without deadlocking against concurrent `extract_content` or `enrich_item`. |
| **`1h-T10`** | Feed Discovery on Subscribe (`FR-DIG-07`, `S1`/`S2`/`S4`/`S5`, `E3`) | Boundary tests with `SafeHttpClient` + mock transport covering: (a) **beehiiv site with NO `<link rel="alternate">` and footer `rss.beehiiv.com/feeds/<id>.xml`** (§6 exit criterion); (b) Substack, Ghost, Buttondown, WordPress platform pattern fallbacks; (c) standard `<link rel="alternate">` and direct RSS URL; (d) SSRF-blocked input/redirect/candidate rejected cleanly (`422` / skipped); (e) `MAX_DISCOVERY_PROBES = 6` and `MAX_DISCOVERY_HTML_BYTES` enforced; (f) static `I-01` guard confirms `feedparser.parse(io.BytesIO(...))` and zero direct `httpx` in `discovery.py`. |
| **`1h-T11`** | Sync Protocol, Offline `content_kind` LWW Convergence, Hydration & `SyncLogWriter` (`D2`/`D6`/`L3`, `HD-06`, `HD-07`) | Verifies `SyncItemDTO` (`enclosure_url`, `enclosure_type`, `enrichment.digest_entries` with hydrated per-entry `research_sources` + live `also_in_feeds` titles & `digest_teaser_kind`), `SyncFeedDTO` (`content_kind`, `suggested_content_kind`, `content_kind_suggestion_dismissed`), `SyncAppSettingsDTO` (`digest_highlight_tier`, `digest_coverage_model_thresholds`) across `bootstrap`, `pull`, `search`, `clusters`, and `GET /api/v1/items/{id}/sync-view`; verifies **two-device permutation convergence (`HD-06`)**: Device A reverts `digest → article` offline at `T2` (side-effect stamping `content_kind_suggestion_dismissed = True` at `T2`), Device B sets `content_kind_suggestion_dismissed = False` at `T1 < T2` (and separately `T3 > T2`), replayed in both `[A, B]` and `[B, A]` orders producing identical state & `field_updated_at`; verifies canonical `payload_sha256` (`D6`), `SyncPushFeedSnapshot` hydration, `extracted_html` & `page_paywall_detected` never leaked to any DTO, and `SyncLogWriter` raising `MissingSyncEventError` on unsynced writes. |
| **`1h-T12`** | Derived `items.search_vector` Parity (`D7`, `H-03`) | Proves digest entry headlines, gists, and per-entry `research_context` are searchable via `GET /api/v1/search`, AND a subsequent `poll_feed` update, `extract_content` update, `mini_research` update, or `enrich_digest_entry` patch preserves all existing digest entry FTS terms (`D7`). |
| **`1h-T13`** | Online Management REST API & Reprocess Digest (`FR-DIG-01`, `FR-DIG-05`, `FR-DIG-07`) | Tests `POST /api/v1/feeds/discover`, `POST /api/v1/feeds` (`content_kind` + `discover=True` single/multi/zero), `PATCH /api/v1/feeds/{id}`, `POST /api/v1/feeds/{id}/reprocess-digest` (`202` + `409` on `article` feed, proving an already-`read` item queued for `extract_content(force_enrich=True)` chains `enrich_item(force=True)` and produces `digest_entries`), `POST /api/v1/items/{id}/entries/{entry_id}/research` (`202`/`404`/`409`/`422`), `GET /api/v1/items/{id}/sync-view`, `GET /api/v1/items/{id}/research-sources?entry_id=...`, and `PATCH /api/v1/settings` validation (`digest_highlight_tier` `1..5`, `digest_coverage_model_thresholds` `[0.50, 0.99]`). |
| **`1h-T14`** | CLI Commands & Restore Drill Parity (`T9`, `FR-DIG-01`, `FR-DIG-07`) | Tests `smartrss feeds discover`, `smartrss feeds add --discover --content-kind digest`, `smartrss feeds set-kind`, `smartrss digest reprocess`, `smartrss research run <id> --entry-id <eid>`, `smartrss settings set digest_highlight_tier 5`, `worker run-once --stage enrich` draining `enrich_digest_entry` & due `refresh_digest_coverage`, AND `restore-drill.sh` preserving `content_kind`, `enclosure_url`, `digest_entries`, `digest_teaser_kind`, and `research_sources.entry_id`. |
| **`1h-T15`** | Frontend Overlay, Normalizers, Local Search & Digest Tab Unit (`vitest`, `B1`–`B3`, `FR-DIG-04`, `HD-04`, `HD-04-F1`, `HD-06`, `HD-07`) | Tests `normalize.ts`, `reconciliation.ts` (`content_kind` & `content_kind_suggestion_dismissed` overlay with LWW side-effect timestamp stamping + replay journal, `HD-06`), `localSearch.ts` (detached search matching digest entry headline/gist), `ReadingPane` Digest tab rendering (section grouping, highlight tier `>= N`, `"Only highlighted"`, `"Hide stories already in my feeds"`, sponsors hidden by default + toggle, `▶ HH:MM:SS` `#t=` link, `"Also in ..."` live Dexie title resolution & unsubscribed-feed hiding `HD-07`, both `"paid_paywall"` `"Paid post: only the teaser is available"` AND `"feed_teaser"` `"Only a teaser is in the feed"` banners `HD-04-F1`, per-entry Dig Deeper disabled offline / enabled online, suggestion banner, XSS-safe plain-text rendering), `ItemList` story badge, and `FeedManagerView` discovery picker & content kind controls. |
| **`1h-T16`** | Full Offline & Interactive Browser E2E (Playwright, `FR-DIG-04`–`07`, §6 Exit Criterion) | Playwright E2E flow: (a) discover a beehiiv feed from a site URL in Feed Manager and subscribe in Digest mode; (b) open a synced digest item in the Digest tab, toggle `"Only highlighted"` & `"Hide stories already in my feeds"`, click `"Also in ..."` to jump to the matching article, trigger per-entry `"Dig Deeper"` and verify entry `research_context` renders; (c) **disconnect LAN, reload offline via Service Worker**, verify Digest tab renders all synced entries, timestamps, links, and local search matches digest sub-stories, accept a digest suggestion offline, reconnect, and verify outbox flush! |
| **`1h-T17`** | Live LLM Coverage Calibration & Per-Entry Scoring (`pytest -m live_llm`, `T8`, §6 Exit Criterion) | Runs against local Ollama (`nomic-embed-text:latest` + `qwen3.5:35b-a3b-q8_0-ctx256k`): (a) evaluates `coverage_calibration_corpus.json` and asserts **`precision >= 0.85`** at the calibrated `0.88` threshold; (b) runs `LLMAdapter.score_digest_entries` on a multi-section fixture digest and asserts 100% ID bijection (zero missing/extra IDs), valid tiers `1..5`, zero URLs in output, and zero prompt-injection execution; (c) runs `synthesize_digest_entry_research` on a podcast entry with a fetched article excerpt and verifies grounded gist rewrite. |
| **`1h-T18`** | `worker run-once` & Memory Budget Guard (`F-01`, `L2`) | Verifies `compute_worst_case_container_memory_mib()` remains `<= 2,048 MiB` with `runner.py`'s `keep_digest_html` / `discover_links` modes, and verifies `worker run-once` drains `poll_feed → extract_content (digest) → cluster_item → enrich_item (digest) → mini_research (entry) → enrich_digest_entry → refresh_digest_coverage` cleanly under `SIGTERM` lease-release safety (`L2`). |

---

## 11. Implementation Sequencing & Documentation Sync

Note: [`docs/data-model.md`](../data-model.md) §4.4, §4.5, §4.6, §4.8, §4.9, §5.1, and §5.2 and [`docs/review-checklist.md`](../review-checklist.md) (`D10`) are updated **ahead of coding** alongside this design revision (`GD-10`). Once this design is verified by Claude Code and marked **`Approved`** by the project owner:

1. **Slice 1 — Schema, Sync Guards & Pure Digest Domain**:
   - Reversible migration `0009_milestone_1h_digests.py`, ORM models (`Feed`, `Item`, `ItemEnrichment`, `ResearchSource`, `AppSettings`), `SyncLogWriter` column sets, `smartrss/domain/digest.py` (HTML/link splitter, sponsor/boilerplate/case-insensitive token stripping, paywall detection, stable `entry_id`, suggestion heuristic, pluggable `DigestTextSource` split-both cascade, coverage thresholds), committed publisher fixtures (incl. paid teaser) + calibration corpus, and `1h-T01`, `1h-T03`, `1h-T04` (domain).
2. **Slice 2 — Isolated Extraction, Polling & Feed Discovery**:
   - `extract/html_ops.py` (critical module: structural sanitizer & discovery link extractor, `HD-05`), `extract/runner.py` (`keep_digest_html`, source-ordered `120`-link mode, `discover_links`) & `extract/client.py`, `worker/stages/poll_feed.py` (audio enclosure + suggestion update), `worker/stages/extract_content.py` (digest HTML retention, short-extraction fallback, `Y-05` clearing, `force_enrich`), `smartrss/feeds/discovery.py` + `feeds/service.py`, and `1h-T02`, `1h-T04`, `1h-T10`.
3. **Slice 3 — Batched LLM Scoring, Two-Pass Coverage Refresh, Per-Entry Dig Deeper, Sync & CLI**:
   - `llm/schema.py`, `llm/prompts.py`, `llm/adapter.py` (`score_digest_entries`, `synthesize_digest_entry_research`), `worker/stages/enrich_item.py` (digest scoring + commit-time carry-forward `HD-02` + `enrich_digest_entries` telemetry `HD-11` + two-signal coverage + `+12h`/`+48h` refresh scheduling `HD-03` + `C1` fingerprint), `domain/research.py` (`discover_entry_candidates`) + `jobs/queue.py` (`entry_id` merge) + `worker/stages/mini_research.py` (all 13 `ResearchSource` scope fixes `HD-01`, entry mode, skip auto-research on digests, entry dead-letter guard) + `worker/stages/enrich_digest_entry.py` (`enrich_digest_entry` + `refresh_digest_coverage`), `worker/llm_slot.py` + `worker/runner.py`, `search/fts.py` (`D7` digest entry indexing + `HD-01` scope), `sync/schemas.py` + `sync/service.py` (`HD-01` partitioned research hydration + `HD-07` live coverage title hydration) + `domain/sync_merge.py` (`HD-06` side-effect LWW stamping), REST routes (`feeds.py`, `items.py`, `settings.py`, `search.py`, `clusters.py`), `cli.py`, and `1h-T05`–`1h-T09`, `1h-T11`–`1h-T14`, `1h-T17`, `1h-T18`.
4. **Slice 4 — Frontend Local-First Overlay, Digest Tab, Discovery UI, E2E & Doc Sync**:
   - `types/sync.ts`, `types/api.ts`, `api/normalize.ts`, `api/client.ts`, `sync/reconciliation.ts` (`HD-06` side-effect stamping), `sync/outbox.ts`, `search/localSearch.ts`, `ReadingPane.tsx` (Digest tab + paywall banner `HD-04` + per-entry Dig Deeper + live `"Also in ..."` `HD-07` + podcast `#t=` + suggestion banner), `ItemList.tsx`, `FeedManagerView.tsx` (content kind + discovery picker + reprocess), `CurationSettingsPanel.tsx`, `App.tsx`, `1h-T15`, `1h-T16`, `scripts/check-critical-coverage.py` update (adding `domain/digest.py`, `extract/html_ops.py`, `feeds/discovery.py`, `worker/stages/enrich_digest_entry.py`), doc sync (`docs/architecture.md`, `docs/README.md`, `docs/design/README.md`, `AGENTS.md`, `README.md`), and full `make check` + `make test-e2e` + `pytest -m live_llm`.

---

## 12. Implementation Verification Record (2026-12-02)

- **Implementation Review Findings Addressed**: [`HI-01`–`HI-07` & follow-ups `HI-02-F1`, `HI-05-F1`](../reviews/2026-12-02-1h-implementation-review.md) all resolved with revert-proven regression tests (preserving stored embedding matches on skipped coverage refreshes, tracking `research_sources_fp` on synthesized digest entries so failed-synthesis retries and stale v1 contexts over v2 sources re-synthesize while 404 re-fetches over already-synthesized sources queue 0 jobs, AST call-expression `ResearchSource` scope guard + `HD-02` no-rerun assertion, real `pg_dump` + `restore-drill.sh` 5-column verification, expanded `1h-T16` E2E + `FeedManagerView` auto-discover fix, per-request discovery timeouts & tested wall-deadline partial-result break, strict document-order paywall traversal, and commit-time `content_kind` re-check).
- **Quality Gate (`make check`)**: **PASS**
  - Backend lint/typecheck: `ruff check` & `ruff format --check` (162 files) OK; `mypy src` (82 files) OK.
  - Backend tests: **`453 passed`** (6 live deselected), total branch+line coverage **`91.28%`** (`>= 80%` gate).
  - Backend critical coverage gate (`scripts/check-critical-coverage.py`): **36 / 36 modules `>= 90%`** (lowest: `enrich_digest_entry.py` `90.13%`, `poll_feed.py` `90.25%`; new `1h` modules: `domain/digest.py` `92.82%`, `extract/html_ops.py` `96.20%`, `feeds/discovery.py` `94.13%`, `worker/stages/enrich_digest_entry.py` `90.13%`).
  - Client-runner tests: **`32 passed`**, coverage **`94.87%`** (`>= 90%`).
  - Frontend lint/typecheck/tests: `eslint`, `prettier --check`, `tsc --noEmit` OK; **`100 passed`** across 12 test files (`digest_1h.test.tsx` `1h-T15`), total line coverage **`90.78%`**, all critical (`>= 90%`) and core (`>= 80%`) coverage gates passed.
- **Browser E2E (`make test-e2e`)**: **PASS** — **`13 passed`** in 53.3s (including `frontend/src/test/e2e/digest_1h.spec.ts` `1h-T16`: Digest tab default/filters, live `"Also in ..."` jump, online per-entry Dig Deeper + `research_context` render, paid teaser banner, offline Service Worker reload survival + offline sub-story local search, offline suggestion accept & reconnect flush to PostgreSQL, Feed Manager beehiiv discovery + Digest subscribe, and Settings form).
- **Live Local Ollama Suite (`pytest -m live_llm tests/live/test_1h_live_digest.py -s`, `1h-T17`)**: **PASS** (local `http://127.0.0.1:11434`, `nomic-embed-text:latest` + `qwen3.5:35b-a3b-q8_0-ctx256k`, 8.78s):
  - 40-pair coverage calibration corpus (`coverage_calibration_corpus.json`, calibrated threshold `0.88`): **`TP=16, FP=0, FN=0, TN=24` → `precision = 1.000`, `recall = 1.000`** (`>= 0.85` gate; positive cosine range `[0.938, 0.983]`, hard-negative max `0.781`).
  - Batched per-entry scoring (`5329 ms`): **100% strict 1-to-1 `entry_id` bijection** (`E0=T5, E1=T5, E2=T1`), zero URLs in output.
  - Podcast per-entry Dig Deeper `grounded_gist` rewrite (`2758 ms`): non-empty article-grounded gist produced cleanly.
- **Test Matrix Mapping (`1h-T01`–`1h-T18`)**:
  - `1h-T01`, `1h-T04`, `1h-T06`, `1h-T07`, `1h-T08`, `1h-T09`, `L7`/`L8` slot dispatch & enclosure/short-fallback: `backend/tests/integration/test_1h_digest_pipeline.py`
  - `1h-T02` (subprocess), `1h-T05` (`LLMAdapter` HTTP boundary), `1h-T10`: `backend/tests/boundary/test_1h_extract_and_discovery.py`
  - `1h-T02` (`html_ops.py` unit), `1h-T03`, `1h-T05` (schema/prompt), `1h-T08` (static `D10` `ResearchSource` scope guard): `backend/tests/unit/test_1h_digest_domain.py`
  - `1h-T11`, `1h-T12`, `1h-T13`, `1h-T14`, `1h-T18`: `backend/tests/integration/test_1h_sync_fts_api_cli.py`
  - `1h-T15`: `frontend/src/test/unit/digest_1h.test.tsx`
  - `1h-T16`: `frontend/src/test/e2e/digest_1h.spec.ts`
  - `1h-T17`: `backend/tests/live/test_1h_live_digest.py`
