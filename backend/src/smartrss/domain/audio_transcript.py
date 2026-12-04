"""Deterministic stdlib HTML parser for publisher-provided podcast transcripts (FR-AUD-03, DP-16).

Covers all three observed production layouts (Interconnects plain <p><strong>, <span>-wrapped,
Substack/Latent Space <b>M:SS</b>) in linear time using depth-capped stdlib HTMLParser (zero lxml,
S1/S5). Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

from smartrss.domain.audio import (
    MAX_TRANSCRIPT_SEGMENTS_JSON_BYTES,
    bound_transcript_segments,
)

MAX_PUBLISHER_HTML_CHARS = 1_048_576  # 1 MiB input cap (S5)
MAX_DOM_DEPTH = 128
MIN_PUBLISHER_SEGMENTS = 3

_WHITESPACE_RE = re.compile(r"\s+")
_HEADING_TRANSCRIPT_RE = re.compile(
    r"^(?:full\s+|episode\s+|podcast\s+)?transcript\b",
    re.IGNORECASE,
)
_POST_SECTION_STOP_RE = re.compile(
    r"^(?:subscribe|related\s+posts?|more\s+from|comments?|discussion|about\s+the\s+author|"
    r"recommended|popular\s+posts?|share\s+this|leave\s+a\s+comment)\b",
    re.IGNORECASE,
)

# Timestamp formats: H:MM:SS, HH:MM:SS, M:SS, MM:SS (optionally wrapped in [] or ())
_TS_PATTERN = r"(?:\[|\()?(\d{1,2}:\d{2}(?::\d{2})?)(?:\]|\))?"

# Style A/B: "00:00:00 Nathan Lambert:" or "[00:12:34] Speaker:" or "0:00"
_TS_THEN_SPEAKER_RE = re.compile(
    rf"^\s*{_TS_PATTERN}\s*(?:[-–—]\s*)?(?P<speaker>[^:\n]{{1,80}}?)?\s*:?\s*$"
)
# Style C: "Speaker Name (00:12:34):" or "Speaker Name [00:12:34]"
_SPEAKER_THEN_TS_RE = re.compile(
    r"^\s*(?P<speaker>[^(\[\n]{1,80}?)\s*(?:\(|\[)(\d{1,2}:\d{2}(?::\d{2})?)(?:\)|\])\s*:?\s*$"
)
# Inline fallback when timestamp+speaker is at start of block text without bold tag
_INLINE_PREFIX_RE = re.compile(
    rf"^\s*{_TS_PATTERN}\s+(?:(?P<speaker>[A-Z][A-Za-z0-9 .'\-]{{1,50}}):\s+)?(?P<body>.+)$"
)
# Inline fallback for "<p><span>Speaker</span> (<span>00:12:34</span>) body</p>" without bold tags
_INLINE_SPEAKER_THEN_TS_RE = re.compile(
    r"^\s*(?P<speaker>[A-Z][A-Za-z0-9 .'\-]{1,50}?)\s*(?:\(|\[)"
    r"(\d{1,2}:\d{2}(?::\d{2})?)(?:\)|\])\s*:?\s+(?P<body>.+)$"
)
_DISCLAIMER_RE = re.compile(
    r"^(?:automatically\s+transcribed|auto[- ]generated\s+transcript|transcript\s+edited\s+for|"
    r"this\s+transcript\s+was\s+(?:auto|machine|generated)|note:\s*this\s+transcript)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ParsedPublisherTranscript:
    """Validated publisher transcript ready for persistence in item_transcripts."""

    text: str
    segments: list[dict[str, Any]]
    word_count: int
    char_count: int
    segment_count: int
    quality_flags: list[str]
    audio_duration_s: float | None


@dataclass(slots=True)
class _HtmlBlock:
    tag: str  # h1..h6, p, div, li
    bold_prefix: str
    rest_text: str
    full_text: str
    is_italic_only: bool


def _parse_ts_to_ms(ts_str: str) -> int | None:
    parts = ts_str.split(":")
    try:
        if len(parts) == 2:
            mins, secs = int(parts[0]), int(parts[1])
            if secs >= 60:
                return None
            return (mins * 60 + secs) * 1000
        if len(parts) == 3:
            hours, mins, secs = int(parts[0]), int(parts[1]), int(parts[2])
            if mins >= 60 or secs >= 60:
                return None
            return (hours * 3600 + mins * 60 + secs) * 1000
    except ValueError:
        return None
    return None


def _clean_speaker(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = _WHITESPACE_RE.sub(" ", raw).strip(" :-–—|[]()")
    if not cleaned or len(cleaned) > 80:
        return None
    # Avoid treating full sentences as speaker names
    if len(cleaned.split()) > 6:
        return None
    return cleaned


class _TranscriptBlockParser(HTMLParser):
    """Depth-capped linear-time HTMLParser collecting headings and paragraph-level blocks."""

    _BLOCK_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote"})
    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
    _BOLD_TAGS = frozenset({"strong", "b"})
    _ITALIC_TAGS = frozenset({"em", "i"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[_HtmlBlock] = []
        self._depth = 0
        self._skip_depth = 0
        self._block_tag: str | None = None
        self._block_start_depth = 0
        self._bold_depth = 0
        self._italic_depth = 0
        self._seen_nonbold_text = False
        self._seen_nonitalic_text = False
        self._bold_prefix_parts: list[str] = []
        self._rest_parts: list[str] = []
        self._all_parts: list[str] = []

    def _flush_block(self) -> None:
        if self._block_tag is None:
            return
        bold_prefix = _WHITESPACE_RE.sub(" ", "".join(self._bold_prefix_parts)).strip()
        rest_text = _WHITESPACE_RE.sub(" ", "".join(self._rest_parts)).strip()
        full_text = _WHITESPACE_RE.sub(" ", "".join(self._all_parts)).strip()
        if full_text:
            self.blocks.append(
                _HtmlBlock(
                    tag=self._block_tag,
                    bold_prefix=bold_prefix,
                    rest_text=rest_text,
                    full_text=full_text,
                    is_italic_only=not self._seen_nonitalic_text,
                )
            )
        self._block_tag = None
        self._bold_depth = 0
        self._italic_depth = 0
        self._seen_nonbold_text = False
        self._seen_nonitalic_text = False
        self._bold_prefix_parts.clear()
        self._rest_parts.clear()
        self._all_parts.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._depth += 1
        if self._depth > MAX_DOM_DEPTH:
            return
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in self._BLOCK_TAGS:
            if self._block_tag is not None:
                self._flush_block()
            self._block_tag = t
            self._block_start_depth = self._depth
            return
        if self._block_tag is not None:
            if t == "br":
                # Treat <br> inside a paragraph as a separator so multi-line blocks split cleanly
                if self._all_parts:
                    tag_keep = self._block_tag
                    start_depth = self._block_start_depth
                    self._flush_block()
                    self._block_tag = tag_keep
                    self._block_start_depth = start_depth
            elif t in self._BOLD_TAGS:
                self._bold_depth += 1
            elif t in self._ITALIC_TAGS:
                self._italic_depth += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._depth <= MAX_DOM_DEPTH:
            if t in self._SKIP_TAGS and self._skip_depth > 0:
                self._skip_depth -= 1
            elif self._skip_depth == 0 and self._block_tag is not None:
                if t == self._block_tag and self._depth <= self._block_start_depth:
                    self._flush_block()
                elif t in self._BOLD_TAGS and self._bold_depth > 0:
                    self._bold_depth -= 1
                elif t in self._ITALIC_TAGS and self._italic_depth > 0:
                    self._italic_depth -= 1
        self._depth = max(0, self._depth - 1)

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or self._depth > MAX_DOM_DEPTH or self._block_tag is None:
            return
        if not data:
            return
        self._all_parts.append(data)
        has_visible = bool(data.strip())
        if has_visible and self._italic_depth == 0:
            self._seen_nonitalic_text = True
        if self._bold_depth > 0 and not self._seen_nonbold_text:
            self._bold_prefix_parts.append(data)
        else:
            if has_visible:
                self._seen_nonbold_text = True
            self._rest_parts.append(data)

    def close(self) -> None:
        self._flush_block()
        super().close()


def _is_transcript_heading(block: _HtmlBlock) -> bool:
    if block.tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
        text = block.full_text.strip(" :—–-")
        return len(text) <= 60 and bool(_HEADING_TRANSCRIPT_RE.match(text))
    # Standalone bold-only paragraph heading like <p><strong>Transcript</strong></p>
    if block.tag == "p" and block.bold_prefix and not block.rest_text:
        text = block.bold_prefix.strip(" :—–-")
        return len(text) <= 60 and bool(_HEADING_TRANSCRIPT_RE.match(text))
    return False


def _extract_segment_from_block(block: _HtmlBlock) -> tuple[int, str | None, str] | None:
    """Return (start_ms, speaker, body_text) if block starts with a valid timestamp marker."""
    if block.bold_prefix:
        m = _TS_THEN_SPEAKER_RE.match(block.bold_prefix)
        if m is not None:
            ms = _parse_ts_to_ms(m.group(1))
            if ms is not None:
                speaker = _clean_speaker(m.group("speaker"))
                body = block.rest_text.lstrip(" :-–—").strip()
                if body:
                    return ms, speaker, body

        m2 = _SPEAKER_THEN_TS_RE.match(block.bold_prefix)
        if m2 is not None:
            ms = _parse_ts_to_ms(m2.group(2))
            if ms is not None:
                speaker = _clean_speaker(m2.group("speaker"))
                body = block.rest_text.lstrip(" :-–—").strip()
                if body:
                    return ms, speaker, body

        # Handle "<p><strong>Speaker</strong> (00:12:34): text</p>" (ts at start of rest_text)
        if block.rest_text:
            m3 = re.match(rf"^\s*{_TS_PATTERN}\s*:?\s*(?P<body>.+)$", block.rest_text)
            if m3 is not None:
                ms = _parse_ts_to_ms(m3.group(1))
                if ms is not None:
                    speaker = _clean_speaker(block.bold_prefix)
                    body = m3.group("body").strip()
                    if body:
                        return ms, speaker, body

    # Fallback: plain text timestamp at start of paragraph
    m4 = _INLINE_PREFIX_RE.match(block.full_text)
    if m4 is not None:
        ms = _parse_ts_to_ms(m4.group(1))
        if ms is not None:
            speaker = _clean_speaker(m4.group("speaker"))
            body = m4.group("body").strip()
            if body:
                return ms, speaker, body

    # Fallback: "Speaker (HH:MM:SS) body" (e.g., <span>-wrapped speaker + timestamp)
    m5 = _INLINE_SPEAKER_THEN_TS_RE.match(block.full_text)
    if m5 is not None:
        ms = _parse_ts_to_ms(m5.group(2))
        if ms is not None:
            speaker = _clean_speaker(m5.group("speaker"))
            body = m5.group("body").strip()
            if body:
                return ms, speaker, body

    return None


def parse_publisher_transcript(
    html: str | None,
    *,
    min_words: int = 200,
    max_segments: int = 5000,
    max_chars: int = 400_000,
    max_json_bytes: int = MAX_TRANSCRIPT_SEGMENTS_JSON_BYTES,
) -> ParsedPublisherTranscript | None:
    """Parse a publisher-provided timestamped transcript from feed/page HTML (FR-AUD-03).

    Returns None when no transcript heading is present, fewer than 3 timestamped segments are
    found, timestamps go backwards (non-monotonic), or total word count is below min_words.
    """
    if not html or not html.strip():
        return None

    parser = _TranscriptBlockParser()
    parser.feed(html[:MAX_PUBLISHER_HTML_CHARS])
    parser.close()

    heading_idx: int | None = None
    for i, blk in enumerate(parser.blocks):
        if _is_transcript_heading(blk):
            heading_idx = i
            break
    if heading_idx is None:
        return None

    raw_entries: list[tuple[int, str | None, str]] = []
    for blk in parser.blocks[heading_idx + 1 :]:
        if blk.tag in ("h1", "h2") and _POST_SECTION_STOP_RE.match(blk.full_text):
            break
        if blk.tag in ("h1", "h2", "h3", "h4", "h5", "h6") and raw_entries:
            # Stop on a major post-transcript heading once we already parsed transcript content
            if blk.tag in ("h1", "h2"):
                break
            continue

        extracted = _extract_segment_from_block(blk)
        if extracted is not None:
            ms, speaker, body = extracted
            # Strictly monotonic timestamps (FR-AUD-03): reject entire transcript on backwards jump
            if raw_entries and ms < raw_entries[-1][0]:
                return None
            raw_entries.append((ms, speaker, body))
        elif raw_entries:
            # Continuation paragraph belonging to the previous speaker/timestamp
            if blk.is_italic_only and _DISCLAIMER_RE.match(blk.full_text):
                continue
            prev_ms, prev_speaker, prev_body = raw_entries[-1]
            raw_entries[-1] = (prev_ms, prev_speaker, f"{prev_body} {blk.full_text}".strip())
        else:
            # Preamble before first timestamp (e.g. italic disclaimer) — ignore
            continue

    if len(raw_entries) < MIN_PUBLISHER_SEGMENTS:
        return None

    raw_segments: list[dict[str, Any]] = []
    for idx, (start_ms, speaker, body) in enumerate(raw_entries):
        if idx + 1 < len(raw_entries):
            end_ms = max(start_ms, raw_entries[idx + 1][0])
        else:
            tail_words = len(body.split())
            end_ms = start_ms + max(5_000, tail_words * 400)
        raw_segments.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": body,
                "speaker": speaker,
            }
        )

    bounded = bound_transcript_segments(
        raw_segments,
        max_segments=max_segments,
        max_chars=max_chars,
        max_json_bytes=max_json_bytes,
    )
    if bounded.word_count < min_words or bounded.segment_count < MIN_PUBLISHER_SEGMENTS:
        return None

    flags = ["truncated"] if bounded.truncated else []
    audio_duration_s = (
        round(bounded.segments[-1]["end_ms"] / 1000.0, 2) if bounded.segments else None
    )
    return ParsedPublisherTranscript(
        text=bounded.text,
        segments=bounded.segments,
        word_count=bounded.word_count,
        char_count=bounded.char_count,
        segment_count=bounded.segment_count,
        quality_flags=flags,
        audio_duration_s=audio_duration_s,
    )
