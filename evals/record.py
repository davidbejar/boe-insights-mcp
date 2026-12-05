"""Command that records the BOE responses a list of tool calls needs into a cassette.

Usage: ``uv run python -m evals.record CALLS.json [--cassette-dir DIR] [--max-requests N]
[--dry-run | --check]``, where ``CALLS.json`` is a list of ``{"tool": name, "arguments": {...}}``.

Each call runs, in order, against the real server in process
(``Client(create_server(client=recording_client))``). The recording client is the project's own
:class:`~boe_insights_mcp.client.BoeClient` over :class:`evals.replay.RecordingTransport`, so the
usual rate limiter, User-Agent and retries apply, and the transport refuses forbidden URLs and
stops after ``--max-requests`` requests. The command prints one line per call and a total, never
a response body. The recordings are what :func:`evals.replay.build_replay_client` serves later.

``--check`` needs no network: :func:`check_calls` runs the same plan against a transport that
sends nothing and reports, per call, the first URL the call would request and whether the
recorder would refuse it (``refusal_reason``). Only the first request is knowable: what a call
asks next depends on the response to the first, which a check does not have.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastmcp import Client
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from boe_insights_mcp import clock
from boe_insights_mcp.cache import MemoryCache
from boe_insights_mcp.client import BoeClient
from boe_insights_mcp.ratelimit import RateLimiter
from boe_insights_mcp.server import create_server
from boe_insights_mcp.store import NullStore
from evals.replay import (
    DEFAULT_CASSETTE_DIR,
    Cassette,
    RecordingTransport,
    build_recording_client,
    frozen_clock,
    frozen_instant,
    refusal_reason,
)

__all__ = [
    "DEFAULT_MAX_REQUESTS",
    "PlannedCall",
    "RecordSummary",
    "ToolCall",
    "build_parser",
    "check_calls",
    "load_calls",
    "main",
    "record_calls",
]

DEFAULT_MAX_REQUESTS = 100


class ToolCall(BaseModel):
    """One tool call to record."""

    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class RecordSummary:
    """What a recording run did."""

    calls: int
    ok: int
    errors: int
    requests_sent: int
    """Requests that reached the BOE (retries and repeats included)."""
    new_recordings: int


@dataclass(frozen=True)
class PlannedCall:
    """What ``--check`` found out about one call: its first request, and whether it is refused."""

    tool: str
    request: str | None
    """``"METHOD url"`` of the first request the call made, ``None`` when it made none."""
    refusal: str | None
    """Why the recorder would refuse that request, ``None`` when it would send it."""


class _NotSent(Exception):
    """Raised by the planning transport in place of a response; nothing was sent."""


class _PlanningTransport(httpx.AsyncBaseTransport):
    """A transport that never sends: it notes the first request of a call and then fails.

    It does not wrap a real transport, so there is nothing it could fall through to. The failure
    is not an ``httpx.TransportError``, so the client does not retry and the call ends at once.
    """

    def __init__(self) -> None:
        """Start with no request seen."""
        self.first: tuple[str, str | None] | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Note the first request (and the recorder's verdict on it), then refuse to send."""
        if self.first is None:
            self.first = (f"{request.method} {request.url}", refusal_reason(request))
        raise _NotSent("--check never sends requests")


def load_calls(path: Path) -> list[ToolCall]:
    """Read a calls file; raises ``ValueError`` (a ``ValidationError`` is one) when malformed."""
    return TypeAdapter(list[ToolCall]).validate_json(path.read_bytes())


async def record_calls(
    calls: Sequence[ToolCall],
    cassette_dir: Path,
    *,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    inner: httpx.AsyncBaseTransport | None = None,
    out: Callable[[str], None] = print,
) -> RecordSummary:
    """Run ``calls`` in order through a recording client and report on ``out``.

    ``inner`` is the transport that really sends (a real one by default; tests pass a mock).
    A call that fails (tool error, refused request, spent budget) is reported and the run goes
    on; once the budget is spent every later call that needs the network fails the same way.
    """
    transport = RecordingTransport(
        inner if inner is not None else httpx.AsyncHTTPTransport(),
        cassette_dir,
        max_requests=max_requests,
    )
    out(f"cassette: {cassette_dir}")
    ok = 0
    # The calls run under the clock a replay will have: the cassette's own date (today for a new
    # cassette). A call with a default date ("latest issue", omitted as_of) then asks for the same
    # URLs now as in every later replay, even when this run extends an older cassette.
    recorded_on = Cassette.load(cassette_dir).recorded_on or clock.madrid_today(clock.utc_now())
    instant = frozen_instant(recorded_on)
    assert instant is not None
    # One server for all calls: they share the client's in-memory cache, so a request that an
    # earlier call already made is not sent again (the cassette keeps it for the replay).
    # ``NullStore``: an answer served from the user's on-disk store would leave its BOE request
    # out of the cassette, and the replay would then miss it. Cases that replay with a store of
    # their own (``Question.store``) are recorded here with it off too: the store changes where
    # days are kept, never which URL a day is asked at, and a replay starts with an empty store.
    # What the store allows that this run refuses (a scan over more than 31 days) is recorded as
    # calls of at most 31 days, or one ``get_daily_summary`` per day, which ask the same URLs.
    with frozen_clock(instant):
        async with (
            build_recording_client(cassette_dir, transport=transport) as boe_client,
            Client(create_server(client=boe_client, data_store=NullStore())) as mcp,
        ):
            for call in calls:
                before = transport.new_recordings
                try:
                    result = await mcp.call_tool(call.tool, call.arguments, raise_on_error=False)
                    failed = result.is_error
                except Exception:  # an unknown tool or bad arguments raise instead of returning
                    failed = True
                ok += not failed
                added = transport.new_recordings - before
                out(f"{call.tool} {'error' if failed else 'ok'} new recordings: {added}")
    out(
        f"requests made: {transport.requests_sent} (limit {max_requests}), "
        f"new recordings: {transport.new_recordings}"
    )
    return RecordSummary(
        calls=len(calls),
        ok=ok,
        errors=len(calls) - ok,
        requests_sent=transport.requests_sent,
        new_recordings=transport.new_recordings,
    )


