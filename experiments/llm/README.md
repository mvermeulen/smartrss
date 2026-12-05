# LLM model-selection experiments (X-L0 to X-L4)

These are throwaway experiment scripts for [the model-selection investigation](../../docs/investigations/2026-12-05-llm-model-selection-and-evaluation.md) (§8). They are **not product code**. `make check` doesn't lint, type-check or test them, and nothing in `backend/` or `frontend/` imports them.

`out/` and `data/` are git-ignored, because they contain your reading data and model outputs. Only the aggregate results copied into the investigation are committed.

## X-L0: objective bake-off

This runs **inside the worker container**, so it uses the production prompts, adapter settings and database. It never writes to the database.

It holds `LOCK_LLM_SLOT` for the whole run, so **production enrichment pauses** until it finishes. Calibration examples are off for every model.

```bash
mkdir -p experiments/llm/out
docker compose exec -T worker python - --models qwen3.5:35b-a3b-q8_0-ctx256k,qwen4:35b-a3b --n 50 \
    < experiments/llm/xl0_bakeoff.py > experiments/llm/out/xl0.json 2> experiments/llm/out/xl0.log
backend/.venv/bin/python -I experiments/llm/xl0_summarize.py experiments/llm/out/xl0.json
```
