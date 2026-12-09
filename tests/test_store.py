"""Tests of the DuckDB store against a real DuckDB file in ``tmp_path``.

Skipped as a whole when the ``duckdb`` extra is not installed: the suite must also pass without
the extra. The on/off rule and the do-nothing backend are tested in ``test_store_choice.py``,
which needs no duckdb; the tests with other processes are in ``test_store_processes.py``.

Failures are injected through the store's ``connect`` parameter: :class:`Probe` wraps the real
``duckdb.connect`` and can block or fail on connect, block or fail on a statement, look at the
files before a connection closes, and count how many connections are open at once.
"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import logging
import os
import stat
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from boe_insights_mcp import store
from boe_insights_mcp.models import CodedValue, LawAnalysis, LawSummary, as_list
from boe_insights_mcp.store import (
    CATALOGUE_CHUNK,
    MAX_QUEUE,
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


@pytest.fixture(autouse=True)
def fresh_lane() -> Iterator[None]:
    """Give every test its own worker line: a job left hanging must not stall the next test."""
    store._LANE.reset()
    yield
    store._LANE.reset()


def analysis_fixture(name: str) -> LawAnalysis:
    """The parsed analysis of a recorded ``/analisis`` response."""
    data = json.loads((FIXTURE_DIR / name).read_bytes())["data"]
    return LawAnalysis.model_validate(as_list(data)[0])


def catalogue_fixture() -> list[LawSummary]:
    """Ten real search hits."""
    data = json.loads((FIXTURE_DIR / "search_page_limit10.json").read_bytes())["data"]
    return [LawSummary.model_validate(hit) for hit in data]


def many_laws(count: int) -> list[LawSummary]:
    """``count`` distinct laws built from the ten real hits."""
    laws = catalogue_fixture()
    return [
        laws[i % len(laws)].model_copy(update={"identifier": f"BOE-A-X-{i}"}) for i in range(count)
    ]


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


def mode(path: Path) -> int:
    """The permission bits of ``path``."""
    return stat.S_IMODE(path.stat().st_mode)


def query(path: Path, sql: str, params: list[Any] | None = None) -> list[tuple[Any, ...]]:
    """Run one read-only query on the store's file from the test (never during an operation)."""
    connection = duckdb.connect(str(path), read_only=True)
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def write_database(path: Path, statements: list[str]) -> None:
    """Create a DuckDB file at ``path`` by running ``statements``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = duckdb.connect(str(path))
    try:
        for statement in statements:
            connection.execute(statement)
    finally:
        connection.close()


class Probe:
    """A ``connect`` for the store that wraps ``duckdb.connect`` and can inject faults."""

    def __init__(self) -> None:
        """Start with no fault armed."""
        self.calls = 0
        self.modes: list[bool] = []
        self.open = 0
        self.max_open = 0
        self.entered = threading.Event()
        self.block: threading.Event | None = None
        self.connect_error: BaseException | None = None
        self.connect_errors_left = 0
        self.connect_error_writers_only = False
        self.fail_on: tuple[str, BaseException] | None = None
        self.fail_after = 0
        self.pause_on: str | None = None
        self.paused = threading.Event()
        self.resume = threading.Event()
        self.before_close: Callable[[], None] | None = None
        self._lock = threading.Lock()

    def __call__(self, path: str, read_only: bool) -> Wrapped:
        """Open the file (after blocking or failing, when armed)."""
        with self._lock:
            self.calls += 1
            self.modes.append(read_only)
        self.entered.set()
        if self.block is not None:
            self.block.wait(10)
        armed = self.connect_error is not None and self.connect_errors_left != 0
        if armed and not (self.connect_error_writers_only and read_only):
            self.connect_errors_left -= 1
            assert self.connect_error is not None
            raise self.connect_error
        connection = duckdb.connect(path, read_only=read_only)
        with self._lock:
            self.open += 1
            self.max_open = max(self.max_open, self.open)
        return Wrapped(connection, self)

    def fail_connect(
        self, error: BaseException, times: int = -1, *, writers_only: bool = False
    ) -> None:
        """Make the next ``times`` connects raise ``error`` (``-1``: all of them)."""
        self.connect_error = error
        self.connect_errors_left = times
        self.connect_error_writers_only = writers_only

    def healthy(self) -> None:
        """Disarm every fault and release anything blocked."""
        self.connect_error = None
        self.fail_on = None
        self.pause_on = None
        self.resume.set()
        if self.block is not None:
            self.block.set()
            self.block = None

    def closed(self) -> None:
        """Count one connection as closed."""
        with self._lock:
            self.open -= 1


class Wrapped:
    """A DuckDB connection whose statements can be made to fail or to pause."""

    def __init__(self, connection: Any, probe: Probe) -> None:
        """Wrap ``connection`` for ``probe``."""
        self._connection = connection
        self._probe = probe

    def execute(self, sql: str, parameters: object = None) -> Wrapped:
        """Run ``sql``, unless it contains an armed fragment."""
        probe = self._probe
        if probe.pause_on is not None and probe.pause_on in sql:
            probe.paused.set()
            probe.resume.wait(10)
        armed = probe.fail_on
        if armed is not None and armed[0] in sql:
            if probe.fail_after > 0:
                probe.fail_after -= 1
            else:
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
        """Run the probe's check, then close and count."""
        if self._probe.before_close is not None:
            self._probe.before_close()
        self._connection.close()
        self._probe.closed()


