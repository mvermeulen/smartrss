"""Pinned HHEM-2.1-open weight downloader, direct T5 loader (trust_remote_code=False) & scorer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

HHEM_MODEL_ID = "vectara/hallucination_evaluation_model"
HHEM_MODEL_REVISION = "de9a5e6ba9ba49531a022dba17e35ffeb2a6fad8"
HHEM_FOUNDATION_ID = "google/flan-t5-base"
HHEM_FOUNDATION_REVISION = "7bcac572ce56db69c1ea7c8af255c5d7c9672fc2"

HHEM_PROMPT_TEMPLATE = (
    "<pad> Determine if the hypothesis is true given the premise?\n\n"
    "Premise: {premise}\n\n"
    "Hypothesis: {hypothesis}"
)
HHEM_MAX_TOKEN_LENGTH = 1024
HHEM_MICRO_BATCH_SIZE = 8

_FOUNDATION_ALLOW_PATTERNS = [
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "spiece.model",
    "special_tokens_map.json",
]
_HHEM_ALLOW_PATTERNS = [
    "model.safetensors",
    "config.json",
]


def remap_hhem_state_dict(raw_state: Mapping[str, Any]) -> dict[str, Any]:
    """Strip leading 't5.' wrapper prefix and populate tied T5 embedding weights (ADR 0008)."""
    stripped_state: dict[str, Any] = {}
    for key, tensor in raw_state.items():
        clean_key = key[3:] if key.startswith("t5.") else key
        stripped_state[clean_key] = tensor

    # T5ForTokenClassification ties transformer.shared.weight and
    # transformer.encoder.embed_tokens.weight; safetensors omits duplicate tied tensors.
    if (
        "transformer.shared.weight" in stripped_state
        and "transformer.encoder.embed_tokens.weight" not in stripped_state
    ):
        stripped_state["transformer.encoder.embed_tokens.weight"] = stripped_state[
            "transformer.shared.weight"
        ]
    elif (
        "transformer.encoder.embed_tokens.weight" in stripped_state
        and "transformer.shared.weight" not in stripped_state
    ):
        stripped_state["transformer.shared.weight"] = stripped_state[
            "transformer.encoder.embed_tokens.weight"
        ]
    return stripped_state


def download_weights(cache_dir: Path) -> tuple[Path, Path]:
    """Download pinned foundation tokenizer/config and HHEM safetensors into cache_dir."""
    from huggingface_hub import snapshot_download

    cache_dir.mkdir(parents=True, exist_ok=True)
    foundation_path = Path(
        snapshot_download(
            repo_id=HHEM_FOUNDATION_ID,
            revision=HHEM_FOUNDATION_REVISION,
            cache_dir=str(cache_dir),
            allow_patterns=_FOUNDATION_ALLOW_PATTERNS,
        )
    )
    hhem_path = Path(
        snapshot_download(
            repo_id=HHEM_MODEL_ID,
            revision=HHEM_MODEL_REVISION,
            cache_dir=str(cache_dir),
            allow_patterns=_HHEM_ALLOW_PATTERNS,
        )
    )
    return foundation_path, hhem_path


def load_hhem_model(
    cache_dir: Path,
    *,
    allow_download: bool = False,
) -> tuple[Any, Any]:
    """Load pinned HHEM-2.1-open into T5ForTokenClassification (trust_remote_code=False)."""
    from huggingface_hub import hf_hub_download
    from safetensors.torch import load_file
    from transformers import AutoTokenizer, T5Config, T5ForTokenClassification

    if allow_download:
        download_weights(cache_dir)

    config = T5Config.from_pretrained(
        HHEM_FOUNDATION_ID,
        revision=HHEM_FOUNDATION_REVISION,
        cache_dir=str(cache_dir),
        local_files_only=True,
        trust_remote_code=False,
    )
    config.num_labels = 2

    tokenizer = AutoTokenizer.from_pretrained(
        HHEM_FOUNDATION_ID,
        revision=HHEM_FOUNDATION_REVISION,
        cache_dir=str(cache_dir),
        local_files_only=True,
        trust_remote_code=False,
    )

    weights_path = hf_hub_download(
        repo_id=HHEM_MODEL_ID,
        revision=HHEM_MODEL_REVISION,
        filename="model.safetensors",
        cache_dir=str(cache_dir),
        local_files_only=True,
    )

    model = T5ForTokenClassification(config)
    raw_state = load_file(weights_path, device="cpu")
    stripped_state = remap_hhem_state_dict(raw_state)

    model.load_state_dict(stripped_state, strict=True)
    model.eval()
    return model, tokenizer


def score_pairs(
    model: Any,
    tokenizer: Any,
    pairs: Sequence[tuple[str, str]],
    *,
    max_length: int = HHEM_MAX_TOKEN_LENGTH,
    batch_size: int = HHEM_MICRO_BATCH_SIZE,
) -> list[float]:
    """Score (premise, hypothesis) pairs in bounded CPU micro-batches with explicit truncation."""
    import torch

    if not pairs:
        return []

    formatted = [
        HHEM_PROMPT_TEMPLATE.format(premise=premise, hypothesis=hypothesis)
        for premise, hypothesis in pairs
    ]
    scores: list[float] = []
    with torch.inference_mode():
        for start in range(0, len(formatted), batch_size):
            batch_texts = formatted[start : start + batch_size]
            encoded = tokenizer(
                batch_texts,
                return_tensors="pt",
                padding=True,
                truncation=True,
                max_length=max_length,
            )
            outputs = model(**encoded)
            probs = torch.softmax(outputs.logits[:, 0, :], dim=-1)[:, 1]
            for val in probs.tolist():
                fval = float(val)
                scores.append(round(max(0.0, min(1.0, fval)), 6))
    return scores
