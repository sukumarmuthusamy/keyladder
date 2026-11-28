"""Declarative configuration: YAML export and ``keyladder apply``.

The document contains only non-secret configuration. Objects are matched by their natural key (project
slug, pool name, credential provider+name, model provider+model_id, route name, limit name, provider slug),
and only the fields present in the document are applied, so ``apply`` is idempotent and a partial document
only touches what it names. Nothing is deleted unless ``prune`` is set (projects, pools, credentials,
routes and limits not named in the document are then removed).

Credential secrets may only appear as environment references (``secret: ${ENV_VAR}``); a literal value is
rejected. A secret is required to create a credential; for an existing one it is rotated only if its
fingerprint differs. Virtual keys are not part of the document (they are secrets; create them via the API).

References are portable: credentials name their pool by name and allowed projects by slug, credential model
assignments use upstream model ids, and limit scopes use slugs/names (``provider/name`` for credentials,
``provider/model_id`` for models, the public id for keys).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.clock import Clock
from keyladder.db.models import (
    Credential,
    CredentialModel,
    Limit,
    ModelEntry,
    Project,
    ProviderConfig,
    QuotaPool,
    Route,
    RouteVersion,
    VirtualKey,
)
from keyladder.errors import GatewayError, invalid
from keyladder.ids import new_ulid
from keyladder.security.crypto import MasterKey, secret_fingerprint
from keyladder.services import app_settings
from keyladder.services import credentials as creds
from keyladder.services.audit import Actor, record_audit
from keyladder.services.env_import import note_credential_deleted
from keyladder.services.limits import LimitShape, validate_limit_shape
from keyladder.services.providers import (
    SLUG_RE,
    ProviderConfigError,
    known_provider_slugs,
    upsert_provider_config,
)
from keyladder.services.route_config import RouteConfigError, validate_route_config

DOC_VERSION = 1
_ENV_REF = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


class _Doc(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProviderDoc(_Doc):
    slug: str
    enabled: bool = True
    custom: bool = False
    display_name: str | None = None
    base_url: str | None = None
    is_local: bool = False
    settings: dict[str, Any] = Field(default_factory=dict)


class PoolDoc(_Doc):
    name: str
    provider: str
    description: str = ""


class ProjectDoc(_Doc):
    slug: str
    name: str | None = None
    description: str = ""
    default_route: str | None = None
    allowed_routes: list[str] | None = None
    may_use_reserve: bool = False
    enabled: bool = True


class CredentialModelDoc(_Doc):
    model: str
    rank: int = 0
    enabled: bool = True


class CredentialDoc(_Doc):
    provider: str
    name: str
    secret: str | None = None
    priority: int = 100
    enabled: bool = True
    pool: str | None = None
    allowed_projects: list[str] | None = None
    paid_allowed: bool = False
    max_concurrency: int | None = Field(default=None, gt=0)
    expires_at: datetime | None = None
    rotation_note: str | None = None
    models: list[CredentialModelDoc] | None = None


class ModelDoc(_Doc):
    provider: str
    model_id: str
    display_name: str | None = None
    enabled: bool = True
    context_window: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    quality_tier: int | None = None
    free_tier: bool | None = None
    lifecycle: Literal["active", "deprecated", "retired"] = "active"
    pricing: dict[str, Any] | None = None
    overrides: dict[str, Any] = Field(default_factory=dict)


class RouteDoc(_Doc):
    name: str
    description: str = ""
    enabled: bool = True
    config: dict[str, Any]


class LimitDoc(_Doc):
    name: str
    description: str = ""
    scope_type: str
    scope: str | None = None
    metric: str
    window_kind: str
    window_seconds: int | None = None
    timezone: str = "UTC"
    reset_offset_minutes: int = 0
    cap: int
    reserve: int = 0
    enabled: bool = True
    source: Literal["user", "provider"] = "user"


class ConfigDoc(_Doc):
    version: int = DOC_VERSION
    settings: dict[str, Any] | None = None
    providers: list[ProviderDoc] = Field(default_factory=list)
    pools: list[PoolDoc] = Field(default_factory=list)
    projects: list[ProjectDoc] = Field(default_factory=list)
    models: list[ModelDoc] = Field(default_factory=list)
    credentials: list[CredentialDoc] = Field(default_factory=list)
    routes: list[RouteDoc] = Field(default_factory=list)
    limits: list[LimitDoc] = Field(default_factory=list)


Action = Literal["create", "update", "unchanged", "delete"]


@dataclass(frozen=True)
class Change:
    kind: str
    name: str
    action: Action
    fields: tuple[str, ...] = ()
    secret_ref: str | None = None
    effective_base_url: str | None = None


@dataclass
class ApplyResult:
    changes: list[Change] = field(default_factory=list)
    dry_run: bool = False
    warnings: list[str] = field(default_factory=list)

    def add(
        self,
        kind: str,
        name: str,
        action: Action,
        fields: tuple[str, ...] = (),
        secret_ref: str | None = None,
        effective_base_url: str | None = None,
    ) -> None:
        self.changes.append(Change(kind, name, action, fields, secret_ref, effective_base_url))

    @property
    def secret_refs(self) -> list[tuple[str, str]]:
        """``(credential, VARIABLE)`` for every environment variable the document reads."""
        return [(c.name, c.secret_ref) for c in self.changes if c.secret_ref]

    @property
    def changed(self) -> bool:
        return any(c.action != "unchanged" for c in self.changes)


class ConfigApplyError(GatewayError):
    def __init__(self, where: str, message: str) -> None:
        super().__init__("invalid_request", f"{where}: {message}", 400, param=where)


# --------------------------------------------------------------------------- parsing


def parse_document(text: str) -> ConfigDoc:
    try:
        raw = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise invalid(f"invalid YAML{where}") from exc
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise invalid("configuration document must be a mapping")
    try:
        doc = ConfigDoc.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first["loc"])
        raise invalid(f"{loc}: {first['msg']}", param=loc) from exc
    if doc.version != DOC_VERSION:
        raise invalid(f"unsupported document version {doc.version}")
    return doc


ALLOWED_SECRET_PREFIXES = ("KEYLADDER_SECRET_", "KEYLADDER_CREDENTIAL__")


def secret_ref_name(value: str, where: str) -> str:
    match = _ENV_REF.fullmatch(value.strip())
    if match is None:
        raise ConfigApplyError(
            where, "secrets must be environment references like ${KEYLADDER_SECRET_OPENAI}"
        )
    return match.group(1)


def env_ref_allowed(name: str, allowed_env: frozenset[str]) -> bool:
    """Only variables meant for Keyladder secrets may be read: ``KEYLADDER_SECRET_*``,
    ``KEYLADDER_CREDENTIAL__*`` or names the operator declared explicitly (``--allow-env NAME``).
    Keyladder's own settings (``KEYLADDER_MASTER_KEY``, ...) are never allowed."""
    upper = name.upper()
    if upper.startswith(ALLOWED_SECRET_PREFIXES):
        return True
    if upper.startswith("KEYLADDER_"):
        return False
    return name in allowed_env