def make(tmp_path: Path, probe: Probe | None = None, **bounds: Any) -> DuckDBStore:
    """A store in ``tmp_path / 'store'`` with a fixed clock."""
    return DuckDBStore(tmp_path / "store", connect=probe, clock=lambda: NOW, **bounds)


async def wait_for_event(event: threading.Event) -> None:
    """Wait for a thread-side event without blocking the loop."""
    assert await asyncio.to_thread(event.wait, 10)


async def freed_without_the_collector(kept: weakref.ref[Any]) -> bool:
    """Whether the object behind ``kept`` is freed within a second; the caller disables ``gc``.

    A short wait rather than none: the store's thread drops its own references to a finished
    operation just after it has woken the caller, so the caller can look a moment too early. An
    object held by a reference cycle is never freed while the collector is off, however long.
    """
    for _ in range(200):
        if kept() is None:
            return True
        await asyncio.sleep(0.005)
    return False


async def timed(awaitable: Any) -> tuple[Any, float]:
    """The result of ``awaitable`` and the seconds it took."""
    started = time.monotonic()
    result = await awaitable
    return result, time.monotonic() - started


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


# --- the batch read -------------------------------------------------------------------------------


async def test_a_batch_read_returns_the_laws_whose_stamps_match(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    fixtures = ANALYSIS_FIXTURES[:4]
    for i, name in enumerate(fixtures):
        await opened.write_analysis(f"L{i}", STAMP, analysis_fixture(name), fetched_at=FETCHED)
    await opened.write_analysis("EMPTY", STAMP, LawAnalysis(), fetched_at=FETCHED)
    calls = probe.calls

    found = await opened.read_analyses(
        [
            ("L0", STAMP),
            ("L1", NEWER_STAMP),  # stamp moved on: not stored
            ("L2", STAMP),
            ("L3", None),  # no stamp: never matched
            ("UNKNOWN", STAMP),
            ("EMPTY", STAMP),
            ("L0", STAMP),  # asked twice
        ]
    )

    assert set(found) == {"L0", "L2", "EMPTY"}
    assert found["L0"].analysis == analysis_fixture(fixtures[0])
    assert found["L2"].analysis == analysis_fixture(fixtures[2])
    assert found["EMPTY"].analysis == LawAnalysis()
    assert found["L2"].stamp == STAMP
    assert found["L2"].fetched_at == FETCHED
    assert probe.calls == calls + 1  # one open for the whole batch


async def test_an_empty_batch_opens_nothing(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    calls = probe.calls

    assert await opened.read_analyses([]) == {}
    assert await opened.read_analyses([(LAW, None)]) == {}
    assert probe.calls == calls


async def test_a_batch_of_hundreds_of_laws(tmp_path: Path) -> None:
    opened = make(tmp_path)
    for i in range(120):
        await opened.write_analysis(f"L{i}", STAMP, small_analysis(str(i)), fetched_at=FETCHED)

    found = await opened.read_analyses([(f"L{i}", STAMP) for i in range(200)])

    assert len(found) == 120
    assert found["L119"].analysis == small_analysis("119")


async def test_a_batch_read_is_freed_as_soon_as_the_caller_drops_it(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)

    # Off before the read, so that no collection can free a cycle between the read and the check:
    # a long ranking reads chunk after chunk, and none may wait for the collector to be freed.
    gc.disable()
    try:
        found = await opened.read_analyses([(LAW, STAMP)])
        kept = weakref.ref(found[LAW])
        del found
        assert await freed_without_the_collector(kept)
    finally:
        gc.enable()


async def test_a_failing_batch_read_never_reaches_the_caller(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)

    probe.fail_on = ("FROM main.analyses", duckdb.IOException("IO Error: disk"))
    assert await opened.read_analyses([(LAW, STAMP)]) == {}
    probe.healthy()

    counters = (await opened.status()).counters
    assert counters.reads_skipped == 1
    assert counters.failed == 1


# --- the catalogue --------------------------------------------------------------------------------


def law_from_row(row: dict[str, Any]) -> LawSummary:
    """Rebuild a search hit from one catalogue row (to prove no field is lost)."""

    def coded(prefix: str) -> CodedValue | None:
        """The coded value of the ``prefix`` columns, if any."""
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


async def test_a_large_catalogue_goes_in_whole(tmp_path: Path) -> None:
    laws = many_laws(3 * CATALOGUE_CHUNK + 7)
    opened = make(tmp_path)

    assert await opened.replace_catalogue(laws) is True

    assert (await opened.status()).catalogue_rows == len(laws)
    assert query(opened.path, "SELECT count(DISTINCT law_id) FROM catalogue") == [(len(laws),)]


async def test_a_repeated_identifier_keeps_the_first_copy(tmp_path: Path) -> None:
    laws = catalogue_fixture()
    twin = laws[0].model_copy(update={"title": "a later copy"})
    opened = make(tmp_path)

    assert await opened.replace_catalogue([*laws, twin]) is True

    rows = {row["law_id"]: row for row in catalogue_rows(opened.path)}
    assert len(rows) == len(laws)
    assert rows[laws[0].identifier]["title"] == laws[0].title


@pytest.mark.parametrize("chunks_before_failure", [0, 2])
async def test_a_failed_catalogue_replace_leaves_the_old_table(
    tmp_path: Path, chunks_before_failure: int
) -> None:
    laws = catalogue_fixture()
    probe = Probe()
    opened = make(tmp_path, probe)
    await opened.replace_catalogue(laws)
    before = catalogue_rows(opened.path)

    # The DELETE has run (and maybe some chunks) when an insert fails: only the transaction can
    # bring the old rows back.
    probe.fail_on = ("INSERT INTO main.catalogue", duckdb.IOException("IO Error: disk full"))
    probe.fail_after = chunks_before_failure
    assert await opened.replace_catalogue(many_laws(4 * CATALOGUE_CHUNK)) is False
    probe.healthy()

    assert catalogue_rows(opened.path) == before
    status = await opened.status()
    assert status.catalogue_rows == len(laws)
    assert status.counters.writes_dropped == 1
    assert status.counters.failed == 1
    assert probe.open == 0


async def test_a_naive_clock_counts_as_utc(tmp_path: Path) -> None:
    naive = datetime(2026, 12, 1, 12, 0, 0)
    opened = DuckDBStore(tmp_path / "store", clock=lambda: naive)

    await opened.replace_catalogue(catalogue_fixture())

    assert (await opened.status()).catalogue_replaced_at == naive.replace(tzinfo=UTC)


async def test_a_failed_law_write_leaves_the_previous_data(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    first = small_analysis("first")
    await opened.write_analysis(LAW, STAMP, first, fetched_at=FETCHED)

    probe.fail_on = ("INSERT INTO main.law_references", duckdb.ConstraintException("boom"))
    second = small_analysis("second")
    assert await opened.write_analysis(LAW, NEWER_STAMP, second, fetched_at=NOW) is False
    probe.healthy()

    stored = await opened.read_analysis(LAW, STAMP)
    assert stored is not None
    assert stored.analysis == first
    assert await opened.read_analysis(LAW, NEWER_STAMP) is None


async def test_an_older_stamp_never_replaces_a_newer_one(tmp_path: Path) -> None:
    # A call working from an older catalogue must not undo what a newer one stored (each undo
    # would cost the next call a request); it is "not written", not a failure.
    opened = make(tmp_path)
    newer = small_analysis("newer")
    assert await opened.write_analysis(LAW, NEWER_STAMP, newer, fetched_at=NOW) is True

    assert (
        await opened.write_analysis(LAW, STAMP, small_analysis("older"), fetched_at=FETCHED)
        is False
    )

    kept = await opened.read_analysis(LAW, NEWER_STAMP)
    assert kept is not None and kept.analysis == newer
    assert await opened.read_analysis(LAW, STAMP) is None
    status = await opened.status()
    assert (status.counters.failed, status.counters.writes_dropped) == (0, 0)
    assert status.active


async def test_the_same_or_a_newer_stamp_replaces_the_stored_analysis(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis("first"), fetched_at=FETCHED)

    assert await opened.write_analysis(LAW, STAMP, small_analysis("again"), fetched_at=NOW)
    again = await opened.read_analysis(LAW, STAMP)
    assert again is not None and again.analysis == small_analysis("again")

    assert await opened.write_analysis(LAW, NEWER_STAMP, small_analysis("new"), fetched_at=NOW)
    new = await opened.read_analysis(LAW, NEWER_STAMP)
    assert new is not None and new.analysis == small_analysis("new")


# --- status and a fresh install -------------------------------------------------------------------


async def test_the_status_of_a_working_store(tmp_path: Path) -> None:
    opened = make(tmp_path)
    assert isinstance(opened, Store)

    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    await opened.write_analysis(OTHER, STAMP, LawAnalysis(), fetched_at=FETCHED)
    status = await opened.status()

    assert status.active is True
    assert status.reason is None
    assert status.path == tmp_path / "store" / STORE_FILE_NAME
    assert status.laws_with_analysis == 2
    assert status.catalogue_rows == 0
    assert status.catalogue_replaced_at is None
    assert status.counters == StoreCounters()


async def test_reads_and_status_on_a_fresh_install_create_nothing(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)

    assert await opened.read_analysis(LAW, STAMP) is None
    assert await opened.read_analyses([(LAW, STAMP)]) == {}
    status = await opened.status()

    assert status.active is True
    assert status.laws_with_analysis == 0
    assert status.catalogue_rows == 0
    assert status.counters == StoreCounters()
    assert not (tmp_path / "store").exists()
    assert probe.calls == 0


async def test_the_first_read_of_an_existing_file_opens_it_read_only(tmp_path: Path) -> None:
    await make(tmp_path).write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    probe = Probe()
    fresh = make(tmp_path, probe)

    assert await fresh.read_analysis(LAW, STAMP) is not None
    await fresh.status()
    assert await fresh.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)

    assert probe.modes == [True, True, False]


# --- schema versions and unusable files -----------------------------------------------------------


async def test_an_older_version_this_program_never_wrote_is_left_untouched(tmp_path: Path) -> None:
    path = tmp_path / "store" / STORE_FILE_NAME
    write_database(
        path,
        [
            "CREATE TABLE store_meta (key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL)",
            # Version 0 never existed: 1 was the first this program wrote.
            "INSERT INTO store_meta VALUES ('schema_version', '0')",
            "CREATE TABLE analyses (law_id VARCHAR, blob VARCHAR)",
            "CREATE TABLE someone_elses (x INTEGER)",
        ],
    )
    digest = file_digest(path)
    opened = make(tmp_path)

    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is False
    assert await opened.read_analysis(LAW, STAMP) is None

    assert file_digest(path) == digest
    status = await opened.status()
    assert status.active is False
    assert status.reason is not None


async def test_a_known_older_version_is_rebuilt_and_nothing_else_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No older version exists yet; pretend version 0 was ours with one table.
    monkeypatch.setattr(store, "_REBUILDABLE", {0: ("store_meta", "analyses")})
    path = tmp_path / "store" / STORE_FILE_NAME
    write_database(
        path,
        [
            "CREATE TABLE store_meta (key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL)",
            "INSERT INTO store_meta VALUES ('schema_version', '0')",
            "CREATE TABLE analyses (law_id VARCHAR, blob VARCHAR)",
            "INSERT INTO analyses VALUES ('BOE-A-1', 'old layout')",
            "CREATE TABLE someone_elses (x INTEGER)",
            "INSERT INTO someone_elses VALUES (7)",
            "CREATE VIEW someone_elses_view AS SELECT * FROM someone_elses",
        ],
    )
    opened = make(tmp_path)

    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is True

    assert await opened.read_analysis(LAW, STAMP) is not None
    assert query(path, "SELECT x FROM someone_elses") == [(7,)]
    assert query(path, "SELECT count(*) FROM someone_elses_view") == [(1,)]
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
    analysis = analysis_fixture("analisis_ley40_2015.json")
    await opened.write_analysis(LAW, STAMP, analysis, fetched_at=FETCHED)
    path = opened.path
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 3])
    digest = file_digest(path)

    damaged = make(tmp_path)
    for _ in range(5):
        assert await damaged.read_analysis(LAW, STAMP) is None
        written = await damaged.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)
        assert written is False
    status = await damaged.status()

    assert file_digest(path) == digest
    assert status.active is False


