#!/usr/bin/env python3
"""Secret-safe .env generator, non-secret .env inspector, and systemd unit renderer (1d-ops).

- Generates POSTGRES_PASSWORD strictly in-process (`secrets.token_urlsafe(32)`) so secrets never
  appear in process argv, shell history, or stdout/stderr (S3).
- Writes `.env` atomically at mode 0600 using `O_EXCL` + `fsync` + `os.link()` (O-09) so an
  existing `.env` can never be overwritten even under concurrent invocations.
- Inspects existing `.env` files via pure line parsing (never `source`d as shell code).
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

PLACEHOLDER_PASSWORD = "change-me-to-a-strong-password"  # noqa: S105
PRESERVED_EXIT_CODE = 10

_VALID_HOST_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})

GPU_TIER_MIN_GIB: dict[int, float] = {16: 15.0, 32: 30.0, 96: 90.0}
DEFAULT_CATALOG_PATH = (
    Path(__file__).resolve().parent.parent / "backend" / "src" / "smartrss" / "llm" / "catalog.yaml"
)


def validate_gpu_budget_gib(raw: str | float | None) -> float | None:
    """Validate optional --gpu-budget-gib in [4.0, 512.0] (1k §9.4)."""
    if raw is None:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        try:
            val = float(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid --gpu-budget-gib {raw!r}: expected a number") from exc
    else:
        val = float(raw)
    if not (4.0 <= val <= 512.0):
        raise ValueError(f"--gpu-budget-gib must be between 4.0 and 512.0, got {val}")
    return round(val, 2)


def select_gpu_tier_stdlib(gpu_budget_gib: float | None) -> int | None:
    """Map GPU memory budget in GiB to catalog tier {16, 32, 96} or None (< 15.0 GiB, MC-02)."""
    if gpu_budget_gib is None or gpu_budget_gib < GPU_TIER_MIN_GIB[16]:
        return None
    if gpu_budget_gib >= GPU_TIER_MIN_GIB[96]:
        return 96
    if gpu_budget_gib >= GPU_TIER_MIN_GIB[32]:
        return 32
    return 16


def _unquote_yaml_scalar(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def load_catalog_presets_stdlib(
    catalog_path: Path = DEFAULT_CATALOG_PATH,
) -> dict[int, dict[str, Any]]:
    """Stdlib-only parser for the `presets:` section of backend/src/smartrss/llm/catalog.yaml."""
    text = catalog_path.read_text(encoding="utf-8")
    in_presets = False
    presets: dict[int, dict[str, Any]] = {}
    current: dict[str, Any] | None = None

    def _flush(item: dict[str, Any] | None) -> None:
        if item and "tier_gib" in item:
            presets[int(item["tier_gib"])] = item

    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        if indent == 0:
            if stripped == "presets:":
                in_presets = True
                continue
            if in_presets:
                _flush(current)
                current = None
                break
            continue
        if not in_presets:
            continue
        if stripped.startswith("- "):
            _flush(current)
            current = {}
            stripped = stripped[2:].strip()
        if current is None or ":" not in stripped:
            continue
        key, raw_val = stripped.split(":", 1)
        key = key.strip()
        val_s = _unquote_yaml_scalar(raw_val)
        if key in ("tier_gib", "recommended_num_ctx"):
            current[key] = int(val_s)
        elif key == "min_budget_gib":
            current[key] = float(val_s)
        elif key == "provisional":
            current[key] = val_s.lower() == "true"
        else:
            current[key] = val_s

    _flush(current)
    return presets


def _parse_vram_value_to_gib(val: Any, unit: str = "") -> float | None:
    if isinstance(val, dict):
        return _parse_vram_value_to_gib(val.get("value"), str(val.get("unit") or unit))
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    u = unit.strip().lower()
    if u in ("b", "byte", "bytes"):
        return num / float(2**30)
    if u in ("kb", "kib"):
        return num / float(2**20)
    if u in ("mb", "mib"):
        return num / 1024.0
    if u in ("gb", "gib"):
        return num
    # Heuristic fallback: raw bytes vs MiB
    if num > 1_000_000:
        return num / float(2**30)
    return num / 1024.0


def detect_host_gpu_gib(
    *,
    sysfs_root: Path = Path("/sys/class/drm"),
    run_cmd: Callable[..., Any] = subprocess.run,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> tuple[float | None, str]:
    """Detect largest single GPU VRAM in GiB (zero sudo; parity with 2604/query_gpu.sh)."""
    # 1. nvidia-smi (MiB per GPU -> max single card)
    if which_fn("nvidia-smi"):
        try:
            proc = run_cmd(
                ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                max_mib = 0.0
                for line in proc.stdout.splitlines():
                    with contextlib.suppress(ValueError):
                        val = float(line.strip())
                        if val > max_mib:
                            max_mib = val
                gib = round(max_mib / 1024.0, 2)
                if gib >= 4.0:
                    return gib, "nvidia-smi"
        except Exception:  # noqa: BLE001, S110
            pass

    # 2. amd-smi (JSON static --vram -> max single card)
    if which_fn("amd-smi"):
        try:
            proc = run_cmd(
                ["amd-smi", "static", "--vram", "--json"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                parsed = json.loads(proc.stdout)
                items = (
                    parsed.get("gpu_data", [])
                    if isinstance(parsed, dict)
                    else (parsed if isinstance(parsed, list) else [])
                )
                max_gib = 0.0
                for gpu in items:
                    if not isinstance(gpu, dict):
                        continue
                    vram = gpu.get("vram") if isinstance(gpu.get("vram"), dict) else {}
                    g = _parse_vram_value_to_gib(vram.get("size"))
                    if g is not None and g > max_gib:
                        max_gib = g
                gib = round(max_gib, 2)
                if gib >= 4.0:
                    return gib, "amd-smi"
        except Exception:  # noqa: BLE001, S110
            pass

    # 3. rocm-smi (--showmeminfo vram --json -> max single card)
    if which_fn("rocm-smi"):
        try:
            proc = run_cmd(
                ["rocm-smi", "--showmeminfo", "vram", "--json"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, dict):
                    max_gib = 0.0
                    for card_info in parsed.values():
                        if not isinstance(card_info, dict):
                            continue
                        raw_b = card_info.get("VRAM Total Memory (B)")
                        g = _parse_vram_value_to_gib(raw_b, "B")
                        if g is not None and g > max_gib:
                            max_gib = g
                    gib = round(max_gib, 2)
                    if gib >= 4.0:
                        return gib, "rocm-smi"
        except Exception:  # noqa: BLE001, S110
            pass

    # 4. Linux DRM sysfs fallback (largest single card, MC-03-F1)
    max_bytes = 0
    try:
        if sysfs_root.is_dir():
            for path in sorted(sysfs_root.glob("card*/device/mem_info_vram_total")):
                try:
                    val = int(path.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    continue
                if val > max_bytes:
                    max_bytes = val
    except OSError:
        max_bytes = 0
    if max_bytes > 0:
        gib = round(max_bytes / float(2**30), 2)
        if gib >= 4.0:
            return gib, "sysfs"

    return None, "none"


def validate_host_token(raw: str) -> str:
    """Validate a LAN hostname or IPv4 token (no scheme, whitespace, slash, comma, or control)."""
    token = raw.strip()
    if not token:
        raise ValueError("LAN host cannot be empty")
    if "://" in token or "/" in token or "," in token:
        raise ValueError(
            f"Invalid LAN host {raw!r}: provide a bare hostname or IP (no scheme/path)"
        )
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise ValueError(f"Invalid LAN host {raw!r}: contains whitespace or control characters")
    if not _VALID_HOST_RE.match(token):
        raise ValueError(f"Invalid LAN host {raw!r}: contains unsupported characters")
    if ":" in token:
        # Reject host:port (port is configured via --lan-port) unless valid bare IPv6 literal
        try:
            ipaddress.IPv6Address(token.strip("[]"))
        except ValueError as exc:
            raise ValueError(
                f"Invalid LAN host {raw!r}: omit port (use --lan-port instead)"
            ) from exc
    return token


def validate_cidrs(raw: str) -> str:
    """Validate comma-separated CIDR blocks via ipaddress.ip_network."""
    cleaned_items: list[str] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError as exc:
            raise ValueError(f"Invalid CIDR {item!r}: {exc}") from exc
        cleaned_items.append(str(net))
    return ",".join(cleaned_items)


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def compute_host_lists(
    *,
    lan_hosts: list[str],
    detected_ipv4: str | None,
    mdns_host: str | None,
    lan_port: int,
) -> tuple[str, list[str], list[str]]:
    """Return (primary_lan_host, allowed_hosts, cors_allow_origins) per O-07 rules."""
    validated_explicit = [validate_host_token(h) for h in lan_hosts]
    validated_ipv4 = validate_host_token(detected_ipv4) if detected_ipv4 else None
    validated_mdns = validate_host_token(mdns_host) if mdns_host else None

    if validated_explicit:
        primary_host = validated_explicit[0]
        extra_hosts = list(validated_explicit)
    elif validated_ipv4:
        primary_host = validated_ipv4
        extra_hosts = [validated_ipv4]
        if validated_mdns:
            extra_hosts.append(validated_mdns)
    else:
        primary_host = "localhost"
        extra_hosts = [validated_mdns] if validated_mdns else []

    allowed: list[str] = [
        "localhost",
        f"localhost:{lan_port}",
        "127.0.0.1",
        f"127.0.0.1:{lan_port}",
    ]
    cors: list[str] = [
        f"http://localhost:{lan_port}",
        "http://localhost:4180",
    ]
    for host in extra_hosts:
        allowed.append(host)
        allowed.append(f"{host}:{lan_port}")
        cors.append(f"http://{host}:{lan_port}")

    return primary_host, _dedupe(allowed), _dedupe(cors)


def render_env_content(
    template_text: str,
    *,
    postgres_password: str,
    lan_port: int,
    allowed_hosts: list[str],
    cors_allow_origins: list[str],
    ssrf_blocked_cidrs: str,
    worker_mode: str,
    llm_gpu_budget_gib: float | None = None,
    llm_chat_model: str | None = None,
    llm_num_ctx: int | None = None,
) -> str:
    """Substitute target keys in .env.example while preserving comments and defaults."""
    postgres_user = "smartrss"
    postgres_db = "smartrss"
    for line in template_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("POSTGRES_USER="):
            postgres_user = stripped.split("=", 1)[1].strip() or "smartrss"
        elif stripped.startswith("POSTGRES_DB="):
            postgres_db = stripped.split("=", 1)[1].strip() or "smartrss"

    updates: dict[str, str] = {
        "POSTGRES_PASSWORD": postgres_password,
        "DATABASE_URL": (
            f"postgresql+psycopg://{postgres_user}:{postgres_password}@db:5432/{postgres_db}"
        ),
        "LAN_PORT": str(lan_port),
        "ALLOWED_HOSTS": ",".join(allowed_hosts),
        "CORS_ALLOW_ORIGINS": ",".join(cors_allow_origins),
        "SSRF_BLOCKED_CIDRS": ssrf_blocked_cidrs,
        "WORKER_MODE": worker_mode,
        "COMPOSE_PROFILES": "daemon" if worker_mode == "daemon" else "",
    }
    if llm_gpu_budget_gib is not None:
        updates["LLM_GPU_BUDGET_GIB"] = f"{llm_gpu_budget_gib:g}"
    if llm_chat_model is not None and llm_chat_model.strip():
        updates["LLM_CHAT_MODEL"] = llm_chat_model.strip()
    if llm_num_ctx is not None:
        updates["LLM_NUM_CTX"] = str(int(llm_num_ctx))

    seen_keys: set[str] = set()
    out_lines: list[str] = []
    for line in template_text.splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in updates:
                out_lines.append(f"{key}={updates[key]}")
                seen_keys.add(key)
                continue
        out_lines.append(line)

    for key, val in updates.items():
        if key not in seen_keys:
            out_lines.append(f"{key}={val}")

    return "\n".join(out_lines) + "\n"


def write_env_atomically_no_overwrite(output_path: Path, content: str) -> bool:
    """Create output_path atomically at mode 0600 without ever overwriting an existing file (O-09).

    Returns True if created, False if output_path already existed (`EEXIST` on `os.link`).
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(
        f".{output_path.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    )
    raw = content.encode("utf-8")
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp_path, output_path)
        except FileExistsError:
            return False
        return True
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)


