"""Bundled catalog loader: provider profiles (``providers.yaml``) and model seed (``models.yaml``).

The YAML is validated with strict pydantic schemas; any unknown key or bad value fails loudly (a typo in a
quirk must never be silently ignored). Results are cached; pass ``path=`` to load an alternative file.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field

from keyladder.catalog.capabilities import Capability, CapabilityState, Lifecycle
from keyladder.catalog.egress import EgressError, render_base_url, validate_base_url
from keyladder.catalog.pricing import Pricing
from keyladder.protocol.openai_chat import DEFAULT_PASSTHROUGH_FIELDS, ChatCompletionRequest
from keyladder.providers.base import (
    AuthScheme,
    ErrorClass,
    ErrorRule,
    ProfileQuirks,
    ProviderProfile,
    Verification,
    join_profile_path,
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AuthSpec(_Strict):
    kind: Literal["bearer", "header", "none"] = "bearer"
    header_name: str = "Authorization"
    prefix: str = "Bearer "


class ErrorRuleSpec(_Strict):
    contains: str = Field(min_length=3)
    error_class: ErrorClass
    status: int | None = Field(default=None, ge=0, le=599)


class QuirksSpec(_Strict):
    rename_params: dict[str, str] = Field(default_factory=dict)
    drop_params: list[str] = Field(default_factory=list)
    reject_params: list[str] = Field(default_factory=list)
    passthrough_params: list[str] = Field(default_factory=lambda: ["logit_bias", "top_k"])
    supports_stream_usage: bool = True
    supports_embeddings: bool = False
    model_prefix: str = ""
    model_id_prefix: str = ""
    extra_headers: dict[str, str] = Field(default_factory=dict)
    optional_headers: dict[str, str] = Field(default_factory=dict)
    credential_check_path: str = "/models"
    models_path: str | None = "/models"
    models_list_field: str = Field(default="data", min_length=1)
    models_id_field: str = Field(default="id", min_length=1)
    default_max_tokens: int = Field(default=4096, ge=1)
    quota_reset_tz: str | None = None
    error_rules: list[ErrorRuleSpec] = Field(default_factory=list)
    allowed_caller_headers: list[str] = Field(default_factory=list)


class VerificationSpec(_Strict):
    status: Literal["documented_unverified", "verified"]
    checked: str
    notes: str = ""


class ProviderSpec(_Strict):
    slug: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    display_name: str
    adapter_type: str
    base_url: str
    auth: AuthSpec = Field(default_factory=AuthSpec)
    quirks: QuirksSpec = Field(default_factory=QuirksSpec)
    is_local: bool = False
    base_url_variables: list[str] = Field(default_factory=list)
    base_url_overridable: bool = False
    free_tier_notes: str = ""
    docs_url: str = ""
    verification: VerificationSpec


class ProvidersFile(_Strict):
    catalog_version: str
    checked_date: str
    providers: list[ProviderSpec]


class PricingSpec(_Strict):
    input_usd_per_mtok: float = Field(ge=0)
    output_usd_per_mtok: float = Field(ge=0)


class ModelSpec(_Strict):
    provider: str
    model_id: str = Field(min_length=1)
    display_name: str
    context_window: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    capabilities: dict[Capability, CapabilityState] = Field(default_factory=dict)
    pricing: PricingSpec | None = None
    free_tier: bool | None = None
    lifecycle: Lifecycle = Lifecycle.UNKNOWN
    quality_tier: int | None = Field(default=None, ge=1, le=5)
    source: Literal["search_summary", "provider_api", "prior_knowledge", "synthetic"]
    #: date (YYYY-MM-DD) of an owner-authorized live validation (``keyladder live-check`` probes, confirmed
    #: by gateway requests). Only a model with this date may carry ``verified`` capability states; they are
    #: recorded with source ``catalog:live_probe`` and this date.
    live_probe: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    notes: str = ""


class ModelsFile(_Strict):
    catalog_version: str
    checked_date: str
    models: list[ModelSpec]


@dataclass(frozen=True, slots=True)
class CatalogModel:
    provider_slug: str
    model_id: str
    display_name: str
    context_window: int | None
    max_output_tokens: int | None
    capabilities: Mapping[Capability, CapabilityState]
    pricing: Pricing | None
    free_tier: bool | None
    lifecycle: Lifecycle
    quality_tier: int | None
    source: str
    notes: str
    live_probe: str | None = None

    def capability(self, cap: Capability) -> CapabilityState:
        return self.capabilities.get(cap, CapabilityState.UNKNOWN)


@dataclass(frozen=True, slots=True)
class ModelCatalog:
    catalog_version: str
    checked_date: str
    models: tuple[CatalogModel, ...]

    def for_provider(self, slug: str) -> list[CatalogModel]:
        return [m for m in self.models if m.provider_slug == slug]

    def get(self, provider_slug: str, model_id: str) -> CatalogModel | None:
        for m in self.models:
            if m.provider_slug == provider_slug and m.model_id == model_id:
                return m
        return None


class CatalogError(ValueError):
    pass


def _read_yaml(name: str, path: Path | None) -> Any:
    if path is not None:
        text = path.read_text(encoding="utf-8")
    else:
        text = resources.files("keyladder.catalog").joinpath(name).read_text(encoding="utf-8")
    return yaml.safe_load(text)


def _to_profile(spec: ProviderSpec) -> ProviderProfile:
    q = spec.quirks
    return ProviderProfile(
        slug=spec.slug,
        display_name=spec.display_name,
        adapter_type=spec.adapter_type,
        base_url=spec.base_url,
        auth=AuthScheme(kind=spec.auth.kind, header_name=spec.auth.header_name, prefix=spec.auth.prefix),
        quirks=ProfileQuirks(
            rename_params=dict(q.rename_params),
            drop_params=frozenset(q.drop_params),
            reject_params=frozenset(q.reject_params),
            passthrough_params=frozenset(q.passthrough_params),
            supports_stream_usage=q.supports_stream_usage,
            supports_embeddings=q.supports_embeddings,
            model_prefix=q.model_prefix,
            model_id_prefix=q.model_id_prefix,
            extra_headers=dict(q.extra_headers),
            optional_headers=dict(q.optional_headers),
            credential_check_path=q.credential_check_path,
            models_path=q.models_path,
            models_list_field=q.models_list_field,
            models_id_field=q.models_id_field,
            default_max_tokens=q.default_max_tokens,
            quota_reset_tz=q.quota_reset_tz,
            error_rules=tuple(ErrorRule(r.contains.lower(), r.error_class, r.status) for r in q.error_rules),
            allowed_caller_headers=frozenset(h.lower() for h in q.allowed_caller_headers),
        ),
        is_local=spec.is_local,
        base_url_variables=tuple(spec.base_url_variables),
        base_url_overridable=spec.base_url_overridable,
        free_tier_notes=spec.free_tier_notes,
        docs_url=spec.docs_url,
        verification=Verification(
            status=spec.verification.status, checked=spec.verification.checked, notes=spec.verification.notes
        ),
    )


@functools.cache
def _load_profiles_cached() -> tuple[ProviderProfile, ...]:
    return load_profiles()


def load_profiles(path: Path | None = None) -> tuple[ProviderProfile, ...]:
    raw = _read_yaml("providers.yaml", path)
    parsed = ProvidersFile.model_validate(raw)
    slugs = [p.slug for p in parsed.providers]
    if len(set(slugs)) != len(slugs):
        raise CatalogError("duplicate provider slug in providers.yaml")
    for p in parsed.providers:
        _check_quirks(p)
    return tuple(_to_profile(p) for p in parsed.providers)


#: request field names a quirk may refer to
QUIRK_PARAM_NAMES = frozenset(ChatCompletionRequest.model_fields) | {"messages[].name"}


def _check_quirks(p: ProviderSpec) -> None:
    """Fail loudly on any quirk that would otherwise be a silent no-op (typos)."""
    q = p.quirks
    if set(q.drop_params) & set(q.reject_params):
        raise CatalogError(f"{p.slug}: a parameter cannot be both dropped and rejected")
    for kind, names in (
        ("drop_params", q.drop_params),
        ("reject_params", q.reject_params),
        ("rename_params", list(q.rename_params)),
    ):
        unknown = sorted(set(names) - QUIRK_PARAM_NAMES)
        if unknown:
            raise CatalogError(f"{p.slug}: {kind} names unknown request fields: {', '.join(unknown)}")
    bad_targets = sorted(set(q.rename_params.values()) - set(ChatCompletionRequest.model_fields))
    if bad_targets:
        raise CatalogError(f"{p.slug}: rename_params targets unknown fields: {', '.join(bad_targets)}")
    unknown_pt = sorted(set(q.passthrough_params) - DEFAULT_PASSTHROUGH_FIELDS)
    if unknown_pt:
        raise CatalogError(
            f"{p.slug}: passthrough_params not in the passthrough allowlist: {', '.join(unknown_pt)}"
        )
    if q.quota_reset_tz is not None:
        try:
            ZoneInfo(q.quota_reset_tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise CatalogError(f"{p.slug}: unknown quota_reset_tz {q.quota_reset_tz!r}") from None
    _check_bundled_base_url(p)
    _check_endpoint_paths(p)


def _check_endpoint_paths(p: ProviderSpec) -> None:
    """Endpoint paths must resolve against the (rendered) base URL without leaving its host."""
    if not p.base_url:
        return
    url = p.base_url
    if p.base_url_variables:
        url = render_base_url(url, {v: "x" for v in p.base_url_variables})
    for kind, path in (
        ("credential_check_path", p.quirks.credential_check_path),
        ("models_path", p.quirks.models_path),
    ):
        if path is None:
            continue
        try:
            join_profile_path(url, path)
        except ValueError as exc:
            raise CatalogError(f"{p.slug}: {kind}: {exc}") from None


def _check_bundled_base_url(p: ProviderSpec) -> None:
    """Bundled base URLs pass the egress validator (no DNS here; templates rendered with a dummy value)."""
    if not p.base_url:
        if not p.base_url_overridable:
            raise CatalogError(f"{p.slug}: empty base_url requires base_url_overridable")
        return
    url = p.base_url
    if p.base_url_variables:
        url = render_base_url(url, {v: "x" for v in p.base_url_variables})
    try:
        validate_base_url(url, allow_local=p.is_local, resolve=False)
    except EgressError as exc:
        raise CatalogError(f"{p.slug}: base_url refused by egress policy: {exc.reason}") from None


def list_profiles() -> list[ProviderProfile]:
    """All bundled provider profiles (catalog order)."""
    return list(_load_profiles_cached())


def get_profile(slug: str) -> ProviderProfile:
    for p in _load_profiles_cached():
        if p.slug == slug:
            return p
    raise KeyError(slug)


@functools.cache
def _load_models_cached() -> ModelCatalog:
    return load_model_catalog_from()


def load_model_catalog_from(path: Path | None = None) -> ModelCatalog:
    raw = _read_yaml("models.yaml", path)
    parsed = ModelsFile.model_validate(raw)
    known = {p.slug for p in _load_profiles_cached()}
    seen: set[tuple[str, str]] = set()
    models: list[CatalogModel] = []
    for m in parsed.models:
        if m.provider not in known:
            raise CatalogError(f"model {m.model_id}: unknown provider {m.provider}")
        key = (m.provider, m.model_id)
        if key in seen:
            raise CatalogError(f"duplicate model {m.provider}/{m.model_id}")
        seen.add(key)
        if CapabilityState.VERIFIED in m.capabilities.values() and m.live_probe is None:
            raise CatalogError(
                f"{m.provider}/{m.model_id}: 'verified' needs a live_probe date (only live probes verify)"
            )
        models.append(
            CatalogModel(
                provider_slug=m.provider,
                model_id=m.model_id,
                display_name=m.display_name,
                context_window=m.context_window,
                max_output_tokens=m.max_output_tokens,
                capabilities=dict(m.capabilities),
                pricing=(
                    Pricing.from_usd_per_mtok(m.pricing.input_usd_per_mtok, m.pricing.output_usd_per_mtok)
                    if m.pricing
                    else None
                ),
                free_tier=m.free_tier,
                lifecycle=m.lifecycle,
                quality_tier=m.quality_tier,
                source=m.source,
                notes=m.notes,
                live_probe=m.live_probe,
            )
        )
    return ModelCatalog(parsed.catalog_version, parsed.checked_date, tuple(models))


def load_model_catalog() -> ModelCatalog:
    """The bundled model seed (cached)."""
    return _load_models_cached()
