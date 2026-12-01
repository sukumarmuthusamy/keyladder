from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from keyladder.catalog.capabilities import Capability, CapabilityState, Lifecycle
from keyladder.catalog.pricing import Pricing
from keyladder.providers.base import ErrorClass
from keyladder.routing.config import (
    RouteConfig,
    RouteFilters,
    RouteTarget,
    builtin_routes,
    parse_route_config,
)
from keyladder.routing.engine import plan
from keyladder.routing.health import on_failure, on_success
from keyladder.routing.requirements import Requirements, derive_requirements
from keyladder.routing.snapshot import (
    CircuitState,
    GatewayPolicy,
    HealthSnap,
    Overrides,
    RequestContext,
    RoutingSnapshot,
)

from .helpers import ALL_DOCUMENTED, NOW, chat_req, cred, dep, model

CTX = RequestContext(project_id="p1", key_id="k1")
TEXT = Requirements(estimated_input_tokens=100)
TOOLS = Requirements(tools=True, estimated_input_tokens=100)

# The ladder from the product brief: Gemini Primary -> Gemini Secondary -> NVIDIA -> OpenRouter -> Groq
G1 = cred("g1", "gemini", priority=1, name="Gemini Primary")
G2 = cred("g2", "gemini", priority=2, name="Gemini Secondary")
NV = cred("nv", "nvidia", priority=3, name="NVIDIA")
OR = cred("or", "openrouter", priority=4, name="OpenRouter")
GQ = cred("gq", "groq", priority=5, name="Groq")
GM = model("gemini-flash", "gemini")
NVM = model("nv-llama", "nvidia", model_id="meta/llama-3.3-70b-instruct")
ORM = model("or-llama", "openrouter", model_id="meta-llama/llama-3.3-70b-instruct:free")
GQM = model("gq-llama", "groq", model_id="llama-3.3-70b-versatile")


def ladder(**overrides):  # type: ignore[no-untyped-def]
    creds = {"g1": G1, "g2": G2, "nv": NV, "or": OR, "gq": GQ}
    healths = overrides.pop("health", {})
    creds.update(overrides)
    pairs = [("g1", GM), ("g2", GM), ("nv", NVM), ("or", ORM), ("gq", GQM)]
    return RoutingSnapshot(deployments=tuple(dep(creds[c], m, health=healths.get(c)) for c, m in pairs))


def order(p) -> list[str]:  # type: ignore[no-untyped-def]
    return [c.deployment.credential.id for c in p.candidates]


def reasons(p, cid: str) -> tuple[str, ...]:  # type: ignore[no-untyped-def]
    return next(r.reasons for r in p.rejected if r.deployment.credential.id == cid)


def run(reqs=TEXT, model_name="auto", snap=None, ctx=CTX, seed=0, now=NOW):  # type: ignore[no-untyped-def]
    return plan(reqs, model_name, snap or ladder(), ctx, now, seed)


# ---------------------------------------------------------------- priority ladder


def test_strict_priority_across_five_credentials_two_plus_providers() -> None:
    p = run()
    assert p.ok and order(p) == ["g1", "g2", "nv", "or", "gq"]
    assert p.resolution == "alias" and p.route_name == "auto" and p.max_attempts == 3
    assert [c.position for c in p.candidates] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"g1": replace(G1, enabled=False)}, "credential_disabled"),
        ({"g1": replace(G1, cooldown_until=NOW + timedelta(seconds=30))}, "cooldown"),
        ({"g1": replace(G1, expires_at=NOW)}, "credential_expired"),
        (
            {
                "health": {
                    "g1": HealthSnap(circuit=CircuitState.OPEN, opened_until=NOW + timedelta(seconds=30))
                }
            },
            "circuit_open",
        ),
        ({"health": {"g1": HealthSnap(cooldown_until=NOW + timedelta(seconds=5))}}, "cooldown"),
        ({"g1": replace(G1, health=HealthSnap(quarantined=True))}, "credential_quarantined"),
        ({"g1": replace(G1, allowed_project_ids=frozenset({"other"}))}, "credential_project_denied"),
    ],
)
def test_secondary_chosen_when_primary_unusable(change, reason) -> None:  # type: ignore[no-untyped-def]
    p = run(snap=ladder(**change))
    assert order(p)[0] == "g2"
    assert reason in reasons(p, "g1")


