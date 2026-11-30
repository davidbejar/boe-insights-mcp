"""The optional on-disk store: the catalogue and per-law amendment analyses in one DuckDB file.

It holds two things. The catalogue (``catalogue`` table) is one row per law of the daily listing
that ``catalogue.CatalogueStore`` downloads, with every ``models.LawSummary`` field and the law's
update stamp (``fecha_actualizacion``, ``yyyymmddTHHMMSSZ``). The amendment data of a law is its
parsed ``/analisis`` (``models.LawAnalysis``), kept with the update stamp the caller saw for that
law at or before the fetch and with the time of the fetch (``analyses`` and ``law_references``).
A stored analysis is handed back only while its stamp equals the caller's current one.

It sits beside the HTTP cache (``cache``) and the saved-searches file (``searchstore``) and
replaces neither. It is a cache: losing it costs requests, never data. Everything about it is
best effort: no operation raises into its caller (cancellation aside, which belongs to the
caller); a store that cannot work answers "not stored", drops writes, logs and counts why.

Two backends share the :class:`Store` protocol, as the two caches share ``cache.Cache``:
:class:`NullStore` (off: stores nothing) and :class:`DuckDBStore`. :func:`resolve_store` is the
pure on/off rule and :func:`create_store` the factory ``server`` will call with ``settings``.
``duckdb`` is an optional extra, so it is imported lazily and only here. Nothing calls this module
yet; the tools are wired to it in a later increment.

The file-locking facts this design relies on were measured on this project's target platform and
are recorded in ``docs/api-notes.md``, section "DuckDB file locking"; the comments below cite it.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import random
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from boe_insights_mcp.clock import utc_now
from boe_insights_mcp.models import CodedValue, LawAnalysis, LawSummary
from boe_insights_mcp.settings import Settings, StoreChoice

__all__ = [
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
    "resolve_store",
    "stamp_text",
]

_LOG = logging.getLogger(__name__)

SCHEMA_VERSION = 1
"""The layout this code writes; recorded in the file's ``store_meta`` table."""

STORE_FILE_NAME = "store.duckdb"
"""The file's name inside ``Settings.store_dir``."""

# The bounds below come from the measurements in api-notes, "DuckDB file locking": one
# open + write + close takes 16 ms (median, p95 20 ms); when other processes compete for the file,
# the wait for the lock was at most 108 ms with three processes writing every ~200 ms, 609 ms (p95
# 449 ms) against a writer hammering with no pause, and 873 ms with three processes writing back to
# back (10-40 ms sleeps; p99 629 ms).

READ_MAX_WAIT = 0.5
"""Seconds a read may wait in all (in line in this process, then for the file lock).

A read saves one ``/analisis`` request, which costs about 1 s (api-notes 5), so waiting longer
than half of that is a bad trade. It still covers the realistic contention measured (108 ms) and
the p95 of a writer that never pauses (449 ms).
"""

WRITE_MAX_WAIT = 1.0
"""Seconds a write may wait in all before it is dropped.

Longer than a read: a dropped write throws away a fetch that later calls would have reused. It
covers the worst wait measured, three processes writing back to back (873 ms).
"""

MAX_QUEUE = 25
"""How many operations of this process may be in line (running one included) before new ones
are refused at once. At the p95 of 20 ms per operation, 25 in line take 500 ms, the read bound:
an operation further back would most likely time out anyway, so it is not queued at all."""

RETRY_SLEEP = (0.001, 0.005)
"""Range of the random sleep, in seconds, between two tries to open a file locked elsewhere.

Measured with three back-to-back writers: 1-5 ms sleeps gave waits of at most 223 ms (median
20-27 ms) against 873 ms with 10-40 ms sleeps. A failed open costs 4-8 ms by itself, so the retry
rate stays modest; the jitter keeps competing processes out of lock-step.
"""

STUCK_MARGIN = 10.0
"""Seconds past its wait bound after which a caller stops waiting for its operation.

Only a DuckDB call that never returns (a hung file system) gets here: the slowest operation
measured, replacing the 12 500-row catalogue, takes about 0.2 s.
"""

MAX_FAILURES_IN_A_ROW = 5
"""Operations in a row that may fail (not merely wait) before the store switches itself off
for this process: a file that fails every time is broken, and each try costs an open and a
logged warning."""

