"""Rebuildable audio_cache volume manager, disk floor & LRU eviction (FR-AUD-04, ID-07, ID-08).

Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import logging
import re
import shutil
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.config import Settings
from smartrss.db.models import AppSettings, AudioAsset, Feed, Item, Job
from smartrss.domain.audio_config import (
    resolve_effective_feed_audio_policy,
    resolve_effective_level2_int,
)

logger = logging.getLogger(__name__)

ORPHAN_TEMP_MAX_AGE_SECONDS = 7_200  # 2 hours (ID-14)
ACTIVE_AUDIO_JOB_TYPES: tuple[str, ...] = ("fetch_audio", "transcribe_audio")
ACTIVE_JOB_STATUSES: tuple[str, ...] = ("queued", "running")
_ROOT_AUDIO_FILE_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.(mp3|m4a|ogg)$"
)


class AudioDiskSpaceError(RuntimeError):
    """Raised when audio_cache volume free space would violate audio_free_space_floor_gb."""


@dataclass(frozen=True, slots=True)
class AudioCacheStats:
    path: str
    used_bytes: int
    cap_bytes: int
    file_count: int
    starred_bytes: int
    starred_count: int
    free_bytes: int
    floor_bytes: int
    below_floor: bool
    starred_exceeds_cap: bool


@dataclass(frozen=True, slots=True)
class EvictionSummary:
    orphans_removed: int = 0
    missing_reconciled: int = 0
    expired_evicted: int = 0
    retention_evicted: int = 0
    lru_evicted: int = 0
    bytes_reclaimed: int = 0
    starred_bytes: int = 0
    starred_exceeds_cap: bool = False


def ensure_audio_cache_dirs(cache_dir: str | Path) -> Path:
    """Create cache root, .tmp, and .work directories with mode 0700 if absent."""
    root = Path(cache_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".tmp").mkdir(parents=True, exist_ok=True)
    (root / ".work").mkdir(parents=True, exist_ok=True)
    return root


def _disk_free_bytes(
    cache_dir: str | Path,
    disk_usage_fn: Callable[[str | Path], Any] = shutil.disk_usage,
) -> int:
    root = Path(cache_dir)
    probe_path = root if root.exists() else root.parent
    usage = disk_usage_fn(probe_path)
    return int(usage.free)


def check_free_space_floor(
    cache_dir: str | Path,
    *,
    floor_bytes: int,
    required_bytes: int = 0,
    disk_usage_fn: Callable[[str | Path], Any] = shutil.disk_usage,
) -> int:
    """Verify `free - required_bytes >= floor_bytes`, raising AudioDiskSpaceError if violated."""
    free_b = _disk_free_bytes(cache_dir, disk_usage_fn=disk_usage_fn)
    if free_b - max(0, int(required_bytes)) < max(0, int(floor_bytes)):
        free_gb = free_b / float(1024**3)
        floor_gb = floor_bytes / float(1024**3)
        req_mb = required_bytes / float(1024**2)
        raise AudioDiskSpaceError(
            f"Audio cache free space ({free_gb:.2f} GiB) minus required ({req_mb:.1f} MiB) "
            f"would fall below floor ({floor_gb:.2f} GiB)"
        )
    return free_b


def cleanup_orphan_temp_files(
    cache_dir: str | Path,
    *,
    max_age_seconds: int = ORPHAN_TEMP_MAX_AGE_SECONDS,
    now_epoch: float | None = None,
    dry_run: bool = False,
) -> tuple[int, int]:
    """Unlink stale files in .tmp/ and .work/ older than max_age_seconds."""
    root = Path(cache_dir)
    cutoff = (time.time() if now_epoch is None else now_epoch) - max_age_seconds
    removed = 0
    reclaimed = 0
    for sub in (".tmp", ".work"):
        subdir = root / sub
        if not subdir.is_dir():
            continue
        for entry in subdir.iterdir():
            try:
                if not entry.is_file() or entry.is_symlink():
                    continue
                st = entry.stat()
                if st.st_mtime < cutoff:
                    reclaimed += int(st.st_size)
                    removed += 1
                    if not dry_run:
                        entry.unlink(missing_ok=True)
            except OSError:
                continue
    return removed, reclaimed


def cleanup_orphan_root_audio_files(
    cache_dir: str | Path,
    *,
    referenced_names: set[str],
    max_age_seconds: int = ORPHAN_TEMP_MAX_AGE_SECONDS,
    now_epoch: float | None = None,
    dry_run: bool = False,
) -> tuple[int, int]:
    """Unlink root-level <uuid>.(mp3|m4a|ogg) files unreferenced by present/downloading rows."""
    root = Path(cache_dir)
    if not root.is_dir():
        return 0, 0
    cutoff = (time.time() if now_epoch is None else now_epoch) - max_age_seconds
    removed = 0
    reclaimed = 0
    for entry in root.iterdir():
        try:
            if not entry.is_file() or entry.is_symlink():
                continue
            if not _ROOT_AUDIO_FILE_RE.match(entry.name):
                continue
            if entry.name in referenced_names:
                continue
            st = entry.stat()
            if st.st_mtime < cutoff:
                reclaimed += int(st.st_size)
                removed += 1
                if not dry_run:
                    entry.unlink(missing_ok=True)
        except OSError:
            continue
    return removed, reclaimed


async def _load_active_audio_job_item_ids(session: AsyncSession) -> set[uuid.UUID]:
    rows = (
        (
            await session.execute(
                sa.select(Job.item_id)
                .where(
                    Job.job_type.in_(ACTIVE_AUDIO_JOB_TYPES),
                    Job.status.in_(ACTIVE_JOB_STATUSES),
                    Job.item_id.is_not(None),
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    return {iid for iid in rows if iid is not None}


def _safe_cache_file_path(cache_dir: Path, storage_path: str | None) -> Path | None:
    if not storage_path or "/" in storage_path or "\\" in storage_path or ".." in storage_path:
        return None
    return cache_dir / storage_path


async def evict_audio_cache_for_items(
    session: AsyncSession,
    *,
    item_ids: Sequence[uuid.UUID],
    cache_dir: str | Path,
    skip_starred: bool = True,
    skip_active_jobs: bool = True,
    dry_run: bool = False,
) -> tuple[int, int]:
    """Evict cached audio files for specific item_ids (DB commit first, then disk unlink, §5.2)."""
    if not item_ids:
        return 0, 0
    root = Path(cache_dir)
    now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

    rows = (
        await session.execute(
            sa.select(AudioAsset, Item.is_starred)
            .join(Item, Item.id == AudioAsset.item_id)
            .where(
                AudioAsset.item_id == sa.any_(sa.cast(list(item_ids), sa.ARRAY(sa.UUID()))),
                AudioAsset.cache_status == "present",
            )
            .order_by(AudioAsset.item_id.asc())
            .with_for_update(of=Item)
        )
    ).all()
    # II-10: Check active jobs AFTER acquiring Item FOR UPDATE locks
    active_ids = await _load_active_audio_job_item_ids(session) if skip_active_jobs else set()

    files_to_unlink: list[Path] = []
    evicted = 0
    reclaimed = 0
    for asset, is_starred in rows:
        if skip_starred and is_starred:
            continue
        if skip_active_jobs and asset.item_id in active_ids:
            continue
        file_bytes = int(asset.bytes or 0)
        fpath = _safe_cache_file_path(root, asset.storage_path)
        evicted += 1
        reclaimed += file_bytes
        if not dry_run:
            asset.cache_status = "evicted"
            asset.storage_path = None
            asset.evicted_at = now
            asset.updated_at = now
            if fpath is not None:
                files_to_unlink.append(fpath)

    if not dry_run and evicted > 0:
        await session.commit()
        for fpath in files_to_unlink:
            try:
                fpath.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to unlink evicted audio file %s", fpath, exc_info=True)
    return evicted, reclaimed


async def evict_audio_cache(
    session: AsyncSession,
    *,
    env_settings: Settings,
    cache_dir: str | Path | None = None,
    dry_run: bool = False,
    now_epoch: float | None = None,
) -> EvictionSummary:
    """Execute all 6 audio cache eviction & reconciliation rules (§5.2, FR-AUD-04, ID-08)."""
    root = Path(cache_dir or env_settings.audio_cache_dir)
    if not dry_run:
        ensure_audio_cache_dirs(root)

    # Rule 1: Orphan .tmp/.work cleanup
    orphans_removed, orphan_bytes = cleanup_orphan_temp_files(
        root, now_epoch=now_epoch, dry_run=dry_run
    )

    now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    app_settings = await session.get(AppSettings, 1)
    cap_gb = resolve_effective_level2_int(app_settings, env_settings, "audio_cache_max_gb")
    cap_bytes = cap_gb * (1024**3)
    active_ids = await _load_active_audio_job_item_ids(session)

    # Load all present assets joined with item & feed metadata (ordered for deterministic LRU)
    rows = (
        await session.execute(
            sa.select(AudioAsset, Item.state, Item.is_starred, Feed.audio_policy)
            .join(Item, Item.id == AudioAsset.item_id)
            .join(Feed, Feed.id == Item.feed_id)
            .where(AudioAsset.cache_status == "present")
            .order_by(
                sa.func.coalesce(AudioAsset.last_accessed_at, AudioAsset.downloaded_at).asc(),
                AudioAsset.id.asc(),
            )
        )
    ).all()

    missing_reconciled = 0
    expired_evicted = 0
    retention_evicted = 0
    lru_evicted = 0
    bytes_reclaimed = orphan_bytes

    evict_reasons: dict[uuid.UUID, str] = {}
    remaining_rows: list[tuple[AudioAsset, str, bool, dict[str, Any] | None]] = []

    for row in rows:
        asset: AudioAsset = row[0]
        item_state = str(row[1])
        is_starred = bool(row[2])
        feed_policy: dict[str, Any] | None = row[3] if isinstance(row[3], dict) else None
        fpath = _safe_cache_file_path(root, asset.storage_path)
        # Rule 2: Missing-file reconciliation (e.g. post-restore on empty audio_cache)
        if fpath is None or not fpath.is_file():
            evict_reasons[asset.item_id] = "missing"
            missing_reconciled += 1
            continue

        # Rule 6: Starred immunity (never evicted by Rules 3-5)
        if is_starred:
            remaining_rows.append((asset, item_state, is_starred, feed_policy))
            continue

        # Active-job exemption (Rules 3-5, ID-08)
        if asset.item_id in active_ids:
            remaining_rows.append((asset, item_state, is_starred, feed_policy))
            continue

        # Rule 3: Immediate expired-item eviction
        if item_state == "expired":
            evict_reasons[asset.item_id] = "expired"
            expired_evicted += 1
            bytes_reclaimed += int(asset.bytes or 0)
            continue

        # Rule 4: Time-based retention (per-feed override or global default, capped by ceiling)
        eff_policy = resolve_effective_feed_audio_policy(feed_policy, app_settings, env_settings)
        eff_days = eff_policy.keep_audio_days
        anchor = asset.downloaded_at or asset.created_at
        if eff_days == 0 or (anchor is not None and anchor < now - timedelta(days=eff_days)):
            evict_reasons[asset.item_id] = "retention"
            retention_evicted += 1
            bytes_reclaimed += int(asset.bytes or 0)
            continue

        remaining_rows.append((asset, item_state, is_starred, feed_policy))

    # Rule 5: LRU total-cap eviction across remaining non-starred, non-active assets
    total_remaining_bytes = sum(int(r[0].bytes or 0) for r in remaining_rows)
    if total_remaining_bytes > cap_bytes:
        for asset, _state, is_starred, _policy in remaining_rows:
            if total_remaining_bytes <= cap_bytes:
                break
            if is_starred or asset.item_id in active_ids:
                continue
            evict_reasons[asset.item_id] = "lru"
            lru_evicted += 1
            sz = int(asset.bytes or 0)
            total_remaining_bytes -= sz
            bytes_reclaimed += sz

    starred_bytes = sum(int(r[0].bytes or 0) for r in remaining_rows if r[2])
    starred_exceeds_cap = starred_bytes > cap_bytes
    if starred_exceeds_cap:
        logger.warning(
            "Starred audio cache bytes (%d) exceed cap (%d); preserving starred files",
            starred_bytes,
            cap_bytes,
        )

    # Commit DB transitions first (C10: Item FOR UPDATE -> AudioAsset), then unlink disk files
    if not dry_run and evict_reasons:
        target_ids = sorted(evict_reasons.keys())
        locked_rows = (
            await session.execute(
                sa.select(AudioAsset, Item.is_starred)
                .join(Item, Item.id == AudioAsset.item_id)
                .where(
                    AudioAsset.item_id == sa.any_(sa.cast(target_ids, sa.ARRAY(sa.UUID()))),
                    AudioAsset.cache_status == "present",
                )
                .order_by(Item.id.asc())
                .with_for_update(of=Item)
            )
        ).all()
        # II-10: Re-check active jobs & starred state AFTER acquiring Item FOR UPDATE locks
        locked_active_ids = await _load_active_audio_job_item_ids(session)
        unlink_paths: list[Path] = []
        for asset, locked_is_starred in locked_rows:
            reason = evict_reasons.get(asset.item_id)
            if reason != "missing" and (locked_is_starred or asset.item_id in locked_active_ids):
                sz = int(asset.bytes or 0)
                bytes_reclaimed = max(0, bytes_reclaimed - sz)
                if reason == "expired":
                    expired_evicted = max(0, expired_evicted - 1)
                elif reason == "retention":
                    retention_evicted = max(0, retention_evicted - 1)
                elif reason == "lru":
                    lru_evicted = max(0, lru_evicted - 1)
                continue
            fpath = _safe_cache_file_path(root, asset.storage_path)
            if fpath is not None and reason != "missing":
                unlink_paths.append(fpath)
            asset.cache_status = "evicted"
            asset.storage_path = None
            asset.evicted_at = now
            asset.updated_at = now
        await session.commit()
        for fpath in unlink_paths:
            try:
                fpath.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to unlink evicted audio file %s", fpath, exc_info=True)

    # Rule 7 (II-04, §5.2): Sweep root-level orphan audio files not referenced by any active row
    referenced_rows = (
        (
            await session.execute(
                sa.select(AudioAsset.storage_path).where(
                    AudioAsset.cache_status.in_(("present", "downloading")),
                    AudioAsset.storage_path.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    referenced_names = {str(p) for p in referenced_rows if p}
    root_orphans, root_orphan_bytes = cleanup_orphan_root_audio_files(
        root,
        referenced_names=referenced_names,
        now_epoch=now_epoch,
        dry_run=dry_run,
    )
    orphans_removed += root_orphans
    bytes_reclaimed += root_orphan_bytes

    return EvictionSummary(
        orphans_removed=orphans_removed,
        missing_reconciled=missing_reconciled,
        expired_evicted=expired_evicted,
        retention_evicted=retention_evicted,
        lru_evicted=lru_evicted,
        bytes_reclaimed=bytes_reclaimed,
        starred_bytes=starred_bytes,
        starred_exceeds_cap=starred_exceeds_cap,
    )


async def ensure_free_space_for_download(
    session: AsyncSession,
    *,
    env_settings: Settings,
    app_settings: AppSettings | None,
    expected_bytes: int = 0,
    cache_dir: str | Path | None = None,
    disk_usage_fn: Callable[[str | Path], Any] = shutil.disk_usage,
) -> int:
    """Verify free space floor; evict once if needed, else raise AudioDiskSpaceError."""
    root = ensure_audio_cache_dirs(cache_dir or env_settings.audio_cache_dir)
    floor_gb = resolve_effective_level2_int(app_settings, env_settings, "audio_free_space_floor_gb")
    floor_bytes = floor_gb * (1024**3)
    try:
        return check_free_space_floor(
            root,
            floor_bytes=floor_bytes,
            required_bytes=expected_bytes,
            disk_usage_fn=disk_usage_fn,
        )
    except AudioDiskSpaceError:
        await evict_audio_cache(session, env_settings=env_settings, cache_dir=root)
        return check_free_space_floor(
            root,
            floor_bytes=floor_bytes,
            required_bytes=expected_bytes,
            disk_usage_fn=disk_usage_fn,
        )


async def ensure_free_space_for_decode(
    session: AsyncSession,
    *,
    env_settings: Settings,
    app_settings: AppSettings | None,
    expected_wav_bytes: int,
    cache_dir: str | Path | None = None,
    disk_usage_fn: Callable[[str | Path], Any] = shutil.disk_usage,
) -> int:
    """Verify free space floor before writing decoded .work/*.wav (ID-07)."""
    return await ensure_free_space_for_download(
        session,
        env_settings=env_settings,
        app_settings=app_settings,
        expected_bytes=expected_wav_bytes,
        cache_dir=cache_dir,
        disk_usage_fn=disk_usage_fn,
    )


async def get_audio_cache_stats(
    session: AsyncSession,
    *,
    env_settings: Settings,
    app_settings: AppSettings | None,
    cache_dir: str | Path | None = None,
    disk_usage_fn: Callable[[str | Path], Any] = shutil.disk_usage,
) -> AudioCacheStats:
    """Read-only cache utilization & free-space telemetry for System Health (C6)."""
    root = Path(cache_dir or env_settings.audio_cache_dir)
    cap_gb = resolve_effective_level2_int(app_settings, env_settings, "audio_cache_max_gb")
    floor_gb = resolve_effective_level2_int(app_settings, env_settings, "audio_free_space_floor_gb")
    cap_bytes = cap_gb * (1024**3)
    floor_bytes = floor_gb * (1024**3)

    row = (
        await session.execute(
            sa.select(
                sa.func.coalesce(sa.func.sum(AudioAsset.bytes), 0).label("used_bytes"),
                sa.func.count(AudioAsset.id).label("file_count"),
                sa.func.coalesce(
                    sa.func.sum(sa.case((Item.is_starred.is_(True), AudioAsset.bytes), else_=0)),
                    0,
                ).label("starred_bytes"),
                sa.func.coalesce(
                    sa.func.sum(sa.case((Item.is_starred.is_(True), 1), else_=0)),
                    0,
                ).label("starred_count"),
            )
            .select_from(AudioAsset)
            .join(Item, Item.id == AudioAsset.item_id)
            .where(AudioAsset.cache_status == "present")
        )
    ).one()

    used_bytes = int(row.used_bytes or 0)
    file_count = int(row.file_count or 0)
    starred_bytes = int(row.starred_bytes or 0)
    starred_count = int(row.starred_count or 0)

    try:
        free_bytes = _disk_free_bytes(root, disk_usage_fn=disk_usage_fn)
    except OSError:
        free_bytes = 0

    return AudioCacheStats(
        path=str(root),
        used_bytes=used_bytes,
        cap_bytes=cap_bytes,
        file_count=file_count,
        starred_bytes=starred_bytes,
        starred_count=starred_count,
        free_bytes=free_bytes,
        floor_bytes=floor_bytes,
        below_floor=free_bytes < floor_bytes,
        starred_exceeds_cap=starred_bytes > cap_bytes,
    )
