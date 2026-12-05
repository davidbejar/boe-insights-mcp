"""Tests of ``storework``: the store the tools use now and the writes that run behind them.

Fake stores stand in for the DuckDB one, so nothing here needs ``duckdb``; the stores record what
they are asked to do, and some of them fail, raise or hang on purpose. Nothing sleeps longer than a
few milliseconds.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Sequence
from datetime import UTC, date, datetime

import pytest

from boe_insights_mcp import storework
from boe_insights_mcp.catalogue import Catalogue
from boe_insights_mcp.client import FetchedAnalysis
from boe_insights_mcp.models import DailySummary, LawAnalysis, LawSummary
from boe_insights_mcp.store import (
    GazetteDayEntry,
    GazetteDeletion,
    NullStore,
    StoredAnalysis,
    StoredGazetteDay,
    StoreStatus,
)
from boe_insights_mcp.storework import AnalysisLookup, StoreHolder
from tests.laws import make_law

NOW = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)


class RecordingStore:
    """A store that is on and records every write; ``gate`` holds writes until it is set.

    ``kept`` maps a law to the analysis and stamp a read finds; ``reads`` records each batch read.
    """

    def __init__(self) -> None:
        self.catalogues: list[tuple[str, ...]] = []
        self.analyses: list[tuple[str, datetime | None, LawAnalysis, datetime]] = []
        self.kept: dict[str, tuple[LawAnalysis, datetime]] = {}
        self.reads: list[list[tuple[str, datetime | None]]] = []
        self.gate: asyncio.Event | None = None
        self.running = 0
        self.most_running = 0

    @property
    def active(self) -> bool:
        return True

    async def _hold(self) -> None:
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        try:
            if self.gate is not None:
                await self.gate.wait()
            await asyncio.sleep(0)
        finally:
            self.running -= 1

    async def replace_catalogue(self, laws: Sequence[LawSummary]) -> bool:
        await self._hold()
        self.catalogues.append(tuple(law.identifier for law in laws))
        return True

    async def read_analysis(self, law_id: str, stamp: datetime | None) -> StoredAnalysis | None:
        return (await self.read_analyses([(law_id, stamp)])).get(law_id)

    async def read_analyses(
        self, requests: Sequence[tuple[str, datetime | None]]
    ) -> dict[str, StoredAnalysis]:
        self.reads.append(list(requests))
        found: dict[str, StoredAnalysis] = {}
        for law_id, stamp in requests:
            kept = self.kept.get(law_id)
            if kept is not None and stamp is not None and kept[1] == stamp:
                found[law_id] = StoredAnalysis(law_id, kept[0], stamp, NOW)
        return found

    async def write_analysis(
        self, law_id: str, stamp: datetime | None, analysis: LawAnalysis, *, fetched_at: datetime
    ) -> bool:
        await self._hold()
        self.analyses.append((law_id, stamp, analysis, fetched_at))
        return True

    async def status(self) -> StoreStatus:
        return StoreStatus(active=True, path=None, reason=None)

    # The gazette operations are not used by ``storework`` yet: present for the ``Store``
    # protocol only, and holding nothing.
    async def read_gazette_days(self, days: Collection[date]) -> dict[date, StoredGazetteDay]:
        return {}

    async def stored_gazette_days(self, days: Collection[date]) -> dict[date, GazetteDayEntry]:
        return {}

    async def write_gazette_day(
        self,
        day: date,
        summary: DailySummary | None,
        *,
        fetched_at: datetime,
        keep_issue: bool = False,
    ) -> bool:
        return False

    async def touch_gazette_days(self, days: Collection[date], read_at: datetime) -> bool:
        return False

    async def preview_gazette_deletion(self, read_before: datetime) -> GazetteDeletion | None:
        return None

    async def delete_gazette_days(self, read_before: datetime) -> GazetteDeletion | None:
        return None


class RaisingStore(RecordingStore):
    """Breaks the store's promise never to raise (once), to show the holder survives it anyway."""

    def __init__(self) -> None:
        super().__init__()
        self.raised = False

    async def replace_catalogue(self, laws: Sequence[LawSummary]) -> bool:
        if not self.raised:
            self.raised = True
            raise RuntimeError("broken store")
        return await super().replace_catalogue(laws)


