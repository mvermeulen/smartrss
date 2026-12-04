"""Isolated subprocess entrypoint for seccomp-confined audio decoding (1i, NFR-SEC-05, ID-02).

Executed as `python -m smartrss.extract.audio_runner` by `smartrss.extract.client`.
Installs the fail-closed seccomp-BPF network filter BEFORE invoking `ffprobe` or `ffmpeg`,
so Python, `ffprobe`, and `ffmpeg` all irreversibly inherit the filter across `execve`.
"""

from __future__ import annotations

import json
import os
import resource
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from smartrss.extract.audio_ops import (
    AUDIO_RLIMIT_AS_MIB,
    AUDIO_RLIMIT_NOFILE,
    FFPROBE_RLIMIT_CPU_SECONDS,
    FFPROBE_WALL_TIMEOUT_SECONDS,
    AudioSecurityError,
    build_ffmpeg_argv,
    build_ffprobe_argv,
    compute_decode_limits,
    inspect_wav_duration,
    install_seccomp_network_filter,
    sniff_audio_container,
    validate_audio_cache_paths,
    validate_probe_output,
)


def _apply_child_rlimits(
    *,
    as_bytes: int,
    cpu_seconds: int,
    fsize_bytes: int,
    nofile: int,
) -> None:
    # Cap per-thread virtual stack to 2 MiB so glibc/ffmpeg threads fit cleanly in 512 MiB RLIMIT_AS
    stack_bytes = 2 * 1024 * 1024
    soft_s, hard_s = resource.getrlimit(resource.RLIMIT_STACK)
    if hard_s == resource.RLIM_INFINITY or hard_s >= stack_bytes:
        resource.setrlimit(resource.RLIMIT_STACK, (stack_bytes, hard_s))
    resource.setrlimit(resource.RLIMIT_AS, (as_bytes, as_bytes))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_bytes, fsize_bytes))
    resource.setrlimit(resource.RLIMIT_NOFILE, (nofile, nofile))


