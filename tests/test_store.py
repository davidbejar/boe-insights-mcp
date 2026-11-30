"""Tests of the DuckDB store against a real DuckDB file in ``tmp_path``.

Skipped as a whole when the ``duckdb`` extra is not installed (CI runs both ways); the on/off rule
and the do-nothing backend are tested in ``test_store_choice.py``, which needs no duckdb. The
two-process tests are in ``test_store_processes.py``.

Failures are injected through the store's ``connect`` parameter: :class:`Probe` wraps the real
``duckdb.connect`` and can block, fail on connect, fail on one SQL statement, and count how many
connections are open at once.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
import sys
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from boe_insights_mcp.models import CodedValue, LawAnalysis, LawSummary, as_list
from boe_insights_mcp.store import (
    SCHEMA_VERSION,
    STORE_FILE_NAME,
    DuckDBStore,
    Store,
    StoreCounters,
)

from .conftest import FIXTURE_DIR

duckdb = pytest.importorskip("duckdb")

STAMP = datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC)
NEWER_STAMP = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
OLDER_STAMP = datetime(2026, 11, 20, 8, 50, 0, tzinfo=UTC)
FETCHED = datetime(2026, 11, 30, 11, 0, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
LAW = "BOE-A-2015-10566"
OTHER = "BOE-A-2015-10565"

ANALYSIS_FIXTURES = sorted(p.name for p in FIXTURE_DIR.glob("analisis_*.json"))
LOCK_ERROR = (
    'IO Error: Could not set lock on file "store.duckdb": Conflicting lock is held in python '
    "(PID 1) by user someone. See also https://duckdb.org/docs/current/connect/concurrency"
)


def analysis_fixture(name: str) -> LawAnalysis:
    """The parsed analysis of a recorded ``/analisis`` response."""
    data = json.loads((FIXTURE_DIR / name).read_bytes())["data"]
    return LawAnalysis.model_validate(as_list(data)[0])


def catalogue_fixture() -> list[LawSummary]:
    """Ten real search hits."""
    data = json.loads((FIXTURE_DIR / "search_page_limit10.json").read_bytes())["data"]
    return [LawSummary.model_validate(hit) for hit in data]


def small_analysis(marker: str = "a") -> LawAnalysis:
    """An analysis with references on both sides, an empty id and repeated text."""
    return LawAnalysis.model_validate(
        {
            "subjects": [{"code": "6936", "text": f"Transportes {marker}"}],
            "notes": [f"Entrada en vigor {marker}"],
            "earlier": [
                {
                    "law_id": "BOE-A-2014-9467",
                    "relation": {"code": "210", "text": "DEROGA"},
                    "text": f"Arts. 12 a 15 {marker}",
                },
                {
                    "law_id": "",
                    "relation": {"code": "270", "text": "MODIFICA"},
                    "text": "en BOE núm. 57, de 7 de marzo de 2007 ",
                },
            ],
            "later": [
                {
                    "law_id": "BOE-A-2020-3824",
                    "relation": {"code": "270", "text": "SE MODIFICA"},
                    "text": f"el art. 6.2, por Real Decreto-ley 8/2020 {marker}",
                },
            ],
        }
    )


def file_digest(path: Path) -> str:
    """The sha256 of a file (only called while the store has no connection open)."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def query(path: Path, sql: str, params: list[Any] | None = None) -> list[tuple[Any, ...]]:
    """Run one read-only query on the store's file from the test (never during an operation)."""
    connection = duckdb.connect(str(path), read_only=True)
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


