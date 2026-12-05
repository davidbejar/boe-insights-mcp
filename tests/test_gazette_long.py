"""Tests of ``gazette.scan_gazette`` over long ranges, which only a call with the store on may ask.

With the store on, a scan covers up to 366 days; days in the HTTP cache or the store are free and
at most ``gazette.MAX_REQUESTED_DAYS`` (31) others are requested from the BOE per call, so a long
range is finished by repeating the call. With the store off the range stays at 31 days. The page
and the counts are built without holding every match, and the loop yields to the event loop once
per day. The client is ``test_gazette``'s fake (a request costs fake seconds and never suspends);
the store is the in-memory one. Nothing sleeps, reads the real clock or touches the network.
"""

from __future__ import annotations

import asyncio
import itertools
from collections import Counter
from collections.abc import Collection
from datetime import UTC, date, datetime

import pytest

from boe_insights_mcp import gazette, store
from boe_insights_mcp.models import DailySummary
from boe_insights_mcp.schemas import DayMatches, ScannedEntry
from boe_insights_mcp.store import NullStore, StoredGazetteDay
from boe_insights_mcp.storework import StoreHolder
from tests.gazette_stores import MemoryGazetteStore, RaisingGazetteStore
from tests.test_gazette import NOW, TODAY, FakeSummaries, ago, item, summary

OFF_NOTE = "the range may not exceed 31 days (366 with the store on)"
OFF_NOTE_LOCAL = "the range may not exceed 31 days (366 with the store on; see store_settings)"


def laws(days: Collection[date]) -> dict[date, DailySummary | Exception | None]:
    """One matching law and one other item on each of ``days``."""
    return {
        day: summary(
            day,
            item(f"L-{day.isoformat()}", "Ley de prueba"),
            item(f"O-{day.isoformat()}", "Anuncio de otra cosa"),
        )
        for day in days
    }


async def scan(fake: FakeSummaries, **kwargs: object) -> gazette.ScanGazetteResult:
    """``scan_gazette`` for the word "ley" at the fixed clock of ``test_gazette``."""
    options: dict[str, object] = {"now": NOW, "today": TODAY, "clock": fake.clock, "words": "ley"}
    options.update(kwargs)
    return await gazette.scan_gazette(fake, **options)  # type: ignore[arg-type]


@pytest.fixture
async def holder() -> StoreHolder:
    """A holder over an empty in-memory store that is on."""
    return StoreHolder(MemoryGazetteStore())


# --- how long a range may be ----------------------------------------------------------------------


def test_the_limits() -> None:
    assert gazette.MAX_SCAN_DAYS == 31
    assert gazette.MAX_STORE_SCAN_DAYS == 366
    assert gazette.MAX_REQUESTED_DAYS == 31
    assert gazette.DEFAULT_SCAN_DAYS == 7


async def test_with_the_store_on_366_days_are_accepted_and_367_are_not(
    holder: StoreHolder,
) -> None:
    fake = FakeSummaries({})

    accepted = await scan(fake, from_date=ago(365), to_date=TODAY, data_store=holder)
    with pytest.raises(ValueError) as refused:
        await scan(fake, from_date=ago(366), to_date=TODAY, data_store=holder)

    assert (accepted.from_date, accepted.to_date) == (ago(365), TODAY)
    assert str(refused.value) == "the range may not exceed 366 days"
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
async def test_with_the_store_off_31_days_are_accepted_and_32_are_not(
    off: StoreHolder | None,
) -> None:
    fake = FakeSummaries({})

    accepted = await scan(fake, from_date=ago(30), to_date=TODAY, data_store=off)
    with pytest.raises(ValueError) as refused:
        await scan(fake, from_date=ago(31), to_date=TODAY, data_store=off)
    with pytest.raises(ValueError) as refused_locally:
        await scan(fake, from_date=ago(31), to_date=TODAY, data_store=off, store_tool=True)

    assert accepted.days_scanned == 31
    assert str(refused.value) == OFF_NOTE
    assert str(refused_locally.value) == OFF_NOTE_LOCAL


async def test_the_default_range_is_still_seven_days_with_the_store_on(
    holder: StoreHolder,
) -> None:
    result = await scan(FakeSummaries({}), data_store=holder)

    assert (result.from_date, result.to_date) == (ago(6), TODAY)
    await holder.aclose()


# --- at most 31 requests per call -----------------------------------------------------------------


async def test_a_long_scan_over_an_empty_store_stops_after_31_requests(
    holder: StoreHolder,
) -> None:
    days = [ago(back) for back in range(60)]
    fake = FakeSummaries(laws(days))

    first = await scan(fake, from_date=ago(59), data_store=holder)

    assert fake.requested == days[:31]  # newest first
    assert (first.complete, first.days_scanned, first.days_pending) == (False, 31, 29)
    assert first.matched == 31
    assert first.note == (
        "Scanned 31 of 60 days. Call again with the same arguments to continue "
        "(days already read are cached)."
    )

    fake.requested.clear()
    second = await scan(fake, from_date=ago(59), data_store=holder)

    assert fake.requested == days[31:]
    assert (second.complete, second.days_scanned, second.matched) == (True, 60, 60)
    await holder.aclose()


