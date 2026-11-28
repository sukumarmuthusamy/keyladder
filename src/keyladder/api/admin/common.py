"""Shared request/response models and helpers for admin routers."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.errors import not_found

SLUG_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"
NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
ROUTE_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"

Slug = Annotated[str, Field(pattern=SLUG_PATTERN)]
Name = Annotated[str, Field(pattern=NAME_PATTERN)]
RouteName = Annotated[str, Field(pattern=ROUTE_NAME_PATTERN)]
Text = Annotated[str, Field(max_length=2000)]

LimitParam = Annotated[int, Query(ge=1, le=500)]
MAX_OFFSET = 10_000_000
OffsetParam = Annotated[int, Query(ge=0, le=MAX_OFFSET)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OutModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int


class CursorPage[T](BaseModel):
    items: list[T]
    next_cursor: str | None = Field(description="pass as `cursor` to fetch the next (older) page")


class Ok(BaseModel):
    ok: bool = True


async def paginate(db: AsyncSession, stmt: Select[Any], *, limit: int, offset: int) -> tuple[list[Any], int]:
    total = (await db.execute(select(func.count()).select_from(stmt.order_by(None).subquery()))).scalar_one()
    rows = (await db.execute(stmt.limit(limit).offset(offset))).scalars().all()
    return list(rows), int(total)


async def get_or_404[M](db: AsyncSession, model: type[M], ident: str, label: str) -> M:
    row = await db.get(model, ident)
    if row is None:
        raise not_found(label)
    return row
