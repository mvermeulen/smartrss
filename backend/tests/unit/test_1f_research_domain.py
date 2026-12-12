"""Unit & Hypothesis property tests for smartrss.domain.research (1f-T06)."""

from __future__ import annotations

import json
from pathlib import Path

from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st

from smartrss.domain.research import (
    ExtractedLink,
    _score_candidate,
    compute_per_item_deadline_seconds,
    compute_research_sources_fingerprint,
    discover_candidates,
    discover_entry_candidates,
    discover_hop2_candidate,
    effective_max_hops_for,
    extract_arxiv_paper_id,
    extract_links_from_summary_html,
    is_recognized_paper_url,
    is_recognized_repo_url,
    rewrite_primary_source_url,
    sanitize_external_url,
    sanitize_research_error,
    should_auto_research,
)

ARXIV_ABS_FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "research" / "arxiv_abs_links.json"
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
        "html",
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


# ---------------------------------------------------------------------------
# AR-01, AR-02, AR-03 regressions (v1.0.3 arXiv research link selection)
# ---------------------------------------------------------------------------


def test_ar01_arxiv_30_link_fixture_picks_pdf_first_for_feed_policy_and_user_request() -> None:
    """AR-01/AR-01-F1/AR-02/AR-03: 30-link arXiv fixture yields ONLY canonical PDF."""
    fixture = json.loads(ARXIV_ABS_FIXTURE_PATH.read_text(encoding="utf-8"))
    links = fixture["links"]
    assert len(links) == 30

    for trigger in ("feed_policy", "user_request"):
        for max_sources in (2, 6):
            cands = discover_candidates(
                item_raw_url=fixture["item_raw_url"],
                item_canonical_url=fixture["item_canonical_url"],
                extracted_links=links,
                feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 1},
                effective_fetch_pdfs=True,
                effective_max_hops=1,
                max_sources=max_sources,
                trigger_reason=trigger,
            )
            assert len(cands) == 1
            assert cands[0].source_url == "https://arxiv.org/pdf/2612.15599.pdf"
            assert cands[0].hop_depth == 0
            assert cands[0].is_pdf_target is True


