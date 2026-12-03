# Milestone 1i Audio & Whisper-Server Recorded Fixtures

This directory contains verbatim HTTP responses captured from the host-native
`whisper.cpp` `whisper-server` binary plus synthetic publisher-transcript HTML
fixtures used by unit and integration tests (`1i-T05`, `1i-T07`).

## Provenance of `whisper-server` Fixtures

- **Upstream commit:** `2747e2056fe984892694a1cf5e265c2a57cca4b4` (`/home/mev/source/whisper.cpp`)
- **Binary:** `/home/mev/source/whisper.cpp/build-rocm/bin/whisper-server`
  - SHA-256: `e9796ee9edb71cd48e83c95ac7c7ab06dcf12ac860b953c7387a9023b8e710ab`
- **Acoustic model:** `ggml-large-v3-turbo-q8_0.bin`
  - SHA-256: `317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1`
- **Silero VAD model:** `for-tests-silero-v6.2.0-ggml.bin`
  - SHA-256: `2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987`
- **Sample WAV input:** `/home/mev/source/whisper.cpp/samples/jfk.wav` (11.0 s, 16 kHz mono PCM)
  - SHA-256: `59dfb9a4acb36fe2a2affc14bacbee2920ff435cb13cc314a08c13f66ba7860e`

## Files

- `health_ok.json`: Verbatim `200 OK` body from `GET /health` with `--vad --vad-model`.
- `inference_verbose_json.json`: Verbatim `200 OK` body from `POST /inference` with
  `response_format=verbose_json`, `temperature=0.0`, `temperature_inc=0.2`,
  `language=en`, `vad=true`, `token_timestamps=false`, `no_language_probabilities=true`.
- `error_400.json`: Verbatim `400 Bad Request` plain-text body (`Invalid request`)
  when uploading non-WAV bytes without `--convert`.
- `error_500_no_vad.json`: Verbatim `500 Internal Server Error` body when
  `whisper-server` is started without `--vad-model` and receives `vad=true`.
- `health_loading_503.json`: Synthetic `503 Service Unavailable` model-loading
  response matching `whisper-server` startup state.
- `publisher_transcript_strong.html`: Synthetic `<h2>Transcript</h2>` + `<p><strong>Speaker (MM:SS)</strong></p>` layout (Lenny's Podcast / Podbean style).
- `publisher_transcript_span.html`: Synthetic `<h2>Full Transcript</h2>` + `<p><span>Speaker</span> (<span>HH:MM:SS</span>)</p>` layout (Simplecast / Megaphone style).
- `publisher_transcript_substack.html`: Synthetic `<h3>Transcript</h3>` + `<b>M:SS</b>` layout (Substack style).
