"""Tests of the gazette days in the DuckDB store, and of the upgrade of a version 1 file.

Skipped as a whole when the ``duckdb`` extra is not installed; the do-nothing backend and the
store without duckdb are tested in ``test_store_choice.py``. The fault-injecting ``Probe`` and the
small helpers come from ``test_store.py``. A version 1 file is built from the statements version 1
wrote, frozen below as text: deriving them from the current schema would test nothing.
"""

from __future__ import annotations

import asyncio
import gc
import re
import threading
import weakref
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

duckdb = pytest.importorskip("duckdb")

from boe_insights_mcp import store  # noqa: E402
from boe_insights_mcp.models import DailySummary, GazetteIssue, GazetteItem, LawAnalysis  # noqa: E402
from boe_insights_mcp.store import (  # noqa: E402
    GAZETTE_READ_CHUNK,
    SCHEMA_VERSION,
    STORE_FILE_NAME,
    DuckDBStore,
    GazetteDayEntry,
    GazetteDeletion,
    StoreCounters,
    StoredGazetteDay,
)
from boe_insights_mcp.summaries import parse_summary  # noqa: E402

from .conftest import FIXTURE_DIR  # noqa: E402
from .test_store import (  # noqa: E402
    LOCK_ERROR,
    Probe,
    catalogue_fixture,
    duckdb_errors,
    file_digest,
    freed_without_the_collector,
    make,
    query,
    small_analysis,
    timed,
    wait_for_event,
    write_database,
)

FETCHED = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
LATER = datetime(2026, 12, 3, 9, 30, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
STAMP = datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC)
LAW = "BOE-A-2015-10566"
SUNDAY = date(2026, 11, 15)

SUMMARY_FIXTURES = sorted(p.name for p in FIXTURE_DIR.glob("sumario_boe_*.xml"))


@pytest.fixture(autouse=True)
def fresh_lane() -> Iterator[None]:
    """Give every test its own worker line: a job left hanging must not stall the next test."""
    store._LANE.reset()
    yield
    store._LANE.reset()


def fixture_day(name: str) -> date:
    """The day in a fixture's name (``sumario_boe_20200314_trimmed.xml``)."""
    match = re.search(r"(\d{4})(\d{2})(\d{2})", name)
    assert match is not None
    return date(int(match[1]), int(match[2]), int(match[3]))


def summary_fixture(name: str) -> DailySummary:
    """The parsed summary of a recorded ``/boe/sumario`` XML response."""
    return parse_summary((FIXTURE_DIR / name).read_bytes(), fixture_day(name))


def two_issues() -> DailySummary:
    """14 March 2020: the extraordinary issue 67 listed before the ordinary 66."""
    return summary_fixture("sumario_boe_20200314_trimmed.xml")


def synthetic_day(day: date, count: int = 280, marker: str = "") -> DailySummary:
    """A day of ``count`` distinct items built from the real items of 20 November 2026."""
    base = summary_fixture("sumario_boe_20261120_trimmed.xml")
    items = tuple(
        base.items[i % len(base.items)].model_copy(
            update={"identifier": f"BOE-A-{day.isoformat()}-{i}{marker}"}
        )
        for i in range(count)
    )
    return base.model_copy(update={"day": day, "items": items})


def days_from(first: date, count: int) -> list[date]:
    """``count`` consecutive days from ``first``."""
    return [first + timedelta(days=i) for i in range(count)]


# The statements version 1 (0.2.x) ran to create its file, copied from that release's store.py,
# with the version row it wrote. Never derive these from the current schema.
V1_SCHEMA = [
    "CREATE TABLE main.store_meta (key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL)",
    "CREATE TABLE main.catalogue (law_id VARCHAR, title VARCHAR, rank_code VARCHAR, "
    "rank_text VARCHAR, department_code VARCHAR, department_text VARCHAR, scope_code VARCHAR, "
    "scope_text VARCHAR, official_number VARCHAR, enacted_on DATE, published_on DATE, "
    "effective_from DATE, update_stamp VARCHAR, validity_exhausted BOOLEAN, "
    "consolidation_code VARCHAR, consolidation_text VARCHAR, gazette VARCHAR, "
    "gazette_number VARCHAR, eli_url VARCHAR, html_url VARCHAR, PRIMARY KEY (law_id))",
    "CREATE TABLE main.analyses (law_id VARCHAR PRIMARY KEY, update_stamp VARCHAR NOT NULL, "
    "fetched_at TIMESTAMP NOT NULL, subjects STRUCT(code VARCHAR, text VARCHAR)[] NOT NULL, "
    "notes VARCHAR[] NOT NULL)",
    "CREATE TABLE main.law_references (law_id VARCHAR NOT NULL, direction VARCHAR NOT NULL "
    "CHECK (direction IN ('earlier', 'later')), position INTEGER NOT NULL, "
    "other_law_id VARCHAR NOT NULL, relation_code VARCHAR NOT NULL, "
    "relation_text VARCHAR NOT NULL, text VARCHAR NOT NULL, "
    "PRIMARY KEY (law_id, direction, position))",
    "INSERT INTO main.store_meta VALUES ('schema_version', '1')",
]
# What a 0.2.x user has in the file: catalogue rows, an analysis with its references, the
# catalogue's replace time, and a table of their own.
V1_DATA = [
    "INSERT INTO main.catalogue (law_id, title, update_stamp, enacted_on) VALUES "
    "('BOE-A-2015-10566', 'Ley 40/2015', '20261130T104119Z', DATE '2015-10-01'), "
    "('BOE-A-2015-10565', 'Ley 39/2015', '20261120T085000Z', DATE '2015-10-01')",
    "INSERT INTO main.analyses VALUES ('BOE-A-2015-10566', '20261130T104119Z', "
    "TIMESTAMP '2026-11-30 11:00:00', [{'code': '6936', 'text': 'Transportes'}], ['Nota'])",
    "INSERT INTO main.law_references VALUES "
    "('BOE-A-2015-10566', 'earlier', 0, 'BOE-A-2014-9467', '210', 'DEROGA', 'Arts. 12 a 15'), "
    "('BOE-A-2015-10566', 'later', 0, '', '270', 'SE MODIFICA', 'el art. 6.2')",
    "INSERT INTO main.store_meta VALUES ('catalogue_replaced_at', '2026-12-01T12:00:00+00:00')",
    "CREATE TABLE main.my_notes (law_id VARCHAR, note VARCHAR)",
    "INSERT INTO main.my_notes VALUES ('BOE-A-2015-10566', 'mine')",
]
V1_ANALYSIS = LawAnalysis.model_validate(
    {
        "subjects": [{"code": "6936", "text": "Transportes"}],
        "notes": ["Nota"],
        "earlier": [
            {
                "law_id": "BOE-A-2014-9467",
                "relation": {"code": "210", "text": "DEROGA"},
                "text": "Arts. 12 a 15",
            }
        ],
        "later": [
            {
                "law_id": "",
                "relation": {"code": "270", "text": "SE MODIFICA"},
                "text": "el art. 6.2",
            }
        ],
    }
)


