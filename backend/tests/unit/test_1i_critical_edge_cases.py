"""Milestone 1i thorough edge-case unit tests for critical modules (>= 90% coverage gate)."""

from __future__ import annotations

import struct
import uuid
import wave
from pathlib import Path

import httpx
import pytest

from smartrss.audio.transcriber import (
    TranscriberAdapter,
    TranscriberBadAudioError,
    TranscriberUnavailableError,
    compute_effective_read_timeout,
)
from smartrss.config import Settings
from smartrss.domain.audio import (
    AudioPolicyValidationError,
    bound_transcript_segments,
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
    AudioConfigValidationError,
    parse_cli_audio_setting_value,
    resolve_effective_feed_audio_policy,
    validate_analytics_prefixes,
    validate_level2_audio_setting,
)
from smartrss.domain.audio_transcript import parse_publisher_transcript
from smartrss.extract.audio_ops import (
    AudioSecurityError,
    inspect_wav_duration,
    sniff_audio_container,
    validate_audio_cache_paths,
    validate_probe_output,
)


def test_domain_audio_validation_and_truncation_edge_cases() -> None:
    """Exercise all error & boundary branches in smartrss.domain.audio."""
    # sanitize_enclosure_url edge cases
    assert sanitize_enclosure_url(None) is None
    assert sanitize_enclosure_url("   ") is None
    assert sanitize_enclosure_url("https://example.com/" + "a" * 2100) is None
    assert sanitize_enclosure_url("http://example.com:80/a.mp3") == "http://example.com/a.mp3"
    assert (
        sanitize_enclosure_url("https://example.com:8443/a.mp3") == "https://example.com:8443/a.mp3"
    )
    assert sanitize_enclosure_url("https://[2001:db8::1]/a.mp3") == "https://[2001:db8::1]/a.mp3"
    assert sanitize_enclosure_url("https://example.com:99999/a.mp3") is None

    # sanitize_transcript_error
    assert sanitize_transcript_error(None) is None
    assert sanitize_transcript_error("   \x00\x01  ") is None
    assert sanitize_transcript_error("line1\n\tline2") == "line1 line2"

    # validate_audio_language / mode / keep_audio_days / normalize_audio_policy
    with pytest.raises(AudioPolicyValidationError):
        validate_audio_language("")
    with pytest.raises(AudioPolicyValidationError):
        validate_audio_language("auto", allow_auto=False)
    with pytest.raises(AudioPolicyValidationError):
        validate_audio_mode(123)
    with pytest.raises(AudioPolicyValidationError):
        validate_audio_mode("bogus")
    with pytest.raises(AudioPolicyValidationError):
        validate_keep_audio_days(True, ceiling_max_retention_days=365)  # type: ignore[arg-type]
    with pytest.raises(AudioPolicyValidationError):
        validate_keep_audio_days("abc", ceiling_max_retention_days=365)  # type: ignore[arg-type]
    with pytest.raises(AudioPolicyValidationError):
        validate_keep_audio_days(-1, ceiling_max_retention_days=365)
    assert validate_keep_audio_days(None, ceiling_max_retention_days=365) is None
    assert validate_keep_audio_days(0, ceiling_max_retention_days=365) == 0

    assert normalize_audio_policy(None)["mode"] == "on_demand"
    with pytest.raises(AudioPolicyValidationError):
        normalize_audio_policy(["bad"])  # type: ignore[arg-type]
    with pytest.raises(AudioPolicyValidationError):
        normalize_audio_policy({"mode": "on_demand", "extra": 1})
    # enforce_ceiling=False permits up to 3650
    pol_no_ceil = normalize_audio_policy(
        {"mode": "off", "language": "  ", "keep_audio_days": 500},
        ceiling_max_retention_days=30,
        enforce_ceiling=False,
    )
    assert pol_no_ceil == {"mode": "off", "language": None, "keep_audio_days": 500}

    # strip_analytics_prefixes edge cases
    assert strip_analytics_prefixes("", ["chtbl.com/track/"]) == ""
    assert (
        strip_analytics_prefixes("https://cdn.example.com/a.mp3", [])
        == "https://cdn.example.com/a.mp3"
    )
    assert strip_analytics_prefixes("https://cdn.example.com/a.mp3", ["https://ignored.com/"]) == (
        "https://cdn.example.com/a.mp3"
    )
    assert strip_analytics_prefixes("ftp://cdn.example.com/a.mp3", ["chtbl.com/track/"]) == (
        "ftp://cdn.example.com/a.mp3"
    )
    assert (
        strip_analytics_prefixes(
            "https://chtbl.com/track/ID/https://origin.example.com/ep.mp3",
            ["chtbl.com/track/"],
        )
        == "https://origin.example.com/ep.mp3"
    )
    assert (
        strip_analytics_prefixes(
            "https://chtbl.com/track/ID/file:///etc/passwd",
            ["chtbl.com/track/"],
        )
        == "https://chtbl.com/track/ID/file:///etc/passwd"
    )
    assert (
        strip_analytics_prefixes(
            "https://chtbl.com:443/track/ID/cdn.example.com/ep.mp3",
            ["chtbl.com:443/track/"],
        )
        == "https://cdn.example.com/ep.mp3"
    )
    assert (
        strip_analytics_prefixes("https://chtbl.com/track/ONLY_ID", ["chtbl.com/track/"])
        == "https://chtbl.com/track/ONLY_ID"
    )

    # bound_transcript_segments char cap & empty segments
    res_char_cap = bound_transcript_segments(
        [
            {"start_ms": 0, "end_ms": 1000, "text": ""},
            {"start_ms": 1000, "end_ms": 2000, "text": "hello world", "speaker": "Host"},
            {"start_ms": 2000, "end_ms": 3000, "text": "x" * 200},
        ],
        max_segments=100,
        max_chars=30,
    )
    assert res_char_cap.truncated is True
    assert res_char_cap.char_count <= 30

    # detect_transcript_quality_flags immediate repeat ratio >= 15% (over >= 10 segments)
    adj_repeats = [
        {
            "start_ms": i * 1000,
            "end_ms": (i + 1) * 1000,
            "text": f"repeated hallucinated phrase {i // 2}",
        }
        for i in range(12)
    ]
    flags_rep = detect_transcript_quality_flags(
        adj_repeats, word_count=24, audio_duration_s=12.0, no_speech_probs=[], truncated=False
    )
    assert "repeated_segment_loop" in flags_rep

    # slice_transcript_window word cap truncation & empty
    assert slice_transcript_window([], timestamp_seconds=0, next_timestamp_seconds=None) == ""
    long_segs = [
        {"start_ms": 10_000, "end_ms": 20_000, "text": " ".join(f"w{i}" for i in range(40))},
        {"start_ms": 20_000, "end_ms": 30_000, "text": " ".join(f"z{i}" for i in range(40))},
    ]
    w_capped = slice_transcript_window(
        long_segs, timestamp_seconds=10, next_timestamp_seconds=None, pad_seconds=5, max_words=20
    )
    assert len(w_capped.split()) <= 20