def catalogue_of(*ids: str) -> Catalogue:
    """A snapshot holding laws ``ids``."""
    laws = tuple(make_law(law_id, published=date(2020, 1, 1)) for law_id in ids)
    return Catalogue(laws=laws, fetched_at=NOW, newest_update=None)


# --- the active store ---------------------------------------------------------------------------


async def test_the_holder_exposes_the_store_it_was_given() -> None:
    store = RecordingStore()

    holder = StoreHolder(store)

    assert holder.current is store
    await holder.aclose()


async def test_a_holder_of_the_null_store_queues_nothing() -> None:
    holder = StoreHolder(NullStore())

    holder.replace_catalogue_later(catalogue_of("A"))

    assert holder.pending == 0
    await holder.flush()
    await holder.aclose()


# --- the catalogue table -------------------------------------------------------------------------


async def test_a_catalogue_is_handed_to_the_store_in_the_background() -> None:
    store = RecordingStore()
    store.gate = asyncio.Event()
    holder = StoreHolder(store)

    # Scheduling returns at once: the caller (the download) does not wait for the store.
    holder.replace_catalogue_later(catalogue_of("A", "B"))
    await asyncio.sleep(0)
    assert store.catalogues == []

    store.gate.set()
    await holder.flush()
    assert store.catalogues == [("A", "B")]
    await holder.aclose()


async def test_writes_run_one_at_a_time_in_the_order_they_were_queued() -> None:
    store = RecordingStore()
    holder = StoreHolder(store)

    for name in ("A", "B", "C"):
        holder.replace_catalogue_later(catalogue_of(name))
    await holder.flush()

    assert store.catalogues == [("A",), ("B",), ("C",)]
    # One at a time: a burst of writes queued at once would otherwise wait in the store's own
    # line and run out of its wait bound.
    assert store.most_running == 1
    await holder.aclose()


async def test_a_store_that_raises_is_logged_and_later_writes_still_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = RaisingStore()
    holder = StoreHolder(store)

    with caplog.at_level(logging.WARNING, logger="boe_insights_mcp.storework"):
        holder.replace_catalogue_later(catalogue_of("A"))
        holder.replace_catalogue_later(catalogue_of("B"))
        await holder.flush()

    assert "broken store" in caplog.text
    assert store.catalogues == [("B",)]
    await holder.aclose()


async def test_a_full_queue_drops_the_write_and_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storework, "MAX_PENDING_WRITES", 2)
    store = RecordingStore()
    store.gate = asyncio.Event()
    holder = StoreHolder(store)
    holder.replace_catalogue_later(catalogue_of("A"))
    await asyncio.sleep(0)  # the worker takes A and waits at the gate

    for name in ("B", "C", "D"):
        holder.replace_catalogue_later(catalogue_of(name))
    store.gate.set()
    await holder.flush()

    # The worker took A at once, B and C waited in line, D found the line full.
    assert store.catalogues == [("A",), ("B",), ("C",)]
    await holder.aclose()


async def test_closing_waits_for_queued_writes_within_the_grace() -> None:
    store = RecordingStore()
    holder = StoreHolder(store)
    holder.replace_catalogue_later(catalogue_of("A"))

    await holder.aclose()

    assert store.catalogues == [("A",)]


async def test_closing_gives_up_on_a_hung_write_after_the_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storework, "SHUTDOWN_GRACE", 0.01)
    store = RecordingStore()
    store.gate = asyncio.Event()  # never set: the write hangs
    holder = StoreHolder(store)
    holder.replace_catalogue_later(catalogue_of("A"))
    holder.replace_catalogue_later(catalogue_of("B"))

    await asyncio.wait_for(holder.aclose(), timeout=2)

    assert store.catalogues == []
    assert holder.pending == 0


async def test_nothing_is_queued_after_closing() -> None:
    store = RecordingStore()
    holder = StoreHolder(store)
    await holder.aclose()

    holder.replace_catalogue_later(catalogue_of("A"))

    assert holder.pending == 0
    assert store.catalogues == []