def write_v1_file(tmp_path: Path, *extra: str) -> Path:
    """A version 1 store file with data in it, as 0.2.x left it, plus ``extra`` statements."""
    path = tmp_path / "store" / STORE_FILE_NAME
    write_database(path, [*V1_SCHEMA, *V1_DATA, *extra])
    return path


def law_data(path: Path) -> list[list[tuple[Any, ...]]]:
    """Every row of the law tables, the metadata other than the version, and the user's table."""
    return [
        query(path, "SELECT * FROM catalogue ORDER BY law_id"),
        query(path, "SELECT * FROM analyses ORDER BY law_id"),
        query(path, "SELECT * FROM law_references ORDER BY law_id, direction, position"),
        query(path, "SELECT * FROM store_meta WHERE key <> 'schema_version' ORDER BY key"),
        query(path, "SELECT * FROM my_notes"),
    ]


def schema_version(path: Path) -> str:
    """The version recorded in the file."""
    return query(path, "SELECT value FROM store_meta WHERE key = 'schema_version'")[0][0]


def gazette_tables(path: Path) -> set[str]:
    """Which of the gazette tables exist in the file."""
    rows = query(
        path,
        "SELECT table_name FROM duckdb_tables() WHERE table_name IN "
        "('gazette_days', 'gazette_items')",
    )
    return {row[0] for row in rows}


# --- round trips ----------------------------------------------------------------------------------


@pytest.mark.parametrize("fixture", SUMMARY_FIXTURES)
async def test_a_day_round_trips_exactly(tmp_path: Path, fixture: str) -> None:
    summary = summary_fixture(fixture)
    opened = make(tmp_path)

    assert await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED) is True
    found = await opened.read_gazette_days([summary.day])

    stored = found[summary.day]
    assert stored == StoredGazetteDay(summary.day, summary, FETCHED, FETCHED)
    assert stored.summary is not None
    assert stored.summary.model_dump() == summary.model_dump()


async def test_several_issues_on_one_day_keep_their_order(tmp_path: Path) -> None:
    summary = two_issues()
    opened = make(tmp_path)
    await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED)

    stored = (await opened.read_gazette_days([summary.day]))[summary.day].summary

    assert stored is not None
    assert [issue.number for issue in stored.issues] == ["67", "66"]
    assert [item.issue_number for item in stored.items[:2]] == ["67", "66"]
    assert stored.items == summary.items


async def test_a_day_without_an_issue_round_trips(tmp_path: Path) -> None:
    opened = make(tmp_path)

    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED) is True
    found = await opened.read_gazette_days([SUNDAY])

    assert found == {SUNDAY: StoredGazetteDay(SUNDAY, None, FETCHED, FETCHED)}
    assert query(opened.path, "SELECT count(*) FROM gazette_items") == [(0,)]
    rows = query(opened.path, "SELECT has_issue, issues, item_count FROM gazette_days")
    assert rows == [(False, [], 0)]


async def test_an_issue_without_items_round_trips(tmp_path: Path) -> None:
    day = date(2026, 11, 20)
    summary = DailySummary(
        day=day, issues=(GazetteIssue(number="289", identifier="BOE-S-2026-289"),), items=()
    )
    opened = make(tmp_path)

    await opened.write_gazette_day(day, summary, fetched_at=FETCHED)

    assert (await opened.read_gazette_days([day]))[day].summary == summary


async def test_an_item_with_only_the_required_fields_round_trips(tmp_path: Path) -> None:
    day = date(1960, 9, 1)
    bare = GazetteItem(
        identifier="BOE-B-1960-1",
        title="Anuncio",
        section_code="5",
        section_name="V. Anuncios",
        department_code=None,
        department_name=None,
        heading=None,
        issue_number="210",
        first_page=None,
        last_page=None,
        pdf_url=None,
        html_url=None,
    )
    summary = DailySummary(
        day=day, issues=(GazetteIssue(number="210", identifier="BOE-S-1960-210"),), items=(bare,)
    )
    opened = make(tmp_path)

    await opened.write_gazette_day(day, summary, fetched_at=FETCHED)

    assert (await opened.read_gazette_days([day]))[day].summary == summary


async def test_a_naive_fetch_time_counts_as_utc(tmp_path: Path) -> None:
    opened = make(tmp_path)

    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED.replace(tzinfo=None))

    stored = (await opened.read_gazette_days([SUNDAY]))[SUNDAY]
    assert stored.fetched_at == FETCHED
    assert stored.fetched_at.tzinfo is UTC


