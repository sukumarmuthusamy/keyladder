"""Model registry: list/filter, owner overrides, manual models."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from keyladder.api.admin.common import (
    LimitParam,
    OffsetParam,
    Ok,
    Page,
    Slug,
    StrictModel,
    get_or_404,
    paginate,
)
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import ModelEntry
from keyladder.db.tx import write_tx
from keyladder.errors import conflict, invalid
from keyladder.ids import new_ulid
from keyladder.services.audit import record_audit
from keyladder.services.models import CAPABILITY_STATES, effective_model
from keyladder.services.providers import provider_exists

router = APIRouter(prefix="/models", tags=["models"])

CapabilityState = Literal["verified", "documented", "inferred", "unknown", "unsupported"]
Lifecycle = Literal["active", "deprecated", "retired"]


class CapabilityIn(StrictModel):
    state: CapabilityState
    source: str = Field(min_length=1, max_length=200)
    checked_at: datetime | None = None


class PricingIn(StrictModel):
    input_micro_usd_per_mtok: int = Field(ge=0)
    output_micro_usd_per_mtok: int = Field(ge=0)
    source: str = Field(min_length=1, max_length=200, description="where the price comes from (required)")
    checked_at: datetime | None = None


class ModelOverrides(StrictModel):
    """Owner overrides; a field set to null removes that override."""

    display_name: str | None = Field(default=None, max_length=256)
    context_window: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    free_tier: bool | None = None
    lifecycle: Lifecycle | None = None
    pricing: PricingIn | None = None
    capabilities: dict[str, CapabilityIn] | None = None

    @field_validator("capabilities")
    @classmethod
    def _names(cls, value: dict[str, CapabilityIn] | None) -> dict[str, CapabilityIn] | None:
        for name in value or {}:
            if not name or len(name) > 64:
                raise ValueError("capability names must be 1-64 characters")
        return value


class ModelPatch(StrictModel):
    enabled: bool | None = None
    quality_tier: int | None = Field(default=None, ge=0, le=100)
    overrides: ModelOverrides | None = None


class ModelCreate(StrictModel):
    provider_slug: Slug
    model_id: str = Field(min_length=1, max_length=256)
    display_name: str | None = Field(default=None, max_length=256)
    enabled: bool = True
    context_window: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    capabilities: dict[str, CapabilityIn] = Field(default_factory=dict)
    pricing: PricingIn | None = None
    free_tier: bool | None = None
    quality_tier: int | None = Field(default=None, ge=0, le=100)


class ModelOut(BaseModel):
    id: str
    provider_slug: str
    model_id: str
    origin: str
    catalog_version: str | None
    enabled: bool
    quality_tier: int | None
    effective: dict[str, Any] = Field(description="values routing uses (overrides applied)")
    catalog: dict[str, Any] = Field(description="catalog/discovered values before overrides")
    overrides: dict[str, Any]
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, row: ModelEntry) -> ModelOut:
        return cls(
            id=row.id,
            provider_slug=row.provider_slug,
            model_id=row.model_id,
            origin=row.origin,
            catalog_version=row.catalog_version,
            enabled=row.enabled,
            quality_tier=row.quality_tier,
            effective=effective_model(row),
            catalog={
                "display_name": row.display_name,
                "context_window": row.context_window,
                "max_output_tokens": row.max_output_tokens,
                "capabilities": row.capabilities,
                "pricing": row.pricing,
                "free_tier": row.free_tier,
                "lifecycle": row.lifecycle,
            },
            overrides=row.overrides or {},
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


@router.get("", response_model=Page[ModelOut])
async def list_models(
    db: DB,
    _: Principal,
    limit: LimitParam = 100,
    offset: OffsetParam = 0,
    provider: str | None = Query(None),
    enabled: bool | None = Query(None),
    lifecycle: Lifecycle | None = Query(None),
    origin: Literal["catalog", "discovered", "manual"] | None = Query(None),
    free_tier: bool | None = Query(None),
    q: str | None = Query(None, max_length=100, description="substring of the upstream model id"),
) -> Page[ModelOut]:
    stmt = select(ModelEntry).order_by(ModelEntry.provider_slug, ModelEntry.model_id)
    if provider is not None:
        stmt = stmt.where(ModelEntry.provider_slug == provider)
    if enabled is not None:
        stmt = stmt.where(ModelEntry.enabled == enabled)
    if lifecycle is not None:
        stmt = stmt.where(ModelEntry.lifecycle == lifecycle)
    if origin is not None:
        stmt = stmt.where(ModelEntry.origin == origin)
    if free_tier is not None:
        stmt = stmt.where(ModelEntry.free_tier == free_tier)
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(func.lower(ModelEntry.model_id).like(f"%{escaped.lower()}%", escape="\\"))
    rows, total = await paginate(db, stmt, limit=limit, offset=offset)
    return Page(items=[ModelOut.of(r) for r in rows], total=total, limit=limit, offset=offset)


@router.post("", response_model=ModelOut, status_code=201)
async def create_model(body: ModelCreate, ctx: Ctx, db: DB, owner: Principal) -> ModelOut:
    """Add a model manually (``origin = manual``)."""
    async with write_tx(db):
        if not await provider_exists(db, body.provider_slug):
            raise invalid(f"unknown provider {body.provider_slug!r}", param="provider_slug")
        clash = await db.execute(
            select(ModelEntry.id).where(
                ModelEntry.provider_slug == body.provider_slug, ModelEntry.model_id == body.model_id
            )
        )
        if clash.first():
            raise conflict("model already exists for this provider")
        now = ctx.clock.now()
        data = body.model_dump(mode="json")
        row = ModelEntry(
            id=new_ulid(ctx.clock),
            provider_slug=body.provider_slug,
            model_id=body.model_id,
            display_name=body.display_name,
            enabled=body.enabled,
            context_window=body.context_window,
            max_output_tokens=body.max_output_tokens,
            capabilities=data["capabilities"],
            pricing=data["pricing"],
            free_tier=body.free_tier,
            quality_tier=body.quality_tier,
            lifecycle="active",
            origin="manual",
            overrides={},
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        await db.flush()
        await record_audit(
            db,
            owner.actor,
            "model.create",
            "model",
            row.id,
            clock=ctx.clock,
            details={"provider_slug": row.provider_slug, "model_id": row.model_id},
        )
    return ModelOut.of(row)


@router.get("/{model_id}", response_model=ModelOut)
async def get_model(model_id: str, db: DB, _: Principal) -> ModelOut:
    return ModelOut.of(await get_or_404(db, ModelEntry, model_id, "model"))


@router.patch("/{model_id}", response_model=ModelOut)
async def patch_model(model_id: str, body: ModelPatch, ctx: Ctx, db: DB, owner: Principal) -> ModelOut:
    async with write_tx(db):
        row = await get_or_404(db, ModelEntry, model_id, "model")
        audit: dict[str, Any] = {}
        if body.enabled is not None and body.enabled != row.enabled:
            audit["enabled"] = {"from": row.enabled, "to": body.enabled}
            row.enabled = body.enabled
        if "quality_tier" in body.model_fields_set and body.quality_tier != row.quality_tier:
            audit["quality_tier"] = {"from": row.quality_tier, "to": body.quality_tier}
            row.quality_tier = body.quality_tier
        if body.overrides is not None:
            overrides = dict(row.overrides or {})
            data = body.overrides.model_dump(mode="json")
            for field in body.overrides.model_fields_set:
                value = data[field]
                if value is None:
                    overrides.pop(field, None)
                elif field == "capabilities":
                    merged = dict(overrides.get("capabilities") or {})
                    merged.update(value)
                    overrides["capabilities"] = merged
                else:
                    overrides[field] = value
            if overrides != (row.overrides or {}):
                audit["overrides"] = {"from": row.overrides, "to": overrides}
                row.overrides = overrides
        if audit:
            row.updated_at = ctx.clock.now()
            await record_audit(
                db, owner.actor, "model.update", "model", row.id, clock=ctx.clock, details={"changes": audit}
            )
    return ModelOut.of(row)


@router.delete("/{model_id}", response_model=Ok)
async def delete_model(model_id: str, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    """Delete a manual model. Catalog models cannot be deleted (disable them instead)."""
    async with write_tx(db):
        row = await get_or_404(db, ModelEntry, model_id, "model")
        if row.origin == "catalog":
            raise conflict("catalog models cannot be deleted; disable the model instead")
        await db.delete(row)
        await record_audit(
            db,
            owner.actor,
            "model.delete",
            "model",
            model_id,
            clock=ctx.clock,
            details={"provider_slug": row.provider_slug, "model_id": row.model_id},
        )
    return Ok()


__all__ = ["CAPABILITY_STATES", "router"]
