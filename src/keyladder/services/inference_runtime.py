"""Shared plumbing for the data plane: the gateway runtime (HTTP client, adapters), virtual-key principals,
permission merging, request overrides and the routing preparation used by both real requests and the
simulator (so the dry run follows exactly the same code path)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.errors import ErrorCode, GatewayError
from keyladder.providers.base import ProviderAdapter
from keyladder.providers.http import EgressGuard, make_http_client
from keyladder.providers.registry import BUILTIN_ADAPTERS, AdapterRegistry, default_registry
from keyladder.routing.config import builtin_routes
from keyladder.routing.engine import RoutePlan, plan
from keyladder.routing.health import DEFAULT_POLICY, HealthPolicy
from keyladder.routing.requirements import Requirements
from keyladder.routing.snapshot import Overrides, RequestContext
from keyladder.security.virtual_keys import KeyCheck, authenticate_virtual_key
from keyladder.services.snapshot import ResolvedProvider, SnapshotBundle, SnapshotCache

log = logging.getLogger("keyladder.inference")


@dataclass
class GatewayRuntime:
    """Process-wide data-plane resources (``app.state.gateway``)."""

    http: httpx.AsyncClient
    registry: AdapterRegistry
    health_policy: HealthPolicy = DEFAULT_POLICY
    #: resolve owner-supplied base URLs in the gateway's own pre-dispatch check (the adapters' connect-time
    #: ``EgressGuard`` always resolves).
    resolve_dns: bool = False
    #: connect-time egress guard handed to the built-in adapters (``None`` = process default).
    egress: EgressGuard | None = None
    owns_http: bool = False
    #: version-validated routing-configuration cache (see ``services.snapshot.SnapshotCache``).
    snapshots: SnapshotCache = field(default_factory=SnapshotCache)
    #: a stream without a route deadline ends as ``cancelled`` (upstream closed, ledger closed) when the
    #: client accepts no data for this long; with a deadline, each write must finish before the deadline
    #: (final review F6). Must stay well below the ledger's default lease (15 minutes).
    client_stall_timeout_s: float = 60.0
    _tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    @classmethod
    def create(
        cls,
        *,
        http: httpx.AsyncClient | None = None,
        registry: AdapterRegistry | None = None,
        health_policy: HealthPolicy | None = None,
        resolve_dns: bool = False,
        egress: EgressGuard | None = None,
    ) -> GatewayRuntime:
        return cls(
            http=http or make_http_client(),
            registry=registry or default_registry(),
            health_policy=health_policy or DEFAULT_POLICY,
            resolve_dns=resolve_dns,
            egress=egress,
            owns_http=http is None,
        )

    def adapter(self, provider: ResolvedProvider) -> ProviderAdapter:
        factory = BUILTIN_ADAPTERS.get(provider.profile.adapter_type)
        if factory is not None and not self.registry.is_plugin(provider.profile.adapter_type):
            return factory(provider.profile, self.http, egress=self.egress)  # type: ignore[call-arg]
        return self.registry.create(provider.profile, self.http)

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Run a finalizer that must complete even if the client disconnects (kept referenced)."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain(self) -> None:
        """Wait for pending finalizers (ledger settlement / trace writes after disconnects)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        await self.drain()
        if self.owns_http:
            await self.http.aclose()


# --------------------------------------------------------------------------------------------- auth


@dataclass(frozen=True)
class KeyPrincipal:
    #: ``None`` for a project-level principal (dashboard playground: no virtual key involved).
    key_id: str | None
    key_public_id: str
    key_name: str
    project_id: str
    project_slug: str
    allowed_routes: frozenset[str] | None
    allowed_models: frozenset[str] | None
    may_use_reserve: bool
    default_route: str | None
    #: when the key was last marked used (traces touch it at most once a minute).
    last_used_at: datetime | None = None
    #: ``/v1`` endpoints this key may call (chat, messages, embeddings, models); ``None`` = all.
    allowed_endpoints: frozenset[str] | None = None
    #: the key's per-request cost ceiling (micro-USD); ``None`` = none.
    max_cost_micro_usd: int | None = None


