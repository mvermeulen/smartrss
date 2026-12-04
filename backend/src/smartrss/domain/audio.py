"""Pure audio domain rules: analytics stripping, policy validation, quality flags & windows (1i).

Zero network I/O, zero database access. Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

MAX_ENCLOSURE_URL_CHARS = 2048


def sanitize_enclosure_url(raw_url: str | None) -> str | None:
    """Validate an http(s) podcast audio enclosure URL preserving CDN tokens (S4, FR-DIG-08)."""
    if not raw_url:
        return None
    cleaned = raw_url.strip()
    if not cleaned or len(cleaned) > MAX_ENCLOSURE_URL_CHARS:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return None
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    host = parts.hostname.lower()
    host_fmt = f"[{host}]" if ":" in host else host
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host_fmt}:{port}"
    else:
        netloc = host_fmt
    result = urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))
    return result if len(result) <= MAX_ENCLOSURE_URL_CHARS else None


AudioMode = Literal["off", "on_demand"]
VALID_AUDIO_MODES: tuple[str, ...] = ("off", "on_demand")
AUDIO_POLICY_MODE_RANK: dict[str, int] = {
    "off": 1,
    "on_demand": 2,
}

DEFAULT_AUDIO_POLICY: dict[str, Any] = {
    "mode": "on_demand",
    "language": None,
    "keep_audio_days": None,
}

DEFAULT_AUDIO_ANALYTICS_PREFIXES: tuple[str, ...] = (
    "chtbl.com/track/",
    "pdst.fm/e/",
    "dts.podtrac.com/redirect.mp3/",
    "dts.podtrac.com/redirect.m4a/",
    "pscrb.fm/rss/p/",
    "op3.dev/e/",
    "chrt.fm/track/",
    "claritaspod.com/measure/",
    "tracking.swap.fm/track/",
)

# Standard Whisper ISO 639-1 language codes plus 'auto'
WHISPER_LANGUAGE_CODES: frozenset[str] = frozenset(
    {
        "auto",
        "af",
        "am",
        "ar",
        "as",
        "az",
        "ba",
        "be",
        "bg",
        "bn",
        "bo",
        "br",
        "bs",
        "ca",
        "cs",
        "cy",
        "da",
        "de",
        "el",
        "en",
        "es",
        "et",
        "eu",
        "fa",
        "fi",
        "fo",
        "fr",
        "gl",
        "gu",
        "ha",
        "haw",
        "he",
        "hi",
        "hr",
        "ht",
        "hu",
        "hy",
        "id",
        "is",
        "it",
        "ja",
        "jw",
        "ka",
        "kk",
        "km",
        "kn",
        "ko",
        "la",
        "lb",
        "ln",
        "lo",
        "lt",
        "lv",
        "mg",
        "mi",
        "mk",
        "ml",
        "mn",
        "mr",
        "ms",
        "mt",
        "my",
        "ne",
        "nl",
        "nn",
        "no",
        "oc",
        "pa",
        "pl",
        "ps",
        "pt",
        "ro",
        "ru",
        "sa",
        "sd",
        "si",
        "sk",
        "sl",
        "sn",
        "so",
        "sq",
        "sr",
        "su",
        "sv",
        "sw",
        "ta",
        "te",
        "tg",
        "th",
        "tk",
        "tl",
        "tr",
        "tt",
        "uk",
        "ur",
        "uz",
        "vi",
        "yi",
        "yo",
        "zh",
    }
)

MAX_ANALYTICS_PREFIX_HOPS = 3
MAX_TRANSCRIPT_SEGMENTS_JSON_BYTES = 2 * 1024 * 1024  # 2 MiB (S6)
MIN_TRANSCRIPT_WINDOW_WORDS = 15
MAX_TRANSCRIPT_ERROR_CHARS = 300

_WHITESPACE_RE = re.compile(r"\s+")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SCHEME_MARKER_RE = re.compile(r"/(https?://)", re.IGNORECASE)
_ANY_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_ALNUM_NORM_RE = re.compile(r"[^a-z0-9]+")


class AudioPolicyValidationError(ValueError):
    """Raised when a feed audio_policy value violates 1i schema, range, or ceiling rules."""

    def __init__(self, message: str, *, reason: str = "invalid_value") -> None:
        super().__init__(message)
        self.reason = reason


def sanitize_transcript_error(message: str | None) -> str | None:
    """Clean and bound a user-facing items.transcript_error string (<= 300 chars)."""
    if not message:
        return None
    cleaned = _WHITESPACE_RE.sub(" ", _CTRL_CHARS_RE.sub(" ", str(message))).strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_TRANSCRIPT_ERROR_CHARS:
        return cleaned[: MAX_TRANSCRIPT_ERROR_CHARS - 1].rstrip() + "…"
    return cleaned


def validate_audio_language(value: str, *, allow_auto: bool = True) -> str:
    """Validate an ISO 639-1 Whisper language code (or 'auto')."""
    if not isinstance(value, str):
        raise AudioPolicyValidationError("audio language must be a string")
    cleaned = value.strip().lower()
    if cleaned == "auto" and not allow_auto:
        raise AudioPolicyValidationError("language 'auto' is not permitted here")
    if cleaned not in WHISPER_LANGUAGE_CODES:
        raise AudioPolicyValidationError(
            f"Unsupported audio language {value!r}; "
            "use a standard ISO 639-1 code (e.g. 'en') or 'auto'"
        )
    return cleaned


def validate_audio_mode(value: Any) -> AudioMode:
    """Validate feed audio_policy.mode (explicitly rejecting 'auto' in 1i, FR-AUD-02)."""
    if not isinstance(value, str):
        raise AudioPolicyValidationError("audio_policy.mode must be 'off' or 'on_demand'")
    cleaned = value.strip().lower()
    if cleaned == "auto":
        raise AudioPolicyValidationError(
            "Audio mode 'auto' is reserved for milestone 1j; "
            "valid values in 1i are 'off' and 'on_demand'"
        )
    if cleaned == "off":
        return "off"
    if cleaned == "on_demand":
        return "on_demand"
    raise AudioPolicyValidationError(
        f"Invalid audio_policy.mode {value!r}; valid values in 1i are 'off' and 'on_demand'"
    )


def validate_keep_audio_days(
    value: Any,
    *,
    ceiling_max_retention_days: int,
) -> int | None:
    """Validate optional per-feed keep_audio_days override against [0, ceiling] (never clamps)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise AudioPolicyValidationError("audio_policy.keep_audio_days must be an integer or null")
    if value < 0 or value > 3650:
        raise AudioPolicyValidationError(
            f"audio_policy.keep_audio_days ({value}) must be between 0 and 3650"
        )
    if value > ceiling_max_retention_days:
        raise AudioPolicyValidationError(
            f"audio_policy.keep_audio_days ({value}) exceeds infrastructure ceiling "
            f"AUDIO_CEILING_MAX_RETENTION_DAYS ({ceiling_max_retention_days})",
            reason="above_ceiling",
        )
    return int(value)


