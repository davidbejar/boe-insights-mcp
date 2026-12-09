"""Tests of the store's on/off rule, the do-nothing backend and the factory.

None of these needs ``duckdb``: the suite must also pass without the extra, and this file must
pass there. Tests that do need it import it inside the test with ``pytest.importorskip``.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from boe_insights_mcp import store
from boe_insights_mcp.models import DailySummary, GazetteIssue, LawAnalysis
from boe_insights_mcp.settings import Settings, StoreChoice
from boe_insights_mcp.store import (
    STORE_FILE_NAME,
    DuckDBStore,
    NullStore,
    Store,
    StoreCounters,
    create_store,
    duckdb_installed,
    resolve_store,
    stamp_text,
)

STAMP = datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC)
FETCHED = datetime(2026, 11, 30, 11, 0, 0, tzinfo=UTC)
DAY = date(2020, 3, 14)
SUMMARY = DailySummary(
    day=DAY, issues=(GazetteIssue(number="67", identifier="BOE-S-2020-67"),), items=()
)


async def assert_no_gazette_data(off: Store) -> None:
    """Every gazette operation of ``off`` finds and does nothing, without raising."""
    assert await off.read_gazette_days([DAY]) == {}
    assert await off.stored_gazette_days([DAY]) == {}
    assert await off.write_gazette_day(DAY, SUMMARY, fetched_at=FETCHED) is False
    assert await off.write_gazette_day(DAY, None, fetched_at=FETCHED) is False
    assert await off.touch_gazette_days([DAY], FETCHED) is False
    assert await off.preview_gazette_deletion(FETCHED) is None
    assert await off.delete_gazette_days(FETCHED) is None


@pytest.fixture
def no_duckdb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``import duckdb`` fail in this process, as on an install without the extra."""
    # A ``None`` entry in ``sys.modules`` makes the import statement raise ImportError.
    monkeypatch.setitem(sys.modules, "duckdb", None)


