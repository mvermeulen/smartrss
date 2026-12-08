#!/usr/bin/env python3
"""Read-only SmartRSS deployment status checker (`make doctor`, DP-05).

Prints one concise line per check and exits non-zero if any check fails:
  1. Checkout version (`git describe` / `pyproject.toml`) vs running API `/api/v1/health`
  2. `.env` presence, permissions, placeholder password, `pgdata` volume & project containers
  3. Compose service states (`db`, `api`, `worker`, `web`, optional `eval-hhem`)
  4. User systemd units (`smartrss-client`, `smartrss-whisper`, `smartrss-worker.timer`)
  5. `smartrss llm health` in one line
  6. Client `SMARTRSS_API_ORIGIN` vs server `ALLOWED_HOSTS` and `CORS_ALLOW_ORIGINS`
  7. Age of the newest file in `BACKUP_DIR`

Strictly read-only; never prints secrets.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent


def _load_render_env() -> Any:
    spec = importlib.util.spec_from_file_location("_render_env", _SCRIPTS_DIR / "_render_env.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _read_pyproject_version(repo_root: Path) -> str:
    pyproject = repo_root / "backend" / "pyproject.toml"
    if not pyproject.is_file():
        return ""
    for line in pyproject.read_text(encoding="utf-8").splitlines():
        m = re.match(r'^\s*version\s*=\s*"([^"]+)"\s*$', line)
        if m:
            return m.group(1).strip()
    return ""


def _read_git_describe(repo_root: Path) -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        return ""
    try:
        proc = subprocess.run(  # noqa: S603
            [git_bin, "-C", str(repo_root), "describe", "--tags", "--always", "--dirty"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:  # noqa: BLE001, S110
        pass
    return ""


def _redact_text(text: str) -> str:
    """Strip accidental URL credentials or bearer tokens from error strings."""
    cleaned = re.sub(r"://[^/\s@]+@", "://<redacted>@", text)
    cleaned = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer <redacted>", cleaned)
    return " ".join(cleaned.split())


def _format_age(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m"
    hours = mins // 60
    rem_mins = mins % 60
    if hours < 48:
        return f"{hours}h {rem_mins}m" if rem_mins else f"{hours}h"
    days = hours // 24
    rem_hours = hours % 24
    return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"


def _fetch_api_health(url: str) -> tuple[dict[str, Any] | None, str | None]:
    req = urllib.request.Request(url, method="GET")  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8", errors="replace")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                return None, "unexpected non-object health payload"
            if resp.status != 200:
                return payload, f"HTTP {resp.status}"
            return payload, None
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
            if isinstance(body, dict):
                return body, f"HTTP {exc.code}"
        except Exception:  # noqa: BLE001, S110
            pass
        return None, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return None, _redact_text(str(exc))


def _query_project_containers(project: str) -> tuple[bool, dict[str, dict[str, str]], str]:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False, {}, "docker command not found"
    try:
        proc = subprocess.run(  # noqa: S603
            [
                docker_bin,
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--format",
                '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.State}}\t'
                '{{.Status}}\t{{.Label "com.docker.compose.oneoff"}}',
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception as exc:  # noqa: BLE001
        return False, {}, _redact_text(str(exc))
    if proc.returncode != 0:
        return False, {}, _redact_text(proc.stderr.strip() or "docker ps failed")
    services: dict[str, dict[str, str]] = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        cid, svc, state, status = (
            parts[0].strip(),
            parts[1].strip(),
            parts[2].strip(),
            parts[3].strip(),
        )
        oneoff = parts[4].strip().lower() if len(parts) >= 5 else ""
        if not svc or svc == "db-test" or oneoff == "true":
            continue
        existing = services.get(svc)
        # Prefer a running container over a stopped/exited duplicate (DP-05-F2)
        if existing is not None and existing["state"] == "running" and state != "running":
            continue
        services[svc] = {"id": cid, "state": state, "status": status}
    return True, services, ""


def _resolve_pgdata_volume(repo_root: Path, project: str) -> str:
    compose_file = repo_root / "docker-compose.yml"
    docker_bin = shutil.which("docker")
    if compose_file.is_file() and docker_bin:
        try:
            proc = subprocess.run(  # noqa: S603
                [docker_bin, "compose", "-f", str(compose_file), "config", "--format", "json"],
                capture_output=True,
                text=True,
                env={**os.environ, "POSTGRES_PASSWORD": "probe-only"},
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                data = json.loads(proc.stdout)
                vol = (data.get("volumes") or {}).get("pgdata") or {}
                name = str(vol.get("name") or "").strip()
                if name:
                    return name
        except Exception:  # noqa: BLE001, S110
            pass
    return f"{project}_pgdata"


def _volume_exists(vol_name: str) -> bool | None:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return None
    try:
        proc = subprocess.run(  # noqa: S603
            [docker_bin, "volume", "inspect", vol_name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except Exception:  # noqa: BLE001
        return None


def _check_systemd_unit(unit: str, systemd_user_dir: Path) -> tuple[bool, str]:
    """Return (installed, state) for a user systemd unit."""
    systemctl_bin = shutil.which("systemctl") or "systemctl"
    installed = (systemd_user_dir / unit).is_file()
    if not installed:
        try:
            proc = subprocess.run(  # noqa: S603
                [systemctl_bin, "--user", "list-unit-files", unit, "--no-legend"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and any(
                line.split()[0] == unit for line in proc.stdout.splitlines() if line.strip()
            ):
                installed = True
        except Exception:  # noqa: BLE001, S110
            pass
    if not installed:
        return False, "not installed"
    try:
        proc = subprocess.run(  # noqa: S603
            [systemctl_bin, "--user", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        state = (proc.stdout or proc.stderr or "").strip().splitlines()
        return True, (state[0] if state else "unknown")
    except Exception:  # noqa: BLE001
        return True, "unknown"


def run_doctor(
    *,
    repo_root: Path,
    env_file: Path,
    client_config: Path,
    health_url_override: str | None = None,
    systemd_user_dir: Path | None = None,
) -> tuple[int, list[str]]:
    render_env = _load_render_env()
    lines: list[str] = []
    failed = False

    def emit(level: str, check: str, detail: str) -> None:
        nonlocal failed
        if level == "FAIL":
            failed = True
        tag = f"[{level}]"
        lines.append(f"{tag:<6} {check}: {detail}")

    # Parse .env metadata (strictly non-secret)
    env_exists = env_file.is_file()
    env_data: dict[str, str] = {}
    env_meta: dict[str, Any] = {}
    if env_exists:
        env_data = render_env.parse_env_file(env_file)
        env_meta = render_env.inspect_env_file(env_file)

    lan_port = int(env_meta.get("lan_port") or 8080)
    worker_mode = str(env_meta.get("worker_mode") or "daemon")

    project = render_env.resolve_compose_project_name(repo_root)
    pgdata_vol = _resolve_pgdata_volume(repo_root, project)
    pgdata_present = _volume_exists(pgdata_vol)
    docker_ok, containers, docker_err = _query_project_containers(project)

    # 1. Version: checkout vs running API
    git_desc = _read_git_describe(repo_root)
    pyproject_ver = _read_pyproject_version(repo_root)
    checkout_ver = pyproject_ver or git_desc.lstrip("v").split("-", 1)[0]
    checkout_label = git_desc or (f"v{pyproject_ver}" if pyproject_ver else "unknown")
    health_url = health_url_override or f"http://127.0.0.1:{lan_port}/api/v1/health"
    health_payload, health_err = _fetch_api_health(health_url)
    if health_payload is None:
        emit(
            "FAIL",
            "version",
            f"checkout={checkout_label}"
            + (f" ({checkout_ver})" if checkout_ver and checkout_ver not in checkout_label else "")
            + f", running API=unreachable ({health_url}: {health_err})",
        )
    else:
        api_ver = str(health_payload.get("version") or "unknown")
        api_status = str(health_payload.get("status") or "unknown")
        db_status = str(health_payload.get("db") or "unknown")
        schema_status = str(health_payload.get("schema") or "unknown")
        if api_status != "ok" or db_status != "ok" or schema_status != "ok":
            emit(
                "FAIL",
                "version",
                f"checkout={checkout_label}, running API={api_ver} "
                f"(status={api_status}, db={db_status}, schema={schema_status})",
            )
        elif checkout_ver and api_ver != checkout_ver:
            emit(
                "FAIL",
                "version",
                f"checkout={checkout_label} ({checkout_ver}), running API={api_ver} "
                "— upgrade pending (run 'make up')",
            )
        else:
            emit(
                "OK",
                "version",
                f"checkout={checkout_label}, running API={api_ver} "
                f"(status={api_status}, db={db_status}, schema={schema_status})",
            )

    # 2. .env, mode, pgdata volume, project containers (DP-04 case)
    pgdata_str = (
        "present"
        if pgdata_present is True
        else ("absent" if pgdata_present is False else "unknown")
    )
    ctr_count = len(containers)
    if not env_exists:
        if pgdata_present is True and ctr_count > 0:
            emit(
                "FAIL",
                "env",
                f"{env_file.name} missing, pgdata={pgdata_vol} (present), "
                f"{ctr_count} project container(s) found — run 'make recover-env'",
            )
        elif pgdata_present is True:
            emit(
                "FAIL",
                "env",
                f"{env_file.name} missing, pgdata={pgdata_vol} (present), 0 containers "
                "— restore previous .env or backups/",
            )
        else:
            emit(
                "FAIL",
                "env",
                f"{env_file.name} missing, pgdata={pgdata_vol} ({pgdata_str}), "
                f"containers={ctr_count} — run 'make setup'",
            )
    else:
        mode_octal = str(env_meta.get("mode_octal") or "????")
        problems: list[str] = []
        if env_meta.get("insecure_permissions"):
            problems.append(f"insecure mode {mode_octal} — run 'chmod 600 {env_file}'")
        if env_meta.get("placeholder_password"):
            problems.append("placeholder POSTGRES_PASSWORD")
        if problems:
            emit(
                "FAIL",
                "env",
                f"{env_file.name} present (mode={mode_octal}; {'; '.join(problems)}), "
                f"pgdata={pgdata_str}, containers={ctr_count}",
            )
        else:
            emit(
                "OK",
                "env",
                f"{env_file.name} present (mode={mode_octal}), "
                f"pgdata={pgdata_str}, containers={ctr_count}",
            )

    # 3. Compose service states
    if not docker_ok:
        emit("FAIL", "compose", f"cannot inspect containers ({docker_err})")
    else:
        required_svcs = ["db", "api", "web"]
        if worker_mode == "daemon":
            required_svcs.insert(2, "worker")
        shown_svcs = list(required_svcs)
        for opt_svc in ("worker", "eval-hhem"):
            if opt_svc in containers and opt_svc not in shown_svcs:
                shown_svcs.append(opt_svc)
        svc_parts: list[str] = []
        svc_bad = False
        for svc in shown_svcs:
            info = containers.get(svc)
            if info is None:
                svc_parts.append(f"{svc}=absent")
                if svc in required_svcs:
                    svc_bad = True
            else:
                state = info["state"]
                status_text = info["status"]
                unhealthy = "unhealthy" in status_text.lower()
                label = f"{state} ({status_text})" if status_text else state
                svc_parts.append(f"{svc}={label}")
                if svc in required_svcs and (state != "running" or unhealthy):
                    svc_bad = True
        emit("FAIL" if svc_bad else "OK", "compose", ", ".join(svc_parts))

    # 4. User systemd units (smartrss-client, smartrss-whisper, smartrss-worker.timer)
    if not shutil.which("systemctl"):
        emit("INFO", "systemd", "systemctl not available")
    else:
        xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        unit_dir = systemd_user_dir or (xdg_cfg / "systemd" / "user")
        transcriber_configured = bool(env_data.get("TRANSCRIBER_BASE_URL", "").strip())
        unit_parts: list[str] = []
        unit_bad = False

        c_inst, c_state = _check_systemd_unit("smartrss-client.service", unit_dir)
        unit_parts.append(f"smartrss-client={c_state}")
        if c_inst and c_state != "active":
            unit_bad = True

        w_inst, w_state = _check_systemd_unit("smartrss-whisper.service", unit_dir)
        unit_parts.append(f"smartrss-whisper={w_state}")
        if w_inst and (w_state == "failed" or (transcriber_configured and w_state != "active")):
            unit_bad = True

        t_inst, t_state = _check_systemd_unit("smartrss-worker.timer", unit_dir)
        unit_parts.append(f"smartrss-worker.timer={t_state}")
        if t_inst and t_state != "active":
            unit_bad = True
        elif worker_mode == "cron" and not t_inst:
            # Check crontab fallback before flagging unscheduled cron worker
            has_cron = False
            crontab_bin = shutil.which("crontab")
            if crontab_bin:
                try:
                    cproc = subprocess.run(  # noqa: S603
                        [crontab_bin, "-l"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    if cproc.returncode == 0 and "smartrss worker run-once" in cproc.stdout:
                        has_cron = True
                except Exception:  # noqa: BLE001, S110
                    pass
            if not has_cron:
                unit_parts.append("cron-worker=unscheduled")
                unit_bad = True

        emit("FAIL" if unit_bad else "OK", "systemd", ", ".join(unit_parts))

    # 5. `smartrss llm health` in one line
    api_info = containers.get("api")
    docker_bin = shutil.which("docker")
    if not docker_ok or not docker_bin or not api_info or api_info.get("state") != "running":
        emit("FAIL", "llm", "skipped (api container not running)")
    else:
        try:
            lproc = subprocess.run(  # noqa: S603
                [docker_bin, "exec", api_info["id"], "smartrss", "llm", "health", "--json"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            llm_json_raw = (lproc.stdout or "").strip()
            llm_payload = json.loads(llm_json_raw) if llm_json_raw else None
        except Exception as exc:  # noqa: BLE001
            llm_payload = None
            lproc = None
            llm_exc = _redact_text(str(exc))
        else:
            llm_exc = ""

        if not isinstance(llm_payload, dict):
            err_msg = llm_exc or (
                _redact_text(lproc.stderr.strip()) if lproc and lproc.stderr else "no JSON output"
            )
            emit("FAIL", "llm", f"health check failed ({err_msg})")
        else:
            chat_status = str(llm_payload.get("status") or "unknown")
            chat_model = str(llm_payload.get("model_name") or "")
            chat_ctx = llm_payload.get("effective_num_ctx")
            chat_err = _redact_text(str(llm_payload.get("error") or ""))
            emb = llm_payload.get("embedding") or {}
            emb_status = str(emb.get("status") or "unknown")
            emb_model = str(emb.get("model_name") or "disabled")
            emb_enabled = bool(emb.get("enabled", True))
            emb_err = _redact_text(str(emb.get("error") or ""))

            if not llm_payload.get("configured", True) or chat_status == "unconfigured":
                emit("OK", "llm", "disabled (LLM_BASE_URL not set)")
            else:
                chat_desc = f"chat={chat_status}"
                if chat_model:
                    chat_desc += f" ({chat_model}" + (f"@{chat_ctx}" if chat_ctx else "") + ")"
                if chat_err:
                    chat_desc += f" [{chat_err}]"
                emb_desc = f"embed={emb_status} ({emb_model})"
                if emb_err:
                    emb_desc += f" [{emb_err}]"
                llm_ok = chat_status == "ok" and (
                    not emb_enabled or emb_status in ("ok", "disabled", "unconfigured")
                )
                emit("OK" if llm_ok else "FAIL", "llm", f"{chat_desc}, {emb_desc}")

    # 6. Client SMARTRSS_API_ORIGIN vs ALLOWED_HOSTS and CORS_ALLOW_ORIGINS
    if not client_config.is_file():
        emit("INFO", "client", f"not installed on this host ({client_config} absent)")
    else:
        cli_data = render_env.parse_env_file(client_config)
        api_origin = cli_data.get("SMARTRSS_API_ORIGIN", "").strip()
        client_port = cli_data.get("SMARTRSS_CLIENT_PORT", "4180").strip() or "4180"
        client_origin = f"http://localhost:{client_port}"
        if not api_origin:
            emit("FAIL", "client", f"SMARTRSS_API_ORIGIN is empty in {client_config}")
        elif not env_exists:
            emit(
                "FAIL",
                "client",
                f"api_origin={api_origin} "
                "(cannot check ALLOWED_HOSTS/CORS_ALLOW_ORIGINS: .env missing)",
            )
        else:
            parsed = urllib.parse.urlsplit(api_origin)
            api_netloc = (parsed.netloc or "").lower()
            api_host = (parsed.hostname or "").lower()
            allowed_set = {
                h.strip().lower() for h in env_data.get("ALLOWED_HOSTS", "").split(",") if h.strip()
            }
            cors_set = {
                o.strip().lower()
                for o in env_data.get("CORS_ALLOW_ORIGINS", "").split(",")
                if o.strip()
            }
            host_ok = bool(api_netloc) and (
                api_netloc in allowed_set or (parsed.port is None and api_host in allowed_set)
            )
            cors_ok = client_origin.lower() in cors_set
            issues: list[str] = []
            if not host_ok:
                issues.append(f"'{api_netloc or api_origin}' not in ALLOWED_HOSTS")
            if not cors_ok:
                issues.append(f"'{client_origin}' not in CORS_ALLOW_ORIGINS")
            if issues:
                emit("FAIL", "client", f"api_origin={api_origin} — {'; '.join(issues)}")
            else:
                emit(
                    "OK",
                    "client",
                    f"api_origin={api_origin} "
                    f"(host in ALLOWED_HOSTS, {client_origin} in CORS_ALLOW_ORIGINS)",
                )

    # 7. Age of newest file in BACKUP_DIR
    backup_raw = env_data.get("BACKUP_DIR", "").strip() or "./backups"
    backup_dir = Path(backup_raw)
    if not backup_dir.is_absolute():
        backup_dir = (repo_root / backup_dir).resolve()
    newest_file: Path | None = None
    newest_mtime = -1.0
    if backup_dir.is_dir():
        try:
            for entry in backup_dir.iterdir():
                if not entry.is_file() or entry.name.endswith(".tmp"):
                    continue
                st = entry.stat()
                if st.st_size > 0 and st.st_mtime > newest_mtime:
                    newest_mtime = st.st_mtime
                    newest_file = entry
        except OSError:
            newest_file = None

    if newest_file is None:
        emit("WARN", "backup", f"no backup files found in {backup_dir} (run 'make backup')")
    else:
        age_secs = max(0.0, time.time() - newest_mtime)
        age_str = _format_age(age_secs)
        if age_secs > 7 * 86400:
            emit(
                "WARN",
                "backup",
                f"newest={newest_file.name} ({age_str} ago, >7d old — run 'make backup') "
                f"in {backup_dir}",
            )
        else:
            emit("OK", "backup", f"newest={newest_file.name} ({age_str} ago) in {backup_dir}")

    return (1 if failed else 0), lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SmartRSS read-only deployment doctor (DP-05)")
    parser.add_argument("--repo-root", default=str(_SCRIPTS_DIR.parent))
    parser.add_argument("--env-file", default="")
    parser.add_argument("--client-config", default="")
    parser.add_argument("--health-url", default="")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    env_file = Path(args.env_file) if args.env_file else (repo_root / ".env")
    xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    client_config = (
        Path(args.client_config)
        if args.client_config
        else (xdg_cfg / "smartrss-client" / "config.env")
    )

    rc, lines = run_doctor(
        repo_root=repo_root,
        env_file=env_file,
        client_config=client_config,
        health_url_override=args.health_url or None,
    )
    for line in lines:
        print(line)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
