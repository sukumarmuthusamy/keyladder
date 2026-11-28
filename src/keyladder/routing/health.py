"""Pure circuit-breaker / cooldown state machine over ``HealthSnap``.

States: ``closed`` -> (``failure_threshold`` consecutive circuit-class failures) -> ``open`` for
``open_base_s * 2**trip_count`` seconds (capped at ``open_max_s``) -> ``half_open`` once ``opened_until``
passes. In half-open, exactly one probe request may be in flight (``on_probe_start`` sets
``half_open_in_flight``; the engine refuses further candidates on that deployment with
``circuit_half_open_busy``). A probe success closes the circuit and resets the backoff; a probe failure
re-opens it with a doubled window.

Error classes that do not indicate deployment ill-health (rate limits, quota, client errors) never move
the circuit; they produce cooldowns or quarantines instead (see ``on_failure``). Retry-After is honoured
up to ``retry_after_cap_s``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from keyladder.providers.base import CooldownScope, ErrorClass, FallbackDecision, fallback_action
from keyladder.routing.snapshot import CircuitState, HealthSnap


@dataclass(frozen=True, slots=True)
class HealthPolicy:
    failure_threshold: int = 3
    open_base_s: float = 30.0
    open_max_s: float = 600.0
    ewma_alpha: float = 0.3
    retry_after_cap_s: float = 3600.0
    rate_limit_default_s: float = 30.0
    #: cooldown for quota exhaustion when the provider gives no reset hint.
    quota_default_s: float = 3600.0
    #: quota reset hints may legitimately be long (daily quotas); separate cap.
    quota_cap_s: float = 86400.0 * 2
    #: a half-open probe claimed longer ago than this is considered abandoned (the slot is released).
    probe_lease_s: float = 300.0


DEFAULT_POLICY = HealthPolicy()


@dataclass(frozen=True, slots=True)
class HealthUpdate:
    """Result of ``on_failure``.

    ``health``: new deployment health. ``cooldown_scope``/``cooldown_until``: cooldown the integration
    layer must persist (deployment cooldowns are already reflected in ``health``; credential/pool ones are
    for the credential or pool row). ``quarantine_credential``: mark the credential unusable until
    re-validated. ``decision``: the section-6 policy decision for the attempt.
    """

    health: HealthSnap
    decision: FallbackDecision
    cooldown_scope: CooldownScope
    cooldown_until: datetime | None
    quarantine_credential: bool = False
    disable_deployment: bool = False


def effective_circuit(h: HealthSnap, now: datetime) -> CircuitState:
    if h.circuit is CircuitState.OPEN:
        if h.opened_until is not None and h.opened_until <= now:
            return CircuitState.HALF_OPEN
        return CircuitState.OPEN
    return h.circuit


def probe_busy(h: HealthSnap, now: datetime, policy: HealthPolicy = DEFAULT_POLICY) -> bool:
    """True while a live (non-expired) half-open probe holds the slot.

    A claim without ``probe_started_at`` (legacy snapshot) is treated as busy until the integration
    layer records a timestamp; claims made through ``on_probe_start``/``try_claim_probe`` always carry one.
    """
    if not h.half_open_in_flight:
        return False
    if h.probe_started_at is None:
        return True
    return (now - h.probe_started_at).total_seconds() < policy.probe_lease_s


def try_claim_probe(
    h: HealthSnap, now: datetime, policy: HealthPolicy = DEFAULT_POLICY
) -> tuple[HealthSnap, bool]:
    """Compare-and-set claim of the half-open probe slot. Returns ``(new_health, claimed)``.

    ``claimed`` is False when the circuit is not half-open or a live probe already holds the slot; the
    caller must then not dispatch a probe (persist ``new_health`` only if ``claimed``).
    """
    if effective_circuit(h, now) is not CircuitState.HALF_OPEN or probe_busy(h, now, policy):
        return h, False
    return replace(h, circuit=CircuitState.HALF_OPEN, half_open_in_flight=True, probe_started_at=now), True


def on_probe_start(h: HealthSnap, now: datetime, policy: HealthPolicy = DEFAULT_POLICY) -> HealthSnap:
    """Claim the single half-open probe slot (no-op unless it can be claimed). See ``try_claim_probe``."""
    return try_claim_probe(h, now, policy)[0]


def release_probe(h: HealthSnap) -> HealthSnap:
    """Release a probe slot without a health verdict (the circuit stays half-open for the next request)."""
    return replace(h, half_open_in_flight=False, probe_started_at=None)


def on_success(
    h: HealthSnap, *, latency_ms: float | None, now: datetime, policy: HealthPolicy = DEFAULT_POLICY
) -> HealthSnap:
    ewma = h.ewma_latency_ms
    if latency_ms is not None and latency_ms >= 0:
        ewma = latency_ms if ewma is None else policy.ewma_alpha * latency_ms + (1 - policy.ewma_alpha) * ewma
    return replace(
        h,
        circuit=CircuitState.CLOSED,
        opened_until=None,
        consecutive_failures=0,
        trip_count=0,
        half_open_in_flight=False,
        probe_started_at=None,
        success_count=h.success_count + 1,
        ewma_latency_ms=ewma,
        last_error_class=None,
    )


def _open(h: HealthSnap, now: datetime, policy: HealthPolicy) -> HealthSnap:
    window = min(policy.open_base_s * (2**h.trip_count), policy.open_max_s)
    return replace(
        h,
        circuit=CircuitState.OPEN,
        opened_until=now + timedelta(seconds=window),
        trip_count=h.trip_count + 1,
        half_open_in_flight=False,
        probe_started_at=None,
    )


def on_failure(
    h: HealthSnap,
    error_class: ErrorClass,
    *,
    retry_after_s: float | None,
    now: datetime,
    policy: HealthPolicy = DEFAULT_POLICY,
    committed_stream: bool = False,
    retry_uncertain: bool = False,
    in_pool: bool = False,
    request_sent: bool | None = None,
    held_probe: bool | None = None,
) -> HealthUpdate:
    """Apply a failed attempt to deployment health (see module docstring).

    ``held_probe``: whether *this* attempt held the half-open probe slot. ``None`` (legacy) assumes it
    did. With ``False``, a failure that carries no health verdict (client errors, rate limits, quota,
    auth) leaves another request's live probe claim in place, so no second probe can start.
    """
    update = _on_failure(
        h,
        error_class,
        retry_after_s=retry_after_s,
        now=now,
        policy=policy,
        committed_stream=committed_stream,
        retry_uncertain=retry_uncertain,
        in_pool=in_pool,
        request_sent=request_sent,
    )
    new = update.health
    reopened = new.circuit is CircuitState.OPEN and new.opened_until is not None and new.opened_until > now
    if held_probe is False and h.half_open_in_flight and not reopened:
        new = replace(new, half_open_in_flight=True, probe_started_at=h.probe_started_at)
        update = replace(update, health=new)
    return update


def _on_failure(
    h: HealthSnap,
    error_class: ErrorClass,
    *,
    retry_after_s: float | None,
    now: datetime,
    policy: HealthPolicy = DEFAULT_POLICY,
    committed_stream: bool = False,
    retry_uncertain: bool = False,
    in_pool: bool = False,
    request_sent: bool | None = None,
) -> HealthUpdate:
    decision = fallback_action(
        error_class,
        committed_stream=committed_stream,
        retry_uncertain=retry_uncertain,
        request_sent=request_sent,
        in_pool=in_pool,
    )
    retry = None if retry_after_s is None else max(0.0, retry_after_s)
    counted = replace(h, failure_count=h.failure_count + 1, last_error_class=error_class.value)
    ec = error_class

    if ec is ErrorClass.RATE_LIMITED:
        secs = min(retry if retry is not None else policy.rate_limit_default_s, policy.retry_after_cap_s)
        until = now + timedelta(seconds=secs)
        if h.cooldown_until is not None and h.cooldown_until > until:
            until = h.cooldown_until
        new = replace(counted, cooldown_until=until, half_open_in_flight=False, probe_started_at=None)
        return HealthUpdate(new, decision, CooldownScope.DEPLOYMENT, until)

    if ec is ErrorClass.QUOTA_EXHAUSTED:
        secs = min(retry if retry is not None else policy.quota_default_s, policy.quota_cap_s)
        until = now + timedelta(seconds=secs)
        return HealthUpdate(
            replace(counted, half_open_in_flight=False, probe_started_at=None),
            decision,
            decision.cooldown_scope,
            until,
        )

    if ec in (ErrorClass.AUTH_FAILED, ErrorClass.PERMISSION_DENIED):
        return HealthUpdate(
            replace(counted, half_open_in_flight=False, probe_started_at=None),
            decision,
            CooldownScope.CREDENTIAL,
            None,
            quarantine_credential=True,
        )

    if ec is ErrorClass.MODEL_NOT_FOUND:
        new = replace(
            counted, disabled_reason="model_not_found", half_open_in_flight=False, probe_started_at=None
        )
        return HealthUpdate(new, decision, CooldownScope.DEPLOYMENT, None, disable_deployment=True)

    if decision.trips_circuit:
        consecutive = h.consecutive_failures + 1
        new = replace(counted, consecutive_failures=consecutive)
        state = effective_circuit(h, now)
        probing = state is CircuitState.HALF_OPEN or h.half_open_in_flight
        tripped = state is CircuitState.CLOSED and consecutive >= policy.failure_threshold
        if probing or tripped:
            new = _open(new, now, policy)
        cooldown_until = new.cooldown_until
        if retry is not None and retry > 0:
            cooldown_until = now + timedelta(seconds=min(retry, policy.retry_after_cap_s))
            new = replace(new, cooldown_until=cooldown_until)
        return HealthUpdate(new, decision, CooldownScope.DEPLOYMENT, cooldown_until)

    # invalid_request / context_too_long / content_filtered / cancelled: not the deployment's fault.
    # The probe slot (if this attempt held it) is always released; the circuit stays half-open so the
    # next request probes again.
    return HealthUpdate(release_probe(h), decision, CooldownScope.NONE, None)


def on_revalidated(h: HealthSnap) -> HealthSnap:
    """A successful credential/model re-validation clears quarantine and model_not_found disablement."""
    return replace(h, quarantined=False, disabled_reason=None)


def quarantine(h: HealthSnap) -> HealthSnap:
    return replace(h, quarantined=True)
