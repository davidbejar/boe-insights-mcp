"""Tests of the gazette part of ``storechoice.store_settings``: the report and the deletion.

``store_settings`` reports the stored gazette days and the file size, and deletes the days no
tool has read since a date: a call with a date previews, the same call with ``confirm`` deletes.
The date means the start of that day in Madrid. The store is the in-memory
``MemoryGazetteStore`` (or a failing variant) behind a real ``StoreHolder``, so nothing here needs
``duckdb``; the end-to-end run over a real file is in ``test_server_store_settings.py``. Every
directory is under ``tmp_path``; nothing reads the real clock.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Collection
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from boe_insights_mcp import storechoice
from boe_insights_mcp.models import DailySummary
from boe_insights_mcp.schemas import GazetteDeletionReport, StoredGazette
from boe_insights_mcp.settings import Settings
from boe_insights_mcp.store import NullStore, Store
from boe_insights_mcp.storechoice import CHOICE_FILE_NAME, StoreSwitch, store_settings
from boe_insights_mcp.storework import StoreHolder
from tests.gazette_stores import BusyGazetteStore, MemoryGazetteStore, RaisingGazetteStore
from tests.test_gazette import item, summary

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)  # 11:00 in Madrid, a Saturday
TODAY = date(2026, 12, 5)
CUT = date(2026, 12, 1)
# 1 December 2026 begins in Madrid (UTC+1 in winter) at 23:00 UTC on 30 November.
CUT_START = datetime(2026, 11, 30, 23, 0, tzinfo=UTC)

OLD = date(2025, 3, 3)
JUST_BEFORE = date(2025, 3, 4)
AT_THE_START = date(2025, 6, 1)
READ_TODAY = date(2026, 11, 20)


def issue(day: date, count: int) -> DailySummary:
    """A one-issue summary of ``day`` with ``count`` items."""
    return summary(day, *(item(f"A-{day.isoformat()}-{n}") for n in range(count)))


def filled() -> MemoryGazetteStore:
    """Four stored days around the cut-off of 1 December 2026 (Madrid).

    ``OLD`` and ``JUST_BEFORE`` were last read before it (the latter one microsecond before);
    ``AT_THE_START`` exactly at it and ``READ_TODAY`` today: those two are kept.
    """
    kept = MemoryGazetteStore()
    kept.seed(OLD, issue(OLD, 3), last_read_at=datetime(2026, 11, 1, 9, 0, tzinfo=UTC))
    kept.seed(JUST_BEFORE, None, last_read_at=CUT_START - timedelta(microseconds=1))
    kept.seed(AT_THE_START, issue(AT_THE_START, 2), last_read_at=CUT_START)
    kept.seed(READ_TODAY, issue(READ_TODAY, 4), last_read_at=NOW)
    kept.laws = 7
    kept.catalogue_rows = 12
    return kept


def switch_over(tmp_path: Path, store: Store) -> tuple[StoreSwitch, StoreHolder]:
    """A local server's switch over ``store``, with its directory under ``tmp_path``."""
    holder = StoreHolder(store)
    return StoreSwitch(Settings(store_dir=tmp_path / "store"), holder, remembered=None), holder


async def ask(
    switch: StoreSwitch,
    read_before: date | None = None,
    *,
    confirm: bool = False,
    wanted: storechoice.StoreSwitchValue | None = None,
) -> storechoice.StoreSettingsResult:
    """Call the use case at ``NOW``."""
    return await store_settings(
        switch, wanted, delete_gazette_read_before=read_before, confirm=confirm, now=NOW
    )


# --- the report -----------------------------------------------------------------------------------


async def test_the_report_counts_the_gazette_days_and_gives_the_file_size(tmp_path: Path) -> None:
    switch, holder = switch_over(tmp_path, filled())

    result = await ask(switch)

    assert result.gazette == StoredGazette(
        days=4,
        items=9,
        first_day=OLD,
        last_day=READ_TODAY,
        oldest_read_on=date(2026, 11, 1),  # the Madrid date of the oldest last read
    )
    assert result.file_bytes == 4096
    assert result.gazette_deletion is None
    assert result.laws_with_amendment_data == 7
    # Only the install hint may appear (the CI job without duckdb gets it on every report).
    assert result.note is None or "gazette" not in result.note
    await holder.aclose()


async def test_the_oldest_read_is_dated_by_the_madrid_calendar(tmp_path: Path) -> None:
    kept = MemoryGazetteStore()
    # 23:30 UTC on 30 November is already 1 December in Madrid.
    kept.seed(OLD, None, last_read_at=datetime(2026, 11, 30, 23, 30, tzinfo=UTC))
    switch, holder = switch_over(tmp_path, kept)

    result = await ask(switch)

    assert result.gazette is not None and result.gazette.oldest_read_on == date(2026, 12, 1)
    await holder.aclose()


