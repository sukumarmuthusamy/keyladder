"""Provider profiles (catalog) merged with owner configuration; custom OpenAI-compatible endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any, NoReturn

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from keyladder.api.admin.common import Ok, Slug, StrictModel
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import Credential, ProviderConfig
from keyladder.db.tx import write_tx
from keyladder.errors import conflict, invalid, not_found
from keyladder.services.audit import record_audit
from keyladder.services.providers import (
    ProfileInfo,
    ProviderConfigError,
    UnsafeBaseURLError,
    effective_base_url,
    missing_base_url_variables,
    try_load_profiles,
    upsert_provider_config,
    validate_custom_base_url,
)

router = APIRouter(prefix="/providers", tags=["providers"])


class ProviderOut(BaseModel):
    slug: str
    display_name: str
    source: str = Field(description="catalog | custom")
    enabled: bool
    configured: bool = Field(description="true when an owner override row exists")
    adapter: str | None
    base_url: str | None
    docs_url: str | None
    is_local: bool
    settings: dict[str, Any]
    credential_count: int
    updated_at: datetime | None
    anomaly: str | None = Field(default=None, description="set when stored configuration is being ignored")
    effective_base_url: str | None = Field(
        default=None,
        description="where requests are actually sent (profile URL, rendered template or a validated "
        "override); null while a required base URL variable is missing",
    )
    base_url_variables: list[str] = Field(
        default_factory=list,
        description="placeholders in the profile's base_url, set as settings.<name> (e.g. account_id)",
    )
    missing_variables: list[str] = Field(
        default_factory=list,
        description="base_url_variables that are unset or invalid: the provider is not dispatched to",
    )


class ProviderList(BaseModel):
    items: list[ProviderOut]
    catalog_available: bool
    catalog_error: str | None


class ProviderPatch(StrictModel):
    enabled: bool | None = None
    display_name: str | None = Field(default=None, max_length=128)
    settings: dict[str, Any] | None = None
    base_url: str | None = Field(default=None, max_length=2048, description="custom providers only")
    is_local: bool | None = Field(default=None, description="custom providers only")


class CustomProviderCreate(StrictModel):
    slug: Slug
    display_name: str = Field(min_length=1, max_length=128)
    base_url: str = Field(max_length=2048)
    is_local: bool = False
    enabled: bool = True
    settings: dict[str, Any] = Field(default_factory=dict)


def _anomaly(profile: ProfileInfo, cfg: ProviderConfig | None) -> str | None:
    if cfg is None:
        return None
    if cfg.is_custom:
        return (
            f"ignored custom base_url override ({cfg.base_url}); delete it with "
            f"DELETE /admin/api/providers/{profile.slug}"
        )
    override = (cfg.settings or {}).get("base_url")
    if override is None:
        return None
    if not profile.base_url_overridable:
        return f"ignored settings.base_url ({override!r}): this provider does not allow an override"
    try:
        validate_custom_base_url(str(override), is_local=profile.is_local)
    except UnsafeBaseURLError as exc:
        return f"stored settings.base_url ({override!r}) fails validation: {exc}; dispatch re-checks it"
    return None


async def _provider_list(db: DB) -> ProviderList:
    profiles, error = try_load_profiles()
    configs = {c.provider_slug: c for c in (await db.execute(select(ProviderConfig))).scalars()}
    count_rows = await db.execute(
        select(Credential.provider_slug, func.count()).group_by(Credential.provider_slug)
    )
    counts: dict[str, int] = {slug: int(n) for slug, n in count_rows}
    items: list[ProviderOut] = []
    seen: set[str] = set()
    for p in profiles:
        cfg = configs.get(p.slug)
        seen.add(p.slug)
        items.append(
            ProviderOut(
                slug=p.slug,
                display_name=(cfg.display_name if cfg and cfg.display_name else p.display_name),
                source="catalog",
                enabled=cfg.enabled if cfg else True,
                configured=cfg is not None,
                adapter=p.adapter,
                base_url=p.base_url,
                docs_url=p.docs_url,
                is_local=p.is_local,
                settings=cfg.settings if cfg else {},
                credential_count=int(counts.get(p.slug, 0)),
                updated_at=cfg.updated_at if cfg else None,
                anomaly=_anomaly(p, cfg),
                effective_base_url=effective_base_url(p, cfg),
                base_url_variables=list(p.base_url_variables),
                missing_variables=list(missing_base_url_variables(p, cfg)),
            )
        )
    for slug, cfg in sorted(configs.items()):
        if slug in seen:
            continue
        items.append(
            ProviderOut(
                slug=slug,
                display_name=cfg.display_name or slug,
                source="custom" if cfg.is_custom else "catalog",
                enabled=cfg.enabled,
                configured=True,
                adapter="openai_compat" if cfg.is_custom else None,
                base_url=cfg.base_url,
                docs_url=None,
                is_local=cfg.is_local,
                settings=cfg.settings,
                credential_count=int(counts.get(slug, 0)),
                updated_at=cfg.updated_at,
                effective_base_url=effective_base_url(None, cfg),
            )
        )
    return ProviderList(items=items, catalog_available=error is None, catalog_error=error)


@router.get("", response_model=ProviderList)
async def list_providers(db: DB, _: Principal) -> ProviderList:
    return await _provider_list(db)


def _raise(exc: ProviderConfigError) -> NoReturn:
    if exc.kind == "conflict":
        raise conflict(str(exc)) from exc
    if exc.kind == "not_found":
        raise not_found("provider") from exc
    raise invalid(str(exc), param=exc.param) from exc


@router.post("/custom", response_model=ProviderOut, status_code=201)
async def create_custom_provider(
    body: CustomProviderCreate, ctx: Ctx, db: DB, owner: Principal
) -> ProviderOut:
    """Register an owner-trusted OpenAI-compatible endpoint (private addresses need is_local=true)."""
    async with write_tx(db):
        try:
            result = await upsert_provider_config(
                db,
                body.slug,
                body.model_dump(exclude={"slug"}),
                clock=ctx.clock,
                custom=True,
                must_create=True,
            )
        except ProviderConfigError as exc:
            _raise(exc)
        await record_audit(
            db,
            owner.actor,
            "provider.create_custom",
            "provider",
            body.slug,
            clock=ctx.clock,
            details={"base_url": result.row.base_url, "is_local": result.row.is_local},
        )
        listing = await _provider_list(db)
    return next(p for p in listing.items if p.slug == body.slug)


@router.patch("/{slug}", response_model=ProviderOut)
async def patch_provider(slug: str, body: ProviderPatch, ctx: Ctx, db: DB, owner: Principal) -> ProviderOut:
    async with write_tx(db):
        try:
            result = await upsert_provider_config(
                db, slug, body.model_dump(exclude_unset=True), clock=ctx.clock
            )
        except ProviderConfigError as exc:
            _raise(exc)
        if result.changes:
            await record_audit(
                db,
                owner.actor,
                "provider.update",
                "provider",
                slug,
                clock=ctx.clock,
                details={"changes": result.changes},
            )
        listing = await _provider_list(db)
    return next(p for p in listing.items if p.slug == slug)


@router.delete("/{slug}", response_model=Ok)
async def delete_custom_provider(slug: str, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    """Delete a custom provider (refused while credentials use it). Built-in profiles cannot be deleted."""
    async with write_tx(db):
        cfg = (
            await db.execute(select(ProviderConfig).where(ProviderConfig.provider_slug == slug))
        ).scalar_one_or_none()
        if cfg is None or not cfg.is_custom:
            raise not_found("custom provider")
        profiles, _ = try_load_profiles()
        # A custom row on a built-in slug is an invalid override: removing it restores the catalog profile,
        # so the provider's own credentials do not block it.
        if slug not in {p.slug for p in profiles}:
            used = (
                await db.execute(
                    select(func.count()).select_from(Credential).where(Credential.provider_slug == slug)
                )
            ).scalar_one()
            if used:
                raise conflict(f"{used} credential(s) still use this provider")
        await db.delete(cfg)
        await record_audit(db, owner.actor, "provider.delete_custom", "provider", slug, clock=ctx.clock)
    return Ok()