async def test_an_empty_file_is_replaced_quickly_and_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="boe_insights_mcp.store")
    path = tmp_path / "store" / STORE_FILE_NAME
    path.parent.mkdir()
    path.touch()
    opened = make(tmp_path)

    # Zero bytes hold nothing: after a short grace it is taken as a creation that never finished.
    written, elapsed = await timed(
        opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    )

    assert written is True
    assert elapsed < 0.4
    assert await opened.read_analysis(LAW, STAMP) is not None
    assert any(str(path) in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    "statements",
    [
        ["CREATE TABLE my_table (x INTEGER)", "INSERT INTO my_table VALUES (1)"],
        ["CREATE SCHEMA a", "CREATE TABLE a.t (x INTEGER)", "INSERT INTO a.t VALUES (1)"],
        ["CREATE SEQUENCE my_sequence"],
        ["CREATE MACRO plus_one(x) AS x + 1"],
        ["CREATE SCHEMA only_a_schema"],
    ],
    ids=["table", "other-schema", "sequence", "macro", "schema"],
)
async def test_a_foreign_database_is_left_untouched(tmp_path: Path, statements: list[str]) -> None:
    path = tmp_path / "store" / STORE_FILE_NAME
    write_database(path, statements)
    path.chmod(0o644)
    digest = file_digest(path)
    opened = make(tmp_path)

    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is False

    assert file_digest(path) == digest
    assert (await opened.status()).active is False
    if sys.platform != "win32":
        assert mode(path) == 0o644  # not ours, so not even its mode is touched


