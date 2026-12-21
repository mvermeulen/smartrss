"""Unit and contract tests for smartrss --version and /api/v1/health version (VD-T09, VD-T10)."""

from __future__ import annotations

import os
import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from typer.testing import CliRunner

from smartrss import __version__
from smartrss.api.deps import get_engine, get_schema_checker
from smartrss.api.routes.health import router as health_router
from smartrss.cli import app as cli_app
from smartrss.db.schema_version import SchemaVersionStatus


def _build_health_app(schema_status: SchemaVersionStatus) -> FastAPI:
    test_app = FastAPI()
    test_app.include_router(health_router)
    fake_engine = MagicMock()
    fake_checker = MagicMock()
    fake_checker.check = AsyncMock(return_value=schema_status)
    test_app.dependency_overrides[get_engine] = lambda: fake_engine
    test_app.dependency_overrides[get_schema_checker] = lambda: fake_checker
    return test_app


def test_vd_t09_cli_version_long_flag() -> None:
    """VD-T09: smartrss --version exits 0 and prints __version__."""
    runner = CliRunner()
    result = runner.invoke(cli_app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_vd_t09_cli_version_short_flag() -> None:
    """VD-T09: smartrss -V exits 0 and prints __version__."""
    runner = CliRunner()
    result = runner.invoke(cli_app, ["-V"])
    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_vd_t09_cli_no_args_prints_help() -> None:
    """VD-T09: smartrss with no args still prints CLI help."""
    runner = CliRunner()
    result = runner.invoke(cli_app, [])
    assert result.exit_code in (0, 2)
    assert "Usage:" in result.stdout
    assert "--version" in result.stdout


def test_vd_t09_cli_version_works_without_env_or_db() -> None:
    """VD-T09: runs eagerly under a minimal environment with no .env or DB URL."""
    minimal_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", "/tmp"),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "smartrss.cli", "--version"],
        env=minimal_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == __version__


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    (
        "db_ok",
        "schema_status",
        "expected_http",
        "expected_status",
        "expected_db",
        "expected_schema",
    ),
    [
        (
            True,
            SchemaVersionStatus(
                status="ok",
                current_revisions=("head1",),
                expected_revisions=("head1",),
            ),
            200,
            "ok",
            "ok",
            "ok",
        ),
        (
            True,
            SchemaVersionStatus(
                status="behind",
                current_revisions=("old1",),
                expected_revisions=("head1",),
            ),
            503,
            "degraded",
            "ok",
            "behind",
        ),
        (
            False,
            SchemaVersionStatus(
                status="ok",
                current_revisions=("head1",),
                expected_revisions=("head1",),
            ),
            503,
            "degraded",
            "error",
            "error",
        ),
        (
            True,
            SchemaVersionStatus(
                status="error",
                current_revisions=(),
                expected_revisions=("head1",),
                error="boom",
            ),
            503,
            "degraded",
            "error",
            "error",
        ),
    ],
)
async def test_vd_t10_health_version_all_four_branches(
    db_ok: bool,
    schema_status: SchemaVersionStatus,
    expected_http: int,
    expected_status: str,
    expected_db: str,
    expected_schema: str,
) -> None:
    """VD-T10: GET /api/v1/health returns version == __version__ across all four branches."""
    test_app = _build_health_app(schema_status)
    transport = httpx.ASGITransport(app=test_app)
    with patch("smartrss.api.routes.health.check_db_health", new=AsyncMock(return_value=db_ok)):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/v1/health")

    assert resp.status_code == expected_http
    body = resp.json()
    assert body["status"] == expected_status
    assert body["db"] == expected_db
    assert body["schema"] == expected_schema
    assert body["version"] == __version__
