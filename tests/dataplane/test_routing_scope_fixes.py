"""Routing-engine fixes from the fresh-eyes review: per-request cost ceiling (m7), route-required
capabilities and the ``reasoning``/``exact`` presets (m14), and ``model_not_served`` (m15)."""

from __future__ import annotations

from keyladder.catalog.capabilities import Capability
from keyladder.catalog.pricing import Pricing
from keyladder.routing.config import RouteConfig, RouteFilters, builtin_routes, parse_route_config
from keyladder.routing.engine import cost_ceiling, plan
from keyladder.routing.requirements import Requirements
from keyladder.routing.snapshot import GatewayPolicy, RequestContext, RoutingSnapshot

from .helpers import ALL_DOCUMENTED, NOW, U, X, cred, dep, model

CTX = RequestContext(project_id="p1", key_id="k1")
# 100 input tokens + 1000 output tokens
REQ = Requirements(estimated_input_tokens=100, requested_max_output=1000)

# $1/MTok in, $2/MTok out: estimated max cost = 100 * 1 + 1000 * 2 = 2100 micro-USD
PRICE = Pricing(input_micro_usd_per_mtok=1_000_000, output_micro_usd_per_mtok=2_000_000)
PAID_CRED = cred("pc", "openai", priority=1, paid_allowed=True, billing="paid")
PAID = dep(PAID_CRED, model("gpt", "openai", free=False, pricing=PRICE))
FREE = dep(cred("fc", "groq", priority=2, billing="free"), model("llama", "groq", pricing=PRICE))
PAID_ON = GatewayPolicy(paid_usage_enabled=True)


def _snap(*deps, routes=None, policy=PAID_ON, **kw):  # type: ignore[no-untyped-def]
    return RoutingSnapshot(deployments=tuple(deps), routes=routes or {}, policy=policy, **kw)


def _reasons(p, cid):  # type: ignore[no-untyped-def]
    return next(r.reasons for r in p.rejected if r.deployment.credential.id == cid)


# ---------------------------------------------------------------- m7: cost ceiling


def test_route_cost_ceiling_rejects_paid_candidates_above_it() -> None:
    route = RouteConfig(max_cost_micro_usd=2000, allow_paid_fallback=True)
    p = plan(REQ, "capped", _snap(PAID, routes={"capped": route}), CTX, NOW, 0)
    assert "cost_ceiling_exceeded" in _reasons(p, "pc")
    assert [c.deployment.credential.id for c in p.candidates] == []
    # at or above the estimate, the paid candidate is eligible again
    ok = RouteConfig(max_cost_micro_usd=2100, allow_paid_fallback=True)
    p = plan(REQ, "capped", _snap(PAID, routes={"capped": ok}), CTX, NOW, 0)
    assert [c.deployment.credential.id for c in p.candidates] == ["pc"]
    assert p.candidates[0].estimated_max_cost_micro_usd == 2100


def test_key_cost_ceiling_applies_to_pins_and_the_lower_ceiling_wins() -> None:
    ctx = RequestContext(project_id="p1", key_id="k1", max_cost_micro_usd=500)
    p = plan(REQ, "openai/gpt", _snap(PAID), ctx, NOW, 0)
    assert p.error is not None and "cost_ceiling_exceeded" in _reasons(p, "pc")
    # a smaller request fits under the same key ceiling
    small = Requirements(estimated_input_tokens=100, requested_max_output=100)  # 100 + 200 = 300
    assert plan(small, "openai/gpt", _snap(PAID), ctx, NOW, 0).ok
    assert cost_ceiling(RouteConfig(max_cost_micro_usd=900), ctx) == 500
    assert cost_ceiling(RouteConfig(max_cost_micro_usd=100), ctx) == 100
    assert cost_ceiling(RouteConfig(), CTX) is None


def test_cost_ceiling_never_rejects_free_deployments() -> None:
    route = RouteConfig(max_cost_micro_usd=0)
    p = plan(REQ, "capped", _snap(FREE, routes={"capped": route}), CTX, NOW, 0)
    assert [c.deployment.credential.id for c in p.candidates] == ["fc"]


def test_cost_ceiling_is_validated() -> None:
    assert parse_route_config({"max_cost_micro_usd": 5}).max_cost_micro_usd == 5
    for bad in (-1, 10**12):
        try:
            parse_route_config({"max_cost_micro_usd": bad})
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")


# ---------------------------------------------------------------- m14: presets


def test_reasoning_and_exact_presets_require_their_capability() -> None:
    presets = builtin_routes()
    assert presets["reasoning"].filters.require_capabilities == (Capability.REASONING,)
    assert presets["exact"].filters.require_capabilities == (Capability.JSON_SCHEMA,)
    assert presets["exact"].unknown_capability == "reject"
    thinker = dep(cred("a", "groq", priority=1), model("think", "groq"))
    plain_caps = {**ALL_DOCUMENTED, Capability.REASONING: X, Capability.JSON_SCHEMA: X}
    plain = dep(cred("b", "groq", priority=0), model("plain", "groq", caps=plain_caps))
    unknown_caps = {**ALL_DOCUMENTED, Capability.JSON_SCHEMA: U}
    vague = dep(cred("c", "groq", priority=0), model("vague", "groq", caps=unknown_caps))
    snap = RoutingSnapshot(
        deployments=(thinker, plain, vague),
        policy=GatewayPolicy(unknown_capability_policy="allow"),
    )
    text = Requirements(estimated_input_tokens=10)
    # a plain text request through `reasoning` only reaches reasoning-capable models
    p = plan(text, "reasoning", snap, CTX, NOW, 0)
    assert {c.deployment.credential.id for c in p.candidates} == {"a", "c"}
    assert "missing_capability:reasoning" in _reasons(p, "b")
    # `exact` never falls back to a model without (documented) json_schema, even when the gateway
    # policy allows unknown capabilities
    p = plan(text, "exact", snap, CTX, NOW, 0)
    assert [c.deployment.credential.id for c in p.candidates] == ["a"]
    assert "missing_capability:json_schema" in _reasons(p, "b")
    assert "capability_unknown:json_schema" in _reasons(p, "c")
    # without the preset the same request may use every model
    assert len(plan(text, "auto", snap, CTX, NOW, 0).candidates) == 3


def test_require_capabilities_is_a_route_filter() -> None:
    cfg = parse_route_config({"filters": {"require_capabilities": ["tools", "vision"]}})
    assert cfg.filters.require_capabilities == (Capability.TOOLS, Capability.VISION)
    try:
        parse_route_config({"filters": {"require_capabilities": ["telepathy"]}})
    except ValueError:
        pass
    else:
        raise AssertionError("unknown capability accepted")
    assert RouteFilters().require_capabilities == ()


# ---------------------------------------------------------------- m15: known but not served


def test_known_but_unserved_model_gets_its_own_error() -> None:
    hint = "model 'groq/x' is known but no enabled credential can serve it (add a groq credential)"
    snap = RoutingSnapshot(deployments=(FREE,), unserved_models={"groq/x": hint})
    p = plan(REQ, "groq/x", snap, CTX, NOW, 0)
    assert p.error is not None and p.error.code == "model_not_served" and p.error.message == hint
    p = plan(REQ, "nothing-at-all", snap, CTX, NOW, 0)
    assert p.error is not None and p.error.code == "model_not_found"
