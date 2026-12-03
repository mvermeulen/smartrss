"""Boundary tests for Milestone 1h isolated subprocess extraction & SSRF-safe feed discovery.

Covers:
- 1h-T02 (subprocess portion): real isolated subprocess `extract_html_isolated` with
  `keep_digest_html=True` + raw-page paywall detection (`#344`, `#346`, free navbar non-trigger)
  + `extract_discovery_links_isolated` (`mode="discover_links"`).
- 1h-T10: `feeds/discovery.py` with mocked `SafeHttpClient`:
  beehiiv footer-only `rss.beehiiv.com/feeds/<id>.xml`, Substack, Ghost, Buttondown, WordPress,
  `<link rel="alternate">`, direct RSS/Atom feed, SSRF private-IP rejection, probe/byte caps,
  and static `I-01` guard ensuring `discovery.py` never passes raw str/bytes to `feedparser.parse`.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from smartrss.extract.client import (
    extract_discovery_links_isolated,
    extract_html_isolated,
)
from smartrss.feeds.discovery import (
    MAX_DISCOVERY_PROBES,
    FeedDiscoveryUnreachableError,
    discover_feeds,
)
from smartrss.feeds.service import FeedValidationError
from smartrss.security.safe_http import (
    FetchResult,
    SafeHttpClient,
    SSRFPolicy,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PUBLISHERS_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "digest" / "publishers"

SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Example Digest Feed</title>
  <link>https://example.com</link>
  <item>
    <title>Issue 1</title>
    <link>https://example.com/1</link>
    <description><![CDATA[<ul>
      <li><a href="https://a.example.org/1">Story Alpha Consensus</a>
        (<a href="https://a2.example.net/1">paper</a>) - Deep dive</li>
      <li><a href="https://b.example.org/2">Story Beta Networking</a>
        (<a href="https://b2.example.net/2">code</a>) - Benchmarks</li>
      <li><a href="https://c.example.org/3">Story Gamma Storage</a>
        (<a href="https://c2.example.net/3">spec</a>) - Analysis</li>
      <li><a href="https://d.example.org/4">Story Delta Compilers</a>
        (<a href="https://d2.example.net/4">notes</a>) - Notes</li>
      <li><a href="https://e.example.org/5">Story Epsilon Allocators</a>
        (<a href="https://e2.example.net/5">repo</a>) - Deep dive</li>
      <li><a href="https://f.example.org/6">Story Zeta File Systems</a>
        (<a href="https://f2.example.net/6">bench</a>) - Benchmarks</li>
    </ul>]]></description>
  </item>
  <item>
    <title>Issue 2</title>
    <link>https://example.com/2</link>
    <description><![CDATA[<ul>
      <li><a href="https://g.example.org/7">Story Eta Query Planners</a>
        (<a href="https://g2.example.net/7">paper</a>) - Analysis</li>
      <li><a href="https://h.example.org/8">Story Theta Vector Indexes</a>
        (<a href="https://h2.example.net/8">code</a>) - Notes</li>
      <li><a href="https://i.example.org/9">Story Iota Lock-Free Queues</a>
        (<a href="https://i2.example.net/9">spec</a>) - Deep dive</li>
      <li><a href="https://j.example.org/10">Story Kappa GPU Scheduling</a>
        (<a href="https://j2.example.net/10">bench</a>) - Analysis</li>
      <li><a href="https://k.example.org/11">Story Lambda Raft Snapshots</a>
        (<a href="https://k2.example.net/11">repo</a>) - Notes</li>
      <li><a href="https://l.example.org/12">Story Mu Zero-Copy IPC</a>
        (<a href="https://l2.example.net/12">docs</a>) - Deep dive</li>
    </ul>]]></description>
  </item>
</channel></rss>"""

