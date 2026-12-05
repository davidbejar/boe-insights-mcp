"""Tests of the gazette tools over the optional store, through FastMCP's in-memory client.

``get_daily_summary``, ``scan_gazette`` and ``check_saved_searches`` read past days from the
store and fill it; ``recheck_gazette_day`` and ``refresh`` read one day again from the BOE. HTTP is
mocked with respx and the server's clock is frozen on a Saturday (2026-11-21), so nothing depends
on the day the tests run. A "new process" is a new client with an empty HTTP cache sharing only
the store. The store is the in-memory one unless a test needs ``duckdb`` (it then skips without).
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import Tool

from boe_insights_mcp import storework
from boe_insights_mcp.cache import MemoryCache
from boe_insights_mcp.client import BASE_URL, BoeClient
from boe_insights_mcp.ratelimit import RateLimiter
from boe_insights_mcp.schemas import DailySummaryResult
from boe_insights_mcp.searchstore import SavedSearch, SavedSearchStore
from boe_insights_mcp.server import create_server
from boe_insights_mcp.settings import Settings
from boe_insights_mcp.store import DuckDBStore, NullStore, Store
from boe_insights_mcp.summaries import parse_summary
from evals.replay import frozen_clock
from tests.gazette_stores import BusyGazetteStore, MemoryGazetteStore, RaisingGazetteStore

SUMMARY_URL = f"{BASE_URL}boe/sumario/"
NOW = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)  # a Saturday
FRIDAY = date(2026, 11, 20)
OLD_SUNDAY = date(2026, 11, 8)
Loader = Callable[[str], bytes]
Xml = Callable[..., httpx.Response]

FRIDAY_BODY = "sumario_boe_20261120_trimmed.xml"
OTHER_BODY = "sumario_boe_20200610_trimmed.xml"
NOT_FOUND = "error_404_sumario_sunday_20261115.xml"

# One call of each of the three reading tools; every one reads 2026-11-19 and 2026-11-20.
CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    "get_daily_summary": ("get_daily_summary", {"date": "2026-11-20", "limit": 100}),
    "scan_gazette": (
        "scan_gazette",
        {"section": "1", "from_date": "2026-11-19", "to_date": "2026-11-20", "limit": 100},
    ),
    "check_saved_searches": ("check_saved_searches", {"since": "2026-11-19", "limit": 50}),
}


@pytest.fixture
def fresh_client(router: respx.MockRouter, http: httpx.AsyncClient) -> Callable[[], BoeClient]:
    """A new client with an empty HTTP cache on each call: a new process sharing only the store."""

    def build() -> BoeClient:
        return BoeClient(
            cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http, max_retries=0
        )

    return build


@pytest.fixture
def boe(
    router: respx.MockRouter, xml_response: Xml, load_fixture: Loader
) -> dict[str, respx.Route]:
    """The BOE of the week: 19 and 20 November have issues; today and the 8th have none."""
    issue = xml_response(load_fixture(FRIDAY_BODY), 200)
    absent = xml_response(load_fixture(NOT_FOUND), 404)
    return {
        "20261119": router.get(f"{SUMMARY_URL}20261119").mock(return_value=issue),
        "20261120": router.get(f"{SUMMARY_URL}20261120").mock(return_value=issue),
        "20261121": router.get(f"{SUMMARY_URL}20261121").mock(return_value=absent),
        "20261108": router.get(f"{SUMMARY_URL}20261108").mock(return_value=absent),
    }


async def seeded_searches() -> SavedSearchStore:
    """An in-memory saved-search store with one gazette search for section 1."""
    searches = SavedSearchStore(None)
    await searches.add(
        SavedSearch(
            owner="local",
            name="seccion-1",
            kind="gazette",
            section="1",
            checked_through=date(2026, 11, 18),
            created_at=datetime(2026, 11, 1, tzinfo=UTC),
        )
    )
    return searches


async def run(
    client: BoeClient,
    kept: Store | None,
    tool: str,
    arguments: dict[str, Any],
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Call one tool in a session of its own at the frozen clock; its structured result."""
    searches = await seeded_searches()
    with frozen_clock(NOW):
        server = create_server(client=client, data_store=kept, store=searches, settings=settings)
        async with Client(server) as mcp:
            result = await mcp.call_tool(tool, arguments)
    await searches.close()
    assert isinstance(result.structured_content, dict)
    return result.structured_content