async def test_closing_twice_is_harmless() -> None:
    holder = StoreHolder(RecordingStore())
    holder.replace_catalogue_later(catalogue_of("A"))

    await holder.aclose()
    await holder.aclose()


async def test_a_write_goes_to_the_store_that_is_current_when_it_runs() -> None:
    # The seam for switching the store at run time: queued work follows the switch.
    first, second = RecordingStore(), RecordingStore()
    first.gate = asyncio.Event()
    holder = StoreHolder(first)
    holder.replace_catalogue_later(catalogue_of("A"))
    holder.replace_catalogue_later(catalogue_of("B"))
    await asyncio.sleep(0)

    holder.current = second
    first.gate.set()
    await holder.flush()

    assert first.catalogues == [("A",)]  # already running when the store was switched
    assert second.catalogues == [("B",)]
    await holder.aclose()


# --- amendment analyses: writing ------------------------------------------------------------------


async def test_an_analysis_is_written_in_the_background() -> None:
    store = RecordingStore()
    holder = StoreHolder(store)
    analysis = LawAnalysis(notes=["n"])

    holder.write_analysis_later("A", STAMP, analysis, fetched_at=NOW)
    await holder.flush()

    assert store.analyses == [("A", STAMP, analysis, NOW)]
    await holder.aclose()


# --- amendment analyses: one call's lookup --------------------------------------------------------

STAMP = datetime(2026, 11, 17, 8, 13, 2, tzinfo=UTC)
OTHER_STAMP = datetime(2026, 11, 30, 9, 0, 0, tzinfo=UTC)
CALL_START = datetime(2026, 11, 21, 9, 59, tzinfo=UTC)


class NumberingClient:
    """Stands in for ``BoeClient``'s analysis methods, with fetch numbers.

    A law in ``cached`` is served without a number; any other one takes the next number, or the
    number of an older request (``joins``: a request already in flight when the call began).
    """

    def __init__(self, analyses: dict[str, LawAnalysis]) -> None:
        self.analyses = analyses
        self.cached: set[str] = set()
        self.joins: dict[str, int] = {}
        self.fetches_started = 7  # requests of earlier calls (the catalogue pages among them)
        self.requested: list[str] = []
        self.ages: dict[str, str] = {}  # the ``Age`` header a law's response carries

    async def has_cached_analysis(self, law_id: str) -> bool:
        return law_id in self.cached

    async def get_law_analysis(self, law_id: str) -> LawAnalysis:
        return (await self.fetch_law_analysis(law_id)).analysis

    async def fetch_law_analysis(self, law_id: str) -> FetchedAnalysis:
        if law_id in self.cached:
            return FetchedAnalysis(self.analyses[law_id], None)
        if law_id in self.joins:
            number = self.joins[law_id]
        else:
            self.fetches_started += 1
            number = self.fetches_started
            self.requested.append(law_id)
        self.cached.add(law_id)
        return FetchedAnalysis(self.analyses[law_id], number, age=self.ages.get(law_id))


class PlainClient:
    """A client without fetch numbers (the tests' fakes, or another implementation)."""

    def __init__(self, analyses: dict[str, LawAnalysis]) -> None:
        self.analyses = analyses

    async def has_cached_analysis(self, law_id: str) -> bool:
        return False

    async def get_law_analysis(self, law_id: str) -> LawAnalysis:
        return self.analyses[law_id]


def stamped_catalogue(stamps: dict[str, datetime | None]) -> Catalogue:
    """A snapshot whose laws have the given update stamps."""
    laws = tuple(
        make_law(law_id, published=date(2020, 1, 1), updated_at=stamp)
        for law_id, stamp in stamps.items()
    )
    return Catalogue(laws=laws, fetched_at=NOW, newest_update=None)


def analysis_named(name: str) -> LawAnalysis:
    """A distinguishable analysis."""
    return LawAnalysis(notes=[name])


