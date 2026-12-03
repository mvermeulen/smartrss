"""Boundary & static-guard tests for Milestone 1f (1f-T02, 1f-T03, 1f-T04, 1f-T05)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import resource
import tempfile
import time
import zlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pymupdf
import pytest

from smartrss.extract.client import (
    MAX_CONCURRENT_HTML_SUBPROCESSES,
    MAX_CONCURRENT_PDF_SUBPROCESSES,
    WORKER_OVERHEAD_MIB,
    compute_worst_case_container_memory_mib,
    extract_html_isolated,
    extract_pdf_isolated,
)
from smartrss.extract.runner import (
    HARD_MAX_PDF_PAGES,
    HTML_RLIMIT_AS_MIB,
    MAX_EXTRACTED_LINKS,
    MAX_EXTRACTED_LINKS_BYTES,
    PDF_RLIMIT_AS_MIB,
)
from smartrss.security.safe_http import (
    DomainRateLimiter,
    ResponseTooLargeError,
    SafeHttpClient,
    SSRFBlockedError,
    SSRFPolicy,
    UnsupportedMediaTypeError,
    parse_media_type,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = REPO_ROOT / "backend" / "src" / "smartrss"


def _make_pdf(
    pages: list[str],
    *,
    title: str | None = None,
    user_pw: str | None = None,
    owner_pw: str | None = None,
) -> bytes:
    doc = pymupdf.open()
    if title is not None:
        doc.set_metadata({"title": title})
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text, fontsize=10)
    if user_pw is not None or owner_pw is not None:
        raw = doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=user_pw or "",
            owner_pw=owner_pw or "owner-secret",
        )
    else:
        raw = doc.tobytes()
    doc.close()
    return bytes(raw)


def _make_flate_text_bomb_pdf(*, uncompressed_mb: int = 800) -> bytes:
    """Build a small valid PDF whose single Flate page stream expands to ~uncompressed_mb MiB."""
    # Highly compressible repeated text operators: BT /F1 10 Tf (AAAA...) Tj ET
    unit = b"BT /F1 10 Tf (AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA) Tj ET\n"
    repeats = (uncompressed_mb * 1024 * 1024) // len(unit)
    comp = zlib.compressobj(level=9)
    compressed_parts: list[bytes] = []
    batch = unit * 4096
    full_batches, rem = divmod(repeats, 4096)
    for _ in range(full_batches):
        compressed_parts.append(comp.compress(batch))
    if rem:
        compressed_parts.append(comp.compress(unit * rem))
    compressed_parts.append(comp.flush())
    stream_data = b"".join(compressed_parts)

    objs: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_data)} /Filter /FlateDecode >>\nstream\n".encode(
                "ascii"
            )
            + stream_data
            + b"\nendstream\nendobj\n"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


class _ChunkedBodyStream(httpx.AsyncByteStream):
    """Streaming body tracking how many chunks were actually pulled by the client."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.chunks_yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.chunks_yielded += 1
            yield chunk


# ---------------------------------------------------------------------------
# 1f-T02: SafeHttpClient media-type gating, per-type byte caps, octet-stream sniff, arXiv rate limit
# ---------------------------------------------------------------------------