async def test_an_empty_store_reports_zero_days_and_no_range(tmp_path: Path) -> None:
    switch, holder = switch_over(tmp_path, MemoryGazetteStore())

    result = await ask(switch)

    assert result.gazette == StoredGazette(
        days=0, items=0, first_day=None, last_day=None, oldest_read_on=None
    )
    await holder.aclose()


async def test_with_the_store_off_there_are_no_gazette_counts(tmp_path: Path) -> None:
    switch, holder = switch_over(tmp_path, NullStore(path=tmp_path / "x", reason="off"))

    result = await ask(switch)

    assert (result.gazette, result.file_bytes, result.gazette_deletion) == (None, None, None)
    await holder.aclose()


async def test_without_duckdb_there_are_no_gazette_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "duckdb", None)
    off = NullStore(path=tmp_path / "x", reason="the duckdb extra is not installed")
    switch, holder = switch_over(tmp_path, off)

    result = await ask(switch)

    assert (result.gazette, result.file_bytes) == (None, None)
    assert result.duckdb_installed is False
    await holder.aclose()


async def test_a_busy_store_reports_no_counts_rather_than_zeros(tmp_path: Path) -> None:
    switch, holder = switch_over(tmp_path, BusyGazetteStore())

    result = await ask(switch)

    assert result.active is True
    assert (result.gazette, result.file_bytes, result.laws_with_amendment_data) == (
        None,
        None,
        None,
    )
    await holder.aclose()


async def test_a_file_of_an_earlier_version_is_not_reported_as_empty(tmp_path: Path) -> None:
    kept = MemoryGazetteStore()
    kept.older_version = True  # the store reads zeros from it until a write upgrades it
    switch, holder = switch_over(tmp_path, kept)

    result = await ask(switch)

    assert result.active is True
    assert (result.laws_with_amendment_data, result.catalogue_rows, result.gazette) == (
        None,
        None,
        None,
    )
    assert result.file_bytes == 4096
    assert result.note is not None
    assert "earlier version" in result.note
    assert "kept" in result.note and "next write" in result.note
    await holder.aclose()


# --- preview and deletion -------------------------------------------------------------------------


async def test_a_date_without_confirm_previews_and_changes_nothing(tmp_path: Path) -> None:
    kept = filled()
    before = dict(kept.days)
    switch, holder = switch_over(tmp_path, kept)
    holder.touch_gazette_days_later([AT_THE_START], NOW, today=TODAY)
    await holder.flush()

    result = await ask(switch, CUT)

    assert result.gazette_deletion == GazetteDeletionReport(
        read_before=CUT, deleted=False, days=2, items=3, first_day=OLD, last_day=JUST_BEFORE
    )
    assert kept.days == {**before, AT_THE_START: kept.days[AT_THE_START]}
    assert set(kept.days) == set(before)
    assert kept.deletions == [("preview", CUT_START)]
    assert result.gazette is not None and result.gazette.days == 4
    assert result.changed is False
    assert result.note is not None and "Nothing was deleted" in result.note
    assert "confirm" in result.note
    assert holder.read_today(AT_THE_START, TODAY)  # a preview leaves the memo alone
    assert not (tmp_path / "store" / CHOICE_FILE_NAME).exists()
    await holder.aclose()


async def test_confirm_deletes_exactly_the_previewed_days_and_nothing_else(tmp_path: Path) -> None:
    kept = filled()
    switch, holder = switch_over(tmp_path, kept)

    preview = await ask(switch, CUT)
    result = await ask(switch, CUT, confirm=True)

    assert preview.gazette_deletion is not None and result.gazette_deletion is not None
    assert result.gazette_deletion == preview.gazette_deletion.model_copy(update={"deleted": True})
    assert set(kept.days) == {AT_THE_START, READ_TODAY}
    assert kept.deletions == [("preview", CUT_START), ("delete", CUT_START)]
    assert result.gazette == StoredGazette(
        days=2, items=6, first_day=AT_THE_START, last_day=READ_TODAY, oldest_read_on=CUT
    )
    # The law data is another table the deletion never touches; the report still shows it.
    assert (result.laws_with_amendment_data, result.catalogue_rows) == (7, 12)
    assert result.note is not None and "Deleted 2 gazette days" in result.note
    assert "freed" not in result.note and "smaller" not in result.note
    await holder.aclose()


async def test_the_cut_off_is_the_start_of_the_madrid_day_in_summer_too(tmp_path: Path) -> None:
    start = datetime(2026, 6, 30, 22, 0, tzinfo=UTC)  # 1 July begins at 22:00 UTC (UTC+2)
    kept = MemoryGazetteStore()
    kept.seed(OLD, None, last_read_at=start - timedelta(microseconds=1))
    kept.seed(JUST_BEFORE, None, last_read_at=start)
    switch, holder = switch_over(tmp_path, kept)

    result = await ask(switch, date(2026, 7, 1), confirm=True)

    assert result.gazette_deletion is not None
    assert (result.gazette_deletion.days, result.gazette_deletion.first_day) == (1, OLD)
    assert set(kept.days) == {JUST_BEFORE}
    assert kept.deletions == [("delete", start)]
    await holder.aclose()


