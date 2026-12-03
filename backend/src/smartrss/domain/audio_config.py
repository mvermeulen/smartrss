"""Three-level audio settings registry, validation & effective-value provenance (FR-AUD-09).

Zero network I/O, zero database access. Critical module (>= 90% coverage gate).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from smartrss.config import Settings
from smartrss.domain.audio import (
    DEFAULT_AUDIO_ANALYTICS_PREFIXES,
    AudioPolicyValidationError,
    validate_audio_language,
)

ConfigSource = Literal["default", "env", "env_ceiling", "app_setting", "feed"]

_PREFIX_HOST_PATH_RE = re.compile(r"^[a-z0-9.-]+(?::[0-9]{1,5})?/[a-z0-9._/~%-]+$")

MAX_ANALYTICS_PREFIXES = 64
MAX_ANALYTICS_PREFIX_LEN = 128


class AudioConfigValidationError(ValueError):
    """Raised when a Level-2 audio setting is out of range or exceeds a Level-1 ceiling."""

    def __init__(self, message: str, *, key: str, reason: str = "invalid_value") -> None:
        super().__init__(message)
        self.key = key
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Level2AudioSpec:
    """Schema & ceiling metadata for one Level-2 app_settings audio column."""

    key: str
    kind: Literal["bool", "int", "language", "prefixes"]
    default: Any
    min_val: int | None = None
    max_val: int | None = None
    ceiling_attr: str | None = None
    ceiling_env: str | None = None


LEVEL2_AUDIO_SPECS: tuple[Level2AudioSpec, ...] = (
    Level2AudioSpec("audio_enabled", "bool", True),
    Level2AudioSpec(
        "audio_retention_days",
        "int",
        14,
        min_val=0,
        max_val=3650,
        ceiling_attr="audio_ceiling_max_retention_days",
        ceiling_env="AUDIO_CEILING_MAX_RETENTION_DAYS",
    ),
    Level2AudioSpec(
        "audio_cache_max_gb",
        "int",
        20,
        min_val=1,
        max_val=1000,
        ceiling_attr="audio_ceiling_max_cache_gb",
        ceiling_env="AUDIO_CEILING_MAX_CACHE_GB",
    ),
    Level2AudioSpec("audio_free_space_floor_gb", "int", 5, min_val=1, max_val=500),
    Level2AudioSpec(
        "audio_max_file_mb",
        "int",
        300,
        min_val=10,
        max_val=2048,
        ceiling_attr="audio_ceiling_max_file_mb",
        ceiling_env="AUDIO_CEILING_MAX_FILE_MB",
    ),
    Level2AudioSpec(
        "audio_max_duration_minutes",
        "int",
        240,
        min_val=5,
        max_val=720,
        ceiling_attr="audio_ceiling_max_duration_minutes",
        ceiling_env="AUDIO_CEILING_MAX_DURATION_MINUTES",
    ),
    Level2AudioSpec("audio_download_stall_seconds", "int", 30, min_val=5, max_val=120),
    Level2AudioSpec("audio_download_wall_seconds", "int", 600, min_val=60, max_val=1800),
    Level2AudioSpec("audio_transcribe_wall_seconds", "int", 900, min_val=60, max_val=3600),
    Level2AudioSpec("audio_vad_enabled", "bool", True),
    Level2AudioSpec("audio_default_language", "language", "en"),
    Level2AudioSpec("audio_analytics_prefixes", "prefixes", list(DEFAULT_AUDIO_ANALYTICS_PREFIXES)),
    Level2AudioSpec("audio_prefer_publisher_transcript", "bool", True),
    Level2AudioSpec("audio_publisher_transcript_min_words", "int", 200, min_val=50, max_val=5000),
    Level2AudioSpec("audio_transcript_window_pad_seconds", "int", 10, min_val=0, max_val=60),
    Level2AudioSpec("audio_transcript_window_max_words", "int", 900, min_val=100, max_val=4000),
    Level2AudioSpec("audio_transcript_max_segments", "int", 5000, min_val=500, max_val=20000),
    Level2AudioSpec("audio_transcript_max_chars", "int", 400000, min_val=50000, max_val=1000000),
    Level2AudioSpec("digest_transcript_tiers", "bool", False),
)

LEVEL2_SPECS_BY_KEY: dict[str, Level2AudioSpec] = {s.key: s for s in LEVEL2_AUDIO_SPECS}

# Level-1 infrastructure metadata (env-only, never writable via REST API)
LEVEL1_AUDIO_SPECS: tuple[tuple[str, str, Any, int | None, int | None], ...] = (
    ("transcriber_runtime", "TRANSCRIBER_RUNTIME", "whisper_server", None, None),
    ("transcriber_base_url", "TRANSCRIBER_BASE_URL", "", None, None),
    ("transcriber_engine", "TRANSCRIBER_ENGINE", "whisper.cpp", None, None),
    ("transcriber_model", "TRANSCRIBER_MODEL", "large-v3-turbo-q8_0", None, None),
    ("transcriber_build", "TRANSCRIBER_BUILD", "", None, None),
    ("transcriber_vad_available", "TRANSCRIBER_VAD_AVAILABLE", True, None, None),
    ("transcriber_health_cache_seconds", "TRANSCRIBER_HEALTH_CACHE_SECONDS", 30, 5, 300),
    ("audio_cache_dir", "AUDIO_CACHE_DIR", "/var/lib/smartrss/audio", None, None),
    ("audio_ceiling_max_file_mb", "AUDIO_CEILING_MAX_FILE_MB", 500, 50, 2048),
    ("audio_ceiling_max_duration_minutes", "AUDIO_CEILING_MAX_DURATION_MINUTES", 360, 30, 720),
    ("audio_ceiling_max_cache_gb", "AUDIO_CEILING_MAX_CACHE_GB", 100, 1, 1000),
    ("audio_ceiling_max_retention_days", "AUDIO_CEILING_MAX_RETENTION_DAYS", 365, 1, 3650),
)


@dataclass(frozen=True, slots=True)
class EffectiveAudioConfigEntry:
    """Single effective configuration entry with range, ceiling & provenance (FR-AUD-09)."""

    key: str
    value: Any
    default: Any
    min: int | None
    max: int | None
    ceiling: int | None
    ceiling_env: str | None
    level: Literal[1, 2, 3]
    source: ConfigSource

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "default": self.default,
            "min": self.min,
            "max": self.max,
            "ceiling": self.ceiling,
            "ceiling_env": self.ceiling_env,
            "level": self.level,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class EffectiveFeedAudioPolicy:
    """Resolved per-feed audio policy with effective language/retention & provenance."""

    mode: Literal["off", "on_demand"]
    language: str
    language_source: ConfigSource
    keep_audio_days: int
    keep_audio_days_source: ConfigSource


def validate_analytics_prefixes(raw: Any) -> list[str]:
    """Validate audio_analytics_prefixes (0..64 lowercase host/path/ entries, no scheme)."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise AudioConfigValidationError(
            "audio_analytics_prefixes must be a list of strings",
            key="audio_analytics_prefixes",
        )
    if len(raw) > MAX_ANALYTICS_PREFIXES:
        raise AudioConfigValidationError(
            f"audio_analytics_prefixes cannot contain more than {MAX_ANALYTICS_PREFIXES} entries",
            key="audio_analytics_prefixes",
        )
    cleaned_list: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise AudioConfigValidationError(
                "Each entry in audio_analytics_prefixes must be a string",
                key="audio_analytics_prefixes",
            )
        s = item.strip().lower()
        if not s or len(s) > MAX_ANALYTICS_PREFIX_LEN:
            raise AudioConfigValidationError(
                f"Analytics prefix {item!r} must be 1..{MAX_ANALYTICS_PREFIX_LEN} characters",
                key="audio_analytics_prefixes",
            )
        if "://" in s or "*" in s or any(ch.isspace() for ch in s):
            raise AudioConfigValidationError(
                f"Analytics prefix {item!r} must not contain a scheme, wildcard, or whitespace",
                key="audio_analytics_prefixes",
            )
        if not s.endswith("/"):
            s += "/"
        if not _PREFIX_HOST_PATH_RE.match(s) or ".." in s:
            raise AudioConfigValidationError(
                f"Analytics prefix {item!r} must be a valid 'host/path/' prefix",
                key="audio_analytics_prefixes",
            )
        if s not in seen:
            seen.add(s)
            cleaned_list.append(s)
    return cleaned_list