async def test_a_new_store_object_reads_the_days_another_wrote(tmp_path: Path) -> None:
    summary = two_issues()
    await make(tmp_path).write_gazette_day(summary.day, summary, fetched_at=FETCHED)

    found = await make(tmp_path).read_gazette_days([summary.day])

    assert found[summary.day].summary == summary


async def test_the_items_are_a_plain_table(tmp_path: Path) -> None:
    summary = two_issues()
    opened = make(tmp_path)
    await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED)

    first = query(
        opened.path,
        "SELECT day, position, identifier, title, section_code, section_name, department_code, "
        "department_name, heading, issue_number, first_page, last_page, pdf_url, html_url "
        "FROM gazette_items ORDER BY position LIMIT 1",
    )
    sections = query(
        opened.path,
        "SELECT section_code, count(*) FROM gazette_items GROUP BY section_code ORDER BY 1",
    )

    item = summary.items[0]
    assert first == [
        (
            summary.day,
            0,
            item.identifier,
            item.title,
            item.section_code,
            item.section_name,
            item.department_code,
            item.department_name,
            item.heading,
            item.issue_number,
            item.first_page,
            item.last_page,
            item.pdf_url,
            item.html_url,
        )
    ]
    expected: dict[str, int] = {}
    for each in summary.items:
        expected[each.section_code] = expected.get(each.section_code, 0) + 1
    assert dict(sections) == expected


# --- replacing a day ------------------------------------------------------------------------------


async def test_writing_a_day_again_replaces_it_whole(tmp_path: Path) -> None:
    day = date(2026, 11, 20)
    opened = make(tmp_path)
    await opened.write_gazette_day(day, synthetic_day(day, 40, "a"), fetched_at=FETCHED)
    other = date(2026, 11, 19)
    await opened.write_gazette_day(other, synthetic_day(other, 7), fetched_at=FETCHED)

    replacement = synthetic_day(day, 25, "b")
    assert await opened.write_gazette_day(day, replacement, fetched_at=LATER) is True

    found = await opened.read_gazette_days([day, other])
    assert found[day] == StoredGazetteDay(day, replacement, LATER, LATER)
    assert found[other].summary == synthetic_day(other, 7)
    counts = dict(query(opened.path, "SELECT day, count(*) FROM gazette_items GROUP BY day"))
    assert counts == {day: 25, other: 7}


async def test_a_day_can_change_between_an_issue_and_none(tmp_path: Path) -> None:
    day = date(2026, 11, 21)
    opened = make(tmp_path)
    await opened.write_gazette_day(day, None, fetched_at=FETCHED)

    await opened.write_gazette_day(day, synthetic_day(day, 5), fetched_at=LATER)
    assert (await opened.read_gazette_days([day]))[day].summary == synthetic_day(day, 5)

    await opened.write_gazette_day(day, None, fetched_at=NOW)
    assert (await opened.read_gazette_days([day]))[day] == StoredGazetteDay(day, None, NOW, NOW)
    assert query(opened.path, "SELECT count(*) FROM gazette_items") == [(0,)]


async def test_an_absence_written_with_keep_issue_never_replaces_an_issue(tmp_path: Path) -> None:
    # A 404 cannot be told from a temporary failure: the caller asks the write itself to keep a
    # stored issue, because only the write's own transaction can see what is stored right then.
    day = date(2026, 11, 20)
    opened = make(tmp_path)
    await opened.write_gazette_day(day, synthetic_day(day, 5), fetched_at=FETCHED)

    written = await opened.write_gazette_day(day, None, fetched_at=LATER, keep_issue=True)

    assert written is False
    assert (await opened.read_gazette_days([day]))[day] == StoredGazetteDay(
        day, synthetic_day(day, 5), FETCHED, FETCHED
    )
    # Not a failure: nothing is counted, and the store stays on.
    assert (await opened.status()).counters == StoreCounters()


async def test_an_absence_written_with_keep_issue_still_fills_or_replaces_an_absence(
    tmp_path: Path,
) -> None:
    day, other = date(2026, 11, 15), date(2026, 11, 8)
    opened = make(tmp_path)
    await opened.write_gazette_day(other, None, fetched_at=FETCHED)

    assert await opened.write_gazette_day(day, None, fetched_at=LATER, keep_issue=True) is True
    assert await opened.write_gazette_day(other, None, fetched_at=LATER, keep_issue=True) is True

    found = await opened.read_gazette_days([day, other])
    assert found == {
        day: StoredGazetteDay(day, None, LATER, LATER),
        other: StoredGazetteDay(other, None, LATER, LATER),
    }


async def test_keep_issue_does_not_stop_an_issue_replacing_anything(tmp_path: Path) -> None:
    day = date(2026, 11, 20)
    opened = make(tmp_path)
    await opened.write_gazette_day(day, None, fetched_at=FETCHED)

    assert (
        await opened.write_gazette_day(
            day, synthetic_day(day, 3), fetched_at=LATER, keep_issue=True
        )
        is True
    )
    assert (await opened.read_gazette_days([day]))[day].summary == synthetic_day(day, 3)


async def test_a_summary_of_another_day_is_refused(tmp_path: Path) -> None:
    summary = two_issues()
    opened = make(tmp_path)

    assert await opened.write_gazette_day(SUNDAY, summary, fetched_at=FETCHED) is False

    assert await opened.read_gazette_days([SUNDAY, summary.day]) == {}
    counters = (await opened.status()).counters
    assert (counters.writes_dropped, counters.failed) == (1, 1)
    assert opened.active


async def test_a_summary_without_issues_is_refused_without_counting_towards_off(
    tmp_path: Path,
) -> None:
    # The model allows it, the parser never builds it, and the table would reject it: refused
    # before the file is opened, so repeating it can never switch the store off.
    empty = DailySummary(day=SUNDAY, issues=(), items=())
    probe = Probe()
    opened = make(tmp_path, probe)

    for _ in range(store.MAX_FAILURES_IN_A_ROW + 1):
        assert await opened.write_gazette_day(SUNDAY, empty, fetched_at=FETCHED) is False

    assert probe.calls == 0
    assert opened.active
    assert (await opened.status()).counters.failed == store.MAX_FAILURES_IN_A_ROW + 1
    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED) is True