def calls(routes: dict[str, respx.Route]) -> dict[str, int]:
    """How many requests each day received."""
    return {day: route.call_count for day, route in routes.items()}


# --- reading and filling --------------------------------------------------------------------------


@pytest.mark.parametrize("which", list(CALLS))
async def test_a_tool_fills_the_store_and_a_new_process_reads_it_without_a_request(
    fresh_client: Callable[[], BoeClient], boe: dict[str, respx.Route], which: str
) -> None:
    tool, arguments = CALLS[which]
    kept = MemoryGazetteStore()

    first = await run(fresh_client(), kept, tool, arguments)
    asked = calls(boe)
    second = await run(fresh_client(), kept, tool, arguments)

    assert second == first
    # Past days come from the store; only today (never stored) is asked again, if it was asked.
    again = {day: count - asked[day] for day, count in calls(boe).items()}
    assert again["20261119"] == again["20261120"] == 0
    assert set(kept.days) >= {FRIDAY} and all(day < date(2026, 11, 21) for day in kept.days)


@pytest.mark.parametrize("which", list(CALLS))
async def test_with_a_real_store_a_new_process_reads_what_the_first_one_kept(
    fresh_client: Callable[[], BoeClient], boe: dict[str, respx.Route], tmp_path: Path, which: str
) -> None:
    pytest.importorskip("duckdb")
    tool, arguments = CALLS[which]

    first = await run(fresh_client(), DuckDBStore(tmp_path), tool, arguments)
    asked = calls(boe)
    second = await run(fresh_client(), DuckDBStore(tmp_path), tool, arguments)

    assert second == first
    assert calls(boe)["20261120"] == asked["20261120"]
    days = 1 if which == "get_daily_summary" else 2
    assert (await DuckDBStore(tmp_path).status()).gazette_days == days


async def test_a_settled_404_is_kept_and_a_new_process_does_not_ask_again(
    fresh_client: Callable[[], BoeClient], boe: dict[str, respx.Route]
) -> None:
    kept = MemoryGazetteStore()

    first = await run(fresh_client(), kept, "get_daily_summary", {"date": "2026-11-08"})
    second = await run(fresh_client(), kept, "get_daily_summary", {"date": "2026-11-08"})

    assert second == first
    assert first["published"] is False
    assert boe["20261108"].call_count == 1
    assert kept.days[OLD_SUNDAY].summary is None


def no_duckdb_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Store:
    """A DuckDB store built while ``duckdb`` cannot be imported: it is off."""
    monkeypatch.setitem(sys.modules, "duckdb", None)
    return DuckDBStore(tmp_path)


@pytest.mark.parametrize("kind", ["off", "not-installed", "busy", "raising"])
@pytest.mark.parametrize("which", list(CALLS))
async def test_a_store_that_cannot_help_changes_no_result(
    fresh_client: Callable[[], BoeClient],
    boe: dict[str, respx.Route],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    which: str,
) -> None:
    monkeypatch.setattr(storework, "SHUTDOWN_GRACE", 0.05)
    tool, arguments = CALLS[which]
    without = await run(fresh_client(), None, tool, arguments)
    asked = calls(boe)
    kept: Store = {
        "off": lambda: NullStore(),
        "not-installed": lambda: no_duckdb_store(tmp_path, monkeypatch),
        "busy": BusyGazetteStore,
        "raising": RaisingGazetteStore,
    }[kind]()

    with_store = await run(fresh_client(), kept, tool, arguments)

    assert with_store == without
    assert calls(boe) == {day: 2 * count for day, count in asked.items()}


# --- the forced re-read: the flag and the tool, in both modes -------------------------------------