async def test_nothing_matching_is_reported_as_zero_days(tmp_path: Path) -> None:
    kept = filled()
    switch, holder = switch_over(tmp_path, kept)

    preview = await ask(switch, date(2026, 10, 1))
    deleted = await ask(switch, date(2026, 10, 1), confirm=True)

    for result, done in ((preview, False), (deleted, True)):
        assert result.gazette_deletion == GazetteDeletionReport(
            read_before=date(2026, 10, 1),
            deleted=done,
            days=0,
            items=0,
            first_day=None,
            last_day=None,
        )
        assert result.note is not None and "No stored gazette day" in result.note
    assert len(kept.days) == 4
    await holder.aclose()


async def test_today_as_the_date_keeps_the_days_read_today(tmp_path: Path) -> None:
    switch, holder = switch_over(tmp_path, filled())

    result = await ask(switch, TODAY)

    assert result.gazette_deletion is not None
    assert result.gazette_deletion.days == 3
    assert result.note is not None and "after today" not in result.note
    await holder.aclose()


async def test_a_date_after_today_takes_every_day_and_the_preview_says_so(tmp_path: Path) -> None:
    kept = filled()
    switch, holder = switch_over(tmp_path, kept)

    preview = await ask(switch, TODAY + timedelta(days=1))
    deleted = await ask(switch, TODAY + timedelta(days=1), confirm=True)

    assert preview.gazette_deletion is not None and preview.gazette_deletion.days == 4
    assert preview.note is not None and "after today" in preview.note
    assert "read today" in preview.note
    assert deleted.gazette_deletion is not None and deleted.gazette_deletion.days == 4
    assert kept.days == {}
    await holder.aclose()


# --- refused combinations -------------------------------------------------------------------------


async def test_confirm_without_a_date_is_refused_before_anything_happens(tmp_path: Path) -> None:
    kept = filled()
    switch, holder = switch_over(tmp_path, kept)

    with pytest.raises(ValueError, match="confirm needs delete_gazette_read_before"):
        await ask(switch, None, confirm=True)

    assert kept.deletions == []
    assert len(kept.days) == 4
    await holder.aclose()


@pytest.mark.parametrize("wanted", ["on", "off"])
@pytest.mark.parametrize("confirm", [False, True])
async def test_a_date_with_a_switch_is_refused_before_anything_happens(
    tmp_path: Path, wanted: storechoice.StoreSwitchValue, confirm: bool
) -> None:
    kept = filled()
    switch, holder = switch_over(tmp_path, kept)

    with pytest.raises(ValueError, match="separate calls"):
        await ask(switch, CUT, confirm=confirm, wanted=wanted)

    assert holder.current is kept
    assert kept.deletions == []
    assert not (tmp_path / "store").exists()  # nothing remembered either
    await holder.aclose()


async def test_the_earliest_date_deletes_nothing(tmp_path: Path) -> None:
    kept = filled()
    switch, holder = switch_over(tmp_path, kept)

    result = await ask(switch, date.min, confirm=True)

    assert result.gazette_deletion is not None and result.gazette_deletion.days == 0
    assert len(kept.days) == 4
    await holder.aclose()


# --- pending work, the memo and failures ----------------------------------------------------------


class SlowTouchStore(MemoryGazetteStore):
    """A touch lands only after ``delay`` seconds, or when ``gate`` is set if there is one."""

    def __init__(self, delay: float = 0.05) -> None:
        super().__init__()
        self.delay = delay
        self.gate: asyncio.Event | None = None

    async def touch_gazette_days(self, days: Collection[date], read_at: datetime) -> bool:
        if self.gate is not None:
            await self.gate.wait()
        else:
            await asyncio.sleep(self.delay)
        return await super().touch_gazette_days(days, read_at)


def slow_filled(delay: float = 0.05) -> SlowTouchStore:
    """``filled()``'s days in a store whose touches are slow."""
    kept = SlowTouchStore(delay)
    kept.days = filled().days
    return kept


async def test_a_day_read_just_before_the_call_is_not_deleted(tmp_path: Path) -> None:
    # ``OLD`` was read in this process a moment ago; its new stamp is still in the holder's queue.
    kept = slow_filled()
    switch, holder = switch_over(tmp_path, kept)
    holder.touch_gazette_days_later([OLD], NOW, today=TODAY)
    assert holder.pending == 1

    result = await ask(switch, CUT, confirm=True)

    assert OLD in kept.days
    assert set(kept.days) == {OLD, AT_THE_START, READ_TODAY}
    assert result.gazette_deletion is not None and result.gazette_deletion.days == 1
    await holder.aclose()