def validate_level2_audio_setting(
    key: str,
    raw_value: Any,
    env_settings: Settings,
) -> Any:
    """Validate a single Level-2 audio setting against range & Level-1 ceiling (never clamps)."""
    spec = LEVEL2_SPECS_BY_KEY.get(key)
    if spec is None:
        raise AudioConfigValidationError(f"Unknown audio setting {key!r}", key=key)

    if spec.kind == "bool":
        if not isinstance(raw_value, bool):
            raise AudioConfigValidationError(f"{key} must be a boolean", key=key)
        return raw_value

    if spec.kind == "language":
        try:
            return validate_audio_language(str(raw_value))
        except AudioPolicyValidationError as exc:
            raise AudioConfigValidationError(str(exc), key=key) from exc

    if spec.kind == "prefixes":
        return validate_analytics_prefixes(raw_value)

    # spec.kind == "int"
    if isinstance(raw_value, bool) or not isinstance(raw_value, int):
        raise AudioConfigValidationError(f"{key} must be an integer", key=key)
    assert spec.min_val is not None and spec.max_val is not None
    if raw_value < spec.min_val or raw_value > spec.max_val:
        raise AudioConfigValidationError(
            f"{key} ({raw_value}) must be between {spec.min_val} and {spec.max_val}",
            key=key,
        )
    if spec.ceiling_attr is not None and spec.ceiling_env is not None:
        ceiling = int(getattr(env_settings, spec.ceiling_attr))
        if raw_value > ceiling:
            raise AudioConfigValidationError(
                f"{key} ({raw_value}) exceeds infrastructure ceiling "
                f"{spec.ceiling_env} ({ceiling})",
                key=key,
                reason="above_ceiling",
            )
    return raw_value


