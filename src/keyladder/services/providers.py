"""Provider profiles (from ``keyladder.catalog``) merged with owner overrides (``provider_configs``).

The catalog is owned by the data-plane package. This module only depends on the documented function
``keyladder.catalog.registry.list_profiles()``, returning objects (or mappings) with at least ``slug`` and
optionally ``display_name``/``name``, ``base_url``, ``adapter``, ``docs_url``, ``is_local``. If the catalog
cannot be imported, callers get :class:`CatalogUnavailableError` and degrade explicitly.
"""

from __future__ import annotations

import importlib
import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.clock import Clock
from keyladder.db.models import ProviderConfig
from keyladder.ids import new_ulid

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


class CatalogUnavailableError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProfileInfo:
    slug: str
    display_name: str
    adapter: str | None
    base_url: str | None
    docs_url: str | None
    is_local: bool
    base_url_overridable: bool = False
    auth_kind: str = "bearer"
    #: placeholders in ``base_url`` (e.g. ``account_id`` for Cloudflare), filled from ``settings.<name>``.
    base_url_variables: tuple[str, ...] = ()


def _attr(obj: Any, *names: str) -> Any:
    for name in names:
        if isinstance(obj, Mapping) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return None


def load_profiles() -> list[ProfileInfo]:
    try:
        registry = importlib.import_module("keyladder.catalog.registry")
    except ImportError as exc:
        raise CatalogUnavailableError(
            "provider catalog (keyladder.catalog.registry) is not installed"
        ) from exc
    list_profiles = getattr(registry, "list_profiles", None)
    if not callable(list_profiles):
        raise CatalogUnavailableError("keyladder.catalog.registry.list_profiles() is not available")
    out: list[ProfileInfo] = []
    for profile in list_profiles():
        slug = _attr(profile, "slug")
        if not isinstance(slug, str):
            continue
        name = _attr(profile, "display_name", "name") or slug
        adapter = _attr(profile, "adapter", "adapter_type")
        base_url = _attr(profile, "base_url")
        docs_url = _attr(profile, "docs_url", "docs") or None
        out.append(
            ProfileInfo(
                slug=slug,
                display_name=str(name),
                adapter=str(adapter) if adapter is not None else None,
                base_url=str(base_url) if base_url is not None else None,
                docs_url=str(docs_url) if docs_url is not None else None,
                is_local=bool(_attr(profile, "is_local")),
                base_url_overridable=bool(_attr(profile, "base_url_overridable")),
                auth_kind=str(_attr(_attr(profile, "auth"), "kind") or "bearer"),
                base_url_variables=tuple(str(v) for v in (_attr(profile, "base_url_variables") or ())),
            )
        )
    return out


