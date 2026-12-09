"""Tests of ``storework.GazetteLookup``: one call's way to a gazette day, and what it keeps.

The client is a fake with an HTTP cache of its own and a request log; the store is the in-memory
``MemoryGazetteStore`` (or one of its failing variants), behind a real ``StoreHolder``. Nothing
needs ``duckdb``, nothing sleeps longer than a few milliseconds, and nothing reads the real clock.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from boe_insights_mcp import store, storework
from boe_insights_mcp.client import FetchedSummary, SummaryReread
from boe_insights_mcp.errors import BoeUnavailableError
from boe_insights_mcp.models import DailySummary, LawAnalysis
from boe_insights_mcp.settings import Settings
from boe_insights_mcp.store import NullStore, Store
from boe_insights_mcp.storechoice import StoreSwitch, store_settings
from boe_insights_mcp.storework import GazetteLookup, StoreHolder
from tests.gazette_stores import (
    BusyGazetteStore,
    HangingGazetteStore,
    MemoryGazetteStore,
    RaisingGazetteStore,
    Write,
)
from tests.test_gazette import item, summary

TODAY = date(2026, 12, 5)  # a Saturday
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)  # 11:00 in Madrid
YESTERDAY_MORNING = datetime(2026, 12, 4, 8, 0, tzinfo=UTC)
EARLIER_TODAY = datetime(2026, 12, 5, 7, 30, tzinfo=UTC)
# 23:30 UTC on 4 December is already 5 December in Madrid: read "today" by the Madrid calendar.
MADRID_MIDNIGHT = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)


def ago(days: int) -> date:
    """The day ``days`` before ``TODAY``."""
    return TODAY - timedelta(days=days)


def issue(day: date, marker: str = "") -> DailySummary:
    """A one-issue summary of ``day`` with two items."""
    return summary(day, item(f"A-{day.isoformat()}{marker}"), item(f"B-{day.isoformat()}{marker}"))


class FakeBoe:
    """Stands in for ``BoeClient``'s summary methods: an HTTP cache, the BOE and a request log.

    ``days`` is what the BOE answers (a summary, ``None`` for a 404, or an exception). A day it
    answers is kept in ``cache`` like the client does: a past day always, today only with an issue.
    """

    def __init__(self, days: dict[date, DailySummary | Exception | None] | None = None) -> None:
        self.days = days if days is not None else {}
        self.cache: dict[date, DailySummary | None] = {}
        self.requested: list[date] = []
        self.remembered: list[date] = []

    async def has_cached_summary(self, day: date, *, today: date) -> bool:
        return day in self.cache

    async def get_daily_summary(self, day: date, *, today: date) -> DailySummary | None:
        if day in self.cache:
            return self.cache[day]
        found = self._ask(day)
        if found is not None or day < today:
            self.cache[day] = found
        return found

    async def reread_daily_summary(self, day: date, *, today: date) -> SummaryReread:
        found = self._ask(day)
        if found is None:
            return SummaryReread(None, held=self.cache.get(day))
        self.cache[day] = found
        return SummaryReread(found)

    async def remember_no_summary(self, day: date, *, today: date) -> None:
        self.remembered.append(day)
        if day < today:
            self.cache[day] = None

    def _ask(self, day: date) -> DailySummary | None:
        self.requested.append(day)
        outcome = self.days.get(day)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class PlainBoe:
    """A client with only the two methods ``gazette.SummaryClient`` names (no forced path)."""

    def __init__(self, inner: FakeBoe) -> None:
        self.inner = inner

    async def has_cached_summary(self, day: date, *, today: date) -> bool:
        return await self.inner.has_cached_summary(day, today=today)

    async def get_daily_summary(self, day: date, *, today: date) -> DailySummary | None:
        return await self.inner.get_daily_summary(day, today=today)


def lookup_over(
    boe: object, kept: Store | None = None, *, holder: StoreHolder | None = None
) -> tuple[GazetteLookup, StoreHolder]:
    """A lookup for one call made at ``NOW``, over ``kept`` (or ``holder``)."""
    if holder is None:
        holder = StoreHolder(kept if kept is not None else MemoryGazetteStore())
    lookup = GazetteLookup(boe, holder, today=TODAY, fetched_at=NOW)  # type: ignore[arg-type]
    return lookup, holder


async def read_all(lookup: GazetteLookup, days: list[date]) -> list[DailySummary | None]:
    """Read ``days`` in this order, as a use case does: prepare, read each, finish."""
    await lookup.prepare(days)
    try:
        return [await lookup.get_daily_summary(day, today=TODAY) for day in days]
    finally:
        lookup.finish()


# --- where a day comes from ---------------------------------------------------------------------


async def test_a_day_in_the_http_cache_is_served_from_it_before_the_store() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(1), issue(ago(1), "stored"))
    boe = FakeBoe()
    boe.cache[ago(1)] = issue(ago(1), "cached")
    lookup, holder = lookup_over(boe, kept)

    assert await read_all(lookup, [ago(1)]) == [issue(ago(1), "cached")]
    await holder.flush()

    assert kept.reads == []  # the items were never read: the cache answered
    assert boe.requested == []
    await holder.aclose()


async def test_a_stored_day_is_served_without_a_request() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(3), issue(ago(3)))
    kept.seed(ago(2), None)
    boe = FakeBoe({ago(3): issue(ago(3), "boe"), ago(2): issue(ago(2), "boe")})
    lookup, holder = lookup_over(boe, kept)

    assert await read_all(lookup, [ago(3), ago(2)]) == [issue(ago(3)), None]
    await holder.flush()

    assert boe.requested == []
    assert kept.writes == []
    await holder.aclose()


async def test_a_day_neither_cached_nor_stored_comes_from_the_boe() -> None:
    boe = FakeBoe({ago(1): issue(ago(1))})
    lookup, holder = lookup_over(boe)

    assert await read_all(lookup, [ago(1)]) == [issue(ago(1))]

    assert boe.requested == [ago(1)]
    await holder.aclose()


async def test_a_remembered_absence_does_not_hide_a_stored_issue() -> None:
    # A 404 can be a temporary failure, an issue that was read is final: the issue wins.
    kept = MemoryGazetteStore()
    kept.seed(ago(10), issue(ago(10)))
    boe = FakeBoe()
    boe.cache[ago(10)] = None
    lookup, holder = lookup_over(boe, kept)

    assert await read_all(lookup, [ago(10)]) == [issue(ago(10))]
    await holder.flush()

    assert boe.requested == []
    assert kept.writes == []
    await holder.aclose()


# --- what is kept -------------------------------------------------------------------------------


async def test_a_past_day_read_from_the_boe_is_stored_at_the_call_start() -> None:
    kept = MemoryGazetteStore()
    lookup, holder = lookup_over(FakeBoe({ago(1): issue(ago(1))}), kept)

    await read_all(lookup, [ago(1)])
    await holder.flush()

    assert kept.writes == [Write(ago(1), issue(ago(1)), NOW, False)]
    await holder.aclose()


async def test_a_past_day_served_by_the_http_cache_is_stored_too() -> None:
    kept = MemoryGazetteStore()
    boe = FakeBoe()
    boe.cache[ago(2)] = issue(ago(2))
    lookup, holder = lookup_over(boe, kept)

    await read_all(lookup, [ago(2)])
    await holder.flush()

    assert boe.requested == []
    assert kept.writes == [Write(ago(2), issue(ago(2)), NOW, False)]
    await holder.aclose()


async def test_a_write_is_queued_as_soon_as_the_day_is_read() -> None:
    # Not at the end of the call: a call cancelled later keeps what it read.
    kept = MemoryGazetteStore()
    lookup, holder = lookup_over(FakeBoe({ago(1): issue(ago(1))}), kept)
    await lookup.prepare([ago(1)])

    await lookup.get_daily_summary(ago(1), today=TODAY)

    assert holder.pending == 1
    await holder.flush()
    assert [write.day for write in kept.writes] == [ago(1)]
    await holder.aclose()


async def test_a_day_already_stored_is_not_written_again() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(1), issue(ago(1)), last_read_at=EARLIER_TODAY)
    boe = FakeBoe()
    boe.cache[ago(1)] = issue(ago(1))
    lookup, holder = lookup_over(boe, kept)

    await read_all(lookup, [ago(1)])
    await holder.flush()

    assert kept.writes == []
    assert kept.touches == []
    await holder.aclose()


async def test_a_stored_absence_is_replaced_by_an_issue_the_cache_holds() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(9), None)
    boe = FakeBoe()
    boe.cache[ago(9)] = issue(ago(9))
    lookup, holder = lookup_over(boe, kept)

    assert await read_all(lookup, [ago(9)]) == [issue(ago(9))]
    await holder.flush()

    assert kept.writes == [Write(ago(9), issue(ago(9)), NOW, False)]
    await holder.aclose()


@pytest.mark.parametrize("found", [True, False])
async def test_today_is_never_stored(found: bool) -> None:
    kept = MemoryGazetteStore()
    lookup, holder = lookup_over(FakeBoe({TODAY: issue(TODAY) if found else None}), kept)

    await read_all(lookup, [TODAY])
    await holder.flush()

    assert kept.writes == []
    assert kept.presence == []  # today is never even looked for
    await holder.aclose()


@pytest.mark.parametrize(("days_ago", "stored"), [(1, False), (7, False), (8, True), (40, True)])
async def test_a_404_is_stored_only_once_it_is_more_than_a_week_old(
    days_ago: int, stored: bool
) -> None:
    kept = MemoryGazetteStore()
    day = ago(days_ago)
    lookup, holder = lookup_over(FakeBoe({day: None}), kept)

    assert await read_all(lookup, [day]) == [None]
    await holder.flush()

    # Stored as "no issue" only with ``keep_issue``: it must never replace an issue stored by
    # another call or process meanwhile.
    assert kept.writes == ([Write(day, None, NOW, True)] if stored else [])
    await holder.aclose()


async def test_a_failed_read_stores_nothing_and_propagates() -> None:
    kept = MemoryGazetteStore()
    lookup, holder = lookup_over(FakeBoe({ago(1): BoeUnavailableError("down")}), kept)
    await lookup.prepare([ago(1)])

    with pytest.raises(BoeUnavailableError):
        await lookup.get_daily_summary(ago(1), today=TODAY)
    lookup.finish()
    await holder.flush()

    assert kept.writes == []
    await holder.aclose()


# --- the last-read stamp ------------------------------------------------------------------------


async def test_stored_days_read_are_touched_once_at_the_end_whatever_served_them() -> None:
    kept = MemoryGazetteStore()
    for back in (1, 2, 3):
        kept.seed(ago(back), issue(ago(back)), last_read_at=YESTERDAY_MORNING)
    boe = FakeBoe()
    boe.cache[ago(2)] = issue(ago(2))  # served by the HTTP cache: still a read of a stored day
    lookup, holder = lookup_over(boe, kept)
    await lookup.prepare([ago(1), ago(2), ago(3)])

    for day in (ago(1), ago(2), ago(3)):
        await lookup.get_daily_summary(day, today=TODAY)
    await holder.flush()
    assert kept.touches == []  # nothing before the end of the call

    lookup.finish()
    await holder.flush()

    assert kept.touches == [([ago(3), ago(2), ago(1)], NOW)]
    await holder.aclose()


async def test_a_day_read_earlier_today_is_not_touched_again() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(1), issue(ago(1)), last_read_at=EARLIER_TODAY)
    kept.seed(ago(2), issue(ago(2)), last_read_at=MADRID_MIDNIGHT)
    kept.seed(ago(3), issue(ago(3)), last_read_at=YESTERDAY_MORNING)
    lookup, holder = lookup_over(FakeBoe(), kept)

    await read_all(lookup, [ago(1), ago(2), ago(3)])
    await holder.flush()

    assert kept.touches == [([ago(3)], NOW)]
    await holder.aclose()


async def test_no_touch_is_queued_when_no_stored_day_needs_one() -> None:
    kept = MemoryGazetteStore()
    lookup, holder = lookup_over(FakeBoe({ago(1): issue(ago(1))}), kept)

    await read_all(lookup, [ago(1)])  # written now: its stamp is already today's
    await holder.flush()

    assert kept.touches == []
    await holder.aclose()


async def test_two_calls_before_the_first_touch_lands_touch_once() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    holder = StoreHolder(kept)

    for _ in range(2):
        lookup, _ = lookup_over(FakeBoe(), holder=holder)
        await read_all(lookup, [ago(1)])
    await holder.flush()

    assert kept.touches == [([ago(1)], NOW)]
    await holder.aclose()


async def test_a_switched_store_is_touched_on_its_own_account() -> None:
    first, second = MemoryGazetteStore(), MemoryGazetteStore()
    for kept in (first, second):
        kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    holder = StoreHolder(first)
    lookup, _ = lookup_over(FakeBoe(), holder=holder)
    await read_all(lookup, [ago(1)])
    await holder.flush()

    holder.current = second
    lookup, _ = lookup_over(FakeBoe(), holder=holder)
    await read_all(lookup, [ago(1)])
    await holder.flush()

    assert (first.touches, second.touches) == ([([ago(1)], NOW)], [([ago(1)], NOW)])
    await holder.aclose()


# --- free days and chunks -----------------------------------------------------------------------


async def test_stored_and_cached_days_are_free_and_others_are_not() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(2), issue(ago(2)))
    boe = FakeBoe({ago(3): issue(ago(3))})
    boe.cache[ago(1)] = issue(ago(1))
    lookup, holder = lookup_over(boe, kept)
    await lookup.prepare([ago(1), ago(2), ago(3)])

    free = [await lookup.has_cached_summary(day, today=TODAY) for day in (ago(1), ago(2), ago(3))]

    assert free == [True, True, False]
    assert boe.requested == []
    lookup.finish()
    await holder.aclose()


async def test_a_stored_day_whose_items_cannot_be_read_is_not_free() -> None:
    # Presence says stored, the read finds nothing (busy, or the day no longer reads back): the
    # day would cost a request, so it must not be counted as free.
    kept = MemoryGazetteStore()
    kept.seed(ago(2), issue(ago(2)))
    lookup, holder = lookup_over(FakeBoe({ago(2): issue(ago(2))}), kept)
    await lookup.prepare([ago(2)])
    del kept.days[ago(2)]

    assert await lookup.has_cached_summary(ago(2), today=TODAY) is False
    lookup.finish()
    await holder.aclose()


async def test_many_days_take_one_presence_check_and_reads_a_chunk_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "GAZETTE_READ_CHUNK", 3)
    days = [ago(back) for back in range(1, 9)]  # newest first, as a scan reads
    kept = MemoryGazetteStore()
    for day in days:
        if day != ago(4):
            kept.seed(day, issue(day), last_read_at=EARLIER_TODAY)
    lookup, holder = lookup_over(FakeBoe({ago(4): issue(ago(4))}), kept)

    found = await read_all(lookup, days)

    assert found == [issue(day) for day in days]
    assert kept.presence == [sorted(days)]
    # The stored days in reading order, three at a time; ago(4) is not stored and is skipped.
    assert kept.reads == [
        sorted([ago(1), ago(2), ago(3)]),
        sorted([ago(5), ago(6), ago(7)]),
        [ago(8)],
    ]
    await holder.aclose()


async def test_only_one_chunk_of_items_is_held_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "GAZETTE_READ_CHUNK", 2)
    days = [ago(back) for back in range(1, 7)]
    kept = MemoryGazetteStore()
    for day in days:
        kept.seed(day, issue(day), last_read_at=EARLIER_TODAY)
    lookup, holder = lookup_over(FakeBoe(), kept)
    await lookup.prepare(days)

    held: list[int] = []
    for day in days:
        await lookup.get_daily_summary(day, today=TODAY)
        held.append(lookup.held_days)
    lookup.finish()

    assert max(held) <= 2
    await holder.aclose()


async def test_the_days_of_a_chunk_that_could_not_be_read_are_not_asked_again() -> None:
    class ReadsSkipped(MemoryGazetteStore):
        """Presence answers, but every read is skipped (the file got locked in between)."""

        async def read_gazette_days(self, days):  # type: ignore[no-untyped-def]
            await super().read_gazette_days(days)
            return {}

    kept = ReadsSkipped()
    days = [ago(1), ago(2), ago(3)]
    for day in days:
        kept.seed(day, issue(day))
    boe = FakeBoe({day: issue(day) for day in days})
    lookup, holder = lookup_over(boe, kept)

    assert await read_all(lookup, days) == [issue(day) for day in days]

    # One read for the chunk; its days then come from the BOE, not from one read each.
    assert kept.reads == [sorted(days)]
    assert boe.requested == days
    await holder.aclose()


async def test_a_stored_day_that_does_not_read_back_is_written_again() -> None:
    class OneBadRow(MemoryGazetteStore):
        """Reads leave ``ago(2)`` out, as the store does with a day that no longer reads back."""

        async def read_gazette_days(self, days):  # type: ignore[no-untyped-def]
            found = await super().read_gazette_days(days)
            found.pop(ago(2), None)
            return found

    kept = OneBadRow()
    days = [ago(1), ago(2), ago(3)]
    for day in days:
        kept.seed(day, issue(day))
    boe = FakeBoe({day: issue(day) for day in days})
    lookup, holder = lookup_over(boe, kept)

    assert await read_all(lookup, days) == [issue(day) for day in days]
    await holder.flush()

    assert boe.requested == [ago(2)]
    assert kept.writes == [Write(ago(2), issue(ago(2)), NOW, False)]
    await holder.aclose()


async def test_a_busy_presence_check_reads_no_items() -> None:
    kept = BusyGazetteStore()
    kept.seed(ago(1), issue(ago(1)))
    lookup, holder = lookup_over(FakeBoe({ago(1): issue(ago(1))}), kept)

    await read_all(lookup, [ago(1)])

    assert kept.reads == []
    await holder.aclose()


# --- a store that is off, busy, failing or hung -------------------------------------------------

DAYS = [ago(back) for back in range(0, 10)]


def mixed_boe() -> FakeBoe:
    """Ten days: issues, a Sunday 404 eight days ago, and today not yet out."""
    answers: dict[date, DailySummary | Exception | None] = {day: issue(day) for day in DAYS}
    answers[TODAY] = None
    answers[ago(8)] = None
    return FakeBoe(answers)


@pytest.mark.parametrize(
    "kept",
    [None, NullStore(), BusyGazetteStore(), RaisingGazetteStore()],
    ids=["no-holder", "off", "busy", "raising"],
)
async def test_without_a_working_store_the_days_are_what_the_boe_says(kept: Store | None) -> None:
    expected = await read_all(GazetteLookup(mixed_boe(), None, today=TODAY, fetched_at=NOW), DAYS)
    boe = mixed_boe()
    holder = StoreHolder(kept) if kept is not None else None
    lookup = GazetteLookup(boe, holder, today=TODAY, fetched_at=NOW)

    assert await read_all(lookup, DAYS) == expected
    assert boe.requested == DAYS
    if holder is not None:
        await holder.flush()
        await holder.aclose()


async def test_with_the_store_off_nothing_is_asked_of_it() -> None:
    boe = mixed_boe()
    lookup = GazetteLookup(boe, StoreHolder(NullStore()), today=TODAY, fetched_at=NOW)

    assert not lookup.reads
    await read_all(lookup, DAYS)
    lookup.finish()


async def test_a_raising_store_is_given_up_for_the_rest_of_the_call() -> None:
    kept = RaisingGazetteStore()
    lookup, holder = lookup_over(mixed_boe(), kept)

    await read_all(lookup, DAYS)

    assert len(kept.presence) == 1
    assert kept.reads == []
    await holder.aclose()


async def test_a_hung_store_costs_one_bounded_wait_and_is_given_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storework, "GAZETTE_READ_LIMIT", 0.05)
    kept = HangingGazetteStore()
    boe = mixed_boe()
    lookup, holder = lookup_over(boe, kept)

    found = await asyncio.wait_for(read_all(lookup, DAYS), timeout=2)

    assert len(found) == len(DAYS)
    assert boe.requested == DAYS
    assert len(kept.presence) == 1
    await holder.aclose()


# --- the forced re-read -------------------------------------------------------------------------


async def test_a_reread_replaces_the_stored_day_with_what_the_boe_says_now() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(2), issue(ago(2), "old"))
    boe = FakeBoe({ago(2): issue(ago(2), "new")})
    boe.cache[ago(2)] = issue(ago(2), "old")
    lookup, holder = lookup_over(boe, kept)

    reread = await lookup.reread(ago(2))
    lookup.finish()
    await holder.flush()

    assert (reread.summary, reread.kept) == (issue(ago(2), "new"), False)
    assert boe.requested == [ago(2)]
    assert kept.writes == [Write(ago(2), issue(ago(2), "new"), NOW, False)]
    assert boe.cache[ago(2)] == issue(ago(2), "new")
    await holder.aclose()


async def test_a_reread_that_finds_an_issue_replaces_a_stored_absence() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(9), None)
    lookup, holder = lookup_over(FakeBoe({ago(9): issue(ago(9))}), kept)

    reread = await lookup.reread(ago(9))
    await holder.flush()

    assert reread.summary == issue(ago(9))
    assert kept.writes == [Write(ago(9), issue(ago(9)), NOW, False)]
    await holder.aclose()


async def test_a_reread_of_today_is_never_stored() -> None:
    kept = MemoryGazetteStore()
    lookup, holder = lookup_over(FakeBoe({TODAY: issue(TODAY)}), kept)

    reread = await lookup.reread(TODAY)
    await holder.flush()

    assert reread.summary == issue(TODAY)
    assert kept.writes == []
    await holder.aclose()


async def test_a_reread_that_fails_raises_and_leaves_everything_as_it_was() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(2), issue(ago(2)))
    boe = FakeBoe({ago(2): BoeUnavailableError("down")})
    boe.cache[ago(2)] = issue(ago(2))
    lookup, holder = lookup_over(boe, kept)

    with pytest.raises(BoeUnavailableError):
        await lookup.reread(ago(2))
    lookup.finish()
    await holder.flush()

    assert kept.writes == []
    assert kept.days[ago(2)].summary == issue(ago(2))
    assert boe.cache[ago(2)] == issue(ago(2))
    assert boe.remembered == []
    await holder.aclose()


async def test_a_reread_answered_404_keeps_a_stored_issue_and_shows_it() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(10), issue(ago(10)), last_read_at=YESTERDAY_MORNING)
    boe = FakeBoe({ago(10): None})
    lookup, holder = lookup_over(boe, kept)

    reread = await lookup.reread(ago(10))
    lookup.finish()
    await holder.flush()

    assert (reread.summary, reread.kept) == (issue(ago(10)), True)
    assert boe.requested == [ago(10)]
    assert kept.writes == []
    assert boe.remembered == []  # the HTTP cache must not remember an absence over it either
    assert kept.touches == [([ago(10)], NOW)]  # it was read: its stamp moves
    await holder.aclose()


async def test_a_reread_answered_404_keeps_an_issue_the_http_cache_holds_and_stores_it() -> None:
    kept = MemoryGazetteStore()
    boe = FakeBoe({ago(10): None})
    boe.cache[ago(10)] = issue(ago(10))
    lookup, holder = lookup_over(boe, kept)

    reread = await lookup.reread(ago(10))
    await holder.flush()

    assert (reread.summary, reread.kept) == (issue(ago(10)), True)
    assert boe.cache[ago(10)] == issue(ago(10))
    assert boe.remembered == []
    assert kept.writes == [Write(ago(10), issue(ago(10)), NOW, False)]
    await holder.aclose()


@pytest.mark.parametrize(("days_ago", "stored"), [(3, False), (8, True)])
async def test_a_reread_answered_404_for_a_day_not_held_as_issued_follows_the_404_rule(
    days_ago: int, stored: bool
) -> None:
    day = ago(days_ago)
    kept = MemoryGazetteStore()
    boe = FakeBoe({day: None})
    lookup, holder = lookup_over(boe, kept)

    reread = await lookup.reread(day)
    await holder.flush()

    assert (reread.summary, reread.kept) == (None, False)
    assert boe.remembered == [day]
    assert kept.writes == ([Write(day, None, NOW, True)] if stored else [])
    await holder.aclose()


async def test_a_reread_works_with_the_store_off_and_only_bypasses_the_cache() -> None:
    boe = FakeBoe({ago(2): issue(ago(2), "new")})
    boe.cache[ago(2)] = issue(ago(2), "old")
    lookup = GazetteLookup(boe, StoreHolder(NullStore()), today=TODAY, fetched_at=NOW)

    reread = await lookup.reread(ago(2))

    assert reread.summary == issue(ago(2), "new")
    assert boe.cache[ago(2)] == issue(ago(2), "new")


async def test_a_reread_with_a_busy_store_never_erases_what_it_could_not_see() -> None:
    # The store could not say it holds an issue; the absence goes in with ``keep_issue``, so
    # the store's own transaction keeps an issue that is there after all.
    kept = BusyGazetteStore()
    boe = FakeBoe({ago(10): None})
    lookup, holder = lookup_over(boe, kept)

    reread = await lookup.reread(ago(10))
    await holder.flush()

    assert (reread.summary, reread.kept) == (None, False)
    assert [write.keep_issue for write in kept.writes] == [True]
    await holder.aclose()


async def test_a_client_without_the_forced_path_cannot_reread() -> None:
    lookup, holder = lookup_over(PlainBoe(FakeBoe()))

    with pytest.raises(TypeError):
        await lookup.reread(ago(1))
    await holder.aclose()


# --- cancellation and shutdown ------------------------------------------------------------------


async def test_a_cancelled_call_keeps_its_writes_and_its_touches() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(2), issue(ago(2)), last_read_at=YESTERDAY_MORNING)
    out = asyncio.Event()

    class SlowBoe(FakeBoe):
        async def get_daily_summary(self, day: date, *, today: date) -> DailySummary | None:
            if day == ago(3):
                out.set()
                await asyncio.Event().wait()  # the call is cancelled while this request is out
            return await super().get_daily_summary(day, today=today)

    boe = SlowBoe({ago(1): issue(ago(1)), ago(3): issue(ago(3))})
    lookup, holder = lookup_over(boe, kept)
    task = asyncio.create_task(read_all(lookup, [ago(1), ago(2), ago(3)]))
    await asyncio.wait_for(out.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await holder.flush()

    assert [write.day for write in kept.writes] == [ago(1)]
    assert kept.touches == [([ago(2)], NOW)]
    await holder.aclose()


async def test_shutdown_lets_queued_gazette_writes_land_within_the_grace() -> None:
    kept = MemoryGazetteStore()
    lookup, holder = lookup_over(FakeBoe({day: issue(day) for day in DAYS[1:]}), kept)

    await read_all(lookup, DAYS[1:])
    await holder.aclose()

    assert sorted(kept.days) == sorted(DAYS[1:])
    assert holder.pending == 0


async def test_nothing_is_queued_after_shutdown() -> None:
    kept = MemoryGazetteStore()
    lookup, holder = lookup_over(FakeBoe({ago(1): issue(ago(1))}), kept)
    await holder.aclose()

    await read_all(lookup, [ago(1)])

    assert holder.pending == 0
    assert kept.writes == []


# --- the memo of days read today, and the bounded flush ---------------------------------------


async def test_forgetting_the_reads_lets_a_day_stored_again_be_touched_again() -> None:
    # What ``store_settings`` does after a deletion: a day the memo holds as stamped today may
    # have been deleted, and when it is stored again with an old stamp it must be stamped again.
    kept = MemoryGazetteStore()
    kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    holder = StoreHolder(kept)
    lookup, _ = lookup_over(FakeBoe(), holder=holder)
    await read_all(lookup, [ago(1)])
    await holder.flush()
    assert holder.read_today(ago(1), TODAY)

    del kept.days[ago(1)]
    holder.forget_reads()
    kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    lookup, _ = lookup_over(FakeBoe(), holder=holder)
    await read_all(lookup, [ago(1)])
    await holder.flush()

    assert kept.touches == [([ago(1)], NOW), ([ago(1)], NOW)]
    await holder.aclose()


async def test_forgetting_the_reads_keeps_the_law_memo_and_the_queue() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    holder = StoreHolder(kept)
    holder.touch_gazette_days_later([ago(1)], NOW, today=TODAY)

    holder.forget_reads()

    assert not holder.read_today(ago(1), TODAY)
    assert holder.pending == 1  # queued work is not dropped
    await holder.flush()
    assert kept.touches == [([ago(1)], NOW)]
    await holder.aclose()


async def test_a_bounded_flush_says_whether_everything_queued_landed() -> None:
    kept = MemoryGazetteStore()
    gate = asyncio.Event()
    real_touch = kept.touch_gazette_days

    async def held_touch(days: object, read_at: datetime) -> bool:
        await gate.wait()
        return await real_touch(days, read_at)  # type: ignore[arg-type]

    kept.touch_gazette_days = held_touch  # type: ignore[method-assign]
    holder = StoreHolder(kept)
    assert await holder.flush_within(0.01) is True  # nothing queued

    holder.touch_gazette_days_later([ago(1)], NOW, today=TODAY)
    assert await holder.flush_within(0.01) is False
    assert holder.pending == 1  # still queued: a bounded flush drops nothing

    gate.set()
    assert await holder.flush_within(1.0) is True
    assert holder.pending == 0
    await holder.aclose()


# --- a stamp the store did not take -------------------------------------------------------------


class RefusingGazetteStore(MemoryGazetteStore):
    """Refuses (``False``) or fails (raises) its first ``refusals`` writes and touches.

    A refusal is what the DuckDB store answers on a lock timeout or during its cooldown after
    repeated ones; a failure breaks the store's promise never to raise. While ``gate`` is set to
    an event, every touch waits for it first, so that a test can hold one in the worker.
    """

    def __init__(self, refusals: int = 1, *, raises: bool = False) -> None:
        super().__init__()
        self.refusals = refusals
        self.raises = raises
        self.gate: asyncio.Event | None = None

    def _refuse(self) -> bool:
        """Use up one refusal: ``False`` (not done), or raise when the store fails."""
        self.refusals -= 1
        if self.raises:
            raise RuntimeError("broken store")
        return False

    async def write_gazette_day(
        self,
        day: date,
        summary: DailySummary | None,
        *,
        fetched_at: datetime,
        keep_issue: bool = False,
    ) -> bool:
        if self.refusals > 0:
            self.writes.append(Write(day, summary, fetched_at, keep_issue))
            return self._refuse()
        return await super().write_gazette_day(
            day, summary, fetched_at=fetched_at, keep_issue=keep_issue
        )

    async def touch_gazette_days(self, days: Collection[date], read_at: datetime) -> bool:
        if self.gate is not None:
            await self.gate.wait()
        if self.refusals > 0:
            self.touches.append((sorted(set(days)), read_at))
            return self._refuse()
        return await super().touch_gazette_days(days, read_at)


async def read_at(holder: StoreHolder, days: list[date], when: datetime, today: date) -> None:
    """One call that reads ``days`` at ``when`` on the Madrid day ``today``, through ``holder``."""
    lookup = GazetteLookup(FakeBoe(), holder, today=today, fetched_at=when)  # type: ignore[arg-type]
    await lookup.prepare(days)
    try:
        for day in days:
            await lookup.get_daily_summary(day, today=today)
    finally:
        lookup.finish()


@pytest.mark.parametrize("raises", [False, True])
async def test_a_touch_the_store_did_not_take_is_retried_by_the_next_read_that_day(
    raises: bool,
) -> None:
    kept = RefusingGazetteStore(raises=raises)
    kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    holder = StoreHolder(kept)

    await read_at(holder, [ago(1)], EARLIER_TODAY, TODAY)
    await holder.flush()
    assert kept.days[ago(1)].last_read_at == YESTERDAY_MORNING
    assert not holder.read_today(ago(1), TODAY)

    await read_at(holder, [ago(1)], NOW, TODAY)
    await holder.flush()

    assert kept.touches == [([ago(1)], EARLIER_TODAY), ([ago(1)], NOW)]
    assert kept.days[ago(1)].last_read_at == NOW
    assert holder.read_today(ago(1), TODAY)
    await holder.aclose()


async def test_a_touch_dropped_on_a_full_queue_is_retried_by_the_next_read_that_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storework, "MAX_PENDING_WRITES", 1)
    kept = RefusingGazetteStore(refusals=0)
    for back in (1, 2, 3):
        kept.seed(ago(back), issue(ago(back)), last_read_at=YESTERDAY_MORNING)
    kept.gate = asyncio.Event()
    holder = StoreHolder(kept)

    await read_at(holder, [ago(1)], NOW, TODAY)
    await asyncio.sleep(0)  # the worker takes this touch and waits in it
    await read_at(holder, [ago(2)], NOW, TODAY)  # fills the queue
    await read_at(holder, [ago(3)], NOW, TODAY)  # dropped: no room

    assert not holder.read_today(ago(3), TODAY)
    kept.gate.set()
    await holder.flush()
    await read_at(holder, [ago(3)], NOW, TODAY)
    await holder.flush()

    assert [days for days, _ in kept.touches] == [[ago(1)], [ago(2)], [ago(3)]]
    assert kept.days[ago(3)].last_read_at == NOW
    await holder.aclose()


async def test_a_write_the_store_did_not_take_leaves_the_day_unmarked() -> None:
    kept = RefusingGazetteStore()
    holder = StoreHolder(kept)

    lookup = GazetteLookup(FakeBoe({ago(1): issue(ago(1))}), holder, today=TODAY, fetched_at=NOW)  # type: ignore[arg-type]
    await read_all(lookup, [ago(1)])
    await holder.flush()
    assert ago(1) not in kept.days
    assert not holder.read_today(ago(1), TODAY)

    # Another process stores the day meanwhile, last read long ago; reading it today stamps it.
    kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    await read_at(holder, [ago(1)], NOW, TODAY)
    await holder.flush()

    assert kept.touches == [([ago(1)], NOW)]
    await holder.aclose()


async def test_reads_while_a_touch_is_queued_add_none_and_a_refusal_lets_one_more_in() -> None:
    kept = RefusingGazetteStore()
    kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    kept.gate = asyncio.Event()
    holder = StoreHolder(kept)

    for _ in range(3):
        await read_at(holder, [ago(1)], NOW, TODAY)
    assert holder.pending == 1  # the first call's touch, held; the others queued nothing

    kept.gate.set()
    await holder.flush()  # refused
    for _ in range(3):
        await read_at(holder, [ago(1)], NOW, TODAY)
    await holder.flush()

    assert kept.touches == [([ago(1)], NOW), ([ago(1)], NOW)]
    assert kept.days[ago(1)].last_read_at == NOW
    await holder.aclose()


async def test_a_day_read_today_after_a_refused_touch_is_not_deleted_as_unread(
    tmp_path: Path,
) -> None:
    kept = RefusingGazetteStore()
    kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    holder = StoreHolder(kept)
    switch = StoreSwitch(Settings(store_dir=tmp_path / "store"), holder, remembered=None)

    for when in (EARLIER_TODAY, NOW):
        await read_at(holder, [ago(1)], when, TODAY)
        await holder.flush()
    preview = await store_settings(
        switch, None, delete_gazette_read_before=TODAY, confirm=False, now=NOW
    )
    deleted = await store_settings(
        switch, None, delete_gazette_read_before=TODAY, confirm=True, now=NOW
    )

    assert preview.gazette_deletion is not None and preview.gazette_deletion.days == 0
    assert deleted.gazette_deletion is not None and deleted.gazette_deletion.days == 0
    assert ago(1) in kept.days
    await holder.aclose()


async def test_a_call_of_an_earlier_day_finishing_late_does_not_reset_the_memo() -> None:
    kept = MemoryGazetteStore()
    for back in (1, 2):
        kept.seed(ago(back), issue(ago(back)), last_read_at=YESTERDAY_MORNING - timedelta(days=1))
    holder = StoreHolder(kept)

    await read_at(holder, [ago(1)], NOW, TODAY)
    # A call that began yesterday (Madrid) and finishes only now.
    await read_at(holder, [ago(2)], YESTERDAY_MORNING, TODAY - timedelta(days=1))
    await holder.flush()
    await read_at(holder, [ago(1)], NOW, TODAY)
    await holder.flush()

    assert holder.read_today(ago(1), TODAY)
    assert kept.touches == [([ago(1)], NOW), ([ago(2)], YESTERDAY_MORNING)]
    await holder.aclose()


async def test_a_refusal_after_the_memo_started_afresh_leaves_the_new_marks_alone() -> None:
    kept = RefusingGazetteStore()
    kept.seed(ago(1), issue(ago(1)), last_read_at=YESTERDAY_MORNING)
    kept.gate = asyncio.Event()
    holder = StoreHolder(kept)
    holder.touch_gazette_days_later([ago(1)], NOW, today=TODAY)
    await asyncio.sleep(0)  # the worker holds this touch

    holder.forget_reads()  # as after a deletion
    holder.touch_gazette_days_later([ago(1)], NOW, today=TODAY)
    kept.gate.set()
    await holder.flush()

    # The first touch was refused, the second landed: the day is stamped today, and marked.
    assert len(kept.touches) == 2
    assert kept.days[ago(1)].last_read_at == NOW
    assert holder.read_today(ago(1), TODAY)
    await holder.aclose()


# --- the bound on queued gazette days -----------------------------------------------------------


class HeldWritesStore(MemoryGazetteStore):
    """Every gazette write waits for ``gate`` first, as behind a slow or locked file."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def write_gazette_day(
        self,
        day: date,
        summary: DailySummary | None,
        *,
        fetched_at: datetime,
        keep_issue: bool = False,
    ) -> bool:
        await self.gate.wait()
        return await super().write_gazette_day(
            day, summary, fetched_at=fetched_at, keep_issue=keep_issue
        )