async def test_a_failed_day_write_leaves_the_previous_day(tmp_path: Path) -> None:
    day = date(2026, 11, 20)
    probe = Probe()
    opened = make(tmp_path, probe)
    first = synthetic_day(day, 30, "first")
    await opened.write_gazette_day(day, first, fetched_at=FETCHED)

    # The day's rows have been deleted when the items insert fails: only the transaction can bring
    # them back.
    probe.fail_on = ("INSERT INTO main.gazette_items", duckdb.IOException("IO Error: disk full"))
    assert await opened.write_gazette_day(day, synthetic_day(day, 9), fetched_at=LATER) is False
    probe.healthy()

    assert (await opened.read_gazette_days([day]))[day] == StoredGazetteDay(
        day, first, FETCHED, FETCHED
    )
    assert probe.open == 0


async def test_cancelling_a_day_write_in_the_middle_of_its_transaction(tmp_path: Path) -> None:
    day = date(2026, 11, 20)
    probe = Probe()
    opened = make(tmp_path, probe, write_max_wait=5.0)
    await opened.write_gazette_day(day, synthetic_day(day, 30, "old"), fetched_at=FETCHED)
    new = synthetic_day(day, 12, "new")
    probe.pause_on = "INSERT INTO main.gazette_items"

    write = asyncio.create_task(opened.write_gazette_day(day, new, fetched_at=LATER))
    await wait_for_event(probe.paused)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write
    probe.healthy()

    # The write the caller gave up on ran to its end in one transaction.
    assert (await opened.read_gazette_days([day]))[day].summary == new
    assert query(opened.path, "SELECT count(*) FROM gazette_items") == [(12,)]


# --- reading many days ----------------------------------------------------------------------------


async def test_a_batch_read_returns_the_stored_days_only(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    summary = two_issues()
    await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=LATER)
    calls = probe.calls

    found = await opened.read_gazette_days([summary.day, SUNDAY, date(2026, 1, 1), SUNDAY])

    assert set(found) == {summary.day, SUNDAY}
    assert found[summary.day].summary == summary
    assert found[SUNDAY].summary is None
    assert found[SUNDAY].fetched_at == LATER
    assert probe.calls == calls + 1  # one open for the whole batch


async def test_a_year_is_read_with_the_stored_days_in_it(tmp_path: Path) -> None:
    opened = make(tmp_path)
    year = days_from(date(2024, 1, 1), 366)
    stored = year[::12]
    for day in stored:
        await opened.write_gazette_day(day, synthetic_day(day, 3), fetched_at=FETCHED)

    found = await opened.read_gazette_days(year)

    assert sorted(found) == stored
    assert all(found[day].summary == synthetic_day(day, 3) for day in stored)


@pytest.mark.parametrize("presence_only", [False, True])
async def test_days_read_are_freed_as_soon_as_the_caller_drops_them(
    tmp_path: Path, presence_only: bool
) -> None:
    opened = make(tmp_path)
    day = date(2024, 1, 1)
    await opened.write_gazette_day(day, synthetic_day(day, 3), fetched_at=FETCHED)

    # Without the cyclic collector, off before the read so that none can run in between: a chunk
    # of days must not wait for it to be freed (a long scan would otherwise hold every chunk it
    # read, a month of items each).
    gc.disable()
    try:
        found: dict[date, Any] = await (
            opened.stored_gazette_days([day]) if presence_only else opened.read_gazette_days([day])
        )
        kept = weakref.ref(found[day])
        del found
        assert await freed_without_the_collector(kept)
    finally:
        gc.enable()


def test_the_item_columns_are_the_item_fields() -> None:
    # A field added to ``GazetteItem`` without a column would be lost on the way through the store.
    assert [name for name, _, _ in store._ITEM_COLUMNS] == list(GazetteItem.model_fields)


def test_a_year_fits_in_a_few_chunks() -> None:
    # A scan covers up to 366 days; the read must not open the file once per day.
    assert GAZETTE_READ_CHUNK >= 31


async def test_a_long_read_opens_the_file_once_per_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "GAZETTE_READ_CHUNK", 4)
    probe = Probe()
    opened = make(tmp_path, probe)
    days = days_from(date(2024, 1, 1), 9)
    for day in days:
        await opened.write_gazette_day(day, synthetic_day(day, 2), fetched_at=FETCHED)
    calls = probe.calls

    # Asked out of order and with a repeat: the chunks follow the calendar.
    found = await opened.read_gazette_days([*reversed(days), days[0]])

    assert sorted(found) == days
    assert all(found[day].summary == synthetic_day(day, 2) for day in days)
    assert probe.calls == calls + 3


async def test_a_chunk_that_fails_leaves_only_its_days_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "GAZETTE_READ_CHUNK", 2)
    probe = Probe()
    opened = make(tmp_path, probe)
    days = days_from(date(2024, 1, 1), 6)
    for day in days:
        await opened.write_gazette_day(day, None, fetched_at=FETCHED)

    # The second chunk's open fails; the first and the third are read.
    opens = 0

    def flaky(path: str, read_only: bool) -> Any:
        """Open through the probe, except the second time."""
        nonlocal opens
        opens += 1
        if opens == 2:
            raise duckdb.IOException("IO Error: disk")
        return probe(path, read_only)

    opened._connect = flaky
    found = await opened.read_gazette_days(days)

    assert sorted(found) == [days[0], days[1], days[4], days[5]]
    counters = (await opened.status()).counters
    assert (counters.reads_skipped, counters.failed) == (1, 1)