# DuckDB's own error texts: the only way to tell its ``IOException`` cases apart (api-notes,
# "Two read-write processes"; the second was observed when opening a file of another kind).
_LOCK_CONFLICT = "Could not set lock"
_NOT_A_DATABASE = "not a valid DuckDB database file"

# Never let a store open reach the network: the store needs no extension.
_CONNECT_CONFIG = {"autoinstall_known_extensions": False, "autoload_known_extensions": False}

_T = TypeVar("_T")
_Kind = Literal["read", "write", "status"]


# --- public types --------------------------------------------------------------------------------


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
    the wait bound ran out (in line or for a file locked by another process), or it failed.
    A read that finds nothing, or a stamp that does not match, is not a skip.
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

        All or nothing: on any failure the previous table stays. Returns whether it was replaced.
        """
        ...

    async def read_analysis(self, law_id: str, stamp: datetime | None) -> StoredAnalysis | None:
        """The stored analysis of ``law_id`` if it was stored with exactly ``stamp``, else ``None``.

        ``stamp`` is the law's current update stamp from the catalogue; ``None`` (a law without
        one) is never matched.
        """
        ...

    async def write_analysis(
        self, law_id: str, stamp: datetime | None, analysis: LawAnalysis, *, fetched_at: datetime
    ) -> bool:
        """Store ``analysis`` for ``law_id``, replacing what was stored for it.

        ``stamp`` must be the law's update stamp as seen in the catalogue at or before the fetch,
        never one read after it (api-notes, "Verified after the probe of 2026-11-30": a later
        stamp could pair a new stamp with an old analysis). ``None`` stores nothing. Returns
        whether it was stored.
        """
        ...

    async def status(self) -> StoreStatus:
        """What the store holds and what it skipped."""
        ...


# --- the on/off rule and the factory -----------------------------------------------------------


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

    Builds nothing on disk: the DuckDB backend creates its directory and file on first use.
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


# --- the do-nothing backend --------------------------------------------------------------------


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

    async def write_analysis(
        self, law_id: str, stamp: datetime | None, analysis: LawAnalysis, *, fetched_at: datetime
    ) -> bool:
        """Store nothing; ``False``."""
        return False

    async def status(self) -> StoreStatus:
        """Off, with the reason and the path the file would have."""
        return StoreStatus(active=False, path=self._path, reason=self._reason)


# --- stamps and rows -----------------------------------------------------------------------------


def stamp_text(stamp: datetime) -> str:
    """The BOE form of an update stamp: ``yyyymmddTHHMMSSZ`` in UTC; naive values count as UTC.

    The BOE's stamps have whole seconds (api-notes, "Verified after the probe of 2026-11-30",
    "Format"), so this text is exact for them and is what the store compares.
    """
    moment = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
    return moment.strftime("%Y%m%dT%H%M%SZ")


def _parse_stamp(text: str) -> datetime:
    """The inverse of :func:`stamp_text`."""
    return datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def _naive_utc(moment: datetime) -> datetime:
    """``moment`` in UTC without a time zone, as the ``TIMESTAMP`` columns hold it."""
    # TIMESTAMP rather than TIMESTAMPTZ: the latter is converted to the session's time zone on
    # the way out, so a plain UTC value with the zone re-attached on reading is the simpler truth.
    return (
        (moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment)
        .astimezone(UTC)
        .replace(tzinfo=None)
    )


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
    "CREATE TABLE store_meta (key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL)",
    "CREATE TABLE catalogue ("
    + ", ".join(f"{name} {kind}" for name, kind, _ in _CATALOGUE_COLUMNS)
    + ", PRIMARY KEY (law_id))",
    "CREATE TABLE analyses ("
    "law_id VARCHAR PRIMARY KEY, "
    "update_stamp VARCHAR NOT NULL, "
    "fetched_at TIMESTAMP NOT NULL, "
    "subjects STRUCT(code VARCHAR, text VARCHAR)[] NOT NULL, "
    "notes VARCHAR[] NOT NULL)",
    "CREATE TABLE law_references ("
    "law_id VARCHAR NOT NULL, "
    "direction VARCHAR NOT NULL CHECK (direction IN ('earlier', 'later')), "
    "position INTEGER NOT NULL, "
    "other_law_id VARCHAR NOT NULL, "
    "relation_code VARCHAR NOT NULL, "
    "relation_text VARCHAR NOT NULL, "
    "text VARCHAR NOT NULL, "
    "PRIMARY KEY (law_id, direction, position))",
)
_TABLES = frozenset({"store_meta", "catalogue", "analyses", "law_references"})

# One statement for the whole catalogue: each column goes in as one list parameter and ``unnest``
# turns the lists back into rows. It took 0.17 s for 12 500 rows here, against 1.47 s for
# ``executemany`` and 0.22 s for ``read_json`` of a temporary file (api-notes, "Cost of open,
# work, close"), and it needs no temporary file. The file is locked for other processes meanwhile.
_INSERT_CATALOGUE = "INSERT INTO catalogue SELECT " + ", ".join(
    f"unnest(?::{kind}[])" for _, kind, _ in _CATALOGUE_COLUMNS
)
_INSERT_REFERENCES = (
    "INSERT INTO law_references SELECT unnest(?::VARCHAR[]), unnest(?::VARCHAR[]), "
    "unnest(?::INTEGER[]), unnest(?::VARCHAR[]), unnest(?::VARCHAR[]), unnest(?::VARCHAR[]), "
    "unnest(?::VARCHAR[])"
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
    """The column lists of the ``law_references`` insert for one law."""
    rows = [
        (law_id, direction, position, ref.law_id, ref.relation.code, ref.relation.text, ref.text)
        for direction, references in (("earlier", analysis.earlier), ("later", analysis.later))
        for position, ref in enumerate(references)
    ]
    return [list(column) for column in zip(*rows, strict=True)]


# --- the operations, each run on one connection inside one transaction --------------------------


def _read_analysis(connection: Connection, law_id: str, stamp: str) -> StoredAnalysis | None:
    """Rebuild the stored analysis of ``law_id`` if it was stored with ``stamp``."""
    # The stamp is part of the query, so no caller can get stale data by forgetting to compare.
    # Equality, not "newer than": a stamp only says "something changed" (api-notes, "Verified
    # after the probe of 2026-11-30").
    connection.execute(
        "SELECT fetched_at, subjects, notes FROM analyses WHERE law_id = ? AND update_stamp = ?",
        [law_id, stamp],
    )
    row = connection.fetchone()
    if row is None:
        return None
    fetched_at, subjects, notes = row
    connection.execute(
        "SELECT direction, other_law_id, relation_code, relation_text, text "
        "FROM law_references WHERE law_id = ? ORDER BY direction, position",
        [law_id],
    )
    sides: dict[str, list[dict[str, object]]] = {"earlier": [], "later": []}
    for direction, other, code, relation, text in connection.fetchall():
        sides[direction].append(
            {"law_id": other, "relation": {"code": code, "text": relation}, "text": text}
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
) -> None:
    """Replace everything stored for ``law_id`` by ``analysis``."""
    connection.execute("DELETE FROM law_references WHERE law_id = ?", [law_id])
    connection.execute("DELETE FROM analyses WHERE law_id = ?", [law_id])
    connection.execute(
        "INSERT INTO analyses VALUES (?, ?, ?, ?, ?)",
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


def _replace_catalogue(
    connection: Connection, columns: list[list[object]], replaced_at: datetime
) -> None:
    """Replace the catalogue table's rows by ``columns``."""
    # DELETE and INSERT in the operation's one transaction: a failure in between rolls the DELETE
    # back, so readers in other processes see the old table or the new one, never a half.
    connection.execute("DELETE FROM catalogue")
    connection.execute(_INSERT_CATALOGUE, columns)
    connection.execute(
        "INSERT OR REPLACE INTO store_meta VALUES ('catalogue_replaced_at', ?)",
        [replaced_at.astimezone(UTC).isoformat()],
    )


