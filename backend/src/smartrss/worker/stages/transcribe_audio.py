"""GPU-slot audio transcription stage (`transcribe_audio`, FR-AUD-05, ID-01, ID-03, ID-08, N-1).

Runs strictly inside LOCK_LLM_SLOT with an independent outage circuit breaker.
Zero DB locks held across decoding or HTTP transcription (C1).
Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.audio.cache import (
    ensure_audio_cache_dirs,
    ensure_free_space_for_decode,
    evict_audio_cache_for_items,
)
from smartrss.audio.transcriber import (
    AudioDecodeGuardrailError,
    TranscriberAdapter,
    TranscriberConfigError,
    TranscriberUnconfiguredError,
)
from smartrss.audio.transcript_store import rebuild_item_fts_preserving_all
from smartrss.config import Settings, get_settings
from smartrss.db.models import (
    AppSettings,
    AudioAsset,
    Feed,
    Item,
    ItemEnrichment,
    ItemTranscript,
    Job,
    ResearchSource,
)
from smartrss.db.sync_log import SyncEvent, execute_synced, sync_log
from smartrss.domain.audio import sanitize_transcript_error
from smartrss.domain.audio_config import (
    resolve_effective_feed_audio_policy,
    resolve_effective_level2_int,
)
from smartrss.extract.audio_ops import estimate_wav_bytes
from smartrss.extract.client import decode_audio_isolated, probe_audio_isolated
from smartrss.jobs.queue import (
    DEFAULT_ENRICH_MAX_ATTEMPTS,
    complete_job,
    compute_queue_wait_ms,
    enqueue_job,
    enqueue_or_mark_rerun,
    fail_job,
)
from smartrss.worker.stages.fetch_audio import DEFAULT_AUDIO_MAX_ATTEMPTS

logger = logging.getLogger(__name__)

MAX_VANISHED_FILE_REFETCHES = 1  # ID-08 cap against infinite re-download loop


@dataclass(frozen=True, slots=True)
class TranscribeAudioOutcome:
    status: str  # "ok" | "skipped" | "failed" | "lease_lost"
    duration_ms: int = 0
    audio_duration_s: float = 0.0
    error: str | None = None


async def record_worker_transcriber_outage(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    error: str,
) -> None:
    """Persist worker-owned transcriber_unavailable_since / last_error without sync events."""
    async with session_factory() as session:
        await execute_synced(
            session,
            sa.update(AppSettings)
            .where(AppSettings.id == 1)
            .values(
                transcriber_unavailable_since=sa.func.coalesce(
                    AppSettings.transcriber_unavailable_since, sa.func.now()
                ),
                transcriber_last_error=error[:300],
            ),
            lambda _res: [],
        )
        await session.commit()


async def clear_worker_transcriber_outage(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Clear worker-owned transcriber outage columns when transcription succeeds."""
    async with session_factory() as session:
        await execute_synced(
            session,
            sa.update(AppSettings)
            .where(
                AppSettings.id == 1,
                AppSettings.transcriber_unavailable_since.is_not(None),
            )
            .values(transcriber_unavailable_since=None, transcriber_last_error=None),
            lambda _res: [],
        )
        await session.commit()


async def mark_transcribe_audio_queued_after_release(
    session_factory: async_sessionmaker[AsyncSession],
    item_id: uuid.UUID,
    *,
    error_reason: str | None,
) -> None:
    """Reset items.transcript_status = 'queued' after outage or SIGTERM release (§5.6, C12)."""
    clean_err = sanitize_transcript_error(error_reason)
    async with session_factory() as session:
        item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if item is None:
            await session.commit()
            return
        now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        if item.transcript_status != "queued" or item.transcript_error != clean_err:
            item.transcript_status = "queued"
            item.transcript_error = clean_err
            item.updated_at = now
            await sync_log.record(session, [SyncEvent("item", item.id, "upsert")])
        await session.commit()


