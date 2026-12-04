# `1i` Component Design Review: Podcast Audio & Transcripts on Request

- **Date:** 2026-12-03
- **Scope:** [`docs/design/1i-podcast-audio-and-transcripts.md`](../design/1i-podcast-audio-and-transcripts.md) and [ADR 0007 (Proposed)](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md) at commit `27f3890` on `milestone/1i` (status `In Design Review`), plus that commit's `docs/architecture.md` and `docs/data-model.md` updates.
- **Specs checked:**
  - [`requirements.md`](../requirements.md) §4.9 (`FR-AUD-01`–`11`), §5 (`NFR-SEC-05`, `NFR-AUD-01`, `NFR-OPS-03`) and §6 (`1i` exit criteria);
  - the [audio investigation](../investigations/2026-12-03-audio-podcast-support.md) (owner decisions §9.1–§9.2, experiments §12);
  - ADR 0001, 0003–0006; the `1d`, `1f`, `1g` and `1h` designs; `development-process.md` §2.4; the review checklist.
- **Code checked against the design's claims:**
  - `worker/llm_slot.py`, `worker/runner.py`, `jobs/queue.py`, `extract/client.py`, `search/fts.py` and every caller of `rebuild_item_search_vector*`;
  - `alembic/versions/0009_milestone_1h_digests.py`, `frontend/src/db/schema.ts`;
  - `whisper.cpp` at `2747e205`: `examples/server/server.cpp`, `examples/server/httplib.h`.
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** Verified (2026-12-03) — 14 of 14 resolved; implementation notes N-1–N-3 carried to the implementation review; `1i` design **Approved** by project owner 2026-12-03

## Review outcome

### What's solid

- **Scope matches the approved requirements.** Every `FR-AUD-*` and the three NFRs map to a design section and a test (`1i-T01`–`T18`). The `1j` boundary (no `auto`, no E-b/E-c, no player) is held throughout.
- **The investigation's lessons are carried in.** No Whisper `prompt` (X-A3), VAD on, sponsor timestamps bound windows, headline as the name authority (X-A4), tier lock behind `digest_transcript_tiers` (DP-17), and streaming-to-file to fix the 203 MB RSS measured in X-A6.
- **Durable vs rebuildable split is clean.** `item_transcripts` is backed up and restore-drilled; `audio_assets` is server-only and reconciled after a restore; sync carries summaries only (DP-8, ADR 0005 preserved).
- **The `whisper-server` wire contract was read from source, not guessed.** `token_timestamps=false` and `no_language_probabilities=true` are real and needed.
- **The D7 writer audit is complete.** The six existing writers listed in §7.1 match the code exactly (`poll_feed.py:1113`, `extract_content.py:152`, `enrich_item.py:719/1714/1818`, `enrich_digest_entry.py:731`, `mini_research.py:466`, `reindex_all_items`).
- **Audit and LWW reuse the `fetch_pdfs` pattern** (`sync_merge.py:151`) instead of inventing a new one.

### Verified claims

| Claim | Result |
| :--- | :--- |
| `whisper.cpp` commit `2747e205` exists | ✅ it is the checked-out HEAD ("Add customization for ryzen builds") |
| `token_timestamps` defaults on for `verbose_json` and wraps at 60 chars | ✅ `server.cpp:637–641` |
| `no_language_probabilities` skips an extra pass | ✅ `server.cpp:1082` |
| Per-request `vad` form field | ✅ `server.cpp:599–601`; model path comes from `--vad-model` (`:974`) |
| Closing the socket aborts inference | ✅ `abort_callback` → `req.is_connection_closed()` (`server.cpp:997`, `httplib.h:7321`) |
| `/load` is unauthenticated; `--convert` shells out | ✅ `server.cpp:1186`, `:318–321` (`std::system`-style command string) |
| `verbose_json` returns `no_speech_prob` | ✅ `server.cpp:1165` |
| `whisper-server` "hardcoded 600 s write_timeout" limits long episodes | ❌ see `ID-05` |
| Upload size limit on `whisper-server` | ✅ none: `CPPHTTPLIB_PAYLOAD_MAX_LENGTH` = `size_t` max (`httplib.h:102`) |
| `ffmpeg` decode fits `RLIMIT_AS = 512 MiB` | ✅ measured with the design's exact argv on an 89-min episode: 53 MB peak RSS under `prlimit --as=536870912` |
| `ffmpeg` decode fits `RLIMIT_CPU = 60 s` / 90 s wall | ⚠️ only for shorter episodes; see `ID-06` |
| Memory budget formula `= 1,920 MiB` | ✅ matches `compute_worst_case_container_memory_mib` (`extract/client.py:70`) |
| `down_revision = "0009_milestone_1h_digests"` | ✅ |
| Dexie is at `version(1)` | ✅ `frontend/src/db/schema.ts:159` |
| `DEFAULT_LLM_LEASE_SECONDS` | ⚠️ is `300`, not the `180 s` stated in §5.5 (`ID-13`) |

Inferred, not verified: the `fetch_to_file` streaming/IP-pinning details (no code yet), and the `MiniSearch` / `ts_headline` costs in `ID-12`.

### Main risks

1. **`ID-01`:** a transcription that times out is classed as a transcriber *outage*. One episode that legitimately takes longer than the wall limit (slow host, temperature-fallback loop) never fails, keeps reopening the breaker, and holds the GPU slot for 15 min per trial.
2. **`ID-02`:** `NFR-SEC-05` requires the decoder to have **no network access**, but the design only restricts `ffmpeg`'s protocol handlers. A compromised `ffmpeg` process can reach the network, including the unauthenticated `whisper-server` `/load` on the host.
3. **`ID-03`:** several job exit paths leave `items.transcript_status` stuck at `queued`/`downloading` with no job behind it.

### Severity

| Severity | Count | IDs |
| :--- | ---: | :--- |
| Blocker | 0 | — |
| Major | 3 | `ID-01`, `ID-02`, `ID-03` |
| Minor | 9 | `ID-04`–`ID-12` |
| Nit | 2 | `ID-13`, `ID-14` |