async def test_empty_requests_open_nothing(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    calls = probe.calls

    assert await opened.read_gazette_days([]) == {}
    assert await opened.stored_gazette_days([]) == {}
    assert await opened.touch_gazette_days([], NOW) is True
    assert probe.calls == calls


async def test_a_day_whose_items_are_incomplete_is_a_miss(tmp_path: Path) -> None:
    day = date(2026, 11, 20)
    opened = make(tmp_path)
    await opened.write_gazette_day(day, synthetic_day(day, 10), fetched_at=FETCHED)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    connection = duckdb.connect(str(opened.path))
    connection.execute("DELETE FROM gazette_items WHERE position = 4")
    connection.close()

    found = await opened.read_gazette_days([day, SUNDAY])

    # A miss, not a failure: the store stays on and the next write replaces the day.
    assert set(found) == {SUNDAY}
    assert (await opened.status()).counters == StoreCounters()
    assert await opened.write_gazette_day(day, synthetic_day(day, 10), fetched_at=LATER)
    assert day in await opened.read_gazette_days([day])


async def test_a_day_row_that_no_longer_validates_is_a_miss(tmp_path: Path) -> None:
    opened = make(tmp_path)
    summary = two_issues()
    await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    connection = duckdb.connect(str(opened.path))
    connection.execute(
        "UPDATE gazette_days SET issues = [{'number': NULL, 'identifier': 'x'}] WHERE has_issue"
    )
    connection.close()

    assert set(await opened.read_gazette_days([summary.day, SUNDAY])) == {SUNDAY}
    assert (await opened.status()).counters == StoreCounters()


# --- the presence check ---------------------------------------------------------------------------


async def test_the_presence_check_says_which_days_are_stored(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    summary = two_issues()
    await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=LATER)
    await opened.touch_gazette_days([SUNDAY], NOW)
    calls = probe.calls

    entries = await opened.stored_gazette_days([summary.day, SUNDAY, date(2026, 1, 1)])

    assert entries == {
        summary.day: GazetteDayEntry(summary.day, True, len(summary.items), FETCHED, FETCHED),
        SUNDAY: GazetteDayEntry(SUNDAY, False, 0, LATER, NOW),
    }
    assert probe.calls == calls + 1


async def test_the_presence_check_covers_a_year_in_one_open(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    days = days_from(date(2025, 1, 1), 366)
    for day in days[::15]:
        await opened.write_gazette_day(day, None, fetched_at=FETCHED)
    calls = probe.calls

    entries = await opened.stored_gazette_days(days)

    assert sorted(entries) == days[::15]
    assert probe.calls == calls + 1


# --- the last-read stamp --------------------------------------------------------------------------


async def test_touching_days_moves_their_last_read_stamp(tmp_path: Path) -> None:
    opened = make(tmp_path)
    days = days_from(date(2026, 11, 16), 3)
    for day in days:
        await opened.write_gazette_day(day, None, fetched_at=FETCHED)

    assert await opened.touch_gazette_days([days[0], days[2], date(2020, 1, 1)], LATER) is True

    found = await opened.read_gazette_days(days)
    assert [found[day].last_read_at for day in days] == [LATER, FETCHED, LATER]
    assert all(found[day].fetched_at == FETCHED for day in days)
    assert date(2020, 1, 1) not in await opened.stored_gazette_days([date(2020, 1, 1)])


async def test_an_older_touch_never_moves_the_stamp_back(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)

    for moment in (NOW, LATER, NOW - timedelta(seconds=1)):
        assert await opened.touch_gazette_days([SUNDAY], moment) is True

    assert (await opened.read_gazette_days([SUNDAY]))[SUNDAY].last_read_at == NOW


async def test_a_day_with_items_can_be_touched_again_and_again(tmp_path: Path) -> None:
    summary = two_issues()
    opened = make(tmp_path)
    await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED)

    for i in range(5):
        assert await opened.touch_gazette_days([summary.day], LATER + timedelta(minutes=i))

    stored = (await opened.read_gazette_days([summary.day]))[summary.day]
    assert stored.last_read_at == LATER + timedelta(minutes=4)
    assert stored.summary == summary


async def test_touching_on_a_fresh_install_creates_nothing(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)

    assert await opened.touch_gazette_days([SUNDAY], NOW) is True

    assert not (tmp_path / "store").exists()
    assert probe.calls == 0


# --- deleting by last-read stamp ------------------------------------------------------------------


async def write_law_data(opened: DuckDBStore) -> None:
    """Fill the catalogue and one analysis, to show a deletion leaves them alone."""
    assert await opened.replace_catalogue(catalogue_fixture())
    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED)


def law_rows(path: Path) -> list[list[tuple[Any, ...]]]:
    """Every row of the law tables and of the metadata."""
    return [
        query(path, "SELECT * FROM catalogue ORDER BY law_id"),
        query(path, "SELECT * FROM analyses ORDER BY law_id"),
        query(path, "SELECT * FROM law_references ORDER BY law_id, direction, position"),
        query(path, "SELECT * FROM store_meta ORDER BY key"),
    ]


async def test_preview_and_delete_take_the_days_last_read_before_the_moment(
    tmp_path: Path,
) -> None:
    opened = make(tmp_path)
    await write_law_data(opened)
    old = [date(2025, 3, 3), date(2025, 3, 4), date(2025, 6, 1)]
    for day in old:
        await opened.write_gazette_day(day, synthetic_day(day, 10), fetched_at=FETCHED)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    kept = date(2026, 11, 20)
    await opened.write_gazette_day(kept, synthetic_day(kept, 4), fetched_at=FETCHED)
    await opened.touch_gazette_days([kept], NOW)
    laws_before = law_rows(opened.path)
    expected = GazetteDeletion(days=4, items=30, first_day=old[0], last_day=SUNDAY)

    preview = await opened.preview_gazette_deletion(LATER)
    assert preview == expected
    assert (await opened.status()).gazette_days == 5  # the preview deleted nothing

    deleted = await opened.delete_gazette_days(LATER)

    assert deleted == expected
    assert set(await opened.stored_gazette_days([*old, SUNDAY, kept])) == {kept}
    assert (await opened.read_gazette_days([kept]))[kept].summary == synthetic_day(kept, 4)
    assert query(opened.path, "SELECT DISTINCT day FROM gazette_items") == [(kept,)]
    assert law_rows(opened.path) == laws_before
    status = await opened.status()
    assert (status.gazette_days, status.gazette_items) == (1, 4)
    assert status.laws_with_analysis == 1
    assert status.catalogue_rows == len(catalogue_fixture())


