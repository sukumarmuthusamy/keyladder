"""Immutable routing inputs. The integration layer maps DB rows into these; routing never touches the DB."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from keyladder.catalog.capabilities import Capability, CapabilityState, Lifecycle
from keyladder.catalog.pricing import Pricing

if TYPE_CHECKING:
    from keyladder.routing.config import RouteConfig

__all__ = [
    "CircuitState",
    "CredentialSnap",
    "DeploymentSnap",
    "GatewayPolicy",
    "HealthSnap",
    "ModelSnap",
    "Overrides",
    "Pricing",
    "RequestContext",
    "RoutingSnapshot",
]


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True, slots=True)
class HealthSnap:
    """Health of a deployment (or, for ``CredentialSnap.health``, of a credential).

    ``circuit=OPEN`` with ``opened_until <= now`` is treated as half-open by the engine (see
    ``routing.health.effective_circuit``). ``quarantined`` (credential level) is set by auth failures and
    cleared only by re-validation. ``disabled_reason`` (deployment level) is set by ``model_not_found``.
    """

    circuit: CircuitState = CircuitState.CLOSED
    opened_until: datetime | None = None
    cooldown_until: datetime | None = None
    ewma_latency_ms: float | None = None
    success_count: int = 0
    failure_count: int = 0
    consecutive_failures: int = 0
    trip_count: int = 0
    half_open_in_flight: bool = False
    quarantined: bool = False
    disabled_reason: str | None = None
    last_error_class: str | None = None
    #: when the current half-open probe was claimed (``on_probe_start``). A probe older than the
    #: health policy's ``probe_lease_s`` is treated as abandoned so the slot can never wedge.
    probe_started_at: datetime | None = None


HEALTHY = HealthSnap()


@dataclass(frozen=True, slots=True)
class CredentialSnap:
    id: str
    provider_slug: str
    name: str
    priority: int = 100
    enabled: bool = True
    pool_id: str | None = None
    allowed_project_ids: frozenset[str] | None = None
    allowed_model_ids: frozenset[str] | None = None
    paid_allowed: bool = False
    max_concurrency: int | None = None
    cooldown_until: datetime | None = None
    expires_at: datetime | None = None
    health: HealthSnap = HEALTHY
    #: how the provider bills this credential. ``free``: provider free tier (no charge);
    #: ``paid``: billing-enabled key, every call may cost money, even on a "free-tier" model;
    #: ``unknown`` (default): treated as paid when the model has known (non-zero) pricing.
    billing: Literal["free", "paid", "unknown"] = "unknown"
    #: False when the provider lacks a required base-URL variable (``provider_not_configured``).
    provider_configured: bool = True


@dataclass(frozen=True, slots=True)
class ModelSnap:
    id: str
    provider_slug: str
    model_id: str
    enabled: bool = True
    context_window: int | None = None
    max_output_tokens: int | None = None
    capabilities: Mapping[Capability, CapabilityState] = field(default_factory=dict)
    pricing: Pricing | None = None
    free_tier: bool | None = None
    lifecycle: Lifecycle = Lifecycle.ACTIVE
    quality_tier: int | None = None

    def capability(self, cap: Capability) -> CapabilityState:
        return self.capabilities.get(cap, CapabilityState.UNKNOWN)

    @property
    def qualified_id(self) -> str:
        return f"{self.provider_slug}/{self.model_id}"


@dataclass(frozen=True, slots=True)
class DeploymentSnap:
    credential: CredentialSnap
    model: ModelSnap
    rank_within_credential: int = 0
    health: HealthSnap = HEALTHY

    @property
    def id(self) -> str:
        return f"{self.credential.id}:{self.model.id}"

    @property
    def provider_slug(self) -> str:
        return self.model.provider_slug

    def label(self) -> str:
        return f"{self.model.provider_slug}/{self.model.model_id} via {self.credential.name}"


@dataclass(frozen=True, slots=True)
class GatewayPolicy:
    paid_usage_enabled: bool = False
    kill_switch: bool = False
    unknown_capability_policy: Literal["reject", "allow"] = "reject"


@dataclass(frozen=True, slots=True)
class Overrides:
    """Request-level overrides. Every field can only narrow routing."""

    provider: str | None = None
    max_attempts: int | None = None
    no_fallback: bool = False
    free_only: bool = False

    def __post_init__(self) -> None:
        if self.max_attempts is not None and self.max_attempts < 1:
            raise ValueError("Overrides.max_attempts must be >= 1")

    @property
    def is_empty(self) -> bool:
        return self == Overrides()


@dataclass(frozen=True, slots=True)
class RequestContext:
    project_id: str
    key_id: str
    #: aliases the key/project may use (``None`` = all).
    allowed_routes: frozenset[str] | None = None
    #: concrete models the key/project may use, as ``model_id`` or ``provider/model_id`` (``None`` = all).
    allowed_models: frozenset[str] | None = None
    may_use_reserve: bool = False
    overrides: Overrides = field(default_factory=Overrides)
    #: the key's per-request cost ceiling in micro-USD (``None`` = none); the route may set a lower one.
    max_cost_micro_usd: int | None = None


@dataclass(frozen=True, slots=True)
class RoutingSnapshot:
    deployments: tuple[DeploymentSnap, ...]
    routes: Mapping[str, RouteConfig] = field(default_factory=dict)
    policy: GatewayPolicy = field(default_factory=GatewayPolicy)
    #: persisted per-route counters for ``round_robin`` (keyed by route name).
    round_robin_counters: Mapping[str, int] = field(default_factory=dict)
    #: limit pre-check: scope keys already exhausted, e.g. ``credential:<id>``, ``pool:<id>``,
    #: ``model:<id>``, ``deployment:<id>``, ``provider:<slug>``.
    exhausted_scopes: frozenset[str] = frozenset()
    #: credential/pool level cooldowns (quota exhaustion), keyed like ``exhausted_scopes``.
    scope_cooldowns: Mapping[str, datetime] = field(default_factory=dict)
    version: str = ""
    #: names (``model_id`` and ``provider/model_id``) of catalog or owner models that no deployment
    #: serves, mapped to a client-safe explanation (``model_not_served``, e.g. "add a groq credential").
    unserved_models: Mapping[str, str] = field(default_factory=dict)