def normalize_audio_policy(
    raw: Mapping[str, Any] | None,
    *,
    ceiling_max_retention_days: int = 365,
    enforce_ceiling: bool = True,
) -> dict[str, Any]:
    """Validate and normalize a feed audio_policy JSONB object."""
    if raw is None:
        return dict(DEFAULT_AUDIO_POLICY)
    if not isinstance(raw, Mapping):
        raise AudioPolicyValidationError("audio_policy must be a JSON object")

    unknown = set(raw.keys()) - {"mode", "language", "keep_audio_days"}
    if unknown:
        raise AudioPolicyValidationError(
            f"Unknown audio_policy field(s): {', '.join(sorted(unknown))}"
        )

    mode = validate_audio_mode(raw.get("mode", "on_demand"))

    raw_lang = raw.get("language")
    if raw_lang is None or (isinstance(raw_lang, str) and not raw_lang.strip()):
        language: str | None = None
    else:
        language = validate_audio_language(str(raw_lang))

    raw_days = raw.get("keep_audio_days")
    if enforce_ceiling:
        keep_days = validate_keep_audio_days(
            raw_days, ceiling_max_retention_days=ceiling_max_retention_days
        )
    else:
        keep_days = (
            None
            if raw_days is None
            else validate_keep_audio_days(raw_days, ceiling_max_retention_days=3650)
        )

    return {
        "mode": mode,
        "language": language,
        "keep_audio_days": keep_days,
    }


