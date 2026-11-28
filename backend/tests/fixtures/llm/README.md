# LLM Contract Fixtures (`1d-T05`)

- **Ollama (`0.40.18`, `qwen3.5:35b-a3b-q8_0-ctx256k`, recorded verbatim on AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S)**:
  - `ollama_tags.json` — `GET /api/tags`
  - `ollama_chat_cold.json` — `POST /api/chat` (first call, `think: false`, JSON schema `format`, `keep_alive: "5m"`)
  - `ollama_chat_warm.json` — `POST /api/chat` (immediate back-to-back call with identical prompt showing KV-cache speedup while `prompt_eval_count` still reports full token count)
- **llama.cpp (`tools/server` OpenAI-compatible + `/props` contract fixtures)**:
  - `llamacpp_health.json` — `GET /health`
  - `llamacpp_models.json` — `GET /v1/models`
  - `llamacpp_props.json` — `GET /props` (`default_generation_settings.n_ctx`)
  - `llamacpp_chat_cold.json` — `POST /v1/chat/completions` (`cache_n: 0`, full `prompt_n` + `timings`)
  - `llamacpp_chat_warm.json` — `POST /v1/chat/completions` (`cache_n > 0` warm KV-cache reuse, `W-07-F1`)
  *(Note: `llama-server` is not installed on the current test host; these JSON shapes mirror upstream `llama.cpp/tools/server/server.cpp` `/health`, `/v1/models`, `/props`, and `/v1/chat/completions` response structs.)*
