"""Tests of the three gazette-reading use cases over the optional store, and of the forced re-read.

``gazette.daily_summary``, ``gazette.scan_gazette`` and ``saved_searches.check_saved_searches``
take the holder of the store (``data_store``) and read every day through
``storework.GazetteLookup``. The fakes are the ones of ``test_gazette`` and ``test_saved_searches``
(a request costs fake seconds), plus ``test_storework_gazette``'s client with the forced path; the
store is the in-memory one. Nothing sleeps, reads the real clock or touches the network.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date

import pytest

from boe_insights_mcp import gazette, saved_searches
from boe_insights_mcp.searchstore import SavedSearchStore
from boe_insights_mcp.storework import StoreHolder
from tests import test_saved_searches as searches
from tests.gazette_stores import MemoryGazetteStore
from tests.test_gazette import FakeSummaries
from tests.test_storework_gazette import NOW, TODAY, FakeBoe, ago, issue


async def one_day(boe: object, holder: StoreHolder | None, day: date | None, **kwargs: object):
    """``daily_summary`` at the fixed clock."""
    return await gazette.daily_summary(
        boe,  # type: ignore[arg-type]
        day=day,
        now=NOW,
        today=TODAY,
        data_store=holder,
        **kwargs,  # type: ignore[arg-type]
    )


# --- get_daily_summary ----------------------------------------------------------------------------


async def test_a_stored_day_gives_the_same_result_as_the_boe_without_a_request() -> None:
    from_boe = await one_day(FakeBoe({ago(2): issue(ago(2))}), None, ago(2))
    kept = MemoryGazetteStore()
    kept.seed(ago(2), issue(ago(2)))
    boe = FakeBoe()
    holder = StoreHolder(kept)

    from_store = await one_day(boe, holder, ago(2))

    assert from_store == from_boe
    assert boe.requested == []
    await holder.aclose()


async def test_the_latest_issue_is_looked_for_in_the_store_with_one_presence_check() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(1), issue(ago(1)))
    boe = FakeBoe({TODAY: None})
    holder = StoreHolder(kept)

    result = await one_day(boe, holder, None)

    assert (result.date, result.published) == (ago(1), True)
    assert boe.requested == [TODAY]
    assert len(kept.presence) == 1
    await holder.aclose()


async def test_refresh_needs_a_date() -> None:
    with pytest.raises(ValueError, match="refresh needs a date"):
        await one_day(FakeBoe(), None, None, refresh=True)


async def test_refresh_reads_the_day_again_and_shows_the_new_copy() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(2), issue(ago(2), "old"))
    boe = FakeBoe({ago(2): issue(ago(2), "new")})
    boe.cache[ago(2)] = issue(ago(2), "old")
    holder = StoreHolder(kept)

    result = await one_day(boe, holder, ago(2), refresh=True)
    await holder.flush()

    assert boe.requested == [ago(2)]
    assert [entry.identifier for entry in result.items] == [f"A-{ago(2)}new", f"B-{ago(2)}new"]
    assert result.note is None
    assert kept.days[ago(2)].summary == issue(ago(2), "new")
    await holder.aclose()


async def test_refresh_answered_404_shows_the_kept_copy_with_a_note() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(10), issue(ago(10)))
    holder = StoreHolder(kept)

    result = await one_day(FakeBoe({ago(10): None}), holder, ago(10), refresh=True)

    assert result.published is True
    assert result.total_items == 2
    assert result.note == gazette.REREAD_KEPT_NOTE
    assert result.note == (
        "The re-read found no issue, which can be a temporary BOE failure; the copy read "
        "earlier was kept and is shown."
    )
    await holder.aclose()


async def test_the_kept_note_comes_before_a_note_about_the_section() -> None:
    kept = MemoryGazetteStore()
    kept.seed(ago(10), issue(ago(10)))
    holder = StoreHolder(kept)

    result = await one_day(FakeBoe({ago(10): None}), holder, ago(10), refresh=True, section="9")

    assert result.note is not None
    assert result.note.startswith(gazette.REREAD_KEPT_NOTE + " No item of section '9'")
    await holder.aclose()


async def test_refresh_answered_404_with_nothing_held_says_there_was_no_issue() -> None:
    result = await one_day(FakeBoe({ago(3): None}), None, ago(3), refresh=True)

    assert result.published is False
    assert result.note == (
        f"No BOE issue on {ago(3).isoformat()}: no publication that day, or not yet published."
    )


# --- scan_gazette ---------------------------------------------------------------------------------


def week() -> FakeSummaries:
    """Seven days of one law each, every fresh one costing 20 fake seconds."""
    days = [ago(back) for back in range(7)]
    fake = FakeSummaries(
        {day: issue(day) for day in days},
        seconds_each=20.0,
    )
    return fake


async def scan(fake: FakeSummaries, holder: StoreHolder | None):
    """``scan_gazette`` over the last seven days at the fixed clock."""
    return await gazette.scan_gazette(
        fake,  # type: ignore[arg-type]
        words="resolución",
        now=NOW,
        today=TODAY,
        clock=fake.clock,
        data_store=holder,
    )


async def test_stored_days_do_not_count_against_the_scan_budget() -> None:
    without = await scan(week(), None)
    assert without.complete is False  # two fresh days fit in the budget, not seven

    kept = MemoryGazetteStore()
    for back in (1, 2, 4, 5, 6):
        kept.seed(ago(back), issue(ago(back)))
    fake = week()
    holder = StoreHolder(kept)

    result = await scan(fake, holder)

    assert fake.requested == [TODAY, ago(3)]
    assert (result.complete, result.days_scanned, result.days_pending) == (True, 7, 0)
    assert result.matched == 14  # two items a day
    await holder.aclose()


async def test_a_scan_served_from_the_store_matches_one_served_by_the_boe() -> None:
    fake = week()
    fake.seconds_each = 0.0
    from_boe = await scan(fake, None)
    kept = MemoryGazetteStore()
    for back in range(1, 7):
        kept.seed(ago(back), issue(ago(back)))
    fake = week()
    holder = StoreHolder(kept)

    from_store = await scan(fake, holder)

    assert from_store == from_boe
    assert fake.requested == [TODAY]
    await holder.aclose()


# --- check_saved_searches -------------------------------------------------------------------------


@pytest.fixture
async def searches_store() -> AsyncIterator[SavedSearchStore]:
    """A real in-memory saved-search store."""
    opened = SavedSearchStore(None)
    yield opened
    await opened.close()


async def test_stored_days_do_not_count_against_the_check_budget(
    searches_store: SavedSearchStore,
) -> None:
    await searches.seed_gazette(searches_store, checked_through=ago(5))
    days = {back: searches.summary(ago(back), searches.item(f"A{back}")) for back in (4, 3, 2)}
    fake = searches.FakeBoe(days={ago(back): found for back, found in days.items()})
    fake.seconds_each = 6.0
    kept = MemoryGazetteStore()
    kept.seed(ago(3), days[3])
    kept.seed(ago(2), days[2])
    holder = StoreHolder(kept)

    result = await saved_searches.check_saved_searches(
        searches_store,
        fake,
        searches.OWNER,
        now=NOW,
        today=TODAY,
        clock=fake.clock,
        time_limit=10.0,
        data_store=holder,
    )

    # ago(4) costs the budget; ago(3) and ago(2) are stored, so free; ago(1) is not, too late.
    assert fake.requested_days == [ago(4)]
    gazette_check = result.results[0]
    assert gazette_check.to_date == ago(2)
    assert searches.ids(gazette_check) == ["A4", "A3", "A2"]
    await holder.aclose()
