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
the BOE.

Layering: ``server`` creates the holder (``store.create_store``) and wires it to the catalogue
store and to the two use cases; the lookup calls ``client`` for what the store does not hold.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from boe_insights_mcp.catalogue import Catalogue
from boe_insights_mcp.client import FetchedAnalysis
from boe_insights_mcp.models import LawAnalysis
from boe_insights_mcp.store import NullStore, Store

__all__ = [
    "MAX_PENDING_WRITES",
    "SHUTDOWN_GRACE",
    "STORE_READ_CHUNK",
    "AnalysisLookup",
    "AnalysisSource",
    "NumberedAnalysisSource",
    "StoreHolder",
]

_LOG = logging.getLogger(__name__)

MAX_PENDING_WRITES = 500
"""Writes that may wait for the worker; one more is dropped (and logged) instead of queued.

A call of ``most_amended_laws`` fetches at most 60 analyses and one of ``explore_amendment_chain``
at most 50, so this holds several concurrent calls' worth. It bounds the memory a flood of writes
could pin when the file is slow or locked; a dropped write only costs a later request.
"""

STORE_READ_CHUNK = 100
"""Laws per batch read when a call reads its candidates from the store a chunk at a time.

One read of 100 analyses of about 45 references each took about 30 ms on the development machine
(200: 80 ms), well inside the store's ``READ_MAX_WAIT`` of 0.5 s, and a call that stops early
(budget or time) has not read far ahead of where it stopped.
"""

SHUTDOWN_GRACE = 2.0
"""Seconds the server waits at shutdown for queued writes before abandoning the rest.

One write takes about 16 ms and a catalogue replacement about 0.3 s (api-notes, "DuckDB file
locking"), so this lets a normal backlog land without making a stopping server feel stuck.
"""


@dataclass(frozen=True)
class _Job:
    """One queued write: what it is (for the log) and how to run it against a store."""

    label: str
    run: Callable[[Store], Awaitable[bool]]


class StoreHolder:
    """The store the tools use now, and the worker that writes to it in the background.

    Create it inside the running event loop (the server lifespan) and close it with
    :meth:`aclose` when the server stops.
    """

    def __init__(self, store: Store) -> None:
        """Hold ``store``; the worker starts with the first write."""
        self.current: Store = store
        """The active store. Read at use time; replacing it redirects writes still queued."""
        self._queue: asyncio.Queue[_Job] = asyncio.Queue(MAX_PENDING_WRITES)
        self._worker: asyncio.Task[None] | None = None
        self._closed = False
        self._pending = 0

    @property
    def pending(self) -> int:
        """Writes queued and not yet finished (the running one included)."""
        return self._pending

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

    async def flush(self) -> None:
        """Wait until every queued write has run (tests; the server uses :meth:`aclose`)."""
        await self._queue.join()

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
            with contextlib.suppress(asyncio.CancelledError):
                await worker
            # Jobs the worker never reached are dropped; empty the queue so ``pending`` says so.
            while not self._queue.empty():
                self._queue.get_nowait()
                self._done()

    def _done(self) -> None:
        """Count one queued write as finished (run, failed or dropped)."""
        self._pending -= 1
        self._queue.task_done()

    def _enqueue(self, label: str, run: Callable[[Store], Awaitable[bool]]) -> None:
        """Queue one write for the worker, or drop it when there is no point or no room."""
        if self._closed or not self.current.active:
            # Off (``NullStore``) or switched itself off: nothing to do, not even a task.
            return
        try:
            self._queue.put_nowait(_Job(label, run))
        except asyncio.QueueFull:
            _LOG.info("store %s dropped: %d writes already waiting", label, MAX_PENDING_WRITES)
            return
        self._pending += 1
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
            try:
                if not await job.run(self.current):
                    # Not an error: the store already logged and counted why (locked, off...).
                    _LOG.debug("store %s not done", job.label)
            except Exception:
                # ``Store`` promises never to raise; a store that breaks the promise must still
                # not stop the writes queued behind this one.
                _LOG.warning("store %s failed", job.label, exc_info=True)
            finally:
                self._done()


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

    async def look_up(self, law_ids: Iterable[str]) -> None:
        """Read from the store, in one batch, those of ``law_ids`` not asked about before.

        Only laws with a stamp in the catalogue are asked for, each under that stamp. What is
        found is then given by :meth:`stored`.
        """
        if not self._store.active:
            return
        wanted: list[tuple[str, datetime | None]] = []
        for law_id in law_ids:
            stamp = self._stamps.get(law_id)
            if stamp is None or law_id in self._asked:
                continue
            self._asked.add(law_id)
            wanted.append((law_id, stamp))
        if not wanted:
            return
        try:
            found = await self._store.read_analyses(wanted)
        except Exception:
            # ``Store`` promises never to raise; one that does is read as holding nothing.
            _LOG.warning("store read failed; reading the BOE instead", exc_info=True)
            return
        self._found.update({law_id: kept.analysis for law_id, kept in found.items()})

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
        ):
            # Queued at once, not at the end of the call: a call cancelled or timed out later
            # keeps what it fetched (a lost write only costs a later request).
            self._holder.write_analysis_later(
                law_id, stamp, fetched.analysis, fetched_at=self._fetched_at
            )
        return fetched.analysis
