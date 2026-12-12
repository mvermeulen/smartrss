"""Pure, deterministic primary-source detection, URL rewriting & policy rules (1f §5, F-12)."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import parse_qs, unquote, urljoin, urlsplit, urlunsplit

from smartrss.domain.fts_text import MAX_HTML_PARSE_CHARS
from smartrss.domain.url_canon import canonicalize_url

SourceType = Literal["pdf", "arxiv", "html", "repo", "other"]
TriggerReason = Literal["feed_policy", "heuristic", "user_request"]
ArxivVariant = Literal["pdf", "html", "abs"]

MIN_CANDIDATE_SCORE = 30
USER_REQUEST_MIN_CANDIDATE_SCORE = 15
HEURISTIC_TRIGGER_THRESHOLD = 60
HOP2_MIN_SCORE = 80
MAX_GUIDANCE_KEYWORDS = 32
MAX_ERROR_MESSAGE_CHARS = 500

_ARXIV_ID_RE = re.compile(
    r"^/(?:abs|html|pdf)/([a-z\-]+(?:\.[a-z]{2})?/\d{7}|\d{4}\.\d{4,5})(?:v(\d+))?(?:\.pdf)?/?$",
    re.IGNORECASE,
)
_ARXIV_DOI_RE = re.compile(
    r"^/10\.48550/arxiv\.([a-z\-]+(?:\.[a-z]{2})?/\d{7}|\d{4}\.\d{4,5})(?:v(\d+))?/?$",
    re.IGNORECASE,
)
_DOI_PATH_RE = re.compile(r"^/10\.\d{4,9}/\S+$")
_BIORXIV_PAPER_RE = re.compile(
    r"^/content/(?:10\.\d{4,9}/[^\s/?#]+|early/\d{4}/\d{2}/\d{2}/[^\s/?#]+)$",
    re.IGNORECASE,
)
_HF_PAPER_RE = re.compile(r"^/papers/(\d{4}\.\d{4,5})(?:v(\d+))?/?$", re.IGNORECASE)
_ACL_PAPER_RE = re.compile(r"^/([A-Z]\d{2}-\d{4}|\d{4}\.[a-z0-9\-]+\.\d+)/?$", re.IGNORECASE)
_GITHUB_REPO_RE = re.compile(
    r"^/([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+)(?:/(?:tree|blob|releases)/.*|/?)$"
)
_HF_DATASET_OR_SPACE_REPO_RE = re.compile(
    r"^/(?:datasets|spaces)/([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+)"
    r"(?:/(?:tree|blob|viewer|resolve)/.*|/?)$",
    re.IGNORECASE,
)
_HF_MODEL_REPO_RE = re.compile(
    r"^/([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+)(?:/(?:tree|blob|resolve)/.*|/?)$"
)
_GITLAB_REPO_RE = re.compile(
    r"^/([A-Za-z0-9_.\-]+)(?:/[A-Za-z0-9_.\-]+)+(?:/-/(?:tree|blob|releases)/.*|/?)$"
)
_CODEBERG_REPO_RE = re.compile(
    r"^/([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+)(?:/(?:src|releases)/.*|/?)$"
)
_REPO_HOST_RESERVED_NAV_SEGMENTS: dict[str, frozenset[str]] = {
    "github.com": frozenset(
        {
            "about",
            "apps",
            "collections",
            "customer-stories",
            "enterprise",
            "explore",
            "features",
            "issues",
            "login",
            "marketplace",
            "notifications",
            "orgs",
            "pricing",
            "pulls",
            "readme",
            "resources",
            "security",
            "settings",
            "signup",
            "site",
            "solutions",
            "sponsors",
            "topics",
        }
    ),
    "huggingface.co": frozenset(
        {
            "about",
            "brand",
            "chat",
            "collections",
            "course",
            "datasets",
            "docs",
            "enterprise",
            "evaluate-metric",
            "hardware",
            "inference-endpoints",
            "join",
            "languages",
            "learn",
            "login",
            "models",
            "organizations",
            "papers",
            "posts",
            "pricing",
            "privacy",
            "security",
            "settings",
            "signup",
            "spaces",
            "support",
            "tasks",
            "terms-of-service",
        }
    ),
    "gitlab.com": frozenset(
        {
            "about",
            "admin",
            "company",
            "customers",
            "dashboard",
            "explore",
            "features",
            "groups",
            "help",
            "login",
            "pricing",
            "privacy",
            "projects",
            "search",
            "signin",
            "signup",
            "snippets",
            "solutions",
            "terms",
            "topics",
            "users",
        }
    ),
    "codeberg.org": frozenset(
        {
            "about",
            "admin",
            "api",
            "assets",
            "attachments",
            "avatars",
            "explore",
            "issues",
            "login",
            "milestones",
            "notifications",
            "org",
            "pulls",
            "repo",
            "signup",
            "user",
        }
    ),
}

_TIER_A_PAPER_HOSTS: frozenset[str] = frozenset(
    {
        "arxiv.org",
        "export.arxiv.org",
        "openreview.net",
        "aclanthology.org",
        "biorxiv.org",
        "www.biorxiv.org",
        "medrxiv.org",
        "www.medrxiv.org",
        "papers.ssrn.com",
        "doi.org",
        "dx.doi.org",
    }
)
_REPO_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "gitlab.com",
        "codeberg.org",
        "huggingface.co",
    }
)
_SPEC_HOSTS: frozenset[str] = frozenset(
    {
        "datatracker.ietf.org",
        "www.w3.org",
        "w3.org",
    }
)
_SOCIAL_DISCUSSION_HOSTS: frozenset[str] = frozenset(
    {
        "reddit.com",
        "www.reddit.com",
        "old.reddit.com",
        "news.ycombinator.com",
        "lobste.rs",
        "x.com",
        "twitter.com",
        "www.twitter.com",
        "mastodon.social",
        "bsky.app",
    }
)
_SAME_SITE_NAV_SEGMENTS: tuple[str, ...] = (
    "/author/",
    "/authors/",
    "/profile/",
    "/user/",
    "/users/",
    "/tag/",
    "/tags/",
    "/category/",
    "/categories/",
    "/about",
    "/contact",
    "/privacy",
    "/terms",
    "/login",
    "/signin",
    "/signup",
    "/subscribe",
)
# TR-01: Universal nav, search, newsletter/signup, shortener & generic platform noise filters
_UNIVERSAL_NOISE_PATH_SEGMENTS: tuple[str, ...] = (
    "/search",
    "/newsletter",
    "/newsletters",
    "/subscribe",
    "/signup",
    "/signin",
    "/login",
)
_LINK_SHORTENER_HOSTS: frozenset[str] = frozenset(
    {
        "bit.ly",
        "t.co",
        "tinyurl.com",
        "ow.ly",
        "buff.ly",
        "lnkd.in",
        "goo.gl",
        "dlvr.it",
        "ift.tt",
        "trib.al",
    }
)
_GENERIC_PLATFORM_HOSTS: frozenset[str] = frozenset(
    {
        "substack.com",
        "www.substack.com",
        "medium.com",
        "www.medium.com",
        "ghost.org",
        "www.ghost.org",
        "beehiiv.com",
        "www.beehiiv.com",
        "buttondown.email",
        "www.buttondown.email",
        "mailchimp.com",
        "www.mailchimp.com",
    }
)
_AUTHOR_PROFILE_RE = re.compile(
    r"^/@[^/]+(?:/(?:about|notes|posts|subscribers)?)?/?$", re.IGNORECASE
)
_NOISE_SUBDOMAIN_PREFIXES: tuple[str, ...] = ("forms.", "subscribe.")
PDF_MIN_THROUGHPUT_BYTES_PER_SEC = 64 * 1024
MAX_RESEARCH_SOURCE_WALL_SECONDS = 180
MAX_RESEARCH_ITEM_DEADLINE_SECONDS = 300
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
_PRIMARY_SOURCE_CUES: tuple[str, ...] = (
    "paper",
    "preprint",
    "pdf",
    "whitepaper",
    "technical report",
    "arxiv",
    "full report",
    "official blog",
    "release notes",
    "source code",
    "repository",
    "benchmark",
    "rfc",
    "specification",
    "announcement",
)
_GUIDANCE_STOPWORDS: frozenset[str] = frozenset(
    {
        "this",
        "that",
        "with",
        "from",
        "into",
        "about",
        "when",
        "where",
        "what",
        "which",
        "their",
        "there",
        "have",
        "been",
        "will",
        "would",
        "could",
        "should",
        "always",
        "never",
        "only",
        "also",
        "more",
        "most",
        "very",
        "just",
        "than",
        "then",
        "them",
        "they",
        "feed",
        "feeds",
        "link",
        "links",
        "follow",
        "fetch",
        "check",
        "look",
    }
)
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9\-_]{3,}")
_WS_RE = re.compile(r"\s+")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_ABS_PATH_RE = re.compile(r"(?:/[A-Za-z0-9._\-]+){2,}")

TRIGGER_RANK: dict[str, int] = {
    "heuristic": 1,
    "feed_policy": 2,
    "user_request": 3,
}


@dataclass(frozen=True, slots=True)
class ExtractedLink:
    url: str
    anchor_text: str = ""
    context_snippet: str = ""


@dataclass(frozen=True, slots=True)
class ResearchCandidate:
    source_url: str
    canonical_source_url: str
    source_type: SourceType
    score: int
    hop_depth: int
    is_pdf_target: bool
    anchor_text: str = ""
    context_snippet: str = ""


class _SummaryLinkHTMLParser(HTMLParser):
    """Linear-time, non-recursive stdlib HTML link harvester for raw_summary (F-12, S5)."""

    def __init__(self, base_url: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._skip_depth = 0
        self._in_a = False
        self._current_href: str | None = None
        self._anchor_chunks: list[str] = []
        self._text_tail: list[str] = []
        self.links: list[ExtractedLink] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tl = tag.lower()
        if tl in ("script", "style", "nav", "footer"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if tl == "a" and not self._in_a:
            for k, v in attrs:
                if k.lower() == "href" and v:
                    self._in_a = True
                    self._current_href = v.strip()
                    self._anchor_chunks = []
                    break

    def handle_endtag(self, tag: str) -> None:
        tl = tag.lower()
        if tl in ("script", "style", "nav", "footer"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if tl == "a" and self._in_a:
            href = self._current_href
            anchor = _WS_RE.sub(" ", "".join(self._anchor_chunks)).strip()[:160]
            ctx = _WS_RE.sub(" ", "".join(self._text_tail[-8:]) + " " + anchor).strip()[:240]
            self._in_a = False
            self._current_href = None
            self._anchor_chunks = []
            if href:
                cleaned = sanitize_external_url(href, base_url=self._base_url)
                if cleaned is not None:
                    self.links.append(
                        ExtractedLink(url=cleaned, anchor_text=anchor, context_snippet=ctx)
                    )

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        if self._in_a:
            self._anchor_chunks.append(data)
        self._text_tail.append(data[:80])
        if len(self._text_tail) > 16:
            self._text_tail = self._text_tail[-8:]


def sanitize_external_url(url: str, *, base_url: str | None = None) -> str | None:
    """Validate and clean an http(s) URL, stripping credentials, control chars, and fragments."""
    raw = url.strip()
    if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    resolved = urljoin(base_url, raw) if base_url else raw
    if _CONTROL_RE.search(resolved):
        return None
    parts = urlsplit(resolved)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if not parts.hostname:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname.lower()
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    cleaned = urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))
    path_lower = (parts.path or "").lower()
    if any(path_lower.endswith(ext) for ext in _BLOCKED_ASSET_EXTENSIONS):
        return None
    return cleaned


def extract_links_from_summary_html(
    raw_summary: str | None,
    *,
    base_url: str | None = None,
    max_input_chars: int = MAX_HTML_PARSE_CHARS,
) -> list[ExtractedLink]:
    """Harvest bounded sanitized http(s) links from raw_summary using stdlib HTMLParser (F-12)."""
    if not raw_summary:
        return []
    bounded = raw_summary[:max_input_chars]
    parser = _SummaryLinkHTMLParser(base_url=base_url)
    parser.feed(bounded)
    parser.close()
    seen: set[str] = set()
    deduped: list[ExtractedLink] = []
    for link in parser.links:
        try:
            canon = canonicalize_url(link.url)
        except Exception:
            canon = link.url
        if canon not in seen:
            seen.add(canon)
            deduped.append(link)
    return deduped


def extract_arxiv_paper_id(url: str) -> tuple[str, int | None] | None:
    """Return (lowercased_paper_id, version_or_none) if url identifies an arXiv paper."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    if host in ("arxiv.org", "export.arxiv.org"):
        m = _ARXIV_ID_RE.match(path)
        if m:
            return m.group(1).lower(), (int(m.group(2)) if m.group(2) else None)
    elif host == "huggingface.co":
        m = _HF_PAPER_RE.match(path)
        if m:
            return m.group(1).lower(), (int(m.group(2)) if m.group(2) else None)
    elif host in ("doi.org", "dx.doi.org"):
        m = _ARXIV_DOI_RE.match(unquote(path))
        if m:
            return m.group(1).lower(), (int(m.group(2)) if m.group(2) else None)
    return None