SAMPLE_PODCAST_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Systems Podcast</title>
  <link>https://pod.example.com</link>
  <item>
    <title>Episode 1</title>
    <link>https://pod.example.com/ep1</link>
    <enclosure url="https://cdn.pod.example.com/ep1.mp3" type="audio/mpeg" length="123456" />
    <description><![CDATA[<ul>
      <li>00:05:00 <a href="https://a.example.org/1">Topic One</a></li>
      <li>00:15:00 <a href="https://b.example.org/2">Topic Two</a></li>
      <li>00:25:00 <a href="https://c.example.org/3">Topic Three</a></li>
    </ul>]]></description>
  </item>
  <item>
    <title>Episode 2</title>
    <link>https://pod.example.com/ep2</link>
    <enclosure url="https://cdn.pod.example.com/ep2.mp3" type="audio/mpeg" length="223456" />
    <description><![CDATA[<ul>
      <li>00:08:00 <a href="https://d.example.org/4">Topic Four</a></li>
      <li>00:18:00 <a href="https://e.example.org/5">Topic Five</a></li>
      <li>00:28:00 <a href="https://f.example.org/6">Topic Six</a></li>
    </ul>]]></description>
  </item>
</channel></rss>"""

SAMPLE_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Buttondown Dispatch</title>
  <entry>
    <title>Weekly Notes</title>
    <link href="https://buttondown.com/dispatch/archive/1" />
    <summary>Short summary</summary>
  </entry>
</feed>"""


class _FakeSafeHttpClient:
    """Deterministic SafeHttpClient double recording every probed URL."""

    def __init__(self, responses: dict[str, tuple[int, str, bytes] | Exception]) -> None:
        self._responses = responses
        self.requested_urls: list[str] = []

    async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
        self.requested_urls.append(url)
        spec = self._responses.get(url)
        if spec is None:
            return FetchResult(
                status_code=404,
                final_url=url,
                permanent_redirect_url=None,
                headers={"content-type": "text/html"},
                body_bytes=b"Not Found",
                content_type="text/html",
            )
        if isinstance(spec, Exception):
            raise spec
        status, ctype, body = spec
        return FetchResult(
            status_code=status,
            final_url=url,
            permanent_redirect_url=None,
            headers={"content-type": ctype},
            body_bytes=body,
            content_type=ctype,
        )


# ---------------------------------------------------------------------------
# 1h-T02 (subprocess): isolated HTML extraction + raw paywall + discovery mode
# ---------------------------------------------------------------------------


async def test_1h_t02_subprocess_digest_html_and_paywall_detection() -> None:
    """1h-T02: Real subprocess returns sanitized digest HTML and accurate raw-page paywall flag."""
    raw_344 = (PUBLISHERS_DIR / "substack_paid_344_page_raw.html").read_bytes()
    res_344 = await extract_html_isolated(
        html=raw_344,
        url="https://paid.example.substack.com/p/issue-344",
        keep_digest_html=True,
        preserve_link_order=True,
        max_links=120,
    )
    assert res_344.page_paywall_detected is True

    raw_346 = (PUBLISHERS_DIR / "substack_paid_346_page_raw.html").read_bytes()
    res_346 = await extract_html_isolated(
        html=raw_346,
        url="https://paid.example.substack.com/p/issue-346",
        keep_digest_html=True,
        preserve_link_order=True,
    )
    assert res_346.page_paywall_detected is True

    raw_free = (PUBLISHERS_DIR / "substack_free_with_navbar_upgrade_page_raw.html").read_bytes()
    res_free = await extract_html_isolated(
        html=raw_free,
        url="https://free.example.substack.com/p/open-issue",
        keep_digest_html=True,
        preserve_link_order=True,
    )
    assert res_free.page_paywall_detected is False
    assert res_free.sanitized_html is not None
    assert "<script" not in res_free.sanitized_html

    # Discovery mode in subprocess extracts footer beehiiv RSS links
    bh_page = (
        b"<html><head><meta name='generator' content='beehiiv'/></head>"
        b"<body><footer><a href='https://rss.beehiiv.com/feeds/xyz999.xml'>RSS</a></footer></body></html>"
    )
    disc = await extract_discovery_links_isolated(
        html=bh_page, url="https://www.theneurondaily.com/"
    )
    assert disc.ok is True
    assert "beehiiv" in disc.platforms
    assert "https://rss.beehiiv.com/feeds/xyz999.xml" in disc.beehiiv_feed_urls


# ---------------------------------------------------------------------------
# 1h-T10: Feed auto-discovery across all platforms + SSRF + caps + I-01 guard
# ---------------------------------------------------------------------------