#: endpoint names a key's ``allowed_endpoints`` may list, and the paths they stand for.
KEY_ENDPOINTS: dict[str, str] = {
    "chat": "/v1/chat/completions",
    "messages": "/v1/messages",
    "embeddings": "/v1/embeddings",
    "models": "/v1/models",
}


def check_endpoint(principal: KeyPrincipal, endpoint: str) -> None:
    """Refuse a key scoped to other endpoints (fresh-eyes review m6). Raised after authentication, before
    anything else, so a scoped key learns nothing about routing."""
    allowed = principal.allowed_endpoints
    if allowed is None or endpoint in allowed:
        return
    listed = ", ".join(sorted(allowed)) or "none"
    raise GatewayError(
        ErrorCode.endpoint_not_allowed,
        f"this key may not call {KEY_ENDPOINTS.get(endpoint, endpoint)} (allowed endpoints: {listed})",
        403,
    )


def merge_allowed(project: list[Any] | None, key: list[Any] | None) -> frozenset[str] | None:
    """Key restrictions only narrow the project's (``None`` = no restriction at that level)."""
    if project is None and key is None:
        return None
    if project is None:
        return frozenset(str(v) for v in key or [])
    if key is None:
        return frozenset(str(v) for v in project)
    return frozenset(str(v) for v in project) & frozenset(str(v) for v in key)


def extract_token(request: Request, *, allow_x_api_key: bool) -> str | None:
    auth = request.headers.get("authorization")
    if auth:
        scheme, _, value = auth.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
        return None
    if allow_x_api_key:
        api_key = request.headers.get("x-api-key")
        if api_key and api_key.strip():
            return api_key.strip()
    return None


def key_status(key: Any, project: Any, now: datetime) -> KeyCheck:
    """The lifecycle checks of ``authenticate_virtual_key`` for an already-identified key row (same order:
    revoked, expired, project disabled). Used by the simulator so a dry run refuses what /v1 refuses."""
    if key.revoked_at is not None and key.revoked_at <= now:
        return KeyCheck.revoked
    if key.expires_at is not None and key.expires_at <= now:
        return KeyCheck.expired
    if project is None or not project.enabled:
        return KeyCheck.project_disabled
    return KeyCheck.ok


async def kill_switch_engaged(db: AsyncSession) -> bool:
    from keyladder.services import app_settings

    return bool(await app_settings.get_setting(db, "kill_switch"))


def _unauthorized() -> GatewayError:
    return GatewayError(ErrorCode.invalid_api_key, "invalid or missing API key", 401)


async def authenticate(
    db: AsyncSession, request: Request, now: datetime, *, allow_x_api_key: bool, keep_open: bool = False
) -> KeyPrincipal:
    """Virtual-key auth, hitting the database on every request (revocation/expiry are immediate).

    Session cookies are never consulted on the data plane. Every failure is the same generic 401."""
    token = extract_token(request, allow_x_api_key=allow_x_api_key)
    if token is None:
        raise _unauthorized()
    result = await authenticate_virtual_key(db, token, now)
    del token
    if result.status is not KeyCheck.ok or result.key is None or result.project is None:
        await db.rollback()
        raise _unauthorized()
    key, project = result.key, result.project
    principal = KeyPrincipal(
        key_id=key.id,
        key_public_id=key.public_id,
        key_name=key.name,
        project_id=project.id,
        project_slug=project.slug,
        allowed_routes=merge_allowed(project.allowed_routes, key.allowed_routes),
        allowed_models=frozenset(str(m) for m in key.allowed_models)
        if key.allowed_models is not None
        else None,
        may_use_reserve=bool(project.may_use_reserve and key.may_use_reserve),
        default_route=project.default_route,
        last_used_at=key.last_used_at,
        allowed_endpoints=frozenset(str(e) for e in key.allowed_endpoints)
        if key.allowed_endpoints is not None
        else None,
        max_cost_micro_usd=key.max_cost_micro_usd,
    )
    if not keep_open:  # keep_open: the caller continues the same read transaction (one connection)
        await db.rollback()
    return principal


