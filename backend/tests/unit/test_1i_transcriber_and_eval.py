"""Milestone 1i unit & boundary tests for TranscriberAdapter (1i-T07) and Digest Eval (1i-T15)."""

from __future__ import annotations

import json
import struct
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest

from smartrss.audio.transcriber import (
    MAX_TRANSCRIBER_RESPONSE_BYTES,
    TranscriberAdapter,
    TranscriberAuthError,
    TranscriberBadAudioError,
    TranscriberConfigError,
    TranscriberItemTimeoutError,
    TranscriberServerError,
    TranscriberUnavailableError,
    TranscriberUnconfiguredError,
    compute_effective_read_timeout,
)
from smartrss.config import Settings
from smartrss.domain.evaluation import (
    DigestEvalCase,
    DigestEvalCasePrediction,
    compute_digest_eval_metrics,
    format_digest_eval_summary_table,
)

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "audio"


def _write_tiny_wav(path: Path, *, duration_s: float = 1.0) -> Path:
    n_samples = int(16000 * duration_s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<" + "h" * n_samples, *([0] * n_samples)))
    return path


class _RecordingTranscriberTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Consume streaming body so on_upload_complete callback runs just like real httpx
        chunks: list[bytes] = []
        async for chunk in request.stream:
            chunks.append(chunk)
        body = b"".join(chunks)
        self.requests.append((request.method, str(request.url), dict(request.headers), body))
        return await self._handler(request, body)


# ---------------------------------------------------------------------------
# 1i-T07: TranscriberAdapter boundary tests against verbatim whisper-server fixtures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1i_t07_health_ok_loading_unreachable_unconfigured_and_ttl_cache() -> None:
    """/health parses ok, 503 loading, unreachable, unconfigured, and respects TTL cache."""
    health_ok = (FIXTURES_DIR / "health_ok.json").read_bytes()
    health_loading = (FIXTURES_DIR / "health_loading_503.json").read_bytes()

    # 1. Unconfigured
    unconf = TranscriberAdapter(Settings(TRANSCRIBER_BASE_URL=""))
    res_unconf = await unconf.check_health()
    assert res_unconf.configured is False
    assert res_unconf.status == "unconfigured"
    await unconf.aclose()

    # 2. OK + TTL caching + force bypass + loading 503 + connection error
    now = [100.0]
    mode = ["ok"]
    calls = [0]

    async def _handler(req: httpx.Request, _body: bytes) -> httpx.Response:
        calls[0] += 1
        if mode[0] == "ok":
            return httpx.Response(200, content=health_ok, request=req)
        if mode[0] == "loading":
            return httpx.Response(503, content=health_loading, request=req)
        raise httpx.ConnectError("connection refused", request=req)

    transport = _RecordingTranscriberTransport(_handler)
    adapter = TranscriberAdapter(
        Settings(
            TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
            TRANSCRIBER_API_KEY="super-secret-whisper-key",
            TRANSCRIBER_HEALTH_CACHE_SECONDS=30,
        ),
        transport=transport,
        clock=lambda: now[0],
    )
    async with adapter:
        r1 = await adapter.check_health()
        assert r1.configured is True
        assert r1.status == "ok"
        assert calls[0] == 1

        # Cached within 30s TTL
        now[0] = 110.0
        r2 = await adapter.check_health()
        assert r2.status == "ok"
        assert calls[0] == 1

        # Force refresh -> 503 loading
        mode[0] = "loading"
        r3 = await adapter.check_health(force=True)
        assert r3.status == "loading"
        assert calls[0] == 2

        # TTL expired -> connect error with secret redacted
        now[0] = 150.0
        mode[0] = "down"
        r4 = await adapter.check_health()
        assert r4.status == "unreachable"
        assert r4.error is not None
        assert "super-secret-whisper-key" not in r4.error


@pytest.mark.asyncio
async def test_1i_t07_inference_verbatim_fixture_multipart_contract_and_long_wall(
    tmp_path: Path,
) -> None:
    """Verbatim verbose_json fixture parsed; multipart fields verified; zero prompt sent."""
    wav = _write_tiny_wav(tmp_path / "jfk.wav", duration_s=11.0)
    verbose_json = (FIXTURES_DIR / "inference_verbose_json.json").read_bytes()

    now = [1000.0]

    async def _handler(req: httpx.Request, _body: bytes) -> httpx.Response:
        # Simulate >600s real transcription completing cleanly
        now[0] += 615.0
        return httpx.Response(200, content=verbose_json, request=req)

    transport = _RecordingTranscriberTransport(_handler)
    adapter = TranscriberAdapter(
        Settings(
            TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
            TRANSCRIBER_API_KEY="tok-xyz",
            TRANSCRIBER_VAD_AVAILABLE=True,
        ),
        transport=transport,
        clock=lambda: now[0],
    )
    async with adapter:
        res = await adapter.transcribe_wav(
            wav,
            language="en",
            vad_enabled=True,
            wall_timeout_seconds=900,
            audio_duration_s=11.0,
        )

    assert "my fellow Americans" in res.text
    assert res.segment_count == 1
    assert res.segments[0]["start_ms"] == 320
    assert res.segments[0]["end_ms"] == 10370
    assert res.word_count >= 18
    assert res.language == "english"
    assert res.transcribe_wall_ms == 615_000
    assert res.vad_enabled is True
    assert res.quality_flags == []

    # Verify exact multipart contract sent on wire
    assert len(transport.requests) == 1
    method, url, headers, body = transport.requests[0]
    assert method == "POST"
    assert url == "http://172.17.0.1:8178/inference"
    assert headers.get("authorization") == "Bearer tok-xyz"
    assert 'name="response_format"\r\n\r\nverbose_json' in body.decode("latin1")
    assert 'name="token_timestamps"\r\n\r\nfalse' in body.decode("latin1")
    assert 'name="no_language_probabilities"\r\n\r\ntrue' in body.decode("latin1")
    assert 'name="vad"\r\n\r\ntrue' in body.decode("latin1")
    assert 'name="language"\r\n\r\nen' in body.decode("latin1")
    # X-A3: zero prompt field sent
    assert 'name="prompt"' not in body.decode("latin1")

    # Duration-scaled read timeout sanity (min(wall, max(180, ceil(1.5 * duration))))
    assert compute_effective_read_timeout(wall_timeout_seconds=900, audio_duration_s=100.0) == 180.0
    assert compute_effective_read_timeout(wall_timeout_seconds=900, audio_duration_s=500.0) == 750.0
    assert (
        compute_effective_read_timeout(wall_timeout_seconds=900, audio_duration_s=3600.0) == 900.0
    )


@pytest.mark.asyncio
async def test_1i_t07_error_classification_fixtures_timeouts_and_32mib_cap(
    tmp_path: Path,
) -> None:
    """Class-1 vs Class-2 errors, verbatim 400/500 fixtures, ID-01/N-1 hang probe, 32 MiB cap."""
    wav = _write_tiny_wav(tmp_path / "ep.wav", duration_s=2.0)
    err_400 = (FIXTURES_DIR / "error_400.json").read_bytes()
    err_500 = (FIXTURES_DIR / "error_500_no_vad.json").read_bytes()
    health_ok = (FIXTURES_DIR / "health_ok.json").read_bytes()

    # 1. Unconfigured
    unconf = TranscriberAdapter(Settings(TRANSCRIBER_BASE_URL=""))
    with pytest.raises(TranscriberUnconfiguredError):
        await unconf.transcribe_wav(
            wav, language="en", vad_enabled=False, wall_timeout_seconds=120, audio_duration_s=2.0
        )
    await unconf.aclose()

    # 2. VAD enabled when TRANSCRIBER_VAD_AVAILABLE=False -> TranscriberConfigError
    no_vad = TranscriberAdapter(
        Settings(TRANSCRIBER_BASE_URL="http://172.17.0.1:8178", TRANSCRIBER_VAD_AVAILABLE=False)
    )
    with pytest.raises(TranscriberConfigError):
        await no_vad.transcribe_wav(
            wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
        )
    await no_vad.aclose()

    scenario = ["400"]

    async def _handler(req: httpx.Request, _body: bytes) -> httpx.Response:
        if req.url.path == "/health":
            if scenario[0] in ("read_timeout_healthy", "drop_after_upload_healthy"):
                return httpx.Response(200, content=health_ok, request=req)
            raise httpx.ConnectError("whisper down", request=req)
        sc = scenario[0]
        if sc == "400":
            return httpx.Response(400, content=err_400, request=req)
        if sc == "500_no_vad":
            return httpx.Response(500, content=err_500, request=req)
        if sc == "401":
            return httpx.Response(401, content=b"bad bearer tok-secret", request=req)
        if sc == "503":
            return httpx.Response(503, content=b"busy", request=req)
        if sc == "bad_json":
            return httpx.Response(200, content=b"not-json", request=req)
        if sc == "too_big":
            return httpx.Response(
                200,
                content=b" " * (MAX_TRANSCRIBER_RESPONSE_BYTES + 1024),
                request=req,
            )
        if sc in ("read_timeout_healthy", "read_timeout_down"):
            raise httpx.ReadTimeout("timed out reading inference response", request=req)
        if sc in ("drop_after_upload_healthy", "drop_after_upload_down"):
            raise httpx.RemoteProtocolError("peer closed connection mid-response", request=req)
        return httpx.Response(500, content=err_500, request=req)

    adapter = TranscriberAdapter(
        Settings(
            TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
            TRANSCRIBER_API_KEY="tok-secret",
            TRANSCRIBER_VAD_AVAILABLE=True,
        ),
        transport=_RecordingTranscriberTransport(_handler),
    )
    async with adapter:
        # 400 plain text fixture -> Class-2 TranscriberBadAudioError
        scenario[0] = "400"
        with pytest.raises(TranscriberBadAudioError, match="Invalid request"):
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )

        # 500 recorded fixture ({"error":"failed to process audio"}) -> TranscriberServerError
        scenario[0] = "500_no_vad"
        with pytest.raises(TranscriberServerError, match="failed to process audio"):
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )

        # Post-upload RemoteProtocolError with /health == ok -> TranscriberServerError (II-01)
        scenario[0] = "drop_after_upload_healthy"
        with pytest.raises(TranscriberServerError, match="dropped connection after upload"):
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )

        # Post-upload RemoteProtocolError with /health != ok -> post_upload_drop=True (II-01-F1)
        scenario[0] = "drop_after_upload_down"
        with pytest.raises(TranscriberUnavailableError) as exc_drop:
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )
        assert exc_drop.value.post_upload_drop is True

        # 401 -> TranscriberAuthError with secret redacted
        scenario[0] = "401"
        with pytest.raises(TranscriberAuthError) as exc_info:
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )
        assert "tok-secret" not in str(exc_info.value)

        # 503 -> TranscriberUnavailableError (not post_upload_drop)
        scenario[0] = "503"
        with pytest.raises(TranscriberUnavailableError) as exc_503:
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )
        assert exc_503.value.post_upload_drop is False

        # Invalid JSON -> TranscriberBadAudioError
        scenario[0] = "bad_json"
        with pytest.raises(TranscriberBadAudioError):
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )

        # >32 MiB response -> TranscriberBadAudioError
        scenario[0] = "too_big"
        with pytest.raises(TranscriberBadAudioError, match="exceeded"):
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )

        # ID-01 / N-1: ReadTimeout after upload + /health 200 ok -> TranscriberItemTimeoutError
        scenario[0] = "read_timeout_healthy"
        with pytest.raises(TranscriberItemTimeoutError):
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )

        # ReadTimeout after upload + /health unreachable -> TranscriberUnavailableError (Class-1)
        scenario[0] = "read_timeout_down"
        with pytest.raises(TranscriberUnavailableError):
            await adapter.transcribe_wav(
                wav, language="en", vad_enabled=True, wall_timeout_seconds=120, audio_duration_s=2.0
            )


