"""SSRF-safe RSS/Atom feed discovery from site URLs (FR-DIG-07, 1h §7).

All outbound HTTP requests strictly route through `SafeHttpClient` (S2), HTML inspection
runs inside the isolated `extract/runner.py` subprocess (`mode="discover_links"`, S1/S5),
and XML feed parsing strictly wraps raw bytes in `io.BytesIO` off the event loop (S1/L3).
"""

from __future__ import annotations

import asyncio
import io
import time
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import feedparser
import httpx

from smartrss.domain.digest import (
    FeedSuggestionSample,
    is_audio_enclosure,
    sanitize_enclosure_url,
    suggest_feed_content_kind,
)
from smartrss.domain.url_canon import canonicalize_url
from smartrss.extract.client import extract_discovery_links_isolated
from smartrss.feeds.service import FeedValidationError
from smartrss.security.safe_http import (
    SafeHttpClient,
    SafeHttpError,
    SSRFBlockedError,
    validate_feed_url_syntax,
)

MAX_DISCOVERY_PROBES = 6
MAX_DISCOVERY_HTML_BYTES = 2_000_000
MAX_DISCOVERY_FEED_BYTES = 2_000_000
DISCOVERY_WALL_TIMEOUT_SECONDS = 15.0
DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS = 8.0

DiscoverySourceKind = Literal[
    "direct",
    "html_link_alternate",
    "html_anchor",
    "platform_pattern",
    "generic_fallback",
]


class FeedDiscoveryUnreachableError(RuntimeError):
    """Raised when the user-provided discovery URL failed to connect or timed out (HTTP 502)."""


@dataclass(frozen=True, slots=True)
class DiscoveredFeedCandidate:
    feed_url: str
    title: str | None
    feed_type: str  # "rss" | "atom" | "rdf" | "xml"
    source: DiscoverySourceKind
    platform: str | None = None
    suggested_content_kind: Literal["digest", "podcast"] | None = None


@dataclass(frozen=True, slots=True)
class _ParsedDiscoveryFeed:
    title: str | None
    feed_type: str
    suggested_content_kind: Literal["digest", "podcast"] | None


def _extract_entry_audio_enclosure(entry: Any) -> tuple[str | None, str | None]:
    candidates: list[Any] = []
    raw_enclosures = entry.get("enclosures")
    if isinstance(raw_enclosures, list):
        candidates.extend(raw_enclosures)
    raw_links = entry.get("links")
    if isinstance(raw_links, list):
        for link in raw_links:
            if isinstance(link, dict) and str(link.get("rel") or "").lower() == "enclosure":
                candidates.append(link)
    for enc in candidates:
        if not isinstance(enc, dict):
            continue
        href = str(enc.get("href") or enc.get("url") or "").strip()
        mime = str(enc.get("type") or "").strip() or None
        if not href:
            continue
        safe_url = sanitize_enclosure_url(href)
        if safe_url and is_audio_enclosure(safe_url, mime):
            return safe_url, (mime[:128] if mime else None)
    return None, None


def _try_parse_feed(
    body_bytes: bytes,
    final_url: str,
    content_type: str | None,
) -> _ParsedDiscoveryFeed | None:
    """Parse candidate feed bytes via `feedparser.parse(io.BytesIO(...))` (S1)."""
    if not body_bytes or not body_bytes.strip():
        return None
    # Quick rejection of obvious HTML documents to avoid wasting feedparser work
    head_sample = body_bytes[:512].lstrip().lower()
    if head_sample.startswith((b"<!doctype html", b"<html")):
        return None

    headers: dict[str, str] = {"content-location": final_url}
    if content_type:
        headers["content-type"] = content_type
    parsed = feedparser.parse(io.BytesIO(body_bytes), response_headers=headers)
    version = str(parsed.get("version") or "").lower()
    feed_info = parsed.get("feed") or {}
    entries = parsed.get("entries") or []
    feed_title = str(feed_info.get("title") or "").strip() or None

    is_known_version = version.startswith(("rss", "atom", "rdf"))
    if not entries and not (is_known_version and feed_title):
        return None
    if parsed.get("bozo") and not entries and not is_known_version:
        return None

    if version.startswith("atom"):
        feed_type = "atom"
    elif version.startswith("rdf"):
        feed_type = "rdf"
    elif version.startswith("rss"):
        feed_type = "rss"
    else:
        feed_type = "xml"

    # Build up to 5 samples to suggest digest/podcast content_kind
    samples: list[FeedSuggestionSample] = []
    for entry in entries[:5]:
        raw_url = str(entry.get("link") or final_url).strip() or final_url
        summary = str(entry.get("summary") or "").strip()
        content_list = entry.get("content")
        content_val = ""
        if isinstance(content_list, list) and content_list:
            first = content_list[0]
            if isinstance(first, dict):
                content_val = str(first.get("value") or "").strip()
        raw_summary = content_val if len(content_val) > len(summary) else (summary or None)
        enc_url, enc_type = _extract_entry_audio_enclosure(entry)
        samples.append(
            FeedSuggestionSample(
                item_url=raw_url,
                raw_summary=raw_summary,
                enclosure_url=enc_url,
                enclosure_type=enc_type,
            )
        )
    suggested = suggest_feed_content_kind(samples) if samples else None
    return _ParsedDiscoveryFeed(
        title=feed_title,
        feed_type=feed_type,
        suggested_content_kind=suggested,
    )