class Probe:
    """A ``connect`` for the store that wraps ``duckdb.connect`` and can inject faults."""

    def __init__(self) -> None:
        """Start with no fault armed."""
        self.calls = 0
        self.open = 0
        self.max_open = 0
        self.entered = threading.Event()
        self.block: threading.Event | None = None
        self.connect_error: BaseException | None = None
        self.connect_errors_left = 0
        self.fail_on: tuple[str, BaseException] | None = None
        self._lock = threading.Lock()

    def __call__(self, path: str, read_only: bool) -> Wrapped:
        """Open the file (after blocking or failing, when armed)."""
        with self._lock:
            self.calls += 1
        self.entered.set()
        if self.block is not None:
            self.block.wait(10)
        if self.connect_error is not None and self.connect_errors_left != 0:
            self.connect_errors_left -= 1
            raise self.connect_error
        connection = duckdb.connect(path, read_only=read_only)
        with self._lock:
            self.open += 1
            self.max_open = max(self.max_open, self.open)
        return Wrapped(connection, self)

    def fail_connect(self, error: BaseException, times: int = -1) -> None:
        """Make the next ``times`` connects raise ``error`` (``-1``: all of them)."""
        self.connect_error = error
        self.connect_errors_left = times

    def closed(self) -> None:
        """Count one connection as closed."""
        with self._lock:
            self.open -= 1


class Wrapped:
    """A DuckDB connection whose ``execute`` can be made to fail on one statement."""

    def __init__(self, connection: Any, probe: Probe) -> None:
        """Wrap ``connection`` for ``probe``."""
        self._connection = connection
        self._probe = probe

    def execute(self, sql: str, parameters: object = None) -> Wrapped:
        """Run ``sql``, unless it contains the armed fragment."""
        armed = self._probe.fail_on
        if armed is not None and armed[0] in sql:
            raise armed[1]
        self._connection.execute(sql, parameters)
        return self

    def fetchone(self) -> Any:
        """Delegate."""
        return self._connection.fetchone()

    def fetchall(self) -> Any:
        """Delegate."""
        return self._connection.fetchall()

    def close(self) -> None:
        """Close and count."""
        self._connection.close()
        self._probe.closed()


def make(tmp_path: Path, probe: Probe | None = None, **bounds: Any) -> DuckDBStore:
    """A store in ``tmp_path / 'store'`` with a fixed clock."""
    return DuckDBStore(tmp_path / "store", connect=probe, clock=lambda: NOW, **bounds)


async def wait_for_event(event: threading.Event) -> None:
    """Wait for a thread-side event without blocking the loop."""
    assert await asyncio.to_thread(event.wait, 10)


# --- round trips ----------------------------------------------------------------------------------


@pytest.mark.parametrize("fixture", ANALYSIS_FIXTURES)
async def test_an_analysis_round_trips_exactly(tmp_path: Path, fixture: str) -> None:
    analysis = analysis_fixture(fixture)
    opened = make(tmp_path)

    assert await opened.write_analysis(LAW, STAMP, analysis, fetched_at=FETCHED) is True
    stored = await opened.read_analysis(LAW, STAMP)

    assert stored is not None
    assert stored.law_id == LAW
    assert stored.analysis == analysis
    assert stored.analysis.model_dump() == analysis.model_dump()
    assert stored.stamp == STAMP
    assert stored.fetched_at == FETCHED


async def test_a_new_store_object_reads_what_another_wrote(tmp_path: Path) -> None:
    analysis = analysis_fixture("analisis_ley40_2015.json")
    await make(tmp_path).write_analysis(LAW, STAMP, analysis, fetched_at=FETCHED)

    stored = await make(tmp_path).read_analysis(LAW, STAMP)

    assert stored is not None
    assert stored.analysis == analysis


async def test_an_analysis_without_references_round_trips(tmp_path: Path) -> None:
    opened = make(tmp_path)

    await opened.write_analysis(LAW, STAMP, LawAnalysis(), fetched_at=FETCHED)
    stored = await opened.read_analysis(LAW, STAMP)

    assert stored is not None
    assert stored.analysis == LawAnalysis()