# ---------------------------------------------------------------------------
# 1i-T15 (unit): Digest Eval Metrics & Table Formatting
# ---------------------------------------------------------------------------


def test_1i_t15_digest_eval_metrics_and_table_formatting() -> None:
    """compute_digest_eval_metrics computes agreement, MAE, concordance & highlight share."""
    import uuid
    from datetime import UTC, datetime

    from smartrss.domain.evaluation import (
        DigestEvalCaseComparison,
        DigestEvalReport,
        EvalProvenance,
    )

    i1 = uuid.uuid4()
    f1 = uuid.uuid4()
    c1 = DigestEvalCase(
        item_id=i1,
        feed_id=f1,
        feed_title="Systems Pod",
        item_title="Ep 1",
        entry_id="e1",
        headline="Inference Latency",
        timestamp_seconds=120,
        source_excerpt="We discuss inference.",
        transcript_window="Detailed transcript window about GPU memory bandwidth.",
        owner_tier=5,
    )
    c2 = DigestEvalCase(
        item_id=i1,
        feed_id=f1,
        feed_title="Systems Pod",
        item_title="Ep 1",
        entry_id="e2",
        headline="Quick News",
        timestamp_seconds=600,
        source_excerpt="Brief update.",
        transcript_window="Short mention of a minor patch.",
        owner_tier=2,
    )
    sn_preds = [
        DigestEvalCasePrediction(
            item_id=i1,
            entry_id="e1",
            owner_tier=5,
            predicted_tier=3,
            predicted_gist="vague",
            latency_ms=200,
        ),
        DigestEvalCasePrediction(
            item_id=i1,
            entry_id="e2",
            owner_tier=2,
            predicted_tier=2,
            predicted_gist="brief",
            latency_ms=150,
        ),
    ]
    tr_preds = [
        DigestEvalCasePrediction(
            item_id=i1,
            entry_id="e1",
            owner_tier=5,
            predicted_tier=5,
            predicted_gist="exact",
            latency_ms=300,
        ),
        DigestEvalCasePrediction(
            item_id=i1,
            entry_id="e2",
            owner_tier=2,
            predicted_tier=2,
            predicted_gist="brief",
            latency_ms=250,
        ),
    ]
    sn_m = compute_digest_eval_metrics(sn_preds, highlight_tier=4)
    tr_m = compute_digest_eval_metrics(tr_preds, highlight_tier=4)

    assert sn_m.exact_tier_agreement == 0.5
    assert tr_m.exact_tier_agreement == 1.0
    assert sn_m.mae == 1.0
    assert tr_m.mae == 0.0
    assert tr_m.within_one_agreement == 1.0
    assert tr_m.pairwise_concordance == 1.0

    report = DigestEvalReport(
        provenance=EvalProvenance(
            runtime="ollama",
            model_name="qwen3.5:35b",
            system_prompt_sha256="a" * 64,
            user_prompt_sha256="b" * 64,
            interest_profile_version=1,
            interest_profile_sha256="c" * 64,
            calibration_mode="off",
            calibration_max_examples=6,
            exclusive_lock=True,
            started_at=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
            finished_at=datetime(2026, 12, 3, 12, 1, tzinfo=UTC),
        ),
        highlight_tier=4,
        headline_metrics=sn_m,
        transcript_metrics=tr_m,
        delta_highlight_share_transcript_vs_headline=0.5,
        delta_highlight_agreement=0.5,
        cases=[
            DigestEvalCaseComparison(
                item_id=i1,
                feed_id=f1,
                feed_title=c1.feed_title,
                item_title=c1.item_title,
                entry_id="e1",
                headline=c1.headline,
                owner_tier=5,
                headline_tier=3,
                transcript_tier=5,
            ),
            DigestEvalCaseComparison(
                item_id=i1,
                feed_id=f1,
                feed_title=c2.feed_title,
                item_title=c2.item_title,
                entry_id="e2",
                headline=c2.headline,
                owner_tier=2,
                headline_tier=2,
                transcript_tier=2,
            ),
        ],
    )
    table = format_digest_eval_summary_table(report)
    assert "Headline" in table or "headline" in table.lower()
    assert "Transcript" in table or "transcript" in table.lower()
    assert json.loads(report.model_dump_json())["schema_version"] == "1i-digest-eval-v1"
