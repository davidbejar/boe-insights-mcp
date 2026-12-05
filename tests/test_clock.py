"""Tests of ``clock.madrid_day_start``: the instant a Madrid calendar day begins, in UTC.

The cut-off date of ``store_settings`` means this instant, so it is tested on both sides of
Madrid's two offsets (UTC+1 in winter, UTC+2 in summer) and on the days the clocks change.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from boe_insights_mcp.clock import madrid_day_start, madrid_today


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (date(2026, 12, 1), datetime(2026, 11, 30, 23, 0, tzinfo=UTC)),  # winter, UTC+1
        (date(2026, 7, 1), datetime(2026, 6, 30, 22, 0, tzinfo=UTC)),  # summer, UTC+2
        # The clocks move at 01:00 UTC on the last Sundays of March and October, after midnight.
        (date(2026, 3, 29), datetime(2026, 3, 28, 23, 0, tzinfo=UTC)),
        (date(2026, 3, 30), datetime(2026, 3, 29, 22, 0, tzinfo=UTC)),
        (date(2026, 10, 25), datetime(2026, 10, 24, 22, 0, tzinfo=UTC)),
        (date(2026, 10, 26), datetime(2026, 10, 25, 23, 0, tzinfo=UTC)),
    ],
)
def test_a_madrid_day_starts_at_its_local_midnight(day: date, expected: datetime) -> None:
    start = madrid_day_start(day)

    assert start == expected
    assert start.tzinfo is UTC
    assert madrid_today(start) == day
    assert madrid_today(start - timedelta(microseconds=1)) == day - timedelta(days=1)


@pytest.mark.parametrize("day", [date.min, date.max])
def test_the_extreme_dates_have_a_start(day: date) -> None:
    assert madrid_day_start(day).tzinfo is UTC