async def test_day_writes_beyond_the_bound_are_dropped_and_written_at_the_next_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storework, "MAX_PENDING_GAZETTE_DAYS", 3)
    kept = HeldWritesStore()
    days = [ago(back) for back in range(1, 7)]
    boe = FakeBoe({day: issue(day) for day in days})
    holder = StoreHolder(kept)

    lookup = GazetteLookup(boe, holder, today=TODAY, fetched_at=NOW)  # type: ignore[arg-type]
    shown = await read_all(lookup, days)

    assert shown == [issue(day) for day in days]  # the result never depends on the store
    assert holder.pending == 3
    # The days not queued are not taken for stamped today either.
    assert [holder.read_today(day, TODAY) for day in days] == [True] * 3 + [False] * 3
    kept.gate.set()
    await holder.flush()
    assert sorted(kept.days) == sorted(days[:3])

    lookup = GazetteLookup(boe, holder, today=TODAY, fetched_at=NOW)  # type: ignore[arg-type]
    await read_all(lookup, days)
    await holder.flush()

    assert sorted(kept.days) == sorted(days)
    assert boe.requested.count(days[-1]) == 1  # the second read came from the HTTP cache
    await holder.aclose()


async def test_the_bound_on_day_writes_leaves_touches_and_other_writes_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storework, "MAX_PENDING_GAZETTE_DAYS", 1)
    kept = HeldWritesStore()
    kept.seed(ago(5), issue(ago(5)), last_read_at=YESTERDAY_MORNING)
    holder = StoreHolder(kept)

    holder.write_gazette_day_later(ago(1), issue(ago(1)), fetched_at=NOW, today=TODAY)
    holder.touch_gazette_days_later([ago(5)], NOW, today=TODAY)
    holder.write_analysis_later("BOE-A-2015-10566", NOW, LawAnalysis(), fetched_at=NOW)

    assert holder.pending == 3
    kept.gate.set()
    await holder.flush()
    assert kept.touches == [([ago(5)], NOW)]
    # Drained, the bound admits a day again.
    holder.write_gazette_day_later(ago(2), issue(ago(2)), fetched_at=NOW, today=TODAY)
    await holder.flush()
    assert sorted(kept.days) == [ago(5), ago(2), ago(1)]
    await holder.aclose()