async def test_1h_t10_discover_beehiiv_footer_only_rss_and_substack_and_direct() -> None:
    """1h-T10: beehiiv footer RSS discovery, Substack /feed, direct RSS & suggested_content_kind."""
    # 1. beehiiv bare site URL with footer-only rss.beehiiv.com link
    bh_html = (
        b"<html><head><title>The Neuron</title><meta name='generator' content='beehiiv'/></head>"
        b"<body><main><p>AI newsletter</p></main>"
        b"<footer><a href='https://rss.beehiiv.com/feeds/abcDEF12.xml'>"
        b"Subscribe via RSS</a></footer>"
        b"</body></html>"
    )
    fake_bh = _FakeSafeHttpClient(
        {
            "https://www.theneurondaily.com": (200, "text/html; charset=utf-8", bh_html),
            "https://rss.beehiiv.com/feeds/abcDEF12.xml": (200, "application/rss+xml", SAMPLE_RSS),
        }
    )
    cands_bh = await discover_feeds(fake_bh, "https://www.theneurondaily.com")  # type: ignore[arg-type]
    assert len(cands_bh) == 1
    assert cands_bh[0].feed_url == "https://rss.beehiiv.com/feeds/abcDEF12.xml"
    assert cands_bh[0].platform == "beehiiv"
    assert cands_bh[0].source == "html_anchor"
    assert cands_bh[0].suggested_content_kind == "digest"

    # 2. Substack bare site URL -> /feed probe
    sub_html = (
        b"<html><head><link href='https://substackcdn.com/app.css'/></head><body></body></html>"
    )
    fake_sub = _FakeSafeHttpClient(
        {
            "https://newsletter.substack.com": (200, "text/html", sub_html),
            "https://newsletter.substack.com/feed": (
                200,
                "application/rss+xml",
                SAMPLE_PODCAST_RSS,
            ),
        }
    )
    cands_sub = await discover_feeds(fake_sub, "https://newsletter.substack.com")  # type: ignore[arg-type]
    assert len(cands_sub) == 1
    assert cands_sub[0].feed_url == "https://newsletter.substack.com/feed"
    assert cands_sub[0].platform == "substack"
    assert cands_sub[0].suggested_content_kind == "podcast"

    # 3. Direct RSS URL returns immediately in 1 request
    fake_direct = _FakeSafeHttpClient(
        {"https://blog.example.com/rss.xml": (200, "application/rss+xml", SAMPLE_RSS)}
    )
    cands_direct = await discover_feeds(fake_direct, "https://blog.example.com/rss.xml")  # type: ignore[arg-type]
    assert len(cands_direct) == 1
    assert cands_direct[0].source == "direct"
    assert len(fake_direct.requested_urls) == 1


