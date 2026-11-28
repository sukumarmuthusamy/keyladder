"""Atomic admission (reserve) and settlement of the usage ledger (architecture section 5).

Every upstream attempt is admitted *before* dispatch by :func:`reserve`:

1. inside one write transaction (``write_tx``: ``BEGIN IMMEDIATE`` on SQLite, a normal transaction on
   PostgreSQL), resolve every enabled limit that applies to the candidate deployment and request
   context — scopes ``gateway``, ``project``, ``key``, ``provider``, ``credential``, ``pool`` (via
   ``credential.pool_id``) and ``model`` — plus ``credential.max_concurrency`` as an implicit
   ``concurrent`` limit;
2. lock those ``limits`` rows in ascending id order (``SELECT … FOR UPDATE`` on PostgreSQL), then the
   credential row when its concurrency cap applies (a fixed global order: limits, then credential);
3. compute each limit's effective usage in its current window from the ledger (``quota.usage.usage_for``:
   settled amounts of settled rows + reserved amounts of reserved/uncertain rows; ``concurrent`` counts
   rows still in state ``reserved``);
4. check ``used + request <= cap - reserve`` for every limit — or ``<= cap`` when the caller may draw on the
   protected reserve (``project.may_use_reserve AND key.may_use_reserve``);
5. insert exactly one ``usage_entries`` row in state ``reserved`` with a lease
   (``now + remaining deadline + LEASE_MARGIN``) and commit.

All or nothing: one failing limit denies the attempt and nothing is written. A request with no applicable
limits still gets its row (the ledger is also the usage record).

Request amounts: ``requests`` = 1; ``input_tokens`` = conservative input estimate; ``output_tokens`` = the
maximum output the attempt may produce (requested, else model maximum, else 4096 — the inference service
sends that bound upstream for paid deployments and whenever an output-token, total-token or cost limit
applied, see :attr:`Reservation.bounds_output`); ``total_tokens`` = both; ``cost_micro_usd`` = the plan's
estimated maximum cost (a paid deployment with unknown price never reaches admission: it is refused here
too); ``concurrent`` = 1.

A database error is reported as :class:`AdmissionUnavailable` (the caller fails closed with
``503 admission_unavailable``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.db.models import (
    LEDGER_MAX_COST_MICRO,
    LEDGER_MAX_REQUESTS,
    LEDGER_MAX_TOKENS,
    Credential,
    Limit,
    UsageEntry,
)
from keyladder.db.tx import for_update, write_tx
from keyladder.ids import new_ulid
from keyladder.quota.usage import spec_for, usage_for
from keyladder.quota.windows import TimeWindow, WindowKind, rolling_frees_at, window_for

log = logging.getLogger("keyladder.admission")

#: extra lease time beyond the request deadline before the reconciler considers a row abandoned.
LEASE_MARGIN = timedelta(seconds=60)
#: lease used when the route has no deadline.
DEFAULT_LEASE = timedelta(minutes=15)
#: id used in denials for the implicit ``credential.max_concurrency`` limit.
IMPLICIT_CONCURRENCY = "credential.max_concurrency"

#: Hard per-row bounds of the ledger amounts (also enforced by CHECK constraints, migration 0003). They are
#: far above anything a real attempt produces and keep every SUM far from 64-bit overflow.
MAX_TOKENS_PER_ROW = LEDGER_MAX_TOKENS  # 2**31 - 1
#: one million USD per attempt, in micro-USD.
MAX_COST_MICRO_PER_ROW = LEDGER_MAX_COST_MICRO  # 10**12
MAX_REQUESTS_PER_ROW = LEDGER_MAX_REQUESTS
#: Plausibility floor for observed usage: a report above ``max(4 x reserved, PLAUSIBLE_TOKENS_FLOOR)`` is
#: treated as implausible and clamped (an upstream cannot legitimately bill this much more than asked).
PLAUSIBLE_TOKENS_FLOOR = 10_000_000


def bound_tokens(value: int) -> int:
    return max(0, min(int(value), MAX_TOKENS_PER_ROW))


def bound_cost(value: int) -> int:
    return max(0, min(int(value), MAX_COST_MICRO_PER_ROW))


@dataclass(frozen=True)
class PlausibleUsage:
    input_tokens: int
    output_tokens: int
    #: names of the amounts that were clamped (empty = report accepted as-is)
    clamped: tuple[str, ...]


def plausible_usage(
    input_tokens: int, output_tokens: int, *, reserved_input: int, reserved_output: int
) -> PlausibleUsage:
    """Clamp an upstream usage report to ``max(4 x reserved, 10M)`` per amount (and the hard row bound)."""
    out: list[int] = []
    clamped: list[str] = []
    for name, value, reserved in (
        ("input_tokens", input_tokens, reserved_input),
        ("output_tokens", output_tokens, reserved_output),
    ):
        bound = min(MAX_TOKENS_PER_ROW, max(PLAUSIBLE_TOKENS_FLOOR, 4 * max(0, int(reserved))))
        v = max(0, int(value))
        if v > bound:
            clamped.append(name)
            v = bound
        out.append(v)
    return PlausibleUsage(out[0], out[1], tuple(clamped))


class AdmissionUnavailable(RuntimeError):
    """The ledger could not be read or written (fail closed)."""


class AdmissionInvariantError(RuntimeError):
    """A caller asked to admit something that must never reach admission (e.g. unknown paid price)."""


@dataclass(frozen=True)
class AdmissionRequest:
    request_id: str
    attempt_no: int
    project_id: str
    #: ``None`` for project-level principals (dashboard playground): key-scoped limits do not apply.
    key_id: str | None
    provider_slug: str
    credential_id: str
    pool_id: str | None
    model_id: str
    may_use_reserve: bool
    estimated_input_tokens: int
    max_output_tokens: int
    #: plan's estimated maximum cost; ``None`` only for paid deployments with unknown price (refused).
    estimated_cost_micro_usd: int | None
    is_paid: bool
    credential_max_concurrency: int | None
    lease_seconds: float | None = None


@dataclass(frozen=True)
class LimitCheck:
    limit_id: str
    name: str
    scope_type: str
    scope_id: str | None
    metric: str
    window_kind: str
    cap: int
    reserve: int
    used: int
    requested: int
    allowed_cap: int
    resets_at: datetime | None
    ok: bool
    needs_reserve: bool


@dataclass(frozen=True)
class Denial:
    limit_id: str
    limit_name: str
    metric: str
    scope_type: str
    scope_id: str | None
    used: int
    requested: int
    cap: int
    reserve: int
    #: when the limit's window resets (or the oldest counted rolling entry frees); ``None`` = unknown
    #: (lifetime and concurrency limits).
    resets_at: datetime | None
    #: when every failing limit of this candidate has reset (``None`` if any is unknown).
    all_reset_at: datetime | None
    failing: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "limit_id": self.limit_id,
            "limit_name": self.limit_name,
            "metric": self.metric,
            "scope_type": self.scope_type,
            "scope_id": self.scope_id,
            "used": self.used,
            "requested": self.requested,
            "cap": self.cap,
            "reserve": self.reserve,
            "resets_at": self.resets_at.isoformat() if self.resets_at else None,
            "failing_limits": list(self.failing),
        }


#: limit metrics whose usage grows with the output: their reservation is only an upper bound if the
#: upstream is told the output bound.
OUTPUT_BOUND_METRICS = frozenset({"output_tokens", "total_tokens", "cost_micro_usd"})


@dataclass(frozen=True)
class Reservation:
    entry_id: str
    uses_reserve: bool
    lease_expires_at: datetime
    checks: tuple[LimitCheck, ...] = ()

    @property
    def bounds_output(self) -> bool:
        """True when a limit that counts output applied: the reserved output bound must then be sent
        upstream, or one admitted request could overshoot the cap (final review F2)."""
        return any(c.metric in OUTPUT_BOUND_METRICS for c in self.checks)


@dataclass(frozen=True)
class Evaluation:
    checks: tuple[LimitCheck, ...]
    denial: Denial | None
    uses_reserve: bool
    limits: tuple[str, ...] = field(default=())


def _amount(metric: str, areq: AdmissionRequest) -> int:
    if metric == "requests" or metric == "concurrent":
        return 1
    if metric == "input_tokens":
        return areq.estimated_input_tokens
    if metric == "output_tokens":
        return areq.max_output_tokens
    if metric == "total_tokens":
        return areq.estimated_input_tokens + areq.max_output_tokens
    if metric == "cost_micro_usd":
        return areq.estimated_cost_micro_usd or 0
    raise ValueError(f"unknown metric {metric!r}")


def _applicable_clause(areq: AdmissionRequest) -> object:
    scopes = [
        Limit.scope_type == "gateway",
        and_(Limit.scope_type == "project", Limit.scope_id == areq.project_id),
        and_(Limit.scope_type == "provider", Limit.scope_id == areq.provider_slug),
        and_(Limit.scope_type == "credential", Limit.scope_id == areq.credential_id),
        and_(Limit.scope_type == "model", Limit.scope_id == areq.model_id),
    ]
    if areq.key_id:
        scopes.append(and_(Limit.scope_type == "key", Limit.scope_id == areq.key_id))
    if areq.pool_id:
        scopes.append(and_(Limit.scope_type == "pool", Limit.scope_id == areq.pool_id))
    return and_(Limit.enabled.is_(True), or_(*scopes))


async def applicable_limit_ids(db: AsyncSession, areq: AdmissionRequest) -> list[str]:
    stmt = select(Limit.id).where(_applicable_clause(areq)).order_by(Limit.id)  # type: ignore[arg-type]
    return list((await db.execute(stmt)).scalars())


def _scope_id_for(scope_type: str, areq: AdmissionRequest) -> str | None:
    return {
        "gateway": None,
        "project": areq.project_id,
        "key": areq.key_id,
        "provider": areq.provider_slug,
        "credential": areq.credential_id,
        "pool": areq.pool_id,
        "model": areq.model_id,
    }[scope_type]


async def evaluate(
    db: AsyncSession, areq: AdmissionRequest, now: datetime, *, limits: list[Limit] | None = None
) -> Evaluation:
    """Check every applicable limit (no writes). Shared by :func:`reserve` and the simulator."""
    if areq.is_paid and areq.estimated_cost_micro_usd is None:
        raise AdmissionInvariantError("a paid deployment with unknown price must never reach admission")
    if limits is None:
        stmt = select(Limit).where(_applicable_clause(areq)).order_by(Limit.id)  # type: ignore[arg-type]
        limits = list((await db.execute(stmt)).scalars())
    checks: list[LimitCheck] = []
    for limit in limits:
        spec = spec_for(limit)
        if limit.metric == "concurrent" or spec.kind is WindowKind.none:
            window = TimeWindow(None, None)
        else:
            window = window_for(spec, now)
        usage, oldest = await usage_for(
            db, scope_type=limit.scope_type, scope_id=limit.scope_id, metric=limit.metric, window=window
        )
        resets_at: datetime | None
        if limit.metric == "concurrent" or spec.kind is WindowKind.none:
            resets_at = None
        elif spec.kind is WindowKind.rolling:
            resets_at = rolling_frees_at(spec, oldest)
        else:
            resets_at = window.end
        cap, reserve_amount = int(limit.cap), int(limit.reserve)
        requested = _amount(limit.metric, areq)
        used = usage.effective
        ok_normal = used + requested <= cap - reserve_amount
        ok_reserve = used + requested <= cap
        ok = ok_normal or (areq.may_use_reserve and ok_reserve)
        checks.append(
            LimitCheck(
                limit_id=limit.id,
                name=limit.name,
                scope_type=limit.scope_type,
                scope_id=limit.scope_id,
                metric=limit.metric,
                window_kind=limit.window_kind,
                cap=cap,
                reserve=reserve_amount,
                used=used,
                requested=requested,
                allowed_cap=cap if areq.may_use_reserve else cap - reserve_amount,
                resets_at=resets_at,
                ok=ok,
                needs_reserve=ok and not ok_normal,
            )
        )
    if areq.credential_max_concurrency is not None:
        usage, _ = await usage_for(
            db,
            scope_type="credential",
            scope_id=areq.credential_id,
            metric="concurrent",
            window=TimeWindow(None, None),
        )
        cap = int(areq.credential_max_concurrency)
        checks.append(
            LimitCheck(
                limit_id=IMPLICIT_CONCURRENCY,
                name=f"credential max_concurrency ({cap})",
                scope_type="credential",
                scope_id=areq.credential_id,
                metric="concurrent",
                window_kind="none",
                cap=cap,
                reserve=0,
                used=usage.effective,
                requested=1,
                allowed_cap=cap,
                resets_at=None,
                ok=usage.effective + 1 <= cap,
                needs_reserve=False,
            )
        )
    failing = [c for c in checks if not c.ok]
    denial: Denial | None = None
    if failing:
        first = failing[0]
        resets = [c.resets_at for c in failing]
        all_reset = None if any(r is None for r in resets) else max(r for r in resets if r is not None)
        denial = Denial(
            limit_id=first.limit_id,
            limit_name=first.name,
            metric=first.metric,
            scope_type=first.scope_type,
            scope_id=first.scope_id,
            used=first.used,
            requested=first.requested,
            cap=first.cap,
            reserve=first.reserve,
            resets_at=first.resets_at,
            all_reset_at=all_reset,
            failing=tuple(c.name for c in failing),
        )
    return Evaluation(
        checks=tuple(checks),
        denial=denial,
        uses_reserve=any(c.needs_reserve for c in checks),
        limits=tuple(c.limit_id for c in checks),
    )


class _Denied(Exception):
    def __init__(self, denial: Denial) -> None:
        super().__init__(denial.limit_name)
        self.denial = denial


async def reserve(
    maker: async_sessionmaker[AsyncSession], areq: AdmissionRequest, now: datetime
) -> Reservation | Denial:
    """Atomically check every applicable limit and insert one reserved ledger row (or deny)."""
    try:
        async with maker() as db, write_tx(db):
            # One statement: the applicable limits, locked in ascending id order (PostgreSQL locks rows of
            # an ORDER BY ... FOR UPDATE query in the order they are returned; SQLite already holds the
            # database write lock from BEGIN IMMEDIATE).
            stmt = select(Limit).where(_applicable_clause(areq)).order_by(Limit.id)  # type: ignore[arg-type]
            limits = list((await db.execute(for_update(stmt, db))).scalars())
            if areq.credential_max_concurrency is not None:
                await db.execute(
                    for_update(select(Credential.id).where(Credential.id == areq.credential_id), db)
                )
            ev = await evaluate(db, areq, now, limits=limits)
            if ev.denial is not None:
                raise _Denied(ev.denial)  # rolls the transaction back (nothing written)
            lease = (
                timedelta(seconds=areq.lease_seconds) + LEASE_MARGIN
                if areq.lease_seconds is not None
                else DEFAULT_LEASE
            )
            entry = UsageEntry(
                id=new_ulid(),
                request_id=areq.request_id,
                attempt_no=areq.attempt_no,
                kind="attempt",
                state="reserved",
                created_at=now,
                lease_expires_at=now + lease,
                project_id=areq.project_id,
                key_id=areq.key_id,
                provider_slug=areq.provider_slug,
                credential_id=areq.credential_id,
                pool_id=areq.pool_id,
                model_id=areq.model_id,
                uses_reserve=ev.uses_reserve,
                reserved_requests=1,
                reserved_input_tokens=bound_tokens(areq.estimated_input_tokens),
                reserved_output_tokens=bound_tokens(areq.max_output_tokens),
                reserved_cost_micro=bound_cost(areq.estimated_cost_micro_usd or 0),
                usage_confidence="unknown",
            )
            db.add(entry)
            await db.flush()
            return Reservation(entry.id, ev.uses_reserve, entry.lease_expires_at or now, ev.checks)
    except _Denied as denied:
        return denied.denial
    except AdmissionInvariantError:
        raise
    except (SQLAlchemyError, OSError) as exc:
        log.error("admission failed: %s", type(exc).__name__)
        raise AdmissionUnavailable(type(exc).__name__) from exc


async def check_only(
    maker: async_sessionmaker[AsyncSession], areq: AdmissionRequest, now: datetime
) -> Evaluation:
    """Read-only admission check (simulator): same evaluation, no locks, no writes."""
    try:
        async with maker() as db:
            return await evaluate(db, areq, now)
    except AdmissionInvariantError:
        raise
    except (SQLAlchemyError, OSError) as exc:
        raise AdmissionUnavailable(type(exc).__name__) from exc


# --------------------------------------------------------------------------------------------- lifecycle

FinalState = Literal["settled", "released", "uncertain"]


async def _update_entry(
    maker: async_sessionmaker[AsyncSession],
    entry_id: str,
    allowed: tuple[str, ...],
    values: dict[str, object],
    session: AsyncSession | None = None,
) -> bool:
    stmt = update(UsageEntry).where(UsageEntry.id == entry_id, UsageEntry.state.in_(allowed)).values(**values)
    try:
        if session is not None:  # inside the caller's write transaction
            return bool(getattr(await session.execute(stmt), "rowcount", 0))
        async with maker() as db, write_tx(db):
            result = await db.execute(stmt)
            return bool(getattr(result, "rowcount", 0))
    except (SQLAlchemyError, OSError) as exc:
        log.error("ledger update failed for %s: %s", entry_id, type(exc).__name__)
        raise AdmissionUnavailable(type(exc).__name__) from exc


async def mark_dispatched(maker: async_sessionmaker[AsyncSession], entry_id: str, now: datetime) -> bool:
    """Record that the attempt is about to be sent upstream (from now on a crash makes it ``uncertain``).

    Returns False when the reservation is no longer open (its lease expired and the reconciler released
    it): the caller must not dispatch."""
    return await _update_entry(maker, entry_id, ("reserved",), {"dispatched_at": now})


async def renew_lease(
    maker: async_sessionmaker[AsyncSession], entry_id: str, now: datetime, lease: timedelta = DEFAULT_LEASE
) -> bool:
    """Extend the lease of an open reservation whose attempt is still making progress (a long stream
    without a route deadline), so the reconciler never marks a live attempt ``uncertain`` and frees its
    ``concurrent`` slot while the upstream connection is open (final review F6). Returns False when the
    row is no longer open."""
    return await _update_entry(maker, entry_id, ("reserved",), {"lease_expires_at": now + lease})


async def expire_leases(db: AsyncSession, now: datetime) -> tuple[int, int]:
    """Close reservations whose lease expired (the reconciler; call inside its write transaction).

    Undispatched rows are ``released`` (nothing was sent); dispatched rows become ``uncertain`` (the
    provider may have processed and billed them). Returns ``(released, uncertain)``."""
    released = await db.execute(
        update(UsageEntry)
        .where(
            UsageEntry.state == "reserved",
            UsageEntry.dispatched_at.is_(None),
            UsageEntry.lease_expires_at.is_not(None),
            UsageEntry.lease_expires_at < now,
        )
        .values(state="released", finished_at=now, note="lease expired before dispatch")
    )
    uncertain = await db.execute(
        update(UsageEntry)
        .where(
            UsageEntry.state == "reserved",
            UsageEntry.dispatched_at.is_not(None),
            UsageEntry.lease_expires_at.is_not(None),
            UsageEntry.lease_expires_at < now,
        )
        .values(state="uncertain", finished_at=now, note="lease expired while in flight")
    )
    return int(getattr(released, "rowcount", 0) or 0), int(getattr(uncertain, "rowcount", 0) or 0)


async def settle(
    maker: async_sessionmaker[AsyncSession],
    entry_id: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cost_micro: int,
    confidence: Literal["observed", "estimated", "unknown"],
    now: datetime,
    requests: int = 1,
    note: str | None = None,
    session: AsyncSession | None = None,
) -> bool:
    """Replace the reservation with observed (or estimated) usage. Allowed from reserved or uncertain.

    ``session``: run inside the caller's write transaction (settlement + health in one commit)."""
    values: dict[str, object] = {
        "state": "settled",
        "settled_requests": max(0, min(int(requests), MAX_REQUESTS_PER_ROW)),
        "settled_input_tokens": bound_tokens(input_tokens),
        "settled_output_tokens": bound_tokens(output_tokens),
        "settled_cost_micro": bound_cost(cost_micro),
        "usage_confidence": confidence,
        "finished_at": now,
    }
    if note is not None:
        values["note"] = note[:500]
    return await _update_entry(maker, entry_id, ("reserved", "uncertain"), values, session)