def test_return_to_primary_after_recovery() -> None:
    h = HealthSnap()
    for _ in range(3):
        h = on_failure(h, ErrorClass.UPSTREAM_UNAVAILABLE, retry_after_s=None, now=NOW).health
    assert h.circuit is CircuitState.OPEN
    assert order(run(snap=ladder(health={"g1": h})))[0] == "g2"
    later = NOW + timedelta(seconds=31)
    probe_plan = run(snap=ladder(health={"g1": h}), now=later)
    assert order(probe_plan)[0] == "g1" and probe_plan.candidates[0].probe  # half-open probe first
    busy = replace(h, half_open_in_flight=True)
    assert "circuit_half_open_busy" in reasons(run(snap=ladder(health={"g1": busy}), now=later), "g1")
    healed = on_success(h, latency_ms=100, now=later)
    p = run(snap=ladder(health={"g1": healed}), now=later)
    assert order(p)[0] == "g1" and not p.candidates[0].probe
    # rate-limit cooldown expiry also restores the primary
    rl = on_failure(HealthSnap(), ErrorClass.RATE_LIMITED, retry_after_s=10, now=NOW).health
    assert order(run(snap=ladder(health={"g1": rl})))[0] == "g2"
    assert order(run(snap=ladder(health={"g1": rl}), now=NOW + timedelta(seconds=11)))[0] == "g1"


def test_scope_cooldowns_and_exhausted_limits() -> None:
    snap = replace(
        ladder(),
        scope_cooldowns={"credential:g1": NOW + timedelta(hours=1)},
        exhausted_scopes=frozenset({"pool:pg"}),
    )
    p = run(snap=snap)
    assert "cooldown" in reasons(p, "g1")
    pooled = ladder(g2=replace(G2, pool_id="pg"))
    p = run(snap=replace(pooled, exhausted_scopes=frozenset({"pool:pg"})))
    assert "limit_exhausted" in reasons(p, "g2")


# ---------------------------------------------------------------- capabilities


def test_tools_request_never_planned_on_non_tool_model() -> None:
    no_tools = model(
        "nv-llama", "nvidia", caps={**ALL_DOCUMENTED, Capability.TOOLS: CapabilityState.UNSUPPORTED}
    )
    unknown = model(
        "or-llama", "openrouter", caps={**ALL_DOCUMENTED, Capability.TOOLS: CapabilityState.UNKNOWN}
    )
    snap = RoutingSnapshot(deployments=(dep(NV, no_tools), dep(OR, unknown), dep(GQ, GQM)))
    p = run(reqs=TOOLS, snap=snap)
    assert order(p) == ["gq"]
    assert reasons(p, "nv") == ("missing_capability:tools",)
    assert reasons(p, "or") == ("capability_unknown:tools",)
    # unknown allowed by route -> still never the unsupported one
    allow = replace(snap, routes={"agent": RouteConfig(unknown_capability="allow")})
    p2 = run(reqs=TOOLS, model_name="agent", snap=allow)
    assert order(p2) == ["or", "gq"] and "missing_capability:tools" in reasons(p2, "nv")
    # gateway-level policy also works; inferred counts as uncertain
    inferred = model(
        "or-llama", "openrouter", caps={**ALL_DOCUMENTED, Capability.TOOLS: CapabilityState.INFERRED}
    )
    gw = RoutingSnapshot(
        deployments=(dep(OR, inferred),), policy=GatewayPolicy(unknown_capability_policy="allow")
    )
    assert order(run(reqs=TOOLS, snap=gw)) == ["or"]
    assert not run(reqs=TOOLS, snap=RoutingSnapshot(deployments=(dep(OR, inferred),))).ok


def test_verified_counts_and_derived_requirements() -> None:
    req = chat_req(
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "x"},
                    {"type": "image_url", "image_url": {"url": "https://i"}},
                ],
            }
        ],
        tools=[{"type": "function", "function": {"name": "f"}}],
        tool_choice="required",
        parallel_tool_calls=True,
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "s", "schema": {"type": "object"}, "strict": True},
        },
        stream=True,
        reasoning_effort="high",
        max_tokens=50,
    )
    r = derive_requirements(req)
    assert r.required_capabilities() == (
        Capability.CHAT,
        Capability.STREAMING,
        Capability.TOOLS,
        Capability.TOOL_CHOICE,
        Capability.PARALLEL_TOOLS,
        Capability.JSON_SCHEMA,
        Capability.VISION,
        Capability.REASONING,
    )
    assert r.json_schema_strict and r.requested_max_output == 50 and r.estimated_input_tokens > 2000
    verified = model("v", "gemini", caps={c: CapabilityState.VERIFIED for c in Capability})
    assert order(run(reqs=r, snap=RoutingSnapshot(deployments=(dep(G1, verified),)))) == ["g1"]
    # tool_choice "none" still sends tool definitions upstream, so tools are still required (review M9)
    none = derive_requirements(
        chat_req(tools=[{"type": "function", "function": {"name": "f"}}], tool_choice="none")
    )
    assert none.tools is True and not none.tool_choice_required


