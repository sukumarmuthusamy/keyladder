"""Routing simulator (dry run): the same snapshot, permission checks and ``plan()`` as a real request, plus a
read-only admission check per candidate (``quota.admission.check_only`` — the same limit evaluation as
``reserve``, without locks or ledger writes). It never calls an upstream and never decrypts a secret."""

from __future__ import annotations

import re
from dataclasses import fields
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.db.models import Project, VirtualKey
from keyladder.errors import ErrorCode, GatewayError, invalid
from keyladder.protocol.errors import ProtocolError
from keyladder.protocol.openai_chat import parse_chat_request
from keyladder.quota import admission
from keyladder.quota.admission import AdmissionRequest
from keyladder.routing.config import ROUTE_NAME_PATTERN, RouteConfig, parse_route_config
from keyladder.routing.health import DEFAULT_POLICY, HealthPolicy
from keyladder.routing.requirements import Requirements, derive_requirements
from keyladder.security.virtual_keys import KeyCheck
from keyladder.services.inference import plan_error
from keyladder.services.inference_runtime import (
    KeyPrincipal,
    build_overrides,
    key_status,
    kill_switch_engaged,
    merge_allowed,
    overrides_dict,
    prepare_routing,
)
from keyladder.services.route_config import RouteConfigError, validate_route_config
from keyladder.services.snapshot import build_snapshot, with_route_override
from keyladder.services.traces import plan_to_dict, requirements_to_dict

_REQ_FIELDS = {f.name for f in fields(Requirements)}