def resolve_secret_ref(
    value: str, environ: Mapping[str, str], where: str, *, allowed_env: frozenset[str] = frozenset()
) -> str:
    name = secret_ref_name(value, where)
    if name.upper().startswith("KEYLADDER_") and not name.upper().startswith(ALLOWED_SECRET_PREFIXES):
        raise ConfigApplyError(
            where, f"{name} is a Keyladder setting and cannot be used as a credential secret"
        )
    if not env_ref_allowed(name, allowed_env):
        raise ConfigApplyError(
            where,
            f"environment variable {name} is not allowed; use a KEYLADDER_SECRET_* variable or declare it "
            f"explicitly (keyladder apply --allow-env {name})",
        )
    if name not in environ:
        raise ConfigApplyError(where, f"environment variable {name} is not set")
    try:
        return creds.validate_secret(environ[name])
    except creds.SecretFormatError as exc:
        raise ConfigApplyError(where, f"environment variable {name}: {exc}") from exc


# --------------------------------------------------------------------------- export


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", exclude_none=False)


async def export_document(db: AsyncSession) -> ConfigDoc:
    projects = (await db.execute(select(Project).order_by(Project.slug))).scalars().all()
    pools = (await db.execute(select(QuotaPool).order_by(QuotaPool.name))).scalars().all()
    providers = (
        (await db.execute(select(ProviderConfig).order_by(ProviderConfig.provider_slug))).scalars().all()
    )
    models = (
        await db.execute(select(ModelEntry).order_by(ModelEntry.provider_slug, ModelEntry.model_id))
    ).scalars()
    model_list = list(models)
    credentials = (
        (await db.execute(select(Credential).order_by(Credential.provider_slug, Credential.name)))
        .scalars()
        .all()
    )
    routes = (await db.execute(select(Route).order_by(Route.name))).scalars().all()
    limits = (await db.execute(select(Limit).order_by(Limit.name))).scalars().all()
    assignments = (await db.execute(select(CredentialModel))).scalars().all()

    project_slug = {p.id: p.slug for p in projects}
    pool_name = {p.id: p.name for p in pools}
    model_by_id = {m.id: m for m in model_list}
    cred_by_id = {c.id: c for c in credentials}
    keys = {k.id: k.public_id for k in (await db.execute(select(VirtualKey))).scalars()}
    per_cred: dict[str, list[CredentialModelDoc]] = {}
    for a in sorted(assignments, key=lambda a: (a.credential_id, a.rank, a.model_id)):
        m = model_by_id.get(a.model_id)
        if m is not None:
            per_cred.setdefault(a.credential_id, []).append(
                CredentialModelDoc(model=m.model_id, rank=a.rank, enabled=a.enabled)
            )

    def limit_scope(limit: Limit) -> str | None:
        sid = limit.scope_id
        if sid is None:
            return None
        if limit.scope_type == "project":
            return project_slug.get(sid, sid)
        if limit.scope_type == "pool":
            return pool_name.get(sid, sid)
        if limit.scope_type == "credential" and sid in cred_by_id:
            return f"{cred_by_id[sid].provider_slug}/{cred_by_id[sid].name}"
        if limit.scope_type == "model" and sid in model_by_id:
            return f"{model_by_id[sid].provider_slug}/{model_by_id[sid].model_id}"
        if limit.scope_type == "key":
            return keys.get(sid, sid)
        return sid

    route_docs = []
    for route in routes:
        version = await db.get(RouteVersion, route.current_version_id) if route.current_version_id else None
        route_docs.append(
            RouteDoc(
                name=route.name,
                description=route.description,
                enabled=route.enabled,
                config=version.config if version else {},
            )
        )
    return ConfigDoc(
        settings=await app_settings.get_all(db),
        providers=[
            ProviderDoc(
                slug=p.provider_slug,
                enabled=p.enabled,
                custom=p.is_custom,
                display_name=p.display_name,
                base_url=p.base_url,
                is_local=p.is_local,
                settings=p.settings,
            )
            for p in providers
        ],
        pools=[PoolDoc(name=p.name, provider=p.provider_slug, description=p.description) for p in pools],
        projects=[
            ProjectDoc(
                slug=p.slug,
                name=p.name,
                description=p.description,
                default_route=p.default_route,
                allowed_routes=p.allowed_routes,
                may_use_reserve=p.may_use_reserve,
                enabled=p.enabled,
            )
            for p in projects
        ],
        models=[
            ModelDoc(
                provider=m.provider_slug,
                model_id=m.model_id,
                display_name=m.display_name,
                enabled=m.enabled,
                context_window=m.context_window,
                max_output_tokens=m.max_output_tokens,
                quality_tier=m.quality_tier,
                free_tier=m.free_tier,
                lifecycle=m.lifecycle,
                pricing=m.pricing,
                overrides=m.overrides,
            )
            for m in model_list
        ],
        credentials=[
            CredentialDoc(
                provider=c.provider_slug,
                name=c.name,
                secret=None,
                priority=c.priority,
                enabled=c.enabled,
                pool=pool_name.get(c.pool_id) if c.pool_id else None,
                allowed_projects=(
                    [project_slug.get(pid, pid) for pid in c.allowed_project_ids]
                    if c.allowed_project_ids is not None
                    else None
                ),
                paid_allowed=c.paid_allowed,
                max_concurrency=c.max_concurrency,
                expires_at=c.expires_at,
                rotation_note=c.rotation_note,
                models=per_cred.get(c.id, []),
            )
            for c in credentials
        ],
        routes=route_docs,
        limits=[
            LimitDoc(
                name=lim.name,
                description=lim.description,
                scope_type=lim.scope_type,
                scope=limit_scope(lim),
                metric=lim.metric,
                window_kind=lim.window_kind,
                window_seconds=lim.window_seconds,
                timezone=lim.timezone,
                reset_offset_minutes=lim.reset_offset_minutes,
                cap=lim.cap,
                reserve=lim.reserve,
                enabled=lim.enabled,
                source=lim.source,
            )
            for lim in limits
        ],
    )