async def test_day_writes_dropped_at_shutdown_free_their_places(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storework, "MAX_PENDING_GAZETTE_DAYS", 2)
    monkeypatch.setattr(storework, "SHUTDOWN_GRACE", 0.01)
    kept = HeldWritesStore()
    holder = StoreHolder(kept)
    # The worker takes the first and waits in it; the second is still in the queue at shutdown.
    holder.write_gazette_day_later(ago(1), issue(ago(1)), fetched_at=NOW, today=TODAY)
    holder.write_gazette_day_later(ago(2), issue(ago(2)), fetched_at=NOW, today=TODAY)
    assert holder.pending_gazette_days == 2

    await holder.aclose()

    assert holder.pending == 0
    assert holder.pending_gazette_days == 0


async def test_the_write_of_a_forced_reread_is_never_dropped_by_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A later normal read would not repeat it: the HTTP cache then serves the new copy, and a
    # stored day with an issue is only touched, so the old copy would stay stored.
    monkeypatch.setattr(storework, "MAX_PENDING_GAZETTE_DAYS", 1)
    kept = HeldWritesStore()
    kept.seed(ago(2), issue(ago(2), "old"))
    boe = FakeBoe({ago(2): issue(ago(2), "new")})
    lookup, holder = lookup_over(boe, kept)
    holder.write_gazette_day_later(ago(1), issue(ago(1)), fetched_at=NOW, today=TODAY)

    await lookup.reread(ago(2))
    lookup.finish()
    kept.gate.set()
    await holder.flush()

    assert kept.days[ago(2)].summary == issue(ago(2), "new")
    await holder.aclose()


