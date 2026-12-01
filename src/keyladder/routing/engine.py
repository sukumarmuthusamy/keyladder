"""Deterministic routing planner (architecture section 4). Pure: snapshot in, plan out.

``plan()`` never performs I/O. Given the same inputs (snapshot, request, context, ``now``, ``seed``) it
returns the same plan, which makes the dry-run simulator exact.
"""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal

from keyladder.catalog.capabilities import TRUSTED_STATES, Capability, CapabilityState, Lifecycle
from keyladder.catalog.pricing import Pricing, cost_micro_usd
from keyladder.providers.base import CooldownScope, FallbackDecision
from keyladder.routing.config import RouteConfig, RouteTarget, Strategy, builtin_routes
from keyladder.routing.health import DEFAULT_POLICY, HealthPolicy, effective_circuit, probe_busy
from keyladder.routing.requirements import Requirements
from keyladder.routing.snapshot import (
    CircuitState,
    DeploymentSnap,
    Overrides,
    RequestContext,
    RoutingSnapshot,
)

#: Below this estimated input size a model with an unknown context window is assumed to fit.
UNKNOWN_CONTEXT_SAFE_TOKENS = 8192
#: Output tokens assumed for cost ceilings when neither the request nor the model states a maximum.
DEFAULT_MAX_OUTPUT_ESTIMATE = 4096

#: Reasons caused by transient health/limit state (a candidate rejected only for these was "eligible
#: originally" for the free-never-falls-to-paid rule).
TRANSIENT_REASONS = frozenset({"circuit_open", "circuit_half_open_busy", "cooldown", "limit_exhausted"})

Resolution = Literal["alias", "model", "provider_model", "unknown"]


@dataclass(frozen=True, slots=True)
class PlannedCandidate:
    deployment: DeploymentSnap
    position: int
    target_index: int
    is_paid: bool
    estimated_max_cost_micro_usd: int | None
    probe: bool = False
    rank_reasons: tuple[str, ...] = ()
    #: paid candidates only: the max output the cost ceiling was computed with. The adapter must send
    #: it upstream when the client did not set one (``AdapterRequest.max_output_tokens``), otherwise the
    #: reservation is not an upper bound.
    enforce_max_output_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class RejectedCandidate:
    deployment: DeploymentSnap
    target_index: int
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PlanError:
    code: Literal[
        "model_not_found",
        "model_not_served",
        "route_not_allowed_for_key",
        "kill_switch",
        "no_eligible_candidates",
    ]
    message: str


@dataclass(frozen=True, slots=True)
class RoutePlan:
    requested_model: str
    resolution: Resolution
    route_name: str | None
    strategy: Strategy
    candidates: tuple[PlannedCandidate, ...]
    rejected: tuple[RejectedCandidate, ...]
    max_attempts: int
    deadline_ms: int | None
    retry_uncertain: bool
    stream_first_byte_timeout_ms: int | None
    error: PlanError | None = None
    notes: tuple[str, ...] = ()
    snapshot_version: str = ""
    route: RouteConfig | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.candidates)

    def attempts(self) -> tuple[PlannedCandidate, ...]:
        """Candidates the executor may try (bounded by ``max_attempts``)."""
        return self.candidates[: max(self.max_attempts, 0)]

    def remaining_after(
        self,
        failed: PlannedCandidate,
        decision: FallbackDecision,
        *,
        history: Sequence[tuple[PlannedCandidate, FallbackDecision]] = (),
    ) -> tuple[PlannedCandidate, ...]:
        """Candidates still worth trying after ``failed`` failed with ``decision``.

        ``history`` lists earlier failed attempts of this request with their decisions; exclusions
        accumulate across all of them. Drops every attempted deployment; every deployment of a credential
        whose decision quarantines or cools down the credential (``auth_failed``, ``permission_denied``,
        ``quota_exhausted``); and every deployment of a pool under a pool cooldown. Returns ``()`` when
        ``decision`` does not allow fallback. ``max_attempts`` counts attempts made; the executor enforces it.
        """
        if not decision.fallback:
            return ()
        done: set[str] = set()
        creds: set[str] = set()
        pools: set[str] = set()
        for cand, dec in (*history, (failed, decision)):
            d = cand.deployment
            done.add(d.id)
            if dec.quarantine or dec.cooldown_scope is CooldownScope.CREDENTIAL:
                creds.add(d.credential.id)
            if dec.cooldown_scope is CooldownScope.POOL:
                if d.credential.pool_id is not None:
                    pools.add(d.credential.pool_id)
                else:
                    creds.add(d.credential.id)
        return tuple(
            c
            for c in self.candidates
            if c.deployment.id not in done
            and c.deployment.credential.id not in creds
            and (c.deployment.credential.pool_id is None or c.deployment.credential.pool_id not in pools)
        )

    def explain(self) -> list[str]:
        """Stable, human-readable explanation (one line per fact)."""
        lines = [
            f"plan model={self.requested_model} resolution={self.resolution} route={self.route_name or '-'} "
            f"strategy={self.strategy} max_attempts={self.max_attempts}"
        ]
        for note in self.notes:
            lines.append(f"note: {note}")
        for c in self.candidates:
            cost = (
                "unknown" if c.estimated_max_cost_micro_usd is None else str(c.estimated_max_cost_micro_usd)
            )
            flags = ["paid" if c.is_paid else "free", f"est_max_cost_micro_usd={cost}"]
            if c.probe:
                flags.append("half_open_probe")
            reasons = ", ".join(c.rank_reasons) if c.rank_reasons else "-"
            head = f"candidate {c.position}: {c.deployment.label()}"
            lines.append(f"{head} [target {c.target_index}; {'; '.join(flags)}] rank: {reasons}")
        for r in self.rejected:
            lines.append(
                f"rejected: {r.deployment.label()} [target {r.target_index}] reasons: {', '.join(r.reasons)}"
            )
        if self.error is not None:
            lines.append(f"error: {self.error.code}: {self.error.message}")
        return lines


