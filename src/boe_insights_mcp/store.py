"""The optional on-disk store: the catalogue and per-law amendment analyses in one DuckDB file.

It holds two things. The catalogue (``catalogue`` table) is one row per law of the daily listing
that ``catalogue.CatalogueStore`` downloads, with every ``models.LawSummary`` field and the law's
update stamp (``fecha_actualizacion``, ``yyyymmddTHHMMSSZ``). The amendment data of a law is its
parsed ``/analisis`` (``models.LawAnalysis``), kept with the update stamp the caller saw for that
law at or before the fetch and with the time of the fetch (``analyses`` and ``law_references``).
A stored analysis is handed back only while its stamp equals the caller's current one, and is
never replaced by one with an older stamp.

It sits beside the HTTP cache (``cache``) and the saved-searches file (``searchstore``) and
replaces neither. It is a cache: losing it costs requests, never data. Everything about it is
best effort: no operation raises into its caller (cancellation aside, which belongs to the
caller); a store that cannot work answers "not stored", drops writes, logs and counts why.

Two backends share the :class:`Store` protocol, as the two caches share ``cache.Cache``:
:class:`NullStore` (off: stores nothing) and :class:`DuckDBStore`. :func:`resolve_store` is the
pure on/off rule and :func:`create_store` the factory the ``server`` lifespan calls with
``settings`` (and ``storechoice.StoreSwitch`` when the store is switched on at run time).
``duckdb`` is an optional extra, so it is imported lazily and only here. The server uses the store
through ``storework``: the catalogue table is filled after each download, and
``most_amended_laws`` and ``explore_amendment_chain`` read and fill the analyses. Every DuckDB
access of the process must go through this module (see ``_Lane``), including any SQL run over the
tables later.

The file-locking facts this design relies on were measured on this project's target platform and
are recorded in ``docs/api-notes.md``, section "DuckDB file locking"; the comments below cite it.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import os
import random
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from queue import SimpleQueue
from types import ModuleType
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from boe_insights_mcp.clock import utc_now
from boe_insights_mcp.models import CodedValue, LawAnalysis, LawSummary
from boe_insights_mcp.settings import Settings, StoreChoice

__all__ = [
    "CATALOGUE_CHUNK",
    "EMPTY_FILE_GRACE",
    "LOCK_COOLDOWN",
    "LOCK_TIMEOUTS_BEFORE_COOLDOWN",
    "MAX_FAILURES_IN_A_ROW",
    "MAX_QUEUE",
    "READ_MAX_WAIT",
    "RETRY_SLEEP",
    "SCHEMA_VERSION",
    "STORE_FILE_NAME",
    "STUCK_MARGIN",
    "WRITE_MAX_WAIT",
    "Connection",
    "Connector",
    "DuckDBStore",
    "NullStore",
    "Store",
    "StoreCounters",
    "StoreResolution",
    "StoreStatus",
    "StoredAnalysis",
    "create_store",
    "duckdb_installed",
    "make_private_directories",
    "resolve_store",
    "stamp_text",
]

_LOG = logging.getLogger(__name__)

SCHEMA_VERSION = 1
"""The layout this code writes; recorded in the file's ``store_meta`` table."""

STORE_FILE_NAME = "store.duckdb"
"""The file's name inside ``Settings.store_dir``."""

# The bounds below come from the measurements in api-notes, "DuckDB file locking": one
# open + write + close takes 16 ms (median, p95 20 ms) and a read-only open, read and close 9.4 ms;
# when other processes compete for the file, the wait for the lock was at most 108 ms with three
# processes writing every ~200 ms, 609 ms (p95 449 ms) against a writer hammering with no pause,
# and 873 ms with three processes writing back to back (10-40 ms sleeps; p99 629 ms). No operation
# timed out at a 1 s bound in any of those runs.

READ_MAX_WAIT = 0.5
"""Seconds a read may wait in all: in line behind this process's operations, then for the lock.

A read saves one ``/analisis`` request, which costs about 1 s (api-notes 5), so waiting longer
than half of that is a bad trade. It still covers the realistic contention measured (108 ms) and
the p95 of a writer that never pauses (449 ms).
"""

WRITE_MAX_WAIT = 1.0
"""Seconds a write may wait in all before it is dropped.

Longer than a read: a dropped write throws away a fetch that later calls would have reused. It
covers the worst wait measured, three processes writing back to back (873 ms).
"""

MAX_QUEUE = 100
"""How many operations of this process may be in line (running one included) before new ones are
refused at once. A backstop only: the wait bounds above are the real guard. At about 9 ms per read
100 reads take 0.9 s, nearly twice what fits in ``READ_MAX_WAIT``, so the count refuses nothing
the time bound would have let through; it caps the pile-up if something floods the store."""

RETRY_SLEEP = (0.001, 0.005)
"""Range of the random sleep, in seconds, between two tries to open a file locked elsewhere.

Measured with three back-to-back writers: 1-5 ms sleeps gave waits of at most 223 ms (median
20-27 ms) against 873 ms with 10-40 ms sleeps. A failed open costs 4-8 ms by itself, so the retry
rate stays modest; the jitter keeps competing processes out of lock-step.
"""

STUCK_MARGIN = 5.0
"""Seconds past its wait bound that a caller gives an operation that is already running.

An operation still waiting in line when its bound runs out is withdrawn at once and never runs;
this margin is only for one that has started. When it runs out the DuckDB call is taken to be hung
(a hung file system): the caller gives up, and every later call skips at once until that call
returns. The slowest operation measured, replacing the 12 500-row catalogue, takes about 0.3 s.
"""

MAX_FAILURES_IN_A_ROW = 5
"""Operations in a row that may fail (not merely wait) before the store switches itself off
for this process: a file that fails every time is broken (a truncated file fails on every open,
with an error no other rule recognises), and each try costs an open and a logged warning."""

LOCK_TIMEOUTS_BEFORE_COOLDOWN = 2
"""Operations in a row that may run out of time waiting for another process's lock before
``LOCK_COOLDOWN`` starts. In the measured contention no operation timed out at a 1 s bound, so two
in a row mean something keeps the file (an interactive ``duckdb`` session, a file system whose
locks always fail), not competition."""

LOCK_COOLDOWN = 30.0
"""Seconds during which operations of the blocked kind skip at once, after
``LOCK_TIMEOUTS_BEFORE_COOLDOWN`` lock timeouts; then the next one tries the file again. Readers
and writers cool down separately: a read-only holder elsewhere blocks writers only."""

EMPTY_FILE_GRACE = 0.05
"""Seconds an empty store file is given before it is removed as a creation that never finished.

Another process holding the file reports a lock conflict, not an empty file, so only DuckDB's
moment between creating the file and locking it needs covering, which is far shorter.
"""

CATALOGUE_CHUNK = 1000
"""Catalogue rows per insert statement within the one replacing transaction (see
``_replace_catalogue``)."""

# Older schema versions this program has written, each with the tables it may drop to rebuild the
# file. Empty: version 1 is the first. A version not listed is not ours to drop.
_REBUILDABLE: dict[int, tuple[str, ...]] = {}

# DuckDB's own error texts: the only way to tell its ``IOException`` cases apart (api-notes,
# "Two read-write processes"; the second was observed when opening a file of another kind).
_LOCK_CONFLICT = "Could not set lock"
_NOT_A_DATABASE = "not a valid DuckDB database file"

