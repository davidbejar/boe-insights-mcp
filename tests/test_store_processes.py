"""Tests of the DuckDB store with other Python processes: real file locks, exit and fork.

Skipped when the ``duckdb`` extra is not installed. The child processes signal readiness on
stdout and are released by closing their stdin, so no test relies on a fixed sleep to
synchronise; every child is killed and its pipes closed whatever the test's outcome.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from boe_insights_mcp.models import LawAnalysis
from boe_insights_mcp.store import STORE_FILE_NAME, DuckDBStore

pytest.importorskip("duckdb")

STAMP = datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC)
FETCHED = datetime(2026, 11, 30, 11, 0, 0, tzinfo=UTC)
LAW = "BOE-A-2015-10566"

# Holds the file (read-write, or read-only with "ro") until its stdin is closed.
HOLDER = """
import sys
import duckdb
connection = duckdb.connect(sys.argv[1], read_only=sys.argv[2] == "ro")
print("ready", flush=True)
sys.stdin.read()
connection.close()
"""

# Writes ``count`` laws through its own store, after a "go" line, and prints how many succeeded.
WRITER = """
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

from boe_insights_mcp.models import LawAnalysis
from boe_insights_mcp.store import DuckDBStore

STAMP = datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC)


async def main() -> None:
    store = DuckDBStore(Path(sys.argv[1]))
    prefix, count = sys.argv[2], int(sys.argv[3])
    print("ready", flush=True)
    sys.stdin.readline()
    written = 0
    for i in range(count):
        analysis = LawAnalysis.model_validate(
            {"later": [{"law_id": f"{prefix}-x", "relation": {"code": "270", "text": "SE MODIFICA"},
                        "text": f"row {i}"}]}
        )
        written += await store.write_analysis(f"{prefix}-{i}", STAMP, analysis, fetched_at=STAMP)
    print(written, flush=True)


asyncio.run(main())
"""

# A DuckDB call that hangs for 20 s when the process wants to exit: exit must not wait for it.
HUNG_AT_EXIT = """
import asyncio
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from boe_insights_mcp.models import LawAnalysis
from boe_insights_mcp.store import DuckDBStore

STAMP = datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC)
hang = {"on": False}


def connect(path, read_only):
    if hang["on"]:
        time.sleep(20)
    return duckdb.connect(path, read_only=read_only)


async def main() -> None:
    store = DuckDBStore(Path(sys.argv[1]), connect=connect, write_max_wait=0.05, stuck_margin=0.1)
    await store.write_analysis("L", STAMP, LawAnalysis(), fetched_at=STAMP)
    hang["on"] = True
    print(await store.write_analysis("M", STAMP, LawAnalysis(), fetched_at=STAMP), flush=True)


asyncio.run(main())
"""

# Uses the store, forks, and uses it again in the child.
FORKED = """
import asyncio
import os
import sys
import warnings
from datetime import UTC, datetime
from pathlib import Path

from boe_insights_mcp.models import LawAnalysis
from boe_insights_mcp.store import DuckDBStore

warnings.simplefilter("ignore", DeprecationWarning)  # fork with threads alive
STAMP = datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC)


async def use(label):
    store = DuckDBStore(Path(sys.argv[1]), read_max_wait=0.5, write_max_wait=0.5, stuck_margin=1.0)
    written = await store.write_analysis(label, STAMP, LawAnalysis(), fetched_at=STAMP)
    read = await store.read_analysis(label, STAMP)
    print(label, written, read is not None, flush=True)


asyncio.run(use("PARENT"))
pid = os.fork()
if pid == 0:
    asyncio.run(use("CHILD"))
    os._exit(0)