def is_recognized_paper_url(url: str) -> bool:
    """Return True iff url is a direct PDF or matches an allow-listed paper path (AR-01)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    path_lower = path.lower()

    if path_lower.endswith(".pdf"):
        return True
    if host in ("arxiv.org", "export.arxiv.org"):
        return bool(_ARXIV_ID_RE.match(path))
    if host == "huggingface.co":
        return bool(_HF_PAPER_RE.match(path))
    if host == "openreview.net":
        qs = parse_qs(parts.query)
        paper_ids = qs.get("id")
        return path_lower.rstrip("/") in ("/forum", "/pdf", "/attachment") and bool(
            paper_ids and paper_ids[0]
        )
    if host == "aclanthology.org":
        return bool(_ACL_PAPER_RE.match(path))
    if host in ("biorxiv.org", "www.biorxiv.org", "medrxiv.org", "www.medrxiv.org"):
        return bool(_BIORXIV_PAPER_RE.match(path))
    if host == "papers.ssrn.com":
        qs_lower = {k.lower(): v for k, v in parse_qs(parts.query).items()}
        has_id = bool(
            (qs_lower.get("abstract_id") and qs_lower["abstract_id"][0])
            or (qs_lower.get("abstractid") and qs_lower["abstractid"][0])
        )
        return path_lower.rstrip("/") in ("/sol3/papers.cfm", "/sol3/delivery.cfm") and has_id
    if host in ("doi.org", "dx.doi.org"):
        unquoted_path = unquote(path)
        return bool(_ARXIV_DOI_RE.match(unquoted_path) or _DOI_PATH_RE.match(unquoted_path))
    return False


def is_recognized_repo_url(url: str) -> bool:
    """Return True iff url matches a concrete repository path on a _REPO_HOSTS host (AR-01-F1)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    path_lower = path.lower()
    reserved = _REPO_HOST_RESERVED_NAV_SEGMENTS.get(host, frozenset())

    if host == "github.com":
        m = _GITHUB_REPO_RE.match(path)
        return bool(m and m.group(1).lower() not in reserved)
    if host == "huggingface.co":
        if _HF_DATASET_OR_SPACE_REPO_RE.match(path):
            return True
        m = _HF_MODEL_REPO_RE.match(path)
        return bool(m and m.group(1).lower() not in reserved and m.group(1).lower() != "blog")
    if host == "gitlab.com":
        if "/-/" in path_lower and not any(
            seg in path_lower for seg in ("/-/tree/", "/-/blob/", "/-/releases")
        ):
            return False
        m = _GITLAB_REPO_RE.match(path)
        return bool(m and m.group(1).lower() not in reserved and m.group(1).lower() != "blog")
    if host == "codeberg.org":
        m = _CODEBERG_REPO_RE.match(path)
        return bool(m and m.group(1).lower() not in reserved)
    return False