# Never let a store open reach the network: the store needs no extension.
_CONNECT_CONFIG = {"autoinstall_known_extensions": False, "autoload_known_extensions": False}

_T = TypeVar("_T")
_Kind = Literal["read", "write", "status"]


# --- public types ---------------------------------------------------------------------------------


class Connection(Protocol):
    """The part of a DuckDB connection the store uses (tests wrap a real one to inject faults)."""

    def execute(self, query: str, parameters: object = None, /) -> Any:
        """Run one statement."""
        ...

    def fetchone(self) -> Any:
        """The next row of the last result, or ``None``."""
        ...

    def fetchall(self) -> Any:
        """The remaining rows of the last result."""
        ...

    def close(self) -> None:
        """Close the connection, releasing the file lock when it was the last one."""
        ...


Connector = Callable[[str, bool], Connection]
"""``(path, read_only) -> Connection``; ``duckdb.connect`` by default."""


@dataclass(frozen=True)
class StoredAnalysis:
    """A law's stored amendment data, returned only when its stamp matched the caller's."""

    law_id: str
    analysis: LawAnalysis
    """Equal to the analysis that was written: references in their original order."""
    stamp: datetime
    """The law's update stamp the analysis was stored with (UTC, whole seconds)."""
    fetched_at: datetime
    """When the analysis was fetched from the BOE (UTC)."""


@dataclass(frozen=True)
class StoreCounters:
    """What this store object skipped since it was created.

    Every skip counts once as a read or a write, and once under its reason: the queue was full,
    time ran out (in line, for a file locked by another process, during a lock cooldown or while
    an earlier call is hung), or it failed. A read that finds nothing, a stamp that does not
    match, or a stored row that no longer reads back is a miss, not a skip.
    """

    reads_skipped: int = 0
    writes_dropped: int = 0
    queue_full: int = 0
    timed_out: int = 0
    failed: int = 0


@dataclass(frozen=True)
class StoreStatus:
    """What a settings tool shows about the store; counts are ``None`` when not known."""

    active: bool
    path: Path | None
    reason: str | None
    """Why the store is off, ``None`` when it is on."""
    laws_with_analysis: int | None = None
    catalogue_rows: int | None = None
    catalogue_replaced_at: datetime | None = None
    counters: StoreCounters = field(default_factory=StoreCounters)


@dataclass(frozen=True)
class StoreResolution:
    """Whether the store should be active, why, and a warning for the operator if any."""

    active: bool
    reason: str
    warning: str | None = None


@runtime_checkable
class Store(Protocol):
    """The store's operations. None raises; a failed read is "not stored", a failed write False."""

    @property
    def active(self) -> bool:
        """Whether the store can store anything at the moment."""
        ...

    async def replace_catalogue(self, laws: Sequence[LawSummary]) -> bool:
        """Replace the catalogue table by ``laws`` (first copy of a repeated id wins).

        All or nothing: on any failure the previous table stays. Returns whether it was replaced;
        ``False`` for a replace that had already started when its caller stopped waiting does not
        exclude that it still completes afterwards (it then completes whole).
        """
        ...

    async def read_analysis(self, law_id: str, stamp: datetime | None) -> StoredAnalysis | None:
        """The stored analysis of ``law_id`` if it was stored with exactly ``stamp``, else ``None``.

        ``stamp`` is the law's current update stamp from the catalogue; ``None`` (a law without
        one) is never matched.
        """
        ...

    async def read_analyses(
        self, requests: Sequence[tuple[str, datetime | None]]
    ) -> dict[str, StoredAnalysis]:
        """:meth:`read_analysis` for many laws with one open of the file.

        Each ``(law_id, stamp)`` follows the same rule; a law missing from the result is not
        stored (or its stamp did not match).
        """
        ...

    async def write_analysis(
        self, law_id: str, stamp: datetime | None, analysis: LawAnalysis, *, fetched_at: datetime
    ) -> bool:
        """Store ``analysis`` for ``law_id``, replacing what was stored for it.

        ``stamp`` must be the law's update stamp as seen in the catalogue at or before the fetch,
        never one read after it (api-notes, "Verified after the probe of 2026-11-30": a later
        stamp could pair a new stamp with an old analysis). ``None`` stores nothing, and so does
        a stamp older than the one already stored for the law. Returns whether it was stored;
        ``False`` for a write that had already started when its caller stopped waiting does not
        exclude that it still lands afterwards (whole, never half).
        """
        ...

    async def status(self) -> StoreStatus:
        """What the store holds and what it skipped."""
        ...


# --- the on/off rule and the factory --------------------------------------------------------------


def resolve_store(
    choice: StoreChoice | None, remembered: bool | None, *, installed: bool
) -> StoreResolution:
    """Decide whether the store is active.

    An explicit ``choice`` (``BOE_INSIGHTS_STORE``) wins; otherwise a ``remembered`` choice;
    otherwise the store is on when ``duckdb`` is ``installed``. Nothing can be on without
    ``duckdb``; an explicit ``on`` without it comes with a warning, because the operator asked
    for something they do not get.
    """
    if choice == "off":
        return StoreResolution(False, "switched off by BOE_INSIGHTS_STORE=off")
    if choice == "on":
        if installed:
            return StoreResolution(True, "switched on by BOE_INSIGHTS_STORE=on")
        return StoreResolution(
            False,
            "BOE_INSIGHTS_STORE=on, but the duckdb extra is not installed",
            warning=(
                "BOE_INSIGHTS_STORE=on, but duckdb is not installed, so the store stays off; "
                "install boe-insights-mcp[duckdb] to use it"
            ),
        )
    if remembered is False:
        return StoreResolution(False, "switched off by the remembered choice")
    if not installed:
        return StoreResolution(False, "the duckdb extra is not installed")
    if remembered:
        return StoreResolution(True, "switched on by the remembered choice")
    return StoreResolution(True, "on because the duckdb extra is installed")


def duckdb_installed() -> bool:
    """Whether ``duckdb`` can be imported."""
    return _import_duckdb() is not None


def _import_duckdb() -> ModuleType | None:
    """The ``duckdb`` module, or ``None`` when it cannot be imported."""
    try:
        return importlib.import_module("duckdb")
    except Exception:
        # Not only ImportError: a broken binary wheel can fail with OSError while loading its
        # shared library, and that must leave the server running with the store off.
        _LOG.debug("duckdb cannot be imported", exc_info=True)
        return None


_warned_missing_duckdb = False


def _warn_once(message: str) -> None:
    """Log ``message`` as a warning the first time only (the factory may run more than once)."""
    global _warned_missing_duckdb
    if not _warned_missing_duckdb:
        _warned_missing_duckdb = True
        _LOG.warning("%s", message)


def create_store(settings: Settings, *, remembered: bool | None = None) -> Store:
    """The store ``settings`` and the ``remembered`` choice ask for; never raises.

    Creates nothing on disk, and neither do reads nor ``status`` of the store it returns: the
    directory and the file are created by the first write.
    """
    path = settings.store_dir / STORE_FILE_NAME
    try:
        resolution = resolve_store(settings.store, remembered, installed=duckdb_installed())
        if resolution.warning is not None:
            _warn_once(resolution.warning)
        if not resolution.active:
            return NullStore(path=path, reason=resolution.reason)
        return DuckDBStore(settings.store_dir)
    except Exception:
        _LOG.warning("the store could not be set up and stays off", exc_info=True)
        return NullStore(path=path, reason="the store could not be set up")


