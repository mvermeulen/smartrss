"""Milestone 1i unit, boundary, property & static-guard tests (1i-T02..T05, T09, T10, T16).

Covers:
- 1i-T02: SafeHttpClient.fetch_to_file() streaming download, SSRF, redirects, magic bytes,
  Content-Length & chunked size caps, wall/stall timeouts, non-identity encoding, free-space
  callback abort, and atomic temp-file cleanup on every error path.
- 1i-T03: Analytics prefix stripping (all default prefixes, chained, malformed fallback, unsafe
  scheme rejection) and sanitize_enclosure_url edge cases.
- 1i-T04: Real isolated ffmpeg/ffprobe decode & seccomp-BPF enforcement (IPv4 public/Docker,
  IPv6, io_uring_setup, x32 socket -> EPERM; AF_UNIX -> allowed), duration-scaled RLIMIT_CPU
  and wall timeout, disguised M3U8/HLS rejection, disallowed codecs, duration cap, path traversal,
  memory budget <= 2048 MiB, and .work/ WAV cleanup.
- 1i-T05 (unit): Publisher transcript HTML parser across all 3 real-world layouts, non-transcript
  rejection, non-monotonic timestamp rejection, min_words gate, depth/size caps.
- 1i-T09 / 1i-T10 (unit & Hypothesis): Three-level audio config validation & provenance across
  all 19 Level-2 settings, lowered-ceiling warnings, CLI parser, audio policy validation
  (rejecting 'auto'), transcript window slicing with sponsor boundaries, and sync LWW convergence.
- 1i-T16 (static guards): ID-04 job type partition (IO vs LLM) and ID-11 systemd unit guardrails.
"""

from __future__ import annotations

import ast
import asyncio
import gzip
import ipaddress
import re
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st

from smartrss.audio.cache import AudioDiskSpaceError
from smartrss.config import Settings
from smartrss.domain.audio import (
    DEFAULT_AUDIO_ANALYTICS_PREFIXES,
    DEFAULT_AUDIO_POLICY,
    AudioPolicyValidationError,
    bound_transcript_segments,
    compute_next_timestamp_map,
    detect_transcript_quality_flags,
    normalize_audio_policy,
    sanitize_enclosure_url,
    sanitize_transcript_error,
    slice_transcript_window,
    strip_analytics_prefixes,
    validate_audio_language,
    validate_audio_mode,
    validate_keep_audio_days,
)
from smartrss.domain.audio_config import (
    LEVEL2_AUDIO_SPECS,
    AudioConfigValidationError,
    build_effective_audio_config,
    parse_cli_audio_setting_value,
    resolve_effective_feed_audio_policy,
    resolve_effective_level2_int,
    validate_analytics_prefixes,
    validate_level2_audio_setting,
)
from smartrss.domain.audio_transcript import parse_publisher_transcript
from smartrss.domain.sync_merge import merge_feed_field
from smartrss.extract.audio_ops import (
    AudioSecurityError,
    build_ffmpeg_argv,
    build_ffprobe_argv,
    build_seccomp_bpf_instructions,
    compute_decode_limits,
    estimate_wav_bytes,
    inspect_wav_duration,
    sniff_audio_container,
    validate_audio_cache_paths,
    validate_probe_output,
)
from smartrss.extract.client import (
    compute_worst_case_container_memory_mib,
    decode_audio_isolated,
    probe_audio_isolated,
    run_audio_seccomp_probe,
)
from smartrss.security.safe_http import (
    ResponseTooLargeError,
    SafeHttpClient,
    SafeHttpTimeoutError,
    SSRFBlockedError,
    SSRFPolicy,
    UnsupportedEncodingError,
    UnsupportedMediaTypeError,
)
from smartrss.worker.runner import IO_JOB_TYPES, LLM_JOB_TYPES

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "audio"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _unit_dns_resolver(host: str, _port: int) -> list[ipaddress.IPv4Address]:
    lowered = host.lower()
    if lowered in ("localhost", "127.0.0.1", "loopback.test"):
        return [ipaddress.IPv4Address("127.0.0.1")]
    if lowered in ("docker-host.test", "172.17.0.1"):
        return [ipaddress.IPv4Address("172.17.0.1")]
    if lowered in ("private.test", "192.168.1.50"):
        return [ipaddress.IPv4Address("192.168.1.50")]
    return [ipaddress.IPv4Address("93.184.216.34")]