@pytest.mark.parametrize("other", [NEWER_STAMP, OLDER_STAMP, STAMP.replace(second=20)])
async def test_a_different_stamp_is_not_stored(tmp_path: Path, other: datetime) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)

    assert await opened.read_analysis(LAW, other) is None
    # A miss is not a skip: nothing went wrong.
    assert (await opened.status()).counters == StoreCounters()


async def test_an_unknown_law_is_not_stored(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)

    assert await opened.read_analysis(OTHER, STAMP) is None


async def test_without_a_stamp_nothing_is_read_or_written(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)

    assert await opened.read_analysis(LAW, None) is None
    assert await opened.write_analysis(OTHER, None, small_analysis(), fetched_at=FETCHED) is False
    assert (await opened.status()).laws_with_analysis == 1


async def test_the_references_are_a_plain_table(tmp_path: Path) -> None:
    analysis = small_analysis()
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, analysis, fetched_at=FETCHED)

    rows = query(
        opened.path,
        "SELECT law_id, direction, position, other_law_id, relation_code, relation_text, text "
        "FROM law_references ORDER BY direction, position",
    )

    assert rows == [
        (LAW, "earlier", 0, "BOE-A-2014-9467", "210", "DEROGA", "Arts. 12 a 15 a"),
        (LAW, "earlier", 1, "", "270", "MODIFICA", "en BOE núm. 57, de 7 de marzo de 2007 "),
        (
            LAW,
            "later",
            0,
            "BOE-A-2020-3824",
            "270",
            "SE MODIFICA",
            "el art. 6.2, por Real Decreto-ley 8/2020 a",
        ),
    ]


async def test_the_reference_table_holds_every_row_of_a_real_analysis(tmp_path: Path) -> None:
    analysis = analysis_fixture("analisis_dogc_f_2017_90436.json")
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, analysis, fetched_at=FETCHED)

    rows = query(
        opened.path,
        "SELECT direction, other_law_id, relation_code, relation_text, text FROM law_references "
        "WHERE law_id = ? ORDER BY direction, position",
        [LAW],
    )

    expected = [
        (direction, ref.law_id, ref.relation.code, ref.relation.text, ref.text)
        for direction, refs in (("earlier", analysis.earlier), ("later", analysis.later))
        for ref in refs
    ]
    assert rows == expected
    assert any(row[1] == "" for row in rows)


async def test_rewriting_a_law_replaces_its_reference_rows(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(
        LAW, STAMP, analysis_fixture("analisis_ley40_2015.json"), fetched_at=FETCHED
    )
    await opened.write_analysis(OTHER, STAMP, small_analysis("other"), fetched_at=FETCHED)

    replacement = small_analysis("b")
    await opened.write_analysis(LAW, NEWER_STAMP, replacement, fetched_at=NOW)

    assert await opened.read_analysis(LAW, STAMP) is None
    stored = await opened.read_analysis(LAW, NEWER_STAMP)
    assert stored is not None
    assert stored.analysis == replacement
    assert stored.fetched_at == NOW
    counts = dict(query(opened.path, "SELECT law_id, count(*) FROM law_references GROUP BY law_id"))
    assert counts == {LAW: 3, OTHER: 3}
    other = await opened.read_analysis(OTHER, STAMP)
    assert other is not None
    assert other.analysis == small_analysis("other")
    assert (await opened.status()).laws_with_analysis == 2


# --- the catalogue --------------------------------------------------------------------------------


def law_from_row(row: dict[str, Any]) -> LawSummary:
    """Rebuild a search hit from one catalogue row (to prove no field is lost)."""

    def coded(prefix: str) -> CodedValue | None:
        code = row[f"{prefix}_code"]
        return None if code is None else CodedValue(code=code, text=row[f"{prefix}_text"])

    stamp = row["update_stamp"]
    return LawSummary(
        identifier=row["law_id"],
        title=row["title"],
        rank=coded("rank"),
        department=coded("department"),
        scope=coded("scope"),
        official_number=row["official_number"],
        enacted_on=row["enacted_on"],
        published_on=row["published_on"],
        effective_from=row["effective_from"],
        updated_at=None
        if stamp is None
        else datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC),
        validity_exhausted=row["validity_exhausted"],
        consolidation_state=coded("consolidation"),
        gazette=row["gazette"],
        gazette_number=row["gazette_number"],
        eli_url=row["eli_url"],
        html_url=row["html_url"],
    )