# --- the do-nothing backend -----------------------------------------------------------------------


class NullStore:
    """The store when it is off: nothing is stored, every read is "not stored"."""

    def __init__(self, *, path: Path | None = None, reason: str = "off") -> None:
        """Remember where the file would be and why the store is off, for ``status``."""
        self._path = path
        self._reason = reason

    @property
    def active(self) -> bool:
        """Always ``False``."""
        return False

    async def replace_catalogue(self, laws: Sequence[LawSummary]) -> bool:
        """Store nothing; ``False``."""
        return False

    async def read_analysis(self, law_id: str, stamp: datetime | None) -> StoredAnalysis | None:
        """Always ``None``."""
        return None

    async def read_analyses(
        self, requests: Sequence[tuple[str, datetime | None]]
    ) -> dict[str, StoredAnalysis]:
        """Always empty."""
        return {}

    async def write_analysis(
        self, law_id: str, stamp: datetime | None, analysis: LawAnalysis, *, fetched_at: datetime
    ) -> bool:
        """Store nothing; ``False``."""
        return False

    async def status(self) -> StoreStatus:
        """Off, with the reason and the path the file would have."""
        return StoreStatus(active=False, path=self._path, reason=self._reason)


# --- stamps and rows ------------------------------------------------------------------------------


def _as_utc(moment: datetime) -> datetime:
    """``moment`` as an aware UTC datetime; a naive one counts as UTC, never as local time."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def stamp_text(stamp: datetime) -> str:
    """The BOE form of an update stamp: ``yyyymmddTHHMMSSZ`` in UTC; naive values count as UTC.

    The BOE's stamps have whole seconds (api-notes, "Verified after the probe of 2026-11-30",
    "Format"), so this text is exact for them and is what the store compares.
    """
    return _as_utc(stamp).strftime("%Y%m%dT%H%M%SZ")


def _parse_stamp(text: str) -> datetime:
    """The inverse of :func:`stamp_text`."""
    return datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def _naive_utc(moment: datetime) -> datetime:
    """``moment`` in UTC without a time zone, as the ``TIMESTAMP`` columns hold it."""
    # TIMESTAMP rather than TIMESTAMPTZ: the latter is converted to the session's time zone on
    # the way out, so a plain UTC value with the zone re-attached on reading is the simpler truth.
    return _as_utc(moment).replace(tzinfo=None)


def _code(value: CodedValue | None) -> str | None:
    """The code of a coded value, if any."""
    return None if value is None else value.code


def _text(value: CodedValue | None) -> str | None:
    """The text of a coded value, if any."""
    return None if value is None else value.text


# Every ``LawSummary`` field, coded values split in two columns, in table order. The insert, the
# table definition and the test that rebuilds ``LawSummary`` from a row all follow this list.
_CATALOGUE_COLUMNS: tuple[tuple[str, str, Callable[[LawSummary], object]], ...] = (
    ("law_id", "VARCHAR", lambda law: law.identifier),
    ("title", "VARCHAR", lambda law: law.title),
    ("rank_code", "VARCHAR", lambda law: _code(law.rank)),
    ("rank_text", "VARCHAR", lambda law: _text(law.rank)),
    ("department_code", "VARCHAR", lambda law: _code(law.department)),
    ("department_text", "VARCHAR", lambda law: _text(law.department)),
    ("scope_code", "VARCHAR", lambda law: _code(law.scope)),
    ("scope_text", "VARCHAR", lambda law: _text(law.scope)),
    ("official_number", "VARCHAR", lambda law: law.official_number),
    ("enacted_on", "DATE", lambda law: law.enacted_on),
    ("published_on", "DATE", lambda law: law.published_on),
    ("effective_from", "DATE", lambda law: law.effective_from),
    (
        "update_stamp",
        "VARCHAR",
        lambda law: None if law.updated_at is None else stamp_text(law.updated_at),
    ),
    ("validity_exhausted", "BOOLEAN", lambda law: law.validity_exhausted),
    ("consolidation_code", "VARCHAR", lambda law: _code(law.consolidation_state)),
    ("consolidation_text", "VARCHAR", lambda law: _text(law.consolidation_state)),
    ("gazette", "VARCHAR", lambda law: law.gazette),
    ("gazette_number", "VARCHAR", lambda law: law.gazette_number),
    ("eli_url", "VARCHAR", lambda law: law.eli_url),
    ("html_url", "VARCHAR", lambda law: law.html_url),
)

# How the amendment data is kept once, yet serves both uses. ``analyses`` has one row per law:
# the stamp, the fetch time and the parts of ``LawAnalysis`` that are not references (subjects as
# a list of structs, notes as a list of text). ``law_references`` has one row per reference and is
# the only place references live, so SQL can join over them (a later increment will) and there is
# no second copy, such as a JSON blob of the whole analysis, that could disagree with it. Reading
# back joins the two: ``position`` keeps each side's order, which the chain walk depends on, and
# is part of the key because ``other_law_id`` can be "" (api-notes, "Amendment chains"). Whether a
# law is stored is decided by its ``analyses`` row, so a law without references still round-trips.
_SCHEMA = (
    "CREATE TABLE main.store_meta (key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL)",
    "CREATE TABLE main.catalogue ("
    + ", ".join(f"{name} {kind}" for name, kind, _ in _CATALOGUE_COLUMNS)
    + ", PRIMARY KEY (law_id))",
    "CREATE TABLE main.analyses ("
    "law_id VARCHAR PRIMARY KEY, "
    "update_stamp VARCHAR NOT NULL, "
    "fetched_at TIMESTAMP NOT NULL, "
    "subjects STRUCT(code VARCHAR, text VARCHAR)[] NOT NULL, "
    "notes VARCHAR[] NOT NULL)",
    "CREATE TABLE main.law_references ("
    "law_id VARCHAR NOT NULL, "
    "direction VARCHAR NOT NULL CHECK (direction IN ('earlier', 'later')), "
    "position INTEGER NOT NULL, "
    "other_law_id VARCHAR NOT NULL, "
    "relation_code VARCHAR NOT NULL, "
    "relation_text VARCHAR NOT NULL, "
    "text VARCHAR NOT NULL, "
    "PRIMARY KEY (law_id, direction, position))",
)
# The columns each of our tables must have, in order, for a file of this version to be used.
_COLUMNS: dict[str, tuple[str, ...]] = {
    "store_meta": ("key", "value"),
    "catalogue": tuple(name for name, _, _ in _CATALOGUE_COLUMNS),
    "analyses": ("law_id", "update_stamp", "fetched_at", "subjects", "notes"),
    "law_references": (
        "law_id",
        "direction",
        "position",
        "other_law_id",
        "relation_code",
        "relation_text",
        "text",
    ),
}

# Each column goes in as one list parameter and ``unnest`` turns the lists back into rows, in
# chunks of ``CATALOGUE_CHUNK`` rows within one transaction. Measured while building this module
# (12 500 rows, this machine; not in api-notes): one statement for all rows took 0.16-0.30 s,
# against 1.47 s for ``executemany`` and 0.22 s for ``read_json`` of a temporary file (those two in
# api-notes, "Cost of open, work, close"), and needs no temporary file. But DuckDB holds the GIL
# while it converts the Python lists, which stalled the event loop for 45-50 ms although the work
# runs on the store's own thread; in chunks of 1 000 rows the insert took 0.16-0.26 s and stalled
# the loop for about 4 ms. (Building the column lists beforehand, in a thread, stalls it 14 ms.)
_INSERT_CATALOGUE = "INSERT INTO main.catalogue SELECT " + ", ".join(
    f"unnest(?::{kind}[])" for _, kind, _ in _CATALOGUE_COLUMNS
)
_INSERT_REFERENCES = (
    "INSERT INTO main.law_references SELECT unnest(?::VARCHAR[]), unnest(?::VARCHAR[]), "
    "unnest(?::INTEGER[]), unnest(?::VARCHAR[]), unnest(?::VARCHAR[]), unnest(?::VARCHAR[]), "
    "unnest(?::VARCHAR[])"
)
# One query for any number of laws: the stamp is part of the join, so no caller can get stale data
# by forgetting to compare. Equality, not "newer than": a stamp only says "something changed"
# (api-notes, "Verified after the probe of 2026-11-30"). Each law's references come back as one
# ordered list, so the analysis is rebuilt from one row.
_READ_ANALYSES = (
    "SELECT a.law_id, a.update_stamp, a.fetched_at, a.subjects, a.notes, ("
    "SELECT list({'direction': r.direction, 'other': r.other_law_id, 'code': r.relation_code, "
    "'relation': r.relation_text, 'text': r.text} ORDER BY r.direction, r.position) "
    "FROM main.law_references r WHERE r.law_id = a.law_id) "
    "FROM main.analyses a JOIN ("
    "SELECT unnest(?::VARCHAR[]) AS law_id, unnest(?::VARCHAR[]) AS update_stamp) w "
    "ON a.law_id = w.law_id AND a.update_stamp = w.update_stamp"
)


def _catalogue_columns(laws: Sequence[LawSummary]) -> list[list[object]]:
    """The column lists of the catalogue insert; the first copy of a repeated id wins."""
    seen: set[str] = set()
    unique: list[LawSummary] = []
    for law in laws:
        # One repeated id would break the primary key and so the whole replace.
        if law.identifier not in seen:
            seen.add(law.identifier)
            unique.append(law)
    return [[read(law) for law in unique] for _, _, read in _CATALOGUE_COLUMNS]


def _reference_columns(law_id: str, analysis: LawAnalysis) -> list[list[object]]:
    """The column lists of the ``law_references`` insert for one law (which has references)."""
    rows = [
        (law_id, direction, position, ref.law_id, ref.relation.code, ref.relation.text, ref.text)
        for direction, references in (("earlier", analysis.earlier), ("later", analysis.later))
        for position, ref in enumerate(references)
    ]
    return [list(column) for column in zip(*rows, strict=True)]


# --- the operations, each run on one connection inside one transaction ----------------------------


def _read_analyses(connection: Connection, wanted: dict[str, str]) -> dict[str, StoredAnalysis]:
    """The stored analyses of the laws in ``wanted`` (law id -> stamp text) whose stamp matches."""
    ids = list(wanted)
    connection.execute(_READ_ANALYSES, [ids, [wanted[law_id] for law_id in ids]])
    found: dict[str, StoredAnalysis] = {}
    for law_id, stamp, fetched_at, subjects, notes, references in connection.fetchall():
        try:
            found[law_id] = _rebuild(law_id, stamp, fetched_at, subjects, notes, references)
        except ValueError:
            # A row that no longer validates (edited by hand, or by a bug) is a miss, not a
            # failure of the store: the next write for this law replaces it.
            _LOG.warning("the stored analysis of %s does not read back; not using it", law_id)
    return found


def _rebuild(
    law_id: str,
    stamp: str,
    fetched_at: datetime,
    subjects: list[dict[str, object]],
    notes: list[str],
    references: list[dict[str, object]] | None,
) -> StoredAnalysis:
    """One law's stored analysis from its row; raises ``ValueError`` when it does not validate."""
    sides: dict[str, list[dict[str, object]]] = {"earlier": [], "later": []}
    for ref in references or []:
        sides[str(ref["direction"])].append(
            {
                "law_id": ref["other"],
                "relation": {"code": ref["code"], "text": ref["relation"]},
                "text": ref["text"],
            }
        )
    analysis = LawAnalysis.model_validate(
        {"subjects": subjects, "notes": notes, "earlier": sides["earlier"], "later": sides["later"]}
    )
    return StoredAnalysis(
        law_id=law_id,
        analysis=analysis,
        stamp=_parse_stamp(stamp),
        fetched_at=fetched_at.replace(tzinfo=UTC),
    )


