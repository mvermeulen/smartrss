"""Pure domain logic for deduplication, versioned embeddings, and story clustering (1e §5)."""

from __future__ import annotations

import hashlib
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from smartrss.domain.fts_text import strip_html_to_plain_text

ENRICHED_STATUSES: tuple[str, ...] = ("completed", "inherited")

MAX_EMBED_DIMENSIONS = 4096
MAX_AUTO_CLUSTER_SIZE = 50
MAX_INHERIT_DEFERRALS = 10

EMBED_TITLE_MAX_CHARS = 300
EMBED_TITLE_MAX_BYTES = 300
EMBED_BODY_MAX_CHARS = 1500
EMBED_BODY_MAX_BYTES = 1200

MIN_COMMENTARY_CHARS = 280
COMMENTARY_CONTAINMENT_THRESHOLD = 0.65

MIN_EMBED_RESPONSE_BYTES = 1_048_576  # 1 MiB floor
MAX_EMBED_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB cap (J-12)
EMBED_BYTES_PER_ITEM = 96_000

MIN_THRESHOLD = 0.50
MAX_THRESHOLD = 0.99
MAX_THRESHOLD_ENTRIES = 20
MAX_MODEL_KEY_LEN = 200

_WHITESPACE_RE = re.compile(r"\s+")
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]{4,}")


@dataclass(frozen=True, slots=True)
class EmbeddingTemplate:
    """Versioned model-specific embedding input template (1e §5.1, J-06)."""

    input_kind: str
    prefix: str


@dataclass(frozen=True, slots=True)
class ModelThresholds:
    """Per-model cosine similarity thresholds for semantic clustering (1e §5.4)."""

    borderline_threshold: float
    auto_merge_threshold: float


@dataclass(frozen=True, slots=True)
class ClusterMemberInfo:
    """Pure projection of a cluster member used for deterministic representative selection."""

    id: uuid.UUID
    title: str
    fetched_at: datetime
    extraction_status: str
    enrichment_status: str | None
    relevance_tier: int | None
    has_research_context: bool = False


@dataclass(frozen=True, slots=True)
class ClusterCandidate:
    """Candidate cluster evaluated during anti-snowball semantic matching (1e §5.4)."""

    cluster_id: uuid.UUID
    first_seen_at: datetime
    sim_best: float
    sim_rep: float | None = None

    @property
    def effective_similarity(self) -> float:
        if self.sim_rep is None:
            return self.sim_best
        return min(self.sim_best, self.sim_rep)


DEFAULT_MODEL_THRESHOLDS: dict[str, ModelThresholds] = {
    "nomic-embed-text:latest": ModelThresholds(
        borderline_threshold=0.81,
        auto_merge_threshold=0.88,
    ),
    "nomic-embed-text": ModelThresholds(
        borderline_threshold=0.81,
        auto_merge_threshold=0.88,
    ),
    "qwen3-embedding:8b-q8_0": ModelThresholds(
        borderline_threshold=0.65,
        auto_merge_threshold=0.78,
    ),
    "qwen3-embedding": ModelThresholds(
        borderline_threshold=0.65,
        auto_merge_threshold=0.78,
    ),
    "default": ModelThresholds(
        borderline_threshold=0.76,
        auto_merge_threshold=0.86,
    ),
}


def resolve_embedding_template(model_name: str) -> EmbeddingTemplate:
    """Resolve the versioned prompt/prefix template for an embedding model (J-06, Q-1)."""
    lowered = model_name.strip().lower()
    if lowered.startswith("nomic-embed-text"):
        return EmbeddingTemplate(
            input_kind="nomic_clustering_v1",
            prefix="clustering: ",
        )
    if lowered.startswith("qwen3-embedding"):
        return EmbeddingTemplate(
            input_kind="qwen3_story_v1",
            prefix=(
                "Instruct: Identify news articles covering the same underlying event, "
                "release, or paper\nQuery: "
            ),
        )
    return EmbeddingTemplate(input_kind="plain_v1", prefix="")


