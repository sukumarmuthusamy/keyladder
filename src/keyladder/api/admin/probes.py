"""Capability probes from the dashboard: ``POST /admin/api/models/{id}/probe``.

The same engine as ``keyladder live-check --probe`` (``services/live_check.py``): the same plan, caps,
per-provider delay, paid rule (routing's ``paid_reason``: a paid target is refused unless ``allow_paid``,
the gateway's ``paid_usage_enabled`` and the credential's ``paid_allowed`` are all set), the same
no-inference credential check first, and the same recording (``verified``/``unsupported`` with
``source=live_probe``, audited per capability). Extra rails for the API:

* ``dry_run`` returns the plan without any probe call (the credential check still lists models: no
  inference, no cost);
* executing needs ``consent: true`` in the body; without it the request is refused before anything runs;
* one probe run at a time per gateway (409 otherwise);
* every run is audited as ``model.probe`` (plan size, calls made, results; never prompts or responses).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.api.admin.common import StrictModel, get_or_404
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.models import Credential, CredentialModel, ModelEntry
from keyladder.db.tx import write_tx
from keyladder.errors import ErrorCode, GatewayError, conflict, invalid
from keyladder.services.audit import record_audit
from keyladder.services.inference_runtime import GatewayRuntime
from keyladder.services.live_check import (
    PROBE_ORDER,
    LiveCheckError,
    LiveCheckOptions,
    LiveCheckReport,
    run_live_check,
)

router = APIRouter(prefix="/models", tags=["models"])


class ProbeIn(StrictModel):
    consent: bool = Field(
        default=False,
        description="must be true to run the probes: they are real (tiny) requests to the provider and count "
        "against its quota",
    )
    dry_run: bool = Field(default=False, description="return the plan only; no probe is sent")
    credential_id: str | None = Field(
        default=None,
        max_length=64,
        description="probe through this credential (default: the first enabled "
        "credential of the model's provider that serves it, by priority)",
    )
    include_vision: bool = False
    reprobe: bool = Field(default=False, description="re-test verified and probe-recorded unsupported states")
    allow_paid: bool = Field(
        default=False,
        description="permit a paid target; it is still refused unless paid_usage_enabled and the "
        "credential's paid_allowed are on (same rule as the CLI's --allow-paid)",
    )


class ProbeCredentialOut(BaseModel):
    credential: str
    provider: str
    status: Literal["ok", "failed", "skipped"]
    detail: str
    error_class: str | None = None
    models_listed: int | None = None


class PlannedProbeOut(BaseModel):
    credential: str
    provider: str
    model: str
    probe: str
    est_input_tokens: int
    max_output_tokens: int
    paid: bool


class SkippedProbeOut(BaseModel):
    credential: str
    model: str
    probe: str
    reason: str


class ProbeOutcomeOut(BaseModel):
    credential: str
    provider: str
    model: str
    probe: str
    result: Literal["verified", "unsupported", "inconclusive", "error", "not_run"]
    detail: str
    error_class: str | None = None
    http_status: int | None = None
    finish_reason: str | None = None
    response_chars: int | None = None
    latency_ms: int | None = None
    retry_after_s: float | None = None
    written: bool = Field(description="the result was recorded on the model")


class EstimatedTokensOut(BaseModel):
    input: int
    max_output: int


class ProbeOut(BaseModel):
    model_id: str
    provider_slug: str
    model: str
    credential: str
    dry_run: bool
    confirmed: bool = Field(description="probes were executed (consent given and a plan to run)")
    credentials: list[ProbeCredentialOut]
    plan: list[PlannedProbeOut]
    skipped: list[SkippedProbeOut]
    outcomes: list[ProbeOutcomeOut]
    calls_made: int
    planned_calls: int
    estimated_tokens: EstimatedTokensOut
    warnings: list[str]


def _lock(request: Request) -> asyncio.Lock:
    lock = getattr(request.app.state, "probe_lock", None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        request.app.state.probe_lock = lock
    return lock


async def _pick_credential(db: AsyncSession, model: ModelEntry, credential_id: str | None) -> Credential:
    if credential_id is not None:
        cred = await db.get(Credential, credential_id)
        if cred is None or cred.provider_slug != model.provider_slug:
            raise invalid("credential not found for this model's provider", param="credential_id")
        if not cred.enabled:
            raise invalid("credential is disabled", param="credential_id")
        return cred
    creds = list(
        (
            await db.execute(
                select(Credential)
                .where(Credential.provider_slug == model.provider_slug, Credential.enabled.is_(True))
                .order_by(Credential.priority, Credential.id)
            )
        ).scalars()
    )
    for cred in creds:
        assigned = list(
            (
                await db.execute(
                    select(CredentialModel.model_id, CredentialModel.enabled).where(
                        CredentialModel.credential_id == cred.id
                    )
                )
            ).all()
        )
        # no explicit assignment = the credential serves every model of its provider (as in routing)
        if not assigned or any(mid == model.id and enabled for mid, enabled in assigned):
            return cred
    raise invalid(
        f"no enabled credential of provider {model.provider_slug} serves this model", param="credential_id"
    )


@dataclass(frozen=True)
class _Target:
    id: str
    provider_slug: str
    model: str


def _out(target: _Target, label: str, report: LiveCheckReport) -> ProbeOut:
    data = report.to_json()
    return ProbeOut(
        model_id=target.id,
        provider_slug=target.provider_slug,
        model=target.model,
        credential=label,
        dry_run=report.dry_run,
        confirmed=report.confirmed,
        credentials=[ProbeCredentialOut.model_validate(c) for c in data["credentials"]],
        plan=[PlannedProbeOut.model_validate(p) for p in data["plan"]],
        skipped=[SkippedProbeOut.model_validate(s) for s in data["skipped"]],
        outcomes=[ProbeOutcomeOut.model_validate(o) for o in data["outcomes"]],
        calls_made=report.calls_made,
        planned_calls=len(report.plan),
        estimated_tokens=EstimatedTokensOut.model_validate(data["estimated_tokens"]),
        warnings=list(report.warnings),
    )


@router.post("/{model_id}/probe", response_model=ProbeOut)
async def probe_model(
    model_id: str, body: ProbeIn, request: Request, ctx: Ctx, db: DB, owner: Principal
) -> ProbeOut:
    """Check this model's capabilities with tiny live requests (chat, streaming, tools, JSON object, JSON
    schema; vision on request), exactly like ``keyladder live-check --probe``. Call with ``dry_run: true``
    first to get the plan; run it with ``consent: true``. Paid targets are refused as in the CLI."""
    if not body.dry_run and not body.consent:
        raise invalid(
            "running capability probes sends real requests to the provider: set consent=true "
            "(or dry_run=true for the plan only)",
            param="consent",
        )
    runtime = getattr(request.app.state, "gateway", None)
    if not isinstance(runtime, GatewayRuntime):
        raise GatewayError(ErrorCode.service_unavailable, "data plane is starting", 503, retryable=True)
    model = await get_or_404(db, ModelEntry, model_id, "model")
    cred = await _pick_credential(db, model, body.credential_id)
    label = f"{cred.provider_slug}/{cred.name}"
    target = _Target(model.id, model.provider_slug, model.model_id)
    await db.rollback()  # expires ORM objects: only the plain values above are used below
    probes = len(PROBE_ORDER)
    options = LiveCheckOptions(
        credentials=(label,),
        providers=(target.provider_slug,),
        models=(f"{target.provider_slug}/{target.model}",),
        probe=True,
        include_vision=body.include_vision,
        reprobe=body.reprobe,
        max_calls=probes,
        per_provider=probes,
        allow_paid=body.allow_paid,
        dry_run=body.dry_run,
    )
    lock = _lock(request)
    if lock.locked():
        raise conflict("a capability check is already running; wait for it to finish")
    consent = body.consent

    async def confirm(_: LiveCheckReport) -> bool:
        return consent

    sleep = getattr(request.app.state, "probe_sleep", None) or asyncio.sleep
    async with lock:
        try:
            report = await run_live_check(
                ctx.sessionmaker,
                ctx.master_key,
                clock=ctx.clock,
                options=options,
                actor=owner.actor,
                adapter_for=runtime.adapter,
                confirm=confirm,
                sleep=sleep,
            )
        except LiveCheckError as exc:  # pragma: no cover - the options above are always valid
            raise invalid(str(exc)) from exc
    async with ctx.sessionmaker() as audit_db, write_tx(audit_db):
        await record_audit(
            audit_db,
            owner.actor,
            "model.probe",
            "model",
            target.id,
            clock=ctx.clock,
            details={
                "model": f"{target.provider_slug}/{target.model}",
                "credential": label,
                "dry_run": body.dry_run,
                "executed": report.confirmed,
                "planned_calls": len(report.plan),
                "calls_made": report.calls_made,
                "skipped": len(report.skipped),
                "results": {o.probe: o.result for o in report.outcomes},
            },
        )
    return _out(target, label, report)