def detect_platform_from_url(
    url: str,
    detected_platforms: tuple[str, ...] = (),
) -> str | None:
    """Identify newsletter/blog platform from URL host/path or HTML fingerprints."""
    host = (urlsplit(url).hostname or "").lower()
    if host == "rss.beehiiv.com" or host.endswith(".beehiiv.com") or host == "beehiiv.com":
        return "beehiiv"
    if host.endswith(".substack.com") or host == "substack.com":
        return "substack"
    if host.endswith(".ghost.io"):
        return "ghost"
    if host in ("buttondown.com", "buttondown.email") or host.endswith(
        (".buttondown.com", ".buttondown.email")
    ):
        return "buttondown"
    for plat in ("beehiiv", "substack", "ghost", "buttondown", "wordpress"):
        if plat in detected_platforms:
            return plat
    return None


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _build_prioritized_candidates(
    *,
    final_url: str,
    link_alternates: tuple[dict[str, Any], ...],
    anchor_candidates: tuple[dict[str, Any], ...],
    platforms: tuple[str, ...],
    beehiiv_feed_urls: tuple[str, ...],
) -> list[tuple[str, DiscoverySourceKind]]:
    """Build deduplicated candidate URLs in priority order (1h §7.1 step 5)."""
    queue: list[tuple[str, DiscoverySourceKind]] = []
    seen_canon: set[str] = set()

    def _add(url: str, source: DiscoverySourceKind) -> None:
        try:
            canon = canonicalize_url(url)
        except ValueError:
            return
        if canon in seen_canon:
            return
        seen_canon.add(canon)
        queue.append((url, source))

    # 1. <link rel="alternate"> (non-comment feeds first; comments only if no primary alternates)
    primary_alts = [alt for alt in link_alternates if not alt.get("is_comments")]
    comment_alts = [alt for alt in link_alternates if alt.get("is_comments")]
    for alt in primary_alts:
        if isinstance(alt.get("url"), str):
            _add(alt["url"], "html_link_alternate")
    if not primary_alts:
        for alt in comment_alts:
            if isinstance(alt.get("url"), str):
                _add(alt["url"], "html_link_alternate")

    # 2. Page & footer <a> candidates (platform feed URLs like rss.beehiiv.com first!)
    for burl in beehiiv_feed_urls:
        _add(burl, "html_anchor")
    platform_anchors = [a for a in anchor_candidates if a.get("is_platform_feed")]
    other_anchors = [a for a in anchor_candidates if not a.get("is_platform_feed")]
    for anchor in platform_anchors:
        if isinstance(anchor.get("url"), str):
            _add(anchor["url"], "html_anchor")
    for anchor in other_anchors:
        if isinstance(anchor.get("url"), str):
            _add(anchor["url"], "html_anchor")

    # 3. Platform URL patterns
    origin = _origin_of(final_url)
    parsed_final = urlsplit(final_url)
    final_host = (parsed_final.hostname or "").lower()
    if "substack" in platforms:
        _add(f"{origin}/feed", "platform_pattern")
    if "beehiiv" in platforms:
        _add(f"{origin}/feed", "platform_pattern")
    if "ghost" in platforms:
        _add(f"{origin}/rss/", "platform_pattern")
    if "buttondown" in platforms:
        if final_host in ("buttondown.com", "buttondown.email"):
            slug = (parsed_final.path or "/").strip("/").split("/", 1)[0]
            if slug:
                _add(f"{origin}/{slug}/rss", "platform_pattern")
            else:
                _add(f"{origin}/rss", "platform_pattern")
        else:
            _add(f"{origin}/rss", "platform_pattern")
    if "wordpress" in platforms:
        _add(f"{origin}/feed/", "platform_pattern")

    # 4. Generic fallback only when fewer than 2 candidates are queued
    if len(queue) < 2:
        for suffix in ("/feed", "/rss.xml", "/atom.xml"):
            _add(f"{origin}{suffix}", "generic_fallback")

    return queue


