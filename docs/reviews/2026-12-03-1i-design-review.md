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
- **Status:** Open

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