def parse_cli_audio_setting_value(key: str, raw_text: str, env_settings: Settings) -> Any:
    """Parse a string CLI argument for `smartrss audio config set <key> <value>` and validate."""
    spec = LEVEL2_SPECS_BY_KEY.get(key)
    if spec is None:
        raise AudioConfigValidationError(
            f"Unknown audio setting {key!r}. Valid keys: {', '.join(sorted(LEVEL2_SPECS_BY_KEY))}",
            key=key,
        )
    cleaned = raw_text.strip()
    if spec.kind == "bool":
        low = cleaned.lower()
        if low in ("true", "1", "yes", "on"):
            parsed: Any = True
        elif low in ("false", "0", "no", "off"):
            parsed = False
        else:
            raise AudioConfigValidationError(
                f"{key} expects true/false (got {raw_text!r})", key=key
            )
    elif spec.kind == "int":
        try:
            parsed = int(cleaned)
        except ValueError as exc:
            raise AudioConfigValidationError(
                f"{key} expects an integer (got {raw_text!r})", key=key
            ) from exc
    elif spec.kind == "prefixes":
        if not cleaned:
            parsed = []
        else:
            parsed = [part.strip() for part in cleaned.split(",") if part.strip()]
    else:
        parsed = cleaned
    return validate_level2_audio_setting(key, parsed, env_settings)


