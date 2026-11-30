"""Dual-runtime LLM capability profiles and error classifiers (Ollama & llama.cpp, §4.1)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

LLMRuntimeName = Literal["ollama", "llamacpp"]

_ID_OR_NUM_RE = re.compile(r"[0-9a-fA-F]{8,}|\d+")
_CONTEXT_LENGTH_RE = re.compile(
    r"(?:context\s*(?:length|size|window)|exceeds?\s+(?:the\s+)?(?:available\s+)?context|"
    r"too\s+many\s+tokens|maximum\s+context|n_ctx|prompt\s+is\s+too\s+long|"
    r"input\s*\(\d+\s*tokens?\)\s+is\s+too\s+large\s+to\s+process|"
    r"too\s+large\s+to\s+process.*batch\s+size)",
    re.IGNORECASE,
)
_ACTUAL_TOKENS_RE = re.compile(
    r"(?:(?:request|input|prompt)\s*\(\s*(\d+)\s*tokens?\s*\)|"
    r"(?:resulted\s+in|too\s+long[:\s]+)\s*(\d+)\s*tokens?)",
    re.IGNORECASE,
)
_CONTEXT_LIMIT_RE = re.compile(
    r"(?:(?:available\s+|maximum\s+)?context\s+(?:size|length|window)\s*"
    r"(?:\(\s*(\d+)\s*tokens?\s*\)|is\s+(\d+)\s*tokens?)|"
    r"n_ctx\s*[=:]\s*(\d+))",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class RuntimeProfile:
    """Endpoint paths and capability defaults for a supported local LLM runtime."""

    name: LLMRuntimeName
    chat_path: str
    embed_path: str
    health_path: str
    models_path: str
    props_path: str | None
    structured_output_mode: Literal["ollama_json_schema", "openai_json_schema"]
    embed_response_format: Literal["ollama_embed", "openai_embeddings"]
    supports_keep_alive: bool


OLLAMA_PROFILE = RuntimeProfile(
    name="ollama",
    chat_path="/api/chat",
    embed_path="/api/embed",
    health_path="/api/tags",
    models_path="/api/tags",
    props_path=None,
    structured_output_mode="ollama_json_schema",
    embed_response_format="ollama_embed",
    supports_keep_alive=True,
)

LLAMACPP_PROFILE = RuntimeProfile(
    name="llamacpp",
    chat_path="/v1/chat/completions",
    embed_path="/v1/embeddings",
    health_path="/health",
    models_path="/v1/models",
    props_path="/props",
    structured_output_mode="openai_json_schema",
    embed_response_format="openai_embeddings",
    supports_keep_alive=False,
)


def get_runtime_profile(runtime: LLMRuntimeName) -> RuntimeProfile:
    """Return the immutable capability profile for the configured runtime."""
    if runtime == "ollama":
        return OLLAMA_PROFILE
    if runtime == "llamacpp":
        return LLAMACPP_PROFILE
    raise ValueError(f"Unsupported LLM runtime: {runtime!r}")


def normalize_ollama_model_tag(model_name: str) -> str:
    """Normalize implicit ':latest' tag on Ollama model identifiers (W-18)."""
    cleaned = model_name.strip()
    if not cleaned:
        return ""
    if ":" not in cleaned:
        return f"{cleaned}:latest"
    return cleaned


def is_thinking_unsupported_400(runtime: LLMRuntimeName, body: str) -> bool:
    """Return True iff HTTP 400 body explicitly indicates unsupported thinking param (W-18)."""
    lowered = body.lower()
    if runtime == "ollama":
        return "does not support thinking" in lowered or (
            "unknown field" in lowered and "think" in lowered
        )
    return "chat_template_kwargs" in lowered or "enable_thinking" in lowered


def is_context_length_400(body: str) -> bool:
    """Return True iff HTTP 400 body indicates prompt/context length overflow (W-07, W-09)."""
    return bool(_CONTEXT_LENGTH_RE.search(body))


def parse_context_length_tokens(body: str) -> tuple[int | None, int | None]:
    """Extract (actual_prompt_tokens, context_limit_tokens) from runtime overflow body (Y-10)."""
    actual: int | None = None
    m_actual = _ACTUAL_TOKENS_RE.search(body)
    if m_actual is not None:
        raw = m_actual.group(1) or m_actual.group(2)
        if raw:
            actual = int(raw)

    limit: int | None = None
    m_limit = _CONTEXT_LIMIT_RE.search(body)
    if m_limit is not None:
        raw_lim = m_limit.group(1) or m_limit.group(2) or m_limit.group(3)
        if raw_lim:
            limit = int(raw_lim)

    return actual, limit


def normalize_client_error_signature(status_code: int, body: str) -> tuple[int, str]:
    """Normalize HTTP 4xx error into a stable signature for consecutive config-error guard."""
    collapsed = " ".join(body[:160].strip().lower().split())
    normalized = _ID_OR_NUM_RE.sub("<N>", collapsed)
    return (status_code, normalized)