MODES = {"local": None, "http": Settings(transport="http")}
FORMS = {
    "flag": ("get_daily_summary", {"date": "2026-11-20", "refresh": True}),
    "tool": ("recheck_gazette_day", {"date": "2026-11-20"}),
}


def held_friday(load_fixture: Loader) -> MemoryGazetteStore:
    """A store that holds 2026-11-20 as the recorded day."""
    kept = MemoryGazetteStore()
    kept.seed(FRIDAY, parse_summary(load_fixture(FRIDAY_BODY), FRIDAY))
    return kept


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_replaces_the_stored_day(
    fresh_client: Callable[[], BoeClient],
    router: respx.MockRouter,
    xml_response: Xml,
    load_fixture: Loader,
    mode: str,
    form: str,
) -> None:
    route = router.get(f"{SUMMARY_URL}20261120").mock(
        return_value=xml_response(load_fixture(OTHER_BODY), 200)
    )
    kept = held_friday(load_fixture)
    tool, arguments = FORMS[form]

    result = DailySummaryResult.model_validate(
        await run(fresh_client(), kept, tool, arguments, settings=MODES[mode])
    )

    assert route.call_count == 1
    stored = kept.days[FRIDAY].summary
    assert stored is not None and stored.issues[0].identifier == "BOE-S-2020-163"
    assert result.issues[0].identifier == "BOE-S-2020-163"
    assert result.note is None


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_answered_404_shows_the_stored_day_with_a_note(
    fresh_client: Callable[[], BoeClient],
    router: respx.MockRouter,
    xml_response: Xml,
    load_fixture: Loader,
    mode: str,
    form: str,
) -> None:
    router.get(f"{SUMMARY_URL}20261120").mock(
        return_value=xml_response(load_fixture(NOT_FOUND), 404)
    )
    kept = held_friday(load_fixture)
    before = kept.days[FRIDAY].summary
    tool, arguments = FORMS[form]

    result = DailySummaryResult.model_validate(
        await run(fresh_client(), kept, tool, arguments, settings=MODES[mode])
    )

    assert result.published is True
    assert result.issues[0].identifier == "BOE-S-2026-289"
    assert result.note == (
        "The re-read found no issue, which can be a temporary BOE failure; the copy read "
        "earlier was kept and is shown."
    )
    assert kept.days[FRIDAY].summary == before
    assert kept.writes == []


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_that_fails_is_reported_and_changes_nothing(
    fresh_client: Callable[[], BoeClient],
    router: respx.MockRouter,
    xml_response: Xml,
    load_fixture: Loader,
    mode: str,
    form: str,
) -> None:
    router.get(f"{SUMMARY_URL}20261120").mock(return_value=xml_response(b"<response/>", 503))
    kept = held_friday(load_fixture)
    before = kept.days[FRIDAY]
    tool, arguments = FORMS[form]

    with pytest.raises(ToolError, match="unavailable, retryable"):
        await run(fresh_client(), kept, tool, arguments, settings=MODES[mode])

    assert kept.days[FRIDAY] == before
    assert kept.writes == []


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_bypasses_the_http_cache_with_the_store_off(
    router: respx.MockRouter,
    http: httpx.AsyncClient,
    xml_response: Xml,
    load_fixture: Loader,
    mode: str,
    form: str,
) -> None:
    route = router.get(f"{SUMMARY_URL}20261120").mock(
        side_effect=[
            xml_response(load_fixture(FRIDAY_BODY), 200),
            xml_response(load_fixture(OTHER_BODY), 200),
        ]
    )
    client = BoeClient(
        cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http, max_retries=0
    )
    settings = MODES[mode]
    await run(client, None, "get_daily_summary", {"date": "2026-11-20"}, settings=settings)
    tool, arguments = FORMS[form]

    result = await run(client, None, tool, arguments, settings=settings)
    after = await run(client, None, "get_daily_summary", {"date": "2026-11-20"}, settings=settings)

    assert route.call_count == 2
    assert result["issues"][0]["identifier"] == "BOE-S-2020-163"
    assert after["issues"] == result["issues"]


