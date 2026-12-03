"""Isolated HTML sanitization, paywall detection & feed-link discovery (1h, HD-04-F1, HD-05).

Executed inside the resource-bounded `smartrss.extract.runner` subprocess (RLIMIT_AS=512 MiB,
RLIMIT_CPU=15s, RLIMIT_FSIZE=0) and unit-tested directly under the >= 90% critical coverage gate.
All lxml parses strictly wrap raw bytes in `io.BytesIO` (S1) and walk iteratively with
`MAX_DOM_DEPTH = 128` (S5).
"""

from __future__ import annotations

import html as html_stdlib
import io
import re
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from lxml import html as lxml_html

MAX_DOM_DEPTH = 128
MAX_DIGEST_HTML_BYTES = 262_144  # 256 KiB (S6)
MAX_DISCOVERY_LINKS = 40
MAX_TITLE_CHARS = 300

_DROP_SANITIZE_SUBTREES: frozenset[str] = frozenset(
    {
        "script",
        "style",
        "noscript",
        "iframe",
        "object",
        "embed",
        "svg",
        "canvas",
        "form",
        "input",
        "button",
        "select",
        "textarea",
        "nav",
        "header",
        "footer",
        "aside",
        "template",
        "head",
        "meta",
        "link",
        "img",
        "picture",
        "video",
        "audio",
        "source",
    }
)

_ALLOWED_STRUCTURAL_TAGS: frozenset[str] = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "ul",
        "ol",
        "li",
        "a",
        "hr",
        "blockquote",
        "strong",
        "b",
        "em",
        "i",
        "br",
    }
)
_VOID_ALLOWED_TAGS: frozenset[str] = frozenset({"hr", "br"})

_PAYWALL_SKIP_SUBTREES: frozenset[str] = frozenset(
    {
        "nav",
        "header",
        "footer",
        "aside",
        "script",
        "style",
        "noscript",
        "template",
        "svg",
    }
)
_PAYWALL_SKIP_ROLES: frozenset[str] = frozenset({"navigation", "banner", "contentinfo"})

_EXPLICIT_PAGE_PAYWALL_RE = re.compile(
    r"("
    r"this post is for paid subscribers|"
    r"this post is for paying subscribers|"
    r"for paid subscribers only|"
    r"paid subscribers only|"
    r"continue reading this post for free|"
    r"claim my free post|"
    r"keep reading with a (?:\d+-day )?free trial|"
    r"already a paid subscriber|"
    r"subscribe to continue reading|"
    r"upgrade to paid to (?:read|continue)|"
    r"become a paid subscriber to (?:read|continue)|"
    r"[∙•·]\s*paid\b"
    r")",
    re.IGNORECASE,
)

_FEED_ALT_TYPES: frozenset[str] = frozenset(
    {
        "application/rss+xml",
        "application/atom+xml",
        "application/xml",
        "text/xml",
        "application/feed+json",
    }
)
_FEED_ANCHOR_TEXT_RE = re.compile(
    r"\b(?:rss(?:\s+feed)?|atom(?:\s+feed)?|xml\s+feed|podcast\s+rss)\b",
    re.IGNORECASE,
)
_BEEHIIV_FEED_URL_RE = re.compile(
    r"https?://rss\.beehiiv\.com/feeds/[A-Za-z0-9_-]+\.xml",
    re.IGNORECASE,
)
_KNOWN_FEED_PATH_SUFFIXES: tuple[str, ...] = (
    "/feed",
    "/feed/",
    "/rss",
    "/rss/",
    "/rss.xml",
    "/atom.xml",
    "/feed.xml",
    "/index.xml",
    "/feeds/posts/default",
)
_KNOWN_FEED_HOSTS: tuple[str, ...] = (
    "rss.beehiiv.com",
    "feeds.feedburner.com",
    "feeds.transistor.fm",
    "feeds.simplecast.com",
    "feeds.megaphone.fm",
    "feeds.buzzsprout.com",
    "feeds.captivate.fm",
    "feeds.acast.com",
    "feeds.libsyn.com",
)
_ANCHOR_FM_RSS_RE = re.compile(r"^/s/[^/]+/podcast/rss/?$", re.IGNORECASE)
_COMMENTS_FEED_RE = re.compile(r"/comments/feed/?$", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")


def _clean_inline(text: str) -> str:
    return _WS_RE.sub(" ", _CONTROL_CHARS_RE.sub("", text)).strip()


def _parse_html_root(html_bytes: bytes) -> Any | None:
    if not html_bytes:
        return None
    parser = lxml_html.HTMLParser(remove_comments=True, recover=True)
    tree = lxml_html.parse(io.BytesIO(html_bytes), parser)
    return tree.getroot()


def _sanitize_http_url(href: str, base_url: str | None) -> str | None:
    raw = href.strip()
    if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:", "data:", "vbscript:")):
        return None
    resolved = urljoin(base_url, raw) if base_url else raw
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in resolved):
        return None
    parts = urlsplit(resolved)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname.lower()
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    cleaned = urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))
    return cleaned if len(cleaned) <= 2048 else None


