"""Unit regression tests for 1a-1e live user-test review findings (Y-01..Y-07)."""

from __future__ import annotations

import ipaddress
from datetime import UTC, datetime
from typing import Any

import httpcore
import httpx
import pytest

from smartrss.domain.clustering import build_embedding_input
from smartrss.domain.url_canon import compute_body_hash, compute_text_hash
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    build_enrichment_prompt,
)
from smartrss.security.safe_http import (
    DEFAULT_KEEPALIVE_EXPIRY_SECONDS,
    SafeHttpClient,
    SafeHttpError,
    SafeTransport,
    SSRFBlockedError,
    SSRFConnectionError,
    SSRFPolicy,
)
from smartrss.worker.stages.cluster_item import _item_excerpt_for_borderline


def test_y05_compute_body_hash_ignores_title_and_normalizes_whitespace() -> None:
    """Y-05: body hash excludes title and collapses whitespace deterministically."""
    body_a = "  AI - UK government rejects\n\t national consultation   on AI datacenters.  "
    body_b = "AI - UK government rejects national consultation on AI datacenters."

    hash_a = compute_body_hash(body_a)
    hash_b = compute_body_hash(body_b)
    assert hash_a is not None
    assert hash_a == hash_b

    # Contrast with compute_text_hash: different titles produce different content_hash,
    # while compute_body_hash stays identical across articles sharing the same sidebar block.
    assert compute_text_hash("BOFH episode 1", body_a) != compute_text_hash(
        "Smartphone shipments stall", body_b
    )
    assert compute_body_hash("") is None
    assert compute_body_hash("   \n\t  ") is None
    assert compute_body_hash(None) is None


def test_y05_build_embedding_input_gates_on_extraction_status() -> None:
    """Y-05: build_embedding_input only uses extracted_text when extraction_status == 'ok'."""
    shared_sidebar = "SIDEBAR_BOILERPLATE_HEADLINE_RAIL " * 10
    rss_summary = "<p>Actual per-article RSS summary about Linux kernel scheduler patches.</p>"

    embed_fallback, _, hash_fallback = build_embedding_input(
        "Kernel scheduler patch",
        shared_sidebar,
        rss_summary,
        "nomic-embed-text:latest",
        extraction_status="fallback_rss",
    )
    assert "SIDEBAR_BOILERPLATE_HEADLINE_RAIL" not in embed_fallback
    assert "Actual per-article RSS summary" in embed_fallback

    embed_failed, _, _ = build_embedding_input(
        "Kernel scheduler patch",
        shared_sidebar,
        rss_summary,
        "nomic-embed-text:latest",
        extraction_status="failed",
    )
    assert "SIDEBAR_BOILERPLATE_HEADLINE_RAIL" not in embed_failed
    assert "Actual per-article RSS summary" in embed_failed

    embed_ok, _, hash_ok = build_embedding_input(
        "Kernel scheduler patch",
        shared_sidebar,
        rss_summary,
        "nomic-embed-text:latest",
        extraction_status="ok",
    )
    assert "SIDEBAR_BOILERPLATE_HEADLINE_RAIL" in embed_ok
    assert hash_ok != hash_fallback


def test_y05_enrichment_prompt_and_borderline_excerpt_gate_on_extraction_status() -> None:
    """Y-05: both enrichment prompt and borderline excerpt ignore non-ok extracted_text."""
    sidebar = "SHARED_SIDEBAR_BOILERPLATE_XYZ " * 10
    rss = "<p>Real BOFH story text from RSS summary.</p>"

    built = build_enrichment_prompt(
        system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
        user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
        feed_title="The Register",
        feed_curation_instructions="",
        interest_profile_markdown="",
        item_title="BOFH: Blame someone else",
        item_author=None,
        item_raw_url="https://www.theregister.com/2026/11/29/bofh/",
        item_published_at=datetime.now(UTC),
        item_extraction_status="fallback_rss",
        item_extracted_text=sidebar,
        item_raw_summary=rss,
    )
    user_msg = built.messages[1]["content"]
    assert "SHARED_SIDEBAR_BOILERPLATE_XYZ" not in user_msg
    assert "Real BOFH story text from RSS summary." in user_msg

    excerpt_fallback = _item_excerpt_for_borderline(sidebar, rss, extraction_status="fallback_rss")
    assert "SHARED_SIDEBAR_BOILERPLATE_XYZ" not in excerpt_fallback
    assert "Real BOFH story text from RSS summary." in excerpt_fallback

    excerpt_ok = _item_excerpt_for_borderline(sidebar, rss, extraction_status="ok")
    assert "SHARED_SIDEBAR_BOILERPLATE_XYZ" in excerpt_ok


class _KeepAliveStubStream(httpcore.AsyncNetworkStream):
    """Minimal HTTP/1.1 AsyncNetworkStream with keep-alive & scripted failures."""

    def __init__(self, responses: list[bytes | Exception]) -> None:
        self._responses = list(responses)
        self._pending = b""
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:  # noqa: ASYNC109
        if not self._pending:
            if not self._responses:
                return b""
            nxt = self._responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            self._pending = nxt
        chunk = self._pending[:max_bytes]
        self._pending = self._pending[max_bytes:]
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:  # noqa: ASYNC109
        return None

    async def aclose(self) -> None:
        self.closed = True