def build_effective_audio_config(
    app_settings: Any | None,
    env_settings: Settings,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[list[EffectiveAudioConfigEntry], list[str]]:
    """Build effective Level-1 + Level-2 audio config list with provenance & ceiling warnings."""
    env_map = os.environ if environ is None else environ
    entries: list[EffectiveAudioConfigEntry] = []
    warnings: list[str] = []

    for attr, env_name, default, min_val, max_val in LEVEL1_AUDIO_SPECS:
        val = getattr(env_settings, attr)
        source: ConfigSource = (
            "env" if (env_name in env_map and env_map[env_name] != "") else "default"
        )
        if source == "default" and val != default:
            source = "env"
        entries.append(
            EffectiveAudioConfigEntry(
                key=env_name,
                value=val,
                default=default,
                min=min_val,
                max=max_val,
                ceiling=None,
                ceiling_env=None,
                level=1,
                source=source,
            )
        )

    for spec in LEVEL2_AUDIO_SPECS:
        stored = (
            getattr(app_settings, spec.key, spec.default)
            if app_settings is not None
            else spec.default
        )
        ceiling_val: int | None = (
            int(getattr(env_settings, spec.ceiling_attr)) if spec.ceiling_attr is not None else None
        )
        effective_val = stored
        source_l2: ConfigSource
        if (
            ceiling_val is not None
            and isinstance(stored, int)
            and not isinstance(stored, bool)
            and stored > ceiling_val
        ):
            effective_val = ceiling_val
            source_l2 = "env_ceiling"
            warnings.append(
                f"{spec.key} stored value ({stored}) exceeds lowered {spec.ceiling_env} "
                f"({ceiling_val}); runtime applies {ceiling_val}"
            )
        elif stored != spec.default:
            source_l2 = "app_setting"
        else:
            source_l2 = "default"

        entries.append(
            EffectiveAudioConfigEntry(
                key=spec.key,
                value=effective_val,
                default=spec.default,
                min=spec.min_val,
                max=spec.max_val,
                ceiling=ceiling_val,
                ceiling_env=spec.ceiling_env,
                level=2,
                source=source_l2,
            )
        )

    return entries, warnings


def resolve_effective_level2_int(
    app_settings: Any | None,
    env_settings: Settings,
    key: str,
) -> int:
    """Return effective runtime integer value for a Level-2 setting, respecting lowered ceilings."""
    spec = LEVEL2_SPECS_BY_KEY[key]
    raw = getattr(app_settings, key, spec.default) if app_settings is not None else spec.default
    val = int(raw)
    if spec.ceiling_attr is not None:
        ceiling = int(getattr(env_settings, spec.ceiling_attr))
        return min(val, ceiling)
    return val


def resolve_effective_feed_audio_policy(
    feed_audio_policy: Mapping[str, Any] | None,
    app_settings: Any | None,
    env_settings: Settings,
) -> EffectiveFeedAudioPolicy:
    """Resolve effective mode, language & retention days for a feed with provenance (FR-AUD-09)."""
    policy = feed_audio_policy or {}
    raw_mode = str(policy.get("mode") or "on_demand")
    mode: Literal["off", "on_demand"] = "off" if raw_mode == "off" else "on_demand"

    default_lang = (
        str(getattr(app_settings, "audio_default_language", "en"))
        if app_settings is not None
        else "en"
    )
    feed_lang = policy.get("language")
    if isinstance(feed_lang, str) and feed_lang.strip():
        eff_lang = feed_lang.strip().lower()
        lang_source: ConfigSource = "feed"
    else:
        eff_lang = default_lang
        lang_source = "app_setting" if default_lang != "en" else "default"

    ceiling_days = int(env_settings.audio_ceiling_max_retention_days)
    app_days = (
        int(getattr(app_settings, "audio_retention_days", 14)) if app_settings is not None else 14
    )
    feed_days = policy.get("keep_audio_days")
    if isinstance(feed_days, int) and not isinstance(feed_days, bool):
        if feed_days > ceiling_days:
            eff_days = ceiling_days
            days_source: ConfigSource = "env_ceiling"
        else:
            eff_days = feed_days
            days_source = "feed"
    else:
        if app_days > ceiling_days:
            eff_days = ceiling_days
            days_source = "env_ceiling"
        elif app_days != 14:
            eff_days = app_days
            days_source = "app_setting"
        else:
            eff_days = app_days
            days_source = "default"

    return EffectiveFeedAudioPolicy(
        mode=mode,
        language=eff_lang,
        language_source=lang_source,
        keep_audio_days=eff_days,
        keep_audio_days_source=days_source,
    )
