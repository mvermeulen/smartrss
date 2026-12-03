# 0007: Host-Native Transcriber Boundary, Isolated Audio Decoding & Rebuildable Audio Cache

- **Status**: Proposed
- **Date**: 2026-12-03

## Context
Milestone `1i` (`FR-AUD-01`–`FR-AUD-11`, `NFR-SEC-05`, `NFR-AUD-01`, `NFR-OPS-03`) adds podcast audio downloading, local transcription, transcript-grounded digest gists, transcript search, and a Transcript reading view. Designing this subsystem requires resolving five coupled architectural boundaries identified in [the audio & podcast investigation](../investigations/2026-12-03-audio-podcast-support.md) (`DP-2`, `DP-4`, `DP-6`, `DP-7`, `DP-8`, `DP-11`, `DP-15`, `X-A2`, `X-A6`):

1. **Service topology (`DP-2`)**: Whether audio downloading, caching, and transcription should live in (a) stages inside the existing SmartRSS worker calling a host-native HTTP transcription server (`A-1`), (b) a separate containerised audio service in this repository (`A-2`), or (c) a separate repository (`A-3`).
2. **GPU contention (`DP-4`, `X-A2`)**: `whisper.cpp` (ROCm) and the 35B MoE LLM fit side by side in unified memory (1.4 GB vs ~22 GB on 128 GB unified memory), but experiment `X-A2` measured a **2.8× slowdown** on Whisper (`37.8 s → 107.1 s`) and a **23% slowdown** on LLM enrichment when both run concurrently on the same Ryzen AI Max+ iGPU.
3. **Untrusted media decoding & host transcriber exposure (`NFR-SEC-05`)**: Podcast enclosures come from untrusted external hosts (`307` redirects, `binary/octet-stream`, unknown encoders). Additionally, `whisper.cpp`'s `whisper-server` exposes an unauthenticated `POST /load` endpoint capable of loading local filesystem paths and a `--convert` flag that invokes `ffmpeg` via `std::system()`.
4. **Durability vs. disk budget (`DP-7`, `DP-8`)**: Raw podcast MP3s average 40–90 MB each (~15–25 GB/year), whereas transcripts average ~100 KB each (~5–15 MB/year). Clients follow [ADR 0005](0005-phase1-client-origin-and-offline-shell.md) (metadata-only local cache) and do not ship an in-app audio player in `1i` (`DP-6`).
5. **Engine portability & reproducibility (`DP-11`, `DP-15`)**: Whisper `large-v3-turbo-q8_0` + Silero VAD gave the best measured accuracy (`12.4%` cleaned WER, `45×` real time), while Parakeet TDT 0.6B v3 reached `208×` real time at similar accuracy (`13.7%` WER, English-only). The runtime boundary should stay engine-neutral and pinned.

## Decision

1. **Worker Stages + Host-Native `TranscriberAdapter` (`A-1`, no separate service in `1i`)**:
   - Implement audio fetching (`fetch_audio`) and transcription (`transcribe_audio`) as idempotent stages in the existing SmartRSS worker using the PostgreSQL `SKIP LOCKED` job queue ([ADR 0003](0003-postgres-backed-job-queue-and-async-llm-pipeline.md)).
   - Run `whisper.cpp`'s `whisper-server` natively on the Ubuntu host (or another LAN host) via a user `systemd` unit (`deploy/systemd/smartrss-whisper.service`), communicating over an internal `TranscriberAdapter` (`backend/src/smartrss/audio/transcriber.py`) configured strictly via Level-1 environment variables (`TRANSCRIBER_RUNTIME`, `TRANSCRIBER_BASE_URL`, `TRANSCRIBER_API_KEY`, `TRANSCRIBER_ENGINE`, `TRANSCRIBER_MODEL`, `TRANSCRIBER_BUILD`).
   - This mirrors [ADR 0001](0001-tech-stack-and-container-topology.md)'s host-native LLM boundary (no fragile ROCm/Vulkan GPU passthrough into Docker containers) and lets transcription run on another LAN machine immediately by changing `TRANSCRIBER_BASE_URL`. A separate audio service (`A-2`) will only be introduced if a second machine with its own download cache or LAN audio streaming to clients is later required.
   - `smartrss/audio/transcriber.py` is registered as the second narrow operator-configured local-inference exception to the `SafeHttpClient` static guard (`S2`, alongside `smartrss/llm/adapter.py`), enforcing `follow_redirects=False`, `trust_env=False`, strict URL validation at startup, and secret redaction (`S3`).

2. **Host-Native Transcriber Network Hardening (`NFR-SEC-05`)**:
   - Never bind `whisper-server` to unrestricted `0.0.0.0` (especially because `whisper-server` exposes an unauthenticated `POST /load` endpoint). Bind strictly to the Docker bridge gateway IP (default port `8178`, e.g., `172.17.0.1:8178`) or restrict access via host firewall (`ufw`/`nftables`) to the SmartRSS Docker subnet only.
   - Launch `whisper-server` **without** `--convert` and **with** explicit pinned `--model` and `--vad-model` paths so `whisper-server` never shells out to `ffmpeg` on untrusted uploads.

