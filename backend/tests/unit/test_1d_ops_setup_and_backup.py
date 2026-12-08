"""Unit & script tests for Milestone 1d-ops (T01..T05, T13)."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RENDER_ENV_PATH = REPO_ROOT / "scripts" / "_render_env.py"


def _load_render_env_module() -> Any:
    spec = importlib.util.spec_from_file_location("smartrss_render_env", RENDER_ENV_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def test_1d_ops_t01_render_env_generate_host_lists_and_atomic_no_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1d-ops-T01 (O-07, O-09, S3): mode-0600 .env generation, primary host selection,
    CIDR/host validation, and atomic os.link non-overwrite even under concurrent creation."""
    mod = _load_render_env_module()
    template = REPO_ROOT / ".env.example"

    # 1. Explicit --lan-host -> first host is primary, daemon mode sets COMPOSE_PROFILES=daemon
    env1 = tmp_path / "one.env"
    res1 = subprocess.run(
        [
            sys.executable,
            str(RENDER_ENV_PATH),
            "generate",
            "--template",
            str(template),
            "--output",
            str(env1),
            "--lan-port",
            "9080",
            "--worker-mode",
            "daemon",
            "--lan-host",
            "smartrss.lan,192.168.1.50",
            "--ssrf-blocked-cidrs",
            "203.0.113.5/32",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res1.returncode == 0, res1.stderr
    meta1 = json.loads(res1.stdout)
    assert meta1["primary_lan_host"] == "smartrss.lan"
    assert meta1["lan_port"] == 9080
    assert meta1["worker_mode"] == "daemon"
    assert "*" not in meta1["cors_allow_origins"]
    assert stat.S_IMODE(env1.stat().st_mode) == 0o600

    parsed1 = mod.parse_env_file(env1)
    pw1 = parsed1["POSTGRES_PASSWORD"]
    assert len(pw1) >= 32
    assert pw1 != mod.PLACEHOLDER_PASSWORD
    assert parsed1["DATABASE_URL"] == f"postgresql+psycopg://smartrss:{pw1}@db:5432/smartrss"
    assert parsed1["COMPOSE_PROFILES"] == "daemon"
    assert parsed1["WORKER_MODE"] == "daemon"
    assert parsed1["SSRF_BLOCKED_CIDRS"] == "203.0.113.5/32"
    assert "smartrss.lan:9080" in parsed1["ALLOWED_HOSTS"]
    assert "192.168.1.50:9080" in parsed1["ALLOWED_HOSTS"]
    assert "http://smartrss.lan:9080" in parsed1["CORS_ALLOW_ORIGINS"]
    assert "http://localhost:4180" in parsed1["CORS_ALLOW_ORIGINS"]
    assert pw1 not in res1.stdout and pw1 not in res1.stderr

    # 2. Auto-detected IPv4 + mDNS .local -> IPv4 is primary, cron mode clears COMPOSE_PROFILES
    env2 = tmp_path / "two.env"
    res2 = subprocess.run(
        [
            sys.executable,
            str(RENDER_ENV_PATH),
            "generate",
            "--template",
            str(template),
            "--output",
            str(env2),
            "--worker-mode",
            "cron",
            "--detected-ipv4",
            "192.168.1.77",
            "--mdns-host",
            "homeserver.local",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    meta2 = json.loads(res2.stdout)
    assert meta2["primary_lan_host"] == "192.168.1.77"
    parsed2 = mod.parse_env_file(env2)
    assert parsed2["COMPOSE_PROFILES"] == ""
    assert "homeserver.local:8080" in parsed2["ALLOWED_HOSTS"]
    assert "http://homeserver.local:8080" in parsed2["CORS_ALLOW_ORIGINS"]

    # 3. Fallback to localhost when neither explicit host nor IPv4 detected
    primary_fb, allowed_fb, cors_fb = mod.compute_host_lists(
        lan_hosts=[], detected_ipv4=None, mdns_host=None, lan_port=8080
    )
    assert primary_fb == "localhost"
    assert "localhost:8080" in allowed_fb
    assert "http://localhost:4180" in cors_fb

    # 4. Reject invalid CIDR, invalid host, invalid port
    for bad_args in (
        ["--lan-host", "http://bad.lan:8080"],
        ["--lan-host", "bad host"],
        ["--lan-host", "bad.lan:8080"],
        ["--ssrf-blocked-cidrs", "not-a-cidr"],
        ["--lan-port", "70000"],
        ["--worker-mode", "bogus"],
    ):
        res_bad = subprocess.run(
            [
                sys.executable,
                str(RENDER_ENV_PATH),
                "generate",
                "--template",
                str(template),
                "--output",
                str(tmp_path / "never.env"),
                *bad_args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_bad.returncode == 2
        assert not (tmp_path / "never.env").exists()

    # 5. Existing file returns PRESERVED_EXIT_CODE (10) untouched
    orig_bytes = env1.read_bytes()
    res_dup = subprocess.run(
        [
            sys.executable,
            str(RENDER_ENV_PATH),
            "generate",
            "--template",
            str(template),
            "--output",
            str(env1),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_dup.returncode == mod.PRESERVED_EXIT_CODE
    assert env1.read_bytes() == orig_bytes

    # 6. O-09: Concurrent creation between pre-check and os.link() does NOT overwrite target
    raced_env = tmp_path / "raced.env"
    orig_link = os.link

    def _race_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        # Simulate another process creating dst right before os.link()
        Path(dst).write_text("POSTGRES_PASSWORD=winner-secret\n", encoding="utf-8")
        orig_link(src, dst)

    monkeypatch.setattr(mod.os, "link", _race_link)
    created = mod.write_env_atomically_no_overwrite(raced_env, "POSTGRES_PASSWORD=loser\n")
    assert created is False
    assert raced_env.read_text(encoding="utf-8") == "POSTGRES_PASSWORD=winner-secret\n"
    # Temp file cleaned up
    assert [p.name for p in tmp_path.glob(".raced.env.tmp.*")] == []


def test_1d_ops_t02_render_env_inspect_non_secret_and_no_shell_exec(tmp_path: Path) -> None:
    """1d-ops-T02 (S3): inspect parses .env safely without shell execution and hides secrets."""
    marker = tmp_path / "pwned"
    env_file = tmp_path / "existing.env"
    env_file.write_text(
        f"# comment\n"
        f"POSTGRES_PASSWORD=change-me-to-a-strong-password\n"
        f"DATABASE_URL=postgresql+psycopg://smartrss:top-secret-pw@db:5432/smartrss\n"
        f"LAN_PORT=8181\n"
        f"WORKER_MODE=cron\n"
        f"ALLOWED_HOSTS=localhost,127.0.0.1,192.168.50.9:8181\n"
        f"SHELL_INJECTION=$(touch {marker})\n",
        encoding="utf-8",
    )
    env_file.chmod(0o644)

    res = subprocess.run(
        [sys.executable, str(RENDER_ENV_PATH), "inspect", "--env-file", str(env_file)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert not marker.exists()
    assert "top-secret-pw" not in res.stdout
    assert "change-me-to-a-strong-password" not in res.stdout
    info = json.loads(res.stdout)
    assert info["lan_port"] == 8181
    assert info["worker_mode"] == "cron"
    assert info["primary_lan_host"] == "192.168.50.9"
    assert info["insecure_permissions"] is True
    assert info["placeholder_password"] is True


def test_1d_ops_t03_setup_server_prereq_failures_never_run_sudo(tmp_path: Path) -> None:
    """1d-ops-T03: missing docker / compose / daemon access exits 1 and never invokes sudo."""
    script = str(REPO_ROOT / "scripts" / "setup-server.sh")
    sudo_log = tmp_path / "sudo.log"

    def _base_bin() -> Path:
        b = tmp_path / f"bin-{time.monotonic_ns()}"
        b.mkdir()
        _make_executable(
            b / "sudo",
            f"#!/usr/bin/env bash\necho sudo-called >> {sudo_log}\nexit 99\n",
        )
        # Provide python3 & basic coreutils symlinks so only docker is controlled
        for tool in ("bash", "python3", "awk", "grep", "wc", "cat", "dirname", "cd", "env"):
            found = subprocess.run(["which", tool], capture_output=True, text=True, check=False)
            if found.returncode == 0:
                target = Path(found.stdout.strip())
                if target.exists() and not (b / tool).exists():
                    (b / tool).symlink_to(target)
        return b

    # 1. Missing docker completely
    b1 = _base_bin()
    r1 = subprocess.run(
        [script, "--non-interactive", "--env-file", str(tmp_path / "e1.env")],
        capture_output=True,
        text=True,
        env={"PATH": str(b1), "HOME": str(tmp_path)},
        check=False,
    )
    assert r1.returncode == 1
    assert "docker" in r1.stderr.lower()
    assert not sudo_log.exists()

    # 2. docker present, docker compose missing
    b2 = _base_bin()
    _make_executable(b2 / "docker", "#!/usr/bin/env bash\nexit 1\n")
    r2 = subprocess.run(
        [script, "--non-interactive", "--env-file", str(tmp_path / "e2.env")],
        capture_output=True,
        text=True,
        env={"PATH": str(b2), "HOME": str(tmp_path)},
        check=False,
    )
    assert r2.returncode == 1
    assert "docker compose" in r2.stderr
    assert not sudo_log.exists()

    # 3. docker compose present, docker info fails (no daemon access)
    b3 = _base_bin()
    _make_executable(
        b3 / "docker",
        """#!/usr/bin/env bash
if [[ "$1" == "compose" && "$2" == "version" ]]; then
  echo "Docker Compose version v2.30.0"
  exit 0
fi
if [[ "$1" == "volume" && "$2" == "inspect" ]]; then
  exit 1
fi
if [[ "$1" == "info" ]]; then
  exit 1
fi
exit 0
""",
    )
    r3 = subprocess.run(
        [script, "--non-interactive", "--env-file", str(tmp_path / "e3.env")],
        capture_output=True,
        text=True,
        env={"PATH": str(b3), "HOME": str(tmp_path)},
        check=False,
    )
    assert r3.returncode == 1
    assert "usermod -aG docker" in r3.stderr
    assert not sudo_log.exists()


def test_1d_ops_t04_compose_shared_image_and_setup_server_flows(tmp_path: Path) -> None:
    """1d-ops-T04 (O-01, O-01-F1, O-06, O-07, O-10): shared backend image + worker.build,
    ordered startup, idempotent re-run, cron rebuild, timer + linger/crontab warnings."""
    # (a) Compose config: api & worker share image: smartrss-backend:local AND worker has build
    compose_env = {**os.environ, "POSTGRES_PASSWORD": "test-only-password"}
    cfg_res = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(REPO_ROOT / "docker-compose.yml"),
            "--profile",
            "daemon",
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        env=compose_env,
        check=True,
    )
    cfg = json.loads(cfg_res.stdout)
    api_svc = cfg["services"]["api"]
    worker_svc = cfg["services"]["worker"]
    assert api_svc["image"] == "smartrss-backend:local"
    assert worker_svc["image"] == "smartrss-backend:local"
    assert worker_svc.get("build", {}).get("context", "").endswith("/backend")

    # Local stub HTTP /api/v1/health server returning status, db, and version (O-10 subset match)
    class _HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"status": "ok", "db": "ok", "version": "0.1.0"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _HealthHandler)
    health_port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    try:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        docker_log = tmp_path / "docker.log"
        opml_received = tmp_path / "opml_received.xml"
        systemctl_log = tmp_path / "systemctl.log"

        _make_executable(
            bin_dir / "docker",
            f"""#!/usr/bin/env bash
echo "$*" >> "{docker_log}"
if [[ "$1" == "compose" && "$2" == "version" ]]; then
  echo "Docker Compose version v2.30.0"
  exit 0
fi
if [[ "$1" == "volume" && "$2" == "inspect" ]]; then
  exit 1
fi
if [[ "$1" == "info" ]]; then
  echo "Server Version: 29.0"
  exit 0
fi
if [[ "$*" == *"feeds import-opml -"* ]]; then
  cat > "{opml_received}"
  echo "imported=1 reactivated=0 skipped_duplicates=0 rejected_invalid=0"
  exit 0
fi
if [[ "$*" == *"pair create"* ]]; then
  echo "Pairing code: ABCD-EFGH-JKLM-NPQR"
  echo "Expires at:   2026-11-27T19:00:00+00:00"
  exit 0
fi
exit 0
""",
        )
        _make_executable(
            bin_dir / "systemctl",
            f'#!/usr/bin/env bash\necho "$*" >> "{systemctl_log}"\nexit 0\n',
        )
        _make_executable(
            bin_dir / "loginctl",
            "#!/usr/bin/env bash\necho no\nexit 0\n",
        )
        crontab_line = (
            "*/15 * * * * cd /srv/smartrss && flock -n ~/.local/state/smartrss/worker.lock "
            "docker compose run --rm -T worker smartrss worker run-once --stage all --json"
        )
        _make_executable(
            bin_dir / "crontab",
            f'#!/usr/bin/env bash\necho "{crontab_line}"\n',
        )

        opml_src = tmp_path / "seed.opml"
        opml_src.write_text(
            '<?xml version="1.0"?><opml version="2.0"><body>'
            '<outline text="Test" xmlUrl="https://example.com/rss"/>'
            "</body></opml>\n",
            encoding="utf-8",
        )

        env_file = tmp_path / "server.env"
        xdg_cfg = tmp_path / "xdg-cfg"
        run_env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "XDG_CONFIG_HOME": str(xdg_cfg),
            "SETUP_HEALTH_URL": f"http://127.0.0.1:{health_port}/api/v1/health",
            "SETUP_HEALTH_TIMEOUT_SECONDS": "5",
        }
        script = str(REPO_ROOT / "scripts" / "setup-server.sh")

        # (b) First run in cron mode with --install-worker-timer + --opml
        res1 = subprocess.run(
            [
                script,
                "--non-interactive",
                "--worker-mode",
                "cron",
                "--lan-host",
                "192.168.1.90",
                "--lan-port",
                "8080",
                "--install-worker-timer",
                "--opml",
                str(opml_src),
                "--env-file",
                str(env_file),
            ],
            capture_output=True,
            text=True,
            env=run_env,
            check=False,
        )
        assert res1.returncode == 0, res1.stderr
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
        assert "make install-client API_ORIGIN=http://192.168.1.90:8080" in res1.stdout
        assert "DHCP reservation" in res1.stdout
        assert "ABCD-EFGH-JKLM-NPQR" in res1.stdout
        assert "sudo loginctl enable-linger" in res1.stdout
        assert "Existing SmartRSS crontab entry detected" in res1.stderr
        assert opml_received.read_text(encoding="utf-8") == opml_src.read_text(encoding="utf-8")

        # Check ordered startup (O-01, O-10, Y-09, Y-09-F1):
        # build -> stop worker -> up db -> migrate -> up api -> up all
        cmds1 = docker_log.read_text(encoding="utf-8").splitlines()
        idx_build = cmds1.index("compose build api web")
        idx_stop_worker = cmds1.index("compose stop worker")
        idx_up_db = cmds1.index("compose up -d --wait db")
        idx_migrate = cmds1.index("compose run --rm -T api smartrss db migrate")
        idx_up_api = cmds1.index("compose up -d --wait api")
        idx_up_all = cmds1.index("compose up -d --wait")
        assert idx_build < idx_stop_worker < idx_up_db < idx_migrate < idx_up_api < idx_up_all

        # Check rendered systemd user unit (O-06, O-10)
        svc_unit = (xdg_cfg / "systemd" / "user" / "smartrss-worker.service").read_text(
            encoding="utf-8"
        )
        assert f"WorkingDirectory={REPO_ROOT}" in svc_unit
        assert "%h/.local/state/smartrss/worker.lock" in svc_unit
        assert "flock -n -E 75" in svc_unit
        assert "SuccessExitStatus=75" in svc_unit
        assert "network-online.target" not in svc_unit
        assert (xdg_cfg / "systemd" / "user" / "smartrss-worker.timer").is_file()
        assert "enable --now smartrss-worker.timer" in systemctl_log.read_text(encoding="utf-8")

        # (c) Second run preserves .env, runs `compose build api web`, honors --skip-pair
        env_before = env_file.read_bytes()
        docker_log.unlink()
        res2 = subprocess.run(
            [
                script,
                "--non-interactive",
                "--skip-pair",
                "--env-file",
                str(env_file),
            ],
            capture_output=True,
            text=True,
            env=run_env,
            check=False,
        )
        assert res2.returncode == 0, res2.stderr
        assert env_file.read_bytes() == env_before
        assert "Preserved existing" in res2.stdout
        cmds2 = docker_log.read_text(encoding="utf-8").splitlines()
        assert "compose build api web" in cmds2
        assert not any("pair create" in c for c in cmds2)
    finally:
        srv.shutdown()
        srv.server_close()


def test_1d_ops_t05_backup_script_opml_snapshot_rotation_and_rsync_on_failure(
    tmp_path: Path,
) -> None:
    """1d-ops-T05 (E-11, O-03): verified mode-0600 OPML snapshot alongside dump,
    exec/run fallback, pruning, rsync inclusion, and rsync resilience on OPML failure."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    backup_dir = tmp_path / "backups"
    rsync_log = tmp_path / "rsync.log"
    ssh_log = tmp_path / "ssh.log"
    docker_log = tmp_path / "docker.log"
    api_running_flag = tmp_path / "api_running"
    fail_opml_flag = tmp_path / "fail_opml"

    _make_executable(
        bin_dir / "docker",
        f"""#!/usr/bin/env bash
echo "$*" >> "{docker_log}"
if [[ "$*" == *"pg_dump"* ]]; then
  printf 'PGDMP-stub-archive-data'
  exit 0
fi
if [[ "$*" == *"pg_restore --list"* ]]; then
  cat >/dev/null
  echo "1; 0 0 TABLE DATA public feeds"
  exit 0
fi
if [[ "$*" == *"ps --status running --services"* ]]; then
  if [[ -f "{api_running_flag}" ]]; then
    echo "db"
    echo "api"
  else
    echo "db"
  fi
  exit 0
fi
if [[ "$*" == *"feeds export-opml"* ]]; then
  if [[ -f "{fail_opml_flag}" ]]; then
    echo "simulated export failure" >&2
    exit 1
  fi
  echo '<?xml version="1.0" encoding="UTF-8"?><opml version="2.0"><body><outline text="A" xmlUrl="https://example.com/rss"/></body></opml>'
  exit 0
fi
exit 0
""",
    )
    _make_executable(
        bin_dir / "rsync",
        f'#!/usr/bin/env bash\necho "$*" >> "{rsync_log}"\nexit 0\n',
    )
    _make_executable(
        bin_dir / "ssh",
        f'#!/usr/bin/env bash\necho "$*" >> "{ssh_log}"\nexit 0\n',
    )

    script = str(REPO_ROOT / "scripts" / "backup.sh")
    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "BACKUP_DIR": str(backup_dir),
        "BACKUP_RSYNC_TARGET": "backup@nas.lan:/srv/smartrss",
        "BACKUP_LOCAL_RETENTION_DAYS": "14",
        "BACKUP_REMOTE_RETENTION_DAYS": "30",
    }

    # Seed stale dump & OPML older than 14 days to verify independent pruning
    backup_dir.mkdir(parents=True)
    stale_dump = backup_dir / "smartrss-20200101T000000Z.dump"
    stale_opml = backup_dir / "smartrss-feeds-20200101T000000Z.opml"
    stale_dump.write_bytes(b"old-dump")
    stale_opml.write_bytes(b"<opml></opml>")
    old_ts = time.time() - 20 * 86400
    os.utime(stale_dump, (old_ts, old_ts))
    os.utime(stale_opml, (old_ts, old_ts))

    # (a, b, c) API running -> exec path creates 0600 dump + 0600 opml, prunes stale, rsyncs both
    api_running_flag.write_text("1", encoding="utf-8")
    r1 = subprocess.run(
        [script],
        cwd=tmp_path,  # isolate from repo .env
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    assert r1.returncode == 0, r1.stderr
    assert not stale_dump.exists()
    assert not stale_opml.exists()
    dumps = list(backup_dir.glob("smartrss-*.dump"))
    opmls = list(backup_dir.glob("smartrss-feeds-*.opml"))
    assert len(dumps) == 1 and len(opmls) == 1
    assert stat.S_IMODE(dumps[0].stat().st_mode) == 0o600
    assert stat.S_IMODE(opmls[0].stat().st_mode) == 0o600
    assert "<opml" in opmls[0].read_text(encoding="utf-8")
    assert "exec -T api smartrss feeds export-opml" in docker_log.read_text(encoding="utf-8")

    rsync_lines = rsync_log.read_text(encoding="utf-8")
    assert "--delete" not in rsync_lines
    assert dumps[0].name in rsync_lines
    assert opmls[0].name in rsync_lines
    ssh_lines = ssh_log.read_text(encoding="utf-8")
    assert "smartrss-*.dump" in ssh_lines
    assert "smartrss-feeds-*.opml" in ssh_lines

    # (a2) API stopped -> falls back to `docker compose run --rm -T --no-deps api ...`
    api_running_flag.unlink()
    docker_log.unlink()
    r2 = subprocess.run(
        [script], cwd=tmp_path, capture_output=True, text=True, env=base_env, check=False
    )
    assert r2.returncode == 0, r2.stderr
    assert "run --rm -T --no-deps api smartrss feeds export-opml" in docker_log.read_text(
        encoding="utf-8"
    )

    # (d) O-03: OPML export fails with BACKUP_RSYNC_TARGET set -> rsync STILL called with new dump,
    # no .opml / .opml.tmp left for this run, and backup.sh exits 1
    for p in backup_dir.iterdir():
        p.unlink()
    rsync_log.unlink()
    fail_opml_flag.write_text("1", encoding="utf-8")
    r3 = subprocess.run(
        [script], cwd=tmp_path, capture_output=True, text=True, env=base_env, check=False
    )
    assert r3.returncode == 1
    assert "OPML snapshot export failed" in r3.stderr
    dumps3 = list(backup_dir.glob("smartrss-*.dump"))
    assert len(dumps3) == 1
    assert list(backup_dir.glob("smartrss-feeds-*.opml*")) == []
    assert rsync_log.is_file()
    assert dumps3[0].name in rsync_log.read_text(encoding="utf-8")


def test_1d_ops_t13_make_install_client_api_origin_alias() -> None:
    """1d-ops-T13: make install-client API_ORIGIN=... forwards --api-origin cleanly."""
    res = subprocess.run(
        ["make", "-n", "install-client", "API_ORIGIN=http://192.168.1.50:8080"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert '--api-origin "http://192.168.1.50:8080"' in res.stdout


def test_g01_setup_existing_env_validates_flags_warns_conflicts_and_cron_summary(
    tmp_path: Path,
) -> None:
    """G-01 regression: with an existing .env, setup-server.sh still validates host/CIDR flags
    before Docker, flags conflicting --worker-mode/--install-worker-timer/--lan-host/--lan-port/
    --ssrf-blocked-cidrs (exit 2 under --non-interactive), and warns when cron mode has no
    scheduler configured."""

    class _HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"status": "ok", "db": "ok", "version": "0.1.0"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _HealthHandler)
    health_port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        docker_log = tmp_path / "docker.log"
        _make_executable(
            bin_dir / "docker",
            f"""#!/usr/bin/env bash
echo "$*" >> "{docker_log}"
if [[ "$1" == "compose" && "$2" == "version" ]]; then
  echo "Docker Compose version v2.30.0"
  exit 0
fi
if [[ "$1" == "volume" && "$2" == "inspect" ]]; then
  exit 1
fi
exit 0
""",
        )
        _make_executable(bin_dir / "crontab", "#!/usr/bin/env bash\nexit 1\n")

        script = str(REPO_ROOT / "scripts" / "setup-server.sh")
        run_env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "SETUP_HEALTH_URL": f"http://127.0.0.1:{health_port}/api/v1/health",
            "SETUP_HEALTH_TIMEOUT_SECONDS": "5",
        }

        daemon_env = tmp_path / "daemon.env"
        daemon_env.write_text(
            "POSTGRES_PASSWORD=strong-secret\n"
            "LAN_PORT=8080\n"
            "ALLOWED_HOSTS=localhost,192.168.1.50,192.168.1.50:8080\n"
            "CORS_ALLOW_ORIGINS=http://localhost:8080,http://localhost:4180\n"
            "SSRF_BLOCKED_CIDRS=\n"
            "WORKER_MODE=daemon\n"
            "COMPOSE_PROFILES=daemon\n",
            encoding="utf-8",
        )
        os.chmod(daemon_env, 0o600)

        # (a) Invalid CIDR and invalid host with existing .env -> exit 2 BEFORE any docker call
        r_bad_cidr = subprocess.run(
            [
                script,
                "--non-interactive",
                "--env-file",
                str(daemon_env),
                "--ssrf-blocked-cidrs",
                "not-a-cidr",
                "--skip-pair",
            ],
            capture_output=True,
            text=True,
            env=run_env,
            check=False,
        )
        assert r_bad_cidr.returncode == 2
        assert "Invalid CIDR" in r_bad_cidr.stderr
        assert not docker_log.exists()

        r_bad_host = subprocess.run(
            [
                script,
                "--non-interactive",
                "--env-file",
                str(daemon_env),
                "--lan-host",
                "http://bad host:9",
                "--skip-pair",
            ],
            capture_output=True,
            text=True,
            env=run_env,
            check=False,
        )
        assert r_bad_host.returncode == 2
        assert "Invalid LAN host" in r_bad_host.stderr
        assert not docker_log.exists()

        # (b) Conflicting flags against preserved daemon .env under --non-interactive -> exit 2
        # with explicit conflict warnings and NO docker compose build/up calls
        r_conflict = subprocess.run(
            [
                script,
                "--non-interactive",
                "--env-file",
                str(daemon_env),
                "--worker-mode",
                "cron",
                "--install-worker-timer",
                "--lan-port",
                "9090",
                "--lan-host",
                "192.168.1.99",
                "--ssrf-blocked-cidrs",
                "203.0.113.5/32",
                "--skip-pair",
            ],
            capture_output=True,
            text=True,
            env=run_env,
            check=False,
        )
        assert r_conflict.returncode == 2
        assert "--worker-mode cron ignored" in r_conflict.stderr
        assert "--install-worker-timer ignored" in r_conflict.stderr
        assert "--lan-port 9090 ignored" in r_conflict.stderr
        assert "--lan-host 192.168.1.99 ignored" in r_conflict.stderr
        assert "--ssrf-blocked-cidrs" in r_conflict.stderr
        cmds_conflict = docker_log.read_text(encoding="utf-8") if docker_log.exists() else ""
        assert "compose build" not in cmds_conflict
        assert "compose up" not in cmds_conflict

        # (c) Cron mode with --non-interactive, no timer installed, empty crontab -> warns clearly
        cron_env = tmp_path / "cron.env"
        docker_log.unlink(missing_ok=True)
        r_cron_unsched = subprocess.run(
            [
                script,
                "--non-interactive",
                "--worker-mode",
                "cron",
                "--lan-host",
                "192.168.1.60",
                "--env-file",
                str(cron_env),
                "--skip-pair",
            ],
            capture_output=True,
            text=True,
            env=run_env,
            check=False,
        )
        assert r_cron_unsched.returncode == 0, r_cron_unsched.stderr
        assert "Worker is NOT scheduled" in r_cron_unsched.stdout
    finally:
        srv.shutdown()
        srv.server_close()


def test_g02_setup_refuses_new_password_over_existing_pgdata_volume(tmp_path: Path) -> None:
    """G-02 regression: when .env is absent but the pgdata Docker volume already exists,
    setup-server.sh refuses with exit 1, creates no .env, skips compose build/up, and prints
    recovery options."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_log = tmp_path / "docker.log"
    _make_executable(
        bin_dir / "docker",
        f"""#!/usr/bin/env bash
echo "$*" >> "{docker_log}"
if [[ "$1" == "compose" && "$2" == "version" ]]; then
  echo "Docker Compose version v2.30.0"
  exit 0
fi
if [[ "$1" == "compose" && "$2" == "config" ]]; then
  echo '{{"name":"smartrss","volumes":{{"pgdata":{{"name":"smartrss_pgdata"}}}}}}'
  exit 0
fi
if [[ "$1" == "volume" && "$2" == "inspect" && "$3" == "smartrss_pgdata" ]]; then
  echo '[{{"Name":"smartrss_pgdata"}}]'
  exit 0
fi
exit 0
""",
    )

    env_file = tmp_path / "missing.env"
    res = subprocess.run(
        [
            str(REPO_ROOT / "scripts" / "setup-server.sh"),
            "--non-interactive",
            "--env-file",
            str(env_file),
            "--skip-pair",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"},
        check=False,
    )
    assert res.returncode == 1
    assert not env_file.exists()
    assert "smartrss_pgdata" in res.stderr
    assert "Restore your previous .env" in res.stderr
    assert "backups/" in res.stderr
    assert "docker volume rm smartrss_pgdata" in res.stderr
    assert "make recover-env" not in res.stderr
    cmds = docker_log.read_text(encoding="utf-8")
    assert "compose build" not in cmds
    assert "compose up" not in cmds


def test_dp04_recover_env_from_containers_and_guard_options(tmp_path: Path) -> None:
    """DP-04: recover a missing .env (mode 0600) from existing containers with compose-config
    verification, zero secret leakage, refusal when .env exists, and option 1 in the G-02 guard."""
    import sys

    secret_pw = "super-secret-pg-pass-987654321"
    secret_llm_key = "sk-local-secret-llm-key-abcde"
    db_url = f"postgresql+psycopg://smartrss:{secret_pw}@db:5432/smartrss"

    inspect_payload = [
        {
            "Id": "cid-db-1",
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "smartrss",
                    "com.docker.compose.service": "db",
                },
                "Env": [
                    "POSTGRES_USER=smartrss",
                    f"POSTGRES_PASSWORD={secret_pw}",
                    "POSTGRES_DB=smartrss",
                    "TZ=UTC",
                ],
            },
        },
        {
            "Id": "cid-api-1",
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "smartrss",
                    "com.docker.compose.service": "api",
                },
                "Env": [
                    f"DATABASE_URL={db_url}",
                    "ALLOWED_HOSTS=localhost,localhost:8081,127.0.0.1,127.0.0.1:8081,roswell.lan:8081",
                    "CORS_ALLOW_ORIGINS=http://localhost:8081,http://localhost:4180,http://roswell.lan:8081",
                    "LLM_RUNTIME=ollama",
                    "LLM_BASE_URL=http://host.docker.internal:11434",
                    "LLM_CHAT_MODEL=qwen3.5:35b-a3b-q8_0-ctx256k",
                    f"LLM_API_KEY={secret_llm_key}",
                    "LLM_NUM_CTX=16384",
                    "LAN_PORT=8081",
                    "WORKER_MODE=daemon",
                    "COMPOSE_PROFILES=daemon",
                ],
            },
        },
        {
            "Id": "cid-worker-1",
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "smartrss",
                    "com.docker.compose.service": "worker",
                },
                "Env": [
                    f"DATABASE_URL={db_url}",
                    "WORKER_MODE=daemon",
                    "WORKER_IO_CONCURRENCY=4",
                    "LLM_NUM_CTX=16384",
                ],
            },
        },
        {
            "Id": "cid-web-1",
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "smartrss",
                    "com.docker.compose.service": "web",
                },
                "Env": [],
            },
            "HostConfig": {"PortBindings": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8081"}]}},
        },
    ]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    has_containers_flag = state_dir / "has_containers"
    mismatch_flag = state_dir / "mismatch"
    has_containers_flag.write_text("1", encoding="utf-8")

    inspect_file = state_dir / "inspect.json"
    inspect_file.write_text(json.dumps(inspect_payload), encoding="utf-8")

    # Python docker stub simulating volume inspect, ps, inspect, and compose config --env-file
    _make_executable(
        bin_dir / "docker",
        f"""#!{sys.executable}
import json, sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ["compose", "version"]:
    print("Docker Compose version v5.7.2")
    raise SystemExit(0)
if args[:1] == ["info"]:
    print("Server Version: 29.10.0")
    raise SystemExit(0)
if args[:2] == ["volume", "inspect"] and args[2:3] == ["smartrss_pgdata"]:
    print('[{{"Name":"smartrss_pgdata"}}]')
    raise SystemExit(0)
if args[:1] == ["ps"]:
    if Path({str(has_containers_flag)!r}).exists():
        fmt = ""
        for idx, tok in enumerate(args):
            if tok == "--format" and idx + 1 < len(args):
                fmt = args[idx + 1]
        if "Label" in fmt:
            print("db\\t\\tcid-db-1\\napi\\t\\tcid-api-1\\nworker\\t\\tcid-worker-1\\nweb\\t\\tcid-web-1")
        else:
            print("cid-db-1\\ncid-api-1\\ncid-worker-1\\ncid-web-1")
    raise SystemExit(0)
if args[:1] == ["inspect"]:
    print(Path({str(inspect_file)!r}).read_text(encoding="utf-8"))
    raise SystemExit(0)
if args[:1] == ["compose"] and "config" in args:
    env_file = None
    for idx, tok in enumerate(args):
        if tok == "--env-file" and idx + 1 < len(args):
            env_file = Path(args[idx + 1])
    parsed = {{}}
    if env_file and env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            parsed[k.strip()] = v.strip()
    allowed = parsed.get("ALLOWED_HOSTS", "")
    if Path({str(mismatch_flag)!r}).exists():
        allowed = "mismatched.invalid"
    out = {{
        "name": "smartrss",
        "volumes": {{"pgdata": {{"name": "smartrss_pgdata"}}}},
        "services": {{
            "db": {{
                "environment": {{
                    "POSTGRES_USER": parsed.get("POSTGRES_USER", "smartrss"),
                    "POSTGRES_PASSWORD": parsed.get("POSTGRES_PASSWORD", ""),
                    "POSTGRES_DB": parsed.get("POSTGRES_DB", "smartrss"),
                    "TZ": "UTC",
                }}
            }},
            "api": {{
                "environment": {{
                    "DATABASE_URL": parsed.get("DATABASE_URL", ""),
                    "ALLOWED_HOSTS": allowed,
                    "CORS_ALLOW_ORIGINS": parsed.get("CORS_ALLOW_ORIGINS", ""),
                    "LLM_RUNTIME": parsed.get("LLM_RUNTIME", "ollama"),
                    "LLM_BASE_URL": parsed.get("LLM_BASE_URL", ""),
                    "LLM_CHAT_MODEL": parsed.get("LLM_CHAT_MODEL", ""),
                    "LLM_API_KEY": parsed.get("LLM_API_KEY", ""),
                    "LLM_NUM_CTX": parsed.get("LLM_NUM_CTX", "8192"),
                }}
            }},
            "worker": {{
                "environment": {{
                    "DATABASE_URL": parsed.get("DATABASE_URL", ""),
                    "WORKER_MODE": parsed.get("WORKER_MODE", "daemon"),
                    "WORKER_IO_CONCURRENCY": parsed.get("WORKER_IO_CONCURRENCY", "4"),
                    "LLM_NUM_CTX": parsed.get("LLM_NUM_CTX", "8192"),
                }}
            }},
        }},
    }}
    print(json.dumps(out))
    raise SystemExit(0)
raise SystemExit(0)
""",
    )

    run_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
    script = str(REPO_ROOT / "scripts" / "setup-server.sh")
    env_file = tmp_path / "recovered.env"

    # 1. With pgdata + existing containers and missing .env, setup-server.sh guard prints
    # `make recover-env` as option 1 (and points to `make doctor`).
    r_guard = subprocess.run(
        [script, "--non-interactive", "--env-file", str(env_file), "--skip-pair"],
        capture_output=True,
        text=True,
        env=run_env,
        check=False,
    )
    assert r_guard.returncode == 1
    assert not env_file.exists()
    assert "1. Recover .env from existing containers: make recover-env" in r_guard.stderr
    assert "make doctor" in r_guard.stderr

    # 2. `--recover-env` writes mode-0600 .env with container values, verifies via compose config,
    # and prints ZERO secret values to stdout or stderr.
    r_rec = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_file)],
        capture_output=True,
        text=True,
        env=run_env,
        check=False,
    )
    assert r_rec.returncode == 0, f"STDOUT:\n{r_rec.stdout}\nSTDERR:\n{r_rec.stderr}"
    assert env_file.is_file()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert secret_pw not in r_rec.stdout
    assert secret_pw not in r_rec.stderr
    assert secret_llm_key not in r_rec.stdout
    assert secret_llm_key not in r_rec.stderr
    assert "pins every setting" in r_rec.stdout
    assert "Verified resolved environment" in r_rec.stdout

    mod = _load_render_env_module()
    parsed_env = mod.parse_env_file(env_file)
    assert parsed_env["POSTGRES_PASSWORD"] == secret_pw
    assert parsed_env["DATABASE_URL"] == db_url
    assert parsed_env["LLM_API_KEY"] == secret_llm_key
    assert parsed_env["LAN_PORT"] == "8081"
    assert parsed_env["LLM_NUM_CTX"] == "16384"
    assert "roswell.lan:8081" in parsed_env["ALLOWED_HOSTS"]
    assert parsed_env["COMPOSE_PROFILES"] == "daemon"

    # 3. When .env already exists, `--recover-env` refuses and leaves it untouched.
    original_bytes = env_file.read_bytes()
    r_exists = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_file)],
        capture_output=True,
        text=True,
        env=run_env,
        check=False,
    )
    assert r_exists.returncode == 1
    assert "already exists" in r_exists.stderr
    assert env_file.read_bytes() == original_bytes

    # 4. If `docker compose config` disagrees with containers, recovery removes the unverified
    # file, fails non-zero, names ONLY the mismatching key, and prints no secret values.
    env_file2 = tmp_path / "mismatch.env"
    mismatch_flag.write_text("1", encoding="utf-8")
    r_mismatch = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_file2)],
        capture_output=True,
        text=True,
        env=run_env,
        check=False,
    )
    assert r_mismatch.returncode == 1
    assert not env_file2.exists()
    assert "api.ALLOWED_HOSTS" in r_mismatch.stderr
    assert secret_pw not in r_mismatch.stderr
    assert secret_llm_key not in r_mismatch.stderr
    mismatch_flag.unlink()

    # 5. When no containers exist, `--recover-env` fails cleanly and leaves no file.
    has_containers_flag.unlink()
    env_file3 = tmp_path / "nocontainer.env"
    r_none = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_file3)],
        capture_output=True,
        text=True,
        env=run_env,
        check=False,
    )
    assert r_none.returncode == 1
    assert not env_file3.exists()
    assert "No existing Docker containers" in r_none.stderr