def _write_analysis(
    connection: Connection, law_id: str, stamp: str, fetched_at: datetime, analysis: LawAnalysis
) -> bool:
    """Replace everything stored for ``law_id`` by ``analysis``, unless a newer stamp is stored.

    Returns whether it was written.
    """
    # A call working from an older catalogue (another process, or a snapshot a day old) would
    # otherwise put its older stamp back over a newer one, and every call on the newer catalogue
    # would then pay a request to undo it. The stamp text is ``yyyymmddTHHMMSSZ`` in UTC, so
    # comparing the text compares the times. Checked in the write's own transaction, which holds
    # the file's only write lock, so no other writer can slip in between.
    connection.execute(
        "SELECT count(*) FROM main.analyses WHERE law_id = ? AND update_stamp > ?", [law_id, stamp]
    )
    (newer,) = connection.fetchone()
    if newer:
        return False
    connection.execute("DELETE FROM main.law_references WHERE law_id = ?", [law_id])
    connection.execute("DELETE FROM main.analyses WHERE law_id = ?", [law_id])
    connection.execute(
        "INSERT INTO main.analyses VALUES (?, ?, ?, ?, ?)",
        [
            law_id,
            stamp,
            _naive_utc(fetched_at),
            [{"code": s.code, "text": s.text} for s in analysis.subjects],
            list(analysis.notes),
        ],
    )
    if analysis.earlier or analysis.later:
        connection.execute(_INSERT_REFERENCES, _reference_columns(law_id, analysis))
    return True


def _replace_catalogue(
    connection: Connection, columns: list[list[object]], replaced_at: datetime
) -> None:
    """Replace the catalogue table's rows by ``columns``, in chunks of ``CATALOGUE_CHUNK``."""
    # DELETE and every chunk in the operation's one transaction: a failure in between rolls it all
    # back, so readers in other processes see the old table or the new one, never a part.
    connection.execute("DELETE FROM main.catalogue")
    total = len(columns[0])
    for start in range(0, total, CATALOGUE_CHUNK):
        chunk = [column[start : start + CATALOGUE_CHUNK] for column in columns]
        connection.execute(_INSERT_CATALOGUE, chunk)
    connection.execute(
        "INSERT OR REPLACE INTO main.store_meta VALUES ('catalogue_replaced_at', ?)",
        [_as_utc(replaced_at).isoformat()],
    )


def _counts(connection: Connection) -> tuple[int, int, datetime | None]:
    """Laws with stored analyses, catalogue rows, and when the catalogue was last replaced."""
    connection.execute("SELECT count(*) FROM main.analyses")
    (laws,) = connection.fetchone()
    connection.execute("SELECT count(*) FROM main.catalogue")
    (rows,) = connection.fetchone()
    connection.execute("SELECT value FROM main.store_meta WHERE key = 'catalogue_replaced_at'")
    replaced = connection.fetchone()
    return int(laws), int(rows), None if replaced is None else datetime.fromisoformat(replaced[0])