# --------------------------------------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------------------------------------


def resolve_routes(snapshot: RoutingSnapshot) -> dict[str, RouteConfig]:
    routes = builtin_routes()
    routes.update(snapshot.routes)
    return routes


def _resolve_concrete(
    requested: str, deployments: Sequence[DeploymentSnap]
) -> tuple[Resolution, RouteTarget | None]:
    providers = {d.provider_slug for d in deployments}
    if "/" in requested:
        prefix, rest = requested.split("/", 1)
        if prefix in providers and any(
            d.provider_slug == prefix and d.model.model_id == rest for d in deployments
        ):
            return "provider_model", RouteTarget(provider=prefix, model=rest)
    if any(d.model.model_id == requested for d in deployments):
        return "model", RouteTarget(model=requested)
    return "unknown", None


def _target_matches(t: RouteTarget, d: DeploymentSnap) -> bool:
    if t.provider is not None and d.provider_slug != t.provider:
        return False
    if t.model is not None and t.model not in (d.model.model_id, d.model.qualified_id):
        return False
    return not (
        t.credentials is not None
        and d.credential.name not in t.credentials
        and d.credential.id not in t.credentials
    )


def _sort_key(d: DeploymentSnap) -> tuple[int, int, str, str, str]:
    """Total order: ``(priority, rank_within_credential, credential.id, model.id, deployment id)``, so the
    plan never depends on the order of ``snapshot.deployments``."""
    return (d.credential.priority, d.rank_within_credential, d.credential.id, d.model.id, d.id)


# --------------------------------------------------------------------------------------------------------
# Filters
# --------------------------------------------------------------------------------------------------------


def _capability_reason(cap: Capability, state: CapabilityState, allow_unknown: bool) -> str | None:
    if state in TRUSTED_STATES:
        return None
    if cap is Capability.CHAT and state is CapabilityState.INFERRED:
        return None  # a model listed by a chat-completions endpoint is inferred to chat
    if state is CapabilityState.UNSUPPORTED:
        return f"missing_capability:{cap.value}"
    if allow_unknown:
        return None
    return f"capability_unknown:{cap.value}"


def paid_reason(free_tier: bool | None, billing: str, pricing: Pricing | None) -> str | None:
    """Why a (credential, model) pair may cost money, or ``None`` if it is free. The single paid rule,
    shared by the routing engine and ``keyladder live-check``:

    * the model is not explicitly free-tier (``free_tier`` false *or unknown*);
    * the credential is billing-enabled (``billing="paid"``), even on a "free-tier" model;
    * the credential's billing is unknown and the model has a non-zero price.
    """
    if free_tier is not True:
        return "paid model" if free_tier is False else "free tier unknown"
    if billing == "paid":
        return "billing-enabled credential"
    priced = pricing is not None and (
        pricing.input_micro_usd_per_mtok > 0 or pricing.output_micro_usd_per_mtok > 0
    )
    if billing == "unknown" and priced:
        return "credential billing unknown and the model has a price"
    return None


