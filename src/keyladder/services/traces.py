"""Request traces: one ``requests`` row plus one ``request_attempts`` row per upstream attempt.

A trace stores *metadata only*: requirements, the full routing decision (ranked candidates, every rejection
with its reason codes, admission denials with the limit name, skipped candidates), attempts with error
classes, HTTP status and latency, usage, cost, confidence and the outcome. Prompts, responses and secrets are
never stored here. With the opt-in ``content_capture`` setting, the scrubbed request messages and response
text go to a separate ``trace_contents`` row with a short expiry of its own (``services/content_capture.py``).
Upstream error text is stored only after ``security.redaction.redact_for_storage`` with the exact credential
secret.

Timings: ``total_ms`` (request start to outcome), ``upstream_ms`` (sum of the dispatched attempts'
``latency_ms``) and ``overhead_ms`` (``total_ms - upstream_ms``: the gateway's own time). Each attempt also
records ``overhead_ms``: the gateway time spent on it before dispatch (admission, egress check, secret
decrypt, request build).

Outcome (``requests.status``): ``success``, ``error`` (no upstream success), ``partial`` (stream failed
after the first byte reached the client), ``cancelled`` (client went away) or ``rejected`` (refused before
any upstream attempt: auth, validation, permissions, routing, limits).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.db.config_version import VOLATILE_OPTION
from keyladder.db.models import RequestAttempt, RequestTrace, VirtualKey
from keyladder.db.tx import write_tx
from keyladder.ids import new_ulid
from keyladder.routing.engine import RoutePlan
from keyladder.routing.requirements import Requirements
from keyladder.security.redaction import redact_for_storage
from keyladder.services.content_capture import ContentCapture

log = logging.getLogger("keyladder.traces")

KEY_TOUCH_INTERVAL = timedelta(seconds=60)


@dataclass
class AttemptRecord:
    ordinal: int
    deployment_id: str
    provider_slug: str
    model_id: str
    upstream_model: str
    credential_id: str
    credential_name: str
    started_at: datetime
    ended_at: datetime | None = None
    outcome: str = "pending"
    error_class: str | None = None
    http_status: int | None = None
    latency_ms: int | None = None
    overhead_ms: int | None = None
    retry_after_s: float | None = None
    committed_stream: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    usage_confidence: str | None = None
    ledger_entry_id: str | None = None
    ledger_state: str | None = None
    message: str | None = None
    adjustments: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for k in ("started_at", "ended_at"):
            v = data[k]
            data[k] = v.isoformat() if isinstance(v, datetime) else v
        data["adjustments"] = list(self.adjustments)
        return data


def plan_to_dict(plan: RoutePlan) -> dict[str, Any]:
    return {
        "requested_model": plan.requested_model,
        "resolution": plan.resolution,
        "route": plan.route_name,
        "strategy": plan.strategy,
        "max_attempts": plan.max_attempts,
        "deadline_ms": plan.deadline_ms,
        "retry_uncertain": plan.retry_uncertain,
        "error": {"code": plan.error.code, "message": plan.error.message} if plan.error else None,
        "notes": list(plan.notes),
        "candidates": [
            {
                "position": c.position,
                "deployment_id": c.deployment.id,
                "label": c.deployment.label(),
                "provider": c.deployment.provider_slug,
                "model": c.deployment.model.model_id,
                "credential": c.deployment.credential.name,
                "target_index": c.target_index,
                "paid": c.is_paid,
                "estimated_max_cost_micro_usd": c.estimated_max_cost_micro_usd,
                "probe": c.probe,
                "rank_reasons": list(c.rank_reasons),
            }
            for c in plan.candidates
        ],
        "rejected": [
            {
                "deployment_id": r.deployment.id,
                "label": r.deployment.label(),
                "provider": r.deployment.provider_slug,
                "model": r.deployment.model.model_id,
                "credential": r.deployment.credential.name,
                "target_index": r.target_index,
                "reasons": list(r.reasons),
            }
            for r in plan.rejected
        ],
        "explain": plan.explain(),
    }


def requirements_to_dict(reqs: Requirements) -> dict[str, Any]:
    data = asdict(reqs)
    data["required_capabilities"] = [c.value for c in reqs.required_capabilities()]
    return data


@dataclass
class TraceRecorder:
    request_id: str
    endpoint: str
    created_at: datetime
    client_request_id: str | None = None
    project_id: str | None = None
    key_id: str | None = None
    requested_model: str | None = None
    route_name: str | None = None
    route_version: int | None = None
    strategy: str | None = None
    stream: bool = False
    requirements: dict[str, Any] | None = None
    decision: dict[str, Any] = field(default_factory=dict)
    attempts: list[AttemptRecord] = field(default_factory=list)
    status: str = "pending"
    http_status: int | None = None
    error_code: str | None = None
    provider_slug: str | None = None
    model_id: str | None = None
    credential_id: str | None = None
    first_byte_ms: int | None = None
    total_ms: int | None = None
    upstream_ms: int | None = None
    overhead_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_micro: int | None = None
    cost_confidence: str | None = None
    #: the key's ``last_used_at`` as read at authentication (decides whether the trace touches it).
    key_last_used_at: datetime | None = None
    #: secrets to scrub from any stored text (credential secrets used by this request).
    _secrets: list[str] = field(default_factory=list, repr=False)
    #: opt-in content capture for this request (``None`` = capture off, the default).
    capture: ContentCapture | None = field(default=None, repr=False)
    written: bool = False
    #: ledger/health writes queued by the executor (successful settlement): they commit in the trace's
    #: write transaction, so a successful request costs one write transaction less.
    pending: list[PendingWrite] = field(default_factory=list, repr=False)
    started_monotonic: float = field(default_factory=time.monotonic)

    def add_secret(self, secret: str) -> None:
        if secret:
            self._secrets.append(secret)

    def scrub(self, text: str | None, limit: int = 300) -> str | None:
        return redact_for_storage(text, limit=limit, extra_secrets=self._secrets)

    def note(self, key: str, value: Any) -> None:
        self.decision.setdefault(key, []).append(value)

    def set_plan(self, plan: RoutePlan) -> None:
        self.decision["plan"] = plan_to_dict(plan)
        self.route_name = plan.route_name
        self.strategy = plan.strategy

    def finish(
        self,
        *,
        status: str,
        http_status: int | None,
        error_code: str | None = None,
        error_message: str | None = None,
        now: datetime,
    ) -> None:
        self.status = status
        self.http_status = http_status
        self.error_code = error_code
        if error_message:
            self.decision["error_message"] = self.scrub(error_message)
        self.total_ms = max(0, int((time.monotonic() - self.started_monotonic) * 1000))
        self.upstream_ms, self.overhead_ms = split_timings(self.total_ms, self.attempts)


def split_timings(total_ms: int, attempts: list[AttemptRecord]) -> tuple[int | None, int]:
    """``(upstream_ms, overhead_ms)``: upstream is the sum of the attempts' measured upstream latency
    (``None`` when no attempt was dispatched); overhead is the rest of ``total_ms``, never negative."""
    measured = [a.latency_ms for a in attempts if a.latency_ms is not None]
    if not measured:
        return None, total_ms
    upstream = sum(max(0, m) for m in measured)
    return upstream, max(0, total_ms - upstream)


@dataclass(frozen=True)
class PendingWrite:
    """A write queued on the trace (final review F8). ``committed`` runs only once the write is known to
    commit: in the combined transaction, just before the trace rows that commit atomically with it (so the
    trace records the outcome); in the separate retry, after the write's own commit. ``rolled_back`` runs
    when a combined attempt failed, before the separate retry."""

    run: Callable[[AsyncSession], Awaitable[None]]
    committed: Callable[[], None] | None = None
    rolled_back: Callable[[], None] | None = None


def _notify(hook: Callable[[], None] | None) -> None:
    if hook is not None:
        hook()


async def write_trace(
    maker: async_sessionmaker[AsyncSession],
    rec: TraceRecorder,
    *,
    now: datetime,
    retention_days: int,
    touch_key: bool = True,
) -> None:
    """Persist the trace (one transaction). Never raises: a trace failure must not fail the response."""
    if rec.written:
        return
    rec.written = True

    async def rows(db: AsyncSession) -> None:
        # Built here, after the queued writes ran: the attempts' ledger_state reflects what committed.
        decision = dict(rec.decision)
        decision["attempts"] = [a.as_dict() for a in rec.attempts]
        db.add(
            RequestTrace(
                id=rec.request_id,
                client_request_id=rec.client_request_id,
                created_at=rec.created_at,
                finished_at=now,
                project_id=rec.project_id,
                key_id=rec.key_id,
                endpoint=rec.endpoint,
                requested_model=(rec.requested_model or "")[:256] or None,
                route_name=rec.route_name,
                route_version=rec.route_version,
                strategy=rec.strategy,
                stream=rec.stream,
                requirements=rec.requirements,
                decision=decision,
                status=rec.status,
                http_status=rec.http_status,
                error_code=rec.error_code,
                provider_slug=rec.provider_slug,
                model_id=rec.model_id,
                credential_id=rec.credential_id,
                attempts_count=len(rec.attempts),
                first_byte_ms=rec.first_byte_ms,
                total_ms=rec.total_ms,
                upstream_ms=rec.upstream_ms,
                overhead_ms=rec.overhead_ms,
                input_tokens=rec.input_tokens,
                output_tokens=rec.output_tokens,
                cost_micro=rec.cost_micro,
                cost_confidence=rec.cost_confidence,
                retention_until=rec.created_at + timedelta(days=retention_days),
            )
        )
        await db.flush()
        if rec.capture is not None:
            content = rec.capture.row(rec.request_id, created_at=rec.created_at, extra_secrets=rec._secrets)
            if content is not None:
                db.add(content)
        for a in rec.attempts:
            db.add(
                RequestAttempt(
                    id=new_ulid(),
                    request_id=rec.request_id,
                    ordinal=a.ordinal,
                    provider_slug=a.provider_slug,
                    model_id=a.model_id,
                    credential_id=a.credential_id,
                    started_at=a.started_at,
                    ended_at=a.ended_at,
                    outcome=a.outcome[:32],
                    error_class=a.error_class,
                    http_status=a.http_status,
                    latency_ms=a.latency_ms,
                    overhead_ms=a.overhead_ms,
                    retry_after_s=a.retry_after_s,
                    committed_stream=a.committed_stream,
                    input_tokens=a.input_tokens,
                    output_tokens=a.output_tokens,
                )
            )
        last = rec.key_last_used_at
        if touch_key and rec.key_id and (last is None or now - last >= KEY_TOUCH_INTERVAL):
            # throttled, conditional (no read); informational only, so no config-version bump
            cutoff = now - KEY_TOUCH_INTERVAL
            await db.execute(
                update(VirtualKey)
                .where(
                    VirtualKey.id == rec.key_id,
                    or_(VirtualKey.last_used_at.is_(None), VirtualKey.last_used_at <= cutoff),
                )
                .values(last_used_at=now)
                .execution_options(**{VOLATILE_OPTION: True}, synchronize_session=False)
            )

    pending = list(rec.pending)
    rec.pending.clear()
    try:
        async with maker() as db, write_tx(db):
            for op in pending:
                await op.run(db)
            for op in pending:
                _notify(op.committed)  # the trace rows below commit atomically with these writes
            await rows(db)
        return
    except Exception as exc:
        for op in pending:
            _notify(op.rolled_back)
        if not pending:
            log.error("trace write failed: %s", type(exc).__name__, extra={"request_id": rec.request_id})
            return
        log.error(
            "combined settlement+trace write failed (%s); retrying separately",
            type(exc).__name__,
            extra={"request_id": rec.request_id},
        )
    for op in pending:  # the settlement must not depend on the trace succeeding
        try:
            async with maker() as db, write_tx(db):
                await op.run(db)
        except Exception as exc:
            log.error("settlement write failed: %s", type(exc).__name__, extra={"request_id": rec.request_id})
        else:
            _notify(op.committed)
    try:
        async with maker() as db, write_tx(db):
            await rows(db)
    except SQLAlchemyError as exc:
        log.error("trace write failed: %s", type(exc).__name__, extra={"request_id": rec.request_id})