_NOTHING_COUNTED: tuple[int, int, datetime | None] = (0, 0, None)


# --- schema ---------------------------------------------------------------------------------------

# Every object a person or program can create in the file, in any schema. A file with none of them
# is empty; DuckDB's own built-in objects are marked internal and left out.
_USER_OBJECTS = (
    "SELECT 'table', schema_name, table_name FROM duckdb_tables() "
    "WHERE database_name = current_database() AND NOT internal AND NOT temporary "
    "UNION ALL SELECT 'view', schema_name, view_name FROM duckdb_views() "
    "WHERE database_name = current_database() AND NOT internal AND NOT temporary "
    "UNION ALL SELECT 'sequence', schema_name, sequence_name FROM duckdb_sequences() "
    "WHERE database_name = current_database() AND NOT temporary "
    "UNION ALL SELECT 'macro', schema_name, function_name FROM duckdb_functions() "
    "WHERE database_name = current_database() AND NOT internal "
    "AND function_type IN ('macro', 'table_macro') "
    "UNION ALL SELECT 'type', schema_name, type_name FROM duckdb_types() "
    "WHERE database_name = current_database() AND NOT internal "
    "UNION ALL SELECT 'schema', schema_name, schema_name FROM duckdb_schemas() "
    "WHERE database_name = current_database() AND NOT internal"
)
_MAIN_COLUMNS = (
    "SELECT table_name, column_name FROM duckdb_columns() "
    "WHERE database_name = current_database() AND schema_name = 'main' "
    "ORDER BY table_name, column_index"
)


def _version(connection: Connection) -> int | None:
    """The schema version recorded in ``store_meta``; ``None`` when missing or not a number.

    Raises the DuckDB error when ``store_meta`` does not exist.
    """
    connection.execute("SELECT value FROM main.store_meta WHERE key = 'schema_version'")
    row = connection.fetchone()
    try:
        return None if row is None else int(row[0])
    except ValueError:
        return None


def _quoted(name: str) -> str:
    """``name`` as a quoted SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


class _Unusable(Exception):
    """This process cannot use the file; the store switches off and leaves the file as it is."""


class _Busy(Exception):
    """The file stayed locked by another process until the wait bound ran out."""


class _NoFile(Exception):
    """There is no store file to read (a read never creates one)."""


_State = Literal["empty", "current", "rebuild"]


def _inspect(connection: Connection, path: Path) -> tuple[_State, tuple[str, ...]]:
    """What the file is to this program, and the tables to drop when it is to be rebuilt.

    Raises ``_Unusable`` for anything that is not ours or not for this version; nothing is
    changed by this inspection.
    """
    connection.execute(_USER_OBJECTS)
    objects = {(str(kind), str(schema), str(name)) for kind, schema, name in connection.fetchall()}
    if not objects:
        return "empty", ()
    if ("table", "main", "store_meta") not in objects:
        # Some other DuckDB database under our file name: none of it is ours to touch.
        raise _Unusable(f"{path} holds objects this program did not create; it is left as it is")
    version = _version(connection)
    if version is None:
        raise _Unusable(f"{path} has no readable schema version; it is left as it is")
    if version > SCHEMA_VERSION:
        # Written by a newer release: never destroy its data, run without the store instead.
        raise _Unusable(
            f"{path} was written by a newer version of boe-insights-mcp (schema {version}, this "
            f"one knows {SCHEMA_VERSION}); the store is off for this process"
        )
    if version < SCHEMA_VERSION:
        known = _REBUILDABLE.get(version)
        if known is None:
            raise _Unusable(
                f"{path} has schema {version}, which this program never wrote; it is left as it is"
            )
        return "rebuild", known
    connection.execute(_MAIN_COLUMNS)
    columns: dict[str, list[str]] = {}
    for table, column in connection.fetchall():
        columns.setdefault(str(table), []).append(str(column))
    # Our tables must be as we made them; anything else beside them (a person's own table or
    # view over ours) is accepted and left alone.
    for table, expected in _COLUMNS.items():
        if tuple(columns.get(table, ())) != expected:
            raise _Unusable(f"{path} has an unexpected layout of {table}; it is left as it is")
    return "current", ()


def _create_schema(connection: Connection) -> None:
    """Create the tables of this version."""
    for statement in _SCHEMA:
        connection.execute(statement)
    connection.execute(
        "INSERT INTO main.store_meta VALUES ('schema_version', ?)", [str(SCHEMA_VERSION)]
    )


def make_private_directories(directory: Path) -> None:
    """Create ``directory`` and the missing parents, each with mode 0o700; raises ``OSError``.

    Shared with ``storechoice``, whose preference file lives in the same directory.
    """
    # The same as ``searchstore._make_private_directories``: ``mkdir(parents=True, mode=...)``
    # applies the mode to the last directory only, and the umask can narrow it further. A
    # directory that already exists is not changed: it may be the operator's, shared with others.
    missing: list[Path] = []
    current = directory
    while not current.exists():
        missing.append(current)
        current = current.parent
    for created in reversed(missing):
        created.mkdir(mode=0o700)
        created.chmod(0o700)


def _tighten(path: Path) -> None:
    """Set ``path`` to mode 0o600 by path, if it exists; best effort."""
    # ``chmod`` by path opens no descriptor, so it cannot release this process's lock on the file
    # (checked while building this module: another process still could not open it).
    try:
        os.chmod(path, 0o600)
    except FileNotFoundError:
        pass
    except OSError:
        _LOG.debug("could not set the mode of %s", path, exc_info=True)


# --- in-process serialisation ---------------------------------------------------------------------


_Job = tuple[Future[Any], Callable[[], Any]]


class _Lane:
    """The one worker thread that runs every DuckDB operation of this process, in order.

    ``pending`` counts operations submitted and not finished, the running one included; it drops
    when the thread is really done with an operation, or when one is withdrawn before it starts.
    ``stuck`` is set while a running operation has outlived its caller's patience.
    """

    def __init__(self) -> None:
        """An idle lane; the thread is started on first use."""
        self._generation = 0
        self._setup()

    def _setup(self) -> None:
        """Start afresh: no thread, an empty queue, nothing pending, nothing stuck."""
        self._generation += 1
        self._lock = threading.Lock()
        self._queue: SimpleQueue[_Job | None] = SimpleQueue()
        self._thread: threading.Thread | None = None
        self._pending = 0
        self._stuck: Future[Any] | None = None

    def reset(self) -> None:
        """Forget the current thread and queue (tests); the old thread stops after its job."""
        old = self._queue
        self._setup()
        old.put(None)

    def after_fork(self) -> None:
        """In a forked child: the parent's thread does not exist here, so start afresh."""
        # The old queue and lock are not touched: another thread of the parent may have held them
        # at the moment of the fork.
        self._setup()

    @property
    def stuck(self) -> bool:
        """Whether a running operation is taken to be hung."""
        return self._stuck is not None

    def submit(self, work: Callable[[], _T], limit: int) -> Future[_T] | None:
        """Queue ``work``, or return ``None`` when ``limit`` operations are already in line."""
        with self._lock:
            if self._pending >= limit:
                return None
            if self._thread is None or not self._thread.is_alive():
                # A daemon thread: a DuckDB call that never returns must not keep the process
                # from exiting. Being stopped by the exit is like being killed, which leaves
                # the file sound (api-notes, "Kill": every acknowledged commit present, no
                # partial one).
                thread = threading.Thread(
                    target=self._serve, args=(self._queue,), name="boe-insights-store", daemon=True
                )
                thread.start()
                self._thread = thread
            self._pending += 1
            generation = self._generation
            future: Future[_T] = Future()
            self._queue.put((future, work))
        future.add_done_callback(lambda _: self._finished(generation))
        return future

    def mark_stuck(self, future: Future[Any]) -> None:
        """Take the running ``future`` to be hung, unless it has finished meanwhile."""
        with self._lock:
            if not future.done():
                self._stuck = future

    def _serve(self, jobs: SimpleQueue[_Job | None]) -> None:
        """The thread: run each job that was not withdrawn, one at a time, until told to stop."""
        while True:
            job = jobs.get()
            if job is None:
                return
            future, work = job
            # False when the caller withdrew it while it waited: it never runs.
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = work()
            except BaseException as error:
                future.set_exception(error)
            else:
                future.set_result(result)
            with self._lock:
                if self._stuck is future:
                    self._stuck = None

    def _finished(self, generation: int) -> None:
        """Count one operation as out of the line (of the lane it was submitted to)."""
        with self._lock:
            if generation == self._generation:
                self._pending -= 1


