"""Tests of ``storechoice``: the remembered on/off file and the switch behind ``store_settings``.

The file must never make anything fail: missing, unreadable, corrupt or newer files read as "no
remembered choice", and a write that cannot happen answers ``False``. It is replaced atomically and
is private (directory 0o700, file 0o600). The switch tests use the store's do-nothing backend and
recording fakes, so nothing here needs ``duckdb``; the few that do skip without it. Every path is
under ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from boe_insights_mcp import storechoice
from boe_insights_mcp.catalogue import Catalogue
from boe_insights_mcp.settings import Settings
from boe_insights_mcp.store import NullStore, duckdb_installed
from boe_insights_mcp.storechoice import (
    CHOICE_FILE_NAME,
    CHOICE_FORMAT,
    StoreSwitch,
    read_remembered,
    remember,
    store_settings,
)
from boe_insights_mcp.storework import StoreHolder
from tests.laws import make_law
from tests.test_storework import (
    STAMP,
    NumberingClient,
    RecordingStore,
    analysis_named,
    lookup_over,
)

NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
INSTALL = 'pip install "boe-insights-mcp[duckdb]"'

needs_posix_modes = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX permission bits are not enforced on Windows"
)
not_as_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can write to any directory"
)


@pytest.fixture
def no_duckdb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``import duckdb`` fail in this process, as on an install without the extra."""
    monkeypatch.setitem(sys.modules, "duckdb", None)


@pytest.fixture
def read_only_directory(tmp_path: Path) -> Iterator[Path]:
    """An existing directory nobody may write to (restored afterwards so it can be removed)."""
    directory = tmp_path / "locked"
    directory.mkdir()
    directory.chmod(0o500)
    yield directory
    directory.chmod(0o700)