def test_ar01_f1_repo_hosts_require_repo_paths_and_drop_docs_org_index_nav() -> None:
    """AR-01-F1: Repo hosts score as Tier B only for concrete repo paths, never docs/org/index."""
    good_repos = [
        "https://github.com/org/fast-inference",
        "https://github.com/org/fast-inference/releases/tag/v1.0",
        "https://huggingface.co/meta-llama/Llama-3.3-70B",
        "https://huggingface.co/datasets/allenai/dolma",
        "https://huggingface.co/spaces/gradio/demo-app",
        "https://gitlab.com/org/project",
        "https://gitlab.com/group/subgroup/project",
        "https://gitlab.com/org/project/-/releases/v1.0",
        "https://codeberg.org/acme/fast-kernel",
        "https://codeberg.org/acme/fast-kernel/releases/tag/v1.0",
    ]
    for url in good_repos:
        assert is_recognized_repo_url(url) is True, url
        assert rewrite_primary_source_url(url, allow_pdf_rewrite=True) == (url, "repo", False), url

    non_repo_nav_urls = [
        "https://huggingface.co/docs/hub/spaces",
        "https://huggingface.co/huggingface",
        "https://huggingface.co/spaces",
        "https://huggingface.co/models",
        "https://huggingface.co/datasets",
        "https://huggingface.co/datasets/allenai",
        "https://huggingface.co/pricing",
        "https://huggingface.co/login",
        "https://gitlab.com/explore",
        "https://gitlab.com/org",
        "https://gitlab.com/help/user/index",
        "https://gitlab.com/pricing",
        "https://codeberg.org/explore/repos",
        "https://codeberg.org/acme",
        "https://codeberg.org/org/create",
        "https://codeberg.org/about",
        "https://github.com/org",
        "https://github.com/features/copilot",
        "https://github.com/pricing",
    ]
    for url in non_repo_nav_urls:
        assert is_recognized_repo_url(url) is False, url
        assert rewrite_primary_source_url(url, allow_pdf_rewrite=True) == (url, "html", False), url

    # Non-repo nav/docs/org pages on repo hosts are dropped even with primary-source cues.
    cands_bad = discover_candidates(
        item_raw_url="https://blog.example.org/post",
        item_canonical_url="https://blog.example.org/post",
        extracted_links=[
            {"url": u, "anchor_text": "source code repository paper"} for u in non_repo_nav_urls
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 1},
        effective_fetch_pdfs=True,
        effective_max_hops=1,
        max_sources=10,
        trigger_reason="feed_policy",
    )
    assert cands_bad == []

    # discover_entry_candidates also drops non-repo nav/docs/org pages on repo hosts.
    assert (
        discover_entry_candidates(
            [{"url": u, "anchor": "repo"} for u in non_repo_nav_urls],
            item_canonical_url="https://digest.example.org/issue-1",
            effective_fetch_pdfs=True,
            max_sources=5,
        )
        == []
    )

    # GitLab issue URL is plain html (not repo), and HF blog post remains plain html (not dropped).
    assert is_recognized_repo_url("https://example.org/owner/repo") is False
    assert is_recognized_repo_url("https://gitlab.com/org/project/-/issues/42") is False
    assert rewrite_primary_source_url(
        "https://gitlab.com/org/project/-/issues/42", allow_pdf_rewrite=True
    ) == ("https://gitlab.com/org/project/-/issues/42", "html", False)
    assert is_recognized_repo_url("https://huggingface.co/blog/deepseek-r1") is False
    cands_blog = discover_candidates(
        item_raw_url="https://news.example.org/story",
        item_canonical_url="https://news.example.org/story",
        extracted_links=[
            {"url": "https://huggingface.co/blog/deepseek-r1", "anchor_text": "official blog"}
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": False, "max_hops": 1},
        effective_fetch_pdfs=False,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert len(cands_blog) == 1
    assert cands_blog[0].source_type == "html"
    assert cands_blog[0].source_url == "https://huggingface.co/blog/deepseek-r1"


def test_ar01_non_paper_pages_on_arxiv_and_other_paper_hosts_dropped() -> None:
    """AR-01: Non-paper pages on arXiv and all other Tier-A paper hosts are never candidates."""
    non_paper_arxiv_links = [
        "https://arxiv.org/auth/show-endorsers/2612.15599",
        "https://arxiv.org/list/cs.AI/recent",
        "https://arxiv.org/list/cs.AI/2026-12",
        "https://arxiv.org/prevnext?id=2612.15599&function=prev&context=cs.AI",
        "https://arxiv.org/show-email/abcdef12/2612.15599",
        "https://arxiv.org/src/2612.15599",
        "https://arxiv.org/audio/2612.15599",
        "https://arxiv.org/format/2612.15599",
    ]
    non_paper_other_hosts = [
        "https://openreview.net/group?id=ICLR.cc/2026",
        "https://openreview.net/profile?id=~Jane_Doe1",
        "https://aclanthology.org/venues/acl/",
        "https://aclanthology.org/people/j/jane-doe/",
        "https://www.biorxiv.org/collection/neuroscience",
        "https://medrxiv.org/about",
        "https://papers.ssrn.com/sol3/DisplayJournalBrowse.cfm",
        "https://doi.org/the-identifier/what-is-a-doi/",
    ]
    all_bad = [*non_paper_arxiv_links, *non_paper_other_hosts]

    # Even with strong primary-source cue text and an external item host, every non-paper page
    # on a paper host is dropped.
    cands = discover_candidates(
        item_raw_url="https://blog.example.org/review",
        item_canonical_url="https://blog.example.org/review",
        extracted_links=[
            {
                "url": u,
                "anchor_text": "Which authors of this paper are endorsers?",
                "context_snippet": "paper preprint pdf",
            }
            for u in all_bad
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 1},
        effective_fetch_pdfs=True,
        effective_max_hops=1,
        max_sources=10,
        trigger_reason="feed_policy",
    )
    assert cands == []

    # Hop 0 must not emit a non-paper page on a paper host even when canonical_url differs
    # and guidance matches (trigger_reason='user_request' relaxes min_score to 15).
    assert (
        discover_candidates(
            item_raw_url="https://openreview.net/group?id=ICLR.cc/2026",
            item_canonical_url="https://iclr.cc/virtual/2026",
            feed_research_policy={
                "enabled": True,
                "fetch_pdfs": True,
                "max_hops": 1,
                "guidance": "iclr",
            },
            effective_fetch_pdfs=True,
            effective_max_hops=1,
            max_sources=2,
            trigger_reason="user_request",
        )
        == []
    )

    # _score_candidate at hop 0 must NOT award Tier A (+80) to non-paper URLs on paper hosts.
    assert (
        _score_candidate(
            effective_url="https://arxiv.org/list/cs.AI/recent",
            original_url="https://arxiv.org/list/cs.AI/recent",
            source_type="html",
            is_pdf_target=False,
            item_host="arxiv.org",
            anchor_text="",
            context_snippet="",
            guidance_tokens=frozenset(),
            hop_depth=0,
        )
        == 0
    )

    # Entry candidates and Hop-2 also reject non-paper pages on paper hosts.
    assert (
        discover_entry_candidates(
            [{"url": u, "anchor": "paper"} for u in all_bad],
            item_canonical_url="https://digest.example.org/issue-1",
            effective_fetch_pdfs=True,
            max_sources=5,
        )
        == []
    )
    assert (
        discover_hop2_candidate(
            hop1_url="https://project.example.org/landing",
            hop1_links=[{"url": u, "anchor_text": "paper"} for u in all_bad],
            effective_fetch_pdfs=True,
        )
        is None
    )

    # Legitimate paper URLs on each paper host remain recognized as Tier A.
    good_paper_urls = [
        "https://arxiv.org/abs/2612.15599",
        "https://openreview.net/forum?id=abc123XYZ",
        "https://aclanthology.org/2024.acl-long.123/",
        "https://www.biorxiv.org/content/10.1101/2026.01.15.575123v1",
        "https://medrxiv.org/content/10.1101/2026.02.01.26300001v1",
        "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4567890",
        "https://doi.org/10.1145/3544548.3581234",
    ]
    for url in good_paper_urls:
        assert is_recognized_paper_url(url) is True, url
    for url in all_bad:
        assert is_recognized_paper_url(url) is False, url


def test_ar01_own_paper_pdf_ranks_ahead_of_higher_scoring_outbound_links() -> None:
    """AR-01: Item's own paper PDF (hop 0) outranks outbound links even with lower raw score."""
    cands = discover_candidates(
        item_raw_url="https://arxiv.org/abs/2612.15599",
        item_canonical_url="https://arxiv.org/abs/2612.15599",
        extracted_links=[
            {
                "url": "https://doi.org/10.1145/3544548.3581234",
                "anchor_text": "Published conference paper",
                "context_snippet": "Full technical report benchmark",
            },
            {
                "url": "https://openreview.net/forum?id=abc123",
                "anchor_text": "OpenReview paper",
                "context_snippet": "paper reviews",
            },
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 1},
        effective_fetch_pdfs=True,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert len(cands) == 2
    assert cands[0].source_url == "https://arxiv.org/pdf/2612.15599.pdf"
    assert cands[0].hop_depth == 0
    assert cands[0].is_pdf_target is True

    # OpenReview forum at hop 0 + same PDF link at hop 1 keeps hop 0; duplicate non-arXiv hop-1
    # link with higher score replaces lower-scored duplicate.
    cands_or = discover_candidates(
        item_raw_url="https://openreview.net/forum?id=abc123",
        item_canonical_url="https://openreview.net/forum?id=abc123",
        extracted_links=[
            {"url": "https://openreview.net/pdf?id=abc123", "anchor_text": "Download PDF"},
            {"url": "https://github.com/org/repo", "anchor_text": "code"},
            {"url": "https://github.com/org/repo", "anchor_text": "official source code paper"},
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 1},
        effective_fetch_pdfs=True,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert cands_or[0].source_url == "https://openreview.net/pdf?id=abc123"
    assert cands_or[0].hop_depth == 0
    assert cands_or[1].score == 95


def test_ar01_pdf_wins_equal_score_tie_and_preserves_z03_when_pdfs_disabled() -> None:
    """AR-01: Equal-score ties favor is_pdf_target when PDFs allowed; Z-03 intact when blocked."""
    # Both score 80 (Tier A) + 25 (cue) + 15 (external) = 120.
    # Non-PDF URL sorts alphabetically BEFORE PDF URL ("a" < "z").
    links = [
        {
            "url": "https://doi.org/10.1145/1000000.1000001",
            "anchor_text": "paper",
            "context_snippet": "",
        },
        {
            "url": "https://z-lab.example.org/full-paper.pdf",
            "anchor_text": "paper",
            "context_snippet": "",
        },
        {
            "url": "https://github.com/org/impl",
            "anchor_text": "source code repository",
            "context_snippet": "",
        },
    ]
    cands_pdf_allowed = discover_candidates(
        item_raw_url="https://blog.example.org/post",
        item_canonical_url="https://blog.example.org/post",
        extracted_links=links,
        feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 1},
        effective_fetch_pdfs=True,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert cands_pdf_allowed[0].source_url == "https://z-lab.example.org/full-paper.pdf"
    assert cands_pdf_allowed[0].is_pdf_target is True
    assert cands_pdf_allowed[0].score == cands_pdf_allowed[1].score

    # With PDFs NOT allowed: Z-03 holds (at most 1 blocked PDF, consuming 0 fetchable slots).
    cands_pdf_blocked = discover_candidates(
        item_raw_url="https://blog.example.org/post",
        item_canonical_url="https://blog.example.org/post",
        extracted_links=[
            *links,
            {
                "url": "https://z-lab.example.org/appendix.pdf",
                "anchor_text": "paper",
                "context_snippet": "",
            },
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": False, "max_hops": 1},
        effective_fetch_pdfs=False,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    blocked = [c for c in cands_pdf_blocked if c.is_pdf_target]
    fetchable = [c for c in cands_pdf_blocked if not c.is_pdf_target]
    assert len(blocked) == 1
    assert len(fetchable) == 2


def test_ar02_arxiv_doi_rewrite_new_legacy_versioned_and_self_hop0_skip() -> None:
    """AR-02: arXiv DOIs (new-style, legacy, versioned, percent-encoded) rewrite to arXiv URLs."""
    assert rewrite_primary_source_url(
        "https://doi.org/10.48550/arXiv.2612.15599", allow_pdf_rewrite=True
    ) == ("https://arxiv.org/pdf/2612.15599.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://doi.org/10.48550/arXiv.2612.15599", allow_pdf_rewrite=False
    ) == ("https://arxiv.org/abs/2612.15599", "arxiv", False)
    assert rewrite_primary_source_url(
        "https://dx.doi.org/10.48550/arxiv.2612.15599v2", allow_pdf_rewrite=True
    ) == ("https://arxiv.org/pdf/2612.15599v2.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://doi.org/10.48550/arXiv.hep-th/9901001", allow_pdf_rewrite=True
    ) == ("https://arxiv.org/pdf/hep-th/9901001.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://doi.org/10.48550/arXiv.math.GT/0309136v1", allow_pdf_rewrite=True
    ) == ("https://arxiv.org/pdf/math.GT/0309136v1.pdf", "arxiv", True)
    assert rewrite_primary_source_url(
        "https://doi.org/10.48550/arXiv.math.GT%2F0309136v1", allow_pdf_rewrite=False
    ) == ("https://arxiv.org/abs/math.GT/0309136v1", "arxiv", False)

    # Non-arXiv publisher DOIs remain HTML (not rewritten to arXiv) and recognized as Tier A.
    assert rewrite_primary_source_url(
        "https://doi.org/10.1145/3544548.3581234", allow_pdf_rewrite=True
    ) == ("https://doi.org/10.1145/3544548.3581234", "html", False)

    # When PDFs are disabled on an arXiv abstract item, neither Hop 0 nor the arXiv DOI re-emits
    # the item's own abstract page.
    cands_no_pdf = discover_candidates(
        item_raw_url="https://arxiv.org/abs/2612.15599",
        item_canonical_url="https://arxiv.org/abs/2612.15599",
        extracted_links=[
            {
                "url": "https://doi.org/10.48550/arXiv.2612.15599",
                "anchor_text": "paper DOI",
                "context_snippet": "",
            },
            {
                "url": "https://arxiv.org/abs/2612.15599v1",
                "anchor_text": "[v1]",
                "context_snippet": "",
            },
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": False, "max_hops": 1},
        effective_fetch_pdfs=False,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert cands_no_pdf == []


def test_ar03_arxiv_versioned_and_unversioned_dedup_and_distinct_papers() -> None:
    """AR-03: <id>, <id>v1, <id>v2 collapse to 1 candidate; two distinct papers stay 2."""
    # External post linking unversioned, v1, v2, HF mirror, and arXiv DOI for one paper
    cands_one = discover_candidates(
        item_raw_url="https://blog.example.org/roundup",
        item_canonical_url="https://blog.example.org/roundup",
        extracted_links=[
            {"url": "https://arxiv.org/html/2612.15599v1", "anchor_text": "paper v1"},
            {"url": "https://arxiv.org/pdf/2612.15599v2", "anchor_text": "paper v2"},
            {"url": "https://arxiv.org/abs/2612.15599", "anchor_text": "arXiv link"},
            {"url": "https://huggingface.co/papers/2612.15599v1", "anchor_text": "HF paper"},
            {"url": "https://doi.org/10.48550/arXiv.2612.15599", "anchor_text": "DOI"},
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 1},
        effective_fetch_pdfs=True,
        effective_max_hops=1,
        max_sources=4,
        trigger_reason="feed_policy",
    )
    assert len(cands_one) == 1
    assert cands_one[0].source_url == "https://arxiv.org/pdf/2612.15599.pdf"

    # When item itself points to v2, keep v2 despite unversioned / v1 outbound links.
    cands_item_v2 = discover_candidates(
        item_raw_url="https://arxiv.org/abs/2612.15599v2",
        item_canonical_url="https://arxiv.org/abs/2612.15599v2",
        extracted_links=[
            {"url": "https://arxiv.org/pdf/2612.15599", "anchor_text": "View PDF"},
            {"url": "https://arxiv.org/html/2612.15599v1", "anchor_text": "HTML"},
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 1},
        effective_fetch_pdfs=True,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    assert len(cands_item_v2) == 1
    assert cands_item_v2[0].source_url == "https://arxiv.org/pdf/2612.15599v2.pdf"
    assert cands_item_v2[0].hop_depth == 0

    # Two distinct papers still yield two candidates.
    cands_two = discover_candidates(
        item_raw_url="https://blog.example.org/roundup",
        item_canonical_url="https://blog.example.org/roundup",
        extracted_links=[
            {"url": "https://arxiv.org/abs/2612.15599v1", "anchor_text": "paper 1"},
            {"url": "https://arxiv.org/pdf/2612.15599", "anchor_text": "paper 1 pdf"},
            {"url": "https://arxiv.org/abs/2501.00001v2", "anchor_text": "paper 2"},
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": True, "max_hops": 1},
        effective_fetch_pdfs=True,
        effective_max_hops=1,
        max_sources=4,
        trigger_reason="feed_policy",
    )
    assert len(cands_two) == 2
    assert {c.source_url for c in cands_two} == {
        "https://arxiv.org/pdf/2612.15599.pdf",
        "https://arxiv.org/pdf/2501.00001v2.pdf",
    }

    # Entry candidates and hop-2 visited check also deduplicate across arXiv versions.
    entry_cands = discover_entry_candidates(
        [
            {"url": "https://arxiv.org/abs/2612.15599v1", "anchor": "v1"},
            {"url": "https://arxiv.org/pdf/2612.15599", "anchor": "unversioned"},
            {"url": "https://arxiv.org/abs/2501.00001", "anchor": "other"},
        ],
        item_canonical_url="https://digest.example.org/issue-1",
        effective_fetch_pdfs=True,
        max_sources=3,
    )
    assert [c.source_url for c in entry_cands] == [
        "https://arxiv.org/pdf/2612.15599.pdf",
        "https://arxiv.org/pdf/2501.00001.pdf",
    ]

    assert extract_arxiv_paper_id("https://huggingface.co/papers/2612.15599v2") == (
        "2612.15599",
        2,
    )
    assert extract_arxiv_paper_id("https://doi.org/10.48550/arXiv.2612.15599v1") == (
        "2612.15599",
        1,
    )
    assert (
        discover_hop2_candidate(
            hop1_url="https://project.example.org/landing",
            hop1_links=[
                {"url": "https://arxiv.org/html/2612.15599v1", "anchor_text": "paper"},
                {"url": "https://arxiv.org/pdf/2612.15599", "anchor_text": "pdf"},
                {"url": "https://z.example.org/same.pdf", "anchor_text": "link"},
                {"url": "https://z.example.org/same.pdf", "anchor_text": "paper pdf"},
            ],
            effective_fetch_pdfs=True,
        )
        is not None
    )
    assert (
        discover_hop2_candidate(
            hop1_url="https://project.example.org/landing",
            hop1_links=[{"url": "https://arxiv.org/html/2612.15599v1", "anchor_text": "paper"}],
            effective_fetch_pdfs=True,
            visited_canonical_urls={"https://arxiv.org/pdf/2612.15599.pdf"},
        )
        is None
    )


def test_ar03_f1_hop2_dedupes_versioned_and_unversioned_arxiv_links() -> None:
    """AR-03-F1: Hop-2 links to <id>v1, <id>v2 (higher score) and <id> merge to unversioned."""
    hop2 = discover_hop2_candidate(
        hop1_url="https://project.example.org/landing",
        hop1_links=[
            {"url": "https://arxiv.org/html/2612.15599v1", "anchor_text": "paper"},
            {"url": "https://arxiv.org/pdf/2612.15599v2", "anchor_text": "paper"},
            {"url": "https://arxiv.org/abs/2612.15599", "anchor_text": "[link]"},
        ],
        effective_fetch_pdfs=True,
    )
    assert hop2 is not None
    assert hop2.source_url == "https://arxiv.org/pdf/2612.15599.pdf"
    assert hop2.score == 120


def test_ar03_f2_pdfs_off_keeps_arxiv_html_full_text_separate_from_abs() -> None:
    """AR-03-F2: With fetch_pdfs=False, arXiv /html/ full text is kept separate from /abs/."""
    fixture = json.loads(ARXIV_ABS_FIXTURE_PATH.read_text(encoding="utf-8"))
    cands = discover_candidates(
        item_raw_url=fixture["item_raw_url"],
        item_canonical_url=fixture["item_canonical_url"],
        extracted_links=fixture["links"],
        feed_research_policy={"enabled": True, "fetch_pdfs": False, "max_hops": 1},
        effective_fetch_pdfs=False,
        effective_max_hops=1,
        max_sources=2,
        trigger_reason="feed_policy",
    )
    fetchable = [c for c in cands if not c.is_pdf_target]
    blocked = [c for c in cands if c.is_pdf_target]
    assert [c.source_url for c in fetchable] == ["https://arxiv.org/html/2612.15599v1"]
    assert fetchable[0].source_type == "arxiv"
    assert [c.source_url for c in blocked] == ["https://arxiv.org/pdf/2612.15599.pdf"]

    # Versioned & unversioned /html/ links still deduplicate to one /html/ candidate, separate
    # from /abs/.
    cands_html_versions = discover_candidates(
        item_raw_url="https://arxiv.org/abs/2612.15599",
        item_canonical_url="https://arxiv.org/abs/2612.15599",
        extracted_links=[
            {"url": "https://arxiv.org/html/2612.15599v1", "anchor_text": "HTML v1 paper"},
            {"url": "https://arxiv.org/html/2612.15599v2", "anchor_text": "HTML v2 paper"},
            {"url": "https://arxiv.org/html/2612.15599", "anchor_text": "HTML"},
            {"url": "https://arxiv.org/abs/2612.15599v1", "anchor_text": "[v1]"},
        ],
        feed_research_policy={"enabled": True, "fetch_pdfs": False, "max_hops": 1},
        effective_fetch_pdfs=False,
        effective_max_hops=1,
        max_sources=4,
        trigger_reason="feed_policy",
    )
    assert [c.source_url for c in cands_html_versions] == ["https://arxiv.org/html/2612.15599"]