async def test_1h_t10_discover_ghost_buttondown_wordpress_link_alternate_and_caps() -> None:
    """1h-T10: Ghost, Buttondown, WordPress, link alternates, fallback & probe cap."""
    # Ghost -> /rss/
    ghost_html = (
        b"<html><head><meta name='generator' content='Ghost 5.80'/></head><body></body></html>"
    )
    fake_ghost = _FakeSafeHttpClient(
        {
            "https://ghost.example.com": (200, "text/html", ghost_html),
            "https://ghost.example.com/rss/": (200, "application/rss+xml", SAMPLE_RSS),
        }
    )
    c_ghost = await discover_feeds(fake_ghost, "https://ghost.example.com")  # type: ignore[arg-type]
    assert len(c_ghost) == 1
    assert c_ghost[0].feed_url == "https://ghost.example.com/rss/"
    assert c_ghost[0].platform == "ghost"

    # Buttondown -> /<slug>/rss
    bd_html = (
        b"<html><head><meta name='generator' content='Buttondown'/></head><body></body></html>"
    )
    fake_bd = _FakeSafeHttpClient(
        {
            "https://buttondown.com/dispatch": (200, "text/html", bd_html),
            "https://buttondown.com/dispatch/rss": (200, "application/atom+xml", SAMPLE_ATOM),
        }
    )
    c_bd = await discover_feeds(fake_bd, "https://buttondown.com/dispatch")  # type: ignore[arg-type]
    assert len(c_bd) == 1
    assert c_bd[0].feed_url == "https://buttondown.com/dispatch/rss"
    assert c_bd[0].feed_type == "atom"

    # WordPress -> /feed/
    wp_html = (
        b"<html><head><meta name='generator' content='WordPress 6.6'/></head><body></body></html>"
    )
    fake_wp = _FakeSafeHttpClient(
        {
            "https://wp.example.com": (200, "text/html", wp_html),
            "https://wp.example.com/feed/": (200, "application/rss+xml", SAMPLE_RSS),
        }
    )
    c_wp = await discover_feeds(fake_wp, "https://wp.example.com")  # type: ignore[arg-type]
    assert len(c_wp) == 1
    assert c_wp[0].feed_url == "https://wp.example.com/feed/"

    # Multiple <link rel="alternate"> candidates returned in priority order
    multi_html = (
        b"<html><head>"
        b"<link rel='alternate' type='application/rss+xml' title='Main' href='/rss.xml'/>"
        b"<link rel='alternate' type='application/atom+xml' title='Pod' href='/podcast.xml'/>"
        b"</head><body></body></html>"
    )
    fake_multi = _FakeSafeHttpClient(
        {
            "https://multi.example.com": (200, "text/html", multi_html),
            "https://multi.example.com/rss.xml": (200, "application/rss+xml", SAMPLE_RSS),
            "https://multi.example.com/podcast.xml": (
                200,
                "application/rss+xml",
                SAMPLE_PODCAST_RSS,
            ),
        }
    )
    c_multi = await discover_feeds(fake_multi, "https://multi.example.com")  # type: ignore[arg-type]
    assert len(c_multi) == 2
    assert c_multi[0].source == "html_link_alternate"

    # Probe cap strictly <= MAX_DISCOVERY_PROBES when site has no links and 404s everywhere
    fake_empty = _FakeSafeHttpClient(
        {
            "https://nofeed.example.com": (
                200,
                "text/html",
                b"<html><body>No feeds here</body></html>",
            )
        }
    )
    c_none = await discover_feeds(fake_empty, "https://nofeed.example.com")  # type: ignore[arg-type]
    assert c_none == []
    assert len(fake_empty.requested_urls) <= MAX_DISCOVERY_PROBES

    # Unreachable root URL raises FeedDiscoveryUnreachableError
    fake_down = _FakeSafeHttpClient(
        {"https://down.example.com": httpx.ConnectError("connection refused")}
    )
    with pytest.raises(FeedDiscoveryUnreachableError):
        await discover_feeds(fake_down, "https://down.example.com")  # type: ignore[arg-type]

    # Invalid scheme raises FeedValidationError
    with pytest.raises(FeedValidationError):
        await discover_feeds(fake_empty, "ftp://bad.example.com/feed")  # type: ignore[arg-type]

    # Non-200 initial status returns empty candidate list cleanly
    fake_503 = _FakeSafeHttpClient({"https://err.example.com": (503, "text/html", b"Down")})
    assert await discover_feeds(fake_503, "https://err.example.com") == []  # type: ignore[arg-type]

    # Direct platform detection helper checks
    from smartrss.feeds.discovery import detect_platform_from_url

    assert detect_platform_from_url("https://foo.substack.com/feed") == "substack"
    assert detect_platform_from_url("https://rss.beehiiv.com/feeds/abc.xml") == "beehiiv"
    assert detect_platform_from_url("https://bar.ghost.io/rss/") == "ghost"
    assert detect_platform_from_url("https://buttondown.email/slug/rss") == "buttondown"
    assert (
        detect_platform_from_url("https://myblog.wordpress.com/feed/", ["wordpress"]) == "wordpress"
    )
    assert detect_platform_from_url("https://plain.example.org/rss.xml") is None

    # Duplicate redirect targets are deduplicated cleanly
    class _RedirectDupHttp(_FakeSafeHttpClient):
        async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
            if url in ("https://dup.example.net/a.xml", "https://dup.example.net/b.xml"):
                return FetchResult(
                    status_code=200,
                    final_url="https://dup.example.net/canonical.xml",
                    permanent_redirect_url=None,
                    headers={"content-type": "application/rss+xml"},
                    body_bytes=SAMPLE_RSS,
                    content_type="application/rss+xml",
                )
            return await super().fetch(url, **kwargs)

    dup_http = _RedirectDupHttp(
        {
            "https://dup.example.net": (
                200,
                "text/html",
                b"<html><head>"
                b"<link rel='alternate' type='application/rss+xml' href='/a.xml'/>"
                b"<link rel='alternate' type='application/rss+xml' href='/b.xml'/>"
                b"</head><body></body></html>",
            )
        }
    )
    c_dup = await discover_feeds(dup_http, "https://dup.example.net")  # type: ignore[arg-type]
    assert len(c_dup) == 1
    assert c_dup[0].feed_url == "https://dup.example.net/canonical.xml"

    # Platform detection by hostname (ghost.io, beehiiv.com, wordpress.com) + generic fallback /feed
    fake_generic = _FakeSafeHttpClient(
        {
            "https://myblog.ghost.io": (200, "text/html", b"<html><body>Blog</body></html>"),
            "https://myblog.ghost.io/rss/": (200, "application/rss+xml", SAMPLE_RSS),
            "https://generic.example.net": (200, "text/html", b"<html><body>Plain</body></html>"),
            "https://generic.example.net/feed": (200, "text/html", b"<html>Not a feed</html>"),
            "https://generic.example.net/rss.xml": (200, "application/rss+xml", SAMPLE_RSS),
        }
    )
    c_gio = await discover_feeds(fake_generic, "https://myblog.ghost.io")  # type: ignore[arg-type]
    assert len(c_gio) == 1 and c_gio[0].platform == "ghost"
    c_gen = await discover_feeds(fake_generic, "https://generic.example.net")  # type: ignore[arg-type]
    assert len(c_gen) == 1 and c_gen[0].feed_url == "https://generic.example.net/rss.xml"

    # Non-XML / bozo probe body & probe network errors are skipped gracefully
    fake_flaky = _FakeSafeHttpClient(
        {
            "https://flaky.example.net": (
                200,
                "text/html",
                b"<html><head><link rel='alternate' type='application/rss+xml' href='/bad.xml'/>"
                b"<link rel='alternate' type='application/rss+xml' href='/good.xml'/>"
                b"</head><body></body></html>",
            ),
            "https://flaky.example.net/bad.xml": httpx.ReadTimeout("timeout"),
            "https://flaky.example.net/good.xml": (200, "application/rss+xml", SAMPLE_RSS),
        }
    )
    c_flaky = await discover_feeds(fake_flaky, "https://flaky.example.net")  # type: ignore[arg-type]
    assert len(c_flaky) == 1 and c_flaky[0].feed_url == "https://flaky.example.net/good.xml"