def catalogue_rows(path: Path) -> list[dict[str, Any]]:
    """Every catalogue row as a dict, in identifier order."""
    connection = duckdb.connect(str(path), read_only=True)
    try:
        cursor = connection.execute("SELECT * FROM catalogue ORDER BY law_id")
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    finally:
        connection.close()


async def test_the_catalogue_holds_every_field_of_every_law(tmp_path: Path) -> None:
    laws = catalogue_fixture()
    opened = make(tmp_path)

    assert await opened.replace_catalogue(laws) is True

    rows = catalogue_rows(opened.path)
    assert [law_from_row(row) for row in rows] == sorted(laws, key=lambda law: law.identifier)
    assert rows[0]["update_stamp"] is not None
    assert len(rows[0]["update_stamp"]) == len("20261120T130824Z")
    status = await opened.status()
    assert status.catalogue_rows == len(laws)
    assert status.catalogue_replaced_at == NOW


async def test_a_law_without_optional_fields_fits_the_catalogue(tmp_path: Path) -> None:
    bare = LawSummary(identifier="BOE-A-1900-1", title="Bare")
    opened = make(tmp_path)

    await opened.replace_catalogue([bare])

    assert [law_from_row(row) for row in catalogue_rows(opened.path)] == [bare]


async def test_replacing_the_catalogue_replaces_it(tmp_path: Path) -> None:
    laws = catalogue_fixture()
    opened = make(tmp_path)
    await opened.replace_catalogue(laws)

    await opened.replace_catalogue(laws[:3])

    assert {row["law_id"] for row in catalogue_rows(opened.path)} == {
        law.identifier for law in laws[:3]
    }


async def test_a_repeated_identifier_keeps_the_first_copy(tmp_path: Path) -> None:
    laws = catalogue_fixture()
    twin = laws[0].model_copy(update={"title": "a later copy"})
    opened = make(tmp_path)

    assert await opened.replace_catalogue([*laws, twin]) is True

    rows = {row["law_id"]: row for row in catalogue_rows(opened.path)}
    assert len(rows) == len(laws)
    assert rows[laws[0].identifier]["title"] == laws[0].title


async def test_a_failed_catalogue_replace_leaves_the_old_table(tmp_path: Path) -> None:
    laws = catalogue_fixture()
    probe = Probe()
    opened = make(tmp_path, probe)
    await opened.replace_catalogue(laws)
    before = catalogue_rows(opened.path)

    # The DELETE has run when the INSERT fails: only the transaction can bring the rows back.
    probe.fail_on = ("INSERT INTO catalogue", duckdb.IOException("IO Error: disk full"))
    assert await opened.replace_catalogue(laws[:2]) is False
    probe.fail_on = None

    assert catalogue_rows(opened.path) == before
    status = await opened.status()
    assert status.catalogue_rows == len(laws)
    assert status.counters.writes_dropped == 1
    assert status.counters.failed == 1
    assert probe.open == 0


