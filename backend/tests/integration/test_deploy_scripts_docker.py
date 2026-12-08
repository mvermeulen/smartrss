"""Real-Docker smoke tests for deploy & client-install scripts (DP-01, DP-02, DP-03)."""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


class _OkHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _list_docker_container_ids() -> set[str]:
    proc = subprocess.run(
        ["docker", "ps", "-aq"],
        capture_output=True,
        text=True,
        check=True,
    )
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


async def test_dp02_install_client_from_docker_real_daemon(
    tmp_path: Path, db_engine: object
) -> None:
    """DP-01 / DP-02 / DP-03: run scripts/install-client.sh --from-docker against the real
    Docker daemon into temporary hidden XDG directories with systemctl stubbed.

    Verifies that every Docker/Compose command line is accepted by the real daemon, the built
    web bundle extracts into a dot-directory (snap-Docker safe streaming), no temporary container
    is leaked, and no pre-existing containers are removed.
    """
    del db_engine
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    systemctl = fake_bin / "systemctl"
    systemctl.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    systemctl.chmod(systemctl.stat().st_mode | stat.S_IXUSR)

    srv = HTTPServer(("127.0.0.1", 0), _OkHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()

    # Use dot-prefixed XDG directories matching real ~/.local/share & ~/.config
    xdg_data = tmp_path / ".local" / "share"
    xdg_config = tmp_path / ".config"
    (xdg_config / "smartrss-client").mkdir(parents=True)
    (xdg_config / "smartrss-client" / "config.env").write_text(
        f"SMARTRSS_CLIENT_PORT={port}\nSMARTRSS_API_ORIGIN=http://localhost:8080\n",
        encoding="utf-8",
    )

    before_cids = _list_docker_container_ids()
    try:
        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        env["XDG_DATA_HOME"] = str(xdg_data)
        env["XDG_CONFIG_HOME"] = str(xdg_config)

        proc = await asyncio.to_thread(
            subprocess.run,
            [str(REPO_ROOT / "scripts" / "install-client.sh"), "--from-docker"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (
            "install-client.sh --from-docker failed:\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

        dist_dir = xdg_data / "smartrss" / "dist"
        assert (dist_dir / "index.html").is_file()
        assert (dist_dir / "sw.js").is_file()
        assert (dist_dir / "manifest.webmanifest").is_file()
        assert (xdg_data / "smartrss" / "smartrss_client_runner.py").is_file()

        after_cids = _list_docker_container_ids()
        assert before_cids.issubset(after_cids), (
            f"install-client.sh removed pre-existing container(s): {before_cids - after_cids}"
        )
        assert after_cids == before_cids, (
            f"install-client.sh leaked temporary container(s): {after_cids - before_cids}"
        )
    finally:
        srv.shutdown()
        srv.server_close()
