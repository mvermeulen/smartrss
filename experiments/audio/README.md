# Audio experiments (X-A2 to X-A6)

These are throwaway experiment scripts for [the audio and podcast investigation](../../docs/investigations/2026-12-03-audio-podcast-support.md) (§10 and §12). They are **not product code**. `make check` doesn't lint, type-check or test them, and nothing in `backend/` or `frontend/` imports them.

## Data policy

`data/` and `out/` are git-ignored. They hold:
- downloaded episode audio (about 1.3 GB);
- transcripts and exported show notes, which are the publishers' copyright;
- your reading data;
- downloaded model weights.

Only the scripts and the aggregate results copied into the investigation are committed.

## Requirements

- **`whisper.cpp` builds** under `WHISPER_DIR` (default `/home/mev/source/whisper.cpp`), with `build-rocm/bin/whisper-cli` and `parakeet-cli`, and `models/ggml-large-v3-turbo-q8_0.bin`, `ggml-large-v3-turbo.bin` and `ggml-medium.en.bin`.
- **Two model files in `data/models/`**, both from Hugging Face:
  - `ggml-silero-v6.2.0.bin` (`ggml-org/whisper-vad`);
  - `ggml-parakeet-tdt-0.6b-v3-f16.bin` (`ggml-org/parakeet-GGUF`).
- **`ffmpeg` and `ffprobe`**.
- **Ollama on `localhost:11434`** with the production model, for X-A2 and X-A4. Run these when the worker queue is idle: the production worker shares the GPU, and its LLM concurrency is 1.

## Run (from the repo root)

```bash
experiments/audio/export_data.sh                                        # read-only psql export: podcast items + profile
backend/.venv/bin/python -I experiments/audio/xa6_fetch.py              # X-A6: every enclosure through SafeHttpClient -> data/audio/
backend/.venv/bin/python -I experiments/audio/xa3_models.py             # X-A3: ASR configs vs Interconnects publisher transcripts
backend/.venv/bin/python -I experiments/audio/transcribe.py --feed "Last Week in AI" --with-entries
backend/.venv/bin/python -I experiments/audio/transcribe.py --ids <latent space item ids>
backend/.venv/bin/python -I experiments/audio/xa5_drift.py              # X-A5: show-note timestamps vs transcript
backend/.venv/bin/python -I experiments/audio/xa4_gists.py entries      # X-A4 (a): transcript-grounded entry gists
backend/.venv/bin/python -I experiments/audio/xa4_gists.py episodes --ids <ids>   # X-A4 (b): E-a / E-b / E-c summaries
backend/.venv/bin/python -I experiments/audio/xa2_contention.py         # X-A2: whisper + LLM on one GPU
```

**Dependencies between steps:**
- `xa6_fetch.py` downloads the audio that every later step uses.
- `transcribe.py` writes `out/transcripts/`, which X-A5, X-A4 and X-A2 read.

**X-A3 reference:** Interconnects publishes an edited, timestamped transcript in its feed HTML. Each clip is cut at a reference paragraph boundary, so the reference and the clip cover the same speech. "WER, fillers removed" drops "um", "uh", "you know", "I mean", "kind of", "sort of" and immediate word repeats from both sides, because the publisher's edit removes them.
