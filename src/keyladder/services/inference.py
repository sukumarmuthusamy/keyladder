"""The data-plane request pipeline (architecture sections 1, 4, 5 and 6).

``authenticate → permissions → kill switch → parse → requirements → snapshot → plan → for each candidate:
admission → decrypt → adapter → settle/fallback`` and a trace for every request.

Execution rules (see docs/api.md and docs/quotas.md):

* Candidates are tried in plan order. ``max_attempts`` counts *upstream dispatches*; a candidate denied by
  admission (no upstream call) or skipped is recorded and does not consume an attempt.
* After an auth/permission failure or quota exhaustion, every remaining deployment of that credential (and,
  for pooled quota exhaustion, of that pool) is skipped (``RoutePlan.remaining_after``).
* The monotonic deadline is checked before every attempt and bounds every upstream call. Retry-After is
  honoured by cooling the deployment down and moving to the next candidate — the gateway never sleeps; if
  every candidate is rate-limited, the client receives ``429`` with the smallest Retry-After.
* Streaming commits on the first chunk that carries output (content, tool call, refusal or finish reason);
  role-only chunks are held back, so an upstream that fails right after ``message_start`` still falls back.
  After commit there is no fallback: a mid-stream failure ends the SSE stream with an error event and the
  ledger is settled with the (estimated) partial usage.
* The decrypted secret exists only in memory for the duration of one attempt and is scrubbed from every
  stored text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

import anyio
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.api.context import AppContext
from keyladder.catalog.egress import EgressError
from keyladder.catalog.pricing import cost_micro_usd
from keyladder.db.models import Credential
from keyladder.db.tx import write_tx
from keyladder.errors import ErrorCode, GatewayError
from keyladder.protocol.anthropic_messages import (
    OpenAIToAnthropicStream,
    anthropic_to_internal,
    error_event,
    event_to_sse,
    internal_response_to_anthropic,
    parse_messages_request,
)
from keyladder.protocol.errors import ProtocolError, TranslationError
from keyladder.protocol.openai_chat import (
    ChatCompletionChunk,
    ChatCompletionRequest,
    EmbeddingsRequest,
    dump_chunk,
    dump_completion,
    parse_chat_request,
)
from keyladder.protocol.sse import DONE_BYTES, encode_json
from keyladder.providers.base import (
    AdapterRequest,
    EmbeddingsAdapterRequest,
    EmbeddingsCapable,
    ErrorClass,
    FallbackDecision,
    LedgerOutcome,
    UpstreamError,
    UsageConfidence,
    UsageReport,
    fallback_action,
)
from keyladder.providers.http import chunk_has_output
from keyladder.quota import admission
from keyladder.quota.admission import AdmissionRequest, Denial, Reservation
from keyladder.routing.engine import PlannedCandidate, RoutePlan
from keyladder.routing.requirements import Requirements, derive_requirements, embeddings_requirements
from keyladder.security.crypto import EncryptedSecret, SecretDecryptError, decrypt_secret
from keyladder.services import app_settings, health_store
from keyladder.services import credentials as creds
from keyladder.services.content_capture import DEFAULT_RETENTION_HOURS, ContentCapture
from keyladder.services.inference_runtime import (
    GatewayRuntime,
    KeyPrincipal,
    authenticate,
    build_overrides,
    check_endpoint,
    extract_token,
    overrides_dict,
    prepare_routing,
)
from keyladder.services.inference_scrub import SecretScrubber
from keyladder.services.snapshot import ResolvedProvider, SecretMaterial, SnapshotBundle, check_dispatch_url
from keyladder.services.traces import (
    AttemptRecord,
    PendingWrite,
    TraceRecorder,
    requirements_to_dict,
    write_trace,
)

log = logging.getLogger("keyladder.inference")

Endpoint = Literal["chat", "messages", "embeddings"]
ENDPOINT_PATHS = {"chat": "/v1/chat/completions", "messages": "/v1/messages", "embeddings": "/v1/embeddings"}


# --------------------------------------------------------------------------------------------- errors


def protocol_to_gateway(exc: ProtocolError) -> GatewayError:
    status = exc.http_status if 400 <= exc.http_status <= 599 else 400
    return GatewayError(exc.code, exc.message, status, param=exc.param)


def _retry_after_from(dt: datetime | None, now: datetime) -> float | None:
    if dt is None:
        return None
    return max(1.0, math.ceil((dt - now).total_seconds()))


def plan_error(p: RoutePlan, now: datetime) -> GatewayError:
    assert p.error is not None
    code = p.error.code
    if code == "model_not_found":
        return GatewayError(ErrorCode.model_not_found, p.error.message, 404, param="model")
    if code == "model_not_served":
        return GatewayError(ErrorCode.model_not_served, p.error.message, 404, param="model")
    if code == "route_not_allowed_for_key":
        return GatewayError("route_not_allowed_for_key", p.error.message, 403, param="model")
    if code == "kill_switch":
        return GatewayError(ErrorCode.kill_switch_active, "the gateway kill switch is engaged", 503)
    # no_eligible_candidates: summarise the reasons
    counts: dict[str, int] = {}
    for r in p.rejected:
        for reason in r.reasons:
            counts[reason] = counts.get(reason, 0) + 1
    summary = ", ".join(
        f"{n}x {reason}" for reason, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )
    transient = {"cooldown", "circuit_open", "circuit_half_open_busy", "limit_exhausted"}
    only_transient = bool(p.rejected) and any(set(r.reasons) <= transient for r in p.rejected)
    details = [{"candidate": r.deployment.label(), "reasons": list(r.reasons)} for r in p.rejected[:20]]
    message = "no eligible candidates" + (f": {summary}" if summary else " (no deployment matches the route)")
    if only_transient:
        until = [
            t
            for r in p.rejected
            if set(r.reasons) <= transient
            for t in (r.deployment.health.cooldown_until, r.deployment.credential.cooldown_until)
            if t is not None and t > now
        ]
        retry = _retry_after_from(min(until), now) if until else 1.0
        return GatewayError(
            ErrorCode.no_eligible_candidates, message, 503, retryable=True, retry_after=retry, details=details
        )
    return GatewayError(ErrorCode.no_eligible_candidates, message, 400, param="model", details=details)


_CLIENT_ERROR_CODES = {
    ErrorClass.INVALID_REQUEST: ("invalid_request", 400),
    ErrorClass.CONTEXT_TOO_LONG: ("context_too_long", 400),
    ErrorClass.CONTENT_FILTERED: ("content_filtered", 400),
}


# --------------------------------------------------------------------------------------------- executor state


@dataclass
class Attempt:
    candidate: PlannedCandidate
    provider: ResolvedProvider
    reservation: Reservation
    record: AttemptRecord
    secret: str = field(repr=False)
    areq: AdapterRequest | None = field(default=None, repr=False)
    ledger_done: bool = False
    dispatched: bool = False
    t0: float = 0.0
    #: monotonic time the gateway started preparing this attempt (admission); ``t0 - t_prep`` is overhead.
    t_prep: float = 0.0
    #: claim token of the half-open probe this attempt holds (``None`` = not a probe).
    probe_claimed_at: datetime | None = None


@dataclass
class Failure:
    candidate: PlannedCandidate
    error_class: str
    decision: FallbackDecision | None
    retry_after_s: float | None
    message: str
    http_status: int | None


class Executor:
    """Walks the plan's candidates for one request (admission → dispatch → settle / fallback)."""

    def __init__(
        self,
        *,
        ctx: AppContext,
        runtime: GatewayRuntime,
        principal: KeyPrincipal,
        plan: RoutePlan,
        reqs: Requirements,
        rec: TraceRecorder,
        request_id: str,
        providers: dict[str, ResolvedProvider],
        secrets: Mapping[str, SecretMaterial] | None = None,
    ) -> None:
        self.ctx = ctx
        self.bundle_providers = providers
        self.secrets = secrets
        self.t_start = time.monotonic()
        self.runtime = runtime
        self.maker = ctx.sessionmaker
        self.principal = principal
        self.plan = plan
        self.reqs = reqs
        self.rec = rec
        self.request_id = request_id
        self.deadline = (time.monotonic() + plan.deadline_ms / 1000) if plan.deadline_ms else None
        self.remaining: list[PlannedCandidate] = list(plan.candidates)
        self.excluded: set[str] = set()
        self.history: list[tuple[PlannedCandidate, FallbackDecision]] = []
        self.dispatches = 0
        self.denials: list[tuple[PlannedCandidate, Denial]] = []
        self.failures: list[Failure] = []
        self.skips: list[tuple[PlannedCandidate, str]] = []
        self.deadline_hit = False
        self.ordinal = 0

    # ---------------------------------------------------------------- helpers

    def now(self) -> datetime:
        return self.ctx.clock.now()

    def remaining_s(self) -> float | None:
        return None if self.deadline is None else self.deadline - time.monotonic()

    def _pop_next(self) -> PlannedCandidate | None:
        while self.remaining:
            c = self.remaining.pop(0)
            if c.deployment.id not in self.excluded:
                return c
        return None

    def _exclude(self, c: PlannedCandidate) -> None:
        self.excluded.add(c.deployment.id)

    def _skip(self, c: PlannedCandidate, reason: str) -> None:
        self._exclude(c)
        self.skips.append((c, reason))
        self.rec.note(
            "skipped", {"deployment_id": c.deployment.id, "label": c.deployment.label(), "reason": reason}
        )

    def _max_output(self, c: PlannedCandidate) -> int:
        return admission.max_output_for(self.reqs.requested_max_output, c.deployment.model.max_output_tokens)

    async def next_attempt(self, *, base_request: ChatCompletionRequest | None) -> Attempt | None:
        """Admit the next viable candidate (or ``None`` when the plan is exhausted)."""
        while True:
            if self.dispatches >= self.plan.max_attempts:
                return None
            remaining = self.remaining_s()
            if remaining is not None and remaining <= 0:
                self.deadline_hit = True
                return None
            c = self._pop_next()
            if c is None:
                return None
            t_prep = time.monotonic()
            d = c.deployment
            provider_slug = d.provider_slug
            provider = self.bundle_providers.get(provider_slug)
            if provider is None:
                self._skip(c, "provider_unavailable")
                continue
            if not provider.configured:  # defence in depth: routing already rejects these
                self._skip(c, f"provider_not_configured: {provider.configure_hint()}")
                continue
            est_cost = c.estimated_max_cost_micro_usd
            if c.is_paid and est_cost is None:  # defensive: the engine never plans these
                self._skip(c, "price_unknown")
                continue
            probe_token: datetime | None = None
            if c.probe:
                probe_token = await health_store.claim_probe(
                    self.maker, d, self.now(), self.runtime.health_policy
                )
                if probe_token is None:
                    self._skip(c, "circuit_half_open_busy")
                    continue
            self.ordinal += 1
            areq = AdmissionRequest(
                request_id=self.request_id,
                attempt_no=self.ordinal,
                project_id=self.principal.project_id,
                key_id=self.principal.key_id,
                provider_slug=provider_slug,
                credential_id=d.credential.id,
                pool_id=d.credential.pool_id,
                model_id=d.model.id,
                may_use_reserve=self.principal.may_use_reserve,
                estimated_input_tokens=self.reqs.estimated_input_tokens,
                max_output_tokens=self._max_output(c),
                estimated_cost_micro_usd=est_cost,
                is_paid=c.is_paid,
                credential_max_concurrency=d.credential.max_concurrency,
                lease_seconds=remaining,
            )
            try:
                result = await admission.reserve(self.maker, areq, self.now())
            except admission.AdmissionUnavailable as exc:
                raise GatewayError(
                    ErrorCode.admission_unavailable,
                    "admission is unavailable (ledger database error); refusing to dispatch",
                    503,
                    retryable=True,
                    retry_after=1,
                ) from exc
            if isinstance(result, Denial):
                self.ordinal -= 1
                self._exclude(c)
                self.denials.append((c, result))
                self.rec.note(
                    "admission_denials",
                    {
                        "deployment_id": d.id,
                        "label": d.label(),
                        "reason": "limit_exhausted",
                        **result.as_dict(),
                    },
                )
                if probe_token is not None:
                    await health_store.release_probe_slot(self.maker, d, self.now(), claimed_at=probe_token)
                continue
            record = AttemptRecord(
                ordinal=self.ordinal,
                deployment_id=d.id,
                provider_slug=provider_slug,
                model_id=d.model.id,
                upstream_model=d.model.model_id,
                credential_id=d.credential.id,
                credential_name=d.credential.name,
                started_at=self.now(),
                ledger_entry_id=result.entry_id,
                ledger_state="reserved",
            )
            if result.uses_reserve:
                record.adjustments = ("uses_protected_reserve",)
            self.rec.attempts.append(record)
            # Egress re-check for owner-supplied URLs, then decrypt (only now, only in memory).
            try:
                check_dispatch_url(provider, resolve=self.runtime.resolve_dns)
            except EgressError as exc:
                await self._release(record, result.entry_id, f"egress refused: {exc.reason}")
                record.outcome = "egress_refused"
                self._skip(c, f"egress_refused:{exc.reason}")
                if probe_token is not None:
                    await health_store.release_probe_slot(self.maker, d, self.now(), claimed_at=probe_token)
                continue
            secret = await self._decrypt(d.credential.id)
            if secret is None:
                await self._release(record, result.entry_id, "secret unavailable")
                record.outcome = "secret_unavailable"
                self._skip(c, "secret_unavailable")
                if probe_token is not None:
                    await health_store.release_probe_slot(self.maker, d, self.now(), claimed_at=probe_token)
                continue
            self.rec.add_secret(secret)
            att = Attempt(c, provider, result, record, secret, probe_claimed_at=probe_token, t_prep=t_prep)
            if base_request is not None:
                att.areq = self._adapter_request(att, base_request)
            return att

    async def _decrypt(self, credential_id: str) -> str | None:
        """Decrypt the credential's secret (only now, only in memory). The ciphertext comes from the
        version-checked configuration (a rotation, disable or delete bumps the version), so no query."""
        if self.secrets is not None:
            material = self.secrets.get(credential_id)
            if material is None:  # deleted or disabled since the plan was built
                return None
            try:
                return decrypt_secret(
                    self.ctx.master_key,
                    EncryptedSecret(
                        material.ciphertext,
                        material.nonce,
                        material.wrapped_dek,
                        material.dek_nonce,
                        material.kek_id,
                    ),
                    credential_id=material.credential_id,
                    provider_slug=material.provider_slug,
                    version=material.secret_version,
                )
            except SecretDecryptError:
                log.error("secret decrypt failed", extra={"credential_id": credential_id})
                return None
        async with self.maker() as db:
            row = await db.get(Credential, credential_id)
            if row is None or not row.enabled:
                return None
            try:
                return creds.decrypt_credential_secret(self.ctx.master_key, row)
            except SecretDecryptError:
                log.error("secret decrypt failed", extra={"credential_id": credential_id})
                return None

    def _adapter_request(self, att: Attempt, req: ChatCompletionRequest) -> AdapterRequest:
        c = att.candidate
        d = c.deployment
        dispatch = req
        enforce = getattr(c, "enforce_max_output_tokens", None)
        if (c.is_paid or att.reservation.bounds_output) and req.effective_max_output() is None:
            # The reservation (and, for paid deployments, the cost ceiling) was computed with this bound:
            # send it so the reservation is an upper bound and a token or cost cap cannot be overshot by
            # one admitted request (final review F2). A request's own lower max_tokens is kept as is.
            bound = enforce if enforce is not None else self._max_output(c)
            dispatch = req.model_copy(update={"max_tokens": int(bound)})
        first_byte = (
            self.plan.stream_first_byte_timeout_ms / 1000 if self.plan.stream_first_byte_timeout_ms else None
        )
        return AdapterRequest(
            request=dispatch,
            upstream_model=d.model.model_id,
            secret=att.secret,
            base_url=att.provider.base_url,
            deadline=self.deadline,
            first_byte_timeout_s=first_byte,
            model_max_output_tokens=d.model.max_output_tokens,
            request_id=self.request_id,
            allow_local=att.provider.is_local,
            max_output_tokens=int(enforce) if enforce is not None else None,
        )

    # ---------------------------------------------------------------- ledger

    async def _release(self, record: AttemptRecord, entry_id: str, note: str) -> None:
        await admission.release(self.maker, entry_id, self.now(), note=note)
        record.ledger_state = "released"
        record.ended_at = self.now()

    async def dispatching(self, att: Attempt) -> bool:
        """Mark the reservation dispatched. Returns False (do not dispatch) if the lease was lost."""
        try:
            open_row = await admission.mark_dispatched(self.maker, att.reservation.entry_id, self.now())
        except admission.AdmissionUnavailable as exc:
            # Fail closed: never dispatch an attempt the ledger cannot track. The reservation stays
            # undispatched and the reconciler releases it when its lease expires.
            att.ledger_done = True
            raise GatewayError(
                ErrorCode.admission_unavailable,
                "admission is unavailable (ledger database error)",
                503,
                retryable=True,
                retry_after=1,
            ) from exc
        if not open_row:
            # The reconciler released this reservation (lease expired before dispatch, e.g. after a
            # wall-clock jump). Dispatching now would be untracked usage: skip the candidate instead.
            att.ledger_done = True
            att.record.outcome = "lease_lost"
            att.record.ledger_state = "released"
            att.record.ended_at = self.now()
            log.error(
                "reservation lease lost before dispatch; candidate skipped",
                extra={"event": "ledger_lease_lost", "request_id": self.request_id},
            )
            self._skip(att.candidate, "lease_lost")
            if att.probe_claimed_at is not None:
                await health_store.release_probe_slot(
                    self.maker, att.candidate.deployment, self.now(), claimed_at=att.probe_claimed_at
                )
            return False
        att.dispatched = True
        att.t0 = time.monotonic()
        if att.t_prep:
            att.record.overhead_ms = max(0, int((att.t0 - att.t_prep) * 1000))
        self.dispatches += 1
        return True

    def _cost(self, att: Attempt, usage: UsageReport) -> int:
        pricing = att.candidate.deployment.model.pricing
        if pricing is None:
            return 0
        return cost_micro_usd(pricing, usage.input_tokens, usage.output_tokens)

    def _prepare_settlement(
        self, att: Attempt, usage: UsageReport, note: str | None
    ) -> tuple[int, UsageReport, str | None, Literal["observed", "estimated"]]:
        """Plausibility-clamp the reported usage and compute the cost (pure; records adjustments)."""
        checked = admission.plausible_usage(
            usage.input_tokens,
            usage.output_tokens,
            reserved_input=self.reqs.estimated_input_tokens,
            reserved_output=self._max_output(att.candidate),
        )
        if checked.clamped:
            usage = UsageReport(
                checked.input_tokens,
                checked.output_tokens,
                checked.input_tokens + checked.output_tokens,
                UsageConfidence.ESTIMATED,
            )
            att.record.adjustments = (
                *att.record.adjustments,
                *(f"usage_clamped:{name}" for name in checked.clamped),
            )
            note = f"implausible_usage: clamped {', '.join(checked.clamped)}" + (f"; {note}" if note else "")
            log.warning(
                "implausible upstream usage clamped",
                extra={
                    "event": "implausible_usage",
                    "request_id": self.request_id,
                    "provider": att.candidate.deployment.provider_slug,
                    "credential_id": att.candidate.deployment.credential.id,
                },
            )
        cost = admission.bound_cost(self._cost(att, usage))
        confidence: Literal["observed", "estimated"] = (
            "observed" if usage.confidence.value == "observed" else "estimated"
        )
        att.ledger_done = True
        r = att.record
        # "settled" only once the settlement commits (final review F8); until then it is pending.
        r.ledger_state = PENDING_SETTLEMENT
        r.input_tokens = usage.input_tokens
        r.output_tokens = usage.output_tokens
        r.usage_confidence = usage.confidence.value
        return cost, usage, note, confidence

    async def _settle_db(
        self,
        att: Attempt,
        usage: UsageReport,
        cost: int,
        confidence: Literal["observed", "estimated"],
        note: str | None,
        session: AsyncSession | None,
    ) -> None:
        """Write the settlement (raises ``AdmissionUnavailable`` on a database error)."""
        res = att.reservation
        settled = await admission.settle(
            self.maker,
            res.entry_id,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_micro=cost,
            confidence=confidence,
            now=self.now(),
            note=note,
            session=session,
        )
        if not settled and await admission.usage_already_recorded(
            self.maker,
            res.entry_id,
            request_id=self.request_id,
            attempt_no=att.record.ordinal,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_micro=cost,
            session=session,
        ):
            # A retry of a settlement that already committed (its acknowledgement was lost): the usage is
            # in the ledger; another adjustment would count it twice (final review F8).
            log.warning(
                "settlement already committed; not recorded again",
                extra={"event": "ledger_settle_duplicate", "request_id": self.request_id},
            )
        elif not settled:
            # The row is no longer settleable (the reconciler released it after a lost lease): never drop
            # observed usage silently - record it as an adjustment row and say so.
            await admission.insert_adjustment(
                self.maker,
                request_id=self.request_id,
                attempt_no=att.record.ordinal,
                project_id=self.principal.project_id,
                key_id=self.principal.key_id,
                provider_slug=att.candidate.deployment.provider_slug,
                credential_id=att.candidate.deployment.credential.id,
                pool_id=att.candidate.deployment.credential.pool_id,
                model_id=att.candidate.deployment.model.id,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cost_micro=cost,
                confidence=confidence,
                now=self.now(),
                note=f"ledger_settle_lost: reservation {res.entry_id} was no longer open",
                session=session,
            )
            if "ledger_settle_lost" not in att.record.adjustments:
                att.record.adjustments = (*att.record.adjustments, "ledger_settle_lost")
            log.error(
                "settlement found no open reservation; usage recorded as an adjustment",
                extra={"event": "ledger_settle_lost", "request_id": self.request_id},
            )

    async def settle_usage(
        self,
        att: Attempt,
        usage: UsageReport,
        *,
        note: str | None = None,
        session: AsyncSession | None = None,
    ) -> tuple[int, UsageReport]:
        """Settle the attempt's ledger row now with (plausibility-clamped) usage. Returns (cost, usage)."""
        cost, usage, note, confidence = self._prepare_settlement(att, usage, note)
        try:
            await self._settle_db(att, usage, cost, confidence, note, session)
            if session is None:  # committed (inside a caller's transaction the caller decides)
                att.record.ledger_state = "settled"
        except admission.AdmissionUnavailable:
            # The row stays reserved (counted at its upper bound); the reconciler marks it uncertain.
            log.error(
                "settlement failed; reservation left for the reconciler",
                extra={"request_id": self.request_id},
            )
        return cost, usage

    async def finish_failed_ledger(self, att: Attempt, outcome: LedgerOutcome, note: str) -> None:
        try:
            await self._finish_failed_ledger(att, outcome, note)
        except admission.AdmissionUnavailable:
            log.error("ledger update failed; left for the reconciler", extra={"request_id": self.request_id})
        att.ledger_done = True

    async def _finish_failed_ledger(self, att: Attempt, outcome: LedgerOutcome, note: str) -> None:
        entry = att.reservation.entry_id
        now = self.now()
        if outcome is LedgerOutcome.RELEASED:
            await admission.release(self.maker, entry, now, note=note)
            att.record.ledger_state = "released"
        elif outcome is LedgerOutcome.UNCERTAIN:
            await admission.mark_uncertain(self.maker, entry, now, note=note)
            att.record.ledger_state = "uncertain"
        else:
            # The upstream received (and counted) the request; no tokens were produced.
            await admission.settle(
                self.maker,
                entry,
                input_tokens=0,
                output_tokens=0,
                cost_micro=0,
                confidence="observed",
                now=now,
                note=note,
            )
            att.record.ledger_state = "settled"

    # ---------------------------------------------------------------- outcomes

    async def on_success(self, att: Attempt, usage: UsageReport, latency_ms: float, rate_limit: Any) -> int:
        """Record a successful attempt. The settlement and the health update are queued on the trace and
        commit in the same write transaction as the trace rows (``write_trace``), before the response is
        returned; until then the reservation counts at its upper bound."""
        cost, usage, note, confidence = self._prepare_settlement(att, usage, None)
        dep = att.candidate.deployment
        now = self.now()
        policy = self.runtime.health_policy
        settle_usage_, settle_cost = usage, cost

        async def finish(db: AsyncSession) -> None:
            await self._settle_db(att, settle_usage_, settle_cost, confidence, note, db)
            await health_store.record_success(
                self.maker,
                dep,
                latency_ms=latency_ms,
                rate_limit=rate_limit,
                now=now,
                policy=policy,
                session=db,
            )

        r = att.record

        def committed() -> None:
            r.ledger_state = "settled"

        def rolled_back() -> None:
            r.ledger_state = PENDING_SETTLEMENT

        self.rec.pending.append(PendingWrite(finish, committed, rolled_back))
        r.outcome = "success"
        r.ended_at = self.now()
        r.latency_ms = int(latency_ms)
        rec = self.rec
        d = att.candidate.deployment
        rec.provider_slug, rec.model_id, rec.credential_id = d.provider_slug, d.model.id, d.credential.id
        rec.input_tokens, rec.output_tokens = usage.input_tokens, usage.output_tokens
        rec.cost_micro = cost
        rec.cost_confidence = usage.confidence.value
        return cost

    async def on_error(
        self,
        att: Attempt,
        err: UpstreamError,
        *,
        committed: bool,
        partial_usage: UsageReport | None = None,
    ) -> FallbackDecision:
        """Classify, persist health and ledger, compute the remaining candidates. Returns the decision."""
        d = att.candidate.deployment
        in_pool = d.credential.pool_id is not None
        decision = fallback_action(
            err.error_class,
            committed_stream=committed,
            retry_uncertain=self.plan.retry_uncertain,
            request_sent=err.request_sent if att.dispatched else False,
            in_pool=in_pool,
        )
        message = self.rec.scrub(err.safe_message) or err.error_class.value
        r = att.record
        r.outcome = "partial" if committed else "error"
        r.error_class = err.error_class.value
        r.http_status = err.http_status
        r.retry_after_s = err.retry_after_s
        r.committed_stream = committed
        r.message = message
        r.ended_at = self.now()
        if att.t0:
            r.latency_ms = int((time.monotonic() - att.t0) * 1000)
        unsupported = (
            err.error_class is ErrorClass.INVALID_REQUEST and err.request_sent is False and not committed
        )
        if unsupported:
            # Refused by the provider profile before dispatch (nothing was sent): skip this candidate.
            decision = FallbackDecision(True, decision.cooldown_scope, LedgerOutcome.RELEASED)
            r.outcome = "unsupported_by_profile"
        if committed and partial_usage is not None and not att.ledger_done:
            await self.settle_usage(att, partial_usage, note=f"partial: {err.error_class.value}")
        elif not att.ledger_done:
            await self.finish_failed_ledger(att, decision.ledger_outcome, err.error_class.value)
        if not unsupported:
            await health_store.record_failure(
                self.maker,
                d,
                err.error_class,
                retry_after_s=err.retry_after_s,
                rate_limit=err.rate_limit,
                committed_stream=committed,
                retry_uncertain=self.plan.retry_uncertain,
                request_sent=err.request_sent if att.dispatched else False,
                now=self.now(),
                policy=self.runtime.health_policy,
                held_probe=att.probe_claimed_at is not None,
            )
        elif att.probe_claimed_at is not None:
            await health_store.release_probe_slot(self.maker, d, self.now(), claimed_at=att.probe_claimed_at)
        self.failures.append(
            Failure(
                att.candidate, err.error_class.value, decision, err.retry_after_s, message, err.http_status
            )
        )
        self.history.append((att.candidate, decision))
        if decision.fallback:
            remaining = self.plan.remaining_after(att.candidate, decision, history=self.history[:-1])
            self.remaining = [c for c in remaining if c.deployment.id not in self.excluded]
        else:
            self.remaining = []
        return decision

    async def on_cancel(self, att: Attempt, *, usage: UsageReport | None) -> None:
        """Client went away: close the attempt conservatively."""
        r = att.record
        r.outcome = "cancelled"
        r.error_class = ErrorClass.CANCELLED.value
        r.ended_at = self.now()
        if att.t0 and r.latency_ms is None:
            # Dispatched: the time until the client went away was spent upstream, not in the gateway
            # (without it the trace's overhead_ms would be the whole request).
            r.latency_ms = int((time.monotonic() - att.t0) * 1000)
        if att.ledger_done:
            return
        if usage is not None:
            await self.settle_usage(att, usage, note="cancelled by client")
        elif att.dispatched:
            await admission.mark_uncertain(
                self.maker, att.reservation.entry_id, self.now(), note="cancelled by client"
            )
            r.ledger_state = "uncertain"
            att.ledger_done = True
        else:
            await admission.release(self.maker, att.reservation.entry_id, self.now(), note="cancelled")
            r.ledger_state = "released"
            att.ledger_done = True
        if att.probe_claimed_at is not None:
            await health_store.release_probe_slot(
                self.maker, att.candidate.deployment, self.now(), claimed_at=att.probe_claimed_at
            )

    # ---------------------------------------------------------------- final error

    def final_error(self) -> GatewayError:
        now = self.now()
        details: list[dict[str, Any]] = []
        for c, den in self.denials:
            details.append(
                {"candidate": c.deployment.label(), "outcome": "limit_exhausted", "limit": den.limit_name}
            )
        for f in self.failures:
            details.append(
                {
                    "candidate": f.candidate.deployment.label(),
                    "outcome": f.error_class,
                    "http_status": f.http_status,
                    "message": f.message,
                }
            )
        for c, reason in self.skips:
            details.append({"candidate": c.deployment.label(), "outcome": reason})
        last = self.failures[-1] if self.failures else None
        if last is not None and last.decision is not None and not last.decision.fallback:
            try:
                ec = ErrorClass(last.error_class)
            except ValueError:
                ec = ErrorClass.UPSTREAM_UNAVAILABLE
            if ec in _CLIENT_ERROR_CODES:
                code, status = _CLIENT_ERROR_CODES[ec]
                return GatewayError(
                    code, f"upstream rejected the request: {last.message}", status, details=details
                )
            if ec is ErrorClass.READ_TIMEOUT:
                return GatewayError(
                    ErrorCode.upstream_timeout,
                    "the upstream did not answer in time (not retried: it may have processed the request)",
                    504,
                    retryable=True,
                    details=details,
                )
        if self.deadline_hit and not self.denials and not self.failures:
            return GatewayError(
                "deadline_exceeded", "the request deadline expired", 504, retryable=True, details=details
            )
        if self.denials and not self.failures:
            resets = [den.all_reset_at for _, den in self.denials]
            known = [r for r in resets if r is not None]
            retry = _retry_after_from(min(known), now) if known else 1.0
            first = self.denials[0][1]
            return GatewayError(
                "quota_exhausted",
                f"every candidate was denied by a limit (e.g. '{first.limit_name}': "
                f"{first.used}/{first.cap} {first.metric}, reserve {first.reserve})",
                429,
                retryable=True,
                retry_after=retry,
                details=details,
            )
        if self.failures and all(f.error_class in ("rate_limited", "quota_exhausted") for f in self.failures):
            hints = [f.retry_after_s for f in self.failures if f.retry_after_s is not None]
            return GatewayError(
                ErrorCode.rate_limited,
                "every candidate is rate limited or out of quota upstream",
                429,
                retryable=True,
                retry_after=max(1.0, min(hints)) if hints else None,
                details=details,
            )
        if self.deadline_hit:
            return GatewayError(
                "deadline_exceeded", "the request deadline expired", 504, retryable=True, details=details
            )
        if not self.failures and not self.denials:
            return GatewayError(
                "all_candidates_failed",
                "no candidate could be dispatched",
                503,
                retryable=True,
                details=details,
            )
        return GatewayError(
            "all_candidates_failed",
            f"all {len(self.failures)} attempted candidate(s) failed"
            + (f"; last: {last.error_class}" if last else ""),
            502,
            retryable=True,
            details=details,
        )


