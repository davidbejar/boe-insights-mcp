"""Two-process tests of the DuckDB store: a real file lock held by another Python process.

Skipped when the ``duckdb`` extra is not installed. The child processes signal readiness on
stdout and are released by closing their stdin, so no test relies on a fixed sleep to
synchronise.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from boe_insights_mcp.models import LawAnalysis
from boe_insights_mcp.store import STORE_FILE_NAME, DuckDBStore

pytest.importorskip("duckdb")

STAMP = datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC)
FETCHED = datetime(2026, 11, 30, 11, 0, 0, tzinfo=UTC)
LAW = "BOE-A-2015-10566"

# Holds the file read-write until its stdin is closed.
HOLDER = """
import sys
import duckdb
connection = duckdb.connect(sys.argv[1])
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


async def start(script: str, *args: str) -> subprocess.Popen[str]:
    """Start a child Python process and wait (bounded) for its "ready" line."""
    child = subprocess.Popen(
        [sys.executable, "-c", script, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdout is not None
    line = await asyncio.wait_for(asyncio.to_thread(child.stdout.readline), 30)
    assert line.strip() == "ready"
    return child


async def test_a_file_held_by_another_process_is_skipped_within_the_bound(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path, read_max_wait=0.2, write_max_wait=0.2)
    assert await store.write_analysis(LAW, STAMP, analysis(0), fetched_at=FETCHED) is True

    holder = await start(HOLDER, str(tmp_path / STORE_FILE_NAME))
    try:
        started = time.monotonic()
        read = await store.read_analysis(LAW, STAMP)
        written = await store.write_analysis("BOE-A-2015-1", STAMP, analysis(1), fetched_at=FETCHED)
        elapsed = time.monotonic() - started
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=30)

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


async def test_two_processes_writing_at_once_both_succeed(tmp_path: Path) -> None:
    count = 25
    # Neither process has created the file yet: creating it is contended too.
    child = await start(WRITER, str(tmp_path), "CHILD", str(count))
    store = DuckDBStore(tmp_path)
    assert child.stdin is not None
    assert child.stdout is not None
    child.stdin.write("go\n")
    child.stdin.flush()

    written = 0
    for i in range(count):
        written += await store.write_analysis(f"PARENT-{i}", STAMP, analysis(i), fetched_at=FETCHED)
    child_line = await asyncio.wait_for(asyncio.to_thread(child.stdout.readline), 30)
    child.stdin.close()
    child.wait(timeout=30)

    assert written == count
    assert int(child_line) == count
    status = await store.status()
    assert status.laws_with_analysis == 2 * count
    assert status.counters.timed_out == 0
    for prefix in ("PARENT", "CHILD"):
        assert await store.read_analysis(f"{prefix}-{count - 1}", STAMP) is not None
