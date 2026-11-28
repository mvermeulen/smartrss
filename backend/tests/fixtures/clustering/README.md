# Clustering Calibration Fixtures (`1e-T16`, `J-06`, `J-06-F1`)

- **`calibration_pairs.json`** — 60 original hand-written RSS article pairs (`20` `same_story`, `20` `same_topic_diff`, `20` `unrelated`) using synthetic text only (zero third-party scraped content).
- **`calibration_results_ollama_495.json`** — Verbatim per-pair cosine similarities, distribution quantiles (`min` / `p10` / `p50` / `p90` / `max`), warm single-item latencies, and calibrated threshold confusion counts recorded against local **Ollama `0.40.18`** on **AMD Ryzen AI Max+ PRO 495 w/ Radeon 8065S (Strix Halo, Linux)** *(provisional pending re-run on target Ryzen AI Max+ 395, see [`docs/development-process.md`](../../../docs/development-process.md#21-test-layers--infrastructure))*:
  - `nomic-embed-text:latest` (`768d`):
    - `nomic_clustering_v1` (`prefix = "clustering: "`) — **default (`Q-1`)**, calibrated thresholds `(0.81, 0.88)`
    - `plain_v1` (`prefix = ""`) — unprefixed baseline comparison
  - `qwen3-embedding:8b-q8_0` (`4096d`):
    - `qwen3_story_v1` (`prefix = "Instruct: Identify news articles covering the same underlying event, release, or paper\nQuery: "`) — calibrated thresholds `(0.65, 0.78)`
    - `plain_v1` (`prefix = ""`) — unprefixed baseline comparison

`1e-T16` (`pytest -m live_llm`) loads `calibration_pairs.json` directly so the project owner can re-run calibration on the target Ryzen AI Max+ 395 host or compare future embedding models and input templates against these baseline scores.
