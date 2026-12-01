"""Virtual (gateway) keys. The plaintext token is returned exactly once, on create or rotate."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field, computed_field
from sqlalchemy import select

from keyladder.api.admin.common import (
    LimitParam,
    OffsetParam,
    OutModel,
    Page,
    RouteName,
    StrictModel,
    get_or_404,
    paginate,
)
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import Project, VirtualKey
from keyladder.db.tx import write_tx
from keyladder.errors import conflict, invalid
from keyladder.ids import new_ulid
from keyladder.routing.config import MAX_COST_CEILING_MICRO_USD
from keyladder.security.virtual_keys import generate_token, masked
from keyladder.services.audit import changed_fields, record_audit

router = APIRouter(prefix="/keys", tags=["keys"])

MAX_GRACE = timedelta(days=7)

#: ``/v1`` endpoints a key can be scoped to (``keyladder.services.inference_runtime.KEY_ENDPOINTS``).
KeyEndpoint = Literal["chat", "messages", "embeddings", "models"]
_ENDPOINTS_HELP = 'null = all; e.g. ["embeddings"] for an embeddings-only key'
_COST_HELP = "per-request cost ceiling in micro-USD (estimated maximum cost); null = none"


class KeyCreate(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    project_id: str
    allowed_routes: list[RouteName] | None = Field(default=None, description="null = inherit project")
    allowed_models: list[str] | None = Field(default=None, description="null = no extra restriction")
    allowed_endpoints: list[KeyEndpoint] | None = Field(default=None, description=_ENDPOINTS_HELP)
    max_cost_micro_usd: int | None = Field(
        default=None, ge=0, le=MAX_COST_CEILING_MICRO_USD, description=_COST_HELP
    )
    may_use_reserve: bool = False
    expires_at: datetime | None = None


class KeyUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    allowed_routes: list[RouteName] | None = None
    allowed_models: list[str] | None = None
    allowed_endpoints: list[KeyEndpoint] | None = Field(default=None, description=_ENDPOINTS_HELP)
    max_cost_micro_usd: int | None = Field(
        default=None, ge=0, le=MAX_COST_CEILING_MICRO_USD, description=_COST_HELP
    )
    may_use_reserve: bool | None = None
    expires_at: datetime | None = None


class KeyRotate(StrictModel):
    grace_seconds: int = Field(
        default=0, ge=0, le=int(MAX_GRACE.total_seconds()), description="keep the old token valid this long"
    )


class KeyOut(OutModel):
    id: str
    public_id: str
    name: str
    project_id: str
    allowed_routes: list[str] | None
    allowed_models: list[str] | None
    allowed_endpoints: list[str] | None = None
    max_cost_micro_usd: int | None = None
    may_use_reserve: bool
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    rotated_at: datetime | None
    previous_valid_until: datetime | None
    created_at: datetime
    updated_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def masked_token(self) -> str:
        return masked(self.public_id)


class KeyWithToken(BaseModel):
    key: KeyOut
    token: str = Field(description="shown once; store it now")


_FIELDS = (
    "name",
    "allowed_routes",
    "allowed_models",
    "allowed_endpoints",
    "max_cost_micro_usd",
    "may_use_reserve",
    "expires_at",
)


def _endpoints(values: Sequence[str] | None) -> list[str] | None:
    """De-duplicated, in a stable order (``null`` stays ``null`` = every endpoint)."""
    if values is None:
        return None
    order = ("chat", "messages", "embeddings", "models")
    return [e for e in order if e in set(values)]


@router.get("", response_model=Page[KeyOut])
async def list_keys(
    db: DB,
    _: Principal,
    limit: LimitParam = 100,
    offset: OffsetParam = 0,
    project_id: str | None = Query(None),
    include_revoked: bool = Query(False),
) -> Page[KeyOut]:
    stmt = select(VirtualKey).order_by(VirtualKey.created_at.desc(), VirtualKey.id)
    if project_id is not None:
        stmt = stmt.where(VirtualKey.project_id == project_id)
    if not include_revoked:
        stmt = stmt.where(VirtualKey.revoked_at.is_(None))
    rows, total = await paginate(db, stmt, limit=limit, offset=offset)
    return Page(items=[KeyOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)


@router.post("", response_model=KeyWithToken, status_code=201)
async def create_key(body: KeyCreate, ctx: Ctx, db: DB, owner: Principal) -> KeyWithToken:
    now = ctx.clock.now()
    if body.expires_at is not None and body.expires_at <= now:
        raise invalid("expires_at must be in the future", param="expires_at")
    async with write_tx(db):
        project = await db.get(Project, body.project_id)
        if project is None:
            raise invalid("unknown project", param="project_id")
        for _attempt in range(5):
            generated = generate_token()
            if not (
                await db.execute(select(VirtualKey.id).where(VirtualKey.public_id == generated.public_id))
            ).first():
                break
        else:  # pragma: no cover - 36^10 id space
            raise conflict("could not allocate a key id; retry")
        row = VirtualKey(
            id=new_ulid(ctx.clock),
            public_id=generated.public_id,
            token_digest=generated.digest,
            created_at=now,
            updated_at=now,
            **{
                **body.model_dump(),
                "allowed_endpoints": _endpoints(body.allowed_endpoints),
            },
        )
        db.add(row)
        await db.flush()
        await record_audit(
            db,
            owner.actor,
            "key.create",
            "virtual_key",
            row.id,
            clock=ctx.clock,
            details={"public_id": row.public_id, "project_id": row.project_id, "name": row.name},
        )
    return KeyWithToken(key=KeyOut.model_validate(row), token=generated.token)


@router.get("/{key_id}", response_model=KeyOut)
async def get_key(key_id: str, db: DB, _: Principal) -> KeyOut:
    return KeyOut.model_validate(await get_or_404(db, VirtualKey, key_id, "key"))


@router.patch("/{key_id}", response_model=KeyOut)
async def update_key(key_id: str, body: KeyUpdate, ctx: Ctx, db: DB, owner: Principal) -> KeyOut:
    async with write_tx(db):
        row = await get_or_404(db, VirtualKey, key_id, "key")
        if row.revoked_at is not None:
            raise conflict("revoked keys cannot be changed")
        before: dict[str, Any] = {f: getattr(row, f) for f in _FIELDS}
        for key, value in body.model_dump(exclude_unset=True).items():
            if value is None and key in ("name", "may_use_reserve"):
                continue
            if key == "allowed_endpoints":
                value = _endpoints(value)
            setattr(row, key, value)
        changes = changed_fields(before, {f: getattr(row, f) for f in _FIELDS})
        if changes:
            row.updated_at = ctx.clock.now()
            await record_audit(
                db,
                owner.actor,
                "key.update",
                "virtual_key",
                row.id,
                clock=ctx.clock,
                details={"changes": changes},
            )
    return KeyOut.model_validate(row)


@router.post("/{key_id}/revoke", response_model=KeyOut)
async def revoke_key(key_id: str, ctx: Ctx, db: DB, owner: Principal) -> KeyOut:
    """Revoke immediately (also ends any rotation grace period)."""
    async with write_tx(db):
        row = await get_or_404(db, VirtualKey, key_id, "key")
        if row.revoked_at is None:
            now = ctx.clock.now()
            row.revoked_at = now
            row.previous_token_digest = None
            row.previous_valid_until = None
            row.updated_at = now
            await record_audit(
                db,
                owner.actor,
                "key.revoke",
                "virtual_key",
                row.id,
                clock=ctx.clock,
                details={"public_id": row.public_id},
            )
    return KeyOut.model_validate(row)


@router.post("/{key_id}/rotate", response_model=KeyWithToken)
async def rotate_key(key_id: str, body: KeyRotate, ctx: Ctx, db: DB, owner: Principal) -> KeyWithToken:
    """Issue a new token for the same key id; the old token stays valid for ``grace_seconds``."""
    async with write_tx(db):
        row = await get_or_404(db, VirtualKey, key_id, "key")
        if row.revoked_at is not None:
            raise conflict("revoked keys cannot be rotated")
        now = ctx.clock.now()
        generated = generate_token(row.public_id)
        if body.grace_seconds > 0:
            row.previous_token_digest = row.token_digest
            row.previous_valid_until = now + timedelta(seconds=body.grace_seconds)
        else:
            row.previous_token_digest = None
            row.previous_valid_until = None
        row.token_digest = generated.digest
        row.rotated_at = now
        row.updated_at = now
        await record_audit(
            db,
            owner.actor,
            "key.rotate",
            "virtual_key",
            row.id,
            clock=ctx.clock,
            details={"public_id": row.public_id, "grace_seconds": body.grace_seconds},
        )
    return KeyWithToken(key=KeyOut.model_validate(row), token=generated.token)