async def test_1h_t10_ssrf_rejection_and_static_i01_guard() -> None:
    """1h-T10: SafeHttpClient blocks private/loopback IPs; static I-01 guard on discovery.py."""

    async def _local_resolver(host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("127.0.0.1")]

    policy = SSRFPolicy(resolver=_local_resolver)
    async with SafeHttpClient(policy=policy) as client:
        with pytest.raises(FeedValidationError, match="SSRF"):
            await discover_feeds(client, "http://127.0.0.1/feed")

    # Static I-01 guard: every feedparser.parse call in discovery.py wraps bytes in io.BytesIO
    disc_src = (REPO_ROOT / "backend" / "src" / "smartrss" / "feeds" / "discovery.py").read_text(
        encoding="utf-8"
    )
    calls = list(re.finditer(r"feedparser\.parse\s*\(([^)]+)\)", disc_src))
    assert len(calls) >= 1
    for m in calls:
        assert "io.BytesIO" in m.group(1), f"Unsafe feedparser.parse call: {m.group(0)}"


async def test_1h_t10_discovery_edge_cases_parsers_caps_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover discovery.py parsers (Atom/RDF/enclosures), probe cap, comments & timeout."""
    from smartrss.feeds import discovery

    # _extract_entry_audio_enclosure via links + non-dict + empty href
    url, mime = discovery._extract_entry_audio_enclosure(
        {
            "enclosures": ["not-a-dict", {"href": ""}],
            "links": [
                {"rel": "alternate", "href": "https://example.com/page"},
                {
                    "rel": "enclosure",
                    "href": "https://cdn.example.com/ep1.mp3",
                    "type": "audio/mpeg",
                },
            ],
        }
    )
    assert url == "https://cdn.example.com/ep1.mp3" and mime == "audio/mpeg"

    # _try_parse_feed: empty, invalid XML, Atom, RDF, and content > summary
    assert discovery._try_parse_feed(b"   ", "https://e.example.com/feed", None) is None
    assert (
        discovery._try_parse_feed(b"plain non-xml garbage", "https://e.example.com/feed", None)
        is None
    )
    rdf_xml = b"""<?xml version="1.0"?>
    <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">
      <channel rdf:about="https://rdf.example.com/">
        <title>RDF Digest</title><link>https://rdf.example.com/</link><description>d</description>
      </channel>
      <item rdf:about="https://rdf.example.com/1">
        <title>Item 1</title><link>https://rdf.example.com/1</link>
      </item>
    </rdf:RDF>"""
    parsed_rdf = discovery._try_parse_feed(
        rdf_xml, "https://rdf.example.com/rdf.xml", "application/rdf+xml"
    )
    assert parsed_rdf is not None and parsed_rdf.feed_type in ("rss", "rdf")

    atom_content = b"""<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Atom Content Feed</title>
      <entry>
        <title>Ep 1</title><id>tag:1</id><link href="https://a.example.com/1"/>
        <summary>Short</summary>
        <content type="html">&lt;p&gt;Longer full content payload here&lt;/p&gt;</content>
      </entry>
    </feed>"""
    parsed_atom = discovery._try_parse_feed(atom_content, "https://a.example.com/atom.xml", None)
    assert parsed_atom is not None and parsed_atom.feed_type == "atom"

    # _build_prioritized_candidates: comments-only, non-platform anchors, Buttondown & bad URL
    cands = discovery._build_prioritized_candidates(
        final_url="https://buttondown.com/",
        link_alternates=(
            {"url": "not-a-valid-url", "is_comments": True},
            {"url": "https://buttondown.com/comments/feed/", "is_comments": True},
        ),
        anchor_candidates=({"url": "https://buttondown.com/feed.xml", "is_platform_feed": False},),
        platforms=("buttondown",),
        beehiiv_feed_urls=(),
    )
    cand_urls = [u for u, _ in cands]
    assert "https://buttondown.com/comments/feed/" in cand_urls
    assert "https://buttondown.com/feed.xml" in cand_urls
    assert "https://buttondown.com/rss" in cand_urls

    cands_custom_bd = discovery._build_prioritized_candidates(
        final_url="https://news.customdomain.org/archive",
        link_alternates=(),
        anchor_candidates=(),
        platforms=("buttondown",),
        beehiiv_feed_urls=(),
    )
    assert any(u == "https://news.customdomain.org/rss" for u, _ in cands_custom_bd)

    # MAX_DISCOVERY_PROBES cap (> 8 link alternates stops at 8 probes)
    many_links = "".join(
        f"<link rel='alternate' type='application/rss+xml' href='/f{i}.xml'/>" for i in range(12)
    ).encode("utf-8")
    routes: dict[str, Any] = {
        "https://many.example.net": (
            200,
            "text/html",
            b"<html><head>" + many_links + b"</head></html>",
        ),
    }
    for i in range(12):
        routes[f"https://many.example.net/f{i}.xml"] = (404, "text/plain", b"not found")
    fake_many = _FakeSafeHttpClient(routes)
    res_many = await discover_feeds(fake_many, "https://many.example.net")  # type: ignore[arg-type]
    assert res_many == []
    # 1 initial fetch + MAX_DISCOVERY_PROBES (8) probes = 9 total fetches
    assert len(fake_many.requested_urls) == 1 + discovery.MAX_DISCOVERY_PROBES

    # Wall timeout raises FeedDiscoveryUnreachableError
    class _SlowHttp(_FakeSafeHttpClient):
        async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
            import asyncio as _asyncio

            await _asyncio.sleep(0.2)
            return await super().fetch(url, **kwargs)

    monkeypatch.setattr(discovery, "DISCOVERY_WALL_TIMEOUT_SECONDS", 0.02)
    with pytest.raises(FeedDiscoveryUnreachableError, match="timed out"):
        await discover_feeds(_SlowHttp({}), "https://slow.example.net")  # type: ignore[arg-type]


async def test_1h_t05_llm_adapter_digest_batch_and_entry_research_boundary() -> None:
    """1h-T05/T08: LLMAdapter.score_digest_entries & synthesize_digest_entry_research over HTTP."""
    import json as _json

    from smartrss.config import Settings
    from smartrss.llm.adapter import EnrichmentParseError, LLMAdapter

    def _ollama_chat_resp(content: str) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "qwen-test",
                "message": {"role": "assistant", "content": content},
                "done": True,
                "prompt_eval_count": 120,
                "eval_count": 45,
                "prompt_eval_duration": 10_000_000,
                "eval_duration": 20_000_000,
            },
        )

    # 1. score_digest_entries: retry 0 returns missing ID -> corrective turn succeeds on retry 1
    batch_calls = [0]

    def _batch_handler(request: httpx.Request) -> httpx.Response:
        batch_calls[0] += 1
        if batch_calls[0] == 1:
            return _ollama_chat_resp(
                _json.dumps(
                    {"entries": [{"id": "E0", "gist": "Only one", "tier": 4, "why": "Missing E1"}]}
                )
            )
        return _ollama_chat_resp(
            _json.dumps(
                {
                    "entries": [
                        {"id": "E0", "gist": "First story gist.", "tier": 5, "why": "Top fit."},
                        {"id": "E1", "gist": "Second story gist.", "tier": 2, "why": "Minor."},
                    ]
                }
            )
        )

    cfg = Settings(
        llm_runtime="ollama",
        llm_base_url="http://127.0.0.1:11434",
        llm_chat_model="qwen-test",
        llm_num_ctx=16384,
        llm_max_output_tokens=1024,
    )
    async with LLMAdapter(cfg, transport=httpx.MockTransport(_batch_handler)) as adapter:
        res = await adapter.score_digest_entries(
            [
                {"role": "system", "content": "You score digest entries."},
                {"role": "user", "content": "Score E0 and E1."},
            ],
            expected_ids=("E0", "E1"),
            estimated_prompt_tokens=120,
        )
        assert len(res.output.entries) == 2
        assert res.metrics.parse_retries == 1

    # 2. score_digest_entries: persistent invalid JSON raises EnrichmentParseError
    async with LLMAdapter(
        cfg, transport=httpx.MockTransport(lambda _req: _ollama_chat_resp("{not-json"))
    ) as adapter:
        with pytest.raises(EnrichmentParseError):
            await adapter.score_digest_entries(
                [{"role": "user", "content": "Score E0"}],
                expected_ids=("E0",),
                max_parse_retries=1,
            )

    # 3. synthesize_digest_entry_research: retry 0 missing grounded_gist -> retry 1 succeeds
    res_calls = [0]

    def _research_handler(request: httpx.Request) -> httpx.Response:
        res_calls[0] += 1
        if res_calls[0] == 1:
            return _ollama_chat_resp(
                _json.dumps({"research_context": "Context only", "grounded_gist": None})
            )
        return _ollama_chat_resp(
            _json.dumps(
                {
                    "research_context": "Primary paper confirms 2.3x speedup on NVMe.",
                    "grounded_gist": "Grounded gist from the linked paper.",
                }
            )
        )

    async with LLMAdapter(cfg, transport=httpx.MockTransport(_research_handler)) as adapter:
        r_ok = await adapter.synthesize_digest_entry_research(
            [
                {"role": "system", "content": "Synthesize primary source."},
                {"role": "user", "content": "Podcast entry."},
            ],
            require_grounded_gist=True,
            estimated_prompt_tokens=120,
        )
        assert r_ok.output.grounded_gist == "Grounded gist from the linked paper."
        assert r_ok.metrics.parse_retries == 1

    # 4. synthesize_digest_entry_research: exhausted retries raise EnrichmentParseError
    async with LLMAdapter(
        cfg, transport=httpx.MockTransport(lambda _req: _ollama_chat_resp("bad"))
    ) as adapter:
        with pytest.raises(EnrichmentParseError):
            await adapter.synthesize_digest_entry_research(
                [{"role": "user", "content": "Entry"}],
                require_grounded_gist=False,
            )


async def test_hi05_discovery_per_request_timeout_and_partial_results_on_wall_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HI-05: Every discovery fetch passes total_timeout <= 8s, and hitting the wall deadline on
    a slow secondary probe returns already-verified candidates instead of raising 502."""
    import asyncio as _asyncio

    from smartrss.feeds import discovery

    seen_timeouts: list[tuple[str, float | None]] = []

    class _RecordingStallHttp(_FakeSafeHttpClient):
        async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
            seen_timeouts.append((url, kwargs.get("total_timeout")))
            if url == "https://partial.example.net/slow-atom.xml":
                await _asyncio.sleep(2.5)
            return await super().fetch(url, **kwargs)

    http = _RecordingStallHttp(
        {
            "https://partial.example.net": (
                200,
                "text/html",
                b"<html><head>"
                b"<link rel='alternate' type='application/rss+xml' href='/fast.xml'/>"
                b"<link rel='alternate' type='application/atom+xml' href='/slow-atom.xml'/>"
                b"</head><body>Site</body></html>",
            ),
            "https://partial.example.net/fast.xml": (200, "application/rss+xml", SAMPLE_RSS),
            "https://partial.example.net/slow-atom.xml": (200, "application/atom+xml", SAMPLE_RSS),
        }
    )

    monkeypatch.setattr(discovery, "DISCOVERY_WALL_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(discovery, "DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS", 0.25)

    candidates = await discover_feeds(http, "https://partial.example.net")  # type: ignore[arg-type]
    # Fast candidate verified before slow probe stalled -> returned cleanly instead of 502!
    assert len(candidates) == 1
    assert candidates[0].feed_url == "https://partial.example.net/fast.xml"
    # Every fetch call passed explicit total_timeout <= DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS
    assert len(seen_timeouts) >= 2
    for url, t in seen_timeouts:
        assert t is not None and 0 < t <= 0.25, f"Missing/unbounded total_timeout for {url}: {t}"


async def test_hi05_f1_discovery_wall_deadline_returns_verified_candidates_before_later_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HI-05-F1: With per-request timeout > wall timeout and >= 3 candidates, when probe 2
    exhausts the wall deadline, the loop hits `if remaining <= 0: break` before probe 3 starts
    and returns the already-verified probe 1 candidate instead of raising 502."""
    import asyncio as _asyncio

    from smartrss.feeds import discovery

    probed_urls: list[str] = []

    class _WallExhaustHttp(_FakeSafeHttpClient):
        async def fetch(self, url: str, **kwargs: Any) -> FetchResult:
            probed_urls.append(url)
            if url == "https://wall.example.net/slow-stall.xml":
                await _asyncio.sleep(3.0)
            return await super().fetch(url, **kwargs)

    http = _WallExhaustHttp(
        {
            "https://wall.example.net": (
                200,
                "text/html",
                b"<html><head>"
                b"<link rel='alternate' type='application/rss+xml' href='/fast.xml'/>"
                b"<link rel='alternate' type='application/atom+xml' href='/slow-stall.xml'/>"
                b"<link rel='alternate' type='application/rss+xml' href='/third.xml'/>"
                b"</head><body>Site</body></html>",
            ),
            "https://wall.example.net/fast.xml": (200, "application/rss+xml", SAMPLE_RSS),
            "https://wall.example.net/slow-stall.xml": (200, "application/atom+xml", SAMPLE_RSS),
            "https://wall.example.net/third.xml": (200, "application/rss+xml", SAMPLE_RSS),
        }
    )

    monkeypatch.setattr(discovery, "DISCOVERY_WALL_TIMEOUT_SECONDS", 1.5)
    monkeypatch.setattr(discovery, "DISCOVERY_PER_REQUEST_TIMEOUT_SECONDS", 5.0)

    candidates = await discover_feeds(http, "https://wall.example.net")  # type: ignore[arg-type]
    assert len(candidates) == 1
    assert candidates[0].feed_url == "https://wall.example.net/fast.xml"
    assert "https://wall.example.net/slow-stall.xml" in probed_urls
    assert "https://wall.example.net/third.xml" not in probed_urls
