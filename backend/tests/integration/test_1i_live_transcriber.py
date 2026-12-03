"""Opt-in live whisper-server transcription contract test (pytest -m live_llm, 1i-T18)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from smartrss.audio.transcriber import TranscriberAdapter
from smartrss.config import Settings


@pytest.mark.live_llm
@pytest.mark.asyncio
async def test_1i_live_whisper_server_health_and_jfk_sample() -> None:
    """Opt-in live test against a running host whisper-server verifying /health & /inference."""
    base_url = os.environ.get("TRANSCRIBER_BASE_URL", "").strip()
    if not base_url:
        pytest.skip("TRANSCRIBER_BASE_URL not set for live_llm transcriber test")

    sample_wav = Path(
        os.environ.get(
            "SMARTRSS_LIVE_WAV",
            "/home/mev/source/whisper.cpp/samples/jfk.wav",
        )
    )
    if not await asyncio.to_thread(sample_wav.is_file):
        pytest.skip(f"Sample WAV not found at {sample_wav}")

    adapter = TranscriberAdapter(Settings())
    async with adapter:
        health = await adapter.check_health(force=True)
        assert health.status == "ok", f"Unexpected live whisper health: {health}"

        result = await adapter.transcribe_wav(
            sample_wav,
            language="en",
            vad_enabled=Settings().transcriber_vad_available,
            wall_timeout_seconds=120,
            audio_duration_s=11.0,
        )
        assert result.word_count >= 15
        assert "country" in result.text.lower()
        assert result.segment_count >= 1
