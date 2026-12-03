"""Parent-side isolated subprocess launcher for HTML & PDF content extraction (1a, 1f §4.2)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

from smartrss.extract.runner import (
    DEFAULT_MAX_PDF_EXCERPT_CHARS,
    DEFAULT_MAX_PDF_PAGES,
    HARD_MAX_PDF_PAGES,
    HTML_RLIMIT_AS_MIB,
    MAX_DIGEST_HTML_BYTES,
    MAX_EXTRACTED_CHARS,
    MAX_EXTRACTED_LINKS,
    MAX_EXTRACTED_LINKS_BYTES,
    MAX_PDF_EXTRACTED_CHARS,
    PDF_RLIMIT_AS_MIB,
)

DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_PDF_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_STDOUT_BYTES = 1_048_576  # 1 MiB
_READ_CHUNK_SIZE = 65_536
_WRITE_CHUNK_SIZE = 65_536

# Authoritative container memory budget constants (1f §2.1, F-01, Z-06):
#   base_overhead (184) + io_concurrency (4) * max_pdf_mb (50) = 384 MiB
#   384 + 2 * 512 (HTML) + 1 * 512 (PDF) = 1,920 MiB <= 2,048 MiB (2g)
WORKER_BASE_OVERHEAD_MIB = 184
DEFAULT_WORKER_IO_CONCURRENCY = 4
MAX_PDF_SETTING_MB = 50
WORKER_OVERHEAD_MIB = WORKER_BASE_OVERHEAD_MIB + DEFAULT_WORKER_IO_CONCURRENCY * MAX_PDF_SETTING_MB
MAX_CONCURRENT_HTML_SUBPROCESSES = 2
MAX_CONCURRENT_PDF_SUBPROCESSES = 1

_HTML_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)
_PDF_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


def _get_html_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _HTML_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_HTML_SUBPROCESSES)
        _HTML_SEMAPHORES[loop] = sem
    return sem


def _get_pdf_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _PDF_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_PDF_SUBPROCESSES)
        _PDF_SEMAPHORES[loop] = sem
    return sem


def compute_worst_case_container_memory_mib(
    *,
    worker_base_overhead_mib: int = WORKER_BASE_OVERHEAD_MIB,
    io_concurrency: int = DEFAULT_WORKER_IO_CONCURRENCY,
    max_pdf_mb: int = MAX_PDF_SETTING_MB,
    worker_overhead_mib: int | None = None,
    max_html_subprocesses: int = MAX_CONCURRENT_HTML_SUBPROCESSES,
    html_rlimit_as_mib: int = HTML_RLIMIT_AS_MIB,
    max_pdf_subprocesses: int = MAX_CONCURRENT_PDF_SUBPROCESSES,
    pdf_rlimit_as_mib: int = PDF_RLIMIT_AS_MIB,
) -> int:
    """Compute worst-case worker container memory ceiling in MiB (1f §2.1, F-01, Z-06)."""
    overhead = (
        worker_overhead_mib
        if worker_overhead_mib is not None
        else worker_base_overhead_mib + io_concurrency * max_pdf_mb
    )
    return (
        overhead
        + max_html_subprocesses * html_rlimit_as_mib
        + max_pdf_subprocesses * pdf_rlimit_as_mib
    )


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    ok: bool
    text: str | None
    error: str | None = None
    title: str | None = None
    links: tuple[dict[str, str], ...] = ()
    sanitized_html: str | None = None
    page_paywall_detected: bool = False


@dataclass(frozen=True, slots=True)
class DiscoveryLinksResult:
    ok: bool
    page_title: str | None = None
    link_alternates: tuple[dict[str, Any], ...] = ()
    anchor_candidates: tuple[dict[str, Any], ...] = ()
    platforms: tuple[str, ...] = ()
    beehiiv_feed_urls: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class PdfExtractionResult:
    ok: bool
    status: str  # "ok" | "skipped_guardrail" | "failed"
    title: str | None = None
    excerpt: str | None = None
    page_count: int | None = None
    pages_extracted: int = 0
    truncated: bool = False
    error: str | None = None


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def _close_subprocess_pipes(proc: asyncio.subprocess.Process) -> None:
    """Close parent pipe transports so proc.wait() never stalls on paused stdout buffers."""
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        for fd in (0, 1, 2):
            pipe = transport.get_pipe_transport(fd)
            if pipe is not None:
                with contextlib.suppress(Exception):
                    pipe.close()


async def _read_bounded_stdout(
    stream: asyncio.StreamReader,
    max_bytes: int,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(_READ_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Extractor stdout exceeded {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def _run_isolated_subprocess(
    *,
    header: dict[str, Any],
    raw_body: bytes,
    timeout_seconds: float,
    max_stdout_bytes: int,
    runner_module: str,
    semaphore: asyncio.Semaphore,
) -> tuple[int, bytes | None, str | None]:
    """Run runner subprocess with binary-framed stdin, bounded stdout, and process-group SIGKILL."""
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    header_bytes = (json.dumps(header, ensure_ascii=False) + "\n").encode("utf-8")

    async with semaphore:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            runner_module,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            env=child_env,
        )

        assert proc.stdin is not None
        assert proc.stdout is not None

        try:
            async with asyncio.timeout(timeout_seconds):

                async def _write_stdin() -> None:
                    assert proc.stdin is not None
                    try:
                        proc.stdin.write(header_bytes)
                        await proc.stdin.drain()
                        for offset in range(0, len(raw_body), _WRITE_CHUNK_SIZE):
                            proc.stdin.write(raw_body[offset : offset + _WRITE_CHUNK_SIZE])
                            await proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        proc.stdin.close()

                write_task = asyncio.create_task(_write_stdin())
                read_task = asyncio.create_task(_read_bounded_stdout(proc.stdout, max_stdout_bytes))
                try:
                    stdout_bytes = await read_task
                    await write_task
                    returncode = await proc.wait()
                except BaseException:
                    write_task.cancel()
                    read_task.cancel()
                    await asyncio.gather(write_task, read_task, return_exceptions=True)
                    raise
        except TimeoutError:
            _kill_process_group(proc.pid)
            _close_subprocess_pipes(proc)
            await proc.wait()
            return -1, None, f"Extractor timed out after {timeout_seconds:.1f}s"
        except ValueError as exc:
            _kill_process_group(proc.pid)
            _close_subprocess_pipes(proc)
            await proc.wait()
            return -1, None, str(exc)
        except BaseException:
            _kill_process_group(proc.pid)
            _close_subprocess_pipes(proc)
            await proc.wait()
            raise

        return returncode, stdout_bytes, None


async def extract_html_isolated(
    *,
    url: str,
    html: str | bytes,
    base_url: str | None = None,
    charset: str | None = None,
    extract_links: bool = False,
    max_links: int = MAX_EXTRACTED_LINKS,
    max_links_bytes: int = MAX_EXTRACTED_LINKS_BYTES,
    preserve_link_order: bool = False,
    keep_digest_html: bool = False,
    max_digest_html_bytes: int = MAX_DIGEST_HTML_BYTES,
    max_chars: int = MAX_EXTRACTED_CHARS,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
    runner_module: str = "smartrss.extract.runner",
) -> ExtractionResult:
    """Run HTML extraction in a fresh spawn subprocess with stripped env and strict caps."""
    raw_body = html if isinstance(html, bytes) else html.encode("utf-8", errors="replace")
    header: dict[str, Any] = {
        "mode": "html",
        "url": url,
        "base_url": base_url or url,
        "charset": charset,
        "extract_links": extract_links,
        "max_links": max_links,
        "max_links_bytes": max_links_bytes,
        "preserve_link_order": preserve_link_order,
        "keep_digest_html": keep_digest_html,
        "max_digest_html_bytes": max_digest_html_bytes,
        "max_chars": max_chars,
        "cpu_limit_seconds": max(1, min(int(timeout_seconds), 15)),
    }
    returncode, stdout_bytes, proc_error = await _run_isolated_subprocess(
        header=header,
        raw_body=raw_body,
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=max_stdout_bytes,
        runner_module=runner_module,
        semaphore=_get_html_semaphore(),
    )
    if proc_error is not None:
        return ExtractionResult(ok=False, text=None, error=proc_error)
    if returncode != 0 or stdout_bytes is None:
        return ExtractionResult(
            ok=False,
            text=None,
            error=f"Extractor subprocess exited with code {returncode}",
        )

    try:
        data = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return ExtractionResult(
            ok=False,
            text=None,
            error=f"Invalid JSON from extractor subprocess: {exc}",
        )

    ok = bool(data.get("ok"))
    text = data.get("text") if isinstance(data.get("text"), str) else None
    title = data.get("title") if isinstance(data.get("title"), str) else None
    error = data.get("error") if isinstance(data.get("error"), str) else None
    sanitized_html = (
        data.get("sanitized_html") if isinstance(data.get("sanitized_html"), str) else None
    )
    page_paywall_detected = bool(data.get("page_paywall_detected", False))
    raw_links = data.get("links")
    links: list[dict[str, str]] = []
    if isinstance(raw_links, list):
        for entry in raw_links:
            if isinstance(entry, dict) and isinstance(entry.get("url"), str):
                links.append(
                    {
                        "url": entry["url"],
                        "anchor_text": str(entry.get("anchor_text") or ""),
                        "context_snippet": str(entry.get("context_snippet") or ""),
                    }
                )
    return ExtractionResult(
        ok=ok,
        text=text,
        error=error,
        title=title,
        links=tuple(links),
        sanitized_html=sanitized_html,
        page_paywall_detected=page_paywall_detected,
    )


async def extract_discovery_links_isolated(
    *,
    url: str,
    html: str | bytes,
    base_url: str | None = None,
    timeout_seconds: float = 15.0,
    max_stdout_bytes: int = 262_144,
    runner_module: str = "smartrss.extract.runner",
) -> DiscoveryLinksResult:
    """Inspect HTML in isolated subprocess to discover RSS/Atom links & platform hints (1h §7)."""
    raw_body = html if isinstance(html, bytes) else html.encode("utf-8", errors="replace")
    header: dict[str, Any] = {
        "mode": "discover_links",
        "url": url,
        "base_url": base_url or url,
        "cpu_limit_seconds": max(1, min(int(timeout_seconds), 15)),
    }
    returncode, stdout_bytes, proc_error = await _run_isolated_subprocess(
        header=header,
        raw_body=raw_body,
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=max_stdout_bytes,
        runner_module=runner_module,
        semaphore=_get_html_semaphore(),
    )
    if proc_error is not None:
        return DiscoveryLinksResult(ok=False, error=proc_error)
    if returncode != 0 or stdout_bytes is None:
        return DiscoveryLinksResult(
            ok=False,
            error=f"Discovery subprocess exited with code {returncode}",
        )
    try:
        data = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return DiscoveryLinksResult(
            ok=False,
            error=f"Invalid JSON from discovery subprocess: {exc}",
        )
    if not isinstance(data, dict):
        return DiscoveryLinksResult(ok=False, error="Unexpected discovery subprocess output")
    return DiscoveryLinksResult(
        ok=bool(data.get("ok")),
        page_title=data.get("page_title") if isinstance(data.get("page_title"), str) else None,
        link_alternates=tuple(
            x for x in (data.get("link_alternates") or []) if isinstance(x, dict)
        ),
        anchor_candidates=tuple(
            x for x in (data.get("anchor_candidates") or []) if isinstance(x, dict)
        ),
        platforms=tuple(str(x) for x in (data.get("platforms") or []) if isinstance(x, str)),
        beehiiv_feed_urls=tuple(
            str(x) for x in (data.get("beehiiv_feed_urls") or []) if isinstance(x, str)
        ),
        error=data.get("error") if isinstance(data.get("error"), str) else None,
    )


async def extract_pdf_isolated(
    *,
    pdf_bytes: bytes,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
    hard_max_pages: int = HARD_MAX_PDF_PAGES,
    max_extracted_chars: int = MAX_PDF_EXTRACTED_CHARS,
    max_excerpt_chars: int = DEFAULT_MAX_PDF_EXCERPT_CHARS,
    timeout_seconds: float = DEFAULT_PDF_TIMEOUT_SECONDS,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
    runner_module: str = "smartrss.extract.runner",
) -> PdfExtractionResult:
    """Run PDF extraction in a fresh spawn subprocess via binary-framed stdin (1f §4.2-4.3)."""
    header: dict[str, Any] = {
        "mode": "pdf",
        "max_pages": max_pages,
        "hard_max_pages": hard_max_pages,
        "max_extracted_chars": max_extracted_chars,
        "max_excerpt_chars": max_excerpt_chars,
        "cpu_limit_seconds": max(1, min(int(timeout_seconds), 30)),
    }
    returncode, stdout_bytes, proc_error = await _run_isolated_subprocess(
        header=header,
        raw_body=pdf_bytes,
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=max_stdout_bytes,
        runner_module=runner_module,
        semaphore=_get_pdf_semaphore(),
    )
    if proc_error is not None:
        return PdfExtractionResult(ok=False, status="failed", error=proc_error)
    if returncode != 0 or stdout_bytes is None:
        # Non-zero / signal exit under RLIMIT_AS (e.g. SIGKILL/SIGSEGV/SIGABRT/SIGXCPU)
        is_oom_or_signal = returncode < 0 or returncode in (134, 137, 139)
        err = (
            "PDF exceeded memory limit"
            if is_oom_or_signal
            else f"PDF extractor subprocess exited with code {returncode}"
        )
        return PdfExtractionResult(ok=False, status="failed", error=err)

    try:
        data = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return PdfExtractionResult(
            ok=False,
            status="failed",
            error=f"Invalid JSON from PDF extractor subprocess: {exc}",
        )

    ok = bool(data.get("ok"))
    raw_status = data.get("status")
    status = (
        raw_status
        if raw_status in ("ok", "skipped_guardrail", "failed")
        else ("ok" if ok else "failed")
    )
    title = data.get("title") if isinstance(data.get("title"), str) else None
    excerpt = data.get("excerpt") if isinstance(data.get("excerpt"), str) else None
    page_count = data.get("page_count") if isinstance(data.get("page_count"), int) else None
    pages_extracted = (
        data.get("pages_extracted") if isinstance(data.get("pages_extracted"), int) else 0
    )
    truncated = bool(data.get("truncated", False))
    error = data.get("error") if isinstance(data.get("error"), str) else None
    return PdfExtractionResult(
        ok=ok and status == "ok",
        status=status,
        title=title,
        excerpt=excerpt,
        page_count=page_count,
        pages_extracted=pages_extracted,
        truncated=truncated,
        error=error,
    )