**Recommendation:** resolve `ID-01`–`ID-03` before approval; `ID-02` may need an owner choice (see `Q-A`). The Minors can be fixed in the same pass.

---

## Major

### ID-01 — Transcription timeouts are treated as an outage, so a slow episode loops forever

**Where:** §5.4 exception hierarchy (Class 1 includes "read/write timeout"); §5.5 breaker and poison-trial guard (`L10` covers only `400`/`500`).

**Problem:** `TranscriberUnavailableError` covers connect errors *and* read timeouts. A read timeout after the upload completed, while `/health` is `ok`, is almost always item-specific: the episode takes longer than `audio_transcribe_wall_seconds` (900 s). The poison-trial guard only reattributes `400`/decode errors and repeated `500`s.

**Failure scenario:**
1. On the 395 host (speed unmeasured, X-A1), or on an episode where Whisper falls into temperature fallback, a 240-min episode needs more than 900 s.
2. The client times out and closes the socket, so the server aborts. The job is released without using an attempt, and `transcriber_breaker` opens.
3. At the half-open probe, `/health` is `ok`. The trial is the same item (it is at the head: priority 10). It times out again after 900 s, and the breaker reopens with a longer backoff.
4. The result: the item never reaches `failed`. Every other transcription is blocked behind a breaker that "only a real trial transcription succeeding" can close. Each trial holds `LOCK_LLM_SLOT` for 15 min, so enrichment stalls too.

**Suggested fix:**
- Split timeouts. Connect errors and connect timeouts stay Class 1. A **read timeout after the request body was fully sent, with `/health` passing**, is Class 2: consume an attempt, then `failed` with "took longer than N s".
- Add timeouts to the `L10` poison-trial rule.
- Optionally derive the request timeout from duration: `min(audio_transcribe_wall_seconds, k × duration)`.
- **Test:** a fixture server that accepts the upload and then never responds. Assert that the item reaches `failed` after `max_attempts`, the breaker is closed afterwards, and a second queued item is transcribed.

### ID-02 — The decoder subprocess is not network-isolated, which `NFR-SEC-05` requires

**Where:** §2.3 step 3 ("Zero network access…"); ADR 0007 decision 3; `NFR-SEC-05` ("It has no network access").

**Problem:**
- `-protocol_whitelist file` stops *`ffmpeg` itself* from opening URLs. It does nothing once a crafted file gets code execution in a demuxer or decoder: the child process still has the worker container's full network. `ffmpeg` is a large native codebase with a steady CVE history, and its input here comes from arbitrary podcast hosts.
- No OS-level network control exists in the current extraction runner either (`grep` for `unshare`/`seccomp`/`network_mode` finds nothing). That was acceptable for pure-Python parsers under ADR 0006, but `NFR-SEC-05` is a new, explicit requirement.

**Failure scenario:** a crafted `.mp3` exploits an `ffmpeg` decoder bug. The child process (stripped env, but on the worker network) can:
- reach Postgres on the compose network (no credentials, but an open port);
- reach `whisper-server` on `172.17.0.1:8178` and `POST /load` with any host path. A non-model file makes the server `exit(1)` (`server.cpp:1213`). A crafted file the attacker previously got onto the host would be parsed by the ggml loader **in a host process outside the container**;
- reach the LLM endpoint.

**Suggested fix** (pick one; see `Q-A`):
- **(a) seccomp in the child:** install a filter in `preexec_fn` (after `PR_SET_NO_NEW_PRIVS`) that makes `socket()` fail for everything except `AF_UNIX`. Docker's default profile allows a process to add its own filter. This needs `libseccomp` bindings or a small hand-built BPF; verify inside the real container.
- **(b) separate decoder container** with `network_mode: none` sharing the `audio_cache` volume. It is stronger, but adds a service and a job hand-off.
- Either way, record the `/load` residual risk in ADR 0007's consequences.
- **Test:** run the real child entrypoint with a probe that tries `socket.create_connection(("1.1.1.1", 80))` and `("172.17.0.1", 8178)`. Assert both fail.

### ID-03 — Some exit paths leave `transcript_status` stuck with no job behind it

**Where:** §5.3 step 1; §5.5 step 1; §6.3.

**Problem:** `transcript_status` is set to `queued` by the API, Dig Deeper, or the Class-1 release. Several paths then complete the job "cleanly" without moving the status on:
- `transcribe_audio` step 1: `audio_enabled = False` or the feed policy turned `off` while queued → "skip & complete cleanly". The status stays `queued` forever.
- `fetch_audio` step 1: the same validations fail (and `enclosure_url` may have become `NULL` on re-poll). The resulting status isn't specified.
- `transcribe_audio` step 1 when the asset row is missing: re-enqueues `fetch_audio`. That is fine, but it shows the general rule is missing.

The UI shows "Queued" indefinitely, and the "Transcribe episode" button logic depends on this status.

**Suggested fix:**
- Add a `transcript_status` transition table to §5 covering every terminal exit of all three stages and the API.
- Rule: on any non-success exit with no follow-up job enqueued, set `ready` if a current transcript exists, else `failed` with a short reason (for example "Audio disabled for this feed"), or `none` for a silent cancel. Emit `SyncEvent`.
- **Test:** an invariant test (hypothesis or a table-driven integration test). After each stage exit path, `transcript_status ∈ {queued, downloading, transcribing}` implies an active `fetch_audio`/`transcribe_audio` job exists for the item.

---

## Minor

### ID-04 — `ground_digest_transcript` is not in `LLM_JOB_TYPES`, so it would never be claimed

**Where:** §5.5 lists `LLM_JOB_TYPES` as `(cluster_item, enrich_digest_entry, refresh_digest_coverage, transcribe_audio, enrich_item)`; §6.2 says `ground_digest_transcript` runs "inside `LOCK_LLM_SLOT`".