def parse_env_file(env_path: Path) -> dict[str, str]:
    """Pure non-executing KEY=VALUE parser for an existing .env file."""
    parsed: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            parsed[key] = val
    return parsed


def inspect_env_file(env_path: Path) -> dict[str, object]:
    """Return non-secret operational metadata from an existing .env (S3)."""
    st = env_path.stat()
    mode = stat.S_IMODE(st.st_mode)
    insecure_permissions = (mode & 0o077) != 0

    data = parse_env_file(env_path)
    pw = data.get("POSTGRES_PASSWORD", "")
    placeholder_password = (not pw) or (pw == PLACEHOLDER_PASSWORD)

    lan_port_raw = data.get("LAN_PORT", "8080")
    try:
        lan_port = int(lan_port_raw)
        if not (1 <= lan_port <= 65535):
            lan_port = 8080
    except ValueError:
        lan_port = 8080

    worker_mode = data.get("WORKER_MODE", "daemon").strip().lower()
    if worker_mode not in ("daemon", "cron"):
        worker_mode = "daemon"

    primary_lan_host = "localhost"
    allowed_raw = data.get("ALLOWED_HOSTS", "")
    allowed_hosts_list: list[str] = []
    for entry in allowed_raw.split(","):
        token = entry.strip()
        if not token:
            continue
        allowed_hosts_list.append(token)
        host_only = (
            token.rsplit(":", 1)[0] if (":" in token and not token.startswith("[")) else token
        )
        if primary_lan_host == "localhost" and host_only.lower() not in _LOOPBACK_HOSTS:
            primary_lan_host = host_only

    raw_cidrs = data.get("SSRF_BLOCKED_CIDRS", "").strip()
    try:
        normalized_cidrs = validate_cidrs(raw_cidrs)
    except ValueError:
        normalized_cidrs = raw_cidrs

    raw_gpu_budget = data.get("LLM_GPU_BUDGET_GIB", "").strip()
    parsed_gpu_budget: float | None = None
    if raw_gpu_budget:
        with contextlib.suppress(ValueError):
            parsed_gpu_budget = validate_gpu_budget_gib(raw_gpu_budget)

    return {
        "lan_port": lan_port,
        "worker_mode": worker_mode,
        "primary_lan_host": primary_lan_host,
        "allowed_hosts": allowed_hosts_list,
        "ssrf_blocked_cidrs": normalized_cidrs,
        "llm_gpu_budget_gib": parsed_gpu_budget,
        "insecure_permissions": insecure_permissions,
        "mode_octal": f"{mode:04o}",
        "placeholder_password": placeholder_password,
    }