# --------------------------------------------------------------------------------------------- overrides


def _header_bool(value: str | None, name: str) -> bool | None:
    if value is None:
        return None
    v = value.strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise GatewayError(ErrorCode.invalid_request, f"{name} must be true or false", 400, param=name)


def build_overrides(body_options: Any, headers: Mapping[str, str]) -> Overrides:
    """Merge the ``keyladder`` body field and ``x-keyladder-*`` headers. Both can only narrow."""
    provider = getattr(body_options, "provider", None)
    max_attempts = getattr(body_options, "max_attempts", None)
    fallback = getattr(body_options, "fallback", None)
    free_only = bool(getattr(body_options, "free_only", None))
    h_provider = headers.get("x-keyladder-provider")
    if h_provider is not None:
        h_provider = h_provider.strip()
        if not h_provider or len(h_provider) > 64:
            raise GatewayError(ErrorCode.invalid_request, "invalid x-keyladder-provider", 400)
        if provider is not None and provider != h_provider:
            raise GatewayError(
                ErrorCode.invalid_request, "conflicting provider overrides (body vs header)", 400
            )
        provider = h_provider
    h_attempts = headers.get("x-keyladder-max-attempts")
    if h_attempts is not None:
        try:
            value = int(h_attempts)
        except ValueError:
            value = 0
        if not 1 <= value <= 10:
            raise GatewayError(ErrorCode.invalid_request, "x-keyladder-max-attempts must be 1-10", 400)
        max_attempts = value if max_attempts is None else min(max_attempts, value)
    h_fallback = _header_bool(headers.get("x-keyladder-fallback"), "x-keyladder-fallback")
    no_fallback = fallback is False or h_fallback is False
    h_free = _header_bool(headers.get("x-keyladder-free-only"), "x-keyladder-free-only")
    free_only = free_only or bool(h_free)
    return Overrides(
        provider=provider, max_attempts=max_attempts, no_fallback=no_fallback, free_only=free_only
    )


def overrides_dict(ov: Overrides) -> dict[str, Any]:
    return {
        "provider": ov.provider,
        "max_attempts": ov.max_attempts,
        "no_fallback": ov.no_fallback,
        "free_only": ov.free_only,
    }


def seed_for(request_id: str) -> int:
    return int.from_bytes(hashlib.sha256(request_id.encode()).digest()[:8], "big")


# --------------------------------------------------------------------------------------------- routing


@dataclass(frozen=True)
class Prepared:
    plan: RoutePlan
    ctx: RequestContext
    requested_model: str
    route_version: int | None


def resolve_requested_model(requested: str, principal: KeyPrincipal) -> str:
    """``model: "default"`` means the project's default route (or ``auto``)."""
    if requested == "default":
        return principal.default_route or "auto"
    return requested


def prepare_routing(
    *,
    principal: KeyPrincipal,
    requested_model: str,
    reqs: Requirements,
    overrides: Overrides,
    bundle: SnapshotBundle,
    now: datetime,
    request_id: str,
    health_policy: HealthPolicy = DEFAULT_POLICY,
) -> Prepared:
    """Permission checks + ``plan()``. Raises ``GatewayError`` for request-level refusals."""
    model = resolve_requested_model(requested_model, principal)
    if model in bundle.disabled_routes:
        raise GatewayError("route_disabled", f"route '{model}' is disabled", 404, param="model")
    ctx = RequestContext(
        project_id=principal.project_id,
        key_id=principal.key_id or "project-principal",
        allowed_routes=principal.allowed_routes,
        allowed_models=principal.allowed_models,
        may_use_reserve=principal.may_use_reserve,
        overrides=overrides,
        max_cost_micro_usd=principal.max_cost_micro_usd,
    )
    p = plan(reqs, model, bundle.snapshot, ctx, now, seed_for(request_id), health_policy=health_policy)
    info = bundle.routes.get(model) if p.resolution == "alias" else None
    return Prepared(p, ctx, model, info.version if info else None)


def is_alias(name: str, bundle: SnapshotBundle) -> bool:
    return name in bundle.snapshot.routes or name in builtin_routes()