def _collapse_whitespace(text: str | None) -> str:
    if not text:
        return ""
    return _WHITESPACE_RE.sub(" ", text).strip()


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate text so its UTF-8 encoding never exceeds max_bytes without splitting codepoints."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore").strip()


def build_embedding_input(
    title: str,
    extracted_text: str | None,
    raw_summary: str | None,
    model_name: str,
    *,
    extraction_status: str = "ok",
) -> tuple[str, str, str]:
    """Build deterministic (embed_text, input_kind, input_hash) (1e §5.1, X-01, Y-05)."""
    tmpl = resolve_embedding_template(model_name)
    clean_title = _truncate_utf8_bytes(
        _collapse_whitespace(title)[:EMBED_TITLE_MAX_CHARS].strip(),
        EMBED_TITLE_MAX_BYTES,
    )

    clean_extracted = _collapse_whitespace(extracted_text) if extraction_status == "ok" else ""
    if clean_extracted:
        raw_body = clean_extracted[:EMBED_BODY_MAX_CHARS].strip()
    else:
        plain_summary = strip_html_to_plain_text(raw_summary)
        raw_body = _collapse_whitespace(plain_summary)[:EMBED_BODY_MAX_CHARS].strip()
    clean_body = _truncate_utf8_bytes(raw_body, EMBED_BODY_MAX_BYTES)

    if clean_title and clean_body:
        body_text = f"{clean_title}\n\n{clean_body}"
    elif clean_title:
        body_text = clean_title
    else:
        body_text = clean_body

    embed_text = f"{tmpl.prefix}{body_text}"
    input_hash = hashlib.sha256(f"{tmpl.input_kind}\0{embed_text}".encode()).hexdigest()
    return embed_text, tmpl.input_kind, input_hash


def compute_embed_max_bytes(batch_size: int) -> int:
    """Return streaming byte cap scaled to batch size within [1 MiB, 16 MiB] (J-12)."""
    n = max(1, int(batch_size))
    return min(MAX_EMBED_RESPONSE_BYTES, max(MIN_EMBED_RESPONSE_BYTES, n * EMBED_BYTES_PER_ITEM))