def _is_repo_host_nav_url(url: str) -> bool:
    """Return True if url is a non-repo docs/org/index/nav page on _REPO_HOSTS (AR-01-F1)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in _REPO_HOSTS:
        return False
    if is_recognized_repo_url(url) or is_recognized_paper_url(url):
        return False
    segs = [s for s in (parts.path or "").split("/") if s]
    if len(segs) < 2:
        return True
    reserved = _REPO_HOST_RESERVED_NAV_SEGMENTS.get(host, frozenset())
    return segs[0].lower() in reserved


def _is_non_paper_page_on_paper_host(url: str) -> bool:
    """Return True if url is on a Tier-A paper host but does not match a paper path (AR-01)."""
    host = (urlsplit(url).hostname or "").lower()
    return host in _TIER_A_PAPER_HOSTS and not is_recognized_paper_url(url)


def classify_arxiv_url_variant(url: str) -> ArxivVariant:
    """Classify an arXiv paper URL as 'pdf', 'html' (full text), or 'abs' (AR-03-F2)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path_lower = (parts.path or "").lower()
    if path_lower.startswith("/pdf/") or path_lower.endswith(".pdf"):
        return "pdf"
    if host in ("arxiv.org", "export.arxiv.org") and path_lower.startswith("/html/"):
        return "html"
    return "abs"


def _candidate_dedupe_key(eff_url: str, canon_url: str, *, is_pdf: bool) -> str:
    """Deduplicate arXiv candidates by version-agnostic paper ID & variant (AR-03, AR-03-F2)."""
    arxiv_info = extract_arxiv_paper_id(eff_url)
    if arxiv_info is not None:
        paper_id, _ver = arxiv_info
        variant: ArxivVariant = "pdf" if is_pdf else classify_arxiv_url_variant(eff_url)
        return f"arxiv:{paper_id}:{variant}"
    return canon_url