# --------------------------------------------------------------------------------------------- service


def _response_headers(ex: Executor, att: Attempt | None, route_label: str) -> dict[str, str]:
    headers = {"x-keyladder-route": route_label, "x-keyladder-attempts": str(ex.dispatches)}
    version = route_version_header(ex.plan, ex.rec.route_version)
    if version is not None:
        headers["x-keyladder-route-version"] = version
    if att is not None:
        d = att.candidate.deployment
        headers["x-keyladder-provider"] = d.provider_slug
        headers["x-keyladder-model"] = d.model.model_id
        headers["x-keyladder-credential"] = d.credential.name
        adjustments = list(dict.fromkeys(att.record.adjustments))
        translation = ex.rec.decision.get("translation") or {}
        adjustments += [f"ignored:{x}" for x in translation.get("ignored", [])]
        adjustments += list(translation.get("adjustments", []))
        if adjustments:
            value = ", ".join(a.encode("ascii", "replace").decode() for a in adjustments)
            headers["x-keyladder-adjustments"] = value[:1000]
    return headers


def route_version_header(p: RoutePlan, version: int | None) -> str | None:
    """``x-keyladder-route-version``: the owner route's published version, ``builtin`` for a preset, and
    nothing for a concrete model pin (fresh-eyes review n4)."""
    if p.resolution != "alias":
        return None
    return str(version) if version is not None else "builtin"


