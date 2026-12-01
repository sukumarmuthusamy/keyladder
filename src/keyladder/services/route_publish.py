"""Route draft publishing: validation plus a synthetic check set (ADR 0010).

A draft is published only if it validates and the routing simulator's planning path finds at least one
eligible candidate for at least one of a few representative requests (plain chat, tools, strict JSON,
stream). Every check reports its outcome, so a check that finds nothing says why (the rejection reason
codes of ``docs/routing.md``).

The checks judge the *configuration*, not the moment: reasons caused by transient state (cooldowns,
open circuits, exhausted limits) and the kill switch are ignored, and so are project-scoped credential
restrictions unless a ``project_id`` is given. Like the simulator, the checks never call an upstream and
never write the ledger.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.errors import GatewayError
from keyladder.routing.config import RouteConfig, parse_route_config
from keyladder.routing.engine import TRANSIENT_REASONS, RoutePlan
from keyladder.routing.health import DEFAULT_POLICY, HealthPolicy
from keyladder.routing.snapshot import Overrides
from keyladder.services.inference_runtime import KeyPrincipal, prepare_routing
from keyladder.services.route_config import RouteConfigError, validate_route_config
from keyladder.services.simulate import SimulationRefused, principal_for, requirements_from
from keyladder.services.snapshot import build_snapshot, with_route_override

_USER = {"role": "user", "content": "Synthetic publish check: reply with one word."}
_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
            "additionalProperties": False,
        },
    },
}
_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "answer",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
            "additionalProperties": False,
        },
    },
}

#: (name, description, chat-completions body). ``max_tokens`` keeps the cost estimate realistic.
CHECKS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    ("chat", "plain chat", {"messages": [_USER], "max_tokens": 256}),
    ("tools", "tool calling", {"messages": [_USER], "tools": [_TOOL], "max_tokens": 256}),
    (
        "strict_json",
        "strict JSON schema output",
        {"messages": [_USER], "response_format": _SCHEMA, "max_tokens": 256},
    ),
    ("stream", "streaming chat", {"messages": [_USER], "stream": True, "max_tokens": 256}),
)

#: The synthetic principal used when no project is named (no key or project restrictions).
_CHECK_PROJECT = "publish-check"


@dataclass(frozen=True)
class CheckResult:
    name: str
    description: str
    ok: bool
    message: str
    eligible: tuple[str, ...] = ()
    #: candidates rejected only for transient reasons (they become eligible when the state clears)
    deferred: tuple[str, ...] = ()
    reasons: dict[str, int] = field(default_factory=dict)
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "ok": self.ok,
            "message": self.message,
            "eligible": list(self.eligible),
            "deferred": list(self.deferred),
            "reasons": dict(self.reasons),
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class PublishReport:
    valid: bool
    ok: bool
    message: str
    error: str | None = None
    checks: tuple[CheckResult, ...] = ()
    config: dict[str, Any] | None = field(default=None, repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "ok": self.ok,
            "message": self.message,
            "error": self.error,
            "checks": [c.as_dict() for c in self.checks],
        }


def _summarise(name: str, description: str, p: RoutePlan, ignorable: frozenset[str]) -> CheckResult:
    eligible = tuple(c.deployment.label() for c in p.candidates)
    deferred = tuple(r.deployment.label() for r in p.rejected if set(r.reasons) <= ignorable)
    counts: dict[str, int] = {}
    for r in p.rejected:
        if set(r.reasons) <= ignorable:
            continue
        for reason in r.reasons:
            counts[reason] = counts.get(reason, 0) + 1
    summary = ", ".join(f"{n}x {r}" for r, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    if eligible:
        message = f"{len(eligible)} eligible candidate(s); first: {eligible[0]}"
    elif deferred:
        message = (
            f"{len(deferred)} candidate(s) eligible by configuration but unavailable right now "
            f"(cooldown, open circuit or exhausted limit); first: {deferred[0]}"
        )
    elif p.error is not None and p.error.code != "no_eligible_candidates":
        message = f"no eligible candidate: {p.error.code}: {p.error.message}"
    elif summary:
        message = f"no eligible candidate: {summary}"
    else:
        message = "no eligible candidate: the route's targets match no deployment"
    return CheckResult(
        name=name,
        description=description,
        ok=bool(eligible or deferred),
        message=message,
        eligible=eligible[:10],
        deferred=deferred[:10],
        reasons=counts,
        notes=tuple(p.notes),
    )


async def run_publish_checks(
    maker: async_sessionmaker[AsyncSession],
    *,
    route_name: str,
    config: dict[str, Any] | None,
    now: datetime,
    project_id: str | None = None,
    health_policy: HealthPolicy = DEFAULT_POLICY,
) -> PublishReport:
    """Validate ``config`` and run the synthetic check set for route ``route_name``."""
    if config is None:
        return PublishReport(valid=False, ok=False, message="the route has no draft", error="no draft")
    try:
        normalised = validate_route_config(config)
        route_cfg: RouteConfig = parse_route_config(normalised)
    except RouteConfigError as exc:
        error = f"invalid route config: {exc}"
        return PublishReport(valid=False, ok=False, message=error, error=error)
    async with maker() as db:
        if project_id is not None:
            try:
                principal = await principal_for(db, key_id=None, project_id=project_id, now=now)
            except SimulationRefused as exc:
                raise GatewayError(exc.code, exc.message, 400, param="project_id") from None
        else:
            principal = KeyPrincipal(
                key_id=None,
                key_public_id="publish-check",
                key_name="publish-check",
                project_id=_CHECK_PROJECT,
                project_slug=_CHECK_PROJECT,
                allowed_routes=None,
                allowed_models=None,
                may_use_reserve=False,
                default_route=None,
            )
        bundle = await build_snapshot(db, now)
    bundle = with_route_override(bundle, route_name, route_cfg)
    # The checks judge the configuration: the kill switch is an operational state, not a config error.
    bundle = replace(
        bundle, snapshot=replace(bundle.snapshot, policy=replace(bundle.snapshot.policy, kill_switch=False))
    )
    ignorable = TRANSIENT_REASONS | {"kill_switch"}
    if project_id is None:
        ignorable = ignorable | {"credential_project_denied"}
    results: list[CheckResult] = []
    for i, (name, description, body) in enumerate(CHECKS):
        reqs = requirements_from(route_name, body, None)
        prepared = prepare_routing(
            principal=principal,
            requested_model=route_name,
            reqs=reqs,
            overrides=Overrides(),
            bundle=bundle,
            now=now,
            request_id=f"req_publish_check_{i}",
            health_policy=health_policy,
        )
        results.append(_summarise(name, description, prepared.plan, frozenset(ignorable)))
    passed = [c.name for c in results if c.ok]
    if passed:
        failed = [c.name for c in results if not c.ok]
        message = f"checks passed: {', '.join(passed)}" + (
            f"; no candidate for: {', '.join(failed)} (see each check)" if failed else ""
        )
    else:
        message = "no synthetic check found an eligible candidate; the draft would route nothing"
    return PublishReport(
        valid=True, ok=bool(passed), message=message, checks=tuple(results), config=normalised
    )


__all__ = ["CHECKS", "CheckResult", "PublishReport", "run_publish_checks"]
