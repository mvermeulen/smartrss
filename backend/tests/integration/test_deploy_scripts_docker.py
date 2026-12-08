"""Real-Docker smoke tests for deploy & client-install scripts (DP-01, DP-02, DP-02-F1, DP-03)."""

from __future__ import annotations

import asyncio
import os
import secrets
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


def _inspect_image_id(ref: str) -> str | None:
    proc = subprocess.run(
        ["docker", "image", "inspect", ref, "--format", "{{.Id}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _list_project_and_image_containers(project: str, image_ref: str) -> set[str]:
    found: set[str] = set()
    for flt in (f"label=com.docker.compose.project={project}", f"ancestor={image_ref}"):
        proc = subprocess.run(
            ["docker", "ps", "-aq", "--no-trunc", "--filter", flt],
            capture_output=True,
            text=True,
            check=True,
        )
        for line in proc.stdout.splitlines():
            if line.strip():
                found.add(line.strip())
    return found


def _create_sentinel_web_container(project: str, image_ref: str) -> str:
    proc = subprocess.run(
        [
            "docker",
            "create",
            "--label",
            f"com.docker.compose.project={project}",
            "--label",
            "com.docker.compose.service=web",
            image_ref,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _cleanup_throwaway_project(project: str, image_ref: str, sentinel_cid: str | None) -> None:
    for cid in _list_project_and_image_containers(project, image_ref):
        subprocess.run(["docker", "rm", "-f", cid], capture_output=True, check=False)
    if sentinel_cid:
        subprocess.run(["docker", "rm", "-f", sentinel_cid], capture_output=True, check=False)
    subprocess.run(["docker", "image", "rm", "-f", image_ref], capture_output=True, check=False)


async def test_dp02_install_client_from_docker_real_daemon(
    tmp_path: Path, db_engine: object
) -> None:
    """DP-01 / DP-02 / DP-02-F1 / DP-03: run scripts/install-client.sh --from-docker against the
    real Docker daemon using a throwaway COMPOSE_PROJECT_NAME into hidden temporary XDG dirs.

    Verifies:
    - The production `smartrss-web:latest` image tag (if present) is never rebuilt or retagged.
    - Every Docker/Compose command line is accepted by the real daemon.
    - No temporary container from the throwaway image is leaked.
    - A sentinel `web` container belonging to the throwaway project is never removed (catches
      `DP-01` against the real daemon without inspecting unrelated host containers).
    - The throwaway image and sentinel container are cleaned up afterwards.
    """
    del db_engine
    project = f"smartrss-dp02-{secrets.token_hex(4)}"
    image_ref = f"{project}-web"
    prod_web_id_before = _inspect_image_id("smartrss-web:latest")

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

    sentinel_cid: str | None = None
    try:
        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        env["XDG_DATA_HOME"] = str(xdg_data)
        env["XDG_CONFIG_HOME"] = str(xdg_config)
        env["COMPOSE_PROJECT_NAME"] = project

        # 1. Run with zero pre-existing containers in the throwaway project
        proc1 = await asyncio.to_thread(
            subprocess.run,
            [str(REPO_ROOT / "scripts" / "install-client.sh"), "--from-docker"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc1.returncode == 0, (
            "install-client.sh --from-docker (fresh project) failed:\n"
            f"STDOUT:\n{proc1.stdout}\nSTDERR:\n{proc1.stderr}"
        )

        dist_dir = xdg_data / "smartrss" / "dist"
        assert (dist_dir / "index.html").is_file()
        assert (dist_dir / "sw.js").is_file()
        assert (dist_dir / "manifest.webmanifest").is_file()
        assert (xdg_data / "smartrss" / "smartrss_client_runner.py").is_file()

        leaked_after_1 = _list_project_and_image_containers(project, image_ref)
        assert leaked_after_1 == set(), (
            f"install-client.sh leaked temporary container(s): {leaked_after_1}"
        )

        # 2. Create a sentinel `web` container in the throwaway project and re-run --from-docker.
        #    If DP-01 regresses (`compose ps -a -q web` + `rm`), this sentinel gets deleted.
        sentinel_cid = await asyncio.to_thread(_create_sentinel_web_container, project, image_ref)
        assert sentinel_cid

        proc2 = await asyncio.to_thread(
            subprocess.run,
            [str(REPO_ROOT / "scripts" / "install-client.sh"), "--from-docker"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc2.returncode == 0, (
            "install-client.sh --from-docker (with sentinel web container) failed:\n"
            f"STDOUT:\n{proc2.stdout}\nSTDERR:\n{proc2.stderr}"
        )

        after_2 = _list_project_and_image_containers(project, image_ref)
        assert after_2 == {sentinel_cid}, (
            f"Expected only sentinel {sentinel_cid} to remain; found {after_2}"
        )

        # 3. Verify production `smartrss-web:latest` tag was never touched
        prod_web_id_after = _inspect_image_id("smartrss-web:latest")
        assert prod_web_id_after == prod_web_id_before
    finally:
        srv.shutdown()
        srv.server_close()
        await asyncio.to_thread(_cleanup_throwaway_project, project, image_ref, sentinel_cid)