def _flatten_hosts(raw_hosts: list[str] | None) -> list[str]:
    flat: list[str] = []
    for item in raw_hosts or []:
        for part in item.split(","):
            if part.strip():
                flat.append(part.strip())
    return flat


def cmd_validate(args: argparse.Namespace) -> int:
    """Validate setup CLI arguments without touching disk or Docker (G-01)."""
    if not (1 <= args.lan_port <= 65535):
        print(f"ERROR: --lan-port must be 1..65535, got {args.lan_port}", file=sys.stderr)
        return 2
    if args.worker_mode and args.worker_mode not in ("daemon", "cron"):
        print(
            f"ERROR: --worker-mode must be daemon or cron, got {args.worker_mode!r}",
            file=sys.stderr,
        )
        return 2
    try:
        for host in _flatten_hosts(args.lan_host):
            validate_host_token(host)
        validate_cidrs(args.ssrf_blocked_cidrs or "")
        validate_gpu_budget_gib(getattr(args, "gpu_budget_gib", None))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_check_conflicts(args: argparse.Namespace) -> int:
    """Compare explicitly passed setup flags against an existing preserved .env (G-01)."""
    env_path = Path(args.env_file)
    if not env_path.is_file():
        print(f"ERROR: .env file not found: {env_path}", file=sys.stderr)
        return 2
    meta = inspect_env_file(env_path)
    conflicts: list[str] = []

    existing_mode = str(meta["worker_mode"])
    existing_port = int(meta["lan_port"])  # type: ignore[call-overload]
    existing_hosts_lower = {
        (h.rsplit(":", 1)[0] if (":" in h and not h.startswith("[")) else h).lower()
        for h in meta["allowed_hosts"]  # type: ignore[attr-defined]
    }
    existing_cidrs = str(meta["ssrf_blocked_cidrs"])

    if args.worker_mode and args.worker_mode != existing_mode:
        conflicts.append(
            f"--worker-mode {args.worker_mode} ignored: preserved .env has "
            f"WORKER_MODE={existing_mode} (edit .env to change)"
        )
    if args.install_worker_timer and existing_mode != "cron":
        conflicts.append(
            f"--install-worker-timer ignored: preserved .env has "
            f"WORKER_MODE={existing_mode} (edit .env to set WORKER_MODE=cron and empty "
            "COMPOSE_PROFILES)"
        )
    if args.lan_port is not None and args.lan_port != existing_port:
        conflicts.append(
            f"--lan-port {args.lan_port} ignored: preserved .env has "
            f"LAN_PORT={existing_port} (edit .env to change)"
        )
    for host in _flatten_hosts(args.lan_host):
        if host.lower() not in existing_hosts_lower:
            conflicts.append(
                f"--lan-host {host} ignored: not present in preserved .env "
                "ALLOWED_HOSTS (edit .env to change)"
            )
    if args.ssrf_blocked_cidrs is not None:
        want_cidrs = validate_cidrs(args.ssrf_blocked_cidrs)
        if want_cidrs != existing_cidrs:
            conflicts.append(
                f"--ssrf-blocked-cidrs {want_cidrs!r} ignored: preserved .env has "
                f"SSRF_BLOCKED_CIDRS={existing_cidrs!r} (edit .env to change)"
            )
    if getattr(args, "gpu_budget_gib", None) is not None:
        want_gpu = validate_gpu_budget_gib(args.gpu_budget_gib)
        existing_gpu = meta.get("llm_gpu_budget_gib")
        if want_gpu != existing_gpu:
            conflicts.append(
                f"--gpu-budget-gib {want_gpu} ignored: preserved .env has "
                f"LLM_GPU_BUDGET_GIB={existing_gpu!r} (edit .env to change)"
            )

    print(json.dumps({"conflicts": conflicts}))
    return 3 if conflicts else 0