async def lookup_over(
    client: object,
    stamps: dict[str, datetime | None],
    store: RecordingStore | None = None,
) -> tuple[AnalysisLookup, StoreHolder, RecordingStore]:
    store = store if store is not None else RecordingStore()
    holder = StoreHolder(store)
    lookup = AnalysisLookup(
        client,  # type: ignore[arg-type]
        holder,
        stamped_catalogue(stamps),
        fetched_at=CALL_START,
    )
    return lookup, holder, store


async def test_a_fresh_analysis_is_stored_under_the_catalogue_stamp_and_the_call_start() -> None:
    client = NumberingClient({"A": analysis_named("a")})
    lookup, holder, store = await lookup_over(client, {"A": STAMP})

    analysis = await lookup.fetch("A")
    await holder.flush()

    assert analysis == analysis_named("a")
    # The call start is before the request: the stored time never claims a fresher fetch.
    assert store.analyses == [("A", STAMP, analysis_named("a"), CALL_START)]
    await holder.aclose()


async def test_an_analysis_served_by_the_http_cache_is_not_stored() -> None:
    # The cache records no time: the copy may predate the catalogue the stamp comes from.
    client = NumberingClient({"A": analysis_named("a")})
    client.cached.add("A")
    lookup, holder, store = await lookup_over(client, {"A": STAMP})

    assert await lookup.fetch("A") == analysis_named("a")
    await holder.flush()

    assert store.analyses == []
    await holder.aclose()


async def test_an_analysis_from_a_request_started_before_the_call_is_not_stored() -> None:
    # Joining a request that another call started earlier: it may predate the catalogue too.
    client = NumberingClient({"A": analysis_named("a"), "B": analysis_named("b")})
    client.joins["A"] = client.fetches_started
    lookup, holder, store = await lookup_over(client, {"A": STAMP, "B": STAMP})

    await lookup.fetch("A")
    await lookup.fetch("B")
    await holder.flush()

    assert [law_id for law_id, *_ in store.analyses] == ["B"]
    await holder.aclose()


async def test_a_law_outside_the_catalogue_or_without_a_stamp_is_neither_read_nor_stored() -> None:
    client = NumberingClient({"OUT": analysis_named("o"), "NOSTAMP": analysis_named("n")})
    store = RecordingStore()
    store.kept["OUT"] = (analysis_named("old"), STAMP)
    lookup, holder, _ = await lookup_over(client, {"NOSTAMP": None}, store)

    await lookup.look_up(["OUT", "NOSTAMP"])
    assert lookup.stored("OUT") is None
    assert await lookup.fetch("OUT") == analysis_named("o")
    assert await lookup.fetch("NOSTAMP") == analysis_named("n")
    await holder.flush()

    assert store.reads == []
    assert store.analyses == []
    await holder.aclose()


async def test_look_up_reads_one_batch_with_the_catalogue_stamps() -> None:
    store = RecordingStore()
    store.kept["A"] = (analysis_named("a"), STAMP)
    store.kept["B"] = (analysis_named("b"), STAMP)  # stored under an older stamp than now
    client = NumberingClient({})
    lookup, holder, _ = await lookup_over(client, {"A": STAMP, "B": OTHER_STAMP, "C": STAMP}, store)

    await lookup.look_up(["A", "B", "C"])
    await lookup.look_up(["A", "C"])  # already asked: no second read

    assert store.reads == [[("A", STAMP), ("B", OTHER_STAMP), ("C", STAMP)]]
    assert lookup.stored("A") == analysis_named("a")
    assert lookup.stored("B") is None  # its stamp moved: not current any more
    assert lookup.stored("C") is None
    await holder.aclose()


async def test_a_store_that_raises_on_read_finds_nothing(caplog: pytest.LogCaptureFixture) -> None:
    class BrokenReads(RecordingStore):
        async def read_analyses(
            self, requests: Sequence[tuple[str, datetime | None]]
        ) -> dict[str, StoredAnalysis]:
            raise RuntimeError("read exploded")

    lookup, holder, _ = await lookup_over(NumberingClient({}), {"A": STAMP}, BrokenReads())

    await lookup.look_up(["A"])

    assert lookup.stored("A") is None
    assert "read exploded" in caplog.text
    await holder.aclose()