async def mark_transcribe_audio_failed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job: Job,
    worker_id: str,
    claimed_attempt: int,
    error: str,
    run_id: uuid.UUID | None = None,
    duration_ms: int = 1,
    permanent: bool = True,
) -> bool:
    """Record Class-2 failure on item & job (respecting ID-03 retries & prior transcript)."""
    clean_err = sanitize_transcript_error(error) or "Transcription failed"
    queue_wait_ms = compute_queue_wait_ms(job)
    async with session_factory() as session:
        now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        events: list[SyncEvent] = []
        locked_item: Item | None = None
        has_current_tr = False
        if job.item_id is not None:
            locked_item = (
                await session.execute(
                    sa.select(Item).where(Item.id == job.item_id).with_for_update()
                )
            ).scalar_one_or_none()
            if locked_item is not None:
                has_current_tr = (
                    await session.execute(
                        sa.select(ItemTranscript.id).where(
                            ItemTranscript.item_id == locked_item.id,
                            ItemTranscript.is_current.is_(True),
                        )
                    )
                ).scalar_one_or_none() is not None
        fenced, dead_lettered = await fail_job(
            session,
            job_id=job.id,
            job_type="transcribe_audio",
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            max_attempts=job.max_attempts,
            error=error[:500],
            queue_wait_ms=queue_wait_ms,
            duration_ms=max(1, duration_ms),
            permanent=permanent,
            feed_id=job.feed_id,
            item_id=job.item_id,
            run_id=run_id,
        )
        if not fenced:
            await session.rollback()
            return False
        if locked_item is not None:
            if dead_lettered:
                locked_item.transcript_status = "ready" if has_current_tr else "failed"
            else:
                locked_item.transcript_status = "queued"
            locked_item.transcript_error = clean_err
            locked_item.updated_at = now
            events.append(SyncEvent("item", locked_item.id, "upsert"))
        if events:
            await sync_log.record(session, events)
        await session.commit()
    return True


