"""Experimental deterministic digest splitter (investigation option S-a).

Not product code: written for experiment X-1 of
docs/investigations/2026-12-02-digest-support.md. It turns one digest item
(feed HTML in ``raw_summary``, or the captured ``extracted_links`` when the
feed carries no HTML) into a list of entries:

    {entry_id, section, headline, gist, timestamp, sponsored, links[{url, domain, anchor}]}

Two strategies:

* ``html``: walk the feed HTML as a sequence of blocks (headings, paragraphs,
  leaf list items, rules) and recognise generic digest patterns: headline +
  "Sources:" list, timestamped list items, paragraphs that lead with a link,
  linked list items under a section heading, and story headings followed by
  narrative paragraphs. Sponsor blocks are tracked so they can be flagged.
* ``links``: when there is no feed HTML, each captured link with a long enough
  anchor becomes an entry (TLDR-style feeds).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from lxml import html as lxml_html

TS_RE = re.compile(r"^\((\d{1,2}:\d{2}:\d{2})\)\s*")
SPONSOR_MARKER_RE = re.compile(
    r"^(sponsored by\b|from our partners\b|(a )?thank(s| you) to our (current )?sponsors|"
    r"together with\b|presented by\b|brought to you by\b)",
    re.I,
)
SPONSOR_INLINE_RE = re.compile(r"\((sponsor|sponsored|partner)\)", re.I)
BOILERPLATE_TEXT_RE = re.compile(
    r"(unsubscribe|update your preferences|view (this|it) in (your )?browser|"
    r"sign up for it here|advertise to|fill out the poll|share this|subscribe now|"
    r"request it here|click here!?$|read more$|read online)",
    re.I,
)
BOILERPLATE_HOSTS = (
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
)
TIMESTAMP_SKIP_RE = re.compile(
    r"^(intro|news preview|sponsors?\b|ad break|response to listener|outro|conclusion)", re.I
)
MIN_NARRATIVE_CHARS = 180
MAX_GIST_CHARS = 320


@dataclass
class Link:
    url: str
    anchor: str

    @property
    def domain(self) -> str:
        host = urlsplit(self.url).hostname or ""
        return host[4:] if host.startswith("www.") else host


@dataclass
class Block:
    tag: str
    text: str
    links: list[Link]
    lead_link: bool = False
    timestamp: str | None = None

    @property
    def is_heading(self) -> bool:
        return self.tag in ("h1", "h2", "h3", "h4", "h5", "h6")


@dataclass
class Entry:
    section: str | None
    headline: str
    gist: str = ""
    timestamp: str | None = None
    sponsored: bool = False
    kind: str = ""
    links: list[Link] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        canon = sorted({strip_tracking(link.url) for link in self.links})
        basis = "\n".join([self.section or "", *canon]) if canon else self.headline
        return {
            "entry_id": hashlib.sha256(basis.encode()).hexdigest()[:16],
            "section": self.section,
            "headline": self.headline,
            "gist": self.gist,
            "timestamp": self.timestamp,
            "sponsored": self.sponsored,
            "kind": self.kind,
            "links": [
                {"url": strip_tracking(link.url), "domain": link.domain, "anchor": link.anchor}
                for link in self.links
            ],
        }


def clean(text: str) -> str:
    return " ".join(text.split())


def strip_tracking(url: str) -> str:
    parts = urlsplit(url)
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(("utm_", "mtm_", "pk_"))
        and k.lower() not in ("ref", "r", "triedredirect", "accesstoken", "source")
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _host(url: str) -> str:
    host = urlsplit(url).hostname or ""
    return host[4:] if host.startswith("www.") else host


def _site_root(host: str) -> str:
    bits = host.split(".")
    return ".".join(bits[-2:]) if len(bits) >= 2 else host


def is_boilerplate_link(link: Link, item_host: str) -> bool:
    host = link.domain
    if not link.url.startswith(("http://", "https://")):
        return True
    if _site_root(host) == _site_root(item_host):
        return True
    if any(host == h or host.endswith("." + h) for h in BOILERPLATE_HOSTS):
        return True
    return bool(BOILERPLATE_TEXT_RE.search(link.anchor))


def _first_sentence(text: str) -> tuple[str, str]:
    match = re.search(r"(?<=[.!?])\s+(?=[A-Z‘“'\"(])", text)
    if not match or match.start() > 220:
        return text, ""
    return text[: match.start()].strip(), text[match.end() :].strip()


def _truncate(text: str, limit: int = MAX_GIST_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------- html


def _blocks(raw_html: str, item_host: str) -> list[Block]:
    root = lxml_html.fromstring(raw_html)
    blocks: list[Block] = []
    wanted = ("h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "hr")
    for elem in root.iter(*wanted):
        tag = elem.tag
        ancestors = {a.tag for a in elem.iterancestors()}
        if tag == "p" and "li" in ancestors:
            continue  # the enclosing li is the block
        if tag == "li" and elem.find(".//li") is not None:
            # A category li that wraps a nested list: keep only its own label text.
            label = clean(elem.text or "")
            if not label:
                first = next(iter(elem), None)
                if first is not None and first.tag not in ("ul", "ol"):
                    label = clean(first.text_content())
            if label:
                blocks.append(Block("label", label, []))
            continue
        if tag == "hr":
            blocks.append(Block("hr", "", []))
            continue
        text = clean(elem.text_content())
        if not text:
            continue
        links: list[Link] = []
        for a in elem.iter("a"):
            href = (a.get("href") or "").strip()
            anchor = clean(a.text_content())
            if href:
                links.append(Link(href, anchor))
        ts_match = TS_RE.match(text)
        body = text[ts_match.end() :] if ts_match else text
        lead = False
        if links and links[0].anchor:
            pos = body.find(links[0].anchor[:40])
            lead = 0 <= pos <= 3
        blocks.append(
            Block(tag, text, links, lead_link=lead, timestamp=ts_match.group(1) if ts_match else None)
        )
    # A short, unlinked li is a category label only when timestamped segments follow it
    # (podcast show notes); otherwise it is an unlinked teaser bullet and is ignored.
    for idx, block in enumerate(blocks):
        if block.tag == "li" and not block.links and not block.timestamp and len(block.text) <= 60:
            if any(b.timestamp for b in blocks[idx + 1 : idx + 4]):
                block.tag = "label"
    return blocks


def _is_story_heading(blocks: list[Block], i: int) -> bool:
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


def split_html(raw_html: str, item_url: str) -> list[Entry]:
    item_host = _host(item_url)
    blocks = _blocks(raw_html, item_host)
    entries: list[Entry] = []
    section: str | None = None
    current: Entry | None = None  # entry that following sub-bullets / body links attach to
    current_from_heading = False
    sponsor = False
    sponsor_heading_seen = False
    sponsor_list = False

    def editorial(links: list[Link]) -> list[Link]:
        return [link for link in links if not is_boilerplate_link(link, item_host)]

    for i, block in enumerate(blocks):
        # ---- sponsor state machine
        if block.tag == "hr":
            sponsor = sponsor_heading_seen = sponsor_list = False
            current = None
            continue
        if SPONSOR_MARKER_RE.match(block.text):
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
        if sponsor_list and block.tag in ("p", "label") or (
            sponsor_list and block.is_heading
        ):
            sponsor = sponsor_list = False

        # ---- headings: section or story
        if block.is_heading:
            if _is_story_heading(blocks, i):
                current = Entry(section, block.text, kind="story-heading", sponsored=sponsor)
                current_from_heading = True
                entries.append(current)
            else:
                section = block.text
                current = None
            continue
        if block.tag == "label":
            if not TIMESTAMP_SKIP_RE.match(block.text):
                section = block.text
            current = None
            continue

        links = editorial(block.links)
        if block.tag == "p" and block.text.lower().startswith("sources"):
            continue

        # ---- timestamped podcast segments
        if block.timestamp:
            body = TS_RE.sub("", block.text)
            if TIMESTAMP_SKIP_RE.match(body):
                continue
            headline = body
            if block.links and block.links[0].anchor:
                headline = block.links[0].anchor
            entries.append(
                Entry(section, headline, timestamp=block.timestamp, links=links,
                      kind="timestamp", sponsored=sponsor)
            )
            current = None
            continue

        if sponsor:
            if links:
                entries.append(Entry(section, _first_sentence(block.text)[0][:120], links=links,
                                     kind="sponsor", sponsored=True))
            continue

        # ---- body of a story heading: collect links, first narrative paragraph is the gist
        if current is not None and current_from_heading:
            current.links.extend(links)
            if not current.gist and block.tag == "p" and len(block.text) >= 60:
                current.gist = _truncate(block.text)
            continue

        if not links:
            continue
        if BOILERPLATE_TEXT_RE.search(block.text) and len(block.text) < 200:
            continue

        # ---- sub-bullets after a paragraph entry
        if (
            block.tag == "li"
            and current is not None
            and not current_from_heading
            and current.kind == "lead-paragraph"
        ):
            current.links.extend(links)
            continue

        # ---- paragraph that leads with its link, or a linked list item
        if (block.tag == "p" and block.lead_link) or block.tag == "li":
            anchor = block.links[0].anchor if block.links else ""
            head, rest = _first_sentence(block.text)
            if block.lead_link and anchor and len(anchor) >= 15:
                headline = anchor.rstrip(".")
                rest = block.text[len(anchor) :].lstrip(" .:—-")
            else:
                headline = head
            current = Entry(section, headline, gist=_truncate(rest), links=links,
                            kind="lead-paragraph" if block.tag == "p" else "list-item")
            current_from_heading = False
            entries.append(current)
            continue
        # narrative paragraph with an embedded link and no open entry: not an entry

    # story headings that collected no editorial links are kept (headline-only),
    # except boilerplate headings (podcast promos, sign-offs)
    return [
        e for e in entries
        if e.links or (e.kind == "story-heading" and e.gist)
    ]


# --------------------------------------------------------------------------- links


def split_links(extracted_links: list[dict[str, str]], item_url: str) -> list[Entry]:
    item_host = _host(item_url)
    entries: list[Entry] = []
    for raw in extracted_links:
        link = Link(raw.get("url", ""), clean(raw.get("anchor_text", "")))
        if is_boilerplate_link(link, item_host) or len(link.anchor) < 25:
            continue
        context = clean(raw.get("context_snippet", ""))
        gist = context[len(link.anchor) :].strip() if context.startswith(link.anchor) else ""
        entries.append(
            Entry(None, link.anchor, gist=_truncate(gist), links=[link], kind="link",
                  sponsored=bool(SPONSOR_INLINE_RE.search(link.anchor)))
        )
    return entries


def split_item(item: dict[str, Any], *, min_html_chars: int = 1500) -> tuple[str, list[dict[str, Any]]]:
    """Return (strategy, entries) for one exported item."""
    raw = item.get("raw_summary") or ""
    url = item.get("canonical_url") or ""
    if len(raw) >= min_html_chars:
        entries = split_html(raw, url)
        if entries:
            return "html", [e.to_dict() for e in entries]
    links = item.get("extracted_links") or []
    if links:
        return "links", [e.to_dict() for e in split_links(links, url)]
    return "none", []
