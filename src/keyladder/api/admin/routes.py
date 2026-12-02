"""Routes (aliases clients send as ``model``) with immutable versions, drafts, publishing and rollback.

ADR 0010: a draft (``PUT /routes/{id}/draft``) never affects traffic. ``POST /routes/{id}/publish`` (comment
required) turns it into a new current version only if it validates and the synthetic check set passes
(``services.route_publish``). ``POST /routes`` and ``PATCH`` with ``config`` still publish directly, like
``keyladder apply`` (scripts and config-as-code), with schema validation but without the synthetic checks.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Request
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
from keyladder.errors import ErrorCode, GatewayError, conflict, invalid, not_found
from keyladder.ids import new_ulid
from keyladder.services.audit import record_audit
from keyladder.services.config_io import add_route_version
from keyladder.services.inference_runtime import GatewayRuntime
from keyladder.services.route_config import RouteConfigError, check_structure, validate_route_config
from keyladder.services.route_publish import run_publish_checks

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


class RouteVersionOut(OutModel):
    id: str
    version: int
    config: dict[str, Any]
    comment: str
    created_at: datetime


class DraftIn(StrictModel):
    config: dict[str, Any] = Field(description="saved after structural checks only; publish validates fully")
    comment: str = Field(default="", max_length=500, description="a working note kept with the draft")


CheckName = Literal["chat", "tools", "strict_json", "stream"]
_WAIVE_HELP = (
    "synthetic checks not to require, for a route that is narrow on purpose (for example `tools` for a "
    "text-only ladder); at least one check must stay required, and the waiver is recorded in the audit log"
)


class PublishIn(StrictModel):
    comment: str = Field(min_length=1, max_length=500, description="required: why this version exists")
    project_id: str | None = Field(
        default=None, description="run the synthetic checks as this project (its credential restrictions)"
    )
    waive: list[CheckName] = Field(default_factory=list, max_length=3, description=_WAIVE_HELP)


class CheckIn(StrictModel):
    project_id: str | None = None
    waive: list[CheckName] = Field(default_factory=list, max_length=3, description=_WAIVE_HELP)


class DraftValidation(BaseModel):
    ok: bool
    error: str | None = None


class DraftOut(BaseModel):
    config: dict[str, Any]
    comment: str
    updated_at: datetime | None
    base_version: int | None = Field(description="the published version the draft was started from")
    stale: bool = Field(description="the published version changed since the draft was started")
    validation: DraftValidation


class PublishCheck(BaseModel):
    name: str
    description: str
    ok: bool
    message: str
    eligible: list[str]
    deferred: list[str] = Field(description="eligible by configuration, unavailable right now (transient)")
    reasons: dict[str, int] = Field(description="rejection reason codes and how many candidates had each")
    notes: list[str]
    waived: bool = Field(default=False, description="not required for this publish (see `waive`)")


class PublishCheckResult(BaseModel):
    valid: bool
    ok: bool
    message: str
    error: str | None = None
    checks: list[PublishCheck]


class RouteOut(BaseModel):
    id: str
    name: str
    description: str
    enabled: bool
    current_version: RouteVersionOut | None
    draft: DraftOut | None = None
    created_at: datetime
    updated_at: datetime


def _validated(config: dict[str, Any]) -> dict[str, Any]:
    try:
        return validate_route_config(config)
    except RouteConfigError as exc:
        raise invalid(f"invalid route config: {exc}", param="config") from exc


def _draft_out(row: Route, current: RouteVersion | None) -> DraftOut | None:
    if row.draft_config is None:
        return None
    try:
        validate_route_config(row.draft_config)
        validation = DraftValidation(ok=True)
    except RouteConfigError as exc:
        validation = DraftValidation(ok=False, error=f"invalid route config: {exc}")
    current_no = current.version if current else None
    return DraftOut(
        config=row.draft_config,
        comment=row.draft_comment or "",
        updated_at=row.draft_updated_at,
        base_version=row.draft_base_version,
        stale=row.draft_base_version != current_no,
        validation=validation,
    )


async def _out(db: DB, row: Route) -> RouteOut:
    version = await db.get(RouteVersion, row.current_version_id) if row.current_version_id else None
    return RouteOut(
        id=row.id,
        name=row.name,
        description=row.description,
        enabled=row.enabled,
        current_version=RouteVersionOut.model_validate(version) if version else None,
        draft=_draft_out(row, version),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _health_policy(request: Request) -> dict[str, Any]:
    runtime = getattr(request.app.state, "gateway", None)
    return {"health_policy": runtime.health_policy} if isinstance(runtime, GatewayRuntime) else {}


def _clear_draft(row: Route) -> None:
    row.draft_config = None
    row.draft_comment = None
    row.draft_updated_at = None
    row.draft_base_version = None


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


@router.put("/{route_id}/draft", response_model=RouteOut)
async def save_draft(route_id: str, body: DraftIn, ctx: Ctx, db: DB, owner: Principal) -> RouteOut:
    """Save (replace) the route's draft. Traffic keeps using the published version; the config version is
    not bumped. Only structural checks apply here; the response says whether the draft validates."""
    try:
        config = check_structure(body.config)
    except RouteConfigError as exc:
        raise invalid(f"invalid route config: {exc}", param="config") from exc
    async with write_tx(db):
        row = await get_or_404(db, Route, route_id, "route")
        current = await db.get(RouteVersion, row.current_version_id) if row.current_version_id else None
        if row.draft_config is None:
            row.draft_base_version = current.version if current else None
        row.draft_config = config
        row.draft_comment = body.comment
        row.draft_updated_at = ctx.clock.now()
        await record_audit(
            db,
            owner.actor,
            "route.draft.save",
            "route",
            row.id,
            clock=ctx.clock,
            details={"name": row.name, "base_version": row.draft_base_version},
        )
        return await _out(db, row)


@router.delete("/{route_id}/draft", response_model=RouteOut)
async def discard_draft(route_id: str, ctx: Ctx, db: DB, owner: Principal) -> RouteOut:
    async with write_tx(db):
        row = await get_or_404(db, Route, route_id, "route")
        if row.draft_config is not None:
            _clear_draft(row)
            await record_audit(
                db, owner.actor, "route.draft.discard", "route", row.id, clock=ctx.clock, details={}
            )
        return await _out(db, row)


@router.post("/{route_id}/draft/check", response_model=PublishCheckResult)
async def check_draft(
    route_id: str, body: CheckIn, request: Request, ctx: Ctx, db: DB, _: Principal
) -> PublishCheckResult:
    """Run the publish validation and synthetic check set on the draft without publishing."""
    row = await get_or_404(db, Route, route_id, "route")
    name, draft = row.name, row.draft_config
    await db.rollback()
    report = await run_publish_checks(
        ctx.sessionmaker,
        route_name=name,
        config=draft,
        now=ctx.clock.now(),
        project_id=body.project_id,
        waive=body.waive,
        **_health_policy(request),
    )
    return PublishCheckResult.model_validate(report.as_dict())


@router.post("/{route_id}/publish", response_model=RouteOut)
async def publish_draft(
    route_id: str, body: PublishIn, request: Request, ctx: Ctx, db: DB, owner: Principal
) -> RouteOut:
    """Publish the draft as a new version (it becomes current; the config version is bumped).

    Refused with ``409`` when there is no draft or it equals the published config, ``400`` when it does not
    validate, and ``422 publish_checks_failed`` (``error.details`` = every check) when a required synthetic
    check finds no eligible candidate. Every check is required unless named in ``waive``."""
    row = await get_or_404(db, Route, route_id, "route")
    name, draft, current_id = row.name, row.draft_config, row.current_version_id
    await db.rollback()
    if draft is None:
        raise conflict("the route has no draft to publish")
    report = await run_publish_checks(
        ctx.sessionmaker,
        route_name=name,
        config=draft,
        now=ctx.clock.now(),
        project_id=body.project_id,
        waive=body.waive,
        **_health_policy(request),
    )
    if not report.valid:
        raise invalid(report.message, param="draft")
    # say "nothing changed" before "checks failed": an unchanged draft needs no waivers, just a discard
    published = await db.get(RouteVersion, current_id) if current_id else None
    unchanged = published.version if published is not None and published.config == report.config else None
    await db.rollback()
    if unchanged is not None:
        raise conflict(f"the draft is identical to the published version v{unchanged}; discard it instead")
    if not report.ok:
        raise GatewayError(
            ErrorCode.publish_checks_failed,
            f"publish refused: {report.message}",
            422,
            details=[c.as_dict() for c in report.checks],
        )
    assert report.config is not None
    async with write_tx(db):
        # row lock on PostgreSQL (SQLite already holds the write lock): one publish at a time per route
        locked = (
            await db.execute(select(Route).where(Route.id == route_id).with_for_update())
        ).scalar_one_or_none()
        if locked is None:
            raise not_found("route")
        row = locked
        if row.draft_config != draft:
            raise conflict("the draft changed while it was being checked; publish again")
        current = await db.get(RouteVersion, row.current_version_id) if row.current_version_id else None
        if current is not None and current.config == report.config:
            raise conflict(
                f"the draft is identical to the published version v{current.version}; discard it instead"
            )
        version = await add_route_version(db, row, report.config, comment=body.comment, clock=ctx.clock)
        _clear_draft(row)
        await record_audit(
            db,
            owner.actor,
            "route.publish",
            "route",
            row.id,
            clock=ctx.clock,
            details={
                "name": row.name,
                "from_version": current.version if current else None,
                "version": version.version,
                "comment": body.comment,
                "checks": {c.name: c.ok for c in report.checks},
                "waived": sorted(c.name for c in report.checks if c.waived),
            },
        )
        return await _out(db, row)


@router.get("/{route_id}/versions", response_model=list[RouteVersionOut])
async def list_versions(route_id: str, db: DB, _: Principal) -> list[RouteVersionOut]:
    await get_or_404(db, Route, route_id, "route")
    rows = (
        await db.execute(
            select(RouteVersion)
            .where(RouteVersion.route_id == route_id)
            .order_by(RouteVersion.version.desc())
        )
    ).scalars()
    return [RouteVersionOut.model_validate(r) for r in rows]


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