def _select_main_container(root: Any, *, max_depth: int = MAX_DOM_DEPTH) -> Any:
    """Select `<article>` / `<main>` / `[role="main"]` / `<body>` iteratively (S5)."""
    articles: list[Any] = []
    mains: list[Any] = []
    role_mains: list[Any] = []
    body: Any | None = None

    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        elem, depth = stack.pop()
        if depth > max_depth:
            continue
        tag = elem.tag.lower() if isinstance(elem.tag, str) else ""
        if tag in ("script", "style", "noscript", "template", "svg"):
            continue
        if tag == "article":
            articles.append(elem)
        elif tag == "main":
            mains.append(elem)
        elif tag == "body" and body is None:
            body = elem
        role = (elem.get("role") or "").strip().lower() if hasattr(elem, "get") else ""
        if role == "main":
            role_mains.append(elem)
        children = list(elem)
        for child in reversed(children):
            stack.append((child, depth + 1))

    if articles:
        if len(articles) == 1:
            return articles[0]
        # Prefer the article with the most visible text (bounded sample)
        best = max(articles, key=lambda el: len("".join(el.itertext())[:8192]))
        if len("".join(best.itertext()).strip()) >= 80:
            return best
    if mains:
        return mains[0]
    if role_mains:
        return role_mains[0]
    return body if body is not None else root


def detect_page_paywall_markers(
    html_bytes: bytes,
    *,
    max_depth: int = MAX_DOM_DEPTH,
) -> bool:
    """Detect explicit paid-post paywall markers on RAW page HTML pre-sanitization (HD-04-F1).

    Runs before `<form>` removal so Substack CTA forms ("Continue reading this post for free",
    "Claim my free post") and `"∙ Paid"` bylines are detected, while strictly skipping
    `<nav>`/`<header>`/`<footer>`/`<aside>` chrome so generic navbar `"Upgrade to paid"`
    buttons never false-positive on free issues.
    """
    root = _parse_html_root(html_bytes)
    if root is None:
        return False
    container = _select_main_container(root, max_depth=max_depth)

    text_chunks: list[str] = []
    total_chars = 0
    max_scan_chars = 65_536

    # HI-06: Iterative enter/exit traversal in strict document order (text on enter, tail on exit)
    # so paywall phrases split across inline elements (e.g. "Continue reading <b>this post</b> for
    # free") join in reading order.
    stack: list[tuple[str, Any, Any]] = [("enter", container, 0)]
    while stack and total_chars < max_scan_chars:
        action, item, extra = stack.pop()
        if action == "exit":
            if isinstance(extra, str) and extra.strip():
                tchunk = _clean_inline(extra)
                if tchunk:
                    text_chunks.append(tchunk)
                    total_chars += len(tchunk) + 1
            continue

        elem = item
        depth = int(extra)
        if depth > max_depth:
            continue
        tag = elem.tag.lower() if isinstance(elem.tag, str) else ""
        role = (elem.get("role") or "").strip().lower() if hasattr(elem, "get") else ""
        if tag in _PAYWALL_SKIP_SUBTREES or role in _PAYWALL_SKIP_ROLES:
            if elem is not container and isinstance(elem.tail, str) and elem.tail.strip():
                tchunk = _clean_inline(elem.tail)
                if tchunk:
                    text_chunks.append(tchunk)
                    total_chars += len(tchunk) + 1
            continue
        if isinstance(elem.text, str) and elem.text.strip():
            chunk = _clean_inline(elem.text)
            if chunk:
                text_chunks.append(chunk)
                total_chars += len(chunk) + 1
        tail_for_exit = elem.tail if elem is not container else None
        stack.append(("exit", None, tail_for_exit))
        for child in reversed(list(elem)):
            stack.append(("enter", child, depth + 1))

    combined = " ".join(text_chunks)
    return bool(_EXPLICIT_PAGE_PAYWALL_RE.search(combined))


