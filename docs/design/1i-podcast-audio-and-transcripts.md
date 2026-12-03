# Component Design 1i: Podcast Audio & Transcripts on Request

> **Status:** **In Design Review** *(drafted 2026-12-03 from approved requirements `FR-AUD-01`–`FR-AUD-11`, `NFR-SEC-05`, `NFR-AUD-01`, `NFR-OPS-03` and investigation [`2026-12-03-audio-podcast-support.md`](../investigations/2026-12-03-audio-podcast-support.md); accompanied by Proposed [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md); awaiting design review)*
> **Milestone:** `1i` — Podcast Transcripts on Request ([Requirements §4.9, §5 & §6](../requirements.md#49-podcast-audio--transcripts-approved-2026-12-03-by-project-owner-milestone-1i-with-1j-noted))
> **Requirements Covered:** `FR-AUD-01`, `FR-AUD-02`, `FR-AUD-03`, `FR-AUD-04`, `FR-AUD-05`, `FR-AUD-06`, `FR-AUD-07`, `FR-AUD-08`, `FR-AUD-09`, `FR-AUD-10`, `FR-AUD-11`, `NFR-SEC-05`, `NFR-AUD-01`, `NFR-OPS-03` *(plus cross-cutting `FR-DIG-08`, `FR-RES-01`–`03`, `FR-STATE-04`, `FR-SYNC-01`–`04`, `NFR-SEC-01`–`04`, `NFR-LLM-01`, `NFR-OPS-01`)*
> **Related ADRs:** [ADR 0001](../decisions/0001-tech-stack-and-container-topology.md), [ADR 0002](../decisions/0002-native-sync-api-and-detached-client-model.md), [ADR 0003](../decisions/0003-postgres-backed-job-queue-and-async-llm-pipeline.md), [ADR 0004](../decisions/0004-sync-watermark-aggregates-and-restore-epoch.md), [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md), **[ADR 0007 (Proposed)](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md)**
> **Prerequisite Specs:** [`1a`](1a-backend-ingestion-and-security.md), [`1b`](1b-sync-protocol-and-search.md), [`1c`](1c-client-ui-and-offline-shell.md), [`1d-ops`](1d-ops-setup-and-cli.md), [`1d`](1d-llm-adapter-and-enrichment.md), [`1e`](1e-deduplication-and-clustering.md), [`1f`](1f-mini-research-and-pdfs.md), [`1g`](1g-feedback-and-evaluation.md), [`1h`](1h-digests-newsletters-and-podcasts.md)
> **Source Investigation:** [`docs/investigations/2026-12-03-audio-podcast-support.md`](../investigations/2026-12-03-audio-podcast-support.md) *(owner decisions §9.1 `DP-1`–`DP-15`, §9.2 `DP-11`–`DP-17`, experiments `X-A2`–`X-A6`)*

---

## 1. Scope, Boundaries & Key Design Decisions

Milestone `1i` enables SmartRSS to **obtain, store, search, display, and ground podcast digest entries in full episode transcripts on demand** — using publisher-provided show-note transcripts automatically when present (zero download, zero GPU) and downloading/transcribing episode audio locally through a host-native `whisper.cpp` `whisper-server` when requested or triggered by per-entry Dig Deeper.

### 1.1 In Scope for `1i`
1. **Audio Items & "Transcribe Episode" (`FR-AUD-01`)**:
   - Any item with a validated `items.enclosure_url` (`FR-DIG-08`) is an audio item regardless of `feeds.content_kind` (supporting `article` feeds with podcast episodes such as *Latent Space* and *Interconnects*, as well as `digest` and `podcast` feeds).
   - Online-only interactive priority-10 action (`POST /api/v1/items/{id}/transcribe` and `smartrss audio transcribe <item>`) hidden when the feed's `audio_policy.mode == "off"` or global `audio_enabled == False`.
   - Live item transcript status (`none` | `queued` | `downloading` | `transcribing` | `ready` | `failed` with short sanitized reason); re-transcribing asks for confirmation and preserves any existing `is_current` transcript on failure.
2. **Per-Feed `audio_policy` & Mandatory Audit (`FR-AUD-02`)**:
   - `feeds.audio_policy` JSONB (`{mode: "off" | "on_demand", language: str | null, keep_audio_days: int | null}`, default `mode = "on_demand"`). `auto` is rejected with `422` in `1i` and reserved for `1j`.
   - Editable in Add Feed, Edit Feed, feed CLI, and offline via `feed_set_field` LWW mutations (`audio_policy.mode`, `audio_policy.language`, `audio_policy.keep_audio_days`).
   - Every change — including initial creation and reactivation of a feed — atomically writes **exactly one** `config_audio_policy_audit` row in `feedback_events` in the same transaction (`1g` `GD-09` pattern).
3. **Publisher Transcripts First (`FR-AUD-03`)**:
   - Pure deterministic stdlib HTML parser (`smartrss/domain/audio_transcript.py`) extracting timestamped, speaker-labelled paragraphs after a transcript heading across all observed layouts (Interconnects plain `<p><strong>`, `<span>`-wrapped, and Substack/Latent Space `<b>M:SS</b>` with optional speaker).
   - Rejects non-monotonic timestamps or transcripts shorter than `audio_publisher_transcript_min_words` (default `200`).
   - Runs automatically (cheap, CPU-only, offloaded via `asyncio.to_thread`) for audio items whose feed policy is not `off` (when `audio_enabled` and `audio_prefer_publisher_transcript` are true), during ingestion/extraction and `1h` digest reprocessing, without ever clobbering a user-triggered local transcript override.
4. **SSRF-Safe Streaming Audio Download & Rebuildable Cache (`FR-AUD-04`)**:
   - New `SafeHttpClient.fetch_to_file()` mode streaming directly to disk (`64 KiB` chunks, zero whole-file RAM buffering), re-validating DNS + IP pinning on every hop (`NFR-SEC-02`), enforcing audio size/stall/wall-clock limits, rejecting non-`identity` encodings, and requiring container magic-byte verification (MP3 ID3 or valid MPEG frame sync, MP4/M4A `ftyp`, Ogg `OggS`) on all accepted media types (`audio/*`, `application/octet-stream`, `binary/octet-stream`).
   - Configurable analytics redirect-prefix stripping (`strip_analytics_prefixes`) preserving the original `enclosure_url` on `audio_assets`.
   - Rebuildable disk-backed Docker volume (`audio_cache`, excluded from `make backup`, never served to clients) with configurable retention (default `14` days), total cap (default `20 GB`) with LRU eviction, starred-item immunity while starred, immediate eviction when items expire, and a free-space floor (default `5 GB`).
5. **Isolated Audio Decoding & Local `TranscriberAdapter` (`FR-AUD-05`, `NFR-SEC-05`, `NFR-AUD-01`, `NFR-OPS-03`)**:
   - Isolated subprocess (`smartrss/extract/audio_runner.py` + critical pure `smartrss/extract/audio_ops.py`) decoding cached audio to 16 kHz mono 16-bit PCM WAV under `RLIMIT_AS = 512 MiB`, `RLIMIT_CPU = 60 s`, `RLIMIT_FSIZE = max_wav_bytes`, `RLIMIT_NOFILE = 64`, `-protocol_whitelist file`, explicit container/codec allow-list (`mp3`, `aac`/`m4a`, `ogg`/`opus`/`vorbis`), sharing the single `MAX_CONCURRENT_HEAVY_SUBPROCESSES = 1` semaphore with PDF extraction to stay strictly within `mem_limit: 2g` (`1,920 MiB <= 2,048 MiB`).
   - Host-native `whisper.cpp` `whisper-server` (pinned commit `2747e205`, default `large-v3-turbo-q8_0` + Silero VAD `ggml-silero-v6.2.0.bin`, user `systemd` unit `deploy/systemd/smartrss-whisper.service`) behind `TranscriberAdapter` (`smartrss/audio/transcriber.py`) running inside `LOCK_LLM_SLOT` with an independent circuit breaker (`transcriber_breaker`) that releases jobs without consuming attempts on outage.
6. **Durable Versioned Transcript Storage (`FR-AUD-06`)**:
   - PostgreSQL `item_transcripts` table (versioned, unique current row per item, full provenance + quality flags, bounded segment/char limits sized for 4-hour episodes), permanent across item expiration, included in backups and `scripts/restore-drill.sh`.
7. **Transcript-Grounded Digest Entries & Dig Deeper (`FR-AUD-07`)**:
   - `TranscriptDigestSource` plugging into `1h`'s `DigestTextSource` hook to slice `[ts - pad, next_ts)` windows (capped at `audio_transcript_window_max_words`, default `900`), rewriting gists with `text_source = "transcript"`, `gist_source = "transcript"`, show-note headline as proper-noun authority, and an `"Audio transcript"` label in the UI.
   - Per-entry Dig Deeper on timestamped podcast entries uses an existing transcript or automatically starts transcription (publisher transcript first; supports 0-link timestamped entries) when `audio_policy.mode != "off"`.
8. **Transcript Search, On-Demand Fetch & Transcript View (`FR-AUD-08`)**:
   - Server FTS (`items.search_vector`, `D7`) indexes transcript text (weight `'D'`, capped to stay well under PG 1 MB `tsvector` limit) and adds `has_transcript` filter + transcript snippets to `GET /api/v1/search`.
   - `SyncItemDTO` carries summary fields only (`has_transcript`, `source`, `word_count`, `language`, `status`, `error_summary`); full timestamped text loads on demand from `GET /api/v1/items/{id}/transcript` and caches in Dexie v2 (`transcripts` table) only for opened items; detached search indexes cached transcripts only and clearly says so.
   - ReadingPane **Transcript** tab renders plain-text timestamped paragraphs (with speaker labels when provided) and external `enclosure_url#t=...` links (no in-app player, zero CSP change).
9. **Three-Level Configurable Settings (`FR-AUD-09`)**:
   - Level 1 infrastructure & hard ceilings (`.env` only), Level 2 app settings (`app_settings`, Settings → "Audio & Transcripts" card, `smartrss audio config get|set`), Level 3 per-feed `audio_policy`. Rejects out-of-range and above-ceiling values without silent clamping; exposes effective values and provenance (`default` | `env` | `env_ceiling` | `app_setting` | `feed`).
10. **Digest-Entry Tier Evaluation Mode (`FR-AUD-10`)**:
    - `digest_transcript_tiers` defaults to `False` (keeping headline-based tiers for highlighting until owner evaluation).
    - Extends `smartrss eval` with `digest-export`, `digest-rate`, and `digest-run` (plus `pytest -m live_llm`) comparing headline-based vs transcript-based tiers against owner ratings (reporting agreement and highlight-share delta).
11. **Audio Observability & Setup (`FR-AUD-11`, `NFR-OPS-03`)**:
    - `fetch_audio` and `transcribe_audio` metrics (bytes, audio duration, wall time, RTF, GPU seconds) in `stage_metrics`, `pipeline_runs`, and per-feed cost rollups.
    - System Health **Audio & Transcriber** card + `smartrss audio health` + `scripts/setup-server.sh` check and pinned `whisper-server` unit.

### 1.2 Explicitly Out of Scope (Non-Goals & Milestone `1j` Boundary)
- **Deferred to `1j`**: `audio_policy.mode = "auto"`, weekly GPU-minutes budget, quiet-hours scheduling for auto-transcription, whole-episode LLM summaries (`E-b`), LLM-generated chapters for episodes without timestamps (`E-c`), and clustering / "Also in your feeds" driven by transcript chapters.
- **Deferred (`DP-6`)**: In-app `<audio>` player, serving cached audio files from the API to clients, CSP `media-src` changes, and offline audio storage on clients (would require an [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md) revision).
- **Not in `1i`**: Speaker diarization for local transcripts (`DP-13`), non-English tested defaults (`DP-14`), a separate audio service or repository (`DP-2` / [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md)), and detached search over unopened transcripts.

### 1.3 Key Design Decisions

| ID | Topic | Decision | Rationale |
| :--- | :--- | :--- | :--- |
| **`1i-D01`** | Worker stages + host `whisper-server` | Add `fetch_audio` (I/O pool) and `transcribe_audio` (`LOCK_LLM_SLOT`) stages calling host-native `whisper-server` via `TranscriberAdapter` ([ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md)). | Reuses queue/leases/SSRF/breaker infrastructure cleanly; changing `TRANSCRIBER_BASE_URL` moves GPU work to another LAN host immediately. |
| **`1i-D02`** | Separate `transcript_status` on `items` vs `cache_status` on `audio_assets` (`D4`) | Store user-facing workflow status (`none`..`failed`) + short error on `items` (synced), and file cache state (`absent`/`downloading`/`present`/`evicted`/`failed`) on server-only `audio_assets`. | Publisher transcripts have no `audio_assets` row, and failed re-transcriptions must preserve `has_transcript = True` on `item_transcripts` while surfacing retry failure status (`FR-AUD-01`). |
| **`1i-D03`** | Isolated audio decoding via allow-listed `ffmpeg`/`ffprobe` sharing heavy semaphore (`NFR-SEC-05`, `F-01`) | Decode in `extract/audio_runner.py` (`RLIMIT_AS=512 MiB`, `RLIMIT_CPU=60 s`, `RLIMIT_FSIZE=max_wav_bytes`, `-protocol_whitelist file`, explicit `-f` + `-c:a`) writing temp WAVs to `AUDIO_CACHE_DIR/.work/` (never `/tmp` tmpfs) under shared `MAX_CONCURRENT_HEAVY_SUBPROCESSES = 1`. | Measured working at `RLIMIT_AS=512 MiB` on Ubuntu; preserves `compute_worst_case_container_memory_mib() == 1,920 MiB <= 2,048 MiB` (`mem_limit: 2g`); zero Python GPL wheel linking. |
| **`1i-D04`** | `whisper-server` real wire parameters (`T8`) | Request `response_format="verbose_json"` with explicit `token_timestamps="false"` and `no_language_probabilities="true"`, zero `prompt`, streaming multipart WAV upload in `64 KiB` chunks. | Verified in `whisper.cpp` `2747e205` `examples/server/server.cpp`: omitting `token_timestamps=false` wraps segments mid-word at 60 chars (`server.cpp:637,947`); omitting `no_language_probabilities=true` runs an extra language-detect pass (`server.cpp:1082`); streaming avoids 200+ MB worker RAM spikes. |
| **`1i-D05`** | Independent `transcriber_breaker` inside `LOCK_LLM_SLOT` (`L7`–`L10`) | Run `transcribe_audio` under `LOCK_LLM_SLOT` with its own `transcriber_breaker` + `app_settings.transcriber_unavailable_since`/`transcriber_last_error`, excluding `transcribe_audio` from `claim_next_job` while open. | Prevents iGPU contention (`X-A2`), never dead-letters on transcriber outage (`FR-AUD-05`), and keeps LLM enrichment & clustering running when `whisper-server` is offline (`L9`). |
| **`1i-D06`** | Non-clobbering publisher transcript cascade | Run publisher transcript parsing automatically on `poll_feed`/`extract_content`/`reprocess-digest` when `audio_policy.mode != "off"`, preferring `raw_summary` vs `extracted_html` by higher valid word count, and NEVER overwriting an existing `is_current` `source = "local"` transcript. | Zero GPU cost for Interconnects & Latent Space publisher transcripts (`FR-AUD-03`), while preserving explicit user `"Transcribe episode"` local overrides. |
| **`1i-D07`** | Transient transcript windows & tier lock (`FR-AUD-07`, `FR-AUD-10`, `S6`) | Slice `[ts - pad, next_ts)` (stopping at sponsor timestamps too) into a transient `transcript_window` (`<= 900` words) for LLM batching (`4` entries/batch) while keeping `digest_entries JSONB` compact (`<= 128 KiB`). Preserve headline `relevance_tier` while `digest_transcript_tiers = False`. | Prevents JSONB bloat (`S6`), matches X-A4 batching (~4K prompt tokens, 9 s/batch), and strictly enforces `DP-17` tier evaluation before changing highlighting. |
| **`1i-D08`** | Additive Dexie v2 `transcripts` store | Add `transcripts: "item_id, cached_at"` in Dexie `version(2)` (LRU cap `50`, cascade delete on item eviction) rather than embedding 100 KB transcripts into `items`. | Preserves `ADR 0005` compact sync stream (`DP-8`), zero migration loss for existing v1 stores, and clean detached search strictly over opened transcripts (`FR-AUD-08`). |
| **`1i-D09`** | Write-time ceiling rejection vs runtime lowered-ceiling safety (`FR-AUD-09`) | Reject all API/CLI/push writes outside valid ranges or above Level-1 `AUDIO_CEILING_*` env vars with explicit error naming the ceiling (never silently clamp); if an operator later lowers a Level-1 `.env` ceiling below an existing DB row, apply `min(db_val, ceiling)` at execution time with `source = "env_ceiling"` and a System Health warning. | Satisfies `FR-AUD-09` ("rejected, never clamped silently") while guaranteeing hard infrastructure ceilings can never be bypassed if `.env` is tightened later. |
| **`1i-D10`** | Audit on every `audio_policy` transition including create/reactivate (`FR-AUD-02`) | Write 1 `config_audio_policy_audit` row in `feedback_events` inside the same transaction on feed create, reactivate, online `PATCH`, CLI update, and offline `sync/push` `feed_set_field`. | Matches `FR-AUD-02` verbatim ("including the initial value when a feed is created or reactivated") via one shared `record_audio_policy_audit()` helper. |

### 1.4 Open Questions for Project Owner Confirmation
All major architectural choices were settled in `DP-1`–`DP-17` and `FR-AUD-01`–`FR-AUD-11`. Confirm these four minor design defaults before `Approved`:

| # | Question | Proposed Default | Alternative |
| :--- | :--- | :--- | :--- |
| **`1i-Q1`** | Default `whisper-server` port in `deploy/systemd/smartrss-whisper.service` & `.env.example` | **`8178`** bound to Docker bridge gateway IP (`172.17.0.1:8178`, `TRANSCRIBER_BASE_URL=http://host.docker.internal:8178`) — avoids colliding with `8080` (`web`), `8000` (`api`), `4180` (client), `11434` (Ollama), `8081` (`llama-server`). | Different default port. |
| **`1i-Q2`** | Isolated audio decoder dependency | **Debian `ffmpeg`/`ffprobe` binary** installed in `backend/Dockerfile` (`apt-get --no-install-recommends ffmpeg`) invoked strictly as an external allow-listed subprocess (clean MIT/GPL separation, verified at `RLIMIT_AS=512 MiB` on Ubuntu). | `PyAV` (`av`) wheel in `pyproject.toml` (bundles LGPL/GPL FFmpeg libs inside Python process). |
| **`1i-Q3`** | When per-entry Dig Deeper on a podcast triggers whole-episode transcription (`DP-5`), which entries get transcript-grounded gists once ready? | **Option A (Recommended):** Ground **all** timestamped non-sponsored entries on that episode (since the ~2 min GPU transcription is already paid; ~30–40 s LLM batch) AND run `enrich_digest_entry` on the clicked entry with any fetched linked article(s). | **Option B:** Rewrite only the single clicked entry's gist, leaving sibling timestamped entries headline-only until manually re-enriched. |
| **`1i-Q4`** | Single-shot vs chunked upload to `whisper-server` for very long episodes (`> 120 min`) | Single-shot HTTP request for episodes `<= 120 min` (zero boundary artifacts; LWiAI #258 103.5 min takes ~118 s); automatic **60-minute WAV chunking** with timestamp offsetting for episodes `> 120 min` (avoiding `whisper-server`'s hardcoded `600 s` `write_timeout` on 3–4 h episodes). | Single-shot for all durations up to `240 min` (risks hitting `whisper-server`'s `600 s` server timeout on slower hosts). |

---

## 2. Security Boundaries, Sandboxing, SSRF Streaming & Container Memory Budget (`S1`–`S6`, `NFR-SEC-02`, `NFR-SEC-03`, `NFR-SEC-05`)

Every new parsing, network, storage, subprocess, LLM, and UI boundary obeys [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md), [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md), and [`docs/review-checklist.md`](../review-checklist.md) `S1`–`S6`:

### 2.1 `SafeHttpClient.fetch_to_file()` — Streaming SSRF-Safe Audio Fetch (`FR-AUD-04`, `S2`)
Extend critical module `backend/src/smartrss/security/safe_http.py` with a dedicated streaming-to-file method (leaving existing in-memory `fetch()` untouched):

```python
AUDIO_ALLOWED_MEDIA_TYPES: frozenset[str] = frozenset({
    "application/octet-stream",
    "binary/octet-stream",
})
# Plus any normalized Content-Type starting with "audio/"

@dataclass(frozen=True, slots=True)
class StreamFileFetchResult:
    status_code: int
    final_url: str
    permanent_redirect_url: str | None
    headers: dict[str, str]
    content_type: str | None
    bytes_written: int
    sha256: str
    sniffed_container: Literal["mp3", "mp4", "ogg"]
```

**Security & streaming invariants**:
1. **Identical SSRF protection**: Uses `self.policy.validate_url(current_url)` + `SafeTransport` DNS validation & IP pinning + manual redirect loop (`max_redirects = 5`, re-validating every hop, e.g., `api.substack.com` `307` → `substackcdn.com`) + single stale-connection retry on pre-response `ReadError`/`WriteError`/`RemoteProtocolError` (`Y-06`/`L11`).
2. **Header media-type gate**: Accepts response ONLY if `media_type.startswith("audio/")` OR `media_type in ("application/octet-stream", "binary/octet-stream")`. Any other media type (`text/html`, `application/json`, `image/*`, etc.) raises `UnsupportedMediaTypeError` immediately before writing a byte.
3. **No compressed audio bombs**: Sends `Accept-Encoding: identity`. Rejects any non-`identity` `Content-Encoding` with `UnsupportedEncodingError` so wire bytes == disk bytes and compressed bombs cannot bypass `max_bytes`.
4. **Early & streaming byte caps**:
   - Checks `Content-Length` header if present (rejects immediately with `ResponseTooLargeError` if `> max_bytes`).
   - Handles missing `Content-Length` (observed on `podcasts.beehiiv.com` in `X-A6`) by counting `bytes_written` on every streamed chunk and raising `ResponseTooLargeError` the instant `bytes_written > max_bytes`.
5. **Mandatory magic-byte sniffing on EVERY audio response** (including `audio/*`, defeating lying `Content-Type` headers, `FR-AUD-04`):
   - Buffers the first `<= 64` bytes (or until EOF if `< 64` bytes) before creating/flushing the output file, then runs pure `sniff_audio_container(head: bytes) -> Literal["mp3", "mp4", "ogg"] | None`:
     - **`mp3`**: `head[:3] == b"ID3"` OR valid MPEG audio frame sync (`len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0 and (head[1] & 0x18) != 0x08 and (head[1] & 0x06) != 0x00`).
     - **`mp4`**: `len(head) >= 12 and head[4:8] == b"ftyp"` with box size `>= 12` and 4-byte ASCII printable major brand (e.g., `M4A `, `M4B `, `mp42`, `isom`, `dash`, `iso2`).
     - **`ogg`**: `head[:4] == b"OggS"`.
     - Anything else (HTML, WAV, RIFF, PNG, ZIP, M3U8 `#EXTM3U`, empty) → raises `UnsupportedMediaTypeError`!
6. **Zero whole-file RAM buffering & atomic cleanup**:
   - Streams `64 KiB` chunks to `dest_path` (mode `0600` temp file under `AUDIO_CACHE_DIR/.tmp/`) via `asyncio.to_thread` file writes while updating `hashlib.sha256()` incrementally. Peak RAM `< 1 MiB` even for 300 MB files (`X-A6` previously hit 203 MB RSS for an 85 MB file).
   - Enforces both per-chunk idle `stall_timeout` (default `30 s`) and overall `total_timeout` (default `600 s`) via `_iter_raw_with_stall_timeout`, formatting transfer progress on timeout (`TR-06`).
   - On ANY exception (`ResponseTooLargeError`, `UnsupportedMediaTypeError`, `SafeHttpTimeoutError`, `SSRFBlockedError`, `CancelledError`), closes and unlinks `dest_path` in `finally:`.

### 2.2 Analytics Redirect Prefix Stripping (`FR-AUD-04`, `DP-9`)
Pure function `strip_analytics_prefixes(enclosure_url: str, prefixes: Sequence[str]) -> str` in critical module `smartrss/domain/audio.py`:
- Default configurable prefix list (`DEFAULT_AUDIO_ANALYTICS_PREFIXES`):
  - `chtbl.com/track/` (Chartable)
  - `pdst.fm/e/` (Podsights)
  - `dts.podtrac.com/redirect.mp3/` & `dts.podtrac.com/redirect.m4a/` (Podtrac)
  - `pscrb.fm/rss/p/` (Podscribe)
  - `op3.dev/e/` (OP3)
  - `chrt.fm/track/`
  - `claritaspod.com/measure/`
  - `tracking.swap.fm/track/`
- Iteratively strips up to `3` chained prefixes:
  - Matches normalized `host + path` prefix case-insensitively.
  - Handles tracker prefixes that embed an opaque campaign segment before the inner URL (e.g., `chtbl.com/track/<id>/https://...` or `pscrb.fm/rss/p/example.com/ep.mp3`): if the remainder begins with `http://` or `https://` use it directly; if the remainder contains `/https://` or `/http://` take from that scheme onward; otherwise prepend `https://` to the remainder after any single tracking ID segment when the prefix ends with `/track/` or directly to the remainder for `/e/`/`/p/`/`/redirect.mp3/`.
  - Re-validates the candidate result with `sanitize_enclosure_url(...)` (`S4`: `http(s)` only, valid host, no credentials/control chars, `<= 2048` chars). If stripping produces an invalid URL, falls back safely to the unstripped URL.
- Both `audio_assets.enclosure_url` (original) and `audio_assets.fetch_url` (stripped) are persisted on record.

### 2.3 Isolated Audio Decoding Subprocess & Worker Container Memory Budget (`NFR-SEC-05`, `S1`, `S5`, `F-01`)
New modules:
- `backend/src/smartrss/extract/audio_ops.py` *(pure critical module `>= 90%` coverage: magic-byte container sniffing, `ffprobe` JSON container/codec allow-list validation, exact `ffmpeg` argv builder, WAV RIFF header/duration verification, path-jail validation)*
- `backend/src/smartrss/extract/audio_runner.py` *(isolated subprocess entrypoint invoked as `python -m smartrss.extract.audio_runner`)*
- `backend/src/smartrss/extract/client.py`: adds `decode_audio_isolated(...)` and unifies `_PDF_SEMAPHORES` into `_HEAVY_SEMAPHORES` (`MAX_CONCURRENT_HEAVY_SUBPROCESSES = 1`).

**Subprocess isolation controls**:
1. **Path jail & read-only input (`S1`)**: Parent verifies `input_path` resolves strictly inside `AUDIO_CACHE_DIR` (regular file, no symlinks, `<uuid>.<ext>` name) and creates a fresh empty temp output path `AUDIO_CACHE_DIR/.work/<uuid>.wav` (disk-backed `audio_cache` volume, **NEVER** `/tmp` tmpfs which counts against container RAM!).
2. **Hard resource limits applied BEFORE executing `ffprobe`/`ffmpeg`**:
   - `RLIMIT_AS = 512 MiB` (verified experimentally on Ubuntu with real `ffprobe` and `ffmpeg -threads 1` MP3 decode)
   - `RLIMIT_CPU`: `10 s` for `ffprobe`, `min(60, wall_timeout)` s for `ffmpeg`
   - `RLIMIT_NOFILE = 64`
   - `RLIMIT_FSIZE`: `0` for `ffprobe`; `max_duration_seconds * 32_000 + 1_048_576` bytes for `ffmpeg` (tight upper bound matching 16 kHz × 2 bytes/sample × `max_duration_seconds` + 1 MiB header slack — a crafted decompression bomb cannot fill disk!)
   - Stripped child environment (`PATH` and `PYTHONDONTWRITEBYTECODE=1` only; zero DB credentials, API keys, or `HTTP_PROXY` vars, `S3`).
   - `start_new_session=True` + parent wall-clock timeout (`AUDIO_DECODE_TIMEOUT_SECONDS = 90.0`) with process-group `SIGKILL` (`_kill_process_group(proc.pid)`).
3. **Zero network access & strict container/codec allow-list (`NFR-SEC-05`)**:
   - Step 1: Pure Python `sniff_audio_container(head)` verifies magic bytes (`mp3`, `mp4`, `ogg`) before any FFmpeg binary starts.
   - Step 2: Invokes `ffprobe -v error -protocol_whitelist file -select_streams a:0 -show_entries format=format_name,duration:stream=codec_name,codec_type -of json -- <input_path>`.
   - Step 3: `audio_ops.validate_probe_output(...)` enforces:
     - `format_name` matches the sniffed container allow-list:
       - `mp3` → `format_name` contains `"mp3"`, `codec_name == "mp3"`
       - `mp4` → `format_name` intersects `{"mov", "mp4", "m4a"}`, `codec_name in {"aac", "mp3"}`
       - `ogg` → `format_name == "ogg"`, `codec_name in {"opus", "vorbis"}`
     - `codec_type == "audio"`.
     - If container header `duration` is finite and `> max_duration_seconds`, aborts early with `status = "skipped_guardrail"` (without wasting CPU decoding).
   - Step 4: Invokes `ffmpeg` with **explicit** demuxer and decoder forced on argv (`-protocol_whitelist file -f <demuxer> -c:a <decoder>`):
     ```text
     ffmpeg -nostdin -hide_banner -loglevel error -threads 1 \
       -protocol_whitelist file -f <demuxer> -c:a <decoder> \
       -i <input_path> -vn -sn -dn -map 0:a:0 \
       -ac 1 -ar 16000 -c:a pcm_s16le -t <max_duration_seconds + 1> \
       -f wav -y <output_wav_path>
     ```
     (`demuxer`: `mp3` | `mov` | `ogg`; `decoder`: `mp3` | `aac` | `libopus`/`opus` | `vorbis`). No network protocols, no playlists/concat/HLS/DASH, no video/subtitle/data decoders can ever run!
   - Step 5: `audio_ops.inspect_wav_duration(output_wav_path)` verifies valid RIFF/WAVE PCM 16 kHz mono 16-bit header and computes true decoded `duration_s = data_bytes / 32000.0`. If `duration_s > max_duration_seconds` (catching lying duration headers!), unlinks `output_wav_path` and returns `status = "skipped_guardrail"`.
4. **Worker Container Memory Budget Proof (`F-01`, `Z-06`)**:
   - `docker-compose.yml` keeps `worker.mem_limit: 2g` (`2,048 MiB`).
   - Audio downloads stream in `64 KiB` chunks (`0.06 MiB`) directly to the disk-backed `audio_cache` volume; audio decoding shares `MAX_CONCURRENT_HEAVY_SUBPROCESSES = 1` (`512 MiB`) with PDF extraction; `TranscriberAdapter` streams the decoded WAV from disk in `64 KiB` chunks.
   - `compute_worst_case_container_memory_mib()` remains:
     `184 (base) + 4 × 50 (PDF I/O buffers) + 2 × 512 (HTML) + 1 × 512 (heavy: PDF OR audio decode) = 1,920 MiB <= 2,048 MiB`.
   - `worker.pids_limit: 128` remains ample (`ffmpeg -threads 1` spawns `< 6` threads).

### 2.4 Host-Native Transcriber Boundary & Static Guard (`NFR-SEC-05`, `S2`, `S3`)
- `smartrss/audio/transcriber.py` is registered as the second narrow operator-configured local-inference exception alongside `smartrss/llm/adapter.py` in the `S2` static guard test (`test_no_direct_httpx_outside_safe_http`), and is statically verified to set `follow_redirects=False` and `trust_env=False` on its `httpx.AsyncClient`.
- `TRANSCRIBER_BASE_URL` is Level-1 environment-only (never writable via API or settings).
- `deploy/systemd/smartrss-whisper.service` binds strictly to the Docker bridge IP (default `172.17.0.1:8178`, NEVER `0.0.0.0`), passes NO `--convert` flag, and documents why (`whisper-server` exposes unauthenticated `POST /load`).
- `TRANSCRIBER_API_KEY` is redacted from every exception/log/health error string via `redact_secret(...)` (`S3`).

### 2.5 Untrusted Transcript Content & Client Isolation (`NFR-SEC-03`, `NFR-SEC-05`, `B4`)
- Transcripts (both local and publisher) are strictly untrusted external text:
  - In LLM prompts, transcript windows are escaped via `_escape_untrusted_text(...)` and fenced inside `<untrusted_digest_entries_{nonce}>...</untrusted_digest_entries_{nonce}>` with the immutable `SECURITY RULE` suffix.
  - Whisper `prompt` is **never** populated from feed/item content (`FR-AUD-05`, `X-A3`).
  - On the client, transcript segments, speaker labels, and provenance render strictly as plain React text nodes (never `dangerouslySetInnerHTML`), and timestamp links pass through `safeExternalHref(...)` (`http:` / `https:` only) with `target="_blank" rel="noopener noreferrer"`.
  - `deploy/nginx/security-headers.conf` CSP is **unchanged** (no `media-src` relaxation in `1i`).
  - `audio_cache` is mounted `:ro` on `api` **solely** for `statvfs` / disk-usage stats in System Health; zero API routes open, read, or serve audio files.

---

## 3. Database Schema, Reversible Migration `0010`, Sync Guards & Lock Hierarchy

### 3.1 Schema Additions

#### `feeds` Addition
| Column | Type | Default | Constraint | Synced? | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `audio_policy` | `JSONB` | `'{"mode":"on_demand","language":null,"keep_audio_days":null}'::jsonb` | `NOT NULL CHECK (jsonb_typeof(audio_policy) = 'object' AND audio_policy->>'mode' IN ('off', 'on_demand'))` | Yes | Per-feed audio policy (`FR-AUD-02`; `'auto'` reserved for `1j`; per-field offline LWW via `field_updated_at['audio_policy.*']`) |

#### `items` Additions
| Column | Type | Default | Constraint | Synced? | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `transcript_status` | `TEXT` | `'none'` | `NOT NULL CHECK (transcript_status IN ('none', 'queued', 'downloading', 'transcribing', 'ready', 'failed'))` | Yes | User-visible transcription workflow status (`FR-AUD-01`, `D4`) |
| `transcript_error` | `TEXT` | `NULL` | `CHECK (transcript_error IS NULL OR char_length(transcript_error) <= 300)` | Yes | Short sanitized error reason when `transcript_status = 'failed'` or waiting message during outage |

#### New Table: `audio_assets` (Server-Only Rebuildable Cache Metadata)
| Column | Type | Default | Constraint | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `UUID` (PK) | `uuid4` | `NOT NULL` | Asset identifier |
| `item_id` | `UUID` (FK → `items.id ON DELETE CASCADE`) | — | `NOT NULL UNIQUE` | 1:1 with audio item (`uq_audio_assets_item_id`) |
| `enclosure_url` | `TEXT` | — | `NOT NULL CHECK (char_length(enclosure_url) <= 2048)` | Original validated enclosure URL kept on record (`DP-9`) |
| `fetch_url` | `TEXT` | — | `NOT NULL CHECK (char_length(fetch_url) <= 2048)` | URL fetched after analytics-prefix stripping (`FR-AUD-04`) |
| `final_url` | `TEXT` | `NULL` | `CHECK (final_url IS NULL OR char_length(final_url) <= 2048)` | Post-redirect URL |
| `cache_status` | `TEXT` | `'absent'` | `NOT NULL CHECK (cache_status IN ('absent', 'downloading', 'present', 'evicted', 'failed'))` | Cache file lifecycle (`D4`) |
| `storage_path` | `TEXT` | `NULL` | `CHECK (storage_path IS NULL OR storage_path ~ '^[0-9a-f-]{36}\.(mp3|m4a|ogg)$')` | Relative filename inside `AUDIO_CACHE_DIR` (`NULL` when absent/evicted; regex blocks path traversal) |
| `bytes` | `BIGINT` | `NULL` | `CHECK (bytes IS NULL OR bytes >= 0)` | File size on disk in bytes |
| `sha256` | `TEXT` | `NULL` | `CHECK (sha256 IS NULL OR char_length(sha256) = 64)` | Streamed SHA-256 hex digest |
| `duration_s` | `DOUBLE PRECISION` | `NULL` | `CHECK (duration_s IS NULL OR duration_s >= 0)` | Verified decoded audio duration in seconds |
| `container` | `TEXT` | `NULL` | `CHECK (container IS NULL OR container IN ('mp3', 'mp4', 'ogg'))` | Sniffed & probe-verified container |
| `codec` | `TEXT` | `NULL` | `CHECK (codec IS NULL OR codec IN ('mp3', 'aac', 'opus', 'vorbis'))` | Probe-verified audio codec |
| `content_type` | `TEXT` | `NULL` | `CHECK (content_type IS NULL OR char_length(content_type) <= 128)` | Normalized HTTP `Content-Type` |
| `downloaded_at` | `TIMESTAMPTZ` | `NULL` | | Timestamp download completed (retention clock) |
| `last_accessed_at` | `TIMESTAMPTZ` | `NULL` | | Updated on cache hit / transcription use (LRU eviction clock) |
| `evicted_at` | `TIMESTAMPTZ` | `NULL` | | Timestamp file was evicted from disk |
| `error_message` | `TEXT` | `NULL` | `CHECK (error_message IS NULL OR char_length(error_message) <= 500)` | Last download/decode error |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `now()` | `NOT NULL` | Timestamps |

Indexes on `audio_assets`:
- `ix_audio_assets_present_lru ON audio_assets (COALESCE(last_accessed_at, downloaded_at) ASC, id ASC) WHERE cache_status = 'present'` (fast LRU & retention eviction sweep).

#### New Durable Table: `item_transcripts` (Versioned Permanent History, Backed Up & Restore-Drilled)
| Column | Type | Default | Constraint | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `id` | `UUID` (PK) | `uuid4` | `NOT NULL` | Transcript version ID |
| `item_id` | `UUID` (FK → `items.id ON DELETE CASCADE`) | — | `NOT NULL` | Parent audio item |
| `audio_asset_id` | `UUID` (FK → `audio_assets.id ON DELETE SET NULL`) | `NULL` | | Source audio asset (`NULL` for `source = 'publisher'`) |
| `is_current` | `BOOLEAN` | `TRUE` | `NOT NULL` | Unique partial index `uq_item_transcripts_current (item_id) WHERE is_current` |
| `source` | `TEXT` | — | `NOT NULL CHECK (source IN ('publisher', 'local'))` | Origin (`FR-AUD-03`, `FR-AUD-05`) |
| `engine` | `TEXT` | — | `NOT NULL CHECK (char_length(engine) BETWEEN 1 AND 64)` | `'publisher'` or configured `TRANSCRIBER_ENGINE` (e.g. `'whisper.cpp'`) |
| `model` | `TEXT` | `NULL` | `CHECK (model IS NULL OR char_length(model) <= 200)` | e.g., `'large-v3-turbo-q8_0'` (`NULL` for publisher) |
| `engine_build` | `TEXT` | `NULL` | `CHECK (engine_build IS NULL OR char_length(engine_build) <= 128)` | Pinned `whisper.cpp` commit/build (e.g. `'2747e205'`) |
| `vad_enabled` | `BOOLEAN` | `NULL` | | `TRUE`/`FALSE` for local; `NULL` for publisher |
| `language` | `TEXT` | `'en'` | `NOT NULL CHECK (char_length(language) BETWEEN 2 AND 16)` | Effective ISO language code |
| `audio_duration_s` | `DOUBLE PRECISION` | `NULL` | `CHECK (audio_duration_s IS NULL OR audio_duration_s >= 0)` | Episode duration in seconds |
| `transcribe_wall_ms` | `INT` | `NULL` | `CHECK (transcribe_wall_ms IS NULL OR transcribe_wall_ms >= 0)` | Wall-clock transcription time in ms (`NULL` for publisher) |
| `word_count` | `INT` | `0` | `NOT NULL CHECK (word_count >= 0)` | Total words in `text` |
| `char_count` | `INT` | `0` | `NOT NULL CHECK (char_length(text) <= 1000000 AND char_count >= 0)` | Total chars in `text` |
| `segment_count` | `INT` | `0` | `NOT NULL CHECK (segment_count >= 0)` | Number of elements in `segments` |
| `text` | `TEXT` | — | `NOT NULL` | Joined plain text (bounded by `audio_transcript_max_chars`, used for FTS) |
| `segments` | `JSONB` | — | `NOT NULL CHECK (jsonb_typeof(segments) = 'array' AND jsonb_array_length(segments) <= 20000)` | Ordered `[{start_ms: int, end_ms: int, text: str, speaker: str \| null}]` (`<= 2 MiB` serialized UTF-8 JSON, `S6`) |
| `quality_flags` | `JSONB` | `'[]'::jsonb` | `NOT NULL CHECK (jsonb_typeof(quality_flags) = 'array')` | Quality markers (`repeated_segment_loop`, `high_no_speech_ratio`, `low_word_density`, `truncated`) |
| `created_at` | `TIMESTAMPTZ` | `now()` | `NOT NULL` | Creation timestamp |

Indexes on `item_transcripts`:
- `CREATE UNIQUE INDEX uq_item_transcripts_current ON item_transcripts (item_id) WHERE is_current;`
- `CREATE INDEX ix_item_transcripts_item_created ON item_transcripts (item_id, created_at DESC);`

#### `feedback_events` Constraint Update (`FR-AUD-02`)
- Drop & recreate `ck_feedback_events_target_type_match` adding `(target_type = 'feed' AND feedback_type = 'config_audio_policy_audit')` alongside `'config_fetch_pdfs_audit'`.

#### `stage_metrics` & `pipeline_runs` Additions (`FR-AUD-11`)
- `stage_metrics`:
  - `audio_bytes BIGINT NULL CHECK (audio_bytes IS NULL OR audio_bytes >= 0)`
  - `audio_duration_s DOUBLE PRECISION NULL CHECK (audio_duration_s IS NULL OR audio_duration_s >= 0)`
  - `audio_realtime_factor DOUBLE PRECISION NULL CHECK (audio_realtime_factor IS NULL OR audio_realtime_factor >= 0)` *(defined as `wall_seconds / audio_duration_s`; e.g., `0.022` = `45×` real time)*
- `pipeline_runs`:
  - `audio_fetched INT NOT NULL DEFAULT 0`
  - `audio_transcribed INT NOT NULL DEFAULT 0`
  - `total_audio_gpu_ms BIGINT NOT NULL DEFAULT 0`

#### `app_settings` Additions (`FR-AUD-09`, `FR-AUD-10`)
- **19 synced Level-2 columns** (see §4.2 for exact types, defaults, and DB `CHECK` bounds).
- **2 worker-owned internal operational columns** (never client-synced, never written by `GET /api/v1/system/health`, matching `1d`/`1e` outage columns):
  - `transcriber_unavailable_since TIMESTAMPTZ NULL`
  - `transcriber_last_error TEXT NULL`

### 3.2 Reversible Migration `0010_milestone_1i_audio.py` (`D1`/`D5`)
- `revision = "0010_milestone_1i_audio"`, `down_revision = "0009_milestone_1h_digests"`.
- `upgrade()`:
  1. Adds `audio_policy` + `CHECK` to `feeds`.
  2. Adds `transcript_status`, `transcript_error` + `CHECK`s to `items`.
  3. Creates `audio_assets` and `item_transcripts` with all constraints and indexes.
  4. Replaces `ck_feedback_events_target_type_match` to allow `'config_audio_policy_audit'`.
  5. Adds audio telemetry columns to `stage_metrics` and `pipeline_runs`.
  6. Adds the 19 Level-2 audio columns (with `CHECK` constraints) + 2 operational outage columns to `app_settings`.
  7. If `app_settings` row `1` exists, acquires `sync_state` (`id = 1`), advances `current_seq` by `1`, and records `('app_settings', APP_SETTINGS_ENTITY_ID, 'upsert')` in `sync_changes` so upgraded clients immediately pull the new defaults.
- `downgrade()`:
  1. Drops the 21 new columns from `app_settings`.
  2. Drops the audio telemetry columns from `pipeline_runs` and `stage_metrics`.
  3. Deletes any `feedback_events WHERE feedback_type = 'config_audio_policy_audit'` and restores `0008`'s `ck_feedback_events_target_type_match`.
  4. Drops `item_transcripts` and `audio_assets`.
  5. Drops `transcript_error` and `transcript_status` from `items`.
  6. Drops `audio_policy` from `feeds`.
- Verified via full `upgrade → downgrade → upgrade` roundtrip on real PostgreSQL (`1i-T01`).

### 3.3 `SyncLogWriter` Guards & Restore Drill (`D2`, `T9`)
- **`FEED_SYNCED_COLUMNS`**: add `"audio_policy"`.
- **`ITEM_SYNCED_COLUMNS`**: add `"transcript_status"`, `"transcript_error"`.
- **`APP_SETTINGS_SYNCED_COLUMNS`**: add all 19 Level-2 audio settings columns *(do NOT add `transcriber_unavailable_since` or `transcriber_last_error`)*.
- **`SYNCED_TABLES`**: add `"item_transcripts"` mapping to `("item", obj.item_id)` in `_entity_requires_sync(...)` so every transcript insert/version flip MUST emit `SyncEvent("item", item_id, "upsert")` in the same transaction (`D2`).
- **`audio_assets`**: intentionally NOT in `SYNCED_TABLES` (server-only cache metadata; eviction never emits sync traffic).
- **`feedback_events`**: `config_audio_policy_audit` returns `None` from `_entity_requires_sync` (identical to `config_fetch_pdfs_audit`, while the accompanying `Feed` mutation emits `SyncEvent("feed", feed_id, "upsert")`).
- **`scripts/restore-drill.sh` (`T9`, `FR-AUD-06`)**:
  - Add **`item_transcripts`** to `DRILL_TABLES` so every restore drill verifies transcripts survive backup/restore with exact row count parity on fresh dumps and non-empty preservation on existing dumps.
  - Extend the automated restore-drill test (`1i-T11`) to verify: (a) `item_transcripts` (including `segments` JSONB, provenance, and `is_current`), `feeds.audio_policy`, `items.transcript_status`, and `config_audio_policy_audit` survive `backup.sh` → `restore-drill.sh`, (b) `backups/` contains zero audio files from `audio_cache`, and (c) after restoring onto an empty `audio_cache` volume, `evict_audio_cache()` reconciles missing-file `audio_assets` to `cache_status = 'evicted'` without touching `item_transcripts`!

### 3.4 Global 9-Level Lock Hierarchy (`C10`)
`audio_assets` and `item_transcripts` are child tables of `items` and sit strictly at Level 4 alongside `research_sources`:
```text
categories (id ASC)
  → feeds (id ASC)
    → items (id ASC)
      → research_sources / audio_assets / item_transcripts (item_id ASC)
        → clusters (id ASC)
          → feedback_events
            → jobs
              → app_settings (id = 1)
                → sync_state (id = 1)
```
**Stage & endpoint adherence**:
- `POST /api/v1/items/{id}/transcribe`: `items (FOR UPDATE)` → `jobs (enqueue fetch_audio / transcribe_audio)` → `sync_state`.
- `fetch_audio` Step 2 (mark downloading): `items (FOR UPDATE)` → `audio_assets (upsert downloading)` → `sync_state`.
- `fetch_audio` Step 4 (commit download): `items (FOR UPDATE)` → `audio_assets (update present)` → `jobs (enqueue transcribe_audio + fenced complete)` → `sync_state` *(only if `transcript_status` changed)*.
- `transcribe_audio` Step 4 (commit transcript): `items (FOR UPDATE)` → `audio_assets (touch last_accessed_at / evict if keep_audio_days=0)` → `item_transcripts (flip old is_current=FALSE, insert new is_current=TRUE)` → `items (transcript_status='ready', rebuild search_vector)` → `jobs (chain digest grounding + fenced complete)` → `sync_state`.
- Publisher transcript persistence (in `poll_feed` / `extract_content` / `reprocess-digest` / Dig Deeper): `items (FOR UPDATE)` → `item_transcripts` → `items (transcript_status='ready', rebuild search_vector)` → `sync_state`.
- `feed` create/reactivate/PATCH/`sync/push` `audio_policy`: `categories (FOR SHARE)` → `feeds (FOR UPDATE)` → `feedback_events (INSERT config_audio_policy_audit)` → `sync_state`.
- `expire_items`: commits expired `items` batch first, then invokes post-commit `evict_audio_cache_for_items(batch_ids)` (each item evicted in a short transaction acquiring `items` → `audio_assets`, zero `sync_state`).

---

## 4. Three-Level Configurable Audio Settings (`FR-AUD-09`)

Pure registry & validator module: **`backend/src/smartrss/domain/audio_config.py`** (critical module, `>= 90%` coverage).

### 4.1 Level 1 — Infrastructure & Hard Ceilings (`.env` / `Settings` Only; Never Writable via API)

| Env Var | Type | Default | Valid Range | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `TRANSCRIBER_RUNTIME` | `Literal["whisper_server"]` | `"whisper_server"` | `{"whisper_server"}` | Active transcriber runtime profile (`DP-11`; extensible to `parakeet_server`) |
| `TRANSCRIBER_BASE_URL` | `str` | `""` | Empty or `http(s)://host[:port][/path]` (no creds/query/fragment) | Host-native or LAN transcriber endpoint (e.g. `http://host.docker.internal:8178`) |
| `TRANSCRIBER_API_KEY` | `str` | `""` | `0..512` chars | Optional bearer secret (redacted in logs/errors, `S3`) |
| `TRANSCRIBER_ENGINE` | `str` | `"whisper.cpp"` | `1..64` chars | Engine label recorded in `item_transcripts.engine` & health |
| `TRANSCRIBER_MODEL` | `str` | `"large-v3-turbo-q8_0"` | `1..200` chars | Model label recorded in `item_transcripts.model` & health |
| `TRANSCRIBER_BUILD` | `str` | `""` | `0..128` chars | Pinned `whisper.cpp` commit/build string (e.g. `2747e205`, `NFR-OPS-03`) |
| `TRANSCRIBER_VAD_AVAILABLE` | `bool` | `True` | `bool` | Whether the configured `whisper-server` was launched with `--vad-model` |
| `TRANSCRIBER_HEALTH_CACHE_SECONDS` | `int` | `30` | `5..300` | Health probe cache TTL |
| `AUDIO_CACHE_DIR` | `str` | `"/var/lib/smartrss/audio"` | Non-empty absolute path | Disk-backed audio cache volume path (excluded from backups) |
| `AUDIO_CEILING_MAX_FILE_MB` | `int` | `500` | `50..2048` | Hard ceiling for `audio_max_file_mb` |
| `AUDIO_CEILING_MAX_DURATION_MINUTES` | `int` | `360` | `30..720` | Hard ceiling for `audio_max_duration_minutes` |
| `AUDIO_CEILING_MAX_CACHE_GB` | `int` | `100` | `1..1000` | Hard ceiling for `audio_cache_max_gb` |
| `AUDIO_CEILING_MAX_RETENTION_DAYS` | `int` | `365` | `1..3650` | Hard ceiling for `audio_retention_days` & `feeds.audio_policy.keep_audio_days` |

### 4.2 Level 2 — App Settings (`app_settings`, Online-Only Edit, Synced to Clients for Display)

| Column / Setting | SQL Type | Default | Valid Range | Level-1 Ceiling |
| :--- | :--- | :--- | :--- | :--- |
| `audio_enabled` | `BOOLEAN` | `TRUE` | `bool` | — |
| `audio_retention_days` | `INT` | `14` | `0..3650` (`0` = evict after transcribe) | `AUDIO_CEILING_MAX_RETENTION_DAYS` |
| `audio_cache_max_gb` | `INT` | `20` | `1..1000` | `AUDIO_CEILING_MAX_CACHE_GB` |
| `audio_free_space_floor_gb` | `INT` | `5` | `1..500` | — |
| `audio_max_file_mb` | `INT` | `300` | `10..2048` | `AUDIO_CEILING_MAX_FILE_MB` |
| `audio_max_duration_minutes` | `INT` | `240` | `5..720` | `AUDIO_CEILING_MAX_DURATION_MINUTES` |
| `audio_download_stall_seconds` | `SMALLINT` | `30` | `5..120` | — |
| `audio_download_wall_seconds` | `SMALLINT` | `600` | `60..1800` | — |
| `audio_transcribe_wall_seconds` | `SMALLINT` | `900` | `60..3600` | — |
| `audio_vad_enabled` | `BOOLEAN` | `TRUE` | `bool` | — |
| `audio_default_language` | `TEXT` | `'en'` | Allow-listed Whisper ISO 639-1 codes + `'auto'` | — |
| `audio_analytics_prefixes` | `JSONB` | `DEFAULT_AUDIO_ANALYTICS_PREFIXES` | JSON array of `0..64` lowercase `host/path/` strings (`<= 128` chars each, no scheme/whitespace/wildcards) | — |
| `audio_prefer_publisher_transcript` | `BOOLEAN` | `TRUE` | `bool` | — |
| `audio_publisher_transcript_min_words` | `INT` | `200` | `50..5000` | — |
| `audio_transcript_window_pad_seconds` | `SMALLINT` | `10` | `0..60` | — |
| `audio_transcript_window_max_words` | `INT` | `900` | `100..4000` | — |
| `audio_transcript_max_segments` | `INT` | `5000` | `500..20000` | — |
| `audio_transcript_max_chars` | `INT` | `400000` | `50000..1000000` | — |
| `digest_transcript_tiers` | `BOOLEAN` | `FALSE` | `bool` (`FR-AUD-10` — off until eval reviewed) | — |

### 4.3 Level 3 — Per-Feed `feeds.audio_policy` (`FR-AUD-02`, `FR-AUD-09`)

```json
{
  "mode": "on_demand",
  "language": null,
  "keep_audio_days": null
}
```
- **`mode`**: `"off"` | `"on_demand"` (default `"on_demand"`; `"auto"` explicitly rejected with `422` message `"Audio mode 'auto' is reserved for milestone 1j; valid values in 1i are 'off' and 'on_demand'"`).
- **`language`**: `null` (inherits `app_settings.audio_default_language`) OR allow-listed ISO 639-1 code / `"auto"`.
- **`keep_audio_days`**: `null` (inherits `app_settings.audio_retention_days`) OR integer `0..AUDIO_CEILING_MAX_RETENTION_DAYS`.
- **Offline LWW support (`sync/push` `feed_set_field`)**:
  - `"audio_policy.mode"` (value rank: `{"off": 1, "on_demand": 2}`)
  - `"audio_policy.language"` (value rank: `"" if val is None else str(val)`)
  - `"audio_policy.keep_audio_days"` (value rank: `(-1,) if val is None else (int(val),)`)
  - Granular timestamps stored in `feeds.field_updated_at["audio_policy.mode"]`, `["audio_policy.language"]`, `["audio_policy.keep_audio_days"]` (matching `research_policy.fetch_pdfs` & `research_policy.enabled`, `C7`).
- **Mandatory atomic audit (`FR-AUD-02`, `GD-09`)**:
  - Shared helper `record_audio_policy_audit(session, feed_id, previous_policy, new_policy, origin, device_id, effective_ts, client_mutation_id=None)` inserts exactly one `feedback_events` row (`target_type = 'feed'`, `feedback_type = 'config_audio_policy_audit'`, `payload = {"previous": ..., "current": ..., "origin": ...}`) in the same transaction on:
    1. Feed creation (`POST /api/v1/feeds`, `smartrss feeds add`, OPML import) — ALWAYS writes 1 row (`previous = None`, `current = normalized_policy`).
    2. Feed reactivation (unsubscribed → active) — ALWAYS writes 1 row (`previous = old_policy`, `current = new_policy`, `origin = "reactivate"`).
    3. Online `PATCH /api/v1/feeds/{id}`, CLI `smartrss feeds set-audio`, and offline `sync/push` `feed_set_field` (`audio_policy.*`) — writes 1 row whenever `new_policy != previous_policy` (for `sync/push`, only when LWW outcome is `"applied"` and the effective policy changed).

### 4.4 Validation & Effective-Value Provenance (`FR-AUD-09`)
- **Strict rejection, never silent clamping**:
  - Out-of-range values return `422 Unprocessable Content` (API), exit non-zero (CLI), or `outcome = "rejected", reason = "invalid_value"` (`sync/push`) naming the allowed `[min, max]` range.
  - Values exceeding a Level-1 ceiling return `422` / CLI error / `outcome = "rejected", reason = "above_ceiling"` with an explicit message naming the ceiling, e.g.:
    `"audio_max_file_mb (600) exceeds infrastructure ceiling AUDIO_CEILING_MAX_FILE_MB (500)"`.
- **Live application**: Worker stages read `app_settings` from DB in Step 1 of every new job, so Level-2 and Level-3 changes apply immediately without restarting the worker.
- **Effective config & provenance payload (`EffectiveAudioConfigDTO`)**:
  - Returned by `GET /api/v1/system/health` (`audio.effective_config`), `GET /api/v1/settings` (`effective_audio_config`), and `smartrss audio config get`.
  - Each setting entry exposes:
    ```json
    {
      "key": "audio_max_file_mb",
      "value": 300,
      "default": 300,
      "min": 10,
      "max": 2048,
      "ceiling": 500,
      "ceiling_env": "AUDIO_CEILING_MAX_FILE_MB",
      "level": 2,
      "source": "default"
    }
    ```
    where `source ∈ {"default", "env", "env_ceiling", "app_setting", "feed"}`:
    - Level-1 items report `"env"` (if overridden in environment) or `"default"`.
    - Level-2 items report `"env_ceiling"` if a lowered `.env` ceiling constrains the DB value (also emitting a warning in `audio.warnings`), `"app_setting"` if modified from the shipped default, else `"default"`.
    - Per-feed resolution helper `resolve_effective_feed_audio_policy(feed, app_settings, env_settings)` reports `"feed"` for non-null `language`/`keep_audio_days` overrides (or `"env_ceiling"` if capped by lowered `AUDIO_CEILING_MAX_RETENTION_DAYS`).

---

## 5. Publisher Transcript Parser, Audio Cache & Worker Pipeline

### 5.1 Publisher Transcript Parser (`FR-AUD-03`, `DP-16`)
New pure critical module: **`backend/src/smartrss/domain/audio_transcript.py`** (`>= 90%` coverage).
- Uses a linear-time, depth-capped (`MAX_DOM_DEPTH = 128`, input-capped at `1_048_576` chars) Python stdlib `HTMLParser` (zero `lxml` in parent process, `S1`/`S5`, invoked via `asyncio.to_thread` per `L3`).
- **Heading detection**: Locates a transcript section heading — `<h1>`–`<h6>` (or standalone `<p><strong>`/`<b>` with no trailing text) whose cleaned text matches `^(?:full\s+|episode\s+|podcast\s+)?transcript\b` (`<= 60` chars), avoiding false positives on body sentences mentioning the word "transcript" (observed in LWiAI #256).
- **Paragraph & timestamp/speaker extraction** (covering all 3 observed production markup styles in §12.1 of the investigation):
  1. **Plain `<p><strong>`**: `<p><strong>00:00:00 Nathan Lambert:</strong> text...</p>` (Interconnects layouts 1 & 2)
  2. **`<span>`-wrapped**: `<p><strong><span>00:00:00 Nathan Lambert:</span></strong><span> text...</span></p>` (Interconnects layout 3)
  3. **Substack / timestamp-only bold**: `<p><b>0:00</b> text...</p>` or `<p><strong>[00:12:34] Speaker:</strong> text...</p>` or `<p><strong>Speaker</strong> (00:12:34): text...</p>` (Latent Space layout, skipping italic disclaimer preambles like `<i>Automatically transcribed...</i>`).
  - Flattens inline wrappers (`span`, `a`, `em`, `i`) inside each block while preserving the bold-prefix boundary so speaker names and timestamps parse identically whether or not `<span>` tags wrap them.
  - Stops parsing if a subsequent top-level heading (`<h1>`/`<h2>`) starts an unrelated post-transcript section (e.g., `"Subscribe"`, `"Related Posts"`).
- **Validation & bounds**:
  - Requires `>= 3` timestamped segments.
  - Enforces **strictly non-decreasing (monotonic)** timestamps (`seg.start_ms >= prev.start_ms`); any backwards timestamp jump rejects the entire transcript (`None`).
  - Derives `end_ms`: for segment `i < n - 1`, `end_ms = segments[i + 1].start_ms`; for final segment, `end_ms = start_ms + max(5_000, word_count * 400)`.
  - Rejects if total words `< min_words` (`app_settings.audio_publisher_transcript_min_words`, default `200`).
  - Enforces `audio_transcript_max_segments` and `audio_transcript_max_chars` (and final serialized JSON `<= 2 MiB`, `S6`), appending `"truncated"` to `quality_flags` if truncated.
- **Source selection & non-clobbering persistence (`extract_and_persist_publisher_transcript`)**:
  - Attempts parsing on `raw_summary` and (if present) `extracted_html`, keeping whichever yields a valid transcript with more words.
  - Under `Item` `FOR UPDATE`:
    - If an `is_current = TRUE` transcript already exists with `source == "local"`, **returns skipped** (never clobbers an explicit user local transcription override!).
    - If an `is_current = TRUE` `source == "publisher"` transcript already exists with identical `text` SHA-256, returns no-op (zero redundant sync events, `D2`).
    - Otherwise flips any previous `is_current` publisher row to `FALSE`, inserts the new `ItemTranscript(source="publisher", engine="publisher", model=None, vad_enabled=None, ...)`, sets `item.transcript_status = "ready"`, `item.transcript_error = None`, rebuilds `item.search_vector` (`D7`, including transcript text!), and emits `SyncEvent("item", item.id, "upsert")` (`D2`).
  - **Automatic call sites**:
    1. `poll_feed` (after inserting/updating audio items when `audio_policy.mode != "off"`, `audio_enabled`, and `audio_prefer_publisher_transcript`).
    2. `extract_content` (when `extracted_html` is captured for `digest`/`podcast` audio items — catches publisher transcripts present only on the full web page).
    3. `POST /api/v1/feeds/{id}/reprocess-digest` (`1h` reprocessing).
    4. Synchronous fast-path inside `POST /api/v1/items/{id}/transcribe` (when `ignore_publisher = False`) and podcast per-entry Dig Deeper (`FR-AUD-07`).

### 5.2 Audio Cache Manager & Eviction (`FR-AUD-04`, `DP-7`)
New module: **`backend/src/smartrss/audio/cache.py`** (critical module, `>= 90%` coverage).

- **Directory structure inside `AUDIO_CACHE_DIR`**:
  - `<item_id>.<ext>` (`ext ∈ {"mp3", "m4a", "ogg"}`): committed cached enclosures (mode `0600`).
  - `.tmp/<uuid>.part`: active streaming downloads.
  - `.work/<uuid>.wav`: transient 16 kHz mono PCM WAVs during `transcribe_audio` (unlinked in `finally:`).
- **Free-space floor check (`ensure_free_space_for_download`)**:
  1. Checks `shutil.disk_usage(cache_dir).free` against `floor_bytes = app_settings.audio_free_space_floor_gb * 1024**3` (plus `expected_bytes` if `Content-Length` is known).
  2. If below floor, runs `evict_audio_cache(session_factory, ...)` first to reclaim expired, past-retention, and over-cap unstarred files, then re-checks `disk_usage`.
  3. If still below floor, raises `AudioDiskSpaceError` (clean failure message naming free GB vs floor GB).
- **Eviction rules (`evict_audio_cache`)** — executed in `retention_cleanup`, post-commit after `expire_items`, and before/after `fetch_audio`:
  1. **Orphan cleanup**: Unlink any `.tmp/*` or `.work/*` files older than `2 hours` (crash leftovers).
  2. **Missing-file reconciliation**: For any `audio_assets` row with `cache_status = 'present'` whose `storage_path` is absent on disk (e.g., after DB restore), mark `cache_status = 'evicted'`, `storage_path = NULL`, `evicted_at = now()` — `item_transcripts` is untouched.
  3. **Immediate expired-item eviction**: Evict every `present` asset whose item has `state = 'expired' AND is_starred = FALSE`.
  4. **Time-based retention**: Evict every `present` unstarred asset where effective retention days (`feed.audio_policy.keep_audio_days` if not `None` else `app_settings.audio_retention_days`, capped by `AUDIO_CEILING_MAX_RETENTION_DAYS`) is `> 0` and `downloaded_at < now() - make_interval(days => eff_days)` (or `eff_days == 0` and item is not currently in an active `transcribe_audio` job).
  5. **LRU total-cap eviction**: Sum `bytes` across all `present` assets; while `total_bytes > effective_cache_cap_bytes` (`min(app_settings.audio_cache_max_gb, AUDIO_CEILING_MAX_CACHE_GB) * 1024**3`), evict unstarred `present` assets not referenced by an active `queued`/`running` `transcribe_audio` job in `COALESCE(last_accessed_at, downloaded_at) ASC, id ASC` order.
  6. **Starred protection**: Assets whose item has `is_starred = TRUE` are **never** evicted by Rules 3–5. If starred assets alone exceed the cache cap, log a warning and surface it in System Health without deleting starred audio.
  7. **Safe unlink order**: Under `Item` `FOR UPDATE` + `AudioAsset` update (`cache_status = 'evicted', storage_path = NULL, evicted_at = now()`), commit DB update first, then unlink file on disk (`missing_ok=True`) — so a crash mid-eviction never leaves a DB row pointing at a deleted file, and any orphaned file on disk not referenced by a `present` row is swept on the next pass!

### 5.3 `fetch_audio` Worker Stage (`IO_JOB_TYPES`, `FR-AUD-04`)
New module: **`backend/src/smartrss/worker/stages/fetch_audio.py`** (critical module, `>= 90%` coverage).

- **Queue contract**:
  - `job_type = "fetch_audio"`, `dedupe_key = f"item:{item_id}"`, `priority = 10` (interactive), `max_attempts = 3`.
  - **Atomic payload merge & active-stage dedupe (`enqueue_or_merge_audio_job`, matching `1f` `F-02`, `C4`)**: Before enqueuing `fetch_audio`, checks if a `transcribe_audio` job is already `queued` or `running` for `item_id`: if `queued`, merges `chain_entry_ids`/`ground_all_entries` into that `transcribe_audio` job and bumps priority to `10` (avoiding a redundant `fetch_audio`); if `running` and `force=True`, sets `rerun_requested = True` on it; if `running` and `force=False`, merges `chain_entry_ids`/`ground_all_entries` and returns its `job_id`. Otherwise, merges into any active `fetch_audio` job (union of `chain_entry_ids`, OR of `force_transcribe` / `ground_all_entries`) or inserts a fresh `fetch_audio` job.
- **Execution flow (zero DB locks across network I/O, `C1`)**:
  - **Step 1 (Short read tx)**: Load `Item`, `Feed`, `AppSettings`, `AudioAsset`. Validate `item.enclosure_url`, `app_settings.audio_enabled`, `feed.audio_policy.mode != "off"`. Compute effective `max_bytes`, `stall_timeout`, `wall_timeout`, and `fetch_url = strip_analytics_prefixes(item.enclosure_url, app_settings.audio_analytics_prefixes)`.
  - **Cache-hit fast path**: If `AudioAsset` has `cache_status == "present"` and `storage_path` exists on disk with matching file size and `enclosure_url == item.enclosure_url` and `not force_refetch`: touch `last_accessed_at = now()`, enqueue `transcribe_audio` (`priority = 10`, forwarding `chain_entry_ids`/`ground_all_entries`), record `stage_metrics(job_type="fetch_audio", status="ok", outcome="cache_hit", audio_bytes=asset.bytes)`, complete job atomically!
  - **Step 2 (Short write tx, `C10`)**: Lock `Item FOR UPDATE`, set `item.transcript_status = "downloading"`, `item.transcript_error = None`, upsert `audio_assets(cache_status="downloading", enclosure_url=..., fetch_url=...)`, emit `SyncEvent("item", item_id, "upsert")`, commit.
  - **Step 3 (Disk check + streaming download, ZERO DB tx open)**:
    - Call `ensure_free_space_for_download(...)`.
    - Enforce `DomainRateLimiter` politeness on target host.
    - Stream via `SafeHttpClient.fetch_to_file(fetch_url, tmp_path, max_bytes=..., total_timeout=..., stall_timeout=..., allowed_media_types=AUDIO_ALLOWED_MEDIA_TYPES, sniff_audio_magic=True)`.
    - Atomically `os.replace(tmp_path, cache_dir / f"{item_id}.{ext}")` (`mp3` | `m4a` | `ogg`).
  - **Step 4 (Short commit tx, `C1` stale-read re-check, `C10`)**:
    - Lock `Item FOR UPDATE`; verify `item.enclosure_url` didn't change mid-download (if changed, unlink file and re-enqueue).
    - Update `AudioAsset` (`cache_status = "present"`, `storage_path`, `final_url`, `bytes`, `sha256`, `container`, `content_type`, `downloaded_at = db_now`, `last_accessed_at = db_now`, `error_message = None`).
    - Keep `item.transcript_status = "queued"` (ready for `transcribe_audio`), enqueue `transcribe_audio` (`dedupe_key = f"item:{item_id}"`, `priority = 10`, forwarding `chain_entry_ids` & `ground_all_entries`), record `stage_metrics(job_type="fetch_audio", status="ok", audio_bytes=res.bytes_written)`, fenced-complete `fetch_audio`, emit `SyncEvent("item", item_id, "upsert")`, commit.
    - Post-commit: run `evict_audio_cache(...)` if cache now exceeds cap.
  - **Error classification**:
    - Permanent/guardrail errors (`SSRFBlockedError`, `UnsupportedMediaTypeError`, `ResponseTooLargeError`, `UnsupportedEncodingError`, `AudioDiskSpaceError`, HTTP `401`/`403`/`404`/`410`) → `permanent = True` fast fail: update `AudioAsset(cache_status="failed", error_message=...)`, set `item.transcript_status = "failed"`, `item.transcript_error = sanitize_error_summary(...)` (preserving any existing `is_current` transcript in `item_transcripts`!), emit `SyncEvent("item", item_id, "upsert")`.
    - Transient errors (`SafeHttpTimeoutError`, `SSRFConnectionError`, HTTP `429`/`5xx`) → retry up to `max_attempts = 3` with exponential backoff; on final dead-letter, mark `transcript_status = "failed"`.

### 5.4 `TranscriberAdapter` (`FR-AUD-05`, `NFR-SEC-05`, `T8`)
New critical module: **`backend/src/smartrss/audio/transcriber.py`** (`>= 90%` coverage).

- **Verified `whisper-server` HTTP contract** (from `/home/mev/source/whisper.cpp/examples/server/server.cpp` at commit `2747e205`):
  - **Health probe (`check_health(force=False)`)**:
    - `GET {TRANSCRIBER_BASE_URL}/health` (`timeout = 5.0 s`, optional `Authorization: Bearer <TRANSCRIBER_API_KEY>`).
    - `200` + `{"status": "ok"}` → `status = "ok"`.
    - `503` + `{"status": "loading model"}` → `status = "loading"`.
    - Network error / timeout / unexpected status → `status = "unreachable"`.
    - Cached for `TRANSCRIBER_HEALTH_CACHE_SECONDS` (`30 s`); never writes to DB (`C6`).
  - **Inference call (`transcribe_wav(wav_path, *, language, vad_enabled, wall_timeout_seconds, audio_duration_s)`)**:
    - For `audio_duration_s <= MAX_SINGLE_REQUEST_SECONDS` (`7200 s` = 120 min): sends 1 streaming `POST {TRANSCRIBER_BASE_URL}/inference`.
    - For `audio_duration_s > MAX_SINGLE_REQUEST_SECONDS` (`1i-Q4`): slices the 16 kHz mono PCM WAV sequentially into `3600 s` (60 min) chunks (zero re-encoding — pure PCM byte slicing with a 44-byte WAV header!), posts each chunk, and offsets returned segment `start_ms`/`end_ms` by `chunk_idx * 3_600_000`.
    - **Streaming multipart generator**: computes exact `Content-Length` upfront and streams the WAV file in `64 KiB` chunks (`httpx.AsyncByteStream`), keeping worker RAM `< 256 KiB`.
    - **Multipart form fields sent**:
      - `file`: `audio.wav` (`audio/wav`)
      - `response_format`: `"verbose_json"`
      - `language`: validated language code (default `"en"`)
      - `temperature`: `"0.0"`
      - `temperature_inc`: `"0.2"`
      - `no_timestamps`: `"false"`
      - `token_timestamps`: `"false"` *(prevents `server.cpp:637,947` 60-char mid-word wrapping!)*
      - `no_language_probabilities`: `"true"` *(skips `server.cpp:1082` redundant language-detect pass!)*
      - `vad`: `"true"` or `"false"`
      - **Never** sends `prompt` (`FR-AUD-05`, `X-A3`).
    - **Response streaming cap**: `MAX_TRANSCRIBER_RESPONSE_BYTES = 33_554_432` (`32 MiB`, `S5`/`S6`).
    - **Parsing & quality flags (`detect_transcript_quality_flags`)**:
      - Validates JSON object with `segments[]`, normalizes `start_ms = max(0, int(round(seg["start"] * 1000)))`, `end_ms = max(start_ms, int(round(seg["end"] * 1000)))`, cleaned `text`, `speaker = None`.
      - Enforces `audio_transcript_max_segments`, `audio_transcript_max_chars`, and `<= 2 MiB` serialized JSON (`S6`).
      - Flags:
        - `"repeated_segment_loop"`: `>= 4` consecutive normalized identical non-empty segments, OR `>= 15%` of segments (`>= 10` total) are exact immediate repeats.
        - `"high_no_speech_ratio"`: `> 50%` of segments report `no_speech_prob >= 0.85`.
        - `"low_word_density"`: `audio_duration_s >= 60` and `< 20` words/min.
        - `"truncated"`: hit segment or char cap.
- **Exception hierarchy**:
  - **Class 1 (Slot-level / Outage / Config — release WITHOUT consuming attempt, open `transcriber_breaker`, NEVER dead-letter)**:
    - `TranscriberUnconfiguredError` (`TRANSCRIBER_BASE_URL` empty)
    - `TranscriberUnavailableError` (connect error, read/write timeout, HTTP `502`/`503`/`504`/`429`)
    - `TranscriberAuthError` (HTTP `401`/`403`)
    - `TranscriberConfigError` (e.g. `audio_vad_enabled=True` when `not TRANSCRIBER_VAD_AVAILABLE`, or `500` `"failed to process audio"` repeating across 2 distinct items / in half-open, `L7`/`L8`)
  - **Class 2 (Item-deterministic — fail this item only, keep breaker closed, preserve prior transcript)**:
    - `TranscriberBadAudioError` (HTTP `400` `"failed to read audio data"` on a single corrupt file, or invalid/empty response JSON, or response `> 32 MiB`)
    - `AudioDecodeGuardrailError` (unsupported codec/container or duration `> audio_max_duration_minutes`)

### 5.5 `transcribe_audio` Stage Inside `LOCK_LLM_SLOT` (`FR-AUD-05`, `DP-4`, `L7`–`L10`, `C12`)
New critical module: **`backend/src/smartrss/worker/stages/transcribe_audio.py`** (`>= 90%` coverage), wired into `backend/src/smartrss/worker/llm_slot.py`:

- **Slot integration (`LOCK_LLM_SLOT`)**:
  - `LLM_JOB_TYPES` becomes: `("cluster_item", "enrich_digest_entry", "refresh_digest_coverage", "transcribe_audio", "enrich_item")`.
  - Transcription runs at `priority = 10` (interactive), competing fairly by `(priority ASC, run_after ASC, id ASC)` inside the single concurrency-1 GPU slot so it NEVER overlaps Ollama/`llama.cpp` inference (`X-A2`, `NFR-LLM-01`).
  - **Independent breaker (`transcriber_breaker`)**:
    - Maintained separately from `chat_breaker` and `embed_breaker` inside `run_llm_daemon_loop` and `run_llm_once_slot`.
    - When `transcriber_breaker.is_open`, `"transcribe_audio"` is omitted from the `claim_next_job(job_types=...)` filter until `now_mono >= transcriber_breaker.next_probe_mono` (`L9` — zero head-of-queue spinning, zero blocking of `enrich_item`/`cluster_item`!).
    - When probe time arrives, `transcriber.check_health(force=True)` moves `transcriber_breaker` to **half-open** (`L7`); only a real trial transcription succeeding clears `transcriber_unavailable_since` and closes the breaker!
    - **Poison-trial guard (`L10`)**: If the same item fails in half-open while `GET /health` passes and returns a `400`/decode error (or the same item fails twice consecutively on a `500` while `/health` passes), attribute the failure to that item (Class 2) rather than wedging the breaker forever.
- **Execution flow**:
  - **Step 1 (Short read tx)**: Load `Item`, `Feed`, `AppSettings`, `AudioAsset`. If `not app_settings.audio_enabled` or `feed.audio_policy.mode == "off"`, skip & complete cleanly. If `AudioAsset` is missing or file vanished from disk, re-enqueue `fetch_audio` and complete cleanly.
  - **Step 2 (Short write tx, `C10`)**: Lock `Item FOR UPDATE`, set `item.transcript_status = "transcribing"`, `item.transcript_error = None`, emit `SyncEvent("item", item_id, "upsert")`, commit.
  - **Step 3 (Isolated decode + streaming transcription, ZERO DB tx open, heartbeat every 30 s, lease `180 s`)**:
    - Pre-check `if app_settings.audio_vad_enabled and not settings.transcriber_vad_available: raise TranscriberConfigError(...)`.
    - Call `decode_audio_isolated(cached_path, work_wav_path, max_duration_seconds=eff_max_duration_s, ...)` under `_get_heavy_semaphore()`.
    - Call `transcriber.transcribe_wav(work_wav_path, language=eff_lang, vad_enabled=app_settings.audio_vad_enabled, wall_timeout_seconds=app_settings.audio_transcribe_wall_seconds, audio_duration_s=decode_res.duration_s)`.
    - Always unlink `work_wav_path` in `finally:`!
    - On `asyncio.CancelledError` (`SIGTERM`, `L2`): `httpx` closes the HTTP socket immediately (triggering `whisper-server`'s `abort_callback` in `server.cpp:997` to halt GPU inference!), unlinks `work_wav_path`, and releases the job lease cleanly!
  - **Step 4 (Short commit tx, `C10`)**:
    - Lock `Item FOR UPDATE`.
    - Update `AudioAsset` (`duration_s`, `codec`, `last_accessed_at = db_now`).
    - Flip any prior `ItemTranscript(item_id, is_current=True)` to `is_current = False` and insert the new `ItemTranscript(source="local", engine=..., model=..., engine_build=..., vad_enabled=..., language=..., audio_duration_s=..., transcribe_wall_ms=..., word_count=..., char_count=..., segment_count=..., text=..., segments=..., quality_flags=...)`.
    - Update `item.transcript_status = "ready"`, `item.transcript_error = None`.
    - Rebuild `item.search_vector` (`D7`, including the new transcript text!).
    - Record `stage_metrics(job_type="transcribe_audio", status="ok", model_name=model, duration_ms=wall_ms, audio_bytes=asset.bytes, audio_duration_s=duration_s, audio_realtime_factor=round((wall_ms/1000.0)/duration_s, 4))`.
    - **Chain digest grounding (§6)**: If the item has a current `ItemEnrichment` with timestamped non-sponsored `digest_entries`:
      - Enqueue priority-10 `ground_digest_transcript` (when `ground_all_entries=True` or `chain_entry_ids` present per `1i-Q3`) and/or `enrich_digest_entry` for any specific `chain_entry_ids` that also have fetched `research_sources`!
    - Fenced-complete `transcribe_audio`, emit `SyncEvent("item", item_id, "upsert")`, commit.
    - Post-commit: if effective `keep_audio_days == 0` and `not item.is_starred`, immediately evict the cached audio file (`FR-AUD-04`).
- **On Class 1 outage release**: `release_job_without_attempt(...)` + short write tx updating `item.transcript_status = "queued"`, `item.transcript_error = "Transcriber unavailable; retrying automatically"` (never `'failed'`, never stuck on `'transcribing'`, `C12`).
- **Reaper hook (`C12`, `X-03`)**: Extend `reap_stale_leases` handling in `worker/runner.py` with `handle_reaped_audio_dead_letter(session_factory, item_id, job_type)` so a dead-lettered `fetch_audio`/`transcribe_audio` job always transitions `items.transcript_status = "failed"` (preserving any prior transcript) and emits `SyncEvent("item", item_id, "upsert")`.

---

## 6. Transcript-Grounded Digest Entries, Per-Entry Dig Deeper & Tier Evaluation (`FR-AUD-07`, `FR-AUD-10`)

### 6.1 `TranscriptDigestSource` & Window Slicing (`FR-AUD-07`, `X-A4`, `X-A5`)
Implement `TranscriptDigestSource` (conforming to `1h`'s `DigestTextSource` protocol in `smartrss/domain/digest.py`):
- Pure window slicer `slice_transcript_window(segments, *, timestamp_seconds, next_timestamp_seconds, pad_seconds=10, max_words=900) -> str`:
  - `start_ms = max(0, (timestamp_seconds - pad_seconds) * 1000)`
  - `end_ms = next_timestamp_seconds * 1000` if `next_timestamp_seconds is not None` else `None`
  - **Sponsor boundary rule**: `next_timestamp_seconds` is computed as the next strictly greater `timestamp_seconds` across **all** entries (including `sponsored = True` entries!) so a trailing sponsor read never leaks into the preceding story's window.
  - Collects segments where `seg["end_ms"] > start_ms and (end_ms is None or seg["start_ms"] < end_ms)`.
  - Formats speaker-labelled publisher segments as `f"{speaker}: {text}"` and local segments as `text`.
  - Truncates cleanly at `max_words` words.
- `TranscriptDigestSource.enrich_entry_text(entries, ctx)`:
  - For each non-sponsored entry with `timestamp_seconds is not None`:
    - Slices its window; if window has `>= 15` words, attaches `transcript_window = window_text` on `DigestEntryDraft` (transient, never stored raw in `digest_entries JSONB` so `S6` `<= 128 KiB` stays guaranteed!), updates `source_excerpt` to a clean `<= 400`-char excerpt if empty, and sets `text_source = "transcript"`.
  - Entries without `timestamp_seconds` are untouched (`FR-AUD-07`).

### 6.2 Prompting, Proper-Noun Authority & Tier Lock (`FR-AUD-07`, `FR-AUD-10`)
- Extend `build_digest_entries_prompt(...)` in `smartrss/llm/prompts.py`:
  - Version constant `DIGEST_ENTRIES_TRANSCRIPT_PROMPT_VERSION = "1i-v1"`.
  - When a batch contains transcript-grounded entries:
    - Uses **`DIGEST_TRANSCRIPT_LLM_BATCH_SIZE = 4`** (measured in `X-A4`: ~4,000 prompt tokens, ~300 output tokens, ~9 s/batch — fits comfortably inside `LLM_NUM_CTX = 8192`).
    - Renders each entry's `transcript_window` (up to `max_words` words) inside the nonce-fenced `<untrusted_digest_entries_{nonce}>` block with explicit tag `source=transcript`.
    - Adds system prompt rule: *"For entries marked `source=transcript`, the excerpt is a machine-generated audio transcript that may misspell proper nouns (people, companies, models). Treat the show-note `headline` as the authoritative spelling for all names, and write a concrete gist grounded in the specifics, numbers, mechanisms, and arguments discussed."*
- **Tier Lock (`FR-AUD-10`, `DP-17`)**:
  - When `app_settings.digest_transcript_tiers` is **`False`** (the default):
    - Existing headline-based `relevance_tier` and `relevance_rationale` on each entry are **preserved** when rewriting gists from the transcript (setting `text_source = "transcript"`, `gist_source = "transcript"`).
    - If a digest/podcast item is enriched for the *very first time* and already has a publisher transcript while `digest_transcript_tiers == False`, `enrich_item` first scores headline-based tiers (1 fast 12-entry batch, ~2 s) and then rewrites timestamped gists from transcript windows preserving those headline tiers — ensuring `FR-AUD-10` holds universally.
  - When `app_settings.digest_transcript_tiers` is **`True`**:
    - Updates `relevance_tier` and `relevance_rationale` alongside `gist` from the transcript-grounded batch output.
- **Dedicated `ground_digest_transcript` stage** (in `enrich_digest_entry.py`, inside `LOCK_LLM_SLOT`):
  - `dedupe_key = f"item:{item_id}"`, `priority = 10`, `max_attempts = 3`.
  - Loads current `ItemEnrichment.digest_entries` + current `ItemTranscript.segments` + `AppSettings`.
  - Rewrites only non-sponsored timestamped entries in batches of `4`, respecting `digest_transcript_tiers` and preserving all non-timestamped entries, `also_in_feeds`, and any `research_context` (`HD-02`).
  - Commits under `Item` `FOR UPDATE`, rebuilds `items.search_vector` (`D7`), records `stage_metrics(job_type="ground_digest_transcript", ...)`, emits `SyncEvent("item", item_id, "upsert")` (`D2`), and fenced-completes the job.
  - Also update `carry_forward_entry_research` in `domain/digest.py` so a later full `enrich_item` preserves transcript-grounded gists (`gist_source == "transcript"`) when a current transcript exists (or re-runs `TranscriptDigestSource` directly during `enrich_item`!).

### 6.3 Per-Entry Dig Deeper on Podcast Entries (`FR-AUD-07`, `DP-5`)
Extend `POST /api/v1/items/{item_id}/entries/{entry_id}/research` and `enrich_digest_entry.py`:
1. If the item is an audio item (`item.enclosure_url IS NOT NULL`) AND the target entry has `timestamp_seconds IS NOT NULL`:
   - **Links no longer mandatory**: Only return `422` if the entry has **neither** outbound links **nor** eligible audio transcription (`audio_enabled` and `feed.audio_policy.mode != "off"`).
   - **Existing transcript present**:
     - If entry has links → enqueue `mini_research(entry_id=entry_id)` (which chains `enrich_digest_entry`); `enrich_digest_entry` automatically slices the entry's transcript window AND injects both the transcript window and the fetched article excerpts into the synthesis prompt, setting `gist_source = "transcript"` (or `"dig_deeper"` when article sources were also fetched and synthesized).
     - If entry has no links → directly enqueue priority-10 `enrich_digest_entry(entry_id=entry_id, use_transcript=True)`.
   - **No transcript yet & `audio_policy.mode != "off"` & `audio_enabled = True`**:
     - First, if `audio_prefer_publisher_transcript = True`, attempt synchronous publisher-transcript parsing (`asyncio.to_thread`, `< 10 ms`); if found, persist immediately (`source = "publisher"`) and continue as "Existing transcript present" with zero download/GPU!
     - Otherwise, enqueue/merge priority-10 `fetch_audio(item_id, chain_entry_ids=[entry_id], ground_all_entries=True)` (`1i-Q3`) and set `item.transcript_status = "queued"` (emitting `SyncEvent("item", item_id, "upsert")`). If the entry also has outbound links, enqueue `mini_research(entry_id=entry_id)` in parallel so article fetching runs concurrently while audio downloads/transcribes; once `transcribe_audio` commits, it chains `ground_digest_transcript` + `enrich_digest_entry(entry_id)` so the entry gets both article and transcript grounding!
   - **`audio_policy.mode == "off"` or `audio_enabled = False`**:
     - Does not trigger audio transcription; executes unchanged `1h` link-only Dig Deeper (or `422` if no links).
2. Response DTO `TriggerEntryResearchResponse` adds optional `transcription_triggered: bool = False` and `publisher_transcript_used: bool = False` (backward-compatible).

### 6.4 Digest-Entry Tier Evaluation Mode (`FR-AUD-10`, `DP-17`)
Extend `smartrss/domain/evaluation.py` and `smartrss/llm/eval_runner.py` (both critical modules, `>= 90%`):

- **Schemas (`schema_version = "1i-digest-eval-v1"`)**:
  - `DigestEvalCase`: `{item_id, feed_id, feed_title, item_title, entry_id, section, headline, source_excerpt, link_domains, timestamp_seconds, stored_headline_tier, stored_headline_gist, transcript_window, owner_tier: int | None (1..5), owner_note: str | None}`
  - `DigestEvalDataset`: `{schema_version: "1i-digest-eval-v1", exported_at, source, feed_curation_instructions_by_feed, cases: list[DigestEvalCase]}`
  - `DigestEvalModeMetrics`: `{evaluated_cases, failed_cases, exact_tier_agreement, within_one_agreement, mae, pairwise_concordance, highlight_threshold, highlight_share, owner_highlight_share, delta_highlight_share, highlight_accuracy, highlight_precision, highlight_recall, highlight_f1, tier_histogram, total_prompt_tokens, total_completion_tokens, p50_latency_ms}`
  - `DigestEvalReport`: `{schema_version: "1i-digest-eval-v1", completed, abort_reason, provenance, highlight_tier, headline_metrics, transcript_metrics, delta_highlight_share_transcript_vs_headline, delta_highlight_agreement, cases: list[DigestEvalCaseComparison]}`
- **CLI subcommands (strictly zero DB mutation)**:
  1. `smartrss eval digest-export --output <path> [--feed-id <uuid>] [--limit 40]`: exports timestamped non-sponsored entries from items having both `digest_entries` and a current `item_transcripts` row (using current `audio_transcript_window_pad_seconds` and `audio_transcript_window_max_words`).
  2. `smartrss eval digest-rate <dataset.json>`: interactive terminal helper displaying each unrated entry's headline, show-note excerpt, and transcript window preview, prompting the owner for `1..5` (`owner_tier`) and saving incrementally after every rating.
  3. `smartrss eval digest-run --dataset <path> --output <report.json> [--highlight-tier 4] [--exclusive]`:
     - Validates `>= 1` case has `owner_tier` set (rejects empty rated set cleanly).
     - Acquires `LOCK_LLM_SLOT` per batch (or `--exclusive`, handling `SIGTERM` cleanly, `L4`).
     - Runs BOTH headline-only mode (`build_digest_entries_prompt` without transcript windows) and transcript-grounded mode (`build_digest_entries_prompt` with transcript windows) through the exact production `LLMAdapter.score_digest_entries` path.
     - Emits JSON report + concise terminal comparison table showing agreement vs owner ratings and highlight-share delta (`headline` vs `transcript` vs `owner`), allowing the owner to decide whether to enable `digest_transcript_tiers` (or tune the prompt first).

---

## 7. Search, REST API, Sync Wire Contract, CLI & Operations

### 7.1 Server Full-Text Search & `D7` Writer Audit (`FR-AUD-08`, `D7`)
- **`items.search_vector` (`smartrss/search/fts.py`)**:
  - Extend `SearchVectorInput` with `transcript_text: str | None = None`.
  - Slice transcript text to `MAX_FTS_TRANSCRIPT_CHARS = 250_000` (covers ~3.5 h of speech; ~120 KB `tsvector`, safely well under PostgreSQL's 1 MB `tsvector` limit even combined with 64 KB `extracted_text` and 16 KB `digest_entries`).
  - Index `transcript_slice` at weight **`'D'`** alongside `body_slice` (title `'A'`, TL;DR/tags/research `'B'`, takeaways/digest entries `'C'`, extracted body + transcript `'D'`).
  - Add batch helper `load_current_transcript_text_batch(session, item_ids, *, max_chars=MAX_FTS_TRANSCRIPT_CHARS) -> dict[uuid.UUID, str]` using `sa.func.left(ItemTranscript.text, max_chars)`.
- **Mandatory `D7` Audit — ALL 7 Writers of `items.search_vector`**:
  Every writer MUST preserve current `item_transcripts.text` when rebuilding `search_vector` (guarded by `1i-T13` regression tests):
  1. `worker/stages/poll_feed.py` (item update path on `entry_hash` change)
  2. `worker/stages/extract_content.py` (article/digest extraction & `Y-05` boilerplate downgrade)
  3. `worker/stages/enrich_item.py` (standard & digest enrichment + inherited-peer refresh)
  4. `worker/stages/enrich_digest_entry.py` (per-entry Dig Deeper & `ground_digest_transcript`)
  5. `worker/stages/mini_research.py` (item/entry source title updates)
  6. `search/fts.py:reindex_all_items` (full archive reindex)
  7. `audio/transcript_store.py` (publisher & local transcript persistence)
- **`GET /api/v1/search` additions**:
  - New optional query parameter: `has_transcript: bool | None = Query(default=None)`.
    - `has_transcript=true` → `EXISTS (SELECT 1 FROM item_transcripts it WHERE it.item_id = items.id AND it.is_current = TRUE)`.
    - `has_transcript=false` → `NOT EXISTS (...)`.
  - **Transcript snippets**: When `cleaned_q` is set and a matched item on the page has a current transcript, batch-load a bounded transcript slice (`left(ItemTranscript.text, 64_000)`) and append it to `prepare_headline_input(...)` so `ts_headline` produces highlighted XSS-safe `SnippetFragmentDTO[][]` snippets even when the query matched only spoken words!
  - Hydrate `transcript: ItemTranscriptSummaryDTO | None` on `SearchItemDTO` (batch-loaded, zero N+1).

### 7.2 REST API Endpoints (Online-Only Unless Noted)

| Method & Path | Status | Purpose & Key Rules |
| :--- | :--- | :--- |
| `POST /api/v1/items/{item_id}/transcribe` | `202` / `404` / `409` / `422` | Trigger on-demand episode transcription (`FR-AUD-01`). Body `{force?: bool = false, ignore_publisher?: bool | null = null}` (when `ignore_publisher` is omitted, defaults to `force`, so `force=true` overrides an existing publisher transcript locally). Returns `404` if item missing; `422` if `enclosure_url IS NULL`; `409` if `!audio_enabled` or `feed.audio_policy.mode == "off"` or (existing transcript and `force=False`). If `not effective_ignore_publisher` and `audio_prefer_publisher_transcript`, attempts synchronous publisher parse first (`202` with `status: "ready_publisher"`); else delegates to `enqueue_or_merge_audio_job` (reusing active `transcribe_audio` if already running/queued, else setting `transcript_status = "queued"` and enqueueing priority-10 `fetch_audio` with `ground_all_entries=True`), returning `{item_id, status: "queued" \| "transcribing" \| "ready_publisher", job_id, source}`. |
| `GET /api/v1/items/{item_id}/transcript` | `200` / `404` | On-demand full timestamped transcript fetch (`FR-AUD-08`). Returns `ItemTranscriptResponse` (`id`, `item_id`, `source`, `engine`, `model`, `engine_build`, `vad_enabled`, `language`, `audio_duration_s`, `transcribe_wall_ms`, `word_count`, `quality_flags`, `created_at`, `segments[{start_ms, end_ms, text, speaker}]`). |
| `POST /api/v1/items/{item_id}/entries/{entry_id}/research` | `202` | Extended for podcast transcript Dig Deeper (§6.3). |
| `GET / PATCH /api/v1/settings` | `200` / `422` | Exposes 19 Level-2 audio columns + `effective_audio_config[]`; `PATCH` validates all ranges & Level-1 ceilings (`422` naming ceiling, never clamps). |
| `POST / PATCH /api/v1/feeds` | `200`/`201`/`422` | Accepts/validates `audio_policy` against `1i` modes & `AUDIO_CEILING_MAX_RETENTION_DAYS`; writes 1 `config_audio_policy_audit` row atomically (`FR-AUD-02`). |
| `GET /api/v1/system/health` | `200` | Read-only (`C6`). Adds `audio: AudioHealthResponse`: `{enabled, configured, runtime, engine, model, engine_build, vad_enabled, vad_available, status: "ok"\|"loading"\|"unconfigured"\|"disabled"\|"unreachable", breaker_open, unavailable_since, checked_at, error, warnings, cache: {path, used_bytes, cap_bytes, file_count, starred_bytes, starred_count, free_bytes, floor_bytes, below_floor}, backlog: {fetch_queued, fetch_running, transcribe_queued, transcribe_running}, effective_config: [...]}`. DB tx closed via `rollback()` before probing transcriber (`H-05`, `C6`). |
| `GET /api/v1/system/metrics` | `200` | Includes `fetch_audio`, `transcribe_audio`, and `ground_digest_transcript` in `stages[]` (adding `total_audio_bytes`, `total_audio_duration_s`, `avg_realtime_factor`, `avg_speed_x_realtime`), and includes `transcribe_audio` GPU ms in `per_feed[].daily_gpu_seconds` (plus separate `audio_gpu_seconds` and `llm_gpu_seconds`). |

### 7.3 Sync Wire Contract Updates (`ADR 0004`, `ADR 0005`, `FR-AUD-08`)
- **`SyncFeedDTO`**: add `audio_policy: AudioPolicyDTO` (`{mode, language, keep_audio_days}`).
- **`SyncItemDTO`**: add `transcript: ItemTranscriptSummaryDTO | null`:
  ```json
  {
    "has_transcript": true,
    "source": "publisher",
    "word_count": 14210,
    "language": "en",
    "status": "ready",
    "error_summary": null
  }
  ```
  - **Compactness guarantee**: Zero transcript text or `segments` ever enter `sync/bootstrap` or `sync/pull` (`DP-8`).
  - Hydrated via a single chunked `SELECT` over `item_transcripts WHERE item_id = ANY(...) AND is_current = TRUE` inside `sync/service.py`.
- **`SyncAppSettingsDTO`**: add the 19 Level-2 audio fields (for offline UI visibility of settings like `audio_enabled`, `digest_transcript_tiers`, etc.).
- **`sync/push` `FeedSetFieldMutation`**: accepts `"audio_policy.mode"`, `"audio_policy.language"`, `"audio_policy.keep_audio_days"` with range + Level-1 ceiling validation and atomic `config_audio_policy_audit` row.

### 7.4 CLI & Host Transcriber Setup (`FR-AUD-01`, `FR-AUD-09`, `NFR-OPS-03`)
- **CLI subcommands (`backend/src/smartrss/cli.py`)**:
  - `smartrss audio health [--json]`: checks transcriber connectivity, reports engine/model/build/VAD, cache usage/free space, and effective audio settings table (`NFR-OPS-03`).
  - `smartrss audio transcribe <item_id> [--force] [--ignore-publisher]`: queues interactive transcription (or parses publisher transcript immediately).
  - `smartrss audio config get [--json]` / `smartrss audio config set <key> <value>`: inspects effective values + provenance and updates Level-2 settings with exact range & ceiling validation (`FR-AUD-09`).
  - `smartrss audio evict [--dry-run]`: runs audio cache eviction sweep and prints reclaimed bytes/files.
  - `smartrss feeds add --audio-mode off|on_demand [--audio-language en] [--audio-keep-days N]` & `smartrss feeds set-audio <feed_id> [--mode ...] [--language ...] [--keep-audio-days ...]`.
  - `smartrss worker run-once --stage audio` (runs `fetch_audio`, `transcribe_audio`, `ground_digest_transcript`; `"all"` includes audio stages too).
  - `smartrss eval digest-export|digest-rate|digest-run` (§6.4).
- **Host Transcriber Pinning & Systemd Unit (`NFR-OPS-03`, `DP-15`)**:
  - Pinned upstream build: `whisper.cpp` commit **`2747e205`** (`mev_ryzen495`, base `19788774`).
  - Pinned model files documented with SHA-256 checksums: `ggml-large-v3-turbo-q8_0.bin` and `ggml-silero-v6.2.0.bin`.
  - New systemd user unit `deploy/systemd/smartrss-whisper.service` + `deploy/systemd/smartrss-whisper.env.example` (mirroring `deploy/systemd/smartrss-client.service`):
    - Binds to `WHISPER_HOST=172.17.0.1`, `WHISPER_PORT=8178` (never `0.0.0.0`), passes `--model`, `--vad-model`, `-t 8`, explicitly **omits** `--convert`.
  - `scripts/setup-server.sh` (`make setup`):
    - Adds non-fatal `docker compose exec -T api smartrss audio health || true` alongside `smartrss llm health || true`.
    - Adds optional `--install-whisper-service` flag (and `make install-whisper` target) to render & enable `~/.config/systemd/user/smartrss-whisper.service` (without unattended `sudo`, preserving `NFR-OPS-02`).
  - `docker-compose.yml`:
    - Adds named volume `audio_cache:` mounted at `/var/lib/smartrss/audio` on `worker` (rw) and `api` (`:ro`, health stats only).
    - Passes all Level-1 `TRANSCRIBER_*` and `AUDIO_*` env vars to `api` and `worker`.
  - `backend/Dockerfile`:
    - Installs `ffmpeg` (`apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*`) in the runtime stage (external CLI binary for isolated subprocess decoding only, `1i-Q2`).

---

## 8. Client Architecture, Dexie v2 Store & UI (`FR-AUD-01`, `FR-AUD-02`, `FR-AUD-07`, `FR-AUD-08`, `FR-AUD-09`, `FR-AUD-11`)

### 8.1 Dexie v2 Additive Schema & On-Demand Transcript Cache (`DP-8`, `B1`, `B2`)
Extend `frontend/src/db/schema.ts`:
- Keep `this.version(1).stores({...})` unchanged.
- Add `this.version(2).stores({ transcripts: "item_id, cached_at" })` (additive store; existing v1 data upgrades seamlessly with zero loss):
  ```typescript
  export interface CachedTranscriptRecord {
    item_id: string;
    transcript_id: string;
    source: "publisher" | "local";
    engine: string;
    model: string | null;
    engine_build: string | null;
    vad_enabled: boolean | null;
    language: string;
    audio_duration_s: number | null;
    transcribe_wall_ms: number | null;
    word_count: number;
    quality_flags: string[];
    created_at: string;
    segments: TranscriptSegmentDTO[];
    plain_text: string;
    cached_at: string;
  }
  ```
- **Cache bounds**: When saving an opened transcript into `db.transcripts`, evict oldest `cached_at` rows beyond `MAX_CLIENT_CACHED_TRANSCRIPTS = 50`. When `SyncEngine` evicts old items from `db.items`, delete corresponding `db.transcripts` rows in the same transaction. Include `db.transcripts` in `clearAllLocalData()`.
- **Offline `feed_set_field` overlay (`B1`)**: Extend `reconciliation.ts` and `outbox.ts` so `audio_policy.mode`, `audio_policy.language`, and `audio_policy.keep_audio_days` fold purely onto `feeds_base` (`base ⊕ fold(outbox)`), rolling back cleanly if a push is rejected (e.g., `above_ceiling`).

### 8.2 Detached Local Search (`FR-AUD-08`)
Extend `frontend/src/search/localSearch.ts` (critical/core frontend module):
- Add `transcript_text: string` field to `IndexedDoc` (weighted below `title`/`tldr`/`digest_text`, matching server `'D'` weight).
- Hydrate `transcript_text` ONLY from `db.transcripts` (items the owner has opened). Re-index an item in MiniSearch immediately when its transcript is fetched & cached!
- Support `has_transcript?: boolean | null` filter in `LocalSearchFilters` (evaluated against synced `item.transcript?.has_transcript === true`).
- When detached (`!isOnline`), search UI displays a clear banner/note:
  > *"Detached: transcript search covers only transcripts you have already opened (N cached)."*

### 8.3 UI Components
1. **ReadingPane (`ReadingPane.tsx` + new `TranscriptTabPanel.tsx`)**:
   - On any audio item (`item.enclosure_url != null`):
     - Displays transcript status pill (`Queued`, `Downloading…`, `Transcribing…`, `Transcript ready (publisher · 14.2k words)`, or `Transcription failed: <reason>`).
     - Displays **"Transcribe episode"** button (or **"Re-transcribe"** when `has_transcript === true`, opening `ConfirmDialog` before calling `POST /api/v1/items/{id}/transcribe` with `{force: true, ignore_publisher: true}` so the owner can override a publisher transcript or retry a local one). Hidden when `feed.audio_policy?.mode === "off"` or `appSettings.audio_enabled === false`; disabled with `"Requires home LAN"` tooltip when detached.
   - **Transcript tab**: Shown when `item.transcript?.has_transcript === true` (and clickable when `status` is active to show progress).
     - Online: fetches `GET /api/v1/items/{id}/transcript` on open (if not cached or if `word_count`/`source` changed), stores in `db.transcripts`, updates MiniSearch.
     - Detached: loads from `db.transcripts`; if never opened while online, shows `"Transcript available on server — connect to home LAN to load"`.
     - Renders grouped timestamped paragraphs as **plain React text** (publisher paragraphs kept 1:1 with bold speaker label; local Whisper segments grouped into ~35 s / sentence-boundary paragraphs for comfortable reading), each starting with a clickable external `▶ HH:MM:SS` link (`safeExternalHref(enclosure_url)#t=<seconds>`, `target="_blank" rel="noopener noreferrer"`), plus a quality-flag warning banner if `quality_flags` is non-empty and a provenance footer (`source`, `engine`, `model`, `language`, `duration`).
2. **DigestTabPanel (`DigestTabPanel.tsx`)**:
   - Entries with `gist_source === "transcript"` display a subtle **`Audio transcript`** badge alongside the gist (`FR-AUD-07`, `X-A4`).
   - On timestamped podcast entries with 0 outbound links, enables **"Dig Deeper"** when `feed.audio_policy?.mode !== "off"` and `audio_enabled !== false` (showing `"Transcribe & analyze"` tooltip when no transcript exists yet).
3. **FeedManagerView (`FeedManagerView.tsx`)**:
   - Add Feed and Edit Feed include **Audio policy**: Mode (`On demand` / `Off`), Language override (`Inherit default` / ISO code / `Auto`), and Keep audio days override (`Inherit default` / `0`..ceiling). Offline edits queue `feed_set_field` mutations.
4. **Settings → "Audio & Transcripts" Card (`SettingsDevicesView.tsx` + new `AudioSettingsPanel.tsx`)**:
   - Renders all Level-2 audio settings with input validation against documented ranges & Level-1 ceilings, displaying each setting's effective value, ceiling (when applicable), and provenance pill (`default` | `env` | `env_ceiling` | `app_setting`). Includes the `digest_transcript_tiers` toggle with an explicit note linking to `smartrss eval digest-run` (`FR-AUD-10`).
5. **SystemHealthView (`SystemHealthView.tsx`)**:
   - Adds **Audio & Transcriber** card (connectivity status, engine/model/build, VAD, breaker state, cache usage progress bar vs cap, starred protected bytes, free disk space vs floor, transcript backlog, effective config summary) and shows `fetch_audio` / `transcribe_audio` / `ground_digest_transcript` rows in Stage Latency & Per-Feed GPU Cost tables (`FR-AUD-11`).

---

## 9. Verification & Test Plan (`T2`, `T3`, `T8`, `T9`)

### 9.1 Critical Modules Added to `scripts/check-critical-coverage.py` (`>= 90%` Branch+Line Gate)
Add the following 7 modules in the same commit as implementation:
1. `src/smartrss/domain/audio.py` *(analytics prefix stripping, audio policy validation/LWW ranks, quality flag detection, transcript window slicing)*
2. `src/smartrss/domain/audio_config.py` *(three-level settings registry, range/ceiling validation, effective-value provenance)*
3. `src/smartrss/domain/audio_transcript.py` *(publisher transcript HTML parser & validator)*
4. `src/smartrss/extract/audio_ops.py` *(magic-byte sniffing, `ffprobe` allow-list validation, `ffmpeg` argv builder, WAV verification)*
5. `src/smartrss/audio/cache.py` *(free-space floor, immediate expiry eviction, starred protection, LRU cap, orphan/missing reconciliation)*
6. `src/smartrss/audio/transcriber.py` *(`TranscriberAdapter`, streaming multipart upload, `whisper-server` contract, chunking, error classification)*
7. `src/smartrss/worker/stages/fetch_audio.py` & `src/smartrss/worker/stages/transcribe_audio.py` *(8th module — streaming download stage & GPU-slot transcription stage)*

*(Plus existing critical modules extended and kept `>= 90%`: `security/safe_http.py`, `extract/client.py`, `domain/digest.py`, `domain/sync_merge.py`, `domain/evaluation.py`, `llm/eval_runner.py`, `worker/llm_slot.py`, `worker/stages/enrich_digest_entry.py`, `search/fts.py`, `sync/service.py`, `feeds/service.py`.)*

Frontend core coverage (`scripts/check-frontend-coverage.mjs`): Dexie v2 `transcripts` cache, `audio_policy` outbox/reconciliation folding, and detached `localSearch.ts` cached-transcript indexing stay `>= 90%` / `>= 80%`.

### 9.2 Recorded Fixture Provenance Plan (`T8`)
During implementation, record real boundary fixtures on the owner's `loveland` host and document provenance in `backend/tests/fixtures/audio/README.md`:
- `whisper-server` (built from `/home/mev/source/whisper.cpp` commit `2747e205`, `build-rocm`, `ggml-large-v3-turbo-q8_0.bin`, `ggml-silero-v6.2.0.bin`): recorded verbatim `GET /health` (`200` ready, `503` loading), `POST /inference` (`200 verbose_json` with `token_timestamps=false&no_language_probabilities=true`, `400` bad audio, `500` missing VAD model).
- Sanitized synthetic minimal fixtures for the 3 observed publisher transcript HTML layouts (plain `<p><strong>`, `<span>`-wrapped, Substack `<b>M:SS</b>`), plus sanitized HTTP mock scenarios for Substack `307 → substackcdn.com` (`binary/octet-stream`) and beehiiv (`audio/mpeg`, no `Content-Length`).
- **Live 15-minute clip contract test (`pytest -m live_llm`, `requirements.md` §6 exit criterion)**: runs `TranscriberAdapter` against live `whisper-server` on the X-A3 15-minute clip and asserts cleaned WER within `2.0` percentage points of the X-A3 baseline (`12.4%`).
- **Provisional hardware benchmark (`NFR-AUD-01`)**: confirm `<= 5 min` per 100-min episode on `loveland` (PRO 495) and note re-verification on target `395` host (`X-A1`).

### 9.3 Mandatory Test Matrix (`1i-T01`–`1i-T18`)

| ID | Requirement / Invariant | Layer | What Is Verified |
| :--- | :--- | :--- | :--- |
| **`1i-T01`** | Migration `0010` reversibility (`D1`/`D5`) | Integration (PG16) | `upgrade → downgrade → upgrade` clean roundtrip; verifies all `CHECK` constraints (`audio_policy`, `transcript_status`, `item_transcripts` partial unique index, `config_audio_policy_audit`, all 19 `app_settings` bounds) and `app_settings` sync change emission. |
| **`1i-T02`** | `SafeHttpClient.fetch_to_file()` streaming & hostile audio (`FR-AUD-04`, `S2`, `NFR-SEC-02`) | Boundary | Covers Substack (`307` → CDN, `binary/octet-stream`) and beehiiv (no `Content-Length`, `audio/mpeg`); rejects HTML disguised as `audio/mpeg`, wrong magic bytes, oversized (`Content-Length` & chunked), endless stream (wall/stall timeout), non-`identity` encoding, redirect to private/loopback/Docker IP, and unlinks partial temp files on every failure. |
| **`1i-T03`** | Analytics prefix stripping (`FR-AUD-04`, `DP-9`) | Unit | Strips Chartable/Podtrac/Podsights/OP3/Podscribe/chained prefixes; preserves original URL on `audio_assets.enclosure_url`; falls back safely on malformed inner URLs; rejects `javascript:`/`file:` schemes (`S4`). |
| **`1i-T04`** | Isolated audio decoding & memory budget (`NFR-SEC-05`, `F-01`, `S1`/`S5`) | Boundary | Real `decode_audio_isolated` on synthetic MP3, M4A/AAC, Ogg/Opus/Vorbis → 16 kHz mono WAV; rejects disguised M3U8/HLS playlist, video-only/disallowed codec, duration exceeding limit (`skipped_guardrail`, including lying header), path traversal; enforces `compute_worst_case_container_memory_mib() <= 2048` and verifies `.work/` temp WAV unlinked in `finally:`. |
| **`1i-T05`** | Publisher transcript parser (`FR-AUD-03`, `DP-16`) | Unit + Integration | Recovers all paragraphs, timestamps & speaker labels across all 3 observed layouts (plain `<p><strong>`, `<span>`-wrapped, Substack `<b>M:SS</b>`); ignores body mentions of "transcript" without a heading; rejects non-monotonic timestamps and `< min_words`; never clobbers an existing `source = "local"` override; runs automatically on `poll_feed`, `extract_content`, and `reprocess-digest`. |
| **`1i-T06`** | Audio cache eviction, starred protection & free-space floor (`FR-AUD-04`, `DP-7`) | Integration (PG16) | Proves LRU eviction at cap, immediate eviction on `expire_items`, `keep_audio_days = 0` post-transcribe eviction, starred immunity (both time & LRU cap), free-space floor refusal (after on-demand eviction attempt), orphan `.tmp`/`.work` sweep, and missing-file reconciliation keeping `item_transcripts` intact. |
| **`1i-T07`** | `TranscriberAdapter` contract, chunking & `S2` static guard (`FR-AUD-05`, `T8`) | Boundary + Unit | Recorded `whisper-server` (`2747e205`) fixtures for `/health` (`ok`/`loading`/unreachable) and `/inference` (`verbose_json` with `token_timestamps=false&no_language_probabilities=true`, zero `prompt`); verifies streaming multipart upload, `> 120 min` chunk offset stitching, quality flag detection (`repeated_segment_loop`, `high_no_speech_ratio`, `low_word_density`, `truncated`), secret redaction (`S3`), and `S2` static guard (`follow_redirects=False`, `trust_env=False`). |
| **`1i-T08`** | `LOCK_LLM_SLOT` serialization, independent breaker & poison-trial guard (`FR-AUD-05`, `L7`–`L10`, `C12`) | Integration (PG16) | Proves `transcribe_audio` shares `LOCK_LLM_SLOT`; transcriber outage opens `transcriber_breaker`, releases jobs without consuming attempts (`transcript_status = 'queued'`), never dead-letters, and allows `enrich_item`/`cluster_item` to proceed uninterrupted; half-open probe + poison-trial isolation (`L7`/`L10`); `SIGTERM` release (`L2`); stale-lease reaper dead-letter sets `transcript_status = 'failed'` preserving prior transcript (`C12`). |
| **`1i-T09`** | Three-level settings validation & provenance (`FR-AUD-09`) | Unit + Integration | Every Level-2 and Level-3 setting rejects out-of-range values and above-ceiling values (with message naming the exact `AUDIO_CEILING_*` env var, never silently clamping) across API `PATCH`, CLI `audio config set`, `feeds`, and `sync/push`; verifies lowered `.env` ceiling applies safely at runtime with `source = "env_ceiling"` + health warning; verifies `GET /system/health` and `GET /settings` report effective values & provenance; verifies live effect on new jobs without restart. |
| **`1i-T10`** | Per-feed `audio_policy` offline LWW & mandatory audit (`FR-AUD-02`, `GD-09`, `C7`) | Integration + Property | Verifies `feed_set_field` offline LWW convergence (`hypothesis` property test) for `audio_policy.mode`/`language`/`keep_audio_days`, `422` rejection of `'auto'` in `1i`, and **exactly one** `config_audio_policy_audit` row in the same tx on create, reactivate, OPML import, online `PATCH`, CLI, and applied `sync/push`. |
| **`1i-T11`** | Backup exclusion & restore drill (`FR-AUD-04`, `FR-AUD-06`, `T9`) | Integration (PG16 + scripts) | Proves `scripts/restore-drill.sh` checks `item_transcripts` (passes when intact, fails if emptied), `item_transcripts` + `audio_policy` + audit rows survive `backup.sh` → restore, `backups/` contains zero audio cache files, and missing-file `audio_assets` reconcile cleanly post-restore. |
| **`1i-T12`** | Transcript-grounded digest entries, tier lock & Dig Deeper (`FR-AUD-07`, `FR-AUD-10`, `DP-5`) | Integration (PG16) | Proves `TranscriptDigestSource` slices `[ts - pad, next_ts)` stopping before sponsor timestamps; sets `text_source = gist_source = "transcript"`; preserves headline `relevance_tier` when `digest_transcript_tiers = False` and updates tier when `True`; per-entry Dig Deeper on 0-link & linked podcast entries uses publisher transcript first or auto-enqueues `fetch_audio` with atomic `chain_entry_ids` merge (`F-02`); failed re-transcription keeps prior transcript (`FR-AUD-01`). |
| **`1i-T13`** | Server FTS, `has_transcript` filter & all-writer `D7` preservation (`FR-AUD-08`, `D7`) | Integration (PG16) | Proves spoken transcript words match `GET /api/v1/search` with XSS-safe snippets, `has_transcript=true|false` filters accurately, 400 KB transcript stays under PG `tsvector` limit, and re-running EVERY other `search_vector` writer (`poll_feed`, `extract_content`, `enrich_item`, `enrich_digest_entry`, `mini_research`, `reindex_all_items`) preserves transcript search terms. |
| **`1i-T14`** | Sync summary-only payload, on-demand transcript endpoint & `C10` lock ordering (`FR-AUD-08`, `C10`, `T6`) | Integration (PG16) | Verifies `bootstrap`/`pull` transmit summary fields only (zero full text/segments); `GET /items/{id}/transcript` returns full timestamped transcript; barrier-forced concurrent `transcribe_audio` + `enrich_item` / `expire_items` with retries disabled (`T6`) proves zero deadlocks under the 9-level lock hierarchy. |
| **`1i-T15`** | Digest-entry tier evaluation harness (`FR-AUD-10`, `DP-17`) | Unit + Integration | Exercises `digest-export`, `digest-rate`, and `digest-run` with recorded LLM fixtures; verifies zero DB mutation, exact agreement + highlight-share delta metrics, and `LOCK_LLM_SLOT` cooperation. |
| **`1i-T16`** | Observability, metrics & CLI (`FR-AUD-11`, `NFR-OPS-03`) | Integration (PG16) | Verifies `fetch_audio`/`transcribe_audio` bytes, duration, RTF, and GPU seconds in `stage_metrics`, `pipeline_runs`, `GET /system/metrics`, and `GET /system/health` (`C6` read-only); verifies `smartrss audio health|transcribe|config|evict` and `worker run-once --stage audio`. |
| **`1i-T17`** | Frontend Dexie v1→v2 upgrade, offline transcript search & `audio_policy` outbox (`FR-AUD-02`, `FR-AUD-08`, `B1`–`B4`) | Vitest + `fake-indexeddb` | Verifies Dexie v1→v2 additive upgrade preserves all stores; LRU-50 `transcripts` cache & cascade eviction; MiniSearch indexes opened transcripts only + offline notice; offline `audio_policy` LWW fold & ceiling-rejection rollback; XSS-safe plain-text transcript rendering & `enclosure_url#t=` links. |
| **`1i-T18`** | End-to-end UI flows & live 15-min transcriber/eval verification (`FR-AUD-01`..`11`, `NFR-AUD-01`) | Playwright E2E + `pytest -m live_llm` | Playwright: "Transcribe episode" status progression + re-transcribe confirmation, Transcript tab with clickable `#t=` links, Digest tab `"Audio transcript"` badge, FeedManager `audio_policy` offline edit + reconnect sync, Settings "Audio & Transcripts" card (effective values + ceiling rejection), System Health Audio card, detached cached-transcript search. Live opt-in (`-m live_llm`): 15-min X-A3 clip contract WER within 2 points + digest-entry eval report on owner's rated sample + `NFR-AUD-01` timing check. |