def _prefer_arxiv_candidate(
    existing: ResearchCandidate, incoming: ResearchCandidate
) -> ResearchCandidate:
    """Merge duplicate arXiv candidates: keep hop-0 item version, else unversioned (AR-03)."""
    merged_score = max(existing.score, incoming.score)
    if existing.hop_depth == 0:
        return replace(existing, score=merged_score)

    ex_info = extract_arxiv_paper_id(existing.source_url)
    in_info = extract_arxiv_paper_id(incoming.source_url)
    ex_ver = ex_info[1] if ex_info is not None else None
    in_ver = in_info[1] if in_info is not None else None

    if ex_ver is None and in_ver is not None:
        return replace(existing, score=merged_score)
    if in_ver is None and ex_ver is not None:
        return replace(incoming, score=merged_score)
    if ex_ver is not None and in_ver is not None and in_ver != ex_ver:
        winner = incoming if in_ver > ex_ver else existing
        return replace(winner, score=merged_score)
    winner = incoming if incoming.score > existing.score else existing
    return replace(winner, score=merged_score)


def _collect_visited_arxiv_keys(urls: Iterable[str]) -> set[tuple[str, ArxivVariant]]:
    keys: set[tuple[str, ArxivVariant]] = set()
    for url in urls:
        info = extract_arxiv_paper_id(url)
        if info is not None:
            keys.add((info[0], classify_arxiv_url_variant(url)))
    return keys


def rewrite_primary_source_url(
    url: str,
    *,
    allow_pdf_rewrite: bool,
) -> tuple[str, SourceType, bool]:
    """Rewrite known paper landing URLs to canonical PDFs when allowed -> (url, type, is_pdf)."""
    cleaned = sanitize_external_url(url)
    if cleaned is None:
        return url, "other", False

    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    path_lower = path.lower()

    # 1. arXiv (/abs/, /html/, /pdf/) — non-paper arXiv pages stay "html" (AR-01)
    if host in ("arxiv.org", "export.arxiv.org"):
        m = _ARXIV_ID_RE.match(path)
        if m:
            paper_id = m.group(1)
            ver = f"v{m.group(2)}" if m.group(2) else ""
            if path_lower.startswith("/pdf/"):
                return f"https://arxiv.org/pdf/{paper_id}{ver}.pdf", "arxiv", True
            if allow_pdf_rewrite:
                return f"https://arxiv.org/pdf/{paper_id}{ver}.pdf", "arxiv", True
            return cleaned, "arxiv", False
        if path_lower.endswith(".pdf"):
            return cleaned, "arxiv", True
        return cleaned, "html", False

    # 1b. arXiv-issued DOI (doi.org/10.48550/arXiv.<id>) -> canonical arXiv URL (AR-02)
    if host in ("doi.org", "dx.doi.org"):
        m = _ARXIV_DOI_RE.match(unquote(path))
        if m:
            paper_id = m.group(1)
            ver = f"v{m.group(2)}" if m.group(2) else ""
            if allow_pdf_rewrite:
                return f"https://arxiv.org/pdf/{paper_id}{ver}.pdf", "arxiv", True
            return f"https://arxiv.org/abs/{paper_id}{ver}", "arxiv", False

    # 2. HuggingFace papers -> arXiv PDF
    if host == "huggingface.co":
        m = _HF_PAPER_RE.match(path)
        if m:
            paper_id = m.group(1)
            ver = f"v{m.group(2)}" if m.group(2) else ""
            if allow_pdf_rewrite:
                return f"https://arxiv.org/pdf/{paper_id}{ver}.pdf", "arxiv", True
            return cleaned, "arxiv", False

    # 3. OpenReview forum -> pdf
    if host == "openreview.net":
        qs = parse_qs(parts.query)
        paper_ids = qs.get("id")
        if paper_ids and paper_ids[0]:
            oid = paper_ids[0]
            if path_lower.rstrip("/") == "/pdf":
                return f"https://openreview.net/pdf?id={oid}", "pdf", True
            if path_lower.rstrip("/") == "/forum":
                if allow_pdf_rewrite:
                    return f"https://openreview.net/pdf?id={oid}", "pdf", True
                return cleaned, "html", False

    # 4. ACL Anthology paper ID -> .pdf
    if host == "aclanthology.org":
        if path_lower.endswith(".pdf"):
            return cleaned, "pdf", True
        m = _ACL_PAPER_RE.match(path)
        if m:
            acl_id = m.group(1)
            if allow_pdf_rewrite:
                return f"https://aclanthology.org/{acl_id}.pdf", "pdf", True
            return cleaned, "html", False

    # 5. Direct .pdf URL
    if path_lower.endswith(".pdf"):
        return cleaned, "pdf", True

    # 6. Repositories & technical specs (concrete repo paths only, never host-only, AR-01-F1)
    if host in _REPO_HOSTS:
        if is_recognized_repo_url(cleaned):
            return cleaned, "repo", False
        return cleaned, "html", False

    if host in _SPEC_HOSTS and (path_lower.startswith("/doc/rfc") or path_lower.startswith("/tr/")):
        return cleaned, "repo", False

    return cleaned, "html", False


def _tokenize_guidance(guidance: str) -> frozenset[str]:
    if not guidance or not guidance.strip():
        return frozenset()
    tokens = [tok for tok in _WORD_RE.findall(guidance.lower()) if tok not in _GUIDANCE_STOPWORDS]
    return frozenset(tokens[:MAX_GUIDANCE_KEYWORDS])


