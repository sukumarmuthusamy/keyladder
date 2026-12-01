"""Health and version endpoints (unauthenticated; they reveal no internals)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from keyladder import __version__
from keyladder.api.context import AppContext
from keyladder.build_info import PROTOCOLS, build_sha
from keyladder.settings import Settings

router = APIRouter(tags=["health"])


@router.get("/health/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready", response_model=None)
async def ready(request: Request) -> JSONResponse | dict[str, str]:
    ctx = getattr(request.app.state, "ctx", None)
    if not isinstance(ctx, AppContext):
        return JSONResponse({"status": "starting"}, status_code=503)
    try:
        async with ctx.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ok"}


class VersionInfo(BaseModel):
    name: str
    version: str = Field(description="semantic version of this build")
    git_sha: str | None = Field(description="git commit of the build, when known")
    protocols: list[str] = Field(description="wire protocols served under /v1")


@router.get("/version", response_model=VersionInfo)
async def version(request: Request) -> VersionInfo:
    settings = getattr(request.app.state, "settings", None)
    configured = settings.build_sha if isinstance(settings, Settings) else None
    return VersionInfo(
        name="keyladder", version=__version__, git_sha=build_sha(configured), protocols=list(PROTOCOLS)
    )
