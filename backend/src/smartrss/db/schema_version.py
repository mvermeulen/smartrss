"""Runtime Alembic schema-version check & cached guard for API and worker (Y-09)."""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger(__name__)

SchemaStatus = Literal["ok", "behind", "ahead", "error"]
DEFAULT_SCHEMA_CACHE_SECONDS = 5.0
SCHEMA_LOG_REPEAT_SECONDS = 60.0


def find_alembic_ini() -> Path:
    """Locate backend/alembic.ini in dev, test, or container layouts."""
    candidates = [
        Path.cwd() / "alembic.ini",
        Path(__file__).resolve().parents[3] / "alembic.ini",
        Path("/app/alembic.ini"),
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError("Could not locate alembic.ini")


@functools.lru_cache(maxsize=1)
def load_expected_alembic_revisions() -> tuple[frozenset[str], frozenset[str]]:
    """Load (expected_heads, all_known_revisions) from the code's shipped Alembic scripts."""
    ini_path = find_alembic_ini()
    alembic_cfg = AlembicConfig(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(ini_path.parent / "alembic"))
    script_dir = ScriptDirectory.from_config(alembic_cfg)
    heads = frozenset(script_dir.get_heads())
    known = frozenset(rev.revision for rev in script_dir.walk_revisions())
    return heads, known


@dataclass(frozen=True, slots=True)
class SchemaVersionStatus:
    """Comparison result between database alembic_version and shipped code migrations."""

    status: SchemaStatus
    current_revisions: tuple[str, ...]
    expected_revisions: tuple[str, ...]
    error: str | None = None

    @property
    def is_behind(self) -> bool:
        return self.status == "behind"

    @property
    def is_ahead(self) -> bool:
        return self.status == "ahead"


def classify_schema_revisions(
    current: Iterable[str],
    *,
    expected_heads: frozenset[str],
    known_revisions: frozenset[str],
) -> SchemaVersionStatus:
    """Pure classifier for current DB revisions against shipped Alembic heads."""
    current_set = frozenset(r.strip() for r in current if r and r.strip())
    current_tuple = tuple(sorted(current_set))
    expected_tuple = tuple(sorted(expected_heads))

    if not current_set:
        return SchemaVersionStatus(
            status="behind",
            current_revisions=(),
            expected_revisions=expected_tuple,
        )
    if current_set == expected_heads:
        return SchemaVersionStatus(
            status="ok",
            current_revisions=current_tuple,
            expected_revisions=expected_tuple,
        )
    if current_set.issubset(known_revisions):
        return SchemaVersionStatus(
            status="behind",
            current_revisions=current_tuple,
            expected_revisions=expected_tuple,
        )
    return SchemaVersionStatus(
        status="ahead",
        current_revisions=current_tuple,
        expected_revisions=expected_tuple,
    )


def _is_undefined_table_error(exc: ProgrammingError) -> bool:
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate == "42P01":
        return True
    msg = str(exc).lower()
    return "alembic_version" in msg and ("does not exist" in msg or "undefined" in msg)


class SchemaVersionChecker:
    """Short-TTL cached runtime schema version guard shared by API and worker (Y-09)."""

    def __init__(
        self,
        *,
        cache_seconds: float = DEFAULT_SCHEMA_CACHE_SECONDS,
        expected_heads: frozenset[str] | None = None,
        known_revisions: frozenset[str] | None = None,
    ) -> None:
        self._cache_seconds = max(0.0, float(cache_seconds))
        self._expected_heads = expected_heads
        self._known_revisions = known_revisions
        self._cached_at_mono: float | None = None
        self._cached_result: SchemaVersionStatus | None = None
        self._last_logged_status: SchemaStatus | None = None
        self._last_log_mono: float = 0.0

    def _get_expected(self) -> tuple[frozenset[str], frozenset[str]]:
        if self._expected_heads is not None and self._known_revisions is not None:
            return self._expected_heads, self._known_revisions
        return load_expected_alembic_revisions()

    def invalidate(self) -> None:
        self._cached_at_mono = None
        self._cached_result = None

    def _log_if_needed(self, result: SchemaVersionStatus, now_mono: float) -> None:
        if result.status == "behind":
            if (
                self._last_logged_status != "behind"
                or (now_mono - self._last_log_mono) >= SCHEMA_LOG_REPEAT_SECONDS
            ):
                logger.warning(
                    "schema_behind: current=%s expected=%s",
                    list(result.current_revisions),
                    list(result.expected_revisions),
                    extra={
                        "current_revisions": list(result.current_revisions),
                        "expected_revisions": list(result.expected_revisions),
                    },
                )
                self._last_logged_status = "behind"
                self._last_log_mono = now_mono
        elif result.status == "ahead":
            if (
                self._last_logged_status != "ahead"
                or (now_mono - self._last_log_mono) >= SCHEMA_LOG_REPEAT_SECONDS
            ):
                logger.warning(
                    "schema_ahead: current=%s expected=%s",
                    list(result.current_revisions),
                    list(result.expected_revisions),
                    extra={
                        "current_revisions": list(result.current_revisions),
                        "expected_revisions": list(result.expected_revisions),
                    },
                )
                self._last_logged_status = "ahead"
                self._last_log_mono = now_mono
        elif result.status == "ok":
            if self._last_logged_status == "behind":
                logger.info(
                    "schema_ready: current=%s",
                    list(result.current_revisions),
                    extra={"current_revisions": list(result.current_revisions)},
                )
            self._last_logged_status = "ok"

    async def check(self, engine: AsyncEngine, *, force: bool = False) -> SchemaVersionStatus:
        """Return cached or freshly queried DB schema status relative to code's Alembic head."""
        now_mono = time.monotonic()
        if (
            not force
            and self._cached_result is not None
            and self._cached_at_mono is not None
            and (now_mono - self._cached_at_mono) < self._cache_seconds
        ):
            return self._cached_result

        expected_heads, known_revisions = self._get_expected()
        try:
            async with engine.connect() as conn:
                res = await conn.execute(text("SELECT version_num FROM alembic_version"))
                rows = [str(row[0]) for row in res.fetchall()]
            result = classify_schema_revisions(
                rows,
                expected_heads=expected_heads,
                known_revisions=known_revisions,
            )
        except ProgrammingError as exc:
            if _is_undefined_table_error(exc):
                result = SchemaVersionStatus(
                    status="behind",
                    current_revisions=(),
                    expected_revisions=tuple(sorted(expected_heads)),
                )
            else:
                return SchemaVersionStatus(
                    status="error",
                    current_revisions=(),
                    expected_revisions=tuple(sorted(expected_heads)),
                    error=str(exc),
                )
        except Exception as exc:
            return SchemaVersionStatus(
                status="error",
                current_revisions=(),
                expected_revisions=tuple(sorted(expected_heads)),
                error=str(exc),
            )

        self._cached_result = result
        self._cached_at_mono = time.monotonic()
        self._log_if_needed(result, self._cached_at_mono)
        return result