@pytest.mark.parametrize(
    ("reqs", "cap"),
    [
        (Requirements(json_schema=True), "json_schema"),
        (Requirements(json_object=True), "json_object"),
        (Requirements(vision=True), "vision"),
        (Requirements(reasoning=True), "reasoning"),
        (Requirements(streaming=True), "streaming"),
        (Requirements(tools=True, tool_choice_specific="f"), "tool_choice"),
    ],
)
def test_each_capability_filters(reqs: Requirements, cap: str) -> None:
    lacking = model("m1", "gemini", caps={**ALL_DOCUMENTED, Capability(cap): CapabilityState.UNSUPPORTED})
    p = run(reqs=reqs, snap=RoutingSnapshot(deployments=(dep(G1, lacking), dep(G2, GM))))
    assert order(p) == ["g2"] and reasons(p, "g1") == (f"missing_capability:{cap}",)


def test_context_and_max_output_limits() -> None:
    small = model("small", "gemini", context_window=1000, max_output_tokens=100)
    unknown_ctx = model("unk", "groq", context_window=None, max_output_tokens=None)
    snap = RoutingSnapshot(deployments=(dep(G1, small), dep(GQ, unknown_ctx), dep(G2, GM)))
    p = run(reqs=Requirements(estimated_input_tokens=950, requested_max_output=100), snap=snap)
    assert "context_window_exceeded" in reasons(p, "g1") and order(p) == ["g2", "gq"]
    p = run(reqs=Requirements(estimated_input_tokens=10, requested_max_output=500), snap=snap)
    assert "max_output_exceeded" in reasons(p, "g1")
    p = run(reqs=Requirements(estimated_input_tokens=20_000), snap=snap)
    assert reasons(p, "gq") == ("capability_unknown:context_window",)


# ---------------------------------------------------------------- paid / free


PRICED = Pricing.from_usd_per_mtok("1.00", "2.00")


def paid_snap(**policy):  # type: ignore[no-untyped-def]
    paid_model = model("paid", "openrouter", free=False, pricing=PRICED)
    return RoutingSnapshot(
        deployments=(dep(replace(OR, paid_allowed=True), paid_model),),
        policy=GatewayPolicy(**policy),
    )


def test_paid_disabled_by_default_and_requirements() -> None:
    p = run(snap=paid_snap())
    assert not p.ok and p.error is not None and p.error.code == "no_eligible_candidates"
    assert reasons(p, "or") == ("paid_disabled",)
    ok = run(snap=paid_snap(paid_usage_enabled=True))
    assert ok.ok and ok.candidates[0].is_paid
    # cost = ceil(100*1 + 8192*2 micro-USD per token / 1e6 * 1e6) -> ceil((100*1e6 + 8192*2e6)/1e6)
    assert ok.candidates[0].estimated_max_cost_micro_usd == 100 + 8192 * 2
    no_cred = replace(
        paid_snap(paid_usage_enabled=True),
        deployments=(dep(OR, model("paid", "openrouter", free=False, pricing=PRICED)),),
    )
    assert reasons(run(snap=no_cred), "or") == ("credential_paid_not_allowed",)
    unknown_price = replace(
        paid_snap(paid_usage_enabled=True),
        deployments=(dep(replace(OR, paid_allowed=True), model("paid", "openrouter", free=False)),),
    )
    assert reasons(run(snap=unknown_price), "or") == ("price_unknown",)
    null_free = replace(
        paid_snap(paid_usage_enabled=True),
        deployments=(dep(replace(OR, paid_allowed=True), model("paid", "openrouter", free=None)),),
    )
    assert "price_unknown" in reasons(run(snap=null_free), "or")  # free_tier null counts as paid


