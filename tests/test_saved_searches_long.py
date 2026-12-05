"""Tests of ``check_saved_searches`` over long ranges and under the cap on requests per call.

With the store on, ``since`` may go back 366 days (90 with it off); the default window stays 31
days. Like a scan, a check requests at most ``gazette.MAX_REQUESTED_DAYS`` (31) days that are
neither in the HTTP cache nor in the store, and a later call continues. The cap can only stop a
check without ``since`` when it is lowered (the default window is 31 days), so the bookkeeping
tests lower it: whatever stops the reading, a check marks as seen only what it read and showed,
and over the calls every item is delivered exactly once. The fakes are ``test_saved_searches``'s;
the store is the in-memory one. Nothing sleeps, reads the real clock or touches the network.
"""

from __future__ import annotations

import asyncio
import itertools
from collections import Counter
from collections.abc import AsyncIterator, Collection
from datetime import date
from typing import Any

import pytest

from boe_insights_mcp import gazette, saved_searches, store
from boe_insights_mcp.models import DailySummary
from boe_insights_mcp.searchstore import SavedSearchStore
from boe_insights_mcp.store import NullStore, StoredGazetteDay
from boe_insights_mcp.storework import StoreHolder
from tests.gazette_stores import MemoryGazetteStore
from tests.test_saved_searches import NOW, OWNER, TODAY, FakeBoe, ago, ids, item, seed_gazette
from tests.test_saved_searches import summary as day_of


@pytest.fixture
async def searches() -> AsyncIterator[SavedSearchStore]:
    """A real in-memory saved-search store."""
    opened = SavedSearchStore(None)
    yield opened
    await opened.close()


async def check(
    searches: SavedSearchStore, fake: FakeBoe, **kwargs: Any
) -> saved_searches.CheckSearchesResult:
    """``check_saved_searches`` as the local owner at the fixed clock."""
    options: dict[str, Any] = {"now": NOW, "today": TODAY, "clock": fake.clock}
    options.update(kwargs)
    return await saved_searches.check_saved_searches(searches, fake, OWNER, **options)


def housing(days: Collection[date], per_day: int = 2) -> dict[date, Any]:
    """``per_day`` matching items and one other on each of ``days``."""
    return {
        day: day_of(
            day,
            *(item(f"V{n}-{day.isoformat()}", "Ley de vivienda") for n in range(per_day)),
            item(f"O-{day.isoformat()}", "Becas"),
        )
        for day in days
    }


# --- how far back since may go --------------------------------------------------------------------


def test_the_limits() -> None:
    assert saved_searches.MAX_SINCE_DAYS == 90
    assert saved_searches.MAX_STORE_SINCE_DAYS == 366
    assert saved_searches.DEFAULT_CHECK_DAYS == 31


async def test_since_366_days_back_is_accepted_with_the_store_on_and_367_is_not(
    searches: SavedSearchStore,
) -> None:
    await seed_gazette(searches, checked_through=TODAY)
    holder = StoreHolder(MemoryGazetteStore())
    fake = FakeBoe()

    accepted = await check(searches, fake, since=ago(366), data_store=holder)
    with pytest.raises(ValueError) as refused:
        await check(searches, fake, since=ago(367), data_store=holder)

    assert accepted.results[0].from_date == ago(366)
    assert str(refused.value) == "since may be at most 366 days back"
    await holder.aclose()


@pytest.mark.parametrize(
    "off",
    [
        None,
        StoreHolder(NullStore()),
        StoreHolder(NullStore(reason="the duckdb extra is not installed")),
    ],
    ids=["no holder", "store off", "duckdb missing"],
)
async def test_since_91_days_back_is_refused_with_the_store_off(
    searches: SavedSearchStore, off: StoreHolder | None
) -> None:
    await seed_gazette(searches, checked_through=TODAY)
    fake = FakeBoe()

    accepted = await check(searches, fake, since=ago(90), data_store=off)
    with pytest.raises(ValueError) as refused:
        await check(searches, fake, since=ago(91), data_store=off)
    with pytest.raises(ValueError) as refused_locally:
        await check(searches, fake, since=ago(91), data_store=off, store_tool=True)

    assert accepted.results[0].from_date == ago(90)
    assert str(refused.value) == "since may be at most 90 days back (366 with the store on)"
    assert str(refused_locally.value) == (
        "since may be at most 90 days back (366 with the store on; see store_settings)"
    )