def _counts(connection: Connection) -> tuple[int, int, datetime | None]:
    """Laws with stored analyses, catalogue rows, and when the catalogue was last replaced."""
    connection.execute("SELECT count(*) FROM analyses")
    (laws,) = connection.fetchone()
    connection.execute("SELECT count(*) FROM catalogue")
    (rows,) = connection.fetchone()
    connection.execute("SELECT value FROM store_meta WHERE key = 'catalogue_replaced_at'")
    replaced = connection.fetchone()
    return int(laws), int(rows), None if replaced is None else datetime.fromisoformat(replaced[0])


# --- schema ---------------------------------------------------------------------------------------


def _names(connection: Connection) -> tuple[set[str], set[str]]:
    """The user tables and views of the file's main schema."""
    connection.execute(
        "SELECT table_name FROM duckdb_tables() "
        "WHERE database_name = current_database() AND schema_name = 'main' AND NOT temporary"
    )
    tables = {str(name) for (name,) in connection.fetchall()}
    connection.execute(
        "SELECT view_name FROM duckdb_views() "
        "WHERE database_name = current_database() AND schema_name = 'main' AND NOT internal"
    )
    views = {str(name) for (name,) in connection.fetchall()}
    return tables, views


def _version(connection: Connection) -> int | None:
    """The schema version recorded in ``store_meta``; ``None`` when missing or not a number.

    Raises the DuckDB error when ``store_meta`` does not exist.
    """
    connection.execute("SELECT value FROM store_meta WHERE key = 'schema_version'")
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


