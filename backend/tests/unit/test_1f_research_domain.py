"""Unit & Hypothesis property tests for smartrss.domain.research (1f-T06)."""

from __future__ import annotations

from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st

from smartrss.domain.research import (
    ExtractedLink,
    compute_per_item_deadline_seconds,
    compute_research_sources_fingerprint,
    discover_candidates,
    discover_hop2_candidate,
    effective_max_hops_for,
    extract_links_from_summary_html,
    rewrite_primary_source_url,
    sanitize_external_url,
    sanitize_research_error,
    should_auto_research,
)


def test_1f_t06_primary_source_url_rewrites_with_and_without_pdfs() -> None:
    """1f-T06: arXiv, HuggingFace papers, OpenReview, ACL Anthology, direct PDF, repos."""
    # arXiv /abs & /html & /pdf without extension
    assert rewrite_primary_source_url(
        "https://arxiv.org/abs/2501.12345v2", allow_pdf_rewrite=True
    ) == ("https://arxiv.org/pdf/2501.12345v2.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://arxiv.org/html/2501.12345", allow_pdf_rewrite=True
    ) == ("https://arxiv.org/pdf/2501.12345.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://arxiv.org/abs/2501.12345", allow_pdf_rewrite=False
    ) == ("https://arxiv.org/abs/2501.12345", "arxiv", False)
    assert rewrite_primary_source_url(
        "https://arxiv.org/pdf/2501.12345", allow_pdf_rewrite=False
    ) == ("https://arxiv.org/pdf/2501.12345.pdf", "arxiv", True)

    # HuggingFace papers -> arXiv PDF when allowed
    assert rewrite_primary_source_url(
        "https://huggingface.co/papers/2502.00123", allow_pdf_rewrite=True
    ) == ("https://arxiv.org/pdf/2502.00123.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://huggingface.co/papers/2502.00123", allow_pdf_rewrite=False
    ) == ("https://huggingface.co/papers/2502.00123", "arxiv", False)

    # OpenReview forum -> pdf
    assert rewrite_primary_source_url(
        "https://openreview.net/forum?id=abc123XYZ", allow_pdf_rewrite=True
    ) == ("https://openreview.net/pdf?id=abc123XYZ", "pdf", True)
    assert rewrite_primary_source_url(
        "https://openreview.net/forum?id=abc123XYZ", allow_pdf_rewrite=False
    ) == ("https://openreview.net/forum?id=abc123XYZ", "html", False)

    # ACL Anthology -> .pdf
    assert rewrite_primary_source_url(
        "https://aclanthology.org/2024.acl-long.123/", allow_pdf_rewrite=True
    ) == ("https://aclanthology.org/2024.acl-long.123.pdf", "pdf", True)
    assert rewrite_primary_source_url(
        "https://aclanthology.org/2024.acl-long.123/", allow_pdf_rewrite=False
    ) == ("https://aclanthology.org/2024.acl-long.123/", "html", False)

    # Direct PDF & GitHub repo
    assert rewrite_primary_source_url(
        "https://lab.example.org/docs/report.PDF", allow_pdf_rewrite=False
    ) == ("https://lab.example.org/docs/report.PDF", "pdf", True)
    assert rewrite_primary_source_url(
        "https://github.com/org/fast-inference", allow_pdf_rewrite=False
    ) == ("https://github.com/org/fast-inference", "repo", False)


