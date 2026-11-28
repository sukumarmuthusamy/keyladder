"""Quota pools CRUD and credential membership."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from keyladder.api.admin.common import (
    LimitParam,
    OffsetParam,
    Ok,
    OutModel,
    Page,
    Slug,
    StrictModel,
    Text,
    get_or_404,
    paginate,
)
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import Credential, QuotaPool
from keyladder.db.tx import write_tx
from keyladder.errors import conflict, invalid
from keyladder.ids import new_ulid
from keyladder.services.audit import changed_fields, record_audit
from keyladder.services.providers import provider_exists

router = APIRouter(prefix="/pools", tags=["pools"])


class PoolCreate(StrictModel):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,127}$")
    provider_slug: Slug
    description: Text = ""


class PoolUpdate(StrictModel):
    name: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,127}$"
    )
    description: Text | None = None


class PoolOut(OutModel):
    id: str
    name: str
    provider_slug: str
    description: str
    created_at: datetime
    updated_at: datetime
    credential_ids: list[str] = []


class Membership(StrictModel):
    credential_ids: list[str] = Field(min_length=1, max_length=500)


async def _out(db: DB, row: QuotaPool) -> PoolOut:
    ids = (
        await db.execute(select(Credential.id).where(Credential.pool_id == row.id).order_by(Credential.id))
    ).scalars()
    out = PoolOut.model_validate(row)
    out.credential_ids = list(ids)
    return out


@router.get("", response_model=Page[PoolOut])
async def list_pools(db: DB, _: Principal, limit: LimitParam = 100, offset: OffsetParam = 0) -> Page[PoolOut]:
    rows, total = await paginate(db, select(QuotaPool).order_by(QuotaPool.name), limit=limit, offset=offset)
    return Page(items=[await _out(db, r) for r in rows], total=total, limit=limit, offset=offset)


@router.post("", response_model=PoolOut, status_code=201)
async def create_pool(body: PoolCreate, ctx: Ctx, db: DB, owner: Principal) -> PoolOut:
    async with write_tx(db):
        if not await provider_exists(db, body.provider_slug):
            raise invalid(f"unknown provider {body.provider_slug!r}", param="provider_slug")
        if (await db.execute(select(QuotaPool.id).where(QuotaPool.name == body.name))).first():
            raise conflict(f"pool {body.name!r} already exists")
        now = ctx.clock.now()
        row = QuotaPool(id=new_ulid(ctx.clock), created_at=now, updated_at=now, **body.model_dump())
        db.add(row)
        await db.flush()
        await record_audit(
            db, owner.actor, "pool.create", "pool", row.id, clock=ctx.clock, details={"name": row.name}
        )
        return await _out(db, row)


@router.get("/{pool_id}", response_model=PoolOut)
async def get_pool(pool_id: str, db: DB, _: Principal) -> PoolOut:
    return await _out(db, await get_or_404(db, QuotaPool, pool_id, "pool"))


@router.patch("/{pool_id}", response_model=PoolOut)
async def update_pool(pool_id: str, body: PoolUpdate, ctx: Ctx, db: DB, owner: Principal) -> PoolOut:
    async with write_tx(db):
        row = await get_or_404(db, QuotaPool, pool_id, "pool")
        before = {"name": row.name, "description": row.description}
        for key, value in body.model_dump(exclude_unset=True, exclude_none=True).items():
            setattr(row, key, value)
        changes = changed_fields(before, {"name": row.name, "description": row.description})
        if changes:
            row.updated_at = ctx.clock.now()
            await record_audit(
                db, owner.actor, "pool.update", "pool", row.id, clock=ctx.clock, details={"changes": changes}
            )
        return await _out(db, row)


@router.delete("/{pool_id}", response_model=Ok)
async def delete_pool(pool_id: str, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    """Delete a pool; member credentials are detached (not deleted)."""
    async with write_tx(db):
        row = await get_or_404(db, QuotaPool, pool_id, "pool")
        detached = (
            await db.execute(select(func.count()).select_from(Credential).where(Credential.pool_id == row.id))
        ).scalar_one()
        await db.execute(update(Credential).where(Credential.pool_id == row.id).values(pool_id=None))
        await db.delete(row)
        await record_audit(
            db,
            owner.actor,
            "pool.delete",
            "pool",
            pool_id,
            clock=ctx.clock,
            details={"name": row.name, "detached_credentials": int(detached)},
        )
    return Ok()


class MembershipResult(BaseModel):
    pool: PoolOut
    changed: list[str]


@router.post("/{pool_id}/credentials", response_model=MembershipResult)
async def attach(pool_id: str, body: Membership, ctx: Ctx, db: DB, owner: Principal) -> MembershipResult:
    """Attach credentials (same provider as the pool). A credential belongs to at most one pool."""
    async with write_tx(db):
        pool = await get_or_404(db, QuotaPool, pool_id, "pool")
        rows = (
            (await db.execute(select(Credential).where(Credential.id.in_(body.credential_ids))))
            .scalars()
            .all()
        )
        found = {r.id: r for r in rows}
        missing = sorted(set(body.credential_ids) - set(found))
        if missing:
            raise invalid(f"unknown credential(s): {', '.join(missing)}", param="credential_ids")
        wrong = [r.id for r in rows if r.provider_slug != pool.provider_slug]
        if wrong:
            raise invalid(
                f"credential(s) {', '.join(wrong)} belong to another provider", param="credential_ids"
            )
        changed = [r.id for r in rows if r.pool_id != pool.id]
        for r in rows:
            r.pool_id = pool.id
            r.updated_at = ctx.clock.now()
        if changed:
            await record_audit(
                db,
                owner.actor,
                "pool.attach",
                "pool",
                pool.id,
                clock=ctx.clock,
                details={"credential_ids": changed},
            )
        return MembershipResult(pool=await _out(db, pool), changed=changed)


@router.delete("/{pool_id}/credentials/{credential_id}", response_model=Ok)
async def detach(pool_id: str, credential_id: str, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    async with write_tx(db):
        await get_or_404(db, QuotaPool, pool_id, "pool")
        cred = await get_or_404(db, Credential, credential_id, "credential")
        if cred.pool_id != pool_id:
            raise invalid("credential is not in this pool", param="credential_id")
        cred.pool_id = None
        cred.updated_at = ctx.clock.now()
        await record_audit(
            db,
            owner.actor,
            "pool.detach",
            "pool",
            pool_id,
            clock=ctx.clock,
            details={"credential_id": credential_id},
        )
    return Ok()