def _is_outbound_noise_url(url: str) -> bool:
    """Return True if an outbound candidate URL is a nav/profile/search/signup/shortener page
    (TR-01)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    path_lower = path.lower()
    query_params = parse_qs(parts.query)

    # 1. Link shorteners & forms/subscribe subdomains
    if host in _LINK_SHORTENER_HOSTS:
        return True
    if any(host.startswith(prefix) for prefix in _NOISE_SUBDOMAIN_PREFIXES):
        return True

    # 2. Bare host root on outbound hops (e.g. https://substack.com/ or https://example.org/)
    if path in ("", "/") and not parts.query:
        return True

    # 3. Author/user profile paths (/@handle or /@handle/about|notes|posts)
    if _AUTHOR_PROFILE_RE.match(path):
        return True

    # 4. Search endpoints (/search, /search/..., ?s=, ?q=) & newsletter/signup pages
    if any(
        path_lower == seg or path_lower.startswith(f"{seg}/") or f"{seg}/" in path_lower
        for seg in _UNIVERSAL_NOISE_PATH_SEGMENTS
    ):
        return True
    if "s" in query_params or "q" in query_params:
        return True

    # 5. Generic publishing platform root/profile/promo links (keep specific posts like /p/slug or
    # /@u/post-slug)
    if host in _GENERIC_PLATFORM_HOSTS:
        segs = [s for s in path.split("/") if s]
        if not segs:
            return True
        if segs[0].startswith("@"):
            # Only allow /@user/<post-slug> with a substantive slug (not profile tabs)
            if len(segs) < 2 or segs[1].lower() in ("about", "notes", "posts", "subscribers"):
                return True
        elif segs[0].lower() in (
            "home",
            "about",
            "pricing",
            "discover",
            "browse",
            "top",
            "leaderboard",
            "inbox",
            "app",
            "subscribe",
            "sign-in",
            "signup",
            "features",
        ):
            return True

    return False


def _score_candidate(
    *,
    effective_url: str,
    original_url: str,
    source_type: SourceType,
    is_pdf_target: bool,
    item_host: str | None,
    anchor_text: str,
    context_snippet: str,
    guidance_tokens: frozenset[str],
    hop_depth: int,
) -> int:
    parts = urlsplit(effective_url)
    host = (parts.hostname or "").lower()
    path_lower = (parts.path or "").lower()
    orig_host = (urlsplit(original_url).hostname or "").lower()

    # Drop universal nav/profile/search/newsletter/shortener/platform-root noise on outbound hops
    # (TR-01)
    if hop_depth > 0 and (
        _is_outbound_noise_url(effective_url) or _is_outbound_noise_url(original_url)
    ):
        return -100

    # Drop non-paper pages on paper hosts & non-repo nav/docs pages on repo hosts (AR-01, AR-01-F1)
    if hop_depth > 0 and (
        _is_non_paper_page_on_paper_host(effective_url)
        or _is_non_paper_page_on_paper_host(original_url)
        or _is_repo_host_nav_url(effective_url)
        or _is_repo_host_nav_url(original_url)
    ):
        return -100

    # Drop same-site nav/profile/tag links on outbound hops
    if (
        hop_depth > 0
        and item_host
        and orig_host == item_host
        and any(seg in path_lower for seg in _SAME_SITE_NAV_SEGMENTS)
    ):
        return -100

    score = 0
    has_positive_content_signal = False

    # Tier A (+80): recognized paper URLs only, never host-only (AR-01)
    is_tier_a = (
        is_pdf_target
        or source_type in ("pdf", "arxiv")
        or is_recognized_paper_url(effective_url)
        or is_recognized_paper_url(original_url)
    )
    if is_tier_a:
        score += 80
        has_positive_content_signal = True
    elif source_type == "repo":
        score += 55
        has_positive_content_signal = True

    # Context / anchor cues (+25)
    combined_text = f"{anchor_text} {context_snippet}".lower()
    if any(cue in combined_text for cue in _PRIMARY_SOURCE_CUES):
        score += 25
        has_positive_content_signal = True

    # Per-feed guidance keyword boost (+20)
    if guidance_tokens:
        haystack = f"{effective_url.lower()} {combined_text}"
        if any(tok in haystack for tok in guidance_tokens):
            score += 20
            has_positive_content_signal = True

    # TR-01: External-domain bonus (+15) NEVER qualifies an arbitrary link without a content signal
    if hop_depth > 0 and not has_positive_content_signal:
        return 0

    # External domain bonus (+15)
    if hop_depth > 0 and item_host and host and host != item_host:
        score += 15

    # Social media discussion penalty (-50)
    if host in _SOCIAL_DISCUSSION_HOSTS:
        score -= 50

    return score


def _coerce_extracted_links(
    raw_links: Sequence[Mapping[str, Any]] | Sequence[ExtractedLink],
) -> list[ExtractedLink]:
    out: list[ExtractedLink] = []
    for entry in raw_links:
        if isinstance(entry, ExtractedLink):
            out.append(entry)
        elif isinstance(entry, Mapping):
            url = entry.get("url")
            if isinstance(url, str) and url.strip():
                out.append(
                    ExtractedLink(
                        url=url.strip(),
                        anchor_text=str(entry.get("anchor_text") or ""),
                        context_snippet=str(entry.get("context_snippet") or ""),
                    )
                )
    return out


def discover_candidates(
    *,
    item_raw_url: str,
    item_canonical_url: str,
    extracted_links: Sequence[Mapping[str, Any]] | Sequence[ExtractedLink] = (),
    summary_links: Sequence[ExtractedLink] = (),
    feed_research_policy: Mapping[str, Any] | None = None,
    effective_fetch_pdfs: bool = False,
    effective_max_hops: int = 1,
    max_sources: int = 2,
    trigger_reason: TriggerReason = "feed_policy",
    visited_canonical_urls: Iterable[str] = (),
) -> list[ResearchCandidate]:
    """Deterministically discover, score, filter, and rank primary-source candidates (1f §5.3)."""
    rp = feed_research_policy or {}
    feed_enabled = bool(rp.get("enabled", False))
    feed_fetch_pdfs = bool(rp.get("fetch_pdfs", False))
    guidance = str(rp.get("guidance") or "")
    guidance_tokens = _tokenize_guidance(guidance)
    item_host = (urlsplit(item_raw_url).hostname or "").lower() or None

    visited: set[str] = set(visited_canonical_urls)
    visited_arxiv_keys = _collect_visited_arxiv_keys(visited)
    candidates_by_key: dict[str, ResearchCandidate] = {}

    min_score = (
        USER_REQUEST_MIN_CANDIDATE_SCORE
        if trigger_reason == "user_request" and effective_max_hops >= 1
        else MIN_CANDIDATE_SCORE
    )
    pdf_only_mode = trigger_reason == "feed_policy" and feed_fetch_pdfs and not feed_enabled

    # Hop 0: Direct item URL (only if recognized paper URL / PDF / arXiv target)
    rewritten_item_url, item_src_type, item_is_pdf = rewrite_primary_source_url(
        item_raw_url, allow_pdf_rewrite=effective_fetch_pdfs
    )
    if item_is_pdf or item_src_type == "arxiv" or is_recognized_paper_url(item_raw_url):
        try:
            canon_direct = canonicalize_url(rewritten_item_url)
        except Exception:
            canon_direct = rewritten_item_url
        direct_arxiv = extract_arxiv_paper_id(rewritten_item_url)
        direct_variant: ArxivVariant = (
            "pdf" if item_is_pdf else classify_arxiv_url_variant(rewritten_item_url)
        )
        direct_visited = canon_direct in visited or (
            direct_arxiv is not None and (direct_arxiv[0], direct_variant) in visited_arxiv_keys
        )
        # Never re-emit the item's own non-PDF HTML page as a research source (AR-02)
        if not direct_visited and (item_is_pdf or canon_direct != item_canonical_url):
            direct_score = _score_candidate(
                effective_url=rewritten_item_url,
                original_url=item_raw_url,
                source_type=item_src_type,
                is_pdf_target=item_is_pdf,
                item_host=item_host,
                anchor_text="",
                context_snippet="",
                guidance_tokens=guidance_tokens,
                hop_depth=0,
            )
            if direct_score >= min_score and (
                not pdf_only_mode or item_src_type in ("pdf", "arxiv") or item_is_pdf
            ):
                direct_key = _candidate_dedupe_key(
                    rewritten_item_url, canon_direct, is_pdf=item_is_pdf
                )
                candidates_by_key[direct_key] = ResearchCandidate(
                    source_url=rewritten_item_url,
                    canonical_source_url=canon_direct,
                    source_type=item_src_type,
                    score=direct_score,
                    hop_depth=0,
                    is_pdf_target=item_is_pdf,
                )

    # Hop 1: Outbound links harvested from extracted HTML + raw_summary fallback
    if effective_max_hops >= 1:
        visited.add(item_canonical_url)
        item_arxiv = extract_arxiv_paper_id(item_raw_url) or extract_arxiv_paper_id(
            item_canonical_url
        )
        if item_arxiv is not None:
            item_variant = classify_arxiv_url_variant(item_raw_url)
            if item_variant != "pdf":
                visited_arxiv_keys.add((item_arxiv[0], item_variant))
        all_links = [*_coerce_extracted_links(extracted_links), *summary_links]
        for link in all_links:
            cleaned = sanitize_external_url(link.url, base_url=item_raw_url)
            if cleaned is None:
                continue
            eff_url, src_type, is_pdf = rewrite_primary_source_url(
                cleaned, allow_pdf_rewrite=effective_fetch_pdfs
            )
            try:
                canon = canonicalize_url(eff_url)
            except Exception:
                canon = eff_url
            cand_arxiv = extract_arxiv_paper_id(eff_url)
            cand_variant: ArxivVariant = "pdf" if is_pdf else classify_arxiv_url_variant(eff_url)
            if (
                canon in visited
                or canon == item_canonical_url
                or (cand_arxiv is not None and (cand_arxiv[0], cand_variant) in visited_arxiv_keys)
            ):
                continue
            if pdf_only_mode and src_type not in ("pdf", "arxiv") and not is_pdf:
                continue
            score = _score_candidate(
                effective_url=eff_url,
                original_url=cleaned,
                source_type=src_type,
                is_pdf_target=is_pdf,
                item_host=item_host,
                anchor_text=link.anchor_text,
                context_snippet=link.context_snippet,
                guidance_tokens=guidance_tokens,
                hop_depth=1,
            )
            if score < min_score:
                continue
            dedupe_key = _candidate_dedupe_key(eff_url, canon, is_pdf=is_pdf)
            existing = candidates_by_key.get(dedupe_key)
            cand = ResearchCandidate(
                source_url=eff_url,
                canonical_source_url=canon,
                source_type=src_type,
                score=score,
                hop_depth=1,
                is_pdf_target=is_pdf,
                anchor_text=link.anchor_text,
                context_snippet=link.context_snippet,
            )
            if existing is None:
                candidates_by_key[dedupe_key] = cand
            elif cand_arxiv is not None:
                candidates_by_key[dedupe_key] = _prefer_arxiv_candidate(existing, cand)
            elif existing.hop_depth == 0:
                candidates_by_key[dedupe_key] = replace(
                    existing, score=max(existing.score, cand.score)
                )
            elif cand.score > existing.score:
                candidates_by_key[dedupe_key] = cand

    def _rank_key(c: ResearchCandidate) -> tuple[int, int, int, int, str]:
        return (
            0 if (effective_fetch_pdfs and c.hop_depth == 0 and c.is_pdf_target) else 1,
            -c.score,
            0 if (effective_fetch_pdfs and c.is_pdf_target) else 1,
            c.hop_depth,
            c.canonical_source_url,
        )

    ranked = sorted(candidates_by_key.values(), key=_rank_key)
    limit = max(0, max_sources)
    if effective_fetch_pdfs or limit == 0:
        return ranked[:limit]
    # Z-03 invariant: when PDFs are blocked by policy, record at most 1 top blocked PDF candidate
    # without consuming any of the max_sources fetchable HTML/repo slots.
    fetchable = [c for c in ranked if not c.is_pdf_target][:limit]
    blocked_pdfs = [c for c in ranked if c.is_pdf_target][:1]
    combined = [*fetchable, *blocked_pdfs]
    combined.sort(key=_rank_key)
    return combined


def discover_entry_candidates(
    entry_links: Sequence[Mapping[str, Any]],
    *,
    item_canonical_url: str,
    feed_research_policy: Mapping[str, Any] | None = None,
    effective_fetch_pdfs: bool = True,
    max_sources: int = 2,
    visited_canonical_urls: Iterable[str] = (),
) -> list[ResearchCandidate]:
    """Select entry-scoped Dig Deeper candidates strictly from entry_links in order (1h §6.2).

    Applies universal TR-01 noise filters and 1f URL rewrites (arXiv/HF/OpenReview/ACL -> PDF
    when effective_fetch_pdfs is True), keeps non-noise editorial news/blog/article links directly
    without requiring an academic cue (essential for podcast show-notes entries), and preserves
    exact source order capped at `max_sources`.
    """
    _ = feed_research_policy  # Reserved for future per-feed guidance weighting
    limit = max(0, int(max_sources))
    if limit == 0 or not entry_links:
        return []

    visited: set[str] = set(visited_canonical_urls)
    visited.add(item_canonical_url)
    visited_arxiv_keys = _collect_visited_arxiv_keys(visited)

    ordered: list[ResearchCandidate] = []
    seen_pos_by_key: dict[str, int] = {}

    for idx, raw_link in enumerate(entry_links):
        if not isinstance(raw_link, Mapping):
            continue
        raw_url = str(raw_link.get("url") or "").strip()
        if not raw_url:
            continue
        cleaned = sanitize_external_url(raw_url)
        if cleaned is None:
            continue
        if (
            _is_outbound_noise_url(cleaned)
            or _is_non_paper_page_on_paper_host(cleaned)
            or _is_repo_host_nav_url(cleaned)
        ):
            continue

        eff_url, src_type, is_pdf = rewrite_primary_source_url(
            cleaned, allow_pdf_rewrite=effective_fetch_pdfs
        )
        if _is_outbound_noise_url(eff_url):
            continue

        host = (urlsplit(eff_url).hostname or "").lower()
        if host in _SOCIAL_DISCUSSION_HOSTS:
            continue

        try:
            canon = canonicalize_url(eff_url)
        except Exception:
            canon = eff_url
        cand_arxiv = extract_arxiv_paper_id(eff_url)
        cand_variant: ArxivVariant = "pdf" if is_pdf else classify_arxiv_url_variant(eff_url)
        if canon in visited or (
            cand_arxiv is not None and (cand_arxiv[0], cand_variant) in visited_arxiv_keys
        ):
            continue
        dedupe_key = _candidate_dedupe_key(eff_url, canon, is_pdf=is_pdf)

        anchor = str(raw_link.get("anchor") or raw_link.get("anchor_text") or "").strip()[:160]
        cand = ResearchCandidate(
            source_url=eff_url,
            canonical_source_url=canon,
            source_type=src_type,
            score=max(1, 100 - idx),
            hop_depth=1,
            is_pdf_target=is_pdf,
            anchor_text=anchor,
            context_snippet="",
        )
        existing_pos = seen_pos_by_key.get(dedupe_key)
        if existing_pos is not None:
            if cand_arxiv is not None:
                ordered[existing_pos] = _prefer_arxiv_candidate(ordered[existing_pos], cand)
            continue
        seen_pos_by_key[dedupe_key] = len(ordered)
        ordered.append(cand)

    if effective_fetch_pdfs:
        return ordered[:limit]
    fetchable = [c for c in ordered if not c.is_pdf_target][:limit]
    blocked_pdfs = [c for c in ordered if c.is_pdf_target][:1]
    return [*fetchable, *blocked_pdfs]


def discover_hop2_candidate(
    *,
    hop1_url: str,
    hop1_links: Sequence[Mapping[str, Any]] | Sequence[ExtractedLink],
    feed_research_policy: Mapping[str, Any] | None = None,
    effective_fetch_pdfs: bool = False,
    visited_canonical_urls: Iterable[str] = (),
) -> ResearchCandidate | None:
    """Select at most 1 Tier-A hop-2 paper/PDF/arXiv candidate from a hop-1 HTML page (§5.4)."""
    rp = feed_research_policy or {}
    guidance_tokens = _tokenize_guidance(str(rp.get("guidance") or ""))
    hop1_host = (urlsplit(hop1_url).hostname or "").lower() or None
    visited = set(visited_canonical_urls)
    visited_arxiv_keys = _collect_visited_arxiv_keys(visited)

    best_by_key: dict[str, ResearchCandidate] = {}
    for link in _coerce_extracted_links(hop1_links):
        cleaned = sanitize_external_url(link.url, base_url=hop1_url)
        if cleaned is None:
            continue
        eff_url, src_type, is_pdf = rewrite_primary_source_url(
            cleaned, allow_pdf_rewrite=effective_fetch_pdfs
        )
        if src_type not in ("pdf", "arxiv") and not is_pdf:
            continue
        try:
            canon = canonicalize_url(eff_url)
        except Exception:
            canon = eff_url
        cand_arxiv = extract_arxiv_paper_id(eff_url)
        cand_variant: ArxivVariant = "pdf" if is_pdf else classify_arxiv_url_variant(eff_url)
        if canon in visited or (
            cand_arxiv is not None and (cand_arxiv[0], cand_variant) in visited_arxiv_keys
        ):
            continue
        score = _score_candidate(
            effective_url=eff_url,
            original_url=cleaned,
            source_type=src_type,
            is_pdf_target=is_pdf,
            item_host=hop1_host,
            anchor_text=link.anchor_text,
            context_snippet=link.context_snippet,
            guidance_tokens=guidance_tokens,
            hop_depth=2,
        )
        if score >= HOP2_MIN_SCORE:
            dedupe_key = _candidate_dedupe_key(eff_url, canon, is_pdf=is_pdf)
            cand = ResearchCandidate(
                source_url=eff_url,
                canonical_source_url=canon,
                source_type=src_type,
                score=score,
                hop_depth=2,
                is_pdf_target=is_pdf,
                anchor_text=link.anchor_text,
                context_snippet=link.context_snippet,
            )
            existing = best_by_key.get(dedupe_key)
            if existing is None:
                best_by_key[dedupe_key] = cand
            elif cand_arxiv is not None:
                best_by_key[dedupe_key] = _prefer_arxiv_candidate(existing, cand)
            elif cand.score > existing.score:
                best_by_key[dedupe_key] = cand

    if not best_by_key:
        return None
    best = sorted(
        best_by_key.values(),
        key=lambda c: (-c.score, c.canonical_source_url),
    )
    return best[0]


def effective_max_hops_for(
    feed_research_policy: Mapping[str, Any] | None,
    *,
    global_max_hops_cap: int,
) -> int:
    """Return min(feed max_hops, global research_max_hops_cap), clamped to [0, 2]."""
    rp = feed_research_policy or {}
    raw_hops = rp.get("max_hops", 1)
    try:
        feed_hops = int(raw_hops)
    except (TypeError, ValueError):
        feed_hops = 1
    feed_hops = max(0, min(2, feed_hops))
    cap = max(1, min(2, int(global_max_hops_cap)))
    return min(feed_hops, cap)


def should_auto_research(
    *,
    item_raw_url: str,
    item_canonical_url: str,
    extracted_links: Sequence[Mapping[str, Any]] | Sequence[ExtractedLink],
    raw_summary: str | None,
    feed_status: str,
    feed_research_policy: Mapping[str, Any] | None,
    research_enabled: bool,
    research_auto_heuristic_enabled: bool,
    research_max_hops_cap: int,
    summary_links: Sequence[ExtractedLink] | None = None,
) -> tuple[bool, TriggerReason | None]:
    """Decide whether automated mini_research should run for an item (1f §5.2)."""
    if not research_enabled:
        return False, None
    if feed_status != "active":
        return False, None

    rp = feed_research_policy or {}
    feed_enabled = bool(rp.get("enabled", False))
    feed_fetch_pdfs = bool(rp.get("fetch_pdfs", False))
    if feed_enabled or feed_fetch_pdfs:
        return True, "feed_policy"

    if research_auto_heuristic_enabled:
        resolved_summary_links = (
            list(summary_links)
            if summary_links is not None
            else extract_links_from_summary_html(raw_summary, base_url=item_raw_url)
        )
        max_hops = effective_max_hops_for(rp, global_max_hops_cap=research_max_hops_cap)
        cands = discover_candidates(
            item_raw_url=item_raw_url,
            item_canonical_url=item_canonical_url,
            extracted_links=extracted_links,
            summary_links=resolved_summary_links,
            feed_research_policy=rp,
            effective_fetch_pdfs=False,
            effective_max_hops=max_hops,
            max_sources=1,
            trigger_reason="heuristic",
        )
        if cands and cands[0].score >= HEURISTIC_TRIGGER_THRESHOLD:
            return True, "heuristic"

    return False, None


async def should_auto_research_async(
    *,
    item_raw_url: str,
    item_canonical_url: str,
    extracted_links: Sequence[Mapping[str, Any]] | Sequence[ExtractedLink],
    raw_summary: str | None,
    feed_status: str,
    feed_research_policy: Mapping[str, Any] | None,
    research_enabled: bool,
    research_auto_heuristic_enabled: bool,
    research_max_hops_cap: int,
    summary_links: Sequence[ExtractedLink] | None = None,
) -> tuple[bool, TriggerReason | None]:
    """Event-loop-safe wrapper around should_auto_research offloading HTML parsing (Z-04, F-12)."""
    if not research_enabled or feed_status != "active":
        return False, None
    rp = feed_research_policy or {}
    if bool(rp.get("enabled", False)) or bool(rp.get("fetch_pdfs", False)):
        return True, "feed_policy"
    if not research_auto_heuristic_enabled:
        return False, None

    resolved_links: Sequence[ExtractedLink]
    if summary_links is not None:
        resolved_links = summary_links
    elif raw_summary:
        resolved_links = await asyncio.to_thread(
            extract_links_from_summary_html, raw_summary, base_url=item_raw_url
        )
    else:
        resolved_links = ()

    return should_auto_research(
        item_raw_url=item_raw_url,
        item_canonical_url=item_canonical_url,
        extracted_links=extracted_links,
        raw_summary=raw_summary,
        feed_status=feed_status,
        feed_research_policy=rp,
        research_enabled=research_enabled,
        research_auto_heuristic_enabled=research_auto_heuristic_enabled,
        research_max_hops_cap=research_max_hops_cap,
        summary_links=resolved_links,
    )


def compute_source_wall_timeout_seconds(
    *,
    stall_timeout_seconds: int,
    is_pdf: bool,
    max_pdf_bytes: int = 20 * 1024 * 1024,
) -> float:
    """Compute overall per-source wall-clock ceiling paired with idle stall timeout (TR-06)."""
    stall = max(5, int(stall_timeout_seconds))
    if is_pdf:
        throughput_s = int(max(1, max_pdf_bytes) / PDF_MIN_THROUGHPUT_BYTES_PER_SEC)
        return float(min(max(stall * 3, throughput_s), MAX_RESEARCH_SOURCE_WALL_SECONDS))
    return float(min(max(stall * 2, 60), MAX_RESEARCH_SOURCE_WALL_SECONDS))


def compute_per_item_deadline_seconds(
    *,
    research_timeout_seconds: int,
    research_max_sources_per_item: int,
    max_pdf_bytes: int = 20 * 1024 * 1024,
    include_pdfs: bool = True,
) -> float:
    """Single unified per-item wall-clock deadline formula (1f §6.2, TR-06)."""
    source_wall = compute_source_wall_timeout_seconds(
        stall_timeout_seconds=research_timeout_seconds,
        is_pdf=include_pdfs,
        max_pdf_bytes=max_pdf_bytes,
    )
    return float(
        min(
            int(source_wall) * max(1, int(research_max_sources_per_item)) + 30,
            MAX_RESEARCH_ITEM_DEADLINE_SECONDS,
        )
    )


def compute_research_sources_fingerprint(
    sources: Sequence[tuple[str, str, str | None]],
) -> str:
    """Deterministic SHA-256 over ok research_sources for EnrichInputFingerprint (1f §7.4.1)."""
    ok_rows = sorted(
        (
            canonical_url,
            status,
            hashlib.sha256((excerpt or "").encode("utf-8")).hexdigest(),
        )
        for canonical_url, status, excerpt in sources
        if status == "ok"
    )
    if not ok_rows:
        return ""
    joined = "\n".join(f"{u}|{st}|{h}" for u, st, h in ok_rows)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def sanitize_research_error(message: str | None) -> str | None:
    """Strip control chars, local paths, and IP literals; cap to 500 chars (1f §2.2.4)."""
    if not message:
        return None
    cleaned = _CONTROL_RE.sub(" ", str(message))
    cleaned = _IPV4_RE.sub("<ip>", cleaned)
    cleaned = _ABS_PATH_RE.sub("<path>", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return None
    return cleaned[:MAX_ERROR_MESSAGE_CHARS]
