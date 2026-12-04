"""Host-native whisper-server adapter with streaming multipart upload (FR-AUD-05, ID-01, ID-05).

Narrow operator-configured local-inference exception alongside `smartrss/llm/adapter.py` (S2):
always uses `follow_redirects=False` and `trust_env=False`, and redacts `TRANSCRIBER_API_KEY`
from all logs and error strings (S3). Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from smartrss.config import Settings, redact_secret
from smartrss.domain.audio import (
    bound_transcript_segments,
    detect_transcript_quality_flags,
)

MAX_TRANSCRIBER_RESPONSE_BYTES = 33_554_432  # 32 MiB (S5/S6, ID-14)
UPLOAD_CHUNK_BYTES = 65_536  # 64 KiB streaming upload chunks (peak worker RAM < 256 KiB)
CONNECT_TIMEOUT_SECONDS = 10.0
WRITE_TIMEOUT_SECONDS = 60.0
HEALTH_TIMEOUT_SECONDS = 5.0

TranscriberHealthStatus = Literal["ok", "loading", "unconfigured", "disabled", "unreachable"]


class TranscriberError(RuntimeError):
    """Base error for host-native transcriber operations."""


# --- Class 1: Slot-level / outage / config errors (open breaker, release without attempt) ---


class TranscriberUnconfiguredError(TranscriberError):
    """Raised when TRANSCRIBER_BASE_URL is empty."""


class TranscriberUnavailableError(TranscriberError):
    """Connect/DNS/TLS/write failure, 502/503/504/429, or timeout/drop with failed health."""

    def __init__(self, message: str, *, post_upload_drop: bool = False) -> None:
        super().__init__(message)
        self.post_upload_drop = post_upload_drop


class TranscriberAuthError(TranscriberError):
    """Raised on HTTP 401/403 from an operator reverse proxy in front of whisper-server."""


class TranscriberConfigError(TranscriberError):
    """Raised on operator misconfig (e.g. VAD requested when unavailable, repeated 500)."""


class TranscriberServerError(TranscriberError):
    """Ambiguous HTTP 500 or post-upload drop while /health is ok (classified by slot, II-01)."""


# --- Class 2: Item-deterministic errors (fail this item only, keep breaker CLOSED) ---


class TranscriberItemTimeoutError(TranscriberError):
    """Post-upload read timeout while follow-up GET /health returned 200 ok (ID-01, N-1)."""


class TranscriberBadAudioError(TranscriberError):
    """Item-specific HTTP 400 / corrupt audio / malformed JSON / oversized response."""


class AudioDecodeGuardrailError(TranscriberError):
    """Isolated audio decoder rejected file for container/codec/duration guardrail violation."""


@dataclass(frozen=True, slots=True)
class TranscriberHealthResult:
    configured: bool
    status: TranscriberHealthStatus
    engine: str
    model: str
    engine_build: str
    vad_available: bool
    checked_at: datetime
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    text: str
    segments: list[dict[str, Any]]
    word_count: int
    char_count: int
    segment_count: int
    quality_flags: list[str]
    language: str
    audio_duration_s: float
    transcribe_wall_ms: int
    engine: str
    model: str
    engine_build: str | None
    vad_enabled: bool


def compute_effective_read_timeout(
    *,
    wall_timeout_seconds: int | float,
    audio_duration_s: float | None,
) -> float:
    """Derive single-shot read timeout from episode duration & wall ceiling (ID-01, ID-14)."""
    wall = max(60.0, float(wall_timeout_seconds))
    if audio_duration_s is None or not math.isfinite(audio_duration_s) or audio_duration_s <= 0:
        return wall
    derived = max(180.0, math.ceil(audio_duration_s * 1.5))
    return float(min(wall, derived))


class _StreamingMultipartWav(httpx.AsyncByteStream):
    """Streams multipart/form-data WAV body in 64 KiB chunks with exact Content-Length."""

    def __init__(
        self,
        *,
        wav_path: Path,
        fields: list[tuple[str, str]],
        boundary: str,
        on_upload_complete: Callable[[], None],
    ) -> None:
        self._wav_path = wav_path
        self._boundary = boundary
        self._on_upload_complete = on_upload_complete

        prefix_parts: list[bytes] = []
        for name, val in fields:
            prefix_parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{val}\r\n"
                ).encode()
            )
        prefix_parts.append(
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
                "Content-Type: audio/wav\r\n\r\n"
            ).encode()
        )
        self._prefix = b"".join(prefix_parts)
        self._suffix = f"\r\n--{boundary}--\r\n".encode()
        self._file_size = os.path.getsize(wav_path)
        self.content_length = len(self._prefix) + self._file_size + len(self._suffix)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._prefix
        fh = await asyncio.to_thread(self._wav_path.open, "rb")
        try:
            while True:
                chunk = await asyncio.to_thread(fh.read, UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                yield chunk
        finally:
            await asyncio.to_thread(fh.close)
        yield self._suffix
        self._on_upload_complete()


class TranscriberAdapter:
    """Async client for host-native whisper.cpp `whisper-server` (pinned commit 2747e205)."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._base_url = settings.transcriber_base_url.rstrip("/")
        self._api_key = settings.transcriber_api_key
        self._clock = clock
        self._cached_health: tuple[float, TranscriberHealthResult] | None = None
        client_kwargs: dict[str, Any] = {
            "follow_redirects": False,
            "trust_env": False,
            "timeout": httpx.Timeout(
                connect=CONNECT_TIMEOUT_SECONDS,
                read=30.0,
                write=WRITE_TIMEOUT_SECONDS,
                pool=10.0,
            ),
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.AsyncClient(**client_kwargs)

    @property
    def configured(self) -> bool:
        return bool(self._base_url)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> TranscriberAdapter:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _safe_err(self, text: str) -> str:
        return redact_secret(text, self._api_key)

    async def check_health(self, *, force: bool = False) -> TranscriberHealthResult:
        """Probe GET /health with TTL caching (read-only, never writes DB, C6)."""
        now_mono = self._clock()
        if not force and self._cached_health is not None:
            cached_ts, cached_res = self._cached_health
            if now_mono - cached_ts < float(self._settings.transcriber_health_cache_seconds):
                return cached_res

        checked_at = datetime.now(UTC)
        if not self._base_url:
            res = TranscriberHealthResult(
                configured=False,
                status="unconfigured",
                engine=self._settings.transcriber_engine,
                model=self._settings.transcriber_model,
                engine_build=self._settings.transcriber_build,
                vad_available=self._settings.transcriber_vad_available,
                checked_at=checked_at,
                error="TRANSCRIBER_BASE_URL is not configured",
            )
            self._cached_health = (now_mono, res)
            return res

        url = f"{self._base_url}/health"
        try:
            resp = await self._client.get(
                url,
                headers=self._headers(),
                timeout=httpx.Timeout(
                    connect=HEALTH_TIMEOUT_SECONDS,
                    read=HEALTH_TIMEOUT_SECONDS,
                    write=HEALTH_TIMEOUT_SECONDS,
                    pool=HEALTH_TIMEOUT_SECONDS,
                ),
            )
        except httpx.HTTPError as exc:
            res = TranscriberHealthResult(
                configured=True,
                status="unreachable",
                engine=self._settings.transcriber_engine,
                model=self._settings.transcriber_model,
                engine_build=self._settings.transcriber_build,
                vad_available=self._settings.transcriber_vad_available,
                checked_at=checked_at,
                error=self._safe_err(f"{type(exc).__name__}: {exc}"),
            )
            self._cached_health = (now_mono, res)
            return res

        body_status = ""
        try:
            data = resp.json()
            if isinstance(data, dict):
                body_status = str(data.get("status") or "").strip().lower()
                if not body_status and isinstance(data.get("error"), dict):
                    body_status = str(data["error"].get("message") or "").strip().lower()
        except Exception:
            body_status = ""

        if resp.status_code == 200 and body_status == "ok":
            status: TranscriberHealthStatus = "ok"
            err_msg = None
        elif resp.status_code == 503 and "loading" in body_status:
            status = "loading"
            err_msg = "whisper-server is loading model"
        else:
            status = "unreachable"
            err_msg = self._safe_err(
                f"Unexpected /health response: HTTP {resp.status_code} ({body_status or 'unknown'})"
            )

        res = TranscriberHealthResult(
            configured=True,
            status=status,
            engine=self._settings.transcriber_engine,
            model=self._settings.transcriber_model,
            engine_build=self._settings.transcriber_build,
            vad_available=self._settings.transcriber_vad_available,
            checked_at=checked_at,
            error=err_msg,
        )
        self._cached_health = (now_mono, res)
        return res

    async def transcribe_wav(
        self,
        wav_path: str | Path,
        *,
        language: str,
        vad_enabled: bool,
        wall_timeout_seconds: int,
        audio_duration_s: float,
        max_segments: int = 5000,
        max_chars: int = 400_000,
    ) -> TranscriptionResult:
        """Stream 16 kHz mono WAV to whisper-server /inference in one request (ID-01, ID-05)."""
        if not self._base_url:
            raise TranscriberUnconfiguredError("TRANSCRIBER_BASE_URL is not configured")
        if vad_enabled and not self._settings.transcriber_vad_available:
            raise TranscriberConfigError(
                "audio_vad_enabled is true but TRANSCRIBER_VAD_AVAILABLE is false"
            )

        path = Path(wav_path)
        read_timeout = compute_effective_read_timeout(
            wall_timeout_seconds=wall_timeout_seconds,
            audio_duration_s=audio_duration_s,
        )
        upload_completed = False

        def _mark_uploaded() -> None:
            nonlocal upload_completed
            upload_completed = True

        # Exact verified whisper-server contract (server.cpp:599-641, 1082; zero prompt per X-A3)
        fields: list[tuple[str, str]] = [
            ("response_format", "verbose_json"),
            ("language", language),
            ("temperature", "0.0"),
            ("temperature_inc", "0.2"),
            ("no_timestamps", "false"),
            ("token_timestamps", "false"),
            ("no_language_probabilities", "true"),
            ("vad", "true" if vad_enabled else "false"),
        ]
        boundary = f"smartrss-{uuid.uuid4().hex}"
        stream_body = _StreamingMultipartWav(
            wav_path=path,
            fields=fields,
            boundary=boundary,
            on_upload_complete=_mark_uploaded,
        )
        headers = self._headers()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        headers["Content-Length"] = str(stream_body.content_length)

        req_timeout = httpx.Timeout(
            connect=CONNECT_TIMEOUT_SECONDS,
            read=read_timeout,
            write=WRITE_TIMEOUT_SECONDS,
            pool=10.0,
        )
        url = f"{self._base_url}/inference"
        started = self._clock()

        try:
            async with self._client.stream(
                "POST",
                url,
                headers=headers,
                content=stream_body,
                timeout=req_timeout,
            ) as resp:
                status_code = resp.status_code
                chunks: list[bytes] = []
                total_bytes = 0
                async for chunk in resp.aiter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > MAX_TRANSCRIBER_RESPONSE_BYTES:
                        raise TranscriberBadAudioError(
                            f"Transcriber response exceeded {MAX_TRANSCRIBER_RESPONSE_BYTES} bytes"
                        )
                    chunks.append(chunk)
                raw_body = b"".join(chunks)
        except TranscriberError:
            raise
        except httpx.ReadTimeout as exc:
            # ID-01 / N-1: Distinguish post-upload slow episode vs transcriber outage via /health
            if upload_completed:
                health = await self.check_health(force=True)
                if health.status == "ok":
                    raise TranscriberItemTimeoutError(
                        f"Transcription took longer than {int(round(read_timeout))} s"
                    ) from exc
            raise TranscriberUnavailableError(
                self._safe_err(f"Transcriber timed out after {int(round(read_timeout))} s")
            ) from exc
        except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
            # II-01 / II-01-F1: Post-upload connection drop may be a per-file crash.
            # If /health is ok -> TranscriberServerError; if /health fails (e.g. server crashed
            # and awaits systemd RestartSec=5) -> TranscriberUnavailableError(post_upload_drop=True)
            # so the slot can track repeats on the same item across a breaker recovery cycle.
            if upload_completed:
                health = await self.check_health(force=True)
                if health.status == "ok":
                    raise TranscriberServerError(
                        self._safe_err(
                            f"Transcriber dropped connection after upload: "
                            f"{type(exc).__name__}: {exc}"
                        )
                    ) from exc
                raise TranscriberUnavailableError(
                    self._safe_err(
                        f"Transcriber dropped connection after upload (server unreachable): "
                        f"{type(exc).__name__}: {exc}"
                    ),
                    post_upload_drop=True,
                ) from exc
            raise TranscriberUnavailableError(
                self._safe_err(f"Transcriber connection failed: {type(exc).__name__}: {exc}")
            ) from exc
        except (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.WriteTimeout,
            httpx.PoolTimeout,
            httpx.WriteError,
        ) as exc:
            raise TranscriberUnavailableError(
                self._safe_err(f"Transcriber connection failed: {type(exc).__name__}: {exc}")
            ) from exc
        except httpx.HTTPError as exc:
            raise TranscriberUnavailableError(
                self._safe_err(f"Transcriber HTTP error: {type(exc).__name__}: {exc}")
            ) from exc

        wall_ms = max(1, int(round((self._clock() - started) * 1000.0)))
        body_preview = self._safe_err(raw_body[:300].decode("utf-8", errors="replace")).strip()

        if status_code in (401, 403):
            raise TranscriberAuthError(
                f"Transcriber authentication failed (HTTP {status_code}): {body_preview}"
            )
        if status_code in (429, 502, 503, 504):
            raise TranscriberUnavailableError(
                f"Transcriber temporarily unavailable (HTTP {status_code}): {body_preview}"
            )
        if status_code == 400:
            raise TranscriberBadAudioError(f"Transcriber rejected audio (HTTP 400): {body_preview}")
        if status_code >= 500:
            raise TranscriberServerError(
                f"Transcriber internal error (HTTP {status_code}): {body_preview}"
            )
        if status_code != 200:
            raise TranscriberUnavailableError(
                f"Unexpected transcriber HTTP status {status_code}: {body_preview}"
            )

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TranscriberBadAudioError(f"Transcriber returned invalid JSON: {exc}") from exc

        if not isinstance(payload, dict):
            raise TranscriberBadAudioError("Transcriber JSON payload must be an object")

        raw_segments_list = payload.get("segments")
        if not isinstance(raw_segments_list, list):
            # Fallback if server returned top-level text with no segments
            top_text = str(payload.get("text") or "").strip()
            if not top_text:
                raise TranscriberBadAudioError("Transcriber returned empty segments and text")
            raw_segments_list = [
                {
                    "start": 0.0,
                    "end": float(audio_duration_s),
                    "text": top_text,
                }
            ]

        normalized_segments: list[dict[str, Any]] = []
        no_speech_probs: list[float | None] = []
        for seg in raw_segments_list:
            if not isinstance(seg, dict):
                continue
            seg_text = str(seg.get("text") or "").strip()
            if not seg_text:
                continue
            try:
                start_s = float(seg.get("start", 0.0))
                end_s = float(seg.get("end", start_s))
            except (TypeError, ValueError):
                start_s, end_s = 0.0, 0.0
            start_ms = max(0, int(round(start_s * 1000.0)))
            end_ms = max(start_ms, int(round(end_s * 1000.0)))
            normalized_segments.append(
                {
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "text": seg_text,
                    "speaker": None,
                }
            )
            nsp = seg.get("no_speech_prob")
            no_speech_probs.append(float(nsp) if isinstance(nsp, (int, float)) else None)

        bounded = bound_transcript_segments(
            normalized_segments,
            max_segments=max_segments,
            max_chars=max_chars,
        )
        if not bounded.text:
            raise TranscriberBadAudioError("Transcriber returned empty transcript text")

        quality_flags = detect_transcript_quality_flags(
            bounded.segments,
            word_count=bounded.word_count,
            audio_duration_s=audio_duration_s,
            no_speech_probs=no_speech_probs[: len(bounded.segments)],
            truncated=bounded.truncated,
        )
        detected_lang = str(payload.get("language") or language).strip().lower() or language
        if len(detected_lang) < 2 or len(detected_lang) > 16:
            detected_lang = language

        return TranscriptionResult(
            text=bounded.text,
            segments=bounded.segments,
            word_count=bounded.word_count,
            char_count=bounded.char_count,
            segment_count=bounded.segment_count,
            quality_flags=quality_flags,
            language=detected_lang,
            audio_duration_s=round(float(audio_duration_s), 2),
            transcribe_wall_ms=wall_ms,
            engine=self._settings.transcriber_engine,
            model=self._settings.transcriber_model,
            engine_build=self._settings.transcriber_build or None,
            vad_enabled=vad_enabled,
        )