def reread_of(form: str, day: str) -> tuple[str, dict[str, Any]]:
    """The tool and arguments of the forced re-read of ``day`` in ``form``."""
    tool, arguments = FORMS[form]
    return tool, {**arguments, "date": day}


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_answered_404_keeps_the_issue_the_http_cache_held(
    router: respx.MockRouter,
    http: httpx.AsyncClient,
    xml_response: Xml,
    load_fixture: Loader,
    mode: str,
    form: str,
) -> None:
    route = router.get(f"{SUMMARY_URL}20261120").mock(
        side_effect=[
            xml_response(load_fixture(FRIDAY_BODY), 200),
            xml_response(load_fixture(NOT_FOUND), 404),
        ]
    )
    client = BoeClient(
        cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http, max_retries=0
    )
    settings = MODES[mode]
    # Read once with the store off: the day is in the HTTP cache only.
    first = await run(client, None, "get_daily_summary", {"date": "2026-11-20"}, settings=settings)
    kept = MemoryGazetteStore()
    tool, arguments = reread_of(form, "2026-11-20")

    result = await run(client, kept, tool, arguments, settings=settings)
    after = await run(client, None, "get_daily_summary", {"date": "2026-11-20"}, settings=settings)

    assert route.call_count == 2
    assert result["note"] == (
        "The re-read found no issue, which can be a temporary BOE failure; the copy read "
        "earlier was kept and is shown."
    )
    assert result["issues"] == first["issues"]
    assert kept.days[FRIDAY].summary == parse_summary(load_fixture(FRIDAY_BODY), FRIDAY)
    assert after == first  # the cached issue is still there, and asked nothing


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
@pytest.mark.parametrize(("day", "settled"), [("2026-11-15", False), ("2026-11-08", True)])
async def test_a_reread_answered_404_for_a_day_held_nowhere_counts_as_a_normal_read(
    fresh_client: Callable[[], BoeClient],
    router: respx.MockRouter,
    xml_response: Xml,
    load_fixture: Loader,
    mode: str,
    form: str,
    day: str,
    settled: bool,
) -> None:
    route = router.get(f"{SUMMARY_URL}{day.replace('-', '')}").mock(
        return_value=xml_response(load_fixture(NOT_FOUND), 404)
    )
    kept = MemoryGazetteStore()
    tool, arguments = reread_of(form, day)

    result = await run(fresh_client(), kept, tool, arguments, settings=MODES[mode])
    again = await run(fresh_client(), kept, "get_daily_summary", {"date": day})

    assert result["published"] is False
    assert result["note"] == (
        f"No BOE issue on {day}: no publication that day, or not yet published."
    )
    assert again == result
    if settled:
        # More than a week old: the absence is kept, and a new process asks nothing.
        assert kept.days[date.fromisoformat(day)].summary is None
        assert route.call_count == 1
    else:
        assert kept.days == {}
        assert route.call_count == 2


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_that_finds_an_issue_replaces_a_stored_absence(
    fresh_client: Callable[[], BoeClient],
    boe: dict[str, respx.Route],
    load_fixture: Loader,
    mode: str,
    form: str,
) -> None:
    kept = MemoryGazetteStore()
    kept.seed(FRIDAY, None)
    tool, arguments = reread_of(form, "2026-11-20")

    result = await run(fresh_client(), kept, tool, arguments, settings=MODES[mode])

    assert result["published"] is True
    assert boe["20261120"].call_count == 1
    assert kept.days[FRIDAY].summary == parse_summary(load_fixture(FRIDAY_BODY), FRIDAY)


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_of_today_is_never_stored_and_stays_provisional(
    router: respx.MockRouter,
    http: httpx.AsyncClient,
    xml_response: Xml,
    load_fixture: Loader,
    mode: str,
    form: str,
) -> None:
    route = router.get(f"{SUMMARY_URL}20261121").mock(
        side_effect=[
            xml_response(load_fixture(FRIDAY_BODY), 200),
            xml_response(load_fixture(OTHER_BODY), 200),
        ]
    )
    cache = MemoryCache()
    client = BoeClient(cache=cache, limiter=RateLimiter(min_interval=0), http=http, max_retries=0)
    kept = MemoryGazetteStore()
    tool, arguments = reread_of(form, "2026-11-21")

    result = await run(client, kept, tool, arguments, settings=MODES[mode])
    again = await run(client, kept, "get_daily_summary", {"date": "2026-11-21"})

    assert route.call_count == 1  # the re-read's copy is cached for the hour, under today's key
    assert again["issues"] == result["issues"]
    assert kept.days == {}
    assert kept.writes == []


