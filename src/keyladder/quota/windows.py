"""Limit window math. Pure functions over aware datetimes; no I/O.

Window kinds
------------
``minute``
    UTC minute ``[hh:mm:00, hh:mm+1:00)``. ``reset_offset_minutes`` must be 0.
``hour``
    Local wall-clock hours in ``timezone``, shifted by ``reset_offset_minutes`` (0-59). During a DST
    fall-back both occurrences of a repeated wall-clock hour are separate windows (real elapsed hours).
``day``
    Local calendar days in ``timezone`` starting at ``reset_offset_minutes`` after local midnight
    (0-1439; e.g. 420 = resets at 07:00 local). A boundary that falls in a DST gap moves forward by the gap;
    a boundary in a repeated hour uses its first occurrence. Days are therefore 23-25 h around DST.
``month``
    Local calendar months starting ``reset_offset_minutes`` after local midnight on the 1st. Offsets up to
    27 days 23:59 (40319 minutes) allow billing anchors such as "the 15th at 09:00".
``rolling``
    The trailing ``window_seconds`` ending at ``at``: ``[at - window_seconds, at]``. No fixed reset.
``none``
    Unbounded (lifetime caps and concurrency limits).

For calendar kinds the window containing ``at`` is ``[start, end)`` with ``start <= at < end`` and ``end``
is the next reset. The implementation resolves candidate local boundaries to UTC and picks the greatest
boundary ``<= at`` and the least boundary ``> at``, which stays correct across DST gaps and folds.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class WindowKind(StrEnum):
    minute = "minute"
    hour = "hour"
    day = "day"
    month = "month"
    rolling = "rolling"
    none = "none"


CALENDAR_KINDS = frozenset({WindowKind.minute, WindowKind.hour, WindowKind.day, WindowKind.month})
MAX_OFFSET_MINUTES: dict[WindowKind, int] = {
    WindowKind.minute: 0,
    WindowKind.hour: 59,
    WindowKind.day: 24 * 60 - 1,
    WindowKind.month: 28 * 24 * 60 - 1,
}
MAX_ROLLING_SECONDS = 400 * 24 * 3600


class WindowSpecError(ValueError):
    pass


@dataclass(frozen=True)
class WindowSpec:
    kind: WindowKind
    seconds: int | None = None
    timezone: str = "UTC"
    reset_offset_minutes: int = 0

    @classmethod
    def of(
        cls, kind: str, seconds: int | None = None, timezone: str = "UTC", reset_offset_minutes: int = 0
    ) -> WindowSpec:
        try:
            parsed = WindowKind(kind)
        except ValueError as exc:
            raise WindowSpecError(f"unknown window kind {kind!r}") from exc
        spec = cls(parsed, seconds, timezone, reset_offset_minutes)
        validate_window_spec(spec)
        return spec


@dataclass(frozen=True)
class TimeWindow:
    """``start``/``end`` are None for unbounded windows; ``end`` is None for rolling windows."""

    start: datetime | None
    end: datetime | None

    def contains(self, ts: datetime) -> bool:
        if self.start is not None and ts < self.start:
            return False
        return not (self.end is not None and ts >= self.end)


@lru_cache(maxsize=256)
def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise WindowSpecError(f"unknown IANA timezone {name!r}") from exc


def is_valid_timezone(name: str) -> bool:
    try:
        zone(name)
    except WindowSpecError:
        return False
    return True


def validate_window_spec(spec: WindowSpec) -> None:
    zone(spec.timezone)
    if spec.kind == WindowKind.rolling:
        if spec.seconds is None or not 1 <= spec.seconds <= MAX_ROLLING_SECONDS:
            raise WindowSpecError(f"rolling windows need window_seconds between 1 and {MAX_ROLLING_SECONDS}")
        if spec.reset_offset_minutes != 0:
            raise WindowSpecError("rolling windows have no reset offset")
        return
    if spec.seconds is not None:
        raise WindowSpecError(f"window_seconds is only valid for rolling windows, not {spec.kind}")
    if spec.kind == WindowKind.none:
        if spec.reset_offset_minutes != 0:
            raise WindowSpecError("unbounded windows have no reset offset")
        return
    limit = MAX_OFFSET_MINUTES[spec.kind]
    if not 0 <= spec.reset_offset_minutes <= limit:
        raise WindowSpecError(f"reset_offset_minutes for {spec.kind} windows must be between 0 and {limit}")


def _require_aware(at: datetime) -> datetime:
    if at.tzinfo is None:
        raise ValueError("window math needs an aware datetime")
    return at.astimezone(UTC)


def _exists(wall: datetime, tz: ZoneInfo, fold: int) -> datetime | None:
    """UTC instant for local wall time ``wall`` with ``fold``, or None if that wall time does not exist."""
    aware = wall.replace(tzinfo=tz, fold=fold)
    utc = aware.astimezone(UTC)
    back = utc.astimezone(tz).replace(tzinfo=None)
    return utc if back == wall else None


def _resolve_first(wall: datetime, tz: ZoneInfo) -> datetime:
    """First real instant at or after local ``wall`` (gaps shift forward, folds take the first occurrence)."""
    utc = _exists(wall, tz, 0)
    if utc is not None:
        return utc
    # Nonexistent (DST gap): interpreting with the pre-transition offset lands after the gap.
    return wall.replace(tzinfo=tz, fold=0).astimezone(UTC)


def _resolve_all(wall: datetime, tz: ZoneInfo) -> list[datetime]:
    """Every real instant for local ``wall`` (two in a fold, the shifted instant in a gap)."""
    out = {u for u in (_exists(wall, tz, 0), _exists(wall, tz, 1)) if u is not None}
    if not out:
        out.add(_resolve_first(wall, tz))
    return sorted(out)


def _add_months(d: date, months: int) -> date:
    index = d.year * 12 + (d.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def _candidates(spec: WindowSpec, at: datetime) -> list[datetime]:
    tz = zone(spec.timezone)
    offset = timedelta(minutes=spec.reset_offset_minutes)
    local = at.astimezone(tz).replace(tzinfo=None)
    out: list[datetime] = []
    if spec.kind == WindowKind.hour:
        base = local.replace(minute=0, second=0, microsecond=0)
        for k in range(-4, 5):
            out.extend(_resolve_all(base + timedelta(hours=k) + offset, tz))
    elif spec.kind == WindowKind.day:
        for k in range(-2, 3):
            wall = datetime.combine(local.date() + timedelta(days=k), time()) + offset
            out.append(_resolve_first(wall, tz))
    elif spec.kind == WindowKind.month:
        first = local.date().replace(day=1)
        for k in range(-2, 3):
            wall = datetime.combine(_add_months(first, k), time()) + offset
            out.append(_resolve_first(wall, tz))
    else:  # pragma: no cover - guarded by callers
        raise AssertionError(spec.kind)
    return sorted(set(out))


def window_for(spec: WindowSpec, at: datetime) -> TimeWindow:
    """The window of ``spec`` that contains ``at``."""
    at = _require_aware(at)
    if spec.kind == WindowKind.none:
        return TimeWindow(None, None)
    if spec.kind == WindowKind.rolling:
        assert spec.seconds is not None
        return TimeWindow(at - timedelta(seconds=spec.seconds), None)
    if spec.kind == WindowKind.minute:
        start = at.replace(second=0, microsecond=0)
        return TimeWindow(start, start + timedelta(minutes=1))
    candidates = _candidates(spec, at)
    start = max(c for c in candidates if c <= at)
    end = min(c for c in candidates if c > at)
    return TimeWindow(start, end)


def next_reset(spec: WindowSpec, at: datetime) -> datetime | None:
    """When the window containing ``at`` resets (None for rolling and unbounded windows)."""
    return window_for(spec, at).end


def rolling_frees_at(spec: WindowSpec, oldest_counted: datetime | None) -> datetime | None:
    """For a rolling window, when the oldest counted entry stops counting."""
    if spec.kind != WindowKind.rolling or oldest_counted is None or spec.seconds is None:
        return None
    return _require_aware(oldest_counted) + timedelta(seconds=spec.seconds)