async def release(
    maker: async_sessionmaker[AsyncSession], entry_id: str, now: datetime, *, note: str | None = None
) -> bool:
    """The attempt never reached the upstream: the reservation counts nothing."""
    values: dict[str, object] = {"state": "released", "finished_at": now}
    if note is not None:
        values["note"] = note[:500]
    return await _update_entry(maker, entry_id, ("reserved",), values)


async def mark_uncertain(
    maker: async_sessionmaker[AsyncSession], entry_id: str, now: datetime, *, note: str | None = None
) -> bool:
    """The upstream may or may not have processed (and billed) the attempt: keep counting the reservation."""
    values: dict[str, object] = {"state": "uncertain", "finished_at": now}
    if note is not None:
        values["note"] = note[:500]
    return await _update_entry(maker, entry_id, ("reserved",), values)


async def resolve(
    db: AsyncSession,
    entry_id: str,
    *,
    seen_state: str,
    seen_amounts: tuple[int, int, int],
    action: Literal["settle", "release"],
    now: datetime,
    finished_at: datetime | None,
    note: str,
    requests: int = 1,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_micro: int = 0,
) -> bool:
    """The owner's resolution of an ``uncertain`` row (or repair of a ``settled`` one), inside the caller's
    write transaction. Compare-and-set on the state and settled amounts that were read: returns False (and
    changes nothing) if the row moved in the meantime, e.g. the executor settled it (review N3)."""
    values: dict[str, object] = {"finished_at": finished_at or now, "note": note[:500]}
    if action == "settle":
        values.update(
            state="settled",
            settled_requests=requests,
            settled_input_tokens=input_tokens,
            settled_output_tokens=output_tokens,
            settled_cost_micro=cost_micro,
            usage_confidence="observed",
        )
    else:
        values["state"] = "released"
    result = await db.execute(
        update(UsageEntry)
        .where(
            UsageEntry.id == entry_id,
            UsageEntry.state == seen_state,
            UsageEntry.settled_input_tokens == seen_amounts[0],
            UsageEntry.settled_output_tokens == seen_amounts[1],
            UsageEntry.settled_cost_micro == seen_amounts[2],
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return bool(getattr(result, "rowcount", 0))


async def usage_already_recorded(
    maker: async_sessionmaker[AsyncSession],
    entry_id: str,
    *,
    request_id: str,
    attempt_no: int,
    input_tokens: int,
    output_tokens: int,
    cost_micro: int,
    session: AsyncSession | None = None,
) -> bool:
    """Whether this attempt's usage is already in the ledger, re-read before a ``ledger_settle_lost``
    adjustment is inserted (final review F8). True when the reservation is ``settled`` with exactly these
    amounts (an earlier settlement whose commit acknowledgement was lost, then retried), or when an
    adjustment row for this request and attempt already exists. Inserting another would count it twice."""

    async def check(db: AsyncSession) -> bool:
        row = await db.get(UsageEntry, entry_id, populate_existing=True)
        if (
            row is not None
            and row.state == "settled"
            and row.settled_input_tokens == bound_tokens(input_tokens)
            and row.settled_output_tokens == bound_tokens(output_tokens)
            and row.settled_cost_micro == bound_cost(cost_micro)
        ):
            return True
        existing = await db.execute(
            select(UsageEntry.id)
            .where(
                UsageEntry.kind == "adjustment",
                UsageEntry.request_id == request_id,
                UsageEntry.attempt_no == attempt_no,
            )
            .limit(1)
        )
        return existing.scalar_one_or_none() is not None

    try:
        if session is not None:
            return await check(session)
        async with maker() as db:
            return await check(db)
    except (SQLAlchemyError, OSError) as exc:
        log.error("ledger re-read failed for %s: %s", entry_id, type(exc).__name__)
        raise AdmissionUnavailable(type(exc).__name__) from exc


async def insert_adjustment(
    maker: async_sessionmaker[AsyncSession],
    *,
    request_id: str,
    attempt_no: int,
    project_id: str | None,
    key_id: str | None,
    provider_slug: str | None,
    credential_id: str | None,
    pool_id: str | None,
    model_id: str | None,
    input_tokens: int,
    output_tokens: int,
    cost_micro: int,
    confidence: Literal["observed", "estimated", "unknown"],
    now: datetime,
    note: str,
    requests: int = 1,
    session: AsyncSession | None = None,
) -> str:
    """Insert a settled ``kind=adjustment`` row (usage that could not be recorded on its reservation)."""

    def build() -> UsageEntry:
        return UsageEntry(
            id=new_ulid(),
            request_id=request_id,
            attempt_no=attempt_no,
            kind="adjustment",
            state="settled",
            created_at=now,
            finished_at=now,
            project_id=project_id,
            key_id=key_id,
            provider_slug=provider_slug,
            credential_id=credential_id,
            pool_id=pool_id,
            model_id=model_id,
            settled_requests=max(0, min(int(requests), MAX_REQUESTS_PER_ROW)),
            settled_input_tokens=bound_tokens(input_tokens),
            settled_output_tokens=bound_tokens(output_tokens),
            settled_cost_micro=bound_cost(cost_micro),
            usage_confidence=confidence,
            note=note[:500],
        )

    try:
        if session is not None:
            row = build()
            session.add(row)
            await session.flush()
            return row.id
        async with maker() as db, write_tx(db):
            row = build()
            db.add(row)
            return row.id
    except (SQLAlchemyError, OSError) as exc:
        log.error("ledger adjustment insert failed: %s", type(exc).__name__)
        raise AdmissionUnavailable(type(exc).__name__) from exc


def max_output_for(requested: int | None, model_max: int | None, default: int = 4096) -> int:
    """Output tokens reserved for an attempt (and sent upstream as ``max_tokens`` for paid deployments and
    when :attr:`Reservation.bounds_output`)."""
    if requested is not None:
        return int(requested)
    if model_max is not None:
        return int(model_max)
    return default


__all__ = [
    "IMPLICIT_CONCURRENCY",
    "OUTPUT_BOUND_METRICS",
    "AdmissionInvariantError",
    "AdmissionRequest",
    "AdmissionUnavailable",
    "Denial",
    "Evaluation",
    "LimitCheck",
    "Reservation",
    "bound_cost",
    "bound_tokens",
    "check_only",
    "evaluate",
    "expire_leases",
    "insert_adjustment",
    "mark_dispatched",
    "mark_uncertain",
    "max_output_for",
    "plausible_usage",
    "release",
    "renew_lease",
    "reserve",
    "resolve",
    "settle",
    "usage_already_recorded",
]
