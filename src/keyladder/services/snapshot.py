"""DB rows → ``keyladder.routing.snapshot`` types.

The configuration part of the snapshot is cached per process (``SnapshotCache``) and revalidated against
``config_state.version`` on every request, so admin mutations, health changes and revocations are visible to
the very next request in every process. Deployment health is read fresh for every request. Virtual-key
authentication is separate and always hits the database (``security.virtual_keys``).

Mapping rules
-------------
* Deployments follow the credential → model rule documented in ``services.catalog_sync``.
* ``provider_configs.enabled = false`` disables every credential of that provider (reason
  ``credential_disabled``, plus a plan note).
* A provider whose profile has ``base_url_variables`` (Cloudflare's ``{account_id}``) takes them from
  ``provider_configs.settings``. While one is missing, the URL is never built and every credential of
  the provider is rejected with ``provider_not_configured`` (plus a plan note naming the setting).
* Credential health: ``health_state = quarantined`` → ``HealthSnap.quarantined``; ``cooldown_until`` →
  the credential cooldown. Pool cooldowns (``quota_pools.cooldown_until``) become
  ``scope_cooldowns["pool:<id>"]``.
* Deployment health comes from ``deployment_health`` (circuit state, trip count, probe lease, cooldown,
  latency EWMA, counters, ``disabled_reason``). The DB state ``half_open`` means "a probe is in flight"
  (``probe_started_at`` holds the claim time; the routing health policy expires stale claims).
* Owner routes use the configuration of their current version. A disabled owner route is excluded and
  reported as ``route_disabled`` by the inference service (even when it shadows a built-in preset name).
* Gateway policy comes from ``app_settings`` (``unknown_capability_policy = warn`` is treated as ``allow``
  and noted in the trace).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.catalog.capabilities import Capability, CapabilityState, Lifecycle
from keyladder.catalog.egress import EgressError, render_base_url, validate_base_url
from keyladder.catalog.pricing import Pricing
from keyladder.catalog.registry import list_profiles
from keyladder.db.config_version import current_version
from keyladder.db.models import (
    Credential,
    CredentialModel,
    DeploymentHealth,
    ModelEntry,
    ProviderConfig,
    QuotaPool,
    Route,
    RouteCounter,
    RouteVersion,
)
from keyladder.providers.base import ProviderProfile
from keyladder.routing.config import RouteConfig, parse_route_config
from keyladder.routing.snapshot import (
    CircuitState,
    CredentialSnap,
    DeploymentSnap,
    GatewayPolicy,
    HealthSnap,
    ModelSnap,
    RoutingSnapshot,
)
from keyladder.security.crypto import MasterKey
from keyladder.security.key_guard import ensure_master_key_current
from keyladder.services import app_settings
from keyladder.services.catalog_sync import NON_CATALOG_RANK, catalog_order
from keyladder.services.models import effective_model
from keyladder.services.providers import base_url_variable_values

log = logging.getLogger("keyladder.snapshot")


@dataclass(frozen=True)
class ResolvedProvider:
    slug: str
    profile: ProviderProfile
    base_url: str
    enabled: bool
    is_custom: bool
    #: the base URL came from the owner (custom endpoint or override) and must be egress-checked at
    #: dispatch time (connect-time DNS re-check).
    owner_base_url: bool
    is_local: bool
    #: ``base_url_variables`` the owner has not set (or set to an invalid value): the provider has no
    #: usable URL and is never dispatched to (routing reason ``provider_not_configured``).
    missing_variables: tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        return not self.missing_variables

    def configure_hint(self) -> str:
        return "set " + ", ".join(f"settings.{v}" for v in self.missing_variables)


@dataclass(frozen=True)
class RouteInfo:
    route_id: str
    version: int | None
    enabled: bool


@dataclass(frozen=True)
class SnapshotBundle:
    snapshot: RoutingSnapshot
    providers: Mapping[str, ResolvedProvider]
    routes: Mapping[str, RouteInfo]
    disabled_routes: frozenset[str]
    settings: Mapping[str, Any]
    notes: tuple[str, ...] = ()
    deployments_by_id: Mapping[str, DeploymentSnap] = field(default_factory=dict)
    config: ConfigBundle | None = field(default=None, repr=False)


def _capabilities(raw: Mapping[str, Any]) -> dict[Capability, CapabilityState]:
    out: dict[Capability, CapabilityState] = {}
    for name, value in (raw or {}).items():
        try:
            cap = Capability(name)
        except ValueError:
            continue
        state = value.get("state") if isinstance(value, Mapping) else value
        try:
            out[cap] = CapabilityState(str(state))
        except ValueError:
            out[cap] = CapabilityState.UNKNOWN
    return out


def _pricing(raw: Any) -> Pricing | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        return Pricing(int(raw["input_micro_usd_per_mtok"]), int(raw["output_micro_usd_per_mtok"]))
    except (KeyError, TypeError, ValueError):
        return None


def _lifecycle(value: Any) -> Lifecycle:
    try:
        return Lifecycle(str(value))
    except ValueError:
        return Lifecycle.UNKNOWN


def model_snap(row: ModelEntry) -> ModelSnap:
    eff = effective_model(row)
    return ModelSnap(
        id=row.id,
        provider_slug=row.provider_slug,
        model_id=row.model_id,
        enabled=bool(eff["enabled"]),
        context_window=eff.get("context_window"),
        max_output_tokens=eff.get("max_output_tokens"),
        capabilities=_capabilities(eff.get("capabilities") or {}),
        pricing=_pricing(eff.get("pricing")),
        free_tier=eff.get("free_tier"),
        lifecycle=_lifecycle(eff.get("lifecycle")),
        quality_tier=eff.get("quality_tier"),
    )


def health_snap(row: DeploymentHealth | None) -> HealthSnap:
    if row is None:
        return HealthSnap()
    in_flight = row.state == "half_open"
    circuit = CircuitState.OPEN if row.state in ("open", "half_open") else CircuitState.CLOSED
    if in_flight:
        circuit = CircuitState.HALF_OPEN
    return HealthSnap(
        circuit=circuit,
        opened_until=row.opened_until,
        cooldown_until=row.cooldown_until,
        ewma_latency_ms=row.ewma_latency_ms,
        success_count=int(row.success_count or 0),
        failure_count=int(row.failure_count or 0),
        consecutive_failures=int(row.consecutive_failures or 0),
        trip_count=int(row.trip_count or 0),
        half_open_in_flight=in_flight,
        disabled_reason=row.disabled_reason,
        last_error_class=row.last_error_class,
        probe_started_at=row.probe_started_at,
    )


def resolve_provider(
    slug: str, config: ProviderConfig | None, profiles: Mapping[str, ProviderProfile]
) -> ResolvedProvider | None:
    """Profile + effective base URL for a provider slug (``None`` if unknown)."""
    # A custom row never overrides a built-in profile (security review F2): built-in slugs use the catalog.
    if config is not None and config.is_custom and slug not in profiles:
        base = profiles.get("custom_openai")
        if base is None or not config.base_url:
            return None
        profile = replace(
            base,
            slug=slug,
            display_name=config.display_name or slug,
            base_url=config.base_url,
            is_local=config.is_local,
        )
        return ResolvedProvider(
            slug, profile, config.base_url, config.enabled, True, True, bool(config.is_local)
        )
    known = profiles.get(slug)
    if known is None:
        return None
    profile = known
    base_url = profile.base_url
    owner = False
    override = (config.settings or {}).get("base_url") if config is not None else None
    if isinstance(override, str) and override and profile.base_url_overridable:
        base_url = override.rstrip("/")
        owner = True
    missing: tuple[str, ...] = ()
    if not owner and profile.base_url_variables:
        # e.g. Cloudflare's {account_id}: filled from settings.<name> with render_base_url's value rule.
        # The rendered URL is partly owner-supplied, so it is egress-checked at dispatch like an override.
        values, missing = base_url_variable_values(
            profile.base_url_variables, config.settings if config is not None else None
        )
        base_url = ""
        if not missing:
            try:
                base_url = render_base_url(profile.base_url, values)
                owner = True
            except EgressError:
                missing = tuple(profile.base_url_variables)
    enabled = config.enabled if config is not None else True
    is_local = profile.is_local or bool(config is not None and config.is_local)
    return ResolvedProvider(slug, profile, base_url, enabled, False, owner, is_local, missing)


def check_dispatch_url(provider: ResolvedProvider, *, resolve: bool = True) -> None:
    """Connect-time egress check for owner-supplied base URLs (raises ``EgressError``).

    Bundled profile URLs are trusted (they are code). Owner URLs, including bundled templates rendered with
    owner-supplied variables, are re-validated before every dispatch with DNS resolution, so a hostname that
    later resolves to a metadata or forbidden address is refused. A provider with a missing variable, or any
    URL still containing a placeholder brace, is always refused.
    """
    if provider.missing_variables:
        raise EgressError("provider_not_configured", f"provider {provider.slug}: {provider.configure_hint()}")
    if not provider.base_url or "{" in provider.base_url or "}" in provider.base_url:
        raise EgressError("invalid_url", "the provider has no usable base URL")
    if provider.owner_base_url:
        try:
            validate_base_url(provider.base_url, allow_local=provider.is_local, resolve=resolve)
        except EgressError as exc:
            # Behind an explicit upstream proxy the proxy resolves provider hosts and this host may not be
            # able to. Accept an unresolvable *public* name (name checks still run; local endpoints never).
            from keyladder.providers.http import upstream_network

            if exc.reason != "unresolvable" or provider.is_local or upstream_network().proxy is None:
                raise
            validate_base_url(provider.base_url, allow_local=False, resolve=False)


@dataclass(frozen=True)
class SecretMaterial:
    """Envelope-encrypted secret of a credential (ciphertext only; decrypted per attempt)."""

    credential_id: str
    provider_slug: str
    secret_version: int
    ciphertext: bytes = field(repr=False)
    nonce: bytes = field(repr=False)
    wrapped_dek: bytes = field(repr=False)
    dek_nonce: bytes = field(repr=False)
    kek_id: str = ""


@dataclass(frozen=True)
class ConfigBundle:
    """The version-cached part of the snapshot: everything except per-request state (deployment health,
    round-robin counters, time-dependent cooldown filtering)."""

    version: int
    deployments: tuple[DeploymentSnap, ...]
    providers: Mapping[str, ResolvedProvider]
    routes: Mapping[str, RouteConfig]
    infos: Mapping[str, RouteInfo]
    disabled_routes: frozenset[str]
    settings: Mapping[str, Any]
    policy: GatewayPolicy
    notes: tuple[str, ...]
    pool_cooldowns: Mapping[str, datetime]
    secrets: Mapping[str, SecretMaterial] = field(repr=False)
    #: see ``RoutingSnapshot.unserved_models``
    unserved_models: Mapping[str, str] = field(default_factory=dict, repr=False)

    @property
    def has_round_robin(self) -> bool:
        return any(cfg.strategy == "round_robin" for cfg in self.routes.values())


def unserved_models(
    models: list[ModelEntry],
    creds: list[Credential],
    deployments: list[DeploymentSnap],
    providers: Mapping[str, ResolvedProvider],
) -> dict[str, str]:
    """Why each known model (catalog or owner-added) that no deployment serves cannot be used.

    Keys are the names a client may send (``model_id`` and ``provider/model_id``); values are client-safe
    messages for ``model_not_served`` (fresh-eyes review m15: "no route or model named" misled newcomers
    who asked for a catalog model before adding that provider's credential)."""
    served = {d.model.id for d in deployments}
    cred_slugs = {c.provider_slug for c in creds}
    by_name: dict[str, list[tuple[str, str]]] = {}
    for m in models:
        if m.id in served:
            continue
        slug = m.provider_slug
        if not m.enabled:
            kind = "disabled"
        elif slug not in cred_slugs:
            kind = "no_credential"
        elif slug not in providers:
            kind = "no_profile"
        else:
            kind = "not_assigned"
        for name in (m.model_id, f"{slug}/{m.model_id}"):
            entries = by_name.setdefault(name, [])
            if (slug, kind) not in entries:
                entries.append((slug, kind))
    out: dict[str, str] = {}
    for name, entries in by_name.items():
        missing = [slug for slug, kind in entries if kind == "no_credential"]
        hints: list[str] = []
        if missing:
            hints.append(f"add a {' or '.join(dict.fromkeys(missing))} credential")
        for slug, kind in entries:
            if kind == "not_assigned":
                hints.append(f"no {slug} credential is assigned this model")
            elif kind == "no_profile":
                hints.append(f"the {slug} provider has no usable profile")
            elif kind == "disabled":
                hints.append(f"the owner disabled the {slug} model")
        out[name] = f"model '{name}' is known but no enabled credential can serve it ({'; '.join(hints)})"
    return out


async def load_config(db: AsyncSession, version: int) -> ConfigBundle:
    """Read every routing-configuration table (the expensive part; cached by ``config_state.version``)."""
    profiles = {p.slug: p for p in list_profiles()}
    configs = {c.provider_slug: c for c in (await db.execute(select(ProviderConfig))).scalars()}
    providers: dict[str, ResolvedProvider] = {}
    notes: list[str] = []

    creds = list(
        (await db.execute(select(Credential).order_by(Credential.priority, Credential.id))).scalars()
    )
    models = list(
        (
            await db.execute(select(ModelEntry).order_by(ModelEntry.provider_slug, ModelEntry.model_id))
        ).scalars()
    )
    assignments = list((await db.execute(select(CredentialModel))).scalars())
    pools = list((await db.execute(select(QuotaPool))).scalars())
    order = catalog_order()

    models_by_provider: dict[str, list[ModelEntry]] = {}
    model_by_id: dict[str, ModelEntry] = {}
    for m in models:
        models_by_provider.setdefault(m.provider_slug, []).append(m)
        model_by_id[m.id] = m

    def default_rank(m: ModelEntry) -> tuple[int, str]:
        pos = order.get((m.provider_slug, m.model_id))
        return (pos if pos is not None else NON_CATALOG_RANK, m.model_id)

    explicit: dict[str, list[CredentialModel]] = {}
    for a in assignments:
        explicit.setdefault(a.credential_id, []).append(a)

    snaps: dict[str, ModelSnap] = {}
    deployments: list[DeploymentSnap] = []
    for cred in creds:
        slug = cred.provider_slug
        if slug not in providers:
            resolved = resolve_provider(slug, configs.get(slug), profiles)
            if resolved is None:
                notes.append(f"provider {slug} has no usable profile; its credentials are skipped")
                continue
            providers[slug] = resolved
            if not resolved.enabled:
                notes.append(f"provider {slug} is disabled by the owner")
            if not resolved.configured:
                notes.append(f"provider {slug} is not configured: {resolved.configure_hint()}")
        provider = providers.get(slug)
        if provider is None:
            continue
        billing: Literal["free", "paid", "unknown"] = (
            cred.billing if cred.billing in ("free", "paid", "unknown") else "unknown"  # type: ignore[assignment]
        )
        csnap = CredentialSnap(
            id=cred.id,
            provider_slug=slug,
            name=cred.name,
            priority=cred.priority,
            enabled=cred.enabled and provider.enabled,
            provider_configured=provider.configured,
            pool_id=cred.pool_id,
            allowed_project_ids=(
                frozenset(cred.allowed_project_ids) if cred.allowed_project_ids is not None else None
            ),
            paid_allowed=cred.paid_allowed,
            max_concurrency=cred.max_concurrency,
            cooldown_until=cred.cooldown_until,
            expires_at=cred.expires_at,
            health=HealthSnap(quarantined=cred.health_state == "quarantined"),
            billing=billing,
        )
        rows = explicit.get(cred.id)
        served: list[tuple[int, ModelEntry]]
        if rows:
            picked = [
                (a.rank, model_by_id[a.model_id])
                for a in rows
                if a.enabled and a.model_id in model_by_id and model_by_id[a.model_id].provider_slug == slug
            ]
            picked.sort(key=lambda t: (t[0], t[1].model_id))
            served = [(i, m) for i, (_, m) in enumerate(picked)]
        else:
            candidates = [m for m in models_by_provider.get(slug, []) if m.enabled]
            candidates.sort(key=default_rank)
            served = list(enumerate(candidates))
        for rank, m in served:
            msnap = snaps.get(m.id)
            if msnap is None:
                msnap = snaps[m.id] = model_snap(m)
            deployments.append(
                DeploymentSnap(
                    credential=csnap,
                    model=msnap,
                    rank_within_credential=rank,
                )
            )

    unserved = unserved_models(models, creds, deployments, providers)

    # routes
    route_rows = list((await db.execute(select(Route))).scalars())
    version_ids = [r.current_version_id for r in route_rows if r.current_version_id]
    versions = {
        v.id: v
        for v in (await db.execute(select(RouteVersion).where(RouteVersion.id.in_(version_ids)))).scalars()
    }
    routes: dict[str, RouteConfig] = {}
    infos: dict[str, RouteInfo] = {}
    disabled: set[str] = set()
    for r in route_rows:
        v = versions.get(r.current_version_id or "")
        infos[r.name] = RouteInfo(r.id, v.version if v else None, r.enabled)
        if not r.enabled:
            disabled.add(r.name)
            continue
        if v is None:
            notes.append(f"route {r.name} has no current version")
            disabled.add(r.name)
            continue
        try:
            routes[r.name] = parse_route_config(v.config)
        except (ValidationError, ValueError):
            log.warning("route %s has an invalid stored configuration", r.name)
            notes.append(f"route {r.name} has an invalid configuration and is ignored")
            disabled.add(r.name)
            continue

    settings = await app_settings.get_all(db)
    policy_value = settings.get("unknown_capability_policy", "reject")
    if policy_value == "warn":
        notes.append("unknown_capability_policy=warn: unknown capabilities are allowed (with this warning)")
    policy = GatewayPolicy(
        paid_usage_enabled=bool(settings.get("paid_usage_enabled")),
        kill_switch=bool(settings.get("kill_switch")),
        unknown_capability_policy="allow" if policy_value in ("allow", "warn") else "reject",
    )
    secrets = {
        c.id: SecretMaterial(
            credential_id=c.id,
            provider_slug=c.provider_slug,
            secret_version=c.secret_version,
            ciphertext=c.secret_ciphertext,
            nonce=c.secret_nonce,
            wrapped_dek=c.wrapped_dek,
            dek_nonce=c.dek_nonce,
            kek_id=c.kek_id,
        )
        for c in creds
        if c.enabled
    }
    return ConfigBundle(
        version=version,
        deployments=tuple(deployments),
        providers=providers,
        routes=routes,
        infos=infos,
        disabled_routes=frozenset(disabled),
        settings=settings,
        policy=policy,
        notes=tuple(notes),
        pool_cooldowns={p.id: p.cooldown_until for p in pools if p.cooldown_until is not None},
        secrets=secrets,
        unserved_models=unserved,
    )


_HEALTH_COLUMNS = DeploymentHealth.__table__


async def load_health(db: AsyncSession) -> dict[tuple[str, str], Any]:
    """Deployment health, read fresh on every request (one query; changes on request outcomes)."""
    rows = (await db.execute(select(_HEALTH_COLUMNS))).all()
    return {(r.credential_id, r.model_id): r for r in rows}


async def load_counters(db: AsyncSession, config: ConfigBundle) -> dict[str, int]:
    """Round-robin counters (fresh; only queried when a round-robin route exists)."""
    if not config.has_round_robin:
        return {}
    rows = (await db.execute(select(RouteCounter.route_id, RouteCounter.counter))).all()
    by_id = {r.route_id: int(r.counter) for r in rows}
    return {name: by_id.get(info.route_id, 0) for name, info in config.infos.items() if name in config.routes}


def assemble(
    config: ConfigBundle, health: Mapping[tuple[str, str], Any], counters: Mapping[str, int], now: datetime
) -> SnapshotBundle:
    """Combine cached configuration with the per-request state into the routing snapshot (pure)."""
    deployments = tuple(
        replace(d, health=health_snap(row)) if (row := health.get((d.credential.id, d.model.id))) else d
        for d in config.deployments
    )
    scope_cooldowns = {f"pool:{pid}": until for pid, until in config.pool_cooldowns.items() if until > now}
    snapshot = RoutingSnapshot(
        deployments=deployments,
        routes=config.routes,
        policy=config.policy,
        round_robin_counters={name: counters.get(name, 0) for name in config.routes},
        exhausted_scopes=frozenset(),
        scope_cooldowns=scope_cooldowns,
        version=f"cfg{config.version}@{now.isoformat()}",
        unserved_models=config.unserved_models,
    )
    return SnapshotBundle(
        snapshot=snapshot,
        providers=config.providers,
        routes=config.infos,
        disabled_routes=config.disabled_routes,
        settings=config.settings,
        notes=config.notes,
        deployments_by_id={d.id: d for d in deployments},
        config=config,
    )


def with_route_override(bundle: SnapshotBundle, name: str, config: RouteConfig) -> SnapshotBundle:
    """The same snapshot with route ``name`` replaced (or added) by ``config``, enabled. Used to dry-run an
    unpublished draft (``/simulate`` ``route_config``, publish checks); never used on the request path."""
    snapshot = replace(bundle.snapshot, routes={**bundle.snapshot.routes, name: config})
    return replace(bundle, snapshot=snapshot, disabled_routes=bundle.disabled_routes - {name})


async def build_snapshot(db: AsyncSession, now: datetime) -> SnapshotBundle:
    """Uncached full build (admin views, tools). Request paths use :class:`SnapshotCache`."""
    version = await current_version(db)
    config = await load_config(db, version)
    return assemble(config, await load_health(db), await load_counters(db, config), now)


class SnapshotCache:
    """Process-local cache of :class:`ConfigBundle`, validated on every request against the database's
    ``config_state.version`` (one query), so a change made by any process is seen on the next request.
    Health and round-robin counters are read fresh per request; usage/limits are never cached."""

    def __init__(self) -> None:
        self._config: ConfigBundle | None = None
        self._lock = asyncio.Lock()
        self.rebuilds = 0

    def invalidate(self) -> None:
        self._config = None

    async def config(self, db: AsyncSession, *, master: MasterKey | None = None) -> ConfigBundle:
        """``master``: the process's in-memory key, checked against the database canary on every rebuild
        (a rotation bumps the version), so a server left running across ``rotate-master-key`` answers
        ``503 master_key_rotated`` instead of failing every decrypt (final review F4)."""
        version = await current_version(db)
        cached = self._config
        if cached is not None and cached.version == version:
            return cached
        async with self._lock:
            cached = self._config
            if cached is not None and cached.version == version:
                return cached
            if master is not None:
                await ensure_master_key_current(db, master)
            fresh = await load_config(db, version)
            self.rebuilds += 1
            self._config = fresh
            return fresh

    async def get(
        self, db: AsyncSession, now: datetime, *, master: MasterKey | None = None
    ) -> SnapshotBundle:
        config = await self.config(db, master=master)
        return assemble(config, await load_health(db), await load_counters(db, config), now)


async def resolve_provider_for(db: AsyncSession, slug: str) -> ResolvedProvider | None:
    """Resolve one provider (used by the credential tester and model discovery)."""
    config = (
        await db.execute(select(ProviderConfig).where(ProviderConfig.provider_slug == slug))
    ).scalar_one_or_none()
    profiles = {p.slug: p for p in list_profiles()}
    return resolve_provider(slug, config, profiles)


__all__ = [
    "ConfigBundle",
    "EgressError",
    "ResolvedProvider",
    "RouteInfo",
    "SecretMaterial",
    "SnapshotBundle",
    "SnapshotCache",
    "assemble",
    "build_snapshot",
    "check_dispatch_url",
    "health_snap",
    "model_snap",
    "resolve_provider",
    "resolve_provider_for",
    "unserved_models",
    "with_route_override",
]