def sanitize_digest_html_bytes(
    html_bytes: bytes,
    *,
    base_url: str | None = None,
    max_bytes: int = MAX_DIGEST_HTML_BYTES,
    max_depth: int = MAX_DOM_DEPTH,
) -> str | None:
    """Allowlist-sanitize raw HTML bytes into compact structural digest HTML (S1, S4, S5, S6).

    Preserves only structural tags (`h1`–`h6`, `p`, `ul`, `ol`, `li`, `a[href]`, `hr`,
    `blockquote`, `strong`, `b`, `em`, `i`, `br`), strips all scripts/forms/chrome/event
    handlers/unsafe URLs, enforces iterative `max_depth`, and bounds output strictly to
    `<= max_bytes` UTF-8 bytes at valid closed-tag boundaries.
    """
    root = _parse_html_root(html_bytes)
    if root is None:
        return None
    container = _select_main_container(root, max_depth=max_depth)

    out_parts: list[str] = []
    out_bytes = 0
    open_tags: list[str] = []
    has_text = False
    truncated = False

    def _closing_reserve() -> int:
        # Each open tag needs `</tag>` bytes reserved so output is always well-formed <= max_bytes
        return sum(len(t) + 3 for t in open_tags)

    def _emit_str(fragment: str) -> bool:
        nonlocal out_bytes, truncated
        if not fragment:
            return True
        frag_bytes = len(fragment.encode("utf-8"))
        if out_bytes + frag_bytes + _closing_reserve() > max_bytes:
            truncated = True
            return False
        out_parts.append(fragment)
        out_bytes += frag_bytes
        return True

    def _emit_text(raw: str | None) -> bool:
        nonlocal has_text, out_bytes, truncated
        if not raw:
            return True
        cleaned = _CONTROL_CHARS_RE.sub("", raw)
        cleaned = _WS_RE.sub(" ", cleaned)
        if not cleaned.strip():
            # Preserve single space separator between inline elements if needed
            if cleaned and out_parts and not out_parts[-1].endswith((" ", ">")):
                return _emit_str(" ")
            return True
        escaped = html_stdlib.escape(cleaned, quote=False)
        ok = _emit_str(escaped)
        if ok:
            has_text = True
            return True
        # Emit largest safe prefix that fits within max_bytes so oversized nodes don't return None
        remaining = max_bytes - out_bytes - _closing_reserve()
        if remaining > 8:
            raw_bytes = escaped.encode("utf-8")[:remaining]
            prefix = raw_bytes.decode("utf-8", errors="ignore")
            # Avoid cutting inside an HTML entity like "&amp;"
            amp_idx = prefix.rfind("&")
            if amp_idx >= 0 and ";" not in prefix[amp_idx:]:
                prefix = prefix[:amp_idx]
            if prefix.strip():
                out_parts.append(prefix)
                out_bytes += len(prefix.encode("utf-8"))
                has_text = True
        truncated = True
        return False

    # Iterative explicit enter/exit stack:
    # ("enter", elem, depth) | ("exit", tag_name | None, tail_text)
    stack: list[tuple[str, Any, Any]] = [("enter", container, 0)]
    while stack and not truncated:
        action, item, extra = stack.pop()
        if action == "exit":
            close_tag: str | None = item
            tail_text: str | None = extra
            if close_tag is not None and open_tags and open_tags[-1] == close_tag:
                open_tags.pop()
                # Closing tag was already reserved in _closing_reserve()
                closing = f"</{close_tag}>"
                out_parts.append(closing)
                out_bytes += len(closing.encode("utf-8"))
            if tail_text:
                _emit_text(tail_text)
            continue

        elem = item
        depth = int(extra)
        if depth > max_depth:
            continue

        tag = elem.tag.lower() if isinstance(elem.tag, str) else ""
        if tag in _DROP_SANITIZE_SUBTREES:
            # Still emit tail text belonging to parent after dropped subtree!
            if elem is not container and isinstance(elem.tail, str) and elem.tail:
                _emit_text(elem.tail)
            continue

        emitted_tag: str | None = None
        if tag in _ALLOWED_STRUCTURAL_TAGS:
            if tag in _VOID_ALLOWED_TAGS:
                if not _emit_str(f"<{tag}/>"):
                    break
                if elem is not container and isinstance(elem.tail, str) and elem.tail:
                    _emit_text(elem.tail)
                continue
            if tag == "a":
                href = elem.get("href")
                safe_href = (
                    _sanitize_http_url(href, base_url)
                    if isinstance(href, str) and href.strip()
                    else None
                )
                if safe_href is not None:
                    open_str = f'<a href="{html_stdlib.escape(safe_href, quote=True)}">'
                    close_need = len("</a>")
                    if (
                        out_bytes + len(open_str.encode("utf-8")) + _closing_reserve() + close_need
                        > max_bytes
                    ):
                        truncated = True
                        break
                    out_parts.append(open_str)
                    out_bytes += len(open_str.encode("utf-8"))
                    open_tags.append("a")
                    emitted_tag = "a"
            else:
                open_str = f"<{tag}>"
                close_need = len(tag) + 3
                if (
                    out_bytes + len(open_str.encode("utf-8")) + _closing_reserve() + close_need
                    > max_bytes
                ):
                    truncated = True
                    break
                out_parts.append(open_str)
                out_bytes += len(open_str.encode("utf-8"))
                open_tags.append(tag)
                emitted_tag = tag

        # Push exit marker before children so exit runs after all children
        tail_for_exit = elem.tail if elem is not container else None
        stack.append(("exit", emitted_tag, tail_for_exit))

        # Emit element's own leading text before visiting children
        if isinstance(elem.text, str) and elem.text and not _emit_text(elem.text):
            break

        children = list(elem)
        for child in reversed(children):
            stack.append(("enter", child, depth + 1))

    # Close any still-open tags cleanly (space was reserved up front)
    while open_tags:
        t = open_tags.pop()
        closing = f"</{t}>"
        out_parts.append(closing)
        out_bytes += len(closing.encode("utf-8"))

    if not has_text:
        return None
    result = "".join(out_parts).strip()
    return result or None