async def test_repeated_calls_finish_366_days_with_the_result_of_one_uninterrupted_read() -> None:
    days = [ago(back) for back in range(366)]
    published = laws(days)
    # Several issues on one day, and a day without an issue, so the entries carry both cases.
    published[ago(40)] = summary(
        ago(40),
        item("X1", "Ley primera", issue="1"),
        item("X2", "Ley extraordinaria", issue="2"),
        issues=("1", "2"),
    )
    published[ago(41)] = None
    kept = MemoryGazetteStore()
    requests: list[int] = []
    result = None
    for _ in range(20):
        # Every call is a new process: an empty HTTP cache, only the store shared.
        fake = FakeSummaries(published)
        holder = StoreHolder(kept)
        result = await scan(fake, from_date=ago(365), data_store=holder, offset=3, limit=10)
        await holder.aclose()
        requests.append(len(fake.requested))
        if result.complete:
            break

    reference_fake = FakeSummaries(published)
    reference_fake.cached = set(days)
    reference_holder = StoreHolder(MemoryGazetteStore())
    reference = await scan(
        reference_fake, from_date=ago(365), data_store=reference_holder, offset=3, limit=10
    )
    await reference_holder.aclose()

    assert result is not None and result.complete
    assert result == reference
    assert reference.matched == 366  # 364 single laws and the two of the day with two issues
    assert max(requests) == 31
    # Today is never stored, so each call reads it again; every past day is read once.
    assert sum(requests) == 365 + len(requests)


async def test_a_long_scan_over_a_full_store_makes_no_request() -> None:
    days = [ago(back) for back in range(1, 367)]
    kept = MemoryGazetteStore()
    for day, found in laws(days).items():
        kept.seed(day, found if isinstance(found, DailySummary) else None)
    fake = FakeSummaries({})
    full = StoreHolder(kept)

    result = await scan(fake, from_date=ago(366), to_date=ago(1), data_store=full)

    assert fake.requested == []
    assert (result.complete, result.days_scanned, result.matched) == (True, 366, 366)
    await full.aclose()


async def test_only_days_that_need_a_request_count_against_the_31() -> None:
    days = [ago(back) for back in range(1, 101)]
    published = laws(days)
    kept = MemoryGazetteStore()
    fake = FakeSummaries(published)
    needed: list[date] = []
    for back, day in enumerate(days, start=1):
        if back % 3 == 0:
            found = published[day]
            kept.seed(day, found if isinstance(found, DailySummary) else None)
        elif back % 3 == 1:
            fake.cached.add(day)
        else:
            needed.append(day)
    holder = StoreHolder(kept)

    first = await scan(fake, from_date=ago(100), to_date=ago(1), data_store=holder)
    requested_first = list(fake.requested)
    second = await scan(fake, from_date=ago(100), to_date=ago(1), data_store=holder)

    assert len(needed) == 33
    assert requested_first == needed[:31]
    # The loop ends at the 32nd day that needs a request: every newer day was read.
    assert (first.complete, first.days_scanned) == (False, days.index(needed[31]))
    assert fake.requested == needed  # the last two only, on the second call
    assert (second.complete, second.days_scanned, second.matched) == (True, 100, 100)
    await holder.aclose()


async def test_the_time_limit_still_stops_a_long_scan(holder: StoreHolder) -> None:
    days = [ago(back) for back in range(60)]
    fake = FakeSummaries(laws(days), seconds_each=20.0)

    result = await scan(fake, from_date=ago(59), data_store=holder)

    # 20 fake seconds a request and 35 s of budget: two requests, as on a short range.
    assert fake.requested == days[:2]
    assert (result.complete, result.days_scanned, result.days_pending) == (False, 2, 58)
    await holder.aclose()


# --- the page and the counts ----------------------------------------------------------------------


def ten_days() -> dict[date, DailySummary | Exception | None]:
    """Ten days of uneven matches: none, several, two issues on one day, a day without issue."""
    published: dict[date, DailySummary | Exception | None] = {
        ago(0): summary(ago(0), item("T1", "Ley uno"), item("T2", "Otra cosa"), item("T3", "Ley")),
        ago(1): summary(ago(1), item("Y1", "Anuncio")),
        ago(2): summary(
            ago(2),
            item("D1", "Ley a", issue="1"),
            item("D2", "Ley b", issue="1"),
            item("D3", "Orden c", issue="2"),
            item("D4", "Ley d", issue="2"),
            item("D5", "Ley e", issue="2"),
            issues=("1", "2"),
        ),
        ago(3): None,
        ago(4): summary(ago(4), item("F1", "Ley f")),
        ago(5): summary(ago(5), item("G1", "Nada")),
        ago(6): summary(ago(6), *[item(f"H{n}", "Ley h") for n in range(4)]),
        ago(7): None,
        ago(8): summary(ago(8), item("J1", "Ley j"), item("J2", "Ley k")),
        ago(9): summary(ago(9), item("K1", "Otra")),
    }
    return published


