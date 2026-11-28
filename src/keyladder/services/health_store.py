"""Persistence of routing health (``deployment_health``, credential quarantine/cooldown, pool cooldown).

The state machine itself is pure (``keyladder.routing.health``); this module reads the current row, applies
the transition inside a write transaction (so concurrent requests never lose an update) and writes it back.

* Deployment circuit/cooldown/latency/counters → ``deployment_health``. DB state ``half_open`` = a probe
  is in flight (``probe_started_at`` = claim time).
* ``auth_failed``/``permission_denied`` → ``credentials.health_state = quarantined`` until re-validated.
* ``quota_exhausted`` → ``credentials.cooldown_until`` or, for pooled credentials,
  ``quota_pools.cooldown_until`` (every credential of the pool is skipped).
* Provider rate-limit headers → ``deployment_health.provider_ratelimit`` as
  ``{"source": "provider_reported", "observed_at": ..., ...}``. Advisory only: admission never uses it.

Health bookkeeping must never fail a client request: database errors are logged and swallowed (admission
and the ledger are the fail-closed path, not health).
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, or_, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.db.config_version import VOLATILE_OPTION
from keyladder.db.models import Credential, DeploymentHealth, QuotaPool
from keyladder.db.tx import is_deadlock, write_tx
from keyladder.ids import new_ulid
from keyladder.providers.base import CooldownScope, ErrorClass, RateLimitInfo
from keyladder.routing.health import (
    DEFAULT_POLICY,
    HealthPolicy,
    HealthUpdate,
    on_failure,
    on_success,
    release_probe,
    try_claim_probe,
)
from keyladder.routing.snapshot import CircuitState, DeploymentSnap, HealthSnap
from keyladder.services.snapshot import health_snap

log = logging.getLogger("keyladder.health")


def rate_limit_json(info: RateLimitInfo | None, now: datetime) -> dict[str, Any] | None:
    if info is None:
        return None
    data = {k: v for k, v in asdict(info).items() if v is not None}
    data["source"] = "provider_reported"
    data["observed_at"] = now.isoformat()
    return data


def _write(row: DeploymentHealth, h: HealthSnap, now: datetime) -> None:
    if h.half_open_in_flight:
        state = "half_open"
    elif h.circuit in (CircuitState.OPEN, CircuitState.HALF_OPEN):
        state = "open"
    else:
        state = "closed"
    row.state = state
    row.opened_until = h.opened_until
    row.cooldown_until = h.cooldown_until
    row.consecutive_failures = h.consecutive_failures
    row.trip_count = h.trip_count
    row.ewma_latency_ms = h.ewma_latency_ms
    row.success_count = h.success_count
    row.failure_count = h.failure_count
    row.last_error_class = h.last_error_class
    row.disabled_reason = h.disabled_reason
    row.probe_started_at = h.probe_started_at if h.half_open_in_flight else None
    row.updated_at = now


async def _row(db: AsyncSession, dep: DeploymentSnap, now: datetime) -> DeploymentHealth:
    row = (
        await db.execute(
            select(DeploymentHealth).where(
                DeploymentHealth.credential_id == dep.credential.id,
                DeploymentHealth.model_id == dep.model.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = DeploymentHealth(
            id=new_ulid(),
            provider_slug=dep.provider_slug,
            credential_id=dep.credential.id,
            model_id=dep.model.id,
            state="closed",
            consecutive_failures=0,
            success_count=0,
            failure_count=0,
            trip_count=0,
            updated_at=now,
        )
        db.add(row)
    return row


_ATTEMPTS = 3


async def _retrying(fn: Any, *args: Any) -> Any:
    """Run ``fn`` in a fresh transaction, retrying a lost insert race (``IntegrityError``) or a PostgreSQL
    deadlock abort (SQLSTATE 40P01, final review F5): a dropped health write would lose a quarantine or a
    cooldown and keep sending traffic to a bad key."""
    for attempt in range(_ATTEMPTS):
        try:
            return await fn(*args)
        except IntegrityError:
            if attempt == _ATTEMPTS - 1:
                raise
        except DBAPIError as exc:
            if attempt == _ATTEMPTS - 1 or not is_deadlock(exc):
                raise
            log.info("health write hit a deadlock; retrying", extra={"event": "health_deadlock_retry"})
    return None  # pragma: no cover


async def claim_probe(
    maker: async_sessionmaker[AsyncSession],
    dep: DeploymentSnap,
    now: datetime,
    policy: HealthPolicy = DEFAULT_POLICY,
) -> datetime | None:
    """Compare-and-set claim of the half-open probe slot (only one request may probe).

    Returns the claim timestamp (the holder's token for :func:`release_probe_slot`) or ``None``."""

    async def go() -> datetime | None:
        async with maker() as db, write_tx(db):
            row = await _row(db, dep, now)
            new, claimed = try_claim_probe(health_snap(row), now, policy)
            if not claimed:
                return None
            _write(row, new, now)
            return new.probe_started_at or now

    try:
        result: datetime | None = await _retrying(go)
        return result
    except SQLAlchemyError as exc:
        log.warning("probe claim failed: %s", type(exc).__name__)
        return None


#: ``credentials.last_used_at`` is touched at most this often (it is informational).
LAST_USED_TOUCH = timedelta(seconds=60)


async def record_success(
    maker: async_sessionmaker[AsyncSession],
    dep: DeploymentSnap,
    *,
    latency_ms: float | None,
    rate_limit: RateLimitInfo | None,
    now: datetime,
    policy: HealthPolicy = DEFAULT_POLICY,
    session: AsyncSession | None = None,
) -> None:
    """Apply ``routing.health.on_success`` as one atomic UPDATE (counters and EWMA computed in SQL, so
    concurrent successes never lose an increment), plus a throttled credential touch. ``session``: run
    inside the caller's write transaction (settlement), otherwise in a transaction of its own."""
    dh = DeploymentHealth
    values: dict[str, Any] = {
        "state": "closed",
        "opened_until": None,
        "consecutive_failures": 0,
        "trip_count": 0,
        "last_error_class": None,
        "probe_started_at": None,
        "last_success_at": now,
        "updated_at": now,
        "success_count": dh.success_count + 1,
    }
    if latency_ms is not None and latency_ms >= 0:
        lat = float(latency_ms)
        alpha = policy.ewma_alpha
        values["ewma_latency_ms"] = case(
            (dh.ewma_latency_ms.is_(None), lat), else_=alpha * lat + (1 - alpha) * dh.ewma_latency_ms
        )
    rl = rate_limit_json(rate_limit, now)
    if rl is not None:
        values["provider_ratelimit"] = rl
    cutoff = now - LAST_USED_TOUCH
    c = Credential

    async def apply(db: AsyncSession) -> None:
        result = await db.execute(
            update(dh)
            .where(dh.credential_id == dep.credential.id, dh.model_id == dep.model.id)
            .values(**values)
        )
        if not getattr(result, "rowcount", 0):
            row = await _row(db, dep, now)  # first outcome for this deployment: create the row
            new = on_success(health_snap(row), latency_ms=latency_ms, now=now, policy=policy)
            _write(row, new, now)
            row.last_success_at = now
            if rl is not None:
                row.provider_ratelimit = rl
            await db.flush()
        # last_used_at (throttled) and unknown/degraded -> healthy: neither affects routing (only
        # "quarantined" does), so the statement is marked volatile (no config-version bump).
        await db.execute(
            update(c)
            .where(
                c.id == dep.credential.id,
                or_(
                    c.last_used_at.is_(None),
                    c.last_used_at < cutoff,
                    c.health_state.in_(("unknown", "degraded")),
                ),
            )
            .values(
                last_used_at=now,
                health_state=case(
                    (c.health_state.in_(("unknown", "degraded")), "healthy"), else_=c.health_state
                ),
            )
            .execution_options(**{VOLATILE_OPTION: True}, synchronize_session=False)
        )

    async def go() -> None:
        async with maker() as db, write_tx(db):
            await apply(db)

    try:
        if session is not None:
            await apply(session)
        else:
            await _retrying(go)
    except SQLAlchemyError as exc:
        log.warning("health success update failed: %s", type(exc).__name__)
        if session is not None:
            raise


async def record_failure(
    maker: async_sessionmaker[AsyncSession],
    dep: DeploymentSnap,
    error_class: ErrorClass,
    *,
    retry_after_s: float | None,
    rate_limit: RateLimitInfo | None,
    committed_stream: bool,
    retry_uncertain: bool,
    request_sent: bool | None,
    now: datetime,
    policy: HealthPolicy = DEFAULT_POLICY,
    held_probe: bool | None = None,
) -> HealthUpdate | None:
    """Apply ``routing.health.on_failure`` and persist every consequence. Returns the update.

    ``held_probe``: whether this attempt claimed the half-open probe. ``False`` keeps another request's
    live claim in place (so a second probe cannot start); ``None`` assumes this attempt held it."""
    in_pool = dep.credential.pool_id is not None

    async def go() -> HealthUpdate:
        async with maker() as db, write_tx(db):
            row = await _row(db, dep, now)
            update = on_failure(
                health_snap(row),
                error_class,
                retry_after_s=retry_after_s,
                now=now,
                policy=policy,
                committed_stream=committed_stream,
                retry_uncertain=retry_uncertain,
                in_pool=in_pool,
                request_sent=request_sent,
                held_probe=held_probe,
            )
            new = update.health
            if new.half_open_in_flight and held_probe is not False:
                new = release_probe(new)  # the holder never leaves its probe slot claimed
            _write(row, new, now)
            if update.cooldown_scope is not CooldownScope.NONE or update.decision.trips_circuit:
                row.last_failure_at = now
            rl = rate_limit_json(rate_limit, now)
            if rl is not None:
                row.provider_ratelimit = rl
            cred = await db.get(Credential, dep.credential.id)
            if cred is not None:
                if update.quarantine_credential:
                    cred.health_state = "quarantined"
                    cred.last_error_class = error_class.value
                elif update.cooldown_scope is not CooldownScope.NONE:
                    cred.last_error_class = error_class.value
                    if cred.health_state in ("unknown", "healthy"):
                        cred.health_state = "degraded"
                until = update.cooldown_until
                if (
                    update.cooldown_scope is CooldownScope.CREDENTIAL
                    and until is not None
                    and (cred.cooldown_until is None or cred.cooldown_until < until)
                ):
                    cred.cooldown_until = until
                if update.cooldown_scope is CooldownScope.POOL and until is not None and cred.pool_id:
                    pool = await db.get(QuotaPool, cred.pool_id)
                    if pool is not None and (pool.cooldown_until is None or pool.cooldown_until < until):
                        pool.cooldown_until = until
            return update

    try:
        result: HealthUpdate = await _retrying(go)
        return result
    except SQLAlchemyError as exc:
        log.warning("health failure update failed: %s", type(exc).__name__)
        return None


async def release_probe_slot(
    maker: async_sessionmaker[AsyncSession],
    dep: DeploymentSnap,
    now: datetime,
    *,
    claimed_at: datetime | None = None,
) -> None:
    """Release a claimed probe without a verdict (attempt never dispatched).

    ``claimed_at`` is the holder's token from :func:`claim_probe`: a slot claimed by someone else (a
    different claim time) is left alone. ``None`` releases unconditionally (legacy)."""

    async def go() -> None:
        async with maker() as db, write_tx(db):
            row = await _row(db, dep, now)
            h = health_snap(row)
            if claimed_at is not None and h.probe_started_at != claimed_at:
                return
            if h.half_open_in_flight:
                _write(row, release_probe(h), now)

    try:
        await _retrying(go)
    except SQLAlchemyError as exc:
        log.warning("probe release failed: %s", type(exc).__name__)


async def revalidate_credential(
    db: AsyncSession, credential_id: str, *, model_ids: list[str] | None = None
) -> None:
    """A successful credential check/model listing clears quarantine and ``model_not_found`` disablement
    (call inside the caller's write transaction)."""
    cred = await db.get(Credential, credential_id)
    if cred is not None and cred.health_state == "quarantined":
        cred.health_state = "healthy"
    stmt = select(DeploymentHealth).where(DeploymentHealth.credential_id == credential_id)
    if model_ids is not None:
        stmt = stmt.where(DeploymentHealth.model_id.in_(model_ids))
    for row in (await db.execute(stmt)).scalars():
        if row.disabled_reason is not None:
            row.disabled_reason = None