# --- a copy the client does not call final ------------------------------------------------------


class ProvisionalBoe(FakeBoe):
    """A ``FakeBoe`` whose every answer was made before its day ended: never final.

    Like the real client, it does not cache such a copy as the day's, but it may still say a day
    is cached (``claimed``) when the entry expires between the presence check and the read.
    """

    def __init__(self, days: dict[date, DailySummary | Exception | None]) -> None:
        super().__init__(days)
        self.claimed: set[date] = set()

    async def has_cached_summary(self, day: date, *, today: date) -> bool:
        return day in self.claimed or await super().has_cached_summary(day, today=today)

    async def fetch_daily_summary(self, day: date, *, today: date) -> FetchedSummary:
        return FetchedSummary(self._ask(day), final=False)

    async def reread_daily_summary(self, day: date, *, today: date) -> SummaryReread:
        return SummaryReread(self._ask(day), final=False)


@pytest.mark.parametrize("claimed", [False, True])
async def test_a_summary_that_is_not_final_is_shown_but_not_stored(claimed: bool) -> None:
    kept = MemoryGazetteStore()
    boe = ProvisionalBoe({ago(1): issue(ago(1))})
    if claimed:
        boe.claimed.add(ago(1))
    lookup, holder = lookup_over(boe, kept)

    found = await read_all(lookup, [ago(1)])
    await holder.flush()

    assert found == [issue(ago(1))]
    assert boe.requested == [ago(1)]
    assert kept.writes == []
    assert kept.touches == []
    await holder.aclose()


async def test_a_reread_that_is_not_final_is_shown_but_leaves_the_stored_day() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(1), issue(ago(1), "old"))
    boe = ProvisionalBoe({ago(1): issue(ago(1), "new")})
    lookup, holder = lookup_over(boe, kept)

    reread = await lookup.reread(ago(1))
    lookup.finish()
    await holder.flush()

    assert (reread.summary, reread.kept) == (issue(ago(1), "new"), False)
    assert kept.writes == []
    assert kept.days[ago(1)].summary == issue(ago(1), "old")
    await holder.aclose()
