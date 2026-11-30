"""LAN hardening ASGI middlewares: Host allow-list and JSON-only mutation guard."""

from __future__ import annotations

import json
from collections.abc import Iterable

from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from smartrss.db.schema_version import SchemaVersionChecker

MUTATION_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})


async def _send_json_error(
    send: Send,
    status: int,
    detail: str,
    *,
    extra_body: dict[str, object] | None = None,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    payload: dict[str, object] = {"detail": detail}
    if extra_body:
        payload.update(extra_body)
    body = json.dumps(payload).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": headers,
        }
    )
    await send({"type": "http.response.body", "body": body})


def _get_header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if key.lower() == name:
            return bytes(value).decode("latin-1")
    return None


class NoStoreResponseHeaderMiddleware:
    """Ensure API responses carry Cache-Control: no-store so clients can drop request-side
    cache: 'no-store' and let browsers reuse CORS preflight cache (E-07)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def _send_with_no_store(message: Message) -> None:
            if message.get("type") == "http.response.start":
                raw_headers: list[tuple[bytes, bytes]] = list(message.get("headers", []))
                has_cc = any(k.lower() == b"cache-control" for k, _ in raw_headers)
                if not has_cc:
                    raw_headers.append((b"cache-control", b"no-store"))
                    message = {**message, "headers": raw_headers}
            await send(message)

        await self.app(scope, receive, _send_with_no_store)


class HostAllowListMiddleware:
    """Rejects requests whose Host header is not in the strict allow-list (DNS rebinding defense).

    Exempts GET /api/v1/health so internal Docker Compose healthchecks work without
    adding container hostnames to ALLOWED_HOSTS.
    """

    def __init__(self, app: ASGIApp, *, allowed_hosts: Iterable[str]) -> None:
        self.app = app
        self.allowed_hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        path = scope.get("path", "")
        if method == "GET" and path == "/api/v1/health":
            await self.app(scope, receive, send)
            return

        host = _get_header(scope, b"host")
        if not host or host.strip().lower() not in self.allowed_hosts:
            await _send_json_error(send, 400, "Invalid Host header")
            return

        await self.app(scope, receive, send)


class JsonMutationGuardMiddleware:
    """Requires application/json on POST/PUT/PATCH/DELETE requests with a body or Content-Type.

    Blocks cross-origin form posts (application/x-www-form-urlencoded, multipart/form-data,
    text/plain) with 415 Unsupported Media Type.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        if method not in MUTATION_METHODS:
            await self.app(scope, receive, send)
            return

        content_type = _get_header(scope, b"content-type")
        content_length_raw = _get_header(scope, b"content-length")
        transfer_encoding = _get_header(scope, b"transfer-encoding")

        has_body = False
        if transfer_encoding and transfer_encoding.strip():
            has_body = True
        elif content_length_raw is not None:
            try:
                has_body = int(content_length_raw.strip()) > 0
            except ValueError:
                has_body = True

        if content_type is not None and content_type.strip():
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                await _send_json_error(
                    send,
                    415,
                    "Unsupported Media Type: mutation requests must use application/json",
                )
                return
        elif has_body:
            await _send_json_error(
                send,
                415,
                "Unsupported Media Type: Content-Type application/json is required",
            )
            return

        await self.app(scope, receive, send)


class SchemaVersionGuardMiddleware:
    """Reject DB-backed API routes with 503 Retry-After when alembic_version is behind head (Y-09).

    Exempts GET/HEAD /api/v1/health so operators and Docker healthchecks see `schema: "behind"`.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        engine: AsyncEngine,
        checker: SchemaVersionChecker,
    ) -> None:
        self.app = app
        self.engine = engine
        self.checker = checker

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        path = scope.get("path", "")
        if not path.startswith("/api/v1/") or (
            method in ("GET", "HEAD") and path == "/api/v1/health"
        ):
            await self.app(scope, receive, send)
            return

        status_res = await self.checker.check(self.engine)
        if status_res.is_behind:
            await _send_json_error(
                send,
                503,
                "Database schema is behind application version; run smartrss db migrate.",
                extra_body={
                    "schema": "behind",
                    "current_revisions": list(status_res.current_revisions),
                    "expected_revisions": list(status_res.expected_revisions),
                },
                extra_headers=[(b"retry-after", b"5")],
            )
            return

        await self.app(scope, receive, send)