**Problem:** the IO pool claims only `IO_JOB_TYPES` (`runner.py:955`) and the LLM loop only `LLM_JOB_TYPES` (`llm_slot.py:1182`). A job type in neither list sits `queued` forever. §5.3 also never states that `fetch_audio` joins `IO_JOB_TYPES`. And `run-once --stage audio` (§7.4) spans both pools, which `STAGE_TO_JOB_TYPES` has to split.

**Fix:** list both tuples explicitly. **Test:** assert that every job type enqueued anywhere in `src/` is in exactly one of the two tuples (a static test, so the class can't recur).

### ID-05 — `1i-Q4` chunking rests on a wrong premise

**Where:** §1.4 `1i-Q4`; §5.4 (`MAX_SINGLE_REQUEST_SECONDS = 7200`, 60-min chunks).

**Problem:** `read_timeout`/`write_timeout = 600` (`server.cpp:66–67`, applied at `:1264–1265`) are cpp-httplib **per-socket-operation** timeouts, not a cap on request handling. During `whisper_full_parallel` the server does no socket I/O, so a long inference isn't cut off. What actually bounds a request is the **client's** timeout (`audio_transcribe_wall_seconds`).

Chunking adds boundary artifacts (words cut at the 60-min seams, VAD and context resets), a hardcoded limit outside `FR-AUD-09`, and more test surface, all to avoid a limit that doesn't apply. At the measured 45× real time, even the 720-min ceiling is about 16 min of inference.

**Fix:** single-shot for all durations, with the client timeout from `ID-01`. If chunking is wanted for another reason (progress or heartbeat granularity, or a slow remote host), say so, overlap the chunks, and dedupe at the seams. **Test:** a recorded long-request fixture that responds after more than 600 s simulated (or a patched clock).

### ID-06 — Decoder CPU and wall limits don't scale with duration

**Where:** §2.3 (`RLIMIT_CPU = min(60, wall)`, `AUDIO_DECODE_TIMEOUT_SECONDS = 90`).

**Measured** (this host, `ffmpeg 8.0.1`, the design's exact argv, `-threads 1`): an 89-min MP3 (5,337 s) took **6.8 s user + 3.1 s sys = 9.9 s CPU**, 4.2 s wall. CPU exceeding wall shows `-threads 1` doesn't make the process single-threaded, and `RLIMIT_CPU` counts all threads.

**Problem:** extrapolated, the default 240-min limit needs about 27 s of CPU (fine), but the allowed 720-min ceiling needs about 80 s. That exceeds both the 60 s `RLIMIT_CPU` and the 90 s wall, so a valid configuration fails deterministically with `SIGXCPU`. The 395's CPU is unmeasured.

**Fix:** derive both limits from `max_duration_seconds` (for example, `CPU = 10 s + 0.02 × seconds`, wall = 2× CPU), or reject ceiling combinations the fixed limits can't serve. **Test:** decode a long synthetic file (silence at the configured maximum) under the real limits.

### ID-07 — The free-space floor misses unknown-length downloads and the decoded WAV

**Where:** §5.2 `ensure_free_space_for_download`; §2.3 `.work/*.wav`.

**Problem:**
- The floor is checked once, before streaming, using `Content-Length` "if known". beehiiv sends none (X-A6), so a 300 MB download can cross the floor.
- The decoded WAV (32 KB per audio second: 460 MB at 240 min, 1.38 GB at the 720-min ceiling) is written to the same volume and is never checked against the floor.

**Fix:** re-check free space every N MB while streaming. Check `free − expected_wav_bytes ≥ floor` before decoding (expected size from the probe duration, capped by `RLIMIT_FSIZE`). **Test:** extend `1i-T06` with a patched `disk_usage`.

### ID-08 — Expired-item eviction ignores active jobs and can cause a re-download loop

**Where:** §5.2 rule 3 (rules 4 and 5 exempt active `transcribe_audio` jobs; rule 3 doesn't); §5.5 step 1 ("file vanished → re-enqueue `fetch_audio`").

**Failure scenario:**
1. An item expires while its `transcribe_audio` job is queued. Rule 3 evicts the file post-commit.
2. `transcribe_audio` step 1 re-enqueues `fetch_audio`, which downloads again.
3. The next sweep evicts the file again: bandwidth spent repeatedly on an expired item.

**Fix:** either exempt assets with an active job from rule 3 (as rules 4 and 5 do), or decide that expired items cancel pending audio work (status per `ID-03`). Cap the vanished-file re-fetch to once per job chain. **Test:** in `1i-T06`.

### ID-09 — `ground_digest_transcript` read → LLM → write needs a defined fence, and carry-forward is ambiguous

**Where:** §6.2.

**Problem:**
- The stage reads `digest_entries`, spends about 30–40 s in the LLM, then writes. The LLM slot serializes it against `enrich_item`, but not against IO-pool and API writers: `reprocess-digest` and per-entry research commits, the `HD-02` class from the `1h` review. The design says "preserving … `research_context` (`HD-02`)" but doesn't say how: re-read under `FOR UPDATE`, merge by `entry_id`, drop rewrites for entries that no longer exist, and skip if the enrichment row was replaced.
- The carry-forward rule offers two different behaviours: "preserves transcript-grounded gists … (**or** re-runs `TranscriptDigestSource` directly during `enrich_item`)". These differ in LLM cost and in whether a re-enrichment refreshes the gists.

**Fix:** state the fence (reuse whatever `HD-02`'s resolution implemented) and pick one carry-forward behaviour. **Test:** a barrier test with research committing between the stage's read and write (checklist `C1`).

### ID-10 — Publisher-transcript call sites don't cover every audio item

**Where:** §5.1 automatic call site 2: `extract_content` runs the parser only "for `digest`/`podcast` audio items".

**Problem:** `FR-AUD-03` says parsing runs "for every audio item whose feed policy is not `off`", and `FR-AUD-01` says "whatever its feed's content kind". Both feeds that publish transcripts (Interconnects, Latent Space) are `article`-kind. If a transcript exists only in the extracted page HTML, it is missed.

Also, §5.1 should say that parsing (up to 1 MiB, in `to_thread`) happens **before** taking `Item FOR UPDATE`, as `L3`/`C1` require. As written, "attempts parsing … Under `Item FOR UPDATE`: …" is ambiguous.

**Fix:** drop the content-kind restriction and state the parse-then-lock order. **Test:** an `article`-kind feed fixture in `1i-T05`.

### ID-11 — `whisper-server` unit hardening gaps

**Where:** §2.4, §7.4, ADR 0007 decision 2.

**Problems verified in source:**
- **Static file serving:** `whisper-server` serves static files from `--public` (default relative path `examples/server/public`, `set_base_dir` at `server.cpp:1292`). The unit should pass `--public` pointing at an empty, dedicated directory.
- **`/load` crashes the server:** with an existing non-model path, `/load` calls `exit(1)` (`server.cpp:1213`). The unit needs `Restart=on-failure`, and health should show restarts.
- **Boot ordering:** binding `172.17.0.1` fails if the user unit starts before `docker0` exists. Use `Restart=on-failure` with `RestartSec`, or document the ordering. The existing Ollama guidance (`architecture.md:160`) has the same issue, but this unit is new and the design controls it.
- **The API key does nothing against the default runtime:** `whisper-server` has no auth, so `TRANSCRIBER_API_KEY` only matters behind a proxy. Say so, so the key isn't mistaken for protection of `/load`.

**Test:** a static test that the rendered unit contains `--public`, `--host 172.17.0.1`, and no `--convert`.

### ID-12 — Transcript text sizes on the search paths are unmeasured

**Where:** §7.1, §8.1–8.2.

**Problems:**
- **Client:** up to 50 cached transcripts × up to 400 k chars (about 20 M chars) go into the in-memory MiniSearch index on the laptop, rebuilt at startup. The server caps FTS input at 250 k; the client has no cap.
- **Server:** `ts_headline` over a 64 KB transcript slice for every matched item on a result page, and `to_tsvector` over 250 KB on every one of the seven `search_vector` rebuilds (each enrichment, poll update, research commit).
- **Double indexing:** Interconnects' `raw_summary` already contains the transcript, so it is indexed twice.

**Fix:** cap client-indexed transcript text (for example, the first 100 k chars), and measure search latency for a page of transcript hits in `1i-T13`. Optionally skip transcript text in `raw_summary` when `source = publisher`, or accept the duplication explicitly.

---

## Nit

### ID-13 — Text inconsistencies

- §5.3 step 4 says to "**Keep** `item.transcript_status = "queued"`", but step 2 set it to `downloading`. It should say **set**.
- §5.5 says "lease `180 s`", but `DEFAULT_LLM_LEASE_SECONDS = 300` (`jobs/queue.py:25`).
- §5.3 refers to `rerun_requested`, but the existing helper is `enqueue_or_mark_rerun` (`extract_content.py:33`). Use its name and semantics.
- §9.1 says "7 modules", then lists an "8th".
- §2.3's heading "Zero network access" overstates what `-protocol_whitelist` gives (see `ID-02`).

### ID-14 — Name the deliberately fixed constants

`FR-AUD-09` makes "every limit" in `FR-AUD-*` configurable. Several limits are fixed constants:
- `AUDIO_DECODE_TIMEOUT_SECONDS`, `MAX_SINGLE_REQUEST_SECONDS`;
- `DIGEST_TRANSCRIPT_LLM_BATCH_SIZE`, `MAX_CLIENT_CACHED_TRANSCRIPTS`, `MAX_FTS_TRANSCRIPT_CHARS`;
- the quality-flag thresholds and the 2-hour orphan age.

Most aren't `FR-AUD` limits, but the decode timeout is a per-file wall-clock limit. List which constants are intentionally fixed, and derive the decode timeout per `ID-06`.

---

## Owner decisions (2026-12-03)

| Question | Decision |
| :--- | :--- |
| **`Q-A`** decoder network isolation (`ID-02`) | **(a) seccomp filter** in the decoder child, blocking `socket()` except `AF_UNIX`, verified inside the real worker container. **Fallback (b):** a network-less decoder container, if (a) can't be verified. Record the `/load` residual risk in ADR 0007. |
| **`1i-Q1`** port | **`8178`**, bound to the Docker bridge (`172.17.0.1`). |
| **`1i-Q2`** decoder | **Debian `ffmpeg`/`ffprobe` CLI** in a separate subprocess (not PyAV). |
| **`1i-Q3`** Dig Deeper grounding | **Option A:** ground all timestamped non-sponsored entries once the transcript is ready, plus `enrich_digest_entry` on the clicked entry. |
| **`1i-Q4`** long episodes | **Single request** for all durations, bounded by the client timeout (`ID-01`). Remove the 60-min chunking (`ID-05`). |

## Questions for the project owner

- **`Q-A` (`ID-02`):** network isolation for the decoder. Options:
  - **(a)** a seccomp filter in the child process: no new service, but needs `libseccomp` bindings or hand-built BPF, verified inside Docker;
  - **(b)** a network-less decoder container: stronger, but one more service.

  **Recommendation: (a)**, with (b) as the fallback if (a) can't be verified in the container.
- **The design's own `1i-Q1`–`Q4`:**
  - **Q1 (port `8178`):** agree.
  - **Q2 (Debian `ffmpeg` CLI rather than PyAV):** agree. It keeps native decoding out of the worker process, which `ID-02` builds on.
  - **Q3 (Option A, ground all timestamped entries once transcribed):** agree. The GPU cost is already paid, and the LLM cost is about 30–40 s.
  - **Q4 (chunking):** single-shot, per `ID-05`.

---

## Resolutions (2026-12-03)

All 14 findings (`ID-01`–`ID-14`: 3 Major, 9 Minor, 2 Nits) and all 5 owner decisions (`Q-A`, `1i-Q1`–`1i-Q4`) have been addressed in [`docs/design/1i-podcast-audio-and-transcripts.md`](../design/1i-podcast-audio-and-transcripts.md) and [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md), with [`docs/architecture.md`](../architecture.md), [`docs/design/README.md`](../design/README.md), and [`docs/README.md`](../README.md) kept in sync.

### Owner decisions applied
- **`Q-A` (`ID-02`):** Selected **(a)** fail-closed OS-level seccomp-BPF filter in the decoder subprocess (blocking `socket()` for every domain except `AF_UNIX` with `EPERM`, with fallback **(b)** network-less container documented if seccomp fails on any unsupported architecture/runtime), empirically verified inside `smartrss-backend:local` (see `ID-02` below), and recorded the unauthenticated `whisper-server` `/load` residual risk in ADR 0007 Consequences.
- **`1i-Q1`:** Port **`8178`** bound to Docker bridge gateway `172.17.0.1` (§1.4, §2.4, §7.4, ADR 0007 Decision 2).
- **`1i-Q2`:** Debian **`ffmpeg`/`ffprobe` CLI** invoked strictly inside the isolated seccomp-confined subprocess (not PyAV) (§1.4, §2.3, §7.4, ADR 0007 Decision 3).
- **`1i-Q3`:** **Option A** — ground all timestamped non-sponsored digest entries once the transcript is ready via `ground_digest_transcript`, plus `enrich_digest_entry` on the clicked entry (§1.4, §6.2–§6.3).
- **`1i-Q4`:** **Single-shot** request for all durations bounded by the client timeout; 60-minute WAV chunking removed (§1.3 `1i-D04`, §1.4, §5.4, `ID-05`).

### Major findings

- **`ID-01` — Split transcription timeouts (outage vs item-specific slowness) & poison-trial guard**
  - **Spec updates:** [`1i-podcast-audio-and-transcripts.md`](../design/1i-podcast-audio-and-transcripts.md) §5.4 (exception hierarchy & single-shot request timeout), §5.5 (Step 3 `L10` poison-trial guard), §9.3 (`1i-T08`).
  - **Resolution:** Split `TranscriberUnavailableError` (Class 1 — connect/DNS/TLS/write errors, `503`/loading, or post-upload read timeout where `/health` also fails) from new `TranscriberItemTimeoutError` (Class 2 — post-upload read timeout where a follow-up `GET /health` returns `200 ok`). `TranscriberItemTimeoutError` consumes an attempt, transitions the item to `failed` with `"Transcription took longer than N s"` once `max_attempts` is exhausted (never wedging `transcriber_breaker`), and is covered by the `L10` poison-trial guard during half-open recovery. Request read timeout is derived from episode duration: `min(audio_transcribe_wall_seconds, max(180, ceil(1.5 * audio_duration_s)))`.
  - **Planned verification (`1i-T08`):** Fixture server that accepts upload and hangs while `/health` returns `200 ok`; asserts item reaches `failed` with `"took longer than N s"`, `transcriber_breaker` remains closed, and a second queued item transcribes immediately.

- **`ID-02` — OS-enforced seccomp-BPF network isolation for the audio decoder subprocess & `/load` residual risk**
  - **Spec updates:** [`1i-podcast-audio-and-transcripts.md`](../design/1i-podcast-audio-and-transcripts.md) §1.1, §1.3 (`1i-D03`), §1.4 (`Q-A`), §2.3 (step 3 renamed & specified with fail-closed seccomp-BPF), §9.1 (`extract/audio_ops.py`), §9.3 (`1i-T04`); [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md) Decision 3 & Consequences; [`docs/architecture.md`](../architecture.md) §3.3 & §6.2.
  - **Resolution:** The decoder subprocess wrapper installs a fail-closed classic seccomp-BPF filter (`PR_SET_NO_NEW_PRIVS` + `PR_SET_SECCOMP` / `SECCOMP_MODE_FILTER`, pure Python stdlib `ctypes` + `struct`, supporting `x86_64` and `aarch64` with fail-closed abort on any other architecture or failed `prctl`) before `exec`ing `ffprobe`/`ffmpeg`. The filter intercepts `SYS_socket` (`41` on `x86_64`, `198` on `aarch64`), checks both 32-bit halves of `args[0]` (`domain`), and returns `SECCOMP_RET_ERRNO | EPERM` for every domain except `AF_UNIX (1)`. Documented fallback **(b)** (`network_mode: none` decoder container) if seccomp cannot be installed in any environment, and explicitly recorded the unauthenticated `whisper-server` `POST /load` residual risk in ADR 0007 Consequences.
  - **Empirical container verification (2026-12-03):** Verified the exact 10-instruction BPF program on host and inside the real worker image (`docker run --rm --user 1000:1000 smartrss-backend:local`):
    - Container socket probe result: `{'AF_INET': 'BLOCKED(1)', 'AF_INET6': 'BLOCKED(1)', 'AF_UNIX': 'ALLOWED'}` (`errno 1 = EPERM` under Docker's default seccomp profile as non-root uid `1000`).
    - Host `ffmpeg` decode under the identical seccomp filter with `-threads 1 -protocol_whitelist file -f mp3 -c:a mp3`: exited `rc=0`, produced `32,078` bytes of valid 16 kHz mono WAV.
  - **Planned verification (`1i-T04`):** Real child entrypoint probe attempting `socket.create_connection(("1.1.1.1", 80))` and `("172.17.0.1", 8178)`, asserting both raise `PermissionError` (`EPERM`) while `AF_UNIX` succeeds, verified inside the real worker container.

- **`ID-03` — Complete `items.transcript_status` state transition table & universal `C12` invariant**
  - **Spec updates:** [`1i-podcast-audio-and-transcripts.md`](../design/1i-podcast-audio-and-transcripts.md) §5.3 Step 1, §5.5 Step 1, new §5.6 (`items.transcript_status` State Transition Table & Universal Invariant), §9.3 (`1i-T08`).
  - **Resolution:** Added an explicit transition table covering every API and worker exit path (`fetch_audio`, `transcribe_audio`, `reaper`, `POST /transcribe`) and the universal `C12` invariant: `transcript_status ∈ {queued, downloading, transcribing}` if and only if an active (`queued`/`running`) `fetch_audio` or `transcribe_audio` job exists for the item. Every non-success exit with no follow-up job sets `ready` (preserving an existing current transcript) or `failed` with a concise user-facing reason (e.g., `"Audio transcription disabled"`, `"Audio disabled for this feed"`, `"Item has no audio enclosure"`, `"Item expired before transcription"`) and emits an `item` `SyncEvent`.
  - **Planned verification (`1i-T08`):** Table-driven PG16 integration test executing every exit path and asserting the `C12` invariant holds after each.

### Minor findings

- **`ID-04` — Explicit `IO_JOB_TYPES`, `LLM_JOB_TYPES`, and `STAGE_TO_JOB_TYPES["audio"]` membership + static guard**
  - **Spec updates:** §5.3 (explicit `IO_JOB_TYPES` tuple including `fetch_audio`), §5.5 (explicit `LLM_JOB_TYPES` tuple including `ground_digest_transcript`), §7.4 (`STAGE_TO_JOB_TYPES["audio"]` splitting across both pools), §9.3 (`1i-T16`).
  - **Resolution:** Added `fetch_audio` to `IO_JOB_TYPES`, added `ground_digest_transcript` to `LLM_JOB_TYPES`, documented how `run-once --stage audio` splits across both pools, and added a static guard test in `1i-T16` asserting every enqueued `job_type` in `src/` appears in exactly one of `IO_JOB_TYPES` or `LLM_JOB_TYPES`.

- **`ID-05` — Remove 60-min WAV chunking; single-shot upload for all durations**
  - **Spec updates:** §1.3 (`1i-D04`), §1.4 (`1i-Q4`), §4.5, §5.4, §9.1 (`audio/transcriber.py`), §9.3 (`1i-T07`).
  - **Resolution:** Removed `MAX_SINGLE_REQUEST_SECONDS` and 60-minute WAV chunking/stitching; all episodes within `audio_max_duration_minutes` are streamed in one multipart request bounded by the duration-derived client timeout (`ID-01`). `1i-T07` includes a recorded/simulated `> 600 s` request fixture proving single-shot completion.

- **`ID-06` — Duration-scaled decoder `RLIMIT_CPU` and wall-clock limits**
  - **Spec updates:** §2.3, §4.5, §9.1 (`extract/audio_ops.py`), §9.3 (`1i-T04`); ADR 0007 Decision 3.
  - **Resolution:** Replaced fixed `60 s` CPU / `90 s` wall decoder limits with duration-derived formulas: `decode_cpu_seconds = clamp(ceil(15 + 0.02 * max_duration_s), 30, 600)` and `decode_wall_seconds = clamp(decode_cpu_seconds * 2, 60, 900)` (~`303 s` CPU / `606 s` wall at the 240-min default, `600 s` CPU / `900 s` wall at the 720-min ceiling, comfortably covering multi-threaded `ffmpeg` CPU accounting). `1i-T04` tests decoding a long synthetic silence file under the real limits.

- **`ID-07` — Mid-stream free-space floor re-check & pre-decode WAV free-space check**
  - **Spec updates:** §2.1 (`free_space_check_fn` every `FREE_SPACE_RECHECK_BYTES = 16 MiB`), §2.3 (pre-decode WAV space check using `min(ceil(duration_s * 32_000 * 1.05), RLIMIT_FSIZE)`), §5.2, §9.3 (`1i-T06`); ADR 0007 Decision 3.
  - **Resolution:** `fetch_to_file()` re-invokes `free_space_check_fn` every 16 MiB while streaming (catching unknown `Content-Length` downloads like beehiiv), and `transcribe_audio` verifies `free_bytes - expected_wav_bytes >= floor_bytes` (evicting unstarred LRU if needed, else failing cleanly) before spawning `ffmpeg`. Covered by `1i-T06` with patched `disk_usage`.

- **`ID-08` — Active-job exemption on expired-item eviction & vanished-file re-fetch cap**
  - **Spec updates:** §5.2 Rule 3, §5.5 Step 1 & Step 4, §9.3 (`1i-T06`).
  - **Resolution:** Rule 3 now exempts assets with an active `fetch_audio`/`transcribe_audio` job (matching Rules 4–5); once `transcribe_audio` commits, if the item is expired and unstarred its cached audio file is immediately evicted. Additionally capped `transcribe_audio` vanished-file re-enqueues at `MAX_VANISHED_FILE_REFETCHES = 1` per job chain (`payload.refetch_count`), failing cleanly on a second miss so a re-download loop is impossible. Covered by `1i-T06`.

- **`ID-09` — Explicit commit-time fence for `ground_digest_transcript` & single carry-forward rule**
  - **Spec updates:** §6.2, §9.3 (`1i-T12`).
  - **Resolution:** Specified the exact `HD-02`-style commit fence: `ground_digest_transcript` snapshots `target_enrichment_id` before LLM calls; at commit it re-reads `item_enrichments WHERE id = target_enrichment_id AND is_current = TRUE FOR UPDATE` (aborting cleanly if replaced by a newer enrichment), merges strictly by `entry_id`, skips any entry where `gist_source == "dig_deeper"`, preserves `research_context` and `research_sources_fp`, and drops entries removed from the current list. Eliminated carry-forward ambiguity during full `enrich_item`: when a current transcript exists, `enrich_item` always runs `TranscriptDigestSource` directly against the active prompt/profile while `carry_forward_entry_research` preserves `dig_deeper` gists and `research_context`. Covered by a barrier-forced `C1` test in `1i-T12`.

- **`ID-10` — Publisher-transcript parsing across all `content_kind` feeds + parse-before-lock order**
  - **Spec updates:** §5.1 (automatic call site 2 and explicit `L3`/`C1` parse-before-lock order), §9.3 (`1i-T05`).
  - **Resolution:** Dropped the `digest`/`podcast` restriction from `extract_content` so publisher-transcript parsing runs for **every** audio item (`enclosure_url IS NOT NULL`, `audio_policy.mode != "off"`) regardless of `content_kind` (covering `article`-kind feeds like Interconnects and Latent Space). Explicitly required `parse_publisher_transcript()` to run inside `asyncio.to_thread()` **before** acquiring `Item FOR UPDATE`. Covered by an `article`-kind fixture in `1i-T05`.

- **`ID-11` — `whisper-server` systemd unit hardening & auth documentation**
  - **Spec updates:** §2.4, §7.4, §9.3 (`1i-T16`); ADR 0007 Decision 2 & Consequences; [`docs/architecture.md`](../architecture.md) §6.2.
  - **Resolution:** Unit passes `--public %h/.local/share/smartrss/whisper-empty` (dedicated empty mode-`0700` dir so `examples/server/public` is never served), sets `Restart=on-failure` / `RestartSec=5` / `StartLimitIntervalSec=120` / `StartLimitBurst=10` (recovering from `/load` `exit(1)` and boot ordering before `docker0`), explicitly omits `--convert`, and states clearly that `whisper-server` has no built-in HTTP authentication (`TRANSCRIBER_API_KEY` applies only behind a reverse proxy). `1i-T16` adds a static test checking the rendered unit.

- **`ID-12` — Bounded transcript search inputs & latency verification**
  - **Spec updates:** §7.1 (`MAX_HEADLINE_TRANSCRIPT_CHARS = 32_768`, explicit acceptance of PG `tsvector` lexeme-deduped `C`/`D` overlap for `source = "publisher"`), §8.2 (`MAX_CLIENT_SEARCH_TRANSCRIPT_CHARS = 100_000`), §9.3 (`1i-T13`, `1i-T17`).
  - **Resolution:** Capped client MiniSearch transcript indexing to `100_000` chars per cached item (`<= 5 MB` across 50 cached transcripts; full segments remain in Dexie for reading), reduced server `ts_headline` transcript slice to `32_768` chars (fetched only when title/summary/body has no match), explicitly documented why PG `tsvector` lexeme dedup makes publisher `raw_summary` overlap negligible, and added a 20 × 200 KB PG16 search latency measurement/assertion to `1i-T13`.

### Nits

- **`ID-13` — Text inconsistencies fixed**
  - **Spec updates:** §2.3 (heading updated to reflect OS-enforced seccomp-BPF network isolation), §5.3 Step 4 (`"Keep"` → `"Set"` `item.transcript_status = "queued"`), §5.3 (`enqueue_or_mark_rerun` name & semantics), §5.5 (`DEFAULT_LLM_LEASE_SECONDS = 300 s`), §9.1 (`"7"` → `"8"` critical modules).

- **`ID-14` — Explicit inventory of intentionally fixed & derived engineering constants**
  - **Spec updates:** New §4.5 (`Intentionally Fixed & Derived Engineering Constants`), §2.3 (`decode_cpu_seconds` / `decode_wall_seconds` derived from `audio_max_duration_minutes`, `MAX_SINGLE_REQUEST_SECONDS` removed).

### Verification (`make check`)
- `make check` passed on `milestone/1i` (2026-12-03):
  - `ruff check` & `ruff format --check` (162 files) + `mypy src` (82 source files): 0 issues
  - Backend `pytest`: **453 passed**, 6 deselected (`91%` overall coverage; all critical core modules `>= 90%`)
  - Client runner `pytest`: **32 passed** (`95%` coverage)
  - Frontend `vitest`: **100 passed** (12 test files, `90.78%` statements / `88.45%` branches; all critical `>= 90%` and core `>= 80%` gates passed)

---

## Verification pass (2026-12-03)

- **Verifier:** Claude Code (Opus 5.5), in a fresh pass over the design at `88cd730`.
- **Diff checked:** `02e44ce..88cd730` across the design, ADR 0007, `architecture.md`, `docs/README.md` and `design/README.md`.
- **Nature of the review:** this is a design review, so there is no code to revert. Each resolution was checked against the design text, and the load-bearing claims were reproduced where that was cheap.

### `make check`

- **Result:** exit 0.
  - Backend: 453 passed, 6 deselected, 91 % total coverage; critical gates passed.
  - Client runner: 32 passed, 95 %.
  - Frontend: 100 passed; 90.78 % statements, 88.45 % branches; critical and core gates passed.
- **Comparison:** these match the numbers recorded in the resolution exactly. As expected, the diff changes only docs.

### Verdicts

| ID | Verdict | Evidence |
| :--- | :--- | :--- |
| `ID-01` | ✅ | §5.4 adds `TranscriberItemTimeoutError` (Class 2: a post-upload read timeout while `/health` is `200`). It uses separate connect, write and read timeouts and an `upload_completed` flag. §5.5's `L10` guard now covers timeouts and keeps the breaker closed. `1i-T08` has the hang-after-upload fixture. Remaining text issue: see implementation note **N-1**. |
| `ID-02` | ✅ | §2.3 item 2 and ADR 0007 decision 3 specify a fail-closed seccomp filter installed before `exec`. **Reproduced independently:** I built the described filter (arch check, then `socket`, then both halves of `args[0]` must be `AF_UNIX`) inside `smartrss-backend:local` as uid 1000. `AF_INET` and `AF_INET6` returned `EPERM`, `AF_UNIX` was allowed, and a child process inherited the filter: `create_connection(("172.17.0.1", 8178))` raised `PermissionError`. The `/load` residual risk is recorded in ADR 0007. See note **N-2**. |
| `ID-03` | ✅ | New §5.6 has a transition table covering all 19 exit paths, plus the universal invariant. §5.3 and §5.5 step 1 now transition the status. The `SIGTERM` release resets the status to `queued`. `1i-T08` has a table-driven invariant test. |
| `ID-04` | ✅ | `fetch_audio` is in `IO_JOB_TYPES` (§5.3); `ground_digest_transcript` is in `LLM_JOB_TYPES` (§5.5); §7.4 defines `STAGE_TO_JOB_TYPES["audio"]` and the split. `1i-T16` has a static test that each job type is in exactly one tuple. |
| `ID-05` | ✅ | Chunking and `MAX_SINGLE_REQUEST_SECONDS` are removed. `grep` finds no stale "chunk" references beyond the 64 KiB streaming chunks. §5.4 cites the per-socket-operation semantics correctly. |
| `ID-06` | ✅ | The limits are now derived (§2.3, §4.5, ADR 0007): about 303 s CPU and 606 s wall at 240 min, 600 s and 900 s at 720 min. That is more than 7× the measured requirement (about 80 s CPU extrapolated at 720 min). `1i-T04` covers a long decode. |
| `ID-07` | ✅ | §2.1 rechecks free space every 16 MiB while streaming; §2.3 step 4 and §5.2 check before decoding, using the probed duration capped by `RLIMIT_FSIZE`. `1i-T06` covers both. |
| `ID-08` | ✅ | Rule 3 now exempts active `fetch_audio`/`transcribe_audio` jobs. Expired items are evicted after their transcription commits. `MAX_VANISHED_FILE_REFETCHES = 1` is carried in the payload, and the table includes the second-miss `failed` row. |
| `ID-09` | ✅ | §6.2 specifies a fence: snapshot `target_enrichment_id`, then at commit time re-read under `FOR UPDATE`, skip if the enrichment was replaced, merge by `entry_id`, skip entries with `gist_source == "dig_deeper"`, and drop entries that were removed. There is now one carry-forward rule: `enrich_item` always reruns `TranscriptDigestSource`. `1i-T12` has a barrier test. |
| `ID-10` | ✅ | The `content_kind` restriction is removed from all call sites (§5.1). Parse-before-lock is explicit, with a re-check under the lock. `1i-T05` has an `article`-kind fixture. |
| `ID-11` | ✅ | The unit gains `--public` pointing at an empty directory, `Restart=on-failure`/`RestartSec`/start limits and no `--convert`. The missing auth is stated in §2.4, §7.4 and ADR 0007. `1i-T16` statically checks the rendered unit. |
| `ID-12` | ✅ | The client caps indexed text at 100 k chars (§8.2), `ts_headline` uses a 32 KiB slice only when there is no other match, and `1i-T13` measures latency. The conclusion that duplicate indexing is negligible is **correct, but the stated reason isn't**. See note **N-3**. |
| `ID-13` | ✅ | All five text fixes are present: "Set", `enqueue_or_mark_rerun`, the 300 s lease, 8 modules, and the §2.3 heading. |
| `ID-14` | ✅ | New §4.5 lists the fixed and derived constants. |
| Owner decisions | ✅ | `Q-A` and `1i-Q1`–`Q4` are applied consistently in §1.4, §2.3, §2.4, §5.4, §6.2–6.3, §7.4 and ADR 0007. |

**Drift checks:**
- Each review row appears once in `docs/README.md`, and the design index has one `1i` row.
- The design header, the design index, the review header and ADR 0007 (`Proposed`) all agree.
- `CRITICAL_MODULES` is unchanged, as expected before implementation.
- `.env.1a-1c` is still untracked (pre-existing; it should not be committed).

### Implementation notes (non-blocking; carry into the `1i` implementation review)

None of these leaves a finding unresolved. They are small precision points to settle while implementing.

- **N-1 (`ID-01`): pick one attempt rule for `TranscriberItemTimeoutError`.** The resolution says it "consumes an attempt … `failed` once `max_attempts` is exhausted". §5.4 says it "fast-fails the item", and the §5.6 table maps Class 2 straight to `failed`. The table also mentions an undefined "Class-3 final dead-letter". Recommendation: fail on the first timeout. Each retry would cost up to `audio_transcribe_wall_seconds` of GPU slot. Then define or remove "Class-3".
- **N-2 (`ID-02`): make the filter self-sufficient.** Two other ways to create network sockets, `io_uring` (`IORING_OP_SOCKET`) and the x32 syscall range (`nr | 0x40000000`, which passes the `AUDIT_ARCH_X86_64` check), are blocked today only by things outside the design:
  - `io_uring`: Docker's default profile (`io_uring_setup` returned `EPERM` in `smartrss-backend:local` on Docker 29.1.3). It is enabled on the host (`io_uring_disabled = 0`).
  - x32: this host kernel (`CONFIG_X86_X32_ABI` not set).

  Add two instructions to the filter: return `EPERM` for `io_uring_setup` (425 on x86_64 and aarch64), and for any `nr >= 0x40000000` on x86_64. Assert both in `1i-T04`, so the guarantee holds outside Docker and on other kernels.
- **N-3 (`ID-12`): reword the reason in §7.1.** It says a `tsvector` "deduplicates lexemes (retaining the single highest weight `'C'`)". That is not how PostgreSQL works: `||` keeps both position sets with their own weights (`'alpha':1C,4`). Measured on a real 100-min local transcript (102,935 chars): the `tsvector` is 41,180 bytes alone and 44,040 bytes when indexed twice (+7 %). The overhead is small because of the 256-positions-per-lexeme cap, so the conclusion stands. Separately, and pre-existing: `raw_summary` goes into weight `'C'` uncapped (`fts.py:123`, unlike the 64 KB slice used in the batch path at `:582`). §7.1's "safely under 1 MB" budget should either include it or cap it.

### Status

All 14 findings are resolved, and all five owner decisions are applied. **Review status: Verified (2026-12-03).** The `1i` design is ready for the owner's approval decision; ADR 0007 stays `Proposed` until then.

**Owner decision (2026-12-03):** the project owner approved the `1i` component design, and ADR 0007 is now `Accepted`.
