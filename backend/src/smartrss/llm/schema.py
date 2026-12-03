"""Strict Pydantic enrichment output schema, <think> stripping, and tag normalization (§4.2)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

DepthType = Literal[
    "news-brief",
    "deep-dive",
    "paper-report",
    "opinion",
    "release-notes",
    "discussion",
]

VALID_DEPTH_TYPES: tuple[str, ...] = (
    "news-brief",
    "deep-dive",
    "paper-report",
    "opinion",
    "release-notes",
    "discussion",
)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<think>.*?(?=\{)", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.IGNORECASE | re.DOTALL)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class NormalizedTag:
    """Canonical tag slug paired with its first-seen human-readable display_name (W-19)."""

    slug: str
    display_name: str


def normalize_tag_pair(raw: str) -> NormalizedTag | None:
    """Normalize a raw LLM tag label into (slug, display_name) or None if invalid (W-19)."""
    cleaned_display = _WHITESPACE_RE.sub(" ", raw.strip())[:48].strip()
    slug = _NON_ALNUM_RE.sub("-", cleaned_display.lower()).strip("-")[:48].strip("-")
    if not slug or not _SLUG_RE.match(slug):
        return None
    display_name = cleaned_display or slug
    return NormalizedTag(slug=slug, display_name=display_name)


def normalize_tag_list(raw_tags: list[Any]) -> list[NormalizedTag]:
    """Normalize, deduplicate (preserving order), and cap LLM tags at 6."""
    seen: set[str] = set()
    out: list[NormalizedTag] = []
    for entry in raw_tags:
        if not isinstance(entry, str):
            continue
        pair = normalize_tag_pair(entry)
        if pair is None or pair.slug in seen:
            continue
        seen.add(pair.slug)
        out.append(pair)
        if len(out) >= 6:
            break
    return out


class EnrichmentOutput(BaseModel):
    """Strict validated structured output contract for item enrichment (§4.2)."""

    model_config = ConfigDict(extra="ignore", strict=False)

    tldr: str = Field(min_length=1, max_length=600)
    takeaways: list[str]
    tags: list[str]
    depth_type: DepthType
    relevance_tier: int
    relevance_rationale: str = Field(min_length=1, max_length=400)
    research_context: str | None = Field(default=None, max_length=1200)

    @field_validator("research_context", mode="before")
    @classmethod
    def _clean_research_context(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("research_context must be a string or null")
        cleaned = _WHITESPACE_RE.sub(" ", value.replace("\x00", " ").strip())
        if not cleaned:
            return None
        return cleaned[:1200]

    @field_validator("tldr", mode="before")
    @classmethod
    def _clean_tldr(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("tldr must be a string")
        cleaned = _WHITESPACE_RE.sub(" ", value.strip())
        if not cleaned:
            raise ValueError("tldr must be non-empty")
        return cleaned[:600]

    @field_validator("relevance_rationale", mode="before")
    @classmethod
    def _clean_rationale(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("relevance_rationale must be a string")
        cleaned = _WHITESPACE_RE.sub(" ", value.strip())
        if not cleaned:
            raise ValueError("relevance_rationale must be non-empty")
        return cleaned[:400]

    @field_validator("takeaways", mode="before")
    @classmethod
    def _clean_takeaways(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            raise ValueError("takeaways must be a list of strings")
        cleaned: list[str] = []
        for entry in value:
            if not isinstance(entry, str):
                raise ValueError("each takeaway must be a string")
            item = _WHITESPACE_RE.sub(" ", entry.strip())
            if item:
                cleaned.append(item[:300])
            if len(cleaned) == 5:
                break
        if len(cleaned) < 2:
            raise ValueError("takeaways must contain at least 2 non-empty bullets")
        return cleaned

    @field_validator("tags", mode="before")
    @classmethod
    def _clean_tags(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            raise ValueError("tags must be a list of strings")
        return [pair.slug for pair in normalize_tag_list(value)]

    @field_validator("relevance_tier", mode="before")
    @classmethod
    def _strict_tier(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("relevance_tier must be an integer 1..5 (booleans/floats rejected)")
        if value < 1 or value > 5:
            raise ValueError("relevance_tier must be between 1 and 5")
        return int(value)


def enrichment_json_schema(*, include_research_context: bool = False) -> dict[str, Any]:
    """Return strict JSON Schema for Ollama `format` and llama.cpp `response_format` (1f §7.2)."""
    properties: dict[str, Any] = {
        "tldr": {"type": "string", "minLength": 1, "maxLength": 600},
        "takeaways": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 300},
            "minItems": 2,
            "maxItems": 5,
        },
        "tags": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 48},
            "minItems": 1,
            "maxItems": 6,
        },
        "depth_type": {"type": "string", "enum": list(VALID_DEPTH_TYPES)},
        "relevance_tier": {"type": "integer", "minimum": 1, "maximum": 5},
        "relevance_rationale": {"type": "string", "minLength": 1, "maxLength": 400},
    }
    if include_research_context:
        properties["research_context"] = {"type": ["string", "null"], "maxLength": 1200}

    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "tldr",
            "takeaways",
            "tags",
            "depth_type",
            "relevance_tier",
            "relevance_rationale",
        ],
        "properties": properties,
    }


def strip_think_blocks(raw_text: str) -> str:
    """Remove <think>...</think> segments and unclosed <think> prefixes before JSON."""
    cleaned = _THINK_BLOCK_RE.sub("", raw_text)
    if "<think>" in cleaned.lower():
        cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    return cleaned.strip()


def unwrap_markdown_fence(text: str) -> str:
    """Extract inner content if wrapped in ```json ... ``` or ``` ... ``` fences."""
    match = _CODE_FENCE_RE.match(text)
    if match:
        return match.group(1).strip()
    return text.strip()


def extract_and_validate_enrichment(
    raw_text: str,
    *,
    require_nonempty_tags: bool = True,
    allow_research_context: bool = False,
) -> tuple[EnrichmentOutput, list[NormalizedTag]]:
    """Strip thinking/fences, parse JSON object, and validate strict EnrichmentOutput."""
    cleaned = unwrap_markdown_fence(strip_think_blocks(raw_text))
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("LLM enrichment output must be a JSON object")

    raw_tags = parsed.get("tags")
    tag_pairs = normalize_tag_list(raw_tags) if isinstance(raw_tags, list) else []
    model = EnrichmentOutput.model_validate(parsed)
    if not allow_research_context and model.research_context is not None:
        model = model.model_copy(update={"research_context": None})

    if require_nonempty_tags and not model.tags:
        raise ValueError("tags must contain at least 1 valid tag slug")

    return model, tag_pairs


def format_validation_errors(exc: Exception) -> str:
    """Format a compact, safe error summary for bounded parse-retry turns (<= 600 chars)."""
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors()[:6]:
            loc = ".".join(str(p) for p in err.get("loc", ()))
            msg = str(err.get("msg", "invalid"))
            parts.append(f"{loc}: {msg}" if loc else msg)
        return "; ".join(parts)[:600]
    return _WHITESPACE_RE.sub(" ", str(exc))[:600]


def sanitize_error_summary(error: str | None, *, max_chars: int = 200) -> str | None:
    """Return a single-line, length-capped summary safe for ItemEnrichmentDTO (W-15)."""
    if not error:
        return None
    cleaned = _WHITESPACE_RE.sub(" ", error.replace("\x00", " ").strip())
    if not cleaned:
        return None
    if len(cleaned) <= max_chars:
        return cleaned
    return f"{cleaned[: max_chars - 3].rstrip()}..."


class BorderlineClusterDecision(BaseModel):
    """Strict structured output contract for borderline same-story confirmation (1e §4.3)."""

    model_config = ConfigDict(extra="ignore", strict=False)

    same_story: bool
    reason: str = Field(min_length=1, max_length=240)

    @field_validator("same_story", mode="before")
    @classmethod
    def _strict_same_story(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("same_story must be a strict JSON boolean")
        return value

    @field_validator("reason", mode="before")
    @classmethod
    def _clean_reason(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("reason must be a string")
        cleaned = _WHITESPACE_RE.sub(" ", value.replace("\x00", " ").strip())
        if not cleaned:
            raise ValueError("reason must be non-empty")
        return cleaned[:240]


def borderline_cluster_json_schema() -> dict[str, Any]:
    """Return strict JSON Schema for borderline cluster confirmation (1e §4.3)."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["same_story", "reason"],
        "properties": {
            "same_story": {"type": "boolean"},
            "reason": {"type": "string", "minLength": 1, "maxLength": 240},
        },
    }


