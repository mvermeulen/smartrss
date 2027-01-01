# Requirements

> **Status:** Approved *(2026-11-23, by project owner; `NFR-OPS-02` & `1d-ops` milestone split approved by project owner 2026-11-27; §4.8 `FR-DIG-01`–`FR-DIG-09` and milestones `1h`/`1i` approved by project owner 2026-12-02; §4.9 `FR-AUD-01`–`FR-AUD-11`, `NFR-SEC-05`, `NFR-AUD-01`, `NFR-OPS-03` and milestone `1i` approved by project owner 2026-12-03, `1j` noted; §4.10 `FR-MOD-01`–`FR-MOD-06`, `FR-EVAL-01`–`FR-EVAL-06`, `NFR-SEC-06`, `NFR-OPS-04` and milestones `1k`/`1l` approved by project owner 2026-12-05; §4.11 `FR-VAC-01`–`FR-VAC-07`, `NFR-SEC-07`, `NFR-OPS-05` & Vacation Mode Step 1 milestone: **Draft — In Design Review** 2027-01-01)*

## 1. Problem Statement
Standard RSS readers fetch raw feeds chronologically and leave all triage, organization, and enrichment to the user. High-volume or overlapping feeds create noise and duplication, RSS entries often contain only short teasers or commentary pointing to deeper primary sources (such as research papers or technical reports), and client-only readers repeat fetching/processing across devices without shared intelligence.

**SmartRSS** is a self-hosted, distributed RSS system for a single user. A containerized backend server on the home LAN pre-fetches feeds, extracts full article content and selectively performs deeper "mini-research" on primary referenced sources (including PDFs and reports), uses a local LLM to generate structured display and curation metadata, clusters duplicate/overlapping stories, and persists a full historical log in PostgreSQL. Local-first clients provide a classic RSS reading experience enhanced with smart metadata, sync over home Wi-Fi, and operate seamlessly when detached from the home network.

## 2. Goals & Non-Goals

### Goals
- **Local LLM Enrichment & Customizable Curation**: Use local LLMs (`Ollama` or `llama.cpp`) to generate structured display metadata (TL;DR, key takeaways, topic tags, content depth) and curation metadata (5-tier calibrated relevance + "why" rationale), with user-editable prompts, interest profiles, and per-feed guidance.
- **Selective "Mini-Research" on Primary Sources**: When an RSS item references or discusses an underlying primary source (e.g., research paper PDF, technical report, or primary article), selectively fetch and synthesize context from that source—guided by per-feed configuration and user feedback.
- **Distributed Client-Server Architecture**:
  - **Server**: Pre-fetches feeds politely, enforces SSRF and parser-isolation guardrails, extracts full content and primary references, clusters duplicate/overlapping topics, runs local LLM enrichment/curation, tracks feed health, and persists all history and state.
  - **Clients**: Provide a classic RSS reader experience backed by the server, caching enriched items and metadata locally, opening external web URLs directly in the browser, and syncing back read/star state, bulk actions, explicit feedback, and content-related configuration changes.
- **Local-Network First with Reliable Detached Operation**: Designed around a home LAN / Wi-Fi model with per-device pairing auth. Clients sync when connected to the home LAN and detach cleanly when away (assuming general internet access is still available to follow external URLs, just without access to the home backend server).
- **Proven RSS & Content Management Patterns**: Incorporate feed hygiene (polite polling, backoff, feed health, OPML), categories/folders and tags, cross-feed deduplication/clustering, read/unread, bulk mark-read, star/save, configurable unread expiration with a retained historical log, and full-text + detached local search.
- **Feedback-Driven Evolution**: Start with simple, explicit user feedback controls and an offline evaluation harness so curation quality can be measured and improved over time.

### Non-Goals
- **Multi-user / Multi-tenant support**: Designed for a single personal user (no user accounts, sharing, or per-user tenant isolation).
- **Third-party RSS client protocol compatibility** (Fever API, Google Reader API): **Permanent non-goal** (see [ADR 0002](decisions/0002-native-sync-api-and-detached-client-model.md)); the native SmartRSS Sync API stays cleanly aggregate-shaped for LLM metadata, clusters, feedback, and offline config mutations.
- **Public internet / VPN remote access**: Initial scope assumes local LAN / home Wi-Fi sync only (no public internet hosting or VPN-specific workflows).
- **Full external webpage / media mirroring on clients**: Detached clients cache server-curated records and metadata rather than mirroring external linked web pages; clicking a link opens the external URL via the client's internet connection.

## 3. Target Users, Scale & User Stories

- **Primary User**: Single personal user running a home/LAN backend server.
- **Target Scale**: ~25 feeds, ~200 items/day (~73k items/year), with headroom to scale to ~50–100 feeds without redesign.
- **Target Platforms**:
  - **Server**: Ubuntu Linux via Docker Compose connecting to a host-native local LLM runtime (`Ollama` or `llama.cpp`) on an AMD Ryzen AI Max+ 395 class machine (128 GB unified memory, preference toward fast MoE models).
  - **Client — Phase 1**: Ubuntu **laptop** (which leaves the home LAN) running a localhost-served local-first Web App / lightweight desktop shell (see [ADR 0005](decisions/0005-phase1-client-origin-and-offline-shell.md)).
  - **Client — Phase 2**: Android client supporting detached caching, browser handoff, and home-Wi-Fi sync.

### Core User Stories
- **US-01 (Morning Triage)**: *As the user on my Ubuntu laptop, I open SmartRSS sorted by relevance tier then recency, scan grouped story clusters with TL;DRs, takeaways, depth badges, and "why" rationales, open high-tier articles in browser tabs, star keepers, and mark clusters or feeds read quickly with keyboard shortcuts or sort buttons.*
- **US-02 (Detached Laptop Reading & Config Edits)**: *As the user away from home Wi-Fi with internet access, I open SmartRSS on my laptop without hitting the home server, search my cached items locally, open external article/PDF URLs in my browser, mark items/feeds read, give relevance feedback, and mute or unsubscribe noisy feeds—knowing all changes will sync reliably when I return home.*
- **US-03 (Dig Deeper on a Research Paper)**: *As the user reading an AI/LLM blog post that summarizes a new paper, SmartRSS either automatically fetches the linked arXiv/PDF paper per the feed's research policy or lets me click "Dig Deeper" / "Fetch PDFs for this feed", surfacing synthesized methodology and takeaways alongside a direct link to the PDF.*
- **US-04 (Tuning & Evaluating Curation)**: *As the user noticing mis-scored items or wanting specific coverage from a feed, I can click thumbs up/down with an optional reason, write direct per-feed instructions (e.g., "look for topic X" or "skip weekly roundups") even while detached, adjust my global Interest Profile or prompt templates, and run an offline evaluation against my feedback history to confirm scoring improved.*
- **US-05 (Clean Feed Onboarding)**: *As the user importing an OPML file of ~25 feeds, SmartRSS ingests the feed list, caps initial unread enrichment to the newest N items per feed so the LLM isn't buried for days, and surfaces any broken or redirected feeds in Feed Health.*
- **US-06 (Scheduled Batch Enrichment & Performance Tuning)**: *As the user running SmartRSS on a home server, I want feeds to be polled and enriched automatically on a periodic schedule (built-in continuous/cron schedule or an external host cron/systemd trigger) so metadata is already ready when I open the reader, and I want detailed per-stage, per-model, and per-feed timing metrics so I can fine-tune cron intervals, models, token budgets, and expensive feeds.*

## 4. Functional Requirements

### 4.1 Feed Management, Hygiene & Ingestion
- **`FR-FEED-01` Subscriptions & Organization**: Add, edit, pause, mute, and unsubscribe feeds; organize feeds into categories/folders; import/export subscriptions via OPML.
- **`FR-FEED-02` Polite Polling & Resilience**: Support HTTP conditional requests (`ETag`, `Last-Modified`), `304 Not Modified`, `301` URL migration (handling uniqueness collisions safely), `410 Gone`, `429` + `Retry-After`, `Cache-Control`, polling jitter, per-feed intervals, request timeouts, exponential backoff on failures, and per-domain rate limiting for article fetches.
- **`FR-FEED-03` Feed Health Monitoring**: Separate user intent (`active`/`paused`/`muted`/`unsubscribed`) from server health (`healthy`/`degraded`/`broken`/`gone`) and surface last successful fetch, HTTP error, consecutive error count, and staleness in a Feed Health view.
- **`FR-FEED-04` Full Content Extraction**: Fetch and extract clean article text from linked URLs on the backend whenever feasible, falling back cleanly to the RSS summary on paywall/403/failure.
- **`FR-FEED-05` Configurable Backfill Cap**: On new feed subscription or OPML import, ingest feed entries into the historical log, mark only the newest `N` items per feed (configurable, default `N = 10`) as `unread` and enqueue them for extraction/enrichment, and mark older backfilled items `expired` without auto-enrichment (manual enrichment remains available).
- **`FR-FEED-06` Per-Feed Configuration & Direct Curation Instructions**: Support per-feed expiration overrides, full-text toggle, standing **per-feed curation instructions** (`curation_instructions` — direct natural-language directives for the LLM such as *"look for topic X"*, *"prioritize deep technical postmortems"*, or *"skip sponsor roundups"*), and mini-research policies (`enabled`, `fetch_pdfs`, `guidance`, `max_hops`).

