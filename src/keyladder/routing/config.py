"""Route configuration schema (versioned JSON) and built-in presets. See docs/routing.md."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from keyladder.catalog.capabilities import Capability

Strategy = Literal["priority", "round_robin", "weighted", "latency", "cost", "reliability"]
MAX_ATTEMPTS_HARD_CAP = 10
#: What a route (alias) name may look like; also what ``model`` must look like for a draft dry run.
ROUTE_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"
#: Upper bound for ``max_cost_micro_usd`` ceilings (1,000 USD per request).
MAX_COST_CEILING_MICRO_USD = 1_000_000_000


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RouteTarget(_Strict):
    """A model selector. Empty selector = every deployment. ``credentials`` (names or ids) narrows the
    credentials used; ordering is always by credential priority."""

    provider: str | None = Field(default=None, min_length=1, max_length=64)
    model: str | None = Field(default=None, min_length=1, max_length=256)
    credentials: tuple[str, ...] | None = None
    weight: float | None = Field(default=None, gt=0, le=1_000_000)


class RouteFilters(_Strict):
    free_only: bool = False
    #: 1 (lowest) .. 5 (highest); models with unknown quality are rejected when set.
    min_quality_tier: int | None = Field(default=None, ge=1, le=5)
    providers_allow: tuple[str, ...] | None = None
    providers_deny: tuple[str, ...] = ()
    #: capabilities every candidate must have, whatever the request asks for (``exact`` and ``reasoning``
    #: presets). Checked like request-derived capabilities, so the route's unknown-capability policy applies.
    require_capabilities: tuple[Capability, ...] = ()


class RouteConfig(_Strict):
    version: Literal[1] = 1
    description: str = Field(default="", max_length=500)
    strategy: Strategy = "priority"
    targets: tuple[RouteTarget, ...] = Field(default=(RouteTarget(),), min_length=1, max_length=64)
    filters: RouteFilters = Field(default_factory=RouteFilters)
    max_attempts: int = Field(default=3, ge=1, le=MAX_ATTEMPTS_HARD_CAP)
    deadline_ms: int | None = Field(default=120_000, ge=100, le=3_600_000)
    #: aliases: may later targets use a different model than the first eligible one?
    allow_model_fallback: bool = True
    #: may a request that free candidates could serve fall back to paid candidates?
    allow_paid_fallback: bool = False
    #: ``None`` = gateway policy. ``allow`` accepts inferred/unknown capability states.
    unknown_capability: Literal["reject", "allow"] | None = None
    #: allow fallback after a read timeout (the upstream may have processed and billed the request).
    retry_uncertain: bool = False
    stream_first_byte_timeout_ms: int | None = Field(default=30_000, ge=100, le=600_000)
    #: per-request cost ceiling: a candidate whose estimated maximum cost (micro-USD) is above it is
    #: rejected with ``cost_ceiling_exceeded``. ``None`` = no ceiling. A key may set a lower one.
    max_cost_micro_usd: int | None = Field(default=None, ge=0, le=MAX_COST_CEILING_MICRO_USD)

    @model_validator(mode="after")
    def _weights_only_for_weighted(self) -> RouteConfig:
        if self.strategy != "weighted" and any(t.weight is not None for t in self.targets):
            raise ValueError("target weights are only meaningful with strategy 'weighted'")
        return self


def parse_route_config(data: Any) -> RouteConfig:
    return RouteConfig.model_validate(data)


def builtin_routes() -> dict[str, RouteConfig]:
    """Presets available unless the owner defines a route with the same name."""
    return {
        "auto": RouteConfig(
            description="All enabled deployments by credential priority.", strategy="priority"
        ),
        "free": RouteConfig(
            description="Only free-tier deployments, by credential priority.",
            strategy="priority",
            filters=RouteFilters(free_only=True),
        ),
        "fast": RouteConfig(description="Lowest observed latency first.", strategy="latency"),
        "cheap": RouteConfig(description="Lowest estimated maximum cost first.", strategy="cost"),
        "reliable": RouteConfig(description="Highest observed success rate first.", strategy="reliability"),
        "reasoning": RouteConfig(
            description="Only deployments with the reasoning capability, by credential priority.",
            strategy="priority",
            filters=RouteFilters(require_capabilities=(Capability.REASONING,)),
        ),
        "exact": RouteConfig(
            description=(
                "Strict structured output: only deployments with documented json_schema support, by "
                "credential priority; never falls back to a model without it."
            ),
            strategy="priority",
            filters=RouteFilters(require_capabilities=(Capability.JSON_SCHEMA,)),
            unknown_capability="reject",
        ),
    }


BUILTIN_ROUTE_NAMES = frozenset(builtin_routes())
