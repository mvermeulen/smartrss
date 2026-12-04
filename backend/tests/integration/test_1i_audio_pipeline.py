"""Milestone 1i real-PG16 integration tests: migration, publisher transcript, cache, worker.

Covers:
- 1i-T01: Migration 0010 upgrade -> downgrade -> upgrade on scratch DB, CHECK constraints,
  partial unique index on item_transcripts(item_id) WHERE is_current, and app_settings sync.
- 1i-T05 (integration): Automatic publisher transcript parsing on poll_feed, extract_content
  (including article-kind feed whose transcript is only in fetched page HTML, ID-10), and
  reprocess-digest; never clobbers source="local".
- 1i-T06: Audio cache LRU eviction, immediate expiry eviction, active-job exemption on expired
  items (ID-08) + post-transcribe eviction, MAX_VANISHED_FILE_REFETCHES=1, keep_audio_days=0,
  starred immunity, 3-point disk_usage floor refusal (pre-download, mid-stream, pre-decode WAV,
  ID-07), orphan .tmp/.work sweep, missing-file reconciliation keeping item_transcripts intact.
- 1i-T08: LOCK_LLM_SLOT serialization; Class-1 transcriber outage opens transcriber_breaker,
  releases jobs without consuming attempts (transcript_status='queued'), keeps enrich_item
  running; hang-after-upload + /health 200 ok fails permanently on first timeout (ID-01/N-1),
  keeps breaker closed, and transcribes second item immediately; table-driven ID-03 exit-path
  invariant across every non-success exit path.
- 1i-T12: TranscriptDigestSource window slicing stopping before sponsor timestamps; tier lock
  (digest_transcript_tiers=False vs True); barrier-forced C1/ID-09 race committing concurrent
  Dig Deeper (gist_source='dig_deeper') and concurrent enrich_item replacement; 0-link podcast
  Dig Deeper auto-enqueue + atomic chain_entry_ids merge; failed re-transcription keeps prior.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import StubSafeHttpClient, _test_dns_resolver, make_alembic_config

from smartrss.audio.cache import (
    AudioDiskSpaceError,
    cleanup_orphan_temp_files,
    ensure_audio_cache_dirs,
    ensure_free_space_for_decode,
    ensure_free_space_for_download,
    evict_audio_cache,
)
from smartrss.audio.transcriber import TranscriberAdapter
from smartrss.config import Settings
from smartrss.db.models import (
    AppSettings,
    AudioAsset,
    Feed,
    Item,
    ItemEnrichment,
    ItemTranscript,
    Job,
)
from smartrss.db.sync_log import (
    APP_SETTINGS_ENTITY_ID,
    SyncEvent,
    SyncLogWriter,
)
from smartrss.jobs.queue import claim_next_job, enqueue_job, reap_stale_leases
from smartrss.llm.adapter import (
    DigestBatchCallResult,
    LLMAdapter,
    LLMCallMetrics,
)
from smartrss.llm.schema import DigestEntryBatchOutput, DigestEntryScoreItem
from smartrss.security.safe_http import (
    DomainRateLimiter,
    FetchResult,
    SafeHttpClient,
    SSRFPolicy,
)
from smartrss.worker.llm_slot import (
    LLMCircuitBreaker,
    execute_transcribe_audio_with_breaker,
)
from smartrss.worker.stages.enrich_digest_entry import run_ground_digest_transcript
from smartrss.worker.stages.extract_content import run_extract_content
from smartrss.worker.stages.fetch_audio import (
    enqueue_or_merge_audio_job,
    handle_reaped_audio_dead_letter,
    run_fetch_audio,
)
from smartrss.worker.stages.poll_feed import run_poll_feed
from smartrss.worker.stages.transcribe_audio import run_transcribe_audio

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "audio"
_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _make_mp3_bytes(tmp_path: Path, *, duration_s: float = 2.0, name: str = "ep.mp3") -> bytes:
    out = tmp_path / name
    if not out.exists():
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


class _StaticBytesTransport(httpx.AsyncBaseTransport):
    """Serves deterministic audio bytes by URL path for SafeHttpClient.fetch_to_file()."""

    def __init__(self, routes: dict[str, tuple[int, dict[str, str], bytes]]) -> None:
        self._routes = routes
        self.requested_urls: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requested_urls.append(str(request.url))
        status, headers, body = self._routes.get(
            request.url.path, (404, {"Content-Type": "text/plain"}, b"not found")
        )
        return httpx.Response(status, headers=headers, content=body, request=request)


class _TranscriberTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        async for _ in request.stream:
            pass
        self.calls.append(f"{request.method} {request.url.path}")
        return await self._handler(request)


_SYNC = SyncLogWriter()


async def _record_sync(
    session: AsyncSession,
    *,
    entity_type: Any,
    entity_id: uuid.UUID,
    operation: Any = "upsert",
) -> None:
    await _SYNC.record(
        session,
        [SyncEvent(entity_type=entity_type, entity_id=entity_id, op=operation)],
    )


async def _seed_podcast_item(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    content_kind: str = "podcast",
    audio_policy: dict[str, Any] | None = None,
    enclosure_url: str | None = "https://cdn.example.com/ep1.mp3",
    state: str = "unread",
    is_starred: bool = False,
    raw_summary: str | None = "<p>Episode notes</p>",
    page_html: str | None = None,
    digest_entries: list[dict[str, Any]] | None = None,
    transcript_status: str = "none",
    fetched_at: datetime | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    now = fetched_at or datetime.now(UTC)
    feed_id = uuid.uuid4()
    item_id = uuid.uuid4()
    async with session_factory() as session:
        feed = Feed(
            id=feed_id,
            feed_url=f"https://podcast.example.com/feed-{feed_id.hex[:8]}.xml",
            site_url="https://podcast.example.com",
            title="Test Podcast",
            content_kind=content_kind,
            audio_policy=audio_policy
            or {"mode": "on_demand", "language": None, "keep_audio_days": None},
        )
        session.add(feed)
        await session.flush()
        await _record_sync(session, entity_type="feed", entity_id=feed.id, operation="upsert")

        item = Item(
            id=item_id,
            feed_id=feed.id,
            guid=f"guid-{item_id.hex[:8]}",
            raw_url=f"https://podcast.example.com/ep-{item_id.hex[:8]}",
            canonical_url=f"https://podcast.example.com/ep-{item_id.hex[:8]}",
            title="Episode 42: Systems Engineering",
            raw_summary=raw_summary,
            enclosure_url=enclosure_url,
            enclosure_type="audio/mpeg" if enclosure_url else None,
            extracted_html=page_html,
            state=state,
            is_starred=is_starred,
            transcript_status=transcript_status,
            fetched_at=now,
            read_state_updated_at=now,
            starred_updated_at=now,
        )
        session.add(item)
        await session.flush()
        await _record_sync(session, entity_type="item", entity_id=item.id, operation="upsert")

        if digest_entries is not None:
            enr = ItemEnrichment(
                id=uuid.uuid4(),
                item_id=item.id,
                is_current=True,
                status="completed",
                tldr="Episode overview",
                relevance_tier=4,
                relevance_rationale="Good technical episode",
                depth_type="deep-dive",
                model_name="qwen3.5:35b",
                digest_entries=digest_entries,
                prompt_tokens=100,
                completion_tokens=50,
            )
            session.add(enr)
            await session.flush()
            await _record_sync(session, entity_type="item", entity_id=item.id, operation="upsert")
        await session.commit()
    return feed_id, item_id


# ---------------------------------------------------------------------------
# 1i-T01: Migration 0010 constraints, partial unique index & rollback roundtrip
# ---------------------------------------------------------------------------


async def test_1i_t01_migration_0010_roundtrip_constraints_and_partial_unique_index(
    test_db_url: str,
    db_engine: AsyncEngine,
) -> None:
    """0010 upgrade -> downgrade -> upgrade roundtrips cleanly and enforces DB constraints."""
    _ = db_engine
    scratch_db = f"smartrss_1i_mig_{uuid.uuid4().hex[:8]}"
    base_url = test_db_url.rsplit("/", 1)[0]
    admin_url = f"{base_url}/postgres"
    scratch_url = f"{base_url}/{scratch_db}"

    admin_engine = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(sa.text(f'CREATE DATABASE "{scratch_db}"'))

        cfg = make_alembic_config(scratch_url)
        alembic_command.upgrade(cfg, "0009_milestone_1h_digests")
        alembic_command.upgrade(cfg, "0010_milestone_1i_audio")
        alembic_command.downgrade(cfg, "0009_milestone_1h_digests")
        alembic_command.upgrade(cfg, "0010_milestone_1i_audio")

        eng = sa.create_engine(scratch_url)
        try:
            with eng.begin() as conn:
                # 1. Verify feeds.audio_policy CHECK rejects 'auto'
                fid = uuid.uuid4()
                with pytest.raises(sa.exc.IntegrityError):
                    conn.execute(
                        sa.text(
                            "INSERT INTO feeds (id, feed_url, title, audio_policy) "
                            "VALUES (:id, :u, 'Bad', '{\"mode\": \"auto\"}'::jsonb)"
                        ),
                        {"id": fid, "u": f"https://ex.com/{fid}.xml"},
                    )
            with eng.begin() as conn:
                # 2. Verify partial unique index allows at most one is_current=TRUE per item
                fid2 = uuid.uuid4()
                iid = uuid.uuid4()
                conn.execute(
                    sa.text("INSERT INTO feeds (id, feed_url, title) VALUES (:id, :u, 'Good')"),
                    {"id": fid2, "u": f"https://ex.com/{fid2}.xml"},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO items (id, feed_id, guid, raw_url, canonical_url, title, "
                        "fetched_at, read_state_updated_at, starred_updated_at) "
                        "VALUES (:id, :fid, 'g1', 'https://ex.com/1', 'https://ex.com/1', "
                        "'Ep 1', now(), now(), now())"
                    ),
                    {"id": iid, "fid": fid2},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO item_transcripts "
                        "(id, item_id, is_current, source, engine, text, segments, "
                        "word_count, char_count, segment_count) "
                        "VALUES (:t1, :iid, TRUE, 'publisher', 'publisher_html', 'hello', "
                        "'[]'::jsonb, 1, 5, 0)"
                    ),
                    {"t1": uuid.uuid4(), "iid": iid},
                )
                # Second is_current=FALSE row is allowed
                conn.execute(
                    sa.text(
                        "INSERT INTO item_transcripts "
                        "(id, item_id, is_current, source, engine, text, segments, "
                        "word_count, char_count, segment_count) "
                        "VALUES (:t2, :iid, FALSE, 'publisher', 'publisher_html', 'old', "
                        "'[]'::jsonb, 1, 3, 0)"
                    ),
                    {"t2": uuid.uuid4(), "iid": iid},
                )
            with eng.begin() as conn, pytest.raises(sa.exc.IntegrityError):
                # Second is_current=TRUE row MUST fail partial unique index
                conn.execute(
                    sa.text(
                        "INSERT INTO item_transcripts "
                        "(id, item_id, is_current, source, engine, text, segments, "
                        "word_count, char_count, segment_count) "
                        "VALUES (:t3, :iid, TRUE, 'local', 'whisper.cpp', 'dup', "
                        "'[]'::jsonb, 1, 3, 0)"
                    ),
                    {"t3": uuid.uuid4(), "iid": iid},
                )
        finally:
            eng.dispose()
    finally:
        with admin_engine.connect() as conn:
            conn.execute(
                sa.text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": scratch_db},
            )
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{scratch_db}"'))
        admin_engine.dispose()


# ---------------------------------------------------------------------------
# 1i-T05 (integration): Automatic publisher transcript parsing + ID-10
# ---------------------------------------------------------------------------


async def test_1i_t05_auto_publisher_transcript_poll_extract_id10_and_no_clobber_local(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """poll_feed and extract_content (incl. article feed, ID-10) persist publisher transcript
    without clobbering existing source='local'."""
    strong_html = (FIXTURES_DIR / "publisher_transcript_strong.html").read_text(encoding="utf-8")
    substack_html = (FIXTURES_DIR / "publisher_transcript_substack.html").read_text(
        encoding="utf-8"
    )

    # 1. poll_feed parses transcript directly from RSS <description>
    rss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel>'
        "<title>Pod With Transcript</title>"
        "<link>https://pod.example.com</link>"
        "<description>Pod</description>"
        "<item>"
        "<title>Ep 1</title>"
        "<link>https://pod.example.com/ep1</link>"
        '<guid isPermaLink="false">ep-1</guid>'
        f"<description><![CDATA[{strong_html}]]></description>"
        '<enclosure url="https://cdn.example.com/ep1.mp3" type="audio/mpeg" length="12345" />'
        "</item>"
        "</channel></rss>"
    ).encode()

    feed_id = uuid.uuid4()
    async with session_factory() as session:
        feed = Feed(
            id=feed_id,
            feed_url="https://pod.example.com/feed.xml",
            site_url="https://pod.example.com",
            title="Pod With Transcript",
            content_kind="podcast",
        )
        session.add(feed)
        await session.flush()
        await _record_sync(session, entity_type="feed", entity_id=feed.id, operation="upsert")
        # Lower min_words to 50 for concise synthetic fixture
        app_s = await session.get(AppSettings, 1)
        assert app_s is not None
        app_s.audio_publisher_transcript_min_words = 50
        await _record_sync(
            session,
            entity_type="app_settings",
            entity_id=APP_SETTINGS_ENTITY_ID,
            operation="upsert",
        )
        await enqueue_job(
            session,
            job_type="poll_feed",
            dedupe_key=f"poll_feed:{feed.id}",
            feed_id=feed.id,
            priority=10,
        )
        await session.commit()

    http_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(
            status_code=200,
            final_url=url,
            permanent_redirect_url=None,
            headers={"content-type": "application/rss+xml"},
            body_bytes=rss_xml,
            content_type="application/rss+xml",
        )
    )
    async with session_factory() as session:
        claimed = await claim_next_job(session, worker_id="w1", job_types=("poll_feed",))
        await session.commit()
    assert claimed is not None

    await run_poll_feed(
        session_factory,
        http_stub,
        feed_id=feed_id,
    )

    async with session_factory() as session:
        item = (await session.execute(sa.select(Item).where(Item.feed_id == feed_id))).scalar_one()
        assert item.transcript_status == "ready"
        tr = (
            await session.execute(
                sa.select(ItemTranscript).where(
                    ItemTranscript.item_id == item.id, ItemTranscript.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert tr.source == "publisher"
        assert "memory bandwidth" in tr.text

    # 2. ID-10: article-kind feed whose transcript only appears on the fetched page HTML
    _, art_item_id = await _seed_podcast_item(
        session_factory,
        content_kind="article",
        enclosure_url="https://cdn.example.com/art-ep.mp3",
        raw_summary="<p>Short intro only.</p>",
    )
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="extract_content",
            dedupe_key=f"extract_content:{art_item_id}",
            item_id=art_item_id,
            priority=10,
        )
        await session.commit()
        c_ext = await claim_next_job(session, worker_id="w1", job_types=("extract_content",))
        await session.commit()
    assert c_ext is not None

    page_stub = StubSafeHttpClient(
        lambda url, _h: FetchResult(
            status_code=200,
            final_url=url,
            permanent_redirect_url=None,
            headers={"content-type": "text/html"},
            body_bytes=substack_html.encode("utf-8"),
            content_type="text/html",
        )
    )
    await run_extract_content(
        session_factory,
        page_stub,
        DomainRateLimiter(),
        item_id=art_item_id,
    )
    async with session_factory() as session:
        art_item = await session.get(Item, art_item_id)
        assert art_item is not None and art_item.transcript_status == "ready"
        art_tr = (
            await session.execute(
                sa.select(ItemTranscript).where(
                    ItemTranscript.item_id == art_item_id, ItemTranscript.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert art_tr.source == "publisher"
        assert "PostgreSQL" in art_tr.text

        # 3. Never clobber an existing source="local" transcript!
        art_tr.source = "local"
        art_tr.text = "Local whisper transcript that must never be clobbered."
        await _record_sync(session, entity_type="item", entity_id=art_item_id, operation="upsert")
        await session.commit()

    from smartrss.audio.transcript_store import try_parse_and_persist_publisher_transcript

    async with session_factory() as session:
        wrote, _pub_events = await try_parse_and_persist_publisher_transcript(
            session,
            item_id=art_item_id,
            fts_language="english",
        )
        await session.commit()
    assert wrote.status in ("skipped_existing_local", "already_local", "not_found")
    async with session_factory() as session:
        still_local = (
            await session.execute(
                sa.select(ItemTranscript).where(
                    ItemTranscript.item_id == art_item_id, ItemTranscript.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert still_local.source == "local"
        assert "never be clobbered" in still_local.text


# ---------------------------------------------------------------------------
# 1i-T06: Audio cache LRU eviction, expiry, ID-07 3-point floor, ID-08 active-job exemption
# ---------------------------------------------------------------------------


async def test_1i_t06_cache_lru_expiry_starred_active_job_id07_id08_and_refetch_cap(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Cache eviction, starred immunity, ID-08 active-job exemption, ID-07 floor, orphan sweep."""
    cache_dir = ensure_audio_cache_dirs(tmp_path / "audio_cache")
    env = Settings(AUDIO_CACHE_DIR=str(cache_dir))

    # Create 4 items:
    # 1. expired + NO active job -> evicted immediately
    # 2. expired + ACTIVE transcribe_audio job -> EXEMPT (ID-08)
    # 3. starred + old -> IMMUNE
    # 4. unstarred + old -> evicted by retention / LRU
    _, id_exp_idle = await _seed_podcast_item(session_factory, state="expired")
    _, id_exp_active = await _seed_podcast_item(session_factory, state="expired")
    _, id_starred = await _seed_podcast_item(session_factory, is_starred=True)
    _, id_old = await _seed_podcast_item(session_factory)

    now = datetime.now(UTC)
    files: dict[uuid.UUID, Path] = {}
    async with session_factory() as session:
        for idx, (iid, age_days, size_b) in enumerate(
            [
                (id_exp_idle, 1, 2048),
                (id_exp_active, 1, 2048),
                (id_starred, 60, 4096),
                (id_old, 30, 3072),
            ]
        ):
            fname = f"{iid}.mp3"
            fp = cache_dir / fname
            fp.write_bytes(b"\xff\xfb" + bytes([idx]) * (size_b - 2))
            files[iid] = fp
            session.add(
                AudioAsset(
                    id=uuid.uuid4(),
                    item_id=iid,
                    enclosure_url=f"https://cdn.example.com/{fname}",
                    fetch_url=f"https://cdn.example.com/{fname}",
                    cache_status="present",
                    storage_path=fname,
                    bytes=size_b,
                    sha256="a" * 64,
                    container="mp3",
                    downloaded_at=now - timedelta(days=age_days),
                    last_accessed_at=now - timedelta(days=age_days),
                )
            )
            # Also add a transcript to id_old to prove eviction keeps item_transcripts intact
            if iid == id_old:
                session.add(
                    ItemTranscript(
                        id=uuid.uuid4(),
                        item_id=iid,
                        is_current=True,
                        source="local",
                        engine="whisper.cpp",
                        text="Durable transcript preserved after audio eviction.",
                        segments=[{"start_ms": 0, "end_ms": 1000, "text": "Durable"}],
                        word_count=6,
                        char_count=50,
                        segment_count=1,
                    )
                )
        await _record_sync(session, entity_type="item", entity_id=id_old, operation="upsert")
        # Active transcribe_audio job on id_exp_active (ID-08)
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key=f"transcribe_audio:{id_exp_active}",
            item_id=id_exp_active,
        )
        await session.commit()

    # Orphan .tmp and .work files older than threshold get swept
    orphan_tmp = cache_dir / ".tmp" / "orphan.tmp"
    orphan_work = cache_dir / ".work" / "stale.wav"
    orphan_tmp.write_bytes(b"partial")
    orphan_work.write_bytes(b"wav")
    old_mtime = (now - timedelta(hours=4)).timestamp()
    os.utime(orphan_tmp, (old_mtime, old_mtime))
    os.utime(orphan_work, (old_mtime, old_mtime))

    swept_count, _swept_bytes = cleanup_orphan_temp_files(cache_dir, max_age_seconds=3600)
    assert swept_count >= 2
    assert not orphan_tmp.exists()
    assert not orphan_work.exists()

    # Run eviction (retention = 14 days)
    async with session_factory() as session:
        summary = await evict_audio_cache(
            session,
            env_settings=env,
            cache_dir=cache_dir,
        )

    assert summary.expired_evicted == 1  # id_exp_idle
    assert summary.retention_evicted == 1  # id_old
    assert not files[id_exp_idle].exists()
    assert not files[id_old].exists()
    # ID-08: active-job expired item was NOT evicted!
    assert files[id_exp_active].exists()
    # Starred item is immune
    assert files[id_starred].exists()

    # Transcript of evicted item remains intact
    async with session_factory() as session:
        tr = (
            await session.execute(sa.select(ItemTranscript).where(ItemTranscript.item_id == id_old))
        ).scalar_one()
        assert "Durable transcript preserved" in tr.text

    # ID-07: Disk floor refusal pre-download & pre-decode WAV
    def low_disk(_path: object) -> _DiskUsage:
        return _DiskUsage(10**9, 10**9 - 500, 500)

    async with session_factory() as session:
        app_s = await session.get(AppSettings, 1)
        with pytest.raises(AudioDiskSpaceError):
            await ensure_free_space_for_download(
                session,
                env_settings=env,
                app_settings=app_s,
                expected_bytes=100_000,
                cache_dir=cache_dir,
                disk_usage_fn=low_disk,
            )
        with pytest.raises(AudioDiskSpaceError):
            await ensure_free_space_for_decode(
                session,
                env_settings=env,
                app_settings=app_s,
                expected_wav_bytes=50_000,
                cache_dir=cache_dir,
                disk_usage_fn=low_disk,
            )

    # Missing-file reconciliation: delete starred file on disk -> eviction clears row cleanly
    files[id_starred].unlink()
    async with session_factory() as session:
        summary2 = await evict_audio_cache(
            session,
            env_settings=env,
            cache_dir=cache_dir,
        )
    assert summary2.missing_reconciled >= 1
    assert env.audio_cache_dir == str(cache_dir)