def test_dp05_doctor_reports_healthy_and_detects_all_failure_modes(tmp_path: Path) -> None:
    """DP-05: read-only `scripts/doctor.sh` reports checkout vs API version, .env/pgdata/containers,
    Compose & systemd states, LLM health, client host/CORS alignment, and newest backup age;
    exits 0 when healthy, exits 1 on any issue, and never prints secrets."""
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    secret_pw = "doctor-secret-pg-password-xyz987"
    secret_llm_key = "sk-doctor-secret-key-54321"

    # Determine actual checkout version from backend/pyproject.toml
    pyproject_text = (REPO_ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    checkout_ver = ""
    for line in pyproject_text.splitlines():
        if line.strip().startswith('version = "'):
            checkout_ver = line.split('"', 2)[1]
            break
    assert checkout_ver

    health_state: dict[str, Any] = {
        "status": "ok",
        "db": "ok",
        "schema": "ok",
        "version": checkout_ver,
    }

    class _DoctorHealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps(health_state).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    srv = HTTPServer(("127.0.0.1", 0), _DoctorHealthHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()

    state_dir = tmp_path / "doctor-state"
    state_dir.mkdir()
    ps_file = state_dir / "ps.txt"
    llm_file = state_dir / "llm.json"
    sys_file = state_dir / "client_unit_state.txt"

    def _set_healthy_stubs() -> None:
        health_state.update({"status": "ok", "db": "ok", "schema": "ok", "version": checkout_ver})
        ps_file.write_text(
            "cid-db\tdb\trunning\tUp 2 hours (healthy)\n"
            "cid-api\tapi\trunning\tUp 2 hours (healthy)\n"
            "cid-worker\tworker\trunning\tUp 2 hours\n"
            "cid-web\tweb\trunning\tUp 2 hours\n",
            encoding="utf-8",
        )
        llm_file.write_text(
            json.dumps(
                {
                    "configured": True,
                    "runtime": "ollama",
                    "model_name": "qwen3.5:35b-a3b-q8_0-ctx256k",
                    "status": "ok",
                    "effective_num_ctx": 8192,
                    "error": None,
                    "embedding": {
                        "configured": True,
                        "enabled": True,
                        "runtime": "ollama",
                        "model_name": "nomic-embed-text:latest",
                        "status": "ok",
                        "error": None,
                    },
                }
            ),
            encoding="utf-8",
        )
        sys_file.write_text("active\n", encoding="utf-8")

    _set_healthy_stubs()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_executable(
        bin_dir / "docker",
        f"""#!{sys.executable}
import sys
from pathlib import Path

args = sys.argv[1:]
if args[:1] == ["compose"] and "config" in args:
    print('{{"name":"smartrss","volumes":{{"pgdata":{{"name":"smartrss_pgdata"}}}}}}')
    raise SystemExit(0)
if args[:2] == ["volume", "inspect"]:
    print('[{{"Name":"smartrss_pgdata"}}]')
    raise SystemExit(0)
if args[:1] == ["ps"]:
    sys.stdout.write(Path({str(ps_file)!r}).read_text(encoding="utf-8"))
    raise SystemExit(0)
if args[:1] == ["exec"] and "health" in args:
    sys.stdout.write(Path({str(llm_file)!r}).read_text(encoding="utf-8"))
    raise SystemExit(0)
raise SystemExit(0)
""",
    )
    _make_executable(
        bin_dir / "systemctl",
        f"""#!{sys.executable}
import sys
from pathlib import Path

args = sys.argv[1:]
if "list-unit-files" in args:
    if "smartrss-client.service" in args:
        print("smartrss-client.service enabled")
    raise SystemExit(0)
if "is-active" in args:
    if "smartrss-client.service" in args:
        state = Path({str(sys_file)!r}).read_text(encoding="utf-8").strip()
        print(state)
        raise SystemExit(0 if state == "active" else 3)
    print("inactive")
    raise SystemExit(3)
raise SystemExit(0)
""",
    )

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    (backup_dir / "smartrss-20261208T120000Z.dump").write_bytes(b"PGDMP-test-archive")

    env_file = tmp_path / "test.env"
    env_file.write_text(
        f"POSTGRES_USER=smartrss\n"
        f"POSTGRES_PASSWORD={secret_pw}\n"
        f"POSTGRES_DB=smartrss\n"
        f"DATABASE_URL=postgresql+psycopg://smartrss:{secret_pw}@db:5432/smartrss\n"
        f"LAN_PORT={port}\n"
        f"ALLOWED_HOSTS=localhost,localhost:{port},127.0.0.1,127.0.0.1:{port},roswell.lan:{port}\n"
        f"CORS_ALLOW_ORIGINS=http://localhost:{port},http://localhost:4180,http://roswell.lan:{port}\n"
        f"WORKER_MODE=daemon\n"
        f"LLM_API_KEY={secret_llm_key}\n"
        f"BACKUP_DIR={backup_dir}\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    xdg_cfg = tmp_path / "xdg-config"
    (xdg_cfg / "smartrss-client").mkdir(parents=True)
    (xdg_cfg / "systemd" / "user").mkdir(parents=True)
    (xdg_cfg / "systemd" / "user" / "smartrss-client.service").write_text(
        "[Unit]\n", encoding="utf-8"
    )
    client_cfg = xdg_cfg / "smartrss-client" / "config.env"
    client_cfg.write_text(
        f"SMARTRSS_API_ORIGIN=http://roswell.lan:{port}\nSMARTRSS_CLIENT_PORT=4180\n",
        encoding="utf-8",
    )

    run_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "XDG_CONFIG_HOME": str(xdg_cfg),
    }
    doctor_script = str(REPO_ROOT / "scripts" / "doctor.sh")
    health_url = f"http://127.0.0.1:{port}/api/v1/health"

    def _run_doctor(ef: Path = env_file) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                doctor_script,
                "--env-file",
                str(ef),
                "--client-config",
                str(client_cfg),
                "--health-url",
                health_url,
            ],
            capture_output=True,
            text=True,
            env=run_env,
            check=False,
        )

    try:
        # 1. Healthy deployment -> exit 0, all 7 lines [OK], zero secrets leaked
        r_ok = _run_doctor()
        assert r_ok.returncode == 0, f"STDOUT:\n{r_ok.stdout}\nSTDERR:\n{r_ok.stderr}"
        assert secret_pw not in r_ok.stdout
        assert secret_llm_key not in r_ok.stdout
        out_lines = r_ok.stdout.strip().splitlines()
        assert len(out_lines) == 7
        assert all(line.startswith("[OK]") for line in out_lines), out_lines
        assert "smartrss-20261208T120000Z.dump" in r_ok.stdout

        # 2. Version mismatch -> exit 1 + "upgrade pending"
        health_state["version"] = "1.0.0"
        r_ver = _run_doctor()
        assert r_ver.returncode == 1
        assert "upgrade pending" in r_ver.stdout
        health_state["version"] = checkout_ver

        # 3. Missing .env with pgdata + running containers (DP-04) -> exit 1 + make recover-env
        r_no_env = _run_doctor(tmp_path / "absent.env")
        assert r_no_env.returncode == 1
        assert "make recover-env" in r_no_env.stdout

        # 4. Insecure .env mode -> exit 1 + chmod 600
        env_file.chmod(0o644)
        r_mode = _run_doctor()
        assert r_mode.returncode == 1
        assert "chmod 600" in r_mode.stdout
        env_file.chmod(0o600)

        # 5. Stopped Compose service -> exit 1
        ps_file.write_text(
            "cid-db\tdb\trunning\tUp 2 hours (healthy)\n"
            "cid-api\tapi\trunning\tUp 2 hours (healthy)\n"
            "cid-worker\tworker\trunning\tUp 2 hours\n"
            "cid-web\tweb\texited\tExited (1) 2 minutes ago\n",
            encoding="utf-8",
        )
        r_svc = _run_doctor()
        assert r_svc.returncode == 1
        assert "web=exited" in r_svc.stdout
        _set_healthy_stubs()

        # 6. LLM health failure with sensitive error string -> exit 1 + redacted
        llm_file.write_text(
            json.dumps(
                {
                    "configured": True,
                    "runtime": "ollama",
                    "model_name": "qwen3.5:35b-a3b",
                    "status": "model_missing",
                    "effective_num_ctx": 8192,
                    "error": f"Bearer {secret_llm_key} rejected at http://user:{secret_pw}@host:11434",
                    "embedding": {
                        "configured": True,
                        "enabled": True,
                        "runtime": "ollama",
                        "model_name": "nomic-embed-text:latest",
                        "status": "ok",
                        "error": None,
                    },
                }
            ),
            encoding="utf-8",
        )
        r_llm = _run_doctor()
        assert r_llm.returncode == 1
        assert "chat=model_missing" in r_llm.stdout
        assert secret_llm_key not in r_llm.stdout
        assert secret_pw not in r_llm.stdout
        _set_healthy_stubs()

        # 7. Client host & CORS mismatch -> exit 1 naming both
        client_cfg.write_text(
            f"SMARTRSS_API_ORIGIN=http://wrong.lan:{port}\nSMARTRSS_CLIENT_PORT=4199\n",
            encoding="utf-8",
        )
        r_cli = _run_doctor()
        assert r_cli.returncode == 1
        assert "ALLOWED_HOSTS" in r_cli.stdout
        assert "CORS_ALLOW_ORIGINS" in r_cli.stdout
        client_cfg.write_text(
            f"SMARTRSS_API_ORIGIN=http://roswell.lan:{port}\nSMARTRSS_CLIENT_PORT=4180\n",
            encoding="utf-8",
        )

        # 8. Installed systemd unit inactive -> exit 1
        sys_file.write_text("inactive\n", encoding="utf-8")
        r_sys = _run_doctor()
        assert r_sys.returncode == 1
        assert "smartrss-client=inactive" in r_sys.stdout
        _set_healthy_stubs()

        # 9. Makefile targets (`make -n recover-env`, `make -n doctor`, and `make up` failure hint)
        r_mk_rec = subprocess.run(
            ["make", "-n", "recover-env"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
        )
        assert "./scripts/setup-server.sh --recover-env" in r_mk_rec.stdout
        r_mk_doc = subprocess.run(
            ["make", "-n", "doctor"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
        )
        assert "./scripts/doctor.sh" in r_mk_doc.stdout

        fail_bin = tmp_path / "fail-bin"
        fail_bin.mkdir()
        _make_executable(fail_bin / "docker", "#!/usr/bin/env bash\nexit 1\n")
        r_mk_up = subprocess.run(
            ["make", "up"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{fail_bin}:{os.environ.get('PATH', '')}"},
            check=False,
        )
        assert r_mk_up.returncode != 0
        assert "make doctor" in r_mk_up.stderr
    finally:
        srv.shutdown()
        srv.server_close()


def test_dp04_f1_f2_stale_oneoff_conflict_and_edge_paths(tmp_path: Path) -> None:
    """DP-04-F1 & DP-04-F2: skip one-off containers, prefer running over stopped, fail on
    same-service key disagreement (key names only), cross-check DATABASE_URL vs POSTGRES_PASSWORD,
    remove unverified .env when compose config fails, exclude db-test in both _render_env.py and
    setup-server.sh guard, derive POSTGRES_PASSWORD from DATABASE_URL, and use a clean env for
    verification."""
    import sys

    live_pw = "live-pg-secret-password-111"
    stale_pw = "stale-pg-secret-password-999"
    live_key = "sk-live-secret-key-aaa"
    stale_key = "sk-stale-secret-key-zzz"

    state_dir = tmp_path / "f1-state"
    state_dir.mkdir()
    ps_rows_file = state_dir / "ps_rows.txt"
    inspect_file = state_dir / "inspect.json"
    cfg_fail_flag = state_dir / "cfg_fail"
    cfg_env_log = state_dir / "cfg_env_keys.json"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_executable(
        bin_dir / "docker",
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ["compose", "version"]:
    print("Docker Compose version v5.7.2")
    raise SystemExit(0)
if args[:1] == ["info"]:
    print("Server Version: 29.10.0")
    raise SystemExit(0)
if args[:2] == ["volume", "inspect"]:
    print('[{{"Name":"smartrss_pgdata"}}]')
    raise SystemExit(0)
if args[:1] == ["ps"]:
    fmt = ""
    for idx, tok in enumerate(args):
        if tok == "--format" and idx + 1 < len(args):
            fmt = args[idx + 1]
    rows = Path({str(ps_rows_file)!r}).read_text(encoding="utf-8").splitlines()
    for row in rows:
        if not row.strip():
            continue
        svc, oneoff, cid = row.split("\\t")
        if "Label" in fmt:
            print(f"{{svc}}\\t{{oneoff}}\\t{{cid}}")
        else:
            print(cid)
    raise SystemExit(0)
if args[:1] == ["inspect"]:
    print(Path({str(inspect_file)!r}).read_text(encoding="utf-8"))
    raise SystemExit(0)
if args[:1] == ["compose"] and "config" in args:
    env_file = None
    for idx, tok in enumerate(args):
        if tok == "--env-file" and idx + 1 < len(args):
            env_file = Path(args[idx + 1])
    if env_file is not None:
        # Record environment variable keys seen by the verification compose config call
        Path({str(cfg_env_log)!r}).write_text(
            json.dumps(sorted(os.environ.keys())), encoding="utf-8"
        )
        if Path({str(cfg_fail_flag)!r}).exists():
            sys.stderr.write("compose config failed: invalid syntax\\n")
            raise SystemExit(1)
    parsed = {{}}
    if env_file and env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            parsed[k.strip()] = v.strip()
    out = {{
        "name": "smartrss",
        "volumes": {{"pgdata": {{"name": "smartrss_pgdata"}}}},
        "services": {{
            "db": {{
                "environment": {{
                    "POSTGRES_USER": parsed.get("POSTGRES_USER", "smartrss"),
                    "POSTGRES_PASSWORD": parsed.get("POSTGRES_PASSWORD", ""),
                    "POSTGRES_DB": parsed.get("POSTGRES_DB", "smartrss"),
                }}
            }},
            "api": {{
                "environment": {{
                    "DATABASE_URL": parsed.get("DATABASE_URL", ""),
                    "ALLOWED_HOSTS": parsed.get("ALLOWED_HOSTS", ""),
                    "LLM_API_KEY": parsed.get("LLM_API_KEY", ""),
                }}
            }},
        }},
    }}
    print(json.dumps(out))
    raise SystemExit(0)
raise SystemExit(0)
""",
    )

    script = str(REPO_ROOT / "scripts" / "setup-server.sh")
    mod = _load_render_env_module()
    base_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

    def _ctr(
        cid: str,
        svc: str,
        env_list: list[str],
        *,
        running: bool = True,
        oneoff: bool = False,
    ) -> dict[str, Any]:
        labels = {"com.docker.compose.project": "smartrss", "com.docker.compose.service": svc}
        if oneoff:
            labels["com.docker.compose.oneoff"] = "True"
        return {
            "Id": cid,
            "State": {"Running": running, "Status": "running" if running else "exited"},
            "Config": {"Labels": labels, "Env": env_list},
        }

    # 1. DP-04-F1(a) + DP-04-F2(b,d): live api + exited one-off api listed AFTER it with stale
    #    values + running db-test, plus ambient POSTGRES_PASSWORD/ALLOWED_HOSTS in parent env
    #    -> picks live api, excludes db-test, and passes a clean env to verification.
    ps_rows_file.write_text(
        "db\t\tcid-db\napi\t\tcid-api\napi\tTrue\tcid-api-oneoff\ndb-test\t\tcid-dbtest\n",
        "utf-8",
    )
    inspect_file.write_text(
        json.dumps(
            [
                _ctr(
                    "cid-db",
                    "db",
                    [
                        "POSTGRES_USER=smartrss",
                        f"POSTGRES_PASSWORD={live_pw}",
                        "POSTGRES_DB=smartrss",
                    ],
                    running=True,
                ),
                _ctr(
                    "cid-api",
                    "api",
                    [
                        f"DATABASE_URL=postgresql+psycopg://smartrss:{live_pw}@db:5432/smartrss",
                        "ALLOWED_HOSTS=localhost,roswell.lan:8080",
                        f"LLM_API_KEY={live_key}",
                    ],
                    running=True,
                ),
                _ctr(
                    "cid-api-oneoff",
                    "api",
                    [
                        f"DATABASE_URL=postgresql+psycopg://smartrss:{stale_pw}@db:5432/smartrss",
                        "ALLOWED_HOSTS=stale.invalid:8080",
                        f"LLM_API_KEY={stale_key}",
                    ],
                    running=False,
                    oneoff=True,
                ),
                _ctr(
                    "cid-dbtest",
                    "db-test",
                    [
                        "POSTGRES_USER=smartrss_test",
                        f"POSTGRES_PASSWORD={stale_pw}",
                        "POSTGRES_DB=smartrss_test",
                    ],
                    running=True,
                ),
            ]
        ),
        encoding="utf-8",
    )
    env_out1 = tmp_path / "oneoff.env"
    poisoned_env = {
        **base_env,
        "POSTGRES_PASSWORD": "ambient-poison-password",
        "ALLOWED_HOSTS": "ambient-poison.invalid",
    }
    r1 = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_out1)],
        capture_output=True,
        text=True,
        env=poisoned_env,
        check=False,
    )
    assert r1.returncode == 0, f"STDOUT:\n{r1.stdout}\nSTDERR:\n{r1.stderr}"
    assert "db-test" not in r1.stdout
    parsed1 = mod.parse_env_file(env_out1)
    assert parsed1["POSTGRES_PASSWORD"] == live_pw
    assert parsed1["ALLOWED_HOSTS"] == "localhost,roswell.lan:8080"
    assert parsed1["LLM_API_KEY"] == live_key
    assert live_pw not in r1.stdout and stale_pw not in r1.stdout
    seen_env_keys = json.loads(cfg_env_log.read_text(encoding="utf-8"))
    assert "POSTGRES_PASSWORD" not in seen_env_keys
    assert "ALLOWED_HOSTS" not in seen_env_keys

    # 2. DP-04-F1(b): running api preferred over stopped non-oneoff api listed after it
    ps_rows_file.write_text("db\t\tcid-db\napi\t\tcid-api\napi\t\tcid-api-old\n", "utf-8")
    inspect_file.write_text(
        json.dumps(
            [
                _ctr(
                    "cid-db",
                    "db",
                    [
                        "POSTGRES_USER=smartrss",
                        f"POSTGRES_PASSWORD={live_pw}",
                        "POSTGRES_DB=smartrss",
                    ],
                    running=True,
                ),
                _ctr(
                    "cid-api",
                    "api",
                    [
                        f"DATABASE_URL=postgresql+psycopg://smartrss:{live_pw}@db:5432/smartrss",
                        "ALLOWED_HOSTS=localhost,roswell.lan:8080",
                    ],
                    running=True,
                ),
                _ctr(
                    "cid-api-old",
                    "api",
                    [
                        f"DATABASE_URL=postgresql+psycopg://smartrss:{stale_pw}@db:5432/smartrss",
                        "ALLOWED_HOSTS=stopped-old.invalid",
                    ],
                    running=False,
                ),
            ]
        ),
        encoding="utf-8",
    )
    env_out2 = tmp_path / "prefer-running.env"
    r2 = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_out2)],
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    assert r2.returncode == 0, f"STDOUT:\n{r2.stdout}\nSTDERR:\n{r2.stderr}"
    assert mod.parse_env_file(env_out2)["ALLOWED_HOSTS"] == "localhost,roswell.lan:8080"

    # 3. DP-04-F1(c): two running containers for same service disagree -> exit 1, key names only
    inspect_file.write_text(
        json.dumps(
            [
                _ctr(
                    "cid-db",
                    "db",
                    [
                        "POSTGRES_USER=smartrss",
                        f"POSTGRES_PASSWORD={live_pw}",
                        "POSTGRES_DB=smartrss",
                    ],
                    running=True,
                ),
                _ctr(
                    "cid-api-1",
                    "api",
                    [
                        f"DATABASE_URL=postgresql+psycopg://smartrss:{live_pw}@db:5432/smartrss",
                        "ALLOWED_HOSTS=host-a.lan:8080",
                        f"LLM_API_KEY={live_key}",
                    ],
                    running=True,
                ),
                _ctr(
                    "cid-api-2",
                    "api",
                    [
                        f"DATABASE_URL=postgresql+psycopg://smartrss:{live_pw}@db:5432/smartrss",
                        "ALLOWED_HOSTS=host-b.lan:8080",
                        f"LLM_API_KEY={stale_key}",
                    ],
                    running=True,
                ),
            ]
        ),
        encoding="utf-8",
    )
    env_out3 = tmp_path / "conflict.env"
    r3 = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_out3)],
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    assert r3.returncode == 1
    assert not env_out3.exists()
    assert "api.ALLOWED_HOSTS" in r3.stderr
    assert "api.LLM_API_KEY" in r3.stderr
    assert live_key not in r3.stderr and stale_key not in r3.stderr
    assert "host-a.lan" not in r3.stderr and "host-b.lan" not in r3.stderr

    # 4. DP-04-F1(d): DATABASE_URL password disagrees with POSTGRES_PASSWORD -> exit 1, no secrets
    ps_rows_file.write_text("db\t\tcid-db\napi\t\tcid-api\n", "utf-8")
    inspect_file.write_text(
        json.dumps(
            [
                _ctr(
                    "cid-db",
                    "db",
                    [
                        "POSTGRES_USER=smartrss",
                        f"POSTGRES_PASSWORD={live_pw}",
                        "POSTGRES_DB=smartrss",
                    ],
                    running=True,
                ),
                _ctr(
                    "cid-api",
                    "api",
                    [
                        f"DATABASE_URL=postgresql+psycopg://smartrss:{stale_pw}@db:5432/smartrss",
                        "ALLOWED_HOSTS=localhost",
                    ],
                    running=True,
                ),
            ]
        ),
        encoding="utf-8",
    )
    env_out4 = tmp_path / "pw-mismatch.env"
    r4 = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_out4)],
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    assert r4.returncode == 1
    assert not env_out4.exists()
    assert "DATABASE_URL" in r4.stderr and "POSTGRES_PASSWORD" in r4.stderr
    assert live_pw not in r4.stderr and stale_pw not in r4.stderr

    # 5. DP-04-F2(a): compose config exits non-zero -> unverified file removed, exit 1
    inspect_file.write_text(
        json.dumps(
            [
                _ctr(
                    "cid-db",
                    "db",
                    [
                        "POSTGRES_USER=smartrss",
                        f"POSTGRES_PASSWORD={live_pw}",
                        "POSTGRES_DB=smartrss",
                    ],
                    running=True,
                ),
                _ctr(
                    "cid-api",
                    "api",
                    [f"DATABASE_URL=postgresql+psycopg://smartrss:{live_pw}@db:5432/smartrss"],
                    running=True,
                ),
            ]
        ),
        encoding="utf-8",
    )
    cfg_fail_flag.write_text("1", encoding="utf-8")
    env_out5 = tmp_path / "cfg-fail.env"
    r5 = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_out5)],
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    cfg_fail_flag.unlink()
    assert r5.returncode == 1
    assert not env_out5.exists()
    assert "removed unverified file" in r5.stderr

    # 6. DP-04-F2(b): db-test (and one-off api) excluded in BOTH setup-server.sh guard AND
    #    _render_env.py recover
    ps_rows_file.write_text("db-test\t\tcid-dbtest\napi\tTrue\tcid-api-oneoff\n", "utf-8")
    inspect_file.write_text(
        json.dumps(
            [
                _ctr(
                    "cid-dbtest",
                    "db-test",
                    [
                        "POSTGRES_USER=smartrss_test",
                        f"POSTGRES_PASSWORD={stale_pw}",
                        "POSTGRES_DB=smartrss_test",
                    ],
                    running=True,
                ),
                _ctr(
                    "cid-api-oneoff",
                    "api",
                    [f"DATABASE_URL=postgresql+psycopg://smartrss:{stale_pw}@db:5432/smartrss"],
                    running=False,
                    oneoff=True,
                ),
            ]
        ),
        encoding="utf-8",
    )
    env_out6 = tmp_path / "dbtest-only.env"
    r6_guard = subprocess.run(
        [script, "--non-interactive", "--env-file", str(env_out6), "--skip-pair"],
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    assert r6_guard.returncode == 1
    assert not env_out6.exists()
    assert "make recover-env" not in r6_guard.stderr

    r6_rec = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_out6)],
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    assert r6_rec.returncode == 1
    assert not env_out6.exists()
    assert "No SmartRSS db/api/worker containers found" in r6_rec.stderr

    # 7. DP-04-F2(c): derive POSTGRES_PASSWORD from DATABASE_URL when db container is absent
    derived_pw = "derived-url-pw-777"
    ps_rows_file.write_text("api\t\tcid-api\n", "utf-8")
    inspect_file.write_text(
        json.dumps(
            [
                _ctr(
                    "cid-api",
                    "api",
                    [
                        f"DATABASE_URL=postgresql+psycopg://smartrss:{derived_pw}@db:5432/smartrss",
                        "ALLOWED_HOSTS=localhost",
                    ],
                    running=True,
                )
            ]
        ),
        encoding="utf-8",
    )
    env_out7 = tmp_path / "derived-pw.env"
    r7 = subprocess.run(
        [script, "--recover-env", "--env-file", str(env_out7)],
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    assert r7.returncode == 0, f"STDOUT:\n{r7.stdout}\nSTDERR:\n{r7.stderr}"
    assert mod.parse_env_file(env_out7)["POSTGRES_PASSWORD"] == derived_pw
    assert derived_pw not in r7.stdout and derived_pw not in r7.stderr


def test_dp05_f1_f2_doctor_remaining_paths_and_stale_containers(tmp_path: Path) -> None:
    """DP-05-F1 & DP-05-F2: cover API unhealthy, API unreachable, .env missing (with & without
    containers, client absent), placeholder password, db-test exclusion, >7d backup warning,
    make setup failure hint, and ignoring exited one-off / stopped duplicate containers."""
    import socket
    import sys
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, HTTPServer

    pyproject_text = (REPO_ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    checkout_ver = next(
        line.split('"', 2)[1]
        for line in pyproject_text.splitlines()
        if line.strip().startswith('version = "')
    )

    health_state: dict[str, Any] = {
        "status": "ok",
        "db": "ok",
        "schema": "ok",
        "version": checkout_ver,
    }

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps(health_state).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    srv = HTTPServer(("127.0.0.1", 0), _HealthHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()

    # Reserve a definitely-closed port for unreachable API check
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]

    state_dir = tmp_path / "doc-f1-state"
    state_dir.mkdir()
    ps_file = state_dir / "ps.txt"
    ps_healthy = (
        "cid-db\tdb\trunning\tUp 2h (healthy)\t\n"
        "cid-api\tapi\trunning\tUp 2h (healthy)\t\n"
        "cid-worker\tworker\trunning\tUp 2h\t\n"
        "cid-web\tweb\trunning\tUp 2h\t\n"
    )
    ps_file.write_text(ps_healthy, encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_executable(
        bin_dir / "docker",
        f"""#!{sys.executable}
import json, sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ["compose", "version"]:
    print("Docker Compose version v5.7.2")
    raise SystemExit(0)
if args[:1] == ["info"]:
    print("Server Version: 29.10.0")
    raise SystemExit(0)
if args[:1] == ["compose"] and "config" in args:
    print('{{"name":"smartrss","volumes":{{"pgdata":{{"name":"smartrss_pgdata"}}}}}}')
    raise SystemExit(0)
if args[:2] == ["volume", "inspect"]:
    print('[{{"Name":"smartrss_pgdata"}}]')
    raise SystemExit(0)
if args[:1] == ["ps"]:
    sys.stdout.write(Path({str(ps_file)!r}).read_text(encoding="utf-8"))
    raise SystemExit(0)
if args[:1] == ["exec"] and "health" in args:
    print(json.dumps({{
        "configured": False,
        "runtime": "ollama",
        "model_name": "",
        "status": "unconfigured",
        "effective_num_ctx": 8192,
        "error": None,
        "embedding": {{
            "configured": False,
            "enabled": False,
            "status": "unconfigured",
            "model_name": "",
        }},
    }}))
    raise SystemExit(0)
raise SystemExit(0)
""",
    )
    _make_executable(bin_dir / "systemctl", "#!/usr/bin/env bash\nexit 0\n")

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    dump_file = backup_dir / "smartrss-20261201T000000Z.dump"
    dump_file.write_bytes(b"PGDMP-archive")

    env_file = tmp_path / "good.env"
    env_file.write_text(
        f"POSTGRES_USER=smartrss\n"
        f"POSTGRES_PASSWORD=strong-unique-pass-123\n"
        f"POSTGRES_DB=smartrss\n"
        f"LAN_PORT={port}\n"
        f"ALLOWED_HOSTS=localhost,localhost:{port},127.0.0.1,127.0.0.1:{port}\n"
        f"CORS_ALLOW_ORIGINS=http://localhost:{port},http://localhost:4180\n"
        f"WORKER_MODE=daemon\n"
        f"BACKUP_DIR={backup_dir}\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    absent_client_cfg = tmp_path / "no-client" / "config.env"
    run_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "XDG_CONFIG_HOME": str(tmp_path / "empty-xdg"),
    }
    doctor_script = str(REPO_ROOT / "scripts" / "doctor.sh")
    live_health_url = f"http://127.0.0.1:{port}/api/v1/health"

    def _run(ef: Path = env_file, hurl: str = live_health_url) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                doctor_script,
                "--env-file",
                str(ef),
                "--client-config",
                str(absent_client_cfg),
                "--health-url",
                hurl,
            ],
            capture_output=True,
            text=True,
            env=run_env,
            check=False,
        )

    def _line(stdout: str, check_name: str) -> str:
        for ln in stdout.splitlines():
            if f" {check_name}:" in ln:
                return ln
        raise AssertionError(f"Missing {check_name!r} line in:\n{stdout}")

    try:
        # 1. DP-05-F1(a): API unhealthy (schema behind) -> [FAIL] version: & exit 1
        health_state.update({"status": "degraded", "db": "ok", "schema": "behind"})
        r_unhealthy = _run()
        assert r_unhealthy.returncode == 1
        ver_ln = _line(r_unhealthy.stdout, "version")
        assert ver_ln.startswith("[FAIL]") and "schema=behind" in ver_ln
        health_state.update({"status": "ok", "db": "ok", "schema": "ok"})

        # 2. DP-05-F1(b): API unreachable -> [FAIL] version: & exit 1
        r_unreach = _run(hurl=f"http://127.0.0.1:{closed_port}/api/v1/health")
        assert r_unreach.returncode == 1
        ver_ln2 = _line(r_unreach.stdout, "version")
        assert ver_ln2.startswith("[FAIL]") and "running API=unreachable" in ver_ln2

        # 3. DP-05-F1(c): .env missing with pgdata + containers present (client absent so env is
        #    the sole failure) -> [FAIL] env: with make recover-env & exit 1
        r_missing_env = _run(ef=tmp_path / "missing.env")
        assert r_missing_env.returncode == 1
        env_ln = _line(r_missing_env.stdout, "env")
        assert env_ln.startswith("[FAIL]") and "make recover-env" in env_ln

        # 4. DP-05-F1(d): placeholder password -> [FAIL] env: & exit 1
        placeholder_env = tmp_path / "placeholder.env"
        placeholder_env.write_text(
            f"POSTGRES_PASSWORD=change-me-to-a-strong-password\n"
            f"LAN_PORT={port}\n"
            f"WORKER_MODE=daemon\n"
            f"BACKUP_DIR={backup_dir}\n",
            encoding="utf-8",
        )
        placeholder_env.chmod(0o600)
        r_ph = _run(ef=placeholder_env)
        assert r_ph.returncode == 1
        env_ln_ph = _line(r_ph.stdout, "env")
        assert env_ln_ph.startswith("[FAIL]") and "placeholder POSTGRES_PASSWORD" in env_ln_ph

        # 5. DP-05-F1(e) & DP-05-F2: db-test, exited one-off containers (both api and eval-hhem),
        #    and a stopped non-oneoff duplicate api listed AFTER running api are all ignored
        #    -> exit 0, containers=4, api=running, no db-test/eval-hhem shown
        ps_file.write_text(
            ps_healthy
            + "cid-dbtest\tdb-test\trunning\tUp 1m (healthy)\t\n"
            + "cid-api-oneoff\tapi\texited\tExited (1) 5m ago\tTrue\n"
            + "cid-eval-oneoff\teval-hhem\texited\tExited (0) 2m ago\tTrue\n"
            + "cid-api-stopped\tapi\texited\tExited (0) 1d ago\tFalse\n",
            encoding="utf-8",
        )
        r_stale = _run()
        assert r_stale.returncode == 0, f"STDOUT:\n{r_stale.stdout}\nSTDERR:\n{r_stale.stderr}"
        assert "containers=4" in _line(r_stale.stdout, "env")
        comp_ln = _line(r_stale.stdout, "compose")
        assert comp_ln.startswith("[OK]") and "api=running" in comp_ln
        assert "db-test" not in comp_ln
        assert "eval-hhem" not in comp_ln
        ps_file.write_text(ps_healthy, encoding="utf-8")

        # 6. DP-05-F1(f): backup older than 7 days -> [WARN] backup: with >7d old
        old_ts = time.time() - (10 * 86400)
        os.utime(dump_file, (old_ts, old_ts))
        r_old_bk = _run()
        assert r_old_bk.returncode == 0
        bk_ln = _line(r_old_bk.stdout, "backup")
        assert bk_ln.startswith("[WARN]") and ">7d old" in bk_ln

        # 7. DP-05-F1(g): make setup / setup-server.sh health-check failure prints `make doctor`
        r_setup_fail = subprocess.run(
            [
                str(REPO_ROOT / "scripts" / "setup-server.sh"),
                "--non-interactive",
                "--env-file",
                str(env_file),
                "--skip-pair",
            ],
            capture_output=True,
            text=True,
            env={
                **run_env,
                "SETUP_HEALTH_URL": f"http://127.0.0.1:{closed_port}/api/v1/health",
                "SETUP_HEALTH_TIMEOUT_SECONDS": "0.1",
            },
            check=False,
        )
        assert r_setup_fail.returncode == 1
        assert "make doctor" in r_setup_fail.stderr
    finally:
        srv.shutdown()
        srv.server_close()
