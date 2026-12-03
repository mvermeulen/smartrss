"""Pure audio security & decoding helpers (1i, NFR-SEC-05, ID-02, ID-06, N-2).

Zero network I/O, zero database access. Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import ctypes
import errno
import math
import os
import platform
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

AudioContainer = Literal["mp3", "mp4", "ogg"]
AudioCodec = Literal["mp3", "aac", "opus", "vorbis"]

AUDIO_RLIMIT_AS_MIB = 512
AUDIO_RLIMIT_NOFILE = 64
FFPROBE_RLIMIT_CPU_SECONDS = 15
FFPROBE_WALL_TIMEOUT_SECONDS = 20
WAV_BYTES_PER_SECOND = 32_000  # 16 kHz * 1 ch * 2 bytes/sample (pcm_s16le)
WAV_HEADER_SLACK_BYTES = 1_048_576  # 1 MiB slack for RIFF headers

# Seccomp-BPF constants (Linux UAPI)
_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2

_BPF_LD = 0x00
_BPF_W = 0x00
_BPF_ABS = 0x20
_BPF_JMP = 0x05
_BPF_JEQ = 0x10
_BPF_JGE = 0x30
_BPF_K = 0x00
_BPF_RET = 0x06

_SECCOMP_RET_ALLOW = 0x7FFF0000
_SECCOMP_RET_ERRNO = 0x00050000

AUDIT_ARCH_X86_64 = 0xC000003E
AUDIT_ARCH_AARCH64 = 0xC00000B7
SYS_SOCKET_X86_64 = 41
SYS_SOCKET_AARCH64 = 198
SYS_IO_URING_SETUP = 425  # Same syscall number on x86_64 and aarch64
X32_SYSCALL_BIT = 0x40000000
AF_UNIX = 1

_SAFE_CACHE_FILENAME_RE = re.compile(r"^[0-9a-f-]{36}\.(mp3|m4a|ogg)$")
_SAFE_WORK_FILENAME_RE = re.compile(r"^[0-9a-f-]{36}\.wav$")

CONTAINER_TO_EXT: dict[AudioContainer, str] = {
    "mp3": "mp3",
    "mp4": "m4a",
    "ogg": "ogg",
}
CONTAINER_TO_DEMUXER: dict[AudioContainer, str] = {
    "mp3": "mp3",
    "mp4": "mov",
    "ogg": "ogg",
}
CODEC_TO_DECODER: dict[AudioCodec, str] = {
    "mp3": "mp3",
    "aac": "aac",
    "opus": "opus",
    "vorbis": "vorbis",
}


class AudioSecurityError(ValueError):
    """Raised when an audio file fails magic-byte, path-jail, probe, or seccomp validation."""


@dataclass(frozen=True, slots=True)
class ProbeValidationResult:
    container: AudioContainer
    codec: AudioCodec
    format_name: str
    duration_s: float | None


@dataclass(frozen=True, slots=True)
class DecodeResourceLimits:
    cpu_seconds: int
    wall_seconds: int
    rlimit_as_bytes: int
    rlimit_fsize_bytes: int
    rlimit_nofile: int


def sniff_audio_container(head: bytes) -> AudioContainer | None:
    """Strictly sniff container magic bytes (MP3, MP4/M4A, Ogg) from initial bytes (FR-AUD-04)."""
    if not head or len(head) < 4:
        return None
    # MP3: ID3v2 tag or valid MPEG audio frame sync
    if head[:3] == b"ID3":
        return "mp3"
    if (
        head[0] == 0xFF
        and (head[1] & 0xE0) == 0xE0
        and (head[1] & 0x18) != 0x08  # reserved MPEG version
        and (head[1] & 0x06) != 0x00  # reserved layer
    ):
        return "mp3"
    # MP4 / M4A: ISO BMFF ftyp box with size >= 12 and 4-byte printable ASCII major brand
    if len(head) >= 12 and head[4:8] == b"ftyp":
        box_size = int.from_bytes(head[0:4], "big")
        brand = head[8:12]
        if (box_size == 0 or box_size >= 12) and all(0x20 <= b <= 0x7E for b in brand):
            return "mp4"
    # Ogg: capture pattern "OggS"
    if head[:4] == b"OggS":
        return "ogg"
    return None


def compute_decode_limits(max_duration_seconds: int) -> DecodeResourceLimits:
    """Compute duration-scaled CPU/wall/FSIZE limits for isolated ffmpeg decode (ID-06, ID-14)."""
    dur = max(1, int(max_duration_seconds))
    cpu_s = max(30, min(600, math.ceil(15 + 0.02 * dur)))
    wall_s = max(60, min(900, cpu_s * 2))
    fsize = dur * WAV_BYTES_PER_SECOND + WAV_HEADER_SLACK_BYTES
    return DecodeResourceLimits(
        cpu_seconds=cpu_s,
        wall_seconds=wall_s,
        rlimit_as_bytes=AUDIO_RLIMIT_AS_MIB * 1024 * 1024,
        rlimit_fsize_bytes=fsize,
        rlimit_nofile=AUDIO_RLIMIT_NOFILE,
    )


def estimate_wav_bytes(duration_s: float | None, *, max_duration_seconds: int) -> int:
    """Estimate decoded 16 kHz mono PCM WAV size, capped by RLIMIT_FSIZE (ID-07)."""
    limits = compute_decode_limits(max_duration_seconds)
    if duration_s is None or not math.isfinite(duration_s) or duration_s <= 0:
        return limits.rlimit_fsize_bytes
    est = math.ceil(duration_s * WAV_BYTES_PER_SECOND * 1.05) + WAV_HEADER_SLACK_BYTES
    return min(limits.rlimit_fsize_bytes, est)


def validate_audio_cache_paths(
    *,
    cache_dir: str | Path,
    input_path: str | Path,
    output_wav_path: str | Path,
) -> tuple[Path, Path]:
    """Enforce path jail inside AUDIO_CACHE_DIR for decoder input and .work output (S1)."""
    root = Path(cache_dir).resolve()
    inp = Path(input_path)
    out = Path(output_wav_path)

    if inp.is_symlink():
        raise AudioSecurityError("Decoder input path must not be a symlink")
    inp_resolved = inp.resolve()
    if inp_resolved.parent != root or not _SAFE_CACHE_FILENAME_RE.match(inp_resolved.name):
        raise AudioSecurityError(f"Decoder input path outside audio cache jail: {inp.name!r}")
    if not inp_resolved.is_file():
        raise AudioSecurityError("Decoder input file does not exist")

    work_dir = (root / ".work").resolve()
    if out.is_symlink():
        raise AudioSecurityError("Decoder output path must not be a symlink")
    out_resolved = out.resolve()
    if out_resolved.parent != work_dir or not _SAFE_WORK_FILENAME_RE.match(out_resolved.name):
        raise AudioSecurityError(f"Decoder output path outside .work jail: {out.name!r}")

    return inp_resolved, out_resolved


def build_seccomp_bpf_instructions(machine: str | None = None) -> bytes:
    """Build classic seccomp-BPF program blocking non-AF_UNIX sockets, io_uring & x32 (ID-02, N-2).

    Fail-closed on unsupported architectures.
    """
    arch_name = (machine or platform.machine()).lower()
    ret_eperm = _SECCOMP_RET_ERRNO | (errno.EPERM & 0xFFFF)

    def _stmt(code: int, jt: int, jf: int, k: int) -> bytes:
        return struct.pack("HBBI", code, jt, jf, k)

    if arch_name in ("x86_64", "amd64"):
        insns = [
            _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 0, 0, 4),  # 0: load arch
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 0, 10, AUDIT_ARCH_X86_64),  # 1: != -> 12 (EPERM)
            _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 0, 0, 0),  # 2: load syscall nr
            _stmt(_BPF_JMP | _BPF_JGE | _BPF_K, 8, 0, X32_SYSCALL_BIT),  # 3: x32 -> 12 (EPERM)
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 7, 0, SYS_IO_URING_SETUP),  # 4: io_uring -> 12
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 1, 0, SYS_SOCKET_X86_64),  # 5: socket -> 7
            _stmt(_BPF_RET | _BPF_K, 0, 0, _SECCOMP_RET_ALLOW),  # 6: allow non-socket
            _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 0, 0, 20),  # 7: args[0] high 32 bits
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 0, 3, 0),  # 8: != 0 -> 12 (EPERM)
            _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 0, 0, 16),  # 9: args[0] low 32 bits
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 0, 1, AF_UNIX),  # 10: != AF_UNIX -> 12
            _stmt(_BPF_RET | _BPF_K, 0, 0, _SECCOMP_RET_ALLOW),  # 11: allow AF_UNIX
            _stmt(_BPF_RET | _BPF_K, 0, 0, ret_eperm),  # 12: EPERM
        ]
        return b"".join(insns)

    if arch_name in ("aarch64", "arm64"):
        insns = [
            _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 0, 0, 4),  # 0: load arch
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 0, 9, AUDIT_ARCH_AARCH64),  # 1: != -> 11 (EPERM)
            _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 0, 0, 0),  # 2: load syscall nr
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 7, 0, SYS_IO_URING_SETUP),  # 3: io_uring -> 11
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 1, 0, SYS_SOCKET_AARCH64),  # 4: socket -> 6
            _stmt(_BPF_RET | _BPF_K, 0, 0, _SECCOMP_RET_ALLOW),  # 5: allow non-socket
            _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 0, 0, 20),  # 6: args[0] high 32 bits
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 0, 3, 0),  # 7: != 0 -> 11 (EPERM)
            _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 0, 0, 16),  # 8: args[0] low 32 bits
            _stmt(_BPF_JMP | _BPF_JEQ | _BPF_K, 0, 1, AF_UNIX),  # 9: != AF_UNIX -> 11
            _stmt(_BPF_RET | _BPF_K, 0, 0, _SECCOMP_RET_ALLOW),  # 10: allow AF_UNIX
            _stmt(_BPF_RET | _BPF_K, 0, 0, ret_eperm),  # 11: EPERM
        ]
        return b"".join(insns)

    raise AudioSecurityError(f"Unsupported architecture for seccomp-BPF filter: {arch_name!r}")


class _SockFprog(ctypes.Structure):
    _fields_ = [
        ("len", ctypes.c_ushort),
        ("filter", ctypes.c_void_p),
    ]


def install_seccomp_network_filter(machine: str | None = None) -> None:
    """Install fail-closed seccomp-BPF network isolation in the current process (ID-02, N-2)."""
    bpf_bytes = build_seccomp_bpf_instructions(machine)
    insn_count = len(bpf_bytes) // 8
    buf = ctypes.create_string_buffer(bpf_bytes)
    prog = _SockFprog(len=insn_count, filter=ctypes.addressof(buf))

    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    libc.prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    libc.prctl.restype = ctypes.c_int

    rc = libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
    if rc != 0:
        err = ctypes.get_errno()
        raise AudioSecurityError(f"prctl(PR_SET_NO_NEW_PRIVS) failed with errno {err}")

    rc = libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.addressof(prog), 0, 0)
    if rc != 0:
        err = ctypes.get_errno()
        raise AudioSecurityError(f"prctl(PR_SET_SECCOMP) failed with errno {err}")


def build_ffprobe_argv(input_path: str | Path) -> list[str]:
    """Build allow-listed ffprobe argv restricting protocol to local file only."""
    return [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-select_streams",
        "a:0",
        "-show_entries",
        "format=format_name,duration:stream=codec_name,codec_type",
        "-of",
        "json",
        "--",
        str(input_path),
    ]


def validate_probe_output(
    probe_data: dict[str, Any],
    *,
    sniffed_container: AudioContainer,
    max_duration_seconds: int,
) -> ProbeValidationResult:
    """Validate ffprobe JSON against strict container/codec allow-list and duration cap."""
    fmt = probe_data.get("format")
    streams = probe_data.get("streams")
    if not isinstance(fmt, dict) or not isinstance(streams, list) or not streams:
        raise AudioSecurityError("ffprobe returned no audio stream metadata")

    stream = streams[0]
    if not isinstance(stream, dict):
        raise AudioSecurityError("Invalid ffprobe stream entry")
    if stream.get("codec_type") != "audio":
        raise AudioSecurityError(f"Disallowed stream codec_type: {stream.get('codec_type')!r}")

    raw_fmt_name = str(fmt.get("format_name") or "").strip().lower()
    fmt_parts = {p.strip() for p in raw_fmt_name.split(",") if p.strip()}
    codec_name = str(stream.get("codec_name") or "").strip().lower()

    validated_codec: AudioCodec
    if sniffed_container == "mp3":
        if "mp3" not in fmt_parts or codec_name != "mp3":
            raise AudioSecurityError(
                f"MP3 allow-list mismatch: format={raw_fmt_name!r}, codec={codec_name!r}"
            )
        validated_codec = "mp3"
    elif sniffed_container == "mp4":
        if not (fmt_parts & {"mov", "mp4", "m4a"}) or codec_name not in ("aac", "mp3"):
            raise AudioSecurityError(
                f"MP4/M4A allow-list mismatch: format={raw_fmt_name!r}, codec={codec_name!r}"
            )
        validated_codec = "aac" if codec_name == "aac" else "mp3"
    elif sniffed_container == "ogg":
        if fmt_parts != {"ogg"} or codec_name not in ("opus", "vorbis"):
            raise AudioSecurityError(
                f"Ogg allow-list mismatch: format={raw_fmt_name!r}, codec={codec_name!r}"
            )
        validated_codec = "opus" if codec_name == "opus" else "vorbis"
    else:
        raise AudioSecurityError(f"Unsupported sniffed container: {sniffed_container!r}")

    duration_s: float | None = None
    raw_dur = fmt.get("duration")
    if raw_dur is not None and str(raw_dur).strip().lower() not in ("", "n/a"):
        try:
            parsed_dur = float(raw_dur)
            if math.isfinite(parsed_dur) and parsed_dur >= 0:
                duration_s = parsed_dur
        except (TypeError, ValueError):
            duration_s = None

    if duration_s is not None and duration_s > float(max_duration_seconds):
        raise AudioSecurityError(
            f"Audio duration ({duration_s:.1f} s) exceeds limit ({max_duration_seconds} s)"
        )

    return ProbeValidationResult(
        container=sniffed_container,
        codec=validated_codec,
        format_name=raw_fmt_name,
        duration_s=duration_s,
    )


def build_ffmpeg_argv(
    *,
    input_path: str | Path,
    output_wav_path: str | Path,
    container: AudioContainer,
    codec: AudioCodec,
    max_duration_seconds: int,
) -> list[str]:
    """Build strict allow-listed ffmpeg argv forcing demuxer, decoder, and 16 kHz mono WAV."""
    demuxer = CONTAINER_TO_DEMUXER[container]
    decoder = CODEC_TO_DECODER[codec]
    return [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-filter_threads",
        "1",
        "-filter_complex_threads",
        "1",
        "-protocol_whitelist",
        "file",
        "-f",
        demuxer,
        "-c:a",
        decoder,
        "-i",
        str(input_path),
        "-vn",
        "-sn",
        "-dn",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        "-t",
        str(int(max_duration_seconds) + 1),
        "-f",
        "wav",
        "-y",
        str(output_wav_path),
    ]


def inspect_wav_duration(wav_path: str | Path) -> float:
    """Verify RIFF/WAVE 16 kHz mono 16-bit PCM header and return true duration in seconds."""
    path = Path(wav_path)
    if not path.is_file():
        raise AudioSecurityError("Decoded WAV file missing")
    file_size = os.path.getsize(path)
    if file_size < 44:
        raise AudioSecurityError("Decoded WAV file too small (< 44 bytes)")

    with path.open("rb") as fh:
        riff = fh.read(12)
        if len(riff) < 12 or riff[0:4] != b"RIFF" or riff[8:12] != b"WAVE":
            raise AudioSecurityError("Decoded file does not have a valid RIFF/WAVE header")

        fmt_ok = False
        data_bytes: int | None = None
        while True:
            chunk_hdr = fh.read(8)
            if len(chunk_hdr) < 8:
                break
            chunk_id = chunk_hdr[0:4]
            chunk_size = int.from_bytes(chunk_hdr[4:8], "little")
            if chunk_id == b"fmt ":
                fmt_body = fh.read(min(chunk_size, 64))
                if len(fmt_body) < 16:
                    raise AudioSecurityError("Truncated WAV fmt chunk")
                audio_fmt, channels, sample_rate, _byte_rate, _block_align, bits = struct.unpack(
                    "<HHIIHH", fmt_body[:16]
                )
                if audio_fmt != 1 or channels != 1 or sample_rate != 16000 or bits != 16:
                    raise AudioSecurityError(
                        f"Unexpected WAV PCM format (fmt={audio_fmt}, ch={channels}, "
                        f"sr={sample_rate}, bits={bits})"
                    )
                fmt_ok = True
                remaining = chunk_size - len(fmt_body)
                if remaining > 0:
                    fh.seek(remaining, os.SEEK_CUR)
            elif chunk_id == b"data":
                data_bytes = chunk_size
                break
            else:
                fh.seek(chunk_size + (chunk_size % 2), os.SEEK_CUR)

        if not fmt_ok or data_bytes is None:
            raise AudioSecurityError("Decoded WAV missing valid fmt or data chunk")
        if data_bytes <= 0:
            raise AudioSecurityError("Decoded WAV contains zero audio samples")
        return round(data_bytes / float(WAV_BYTES_PER_SECOND), 3)