def render_yaml(doc: ConfigDoc) -> str:
    data = _dump(doc)
    for cred in data.get("credentials", []):
        cred.pop("secret", None)
    header = (
        "# Keyladder configuration export (non-secret).\n"
        "# Apply with: keyladder apply FILE   (add secrets as `secret: ${ENV_VAR}` references)\n"
    )
    return header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


# --------------------------------------------------------------------------- apply


def _update(row: Any, values: dict[str, Any]) -> tuple[str, ...]:
    changed = []
    for key, value in values.items():
        if getattr(row, key) != value:
            setattr(row, key, value)
            changed.append(key)
    return tuple(changed)


@dataclass
class _Apply:
    db: AsyncSession
    master: MasterKey
    clock: Clock
    environ: Mapping[str, str]
    result: ApplyResult
    actor: Actor
    allowed_env: frozenset[str] = frozenset()
    confirm_paid_usage: bool = False
    custom_created: set[str] = field(default_factory=set)

    @property
    def now(self) -> datetime:
        return self.clock.now()

    async def settings(self, values: dict[str, Any]) -> None:
        try:
            changes = await app_settings.apply_settings(
                self.db,
                values,
                actor=self.actor,
                clock=self.clock,
                confirm_paid_usage=self.confirm_paid_usage,
            )
        except app_settings.PaidUsageConfirmationRequired as exc:
            raise ConfigApplyError(
                "settings.paid_usage_enabled",
                "turning paid usage on requires explicit confirmation "
                "(confirm_paid_usage=true / keyladder apply --confirm-paid-usage)",
            ) from exc
        except app_settings.SettingError as exc:
            raise ConfigApplyError(f"settings.{exc.key}", str(exc)) from exc
        for key in values:
            self.result.add("setting", key, "update" if key in changes else "unchanged")

    async def providers(self, docs: list[ProviderDoc]) -> None:
        for i, doc in enumerate(docs):
            where = f"providers[{i}]"
            fields = doc.model_fields_set
            values = doc.model_dump(include=fields - {"slug", "custom"})
            try:
                outcome = await upsert_provider_config(
                    self.db,
                    doc.slug,
                    values,
                    clock=self.clock,
                    custom=doc.custom if "custom" in fields else None,
                )
            except ProviderConfigError as exc:
                raise ConfigApplyError(where, str(exc)) from exc
            if outcome.created and outcome.row.is_custom:
                self.custom_created.add(doc.slug)
            changed = tuple(outcome.changes)
            action: Action = "create" if outcome.created else ("update" if changed else "unchanged")
            url = outcome.changes.get("effective_base_url", {}).get("to")
            self.result.add("provider", doc.slug, action, changed, effective_base_url=url)
        await self.db.flush()

    async def pools(self, docs: list[PoolDoc], known: set[str] | None) -> None:
        for i, doc in enumerate(docs):
            if known is not None and doc.provider not in known:
                raise ConfigApplyError(f"pools[{i}]", f"unknown provider {doc.provider!r}")
            values = {
                "provider_slug": doc.provider,
                **doc.model_dump(include=doc.model_fields_set & {"description"}),
            }
            row = (
                await self.db.execute(select(QuotaPool).where(QuotaPool.name == doc.name))
            ).scalar_one_or_none()
            if row is None:
                row = QuotaPool(
                    id=new_ulid(self.clock),
                    name=doc.name,
                    description="",
                    created_at=self.now,
                    updated_at=self.now,
                )
                self.db.add(row)
                _update(row, values)
                self.result.add("pool", doc.name, "create")
            else:
                changed = _update(row, values)
                if changed:
                    row.updated_at = self.now
                self.result.add("pool", doc.name, "update" if changed else "unchanged", changed)
        await self.db.flush()

    async def projects(self, docs: list[ProjectDoc]) -> None:
        for i, doc in enumerate(docs):
            if not SLUG_RE.fullmatch(doc.slug):
                raise ConfigApplyError(f"projects[{i}]", "invalid project slug")
            values = doc.model_dump(include=doc.model_fields_set - {"slug"})
            row = (
                await self.db.execute(select(Project).where(Project.slug == doc.slug))
            ).scalar_one_or_none()
            if row is None:
                row = Project(
                    id=new_ulid(self.clock),
                    slug=doc.slug,
                    name=doc.name or doc.slug,
                    description="",
                    created_at=self.now,
                    updated_at=self.now,
                )
                self.db.add(row)
                _update(row, values)
                self.result.add("project", doc.slug, "create")
            else:
                changed = _update(row, values)
                if changed:
                    row.updated_at = self.now
                self.result.add("project", doc.slug, "update" if changed else "unchanged", changed)
        await self.db.flush()

    async def models(self, docs: list[ModelDoc]) -> None:
        for doc in docs:
            values = doc.model_dump(include=doc.model_fields_set - {"provider", "model_id"})
            row = (
                await self.db.execute(
                    select(ModelEntry).where(
                        ModelEntry.provider_slug == doc.provider, ModelEntry.model_id == doc.model_id
                    )
                )
            ).scalar_one_or_none()
            name = f"{doc.provider}/{doc.model_id}"
            if row is None:
                row = ModelEntry(
                    id=new_ulid(self.clock),
                    provider_slug=doc.provider,
                    model_id=doc.model_id,
                    origin="manual",
                    capabilities={},
                    overrides={},
                    lifecycle="active",
                    created_at=self.now,
                    updated_at=self.now,
                )
                self.db.add(row)
                _update(row, values)
                self.result.add("model", name, "create")
            else:
                changed = _update(row, values)
                if changed:
                    row.updated_at = self.now
                self.result.add("model", name, "update" if changed else "unchanged", changed)
        await self.db.flush()

    async def credentials(self, docs: list[CredentialDoc], known: set[str] | None) -> None:
        pools = {p.name: p.id for p in (await self.db.execute(select(QuotaPool))).scalars()}
        projects = {p.slug: p.id for p in (await self.db.execute(select(Project))).scalars()}
        for i, doc in enumerate(docs):
            where = f"credentials[{i}]"
            if known is not None and doc.provider not in known:
                raise ConfigApplyError(where, f"unknown provider {doc.provider!r}")
            if not creds.NAME_RE.fullmatch(doc.name):
                raise ConfigApplyError(where, "invalid credential name")
            fields = doc.model_fields_set
            values = doc.model_dump(
                include=fields
                & {"priority", "enabled", "paid_allowed", "max_concurrency", "expires_at", "rotation_note"}
            )
            if "pool" in fields:
                if doc.pool is not None and doc.pool not in pools:
                    raise ConfigApplyError(where, f"unknown pool {doc.pool!r}")
                values["pool_id"] = pools[doc.pool] if doc.pool is not None else None
            if "allowed_projects" in fields:
                if doc.allowed_projects is None:
                    values["allowed_project_ids"] = None
                else:
                    missing = [s for s in doc.allowed_projects if s not in projects]
                    if missing:
                        raise ConfigApplyError(where, f"unknown project(s): {', '.join(missing)}")
                    values["allowed_project_ids"] = sorted(projects[s] for s in doc.allowed_projects)
            ref = secret_ref_name(doc.secret, f"{where}.secret") if doc.secret else None
            secret = (
                resolve_secret_ref(doc.secret, self.environ, f"{where}.secret", allowed_env=self.allowed_env)
                if doc.secret
                else None
            )
            name = f"{doc.provider}/{doc.name}"
            if ref and doc.provider in self.custom_created:
                self.result.warnings.append(
                    f"{name}: secret ${{{ref}}} will be sent to the custom provider {doc.provider!r} "
                    "created by this document; check its base_url"
                )
            row = (
                await self.db.execute(
                    select(Credential).where(
                        Credential.provider_slug == doc.provider, Credential.name == doc.name
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                if secret is None:
                    raise ConfigApplyError(where, "a secret reference is required to create a credential")
                row = creds.new_credential(
                    self.master, provider_slug=doc.provider, name=doc.name, secret=secret, clock=self.clock
                )
                _update(row, values)
                await creds.add_credential(self.db, row)
                action: Action = "create"
                changed: tuple[str, ...] = ()
            else:
                changed = _update(row, values)
                if secret is not None and row.secret_fingerprint != secret_fingerprint(self.master, secret):
                    creds.replace_secret(self.master, row, secret, clock=self.clock)
                    changed = (*changed, "secret")
                if changed:
                    row.updated_at = self.now
                action = "update" if changed else "unchanged"
            if doc.models is not None and await self._assign_models(row, doc.models, where):
                changed = (*changed, "models")
                action = "update" if action == "unchanged" else action
            self.result.add("credential", name, action, changed, ref)
        await self.db.flush()

    async def _assign_models(self, row: Credential, docs: list[CredentialModelDoc], where: str) -> bool:
        await self.db.flush()
        by_upstream = {
            m.model_id: m.id
            for m in (
                await self.db.execute(select(ModelEntry).where(ModelEntry.provider_slug == row.provider_slug))
            ).scalars()
        }
        wanted: dict[str, tuple[int, bool]] = {}
        for doc in docs:
            if doc.model not in by_upstream:
                raise ConfigApplyError(where, f"unknown model {row.provider_slug}/{doc.model}")
            wanted[by_upstream[doc.model]] = (doc.rank, doc.enabled)
        current = {
            a.model_id: a
            for a in (
                await self.db.execute(select(CredentialModel).where(CredentialModel.credential_id == row.id))
            ).scalars()
        }
        changed = False
        for model_id, assignment in current.items():
            if model_id not in wanted:
                await self.db.delete(assignment)
                changed = True
        for model_id, (rank, enabled) in wanted.items():
            existing = current.get(model_id)
            if existing is None:
                self.db.add(
                    CredentialModel(credential_id=row.id, model_id=model_id, rank=rank, enabled=enabled)
                )
                changed = True
            elif (existing.rank, existing.enabled) != (rank, enabled):
                existing.rank, existing.enabled = rank, enabled
                changed = True
        return changed

    async def routes(self, docs: list[RouteDoc], actor: Actor) -> None:
        for i, doc in enumerate(docs):
            try:
                config = validate_route_config(doc.config)
            except RouteConfigError as exc:
                raise ConfigApplyError(f"routes[{i}].config", str(exc)) from exc
            row = (await self.db.execute(select(Route).where(Route.name == doc.name))).scalar_one_or_none()
            values = doc.model_dump(include=doc.model_fields_set & {"description", "enabled"})
            if row is None:
                row = Route(
                    id=new_ulid(self.clock),
                    name=doc.name,
                    description="",
                    created_at=self.now,
                    updated_at=self.now,
                )
                self.db.add(row)
                _update(row, values)
                await self.db.flush()
                await add_route_version(self.db, row, config, comment="created by apply", clock=self.clock)
                self.result.add("route", doc.name, "create")
                continue
            changed = _update(row, values)
            current = (
                await self.db.get(RouteVersion, row.current_version_id) if row.current_version_id else None
            )
            if current is None or current.config != config:
                await add_route_version(self.db, row, config, comment="updated by apply", clock=self.clock)
                changed = (*changed, "config")
            if changed:
                row.updated_at = self.now
            self.result.add("route", doc.name, "update" if changed else "unchanged", changed)
        await self.db.flush()

    async def _resolve_scope(self, doc: LimitDoc, where: str) -> str | None:
        ref = doc.scope
        if doc.scope_type == "gateway":
            if ref is not None:
                raise ConfigApplyError(where, "gateway limits have no scope")
            return None
        if ref is None:
            raise ConfigApplyError(where, f"{doc.scope_type} limits need a scope")
        if doc.scope_type == "provider":
            return ref
        found: str | None = None
        if doc.scope_type == "project":
            found = (
                await self.db.execute(select(Project.id).where(Project.slug == ref))
            ).scalar_one_or_none()
        elif doc.scope_type == "pool":
            found = (
                await self.db.execute(select(QuotaPool.id).where(QuotaPool.name == ref))
            ).scalar_one_or_none()
        elif doc.scope_type == "key":
            found = (
                await self.db.execute(select(VirtualKey.id).where(VirtualKey.public_id == ref))
            ).scalar_one_or_none()
        elif doc.scope_type in ("credential", "model") and "/" in ref:
            provider, _, rest = ref.partition("/")
            if doc.scope_type == "credential":
                stmt = select(Credential.id).where(
                    Credential.provider_slug == provider, Credential.name == rest
                )
            else:
                stmt = select(ModelEntry.id).where(
                    ModelEntry.provider_slug == provider, ModelEntry.model_id == rest
                )
            found = (await self.db.execute(stmt)).scalar_one_or_none()
        if found is None:
            raise ConfigApplyError(where, f"{doc.scope_type} {ref!r} does not exist")
        return found

    async def limits(self, docs: list[LimitDoc], known: set[str] | None) -> None:
        for i, doc in enumerate(docs):
            where = f"limits[{i}]"
            scope_id = await self._resolve_scope(doc, where)
            if doc.scope_type == "provider" and known is not None and scope_id not in known:
                raise ConfigApplyError(where, f"unknown provider {scope_id!r}")
            shape = LimitShape(
                doc.scope_type,
                scope_id,
                doc.metric,
                doc.window_kind,
                doc.window_seconds,
                doc.timezone,
                doc.reset_offset_minutes,
                doc.cap,
                doc.reserve,
            )
            try:
                validate_limit_shape(shape)
            except GatewayError as exc:
                raise ConfigApplyError(where, exc.message) from exc
            values = doc.model_dump(exclude={"name", "scope"})
            values["scope_id"] = scope_id
            row = (await self.db.execute(select(Limit).where(Limit.name == doc.name))).scalar_one_or_none()
            if row is None:
                row = Limit(id=new_ulid(self.clock), name=doc.name, created_at=self.now, updated_at=self.now)
                self.db.add(row)
                _update(row, values)
                self.result.add("limit", doc.name, "create")
            else:
                changed = _update(row, values)
                if changed:
                    row.updated_at = self.now
                self.result.add("limit", doc.name, "update" if changed else "unchanged", changed)
        await self.db.flush()

    async def prune(self, doc: ConfigDoc) -> None:
        targets: list[tuple[str, Any, Any, set[Any]]] = [
            ("limit", Limit, Limit.name, {d.name for d in doc.limits}),
            ("route", Route, Route.name, {d.name for d in doc.routes}),
            ("credential", Credential, None, {(d.provider, d.name) for d in doc.credentials}),
            ("pool", QuotaPool, QuotaPool.name, {d.name for d in doc.pools}),
            ("project", Project, Project.slug, {d.slug for d in doc.projects}),
        ]
        for kind, model, column, keep in targets:
            for row in (await self.db.execute(select(model))).scalars().all():
                key = (row.provider_slug, row.name) if column is None else getattr(row, column.key)
                if key in keep:
                    continue
                label = f"{key[0]}/{key[1]}" if isinstance(key, tuple) else str(key)
                if kind == "project":
                    await self.db.execute(delete(VirtualKey).where(VirtualKey.project_id == row.id))
                if kind == "credential":
                    await note_credential_deleted(self.db, row, clock=self.clock)
                await self.db.delete(row)
                self.result.add(kind, label, "delete")
        await self.db.flush()


async def add_route_version(
    db: AsyncSession, route: Route, config: dict[str, Any], *, comment: str, clock: Clock
) -> RouteVersion:
    latest = (
        (
            await db.execute(
                select(RouteVersion.version)
                .where(RouteVersion.route_id == route.id)
                .order_by(RouteVersion.version.desc())
            )
        )
        .scalars()
        .first()
    )
    version = RouteVersion(
        id=new_ulid(clock),
        route_id=route.id,
        version=(latest or 0) + 1,
        config=config,
        comment=comment,
        created_at=clock.now(),
    )
    db.add(version)
    await db.flush()
    route.current_version_id = version.id
    route.updated_at = clock.now()
    return version


async def apply_document(
    db: AsyncSession,
    doc: ConfigDoc,
    *,
    master: MasterKey,
    clock: Clock,
    actor: Actor,
    prune: bool = False,
    environ: Mapping[str, str] | None = None,
    allowed_env: frozenset[str] = frozenset(),
    confirm_paid_usage: bool = False,
) -> ApplyResult:
    """Apply ``doc`` inside the caller's (write) transaction. The caller commits or rolls back.

    Settings and providers go through the same service functions (validation and audit events) as the
    dedicated admin endpoints. Secret references are restricted (see :func:`env_ref_allowed`) and listed in
    the result (``secret_refs``) so a dry run shows which variables would be read."""
    result = ApplyResult()
    run = _Apply(
        db,
        master,
        clock,
        os.environ if environ is None else environ,
        result,
        actor,
        allowed_env=allowed_env,
        confirm_paid_usage=confirm_paid_usage,
    )
    if doc.settings:
        await run.settings(doc.settings)
    await run.providers(doc.providers)
    known = await known_provider_slugs(db)
    custom = {p.slug for p in doc.providers if p.custom}
    known_all = (known | custom) if known is not None else None
    await run.pools(doc.pools, known_all)
    await run.projects(doc.projects)
    await run.models(doc.models)
    await run.credentials(doc.credentials, known_all)
    await run.routes(doc.routes, actor)
    await run.limits(doc.limits, known_all)
    if prune:
        await run.prune(doc)
    changed = [c for c in result.changes if c.action != "unchanged"]
    if changed:
        await record_audit(
            db,
            actor,
            "config.apply",
            "config",
            None,
            clock=clock,
            details={
                "prune": prune,
                "changes": [
                    {"kind": c.kind, "name": c.name, "action": c.action, "fields": list(c.fields)}
                    for c in changed
                ],
                "secret_refs": [ref for _, ref in result.secret_refs],
            },
        )
    return result