def cmd_generate(args: argparse.Namespace) -> int:
    if not (1 <= args.lan_port <= 65535):
        print(f"ERROR: --lan-port must be 1..65535, got {args.lan_port}", file=sys.stderr)
        return 2
    if args.worker_mode not in ("daemon", "cron"):
        print(
            f"ERROR: --worker-mode must be daemon or cron, got {args.worker_mode!r}",
            file=sys.stderr,
        )
        return 2

    flat_hosts: list[str] = []
    for item in args.lan_host or []:
        for part in item.split(","):
            if part.strip():
                flat_hosts.append(part.strip())

    try:
        primary_host, allowed_hosts, cors_origins = compute_host_lists(
            lan_hosts=flat_hosts,
            detected_ipv4=args.detected_ipv4 or None,
            mdns_host=args.mdns_host or None,
            lan_port=args.lan_port,
        )
        cidrs = validate_cidrs(args.ssrf_blocked_cidrs or "")
        gpu_budget = validate_gpu_budget_gib(getattr(args, "gpu_budget_gib", None))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    output_path = Path(args.output)
    if output_path.exists():
        return PRESERVED_EXIT_CODE

    template_text = Path(args.template).read_text(encoding="utf-8")
    password = secrets.token_urlsafe(32)
    content = render_env_content(
        template_text,
        postgres_password=password,
        lan_port=args.lan_port,
        allowed_hosts=allowed_hosts,
        cors_allow_origins=cors_origins,
        ssrf_blocked_cidrs=cidrs,
        worker_mode=args.worker_mode,
        llm_gpu_budget_gib=gpu_budget,
        llm_chat_model=getattr(args, "llm_chat_model", None) or None,
        llm_num_ctx=getattr(args, "llm_num_ctx", None),
    )
    created = write_env_atomically_no_overwrite(output_path, content)
    if not created:
        return PRESERVED_EXIT_CODE

    print(
        json.dumps(
            {
                "created": True,
                "primary_lan_host": primary_host,
                "lan_port": args.lan_port,
                "worker_mode": args.worker_mode,
                "allowed_hosts": allowed_hosts,
                "cors_allow_origins": cors_origins,
            }
        )
    )
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    env_path = Path(args.env_file)
    if not env_path.is_file():
        print(f"ERROR: .env file not found: {env_path}", file=sys.stderr)
        return 2
    print(json.dumps(inspect_env_file(env_path)))
    return 0


