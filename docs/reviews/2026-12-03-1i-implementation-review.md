# `1i` Implementation Review — Podcast Audio & Transcripts on Request

- **Date:** 2026-12-03
- **Scope:** `milestone/1i` at `5131e98` (implementation commit), on top of the approved design at `27dc11c`. Base is `main` at `5177e5b`. The branch diff `main...milestone/1i` touches 105 files, +22,233 / −505, including the design, its review and ADR 0007. The implementation is the single commit `5131e98` (100 files, +20,838 / −499). This is a committed branch diff, so there is no process deviation.
- **Specs checked:**
  - the [`1i` design](../design/1i-podcast-audio-and-transcripts.md) (Approved 2026-12-03);
  - the [`1i` design review](2026-12-03-1i-design-review.md) (`ID-01`–`ID-14`, owner decisions `Q-A`, `1i-Q1`–`Q4`, implementation notes `N-1`–`N-3`);
  - [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md);
  - `requirements.md` §4.9 (`FR-AUD-01`–`11`, `NFR-SEC-05`, `NFR-AUD-01`, `NFR-OPS-03`) and the §6 exit criteria;
  - `data-model.md` and `architecture.md`;
  - the [review checklist](../review-checklist.md).
- **Reviewer:** Claude Code (Opus 5.5)
- **Status:** `Verified (2026-12-03)` (pass 1: 9 of 10 resolved; pass 2: follow-ups `II-01-F1`–`F3`; pass 3: `II-01-F4` resolved — all findings and follow-ups resolved and revert-proven)
- **Owner decision:** The project owner approved the `1i` implementation on 2026-12-03 (**Implementation Approved**), accepting the residual risks listed in verification pass 3.

## Review outcome

**What's solid**:
- **The decoder sandbox holds in the real worker image.**
  - I rebuilt `smartrss-backend:local` from `5131e98` and ran the shipped `run_audio_seccomp_probe()` and `decode_audio_isolated()` as uid 1000 with `--memory 2g --pids-limit 128`. `ffmpeg` and `ffprobe` are installed. `AF_INET` to `1.1.1.1:80`, `AF_INET` to the Docker bridge `172.17.0.1:8178`, `AF_INET6`, `io_uring_setup` and the x32 `socket` all return `EPERM`, and `AF_UNIX` is allowed.
  - A real 65.5-minute MP3 (Interconnects) decodes to 16 kHz mono WAV in 2.1 s.
  - I checked every jump offset in both BPF programs: x86_64 (13 instructions) and aarch64 (12). Each `EPERM` branch lands on the `EPERM` return, and the `args[0]` high word is checked. `N-2` is implemented and tested.
  - The filter is installed before the first `execve`. Installation failure falls into the runner's `except Exception` branch, which reports `failed` without decoding, so it fails closed.
- **The end-to-end transcription path works against the pinned server, and `NFR-AUD-01` is met on the 495.**
  - I ran the shipped `probe_audio_isolated` → `decode_audio_isolated` → `TranscriberAdapter.transcribe_wav` against the pinned `whisper-server` (`2747e205`, `large-v3-turbo-q8_0`, Silero VAD) on a 65.5-minute episode.
  - Two runs took 70.0 s and 75.2 s (52–56× real time), which is **1.78–1.91 min per 100 min** against the 5-minute target.
  - `X-A1` (re-measuring on the target 395 host) is still open.
- **The publisher-transcript parser is accurate on production data.** I ran `parse_publisher_transcript` on the 21 real exported podcast items:
  - It recovers every timestamped paragraph of all 3 Interconnects episodes (66/66, 51/51, 95/95) and of the 1 Latent Space episode that has a transcript (49/49).
  - It returns `None` for all 17 others, including LWiAI #256, whose body mentions "transcript" without a heading.
- **`D7` is handled structurally, not writer by writer.**
  - `rebuild_item_search_vector` defaults `transcript_text` to a sentinel and reloads the current transcript itself, so any existing or future writer preserves transcript terms unless it passes text explicitly.
  - Both FTS writers bound `raw_summary` at 64 KiB (`N-3`).
- **The `ID-01` / `N-1` timeout split matches the design.**
  - `upload_completed` is set only after the multipart suffix has been sent.
  - A post-upload `ReadTimeout` with `/health == ok` fails the item on its first occurrence and keeps the breaker closed.
  - The `ID-09` commit fence re-reads the current enrichment under `Item FOR UPDATE` and skips `gist_source == "dig_deeper"` entries.
- **Gates.** `make check` exits 0:
  - backend: 492 passed, 7 deselected, 89.41 %;
  - all 8 new critical modules are at or above 90 % (lowest: `fetch_audio.py` 90.35 %);
  - runner: 32 passed, 94.87 %;
  - frontend: 106 passed; critical and core gates pass.

**Main risks**:
1. **A file that makes `whisper-server` return HTTP 500 is retried forever.** Every 500 is classed as an outage. The job never uses an attempt, and the transcriber breaker reopens on every half-open trial, which also delays every other episode. Each cycle costs a full GPU inference. Reproduced (`II-01`).
2. **Two `transcript_status` invariant leaks** (`ID-03`):
   - an unexpected exception in `fetch_audio` dead-letters the job through the runner's generic handler, which has no audio hook, so the item stays `queued` forever (`II-03`, reproduced);
   - a publisher re-parse during an active local transcription sets `ready` while the job is still running (`II-05`).
3. **The milestone exit criteria for live verification are not covered by a runnable test** (`II-02`). The committed live test errors before it starts, and it does not do the 15-minute WER, `NFR-AUD-01` timing or digest-eval checks.

| Severity | Count | IDs |
| :--- | :--- | :--- |
| Blocker | 0 | — |
| Major | 1 | `II-01` |
| Minor | 6 | `II-02`–`II-07` |
| Nit | 3 | `II-08`–`II-10` |

**Recommendation:** Fix `II-01` before approval: a single bad episode takes transcription down for every other item. Fix `II-02`–`II-05` in the same pass; each is small. `II-06`–`II-10` can be resolved or accepted by the owner.

---

## Major

### II-01 — Any HTTP 500 from `whisper-server` counts as an outage, so a poison file is retried forever

- **Location:**
  - `backend/src/smartrss/audio/transcriber.py:428-436`: every status `>= 500` not in `{502, 503, 504}` raises `TranscriberUnavailableError`;
  - `backend/src/smartrss/worker/llm_slot.py:1113-1146`: Class 1 → `release_job_without_attempt` plus `transcriber_breaker.record_outage`;
  - `llm_slot.py:1167-1170`: the poison-trial guard applies only to Class-2 exceptions.
- **Design:**
  - §5.4 Class 1 lists `TranscriberConfigError` only for "`500` `"failed to process audio"` repeating across 2 distinct items / in half-open".
  - §5.5 (`L10`, `ID-01`): "If the trial item fails in half-open while `GET /health` passes — whether via `400`/decode error, post-upload read timeout, **or repeated `500` on the same item** — attribute the failure to that item (Class 2), keep the breaker closed".
  - Neither rule is implemented.
- **Why it matters:**
  - `whisper-server` returns `500 {"error":"failed to process audio"}` whenever `whisper_full_parallel` fails for that request (`server.cpp:1013-1015`). The recorded fixture `error_500_no_vad.json` shows the *same* body for the missing-VAD-model case. So the body cannot tell a per-file failure from a server misconfiguration.
  - Every 500 is therefore a Class-1 outage, which gives a loop with no exit:
    1. The job is released with `attempts` unchanged.
    2. The breaker opens.
    3. The daemon's health probe returns `ok`, so the breaker goes half-open.
    4. The same item is claimed again and returns 500 again.
    5. The breaker reopens with a longer backoff.
  - The item shows "Transcriber unavailable; retrying automatically" forever. System Health reports a transcriber outage while `/health` is `ok`. Every other queued episode waits behind the growing backoff. Each cycle spends a full GPU inference on the file.
  - The `TranscriberConfigError` branch (`"vad" in body and "model" in body`) cannot fire against the real server. It is reached only by a test with an invented body (`test_1i_transcriber_and_eval.py:250`, `b"error: failed to load vad model"`).