def test_free_never_falls_to_paid() -> None:
    free_dep = dep(G1, GM, health=HealthSnap(cooldown_until=NOW + timedelta(seconds=60)))
    paid_dep = dep(replace(OR, paid_allowed=True), model("paid", "openrouter", free=False, pricing=PRICED))
    snap = RoutingSnapshot(deployments=(free_dep, paid_dep), policy=GatewayPolicy(paid_usage_enabled=True))
    p = run(snap=snap)
    assert not p.ok and "paid_fallback_not_allowed" in reasons(p, "or") and "cooldown" in reasons(p, "g1")
    allowed = replace(snap, routes={"auto": RouteConfig(allow_paid_fallback=True)})
    assert order(run(snap=allowed)) == ["or"]
    # if the free candidate is statically ineligible (e.g. lacks tools), paid is not a "fallback"
    nofree = RoutingSnapshot(
        deployments=(
            dep(
                G1,
                model(
                    "gemini-flash",
                    "gemini",
                    caps={**ALL_DOCUMENTED, Capability.TOOLS: CapabilityState.UNSUPPORTED},
                ),
            ),
            paid_dep,
        ),
        policy=GatewayPolicy(paid_usage_enabled=True),
    )
    assert order(run(reqs=TOOLS, snap=nofree)) == ["or"]


def test_free_only_route_and_override() -> None:
    snap = paid_snap(paid_usage_enabled=True)
    assert reasons(run(model_name="free", snap=snap), "or") == ("free_only",)
    ctx = replace(CTX, overrides=Overrides(free_only=True))
    assert "free_only" in reasons(run(snap=snap, ctx=ctx), "or")


# ---------------------------------------------------------------- resolution / pinning / key scope


def test_pinning_concrete_and_provider_qualified() -> None:
    p = run(model_name="llama-3.3-70b-versatile")
    assert p.resolution == "model" and order(p) == ["gq"] and p.rejected == ()
    p = run(model_name="nvidia/meta/llama-3.3-70b-instruct")
    assert p.resolution == "provider_model" and order(p) == ["nv"]
    p = run(model_name="meta/llama-3.3-70b-instruct")  # model id containing a slash
    assert p.resolution == "model" and order(p) == ["nv"]
    pinned = run(
        model_name="gemini-flash", snap=ladder(g1=replace(G1, enabled=False), g2=replace(G2, enabled=False))
    )
    assert not pinned.ok and len(pinned.rejected) == 2  # a pin never falls back to another model
    missing = run(model_name="gpt-99")
    assert (
        missing.error is not None
        and missing.error.code == "model_not_found"
        and missing.resolution == "unknown"
    )


def test_key_scope() -> None:
    p = run(ctx=replace(CTX, allowed_routes=frozenset({"fast"})))
    assert p.error is not None and p.error.code == "route_not_allowed_for_key" and p.candidates == ()
    p = run(ctx=replace(CTX, allowed_models=frozenset({"gemini-flash", "groq/llama-3.3-70b-versatile"})))
    assert order(p) == ["g1", "g2", "gq"] and reasons(p, "nv") == ("model_not_allowed_for_key",)
    p = run(
        model_name="llama-3.3-70b-versatile", ctx=replace(CTX, allowed_models=frozenset({"gemini-flash"}))
    )
    assert not p.ok and reasons(p, "gq") == ("model_not_allowed_for_key",)


def test_kill_switch_rejects_everything() -> None:
    p = run(snap=replace(ladder(), policy=GatewayPolicy(kill_switch=True)))
    assert (
        p.error is not None and p.error.code == "kill_switch" and p.candidates == () and p.max_attempts == 0
    )
    assert all("kill_switch" in r.reasons for r in p.rejected) and len(p.rejected) == 5


def test_model_state_filters() -> None:
    snap = RoutingSnapshot(
        deployments=(
            dep(G1, replace(GM, enabled=False)),
            dep(G2, replace(GM, id="gm2", lifecycle=Lifecycle.RETIRED)),
            dep(NV, NVM, health=HealthSnap(disabled_reason="model_not_found")),
            dep(replace(GQ, allowed_model_ids=frozenset({"other"})), GQM),
        )
    )
    p = run(snap=snap)
    assert reasons(p, "g1") == ("model_disabled",) and reasons(p, "g2") == ("model_retired",)
    assert reasons(p, "nv") == ("deployment_disabled",) and reasons(p, "gq") == ("credential_model_denied",)