async def test_the_current_version_with_missing_tables_is_left_untouched(tmp_path: Path) -> None:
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


async def test_extra_tables_and_views_beside_ours_are_accepted(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    write_database(
        opened.path,
        [
            "CREATE VIEW amendments AS SELECT * FROM law_references WHERE relation_code = '270'",
            "CREATE TABLE my_notes (law_id VARCHAR, note VARCHAR)",
        ],
    )

    fresh = make(tmp_path)
    assert await fresh.read_analysis(LAW, STAMP) is not None
    assert await fresh.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED) is True
    assert (await fresh.status()).active is True


async def test_one_of_our_tables_with_other_columns_is_left_untouched(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    write_database(opened.path, ["ALTER TABLE law_references DROP COLUMN text"])
    digest = file_digest(opened.path)

    fresh = make(tmp_path)
    assert await fresh.read_analysis(LAW, STAMP) is None

    assert file_digest(opened.path) == digest
    assert (await fresh.status()).active is False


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
    probe.healthy()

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


async def test_stored_rows_that_no_longer_validate_are_misses(tmp_path: Path) -> None:
    opened = make(tmp_path)
    for i in range(7):
        await opened.write_analysis(f"L{i}", STAMP, small_analysis(), fetched_at=FETCHED)
    connection = duckdb.connect(str(opened.path))
    connection.execute(
        "UPDATE analyses SET subjects = [{'code': NULL, 'text': 'x'}] WHERE law_id <> 'L6'"
    )
    connection.close()

    for i in range(6):
        assert await opened.read_analysis(f"L{i}", STAMP) is None
    assert set(await opened.read_analyses([(f"L{i}", STAMP) for i in range(7)])) == {"L6"}

    # A miss, not a failure: the store stays on and the next write replaces the stale row.
    assert opened.active is True
    assert (await opened.status()).counters == StoreCounters()
    assert await opened.read_analysis("L6", STAMP) is not None
    assert await opened.write_analysis("L0", STAMP, small_analysis(), fetched_at=FETCHED) is True
    assert await opened.read_analysis("L0", STAMP) is not None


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
        written = await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
        assert written is False
        assert await opened.read_analysis(LAW, STAMP) is None
        status = await opened.status()
    finally:
        locked.chmod(0o700)

    assert status.active is False
    assert status.reason is not None
    assert not (locked / "store").exists()


# --- bounded waits --------------------------------------------------------------------------------


async def test_the_queue_limit_is_a_backstop_that_refuses_only_beyond_it(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, max_queue=1)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.block = threading.Event()
    probe.entered.clear()
    first = asyncio.create_task(opened.read_analysis(LAW, STAMP))
    await wait_for_event(probe.entered)

    read, read_time = await timed(opened.read_analysis(LAW, STAMP))
    write = await opened.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.healthy()

    assert read is None
    assert write is False
    assert read_time < 0.1
    assert await first is not None
    counters = (await opened.status()).counters
    assert counters.queue_full == 2
    assert counters.reads_skipped == 1
    assert counters.writes_dropped == 1


async def test_many_parallel_reads_all_get_through(tmp_path: Path) -> None:
    # Generous time bounds: this is about the count limit, not about how fast this machine is.
    opened = make(tmp_path, read_max_wait=5.0)
    for i in range(40):
        await opened.write_analysis(f"L{i}", STAMP, LawAnalysis(), fetched_at=FETCHED)

    found = await asyncio.gather(*(opened.read_analysis(f"L{i}", STAMP) for i in range(40)))

    assert all(result is not None for result in found)
    assert (await opened.status()).counters == StoreCounters()
    assert MAX_QUEUE >= 40


async def test_an_operation_waiting_in_line_gives_up_at_its_own_deadline(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, read_max_wait=0.1, write_max_wait=5.0)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    # A write that keeps retrying a file locked elsewhere, for up to five seconds.
    probe.fail_connect(duckdb.IOException(LOCK_ERROR), writers_only=True)
    probe.entered.clear()
    slow = asyncio.create_task(
        opened.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)
    )
    await wait_for_event(probe.entered)

    read, elapsed = await timed(opened.read_analysis(LAW, STAMP))
    probe.healthy()
    await slow

    assert read is None
    assert elapsed < 0.3
    counters = (await opened.status()).counters
    assert counters.timed_out >= 1
    assert counters.reads_skipped == 1