def _is_known_feed_url(url: str) -> tuple[bool, bool]:
    """Return `(is_feed_candidate, is_platform_feed)` for an http(s) URL."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = (parts.path or "/").lower()
    if host == "rss.beehiiv.com" and path.startswith("/feeds/") and path.endswith(".xml"):
        return True, True
    if any(host == h or host.endswith(f".{h}") for h in _KNOWN_FEED_HOSTS):
        return True, True
    if host == "anchor.fm" and _ANCHOR_FM_RSS_RE.match(path):
        return True, True
    if any(path.endswith(suffix) for suffix in _KNOWN_FEED_PATH_SUFFIXES):
        return True, False
    return False, False


def extract_discovery_links_bytes(
    html_bytes: bytes,
    *,
    base_url: str | None = None,
    max_depth: int = MAX_DOM_DEPTH,
) -> dict[str, Any]:
    """Extract `<link rel="alternate">`, footer/page `<a>` feeds & platform signals (1h §7).

    Deliberately scans the entire document INCLUDING `<footer>` so beehiiv footer links
    (`rss.beehiiv.com/feeds/<id>.xml`) are always discovered (`FR-DIG-07`).
    """
    root = _parse_html_root(html_bytes)
    if root is None:
        return {
            "ok": False,
            "page_title": None,
            "link_alternates": [],
            "anchor_candidates": [],
            "platforms": [],
            "beehiiv_feed_urls": [],
            "error": "Unable to parse HTML document",
        }

    page_title: str | None = None
    link_alternates: list[dict[str, Any]] = []
    anchor_candidates: list[dict[str, Any]] = []
    platforms: set[str] = set()
    beehiiv_feed_urls: list[str] = []
    seen_alt: set[str] = set()
    seen_anchor: set[str] = set()
    seen_beehiiv: set[str] = set()

    def _record_beehiiv_from_str(text: str) -> None:
        for match in _BEEHIIV_FEED_URL_RE.findall(text):
            safe = _sanitize_http_url(match, base_url)
            if safe and safe not in seen_beehiiv:
                seen_beehiiv.add(safe)
                beehiiv_feed_urls.append(safe)
                platforms.add("beehiiv")

    if base_url:
        base_host = (urlsplit(base_url).hostname or "").lower()
        if base_host.endswith(".substack.com") or base_host == "substack.com":
            platforms.add("substack")
        elif base_host.endswith(".beehiiv.com") or base_host == "beehiiv.com":
            platforms.add("beehiiv")
        elif base_host.endswith(".ghost.io"):
            platforms.add("ghost")
        elif base_host in ("buttondown.com", "buttondown.email") or base_host.endswith(
            (".buttondown.com", ".buttondown.email")
        ):
            platforms.add("buttondown")

    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        elem, depth = stack.pop()
        if depth > max_depth:
            continue
        tag = elem.tag.lower() if isinstance(elem.tag, str) else ""

        if tag == "title" and page_title is None:
            raw_t = _clean_inline("".join(elem.itertext()))
            if raw_t:
                page_title = raw_t[:MAX_TITLE_CHARS]

        elif tag == "meta":
            name = (elem.get("name") or elem.get("property") or "").strip().lower()
            content = (elem.get("content") or "").strip()
            content_lower = content.lower()
            if name == "generator":
                if "ghost" in content_lower:
                    platforms.add("ghost")
                if "wordpress" in content_lower:
                    platforms.add("wordpress")
                if "substack" in content_lower:
                    platforms.add("substack")
                if "buttondown" in content_lower:
                    platforms.add("buttondown")
            if "substackcdn.com" in content_lower or "substack.com" in content_lower:
                platforms.add("substack")
            if "beehiiv.com" in content_lower:
                platforms.add("beehiiv")
            if "buttondown.email" in content_lower or "buttondown.com" in content_lower:
                platforms.add("buttondown")
            if content:
                _record_beehiiv_from_str(content)

        elif tag == "script":
            src = (elem.get("src") or "").strip().lower()
            if "substackcdn.com" in src or "substack.com" in src:
                platforms.add("substack")
            elif "beehiiv.com" in src:
                platforms.add("beehiiv")
            elif "ghost" in src and ("portal" in src or "/ghost/api/" in src):
                platforms.add("ghost")
            elif "/wp-content/" in src or "/wp-includes/" in src:
                platforms.add("wordpress")
            elif "buttondown.email" in src or "buttondown.com" in src:
                platforms.add("buttondown")
            # Do not recurse into script children, but check tiny inline JSON for rss.beehiiv.com
            if isinstance(elem.text, str) and "rss.beehiiv.com/feeds/" in elem.text:
                _record_beehiiv_from_str(elem.text[:32_768])
            continue

        elif tag in ("style", "noscript", "svg", "template"):
            continue

        elif tag == "link":
            rel_tokens = {tok.lower() for tok in (elem.get("rel") or "").split()}
            href = (elem.get("href") or "").strip()
            link_type = (elem.get("type") or "").split(";", 1)[0].strip().lower()
            href_lower = href.lower()
            if "substackcdn.com" in href_lower or "substack.com" in href_lower:
                platforms.add("substack")
            elif "beehiiv.com" in href_lower:
                platforms.add("beehiiv")
            elif "/wp-content/" in href_lower:
                platforms.add("wordpress")
            if "alternate" in rel_tokens and link_type in _FEED_ALT_TYPES and href:
                safe = _sanitize_http_url(href, base_url)
                if safe and safe not in seen_alt and len(link_alternates) < MAX_DISCOVERY_LINKS:
                    seen_alt.add(safe)
                    link_alternates.append(
                        {
                            "url": safe,
                            "title": _clean_inline(str(elem.get("title") or ""))[:MAX_TITLE_CHARS],
                            "type": link_type,
                            "is_comments": bool(
                                _COMMENTS_FEED_RE.search(urlsplit(safe).path or "")
                            ),
                        }
                    )
                    _record_beehiiv_from_str(safe)

        elif tag == "a":
            href = (elem.get("href") or "").strip()
            if href:
                safe = _sanitize_http_url(href, base_url)
                if safe:
                    _record_beehiiv_from_str(safe)
                    is_feed_url, is_platform_feed = _is_known_feed_url(safe)
                    anchor_text = _clean_inline("".join(elem.itertext()))[:160]
                    aria_label = _clean_inline(str(elem.get("aria-label") or ""))[:160]
                    title_attr = _clean_inline(str(elem.get("title") or ""))[:160]
                    label_blob = " ".join(x for x in (anchor_text, aria_label, title_attr) if x)
                    text_matches = bool(_FEED_ANCHOR_TEXT_RE.search(label_blob))
                    if (
                        (is_feed_url or text_matches)
                        and safe not in seen_anchor
                        and len(anchor_candidates) < MAX_DISCOVERY_LINKS
                    ):
                        seen_anchor.add(safe)
                        anchor_candidates.append(
                            {
                                "url": safe,
                                "text": anchor_text or aria_label or title_attr,
                                "is_platform_feed": is_platform_feed,
                            }
                        )

        else:
            # Check Ghost portal data attributes or wp-content hints on arbitrary elements
            if elem.get("data-ghost") is not None or "ghost-portal" in (elem.get("class") or ""):
                platforms.add("ghost")
            elif tag == "img":
                src = (elem.get("src") or "").lower()
                if "media.beehiiv.com" in src:
                    platforms.add("beehiiv")
                elif "substackcdn.com" in src:
                    platforms.add("substack")
                elif "/wp-content/" in src:
                    platforms.add("wordpress")

        children = list(elem)
        for child in reversed(children):
            stack.append((child, depth + 1))

    return {
        "ok": True,
        "page_title": page_title,
        "link_alternates": link_alternates,
        "anchor_candidates": anchor_candidates,
        "platforms": sorted(platforms),
        "beehiiv_feed_urls": beehiiv_feed_urls,
        "error": None,
    }