async def check_calls(
    calls: Sequence[ToolCall],
    cassette_dir: Path,
    *,
    out: Callable[[str], None] = print,
) -> list[PlannedCall]:
    """Plan ``calls`` without sending anything: the first request of each, and its verdict.

    Runs each call against the real server over a transport that only notes the first request
    and fails. Later requests of a call depend on the answer to the first one, so they cannot be
    listed. The cassette directory is only read (for its date, so default-date URLs match the
    ones a real recording would ask for).
    """
    transport = _PlanningTransport()
    recorded_on = Cassette.load(cassette_dir).recorded_on or clock.madrid_today(clock.utc_now())
    instant = frozen_instant(recorded_on)
    assert instant is not None
    planned: list[PlannedCall] = []
    with frozen_clock(instant):
        async with httpx.AsyncClient(transport=transport) as http:
            # No retries and no politeness delay: nothing is sent, so nobody is waited for.
            boe_client = BoeClient(
                cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http, max_retries=0
            )
            async with Client(create_server(client=boe_client, data_store=NullStore())) as mcp:
                for call in calls:
                    transport.first = None
                    # An unknown tool or bad arguments raise instead of returning an error result.
                    with contextlib.suppress(Exception):
                        await mcp.call_tool(call.tool, call.arguments, raise_on_error=False)
                    request, refusal = transport.first or (None, None)
                    planned.append(PlannedCall(tool=call.tool, request=request, refusal=refusal))
                    if request is None:
                        out(f"{call.tool}: no request (the call fails before asking the BOE)")
                    elif refusal is None:
                        out(f"{call.tool}: first request {request} would be sent")
                    else:
                        out(f"{call.tool}: first request {request} would be refused: {refusal}")
    return planned


def build_parser() -> argparse.ArgumentParser:
    """The command-line parser."""
    parser = argparse.ArgumentParser(
        prog="python -m evals.record", description="Record the BOE responses tool calls need."
    )
    parser.add_argument("calls", type=Path, help="JSON file: a list of {tool, arguments} entries")
    parser.add_argument("--cassette-dir", type=Path, default=DEFAULT_CASSETTE_DIR)
    parser.add_argument(
        "--max-requests",
        type=int,
        default=DEFAULT_MAX_REQUESTS,
        help="stop sending after this many requests (default: %(default)s)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="list the calls; use no network")
    mode.add_argument(
        "--check",
        action="store_true",
        help="use no network: run each call against a transport that sends nothing and print "
        "its FIRST request and whether the recorder would refuse it (a call's later requests "
        "depend on earlier responses, so they cannot be known)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point; returns the process exit code (1 when any call failed)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        calls = load_calls(args.calls)
    except (OSError, ValueError, ValidationError) as error:
        parser.error(f"cannot read {args.calls}: {type(error).__name__}")
    if args.max_requests < 1:
        parser.error("--max-requests must be at least 1")
    if args.dry_run:
        print(f"dry run: no request will be sent; cassette directory would be {args.cassette_dir}")
        for call in calls:
            print(f"{call.tool} {json.dumps(call.arguments, ensure_ascii=False)}")
        return 0
    if args.check:
        print(f"check: nothing is sent; cassette directory is {args.cassette_dir} (read only)")
        asyncio.run(check_calls(calls, args.cassette_dir))
        return 0
    summary = asyncio.run(record_calls(calls, args.cassette_dir, max_requests=args.max_requests))
    return 1 if summary.errors else 0


if __name__ == "__main__":
    sys.exit(main())