async def test_a_job_abandoned_in_line_never_runs(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, write_max_wait=0.05)
    await opened.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.block = threading.Event()
    probe.entered.clear()
    first = asyncio.create_task(opened.read_analysis(OTHER, STAMP))
    await wait_for_event(probe.entered)

    written = await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.healthy()
    await first

    assert written is False
    assert await opened.read_analysis(LAW, STAMP) is None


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
    probe.healthy()

    assert elapsed < 1.0
    assert probe.calls - calls_before > 2  # it retried
    status = await opened.status()
    assert status.active is True  # contention is not a reason to switch off
    assert status.counters.timed_out == 2
    assert status.counters.failed == 0


async def test_repeated_lock_timeouts_start_a_cooldown(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, read_max_wait=0.05, write_max_wait=0.05, lock_cooldown=0.3)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.fail_connect(duckdb.IOException(LOCK_ERROR))

    for _ in range(store.LOCK_TIMEOUTS_BEFORE_COOLDOWN):
        assert await opened.read_analysis(LAW, STAMP) is None
    calls = probe.calls
    read, elapsed = await timed(opened.read_analysis(LAW, STAMP))
    status, status_time = await timed(opened.status())

    assert read is None
    assert elapsed < 0.02
    assert status_time < 0.02
    assert probe.calls == calls  # skipped without touching the file
    assert status.counters.timed_out == store.LOCK_TIMEOUTS_BEFORE_COOLDOWN + 1

    probe.healthy()
    await asyncio.sleep(0.35)
    assert await opened.read_analysis(LAW, STAMP) is not None


