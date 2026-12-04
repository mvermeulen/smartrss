"""Streaming SSRF-safe audio download stage (`fetch_audio`, FR-AUD-04, ID-03, ID-07, ID-13).

Zero DB locks held across network I/O (C1). Follows the 9-level lock hierarchy (C10).
Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smartrss.audio.cache import (
    AudioDiskSpaceError,
    check_free_space_floor,
    ensure_audio_cache_dirs,
    ensure_free_space_for_download,
    evict_audio_cache,
)
from smartrss.config import Settings, get_settings
from smartrss.db.models import AppSettings, AudioAsset, Feed, Item, ItemTranscript, Job
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.domain.audio import sanitize_transcript_error, strip_analytics_prefixes
from smartrss.domain.audio_config import resolve_effective_level2_int
from smartrss.extract.audio_ops import CONTAINER_TO_EXT
from smartrss.jobs.queue import (
    complete_job,
    compute_queue_wait_ms,
    enqueue_job,
    enqueue_or_mark_rerun,
    fail_job,
)
from smartrss.security.safe_http import (
    AUDIO_ALLOWED_MEDIA_TYPES,
    DomainRateLimiter,
    ResponseTooLargeError,
    SafeHttpClient,
    SafeHttpError,
    SafeHttpTimeoutError,
    SSRFBlockedError,
    TooManyRedirectsError,
    UnsupportedEncodingError,
    UnsupportedMediaTypeError,
)

logger = logging.getLogger(__name__)

DEFAULT_AUDIO_MAX_ATTEMPTS = 3


def _existing_file_size(path: Path) -> int | None:
    try:
        if path.is_file():
            return path.stat().st_size
    except OSError:
        return None
    return None


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("Ignoring unlink failure for superseded cache file %s", path)


@dataclass(frozen=True, slots=True)
class FetchAudioOutcome:
    status: str  # "ok" | "cache_hit" | "skipped" | "failed" | "retrying" | "lease_lost"
    audio_bytes: int = 0
    error: str | None = None


def _merge_entry_ids(existing: Any, incoming: Sequence[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    if isinstance(existing, list):
        for eid in existing:
            s = str(eid).strip()
            if s and s not in seen:
                seen.add(s)
                merged.append(s)
    for eid in incoming:
        s = str(eid).strip()
        if s and s not in seen:
            seen.add(s)
            merged.append(s)
    return merged


async def _has_current_transcript(session: AsyncSession, item_id: uuid.UUID) -> bool:
    row = (
        await session.execute(
            sa.select(ItemTranscript.id).where(
                ItemTranscript.item_id == item_id,
                ItemTranscript.is_current.is_(True),
            )
        )
    ).scalar_one_or_none()
    return row is not None


async def enqueue_or_merge_audio_job(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    feed_id: uuid.UUID | None = None,
    priority: int = 10,
    force_refetch: bool = False,
    force_transcribe: bool = False,
    chain_entry_ids: Sequence[str] = (),
    ground_all_entries: bool = True,
    refetch_attempts: int = 0,
    run_id: uuid.UUID | None = None,
) -> tuple[int | None, str]:
    """Enqueue/merge audio job without duplicate work across fetch & transcribe (C4, ID-13).

    Returns `(job_id, effective_stage)` where `effective_stage` is `"transcribing"` if a
    `transcribe_audio` job is already active and reused, or `"queued"` otherwise.
    """
    dedupe_key = f"item:{item_id}"
    clean_entries = _merge_entry_ids([], chain_entry_ids)

    # 1. Check if transcribe_audio is already queued or running for this item
    active_tr = (
        await session.execute(
            sa.select(Job)
            .where(
                Job.job_type == "transcribe_audio",
                Job.dedupe_key == dedupe_key,
                Job.status.in_(("queued", "running")),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    if active_tr is not None:
        cur_payload = dict(active_tr.payload or {})
        merged_entries = _merge_entry_ids(cur_payload.get("chain_entry_ids"), clean_entries)
        cur_payload["chain_entry_ids"] = merged_entries
        cur_payload["ground_all_entries"] = bool(
            cur_payload.get("ground_all_entries", False) or ground_all_entries
        )
        cur_payload["force_transcribe"] = bool(
            cur_payload.get("force_transcribe", False) or force_transcribe
        )
        if active_tr.status == "queued":
            active_tr.payload = cur_payload
            active_tr.priority = min(active_tr.priority, priority)
            await session.flush()
            return active_tr.id, "queued"
        # active_tr.status == "running"
        if force_transcribe:
            active_tr.payload = cur_payload
            await session.flush()
            enq_id, run_ref_id = await enqueue_or_mark_rerun(
                session,
                job_type="transcribe_audio",
                dedupe_key=dedupe_key,
                payload=cur_payload,
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
                priority=priority,
                max_attempts=DEFAULT_AUDIO_MAX_ATTEMPTS,
                bump_existing=True,
            )
            return enq_id or run_ref_id, "transcribing"
        active_tr.payload = cur_payload
        await session.flush()
        return active_tr.id, "transcribing"

    # 2. Check for an active fetch_audio job and merge payload atomically
    active_fetch = (
        await session.execute(
            sa.select(Job)
            .where(
                Job.job_type == "fetch_audio",
                Job.dedupe_key == dedupe_key,
                Job.status.in_(("queued", "running")),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    new_payload: dict[str, Any] = {
        "force_refetch": bool(force_refetch),
        "force_transcribe": bool(force_transcribe),
        "chain_entry_ids": clean_entries,
        "ground_all_entries": bool(ground_all_entries),
        "refetch_attempts": int(refetch_attempts),
    }

    if active_fetch is not None:
        cur_payload = dict(active_fetch.payload or {})
        merged_payload = {
            **cur_payload,
            "force_refetch": bool(cur_payload.get("force_refetch", False) or force_refetch),
            "force_transcribe": bool(
                cur_payload.get("force_transcribe", False) or force_transcribe
            ),
            "chain_entry_ids": _merge_entry_ids(cur_payload.get("chain_entry_ids"), clean_entries),
            "ground_all_entries": bool(
                cur_payload.get("ground_all_entries", False) or ground_all_entries
            ),
            "refetch_attempts": max(int(cur_payload.get("refetch_attempts", 0)), refetch_attempts),
        }
        active_fetch.payload = merged_payload
        if active_fetch.status == "queued":
            active_fetch.priority = min(active_fetch.priority, priority)
            await session.flush()
            return active_fetch.id, "queued"
        await session.flush()
        if force_refetch:
            enq_id, run_ref_id = await enqueue_or_mark_rerun(
                session,
                job_type="fetch_audio",
                dedupe_key=dedupe_key,
                payload=merged_payload,
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
                priority=priority,
                max_attempts=DEFAULT_AUDIO_MAX_ATTEMPTS,
                bump_existing=True,
            )
            return enq_id or run_ref_id, "queued"
        return active_fetch.id, "queued"

    # 3. Insert fresh fetch_audio job
    job_id = await enqueue_job(
        session,
        job_type="fetch_audio",
        dedupe_key=dedupe_key,
        payload=new_payload,
        feed_id=feed_id,
        item_id=item_id,
        run_id=run_id,
        priority=priority,
        max_attempts=DEFAULT_AUDIO_MAX_ATTEMPTS,
        bump_existing=True,
    )
    return job_id, "queued"


async def _transition_item_audio_terminal(
    session: AsyncSession,
    *,
    item: Item,
    now: datetime,
    error_reason: str | None,
    preserve_ready_if_transcript: bool = True,
) -> list[SyncEvent]:
    """Transition item.transcript_status cleanly on non-success terminal exit (§5.6, ID-03)."""
    has_tr = (
        await _has_current_transcript(session, item.id) if preserve_ready_if_transcript else False
    )
    new_status = "ready" if has_tr else "failed"
    new_err = None if (has_tr and error_reason is None) else sanitize_transcript_error(error_reason)
    if item.transcript_status != new_status or item.transcript_error != new_err:
        item.transcript_status = new_status
        item.transcript_error = new_err
        item.updated_at = now
        return [SyncEvent("item", item.id, "upsert")]
    return []


async def handle_reaped_audio_dead_letter(
    session_factory: async_sessionmaker[AsyncSession],
    item_id: uuid.UUID,
    job_type: str,
    error: str,
) -> None:
    """Reaper hook so dead-lettered audio jobs never leave transcript_status stuck (§5.6, C12)."""
    async with session_factory() as session:
        item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if item is None:
            await session.commit()
            return
        now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        reason = sanitize_transcript_error(
            f"Worker lease expired after max attempts ({job_type}): {error}"
        )
        # Always mark 'failed' on dead-letter while preserving any existing item_transcripts row
        events: list[SyncEvent] = []
        if item.transcript_status != "failed" or item.transcript_error != reason:
            item.transcript_status = "failed"
            item.transcript_error = reason
            item.updated_at = now
            events.append(SyncEvent("item", item.id, "upsert"))
        if job_type == "fetch_audio":
            asset = (
                await session.execute(
                    sa.select(AudioAsset).where(AudioAsset.item_id == item_id).with_for_update()
                )
            ).scalar_one_or_none()
            if asset is not None and asset.cache_status == "downloading":
                asset.cache_status = "failed"
                asset.error_message = (reason or "")[:500]
                asset.updated_at = now
        if events:
            await sync_log.record(session, events)
        await session.commit()


async def handle_fetch_audio_unexpected_error(
    session_factory: async_sessionmaker[AsyncSession],
    item_id: uuid.UUID,
    error: str,
    *,
    dead_lettered: bool,
) -> None:
    """Runner generic-exception hook keeping ID-03 invariant on unexpected fetch_audio errors."""
    async with session_factory() as session:
        item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if item is None:
            await session.commit()
            return
        now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        reason = sanitize_transcript_error(error) or "Audio fetch failed"
        if dead_lettered:
            has_current_tr = (
                await session.execute(
                    sa.select(ItemTranscript.id).where(
                        ItemTranscript.item_id == item.id,
                        ItemTranscript.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none() is not None
            next_status = "ready" if has_current_tr else "failed"
        else:
            next_status = "queued"
        events: list[SyncEvent] = []
        if item.transcript_status != next_status or item.transcript_error != reason:
            item.transcript_status = next_status
            item.transcript_error = reason
            item.updated_at = now
            events.append(SyncEvent("item", item.id, "upsert"))
        asset = (
            await session.execute(
                sa.select(AudioAsset).where(AudioAsset.item_id == item_id).with_for_update()
            )
        ).scalar_one_or_none()
        if asset is not None and asset.cache_status == "downloading":
            asset.cache_status = "failed" if dead_lettered else "absent"
            asset.error_message = reason[:500]
            asset.updated_at = now
        if events:
            await sync_log.record(session, events)
        await session.commit()


async def run_fetch_audio(
    session_factory: async_sessionmaker[AsyncSession],
    http_client: SafeHttpClient,
    rate_limiter: DomainRateLimiter,
    job: Job,
    *,
    worker_id: str,
    claimed_attempt: int,
    env_settings: Settings | None = None,
    run_id: uuid.UUID | None = None,
    disk_usage_fn: Callable[[str | Path], Any] = shutil.disk_usage,
) -> FetchAudioOutcome:
    """Execute one `fetch_audio` job without holding DB locks across network I/O (C1, §5.3)."""
    cfg = env_settings or get_settings()
    started = time.monotonic()
    queue_wait_ms = compute_queue_wait_ms(job)
    payload = dict(job.payload or {})
    force_refetch = bool(payload.get("force_refetch", False))
    chain_entry_ids = _merge_entry_ids([], payload.get("chain_entry_ids") or [])
    ground_all_entries = bool(payload.get("ground_all_entries", True))
    refetch_attempts = int(payload.get("refetch_attempts", 0))

    if job.item_id is None:
        async with session_factory() as session:
            await complete_job(
                session,
                job_id=job.id,
                job_type="fetch_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
            )
            await session.commit()
        return FetchAudioOutcome(status="skipped", error="Missing item_id")

    item_id = job.item_id
    cache_dir = ensure_audio_cache_dirs(cfg.audio_cache_dir)

    # --- Step 1: Short read tx + validation + cache-hit fast path ---
    async with session_factory() as session:
        item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if item is None:
            await complete_job(
                session,
                job_id=job.id,
                job_type="fetch_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
                item_id=item_id,
                run_id=run_id,
            )
            await session.commit()
            return FetchAudioOutcome(status="skipped", error="Item deleted")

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
            events = await _transition_item_audio_terminal(
                session,
                item=item,
                now=now,
                error_reason=skip_reason,
                preserve_ready_if_transcript=True,
            )
            completed = await complete_job(
                session,
                job_id=job.id,
                job_type="fetch_audio",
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
                return FetchAudioOutcome(status="lease_lost")
            if events:
                await sync_log.record(session, events)
            await session.commit()
            return FetchAudioOutcome(status="skipped", error=skip_reason)

        assert item.enclosure_url is not None
        enclosure_url = item.enclosure_url
        feed_id = item.feed_id
        max_file_mb = resolve_effective_level2_int(app_settings, cfg, "audio_max_file_mb")
        max_bytes = max_file_mb * 1024 * 1024
        stall_timeout = float(
            app_settings.audio_download_stall_seconds if app_settings is not None else 30
        )
        wall_timeout = float(
            app_settings.audio_download_wall_seconds if app_settings is not None else 600
        )
        floor_gb = resolve_effective_level2_int(app_settings, cfg, "audio_free_space_floor_gb")
        floor_bytes = floor_gb * (1024**3)
        prefixes = (
            list(app_settings.audio_analytics_prefixes or []) if app_settings is not None else []
        )
        fetch_url = strip_analytics_prefixes(enclosure_url, prefixes)

        # Cache-hit fast path
        if (
            not force_refetch
            and asset is not None
            and asset.cache_status == "present"
            and asset.storage_path
            and asset.enclosure_url == enclosure_url
        ):
            disk_path = cache_dir / asset.storage_path
            disk_size = await asyncio.to_thread(_existing_file_size, disk_path)
            if disk_size is not None and (asset.bytes is None or disk_size == asset.bytes):
                asset.last_accessed_at = now
                asset.updated_at = now
                events = []
                if item.transcript_status != "queued" or item.transcript_error is not None:
                    item.transcript_status = "queued"
                    item.transcript_error = None
                    item.updated_at = now
                    events.append(SyncEvent("item", item.id, "upsert"))
                await enqueue_job(
                    session,
                    job_type="transcribe_audio",
                    dedupe_key=f"item:{item.id}",
                    payload={
                        "chain_entry_ids": chain_entry_ids,
                        "ground_all_entries": ground_all_entries,
                        "refetch_attempts": refetch_attempts,
                    },
                    feed_id=feed_id,
                    item_id=item.id,
                    run_id=run_id,
                    priority=10,
                    max_attempts=DEFAULT_AUDIO_MAX_ATTEMPTS,
                    bump_existing=True,
                )
                cached_bytes = int(asset.bytes or disk_size)
                completed = await complete_job(
                    session,
                    job_id=job.id,
                    job_type="fetch_audio",
                    worker_id=worker_id,
                    claimed_attempt=claimed_attempt,
                    queue_wait_ms=queue_wait_ms,
                    duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                    metric_status="ok",
                    metric_outcome="cache_hit",
                    feed_id=feed_id,
                    item_id=item.id,
                    run_id=run_id,
                    audio_bytes=cached_bytes,
                )
                if not completed:
                    await session.rollback()
                    return FetchAudioOutcome(status="lease_lost")
                if events:
                    await sync_log.record(session, events)
                await session.commit()
                return FetchAudioOutcome(status="cache_hit", audio_bytes=cached_bytes)

        # --- Step 2 (combined into Step 1 lock): mark downloading & upsert audio_assets ---
        stale_storage_path = asset.storage_path if asset is not None else None
        item.transcript_status = "downloading"
        item.transcript_error = None
        item.updated_at = now
        upsert_stmt = (
            postgresql.insert(AudioAsset)
            .values(
                id=uuid.uuid4(),
                item_id=item.id,
                enclosure_url=enclosure_url,
                fetch_url=fetch_url,
                cache_status="downloading",
                storage_path=None,
                bytes=None,
                sha256=None,
                error_message=None,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[AudioAsset.item_id],
                set_={
                    "enclosure_url": enclosure_url,
                    "fetch_url": fetch_url,
                    "cache_status": "downloading",
                    "storage_path": None,
                    "bytes": None,
                    "sha256": None,
                    "error_message": None,
                    "updated_at": now,
                },
            )
        )
        await session.execute(upsert_stmt)
        await sync_log.record(session, [SyncEvent("item", item.id, "upsert")])
        await session.commit()

    # II-04: Unlink any superseded prior cache file now that DB no longer references it
    if (
        stale_storage_path
        and "/" not in stale_storage_path
        and "\\" not in stale_storage_path
        and ".." not in stale_storage_path
    ):
        await asyncio.to_thread(_unlink_quiet, cache_dir / stale_storage_path)

    # --- Step 3: Free-space check + streaming download (ZERO DB tx open, C1) ---
    tmp_path = cache_dir / ".tmp" / f"{uuid.uuid4()}.part"
    final_path: Path | None = None
    permanent_err: str | None = None
    transient_err: str | None = None
    http_status: int | None = None
    fetch_res = None

    try:
        async with session_factory() as space_session:
            app_s = await space_session.get(AppSettings, 1)
            await ensure_free_space_for_download(
                space_session,
                env_settings=cfg,
                app_settings=app_s,
                expected_bytes=0,
                cache_dir=cache_dir,
                disk_usage_fn=disk_usage_fn,
            )

        async def _header_space_check(expected_bytes: int) -> None:
            # II-09: Re-check free-space floor with known Content-Length before writing bytes
            async with session_factory() as hdr_space_session:
                hdr_app_s = await hdr_space_session.get(AppSettings, 1)
                await ensure_free_space_for_download(
                    hdr_space_session,
                    env_settings=cfg,
                    app_settings=hdr_app_s,
                    expected_bytes=expected_bytes,
                    cache_dir=cache_dir,
                    disk_usage_fn=disk_usage_fn,
                )

        def _mid_stream_space_check() -> None:
            check_free_space_floor(
                cache_dir,
                floor_bytes=floor_bytes,
                required_bytes=0,
                disk_usage_fn=disk_usage_fn,
            )

        target_host = urlsplit(fetch_url).hostname
        async with await rate_limiter.acquire_slot(target_host):
            fetch_res = await http_client.fetch_to_file(
                fetch_url,
                tmp_path,
                max_bytes=max_bytes,
                total_timeout=wall_timeout,
                stall_timeout=stall_timeout,
                allowed_media_types=AUDIO_ALLOWED_MEDIA_TYPES,
                sniff_audio_magic=True,
                free_space_check_fn=_mid_stream_space_check,
                on_content_length=_header_space_check,
            )
        http_status = fetch_res.status_code
        if not (200 <= fetch_res.status_code < 300):
            if fetch_res.status_code in (401, 403, 404, 410):
                permanent_err = f"Audio host returned HTTP {fetch_res.status_code}"
            else:
                transient_err = f"Audio host returned HTTP {fetch_res.status_code}"
        else:
            ext = CONTAINER_TO_EXT[fetch_res.sniffed_container]
            final_filename = f"{item_id}.{ext}"
            final_path = cache_dir / final_filename
            os.replace(tmp_path, final_path)
    except (
        SSRFBlockedError,
        UnsupportedMediaTypeError,
        ResponseTooLargeError,
        UnsupportedEncodingError,
        TooManyRedirectsError,
        AudioDiskSpaceError,
    ) as exc:
        permanent_err = str(exc)
    except (SafeHttpTimeoutError, SafeHttpError) as exc:
        transient_err = str(exc)
    except Exception as exc:
        transient_err = f"{type(exc).__name__}: {exc}"
    finally:
        tmp_path.unlink(missing_ok=True)

    # --- Error handling (permanent vs transient retry) ---
    if permanent_err is not None or transient_err is not None:
        is_permanent = permanent_err is not None
        err_text = permanent_err or transient_err or "Audio download failed"
        clean_err = sanitize_transcript_error(err_text) or "Audio download failed"
        if final_path is not None:
            final_path.unlink(missing_ok=True)

        async with session_factory() as session:
            now = (await session.execute(sa.select(sa.func.now()))).scalar_one()
            item_row = (
                await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
            ).scalar_one_or_none()
            asset_row = (
                await session.execute(
                    sa.select(AudioAsset).where(AudioAsset.item_id == item_id).with_for_update()
                )
            ).scalar_one_or_none()
            will_dead_letter = is_permanent or claimed_attempt >= job.max_attempts
            events = []
            if item_row is not None:
                if will_dead_letter:
                    item_row.transcript_status = "failed"
                    item_row.transcript_error = clean_err
                else:
                    item_row.transcript_status = "queued"
                    item_row.transcript_error = clean_err
                item_row.updated_at = now
                events.append(SyncEvent("item", item_row.id, "upsert"))
            if asset_row is not None:
                asset_row.cache_status = "failed" if will_dead_letter else "absent"
                asset_row.error_message = err_text[:500]
                asset_row.updated_at = now
            fenced, _dl = await fail_job(
                session,
                job_id=job.id,
                job_type="fetch_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                max_attempts=job.max_attempts,
                error=err_text[:500],
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                permanent=is_permanent,
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
            )
            if not fenced:
                await session.rollback()
                return FetchAudioOutcome(status="lease_lost")
            if events:
                await sync_log.record(session, events)
            await session.commit()
        return FetchAudioOutcome(
            status="failed" if will_dead_letter else "retrying",
            error=clean_err,
        )

    assert fetch_res is not None and final_path is not None

    # --- Step 4: Short commit tx (stale-read re-check, C1/C10/ID-13) ---
    discard_file = False
    async with session_factory() as session:
        now = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        item_row = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        asset_row = (
            await session.execute(
                sa.select(AudioAsset).where(AudioAsset.item_id == item_id).with_for_update()
            )
        ).scalar_one_or_none()

        if item_row is None:
            discard_file = True
            await complete_job(
                session,
                job_id=job.id,
                job_type="fetch_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
            )
            await session.commit()
        elif not item_row.enclosure_url:
            discard_file = True
            events = await _transition_item_audio_terminal(
                session,
                item=item_row,
                now=now,
                error_reason="Audio enclosure removed",
                preserve_ready_if_transcript=True,
            )
            if asset_row is not None:
                asset_row.cache_status = "evicted"
                asset_row.storage_path = None
                asset_row.evicted_at = now
                asset_row.updated_at = now
            completed = await complete_job(
                session,
                job_id=job.id,
                job_type="fetch_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
            )
            if not completed:
                await session.rollback()
                final_path.unlink(missing_ok=True)
                return FetchAudioOutcome(status="lease_lost")
            if events:
                await sync_log.record(session, events)
            await session.commit()
        elif item_row.enclosure_url != enclosure_url:
            discard_file = True
            item_row.transcript_status = "queued"
            item_row.transcript_error = None
            item_row.updated_at = now
            if asset_row is not None:
                asset_row.cache_status = "absent"
                asset_row.storage_path = None
                asset_row.updated_at = now
            completed = await complete_job(
                session,
                job_id=job.id,
                job_type="fetch_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="skipped",
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
            )
            if not completed:
                await session.rollback()
                final_path.unlink(missing_ok=True)
                return FetchAudioOutcome(status="lease_lost")
            await enqueue_job(
                session,
                job_type="fetch_audio",
                dedupe_key=f"item:{item_id}",
                payload={
                    "force_refetch": True,
                    "chain_entry_ids": chain_entry_ids,
                    "ground_all_entries": ground_all_entries,
                    "refetch_attempts": refetch_attempts,
                },
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
                priority=10,
                max_attempts=DEFAULT_AUDIO_MAX_ATTEMPTS,
                bump_existing=True,
            )
            await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
            await session.commit()
        else:
            if asset_row is not None:
                asset_row.cache_status = "present"
                asset_row.storage_path = final_path.name
                asset_row.final_url = fetch_res.final_url[:2048]
                asset_row.bytes = fetch_res.bytes_written
                asset_row.sha256 = fetch_res.sha256
                asset_row.container = fetch_res.sniffed_container
                asset_row.content_type = (fetch_res.content_type or "")[:128] or None
                asset_row.downloaded_at = now
                asset_row.last_accessed_at = now
                asset_row.evicted_at = None
                asset_row.error_message = None
                asset_row.updated_at = now

            # Set transcript_status = 'queued' (transitioning from 'downloading', ID-13)
            item_row.transcript_status = "queued"
            item_row.transcript_error = None
            item_row.updated_at = now

            await enqueue_job(
                session,
                job_type="transcribe_audio",
                dedupe_key=f"item:{item_id}",
                payload={
                    "chain_entry_ids": chain_entry_ids,
                    "ground_all_entries": ground_all_entries,
                    "refetch_attempts": refetch_attempts,
                },
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
                priority=10,
                max_attempts=DEFAULT_AUDIO_MAX_ATTEMPTS,
                bump_existing=True,
            )
            completed = await complete_job(
                session,
                job_id=job.id,
                job_type="fetch_audio",
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=max(1, int((time.monotonic() - started) * 1000)),
                metric_status="ok",
                metric_outcome="fetched",
                http_status=http_status,
                feed_id=feed_id,
                item_id=item_id,
                run_id=run_id,
                audio_bytes=fetch_res.bytes_written,
            )
            if not completed:
                await session.rollback()
                final_path.unlink(missing_ok=True)
                return FetchAudioOutcome(status="lease_lost")
            await sync_log.record(session, [SyncEvent("item", item_id, "upsert")])
            await session.commit()

    if discard_file:
        final_path.unlink(missing_ok=True)
        return FetchAudioOutcome(status="skipped")

    # Post-commit cache cap sweep (non-blocking best-effort)
    try:
        async with session_factory() as evict_session:
            await evict_audio_cache(evict_session, env_settings=cfg, cache_dir=cache_dir)
    except Exception:
        logger.warning("Post-download audio cache eviction sweep failed", exc_info=True)

    return FetchAudioOutcome(status="ok", audio_bytes=fetch_res.bytes_written)
