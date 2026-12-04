"""Milestone 1i implementation-review regression tests (II-01..II-10)."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
import uuid
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.audio.cache import evict_audio_cache
from smartrss.audio.transcriber import TranscriberAdapter
from smartrss.audio.transcript_store import try_parse_and_persist_publisher_transcript
from smartrss.config import Settings
from smartrss.db.models import AppSettings, AudioAsset, Feed, Item, ItemTranscript, Job
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.jobs.queue import claim_next_job, enqueue_job
from smartrss.security.safe_http import DomainRateLimiter, SafeHttpClient, SSRFPolicy
from smartrss.worker.llm_slot import LLMCircuitBreaker, execute_transcribe_audio_with_breaker
from smartrss.worker.runner import execute_claimed_job
from smartrss.worker.stages import fetch_audio as fetch_audio_mod

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "audio"
_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _synth_mp3_bytes(tmp_path: Path, name: str = "sample.mp3") -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None, "ffmpeg must be installed"
    out = tmp_path / name
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1.0",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "libmp3lame",
            str(out),
        ],
        check=True,
    )
    return out.read_bytes()


async def _seed_audio_item(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    enclosure_url: str = "https://cdn.example.net/ep.mp3",
    transcript_status: str = "queued",
    state: str = "unread",
    cache_dir: Path | None = None,
    mp3_bytes: bytes | None = None,
    with_publisher_transcript: bool = False,
) -> tuple[uuid.UUID, uuid.UUID]:
    now = datetime.now(UTC)
    async with session_factory() as session:
        feed = Feed(
            id=uuid.uuid4(),
            feed_url=f"https://pod-{uuid.uuid4().hex[:8]}.example.net/rss.xml",
            site_url="https://pod.example.net",
            title="Review Test Podcast",
            status="active",
            health_state="healthy",
            content_kind="podcast",
            audio_policy={"mode": "on_demand", "language": None, "keep_audio_days": None},
        )
        session.add(feed)
        await session.flush()

        item = Item(
            id=uuid.uuid4(),
            feed_id=feed.id,
            guid=f"guid-{uuid.uuid4().hex[:8]}",
            raw_url=f"https://pod.example.net/ep/{uuid.uuid4().hex[:8]}",
            canonical_url=f"https://pod.example.net/ep/{uuid.uuid4().hex[:8]}",
            title="Test Episode",
            author="Host",
            published_at=now - timedelta(minutes=10),
            fetched_at=now - timedelta(minutes=10),
            raw_summary="<p>Show notes.</p>",
            extracted_text="Show notes.",
            extraction_status="ok",
            enclosure_url=enclosure_url,
            enclosure_type="audio/mpeg",
            transcript_status=transcript_status,
            state=state,
            is_starred=False,
            read_state_updated_at=now,
            starred_updated_at=now,
        )
        session.add(item)
        await session.flush()

        if cache_dir is not None and mp3_bytes is not None:
            fname = f"{item.id}.mp3"
            (cache_dir / fname).write_bytes(mp3_bytes)
            session.add(
                AudioAsset(
                    id=uuid.uuid4(),
                    item_id=item.id,
                    enclosure_url=enclosure_url,
                    fetch_url=enclosure_url,
                    storage_path=fname,
                    content_type="audio/mpeg",
                    bytes=len(mp3_bytes),
                    sha256="a" * 64,
                    cache_status="present",
                    downloaded_at=now - timedelta(hours=1),
                    last_accessed_at=now - timedelta(hours=1),
                    created_at=now - timedelta(hours=1),
                    updated_at=now - timedelta(hours=1),
                )
            )
        if with_publisher_transcript:
            html = (FIXTURES_DIR / "publisher_transcript_strong.html").read_text(encoding="utf-8")
            item.raw_summary = html
            await session.flush()
            session.add(
                ItemTranscript(
                    id=uuid.uuid4(),
                    item_id=item.id,
                    is_current=True,
                    source="publisher",
                    engine="publisher",
                    language="en",
                    word_count=100,
                    char_count=500,
                    segment_count=2,
                    text="Existing publisher transcript text.",
                    segments=[{"start_ms": 0, "end_ms": 5000, "text": "Existing publisher text."}],
                    quality_flags=[],
                    created_at=now - timedelta(minutes=5),
                )
            )

        await sync_log.record(
            session,
            [SyncEvent("feed", feed.id, "upsert"), SyncEvent("item", item.id, "upsert")],
        )
        await session.commit()
        return feed.id, item.id


@pytest.mark.asyncio
async def test_ii01_poison_500_fails_item_and_keeps_breaker_closed(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """II-01: Repeated recorded 500 on one poison file exhausts attempts -> failed, breaker closed,
    and a second healthy item transcribes immediately."""
    mp3 = _synth_mp3_bytes(tmp_path)
    health_ok = (FIXTURES_DIR / "health_ok.json").read_bytes()
    err_500 = (FIXTURES_DIR / "error_500_no_vad.json").read_bytes()
    ok_inf = (FIXTURES_DIR / "inference_verbose_json.json").read_bytes()

    feed_a, item_a = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)
    feed_b, item_b = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)

    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key=f"item:{item_a}",
            payload={"ground_all_entries": False},
            feed_id=feed_a,
            item_id=item_a,
            max_attempts=3,
        )
        await session.commit()

    mode = ["poison_500"]
    inferences = [0]

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200, content=health_ok, request=request)
            async for _ in request.stream:
                pass
            inferences[0] += 1
            if mode[0] == "poison_500":
                return httpx.Response(500, content=err_500, request=request)
            return httpx.Response(200, content=ok_inf, request=request)

    cfg = Settings(
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
        TRANSCRIBER_VAD_AVAILABLE=True,
        AUDIO_CACHE_DIR=str(tmp_path),
    )
    breaker = LLMCircuitBreaker()
    # Start in half-open (matching reviewer's 5-round probe -> half-open -> claim reproduction)
    breaker.record_outage(reason="transcriber_unavailable", error="prior outage")
    breaker.enter_half_open()

    async with TranscriberAdapter(cfg, transport=_Transport()) as adapter:
        for round_idx in range(5):
            if breaker.is_open:
                breaker.enter_half_open()
            async with session_factory() as session:
                await session.execute(
                    sa.update(Job)
                    .where(Job.item_id == item_a, Job.status == "queued")
                    .values(run_after=datetime.now(UTC) - timedelta(seconds=1))
                )
                await session.commit()
            async with session_factory() as session:
                job = await claim_next_job(
                    session, worker_id="w-ii01", job_types=("transcribe_audio",)
                )
                await session.commit()
            if job is None:
                break
            await execute_transcribe_audio_with_breaker(
                session_factory,
                adapter,
                job=job,
                worker_id="w-ii01",
                transcriber_breaker=breaker,
                settings=cfg,
            )
            if round_idx == 0:
                # II-01-F2: Non-final Class-2 retry must keep transcript_status == 'queued'
                async with session_factory() as session:
                    ja_mid = (
                        await session.execute(sa.select(Job).where(Job.item_id == item_a))
                    ).scalar_one()
                    ia_mid = await session.get(Item, item_a)
                    assert ja_mid.status == "queued"
                    assert ja_mid.attempts == 1
                    assert ia_mid is not None and ia_mid.transcript_status == "queued"

        assert inferences[0] == 3
        assert breaker.is_open is False
        async with session_factory() as session:
            ja = (await session.execute(sa.select(Job).where(Job.item_id == item_a))).scalar_one()
            ia = await session.get(Item, item_a)
            assert ja.status == "failed" and ja.attempts == 3
            assert ia is not None and ia.transcript_status == "failed"

        # Second healthy item transcribes immediately!
        mode[0] = "ok"
        async with session_factory() as session:
            await enqueue_job(
                session,
                job_type="transcribe_audio",
                dedupe_key=f"item:{item_b}",
                payload={"ground_all_entries": False},
                feed_id=feed_b,
                item_id=item_b,
                max_attempts=3,
            )
            await session.commit()
        async with session_factory() as session:
            jb = await claim_next_job(session, worker_id="w-ii01", job_types=("transcribe_audio",))
            await session.commit()
        assert jb is not None
        out_b = await execute_transcribe_audio_with_breaker(
            session_factory,
            adapter,
            job=jb,
            worker_id="w-ii01",
            transcriber_breaker=breaker,
            settings=cfg,
        )
        assert out_b is None
        async with session_factory() as session:
            ib = await session.get(Item, item_b)
            assert ib is not None and ib.transcript_status == "ready"


@pytest.mark.asyncio
async def test_ii01_f1_poison_server_crash_with_restart_fails_item_and_closes_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """II-01-F1: A poison file that crashes whisper-server after upload (so immediate /health
    fails while systemd RestartSec=5 restarts it) must be attributed to Class 2 once it recurs
    after recovery, reach failed within max_attempts trials, leave the breaker closed, and allow
    a subsequent healthy item to transcribe."""
    mp3 = _synth_mp3_bytes(tmp_path)
    health_ok = (FIXTURES_DIR / "health_ok.json").read_bytes()
    ok_inf = (FIXTURES_DIR / "inference_verbose_json.json").read_bytes()

    feed_a, item_a = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)
    feed_b, item_b = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)

    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key=f"item:{item_a}",
            payload={"ground_all_entries": False},
            feed_id=feed_a,
            item_id=item_a,
            max_attempts=3,
        )
        await session.commit()

    # Transport models whisper-server crashing on poison item A:
    # - /inference drops connection after upload and marks server_down=True
    # - Immediate /health fails with ConnectError while server_down=True
    # - Subsequent daemon probe simulates systemd RestartSec=5 recovery (server_down=False)
    server_down = [False]
    mode = ["poison_crash"]
    inferences = [0]

    class _CrashTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if server_down[0]:
                raise httpx.ConnectError("whisper-server restarting (systemd)", request=request)
            if request.url.path == "/health":
                return httpx.Response(200, content=health_ok, request=request)
            async for _ in request.stream:
                pass
            inferences[0] += 1
            if mode[0] == "poison_crash":
                server_down[0] = True
                raise httpx.RemoteProtocolError("server process crashed", request=request)
            return httpx.Response(200, content=ok_inf, request=request)

    cfg = Settings(
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
        TRANSCRIBER_VAD_AVAILABLE=True,
        AUDIO_CACHE_DIR=str(tmp_path),
    )
    breaker = LLMCircuitBreaker()

    async with TranscriberAdapter(cfg, transport=_CrashTransport()) as adapter:
        for _ in range(10):
            if breaker.is_open:
                # Simulate systemd RestartSec=5 completing before daemon probe
                server_down[0] = False
                probe = await adapter.check_health(force=True)
                assert probe.status == "ok"
                breaker.enter_half_open()
            async with session_factory() as session:
                await session.execute(
                    sa.update(Job)
                    .where(Job.item_id == item_a, Job.status == "queued")
                    .values(run_after=datetime.now(UTC) - timedelta(seconds=1))
                )
                await session.commit()
            async with session_factory() as session:
                ja = await claim_next_job(
                    session, worker_id="w-crash", job_types=("transcribe_audio",)
                )
                await session.commit()
            if ja is None:
                break
            await execute_transcribe_audio_with_breaker(
                session_factory,
                adapter,
                job=ja,
                worker_id="w-crash",
                transcriber_breaker=breaker,
                settings=cfg,
            )

        # 1 initial outage + 3 attempt-consuming Class-2 crashes = 4 inferences total
        assert inferences[0] == 4
        assert breaker.is_open is False
        assert breaker.half_open is False
        async with session_factory() as session:
            ja_row = (
                await session.execute(sa.select(Job).where(Job.item_id == item_a))
            ).scalar_one()
            ia_row = await session.get(Item, item_a)
            assert ja_row.status == "failed"
            assert ja_row.attempts == 3
            assert ia_row is not None and ia_row.transcript_status == "failed"

        # Once systemd finishes its restart after item A's final crash, a healthy item B
        # transcribes immediately (breaker is already closed).
        server_down[0] = False
        mode[0] = "ok"
        async with session_factory() as session:
            await enqueue_job(
                session,
                job_type="transcribe_audio",
                dedupe_key=f"item:{item_b}",
                payload={"ground_all_entries": False},
                feed_id=feed_b,
                item_id=item_b,
                max_attempts=3,
            )
            await session.commit()
        async with session_factory() as session:
            jb = await claim_next_job(session, worker_id="w-crash", job_types=("transcribe_audio",))
            await session.commit()
        assert jb is not None
        out_b = await execute_transcribe_audio_with_breaker(
            session_factory,
            adapter,
            job=jb,
            worker_id="w-crash",
            transcriber_breaker=breaker,
            settings=cfg,
        )
        assert out_b is None
        async with session_factory() as session:
            ib_row = await session.get(Item, item_b)
            assert ib_row is not None and ib_row.transcript_status == "ready"


@pytest.mark.asyncio
async def test_ii01_f4_two_alternating_crash_poison_items_both_fail_and_close_breaker(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """II-01-F4: Two crash-poison items queued together (preserving real run_after claim order,
    and even with an interleaved healthy item succeeding in between) both reach failed within
    2 * max_attempts + 2 inferences and leave the breaker closed."""
    mp3 = _synth_mp3_bytes(tmp_path)
    health_ok = (FIXTURES_DIR / "health_ok.json").read_bytes()
    ok_inf = (FIXTURES_DIR / "inference_verbose_json.json").read_bytes()

    feed_a, item_a = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)
    feed_b, item_b = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)
    feed_c, item_c = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)

    max_attempts = 3
    now = datetime.now(UTC)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key=f"item:{item_a}",
            payload={"ground_all_entries": False},
            feed_id=feed_a,
            item_id=item_a,
            max_attempts=max_attempts,
        )
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key=f"item:{item_b}",
            payload={"ground_all_entries": False},
            feed_id=feed_b,
            item_id=item_b,
            max_attempts=max_attempts,
        )
        # Ensure deterministic initial order: item_a first, item_b 1s later
        await session.execute(
            sa.update(Job).where(Job.item_id == item_a).values(run_after=now - timedelta(seconds=2))
        )
        await session.execute(
            sa.update(Job).where(Job.item_id == item_b).values(run_after=now - timedelta(seconds=1))
        )
        await session.commit()

    server_down = [False]
    current_item: list[uuid.UUID | None] = [None]
    poison_inferences = [0]
    healthy_inferences = [0]
    claimed_order: list[uuid.UUID] = []

    class _AlternatingCrashTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if server_down[0]:
                raise httpx.ConnectError("whisper-server restarting", request=request)
            if request.url.path == "/health":
                return httpx.Response(200, content=health_ok, request=request)
            async for _ in request.stream:
                pass
            if current_item[0] in (item_a, item_b):
                poison_inferences[0] += 1
                server_down[0] = True
                raise httpx.RemoteProtocolError("server process crashed", request=request)
            healthy_inferences[0] += 1
            return httpx.Response(200, content=ok_inf, request=request)

    cfg = Settings(
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
        TRANSCRIBER_VAD_AVAILABLE=True,
        AUDIO_CACHE_DIR=str(tmp_path),
    )
    breaker = LLMCircuitBreaker()
    enqueued_healthy = False

    async with TranscriberAdapter(cfg, transport=_AlternatingCrashTransport()) as adapter:
        for _ in range(25):
            if breaker.is_open:
                # Simulate systemd RestartSec=5 before daemon probe
                server_down[0] = False
                probe = await adapter.check_health(force=True)
                assert probe.status == "ok"
                breaker.enter_half_open()

            # Interleave a healthy item right after both A and B have crashed once, verifying
            # that a healthy success (record_success) does NOT wipe per-job crash memory.
            if not enqueued_healthy and item_a in claimed_order and item_b in claimed_order:
                enqueued_healthy = True
                async with session_factory() as session:
                    await enqueue_job(
                        session,
                        job_type="transcribe_audio",
                        dedupe_key=f"item:{item_c}",
                        payload={"ground_all_entries": False},
                        feed_id=feed_c,
                        item_id=item_c,
                        priority=5,
                        max_attempts=3,
                    )
                    await session.execute(
                        sa.update(Job)
                        .where(Job.item_id == item_c)
                        .values(run_after=datetime.now(UTC) - timedelta(hours=2))
                    )
                    await session.commit()

            # Advance clock uniformly by shifting every queued run_after back 1h, preserving
            # relative claim order so A and B genuinely alternate!
            async with session_factory() as session:
                await session.execute(
                    sa.update(Job)
                    .where(Job.status == "queued")
                    .values(run_after=Job.run_after - timedelta(hours=1))
                )
                await session.commit()

            async with session_factory() as session:
                job = await claim_next_job(
                    session, worker_id="w-f4", job_types=("transcribe_audio",)
                )
                await session.commit()
            if job is None:
                break
            current_item[0] = job.item_id
            if job.item_id in (item_a, item_b):
                claimed_order.append(job.item_id)
            await execute_transcribe_audio_with_breaker(
                session_factory,
                adapter,
                job=job,
                worker_id="w-f4",
                transcriber_breaker=breaker,
                settings=cfg,
            )

        # Verify both poison items actually interleaved (A then B before either finished)
        assert claimed_order[:2] == [item_a, item_b]
        # Bounded inferences: at most 2 * max_attempts + 2 = 8 total poison inferences
        assert poison_inferences[0] <= 2 * max_attempts + 2
        assert healthy_inferences[0] == 1
        assert breaker.is_open is False
        assert breaker.half_open is False

        async with session_factory() as session:
            for iid in (item_a, item_b):
                j_row = (
                    await session.execute(sa.select(Job).where(Job.item_id == iid))
                ).scalar_one()
                i_row = await session.get(Item, iid)
                assert j_row.status == "failed"
                assert j_row.attempts == max_attempts
                assert i_row is not None and i_row.transcript_status == "failed"
            ic_row = await session.get(Item, item_c)
            assert ic_row is not None and ic_row.transcript_status == "ready"


@pytest.mark.asyncio
async def test_ii01_two_distinct_items_500_escalate_to_config_error(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """II-01: Two distinct items hitting recorded 500 open breaker with transcriber_config_error
    without consuming attempts on either job."""
    mp3 = _synth_mp3_bytes(tmp_path)
    health_ok = (FIXTURES_DIR / "health_ok.json").read_bytes()
    err_500 = (FIXTURES_DIR / "error_500_no_vad.json").read_bytes()

    feed_a, item_a = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)
    feed_b, item_b = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)

    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key=f"item:{item_a}",
            payload={"ground_all_entries": False},
            feed_id=feed_a,
            item_id=item_a,
            priority=10,
            max_attempts=3,
        )
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key=f"item:{item_b}",
            payload={"ground_all_entries": False},
            feed_id=feed_b,
            item_id=item_b,
            priority=20,
            max_attempts=3,
        )
        await session.commit()

    class _Always500(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200, content=health_ok, request=request)
            async for _ in request.stream:
                pass
            return httpx.Response(500, content=err_500, request=request)

    cfg = Settings(
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
        TRANSCRIBER_VAD_AVAILABLE=True,
        AUDIO_CACHE_DIR=str(tmp_path),
    )
    breaker = LLMCircuitBreaker()
    async with TranscriberAdapter(cfg, transport=_Always500()) as adapter:
        # 1st item: released with 0 attempts, breaker stays closed
        async with session_factory() as session:
            ja = await claim_next_job(session, worker_id="w-ii01c", job_types=("transcribe_audio",))
            await session.commit()
        assert ja is not None and ja.item_id == item_a
        r1 = await execute_transcribe_audio_with_breaker(
            session_factory,
            adapter,
            job=ja,
            worker_id="w-ii01c",
            transcriber_breaker=breaker,
            settings=cfg,
        )
        assert r1 is None
        assert breaker.is_open is False

        # 2nd distinct item: escalates to transcriber_config_error, breaker opens, 0 attempts used!
        async with session_factory() as session:
            jb = await claim_next_job(session, worker_id="w-ii01c", job_types=("transcribe_audio",))
            await session.commit()
        assert jb is not None and jb.item_id == item_b
        r2 = await execute_transcribe_audio_with_breaker(
            session_factory,
            adapter,
            job=jb,
            worker_id="w-ii01c",
            transcriber_breaker=breaker,
            settings=cfg,
        )
        assert r2 == "transcriber_config_error"
        assert breaker.is_open is True and breaker.reason == "transcriber_config_error"

        async with session_factory() as session:
            j_rows = (await session.execute(sa.select(Job))).scalars().all()
            assert all(j.attempts == 0 and j.status == "queued" for j in j_rows)
            app_s = await session.get(AppSettings, 1)
            assert app_s is not None and app_s.transcriber_unavailable_since is not None
            assert "config" in (app_s.transcriber_last_error or "").lower()

        # Half-open trial while config error still persists re-opens without consuming attempts
        breaker.enter_half_open()
        async with session_factory() as session:
            await session.execute(
                sa.update(Job)
                .where(Job.item_id == item_a)
                .values(run_after=datetime.now(UTC) - timedelta(seconds=1))
            )
            await session.commit()
        async with session_factory() as session:
            j_ho = await claim_next_job(
                session, worker_id="w-ii01c", job_types=("transcribe_audio",)
            )
            await session.commit()
        assert j_ho is not None
        r3 = await execute_transcribe_audio_with_breaker(
            session_factory,
            adapter,
            job=j_ho,
            worker_id="w-ii01c",
            transcriber_breaker=breaker,
            settings=cfg,
        )
        assert r3 == "transcriber_config_error"
        assert breaker.is_open is True


@pytest.mark.asyncio
async def test_ii01_post_upload_connection_drop_poison_and_distinct_items(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """II-01: Mid-response connection drop after upload follows the exact same poison vs
    2-distinct-item escalation rule when /health is ok."""
    mp3 = _synth_mp3_bytes(tmp_path)
    health_ok = (FIXTURES_DIR / "health_ok.json").read_bytes()

    feed_a, item_a = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)
    feed_b, item_b = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)
    feed_c, item_c = await _seed_audio_item(session_factory, cache_dir=tmp_path, mp3_bytes=mp3)

    class _DropAfterUpload(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200, content=health_ok, request=request)
            async for _ in request.stream:
                pass
            raise httpx.RemoteProtocolError("server crashed mid-inference", request=request)

    cfg = Settings(
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
        TRANSCRIBER_VAD_AVAILABLE=True,
        AUDIO_CACHE_DIR=str(tmp_path),
    )

    # Part A: Single poison item A (starting closed) reaches failed cleanly; breaker stays closed
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key=f"item:{item_a}",
            payload={"ground_all_entries": False},
            feed_id=feed_a,
            item_id=item_a,
            max_attempts=2,
        )
        await session.commit()

    breaker_a = LLMCircuitBreaker()
    async with TranscriberAdapter(cfg, transport=_DropAfterUpload()) as adapter:
        for _ in range(4):
            async with session_factory() as session:
                await session.execute(
                    sa.update(Job)
                    .where(Job.item_id == item_a, Job.status == "queued")
                    .values(run_after=datetime.now(UTC) - timedelta(seconds=1))
                )
                await session.commit()
            async with session_factory() as session:
                ja = await claim_next_job(
                    session, worker_id="w-drop", job_types=("transcribe_audio",)
                )
                await session.commit()
            if ja is None:
                break
            await execute_transcribe_audio_with_breaker(
                session_factory,
                adapter,
                job=ja,
                worker_id="w-drop",
                transcriber_breaker=breaker_a,
                settings=cfg,
            )
        assert breaker_a.is_open is False
        async with session_factory() as session:
            ja_row = (
                await session.execute(sa.select(Job).where(Job.item_id == item_a))
            ).scalar_one()
            ia_row = await session.get(Item, item_a)
            assert ja_row.status == "failed" and ja_row.attempts == 2
            assert ia_row is not None and ia_row.transcript_status == "failed"

        # Part B: Two distinct items B & C dropping after upload -> transcriber_config_error
        async with session_factory() as session:
            await enqueue_job(
                session,
                job_type="transcribe_audio",
                dedupe_key=f"item:{item_b}",
                payload={"ground_all_entries": False},
                feed_id=feed_b,
                item_id=item_b,
                priority=10,
                max_attempts=3,
            )
            await enqueue_job(
                session,
                job_type="transcribe_audio",
                dedupe_key=f"item:{item_c}",
                payload={"ground_all_entries": False},
                feed_id=feed_c,
                item_id=item_c,
                priority=20,
                max_attempts=3,
            )
            await session.commit()

        breaker_bc = LLMCircuitBreaker()
        async with session_factory() as session:
            jb = await claim_next_job(session, worker_id="w-drop", job_types=("transcribe_audio",))
            await session.commit()
        assert jb is not None and jb.item_id == item_b
        assert (
            await execute_transcribe_audio_with_breaker(
                session_factory,
                adapter,
                job=jb,
                worker_id="w-drop",
                transcriber_breaker=breaker_bc,
                settings=cfg,
            )
            is None
        )

        async with session_factory() as session:
            jc = await claim_next_job(session, worker_id="w-drop", job_types=("transcribe_audio",))
            await session.commit()
        assert jc is not None and jc.item_id == item_c
        reason = await execute_transcribe_audio_with_breaker(
            session_factory,
            adapter,
            job=jc,
            worker_id="w-drop",
            transcriber_breaker=breaker_bc,
            settings=cfg,
        )
        assert reason == "transcriber_config_error"
        assert breaker_bc.is_open is True


@pytest.mark.asyncio
async def test_ii03_unexpected_fetch_audio_exception_clears_transcript_status(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """II-03: Unhandled PermissionError in fetch_audio sets error while retrying and moves
    transcript_status to 'failed' (or preserves 'ready' if prior transcript exists) on final DL."""
    feed_id, item_id = await _seed_audio_item(session_factory, transcript_status="queued")
    feed_p, item_prior = await _seed_audio_item(
        session_factory, transcript_status="queued", with_publisher_transcript=True
    )

    def _boom(_cache_dir: Any) -> Path:
        raise PermissionError("audio_cache volume read-only")

    monkeypatch.setattr(fetch_audio_mod, "ensure_audio_cache_dirs", _boom)

    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="fetch_audio",
            dedupe_key=f"item:{item_id}",
            payload={"ground_all_entries": False},
            feed_id=feed_id,
            item_id=item_id,
            max_attempts=3,
        )
        await enqueue_job(
            session,
            job_type="fetch_audio",
            dedupe_key=f"item:{item_prior}",
            payload={"ground_all_entries": False},
            feed_id=feed_p,
            item_id=item_prior,
            max_attempts=1,
        )
        await session.commit()

    policy = SSRFPolicy(resolver=lambda _h: ["93.184.216.34"])
    rate_limiter = DomainRateLimiter(min_interval_seconds=0.0)
    async with SafeHttpClient(policy=policy) as http:
        for attempt_idx in range(1, 4):
            async with session_factory() as session:
                await session.execute(
                    sa.update(Job)
                    .where(Job.item_id == item_id, Job.status == "queued")
                    .values(run_after=datetime.now(UTC) - timedelta(seconds=1))
                )
                await session.commit()
            async with session_factory() as session:
                j = await claim_next_job(session, worker_id="w-ii03", job_types=("fetch_audio",))
                await session.commit()
            assert j is not None
            await execute_claimed_job(
                session_factory,
                http,
                rate_limiter,
                job=j,
                worker_id="w-ii03",
            )
            async with session_factory() as session:
                row = await session.get(Item, item_id)
                assert row is not None
                if attempt_idx < 3:
                    assert row.transcript_status == "queued"
                    assert "PermissionError" in (row.transcript_error or "")
                else:
                    assert row.transcript_status == "failed"
                    assert "PermissionError" in (row.transcript_error or "")

        # Prior transcript item dead-lettered on attempt 1 preserves 'ready'
        # Seed a downloading AudioAsset on item_prior to verify it resets to 'failed' on DL
        async with session_factory() as session:
            now = datetime.now(UTC)
            session.add(
                AudioAsset(
                    id=uuid.uuid4(),
                    item_id=item_prior,
                    enclosure_url="https://cdn.example.net/ep.mp3",
                    fetch_url="https://cdn.example.net/ep.mp3",
                    cache_status="downloading",
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
        async with session_factory() as session:
            jp = await claim_next_job(session, worker_id="w-ii03", job_types=("fetch_audio",))
            await session.commit()
        assert jp is not None and jp.item_id == item_prior
        await execute_claimed_job(session_factory, http, rate_limiter, job=jp, worker_id="w-ii03")
        async with session_factory() as session:
            row_p = await session.get(Item, item_prior)
            assert row_p is not None and row_p.transcript_status == "ready"
            assert "PermissionError" in (row_p.transcript_error or "")
            asset_p = (
                await session.execute(sa.select(AudioAsset).where(AudioAsset.item_id == item_prior))
            ).scalar_one()
            assert asset_p.cache_status == "failed"

        # Missing item_id in handle_fetch_audio_unexpected_error is a safe no-op
        await fetch_audio_mod.handle_fetch_audio_unexpected_error(
            session_factory, uuid.uuid4(), "boom", dead_lettered=True
        )


@pytest.mark.asyncio
async def test_ii04_redownload_stale_and_root_orphan_audio_files_swept(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """II-04: Failed re-download after enclosure URL change removes old file; unreferenced root
    <uuid>.mp3 older than 2h is swept by evict_audio_cache while referenced files stay intact."""
    mp3 = _synth_mp3_bytes(tmp_path)
    feed_id, item_id = await _seed_audio_item(
        session_factory,
        enclosure_url="https://cdn.example.net/v1.mp3",
        cache_dir=tmp_path,
        mp3_bytes=mp3,
    )
    old_file = tmp_path / f"{item_id}.mp3"
    assert old_file.is_file()

    # Change enclosure URL -> defeats cache hit -> re-download returns HTTP 404 (permanent fail)
    async with session_factory() as session:
        item = await session.get(Item, item_id)
        assert item is not None
        item.enclosure_url = "https://cdn.example.net/v2.m4a"
        await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
        await enqueue_job(
            session,
            job_type="fetch_audio",
            dedupe_key=f"item:{item_id}",
            payload={"ground_all_entries": False},
            feed_id=feed_id,
            item_id=item_id,
        )
        await session.commit()

    class _404Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, request=request)

    policy = SSRFPolicy(resolver=lambda _h: ["93.184.216.34"])
    cfg = Settings(AUDIO_CACHE_DIR=str(tmp_path))
    async with SafeHttpClient(policy=policy, transport=_404Transport()) as http:
        async with session_factory() as session:
            j = await claim_next_job(session, worker_id="w-ii04", job_types=("fetch_audio",))
            await session.commit()
        assert j is not None
        await fetch_audio_mod.run_fetch_audio(
            session_factory,
            http,
            DomainRateLimiter(min_interval_seconds=0.0),
            j,
            worker_id="w-ii04",
            claimed_attempt=j.attempts,
            env_settings=cfg,
        )

    assert not old_file.exists(), "Superseded file must be unlinked on re-download"

    # Part B: Orphan root file (e.g. crash between commit and unlink) swept by evict_audio_cache
    _, kept_item = await _seed_audio_item(
        session_factory, cache_dir=tmp_path, mp3_bytes=mp3, state="unread"
    )
    kept_file = tmp_path / f"{kept_item}.mp3"
    orphan_file = tmp_path / f"{uuid.uuid4()}.mp3"
    orphan_file.write_bytes(b"ID3" + b"\x00" * 500)
    non_audio_file = tmp_path / "notes.txt"
    non_audio_file.write_text("keep me", encoding="utf-8")
    stale_epoch = time.time() - 10_000
    os.utime(orphan_file, (stale_epoch, stale_epoch))
    os.utime(non_audio_file, (stale_epoch, stale_epoch))

    async with session_factory() as session:
        summary = await evict_audio_cache(session, env_settings=cfg, cache_dir=tmp_path)
    assert summary.orphans_removed >= 1
    assert not orphan_file.exists()
    assert non_audio_file.is_file()
    assert kept_file.is_file()

    # Non-existent cache dir is a safe no-op for cleanup_orphan_root_audio_files
    from smartrss.audio.cache import cleanup_orphan_root_audio_files

    assert cleanup_orphan_root_audio_files(tmp_path / "does-not-exist", referenced_names=set()) == (
        0,
        0,
    )


@pytest.mark.asyncio
async def test_ii05_publisher_reparse_during_active_audio_job_preserves_status_and_no_dup(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """II-05: Identical publisher re-parse during active local job creates zero duplicate rows
    and keeps status='queued'; updated publisher HTML persists row without clobbering 'queued'."""
    html_v1 = (FIXTURES_DIR / "publisher_transcript_strong.html").read_text(encoding="utf-8")
    html_v2 = (FIXTURES_DIR / "publisher_transcript_span.html").read_text(encoding="utf-8")
    feed_id, item_id = await _seed_audio_item(session_factory, transcript_status="none")

    async with session_factory() as session:
        item = await session.get(Item, item_id)
        assert item is not None
        item.raw_summary = html_v1
        await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
        await session.commit()

    # Initial publisher parse -> ready, 1 row
    async with session_factory() as session:
        res0, ev0 = await try_parse_and_persist_publisher_transcript(session, item_id=item_id)
        if ev0:
            await sync_log.record(session, ev0)
        await session.commit()
    assert res0.status == "persisted"

    # Owner triggers local "Re-transcribe" -> active fetch_audio job & transcript_status='queued'
    async with session_factory() as session:
        item = await session.get(Item, item_id)
        assert item is not None
        item.transcript_status = "queued"
        await enqueue_job(
            session,
            job_type="fetch_audio",
            dedupe_key=f"item:{item_id}",
            payload={"ground_all_entries": True},
            feed_id=feed_id,
            item_id=item_id,
        )
        await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
        await session.commit()

    # Part A: Identical publisher re-parse while job is active -> unchanged, 1 row, still 'queued'
    async with session_factory() as session:
        res_same, ev_same = await try_parse_and_persist_publisher_transcript(
            session, item_id=item_id
        )
        if ev_same:
            await sync_log.record(session, ev_same)
        await session.commit()
    assert res_same.status == "unchanged"
    async with session_factory() as session:
        cnt = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(ItemTranscript)
                .where(ItemTranscript.item_id == item_id)
            )
        ).scalar_one()
        row = await session.get(Item, item_id)
        assert cnt == 1
        assert row is not None and row.transcript_status == "queued"

    # Part B: Updated publisher HTML while job is active -> new row persisted, status stays queued!
    async with session_factory() as session:
        item = await session.get(Item, item_id)
        assert item is not None
        item.raw_summary = html_v2
        await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
        await session.commit()

    async with session_factory() as session:
        res_new, ev_new = await try_parse_and_persist_publisher_transcript(session, item_id=item_id)
        if ev_new:
            await sync_log.record(session, ev_new)
        await session.commit()
    assert res_new.status == "persisted"
    async with session_factory() as session:
        cnt2 = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(ItemTranscript)
                .where(ItemTranscript.item_id == item_id)
            )
        ).scalar_one()
        row2 = await session.get(Item, item_id)
        assert cnt2 == 2
        assert row2 is not None and row2.transcript_status == "queued"


@pytest.mark.asyncio
async def test_ii09_content_length_header_triggers_free_space_check_before_streaming(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """II-09: Known Content-Length > (free - floor) refuses BEFORE streaming any bytes to disk."""
    feed_id, item_id = await _seed_audio_item(session_factory, transcript_status="queued")
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="fetch_audio",
            dedupe_key=f"item:{item_id}",
            payload={"ground_all_entries": False},
            feed_id=feed_id,
            item_id=item_id,
        )
        await session.commit()

    chunks_streamed = [0]

    class _CountingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            chunks_streamed[0] += 1
            yield b"ID3" + (b"\x00" * 1024)

    class _HeaderOnlyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={
                    "content-type": "audio/mpeg",
                    "content-length": str(100 * 1024 * 1024),  # 100 MiB
                },
                stream=_CountingStream(),
                request=request,
            )

    # Free space is floor (5 GiB) + 50 MiB: passes expected_bytes=0, FAILS expected_bytes=100 MiB!
    floor_plus_50m = 5 * (1024**3) + 50 * (1024**2)

    def _tight_disk(_path: object) -> _DiskUsage:
        return _DiskUsage(100 * (1024**3), 90 * (1024**3), floor_plus_50m)

    policy = SSRFPolicy(resolver=lambda _h: ["93.184.216.34"])
    cfg = Settings(AUDIO_CACHE_DIR=str(tmp_path))
    async with SafeHttpClient(policy=policy, transport=_HeaderOnlyTransport()) as http:
        async with session_factory() as session:
            j = await claim_next_job(session, worker_id="w-ii09", job_types=("fetch_audio",))
            await session.commit()
        assert j is not None
        outcome = await fetch_audio_mod.run_fetch_audio(
            session_factory,
            http,
            DomainRateLimiter(min_interval_seconds=0.0),
            j,
            worker_id="w-ii09",
            claimed_attempt=j.attempts,
            env_settings=cfg,
            disk_usage_fn=_tight_disk,
        )

    assert outcome.status == "failed"
    assert chunks_streamed[0] == 0, "Must refuse on Content-Length BEFORE reading any body chunks!"
    assert not list((tmp_path / ".tmp").glob("*.part"))


@pytest.mark.asyncio
async def test_ii10_evict_audio_cache_rechecks_starred_and_active_job_under_lock(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """II-10: Item starred or given an active audio job between initial read and FOR UPDATE lock
    is preserved by evict_audio_cache instead of losing its cached file."""
    mp3 = _synth_mp3_bytes(tmp_path)
    _, item_star = await _seed_audio_item(
        session_factory, state="expired", cache_dir=tmp_path, mp3_bytes=mp3
    )
    feed_act, item_act = await _seed_audio_item(
        session_factory, state="expired", cache_dir=tmp_path, mp3_bytes=mp3
    )
    _, item_ret = await _seed_audio_item(
        session_factory, state="unread", cache_dir=tmp_path, mp3_bytes=mp3
    )
    async with session_factory() as session:
        a_ret = (
            await session.execute(sa.select(AudioAsset).where(AudioAsset.item_id == item_ret))
        ).scalar_one()
        a_ret.downloaded_at = datetime.now(UTC) - timedelta(days=30)
        await session.commit()
    file_star = tmp_path / f"{item_star}.mp3"
    file_act = tmp_path / f"{item_act}.mp3"
    file_ret = tmp_path / f"{item_ret}.mp3"

    # Hold FOR UPDATE locks on item_star, item_act, item_ret in session 2, start evict_audio_cache
    # in session 1 (which reads unlocked state, then blocks on FOR UPDATE), then star item_star &
    # item_ret and enqueue fetch_audio on item_act in session 2 and commit!
    cfg = Settings(AUDIO_CACHE_DIR=str(tmp_path))
    locks_held = asyncio.Event()

    async def _concurrent_protect() -> None:
        async with session_factory() as s2:
            rows = (
                (
                    await s2.execute(
                        sa.select(Item)
                        .where(Item.id.in_([item_star, item_act, item_ret]))
                        .order_by(Item.id.asc())
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            locks_held.set()
            # Give evict_audio_cache time to finish its unlocked scan and block on FOR UPDATE
            await asyncio.sleep(0.15)
            for r in rows:
                if r.id in (item_star, item_ret):
                    r.is_starred = True
            await enqueue_job(
                s2,
                job_type="fetch_audio",
                dedupe_key=f"item:{item_act}",
                payload={"ground_all_entries": False},
                feed_id=feed_act,
                item_id=item_act,
            )
            await sync_log.record(
                s2, [SyncEvent("item", item_star, "upsert"), SyncEvent("item", item_ret, "upsert")]
            )
            await s2.commit()

    async def _run_evict() -> Any:
        await locks_held.wait()
        async with session_factory() as s1:
            return await evict_audio_cache(s1, env_settings=cfg, cache_dir=tmp_path)

    _, summary = await asyncio.gather(_concurrent_protect(), _run_evict())
    assert summary.expired_evicted == 0
    assert summary.retention_evicted == 0
    assert file_star.is_file()
    assert file_act.is_file()
    assert file_ret.is_file()
    async with session_factory() as session:
        assets = (
            (
                await session.execute(
                    sa.select(AudioAsset).where(
                        AudioAsset.item_id.in_([item_star, item_act, item_ret])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert all(a.cache_status == "present" for a in assets)