os.waitpid(pid, 0)
"""


def analysis(i: int) -> LawAnalysis:
    """A one-reference analysis numbered ``i``."""
    return LawAnalysis.model_validate(
        {
            "later": [
                {
                    "law_id": "BOE-A-2020-3824",
                    "relation": {"code": "270", "text": "SE MODIFICA"},
                    "text": f"row {i}",
                }
            ]
        }
    )


@asynccontextmanager
async def child(script: str, *args: str) -> AsyncIterator[subprocess.Popen[str]]:
    """A child Python process that has printed "ready"; killed and closed on the way out."""
    process = subprocess.Popen(
        [sys.executable, "-c", script, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        line = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 30)
        assert line.strip() == "ready"
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=30)
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()


def release(process: subprocess.Popen[str]) -> None:
    """Let a waiting child finish and wait for it."""
    assert process.stdin is not None
    process.stdin.close()
    process.wait(timeout=30)


async def test_a_file_held_by_another_process_is_skipped_within_the_bound(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path, read_max_wait=0.2, write_max_wait=0.2)
    assert await store.write_analysis(LAW, STAMP, analysis(0), fetched_at=FETCHED) is True

    async with child(HOLDER, str(tmp_path / STORE_FILE_NAME), "rw") as holder:
        started = time.monotonic()
        read = await store.read_analysis(LAW, STAMP)
        written = await store.write_analysis("BOE-A-2015-1", STAMP, analysis(1), fetched_at=FETCHED)
        elapsed = time.monotonic() - started
        release(holder)

    assert read is None
    assert written is False
    assert elapsed < 1.5
    status = await store.status()
    assert status.active is True
    assert status.counters.timed_out == 2
    # Once the holder has gone, everything works again.
    again = await store.read_analysis(LAW, STAMP)
    assert again is not None
    assert again.analysis == analysis(0)
    assert await store.write_analysis("BOE-A-2015-1", STAMP, analysis(1), fetched_at=FETCHED)


async def test_a_new_process_reads_while_another_holds_the_file_read_only(tmp_path: Path) -> None:
    assert await DuckDBStore(tmp_path).write_analysis(LAW, STAMP, analysis(0), fetched_at=FETCHED)

    async with child(HOLDER, str(tmp_path / STORE_FILE_NAME), "ro") as holder:
        # A store object that never opened the file, as in a server process started just now.
        fresh = DuckDBStore(tmp_path, write_max_wait=0.1, lock_cooldown=30)
        reads = [await fresh.read_analysis(LAW, STAMP) for _ in range(5)]
        started = time.monotonic()
        for i in range(5):
            await fresh.write_analysis(f"W{i}", STAMP, analysis(i), fetched_at=FETCHED)
        writes_time = time.monotonic() - started
        release(holder)

    assert all(read is not None for read in reads)
    # Two writes wait their bound, then the writers cool down and the rest are skipped at once.
    assert writes_time < 0.5
    assert (await fresh.status()).counters.writes_dropped == 5


async def test_two_processes_writing_at_once_both_succeed(tmp_path: Path) -> None:
    count = 25
    # Neither process has created the file yet: creating it is contended too.
    async with child(WRITER, str(tmp_path), "CHILD", str(count)) as writer:
        store = DuckDBStore(tmp_path)
        assert writer.stdin is not None
        assert writer.stdout is not None
        writer.stdin.write("go\n")
        writer.stdin.flush()
        written = 0
        for i in range(count):
            written += await store.write_analysis(
                f"PARENT-{i}", STAMP, analysis(i), fetched_at=FETCHED
            )
        child_line = await asyncio.wait_for(asyncio.to_thread(writer.stdout.readline), 30)
        release(writer)

    assert written == count
    assert int(child_line) == count
    status = await store.status()
    assert status.laws_with_analysis == 2 * count
    assert status.counters.timed_out == 0
    for prefix in ("PARENT", "CHILD"):
        assert await store.read_analysis(f"{prefix}-{count - 1}", STAMP) is not None


def test_a_hung_duckdb_call_does_not_hold_up_exit(tmp_path: Path) -> None:
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", HUNG_AT_EXIT, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    elapsed = time.monotonic() - started

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"
    assert elapsed < 10  # the hung call would have kept the process for 20 s


@pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork on this platform")
def test_the_store_works_in_a_forked_child(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", FORKED, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[:2] == ["PARENT True True", "CHILD True True"]


async def test_two_processes_upgrading_a_version_1_file_at_once(tmp_path: Path) -> None:
    from .test_store_gazette import law_data, schema_version, write_v1_file

    path = write_v1_file(tmp_path)
    before = law_data(path)
    count = 10
    # Both processes' first operation is a write that finds version 1: exactly one may upgrade,
    # and the other must then see version 2 and use it as it is.
    async with child(WRITER, str(path.parent), "CHILD", str(count)) as writer:
        store = DuckDBStore(path.parent)
        assert writer.stdin is not None
        assert writer.stdout is not None
        writer.stdin.write("go\n")
        writer.stdin.flush()
        written = 0
        for i in range(count):
            written += await store.write_analysis(
                f"PARENT-{i}", STAMP, analysis(i), fetched_at=FETCHED
            )
        child_line = await asyncio.wait_for(asyncio.to_thread(writer.stdout.readline), 30)
        release(writer)

    assert (written, int(child_line)) == (count, count)
    assert schema_version(path) == "2"
    after = law_data(path)
    assert after[0] == before[0]  # the catalogue
    # The analyses kept, the new ones beside them.
    assert [row for row in after[1] if row[0] == "BOE-A-2015-10566"] == before[1]
    assert after[3:] == before[3:]  # metadata other than the version, and the user's table
    status = await store.status()
    assert status.laws_with_analysis == 1 + 2 * count
    assert status.gazette_days == 0
