"""Subprocess entrypoint for isolated HTML & PDF extraction (ADR 0006, 1a T-05, 1f §4.2-4.4).

Invoked as: python -m smartrss.extract.runner

Supports two stdin protocols:
1. Legacy JSON-only single line (1a): {"url": ..., "html": ... | "html_b64": ...}
2. Binary-framed protocol (1f):
   Line 1: JSON header terminated by '\\n' with {"mode": "html" | "pdf", ...}
   Remaining stdin bytes: raw HTML or PDF bytes (zero base64 inflation, zero temp files).
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import logging
import math
import re
import resource
import sys
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

MAX_EXTRACTED_CHARS = 500_000
MAX_EXTRACTED_UTF8_BYTES = 900_000  # Fits safely within parent's 1 MiB stdout cap even for CJK/JSON
CPU_LIMIT_SECONDS = 15
PDF_CPU_LIMIT_SECONDS = 30
HTML_RLIMIT_AS_MIB = 512
PDF_RLIMIT_AS_MIB = 512
MEMORY_LIMIT_BYTES = HTML_RLIMIT_AS_MIB * 1024 * 1024  # 512 MiB
FSIZE_LIMIT_BYTES = 0
NOFILE_LIMIT = 64

MAX_DOM_DEPTH = 128
MAX_EXTRACTED_LINKS = 30
MAX_EXTRACTED_LINKS_BYTES = 32_768  # 32 KiB final serialized UTF-8 JSON cap (S6)
MAX_DIGEST_EXTRACTED_LINKS = 120
MAX_DIGEST_EXTRACTED_LINKS_BYTES = 131_072  # 128 KiB serialized links cap for digests (1h, S6)
MAX_DIGEST_HTML_BYTES = 262_144  # 256 KiB sanitized structural HTML cap (1h, S6)
MAX_DIGEST_TEXT_UTF8_BYTES = 500_000  # Ensures text + html + links stays < 1 MiB stdout cap (S6)
MAX_ANCHOR_CHARS = 160
MAX_CONTEXT_CHARS = 240
MAX_TITLE_CHARS = 500

HARD_MAX_PDF_PAGES = 500
DEFAULT_MAX_PDF_PAGES = 50
MAX_PDF_EXTRACTED_CHARS = 250_000
MAX_PDF_EXTRACTED_UTF8_BYTES = 500_000
DEFAULT_MAX_PDF_EXCERPT_CHARS = 32_000
MIN_PDF_NON_WS_CHARS = 100
PDF_MAGIC_PREFIX_BYTES = 1024

_SKIP_LINK_SUBTREES: frozenset[str] = frozenset(
    {"nav", "header", "footer", "aside", "script", "style", "noscript"}
)
_BLOCKED_ASSET_EXTENSIONS: tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".css",
    ".js",
    ".mp3",
    ".mp4",
    ".m4a",
    ".wav",
    ".mov",
    ".avi",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".zip",
    ".gz",
    ".tar",
)
_BLOCKED_URL_SUBSTRINGS: tuple[str, ...] = (
    "twitter.com/intent",
    "x.com/intent",
    "facebook.com/sharer",
    "linkedin.com/sharing",
    "/login",
    "/signin",
    "/signup",
    "/register",
    "/subscribe",
    "/tag/",
    "/tags/",
    "/category/",
    "/categories/",
)
_HIGH_PRIORITY_HOSTS: frozenset[str] = frozenset(
    {
        "arxiv.org",
        "export.arxiv.org",
        "openreview.net",
        "aclanthology.org",
        "biorxiv.org",
        "medrxiv.org",
        "papers.ssrn.com",
        "doi.org",
        "github.com",
        "gitlab.com",
        "codeberg.org",
        "huggingface.co",
        "datatracker.ietf.org",
    }
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_REFERENCES_HEADING_RE = re.compile(
    r"(?im)^[ \t]*(?:\d+\.?\s+)?(?:references|bibliography|works\s+cited)[ \t]*$"
)
_GENERIC_PDF_TITLES: frozenset[str] = frozenset(
    {"untitled", "document", "slide 1", "powerpoint presentation"}
)


def _apply_rlimits(
    *, cpu_seconds: int = CPU_LIMIT_SECONDS, memory_mib: int = HTML_RLIMIT_AS_MIB
) -> None:
    cpu = max(1, min(int(cpu_seconds), PDF_CPU_LIMIT_SECONDS))
    mem_bytes = int(memory_mib) * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
    resource.setrlimit(resource.RLIMIT_FSIZE, (FSIZE_LIMIT_BYTES, FSIZE_LIMIT_BYTES))
    soft_nofile, hard_nofile = resource.getrlimit(resource.RLIMIT_NOFILE)
    target_nofile = min(NOFILE_LIMIT, hard_nofile) if hard_nofile > 0 else NOFILE_LIMIT
    if soft_nofile > target_nofile:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target_nofile, target_nofile))


def _truncate_text(
    text: str,
    max_chars: int = MAX_EXTRACTED_CHARS,
    *,
    max_utf8_bytes: int = MAX_EXTRACTED_UTF8_BYTES,
) -> str:
    if len(text) > max_chars:
        text = text[:max_chars]
    encoded = text.encode("utf-8")
    if len(encoded) > max_utf8_bytes:
        text = encoded[:max_utf8_bytes].decode("utf-8", errors="ignore")
    return text


def _clean_text(text: str) -> str:
    cleaned = _CONTROL_CHARS_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def _normalize_link_url(href: str, base_url: str | None) -> str | None:
    raw = href.strip()
    if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    resolved = urljoin(base_url, raw) if base_url else raw
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in resolved):
        return None
    parts = urlsplit(resolved)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if not parts.hostname:
        return None
    # Strip embedded credentials and fragment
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
    lowered = cleaned.lower()
    path_lower = (parts.path or "").lower()
    if any(path_lower.endswith(ext) for ext in _BLOCKED_ASSET_EXTENSIONS):
        return None
    if any(token in lowered for token in _BLOCKED_URL_SUBSTRINGS):
        return None
    return cleaned


def _link_priority_key(link: dict[str, str], order_idx: int) -> tuple[int, int]:
    url = link["url"]
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = (parts.path or "").lower()
    if path.endswith(".pdf") or host in (
        "arxiv.org",
        "export.arxiv.org",
        "openreview.net",
        "aclanthology.org",
    ):
        return (0, order_idx)
    if host in _HIGH_PRIORITY_HOSTS:
        return (1, order_idx)
    return (2, order_idx)


def _bound_links_serialized(
    links: list[dict[str, str]],
    *,
    max_links: int = MAX_EXTRACTED_LINKS,
    max_bytes: int = MAX_EXTRACTED_LINKS_BYTES,
    preserve_link_order: bool = False,
) -> list[dict[str, str]]:
    if preserve_link_order:
        ordered = links
    else:
        ordered = [
            link
            for _idx, link in sorted(
                enumerate(links),
                key=lambda pair: _link_priority_key(pair[1], pair[0]),
            )
        ]
    bounded: list[dict[str, str]] = []
    for item in ordered[:max_links]:
        candidate = [*bounded, item]
        if (
            len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            > max_bytes
        ):
            break
        bounded = candidate
    return bounded


def _extract_html_links_and_title(
    html_bytes: bytes,
    *,
    base_url: str | None,
    max_links: int = MAX_EXTRACTED_LINKS,
    max_links_bytes: int = MAX_EXTRACTED_LINKS_BYTES,
    preserve_link_order: bool = False,
    collect_links: bool = True,
) -> tuple[str | None, list[dict[str, str]]]:
    """Iteratively parse HTML via lxml.html.parse(BytesIO) with MAX_DOM_DEPTH cap (S1, S5, S6)."""
    from lxml import html as lxml_html

    from smartrss.domain.url_canon import canonicalize_url

    parser = lxml_html.HTMLParser(remove_comments=True, recover=True)
    tree = lxml_html.parse(io.BytesIO(html_bytes), parser)
    root = tree.getroot()
    if root is None:
        return None, []

    base_canon: str | None = None
    if base_url:
        try:
            base_canon = canonicalize_url(base_url)
        except Exception:
            base_canon = None

    title: str | None = None
    seen_canon: set[str] = set()
    collected: list[dict[str, str]] = []

    # Iterative DFS stack: (element, depth, parent_element)
    stack: list[tuple[Any, int, Any | None]] = [(root, 0, None)]
    while stack:
        elem, depth, parent = stack.pop()
        if depth > MAX_DOM_DEPTH:
            continue
        tag = elem.tag if isinstance(elem.tag, str) else ""
        tag_lower = tag.lower()
        if tag_lower in _SKIP_LINK_SUBTREES:
            continue
        if tag_lower == "title" and title is None:
            raw_title = _clean_text("".join(elem.itertext()))
            if raw_title:
                title = raw_title[:MAX_TITLE_CHARS]
                if not collect_links:
                    break

        if collect_links and tag_lower == "a":
            href = elem.get("href")
            if isinstance(href, str) and href.strip():
                normalized = _normalize_link_url(href, base_url)
                if normalized is not None:
                    try:
                        canon = canonicalize_url(normalized)
                    except Exception:
                        canon = normalized
                    if canon != base_canon and canon not in seen_canon:
                        seen_canon.add(canon)
                        anchor_text = _clean_text("".join(elem.itertext()))[:MAX_ANCHOR_CHARS]
                        context_source = parent if parent is not None else elem
                        context_text = _clean_text("".join(context_source.itertext()))[
                            :MAX_CONTEXT_CHARS
                        ]
                        collected.append(
                            {
                                "url": normalized,
                                "anchor_text": anchor_text,
                                "context_snippet": context_text,
                            }
                        )

        children = list(elem)
        for child in reversed(children):
            stack.append((child, depth + 1, elem))

    return title, _bound_links_serialized(
        collected,
        max_links=max_links,
        max_bytes=max_links_bytes,
        preserve_link_order=preserve_link_order,
    )


def _strip_trailing_references(text: str) -> str:
    """Strip trailing References/Bibliography section if it appears in the final 40% of the doc."""
    if not text:
        return text
    min_offset = int(len(text) * 0.60)
    last_match: re.Match[str] | None = None
    for match in _REFERENCES_HEADING_RE.finditer(text):
        if match.start() >= min_offset:
            last_match = match
    if last_match is not None:
        return text[: last_match.start()].rstrip()
    return text


def _snap_head(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    chunk = text[:limit]
    nl = chunk.rfind("\n")
    if nl >= int(limit * 0.7):
        return chunk[:nl].rstrip()
    sp = chunk.rfind(" ")
    if sp >= int(limit * 0.7):
        return chunk[:sp].rstrip()
    return chunk.rstrip()


def _snap_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    chunk = text[-limit:]
    nl = chunk.find("\n")
    if 0 <= nl <= int(limit * 0.3):
        return chunk[nl + 1 :].lstrip()
    sp = chunk.find(" ")
    if 0 <= sp <= int(limit * 0.3):
        return chunk[sp + 1 :].lstrip()
    return chunk.lstrip()


def _head_tail_excerpt(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    marker = "\n\n[... middle excerpt omitted ...]\n\n"
    avail = max(200, max_chars - len(marker))
    head_limit = int(avail * 0.70)
    tail_limit = max(100, avail - head_limit)
    head = _snap_head(text, head_limit)
    tail = _snap_tail(text, tail_limit)
    return f"{head}{marker}{tail}", True


def _extract_pdf_title(metadata: dict[str, Any] | None, first_page_text: str) -> str | None:
    if metadata:
        raw_meta = str(metadata.get("title") or "").strip()
        cleaned_meta = _clean_text(raw_meta)
        lowered = cleaned_meta.lower()
        if (
            cleaned_meta
            and lowered not in _GENERIC_PDF_TITLES
            and not lowered.startswith(("microsoft word", "arxiv:"))
            and len(cleaned_meta) >= 4
        ):
            return cleaned_meta[:MAX_TITLE_CHARS]

    for line in first_page_text.splitlines():
        cand = _clean_text(line)
        if len(cand) >= 6 and not cand.lower().startswith("arxiv:"):
            return cand[:MAX_TITLE_CHARS]
    return None


def _extract_pdf_bytes(
    pdf_bytes: bytes,
    *,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
    hard_max_pages: int = HARD_MAX_PDF_PAGES,
    max_extracted_chars: int = MAX_PDF_EXTRACTED_CHARS,
    max_excerpt_chars: int = DEFAULT_MAX_PDF_EXCERPT_CHARS,
) -> dict[str, Any]:
    """Parse raw PDF bytes purely in-memory via PyMuPDF under strict caps (S1, S5, F-01)."""
    if b"%PDF-" not in pdf_bytes[:PDF_MAGIC_PREFIX_BYTES]:
        return {
            "ok": False,
            "status": "skipped_guardrail",
            "title": None,
            "excerpt": None,
            "page_count": None,
            "pages_extracted": 0,
            "truncated": False,
            "error": "Invalid PDF header",
        }

    import pymupdf

    doc: Any = None
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")  # type: ignore[no-untyped-call]
        if bool(getattr(doc, "needs_pass", False)) or bool(getattr(doc, "is_encrypted", False)):
            return {
                "ok": False,
                "status": "skipped_guardrail",
                "title": None,
                "excerpt": None,
                "page_count": None,
                "pages_extracted": 0,
                "truncated": False,
                "error": "Encrypted or password-protected PDF",
            }

        page_count = int(doc.page_count)
        if page_count <= 0:
            return {
                "ok": False,
                "status": "failed",
                "title": None,
                "excerpt": None,
                "page_count": 0,
                "pages_extracted": 0,
                "truncated": False,
                "error": "PDF contains 0 pages",
            }

        if page_count > hard_max_pages:
            return {
                "ok": False,
                "status": "skipped_guardrail",
                "title": None,
                "excerpt": None,
                "page_count": page_count,
                "pages_extracted": 0,
                "truncated": False,
                "error": f"PDF exceeds hard page safety ceiling ({page_count} > {hard_max_pages})",
            }

        truncated = False
        if page_count > max_pages:
            head_count = max(1, math.floor(max_pages * 0.8))
            tail_count = max(0, max_pages - head_count)
            head_indices = list(range(head_count))
            tail_start = max(head_count, page_count - tail_count)
            tail_indices = list(range(tail_start, page_count))
            selected_indices = head_indices + tail_indices
            truncated = True
        else:
            selected_indices = list(range(page_count))

        page_texts: list[str] = []
        total_chars = 0
        total_utf8_bytes = 0
        pages_extracted = 0

        for idx in selected_indices:
            page = doc.load_page(idx)
            raw_page_text = page.get_text("text")
            if not isinstance(raw_page_text, str):
                raw_page_text = str(raw_page_text or "")
            pages_extracted += 1
            page_bytes = len(raw_page_text.encode("utf-8"))
            if (
                total_chars + len(raw_page_text) > max_extracted_chars
                or total_utf8_bytes + page_bytes > MAX_PDF_EXTRACTED_UTF8_BYTES
            ):
                remaining_chars = max(0, max_extracted_chars - total_chars)
                if remaining_chars > 0:
                    slice_text = raw_page_text[:remaining_chars]
                    slice_bytes = slice_text.encode("utf-8")
                    rem_bytes = max(0, MAX_PDF_EXTRACTED_UTF8_BYTES - total_utf8_bytes)
                    if len(slice_bytes) > rem_bytes:
                        slice_text = slice_bytes[:rem_bytes].decode("utf-8", errors="ignore")
                    page_texts.append(slice_text)
                truncated = True
                break
            page_texts.append(raw_page_text)
            total_chars += len(raw_page_text)
            total_utf8_bytes += page_bytes

        first_page_text = page_texts[0] if page_texts else ""
        title = _extract_pdf_title(getattr(doc, "metadata", None), first_page_text)
        joined = _clean_text("\n\n".join(page_texts))
        non_ws_len = len(re.sub(r"\s+", "", joined))
        if non_ws_len < MIN_PDF_NON_WS_CHARS:
            return {
                "ok": False,
                "status": "skipped_guardrail",
                "title": title,
                "excerpt": None,
                "page_count": page_count,
                "pages_extracted": pages_extracted,
                "truncated": truncated,
                "error": "No extractable text (scanned or image-only PDF)",
            }

        stripped = _strip_trailing_references(joined)
        excerpt, excerpt_truncated = _head_tail_excerpt(stripped, max_excerpt_chars)
        truncated = truncated or excerpt_truncated
        return {
            "ok": True,
            "status": "ok",
            "title": title,
            "excerpt": excerpt,
            "page_count": page_count,
            "pages_extracted": pages_extracted,
            "truncated": truncated,
            "error": None,
        }
    except (RuntimeError, MemoryError) as exc:
        msg = str(exc).lower()
        is_mem = isinstance(exc, MemoryError) or any(
            kw in msg for kw in ("calloc", "malloc", "realloc", "memory", "alloc", "out of mem")
        )
        return {
            "ok": False,
            "status": "failed",
            "title": None,
            "excerpt": None,
            "page_count": None,
            "pages_extracted": 0,
            "truncated": False,
            "error": "PDF exceeded memory limit"
            if is_mem
            else f"PDF parsing failed: {type(exc).__name__}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": "failed",
            "title": None,
            "excerpt": None,
            "page_count": None,
            "pages_extracted": 0,
            "truncated": False,
            "error": f"PDF parsing failed: {type(exc).__name__}",
        }
    finally:
        if doc is not None:
            with contextlib.suppress(Exception):
                doc.close()


def _handle_html_mode(header: dict[str, Any], raw_bytes: bytes | None) -> dict[str, Any]:
    url = header.get("url")
    if url is not None and not isinstance(url, str):
        url = str(url)
    base_url = header.get("base_url") if isinstance(header.get("base_url"), str) else url
    max_chars = int(header.get("max_chars", MAX_EXTRACTED_CHARS))
    extract_links = bool(header.get("extract_links", False))
    max_links = int(header.get("max_links", MAX_EXTRACTED_LINKS))
    max_links_bytes = int(header.get("max_links_bytes", MAX_EXTRACTED_LINKS_BYTES))
    preserve_link_order = bool(header.get("preserve_link_order", False))
    keep_digest_html = bool(header.get("keep_digest_html", False))
    max_digest_html_bytes = min(
        int(header.get("max_digest_html_bytes", MAX_DIGEST_HTML_BYTES)),
        MAX_DIGEST_HTML_BYTES,
    )
    charset = header.get("charset") if isinstance(header.get("charset"), str) else None

    filecontent: str | bytes
    html_bytes_for_links: bytes
    if raw_bytes is not None and header.get("mode") == "html":
        html_bytes_for_links = raw_bytes
        if charset:
            try:
                filecontent = raw_bytes.decode(charset, errors="replace")
            except LookupError:
                filecontent = raw_bytes
        else:
            filecontent = raw_bytes
    else:
        html_b64 = header.get("html_b64")
        html_str = header.get("html")
        if isinstance(html_b64, str) and html_b64:
            decoded_bytes = base64.b64decode(html_b64.encode("ascii"))
            filecontent = decoded_bytes
            html_bytes_for_links = decoded_bytes
        elif isinstance(html_str, str):
            filecontent = html_str
            html_bytes_for_links = html_str.encode("utf-8", errors="replace")
        else:
            raise ValueError("Missing 'html' or 'html_b64' field")

    import trafilatura

    extracted = trafilatura.extract(
        filecontent,
        url=url,
        include_comments=False,
        include_tables=True,
        favor_recall=True,
    )
    text_utf8_cap = MAX_DIGEST_TEXT_UTF8_BYTES if keep_digest_html else MAX_EXTRACTED_UTF8_BYTES
    text = (
        _truncate_text(extracted.strip(), max_chars=max_chars, max_utf8_bytes=text_utf8_cap)
        if extracted
        else None
    )
    title: str | None = None
    links: list[dict[str, str]] = []
    sanitized_html: str | None = None
    page_paywall_detected = False
    if html_bytes_for_links:
        try:
            title, links = _extract_html_links_and_title(
                html_bytes_for_links,
                base_url=base_url,
                max_links=max_links,
                max_links_bytes=max_links_bytes,
                preserve_link_order=preserve_link_order,
                collect_links=extract_links,
            )
        except Exception:  # noqa: BLE001
            title, links = None, []

        if keep_digest_html:
            try:
                from smartrss.extract.html_ops import (
                    detect_page_paywall_markers,
                    sanitize_digest_html_bytes,
                )

                # HD-04-F1: Detect paywall markers on RAW page BEFORE sanitization drops <form>
                page_paywall_detected = detect_page_paywall_markers(html_bytes_for_links)
                sanitized_html = sanitize_digest_html_bytes(
                    html_bytes_for_links,
                    base_url=base_url,
                    max_bytes=max_digest_html_bytes,
                )
            except Exception:  # noqa: BLE001
                sanitized_html = None

    return {
        "ok": bool(text),
        "text": text,
        "title": title,
        "links": links,
        "sanitized_html": sanitized_html,
        "page_paywall_detected": page_paywall_detected,
        "error": None if text else "No main content extracted",
    }


def _handle_discover_links_mode(header: dict[str, Any], raw_bytes: bytes) -> dict[str, Any]:
    from smartrss.extract.html_ops import extract_discovery_links_bytes

    url = header.get("url")
    if url is not None and not isinstance(url, str):
        url = str(url)
    base_url = header.get("base_url") if isinstance(header.get("base_url"), str) else url
    return extract_discovery_links_bytes(raw_bytes, base_url=base_url)


def main() -> int:
    # Silence all third-party logging before importing lxml/trafilatura/pymupdf
    logging.disable(logging.CRITICAL)

    try:
        header_line = sys.stdin.buffer.readline(65_536)
        if not header_line:
            raise ValueError("Empty stdin payload")
        header = json.loads(header_line.decode("utf-8"))
        if not isinstance(header, dict):
            raise ValueError("Extractor header must be a JSON object")

        mode = header.get("mode")
        if mode == "pdf":
            cpu_limit = int(header.get("cpu_limit_seconds", PDF_CPU_LIMIT_SECONDS))
            _apply_rlimits(cpu_seconds=cpu_limit, memory_mib=PDF_RLIMIT_AS_MIB)
            pdf_bytes = sys.stdin.buffer.read()
            result = _extract_pdf_bytes(
                pdf_bytes,
                max_pages=int(header.get("max_pages", DEFAULT_MAX_PDF_PAGES)),
                hard_max_pages=int(header.get("hard_max_pages", HARD_MAX_PDF_PAGES)),
                max_extracted_chars=int(header.get("max_extracted_chars", MAX_PDF_EXTRACTED_CHARS)),
                max_excerpt_chars=int(
                    header.get("max_excerpt_chars", DEFAULT_MAX_PDF_EXCERPT_CHARS)
                ),
            )
        elif mode == "discover_links":
            cpu_limit = int(header.get("cpu_limit_seconds", CPU_LIMIT_SECONDS))
            _apply_rlimits(cpu_seconds=cpu_limit, memory_mib=HTML_RLIMIT_AS_MIB)
            html_bytes = sys.stdin.buffer.read()
            result = _handle_discover_links_mode(header, html_bytes)
        else:
            cpu_limit = int(header.get("cpu_limit_seconds", CPU_LIMIT_SECONDS))
            _apply_rlimits(cpu_seconds=cpu_limit, memory_mib=HTML_RLIMIT_AS_MIB)
            trailing = sys.stdin.buffer.read() if mode == "html" else None
            result = _handle_html_mode(header, trailing)

        sys.stdout.write(json.dumps(result, ensure_ascii=False))
        sys.stdout.flush()
        return 0
    except Exception as exc:  # noqa: BLE001
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "status": "failed",
                    "text": None,
                    "title": None,
                    "links": [],
                    "excerpt": None,
                    "page_count": None,
                    "pages_extracted": 0,
                    "truncated": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        )
        sys.stdout.flush()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
