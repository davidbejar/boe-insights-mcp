"""How the running server uses the optional store: which store is active, and the writes to it.

``store`` is the store itself (a DuckDB file, or ``NullStore`` when it is off) and never raises.
This module is the server's side of it. :class:`StoreHolder` lives in the server lifespan beside
the client and the ``catalogue.CatalogueStore``: it holds the store the tools use now
(``current``, read at use time, so a later settings tool can switch it while the server runs) and
one background worker that performs the writes, one at a time, so that no tool ever waits for the
file.

What is written: every new catalogue snapshot (``catalogue.CatalogueStore`` calls
:meth:`StoreHolder.replace_catalogue_later` through its ``on_download`` hook). The tools keep
counting from the snapshot in memory; the table is a copy for later use, and whether the copy is
made never changes a result.

Layering: ``server`` creates the holder (``store.create_store``) and wires it to the catalogue
store; nothing here reads the BOE.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from boe_insights_mcp.catalogue import Catalogue
from boe_insights_mcp.store import Store

__all__ = ["MAX_PENDING_WRITES", "SHUTDOWN_GRACE", "StoreHolder"]

_LOG = logging.getLogger(__name__)

MAX_PENDING_WRITES = 500
"""Writes that may wait for the worker; one more is dropped (and logged) instead of queued.

A call of ``most_amended_laws`` fetches at most 60 analyses and one of ``explore_amendment_chain``
at most 50, so this holds several concurrent calls' worth. It bounds the memory a flood of writes
could pin when the file is slow or locked; a dropped write only costs a later request.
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