def strip_analytics_prefixes(enclosure_url: str, prefixes: Sequence[str]) -> str:
    """Strip up to 3 chained podcast analytics redirect prefixes safely (FR-AUD-04, DP-9).

    Falls back to the last valid URL whenever stripping would yield an invalid or unsafe URL.
    """
    current = (enclosure_url or "").strip()
    if not current:
        return current

    normalized_prefixes: list[str] = []
    for p in prefixes:
        cleaned = str(p).strip().lower().lstrip("/")
        if cleaned and not cleaned.startswith(("http://", "https://")):
            if not cleaned.endswith("/"):
                cleaned += "/"
            normalized_prefixes.append(cleaned)

    if not normalized_prefixes:
        return current

    for _ in range(MAX_ANALYTICS_PREFIX_HOPS):
        parsed = urlsplit(current)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            break
        host = (parsed.hostname or "").lower()
        if parsed.port is not None:
            host_and_path = f"{host}:{parsed.port}{parsed.path}"
        else:
            host_and_path = f"{host}{parsed.path}"
        host_and_path_full = f"{host_and_path}?{parsed.query}" if parsed.query else host_and_path

        lower_hp = host_and_path_full.lower()
        matched_prefix: str | None = None
        for prefix in normalized_prefixes:
            if lower_hp.startswith(prefix):
                matched_prefix = prefix
                break

        if matched_prefix is None:
            break

        remainder = host_and_path_full[len(matched_prefix) :].lstrip("/")
        if not remainder:
            break

        candidate: str
        low_rem = remainder.lower()
        if low_rem.startswith(("http://", "https://")):
            candidate = remainder
        elif _ANY_SCHEME_RE.match(remainder):
            # Reject unsafe non-http(s) embedded schemes (javascript:, file:, data:, etc.)
            break
        else:
            m = _SCHEME_MARKER_RE.search(remainder)
            if m is not None:
                candidate = remainder[m.start(1) :]
            elif matched_prefix.endswith(("/track/", "/measure/")):
                # Tracker prefixes like chtbl.com/track/<campaign_id>/cdn.example.com/ep.mp3
                slash_idx = remainder.find("/")
                if slash_idx == -1 or slash_idx >= len(remainder) - 1:
                    break
                after_id = remainder[slash_idx + 1 :].lstrip("/")
                if after_id.lower().startswith(("http://", "https://")):
                    candidate = after_id
                elif _ANY_SCHEME_RE.match(after_id):
                    break
                else:
                    candidate = f"https://{after_id}"
            else:
                candidate = f"https://{remainder}"

        validated = sanitize_enclosure_url(candidate)
        if validated is None or validated == current:
            break
        current = validated

    return current


@dataclass(frozen=True, slots=True)
class BoundedTranscriptResult:
    """Bounded, normalized transcript text, segments, counts, and truncation flag."""

    text: str
    segments: list[dict[str, Any]]
    word_count: int
    char_count: int
    segment_count: int
    truncated: bool


def bound_transcript_segments(
    raw_segments: Sequence[Mapping[str, Any]],
    *,
    max_segments: int,
    max_chars: int,
    max_json_bytes: int = MAX_TRANSCRIPT_SEGMENTS_JSON_BYTES,
) -> BoundedTranscriptResult:
    """Normalize and enforce segment count, char count, and <= 2 MiB JSONB bounds (S6)."""
    bounded: list[dict[str, Any]] = []
    text_parts: list[str] = []
    total_chars = 0
    truncated = False

    for idx, seg in enumerate(raw_segments):
        if idx >= max_segments:
            truncated = True
            break
        raw_text = _WHITESPACE_RE.sub(" ", str(seg.get("text") or "")).strip()
        if not raw_text:
            continue
        start_ms = max(0, int(seg.get("start_ms", 0)))
        end_ms = max(start_ms, int(seg.get("end_ms", start_ms)))
        raw_speaker = seg.get("speaker")
        speaker: str | None = None
        if isinstance(raw_speaker, str):
            sp_clean = _WHITESPACE_RE.sub(" ", raw_speaker).strip()
            if sp_clean:
                speaker = sp_clean[:120]

        prefix_len = 1 if text_parts else 0
        remaining = max_chars - total_chars - prefix_len
        if remaining <= 0:
            truncated = True
            break
        if len(raw_text) > remaining:
            raw_text = raw_text[:remaining].rstrip()
            truncated = True
            if not raw_text:
                break

        bounded.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": raw_text,
                "speaker": speaker,
            }
        )
        text_parts.append(raw_text)
        total_chars += prefix_len + len(raw_text)

    # Enforce serialized JSONB byte ceiling (S6) by popping trailing segments if needed
    while bounded:
        encoded = json.dumps(bounded, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) <= max_json_bytes:
            break
        bounded.pop()
        text_parts.pop()
        truncated = True

    full_text = " ".join(text_parts)
    word_count = len(full_text.split()) if full_text else 0
    return BoundedTranscriptResult(
        text=full_text,
        segments=bounded,
        word_count=word_count,
        char_count=len(full_text),
        segment_count=len(bounded),
        truncated=truncated,
    )


