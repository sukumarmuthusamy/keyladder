"""Health and version endpoints (unauthenticated; they reveal no internals)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from keyladder import __version__
from keyladder.api.context import AppContext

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


@router.get("/version")
async def version() -> dict[str, str]:
    return {"name": "keyladder", "version": __version__}