@pytest.mark.boundary
async def test_1f_t02_safe_http_media_type_header_gating_and_byte_caps() -> None:
    """1f-T02: Header-time media-type rejection, per-type caps, 1 KiB multi-chunk sniff, SSRF."""
    assert parse_media_type("Application/PDF; charset=binary") == "application/pdf"
    assert parse_media_type(None) == "application/octet-stream"
    assert parse_media_type("   ") == "application/octet-stream"

    video_stream = _ChunkedBodyStream([b"V" * 4096] * 50)
    html_big_stream = _ChunkedBodyStream([b"H" * 4096] * 20)
    bogus_octet_no_sniff = _ChunkedBodyStream([b"A" * 300, b"B" * 300, b"C" * 500, b"D" * 10000])
    bogus_octet_sniff = _ChunkedBodyStream([b"A" * 300, b"B" * 300, b"C" * 500, b"D" * 10000])
    good_pdf_chunked = _ChunkedBodyStream([b"  ", b"%PDF-", b"1.4\nrest of pdf"])
    short_eof_bad = _ChunkedBodyStream([b"not a pdf"])

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/video":
            return httpx.Response(200, headers={"Content-Type": "video/mp4"}, stream=video_stream)
        if path == "/big-html":
            return httpx.Response(
                200, headers={"Content-Type": "text/html; charset=utf-8"}, stream=html_big_stream
            )
        if path == "/bogus-octet-nosniff":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/octet-stream"},
                stream=bogus_octet_no_sniff,
            )
        if path == "/bogus-octet-sniff":
            return httpx.Response(
                200, headers={"Content-Type": "application/octet-stream"}, stream=bogus_octet_sniff
            )
        if path == "/missing-ct-pdf":
            return httpx.Response(200, headers={}, stream=good_pdf_chunked)
        if path == "/missing-ct-short-bad":
            return httpx.Response(200, headers={}, stream=short_eof_bad)
        if path == "/redir-scheme":
            return httpx.Response(302, headers={"Location": "file:///etc/passwd"})
        return httpx.Response(404, stream=_ChunkedBodyStream([b"missing"]))

    async def public_dns(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    policy = SSRFPolicy(resolver=public_dns)
    allowed = frozenset({"application/pdf", "application/x-pdf", "text/html", "text/plain"})
    per_type_caps = {
        "application/pdf": 100_000,
        "text/html": 16_384,
    }

    async with SafeHttpClient(policy, transport=httpx.MockTransport(handler)) as client:
        # 1. Video aborted at headers (zero chunks read!)
        with pytest.raises(UnsupportedMediaTypeError) as exc_info:
            await client.fetch(
                "https://example.org/video",
                allowed_media_types=allowed,
                max_bytes_by_media_type=per_type_caps,
            )
        assert exc_info.value.media_type == "video/mp4"
        assert video_stream.chunks_yielded == 0

        # 2. HTML hits 16 KiB per-type cap (not 100 KiB PDF cap)
        with pytest.raises(ResponseTooLargeError):
            await client.fetch(
                "https://example.org/big-html",
                allowed_media_types=allowed,
                max_bytes_by_media_type=per_type_caps,
            )
        assert html_big_stream.chunks_yielded < 10

        # 3. Octet-stream rejected at headers when NOT expecting PDF
        with pytest.raises(UnsupportedMediaTypeError):
            await client.fetch(
                "https://example.org/bogus-octet-nosniff",
                allowed_media_types=allowed,
                max_bytes_by_media_type=per_type_caps,
                sniff_pdf_for_octet_stream=False,
            )
        assert bogus_octet_no_sniff.chunks_yielded == 0

        # 4. Octet-stream with sniff=True buffers multi-chunk up to 1024 bytes, aborts early
        with pytest.raises(UnsupportedMediaTypeError):
            await client.fetch(
                "https://example.org/bogus-octet-sniff",
                allowed_media_types=allowed,
                max_bytes_by_media_type=per_type_caps,
                sniff_pdf_for_octet_stream=True,
            )
        assert (
            bogus_octet_sniff.chunks_yielded == 3
        )  # 300+300+500 = 1100 >= 1024; chunk 4 never read

        # 5. Missing/empty Content-Type treated as octet-stream; %PDF- succeeds when expected
        res = await client.fetch(
            "https://example.org/missing-ct-pdf",
            allowed_media_types=allowed,
            max_bytes_by_media_type=per_type_caps,
            sniff_pdf_for_octet_stream=True,
        )
        assert res.status_code == 200
        assert res.body_bytes == b"  %PDF-1.4\nrest of pdf"

        # 6. Short (<1024 bytes) missing Content-Type without %PDF- rejected at EOF
        with pytest.raises(UnsupportedMediaTypeError):
            await client.fetch(
                "https://example.org/missing-ct-short-bad",
                allowed_media_types=allowed,
                max_bytes_by_media_type=per_type_caps,
                sniff_pdf_for_octet_stream=True,
            )

        # 7. Redirect to non-HTTP scheme blocked by SSRFPolicy
        with pytest.raises(SSRFBlockedError):
            await client.fetch(
                "https://example.org/redir-scheme",
                allowed_media_types=allowed,
            )

    # 8. Real SafeTransport blocks direct loopback/private IP even on PDF fetch
    async with SafeHttpClient(policy) as real_client:
        with pytest.raises(SSRFBlockedError):
            await real_client.fetch(
                "http://127.0.0.1/secret.pdf",
                allowed_media_types=allowed,
            )


@pytest.mark.boundary
async def test_1f_t02_domain_rate_limiter_arxiv_politeness() -> None:
    """1f-T02 / F-13: DomainRateLimiter enforces >= 3.0s minimum interval for arxiv.org."""
    limiter = DomainRateLimiter(min_interval_seconds=1.0)
    assert limiter.min_interval_for("arxiv.org") >= 3.0
    assert limiter.min_interval_for("export.arxiv.org") >= 3.0
    assert limiter.min_interval_for("example.com") == 1.0


# ---------------------------------------------------------------------------
# 1f-T03: Static security guards (S1 pymupdf/lxml isolation + uv.lock pin F-03)
# ---------------------------------------------------------------------------


def test_1f_t03_static_pymupdf_lxml_and_uv_lock_pin_guards() -> None:
    """1f-T03: Forbid pymupdf.open/fitz.open/lxml outside extract/runner.py & verify uv.lock pin."""
    pymupdf_open_re = re.compile(r"\b(?:pymupdf|fitz)\.open\s*\(")
    lxml_import_re = re.compile(r"^\s*(?:from\s+lxml\b|import\s+lxml\b)", re.MULTILINE)
    html_ops_import_re = re.compile(
        r"^\s*(?:from\s+smartrss\.extract\.html_ops\b|import\s+smartrss\.extract\.html_ops\b|"
        r"from\s+\.html_ops\b)",
        re.MULTILINE,
    )

    runner_path = SRC_ROOT / "extract" / "runner.py"
    html_ops_path = SRC_ROOT / "extract" / "html_ops.py"
    lxml_allowed = {runner_path, html_ops_path}
    found_runner_open = False

    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        if py_file != runner_path:
            assert not pymupdf_open_re.search(source), (
                f"{py_file}: pymupdf.open / fitz.open is forbidden outside extract/runner.py (S1)"
            )
            assert not html_ops_import_re.search(source), (
                f"{py_file}: extract/html_ops.py uses lxml and must only be imported by "
                "isolated extract/runner.py subprocess (F-12, HD-05)"
            )
        if py_file not in lxml_allowed:
            assert not lxml_import_re.search(source), (
                f"{py_file}: lxml must stay inside isolated extract/runner.py subprocess (F-12)"
            )
        if py_file == runner_path:
            for match in pymupdf_open_re.finditer(source):
                found_runner_open = True
                call_slice = source[match.start() : match.start() + 120]
                assert "stream=" in call_slice and 'filetype="pdf"' in call_slice, (
                    "extract/runner.py pymupdf.open() must pass stream=... and "
                    f"filetype='pdf': {call_slice}"
                )

    assert found_runner_open, (
        "Expected pymupdf.open(stream=..., filetype='pdf') in extract/runner.py"
    )

    # F-03: Verify uv.lock resolves pymupdf inside >=1.28.2,<1.29
    lock_text = (REPO_ROOT / "backend" / "uv.lock").read_text(encoding="utf-8")
    m = re.search(r'name = "pymupdf"\s*\nversion = "([^"]+)"', lock_text)
    assert m is not None, "pymupdf package entry missing from backend/uv.lock"
    version_parts = tuple(int(p) for p in m.group(1).split(".")[:3])
    assert (1, 28, 2) <= version_parts < (1, 29, 0), (
        f"uv.lock pymupdf version {m.group(1)} outside pinned range >=1.28.2,<1.29 (F-03)"
    )


# ---------------------------------------------------------------------------
# 1f-T04: Real PyMuPDF subprocess fixtures, Flate text bomb, RLIMIT_FSIZE, compose budget
# ---------------------------------------------------------------------------


def test_1f_t04_container_memory_budget_formula_matches_docker_compose() -> None:
    """1f-T04 / F-01: Concurrent subprocess RLIMIT_AS + worker overhead <= worker mem_limit."""
    compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    # Extract worker block mem_limit (e.g. '2g' or '2048m')
    worker_section = compose_text.split("\n  worker:", 1)[1].split("\n  web:", 1)[0]
    match = re.search(r"mem_limit:\s*(\d+)([gmGM])", worker_section)
    assert match is not None, "worker.mem_limit missing from docker-compose.yml"
    val = int(match.group(1))
    unit = match.group(2).lower()
    worker_mem_limit_mib = val * 1024 if unit == "g" else val

    # Z-06: Parse default WORKER_IO_CONCURRENCY from docker-compose.yml and verify explicit term
    io_match = re.search(
        r"WORKER_IO_CONCURRENCY:\s*\$\{WORKER_IO_CONCURRENCY:-(\d+)\}", worker_section
    )
    assert io_match is not None, "WORKER_IO_CONCURRENCY default missing from docker-compose.yml"
    compose_io_concurrency = int(io_match.group(1))
    max_pdf_mb_setting = 50

    total_ceiling_mib = compute_worst_case_container_memory_mib(
        io_concurrency=compose_io_concurrency,
        max_pdf_mb=max_pdf_mb_setting,
    )
    assert total_ceiling_mib == (
        184
        + compose_io_concurrency * max_pdf_mb_setting
        + MAX_CONCURRENT_HTML_SUBPROCESSES * HTML_RLIMIT_AS_MIB
        + MAX_CONCURRENT_PDF_SUBPROCESSES * PDF_RLIMIT_AS_MIB
    )
    assert total_ceiling_mib == (
        WORKER_OVERHEAD_MIB
        + MAX_CONCURRENT_HTML_SUBPROCESSES * HTML_RLIMIT_AS_MIB
        + MAX_CONCURRENT_PDF_SUBPROCESSES * PDF_RLIMIT_AS_MIB
    )
    assert total_ceiling_mib <= worker_mem_limit_mib - 128, (
        f"Worst-case ceiling {total_ceiling_mib} MiB leaves < 128 MiB headroom "
        f"under docker-compose worker mem_limit {worker_mem_limit_mib} MiB"
    )
    # Verify formula flags higher WORKER_IO_CONCURRENCY exceeding the 2 GiB budget
    assert (
        compute_worst_case_container_memory_mib(io_concurrency=8, max_pdf_mb=max_pdf_mb_setting)
        > worker_mem_limit_mib - 128
    )


@pytest.mark.boundary
async def test_z05_pdf_subprocess_signal_and_nonzero_exit_mapping() -> None:
    """Z-05 / F-01: Signal/OOM/non-zero/bad-JSON PDF child exits map cleanly in client.py."""
    runner = "tests.boundary._extractor_test_runners"

    res_sigkill = await extract_pdf_isolated(pdf_bytes=b"sigkill", runner_module=runner)
    assert res_sigkill.ok is False and res_sigkill.status == "failed"
    assert res_sigkill.error == "PDF exceeded memory limit"

    res_sigsegv = await extract_pdf_isolated(pdf_bytes=b"sigsegv", runner_module=runner)
    assert res_sigsegv.ok is False and res_sigsegv.status == "failed"
    assert res_sigsegv.error == "PDF exceeded memory limit"

    res_137 = await extract_pdf_isolated(pdf_bytes=b"crash", runner_module=runner)
    assert res_137.ok is False and res_137.status == "failed"
    assert res_137.error == "PDF exceeded memory limit"

    res_42 = await extract_pdf_isolated(pdf_bytes=b"exit-42", runner_module=runner)
    assert res_42.ok is False and res_42.status == "failed"
    assert res_42.error == "PDF extractor subprocess exited with code 42"

    res_bad_json = await extract_pdf_isolated(pdf_bytes=b"bad-json", runner_module=runner)
    assert res_bad_json.ok is False and res_bad_json.status == "failed"
    assert res_bad_json.error is not None and "Invalid JSON" in res_bad_json.error


@pytest.mark.boundary
async def test_1f_t04_sandboxed_pdf_clean_encrypted_scanned_pages_corrupt() -> None:
    """1f-T04(a)-(f): Paper + Refs strip, encrypted/perms-only, scanned, >50p, >500p, corrupt."""
    # (a) Clean multi-page paper with trailing References section
    intro = "Abstract: We present a novel sparse attention mechanism for long-context models. " * 20
    body = "Methodology and empirical benchmarks show 2.4x speedup with zero perplexity loss. " * 30
    conclusion = "Conclusion: Sparse block routing reduces memory bandwidth by 61 percent. " * 15
    refs = "\n\nReferences\n" + "\n".join(
        f"[{i}] Author et al., 2025, Citation entry {i}." for i in range(1, 60)
    )
    clean_pdf = _make_pdf([intro, body, conclusion + refs], title="Sparse Block Routing")

    res_clean = await extract_pdf_isolated(pdf_bytes=clean_pdf, max_excerpt_chars=1200)
    assert res_clean.ok is True
    assert res_clean.status == "ok"
    assert res_clean.title == "Sparse Block Routing"
    assert res_clean.page_count == 3
    assert res_clean.excerpt is not None
    assert "novel sparse attention" in res_clean.excerpt
    assert "61 percent" in res_clean.excerpt
    assert "Citation entry 45" not in res_clean.excerpt  # References stripped

    # (b1) User-password encrypted PDF -> skipped_guardrail
    enc_pdf = _make_pdf(["Secret paper content " * 20], user_pw="topsecret")
    res_enc = await extract_pdf_isolated(pdf_bytes=enc_pdf)
    assert res_enc.ok is False
    assert res_enc.status == "skipped_guardrail"
    assert res_enc.error is not None and "encrypted" in res_enc.error.lower()

    # (b2) Permissions-only PDF (empty user password) -> ok!
    perm_pdf = _make_pdf(
        ["Openly readable permissions-only paper content. " * 15], user_pw="", owner_pw="admin"
    )
    res_perm = await extract_pdf_isolated(pdf_bytes=perm_pdf)
    assert res_perm.ok is True
    assert res_perm.status == "ok"
    assert res_perm.excerpt is not None and "permissions-only" in res_perm.excerpt

    # (c) Image-only / blank PDF -> skipped_guardrail
    blank_pdf = _make_pdf(["", "   "])
    res_blank = await extract_pdf_isolated(pdf_bytes=blank_pdf)
    assert res_blank.ok is False
    assert res_blank.status == "skipped_guardrail"
    assert res_blank.error is not None and "scanned" in res_blank.error.lower()

    # (d) > 500 page PDF bomb -> skipped_guardrail
    bomb_pages = [
        f"Page {i} text content for ceiling check." for i in range(HARD_MAX_PDF_PAGES + 1)
    ]
    too_many_pdf = _make_pdf(bomb_pages)
    res_501 = await extract_pdf_isolated(pdf_bytes=too_many_pdf)
    assert res_501.ok is False
    assert res_501.status == "skipped_guardrail"
    assert res_501.page_count == HARD_MAX_PDF_PAGES + 1

    # (e) > research_max_pdf_pages (Q-2 Option A: bounded head-80% + tail-20%, truncated=True)
    pages_15 = [
        f"Unique marker page_{i:02d} " + ("substantive research content " * 10) for i in range(15)
    ]
    mid_pdf = _make_pdf(pages_15, title="Long Thesis")
    res_trunc = await extract_pdf_isolated(pdf_bytes=mid_pdf, max_pages=10)
    assert res_trunc.ok is True
    assert res_trunc.status == "ok"
    assert res_trunc.page_count == 15
    assert res_trunc.pages_extracted == 10
    assert res_trunc.truncated is True
    assert res_trunc.excerpt is not None
    assert "page_00" in res_trunc.excerpt  # head included
    assert "page_14" in res_trunc.excerpt  # tail included
    assert "page_10" not in res_trunc.excerpt  # middle skipped by head-8 + tail-2

    # (f1) Missing %PDF- header -> skipped_guardrail
    res_hdr = await extract_pdf_isolated(pdf_bytes=b"<html>not a pdf</html>")
    assert res_hdr.ok is False
    assert res_hdr.status == "skipped_guardrail"

    # (f2) Corrupt bytes after %PDF- -> failed
    res_corrupt = await extract_pdf_isolated(pdf_bytes=b"%PDF-1.4\n\x00corrupt-garbage")
    assert res_corrupt.ok is False
    assert res_corrupt.status == "failed"


@pytest.mark.boundary
async def test_1f_t04_flate_text_bomb_bounded_by_rlimit_as() -> None:
    """1f-T04(g) / F-01: Single-page Flate text bomb fails cleanly <= 512 MiB RSS, worker intact."""
    bomb_pdf = _make_flate_text_bomb_pdf(uncompressed_mb=700)
    assert len(bomb_pdf) < 4 * 1024 * 1024  # small compressed payload

    t0 = time.monotonic()
    res = await extract_pdf_isolated(pdf_bytes=bomb_pdf, timeout_seconds=15.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 15.0
    assert res.ok is False
    assert res.status == "failed"
    assert res.error is not None
    assert "memory" in res.error.lower() or "timed out" in res.error.lower()

    # On Linux, ru_maxrss is in KiB; child peak RSS must not exceed PDF_RLIMIT_AS_MIB (512 MiB)
    child_max_rss_mib = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0
    assert child_max_rss_mib <= PDF_RLIMIT_AS_MIB + 16, (
        f"Child peak RSS {child_max_rss_mib:.1f} MiB > PDF_RLIMIT_AS_MIB ({PDF_RLIMIT_AS_MIB})"
    )


@pytest.mark.boundary
async def test_1f_t04_rlimit_fsize_zero_forbids_disk_writes() -> None:
    """1f-T04(i): RLIMIT_FSIZE = 0 prevents subprocess from writing files to disk."""
    with tempfile.TemporaryDirectory() as tmpdir:
        probe_path = Path(tmpdir) / "attempt.txt"
        script = (
            "import json, sys\n"
            "from smartrss.extract.runner import _apply_rlimits\n"
            "_apply_rlimits(cpu_seconds=5, memory_mib=512)\n"
            f"p = {str(probe_path)!r}\n"
            "try:\n"
            "    with open(p, 'wb') as f:\n"
            "        f.write(b'X' * 4096)\n"
            "    out = {'wrote': True}\n"
            "except OSError as exc:\n"
            "    out = {'wrote': False, 'errno': exc.errno}\n"
            "sys.stdout.write(json.dumps(out))\n"
        )
        proc = await asyncio.create_subprocess_exec(
            os.sys.executable if hasattr(os, "sys") else __import__("sys").executable,
            "-c",
            script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await proc.communicate()
        data = json.loads(stdout.decode("utf-8"))
        assert data["wrote"] is False


# ---------------------------------------------------------------------------
# 1f-T05: HTML link harvesting, depth cap, filtering, and serialized 32 KiB cap
# ---------------------------------------------------------------------------


@pytest.mark.boundary
async def test_1f_t05_html_link_harvesting_depth_cap_and_filtering() -> None:
    """1f-T05: Bounded <=30 links, <=32 KiB JSON, 200-deep DOM iteratively, nav/social drop."""
    many_links = "\n".join(
        f'<p>Point {i} referencing <a href="https://blog{i}.example.org/post-{i}">Blog {i}</a>.</p>'
        for i in range(45)
    )
    deep_nesting = (
        "<div>" * 200 + '<a href="https://too-deep.example.org/ignored">Deep</a>' + "</div>" * 200
    )
    html = f"""
    <html>
      <head><title>Research Roundup</title></head>
      <body>
        <nav><a href="https://nav.example.org/home">Nav Home</a></nav>
        <article>
          <h1>Weekly ML Systems Review</h1>
          <p>Read the full paper on <a href="https://arxiv.org/abs/2501.12345">arXiv preprint</a>
          and code at <a href="https://github.com/org/repo">GitHub repository</a>.</p>
          <p>Ignore <a href="javascript:alert(1)">XSS</a>,
          <a href="https://twitter.com/intent/tweet?text=hi">Share</a>,
          <a href="https://cdn.example.org/banner.png">Banner</a>,
          <a href="https://site.example.org/article#top">Self</a>.</p>
          {many_links}
          {deep_nesting}
        </article>
        <footer><a href="https://footer.example.org/privacy">Privacy</a></footer>
      </body>
    </html>
    """
    res = await extract_html_isolated(
        url="https://site.example.org/article",
        html=html,
        base_url="https://site.example.org/article",
        extract_links=True,
    )
    assert res.ok is True
    assert res.title == "Research Roundup"
    assert len(res.links) <= MAX_EXTRACTED_LINKS
    serialized_bytes = len(
        json.dumps(list(res.links), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    assert serialized_bytes <= MAX_EXTRACTED_LINKS_BYTES

    urls = [link["url"] for link in res.links]
    # Tier-A paper & repo prioritized ahead of 45 generic blogs
    assert "https://arxiv.org/abs/2501.12345" in urls[:3]
    assert "https://github.com/org/repo" in urls[:3]
    # Filtered out: nav, footer, javascript:, social share, asset image, self-link, depth > 128
    assert not any("nav.example.org" in u for u in urls)
    assert not any("footer.example.org" in u for u in urls)
    assert not any("javascript:" in u for u in urls)
    assert not any("twitter.com/intent" in u for u in urls)
    assert not any("banner.png" in u for u in urls)
    assert not any("site.example.org/article" in u for u in urls)
    assert not any("too-deep.example.org" in u for u in urls)