async def test_a_client_without_fetch_numbers_is_read_through_but_never_stored() -> None:
    store = RecordingStore()
    store.kept["A"] = (analysis_named("kept"), STAMP)
    lookup, holder, _ = await lookup_over(
        PlainClient({"B": analysis_named("b")}), {"A": STAMP, "B": STAMP}, store
    )

    await lookup.look_up(["A", "B"])
    assert lookup.stored("A") == analysis_named("kept")
    assert await lookup.fetch("B") == analysis_named("b")
    await holder.flush()

    assert store.analyses == []
    await holder.aclose()


async def test_without_a_store_nothing_is_read_or_queued() -> None:
    client = NumberingClient({"A": analysis_named("a")})

    for holder in (None, StoreHolder(NullStore())):
        lookup = AnalysisLookup(client, holder, stamped_catalogue({"A": STAMP}), fetched_at=NOW)
        await lookup.look_up(["A"])
        assert lookup.stored("A") is None
        assert await lookup.fetch("A") == analysis_named("a")
        assert holder is None or holder.pending == 0


# --- the BOE's front cache (api-notes 9) ---------------------------------------------------------


@pytest.mark.parametrize(
    ("age", "stored"),
    [(None, True), ("0", True), (" 0 ", True), ("52", False), ("soon", False), ("-1", False)],
)
async def test_only_a_response_no_front_cache_held_is_stored(age: str | None, stored: bool) -> None:
    # A front-cached body can predate the stamp listed seconds before the request.
    client = NumberingClient({"A": analysis_named("a")})
    if age is not None:
        client.ages["A"] = age
    lookup, holder, store = await lookup_over(client, {"A": STAMP})

    assert await lookup.fetch("A") == analysis_named("a")  # used either way
    await holder.flush()

    assert [law_id for law_id, *_ in store.analyses] == (["A"] if stored else [])
    await holder.aclose()


# --- the memo of confirmed hits ------------------------------------------------------------------