async def test_the_moment_itself_is_not_before_the_moment(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)

    assert await opened.preview_gazette_deletion(FETCHED) == GazetteDeletion(0, 0, None, None)
    assert await opened.delete_gazette_days(FETCHED) == GazetteDeletion(0, 0, None, None)
    assert await opened.delete_gazette_days(FETCHED + timedelta(microseconds=1)) == (
        GazetteDeletion(1, 0, SUNDAY, SUNDAY)
    )


async def test_preview_and_delete_on_a_fresh_install_create_nothing(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)

    assert await opened.preview_gazette_deletion(NOW) == GazetteDeletion(0, 0, None, None)
    assert await opened.delete_gazette_days(NOW) == GazetteDeletion(0, 0, None, None)

    assert not (tmp_path / "store").exists()
    assert probe.calls == 0


async def test_a_deletion_without_gazette_days_leaves_the_law_data(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await write_law_data(opened)
    before = law_rows(opened.path)

    assert await opened.delete_gazette_days(NOW + timedelta(days=3650)) == GazetteDeletion(
        0, 0, None, None
    )

    assert law_rows(opened.path) == before


async def test_a_failed_deletion_deletes_nothing(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    for day in days_from(date(2025, 1, 1), 3):
        await opened.write_gazette_day(day, synthetic_day(day, 5), fetched_at=FETCHED)

    # The items are gone when deleting the days fails: only the transaction brings them back.
    probe.fail_on = ("DELETE FROM main.gazette_days", duckdb.IOException("IO Error: disk"))
    assert await opened.delete_gazette_days(NOW) is None
    probe.healthy()

    status = await opened.status()
    assert (status.gazette_days, status.gazette_items) == (3, 15)
    assert (status.counters.writes_dropped, status.counters.failed) == (1, 1)


# --- status ---------------------------------------------------------------------------------------


async def test_the_status_counts_the_gazette_days_and_items(tmp_path: Path) -> None:
    opened = make(tmp_path)
    summary = two_issues()
    await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)

    status = await opened.status()

    assert status.gazette_days == 2
    assert status.gazette_items == len(summary.items)
    assert status.laws_with_analysis == 0


async def test_gazette_reads_and_status_on_a_fresh_install_create_nothing(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)

    assert await opened.read_gazette_days([SUNDAY]) == {}
    assert await opened.stored_gazette_days([SUNDAY]) == {}
    status = await opened.status()

    assert (status.gazette_days, status.gazette_items) == (0, 0)
    assert (status.gazette_first_day, status.gazette_last_day) == (None, None)
    assert status.gazette_oldest_read_at is None
    assert status.file_bytes is None  # no file yet
    assert status.older_version is False
    assert status.counters == StoreCounters()
    assert not (tmp_path / "store").exists()
    assert probe.calls == 0


async def test_the_status_gives_the_stored_range_the_oldest_read_and_the_file_size(
    tmp_path: Path,
) -> None:
    opened = make(tmp_path)
    first, last = date(2025, 3, 3), date(2026, 11, 20)
    await opened.write_gazette_day(first, synthetic_day(first, 3), fetched_at=FETCHED)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=LATER)
    await opened.write_gazette_day(last, synthetic_day(last, 2), fetched_at=FETCHED)
    await opened.touch_gazette_days([first, last], NOW)

    status = await opened.status()

    assert (status.gazette_days, status.gazette_items) == (3, 5)
    assert (status.gazette_first_day, status.gazette_last_day) == (first, last)
    assert status.gazette_oldest_read_at == LATER  # SUNDAY, never read since it was stored
    assert status.file_bytes is not None and status.file_bytes > 0
    assert status.file_bytes == opened.path.stat().st_size
    assert status.older_version is False


async def test_the_status_without_gazette_days_has_no_range(tmp_path: Path) -> None:
    opened = make(tmp_path)
    await write_law_data(opened)

    status = await opened.status()

    assert (status.gazette_days, status.gazette_first_day, status.gazette_last_day) == (
        0,
        None,
        None,
    )
    assert status.gazette_oldest_read_at is None
    assert status.file_bytes == opened.path.stat().st_size


async def test_a_busy_status_knows_neither_counts_nor_size(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, read_max_wait=0.05)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    probe.fail_connect(duckdb.IOException(LOCK_ERROR))

    status = await opened.status()

    assert status.active is True
    assert (status.gazette_days, status.gazette_first_day, status.file_bytes) == (None, None, None)
    assert status.older_version is False


# --- never raises, bounded waits ------------------------------------------------------------------


@pytest.mark.parametrize("error", duckdb_errors(), ids=lambda e: type(e).__name__)
async def test_a_failing_gazette_statement_never_reaches_the_caller(
    tmp_path: Path, error: BaseException
) -> None:
    probe = Probe()
    opened = make(tmp_path, probe)
    summary = two_issues()
    await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED)

    # In two rounds with a working operation between them: five failures in a row would switch
    # the store off (``MAX_FAILURES_IN_A_ROW``).
    probe.fail_on = ("gazette_", error)
    assert await opened.read_gazette_days([summary.day]) == {}
    assert await opened.stored_gazette_days([summary.day]) == {}
    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED) is False
    probe.healthy()
    assert await opened.read_analysis(LAW, STAMP) is None
    probe.fail_on = ("gazette_", error)
    assert await opened.touch_gazette_days([summary.day], NOW) is False
    assert await opened.preview_gazette_deletion(NOW) is None
    assert await opened.delete_gazette_days(NOW) is None
    probe.healthy()

    counters = (await opened.status()).counters
    assert counters.reads_skipped == 2
    assert counters.writes_dropped == 3
    assert counters.failed == 5  # the preview is not counted, as status is not
    assert probe.open == 0
    # A failure of one operation does not switch the store off.
    assert (await opened.read_gazette_days([summary.day]))[summary.day].summary == summary