def _prepare_schema(connection: Connection, path: Path) -> None:
    """Create, rebuild or accept the file's tables; raise ``_Unusable`` when it is not ours.

    Runs inside the operation's transaction on a read-write connection. Two processes cannot
    race to create the tables: DuckDB's file lock admits one read-write process at a time.
    """
    tables, views = _names(connection)
    if not tables and not views:
        _create_schema(connection)
        return
    if "store_meta" not in tables:
        # Some other DuckDB database under our file name: it is not ours to drop.
        raise _Unusable(f"{path} holds tables this program did not create; it is left as it is")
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
        # Ours, but older. It is a cache: rebuilding costs requests, never data.
        for view in views:
            connection.execute(f"DROP VIEW {_quoted(view)}")
        for table in tables:
            connection.execute(f"DROP TABLE {_quoted(table)}")
        _create_schema(connection)
        _LOG.info("rebuilt the store %s from schema %s to %s", path, version, SCHEMA_VERSION)
        return
    # The number alone is not trusted: a file with our version and another layout is not ours.
    if tables != _TABLES or views:
        raise _Unusable(f"{path} has an unexpected layout; it is left as it is")


def _create_schema(connection: Connection) -> None:
    """Create the tables of this version in an empty file."""
    for statement in _SCHEMA:
        connection.execute(statement)
    connection.execute("INSERT INTO store_meta VALUES ('schema_version', ?)", [str(SCHEMA_VERSION)])


def _make_private_directories(directory: Path) -> None:
    """Create ``directory`` and the missing parents, each with mode 0o700."""
    # The same as ``searchstore._make_private_directories``: ``mkdir(parents=True, mode=...)``
    # applies the mode to the last directory only, and the umask can narrow it further.
    missing: list[Path] = []
    current = directory
    while not current.exists():
        missing.append(current)
        current = current.parent
    for created in reversed(missing):
        created.mkdir(mode=0o700)
        created.chmod(0o700)


# --- in-process serialisation -------------------------------------------------------------------


