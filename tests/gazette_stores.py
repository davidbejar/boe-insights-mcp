"""In-memory stand-ins for the store's gazette days, shared by the tests of package 2.

``MemoryGazetteStore`` implements the whole ``store.Store`` protocol with the gazette days in a
dict, and records every gazette operation it is asked for, so a test can say exactly how often the
"file" was opened and with which days. Its law operations hold nothing. Variants are busy (answers
as a locked file does: nothing read, nothing written), raise (against the store's promise) or hang
(a hung file system). None needs ``duckdb``, so the tests that use them run in the CI job without
it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from boe_insights_mcp.models import DailySummary, LawAnalysis, LawSummary
from boe_insights_mcp.store import (
    GazetteDayEntry,
    GazetteDeletion,
    StoredAnalysis,
    StoredGazetteDay,
    StoreStatus,
)

__all__ = [
    "BusyGazetteStore",
    "HangingGazetteStore",
    "MemoryGazetteStore",
    "RaisingGazetteStore",
    "Write",
]


@dataclass(frozen=True)
class Write:
    """One gazette write the store was asked for."""

    day: date
    summary: DailySummary | None
    fetched_at: datetime
    keep_issue: bool


class MemoryGazetteStore:
    """A store that is on, keeps gazette days in memory and records every gazette operation.

    ``days`` maps a stored day to its ``StoredGazetteDay``; ``seed`` adds one. ``presence``,
    ``reads`` and ``touches`` record the days of each operation, ``writes`` each write.
    """

    def __init__(self) -> None:
        self.days: dict[date, StoredGazetteDay] = {}
        self.presence: list[list[date]] = []
        self.reads: list[list[date]] = []
        self.writes: list[Write] = []
        self.touches: list[tuple[list[date], datetime]] = []

    def seed(
        self,
        day: date,
        summary: DailySummary | None,
        *,
        fetched_at: datetime = datetime(2026, 11, 1, 9, 0, tzinfo=UTC),
        last_read_at: datetime | None = None,
    ) -> None:
        """Store ``day`` as if an earlier call had written (and maybe read) it."""
        self.days[day] = StoredGazetteDay(
            day, summary, fetched_at, last_read_at if last_read_at is not None else fetched_at
        )

    @property
    def active(self) -> bool:
        return True

    async def replace_catalogue(self, laws: Sequence[LawSummary]) -> bool:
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
        return True

    async def read_gazette_days(self, days: Collection[date]) -> dict[date, StoredGazetteDay]:
        wanted = sorted(set(days))
        self.reads.append(wanted)
        await asyncio.sleep(0)
        return {day: self.days[day] for day in wanted if day in self.days}

    async def stored_gazette_days(self, days: Collection[date]) -> dict[date, GazetteDayEntry]:
        wanted = sorted(set(days))
        self.presence.append(wanted)
        await asyncio.sleep(0)
        return {
            day: GazetteDayEntry(
                day=day,
                has_issue=kept.summary is not None,
                items=0 if kept.summary is None else len(kept.summary.items),
                fetched_at=kept.fetched_at,
                last_read_at=kept.last_read_at,
            )
            for day in wanted
            if (kept := self.days.get(day)) is not None
        }

    async def write_gazette_day(
        self,
        day: date,
        summary: DailySummary | None,
        *,
        fetched_at: datetime,
        keep_issue: bool = False,
    ) -> bool:
        self.writes.append(Write(day, summary, fetched_at, keep_issue))
        await asyncio.sleep(0)
        held = self.days.get(day)
        if keep_issue and summary is None and held is not None and held.summary is not None:
            return False
        self.days[day] = StoredGazetteDay(day, summary, fetched_at, fetched_at)
        return True

    async def touch_gazette_days(self, days: Collection[date], read_at: datetime) -> bool:
        self.touches.append((sorted(set(days)), read_at))
        await asyncio.sleep(0)
        for day in days:
            kept = self.days.get(day)
            if kept is not None and kept.last_read_at < read_at:
                self.days[day] = StoredGazetteDay(day, kept.summary, kept.fetched_at, read_at)
        return True

    async def preview_gazette_deletion(self, read_before: datetime) -> GazetteDeletion | None:
        return None

    async def delete_gazette_days(self, read_before: datetime) -> GazetteDeletion | None:
        return None

    async def status(self) -> StoreStatus:
        return StoreStatus(active=True, path=None, reason=None)


class BusyGazetteStore(MemoryGazetteStore):
    """A store whose file another process keeps locked: it finds nothing and writes nothing."""

    async def read_gazette_days(self, days: Collection[date]) -> dict[date, StoredGazetteDay]:
        await super().read_gazette_days(days)
        return {}

    async def stored_gazette_days(self, days: Collection[date]) -> dict[date, GazetteDayEntry]:
        await super().stored_gazette_days(days)
        return {}

    async def write_gazette_day(
        self,
        day: date,
        summary: DailySummary | None,
        *,
        fetched_at: datetime,
        keep_issue: bool = False,
    ) -> bool:
        self.writes.append(Write(day, summary, fetched_at, keep_issue))
        return False

    async def touch_gazette_days(self, days: Collection[date], read_at: datetime) -> bool:
        self.touches.append((sorted(set(days)), read_at))
        return False


class RaisingGazetteStore(MemoryGazetteStore):
    """Every gazette operation raises, against the store's promise never to."""

    async def read_gazette_days(self, days: Collection[date]) -> dict[date, StoredGazetteDay]:
        await super().read_gazette_days(days)
        raise RuntimeError("broken store")

    async def stored_gazette_days(self, days: Collection[date]) -> dict[date, GazetteDayEntry]:
        await super().stored_gazette_days(days)
        raise RuntimeError("broken store")

    async def write_gazette_day(
        self,
        day: date,
        summary: DailySummary | None,
        *,
        fetched_at: datetime,
        keep_issue: bool = False,
    ) -> bool:
        self.writes.append(Write(day, summary, fetched_at, keep_issue))
        raise RuntimeError("broken store")

    async def touch_gazette_days(self, days: Collection[date], read_at: datetime) -> bool:
        self.touches.append((sorted(set(days)), read_at))
        raise RuntimeError("broken store")


class HangingGazetteStore(MemoryGazetteStore):
    """Reads and the presence check never answer (a hung file system); writes are dropped."""

    async def read_gazette_days(self, days: Collection[date]) -> dict[date, StoredGazetteDay]:
        await super().read_gazette_days(days)
        await asyncio.Event().wait()
        return {}

    async def stored_gazette_days(self, days: Collection[date]) -> dict[date, GazetteDayEntry]:
        await super().stored_gazette_days(days)
        await asyncio.Event().wait()
        return {}
