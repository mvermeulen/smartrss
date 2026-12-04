"""SSRF-hardened SafeHttpClient with IP pinning, streaming decompression caps, and rate limiting."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import os
import re
import socket
import ssl
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from smartrss.extract.audio_ops import AudioContainer, sniff_audio_container

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
AsyncResolver = Callable[[str, int], Awaitable[Sequence[IPAddress]]]

REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
PERMANENT_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 308})

DEFAULT_BLOCKED_NETWORKS: tuple[IPNetwork, ...] = (
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT
    ipaddress.ip_network("fc00::/7"),  # IPv6 ULA
    ipaddress.ip_network("198.18.0.0/15"),  # Benchmark net
    ipaddress.ip_network("192.0.2.0/24"),  # TEST-NET-1
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),  # TEST-NET-3
    ipaddress.ip_network("172.17.0.0/16"),  # Default Docker bridge
)
NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")
NAT64_LOCAL_USE_PREFIX = ipaddress.ip_network("64:ff9b:1::/48")

DEFAULT_USER_AGENT = "SmartRSS/0.1 (+https://github.com/smartrss)"
DEFAULT_MAX_CONNECTIONS = 20
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 10
DEFAULT_KEEPALIVE_EXPIRY_SECONDS = 5.0
_FEED_ENTRY_DISALLOWED_CHARS = frozenset('<>"')
_MARKDOWN_PASTE_SCHEME_RE = re.compile(r"(?:\]\(|\)\()https?://", re.IGNORECASE)


def validate_feed_url_syntax(url: str) -> None:
    """Reject common copy-paste artifacts at feed entry time (E-10, E-10-F1).

    Used on POST /feeds, PATCH /feeds/{id}, and OPML import — NOT on SafeHttpClient.fetch(),
    so legitimate fetched URLs, redirects, and query parameters (?url=https://..., ?tags[]=x,
    ?x=1|2) or archive paths (/web/2024/https://...) remain accepted.
    """
    if not url or any(ch.isspace() or ch in _FEED_ENTRY_DISALLOWED_CHARS for ch in url):
        raise SSRFBlockedError("URL contains disallowed whitespace or angle-bracket/quote chars")
    parts = urlsplit(url)
    if "[" in parts.path or "]" in parts.path:
        raise SSRFBlockedError("URL path contains unescaped brackets")
    non_host = (
        f"{parts.path}"
        f"{'?' + parts.query if parts.query else ''}"
        f"{'#' + parts.fragment if parts.fragment else ''}"
    )
    if _MARKDOWN_PASTE_SCHEME_RE.search(non_host):
        raise SSRFBlockedError("URL contains a pasted Markdown link")


class SafeHttpError(Exception):
    """Base error for SafeHttpClient failures."""


class SSRFBlockedError(SafeHttpError):
    """Raised when a URL scheme, port, host, or resolved IP violates SSRFPolicy."""


class SSRFConnectionError(SafeHttpError):
    """Raised when DNS resolution, TCP connect, TLS handshake, or network I/O fails."""


class SafeHttpTimeoutError(SafeHttpError, TimeoutError):
    """Raised when an outbound HTTP connect, read, write, stall, or wall-clock operation times
    out."""


SSRFFetchTimeoutError = SafeHttpTimeoutError


class TooManyRedirectsError(SafeHttpError):
    """Raised when redirect chain exceeds max_redirects."""


class UnsupportedEncodingError(SafeHttpError):
    """Raised when the remote server returns an unsupported or chained Content-Encoding."""


class ResponseTooLargeError(SafeHttpError):
    """Raised when wire payload or decompressed body exceeds max_bytes."""


class UnsupportedMediaTypeError(SafeHttpError):
    """Raised when response Content-Type or magic bytes violate allowed_media_types (1f §4.1)."""

    def __init__(self, message: str, *, media_type: str | None = None) -> None:
        super().__init__(message)
        self.media_type = media_type


PDF_MAGIC_SNIFF_BYTES = 1024
AUDIO_MAGIC_SNIFF_BYTES = 64
AUDIO_STREAM_CHUNK_BYTES = 65_536
FREE_SPACE_RECHECK_BYTES = 16_777_216  # 16 MiB streaming disk-space recheck stride (ID-07)

AUDIO_ALLOWED_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/octet-stream",
        "binary/octet-stream",
    }
)
DEFAULT_PER_HOST_MIN_INTERVALS: dict[str, float] = {
    "arxiv.org": 3.0,
    "export.arxiv.org": 3.0,
}


def parse_media_type(content_type: str | None) -> str:
    """Normalize HTTP Content-Type header to lowercase media type; missing/empty -> octet-stream."""
    if not content_type:
        return "application/octet-stream"
    base = content_type.split(";", 1)[0].strip().lower()
    return base if base else "application/octet-stream"


async def default_dns_resolver(host: str, port: int) -> list[IPAddress]:
    """Resolve A/AAAA records using the event loop's getaddrinfo."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFConnectionError(f"DNS resolution failed for {host!r}: {exc}") from exc

    ips: list[IPAddress] = []
    seen: set[IPAddress] = set()
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        raw_ip = str(sockaddr[0])
        if "%" in raw_ip:
            raw_ip = raw_ip.split("%", 1)[0]
        ip = ipaddress.ip_address(raw_ip)
        if ip not in seen:
            seen.add(ip)
            ips.append(ip)
    return ips


class SSRFPolicy:
    """Fail-closed SSRF validation for URLs and resolved IP addresses."""

    def __init__(
        self,
        *,
        allowed_ports: Sequence[int] = (80, 443),
        extra_blocked_cidrs: Sequence[str] = (),
        resolver: AsyncResolver | None = None,
    ) -> None:
        self.allowed_ports = frozenset(allowed_ports)
        self.extra_blocked_networks: tuple[IPNetwork, ...] = tuple(
            ipaddress.ip_network(cidr, strict=False) for cidr in extra_blocked_cidrs if cidr.strip()
        )
        self.resolver: AsyncResolver = resolver or default_dns_resolver

    def validate_url(self, url: str) -> tuple[str, str, int]:
        """Validate URL syntax, scheme, userinfo, and port. Return (scheme, host, port)."""
        if not url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
            raise SSRFBlockedError("URL contains control characters or is empty")

        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            raise SSRFBlockedError(f"Disallowed URL scheme: {scheme!r}")
        if parts.username is not None or parts.password is not None:
            raise SSRFBlockedError("Embedded URL credentials are forbidden")
        if not parts.hostname:
            raise SSRFBlockedError("URL is missing hostname")

        try:
            port = parts.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise SSRFBlockedError(f"Invalid URL port: {exc}") from exc

        if port not in self.allowed_ports:
            raise SSRFBlockedError(f"Disallowed port {port}")

        return scheme, parts.hostname, port

    def ip_block_reason(self, ip: IPAddress) -> str | None:
        """Return a block reason string if IP is forbidden, else None."""
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                inner_reason = self.ip_block_reason(ip.ipv4_mapped)
                if inner_reason is not None:
                    return f"IPv4-mapped IPv6 ({inner_reason})"
            if ip.sixtofour is not None:
                inner_reason = self.ip_block_reason(ip.sixtofour)
                if inner_reason is not None:
                    return f"6to4 embedded IPv4 ({inner_reason})"
            if ip in NAT64_LOCAL_USE_PREFIX:
                return "NAT64 local-use prefix (64:ff9b:1::/48)"
            if ip in NAT64_WELL_KNOWN_PREFIX:
                # Check configured extra CIDRs against the IPv6 address itself too (I-22)
                for net in self.extra_blocked_networks:
                    if ip.version == net.version and ip in net:
                        return f"configured blocked CIDR {net}"
                embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
                inner_reason = self.ip_block_reason(embedded)
                if inner_reason is not None:
                    return f"NAT64 embedded IPv4 ({inner_reason})"
                return None

        if ip.is_loopback:
            return "loopback address"
        if ip.is_private:
            return "private address"
        if ip.is_link_local:
            return "link-local address"
        if ip.is_multicast:
            return "multicast address"
        if ip.is_reserved:
            return "reserved address"
        if ip.is_unspecified:
            return "unspecified address"

        for net in DEFAULT_BLOCKED_NETWORKS:
            if ip.version == net.version and ip in net:
                return f"blocked CIDR {net}"
        for net in self.extra_blocked_networks:
            if ip.version == net.version and ip in net:
                return f"configured blocked CIDR {net}"

        return None

    def validate_url_and_literal_ip(self, url: str) -> tuple[str, str, int]:
        """Validate URL syntax, scheme, port, and block literal private/reserved IPs without DNS.

        Used during bulk OPML import (I-10) so serial DNS never stalls an HTTP transaction;
        full DNS resolution + IP pinning runs on every fetch in SafeHttpClient.
        """
        scheme, host, port = self.validate_url(url)
        raw_host = host.strip("[]")
        try:
            literal_ip = ipaddress.ip_address(raw_host)
        except ValueError:
            pass
        else:
            reason = self.ip_block_reason(literal_ip)
            if reason is not None:
                raise SSRFBlockedError(f"Blocked literal IP {literal_ip}: {reason}")
        return scheme, host, port

    async def resolve_and_validate(self, host: str, port: int) -> list[IPAddress]:
        """Resolve host and fail-closed if ANY resolved IP is blocked."""
        if port not in self.allowed_ports:
            raise SSRFBlockedError(f"Disallowed port {port}")

        # Handle literal IP addresses without invoking DNS
        raw_host = host.strip("[]")
        try:
            literal_ip = ipaddress.ip_address(raw_host)
        except ValueError:
            ips = list(await self.resolver(host, port))
        else:
            ips = [literal_ip]

        if not ips:
            raise SSRFConnectionError(f"No IP addresses resolved for {host!r}")

        for ip in ips:
            reason = self.ip_block_reason(ip)
            if reason is not None:
                raise SSRFBlockedError(f"Blocked IP {ip} for host {host!r}: {reason}")

        return ips


@contextlib.contextmanager
def _map_httpcore_exceptions() -> Iterator[None]:
    """Translate raw httpcore exceptions into the SafeHttpError hierarchy (E-01)."""
    try:
        yield
    except SafeHttpError:
        raise
    except httpcore.TimeoutException as exc:
        raise SafeHttpTimeoutError(f"{type(exc).__name__}: {exc}") from exc
    except (httpcore.NetworkError, httpcore.ProxyError) as exc:
        raise SSRFConnectionError(f"{type(exc).__name__}: {exc}") from exc
    except (httpcore.ProtocolError, httpcore.UnsupportedProtocol) as exc:
        raise SafeHttpError(f"{type(exc).__name__}: {exc}") from exc


class SafeNetworkBackend(httpcore.AsyncNetworkBackend):
    """httpcore AsyncNetworkBackend that validates DNS and pins the literal IP at connect_tcp()."""

    def __init__(
        self,
        policy: SSRFPolicy,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self.policy = policy
        self.inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore AsyncNetworkBackend signature
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        ips = await self.policy.resolve_and_validate(host, port)
        last_exc: Exception | None = None
        for ip in ips:
            try:
                return await self.inner.connect_tcp(
                    str(ip),
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (OSError, httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
                continue
        detail = f" ({type(last_exc).__name__}: {last_exc})" if last_exc is not None else ""
        raise SSRFConnectionError(
            f"Unable to connect to any validated IP for {host!r}:{port}{detail}"
        ) from last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore AsyncNetworkBackend signature
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise SSRFBlockedError("Unix domain sockets are forbidden")

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


class _PinnedStream(httpx.AsyncByteStream):
    def __init__(self, core_response: httpcore.Response) -> None:
        self._core_response = core_response

    async def __aiter__(self) -> AsyncIterator[bytes]:
        with _map_httpcore_exceptions():
            async for chunk in self._core_response.aiter_stream():
                yield chunk

    async def aclose(self) -> None:
        with _map_httpcore_exceptions():
            await self._core_response.aclose()


def _is_retryable_stale_connection_error(exc: BaseException) -> bool:
    """Return True if exc is a pre-response ReadError/WriteError/RemoteProtocolError (Y-06)."""
    if isinstance(exc, (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)):
        return True
    return isinstance(exc, SafeHttpError) and isinstance(
        exc.__cause__,
        (httpcore.ReadError, httpcore.WriteError, httpcore.RemoteProtocolError),
    )


class SafeTransport(httpx.AsyncBaseTransport):
    """httpx AsyncBaseTransport backed by httpcore.AsyncConnectionPool + SafeNetworkBackend."""

    def __init__(
        self,
        policy: SSRFPolicy,
        *,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
        ssl_context: ssl.SSLContext | None = None,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        max_keepalive_connections: int = DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
        keepalive_expiry: float = DEFAULT_KEEPALIVE_EXPIRY_SECONDS,
    ) -> None:
        self.backend = SafeNetworkBackend(policy=policy, inner=network_backend)
        self.keepalive_expiry = keepalive_expiry
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context or ssl.create_default_context(),
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=keepalive_expiry,
            network_backend=self.backend,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        core_req = httpcore.Request(
            method=request.method.encode("ascii"),
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            extensions=request.extensions,
        )
        with _map_httpcore_exceptions():
            core_resp = await self._pool.handle_async_request(core_req)
        return httpx.Response(
            status_code=core_resp.status,
            headers=core_resp.headers,
            stream=_PinnedStream(core_resp),
            extensions=core_resp.extensions,
            request=request,
        )

    async def aclose(self) -> None:
        with _map_httpcore_exceptions():
            await self._pool.aclose()


@dataclass(frozen=True, slots=True)
class FetchResult:
    status_code: int
    final_url: str
    permanent_redirect_url: str | None
    headers: dict[str, str]
    body_bytes: bytes
    content_type: str | None


@dataclass(frozen=True, slots=True)
class StreamFileFetchResult:
    status_code: int
    final_url: str
    permanent_redirect_url: str | None
    headers: dict[str, str]
    content_type: str | None
    bytes_written: int
    sha256: str
    sniffed_container: AudioContainer


def _is_allowed_audio_media_type(
    media_type: str | None,
    allowed_exact: frozenset[str],
) -> bool:
    if not media_type:
        return False
    return media_type.startswith("audio/") or media_type in allowed_exact


def _normalize_content_encoding(raw_header: str | None) -> str:
    if not raw_header or not raw_header.strip():
        return "identity"
    parts = [part.strip().lower() for part in raw_header.split(",") if part.strip()]
    if len(parts) != 1:
        raise UnsupportedEncodingError(f"Chained Content-Encoding is unsupported: {raw_header!r}")
    enc = parts[0]
    if enc in ("identity", "gzip", "x-gzip", "deflate"):
        return enc
    raise UnsupportedEncodingError(f"Unsupported Content-Encoding: {enc!r}")


def _check_pdf_magic_prefix(chunks: list[bytes], *, total_bytes: int, eof: bool) -> bool:
    """Return True once verified, False if still buffering (< 1024 bytes), or raise if invalid."""
    if not eof and total_bytes < PDF_MAGIC_SNIFF_BYTES:
        return False
    prefix = b"".join(chunks)[:PDF_MAGIC_SNIFF_BYTES]
    if b"%PDF-" not in prefix:
        raise UnsupportedMediaTypeError(
            "Octet-stream payload does not contain %PDF- header within first 1024 bytes",
            media_type="application/octet-stream",
        )
    return True


def _format_transfer_progress(received_bytes: int, total_bytes: int | None) -> str:
    """Format human-readable transfer progress for timeout errors (TR-06)."""

    def _fmt(n: int) -> str:
        if n >= 1024 * 1024:
            return f"{n / (1024 * 1024):.1f} MB"
        if n >= 1024:
            return f"{n / 1024:.1f} KB"
        return f"{n} B"

    if total_bytes is not None and total_bytes > 0:
        if total_bytes >= 1024 * 1024:
            recv_mb = received_bytes / (1024 * 1024)
            tot_mb = total_bytes / (1024 * 1024)
            return f"{recv_mb:.1f} of {tot_mb:.1f} MB received"
        return f"{_fmt(received_bytes)} of {_fmt(total_bytes)} received"
    return f"{_fmt(received_bytes)} received"


async def _iter_raw_with_stall_timeout(
    response: httpx.Response,
    *,
    stall_timeout: float | None,
    wall_timeout: float | None = None,
    progress_state: dict[str, int | None],
    started_at: float,
    clock: Callable[[], float],
) -> AsyncIterator[bytes]:
    """Iterate response raw chunks resetting idle stall timer on every chunk (TR-06)."""
    if response.is_stream_consumed:
        data = response.content
        if data:
            progress_state["received"] = int(progress_state.get("received") or 0) + len(data)
            yield data
        return
    aiter = response.aiter_raw().__aiter__()
    while True:
        if wall_timeout is not None and (clock() - started_at) > wall_timeout:
            prog = _format_transfer_progress(
                int(progress_state.get("received") or 0),
                progress_state.get("content_length"),
            )
            raise SafeHttpTimeoutError(
                f"Download exceeded {wall_timeout:.0f} s wall-clock limit ({prog})"
            )
        try:
            if stall_timeout is not None:
                async with asyncio.timeout(stall_timeout):
                    chunk = await aiter.__anext__()
            else:
                chunk = await aiter.__anext__()
        except StopAsyncIteration:
            return
        except (TimeoutError, httpx.ReadTimeout, SafeHttpTimeoutError) as exc:
            elapsed = max(0.0, clock() - started_at)
            stall_display = stall_timeout if stall_timeout is not None else elapsed
            prog = _format_transfer_progress(
                int(progress_state.get("received") or 0),
                progress_state.get("content_length"),
            )
            cause = (
                exc.__cause__
                if (isinstance(exc, SafeHttpTimeoutError) and exc.__cause__ is not None)
                else exc
            )
            raise SafeHttpTimeoutError(
                f"Download stalled after {stall_display:.0f} s with no data ({prog})"
            ) from cause
        if chunk:
            progress_state["received"] = int(progress_state.get("received") or 0) + len(chunk)
        yield chunk


async def _read_bounded_body(
    response: httpx.Response,
    *,
    encoding: str,
    max_bytes: int,
    require_pdf_magic: bool = False,
    stall_timeout: float | None = None,
    wall_timeout: float | None = None,
    progress_state: dict[str, int | None] | None = None,
    started_at: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bytes:
    state: dict[str, int | None] = (
        progress_state if progress_state is not None else {"received": 0, "content_length": None}
    )
    t0 = started_at if started_at is not None else clock()
    content_length_raw = response.headers.get("content-length")
    if content_length_raw:
        try:
            parsed_cl = int(content_length_raw.strip())
            state["content_length"] = parsed_cl
            if parsed_cl > max_bytes:
                raise ResponseTooLargeError(
                    f"Content-Length {content_length_raw} exceeds limit {max_bytes}"
                )
        except ValueError:
            pass

    wire_total = 0
    out_chunks: list[bytes] = []
    magic_verified = not require_pdf_magic
    chunk_stream = _iter_raw_with_stall_timeout(
        response,
        stall_timeout=stall_timeout,
        wall_timeout=wall_timeout,
        progress_state=state,
        started_at=t0,
        clock=clock,
    )

    if encoding == "identity":
        async for chunk in chunk_stream:
            wire_total += len(chunk)
            if wire_total > max_bytes:
                raise ResponseTooLargeError(f"Response exceeded {max_bytes} bytes")
            out_chunks.append(chunk)
            if not magic_verified:
                magic_verified = _check_pdf_magic_prefix(
                    out_chunks, total_bytes=wire_total, eof=False
                )
        if not magic_verified:
            _check_pdf_magic_prefix(out_chunks, total_bytes=wire_total, eof=True)
        return b"".join(out_chunks)

    if encoding in ("gzip", "x-gzip"):
        decompressed_total = 0
        dec = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
        async for chunk in chunk_stream:
            wire_total += len(chunk)
            if wire_total > max_bytes:
                raise ResponseTooLargeError(f"Compressed response exceeded {max_bytes} bytes")

            data = chunk
            while data:
                remaining = max_bytes - decompressed_total
                out = dec.decompress(data, max_length=remaining + 1)
                if len(out) > remaining:
                    raise ResponseTooLargeError(
                        f"Decompressed gzip response exceeded {max_bytes} bytes"
                    )
                if out:
                    out_chunks.append(out)
                    decompressed_total += len(out)
                    if not magic_verified:
                        magic_verified = _check_pdf_magic_prefix(
                            out_chunks, total_bytes=decompressed_total, eof=False
                        )

                if dec.unconsumed_tail:
                    if decompressed_total >= max_bytes:
                        raise ResponseTooLargeError(
                            f"Decompressed gzip response exceeded {max_bytes} bytes"
                        )
                    data = dec.unconsumed_tail
                elif dec.eof:
                    unused = dec.unused_data
                    dec = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
                    data = unused
                else:
                    data = b""

        remaining = max_bytes - decompressed_total
        tail = dec.flush(remaining + 1)
        if len(tail) > remaining:
            raise ResponseTooLargeError(f"Decompressed gzip response exceeded {max_bytes} bytes")
        if tail:
            out_chunks.append(tail)
            decompressed_total += len(tail)
        if not magic_verified:
            _check_pdf_magic_prefix(out_chunks, total_bytes=decompressed_total, eof=True)
        return b"".join(out_chunks)

    # deflate: try zlib-wrapped first, fallback to raw deflate on first-chunk header failure
    decompressed_total = 0
    dec = zlib.decompressobj(wbits=zlib.MAX_WBITS)
    tried_raw_fallback = False
    first_chunk_seen = False

    async for chunk in chunk_stream:
        wire_total += len(chunk)
        if wire_total > max_bytes:
            raise ResponseTooLargeError(f"Compressed response exceeded {max_bytes} bytes")
        if not chunk:
            continue

        data = chunk
        while data:
            remaining = max_bytes - decompressed_total
            try:
                out = dec.decompress(data, max_length=remaining + 1)
            except zlib.error:
                if not first_chunk_seen and not tried_raw_fallback:
                    tried_raw_fallback = True
                    dec = zlib.decompressobj(wbits=-zlib.MAX_WBITS)
                    out = dec.decompress(data, max_length=remaining + 1)
                else:
                    raise
            first_chunk_seen = True
            if len(out) > remaining:
                raise ResponseTooLargeError(
                    f"Decompressed deflate response exceeded {max_bytes} bytes"
                )
            if out:
                out_chunks.append(out)
                decompressed_total += len(out)
                if not magic_verified:
                    magic_verified = _check_pdf_magic_prefix(
                        out_chunks, total_bytes=decompressed_total, eof=False
                    )

            if dec.unconsumed_tail:
                if decompressed_total >= max_bytes:
                    raise ResponseTooLargeError(
                        f"Decompressed deflate response exceeded {max_bytes} bytes"
                    )
                data = dec.unconsumed_tail
            else:
                data = b""

    remaining = max_bytes - decompressed_total
    tail = dec.flush(remaining + 1)
    if len(tail) > remaining:
        raise ResponseTooLargeError(f"Decompressed deflate response exceeded {max_bytes} bytes")
    if tail:
        out_chunks.append(tail)
        decompressed_total += len(tail)
    if not magic_verified:
        _check_pdf_magic_prefix(out_chunks, total_bytes=decompressed_total, eof=True)
    return b"".join(out_chunks)


class SafeHttpClient:
    """Shared SSRF-hardened async HTTP client for all SmartRSS outbound fetches."""

    def __init__(
        self,
        policy: SSRFPolicy | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_redirects: int = 5,
        default_max_bytes: int = 5_000_000,
        default_total_timeout: float = 30.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.policy = policy or SSRFPolicy()
        self.max_redirects = max_redirects
        self.default_max_bytes = default_max_bytes
        self.default_total_timeout = default_total_timeout
        self.user_agent = user_agent
        self._transport = transport or SafeTransport(self.policy)
        self._client = httpx.AsyncClient(
            follow_redirects=False,
            transport=self._transport,
            timeout=httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> SafeHttpClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        total_timeout: float | None = None,
        stall_timeout: float | None = None,
        allowed_media_types: frozenset[str] | None = None,
        max_bytes_by_media_type: Mapping[str, int] | None = None,
        total_timeout_by_media_type: Mapping[str, float] | None = None,
        sniff_pdf_for_octet_stream: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> FetchResult:
        """Fetch a URL with SSRF validation, manual redirect revalidation, and bounded streaming."""
        effective_max_bytes = max_bytes if max_bytes is not None else self.default_max_bytes
        effective_timeout = (
            total_timeout if total_timeout is not None else self.default_total_timeout
        )
        outer_timeout = (
            max([effective_timeout, *total_timeout_by_media_type.values()])
            if total_timeout_by_media_type
            else effective_timeout
        )
        active_wall_timeout = outer_timeout

        req_headers = {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "gzip, deflate",
        }
        if headers:
            for k, v in headers.items():
                if k.lower() != "accept-encoding":
                    req_headers[k] = v

        current_url = url
        redirects_followed = 0
        all_permanent = True
        hop_retried = False
        progress_state: dict[str, int | None] = {"received": 0, "content_length": None}
        started_at = clock()

        req_timeout = (
            httpx.Timeout(
                connect=min(10.0, stall_timeout),
                read=stall_timeout,
                write=15.0,
                pool=10.0,
            )
            if stall_timeout is not None
            else None
        )

        try:
            async with asyncio.timeout(outer_timeout):
                while True:
                    self.policy.validate_url(current_url)

                    stream_kwargs: dict[str, Any] = {"headers": req_headers}
                    if req_timeout is not None:
                        stream_kwargs["timeout"] = req_timeout
                    stream_cm = self._client.stream("GET", current_url, **stream_kwargs)
                    try:
                        response = await stream_cm.__aenter__()
                    except (SafeHttpError, httpx.HTTPError) as exc:
                        if not hop_retried and _is_retryable_stale_connection_error(exc):
                            hop_retried = True
                            continue
                        raise

                    try:
                        status = response.status_code
                        if status in REDIRECT_STATUSES:
                            location = response.headers.get("location")
                            if not location:
                                raise SafeHttpError(
                                    f"Redirect response ({status}) missing Location header"
                                )
                            if redirects_followed >= self.max_redirects:
                                raise TooManyRedirectsError(
                                    f"Exceeded max redirects ({self.max_redirects}) from {url}"
                                )
                            redirects_followed += 1
                            if status not in PERMANENT_REDIRECT_STATUSES:
                                all_permanent = False
                            current_url = urljoin(current_url, location.strip())
                            hop_retried = False
                            continue

                        media_type = parse_media_type(response.headers.get("content-type"))
                        require_pdf_magic = False
                        body_max_bytes = effective_max_bytes
                        if 200 <= status < 300:
                            if (
                                allowed_media_types is not None
                                and media_type not in allowed_media_types
                            ):
                                if (
                                    sniff_pdf_for_octet_stream
                                    and media_type == "application/octet-stream"
                                ):
                                    require_pdf_magic = True
                                else:
                                    raise UnsupportedMediaTypeError(
                                        f"Unsupported Content-Type: {media_type!r}",
                                        media_type=media_type,
                                    )
                            if max_bytes_by_media_type is not None:
                                if media_type in max_bytes_by_media_type:
                                    body_max_bytes = max_bytes_by_media_type[media_type]
                                elif (
                                    require_pdf_magic
                                    and "application/pdf" in max_bytes_by_media_type
                                ):
                                    body_max_bytes = max_bytes_by_media_type["application/pdf"]
                        else:
                            body_max_bytes = min(effective_max_bytes, 1_048_576)

                        # Resolve media-type-specific wall-clock ceiling once headers arrive (L-05)
                        body_wall_timeout = effective_timeout
                        if total_timeout_by_media_type is not None and 200 <= status < 300:
                            if media_type in total_timeout_by_media_type:
                                body_wall_timeout = total_timeout_by_media_type[media_type]
                            elif (
                                require_pdf_magic
                                and "application/pdf" in total_timeout_by_media_type
                            ):
                                body_wall_timeout = total_timeout_by_media_type["application/pdf"]
                        active_wall_timeout = body_wall_timeout
                        remaining_body_wall = max(
                            0.0, body_wall_timeout - max(0.0, clock() - started_at)
                        )

                        encoding = _normalize_content_encoding(
                            response.headers.get("content-encoding")
                        )
                        async with asyncio.timeout(remaining_body_wall):
                            body_bytes = await _read_bounded_body(
                                response,
                                encoding=encoding,
                                max_bytes=body_max_bytes,
                                require_pdf_magic=require_pdf_magic,
                                stall_timeout=stall_timeout,
                                wall_timeout=body_wall_timeout,
                                progress_state=progress_state,
                                started_at=started_at,
                                clock=clock,
                            )
                        norm_headers = {k.lower(): v for k, v in response.headers.items()}
                        permanent_url = (
                            current_url if (redirects_followed > 0 and all_permanent) else None
                        )
                        return FetchResult(
                            status_code=status,
                            final_url=current_url,
                            permanent_redirect_url=permanent_url,
                            headers=norm_headers,
                            body_bytes=body_bytes,
                            content_type=norm_headers.get("content-type"),
                        )
                    finally:
                        await stream_cm.__aexit__(None, None, None)
        except SafeHttpTimeoutError:
            raise
        except TimeoutError as exc:
            prog = _format_transfer_progress(
                int(progress_state.get("received") or 0),
                progress_state.get("content_length"),
            )
            raise SafeHttpTimeoutError(
                f"Download exceeded {active_wall_timeout:.0f} s wall-clock limit ({prog})"
            ) from exc

    async def fetch_to_file(
        self,
        url: str,
        dest_path: str | Path,
        *,
        headers: Mapping[str, str] | None = None,
        max_bytes: int,
        total_timeout: float = 600.0,
        stall_timeout: float = 30.0,
        allowed_media_types: frozenset[str] = AUDIO_ALLOWED_MEDIA_TYPES,
        sniff_audio_magic: bool = True,
        free_space_check_fn: Callable[[], None] | None = None,
        on_content_length: Callable[[int], Awaitable[None]] | None = None,
        free_space_recheck_bytes: int = FREE_SPACE_RECHECK_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> StreamFileFetchResult:
        """Stream audio directly to disk with SSRF checks, magic sniffing & zero RAM buffering."""
        target_path = Path(dest_path)
        req_headers = {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "identity",
        }
        if headers:
            for k, v in headers.items():
                if k.lower() != "accept-encoding":
                    req_headers[k] = v

        current_url = url
        redirects_followed = 0
        all_permanent = True
        hop_retried = False
        progress_state: dict[str, int | None] = {"received": 0, "content_length": None}
        started_at = clock()

        req_timeout = httpx.Timeout(
            connect=min(10.0, stall_timeout),
            read=stall_timeout,
            write=15.0,
            pool=10.0,
        )

        file_handle: Any = None
        completed_ok = False
        try:
            async with asyncio.timeout(total_timeout):
                while True:
                    self.policy.validate_url(current_url)
                    stream_cm = self._client.stream(
                        "GET",
                        current_url,
                        headers=req_headers,
                        timeout=req_timeout,
                    )
                    try:
                        response = await stream_cm.__aenter__()
                    except (SafeHttpError, httpx.HTTPError) as exc:
                        if not hop_retried and _is_retryable_stale_connection_error(exc):
                            hop_retried = True
                            continue
                        raise

                    try:
                        status = response.status_code
                        if status in REDIRECT_STATUSES:
                            location = response.headers.get("location")
                            if not location:
                                raise SafeHttpError(
                                    f"Redirect response ({status}) missing Location header"
                                )
                            if redirects_followed >= self.max_redirects:
                                raise TooManyRedirectsError(
                                    f"Exceeded max redirects ({self.max_redirects}) from {url}"
                                )
                            redirects_followed += 1
                            if status not in PERMANENT_REDIRECT_STATUSES:
                                all_permanent = False
                            current_url = urljoin(current_url, location.strip())
                            hop_retried = False
                            continue

                        norm_headers = {k.lower(): v for k, v in response.headers.items()}
                        if not (200 <= status < 300):
                            permanent_url = (
                                current_url if (redirects_followed > 0 and all_permanent) else None
                            )
                            return StreamFileFetchResult(
                                status_code=status,
                                final_url=current_url,
                                permanent_redirect_url=permanent_url,
                                headers=norm_headers,
                                content_type=norm_headers.get("content-type"),
                                bytes_written=0,
                                sha256="",
                                sniffed_container="mp3",
                            )

                        media_type = parse_media_type(norm_headers.get("content-type"))
                        if not _is_allowed_audio_media_type(media_type, allowed_media_types):
                            raise UnsupportedMediaTypeError(
                                f"Unsupported audio Content-Type: {media_type!r}",
                                media_type=media_type,
                            )

                        encoding = _normalize_content_encoding(norm_headers.get("content-encoding"))
                        if encoding != "identity":
                            raise UnsupportedEncodingError(
                                f"Compressed audio Content-Encoding is forbidden: {encoding!r}"
                            )

                        content_length_raw = norm_headers.get("content-length")
                        parsed_cl: int | None = None
                        if content_length_raw:
                            try:
                                parsed_cl = int(content_length_raw.strip())
                                progress_state["content_length"] = parsed_cl
                                if parsed_cl > max_bytes:
                                    raise ResponseTooLargeError(
                                        f"Content-Length {parsed_cl} exceeds limit {max_bytes}"
                                    )
                            except ValueError:
                                parsed_cl = None

                        if (
                            on_content_length is not None
                            and parsed_cl is not None
                            and parsed_cl > 0
                        ):
                            await on_content_length(parsed_cl)

                        hasher = hashlib.sha256()
                        bytes_written = 0
                        next_space_check_at = max(1, int(free_space_recheck_bytes))
                        head_buf = bytearray()
                        sniffed_container: AudioContainer | None = None

                        def _open_temp_file() -> Any:
                            target_path.parent.mkdir(parents=True, exist_ok=True)
                            fd = os.open(
                                str(target_path),
                                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                                0o600,
                            )
                            return os.fdopen(fd, "wb")

                        def _write_chunk(fh: Any, data: bytes) -> None:
                            fh.write(data)

                        chunk_stream = _iter_raw_with_stall_timeout(
                            response,
                            stall_timeout=stall_timeout,
                            wall_timeout=total_timeout,
                            progress_state=progress_state,
                            started_at=started_at,
                            clock=clock,
                        )

                        async for chunk in chunk_stream:
                            if not chunk:
                                continue
                            bytes_written += len(chunk)
                            if bytes_written > max_bytes:
                                raise ResponseTooLargeError(
                                    f"Audio download exceeded {max_bytes} bytes"
                                )
                            hasher.update(chunk)

                            if sniffed_container is None:
                                head_buf.extend(chunk)
                                if len(head_buf) < AUDIO_MAGIC_SNIFF_BYTES:
                                    continue
                                if sniff_audio_magic:
                                    detected = sniff_audio_container(
                                        bytes(head_buf[:AUDIO_MAGIC_SNIFF_BYTES])
                                    )
                                    if detected is None:
                                        raise UnsupportedMediaTypeError(
                                            "Audio payload failed magic-byte verification "
                                            "(expected MP3, MP4/M4A, or Ogg)",
                                            media_type=media_type,
                                        )
                                    sniffed_container = detected
                                else:
                                    sniffed_container = "mp3"
                                file_handle = await asyncio.to_thread(_open_temp_file)
                                await asyncio.to_thread(_write_chunk, file_handle, bytes(head_buf))
                                head_buf.clear()
                            else:
                                assert file_handle is not None
                                await asyncio.to_thread(_write_chunk, file_handle, chunk)

                            if (
                                free_space_check_fn is not None
                                and bytes_written >= next_space_check_at
                            ):
                                free_space_check_fn()
                                next_space_check_at = bytes_written + max(
                                    1, int(free_space_recheck_bytes)
                                )

                        if sniffed_container is None:
                            if not head_buf:
                                raise UnsupportedMediaTypeError(
                                    "Empty audio response body", media_type=media_type
                                )
                            if sniff_audio_magic:
                                detected = sniff_audio_container(bytes(head_buf))
                                if detected is None:
                                    raise UnsupportedMediaTypeError(
                                        "Audio payload failed magic-byte verification "
                                        "(expected MP3, MP4/M4A, or Ogg)",
                                        media_type=media_type,
                                    )
                                sniffed_container = detected
                            else:
                                sniffed_container = "mp3"
                            file_handle = await asyncio.to_thread(_open_temp_file)
                            await asyncio.to_thread(_write_chunk, file_handle, bytes(head_buf))
                            head_buf.clear()

                        if file_handle is not None:
                            fh_to_close = file_handle
                            file_handle = None
                            await asyncio.to_thread(fh_to_close.flush)
                            await asyncio.to_thread(fh_to_close.close)

                        completed_ok = True
                        permanent_url = (
                            current_url if (redirects_followed > 0 and all_permanent) else None
                        )
                        return StreamFileFetchResult(
                            status_code=status,
                            final_url=current_url,
                            permanent_redirect_url=permanent_url,
                            headers=norm_headers,
                            content_type=norm_headers.get("content-type"),
                            bytes_written=bytes_written,
                            sha256=hasher.hexdigest(),
                            sniffed_container=sniffed_container,
                        )
                    finally:
                        await stream_cm.__aexit__(None, None, None)
        except SafeHttpTimeoutError:
            raise
        except TimeoutError as exc:
            prog = _format_transfer_progress(
                int(progress_state.get("received") or 0),
                progress_state.get("content_length"),
            )
            raise SafeHttpTimeoutError(
                f"Download exceeded {total_timeout:.0f} s wall-clock limit ({prog})"
            ) from exc
        finally:
            if file_handle is not None:
                with contextlib.suppress(OSError):
                    file_handle.close()
            if not completed_ok:
                await asyncio.to_thread(_unlink_quietly, target_path)


def _unlink_quietly(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


class DomainRateLimiter:
    """Per-domain politeness limiter: concurrency=1 and min_interval_seconds between requests."""

    def __init__(
        self,
        *,
        min_interval_seconds: float = 1.5,
        per_host_min_intervals: Mapping[str, float] | None = None,
        clock: Callable[[], float] | None = None,
        max_idle_seconds: float = 600.0,
        prune_threshold: int = 256,
    ) -> None:
        self._min_interval = min_interval_seconds
        merged_overrides = dict(DEFAULT_PER_HOST_MIN_INTERVALS)
        if per_host_min_intervals is not None:
            for host_key, interval_val in per_host_min_intervals.items():
                merged_overrides[host_key.strip().lower()] = float(interval_val)
        self._per_host_min_intervals = merged_overrides
        self._clock = clock or time.monotonic
        self._max_idle_seconds = max_idle_seconds
        self._prune_threshold = prune_threshold
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_request: dict[str, float] = {}

    def min_interval_for(self, host: str) -> float:
        """Return effective minimum interval in seconds for the normalized host (F-13)."""
        return self._per_host_min_intervals.get(host.strip().lower(), self._min_interval)

    def prune_idle(self) -> int:
        """Evict unlocked idle domain entries older than max_idle_seconds (I-23)."""
        cutoff = self._clock() - self._max_idle_seconds
        stale = [
            host
            for host, last_ts in list(self._last_request.items())
            if last_ts < cutoff and not self._locks.get(host, asyncio.Lock()).locked()
        ]
        for host in stale:
            self._last_request.pop(host, None)
            self._locks.pop(host, None)
        return len(stale)

    def _get_lock(self, host: str) -> asyncio.Lock:
        if len(self._locks) >= self._prune_threshold:
            self.prune_idle()
        lock = self._locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[host] = lock
        return lock

    async def acquire_slot(self, host: str | None) -> _DomainSlot:
        """Return an async context manager holding the domain slot."""
        normalized = (host or "_unknown").strip().lower()
        return _DomainSlot(self, normalized)


class _DomainSlot:
    def __init__(self, limiter: DomainRateLimiter, host: str) -> None:
        self._limiter = limiter
        self._host = host
        self._lock = limiter._get_lock(host)

    async def __aenter__(self) -> None:
        await self._lock.acquire()
        try:
            last = self._limiter._last_request.get(self._host)
            if last is not None:
                elapsed = self._limiter._clock() - last
                wait = self._limiter.min_interval_for(self._host) - elapsed
                if wait > 0:
                    await asyncio.sleep(wait)
        except BaseException:
            self._lock.release()
            raise

    async def __aexit__(self, *_exc: object) -> None:
        self._limiter._last_request[self._host] = self._limiter._clock()
        self._lock.release()