def base_url_variable_values(
    variables: tuple[str, ...], settings: Mapping[str, Any] | None
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Values for a profile's ``base_url_variables`` from the provider settings (``settings.<name>``).

    Returns ``(values, missing)``: ``missing`` lists every variable that is unset or whose stored value
    fails the :func:`keyladder.catalog.egress.render_base_url` rule (a provider with any missing variable
    is never dispatched to)."""
    from keyladder.catalog.egress import valid_variable_value

    values: dict[str, str] = {}
    missing: list[str] = []
    for name in variables:
        value = (settings or {}).get(name)
        if valid_variable_value(value):
            values[name] = str(value)
        else:
            missing.append(name)
    return values, tuple(missing)


def missing_base_url_variables(profile: ProfileInfo | None, row: ProviderConfig | None) -> tuple[str, ...]:
    if profile is None or not profile.base_url_variables or (row is not None and row.is_custom):
        return ()
    return base_url_variable_values(profile.base_url_variables, row.settings if row is not None else None)[1]


def effective_base_url(profile: ProfileInfo | None, row: ProviderConfig | None) -> str | None:
    """The URL requests for this provider are sent to: a custom row's ``base_url``, a validated
    ``settings.base_url`` override on an overridable built-in profile, or the profile's own URL with its
    ``base_url_variables`` filled from the settings. ``None`` when there is no usable URL (a required
    variable is missing): such a provider is never dispatched to."""
    from keyladder.catalog.egress import EgressError, render_base_url

    if profile is None:
        return row.base_url if row is not None and row.is_custom else None
    if row is not None and row.is_custom:
        # a custom row on a built-in slug is an ignored anomaly (review F2); it supplies no variables
        return None if profile.base_url_variables else profile.base_url
    override = (row.settings or {}).get("base_url") if row is not None else None
    if profile.base_url_overridable and isinstance(override, str) and override:
        return override.rstrip("/")
    if profile.base_url and profile.base_url_variables:
        values, missing = base_url_variable_values(
            profile.base_url_variables, row.settings if row is not None else None
        )
        if missing:
            return None
        try:
            return render_base_url(profile.base_url, values)
        except EgressError:
            return None
    return profile.base_url


def try_load_profiles() -> tuple[list[ProfileInfo], str | None]:
    try:
        return load_profiles(), None
    except CatalogUnavailableError as exc:
        return [], str(exc)


async def known_provider_slugs(db: AsyncSession) -> set[str] | None:
    """Slugs from the catalog plus custom configs; ``None`` when the catalog is unavailable."""
    profiles, error = try_load_profiles()
    custom = set((await db.execute(select(ProviderConfig.provider_slug))).scalars().all())
    if error is not None:
        return None
    return {p.slug for p in profiles} | custom


async def provider_exists(db: AsyncSession, slug: str) -> bool:
    if not SLUG_RE.fullmatch(slug):
        return False
    known = await known_provider_slugs(db)
    return True if known is None else slug in known


class UnsafeBaseURLError(ValueError):
    pass


_LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def _is_loopback_or_private(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or any(ip in net for net in _LOCAL_NETWORKS)


def validate_custom_base_url(url: str, *, is_local: bool) -> str:
    """Validate an owner-configured upstream URL with the data plane's egress validator
    (:func:`keyladder.catalog.egress.validate_base_url`, ``resolve=False`` at configuration time).

    That validator refuses ambiguous numeric hosts (``2130706433``, ``0x7f000001``, ``127.1``), userinfo,
    queries, metadata endpoints and link-local/reserved ranges always, and private/loopback hosts unless the
    endpoint is local. On top of it, a *local* endpoint given as an IP literal must be loopback or a private
    LAN range (RFC 1918 / IPv6 ULA): CGNAT and anything else are refused. Hostnames are re-checked against
    their resolved addresses by the adapter at connect time."""
    from keyladder.catalog.egress import EgressError, validate_base_url

    candidate = url.strip()
    try:
        checked = validate_base_url(candidate, allow_local=is_local, resolve=False)
    except EgressError as exc:
        raise UnsafeBaseURLError(str(exc)) from exc
    try:
        literal = ipaddress.ip_address(checked.host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None and not literal.is_global and not _is_loopback_or_private(literal):
        raise UnsafeBaseURLError("local endpoints must be loopback or a private LAN address (RFC 1918 / ULA)")
    return candidate.rstrip("/")


# --------------------------------------------------------------------------- provider configuration

_UNSET: Any = object()
PROVIDER_FIELDS = ("enabled", "display_name", "settings", "base_url", "is_local")
_NON_NULLABLE = frozenset({"enabled", "settings", "is_local"})


class ProviderConfigError(ValueError):
    """``kind`` is ``invalid`` (400), ``conflict`` (409) or ``not_found`` (404)."""

    def __init__(self, kind: str, message: str, param: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.param = param


@dataclass(frozen=True)
class ProviderUpsert:
    row: ProviderConfig
    created: bool
    changes: dict[str, Any]


async def builtin_slugs() -> set[str]:
    """Catalog provider slugs. Raises ProviderConfigError if the catalog is unavailable (fail closed:
    without it a custom provider could shadow a built-in one)."""
    profiles, error = try_load_profiles()
    if error is not None:
        raise ProviderConfigError("invalid", f"provider catalog unavailable: {error}")
    return {p.slug for p in profiles}


async def upsert_provider_config(
    db: AsyncSession,
    slug: str,
    values: dict[str, Any],
    *,
    clock: Clock,
    custom: bool | None = None,
    must_create: bool = False,
) -> ProviderUpsert:
    """The single write path for ``provider_configs`` (admin API and ``apply``).

    Rules: built-in (catalog) slugs can never be custom; ``base_url``/``is_local`` only exist on custom
    providers; the custom flag of an existing row never changes; custom base URLs go through
    :func:`validate_custom_base_url`; a catalog slug carrying a custom row (an anomaly, e.g. from an old
    import) refuses updates until that row is deleted."""
    if not SLUG_RE.fullmatch(slug):
        raise ProviderConfigError("invalid", "invalid provider slug", "slug")
    unknown = set(values) - set(PROVIDER_FIELDS)
    if unknown:
        raise ProviderConfigError("invalid", f"unknown provider field(s): {', '.join(sorted(unknown))}")
    builtin = slug in await builtin_slugs()
    row = (
        await db.execute(select(ProviderConfig).where(ProviderConfig.provider_slug == slug))
    ).scalar_one_or_none()
    if row is not None and must_create:
        raise ProviderConfigError("conflict", f"provider {slug!r} already exists")
    if builtin and custom:
        raise ProviderConfigError("conflict", f"{slug!r} is a built-in provider slug", "slug")
    if row is not None and row.is_custom and builtin:
        raise ProviderConfigError(
            "conflict", f"{slug!r} has an invalid custom override of a built-in provider; delete it first"
        )
    if row is not None and custom is not None and custom != row.is_custom:
        raise ProviderConfigError(
            "invalid", "the custom flag of an existing provider cannot change", "custom"
        )
    is_custom = row.is_custom if row is not None else bool(custom)
    if row is None and not is_custom and not builtin:
        raise ProviderConfigError("not_found", "provider not found")
    if not is_custom and ({"base_url", "is_local"} & set(values)):
        raise ProviderConfigError(
            "invalid", "base_url and is_local can only be set on custom providers", "base_url"
        )
    clean = dict(values)
    profile = next((p for p in try_load_profiles()[0] if p.slug == slug), None)
    if isinstance(clean.get("settings"), dict):
        clean["settings"] = _validated_settings(clean["settings"], profile=profile, is_custom=is_custom)
    elif "settings" in clean and clean["settings"] is not None:
        raise ProviderConfigError("invalid", "settings must be a mapping", "settings")
    if is_custom:
        url = clean.get("base_url") or (row.base_url if row is not None else None)
        if not url:
            raise ProviderConfigError("invalid", "custom providers need a base_url", "base_url")
        local = clean.get("is_local")
        local = bool(local) if local is not None else (row.is_local if row is not None else False)
        try:
            clean["base_url"] = validate_custom_base_url(url, is_local=local)
        except UnsafeBaseURLError as exc:
            raise ProviderConfigError("invalid", str(exc), "base_url") from exc
        clean["is_local"] = local
    now = clock.now()
    created = row is None
    if row is None:
        row = ProviderConfig(
            id=new_ulid(clock),
            provider_slug=slug,
            is_custom=is_custom,
            enabled=True,
            is_local=False,
            settings={},
            created_at=now,
            updated_at=now,
        )
        db.add(row)
    before = {k: getattr(row, k) for k in PROVIDER_FIELDS}
    url_before = None if created else effective_base_url(profile, row)
    for key, value in clean.items():
        if value is None and key in _NON_NULLABLE:
            continue
        setattr(row, key, value)
    after = {k: getattr(row, k) for k in PROVIDER_FIELDS}
    changes = {k: {"from": before[k], "to": after[k]} for k in PROVIDER_FIELDS if before[k] != after[k]}
    url_after = effective_base_url(profile, row)
    if url_after != url_before:
        changes["effective_base_url"] = {"from": url_before, "to": url_after}
    if changes and not created:
        row.updated_at = now
    await db.flush()
    return ProviderUpsert(row, created, changes)


def _validated_settings(
    settings: dict[str, Any], *, profile: ProfileInfo | None, is_custom: bool
) -> dict[str, Any]:
    """``settings.base_url`` is the one setting that redirects traffic. It is only accepted on built-in
    profiles marked ``base_url_overridable`` (ollama, custom_openai, mock) and goes through the same
    validator as custom endpoints, with the profile's own ``is_local`` (review N4)."""
    out = dict(settings)
    if profile is not None and not is_custom:
        _validate_variables(out, profile)
    if "base_url" not in out:
        return out
    override = out["base_url"]
    if override is None or (isinstance(override, str) and not override.strip()):
        out.pop("base_url")
        return out
    if is_custom:
        raise ProviderConfigError(
            "invalid", "custom providers use the base_url field, not settings.base_url", "settings.base_url"
        )
    if profile is None or not profile.base_url_overridable:
        raise ProviderConfigError(
            "invalid", "this provider does not allow a base_url override", "settings.base_url"
        )
    if not isinstance(override, str):
        raise ProviderConfigError("invalid", "settings.base_url must be a string", "settings.base_url")
    try:
        out["base_url"] = validate_custom_base_url(override, is_local=profile.is_local)
    except UnsafeBaseURLError as exc:
        raise ProviderConfigError("invalid", f"settings.base_url: {exc}", "settings.base_url") from exc
    return out


def _validate_variables(out: dict[str, Any], profile: ProfileInfo) -> None:
    """``settings.<variable>`` for the profile's ``base_url_variables`` (e.g. Cloudflare's ``account_id``):
    the :func:`keyladder.catalog.egress.render_base_url` rule, so a value can never change the host or add
    path segments. An empty value or ``null`` unsets it. Other settings keys stay free-form, as before."""
    from keyladder.catalog.egress import valid_variable_value

    for name in profile.base_url_variables:
        if name not in out:
            continue
        value = out[name]
        if value is None or (isinstance(value, str) and not value.strip()):
            out.pop(name)
            continue
        if isinstance(value, str):
            value = value.strip()
        if not valid_variable_value(value):
            raise ProviderConfigError(
                "invalid",
                f"settings.{name} must be 1-64 characters of letters, digits, '_' or '-'",
                f"settings.{name}",
            )
        out[name] = value


async def custom_base_url_for(db: AsyncSession, slug: str) -> str | None:
    """The owner-configured base URL to use for ``slug``, or None to use the catalog profile's.

    Never returns an override for a built-in slug, even if a (legacy/anomalous) custom row exists."""
    row = (
        await db.execute(select(ProviderConfig).where(ProviderConfig.provider_slug == slug))
    ).scalar_one_or_none()
    if row is None or not row.is_custom or not row.base_url:
        return None
    profiles, error = try_load_profiles()
    if error is not None or slug in {p.slug for p in profiles}:
        return None
    return row.base_url