def oracle(
    published: dict[date, DailySummary | Exception | None], offset: int, limit: int
) -> tuple[list[ScannedEntry], int, list[DayMatches]]:
    """Today's behaviour, built the plain way: every match in a list, then the slice."""
    wanted = gazette.GazetteFilter("ley", None, None)
    entries: list[ScannedEntry] = []
    for back in range(10):
        found = published[ago(back)]
        if isinstance(found, DailySummary):
            several = len(found.issues) > 1
            entries += [
                gazette.scanned_entry(ago(back), one, several_issues=several)
                for one in found.items
                if wanted.matches(one)
            ]
    counts = Counter(entry.date for entry in entries)
    by_day = [DayMatches(date=day, matches=counts[day]) for day in counts]
    return entries[offset : offset + limit], len(entries), by_day


@pytest.mark.parametrize("store_on", [False, True], ids=["store off", "store on"])
@pytest.mark.parametrize("limit", [1, 3, 100])
@pytest.mark.parametrize("offset", [0, 1, 4, 11, 12, 13, 40])
async def test_the_page_and_counts_are_those_of_the_whole_list_sliced(
    store_on: bool, limit: int, offset: int
) -> None:
    published = ten_days()
    holder = StoreHolder(MemoryGazetteStore()) if store_on else None

    result = await scan(
        FakeSummaries(published), from_date=ago(9), data_store=holder, offset=offset, limit=limit
    )

    page, total, by_day = oracle(published, offset, limit)
    assert total == 13
    assert result.items == page
    assert (result.matched, result.returned) == (total, len(page))
    end = min(offset + limit, total)
    assert (result.has_more, result.next_offset) == (end < total, end if end < total else None)
    assert result.by_day == by_day
    assert (result.days_scanned, result.days_with_issue) == (10, 8)
    if holder is not None:
        await holder.aclose()


# --- the event loop and cancellation --------------------------------------------------------------


async def test_a_scan_of_days_in_memory_lets_other_tasks_run_between_days() -> None:
    days = [ago(back) for back in range(20)]
    fake = FakeSummaries(laws(days))
    fake.cached = set(days)  # every day a cache hit, which never suspends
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
    result = await scan(fake, from_date=ago(19), progress=progress)
    stop = True
    await task

    assert result.days_scanned == 20
    assert len(seen) == 20  # one report per day
    # The other task ran between every two days: the loop yielded once a day at least.
    assert all(later > earlier for earlier, later in itertools.pairwise(seen))


async def test_cancelling_a_scan_still_queues_the_stamps_of_the_stored_days_it_read() -> None:
    old = datetime(2026, 10, 1, tzinfo=UTC)
    kept = MemoryGazetteStore()
    stored = [ago(back) for back in range(1, 6)]
    for day, found in laws(stored).items():
        kept.seed(day, found if isinstance(found, DailySummary) else None, last_read_at=old)
    started = asyncio.Event()

    class Stuck(FakeSummaries):
        """The BOE never answers for the sixth day."""

        async def get_daily_summary(self, day: date, *, today: date) -> DailySummary | None:
            if day == ago(6):
                started.set()
                await asyncio.Event().wait()
            return await super().get_daily_summary(day, today=today)

    holder = StoreHolder(kept)
    task = asyncio.create_task(
        scan(Stuck({}), from_date=ago(10), to_date=ago(1), data_store=holder)
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await holder.flush()

    assert kept.touches == [(sorted(stored), NOW)]
    await holder.aclose()


# --- a store that fails part-way ------------------------------------------------------------------


class FailsOnSecondRead(MemoryGazetteStore):
    """Answers the presence check and the first read, then raises (against its promise)."""

    async def read_gazette_days(self, days: Collection[date]) -> dict[date, StoredGazetteDay]:
        if self.reads:
            self.reads.append(sorted(set(days)))
            raise RuntimeError("broken store")
        return await super().read_gazette_days(days)


async def test_a_store_that_fails_part_way_ends_the_scan_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "GAZETTE_READ_CHUNK", 5)
    days = [ago(back) for back in range(1, 61)]
    published = laws(days)
    kept = FailsOnSecondRead()
    for day, found in published.items():
        kept.seed(day, found if isinstance(found, DailySummary) else None)
    fake = FakeSummaries(published)
    holder = StoreHolder(kept)

    result = await scan(fake, from_date=ago(60), to_date=ago(1), data_store=holder)

    # Five days from the store; then the store is left alone and 31 days come from the BOE.
    assert fake.requested == days[5:36]
    assert (result.complete, result.days_scanned, result.days_pending) == (False, 36, 24)
    assert result.matched == 36
    await holder.aclose()


async def test_a_store_that_fails_at_once_still_serves_the_long_range_best_effort() -> None:
    days = [ago(back) for back in range(1, 61)]
    fake = FakeSummaries(laws(days))
    holder = StoreHolder(RaisingGazetteStore())

    result = await scan(fake, from_date=ago(60), to_date=ago(1), data_store=holder)

    assert fake.requested == days[:31]
    assert (result.complete, result.days_scanned, result.days_pending) == (False, 31, 29)
    await holder.aclose()
