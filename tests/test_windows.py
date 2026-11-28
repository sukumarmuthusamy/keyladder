"""Window math: calendar windows in IANA timezones with reset offsets, DST, month boundaries, rolling."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from keyladder.quota.windows import (
    TimeWindow,
    WindowKind,
    WindowSpec,
    WindowSpecError,
    next_reset,
    rolling_frees_at,
    window_for,
)

NY = "America/New_York"
ZONES = [
    "UTC",
    "America/New_York",
    "Europe/London",
    "Europe/Dublin",
    "Australia/Lord_Howe",
    "Asia/Kolkata",
    "Asia/Kathmandu",
    "Pacific/Apia",
    "America/Sao_Paulo",
    "Antarctica/Troll",
    "Pacific/Chatham",
]


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)  # type: ignore[misc]


def spec(kind: str, tz: str = "UTC", offset: int = 0, seconds: int | None = None) -> WindowSpec:
    return WindowSpec.of(kind, seconds, tz, offset)


class TestValidation:
    def test_unknown_timezone(self) -> None:
        with pytest.raises(WindowSpecError, match="timezone"):
            spec("day", "Mars/Olympus")

    def test_rolling_needs_seconds(self) -> None:
        with pytest.raises(WindowSpecError):
            spec("rolling")
        with pytest.raises(WindowSpecError):
            spec("rolling", seconds=0)

    def test_seconds_only_for_rolling(self) -> None:
        with pytest.raises(WindowSpecError):
            spec("day", seconds=60)

    @pytest.mark.parametrize(("kind", "bad"), [("minute", 1), ("hour", 60), ("day", 1440), ("month", 40320)])
    def test_offset_bounds(self, kind: str, bad: int) -> None:
        with pytest.raises(WindowSpecError):
            spec(kind, offset=bad)
        spec(kind, offset=bad - 1)

    def test_unknown_kind(self) -> None:
        with pytest.raises(WindowSpecError):
            spec("fortnight")

    def test_naive_datetime_rejected(self) -> None:
        with pytest.raises(ValueError, match="aware"):
            window_for(spec("day"), datetime(2026, 1, 1))


class TestExamples:
    def test_minute(self) -> None:
        w = window_for(spec("minute"), utc(2026, 1, 1, 10, 5, 30))
        assert w == TimeWindow(utc(2026, 1, 1, 10, 5), utc(2026, 1, 1, 10, 6))

    def test_utc_day(self) -> None:
        w = window_for(spec("day"), utc(2026, 1, 1, 23, 59, 59))
        assert w == TimeWindow(utc(2026, 1, 1), utc(2026, 1, 2))

    def test_day_reset_offset(self) -> None:
        # Resets at 07:00 UTC: 06:59 belongs to the previous window.
        s = spec("day", offset=7 * 60)
        assert window_for(s, utc(2026, 1, 2, 6, 59)) == TimeWindow(utc(2026, 1, 1, 7), utc(2026, 1, 2, 7))
        assert window_for(s, utc(2026, 1, 2, 7, 0)).start == utc(2026, 1, 2, 7)

    def test_day_in_timezone(self) -> None:
        # Pacific midnight is 08:00 UTC in winter.
        w = window_for(spec("day", "America/Los_Angeles"), utc(2026, 1, 15, 7, 0))
        assert w == TimeWindow(utc(2026, 1, 14, 8), utc(2026, 1, 15, 8))

    def test_spring_forward_day_is_23h(self) -> None:
        w = window_for(spec("day", NY), utc(2026, 3, 8, 12))
        assert w.start == utc(2026, 3, 8, 5)
        assert w.end == utc(2026, 3, 9, 4)
        assert w.end - w.start == timedelta(hours=23)

    def test_fall_back_day_is_25h(self) -> None:
        w = window_for(spec("day", NY), utc(2026, 11, 1, 12))
        assert w.end - w.start == timedelta(hours=25)  # type: ignore[operator]

    def test_reset_inside_dst_gap_moves_forward(self) -> None:
        # 02:30 does not exist on 2026-03-08 in New York; the boundary moves to 03:30 EDT (07:30 UTC).
        w = window_for(spec("day", NY, offset=150), utc(2026, 3, 8, 7, 10))
        assert w == TimeWindow(utc(2026, 3, 7, 7, 30), utc(2026, 3, 8, 7, 30))

    def test_reset_inside_repeated_hour_uses_first_occurrence(self) -> None:
        # 01:30 happens twice on 2026-11-01; the boundary is the first (EDT, 05:30 UTC).
        s = spec("day", NY, offset=90)
        second_occurrence = utc(2026, 11, 1, 6, 15)  # 01:15 EST
        w = window_for(s, second_occurrence)
        assert w.start == utc(2026, 11, 1, 5, 30)
        assert w.start <= second_occurrence < w.end  # type: ignore[operator]

    def test_repeated_hour_is_two_hour_windows(self) -> None:
        s = spec("hour", NY)
        first = window_for(s, utc(2026, 11, 1, 5, 45))  # 01:45 EDT
        second = window_for(s, utc(2026, 11, 1, 6, 15))  # 01:15 EST
        assert first == TimeWindow(utc(2026, 11, 1, 5), utc(2026, 11, 1, 6))
        assert second == TimeWindow(utc(2026, 11, 1, 6), utc(2026, 11, 1, 7))

    def test_half_hour_zone_hour_windows(self) -> None:
        w = window_for(spec("hour", "Asia/Kolkata"), utc(2026, 5, 1, 10, 10))
        assert w == TimeWindow(utc(2026, 5, 1, 9, 30), utc(2026, 5, 1, 10, 30))

    def test_month_boundaries(self) -> None:
        s = spec("month")
        assert window_for(s, utc(2026, 1, 31, 23, 59)) == TimeWindow(utc(2026, 1, 1), utc(2026, 2, 1))
        assert window_for(s, utc(2026, 12, 15)) == TimeWindow(utc(2026, 12, 1), utc(2027, 1, 1))
        leap = window_for(s, utc(2028, 2, 29, 12))
        assert leap == TimeWindow(utc(2028, 2, 1), utc(2028, 3, 1))

    def test_month_billing_anchor(self) -> None:
        # Billing resets on the 15th at 09:00 New York time.
        s = spec("month", NY, offset=14 * 1440 + 540)
        w = window_for(s, utc(2026, 2, 15, 8))
        assert w == TimeWindow(utc(2026, 1, 15, 14), utc(2026, 2, 15, 14))

    def test_month_offset_up_to_28th(self) -> None:
        s = spec("month", offset=27 * 1440)  # the 28th at midnight
        w = window_for(s, utc(2026, 3, 1))
        assert w == TimeWindow(utc(2026, 2, 28), utc(2026, 3, 28))

    def test_rolling(self) -> None:
        s = spec("rolling", seconds=3600)
        at = utc(2026, 1, 1, 12)
        assert window_for(s, at) == TimeWindow(utc(2026, 1, 1, 11), None)
        assert next_reset(s, at) is None
        assert rolling_frees_at(s, utc(2026, 1, 1, 11, 30)) == utc(2026, 1, 1, 12, 30)

    def test_none(self) -> None:
        assert window_for(spec("none"), utc(2026, 1, 1)) == TimeWindow(None, None)

    def test_contains_is_half_open(self) -> None:
        w = window_for(spec("day"), utc(2026, 1, 1, 12))
        assert w.contains(utc(2026, 1, 1))
        assert not w.contains(utc(2026, 1, 2))


instants = st.datetimes(
    min_value=datetime(1990, 1, 1),
    max_value=datetime(2090, 1, 1),
).map(lambda d: d.replace(tzinfo=UTC))
calendar_specs = st.one_of(
    st.builds(lambda tz, off: spec("hour", tz, off), st.sampled_from(ZONES), st.integers(0, 59)),
    st.builds(lambda tz, off: spec("day", tz, off), st.sampled_from(ZONES), st.integers(0, 1439)),
    st.builds(lambda tz, off: spec("month", tz, off), st.sampled_from(ZONES), st.integers(0, 40319)),
    st.just(spec("minute")),
)

_BOUNDS = {
    WindowKind.minute: (timedelta(minutes=1), timedelta(minutes=1)),
    WindowKind.hour: (timedelta(minutes=30), timedelta(hours=2, minutes=30)),
    WindowKind.day: (timedelta(hours=21), timedelta(hours=27)),
    WindowKind.month: (timedelta(days=27), timedelta(days=32)),
}


@settings(max_examples=400, deadline=None)
@given(s=calendar_specs, at=instants)
def test_window_contains_instant(s: WindowSpec, at: datetime) -> None:
    w = window_for(s, at)
    assert w.start is not None and w.end is not None
    assert w.start <= at < w.end


@settings(max_examples=300, deadline=None)
@given(s=calendar_specs, at=instants)
def test_windows_tile_time(s: WindowSpec, at: datetime) -> None:
    w = window_for(s, at)
    assert w.start is not None and w.end is not None
    # The window containing its own start is itself, and the next window starts where this one ends.
    assert window_for(s, w.start) == w
    assert window_for(s, w.end).start == w.end
    assert window_for(s, w.start - timedelta(microseconds=1)).end == w.start


@settings(max_examples=300, deadline=None)
@given(s=calendar_specs, at=instants)
def test_window_length_is_plausible(s: WindowSpec, at: datetime) -> None:
    w = window_for(s, at)
    assert w.start is not None and w.end is not None
    low, high = _BOUNDS[s.kind]
    assert low <= w.end - w.start <= high


@settings(max_examples=200, deadline=None)
@given(
    s=calendar_specs, a=instants, delta=st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=90))
)
def test_windows_are_monotonic(s: WindowSpec, a: datetime, delta: timedelta) -> None:
    first, second = window_for(s, a), window_for(s, a + delta)
    assert first.start is not None and second.start is not None
    assert first.start <= second.start


@settings(max_examples=200, deadline=None)
@given(tz=st.sampled_from(ZONES), off=st.integers(0, 1439), at=instants)
def test_day_start_is_local_offset(tz: str, off: int, at: datetime) -> None:
    from zoneinfo import ZoneInfo

    w = window_for(spec("day", tz, off), at)
    assert w.start is not None
    local = w.start.astimezone(ZoneInfo(tz))
    minutes = local.hour * 60 + local.minute
    # Either exactly the configured time, or later on the same day because the time fell in a DST gap.
    assert minutes >= off or local.date() != (w.start - timedelta(hours=1)).astimezone(ZoneInfo(tz)).date()
