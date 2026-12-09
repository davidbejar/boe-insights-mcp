"""The clock helpers every use case shares: UTC "now" and the Madrid calendar "today".

Kept apart from ``schemas`` (which stamps results with them) so that use cases and tests can
import the time logic without pulling in the output models. ``legislation`` and ``articles`` take
``now`` and ``today`` arguments and pass them through ``utc_now`` and ``madrid_today``, which is how
tests fix the clock. ``madrid_day_start`` turns a Madrid date into the instant it begins (the
cut-off of ``store_settings``).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

__all__ = ["madrid_day_start", "madrid_today", "midnight_utc", "utc_now"]

# Calendar days of Spanish legislation are Madrid days.
_MADRID = ZoneInfo("Europe/Madrid")


def utc_now(now: datetime | None = None) -> datetime:
    """Return ``now``, or the current UTC time when it is ``None`` (the injectable clock)."""
    return now if now is not None else datetime.now(UTC)


def madrid_today(moment: datetime, today: date | None = None) -> date:
    """Return ``today`` if given, else the Madrid calendar date at ``moment``."""
    # The BOE works in Madrid time, so "today" is the Madrid date, not the UTC one. Madrid is one
    # or two hours ahead, so for a short window around midnight UTC the dates differ, and a law
    # taking effect "tomorrow" in UTC terms may already be in force.
    return today if today is not None else moment.astimezone(_MADRID).date()


def midnight_utc(day: date | None) -> datetime | None:
    """The given day as a UTC midnight datetime (the shape of ``Provenance``), or ``None``."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC) if day is not None else None


def madrid_day_start(day: date) -> datetime:
    """The UTC instant at which ``day`` begins in Madrid (its local midnight)."""
    # Madrid midnight is never skipped or repeated: Spain changes its clocks at 01:00 UTC, which
    # is 02:00 or 03:00 local time, so ``fold`` plays no part. Every ``date`` works, the extremes
    # included (before 1901 the zone database gives Madrid's local mean time, -0:14:44).
    return datetime.combine(day, time(), tzinfo=_MADRID).astimezone(UTC)