def test_1f_t06_trigger_matrix_guidance_boost_and_hop_capping() -> None:
    """1f-T06: enabled OR fetch_pdfs trigger, heuristic threshold, guidance boost, hop caps."""
    # Kill switch
    assert should_auto_research(
        item_raw_url="https://arxiv.org/abs/2501.00001",
        item_canonical_url="https://arxiv.org/abs/2501.00001",
        extracted_links=[],
        raw_summary=None,
        feed_status="active",
        feed_research_policy={"enabled": True, "fetch_pdfs": True},
        research_enabled=False,
        research_auto_heuristic_enabled=True,
        research_max_hops_cap=2,
    ) == (False, None)

    # Muted feed does not auto-trigger
    assert should_auto_research(
        item_raw_url="https://arxiv.org/abs/2501.00001",
        item_canonical_url="https://arxiv.org/abs/2501.00001",
        extracted_links=[],
        raw_summary=None,
        feed_status="muted",
        feed_research_policy={"enabled": True, "fetch_pdfs": True},
        research_enabled=True,
        research_auto_heuristic_enabled=True,
        research_max_hops_cap=1,
    ) == (False, None)

    # fetch_pdfs=True alone triggers feed_policy AND restricts candidates to pdf/arxiv
    assert should_auto_research(
        item_raw_url="https://blog.example.org/post",
        item_canonical_url="https://blog.example.org/post",
        extracted_links=[],
        raw_summary=None,
        feed_status="active",
        feed_research_policy={"enabled": False, "fetch_pdfs": True},
        research_enabled=True,
        research_auto_heuristic_enabled=False,
        research_max_hops_cap=1,
    ) == (True, "feed_policy")

    pdf_only_cands = discover_candidates(
        item_raw_url="https://blog.example.org/post",
        item_canonical_url="https://blog.example.org/post",
        extracted_links=[
            {
                "url": "https://github.com/org/cool-repo",
                "anchor_text": "source code",
                "context_snippet": "",
            },
            {
                "url": "https://arxiv.org/abs/2501.55555",
                "anchor_text": "paper",
                "context_snippet": "",
            },
        ],
        feed_research_policy={"enabled": False, "fetch_pdfs": True},
        effective_fetch_pdfs=True,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert len(pdf_only_cands) == 1
    assert pdf_only_cands[0].source_url == "https://arxiv.org/pdf/2501.55555.pdf"

    # Auto-heuristic triggers on Tier-A candidate when enabled, not on plain news
    assert should_auto_research(
        item_raw_url="https://news.example.org/story",
        item_canonical_url="https://news.example.org/story",
        extracted_links=[
            {
                "url": "https://arxiv.org/abs/2501.77777",
                "anchor_text": "paper",
                "context_snippet": "",
            }
        ],
        raw_summary=None,
        feed_status="active",
        feed_research_policy={"enabled": False, "fetch_pdfs": False},
        research_enabled=True,
        research_auto_heuristic_enabled=True,
        research_max_hops_cap=1,
    ) == (True, "heuristic")

    # Guidance boost breaks tie in favor of matching benchmark link
    cands_guided = discover_candidates(
        item_raw_url="https://aggregator.example.org/item/1",
        item_canonical_url="https://aggregator.example.org/item/1",
        extracted_links=[
            {
                "url": "https://alpha.example.org/notes",
                "anchor_text": "official blog",
                "context_snippet": "release notes",
            },
            {
                "url": "https://beta.example.org/quant-bench",
                "anchor_text": "official blog",
                "context_snippet": "quantization benchmark",
            },
        ],
        feed_research_policy={"enabled": True, "guidance": "prioritize quantization evaluations"},
        effective_fetch_pdfs=False,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert cands_guided[0].source_url == "https://beta.example.org/quant-bench"

    # Hop capping
    assert effective_max_hops_for({"max_hops": 2}, global_max_hops_cap=1) == 1
    assert effective_max_hops_for({"max_hops": 2}, global_max_hops_cap=2) == 2
    assert effective_max_hops_for({"max_hops": 0}, global_max_hops_cap=2) == 0

    # Hop 2 selects strictly Tier-A paper/PDF and respects visited_canonical_urls
    hop2 = discover_hop2_candidate(
        hop1_url="https://project.example.org/landing",
        hop1_links=[
            {"url": "https://github.com/org/repo", "anchor_text": "repo", "context_snippet": ""},
            {
                "url": "https://arxiv.org/abs/2503.11111",
                "anchor_text": "Read the paper",
                "context_snippet": "",
            },
        ],
        effective_fetch_pdfs=True,
        visited_canonical_urls={"https://project.example.org/landing"},
    )
    assert hop2 is not None
    assert hop2.hop_depth == 2
    assert hop2.source_url == "https://arxiv.org/pdf/2503.11111.pdf"

    # Visited cycle returns None
    assert (
        discover_hop2_candidate(
            hop1_url="https://project.example.org/landing",
            hop1_links=[
                {
                    "url": "https://arxiv.org/abs/2503.11111",
                    "anchor_text": "paper",
                    "context_snippet": "",
                }
            ],
            effective_fetch_pdfs=True,
            visited_canonical_urls={"https://arxiv.org/pdf/2503.11111.pdf"},
        )
        is None
    )


def test_1f_t06_summary_html_parser_deadline_fingerprint_and_error_sanitization() -> None:
    """1f-T06 / F-09 / F-12: stdlib HTMLParser links, deadline, fingerprint, error sanitize."""
    summary_html = (
        '<p>See <a href="https://arxiv.org/abs/2504.00001">the preprint</a> and '
        '<a href="javascript:evil()">bad</a> and <a href="/relative/paper.pdf">PDF</a>.</p>'
        '<script><a href="https://evil.example.org/ignored.pdf">skip</a></script>'
    )
    links = extract_links_from_summary_html(summary_html, base_url="https://site.example.org/post")
    urls = [lk.url for lk in links]
    assert "https://arxiv.org/abs/2504.00001" in urls
    assert "https://site.example.org/relative/paper.pdf" in urls
    assert not any("javascript:" in u or "evil.example.org" in u for u in urls)

    assert (
        sanitize_external_url("https://user:pass@example.org/path#frag")
        == "https://example.org/path"
    )
    assert sanitize_external_url("ftp://example.org/file.pdf") is None

    assert (
        compute_per_item_deadline_seconds(
            research_timeout_seconds=30, research_max_sources_per_item=2
        )
        == 300.0
    )
    assert (
        compute_per_item_deadline_seconds(
            research_timeout_seconds=120, research_max_sources_per_item=5
        )
        == 300.0
    )

    fp1 = compute_research_sources_fingerprint(
        [
            ("https://b.org/p.pdf", "ok", "excerpt B"),
            ("https://a.org/p.pdf", "ok", "excerpt A"),
            ("https://c.org/p.pdf", "failed", "err"),
        ]
    )
    fp2 = compute_research_sources_fingerprint(
        [
            ("https://a.org/p.pdf", "ok", "excerpt A"),
            ("https://b.org/p.pdf", "ok", "excerpt B"),
        ]
    )
    assert fp1 == fp2 and fp1 != ""
    assert compute_research_sources_fingerprint([("https://c.org/p.pdf", "failed", None)]) == ""

    sanitized = sanitize_research_error(
        "Failed connecting to 192.168.1.50:8080 at /var/lib/smartrss/app.py\n"
    )
    assert sanitized is not None
    assert "192.168.1.50" not in sanitized
    assert "/var/lib/smartrss" not in sanitized


@hyp_settings(max_examples=40, deadline=None)
@given(
    urls=st.lists(
        st.sampled_from(
            [
                "https://arxiv.org/abs/2501.00001",
                "https://arxiv.org/pdf/2501.00001.pdf",
                "https://github.com/org/repo",
                "https://blog.example.org/item",
                "https://news.ycombinator.com/item?id=1",
                "https://site.example.org/report.pdf",
            ]
        ),
        min_size=0,
        max_size=8,
    ),
    max_sources=st.integers(min_value=1, max_value=5),
    fetch_pdfs=st.booleans(),
)
def test_1f_t06_property_discover_candidates_deduped_bounded_and_acyclic(
    urls: list[str],
    max_sources: int,
    fetch_pdfs: bool,
) -> None:
    """1f-T06 property: Candidate list is bounded, canonical-unique, and excludes item itself."""
    item_url = "https://blog.example.org/item"
    cands = discover_candidates(
        item_raw_url=item_url,
        item_canonical_url=item_url,
        extracted_links=[
            ExtractedLink(url=u, anchor_text="paper", context_snippet="benchmark") for u in urls
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": fetch_pdfs},
        effective_fetch_pdfs=fetch_pdfs,
        effective_max_hops=1,
        max_sources=max_sources,
        trigger_reason="feed_policy",
    )
    if fetch_pdfs:
        assert len(cands) <= max_sources
    else:
        fetchable_cands = [c for c in cands if not c.is_pdf_target]
        blocked_pdf_cands = [c for c in cands if c.is_pdf_target]
        assert len(fetchable_cands) <= max_sources
        assert len(blocked_pdf_cands) <= 1
    canons = [c.canonical_source_url for c in cands]
    assert len(canons) == len(set(canons))
    assert item_url not in canons


def test_z03_blocked_pdfs_do_not_consume_fetch_slots() -> None:
    """Z-03: With fetch_pdfs=False, record <=1 blocked PDF without consuming max_sources slots."""
    cands = discover_candidates(
        item_raw_url="https://blog.example.org/release",
        item_canonical_url="https://blog.example.org/release",
        extracted_links=[
            {
                "url": "https://papers.example.org/paper1.pdf",
                "anchor_text": "paper 1",
                "context_snippet": "primary paper",
            },
            {
                "url": "https://papers.example.org/paper2.pdf",
                "anchor_text": "paper 2",
                "context_snippet": "appendix pdf",
            },
            {
                "url": "https://github.com/acme/model",
                "anchor_text": "source code repository",
                "context_snippet": "official implementation",
            },
            {
                "url": "https://docs.acme.example.org/benchmarks",
                "anchor_text": "official benchmark report",
                "context_snippet": "evaluation results",
            },
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": False, "max_hops": 1},
        effective_fetch_pdfs=False,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    blocked_pdfs = [c for c in cands if c.is_pdf_target]
    fetchable = [c for c in cands if not c.is_pdf_target]
    assert len(blocked_pdfs) == 1
    assert len(fetchable) == 2
    assert any(c.source_url == "https://github.com/acme/model" for c in fetchable)
    assert any(c.source_url == "https://docs.acme.example.org/benchmarks" for c in fetchable)


def test_z08_legacy_arxiv_subclass_rewrite() -> None:
    """Z-08: Legacy arXiv IDs with subject subclass (e.g. math.GT/0309136) rewrite to PDF."""
    assert rewrite_primary_source_url(
        "https://arxiv.org/abs/math.GT/0309136", allow_pdf_rewrite=True
    ) == ("https://arxiv.org/pdf/math.GT/0309136.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://arxiv.org/abs/cs.AI/0101001v2", allow_pdf_rewrite=True
    ) == ("https://arxiv.org/pdf/cs.AI/0101001v2.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://arxiv.org/abs/math.GT/0309136", allow_pdf_rewrite=False
    ) == ("https://arxiv.org/abs/math.GT/0309136", "arxiv", False)


def test_1f_t06_domain_edge_cases_hop0_nav_links_rewrites_and_sanitization() -> None:
    """Cover hop-0 Tier-A item URLs, URL sanitization edge cases, nav penalties, and rewrites."""
    # sanitize_external_url edge cases
    assert sanitize_external_url("") is None
    assert sanitize_external_url("   #section") is None
    assert sanitize_external_url("https://example.org/bad\x07path") is None
    assert sanitize_external_url("http:///no-host") is None
    assert sanitize_external_url("https://example.org:99999/bad-port") is None
    assert sanitize_external_url("https://example.org:8443/custom") == (
        "https://example.org:8443/custom"
    )
    assert sanitize_external_url("https://example.org:443/default-port") == (
        "https://example.org/default-port"
    )
    assert sanitize_external_url("https://example.org/image.PNG") is None

    # extract_links_from_summary_html edge cases: None, nested skip tags, long text tail, dedup
    assert extract_links_from_summary_html(None) == []
    long_chunks = "".join(f"<span>chunk {i} </span>" for i in range(25))
    html = (
        f"<nav><a href='https://nav.example.org/a'>Nav</a><div>nested</div></nav>"
        f"{long_chunks}"
        f"<a title='nohref'>skip</a>"
        f"<a href='https://arxiv.org/abs/2508.00001'>First</a>"
        f"<a href='https://arxiv.org/abs/2508.00001'>Duplicate</a>"
    )
    extracted = extract_links_from_summary_html(html, base_url="https://site.example.org/p")
    assert [lk.url for lk in extracted] == ["https://arxiv.org/abs/2508.00001"]

    # rewrite_primary_source_url additional branches
    assert rewrite_primary_source_url("javascript:alert(1)", allow_pdf_rewrite=True) == (
        "javascript:alert(1)",
        "other",
        False,
    )
    assert rewrite_primary_source_url(
        "https://arxiv.org/custom/supplement.pdf", allow_pdf_rewrite=False
    ) == ("https://arxiv.org/custom/supplement.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://arxiv.org/list/cs.AI/recent", allow_pdf_rewrite=True
    ) == (
        "https://arxiv.org/list/cs.AI/recent",
        "arxiv",
        False,
    )
    assert rewrite_primary_source_url(
        "https://openreview.net/pdf?id=xyz999", allow_pdf_rewrite=False
    ) == ("https://openreview.net/pdf?id=xyz999", "pdf", True)
    assert rewrite_primary_source_url(
        "https://aclanthology.org/2024.acl-long.123.pdf", allow_pdf_rewrite=False
    ) == ("https://aclanthology.org/2024.acl-long.123.pdf", "pdf", True)
    assert rewrite_primary_source_url("https://github.com/org", allow_pdf_rewrite=False) == (
        "https://github.com/org",
        "html",
        False,
    )
    assert rewrite_primary_source_url(
        "https://gitlab.com/org/project", allow_pdf_rewrite=False
    ) == ("https://gitlab.com/org/project", "repo", False)
    assert rewrite_primary_source_url(
        "https://datatracker.ietf.org/doc/rfc9110/", allow_pdf_rewrite=False
    ) == ("https://datatracker.ietf.org/doc/rfc9110/", "repo", False)
    assert rewrite_primary_source_url("https://example.org/article", allow_pdf_rewrite=False) == (
        "https://example.org/article",
        "html",
        False,
    )

    # Hop-0 direct Tier-A item URL discovery (max_hops=0 still returns Hop-0 candidate)
    hop0 = discover_candidates(
        item_raw_url="https://arxiv.org/abs/2508.99999",
        item_canonical_url="https://arxiv.org/abs/2508.99999",
        feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 0},
        effective_fetch_pdfs=True,
        effective_max_hops=0,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert len(hop0) == 1
    assert hop0[0].hop_depth == 0
    assert hop0[0].source_url == "https://arxiv.org/pdf/2508.99999.pdf"

    # Same-site nav link penalty & invalid links ignored
    cands_nav = discover_candidates(
        item_raw_url="https://blog.example.org/posts/launch",
        item_canonical_url="https://blog.example.org/posts/launch",
        extracted_links=[
            {
                "url": "https://blog.example.org/tag/ai",
                "anchor_text": "paper",
                "context_snippet": "",
            },
            {"url": "javascript:void(0)", "anchor_text": "bad", "context_snippet": ""},
            {"url": "", "anchor_text": "empty", "context_snippet": ""},
        ],
        feed_research_policy={"enabled": True},
        effective_fetch_pdfs=False,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert cands_nav == []

    # discover_hop2_candidate skips invalid links and returns None when nothing qualifies
    assert (
        discover_hop2_candidate(
            hop1_url="https://project.example.org/home",
            hop1_links=[
                {"url": "javascript:bad()", "anchor_text": "bad", "context_snippet": ""},
                {
                    "url": "https://project.example.org/about",
                    "anchor_text": "about",
                    "context_snippet": "",
                },
            ],
            effective_fetch_pdfs=True,
        )
        is None
    )

    # effective_max_hops_for handles non-int gracefully
    assert effective_max_hops_for({"max_hops": "invalid"}, global_max_hops_cap=2) == 1

    # should_auto_research heuristic returns False when no Tier-A candidate exists
    assert should_auto_research(
        item_raw_url="https://news.example.org/plain",
        item_canonical_url="https://news.example.org/plain",
        extracted_links=[],
        raw_summary="<p>Just a short update.</p>",
        feed_status="active",
        feed_research_policy={"enabled": False, "fetch_pdfs": False},
        research_enabled=True,
        research_auto_heuristic_enabled=True,
        research_max_hops_cap=1,
    ) == (False, None)

    # sanitize_research_error None / whitespace-only / long truncation
    assert sanitize_research_error(None) is None
    assert sanitize_research_error("   \x00\t  ") is None
    long_msg = sanitize_research_error("x" * 700)
    assert long_msg is not None and len(long_msg) == 500
