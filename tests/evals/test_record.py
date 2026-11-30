"""Tests of the recording command and of the record-then-replay round trip through the server.

The upstream BOE is an ``httpx.MockTransport`` serving the recorded fixtures of ``tests/fixtures``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client

from boe_insights_mcp.client import BASE_URL, DEFAULT_USER_AGENT
from boe_insights_mcp.ratelimit import RateLimiter
from boe_insights_mcp.server import create_server
from boe_insights_mcp.settings import Settings
from evals import replay
from evals.record import RecordSummary, ToolCall, load_calls, main, record_calls
from evals.replay import (
    Cassette,
    RecordingTransport,
    ReplayTransport,
    build_recording_client,
    build_replay_client,
)

LEY_40 = "BOE-A-2015-10566"
PREFIX = f"{BASE_URL}legislacion-consolidada/id/{LEY_40}"
XML = {"Content-Type": "application/xml;charset=UTF-8"}
JSON = {"Content-Type": "application/json;charset=UTF-8"}
Loader = Callable[[str], bytes]


class FakeBoe:
    """The upstream: serves Ley 40/2015 fixtures, remembers requests and their User-Agent."""

    def __init__(self, load_fixture: Loader) -> None:
        self._load = load_fixture
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url.copy_with(query=None))
        routes: dict[str, tuple[str, int, dict[str, str]]] = {
            f"{PREFIX}/metadatos": ("metadatos_in_force_ley40_2015.json", 200, JSON),
            f"{PREFIX}/analisis": ("analisis_ley40_2015.json", 200, JSON),
            f"{PREFIX}/texto/indice": ("texto_indice_ley40_2015_trimmed.json", 200, JSON),
            f"{PREFIX}/texto/bloque/a4-2": ("texto_bloque_a4-2_articulo46bis.xml", 200, XML),
            f"{PREFIX}/texto/bloque/no": ("error_404_bloque_no_in_force_law.xml", 404, XML),
        }
        if url not in routes:
            return httpx.Response(404, content=b"<status/>", headers=XML)
        name, status, headers = routes[url]
        return httpx.Response(status, content=self._load(name), headers=headers)


@pytest.fixture
def boe(load_fixture: Loader) -> FakeBoe:
    return FakeBoe(load_fixture)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Make the recording client's rate limiter instant and remember how it was configured."""
    configured: list[tuple[Any, ...]] = []

    async def no_sleep(_: float) -> None:
        return None

    def limiter(*args: Any, **kwargs: Any) -> RateLimiter:
        configured.append(args)
        return RateLimiter(*args, sleep=no_sleep, **kwargs)

    monkeypatch.setattr(replay, "RateLimiter", limiter)
    return configured


def stable(content: dict[str, Any] | None) -> dict[str, Any]:
    """Tool output without the assembly timestamp, which differs between two calls."""
    assert content is not None
    copy = json.loads(json.dumps(content))
    copy["provenance"].pop("generated_at", None)
    return copy


async def test_the_same_tool_call_gives_the_same_output_from_the_cassette(
    tmp_path: Path, boe: FakeBoe
) -> None:
    arguments = {"law_id": LEY_40, "article": "46 bis", "as_of": "2020-01-01"}
    recorder = RecordingTransport(httpx.MockTransport(boe), tmp_path)
    async with (
        build_recording_client(tmp_path, transport=recorder) as live,
        Client(create_server(client=live)) as mcp,
    ):
        recorded = await mcp.call_tool("read_article", arguments)
    sent = len(boe.requests)

    replay_transport = ReplayTransport(tmp_path)
    async with (
        build_replay_client(tmp_path, transport=replay_transport) as offline,
        Client(create_server(client=offline)) as mcp,
    ):
        replayed = await mcp.call_tool("read_article", arguments)

    assert sent == recorder.requests_sent > 0
    assert len(boe.requests) == sent  # replay reached no upstream
    assert replay_transport.misses == []
    assert replayed.structured_content is not None
    assert replayed.structured_content["outcome"] == "found"
    assert stable(replayed.structured_content) == stable(recorded.structured_content)
    assert replay_transport.unused() == []


async def test_get_law_overview_round_trip(tmp_path: Path, boe: FakeBoe) -> None:
    arguments = {"law_id": LEY_40}
    recorder = RecordingTransport(httpx.MockTransport(boe), tmp_path)
    async with (
        build_recording_client(tmp_path, transport=recorder) as live,
        Client(create_server(client=live)) as mcp,
    ):
        recorded = await mcp.call_tool("get_law_overview", arguments)

    async with (
        build_replay_client(tmp_path) as offline,
        Client(create_server(client=offline)) as mcp,
    ):
        replayed = await mcp.call_tool("get_law_overview", arguments)

    assert stable(replayed.structured_content) == stable(recorded.structured_content)


