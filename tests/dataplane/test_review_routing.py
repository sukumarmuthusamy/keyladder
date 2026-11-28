"""Regression tests for review findings in routing (data-plane core review)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from keyladder.catalog.capabilities import Capability, CapabilityState
from keyladder.catalog.pricing import Pricing
from keyladder.providers.base import ErrorClass, fallback_action
from keyladder.routing.config import RouteConfig
from keyladder.routing.engine import plan
from keyladder.routing.health import (
    HealthPolicy,
    on_failure,
    on_probe_start,
    try_claim_probe,
)
from keyladder.routing.requirements import Requirements
from keyladder.routing.snapshot import (
    GatewayPolicy,
    HealthSnap,
    Overrides,
    RequestContext,
    RoutingSnapshot,
)

from .helpers import ALL_DOCUMENTED, NOW, cred, dep, model

CTX = RequestContext(project_id="p1", key_id="k1")
TEXT = Requirements(estimated_input_tokens=100)
PRICED = Pricing.from_usd_per_mtok("1", "2")


def ids(p) -> list[str]:  # type: ignore[no-untyped-def]
    return [c.deployment.id for c in p.candidates]


# ---------------------------------------------------------------- H1: overrides can only narrow


def mixed_snapshot() -> RoutingSnapshot:
    free = dep(cred("f", "gemini", priority=1), model("gm", "gemini"))
    paid = dep(
        cred("p", "openai", priority=2, paid_allowed=True), model("om", "openai", free=False, pricing=PRICED)
    )
    return RoutingSnapshot(deployments=(free, paid), policy=GatewayPolicy(paid_usage_enabled=True))


def test_h1_provider_override_cannot_select_paid_over_free() -> None:
    snap = mixed_snapshot()
    base = plan(TEXT, "auto", snap, CTX, NOW, 0)
    assert ids(base) == ["f:gm"]
    over = plan(TEXT, "auto", snap, replace(CTX, overrides=Overrides(provider="openai")), NOW, 0)
    assert ids(over) == []  # old code planned ['p:om'] (widening onto paid)
    rej = {r.deployment.id: r.reasons for r in over.rejected}
    assert "paid_fallback_not_allowed" in rej["p:om"] and "override_provider_pin" in rej["f:gm"]


def test_h1_override_cannot_pick_model_excluded_by_no_model_fallback_route() -> None:
    a = dep(cred("a", "gemini", priority=1), model("m1", "gemini"))
    b = dep(cred("b", "groq", priority=2), model("m2", "groq"))
    snap = RoutingSnapshot(deployments=(a, b), routes={"one": RouteConfig(allow_model_fallback=False)})
    assert ids(plan(TEXT, "one", snap, CTX, NOW, 0)) == ["a:m1"]
    over = plan(TEXT, "one", snap, replace(CTX, overrides=Overrides(provider="groq")), NOW, 0)
    assert ids(over) == []


_bools = st.booleans()


@st.composite
def snapshots(draw):  # type: ignore[no-untyped-def]
    providers = ["gemini", "openai", "groq"]
    deps = []
    for i in range(draw(st.integers(min_value=1, max_value=6))):
        prov = draw(st.sampled_from(providers))
        free = draw(st.sampled_from([True, False, None]))
        priced = draw(_bools)
        c = cred(
            f"c{i}",
            prov,
            priority=draw(st.integers(0, 3)),
            paid_allowed=draw(_bools),
            billing=draw(st.sampled_from(["free", "paid", "unknown"])),
        )
        m = model(f"m{draw(st.integers(0, 3))}", prov, free=free, pricing=PRICED if priced else None)
        h = (
            HealthSnap(cooldown_until=NOW + timedelta(seconds=5))
            if draw(_bools) and draw(_bools)
            else HealthSnap()
        )
        deps.append(dep(c, m, health=h))
    route = RouteConfig(allow_model_fallback=draw(_bools), allow_paid_fallback=draw(_bools))
    return RoutingSnapshot(
        deployments=tuple(deps),
        routes={"r": route},
        policy=GatewayPolicy(paid_usage_enabled=draw(_bools)),
    )


@settings(max_examples=300, deadline=None)
@given(
    snap=snapshots(),
    provider=st.sampled_from([None, "gemini", "openai", "groq"]),
    attempts=st.sampled_from([None, 1, 2, 10]),
    no_fb=_bools,
    free_only=_bools,
    alias=st.sampled_from(["r", "auto", "free", "cheap"]),
)
def test_h1_property_overrides_produce_subset(snap, provider, attempts, no_fb, free_only, alias) -> None:  # type: ignore[no-untyped-def]
    ov = Overrides(provider=provider, max_attempts=attempts, no_fallback=no_fb, free_only=free_only)
    base = plan(TEXT, alias, snap, CTX, NOW, 7)
    over = plan(TEXT, alias, snap, replace(CTX, overrides=ov), NOW, 7)
    assert set(ids(over)) <= set(ids(base))
    assert over.max_attempts <= max(base.max_attempts, 0) or not over.candidates
    for c in over.candidates:
        if c.is_paid:
            assert any(b.deployment.id == c.deployment.id and b.is_paid for b in base.candidates)


# ---------------------------------------------------------------- H3: half-open probe never wedges


def opened() -> HealthSnap:
    h = HealthSnap()
    for _ in range(3):
        h = on_failure(h, ErrorClass.UPSTREAM_UNAVAILABLE, retry_after_s=None, now=NOW).health
    return h


@pytest.mark.parametrize("ec", list(ErrorClass))
def test_h3_every_error_class_releases_probe(ec: ErrorClass) -> None:
    later = NOW + timedelta(seconds=31)
    probing = on_probe_start(opened(), later)
    assert probing.half_open_in_flight and probing.probe_started_at == later
    after = on_failure(probing, ec, retry_after_s=None, now=later).health
    snap = RoutingSnapshot(deployments=(dep(cred("a", "gemini"), model("m", "gemini"), health=after),))
    # plan 1 s later: inside the 300 s probe lease, so only an explicit release frees the slot
    p = plan(TEXT, "auto", snap, CTX, later + timedelta(seconds=1), 0)
    reasons = [r.reasons for r in p.rejected]
    assert all("circuit_half_open_busy" not in r for r in reasons)
    assert p.ok or any(
        r[0] in ("circuit_open", "cooldown", "credential_quarantined", "deployment_disabled") for r in reasons
    )


def test_h3_probe_lease_expires_and_claim_is_compare_and_set() -> None:
    later = NOW + timedelta(seconds=31)
    pol = HealthPolicy(probe_lease_s=60)
    h, ok = try_claim_probe(opened(), later, pol)
    assert ok
    _, ok2 = try_claim_probe(h, later + timedelta(seconds=10), pol)
    assert not ok2  # slot held
    snap = RoutingSnapshot(deployments=(dep(cred("a", "gemini"), model("m", "gemini"), health=h),))
    busy = plan(TEXT, "auto", snap, CTX, later + timedelta(seconds=10), 0, health_policy=pol)
    assert "circuit_half_open_busy" in busy.rejected[0].reasons
    expired = plan(TEXT, "auto", snap, CTX, later + timedelta(seconds=61), 0, health_policy=pol)
    assert expired.ok and expired.candidates[0].probe
    _, ok3 = try_claim_probe(h, later + timedelta(seconds=61), pol)
    assert ok3
    _, closed_ok = try_claim_probe(HealthSnap(), later, pol)
    assert not closed_ok


# ---------------------------------------------------------------- M6: total order


@settings(max_examples=60, deadline=None)
@given(
    perm=st.permutations(list(range(5))),
    strategy=st.sampled_from(["priority", "round_robin", "weighted", "latency", "cost", "reliability"]),
)
def test_m6_plan_is_independent_of_snapshot_order(perm, strategy) -> None:  # type: ignore[no-untyped-def]
    c = cred("c", "gemini", priority=1)
    d = cred("d", "gemini", priority=1)
    deps = [
        dep(c, model("ma", "gemini")),
        dep(c, model("mb", "gemini")),
        dep(d, model("ma", "gemini")),
        dep(d, model("mc", "gemini"), health=HealthSnap(ewma_latency_ms=5)),
        dep(c, model("md", "gemini")),
    ]
    routes = {"r": RouteConfig(strategy=strategy)}  # type: ignore[arg-type]
    ref = plan(TEXT, "r", RoutingSnapshot(deployments=tuple(deps), routes=routes), CTX, NOW, 3).explain()
    shuffled = RoutingSnapshot(deployments=tuple(deps[i] for i in perm), routes=routes)
    assert plan(TEXT, "r", shuffled, CTX, NOW, 3).explain() == ref


# ---------------------------------------------------------------- M7: route-scoped keys cannot pin


def test_m7_route_scoped_key_cannot_pin_concrete_models() -> None:
    snap = mixed_snapshot()
    ctx = replace(CTX, allowed_routes=frozenset({"free"}))
    assert ids(plan(TEXT, "free", snap, ctx, NOW, 0)) == ["f:gm"]
    pinned = plan(TEXT, "om", snap, ctx, NOW, 0)
    assert not pinned.ok and pinned.rejected[0].reasons == ("model_not_allowed_for_key",)
    explicit = replace(ctx, allowed_models=frozenset({"gm"}))
    assert ids(plan(TEXT, "gm", snap, explicit, NOW, 0)) == ["f:gm"]


# ---------------------------------------------------------------- M8: skip the failed credential/pool


def test_m8_remaining_after_skips_same_credential_and_pool() -> None:
    a = cred("a", "gemini", priority=1, pool_id="pool1")
    b = cred("b", "gemini", priority=2, pool_id="pool1")
    z = cred("z", "groq", priority=3)
    snap = RoutingSnapshot(
        deployments=(
            dep(a, model("ma", "gemini")),
            dep(a, model("mb", "gemini")),
            dep(b, model("ma", "gemini")),
            dep(z, model("mz", "groq")),
        )
    )
    p = plan(TEXT, "auto", snap, CTX, NOW, 0)
    first = p.candidates[0]
    auth = fallback_action(ErrorClass.AUTH_FAILED, committed_stream=False, retry_uncertain=False)
    assert [c.deployment.id for c in p.remaining_after(first, auth)] == ["b:ma", "z:mz"]
    pool = fallback_action(
        ErrorClass.QUOTA_EXHAUSTED, committed_stream=False, retry_uncertain=False, in_pool=True
    )
    assert [c.deployment.id for c in p.remaining_after(first, pool)] == ["z:mz"]
    rl = fallback_action(ErrorClass.RATE_LIMITED, committed_stream=False, retry_uncertain=False)
    assert [c.deployment.id for c in p.remaining_after(first, rl)] == ["a:mb", "b:ma", "z:mz"]
    bad = fallback_action(ErrorClass.INVALID_REQUEST, committed_stream=False, retry_uncertain=False)
    assert p.remaining_after(first, bad) == ()

    # executor-style loop: a 401 on credential a never retries a's other deployment
    tried: list[str] = []
    history: list = []  # type: ignore[type-arg]
    queue = list(p.candidates)
    while queue:
        cur = queue[0]
        tried.append(cur.deployment.id)
        dec = auth if cur.deployment.credential.id == "a" else rl
        queue = list(p.remaining_after(cur, dec, history=history))
        history.append((cur, dec))
    assert tried == ["a:ma", "b:ma", "z:mz"]


# ---------------------------------------------------------------- M10: enforced max output for paid


def test_m10_paid_candidates_carry_enforced_max_output() -> None:
    snap = mixed_snapshot()
    ctx = replace(CTX)
    p = plan(TEXT, "om", snap, ctx, NOW, 0)
    c = p.candidates[0]
    assert c.is_paid and c.enforce_max_output_tokens == 8192  # model max_output_tokens used in the ceiling
    assert c.estimated_max_cost_micro_usd == 100 * 1 + 8192 * 2
    free = plan(TEXT, "gm", snap, ctx, NOW, 0).candidates[0]
    assert free.enforce_max_output_tokens is None
    unknown_max = replace(
        snap,
        deployments=(
            dep(
                cred("p", "openai", paid_allowed=True),
                model("om", "openai", free=False, pricing=PRICED, max_output_tokens=None),
            ),
        ),
    )
    assert plan(TEXT, "om", unknown_max, ctx, NOW, 0).candidates[0].enforce_max_output_tokens == 4096


# ---------------------------------------------------------------- M11: credential billing


def test_m11_free_model_on_billing_enabled_credential_is_paid() -> None:
    gm = model("gm", "gemini", free=True)
    snap = RoutingSnapshot(deployments=(dep(cred("billed", "gemini", billing="paid"), gm),))
    p = plan(TEXT, "auto", snap, CTX, NOW, 0)
    assert not p.ok and p.rejected[0].reasons[:1] == ("paid_disabled",)
    free_cred = RoutingSnapshot(deployments=(dep(cred("free", "gemini", billing="free"), gm),))
    assert plan(TEXT, "auto", free_cred, CTX, NOW, 0).ok
    priced_free = model("gm", "gemini", free=True, pricing=PRICED)
    unknown = RoutingSnapshot(deployments=(dep(cred("u", "gemini"), priced_free),))
    assert "paid_disabled" in plan(TEXT, "auto", unknown, CTX, NOW, 0).rejected[0].reasons
    zero = RoutingSnapshot(
        deployments=(dep(cred("u", "gemini"), model("gm", "gemini", pricing=Pricing(0, 0))),)
    )
    assert plan(TEXT, "auto", zero, CTX, NOW, 0).ok


# ---------------------------------------------------------------- L1 / L2


def test_l1_override_max_attempts_validated() -> None:
    for bad in (0, -1):
        with pytest.raises(ValueError):
            Overrides(max_attempts=bad)


def test_l2_no_fallback_does_not_switch_model_during_cooldown() -> None:
    cool = HealthSnap(cooldown_until=NOW + timedelta(seconds=60))
    a = dep(cred("c1", "gemini", priority=1), model("m1", "gemini"), health=cool)
    b = dep(cred("c2", "groq", priority=2), model("m2", "groq"))
    snap = RoutingSnapshot(deployments=(a, b))
    p = plan(TEXT, "auto", snap, replace(CTX, overrides=Overrides(no_fallback=True)), NOW, 0)
    assert ids(p) == []  # old code silently switched to c2:m2
    assert "model_fallback_disabled" in next(r.reasons for r in p.rejected if r.deployment.id == "c2:m2")


def test_capability_helper_unchanged() -> None:
    m = model("x", "gemini", caps={**ALL_DOCUMENTED, Capability.TOOLS: CapabilityState.UNSUPPORTED})
    assert m.capability(Capability.TOOLS) is CapabilityState.UNSUPPORTED


# ---------------------------------------------------------------- M9 / M14: requirements


def _non_tool_snapshot() -> RoutingSnapshot:
    no_tools = model("nt", "groq", caps={**ALL_DOCUMENTED, Capability.TOOLS: CapabilityState.UNSUPPORTED})
    return RoutingSnapshot(deployments=(dep(cred("g", "groq"), no_tools),))


@pytest.mark.parametrize(
    "body",
    [
        {
            "messages": [
                {"role": "user", "content": "x"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "r"},
            ]
        },
        {"tools": [{"type": "function", "function": {"name": "f"}}], "tool_choice": "none"},
    ],
)
def test_m9_tool_material_requires_tools_capability(body) -> None:  # type: ignore[no-untyped-def]
    from keyladder.routing.requirements import derive_requirements

    from .helpers import chat_req

    reqs = derive_requirements(chat_req(**body))
    p = plan(reqs, "auto", _non_tool_snapshot(), CTX, NOW, 0)
    assert not p.ok and "missing_capability:tools" in p.rejected[0].reasons


def test_m14_trailing_assistant_requires_prefill_capability() -> None:
    from keyladder.protocol.anthropic_messages import anthropic_to_internal, parse_messages_request
    from keyladder.routing.requirements import derive_requirements

    req = parse_messages_request(
        {
            "model": "c",
            "max_tokens": 10,
            "messages": [{"role": "user", "content": "give json"}, {"role": "assistant", "content": "{"}],
        }
    )
    internal, _ = anthropic_to_internal(req)
    reqs = derive_requirements(internal)
    assert reqs.assistant_prefill and Capability.ASSISTANT_PREFILL in reqs.required_capabilities()
    plain = model(
        "p",
        "groq",
        caps={c: CapabilityState.DOCUMENTED for c in Capability if c is not Capability.ASSISTANT_PREFILL},
    )
    p = plan(reqs, "auto", RoutingSnapshot(deployments=(dep(cred("g", "groq"), plain),)), CTX, NOW, 0)
    assert p.rejected[0].reasons == ("capability_unknown:assistant_prefill",)
