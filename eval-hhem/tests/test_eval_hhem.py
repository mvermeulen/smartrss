"""Unit tests for the opt-in eval-hhem classifier service (EV-10, ADR 0008)."""

from __future__ import annotations

import importlib.util
from typing import Any

import httpx
import pytest
from eval_hhem.loader import (
    HHEM_FOUNDATION_ID,
    HHEM_FOUNDATION_REVISION,
    HHEM_MODEL_ID,
    HHEM_MODEL_REVISION,
    remap_hhem_state_dict,
)
from eval_hhem.server import (
    _STATE,
    MAX_HYPOTHESIS_CHARS,
    MAX_PREMISE_CHARS,
    MAX_SCORE_PAIRS,
    app,
)


def test_ev10_remap_hhem_state_dict_strips_prefix_and_populates_tied_weights() -> None:
    """EV-10: remap_hhem_state_dict strips leading 't5.' and populates omitted tied embedding."""
    shared_tensor = object()
    cls_weight = object()
    remapped = remap_hhem_state_dict(
        {
            "t5.transformer.shared.weight": shared_tensor,
            "t5.classifier.weight": cls_weight,
            "already_clean.bias": 1,
        }
    )
    assert remapped["transformer.shared.weight"] is shared_tensor
    assert remapped["transformer.encoder.embed_tokens.weight"] is shared_tensor
    assert remapped["classifier.weight"] is cls_weight
    assert remapped["already_clean.bias"] == 1

    # Reverse tie direction (embed_tokens present, shared omitted)
    embed_tensor = object()
    rev = remap_hhem_state_dict({"t5.transformer.encoder.embed_tokens.weight": embed_tensor})
    assert rev["transformer.shared.weight"] is embed_tensor
    assert rev["transformer.encoder.embed_tokens.weight"] is embed_tensor


@pytest.mark.asyncio
async def test_ev10_server_health_503_and_score_validation_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EV-10: /health & /score return 503 when unloaded and enforce pair/char caps when loaded."""
    monkeypatch.setitem(_STATE, "model", None)
    monkeypatch.setitem(_STATE, "tokenizer", None)
    monkeypatch.setitem(_STATE, "load_error", "missing cache")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_unhealthy = await client.get("/health")
        assert r_unhealthy.status_code == 503
        assert "missing cache" in r_unhealthy.json()["detail"]

        r_score_503 = await client.post(
            "/score", json={"pairs": [{"premise": "p", "hypothesis": "h"}]}
        )
        assert r_score_503.status_code == 503

        # Simulate loaded model + fake scorer to validate caps and response envelope
        monkeypatch.setitem(_STATE, "model", object())
        monkeypatch.setitem(_STATE, "tokenizer", object())
        monkeypatch.setitem(_STATE, "load_error", None)
        monkeypatch.setattr(
            "eval_hhem.server.score_pairs",
            lambda _m, _t, pairs: [0.875 for _ in pairs],
        )

        r_ok = await client.get("/health")
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "ok"
        assert body["model_id"] == HHEM_MODEL_ID
        assert body["model_revision"] == HHEM_MODEL_REVISION
        assert body["foundation_id"] == HHEM_FOUNDATION_ID
        assert body["foundation_revision"] == HHEM_FOUNDATION_REVISION
        assert body["device"] == "cpu"

        # Empty pairs rejected (422)
        assert (await client.post("/score", json={"pairs": []})).status_code == 422

        # > MAX_SCORE_PAIRS (64) rejected (422)
        too_many = [{"premise": "p", "hypothesis": "h"} for _ in range(MAX_SCORE_PAIRS + 1)]
        assert (await client.post("/score", json={"pairs": too_many})).status_code == 422

        # Oversized premise / hypothesis rejected (422)
        assert (
            await client.post(
                "/score",
                json={"pairs": [{"premise": "p" * (MAX_PREMISE_CHARS + 1), "hypothesis": "h"}]},
            )
        ).status_code == 422
        assert (
            await client.post(
                "/score",
                json={"pairs": [{"premise": "p", "hypothesis": "h" * (MAX_HYPOTHESIS_CHARS + 1)}]},
            )
        ).status_code == 422

        # Unknown extra field rejected (extra='forbid')
        assert (
            await client.post(
                "/score",
                json={"pairs": [{"premise": "p", "hypothesis": "h"}], "extra": 1},
            )
        ).status_code == 422

        # Valid score request succeeds with pinned model metadata
        r_valid = await client.post(
            "/score", json={"pairs": [{"premise": "PostgreSQL 17", "hypothesis": "PG 17"}]}
        )
        assert r_valid.status_code == 200
        sb = r_valid.json()
        assert sb["scores"] == [0.875]
        assert sb["model_id"] == HHEM_MODEL_ID
        assert sb["model_revision"] == HHEM_MODEL_REVISION


def test_ev10_tiny_t5_strict_load_when_torch_available() -> None:
    """When torch+transformers are installed (eval-hhem image), verify strict=True T5 load."""
    if (
        importlib.util.find_spec("torch") is None
        or importlib.util.find_spec("transformers") is None
    ):
        pytest.skip("torch/transformers intentionally absent from backend venv (ADR 0008)")

    from transformers import T5Config, T5ForTokenClassification  # type: ignore[import-not-found]

    tiny_cfg = T5Config(
        vocab_size=64,
        d_model=16,
        d_kv=8,
        d_ff=32,
        num_layers=1,
        num_heads=2,
        num_labels=2,
    )
    src_model = T5ForTokenClassification(tiny_cfg)
    # Emulate upstream safetensors: 't5.' prefix and omitted tied encoder.embed_tokens.weight
    upstream_like: dict[str, Any] = {}
    for k, v in src_model.state_dict().items():
        if k == "transformer.encoder.embed_tokens.weight":
            continue
        upstream_like[f"t5.{k}"] = v.clone()

    remapped = remap_hhem_state_dict(upstream_like)
    dst_model = T5ForTokenClassification(tiny_cfg)
    dst_model.load_state_dict(remapped, strict=True)