def deployment_is_paid(free_tier: bool | None, billing: str, pricing: Pricing | None) -> bool:
    return paid_reason(free_tier, billing, pricing) is not None


def is_paid(d: DeploymentSnap) -> bool:
    """Whether calling this deployment may cost money (see :func:`paid_reason`)."""
    return deployment_is_paid(d.model.free_tier, d.credential.billing, d.model.pricing)


def max_output_for_estimate(d: DeploymentSnap, reqs: Requirements) -> int:
    return reqs.requested_max_output or d.model.max_output_tokens or DEFAULT_MAX_OUTPUT_ESTIMATE


def estimate_max_cost(d: DeploymentSnap, reqs: Requirements) -> int | None:
    """Upper bound in micro-USD: ``input_est*in_rate + max_output*out_rate`` (rounded up).

    ``max_output`` = requested max output, else the model's max output, else 4096. Free deployments
    without pricing cost 0; paid deployments without pricing return ``None`` (unknown).
    """
    pricing = d.model.pricing
    if pricing is None:
        return None if is_paid(d) else 0
    return cost_micro_usd(pricing, reqs.estimated_input_tokens, max_output_for_estimate(d, reqs))


def cost_ceiling(route: RouteConfig, ctx: RequestContext) -> int | None:
    """The per-request cost ceiling: the lower of the route's and the key's ``max_cost_micro_usd``."""
    values = [v for v in (route.max_cost_micro_usd, ctx.max_cost_micro_usd) if v is not None]
    return min(values) if values else None


def _allowed_for_key(ctx: RequestContext, d: DeploymentSnap, *, concrete: bool) -> bool:
    """Key/project model scope. A key restricted to aliases (``allowed_routes`` set) without an explicit
    ``allowed_models`` list may not pin concrete models: otherwise pinning would bypass the allowed
    routes' filters (free_only, provider deny lists)."""
    allowed = ctx.allowed_models
    if allowed is None:
        return not (concrete and ctx.allowed_routes is not None)
    return d.model.model_id in allowed or d.model.qualified_id in allowed