def test_route_targets_filters_and_model_fallback() -> None:
    route = RouteConfig(
        targets=(
            RouteTarget(provider="groq"),
            RouteTarget(model="gemini-flash", credentials=("Gemini Secondary",)),
            RouteTarget(),
        ),
        filters=RouteFilters(providers_deny=("openrouter",)),
    )
    p = run(model_name="mine", snap=replace(ladder(), routes={"mine": route}))
    assert order(p) == ["gq", "g2", "g1", "nv"]
    assert [c.target_index for c in p.candidates] == [0, 1, 2, 2]
    assert reasons(p, "or") == ("provider_denied",)
    allow = RouteConfig(filters=RouteFilters(providers_allow=("gemini",)))
    assert order(run(model_name="g", snap=replace(ladder(), routes={"g": allow}))) == ["g1", "g2"]
    nofb = RouteConfig(allow_model_fallback=False)
    p = run(model_name="one", snap=replace(ladder(), routes={"one": nofb}))
    assert order(p) == ["g1", "g2"] and reasons(p, "nv") == ("model_fallback_disabled",)
    q = RouteConfig(filters=RouteFilters(min_quality_tier=3))
    snap = RoutingSnapshot(
        deployments=(
            dep(G1, replace(GM, quality_tier=4)),
            dep(GQ, replace(GQM, quality_tier=2)),
            dep(NV, NVM),
        ),
        routes={"q": q},
    )
    p = run(model_name="q", snap=snap)
    assert (
        order(p) == ["g1"]
        and reasons(p, "gq") == ("quality_below_floor",)
        and reasons(p, "nv") == ("quality_below_floor",)
    )
    empty = run(
        model_name="e",
        snap=replace(ladder(), routes={"e": RouteConfig(targets=(RouteTarget(provider="nope"),))}),
    )
    assert "target 0 matched no deployments" in empty.notes


def test_rank_within_credential_and_id_tiebreak() -> None:
    a = cred("b-cred", "gemini", priority=1)
    b = cred("a-cred", "gemini", priority=1)
    m2 = model("gemini-pro", "gemini")
    snap = RoutingSnapshot(deployments=(dep(a, m2, rank=1), dep(a, GM, rank=0), dep(b, GM, rank=0)))
    p = run(snap=snap)
    assert [(c.deployment.credential.id, c.deployment.model.id) for c in p.candidates] == [
        ("a-cred", "gemini-flash"),
        ("b-cred", "gemini-flash"),
        ("b-cred", "gemini-pro"),
    ]


# ---------------------------------------------------------------- overrides


def test_overrides_only_narrow() -> None:
    ctx = replace(CTX, overrides=Overrides(provider="groq"))
    p = run(ctx=ctx)
    assert order(p) == ["gq"] and reasons(p, "g1") == ("override_provider_pin",)
    assert run(ctx=replace(CTX, overrides=Overrides(max_attempts=10))).max_attempts == 3  # cannot raise
    assert run(ctx=replace(CTX, overrides=Overrides(max_attempts=1))).max_attempts == 1
    nf = run(ctx=replace(CTX, overrides=Overrides(no_fallback=True)))
    assert (
        nf.max_attempts == 1 and order(nf) == ["g1", "g2"] and "model_fallback_disabled" in reasons(nf, "nv")
    )
    # free_only=False override cannot lift a free-only route
    snap = paid_snap(paid_usage_enabled=True)
    assert not run(model_name="free", snap=snap, ctx=replace(CTX, overrides=Overrides(free_only=False))).ok
    # pinning to a provider outside the route yields nothing rather than widening
    assert not run(ctx=replace(CTX, overrides=Overrides(provider="anthropic"))).ok


# ---------------------------------------------------------------- strategies


def strat_snap(strategy: str, **route_kw):  # type: ignore[no-untyped-def]
    return replace(ladder(), routes={"r": RouteConfig(strategy=strategy, **route_kw)})  # type: ignore[arg-type]


def test_round_robin_uses_counter() -> None:
    snap = strat_snap("round_robin")
    for counter, first in [(0, "g1"), (1, "g2"), (2, "nv"), (5, "g1"), (7, "nv")]:
        p = run(model_name="r", snap=replace(snap, round_robin_counters={"r": counter}))
        assert order(p)[0] == first
        assert sorted(order(p)) == sorted(["g1", "g2", "nv", "or", "gq"])


