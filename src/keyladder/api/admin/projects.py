"""Projects CRUD."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Query
from pydantic import Field
from sqlalchemy import func, select

from keyladder.api.admin.common import (
    LimitParam,
    OffsetParam,
    Ok,
    OutModel,
    Page,
    RouteName,
    Slug,
    StrictModel,
    Text,
    get_or_404,
    paginate,
)
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import Project, VirtualKey
from keyladder.db.tx import write_tx
from keyladder.errors import conflict
from keyladder.ids import new_ulid
from keyladder.services.audit import changed_fields, record_audit

router = APIRouter(prefix="/projects", tags=["projects"])


class ProjectCreate(StrictModel):
    slug: Slug
    name: str = Field(min_length=1, max_length=128)
    description: Text = ""
    default_route: RouteName | None = None
    allowed_routes: list[RouteName] | None = Field(default=None, description="null = every route")
    may_use_reserve: bool = False
    enabled: bool = True


class ProjectUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: Text | None = None
    default_route: RouteName | None = None
    allowed_routes: list[RouteName] | None = None
    may_use_reserve: bool | None = None
    enabled: bool | None = None


class ProjectOut(OutModel):
    id: str
    slug: str
    name: str
    description: str
    default_route: str | None
    allowed_routes: list[str] | None
    may_use_reserve: bool
    enabled: bool
    created_at: datetime
    updated_at: datetime


_FIELDS = ("name", "description", "default_route", "allowed_routes", "may_use_reserve", "enabled")


def _snapshot(row: Project) -> dict[str, object]:
    return {f: getattr(row, f) for f in _FIELDS}


@router.get("", response_model=Page[ProjectOut])
async def list_projects(
    db: DB, _: Principal, limit: LimitParam = 100, offset: OffsetParam = 0, enabled: bool | None = Query(None)
) -> Page[ProjectOut]:
    stmt = select(Project).order_by(Project.slug)
    if enabled is not None:
        stmt = stmt.where(Project.enabled == enabled)
    rows, total = await paginate(db, stmt, limit=limit, offset=offset)
    return Page(items=[ProjectOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)


@router.post("", response_model=ProjectOut, status_code=201)
async def create_project(body: ProjectCreate, ctx: Ctx, db: DB, owner: Principal) -> ProjectOut:
    async with write_tx(db):
        if (await db.execute(select(Project.id).where(Project.slug == body.slug))).first():
            raise conflict(f"project {body.slug!r} already exists")
        now = ctx.clock.now()
        row = Project(id=new_ulid(ctx.clock), created_at=now, updated_at=now, **body.model_dump())
        db.add(row)
        await db.flush()
        await record_audit(
            db, owner.actor, "project.create", "project", row.id, clock=ctx.clock, details={"slug": row.slug}
        )
    return ProjectOut.model_validate(row)


@router.get("/{project_id}", response_model=ProjectOut)
async def get_project(project_id: str, db: DB, _: Principal) -> ProjectOut:
    return ProjectOut.model_validate(await get_or_404(db, Project, project_id, "project"))


@router.patch("/{project_id}", response_model=ProjectOut)
async def update_project(
    project_id: str, body: ProjectUpdate, ctx: Ctx, db: DB, owner: Principal
) -> ProjectOut:
    async with write_tx(db):
        row = await get_or_404(db, Project, project_id, "project")
        before = _snapshot(row)
        for key, value in body.model_dump(exclude_unset=True).items():
            if value is None and key in ("name", "description", "may_use_reserve", "enabled"):
                continue
            setattr(row, key, value)
        changes = changed_fields(before, _snapshot(row))
        if changes:
            row.updated_at = ctx.clock.now()
            await record_audit(
                db,
                owner.actor,
                "project.update",
                "project",
                row.id,
                clock=ctx.clock,
                details={"changes": changes},
            )
    return ProjectOut.model_validate(row)


@router.delete("/{project_id}", response_model=Ok)
async def delete_project(project_id: str, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    """Delete a project. Refused while it has keys that are not revoked (revoke them first)."""
    async with write_tx(db):
        row = await get_or_404(db, Project, project_id, "project")
        active = (
            await db.execute(
                select(func.count())
                .select_from(VirtualKey)
                .where(VirtualKey.project_id == row.id, VirtualKey.revoked_at.is_(None))
            )
        ).scalar_one()
        if active:
            raise conflict(f"project has {active} active virtual key(s); revoke them first")
        await db.delete(row)
        await record_audit(
            db,
            owner.actor,
            "project.delete",
            "project",
            project_id,
            clock=ctx.clock,
            details={"slug": row.slug},
        )
    return Ok()