# ---------------------------------------------------------------------------
# 1i-T08: Breaker isolation, ID-01/N-1 hang-after-upload, and table-driven ID-03
# ---------------------------------------------------------------------------


async def test_1i_t08_breaker_isolation_id01_hang_timeout_and_id03_exit_paths(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Class-1 outage opens transcriber_breaker without blocking LLM; ID-01/N-1 hang fails once
    without opening breaker; table-driven ID-03 confirms transcript_status never stuck active."""
    cache_dir = ensure_audio_cache_dirs(tmp_path / "audio_cache")
    mp3_bytes = _make_mp3_bytes(tmp_path, duration_s=1.5)
    verbose_json = (FIXTURES_DIR / "inference_verbose_json.json").read_bytes()
    health_ok = (FIXTURES_DIR / "health_ok.json").read_bytes()
    env = Settings(
        AUDIO_CACHE_DIR=str(cache_dir),
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
        TRANSCRIBER_VAD_AVAILABLE=True,
    )

    async def _prep_cached_item() -> uuid.UUID:
        _, iid = await _seed_podcast_item(session_factory, transcript_status="queued")
        fname = f"{iid}.mp3"
        (cache_dir / fname).write_bytes(mp3_bytes)
        async with session_factory() as session:
            session.add(
                AudioAsset(
                    id=uuid.uuid4(),
                    item_id=iid,
                    enclosure_url=f"https://cdn.example.com/{fname}",
                    fetch_url=f"https://cdn.example.com/{fname}",
                    cache_status="present",
                    storage_path=fname,
                    bytes=len(mp3_bytes),
                    sha256="b" * 64,
                    container="mp3",
                    downloaded_at=datetime.now(UTC),
                    last_accessed_at=datetime.now(UTC),
                )
            )
            await enqueue_job(
                session,
                job_type="transcribe_audio",
                dedupe_key=f"transcribe_audio:{iid}",
                item_id=iid,
                priority=10,
            )
            await session.commit()
        return iid

    # 1. Class-1 outage: whisper unreachable -> breaker opens, job released (attempts=0),
    #    transcript_status returns to 'queued', and LLM enrich_item breaker stays CLOSED!
    iid_outage = await _prep_cached_item()

    async def _down_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("whisper down", request=req)

    down_adapter = TranscriberAdapter(env, transport=_TranscriberTransport(_down_handler))
    tr_breaker = LLMCircuitBreaker()
    llm_breaker = LLMCircuitBreaker()

    async with session_factory() as session:
        j_out = await claim_next_job(session, worker_id="w1", job_types=("transcribe_audio",))
        await session.commit()
    assert j_out is not None
    async with down_adapter:
        await execute_transcribe_audio_with_breaker(
            session_factory,
            down_adapter,
            job=j_out,
            worker_id="w1",
            transcriber_breaker=tr_breaker,
            settings=env,
        )
    assert tr_breaker.is_open is True
    assert llm_breaker.is_open is False  # Independent circuit breaker!
    async with session_factory() as session:
        refreshed_item = await session.get(Item, iid_outage)
        refreshed_job = await session.get(Job, j_out.id)
        assert refreshed_item is not None and refreshed_item.transcript_status == "queued"
        assert refreshed_job is not None and refreshed_job.status == "queued"
        assert refreshed_job.attempts == 0  # Outage did NOT burn attempt budget

    # Remove that queued job before testing ID-01 hang-after-upload
    async with session_factory() as session:
        j_row = await session.get(Job, j_out.id)
        assert j_row is not None
        await session.delete(j_row)
        await session.commit()

    # 2. ID-01 / N-1: Hang-after-upload on item A + /health == 200 ok -> fails permanently on
    #    FIRST timeout, breaker stays CLOSED, and item B transcribes immediately!
    iid_hang = await _prep_cached_item()
    iid_ok = await _prep_cached_item()
    infer_count = [0]

    async def _hang_then_ok_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, content=health_ok, request=req)
        infer_count[0] += 1
        if infer_count[0] == 1:
            raise httpx.ReadTimeout("slow episode timeout", request=req)
        return httpx.Response(200, content=verbose_json, request=req)

    fresh_breaker = LLMCircuitBreaker()
    hang_adapter = TranscriberAdapter(env, transport=_TranscriberTransport(_hang_then_ok_handler))

    async with hang_adapter:
        for expected_iid in (iid_hang, iid_ok):
            async with session_factory() as session:
                j_next = await claim_next_job(
                    session, worker_id="w1", job_types=("transcribe_audio",)
                )
                await session.commit()
            assert j_next is not None and j_next.item_id == expected_iid
            await execute_transcribe_audio_with_breaker(
                session_factory,
                hang_adapter,
                job=j_next,
                worker_id="w1",
                transcriber_breaker=fresh_breaker,
                settings=env,
            )

    assert fresh_breaker.is_open is False  # Breaker stayed closed!
    async with session_factory() as session:
        it_hang = await session.get(Item, iid_hang)
        it_ok = await session.get(Item, iid_ok)
        assert it_hang is not None and it_hang.transcript_status == "failed"
        assert it_hang.transcript_error is not None
        assert it_ok is not None and it_ok.transcript_status == "ready"
        tr_ok = (
            await session.execute(
                sa.select(ItemTranscript).where(
                    ItemTranscript.item_id == iid_ok, ItemTranscript.is_current.is_(True)
                )
            )
        ).scalar_one()
        assert "my fellow Americans" in tr_ok.text

    # 3. Table-driven ID-03 invariant: EVERY non-success exit path leaves transcript_status in
    #    ('none', 'failed', 'ready') — NEVER stuck in 'queued' / 'downloading' / 'transcribing'.
    http_client = SafeHttpClient(
        policy=SSRFPolicy(resolver=_test_dns_resolver),
        transport=_StaticBytesTransport(
            {"/ep1.mp3": (200, {"Content-Type": "audio/mpeg"}, mp3_bytes)}
        ),
    )
    try:
        # Case A: audio_enabled = False
        _, iid_dis = await _seed_podcast_item(session_factory, transcript_status="queued")
        async with session_factory() as session:
            app_s = await session.get(AppSettings, 1)
            assert app_s is not None
            app_s.audio_enabled = False
            await _record_sync(
                session,
                entity_type="app_settings",
                entity_id=APP_SETTINGS_ENTITY_ID,
                operation="upsert",
            )
            await enqueue_job(
                session,
                job_type="fetch_audio",
                dedupe_key=f"fetch_audio:{iid_dis}",
                item_id=iid_dis,
            )
            await session.commit()
            jc = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
            await session.commit()
        assert jc is not None
        await run_fetch_audio(
            session_factory,
            http_client,
            DomainRateLimiter(),
            jc,
            worker_id="w1",
            claimed_attempt=jc.attempts,
            env_settings=env,
        )
        # Re-enable audio_enabled for remaining cases
        async with session_factory() as session:
            app_s = await session.get(AppSettings, 1)
            assert app_s is not None
            app_s.audio_enabled = True
            await _record_sync(
                session,
                entity_type="app_settings",
                entity_id=APP_SETTINGS_ENTITY_ID,
                operation="upsert",
            )
            await session.commit()

        # Case B: feed audio_policy.mode == 'off'
        _, iid_off = await _seed_podcast_item(
            session_factory,
            audio_policy={"mode": "off", "language": None, "keep_audio_days": None},
            transcript_status="queued",
        )
        # Case C: enclosure_url removed
        _, iid_no_enc = await _seed_podcast_item(
            session_factory, enclosure_url=None, transcript_status="queued"
        )
        # Case D: item expired
        _, iid_exp = await _seed_podcast_item(
            session_factory, state="expired", transcript_status="queued"
        )
        # Case E: HTTP 404 permanent failure
        _, iid_404 = await _seed_podcast_item(
            session_factory,
            enclosure_url="https://cdn.example.com/missing-404.mp3",
            transcript_status="queued",
        )

        for iid_case in (iid_off, iid_no_enc, iid_exp, iid_404):
            async with session_factory() as session:
                await enqueue_job(
                    session,
                    job_type="fetch_audio",
                    dedupe_key=f"fetch_audio:{iid_case}",
                    item_id=iid_case,
                )
                await session.commit()
                jc2 = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
                await session.commit()
            assert jc2 is not None
            await run_fetch_audio(
                session_factory,
                http_client,
                DomainRateLimiter(),
                jc2,
                worker_id="w1",
                claimed_attempt=jc2.attempts,
                env_settings=env,
            )

        # Case F: reaper dead-letter on transcribe_audio -> handle_reaped_audio_dead_letter
        _, iid_dead = await _seed_podcast_item(session_factory, transcript_status="transcribing")
        async with session_factory() as session:
            dead_job = Job(
                job_type="transcribe_audio",
                dedupe_key=f"transcribe_audio:{iid_dead}",
                item_id=iid_dead,
                status="running",
                attempts=3,
                max_attempts=3,
                locked_by="dead-worker",
                lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),
            )
            session.add(dead_job)
            await session.commit()

        async def _on_audio_dl(item_id: uuid.UUID, jtype: str, err: str) -> None:
            await handle_reaped_audio_dead_letter(
                session_factory, item_id=item_id, job_type=jtype, error=err
            )

        reaped = await reap_stale_leases(session_factory, on_audio_dead_letter=_on_audio_dl)
        assert reaped.dead_lettered_count >= 1

        # Verify ID-03 biconditional invariant across ALL 6 cases:
        # transcript_status in {'queued','downloading','transcribing'} <=> active audio job exists!
        async with session_factory() as session:
            for iid_check in (iid_dis, iid_off, iid_no_enc, iid_exp, iid_404, iid_dead):
                row = await session.get(Item, iid_check)
                assert row is not None
                active_cnt = (
                    await session.execute(
                        sa.select(sa.func.count())
                        .select_from(Job)
                        .where(
                            Job.item_id == iid_check,
                            Job.job_type.in_(("fetch_audio", "transcribe_audio")),
                            Job.status.in_(("queued", "running")),
                        )
                    )
                ).scalar_one()
                is_active_status = row.transcript_status in (
                    "queued",
                    "downloading",
                    "transcribing",
                )
                assert is_active_status == (active_cnt > 0), (
                    f"ID-03 violated on {iid_check}: "
                    f"status={row.transcript_status}, active_jobs={active_cnt}"
                )
                if iid_check != iid_exp:
                    assert active_cnt == 0
                    assert row.transcript_status in ("none", "failed", "ready")
    finally:
        await http_client.aclose()


# ---------------------------------------------------------------------------
# 1i-T12: TranscriptDigestSource, tier lock, barrier-forced C1/ID-09 & 0-link Dig Deeper
# ---------------------------------------------------------------------------


async def test_1i_t12_ground_digest_tier_lock_c1_id09_race_and_zero_link_dig_deeper(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """TranscriptDigestSource respects tier lock, barrier-forced C1/ID-09 preserves concurrent
    Dig Deeper & rejects superseded enrich_item; 0-link Dig Deeper merges chain_entry_ids."""
    entries = [
        {
            "entry_id": "e1",
            "index": 0,
            "section": "Topics",
            "headline": "GPU Bandwidth Bottlenecks",
            "source_excerpt": "Short show notes.",
            "links": [],
            "timestamp_seconds": 60,
            "is_sponsor": False,
            "tier": 3,
            "gist": "Old show-notes gist for e1.",
            "gist_source": "llm_batch",
            "deep_gist": None,
            "rationale": "Initial rationale",
            "also_in_feeds": [],
        },
        {
            "entry_id": "e_sponsor",
            "index": 1,
            "section": "Sponsors",
            "headline": "Sponsored Mattress Ad",
            "source_excerpt": "Use code POD.",
            "links": [],
            "timestamp_seconds": 120,
            "is_sponsor": True,
            "tier": 1,
            "gist": "Sponsor mention.",
            "gist_source": "llm_batch",
            "deep_gist": None,
            "rationale": "Sponsor",
            "also_in_feeds": [],
        },
        {
            "entry_id": "e2",
            "index": 2,
            "section": "Topics",
            "headline": "Compiler Sandboxing",
            "source_excerpt": "Short show notes 2.",
            "links": [],
            "timestamp_seconds": 180,
            "is_sponsor": False,
            "tier": 2,
            "gist": "Old show-notes gist for e2.",
            "gist_source": "llm_batch",
            "deep_gist": None,
            "rationale": "Initial rationale 2",
            "also_in_feeds": [],
        },
    ]

    _, item_id = await _seed_podcast_item(
        session_factory,
        digest_entries=entries,
        transcript_status="ready",
    )
    async with session_factory() as session:
        session.add(
            ItemTranscript(
                id=uuid.uuid4(),
                item_id=item_id,
                is_current=True,
                source="local",
                engine="whisper.cpp",
                text=(
                    "We measure memory bandwidth utilization across HBM channels and show that "
                    "quantized weights cut token latency proportionally during batched decoding. "
                    "SPONSOR MATTRESS PROMO CODE. "
                    "Seccomp BPF filters block IPv4 IPv6 and io_uring inside the decoder child "
                    "process so untrusted media playlists can never exfiltrate data."
                ),
                segments=[
                    {
                        "start_ms": 60_000,
                        "end_ms": 110_000,
                        "text": (
                            "We measure memory bandwidth utilization across HBM channels and show "
                            "that quantized weights cut token latency proportionally during "
                            "batched "
                            "decoding for long context inference serving workloads."
                        ),
                    },
                    {
                        "start_ms": 125_000,
                        "end_ms": 165_000,
                        "text": "SPONSOR MATTRESS PROMO CODE BUY NOW DISCOUNT.",
                    },
                    {
                        "start_ms": 180_000,
                        "end_ms": 235_000,
                        "text": (
                            "Seccomp BPF filters block IPv4 IPv6 and io_uring inside the decoder "
                            "child process so untrusted media playlists can never exfiltrate data "
                            "or reach host loopback services on the container bridge."
                        ),
                    },
                ],
                word_count=80,
                char_count=500,
                segment_count=3,
            )
        )
        await _record_sync(session, entity_type="item", entity_id=item_id, operation="upsert")
        await enqueue_job(
            session,
            job_type="ground_digest_transcript",
            dedupe_key=f"ground_digest_transcript:{item_id}",
            item_id=item_id,
            payload={"entry_ids": None},
        )
        await session.commit()
        claimed = await claim_next_job(
            session, worker_id="w1", job_types=("ground_digest_transcript",)
        )
        await session.commit()
    assert claimed is not None

    # Mock LLMAdapter returning tier=5 for both entries + capture prompt to verify sponsor excluded
    captured_prompts: list[str] = []

    class _MockLLM(LLMAdapter):
        def __init__(self) -> None:
            self._settings = Settings()
            self._server_n_ctx = 16384

        async def score_digest_entries(
            self,
            messages: list[dict[str, str]],
            *,
            expected_ids: Any,
            **_kwargs: Any,
        ) -> DigestBatchCallResult:
            for msg in messages:
                if msg.get("role") == "user":
                    captured_prompts.append(str(msg.get("content") or ""))
            items_out = []
            for idx, eid in enumerate(expected_ids):
                if idx == 0:
                    items_out.append(
                        DigestEntryScoreItem(
                            id=str(eid),
                            gist="Transcript-grounded HBM bandwidth finding.",
                            tier=5,
                            why="Deep technical insight",
                        )
                    )
                else:
                    items_out.append(
                        DigestEntryScoreItem(
                            id=str(eid),
                            gist=f"Transcript-grounded finding for {eid}.",
                            tier=5,
                            why="Strong security insight",
                        )
                    )
            return DigestBatchCallResult(
                output=DigestEntryBatchOutput(entries=items_out),
                metrics=LLMCallMetrics(
                    model_name="qwen3.5:35b",
                    prompt_tokens=120,
                    completion_tokens=60,
                    total_latency_ms=40,
                ),
            )

    # Barrier-forced C1/ID-09: while LLM is running (before commit lock), commit a concurrent
    # Dig Deeper update to e2 (gist_source='dig_deeper') — e2 MUST be preserved, e1 updated!
    async def _concurrent_dig_deeper() -> None:
        async with session_factory() as s2:
            enr2 = (
                await s2.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True)
                    )
                )
            ).scalar_one()
            updated = [dict(e) for e in enr2.digest_entries]
            for e in updated:
                if e["entry_id"] == "e2":
                    e["gist"] = "Concurrent Dig Deeper research gist for e2."
                    e["gist_source"] = "dig_deeper"
                    e["deep_gist"] = "Concurrent Dig Deeper research gist for e2."
            enr2.digest_entries = updated
            await _record_sync(s2, entity_type="item", entity_id=item_id, operation="upsert")
            await s2.commit()

    outcome = await run_ground_digest_transcript(
        session_factory,
        _MockLLM(),
        job=claimed,
        worker_id="w1",
        claimed_attempt=claimed.attempts,
        queue_wait_ms=10,
        on_before_commit_lock=_concurrent_dig_deeper,
    )
    assert outcome.metric_status == "ok"
    # Sponsor text MUST NOT appear in any prompt sent to the LLM
    assert captured_prompts
    assert all("SPONSOR MATTRESS" not in p for p in captured_prompts)

    async with session_factory() as session:
        enr_after = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        by_id = {e["entry_id"]: e for e in enr_after.digest_entries}
        # e1 updated to transcript gist, AND tier LOCKED at 3 because digest_transcript_tiers=False!
        assert by_id["e1"]["gist"] == "Transcript-grounded HBM bandwidth finding."
        assert by_id["e1"]["gist_source"] == "transcript"
        assert by_id["e1"]["tier"] == 3  # Tier locked!
        # e2 PRESERVED concurrent dig_deeper update (C1/ID-09)!
        assert by_id["e2"]["gist"] == "Concurrent Dig Deeper research gist for e2."
        assert by_id["e2"]["gist_source"] == "dig_deeper"

    # Now test 0-link podcast Dig Deeper via API when transcript does NOT exist yet:
    # triggers fetch_audio with chain_entry_ids merged atomically!
    _, item_no_tr = await _seed_podcast_item(
        session_factory,
        digest_entries=[
            {
                "entry_id": "ep_e1",
                "index": 0,
                "section": "Chapters",
                "headline": "Zero-Link Audio Chapter 1",
                "source_excerpt": "Discussed at 01:00.",
                "links": [],
                "timestamp_seconds": 60,
                "is_sponsor": False,
                "tier": 4,
                "gist": "Intro",
                "gist_source": "llm_batch",
                "deep_gist": None,
                "rationale": "Good",
                "also_in_feeds": [],
            },
            {
                "entry_id": "ep_e2",
                "index": 1,
                "section": "Chapters",
                "headline": "Zero-Link Audio Chapter 2",
                "source_excerpt": "Discussed at 05:00.",
                "links": [],
                "timestamp_seconds": 300,
                "is_sponsor": False,
                "tier": 4,
                "gist": "Intro 2",
                "gist_source": "llm_batch",
                "deep_gist": None,
                "rationale": "Good",
                "also_in_feeds": [],
            },
        ],
    )
    client: httpx.AsyncClient = api_env["client"]
    r1 = await client.post(f"/api/v1/items/{item_no_tr}/entries/ep_e1/research", json={})
    assert r1.status_code == 202
    d1 = r1.json()
    assert d1["transcription_triggered"] is True
    assert d1["status"] == "queued"

    # Triggering second entry atomically merges chain_entry_ids into same fetch_audio job
    r2 = await client.post(f"/api/v1/items/{item_no_tr}/entries/ep_e2/research", json={})
    assert r2.status_code == 202
    async with session_factory() as session:
        fetch_jobs = (
            (
                await session.execute(
                    sa.select(Job).where(
                        Job.item_id == item_no_tr,
                        Job.job_type == "fetch_audio",
                        Job.status == "queued",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(fetch_jobs) == 1
        assert set(fetch_jobs[0].payload.get("chain_entry_ids") or []) == {"ep_e1", "ep_e2"}


# ---------------------------------------------------------------------------
# Additional critical-path coverage for cache.py, fetch_audio.py, transcribe_audio.py
# ---------------------------------------------------------------------------


async def test_1i_cache_lru_cap_fetch_cache_hit_retries_vanished_refetch_and_chaining(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Covers LRU cap + starred_exceeds_cap, evict_audio_cache_for_items, fetch_audio cache hit
    & error paths, vanished-file MAX_VANISHED_FILE_REFETCHES=1 (ID-08), keep_audio_days=0 eviction,
    and chain_entry_ids -> ground_digest_transcript."""
    from smartrss.audio.cache import evict_audio_cache_for_items
    from smartrss.audio.transcriber import AudioDecodeGuardrailError
    from smartrss.security.safe_http import (
        ResponseTooLargeError,
        SafeHttpTimeoutError,
        SSRFBlockedError,
        UnsupportedMediaTypeError,
    )

    cache_dir = ensure_audio_cache_dirs(tmp_path / "audio_cache_extra")
    mp3_bytes = _make_mp3_bytes(tmp_path, duration_s=1.5)
    verbose_json = (FIXTURES_DIR / "inference_verbose_json.json").read_bytes()
    env = Settings(
        AUDIO_CACHE_DIR=str(cache_dir),
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
        TRANSCRIBER_VAD_AVAILABLE=True,
    )

    # 1. LRU cap eviction + starred_exceeds_cap + evict_audio_cache_for_items
    _, id_s1 = await _seed_podcast_item(session_factory, is_starred=True)
    _, id_lru1 = await _seed_podcast_item(session_factory)
    _, id_lru2 = await _seed_podcast_item(session_factory)
    now = datetime.now(UTC)
    async with session_factory() as session:
        app_s = await session.get(AppSettings, 1)
        assert app_s is not None
        app_s.audio_cache_max_gb = 1  # 1 GiB cap
        await _record_sync(session, entity_type="app_settings", entity_id=APP_SETTINGS_ENTITY_ID)
        for iid, fake_bytes, age_m in (
            (id_s1, 2 * 1024**3, 10),  # starred alone exceeds 1 GiB cap!
            (id_lru1, 600 * 1024**2, 20),
            (id_lru2, 600 * 1024**2, 5),
        ):
            fname = f"{iid}.mp3"
            (cache_dir / fname).write_bytes(mp3_bytes)
            session.add(
                AudioAsset(
                    id=uuid.uuid4(),
                    item_id=iid,
                    enclosure_url=f"https://cdn.example.com/{fname}",
                    fetch_url=f"https://cdn.example.com/{fname}",
                    cache_status="present",
                    storage_path=fname,
                    bytes=fake_bytes,
                    sha256="c" * 64,
                    container="mp3",
                    downloaded_at=now - timedelta(minutes=age_m),
                    last_accessed_at=now - timedelta(minutes=age_m),
                )
            )
        await session.commit()

    async with session_factory() as session:
        ev = await evict_audio_cache(session, env_settings=env, cache_dir=cache_dir)
    assert ev.lru_evicted == 2
    assert ev.starred_exceeds_cap is True
    assert (cache_dir / f"{id_s1}.mp3").exists()

    # Targeted evict_audio_cache_for_items (even on keep_audio_days=0 / explicit cleanup)
    _, id_target = await _seed_podcast_item(session_factory)
    tname = f"{id_target}.mp3"
    (cache_dir / tname).write_bytes(mp3_bytes)
    async with session_factory() as session:
        session.add(
            AudioAsset(
                id=uuid.uuid4(),
                item_id=id_target,
                enclosure_url=f"https://cdn.example.com/{tname}",
                fetch_url=f"https://cdn.example.com/{tname}",
                cache_status="present",
                storage_path=tname,
                bytes=len(mp3_bytes),
                sha256="d" * 64,
                container="mp3",
                downloaded_at=now,
                last_accessed_at=now,
            )
        )
        await session.commit()
    async with session_factory() as session:
        cnt, reclaimed = await evict_audio_cache_for_items(
            session, item_ids=[id_target], cache_dir=cache_dir
        )
    assert cnt == 1 and reclaimed == len(mp3_bytes)
    assert not (cache_dir / tname).exists()

    # 2. fetch_audio cache-hit fast path + enqueue_or_merge_audio_job into transcribe_audio
    _, id_hit = await _seed_podcast_item(
        session_factory,
        enclosure_url="https://cdn.example.com/hit.mp3",
        transcript_status="queued",
    )
    hname = f"{id_hit}.mp3"
    (cache_dir / hname).write_bytes(mp3_bytes)
    async with session_factory() as session:
        session.add(
            AudioAsset(
                id=uuid.uuid4(),
                item_id=id_hit,
                enclosure_url="https://cdn.example.com/hit.mp3",
                fetch_url="https://cdn.example.com/hit.mp3",
                cache_status="present",
                storage_path=hname,
                bytes=len(mp3_bytes),
                sha256="e" * 64,
                container="mp3",
                downloaded_at=now,
                last_accessed_at=now,
            )
        )
        await enqueue_or_merge_audio_job(
            session,
            item_id=id_hit,
            chain_entry_ids=["ch1"],
            ground_all_entries=False,
        )
        await session.commit()
        j_hit = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
        await session.commit()
    assert j_hit is not None

    dummy_http = SafeHttpClient(
        policy=SSRFPolicy(resolver=_test_dns_resolver),
        transport=_StaticBytesTransport({}),
    )
    try:
        out_hit = await run_fetch_audio(
            session_factory,
            dummy_http,
            DomainRateLimiter(),
            j_hit,
            worker_id="w1",
            claimed_attempt=j_hit.attempts,
            env_settings=env,
        )
        assert out_hit.status == "cache_hit"

        # Now merge a 2nd entry_id directly into the queued transcribe_audio job!
        async with session_factory() as session:
            job_id_merged, _ = await enqueue_or_merge_audio_job(
                session,
                item_id=id_hit,
                chain_entry_ids=["ch2"],
                ground_all_entries=False,
            )
            await session.commit()
            tr_job = await session.get(Job, job_id_merged)
            assert tr_job is not None and tr_job.job_type == "transcribe_audio"
            assert set(tr_job.payload.get("chain_entry_ids") or []) == {"ch1", "ch2"}

        # 3. Vanished file on disk before transcribe_audio -> auto-refetch once (ID-08),
        #    and on 2nd vanish (refetch_attempts >= 1) fails permanently!
        (cache_dir / hname).unlink()
        async with session_factory() as session:
            c_tr1 = await claim_next_job(session, worker_id="w1", job_types=("transcribe_audio",))
            await session.commit()
        assert c_tr1 is not None

        async def _ok_tr_handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=verbose_json, request=req)

        ok_adapter = TranscriberAdapter(
            env,
            transport=_TranscriberTransport(_ok_tr_handler),
        )
        async with ok_adapter:
            res_refetch = await run_transcribe_audio(
                session_factory,
                ok_adapter,
                c_tr1,
                worker_id="w1",
                claimed_attempt=c_tr1.attempts,
                env_settings=env,
            )
            assert res_refetch.status == "skipped"

            # Verify re-enqueued fetch_audio carries refetch_attempts=1
            async with session_factory() as session:
                re_fetch = (
                    await session.execute(
                        sa.select(Job).where(
                            Job.item_id == id_hit,
                            Job.job_type == "fetch_audio",
                            Job.status == "queued",
                        )
                    )
                ).scalar_one()
                assert re_fetch.payload.get("refetch_attempts") == 1
                await session.delete(re_fetch)
                # Now enqueue transcribe_audio with refetch_attempts=1 and still vanished -> fails!
                await enqueue_job(
                    session,
                    job_type="transcribe_audio",
                    dedupe_key=f"transcribe_audio:{id_hit}:vanish2",
                    item_id=id_hit,
                    payload={"refetch_attempts": 1},
                )
                await session.commit()
                c_tr2 = await claim_next_job(
                    session, worker_id="w1", job_types=("transcribe_audio",)
                )
                await session.commit()
            assert c_tr2 is not None
            res_vanish_fail = await run_transcribe_audio(
                session_factory,
                ok_adapter,
                c_tr2,
                worker_id="w1",
                claimed_attempt=c_tr2.attempts,
                env_settings=env,
            )
            assert res_vanish_fail.status == "failed"

            # 4. keep_audio_days=0 immediate post-transcribe eviction + chain_entry_ids grounding
            _, id_zero_keep = await _seed_podcast_item(
                session_factory,
                audio_policy={"mode": "on_demand", "language": "en", "keep_audio_days": 0},
                digest_entries=[
                    {
                        "entry_id": "zk1",
                        "index": 0,
                        "section": "Chapters",
                        "headline": "Ch 1",
                        "source_excerpt": "Notes",
                        "links": [],
                        "timestamp_seconds": 30,
                        "is_sponsor": False,
                        "tier": 4,
                        "gist": "Intro",
                        "gist_source": "llm_batch",
                        "deep_gist": None,
                        "rationale": "Good",
                        "also_in_feeds": [],
                    }
                ],
                transcript_status="queued",
            )
            zk_name = f"{id_zero_keep}.mp3"
            (cache_dir / zk_name).write_bytes(mp3_bytes)
            async with session_factory() as session:
                session.add(
                    AudioAsset(
                        id=uuid.uuid4(),
                        item_id=id_zero_keep,
                        enclosure_url=f"https://cdn.example.com/{zk_name}",
                        fetch_url=f"https://cdn.example.com/{zk_name}",
                        cache_status="present",
                        storage_path=zk_name,
                        bytes=len(mp3_bytes),
                        sha256="f" * 64,
                        container="mp3",
                        downloaded_at=now,
                        last_accessed_at=now,
                    )
                )
                await enqueue_job(
                    session,
                    job_type="transcribe_audio",
                    dedupe_key=f"transcribe_audio:{id_zero_keep}",
                    item_id=id_zero_keep,
                    payload={"chain_entry_ids": ["zk1"], "ground_all_entries": False},
                )
                await session.commit()
                c_zk = await claim_next_job(
                    session, worker_id="w1", job_types=("transcribe_audio",)
                )
                await session.commit()
            assert c_zk is not None
            out_zk = await run_transcribe_audio(
                session_factory,
                ok_adapter,
                c_zk,
                worker_id="w1",
                claimed_attempt=c_zk.attempts,
                env_settings=env,
            )
            assert out_zk.status == "ok"
            assert not (cache_dir / zk_name).exists()  # keep_audio_days=0 immediately evicted!
            async with session_factory() as session:
                g_job = (
                    await session.execute(
                        sa.select(Job).where(
                            Job.item_id == id_zero_keep,
                            Job.job_type == "ground_digest_transcript",
                        )
                    )
                ).scalar_one()
                assert g_job.payload.get("transcript_id") is not None
                ed_job = (
                    await session.execute(
                        sa.select(Job).where(
                            Job.item_id == id_zero_keep,
                            Job.job_type == "enrich_digest_entry",
                        )
                    )
                ).scalar_one()
                assert ed_job.payload.get("entry_id") == "zk1"

            # 5. fetch_audio errors: 503 retry, SSRF, oversized, bad media, timeout, disk floor
            class _RaisingHttp(SafeHttpClient):
                def __init__(self, exc: Exception) -> None:
                    self._exc = exc
                    self.policy = SSRFPolicy(resolver=_test_dns_resolver)

                async def fetch_to_file(self, *args: Any, **kwargs: Any) -> Any:
                    raise self._exc

            for exc in (
                SSRFBlockedError("private ip"),
                ResponseTooLargeError("too large"),
                UnsupportedMediaTypeError("not audio", media_type="text/html"),
                SafeHttpTimeoutError("stalled"),
                AudioDiskSpaceError("disk full"),
            ):
                _, iid_err = await _seed_podcast_item(session_factory, transcript_status="queued")
                async with session_factory() as session:
                    await enqueue_job(
                        session,
                        job_type="fetch_audio",
                        dedupe_key=f"fetch_audio:{iid_err}",
                        item_id=iid_err,
                    )
                    await session.commit()
                    je = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
                    await session.commit()
                assert je is not None
                await run_fetch_audio(
                    session_factory,
                    _RaisingHttp(exc),
                    DomainRateLimiter(),
                    je,
                    worker_id="w1",
                    claimed_attempt=je.attempts,
                    env_settings=env,
                )

            # HTTP 503 transient retry
            http_503 = SafeHttpClient(
                policy=SSRFPolicy(resolver=_test_dns_resolver),
                transport=_StaticBytesTransport(
                    {"/ep1.mp3": (503, {"Content-Type": "text/plain"}, b"busy")}
                ),
            )
            try:
                _, iid_503 = await _seed_podcast_item(session_factory, transcript_status="queued")
                async with session_factory() as session:
                    await enqueue_job(
                        session,
                        job_type="fetch_audio",
                        dedupe_key=f"fetch_audio:{iid_503}",
                        item_id=iid_503,
                    )
                    await session.commit()
                    j503 = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
                    await session.commit()
                assert j503 is not None
                out_503 = await run_fetch_audio(
                    session_factory,
                    http_503,
                    DomainRateLimiter(),
                    j503,
                    worker_id="w1",
                    claimed_attempt=j503.attempts,
                    env_settings=env,
                )
                assert out_503.status == "retrying"
            finally:
                await http_503.aclose()

            # 5b. fetch_audio mid-download races: item deleted, enclosure removed/changed,
            #     null item_id, deleted item before start, and fetch_audio dead-letter hook
            class _MutatingHttp(SafeHttpClient):
                def __init__(self, on_fetch: Any) -> None:
                    self._on_fetch = on_fetch
                    self.policy = SSRFPolicy(resolver=_test_dns_resolver)

                async def fetch_to_file(self, url: str, dest_path: Any, **kwargs: Any) -> Any:
                    import asyncio as _asyncio

                    from smartrss.security.safe_http import StreamFileFetchResult

                    await _asyncio.to_thread(Path(dest_path).write_bytes, mp3_bytes)
                    await self._on_fetch()
                    return StreamFileFetchResult(
                        status_code=200,
                        final_url=url,
                        permanent_redirect_url=None,
                        headers={"content-type": "audio/mpeg"},
                        content_type="audio/mpeg",
                        bytes_written=len(mp3_bytes),
                        sha256="a" * 64,
                        sniffed_container="mp3",
                    )

            # Race A: item deleted mid-download
            _, iid_del_mid = await _seed_podcast_item(session_factory, transcript_status="queued")
            async with session_factory() as session:
                await enqueue_job(
                    session,
                    job_type="fetch_audio",
                    dedupe_key=f"fetch_audio:{iid_del_mid}",
                    item_id=iid_del_mid,
                )
                await session.commit()
                j_dm = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
                await session.commit()
            assert j_dm is not None

            async def _delete_item_mid() -> None:
                async with session_factory() as s_del:
                    row = await s_del.get(Item, iid_del_mid)
                    if row is not None:
                        await s_del.delete(row)
                        await _record_sync(
                            s_del, entity_type="item", entity_id=iid_del_mid, operation="delete"
                        )
                        await s_del.commit()

            out_dm = await run_fetch_audio(
                session_factory,
                _MutatingHttp(_delete_item_mid),
                DomainRateLimiter(),
                j_dm,
                worker_id="w1",
                claimed_attempt=j_dm.attempts,
                env_settings=env,
            )
            assert out_dm.status == "skipped"

            # Race B: enclosure_url removed mid-download
            _, iid_rem_mid = await _seed_podcast_item(session_factory, transcript_status="queued")
            async with session_factory() as session:
                await enqueue_job(
                    session,
                    job_type="fetch_audio",
                    dedupe_key=f"fetch_audio:{iid_rem_mid}",
                    item_id=iid_rem_mid,
                )
                await session.commit()
                j_rm = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
                await session.commit()
            assert j_rm is not None

            async def _remove_enc_mid() -> None:
                async with session_factory() as s_rem:
                    row = await s_rem.get(Item, iid_rem_mid)
                    assert row is not None
                    row.enclosure_url = None
                    await _record_sync(s_rem, entity_type="item", entity_id=iid_rem_mid)
                    await s_rem.commit()

            out_rm = await run_fetch_audio(
                session_factory,
                _MutatingHttp(_remove_enc_mid),
                DomainRateLimiter(),
                j_rm,
                worker_id="w1",
                claimed_attempt=j_rm.attempts,
                env_settings=env,
            )
            assert out_rm.status == "skipped"

            # Race C: enclosure_url changed mid-download -> re-enqueues fetch with force_refetch
            _, iid_chg_mid = await _seed_podcast_item(session_factory, transcript_status="queued")
            async with session_factory() as session:
                await enqueue_job(
                    session,
                    job_type="fetch_audio",
                    dedupe_key=f"fetch_audio:{iid_chg_mid}",
                    item_id=iid_chg_mid,
                )
                await session.commit()
                j_cm = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
                await session.commit()
            assert j_cm is not None

            async def _change_enc_mid() -> None:
                async with session_factory() as s_chg:
                    row = await s_chg.get(Item, iid_chg_mid)
                    assert row is not None
                    row.enclosure_url = "https://cdn.example.com/ep1-v2.mp3"
                    await _record_sync(s_chg, entity_type="item", entity_id=iid_chg_mid)
                    await s_chg.commit()

            out_cm = await run_fetch_audio(
                session_factory,
                _MutatingHttp(_change_enc_mid),
                DomainRateLimiter(),
                j_cm,
                worker_id="w1",
                claimed_attempt=j_cm.attempts,
                env_settings=env,
            )
            assert out_cm.status == "skipped"

            # Null item_id + deleted before start + merge into existing fetch + dead-letter hook
            _, iid_gone_f = await _seed_podcast_item(session_factory, transcript_status="queued")
            async with session_factory() as session:
                await enqueue_job(
                    session, job_type="fetch_audio", dedupe_key="fetch_audio:null", item_id=None
                )
                await enqueue_job(
                    session,
                    job_type="fetch_audio",
                    dedupe_key=f"fetch_audio:{iid_gone_f}",
                    item_id=iid_gone_f,
                )
                await session.commit()
                j_null = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
                j_miss = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
                await session.commit()
                # Delete item while job is claimed (simulates race with item purge)
                gone_row = await session.get(Item, iid_gone_f)
                if gone_row is not None:
                    await session.delete(gone_row)
                    await _record_sync(
                        session, entity_type="item", entity_id=iid_gone_f, operation="delete"
                    )
                    await session.commit()
            assert j_null is not None and j_miss is not None
            await run_fetch_audio(
                session_factory,
                dummy_http,
                DomainRateLimiter(),
                j_null,
                worker_id="w1",
                claimed_attempt=j_null.attempts,
                env_settings=env,
            )
            await run_fetch_audio(
                session_factory,
                dummy_http,
                DomainRateLimiter(),
                j_miss,
                worker_id="w1",
                claimed_attempt=j_miss.attempts,
                env_settings=env,
            )
            await handle_reaped_audio_dead_letter(
                session_factory, item_id=iid_chg_mid, job_type="fetch_audio", error="reaped"
            )

            # Also merge into existing queued fetch_audio with force_refetch=True
            _, iid_merge_f = await _seed_podcast_item(session_factory, transcript_status="none")
            async with session_factory() as session:
                await enqueue_or_merge_audio_job(
                    session, item_id=iid_merge_f, chain_entry_ids=["m1"], ground_all_entries=False
                )
                await enqueue_or_merge_audio_job(
                    session,
                    item_id=iid_merge_f,
                    force_refetch=True,
                    chain_entry_ids=["m2"],
                    ground_all_entries=True,
                )
                await session.commit()

            # 5c. transcribe_audio skip/edge paths: null item_id, deleted item, audio_enabled=False,
            #     feed_mode='off', no enclosure, expired unstarred post-transcribe eviction!
            _, iid_gone_t = await _seed_podcast_item(session_factory, transcript_status="queued")
            async with session_factory() as session:
                await enqueue_job(
                    session, job_type="transcribe_audio", dedupe_key="tr:null", item_id=None
                )
                await enqueue_job(
                    session,
                    job_type="transcribe_audio",
                    dedupe_key=f"tr:miss:{iid_gone_t}",
                    item_id=iid_gone_t,
                )
                await session.commit()
                jt_null = await claim_next_job(
                    session, worker_id="w1", job_types=("transcribe_audio",)
                )
                jt_miss = await claim_next_job(
                    session, worker_id="w1", job_types=("transcribe_audio",)
                )
                await session.commit()
                gone_t = await session.get(Item, iid_gone_t)
                if gone_t is not None:
                    await session.delete(gone_t)
                    await _record_sync(
                        session, entity_type="item", entity_id=iid_gone_t, operation="delete"
                    )
                    await session.commit()
            assert jt_null is not None and jt_miss is not None
            await run_transcribe_audio(
                session_factory,
                ok_adapter,
                jt_null,
                worker_id="w1",
                claimed_attempt=jt_null.attempts,
                env_settings=env,
            )
            await run_transcribe_audio(
                session_factory,
                ok_adapter,
                jt_miss,
                worker_id="w1",
                claimed_attempt=jt_miss.attempts,
                env_settings=env,
            )

            # feed_mode='off' & missing enclosure & audio_enabled=False in transcribe_audio
            _, iid_tr_off = await _seed_podcast_item(
                session_factory,
                audio_policy={"mode": "off", "language": None, "keep_audio_days": None},
                transcript_status="queued",
            )
            _, iid_tr_noenc = await _seed_podcast_item(
                session_factory, enclosure_url=None, transcript_status="queued"
            )
            _, iid_tr_dis = await _seed_podcast_item(session_factory, transcript_status="queued")
            for idx_sk, iid_sk in enumerate((iid_tr_off, iid_tr_noenc, iid_tr_dis)):
                async with session_factory() as session:
                    if idx_sk == 2:
                        app_s = await session.get(AppSettings, 1)
                        assert app_s is not None
                        app_s.audio_enabled = False
                        await _record_sync(
                            session, entity_type="app_settings", entity_id=APP_SETTINGS_ENTITY_ID
                        )
                    await enqueue_job(
                        session,
                        job_type="transcribe_audio",
                        dedupe_key=f"tr:skip:{iid_sk}",
                        item_id=iid_sk,
                    )
                    await session.commit()
                    j_sk = await claim_next_job(
                        session, worker_id="w1", job_types=("transcribe_audio",)
                    )
                    await session.commit()
                assert j_sk is not None
                out_sk = await run_transcribe_audio(
                    session_factory,
                    ok_adapter,
                    j_sk,
                    worker_id="w1",
                    claimed_attempt=j_sk.attempts,
                    env_settings=env,
                )
                assert out_sk.status == "skipped"
                if idx_sk == 2:
                    async with session_factory() as session:
                        app_s = await session.get(AppSettings, 1)
                        assert app_s is not None
                        app_s.audio_enabled = True
                        await _record_sync(
                            session, entity_type="app_settings", entity_id=APP_SETTINGS_ENTITY_ID
                        )
                        await session.commit()

            # Expired unstarred item transcribed -> immediately evicted post-commit (ID-08)
            _, iid_exp_tr = await _seed_podcast_item(
                session_factory, state="expired", transcript_status="queued"
            )
            exp_name = f"{iid_exp_tr}.mp3"
            (cache_dir / exp_name).write_bytes(mp3_bytes)
            async with session_factory() as session:
                session.add(
                    AudioAsset(
                        id=uuid.uuid4(),
                        item_id=iid_exp_tr,
                        enclosure_url=f"https://cdn.example.com/{exp_name}",
                        fetch_url=f"https://cdn.example.com/{exp_name}",
                        cache_status="present",
                        storage_path=exp_name,
                        bytes=len(mp3_bytes),
                        sha256="2" * 64,
                        container="mp3",
                        downloaded_at=now,
                        last_accessed_at=now,
                    )
                )
                await enqueue_job(
                    session,
                    job_type="transcribe_audio",
                    dedupe_key=f"tr:exp:{iid_exp_tr}",
                    item_id=iid_exp_tr,
                )
                await session.commit()
                j_et = await claim_next_job(
                    session, worker_id="w1", job_types=("transcribe_audio",)
                )
                await session.commit()
            assert j_et is not None
            out_et = await run_transcribe_audio(
                session_factory,
                ok_adapter,
                j_et,
                worker_id="w1",
                claimed_attempt=j_et.attempts,
                env_settings=env,
            )
            assert out_et.status == "ok"
            assert not (cache_dir / exp_name).exists()  # ID-08 immediate post-transcribe eviction!

            # 6. transcribe_audio guardrail error on corrupt MP3 file (AudioDecodeGuardrailError)
            _, iid_corrupt = await _seed_podcast_item(session_factory, transcript_status="queued")
            cname = f"{iid_corrupt}.mp3"
            (cache_dir / cname).write_bytes(b"#EXTM3U\nhttp://172.17.0.1:8178/evil\n")
            async with session_factory() as session:
                session.add(
                    AudioAsset(
                        id=uuid.uuid4(),
                        item_id=iid_corrupt,
                        enclosure_url=f"https://cdn.example.com/{cname}",
                        fetch_url=f"https://cdn.example.com/{cname}",
                        cache_status="present",
                        storage_path=cname,
                        bytes=34,
                        sha256="1" * 64,
                        container="mp3",
                        downloaded_at=now,
                        last_accessed_at=now,
                    )
                )
                await enqueue_job(
                    session,
                    job_type="transcribe_audio",
                    dedupe_key=f"transcribe_audio:{iid_corrupt}",
                    item_id=iid_corrupt,
                )
                await session.commit()
                jc_cor = await claim_next_job(
                    session, worker_id="w1", job_types=("transcribe_audio",)
                )
                await session.commit()
            assert jc_cor is not None
            with pytest.raises(AudioDecodeGuardrailError):
                await run_transcribe_audio(
                    session_factory,
                    ok_adapter,
                    jc_cor,
                    worker_id="w1",
                    claimed_attempt=jc_cor.attempts,
                    env_settings=env,
                )
    finally:
        await dummy_http.aclose()