### 4.2 Selective Deeper Fetching ("Mini-Research")
- **`FR-RES-01` Primary-Source Detection & Triggers**: Detect when an RSS item is primarily commentary on or a pointer to an underlying primary source (PDF/arXiv paper, technical report, primary announcement), triggered via per-feed policy, link heuristics, or explicit user action ("dig deeper" / enabling `fetch_pdfs` on the feed).
- **`FR-RES-02` Extraction & Synthesis**: Extract clean text from supported primary sources (HTML and PDF) within strict safety guardrails and pass bounded excerpts to the local LLM to synthesize primary-source context alongside direct source links.
- **`FR-RES-03` Tunable Guardrails**: Enforce max hop depth (default `1`), max file size (e.g., 20 MB PDF / 5 MB HTML), max PDF page count (e.g., 50 pages), timeouts, allowed content types, and per-domain rate limits.

### 4.3 Local LLM Metadata, Curation & Clustering
- **`FR-LLM-01` Display Metadata**: Generate and persist per item: concise **TL;DR**, **2–5 key takeaways**, **LLM topic tags** (LLM-only in Phase 1; manual per-item tag editing deferred), **content depth/type** (`news-brief`, `deep-dive`, `paper-report`, `opinion`, `release-notes`, `discussion`), and **primary-source research context** (when triggered).
- **`FR-LLM-02` Curation Metadata (5 Calibrated Tiers)**: Generate a **5-tier relevance rating** (`1: Skip`, `2: Low`, `3: Worth a Look`, `4: High`, `5: Must Read`) plus a concise human-readable **"why" rationale**.
- **`FR-LLM-03` Deduplication & Story Clustering**: Detect cross-feed exact canonical-URL duplicates and cluster items covering the same underlying story/paper via versioned embeddings (with optional LLM confirmation on borderline matches). Support user "Split from cluster" corrections.
- **`FR-LLM-04` Inspectable & Versioned Prompt/Profile Config**: Provide user-editable Interest Profile and system/task prompt templates stored with version history, seeded safely from shipped defaults without clobbering user edits across upgrades.
- **`FR-LLM-05` Scheduled & Cron-Friendly Batch Processing**: Support pre-generating metadata ahead of reading time via either (a) the built-in background scheduler with configurable continuous or cron enrichment windows / quiet hours, or (b) an idempotent one-shot CLI/API batch command (e.g., `smartrss worker run-once`) suitable for external host `cron` or `systemd` timers that drains due polling/enrichment work and emits a structured timing summary.

### 4.4 Explicit Feedback, Direct Written Guidance & Evaluation
- **`FR-FB-01` Low-Friction Feedback & Written Feed Instructions**: Allow explicit item feedback (`thumbs_up`, `thumbs_down`, optional short reason/tag), **per-feed written instructions/feedback** (`feed_instruction`, e.g., *"look for topic X in this feed"* or *"ignore podcast recaps here"*, capturable inline while reading—including offline—as well as in feed settings), cluster split feedback (`split_cluster`), and feed research shortcuts (e.g., *"fetch PDFs here"* modeled as a feed config mutation + audit event). Users can review, archive/deactivate, or promote appended feed written instructions into the feed's standing `curation_instructions`, and optionally trigger re-enrichment of unread items for that feed.
- **`FR-FB-02` Direct Instruction Injection & Example Calibration**: Combine two complementary LLM steering signals in enrichment prompts: (1) **direct natural-language guidance**—injecting the feed's standing `curation_instructions` and active per-feed written feedback notes directly into a dedicated prompt section alongside the global Interest Profile (with feed-specific instructions taking precedence for that feed within system rubric/safety rules); and (2) **example-based calibration**—injecting bounded, diverse, relevant historical thumbs-up/down examples (prioritizing same-feed examples when available).
- **`FR-FB-03` Offline Relevance Evaluation**: Build a repeatable evaluation set from historical thumbs up/down feedback (recording the active prompt, model, and feed-instruction hash at feedback time) runnable via the opt-in `live_llm` suite to measure whether prompt, profile, feed-instruction, or model changes improve tier alignment.

### 4.5 Reading State, Bulk Actions, Archiving & Search
- **`FR-STATE-01` Item States & History**: Track `unread`, `read`, `expired`, and independent `is_starred` state per item per the state machine in [docs/data-model.md](data-model.md). Retain a permanent historical log of all ingested items, enrichments, clusters, and feedback.
- **`FR-STATE-02` Configurable Unread Expiration**: Automatically transition `unread`, unstarred items older than `effective_ttl` (measured from `fetched_at`) to `expired` using feed override → global default (30 days); `0` = never expire; starred items never expire.
- **`FR-STATE-03` Grouped Cluster & Bulk Read Actions**: Display exact duplicates and clustered stories as a single grouped entry (expandable to individual sources). Reading an item marks only that item read; provide 1-click **"Mark cluster read"** (expanded to explicit known item IDs) and bounded **"Mark feed / category / all / older-than-X read"** actions (scoped to `sync_seq <= N` or explicit IDs so unseen items are never marked read offline).
- **`FR-STATE-04` Connected & Detached Search**: Support full-text search across the full PostgreSQL archive (titles, extracted text, TL;DRs, takeaways, tags) when connected to the home LAN, and **local search over cached working-set items** when detached (with a clear UI indicator).

### 4.6 Distributed Sync & Detached Mode
- **`FR-SYNC-01` Bootstrap & Committed Delta Pull**: Clients initialize via `bootstrap` (working set: feeds, categories, active profile/settings, unread + starred + last 14 days read items + `watermark` + `instance_epoch`) and pull strictly commit-ordered incremental deltas via `sync/pull` with explicit tombstones and automatic resync on `instance_epoch` change.
- **`FR-SYNC-02` Detached Operation & Outbox**: When away from the home LAN, clients load reliably from their local origin, serve cached data, open external article/PDF links directly via the internet, and queue mutations persistently in an outbox.
- **`FR-SYNC-03` Offline vs. Online-Only Mutation Scope**:
  - **Supported Offline (Queued)**: Read/unread, star/unstar, bounded bulk mark-read, mark cluster read, split cluster, item feedback (`thumbs_up`/`thumbs_down`/reason), **per-feed written instruction/feedback notes** (append & archive `feed_instruction`), feed status (`active`/`paused`/`muted`/`unsubscribed`), feed category, feed expiration override, and feed `research_policy` toggles (e.g., `fetch_pdfs`).
  - **Online-Only (Require LAN)**: Adding new feeds, OPML import/export, editing full multi-line free-text blocks (`interest_profiles`, `prompt_configs`, standing `feeds.curation_instructions`), triggering on-demand mini-research/re-enrichment, and device pairing/revocation. *(Future enhancement: optimistic-versioned offline editing for full free-text blocks.)*
- **`FR-SYNC-04` Idempotent Push, Conflict Resolution & Rollback UX**: Every mutation carries `client_mutation_id` + `client_timestamp`. Server returns per-mutation outcome (`applied`, `superseded`, `rejected` with reason). Clients reconcile via per-field LWW with server clock-skew clamping and roll back + surface a clear toast/banner if any optimistic mutation is rejected.

### 4.7 Client Reading Experience
- **`FR-UI-01` Classic RSS + Smart Metadata Views**: Category/feed navigation, grouped cluster list with TL;DR/takeaways/depth badge/tags/5-tier relevance + "why"/research context, one-click external browser handoff, and keyboard shortcuts (`j`/`k`, `m`, `s`, `o`, feedback shortcuts).
- **`FR-UI-02` Flexible Sorting & Filtering**: Default relevance view sorts by **relevance tier descending, then newest first**; include **sort buttons/headers across item tables/lists** to re-sort quickly by relevance, date, feed, or depth, plus filters by category, feed, tag, depth, tier, and state (Unread / Starred / All / Expired).

### 4.8 Digests, Newsletters & Podcasts *(Approved 2026-12-02 by project owner; milestone `1h`, with `FR-DIG-09` noted for `1i`)*
Source: [digest support investigation](investigations/2026-12-02-digest-support.md), covering owner decisions §8.1 and §10.5 and experiments X-1 to X-4. A **digest** is one feed item that contains many sub-stories (**entries**), each with its own headline, text and outbound links. Examples are the Last Week in AI newsletter and podcast show notes, The Neuron, and TLDR.

- **`FR-DIG-01` Digest Mode Per Feed**:
  - **Content kind:** each feed has a content kind of `article` (the default), `digest` or `podcast`, which the owner sets in the Feeds tab and the feed CLI.
  - **Suggestions:** the server may *suggest* digest or podcast mode when recent items look like digests (many editorial links, repeated list or heading blocks, timestamp lines). It never changes the mode by itself.
- **`FR-DIG-02` Deterministic Entry Extraction**:
  - **Splitting:** for `digest` and `podcast` feeds, the server splits each item into ordered entries without using an LLM.
  - **Where the structure comes from:** the server uses the feed's HTML. If the feed carries only a teaser, it uses the fetched page's HTML, which is kept sanitised and size-capped for these feeds. Otherwise it uses the captured links.
  - **Entry fields:** each entry has:
    - a stable `entry_id`;
    - a section;
    - a headline;
    - its own text;
    - its editorial links, in source order, with exact URLs taken from the source;
    - an optional podcast timestamp;
    - a `sponsored` flag.
  - **Filtering:** sponsor blocks, the publisher's own links and boilerplate are flagged or dropped. Tracking parameters and access tokens are stripped from stored links.
  - **Caps:** entry and link counts are capped per item. Digest links aren't limited by the 30-link cap for articles.