def extract_and_validate_borderline_decision(raw_text: str) -> BorderlineClusterDecision:
    """Strip thinking/fences, parse JSON object, and validate BorderlineClusterDecision."""
    cleaned = unwrap_markdown_fence(strip_think_blocks(raw_text))
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Borderline cluster decision output must be a JSON object")
    return BorderlineClusterDecision.model_validate(parsed)


class DigestEntryScoreItem(BaseModel):
    """Single scored digest entry item returned by batched per-entry LLM scoring (1h §5.1)."""

    model_config = ConfigDict(extra="ignore", strict=False)

    id: str = Field(min_length=1, max_length=32)
    gist: str = Field(min_length=1, max_length=300)
    tier: int
    why: str = Field(min_length=1, max_length=200)

    @field_validator("id", mode="before")
    @classmethod
    def _clean_id(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("id must be a string")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("id must be non-empty")
        return cleaned[:32]

    @field_validator("gist", mode="before")
    @classmethod
    def _clean_gist(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("gist must be a string")
        cleaned = _WHITESPACE_RE.sub(" ", value.replace("\x00", " ").strip())
        if not cleaned:
            raise ValueError("gist must be non-empty")
        return cleaned[:300]

    @field_validator("tier", mode="before")
    @classmethod
    def _strict_tier(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("tier must be an integer 1..5 (booleans/floats rejected)")
        if value < 1 or value > 5:
            raise ValueError("tier must be between 1 and 5")
        return int(value)

    @field_validator("why", mode="before")
    @classmethod
    def _clean_why(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("why must be a string")
        cleaned = _WHITESPACE_RE.sub(" ", value.replace("\x00", " ").strip())
        if not cleaned:
            raise ValueError("why must be non-empty")
        return cleaned[:200]


class DigestEntryBatchOutput(BaseModel):
    """Batched per-entry LLM scoring output (1h §5.1)."""

    model_config = ConfigDict(extra="ignore", strict=False)

    entries: list[DigestEntryScoreItem]


def digest_entries_json_schema() -> dict[str, Any]:
    """Return strict JSON Schema for batched per-entry digest scoring (1h §5.1)."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["entries"],
        "properties": {
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "gist", "tier", "why"],
                    "properties": {
                        "id": {"type": "string", "minLength": 1, "maxLength": 32},
                        "gist": {"type": "string", "minLength": 1, "maxLength": 300},
                        "tier": {"type": "integer", "minimum": 1, "maximum": 5},
                        "why": {"type": "string", "minLength": 1, "maxLength": 200},
                    },
                },
            }
        },
    }


def extract_and_validate_digest_batch(
    raw_text: str,
    expected_ids: list[str] | tuple[str, ...],
) -> DigestEntryBatchOutput:
    """Validate batched digest entry scoring with strict 1-to-1 ID bijection (1h §5.1)."""
    cleaned = unwrap_markdown_fence(strip_think_blocks(raw_text))
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Digest entry batch output must be a JSON object")
    model = DigestEntryBatchOutput.model_validate(parsed)

    got_ids = [item.id for item in model.entries]
    seen: set[str] = set()
    duplicates: list[str] = []
    for gid in got_ids:
        if gid in seen:
            duplicates.append(gid)
        seen.add(gid)

    expected_set = set(expected_ids)
    missing = [eid for eid in expected_ids if eid not in seen]
    extra = [gid for gid in got_ids if gid not in expected_set]

    errors: list[str] = []
    if duplicates:
        errors.append(f"duplicate IDs: {', '.join(sorted(set(duplicates)))}")
    if missing:
        errors.append(f"missing IDs: {', '.join(missing)}")
    if extra:
        errors.append(f"extra IDs: {', '.join(sorted(set(extra)))}")
    if errors:
        raise ValueError(f"Digest entry ID bijection mismatch ({'; '.join(errors)})")

    return model


class DigestEntryResearchOutput(BaseModel):
    """Per-entry Dig Deeper synthesis & optional podcast article-grounded gist (1h §6.3)."""

    model_config = ConfigDict(extra="ignore", strict=False)

    research_context: str | None = Field(default=None, max_length=1200)
    grounded_gist: str | None = Field(default=None, max_length=300)

    @field_validator("research_context", mode="before")
    @classmethod
    def _clean_research_context(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("research_context must be a string or null")
        cleaned = _WHITESPACE_RE.sub(" ", value.replace("\x00", " ").strip())
        return cleaned[:1200] if cleaned else None

    @field_validator("grounded_gist", mode="before")
    @classmethod
    def _clean_grounded_gist(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("grounded_gist must be a string or null")
        cleaned = _WHITESPACE_RE.sub(" ", value.replace("\x00", " ").strip())
        return cleaned[:300] if cleaned else None


def digest_entry_research_json_schema(*, require_grounded_gist: bool = False) -> dict[str, Any]:
    """Return strict JSON Schema for per-entry Dig Deeper synthesis (1h §6.3)."""
    grounded_prop: dict[str, Any] = (
        {"type": "string", "minLength": 1, "maxLength": 300}
        if require_grounded_gist
        else {"type": ["string", "null"], "maxLength": 300}
    )
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["research_context", "grounded_gist"],
        "properties": {
            "research_context": {"type": ["string", "null"], "maxLength": 1200},
            "grounded_gist": grounded_prop,
        },
    }


def extract_and_validate_digest_entry_research(
    raw_text: str,
    *,
    require_grounded_gist: bool = False,
) -> DigestEntryResearchOutput:
    """Validate per-entry Dig Deeper LLM output (enforcing non-null grounded_gist for podcasts)."""
    cleaned = unwrap_markdown_fence(strip_think_blocks(raw_text))
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Digest entry research output must be a JSON object")
    model = DigestEntryResearchOutput.model_validate(parsed)
    if require_grounded_gist and not model.grounded_gist:
        raise ValueError("grounded_gist must be a non-empty string for podcast entries")
    return model