def write_raw(directory: Path, content: bytes) -> Path:
    """Put ``content`` in the choice file of ``directory`` as it is."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / CHOICE_FILE_NAME
    path.write_bytes(content)
    return path


def catalogue_of(*ids: str) -> Catalogue:
    """A snapshot holding laws ``ids``."""
    laws = tuple(make_law(law_id, published=date(2020, 1, 1)) for law_id in ids)
    return Catalogue(laws=laws, fetched_at=NOW, newest_update=None)


# --- the file: reading and writing ----------------------------------------------------------------


def test_no_file_and_no_directory_mean_no_remembered_choice(tmp_path: Path) -> None:
    directory = tmp_path / "nowhere"

    assert read_remembered(directory) is None
    assert not directory.exists()  # reading created nothing


@pytest.mark.parametrize("choice", [True, False])
def test_a_choice_round_trips(tmp_path: Path, choice: bool) -> None:
    assert remember(tmp_path / "store", choice) is True

    assert read_remembered(tmp_path / "store") is choice


def test_the_file_is_small_versioned_json_a_person_can_read(tmp_path: Path) -> None:
    remember(tmp_path, False)

    text = (tmp_path / CHOICE_FILE_NAME).read_text(encoding="utf-8")

    assert json.loads(text) == {"format": CHOICE_FORMAT, "store": "off"}
    assert CHOICE_FILE_NAME == "store-choice.json"
    assert CHOICE_FORMAT == 1
    assert len(text) < 100


def test_a_later_choice_replaces_the_earlier_one(tmp_path: Path) -> None:
    remember(tmp_path, False)
    remember(tmp_path, True)

    assert read_remembered(tmp_path) is True
    # Only the choice file is left: no temporary file stays behind.
    assert [p.name for p in tmp_path.iterdir()] == [CHOICE_FILE_NAME]


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"on",
        b"{not json",
        b"\xff\xfe\x00garbage",
        b"[1, 2]",
        b'"on"',
        b"{}",
        b'{"format": 1}',
        b'{"format": 1, "store": "maybe"}',
        b'{"format": 1, "store": true}',
        b'{"format": "1", "store": "on"}',
        b'{"format": true, "store": "on"}',
        b'{"format": 0, "store": "on"}',
        b'{"store": "on"}',
    ],
    ids=lambda content: content.decode("utf-8", "replace")[:30] or "empty",
)
def test_a_corrupt_file_reads_as_no_choice(tmp_path: Path, content: bytes) -> None:
    write_raw(tmp_path, content)

    assert read_remembered(tmp_path) is None


def test_a_file_from_a_future_format_reads_as_no_choice(tmp_path: Path) -> None:
    write_raw(tmp_path, json.dumps({"format": CHOICE_FORMAT + 1, "store": "off"}).encode())

    assert read_remembered(tmp_path) is None


def test_an_oversized_file_reads_as_no_choice(tmp_path: Path) -> None:
    padding = " " * (storechoice.MAX_CHOICE_BYTES + 10)
    write_raw(tmp_path, f'{{"format": 1, "store": "off"{padding}}}'.encode())

    assert read_remembered(tmp_path) is None


def test_a_directory_in_place_of_the_file_reads_as_no_choice(tmp_path: Path) -> None:
    (tmp_path / CHOICE_FILE_NAME).mkdir()

    assert read_remembered(tmp_path) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_in_place_of_the_file_is_not_waited_on(tmp_path: Path) -> None:
    # Opening a FIFO for reading blocks until a writer comes; startup must not hang on it.
    os.mkfifo(tmp_path / CHOICE_FILE_NAME)
    result: list[bool | None] = []
    reader = threading.Thread(target=lambda: result.append(read_remembered(tmp_path)), daemon=True)

    reader.start()
    reader.join(timeout=5)

    assert not reader.is_alive()
    assert result == [None]


@needs_posix_modes
@not_as_root
def test_an_unreadable_file_reads_as_no_choice(tmp_path: Path) -> None:
    path = write_raw(tmp_path, b'{"format": 1, "store": "off"}')
    path.chmod(0o000)
    try:
        assert read_remembered(tmp_path) is None
    finally:
        path.chmod(0o600)


@needs_posix_modes
@not_as_root
def test_an_unwritable_directory_is_reported_not_raised(read_only_directory: Path) -> None:
    assert remember(read_only_directory, False) is False
    assert list(read_only_directory.iterdir()) == []


@needs_posix_modes
@not_as_root
def test_a_directory_that_cannot_be_created_is_reported_not_raised(
    read_only_directory: Path,
) -> None:
    assert remember(read_only_directory / "store", True) is False
    assert not (read_only_directory / "store").exists()


@needs_posix_modes
def test_created_directories_are_private_and_the_file_is_private(tmp_path: Path) -> None:
    old_umask = os.umask(0)  # the most permissive umask: the modes must not depend on it
    try:
        remember(tmp_path / "a" / "b", True)
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE((tmp_path / "a").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "a" / "b").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "a" / "b" / CHOICE_FILE_NAME).stat().st_mode) == 0o600


@needs_posix_modes
def test_an_existing_directory_keeps_its_mode(tmp_path: Path) -> None:
    directory = tmp_path / "shared"
    directory.mkdir()
    directory.chmod(0o755)

    remember(directory, True)

    assert stat.S_IMODE(directory.stat().st_mode) == 0o755
    assert stat.S_IMODE((directory / CHOICE_FILE_NAME).stat().st_mode) == 0o600


def test_the_file_is_written_beside_and_then_renamed_over_the_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remember(tmp_path, True)
    seen: list[tuple[Path, Path, bool | None, bool | None]] = []
    real_replace = os.replace

    def spying_replace(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        # At the moment of the rename, the old file is still whole and the new one is complete.
        seen.append(
            (Path(source), Path(target), read_remembered(tmp_path), _choice_in(Path(source)))
        )
        real_replace(source, target)

    monkeypatch.setattr(storechoice.os, "replace", spying_replace)

    remember(tmp_path, False)

    [(source, target, before, staged)] = seen
    assert source.parent == tmp_path  # same directory, so the rename is atomic
    assert target == tmp_path / CHOICE_FILE_NAME
    assert (before, staged) == (True, False)
    assert read_remembered(tmp_path) is False


def _choice_in(path: Path) -> bool | None:
    """The choice a staged file holds, read as the real reader would."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return {"on": True, "off": False}.get(data["store"])


