"""Pure LLM enrichment scheduling gate: pause, daemon-only quiet hours & cron windows (§6.3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

INTERACTIVE_MAX_PRIORITY = 49
DEGRADED_CLUSTER_MAX_PRIORITY = 80


class AppSettingsScheduleLike(Protocol):
    """Minimal protocol for scheduling fields on AppSettings."""

    llm_paused: bool
    llm_quiet_hours_enabled: bool
    llm_quiet_hours_start: int
    llm_quiet_hours_end: int
    enrichment_schedule_mode: str
    enrichment_cron_expression: str
    enrichment_window_minutes: int
    enrichment_timezone: str


@dataclass(frozen=True, slots=True)
class EnrichmentGateDecision:
    """Result of evaluating whether the LLM worker slot may claim enrich_item jobs."""

    allow_any: bool
    max_priority: int | None = None
    reason: str | None = None


def validate_cron_expression(expr: str) -> str:
    """Validate a standard 5-field cron expression using pallets-eco/croniter (Q-3)."""
    cleaned = " ".join(expr.strip().split())
    parts = cleaned.split(" ")
    if len(parts) != 5:
        raise ValueError(
            f"enrichment_cron_expression must be a 5-field cron expression, got {expr!r}"
        )
    if not croniter.is_valid(cleaned):
        raise ValueError(f"Invalid cron expression: {expr!r}")
    return cleaned


def validate_timezone_name(tz_name: str) -> str:
    """Validate an IANA timezone name via stdlib zoneinfo.ZoneInfo."""
    cleaned = tz_name.strip()
    if not cleaned:
        raise ValueError("enrichment_timezone must not be empty")
    try:
        ZoneInfo(cleaned)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown IANA timezone: {tz_name!r}") from exc
    return cleaned


def is_in_quiet_hours(local_hour: int, start: int, end: int) -> bool:
    """Evaluate local hour against [start, end), supporting overnight wrap-around."""
    if start == end:
        return False
    if start < end:
        return start <= local_hour < end
    return local_hour >= start or local_hour < end


def is_in_cron_window(expr: str, window_minutes: int, local_now: datetime) -> bool:
    """Return True iff local_now falls within [prev_fire, prev_fire + window_minutes)."""
    if croniter.match(expr, local_now):
        return True
    prev_fire: datetime = croniter(expr, local_now).get_prev(datetime)
    elapsed = local_now - prev_fire
    return timedelta(0) <= elapsed < timedelta(minutes=window_minutes)


def evaluate_enrichment_gate(
    settings_row: AppSettingsScheduleLike,
    *,
    now_utc: datetime,
    is_run_once: bool,
    llm_configured: bool,
    prompts_seeded: bool = True,
) -> EnrichmentGateDecision:
    """Pure, deterministic scheduling gate for claiming enrich_item jobs (§6.3, Q-6, W-20)."""
    if not llm_configured:
        return EnrichmentGateDecision(allow_any=False, reason="llm_unconfigured")

    if not prompts_seeded:
        return EnrichmentGateDecision(allow_any=False, reason="prompts_not_seeded")

    if settings_row.llm_paused:
        return EnrichmentGateDecision(allow_any=False, reason="llm_paused")

    # Owner decision Q-6: quiet hours and cron windows are daemon-only; run-once bypasses both
    if is_run_once:
        return EnrichmentGateDecision(allow_any=True, max_priority=None, reason=None)

    try:
        tz = ZoneInfo(settings_row.enrichment_timezone)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")
    local_now = now_utc.astimezone(tz)

    if settings_row.llm_quiet_hours_enabled and is_in_quiet_hours(
        local_now.hour,
        settings_row.llm_quiet_hours_start,
        settings_row.llm_quiet_hours_end,
    ):
        return EnrichmentGateDecision(
            allow_any=True,
            max_priority=INTERACTIVE_MAX_PRIORITY,
            reason="quiet_hours",
        )

    if settings_row.enrichment_schedule_mode == "cron_window":
        try:
            in_window = is_in_cron_window(
                settings_row.enrichment_cron_expression,
                settings_row.enrichment_window_minutes,
                local_now,
            )
        except Exception:
            in_window = False
        if not in_window:
            return EnrichmentGateDecision(
                allow_any=True,
                max_priority=INTERACTIVE_MAX_PRIORITY,
                reason="outside_cron_window",
            )

    return EnrichmentGateDecision(allow_any=True, max_priority=None, reason=None)


def evaluate_cluster_gate(
    settings_row: AppSettingsScheduleLike,
    *,
    now_utc: datetime,
    is_run_once: bool,
    embed_configured: bool,
    embed_breaker_open: bool = False,
) -> EnrichmentGateDecision:
    """Pure, deterministic scheduling gate for claiming cluster_item jobs (1e §6.2, Q-2, J-03)."""
    # URL-only clustering (unconfigured or degraded during embed outage) uses zero GPU -> always on
    if not embed_configured:
        return EnrichmentGateDecision(
            allow_any=True, max_priority=None, reason="url_only_unconfigured"
        )
    if embed_breaker_open:
        return EnrichmentGateDecision(
            allow_any=True,
            max_priority=DEGRADED_CLUSTER_MAX_PRIORITY,
            reason="embed_breaker_open_url_only",
        )

    if settings_row.llm_paused:
        return EnrichmentGateDecision(allow_any=False, reason="llm_paused")

    if is_run_once:
        return EnrichmentGateDecision(allow_any=True, max_priority=None, reason=None)

    try:
        tz = ZoneInfo(settings_row.enrichment_timezone)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")
    local_now = now_utc.astimezone(tz)

    if settings_row.llm_quiet_hours_enabled and is_in_quiet_hours(
        local_now.hour,
        settings_row.llm_quiet_hours_start,
        settings_row.llm_quiet_hours_end,
    ):
        return EnrichmentGateDecision(
            allow_any=True,
            max_priority=INTERACTIVE_MAX_PRIORITY,
            reason="quiet_hours",
        )

    if settings_row.enrichment_schedule_mode == "cron_window":
        try:
            in_window = is_in_cron_window(
                settings_row.enrichment_cron_expression,
                settings_row.enrichment_window_minutes,
                local_now,
            )
        except Exception:
            in_window = False
        if not in_window:
            return EnrichmentGateDecision(
                allow_any=True,
                max_priority=INTERACTIVE_MAX_PRIORITY,
                reason="outside_cron_window",
            )

    return EnrichmentGateDecision(allow_any=True, max_priority=None, reason=None)
