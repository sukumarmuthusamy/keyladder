from __future__ import annotations

from datetime import timedelta

from keyladder.providers.base import CooldownScope, ErrorClass
from keyladder.routing.health import (
    HealthPolicy,
    effective_circuit,
    on_failure,
    on_probe_start,
    on_revalidated,
    on_success,
)
from keyladder.routing.snapshot import CircuitState, HealthSnap

from .helpers import NOW

POL = HealthPolicy(failure_threshold=2, open_base_s=10, open_max_s=35)


def fail(h: HealthSnap, ec: ErrorClass = ErrorClass.UPSTREAM_UNAVAILABLE, now=NOW, retry=None):  # type: ignore[no-untyped-def]
    return on_failure(h, ec, retry_after_s=retry, now=now, policy=POL)


def test_circuit_opens_half_opens_and_backs_off() -> None:
    h = fail(HealthSnap()).health
    assert h.circuit is CircuitState.CLOSED and h.consecutive_failures == 1
    h = fail(h).health
    assert h.circuit is CircuitState.OPEN and h.opened_until == NOW + timedelta(seconds=10)
    assert effective_circuit(h, NOW + timedelta(seconds=9)) is CircuitState.OPEN
    t1 = NOW + timedelta(seconds=10)
    assert effective_circuit(h, t1) is CircuitState.HALF_OPEN
    probing = on_probe_start(h, t1)
    assert probing.half_open_in_flight and probing.circuit is CircuitState.HALF_OPEN
    assert on_probe_start(HealthSnap(), t1) == HealthSnap()  # no-op when closed
    reopened = fail(probing, now=t1).health
    assert reopened.circuit is CircuitState.OPEN and reopened.opened_until == t1 + timedelta(seconds=20)
    t2 = t1 + timedelta(seconds=20)
    again = fail(on_probe_start(reopened, t2), now=t2).health
    assert again.opened_until == t2 + timedelta(seconds=35)  # capped
    healed = on_success(on_probe_start(again, t2 + timedelta(seconds=35)), latency_ms=200, now=t2, policy=POL)
    assert healed.circuit is CircuitState.CLOSED and healed.trip_count == 0 and not healed.half_open_in_flight
    assert healed.consecutive_failures == 0 and healed.success_count == 1


def test_ewma() -> None:
    h = on_success(HealthSnap(), latency_ms=100, now=NOW)
    h = on_success(h, latency_ms=200, now=NOW)
    assert h.ewma_latency_ms == 0.3 * 200 + 0.7 * 100


def test_rate_limit_cooldown_honours_retry_after_capped() -> None:
    u = fail(HealthSnap(), ErrorClass.RATE_LIMITED, retry=7)
    assert u.cooldown_scope is CooldownScope.DEPLOYMENT and u.cooldown_until == NOW + timedelta(seconds=7)
    assert u.health.circuit is CircuitState.CLOSED and u.health.consecutive_failures == 0
    assert fail(HealthSnap(), ErrorClass.RATE_LIMITED, retry=10**9).cooldown_until == NOW + timedelta(
        seconds=3600
    )
    assert fail(HealthSnap(), ErrorClass.RATE_LIMITED).cooldown_until == NOW + timedelta(seconds=30)
    assert fail(HealthSnap(), ErrorClass.RATE_LIMITED, retry=-5).cooldown_until == NOW


def test_quota_auth_model_not_found_and_client_errors() -> None:
    q = fail(HealthSnap(), ErrorClass.QUOTA_EXHAUSTED, retry=86400)
    assert q.cooldown_scope is CooldownScope.CREDENTIAL and q.cooldown_until == NOW + timedelta(days=1)
    pooled = on_failure(HealthSnap(), ErrorClass.QUOTA_EXHAUSTED, retry_after_s=None, now=NOW, in_pool=True)
    assert pooled.cooldown_scope is CooldownScope.POOL and pooled.cooldown_until == NOW + timedelta(hours=1)
    a = fail(HealthSnap(), ErrorClass.AUTH_FAILED)
    assert a.quarantine_credential and a.cooldown_scope is CooldownScope.CREDENTIAL and a.decision.fallback
    m = fail(HealthSnap(), ErrorClass.MODEL_NOT_FOUND)
    assert m.disable_deployment and m.health.disabled_reason == "model_not_found"
    assert on_revalidated(HealthSnap(quarantined=True, disabled_reason="model_not_found")) == HealthSnap()
    for ec in (
        ErrorClass.INVALID_REQUEST,
        ErrorClass.CONTEXT_TOO_LONG,
        ErrorClass.CONTENT_FILTERED,
        ErrorClass.CANCELLED,
    ):
        u = fail(HealthSnap(consecutive_failures=1), ec)
        assert u.health == HealthSnap(consecutive_failures=1) and u.cooldown_scope is CooldownScope.NONE
        assert not u.decision.fallback


def test_server_retry_after_on_5xx_sets_cooldown() -> None:
    u = fail(HealthSnap(), ErrorClass.UPSTREAM_UNAVAILABLE, retry=5)
    assert u.cooldown_until == NOW + timedelta(seconds=5) and u.health.cooldown_until == u.cooldown_until