class Ticker:
    """A settable monotonic clock."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_a_confirmed_hit_is_not_read_again_by_a_later_call() -> None:
    store = RecordingStore()
    store.kept["A"] = (analysis_named("a"), STAMP)
    holder = StoreHolder(store)
    catalogue = stamped_catalogue({"A": STAMP, "B": STAMP})

    first = AnalysisLookup(NumberingClient({}), holder, catalogue, fetched_at=NOW)
    await first.look_up(["A", "B"])
    second = AnalysisLookup(NumberingClient({}), holder, catalogue, fetched_at=NOW)
    await second.look_up(["A", "B"])

    # The second call asks the store only for B, which was not stored; A comes from the memo.
    assert store.reads == [[("A", STAMP), ("B", STAMP)], [("B", STAMP)]]
    assert second.stored("A") == analysis_named("a")
    await holder.aclose()


async def test_a_moved_stamp_makes_a_memo_entry_unreachable() -> None:
    store = RecordingStore()
    store.kept["A"] = (analysis_named("a"), STAMP)
    holder = StoreHolder(store)
    await AnalysisLookup(
        NumberingClient({}), holder, stamped_catalogue({"A": STAMP}), fetched_at=NOW
    ).look_up(["A"])

    later = AnalysisLookup(
        NumberingClient({}), holder, stamped_catalogue({"A": OTHER_STAMP}), fetched_at=NOW
    )
    await later.look_up(["A"])

    assert later.stored("A") is None
    assert store.reads[-1] == [("A", OTHER_STAMP)]
    assert holder.remembered("A", STAMP) is None  # dropped, not kept beside the new stamp
    await holder.aclose()


async def test_switching_the_store_forgets_the_memo() -> None:
    # "Off" must mean that no call uses stored data any more, the memo included.
    store = RecordingStore()
    holder = StoreHolder(store)
    holder.remember("A", STAMP, analysis_named("a"))

    holder.current = NullStore()
    off = AnalysisLookup(
        NumberingClient({}), holder, stamped_catalogue({"A": STAMP}), fetched_at=NOW
    )
    await off.look_up(["A"])
    assert off.stored("A") is None

    holder.current = store
    assert holder.remembered("A", STAMP) is None
    await holder.aclose()


async def test_a_store_that_switched_itself_off_is_bypassed_memo_included() -> None:
    class Off(RecordingStore):
        @property
        def active(self) -> bool:
            return False

    holder = StoreHolder(RecordingStore())
    holder.remember("A", STAMP, analysis_named("a"))
    holder.current = Off()  # as a switch would, so the memo is gone too
    holder.remember("A", STAMP, analysis_named("a"))  # and nothing is kept while it is off
    lookup = AnalysisLookup(
        NumberingClient({}), holder, stamped_catalogue({"A": STAMP}), fetched_at=NOW
    )

    await lookup.look_up(["A"])

    assert lookup.stored("A") is None
    await holder.aclose()


async def test_the_memo_is_bounded_by_references_and_keeps_what_it_has_when_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storework, "MEMO_MAX_REFERENCES", 10)
    holder = StoreHolder(RecordingStore())
    four_refs = LawAnalysis.model_validate(
        {
            "later": [
                {"law_id": f"X{n}", "relation": {"code": "270", "text": "SE MODIFICA"}, "text": "t"}
                for n in range(4)
            ]
        }
    )

    holder.remember("A", STAMP, four_refs)  # weight 5 (one per reference, one for the law)
    holder.remember("B", STAMP, four_refs)  # 10: full
    holder.remember("C", STAMP, analysis_named("c"))  # refused: the first entries stay

    # A call examines laws in the same order every time, so the first entries are the ones the
    # next call meets first; evicting them for later ones would bring the stall back.
    assert holder.remembered("A", STAMP) == four_refs
    assert holder.remembered("B", STAMP) == four_refs
    assert holder.remembered("C", STAMP) is None
    await holder.aclose()


async def test_memo_entries_expire_and_make_room(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storework, "MEMO_MAX_REFERENCES", 2)
    ticker = Ticker()
    holder = StoreHolder(RecordingStore(), clock=ticker)
    holder.remember("A", STAMP, analysis_named("a"))
    holder.remember("B", STAMP, analysis_named("b"))

    ticker.now = storework.MEMO_TTL + 1
    holder.remember("C", STAMP, analysis_named("c"))

    assert holder.remembered("A", STAMP) is None
    assert holder.remembered("C", STAMP) == analysis_named("c")
    await holder.aclose()


# --- a store read never outlasts the call --------------------------------------------------------


class HangingReads(RecordingStore):
    """Reads that never answer (a hung file system)."""

    async def read_analyses(
        self, requests: Sequence[tuple[str, datetime | None]]
    ) -> dict[str, StoredAnalysis]:
        self.reads.append(list(requests))
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


async def test_a_read_is_cut_at_the_time_given_and_counts_as_not_stored() -> None:
    lookup, holder, store = await lookup_over(NumberingClient({}), {"A": STAMP}, HangingReads())

    await asyncio.wait_for(lookup.look_up(["A"], timeout=0.05), timeout=2)

    assert lookup.stored("A") is None
    assert len(store.reads) == 1
    await holder.aclose()


# --- closing ------------------------------------------------------------------------------------


async def test_closing_passes_on_its_own_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    # A worker that takes its time to stop: closing waits for it, and a cancellation of the
    # closing itself, arriving meanwhile, must not be swallowed.
    monkeypatch.setattr(storework, "SHUTDOWN_GRACE", 0.01)
    release = asyncio.Event()
    stopping = asyncio.Event()

    class Stubborn(RecordingStore):
        async def replace_catalogue(self, laws: Sequence[LawSummary]) -> bool:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopping.set()
                await release.wait()
                raise
            return True

    holder = StoreHolder(Stubborn())
    holder.replace_catalogue_later(catalogue_of("A"))
    await asyncio.sleep(0)
    closing = asyncio.create_task(holder.aclose())
    await stopping.wait()

    closing.cancel()
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await closing