async def test_the_default_window_stays_31_days_with_the_store_on(
    searches: SavedSearchStore,
) -> None:
    await seed_gazette(searches, checked_through=ago(100))
    holder = StoreHolder(MemoryGazetteStore())
    fake = FakeBoe()

    result = await check(searches, fake, data_store=holder)

    note = result.results[0].note or ""
    assert result.results[0].from_date == ago(30)
    assert "Only the last 31 days were checked; 69 earlier days were skipped." in note
    assert "Pass since to read up to 366 days back." in note
    await holder.aclose()


# --- a long since check ---------------------------------------------------------------------------


async def test_a_long_since_check_requests_31_days_a_call_marks_nothing_and_finishes(
    searches: SavedSearchStore,
) -> None:
    seed = await seed_gazette(searches, checked_through=ago(1))
    days = [ago(back) for back in range(100, -1, -1)]  # oldest first: 101 days
    fake = FakeBoe(days=housing(days))
    holder = StoreHolder(MemoryGazetteStore())

    first = await check(searches, fake, since=ago(100), data_store=holder)

    assert fake.requested_days == days[:31]
    gazette_check = first.results[0]
    assert (first.complete, gazette_check.status) == (False, "partial")
    assert (gazette_check.from_date, gazette_check.to_date) == (ago(100), ago(70))
    assert gazette_check.days_pending == 70
    assert await searches.get(OWNER, "vivienda") == seed

    calls = [first]
    while not calls[-1].complete:
        assert len(calls) < 10
        before = len(fake.requested_days)
        calls.append(await check(searches, fake, since=ago(100), data_store=holder))
        assert len(fake.requested_days) - before <= 31
    final = calls[-1]

    assert fake.requested_days == days  # each day once, oldest first
    assert await searches.get(OWNER, "vivienda") == seed  # since never marks anything
    reference_fake = FakeBoe(days=housing(days))
    reference_fake.cached_days = set(days)
    reference = await check(
        searches, reference_fake, since=ago(100), data_store=StoreHolder(MemoryGazetteStore())
    )
    assert final == reference
    assert final.results[0].matched == 202
    await holder.aclose()


async def test_a_since_check_points_to_a_scan_of_366_days_with_the_store_on(
    searches: SavedSearchStore,
) -> None:
    await seed_gazette(searches, checked_through=TODAY)
    days = [ago(back) for back in range(5)]
    holder = StoreHolder(MemoryGazetteStore())

    result = await check(
        searches, FakeBoe(days=housing(days)), since=ago(4), limit=3, data_store=holder
    )

    assert result.results[0].note == (
        "Showing 3 of 10; scan_gazette with the same filters lists them all "
        "(at most 366 days per call)."
    )
    await holder.aclose()


# --- the bookkeeping when the cap stops a check ---------------------------------------------------