- **`FR-DIG-03` Per-Entry Gist & Relevance Tier**:
  - **What the LLM produces:** a short gist and a relevance tier (1–5) for each entry. It uses the global Interest Profile and the feed's curation instructions.
  - **Trust boundary:** the LLM refers to entries only by ID and never writes URLs. Its output is validated so that every entry gets exactly one result.
  - **Scheduling:** the work is batched within the global LLM concurrency of `1` (`NFR-LLM-01`) and never blocks ingestion.
  - **Unchanged:** the digest item keeps its normal TL;DR and its overall tier.
- **`FR-DIG-04` Digest View**:
  - **Layout:** the reading pane has a Digest tab that lists entries by section. Each entry shows its headline, gist, tier badge, source domains as links, and podcast timestamp.
  - **Highlighting:** entries at or above a configurable threshold are highlighted. The default is **tier ≥ 4**. An "Only highlighted" filter is provided.
  - **Sponsors:** sponsor entries are hidden by default.
  - **Offline:** entries are synced metadata, so the view works detached (ADR 0005).
  - **Read state:** entries share the digest item's read state.
- **`FR-DIG-05` Per-Entry Dig Deeper**:
  - **What it runs:** "Dig Deeper" on an entry runs mini-research (`FR-RES-*`, `1f`) using only that entry's links. The feed's research policy and the existing guardrails apply (`NFR-SEC-02`, `NFR-SEC-03`).
  - **Result:** the result is attached to that entry.
  - **Podcast entries:** for these, Dig Deeper fetches the linked article and writes the entry's gist from it.
  - **Scope:** automatic research of entries is out of scope.
- **`FR-DIG-06` "Also in Your Feeds"**:
  - **When an entry is marked:** an entry is marked when one of its links matches the canonical URL of an existing item from another feed, or when its embedding similarity to that item reaches a threshold calibrated per model for entry-length text. The marker links to that item.
  - **Display only:** it never changes clusters.
  - **Filter:** a "hide stories already in my feeds" filter is provided.
- **`FR-DIG-07` Feed Discovery on Subscribe**:
  - **What is checked:** when the owner subscribes using a site URL, discovery also checks footer links and the known feed URL patterns of newsletter platforms (Substack, beehiiv, Ghost, Buttondown, WordPress).
  - **Safety:** every fetch uses `SafeHttpClient` (`NFR-SEC-02`).
- **`FR-DIG-08` Podcast Entries & Transcript-Ready Pipeline**:
  - **Timestamps and audio:** podcast entries keep their timestamps. The item keeps its audio `enclosure` URL, so an entry can link to the audio at that time.
  - **Pluggable text source:** the entry pipeline takes its text from a pluggable source (show notes in `1h`). A later transcript source can feed the same entries without a schema change.