def _route_label(p: RoutePlan) -> str:
    if p.route_name:
        return p.route_name
    return f"model:{p.requested_model}"


def _output_chars(chunk: ChatCompletionChunk) -> int:
    n = 0
    for ch in chunk.choices:
        n += len(ch.delta.content or "") + len(ch.delta.refusal or "")
        for tc in ch.delta.tool_calls or []:
            if tc.function is not None:
                n += len(tc.function.arguments or "") + len(tc.function.name or "")
    return n


def has_output(chunk: ChatCompletionChunk) -> bool:
    """Commit point: the first chunk that shows the client anything (content, tool calls, refusals,
    finish reasons, and reasoning deltas such as ``reasoning_content``). Same rule as the adapters."""
    return chunk_has_output(chunk)


def scrub_body(body: dict[str, Any], secret: str) -> dict[str, Any]:
    """Remove the provider secret (and its common encodings) from a successful response body (N10)."""
    scrubber = SecretScrubber([secret])
    if not scrubber.active:
        return body
    serialized = json.dumps(body, ensure_ascii=False)
    cleaned = scrubber.json_text(serialized)
    if cleaned == serialized:
        return body
    result: dict[str, Any] = json.loads(cleaned)
    return result


def deadline_error() -> UpstreamError:
    """The gateway's own deadline fired while waiting for the upstream (the request was sent)."""
    return UpstreamError(
        ErrorClass.READ_TIMEOUT,
        safe_message="request deadline expired while waiting for the upstream",
        request_sent=True,
    )