def _filter_reasons(
    d: DeploymentSnap,
    reqs: Requirements,
    route: RouteConfig,
    snapshot: RoutingSnapshot,
    ctx: RequestContext,
    now: datetime,
    allow_unknown: bool,
    free_only: bool,
    concrete: bool,
    health_policy: HealthPolicy,
) -> tuple[list[str], bool]:
    """All reasons a deployment is not usable (empty = eligible) and whether it would be a probe."""
    reasons: list[str] = []
    cred, model, health = d.credential, d.model, d.health
    ov = ctx.overrides
    # 1. hard security constraints and narrowing overrides
    if snapshot.policy.kill_switch:
        reasons.append("kill_switch")
    if ov.provider is not None and d.provider_slug != ov.provider:
        reasons.append("override_provider_pin")
    f = route.filters
    if d.provider_slug in f.providers_deny or (
        f.providers_allow is not None and d.provider_slug not in f.providers_allow
    ):
        reasons.append("provider_denied")
    if not _allowed_for_key(ctx, d, concrete=concrete):
        reasons.append("model_not_allowed_for_key")
    if cred.allowed_project_ids is not None and ctx.project_id not in cred.allowed_project_ids:
        reasons.append("credential_project_denied")
    # 2. credential / model state
    if not cred.provider_configured:
        reasons.append("provider_not_configured")
    if not cred.enabled:
        reasons.append("credential_disabled")
    if cred.expires_at is not None and cred.expires_at <= now:
        reasons.append("credential_expired")
    if cred.allowed_model_ids is not None and not (
        model.model_id in cred.allowed_model_ids or model.id in cred.allowed_model_ids
    ):
        reasons.append("credential_model_denied")
    if cred.health.quarantined:
        reasons.append("credential_quarantined")
    if not model.enabled:
        reasons.append("model_disabled")
    if model.lifecycle is Lifecycle.RETIRED:
        reasons.append("model_retired")
    if health.disabled_reason:
        reasons.append("deployment_disabled")
    # 3. capabilities and limits of the model (the request's, then the route's own requirements)
    for cap in dict.fromkeys((*reqs.required_capabilities(), *f.require_capabilities)):
        r = _capability_reason(cap, model.capability(cap), allow_unknown)
        if r:
            reasons.append(r)
    needed = reqs.estimated_input_tokens + (reqs.requested_max_output or 0)
    if model.context_window is not None:
        if needed > model.context_window:
            reasons.append("context_window_exceeded")
    elif reqs.estimated_input_tokens > UNKNOWN_CONTEXT_SAFE_TOKENS and not allow_unknown:
        reasons.append("capability_unknown:context_window")
    if (
        reqs.requested_max_output is not None
        and model.max_output_tokens is not None
        and reqs.requested_max_output > model.max_output_tokens
    ):
        reasons.append("max_output_exceeded")
    # 4. free / quality / paid
    paid = is_paid(d)
    if free_only and paid:
        reasons.append("free_only")
    if f.min_quality_tier is not None and (
        model.quality_tier is None or model.quality_tier < f.min_quality_tier
    ):
        reasons.append("quality_below_floor")
    if paid:
        if not snapshot.policy.paid_usage_enabled:
            reasons.append("paid_disabled")
        if not cred.paid_allowed:
            reasons.append("credential_paid_not_allowed")
        if model.pricing is None:
            reasons.append("price_unknown")
        # Per-request cost ceiling (paid only: a free deployment costs nothing; an unknown price is
        # already refused above).
        ceiling = cost_ceiling(route, ctx)
        est = estimate_max_cost(d, reqs)
        if ceiling is not None and est is not None and est > ceiling:
            reasons.append("cost_ceiling_exceeded")
    # 5. transient health and limits
    probe = False
    state = effective_circuit(health, now)
    if state is CircuitState.OPEN:
        reasons.append("circuit_open")
    elif state is CircuitState.HALF_OPEN:
        if probe_busy(health, now, health_policy):
            reasons.append("circuit_half_open_busy")
        else:
            probe = True
    cooldowns = [health.cooldown_until, cred.cooldown_until, cred.health.cooldown_until]
    scope_keys = [
        f"deployment:{d.id}",
        f"credential:{cred.id}",
        f"model:{model.id}",
        f"provider:{d.provider_slug}",
    ]
    if cred.pool_id:
        scope_keys.append(f"pool:{cred.pool_id}")
    cooldowns.extend(snapshot.scope_cooldowns.get(k) for k in scope_keys)
    if any(c is not None and c > now for c in cooldowns):
        reasons.append("cooldown")
    if any(k in snapshot.exhausted_scopes for k in scope_keys):
        reasons.append("limit_exhausted")
    return reasons, probe


# --------------------------------------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------------------------------------


@dataclass
class _Survivor:
    deployment: DeploymentSnap
    target_index: int
    base_index: int
    probe: bool
    paid: bool
    cost: int | None
    weight: float


def _rank(
    strategy: Strategy, survivors: list[_Survivor], *, counter: int, seed: int
) -> list[tuple[_Survivor, tuple[str, ...]]]:
    if not survivors:
        return []
    if strategy == "priority":
        return [(s, (f"priority:{s.base_index}",)) for s in survivors]
    if strategy == "round_robin":
        k = counter % len(survivors)
        rotated = survivors[k:] + survivors[:k]
        return [(s, (f"round_robin:offset={k}",)) for s in rotated]
    if strategy == "weighted":
        rng = random.Random(seed)  # noqa: S311 - deterministic ordering, not security-sensitive
        keyed: list[tuple[float, int, _Survivor]] = []
        for s in survivors:
            u = rng.random()
            key = math.log(u) / s.weight if u > 0 else -math.inf  # Efraimidis-Spirakis (log form)
            keyed.append((key, s.base_index, s))
        keyed.sort(key=lambda t: (-t[0], t[1]))
        return [(s, (f"weighted:w={s.weight:g}",)) for _, _, s in keyed]
    if strategy == "latency":
        known = [
            s.deployment.health.ewma_latency_ms
            for s in survivors
            if s.deployment.health.ewma_latency_ms is not None
        ]
        prior = statistics.median(known) if known else 0.0

        def lat(s: _Survivor) -> tuple[float, int]:
            v = s.deployment.health.ewma_latency_ms
            return (prior if v is None else v, s.base_index)

        out = sorted(survivors, key=lat)
        return [
            (
                s,
                (
                    "latency:no_data(prior=median)"
                    if s.deployment.health.ewma_latency_ms is None
                    else f"latency:ewma_ms={s.deployment.health.ewma_latency_ms:.0f}",
                ),
            )
            for s in out
        ]
    if strategy == "cost":
        out = sorted(survivors, key=lambda s: (math.inf if s.cost is None else s.cost, s.base_index))
        return [(s, (f"cost:est_max_micro_usd={'unknown' if s.cost is None else s.cost}",)) for s in out]
    # reliability: Laplace-smoothed success rate; no data = 0.5 (neutral prior, not best)

    def score(s: _Survivor) -> float:
        h = s.deployment.health
        return (h.success_count + 1) / (h.success_count + h.failure_count + 2)

    out = sorted(survivors, key=lambda s: (-score(s), s.base_index))
    return [(s, (f"reliability:score={score(s):.3f}",)) for s in out]