async def test_refresh_without_a_date_is_an_invalid_argument(
    fresh_client: Callable[[], BoeClient], router: respx.MockRouter
) -> None:
    with pytest.raises(ToolError, match=r"invalid_argument.*refresh needs a date"):
        await run(fresh_client(), None, "get_daily_summary", {"refresh": True})

    assert router.calls.call_count == 0


@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_of_a_day_after_today_is_an_invalid_argument(
    fresh_client: Callable[[], BoeClient], router: respx.MockRouter, form: str
) -> None:
    tool, arguments = FORMS[form]

    with pytest.raises(ToolError, match=r"invalid_argument.*1960-09-01"):
        await run(fresh_client(), MemoryGazetteStore(), tool, {**arguments, "date": "2026-11-22"})

    assert router.calls.call_count == 0


# --- what the model is told -----------------------------------------------------------------------


@pytest.fixture
async def listed(fresh_client: Callable[[], BoeClient]) -> AsyncIterator[dict[str, Tool]]:
    """The tools of a local server."""
    async with Client(create_server(client=fresh_client())) as mcp:
        yield {tool.name: tool for tool in await mcp.list_tools()}


async def test_the_recheck_tool_says_what_it_costs_and_when_to_use_it(
    listed: dict[str, Tool],
) -> None:
    tool = listed["recheck_gazette_day"]

    assert " ".join((tool.description or "").split()) == (
        "Read one day's BOE summary again from the BOE instead of a stored copy; it costs one "
        "BOE request, so use it only when the user doubts a stored day."
    )
    assert tool.title == "Re-read a day of the BOE"
    assert tool.input_schema["required"] == ["date"]
    assert set(tool.input_schema["properties"]) == {"date"}
    assert tool.input_schema["properties"]["date"]["description"] == (
        "Day to re-read, ISO format, e.g. 2020-03-14."
    )
    assert tool.output_schema == listed["get_daily_summary"].output_schema
    assert tool.annotations is not None
    assert (
        tool.annotations.read_only_hint,
        tool.annotations.idempotent_hint,
        tool.annotations.open_world_hint,
    ) == (True, True, True)


async def test_the_refresh_flag_says_what_it_costs_and_when_to_use_it(
    listed: dict[str, Tool],
) -> None:
    refresh = listed["get_daily_summary"].input_schema["properties"]["refresh"]

    assert refresh["description"] == (
        "Read the day again from the BOE instead of a stored copy (one BOE request); only when "
        "the user doubts it."
    )
    assert refresh["default"] is False


@pytest.mark.parametrize("mode", ["local", "http"])
async def test_the_recheck_tool_exists_in_every_mode(
    fresh_client: Callable[[], BoeClient], mode: str
) -> None:
    settings = Settings(transport="stdio" if mode == "local" else "http")
    async with Client(create_server(client=fresh_client(), settings=settings)) as mcp:
        names = {tool.name for tool in await mcp.list_tools()}
        instructions = mcp.instructions or ""

    assert "recheck_gazette_day" in names
    assert "recheck_gazette_day re-reads one day from the BOE" in instructions


# --- a copy the front cache made before midnight is not final -------------------------------------

# 23:59 in Madrid on Friday (winter time), held 70 s by the front cache: a copy of a day that was
# still today when it was made, although it reached us after midnight.
BEFORE_MIDNIGHT = {"Date": "Fri, 20 Nov 2026 22:59:00 GMT", "Age": "70"}


