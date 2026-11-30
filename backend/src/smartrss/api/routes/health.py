"""Unauthenticated liveness/readiness endpoint (Host-exempt, Y-09 schema check)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncEngine

from smartrss import __version__
from smartrss.api.deps import get_engine, get_schema_checker
from smartrss.api.schemas import HealthResponse
from smartrss.db.engine import check_db_health
from smartrss.db.schema_version import SchemaVersionChecker

router = APIRouter(prefix="/api/v1", tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health_check(
    response: Response,
    engine: AsyncEngine = Depends(get_engine),
    schema_checker: SchemaVersionChecker = Depends(get_schema_checker),
) -> HealthResponse:
    db_ok = await check_db_health(engine)
    if not db_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(
            status="degraded",
            db="error",
            schema_status="error",
            version=__version__,
        )

    schema_res = await schema_checker.check(engine, force=True)
    if schema_res.status == "behind":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(
            status="degraded",
            db="ok",
            schema_status="behind",
            version=__version__,
        )
    if schema_res.status == "error":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(
            status="degraded",
            db="error",
            schema_status="error",
            version=__version__,
        )
    return HealthResponse(
        status="ok",
        db="ok",
        schema_status=schema_res.status,
        version=__version__,
    )