async def test_a_tool_call_that_needs_something_unrecorded_fails_and_is_reported(
    tmp_path: Path,
) -> None:
    transport = ReplayTransport(tmp_path)  # empty cassette
    async with (
        build_replay_client(tmp_path, transport=transport) as offline,
        Client(create_server(client=offline)) as mcp,
    ):
        result = await mcp.call_tool("get_law_overview", {"law_id": LEY_40}, raise_on_error=False)

    assert result.is_error
    assert transport.misses
    assert transport.misses[0].startswith(f"GET {PREFIX}/")


async def test_a_whole_collection_tool_is_refused_when_recording(
    tmp_path: Path, boe: FakeBoe
) -> None:
    recorder = RecordingTransport(httpx.MockTransport(boe), tmp_path)
    async with (
        build_recording_client(tmp_path, transport=recorder) as live,
        Client(create_server(client=live)) as mcp,
    ):
        result = await mcp.call_tool(
            "legislation_over_time", {"group_by": "year"}, raise_on_error=False
        )

    assert result.is_error
    assert boe.requests == []
    assert Cassette.load(tmp_path).entries == []


async def test_the_recording_client_keeps_normal_politeness_and_identity(
    tmp_path: Path, boe: FakeBoe, no_waiting: list[tuple[Any, ...]]
) -> None:
    defaults = Settings(cache_backend="memory")
    recorder = RecordingTransport(httpx.MockTransport(boe), tmp_path)

    async with build_recording_client(tmp_path, transport=recorder) as live:
        await live.get_law_metadata(LEY_40)

    assert no_waiting == [(defaults.min_interval, defaults.max_concurrency)]
    assert defaults.min_interval >= 1.0
    assert boe.requests[0].headers["user-agent"] == DEFAULT_USER_AGENT
    assert boe.requests[0].headers["accept"] == "application/json"


async def test_the_replay_client_has_no_delay_and_no_retries(tmp_path: Path) -> None:
    async with build_replay_client(tmp_path) as client:
        with pytest.raises(replay.UnrecordedRequest):
            await client.get_law_metadata(LEY_40)  # a retry would raise BoeUnavailableError