# Why one worker thread for the whole process rather than an ``asyncio.Lock`` around
# ``asyncio.to_thread`` (the pattern measured in api-notes, "Threads and asyncio": 0.8 ms of
# event-loop lag against 49.6 ms with DuckDB on the loop). Both keep DuckDB off the loop. But a
# thread started by ``to_thread`` cannot be cancelled: a cancelled caller leaves its ``async with``
# at once and releases the lock while its thread is still inside a transaction, and the next
# operation would then open a second connection beside it. Here the serialisation is the thread
# itself, so it holds for exactly as long as the work runs, whatever happens to the coroutine that
# asked for it. It is module-wide so that two store objects on one file can never have two
# connections open at once either (read-only and read-write connections to one file cannot even
# coexist in a process: api-notes, "Release"). Its own queue, not an executor's, lets a caller
# withdraw a job that has not started, and lets the thread be a daemon.
_LANE = _Lane()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_LANE.after_fork)


def _waiter(future: Future[_T]) -> asyncio.Future[_T]:
    """An event-loop future that settles when ``future`` does, even if nobody waits any more."""
    loop = asyncio.get_running_loop()
    waiter: asyncio.Future[_T] = loop.create_future()

    def settle() -> None:
        """Copy the outcome of ``future`` (on the loop)."""
        if waiter.done():
            return
        if future.cancelled():
            waiter.cancel()
        elif (error := future.exception()) is not None:
            waiter.set_exception(error)
        else:
            waiter.set_result(future.result())

    def done(_: Future[_T]) -> None:
        """Hand the outcome to the loop (on the store's thread)."""
        # A RuntimeError means the loop has closed: the caller is long gone, nobody to tell.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(settle)

    future.add_done_callback(done)
    return waiter


class _Tally:
    """Skip counters, updated from the worker thread and the event loop alike."""

    def __init__(self) -> None:
        """All zero."""
        self._lock = threading.Lock()
        self._counts = StoreCounters()

    def skip(self, kind: _Kind, reason: Literal["queue_full", "timed_out", "failed"]) -> None:
        """Count one skipped operation; status reads are not counted."""
        if kind == "status":
            return
        with self._lock:
            current = self._counts
            changes = {reason: getattr(current, reason) + 1}
            if kind == "read":
                changes["reads_skipped"] = current.reads_skipped + 1
            else:
                changes["writes_dropped"] = current.writes_dropped + 1
            self._counts = replace(current, **changes)

    def snapshot(self) -> StoreCounters:
        """The counters now."""
        with self._lock:
            return self._counts


class _Skip(Enum):
    """Marker for an operation that did not run or did not finish."""

    SKIPPED = "skipped"


_SKIPPED = _Skip.SKIPPED


# --- the DuckDB backend ---------------------------------------------------------------------------