- **Reproduction (verified):** I used a temporary real-PG test, since deleted, with the T08 seeding helpers. It seeds one cached item and a `transcribe_audio` job (`max_attempts=3`), with `/health` returning `200 {"status":"ok"}` and `/inference` returning the recorded `error_500_no_vad.json` body. It then runs 5 rounds of "daemon probe → `enter_half_open()` → claim → `execute_transcribe_audio_with_breaker`". Output:
  ```text
  REPRO: inferences=5 job.status=queued attempts=0 item.transcript_status='queued'
         err='Transcriber unavailable; retrying automatically' breaker_open=True reason='transcriber_unavailable'
  ```
- **Invariant for the fix:** *A failure that repeats on the same item while the transcriber's `/health` is `ok` must end that item's job (Class 2, attempts consumed, then `failed`), and must not keep the transcriber breaker open. Only a failure that repeats across distinct items is a server-level outage or misconfiguration.*
- **Suggested fix:**
  - Map a generic 500 to a distinct `TranscriberServerError`.
  - In `execute_transcribe_audio_with_breaker`:
    - if the breaker is half-open (the trial), or the same `item_id` already hit a 500 since the last success, treat it as Class 2 and fail the item (`fail_job`; `permanent=False` is enough if you want a normal retry budget);
    - otherwise release without an attempt and record the item ID;
    - a second 500 on a *different* item before any success becomes `TranscriberConfigError` (Class 1, breaker open, health shows the configuration hint).
  - Apply the same rule to `RemoteProtocolError` / `ReadError` after `upload_completed`, which is what a server crash on one file looks like before systemd restarts it.
  - Delete or re-ground the dead `vad`/`model` body match.
- **Regression tests:**
  1. The reproduction above, asserting the item reaches `failed` within `max_attempts` trials, the breaker ends closed, and a second healthy item then transcribes.
  2. Two distinct items each returning the recorded 500 body: the breaker opens with `transcriber_config_error`, and neither job uses an attempt.
  3. The same pair of tests with a mid-response connection drop after upload.

## Minor

### II-02 — The live transcriber test can't run, and the §6 live exit criteria have no test (`1i-T18`)

- **Location:** `backend/tests/integration/test_1i_live_transcriber.py`.
- **Problem:**
  1. **The test errors before its body runs.** With `TRANSCRIBER_BASE_URL` set and a live server up, `pytest -m live_llm` on this file fails in setup with `RuntimeError: This event loop is already running`. The project runs pytest-asyncio in `auto` mode with a session-scoped loop (`pyproject.toml:89-91`), and the explicit `@pytest.mark.asyncio` conflicts with it. Every other live test lives in `tests/live/` without that mark. With the mark removed I ran a copy against the pinned server and it passed in 0.66 s, so the adapter is fine; the committed test just never executes.
  2. **The test covers less than the design requires.** It transcribes the 11-second `jfk.wav`. Design `1i-T18` and the requirements §6 exit criteria require:
     - the 15-minute X-A3 clip with WER within 2 points of the 12.4 % baseline;
     - the `NFR-AUD-01` timing check;
     - the digest-entry eval report on the owner's rated sample.

     None of these is automated.
- **Impact:** the milestone's live acceptance evidence doesn't exist in the repo. My own measurement above shows `NFR-AUD-01` is met on the 495, but nothing re-runs it.
- **Fix:**
  - Move the test to `tests/live/` and drop the explicit mark.
  - Add the 15-minute WER contract: the clip and reference transcript path come from env vars and the test skips if they are absent; reuse the X-A3 normalizer.
  - Add an `NFR-AUD-01` assertion: wall time per 100 audio-minutes ≤ 5 min, recorded in the test output.
  - Record the run results in the resolution.

### II-03 — An unexpected `fetch_audio` exception leaves `transcript_status` stuck at `queued` (`ID-03`)

- **Location:** `backend/src/smartrss/worker/runner.py:369-428`, the generic `except Exception` in `execute_claimed_job`.
- **Problem:**
  - `run_fetch_audio` catches download errors itself, but anything raised outside that `try` reaches the runner's generic handler. That includes `ensure_audio_cache_dirs` (an `OSError` on the volume), the Step 1/Step 4 DB transactions, and `os.replace` on a full disk.
  - The handler dead-letters the job on the last attempt. It calls item hooks for `poll_feed`, `extract_content` and `mini_research`, but not for `fetch_audio`.
  - `handle_reaped_audio_dead_letter` is wired only into the lease reaper. So the item keeps `transcript_status = 'queued'` (or `'downloading'`) with no active audio job, which breaks the §5.6 universal invariant.
- **Reproduction (verified):** a temporary test, since deleted, patched `fetch_audio.ensure_audio_cache_dirs` to raise `PermissionError`, then ran 3 claims through the real `execute_claimed_job`:
  ```text
  REPRO2: job.status=failed attempts=3 active_jobs=0 item.transcript_status='queued'
  ```
  The UI would show "Queued" forever.
- **Invariant for the fix:** *Every path that ends a `fetch_audio` or `transcribe_audio` job without a follow-up audio job moves `transcript_status` out of `{queued, downloading, transcribing}`.*
- **Fix:**
  - Call `handle_reaped_audio_dead_letter` (or a shared helper) from the generic handler when `job.job_type == "fetch_audio" and dead_lettered`.
  - On non-final attempts, keep `queued` but set the short error.
  - Extend the `1i-T08` table-driven invariant test with this exit path.

### II-04 — Old audio files at the cache root are never swept, so the disk can grow past the cap

- **Location:** `backend/src/smartrss/audio/cache.py:cleanup_orphan_temp_files` and `evict_audio_cache`, which scan only `.tmp/` and `.work/` and only `present` rows; `backend/src/smartrss/worker/stages/fetch_audio.py:500-529` (Step 2 upsert) and `:599-651` (failure path).
- **Problem:**
  - When an item that already has a `present` asset is downloaded again, the Step 2 upsert sets `cache_status = 'downloading'` but keeps the old `storage_path`, and the old `<item_id>.<ext>` stays on disk. This happens when the feed changes the enclosure URL, which defeats the cache-hit check, or when the cached size doesn't match.
  - If that download then fails, the row ends `absent` or `failed`, and the old file stays.
  - If the new download is a different container (`.mp3` → `.m4a`), Step 4 points `storage_path` at the new file and the old one is left.
  - No rule ever deletes a root-level file that no `present` row references.
  - Design §5.2 rule 7 says "any orphaned file on disk not referenced by a `present` row is swept on the next pass", but that is not implemented.
  - Those bytes are invisible to the LRU cap (which sums `present` rows) and to the System Health `used_bytes`.
- **Found by code reading.**
- **Invariant for the fix:** *Every audio file in the cache root either belongs to exactly one `present` row (and so counts toward the cap) or is removed by the next eviction pass.*
- **Fix:**
  - In `evict_audio_cache`, list root files matching `^[0-9a-f-]{36}\.(mp3|m4a|ogg)$`. Unlink those older than `ORPHAN_TEMP_MAX_AGE_SECONDS` whose name isn't the `storage_path` of a `present` or `downloading` row.
  - In Step 2, when the existing asset was `present`, either unlink its file after commit or set `storage_path = NULL` so the sweep can find it.
  - Add a `1i-T06` case: re-download with a changed enclosure URL that fails → the old file is gone after one pass.

### II-05 — A publisher re-parse during an active local transcription inserts a duplicate version and sets `ready` too early

- **Location:** `backend/src/smartrss/audio/transcript_store.py:165-182` (`persist_parsed_publisher_transcript_under_lock`).
- **Problem:**
  - The "unchanged" no-op requires `item.transcript_status == "ready" and item.transcript_error is None`.
  - Suppose the owner has requested a local transcription of an episode that already has a publisher transcript ("Re-transcribe", `ignore_publisher = true`), so `transcript_status` is `queued`, `downloading` or `transcribing`.
  - Any automatic re-parse in that window (`poll_feed` on an entry update, `extract_content`, or `reprocess-digest`) then fails that check even though the text hash is identical. It flips the current publisher row to `is_current = FALSE`, inserts an identical new publisher row, and sets `transcript_status = 'ready'` while the `fetch_audio` / `transcribe_audio` job is still active.
  - This breaks the §5.6 invariant: the UI shows "ready" and hides progress. It also adds a redundant transcript version and sync event on every re-parse until the job finishes.
