"""Opt-in live whisper-server & digest-eval tests for Milestone 1i (1i-T18, pytest -m live_llm).

Run with:
    TRANSCRIBER_BASE_URL=http://127.0.0.1:8178 \\
      uv run --directory backend pytest -m live_llm tests/live/test_1i_live_transcriber.py -s

Optional env vars for full 15-min X-A3 WER, NFR-AUD-01 timing, and digest-eval exit checks:
    SMARTRSS_LIVE_AUDIO_CLIP=/path/to/clip.mp3 (or .m4a/.ogg/.wav)
    SMARTRSS_LIVE_REF_TRANSCRIPT=/path/to/reference.txt
    SMARTRSS_LIVE_MAX_WER=0.144  (X-A3 baseline 12.4% + 2.0 pp)
    SMARTRSS_LIVE_DIGEST_EVAL_DATASET=/path/to/rated_digest_eval.json
    LLM_BASE_URL=http://127.0.0.1:11434
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import pytest

from smartrss.audio.transcriber import TranscriberAdapter
from smartrss.config import Settings
from smartrss.domain.evaluation import DigestEvalDataset, format_digest_eval_summary_table
from smartrss.extract.client import decode_audio_isolated, probe_audio_isolated
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.eval_runner import EvalRunner

_PUNCT_RE = re.compile(r"[^\w\s']", re.UNICODE)
_MULTI_WORD_FILLERS = ("you know", "i mean", "kind of", "sort of")
_SINGLE_WORD_FILLERS = frozenset({"um", "uh"})


def normalize_xa3_words(text: str) -> list[str]:
    """X-A3 normalizer: lowercase, strip punctuation, drop fillers & immediate repeats."""
    cleaned = _PUNCT_RE.sub(" ", text.lower())
    for phrase in _MULTI_WORD_FILLERS:
        cleaned = re.sub(rf"\b{re.escape(phrase)}\b", " ", cleaned)
    tokens = [w for w in cleaned.split() if w and w not in _SINGLE_WORD_FILLERS]
    deduped: list[str] = []
    for tok in tokens:
        if not deduped or deduped[-1] != tok:
            deduped.append(tok)
    return deduped


def compute_word_error_rate(ref_words: list[str], hyp_words: list[str]) -> float:
    """Standard Levenshtein word error rate (S + D + I) / len(ref_words)."""
    if not ref_words:
        return 0.0 if not hyp_words else 1.0
    prev = list(range(len(hyp_words) + 1))
    for i, rw in enumerate(ref_words, start=1):
        curr = [i] + [0] * len(hyp_words)
        for j, hw in enumerate(hyp_words, start=1):
            cost = 0 if rw == hw else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[-1] / len(ref_words)


@pytest.mark.live_llm
async def test_1i_t18_live_whisper_server_health_and_jfk_sample() -> None:
    """1i-T18: Live /health & /inference contract test against pinned whisper-server."""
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

    cfg = Settings(
        TRANSCRIBER_BASE_URL=base_url,
        TRANSCRIBER_VAD_AVAILABLE=True,
    )
    async with TranscriberAdapter(cfg) as adapter:
        health = await adapter.check_health(force=True)
        assert health.status == "ok", f"Unexpected live whisper health: {health}"

        t0 = time.monotonic()
        res = await adapter.transcribe_wav(
            sample_wav,
            language="en",
            vad_enabled=True,
            wall_timeout_seconds=120,
            audio_duration_s=11.0,
        )
        wall_s = time.monotonic() - t0
        assert res.word_count >= 10
        assert "country" in res.text.lower()
        assert res.segments
        print(
            f"\n[1i-T18 live jfk.wav] wall={wall_s:.2f}s words={res.word_count} "
            f"segments={len(res.segments)} flags={res.quality_flags}"
        )


@pytest.mark.live_llm
async def test_1i_t18_live_nfr_aud_01_and_xa3_wer_contract() -> None:
    """1i-T18: End-to-end probe->decode->transcribe NFR-AUD-01 timing & X-A3 WER contract."""
    base_url = os.environ.get("TRANSCRIBER_BASE_URL", "").strip()
    clip_env = os.environ.get("SMARTRSS_LIVE_AUDIO_CLIP", "").strip()
    if not base_url or not clip_env:
        pytest.skip("Set TRANSCRIBER_BASE_URL and SMARTRSS_LIVE_AUDIO_CLIP to run NFR-AUD-01/WER")

    clip_path = Path(clip_env)
    if not await asyncio.to_thread(clip_path.is_file):
        pytest.skip(f"Audio clip not found at {clip_path}")

    cfg = Settings(
        TRANSCRIBER_BASE_URL=base_url,
        TRANSCRIBER_VAD_AVAILABLE=True,
    )
    with tempfile.TemporaryDirectory(prefix="smartrss-1i-live-") as tmpdir:
        tmp_root = Path(tmpdir)
        work_dir = tmp_root / ".work"
        work_dir.mkdir(parents=True, exist_ok=True)
        t_start = time.monotonic()

        if clip_path.suffix.lower() == ".wav":
            wav_path = clip_path
            import wave

            with wave.open(str(wav_path), "rb") as wf:
                audio_duration_s = wf.getnframes() / float(wf.getframerate())
        else:
            # Copy into temp cache root with valid <uuid>.<ext> name for path jail
            ext = clip_path.suffix.lower().lstrip(".")
            staged = tmp_root / f"00000000-0000-4000-8000-000000000001.{ext}"
            await asyncio.to_thread(shutil.copyfile, clip_path, staged)
            wav_path = work_dir / "00000000-0000-4000-8000-000000000002.wav"
            probe = await probe_audio_isolated(
                input_path=staged,
                output_wav_path=wav_path,
                cache_dir=tmp_root,
                max_duration_seconds=14_400,
            )
            assert probe.ok, f"probe_audio_isolated failed: {probe}"
            dec = await decode_audio_isolated(
                input_path=staged,
                output_wav_path=wav_path,
                cache_dir=tmp_root,
                max_duration_seconds=14_400,
            )
            assert dec.ok and dec.duration_s is not None, f"decode_audio_isolated failed: {dec}"
            audio_duration_s = dec.duration_s

        async with TranscriberAdapter(cfg) as adapter:
            health = await adapter.check_health(force=True)
            assert health.status == "ok", f"Live whisper health not ok: {health}"
            res = await adapter.transcribe_wav(
                wav_path,
                language="en",
                vad_enabled=True,
                wall_timeout_seconds=900,
                audio_duration_s=audio_duration_s,
            )

        wall_s = time.monotonic() - t_start
        audio_min = audio_duration_s / 60.0
        min_per_100 = (wall_s / 60.0) * (100.0 / audio_min)
        speed_x = audio_duration_s / max(wall_s, 0.001)
        print(
            f"\n[1i-T18 NFR-AUD-01] clip={clip_path.name} audio={audio_min:.2f}m "
            f"wall={wall_s:.2f}s speed={speed_x:.1f}x "
            f"min_per_100m={min_per_100:.2f} words={res.word_count} "
            f"segments={len(res.segments)} flags={res.quality_flags}"
        )
        # NFR-AUD-01: <= 5.0 wall minutes per 100 audio minutes
        assert min_per_100 <= 5.0, (
            f"NFR-AUD-01 missed: {min_per_100:.2f} min / 100 audio-min (limit 5.0)"
        )

        ref_env = os.environ.get("SMARTRSS_LIVE_REF_TRANSCRIPT", "").strip()
        if ref_env:
            ref_path = Path(ref_env)
            assert await asyncio.to_thread(ref_path.is_file), f"Missing ref: {ref_path}"
            ref_text = await asyncio.to_thread(ref_path.read_text, encoding="utf-8")
            ref_words = normalize_xa3_words(ref_text)
            hyp_words = normalize_xa3_words(res.text)
            wer = compute_word_error_rate(ref_words, hyp_words)
            max_wer = float(os.environ.get("SMARTRSS_LIVE_MAX_WER", "0.144"))
            print(
                f"[1i-T18 X-A3 WER] ref_words={len(ref_words)} hyp_words={len(hyp_words)} "
                f"wer={wer:.4f} (max={max_wer:.4f})"
            )
            assert wer <= max_wer, f"WER {wer:.4f} exceeded threshold {max_wer:.4f}"


@pytest.mark.live_llm
async def test_1i_t18_live_digest_eval_report() -> None:
    """1i-T18: Live digest-entry tier evaluation report on rated sample via Ollama."""
    ds_env = os.environ.get("SMARTRSS_LIVE_DIGEST_EVAL_DATASET", "").strip()
    if not ds_env:
        pytest.skip("Set SMARTRSS_LIVE_DIGEST_EVAL_DATASET to run live digest-eval report")

    ds_path = Path(ds_env)
    assert await asyncio.to_thread(ds_path.is_file), f"Dataset not found: {ds_path}"
    raw = json.loads(await asyncio.to_thread(ds_path.read_text, encoding="utf-8"))
    dataset = DigestEvalDataset.model_validate(raw)

    cfg = Settings(
        LLM_RUNTIME=os.environ.get("LLM_RUNTIME", "ollama"),
        LLM_BASE_URL=os.environ.get("LLM_BASE_URL", "http://127.0.0.1:11434"),
        LLM_CHAT_MODEL=os.environ.get("LLM_CHAT_MODEL", "qwen3.5:35b-a3b-q8_0-ctx256k"),
    )
    async with LLMAdapter(cfg) as adapter:
        runner = EvalRunner(adapter, settings=cfg)
        report = await runner.run_digest_eval(dataset)
        assert report.completed is True
        print("\n" + format_digest_eval_summary_table(report))
