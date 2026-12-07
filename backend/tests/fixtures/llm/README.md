# LLM Contract Fixtures (`1d-T05`)

- **Ollama (`0.40.18`, `qwen3.5:35b-a3b-q8_0-ctx256k`, recorded verbatim on AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S)**:
  - `ollama_tags.json` — `GET /api/tags`
  - `ollama_chat_cold.json` — `POST /api/chat` (first call, `think: false`, JSON schema `format`, `keep_alive: "5m"`)
  - `ollama_chat_warm.json` — `POST /api/chat` (immediate back-to-back call with identical prompt showing KV-cache speedup while `prompt_eval_count` still reports full token count)
- **llama.cpp (`mev_ryzen495` @ `0efa4e5fd`, ROCm `build-rocm/bin/llama-server`, recorded verbatim on AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S)**:
  - **Command line:**
    ```bash
    /home/mev/source/llama.cpp/build-rocm/bin/llama-server \
      -m /models/ollama/blobs/sha256-3808866c016ab02b4adb26b873f7008a2cdd2c0704a39704050119ab0631db46 \
      --host 127.0.0.1 --port 8081 -c 8192 -np 1 -ngl 99
    ```
  - `llamacpp_health.json` — `GET /health`
  - `llamacpp_models.json` — `GET /v1/models` (GGUF path `id`, `aliases`, `meta.n_ctx=8192`)
  - `llamacpp_props.json` — `GET /props` (`default_generation_settings.n_ctx=8192`, `total_slots=1`)
  - `llamacpp_chat_cold.json` — `POST /v1/chat/completions` (`cache_n=0`, `prompt_n=664`, `prompt_ms=735.143`, `predicted_n=233`)
  - `llamacpp_chat_warm.json` — `POST /v1/chat/completions` (`cache_n=660`, `prompt_n=4`, `prompt_ms=49.848`, `usage.prompt_tokens=664`, confirming `W-07-F1`)

## Embedding Contract Fixtures (`1e-T03`, `T8`)

- **Ollama (`0.40.18`, `nomic-embed-text:latest`, recorded verbatim on AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S)**:
  - `ollama_embed_batch.json` — `POST /api/embed` (2-item batch with `nomic_clustering_v1` `"clustering: "` prefix, `truncate: true`, `keep_alive: "5m"`, 768-dim)
  - `ollama_embed_unload.json` — `POST /api/embed` (`input: ""`, `keep_alive: 0` pause unload)
- **llama.cpp (`mev_ryzen495` @ `0efa4e5fd`, ROCm `build-rocm/bin/llama-server --embedding`, recorded verbatim on AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S)**:
  - **Command line:**
    ```bash
    /home/mev/source/llama.cpp/build-rocm/bin/llama-server \
      -m /models/ollama/blobs/sha256-970aa74c0a90ef7482477cf803618e776e173c007bf957f635f1015bfcfef0e6 \
      -a nomic-embed-text:latest --embedding --pooling mean \
      --host 127.0.0.1 --port 18091 -c 2048 -np 1
    ```
  - `llamacpp_embeddings_batch.json` — `POST /v1/embeddings` (2-item batch, OpenAI-compatible `data[].index` + `usage.prompt_tokens`, 768-dim)
  - `llamacpp_embeddings_input_too_large_500.json` — `POST /v1/embeddings` HTTP `500` returned by default-batch (`512`) `llama-server` on an oversized Japanese input (`"input (1815 tokens) is too large to process. increase the physical batch size (current batch size: 512)"`, `X-01`)

## Model Catalog & Discovery Fixtures (`1k-T02`, `1k-T04`, `T8`)

- **Ollama (`0.40.21`, recorded verbatim on `loveland` — AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S, 2026-12-06)**:
  - `ollama_tags_live.json` — `GET /api/tags` (82 tags including catalog chat models, `-ctx*k` Modelfile variants with `details.parent_model`, `nomic-embed-text:latest` & `qwen3-embedding:8b-q8_0` with `capabilities: ["embedding"]`, and unvetted local variant `gemma4:asst`).
  - `ollama_show_unvetted.json` — `POST /api/show` for unvetted `gemma4:asst` (55 `model_info` GGUF metadata keys retained; huge tokenizer vocab arrays omitted for repo size while preserving all attention & context fields).
- **llama.cpp discovery**: reuses recorded verbatim `llamacpp_models.json` (`GET /v1/models`, GGUF path `id`, `aliases`, `meta.n_ctx=8192`) and `llamacpp_props.json` (`GET /props`, `default_generation_settings.n_ctx=8192`).
- **`2604_sample/`** — real 4-model slice from `~/source/2604/{model_meta.json,model_tiers.tsv}` (`qwen3.5:35b-a3b-q8_0`, `qwen3.6:35b`, `qwen3.5:9b`, `llama3.2:3b`) used by `1k-T02` to test `scripts/sync_model_catalog.py` (happy path + mutated error cases).

## Model Evaluation Fixtures (`1l-T03`, `1l-T11`, `T8`)

- **Ollama (`0.40.21`, recorded verbatim on `loveland` — AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S, 2026-12-06)**:
  - `ollama_ps.json` — verbatim `GET /api/ps` response while `qwen3.5:35b-a3b-q8_0` (`size_vram` 34.35 GiB) is loaded in VRAM.
  - `ollama_judge_pair.json` — verbatim `POST /api/chat` structured `JudgePairwiseOutput` response from `qwen3.5:122b` (`think: false`, `num_ctx: 8192`, `temperature: 0`).
- **Opt-in `eval-hhem` CPU container (`smartrss-eval-hhem:local`, `vectara/hallucination_evaluation_model@de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8` / `google/flan-t5-base@7bcac572ce56db69c1ea7c8af255c5d7c9672fc2`, `local_files_only=True`, `trust_remote_code=False`, `read_only: true`, `mem_limit: 2g`, measured 765.6 MiB RSS on `loveland`, 2026-12-06)**:
  - `hhem_health.json` — verbatim `GET /health` response.
  - `hhem_score.json` — verbatim `POST /score` response on a 2-pair sample (grounded PostgreSQL 17 summary `0.946764`, hallucinated GraphQL/dropped-Linux summary `0.006084`).