@pytest.mark.parametrize("store_on", [True, False])
@pytest.mark.parametrize("which", list(CALLS))
async def test_a_day_copied_before_midnight_is_not_kept_and_is_read_again(
    router: respx.MockRouter,
    http: httpx.AsyncClient,
    xml_response: Xml,
    load_fixture: Loader,
    which: str,
    store_on: bool,
) -> None:
    routes = {
        "20261119": router.get(f"{SUMMARY_URL}20261119").mock(
            return_value=xml_response(load_fixture(FRIDAY_BODY), 200)
        ),
        "20261120": router.get(f"{SUMMARY_URL}20261120").mock(
            return_value=xml_response(load_fixture(FRIDAY_BODY), 200, BEFORE_MIDNIGHT)
        ),
        "20261121": router.get(f"{SUMMARY_URL}20261121").mock(
            return_value=xml_response(load_fixture(NOT_FOUND), 404)
        ),
    }
    # One client for both calls: neither its HTTP cache nor the store may hold the day as final.
    client = BoeClient(
        cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http, max_retries=0
    )
    kept = MemoryGazetteStore() if store_on else None
    tool, arguments = CALLS[which]

    first = await run(client, kept, tool, arguments)
    asked = calls(routes)
    second = await run(client, kept, tool, arguments)

    assert second == first
    again = {day: count - asked[day] for day, count in calls(routes).items()}
    # Friday is not free on the next call; Thursday, read as final, is.
    assert again["20261120"] == 1
    assert again["20261119"] == 0
    if kept is not None:
        assert FRIDAY not in kept.days
        assert all(write.day != FRIDAY for write in kept.writes)
        if which != "get_daily_summary":
            assert date(2026, 11, 19) in kept.days


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_answered_by_a_copy_made_before_midnight_leaves_the_stored_day(
    fresh_client: Callable[[], BoeClient],
    router: respx.MockRouter,
    xml_response: Xml,
    load_fixture: Loader,
    mode: str,
    form: str,
) -> None:
    route = router.get(f"{SUMMARY_URL}20261120").mock(
        return_value=xml_response(load_fixture(OTHER_BODY), 200, BEFORE_MIDNIGHT)
    )
    kept = held_friday(load_fixture)
    before = kept.days[FRIDAY]
    tool, arguments = FORMS[form]
    client = fresh_client()

    result = DailySummaryResult.model_validate(
        await run(client, kept, tool, arguments, settings=MODES[mode])
    )

    # The fresh answer is shown, but it is not kept as the final copy anywhere.
    assert result.issues[0].identifier == "BOE-S-2020-163"
    assert result.note is None
    assert kept.days[FRIDAY] == before
    assert kept.writes == []
    # A normal read afterwards gets the stored day, without a request.
    after = await run(client, kept, "get_daily_summary", {"date": "2026-11-20"})
    assert after["issues"][0]["identifier"] == "BOE-S-2026-289"
    assert route.call_count == 1


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
async def test_a_reread_made_before_midnight_leaves_the_http_cache_with_the_store_off(
    router: respx.MockRouter,
    http: httpx.AsyncClient,
    xml_response: Xml,
    load_fixture: Loader,
    mode: str,
    form: str,
) -> None:
    route = router.get(f"{SUMMARY_URL}20261120").mock(
        side_effect=[
            xml_response(load_fixture(FRIDAY_BODY), 200),
            xml_response(load_fixture(OTHER_BODY), 200, BEFORE_MIDNIGHT),
        ]
    )
    client = BoeClient(
        cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http, max_retries=0
    )
    settings = MODES[mode]
    first = await run(client, None, "get_daily_summary", {"date": "2026-11-20"}, settings=settings)
    tool, arguments = FORMS[form]

    result = await run(client, None, tool, arguments, settings=settings)
    after = await run(client, None, "get_daily_summary", {"date": "2026-11-20"}, settings=settings)

    assert result["issues"][0]["identifier"] == "BOE-S-2020-163"
    assert after == first  # the final copy read earlier is still the one served
    assert route.call_count == 2