def test_domain_audio_config_edge_cases() -> None:
    """Exercise all validation & CLI parsing branches in smartrss.domain.audio_config."""
    env = Settings()
    with pytest.raises(AudioConfigValidationError):
        validate_analytics_prefixes("not-a-list")
    with pytest.raises(AudioConfigValidationError):
        validate_analytics_prefixes([f"h{i}.com/t/" for i in range(70)])
    with pytest.raises(AudioConfigValidationError):
        validate_analytics_prefixes([""])
    with pytest.raises(AudioConfigValidationError):
        validate_analytics_prefixes(["bad prefix with spaces/"])
    assert validate_analytics_prefixes(["chtbl.com/track", "CHTBL.COM/track/"]) == [
        "chtbl.com/track/"
    ]

    with pytest.raises(AudioConfigValidationError):
        validate_level2_audio_setting("nonexistent_key", 1, env)
    with pytest.raises(AudioConfigValidationError):
        validate_level2_audio_setting("audio_enabled", "yes", env)
    with pytest.raises(AudioConfigValidationError):
        validate_level2_audio_setting("audio_max_file_mb", True, env)
    with pytest.raises(AudioConfigValidationError):
        validate_level2_audio_setting("audio_max_file_mb", "300", env)

    # CLI value parsing errors & JSON array syntax
    assert parse_cli_audio_setting_value("audio_enabled", "1", env) is True
    assert parse_cli_audio_setting_value("audio_enabled", "no", env) is False
    with pytest.raises(AudioConfigValidationError):
        parse_cli_audio_setting_value("audio_enabled", "maybe", env)
    with pytest.raises(AudioConfigValidationError):
        parse_cli_audio_setting_value("audio_max_file_mb", "abc", env)
    assert parse_cli_audio_setting_value(
        "audio_analytics_prefixes", "op3.dev/e/,pdst.fm/e/", env
    ) == ["op3.dev/e/", "pdst.fm/e/"]
    assert parse_cli_audio_setting_value("audio_default_language", "fr", env) == "fr"

    # resolve_effective_feed_audio_policy with overrides and disabled audio
    class _AppS:
        audio_enabled = False
        audio_retention_days = 14
        audio_default_language = "en"

    res_dis = resolve_effective_feed_audio_policy(
        {"mode": "on_demand", "language": "de", "keep_audio_days": 5},
        _AppS(),
        env,
    )
    assert res_dis.language == "de"
    assert res_dis.keep_audio_days == 5
    assert res_dis.mode == "on_demand"