def test_a_failed_rename_leaves_the_old_file_and_no_temporary_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remember(tmp_path, True)

    def failing_replace(source: object, target: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(storechoice.os, "replace", failing_replace)

    assert remember(tmp_path, False) is False
    assert read_remembered(tmp_path) is True
    assert [p.name for p in tmp_path.iterdir()] == [CHOICE_FILE_NAME]


def test_a_reader_never_sees_half_a_file_while_another_thread_writes(tmp_path: Path) -> None:
    remember(tmp_path, True)
    stop = threading.Event()

    def writer() -> None:
        flip = False
        while not stop.is_set():
            remember(tmp_path, flip)
            flip = not flip

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        readings = [read_remembered(tmp_path) for _ in range(2000)]
    finally:
        stop.set()
        thread.join(timeout=5)

    assert None not in readings  # always one whole choice, never a torn or missing file
    assert {True, False} >= set(readings)


# --- the switch: reporting ------------------------------------------------------------------------


def switch_for(settings: Settings, holder: StoreHolder, remembered: bool | None) -> StoreSwitch:
    """A switch over ``holder`` as the lifespan builds it."""
    return StoreSwitch(settings, holder, remembered=remembered)


async def test_a_report_changes_nothing_and_creates_nothing(tmp_path: Path) -> None:
    settings = Settings(store_dir=tmp_path / "store")
    holder = StoreHolder(NullStore(path=settings.store_dir / "store.duckdb", reason="off"))
    before = holder.current

    result = await store_settings(switch_for(settings, holder, None), None, now=NOW)

    assert holder.current is before
    assert result.changed is False
    assert not (tmp_path / "store").exists()
    assert result.provenance.generated_at == NOW
    assert result.provenance.attribution.startswith("Basado en datos")
    await holder.aclose()


async def test_a_report_says_where_the_file_is_and_what_was_decided(tmp_path: Path) -> None:
    settings = Settings(store_dir=tmp_path, store="off")
    remember(tmp_path, True)
    holder = StoreHolder(NullStore(path=tmp_path / "store.duckdb", reason="switched off by X"))

    result = await store_settings(switch_for(settings, holder, True), None, now=NOW)

    assert result.active is False
    assert result.reason == "switched off by X"
    assert result.environment == "off"
    assert result.remembered == "on"
    assert result.path == str(tmp_path / "store.duckdb")
    assert result.duckdb_installed is duckdb_installed()
    # Counts are not read while the store is off.
    assert result.laws_with_amendment_data is None
    assert result.catalogue_rows is None
    await holder.aclose()


@pytest.mark.usefixtures("no_duckdb")
async def test_without_duckdb_a_report_says_how_to_install_it(tmp_path: Path) -> None:
    settings = Settings(store_dir=tmp_path)
    holder = StoreHolder(NullStore(path=tmp_path, reason="the duckdb extra is not installed"))

    result = await store_settings(switch_for(settings, holder, None), None, now=NOW)

    assert result.duckdb_installed is False
    assert result.note is not None and INSTALL in result.note
    await holder.aclose()


# --- the switch: switching ------------------------------------------------------------------------


async def test_off_swaps_in_the_null_store_remembers_and_deletes_nothing(tmp_path: Path) -> None:
    settings = Settings(store_dir=tmp_path)
    (tmp_path / "store.duckdb").write_bytes(b"stand-in for a store file")
    holder = StoreHolder(RecordingStore())

    result = await store_settings(switch_for(settings, holder, None), "off", now=NOW)

    assert isinstance(holder.current, NullStore)
    assert result.active is False
    assert result.changed is True
    assert result.remembered == "off"
    assert read_remembered(tmp_path) is False
    assert (tmp_path / "store.duckdb").read_bytes() == b"stand-in for a store file"
    assert result.note is not None
    assert "nothing was deleted" in result.note
    assert "other server processes" in result.note.lower()
    await holder.aclose()


async def test_asking_twice_is_harmless(tmp_path: Path) -> None:
    settings = Settings(store_dir=tmp_path)
    holder = StoreHolder(RecordingStore())
    switch = switch_for(settings, holder, None)

    await store_settings(switch, "off", now=NOW)
    current = holder.current
    again = await store_settings(switch, "off", now=NOW)

    assert holder.current is current
    assert again.changed is False
    assert again.active is False
    assert read_remembered(tmp_path) is False
    await holder.aclose()


async def test_on_keeps_a_store_that_is_already_on(tmp_path: Path) -> None:
    settings = Settings(store_dir=tmp_path)
    store = RecordingStore()
    holder = StoreHolder(store)

    result = await store_settings(switch_for(settings, holder, None), "on", now=NOW)

    assert holder.current is store
    assert result.changed is False
    assert result.active is True
    assert read_remembered(tmp_path) is True  # the wish is remembered all the same
    await holder.aclose()


@pytest.mark.parametrize("explicit", ["on", "off"])
async def test_an_explicit_setting_wins_and_nothing_changes(tmp_path: Path, explicit: str) -> None:
    settings = Settings(store_dir=tmp_path, store=explicit)  # type: ignore[arg-type]
    store = RecordingStore() if explicit == "on" else NullStore(path=tmp_path, reason="env")
    holder = StoreHolder(store)
    wanted = "off" if explicit == "on" else "on"

    result = await store_settings(switch_for(settings, holder, None), wanted, now=NOW)

    assert holder.current is store
    assert result.changed is False
    assert result.environment == explicit
    assert result.note is not None and f"BOE_INSIGHTS_STORE={explicit}" in result.note
    assert not (tmp_path / CHOICE_FILE_NAME).exists()
    await holder.aclose()


@pytest.mark.usefixtures("no_duckdb")
async def test_on_without_duckdb_breaks_nothing_and_is_remembered(tmp_path: Path) -> None:
    settings = Settings(store_dir=tmp_path)
    remember(tmp_path, False)
    holder = StoreHolder(NullStore(path=tmp_path, reason="switched off by the remembered choice"))

    result = await store_settings(switch_for(settings, holder, False), "on", now=NOW)

    assert isinstance(holder.current, NullStore)
    assert result.active is False
    assert result.changed is False
    assert result.note is not None and INSTALL in result.note
    # Remembered, so that installing the extra later brings the store up on as asked.
    assert read_remembered(tmp_path) is True
    assert result.remembered == "on"
    await holder.aclose()


@needs_posix_modes
@not_as_root
async def test_an_unwritable_directory_still_switches_this_server(
    read_only_directory: Path,
) -> None:
    settings = Settings(store_dir=read_only_directory)
    holder = StoreHolder(RecordingStore())

    result = await store_settings(switch_for(settings, holder, None), "off", now=NOW)

    assert isinstance(holder.current, NullStore)
    assert result.changed is True
    assert result.remembered is None
    assert result.note is not None and "could not be remembered" in result.note
    await holder.aclose()


async def test_writes_queued_before_switching_off_are_dropped_and_a_running_one_finishes(
    tmp_path: Path,
) -> None:
    store = RecordingStore()
    store.gate = asyncio.Event()
    holder = StoreHolder(store)
    holder.replace_catalogue_later(catalogue_of("A"))
    holder.replace_catalogue_later(catalogue_of("B"))
    await asyncio.sleep(0)  # "A" is running (held by the gate), "B" waits in the queue

    await store_settings(switch_for(Settings(store_dir=tmp_path), holder, None), "off", now=NOW)
    store.gate.set()
    await holder.flush()

    assert store.catalogues == [("A",)]  # finished whole; "B" went to the null store
    holder.replace_catalogue_later(catalogue_of("C"))
    assert holder.pending == 0  # nothing more is queued while the store is off
    await holder.aclose()


async def test_a_call_in_progress_keeps_reading_its_store_and_its_writes_are_dropped(
    tmp_path: Path,
) -> None:
    # The chosen semantics: a call that began with the store on finishes with the store it began
    # with for reads (bounded, never failing), while what it fetches after the switch is no
    # longer written; only later calls see the store off.
    client = NumberingClient({"A": analysis_named("a"), "B": analysis_named("b")})
    lookup, holder, store = await lookup_over(client, {"A": STAMP, "B": STAMP})
    store.kept["A"] = (analysis_named("a"), STAMP)
    switch = switch_for(Settings(store_dir=tmp_path), holder, None)

    await store_settings(switch, "off", now=NOW)
    await lookup.look_up(["A", "B"])
    fetched = await lookup.fetch("B")
    await holder.flush()

    assert lookup.stored("A") == analysis_named("a")  # read from the store it started with
    assert store.reads == [[("A", STAMP), ("B", STAMP)]]
    assert fetched == analysis_named("b")
    assert store.analyses == []  # the write went to the null store
    assert holder.pending == 0
    await holder.aclose()


async def test_concurrent_switches_run_one_after_the_other(tmp_path: Path) -> None:
    settings = Settings(store_dir=tmp_path)
    holder = StoreHolder(RecordingStore())
    switch = switch_for(settings, holder, None)

    results = await asyncio.gather(
        *(store_settings(switch, choice, now=NOW) for choice in ("off", "on", "off", "off"))
    )

    # Each call saw the state the previous one left, so the last word is the one that stays.
    assert isinstance(holder.current, NullStore)
    assert read_remembered(tmp_path) is False
    assert [r.active for r in results][-1] is False
    await holder.aclose()


# --- the switch: switching on with duckdb ---------------------------------------------------------


async def test_on_after_off_builds_a_new_store_in_the_settings_directory(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp.store import DuckDBStore

    settings = Settings(store_dir=tmp_path / "store")
    holder = StoreHolder(NullStore(path=tmp_path, reason="switched off by the remembered choice"))

    result = await store_settings(switch_for(settings, holder, False), "on", now=NOW)

    assert isinstance(holder.current, DuckDBStore)
    assert holder.current.path == tmp_path / "store" / "store.duckdb"
    assert result.active is True
    assert result.changed is True
    assert result.reason == "switched on with store_settings"
    assert result.laws_with_amendment_data == 0
    assert result.skipped is not None and result.skipped.failed == 0
    await holder.aclose()


async def test_on_retries_a_store_that_switched_itself_off(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp import store as store_module
    from boe_insights_mcp.store import DuckDBStore

    store_module._LANE.reset()  # pyright: ignore[reportPrivateUsage]
    (tmp_path / "store.duckdb").write_bytes(b"this is not a database")
    broken = DuckDBStore(tmp_path)
    holder = StoreHolder(broken)
    switch = switch_for(Settings(store_dir=tmp_path), holder, None)

    report = await store_settings(switch, None, now=NOW)
    assert report.active is False
    assert "switched itself off" in report.reason
    assert "not a DuckDB database" in report.reason

    (tmp_path / "store.duckdb").unlink()
    retried = await store_settings(switch, "on", now=NOW)

    assert holder.current is not broken
    assert retried.active is True
    assert retried.changed is True
    await holder.aclose()