async def test_a_locked_file_skips_the_gazette_operations_within_the_bound(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, read_max_wait=0.05, write_max_wait=0.05, lock_cooldown=0.0)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    probe.fail_connect(duckdb.IOException(LOCK_ERROR))

    started = asyncio.get_running_loop().time()
    assert await opened.read_gazette_days([SUNDAY]) == {}
    assert await opened.stored_gazette_days([SUNDAY]) == {}
    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=LATER) is False
    assert await opened.touch_gazette_days([SUNDAY], NOW) is False
    assert await opened.preview_gazette_deletion(NOW) is None
    assert await opened.delete_gazette_days(NOW) is None
    elapsed = asyncio.get_running_loop().time() - started
    probe.healthy()

    assert elapsed < 1.5
    status = await opened.status()
    assert status.active is True
    assert status.counters.timed_out == 5
    assert status.counters.failed == 0
    assert (await opened.read_gazette_days([SUNDAY]))[SUNDAY].fetched_at == FETCHED


async def test_a_full_queue_refuses_the_gazette_operations_at_once(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, max_queue=1)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    probe.block = threading.Event()
    probe.entered.clear()
    first = asyncio.create_task(opened.stored_gazette_days([SUNDAY]))
    await wait_for_event(probe.entered)

    results, elapsed = await timed(
        asyncio.gather(
            opened.read_gazette_days([SUNDAY]),
            opened.stored_gazette_days([SUNDAY]),
            opened.write_gazette_day(SUNDAY, None, fetched_at=LATER),
            opened.touch_gazette_days([SUNDAY], NOW),
            opened.preview_gazette_deletion(NOW),
            opened.delete_gazette_days(NOW),
        )
    )
    probe.healthy()

    assert results == [{}, {}, False, False, None, None]
    assert elapsed < 0.1
    assert SUNDAY in await first
    counters = (await opened.status()).counters
    assert counters.queue_full == 5
    assert (counters.reads_skipped, counters.writes_dropped) == (2, 3)


async def test_a_gazette_write_waiting_in_line_gives_up_at_its_deadline(tmp_path: Path) -> None:
    probe = Probe()
    opened = make(tmp_path, probe, write_max_wait=0.05)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    probe.block = threading.Event()
    probe.entered.clear()
    first = asyncio.create_task(opened.read_gazette_days([SUNDAY]))
    await wait_for_event(probe.entered)

    written = await opened.write_gazette_day(SUNDAY, None, fetched_at=LATER)
    deleted = await opened.delete_gazette_days(NOW)
    probe.healthy()
    await first

    assert (written, deleted) == (False, None)
    assert (await opened.read_gazette_days([SUNDAY]))[SUNDAY].fetched_at == FETCHED
    assert (await opened.status()).counters.timed_out == 2


@pytest.mark.parametrize("operation", ["write", "touch", "preview", "delete"])
async def test_a_moment_that_cannot_be_converted_never_reaches_the_caller(
    tmp_path: Path, operation: str
) -> None:
    opened = make(tmp_path)
    await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    # Moving this to UTC overflows past datetime.max.
    edge = datetime.max.replace(tzinfo=timezone(-timedelta(hours=1)))

    if operation == "write":
        assert await opened.write_gazette_day(SUNDAY, None, fetched_at=edge) is False
    elif operation == "touch":
        assert await opened.touch_gazette_days([SUNDAY], edge) is False
    elif operation == "preview":
        assert await opened.preview_gazette_deletion(edge) is None
    else:
        assert await opened.delete_gazette_days(edge) is None

    counters = (await opened.status()).counters
    assert counters.failed == (0 if operation == "preview" else 1)
    assert (await opened.read_gazette_days([SUNDAY]))[SUNDAY].last_read_at == FETCHED


# --- the upgrade from version 1 -------------------------------------------------------------------


def test_this_version_is_two() -> None:
    # The upgrade tests below are written for the step from 1 to 2.
    assert SCHEMA_VERSION == 2


async def test_a_gazette_write_upgrades_a_version_1_file_and_keeps_its_data(
    tmp_path: Path,
) -> None:
    path = write_v1_file(tmp_path)
    before = law_data(path)
    opened = make(tmp_path)

    summary = two_issues()
    assert await opened.write_gazette_day(summary.day, summary, fetched_at=FETCHED) is True

    assert schema_version(path) == "2"
    assert gazette_tables(path) == {"gazette_days", "gazette_items"}
    assert law_data(path) == before
    stored = await opened.read_analysis(LAW, STAMP)
    assert stored is not None and stored.analysis == V1_ANALYSIS
    assert (await opened.read_gazette_days([summary.day]))[summary.day].summary == summary
    status = await opened.status()
    assert (status.catalogue_rows, status.laws_with_analysis) == (2, 1)
    assert status.active is True


async def test_a_law_write_upgrades_a_version_1_file_too(tmp_path: Path) -> None:
    path = write_v1_file(tmp_path)
    before = law_data(path)
    opened = make(tmp_path)

    assert await opened.write_analysis("BOE-A-2020-1", STAMP, small_analysis(), fetched_at=NOW)

    assert schema_version(path) == "2"
    after = law_data(path)
    assert after[0] == before[0]
    # The old rows are all still there, beside the new law's.
    assert [row for row in after[1] if row[0] != "BOE-A-2020-1"] == before[1]
    assert [row for row in after[2] if row[0] != "BOE-A-2020-1"] == before[2]
    assert len(after[2]) == len(before[2]) + 3
    assert after[3:] == before[3:]
    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)


