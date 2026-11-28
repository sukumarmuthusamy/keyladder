"""Routes (aliases clients send as ``model``) with immutable versions and rollback."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import select

from keyladder.api.admin.common import (
    LimitParam,
    OffsetParam,
    Ok,
    OutModel,
    Page,
    RouteName,
    StrictModel,
    Text,
    get_or_404,
    paginate,
)
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import Route, RouteVersion
from keyladder.db.tx import write_tx
from keyladder.errors import conflict, invalid, not_found
from keyladder.ids import new_ulid
from keyladder.services.audit import record_audit
from keyladder.services.config_io import add_route_version
from keyladder.services.route_config import RouteConfigError, validate_route_config

router = APIRouter(prefix="/routes", tags=["routes"])


class RouteCreate(StrictModel):
    name: RouteName
    description: Text = ""
    enabled: bool = True
    config: dict[str, Any]
    comment: str = Field(default="", max_length=500)


class RouteUpdate(StrictModel):
    description: Text | None = None
    enabled: bool | None = None
    config: dict[str, Any] | None = Field(default=None, description="a changed config creates a new version")
    comment: str = Field(default="", max_length=500)


class Rollback(StrictModel):
    version: int = Field(ge=1)
    comment: str = Field(default="", max_length=500)


class VersionOut(OutModel):
    id: str
    version: int
    config: dict[str, Any]
    comment: str
    created_at: datetime


class RouteOut(BaseModel):
    id: str
    name: str
    description: str
    enabled: bool
    current_version: VersionOut | None
    created_at: datetime
    updated_at: datetime


def _validated(config: dict[str, Any]) -> dict[str, Any]:
    try:
        return validate_route_config(config)
    except RouteConfigError as exc:
        raise invalid(f"invalid route config: {exc}", param="config") from exc


async def _out(db: DB, row: Route) -> RouteOut:
    version = await db.get(RouteVersion, row.current_version_id) if row.current_version_id else None
    return RouteOut(
        id=row.id,
        name=row.name,
        description=row.description,
        enabled=row.enabled,
        current_version=VersionOut.model_validate(version) if version else None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("", response_model=Page[RouteOut])
async def list_routes(
    db: DB, _: Principal, limit: LimitParam = 100, offset: OffsetParam = 0
) -> Page[RouteOut]:
    rows, total = await paginate(db, select(Route).order_by(Route.name), limit=limit, offset=offset)
    return Page(items=[await _out(db, r) for r in rows], total=total, limit=limit, offset=offset)


@router.post("", response_model=RouteOut, status_code=201)
async def create_route(body: RouteCreate, ctx: Ctx, db: DB, owner: Principal) -> RouteOut:
    config = _validated(body.config)
    async with write_tx(db):
        if (await db.execute(select(Route.id).where(Route.name == body.name))).first():
            raise conflict(f"route {body.name!r} already exists")
        now = ctx.clock.now()
        row = Route(
            id=new_ulid(ctx.clock),
            name=body.name,
            description=body.description,
            enabled=body.enabled,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        await db.flush()
        version = await add_route_version(db, row, config, comment=body.comment, clock=ctx.clock)
        await record_audit(
            db,
            owner.actor,
            "route.create",
            "route",
            row.id,
            clock=ctx.clock,
            details={"name": row.name, "version": version.version},
        )
        return await _out(db, row)


@router.get("/{route_id}", response_model=RouteOut)
async def get_route(route_id: str, db: DB, _: Principal) -> RouteOut:
    return await _out(db, await get_or_404(db, Route, route_id, "route"))


@router.patch("/{route_id}", response_model=RouteOut)
async def update_route(route_id: str, body: RouteUpdate, ctx: Ctx, db: DB, owner: Principal) -> RouteOut:
    config = _validated(body.config) if body.config is not None else None
    async with write_tx(db):
        row = await get_or_404(db, Route, route_id, "route")
        details: dict[str, Any] = {}
        if body.description is not None and body.description != row.description:
            details["description"] = True
            row.description = body.description
        if body.enabled is not None and body.enabled != row.enabled:
            details["enabled"] = {"from": row.enabled, "to": body.enabled}
            row.enabled = body.enabled
        if config is not None:
            current = await db.get(RouteVersion, row.current_version_id) if row.current_version_id else None
            if current is None or current.config != config:
                version = await add_route_version(db, row, config, comment=body.comment, clock=ctx.clock)
                details["version"] = version.version
        if details:
            row.updated_at = ctx.clock.now()
            await record_audit(
                db, owner.actor, "route.update", "route", row.id, clock=ctx.clock, details=details
            )
        return await _out(db, row)


@router.get("/{route_id}/versions", response_model=list[VersionOut])
async def list_versions(route_id: str, db: DB, _: Principal) -> list[VersionOut]:
    await get_or_404(db, Route, route_id, "route")
    rows = (
        await db.execute(
            select(RouteVersion)
            .where(RouteVersion.route_id == route_id)
            .order_by(RouteVersion.version.desc())
        )
    ).scalars()
    return [VersionOut.model_validate(r) for r in rows]


@router.post("/{route_id}/rollback", response_model=RouteOut)
async def rollback(route_id: str, body: Rollback, ctx: Ctx, db: DB, owner: Principal) -> RouteOut:
    """Point the route at an earlier version (no new version is created; history is untouched)."""
    async with write_tx(db):
        row = await get_or_404(db, Route, route_id, "route")
        target = (
            await db.execute(
                select(RouteVersion).where(
                    RouteVersion.route_id == row.id, RouteVersion.version == body.version
                )
            )
        ).scalar_one_or_none()
        if target is None:
            raise not_found("route version")
        previous = await db.get(RouteVersion, row.current_version_id) if row.current_version_id else None
        row.current_version_id = target.id
        row.updated_at = ctx.clock.now()
        await record_audit(
            db,
            owner.actor,
            "route.rollback",
            "route",
            row.id,
            clock=ctx.clock,
            details={
                "from_version": previous.version if previous else None,
                "to_version": target.version,
                "comment": body.comment,
            },
        )
        return await _out(db, row)


@router.delete("/{route_id}", response_model=Ok)
async def delete_route(route_id: str, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    async with write_tx(db):
        row = await get_or_404(db, Route, route_id, "route")
        await db.delete(row)
        await record_audit(
            db, owner.actor, "route.delete", "route", route_id, clock=ctx.clock, details={"name": row.name}
        )
    return Ok()