def test_weighted_is_deterministic_for_seed_and_respects_weights() -> None:
    route = RouteConfig(
        strategy="weighted",
        targets=(RouteTarget(provider="gemini", weight=1), RouteTarget(provider="groq", weight=50)),
    )
    snap = replace(ladder(), routes={"w": route})
    a = [order(run(model_name="w", snap=snap, seed=s)) for s in range(200)]
    assert a == [order(run(model_name="w", snap=snap, seed=s)) for s in range(200)]
    firsts = [o[0] for o in a]
    assert firsts.count("gq") > 150
    with pytest.raises(ValueError):
        RouteConfig(strategy="priority", targets=(RouteTarget(weight=2),))


def test_latency_strategy_with_neutral_prior() -> None:
    health = {
        "g1": HealthSnap(ewma_latency_ms=900),
        "g2": HealthSnap(ewma_latency_ms=100),
        "nv": HealthSnap(ewma_latency_ms=500),
    }
    p = run(
        model_name="r", snap=replace(strat_snap("latency"), deployments=ladder(health=health).deployments)
    )
    # or/gq have no data -> median prior (500) -> tie with nv, broken by base order (nv first)
    assert order(p) == ["g2", "nv", "or", "gq", "g1"]
    assert p.candidates[2].rank_reasons == ("latency:no_data(prior=median)",)
    assert order(run(model_name="fast")) == ["g1", "g2", "nv", "or", "gq"]  # no data at all: base order


def test_cost_strategy() -> None:
    cheap = model("c", "openrouter", free=False, pricing=Pricing.from_usd_per_mtok("0.1", "0.1"))
    pricey = model("p", "groq", free=False, pricing=Pricing.from_usd_per_mtok("5", "5"))
    snap = RoutingSnapshot(
        deployments=(
            dep(replace(GQ, paid_allowed=True), pricey),
            dep(replace(OR, paid_allowed=True), cheap),
            dep(G1, GM),
        ),
        policy=GatewayPolicy(paid_usage_enabled=True),
        routes={"cheap": RouteConfig(strategy="cost", allow_paid_fallback=True)},
    )
    p = run(model_name="cheap", snap=snap)
    assert order(p) == ["g1", "or", "gq"]
    assert p.candidates[0].estimated_max_cost_micro_usd == 0


def test_reliability_strategy_no_data_is_neutral() -> None:
    health = {
        "g1": HealthSnap(success_count=1, failure_count=9),
        "g2": HealthSnap(success_count=99, failure_count=1),
        "nv": HealthSnap(success_count=0, failure_count=0),
    }
    p = run(
        model_name="r", snap=replace(strat_snap("reliability"), deployments=ladder(health=health).deployments)
    )
    assert order(p) == ["g2", "nv", "or", "gq", "g1"]


# ---------------------------------------------------------------- explanation


def test_explanation_complete_and_stable() -> None:
    snap = ladder(
        g1=replace(G1, enabled=False),
        health={"nv": HealthSnap(circuit=CircuitState.OPEN, opened_until=NOW + timedelta(seconds=9))},
    )
    p = run(reqs=TOOLS, snap=snap)
    assert all(r.reasons for r in p.rejected)
    assert {r.deployment.credential.id for r in p.rejected} | set(order(p)) == {"g1", "g2", "nv", "or", "gq"}
    lines = p.explain()
    assert lines == run(reqs=TOOLS, snap=snap).explain()
    assert lines[0] == "plan model=auto resolution=alias route=auto strategy=priority max_attempts=3"
    assert any(
        line.startswith("rejected: gemini/gemini-flash via Gemini Primary") and "credential_disabled" in line
        for line in lines
    )
    assert any("circuit_open" in line for line in lines)
    assert any(line.startswith("candidate 1: gemini/gemini-flash via Gemini Secondary") for line in lines)
    err = run(model_name="nope").explain()
    assert err[-1].startswith("error: model_not_found")


def test_route_config_schema_and_presets() -> None:
    assert set(builtin_routes()) == {"auto", "free", "fast", "cheap", "reliable", "reasoning", "exact"}
    cfg = parse_route_config(
        {
            "version": 1,
            "strategy": "weighted",
            "targets": [{"provider": "gemini", "weight": 3}],
            "max_attempts": 10,
            "unknown_capability": "allow",
        }
    )
    assert cfg.targets[0].weight == 3
    for bad in ({"max_attempts": 11}, {"strategy": "random"}, {"version": 2}, {"bogus": 1}, {"targets": []}):
        with pytest.raises(ValueError):
            parse_route_config(bad)
    owner_auto = replace(ladder(), routes={"auto": RouteConfig(max_attempts=1)})
    assert run(snap=owner_auto).max_attempts == 1  # owner routes override presets
