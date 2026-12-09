"""How the running server uses the optional store: the active store, what is read and written.

``store`` is the store itself (a DuckDB file, or ``NullStore`` when it is off) and never raises.
This module is the server's side of it. :class:`StoreHolder` lives in the server lifespan beside
the client and the ``catalogue.CatalogueStore``: it holds the store the tools use now
(``current``, read at use time, so a later settings tool can switch it while the server runs) and
one background worker that performs the writes, one at a time, so that no tool ever waits for the
file.

What is written: every new catalogue snapshot (``catalogue.CatalogueStore`` calls
:meth:`StoreHolder.replace_catalogue_later` through its ``on_download`` hook), and every amendment
analysis that a tool call fetched from the BOE after its catalogue was listed. The tools keep
counting from the snapshot in memory; the table is a copy for later use, and whether the copy is
made never changes a result.

What is read: :class:`AnalysisLookup` is one call's way to a law's ``/analisis``, for
``trends.most_amended_laws`` and ``amendment_chains.explore_amendment_chain``: the client's HTTP
cache first, then the store (only under the law's current stamp in the call's catalogue), then
the BOE. :class:`GazetteLookup` is one call's way to a day of the gazette, for the three tools
that read days (``gazette.daily_summary``, ``gazette.scan_gazette`` and
``saved_searches.check_saved_searches``), in the same order; it keeps every past day it obtains
as final (issued, or settled as having none), moves the last-read stamp of the stored days it
reads, and carries the forced re-read of one day.

Layering: ``server`` creates the holder (``store.create_store``) and wires it to the catalogue
store and to the use cases; the lookups call ``client`` for what the store does not hold.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol, TypeVar, runtime_checkable

from boe_insights_mcp import store as stores
from boe_insights_mcp.catalogue import Catalogue
from boe_insights_mcp.client import (
    FIRST_SUMMARY_DAY,
    FetchedAnalysis,
    FetchedSummary,
    SummaryReread,
    absence_is_settled,
)
from boe_insights_mcp.clock import madrid_today
from boe_insights_mcp.models import DailySummary, LawAnalysis
from boe_insights_mcp.store import GazetteDayEntry, NullStore, Store, StoredGazetteDay

__all__ = [
    "GAZETTE_READ_LIMIT",
    "MAX_PENDING_GAZETTE_DAYS",
    "MAX_PENDING_WRITES",
    "MEMO_MAX_REFERENCES",
    "MEMO_TTL",
    "SHUTDOWN_GRACE",
    "STORE_READ_CHUNK",
    "AnalysisLookup",
    "AnalysisSource",
    "GazetteLookup",
    "NumberedAnalysisSource",
    "RereadDay",
    "RereadingSummarySource",
    "StoreHolder",
    "SummarySource",
]

_T = TypeVar("_T")

_LOG = logging.getLogger(__name__)

MAX_PENDING_WRITES = 500
"""Writes that may wait for the worker; one more is dropped (and logged) instead of queued.

A call of ``most_amended_laws`` fetches at most 60 analyses and one of ``explore_amendment_chain``
at most 50, so this holds several concurrent calls' worth. It bounds the memory a flood of writes
could pin when the file is slow or locked; a dropped write only costs a later request. Gazette
days, far larger each, have a smaller bound of their own (``MAX_PENDING_GAZETTE_DAYS``).
"""

MAX_PENDING_GAZETTE_DAYS = 31
"""Gazette-day writes that may wait for the worker at once, within ``MAX_PENDING_WRITES``.

One more is dropped (logged at debug level) and not marked as read today: the day is simply
stored the next time a call reads it, from the HTTP cache, which keeps a past day for a month.
A queued day holds its parsed summary, about 0.5 MB for a day of 280 items, and the writer
(about 18 ms a day) falls far behind a scan of days the HTTP cache serves. Measured on a 366-day
scan of 280-item days over a warm cache and an empty store: without this bound 314 days queued
up and the process peaked at 368 MB resident against 109 MB with no writes at all; with it, at
182 MB (158 MB with a bound of 1: the rest is DuckDB writing), and that first scan stored 83 of
the days. 31 days hold about 16 MB, and are what one call may request from the BOE
(``gazette.MAX_REQUESTED_DAYS``). Read at call time, so tests can lower it.
"""

STORE_READ_CHUNK = 100
"""Laws per batch read when a call reads its candidates from the store a chunk at a time.

One read of 100 analyses of about 45 references each took about 30 ms on the development machine
(200: 80 ms), well inside the store's ``READ_MAX_WAIT`` of 0.5 s, and a call that stops early
(budget or time) has not read far ahead of where it stopped.
"""

MEMO_MAX_REFERENCES = 20_000
"""How much the memo of confirmed store hits may hold: one unit per law plus one per reference.

Measured on the recorded analyses (``tracemalloc``, parsed models): about 1.2 KiB per law and 1.25
KiB per reference (Ley 40/2015, 43 references: 52 KiB; RDL 8/2020, 44: 54 KiB). So this is about
25 MB at most. All 12 500 laws of the catalogue would take hundreds of MB at their usual 10 to 40
references, so the memo covers a part: roughly the first 500 to 2 000 laws of a ranking, which is
the part a repeated call meets first (see :meth:`StoreHolder.remember`).
"""

MEMO_TTL = 6 * 3600.0
"""Seconds a memo entry is used; the same lifetime as an analysis in the HTTP cache
(``client.ANALYSIS_TTL``), which the memo stands in for after a store read."""

GAZETTE_READ_LIMIT = 1.0
"""Seconds one gazette operation of the store may take before the call stops using the store.