async def test_a_cooldown_for_writers_leaves_readers_alone(tmp_path: Path) -> None:
    # What another process holding the file read-only does: writers wait, readers get in.
    probe = Probe()
    opened = make(tmp_path, probe, write_max_wait=0.05, lock_cooldown=30)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.fail_connect(duckdb.IOException(LOCK_ERROR), writers_only=True)

    for i in range(store.LOCK_TIMEOUTS_BEFORE_COOLDOWN + 1):
        assert not await opened.write_analysis(f"W{i}", STAMP, LawAnalysis(), fetched_at=FETCHED)
    read, elapsed = await timed(opened.read_analysis(LAW, STAMP))
    probe.healthy()

    assert read is not None
    assert elapsed < 0.2


async def test_after_a_stuck_call_later_calls_skip_at_once(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, read_max_wait=0.02, write_max_wait=0.02, stuck_margin=0.1)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    probe.block = threading.Event()
    probe.entered.clear()

    first, first_time = await timed(opened.read_analysis(LAW, STAMP))
    later = [await timed(opened.read_analysis(LAW, STAMP)) for _ in range(3)]
    status, status_time = await timed(opened.status())
    write, write_time = await timed(
        opened.write_analysis(OTHER, STAMP, small_analysis(), fetched_at=FETCHED)
    )

    assert first is None
    assert first_time < 0.5
    assert all(result is None and elapsed < 0.02 for result, elapsed in later)
    assert status_time < 0.02
    assert status.laws_with_analysis is None
    assert write is False
    assert write_time < 0.02

    # Once the stuck call returns, the store works again.
    probe.healthy()
    for _ in range(100):
        if not store._LANE.stuck:
            break
        await asyncio.sleep(0.01)
    assert await opened.read_analysis(LAW, STAMP) is not None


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
    probe.healthy()

    stored = await read
    # The write the caller gave up on ran to its end in one transaction.
    assert stored is not None
    assert stored.analysis == analysis
    assert probe.max_open == 1
    assert probe.open == 0
    assert await opened.write_analysis(OTHER, NEWER_STAMP, LawAnalysis(), fetched_at=NOW) is True