class _MockAudioTransport(httpx.AsyncBaseTransport):
    """Programmable async transport supporting redirects, streaming chunks, and delays."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return await self._handler(request)


class _SlowChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, delay_s: float = 0.0) -> None:
        self._chunks = chunks
        self._delay_s = delay_s

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        for idx, chunk in enumerate(self._chunks):
            if idx > 0 and self._delay_s > 0:
                await asyncio.sleep(self._delay_s)
            yield chunk


def _make_valid_mp3_bytes(tmp_path: Path, *, duration_s: float = 2.0) -> bytes:
    """Generate a real tiny MP3 via ffmpeg for container/decode tests."""
    out = tmp_path / f"gen_{int(duration_s * 1000)}.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration_s}",
            "-ar",
            "44100",
            "-ac",
            "1",
            "-b:a",
            "32k",
            str(out),
        ],
        check=True,
    )
    return out.read_bytes()


def _make_valid_audio_file(tmp_path: Path, ext: str, *, duration_s: float = 2.0) -> Path:
    out = tmp_path / f"{uuid.uuid4()}.{ext}"
    codec_args = {
        "mp3": ["-c:a", "libmp3lame", "-b:a", "32k"],
        "m4a": ["-c:a", "aac", "-b:a", "32k"],
        "ogg": ["-c:a", "libopus", "-b:a", "24k"],
    }[ext]
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration_s}",
            "-ar",
            "48000",
            "-ac",
            "2",
            *codec_args,
            str(out),
        ],
        check=True,
    )
    return out


# ---------------------------------------------------------------------------
# 1i-T02: SafeHttpClient.fetch_to_file()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1i_t02_fetch_to_file_substack_307_and_beehiiv_chunked(tmp_path: Path) -> None:
    """Substack 307 -> CDN binary/octet-stream and beehiiv chunked without Content-Length."""
    mp3_bytes = _make_valid_mp3_bytes(tmp_path, duration_s=1.5)
    policy = SSRFPolicy(resolver=_unit_dns_resolver)

    async def _handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://podcast.example.com/episode.mp3":
            return httpx.Response(
                307,
                headers={"Location": "https://cdn.example.net/audio/ep1.mp3?token=abc"},
                request=req,
            )
        if str(req.url).startswith("https://cdn.example.net/audio/ep1.mp3"):
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "binary/octet-stream",
                    "Content-Length": str(len(mp3_bytes)),
                    "ETag": '"ep1-etag"',
                    "Last-Modified": "Wed, 02 Dec 2026 10:00:00 GMT",
                },
                content=mp3_bytes,
                request=req,
            )
        if str(req.url) == "https://beehiiv.example.com/chunked":
            half = len(mp3_bytes) // 2
            return httpx.Response(
                200,
                headers={"Content-Type": "audio/mpeg"},
                stream=_SlowChunkStream([mp3_bytes[:half], mp3_bytes[half:]]),
                request=req,
            )
        return httpx.Response(404, request=req)

    transport = _MockAudioTransport(_handler)
    client = SafeHttpClient(policy=policy, transport=transport)
    try:
        dest1 = tmp_path / "ep1.bin"
        res1 = await client.fetch_to_file(
            "https://podcast.example.com/episode.mp3",
            dest1,
            max_bytes=5 * 1024 * 1024,
            total_timeout=15.0,
            stall_timeout=5.0,
            sniff_audio_magic=True,
        )
        assert res1.status_code == 200
        assert res1.final_url == "https://cdn.example.net/audio/ep1.mp3?token=abc"
        assert res1.bytes_written == len(mp3_bytes)
        assert res1.sniffed_container == "mp3"
        assert res1.headers.get("etag") == '"ep1-etag"'
        assert dest1.read_bytes() == mp3_bytes
        # Verify Accept-Encoding: identity was sent on audio requests
        assert transport.requests[0].headers.get("accept-encoding") == "identity"

        # Chunked response without Content-Length
        dest2 = tmp_path / "ep2.bin"
        res2 = await client.fetch_to_file(
            "https://beehiiv.example.com/chunked",
            dest2,
            max_bytes=5 * 1024 * 1024,
            total_timeout=15.0,
            stall_timeout=5.0,
            sniff_audio_magic=True,
        )
        assert res2.bytes_written == len(mp3_bytes)
        assert res2.sniffed_container == "mp3"
        assert dest2.read_bytes() == mp3_bytes
        # No leftover .tmp files
        assert not list(await asyncio.to_thread(lambda: list(tmp_path.glob("*.tmp"))))
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_1i_t02_fetch_to_file_rejects_bad_magic_html_sizes_encoding_ssrf_and_timeouts(
    tmp_path: Path,
) -> None:
    """Every error path rejects cleanly and leaves zero orphan .tmp files."""
    policy = SSRFPolicy(resolver=_unit_dns_resolver)
    mp3_bytes = _make_valid_mp3_bytes(tmp_path, duration_s=1.0)

    async def _handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/html-as-mp3":
            return httpx.Response(
                200,
                headers={"Content-Type": "audio/mpeg"},
                content=b"<!doctype html><html><body>Paywall login</body></html>",
                request=req,
            )
        if path == "/bad-ctype":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                content=mp3_bytes,
                request=req,
            )
        if path == "/gzip-audio":
            return httpx.Response(
                200,
                headers={"Content-Type": "audio/mpeg", "Content-Encoding": "gzip"},
                stream=_SlowChunkStream([gzip.compress(mp3_bytes)]),
                request=req,
            )
        if path == "/huge-cl":
            return httpx.Response(
                200,
                headers={"Content-Type": "audio/mpeg", "Content-Length": "999999999"},
                content=mp3_bytes,
                request=req,
            )
        if path == "/huge-chunked":
            return httpx.Response(
                200,
                headers={"Content-Type": "audio/mpeg"},
                stream=_SlowChunkStream([mp3_bytes, b"\x00" * 4096]),
                request=req,
            )
        if path == "/ssrf-redirect":
            return httpx.Response(
                302,
                headers={"Location": "http://docker-host.test:8178/health"},
                request=req,
            )
        if path == "/stall":
            return httpx.Response(
                200,
                headers={"Content-Type": "audio/mpeg"},
                stream=_SlowChunkStream([mp3_bytes[:128], mp3_bytes[128:]], delay_s=0.35),
                request=req,
            )
        if path == "/ok-multi":
            return httpx.Response(
                200,
                headers={"Content-Type": "audio/mpeg"},
                stream=_SlowChunkStream([mp3_bytes[:256], mp3_bytes[256:]]),
                request=req,
            )
        return httpx.Response(404, request=req)

    client = SafeHttpClient(policy=policy, transport=_MockAudioTransport(_handler))
    try:
        # 1. HTML disguised as audio/mpeg -> bad magic
        with pytest.raises(UnsupportedMediaTypeError):
            await client.fetch_to_file(
                "https://pod.example.com/html-as-mp3",
                tmp_path / "f1.bin",
                max_bytes=1024 * 1024,
            )

        # 2. Disallowed Content-Type text/html
        with pytest.raises(UnsupportedMediaTypeError):
            await client.fetch_to_file(
                "https://pod.example.com/bad-ctype",
                tmp_path / "f2.bin",
                max_bytes=1024 * 1024,
            )

        # 3. Non-identity Content-Encoding
        with pytest.raises(UnsupportedEncodingError):
            await client.fetch_to_file(
                "https://pod.example.com/gzip-audio",
                tmp_path / "f3.bin",
                max_bytes=1024 * 1024,
            )

        # 4. Oversized Content-Length
        with pytest.raises(ResponseTooLargeError):
            await client.fetch_to_file(
                "https://pod.example.com/huge-cl",
                tmp_path / "f4.bin",
                max_bytes=1024 * 1024,
            )

        # 5. Oversized chunked stream (no Content-Length)
        with pytest.raises(ResponseTooLargeError):
            await client.fetch_to_file(
                "https://pod.example.com/huge-chunked",
                tmp_path / "f5.bin",
                max_bytes=len(mp3_bytes) + 100,
            )

        # 6. SSRF redirect to Docker bridge IP (172.17.0.1)
        with pytest.raises(SSRFBlockedError):
            await client.fetch_to_file(
                "https://pod.example.com/ssrf-redirect",
                tmp_path / "f6.bin",
                max_bytes=1024 * 1024,
            )

        # 7. Stall timeout
        with pytest.raises(SafeHttpTimeoutError):
            await client.fetch_to_file(
                "https://pod.example.com/stall",
                tmp_path / "f7.bin",
                max_bytes=1024 * 1024,
                total_timeout=5.0,
                stall_timeout=0.1,
            )

        # 8. Mid-stream free_space_check_fn abort
        calls = 0

        def _abort_mid_stream() -> None:
            nonlocal calls
            calls += 1
            if calls >= 1:
                raise AudioDiskSpaceError("Disk floor breached mid-stream")

        with pytest.raises(AudioDiskSpaceError):
            await client.fetch_to_file(
                "https://pod.example.com/ok-multi",
                tmp_path / "f8.bin",
                max_bytes=1024 * 1024,
                free_space_check_fn=_abort_mid_stream,
                free_space_recheck_bytes=100,
            )

        # Zero destination files or temp files left behind
        for idx in range(1, 9):
            assert not (tmp_path / f"f{idx}.bin").exists()
        assert not list(await asyncio.to_thread(lambda: list(tmp_path.glob("*.tmp"))))
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 1i-T03: Analytics prefix stripping & enclosure sanitization
# ---------------------------------------------------------------------------


def test_1i_t03_analytics_prefix_stripping_and_sanitization() -> None:
    """All default prefixes, chained redirects, malformed fallbacks, and unsafe schemes."""
    prefixes = DEFAULT_AUDIO_ANALYTICS_PREFIXES

    # Chartable -> origin
    assert (
        strip_analytics_prefixes(
            "https://chtbl.com/track/ABC123/cdn.example.com/ep1.mp3?token=1", prefixes
        )
        == "https://cdn.example.com/ep1.mp3?token=1"
    )
    # Podsights / pdst.fm
    assert (
        strip_analytics_prefixes("https://pdst.fm/e/media.example.com/show/ep2.mp3", prefixes)
        == "https://media.example.com/show/ep2.mp3"
    )
    # Podtrac
    assert (
        strip_analytics_prefixes(
            "https://dts.podtrac.com/redirect.mp3/audio.example.com/ep3.mp3", prefixes
        )
        == "https://audio.example.com/ep3.mp3"
    )
    # Podscribe
    assert (
        strip_analytics_prefixes("https://pscrb.fm/rss/p/origin.example.com/ep4.m4a", prefixes)
        == "https://origin.example.com/ep4.m4a"
    )
    # OP3
    assert (
        strip_analytics_prefixes("https://op3.dev/e/https://direct.example.com/ep5.mp3", prefixes)
        == "https://direct.example.com/ep5.mp3"
    )
    # Chained prefixes: chtbl -> pdst -> podtrac -> origin
    chained = (
        "https://chtbl.com/track/XYZ/pdst.fm/e/"
        "dts.podtrac.com/redirect.mp3/cdn.example.org/ep6.mp3?sig=ok"
    )
    assert strip_analytics_prefixes(chained, prefixes) == "https://cdn.example.org/ep6.mp3?sig=ok"
    # Malformed remainder falls back safely to original URL
    malformed = "https://chtbl.com/track/XYZ/"
    assert strip_analytics_prefixes(malformed, prefixes) == malformed
    # Unsafe scheme inside remainder falls back safely (never emits javascript: or file:)
    unsafe_inner = "https://op3.dev/e/javascript:alert(1)"
    assert strip_analytics_prefixes(unsafe_inner, prefixes) == unsafe_inner
    unsafe_file = "https://op3.dev/e/file:///etc/passwd"
    assert strip_analytics_prefixes(unsafe_file, prefixes) == unsafe_file

    # Direct sanitize_enclosure_url checks
    assert sanitize_enclosure_url("javascript:alert(1)") is None
    assert sanitize_enclosure_url("file:///tmp/x.mp3") is None
    assert sanitize_enclosure_url("https://user:pass@cdn.example.com/a.mp3") is None
    assert sanitize_enclosure_url("https://cdn.example.com:443/a.mp3?t=1") == (
        "https://cdn.example.com/a.mp3?t=1"
    )
    assert sanitize_enclosure_url("https://cdn.example.com/a\n.mp3") is None


# ---------------------------------------------------------------------------
# 1i-T04: Real isolated ffmpeg/ffprobe decode + seccomp-BPF enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1i_t04_seccomp_blocks_ipv4_ipv6_docker_io_uring_x32_allows_unix() -> None:
    """Real child process verifies seccomp-BPF blocks TCP/IPv6/io_uring/x32 with EPERM (N-2)."""
    probe = await run_audio_seccomp_probe()
    assert probe["ok"] is True
    results = probe["probe"]
    assert results["inet_1_1_1_1"] == "BLOCKED(1)"
    assert results["inet_bridge_8178"] == "BLOCKED(1)"
    assert results["af_inet6"] == "BLOCKED(1)"
    assert results["io_uring_setup"] == "BLOCKED(1)"
    if "x32_socket" in results:
        assert results["x32_socket"] == "BLOCKED(1)"
    assert results["af_unix"] == "ALLOWED"

    # BPF builder sanity for both x86_64 and aarch64
    assert len(build_seccomp_bpf_instructions("x86_64")) > 0
    assert len(build_seccomp_bpf_instructions("aarch64")) > 0
    with pytest.raises(AudioSecurityError):
        build_seccomp_bpf_instructions("sparc64")


@pytest.mark.asyncio
async def test_1i_t04_real_isolated_decode_mp3_m4a_ogg_and_guardrails(tmp_path: Path) -> None:
    """Real ffmpeg/ffprobe decode of MP3, M4A, Ogg -> 16 kHz mono WAV + guardrails."""
    cache_dir = tmp_path / "audio_cache"
    work_dir = cache_dir / ".work"
    cache_dir.mkdir()
    work_dir.mkdir()

    # 1. Valid MP3, M4A, Ogg decode to exact 16 kHz mono 16-bit PCM WAV
    for ext, expected_container in (("mp3", "mp3"), ("m4a", "mp4"), ("ogg", "ogg")):
        src = _make_valid_audio_file(cache_dir, ext, duration_s=1.5)
        assert sniff_audio_container(src.read_bytes()[:64]) == expected_container
        out_wav = work_dir / f"{uuid.uuid4()}.wav"
        probe = await probe_audio_isolated(
            input_path=src,
            output_wav_path=out_wav,
            cache_dir=cache_dir,
            max_duration_seconds=600,
        )
        assert probe.ok is True
        assert probe.duration_s is not None and 1.0 <= probe.duration_s <= 2.5

        decoded = await decode_audio_isolated(
            input_path=src,
            output_wav_path=out_wav,
            cache_dir=cache_dir,
            max_duration_seconds=600,
        )
        assert decoded.ok is True
        assert out_wav.exists()
        assert decoded.duration_s is not None and 1.0 <= decoded.duration_s <= 2.5
        with wave.open(str(out_wav), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getframerate() == 16000
            assert wf.getsampwidth() == 2
        assert abs(inspect_wav_duration(out_wav) - decoded.duration_s) < 0.1
        out_wav.unlink()

    # 2. Disguised M3U8/HLS playlist rejected before ffmpeg
    m3u8_file = cache_dir / f"{uuid.uuid4()}.mp3"
    m3u8_file.write_bytes(b"#EXTM3U\n#EXT-X-VERSION:3\nhttp://172.17.0.1:8178/secret\n")
    assert sniff_audio_container(m3u8_file.read_bytes()) is None
    bad_m3u8_res = await decode_audio_isolated(
        input_path=m3u8_file,
        output_wav_path=work_dir / f"{uuid.uuid4()}.wav",
        cache_dir=cache_dir,
        max_duration_seconds=600,
    )
    assert bad_m3u8_res.ok is False
    assert bad_m3u8_res.status == "skipped_guardrail"

    # 3. Duration cap enforced (3s file with 1s max duration)
    longer = _make_valid_audio_file(cache_dir, "mp3", duration_s=3.0)
    too_long_res = await decode_audio_isolated(
        input_path=longer,
        output_wav_path=work_dir / f"{uuid.uuid4()}.wav",
        cache_dir=cache_dir,
        max_duration_seconds=1,
    )
    assert too_long_res.ok is False
    assert too_long_res.status == "skipped_guardrail"
    assert too_long_res.error is not None and "duration" in too_long_res.error.lower()

    # 4. Path traversal outside cache_dir rejected
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(longer.read_bytes())
    with pytest.raises(AudioSecurityError):
        validate_audio_cache_paths(
            cache_dir=cache_dir,
            input_path=outside,
            output_wav_path=work_dir / f"{uuid.uuid4()}.wav",
        )

    # 5. Disallowed codec & format in ffprobe validation
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {"format": {"format_name": "hls,applehttp", "duration": "10.0"}, "streams": []},
            sniffed_container="mp3",
            max_duration_seconds=600,
        )
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {
                "format": {"format_name": "mp3", "duration": "10.0"},
                "streams": [{"codec_type": "audio", "codec_name": "cook"}],
            },
            sniffed_container="mp3",
            max_duration_seconds=600,
        )

    # 6. Duration-scaled decode limits & memory budget <= 2048 MiB
    lim_30m = compute_decode_limits(30 * 60)
    lim_4h = compute_decode_limits(240 * 60)
    assert lim_30m.cpu_seconds >= 30
    assert lim_4h.cpu_seconds > lim_30m.cpu_seconds
    assert lim_4h.cpu_seconds >= 180
    assert lim_4h.wall_seconds > lim_4h.cpu_seconds
    assert estimate_wav_bytes(10.0, max_duration_seconds=600) >= int(10.0 * 32000)
    assert estimate_wav_bytes(None, max_duration_seconds=600) >= int(600 * 32000)
    assert compute_worst_case_container_memory_mib() <= 2048

    # 7. Static ffmpeg/ffprobe argv includes protocol_whitelist file
    argv_probe = build_ffprobe_argv(longer)
    argv_dec = build_ffmpeg_argv(
        input_path=longer,
        output_wav_path=work_dir / "a.wav",
        container="mp3",
        codec="mp3",
        max_duration_seconds=600,
    )
    assert "-protocol_whitelist" in argv_probe and "file" in argv_probe
    assert "-protocol_whitelist" in argv_dec and "file" in argv_dec
    assert "-vn" in argv_dec and "-sn" in argv_dec and "-dn" in argv_dec


# ---------------------------------------------------------------------------
# 1i-T05 (unit): Publisher transcript HTML parser
# ---------------------------------------------------------------------------


def test_1i_t05_publisher_transcript_parser_all_three_layouts_and_rejections() -> None:
    """All 3 observed production layouts (II-06) parse cleanly with exact counts & speakers."""
    cases = (
        (
            "publisher_transcript_strong.html",
            6,
            [0, 42_000, 88_000, 135_000, 184_000, 231_000],
            ["Nathan Lambert", "Guest Researcher"],
        ),
        (
            "publisher_transcript_span.html",
            6,
            [0, 48_000, 96_000, 142_000, 191_000, 245_000],
            ["Nathan Lambert", "Alex Chen"],
        ),
        (
            "publisher_transcript_substack.html",
            6,
            [0, 52_000, 104_000, 158_000, 210_000, 265_000],
            ["Swyx", "Alessio"],
        ),
    )
    for fname, exp_count, exp_starts, exp_speakers in cases:
        html = (FIXTURES_DIR / fname).read_text(encoding="utf-8")
        parsed = parse_publisher_transcript(html, min_words=50)
        assert parsed is not None, f"Failed to parse {fname}"
        assert parsed.word_count >= 150
        assert len(parsed.segments) == exp_count
        starts = [s["start_ms"] for s in parsed.segments]
        assert starts == exp_starts
        found_speakers = {s.get("speaker") for s in parsed.segments if s.get("speaker")}
        for sp in exp_speakers:
            assert sp in found_speakers, f"Missing speaker {sp!r} in {fname}: {found_speakers}"

    # Body text mentioning "transcript" without a heading is ignored
    no_heading = "<article><p>Read our transcript at 00:10 where we talk.</p></article>"
    assert parse_publisher_transcript(no_heading, min_words=5) is None

    # Fallback layout: inline "Speaker (HH:MM:SS) body" without <strong> wrapper
    inline_speaker_ts = (
        "<h2>Full Transcript</h2>"
        "<p><span>Alice</span> (<span>00:00:05</span>) " + ("systems " * 15) + "</p>"
        "<p><span>Bob</span> (<span>00:00:45</span>) " + ("kernels " * 15) + "</p>"
        "<p><span>Alice</span> (<span>00:01:25</span>) " + ("compilers " * 15) + "</p>"
    )
    parsed_inline = parse_publisher_transcript(inline_speaker_ts, min_words=10)
    assert parsed_inline is not None and len(parsed_inline.segments) == 3
    assert parsed_inline.segments[0]["speaker"] == "Alice"

    # Fewer than min_words rejected
    short_html = (
        "<h2>Transcript</h2>"
        "<p><strong>Host (00:00)</strong> Short intro only.</p>"
        "<p><strong>Guest (00:10)</strong> Very brief reply.</p>"
    )
    assert parse_publisher_transcript(short_html, min_words=200) is None

    # Non-monotonic timestamps (>5s backward jump) rejected
    non_mono = (
        "<h2>Transcript</h2>"
        "<p><strong>Host (05:00)</strong> " + ("word " * 30) + "</p>"
        "<p><strong>Guest (01:00)</strong> " + ("word " * 30) + "</p>"
        "<p><strong>Host (06:00)</strong> " + ("word " * 30) + "</p>"
    )
    assert parse_publisher_transcript(non_mono, min_words=50) is None

    # Size cap (>5 MiB) rejected without crashing
    assert (
        parse_publisher_transcript("<h2>Transcript</h2>" + ("a" * (5 * 1024 * 1024 + 10))) is None
    )


# ---------------------------------------------------------------------------
# 1i-T09 & 1i-T10 (unit + Hypothesis): 3-level config, policy, windows & LWW
# ---------------------------------------------------------------------------


def test_1i_t09_three_level_config_validation_provenance_and_cli_parsing() -> None:
    """All 19 Level-2 specs validate against floors/ceilings and emit provenance."""
    assert len(LEVEL2_AUDIO_SPECS) == 19
    env = Settings(AUDIO_CEILING_MAX_FILE_MB=200, AUDIO_CEILING_MAX_RETENTION_DAYS=30)

    # Valid setting within ceiling
    assert validate_level2_audio_setting("audio_max_file_mb", 150, env) == 150
    # Above Level-1 ceiling -> error naming AUDIO_CEILING_*
    with pytest.raises(AudioConfigValidationError, match="AUDIO_CEILING_MAX_FILE_MB"):
        validate_level2_audio_setting("audio_max_file_mb", 250, env)
    # Below floor -> error
    with pytest.raises(AudioConfigValidationError):
        validate_level2_audio_setting("audio_max_file_mb", 5, env)
    # Invalid language
    with pytest.raises(AudioConfigValidationError):
        validate_level2_audio_setting("audio_default_language", "not-a-lang!", env)
    # Invalid analytics prefixes
    with pytest.raises(AudioConfigValidationError):
        validate_analytics_prefixes(["https://chtbl.com/track/"])

    # CLI value parsing
    assert parse_cli_audio_setting_value("audio_enabled", "false", env) is False
    assert parse_cli_audio_setting_value("audio_max_file_mb", "120", env) == 120
    assert parse_cli_audio_setting_value("audio_analytics_prefixes", "a.com/e/,b.com/t/", env) == [
        "a.com/e/",
        "b.com/t/",
    ]
    with pytest.raises(AudioConfigValidationError):
        parse_cli_audio_setting_value("unknown_key", "1", env)

    # Provenance when Level-1 ceiling was lowered below persisted Level-2 value
    class _StubSettingsRow:
        audio_enabled = True
        audio_retention_days = 60  # exceeds lowered ceiling 30!
        audio_cache_max_gb = 20
        audio_free_space_floor_gb = 5
        audio_max_file_mb = 300  # exceeds lowered ceiling 200!
        audio_max_duration_minutes = 240
        audio_download_stall_seconds = 30
        audio_download_wall_seconds = 600
        audio_transcribe_wall_seconds = 900
        audio_vad_enabled = True
        audio_default_language = "en"
        audio_analytics_prefixes = list(DEFAULT_AUDIO_ANALYTICS_PREFIXES)
        audio_prefer_publisher_transcript = True
        audio_publisher_transcript_min_words = 200
        audio_transcript_window_pad_seconds = 10
        audio_transcript_window_max_words = 900
        audio_transcript_max_segments = 5000
        audio_transcript_max_chars = 400000
        digest_transcript_tiers = False

    entries, warnings = build_effective_audio_config(_StubSettingsRow(), env)
    eff = {e.key: e for e in entries}
    assert eff["audio_max_file_mb"].value == 200
    assert eff["audio_max_file_mb"].source == "env_ceiling"
    assert eff["audio_retention_days"].value == 30
    assert eff["audio_retention_days"].source == "env_ceiling"
    assert any("AUDIO_CEILING_MAX_FILE_MB" in w for w in warnings)
    assert resolve_effective_level2_int(_StubSettingsRow(), env, "audio_max_file_mb") == 200

    # Feed policy resolution
    resolved = resolve_effective_feed_audio_policy(
        {"mode": "on_demand", "language": None, "keep_audio_days": None},
        _StubSettingsRow(),
        env,
    )
    assert resolved.mode == "on_demand"
    assert resolved.language == "en"
    assert resolved.keep_audio_days == 30  # clamped to env ceiling


def test_1i_t09_audio_policy_rejects_auto_and_window_slicing_respects_sponsors() -> None:
    """audio_policy.mode='auto' is rejected in 1i; transcript window stops before sponsor."""
    with pytest.raises(AudioPolicyValidationError, match="auto"):
        validate_audio_mode("auto")
    with pytest.raises(AudioPolicyValidationError):
        normalize_audio_policy({"mode": "auto"}, ceiling_max_retention_days=365)
    with pytest.raises(AudioPolicyValidationError):
        validate_keep_audio_days(500, ceiling_max_retention_days=365)
    with pytest.raises(AudioPolicyValidationError):
        validate_audio_language("en_US")
    assert validate_audio_language("auto", allow_auto=True) == "auto"
    assert sanitize_transcript_error("x" * 500) is not None
    assert len(sanitize_transcript_error("x" * 500) or "") <= 300

    # Segment bounding & quality flags
    repeated = [
        {"start_ms": i * 1000, "end_ms": (i + 1) * 1000, "text": "Thank you for watching"}
        for i in range(6)
    ]
    bounded = bound_transcript_segments(repeated, max_segments=4, max_chars=5000)
    assert bounded.truncated is True
    assert bounded.segment_count == 4
    flags = detect_transcript_quality_flags(
        bounded.segments,
        word_count=bounded.word_count,
        audio_duration_s=300.0,
        no_speech_probs=[0.95, 0.96, 0.92, 0.98],
        truncated=True,
    )
    assert "repeated_segment_loop" in flags
    assert "high_no_speech_ratio" in flags
    assert "low_word_density" in flags
    assert "truncated" in flags

    # II-07 regression: 4 short "Yeah." backchannels on a real clean episode do NOT flag loop
    backchannel_episode = [
        {"start_ms": 0, "end_ms": 5000, "text": "We discussed quantization and latency."},
        {"start_ms": 61_350, "end_ms": 61_500, "text": "Yeah."},
        {"start_ms": 61_600, "end_ms": 61_800, "text": "Yeah."},
        {"start_ms": 61_900, "end_ms": 62_100, "text": "Yeah."},
        {"start_ms": 62_200, "end_ms": 62_500, "text": "Yeah."},
        {"start_ms": 63_000, "end_ms": 70_000, "text": "Then we covered memory bandwidth limits."},
    ]
    clean_flags = detect_transcript_quality_flags(
        backchannel_episode,
        word_count=400,
        audio_duration_s=120.0,
        no_speech_probs=[0.05] * 6,
        truncated=False,
    )
    assert "repeated_segment_loop" not in clean_flags

    # Window slicing stops BEFORE a sponsor timestamp (no sponsor spillover into editorial entry)
    entries = [
        {"entry_id": "e1", "timestamp_seconds": 60, "is_sponsor": False},
        {"entry_id": "e_sponsor", "timestamp_seconds": 120, "is_sponsor": True},
        {"entry_id": "e2", "timestamp_seconds": 180, "is_sponsor": False},
    ]
    next_map = compute_next_timestamp_map(entries)
    assert next_map["e1"] == 120
    assert next_map["e_sponsor"] == 180
    assert next_map["e2"] is None

    segments = [
        {"start_ms": 55_000, "end_ms": 70_000, "text": "Editorial architecture discussion."},
        {"start_ms": 115_000, "end_ms": 125_000, "text": "SPONSOR AD BUY MATTRESS NOW."},
        {"start_ms": 185_000, "end_ms": 200_000, "text": "Second technical topic."},
    ]
    w1 = slice_transcript_window(
        segments,
        timestamp_seconds=60,
        next_timestamp_seconds=next_map["e1"],
        pad_seconds=10,
        max_words=900,
    )
    assert "Editorial architecture discussion." in w1
    # Segment 2 starts at 115s < 120s (next_ts=120s); also verify hard boundary at 120s:
    segments2 = [
        {"start_ms": 60_000, "end_ms": 110_000, "text": "Pure editorial segment."},
        {"start_ms": 122_000, "end_ms": 150_000, "text": "SPONSOR AD MUST NOT APPEAR."},
    ]
    w1_strict = slice_transcript_window(
        segments2,
        timestamp_seconds=60,
        next_timestamp_seconds=120,
        pad_seconds=10,
        max_words=900,
    )
    assert "Pure editorial segment." in w1_strict
    assert "SPONSOR AD MUST NOT APPEAR." not in w1_strict


@hyp_settings(max_examples=40, deadline=None)
@given(
    mode_a=st.sampled_from(["off", "on_demand"]),
    mode_b=st.sampled_from(["off", "on_demand"]),
    lang_a=st.sampled_from([None, "en", "fr", "auto"]),
    lang_b=st.sampled_from([None, "en", "de", "auto"]),
    days_a=st.sampled_from([None, 0, 7, 30]),
    days_b=st.sampled_from([None, 0, 14, 60]),
    ts_a=st.integers(min_value=1, max_value=100),
    ts_b=st.integers(min_value=1, max_value=100),
)
def test_1i_t10_property_audio_policy_lww_convergence(
    mode_a: str,
    mode_b: str,
    lang_a: str | None,
    lang_b: str | None,
    days_a: int | None,
    days_b: int | None,
    ts_a: int,
    ts_b: int,
) -> None:
    """Two-device out-of-order audio_policy.{mode,language,keep_audio_days} mutations converge."""
    from datetime import UTC, datetime, timedelta

    base = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    epoch = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    t_a = base + timedelta(seconds=ts_a)
    t_b = base + timedelta(seconds=ts_b)
    ops_a = [
        ("audio_policy.mode", mode_a, t_a),
        ("audio_policy.language", lang_a, t_a),
        ("audio_policy.keep_audio_days", days_a, t_a),
    ]
    ops_b = [
        ("audio_policy.mode", mode_b, t_b),
        ("audio_policy.language", lang_b, t_b),
        ("audio_policy.keep_audio_days", days_b, t_b),
    ]

    def _run(ops: list[tuple[str, Any, datetime]]) -> tuple[dict[str, Any], dict[str, datetime]]:
        vals: dict[str, Any] = {
            "audio_policy.mode": DEFAULT_AUDIO_POLICY["mode"],
            "audio_policy.language": DEFAULT_AUDIO_POLICY["language"],
            "audio_policy.keep_audio_days": DEFAULT_AUDIO_POLICY["keep_audio_days"],
        }
        ts_map: dict[str, datetime] = {k: epoch for k in vals}
        for field, val, ts in ops:
            _, new_val, new_ts = merge_feed_field(
                field=field,
                current_value=vals[field],
                stored_ts=ts_map[field],
                new_value=val,
                effective_ts=ts,
            )
            vals[field] = new_val
            ts_map[field] = new_ts
        return vals, ts_map

    vals_ab, ts_ab = _run(ops_a + ops_b)
    vals_ba, ts_ba = _run(ops_b + ops_a)
    assert vals_ab == vals_ba
    assert ts_ab == ts_ba


# ---------------------------------------------------------------------------
# 1i-T16 (static guards): ID-04 job type partition & ID-11 systemd unit
# ---------------------------------------------------------------------------


def test_1i_t16_static_id04_every_enqueued_job_type_partitioned() -> None:
    """ID-04: Every job_type literal enqueued in backend/src is in IO XOR LLM_JOB_TYPES."""
    io_set = set(IO_JOB_TYPES)
    llm_set = set(LLM_JOB_TYPES)
    assert io_set.isdisjoint(llm_set)
    all_known = io_set | llm_set
    assert {"fetch_audio", "transcribe_audio", "ground_digest_transcript"} <= all_known
    assert "fetch_audio" in IO_JOB_TYPES
    assert "transcribe_audio" in LLM_JOB_TYPES
    assert "ground_digest_transcript" in LLM_JOB_TYPES

    src_root = REPO_ROOT / "backend" / "src" / "smartrss"
    found: set[str] = set()
    for py_file in src_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name not in ("enqueue_job", "Job"):
                continue
            for kw in node.keywords:
                if (
                    kw.arg == "job_type"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    found.add(kw.value.value)
    assert found, "Expected to discover enqueued job_type literals"
    unmapped = found - all_known
    assert not unmapped, f"Unclassified job_type(s) not in IO_JOB_TYPES/LLM_JOB_TYPES: {unmapped}"


def test_1i_t16_static_id11_systemd_unit_hardening() -> None:
    """ID-11: deploy/systemd/smartrss-whisper.service pins bridge IP, --public, no --convert."""
    unit_path = REPO_ROOT / "deploy" / "systemd" / "smartrss-whisper.service"
    text = unit_path.read_text(encoding="utf-8")
    non_comment_lines = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    assert "--public" in non_comment_lines
    assert "172.17.0.1" in non_comment_lines or "WHISPER_BIND_HOST" in non_comment_lines
    assert "8178" in non_comment_lines or "WHISPER_PORT" in non_comment_lines
    assert "Restart=on-failure" in non_comment_lines
    assert "--convert" not in non_comment_lines

    env_example = (REPO_ROOT / "deploy" / "systemd" / "smartrss-whisper.env.example").read_text(
        encoding="utf-8"
    )
    env_non_comment = "\n".join(
        line for line in env_example.splitlines() if not line.lstrip().startswith("#")
    )
    assert "172.17.0.1" in env_non_comment
    assert "8178" in env_non_comment
    assert not re.search(r"0\.0\.0\.0", env_non_comment)


def test_shipped_systemd_units_exec_lines_start_with_absolute_path() -> None:
    """Regression (v1.0 release audit): systemd never expands a variable in the executable position.

    `ExecStart=${WHISPER_SERVER_BIN} ...` made a freshly installed smartrss-whisper.service fail
    with "Command ${WHISPER_SERVER_BIN} is not executable"; the unit must go through `/usr/bin/env`.
    """
    units = sorted((REPO_ROOT / "deploy" / "systemd").glob("*.service"))
    assert units
    checked = 0
    for unit_path in units:
        for line in unit_path.read_text(encoding="utf-8").splitlines():
            match = re.match(r"^Exec(?:Start|StartPre|StartPost|Stop|Reload)=(.*)$", line.strip())
            if match is None:
                continue
            command = match.group(1).lstrip("-@:+!")
            checked += 1
            assert command.startswith("/"), f"{unit_path.name}: {line.strip()}"
    assert checked >= len(units)

    whisper = (REPO_ROOT / "deploy" / "systemd" / "smartrss-whisper.service").read_text(
        encoding="utf-8"
    )
    assert "ExecStart=/usr/bin/env ${WHISPER_SERVER_BIN} " in whisper