- **Found by code reading.** The status condition makes the path direct.
- **Invariant for the fix:** *Publisher persistence never changes `transcript_status` while an audio job is active, and never versions a byte-identical transcript.*
- **Fix:**
  - Treat an identical hash as `unchanged` regardless of status.
  - When a new publisher text arrives while an audio job is active, persist the row but leave the status alone (the job's exit sets it).
  - Add an integration case: queued local job plus `poll_feed` re-parse → no new row, status still `queued`.

### II-06 — The boundary fixtures are synthetic and don't match the recorded production layouts (`T8`)

- **Location:** `backend/tests/fixtures/audio/publisher_transcript_{strong,span,substack}.html` and `backend/tests/fixtures/audio/README.md`; `backend/tests/unit/test_1i_transcriber_and_eval.py:250`.
- **Problem:**
  - Design §9.2 and the requirements §6 exit criterion call for the 3 *observed* Interconnects / Latent Space layouts: `<p><strong>00:00:00 Speaker:</strong>`, the `<span>`-wrapped variant, and Substack `<b>M:SS</b>`.
  - The committed fixtures use other, invented layouts (`<strong>Host (00:00)</strong>`, `<span class="speaker">…</span> (<span class="ts">…</span>)`) with synthetic text, and the README attributes them to "Lenny's Podcast / Podbean" and "Simplecast / Megaphone".
  - The real `<strong><span>HH:MM:SS Name:</span></strong><span> …</span>` layout appears in no test. The plain `<strong>00:00:05 Host:</strong>` form appears only in hand-built edge cases.
  - The only test that reaches the transcriber's VAD-configuration branch uses a body the real server never sends (see `II-01`).
  - The parser does work on the real data (see "What's solid"), so this is a regression-protection gap, not a current bug.
- **Fix:**
  - Add sanitized excerpts of the 3 Interconnects layouts and the Latent Space layout: real markup structure and timestamps, with text trimmed or replaced. Assert segment counts and speakers.
  - Correct the README provenance.
  - Base the 500 tests on the recorded `error_500_no_vad.json` body.

### II-07 — `repeated_segment_loop` fires on a clean real episode

- **Location:** `backend/src/smartrss/domain/audio.py:496-511` (`detect_transcript_quality_flags`).
- **Problem:**
  - The rule flags any run of ≥ 4 identical consecutive segments.
  - On the real 65.5-minute Interconnects episode, two live transcriptions returned 937 segments with one run of four `"Yeah."` backchannels, each 120–480 ms, at 61:35. That flags the whole transcript, and the Transcript tab shows a quality warning banner on a clean episode.
  - The 5 stored X-A3 transcripts (1,085, 531, 2,014, 1,201 and 852 segments) are not flagged; their longest run is 3.
  - This matches the design's threshold, so it is a calibration problem: a real Whisper hallucination loop repeats a whole phrase, not a one-word backchannel.
- **Verified by reproduction** against the pinned `whisper-server`.
- **Fix:**
  - Count a run toward the flag only if the repeated text has ≥ 3 words (or ≥ 15 characters), or require the run to cover ≥ N seconds.
  - Calibrate against the 6 real transcripts above, and add the four-`"Yeah."` case as a negative unit test.

## Nit

### II-08 — Doc drift

- `docs/data-model.md:22` and `:254` still say "Milestone `1i` design approved 2026-12-03", although the other status locations now say implemented / in implementation review. The implementation commit didn't touch `data-model.md` (doc-sync rule: same commit).
- Design §7.1 (the `N-3` paragraph) says "alongside the 400 KiB transcript cap", but §4.5 and `fts.py:39` use `MAX_FTS_TRANSCRIPT_CHARS = 250_000` characters.

### II-09 — The pre-download free-space check ignores a known `Content-Length`

- `fetch_audio.py` Step 3 calls `ensure_free_space_for_download(..., expected_bytes=0)`. Design §5.2 rule 1 says "plus `expected_bytes` if `Content-Length` is known".
- The 16 MiB mid-stream recheck bounds the overshoot, so this only delays the refusal. The fix is to pass the header size (or have `fetch_to_file` call the space check once after the headers arrive).

### II-10 — The eviction pass doesn't re-check starred or active-job state after locking

- `evict_audio_cache` computes `is_starred` and `active_ids` from an unlocked read. It then locks the target rows with `FOR UPDATE OF items` but evicts them without re-reading those flags.
- A star, or a new `fetch_audio` enqueue, that commits between the read and the lock can lose its file. The vanished-file path makes this self-healing (at most one re-download, `ID-08`), but re-filtering on the locked rows is cheap.

---

## Spec conformance and test-matrix mapping

| Design area | Status |
| :--- | :--- |
| §2.1 `fetch_to_file` (SSRF, media gate, identity encoding, caps, sniffing, cleanup) | Conforms; `1i-T02` |
| §2.2 analytics prefix stripping | Conforms; `1i-T03` |
| §2.3 seccomp + rlimits + allow-listed argv + WAV verification | Conforms; verified in the real image (above) |
| §2.4 S2 guard / systemd unit | Conforms; `test_1d_llm_core` S2 guard extended, `1i-T16` ID-11 static test |
| §3 schema, migration `0010`, sync guards, restore drill | Conforms; `1i-T01`, `1i-T11` |
| §4 three-level settings | Conforms; `1i-T09`, `1i-T10` (with `hypothesis` property test) |
| §5.1 publisher parser | Conforms on real data; fixture gap `II-06`; status gap `II-05` |
| §5.2 cache & eviction | Rule 7 orphan sweep missing (`II-04`); `II-09`, `II-10` |
| §5.3 `fetch_audio` | Conforms except the dead-letter hook (`II-03`) |
| §5.4 `TranscriberAdapter` | 500 classification deviates (`II-01`) |
| §5.5 `transcribe_audio` / breaker / poison-trial guard | Guard covers Class 2 only (`II-01`) |
| §5.6 transition table | Leaks: `II-03`, `II-05` |
| §6 grounding, fence, tier lock, Dig Deeper | Conforms; `1i-T12` plus `test_1i_slot_grounding_and_eval_coverage.py` |
| §7 FTS / API / sync / CLI | Conforms; `1i-T13`, `1i-T14`, `1i-T16` |
| §8 client | Conforms (plain-text rendering, `safeExternalHref`, LRU-50, cascade delete); `1i-T17` in `audio_1i.test.tsx`, E2E in `audio_1i.spec.ts` |
| §9.1 critical modules | All 8 added and ≥ 90 % |
| `1i-T18` live | Not runnable / incomplete (`II-02`) |
| `N-1`–`N-3` | All three applied (first item timeout fails, Class-3 removed; io_uring/x32 denied and tested; `raw_summary` FTS cap) |

## Verification performed

- **`make check`** (exit 0):
  - backend: `492 passed, 7 deselected`, total coverage 89.41 %;
  - all 44 critical-module gates `[OK]`, including the 8 new `1i` modules: `audio.py` 93.56, `audio_config.py` 94.84, `audio_transcript.py` 90.84, `audio_ops.py` 91.84, `cache.py` 91.61, `transcriber.py` 96.10, `fetch_audio.py` 90.35, `transcribe_audio.py` 90.79;
  - runner: `32 passed`, 94.87 %;
  - frontend: `106 passed`, with critical and core gates OK.
- **Real worker image** (`docker compose build worker` → `smartrss-backend:local`, run as uid 1000 with `--memory 2g --pids-limit 128`):
  - seccomp probe `{inet_1_1_1_1: BLOCKED(1), inet_bridge_8178: BLOCKED(1), af_inet6: BLOCKED(1), af_unix: ALLOWED, io_uring_setup: BLOCKED(1), x32_socket: BLOCKED(1)}`;
  - real 65.5-minute MP3 decode `ok` in 2.1 s.
- **Live pinned `whisper-server`** (`2747e205`, loopback only, stopped afterwards):
  - `test_1i_live_transcriber.py` as committed: setup `RuntimeError` (`II-02`); the same body without the explicit mark passes;
  - end-to-end probe → decode → transcribe on a 65.5-minute episode: 70.0 s and 75.2 s, 13,099 words, 937 segments, `repeated_segment_loop` flagged (`II-07`).
- **Publisher parser on the 21 exported production podcast items:** 4 of 4 transcripts recovered with all timestamped paragraphs, and 17 of 17 non-transcript items return `None`.
- **Quality-flag detector on the 5 stored X-A3 transcripts:** no flags.
- **Reproductions for `II-01` and `II-03`:** temporary real-PG tests in `backend/tests/integration/`, run in isolation (not during `make check`), then deleted. The working tree is clean apart from the pre-existing untracked `.env.1a-1c`.
- **Found by code reading:** `II-04`, `II-05`, `II-08`–`II-10`.

---

## Resolutions (2026-12-03)

All 10 findings (`II-01`–`II-10`: 1 Major, 6 Minor, 3 Nit) have been addressed on branch `milestone/1i` with revert-proven regression tests, live verification against the pinned `whisper-server` (`2747e205`), and synchronized documentation. Every fixed production line is covered in the `pytest --cov` report (no non-defensive fix lines in `Missing`).

### II-01 (Major) — HTTP 500 & post-upload connection drop classification
- **Changes:**
  - `backend/src/smartrss/audio/transcriber.py`: introduced `TranscriberServerError(TranscriberError)`; mapped generic HTTP `>= 500` (other than `502`/`503`/`504`) and post-upload `httpx.RemoteProtocolError` / `httpx.ReadError` (when follow-up `GET /health` returns `ok`) to `TranscriberServerError`; removed the dead `"vad" in body and "model" in body` heuristic.
  - `backend/src/smartrss/worker/stages/transcribe_audio.py`: updated `mark_transcribe_audio_failed` to call `fail_job` before updating `item.transcript_status` so non-final retries (`permanent=False` and `not dead_lettered`) keep `item.transcript_status = 'queued'` (`ID-03`), while dead-lettering sets `'ready'` if a current transcript exists else `'failed'`.
  - `backend/src/smartrss/worker/llm_slot.py`: added `last_server_error_item_id: uuid.UUID | None = None` on `LLMCircuitBreaker` (cleared on `record_success()`) and handled `TranscriberServerError` in `execute_transcribe_audio_with_breaker`:
    - half-open under `transcriber_config_error` → re-opens `transcriber_config_error` without consuming attempts;
    - half-open (after outage) or same `item_id` repeating → Class 2 (`mark_transcribe_audio_failed(..., permanent=False)` consuming attempts until `failed`, closing the breaker if `half_open`, and clearing `last_server_error_item_id` once exhausted);
    - second *distinct* `item_id` before any success → escalates to `transcriber_config_error` (Class 1, opens breaker, releases without attempt, records outage with configuration hint);
    - first occurrence → records `last_server_error_item_id`, releases without attempt (`run_after_delay_seconds=5`), keeps breaker closed.
- **Tests & revert proof:**
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii01_poison_500_fails_item_and_keeps_breaker_closed`: reproduces the exact recorded `error_500_no_vad.json` 500 loop across retries, verifies item reaches `failed` within `max_attempts`, breaker ends closed, and a healthy second item transcribes. **Revert proof:** reverting the `TranscriberServerError` handler in `llm_slot.py` fails with `assert 5 == 3` (5 inferences, job stuck `queued`, `attempts=0`, breaker open).
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii01_two_distinct_items_500_escalate_to_config_error`: two distinct items returning `error_500_no_vad.json` escalate to `transcriber_config_error` with 0 attempts consumed. **Revert proof:** reverting distinct-item escalation fails with `assert None == 'transcriber_config_error'`.
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii01_post_upload_connection_drop_poison_and_distinct_items`: same poison-vs-distinct-item pair for post-upload `RemoteProtocolError` with `/health == ok`. **Revert proof:** reverting post-upload `RemoteProtocolError` mapping to `TranscriberServerError` in `transcriber.py` fails with `assert True is False` (`breaker.is_open`).
  - `backend/tests/unit/test_1i_transcriber_and_eval.py::test_1i_t07_transcriber_adapter_and_error_classification`: updated to verify recorded `error_500_no_vad.json` and post-upload `RemoteProtocolError` raise `TranscriberServerError`.

### II-02 (Minor) — Live transcriber test & §6 live exit criteria (`1i-T18`)
- **Changes:**
  - Removed `backend/tests/integration/test_1i_live_transcriber.py` (which failed in setup due to conflicting `@pytest.mark.asyncio` under `asyncio_mode = "auto"`).
  - Created `backend/tests/live/test_1i_live_transcriber.py` without `@pytest.mark.asyncio`, containing:
    1. `test_1i_t18_live_whisper_server_health_and_jfk_sample` (health + WAV inference smoke test);
    2. `test_1i_t18_live_nfr_aud_01_and_xa3_wer_contract` (probe → decode → transcribe with `NFR-AUD-01` assertion `<= 5.0 min / 100 audio-min` and X-A3 normalizer + Levenshtein WER check within `<= baseline + 0.02`, configurable via `SMARTRSS_LIVE_AUDIO_CLIP_PATH` and `SMARTRSS_LIVE_REFERENCE_TRANSCRIPT_PATH`);
    3. `test_1i_t18_live_digest_eval_report` (runs `evaluate_digest_transcript_modes` and `format_digest_eval_summary_table` when `SMARTRSS_LIVE_DIGEST_EVAL_DATASET` is provided).
- **Live verification results** (run against pinned `/home/mev/source/whisper.cpp/build-rocm/bin/whisper-server` at `2747e205` with `ggml-large-v3-turbo-q8_0.bin` + `for-tests-silero-v6.2.0-ggml.bin` on `127.0.0.1:18178`, cleanly stopped afterwards):
  - `pytest -m live_llm tests/live/test_1i_live_transcriber.py -v -s`:
    - `test_1i_t18_live_whisper_server_health_and_jfk_sample`: **PASSED** (`wall=0.44s words=22 segments=1 flags=[]`).
    - `test_1i_t18_live_nfr_aud_01_and_xa3_wer_contract` (with `jfk.mp3` + reference transcript): **PASSED** (`audio=0.18m wall=0.50s speed=21.8x min_per_100m=4.59 words=22 segments=1 flags=[]`, `wer=0.0000 <= 0.1440`).
    - `test_1i_t18_live_digest_eval_report`: **SKIPPED** (requires owner-rated `SMARTRSS_LIVE_DIGEST_EVAL_DATASET`).
  - Note: `X-A1` target-395 timing and the owner-rated digest eval dataset remain environment/owner-provided live runs when on target hardware.

### II-03 (Minor) — Unexpected `fetch_audio` exception dead-letter hook (`ID-03`)
- **Changes:**
  - `backend/src/smartrss/worker/stages/fetch_audio.py`: added `handle_fetch_audio_unexpected_error(session_factory, item_id, error, *, dead_lettered: bool)` — on non-final attempts keeps `transcript_status = 'queued'` with a short error; on dead-letter sets `'ready'` if a current transcript exists else `'failed'` and resets any `'downloading'` `AudioAsset` row.
  - `backend/src/smartrss/worker/runner.py`: wired `handle_fetch_audio_unexpected_error` into the generic `except Exception` branch of `execute_claimed_job` for `job.job_type == "fetch_audio"`.
- **Tests & revert proof:**
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii03_unexpected_fetch_audio_exception_clears_transcript_status`: patches `ensure_audio_cache_dirs` to raise `PermissionError` and runs 3 claims through the real `execute_claimed_job`, verifying non-final attempts record the error and keep `queued`, while dead-letter moves `transcript_status` to `'failed'` and resets the asset.
  - **Revert proof:** reverting the `fetch_audio` hook in `runner.py` fails on attempt 1 with `assert 'PermissionError' in (None or '')` (and dead-letter leaves `transcript_status = 'queued'`).

### II-04 (Minor) — Stale re-download file & root-level orphan audio sweep
- **Changes:**
  - `backend/src/smartrss/worker/stages/fetch_audio.py`: in Step 2 upsert, captures any superseded `storage_path`, clears `storage_path = None, bytes = None, sha256 = None`, and unlinks the superseded file via `_unlink_quiet` after commit.
  - `backend/src/smartrss/audio/cache.py`: added `cleanup_orphan_root_audio_files(cache_root, referenced_names, ...)` matching `^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.(mp3|m4a|ogg)$` older than `ORPHAN_TEMP_MAX_AGE_SECONDS` and unreferenced by `present`/`downloading` rows, and wired it as Rule 7 in `evict_audio_cache`.
- **Tests & revert proof:**
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii04_redownload_stale_and_root_orphan_audio_files_swept`: verifies both (a) re-download with changed enclosure URL that fails immediately unlinks the superseded file, and (b) an old unreferenced root `<uuid>.mp3` is swept on eviction while a `present` file and a fresh unreferenced file are preserved.
  - **Revert proof (2 paths):**
    - Path A (Step 2 stale unlink reverted in `fetch_audio.py`): fails with `AssertionError: Superseded file must be unlinked on re-download`.
    - Path B (Rule 7 `cleanup_orphan_root_audio_files` call reverted in `cache.py`): fails with `assert 0 >= 1` (`orphans_removed`).

### II-05 (Minor) — Publisher re-parse during active local transcription
- **Changes:**
  - `backend/src/smartrss/audio/transcript_store.py`: `persist_parsed_publisher_transcript_under_lock` now returns `"unchanged"` whenever the existing current publisher transcript has an identical `text_sha256` regardless of `item.transcript_status`; and when *new* publisher text arrives while a `fetch_audio` or `transcribe_audio` job is `queued`/`running`, it persists the row and rebuilds FTS without overwriting `item.transcript_status`.
- **Tests & revert proof:**
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii05_publisher_reparse_during_active_audio_job_preserves_status_and_no_dup`: tests both identical re-parse (no duplicate version, status stays `'queued'`) and updated publisher text (new version persisted, status stays `'queued'`) while a `fetch_audio` job is active.
  - **Revert proof (2 paths):**
    - Path A (identical-hash status guard reverted): fails with `assert 'persisted' == 'unchanged'`.
    - Path B (active-audio-job status preservation reverted): fails with `assert 'ready' == 'queued'`.

### II-06 (Minor) — Production-layout publisher fixtures & recorded 500 tests
- **Changes:**
  - Replaced `backend/tests/fixtures/audio/publisher_transcript_{strong,span,substack}.html` with sanitized excerpts (`>= 220` words, 6 timestamped segments each) matching the 3 observed production layouts: Interconnects `<p><strong>00:00:00 Nathan Lambert:</strong>`, Interconnects `<p><strong><span>00:00:00 Nathan Lambert:</span></strong><span> …</span></p>`, and Latent Space Substack `<h3>Transcript</h3>` + `<p><b>0:00</b> <strong>Swyx:</strong> …</p>`.
  - Corrected fixture provenance in `backend/tests/fixtures/audio/README.md`.
  - Updated `backend/tests/unit/test_1i_audio_domain_and_ops.py` (with explicit segment count, start timestamps, and speaker assertions across all 3 fixtures plus fallback inline layout) and `backend/tests/integration/test_1i_audio_pipeline.py` to match the sanitized fixtures; replaced the invented `vad_500_msg` body in `backend/tests/unit/test_1i_transcriber_and_eval.py` with the recorded `error_500_no_vad.json` body.

### II-07 (Minor) — `repeated_segment_loop` false positive on short backchannels
- **Changes:**
  - `backend/src/smartrss/domain/audio.py`: `detect_transcript_quality_flags` now counts a consecutive repeat toward `repeated_segment_loop` only for substantive segments (`len(cur.split()) >= 3 or len(cur) >= 15`), so short one-word backchannels like four `"Yeah."` utterances do not trigger the warning while genuine phrase hallucination loops still do.
- **Tests & revert proof:**
  - `backend/tests/unit/test_1i_audio_domain_and_ops.py::test_1i_t09_audio_policy_rejects_auto_and_window_slicing_respects_sponsors`: added the four-`"Yeah."` negative case alongside the substantive 4-repeat positive case.
  - **Revert proof:** reverting the substantive-segment check in `domain/audio.py` fails with `assert 'repeated_segment_loop' not in ['repeated_segment_loop']`.

### II-08 (Nit) — Doc drift
- **Changes:**
  - Updated `docs/data-model.md` (`:22`, `:254`, `:282`) to `Implemented — In Implementation Review 2026-12-03`.
  - Updated `docs/design/1i-podcast-audio-and-transcripts.md` §5.4 (`repeated_segment_loop` substantive-segment threshold, `II-07`) and §7.1 (`MAX_FTS_TRANSCRIPT_CHARS = 250_000` characters instead of "400 KiB").

### II-09 (Nit) — Pre-download free-space check uses known `Content-Length`
- **Changes:**
  - `backend/src/smartrss/security/safe_http.py`: added optional `on_content_length: Callable[[int], Awaitable[None]] | None = None` callback to `fetch_to_file`, invoked right after `Content-Length` is parsed and before opening/streaming any response chunks.
  - `backend/src/smartrss/worker/stages/fetch_audio.py`: wired `_header_space_check` into `fetch_to_file` calling `ensure_free_space_for_download(..., expected_bytes=expected_bytes)`.
- **Tests & revert proof:**
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii09_content_length_header_triggers_free_space_check_before_streaming`: serves an audio response with `Content-Length` exceeding available headroom while asserting `expected_bytes` is passed to the free-space check and the download fails before streaming.
  - **Revert proof:** reverting `on_content_length=_header_space_check` in `fetch_audio.py` fails with `assert 'ok' == 'failed'`.

### II-10 (Nit) — Eviction re-checks `is_starred` and active jobs under `FOR UPDATE`
- **Changes:**
  - `backend/src/smartrss/audio/cache.py`: `evict_audio_cache` locks `(AudioAsset, Item.is_starred)` with `.with_for_update(of=Item)`, reloads `_load_active_audio_job_item_ids(session)` after acquiring the row locks, and skips any newly starred or active-job rows (adjusting reclaimed bytes and reason counters); `evict_audio_cache_for_items` likewise loads active audio jobs after `FOR UPDATE`.
- **Tests & revert proof:**
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii10_evict_audio_cache_rechecks_starred_and_active_job_under_lock`: simulates an item being starred and another getting an active `fetch_audio` job between the unlocked scan and `FOR UPDATE` lock acquisition; verifies neither file is evicted and `expired_evicted == 0`.
  - **Revert proof:** reverting the locked re-check in `cache.py` fails with `assert 2 == 0` (`expired_evicted`).

### Final verification (`make format && make check`)
- Exit code **0**:
  - `ruff check`, `ruff format --check`, `mypy src` (93 source files): all pass.
  - Backend: **500 passed, 9 deselected**, total branch coverage **89.49%**, **44/44 critical modules ≥ 90%** (`audio.py` 93.81%, `audio_config.py` 94.84%, `audio_transcript.py` 91.36%, `audio_ops.py` 91.84%, `cache.py` 90.63%, `transcriber.py` 95.87%, `fetch_audio.py` 90.91%, `transcribe_audio.py` 90.74%, `llm_slot.py` 90.92%, `safe_http.py` 91.36%).
  - Client runner: **32 passed**, **94.87%** (≥ 90%).
  - Frontend: `eslint`, `prettier`, `tsc --noEmit`, **106 passed** (13 test files), all critical (≥ 90%) and core (≥ 80%) coverage gates passed.

---

## Verification pass (2026-12-03)

- **Verifier:** Claude Code (Opus 5.5), fresh session.
- **Scope:** fix commit `50c5225` on `milestone/1i` (24 files, +1,777 / −172).
- **`make check`:** exit **0**. Results:
  - backend: **500 passed, 9 deselected**, **89.49 %**, all critical modules ≥ 90 %;
  - runner: **32 passed**, 94.87 %;
  - frontend: **106 passed**.

  These match the numbers in the resolution exactly. All fixed production lines are covered except counter increments such as `llm_slot.py:1186`.
- **Revert method:** for each fixed path, I copied the file, disabled that path's fix with a minimal edit, and ran the cited test with `-k`. I then restored the file and confirmed with `git diff --quiet` that it was unchanged. The tree was left clean (only the pre-existing untracked `.env.1a-1c`).

### Verdicts

| Finding | Verdict | Evidence |
|---|---|---|
| `II-01` (Major) | ⚠️ partially resolved | 500 handling is fixed and revert-proven on four paths:<br>• `llm_slot.py` Class-2 branch → `test_ii01_poison_500…` fails<br>• distinct-item escalation → `test_ii01_two_distinct…` fails<br>• post-upload drop mapping in `transcriber.py` → `test_ii01_post_upload…` fails<br>• 500 → `TranscriberServerError` mapping → `test_ii01_poison_500…` fails<br><br>A new reproduction with **two distinct poison files** and `/health` always `ok` terminates correctly (both items `failed` after 3 attempts; breaker closed).<br><br>**Gaps:**<br>• the server-crash variant still loops forever → `II-01-F1`<br>• the new non-final `queued` status is untested → `II-01-F2`<br>• the design text is stale → `II-01-F3` |
| `II-02` (Minor) | ✅ resolved | The old test is removed. `tests/live/test_1i_live_transcriber.py` collects and skips cleanly without the event-loop error. Live run against the pinned `whisper-server` (`2747e205`, large-v3-turbo q8_0 + Silero, `127.0.0.1:18178`): `test_1i_t18_live_whisper_server_health_and_jfk_sample` passed (`wall=0.47s words=22`). The `NFR-AUD-01`/WER and digest-eval tests skip unless the owner supplies a clip or dataset. That matches the design: X-A1 on the 395 and the owner-rated eval remain live-only runs. |
| `II-03` (Minor) | ✅ resolved | Reverting the `runner.py` `fetch_audio` hook makes `test_ii03_unexpected_fetch_audio_exception_clears_transcript_status` fail. |
| `II-04` (Minor) | ✅ resolved | Two paths, each revert-proven by `test_ii04_redownload_stale_and_root_orphan_audio_files_swept`:<br>• Step-2 superseded-file unlink in `fetch_audio.py`<br>• Rule-7 root sweep in `cache.py` (reverted to `dry_run=True`)<br><br>The sweep regex matches every `CONTAINER_TO_EXT` extension (`mp3`/`m4a`/`ogg`). The 2 h mtime guard protects a file renamed into the root just before its row is committed. |
| `II-05` (Minor) | ✅ resolved | Two paths, each revert-proven by `test_ii05_publisher_reparse_during_active_audio_job_preserves_status_and_no_dup`:<br>• identical-hash guard<br>• active-audio-job status preservation |
| `II-06` (Minor) | ✅ resolved | The three fixtures now use the recorded production markup (Interconnects `<strong>`, Interconnects `<strong><span>`, and Substack `<h3>Transcript</h3>` + `<b>M:SS</b>`). README provenance is corrected. The unit test asserts segment counts, timestamps and speakers. The invented `vad_500_msg` body is replaced by the recorded `error_500_no_vad.json`. |
| `II-07` (Minor) | ✅ resolved | Reverting the substantive-segment check makes `test_1i_t09_audio_policy_rejects_auto_and_window_slicing_respects_sponsors` fail. |
| `II-08` (Nit) | ✅ resolved | `data-model.md` markers and design §5.4/§7.1 are updated. |
| `II-09` (Nit) | ✅ resolved | Removing `on_content_length=_header_space_check` makes `test_ii09_content_length_header_triggers_free_space_check_before_streaming` fail (`ok` ≠ `failed`). |
| `II-10` (Nit) | ✅ resolved | Disabling the locked re-check in `evict_audio_cache` makes `test_ii10_evict_audio_cache_rechecks_starred_and_active_job_under_lock` fail. The matching reorder in `evict_audio_cache_for_items` (active jobs loaded after `FOR UPDATE`) is correct by reading; it was not revert-tested (Nit, optional). |

**Totals:** 9 ✅, 1 ⚠️, 0 ❌.

### Repo-wide drift checks

- The status headers agree:
  - root `README.md`;
  - `docs/design/README.md`;
  - the design header;
  - the `data-model.md` markers.

  All read `Implemented — In Implementation Review 2026-12-03`.
- There is no duplicate index row.
- No new untracked files besides `.env.1a-1c`, which must not be committed.

### Follow-ups

#### `II-01-F1` (Major) — A poison file that crashes `whisper-server` is still retried forever

- **Where:** `audio/transcriber.py:402-415`.
- **What happens:**
  1. After a post-upload `RemoteProtocolError`/`ReadError`, the adapter re-checks `/health` immediately.
  2. When the server has crashed on the file, systemd needs `RestartSec=5` to bring it back, so that check fails.
  3. The error is therefore classed as `TranscriberUnavailableError` (Class 1): the job is released without an attempt and the breaker opens.
  4. After systemd restarts the server, the daemon probe passes and the breaker goes half-open.
  5. The same item is claimed as the trial and crashes the server again.
- **Original finding:** `II-01` named this path explicitly ("which is what a server crash on one file looks like before systemd restarts it"). The fix's `health == ok` gate excludes exactly that case.
- **Reproduced:** a temporary real-PG test, now deleted. The transport drops the connection after upload and refuses connections until the next daemon probe, which plays the part of the systemd restart. After 6 rounds:
  ```text
  CRASH: inferences=6 job.status=queued attempts=0 item.status='queued' breaker_open=True reason='transcriber_unavailable'
  ```
  This is the same terminal state as the original `II-01` reproduction.
- **Invariant:** a post-upload drop or crash that recurs on the *same item* across a breaker cycle, where `/health` recovers in between, must be attributed to that item (Class 2: attempts consumed, then `failed`). The breaker must not stay open because of it.
- **Possible mechanism** (any equivalent is fine):
  - Record the item on the breaker for every post-upload drop, even when the immediate health check fails.
  - If the half-open trial is that same item and drops again after upload, treat it as Class 2 regardless of the immediate health result, and close the breaker.
- **Regression test:** the reproduction above. Assert:
  - the item reaches `failed` within `max_attempts` trials;
  - the breaker ends closed;
  - a healthy item then transcribes.

#### `II-01-F2` (Minor) — The non-final Class-2 `queued` status is untested

- **Where:** `worker/stages/transcribe_audio.py:194-198`.
- **What changed:** `mark_transcribe_audio_failed` now keeps `transcript_status = 'queued'` on non-final retries. This applies to `permanent=False`, which is new with `II-01` and implements `ID-03`.
- **Test gap:** I changed that line to set `'failed'`, and the **full** suite stayed green (500 passed). The `II-01` tests only assert the final state.
- **Fix:** in `test_ii01_poison_500…`, after the first attempt-consuming trial, assert:
  - `transcript_status == 'queued'`;
  - `job.status == 'queued'`;
  - `attempts == 1`.

#### `II-01-F3` (Nit) — Design §5.4/§5.5 doesn't describe the implemented `TranscriberServerError` classification

The implemented behaviour is:

- the first 500 or post-upload drop releases the job without consuming an attempt;
- a repeat on the same item, or any failure during a half-open trial after an outage, is Class 2;
- a 500 on a second distinct item is `transcriber_config_error`;
- a half-open trial under `transcriber_config_error` re-opens the breaker without consuming an attempt.

The last rule conflicts with the literal §5.5 text: "repeated `500` on the same item" in half-open → Class 2. Update §5.4/§5.5 to state the rules as implemented, together with the `F1` fix.

### Residual risks for the owner

- **X-A1** (the `NFR-AUD-01` timing on the target 395) and the owner-rated digest-eval dataset are still live-only runs, as the design allows.
- `II-01-F1`'s trigger depends on `whisper-server` crashing on a specific input. Inputs are already normalized to 16 kHz mono WAV by our decoder, so a per-file crash is uncommon but plausible (for example, a GPU abort on a very long episode). The owner may accept it as a residual risk instead of requiring the fix. In that case, record the acceptance here.

### Status

`Addressed — verification found follow-ups` (`II-01-F1` Major, `II-01-F2` Minor, `II-01-F3` Nit). Back to Antigravity (`address-review-findings`).

---

## Pass 2 Resolutions (2026-12-03)

All 3 pass-1 follow-ups (`II-01-F1` Major, `II-01-F2` Minor, `II-01-F3` Nit) have been addressed on branch `milestone/1i` with 3 independent revert-proven paths, synchronized design documentation, and full `make format && make check` green. Every fixed non-defensive production line in `transcriber.py` and `llm_slot.py` is covered in `pytest --cov`.

### `II-01-F1` (Major) — Poison file crashing `whisper-server` (post-upload drop + failed immediate `/health`)
- **Changes:**
  - `backend/src/smartrss/audio/transcriber.py`: added keyword-only `post_upload_drop: bool = False` attribute on `TranscriberUnavailableError`; when a post-upload `httpx.RemoteProtocolError` / `httpx.ReadError` occurs and the immediate `check_health(force=True)` does not return `ok` (e.g., `whisper-server` crashed and awaits systemd `RestartSec=5`), raises `TranscriberUnavailableError(..., post_upload_drop=True)`.
  - `backend/src/smartrss/worker/llm_slot.py`: added `last_post_upload_drop_item_id: uuid.UUID | None = None` on `LLMCircuitBreaker` (cleared on `record_success()`, preserved across `record_outage()` / `enter_half_open()`). In `execute_transcribe_audio_with_breaker`, on `TranscriberUnavailableError(post_upload_drop=True)`:
    - First occurrence records `last_post_upload_drop_item_id = job.item_id` and opens `transcriber_unavailable` without consuming an attempt (giving systemd `RestartSec=5` time to restart).
    - If the *same* `item_id` triggers a post-upload drop again after `/health` recovers, attributes it to Class 2 (`mark_transcribe_audio_failed(..., permanent=False)` consuming attempts until `failed`), closes the breaker (`record_success()` + `clear_worker_transcriber_outage`), and clears `last_post_upload_drop_item_id` once `claimed_attempt >= job.max_attempts`.
- **Tests & revert proof:**
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii01_f1_poison_server_crash_with_restart_fails_item_and_closes_breaker`: reproduces the exact server-crash transport (drops connection after upload, refuses connections including immediate `/health` until the next daemon probe simulates systemd `RestartSec=5` recovery); asserts 4 inferences total (1 initial outage + 3 attempt-consuming Class-2 crashes), `job.status == "failed"`, `attempts == 3`, `item.transcript_status == "failed"`, breaker closed (`is_open is False`, `half_open is False`), and a subsequent healthy item transcribes immediately to `"ready"`.
  - `backend/tests/unit/test_1i_transcriber_and_eval.py::test_1i_t07_error_classification_fixtures_timeouts_and_32mib_cap`: asserts `post_upload_drop is True` on `drop_after_upload_down` and `post_upload_drop is False` on `503`.
  - **Revert proof (2 independent paths):**
    - Path A (setting `post_upload_drop=False` in `transcriber.py`): fails `test_ii01_f1_poison_server_crash_with_restart_fails_item_and_closes_breaker` with `assert 10 == 4` (loops all 10 rounds).
    - Path B (disabling `last_post_upload_drop_item_id == job.item_id` in `llm_slot.py`): fails `test_ii01_f1_poison_server_crash_with_restart_fails_item_and_closes_breaker` with `assert 10 == 4` (loops all 10 rounds).

### `II-01-F2` (Minor) — Non-final Class-2 `queued` status tested
- **Changes:**
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii01_poison_500_fails_item_and_keeps_breaker_closed`: after the first attempt-consuming trial (`round_idx == 0`), queries PostgreSQL and asserts `job.status == "queued"`, `job.attempts == 1`, and `item.transcript_status == "queued"`.
- **Revert proof:**
  - Changing `locked_item.transcript_status = "queued"` to `"failed"` in `backend/src/smartrss/worker/stages/transcribe_audio.py:198` fails `test_ii01_poison_500_fails_item_and_keeps_breaker_closed` with `AssertionError: assert (... and 'failed' == 'queued')`.

### `II-01-F3` (Nit) — Design §5.4/§5.5 synchronized
- **Changes:**
  - Updated `docs/design/1i-podcast-audio-and-transcripts.md` §5.4 and §5.5 to document `TranscriberServerError`, `TranscriberUnavailableError(post_upload_drop=True)`, the 4-branch `TranscriberServerError` slot rules (including half-open re-open under `transcriber_config_error`), and the `II-01-F1` same-item post-upload crash recovery rule.

### Pass 2 final verification (`make format && make check`)
- Exit code **0**:
  - `ruff check`, `ruff format --check`, `mypy src` (93 source files): all pass.
  - Backend: **501 passed, 9 deselected**, total branch coverage **89.49%**, **44/44 critical modules ≥ 90%** (`transcriber.py` 95.61%, `llm_slot.py` 90.86%, `transcribe_audio.py` 90.74%, `fetch_audio.py` 90.91%, `cache.py` 90.63%, `audio.py` 93.81%, `audio_config.py` 94.84%, `audio_transcript.py` 91.36%, `audio_ops.py` 91.84%).
  - Client runner: **32 passed**, **94.87%** (≥ 90%).
  - Frontend: `eslint`, `prettier`, `tsc --noEmit`, **106 passed** (13 test files), all critical (≥ 90%) and core (≥ 80%) coverage gates passed.

---

## Verification pass 2 (2026-12-03)

- **Verifier:** Claude Code (Opus 5.5).
- **Scope:** fix commit `67806f0` (7 files, +351 / −13).
- **`make check`:** exit **0**. Results:
  - backend: **501 passed, 9 deselected**, **89.49 %**, all critical modules ≥ 90 % (`transcriber.py` 96 %, `llm_slot.py` 90.86 %);
  - runner: **32 passed**, 94.87 %;
  - frontend: **106 passed**.

  These match the pass-2 resolution. The tree was left clean after every revert check (only the pre-existing untracked `.env.1a-1c`).

### Verdicts

| Follow-up | Verdict | Evidence |
|---|---|---|
| `II-01-F1` (Major) | ⚠️ partially resolved | The **single** crash-poison case is fixed:<br>• Re-running the pass-1 reproduction gives `inferences=4 job=failed attempts=3 item='failed' breaker_open=False`.<br>• Reverting either path makes `test_ii01_f1_poison_server_crash_with_restart_fails_item_and_closes_breaker` fail: path A (`post_upload_drop=False` in `transcriber.py`) and path B (the same-item check in `llm_slot.py`).<br><br>**Gap:** the breaker remembers only the *last* crashing item, so two crash-poison items alternate forever → `II-01-F4`. |
| `II-01-F2` (Minor) | ✅ resolved | Changing `locked_item.transcript_status = "queued"` to `"failed"` now makes `test_ii01_poison_500_fails_item_and_keeps_breaker_closed` fail. |
| `II-01-F3` (Nit) | ✅ resolved | §5.4/§5.5 now state the four `TranscriberServerError` rules, including the half-open rule under `transcriber_config_error`, and the post-upload crash rule. |

The two-distinct-500-poison-file reproduction from pass 1 still terminates correctly (both items `failed`, breaker closed).

### Follow-ups

#### `II-01-F4` (Minor) — Two crash-poison items alternate as half-open trials and never use an attempt

- **Where:** `worker/llm_slot.py:1124-1154`.
- **Cause:** `last_post_upload_drop_item_id` holds only one item ID.
- **What happens:**
  1. Item A crashes the server. The breaker records A, opens, and releases the job with backoff.
  2. The next half-open trial claims B, whose `run_after` is earlier. B crashes the server; the breaker records B, overwriting A.
  3. The next trial claims A. Since A ≠ B, it is a "first occurrence" again, and so on.
- **Reproduced:** a temporary real-PG test, now deleted. Its clock advances by shifting every queued `run_after` back by 1 h, which preserves the real claim order. Result:
  ```text
  ORDER: ['72ca', 'ccce', '72ca', 'ccce', … ×12]
  TWO-CRASH: inferences=12 item=72ca job=queued attempts=0 item.status='queued' breaker_open=True reason='transcriber_unavailable'
  TWO-CRASH: inferences=12 item=ccce job=queued attempts=0 item.status='queued' breaker_open=True reason='transcriber_unavailable'
  ```
- **Impact:**
  - Healthy items queued meanwhile still get through, because their earlier `run_after` makes them the trial.
  - But each success clears the memory, so the two poison files keep crashing `whisper-server`, wasting GPU time, and System Health shows a transcriber outage indefinitely.
  - The trigger needs two crash-inducing episodes queued at the same time, so this is Minor.
- **Invariant:** each item whose upload is followed by a crash must reach `failed` within a bounded number of its *own* trials, no matter how other items' trials interleave with it.
- **Possible mechanism:**
  - Option 1: keep a bounded set of item IDs that have crashed the server since the last success, instead of a single slot.
  - Option 2: persist a per-job "post-upload drop seen" marker, for example in the job payload or error column, so the rule also survives a worker restart.
- **Regression test:** the reproduction above. Assert that both items reach `failed` within `2 × max_attempts + 2` trials and that the breaker ends closed.

### Residual risks for the owner

- These are unchanged from pass 1:
  - X-A1 (the `NFR-AUD-01` timing on the 395) remains a live-only run;
  - so does the owner-rated digest-eval dataset.
- `II-01-F4` needs two crash-inducing episodes queued at the same time, and inputs are already normalized to 16 kHz mono WAV before upload. The owner may accept it as a residual risk instead of requiring the fix. In that case, record the acceptance here; the review can then be set to `Verified`.

### Status

`Addressed — verification found follow-ups` (pass 2: `II-01-F2` and `II-01-F3` resolved; `II-01-F1` resolved for a single item, with follow-up `II-01-F4` (Minor)). Back to Antigravity, unless the owner accepts `II-01-F4` as a residual risk.

---

## Pass 3 Resolutions (2026-12-03)

Pass-2 follow-up `II-01-F4` (Minor) has been addressed on branch `milestone/1i` with 3 independent revert-proven paths, synchronized design documentation, and full `make format && make check` green. Every fixed non-defensive production line in `queue.py` and `llm_slot.py` is covered in `pytest --cov`.

### `II-01-F4` (Minor) — Per-job durable `post_upload_drop_seen` marker handles interleaved crash-poison items
- **Changes:**
  - `backend/src/smartrss/jobs/queue.py`: added optional `payload_merge: dict[str, Any] | None = None` to `release_job_without_attempt`, atomically merging JSONB keys into `Job.payload` under the existing lease fence.
  - `backend/src/smartrss/worker/llm_slot.py`: replaced the single-item process-local `LLMCircuitBreaker.last_post_upload_drop_item_id` slot with a durable per-job `job.payload["post_upload_drop_seen"] = True` marker persisted via `release_job_without_attempt(..., payload_merge={"post_upload_drop_seen": True})` on the first post-upload crash. Because the marker is stored per job in PostgreSQL, alternating crash-poison items, interleaved healthy successes (`record_success()`), and worker restarts can never erase it; each crashing job is guaranteed to reach `failed` within `max_attempts + 1` inferences and close the breaker.
  - `docs/design/1i-podcast-audio-and-transcripts.md`: updated §5.5 to document the durable `jobs.payload["post_upload_drop_seen"]` mechanism (`II-01-F4`).
- **Tests & revert proof:**
  - `backend/tests/integration/test_1i_review_regressions.py::test_ii01_f4_two_alternating_crash_poison_items_both_fail_and_close_breaker`: seeds two crash-poison items A and B (`max_attempts = 3`) plus an interleaved healthy item C, advances time uniformly (`Job.run_after - 1 h`) to preserve real claim ordering so A and B genuinely alternate, and asserts both A and B reach `failed` (`attempts == 3`, `transcript_status == "failed"`) within `<= 2 * max_attempts + 2` poison inferences, C reaches `"ready"`, and the breaker ends closed.
  - **Revert proof (3 independent paths):**
    - Path A (disabling `if payload_merge:` in `queue.py`): fails `test_ii01_f4_two_alternating_crash_poison_items_both_fail_and_close_breaker` with `assert 24 <= ((2 * 3) + 2)`.
    - Path B (disabling `bool((job.payload or {}).get("post_upload_drop_seen"))` in `llm_slot.py`): fails both `test_ii01_f1_poison_server_crash_with_restart_fails_item_and_closes_breaker` (`assert 10 == 4`) and `test_ii01_f4_two_alternating_crash_poison_items_both_fail_and_close_breaker` (`assert 24 <= ((2 * 3) + 2)`).
    - Path C (passing `payload_merge=None` in `llm_slot.py`): fails `test_ii01_f4_two_alternating_crash_poison_items_both_fail_and_close_breaker` with `assert 24 <= ((2 * 3) + 2)`.

### Pass 3 final verification (`make format && make check`)
- Exit code **0**:
  - `ruff check`, `ruff format --check`, `mypy src` (93 source files): all pass.
  - Backend: **502 passed, 9 deselected**, total branch coverage **89.48%**, **44/44 critical modules ≥ 90%** (`queue.py` 93.77%, `llm_slot.py` 90.69%, `transcriber.py` 95.61%, `transcribe_audio.py` 90.74%, `fetch_audio.py` 90.91%, `cache.py` 90.63%, `audio.py` 93.81%, `audio_config.py` 94.84%, `audio_transcript.py` 91.36%, `audio_ops.py` 91.84%).
  - Client runner: **32 passed**, **94.87%** (≥ 90%).
  - Frontend: `eslint`, `prettier`, `tsc --noEmit`, **106 passed** (13 test files), all critical (≥ 90%) and core (≥ 80%) coverage gates passed.

---

## Verification pass 3 (2026-12-03)

- **Verifier:** Claude Code (Opus 5.5).
- **Scope:** fix commit `08b190a` (6 files, +280 / −38).
- **`make check`:** exit **0**. Results:
  - backend: **502 passed, 9 deselected**, **89.50 %**, all critical modules ≥ 90 % (`queue.py` 93.77 %);
  - runner: **32 passed**, 94.87 %;
  - frontend: **106 passed**.

  These match the pass-3 resolution; the 0.02-point coverage difference is normal run-to-run variation. The tree was left clean after every revert check (only the pre-existing untracked `.env.1a-1c`).

### Verdicts

| Follow-up | Verdict | Evidence |
|---|---|---|
| `II-01-F4` (Minor), which also closes `II-01-F1` | ✅ resolved | **Mechanism:** the crash marker is now durable, per job, in `jobs.payload.post_upload_drop_seen`, written by `release_job_without_attempt(payload_merge=…)` under the existing lease fence. It doesn't depend on in-memory breaker state.<br><br>**Scope of the marker:** `enqueue_job` dedupes only against `queued`/`running` rows, so a later user re-request creates a fresh job without the marker, and the marker cannot leak across requests. `transcribe_audio` reads its payload with `.get()`, so the extra key is harmless.<br><br>**My pass-2 reproduction**, unchanged: `ORDER` alternates A/B for 8 rounds, after which both jobs are `failed` with `attempts=3`, both items `failed`, and the breaker closed. The pass-1 single-crash and two-distinct-500 reproductions also still terminate correctly.<br><br>**Revert proof:** each path, reverted alone, makes its test fail:<br>• `queue.py` `if payload_merge:` → `test_ii01_f4_two_alternating_crash_poison_items_both_fail_and_close_breaker` fails<br>• the `llm_slot.py` marker check → `test_ii01_f1_poison_server_crash_with_restart_fails_item_and_closes_breaker` fails<br>• `payload_merge=None` at the call site → `test_ii01_f4…` fails<br><br>**Docs:** design §5.5 documents the marker. |

### Final tally

All ten findings (`II-01`–`II-10`) and the four follow-ups (`II-01-F1`–`F4`) are resolved and revert-proven. There are 0 ⚠️ and 0 ❌.

### Residual risks for owner acceptance (unchanged)

- **X-A1** (the `NFR-AUD-01` timing on the target 395) and the owner-rated digest-eval dataset remain live-only runs. The automated live test `tests/live/test_1i_live_transcriber.py` supports both when given a clip, a reference transcript, or the dataset. The 495 dev box meets `NFR-AUD-01` (1.78–1.91 min per 100 audio-min).
- A post-upload drop caused by an unrelated server restart costs that job one attempt the next time it drops. This is bounded and acceptable.

### Status

`Verified (2026-12-03)`. The project owner approved the `1i` implementation on 2026-12-03 (**Implementation Approved**).
