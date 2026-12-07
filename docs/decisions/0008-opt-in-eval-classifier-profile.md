# 0008: Opt-In CPU Evaluation Classifier Container Profile (`eval-hhem`)

- **Status**: Accepted (2026-12-06, by project owner, with the `1l` design approval)
- **Date**: 2026-12-06

## Context

Milestone `1l` (`FR-EVAL-03`) adds automated faithfulness scoring using Vectara's `HHEM-2.1-open` classifier (`vectara/hallucination_evaluation_model`, built on `google/flan-t5-base`) to score generated TL;DRs and takeaways against source article text.

Running `HHEM-2.1-open` requires `torch`, `transformers`, `safetensors`, and `sentencepiece` (several hundred MiB of Python packages plus ~1 GiB of model weights). Adding those dependencies to SmartRSS's production `smartrss-backend:local` image (shared by `api` and `worker` per [ADR 0001](0001-tech-stack-and-container-topology.md)) would bloat production builds, increase attack surface, and violate `FR-EVAL-03`'s requirement that production images and dependencies remain unchanged.

Additionally, Vectara's Hugging Face repository uses a custom `auto_map` class (`modeling_hhem_v2.py`) that normally prompts callers to pass `trust_remote_code=True` and omits `truncation=True` in `predict()`.

## Decision

1. **Opt-in Compose profile (`eval`)**: Add an optional `eval-hhem` service in `docker-compose.yml` strictly under `profiles: ["eval"]`. Standard `make up` / `make setup` never builds or starts it.
2. **Separate build context and lockfile**: Place `eval-hhem` in its own directory (`eval-hhem/` with `Dockerfile`, `pyproject.toml`, and frozen `uv.lock` using the CPU-only PyTorch wheel index). `backend/pyproject.toml` and `backend/Dockerfile` are untouched.
3. **CPU-only, internal-only, resource-bounded**:
   - Runs strictly on CPU (never competes for `LOCK_LLM_SLOT` or GPU memory).
   - Binds only to Docker internal network port `8180` (never published on `0.0.0.0`), accessed by `HhemClient` (`follow_redirects=False`, `trust_env=False`, 1 MiB response cap).
   - Bounded with `mem_limit: 2g`, `pids_limit: 64`, `read_only: true`, `tmpfs: /tmp`, and a rebuildable named volume `hhem_cache` excluded from database backups.
4. **Zero `trust_remote_code` & offline scoring**:
   - Pin exact Hugging Face commit SHAs (`vectara/hallucination_evaluation_model@de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8` and `google/flan-t5-base@7bcac572ce56db69c1ea7c8af255c5d7c9672fc2`).
   - Load `model.safetensors` directly into standard `transformers.T5ForTokenClassification` (`strict=True`, `trust_remote_code=False`) with explicit `truncation=True, max_length=1024`, running with `local_files_only=True` during scoring after an explicit one-time weight download into `hhem_cache`.

## Consequences

- **Easier**: Production `api`/`worker` images stay lean and deterministic; faithfulness scoring never slows or contends with GPU enrichment; zero remote Python execution; reproducible builds (`T5`).
- **Harder**: Operators who want HHEM faithfulness scoring opt in explicitly (`docker compose --profile eval up -d eval-hhem` + one-time weight download) and maintain a second small lockfile (`eval-hhem/uv.lock`).