The store bounds its own wait (``store.READ_MAX_WAIT``, 0.5 s) but gives an operation that has
started ``store.STUCK_MARGIN`` more before taking it to be hung: 5.5 s in all. A month of days
reads in about 50 ms (``store.GAZETTE_READ_CHUNK``) and a day from the BOE costs 1 to 2 s
(api-notes, fourth probe), so a second covers every wait worth having and caps what a hung file
system costs one call.
"""

SHUTDOWN_GRACE = 2.0
"""Seconds the server waits at shutdown for queued writes before abandoning the rest.

One write takes about 16 ms and a catalogue replacement about 0.3 s (api-notes, "DuckDB file
locking"), so this lets a normal backlog land without making a stopping server feel stuck.
"""


@dataclass(frozen=True)
class _Memo:
    """One confirmed store hit: the stamp it matched, the analysis, its weight and its time."""

    stamp: datetime
    analysis: LawAnalysis
    weight: int
    since: float


@dataclass(frozen=True)
class _Job:
    """One queued write: its label (for the log), how to run it, and what to undo if not done.

    ``undo`` runs when the write is dropped, refused, failed or cut short; most writes have none.
    """

    label: str
    run: Callable[[Store], Awaitable[bool]]
    undo: Callable[[], None] | None = None
    gazette_day: bool = False
    """Whether it counts against ``MAX_PENDING_GAZETTE_DAYS``."""


class StoreHolder:
    """The store the tools use now, and the worker that writes to it in the background.

    Create it inside the running event loop (the server lifespan) and close it with
    :meth:`aclose` when the server stops.
    """

    def __init__(self, store: Store, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Hold ``store``; the worker starts with the first write. ``clock`` ages the memo."""
        self._current: Store = store
        self._clock = clock
        self._queue: asyncio.Queue[_Job] = asyncio.Queue(MAX_PENDING_WRITES)
        self._worker: asyncio.Task[None] | None = None
        self._closed = False
        self._pending = 0
        self._pending_days = 0
        # Laws whose analysis the store has confirmed under a stamp, in the order they came in.
        self._memo: OrderedDict[str, _Memo] = OrderedDict()
        self._memo_weight = 0
        # Gazette days whose last-read stamp this process has queued to move (or written) on
        # ``_read_on``, a Madrid day, and not seen fail: see :meth:`read_today`. ``_read_epoch``
        # changes whenever the memo starts afresh, so that a late undo cannot touch the new one.
        self._read_on: date | None = None
        self._read_days: set[date] = set()
        self._read_epoch = 0

    @property
    def current(self) -> Store:
        """The active store. Read at use time; replacing it redirects writes still queued."""
        return self._current

    @current.setter
    def current(self, store: Store) -> None:
        """Make ``store`` the active one (``storechoice.StoreSwitch``) and forget the memo."""
        # The memo holds what the previous store confirmed. Switched off, no call may use stored
        # data any more, the memo included; switched to a new store, it must confirm for itself.
        self._current = store
        self._memo.clear()
        self._memo_weight = 0
        # The stamps were queued for the previous store; the new one keeps its own.
        self._reset_reads(None)

    def remembered(self, law_id: str, stamp: datetime) -> LawAnalysis | None:
        """The analysis the store confirmed for ``law_id`` under exactly ``stamp``, if remembered.

        An entry under another stamp, or older than ``MEMO_TTL``, is dropped and not returned.
        """
        entry = self._memo.get(law_id)
        if entry is None:
            return None
        if entry.stamp != stamp or self._clock() - entry.since >= MEMO_TTL:
            # A moved stamp makes the entry useless for good (stamps are compared for equality,
            # as by the store); it would otherwise sit in the memo until it expired.
            self._forget(law_id)
            return None
        return entry.analysis

    def remember(self, law_id: str, stamp: datetime, analysis: LawAnalysis) -> None:
        """Keep a store hit for later calls, if it fits in ``MEMO_MAX_REFERENCES``.

        When it does not fit even after expired entries are dropped, it is not kept.
        """
        if not self._current.active:
            return
        self._forget(law_id)
        weight = 1 + len(analysis.earlier) + len(analysis.later)
        if self._memo_weight + weight > MEMO_MAX_REFERENCES:
            self._drop_expired()
        if self._memo_weight + weight > MEMO_MAX_REFERENCES:
            # Full: the new entry is refused rather than an old one evicted. A ranking examines
            # its candidates in the same order on every call, so the entries kept first are the
            # ones the next call meets first. Evicting them for later ones (least recently used)
            # would, on a set larger than the memo, throw out exactly what the next call needs
            # first, and repeated calls would stall again (each re-reading the same leading
            # laws until its time ran out). Entries leave by age, by a moved stamp, or by a
            # switch of store.
            return
        self._memo[law_id] = _Memo(stamp, analysis, weight, self._clock())
        self._memo_weight += weight

    def _forget(self, law_id: str) -> None:
        """Drop the memo entry of ``law_id``, if any."""
        entry = self._memo.pop(law_id, None)
        if entry is not None:
            self._memo_weight -= entry.weight

    def _drop_expired(self) -> None:
        """Drop the memo entries older than ``MEMO_TTL`` (they are in arrival order)."""
        now = self._clock()
        while self._memo:
            law_id, entry = next(iter(self._memo.items()))
            if now - entry.since < MEMO_TTL:
                return
            self._forget(law_id)

    @property
    def pending(self) -> int:
        """Writes queued and not yet finished (the running one included)."""
        return self._pending

    @property
    def pending_gazette_days(self) -> int:
        """Of :attr:`pending`, the gazette-day writes (``MAX_PENDING_GAZETTE_DAYS`` at most)."""
        return self._pending_days

    def replace_catalogue_later(self, catalogue: Catalogue) -> None:
        """Queue the replacement of the store's catalogue table by ``catalogue``; never blocks.

        Meant as ``CatalogueStore``'s ``on_download`` hook, so it runs for every snapshot this
        process builds, including one built from pages a previous process left in the disk cache.
        """
        # Why a snapshot from the disk cache is copied too, although an earlier process may have
        # written the very same listing: the table should hold what this process counts with,
        # and a replacement that another process dropped (lock timeout, store switched off then)
        # is healed this way. It costs about 0.25 s on the store's own thread, once a day. The
        # price, accepted while nothing reads the table: a process whose disk cache holds an
        # older listing than another process's can put that older listing back.
        laws = catalogue.laws
        self._enqueue("catalogue replacement", lambda store: store.replace_catalogue(laws))

    def write_analysis_later(
        self, law_id: str, stamp: datetime, analysis: LawAnalysis, *, fetched_at: datetime
    ) -> None:
        """Queue ``analysis`` to be stored for ``law_id`` under ``stamp``; never blocks.

        The caller vouches for the pairing (see :class:`AnalysisLookup`): ``stamp`` was seen in
        the catalogue before the analysis was requested, and ``fetched_at`` is no later than the
        request.
        """
        self._enqueue(
            f"analysis of {law_id}",
            lambda store: store.write_analysis(law_id, stamp, analysis, fetched_at=fetched_at),
        )

    def write_gazette_day_later(
        self,
        day: date,
        summary: DailySummary | None,
        *,
        fetched_at: datetime,
        today: date,
        keep_issue: bool = False,
        bounded: bool = True,
    ) -> None:
        """Queue ``day`` to be stored with ``summary`` (``None``: no issue); never blocks.

        The caller vouches that the day is final enough to keep (see :class:`GazetteLookup`).
        ``today`` is the caller's Madrid day: the write starts the day's last-read stamp at
        ``fetched_at``, so the day counts as read today (:meth:`read_today`). A ``bounded`` write
        beyond ``MAX_PENDING_GAZETTE_DAYS`` waiting ones is dropped, and the day not marked.
        """
        if bounded and self._pending_days >= MAX_PENDING_GAZETTE_DAYS:
            # Checked before marking, so a dropped day is not taken for stamped today.
            _LOG.debug(
                "store gazette day %s dropped: %d days already waiting", day, self._pending_days
            )
            return
        self._enqueue(
            f"gazette day {day.isoformat()}",
            lambda store: store.write_gazette_day(
                day, summary, fetched_at=fetched_at, keep_issue=keep_issue
            ),
            self._mark_read([day], today),
            gazette_day=True,
        )

    def touch_gazette_days_later(
        self, days: Collection[date], read_at: datetime, *, today: date
    ) -> None:
        """Queue one move of the last-read stamp of the stored ``days`` to ``read_at``.

        Never blocks; nothing is queued for no days. ``today`` is the caller's Madrid day.
        """
        wanted = sorted(set(days))
        if not wanted:
            return
        self._enqueue(
            f"last-read stamp of {len(wanted)} gazette days",
            lambda store: store.touch_gazette_days(wanted, read_at),
            self._mark_read(wanted, today),
        )

    def read_today(self, day: date, today: date) -> bool:
        """Whether this process has queued ``day``'s stamp (or its write) on ``today``.

        A stamp or write that was dropped, or that the store did not take, no longer counts.
        """
        # Why a memo: a call learns a day's stamp from the store, but its touch lands later, in
        # the background. Without this, every call made before the first touch lands would find
        # the old stamp and queue a touch of its own, and the "at most once a day" would not hold.
        return self._read_on == today and day in self._read_days

    def forget_reads(self) -> None:
        """Forget which days this process stamped today (after ``store_settings`` deleted days)."""
        # A deleted day the memo still held would never be touched again today: stored again
        # with an older stamp (another process's copy), it would look unread to the next
        # deletion. Forgetting costs at most one extra touch per day read again today.
        self._reset_reads(None)

    def _reset_reads(self, on: date | None) -> None:
        """Start the memo of days stamped afresh, for the Madrid day ``on``."""
        self._read_on = on
        self._read_days = set()
        self._read_epoch += 1

    def _mark_read(self, days: Iterable[date], today: date) -> Callable[[], None] | None:
        """Remember ``days`` as stamped on ``today``; a new day forgets the previous one's.

        Returns the undo to run if the job carrying the stamp is not done, or ``None`` when
        nothing was marked: ``today`` is older than the memo's day.
        """
        # Why marked when queued and undone when not done, rather than marked once done: while a
        # touch waits in the queue (seconds behind a locked file), every call reading the same
        # day would otherwise queue a touch of its own, one per call. Marked at once, the calls
        # behind it queue nothing; undone, the next read of the day queues one again. A store
        # that keeps refusing therefore costs one queued touch per day at a time, never a flood,
        # and a stamp it refused is retried the same Madrid day instead of being taken for
        # done, which would let a deletion "not read since today" take a day read today.
        if self._read_on is not None and today < self._read_on:
            # A call that began on an earlier Madrid day and finished after one of a later day:
            # its stamp is of that earlier day (the store only moves stamps forward), so it says
            # nothing about today, and it must not throw away what the later day's calls marked.
            return None
        if self._read_on != today:
            self._reset_reads(today)
        epoch = self._read_epoch
        # Only the days this job adds are its to undo: a day already marked belongs to an earlier
        # job, which undoes it itself if it fails.
        added = [day for day in dict.fromkeys(days) if day not in self._read_days]
        self._read_days.update(added)

        def undo() -> None:
            """Forget the days this job marked, unless the memo started afresh since."""
            if self._read_epoch == epoch:
                self._read_days.difference_update(added)

        return undo

    async def flush(self) -> None:
        """Wait until every queued write has run (tests).

        The server waits with :meth:`flush_within` before a deletion and with :meth:`aclose` at
        shutdown, both bounded.
        """
        await self._queue.join()

    async def flush_within(self, seconds: float) -> bool:
        """Wait up to ``seconds`` for every queued write to run; whether they all did.

        Nothing is dropped when time runs out: the writes stay queued and run later.
        """
        try:
            # Cancelling the wait at the limit cancels only this waiter, never the worker.
            await asyncio.wait_for(self._queue.join(), seconds)
        except TimeoutError:
            return False
        return True

    async def aclose(self) -> None:
        """Let queued writes finish for up to ``SHUTDOWN_GRACE`` seconds, then stop the worker.

        Safe to call more than once; nothing is queued afterwards.
        """
        self._closed = True
        worker = self._worker
        if worker is None or worker.done():
            return
        try:
            await asyncio.wait_for(self._queue.join(), SHUTDOWN_GRACE)
        except TimeoutError:
            _LOG.info("stopping with %d store writes not done; they are dropped", self._pending)
        finally:
            # Cancelling a store operation is safe: one still waiting in the store's line is
            # withdrawn and never runs; one already running finishes its transaction (commit or
            # rollback, never half) on the store's own thread, and if the process exits first
            # that thread dies with it, which leaves the file sound (api-notes, "DuckDB file
            # locking", "Kill").
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                # The worker's own cancellation ends here. But the same exception also arrives
                # when this closing is itself cancelled while it waits (a shutdown cut short),
                # and that one must go on to the caller.
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            finally:
                # Jobs the worker never reached are dropped; empty the queue so ``pending`` says
                # so.
                while not self._queue.empty():
                    self._done(self._queue.get_nowait())

    def _done(self, job: _Job) -> None:
        """Count ``job`` as finished (run, failed or dropped)."""
        self._pending -= 1
        if job.gazette_day:
            self._pending_days -= 1
        self._queue.task_done()

    def _enqueue(
        self,
        label: str,
        run: Callable[[Store], Awaitable[bool]],
        undo: Callable[[], None] | None = None,
        *,
        gazette_day: bool = False,
    ) -> None:
        """Queue one write for the worker, or drop it when there is no point or no room.

        ``undo`` runs when the write is dropped here, or later when it is not done.
        ``gazette_day`` counts it against ``MAX_PENDING_GAZETTE_DAYS``.
        """
        if self._closed or not self._current.active:
            # Off (``NullStore``) or switched itself off: nothing to do, not even a task.
            if undo is not None:
                undo()
            return
        try:
            self._queue.put_nowait(_Job(label, run, undo, gazette_day))
        except asyncio.QueueFull:
            _LOG.info("store %s dropped: %d writes already waiting", label, MAX_PENDING_WRITES)
            if undo is not None:
                undo()
            return
        self._pending += 1
        if gazette_day:
            self._pending_days += 1
        if self._worker is None or self._worker.done():
            # The worker belongs to the holder, not to the tool call or download that queued the
            # first write: cancelling that call must not cancel writes queued by others.
            self._worker = asyncio.get_running_loop().create_task(
                self._work(), name="boe-insights-store-writes"
            )

    async def _work(self) -> None:
        """Run the queued writes one after another, for as long as the holder lives."""
        # One at a time on purpose: the store bounds each operation's wait from the moment it is
        # submitted (``store.WRITE_MAX_WAIT``), so a burst submitted at once would queue inside
        # the store and the tail of it would run out of time and be dropped.
        while True:
            job = await self._queue.get()
            done = False
            try:
                done = await job.run(self._current)
                if not done:
                    # Not an error: the store already logged and counted why (locked, off...).
                    _LOG.debug("store %s not done", job.label)
            except Exception:
                # ``Store`` promises never to raise; a store that breaks the promise must still
                # not stop the writes queued behind this one.
                _LOG.warning("store %s failed", job.label, exc_info=True)
            finally:
                # Also when the worker is cancelled at shutdown: the job may not have landed.
                if not done and job.undo is not None:
                    job.undo()
                self._done(job)


class AnalysisSource(Protocol):
    """The client method a lookup needs; ``BoeClient`` satisfies it (tests use fakes)."""

    async def get_law_analysis(self, law_id: str) -> LawAnalysis:
        """The analysis of one law."""
        ...


@runtime_checkable
class NumberedAnalysisSource(Protocol):
    """Optional client capability: saying which request produced an analysis.

    ``BoeClient`` has it. A client without it can still be read through, but nothing it returns
    is ever stored, because nothing proves the analysis was requested after the stamp was seen.
    """

    @property
    def fetches_started(self) -> int:
        """How many fetches the client has started."""
        ...

    async def fetch_law_analysis(self, law_id: str) -> FetchedAnalysis:
        """The analysis and the number of the request that produced it (``None``: cache)."""
        ...


class AnalysisLookup:
    """One tool call's way to a law's analysis: the HTTP cache, then the store, then the BOE.

    Built once the call has its catalogue snapshot. Every stamp comes from that snapshot, by law
    id: a law that is not in it (an id outside the consolidated collection, or a law added since)
    has no stamp, and is neither read from nor written to the store. The store is the one active
    when the call began; reads that fail count as "not stored".
    """

    def __init__(
        self,
        client: AnalysisSource,
        holder: StoreHolder | None,
        catalogue: Catalogue,
        *,
        fetched_at: datetime,
    ) -> None:
        """Prepare the lookup; ``fetched_at`` is a time no later than any request it will make.

        Callers pass the time their call began, which is before the catalogue was even loaded.
        """
        self._client = client
        self._holder = holder
        self._store: Store = holder.current if holder is not None else NullStore()
        self._stamps = {law.identifier: law.updated_at for law in catalogue.laws}
        self._fetched_at = fetched_at
        self._numbered = client if isinstance(client, NumberedAnalysisSource) else None
        # The pairing rule (api-notes, "Verified after the probe of 2026-11-30", "Design
        # reading"): an analysis may be stored only under a stamp seen at or before its request,
        # never one seen after, or a new stamp could be paired with an old analysis and then
        # served as current until the stamp moves again. The stamps here were listed before this
        # point (the snapshot is complete), so any request the client starts from now on is
        # younger than them. ``mark`` records "now" in the client's own order of requests: an
        # analysis whose request number is above it was requested after the stamps were seen.
        #
        # What is therefore never stored:
        #   - an analysis whose response a cache in front of the BOE held (``Age`` above 0, or
        #     unreadable; api-notes 9 and "Verified after the probe of 2026-11-30"): request
        #     order says nothing about how old such a body is, so it may predate the stamp. It is
        #     still used for the result, as without a store.
        #   - an analysis the HTTP cache served. ``ANALYSIS_TTL`` keeps it up to 6 hours and the
        #     cache entry records no fetch time (``cache.Cache`` holds bodies only), so it may
        #     predate this snapshot: the law may have changed in between, and the snapshot's
        #     newer stamp would then be paired with the older analysis. It would be safe only by
        #     reasoning about the TTL and the wall clock (every live entry younger than the
        #     snapshot), which would break silently if the TTL ever grew; the cost of not storing
        #     is that such a law is stored at its next real fetch, at most 6 hours later.
        #   - an analysis from a request that another call started before this mark (the
        #     client shares one request between concurrent callers): it may predate the
        #     snapshot for the same reason.
        self._mark = self._numbered.fetches_started if self._numbered is not None else None
        self._found: dict[str, LawAnalysis] = {}
        self._asked: set[str] = set()

    @property
    def reads(self) -> bool:
        """Whether looking in the store can find anything (an active store)."""
        return self._store.active

    async def look_up(self, law_ids: Iterable[str], *, timeout: float | None = None) -> None:
        """Read from the store, in one batch, those of ``law_ids`` not asked about before.

        Only laws with a stamp in the catalogue are asked for, each under that stamp; a law the
        holder's memo confirmed under that stamp is taken from there without a read. What is
        found is then given by :meth:`stored`. The read is abandoned after ``timeout`` seconds
        (the time the call has left), and then finds nothing.
        """
        if not self._store.active:
            return
        holder = self._holder
        wanted: list[tuple[str, datetime | None]] = []
        for law_id in law_ids:
            stamp = self._stamps.get(law_id)
            if stamp is None or law_id in self._asked:
                continue
            self._asked.add(law_id)
            remembered = (
                holder.remembered(law_id, stamp)
                if holder is not None and holder.current is self._store
                else None
            )
            if remembered is not None:
                self._found[law_id] = remembered
            else:
                wanted.append((law_id, stamp))
        if not wanted:
            return
        try:
            # The store bounds its own wait (``store.READ_MAX_WAIT``), but a read that has
            # started is given ``store.STUCK_MARGIN`` more before it is taken to be hung: 5.5 s
            # in all, longer than the margin the tools keep before their time limit. So the
            # caller's time left is the real bound. Cancelling the read is safe: the store
            # withdraws it, or lets it finish on its own thread.
            found = await asyncio.wait_for(self._store.read_analyses(wanted), timeout)
        except TimeoutError:
            _LOG.debug("store read cut short at the call's time limit; reading the BOE instead")
            return
        except Exception:
            # ``Store`` promises never to raise; one that does is read as holding nothing.
            _LOG.warning("store read failed; reading the BOE instead", exc_info=True)
            return
        for law_id, kept in found.items():
            self._found[law_id] = kept.analysis
            stamp = self._stamps.get(law_id)
            if holder is not None and holder.current is self._store and stamp is not None:
                # Remembered across calls: a repeated call skips the reads it already made, as
                # the HTTP cache spares it the requests. Without this, a call whose reads are slow
                # re-read the same leading laws every time and never got further.
                holder.remember(law_id, stamp, kept.analysis)

    def stored(self, law_id: str) -> LawAnalysis | None:
        """The analysis :meth:`look_up` found for ``law_id`` under its current stamp, if any."""
        return self._found.get(law_id)

    async def fetch(self, law_id: str) -> LawAnalysis:
        """The analysis from the client (its HTTP cache or the BOE), queued for the store if new.

        Raises what the client raises.
        """
        if self._numbered is None:
            return await self._client.get_law_analysis(law_id)
        fetched = await self._numbered.fetch_law_analysis(law_id)
        stamp = self._stamps.get(law_id)
        number = fetched.fetch_number
        if (
            self._holder is not None
            and stamp is not None
            and number is not None
            and self._mark is not None
            and number > self._mark
            and not fetched.front_cached
        ):
            # Queued at once, not at the end of the call: a call cancelled or timed out later
            # keeps what it fetched (a lost write only costs a later request).
            self._holder.write_analysis_later(
                law_id, stamp, fetched.analysis, fetched_at=self._fetched_at
            )
        return fetched.analysis


class SummarySource(Protocol):
    """The client methods a gazette lookup reads with; ``BoeClient`` satisfies it (tests use fakes).

    The same two as ``gazette.SummaryClient``, named here so that this module does not import
    ``gazette`` (which imports this one).
    """

    async def get_daily_summary(self, day: date, *, today: date) -> DailySummary | None:
        """The summary of one day, or ``None`` when there was no issue."""
        ...

    async def has_cached_summary(self, day: date, *, today: date) -> bool:
        """Whether the day's summary (or remembered absence) is in the HTTP cache."""
        ...


@runtime_checkable
class FinalSummarySource(Protocol):
    """Optional client capability: a day's summary with whether it is final (``BoeClient`` has it).

    A client without it (the tests' fakes) has its every summary of a past day taken as final.
    """

    async def fetch_daily_summary(self, day: date, *, today: date) -> FetchedSummary:
        """The summary of one day, or ``None`` without an issue, and whether it is final."""
        ...


@runtime_checkable
class RereadingSummarySource(Protocol):
    """Optional client capability: the forced re-read of one day (``BoeClient`` has it)."""

    async def reread_daily_summary(self, day: date, *, today: date) -> SummaryReread:
        """Ask the BOE again whatever the cache holds; a 404 writes nothing."""
        ...

    async def remember_no_summary(self, day: date, *, today: date) -> None:
        """Remember a 404 for the day as a normal read would."""
        ...


@dataclass(frozen=True)
class RereadDay:
    """What :meth:`GazetteLookup.reread` shows for the day."""

    summary: DailySummary | None
    kept: bool
    """True when the BOE answered 404 and an issue read earlier is shown instead."""


class GazetteLookup:
    """One tool call's way to the days of the gazette: the HTTP cache, then the store, the BOE.

    It stands in for the client (``get_daily_summary`` and ``has_cached_summary``), so the use
    cases read days through it as they read them through the client. ``today`` is the call's
    Madrid day and ``fetched_at`` the time the call began; the store is the one active when it
    was built. Without a holder, or with a store that is off, it only passes the calls through.

    What it keeps: every past day it obtains, from the BOE or from the HTTP cache, that the store
    does not hold yet; a day with an issue at once when the client calls the copy final (one made
    after the day ended in Madrid: ``client`` never reuses one read, or made by a cache in front of
    the BOE, while the day was today, so its HTTP cache only holds final past days), a day
    without one only once more than a week old (``client.absence_is_settled``, the line the HTTP
    cache draws). Today is never stored, and stored days are never checked again by themselves.
    A day the holder drops (more than ``MAX_PENDING_GAZETTE_DAYS`` waiting, a full queue, a store
    that refused it) is kept the next time a call reads it.

    Call :meth:`prepare` with the days the call may read, in the order it reads them (one
    presence check), and :meth:`finish` when it is over, in a ``finally``: that queues the one
    move of the last-read stamps the call earned. Nothing here raises for the store or waits
    long for it; a store that fails or hangs is left alone for the rest of the call.
    """

    def __init__(
        self,
        client: SummarySource,
        holder: StoreHolder | None,
        *,
        today: date,
        fetched_at: datetime,
    ) -> None:
        """Prepare the lookup; nothing is read until :meth:`prepare` or the first day."""
        self._client = client
        self._holder = holder
        self._store: Store = holder.current if holder is not None else NullStore()
        self._today = today
        # What ``fetched_at`` means in the store: the start of the call that stored the day, no
        # later than any request the call makes. For a day copied from the HTTP cache it is when
        # the copy entered the store, not when the BOE sent it: ``cache.Cache`` keeps bodies only,
        # with no time, and that request was up to ``client.SUMMARY_PAST_TTL`` earlier. A past
        # day's summary is final, so the age of the copy says nothing about its content; and the
        # stamp is also the first last-read stamp, which must not make a day just read look old.
        self._fetched_at = fetched_at
        self._reads = self._store.active and holder is not None
        self._asked: set[date] = set()
        self._entries: dict[date, GazetteDayEntry] = {}
        # The stored days in the order the call reads them, and each one's place in it.
        self._order: list[date] = []
        self._place: dict[date, int] = {}
        # The items of one chunk of stored days at most (see ``_stored``), and the stored days a
        # read was already tried for, found or not.
        self._chunk: dict[date, StoredGazetteDay] = {}
        self._tried: set[date] = set()
        # Stored days a successful read left out: their rows do not read back whole.
        self._unreadable: set[date] = set()
        # ``has_cached_summary``'s answer for a day, kept until ``get_daily_summary`` asks it.
        self._cached: dict[date, bool] = {}
        self._due: set[date] = set()

    @property
    def reads(self) -> bool:
        """Whether this call still uses the store (it is on and has not failed or hung)."""
        return self._reads

    @property
    def held_days(self) -> int:
        """How many stored days' items the lookup holds right now (one chunk at most)."""
        return len(self._chunk)

    async def prepare(self, days: Sequence[date]) -> None:
        """Find out, in one presence check, which of ``days`` the store holds.

        ``days`` are in the order the call will read them. Today and days outside the archive
        are left out: they are never stored. Days asked about before are not asked again.
        """
        if not self._reads:
            return
        wanted = [
            day
            for day in dict.fromkeys(days)
            if FIRST_SUMMARY_DAY <= day < self._today and day not in self._asked
        ]
        if not wanted:
            return
        self._asked.update(wanted)
        found = await self._bounded(self._store.stored_gazette_days(wanted), "presence check")
        if not found:
            return
        self._entries.update(found)
        for day in wanted:
            if day in found:
                self._place[day] = len(self._order)
                self._order.append(day)

    async def has_cached_summary(self, day: date, *, today: date) -> bool:
        """Whether the day costs no request: the HTTP cache has it, or the store gave it.

        For a stored day this reads its chunk, so that a day called free is really in hand: a
        day whose items cannot be read would cost a request after all, and is not free.
        """
        cached = await self._client.has_cached_summary(day, today=today)
        if not self._keeps(day):
            return cached
        self._cached[day] = cached
        if cached:
            return True
        await self._ensure_prepared(day)
        return await self._stored(day) is not None

    async def get_daily_summary(self, day: date, *, today: date) -> DailySummary | None:
        """The day's summary, or ``None`` without an issue: cache, store, BOE, in that order.

        Raises what the client raises (``ValueError`` for a day out of range, ``BoeError``).
        """
        if not self._keeps(day):
            return await self._client.get_daily_summary(day, today=today)
        cached = self._cached.pop(day, None)
        if cached is None:
            cached = await self._client.has_cached_summary(day, today=today)
        await self._ensure_prepared(day)
        entry = self._entries.get(day)
        if cached:
            found, final = await self._fetch(day, today)
            if found is None and entry is not None and entry.has_issue:
                # The one departure from "cache first": a remembered 404 against a stored issue.
                # A 404 cannot be told from a temporary failure (api-notes, fourth probe) and an
                # issue read as a past day is final, so the issue wins over the marker.
                stored = await self._stored(day)
                if stored is not None and stored.summary is not None:
                    self._note_read(day, entry)
                    return stored.summary
            self._keep(day, found, entry, final=final)
            return found
        stored = await self._stored(day)
        if stored is not None and entry is not None:
            self._note_read(day, entry)
            return stored.summary
        found, final = await self._fetch(day, today)
        self._keep(day, found, entry, final=final)
        return found

    async def reread(self, day: date) -> RereadDay:
        """Read ``day`` again from the BOE, skipping the HTTP cache and the store: one request.

        A summary replaces the cached and the stored copy (today's is never stored). A 404 never
        erases an issue held in either: that issue is shown, with ``kept`` set, and a past day the
        store lacked gets it. A 404 for a day held as issued nowhere is treated as a normal read's.
        Raises ``TypeError`` for a client without the forced path, and what the client raises,
        leaving everything as it was.
        """
        client = self._client
        if not isinstance(client, RereadingSummarySource):
            raise TypeError("this client cannot read a day again")
        reread = await client.reread_daily_summary(day, today=self._today)
        keeps = self._keeps(day)
        if reread.summary is not None:
            # A copy that is not final (the front cache made it before the day ended) is shown,
            # since it is what the BOE answered now, but it must not replace the stored copy: the
            # client left its final cache entry alone for the same reason.
            if keeps and reread.final:
                self._write(day, reread.summary, bounded=False)
            return RereadDay(reread.summary, kept=False)
        # Read only now, after the answer: a summary needs no look at the store, and a request
        # that fails leaves everything as it was without one.
        stored: StoredGazetteDay | None = None
        if keeps:
            found = await self._bounded(self._store.read_gazette_days([day]), "read")
            stored = (found or {}).get(day)
        held = reread.held if reread.held is not None else (stored.summary if stored else None)
        if held is not None:
            if keeps and (stored is None or stored.summary is None):
                self._write(day, held, bounded=False)
            elif stored is not None:
                self._note_read(day, stored)
            return RereadDay(held, kept=True)
        # Held as issued nowhere that could be seen: the 404 counts as a normal read's. If the
        # store hid an issue (busy just now), ``keep_issue`` lets the write itself keep it.
        await client.remember_no_summary(day, today=self._today)
        if keeps and absence_is_settled(day, self._today):
            self._write(day, None, keep_issue=True, bounded=False)
        return RereadDay(None, kept=False)

    def finish(self) -> None:
        """Queue the one move of the last-read stamps this call earned, and drop what it holds.

        Synchronous and never blocking, so a ``finally`` can call it when the call is cancelled.
        """
        if self._due and self._holder is not None:
            self._holder.touch_gazette_days_later(self._due, self._fetched_at, today=self._today)
        self._due = set()
        self._chunk = {}
        self._cached = {}

    async def _fetch(self, day: date, today: date) -> tuple[DailySummary | None, bool]:
        """The client's summary of ``day`` and whether it is final (always, for a plain client)."""
        client = self._client
        if isinstance(client, FinalSummarySource):
            fetched = await client.fetch_daily_summary(day, today=today)
            return fetched.summary, fetched.final
        return await client.get_daily_summary(day, today=today), True

    def _keeps(self, day: date) -> bool:
        """Whether the store is used for ``day``: on for this call and a past day of the archive."""
        return self._reads and FIRST_SUMMARY_DAY <= day < self._today

    async def _ensure_prepared(self, day: date) -> None:
        """Run the presence check for ``day`` alone when the caller did not prepare it."""
        if day not in self._asked:
            await self.prepare([day])

    async def _stored(self, day: date) -> StoredGazetteDay | None:
        """The stored copy of ``day``, reading its chunk when the lookup does not hold it.

        A chunk is the next ``store.GAZETTE_READ_CHUNK`` stored days in the call's reading order,
        from ``day`` on, in one operation; the previous chunk is dropped first, so a long read
        never holds more than a month of items. A day whose read failed is not tried again.
        """
        if day in self._chunk:
            return self._chunk[day]
        if day not in self._place or day in self._tried or not self._reads:
            return None
        # Read at call time, not bound at import, so tests can shrink it.
        size = stores.GAZETTE_READ_CHUNK
        part = [each for each in self._order[self._place[day] :] if each not in self._tried][:size]
        self._tried.update(part)
        self._chunk = {}
        found = await self._bounded(self._store.read_gazette_days(part), "read")
        if found:
            self._chunk = {each: found[each] for each in part if each in found}
            # A read that answered but left a stored day out met a row that does not read back
            # (``store`` logs it and skips it). Such a day is rewritten from what the call
            # obtains. An empty answer says nothing: a busy file answers the same.
            self._unreadable.update(each for each in part if each not in found)
        return self._chunk.get(day)

    def _keep(
        self,
        day: date,
        found: DailySummary | None,
        entry: GazetteDayEntry | None,
        *,
        final: bool,
    ) -> None:
        """Queue ``day`` for the store if it is new to it and final, or note it as read.

        ``final`` is the client's word on ``found``; a summary that is not final is left alone,
        so the day is read again later. It plays no part for a ``None``.
        """
        if found is not None and not final:
            # The front cache made this copy before the day ended (``client._made_after``): it
            # stands for the day as it was while still today, so it is neither stored nor counted
            # as a read of a stored copy.
            return
        if found is not None:
            if entry is None or not entry.has_issue or day in self._unreadable:
                # New to the store, stored as "no issue" and now read with one, or stored in a
                # row that no longer reads back.
                self._write(day, found)
            else:
                self._note_read(day, entry)
        elif absence_is_settled(day, self._today):
            if entry is None:
                # ``keep_issue``: the presence check may have missed an issue (a busy file), or
                # another call or process may store one before this write runs.
                self._write(day, None, keep_issue=True)
            else:
                self._note_read(day, entry)
        # A "no issue" of the last week is not kept: it may be a late publication or a failure,
        # and the HTTP cache already remembers it for a day only.

    def _write(
        self,
        day: date,
        summary: DailySummary | None,
        *,
        keep_issue: bool = False,
        bounded: bool = True,
    ) -> None:
        """Queue the store write of ``day`` at once, so that a cancelled call keeps it.

        ``bounded=False`` for the writes of a forced re-read, which no later read would repeat.
        """
        # Why a re-read's write escapes ``MAX_PENDING_GAZETTE_DAYS``: a later normal read is served
        # the new copy by the HTTP cache and only touches a day stored with an issue, so a dropped
        # re-read would leave the old copy stored for good. It is one day per call, which the
        # bound does not need to cover.
        if self._holder is not None:
            self._holder.write_gazette_day_later(
                day,
                summary,
                fetched_at=self._fetched_at,
                today=self._today,
                keep_issue=keep_issue,
                bounded=bounded,
            )

    def _note_read(self, day: date, stored: GazetteDayEntry | StoredGazetteDay) -> None:
        """Count ``day`` for the call's touch, unless its stamp is already of today."""
        # At most once per calendar day (Madrid, the calendar of ``today``): a day whose stamp
        # is today's, or whose touch this process already queued today, is left alone.
        if madrid_today(stored.last_read_at) >= self._today:
            return
        if self._holder is not None and self._holder.read_today(day, self._today):
            return
        self._due.add(day)

    async def _bounded(self, operation: Awaitable[_T], what: str) -> _T | None:
        """Await one store operation for at most ``GAZETTE_READ_LIMIT`` seconds.

        ``None`` when it timed out or raised; the store is then left alone for the rest of the
        call (a store that hangs once would hang again, and the call must not pay twice).
        """
        try:
            # Cancelling the operation at the limit is safe: the store withdraws it, or lets it
            # finish on its own thread (see ``AnalysisLookup.look_up``).
            return await asyncio.wait_for(operation, GAZETTE_READ_LIMIT)
        except TimeoutError:
            _LOG.info("store gazette %s cut short; reading without the store", what)
        except Exception:
            # ``Store`` promises never to raise; one that does is read as holding nothing.
            _LOG.warning("store gazette %s failed; reading without the store", what, exc_info=True)
        self._reads = False
        return None
