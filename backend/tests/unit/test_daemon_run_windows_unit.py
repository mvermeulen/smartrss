"""Unit tests for daemon pipeline run windows (DW-T01, DW-T02, DW-T03)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from smartrss.config import ALLOWED_RUN_WINDOW_MINUTES, Settings
from smartrss.worker.runner import (
    _counter_finalize_kwargs,
    _DaemonRunWindow,
    _RunCounters,
    compute_window_status,
    floor_to_window,
    format_window_notes,
    max_pending_finalizes,
    next_window_end,
)


def test_dw_t01_floor_and_next_window_end_all_allowed_values_midnight_and_dst() -> None:
    """DW-T01: UTC window boundaries for every allowed W, across UTC midnight and non-UTC DST."""
    for w in sorted(ALLOWED_RUN_WINDOW_MINUTES):
        # Mid-day timestamp
        ts = datetime(2026, 6, 15, 13, 47, 23, 456789, tzinfo=UTC)
        floored = floor_to_window(ts, w)
        nxt = next_window_end(ts, w)
        assert floored.tzinfo == UTC
        assert nxt.tzinfo == UTC
        assert floored <= ts < nxt
        assert nxt - floored == timedelta(minutes=w)
        assert (floored.hour * 60 + floored.minute) % w == 0
        assert floored.second == 0 and floored.microsecond == 0

        # Exact boundary timestamp must advance to the following window
        assert floor_to_window(floored, w) == floored
        assert next_window_end(floored, w) == floored + timedelta(minutes=w)

        # Across UTC midnight (23:59:59 -> 00:00:00 next day)
        before_midnight = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
        midnight_end = next_window_end(before_midnight, w)
        assert midnight_end == datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)

    # Non-UTC host timezone across US spring-forward DST (2026-03-08 America/Denver)
    denver = ZoneInfo("America/Denver")
    pre_dst = datetime(2026, 3, 8, 1, 30, 0, tzinfo=denver)  # 08:30 UTC
    post_dst = datetime(2026, 3, 8, 3, 30, 0, tzinfo=denver)  # 09:30 UTC
    assert floor_to_window(pre_dst, 60) == datetime(2026, 3, 8, 8, 0, 0, tzinfo=UTC)
    assert next_window_end(pre_dst, 60) == datetime(2026, 3, 8, 9, 0, 0, tzinfo=UTC)
    assert floor_to_window(post_dst, 60) == datetime(2026, 3, 8, 9, 0, 0, tzinfo=UTC)
    assert next_window_end(post_dst, 60) == datetime(2026, 3, 8, 10, 0, 0, tzinfo=UTC)

    # Naive timestamp rejected loudly
    with pytest.raises(ValueError, match="timezone-aware"):
        floor_to_window(datetime(2026, 12, 20, 12, 0, 0), 60)


def test_dw_t02_settings_validates_worker_run_window_minutes() -> None:
    """DW-T02: Settings accepts exact divisors of 1440 in [5, 1440] and rejects all others."""
    # Default is 60 (DW-Q1)
    default_cfg = Settings(_env_file=None)  # type: ignore[call-arg]
    assert default_cfg.worker_run_window_minutes == 60

    for valid in sorted(ALLOWED_RUN_WINDOW_MINUTES):
        cfg = Settings(_env_file=None, WORKER_RUN_WINDOW_MINUTES=valid)  # type: ignore[call-arg]
        assert cfg.worker_run_window_minutes == valid

    for invalid in (-60, 0, 1, 2, 3, 4, 7, 12, 45, 90, 100, 1441, 2880):
        with pytest.raises(ValidationError, match="WORKER_RUN_WINDOW_MINUTES"):
            Settings(_env_file=None, WORKER_RUN_WINDOW_MINUTES=invalid)  # type: ignore[call-arg]


def test_dw_t03_snapshot_and_reset_covers_all_fields_in_place_and_queues_pending() -> None:
    """DW-T03: Reflection over _RunCounters proves every field is copied, reset, and mapped."""
    t0 = datetime(2026, 12, 20, 13, 45, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 20, 14, 0, 0, tzinfo=UTC)
    window = _DaemonRunWindow(
        window_minutes=60,
        window_started_at=t0,
        window_end=t1,
    )

    counters_ref = window.counters
    stages_ref = window.stages_seen
    notes_ref = window.notes

    fields = dataclasses.fields(_RunCounters)
    assert len(fields) >= 12
    expected_values: dict[str, int] = {}
    for idx, f in enumerate(fields, start=1):
        val = idx * 10
        setattr(window.counters, f.name, val)
        expected_values[f.name] = val

    # _counter_finalize_kwargs must expose every _RunCounters field
    kwargs_before = _counter_finalize_kwargs(window.counters)
    assert set(kwargs_before.keys()) == {f.name for f in fields}
    assert kwargs_before == expected_values

    window.stages_seen.update({"poll_feed", "enrich_item", "cluster_item"})
    window.notes.add("llm_breaker_open")
    window.checkpoint_failures = 2

    snap = window.snapshot_and_reset(t1, queue_pending=True)

    # Snapshot captured every counter, stage, note, and checkpoint_failures
    for f in fields:
        assert getattr(snap.counters, f.name) == expected_values[f.name]
    assert snap.stages == ("cluster_item", "enrich_item", "poll_feed")
    assert snap.notes == frozenset({"llm_breaker_open"})
    assert snap.checkpoint_failures == 2
    assert snap.started_at == t0
    assert snap.finished_at == t1

    # Shared containers were reset IN PLACE (object identity preserved!)
    assert window.counters is counters_ref
    assert window.stages_seen is stages_ref
    assert window.notes is notes_ref
    for f in fields:
        assert getattr(window.counters, f.name) == 0
    assert window.stages_seen == set()
    assert window.notes == set()
    assert window.checkpoint_failures == 0
    assert window.run_id is None
    assert window.window_started_at == t1
    assert window.window_end == datetime(2026, 12, 20, 15, 0, 0, tzinfo=UTC)

    # DW-04 / DW-01-F1: Synchronously queued into pending_finalizes with failures=0
    assert len(window.pending_finalizes) == 1
    assert window.pending_finalizes[0].snapshot is snap
    assert window.pending_finalizes[0].failures == 0


def test_dw_helpers_notes_status_and_pending_cap() -> None:
    """Helper coverage for format_window_notes, compute_window_status, and max_pending_finalizes."""
    assert format_window_notes(set(), 0) is None
    assert format_window_notes({"worker_shutdown", "llm_breaker_open"}, 2) == (
        "checkpoint_failed=2; llm_breaker_open; worker_shutdown"
    )
    assert compute_window_status(_RunCounters(), set()) == "completed"
    assert compute_window_status(_RunCounters(jobs_failed=1), set()) == "partial"
    assert compute_window_status(_RunCounters(), {"llm_breaker_open"}) == "partial"
    assert compute_window_status(_RunCounters(), {"worker_shutdown"}) == "partial"

    assert max_pending_finalizes(60) == 24
    assert max_pending_finalizes(5) == 288
    assert max_pending_finalizes(1440) == 3

    # Verify FIFO eviction at cap carries failure count into checkpoint_failures
    t0 = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)
    window = _DaemonRunWindow(
        window_minutes=1440,
        window_started_at=t0,
        window_end=t0 + timedelta(days=1),
    )
    for day in range(1, 5):
        ts = t0 + timedelta(days=day)
        if window.pending_finalizes:
            window.pending_finalizes[0].failures = 2
        window.snapshot_and_reset(ts, queue_pending=True)
    assert len(window.pending_finalizes) == 3
    assert window.checkpoint_failures == 2