# --------------------------------------------------------------------------------------------------------
# plan()
# --------------------------------------------------------------------------------------------------------


def _empty_plan(
    requested: str,
    resolution: Resolution,
    route_name: str | None,
    route: RouteConfig,
    error: PlanError,
    snapshot: RoutingSnapshot,
    rejected: tuple[RejectedCandidate, ...] = (),
    notes: tuple[str, ...] = (),
) -> RoutePlan:
    return RoutePlan(
        requested_model=requested,
        resolution=resolution,
        route_name=route_name,
        strategy=route.strategy,
        candidates=(),
        rejected=rejected,
        max_attempts=0,
        deadline_ms=route.deadline_ms,
        retry_uncertain=route.retry_uncertain,
        stream_first_byte_timeout_ms=route.stream_first_byte_timeout_ms,
        error=error,
        notes=notes,
        snapshot_version=snapshot.version,
        route=route,
    )


def plan(
    reqs: Requirements,
    requested_model: str,
    snapshot: RoutingSnapshot,
    ctx: RequestContext,
    now: datetime,
    seed: int,
    *,
    health_policy: HealthPolicy = DEFAULT_POLICY,
) -> RoutePlan:
    """Build an ordered, explained candidate plan. See docs/routing.md for the precedence rules."""
    routes = resolve_routes(snapshot)
    deployments = snapshot.deployments
    notes: list[str] = []
    route_name: str | None
    if requested_model in routes:
        resolution: Resolution = "alias"
        route_name = requested_model
        route = routes[requested_model]
        if ctx.allowed_routes is not None and requested_model not in ctx.allowed_routes:
            return _empty_plan(
                requested_model,
                resolution,
                route_name,
                route,
                PlanError(
                    "route_not_allowed_for_key", f"route '{requested_model}' is not allowed for this key"
                ),
                snapshot,
            )
    else:
        resolution, target = _resolve_concrete(requested_model, deployments)
        route_name = None
        if target is None:
            unserved = snapshot.unserved_models.get(requested_model)
            unknown = (
                PlanError("model_not_served", unserved)
                if unserved is not None
                else PlanError("model_not_found", f"no route or model named '{requested_model}'")
            )
            return _empty_plan(requested_model, "unknown", None, RouteConfig(), unknown, snapshot)
        # A concrete model is a pin: only that model's deployments, never another model.
        route = RouteConfig(targets=(target,), allow_model_fallback=False)

    allow_unknown = (route.unknown_capability or snapshot.policy.unknown_capability_policy) == "allow"
    concrete = resolution != "alias"

    # Candidate expansion: (target index, priority, rank_within_credential, credential.id, model.id, id)
    expanded: list[tuple[int, DeploymentSnap, float]] = []
    seen: set[str] = set()
    for ti, t in enumerate(route.targets):
        matched = sorted((d for d in deployments if _target_matches(t, d)), key=_sort_key)
        if not matched:
            notes.append(f"target {ti} matched no deployments")
        for d in matched:
            if d.id in seen:
                continue
            seen.add(d.id)
            expanded.append((ti, d, t.weight or 1.0))

    def evaluate(c: RequestContext) -> list[tuple[int, DeploymentSnap, float, list[str], bool]]:
        ov = c.overrides
        free_only = route.filters.free_only or ov.free_only
        out = []
        for ti, d, w in expanded:
            reasons, probe = _filter_reasons(
                d, reqs, route, snapshot, c, now, allow_unknown, free_only, concrete, health_policy
            )
            out.append((ti, d, w, reasons, probe))
        # Free never silently falls to paid.
        free_viable = any(
            not is_paid(d) and all(r in TRANSIENT_REASONS for r in reasons) for _, d, _, reasons, _ in out
        )
        if free_viable and not route.allow_paid_fallback:
            for _, d, _, reasons, _ in out:
                if is_paid(d):
                    reasons.append("paid_fallback_not_allowed")
        # Model fallback: aliases with allow_model_fallback=false, or a no-fallback override. The "first"
        # model is the first one that is eligible apart from transient health/limit state, so a cooldown
        # on it never silently switches the client to another model.
        if ((not route.allow_model_fallback) or ov.no_fallback) and resolution == "alias":
            first_model = next(
                (d.model.id for _, d, _, rs, _ in out if all(r in TRANSIENT_REASONS for r in rs)), None
            )
            if first_model is not None:
                for _, d, _, rs, _ in out:
                    if d.model.id != first_model:
                        rs.append("model_fallback_disabled")
        return out

    # Overrides may only narrow: evaluate without them first, then with them, and keep a candidate only
    # if both evaluations accept it (candidates(override) is a subset of candidates(no override)).
    base = evaluate(replace(ctx, overrides=Overrides()))
    evaluated = base
    if not ctx.overrides.is_empty:
        narrowed = evaluate(ctx)
        evaluated = []
        for (ti, d, w, base_reasons, probe), (_, _, _, ov_reasons, _) in zip(base, narrowed, strict=True):
            merged = list(dict.fromkeys([*ov_reasons, *base_reasons])) if base_reasons else ov_reasons
            evaluated.append((ti, d, w, merged, probe))
    ov = ctx.overrides

    survivors: list[_Survivor] = []
    rejected: list[RejectedCandidate] = []
    for ti, d, w, reasons, probe in evaluated:
        if reasons:
            rejected.append(RejectedCandidate(d, ti, tuple(dict.fromkeys(reasons))))
        else:
            survivors.append(
                _Survivor(d, ti, len(survivors), probe, is_paid(d), estimate_max_cost(d, reqs), w)
            )
    enforce = {s.deployment.id: max_output_for_estimate(s.deployment, reqs) for s in survivors if s.paid}

    counter = snapshot.round_robin_counters.get(route_name or requested_model, 0)
    ranked = _rank(route.strategy, survivors, counter=counter, seed=seed)
    candidates = tuple(
        PlannedCandidate(
            deployment=s.deployment,
            position=i + 1,
            target_index=s.target_index,
            is_paid=s.paid,
            estimated_max_cost_micro_usd=s.cost,
            probe=s.probe,
            rank_reasons=reasons,
            enforce_max_output_tokens=enforce.get(s.deployment.id),
        )
        for i, (s, reasons) in enumerate(ranked)
    )

    max_attempts = route.max_attempts
    if ov.max_attempts is not None:
        max_attempts = min(max_attempts, max(1, ov.max_attempts))
    if ov.no_fallback:
        max_attempts = 1
    if allow_unknown:
        notes.append("unknown capabilities allowed by route policy")

    error: PlanError | None = None
    if snapshot.policy.kill_switch:
        error = PlanError("kill_switch", "the gateway kill switch is engaged")
    elif not candidates:
        error = PlanError("no_eligible_candidates", "no deployment satisfies the request and policy")
    return RoutePlan(
        requested_model=requested_model,
        resolution=resolution,
        route_name=route_name,
        strategy=route.strategy,
        candidates=candidates if error is None else (),
        rejected=tuple(rejected),
        max_attempts=max_attempts if error is None else 0,
        deadline_ms=route.deadline_ms,
        retry_uncertain=route.retry_uncertain,
        stream_first_byte_timeout_ms=route.stream_first_byte_timeout_ms,
        error=error,
        notes=tuple(notes),
        snapshot_version=snapshot.version,
        route=route,
    )


#: Signature for callers that want to inject a planner (simulator, tests).
Planner = Callable[[Requirements, str, RoutingSnapshot, RequestContext, datetime, int], RoutePlan]
