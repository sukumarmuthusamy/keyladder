"""Read-side ledger aggregation (usage per limit and grouped summaries).

Effective usage of a limit in its window = Σ settled amounts of ``settled`` rows + Σ reserved amounts of
``reserved`` and ``uncertain`` rows (``released`` rows count nothing). For ``concurrent`` limits the usage is
the number of ``reserved`` rows that have not finished, regardless of window.

Only reads live here; every ledger write belongs to the admission/settlement code in ``keyladder.quota``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    ColumnElement,
    Numeric,
    SQLColumnExpression,
    and_,
    case,
    cast,
    func,
    literal,
    select,
    type_coerce,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from keyladder.db.models import Limit, UsageEntry
from keyladder.db.types import UTCDateTime
from keyladder.quota.windows import TimeWindow, WindowKind, WindowSpec, rolling_frees_at, window_for

E = UsageEntry

SCOPE_COLUMNS: dict[str, InstrumentedAttribute[str | None]] = {
    "project": E.project_id,
    "key": E.key_id,
    "provider": E.provider_slug,
    "credential": E.credential_id,
    "pool": E.pool_id,
    "model": E.model_id,
}

GroupBy = Literal["project", "key", "provider", "credential", "pool", "model"]


def _settled_expr(metric: str) -> SQLColumnExpression[int]:
    return {
        "requests": E.settled_requests,
        "input_tokens": E.settled_input_tokens,
        "output_tokens": E.settled_output_tokens,
        "total_tokens": E.settled_input_tokens + E.settled_output_tokens,
        "cost_micro_usd": E.settled_cost_micro,
    }[metric]


def _reserved_expr(metric: str) -> SQLColumnExpression[int]:
    return {
        "requests": E.reserved_requests,
        "input_tokens": E.reserved_input_tokens,
        "output_tokens": E.reserved_output_tokens,
        "total_tokens": E.reserved_input_tokens + E.reserved_output_tokens,
        "cost_micro_usd": E.reserved_cost_micro,
    }[metric]


def wide_sum(db: AsyncSession, expr: Any) -> Any:
    """``SUM`` that cannot overflow: NUMERIC on PostgreSQL, ``TOTAL()`` (a double) on SQLite.

    Per-row amounts are bounded by CHECK constraints (migration 0003), so a 64-bit SUM would need billions
    of rows to overflow; the wide type makes it impossible regardless. SQLite's double is exact below
    2**53, far above any realistic total."""
    if db.get_bind().dialect.name == "postgresql":
        return func.sum(cast(expr, Numeric(38, 0)))
    return func.total(expr)


def spec_for(limit: Limit) -> WindowSpec:
    return WindowSpec(
        WindowKind(limit.window_kind), limit.window_seconds, limit.timezone, limit.reset_offset_minutes
    )


def scope_filter(scope_type: str, scope_id: str | None) -> ColumnElement[bool]:
    if scope_type == "gateway":
        return literal(True)
    column = SCOPE_COLUMNS[scope_type]
    return column == scope_id


def window_filter(window: TimeWindow) -> ColumnElement[bool]:
    clauses: list[ColumnElement[bool]] = []
    if window.start is not None:
        clauses.append(E.created_at >= window.start)
    if window.end is not None:
        clauses.append(E.created_at < window.end)
    return and_(literal(True), *clauses)


@dataclass(frozen=True)
class UsageAmounts:
    settled: int
    reserved: int
    uncertain: int

    @property
    def effective(self) -> int:
        return self.settled + self.reserved + self.uncertain


@dataclass(frozen=True)
class LimitStatus:
    limit_id: str
    name: str
    scope_type: str
    scope_id: str | None
    metric: str
    window_kind: str
    cap: int
    reserve: int
    usage: UsageAmounts
    window_start: datetime | None
    window_end: datetime | None
    next_reset: datetime | None
    remaining_normal: int
    remaining_including_reserve: int
    state: Literal["ok", "reserve_only", "exhausted"]


async def usage_for(
    db: AsyncSession, *, scope_type: str, scope_id: str | None, metric: str, window: TimeWindow
) -> tuple[UsageAmounts, datetime | None]:
    """Ledger usage for one scope/metric/window, plus the oldest counted entry timestamp."""
    where = and_(scope_filter(scope_type, scope_id), window_filter(window))
    if metric == "concurrent":
        stmt = (
            select(func.count())
            .select_from(E)
            .where(scope_filter(scope_type, scope_id), E.state == "reserved")
        )
        count = int((await db.execute(stmt)).scalar_one())
        return UsageAmounts(0, count, 0), None
    settled, reserved = _settled_expr(metric), _reserved_expr(metric)
    sums = select(
        func.coalesce(wide_sum(db, case((E.state == "settled", settled), else_=0)), 0),
        func.coalesce(wide_sum(db, case((E.state == "reserved", reserved), else_=0)), 0),
        func.coalesce(wide_sum(db, case((E.state == "uncertain", reserved), else_=0)), 0),
        type_coerce(func.min(E.created_at).filter(E.state != "released"), UTCDateTime()),
    ).where(where)
    row = (await db.execute(sums)).one()
    oldest: datetime | None = row[3]
    return UsageAmounts(int(row[0]), int(row[1]), int(row[2])), oldest


async def limit_status(db: AsyncSession, limit: Limit, at: datetime) -> LimitStatus:
    spec = spec_for(limit)
    window = window_for(spec, at)
    usage, oldest = await usage_for(
        db, scope_type=limit.scope_type, scope_id=limit.scope_id, metric=limit.metric, window=window
    )
    used = usage.effective
    remaining_normal = max(0, limit.cap - limit.reserve - used)
    remaining_all = max(0, limit.cap - used)
    state: Literal["ok", "reserve_only", "exhausted"]
    if remaining_all == 0:
        state = "exhausted"
    elif remaining_normal == 0:
        state = "reserve_only"
    else:
        state = "ok"
    next_reset = window.end if spec.kind != WindowKind.rolling else rolling_frees_at(spec, oldest)
    return LimitStatus(
        limit_id=limit.id,
        name=limit.name,
        scope_type=limit.scope_type,
        scope_id=limit.scope_id,
        metric=limit.metric,
        window_kind=limit.window_kind,
        cap=limit.cap,
        reserve=limit.reserve,
        usage=usage,
        window_start=window.start,
        window_end=window.end,
        next_reset=next_reset,
        remaining_normal=remaining_normal,
        remaining_including_reserve=remaining_all,
        state=state,
    )


@dataclass(frozen=True)
class UsageGroup:
    key: str | None
    by_state: dict[str, dict[str, int]]


_AMOUNTS = ("requests", "input_tokens", "output_tokens", "cost_micro")


async def grouped_usage(
    db: AsyncSession, *, group_by: GroupBy | None, since: datetime | None, until: datetime | None
) -> list[UsageGroup]:
    """Ledger totals in ``[since, until)`` split by state (reserved amounts for reserved/uncertain rows,
    settled amounts for settled rows, released rows reported with their reserved estimate)."""
    key_col: Any = SCOPE_COLUMNS[group_by] if group_by else literal(None)
    columns: list[Any] = [key_col.label("k"), E.state]
    for amount in _AMOUNTS:
        columns.append(func.coalesce(wide_sum(db, getattr(E, f"settled_{amount}")), 0))
        columns.append(func.coalesce(wide_sum(db, getattr(E, f"reserved_{amount}")), 0))
    columns.append(func.count())
    stmt = select(*columns).where(window_filter(TimeWindow(since, until))).group_by(key_col, E.state)
    groups: dict[str | None, dict[str, dict[str, int]]] = {}
    for row in (await db.execute(stmt)).all():
        key, state = row[0], row[1]
        values: dict[str, int] = {}
        for index, amount in enumerate(_AMOUNTS):
            settled_v, reserved_v = int(row[2 + index * 2]), int(row[3 + index * 2])
            values[amount] = settled_v if state == "settled" else reserved_v
        values["entries"] = int(row[-1])
        groups.setdefault(key, {})[state] = values
    return [UsageGroup(key, states) for key, states in sorted(groups.items(), key=lambda kv: kv[0] or "")]
