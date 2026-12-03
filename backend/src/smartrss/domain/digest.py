"""Pure deterministic digest/podcast entry extraction, teaser detection & coverage (1h).

Zero network I/O, zero database access, zero lxml usage (uses linear-time depth-capped stdlib
HTMLParser per S1/S5).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from typing import Any, Literal, Protocol
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from smartrss.domain.audio import (
    MAX_ENCLOSURE_URL_CHARS as MAX_ENCLOSURE_URL_CHARS,
)
from smartrss.domain.audio import (
    MIN_TRANSCRIPT_WINDOW_WORDS,
    slice_transcript_window,
)
from smartrss.domain.audio import (
    sanitize_enclosure_url as sanitize_enclosure_url,
)
from smartrss.domain.clustering import (
    MAX_MODEL_KEY_LEN,
    MAX_THRESHOLD,
    MAX_THRESHOLD_ENTRIES,
    MIN_THRESHOLD,
)
from smartrss.domain.url_canon import (
    TRACKING_PARAM_NAMES,
    TRACKING_PARAM_PREFIXES,
    canonicalize_url,
)

ContentKind = Literal["article", "digest", "podcast"]
SuggestedContentKind = Literal["digest", "podcast"]
TextSourceKind = Literal["feed_html", "page_html", "captured_links", "transcript"]
GistSourceKind = Literal["llm_batch", "dig_deeper", "transcript"]
DigestTeaserKind = Literal["paid_paywall", "feed_teaser"]
CoverageMatchType = Literal["exact_url", "embedding"]

VALID_CONTENT_KINDS: tuple[str, ...] = ("article", "digest", "podcast")
CONTENT_KIND_RANK: dict[str, int] = {
    "article": 1,
    "digest": 2,
    "podcast": 3,
}

MAX_DIGEST_HTML_PARSE_CHARS = 512 * 1024
MAX_DOM_DEPTH = 128
MAX_DIGEST_ENTRIES_PER_ITEM = 80
MAX_DIGEST_LINKS_PER_ENTRY = 8
MAX_DIGEST_ENTRIES_SERIALIZED_BYTES = 131_072  # 128 KiB (S6)
MAX_ALSO_IN_FEEDS_PER_ENTRY = 3
MAX_SECTION_CHARS = 120
MAX_HEADLINE_CHARS = 300
MAX_EXCERPT_CHARS = 400
MAX_ANCHOR_CHARS = 160
MAX_ENCLOSURE_TYPE_CHARS = 128
MIN_NARRATIVE_CHARS = 180
MIN_LINK_ONLY_ANCHOR_CHARS = 25

DIGEST_COVERAGE_LOOKBACK_DAYS = 8
DIGEST_COVERAGE_LOOKAHEAD_DAYS = 2
DIGEST_COVERAGE_REFRESH_DELAYS_HOURS: tuple[int, ...] = (12, 48)
DIGEST_EMBED_BATCH_SIZE = 32
DIGEST_LLM_BATCH_SIZE = 12

DEFAULT_DIGEST_COVERAGE_THRESHOLDS: dict[str, float] = {
    "nomic-embed-text:latest": 0.88,
    "nomic-embed-text": 0.88,
    "qwen3-embedding:8b-q8_0": 0.80,
    "qwen3-embedding": 0.80,
    "default": 0.88,
}

_DIGEST_TOKEN_PARAM_NAMES: frozenset[str] = frozenset(
    {
        "triedredirect",
        "accesstoken",
        "access_token",
        "auth_token",
        "email_token",
        "subscriber_token",
        "jwt",
        "_bhlid",
        "isfreemail",
    }
)
_SUBSTACK_R_COMPANION_PARAMS: frozenset[str] = frozenset({"isfreemail", "triedredirect"})
_SPONSOR_UTM_KEYS: frozenset[str] = frozenset({"utm_medium", "utm_content", "utm_campaign"})
_SPONSOR_UTM_RE = re.compile(r"(sponsor|partner|promo|advert)", re.IGNORECASE)

_TS_RE = re.compile(r"^\(?(\d{1,2}:\d{2}(?::\d{2})?)\)?\s+")
_SPONSOR_MARKER_RE = re.compile(
    r"^(sponsored by\b|from our partners\b|(a )?thank(s| you) to our (current )?sponsors|"
    r"together with\b|presented by\b|brought to you by\b|"
    r"partner spotlight\b|in partnership with\b)",
    re.IGNORECASE,
)
_SPONSOR_INLINE_RE = re.compile(
    r"(\((sponsor|sponsored|partner)\)|\[(sponsored|ad)\]|—\s*sponsor\b)",
    re.IGNORECASE,
)
_LEADING_ASTERISK_RE = re.compile(r"^\*\s*\S")
_BOILERPLATE_TEXT_RE = re.compile(
    r"(unsubscribe|update your preferences|view (this|it) in (your )?browser|"
    r"sign up for it here|advertise to|fill out the poll|share this|subscribe now|"
    r"request it here|click here!?$|read more$|read online)",
    re.IGNORECASE,
)
_TIMESTAMP_SKIP_RE = re.compile(
    r"^(intro|news preview|sponsors?\b|ad break|response to listener|outro|conclusion)",
    re.IGNORECASE,
)
_FEED_TRUNCATION_ANCHOR_RE = re.compile(
    r"^(read more|continue reading|read the full (post|story|issue|article)|view full post)\b",
    re.IGNORECASE,
)
_EXPLICIT_FEED_PAYWALL_RE = re.compile(
    r"(this post is for paid subscribers|this post is for paying subscribers|"
    r"continue reading this post for free|claim my free post|"
    r"subscribe to continue reading|members only)",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_FIRST_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9‘“'\"(])")

_BOILERPLATE_HOSTS: frozenset[str] = frozenset(
    {
        "substack.com",
        "beehiiv.com",
        "typeform.com",
        "twitter.com",
        "x.com",
        "facebook.com",
        "linkedin.com",
        "instagram.com",
        "spotify.com",
        "podcasts.apple.com",
        "link.chtbl.com",
    }
)
_MULTI_TENANT_PLATFORMS: tuple[str, ...] = (
    "substack.com",
    "beehiiv.com",
    "medium.com",
    "github.io",
    "wordpress.com",
    "blogspot.com",
    "ghost.io",
    "buttondown.email",
    "buttondown.com",
)
_TWO_PART_PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    {
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "com.au",
        "org.au",
        "net.au",
        "co.nz",
        "co.jp",
        "co.kr",
        "com.br",
        "com.mx",
        "com.sg",
        "com.hk",
        "co.in",
        "co.za",
    }
)
_SKIP_HTML_SUBTREES: frozenset[str] = frozenset(
    {"script", "style", "noscript", "iframe", "svg", "nav", "header", "footer", "aside", "template"}
)
_HEADING_TAGS: frozenset[str] = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_VOID_TAGS: frozenset[str] = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_AUDIO_EXTENSIONS: tuple[str, ...] = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac")


def _clean_text(text: str | None) -> str:
    if not text:
        return ""
    return _WHITESPACE_RE.sub(" ", _CONTROL_CHARS_RE.sub(" ", text)).strip()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _host_no_www(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _effective_site_key(host: str) -> str:
    """Return site identity key for publisher self-link filtering (HD-08).

    Multi-tenant publishing platforms compare full hostname so links to *other*
    publications on the same platform are preserved; standalone domains compare
    their registrable root domain (preserving common two-part public suffixes).
    """
    cleaned = host.lower().strip(".")
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    if not cleaned:
        return ""
    for platform in _MULTI_TENANT_PLATFORMS:
        if cleaned == platform or cleaned.endswith("." + platform):
            return cleaned
    parts = cleaned.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_PART_PUBLIC_SUFFIXES:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return cleaned


def has_sponsor_utm(raw_url: str) -> bool:
    """Return True if pre-stripped URL query contains sponsor/partner UTM parameters."""
    try:
        parts = urlsplit(raw_url.strip())
    except ValueError:
        return False
    for key, val in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in _SPONSOR_UTM_KEYS and _SPONSOR_UTM_RE.search(val):
            return True
    return False


def sanitize_digest_link_url(
    raw_url: str, *, base_url: str | None = None
) -> tuple[str, str] | None:
    """Validate & strip tracking/subscriber-token query params case-insensitively (S3, S4, HD-10).

    Returns `(clean_display_url, canonical_url)` or `None` if invalid/non-HTTP(S).
    """
    raw = raw_url.strip()
    if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    resolved = urljoin(base_url, raw) if base_url else raw
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in resolved):
        return None
    try:
        parts = urlsplit(resolved)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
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

    raw_params = parse_qsl(parts.query, keep_blank_values=True)
    lowered_keys = {k.lower() for k, _ in raw_params}
    strip_substack_r = bool(lowered_keys & _SUBSTACK_R_COMPANION_PARAMS)

    kept_params: list[tuple[str, str]] = []
    for key, val in raw_params:
        kl = key.lower()
        if kl in TRACKING_PARAM_NAMES or kl in _DIGEST_TOKEN_PARAM_NAMES:
            continue
        if any(kl.startswith(prefix) for prefix in TRACKING_PARAM_PREFIXES):
            continue
        if kl == "r" and strip_substack_r:
            continue
        kept_params.append((key, val))

    path = parts.path or "/"
    clean_query = urlencode(kept_params, doseq=True)
    clean_url = urlunsplit((scheme, netloc, path, clean_query, ""))
    try:
        canon = canonicalize_url(clean_url)
    except ValueError:
        return None
    return clean_url, canon


# sanitize_enclosure_url is defined in smartrss.domain.audio and re-exported above.


def is_audio_enclosure(url: str, mime_type: str | None) -> bool:
    """Return True if an RSS enclosure represents podcast audio."""
    norm_type = (mime_type or "").split(";", 1)[0].strip().lower()
    if norm_type.startswith("audio/"):
        return True
    if norm_type and norm_type != "application/octet-stream":
        return False
    try:
        path = (urlsplit(url).path or "").lower()
    except ValueError:
        return False
    return any(path.endswith(ext) for ext in _AUDIO_EXTENSIONS)


def parse_timestamp_seconds(ts: str) -> int | None:
    """Parse 'HH:MM:SS' or 'MM:SS' into total non-negative integer seconds."""
    parts = ts.strip().split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if any(n < 0 for n in nums):
        return None
    if len(nums) == 2:
        mins, secs = nums
        if secs >= 60:
            return None
        return mins * 60 + secs
    hrs, mins, secs = nums
    if mins >= 60 or secs >= 60:
        return None
    return hrs * 3600 + mins * 60 + secs


@dataclass(frozen=True, slots=True)
class DigestEntryLink:
    """Exact sanitized editorial link belonging to a digest entry."""

    url: str
    canonical_url: str
    domain: str
    anchor: str
    sponsor_utm: bool = False

    def to_dict(self) -> dict[str, str]:
        return {
            "url": self.url,
            "canonical_url": self.canonical_url,
            "domain": self.domain,
            "anchor": self.anchor,
        }


@dataclass(frozen=True, slots=True)
class DigestEntryDraft:
    """Deterministic sub-story extracted from a digest or podcast item (FR-DIG-02, FR-DIG-08)."""

    entry_id: str
    ordinal: int
    section: str | None
    headline: str
    source_excerpt: str
    links: tuple[DigestEntryLink, ...]
    timestamp: str | None = None
    timestamp_seconds: int | None = None
    sponsored: bool = False
    text_source: TextSourceKind = "feed_html"
    transcript_window: str | None = None  # Transient LLM input only; never stored in JSONB (S6)

    def to_storage_dict(
        self,
        *,
        gist: str | None = None,
        relevance_tier: int | None = None,
        relevance_rationale: str | None = None,
        gist_source: GistSourceKind | None = None,
        research_context: str | None = None,
        also_in_feeds: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "ordinal": self.ordinal,
            "section": self.section,
            "headline": self.headline,
            "source_excerpt": self.source_excerpt,
            "gist": gist,
            "relevance_tier": relevance_tier,
            "relevance_rationale": relevance_rationale,
            "links": [link.to_dict() for link in self.links],
            "timestamp": self.timestamp,
            "timestamp_seconds": self.timestamp_seconds,
            "sponsored": self.sponsored,
            "text_source": self.text_source,
            "gist_source": gist_source,
            "research_context": research_context,
            "also_in_feeds": [dict(m) for m in also_in_feeds],
        }


@dataclass(frozen=True, slots=True)
class DigestSourceContext:
    """Input bundle supplied to pluggable DigestTextSource implementations (FR-DIG-08)."""

    item_url: str
    content_kind: Literal["digest", "podcast"]
    raw_summary: str | None
    extracted_html: str | None = None
    extracted_links: Sequence[Mapping[str, str]] = ()
    page_paywall_detected: bool = False
    enclosure_url: str | None = None
    transcript_segments: Sequence[Mapping[str, Any]] | None = None
    transcript_window_pad_seconds: int = 10
    transcript_window_max_words: int = 900


@dataclass(frozen=True, slots=True)
class DigestExtractionResult:
    """Output of deterministic entry extraction + teaser/paywall classification."""

    entries: tuple[DigestEntryDraft, ...]
    chosen_source: TextSourceKind | Literal["none"]
    teaser_kind: DigestTeaserKind | None = None


class DigestTextSource(Protocol):
    """Pluggable entry text source protocol (show notes/HTML/links in 1h; transcript in 1i)."""

    source_name: TextSourceKind

    def extract_entries(self, ctx: DigestSourceContext) -> list[DigestEntryDraft]: ...

    def enrich_entry_text(
        self,
        entries: list[DigestEntryDraft],
        ctx: DigestSourceContext,
    ) -> list[DigestEntryDraft]: ...


class TranscriptDigestSource:
    """1i DigestTextSource attaching transient [ts - pad, next_ts) transcript windows."""

    source_name: TextSourceKind = "transcript"

    def extract_entries(self, ctx: DigestSourceContext) -> list[DigestEntryDraft]:
        # Entry boundaries come from show notes in 1i (whole-episode chaptering deferred to 1j)
        return []

    def enrich_entry_text(
        self,
        entries: list[DigestEntryDraft],
        ctx: DigestSourceContext,
    ) -> list[DigestEntryDraft]:
        segments = ctx.transcript_segments
        if not segments or not entries:
            return entries

        # Sponsor boundary rule: next_ts considers ALL entries (including sponsored, FR-AUD-07)
        all_ts = sorted(
            {int(e.timestamp_seconds) for e in entries if e.timestamp_seconds is not None}
        )
        enriched: list[DigestEntryDraft] = []
        for entry in entries:
            if entry.sponsored or entry.timestamp_seconds is None:
                enriched.append(entry)
                continue
            ts = int(entry.timestamp_seconds)
            next_ts = next((cand for cand in all_ts if cand > ts), None)
            window = slice_transcript_window(
                segments,
                timestamp_seconds=ts,
                next_timestamp_seconds=next_ts,
                pad_seconds=ctx.transcript_window_pad_seconds,
                max_words=ctx.transcript_window_max_words,
            )
            if len(window.split()) >= MIN_TRANSCRIPT_WINDOW_WORDS:
                next_excerpt = entry.source_excerpt
                if not next_excerpt or not next_excerpt.strip():
                    next_excerpt = window[:MAX_EXCERPT_CHARS].rstrip()
                enriched.append(
                    replace(
                        entry,
                        source_excerpt=next_excerpt,
                        text_source="transcript",
                        transcript_window=window,
                    )
                )
            else:
                enriched.append(entry)
        return enriched


@dataclass(slots=True)
class _HtmlBlock:
    tag: str
    text: str
    links: list[DigestEntryLink]
    lead_link: bool = False
    timestamp: str | None = None
    timestamp_seconds: int | None = None
    has_leading_asterisk: bool = False

    @property
    def is_heading(self) -> bool:
        return self.tag in _HEADING_TAGS


@dataclass(slots=True)
class _OpenFrame:
    tag: str
    depth: int
    text_parts: list[str] = field(default_factory=list)
    links: list[DigestEntryLink] = field(default_factory=list)
    # Pending active <a> state inside this block
    in_anchor: bool = False
    anchor_href: str = ""
    anchor_parts: list[str] = field(default_factory=list)
    # For <li> wrapper that contains nested <ul>/<ol>
    has_nested_list: bool = False
    emitted_label: bool = False


class _DigestBlockHTMLParser(HTMLParser):
    """Linear-time, non-recursive depth-capped HTML block walker (S1, S5)."""

    def __init__(self, *, base_url: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._depth = 0
        self._skip_depth = 0
        self._tag_stack: list[str] = []
        self._frames: list[_OpenFrame] = []
        self.blocks: list[_HtmlBlock] = []

    def _current_block_frame(self) -> _OpenFrame | None:
        return self._frames[-1] if self._frames else None

    def _inside_li(self) -> bool:
        return any(f.tag == "li" for f in self._frames)

    def _emit_frame(self, frame: _OpenFrame, *, as_label: bool = False) -> None:
        if frame.in_anchor:
            self._close_anchor_on(frame)
        raw_text = "".join(frame.text_parts)
        text = _clean_text(raw_text)
        if not text:
            return
        if as_label:
            self.blocks.append(_HtmlBlock("label", text, []))
            return
        ts_match = _TS_RE.match(text)
        ts_str = ts_match.group(1) if ts_match else None
        ts_sec = parse_timestamp_seconds(ts_str) if ts_str else None
        body = text[ts_match.end() :] if ts_match else text
        has_asterisk = bool(_LEADING_ASTERISK_RE.match(body))
        body_no_star = body.lstrip("* ").strip() if has_asterisk else body
        lead = False
        if frame.links and frame.links[0].anchor:
            probe = frame.links[0].anchor[:40]
            pos = body_no_star.find(probe)
            lead = 0 <= pos <= 3
        self.blocks.append(
            _HtmlBlock(
                tag=frame.tag,
                text=text,
                links=frame.links,
                lead_link=lead,
                timestamp=ts_str,
                timestamp_seconds=ts_sec,
                has_leading_asterisk=has_asterisk,
            )
        )

    def _close_anchor_on(self, frame: _OpenFrame) -> None:
        href = frame.anchor_href
        anchor = _clean_text("".join(frame.anchor_parts))[:MAX_ANCHOR_CHARS]
        frame.in_anchor = False
        frame.anchor_href = ""
        frame.anchor_parts = []
        if not href:
            return
        sponsor_utm = has_sponsor_utm(href)
        sanitized = sanitize_digest_link_url(href, base_url=self._base_url)
        if sanitized is None:
            return
        clean_url, canon_url = sanitized
        frame.links.append(
            DigestEntryLink(
                url=clean_url,
                canonical_url=canon_url,
                domain=_host_no_www(clean_url),
                anchor=anchor,
                sponsor_utm=sponsor_utm,
            )
        )

    def _close_frames_down_to(self, target_tag: str) -> None:
        for idx in range(len(self._frames) - 1, -1, -1):
            if self._frames[idx].tag == target_tag:
                while len(self._frames) > idx:
                    frame = self._frames.pop()
                    if not frame.emitted_label:
                        self._emit_frame(frame)
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tl = tag.lower()
        is_void = tl in _VOID_TAGS
        if self._skip_depth > 0:
            if not is_void:
                self._skip_depth += 1
            return
        if tl in _SKIP_HTML_SUBTREES:
            if not is_void:
                self._skip_depth = 1
            return

        if not is_void:
            self._depth += 1
            self._tag_stack.append(tl)
        if self._depth > MAX_DOM_DEPTH:
            return

        if tl == "hr":
            self.blocks.append(_HtmlBlock("hr", "", []))
            return
        if tl == "br":
            cur = self._current_block_frame()
            if cur is not None:
                cur.text_parts.append(" ")
                if cur.in_anchor:
                    cur.anchor_parts.append(" ")
            return

        if tl in ("ul", "ol"):
            # If directly inside an open <li>, emit that <li>'s label prefix now before nested list
            cur = self._current_block_frame()
            if cur is not None and cur.tag == "li" and not cur.emitted_label:
                cur.has_nested_list = True
                cur.emitted_label = True
                self._emit_frame(cur, as_label=True)
            return

        if tl in _HEADING_TAGS:
            # Headings do not nest inside headings or paragraphs
            if self._frames and self._frames[-1].tag in (*_HEADING_TAGS, "p"):
                prev = self._frames.pop()
                self._emit_frame(prev)
            self._frames.append(_OpenFrame(tag=tl, depth=self._depth))
            return

        if tl == "p":
            if self._inside_li():
                # Enclosing <li> is the block; add space separator
                cur = self._current_block_frame()
                if cur is not None and cur.text_parts:
                    cur.text_parts.append(" ")
                return
            if self._frames and self._frames[-1].tag == "p":
                prev = self._frames.pop()
                self._emit_frame(prev)
            self._frames.append(_OpenFrame(tag="p", depth=self._depth))
            return

        if tl == "li":
            # Implicitly close an immediately preceding sibling <li> at same list level
            if (
                self._frames
                and self._frames[-1].tag == "li"
                and not self._frames[-1].has_nested_list
            ):
                prev = self._frames.pop()
                if not prev.emitted_label:
                    self._emit_frame(prev)
            self._frames.append(_OpenFrame(tag="li", depth=self._depth))
            return

        if tl == "a":
            cur = self._current_block_frame()
            if cur is not None and not cur.emitted_label:
                if cur.in_anchor:
                    self._close_anchor_on(cur)
                href = ""
                for k, v in attrs:
                    if k.lower() == "href" and v:
                        href = v.strip()
                        break
                if href:
                    cur.in_anchor = True
                    cur.anchor_href = href
                    cur.anchor_parts = []

    def handle_endtag(self, tag: str) -> None:
        tl = tag.lower()
        if self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if tl in _VOID_TAGS:
            return
        if self._tag_stack:
            self._tag_stack.pop()
            self._depth = max(0, self._depth - 1)
        if self._depth >= MAX_DOM_DEPTH:
            return

        if tl == "a":
            cur = self._current_block_frame()
            if cur is not None and cur.in_anchor:
                self._close_anchor_on(cur)
            return

        if tl in _HEADING_TAGS or tl in ("p", "li"):
            if tl == "p" and self._inside_li():
                return
            self._close_frames_down_to(tl)

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or self._depth > MAX_DOM_DEPTH or not data:
            return
        cur = self._current_block_frame()
        if cur is not None and not cur.emitted_label:
            cur.text_parts.append(data)
            if cur.in_anchor:
                cur.anchor_parts.append(data)

    def finalize(self) -> list[_HtmlBlock]:
        while self._frames:
            frame = self._frames.pop(0)
            if not frame.emitted_label:
                self._emit_frame(frame)
        # Promote short unlinked <li> followed by timestamped blocks to 'label' (podcast categories)
        for idx, block in enumerate(self.blocks):
            if (
                block.tag == "li"
                and not block.links
                and not block.timestamp
                and len(block.text) <= 60
                and any(b.timestamp for b in self.blocks[idx + 1 : idx + 4])
            ):
                block.tag = "label"
        return self.blocks


def _parse_html_blocks(raw_html: str, *, base_url: str | None) -> list[_HtmlBlock]:
    if not raw_html:
        return []
    bounded = raw_html[:MAX_DIGEST_HTML_PARSE_CHARS]
    parser = _DigestBlockHTMLParser(base_url=base_url)
    parser.feed(bounded)
    parser.close()
    return parser.finalize()


def is_boilerplate_link(link: DigestEntryLink, item_host: str) -> bool:
    """Return True for self-links, social/platform boilerplate hosts, or boilerplate CTA text."""
    host = link.domain
    if not host:
        return True
    item_key = _effective_site_key(item_host)
    link_key = _effective_site_key(host)
    if item_key and link_key == item_key:
        return True
    if host in _BOILERPLATE_HOSTS:
        return True
    if any(
        host.endswith("." + h)
        for h in (
            "typeform.com",
            "twitter.com",
            "x.com",
            "facebook.com",
            "linkedin.com",
            "instagram.com",
            "spotify.com",
            "podcasts.apple.com",
            "link.chtbl.com",
        )
    ):
        return True
    return bool(_BOILERPLATE_TEXT_RE.search(link.anchor))


def _first_sentence(text: str) -> tuple[str, str]:
    match = _FIRST_SENTENCE_RE.search(text)
    if not match or match.start() > 220:
        return text, ""
    return text[: match.start()].strip(), text[match.end() :].strip()


def _choose_lead_headline(
    block_text: str,
    anchor: str,
    *,
    lead_link: bool,
) -> tuple[str, str]:
    """Select headline + excerpt, avoiding weak short partial-phrase anchors (X-1 fix)."""
    clean_body = block_text.lstrip("* ").strip()
    head, rest = _first_sentence(clean_body)
    clean_anchor = anchor.rstrip("* ").strip()
    if lead_link and clean_anchor and len(clean_anchor) >= 20:
        idx = clean_body.find(clean_anchor)
        after = clean_body[idx + len(clean_anchor) :] if idx >= 0 else ""
        after_stripped = after.lstrip("* ")
        has_delim = bool(after_stripped) and after_stripped[0] in (":", "—", "–", "-", "|", "(")
        covers_sentence = len(clean_anchor) >= int(0.65 * max(1, len(head)))
        if has_delim or covers_sentence:
            headline = clean_anchor.rstrip(".")
            remainder = after_stripped.lstrip(" .:—–-|")
            return headline, remainder
    return head, rest


def _is_story_heading(blocks: list[_HtmlBlock], i: int) -> bool:
    for nxt in blocks[i + 1 : i + 4]:
        if nxt.is_heading or nxt.tag == "hr":
            return False
        if nxt.tag == "p" and nxt.text.lower().startswith("sources"):
            return True
        if nxt.tag == "p":
            if nxt.lead_link:
                return False
            return len(nxt.text) >= MIN_NARRATIVE_CHARS
        if nxt.tag in ("li", "label"):
            return False
    return False


@dataclass(slots=True)
class _WorkingEntry:
    section: str | None
    headline: str
    excerpt: str = ""
    timestamp: str | None = None
    timestamp_seconds: int | None = None
    sponsored: bool = False
    kind: str = ""
    links: list[DigestEntryLink] = field(default_factory=list)


def _dedupe_entry_links(links: Sequence[DigestEntryLink]) -> tuple[DigestEntryLink, ...]:
    seen: set[str] = set()
    out: list[DigestEntryLink] = []
    for link in links:
        if link.canonical_url in seen:
            continue
        seen.add(link.canonical_url)
        out.append(link)
        if len(out) >= MAX_DIGEST_LINKS_PER_ENTRY:
            break
    return tuple(out)


def _finalize_working_entries(
    raw_entries: Sequence[_WorkingEntry],
    *,
    text_source: TextSourceKind,
) -> list[DigestEntryDraft]:
    """Apply link dedup, caps, and stable collision-safe entry_id derivation."""
    # Prefer editorial entries over trailing sponsor entries if > MAX_DIGEST_ENTRIES_PER_ITEM
    filtered = [e for e in raw_entries if e.links or (e.kind == "story-heading" and e.excerpt)]
    if len(filtered) > MAX_DIGEST_ENTRIES_PER_ITEM:
        editorial = [e for e in filtered if not e.sponsored]
        sponsored = [e for e in filtered if e.sponsored]
        if len(editorial) >= MAX_DIGEST_ENTRIES_PER_ITEM:
            selected = editorial[:MAX_DIGEST_ENTRIES_PER_ITEM]
        else:
            keep_spon = MAX_DIGEST_ENTRIES_PER_ITEM - len(editorial)
            keep_ids = {id(e) for e in editorial} | {id(e) for e in sponsored[:keep_spon]}
            selected = [e for e in filtered if id(e) in keep_ids]
    else:
        selected = filtered

    basis_counts: dict[str, int] = {}
    drafts: list[DigestEntryDraft] = []
    for ordinal, entry in enumerate(selected):
        deduped_links = _dedupe_entry_links(entry.links)
        section = (
            _truncate(_clean_text(entry.section), MAX_SECTION_CHARS) if entry.section else None
        )
        headline = _truncate(_clean_text(entry.headline), MAX_HEADLINE_CHARS)
        excerpt = _truncate(_clean_text(entry.excerpt), MAX_EXCERPT_CHARS)
        norm_sec = (section or "").lower()
        if deduped_links:
            canon_sorted = sorted({lk.canonical_url for lk in deduped_links})
            base_basis = "\n".join([norm_sec, *canon_sorted])
        else:
            base_basis = f"{norm_sec}\n{headline.lower()}"
        occ = basis_counts.get(base_basis, 0) + 1
        basis_counts[base_basis] = occ
        final_basis = base_basis if occ == 1 else f"{base_basis}\n#{occ}"
        entry_id = hashlib.sha256(final_basis.encode("utf-8")).hexdigest()[:16]
        drafts.append(
            DigestEntryDraft(
                entry_id=entry_id,
                ordinal=ordinal,
                section=section,
                headline=headline,
                source_excerpt=excerpt,
                links=deduped_links,
                timestamp=entry.timestamp,
                timestamp_seconds=entry.timestamp_seconds,
                sponsored=entry.sponsored,
                text_source=text_source,
            )
        )
    return drafts


def split_blocks_to_entries(
    blocks: list[_HtmlBlock],
    *,
    item_url: str,
    text_source: TextSourceKind = "feed_html",
) -> list[DigestEntryDraft]:
    """Run the deterministic block-to-entry state machine (FR-DIG-02, X-1 + fixes)."""
    item_host = _host_no_www(item_url)
    entries: list[_WorkingEntry] = []
    section: str | None = None
    current: _WorkingEntry | None = None
    current_from_heading = False
    sponsor = False
    sponsor_heading_seen = False
    sponsor_list = False

    def editorial(links: Sequence[DigestEntryLink]) -> list[DigestEntryLink]:
        return [link for link in links if not is_boilerplate_link(link, item_host)]

    for i, block in enumerate(blocks):
        if block.tag == "hr":
            sponsor = sponsor_heading_seen = sponsor_list = False
            current = None
            continue
        if _SPONSOR_MARKER_RE.match(block.text):
            sponsor = True
            sponsor_heading_seen = False
            sponsor_list = block.text.rstrip().endswith(":")
            current = None
            continue
        if block.is_heading:
            if sponsor and not sponsor_list:
                if sponsor_heading_seen:
                    sponsor = False
                else:
                    sponsor_heading_seen = True
                    continue
            else:
                sponsor = sponsor_list = False
        if sponsor_list and (block.tag in ("p", "label") or block.is_heading):
            sponsor = sponsor_list = False

        if block.is_heading:
            if _is_story_heading(blocks, i):
                current = _WorkingEntry(
                    section=section,
                    headline=block.text,
                    kind="story-heading",
                    sponsored=sponsor,
                )
                current_from_heading = True
                entries.append(current)
            else:
                section = block.text
                current = None
            continue

        if block.tag == "label":
            if not _TIMESTAMP_SKIP_RE.match(block.text):
                section = block.text
            current = None
            continue

        links = editorial(block.links)
        if block.tag == "p" and block.text.lower().startswith("sources"):
            continue

        if block.timestamp:
            body = _TS_RE.sub("", block.text).strip()
            if _TIMESTAMP_SKIP_RE.match(body):
                continue
            headline = body
            if block.links and block.links[0].anchor:
                headline = block.links[0].anchor
            is_spon = (
                sponsor
                or bool(_SPONSOR_INLINE_RE.search(block.text))
                or any(lk.sponsor_utm for lk in links)
            )
            entries.append(
                _WorkingEntry(
                    section=section,
                    headline=headline,
                    timestamp=block.timestamp,
                    timestamp_seconds=block.timestamp_seconds,
                    links=links,
                    kind="timestamp",
                    sponsored=is_spon,
                )
            )
            current = None
            continue

        if sponsor:
            if links:
                head, _ = _first_sentence(block.text)
                entries.append(
                    _WorkingEntry(
                        section=section,
                        headline=head[:120],
                        links=links,
                        kind="sponsor",
                        sponsored=True,
                    )
                )
            continue

        if current is not None and current_from_heading:
            current.links.extend(links)
            if not current.excerpt and block.tag == "p" and len(block.text) >= 60:
                current.excerpt = block.text
            continue

        if not links:
            continue
        if _BOILERPLATE_TEXT_RE.search(block.text) and len(block.text) < 200:
            continue

        if (
            block.tag == "li"
            and current is not None
            and not current_from_heading
            and current.kind == "lead-paragraph"
        ):
            current.links.extend(links)
            continue

        if (block.tag == "p" and block.lead_link) or block.tag == "li":
            anchor = block.links[0].anchor if block.links else ""
            headline, rest = _choose_lead_headline(
                block.text,
                anchor,
                lead_link=block.lead_link,
            )
            is_spon = (
                block.has_leading_asterisk
                or anchor.endswith("*")
                or bool(_SPONSOR_INLINE_RE.search(block.text))
                or any(lk.sponsor_utm for lk in links)
            )
            current = _WorkingEntry(
                section=section,
                headline=headline,
                excerpt=rest,
                links=links,
                kind="lead-paragraph" if block.tag == "p" else "list-item",
                sponsored=is_spon,
            )
            current_from_heading = False
            entries.append(current)

    return _finalize_working_entries(entries, text_source=text_source)


def split_html_to_entries(
    raw_html: str,
    *,
    item_url: str,
    text_source: TextSourceKind = "feed_html",
) -> list[DigestEntryDraft]:
    """Parse HTML via depth-capped stdlib HTMLParser and split into entries."""
    blocks = _parse_html_blocks(raw_html, base_url=item_url)
    return split_blocks_to_entries(blocks, item_url=item_url, text_source=text_source)


def split_links_to_entries(
    extracted_links: Sequence[Mapping[str, str]],
    *,
    item_url: str,
) -> list[DigestEntryDraft]:
    """Build entries from captured extracted_links (TLDR-style link-only feeds)."""
    item_host = _host_no_www(item_url)
    working: list[_WorkingEntry] = []
    for raw in extracted_links:
        raw_url = str(raw.get("url") or "").strip()
        anchor = _clean_text(str(raw.get("anchor_text") or ""))[:MAX_ANCHOR_CHARS]
        if not raw_url or len(anchor) < MIN_LINK_ONLY_ANCHOR_CHARS:
            continue
        spon_utm = has_sponsor_utm(raw_url)
        sanitized = sanitize_digest_link_url(raw_url, base_url=item_url)
        if sanitized is None:
            continue
        clean_url, canon_url = sanitized
        link = DigestEntryLink(
            url=clean_url,
            canonical_url=canon_url,
            domain=_host_no_www(clean_url),
            anchor=anchor,
            sponsor_utm=spon_utm,
        )
        if is_boilerplate_link(link, item_host):
            continue
        context = _clean_text(str(raw.get("context_snippet") or ""))
        excerpt = context[len(anchor) :].strip() if context.startswith(anchor) else ""
        is_spon = spon_utm or bool(_SPONSOR_INLINE_RE.search(anchor)) or anchor.endswith("*")
        working.append(
            _WorkingEntry(
                section=None,
                headline=anchor,
                excerpt=excerpt,
                links=[link],
                kind="link",
                sponsored=is_spon,
            )
        )
    return _finalize_working_entries(working, text_source="captured_links")


class FeedHtmlDigestSource:
    """Built-in DigestTextSource reading feed HTML (raw_summary)."""

    source_name: TextSourceKind = "feed_html"

    def extract_entries(self, ctx: DigestSourceContext) -> list[DigestEntryDraft]:
        if not ctx.raw_summary:
            return []
        return split_html_to_entries(
            ctx.raw_summary, item_url=ctx.item_url, text_source="feed_html"
        )

    def enrich_entry_text(
        self,
        entries: list[DigestEntryDraft],
        ctx: DigestSourceContext,
    ) -> list[DigestEntryDraft]:
        return entries


class PageHtmlDigestSource:
    """Built-in DigestTextSource reading sanitized fetched page HTML (extracted_html)."""

    source_name: TextSourceKind = "page_html"

    def extract_entries(self, ctx: DigestSourceContext) -> list[DigestEntryDraft]:
        if not ctx.extracted_html:
            return []
        return split_html_to_entries(
            ctx.extracted_html, item_url=ctx.item_url, text_source="page_html"
        )

    def enrich_entry_text(
        self,
        entries: list[DigestEntryDraft],
        ctx: DigestSourceContext,
    ) -> list[DigestEntryDraft]:
        return entries


class CapturedLinksDigestSource:
    """Built-in DigestTextSource reading extracted_links when no HTML structure exists."""

    source_name: TextSourceKind = "captured_links"

    def extract_entries(self, ctx: DigestSourceContext) -> list[DigestEntryDraft]:
        if not ctx.extracted_links:
            return []
        return split_links_to_entries(ctx.extracted_links, item_url=ctx.item_url)

    def enrich_entry_text(
        self,
        entries: list[DigestEntryDraft],
        ctx: DigestSourceContext,
    ) -> list[DigestEntryDraft]:
        return entries


def detect_feed_teaser_truncation(raw_summary: str | None, item_url: str) -> bool:
    """Return True if feed HTML ends with a self-link 'Read more' block (HD-04-F1)."""
    if not raw_summary:
        return False
    try:
        item_canon = canonicalize_url(item_url)
    except ValueError:
        return False
    blocks = _parse_html_blocks(raw_summary, base_url=item_url)
    non_empty = [b for b in blocks if b.tag != "hr" and b.text]
    if not non_empty:
        return False
    last_block = non_empty[-1]
    for link in last_block.links:
        if link.canonical_url == item_canon:
            norm_anchor = link.anchor.strip().rstrip(".…→>").strip()
            if _FEED_TRUNCATION_ANCHOR_RE.match(norm_anchor):
                return True
    return False


def has_explicit_feed_paywall_marker(raw_summary: str | None) -> bool:
    """Return True if feed HTML explicitly states the post is behind a paid paywall."""
    if not raw_summary:
        return False
    return bool(_EXPLICIT_FEED_PAYWALL_RE.search(raw_summary[:MAX_DIGEST_HTML_PARSE_CHARS]))


def classify_digest_teaser(
    *,
    chosen_source: TextSourceKind | Literal["none"],
    feed_editorial_count: int,
    page_editorial_count: int,
    chosen_editorial_count: int,
    feed_truncated: bool,
    page_paywall_detected: bool,
    feed_paywall_marker: bool,
) -> DigestTeaserKind | None:
    """Classify digest item as paid paywall teaser, feed-only teaser, or full (HD-04-F1)."""
    paid_marker_seen = page_paywall_detected or feed_paywall_marker
    if (
        chosen_source == "page_html"
        and page_editorial_count > feed_editorial_count
        and not paid_marker_seen
    ):
        return None
    if paid_marker_seen and (feed_truncated or chosen_editorial_count <= 4):
        return "paid_paywall"
    if feed_truncated:
        return "feed_teaser"
    return None


def extract_digest_entries(
    ctx: DigestSourceContext,
    *,
    extra_sources: Sequence[DigestTextSource] = (),
) -> DigestExtractionResult:
    """Run the 1h split-both cascade + pluggable enrich_entry_text hooks + teaser classification."""
    feed_entries = FeedHtmlDigestSource().extract_entries(ctx)
    page_entries = PageHtmlDigestSource().extract_entries(ctx) if ctx.extracted_html else []

    feed_ed = sum(1 for e in feed_entries if not e.sponsored)
    page_ed = sum(1 for e in page_entries if not e.sponsored)

    chosen_source: TextSourceKind | Literal["none"]
    if page_ed > feed_ed:
        entries = page_entries
        chosen_source = "page_html"
    elif feed_entries:
        entries = feed_entries
        chosen_source = "feed_html"
    elif page_entries:
        entries = page_entries
        chosen_source = "page_html"
    elif ctx.extracted_links:
        entries = CapturedLinksDigestSource().extract_entries(ctx)
        chosen_source = "captured_links" if entries else "none"
    else:
        entries = []
        chosen_source = "none"

    for src in extra_sources:
        entries = src.enrich_entry_text(entries, ctx)

    chosen_ed = sum(1 for e in entries if not e.sponsored)
    feed_truncated = detect_feed_teaser_truncation(ctx.raw_summary, ctx.item_url)
    feed_paywall = has_explicit_feed_paywall_marker(ctx.raw_summary)
    teaser_kind = classify_digest_teaser(
        chosen_source=chosen_source,
        feed_editorial_count=feed_ed,
        page_editorial_count=page_ed,
        chosen_editorial_count=chosen_ed,
        feed_truncated=feed_truncated,
        page_paywall_detected=ctx.page_paywall_detected,
        feed_paywall_marker=feed_paywall,
    )
    return DigestExtractionResult(
        entries=tuple(entries),
        chosen_source=chosen_source,
        teaser_kind=teaser_kind,
    )


@dataclass(frozen=True, slots=True)
class FeedSuggestionSample:
    """Single recent item snapshot used to suggest digest or podcast mode (FR-DIG-01)."""

    item_url: str
    raw_summary: str | None
    enclosure_url: str | None = None
    enclosure_type: str | None = None
    extracted_links: Sequence[Mapping[str, str]] = ()


def suggest_feed_content_kind(
    samples: Sequence[FeedSuggestionSample],
) -> SuggestedContentKind | None:
    """Deterministically suggest 'podcast' or 'digest' over <= 5 recent items (FR-DIG-01)."""
    if not samples:
        return None
    podcast_hits = 0
    strong_single_podcast = False
    digest_hits = 0

    for sample in samples[:5]:
        res = extract_digest_entries(
            DigestSourceContext(
                item_url=sample.item_url,
                content_kind="digest",
                raw_summary=sample.raw_summary,
                extracted_links=sample.extracted_links,
            )
        )
        editorial = [e for e in res.entries if not e.sponsored]
        ts_count = sum(1 for e in editorial if e.timestamp is not None)
        all_links = [link for e in editorial for link in e.links]
        distinct_domains = {link.domain for link in all_links if link.domain}
        has_audio = bool(
            sample.enclosure_url and is_audio_enclosure(sample.enclosure_url, sample.enclosure_type)
        )

        if (has_audio and ts_count >= 3) or (ts_count >= 5 and len(all_links) >= 5):
            podcast_hits += 1
            if has_audio and ts_count >= 5:
                strong_single_podcast = True
        if len(editorial) >= 6 and len(all_links) >= 10 and len(distinct_domains) >= 4:
            digest_hits += 1

    if podcast_hits >= 2 or (len(samples) <= 2 and strong_single_podcast):
        return "podcast"
    if digest_hits >= 2:
        return "digest"
    return None


def bound_digest_entries_serialized(
    entries: Sequence[dict[str, Any]],
    *,
    max_entries: int = MAX_DIGEST_ENTRIES_PER_ITEM,
    max_bytes: int = MAX_DIGEST_ENTRIES_SERIALIZED_BYTES,
) -> list[dict[str, Any]]:
    """Enforce entry count and final UTF-8 JSON byte cap before DB persistence (S6)."""
    working = [dict(e) for e in list(entries)[:max_entries]]

    def _size(items: list[dict[str, Any]]) -> int:
        return len(json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    if _size(working) <= max_bytes:
        return working

    # Step 1: Trim source_excerpt progressively
    for excerpt_cap in (160, 60, 0):
        for entry in working:
            ex = entry.get("source_excerpt")
            if isinstance(ex, str) and len(ex) > excerpt_cap:
                entry["source_excerpt"] = _truncate(ex, excerpt_cap) if excerpt_cap > 0 else ""
        if _size(working) <= max_bytes:
            return working

    # Step 2: Drop trailing entries until under byte cap
    while working and _size(working) > max_bytes:
        working.pop()
    return working


def resolve_digest_coverage_threshold(
    model_name: str,
    overrides: Mapping[str, float] | None = None,
) -> float:
    """Resolve per-model calibrated cosine threshold for 'Also in your feeds' (FR-DIG-06)."""
    cleaned = model_name.strip()
    base_name = cleaned.split(":", 1)[0] if ":" in cleaned else cleaned
    for mapping in (overrides or {}, DEFAULT_DIGEST_COVERAGE_THRESHOLDS):
        for key in (cleaned, base_name, "default"):
            if key in mapping:
                val = float(mapping[key])
                return max(MIN_THRESHOLD, min(MAX_THRESHOLD, val))
    return 0.88


def validate_digest_coverage_thresholds(raw: Mapping[str, Any]) -> dict[str, float]:
    """Validate app_settings.digest_coverage_model_thresholds dict (mirrors 1e thresholds)."""
    if len(raw) > MAX_THRESHOLD_ENTRIES:
        raise ValueError(
            f"digest_coverage_model_thresholds allows at most {MAX_THRESHOLD_ENTRIES} entries"
        )
    out: dict[str, float] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip() or len(key) > MAX_MODEL_KEY_LEN:
            raise ValueError(f"Invalid model key in digest_coverage_model_thresholds: {key!r}")
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(
                f"Threshold for {key!r} must be a number in [{MIN_THRESHOLD}, {MAX_THRESHOLD}]"
            )
        fval = float(val)
        if not (MIN_THRESHOLD <= fval <= MAX_THRESHOLD):
            raise ValueError(
                f"Threshold for {key!r} ({fval}) must be in [{MIN_THRESHOLD}, {MAX_THRESHOLD}]"
            )
        out[key.strip()] = round(fval, 4)
    return out


@dataclass(frozen=True, slots=True)
class RawCoverageCandidate:
    """Candidate match from exact URL or embedding scan before per-feed dedup (HD-07)."""

    item_id: str
    feed_id: str
    match_type: CoverageMatchType
    similarity: float | None = None


def rank_coverage_matches(
    candidates: Sequence[RawCoverageCandidate],
    *,
    max_matches: int = MAX_ALSO_IN_FEEDS_PER_ENTRY,
) -> list[dict[str, Any]]:
    """Deduplicate by feed_id (exact_url > similarity) storing normalized keys only (HD-07)."""
    best_by_feed: dict[str, RawCoverageCandidate] = {}

    def _sort_key(cand: RawCoverageCandidate) -> tuple[int, float, str]:
        is_exact = 1 if cand.match_type == "exact_url" else 0
        sim = float(cand.similarity) if cand.similarity is not None else 0.0
        return (is_exact, sim, cand.item_id)

    for cand in candidates:
        existing = best_by_feed.get(cand.feed_id)
        if existing is None or _sort_key(cand) > _sort_key(existing):
            best_by_feed[cand.feed_id] = cand

    ordered = sorted(best_by_feed.values(), key=_sort_key, reverse=True)[:max_matches]
    return [
        {
            "item_id": c.item_id,
            "feed_id": c.feed_id,
            "match_type": c.match_type,
            "similarity": round(float(c.similarity), 4) if c.similarity is not None else None,
        }
        for c in ordered
    ]


def build_digest_entries_fts_text(
    digest_entries: Sequence[Mapping[str, Any]] | None,
    *,
    max_chars: int = 16_384,
) -> str:
    """Extract searchable text from non-sponsored digest entries for search_vector (D7)."""
    if not digest_entries:
        return ""
    parts: list[str] = []
    total = 0
    for entry in digest_entries:
        if entry.get("sponsored"):
            continue
        for key in ("headline", "gist", "research_context"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                piece = _clean_text(val)
                if piece:
                    parts.append(piece)
                    total += len(piece) + 1
                    if total >= max_chars:
                        return " ".join(parts)[:max_chars]
        # Fallback to source_excerpt when gist not yet populated
        if not entry.get("gist"):
            ex = entry.get("source_excerpt")
            if isinstance(ex, str) and ex.strip():
                piece = _clean_text(ex)
                if piece:
                    parts.append(piece)
                    total += len(piece) + 1
                    if total >= max_chars:
                        return " ".join(parts)[:max_chars]
    return " ".join(parts)[:max_chars]


def carry_forward_entry_research(
    new_entries: Sequence[dict[str, Any]],
    *,
    prev_entries: Sequence[Mapping[str, Any]] | None,
    ok_entry_ids: set[str],
) -> list[dict[str, Any]]:
    """Merge commit-time per-entry Dig Deeper results into newly scored entries (HD-02)."""
    if not prev_entries or not ok_entry_ids:
        return [dict(e) for e in new_entries]
    prev_by_id = {
        str(e.get("entry_id")): e
        for e in prev_entries
        if isinstance(e, Mapping) and e.get("entry_id")
    }
    merged: list[dict[str, Any]] = []
    for raw in new_entries:
        entry = dict(raw)
        eid = str(entry.get("entry_id") or "")
        prev = prev_by_id.get(eid)
        if prev is not None and eid in ok_entry_ids:
            if prev.get("research_context"):
                entry["research_context"] = prev["research_context"]
                if isinstance(prev.get("research_sources_fp"), str) and prev["research_sources_fp"]:
                    entry["research_sources_fp"] = prev["research_sources_fp"]
            if prev.get("gist_source") == "dig_deeper" and prev.get("gist"):
                entry["gist"] = prev["gist"]
                entry["gist_source"] = "dig_deeper"
        merged.append(entry)
    return merged


def entry_draft_with_excerpt(
    draft: DigestEntryDraft,
    *,
    excerpt: str,
    text_source: TextSourceKind,
) -> DigestEntryDraft:
    """Helper for pluggable DigestTextSource.enrich_entry_text (e.g. 1i TranscriptDigestSource)."""
    return replace(
        draft,
        source_excerpt=_truncate(_clean_text(excerpt), MAX_EXCERPT_CHARS),
        text_source=text_source,
    )
