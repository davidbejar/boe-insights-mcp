"""Tests of ``storework``: the store the tools use now and the writes that run behind them.

Fake stores stand in for the DuckDB one, so nothing here needs ``duckdb``; the stores record what
they are asked to do, and some of them fail, raise or hang on purpose. Nothing sleeps longer than a
few milliseconds.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, date, datetime

import pytest

from boe_insights_mcp import storework
from boe_insights_mcp.catalogue import Catalogue
from boe_insights_mcp.models import LawAnalysis, LawSummary
from boe_insights_mcp.store import NullStore, StoredAnalysis, StoreStatus
from boe_insights_mcp.storework import StoreHolder
from tests.laws import make_law

NOW = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)


class RecordingStore:
    """A store that is on and records every write; ``gate`` holds writes until it is set."""

    def __init__(self) -> None:
        self.catalogues: list[tuple[str, ...]] = []
        self.analyses: list[tuple[str, datetime | None, LawAnalysis, datetime]] = []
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
        return None

    async def read_analyses(
        self, requests: Sequence[tuple[str, datetime | None]]
    ) -> dict[str, StoredAnalysis]:
        return {}

    async def write_analysis(
        self, law_id: str, stamp: datetime | None, analysis: LawAnalysis, *, fetched_at: datetime
    ) -> bool:
        await self._hold()
        self.analyses.append((law_id, stamp, analysis, fetched_at))
        return True

    async def status(self) -> StoreStatus:
        return StoreStatus(active=True, path=None, reason=None)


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
