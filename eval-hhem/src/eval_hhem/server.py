"""FastAPI HTTP service for CPU-only HHEM-2.1-open faithfulness scoring (ADR 0008)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from eval_hhem.loader import (
    HHEM_FOUNDATION_ID,
    HHEM_FOUNDATION_REVISION,
    HHEM_MODEL_ID,
    HHEM_MODEL_REVISION,
    load_hhem_model,
    score_pairs,
)

MAX_SCORE_PAIRS = 64
MAX_PREMISE_CHARS = 8_192
MAX_HYPOTHESIS_CHARS = 2_048


class ScorePairInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    premise: str = Field(min_length=1, max_length=MAX_PREMISE_CHARS)
    hypothesis: str = Field(min_length=1, max_length=MAX_HYPOTHESIS_CHARS)


class ScoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pairs: list[ScorePairInput] = Field(min_length=1, max_length=MAX_SCORE_PAIRS)


class ScoreResponse(BaseModel):
    scores: list[float]
    model_id: str
    model_revision: str


class HealthResponse(BaseModel):
    status: str
    model_id: str
    model_revision: str
    foundation_id: str
    foundation_revision: str
    device: str


_STATE: dict[str, Any] = {"model": None, "tokenizer": None, "load_error": None}


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    cache_dir = Path(os.environ.get("HHEM_CACHE_DIR", "/var/cache/hhem"))
    allow_download = os.environ.get("HHEM_ALLOW_DOWNLOAD", "0").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    try:
        model, tokenizer = await asyncio.to_thread(
            load_hhem_model,
            cache_dir,
            allow_download=allow_download,
        )
        _STATE["model"] = model
        _STATE["tokenizer"] = tokenizer
        _STATE["load_error"] = None
    except Exception as exc:  # noqa: BLE001
        _STATE["model"] = None
        _STATE["tokenizer"] = None
        _STATE["load_error"] = str(exc)[:300]
    yield
    _STATE["model"] = None
    _STATE["tokenizer"] = None


app = FastAPI(
    title="SmartRSS Eval HHEM Service",
    version="0.1.0",
    lifespan=_lifespan,
)


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    if _STATE["model"] is None or _STATE["tokenizer"] is None:
        detail = _STATE["load_error"] or (
            "HHEM weights not loaded in HHEM_CACHE_DIR. Run `python -m eval_hhem.download` "
            "or start with HHEM_ALLOW_DOWNLOAD=1 once to populate hhem_cache."
        )
        raise HTTPException(status_code=503, detail=detail)
    return HealthResponse(
        status="ok",
        model_id=HHEM_MODEL_ID,
        model_revision=HHEM_MODEL_REVISION,
        foundation_id=HHEM_FOUNDATION_ID,
        foundation_revision=HHEM_FOUNDATION_REVISION,
        device="cpu",
    )


@app.post("/score", response_model=ScoreResponse)
async def score(req: ScoreRequest) -> ScoreResponse:
    model = _STATE["model"]
    tokenizer = _STATE["tokenizer"]
    if model is None or tokenizer is None:
        raise HTTPException(status_code=503, detail="HHEM model not loaded")
    pair_tuples = [(p.premise, p.hypothesis) for p in req.pairs]
    scores = await asyncio.to_thread(score_pairs, model, tokenizer, pair_tuples)
    return ScoreResponse(
        scores=scores,
        model_id=HHEM_MODEL_ID,
        model_revision=HHEM_MODEL_REVISION,
    )
