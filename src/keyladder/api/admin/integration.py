"""Control-plane endpoints backed by the data-plane integration: routing simulator, uncertain-ledger
resolution, on-demand reconciliation, model discovery and demo removal."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from keyladder.api.admin.common import StrictModel, get_or_404
from keyladder.api.admin.decision_models import SimulateResult
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import Credential, UsageEntry
from keyladder.db.tx import write_tx
from keyladder.errors import ErrorCode, GatewayError, conflict, invalid
from keyladder.providers.base import UpstreamError
from keyladder.quota import admission
from keyladder.quota.admission import MAX_COST_MICRO_PER_ROW, MAX_TOKENS_PER_ROW
from keyladder.security.crypto import SecretDecryptError
from keyladder.security.redaction import redact_for_storage
from keyladder.services import credentials as creds
from keyladder.services.audit import record_audit
from keyladder.services.catalog_sync import add_discovered_models
from keyladder.services.health_store import revalidate_credential
from keyladder.services.inference_runtime import GatewayRuntime
from keyladder.services.reconciler import reconcile_once
from keyladder.services.simulate import simulate
from keyladder.services.snapshot import resolve_provider_for

router = APIRouter()


# --------------------------------------------------------------------------- simulator


class RequirementFlags(StrictModel):
    """Typed routing requirement flags for the simulator (instead of a request body)."""

    tools: bool = False
    tool_choice_required: bool = False
    tool_choice_specific: str | None = Field(default=None, min_length=1, max_length=64)
    parallel_tool_calls: bool = False
    json_object: bool = False
    json_schema: bool = False
    json_schema_strict: bool = False
    streaming: bool = False
    vision: bool = False
    reasoning: bool = False
    embeddings: bool = False
    assistant_prefill: bool = False
    estimated_input_tokens: int = Field(default=0, ge=0, le=MAX_TOKENS_PER_ROW)
    requested_max_output: int | None = Field(default=None, ge=1, le=MAX_TOKENS_PER_ROW)


class OverridesIn(StrictModel):
    """Narrowing-only routing overrides (same semantics as the ``x-keyladder-*`` headers)."""

    provider: str | None = Field(default=None, min_length=1, max_length=64)
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    fallback: bool | None = None
    free_only: bool | None = None


class SimulateIn(StrictModel):
    key_id: str | None = Field(default=None, description="simulate as this virtual key (its restrictions)")
    project_id: str | None = Field(default=None, description="or as a key-less principal of this project")
    model: str = Field(min_length=1, max_length=256)
    body: dict[str, Any] | None = Field(default=None, description="a chat-completions body (optional)")
    requirements: RequirementFlags | None = None
    overrides: OverridesIn | None = None
    route_config: dict[str, Any] | None = Field(
        default=None,
        description=(
            "dry-run this unpublished route configuration (e.g. a draft) as the route named by `model`; "
            "validated like a publish, never stored"
        ),
    )


@router.post("/simulate", tags=["simulate"], response_model=SimulateResult, response_model_exclude_unset=True)
async def simulate_route(body: SimulateIn, request: Request, ctx: Ctx, _: Principal) -> SimulateResult:
    """Dry-run routing: same snapshot, plan() and read-only admission; no upstream call or ledger write."""
    runtime = getattr(request.app.state, "gateway", None)
    policy = runtime.health_policy if isinstance(runtime, GatewayRuntime) else None
    kwargs: dict[str, Any] = {} if policy is None else {"health_policy": policy}
    result = await simulate(
        ctx.sessionmaker,
        now=ctx.clock.now(),
        key_id=body.key_id,
        project_id=body.project_id,
        model=body.model,
        body=body.body,
        flags=body.requirements.model_dump(exclude_unset=True) if body.requirements else None,
        overrides=body.overrides.model_dump(exclude_none=True) if body.overrides else None,
        request_id=getattr(request.state, "request_id", "req_simulated"),
        route_config=body.route_config,
        **kwargs,
    )
    return SimulateResult.model_validate(result)


# --------------------------------------------------------------------------- ledger


class LedgerEntryOut(BaseModel):
    id: str
    request_id: str | None
    attempt_no: int
    state: str
    created_at: datetime
    dispatched_at: datetime | None
    finished_at: datetime | None
    lease_expires_at: datetime | None
    project_id: str | None
    key_id: str | None
    provider_slug: str | None
    credential_id: str | None
    pool_id: str | None
    model_id: str | None
    reserved_requests: int
    reserved_input_tokens: int
    reserved_output_tokens: int
    reserved_cost_micro: int
    settled_requests: int
    settled_input_tokens: int
    settled_output_tokens: int
    settled_cost_micro: int
    usage_confidence: str
    note: str | None

    model_config = {"from_attributes": True}


@router.get("/ledger/uncertain", response_model=list[LedgerEntryOut], tags=["usage"])
async def list_uncertain(
    db: DB, _: Principal, limit: int = Query(100, ge=1, le=1000)
) -> list[LedgerEntryOut]:
    """Ledger rows whose outcome is unknown (still counted toward limits at their reserved amounts)."""
    rows = (
        await db.execute(
            select(UsageEntry)
            .where(UsageEntry.state == "uncertain")
            .order_by(UsageEntry.created_at)
            .limit(limit)
        )
    ).scalars()
    return [LedgerEntryOut.model_validate(r) for r in rows]


class ResolveIn(StrictModel):
    action: Literal["settle", "release"]
    input_tokens: int = Field(default=0, ge=0, le=MAX_TOKENS_PER_ROW)
    output_tokens: int = Field(default=0, ge=0, le=MAX_TOKENS_PER_ROW)
    cost_micro: int = Field(default=0, ge=0, le=MAX_COST_MICRO_PER_ROW)
    requests: int = Field(default=1, ge=0, le=1)
    note: str = Field(default="", max_length=500)


RESOLVABLE_STATES = ("uncertain", "settled")


@router.post("/ledger/{entry_id}/resolve", response_model=LedgerEntryOut, tags=["usage"])
async def resolve_uncertain(
    entry_id: str, body: ResolveIn, ctx: Ctx, db: DB, owner: Principal
) -> LedgerEntryOut:
    """Resolve an uncertain row, or repair a settled one: ``settle`` with owner-entered amounts (e.g. from
    the provider's billing page; bounded like every ledger row) or ``release`` (the provider did not
    process or bill it). Reserved rows are in flight and cannot be resolved. Audited.

    The update is conditional on the state that was read (``UPDATE … WHERE state = <read state>``): if the
    executor settled the row in the meantime, nothing is changed and the call returns 409."""
    async with write_tx(db):
        row = await get_or_404(db, UsageEntry, entry_id, "ledger entry")
        if row.state not in RESOLVABLE_STATES:
            raise conflict(f"ledger entry is {row.state}; only uncertain or settled rows can be resolved")
        seen_state = row.state
        seen_amounts = (row.settled_input_tokens, row.settled_output_tokens, row.settled_cost_micro)
        now = ctx.clock.now()
        note = f"resolved by owner: {body.note}".strip()[:500]
        to_state = "settled" if body.action == "settle" else "released"
        await record_audit(
            db,
            owner.actor,
            "ledger.resolve",
            "usage_entry",
            entry_id,
            clock=ctx.clock,
            details={
                "from": seen_state,
                "to": to_state,
                "before": {
                    "input_tokens": seen_amounts[0],
                    "output_tokens": seen_amounts[1],
                    "cost_micro": seen_amounts[2],
                },
                "input_tokens": body.input_tokens,
                "output_tokens": body.output_tokens,
                "cost_micro": body.cost_micro,
            },
        )
        changed = await admission.resolve(
            db,
            entry_id,
            seen_state=seen_state,
            seen_amounts=seen_amounts,
            action="settle" if body.action == "settle" else "release",
            now=now,
            finished_at=row.finished_at,
            note=note,
            requests=body.requests,
            input_tokens=body.input_tokens,
            output_tokens=body.output_tokens,
            cost_micro=body.cost_micro,
        )
        if not changed:
            raise conflict("the ledger entry changed while it was being resolved; reload and retry")
    async with ctx.sessionmaker() as fresh:
        updated = await fresh.get(UsageEntry, entry_id)
        assert updated is not None
        return LedgerEntryOut.model_validate(updated)


@router.post("/ledger/reconcile", tags=["usage"])
async def reconcile_now(ctx: Ctx, _: Principal) -> dict[str, int]:
    """Run one reconciliation pass now (expired leases, retention pruning)."""
    report = await reconcile_once(ctx.sessionmaker, ctx.clock)
    return {
        "released": report.released,
        "uncertain": report.uncertain,
        "traces_pruned": report.traces_pruned,
        "audit_pruned": report.audit_pruned,
        "content_purged": report.content_purged,
    }


# --------------------------------------------------------------------------- discovery


class DiscoverOut(BaseModel):
    provider_slug: str
    added: list[str]
    existing: list[str]
    total: int
    skipped: list[dict[str, str]] = Field(description="first entries skipped, with a reason")
    skipped_count: int
    truncated: bool = Field(description="a per-call or per-provider cap stopped the insert")


@router.post("/credentials/{credential_id}/discover-models", response_model=DiscoverOut, tags=["models"])
async def discover_models(
    credential_id: str, request: Request, ctx: Ctx, db: DB, owner: Principal
) -> DiscoverOut:
    """Owner-triggered network call: list the provider's models with this credential and add unknown ones
    (``origin = discovered``, capabilities unknown except ``chat: inferred``; no price, so routing treats them
    as paid with unknown price until the owner fills them in)."""
    runtime = getattr(request.app.state, "gateway", None)
    if not isinstance(runtime, GatewayRuntime):
        raise GatewayError(ErrorCode.service_unavailable, "data plane is starting", 503, retryable=True)
    row = await get_or_404(db, Credential, credential_id, "credential")
    provider = await resolve_provider_for(db, row.provider_slug)
    if provider is None:
        raise invalid(f"no adapter profile for provider {row.provider_slug}")
    if not provider.configured:
        raise invalid(f"provider_not_configured: provider {row.provider_slug}: {provider.configure_hint()}")
    try:
        secret = creds.decrypt_credential_secret(ctx.master_key, row)
    except SecretDecryptError as exc:
        raise GatewayError(
            ErrorCode.secret_decrypt_failed, "stored secret could not be decrypted", 500
        ) from exc
    slug = row.provider_slug
    await db.rollback()
    adapter = runtime.adapter(provider)
    try:
        listed = await asyncio.wait_for(
            adapter.list_models(secret=secret, base_url=provider.base_url),
            30.0,
        )
    except UpstreamError as err:
        detail = redact_for_storage(err.safe_message, extra_secrets=[secret]) or err.error_class.value
        raise GatewayError(
            "upstream_error", f"model listing failed ({err.error_class.value}): {detail}", 502
        ) from None
    except TimeoutError:
        raise GatewayError("upstream_timeout", "model listing timed out", 504) from None
    finally:
        del secret
    async with write_tx(db):
        result = await add_discovered_models(db, provider_slug=slug, listed=listed, clock=ctx.clock)
        await revalidate_credential(db, credential_id)
        await record_audit(
            db,
            owner.actor,
            "model.discover",
            "credential",
            credential_id,
            clock=ctx.clock,
            details={"provider_slug": slug, "added": result.added[:200], "total": result.total},
        )
    return DiscoverOut(
        provider_slug=slug,
        added=result.added,
        existing=result.existing,
        total=result.total,
        skipped=result.skipped,
        skipped_count=result.skipped_count,
        truncated=result.truncated,
    )


# --------------------------------------------------------------------------- demo


@router.delete("/demo", tags=["demo"])
async def remove_demo_data(ctx: Ctx, db: DB, owner: Principal) -> dict[str, Any]:
    """Remove every object created by demo mode (usage history and traces are kept)."""
    from keyladder.services.demo import remove_demo

    async with write_tx(db):
        counts = await remove_demo(db, clock=ctx.clock, actor=owner.actor)
    return {"removed": counts}


# --------------------------------------------------------------------------- deployment health

HealthState = Literal["healthy", "cooling_down", "circuit_open", "half_open", "quarantined", "disabled"]


class DeploymentHealthOut(BaseModel):
    deployment_id: str
    credential_id: str
    credential_name: str
    provider_slug: str
    model_id: str = Field(description="upstream model id")
    model_row_id: str = Field(description="models.id")
    pool_id: str | None
    state: HealthState
    reason: str | None = Field(description="why the deployment is not healthy (stable code)")
    cooldown_until: datetime | None = Field(
        description="latest applicable cooldown (deployment/credential/pool)"
    )
    opened_until: datetime | None
    consecutive_failures: int
    trip_count: int
    success_count: int
    failure_count: int
    ewma_latency_ms: float | None
    last_error_class: str | None
    last_success_at: datetime | None
    last_failure_at: datetime | None
    probe_started_at: datetime | None
    provider_ratelimit: dict[str, Any] | None = Field(
        description="provider-reported rate-limit snapshot (advisory; source=provider_reported)"
    )


class ProviderHealthOut(BaseModel):
    slug: str
    enabled: bool
    cooldown_until: datetime | None = Field(description="provider-wide cooldown (none are set today)")
    deployments: int
    healthy: int


class PoolHealthOut(BaseModel):
    id: str
    name: str
    provider_slug: str
    cooldown_until: datetime | None
    cooling_down: bool


class HealthOverview(BaseModel):
    generated_at: datetime
    items: list[DeploymentHealthOut]
    providers: list[ProviderHealthOut]
    pools: list[PoolHealthOut]


@router.get("/health/deployments", response_model=HealthOverview, tags=["health"])
async def deployment_health(
    request: Request,
    ctx: Ctx,
    db: DB,
    _: Principal,
    provider: str | None = Query(None, max_length=64),
    credential: str | None = Query(None, max_length=128, description="credential id or name"),
) -> HealthOverview:
    """One row per deployment (credential x model) with its routing health. Metadata only: no secrets,
    upstream error bodies or prompt content (only error *classes* and provider-reported counters)."""
    from keyladder.db.models import DeploymentHealth, QuotaPool
    from keyladder.routing.health import effective_circuit, probe_busy
    from keyladder.routing.snapshot import CircuitState
    from keyladder.services.snapshot import build_snapshot

    now = ctx.clock.now()
    bundle = await build_snapshot(db, now)
    rows = {(r.credential_id, r.model_id): r for r in (await db.execute(select(DeploymentHealth))).scalars()}
    creds = {c.id: c for c in (await db.execute(select(Credential))).scalars()}
    pools = list((await db.execute(select(QuotaPool).order_by(QuotaPool.name))).scalars())
    pool_cd = {p.id: p.cooldown_until for p in pools}
    runtime = getattr(request.app.state, "gateway", None)
    health_policy = runtime.health_policy if isinstance(runtime, GatewayRuntime) else None
    items: list[DeploymentHealthOut] = []
    for d in bundle.snapshot.deployments:
        c, m, hs = d.credential, d.model, d.health
        if provider is not None and d.provider_slug != provider:
            continue
        if credential is not None and credential not in (c.id, c.name):
            continue
        cred_row = creds.get(c.id)
        row = rows.get((c.id, m.id))
        cooldowns = [
            ("deployment_cooldown", hs.cooldown_until),
            ("credential_cooldown", c.cooldown_until),
            ("pool_cooldown", pool_cd.get(c.pool_id) if c.pool_id else None),
        ]
        active = [(name, t) for name, t in cooldowns if t is not None and t > now]
        circuit = effective_circuit(hs, now)
        state: HealthState = "healthy"
        reason: str | None = None
        provider_enabled = (
            bundle.providers[d.provider_slug].enabled if d.provider_slug in bundle.providers else True
        )
        resolved = bundle.providers.get(d.provider_slug)
        if c.health.quarantined:
            state, reason = "quarantined", "credential_quarantined"
        elif not provider_enabled:
            state, reason = "disabled", "provider_disabled"
        elif resolved is not None and not resolved.configured:
            state, reason = "disabled", "provider_not_configured"
        elif cred_row is not None and not cred_row.enabled:
            state, reason = "disabled", "credential_disabled"
        elif c.expires_at is not None and c.expires_at <= now:
            state, reason = "disabled", "credential_expired"
        elif not m.enabled:
            state, reason = "disabled", "model_disabled"
        elif hs.disabled_reason:
            state, reason = "disabled", hs.disabled_reason
        elif circuit is CircuitState.OPEN:
            state, reason = "circuit_open", hs.last_error_class
        elif circuit is CircuitState.HALF_OPEN:
            busy = probe_busy(hs, now, health_policy) if health_policy else hs.half_open_in_flight
            state, reason = "half_open", "probe_in_flight" if busy else "awaiting_probe"
        elif active:
            state, reason = "cooling_down", max(active, key=lambda a: a[1])[0]
        latest = max((t for _, t in active), default=None)
        items.append(
            DeploymentHealthOut(
                deployment_id=d.id,
                credential_id=c.id,
                credential_name=c.name,
                provider_slug=d.provider_slug,
                model_id=m.model_id,
                model_row_id=m.id,
                pool_id=c.pool_id,
                state=state,
                reason=reason,
                cooldown_until=latest,
                opened_until=hs.opened_until,
                consecutive_failures=hs.consecutive_failures,
                trip_count=hs.trip_count,
                success_count=hs.success_count,
                failure_count=hs.failure_count,
                ewma_latency_ms=hs.ewma_latency_ms,
                last_error_class=hs.last_error_class or (cred_row.last_error_class if cred_row else None),
                last_success_at=row.last_success_at if row else None,
                last_failure_at=row.last_failure_at if row else None,
                probe_started_at=hs.probe_started_at if hs.half_open_in_flight else None,
                provider_ratelimit=row.provider_ratelimit if row else None,
            )
        )
    providers: dict[str, ProviderHealthOut] = {}
    for item in items:
        p = providers.get(item.provider_slug)
        if p is None:
            res = bundle.providers.get(item.provider_slug)
            cd = bundle.snapshot.scope_cooldowns.get(f"provider:{item.provider_slug}")
            p = providers[item.provider_slug] = ProviderHealthOut(
                slug=item.provider_slug,
                enabled=res.enabled if res else True,
                cooldown_until=cd,
                deployments=0,
                healthy=0,
            )
        p.deployments += 1
        p.healthy += item.state == "healthy"
    return HealthOverview(
        generated_at=now,
        items=items,
        providers=sorted(providers.values(), key=lambda p: p.slug),
        pools=[
            PoolHealthOut(
                id=p.id,
                name=p.name,
                provider_slug=p.provider_slug,
                cooldown_until=p.cooldown_until,
                cooling_down=p.cooldown_until is not None and p.cooldown_until > now,
            )
            for p in pools
        ],
    )


# --------------------------------------------------------------------------- playground


class PlaygroundOverrides(StrictModel):
    """Narrowing-only routing overrides (same semantics as the ``x-keyladder-*`` headers)."""

    provider: str | None = Field(default=None, min_length=1, max_length=64)
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    fallback: bool | None = None
    free_only: bool | None = None


class PlaygroundIn(StrictModel):
    project_id: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=256)
    messages: list[dict[str, Any]] = Field(min_length=1, max_length=2000)
    max_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    response_format: dict[str, Any] | None = None
    stream: bool = False
    overrides: PlaygroundOverrides | None = None


class PlaygroundServedBy(BaseModel):
    route: str | None
    provider: str | None
    model: str | None
    credential: str | None
    attempts: int


class PlaygroundOut(BaseModel):
    trace_id: str
    response: dict[str, Any] = Field(description="the OpenAI chat.completion object")
    served_by: PlaygroundServedBy


@router.post(
    "/playground",
    tags=["playground"],
    response_model=PlaygroundOut,
    responses={200: {"content": {"text/event-stream": {}}, "description": "JSON, or SSE when stream=true"}},
)
async def playground(body: PlaygroundIn, request: Request, ctx: Ctx, db: DB, owner: Principal) -> Any:
    """Run a chat completion through the real data-plane pipeline as the given project (no virtual key):
    same permission merge, paid rules, admission and limits as ``/v1/chat/completions``. Playground traffic
    counts against the project's limits and never draws on the protected reserve (that requires a key
    flag). The trace is tagged ``source=playground``; an audit event records metadata only."""
    from fastapi.responses import JSONResponse

    from keyladder.db.models import Project
    from keyladder.services.inference import service_for
    from keyladder.services.inference_runtime import KeyPrincipal
    from keyladder.services.traces import TraceRecorder

    project = await db.get(Project, body.project_id)
    if project is None:
        raise GatewayError(ErrorCode.not_found, "project not found", 404, param="project_id")
    if not project.enabled:
        raise invalid("project is disabled", param="project_id")
    principal = KeyPrincipal(
        key_id=None,
        key_public_id="playground",
        key_name="playground",
        project_id=project.id,
        project_slug=project.slug,
        allowed_routes=frozenset(project.allowed_routes) if project.allowed_routes is not None else None,
        allowed_models=None,
        may_use_reserve=False,
        default_route=project.default_route,
    )
    project_id = project.id
    await db.rollback()  # expires ORM objects: only plain values are used below
    rid = getattr(request.state, "request_id", None) or "req_playground"
    chat: dict[str, Any] = {"model": body.model, "messages": body.messages, "stream": body.stream}
    for name in ("max_tokens", "temperature", "tools", "tool_choice", "response_format"):
        value = getattr(body, name)
        if value is not None:
            chat[name] = value
    headers: dict[str, str] = {}
    if body.overrides is not None:
        ov = body.overrides
        if ov.provider is not None:
            headers["x-keyladder-provider"] = ov.provider
        if ov.max_attempts is not None:
            headers["x-keyladder-max-attempts"] = str(ov.max_attempts)
        if ov.fallback is not None:
            headers["x-keyladder-fallback"] = "true" if ov.fallback else "false"
        if ov.free_only:
            headers["x-keyladder-free-only"] = "true"
    async with write_tx(db):
        await record_audit(
            db,
            owner.actor,
            "playground.request",
            "project",
            project_id,
            clock=ctx.clock,
            details={
                "trace_id": rid,
                "model": body.model[:256],
                "stream": body.stream,
                "messages": len(body.messages),
                "tools": len(body.tools or []),
            },
        )
    rec = TraceRecorder(
        request_id=rid,
        endpoint="/admin/api/playground",
        created_at=ctx.clock.now(),
        client_request_id=None,
    )
    rec.decision["source"] = "playground"
    rec.decision["actor"] = owner.actor.name
    response = await service_for(request).handle_principal(principal, chat, "chat", rec, headers)
    if body.stream:
        response.headers["x-keyladder-trace-id"] = rid
        return response
    payload = json.loads(bytes(response.body))
    h = response.headers
    return JSONResponse(
        PlaygroundOut(
            trace_id=rid,
            response=payload,
            served_by=PlaygroundServedBy(
                route=h.get("x-keyladder-route"),
                provider=h.get("x-keyladder-provider"),
                model=h.get("x-keyladder-model"),
                credential=h.get("x-keyladder-credential"),
                attempts=int(h.get("x-keyladder-attempts", "0")),
            ),
        ).model_dump(mode="json"),
        headers={"x-keyladder-trace-id": rid},
    )