- **`FR-DIG-09` Podcast Audio Transcription** *(superseded 2026-12-03 by §4.9 `FR-AUD-01`–`FR-AUD-11`)*: ~~Dig Deeper on a podcast entry may also download the episode audio and transcribe the relevant segment locally.~~ Replaced by transcribing the whole episode once (or using the publisher's transcript) and cutting each entry's window by its timestamp (`FR-AUD-07`).
- **Forward compatibility:** `entry_id`s stay stable across re-enrichment, so per-entry feedback and read state can be added later without changing the client's model of entries.
- **Non-goals for `1h`:**
  - per-entry votes, read state or stars;
  - automatic research of entries;
  - email ingestion and archive-page scraping;
  - audio transcription (`1i`, §4.9);
  - turning entries into separate items.

### 4.9 Podcast Audio & Transcripts *(Approved 2026-12-03 by project owner; milestone `1i`, with `1j` noted)*
Source: [audio and podcast investigation](investigations/2026-12-03-audio-podcast-support.md), covering owner decisions §9.1 and §9.2 and experiments X-A2 to X-A6 (§12). The `DP-*` and `X-A*` labels below refer to that investigation. An **audio item** is any item with a validated audio enclosure (`FR-DIG-08`). A **transcript** is a timestamped text of the episode, either parsed from the publisher's show notes or made locally.

- **`FR-AUD-01` Audio Items & "Transcribe Episode"** (DP-1, DP-10):
  - **Which items:** any item with a validated audio enclosure (`FR-DIG-08`) is an *audio item*, whatever its feed's content kind.
  - **The action:** the reading pane and the CLI (`smartrss audio transcribe <item>`) offer **"Transcribe episode"** on audio items.
    - It is online-only, like Dig Deeper (`FR-SYNC-03`).
    - It runs at interactive priority.
    - It is hidden when the feed's audio policy is `off`.
  - **Status:** the item shows the transcript's status: none, queued, downloading, transcribing, ready, or failed with a short reason.
  - **Re-transcribing:** when a transcript already exists, the action asks for confirmation. A failed re-transcription keeps the previous transcript.
- **`FR-AUD-02` Per-Feed Audio Policy** (DP-3):
  - **Modes:** each feed has an `audio_policy` with mode `off` or `on_demand` (the default). `1i` implements only these two; `auto` is reserved for `1j`.
  - **Where it's set:** Edit Feed, Add Feed, and the feed CLI.
  - **Offline:** changing the mode is an offline-capable feed mutation, the same as `research_policy.fetch_pdfs`.
  - **Audit:** every change, including the initial value when a feed is created or reactivated, writes exactly one `config_audio_policy_audit` row in the same transaction, using the `fetch_pdfs` audit pattern (`1g`, `GD-09`).
- **`FR-AUD-03` Publisher Transcripts First** (DP-16, investigation §12.1):
  - **Parsing:** when an audio item's show notes (feed HTML, or kept page HTML) contain a publisher transcript, the server parses it into the same transcript record without downloading audio or using the GPU. A publisher transcript is a transcript heading followed by timestamped, speaker-labelled paragraphs.
  - **What is kept:** the speaker labels and timestamps. The record is marked `source = publisher`.
  - **Markup:** the parser handles the observed markup styles: Substack, plain `<p><strong>` and `<span>`-wrapped. It rejects transcripts with non-monotonic timestamps or fewer than a configurable minimum number of words.
  - **When it runs:** parsing is cheap and automatic for every audio item whose feed policy is not `off`, including during `1h` reprocessing.
  - **Override:** "Transcribe episode" can still produce a locally made transcript, which then becomes current.
- **`FR-AUD-04` Audio Download & Cache** (DP-7, DP-9, X-A6):
  - **Fetching:** audio is fetched only through `SafeHttpClient`, in a new **streaming-to-file** mode.
    - SSRF re-validation on every hop and IP pinning, as today (`NFR-SEC-02`).
    - Audio-specific size, stall and wall-clock limits.
    - The file is written to the audio cache volume, never buffered whole in memory.
  - **Content type:** `audio/*`, `application/octet-stream` and `binary/octet-stream` are accepted *only* when the first bytes match a supported container: MP3 (ID3 or frame sync), MP4/M4A, or Ogg.
  - **Analytics prefixes:** known analytics redirect prefixes are stripped before fetching. The list is configurable. The original enclosure URL is kept on record.
  - **Cache rules:**
    - Audio is kept for a configurable number of days (default **14**) under a total cap (default **20 GB**), with least-recently-used eviction.
    - A starred item keeps its audio while starred.
    - An expired item's audio is evicted right away.
    - Downloads are refused below a free-space floor.
  - **Backups:** audio is a rebuildable cache, **excluded from backups**. Losing it never loses a transcript.
- **`FR-AUD-05` Local Transcription** (DP-2, DP-4, DP-11, DP-13, DP-14, X-A2, X-A3):
  - **The adapter:** transcription runs as worker stages (`fetch_audio`, `transcribe_audio`) through a `TranscriberAdapter`. The adapter calls a host-native `whisper.cpp` `whisper-server`, or an equivalent, at a configurable URL that may be on another LAN host.
  - **Default engine:** `large-v3-turbo-q8_0` with Silero VAD.
  - **No content-derived prompts:** prompts must not be seeded from feed content by default (X-A3: seeding copied timestamps into the text and caused loops).
  - **Audio before the engine:** it is decoded to 16 kHz mono PCM in the isolated subprocess (`NFR-SEC-05`) before the engine sees it.
  - **Output:**
    - segments with start and end times and text;
    - no speaker labels (DP-13);
    - in the feed's configured language (default `en`, DP-14).
  - **Provenance recorded on each transcript:** engine, model, the `whisper.cpp` build or commit, VAD on or off, language, audio duration, wall time and a quality flag (for example, repeated-segment loops).
  - **Scheduling:**
    - transcription holds the **global LLM slot** (`NFR-LLM-01`), so it never overlaps LLM inference (X-A2);
    - user-triggered work runs at interactive priority;
    - when the transcriber is unreachable, jobs are released without using attempts, and the backlog is never dead-lettered (the same outage rule as `1d` `Q-4`).
- **`FR-AUD-06` Transcript Storage & Lifecycle** (DP-7, investigation §6.2):
  - **Where and how:** transcripts are stored in PostgreSQL (`item_transcripts`), versioned with one current transcript per item. They are included in backups and covered by the restore drill.
  - **Expiry:** transcripts are kept when their item expires (permanent history).
  - **Bounds:** size is bounded: segment count and characters per transcript are configurable, with defaults that fit a four-hour episode.
- **`FR-AUD-07` Transcript-Grounded Digest Entries** (DP-1 U1, DP-5, X-A4, X-A5):
  - **Windows:** for podcast entries with timestamps, a `TranscriptDigestSource` (the `1h` hook) cuts each entry's transcript window: from a configurable pad before its timestamp (default 10 s) to the next entry's timestamp, capped at a configurable word count (default 900).
  - **Gists:** the gist is rewritten from the window, with `text_source` and `gist_source = transcript`.
  - **Names:** the show-note headline is the authority for names, and the gist is labelled as coming from the audio (X-A4: transcription errors on names reach gists).
  - **Dig Deeper:** Dig Deeper on a podcast entry uses an existing transcript. When there is none and the feed's policy isn't `off`, it starts transcription automatically, using a publisher transcript first if one exists. It then rewrites the gist when the transcript is ready (DP-5).
  - **No timestamps:** entries without timestamps are unchanged in `1i`.
- **`FR-AUD-08` Transcript Search & View** (DP-1 U4/U6, DP-6, DP-8):
  - **Search:** the server's full-text search covers transcript text, with a filter for "has transcript".
  - **What syncs:** clients sync only summary fields: `has_transcript`, source (publisher or local), word count, language and status.
  - **Full text:** it is fetched on demand (`GET /api/v1/items/{id}/transcript`, online) and cached on the client only for transcripts the owner opens.
  - **The view:** the reading pane shows a Transcript view of timestamped paragraphs, with speaker names when the publisher provided them. Each timestamp links to `enclosure_url#t=…`, which opens externally; there's no in-app player (DP-6).
  - **Detached:** search covers only the transcripts already cached, and the UI says so.
- **`FR-AUD-09` Configurable Audio & Transcription Settings** (owner request, 2026-12-03). Every limit, default and switch in `FR-AUD-*` is configurable, at one of three levels:
  - **Level 1, infrastructure (environment only, never through the API, the same rule as the `1d` LLM endpoint settings):**
    - the transcriber runtime and base URL, optional API key, and engine and model names;
    - the audio cache path;
    - *hard ceilings* that the other levels cannot exceed: maximum file size, maximum episode duration, maximum cache size.
  - **Level 2, app settings (Settings → "Audio & Transcripts" card, plus `smartrss audio config get|set`; online-only edits, synced to clients for display):**
    - a global audio switch;
    - audio retention days and cache cap;
    - free-space floor;
    - per-file size, duration, stall and wall-clock limits;
    - VAD on or off;
    - the default language;
    - the analytics prefix list;
    - whether publisher transcripts are preferred;
    - publisher-transcript minimum words;
    - transcript window pad and word cap;
    - the transcript-tier switch (`FR-AUD-10`).
  - **Level 3, per feed:** `audio_policy` (mode, language, and an optional retention override).
  - **Validation:**
    - every setting has a documented default and validated range;
    - values outside a range are rejected, never clamped silently;
    - level 2 and 3 values above a level 1 ceiling are rejected with a message naming the ceiling.
  - **Taking effect:** changes apply to new jobs without a restart.
  - **Visibility:** health and the Settings card show the *effective* values and where each comes from (default, environment, app setting or feed).
- **`FR-AUD-10` Tier Evaluation Before Transcript Tiers Drive Highlighting** (DP-17, X-A4):
  - **The default:** transcript-grounded entries update the gist, but the entry's relevance tier stays the headline-based tier while the `digest_transcript_tiers` setting is off (the default).
  - **The evaluation:** the `1g` evaluation harness gains a digest-entry mode. It compares headline-based and transcript-based tiers against the owner's ratings of a sample of entries, and reports agreement and the change in the share highlighted.
  - **Turning it on:** the owner turns transcript tiers on after reviewing the report.
- **`FR-AUD-11` Audio Observability** (`NFR-OPS-01`):
  - **Stage metrics:** `fetch_audio` and `transcribe_audio` record bytes, audio duration, wall time, real-time factor and GPU-seconds, appearing in the pipeline metrics, per-feed cost rollups and `pipeline_runs`.
  - **Health:** health shows transcriber connectivity, engine, model and build; cache usage against the cap; and the transcript backlog.
- **Non-goals for `1i`:**
  - **Deferred to `1j`:** automatic transcription, the GPU budget, whole-episode summaries and chapters.
  - **Deferred (DP-6):** an in-app audio player, serving audio to clients, and offline audio. Offline audio would need an ADR 0005 revision.
  - **Not now:** speaker identification for local transcripts (DP-13), and languages other than English as tested defaults (DP-14).
  - **No separate service:** no separate audio service or repository (DP-2). An ADR records the transcriber boundary at design time.
  - **No transcript-only search on detached clients**, beyond transcripts already opened.

### 4.10 Model Selection & Evaluation *(Approved 2026-12-05 by project owner; milestones `1k` and `1l`)*

From the [model selection and evaluation investigation](investigations/2026-12-05-llm-model-selection-and-evaluation.md) (owner decisions R1–R4 and Q-A–Q-G). The chat model and one context length become choosable from a curated catalog, with GPU-fit estimates for the 96, 32 and 16 GiB tiers. Candidate models are evaluated with objective checks, a local faithfulness classifier, a blind A/B in the app, and a larger model as judge. The 2026-12-05 X-L0 bake-off found `qwen4:35b-a3b` a safe drop-in but not shown better than `qwen3.5:35b-a3b-q8_0`, so production stays on `qwen3.5` until `1l` decides.

**Milestone `1k`: Model Catalog and Settings**

- **`FR-MOD-01` Model catalog** (R1):
  - A checked-in catalog of chat models, generated from `~/source/2604` (`model_meta.json`, `model_tiers.tsv`) by a script, then curated by hand.
  - Each entry has:
    - its name and family;
    - weight size and KV cost per 1K tokens;
    - trained context;
    - supported runtimes and how to disable thinking;
    - status (`vetted`, `experimental` or `retired`, with a date);
    - the GPU tiers it is recommended for;
    - a link to its last evaluation report;
    - informational public links ([investigation §5.1](investigations/2026-12-05-llm-model-selection-and-evaluation.md#51-public-ratings-useful-for-picking-candidates-not-for-deciding)). These are never used to make decisions.
  - The script fails loudly when an entry is missing size or KV data.
- **`FR-MOD-02` Discovery and fit:**
  - SmartRSS lists the chat models the runtime reports as installed. Catalog entries come first, and anything else is labelled `unvetted`.
  - For each model and context it shows an **estimated memory need** and compares it with the **GPU budget**. The estimate is weights plus KV at the context, plus co-resident models (the embedder, and the transcriber when it shares the GPU), plus headroom. The budget is `LLM_GPU_BUDGET_GIB`, or the detected value.
  - Each model shows as *fits*, *tight* or *does not fit*.
  - `smartrss llm models` prints the same list.
- **`FR-MOD-03` Model and context settings** (R4, Q-B):
  - **Level 1, environment (unchanged plus ceilings):**
    - runtime, base URL and API key;
    - the embedding model;
    - `LLM_GPU_BUDGET_GIB`;
    - `LLM_MAX_NUM_CTX` (replacing the hard-coded 65,536).
  - **Level 2, app settings** (a "Model" card in Settings plus `smartrss llm config get|set`; online-only edits):
    - `chat_model`: only models that are installed and do not fall in *does not fit*. *Tight* asks for confirmation.
    - `num_ctx`: one value, between 2,048 and the smallest of `LLM_MAX_NUM_CTX`, the model's trained context, the server's `n_ctx` (on llama.cpp) and the largest that fits.
  - **Precedence** (documented once): active prompt-config `model_override` → app setting → environment. The design may fold `model_override` into the app setting.
  - **Taking effect:** changes apply to new LLM jobs without a restart. Running jobs finish with the model they started with.
  - **Audit and rollback:** each change writes an audit row. "Revert to previous" is one action.
  - **Health and the card** show the effective model and context and where each comes from.
  - **No pulling or deleting** models through the API or UI.
- **`FR-MOD-04` Prompt budgets scaled to the context:** the article, research-excerpt and calibration budgets, and the digest batch size, scale with the effective `num_ctx`. The constants become floors. Behaviour at 8,192 is unchanged (a regression test pins it).
- **`FR-MOD-05` Optional re-enrichment after a change:** after a model change, Settings offers "re-enrich unread items" (all feeds or one feed, with a count and time estimate), reusing the `1g` re-enrichment path. It never happens automatically.
- **`FR-MOD-06` Presets for each GPU tier** (R2): the catalog names a recommended model and context for the 96, 32 and 16 GiB tiers. `make setup` and `smartrss llm models --suggest` propose the preset for the detected or configured budget.

**Milestone `1l`: Model Evaluation**

- **`FR-EVAL-01` Frozen bake-off dataset:**
  - `smartrss eval bakeoff-export` writes a portable dataset of recent items, stratified by feed, content kind and depth. Digests are included.
  - It needs no labels.
  - Every candidate is scored on the same frozen input.
  - By default each case uses the calibration examples production would use at that time (Q-G), so the comparison is like-for-like. `--calibration off` is an option.
- **`FR-EVAL-02` Objective bake-off** (`smartrss eval bakeoff --models a,b[,c]`):
  - It reuses the `1g` zero-mutation runner and the `LOCK_LLM_SLOT` rules: `--exclusive` runs, or yielding to production work.
  - It reports, for each model, the [investigation §6.1](investigations/2026-12-05-llm-model-selection-and-evaluation.md#61-e-1-objective-bake-off-no-labels) metrics:
    - validity (including the digest ID contract and invented URLs);
    - behaviour, including tier agreement with the current model and a **self-consistency noise floor** from re-running the current model;
    - cost (latency, tokens per second, load time, peak memory, and **headroom against the measured daily volume**).
  - `eval compare` extends to bake-off reports.
- **`FR-EVAL-03` Faithfulness classifier:**
  - An opt-in compose profile (`eval`) runs HHEM-2.1-open on the CPU and scores TL;DR and takeaways against the source text.
  - Long sources are chunked. The model version is pinned and recorded in the report.
  - The production images and dependencies don't change.
- **`FR-EVAL-04` Blind A/B in the app:**
  - A trial names one candidate model and a daily shadow quota (default 10 items, configurable, default off).
  - Shadow enrichments are stored as non-current `item_enrichments` rows tagged with the trial. They are never shown in normal reading and never become current.
  - An online-only **Compare** view shows the current and candidate results in random order with the models hidden.
  - The owner votes A, B, "same" or "both bad", and can also pick the better tier.
  - Votes are stored, and the report shows the win rate with a 95 % interval.
  - A tier pick also records an ordinary feedback label, so the `1g` dataset grows.
- **`FR-EVAL-05` A larger model as judge:**
  - A pairwise judge (default `qwen3.5:122b`, configurable, 96 GiB tier only) scores faithfulness and usefulness against the source, in both orders, with a fixed versioned rubric.
  - It runs only in exclusive windows.
  - Its verdicts count toward a decision only after its agreement with HHEM and with the owner's A/B votes reaches the threshold (default κ ≥ 0.6).
- **`FR-EVAL-06` Decision record:**
  - Promoting a model to `vetted` or `recommended` for a tier follows the [investigation §6.4](investigations/2026-12-05-llm-model-selection-and-evaluation.md#64-decision-rule-lean-for-owner-approval) rule.
  - The record lists the reports used (bake-off, HHEM, A/B, judge), and the catalog entry links to it.

- **Non-goals for `1k` and `1l`:**
  - **No model management from the UI or API:** pulling, deleting or naming arbitrary weights stays a host-side CLI task (`NFR-SEC-06`).
  - **Embedding and transcription models stay environment and CLI settings** (R4). Changing the embedding model still means re-embedding and recalibrating `1e` thresholds.
  - **One context length only.** A separate long-call context arrives with `1j` (Q-B).
  - **No automatic re-enrichment** after a model change (`FR-MOD-05`).
  - **Public ratings are informational only.** They never decide a promotion (`FR-MOD-01`, `FR-EVAL-06`).
  - **No owner labelling session** as an evaluation source (R3). Owner judgment comes from the blind A/B.

### 4.11 Vacation Mode — Server Handoff (Step 1) *(Draft — In Design Review 2027-01-01; pending project owner approval)*

From the [vacation mode investigation](investigations/2026-12-30-vacation-mode.md) (owner decisions `Q1`–`Q8`, rehearsal §7.1–§7.3, risks `V-1`–`V-7`, fetch control §5.1) and proposed [ADR 0009](decisions/0009-single-active-server-vacation-handoff.md). During a planned trip away from the home LAN, the user hands the single active SmartRSS server role from the home server to a capable vacation laptop running the normal SmartRSS stack on loopback, then hands it back on return.

- **`FR-VAC-01` Single-Active-Server Role & Freeze Guard (`V-1`, `Q5`)**:
  - Persist server role (`active` | `frozen`), server mode (`home` | `vacation`), `handoff_id`, `return_freeze_id`, `frozen_at`, and `frozen_at_seq` in PostgreSQL (`sync_state`) alongside a durable `handoff_events` audit log.
  - Strictly one server is `active` at any time; no second vacation server is permitted (`Q5`).
  - While a server is `frozen`, all API mutation endpoints (`POST`/`PUT`/`PATCH`/`DELETE`), synced writes (`SyncLogWriter`), non-synced API writes (`FOR SHARE`), worker job claims/scheduler ticks/reaper sweeps/`run-once` runs, and default-deny CLI write commands refuse writes deterministically (API returns HTTP `503` with `error_code = "server_frozen"` without leaking `handoff_id` unauthenticated; `worker run-once` skips cleanly with exit `0`; `make up` / `setup-server.sh` skip backfills and never unfreeze or silently migrate a frozen database). Read-only `GET` endpoints (including `/api/v1/health`, `/api/v1/sync/pull`, `/api/v1/sync/bootstrap`, search, transcripts, and System Health) continue to operate without mutating `devices.last_seen_at` or `sync_state`.
- **`FR-VAC-02` Explicit Handoff, Verified Atomic Return, Cancel-Return & Emergency Reclaim**:
  - **Departure (leave)**: Stop both `worker` and `api` (refusing if a cron `LOCK_RUN_ONCE` run is active; restarting previously running services if freeze refuses), freeze home (confirming zero running jobs), snapshot home's machine-local settings (`V-5`), produce a mode-`0600` database dump plus a SHA-256/version/schema/embed-model manifest (`V-6`, with `export-leave` to re-export if dumping fails after freeze), restart `api` read-only, then on the laptop restore into a staging DB (idempotently completing Step 5 if re-run for the same active `handoff_id`, and refusing to overwrite a different trip or frozen vacation DB), clear DB model/context overrides to inherit the laptop's `.env`, default `fetch_mode` to `manual` (`Q7`), rotate `instance_epoch`, and activate as `server_role = 'active'`, `server_mode = 'vacation'`.
  - **Return, Cancel-Return & Rollback**: Stop `worker` and `api` on the laptop, freeze (minting a fresh `return_freeze_id`), and export the return dump. Support `cancel-return` (re-activating a frozen vacation laptop and deleting local return dumps if the trip extends or home is unavailable) and `export-return` (re-exporting a dump from an already-frozen laptop). On home, display the freeze timestamp and prompt for confirmation, verify `server_role = 'frozen'`, matching `handoff_id` and `return_freeze_id`, and `current_seq == frozen_at_seq`, restore into a **new** PostgreSQL database, verify schema/durable tables/`pgvector`, restore home's saved per-machine settings, rotate `instance_epoch`, activate as `home`, and swap the new database into place while keeping the pre-return home database for rollback (interruption-safe `rollback` and `resume-aborted-return --confirm-laptop-still-frozen`, `cleanup-rollback`, and post-return / post-reclaim `wipe-laptop`). Interrupted activations, returns, rollbacks, and resumes at any step are safely retryable without data loss.
  - **Emergency reclaim**: If the laptop is lost or broken, home can reclaim `active` status (keeping its existing `instance_epoch` per `VM-Q3`, retaining all pre-departure history, offering/supporting laptop device token revocation, and recording the abandoned `handoff_id` as `reclaimed` so any later return attempt using the old handoff is refused).
- **`FR-VAC-03` Zero-Loss Pre-Push Epoch Safety & Read-Only Other Clients (`V-2`, `Q8`)**:
  - `POST /api/v1/sync/push` requires `expected_epoch` (`v1.1+`; un-upgraded `1.0.*` clients receive `422` and halt cleanly without quarantining their outbox); when `expected_epoch != sync_state.instance_epoch`, the server rejects the entire batch atomically with HTTP `409` (`error_code = "epoch_mismatch"`) before evaluating any mutation, preventing `entity_not_found` or `epoch_mismatch` drops when a client switches server addresses or reconnects after return.
  - While home is `frozen`, other clients enter a read-only `server_frozen` state (`Q8`): they continue reading and pulling deltas up to `frozen_at_seq`, disable online-only actions, and keep all offline-capable local changes (read/unread, star/unstar, bulk mark-read, split cluster, feedback, feed notes, feed field toggles) queued untouched in the local outbox without errors or quarantine.
  - After home returns and rotates `instance_epoch` (or reclaims), queued changes on those clients are preserved across both `409 epoch_mismatch` and bootstrap-induced epoch changes (`prepareOutboxForRestore` rewriting scoped bulk mark-reads up to the existing `5,000`-item restore cap `P-11-F1` into chunked `scope = 'items'` so new vacation articles are never marked read, clearing larger `> 5,000`-item scoped bulk reads with an informational notice + streaming `bootstrap`) and then flushed using normal per-field LWW / two-stage feedback merge (`docs/data-model.md` §5.2).
- **`FR-VAC-04` Server-Wide Fetch Control (`§5.1`, `Q7`)**:
  - Provide a synced, restart-persistent server-wide `app_settings.fetch_mode` with three values: `auto` (default on home), `manual` (default on vacation activation, `Q7`), and `off`.
  - `fetch_mode` governs **all** outbound internet fetching (`poll_feed`, `extract_content`, `mini_research`, `fetch_audio`, and online feed discovery) while local LLM enrichment, embedding/clustering, local transcription of already-cached audio, expiration, reading, and syncing continue uninterrupted.
  - Provide an explicit **"Fetch now"** action (UI, REST API, and CLI) that runs the connectivity check first, reports `"no internet"` / `"captive portal"` without penalizing feeds, and triggers a time-bounded manual fetch wave (`poll_feed` plus re-authorizing all queued outbound jobs including interrupted extractions, user-requested Dig Deeper, and Transcribe requests). Interrupted manual waves and interactive requests are invalidated on sleep/restart or connectivity loss so they never auto-resume later on unexpected Wi-Fi, while re-clicking or clicking `"Fetch now"` cleanly re-authorizes them.
  - Persist and display separated `last_fetch_at` (updated only on confirmed `2xx`/`304` poll success), `last_fetch_attempt_at`, live `"Fetching…"` wave progress, and wave-settled `last_fetch_outcome` (`ok` | `partial` | `failed` | `no_internet` | `captive_portal`, plus short error/count detail) in the client UI.
- **`FR-VAC-05` Connectivity Check & Bad-Network / Captive-Portal Tolerance (`V-4`, `VM-Q2`)**:
  - Check internet connectivity via a dedicated `SafeHttpClient(max_redirects=0)` against configurable lightweight probe endpoints (defaulting to two independent HTTPS `204` endpoints: Cloudflare and Google). Per `VM-Q2`, in **`home` mode** probe **only after a fetch fails** (and on explicit `"Fetch now"`), issuing zero probe requests while home feeds succeed; in **`vacation` mode** probe before dispatching scheduled polls as well as on `"Fetch now"` and on failure.
  - Before counting any network-path failure (`SafeHttpError` including `SSRFBlockedError` and `TooManyRedirectsError`, non-2xx statuses other than `304`/`410`/`429` such as `511`/`403`, or malformed feed XML), run a coalesced forced connectivity check. When internet connectivity is absent or intercepted by a captive portal, release outbound jobs without consuming attempts, skip feed error accounting (`consecutive_errors` and `health_state` unchanged; no exponential backoff penalty), and resume cleanly once connectivity returns.
- **`FR-VAC-06` Per-Machine LLM & Runtime Settings Preservation (`V-5`, `Q3`)**:
  - Save home's machine-local DB overrides (`llm_chat_model`, `llm_num_ctx`, `fetch_mode`) at freeze and restore them automatically on return so a smaller laptop model (e.g. `gemma4:26b`, `Q3`) never leaks back to home and home's 96 GiB model never overflows the laptop's 32 GiB GPU.
  - Auto-pause any active `model_ab_trials` row on vacation activation (`pause_reason = 'vacation_handoff'`), record handoff transitions in `llm_config_audit` as revert-history boundaries so `"Revert to previous"` never crosses machines, and verify matching `LLM_EMBED_MODEL` between home and laptop before activation.
- **`FR-VAC-07` Vacation Mode Client UI Indicators**:
  - Display a clear **"Vacation server"** badge in the TopBar and System Health header whenever connected to an active server with `server_mode = 'vacation'`.
  - Display a non-error mode-aware frozen status pill (`"Frozen (Read-Only)"`) and banner (`Home server` vs `Vacation server`) whenever connected to a server with `server_role = 'frozen'`.
  - Surface the active `fetch_mode`, **"Fetch now"** button, live `"Fetching…"` state, and truthful `last_fetch_at` / outcome in the TopBar (whenever `server_mode = 'vacation'` or `fetch_mode != 'auto'`), Settings, and System Health.

- **Non-goals for Vacation Mode Step 1:**
  - **Home collector (`Q6`, Step 2 / Option C)**: Home does not poll or collect articles while frozen; revisit after a real trip.
  - **Unplanned trips (`Q4`)**: Departure requires an explicit handoff on the home LAN; revisit alongside Step 2.
  - **Multiple simultaneous vacation servers (`Q5`)**: Strictly one active server at a time; other devices remain detached or read-only clients.
  - **VPN or public internet access (`Q1`)**: The no-VPN / no-public-internet non-goal remains unchanged.
  - **Different embedding models across machines**: Home and laptop must share `LLM_EMBED_MODEL` so `pgvector` clustering stays in one vector space.

## 5. Non-Functional Requirements

### Security & Isolation
- **`NFR-SEC-01` Per-Device LAN Authentication**: Require one-time device pairing code → revocable per-device bearer token on all API endpoints except pairing/health; enforce strict `Host` header allow-list, CORS allow-list, and JSON-only mutation endpoints to prevent unauthorized LAN access, CSRF, and DNS rebinding ([ADR 0006](decisions/0006-lan-security-ssrf-and-content-isolation.md)).
- **`NFR-SEC-02` SSRF Prevention**: All server-side fetchers (feed polling, full-text extraction, mini-research) validate resolved DNS IPs on initial request and every redirect hop, rejecting loopback/private/link-local/CGNAT/Docker ranges and non-HTTP(S) schemes, and pin the resolved IP for the connection.
- **`NFR-SEC-03` Content & Parser Safety**: Sanitize feed HTML with DOMPurify, enforce a strict SPA CSP, render LLM outputs safely, delimit untrusted article/PDF text in LLM prompts, and run HTML/PDF parsing in a resource-bounded isolated subprocess/container.
- **`NFR-SEC-04` Restricted Host-LLM Binding**: Host-native `Ollama`/`llama.cpp` must be bound to the Docker bridge IP or restricted via host firewall to the Docker subnet (never unrestricted `0.0.0.0`).
- **`NFR-SEC-05` Audio Safety & Transcriber Binding:**
  - **Decoding:** audio is decoded only in the resource-bounded isolated subprocess. It has no network access, limits on CPU, memory and wall time, and an allow-list of containers and codecs (MP3, AAC/M4A, Ogg/Opus).
  - **Untrusted text:** transcripts are untrusted text. They are delimited in prompts (`NFR-SEC-03`) and rendered as plain text.
  - **Network exposure:** the transcriber is bound like the LLM (`NFR-SEC-04`): the Docker bridge, or a firewall-restricted host port, never an unrestricted `0.0.0.0`.
  - **Who can fetch audio:** the cache volume is never served to clients in `1i`.
- **`NFR-SEC-06` Model choice boundary:**
  - The API can only select among models the runtime already has. It can't pull, delete or name arbitrary weights.
  - Model and context changes need an authenticated, paired device. They are audited and rejected when they break any level 1 ceiling.
- **`NFR-SEC-07` Vacation Server Loopback Binding & Dump Hygiene (`V-3`, `V-7`, `VH-13`, `VH-14`)** *(Draft — In Design Review 2027-01-01)*:
  - The `web` service publishes on configurable `${LAN_BIND_ADDR:-0.0.0.0}:${LAN_PORT:-8080}:80`. Vacation mode requires a loopback bind address (`127.0.0.1` or `::1`), Docker Engine `>= 28.0.0` (older Docker engines allowed same-segment LAN hosts to reach loopback-published ports), loopback-only `ALLOWED_HOSTS`/`CORS_ALLOW_ORIGINS`, host-native Ollama bound to the Docker bridge (never `0.0.0.0`, `NFR-SEC-04`), and post-start port-binding verification so plain-HTTP SmartRSS is never exposed on untrusted Wi-Fi.
  - Handoff dumps and manifests are written atomically at mode `0600` inside a mode-`0700` directory, never place credentials in command-line arguments (`S3`), recommend full-disk encryption (LUKS) on the vacation laptop, delete transfer dumps automatically immediately after verified activation or return (`V-7`), provide a `wipe-laptop` command to remove the laptop's frozen database volume once return is confirmed, and support revoking a lost laptop's device token on `reclaim`.

### Sync, Performance & Reliability
- **`NFR-SYNC-01` Gap-Free Sync**: Concurrent server transactions must never cause `sync/pull` to skip or duplicate records; backup restores must safely trigger client resync via `instance_epoch`.
- **`NFR-SYNC-02` Latency & Throughput**:
  - New ingested items become visible to connected clients within **2 minutes** of the poll that fetched them, regardless of whether LLM enrichment has completed.
  - Flushing an offline outbox of **500 mutations** completes in under **5 seconds** on the home LAN.
  - Detached client reloads cleanly offline with zero lost outbox mutations (`navigator.storage.persist()` requested on startup).
- **`NFR-LLM-01` Local LLM Resilience & Capacity**:
  - Configurable chat & embedding models (optimized for fast MoE models on Ryzen AI Max+ 395 / 128 GB); runtime-specific `LLMAdapter` supporting both `Ollama` and `llama.cpp`.
  - Global LLM concurrency = `1`, priority queueing (interactive > steady-state > backfill), configurable scheduling modes (continuous, built-in cron windows / quiet hours, or external cron via `worker run-once`), pause toggle, and non-blocking graceful degradation if the LLM server is offline.
- **`NFR-AUD-01` Transcription Capacity:**
  - **Speed:** a 100-minute episode is transcribed in **≤ 5 minutes** on the target host. Measured on the PRO 495: about 2.5 minutes with VAD.
  - **Never blocking:** ingestion and sync never wait on audio work.
  - **Enrichment:** enrichment is delayed only while a transcription holds the LLM slot.
  - **Confirm on the target:** this is to be re-measured on the 395 (X-A1).
- **`NFR-OPS-01` Packaging, Backups, Observability & Performance Tuning Metrics**:
  - Docker Compose deployment (`web`, `api`, `worker`, `db`) on Ubuntu.
  - Nightly local `pg_dump` with 14-day retention, optional simple `rsync`/SSH copy hook to another LAN host, OPML/config export, and a documented/tested restore drill.
  - Built-in System Health & Pipeline Metrics view (plus structured CLI/JSON output for cron logs) exposing: feed health, job queue depth/dead-letters, LLM startup connectivity, **per-stage latency distributions (`p50`/`p95`/`avg`/`max`) and failure rates** (`poll_feed`, `extract_content`, `cluster_item`, `mini_research`, `enrich_item`), **end-to-end item readiness lag** (`fetched_at` → `enriched_at`), **LLM phase timings & throughput** (`prompt_eval_ms`, `generation_ms`, tok/s, prompt/completion tokens, parse-retry rate by model/prompt), **per-feed processing cost rollups** (items/day, avg stage time, daily GPU seconds), and **batch/cron run history** (`pipeline_runs`) so schedules, models, and feed policies can be fine-tuned quantitatively.
- **`NFR-OPS-02` Guided First-Time Server Setup & Headless Feed Administration** *(Approved 2026-11-27, from `E-09`/`E-11`)*:
  - Provide an idempotent, re-runnable single-command server bootstrap (`make setup` / `scripts/setup-server.sh`) that takes a fresh Ubuntu LTS host with Docker installed to a running, migrated, health-checked SmartRSS server—generating a mode-`0600` `.env` atomically (only if absent; never overwriting an existing `.env` or running `sudo` unattended), rebuilding all required images regardless of worker mode, starting Docker Compose, optionally installing a `systemd` user timer in cron mode, optionally seeding feeds from an OPML file, and printing a fresh pairing code plus the exact laptop client install command.
  - Provide an in-container headless feed administration CLI (`smartrss feeds add|list|import-opml|export-opml`) sharing validation and sync semantics with the REST API, and export a mode-`0600` OPML portability snapshot (subscriptions and categories; `pg_dump` remains authoritative for feed status and per-feed settings) alongside nightly `pg_dump` backups in `scripts/backup.sh` with matching retention rotation.
- **`NFR-OPS-03` Transcriber Setup & Pinning** (DP-15):
  - **Setup:** the setup documentation and `make setup` cover installing and checking a pinned `whisper-server` (commit and model files), with a `systemd` user unit like the client runner.
  - **Health check:** `smartrss audio health` checks connectivity and reports the engine and model versions.
- **`NFR-OPS-04` Evaluation must not starve production:**
  - Shadow enrichment counts against the LLM slot like normal work and stops when the pending queue is above a threshold.
  - Judge runs and `--exclusive` bake-offs log the pause at the start and at the end.
- **`NFR-OPS-05` Handoff Version Parity, Sleep/Offline Resilience & Round-Trip Verification (`V-4`, `V-6`, `VM-Q1`)** *(Draft — In Design Review 2027-01-01)*:
  - Both leave and return handoffs require exact matching SmartRSS release versions (`smartrss.__version__`), matching Alembic schema heads, valid SHA-256 dump checksums, and matching `LLM_EMBED_MODEL` before restoring (`V-6`, `VM-Q1`).
  - The worker detects host suspend/resume wall-clock jumps (`>= 30 s` ahead of monotonic clock) on supervisor ticks, before every reaper pass, and before job error handling; recycles stale pooled HTTP connections (`L11`); invalidates cached connectivity and in-progress manual fetch authorizations; caps pre-sleep `pipeline_runs` window durations; and preserves attempts on sleep-interrupted jobs.
  - Automated tests prove a full round-trip (handoff, return, cancel-return, emergency reclaim, and interrupted activation/return/rollback, including an end-to-end two-project Compose `vacation.sh` run via `make test-vacation-docker`), laptop sleep/resume recovery, offline/poor-Wi-Fi/captive-portal tolerance (plus zero probes on healthy home polls per `VM-Q2`), and read-only other-client queued replay across return, supplemented by a pre-trip real-hardware rehearsal.

## 6. Milestones / Phasing

### Phase 1 — Ubuntu Server & Local-First Laptop Client (Vertical Slices `1a`–`1i`; `1j` noted; `1k`–`1l`)
| Milestone | Scope | Key Exit / Acceptance Criteria |
| :--- | :--- | :--- |
| **1a — Backend Foundation, Auth, Polling & Extraction** | Docker Compose (`db`, `api`, `worker`), Alembic migrations, Postgres job queue (dedupe, leases, reclaim, leader lock) + cron-friendly `worker run-once` batch CLI + `stage_metrics`/`pipeline_runs` timing capture, device pairing auth + `Host`/CORS, polite polling + feed health + OPML, SSRF-safe & isolated full-text extraction, backfill cap (`N=10`), expiration sweeper, backup script. | Real-Postgres integration tests & SSRF/auth/backoff/expiration/batch-idempotency invariants pass (`>= 90%` core coverage); 25 real feeds poll and extract cleanly via daemon or `worker run-once` with recorded per-stage timings. |
| **1b — Server Sync Engine, Conflict Resolution & Search** | `sync_state`/`sync_changes` commit-ordered watermark, `bootstrap` snapshot, `instance_epoch`, idempotent `sync/push`, per-field LWW merge + clock-skew clamping, bounded bulk mark-read, PostgreSQL FTS. | Concurrent-commit `sync_seq` test, `hypothesis` conflict convergence tests, 500-mutation flush benchmark (`< 5s`), and DB restore-epoch drill all pass. |
| **1c — Local-First Ubuntu Reader UI & Detached Mode** | Localhost-served React + TypeScript + Dexie.js SPA, device pairing UI, Service Worker offline shell, `navigator.storage.persist()`, persistent mutation outbox + rejection rollback UX, classic 3-pane/list reader with sort buttons, detached local search, DOMPurify + CSP, System Health & Pipeline Metrics UI. | Playwright E2E test passes: load → disconnect LAN → reload offline → search locally + mutate/unsubscribe → reconnect → zero lost mutations; XSS fixtures neutralized; System Health renders stage/feed timing metrics and run history. |
| **1d-ops — Guided Server Setup, Headless Feed CLI, Backup OPML & Sync Resync Fencing** | Pre-`1d` carry-forward slice (`E-09`, `E-11`, `1c` `forceFullResync()`): idempotent `make setup` / `scripts/setup-server.sh` + `deploy/systemd/smartrss-worker.{service,timer}`, shared feed service + `smartrss feeds add\|list\|import-opml\|export-opml` CLI, mode-`0600` OPML snapshot + rotation in `scripts/backup.sh`, and locked/fenced `SyncEngine.forceFullResync()`. | Re-running `make setup` is a no-op preserving `.env` and data; CLI OPML export/import round-trips without duplicates; `backup.sh` creates and rotates mode-`0600` OPML alongside `.dump`; concurrency tests prove `forceFullResync()` never races an in-flight pull on Web Locks or IDB lease fallback. |
| **1d — Local LLM Adapter, Enrichment & Prompt Config** | `LLMAdapter` (`Ollama` + `llama.cpp` structured outputs, `<think>` handling, phase timing capture), TL;DR, takeaways, LLM tags, depth, 5-tier relevance + rationale, seeded/versioned prompt & Interest Profile editor, per-feed `curation_instructions` + active written instruction injection, concurrency/priority/cron-window/quiet-hours controls, and `worker run-once --stage enrich` timing summary. | Dual-runtime contract fixtures pass; `live_llm` MoE smoke & throughput benchmark confirms steady-state 200 items/day budget and records `prompt_eval_ms`/`generation_ms`/readiness lag; raw items visible within 2 min even if LLM offline. |
| **1e — Deduplication & Story Clustering** | Versioned `item_embeddings`, pre-enrichment URL & embedding dedup/clustering, grouped cluster list UI, 1-click "Mark cluster read", "Split from cluster" action. | Cross-feed duplicates collapse pre-enrichment; cluster merge/split and tombstone sync tests pass. |
| **1f — Mini-Research & Sandboxed PDFs** | Resource-isolated PyMuPDF/HTML extractor, per-feed `research_policy` & guardrails, link heuristics, "Dig Deeper" / "Fetch PDFs here" triggers, primary-source context display. | Hostile PDF/bomb/redirect/SSRF fixtures blocked cleanly; paper-heavy feeds synthesize primary-source context with direct PDF links. |
| **1g — Explicit Feedback Loop, Feed Instructions & Evaluation** | Thumbs up/down + reasons UI, inline offline-capable per-feed written instruction notes (`feed_instruction`) + promote/archive management, same-feed prioritized calibration example selection, optional per-feed unread re-enrichment, offline relevance evaluation harness (`live_llm`) measuring tier alignment across prompt/profile/feed-instruction/model versions. | Item feedback and per-feed written instructions sync idempotently across devices; offline eval suite produces repeatable tier-accuracy metrics before/after prompt or instruction changes. |
| **1h — Digests, Newsletters & Podcast Show Notes** | `FR-DIG-01`–`FR-DIG-08`: per-feed content kind (`article`/`digest`/`podcast`) plus suggestions, sanitised and capped page HTML kept for digest feeds, deterministic entry extraction (feed HTML, then page HTML, then captured links) with sponsor and boilerplate filtering, per-entry LLM gist and tier (ID-only references), Digest tab (highlight tier ≥ 4, only-highlighted filter, offline), per-entry Dig Deeper (podcast entries fetch the linked article), "Also in your feeds" (exact URL match plus a calibrated embedding threshold), and feed discovery on subscribe for newsletter platforms. | On a recorded fixture set from at least three publishers (Substack newsletter, Substack podcast notes, beehiiv), entry counts are within ±1 of hand counts and links are exact. Per-entry LLM output has no missing or extra IDs. The "Also in your feeds" threshold is calibrated on a labelled sample to ≥ 85 % precision. Digest entries sync and render offline. Discovery finds the beehiiv feed for a site URL that has no `<link rel=alternate>`. |
| **1i — Podcast Transcripts on Request** | `FR-AUD-01`–`FR-AUD-11`, `NFR-SEC-05`, `NFR-AUD-01`, `NFR-OPS-03`:<br>• "Transcribe episode" on any audio item<br>• per-feed `audio_policy` (`off` / `on_demand`) with an audit row<br>• publisher-transcript parsing<br>• `SafeHttpClient` streaming-to-file audio mode with sniffing and analytics-prefix stripping<br>• audio cache with retention, cap and eviction<br>• `TranscriberAdapter` to a host-native `whisper-server` holding the LLM slot<br>• `item_transcripts`<br>• transcript-grounded podcast entry gists, and Dig Deeper that transcribes<br>• transcript search and Transcript view, with the full text on demand<br>• three-level configurable settings<br>• digest-entry tier evaluation<br>• audio metrics and health | • Recorded fixtures cover Substack (307 → CDN, `binary/octet-stream`) and beehiiv (no `Content-Length`). Hostile audio (wrong magic bytes, oversized, endless stream, redirect to a private IP) is rejected.<br>• The publisher-transcript parser recovers all paragraphs of the 3 recorded Interconnects layouts.<br>• On a recorded 15-minute clip, the transcriber contract test matches the X-A3 transcript (WER within 2 points).<br>• Cache eviction, starred retention and the free-space floor are proven by tests.<br>• Transcripts survive backup and restore, and audio is excluded from backups.<br>• Every setting rejects out-of-range and above-ceiling values, and health shows the effective values.<br>• The digest-entry eval report runs on the owner's rated sample.<br>• `NFR-AUD-01` is met on the target host. |
| **1j — Automatic Transcription & Episode Summaries** *(noted only)* | `audio_policy.mode = auto` with a weekly GPU-minutes budget and quiet hours; whole-episode enrichment from the transcript (one long call, DP-12); LLM chapters for episodes without timestamped show notes, as digest entries; clustering and "Also in your feeds" from transcript entries | To be defined in a later requirements pass, after `1i` ships |
| **1k — Model Catalog & Settings** | `FR-MOD-01`–`FR-MOD-06`, `NFR-SEC-06`: checked-in model catalog generated from `~/source/2604`, discovery of installed models with GPU-fit estimates, chat model and one `num_ctx` in Settings with level 1 ceilings, audit and rollback, context-scaled prompt budgets, optional unread re-enrichment, presets for the 96/32/16 GiB tiers | The catalog is generated from `2604` and passes its schema checks. Fit estimates are within 10 % of measured peak memory for 3 models (X-L3). Switching the model or context in Settings takes effect for the next job without a restart, and is audited and reversible. Budgets are unchanged at 8K and scale at 32K. Presets exist for the 96, 32 and 16 GiB tiers. |
| **1l — Model Evaluation** | `FR-EVAL-01`–`FR-EVAL-06`, `NFR-OPS-04`: frozen bake-off dataset, objective bake-off with a self-consistency noise floor and calibration matching production, opt-in HHEM-2.1-open faithfulness profile, blind A/B with shadow enrichment and votes, larger-model judge behind an agreement gate, decision records in the catalog | Bake-off reports reproduce within noise on a re-run. The HHEM profile scores a 50-item sample. Blind A/B collects votes, and its win-rate interval is correct on fixtures. The judge's agreement gate is enforced. The first decision record (current model vs `qwen4`) is written. |

### Post-1.0 — Phase 1 Extensions
| Milestone | Scope | Key Exit / Acceptance Criteria |
| :--- | :--- | :--- |
| **Vacation Mode Step 1 — Server Handoff (Option A)** *(Draft — In Design Review)* | `FR-VAC-01`–`FR-VAC-07`, `NFR-SEC-07`, `NFR-OPS-05`, [ADR 0009](decisions/0009-single-active-server-vacation-handoff.md): DB-enforced single-active-server role & freeze (`V-1`, default-deny CLI guard), handoff/return/cancel-return/reclaim/wipe-laptop CLI & scripts with atomic new-DB swap, required pre-push `expected_epoch` (`409`) & `503 server_frozen` read-only other-client replay (`V-2`, `Q8`), loopback-only `LAN_BIND_ADDR` + Docker Engine `>= 28.0.0` (`V-3`), `SafeHttpClient(max_redirects=0)` connectivity check (failure-triggered in home mode per `VM-Q2`) & captive-portal tolerance (`V-4`), server-wide `fetch_mode` (`auto`/`manual`/`off`, defaulting to `manual` while away) + `"Fetch now"` + truthful `last_fetch_at` / outcome (`§5.1`, `Q7`), per-machine LLM/fetch settings preservation (`V-5`), exact release/schema/embed parity checks (`V-6`, `VM-Q1`), dump hygiene & auto-cleanup (`V-7`), sleep/resume recovery, and client badges/controls. Requires minor release (`v1.1`). *(Step 2 home collector `Q6` and unplanned trips `Q4` out of scope.)* | Full automated round-trip tests pass (PG integration + two-project Compose `vacation.sh` run: handoff → away fetch/enrich/mutations → return → rollback DB & dump cleanup → `wipe-laptop`; `cancel-return` & `rollback` recovery; emergency reclaim keeping `instance_epoch` per `VM-Q3`, revoking lost device, and refusing stale return; interrupted activation/return recovery). Automated sleep/suspend-resume (incl. reaper-first) and offline/poor-Wi-Fi/captive-portal tests pass with zero false `broken` feeds, zero probes on healthy home polls (`VM-Q2`), and no stranded manual requests. Other-client read-only & post-return replay tests pass across `409` and bootstrap-first paths (up to 5,000-item bulk cap). Loopback binding (`127.0.0.1`) + Docker `>= 28` gate, exact version/schema mismatch refusal, per-machine settings restoration, `restore-drill` coverage (`handoff_events`), and pre-trip real-hardware rehearsal all pass. |

### Phase 2 — Android Detached Client
- Android client (Capacitor native-HTTP wrapper or native Kotlin) consuming `/api/v1/sync/*` with QR device pairing, `networkSecurityConfig` for LAN HTTP, `WorkManager` home-Wi-Fi background sync, detached reading, local search, browser link handoff, and queued offline mutations.

### Phase 3 — Evolution & Future Enhancements
- Automated feedback-driven Interest Profile update suggestions, manual per-item tag editing (if needed based on usage), richer multi-hop mini-research, semantic archive search, and optional implicit feedback signals.

## 7. Open Questions
All initial architectural questions (`Q-01`–`Q-11`) have been answered by the owner and recorded in [ADR 0001](decisions/0001-tech-stack-and-container-topology.md)–[ADR 0006](decisions/0006-lan-security-ssrf-and-content-isolation.md) (all `Accepted`).

Remaining design-level choices to finalize inside the milestone component specs (`docs/design/`):
1. ~~**Phase 1 Localhost Launcher**~~ *(Resolved in `1c`, [1c-client-ui-and-offline-shell.md](design/1c-client-ui-and-offline-shell.md) §2)*: Zero-dependency Python 3.12 stdlib static runner (`client-runner/smartrss_client_runner.py`, port `4180`) installed via `make install-client` / `scripts/install-client.sh` with a user `systemd` service (`smartrss-client.service`) and XDG desktop launcher (`smartrss.desktop`), plus the Docker Nginx `web` service as a connected LAN fallback.
2. **Phase 2 Android Wrapper Choice**: Capacitor (with native HTTP plugin) vs. native Kotlin client — to finalize before Phase 2.
3. ~~**Default Candidate MoE & Embedding Models**~~ *(Resolved: chat 2026-11-28 `1d` `Q-1`; embedding 2026-11-28 `1e` `Q-1`)*: Chat model Ollama `qwen3.5:35b-a3b-q8_0-ctx256k` (`LLM_NUM_CTX=8192`, `LLM_DISABLE_THINKING=true`); default embedding model Ollama `nomic-embed-text:latest` (`LLM_EMBED_MODEL`, 768d, `"clustering: "` task prefix, empirically calibrated thresholds `(0.81, 0.88)` in `1e` §5.4, with `qwen3-embedding:8b-q8_0` supported as a higher-capacity option). Provisional `1e-T16` benchmark on Ryzen AI Max+ PRO 495 (Ollama `0.40.18`): `nomic-embed-text:latest` p50 `9.7 ms`/item, 60-pair `same_story` min `0.8905` vs negative max `0.8241` (`100%` separation); borderline `confirm_same_story` `2/2` accurate (`1.4 s` warm) — re-verify on target Ryzen AI Max+ 395 (`RR-J3`). *(2026-12-05: model selection moves to the `1k` catalog and Settings (`FR-MOD-*`); the chat default stays `qwen3.5:35b-a3b-q8_0` after the X-L0 bake-off against `qwen4:35b-a3b`, until `1l` decides.)*