async def test_a_failed_law_write_leaves_the_previous_data(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    first = small_analysis("first")
    await opened.write_analysis(LAW, STAMP, first, fetched_at=FETCHED)

    probe.fail_on = ("INSERT INTO law_references", duckdb.ConstraintException("boom"))
    assert (
        await opened.write_analysis(LAW, NEWER_STAMP, small_analysis("second"), fetched_at=NOW)
        is False
    )
    probe.fail_on = None

    stored = await opened.read_analysis(LAW, STAMP)
    assert stored is not None
    assert stored.analysis == first
    assert await opened.read_analysis(LAW, NEWER_STAMP) is None


# --- status ---------------------------------------------------------------------------------------


async def test_the_status_of_a_working_store(tmp_path: Path) -> None:
    opened = make(tmp_path)
    assert isinstance(opened, Store)

    empty = await opened.status()
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    await opened.write_analysis(OTHER, STAMP, LawAnalysis(), fetched_at=FETCHED)
    status = await opened.status()

    assert empty.active is True
    assert empty.laws_with_analysis == 0
    assert empty.catalogue_rows == 0
    assert empty.catalogue_replaced_at is None
    assert status.active is True
    assert status.reason is None
    assert status.path == tmp_path / "store" / STORE_FILE_NAME
    assert status.laws_with_analysis == 2
    assert status.counters == StoreCounters()


# --- schema versions and unusable files -----------------------------------------------------------


def write_database(path: Path, statements: list[str]) -> None:
    """Create a DuckDB file at ``path`` by running ``statements``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = duckdb.connect(str(path))
    try:
        for statement in statements:
            connection.execute(statement)
    finally:
        connection.close()


async def test_an_older_version_is_rebuilt(tmp_path: Path) -> None:
    path = tmp_path / "store" / STORE_FILE_NAME
    write_database(
        path,
        [
            "CREATE TABLE store_meta (key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL)",
            f"INSERT INTO store_meta VALUES ('schema_version', '{SCHEMA_VERSION - 1}')",
            "CREATE TABLE analyses (law_id VARCHAR, blob VARCHAR)",
            "INSERT INTO analyses VALUES ('BOE-A-1', 'old layout')",
            "CREATE TABLE legacy_things (x INTEGER)",
            "CREATE VIEW legacy_view AS SELECT * FROM legacy_things",
        ],
    )
    opened = make(tmp_path)

    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is True

    assert await opened.read_analysis(LAW, STAMP) is not None
    tables = {name for (name,) in query(path, "SELECT table_name FROM duckdb_tables()")}
    assert "legacy_things" not in tables
    assert not query(path, "SELECT view_name FROM duckdb_views() WHERE NOT internal")
    version = query(path, "SELECT value FROM store_meta WHERE key = 'schema_version'")
    assert version == [(str(SCHEMA_VERSION),)]


async def test_a_newer_version_is_left_untouched_and_the_store_is_off(tmp_path: Path) -> None:
    path = tmp_path / "store" / STORE_FILE_NAME
    write_database(
        path,
        [
            "CREATE TABLE store_meta (key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL)",
            f"INSERT INTO store_meta VALUES ('schema_version', '{SCHEMA_VERSION + 1}')",
            "CREATE TABLE future_things (x INTEGER)",
            "INSERT INTO future_things VALUES (42)",
        ],
    )
    digest = file_digest(path)
    probe = Probe()
    opened = make(tmp_path, probe)

    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is False
    assert await opened.read_analysis(LAW, STAMP) is None
    assert await opened.replace_catalogue(catalogue_fixture()) is False
    status = await opened.status()

    assert file_digest(path) == digest
    assert status.active is False
    assert status.reason is not None
    assert "newer" in status.reason
    # Off for the rest of the process: the file is not opened again.
    assert probe.calls == 1


async def test_a_file_that_is_not_a_database_is_left_untouched(tmp_path: Path) -> None:
    path = tmp_path / "store" / STORE_FILE_NAME
    path.parent.mkdir()
    path.write_bytes(b"my notes, not a database\n" * 100)
    digest = file_digest(path)
    opened = make(tmp_path)

    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is False
    assert await opened.read_analysis(LAW, STAMP) is None
    status = await opened.status()

    assert file_digest(path) == digest
    assert status.active is False
    assert status.reason is not None
    assert str(path) in status.reason


async def test_a_truncated_database_is_left_untouched(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.replace_catalogue(catalogue_fixture())
    await opened.write_analysis(
        LAW, STAMP, analysis_fixture("analisis_ley40_2015.json"), fetched_at=FETCHED
    )
    path = opened.path
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 3])
    digest = file_digest(path)

    damaged = make(tmp_path)
    for _ in range(5):
        assert await damaged.read_analysis(LAW, STAMP) is None
        assert (
            await damaged.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)
            is False
        )
    status = await damaged.status()

    assert file_digest(path) == digest
    assert status.active is False


async def test_an_empty_file_is_replaced_by_a_new_database(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="boe_insights_mcp.store")
    path = tmp_path / "store" / STORE_FILE_NAME
    path.parent.mkdir()
    path.touch()
    opened = make(tmp_path, read_max_wait=0.05, write_max_wait=0.05)

    # Zero bytes hold nothing; after the wait bound it is taken as a creation that never finished.
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is True

    assert await opened.read_analysis(LAW, STAMP) is not None
    assert path.stat().st_size > 0
    # Never removed silently.
    assert any(str(path) in record.getMessage() for record in caplog.records)


async def test_a_foreign_database_is_left_untouched(tmp_path: Path) -> None:
    path = tmp_path / "store" / STORE_FILE_NAME
    write_database(
        path,
        ["CREATE TABLE my_table (x INTEGER)", "INSERT INTO my_table VALUES (1)"],
    )
    digest = file_digest(path)
    opened = make(tmp_path)

    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is False

    assert file_digest(path) == digest
    assert (await opened.status()).active is False


async def test_the_current_version_with_a_wrong_layout_is_left_untouched(tmp_path: Path) -> None:
    path = tmp_path / "store" / STORE_FILE_NAME
    write_database(
        path,
        [
            "CREATE TABLE store_meta (key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL)",
            f"INSERT INTO store_meta VALUES ('schema_version', '{SCHEMA_VERSION}')",
        ],
    )
    digest = file_digest(path)
    opened = make(tmp_path)

    assert await opened.read_analysis(LAW, STAMP) is None

    assert file_digest(path) == digest
    assert (await opened.status()).active is False


async def test_a_newer_version_written_by_another_process_later_turns_the_store_off(
    tmp_path: Path,
) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    connection = duckdb.connect(str(opened.path))
    connection.execute(
        "UPDATE store_meta SET value = ? WHERE key = 'schema_version'", [str(SCHEMA_VERSION + 1)]
    )
    connection.close()
    digest = file_digest(opened.path)

    assert await opened.read_analysis(LAW, STAMP) is None
    assert await opened.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED) is False

    assert file_digest(opened.path) == digest
    assert (await opened.status()).active is False


# --- never raises ---------------------------------------------------------------------------------


def duckdb_errors() -> list[BaseException]:
    """One instance of each DuckDB error class the API notes name, plus a few others."""
    return [
        duckdb.IOException("IO Error: No space left on device"),
        duckdb.ConnectionException("Connection Error: Connection already closed!"),
        duckdb.ResourceInUseException("Resource In Use Error: connection is busy"),
        duckdb.CatalogException("Catalog Error: Table does not exist"),
        duckdb.InternalException("INTERNAL Error: something broke"),
        duckdb.TransactionException("TransactionContext Error: conflict"),
        duckdb.OutOfMemoryException("Out of Memory Error"),
        duckdb.SerializationException("Serialization Error"),
        duckdb.Error("generic"),
        OSError(28, "No space left on device"),
        PermissionError(13, "Permission denied"),
        RuntimeError("anything else"),
    ]


@pytest.mark.parametrize("error", duckdb_errors(), ids=lambda e: type(e).__name__)
async def test_a_failing_statement_never_reaches_the_caller(
    tmp_path: Path, error: BaseException
) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)

    probe.fail_on = ("law_references", error)
    assert await opened.read_analysis(LAW, STAMP) is None
    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is False
    probe.fail_on = ("catalogue", error)
    assert await opened.replace_catalogue(catalogue_fixture()) is False
    status = await opened.status()
    probe.fail_on = None

    assert status.counters.reads_skipped == 1
    assert status.counters.writes_dropped == 2
    assert status.counters.failed == 3
    assert probe.open == 0
    # A failure of one operation does not switch the store off.
    assert await opened.read_analysis(LAW, STAMP) is not None


@pytest.mark.parametrize("error", duckdb_errors(), ids=lambda e: type(e).__name__)
async def test_a_failing_connect_never_reaches_the_caller(
    tmp_path: Path, error: BaseException
) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)

    probe.fail_connect(error, times=1)
    assert await opened.read_analysis(LAW, STAMP) is None
    status = await opened.status()

    assert status.counters.reads_skipped == 1
    assert status.counters.failed == 1
    # The next operation opens the file again and works.
    assert await opened.read_analysis(LAW, STAMP) is not None


async def test_a_stored_row_that_no_longer_validates_is_not_stored(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    connection = duckdb.connect(str(opened.path))
    connection.execute("UPDATE analyses SET subjects = [{'code': NULL, 'text': 'x'}]")
    connection.close()

    assert await opened.read_analysis(LAW, STAMP) is None
    assert (await opened.status()).counters.failed == 1


async def test_a_stamp_that_cannot_be_converted_never_reaches_the_caller(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    # Moving this to UTC overflows past datetime.max.
    edge = datetime.max.replace(tzinfo=timezone(-timedelta(hours=1)))

    assert await opened.read_analysis(LAW, edge) is None
    assert await opened.write_analysis(LAW, edge, small_analysis(), fetched_at=FETCHED) is False

    counters = (await opened.status()).counters
    assert counters.failed == 2
    assert counters.reads_skipped == 1
    assert counters.writes_dropped == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
async def test_an_unwritable_directory_turns_the_store_off(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    try:
        opened = DuckDBStore(locked / "store")
        assert (
            await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is False
        )
        assert await opened.read_analysis(LAW, STAMP) is None
        status = await opened.status()
    finally:
        locked.chmod(0o700)

    assert status.active is False
    assert status.reason is not None
    assert not (locked / "store").exists()


# --- bounded waits --------------------------------------------------------------------------------


async def test_a_full_queue_skips_at_once(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, max_queue=1)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.block = threading.Event()
    probe.entered.clear()
    first = asyncio.create_task(opened.read_analysis(LAW, STAMP))
    await wait_for_event(probe.entered)

    started = time.monotonic()
    assert await opened.read_analysis(LAW, STAMP) is None
    assert await opened.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED) is False
    elapsed = time.monotonic() - started
    probe.block.set()
    probe.block = None

    assert elapsed < 0.5
    assert await first is not None
    counters = (await opened.status()).counters
    assert counters.queue_full == 2
    assert counters.reads_skipped == 1
    assert counters.writes_dropped == 1


async def test_an_operation_that_waited_too_long_in_the_queue_is_skipped(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, read_max_wait=0.05)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.block = threading.Event()
    probe.entered.clear()
    slow = asyncio.create_task(
        opened.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)
    )
    await wait_for_event(probe.entered)
    waiting = asyncio.create_task(opened.read_analysis(LAW, STAMP))
    await asyncio.sleep(0.15)
    probe.block.set()
    probe.block = None

    assert await waiting is None
    assert await slow is True
    counters = (await opened.status()).counters
    assert counters.timed_out == 1
    assert counters.reads_skipped == 1


async def test_a_lock_that_never_frees_gives_up_within_the_bound(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, read_max_wait=0.1, write_max_wait=0.1)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    calls_before = probe.calls
    probe.fail_connect(duckdb.IOException(LOCK_ERROR))

    started = time.monotonic()
    assert await opened.read_analysis(LAW, STAMP) is None
    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is False
    elapsed = time.monotonic() - started
    probe.connect_error = None

    assert elapsed < 1.0
    assert probe.calls - calls_before > 2  # it retried
    status = await opened.status()
    assert status.active is True  # contention is not a reason to switch off
    assert status.counters.timed_out == 2
    assert status.counters.failed == 0


async def test_a_stuck_operation_is_abandoned_by_the_caller(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, read_max_wait=0.02, write_max_wait=0.02, stuck_margin=0.1)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.block = threading.Event()
    probe.entered.clear()

    started = time.monotonic()
    result = await opened.read_analysis(LAW, STAMP)
    elapsed = time.monotonic() - started
    probe.block.set()
    probe.block = None

    assert result is None
    assert elapsed < 1.0
    assert (await opened.status()).counters.timed_out == 1


# --- cancellation ---------------------------------------------------------------------------------


async def test_cancelling_a_running_write_keeps_the_operations_in_line(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    await opened.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)
    analysis = analysis_fixture("analisis_rdl8_2020_BOE-A-2020-3824.json")
    probe.block = threading.Event()
    probe.entered.clear()

    write = asyncio.create_task(opened.write_analysis(LAW, STAMP, analysis, fetched_at=FETCHED))
    await wait_for_event(probe.entered)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write
    # The thread is still inside the write; the next operation must wait for it, not run beside it.
    read = asyncio.create_task(opened.read_analysis(LAW, STAMP))
    await asyncio.sleep(0.05)
    assert not read.done()
    probe.block.set()
    probe.block = None

    stored = await read
    # The write the caller gave up on ran to its end in one transaction: all or nothing.
    assert stored is not None
    assert stored.analysis == analysis
    assert probe.max_open == 1
    assert probe.open == 0
    assert await opened.write_analysis(OTHER, NEWER_STAMP, LawAnalysis(), fetched_at=NOW) is True


async def test_a_cancelled_operation_that_had_not_started_never_runs(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    await opened.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.block = threading.Event()
    probe.entered.clear()
    first = asyncio.create_task(opened.read_analysis(OTHER, STAMP))
    await wait_for_event(probe.entered)

    queued = asyncio.create_task(
        opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    )
    await asyncio.sleep(0.01)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    probe.block.set()
    probe.block = None
    await first

    assert await opened.read_analysis(LAW, STAMP) is None
    assert (await opened.status()).laws_with_analysis == 1


async def test_concurrent_callers_never_open_two_connections(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    other = make(tmp_path, probe)  # a second store object on the same file shares the line

    results = await asyncio.gather(
        *(
            (opened if i % 2 else other).write_analysis(
                f"BOE-A-2020-{i}", STAMP, small_analysis(str(i)), fetched_at=FETCHED
            )
            for i in range(20)
        ),
        *(opened.read_analysis(f"BOE-A-2020-{i}", STAMP) for i in range(20)),
    )

    assert all(result is not False for result in results[:20])
    assert probe.max_open == 1
    assert (await opened.status()).laws_with_analysis == 20


# --- file modes -----------------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
async def test_the_directories_and_the_file_are_private(tmp_path: Path) -> None:
    old_umask = os.umask(0o022)
    try:
        opened = DuckDBStore(tmp_path / "a" / "b" / "store")
        await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    finally:
        os.umask(old_umask)

    for directory in (tmp_path / "a", tmp_path / "a" / "b", tmp_path / "a" / "b" / "store"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(opened.path.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
async def test_an_existing_loose_file_is_tightened(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    opened.path.chmod(0o644)

    reopened = make(tmp_path)
    await reopened.read_analysis(LAW, STAMP)

    assert stat.S_IMODE(opened.path.stat().st_mode) == 0o600


def test_status_paths_use_the_file_name(tmp_path: Path) -> None:
    assert make(tmp_path).path == tmp_path / "store" / STORE_FILE_NAME