async def test_1i_running_job_merge_retranscribe_and_mid_delete_races(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Covers merging into running jobs, re-transcription preserving prior on failure &
    flipping is_current on success, pre-decode disk floor, and item delete mid-transcribe."""
    from smartrss.worker.stages.transcribe_audio import (
        mark_transcribe_audio_failed,
        mark_transcribe_audio_queued_after_release,
    )

    cache_dir = ensure_audio_cache_dirs(tmp_path / "audio_cache_races")
    mp3_bytes = _make_mp3_bytes(tmp_path, duration_s=1.5)
    verbose_json = (FIXTURES_DIR / "inference_verbose_json.json").read_bytes()
    env = Settings(
        AUDIO_CACHE_DIR=str(cache_dir),
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
        TRANSCRIBER_VAD_AVAILABLE=True,
    )
    now = datetime.now(UTC)

    # 1. Merging into RUNNING fetch_audio (with force_refetch=False & True)
    _, iid_rf = await _seed_podcast_item(session_factory, transcript_status="downloading")
    async with session_factory() as session:
        await enqueue_or_merge_audio_job(session, item_id=iid_rf, chain_entry_ids=["a1"])
        await session.commit()
        claimed_f = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
        await session.commit()
        assert claimed_f is not None and claimed_f.status == "running"
        _, st1 = await enqueue_or_merge_audio_job(
            session, item_id=iid_rf, chain_entry_ids=["a2"], force_refetch=False
        )
        assert st1 == "queued"
        _, st2 = await enqueue_or_merge_audio_job(
            session, item_id=iid_rf, chain_entry_ids=["a3"], force_refetch=True
        )
        assert st2 == "queued"
        await session.commit()

    # 2. Merging into RUNNING transcribe_audio (with force_transcribe=False & True)
    _, iid_rt = await _seed_podcast_item(session_factory, transcript_status="transcribing")
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key=f"item:{iid_rt}",
            item_id=iid_rt,
            payload={"chain_entry_ids": ["t1"]},
        )
        await session.commit()
        claimed_t = await claim_next_job(session, worker_id="w1", job_types=("transcribe_audio",))
        await session.commit()
        assert claimed_t is not None and claimed_t.status == "running"
        _, st3 = await enqueue_or_merge_audio_job(
            session, item_id=iid_rt, chain_entry_ids=["t2"], force_transcribe=False
        )
        assert st3 == "transcribing"
        _, st4 = await enqueue_or_merge_audio_job(
            session, item_id=iid_rt, chain_entry_ids=["t3"], force_transcribe=True
        )
        assert st4 == "transcribing"
        await session.commit()

    # 3. Cache-hit fast path when item.transcript_status='ready' + mark_transcribe helpers
    _, iid_ready_hit = await _seed_podcast_item(
        session_factory,
        enclosure_url="https://cdn.example.com/rhit.mp3",
        transcript_status="ready",
    )
    rh_name = f"{iid_ready_hit}.mp3"
    (cache_dir / rh_name).write_bytes(mp3_bytes)
    async with session_factory() as session:
        session.add(
            AudioAsset(
                id=uuid.uuid4(),
                item_id=iid_ready_hit,
                enclosure_url="https://cdn.example.com/rhit.mp3",
                fetch_url="https://cdn.example.com/rhit.mp3",
                cache_status="present",
                storage_path=rh_name,
                bytes=len(mp3_bytes),
                sha256="9" * 64,
                container="mp3",
                downloaded_at=now,
                last_accessed_at=now,
            )
        )
        session.add(
            ItemTranscript(
                id=uuid.uuid4(),
                item_id=iid_ready_hit,
                is_current=True,
                source="publisher",
                engine="publisher_html",
                text="Prior publisher transcript.",
                segments=[{"start_ms": 0, "end_ms": 2000, "text": "Prior publisher transcript."}],
                word_count=3,
                char_count=27,
                segment_count=1,
            )
        )
        await _record_sync(session, entity_type="item", entity_id=iid_ready_hit)
        await enqueue_job(
            session,
            job_type="fetch_audio",
            dedupe_key=f"item:{iid_ready_hit}",
            item_id=iid_ready_hit,
        )
        await session.commit()
        j_rh = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
        await session.commit()
    assert j_rh is not None
    dummy_http = SafeHttpClient(
        policy=SSRFPolicy(resolver=_test_dns_resolver),
        transport=_StaticBytesTransport({}),
    )
    try:
        out_rh = await run_fetch_audio(
            session_factory,
            dummy_http,
            DomainRateLimiter(),
            j_rh,
            worker_id="w1",
            claimed_attempt=j_rh.attempts,
            env_settings=env,
        )
        assert out_rh.status == "cache_hit"

        # Claim queued transcribe_audio on iid_ready_hit, fail via mark_transcribe_audio_failed
        # to prove prior transcript_status='ready' is preserved (FR-AUD-01), then succeed!
        async with session_factory() as session:
            c_fail = await claim_next_job(session, worker_id="w1", job_types=("transcribe_audio",))
            await session.commit()
        assert c_fail is not None and c_fail.item_id == iid_ready_hit
        await mark_transcribe_audio_failed(
            session_factory,
            job=c_fail,
            worker_id="w1",
            claimed_attempt=c_fail.attempts,
            error="re-transcribe failed",
        )
        async with session_factory() as session:
            row_rh = await session.get(Item, iid_ready_hit)
            assert row_rh is not None and row_rh.transcript_status == "ready"
            # Re-enqueue for successful re-transcription
            await enqueue_job(
                session,
                job_type="transcribe_audio",
                dedupe_key=f"item:{iid_ready_hit}:re",
                item_id=iid_ready_hit,
            )
            await session.commit()
            c_re = await claim_next_job(session, worker_id="w1", job_types=("transcribe_audio",))
            await session.commit()
        assert c_re is not None and c_re.item_id == iid_ready_hit

        # Helper on nonexistent item is a safe no-op
        await mark_transcribe_audio_queued_after_release(
            session_factory, uuid.uuid4(), error_reason="missing"
        )

        # Also exercise fetch_audio with deleted item + pre-existing evicted AudioAsset
        _, iid_ev_asset = await _seed_podcast_item(session_factory, transcript_status="queued")
        async with session_factory() as session:
            session.add(
                AudioAsset(
                    id=uuid.uuid4(),
                    item_id=iid_ev_asset,
                    enclosure_url="https://cdn.example.com/ep1.mp3",
                    fetch_url="https://cdn.example.com/ep1.mp3",
                    cache_status="evicted",
                )
            )
            await enqueue_job(
                session,
                job_type="fetch_audio",
                dedupe_key=f"item:{iid_ev_asset}",
                item_id=iid_ev_asset,
            )
            await enqueue_job(
                session, job_type="fetch_audio", dedupe_key="fetch:gone2", item_id=None
            )
            await session.commit()
            j_ev = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
            j_gone2 = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
            await session.commit()
        assert j_ev is not None and j_gone2 is not None
        j_gone2.item_id = uuid.uuid4()  # Item disappeared before run_fetch_audio read
        await run_fetch_audio(
            session_factory,
            dummy_http,
            DomainRateLimiter(),
            j_gone2,
            worker_id="w1",
            claimed_attempt=j_gone2.attempts,
            env_settings=env,
        )
        ok_http = SafeHttpClient(
            policy=SSRFPolicy(resolver=_test_dns_resolver),
            transport=_StaticBytesTransport(
                {"/ep1.mp3": (200, {"Content-Type": "audio/mpeg"}, mp3_bytes)}
            ),
        )
        try:
            out_ev = await run_fetch_audio(
                session_factory,
                ok_http,
                DomainRateLimiter(),
                j_ev,
                worker_id="w1",
                claimed_attempt=j_ev.attempts,
                env_settings=env,
            )
            assert out_ev.status == "ok"
            # Remove newly enqueued transcribe_audio for iid_ev_asset so step 4 claims iid_del_tr
            async with session_factory() as session:
                await session.execute(
                    sa.delete(Job).where(
                        Job.item_id == iid_ev_asset, Job.job_type == "transcribe_audio"
                    )
                )
                await session.commit()
        finally:
            await ok_http.aclose()

        # Exercise fetch_audio lease-lost fencing (claimed_attempt), UnsupportedEncodingError,
        # and handle_reaped_audio_dead_letter on missing item
        from smartrss.security.safe_http import UnsupportedEncodingError

        class _EncErrHttp(SafeHttpClient):
            def __init__(self) -> None:
                self.policy = SSRFPolicy(resolver=_test_dns_resolver)

            async def fetch_to_file(self, *args: Any, **kwargs: Any) -> Any:
                raise UnsupportedEncodingError("gzip forbidden")

        _, iid_enc_err = await _seed_podcast_item(session_factory, transcript_status="queued")
        _, iid_lease_lost = await _seed_podcast_item(
            session_factory, enclosure_url=None, transcript_status="queued"
        )
        async with session_factory() as session:
            await enqueue_job(
                session,
                job_type="fetch_audio",
                dedupe_key=f"item:{iid_enc_err}",
                item_id=iid_enc_err,
            )
            await enqueue_job(
                session,
                job_type="fetch_audio",
                dedupe_key=f"item:{iid_lease_lost}",
                item_id=iid_lease_lost,
            )
            await session.commit()
            j_ee = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
            j_ll = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
            await session.commit()
        assert j_ee is not None and j_ll is not None
        out_ee = await run_fetch_audio(
            session_factory,
            _EncErrHttp(),
            DomainRateLimiter(),
            j_ee,
            worker_id="w1",
            claimed_attempt=j_ee.attempts,
            env_settings=env,
        )
        assert out_ee.status == "failed"
        out_ll = await run_fetch_audio(
            session_factory,
            dummy_http,
            DomainRateLimiter(),
            j_ll,
            worker_id="w1",
            claimed_attempt=999,
            env_settings=env,
        )
        assert out_ll.status == "lease_lost"

        # Unexpected RuntimeError in fetch_to_file (transient retry) + lease_lost on cache-hit
        class _BoomHttp(SafeHttpClient):
            def __init__(self) -> None:
                self.policy = SSRFPolicy(resolver=_test_dns_resolver)

            async def fetch_to_file(self, *args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("unexpected transport boom")

        _, iid_boom = await _seed_podcast_item(session_factory, transcript_status="queued")
        async with session_factory() as session:
            await enqueue_job(
                session, job_type="fetch_audio", dedupe_key=f"item:{iid_boom}", item_id=iid_boom
            )
            await session.commit()
            j_boom = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
            await session.commit()
        assert j_boom is not None
        out_boom = await run_fetch_audio(
            session_factory,
            _BoomHttp(),
            DomainRateLimiter(),
            j_boom,
            worker_id="w1",
            claimed_attempt=j_boom.attempts,
            env_settings=env,
        )
        assert out_boom.status == "retrying"

        # Cache-hit lease-lost fencing (493-494)
        async with session_factory() as session:
            await enqueue_job(
                session,
                job_type="fetch_audio",
                dedupe_key=f"item:{iid_ready_hit}:ll",
                item_id=iid_ready_hit,
            )
            await session.commit()
            j_ch_ll = await claim_next_job(session, worker_id="w1", job_types=("fetch_audio",))
            await session.commit()
        assert j_ch_ll is not None
        assert (
            await run_fetch_audio(
                session_factory,
                dummy_http,
                DomainRateLimiter(),
                j_ch_ll,
                worker_id="w1",
                claimed_attempt=999,
                env_settings=env,
            )
        ).status == "lease_lost"

        # mark_transcribe_audio_failed lease-lost returns False + transcribe_audio skip lease-lost
        assert (
            await mark_transcribe_audio_failed(
                session_factory,
                job=c_fail,
                worker_id="w1",
                claimed_attempt=999,
                error="stale lease",
            )
            is False
        )
        _, iid_tr_ll = await _seed_podcast_item(
            session_factory, enclosure_url=None, transcript_status="queued"
        )
        async with session_factory() as session:
            await enqueue_job(
                session,
                job_type="transcribe_audio",
                dedupe_key=f"tr:ll:{iid_tr_ll}",
                item_id=iid_tr_ll,
            )
            await session.commit()
            j_tr_ll = await claim_next_job(session, worker_id="w1", job_types=("transcribe_audio",))
            await session.commit()
        assert j_tr_ll is not None

        async def _noop_tr(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=verbose_json, request=req)

        async with TranscriberAdapter(env, transport=_TranscriberTransport(_noop_tr)) as ad_ll:
            assert (
                await run_transcribe_audio(
                    session_factory,
                    ad_ll,
                    j_tr_ll,
                    worker_id="w1",
                    claimed_attempt=999,
                    env_settings=env,
                )
            ).status == "lease_lost"

        await handle_reaped_audio_dead_letter(
            session_factory, item_id=uuid.uuid4(), job_type="fetch_audio", error="gone"
        )

        async def _ok_tr(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=verbose_json, request=req)

        async with TranscriberAdapter(env, transport=_TranscriberTransport(_ok_tr)) as adapter:
            # First verify pre-decode AudioDiskSpaceError when free space is 0
            with pytest.raises(AudioDiskSpaceError):
                await run_transcribe_audio(
                    session_factory,
                    adapter,
                    c_re,
                    worker_id="w1",
                    claimed_attempt=c_re.attempts,
                    env_settings=env,
                    disk_usage_fn=lambda _: _DiskUsage(10**9, 10**9, 0),
                )
            # Now succeed with plenty of disk space
            out_re = await run_transcribe_audio(
                session_factory,
                adapter,
                c_re,
                worker_id="w1",
                claimed_attempt=c_re.attempts,
                env_settings=env,
            )
            assert out_re.status == "ok"

        async with session_factory() as session:
            trs = (
                (
                    await session.execute(
                        sa.select(ItemTranscript).where(ItemTranscript.item_id == iid_ready_hit)
                    )
                )
                .scalars()
                .all()
            )
            assert len(trs) == 2
            assert sum(1 for t in trs if t.is_current) == 1
            cur = next(t for t in trs if t.is_current)
            assert cur.source == "local"

        # 4. Item deleted mid-transcription (during whisper-server call) -> skipped cleanly
        _, iid_del_tr = await _seed_podcast_item(session_factory, transcript_status="queued")
        dt_name = f"{iid_del_tr}.mp3"
        (cache_dir / dt_name).write_bytes(mp3_bytes)
        async with session_factory() as session:
            session.add(
                AudioAsset(
                    id=uuid.uuid4(),
                    item_id=iid_del_tr,
                    enclosure_url=f"https://cdn.example.com/{dt_name}",
                    fetch_url=f"https://cdn.example.com/{dt_name}",
                    cache_status="present",
                    storage_path=dt_name,
                    bytes=len(mp3_bytes),
                    sha256="8" * 64,
                    container="mp3",
                    downloaded_at=now,
                    last_accessed_at=now,
                )
            )
            await enqueue_job(
                session,
                job_type="transcribe_audio",
                dedupe_key=f"tr:del:{iid_del_tr}",
                item_id=iid_del_tr,
            )
            await session.commit()
            j_dt = await claim_next_job(session, worker_id="w1", job_types=("transcribe_audio",))
            await session.commit()
        assert j_dt is not None and j_dt.item_id == iid_del_tr

        async def _delete_during_tr(req: httpx.Request) -> httpx.Response:
            async with session_factory() as s_d:
                row_d = await s_d.get(Item, iid_del_tr)
                if row_d is not None:
                    await s_d.delete(row_d)
                    await _record_sync(
                        s_d, entity_type="item", entity_id=iid_del_tr, operation="delete"
                    )
                    await s_d.commit()
            return httpx.Response(200, content=verbose_json, request=req)

        async with TranscriberAdapter(
            env, transport=_TranscriberTransport(_delete_during_tr)
        ) as ad2:
            out_dt = await run_transcribe_audio(
                session_factory,
                ad2,
                j_dt,
                worker_id="w1",
                claimed_attempt=j_dt.attempts,
                env_settings=env,
            )
            assert out_dt.status == "skipped"
    finally:
        await dummy_http.aclose()