def test_domain_audio_transcript_all_variants_and_safety_caps() -> None:
    """Cover bold-heading, separate-speaker, inline-ts, stop headings, script skip & depth."""
    # 1. Bold-only heading + "<p><strong>Speaker</strong> (00:01:20): text</p>" + stop heading
    html = (
        "<p><strong>Transcript</strong></p>"
        "<p>Automatically transcribed by host engine.</p>"
        "<script>00:00:00 malicious script text should be ignored</script>"
        "<style>.ts { color: red; }</style>"
        "<p><strong>Alice</strong> (00:00:00): " + ("systems engineering topic " * 12) + "</p>"
        "<p><strong>Bob</strong> (00:01:15): " + ("memory bandwidth scaling " * 12) + "</p>"
        "<p>[00:02:30] Alice: " + ("deterministic verification harness " * 12) + "</p>"
        "<h2>Comments</h2>"
        "<p>[00:03:00] Commenter: Should stop before comments section.</p>"
    )
    parsed = parse_publisher_transcript(html, min_words=50)
    assert parsed is not None
    assert len(parsed.segments) == 3
    assert "malicious" not in parsed.text
    assert "Commenter" not in parsed.text

    # 2. Invalid out-of-range timestamp (99:99:99) ignored
    bad_ts = (
        "<h2>Transcript</h2>"
        "<p><strong>99:99:99</strong> " + ("word " * 30) + "</p>"
        "<p><strong>00:99</strong> " + ("word " * 30) + "</p>"
        "<p><strong>01:00</strong> " + ("word " * 30) + "</p>"
    )
    assert parse_publisher_transcript(bad_ts, min_words=20) is None

    # 3. Deeply nested DOM (>128) handled safely without recursion error
    deep_html = "<div>" * 160 + "<h2>Transcript</h2><p>00:00 hi</p>" + "</div>" * 160
    assert parse_publisher_transcript(deep_html, min_words=1) is None

    # 4. Empty/None input + continuation lines + <br> + non-bold span + speaker cleanup + >1 MiB cap
    assert parse_publisher_transcript(None) is None
    assert parse_publisher_transcript("   ") is None
    html_cont = (
        "<div><h2>Episode Transcript</h2>"
        "<p><strong>00:00:05 Host:</strong> First segment line one<br>"
        "continuation text with enough " + ("words " * 15) + "</p>"
        "<p>Extra continuation paragraph without timestamp that attaches cleanly.</p>"
        "<p><strong>00:01:10</strong> " + ("second speakerless segment text " * 10) + "</p>"
        "<p><strong>00:02:20 " + ("X" * 90) + ":</strong> " + ("third segment text " * 10) + "</p>"
        "<h2>Related Posts</h2>"
        "<p><strong>00:03:00 After:</strong> Should not be included.</p></div>"
    )
    p_cont = parse_publisher_transcript(html_cont, min_words=50)
    assert p_cont is not None
    assert len(p_cont.segments) == 3
    assert "attaches cleanly" in p_cont.text
    assert "Should not be included" not in p_cont.text

    # Backward timestamp jump is rejected
    html_jitter = (
        "<h2>Transcript</h2>"
        "<p><strong>00:10</strong> " + ("alpha " * 20) + "</p>"
        "<p><strong>00:08</strong> " + ("beta " * 20) + "</p>"
        "<p><strong>00:25</strong> " + ("gamma " * 20) + "</p>"
    )
    assert parse_publisher_transcript(html_jitter, min_words=40) is None