async def test_cancelling_a_write_in_the_middle_of_its_transaction(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, write_max_wait=5.0)
    old = analysis_fixture("analisis_ley40_2015.json")
    await opened.write_analysis(LAW, STAMP, old, fetched_at=FETCHED)
    new = analysis_fixture("analisis_rdl8_2020_BOE-A-2020-3824.json")
    # Pause after the old rows were deleted and before the new ones go in.
    probe.pause_on = "INSERT INTO main.law_references"

    write = asyncio.create_task(opened.write_analysis(LAW, NEWER_STAMP, new, fetched_at=NOW))
    await wait_for_event(probe.paused)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write
    probe.healthy()

    stored = await opened.read_analysis(LAW, NEWER_STAMP)
    assert stored is not None
    assert stored.analysis == new  # all of it, not the analyses row without its references
    assert await opened.read_analysis(LAW, STAMP) is None
    assert query(opened.path, "SELECT count(*) FROM law_references") == [
        (len(new.earlier) + len(new.later),)
    ]


async def test_a_failure_in_the_middle_of_a_transaction_leaves_nothing_half_written(
    tmp_path: Path,
) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    old = analysis_fixture("analisis_ley40_2015.json")
    await opened.write_analysis(LAW, STAMP, old, fetched_at=FETCHED)

    probe.fail_on = ("INSERT INTO main.law_references", duckdb.IOException("IO Error: disk full"))
    new = analysis_fixture("analisis_rdl8_2020_BOE-A-2020-3824.json")
    assert await opened.write_analysis(LAW, NEWER_STAMP, new, fetched_at=NOW) is False
    probe.healthy()

    stored = await opened.read_analysis(LAW, STAMP)
    assert stored is not None
    assert stored.analysis == old
    assert query(opened.path, "SELECT count(*) FROM law_references") == [
        (len(old.earlier) + len(old.later),)
    ]