@pytest.fixture(autouse=True)
def fresh_warning_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the once-per-process warning so each test sees its own first call."""
    monkeypatch.setattr(store, "_warned_missing_duckdb", False)


# --- the resolution rule --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("choice", "remembered", "installed", "active", "warns"),
    [
        ("on", None, True, True, False),
        ("on", False, True, True, False),  # an explicit choice beats a remembered one
        ("off", True, True, False, False),
        ("off", None, True, False, False),
        (None, True, True, True, False),
        (None, False, True, False, False),  # a remembered "off" beats the installed extra
        (None, None, True, True, False),  # nothing said: on because duckdb is importable
        (None, None, False, False, False),
        (None, True, False, False, False),  # remembered on, but the extra is gone
        ("on", None, False, False, True),  # asked for, cannot be had: off with a warning
        ("off", None, False, False, False),
    ],
)
def test_the_resolution_rule(
    choice: StoreChoice | None, remembered: bool | None, installed: bool, active: bool, warns: bool
) -> None:
    resolution = resolve_store(choice, remembered, installed=installed)

    assert resolution.active is active
    assert resolution.reason
    assert (resolution.warning is not None) is warns


def test_duckdb_installed_is_false_when_the_import_fails(no_duckdb: None) -> None:
    assert duckdb_installed() is False


def test_duckdb_installed_survives_an_import_that_raises_something_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(name: str) -> object:
        """An import that fails the way a broken wheel does."""
        raise OSError("a broken wheel: cannot load the shared library")

    monkeypatch.setattr(store.importlib, "import_module", broken)

    assert duckdb_installed() is False


# --- the do-nothing backend -----------------------------------------------------------------------


async def test_the_null_store_stores_nothing_and_says_it_is_off(tmp_path: Path) -> None:
    null = NullStore(path=tmp_path / STORE_FILE_NAME, reason="switched off by BOE_INSIGHTS_STORE")

    assert isinstance(null, Store)
    assert null.active is False
    assert (
        await null.write_analysis("BOE-A-2015-10566", STAMP, LawAnalysis(), fetched_at=FETCHED)
        is False
    )
    assert await null.read_analysis("BOE-A-2015-10566", STAMP) is None
    assert await null.read_analyses([("BOE-A-2015-10566", STAMP)]) == {}
    assert await null.replace_catalogue([]) is False
    await assert_no_gazette_data(null)
    status = await null.status()
    assert status.active is False
    assert status.path == tmp_path / STORE_FILE_NAME
    assert status.reason == "switched off by BOE_INSIGHTS_STORE"
    assert status.laws_with_analysis is None
    assert status.catalogue_rows is None
    assert status.gazette_days is None
    assert status.gazette_items is None
    assert status.counters == StoreCounters()
    assert not tmp_path.joinpath(STORE_FILE_NAME).exists()


# --- the factory ----------------------------------------------------------------------------------


async def test_the_factory_gives_the_null_store_when_switched_off(tmp_path: Path) -> None:
    built = create_store(Settings(store="off", store_dir=tmp_path / "store"))

    assert isinstance(built, NullStore)
    status = await built.status()
    assert status.path == tmp_path / "store" / STORE_FILE_NAME
    assert status.reason
    assert not (tmp_path / "store").exists()


async def test_a_remembered_off_gives_the_null_store(tmp_path: Path) -> None:
    built = create_store(Settings(store_dir=tmp_path), remembered=False)

    assert isinstance(built, NullStore)


async def test_on_without_duckdb_is_off_and_warns_once(
    tmp_path: Path, no_duckdb: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="boe_insights_mcp.store")
    settings = Settings(store="on", store_dir=tmp_path)

    first = create_store(settings)
    second = create_store(settings)

    assert isinstance(first, NullStore)
    assert isinstance(second, NullStore)
    assert not first.active
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "duckdb" in warnings[0].getMessage()


async def test_nothing_said_and_no_duckdb_is_off_quietly(
    tmp_path: Path, no_duckdb: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="boe_insights_mcp.store")

    built = create_store(Settings(store_dir=tmp_path))

    assert isinstance(built, NullStore)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_the_factory_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*args: object, **kwargs: object) -> None:
        """A constructor that fails unexpectedly."""
        raise RuntimeError("unexpected")

    monkeypatch.setattr(store, "duckdb_installed", lambda: True)
    monkeypatch.setattr(store, "DuckDBStore", explode)

    built = create_store(Settings(store="on", store_dir=tmp_path))

    assert isinstance(built, NullStore)


def test_the_factory_gives_the_duckdb_store_when_the_extra_is_installed(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")

    built = create_store(Settings(store_dir=tmp_path / "store"))

    assert isinstance(built, DuckDBStore)
    assert built.active
    assert built.path == tmp_path / "store" / STORE_FILE_NAME
    # Nothing is created until the first operation.
    assert not (tmp_path / "store").exists()


async def test_a_duckdb_store_built_without_duckdb_is_off_and_never_raises(
    tmp_path: Path, no_duckdb: None
) -> None:
    built = DuckDBStore(tmp_path / "store")

    assert built.active is False
    assert await built.read_analysis("BOE-A-2015-10566", STAMP) is None
    assert await built.read_analyses([("BOE-A-2015-10566", STAMP)]) == {}
    assert (
        await built.write_analysis("BOE-A-2015-10566", STAMP, LawAnalysis(), fetched_at=FETCHED)
        is False
    )
    assert await built.replace_catalogue([]) is False
    await assert_no_gazette_data(built)
    status = await built.status()
    assert status.active is False
    assert status.reason is not None
    assert "duckdb" in status.reason
    assert status.gazette_days is None
    assert not (tmp_path / "store").exists()


# --- importing without the extra ------------------------------------------------------------------


def test_importing_the_module_does_not_import_duckdb() -> None:
    code = "import sys\nimport boe_insights_mcp.store\nprint('duckdb' in sys.modules)\n"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )

    assert result.stdout.strip() == "False"


def test_the_module_imports_and_resolves_when_duckdb_cannot_be_imported() -> None:
    code = (
        "import sys\n"
        "sys.modules['duckdb'] = None\n"
        "from boe_insights_mcp.settings import Settings\n"
        "from boe_insights_mcp.store import NullStore, create_store, duckdb_installed\n"
        "assert duckdb_installed() is False\n"
        "assert isinstance(create_store(Settings(store='on')), NullStore)\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )

    assert result.stdout.strip() == "ok"


# --- the stamp format -----------------------------------------------------------------------------


def test_the_stamp_text_is_the_boe_format() -> None:
    assert stamp_text(STAMP) == "20261130T104119Z"
    # A naive datetime is taken as UTC (the BOE stamps are UTC), never as local time.
    assert stamp_text(STAMP.replace(tzinfo=None)) == "20261130T104119Z"