def test_extract_audio_ops_edge_cases(tmp_path: Path) -> None:
    """Cover magic sniffing, path jail symlinks, probe validations & WAV inspection errors."""
    # Sniffer cases
    assert sniff_audio_container(b"") is None
    assert sniff_audio_container(b"ID3\x03\x00\x00\x00\x00\x00\x00") == "mp3"
    assert sniff_audio_container(b"\xff\xfb\x90\x00" + b"\x00" * 16) == "mp3"
    assert sniff_audio_container(b"OggS\x00\x02" + b"\x00" * 16) == "ogg"
    assert sniff_audio_container(b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 16) == "mp4"
    assert (
        sniff_audio_container(b"RIFF\x24\x00\x00\x00WAVEfmt ") is None
    )  # WAV not an accepted remote container

    # Path jail edge cases (symlinks, missing file, bad .work name)
    cache_dir = tmp_path / "cache"
    work_dir = cache_dir / ".work"
    cache_dir.mkdir()
    work_dir.mkdir()
    real_in = cache_dir / f"{uuid.uuid4()}.mp3"
    real_in.write_bytes(b"ID3" + b"\x00" * 32)
    sym_in = cache_dir / f"{uuid.uuid4()}.mp3"
    sym_in.symlink_to(real_in)
    out_wav = work_dir / f"{uuid.uuid4()}.wav"

    with pytest.raises(AudioSecurityError, match="symlink"):
        validate_audio_cache_paths(cache_dir=cache_dir, input_path=sym_in, output_wav_path=out_wav)
    with pytest.raises(AudioSecurityError, match="does not exist"):
        validate_audio_cache_paths(
            cache_dir=cache_dir,
            input_path=cache_dir / f"{uuid.uuid4()}.mp3",
            output_wav_path=out_wav,
        )
    sym_out = work_dir / f"{uuid.uuid4()}.wav"
    sym_out.symlink_to(real_in)
    with pytest.raises(AudioSecurityError, match="symlink"):
        validate_audio_cache_paths(cache_dir=cache_dir, input_path=real_in, output_wav_path=sym_out)
    with pytest.raises(AudioSecurityError, match=".work"):
        validate_audio_cache_paths(
            cache_dir=cache_dir, input_path=real_in, output_wav_path=work_dir / "bad.wav"
        )

    # Probe output validations
    with pytest.raises(AudioSecurityError):
        validate_probe_output({}, sniffed_container="mp3", max_duration_seconds=600)
    res_na_dur = validate_probe_output(
        {
            "format": {"format_name": "mp3", "duration": "not-a-num"},
            "streams": [{"codec_type": "audio", "codec_name": "mp3"}],
        },
        sniffed_container="mp3",
        max_duration_seconds=600,
    )
    assert res_na_dur.duration_s is None
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {"format": {"format_name": "mp3", "duration": "10"}, "streams": ["not-a-dict"]},
            sniffed_container="mp3",
            max_duration_seconds=600,
        )
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {
                "format": {"format_name": "mp3", "duration": "10"},
                "streams": [{"codec_type": "video", "codec_name": "h264"}],
            },
            sniffed_container="mp3",
            max_duration_seconds=600,
        )
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {
                "format": {"format_name": "mp3", "duration": "999"},
                "streams": [{"codec_type": "audio", "codec_name": "mp3"}],
            },
            sniffed_container="mp3",
            max_duration_seconds=60,
        )
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {"format": {"format_name": "mp3", "duration": "10"}, "streams": []},
            sniffed_container="mp3",
            max_duration_seconds=600,
        )
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {
                "format": {"format_name": "ogg", "duration": "10"},
                "streams": [{"codec_type": "audio", "codec_name": "opus"}],
            },
            sniffed_container="mp3",
            max_duration_seconds=600,
        )
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {
                "format": {"format_name": "mp3", "duration": "10"},
                "streams": [{"codec_type": "audio", "codec_name": "cook"}],
            },
            sniffed_container="mp4",
            max_duration_seconds=600,
        )
    assert (
        validate_probe_output(
            {
                "format": {"format_name": "mov,mp4,m4a", "duration": "10"},
                "streams": [{"codec_type": "audio", "codec_name": "aac"}],
            },
            sniffed_container="mp4",
            max_duration_seconds=600,
        ).codec
        == "aac"
    )
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {
                "format": {"format_name": "ogg", "duration": "10"},
                "streams": [{"codec_type": "audio", "codec_name": "flac"}],
            },
            sniffed_container="ogg",
            max_duration_seconds=600,
        )
    assert (
        validate_probe_output(
            {
                "format": {"format_name": "ogg", "duration": "10"},
                "streams": [{"codec_type": "audio", "codec_name": "vorbis"}],
            },
            sniffed_container="ogg",
            max_duration_seconds=600,
        ).codec
        == "vorbis"
    )
    with pytest.raises(AudioSecurityError):
        validate_probe_output(
            {
                "format": {"format_name": "wav", "duration": "10"},
                "streams": [{"codec_type": "audio", "codec_name": "pcm_s16le"}],
            },
            sniffed_container="wav",  # type: ignore[arg-type]
            max_duration_seconds=600,
        )

    # inspect_wav_duration errors: corrupt, wrong channels, width, framerate, 0 frames
    bad_wav = work_dir / "corrupt.wav"
    bad_wav.write_bytes(b"not a wav")
    with pytest.raises(AudioSecurityError):
        inspect_wav_duration(bad_wav)
    wrong_ch = work_dir / "wrong_ch.wav"
    with wave.open(str(wrong_ch), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<hh", 0, 0))
    with pytest.raises(AudioSecurityError):
        inspect_wav_duration(wrong_ch)
    wrong_sw = work_dir / "wrong_sw.wav"
    with wave.open(str(wrong_sw), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(1)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00")
    with pytest.raises(AudioSecurityError):
        inspect_wav_duration(wrong_sw)
    wrong_sr = work_dir / "wrong_sr.wav"
    with wave.open(str(wrong_sr), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(struct.pack("<hh", 0, 0))
    with pytest.raises(AudioSecurityError):
        inspect_wav_duration(wrong_sr)
    empty_wav = work_dir / "empty.wav"
    with wave.open(str(empty_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"")
    with pytest.raises(AudioSecurityError):
        inspect_wav_duration(empty_wav)
    # Missing file & malformed >=44-byte RIFF/WAVE headers
    with pytest.raises(AudioSecurityError):
        inspect_wav_duration(work_dir / "does_not_exist.wav")
    bad_riff = work_dir / "bad_riff.wav"
    bad_riff.write_bytes(b"NOT_RIFF_DATA" + b"\x00" * 64)
    with pytest.raises(AudioSecurityError, match="RIFF/WAVE"):
        inspect_wav_duration(bad_riff)
    trunc_fmt = work_dir / "trunc_fmt.wav"
    trunc_fmt.write_bytes(
        b"RIFF"
        + (40).to_bytes(4, "little")
        + b"WAVEfmt "
        + (8).to_bytes(4, "little")
        + b"\x00" * 30
    )
    with pytest.raises(AudioSecurityError, match="Truncated"):
        inspect_wav_duration(trunc_fmt)
    no_data = work_dir / "no_data.wav"
    no_data.write_bytes(
        b"RIFF"
        + (40).to_bytes(4, "little")
        + b"WAVEJUNK"
        + (4).to_bytes(4, "little")
        + b"\x00" * 40
    )
    with pytest.raises(AudioSecurityError, match="missing valid"):
        inspect_wav_duration(no_data)
    ext_fmt = work_dir / "ext_fmt.wav"
    fmt_payload = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16) + b"\x00" * 64  # 80 bytes > 64
    ext_fmt.write_bytes(
        b"RIFF"
        + (120).to_bytes(4, "little")
        + b"WAVEfmt "
        + len(fmt_payload).to_bytes(4, "little")
        + fmt_payload
        + b"data"
        + (32000).to_bytes(4, "little")
        + b"\x00" * 32000
    )
    assert inspect_wav_duration(ext_fmt) == 1.0


@pytest.mark.asyncio
async def test_transcriber_adapter_fallback_and_error_edges(tmp_path: Path) -> None:
    """Cover TranscriberAdapter text fallback, non-dict JSON, unexpected status & timeouts."""
    assert compute_effective_read_timeout(wall_timeout_seconds=300, audio_duration_s=None) == 300.0
    assert compute_effective_read_timeout(wall_timeout_seconds=300, audio_duration_s=0.0) == 300.0

    wav = tmp_path / "t.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<" + "h" * 16000, *([0] * 16000)))

    mode = ["text_only"]

    class _T(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            async for _ in request.stream:
                pass
            if mode[0] == "text_only":
                return httpx.Response(
                    200, json={"text": "Fallback single segment text"}, request=request
                )
            if mode[0] == "empty_all":
                return httpx.Response(200, json={"text": "   "}, request=request)
            if mode[0] == "list_json":
                return httpx.Response(200, json=[1, 2, 3], request=request)
            if mode[0] == "status_418":
                return httpx.Response(418, content=b"teapot", request=request)
            if mode[0] == "health_weird":
                return httpx.Response(500, content=b"not-json", request=request)
            return httpx.Response(
                200,
                json={"segments": [{"start": "bad", "end": "bad", "text": "ok"}]},
                request=request,
            )

    adapter = TranscriberAdapter(
        Settings(TRANSCRIBER_BASE_URL="http://172.17.0.1:8178", TRANSCRIBER_VAD_AVAILABLE=True),
        transport=_T(),
    )
    async with adapter:
        r1 = await adapter.transcribe_wav(
            wav, language="en", vad_enabled=False, wall_timeout_seconds=120, audio_duration_s=1.0
        )
        assert r1.text == "Fallback single segment text"

        mode[0] = "empty_all"
        with pytest.raises(TranscriberBadAudioError):
            await adapter.transcribe_wav(
                wav,
                language="en",
                vad_enabled=False,
                wall_timeout_seconds=120,
                audio_duration_s=1.0,
            )

        mode[0] = "list_json"
        with pytest.raises(TranscriberBadAudioError):
            await adapter.transcribe_wav(
                wav,
                language="en",
                vad_enabled=False,
                wall_timeout_seconds=120,
                audio_duration_s=1.0,
            )

        mode[0] = "status_418"
        with pytest.raises(TranscriberUnavailableError):
            await adapter.transcribe_wav(
                wav,
                language="en",
                vad_enabled=False,
                wall_timeout_seconds=120,
                audio_duration_s=1.0,
            )

        mode[0] = "health_weird"
        h = await adapter.check_health(force=True)
        assert h.status == "unreachable"

        mode[0] = "bad_ts_seg"
        r_bad_ts = await adapter.transcribe_wav(
            wav, language="en", vad_enabled=False, wall_timeout_seconds=120, audio_duration_s=1.0
        )
        assert r_bad_ts.segments[0]["start_ms"] == 0


@pytest.mark.asyncio
async def test_1i_edge_extract_client_and_audio_transcript_and_safe_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _parse_audio_runner_response, run_audio_seccomp_probe, audio_transcript & safe_http."""
    from smartrss.domain.audio_transcript import (
        _clean_speaker,
        _parse_ts_to_ms,
        parse_publisher_transcript,
    )
    from smartrss.extract import client as extract_client
    from smartrss.security.safe_http import (
        SafeHttpClient,
        SafeHttpError,
        SSRFPolicy,
        TooManyRedirectsError,
        UnsupportedMediaTypeError,
    )

    # 1. extract/client.py audio runner response parsing & seccomp probe error branches
    r_err = extract_client._parse_audio_runner_response(0, b"{}", "proc boom")
    assert not r_err.ok and r_err.error == "proc boom"
    r_rc = extract_client._parse_audio_runner_response(2, None, None)
    assert not r_rc.ok and "exited with code 2" in (r_rc.error or "")
    r_bad_json = extract_client._parse_audio_runner_response(0, b"not-json", None)
    assert not r_bad_json.ok and "Invalid JSON" in (r_bad_json.error or "")
    r_list = extract_client._parse_audio_runner_response(0, b"[1, 2]", None)
    assert not r_list.ok and "Unexpected decoder JSON" in (r_list.error or "")

    async def _fake_probe_err(**_kwargs: object) -> tuple[int, bytes | None, str | None]:
        return (1, None, "probe crashed")

    monkeypatch.setattr(extract_client, "_run_isolated_subprocess", _fake_probe_err)
    with pytest.raises(RuntimeError, match="probe crashed"):
        await extract_client.run_audio_seccomp_probe()

    async def _fake_probe_list(**_kwargs: object) -> tuple[int, bytes | None, str | None]:
        return (0, b"[1, 2]", None)

    monkeypatch.setattr(extract_client, "_run_isolated_subprocess", _fake_probe_list)
    with pytest.raises(RuntimeError, match="Invalid seccomp probe JSON"):
        await extract_client.run_audio_seccomp_probe()

    # 2. domain/audio_transcript.py timestamp edge cases & non-monotonic / truncation / short words
    assert _parse_ts_to_ms("not-a-ts") is None
    assert _parse_ts_to_ms("99:99:99") is None
    assert _parse_ts_to_ms("00:75") is None
    assert _parse_ts_to_ms("1:2:3:4") is None
    assert _parse_ts_to_ms("01:02:03") == 3_723_000
    assert _clean_speaker(None) is None
    assert _clean_speaker("  ") is None
    assert _clean_speaker("x" * 100) is None
    assert _clean_speaker("Host:") == "Host"

    # Non-monotonic timestamps (> 5s backwards) rejected
    non_mono_html = (
        "<h2>Transcript</h2>"
        "<p><strong>00:05:00 Host:</strong> " + ("word " * 15) + "</p>"
        "<p><strong>00:01:00 Guest:</strong> " + ("word " * 15) + "</p>"
    )
    assert parse_publisher_transcript(non_mono_html, min_words=10) is None

    # Truncation flag when max_chars cuts off trailing segment while >=2 segments fit
    long_html = (
        "<h2>Transcript</h2>"
        "<p><strong>00:00:05 Host:</strong> " + ("alpha " * 12) + "</p>"
        "<p><strong>00:00:40 Guest:</strong> " + ("beta " * 12) + "</p>"
        "<p><strong>00:01:10 Host:</strong> " + ("gamma " * 30) + "</p>"
    )
    trunc = parse_publisher_transcript(long_html, min_words=5, max_chars=180)
    assert trunc is not None and "truncated" in trunc.quality_flags

    # 3. security/safe_http.py fetch_to_file remaining edge branches
    policy = SSRFPolicy(resolver=lambda _h: ["93.184.216.34"])
    case = ["no_loc"]

    class _AudioEdgeTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            c = case[0]
            if c == "no_loc":
                return httpx.Response(302, headers={}, request=request)
            if c == "loop_redirect":
                return httpx.Response(
                    302, headers={"location": "https://cdn.example.net/loop.mp3"}, request=request
                )
            if c == "empty_body":
                return httpx.Response(
                    200,
                    headers={"content-type": "audio/mpeg", "content-length": "invalid"},
                    content=b"",
                    request=request,
                )
            if c == "bad_magic_large":
                return httpx.Response(
                    200,
                    headers={"content-type": "audio/mpeg"},
                    content=b"<html>not audio at all!</html>" * 10,
                    request=request,
                )
            if c == "small_mp3_no_sniff":
                return httpx.Response(
                    200,
                    headers={"content-type": "audio/mpeg"},
                    content=b"tiny-bytes",
                    request=request,
                )
            if c == "valid_mp3_chunks":
                return httpx.Response(
                    200,
                    headers={"content-type": "audio/mpeg"},
                    content=b"ID3" + (b"\x00" * 200),
                    request=request,
                )
            return httpx.Response(500, request=request)

    async with SafeHttpClient(policy=policy, transport=_AudioEdgeTransport()) as http:
        with pytest.raises(SafeHttpError, match="missing Location"):
            await http.fetch_to_file(
                "https://cdn.example.net/ep.mp3", tmp_path / "a.tmp", max_bytes=10_000
            )

        case[0] = "loop_redirect"
        with pytest.raises(TooManyRedirectsError):
            await http.fetch_to_file(
                "https://cdn.example.net/ep.mp3", tmp_path / "b.tmp", max_bytes=10_000
            )

        case[0] = "empty_body"
        with pytest.raises(UnsupportedMediaTypeError, match="Empty audio"):
            await http.fetch_to_file(
                "https://cdn.example.net/ep.mp3", tmp_path / "c.tmp", max_bytes=10_000
            )

        case[0] = "bad_magic_large"
        with pytest.raises(UnsupportedMediaTypeError, match="magic-byte"):
            await http.fetch_to_file(
                "https://cdn.example.net/ep.mp3", tmp_path / "d.tmp", max_bytes=10_000
            )

        case[0] = "small_mp3_no_sniff"
        res_small = await http.fetch_to_file(
            "https://cdn.example.net/ep.mp3",
            tmp_path / "e.tmp",
            max_bytes=10_000,
            sniff_audio_magic=False,
        )
        assert res_small.bytes_written == 10

        case[0] = "valid_mp3_chunks"
        checks = [0]

        def _count_check() -> None:
            checks[0] += 1

        res_ok = await http.fetch_to_file(
            "https://cdn.example.net/ep.mp3",
            tmp_path / "f.tmp",
            max_bytes=10_000,
            free_space_check_fn=_count_check,
            free_space_recheck_bytes=64,
        )
        assert res_ok.bytes_written == 203
        assert checks[0] >= 1