3. **Isolated Pre-Decoding Inside the Worker Subprocess (`NFR-SEC-05`)**:
   - Every audio enclosure is fetched strictly through `SafeHttpClient.fetch_to_file()` (SSRF DNS/IP validation + IP pinning on every hop, analytics-prefix stripping, magic-byte container sniffing for MP3/MP4-M4A/Ogg, streaming straight to disk with zero whole-file RAM buffering).
   - Before `whisper-server` ever sees audio bytes, the worker decodes the cached file to 16 kHz mono 16-bit PCM WAV inside a resource-bounded isolated subprocess (`RLIMIT_AS = 512 MiB`, `RLIMIT_CPU = 60 s`, `RLIMIT_FSIZE = max_wav_bytes`, `RLIMIT_NOFILE = 64`, stripped environment, `start_new_session=True`, process-group `SIGKILL` on wall timeout) invoking `ffprobe`/`ffmpeg` strictly with `-protocol_whitelist file`, explicit allow-listed demuxers (`mp3`, `mov`, `ogg`) and audio decoders (`mp3`, `aac`, `opus`, `vorbis`), and `-vn -sn -dn`.
   - Temporary decoded WAVs live in a working subdirectory on the disk-backed audio cache volume (never container tmpfs `/tmp`) and are unlinked in a `finally:` block immediately after transcription.
   - Audio decoding shares the single `MAX_CONCURRENT_HEAVY_SUBPROCESSES = 1` semaphore with PyMuPDF PDF extraction so worst-case worker container memory remains mathematically bounded at `1,920 MiB <= 2,048 MiB` (`mem_limit: 2g`).

4. **Shared Global GPU Slot (`LOCK_LLM_SLOT`, `DP-4`)**:
   - `transcribe_audio` runs inside the existing global concurrency-1 `LOCK_LLM_SLOT` worker loop alongside `cluster_item`, `enrich_digest_entry`, `refresh_digest_coverage`, and `enrich_item`, preventing concurrent iGPU contention (`X-A2`).
   - `transcribe_audio` maintains its own independent circuit breaker (`transcriber_breaker`) and worker-owned outage columns (`app_settings.transcriber_unavailable_since`, `transcriber_last_error`) so a stopped or unreachable `whisper-server` releases transcription jobs without consuming attempts (never dead-lettering) while LLM enrichment and clustering proceed unaffected.

5. **Durable Postgres Transcripts vs. Rebuildable Audio Cache & Metadata-Only Client Sync (`DP-6`, `DP-7`, `DP-8`)**:
   - **Durable data (`item_transcripts` in PostgreSQL)**: Versioned (`is_current`), permanent history (retained across item expiration), included in `make backup` (`pg_dump`) and verified by `scripts/restore-drill.sh`.
   - **Rebuildable cache (`audio_cache` Docker volume)**: Stores downloaded compressed enclosures (`14`-day default retention, `20 GB` default LRU cap, starred items immune while starred, expired items evicted immediately, free-space floor enforced). **Excluded from backups** and **never served to clients** in `1i` (`api` mounts it read-only solely for `statvfs`/usage telemetry in System Health).
   - **Client sync ([ADR 0005](0005-phase1-client-origin-and-offline-shell.md) preserved)**: `sync/bootstrap` and `sync/pull` transmit only compact transcript summary fields (`has_transcript`, `source`, `word_count`, `language`, `status`, `error_summary`) on `SyncItemDTO`. Full timestamped transcript text is fetched on demand via `GET /api/v1/items/{id}/transcript` and cached in Dexie only for transcripts the owner opens. Timestamps link externally to `enclosure_url#t=...` with zero CSP `media-src` changes in `1i`.

## Consequences
- **Positive**:
  - Reuses the existing job queue, leases, heartbeats, `SafeHttpClient`, `LOCK_LLM_SLOT`, circuit-breaker pattern, and single `make check` pipeline without operational split-brain.
  - Zero GPU passthrough into Docker containers; trivial future offload to another LAN GPU host or engine swap (e.g., Parakeet) via `TRANSCRIBER_BASE_URL` and `TRANSCRIBER_RUNTIME`.
  - Eliminates media-parser RCE/SSRF exposure on the host `whisper-server` by decoding strictly inside the resource-bounded worker subprocess with explicit codec/protocol allow-lists.
  - Keeps nightly backups small (transcripts only; zero multi-GB MP3 archives) and preserves `ADR 0005` sync payload budgets and strict SPA CSP.
- **Trade-offs**:
  - Adds `ffmpeg` (CLI binary, invoked strictly as an external subprocess with zero Python GPL linking) to `backend/Dockerfile` and a dedicated `audio_cache` Docker volume.
  - While an on-demand transcription runs (~2–2.5 min for a 100-minute episode on Whisper turbo-q8), background LLM enrichment waits for `LOCK_LLM_SLOT` (acceptable at interactive on-demand frequency; re-evaluate only if `1j` automatic volume demands a second GPU host).
  - Running a remote audio cache on another machine or serving LAN audio to an in-app/offline player remains out of scope for `1i` and would require revisiting `A-2` and [ADR 0005](0005-phase1-client-origin-and-offline-shell.md).