def detect_transcript_quality_flags(
    segments: Sequence[Mapping[str, Any]],
    *,
    word_count: int,
    audio_duration_s: float | None = None,
    no_speech_probs: Sequence[float | None] | None = None,
    truncated: bool = False,
) -> list[str]:
    """Detect Whisper hallucination loops, no-speech ratio, low density & truncation (FR-AUD-06)."""
    flags: list[str] = []

    norm_texts = [
        _ALNUM_NORM_RE.sub(" ", str(seg.get("text") or "").lower()).strip()
        for seg in segments
        if str(seg.get("text") or "").strip()
    ]
    if norm_texts:
        max_run = 1
        cur_run = 1
        immediate_repeats = 0
        for i in range(1, len(norm_texts)):
            cur = norm_texts[i]
            # II-07: Only count substantive phrases (>= 3 words or >= 15 chars) so natural
            # single-word backchannels ("Yeah.", "Right.") on clean episodes do not false-positive.
            is_substantive = bool(cur) and (len(cur.split()) >= 3 or len(cur) >= 15)
            if is_substantive and cur == norm_texts[i - 1]:
                cur_run += 1
                immediate_repeats += 1
                if cur_run > max_run:
                    max_run = cur_run
            else:
                cur_run = 1
        if max_run >= 4 or (
            len(norm_texts) >= 10 and (immediate_repeats / len(norm_texts)) >= 0.15
        ):
            flags.append("repeated_segment_loop")

    if no_speech_probs:
        valid_probs = [p for p in no_speech_probs if p is not None]
        if valid_probs:
            high_count = sum(1 for p in valid_probs if p >= 0.85)
            if (high_count / len(valid_probs)) > 0.50:
                flags.append("high_no_speech_ratio")

    if audio_duration_s is not None and audio_duration_s >= 60.0:
        wpm = word_count / (audio_duration_s / 60.0)
        if wpm < 20.0:
            flags.append("low_word_density")

    if truncated:
        flags.append("truncated")

    return flags


def compute_next_timestamp_map(
    entries: Sequence[Mapping[str, Any]],
) -> dict[str, int | None]:
    """Compute next strictly greater timestamp across all entries incl. sponsored (FR-AUD-07)."""
    all_timestamps = sorted(
        {int(e["timestamp_seconds"]) for e in entries if e.get("timestamp_seconds") is not None}
    )
    result: dict[str, int | None] = {}
    for e in entries:
        entry_id = str(e.get("entry_id") or "")
        ts = e.get("timestamp_seconds")
        if ts is None:
            result[entry_id] = None
            continue
        ts_int = int(ts)
        nxt: int | None = None
        for candidate in all_timestamps:
            if candidate > ts_int:
                nxt = candidate
                break
        result[entry_id] = nxt
    return result


def slice_transcript_window(
    segments: Sequence[Mapping[str, Any]],
    *,
    timestamp_seconds: int,
    next_timestamp_seconds: int | None,
    pad_seconds: int = 10,
    max_words: int = 900,
) -> str:
    """Slice [ts - pad, next_ts) transcript window bounded by max_words (FR-AUD-07, X-A4/X-A5)."""
    start_ms = max(0, (int(timestamp_seconds) - max(0, int(pad_seconds))) * 1000)
    end_ms = int(next_timestamp_seconds) * 1000 if next_timestamp_seconds is not None else None

    parts: list[str] = []
    words_used = 0
    for seg in segments:
        seg_start = int(seg.get("start_ms", 0))
        seg_end = int(seg.get("end_ms", seg_start))
        if seg_end <= start_ms:
            continue
        if end_ms is not None and seg_start >= end_ms:
            break
        raw_text = _WHITESPACE_RE.sub(" ", str(seg.get("text") or "")).strip()
        if not raw_text:
            continue
        speaker = seg.get("speaker")
        formatted = (
            f"{speaker}: {raw_text}" if isinstance(speaker, str) and speaker.strip() else raw_text
        )
        seg_words = formatted.split()
        if not seg_words:
            continue
        remaining = max_words - words_used
        if remaining <= 0:
            break
        if len(seg_words) > remaining:
            parts.append(" ".join(seg_words[:remaining]))
            words_used = max_words
            break
        parts.append(formatted)
        words_used += len(seg_words)

    return " ".join(parts).strip()