class DuckDBStore:
    """The store in one DuckDB file in ``directory``: ``Settings.store_dir`` in the server.

    Nothing is created until the first write, and nothing is opened until the first operation.
    Each operation opens the file, works in one transaction and closes it again, so other server
    processes can use the file in between. It waits a bounded time for them (``read_max_wait``,
    ``write_max_wait``) and for the operations of this process ahead of it (at most ``max_queue``
    in line), then gives up; after repeated lock timeouts it skips at once for ``lock_cooldown``
    seconds. ``connect`` replaces ``duckdb.connect`` and ``clock`` the time source (tests).
    """

    def __init__(
        self,
        directory: Path,
        *,
        connect: Connector | None = None,
        read_max_wait: float = READ_MAX_WAIT,
        write_max_wait: float = WRITE_MAX_WAIT,
        max_queue: int = MAX_QUEUE,
        stuck_margin: float = STUCK_MARGIN,
        lock_cooldown: float = LOCK_COOLDOWN,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        """Remember the settings; never raises (without ``duckdb`` the store is simply off)."""
        self._directory = directory
        self._path = directory / STORE_FILE_NAME
        self._read_max_wait = read_max_wait
        self._write_max_wait = write_max_wait
        self._max_queue = max_queue
        self._stuck_margin = stuck_margin
        self._lock_cooldown = lock_cooldown
        self._clock = clock
        self._tally = _Tally()
        # Written only on the lane's thread and read anywhere (a plain attribute store is atomic).
        # ``_checked``: the file's layout was found to be this version's in this process.
        self._checked = False
        self._tightened = False
        self._off: str | None = None
        self._failures_in_a_row = 0
        # Per kind of open (read-only True, read-write False): lock timeouts in a row, and the
        # monotonic time until which that kind skips at once.
        self._busy_in_a_row = {True: 0, False: 0}
        self._cool_until = {True: 0.0, False: 0.0}
        self._duckdb = _import_duckdb()
        if self._duckdb is None:
            self._off = "the duckdb extra is not installed"
        self._connect: Connector = connect if connect is not None else self._duckdb_connect

    @property
    def path(self) -> Path:
        """The DuckDB file."""
        return self._path

    @property
    def active(self) -> bool:
        """Whether the store is still on (it switches itself off for an unusable file)."""
        return self._off is None

    # -- public operations -----------------------------------------------------------------------

    async def replace_catalogue(self, laws: Sequence[LawSummary]) -> bool:
        """Replace the catalogue table by ``laws``; see :class:`Store`."""
        if self._off is not None:
            return False
        try:
            # Building 20 lists of 12 500 values takes tens of milliseconds: off the loop, and
            # before the file is locked.
            columns = await asyncio.to_thread(_catalogue_columns, laws)
        except Exception:
            self._tally.skip("write", "failed")
            _LOG.warning("could not prepare the catalogue for the store", exc_info=True)
            return False
        replaced_at = self._clock()
        result = await self._run(
            "write",
            lambda connection: _replace_catalogue(connection, columns, replaced_at),
            absent=None,
        )
        return result is not _SKIPPED

    async def read_analysis(self, law_id: str, stamp: datetime | None) -> StoredAnalysis | None:
        """The analysis stored for ``law_id`` with exactly ``stamp``; see :class:`Store`."""
        return (await self.read_analyses([(law_id, stamp)])).get(law_id)

    async def read_analyses(
        self, requests: Sequence[tuple[str, datetime | None]]
    ) -> dict[str, StoredAnalysis]:
        """The analyses stored with exactly the given stamps; see :class:`Store`."""
        wanted: dict[str, str] = {}
        for law_id, stamp in requests:
            if stamp is None:
                # A law without a stamp has nothing to prove the stored data current.
                continue
            text = self._stamp_text("read", stamp)
            if text is not None:
                wanted[law_id] = text
        if not wanted:
            return {}
        result = await self._run(
            "read", lambda connection: _read_analyses(connection, wanted), absent={}
        )
        return {} if result is _SKIPPED else result

    async def write_analysis(
        self, law_id: str, stamp: datetime | None, analysis: LawAnalysis, *, fetched_at: datetime
    ) -> bool:
        """Store ``analysis`` for ``law_id`` with ``stamp``; see :class:`Store`."""
        if stamp is None:
            return False
        text = self._stamp_text("write", stamp)
        if text is None:
            return False
        result = await self._run(
            "write",
            lambda connection: _write_analysis(connection, law_id, text, fetched_at, analysis),
            absent=False,
        )
        # ``False`` from the body is a newer stamp already stored: not written, and not a failure
        # (nothing is counted as skipped).
        return result is True

    async def status(self) -> StoreStatus:
        """What the file holds and what was skipped; counts are ``None`` when unavailable.

        Without a file yet (a fresh install), the counts are zero and nothing is created.
        """
        result = await self._run("status", _counts, absent=_NOTHING_COUNTED)
        counters = self._tally.snapshot()
        if result is _SKIPPED:
            return StoreStatus(
                active=self._off is None, path=self._path, reason=self._off, counters=counters
            )
        laws, rows, replaced_at = result
        return StoreStatus(
            active=self._off is None,
            path=self._path,
            reason=self._off,
            laws_with_analysis=laws,
            catalogue_rows=rows,
            catalogue_replaced_at=replaced_at,
            counters=counters,
        )

    def _stamp_text(self, kind: _Kind, stamp: datetime) -> str | None:
        """``stamp`` in stored form; ``None`` (counted and logged) when it cannot be converted."""
        try:
            return stamp_text(stamp)
        except Exception:
            # An aware datetime at the edge of the calendar overflows when moved to UTC; a
            # caller's odd value must not become the caller's exception.
            self._tally.skip(kind, "failed")
            _LOG.warning("store %s skipped: unusable stamp %r", kind, stamp, exc_info=True)
            return None

    # -- the event-loop side -----------------------------------------------------------------------

    async def _run(
        self, kind: _Kind, body: Callable[[Connection], _T], *, absent: _T
    ) -> _T | _Skip:
        """Run ``body`` on the lane within the bounds; ``_SKIPPED`` when it did not complete.

        ``absent`` is the result when there is no file to read.
        """
        if self._off is not None:
            return _SKIPPED
        if _LANE.stuck:
            # An earlier call is hung inside DuckDB; everything behind it would only wait.
            self._tally.skip(kind, "timed_out")
            _LOG.debug("store %s skipped: an earlier call is still hung", kind)
            return _SKIPPED
        read_only = kind != "write"
        if time.monotonic() < self._cool_until[read_only]:
            self._tally.skip(kind, "timed_out")
            _LOG.debug("store %s skipped: cooling down after repeated lock timeouts", kind)
            return _SKIPPED
        max_wait = self._read_max_wait if read_only else self._write_max_wait
        # One deadline for the whole wait: in line here, then for the lock of other processes.
        deadline = time.monotonic() + max_wait
        future: Future[_T | _Skip] | None = None
        try:
            future = _LANE.submit(lambda: self._work(kind, deadline, body, absent), self._max_queue)
            if future is None:
                self._tally.skip(kind, "queue_full")
                _LOG.debug("store %s skipped: %d operations already in line", kind, self._max_queue)
                return _SKIPPED
            waiter = _waiter(future)
            # ``asyncio.wait`` never cancels what it waits for, so the job's fate is decided here.
            await asyncio.wait({waiter}, timeout=max(0.0, deadline - time.monotonic()))
            if not waiter.done():
                if future.cancel():
                    # Still in line at the deadline: withdrawn, it will never run.
                    self._tally.skip(kind, "timed_out")
                    _LOG.debug("store %s skipped: waited too long in line", kind)
                    return _SKIPPED
                # Already running: it ends by itself at its deadline (lock retries) or soon after
                # (the work itself), so it gets the margin; past that it is taken to be hung.
                await asyncio.wait({waiter}, timeout=self._stuck_margin)
                if not waiter.done():
                    _LANE.mark_stuck(future)
                    self._tally.skip(kind, "timed_out")
                    _LOG.warning("store %s abandoned: DuckDB did not answer in time", kind)
                    return _SKIPPED
            return waiter.result()
        except asyncio.CancelledError:
            # A cancelled caller withdraws its job if it has not started. One that is running
            # cannot be stopped: it finishes its transaction (commit or rollback) and closes its
            # connection on the lane, which admits nothing else until then. So a cancelled call
            # leaves no lock held, no connection open and no half-written law.
            if future is not None:
                future.cancel()
            raise
        except Exception:
            # The lane catches everything itself; this is the thread failing to start or
            # something equally unexpected. Never the caller's problem.
            self._tally.skip(kind, "failed")
            _LOG.warning("store %s failed", kind, exc_info=True)
            return _SKIPPED

    # -- the lane side (one thread, one operation at a time) ---------------------------------------

    def _work(
        self, kind: _Kind, deadline: float, body: Callable[[Connection], _T], absent: _T
    ) -> _T | _Skip:
        """Open, check, run ``body`` in one transaction, close; never raises."""
        read_only = kind != "write"
        try:
            if self._off is not None:
                return _SKIPPED
            if time.monotonic() >= deadline:
                # Reached the front of the line just as its time ran out.
                self._tally.skip(kind, "timed_out")
                return _SKIPPED
            result = self._operate(read_only, deadline, body, absent)
        except _NoFile:
            return absent
        except _Busy:
            self._tally.skip(kind, "timed_out")
            self._note_busy(read_only)
            _LOG.debug("store %s skipped: the file stayed locked by another process", kind)
            return _SKIPPED
        except _Unusable as error:
            self._tally.skip(kind, "failed")
            self._switch_off(str(error))
            return _SKIPPED
        except Exception:
            self._tally.skip(kind, "failed")
            # Check the file again on the next operation: it may have been replaced, removed or
            # rewritten by another version meanwhile.
            self._checked = False
            self._failures_in_a_row += 1
            _LOG.warning("store %s failed", kind, exc_info=True)
            if self._failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                self._switch_off(
                    f"{self._path} failed {self._failures_in_a_row} times in a row; it is left as "
                    "it is (delete it to let the store start afresh)"
                )
            return _SKIPPED
        self._failures_in_a_row = 0
        return result

    def _operate(
        self, read_only: bool, deadline: float, body: Callable[[Connection], _T], absent: _T
    ) -> _T:
        """The operation proper; raises ``_NoFile``, ``_Busy``, ``_Unusable`` or what failed."""
        # Read-only opens for everything but writes, from the first operation on. Read-only
        # holders in several processes do not block one another, so a process started while
        # another holds the file read-only (a person's ``duckdb -readonly`` session) can still
        # read; a writer is blocked by any holder, read-only or not (api-notes, "Read-only
        # holders"), so they cost writers nothing more. The facts against them are handled: a
        # read-only open fails when the file does not exist (a read then has nothing to find and
        # creates nothing), it cannot coexist with a read-write connection in one process (the
        # lane never has two connections open), and it cannot create or rebuild the tables (only
        # a write does that). It also reads a WAL left by a killed writer, without replaying it
        # into the file (checked while building this module); the next read-write open does.
        # ``Path.exists`` is a ``stat`` by path and opens no descriptor.
        if not self._path.exists():
            if read_only:
                raise _NoFile
            try:
                make_private_directories(self._directory)
            except OSError as error:
                raise _Unusable(f"cannot create {self._directory}: {error}") from error
        connection = self._open(read_only, deadline)
        self._busy_in_a_row[read_only] = 0
        if not read_only:
            # A read-write open means nobody else holds the file: readers may try again too.
            self._busy_in_a_row[True] = 0
        try:
            connection.execute("BEGIN TRANSACTION")
            try:
                if self._check_schema(connection, writable=not read_only):
                    if not read_only or not self._tightened:
                        # Only now that the file is known to be ours. DuckDB creates it with the
                        # umask's mode and rejects one created empty beforehand, so the mode is
                        # set after the open, by path.
                        _tighten(self._path)
                        self._tightened = True
                    result = body(connection)
                else:
                    result = absent
                connection.execute("COMMIT")
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except Exception:
                    _LOG.debug("rollback failed", exc_info=True)
                raise
            if not read_only:
                # DuckDB creates the WAL beside the file with the umask's mode, and the directory
                # protects it only when the store created the directory (an existing one is not
                # changed). So it is set to 0o600 by path, never by opening it, as long as it
                # exists (the close's checkpoint usually removes it). Best effort, and only a
                # narrowing of a short window: the data is public BOE data.
                _tighten(Path(f"{self._path}.wal"))
        finally:
            # Closing the only connection releases the file lock at once (api-notes, "Release").
            connection.close()
        return result

    def _open(self, read_only: bool, deadline: float) -> Connection:
        """Open the file, retrying while another process holds it, until ``deadline``.

        Raises ``_Busy`` when the deadline passes, ``_Unusable`` for a file that is not a DuckDB
        database, ``_NoFile`` when a read finds only an empty file, and the DuckDB error for
        anything else.
        """
        # The file is never opened by any other means while a connection may be open: DuckDB's
        # lock is a POSIX lock, and closing ANY descriptor of the file in this process drops it
        # (api-notes, "Lock lost by an unrelated open"). So the store never reads the file to
        # recognise it; DuckDB's error text classifies it instead. ``stat``, ``chmod`` and
        # ``unlink`` work by path and open nothing.
        empty_since: float | None = None
        while True:
            try:
                return self._connect(str(self._path), read_only)
            except Exception as error:
                if not self._is_io_error(error):
                    raise
                message = str(error)
                if _NOT_A_DATABASE in message:
                    if _size(self._path) != 0:
                        raise _Unusable(
                            f"{self._path} is not a DuckDB database; it is left as it is (delete "
                            "it to let the store start afresh)"
                        ) from error
                    # Zero bytes hold nothing. Another process holding the file would have given
                    # a lock conflict, so this is DuckDB's moment between creating a file and
                    # locking it, or a creation that never finished (a killed process).
                    now = time.monotonic()
                    empty_since = now if empty_since is None else empty_since
                    if now - empty_since >= EMPTY_FILE_GRACE:
                        _remove_empty(self._path)
                        if read_only:
                            raise _NoFile from error
                        empty_since = None
                        continue
                elif _LOCK_CONFLICT not in message:
                    raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Busy
            time.sleep(min(remaining, random.uniform(*RETRY_SLEEP)))

    def _check_schema(self, connection: Connection, *, writable: bool) -> bool:
        """Make sure the file has this version's tables; ``False`` when a reader finds none."""
        if self._checked:
            # Checked again on every operation, because another process may have rebuilt the
            # file meanwhile; it is one primary-key lookup.
            version = _version(connection)
            if version == SCHEMA_VERSION:
                return True
            if version is not None and version > SCHEMA_VERSION:
                raise _Unusable(
                    f"{self._path} was rewritten by a newer version of boe-insights-mcp (schema "
                    f"{version}); the store is off for this process"
                )
            self._checked = False
        state, drop = _inspect(connection, self._path)
        if state == "current":
            self._checked = True
            return True
        if not writable:
            # Empty, or ours but older: a reader finds nothing there; the next write sets it up.
            return False
        # Two processes cannot race to create the tables: DuckDB's file lock admits one
        # read-write process at a time.
        if state == "rebuild":
            # Ours, but an older version: a cache, so rebuilding costs requests, never data. Only
            # the tables that version is known to have are dropped, nothing a person added.
            for table in drop:
                connection.execute(f"DROP TABLE IF EXISTS main.{_quoted(table)}")
            _LOG.info("rebuilt the store %s for schema %s", self._path, SCHEMA_VERSION)
        _create_schema(connection)
        self._checked = True
        return True

    def _note_busy(self, read_only: bool) -> None:
        """Count a lock timeout of this kind of open, and start a cooldown after several."""
        self._busy_in_a_row[read_only] += 1
        # Not reset when a cooldown starts: if the file is still held when it ends, the one
        # operation that tries again starts the next cooldown at once.
        if self._busy_in_a_row[read_only] >= LOCK_TIMEOUTS_BEFORE_COOLDOWN:
            self._cool_until[read_only] = time.monotonic() + self._lock_cooldown
            _LOG.info(
                "store %s skipped for %.0f s: another process keeps %s locked",
                "reads" if read_only else "writes",
                self._lock_cooldown,
                self._path,
            )

    def _switch_off(self, reason: str) -> None:
        """Stop using the file for the rest of this process, and say why once."""
        if self._off is None:
            self._off = reason
            _LOG.warning("the store is off: %s", reason)

    def _is_io_error(self, error: Exception) -> bool:
        """Whether ``error`` is DuckDB's ``IOException`` (the lock and file-format errors)."""
        return self._duckdb is not None and isinstance(error, self._duckdb.IOException)

    def _duckdb_connect(self, path: str, read_only: bool) -> Connection:
        """``duckdb.connect`` with the store's configuration."""
        assert self._duckdb is not None  # the store is off, and never connects, without it
        return self._duckdb.connect(path, read_only=read_only, config=dict(_CONNECT_CONFIG))


def _size(path: Path) -> int:
    """The size of ``path`` by ``stat`` (no descriptor is opened); 0 when it has gone."""
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _remove_empty(path: Path) -> None:
    """Remove ``path`` if it is still an empty file, saying so."""
    try:
        if path.stat().st_size == 0:
            path.unlink()
            # A warning, not an info line: a file is never removed without saying so.
            _LOG.warning("removed the empty store file %s (an unfinished creation)", path)
    except FileNotFoundError:
        pass
