---
name: re-embed-and-recluster
description: Use when switching SmartRSS to a new local embedding model (LLM_EMBED_MODEL), re-embedding historical items, or recomputing story clusters cleanly without losing existing enrichments or user split exclusions.
---

# Re-Embed & Re-Cluster Model Switch Runbook

SmartRSS stores embeddings in the versioned `item_embeddings` table keyed by `(item_id, model_name)` so you can switch embedding models safely without deleting historical vectors, overwriting existing LLM enrichments (`J-07`), or undoing user `cluster_exclusions`.

## Prerequisites
- Ensure the new embedding model is installed on the host runtime:
  - **Ollama**: `ollama pull <new-model>` (for example, `ollama pull nomic-embed-text` or `ollama pull qwen3-embedding:8b-q8_0`)
  - **llama.cpp**: start `llama-server --embedding --pooling mean -b 2048 -ub 2048 -m <model.gguf> --port 8082 -a <new-model>` and set `LLM_EMBED_RUNTIME=llamacpp` and `LLM_EMBED_BASE_URL=http://host.docker.internal:8082` in `.env`.
- Calibrate or verify thresholds for the target model before cutting over (`nomic-embed-text:latest` uses `(0.81, 0.88)` with `clustering: ` prefix; `qwen3-embedding:8b-q8_0` uses `(0.65, 0.78)` with `qwen3_story_v1`; custom models default to `(0.76, 0.86)` and can be overridden in `app_settings.cluster_model_thresholds`).

## Procedure

1. **Verify target model health (before changing `.env`):**
   ```bash
   docker compose exec api smartrss llm health --json
   ```
   Confirm `embedding.status == "ok"` (or run step 2 first if changing `LLM_EMBED_MODEL` in `.env`).

2. **Update `.env` and restart `api` + `worker`:**
   - Set `LLM_EMBED_MODEL=<new-model>` (and `LLM_EMBED_RUNTIME` / `LLM_EMBED_BASE_URL` if switching runtimes).
   - Restart services:
     ```bash
     docker compose up -d --wait api worker
     docker compose exec api smartrss llm health
     ```
   Confirm the new model reports `status=ok` and expected `dimensions`.

3. **Backfill embeddings for the new model (batch-safe under `LOCK_LLM_SLOT`):**
   ```bash
   # Default: last 30 days (safe incremental cutover)
   docker compose exec api smartrss cluster re-embed --model <new-model> --since-days 30

   # Optional: also enqueue priority-90 re-clustering (respects cluster_exclusions, preserves enrichments)
   docker compose exec api smartrss cluster re-embed --model <new-model> --since-days 30 --recluster

   # Or re-embed the entire archive:
   docker compose exec api smartrss cluster re-embed --model <new-model> --all --recluster
   ```
   - `smartrss cluster re-embed` acquires `LOCK_LLM_SLOT` per batch (`--wait-slot-seconds 30`) so it never collides with running chat enrichment.
   - If a large batch exceeds response/context limits, it automatically halves batch size down to `1` (`J-12`).
   - Already-fresh `(item_id, model_name)` rows with matching `input_hash` and `input_kind` are skipped idempotently.

4. **Monitor progress & verify cluster quality:**
   - Check queue depth and `cluster_item` latency in the System Health view (`GET /api/v1/system/health` & `/api/v1/system/metrics`).
   - If you also updated `cluster_model_thresholds` via Settings or CLI:
     ```bash
     docker compose exec api smartrss settings get
     ```
   - To drain any degraded `semantic_pending_reason` items immediately in cron mode:
     ```bash
     docker compose exec api smartrss worker run-once --stage cluster
     ```

5. **Optional cleanup of deprecated model vectors:**
   - Old `(item_id, old_model_name)` rows in `item_embeddings` are harmless and ignored by runtime queries (`WHERE model_name = :active_model`). Only prune them manually after verifying cluster quality on the new model.