async def run_transcribe_audio(
    session_factory: async_sessionmaker[AsyncSession],
    transcriber: TranscriberAdapter,
    job: Job,
    *,
    worker_id: str,
    claimed_attempt: int,
    env_settings: Settings | None = None,
    run_id: uuid.UUID | None = None,
    disk_usage_fn: Callable[[str | Path], Any] = shutil.disk_usage,
) -> TranscribeAudioOutcome:
    """Execute one `transcribe_audio` job inside LOCK_LLM_SLOT (§5.5).

    Raises Class-1 errors (`TranscriberUnavailableError`, `TranscriberUnconfiguredError`,
    `TranscriberAuthError`, `TranscriberConfigError`) and Class-2 errors
    (`TranscriberItemTimeoutError`, `TranscriberBadAudioError`, `AudioDecodeGuardrailError`,
    `AudioDiskSpaceError`) for the LLM slot breaker & poison-trial guard to classify cleanly.
    """
    cfg = env_settings or get_settings()
    started = time.monotonic()
    queue_wait_ms = compute_queue_wait_ms(job)
    payload = dict(job.payload or {})
    chain_entry_ids = [
        str(x).strip() for x in (payload.get("chain_entry_ids") or []) if str(x).strip()
    ]
    ground_all_entries = bool(payload.get("ground_all_entries", True))
    refetch_attempts = int(payload.get("refetch_attempts", 0))

    if job.item_id is None:
        async with session_factory() as session:
            await complete_job(
                session,
                job_id=job.id,
                job_type="transcribe_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
                run_id=run_id,
            )
            await session.commit()
        return TranscribeAudioOutcome(status="skipped", error="Missing item_id")

    item_id = job.item_id
    cache_dir = ensure_audio_cache_dirs(cfg.audio_cache_dir)

    # --- Step 1 & Step 2: Validate config/asset and mark transcribing (short tx) ---
    async with session_factory() as session:
        item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if item is None:
            await complete_job(
                session,
                job_id=job.id,
                job_type="transcribe_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
                item_id=item_id,
                run_id=run_id,
            )
            await session.commit()
            return TranscribeAudioOutcome(status="skipped", error="Item deleted")

        feed = await session.get(Feed, item.feed_id)
        app_settings = await session.get(AppSettings, 1)
        asset = (
            await session.execute(
                sa.select(AudioAsset).where(AudioAsset.item_id == item_id).with_for_update()
            )
        ).scalar_one_or_none()
        now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

        audio_enabled = bool(app_settings.audio_enabled) if app_settings is not None else True
        feed_mode = str((feed.audio_policy if feed is not None else {}).get("mode") or "on_demand")
        skip_reason: str | None = None
        if not audio_enabled:
            skip_reason = "Audio transcription disabled"
        elif feed is None or feed_mode == "off":
            skip_reason = "Audio disabled for this feed"
        elif not item.enclosure_url:
            skip_reason = "Item has no audio enclosure"

        if skip_reason is not None:
            has_tr = (
                await session.execute(
                    sa.select(ItemTranscript.id).where(
                        ItemTranscript.item_id == item_id,
                        ItemTranscript.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none() is not None
            item.transcript_status = "ready" if has_tr else "failed"
            item.transcript_error = sanitize_transcript_error(skip_reason)
            item.updated_at = now
            completed = await complete_job(
                session,
                job_id=job.id,
                job_type="transcribe_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
                feed_id=item.feed_id,
                item_id=item.id,
                run_id=run_id,
            )
            if not completed:
                await session.rollback()
                return TranscribeAudioOutcome(status="lease_lost")
            await sync_log.record(session, [SyncEvent("item", item.id, "upsert")])
            await session.commit()
            return TranscribeAudioOutcome(status="skipped", error=skip_reason)

        # Check cached audio file presence (ID-08 vanished-file cap)
        cached_path = (
            cache_dir / asset.storage_path
            if (asset is not None and asset.cache_status == "present" and asset.storage_path)
            else None
        )
        if cached_path is None or not cached_path.is_file():
            if refetch_attempts < MAX_VANISHED_FILE_REFETCHES:
                item.transcript_status = "queued"
                item.transcript_error = None
                item.updated_at = now
                if asset is not None:
                    asset.cache_status = "evicted"
                    asset.storage_path = None
                    asset.updated_at = now
                await enqueue_job(
                    session,
                    job_type="fetch_audio",
                    dedupe_key=f"item:{item.id}",
                    payload={
                        "force_refetch": True,
                        "chain_entry_ids": chain_entry_ids,
                        "ground_all_entries": ground_all_entries,
                        "refetch_attempts": refetch_attempts + 1,
                    },
                    feed_id=item.feed_id,
                    item_id=item.id,
                    run_id=run_id,
                    priority=10,
                    max_attempts=DEFAULT_AUDIO_MAX_ATTEMPTS,
                    bump_existing=True,
                )
                completed = await complete_job(
                    session,
                    job_id=job.id,
                    job_type="transcribe_audio",
                    worker_id=worker_id,
                    claimed_attempt=claimed_attempt,
                    queue_wait_ms=queue_wait_ms,
                    duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                    metric_status="skipped",
                    feed_id=item.feed_id,
                    item_id=item.id,
                    run_id=run_id,
                )
                if not completed:
                    await session.rollback()
                    return TranscribeAudioOutcome(status="lease_lost")
                await sync_log.record(session, [SyncEvent("item", item.id, "upsert")])
                await session.commit()
                return TranscribeAudioOutcome(status="skipped", error="Re-enqueued vanished audio")

            # Exceeded vanished-file re-fetch cap -> fail cleanly (ID-08, §5.6)
            err_msg = "Audio file unavailable in cache"
            item.transcript_status = "failed"
            item.transcript_error = err_msg
            item.updated_at = now
            fenced, _dl = await fail_job(
                session,
                job_id=job.id,
                job_type="transcribe_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=err_msg,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                permanent=True,
                feed_id=item.feed_id,
                item_id=item.id,
                run_id=run_id,
            )
            if not fenced:
                await session.rollback()
                return TranscribeAudioOutcome(status="lease_lost")
            await sync_log.record(session, [SyncEvent("item", item.id, "upsert")])
            await session.commit()
            return TranscribeAudioOutcome(status="failed", error=err_msg)

        assert asset is not None and feed is not None
        feed_id = item.feed_id
        asset_id = asset.id
        asset_bytes = int(asset.bytes or cached_path.stat().st_size)
        eff_policy = resolve_effective_feed_audio_policy(feed.audio_policy, app_settings, cfg)
        eff_lang = eff_policy.language
        eff_keep_days = eff_policy.keep_audio_days
        max_duration_min = resolve_effective_level2_int(
            app_settings, cfg, "audio_max_duration_minutes"
        )
        max_duration_seconds = max_duration_min * 60
        vad_enabled = bool(app_settings.audio_vad_enabled) if app_settings is not None else True
        wall_timeout_s = int(
            app_settings.audio_transcribe_wall_seconds if app_settings is not None else 900
        )
        max_segments = int(
            app_settings.audio_transcript_max_segments if app_settings is not None else 5000
        )
        max_chars = int(
            app_settings.audio_transcript_max_chars if app_settings is not None else 400_000
        )

        # Mark transcribing under Item FOR UPDATE
        item.transcript_status = "transcribing"
        item.transcript_error = None
        item.updated_at = now
        await sync_log.record(session, [SyncEvent("item", item.id, "upsert")])
        await session.commit()

    # --- Step 3: Probe -> pre-decode disk floor check -> isolated decode -> transcribe ---
    if not transcriber.configured:
        raise TranscriberUnconfiguredError("TRANSCRIBER_BASE_URL is not configured")
    if vad_enabled and not cfg.transcriber_vad_available:
        raise TranscriberConfigError(
            "audio_vad_enabled is true but TRANSCRIBER_VAD_AVAILABLE is false"
        )

    work_wav_path = cache_dir / ".work" / f"{uuid.uuid4()}.wav"
    try:
        # 3a. Probe container/codec/duration first so we can check pre-decode WAV disk space (ID-07)
        probe_res = await probe_audio_isolated(
            cache_dir=cache_dir,
            input_path=cached_path,
            output_wav_path=work_wav_path,
            max_duration_seconds=max_duration_seconds,
        )
        if not probe_res.ok:
            raise AudioDecodeGuardrailError(probe_res.error or "Audio probe validation failed")

        expected_wav_bytes = estimate_wav_bytes(
            probe_res.duration_s, max_duration_seconds=max_duration_seconds
        )
        async with session_factory() as space_session:
            app_s = await space_session.get(AppSettings, 1)
            await ensure_free_space_for_decode(
                space_session,
                env_settings=cfg,
                app_settings=app_s,
                expected_wav_bytes=expected_wav_bytes,
                cache_dir=cache_dir,
                disk_usage_fn=disk_usage_fn,
            )

        # 3b. Seccomp-confined decode to 16 kHz mono WAV
        decode_res = await decode_audio_isolated(
            cache_dir=cache_dir,
            input_path=cached_path,
            output_wav_path=work_wav_path,
            max_duration_seconds=max_duration_seconds,
        )
        if not decode_res.ok or decode_res.duration_s is None:
            raise AudioDecodeGuardrailError(decode_res.error or "Audio decode failed")

        # 3c. Single-shot streaming WAV upload to host-native whisper-server
        tr_res = await transcriber.transcribe_wav(
            work_wav_path,
            language=eff_lang,
            vad_enabled=vad_enabled,
            wall_timeout_seconds=wall_timeout_s,
            audio_duration_s=decode_res.duration_s,
            max_segments=max_segments,
            max_chars=max_chars,
        )
    except asyncio.CancelledError:
        work_wav_path.unlink(missing_ok=True)
        raise
    finally:
        work_wav_path.unlink(missing_ok=True)

    # --- Step 4: Short commit tx (C10 lock order: Item -> Asset/Transcript -> Jobs -> Sync) ---
    total_duration_ms = max(1, int((time.monotonic() - started) * 1000))
    rtf = (
        round((tr_res.transcribe_wall_ms / 1000.0) / tr_res.audio_duration_s, 4)
        if tr_res.audio_duration_s > 0
        else None
    )
    should_evict_post_commit = False

    async with session_factory() as session:
        now = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        item_row = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if item_row is None:
            await complete_job(
                session,
                job_id=job.id,
                job_type="transcribe_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=total_duration_ms,
                metric_status="skipped",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
            )
            await session.commit()
            return TranscribeAudioOutcome(status="skipped", error="Item deleted mid-transcription")

        asset_row = (
            await session.execute(
                sa.select(AudioAsset).where(AudioAsset.id == asset_id).with_for_update()
            )
        ).scalar_one_or_none()
        if asset_row is not None:
            asset_row.duration_s = tr_res.audio_duration_s
            asset_row.codec = decode_res.codec
            asset_row.container = decode_res.container or asset_row.container
            asset_row.last_accessed_at = now
            asset_row.updated_at = now

        # Flip prior is_current transcript to False and insert durable versioned local row
        prior_rows = (
            (
                await session.execute(
                    sa.select(ItemTranscript)
                    .where(
                        ItemTranscript.item_id == item_id,
                        ItemTranscript.is_current.is_(True),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for prior in prior_rows:
            prior.is_current = False
        if prior_rows:
            await session.flush()

        new_tr = ItemTranscript(
            id=uuid.uuid4(),
            item_id=item_id,
            audio_asset_id=asset_id,
            is_current=True,
            source="local",
            engine=tr_res.engine,
            model=tr_res.model,
            engine_build=tr_res.engine_build,
            vad_enabled=tr_res.vad_enabled,
            language=tr_res.language,
            audio_duration_s=tr_res.audio_duration_s,
            transcribe_wall_ms=tr_res.transcribe_wall_ms,
            word_count=tr_res.word_count,
            char_count=tr_res.char_count,
            segment_count=tr_res.segment_count,
            text=tr_res.text,
            segments=tr_res.segments,
            quality_flags=tr_res.quality_flags,
            created_at=now,
        )
        session.add(new_tr)
        item_row.transcript_status = "ready"
        item_row.transcript_error = None
        item_row.updated_at = now
        await session.flush()

        await rebuild_item_fts_preserving_all(
            session,
            item_row,
            transcript_text=new_tr.text,
            fts_language=cfg.fts_language,
        )

        # Chain digest grounding if item has timestamped non-sponsored entries (1i-Q3 Option A)
        cur_enr = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one_or_none()
        if cur_enr is not None and isinstance(cur_enr.digest_entries, list):
            has_timestamped_editorial = any(
                isinstance(e, dict)
                and not e.get("sponsored")
                and e.get("timestamp_seconds") is not None
                for e in cur_enr.digest_entries
            )
            if has_timestamped_editorial and (ground_all_entries or chain_entry_ids):
                await enqueue_or_mark_rerun(
                    session,
                    job_type="ground_digest_transcript",
                    dedupe_key=f"item:{item_id}",
                    payload={"transcript_id": str(new_tr.id)},
                    feed_id=feed_id,
                    item_id=item_id,
                    run_id=run_id,
                    priority=10,
                    max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                    bump_existing=True,
                )
            # Also chain enrich_digest_entry for clicked Dig Deeper entries (sources or 0-link)
            if chain_entry_ids:
                for eid in chain_entry_ids:
                    entry_match = next(
                        (
                            e
                            for e in cur_enr.digest_entries
                            if isinstance(e, dict) and str(e.get("entry_id") or "") == eid
                        ),
                        None,
                    )
                    if entry_match is None:
                        continue
                    has_ok_sources = (
                        await session.execute(
                            sa.select(ResearchSource.id)
                            .where(
                                ResearchSource.item_id == item_id,
                                ResearchSource.entry_id == eid,
                                ResearchSource.fetch_status == "ok",
                            )
                            .limit(1)
                        )
                    ).scalar_one_or_none() is not None
                    if has_ok_sources or not (entry_match.get("links") or []):
                        await enqueue_or_mark_rerun(
                            session,
                            job_type="enrich_digest_entry",
                            dedupe_key=f"item:{item_id}:entry:{eid}",
                            payload={"entry_id": eid, "use_transcript": True},
                            feed_id=feed_id,
                            item_id=item_id,
                            run_id=run_id,
                            priority=10,
                            max_attempts=DEFAULT_ENRICH_MAX_ATTEMPTS,
                            bump_existing=True,
                        )

        completed = await complete_job(
            session,
            job_id=job.id,
            job_type="transcribe_audio",
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            duration_ms=tr_res.transcribe_wall_ms or total_duration_ms,
            metric_status="ok",
            metric_outcome="transcribed",
            feed_id=feed_id,
            item_id=item_id,
            run_id=run_id,
            model_name=tr_res.model,
            audio_bytes=asset_bytes,
            audio_duration_s=tr_res.audio_duration_s,
            audio_realtime_factor=rtf,
        )
        if not completed:
            await session.rollback()
            return TranscribeAudioOutcome(status="lease_lost")

        await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
        should_evict_post_commit = (
            eff_keep_days == 0 or item_row.state == "expired"
        ) and not item_row.is_starred
        await session.commit()

    if should_evict_post_commit:
        try:
            async with session_factory() as evict_session:
                await evict_audio_cache_for_items(
                    evict_session,
                    item_ids=[item_id],
                    cache_dir=cache_dir,
                    skip_starred=True,
                    skip_active_jobs=True,
                )
        except Exception:
            logger.warning("Post-transcribe audio eviction failed", exc_info=True)

    return TranscribeAudioOutcome(
        status="ok",
        duration_ms=tr_res.transcribe_wall_ms or total_duration_ms,
        audio_duration_s=tr_res.audio_duration_s,
    )