def _media_child_env() -> dict[str, str]:
    """Minimal stripped env for ffprobe/ffmpeg preventing glibc arena bloat on high-core hosts."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LC_ALL": "C",
        "LANG": "C",
        "MALLOC_ARENA_MAX": "2",
        "OMP_NUM_THREADS": "1",
    }


def _write_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


def _run_seccomp_probe() -> dict[str, Any]:
    """Self-test mode verifying seccomp-BPF blocks AF_INET, AF_INET6, io_uring & x32 (1i-T04)."""
    import ctypes

    results: dict[str, str] = {}

    for label, target in (
        ("inet_1_1_1_1", ("1.1.1.1", 80)),
        ("inet_bridge_8178", ("172.17.0.1", 8178)),
    ):
        try:
            sock = socket.create_connection(target, timeout=0.5)
            sock.close()
            results[label] = "ALLOWED"
        except PermissionError as exc:
            results[label] = f"BLOCKED({exc.errno})"
        except OSError as exc:
            results[label] = f"OSERROR({exc.errno})"

    try:
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s6.close()
        results["af_inet6"] = "ALLOWED"
    except PermissionError as exc:
        results["af_inet6"] = f"BLOCKED({exc.errno})"
    except OSError as exc:
        results["af_inet6"] = f"OSERROR({exc.errno})"

    try:
        su = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        su.close()
        results["af_unix"] = "ALLOWED"
    except OSError as exc:
        results["af_unix"] = f"BLOCKED({exc.errno})"

    # N-2: Verify io_uring_setup (425) and x32 syscall range (0x40000000 | 41) return EPERM
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    libc.syscall.restype = ctypes.c_long
    ctypes.set_errno(0)
    rc_uring = libc.syscall(ctypes.c_long(425), ctypes.c_uint(1), ctypes.c_void_p(0))
    err_uring = ctypes.get_errno()
    results["io_uring_setup"] = f"BLOCKED({err_uring})" if rc_uring != 0 else "ALLOWED"

    import platform

    if platform.machine().lower() in ("x86_64", "amd64"):
        ctypes.set_errno(0)
        rc_x32 = libc.syscall(
            ctypes.c_long(0x40000000 | 41),
            ctypes.c_int(2),
            ctypes.c_int(1),
            ctypes.c_int(0),
        )
        err_x32 = ctypes.get_errno()
        results["x32_socket"] = f"BLOCKED({err_x32})" if rc_x32 != 0 else "ALLOWED"

    return {"ok": True, "status": "ok", "probe": results}


def main() -> int:
    try:
        header_line = sys.stdin.buffer.readline(65_536)
        if not header_line:
            _write_json({"ok": False, "status": "failed", "error": "Empty audio runner header"})
            return 1
        req = json.loads(header_line.decode("utf-8"))
        if not isinstance(req, dict):
            _write_json({"ok": False, "status": "failed", "error": "Invalid audio runner payload"})
            return 1

        # Fail-closed OS-level seccomp-BPF installation BEFORE any probe/decode/execve (ID-02, N-2)
        install_seccomp_network_filter()

        mode = str(req.get("mode") or "decode")
        if mode == "seccomp_probe":
            _write_json(_run_seccomp_probe())
            return 0

        cache_dir = str(req.get("cache_dir") or "")
        input_path_raw = str(req.get("input_path") or "")
        output_wav_raw = str(req.get("output_wav_path") or "")
        max_duration_seconds = max(1, int(req.get("max_duration_seconds", 14400)))

        inp_path, out_path = validate_audio_cache_paths(
            cache_dir=cache_dir,
            input_path=input_path_raw,
            output_wav_path=output_wav_raw,
        )

        # Step 1: Pure magic-byte sniffing before spawning ffprobe/ffmpeg
        with inp_path.open("rb") as fh:
            head = fh.read(64)
        sniffed = sniff_audio_container(head)
        if sniffed is None:
            _write_json(
                {
                    "ok": False,
                    "status": "skipped_guardrail",
                    "error": "Audio file failed magic-byte container verification",
                }
            )
            return 0

        limits = compute_decode_limits(max_duration_seconds)
        as_bytes = AUDIO_RLIMIT_AS_MIB * 1024 * 1024

        # Step 2: ffprobe under tight RLIMITs (RLIMIT_FSIZE=0, RLIMIT_CPU=15s)
        media_env = _media_child_env()
        probe_argv = build_ffprobe_argv(inp_path)
        probe_proc = subprocess.run(  # noqa: S603
            probe_argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=media_env,
            timeout=FFPROBE_WALL_TIMEOUT_SECONDS,
            preexec_fn=lambda: _apply_child_rlimits(
                as_bytes=as_bytes,
                cpu_seconds=FFPROBE_RLIMIT_CPU_SECONDS,
                fsize_bytes=0,
                nofile=AUDIO_RLIMIT_NOFILE,
            ),
            check=False,
        )
        if probe_proc.returncode != 0:
            err_tail = probe_proc.stderr.decode("utf-8", errors="replace").strip()[:200]
            _write_json(
                {
                    "ok": False,
                    "status": "skipped_guardrail",
                    "error": (
                        f"ffprobe rejected audio file (rc={probe_proc.returncode}): {err_tail}"
                    ),
                }
            )
            return 0

        try:
            probe_json = json.loads(probe_proc.stdout.decode("utf-8"))
            probe_res = validate_probe_output(
                probe_json,
                sniffed_container=sniffed,
                max_duration_seconds=max_duration_seconds,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, AudioSecurityError) as exc:
            _write_json({"ok": False, "status": "skipped_guardrail", "error": str(exc)})
            return 0

        # Optional probe-only mode (parent runs pre-decode disk-space check before ffmpeg, ID-07)
        if mode == "probe":
            _write_json(
                {
                    "ok": True,
                    "status": "ok",
                    "container": probe_res.container,
                    "codec": probe_res.codec,
                    "duration_s": probe_res.duration_s,
                }
            )
            return 0

        # Step 3: Allow-listed ffmpeg decode to 16 kHz mono PCM WAV
        ffmpeg_argv = build_ffmpeg_argv(
            input_path=inp_path,
            output_wav_path=out_path,
            container=probe_res.container,
            codec=probe_res.codec,
            max_duration_seconds=max_duration_seconds,
        )
        decode_proc = subprocess.run(  # noqa: S603
            ffmpeg_argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=media_env,
            timeout=limits.wall_seconds,
            preexec_fn=lambda: _apply_child_rlimits(
                as_bytes=limits.rlimit_as_bytes,
                cpu_seconds=limits.cpu_seconds,
                fsize_bytes=limits.rlimit_fsize_bytes,
                nofile=limits.rlimit_nofile,
            ),
            check=False,
        )
        if decode_proc.returncode != 0:
            Path(out_path).unlink(missing_ok=True)
            err_tail = decode_proc.stderr.decode("utf-8", errors="replace").strip()[:200]
            _write_json(
                {
                    "ok": False,
                    "status": "failed",
                    "error": f"ffmpeg decode failed (rc={decode_proc.returncode}): {err_tail}",
                }
            )
            return 0

        # Step 4: Verify RIFF/WAVE header & true decoded duration (catches lying container headers)
        true_duration_s = inspect_wav_duration(out_path)
        if true_duration_s > float(max_duration_seconds):
            Path(out_path).unlink(missing_ok=True)
            _write_json(
                {
                    "ok": False,
                    "status": "skipped_guardrail",
                    "error": (
                        f"Decoded audio duration ({true_duration_s:.1f} s) exceeds "
                        f"limit ({max_duration_seconds} s)"
                    ),
                }
            )
            return 0

        wav_bytes = os.path.getsize(out_path)
        _write_json(
            {
                "ok": True,
                "status": "ok",
                "container": probe_res.container,
                "codec": probe_res.codec,
                "duration_s": true_duration_s,
                "wav_bytes": wav_bytes,
            }
        )
        return 0
    except subprocess.TimeoutExpired as exc:
        _write_json(
            {
                "ok": False,
                "status": "failed",
                "error": f"Audio decoder timed out after {exc.timeout} s",
            }
        )
        return 0
    except AudioSecurityError as exc:
        _write_json({"ok": False, "status": "skipped_guardrail", "error": str(exc)})
        return 0
    except Exception as exc:
        _write_json(
            {
                "ok": False,
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
