"""Limits CRUD with validation (reserve <= cap, valid IANA timezone, window/metric combination, scope
exists)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import Field
from sqlalchemy import select

from keyladder.api.admin.common import (
    LimitParam,
    OffsetParam,
    Ok,
    OutModel,
    Page,
    StrictModel,
    Text,
    get_or_404,
    paginate,
)
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import Limit
from keyladder.db.tx import write_tx
from keyladder.errors import conflict
from keyladder.ids import new_ulid
from keyladder.services.audit import changed_fields, record_audit
from keyladder.services.limits import LimitShape, validate_limit

router = APIRouter(prefix="/limits", tags=["limits"])

ScopeType = Literal["gateway", "project", "key", "provider", "credential", "pool", "model"]
Metric = Literal["requests", "input_tokens", "output_tokens", "total_tokens", "cost_micro_usd", "concurrent"]
WindowKind = Literal["minute", "hour", "day", "month", "rolling", "none"]
LIMIT_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._: -]{0,127}$"


class LimitCreate(StrictModel):
    name: str = Field(min_length=1, max_length=128, pattern=LIMIT_NAME_PATTERN)
    description: Text = ""
    scope_type: ScopeType
    scope_id: str | None = None
    metric: Metric
    window_kind: WindowKind
    window_seconds: int | None = None
    timezone: str = Field(default="UTC", max_length=64)
    reset_offset_minutes: int = 0
    cap: int
    reserve: int = 0
    enabled: bool = True
    source: Literal["user", "provider"] = "user"


class LimitUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=128, pattern=LIMIT_NAME_PATTERN)
    description: Text | None = None
    window_kind: WindowKind | None = None
    window_seconds: int | None = None
    timezone: str | None = Field(default=None, max_length=64)
    reset_offset_minutes: int | None = None
    cap: int | None = None
    reserve: int | None = None
    enabled: bool | None = None
    source: Literal["user", "provider"] | None = None


class LimitOut(OutModel):
    id: str
    name: str
    description: str
    scope_type: str
    scope_id: str | None
    metric: str
    window_kind: str
    window_seconds: int | None
    timezone: str
    reset_offset_minutes: int
    cap: int
    reserve: int
    enabled: bool
    source: str
    created_at: datetime
    updated_at: datetime


_FIELDS = (
    "name",
    "description",
    "scope_type",
    "scope_id",
    "metric",
    "window_kind",
    "window_seconds",
    "timezone",
    "reset_offset_minutes",
    "cap",
    "reserve",
    "enabled",
    "source",
)
_NULLABLE = frozenset({"window_seconds"})


def _shape(row: Any) -> LimitShape:
    return LimitShape(
        row.scope_type,
        row.scope_id,
        row.metric,
        row.window_kind,
        row.window_seconds,
        row.timezone,
        row.reset_offset_minutes,
        row.cap,
        row.reserve,
    )


@router.get("", response_model=Page[LimitOut])
async def list_limits(
    db: DB,
    _: Principal,
    limit: LimitParam = 100,
    offset: OffsetParam = 0,
    scope_type: ScopeType | None = Query(None),
    scope_id: str | None = Query(None),
) -> Page[LimitOut]:
    stmt = select(Limit).order_by(Limit.scope_type, Limit.name)
    if scope_type is not None:
        stmt = stmt.where(Limit.scope_type == scope_type)
    if scope_id is not None:
        stmt = stmt.where(Limit.scope_id == scope_id)
    rows, total = await paginate(db, stmt, limit=limit, offset=offset)
    return Page(items=[LimitOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)


@router.post("", response_model=LimitOut, status_code=201)
async def create_limit(body: LimitCreate, ctx: Ctx, db: DB, owner: Principal) -> LimitOut:
    async with write_tx(db):
        await validate_limit(db, _shape(body))
        if (await db.execute(select(Limit.id).where(Limit.name == body.name))).first():
            raise conflict(f"limit {body.name!r} already exists")
        now = ctx.clock.now()
        row = Limit(id=new_ulid(ctx.clock), created_at=now, updated_at=now, **body.model_dump())
        db.add(row)
        await db.flush()
        await record_audit(
            db,
            owner.actor,
            "limit.create",
            "limit",
            row.id,
            clock=ctx.clock,
            details={f: getattr(row, f) for f in _FIELDS if f != "description"},
        )
    return LimitOut.model_validate(row)


@router.get("/{limit_id}", response_model=LimitOut)
async def get_limit(limit_id: str, db: DB, _: Principal) -> LimitOut:
    return LimitOut.model_validate(await get_or_404(db, Limit, limit_id, "limit"))


@router.patch("/{limit_id}", response_model=LimitOut)
async def update_limit(limit_id: str, body: LimitUpdate, ctx: Ctx, db: DB, owner: Principal) -> LimitOut:
    """Scope and metric are immutable (create a new limit instead) so usage history stays meaningful."""
    async with write_tx(db):
        row = await get_or_404(db, Limit, limit_id, "limit")
        before = {f: getattr(row, f) for f in _FIELDS}
        values = {
            k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None or k in _NULLABLE
        }
        renamed = "name" in values and values["name"] != row.name
        if renamed and (await db.execute(select(Limit.id).where(Limit.name == values["name"]))).first():
            raise conflict(f"limit {values['name']!r} already exists")
        candidate = {**before, **values}
        await validate_limit(db, LimitShape(**{k: candidate[k] for k in LimitShape.__dataclass_fields__}))
        for key, value in values.items():
            setattr(row, key, value)
        changes = changed_fields(before, {f: getattr(row, f) for f in _FIELDS})
        if changes:
            row.updated_at = ctx.clock.now()
            await record_audit(
                db,
                owner.actor,
                "limit.update",
                "limit",
                row.id,
                clock=ctx.clock,
                details={"changes": changes},
            )
    return LimitOut.model_validate(row)


@router.delete("/{limit_id}", response_model=Ok)
async def delete_limit(limit_id: str, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    async with write_tx(db):
        row = await get_or_404(db, Limit, limit_id, "limit")
        await db.delete(row)
        await record_audit(
            db, owner.actor, "limit.delete", "limit", limit_id, clock=ctx.clock, details={"name": row.name}
        )
    return Ok()