@pytest.mark.parametrize("limit", [1, 3, 50])
async def test_a_check_stopped_by_the_cap_marks_only_what_it_read_and_showed(
    searches: SavedSearchStore, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    monkeypatch.setattr(gazette, "MAX_REQUESTED_DAYS", 3)
    await seed_gazette(searches, checked_through=ago(10))
    days = [ago(back) for back in range(9, -1, -1)]  # oldest first, today last
    published = housing(days)
    # A recent weekday without an issue (Monday 16 November) keeps the bookmark from passing it;
    # the days after it must still be delivered once, through what is remembered for them.
    published[ago(5)] = None
    fake = FakeBoe(days=published)
    delivered: Counter[str] = Counter()
    read: set[date] = set()
    complete = False

    for _ in range(40):
        before = len(fake.requested_days)
        result = await check(searches, fake, limit=limit)
        assert len(fake.requested_days) - before <= 3
        read |= set(fake.requested_days)
        delivered.update(ids(result.results[0]))
        row = await searches.get(OWNER, "vivienda")
        # Never past what was read, and nothing remembered for a day not read yet.
        assert row.checked_through is not None
        assert row.checked_through <= max(read)
        assert set(row.seen_items) <= read
        complete = result.complete
        if complete:
            break

    expected = {
        one.identifier
        for found in published.values()
        if isinstance(found, DailySummary)
        for one in found.items
        if "vivienda" in one.title
    }
    assert complete
    assert set(delivered) == expected
    assert all(count == 1 for count in delivered.values()), delivered
    assert (await searches.get(OWNER, "vivienda")).checked_through == ago(6)


async def test_a_check_stopped_by_the_cap_says_so_and_the_next_call_continues(
    searches: SavedSearchStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gazette, "MAX_REQUESTED_DAYS", 3)
    await seed_gazette(searches, checked_through=ago(8))
    days = [ago(back) for back in range(7, 0, -1)]  # seven past days, oldest first
    fake = FakeBoe(days=housing(days, per_day=1))

    first = await check(searches, fake)

    assert fake.requested_days == days[:3]
    gazette_check = first.results[0]
    assert (first.complete, gazette_check.status, gazette_check.days_pending) == (
        False,
        "partial",
        5,  # four past days and today
    )
    assert ids(gazette_check) == [f"V0-{day.isoformat()}" for day in days[:3]]
    assert (await searches.get(OWNER, "vivienda")).checked_through == days[2]
    assert first.note == "0 of 1 saved searches fully checked. Call again to continue."


# --- a store that fails part-way ------------------------------------------------------------------


class FailsOnSecondRead(MemoryGazetteStore):
    """Answers the presence check and the first read, then raises (against its promise)."""

    async def read_gazette_days(self, days: Collection[date]) -> dict[date, StoredGazetteDay]:
        if self.reads:
            self.reads.append(sorted(set(days)))
            raise RuntimeError("broken store")
        return await super().read_gazette_days(days)


async def test_a_store_that_fails_part_way_ends_the_check_cleanly(
    searches: SavedSearchStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "GAZETTE_READ_CHUNK", 5)
    seed = await seed_gazette(searches, checked_through=TODAY)
    days = [ago(back) for back in range(60, 0, -1)]  # oldest first
    published = housing(days, per_day=1)
    kept = FailsOnSecondRead()
    for day, found in published.items():
        kept.seed(day, found)
    fake = FakeBoe(days=published)
    holder = StoreHolder(kept)

    result = await check(searches, fake, since=ago(60), data_store=holder)

    # Five days from the store; then the store is left alone and 31 days come from the BOE.
    assert fake.requested_days == days[5:36]
    gazette_check = result.results[0]
    assert (result.complete, gazette_check.status) == (False, "partial")
    assert (gazette_check.matched, gazette_check.days_pending) == (36, 25)
    assert await searches.get(OWNER, "vivienda") == seed
    await holder.aclose()


# --- the event loop -------------------------------------------------------------------------------


async def test_a_check_of_days_in_memory_lets_other_tasks_run_between_days(
    searches: SavedSearchStore,
) -> None:
    await seed_gazette(searches, checked_through=TODAY)
    days = [ago(back) for back in range(30, -1, -1)]
    fake = FakeBoe(days=housing(days))
    fake.cached_days = set(days)  # every day a cache hit, which never suspends
    ticks = 0
    stop = False
    seen: list[int] = []

    async def other() -> None:
        nonlocal ticks
        while not stop:
            ticks += 1
            await asyncio.sleep(0)

    async def progress(done: float, total: float | None, message: str | None) -> None:
        seen.append(ticks)

    task = asyncio.create_task(other())
    await asyncio.sleep(0)
    result = await check(searches, fake, since=ago(30), progress=progress)
    stop = True
    await task

    assert result.results[0].matched == 62
    assert len(seen) == 31  # one report per day
    # The other task ran between every two days: the loop yielded once a day at least.
    assert all(later > earlier for earlier, later in itertools.pairwise(seen))


async def test_items_of_the_same_day_are_shown_in_document_order_up_to_the_limit(
    searches: SavedSearchStore,
) -> None:
    await seed_gazette(searches, checked_through=ago(3))
    days = [ago(2), ago(1)]
    published: dict[date, Any] = {
        ago(2): day_of(ago(2), *(item(f"A{n}", "Vivienda") for n in (3, 1, 2))),
        ago(1): day_of(ago(1), item("B1", "Vivienda"), item("B0", "Otra")),
    }
    fake = FakeBoe(days=published)

    first = await check(searches, fake, limit=2)
    second = await check(searches, fake, limit=2)

    assert ids(first.results[0]) == ["A3", "A1"]
    assert ids(second.results[0]) == ["A2", "B1"]
    assert fake.requested_days[:2] == days
