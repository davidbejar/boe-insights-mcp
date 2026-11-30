"""Hostile files at the preference path: links, pipes, other owners, stale temporaries, log noise.

The preference file lives beside the store's DuckDB file, whose lock is a POSIX lock: closing ANY
descriptor of that file in this process drops it (api-notes, "Lock lost by an unrelated open").
So ``read_remembered`` must never open the store file through a symbolic or hard link, never wait
on a named pipe, and never trust a file that this user does not own. ``remember`` must not write
through a link and cleans up the temporaries a killed writer left. Tests that hold a real DuckDB
lock need ``duckdb`` and skip without it; the rest run everywhere POSIX links exist.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from boe_insights_mcp import storechoice
from boe_insights_mcp.storechoice import CHOICE_FILE_NAME, read_remembered, remember

VALID = b'{"format": 1, "store": "off"}\n'

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and pipes")


@pytest.fixture(autouse=True)
def fresh_warnings() -> None:
    """Forget which problems were already logged, so each test sees its own first warning."""
    storechoice.forget_warnings()


def in_thread(directory: Path) -> list[bool | None]:
    """Run ``read_remembered`` in a thread; what it returned within 5 s (empty if it hung)."""
    result: list[bool | None] = []
    reader = threading.Thread(target=lambda: result.append(read_remembered(directory)), daemon=True)
    reader.start()
    reader.join(timeout=5)
    return result


# --- links ----------------------------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("target", ["store.duckdb", "store.duckdb.wal"])
def test_a_symlink_to_a_store_file_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    (tmp_path / target).write_bytes(VALID)  # even a valid choice must not be read through it
    (tmp_path / CHOICE_FILE_NAME).symlink_to(target)
    opened: list[object] = []
    real_open = os.open

    def recording(path: str, flags: int, mode: int = 0o777) -> int:
        descriptor = real_open(path, flags, mode)  # raises before recording if refused
        opened.append(path)
        return descriptor

    monkeypatch.setattr(storechoice.os, "open", recording)

    assert read_remembered(tmp_path) is None
    assert opened == []  # no descriptor of anything was ever created


@posix_only
def test_a_symlink_to_a_valid_choice_elsewhere_is_not_honoured(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes(VALID)
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    (store_dir / CHOICE_FILE_NAME).symlink_to(elsewhere)

    assert read_remembered(store_dir) is None


@posix_only
def test_a_hard_link_to_the_store_file_is_never_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "store.duckdb").write_bytes(VALID)
    os.link(tmp_path / "store.duckdb", tmp_path / CHOICE_FILE_NAME)
    opened: list[object] = []
    real_open = os.open

    def recording(path: str, flags: int, mode: int = 0o777) -> int:
        opened.append(path)  # any attempt counts here: a hard link opens without error
        return real_open(path, flags, mode)

    monkeypatch.setattr(storechoice.os, "open", recording)

    assert read_remembered(tmp_path) is None
    # Opening it at all would be the harm: closing that descriptor drops the store's lock.
    assert opened == []


@posix_only
def test_a_file_owned_by_someone_else_is_not_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not hasattr(os, "geteuid"):
        pytest.skip("no user ids here")
    (tmp_path / CHOICE_FILE_NAME).write_bytes(VALID)
    me = os.geteuid()
    monkeypatch.setattr(storechoice.os, "geteuid", lambda: me + 1)

    assert read_remembered(tmp_path) is None


LOCK_PROBE = (
    "import sys, duckdb\n"
    "try:\n"
    "    duckdb.connect(sys.argv[1]).close()\n"
    "except duckdb.IOException as error:\n"
    "    print('LOCKED' if 'Could not set lock' in str(error) else 'OTHER ' + str(error))\n"
    "else:\n"
    "    print('OPENED')\n"
)


def other_process_opens(database: Path) -> str:
    """What a second process gets when it opens ``database`` read-write."""
    done = subprocess.run(
        [sys.executable, "-c", LOCK_PROBE, str(database)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return done.stdout.strip() or done.stderr.strip()[-200:]


@posix_only
@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_reading_through_a_hostile_link_keeps_this_process_lock(tmp_path: Path, link: str) -> None:
    duckdb = pytest.importorskip("duckdb")
    database = tmp_path / "store.duckdb"
    connection = duckdb.connect(str(database))
    try:
        connection.execute("CREATE TABLE t (x INTEGER)")
        choice = tmp_path / CHOICE_FILE_NAME
        if link == "symlink":
            choice.symlink_to("store.duckdb")
        else:
            os.link(database, choice)
        assert other_process_opens(database) == "LOCKED"  # the premise: we hold the lock

        assert read_remembered(tmp_path) is None

        assert other_process_opens(database) == "LOCKED"  # and still hold it
    finally:
        connection.close()


# --- named pipes ----------------------------------------------------------------------------------


@posix_only
def test_a_pipe_swapped_in_after_any_check_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The race: whatever the reader learnt about the path before opening it, a pipe is there by
    # the time it opens. The open itself must not wait for a writer.
    regular = tmp_path / "regular"
    regular.write_bytes(VALID)
    os.mkfifo(tmp_path / CHOICE_FILE_NAME)
    real_lstat, real_stat = os.lstat, os.stat
    monkeypatch.setattr(
        storechoice.os,
        "lstat",
        lambda path, *a, **k: (
            real_lstat(regular)
            if Path(path).name == CHOICE_FILE_NAME
            else real_lstat(path, *a, **k)
        ),
    )
    monkeypatch.setattr(
        storechoice.os,
        "stat",
        lambda path, *a, **k: (
            real_lstat(regular) if Path(path).name == CHOICE_FILE_NAME else real_stat(path, *a, **k)
        ),
    )

    started = time.monotonic()
    result = in_thread(tmp_path)

    assert result == [None]
    assert time.monotonic() - started < 2


@posix_only
def test_what_was_opened_is_checked_again_after_the_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A file with two names put in place after the ``lstat`` looked: only the check on the open
    # descriptor can still refuse it (its content here is a valid choice).
    single = tmp_path / "single"
    single.write_bytes(VALID)
    (tmp_path / "elsewhere.json").write_bytes(VALID)
    os.link(tmp_path / "elsewhere.json", tmp_path / CHOICE_FILE_NAME)
    real_lstat = os.lstat
    monkeypatch.setattr(
        storechoice.os,
        "lstat",
        lambda path, *a, **k: (
            real_lstat(single) if Path(path).name == CHOICE_FILE_NAME else real_lstat(path, *a, **k)
        ),
    )

    assert read_remembered(tmp_path) is None


@posix_only
def test_a_symlink_swapped_in_after_the_lstat_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the open's own refusal to follow a link stands between this race and the target.
    single = tmp_path / "single"
    single.write_bytes(VALID)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes(VALID)
    (tmp_path / CHOICE_FILE_NAME).symlink_to(elsewhere)
    real_lstat = os.lstat
    monkeypatch.setattr(
        storechoice.os,
        "lstat",
        lambda path, *a, **k: (
            real_lstat(single) if Path(path).name == CHOICE_FILE_NAME else real_lstat(path, *a, **k)
        ),
    )

    assert read_remembered(tmp_path) is None


@posix_only
def test_a_pipe_is_refused_as_not_a_regular_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="boe_insights_mcp.storechoice")
    os.mkfifo(tmp_path / CHOICE_FILE_NAME)

    assert in_thread(tmp_path) == [None]
    assert [r.getMessage().rsplit(": ", 1)[-1] for r in caplog.records] == ["not a regular file"]


@posix_only
def test_a_symlink_to_a_pipe_does_not_block(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / CHOICE_FILE_NAME).symlink_to("pipe")

    assert in_thread(tmp_path) == [None]


# --- writing --------------------------------------------------------------------------------------


@posix_only
def test_writing_replaces_a_symlink_and_leaves_its_target_alone(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    (store_dir / CHOICE_FILE_NAME).symlink_to(victim)

    assert remember(store_dir, False) is True

    assert victim.read_text(encoding="utf-8") == "precious"
    assert not (store_dir / CHOICE_FILE_NAME).is_symlink()
    assert read_remembered(store_dir) is False


@posix_only
def test_writing_never_goes_through_a_link_named_like_a_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``mkstemp`` opens its name with O_CREAT | O_EXCL (and O_NOFOLLOW where it exists): a link
    # that happens to carry the chosen name makes it pick another, never write through it.
    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    names = iter(["taken", "free"])
    monkeypatch.setattr(storechoice, "_temporary_names", lambda: names)
    (store_dir / ".store-choice-taken.tmp").symlink_to(victim)

    assert remember(store_dir, True) is True

    assert victim.read_text(encoding="utf-8") == "precious"
    assert read_remembered(store_dir) is True


@posix_only
def test_stale_temporaries_are_removed_and_nothing_else(tmp_path: Path) -> None:
    old = time.time() - 3600
    stale = tmp_path / ".store-choice-abc123.tmp"
    stale.write_text("half", encoding="utf-8")
    os.utime(stale, (old, old))
    fresh = tmp_path / ".store-choice-fresh1.tmp"  # another process may be writing it now
    fresh.write_text("half", encoding="utf-8")
    keeper = tmp_path / "notes.tmp"
    keeper.write_text("mine", encoding="utf-8")
    os.utime(keeper, (old, old))
    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    os.utime(victim, (old, old))  # an old target too, so only "never follow" keeps the link
    linked = tmp_path / ".store-choice-link01.tmp"
    linked.symlink_to(victim)
    os.utime(linked, (old, old), follow_symlinks=False)
    folder = tmp_path / ".store-choice-dir001.tmp"
    folder.mkdir()
    os.utime(folder, (old, old))
    (tmp_path / "store.duckdb").write_bytes(b"data")
    os.utime(tmp_path / "store.duckdb", (old, old))

    assert remember(tmp_path, True) is True

    names = sorted(p.name for p in tmp_path.iterdir())
    assert stale.name not in names
    kept = [CHOICE_FILE_NAME, fresh.name, keeper.name, victim.name, linked.name, folder.name]
    assert names == sorted([*kept, "store.duckdb"])
    assert victim.read_text(encoding="utf-8") == "precious"


@posix_only
def test_a_stale_temporary_of_another_user_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not hasattr(os, "geteuid"):
        pytest.skip("no user ids here")
    old = time.time() - 3600
    stale = tmp_path / ".store-choice-abc123.tmp"
    stale.write_text("half", encoding="utf-8")
    os.utime(stale, (old, old))
    me = os.geteuid()
    monkeypatch.setattr(storechoice.os, "geteuid", lambda: me + 1)

    remember(tmp_path, True)

    assert stale.exists()


# --- logging --------------------------------------------------------------------------------------


def test_each_problem_is_logged_once_per_process(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="boe_insights_mcp.storechoice")
    (tmp_path / CHOICE_FILE_NAME).write_text("{corrupt", encoding="utf-8")

    for _ in range(5):
        assert read_remembered(tmp_path) is None
    first = len(caplog.records)
    (tmp_path / CHOICE_FILE_NAME).write_text(
        json.dumps({"format": 99, "store": "on"}), encoding="utf-8"
    )
    for _ in range(3):
        read_remembered(tmp_path)

    assert first == 1
    assert len(caplog.records) == 2  # a different problem is a new warning


@posix_only
def test_a_directory_at_the_path_is_no_choice_and_logged_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="boe_insights_mcp.storechoice")
    (tmp_path / CHOICE_FILE_NAME).mkdir()

    assert read_remembered(tmp_path) is None
    assert read_remembered(tmp_path) is None

    assert len(caplog.records) == 1
    assert stat.S_ISDIR(os.lstat(tmp_path / CHOICE_FILE_NAME).st_mode)