class RoutedGatewayError(GatewayError):
    """A GatewayError that also carries the ``x-keyladder-*`` routing headers."""

    def __init__(self, base: GatewayError, extra: dict[str, str]) -> None:
        super().__init__(
            base.code,
            base.message,
            base.http_status,
            retryable=base.retryable,
            retry_after=base.retry_after,
            param=base.param,
            details=base.details,
        )
        self.extra_headers = extra

    def headers(self) -> dict[str, str]:
        return {**self.extra_headers, **super().headers()}


def routed(err: GatewayError, extra: dict[str, str]) -> GatewayError:
    return RoutedGatewayError(err, extra)


#: an attempt's ledger_state while its settlement is queued or failed to commit (final review F8).
PENDING_SETTLEMENT = "pending_settlement"
#: time a client still gets to take the last events (an error or the tail) once the deadline has passed.
STREAM_SEND_GRACE_S = 2.0
#: how often a stream without a deadline renews its reservation's lease while it makes progress.
LEASE_RENEW_EVERY = admission.DEFAULT_LEASE / 3


class ClosingStreamingResponse(StreamingResponse):
    """A StreamingResponse that always closes its body iterator (deterministically, even when the client
    disconnects), so the stream's finalizer settles the ledger and closes the upstream connection.

    ``send_timeout`` bounds every write to the client (final review F6). A client that stops reading
    while keeping the connection open would otherwise block a write for as long as it likes, outliving the
    reservation's lease: the reconciler would then mark the attempt ``uncertain`` and free its concurrency
    slot while the upstream connection is still open. On a stalled write the response stops (the
    connection is closed without completing the body), ``on_stall`` runs, and the closed body iterator
    ends the attempt as ``cancelled``, closing the upstream."""

    def __init__(
        self,
        content: Any,
        *,
        send_timeout: Callable[[], float | None] | None = None,
        on_stall: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._send_timeout = send_timeout
        self._on_stall = on_stall

    async def _bounded_send(self, send: Any, message: dict[str, Any]) -> bool:
        timeout = self._send_timeout() if self._send_timeout is not None else None
        try:
            with anyio.fail_after(timeout):
                await send(message)
        except TimeoutError:
            if self._on_stall is not None:
                self._on_stall()
            return False
        return True

    async def stream_response(self, send: Any) -> None:
        if self._send_timeout is None:
            await super().stream_response(send)
            return
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        async for chunk in self.body_iterator:
            data = chunk if isinstance(chunk, bytes | memoryview) else chunk.encode(self.charset)
            if not await self._bounded_send(
                send, {"type": "http.response.body", "body": data, "more_body": True}
            ):
                return
        await self._bounded_send(send, {"type": "http.response.body", "body": b"", "more_body": False})

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            closer = getattr(self.body_iterator, "aclose", None)
            if closer is not None:
                with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                    await closer()


class InferenceService:
    def __init__(self, ctx: AppContext, runtime: GatewayRuntime) -> None:
        self.ctx = ctx
        self.runtime = runtime
        #: trace retention from the request's (version-checked) settings; ``None`` = read on demand.
        self._retention: int | None = None

    def _new_trace(self, request: Request, endpoint: Endpoint) -> TraceRecorder:
        rid = getattr(request.state, "request_id", None) or "req_unknown"
        return TraceRecorder(
            request_id=rid,
            endpoint=ENDPOINT_PATHS[endpoint],
            created_at=self.ctx.clock.now(),
            client_request_id=getattr(request.state, "client_request_id", None),
        )

    async def _retention_days(self) -> int:
        if self._retention is not None:
            return self._retention
        try:
            async with self.ctx.sessionmaker() as db:
                return int(await app_settings.get_setting(db, "trace_retention_days"))
        except Exception:  # pragma: no cover - fall back to the default
            return 14

    async def _write_trace(self, rec: TraceRecorder) -> None:
        await write_trace(
            self.ctx.sessionmaker, rec, now=self.ctx.clock.now(), retention_days=await self._retention_days()
        )

    async def _reject(self, rec: TraceRecorder, exc: GatewayError, *, status: str = "rejected") -> None:
        rec.finish(
            status=status,
            http_status=exc.http_status,
            error_code=exc.code,
            error_message=exc.message,
            now=self.ctx.clock.now(),
        )
        await self._write_trace(rec)

    # ---------------------------------------------------------------- entry points

    @contextlib.asynccontextmanager
    async def _settlement_guard(self, rec: TraceRecorder) -> AsyncIterator[None]:
        """Shared by every entry point (``/v1`` and the playground, final review F7): whatever escapes,
        never leave a queued settlement (and its health update) unwritten. The trace write carries it."""
        try:
            yield
        finally:
            if rec.pending and not rec.written:
                rec.finish(
                    status="error", http_status=500, error_code="internal_error", now=self.ctx.clock.now()
                )
                await self._write_trace(rec)

    async def handle(self, request: Request, endpoint: Endpoint) -> Response:
        rec = self._new_trace(request, endpoint)
        async with self._settlement_guard(rec):
            try:
                return await self._handle(request, endpoint, rec)
            except GatewayError as exc:
                if exc.http_status != 401 and not rec.written:  # unauthenticated noise is not traced
                    await self._reject(rec, exc, status="error" if rec.attempts else "rejected")
                raise

    async def _handle(self, request: Request, endpoint: Endpoint, rec: TraceRecorder) -> Response:
        now = self.ctx.clock.now()
        async with self.ctx.sessionmaker() as db:
            # One read transaction on one connection: key + project, config version, live health.
            principal = await authenticate(
                db, request, now, allow_x_api_key=endpoint == "messages", keep_open=True
            )
            bundle = await self.runtime.snapshots.get(db, now, master=self.ctx.master_key)
            await db.rollback()
        if principal.allowed_endpoints is not None:
            rec.project_id, rec.key_id = principal.project_id, principal.key_id
            check_endpoint(principal, endpoint)
        # The caller's virtual key is scrubbed from anything stored for this request (error text, content).
        token = extract_token(request, allow_x_api_key=endpoint == "messages")
        if token:
            rec.add_secret(token)
        raw = await request.body()
        try:
            body = json.loads(raw) if raw else None
        except (ValueError, UnicodeDecodeError):
            rec.project_id, rec.key_id = principal.project_id, principal.key_id
            raise GatewayError(ErrorCode.invalid_request, "request body is not valid JSON", 400) from None
        return await self._run(principal, body, endpoint, rec, request.headers, bundle=bundle)

    async def handle_principal(
        self,
        principal: KeyPrincipal,
        body: Any,
        endpoint: Endpoint,
        rec: TraceRecorder,
        headers: Mapping[str, str],
    ) -> Response:
        """Run an already-authenticated request (the dashboard playground uses a project principal).

        Exactly the pipeline of ``/v1``: kill switch, parsing, permissions, plan, admission, limits."""
        async with self._settlement_guard(rec):
            try:
                return await self._run(principal, body, endpoint, rec, headers)
            except GatewayError as exc:
                if not rec.written:
                    await self._reject(rec, exc, status="error" if rec.attempts else "rejected")
                raise

    async def _run(
        self,
        principal: KeyPrincipal,
        body: Any,
        endpoint: Endpoint,
        rec: TraceRecorder,
        headers: Mapping[str, str],
        bundle: SnapshotBundle | None = None,
    ) -> Response:
        now = self.ctx.clock.now()
        rec.project_id, rec.key_id = principal.project_id, principal.key_id
        rec.key_last_used_at = principal.last_used_at
        if bundle is None:
            async with self.ctx.sessionmaker() as db:
                # one query validates the cached configuration (kill and paid switches included), plus
                # one for live deployment health
                bundle = await self.runtime.snapshots.get(db, now, master=self.ctx.master_key)
        self._retention = int(bundle.settings.get("trace_retention_days", 14))
        check_endpoint(principal, endpoint)
        if bool(bundle.settings.get("kill_switch")):
            raise GatewayError(ErrorCode.kill_switch_active, "the gateway kill switch is engaged", 503)
        if endpoint != "embeddings" and bool(bundle.settings.get("content_capture")):
            rec.capture = self._content_capture(bundle)
            rec.capture.set_request(body)
        if isinstance(body, dict) and isinstance(body.get("model"), str):
            rec.requested_model = body["model"][:256]
        if endpoint == "embeddings":
            return await self._embeddings(headers, body, principal, rec, bundle)
        anthropic_model: str | None = None
        try:
            if endpoint == "messages":
                areq_ = parse_messages_request(body)
                req, report = anthropic_to_internal(areq_)
                anthropic_model = areq_.model
                if report.ignored or report.adjustments:
                    rec.decision["translation"] = {
                        "ignored": list(report.ignored),
                        "adjustments": list(report.adjustments),
                    }
            else:
                req = parse_chat_request(body)
        except ProtocolError as exc:
            raise protocol_to_gateway(exc) from None
        rec.requested_model = anthropic_model or req.model
        rec.stream = req.is_stream
        reqs = derive_requirements(req)
        rec.requirements = requirements_to_dict(reqs)
        overrides = build_overrides(req.keyladder, headers)
        rec.decision["overrides"] = overrides_dict(overrides)
        if bundle.notes:
            rec.decision["snapshot_notes"] = list(bundle.notes)
        prepared = prepare_routing(
            principal=principal,
            requested_model=req.model,
            reqs=reqs,
            overrides=overrides,
            bundle=bundle,
            now=now,
            request_id=rec.request_id,
            health_policy=self.runtime.health_policy,
        )
        p = prepared.plan
        rec.set_plan(p)
        rec.route_version = prepared.route_version
        if p.error is not None:
            raise plan_error(p, now)
        await self._bump_round_robin(p, bundle)
        ex = Executor(
            ctx=self.ctx,
            runtime=self.runtime,
            principal=principal,
            plan=p,
            reqs=reqs,
            rec=rec,
            request_id=rec.request_id,
            providers=dict(bundle.providers),
            secrets=bundle.config.secrets if bundle.config is not None else None,
        )
        if req.is_stream:
            return await self._stream(ex, req, endpoint, rec)
        return await self._non_stream(ex, req, endpoint, rec)

    def _content_capture(self, bundle: SnapshotBundle) -> ContentCapture:
        """Opt-in capture: scrubs every stored credential secret (decrypted in memory only) besides the
        secrets the trace collects (the caller's virtual key, the credentials used)."""
        hours = int(bundle.settings.get("content_capture_retention_hours", DEFAULT_RETENTION_HOURS))
        known: list[str] = []
        materials = bundle.config.secrets if bundle.config is not None else {}
        for m in materials.values():
            try:
                known.append(
                    decrypt_secret(
                        self.ctx.master_key,
                        EncryptedSecret(m.ciphertext, m.nonce, m.wrapped_dek, m.dek_nonce, m.kek_id),
                        credential_id=m.credential_id,
                        provider_slug=m.provider_slug,
                        version=m.secret_version,
                    )
                )
            except SecretDecryptError:
                continue
        return ContentCapture(secrets=known, ttl=timedelta(hours=hours))

    async def _bump_round_robin(self, p: RoutePlan, bundle: SnapshotBundle) -> None:
        if p.strategy != "round_robin" or p.route_name is None:
            return
        info = bundle.routes.get(p.route_name)
        if info is None:
            return
        from keyladder.db.models import RouteCounter

        async with self.ctx.sessionmaker() as db, write_tx(db):
            row = await db.get(RouteCounter, info.route_id)
            if row is None:
                db.add(RouteCounter(route_id=info.route_id, counter=1))
            else:
                row.counter = int(row.counter) + 1

    # ---------------------------------------------------------------- non-streaming

    async def _non_stream(
        self, ex: Executor, req: ChatCompletionRequest, endpoint: Endpoint, rec: TraceRecorder
    ) -> Response:
        while True:
            att = await ex.next_attempt(base_request=req)
            if att is None:
                break
            assert att.areq is not None
            adapter = self.runtime.adapter(att.provider)
            try:
                if not await ex.dispatching(att):
                    continue
                try:
                    async with asyncio.timeout(ex.remaining_s()):
                        result = await adapter.chat(att.areq)
                except UpstreamError:
                    raise
                except TimeoutError:
                    ex.deadline_hit = True
                    raise deadline_error() from None
                except Exception as exc:  # hostile/broken upstream: never escape unclassified
                    log.warning("adapter raised %s", type(exc).__name__)
                    raise UpstreamError(
                        ErrorClass.MALFORMED_RESPONSE,
                        safe_message=f"adapter error: {type(exc).__name__}",
                        request_sent=True,
                    ) from None
            except UpstreamError as err:
                await ex.on_error(att, err, committed=False)
                continue
            await ex.on_success(att, result.usage, result.latency_ms, result.rate_limit)
            att.record.adjustments = (*att.record.adjustments, *result.adjustments)
            completion = result.response
            if not completion.model:
                completion = completion.model_copy(update={"model": att.candidate.deployment.model.model_id})
            if rec.capture is not None:
                rec.capture.add_completion(completion)
            headers = _response_headers(ex, att, _route_label(ex.plan))
            if endpoint == "messages":
                try:
                    body = internal_response_to_anthropic(completion, model=completion.model).model_dump(
                        mode="json", exclude_none=True
                    )
                except (TranslationError, ProtocolError) as exc:
                    error = GatewayError(
                        "translation_failed",
                        f"the upstream response could not be translated: {getattr(exc, 'message', '')}"[:300],
                        502,
                    )
                    await self._reject(rec, error, status="error")
                    raise error from None
            else:
                body = dump_completion(completion)
            body = scrub_body(body, att.secret)
            rec.finish(status="success", http_status=200, now=self.ctx.clock.now())
            await self._write_trace(rec)  # also commits the queued settlement + health update
            headers = _response_headers(ex, att, _route_label(ex.plan))  # includes settlement adjustments
            return JSONResponse(body, headers=headers)
        error = routed(ex.final_error(), _response_headers(ex, None, _route_label(ex.plan)))
        await self._reject(rec, error, status="error" if rec.attempts else "rejected")
        raise error

    # ---------------------------------------------------------------- streaming

    async def _stream(
        self, ex: Executor, req: ChatCompletionRequest, endpoint: Endpoint, rec: TraceRecorder
    ) -> Response:
        while True:
            att = await ex.next_attempt(base_request=req)
            if att is None:
                break
            assert att.areq is not None
            adapter = self.runtime.adapter(att.provider)
            stream = None
            buffered: list[ChatCompletionChunk] = []
            ended = False
            try:
                if not await ex.dispatching(att):
                    continue
                stream = adapter.chat_stream(att.areq)
                try:
                    async with asyncio.timeout(ex.remaining_s()):
                        await stream.__aenter__()
                        iterator = stream.__aiter__()
                        while True:
                            try:
                                chunk = await iterator.__anext__()
                            except StopAsyncIteration:
                                ended = True
                                break
                            buffered.append(chunk)
                            if has_output(chunk):
                                break
                except TimeoutError:
                    ex.deadline_hit = True
                    raise deadline_error() from None
            except UpstreamError as err:
                if stream is not None:
                    await stream.aclose()
                await ex.on_error(att, err, committed=False)
                continue
            except Exception as exc:
                if stream is not None:
                    await stream.aclose()
                log.warning("adapter stream raised %s", type(exc).__name__)
                await ex.on_error(
                    att,
                    UpstreamError(
                        ErrorClass.MALFORMED_RESPONSE,
                        safe_message=f"adapter error: {type(exc).__name__}",
                        request_sent=True,
                    ),
                    committed=False,
                )
                continue
            att.record.adjustments = (*att.record.adjustments, *getattr(stream, "adjustments", ()))
            headers = _response_headers(ex, att, _route_label(ex.plan))
            rec.first_byte_ms = max(0, int((time.monotonic() - ex.t_start) * 1000))
            body = self._stream_body(ex, att, stream, iterator, buffered, ended, endpoint, req)
            return ClosingStreamingResponse(
                body,
                media_type="text/event-stream",
                headers=headers,
                send_timeout=self._send_timeout(ex),
                on_stall=self._on_stall(ex, att),
            )
        error = routed(ex.final_error(), _response_headers(ex, None, _route_label(ex.plan)))
        await self._reject(rec, error, status="error" if rec.attempts else "rejected")
        raise error

    def _send_timeout(self, ex: Executor) -> Callable[[], float]:
        stall = float(self.runtime.client_stall_timeout_s)

        def timeout() -> float:
            remaining = ex.remaining_s()
            if remaining is None:
                return stall
            return max(remaining, STREAM_SEND_GRACE_S)

        return timeout

    def _on_stall(self, ex: Executor, att: Attempt) -> Callable[[], None]:
        def stalled() -> None:
            att.record.adjustments = (*att.record.adjustments, "client_write_stalled")
            log.warning(
                "client stopped reading the stream; closing it and the upstream attempt",
                extra={"event": "stream_client_stalled", "request_id": ex.request_id},
            )

        return stalled

    def _stream_body(
        self,
        ex: Executor,
        att: Attempt,
        stream: Any,
        iterator: Any,
        buffered: list[ChatCompletionChunk],
        ended: bool,
        endpoint: Endpoint,
        req: ChatCompletionRequest,
    ) -> AsyncIterator[bytes]:
        rec = ex.rec
        state: dict[str, Any] = {"chars": 0, "outcome": None, "error": None, "summary": None}
        d = att.candidate.deployment
        translator: OpenAIToAnthropicStream | None = None
        if endpoint == "messages":
            translator = OpenAIToAnthropicStream(
                model=d.model.model_id, input_tokens=ex.reqs.estimated_input_tokens, tool_mode="buffered"
            )
        rid = rec.request_id
        scrubber = SecretScrubber([att.secret])
        last: dict[str, ChatCompletionChunk] = {}

        def encode(chunk: ChatCompletionChunk) -> bytes:
            state["chars"] += _output_chars(chunk)
            last["chunk"] = chunk
            if rec.capture is not None:
                rec.capture.add_chunk(chunk)
            chunk = scrubber.chunk(chunk)
            return encode_scrubbed(chunk)

        def flush_bytes() -> bytes:
            held = scrubber.flush(last.get("chunk"))
            return encode_scrubbed(held) if held is not None else b""

        def encode_scrubbed(chunk: ChatCompletionChunk) -> bytes:
            if translator is not None:
                if chunk.model and translator.model != chunk.model and not translator.started:
                    translator.model = chunk.model
                return b"".join(event_to_sse(ev) for ev in translator.feed(chunk))
            return encode_json(dump_chunk(chunk))

        def error_bytes(code: str, message: str) -> bytes:
            if translator is not None:
                return event_to_sse(error_event("api_error", message))
            return encode_json(
                {"error": {"message": message, "type": "api_error", "code": code, "request_id": rid}}
            )

        def partial_usage() -> UsageReport:
            from keyladder.providers.base import estimate_usage

            return estimate_usage(ex.reqs.estimated_input_tokens, int(state["chars"]))

        async def finalize(outcome: str, err: UpstreamError | None) -> None:
            now = ex.now()
            with contextlib.suppress(Exception):
                await stream.aclose()
            if outcome == "success":
                summary = state["summary"] or getattr(stream, "summary", None)
                if summary is not None:
                    await ex.on_success(att, summary.usage, summary.latency_ms, summary.rate_limit)
                    att.record.adjustments = tuple(
                        dict.fromkeys((*att.record.adjustments, *summary.adjustments))
                    )
                else:
                    await ex.on_success(att, partial_usage(), (time.monotonic() - att.t0) * 1000, None)
                att.record.committed_stream = True
                rec.finish(status="success", http_status=200, now=now)
            elif outcome == "partial":
                assert err is not None
                await ex.on_error(att, err, committed=True, partial_usage=partial_usage())
                d_ = att.candidate.deployment
                rec.provider_slug, rec.model_id, rec.credential_id = (
                    d_.provider_slug,
                    d_.model.id,
                    d_.credential.id,
                )
                usage = partial_usage()
                rec.input_tokens, rec.output_tokens, rec.cost_confidence = (
                    usage.input_tokens,
                    usage.output_tokens,
                    "estimated",
                )
                rec.cost_micro = ex._cost(att, usage)
                rec.finish(
                    status="partial",
                    http_status=200,
                    error_code=err.error_class.value,
                    error_message=err.safe_message,
                    now=now,
                )
            else:  # cancelled
                await ex.on_cancel(att, usage=None)
                await health_store.record_failure(
                    ex.maker,
                    att.candidate.deployment,
                    ErrorClass.CANCELLED,
                    retry_after_s=None,
                    rate_limit=None,
                    committed_stream=True,
                    retry_uncertain=False,
                    request_sent=True,
                    now=now,
                    policy=self.runtime.health_policy,
                    held_probe=False,  # on_cancel already released this attempt's own probe claim
                )
                d_ = att.candidate.deployment
                rec.provider_slug, rec.model_id, rec.credential_id = (
                    d_.provider_slug,
                    d_.model.id,
                    d_.credential.id,
                )
                rec.finish(status="cancelled", http_status=200, error_code="cancelled", now=now)
            await self._write_trace(rec)

        async def renew_lease(a: Attempt) -> None:
            try:
                await admission.renew_lease(ex.maker, a.reservation.entry_id, ex.now())
            except admission.AdmissionUnavailable:
                log.warning(
                    "lease renewal failed", extra={"event": "ledger_lease_renew_failed", "request_id": rid}
                )

        async def run_finalize(outcome: str, err: UpstreamError | None) -> None:
            task = self.runtime.spawn(finalize(outcome, err))
            try:
                with anyio.CancelScope(shield=True):
                    await task
            except BaseException:  # noqa: S110 - the task keeps running on its own if we are cancelled
                pass

        async def gen() -> AsyncIterator[bytes]:
            outcome = "cancelled"
            err: UpstreamError | None = None
            try:
                for chunk in buffered:
                    data = encode(chunk)
                    if data:
                        yield data
                if not ended:
                    renew_at = ex.now() + LEASE_RENEW_EVERY
                    while True:
                        try:
                            async with asyncio.timeout(ex.remaining_s()):
                                chunk = await iterator.__anext__()
                        except StopAsyncIteration:
                            break
                        except TimeoutError:
                            raise UpstreamError(
                                ErrorClass.STREAM_INTERRUPTED,
                                safe_message="request deadline expired mid-stream",
                                request_sent=True,
                            ) from None
                        if ex.deadline is None and ex.now() >= renew_at:
                            # Still making progress: keep the lease ahead of the reconciler (F6). With a
                            # deadline the lease already outlives it (deadline + LEASE_MARGIN).
                            renew_at = ex.now() + LEASE_RENEW_EVERY
                            await renew_lease(att)
                        data = encode(chunk)
                        if data:
                            yield data
                held = flush_bytes()
                if held:
                    yield held
                state["summary"] = getattr(stream, "summary", None)
                if translator is not None:
                    summary = state["summary"]
                    usage_obj = None
                    if summary is not None:
                        from keyladder.protocol.openai_chat import Usage

                        u = summary.usage
                        usage_obj = Usage(
                            prompt_tokens=u.input_tokens,
                            completion_tokens=u.output_tokens,
                            total_tokens=u.total_tokens,
                        )
                    tail = b"".join(event_to_sse(ev) for ev in translator.finish(usage=usage_obj))
                    if tail:
                        yield tail
                else:
                    yield DONE_BYTES
                outcome = "success"
            except UpstreamError as exc:
                err = exc
                outcome = "partial"
                with contextlib.suppress(Exception):
                    held = flush_bytes()
                    if held:
                        yield held
                yield error_bytes(exc.error_class.value, exc.safe_message or exc.error_class.value)
            except TranslationError as exc:
                err = UpstreamError(
                    ErrorClass.STREAM_INTERRUPTED,
                    safe_message=f"translation failed: {getattr(exc, 'message', str(exc))}"[:200],
                    request_sent=True,
                )
                outcome = "partial"
                yield error_bytes("translation_failed", "the upstream stream could not be translated")
            except Exception as exc:
                if isinstance(exc, GeneratorExit):  # pragma: no cover - not an Exception subclass
                    raise
                err = UpstreamError(
                    ErrorClass.STREAM_INTERRUPTED,
                    safe_message=f"stream error: {type(exc).__name__}",
                    request_sent=True,
                )
                outcome = "partial"
                yield error_bytes("stream_interrupted", "the upstream stream failed")
            finally:
                await run_finalize(outcome, err)

        return gen()

    # ---------------------------------------------------------------- embeddings

    async def _embeddings(
        self,
        headers: Mapping[str, str],
        body: Any,
        principal: KeyPrincipal,
        rec: TraceRecorder,
        bundle: SnapshotBundle,
    ) -> Response:
        from pydantic import ValidationError

        from keyladder.protocol.openai_chat import validation_error_to_protocol

        if not isinstance(body, dict):
            raise GatewayError(ErrorCode.invalid_request, "request body must be a JSON object", 400)
        options = body.pop("keyladder", None)
        try:
            ereq = EmbeddingsRequest.model_validate({k: v for k, v in body.items() if v is not None})
        except ValidationError as exc:
            raise protocol_to_gateway(validation_error_to_protocol(exc)) from None
        text = ereq.input if isinstance(ereq.input, str) else json.dumps(ereq.input)
        est = max(1, math.ceil(len(text.encode("utf-8")) / 3))
        reqs = embeddings_requirements(est)
        rec.requirements = requirements_to_dict(reqs)
        from keyladder.protocol.openai_chat import KeyladderOptions

        opts = None
        if isinstance(options, dict):
            try:
                opts = KeyladderOptions.model_validate(options)
            except ValidationError as exc:
                raise protocol_to_gateway(validation_error_to_protocol(exc, prefix="keyladder.")) from None
        overrides = build_overrides(opts, headers)
        now = self.ctx.clock.now()
        prepared = prepare_routing(
            principal=principal,
            requested_model=ereq.model,
            reqs=reqs,
            overrides=overrides,
            bundle=bundle,
            now=now,
            request_id=rec.request_id,
            health_policy=self.runtime.health_policy,
        )
        p = prepared.plan
        rec.set_plan(p)
        rec.route_version = prepared.route_version
        if p.error is not None:
            raise plan_error(p, now)
        ex = Executor(
            ctx=self.ctx,
            runtime=self.runtime,
            principal=principal,
            plan=p,
            reqs=reqs,
            rec=rec,
            request_id=rec.request_id,
            providers=dict(bundle.providers),
            secrets=bundle.config.secrets if bundle.config is not None else None,
        )
        while True:
            att = await ex.next_attempt(base_request=None)
            if att is None:
                break
            adapter = self.runtime.adapter(att.provider)
            if not isinstance(adapter, EmbeddingsCapable):
                await admission.release(ex.maker, att.reservation.entry_id, ex.now(), note="no embeddings")
                att.ledger_done = True
                att.record.outcome = "unsupported_by_adapter"
                ex._skip(att.candidate, "adapter_without_embeddings")
                continue
            ar = EmbeddingsAdapterRequest(
                request=ereq,
                upstream_model=att.candidate.deployment.model.model_id,
                secret=att.secret,
                base_url=att.provider.base_url,
                deadline=ex.deadline,
            )
            try:
                if not await ex.dispatching(att):
                    continue
                try:
                    async with asyncio.timeout(ex.remaining_s()):
                        result = await adapter.embeddings(ar)
                except UpstreamError:
                    raise
                except TimeoutError:
                    ex.deadline_hit = True
                    raise deadline_error() from None
                except Exception as exc:
                    raise UpstreamError(
                        ErrorClass.MALFORMED_RESPONSE,
                        safe_message=f"adapter error: {type(exc).__name__}",
                        request_sent=True,
                    ) from None
            except UpstreamError as err:
                await ex.on_error(att, err, committed=False)
                continue
            await ex.on_success(att, result.usage, result.latency_ms, result.rate_limit)
            out = result.response.model_dump(mode="json", exclude_none=True)
            if not out.get("model"):
                out["model"] = att.candidate.deployment.model.model_id
            out = scrub_body(out, att.secret)
            rec.finish(status="success", http_status=200, now=self.ctx.clock.now())
            await self._write_trace(rec)
            return JSONResponse(out, headers=_response_headers(ex, att, _route_label(p)))
        error = routed(ex.final_error(), _response_headers(ex, None, _route_label(ex.plan)))
        await self._reject(rec, error, status="error" if rec.attempts else "rejected")
        raise error


def service_for(request: Request) -> InferenceService:
    from keyladder.api.deps import get_ctx

    ctx = get_ctx(request)
    runtime = getattr(request.app.state, "gateway", None)
    if not isinstance(runtime, GatewayRuntime):
        raise GatewayError(ErrorCode.service_unavailable, "data plane is starting", 503, retryable=True)
    return InferenceService(ctx, runtime)


Factory = Callable[[Request], InferenceService]
