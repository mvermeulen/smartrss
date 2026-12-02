# Digest experiments (X-1 to X-4)

These are throwaway experiment scripts for [the digest support investigation](../../docs/investigations/2026-12-02-digest-support.md) (§7 and §10). They are **not product code**. `make check` doesn't lint, type-check or test them, and nothing in `backend/` or `frontend/` imports them.

## Data policy

`data/` and `out/` are git-ignored. They hold exported production rows: newsletter text that is the publishers' copyright, plus your reading data. Only the scripts, `ground_truth.json` (counts only) and the aggregate results copied into the investigation are committed.

## Run (from the repo root)

```bash
experiments/digest/export_data.sh                                    # read-only psql export from the running db container
backend/.venv/bin/python -I experiments/digest/x1_split.py           # deterministic splitting vs hand counts
backend/.venv/bin/python -I experiments/digest/x2_llm.py             # gist + tier per entry (local Ollama, production model)
backend/.venv/bin/python -I experiments/digest/x3_coverage.py        # URL + embedding coverage against your other feeds
backend/.venv/bin/python -I experiments/digest/x4_mockup.py          # static Digest-tab mock: out/x4_mockup.html
```

- **X-1 to X-4:** each step reads the previous step's output from `out/`.
- **X-2 and X-3:** these call Ollama on `localhost:11434`. Run them when the worker queue is idle: the production worker shares the GPU, and its LLM concurrency is 1.
- **X-1 ground truth:** `ground_truth.json` holds hand counts made from the raw HTML structure, with the counting rules written into the file. The one revision (podcast #257) is recorded in the file.
