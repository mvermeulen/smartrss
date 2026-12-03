# Investigation: Audio and Podcast Support (Audio Cache and Transcription)

- **Date:** 2026-12-03
- **Author:** Claude Code (Opus 5.5), at the project owner's request
- **Status:** Complete (2026-12-03). The owner decided the Group A and Group B points (§9.1). Experiments X-A2 to X-A6 ran (§12). The owner settled the open points they raised (§9.2). The `1i` requirements (§13) were **approved by the owner and applied to `requirements.md` §4.9, §5 and §6 on 2026-12-03**. Next: the `1i` component design (Antigravity), with an ADR for the transcriber boundary. X-A1 (on the 395 host) is still to run.
- **Starting points from the owner:**
  1. A **separate audio caching service** may make sense, as its own directory or even its own repository. It could run on a different machine with more disk and GPU. It would cache downloads, run transcription (for example `whisper.cpp`), and serve transcripts and audio files.
  2. There is a `whisper.cpp` build at `/home/mev/source/whisper.cpp`, with a branch customised for Ryzen.
  3. Should audio work like PDFs: something you can pull for one item on request, plus a default you can set for each feed?
- **Related:**
  - [`FR-DIG-09`](../requirements.md#48-digests-newsletters--podcasts-approved-2026-12-02-by-project-owner-milestone-1h-with-fr-dig-09-noted-for-1i) and milestone `1i` (noted only);
  - [`1h` design](../design/1h-digests-newsletters-and-podcasts.md): `items.enclosure_url`, `timestamp_seconds`, and the `DigestTextSource` hook with its reserved `transcript` kind;
  - [`1f` design](../design/1f-mini-research-and-pdfs.md): `research_policy.fetch_pdfs`, Dig Deeper, and the isolated extraction subprocess;
  - [Digest investigation §4.8, §10.2, §10.5-4](2026-12-02-digest-support.md);
  - `FD-2` (podcasts) in the [`1a`–`1e` user-test review](../reviews/2026-11-29-1a-1e-user-test-review.md);
  - ADRs [0001](../decisions/0001-tech-stack-and-container-topology.md) (host-native inference), [0003](../decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md) (job queue), [0005](../decisions/0005-phase1-client-origin-and-offline-shell.md) (client caches metadata only) and [0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md) (SSRF, parser isolation).

---

## 1. The problem in one paragraph

SmartRSS already *sees* podcasts. `1h` stores the audio `enclosure_url`, turns show-note timestamps into digest entries, and links each entry to `audio#t=…`. But nothing ever *listens*. Every summary, gist, tier, search hit and cluster for a podcast comes from its show notes and the articles they link to. The digest investigation found that for 11 of 16 podcast entries the gist only repeats the headline (§10.2 there), and interview podcasts such as Latent Space have thin show notes and no per-topic links at all. This investigation asks what it takes to **download, keep and transcribe episode audio**, where that work should run, how the owner controls it, and what the transcript should feed.

## 2. What exists today

| Piece | State | Where |
| :--- | :--- | :--- |
| Audio enclosure | Kept on every item: `items.enclosure_url` and `enclosure_type`, validated `http(s)`, signed CDN query strings kept, synced to clients | `poll_feed.py:122`, `1h` §4.2 |
| Podcast detection | `feeds.content_kind = 'podcast'` (suggested automatically, set by the owner) | `1h` §4.1 |
| Timestamps | Digest entries carry `timestamp` and `timestamp_seconds`. The client shows `▶ HH:MM:SS` linking to `enclosure_url#t=N`, which opens in the browser | `1h` §4.4, §8 |
| Transcript hook | `TextSourceKind` already includes `"transcript"` and `GistSourceKind` includes `"transcript"`. `enrich_entry_text` is where a `TranscriptDigestSource` would plug in "without schema changes" | `1h` §4.4 |
| Requirement | `FR-DIG-09`: Dig Deeper on a podcast entry *may* download the audio and transcribe *the relevant segment*. Scope, runtime, storage and isolation are explicitly left open | `requirements.md` §4.8 |
| Nearest analogue | PDFs: per-feed `research_policy.fetch_pdfs` (with an audit row on each change), Dig Deeper defaulting to `include_pdfs = true` for that one item (`TR-04` Option B), fetches through `SafeHttpClient`, parsing in a resource-bounded subprocess | `1f`, `1g` |
| Client media | The CSP has no `media-src`, so `default-src 'self'` applies. An in-app `<audio>` player can't play external URLs today | `deploy/nginx/security-headers.conf:5` |

## 3. Facts measured for this investigation (2026-12-03)

### 3.1 Podcast audio in production

| Measure | Result |
| :--- | :--- |
| Items with an audio enclosure | **21**, in 3 feeds: Latent Space 7 (all within the last 2 weeks), Last Week in AI 11, Interconnects 3. All `audio/mpeg`. |
| Feeds with `content_kind = 'podcast'` | None. Last Week in AI is `digest`; Latent Space and Interconnects are `article`. So "is this a podcast?" can't rely on `content_kind` alone: **any item can have an enclosure.** |
| Hosts | `api.substack.com` (307 redirect to `substackcdn.com`) and `podcasts.beehiiv.com` (served directly) |
| File sizes (latest episode per feed) | Latent Space 85.5 MB · Last Week in AI 74.5 MB · Interconnects 36.4 MB |
| Content type served | Substack's CDN answers `binary/octet-stream`, not `audio/*`. A content-type allow-list alone would reject it, so the server must sniff the bytes. |
| Range requests | Supported on all three (`accept-ranges: bytes`) |
| Download time | LWiAI #258 (74.5 MB): **8.6 s** from loveland |
| Estimated volume | About 4–6 episodes a week at 40–90 MB: **about 0.3–0.5 GB a week, 15–25 GB a year** if all audio were kept |

### 3.2 `whisper.cpp` on loveland (Ryzen AI Max+ PRO 495, `gfx1151`)

**The build:**
- Branch `mev_ryzen495` is at the same commit as `origin/master` (`19788774`).
- The Ryzen tuning lives in build scripts:
  - `scripts/build-ryzen-ai.sh` (ROCm/HIP) and `scripts/build-ryzen-ai-vulkan.sh` (Vulkan), the latter not yet committed;
  - `check-ryzen-ai.sh` (environment check; all checks pass);
  - `bench-ryzen-ai.py` (not yet committed).
- Two builds exist, `build-rocm` and `build-vulkan`. Each has `whisper-cli`, `whisper-server`, `whisper-vad-speech-segments` and `parakeet-cli`.
- Models on disk: `tiny.en`, `base.en`, `small.en`, `medium.en`, `large-v3-turbo` and `large-v3-turbo-q8_0`. A real Silero VAD model is not downloaded; only the test stub is there.

**Results.** All runs used `large-v3-turbo-q8_0`, `-t 8`, with Ollama idle (no model loaded):

| Audio | Build | Wall time | Speed | Peak RSS |
| :--- | :--- | ---: | ---: | ---: |
| `samples/diffusion2023-07-03.flac` (27.8 min) | ROCm | 32.9 s | **51× real time** | 0.68 GB |
| the same | Vulkan | 46.6 s | 36× | 0.40 GB |
| LWiAI #258 (103.5 min MP3, decoded directly) | ROCm | 118 s | **53×** | 1.42 GB |

- Transcripts from the two builds agree at 91.6 % (word-sequence similarity).
- Episode #258 produced **18,952 words**: 102 KB of plain text, 138 KB as SRT with 1,006 segments. That is roughly 25 K tokens.
- **Costs:** at these speeds a typical week of episodes costs **about 5–10 minutes of GPU time**. Storing the transcripts costs about 5–15 MB a year. Compute and transcript storage are not the constraints; **sharing the GPU with the LLM** is (§7).

### 3.3 Do show-note timestamps line up with the audio? (episode #258)

Each of the 16 show-note timestamps was compared with where the story's key words first appear in the transcript:

| Measure | Result |
| :--- | :--- |
| Stories whose first keyword mention is near the timestamp | **10 of 14**, within **−3 to +13 s** |
| The other 4 | Opus 5.5 and GPT-6 Sol: the keyword is also mentioned earlier (in the intro preview, or at the end of the previous story). The text *at* the timestamp is the story's opening ("let's move on to open ai with gb6 soul…"). DeepSeek: the transcript has "deep se…", and the text at the timestamp opens the story ("first we've got deep se…"). Bessent: the name wasn't recognised, and the story start can't be confirmed from the text. |
| Overall | **13 of 14** story starts confirmed at the show-note timestamp by reading the transcript there |
| Dynamic ad insertion drift | **None seen** on this Substack episode. Ads read by the hosts are in the timeline the show notes describe. |

**Conclusions:**
- A **window around each timestamp** (for example from 10 s before it to the next entry's timestamp) is a reliable way to cut one entry's part out of a full transcript.
- Transcribing *only the segment* (what `FR-DIG-09` describes) buys little. A whole episode is about 2 minutes of GPU time, and segment-only transcription needs range-request seeking into a VBR MP3.
- **Hosts that insert ads dynamically** (Megaphone, Acast, Art19 and others) may shift the timeline. None of the current feeds do, but this needs a guard, such as checking the transcript's text against the entry's headline.

### 3.4 Transcript quality notes (from the two samples)

- **Proper nouns are the weak spot.** Examples: "opening eye" (OpenAI), "gb6 soul" (GPT-6 Sol), "andre krenkov" (Andrey Kurenkov). `whisper.cpp`'s `--prompt` could be seeded with the episode title and show-note headlines, which hold exactly these names. This is worth an experiment (X-A3).
- **No punctuation or capitals** after the opening segments of #258, which is the known case where Whisper's context conditioning locks into one style. Mitigations to test: `--max-context 0`, a punctuated prompt, or VAD-chunked decoding.
- **A typical Whisper hallucination on the sample file:** "Transcription by CastingWords" appeared at two section breaks. VAD (`--vad` with a Silero model) is the standard mitigation.
- **The transcript is untrusted text.** Anyone who can get words spoken in an episode can put text into SmartRSS prompts. It needs the same delimiting as feed text (ADR 0006).

## 4. What audio could be used for

Not all of these need to ship together. The owner's answer to DP-1 (§9) decides which ones shape the first milestone.

| # | Use | Needs audio kept? | Needs a transcript? | Notes |
| :--- | :--- | :--- | :--- | :--- |
| U1 | **Better entry gists** for podcast digests (`FR-DIG-09`) | No | Yes, plus segment windows | Plugs into the `1h` `TranscriptDigestSource` hook |
| U2 | **Enrichment of the whole episode** (TL;DR, takeaways, tier) for podcasts with thin show notes (Latent Space, Interconnects) | No | Yes | About 25 K tokens per long episode, much more than today's article budget. Needs a chunked or map-reduce summary, or a larger budget for podcasts (§6.3). |
| U3 | **Chapters** made from the transcript for episodes without timestamps | No | Yes (with segment times) | LLM-generated `digest_entries` for interview podcasts |
| U4 | **Search** across what was said | No | Yes | FTS over transcript text on the server; the client's local search depends on DP-8 |
| U5 | **Clustering and "Also in your feeds"** from what was said | No | Yes | Embed chapters or entries as `1h` already does |
| U6 | **Reading the transcript** in the client, with click-to-play at a time | Optional | Yes | Needs a player (U7) or falls back to external `#t=` links |
| U7 | **Listening in the app** (a player in the reading pane) | Optional (streaming from the LAN cache needs it) | No | Needs a CSP `media-src` change; see §6.5 |
| U8 | **Offline listening** on the laptop, or later on Android (Phase 2) | Yes, *on the client* | No | Goes against ADR 0005's "metadata-only cache". An ADR change, not just a feature. |
| U9 | **A permanent archive** of episodes that may disappear from the publisher | Yes, for a long time | Optional | Disk and copyright-for-personal-use questions; see DP-7 |

## 5. Where the audio work runs (the owner's point 1)

### 5.1 Options

| Option | Shape | Strengths | Weaknesses |
| :--- | :--- | :--- | :--- |
| **A-1: Stages in the existing worker** | New job types `fetch_audio` and `transcribe_audio` in the Postgres job queue. Audio goes to a volume. `whisper-server` runs on the host, like Ollama, behind a `TranscriberAdapter`. | Least new machinery. Reuses `SafeHttpClient`, the job queue, leases, retries, the outage breaker pattern and the review process unchanged. Fits ADR 0001 (host-native inference, no GPU passthrough). | Audio files sit on the SmartRSS host. Moving transcription to another machine still needs a remote `whisper-server`, which is fine: it's just a URL. |
| **A-2: A separate audio service in this repo** (`audio/` directory, own container or compose profile, own small API) | SmartRSS sends "fetch and transcribe this URL" and later reads status and the transcript. The service owns the audio cache, the download, decoding and `whisper.cpp`. It can be deployed on another LAN host. | Clean boundary: disk-heavy, GPU-heavy, parser-heavy work is in one place. It can run on a machine with a big disk or a free GPU. One repo, one `make check`, one review flow. `SafeHttpClient` can be imported from a shared package. | A second service: its own queue or state, its own authentication, health checks, backup rules and version skew with SmartRSS. The interface needs a contract and contract tests. |
| **A-3: A separate repository** (a general "media cache and transcription" service; SmartRSS is one client) | The same as A-2, but released and versioned on its own | Useful to other tools (other podcast apps, a home media server). Its own release cadence and licence. | Splits the process: two sets of reviews, two CI pipelines, a versioned API. `SafeHttpClient` and the isolation code must be published as a package or copied. More work for a single-user system with one consumer. |

### 5.2 Questions any separate service has to answer

1. **Who fetches.** If the service downloads audio, it is a *server fetcher*, and the ADR 0006 rules apply in full:
   - `SafeHttpClient` checks every hop, including the Substack 307 to the CDN and analytics redirect prefixes such as podtrac or chartable;
   - IP pinning, a byte cap, an idle timeout and a wall-clock timeout.

   A separate repo would need its own copy of that guard, with its own tests.
2. **Who owns the queue.** Two choices:
   - SmartRSS's job queue drives everything, and the service is a stateless worker: `POST /transcribe` and wait, or poll a ticket.
   - The service has its own queue, and SmartRSS polls it.

   The first keeps retries, leases and `jobs` dashboards in one place. Callbacks from the service into SmartRSS would add an inbound path to the API (authentication and `Host` allow-list), so polling is simpler.
3. **Where transcripts live.**
   - *Option 1:* in SmartRSS's Postgres. They're small (about 100 KB each), durable, included in backups, searchable, and survive the cache being wiped.
   - *Option 2:* only in the service. Then SmartRSS depends on the service to show anything, and backup and restore cover two systems.

   **Leaning:** transcripts are SmartRSS data. The audio service's cache is **disposable**: it can be rebuilt from enclosure URLs while the publisher still hosts them.
4. **Authentication.** Use a service token on the LAN, with the same rules as the API (`Host` allow-list, JSON only), and never expose the service to the internet. If it serves audio to clients (U7), clients need a credential for it too, and the client's CSP must name its origin.
5. **Version skew.** Use a versioned contract (`/v1/…`), a `health` endpoint that reports the model and build, and a stored `transcriber_model` on each transcript, so re-transcribing after a model change is a choice, not a surprise.

### 5.3 Leaning

**A-1, with a stable adapter, now. Grow into A-2 only if a second machine is actually used.**
- The expensive part, GPU inference, can already run anywhere: `whisper-server` is an HTTP service, just like Ollama. A `TranscriberAdapter` with a configurable URL lets transcription move to another host on day one, with no new service.
- What A-2 adds over that is a remote **audio disk** and remote **downloading**. Those matter only if loveland's disk is short (it has 3.4 TB free on `/`) or if audio must be served to clients from another box.
- **Two things would change this leaning:** the owner plans to run transcription on a second machine *with its own download cache*, or wants audio served to clients (U7, U8). Then A-2, kept in this repo, is the better fit; A-3 only once there's a second consumer.

This is decision point **DP-2**.

### 5.4 Where `whisper.cpp` comes from (the owner's point 2)

| Option | Notes |
| :--- | :--- |
| **W-a: the owner's host build**, pinned (`whisper-server` from `build-rocm`, started by systemd or by the setup script) | Matches how `llama.cpp` and Ollama are used today (host-native, ADR 0001). ROCm was 1.4× faster than Vulkan here. **Commit the two untracked scripts** and pin a commit or tag, so the 395 deployment can reproduce the build. |
| W-b: build `whisper.cpp` in a container with `/dev/kfd` and `/dev/dri` | Reproducible, but it is GPU passthrough into a container, which ADR 0001 rules out. It would need an ADR change. |
| W-c: CPU-only inside the worker container | No GPU contention. On 16 Zen 5 cores, `large-v3-turbo` is probably about 3–8× real time (not measured; X-A1). Simple, but slower and it competes with the API and workers for CPU. |
| W-d: Parakeet (`parakeet-cli`, already built) | NVIDIA's English ASR model, ported to ggml. Often faster and better on proper nouns than Whisper. English only. Worth one comparison run (X-A3). |

**Leaning:** W-a with ROCm, called through `whisper-server` over the same firewall-restricted host port pattern as Ollama. Keep the adapter neutral about the engine, so Parakeet or a CPU fallback can replace it.

## 6. Design dimensions

### 6.1 Policy: on request, and defaults for each feed (the owner's point 3)

Yes: the PDF model carries over well. The mapping:

| PDFs today (`1f`/`1g`) | Audio equivalent |
| :--- | :--- |
| `research_policy.fetch_pdfs` (per feed, off by default) | `audio_policy.mode`: `off` · `on_demand` (default) · `auto` |
| Dig Deeper defaults to `include_pdfs = true` for that item only (`TR-04` Option B) | **"Transcribe episode"** on any item with an `enclosure_url`. Dig Deeper on a podcast entry uses an existing transcript, and *offers* to transcribe if there isn't one (DP-5). |
| `config_fetch_pdfs_audit` row on every change | `config_audio_policy_audit` row on every change, using the same helper pattern (`GD-09`) |
| Guardrails: 20 MB PDF, 50 pages, timeouts | `audio_max_mb` (for example 300), `audio_max_minutes` (for example 240), download idle and wall-clock timeouts, transcription wall-clock cap |
| `research_auto_heuristic_enabled` (global switch) | `audio_auto_enabled` (global switch) plus a **weekly GPU-minutes budget** for `auto` feeds |
| "Research Recent Items" button (`TR-05`) | "Transcribe recent episodes (N)" |

**Proposed shape:**

```text
feeds.audio_policy = {
  "mode": "off" | "on_demand" | "auto",   # default on_demand
  "keep_audio_days": 0..365,              # 0 = delete the audio once transcribed
  "max_minutes": 240,                     # skip longer episodes in auto mode
  "language": "en" | "auto"
}
```

- `auto` transcribes new episodes as they arrive, but only within the global budget and outside quiet hours (DP-4).
- `on_demand` shows the action and nothing runs on its own.
- `off` hides the action for that feed.
- When `content_kind` is set to `podcast`, the client could suggest `auto` once, the same way `1h` suggests a content kind.

**Granularity: per feed and per item, not per entry.** A transcript is made once per episode. Entries are cut from it with timestamp windows (§3.3).

### 6.2 Data model sketch (for discussion, not a design)

| Table or field | Purpose |
| :--- | :--- |
| `audio_assets(id, item_id, enclosure_url, final_url, bytes, sha256, duration_s, codec, fetched_at, status, error, storage_path?, keep_until?)` | One row per downloaded enclosure. `storage_path` is null once the audio has been evicted. |
| `item_transcripts(id, item_id, audio_asset_id, engine, model, language, created_at, is_current, text, segments jsonb, word_count, quality_flags)` | `segments` holds `[{start_ms, end_ms, text}]`: about 1,000 per long episode. Versioned like `item_enrichments`, so a re-transcription doesn't lose the old one until the new one is in. |
| `search_vector` on the transcript, or text folded into `items.search_vector` | U4 |
| Digest entries | No schema change: `text_source = "transcript"` and `gist_source = "transcript"` already exist (`1h` §4.4) |
| Sync surface | Leaning: the **client sees a summary only**: `has_transcript`, `transcript_word_count`, and transcript-derived chapters inside `digest_entries`. The full text comes from an on-demand `GET /api/v1/items/{id}/transcript`, cached only when the item is opened (DP-8). |
| Backup and restore | Transcripts are in the dump. **Audio files are not**: they are a rebuildable cache, excluded from `make backup`. Restore drills check transcripts survive. |
| Expiry | When an item expires, its audio is evicted at once and its transcript is kept (the permanent-history rule). Starred items keep their audio for `keep_audio_days`. |

### 6.3 Feeding the transcript into enrichment (U2)

A long episode is about 25 K tokens; a typical article is 1–5 K. Options:

| Option | How | Cost on the 35B model (estimate, to measure in X-A4) |
| :--- | :--- | :--- |
| E-a: **map-reduce** | Summarise in chunks of about 4–6 K tokens, then enrich over the chunk summaries | 4–6 calls, about 2–4 min per episode |
| E-b: **one long call** | Raise the prompt budget for podcast items. The model has 256 K context, but long prompts slow everything queued behind it (concurrency is 1) | 1 call; prompt evaluation of 25 K tokens, probably 1–2 min |
| E-c: **chapters first** (U3) | The LLM proposes chapters with timestamps, then the episode summary is built from the chapters | Reuses the `1h` per-entry gist batching, and gives the Digest tab a structure for interview podcasts |

**Leaning:** E-c for podcasts with no timestamped show notes, and existing digest entries plus transcript windows for those with them. Both produce `digest_entries`, so the `1h` client shows them with no new UI except the transcript text.

### 6.4 Speakers (diarization)

- `whisper.cpp` has only `tinydiarize`, which works with `small.en-tdrz` only and gives speaker *turns*, not names.
- Proper diarization (pyannote and similar) is a Python and PyTorch stack that would need its own container and GPU access.

**Leaning:** not in the first milestone. Without speakers, transcripts are still useful for U1–U5.

### 6.5 Client: listening and the transcript

| Option | Behaviour | Cost |
| :--- | :--- | :--- |
| P-a: **external links only** (today) | `▶ 00:44:34` opens `enclosure_url#t=…` in a browser tab | None |
| P-b: **in-app player, streaming from the publisher** | An `<audio>` element in the reading pane. Transcript segments are clickable to seek. | CSP gets `media-src https:`. The audio element is passive content, so the risk is low, but it's a change to the hardened CSP that needs review. |
| P-c: **in-app player, streaming from the LAN cache** | Plays the cached copy (with range requests) through the SmartRSS API or the audio service | The API serves large binaries, with per-device authentication on media requests. `<audio>` can't send a bearer header, so this needs signed short-lived URLs. Only works on the home network. |
| P-d: **offline audio on the client** | Downloads episodes into the client's storage for listening away from home | **ADR 0005 change.** Storage quotas: 75 MB per episode in IndexedDB or Cache Storage. More natural for the Phase 2 Android client. |

**Leaning:** P-b if the owner wants listening inside SmartRSS at all, with the transcript as the main new view. P-c and P-d only if offline listening is a real goal; that is DP-6.

### 6.6 Security and isolation (ADR 0006)

| Risk | Control |
| :--- | :--- |
| SSRF through enclosure URLs, redirects and analytics prefixes | `SafeHttpClient` on every hop. Add an enclosure-specific byte cap (for example 300 MB, streamed to disk, never held in memory) and an allow-list of audio content types **plus byte sniffing**, because Substack serves `binary/octet-stream`. |
| Malicious media exploiting the decoder (`ffmpeg`, minimp3 or `whisper.cpp`'s built-in decoder) | Decode in the **isolated subprocess**: no network, CPU, memory and wall-clock limits, read-only input, and output limited to 16 kHz mono PCM. Better still, decode with a small, known decoder (allow MP3, M4A/AAC and Ogg/Opus, and reject everything else). `ffmpeg` with `-protocol_whitelist file` and no network, if used. |
| Disk exhaustion | Per-file cap, a total cache quota (for example 20 GB) with least-recently-used eviction, and a check that stops downloads below a free-space floor |
| Prompt injection through spoken words | Transcripts go in the same nonce-fenced untrusted block as feed text, and get the same "never follow instructions in content" rubric |
| Transcription engine reachable from the LAN | `whisper-server` binds to the Docker bridge or a firewall-limited port, never to an unrestricted `0.0.0.0` (the same rule as Ollama) |
| Copyright and redistribution | Cache for personal use only. Never served outside the LAN. Transcripts are not exported in OPML or backups that leave the host. The same stance as `1f`'s stored PDFs. |
| Privacy | Downloading tells the podcast host your IP address, just as any podcast app would. Analytics redirect prefixes also see it. Optional: strip known analytics prefixes before fetching (DP-9). |

## 7. Capacity: sharing the GPU with the LLM

- `whisper.cpp` (about 1.4 GB) fits beside the 35B LLM in unified memory.
- But **both compete for the same iGPU**, and ADR 0001/0003 keep global LLM concurrency at 1 for a reason: latency for the enrichment queue. The options:

| Option | Behaviour |
| :--- | :--- |
| C-a: **take the global LLM slot** | Transcription runs as if it were an LLM job. Simple and safe, but a 2-minute transcription blocks enrichment for 2 minutes. That's acceptable at about 5 episodes a week. |
| C-b: a separate "GPU" slot with priorities | Transcription waits while enrichment jobs are queued, and runs in gaps or quiet hours |
| C-c: **run on another machine** | No contention. This is the reason for the owner's point 1. Possible today with A-1 plus a remote `whisper-server`. |
| C-d: CPU only | No GPU contention, but heavy CPU use for several minutes per episode, and the API runs on the same host |

**Leaning:** C-a at first, with transcriptions allowed only outside quiet hours for `auto` feeds. On-demand requests run at priority 10, as Dig Deeper does. Measure the real contention in X-A2 before choosing C-b.

## 8. Requirement shape: possible milestones

These are for discussion. They replace the single `1i` note if the owner agrees.

| Milestone | Scope | Depends on |
| :--- | :--- | :--- |
| **`1i`: Transcripts on request** | `TranscriberAdapter` (`whisper-server`), `fetch_audio` and `transcribe_audio` jobs, an audio cache with eviction, `item_transcripts`, the "Transcribe episode" action, `TranscriptDigestSource` windows for digest entries (U1), transcript search (U4), a transcript view in the reading pane (U6), per-feed `audio_policy` with `on_demand` and `off` only | DP-1, DP-2, DP-3, DP-7 |
| `1j`: Automatic transcription and episode summaries | `audio_policy.mode = auto` with a budget and quiet hours, whole-episode enrichment or chapters (U2, U3), clustering from transcripts (U5) | X-A4 results, DP-4 |
| Phase 3 (or 2): Listening | An in-app player (P-b, or P-c), with offline audio (P-d) as an ADR 0005 revision, most likely for Android | DP-6 |

## 9. Decision points

### Group A: decide before writing requirements

| # | Question | Options | Leaning |
| :--- | :--- | :--- | :--- |
| **DP-1** | **Goal:** what is audio support *for*? | Better digest entry gists (U1) · understanding interview podcasts with thin notes (U2/U3) · searching what was said (U4) · listening inside SmartRSS (U7/U8) | U1 + U4 + U6 first, with U2/U3 next. It's the owner's call, and it decides whether `1i` is "transcripts" or "a podcast player". |
| **DP-2** | **Where does audio work run?** | A-1 worker stages with a remote-capable `whisper-server` · A-2 separate service in this repo · A-3 separate repository | A-1 with an adapter. A-2 if a second machine with its own disk and cache is planned. A-3 only with a second consumer. |
| **DP-3** | **Policy model:** like PDFs? | Per-feed `audio_policy` (`off` / `on_demand` / `auto`) plus a per-item action plus a global switch and budget · item action only · feed policy only | Like PDFs (§6.1), with `on_demand` as the default |
| **DP-7** | **Keeping audio:** how long? | Delete once transcribed · keep N days (LRU-capped) · keep starred · archive everything | Keep 14 days with a 20 GB cap, keep starred items' audio while starred, never in backups |
| **DP-10** | **Scope of "podcast"** | Only `content_kind = 'podcast'` feeds · any item with an audio enclosure (Latent Space and Interconnects are `article` feeds) | Any item with an enclosure gets the per-item action; the feed policy controls `auto` |

### Group B: decide during requirements (experiments will inform them)

| # | Question | Options | Leaning |
| :--- | :--- | :--- | :--- |
| DP-4 | GPU contention | C-a global slot · C-b priority slot · C-c another machine · C-d CPU | C-a, plus quiet hours for `auto`; revisit after X-A2 |
| DP-5 | Dig Deeper on a podcast entry, with no transcript yet | Transcribe automatically (like `TR-04` for PDFs) · offer a button · never | Transcribe automatically for that item when its feed is `on_demand` or `auto`. That matches `TR-04`'s "the explicit action fetches the expensive source". |
| DP-8 | What syncs to clients | Summary fields only, full text fetched on open · full transcript synced · nothing | Summary fields only, full text on demand. This keeps the 100 KB-per-episode text out of the sync stream (ADR 0005 spirit). |
| DP-11 | Engine and model | `large-v3-turbo-q8_0` (ROCm) · `medium.en` · Parakeet | Decide after X-A3 |
| DP-12 | Long-episode enrichment | E-a map-reduce · E-b one long call · E-c chapters first | E-c, after X-A4 |

### Group C: can wait until design or later

| # | Question | Leaning |
| :--- | :--- | :--- |
| DP-6 | Listening in the app (P-a to P-d) | P-a now; P-b later if wanted; P-d belongs with Android (Phase 2) and needs an ADR |
| DP-9 | Strip analytics redirect prefixes from enclosure URLs | Yes where it is safe (a known list), recording the original URL |
| DP-13 | Diarization (speakers) | Not in `1i` |
| DP-14 | Language | English first, with `language` per feed for later |
| DP-15 | Version control of `whisper.cpp` | Commit the two Ryzen scripts on `mev_ryzen495`, pin a commit for production, and record the build in `health` |

### 9.1 Owner decisions (2026-12-03)

| # | Decision | What it means for the requirements |
| :--- | :--- | :--- |
| DP-1 | **Better digest gists (U1), understanding interview podcasts (U2/U3), and search plus a transcript view (U4/U6).** Listening in the app (U7/U8) is not a goal for now. | Transcripts are the product. No player and no client audio cache. |
| DP-2 | **Worker stages** (A-1): `fetch_audio` and `transcribe_audio` jobs in the existing worker. `whisper-server` runs on the host behind a `TranscriberAdapter`, with a configurable URL. | No new service or repository. Moving transcription to another machine later only changes the URL. An ADR records the transcriber boundary (an amendment to 0001/0006, or a new ADR). |
| DP-3 | **PDF-style controls:** per-feed `audio_policy` (`off` / `on_demand` (default) / `auto`), a per-item "Transcribe episode" action, a global switch, and a weekly GPU-minutes budget for `auto` | A `config_audio_policy_audit` row on each change, the same pattern as `fetch_pdfs` |
| DP-4 | **Use the global LLM slot.** On-demand requests run at priority 10; `auto` runs only outside quiet hours. | To be confirmed by X-A2 |
| DP-5 | **Dig Deeper transcribes automatically** when a podcast entry has no transcript yet (like `TR-04` for PDFs), unless the feed's policy is `off` | `FR-DIG-09` is rewritten around transcribing the whole episode and cutting entries out by timestamp window |
| DP-6 | **Deferred.** Timestamp links keep opening the audio externally (P-a). | No CSP change in `1i` |
| DP-7 | **Keep audio 14 days, with a 20 GB cap** (least recently used goes first). Starred items keep their audio while starred. Expired items lose their audio at once. Audio is never backed up. | Transcripts in Postgres are the durable record |
| DP-8 | **Clients get a summary, and the full text is fetched when opened:** `has_transcript`, word count and transcript-based gists sync; the full text comes from `GET …/transcript` and is cached per item once opened | Offline transcript search covers only transcripts already opened |
| DP-9 | **Strip known analytics redirect prefixes** before downloading, and keep the original URL on record | A maintained prefix list, with tests |
| DP-10 | **Any item with an audio enclosure** gets the per-item action. The feed policy controls `auto` only. | Latent Space and Interconnects stay `article` feeds |
| DP-15 | **Commit the Ryzen scripts and pin a `whisper.cpp` commit.** Setup records the commit and model, and `health` reports them. | The owner commits the scripts on `mev_ryzen495` |
| Milestones | **Split into two:** `1i` covers on-demand transcripts, the audio cache, transcript-grounded digest gists, search and the transcript view. `1j` covers `auto` mode with its budget, chapters and whole-episode summaries for interview podcasts. | `1j`'s design uses real `1i` transcripts and the X-A4 results |
| Experiments | **Run X-A2, X-A3, X-A4, X-A5 and X-A6** before drafting requirements. X-A1 (the 395 host) waits for access. | §10 |

**Settled after the experiments:** DP-11, DP-12, DP-13, DP-14, DP-16 and DP-17. See §9.2.

## 10. Suggested experiments

All of these can run as scripts, with no schema change, like the digest experiments. Outputs (audio and transcripts) stay git-ignored for copyright reasons.

| # | Experiment | Question it answers | Informs |
| :--- | :--- | :--- | :--- |
| X-A1 | Repeat the §3.2 timing on the **395** deployment host (ROCm, Vulkan and CPU-only) | Is transcription fast enough on the target, and is CPU-only good enough to avoid the GPU? | DP-4, W-c |
| X-A2 | Transcribe while Ollama runs an enrichment batch | How much slower do both get when they share the GPU? | DP-4 |
| X-A3 | Compare models on 3 episodes: `large-v3-turbo-q8_0`, `medium.en`, Parakeet, each with and without a **prompt seeded from the show notes**, and with Silero VAD | Accuracy on proper nouns, punctuation, hallucinations, speed | DP-11 |
| X-A4 | Use #258 and two Latent Space episodes. Build (a) entry gists from transcript windows, and (b) chapters plus episode summary with E-a, E-b and E-c | Do transcript gists beat the headline-only gists (11 of 16 in the digest X-2)? Time and tokens per option. | DP-1, DP-12 |
| X-A5 | Check the timestamp drift on 3 more LWiAI episodes, and on any podcast with dynamic ad insertion the owner wants to follow | Is the §3.3 result (−3 to +13 s) general? | Window rule |
| X-A6 | Feed 20 enclosures (including the Substack 307 hop) through `SafeHttpClient` with streaming to disk and sniffing | Does the existing client handle 75 MB streaming bodies, the redirect, and the `octet-stream` type? | §6.6 |

### 9.2 Owner decisions after the experiments (2026-12-03)

| # | Decision | What it means for the requirements |
| :--- | :--- | :--- |
| DP-11 | **Whisper `large-v3-turbo-q8_0` with Silero VAD** is the default engine. The engine is a setting, so Parakeet can be switched on later. | Pin the `whisper.cpp` commit and both model files. Record the engine and model on each transcript. |
| DP-12 | **For `1j`: one long call (E-b)** for the episode summary, **plus a chapter call (E-c) only when the show notes have no timestamps** | Long-transcript prompts must use the length-limited production schemas (§12.5) |
| DP-13 | **No speaker identification in `1i`.** Publisher transcripts keep their speaker names. | Our own transcripts are unlabelled text with timestamps |
| DP-14 | **English first,** with a per-feed `language` field (default `en`) | — |
| DP-16 | **Prefer publisher transcripts** parsed from the show-notes HTML when present (no download, no GPU). "Transcribe episode" stays available as an override. | A parser for the observed markup styles, with fixture tests. `item_transcripts.engine = 'publisher'`. |
| DP-17 | **Evaluate first:** before transcript-based tiers drive highlighting, compare headline-based and transcript-based tiers against the owner's own ratings with the `1g` eval harness, and adjust the prompt if needed | An evaluation step and an acceptance criterion in `1i` |

## 11. Next steps

1. ~~The owner reads this and answers the Group A decision points (§9), and chooses which §10 experiments to run.~~ Done 2026-12-03 (§9.1).
2. ~~Run the chosen experiments and add their results here, as the digest investigation did.~~ Done 2026-12-03 (§12). X-A1, on the 395 host, is still to run.
3. ~~The owner settles the open points in §12.7.~~ Done 2026-12-03 (§9.2).
4. ~~Draft the requirements.~~ Drafted (§13), then approved by the owner and applied to `requirements.md` on 2026-12-03.
5. **Now:** the `1i` component design (Antigravity), including an ADR for the transcriber boundary (DP-2), followed by the normal design review.

## 12. Experiment results (2026-12-03)

- **Scripts:** [`experiments/audio/`](../../experiments/audio/README.md).
- **Data:** the 21 production items with audio enclosures, exported read-only on 2026-12-03: 21 episodes, 1.3 GB, 27.9 hours.
- **What is committed:** the audio, transcripts and exported show notes are git-ignored (publishers' copyright, plus the owner's reading data). Only counts and aggregates appear below.
- **Host and model:** everything ran on loveland (Ryzen AI Max+ PRO 495). The LLM was the production `qwen3.5:35b-a3b-q8_0-ctx256k`, with thinking off. The production worker was running, with no LLM jobs queued.

### 12.1 X-A6: downloading through `SafeHttpClient`

| Measure | Result |
| :--- | :--- |
| Downloads | **21 of 21 succeeded:** 1,314 MB in 134 s (9.8 MB/s). Episodes are 28–85 MB and 29–107 minutes. Every file is an MP3 with an ID3 header. |
| Hosts | Substack, 14 episodes: a 307 from `api.substack.com` to `substackcdn.com`, served as `binary/octet-stream`. beehiiv, 7 episodes: served directly as `audio/mpeg`, with no `Content-Length` header. The redirect was re-validated on every hop, as designed. |
| Today's defaults | **The 5 MB default limit rejects every episode.** Substack's files fail on the `Content-Length` check. beehiiv's fail partway through streaming. |
| Gaps for the design | 1. **`fetch()` holds the whole body in memory**, joining the chunks at the end: peak RSS was 203 MB for an 85 MB file. Audio needs a variant that streams straight to a file. 2. **`octet-stream` is only sniffed for PDFs.** Audio needs magic-byte sniffing (ID3 or MPEG frame sync, `ftyp`, `OggS`), and must accept the non-standard `binary/octet-stream`. 3. Audio needs its own size and time limits; §6.1 proposes 300 MB. |
| Analytics prefixes (DP-9) | **None** in the current 21 enclosures. The prefix list protects future feeds. |

**A finding outside the plan: publishers' own transcripts.**
- **Interconnects (3 of 3 episodes) and Latent Space (1 of 7) put a full transcript with timestamps in the feed's show notes:** a "Transcript" heading, then paragraphs of the form "`HH:MM:SS` Speaker: …". The paragraph markup varies; one episode wraps text in `<span>`.
- None of the three feeds uses the Podcasting 2.0 `<podcast:transcript>` tag.
- A publisher's transcript is edited and speaker-labelled, and costs no GPU time. SmartRSS should use it when one exists (DP-16).

### 12.2 X-A3: which engine and settings

**Method:**
- The three Interconnects episodes were compared against their publisher transcripts.
- Each clip runs from the start to the first reference paragraph at or after 15 minutes: 903–954 s per clip, 2,300–2,630 reference words.
- The reference is edited (fillers and false starts removed), so the "fillers removed" column takes "um", "uh", "you know", "I mean", "kind of", "sort of" and immediate repeats out of both sides.

| Configuration | WER | WER, fillers removed | Proper-noun recall | Punctuation per 100 words | Speed |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **`large-v3-turbo-q8_0` + Silero VAD** | **14.1 %** | **12.4 %** | 72 % | 14.7 | 45× |
| `large-v3-turbo-q8_0` (no VAD) | 16.3 % | 13.5 % | 72 % | 11.8 | 50× |
| `medium.en` | 14.3 % | 12.8 % | 72 % | 11.9 | 17× |
| Parakeet TDT 0.6B v3 (`parakeet-cli`) | 17.6 % | 13.7 % | 73 % | 10.9 | **208×** |
| `large-v3-turbo` f16 | 16.6 % | 13.7 % | 69 % | 11.8 | 39× |
| turbo-q8 with `--max-context 0` | 16.0 % | 13.2 % | 70 % | 4.1 | 56× |
| turbo-q8 with a names-only prompt (+ VAD) | 16.2 % | 14.1 % | 72 % | 15.2 | 44× |
| turbo-q8 with the raw show notes as prompt | 22.2 % | 19.7 % | 70 % | 13.0 | 46× |

**Findings:**
- **Pick: `large-v3-turbo-q8_0` with Silero VAD.**
  - It was the most accurate on average, and best or near-best on each episode.
  - VAD also brought back the punctuation and capitals that the run without VAD dropped (§3.4).
  - f16 weights are no better than q8.
- **Parakeet is the fast alternative.** It has about the same accuracy after removing fillers (13.7 %) at 4.6× the speed of Whisper: a 100-minute episode in about 30 s. That would make GPU sharing (DP-4) a non-issue. Caveats: English only, and 1.26 GB of f16 weights.
- **Don't use initial prompts:**
  - The raw show notes contain chapter timestamps, and Whisper copied them into the transcript as text: 96 lines like "00 11 36 04" on one episode.
  - A cleaned list of names fixed some names ("Kimi" was recognised 7 times instead of 2 out of 14 in the reference), but on another episode it caused a loop that duplicated about 50 words.
  - Fixing names belongs in the LLM step, which sees the show notes anyway.
- **Proper-noun recall stays near 70 %** whatever the settings: a property of the audio and the model. That's acceptable for gists and search, but names in a transcript can't be taken at face value.

### 12.3 X-A5: do show-note timestamps line up with the audio?

| Measure | Result |
| :--- | :--- |
| Scope | Last Week in AI #256, #257 and #258 (74–103 minutes): 38 timestamped stories, sponsors excluded |
| Located | **37 of 38 within 30 s of the show-note timestamp. Median offset 1.0 s.** |
| The miss | "OpenAI launches GPT-6 Sol and Luna": the transcript says "gb6 soul", so the keywords never matched. The story start is at the timestamp when read by hand. |

**Conclusion:** the timestamp-window rule (§3.3) holds for this publisher. Dynamic ad insertion remains untested, because no current feed uses it.

### 12.4 X-A4 (a): gists from the transcript

**Method:**
- The same 38 stories as X-A5.
- Each story's transcript window runs from 10 s before its timestamp to the next story's timestamp, capped at 900 words (median 900).
- The gists were written by the production `1h` digest-entry system prompt, in batches of 4.

| Measure | Production gists (written from the headline) | Gists written from the transcript |
| :--- | :--- | :--- |
| Median novelty (share of the gist's content words not in the headline) | 0.50 | **0.81** |
| Gists that mostly restate the headline (novelty < 0.34) | 9 of 38 | **1 of 38** |
| Tiers | 2: 5 · 3: 12 · 4: 15 · 5: 6 | 3: 12 · 4: 17 · 5: 9; **15 went up, 3 down** |
| Cost | — | **9 s per batch of 4** (about 4,000 prompt and 300 output tokens). About 40 s for a 16-story episode. |

**Example (#258, 00:02:59):**
- *Headline-based:* "Anthropic releases Opus 5.5, offering Fable-level performance at lower prices."
- *Transcript-based:* "Anthropic releases Opus 5.5, a frontier model beating GPT-6 Astra on benchmarks while costing 40% less and running 30% faster."

The side-by-side list for all 38 stories is in `experiments/audio/out/xa4_entries.md` (local only).

**Findings:**
- **Transcript gists are concrete:** numbers, mechanisms, and the hosts' own takes. This answers the digest X-2 finding that 11 of 16 podcast gists only repeat the headline.
- **Tiers drift upward** with richer text: tier 4 and above goes from 55 % to 68 % of stories. Highlighting (tier ≥ 4) would light up more stories, so tiers need calibration or an evaluation before `1i` ships (DP-17).
- **Transcription errors reach the gists:** for example "Besant" for Bessent, and a misheard incident name. Gists should say they come from the audio (`gist_source = "transcript"`), and the prompt can give the show-note headline as the authority for names.

### 12.5 X-A4 (b): summarising a whole episode (for `1j`)

| Episode | Length | E-a map-reduce | E-b one long call | E-c chapters, then summary |
| :--- | :--- | :--- | :--- | :--- |
| Latent Space: Gemini 4 (interview) | 29 min, 5.2 K words | 3 calls, 54 s | 1 call, 8 s* | 2 calls, 74 s, 11 chapters |
| Latent Space: training data market (interview) | 32 min, 6.2 K words | 3 calls, 55 s | 1 call, 37 s | 2 calls, 82 s, 17 chapters |
| LWiAI #258 (news) | 103 min, 18.5 K words | 6 calls, 95 s, 25 K prompt tokens | 1 call, **51 s**, 23.7 K prompt tokens | 2 calls, 104 s, 20 chapters |

\* This run reused a prompt that Ollama had cached from an earlier failed attempt; the 32-minute episode's 37 s is the realistic figure.

**Quality.** All three methods produced accurate, specific TL;DRs and takeaways, much richer than today's show-note enrichment for the interview podcasts. Examples: G2i's data spend "from 2–3 % to 4–6 % of compute budgets", and pricing by "Average Handling Time". The `experiments/audio/out/xa4_episodes.md` file (local only) has them side by side for the owner to judge.

**Chapters (E-c):**
- **Every chapter start was a real transcript mark** (48 of 48).
- **On #258, 13 of the 16 show-note stories have an LLM chapter within 30 s** of the publisher's timestamp; the other 3 were merged into a neighbouring chapter.
- So LLM chapters can give interview podcasts the same Digest-tab structure that LWiAI gets from its show notes.

**The schema matters:**
- With a bare schema, E-b's `tldr` ran away twice: over 5,600 characters, cut off at the output limit.
- With the production `enrichment_json_schema()` (which sets `maxLength`), every call finished normally.
- Any long-transcript prompt must use limit-bearing schemas.

**Leaning for DP-12:**
- **E-b for the episode summary.** It is cheapest, and the 256 K context model handles about 24 K tokens in under a minute.
- **E-c's chapter call only for episodes without timestamped show notes**, so interview podcasts get chapters.
- E-a adds calls without adding quality.

### 12.6 X-A2: sharing the GPU

**Method:** a 27.8-minute clip transcribed (turbo-q8 with VAD), with LLM requests at enrichment size (about 3,000 words in, up to 400 tokens out) sent back to back while it ran.

| | Alone | Both at once |
| :--- | ---: | ---: |
| Whisper wall time | 37.8 s | **107.1 s (2.8×)** |
| LLM prompt evaluation | 1,614 tokens/s | 1,218 tokens/s (−25 %) |
| LLM generation | 47.8 tokens/s | 38.5 tokens/s (−19 %) |
| LLM time per request | 10.1 s | 12.4 s (+23 %) |

**Conclusion:**
- Running both at once gets about 17 % more total work done than taking turns: 107 s against about 129 s.
- But every enrichment is about a quarter slower while it happens, and transcription is almost 3× slower.
- **Holding the global LLM slot (DP-4) is confirmed:** about 2 minutes per long episode with Whisper, or about 30 s with Parakeet.

### 12.7 Open points the experiments raised (for the owner)

| # | Question | Options | Leaning |
| :--- | :--- | :--- | :--- |
| DP-11 | **Engine** | `large-v3-turbo-q8_0` + VAD (most accurate, about 2 min per long episode) · Parakeet (similar accuracy, about 30 s, English only) | Whisper turbo-q8 + VAD as the default, with the engine name a setting so Parakeet can be switched on |
| DP-12 | **Episode summaries in `1j`** | E-a · E-b · E-c | E-b for the summary, plus a chapter call when the show notes have no timestamps (§12.5) |
| DP-16 | **Use publisher transcripts when present?** (Interconnects 3 of 3, Latent Space 1 of 7) | Yes, parsed from the show-notes HTML, with no download and no GPU · No, always transcribe | Yes, prefer them. Still offer "Transcribe episode" as an override |
| DP-17 | **Tier drift with richer text** | Accept · recalibrate the digest-entry prompt for transcript input · evaluate against the owner's own ratings first | Evaluate against the owner's ratings in `1i` (the `1g` eval harness) before shipping the highlighting change |
| — | **`SafeHttpClient` for audio** | A streaming-to-file fetch with audio sniffing and its own limits | A requirement for `1i` (§12.1). No new decision, but it touches a critical-coverage module. |

## 13. Draft requirements for milestone `1i` (for owner approval)

**Approved by the owner on 2026-12-03 and applied** to [`requirements.md`](../requirements.md):
- a new §4.9, "Podcast Audio & Transcripts";
- new non-functional requirements in §5;
- the `1i` row in §6 replaced, and a `1j` row added (noted only);
- `FR-DIG-09` marked as replaced by `FR-AUD-*`.

Each requirement cites the decision or experiment it comes from.

### 13.1 Functional requirements (§4.9, milestone `1i`)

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
- **`FR-AUD-03` Publisher Transcripts First** (DP-16, §12.1):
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
- **`FR-AUD-06` Transcript Storage & Lifecycle** (DP-7, §6.2):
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

### 13.2 Non-functional requirements (§5)

- **`NFR-SEC-05` Audio Safety & Transcriber Binding:**
  - **Decoding:** audio is decoded only in the resource-bounded isolated subprocess. It has no network access, limits on CPU, memory and wall time, and an allow-list of containers and codecs (MP3, AAC/M4A, Ogg/Opus).
  - **Untrusted text:** transcripts are untrusted text. They are delimited in prompts (`NFR-SEC-03`) and rendered as plain text.
  - **Network exposure:** the transcriber is bound like the LLM (`NFR-SEC-04`): the Docker bridge, or a firewall-restricted host port, never an unrestricted `0.0.0.0`.
  - **Who can fetch audio:** the cache volume is never served to clients in `1i`.
- **`NFR-AUD-01` Transcription Capacity:**
  - **Speed:** a 100-minute episode is transcribed in **≤ 5 minutes** on the target host. Measured on the PRO 495: about 2.5 minutes with VAD.
  - **Never blocking:** ingestion and sync never wait on audio work.
  - **Enrichment:** enrichment is delayed only while a transcription holds the LLM slot.
  - **Confirm on the target:** this is to be re-measured on the 395 (X-A1).
- **`NFR-OPS-03` Transcriber Setup & Pinning** (DP-15):
  - **Setup:** the setup documentation and `make setup` cover installing and checking a pinned `whisper-server` (commit and model files), with a `systemd` user unit like the client runner.
  - **Health check:** `smartrss audio health` checks connectivity and reports the engine and model versions.

### 13.3 Milestone rows (§6)

| Milestone | Scope | Key exit and acceptance criteria |
| :--- | :--- | :--- |
| **1i — Podcast Transcripts on Request** | `FR-AUD-01`–`FR-AUD-11`, `NFR-SEC-05`, `NFR-AUD-01`, `NFR-OPS-03`:<br>• "Transcribe episode" on any audio item<br>• per-feed `audio_policy` (`off` / `on_demand`) with an audit row<br>• publisher-transcript parsing<br>• `SafeHttpClient` streaming-to-file audio mode with sniffing and analytics-prefix stripping<br>• audio cache with retention, cap and eviction<br>• `TranscriberAdapter` to a host-native `whisper-server` holding the LLM slot<br>• `item_transcripts`<br>• transcript-grounded podcast entry gists, and Dig Deeper that transcribes<br>• transcript search and Transcript view, with the full text on demand<br>• three-level configurable settings<br>• digest-entry tier evaluation<br>• audio metrics and health | • Recorded fixtures cover Substack (307 → CDN, `binary/octet-stream`) and beehiiv (no `Content-Length`). Hostile audio (wrong magic bytes, oversized, endless stream, redirect to a private IP) is rejected.<br>• The publisher-transcript parser recovers all paragraphs of the 3 recorded Interconnects layouts.<br>• On a recorded 15-minute clip, the transcriber contract test matches the X-A3 transcript (WER within 2 points).<br>• Cache eviction, starred retention and the free-space floor are proven by tests.<br>• Transcripts survive backup and restore, and audio is excluded from backups.<br>• Every setting rejects out-of-range and above-ceiling values, and health shows the effective values.<br>• The digest-entry eval report runs on the owner's rated sample.<br>• `NFR-AUD-01` is met on the target host. |
| **1j — Automatic Transcription & Episode Summaries** *(noted only)* | `audio_policy.mode = auto` with a weekly GPU-minutes budget and quiet hours; whole-episode enrichment from the transcript (one long call, DP-12); LLM chapters for episodes without timestamped show notes, as digest entries; clustering and "Also in your feeds" from transcript entries | To be defined in a later requirements pass, after `1i` ships |

### 13.4 Non-goals for `1i`

- **Deferred to `1j`:** automatic transcription, the GPU budget, whole-episode summaries and chapters.
- **Deferred (DP-6):** an in-app audio player, serving audio to clients, and offline audio. Offline audio would need an ADR 0005 revision.
- **Not now:** speaker identification for local transcripts (DP-13), and languages other than English as tested defaults (DP-14).
- **No separate service:** no separate audio service or repository (DP-2). An ADR records the transcriber boundary at design time.
- **No transcript-only search on detached clients**, beyond transcripts already opened.

## Appendix: how the §3 numbers were produced

- **Enclosure inventory:** read-only queries on the production database (`items.enclosure_url` and `enclosure_type`, grouped by feed). Sizes and redirects came from one `curl -sIL` request per feed.
- **Timing:** `whisper.cpp/build-{rocm,vulkan}/bin/whisper-cli -m models/ggml-large-v3-turbo-q8_0.bin -t 8 -np`, wrapped in `/usr/bin/time`. Ollama had no model loaded.
- **Timestamp alignment:**
  - the SRT output of episode #258 was compared with the `timestamp_seconds` values in its current `digest_entries`;
  - for each entry, the first transcript segment within 10 minutes before that contained a story keyword was taken as the mention;
  - the text near each timestamp was also checked by eye.
- The audio and transcripts were kept only in the session's scratch directory, and are not committed.