class _CountingNetworkBackend(httpcore.AsyncNetworkBackend):
    """Stub AsyncNetworkBackend counting connect_tcp calls and serving scripted streams."""

    def __init__(self, stream_factory: Any) -> None:
        self._stream_factory = stream_factory
        self.connect_calls: list[tuple[str, int]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        idx = len(self.connect_calls)
        self.connect_calls.append((host, port))
        return self._stream_factory(idx)

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise NotImplementedError

    async def sleep(self, seconds: float) -> None:
        return None


def _http11_ok(body: bytes = b"ok") -> bytes:
    return (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/plain\r\n"
        b"Connection: keep-alive\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        + body
    )


@pytest.mark.asyncio
async def test_y06_safe_transport_keepalive_expiry_closes_idle_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Y-06: SafeTransport sets a finite keepalive_expiry and drops idle connections past it."""
    now = [1000.0]
    monkeypatch.setattr("httpcore._async.http11.time.monotonic", lambda: now[0])

    async def _resolver(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    backend = _CountingNetworkBackend(
        lambda idx: _KeepAliveStubStream(
            [_http11_ok(b"r1"), _http11_ok(b"r2")] if idx == 0 else [_http11_ok(b"r3")]
        )
    )
    policy = SSRFPolicy(resolver=_resolver)
    transport = SafeTransport(policy, network_backend=backend)
    assert transport._pool._keepalive_expiry == DEFAULT_KEEPALIVE_EXPIRY_SECONDS
    assert transport._pool._keepalive_expiry is not None
    assert 0 < transport._pool._keepalive_expiry <= 30.0

    async with SafeHttpClient(policy=policy, transport=transport) as client:
        r1 = await client.fetch("http://example.com/feed.xml")
        assert r1.body_bytes == b"r1"
        assert len(backend.connect_calls) == 1

        # Within keepalive_expiry -> reuses existing connection
        now[0] += 1.0
        r2 = await client.fetch("http://example.com/feed.xml")
        assert r2.body_bytes == b"r2"
        assert len(backend.connect_calls) == 1

        # Past keepalive_expiry -> idle connection evicted, opens a fresh connection
        now[0] += DEFAULT_KEEPALIVE_EXPIRY_SECONDS + 1.0
        r3 = await client.fetch("http://example.com/feed.xml")
        assert r3.body_bytes == b"r3"
        assert len(backend.connect_calls) == 2


@pytest.mark.asyncio
async def test_y06_fetch_retries_once_on_stale_connection_error_with_ssrf_revalidation() -> None:
    """Y-06: Pre-response ReadError/WriteError/RemoteProtocolError retries once on a fresh
    SSRF-validated connection, while repeated failures, mid-body errors, and SSRF blocks raise."""
    resolve_calls: list[str] = []

    async def _resolver(host: str, _port: int) -> list[ipaddress.IPv4Address]:
        resolve_calls.append(host)
        return [ipaddress.IPv4Address("93.184.216.34")]

    # 1. Reused connection raises httpcore.ReadError on 2nd request -> retries once on new TCP conn
    def _stream_factory(idx: int) -> _KeepAliveStubStream:
        if idx == 0:
            return _KeepAliveStubStream([_http11_ok(b"first"), httpcore.ReadError("stale reset")])
        return _KeepAliveStubStream([_http11_ok(b"recovered")])

    backend = _CountingNetworkBackend(_stream_factory)
    policy = SSRFPolicy(resolver=_resolver)
    transport = SafeTransport(policy, network_backend=backend, keepalive_expiry=60.0)

    async with SafeHttpClient(policy=policy, transport=transport) as client:
        r1 = await client.fetch("http://example.com/feed.xml")
        assert r1.body_bytes == b"first"
        assert len(backend.connect_calls) == 1
        assert len(resolve_calls) == 1

        # Second fetch reuses conn 0, gets ReadError pre-response, retries on fresh conn 1
        r2 = await client.fetch("http://example.com/feed.xml")
        assert r2.body_bytes == b"recovered"
        assert len(backend.connect_calls) == 2
        assert len(resolve_calls) == 2

    # 2. Persistent pre-response ReadError fails after at most 1 retry (no infinite loop)
    persistent_backend = _CountingNetworkBackend(
        lambda _idx: _KeepAliveStubStream([httpcore.ReadError("always dead")])
    )
    persistent_transport = SafeTransport(policy, network_backend=persistent_backend)
    async with SafeHttpClient(policy=policy, transport=persistent_transport) as client:
        with pytest.raises(SSRFConnectionError, match="ReadError"):
            await client.fetch("http://example.com/feed.xml")
        assert len(persistent_backend.connect_calls) == 2

    # 3. Direct httpx.RemoteProtocolError retries once; SSRFBlockedError never retries
    attempts = 0

    class _FlakyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.RemoteProtocolError("server closed idle socket")

            class _AsyncBytes(httpx.AsyncByteStream):
                async def __aiter__(self):  # type: ignore[override]
                    yield b"ok-after-httpx-retry"

            return httpx.Response(200, stream=_AsyncBytes(), request=request)

    async with SafeHttpClient(policy=policy, transport=_FlakyTransport()) as client:
        r_ok = await client.fetch("http://example.com/feed.xml")
        assert r_ok.body_bytes == b"ok-after-httpx-retry"
        assert attempts == 2

        with pytest.raises(SSRFBlockedError):
            await client.fetch("file:///etc/passwd")

    # 4. Mid-body ReadError (after response headers arrived) is NOT retried
    mid_body_headers = (
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 20\r\n\r\nhello"
    )
    mid_body_backend = _CountingNetworkBackend(
        lambda _idx: _KeepAliveStubStream([mid_body_headers, httpcore.ReadError("mid-body drop")])
    )
    mid_body_transport = SafeTransport(policy, network_backend=mid_body_backend)
    async with SafeHttpClient(policy=policy, transport=mid_body_transport) as client:
        with pytest.raises(SafeHttpError, match="ReadError"):
            await client.fetch("http://example.com/feed.xml")
        assert len(mid_body_backend.connect_calls) == 1


def test_y01_restore_runbook_commands_work_without_host_env(tmp_path: Any) -> None:
    """Y-01: Production Restore Runbook in README.md and 1a §11.2 runs under `bash -eu`
    with an empty host environment (no POSTGRES_USER / POSTGRES_DB / DATABASE_URL exported)."""
    import os
    import pathlib
    import re
    import stat
    import subprocess

    repo_root = pathlib.Path(__file__).resolve().parents[3]
    readme_text = (repo_root / "README.md").read_text(encoding="utf-8")
    design_1a_text = (
        repo_root / "docs" / "design" / "1a-backend-ingestion-and-security.md"
    ).read_text(encoding="utf-8")

    # Extract Production Restore Runbook section from README.md
    m = re.search(
        r"### Production Restore Runbook\n(.*?)(?:\n## |\Z)",
        readme_text,
        re.DOTALL,
    )
    assert m is not None, "Production Restore Runbook section missing from README.md"
    section = m.group(1)
    code_blocks = re.findall(r"```(?:bash)?\n(.*?)```", section, re.DOTALL)
    assert len(code_blocks) >= 6

    # Verify upgrade backfill commands from §3a are included
    assert "smartrss cluster backfill --scope working-set" in section
    assert "smartrss llm backfill --state unread" in section
    # Verify 1a design doc §11.2 also uses container-side expansion & --database-url-env
    assert 'sh -c \'dropdb -U "$POSTGRES_USER" --if-exists "$POSTGRES_DB"\'' in design_1a_text
    assert "--database-url-env DATABASE_URL" in design_1a_text

    # Create stub docker + curl + fake dump file so we can execute every README block with `set -u`
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "docker.log"
    docker_stub = bin_dir / "docker"
    docker_stub.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {log_file}\nexit 0\n",
        encoding="utf-8",
    )
    docker_stub.chmod(docker_stub.stat().st_mode | stat.S_IXUSR)

    curl_stub = bin_dir / "curl"
    curl_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    curl_stub.chmod(curl_stub.stat().st_mode | stat.S_IXUSR)

    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    fake_dump = backups_dir / "smartrss-20261129.dump"
    fake_dump.write_bytes(b"PGDMP")

    # Replace placeholders (<timestamp>, <device_id>) while leaving all $VAR references untouched!
    script_lines = ["set -euo pipefail"]
    for block in code_blocks:
        cleaned = block.replace("<timestamp>", "20261129").replace(
            "<device_id>", "00000000-0000-0000-0000-000000000001"
        )
        script_lines.append(cleaned)
    script = "\n".join(script_lines)

    # Clean host env with NO POSTGRES_USER, POSTGRES_DB, or DATABASE_URL
    clean_env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    assert "POSTGRES_USER" not in clean_env
    assert "DATABASE_URL" not in clean_env

    proc = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Runbook failed under clean bash -eu:\n{proc.stderr}"

    logged = log_file.read_text(encoding="utf-8")
    assert 'sh -c dropdb -U "$POSTGRES_USER" --if-exists "$POSTGRES_DB"' in logged
    assert 'sh -c createdb -U "$POSTGRES_USER" "$POSTGRES_DB"' in logged
    assert 'sh -c pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner' in logged
    assert "smartrss db rotate-epoch --database-url-env DATABASE_URL" in logged
    assert os.environ.get("POSTGRES_USER") is None or "POSTGRES_USER" not in clean_env


def test_y02_install_client_single_restart_and_waits_for_listener(tmp_path: Any) -> None:
    """Y-02: install-client.sh uses a single restart (no enable --now + restart double cycle)
    and waits until the localhost HTTP listener responds before reporting success."""
    import http.server
    import pathlib
    import socket
    import stat
    import subprocess
    import threading
    import time

    repo_root = pathlib.Path(__file__).resolve().parents[3]
    script_path = repo_root / "scripts" / "install-client.sh"

    # Pick a free localhost port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    dist_dir = tmp_path / "dist_src"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")

    cfg_dir = tmp_path / "xdg_config" / "smartrss-client"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.env").write_text(
        f"SMARTRSS_CLIENT_PORT={port}\nSMARTRSS_API_ORIGIN=http://localhost:8080\n",
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    systemctl_log = tmp_path / "systemctl.log"
    trigger_file = tmp_path / "restart.triggered"

    systemctl_stub = bin_dir / "systemctl"
    systemctl_stub.write_text(
        f"#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {systemctl_log}\n"
        f'if echo "$*" | grep -q "restart"; then touch {trigger_file}; fi\n'
        f"exit 0\n",
        encoding="utf-8",
    )
    systemctl_stub.chmod(systemctl_stub.stat().st_mode | stat.S_IXUSR)

    # Background thread starts an HTTP server 0.35s AFTER `systemctl restart` runs
    server_holder: list[http.server.HTTPServer] = []
    ready_at: list[float] = []

    class _QuietHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ready")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return None

    def _delayed_server() -> None:
        deadline = time.monotonic() + 5.0
        while not trigger_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not trigger_file.exists():
            return
        time.sleep(0.35)
        srv = http.server.HTTPServer(("127.0.0.1", port), _QuietHandler)
        server_holder.append(srv)
        ready_at.append(time.monotonic())
        srv.serve_forever(poll_interval=0.05)

    t = threading.Thread(target=_delayed_server, daemon=True)
    t.start()

    env = {
        "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "xdg_data"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg_config"),
        "SMARTRSS_READY_TIMEOUT_SECONDS": "3",
    }
    try:
        proc = subprocess.run(
            ["bash", str(script_path), "--from-dist", str(dist_dir)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        finished_at = time.monotonic()
    finally:
        for srv in server_holder:
            srv.shutdown()
            srv.server_close()
        t.join(timeout=2.0)

    assert proc.returncode == 0, f"install-client.sh failed:\n{proc.stderr}\n{proc.stdout}"
    assert f"http://localhost:{port}" in proc.stdout
    assert ready_at, "Delayed server never started"
    # Script must NOT return before the server actually began listening
    assert finished_at >= ready_at[0]

    calls = systemctl_log.read_text(encoding="utf-8").splitlines()
    assert "--user enable smartrss-client.service" in calls
    assert "--user restart smartrss-client.service" in calls
    assert not any("--now" in line for line in calls)

    # Failure path: if nothing listens within timeout, script exits non-zero
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
    (cfg_dir / "config.env").write_text(
        f"SMARTRSS_CLIENT_PORT={dead_port}\nSMARTRSS_API_ORIGIN=http://localhost:8080\n",
        encoding="utf-8",
    )
    env_fail = {**env, "SMARTRSS_READY_TIMEOUT_SECONDS": "0.3"}
    proc_fail = subprocess.run(
        ["bash", str(script_path), "--from-dist", str(dist_dir)],
        env=env_fail,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fail.returncode != 0
    assert "did not become ready" in proc_fail.stderr


@pytest.mark.asyncio
async def test_y06_f1_redirect_resets_stale_retry_budget_per_hop() -> None:
    """Y-06-F1: A redirect chain where hop 1 uses its stale-connection retry and hop 2 then
    also hits a stale-connection error succeeds because hop_retried resets on redirect."""

    async def _resolver(_host: str, _port: int) -> list[ipaddress.IPv4Address]:
        return [ipaddress.IPv4Address("93.184.216.34")]

    redirect_302 = (
        b"HTTP/1.1 302 Found\r\n"
        b"Location: http://api.theregister.com/headlines.atom\r\n"
        b"Connection: keep-alive\r\n"
        b"Content-Length: 0\r\n\r\n"
    )

    # Pre-warm two pooled connections (hop 1 host & hop 2 host), both of which then go stale
    # on their next request; fresh replacement connections succeed for each hop.
    def _stream_factory(idx: int) -> _KeepAliveStubStream:
        if idx == 0:
            # Warmup for www.theregister.com -> next request on reused socket fails with ReadError
            return _KeepAliveStubStream([_http11_ok(b"warm-www"), httpcore.ReadError("stale-hop1")])
        if idx == 1:
            # Warmup for api.theregister.com -> next request on reused socket fails with ReadError
            return _KeepAliveStubStream([_http11_ok(b"warm-api"), httpcore.ReadError("stale-hop2")])
        if idx == 2:
            # Retry for hop 1 -> returns 302 redirect to api.theregister.com
            return _KeepAliveStubStream([redirect_302])
        # Retry for hop 2 -> returns 200 OK final payload
        return _KeepAliveStubStream([_http11_ok(b"register-atom-ok")])

    backend = _CountingNetworkBackend(_stream_factory)
    policy = SSRFPolicy(resolver=_resolver)
    transport = SafeTransport(policy, network_backend=backend, keepalive_expiry=60.0)

    async with SafeHttpClient(policy=policy, transport=transport) as client:
        # Warm up both hosts so both pools hold a reusable socket
        assert (await client.fetch("http://www.theregister.com/warm")).body_bytes == b"warm-www"
        assert (await client.fetch("http://api.theregister.com/warm")).body_bytes == b"warm-api"
        assert len(backend.connect_calls) == 2

        # Redirected fetch hits stale ReadError on hop 1 AND stale ReadError on hop 2
        res = await client.fetch("http://www.theregister.com/headlines.atom")
        assert res.status_code == 200
        assert res.final_url == "http://api.theregister.com/headlines.atom"
        assert res.body_bytes == b"register-atom-ok"
        assert len(backend.connect_calls) == 4


def test_y02_f1_install_client_rollback_waits_for_listener(tmp_path: Any) -> None:
    """Y-02-F1: install-client.sh --rollback waits until the localhost listener responds
    before reporting success, and exits non-zero if it never binds."""
    import http.server
    import pathlib
    import socket
    import stat
    import subprocess
    import threading
    import time

    repo_root = pathlib.Path(__file__).resolve().parents[3]
    script_path = repo_root / "scripts" / "install-client.sh"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    share_dir = tmp_path / "xdg_data" / "smartrss"
    (share_dir / "dist").mkdir(parents=True)
    (share_dir / "dist" / "index.html").write_text("<html>new</html>", encoding="utf-8")
    (share_dir / "dist.prev").mkdir(parents=True)
    (share_dir / "dist.prev" / "index.html").write_text("<html>prev</html>", encoding="utf-8")

    cfg_dir = tmp_path / "xdg_config" / "smartrss-client"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.env").write_text(
        f"SMARTRSS_CLIENT_PORT={port}\nSMARTRSS_API_ORIGIN=http://localhost:8080\n",
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    trigger_file = tmp_path / "rollback_restart.triggered"
    systemctl_stub = bin_dir / "systemctl"
    systemctl_stub.write_text(
        f'#!/bin/sh\nif echo "$*" | grep -q "restart"; then touch {trigger_file}; fi\nexit 0\n',
        encoding="utf-8",
    )
    systemctl_stub.chmod(systemctl_stub.stat().st_mode | stat.S_IXUSR)

    server_holder: list[http.server.HTTPServer] = []
    ready_at: list[float] = []

    class _QuietHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return None

    def _delayed_server() -> None:
        deadline = time.monotonic() + 5.0
        while not trigger_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not trigger_file.exists():
            return
        time.sleep(0.35)
        srv = http.server.HTTPServer(("127.0.0.1", port), _QuietHandler)
        server_holder.append(srv)
        ready_at.append(time.monotonic())
        srv.serve_forever(poll_interval=0.05)

    t = threading.Thread(target=_delayed_server, daemon=True)
    t.start()

    env = {
        "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "xdg_data"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg_config"),
        "SMARTRSS_READY_TIMEOUT_SECONDS": "3",
    }
    try:
        proc = subprocess.run(
            ["bash", str(script_path), "--rollback"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        finished_at = time.monotonic()
    finally:
        for srv in server_holder:
            srv.shutdown()
            srv.server_close()
        t.join(timeout=2.0)

    assert proc.returncode == 0, f"rollback failed:\n{proc.stderr}\n{proc.stdout}"
    assert ready_at, "Delayed rollback server never started"
    assert finished_at >= ready_at[0]
    assert (share_dir / "dist" / "index.html").read_text(encoding="utf-8") == "<html>prev</html>"

    # Failure path: rollback fails non-zero when runner never listens
    (share_dir / "dist.prev").mkdir(parents=True)
    (share_dir / "dist.prev" / "index.html").write_text("<html>prev2</html>", encoding="utf-8")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
    (cfg_dir / "config.env").write_text(
        f"SMARTRSS_CLIENT_PORT={dead_port}\nSMARTRSS_API_ORIGIN=http://localhost:8080\n",
        encoding="utf-8",
    )
    proc_fail = subprocess.run(
        ["bash", str(script_path), "--rollback"],
        env={**env, "SMARTRSS_READY_TIMEOUT_SECONDS": "0.3"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fail.returncode != 0
    assert "did not become ready" in proc_fail.stderr


def test_y09_classify_schema_revisions_ok_behind_ahead() -> None:
    """Y-09: classify_schema_revisions accurately classifies ok, behind, and ahead states."""
    from smartrss.db.schema_version import (
        classify_schema_revisions,
        load_expected_alembic_revisions,
    )

    heads, known = load_expected_alembic_revisions()
    assert "0012_milestone_1l_model_eval" in heads
    assert "0011_milestone_1k_model_settings" in known
    assert "0009_milestone_1h_digests" in known
    assert "0008_milestone_1g_feedback" in known
    assert "0007_milestone_1f_mini_research" in known
    assert "0006_extracted_body_hash" in known
    assert "0005_milestone_1e_clustering" in known

    # Exact head -> ok
    r_ok = classify_schema_revisions(heads, expected_heads=heads, known_revisions=known)
    assert r_ok.status == "ok"
    assert not r_ok.is_behind
    assert not r_ok.is_ahead

    # Empty alembic_version -> behind
    r_empty = classify_schema_revisions([], expected_heads=heads, known_revisions=known)
    assert r_empty.status == "behind"
    assert r_empty.is_behind
    assert r_empty.current_revisions == ()

    # Ancestor revision -> behind
    r_old = classify_schema_revisions(
        ["0005_milestone_1e_clustering"], expected_heads=heads, known_revisions=known
    )
    assert r_old.status == "behind"
    assert r_old.is_behind
    assert r_old.current_revisions == ("0005_milestone_1e_clustering",)

    # Unknown future revision (rollback) -> ahead
    r_ahead = classify_schema_revisions(
        ["9999_future_migration"], expected_heads=heads, known_revisions=known
    )
    assert r_ahead.status == "ahead"
    assert r_ahead.is_ahead
    assert not r_ahead.is_behind


def test_y09_make_up_and_migrate_run_migration_before_starting_services(tmp_path: Any) -> None:
    """Y-09: `make up` builds, starts db, runs `smartrss db migrate`, and only then starts
    api/worker/web; `make migrate` starts db and runs `docker compose run --rm -T api`."""
    import os
    import pathlib
    import stat
    import subprocess

    repo_root = pathlib.Path(__file__).resolve().parents[3]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_log = tmp_path / "docker.log"

    docker_stub = bin_dir / "docker"
    docker_stub.write_text(
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{docker_log}"
if [[ "$1" == "compose" && "$2" == "version" ]]; then
  echo "Docker Compose version v2.30.0"
  exit 0
fi
if [[ "$1" == "info" ]]; then
  echo "Server Version: 29.0"
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    docker_stub.chmod(docker_stub.stat().st_mode | stat.S_IXUSR)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
    }

    proc_up = subprocess.run(
        ["make", "up"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_up.returncode == 0, f"make up failed:\n{proc_up.stderr}\n{proc_up.stdout}"
    up_cmds = [
        line
        for line in docker_log.read_text(encoding="utf-8").splitlines()
        if line.startswith("compose ") and not line.startswith("compose version")
    ]
    idx_build = up_cmds.index("compose build api web")
    idx_stop_worker = up_cmds.index("compose stop worker")
    idx_db = up_cmds.index("compose up -d --wait db")
    idx_migrate = up_cmds.index("compose run --rm -T api smartrss db migrate")
    idx_all = up_cmds.index("compose up -d --wait")
    assert idx_build < idx_stop_worker < idx_db < idx_migrate < idx_all, (
        f"Unexpected make up order: {up_cmds}"
    )

    # Verify `make migrate` also works standalone via `docker compose run --rm -T api`
    docker_log.write_text("", encoding="utf-8")
    proc_mig = subprocess.run(
        ["make", "migrate"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_mig.returncode == 0, f"make migrate failed:\n{proc_mig.stderr}\n{proc_mig.stdout}"
    mig_cmds = [
        line
        for line in docker_log.read_text(encoding="utf-8").splitlines()
        if line.startswith("compose ") and not line.startswith("compose version")
    ]
    assert mig_cmds == [
        "compose up -d --wait db",
        "compose run --rm -T api smartrss db migrate",
    ]


def test_y10_dense_text_estimator_and_truncation() -> None:
    """Y-10: estimate_tokens and truncate_head_tail_to_tokens use lower bytes/token for
    dense text (LWN security tables, JSON, CJK) while leaving normal English prose at 3.5."""
    import math
    import pathlib

    from smartrss.llm.profiles import parse_context_length_tokens
    from smartrss.llm.prompts import (
        DENSE_BYTES_PER_TOKEN,
        PROSE_BYTES_PER_TOKEN,
        estimate_bytes_per_token,
        estimate_tokens,
        truncate_head_tail_to_tokens,
    )

    lwn_path = (
        pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "llm" / "lwn_security_table.md"
    )
    lwn_table = lwn_path.read_text(encoding="utf-8")
    prose = (
        "The Linux kernel scheduler received an improvement today that reduces tail latency "
        "on multi-socket servers while preserving throughput for batch workloads. "
    ) * 20

    # Prose stays at 3.5 bytes/token; dense Markdown table drops to ~2.0 bytes/token
    assert estimate_bytes_per_token("") == pytest.approx(PROSE_BYTES_PER_TOKEN)
    assert estimate_bytes_per_token(prose) == pytest.approx(PROSE_BYTES_PER_TOKEN)
    assert estimate_bytes_per_token(lwn_table) == pytest.approx(DENSE_BYTES_PER_TOKEN)

    naive_lwn_est = math.ceil(len(lwn_table.encode("utf-8")) / 3.5)
    dense_lwn_est = estimate_tokens(lwn_table)
    assert dense_lwn_est > int(naive_lwn_est * 1.5)

    # Head truncation tightens when the kept prefix is denser than the full text
    from smartrss.llm.prompts import truncate_head_to_tokens

    mixed_dense_head = ("|A|1|2|3|4|5|6|7|8|9|" * 40) + (" normal english prose words " * 300)
    head_trunc, was_head_trunc = truncate_head_to_tokens(mixed_dense_head, 200)
    assert was_head_trunc is True
    assert estimate_tokens(head_trunc) <= 200

    # Head-tail truncation uses the density-adjusted ratio and stays within budget
    truncated, was_trunc = truncate_head_tail_to_tokens(lwn_table, 3800)
    assert was_trunc is True
    assert "[... middle truncated ...]" in truncated
    assert estimate_tokens(truncated) <= 3800
    assert len(truncated.encode("utf-8")) < int(3800 * 2.3)

    # Token count parser handles Ollama/llama.cpp overflow strings and count-less errors
    assert parse_context_length_tokens(
        '{"error":"request (8860 tokens) exceeds the available context size (8192 tokens)"}'
    ) == (8860, 8192)
    assert parse_context_length_tokens("input (1514 tokens) is too large to process") == (
        1514,
        None,
    )
    assert parse_context_length_tokens("context length exceeded") == (None, None)


def test_y10_overflow_retry_budget_scaling_and_builder_with_lwn_fixture() -> None:
    """Y-10: compute_overflow_retry_article_budget scales by estimated/actual less ~10%
    headroom (or halves without a count), and build_enrichment_prompt supports shrunk retry,
    summary-only, and metadata-only fallbacks."""
    import pathlib

    from smartrss.llm.prompts import (
        compute_overflow_retry_article_budget,
    )

    lwn_path = (
        pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "llm" / "lwn_security_table.md"
    )
    lwn_table = lwn_path.read_text(encoding="utf-8")
    rss_summary = "<p>Security updates issued by Debian, Fedora, Red Hat, SUSE, and Ubuntu.</p>"

    initial = build_enrichment_prompt(
        system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
        user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
        feed_title="LWN.net",
        feed_curation_instructions="",
        interest_profile_markdown="",
        item_title="Security updates for Monday",
        item_author="LWN Staff",
        item_raw_url="https://lwn.net/Articles/999999/",
        item_published_at=datetime.now(UTC),
        item_extraction_status="ok",
        item_extracted_text=lwn_table,
        item_raw_summary=rss_summary,
        effective_num_ctx=8192,
        max_output_tokens=1024,
    )
    assert initial.fallback_mode == "full"
    assert initial.article_budget_tokens == 3800
    assert initial.article_estimated_tokens > 0

    # Runtime rejects with `request (8860 tokens) exceeds the available context size (8192 tokens)`
    retry_budget = compute_overflow_retry_article_budget(
        previous_article_budget=initial.article_budget_tokens,
        previous_article_estimated_tokens=initial.article_estimated_tokens,
        estimated_prompt_tokens=initial.estimated_prompt_tokens,
        actual_prompt_tokens=8860,
        effective_num_ctx=8192,
        max_output_tokens=1024,
        context_limit_tokens=8192,
    )
    expected_approx = int(
        min(initial.article_budget_tokens, initial.article_estimated_tokens)
        * min(0.85, (initial.estimated_prompt_tokens / 8860.0) * 0.90)
    )
    assert retry_budget == expected_approx
    assert 512 <= retry_budget < initial.article_budget_tokens

    # Without an actual count in error body -> halves the article budget
    halved_budget = compute_overflow_retry_article_budget(
        previous_article_budget=initial.article_budget_tokens,
        previous_article_estimated_tokens=initial.article_estimated_tokens,
        estimated_prompt_tokens=initial.estimated_prompt_tokens,
        actual_prompt_tokens=None,
    )
    assert (
        halved_budget == min(initial.article_budget_tokens, initial.article_estimated_tokens) // 2
    )
    assert (
        compute_overflow_retry_article_budget(
            previous_article_budget=3800,
            previous_article_estimated_tokens=0,
            estimated_prompt_tokens=1000,
            actual_prompt_tokens=9000,
        )
        == 0
    )

    # Shrunk retry rebuild uses head+tail truncation, smaller body, and sets prompt_truncated=True
    shrunk = build_enrichment_prompt(
        system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
        user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
        feed_title="LWN.net",
        feed_curation_instructions="",
        interest_profile_markdown="",
        item_title="Security updates for Monday",
        item_author="LWN Staff",
        item_raw_url="https://lwn.net/Articles/999999/",
        item_published_at=datetime.now(UTC),
        item_extraction_status="ok",
        item_extracted_text=lwn_table,
        item_raw_summary=rss_summary,
        effective_num_ctx=8192,
        max_output_tokens=1024,
        article_budget_override=retry_budget,
        force_prompt_truncated=True,
    )
    assert shrunk.fallback_mode == "shrunk_retry"
    assert shrunk.prompt_truncated is True
    assert shrunk.article_truncated is True
    assert shrunk.article_budget_tokens == retry_budget
    assert len(shrunk.messages[1]["content"]) < len(initial.messages[1]["content"])
    assert "[... middle truncated ...]" in shrunk.messages[1]["content"]

    # Summary-only fallback ignores extracted table and uses stripped RSS summary
    summary_only = build_enrichment_prompt(
        system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
        user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
        feed_title="LWN.net",
        feed_curation_instructions="",
        interest_profile_markdown="",
        item_title="Security updates for Monday",
        item_author="LWN Staff",
        item_raw_url="https://lwn.net/Articles/999999/",
        item_published_at=datetime.now(UTC),
        item_extraction_status="ok",
        item_extracted_text=lwn_table,
        item_raw_summary=rss_summary,
        effective_num_ctx=8192,
        max_output_tokens=1024,
        summary_only=True,
    )
    assert summary_only.fallback_mode == "summary_only"
    assert summary_only.prompt_truncated is True
    assert "DLA-4900-1" not in summary_only.messages[1]["content"]
    assert "Security updates issued by Debian" in summary_only.messages[1]["content"]

    # Metadata-only fallback omits article content completely
    meta_only = build_enrichment_prompt(
        system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
        user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
        feed_title="LWN.net",
        feed_curation_instructions="",
        interest_profile_markdown="",
        item_title="Security updates for Monday",
        item_author="LWN Staff",
        item_raw_url="https://lwn.net/Articles/999999/",
        item_published_at=datetime.now(UTC),
        item_extraction_status="ok",
        item_extracted_text=lwn_table,
        item_raw_summary=rss_summary,
        effective_num_ctx=8192,
        max_output_tokens=1024,
        summary_only=True,
        article_budget_override=0,
    )
    assert meta_only.fallback_mode == "metadata_only"
    assert meta_only.article_estimated_tokens == 0
    assert meta_only.prompt_truncated is True
    assert "omitted due to context length limit" in meta_only.messages[1]["content"]


@pytest.mark.asyncio
async def test_y10_adapter_logs_drift_warning_and_parses_counts_on_400_overflow() -> None:
    """Y-10: LLMAdapter logs `llm_prompt_token_estimate_drift` and populates actual/limit
    token counts on HTTP 400 context-length overflow (Ollama & llama.cpp)."""
    import logging

    from smartrss.config import Settings
    from smartrss.llm.adapter import LLMAdapter, LLMContextLengthError

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    adapter_logger = logging.getLogger("smartrss.llm.adapter")
    handler = _Capture(level=logging.WARNING)
    adapter_logger.addHandler(handler)

    try:
        err_body = (
            '{"error":"request (8860 tokens) exceeds the available context size (8192 tokens)"}'
        )

        def _mock_400(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                content=err_body.encode("utf-8"),
                headers={"content-type": "application/json"},
                request=request,
            )

        cfg = Settings(
            LLM_RUNTIME="ollama",
            LLM_BASE_URL="http://127.0.0.1:11434",
            LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        )
        adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_mock_400))
        try:
            with pytest.raises(LLMContextLengthError) as exc_info:
                await adapter.enrich(
                    [
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": "dense table"},
                    ],
                    estimated_prompt_tokens=6512,
                )
        finally:
            await adapter.aclose()

        assert exc_info.value.actual_prompt_tokens == 8860
        assert exc_info.value.context_limit_tokens == 8192
        assert exc_info.value.http_status == 400

        drift_recs = [r for r in records if r.getMessage() == "llm_prompt_token_estimate_drift"]
        assert len(drift_recs) == 1
        assert getattr(drift_recs[0], "estimated_prompt_tokens", None) == 6512
        assert getattr(drift_recs[0], "actual_prompt_tokens", None) == 8860
        assert getattr(drift_recs[0], "http_status", None) == 400
    finally:
        adapter_logger.removeHandler(handler)


def test_y10_f1_truncate_head_tail_tightens_dense_ends_around_prose_middle() -> None:
    """Y-10-F1: When an article has a dense version table at the head and a dense changelog at
    the tail around a long English prose middle, the whole-document bytes/token ratio stays near
    3.5, so truncate_head_tail_to_tokens's second-pass tighten step is required to keep
    estimate_tokens(result) <= max_tokens."""
    from smartrss.llm.prompts import (
        DENSE_BYTES_PER_TOKEN,
        PROSE_BYTES_PER_TOKEN,
        estimate_bytes_per_token,
        estimate_tokens,
        truncate_head_tail_to_tokens,
    )

    dense_head = "| pkg | ver | cve | date |\n" + (
        "| openssl-3.2.1 | 3.2.1-4+deb12u2 | CVE-2026-10001 | 2026-11-30 |\n" * 60
    )
    prose_middle = (
        "The release team published a detailed migration guide explaining how operators "
        "should upgrade services safely across rolling clusters with zero downtime and "
        "predictable latency during peak traffic hours. "
    ) * 350
    dense_tail = "\n## Changelog\n" + (
        "| 2026-11-30 | commit:9a8b7c6d | fix #4821 | +142/-37 |\n" * 40
    )
    article = f"{dense_head}\n{prose_middle}\n{dense_tail}"

    # Whole document is overwhelmingly prose (~3.5 bpt), while ends are dense (~2.0 bpt)
    assert estimate_bytes_per_token(article) == pytest.approx(PROSE_BYTES_PER_TOKEN)
    assert estimate_bytes_per_token(dense_head) == pytest.approx(DENSE_BYTES_PER_TOKEN)
    assert estimate_bytes_per_token(dense_tail) == pytest.approx(DENSE_BYTES_PER_TOKEN)

    max_tokens = 800
    result, truncated = truncate_head_tail_to_tokens(article, max_tokens)
    assert truncated is True
    assert "[... middle truncated ...]" in result
    assert estimate_tokens(result) <= max_tokens