def cmd_detect_gpu(args: argparse.Namespace) -> int:
    """Detect host GPU memory and map to catalog tier preset (1k §9.4)."""
    try:
        explicit = validate_gpu_budget_gib(args.gpu_budget_gib)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if explicit is not None:
        gib: float | None = explicit
        source = "explicit"
    else:
        gib, source = detect_host_gpu_gib()

    tier = select_gpu_tier_stdlib(gib)
    presets = load_catalog_presets_stdlib(Path(args.catalog))
    preset = presets.get(tier) if tier is not None else None
    print(
        json.dumps(
            {
                "gpu_budget_gib": gib,
                "source": source,
                "tier_gib": tier,
                "preset": preset,
            }
        )
    )
    return 0


def cmd_render_unit(args: argparse.Namespace) -> int:
    repo_root: str = args.repo_root
    if "\n" in repo_root or "\r" in repo_root:
        print("ERROR: Repository path cannot contain newline characters", file=sys.stderr)
        return 2
    template_text = Path(args.template).read_text(encoding="utf-8")
    rendered = template_text.replace("__SMARTRSS_REPO_ROOT__", repo_root)
    dest = Path(args.output)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(rendered, encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SmartRSS secret-safe .env helper (1d-ops)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate")
    p_gen.add_argument("--template", required=True)
    p_gen.add_argument("--output", required=True)
    p_gen.add_argument("--lan-port", type=int, default=8080)
    p_gen.add_argument("--worker-mode", default="daemon")
    p_gen.add_argument("--lan-host", action="append", default=[])
    p_gen.add_argument("--detected-ipv4", default="")
    p_gen.add_argument("--mdns-host", default="")
    p_gen.add_argument("--ssrf-blocked-cidrs", default="")
    p_gen.add_argument("--gpu-budget-gib", default=None)
    p_gen.add_argument("--llm-chat-model", default="")
    p_gen.add_argument("--llm-num-ctx", type=int, default=None)
    p_gen.set_defaults(func=cmd_generate)

    p_val = sub.add_parser("validate")
    p_val.add_argument("--lan-port", type=int, default=8080)
    p_val.add_argument("--worker-mode", default="")
    p_val.add_argument("--lan-host", action="append", default=[])
    p_val.add_argument("--ssrf-blocked-cidrs", default="")
    p_val.add_argument("--gpu-budget-gib", default=None)
    p_val.set_defaults(func=cmd_validate)

    p_conf = sub.add_parser("check-conflicts")
    p_conf.add_argument("--env-file", required=True)
    p_conf.add_argument("--lan-port", type=int, default=None)
    p_conf.add_argument("--worker-mode", default="")
    p_conf.add_argument("--lan-host", action="append", default=[])
    p_conf.add_argument("--ssrf-blocked-cidrs", default=None)
    p_conf.add_argument("--gpu-budget-gib", default=None)
    p_conf.add_argument("--install-worker-timer", action="store_true")
    p_conf.set_defaults(func=cmd_check_conflicts)

    p_gpu = sub.add_parser("detect-gpu")
    p_gpu.add_argument("--gpu-budget-gib", default=None)
    p_gpu.add_argument("--catalog", default=str(DEFAULT_CATALOG_PATH))
    p_gpu.set_defaults(func=cmd_detect_gpu)

    p_insp = sub.add_parser("inspect")
    p_insp.add_argument("--env-file", required=True)
    p_insp.set_defaults(func=cmd_inspect)

    p_unit = sub.add_parser("render-unit")
    p_unit.add_argument("--template", required=True)
    p_unit.add_argument("--output", required=True)
    p_unit.add_argument("--repo-root", required=True)
    p_unit.set_defaults(func=cmd_render_unit)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