class SimulationRefused(Exception):
    """The data plane would refuse this principal before routing (mirrors /v1)."""

    def __init__(self, code: str, message: str, http_status: int, reason: str | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.http_status, self.reason = code, message, http_status, reason


async def principal_for(
    db: AsyncSession, *, key_id: str | None, project_id: str | None, now: datetime
) -> KeyPrincipal:
    if key_id:
        key = await db.get(VirtualKey, key_id)
        if key is None:
            raise invalid("unknown key", param="key_id")
        project = await db.get(Project, key.project_id)
        status = key_status(key, project, now)
        if status is not KeyCheck.ok or project is None:
            # /v1 answers every one of these with the same generic 401
            raise SimulationRefused("invalid_api_key", "invalid or missing API key", 401, status.value)
        return KeyPrincipal(
            key_id=key.id,
            key_public_id=key.public_id,
            key_name=key.name,
            project_id=project.id,
            project_slug=project.slug,
            allowed_routes=merge_allowed(project.allowed_routes, key.allowed_routes),
            allowed_models=frozenset(key.allowed_models) if key.allowed_models is not None else None,
            may_use_reserve=bool(project.may_use_reserve and key.may_use_reserve),
            default_route=project.default_route,
            allowed_endpoints=frozenset(key.allowed_endpoints) if key.allowed_endpoints is not None else None,
            max_cost_micro_usd=key.max_cost_micro_usd,
        )
    if project_id:
        project = await db.get(Project, project_id)
        if project is None:
            raise invalid("unknown project", param="project_id")
        if not project.enabled:
            raise SimulationRefused("project_disabled", "the project is disabled", 403, "project_disabled")
        # Same as the playground: a project-level principal has no key, so it never draws on the reserve.
        return KeyPrincipal(
            key_id=None,
            key_public_id="simulator",
            key_name="simulator",
            project_id=project.id,
            project_slug=project.slug,
            allowed_routes=merge_allowed(project.allowed_routes, None),
            allowed_models=None,
            may_use_reserve=False,
            default_route=project.default_route,
        )
    raise invalid("key_id or project_id is required", param="key_id")


def parse_override(model: str, route_config: dict[str, Any]) -> RouteConfig:
    """Validate a ``route_config`` override: ``model`` must name a route (an existing one, a preset or a new
    name), and the config must pass the same validation as a publish."""
    if model == "default" or not re.fullmatch(ROUTE_NAME_PATTERN, model):
        raise invalid("route_config needs model to name a route (not 'default')", param="model")
    try:
        return parse_route_config(validate_route_config(route_config))
    except RouteConfigError as exc:
        raise invalid(f"invalid route config: {exc}", param="route_config") from exc


def requirements_from(model: str, body: dict[str, Any] | None, flags: dict[str, Any] | None) -> Requirements:
    if body is not None:
        data = dict(body)
        data.setdefault("model", model)
        data.setdefault("messages", [{"role": "user", "content": "simulated request"}])
        try:
            return derive_requirements(parse_chat_request(data))
        except ProtocolError as exc:
            raise GatewayError(exc.code, exc.message, 400, param=exc.param) from None
    flags = dict(flags or {})
    unknown = set(flags) - _REQ_FIELDS
    if unknown:
        raise invalid(f"unknown requirement flag(s): {', '.join(sorted(unknown))}", param="requirements")
    return Requirements(**flags)


async def simulate(
    maker: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    key_id: str | None,
    project_id: str | None,
    model: str,
    body: dict[str, Any] | None,
    flags: dict[str, Any] | None,
    overrides: dict[str, Any] | None,
    request_id: str,
    health_policy: HealthPolicy = DEFAULT_POLICY,
    route_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    override = parse_override(model, route_config) if route_config is not None else None
    async with maker() as db:
        try:
            principal = await principal_for(db, key_id=key_id, project_id=project_id, now=now)
        except SimulationRefused as exc:
            return {
                "model": model,
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "http_status": exc.http_status,
                    "reason": exc.reason,
                },
                "explanation": [f"refused before routing: {exc.code} ({exc.reason})"],
            }
        if await kill_switch_engaged(db):
            return {
                "model": model,
                "error": {
                    "code": "kill_switch_active",
                    "message": "the gateway kill switch is engaged",
                    "http_status": 503,
                    "reason": "kill_switch",
                },
                "explanation": ["refused before routing: kill_switch_active"],
            }
        bundle = await build_snapshot(db, now)
    notes = list(bundle.notes)
    if override is not None:
        if model in bundle.disabled_routes:
            notes.append(f"route {model} is disabled; the dry run simulates the draft as if enabled")
        bundle = with_route_override(bundle, model, override)
        notes.append(f"route_config override: simulating an unpublished configuration for route {model}")
    reqs = requirements_from(model, body, flags)
    headers = {
        f"x-keyladder-{k.replace('_', '-')}": str(v) for k, v in (overrides or {}).items() if v is not None
    }
    ov = build_overrides(None, headers)
    out: dict[str, Any] = {
        "model": model,
        "principal": {
            "project_id": principal.project_id,
            "key_id": principal.key_id if key_id else None,
            "may_use_reserve": principal.may_use_reserve,
            "allowed_routes": sorted(principal.allowed_routes)
            if principal.allowed_routes is not None
            else None,
            "allowed_models": sorted(principal.allowed_models)
            if principal.allowed_models is not None
            else None,
        },
        "requirements": requirements_to_dict(reqs),
        "overrides": overrides_dict(ov),
        "snapshot_notes": notes,
    }
    if override is not None:
        out["route_config_override"] = True
    try:
        prepared = prepare_routing(
            principal=principal,
            requested_model=model,
            reqs=reqs,
            overrides=ov,
            bundle=bundle,
            now=now,
            request_id=request_id,
            health_policy=health_policy,
        )
    except GatewayError as exc:
        out["error"] = {"code": exc.code, "message": exc.message, "http_status": exc.http_status}
        return out
    p = prepared.plan
    out["plan"] = plan_to_dict(p)
    if p.error is not None:
        err = plan_error(p, now)
        out["error"] = {"code": err.code, "message": err.message, "http_status": err.http_status}
        return out
    admissions: list[dict[str, Any]] = []
    would: list[str] = []
    for i, c in enumerate(p.candidates):
        d = c.deployment
        areq = AdmissionRequest(
            request_id=request_id,
            attempt_no=i + 1,
            project_id=principal.project_id,
            key_id=principal.key_id,
            provider_slug=d.provider_slug,
            credential_id=d.credential.id,
            pool_id=d.credential.pool_id,
            model_id=d.model.id,
            may_use_reserve=principal.may_use_reserve,
            estimated_input_tokens=reqs.estimated_input_tokens,
            max_output_tokens=admission.max_output_for(reqs.requested_max_output, d.model.max_output_tokens),
            estimated_cost_micro_usd=c.estimated_max_cost_micro_usd,
            is_paid=c.is_paid,
            credential_max_concurrency=d.credential.max_concurrency,
            lease_seconds=None,
        )
        ev = await admission.check_only(maker, areq, now)
        entry: dict[str, Any] = {
            "position": c.position,
            "deployment_id": d.id,
            "label": d.label(),
            "admitted": ev.denial is None,
            "uses_reserve": ev.uses_reserve,
            "limits": [
                {
                    "limit_id": ch.limit_id,
                    "name": ch.name,
                    "metric": ch.metric,
                    "used": ch.used,
                    "requested": ch.requested,
                    "cap": ch.cap,
                    "reserve": ch.reserve,
                    "ok": ch.ok,
                }
                for ch in ev.checks
            ],
        }
        if ev.denial is not None:
            entry["denial"] = ev.denial.as_dict()
        elif len(would) < p.max_attempts:
            would.append(d.label())
        admissions.append(entry)
    out["admission"] = admissions
    out["would_try"] = would
    out["explanation"] = p.explain() + [
        f"admission: {a['label']}: "
        + ("admitted" if a["admitted"] else f"denied by {a['denial']['limit_name']}")
        for a in admissions
    ]
    if not would:
        out["error"] = {
            "code": "quota_exhausted",
            "message": "every candidate would be denied by a limit",
            "http_status": 429,
        }
    return out


__all__ = ["ErrorCode", "principal_for", "requirements_from", "simulate"]