async def discover_feeds(
    http_client: SafeHttpClient,
    raw_url: str,
) -> list[DiscoveredFeedCandidate]:
    """Discover and verify RSS/Atom feeds for a site or direct feed URL (FR-DIG-07)."""
    cleaned = raw_url.strip()
    try:
        validate_feed_url_syntax(cleaned)
        parsed_in = urlsplit(cleaned)
        if parsed_in.scheme.lower() not in ("http", "https") or not parsed_in.hostname:
            raise ValueError("URL must use http or https with a valid hostname")
    except (ValueError, SSRFBlockedError) as exc:
        raise FeedValidationError(f"Invalid discovery URL: {exc}") from exc

    deadline = time.monotonic() + DISCOVERY_WALL_TIMEOUT_SECONDS
    initial_timeout = min(
        DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS,
        max(0.01, deadline - time.monotonic()),
    )
    try:
        async with asyncio.timeout(initial_timeout):
            initial_res = await http_client.fetch(
                cleaned,
                max_bytes=MAX_DISCOVERY_HTML_BYTES,
                total_timeout=initial_timeout,
            )
    except SSRFBlockedError as exc:
        raise FeedValidationError(f"URL blocked by SSRF policy: {exc}") from exc
    except TimeoutError as exc:
        raise FeedDiscoveryUnreachableError(
            f"Feed discovery timed out reaching {cleaned} after {initial_timeout:.1f}s"
        ) from exc
    except (SafeHttpError, httpx.HTTPError, OSError) as exc:
        raise FeedDiscoveryUnreachableError(
            f"Unable to reach {cleaned}: {type(exc).__name__}: {exc}"
        ) from exc

    if not (200 <= initial_res.status_code < 300):
        return []

    # 1. Check if the input URL is itself a valid RSS/Atom feed
    direct_parsed = await asyncio.to_thread(
        _try_parse_feed,
        initial_res.body_bytes,
        initial_res.final_url,
        initial_res.content_type,
    )
    if direct_parsed is not None:
        return [
            DiscoveredFeedCandidate(
                feed_url=initial_res.final_url,
                title=direct_parsed.title,
                feed_type=direct_parsed.feed_type,
                source="direct",
                platform=detect_platform_from_url(initial_res.final_url),
                suggested_content_kind=direct_parsed.suggested_content_kind,
            )
        ]

    # 2. Inspect HTML in isolated subprocess (`mode="discover_links"`)
    rem_for_extract = deadline - time.monotonic()
    if rem_for_extract <= 0:
        return []
    base_url = initial_res.headers.get("content-location") or initial_res.final_url
    links_info = await extract_discovery_links_isolated(
        url=initial_res.final_url,
        html=initial_res.body_bytes,
        base_url=base_url,
        timeout_seconds=min(DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS, max(0.5, rem_for_extract)),
    )
    if not links_info.ok:
        return []

    prioritized = _build_prioritized_candidates(
        final_url=initial_res.final_url,
        link_alternates=links_info.link_alternates,
        anchor_candidates=links_info.anchor_candidates,
        platforms=links_info.platforms,
        beehiiv_feed_urls=links_info.beehiiv_feed_urls,
    )

    discovered: list[DiscoveredFeedCandidate] = []
    seen_final_canon: set[str] = set()
    probes_done = 0

    # HI-05: Bound each probe by min(8s, remaining) and return already-verified candidates if the
    # overall wall deadline is reached instead of throwing away valid feeds as 502.
    for cand_url, source in prioritized:
        if probes_done >= MAX_DISCOVERY_PROBES:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        probes_done += 1
        probe_timeout = min(DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS, remaining)
        try:
            async with asyncio.timeout(probe_timeout):
                cand_res = await http_client.fetch(
                    cand_url,
                    max_bytes=MAX_DISCOVERY_FEED_BYTES,
                    total_timeout=probe_timeout,
                )
        except (SafeHttpError, httpx.HTTPError, TimeoutError, OSError):
            continue
        if not (200 <= cand_res.status_code < 300):
            continue

        parsed_feed = await asyncio.to_thread(
            _try_parse_feed,
            cand_res.body_bytes,
            cand_res.final_url,
            cand_res.content_type,
        )
        if parsed_feed is None:
            continue

        try:
            final_canon = canonicalize_url(cand_res.final_url)
        except ValueError:
            final_canon = cand_res.final_url
        if final_canon in seen_final_canon:
            continue
        seen_final_canon.add(final_canon)

        discovered.append(
            DiscoveredFeedCandidate(
                feed_url=cand_res.final_url,
                title=parsed_feed.title or links_info.page_title,
                feed_type=parsed_feed.feed_type,
                source=source,
                platform=detect_platform_from_url(cand_res.final_url, links_info.platforms),
                suggested_content_kind=parsed_feed.suggested_content_kind,
            )
        )

    return discovered