class _Lane:
    """The one worker thread that runs every DuckDB operation of this process, in order.

    ``pending`` counts operations submitted and not finished, the running one included; it
    drops when the thread is really done with an operation, or when one is cancelled before
    it starts.
    """

    def __init__(self) -> None:
        """An idle lane; the thread is started on first use."""
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._pending = 0

    def submit(self, work: Callable[[], _T], limit: int) -> Future[_T] | None:
        """Queue ``work``, or return ``None`` when ``limit`` operations are already in line."""
        with self._lock:
            if self._pending >= limit:
                return None
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="boe-insights-store"
                )
            self._pending += 1
            executor = self._executor
        try:
            future = executor.submit(work)
        except BaseException:
            self._finished()
            raise
        future.add_done_callback(lambda _: self._finished())
        return future

    def _finished(self) -> None:
        """Count one operation as out of the line."""
        with self._lock:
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
# coexist in a process: api-notes, "Release"). It also keeps queued store work out of the default
# executor that ``cache.DiskCache`` uses.
_LANE = _Lane()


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

    Nothing is created or opened until the first operation. Each operation opens the file,
    works in one transaction and closes it again, so other server processes can use the file in
    between; it waits a bounded time for them (``read_max_wait``, ``write_max_wait``) and for
    the operations of this process ahead of it (at most ``max_queue`` in line), then gives up.
    ``connect`` replaces ``duckdb.connect`` and ``clock`` the time source (tests).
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
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        """Remember the settings; never raises (without ``duckdb`` the store is simply off)."""
        self._directory = directory
        self._path = directory / STORE_FILE_NAME
        self._read_max_wait = read_max_wait
        self._write_max_wait = write_max_wait
        self._max_queue = max_queue
        self._stuck_margin = stuck_margin
        self._clock = clock
        self._tally = _Tally()
        # Both are written only on the lane's thread and read anywhere (a plain attribute store
        # is atomic). ``_ready``: a read-write open has checked the schema and the file mode.
        self._ready = False
        self._off: str | None = None
        self._failures_in_a_row = 0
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
            # Building 20 lists of 12 500 values takes a few milliseconds: off the loop, and
            # before the file is locked.
            columns = await asyncio.to_thread(_catalogue_columns, laws)
        except Exception:
            self._tally.skip("write", "failed")
            _LOG.warning("could not prepare the catalogue for the store", exc_info=True)
            return False
        replaced_at = self._clock()
        result = await self._run(
            "write", lambda connection: _replace_catalogue(connection, columns, replaced_at)
        )
        return result is not _SKIPPED

    async def read_analysis(self, law_id: str, stamp: datetime | None) -> StoredAnalysis | None:
        """The analysis stored for ``law_id`` with exactly ``stamp``; see :class:`Store`."""
        if stamp is None:
            # A law without a stamp has nothing to prove the stored data current.
            return None
        text = self._stamp_text("read", stamp)
        if text is None:
            return None
        result = await self._run(
            "read", lambda connection: _read_analysis(connection, law_id, text)
        )
        return None if result is _SKIPPED else result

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
        )
        return result is not _SKIPPED

    async def status(self) -> StoreStatus:
        """What the file holds and what was skipped; counts are ``None`` when unavailable."""
        result = await self._run("status", _counts)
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

    async def _run(self, kind: _Kind, body: Callable[[Connection], _T]) -> _T | _Skip:
        """Run ``body`` on the lane within the bounds; ``_SKIPPED`` when it did not complete."""
        if self._off is not None:
            return _SKIPPED
        max_wait = self._write_max_wait if kind == "write" else self._read_max_wait
        # One deadline for the whole wait: in line here, then for the lock of other processes.
        deadline = time.monotonic() + max_wait
        try:
            future = _LANE.submit(lambda: self._work(kind, deadline, body), self._max_queue)
            if future is None:
                self._tally.skip(kind, "queue_full")
                _LOG.debug("store %s skipped: %d operations already in line", kind, self._max_queue)
                return _SKIPPED
            # Cancellation: if this caller is cancelled (or the guard below fires), awaiting the
            # wrapped future cancels the job too. A job that has not started then never runs;
            # one that is running cannot be stopped, finishes its transaction (commit or
            # rollback) and closes its connection on the lane, and the lane admits nothing else
            # until then. So a cancelled call leaves no lock held, no connection open and no
            # half-written law. The guard is only for a DuckDB call that never returns.
            async with asyncio.timeout(max_wait + self._stuck_margin):
                return await asyncio.wrap_future(future)
        except TimeoutError:
            self._tally.skip(kind, "timed_out")
            _LOG.warning("store %s abandoned: DuckDB did not answer in time", kind)
            return _SKIPPED
        except Exception:
            # The lane catches everything itself; this is the submit failing (an interpreter
            # shutting down) or something equally unexpected. Never the caller's problem.
            self._tally.skip(kind, "failed")
            _LOG.warning("store %s failed", kind, exc_info=True)
            return _SKIPPED

    # -- the lane side (one thread, one operation at a time) ---------------------------------------

    def _work(self, kind: _Kind, deadline: float, body: Callable[[Connection], _T]) -> _T | _Skip:
        """Open, check, run ``body`` in one transaction, close; never raises."""
        try:
            if self._off is not None:
                return _SKIPPED
            if time.monotonic() >= deadline:
                # It waited its whole bound in line behind this process's own operations.
                self._tally.skip(kind, "timed_out")
                _LOG.debug("store %s skipped: waited too long in line", kind)
                return _SKIPPED
            result = self._operate(kind, deadline, body)
        except _Busy:
            self._tally.skip(kind, "timed_out")
            _LOG.debug("store %s skipped: the file stayed locked by another process", kind)
            return _SKIPPED
        except _Unusable as error:
            self._tally.skip(kind, "failed")
            self._switch_off(str(error))
            return _SKIPPED
        except Exception:
            self._tally.skip(kind, "failed")
            # Check the file again on the next operation (with a read-write open): it may have
            # been replaced, removed or rewritten by another version meanwhile.
            self._ready = False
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

    def _operate(self, kind: _Kind, deadline: float, body: Callable[[Connection], _T]) -> _T:
        """The operation proper; raises ``_Busy``, ``_Unusable`` or whatever failed."""
        # Read-only opens for reads, once a read-write open has checked the file in this process.
        # Read-only holders in several processes do not block one another, and reads are most
        # operations; a writer is blocked by any holder, read-only or not (api-notes, "Read-only
        # holders"), so a read-only open costs writers nothing more. The facts against it are
        # handled: it fails when the file does not exist yet (the first operation is always
        # read-write and creates it) and it cannot coexist with a read-write connection in one
        # process (the lane never has two connections open).
        read_only = self._ready and kind != "write"
        if not self._ready:
            try:
                _make_private_directories(self._directory)
            except OSError as error:
                raise _Unusable(f"cannot create {self._directory}: {error}") from error
        connection = self._open(read_only, deadline)
        try:
            if not read_only:
                # DuckDB creates the file with the umask's mode and rejects one created empty
                # beforehand, so the mode is set after the open. ``chmod`` by path opens no
                # descriptor, so it cannot release this process's lock (checked: another process
                # still could not open the file). The directory, 0o700, is what protects the file
                # in the moment before, and the WAL beside it, which DuckDB also creates. The umask
                # is not changed instead: it is process-wide, and other threads create files.
                os.chmod(self._path, 0o600)
            connection.execute("BEGIN TRANSACTION")
            try:
                self._check_schema(connection, read_only)
                result = body(connection)
                connection.execute("COMMIT")
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except Exception:
                    _LOG.debug("rollback failed", exc_info=True)
                raise
        finally:
            # Closing the only connection releases the file lock at once (api-notes, "Release").
            connection.close()
        return result

    def _open(self, read_only: bool, deadline: float) -> Connection:
        """Open the file, retrying while another process holds it, until ``deadline``.

        Raises ``_Busy`` when the deadline passes, ``_Unusable`` for a file that is not a DuckDB
        database, and the DuckDB error for anything else.
        """
        # The file is never opened by any other means while a connection may be open: DuckDB's
        # lock is a POSIX lock, and closing ANY descriptor of the file in this process drops it
        # (api-notes, "Lock lost by an unrelated open"). So the store never reads the file to
        # recognise it; DuckDB's error text classifies it instead. ``os.stat`` and ``os.unlink``
        # below work by path and open nothing, and run only between connections.
        removed_empty = False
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
                    # Zero bytes hold nothing. It may be another process's file in the moment
                    # between its creation and its first write, so wait like for a lock; if it
                    # is still empty when the bound runs out, it is a creation that never
                    # finished (a killed process), and removing it loses nothing.
                    if time.monotonic() >= deadline and not removed_empty:
                        removed_empty = True
                        _remove_empty(self._path)
                        continue
                elif _LOCK_CONFLICT not in message:
                    raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Busy
            time.sleep(min(remaining, random.uniform(*RETRY_SLEEP)))

    def _check_schema(self, connection: Connection, read_only: bool) -> None:
        """Make sure the file has this version's tables before the operation uses them."""
        if self._ready:
            # Checked again on every operation, because another process may have rebuilt the
            # file meanwhile; it is one primary-key lookup.
            version = _version(connection)
            if version == SCHEMA_VERSION:
                return
            if version is not None and version > SCHEMA_VERSION:
                raise _Unusable(
                    f"{self._path} was rewritten by a newer version of boe-insights-mcp (schema "
                    f"{version}); the store is off for this process"
                )
            self._ready = False
            if read_only:
                raise RuntimeError(f"{self._path} changed its schema; checking it again")
        _prepare_schema(connection, self._path)
        self._ready = True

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
    """Remove ``path`` if it is still an empty file."""
    try:
        if path.stat().st_size == 0:
            path.unlink()
            # A warning, not an info line: a file is never removed without saying so.
            _LOG.warning("removed the empty store file %s (an unfinished creation)", path)
    except FileNotFoundError:
        pass