def normalize_embedding_vectors(
    raw_vectors: Sequence[object],
    *,
    expected_count: int,
    max_dimensions: int = MAX_EMBED_DIMENSIONS,
) -> tuple[int, list[list[float]]]:
    """Validate finite numeric embedding vectors and L2-normalize to unit length (1e §4.2)."""
    if expected_count <= 0:
        raise ValueError("expected_count must be positive")
    if len(raw_vectors) != expected_count:
        raise ValueError(f"Expected {expected_count} embedding vector(s), got {len(raw_vectors)}")

    dimensions: int | None = None
    normalized: list[list[float]] = []

    for idx, raw_vec in enumerate(raw_vectors):
        if not isinstance(raw_vec, (list, tuple)) or not raw_vec:
            raise ValueError(f"Embedding vector at index {idx} must be a non-empty list")

        vec_len = len(raw_vec)
        if vec_len > max_dimensions:
            raise ValueError(
                f"Embedding dimension {vec_len} exceeds maximum supported {max_dimensions}"
            )
        if dimensions is None:
            dimensions = vec_len
        elif vec_len != dimensions:
            raise ValueError(
                f"Mismatched embedding dimensions in batch: expected {dimensions}, got {vec_len}"
            )

        floats: list[float] = []
        norm_sq = 0.0
        for coord in raw_vec:
            if isinstance(coord, bool) or not isinstance(coord, (int, float)):
                raise ValueError(f"Non-numeric coordinate in embedding vector at index {idx}")
            val = float(coord)
            if not math.isfinite(val):
                raise ValueError(f"Non-finite coordinate in embedding vector at index {idx}")
            floats.append(val)
            norm_sq += val * val

        norm = math.sqrt(norm_sq)
        if norm <= 1e-12:
            raise ValueError(f"Zero-norm embedding vector at index {idx}")
        normalized.append([x / norm for x in floats])

    assert dimensions is not None
    return dimensions, normalized


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length finite vectors in [-1.0, 1.0]."""
    if not vec_a or len(vec_a) != len(vec_b):
        raise ValueError("Vectors must be non-empty and of equal length")
    dot = 0.0
    norm_a_sq = 0.0
    norm_b_sq = 0.0
    for a, b in zip(vec_a, vec_b, strict=True):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        norm_a_sq += fa * fa
        norm_b_sq += fb * fb
    denom = math.sqrt(norm_a_sq) * math.sqrt(norm_b_sq)
    if denom <= 1e-12:
        raise ValueError("Cannot compute cosine similarity for zero vector")
    return max(-1.0, min(1.0, dot / denom))


def is_dedupable_canonical_url(canonical_url: str | None) -> bool:
    """Return True iff canonical_url is a specific non-root HTTP(S) article URL (1e §5.2)."""
    if not canonical_url:
        return False
    cleaned = canonical_url.strip()
    if not cleaned:
        return False
    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return False
    return not (parts.path in ("", "/") and not parts.query)


def has_distinct_commentary(
    *,
    item_raw_summary: str | None,
    item_content_hash: str | None,
    primary_raw_summary: str | None,
    primary_extracted_text: str | None,
    primary_content_hash: str | None,
) -> bool:
    """Return True if an exact-URL duplicate carries substantial original commentary (1e §5.2)."""
    item_sum = _collapse_whitespace(strip_html_to_plain_text(item_raw_summary))
    prim_sum = _collapse_whitespace(strip_html_to_plain_text(primary_raw_summary))
    prim_ext = _collapse_whitespace(primary_extracted_text)

    if (
        item_content_hash
        and primary_content_hash
        and item_content_hash == primary_content_hash
        and (item_sum == prim_sum or len(item_sum) < MIN_COMMENTARY_CHARS)
    ):
        return False

    if len(item_sum) < MIN_COMMENTARY_CHARS:
        return False

    item_tokens = set(_WORD_TOKEN_RE.findall(item_sum.lower()))
    if not item_tokens:
        return False

    prim_corpus = f"{prim_ext} {prim_sum}".lower()
    prim_tokens = set(_WORD_TOKEN_RE.findall(prim_corpus))
    containment = len(item_tokens & prim_tokens) / len(item_tokens)
    return containment < COMMENTARY_CONTAINMENT_THRESHOLD


def validate_cluster_model_thresholds(raw: object) -> dict[str, dict[str, float]]:
    """Validate and normalize app_settings.cluster_model_thresholds JSONB payload (1e §3.3)."""
    if not isinstance(raw, Mapping):
        raise ValueError("cluster_model_thresholds must be a JSON object")
    if len(raw) > MAX_THRESHOLD_ENTRIES:
        raise ValueError(
            f"cluster_model_thresholds may contain at most {MAX_THRESHOLD_ENTRIES} entries"
        )

    normalized: dict[str, dict[str, float]] = {}
    for raw_key, raw_entry in raw.items():
        if not isinstance(raw_key, str):
            raise ValueError("cluster_model_thresholds keys must be strings")
        key = raw_key.strip()
        if not key or len(key) > MAX_MODEL_KEY_LEN:
            raise ValueError(
                f"Invalid model threshold key {raw_key!r} (1..{MAX_MODEL_KEY_LEN} chars)"
            )
        if not isinstance(raw_entry, Mapping):
            raise ValueError(f"Thresholds for {key!r} must be an object")

        unknown = set(raw_entry.keys()) - {"borderline_threshold", "auto_merge_threshold"}
        if unknown:
            raise ValueError(f"Unknown threshold key(s) for {key!r}: {sorted(unknown)}")
        if "borderline_threshold" not in raw_entry or "auto_merge_threshold" not in raw_entry:
            raise ValueError(
                f"Thresholds for {key!r} must specify both "
                "borderline_threshold and auto_merge_threshold"
            )

        raw_border = raw_entry["borderline_threshold"]
        raw_auto = raw_entry["auto_merge_threshold"]
        if (
            isinstance(raw_border, bool)
            or not isinstance(raw_border, (int, float))
            or isinstance(raw_auto, bool)
            or not isinstance(raw_auto, (int, float))
        ):
            raise ValueError(f"Thresholds for {key!r} must be numeric floats")

        border = float(raw_border)
        auto = float(raw_auto)
        if not (math.isfinite(border) and math.isfinite(auto)):
            raise ValueError(f"Thresholds for {key!r} must be finite numbers")
        if border < MIN_THRESHOLD or auto > MAX_THRESHOLD or border > auto:
            raise ValueError(
                f"Thresholds for {key!r} must satisfy {MIN_THRESHOLD:.2f} <= "
                f"borderline_threshold <= auto_merge_threshold <= {MAX_THRESHOLD:.2f}"
            )

        normalized[key] = {
            "borderline_threshold": round(border, 4),
            "auto_merge_threshold": round(auto, 4),
        }

    return normalized


def _extract_threshold_pair(entry: Mapping[str, object]) -> ModelThresholds | None:
    raw_border = entry.get("borderline_threshold")
    raw_auto = entry.get("auto_merge_threshold")
    if (
        isinstance(raw_border, bool)
        or not isinstance(raw_border, (int, float))
        or isinstance(raw_auto, bool)
        or not isinstance(raw_auto, (int, float))
    ):
        return None
    border = float(raw_border)
    auto = float(raw_auto)
    if not (math.isfinite(border) and math.isfinite(auto)):
        return None
    if border < MIN_THRESHOLD or auto > MAX_THRESHOLD or border > auto:
        return None
    return ModelThresholds(borderline_threshold=border, auto_merge_threshold=auto)


def resolve_model_thresholds(
    model_name: str,
    overrides: Mapping[str, Mapping[str, object]] | None = None,
) -> ModelThresholds:
    """Resolve effective (borderline, auto_merge) thresholds for a model (1e §5.4)."""
    cleaned = model_name.strip()
    base = cleaned.split(":", 1)[0].strip()
    lowered = cleaned.lower()
    lowered_base = base.lower()

    if overrides:
        for candidate_key in (cleaned, base, "default"):
            if candidate_key and candidate_key in overrides:
                parsed = _extract_threshold_pair(overrides[candidate_key])
                if parsed is not None:
                    return parsed

    for candidate_key in (lowered, lowered_base, "default"):
        if candidate_key and candidate_key in DEFAULT_MODEL_THRESHOLDS:
            return DEFAULT_MODEL_THRESHOLDS[candidate_key]

    return DEFAULT_MODEL_THRESHOLDS["default"]


def select_cluster_representative(members: Sequence[ClusterMemberInfo]) -> ClusterMemberInfo:
    """Select the deterministic representative item for a cluster (1e §5.5)."""
    if not members:
        raise ValueError("Cannot select representative from an empty cluster")

    def _rank_key(member: ClusterMemberInfo) -> tuple[int, int, int, int, datetime, str]:
        is_enriched = member.enrichment_status in ENRICHED_STATUSES
        tier = member.relevance_tier if (is_enriched and member.relevance_tier is not None) else 0
        if member.enrichment_status == "completed":
            status_rank = 2
        elif member.enrichment_status == "inherited":
            status_rank = 1
        else:
            status_rank = 0
        research_rank = 1 if (is_enriched and member.has_research_context) else 0
        extraction_rank = 1 if member.extraction_status == "ok" else 0
        return (
            -tier,
            -status_rank,
            -research_rank,
            -extraction_rank,
            member.fetched_at,
            str(member.id),
        )

    return min(members, key=_rank_key)


def pick_best_semantic_candidate(
    candidates: Sequence[ClusterCandidate],
) -> tuple[ClusterCandidate, float] | None:
    """Pick the highest anti-snowball candidate cluster, tie-broken deterministically (1e §5.4)."""
    if not candidates:
        return None
    best = min(
        candidates,
        key=lambda c: (-c.effective_similarity, c.first_seen_at, str(c.cluster_id)),
    )
    return best, best.effective_similarity