async def test_the_recording_client_does_not_touch_the_user_directories(
    tmp_path: Path, boe: FakeBoe, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / "cache"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    cassette = tmp_path / "cassette"
    recorder = RecordingTransport(httpx.MockTransport(boe), cassette)

    async with build_recording_client(cassette, transport=recorder) as live:
        await live.get_law_metadata(LEY_40)

    assert not home.exists()


# --- the command ---------------------------------------------------------------------------


def write_calls(path: Path, calls: list[dict[str, Any]]) -> Path:
    """Write a calls file and return it."""
    path.write_text(json.dumps(calls), encoding="utf-8")
    return path


async def test_record_calls_prints_one_line_per_call_and_a_total(
    tmp_path: Path, boe: FakeBoe
) -> None:
    lines: list[str] = []
    calls = [
        ToolCall(tool="get_law_overview", arguments={"law_id": LEY_40}),
        ToolCall(tool="read_article", arguments={"law_id": LEY_40, "block_id": "a4-2"}),
        ToolCall(tool="no_such_tool", arguments={}),
    ]

    summary = await record_calls(
        calls, tmp_path, max_requests=100, inner=httpx.MockTransport(boe), out=lines.append
    )

    assert [line.split()[:2] for line in lines[1:4]] == [
        ["get_law_overview", "ok"],
        ["read_article", "ok"],
        ["no_such_tool", "error"],
    ]
    assert int(lines[1].rsplit(" ", 1)[1]) > 0
    assert lines[3].endswith("new recordings: 0")
    assert summary == RecordSummary(
        calls=3,
        ok=2,
        errors=1,
        requests_sent=len(boe.requests),
        new_recordings=len(Cassette.load(tmp_path).entries),
    )
    assert f"requests made: {len(boe.requests)}" in lines[-1]
    assert any(str(tmp_path) in line for line in lines)


async def test_record_calls_prints_no_response_bodies(tmp_path: Path, boe: FakeBoe) -> None:
    lines: list[str] = []

    await record_calls(
        [ToolCall(tool="get_law_overview", arguments={"law_id": LEY_40})],
        tmp_path,
        max_requests=100,
        inner=httpx.MockTransport(boe),
        out=lines.append,
    )

    printed = "\n".join(lines)
    assert "Ley 40/2015" not in printed
    assert "Basado en datos" not in printed


async def test_max_requests_stops_the_recording(tmp_path: Path, boe: FakeBoe) -> None:
    lines: list[str] = []

    summary = await record_calls(
        [ToolCall(tool="get_law_overview", arguments={"law_id": LEY_40})],
        tmp_path,
        max_requests=1,
        inner=httpx.MockTransport(boe),
        out=lines.append,
    )

    assert len(boe.requests) == 1
    assert summary.requests_sent == 1
    assert summary.errors == 1
    assert "limit" in lines[-1]


def test_dry_run_lists_the_calls_and_uses_no_network(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("dry run must not build a transport")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", forbidden)
    calls = write_calls(
        tmp_path / "calls.json",
        [{"tool": "get_law_overview", "arguments": {"law_id": LEY_40}}, {"tool": "find_codes"}],
    )

    code = main([str(calls), "--dry-run", "--cassette-dir", str(tmp_path / "out")])

    out = capsys.readouterr().out
    assert code == 0
    assert "get_law_overview" in out
    assert LEY_40 in out
    assert "find_codes" in out
    assert "dry run" in out
    assert str(tmp_path / "out") in out
    assert not (tmp_path / "out").exists()


def test_main_rejects_a_malformed_calls_file(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text('{"tool": "x"}', encoding="utf-8")

    with pytest.raises(SystemExit):
        main([str(bad), "--dry-run"])


def test_load_calls_defaults_to_no_arguments(tmp_path: Path) -> None:
    path = write_calls(tmp_path / "calls.json", [{"tool": "find_codes"}])

    assert load_calls(path) == [ToolCall(tool="find_codes", arguments={})]


def test_the_default_request_limit_is_100(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from evals.record import build_parser

    args = build_parser().parse_args([str(tmp_path / "calls.json")])

    assert args.max_requests == 100
    assert args.dry_run is False


# The recorder and the replay share one frozen clock, so a default-date request is the same in both.


def set_recorded_on(directory: Path, day: str) -> None:
    """Rewrite the cassette's one date, as if it had been recorded on ``day``."""
    path = directory / "cassette.json"
    index = json.loads(path.read_text("utf-8"))
    index["recorded_on"] = day
    path.write_text(json.dumps(index), encoding="utf-8")


async def test_a_recording_extending_an_old_cassette_asks_for_the_date_of_that_cassette(
    tmp_path: Path, boe: FakeBoe
) -> None:
    transport = httpx.MockTransport(boe)
    await record_calls(
        [ToolCall(tool="get_law_overview", arguments={"law_id": LEY_40})],
        tmp_path,
        inner=transport,
        out=lambda _: None,
    )
    set_recorded_on(tmp_path, "2020-06-15")

    # A call whose date is "today": the latest daily issue.
    await record_calls(
        [ToolCall(tool="get_daily_summary", arguments={})],
        tmp_path,
        inner=transport,
        out=lambda _: None,
    )

    urls = [entry.url for entry in Cassette.load(tmp_path).entries]
    assert any("20200615" in url for url in urls), urls
    assert Cassette.load(tmp_path).recorded_on.isoformat() == "2020-06-15"  # type: ignore[union-attr]


# --check: the first request of each call, planned without sending anything.


def test_check_lists_the_first_url_of_each_call_and_sends_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = write_calls(
        tmp_path / "calls.json",
        [
            {"tool": "get_law_overview", "arguments": {"law_id": LEY_40}},
            {"tool": "legislation_over_time", "arguments": {"group_by": "rank"}},
        ],
    )

    # The autouse no_network guard turns any socket use into a failure of this test.
    code = main([str(calls), "--check", "--cassette-dir", str(tmp_path / "out")])

    out = capsys.readouterr().out
    assert code == 0
    assert f"get_law_overview: first request GET {PREFIX}/metadatos would be sent" in out
    assert "legislation_over_time: first request GET " in out
    assert "would be refused: limit=5000 without a filter" in out
    assert not (tmp_path / "out").exists()


def test_check_reports_a_call_that_makes_no_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = write_calls(tmp_path / "calls.json", [{"tool": "no_such_tool"}])

    assert main([str(calls), "--check", "--cassette-dir", str(tmp_path / "out")]) == 0

    assert "no_such_tool: no request" in capsys.readouterr().out


async def test_check_calls_never_reaches_a_real_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evals.record import check_calls

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("--check must not build a sending transport")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", forbidden)

    planned = await check_calls(
        [ToolCall(tool="get_law_overview", arguments={"law_id": LEY_40})],
        tmp_path,
        out=lambda _: None,
    )

    assert [(p.tool, p.refusal) for p in planned] == [("get_law_overview", None)]
    assert planned[0].request == f"GET {PREFIX}/metadatos"


def test_check_and_dry_run_cannot_be_combined(tmp_path: Path) -> None:
    calls = write_calls(tmp_path / "calls.json", [{"tool": "find_codes"}])

    with pytest.raises(SystemExit):
        main([str(calls), "--check", "--dry-run"])