async def test_a_preview_also_waits_for_the_pending_stamps(tmp_path: Path) -> None:
    kept = slow_filled()
    switch, holder = switch_over(tmp_path, kept)
    holder.touch_gazette_days_later([OLD], NOW, today=TODAY)

    result = await ask(switch, CUT)

    assert result.gazette_deletion is not None
    assert (result.gazette_deletion.days, result.gazette_deletion.first_day) == (1, JUST_BEFORE)
    await holder.aclose()


async def test_writes_that_do_not_land_in_time_stop_a_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storechoice, "FLUSH_LIMIT", 0.02)
    kept = slow_filled()
    kept.gate = asyncio.Event()
    switch, holder = switch_over(tmp_path, kept)
    holder.touch_gazette_days_later([OLD], NOW, today=TODAY)

    refused = await ask(switch, CUT, confirm=True)
    previewed = await ask(switch, CUT)

    assert refused.gazette_deletion is None
    assert refused.note is not None and "Nothing was deleted" in refused.note
    assert "still waiting" in refused.note
    assert [kind for kind, _ in kept.deletions] == ["preview"]  # the refused call deleted nothing
    assert len(kept.days) == 4
    # A preview still answers, and says it may count a day read moments ago.
    assert previewed.gazette_deletion is not None and previewed.gazette_deletion.days == 2
    assert previewed.note is not None and "moments ago" in previewed.note
    kept.gate.set()
    await holder.aclose()


async def test_after_a_deletion_the_memo_no_longer_holds_any_day(tmp_path: Path) -> None:
    kept = filled()
    switch, holder = switch_over(tmp_path, kept)
    holder.touch_gazette_days_later([READ_TODAY, OLD], NOW, today=TODAY)

    await ask(switch, TODAY + timedelta(days=1), confirm=True)

    assert kept.days == {}
    # Stored again later with an old stamp, a day must be stamped again when read.
    assert not holder.read_today(READ_TODAY, TODAY)
    assert not holder.read_today(OLD, TODAY)
    await holder.aclose()


@pytest.mark.parametrize("failing", [BusyGazetteStore, RaisingGazetteStore])
async def test_a_preview_the_store_cannot_answer_is_said_so_not_shown_as_zero(
    tmp_path: Path, failing: type[MemoryGazetteStore]
) -> None:
    kept = failing()
    kept.days = filled().days
    switch, holder = switch_over(tmp_path, kept)

    result = await ask(switch, CUT)

    assert result.gazette_deletion is None
    assert result.note is not None and "could not be previewed" in result.note
    assert "nothing was deleted" in result.note.lower()
    assert len(kept.days) == 4
    await holder.aclose()


@pytest.mark.parametrize("failing", [BusyGazetteStore, RaisingGazetteStore])
async def test_a_deletion_the_store_cannot_confirm_is_said_so_and_the_memo_is_cleared(
    tmp_path: Path, failing: type[MemoryGazetteStore]
) -> None:
    kept = failing()
    kept.days = filled().days
    switch, holder = switch_over(tmp_path, kept)
    holder.touch_gazette_days_later([READ_TODAY], NOW, today=TODAY)
    await holder.flush()

    result = await ask(switch, CUT, confirm=True)

    assert result.gazette_deletion is None
    assert result.note is not None and "could not be confirmed" in result.note
    assert "may still complete" in result.note
    # A deletion that started may still complete after the store stopped waiting for it.
    assert not holder.read_today(READ_TODAY, TODAY)
    await holder.aclose()


@pytest.mark.parametrize("confirm", [False, True])
async def test_with_the_store_off_nothing_is_previewed_or_deleted_and_it_says_so(
    tmp_path: Path, confirm: bool
) -> None:
    switch, holder = switch_over(tmp_path, NullStore(path=tmp_path / "x", reason="off"))

    result = await ask(switch, CUT, confirm=confirm)

    assert result.gazette_deletion is None
    assert result.note is not None and "The store is off" in result.note
    assert "previewed or deleted" in result.note
    await holder.aclose()


async def test_a_switch_waits_for_a_deletion_in_progress(tmp_path: Path) -> None:
    # Both run under the switch's lock: the deletion works on the store it started with.
    kept = filled()
    switch, holder = switch_over(tmp_path, kept)

    deleted, switched = await asyncio.gather(
        ask(switch, CUT, confirm=True), ask(switch, wanted="off")
    )

    assert kept.deletions == [("delete", CUT_START)]
    assert deleted.gazette_deletion is not None and deleted.gazette_deletion.deleted is True
    assert deleted.active is True
    assert switched.active is False
    await holder.aclose()