async def test_a_reader_never_upgrades_a_version_1_file(tmp_path: Path) -> None:
    path = write_v1_file(tmp_path)
    digest = file_digest(path)
    probe = Probe()
    opened = make(tmp_path, probe)

    # Under the rule for older files a reader finds nothing until a write upgrades the file.
    assert await opened.read_analysis(LAW, STAMP) is None
    assert await opened.read_gazette_days([SUNDAY]) == {}
    assert await opened.stored_gazette_days([SUNDAY]) == {}
    assert await opened.preview_gazette_deletion(NOW) == GazetteDeletion(0, 0, None, None)
    status = await opened.status()

    assert file_digest(path) == digest
    assert all(mode is True for mode in probe.modes)
    assert status.active is True
    assert status.counters == StoreCounters()
    assert (status.laws_with_analysis, status.gazette_days) == (0, 0)
    # The zeros say "nothing readable now"; the flag says why, so a report can avoid them.
    assert status.older_version is True
    assert status.file_bytes == path.stat().st_size


async def test_the_older_version_flag_clears_once_a_write_upgrades_the_file(
    tmp_path: Path,
) -> None:
    write_v1_file(tmp_path)
    opened = make(tmp_path)
    assert (await opened.status()).older_version is True

    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)

    status = await opened.status()
    assert status.older_version is False
    assert (status.laws_with_analysis, status.catalogue_rows, status.gazette_days) == (1, 2, 1)


async def test_a_touch_or_a_deletion_does_not_upgrade_a_version_1_file(tmp_path: Path) -> None:
    path = write_v1_file(tmp_path)
    digest = file_digest(path)
    opened = make(tmp_path)

    assert await opened.touch_gazette_days([SUNDAY], NOW) is True
    assert await opened.delete_gazette_days(NOW) == GazetteDeletion(0, 0, None, None)

    assert file_digest(path) == digest
    assert (await opened.status()).older_version is True


async def test_two_store_objects_upgrade_once(tmp_path: Path) -> None:
    path = write_v1_file(tmp_path)
    before = law_data(path)
    first, second = make(tmp_path), make(tmp_path)

    assert await first.write_gazette_day(SUNDAY, None, fetched_at=FETCHED)
    assert await second.write_gazette_day(date(2026, 11, 16), None, fetched_at=FETCHED)

    assert schema_version(path) == "2"
    assert law_data(path) == before
    assert set(await first.stored_gazette_days([SUNDAY, date(2026, 11, 16)])) == {
        SUNDAY,
        date(2026, 11, 16),
    }


@pytest.mark.parametrize(
    "statement", ["CREATE TABLE main.gazette_items", "UPDATE main.store_meta SET value"]
)
async def test_a_failed_upgrade_leaves_the_version_1_file(tmp_path: Path, statement: str) -> None:
    path = write_v1_file(tmp_path)
    before = law_data(path)
    probe = Probe()
    opened = make(tmp_path, probe)

    probe.fail_on = (statement, duckdb.IOException("IO Error: disk full"))
    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED) is False
    probe.healthy()

    assert schema_version(path) == "1"
    assert gazette_tables(path) == set()
    assert law_data(path) == before
    assert opened.active is True
    # The next write upgrades it.
    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED) is True
    assert schema_version(path) == "2"
    assert law_data(path) == before


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE main.gazette_days (day DATE)",
        "CREATE VIEW main.gazette_items AS SELECT 1 AS x",
        "ALTER TABLE main.analyses ADD COLUMN extra VARCHAR",
        "DROP TABLE main.law_references",
    ],
    ids=["own-gazette-days", "own-gazette-items-view", "changed-analyses", "missing-references"],
)
async def test_a_version_1_file_not_as_version_1_left_it_is_left_untouched(
    tmp_path: Path, statement: str
) -> None:
    path = write_v1_file(tmp_path, statement)
    digest = file_digest(path)
    opened = make(tmp_path)

    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED) is False
    assert await opened.write_analysis(LAW, STAMP, small_analysis(), fetched_at=FETCHED) is False

    assert file_digest(path) == digest
    status = await opened.status()
    assert status.active is False
    assert status.reason is not None and str(path) in status.reason


async def test_a_newer_version_is_still_left_untouched(tmp_path: Path) -> None:
    path = tmp_path / "store" / STORE_FILE_NAME
    write_database(
        path,
        [
            *V1_SCHEMA[:-1],
            "INSERT INTO main.store_meta VALUES ('schema_version', '3')",
        ],
    )
    digest = file_digest(path)
    opened = make(tmp_path)

    assert await opened.write_gazette_day(SUNDAY, None, fetched_at=FETCHED) is False
    assert await opened.delete_gazette_days(NOW) is None

    assert file_digest(path) == digest
    status = await opened.status()
    assert status.active is False
    assert status.reason is not None and "newer" in status.reason


async def test_a_version_1_file_upgraded_meanwhile_is_used_at_once(tmp_path: Path) -> None:
    # A process that checked a version 2 file sees it again; one that checked version 1 earlier
    # (before another process upgraded it) must accept version 2 without a restart.
    path = write_v1_file(tmp_path)
    reader = make(tmp_path)
    assert await reader.read_analysis(LAW, STAMP) is None  # version 1: nothing for a reader
    await make(tmp_path).write_gazette_day(SUNDAY, None, fetched_at=FETCHED)

    stored = await reader.read_analysis(LAW, STAMP)

    assert schema_version(path) == "2"
    assert stored is not None and stored.analysis == V1_ANALYSIS
    assert SUNDAY in await reader.read_gazette_days([SUNDAY])