async def test_concurrent_callers_never_open_two_connections(tmp_path: Path) -> None:
    probe = Probe()
    bounds: dict[str, Any] = {"read_max_wait": 5.0, "write_max_wait": 5.0}
    opened = make(tmp_path, probe, **bounds)
    other = make(tmp_path, probe, **bounds)  # a second store object on the file shares the line
    for i in range(20):
        await opened.write_analysis(f"BOE-A-2019-{i}", STAMP, small_analysis(), fetched_at=FETCHED)

    results = await asyncio.gather(
        *(
            (opened if i % 2 else other).write_analysis(
                f"BOE-A-2020-{i}", STAMP, small_analysis(str(i)), fetched_at=FETCHED
            )
            for i in range(20)
        ),
        *(opened.read_analysis(f"BOE-A-2019-{i}", STAMP) for i in range(20)),
    )

    assert all(result is True for result in results[:20])
    assert all(result is not None for result in results[20:])
    assert probe.max_open == 1
    assert (await opened.status()).laws_with_analysis == 40
    assert (await opened.status()).counters == StoreCounters()
    assert (await other.status()).counters == StoreCounters()


# --- file modes -----------------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
async def test_the_directories_the_store_creates_and_the_file_are_private(tmp_path: Path) -> None:
    old_umask = os.umask(0o022)
    try:
        opened = DuckDBStore(tmp_path / "a" / "b" / "store")
        await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    finally:
        os.umask(old_umask)

    for directory in (tmp_path / "a", tmp_path / "a" / "b", tmp_path / "a" / "b" / "store"):
        assert mode(directory) == 0o700
    assert mode(opened.path) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
async def test_an_existing_loose_file_is_tightened(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)
    opened.path.chmod(0o644)

    reopened = make(tmp_path)
    await reopened.read_analysis(LAW, STAMP)

    assert mode(opened.path) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
async def test_the_wal_is_private_in_a_directory_the_store_did_not_create(tmp_path: Path) -> None:
    directory = tmp_path / "shared"
    directory.mkdir()
    directory.chmod(0o755)
    wal = directory / f"{STORE_FILE_NAME}.wal"
    seen: list[int | None] = []
    probe = Probe()
    probe.before_close = lambda: seen.append(mode(wal) if wal.exists() else None)
    opened = DuckDBStore(directory, connect=probe)
    old_umask = os.umask(0o022)
    try:
        for i in range(3):
            big = LawAnalysis.model_validate({"notes": [f"{i} " + "x" * 1000] * 200})
            await opened.write_analysis(f"L{i}", STAMP, big, fetched_at=FETCHED)
    finally:
        os.umask(old_umask)

    assert any(found is not None for found in seen)
    assert all(found in (None, 0o600) for found in seen)
    assert mode(directory) == 0o755  # a directory the store did not create is not changed
    assert mode(opened.path) == 0o600


def test_status_paths_use_the_file_name(tmp_path: Path) -> None:
    assert make(tmp_path).path == tmp_path / "store" / STORE_FILE_NAME
