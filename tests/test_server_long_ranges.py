"""Tests of the long ranges through the server: what the limits are, and what the refusal says.

With the store on, ``scan_gazette`` takes up to 366 days and ``check_saved_searches`` a ``since``
up to 366 days back; with it off (or without ``duckdb``) the limits stay 31 and 90 days, and the
refusal says that the store would allow more. Only where ``store_settings`` exists (a local server
that builds its own store, called outside an HTTP request) does the refusal name it. The servers
are built from settings under ``tmp_path`` (``conftest`` keeps every platform directory there) or
with an injected client and store; a refused range is refused before any request, and the ranges
that are read are answered by respx.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client
from fastmcp.exceptions import ToolError

from boe_insights_mcp.cache import MemoryCache
from boe_insights_mcp.client import BASE_URL, BoeClient
from boe_insights_mcp.ratelimit import RateLimiter
from boe_insights_mcp.searchstore import SavedSearch, SavedSearchStore
from boe_insights_mcp.server import create_server
from boe_insights_mcp.settings import Settings
from evals.replay import frozen_clock
from tests.gazette_stores import MemoryGazetteStore

from . import auth_support as auth

SUMMARY_URL = f"{BASE_URL}boe/sumario/"
NOW = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)  # a Saturday
TODAY = date(2026, 11, 21)
SCAN_32 = {"words": "ley", "from_date": "2026-01-01", "to_date": "2026-02-01"}
SINCE_91 = {"since": (TODAY - timedelta(days=91)).isoformat()}
SCAN_OFF = "the range may not exceed 31 days (366 with the store on)"
SINCE_OFF = "since may be at most 90 days back (366 with the store on)"
LOCAL_HINT = "; see store_settings)"
Loader = Callable[[str], bytes]
Xml = Callable[..., httpx.Response]


@pytest.fixture
def no_duckdb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``import duckdb`` fail in this process, as on an install without the extra."""
    monkeypatch.setitem(sys.modules, "duckdb", None)


def local_settings(store_dir: Path, **changes: Any) -> Settings:
    """A local (stdio) server's settings: memory cache, the store in ``store_dir``."""
    return Settings(cache_backend="memory", store_dir=store_dir, min_interval=0, **changes)


def http_settings(store_dir: Path, **changes: Any) -> Settings:
    """The same settings served over HTTP."""
    return local_settings(store_dir, transport="http", **changes)


async def refusal(client: Client[Any], tool: str, arguments: dict[str, Any]) -> str:
    """The message of the tool error ``tool`` answers with, at the frozen clock."""
    with frozen_clock(NOW), pytest.raises(ToolError) as refused:
        await client.call_tool(tool, arguments)
    return str(refused.value)


# --- the store off: the old limits, and what the refusal says ------------------------------------


async def test_a_local_server_with_the_store_off_names_store_settings(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    built = create_server(settings=local_settings(tmp_path / "store", store="off"))

    async with Client(built) as client:
        scan = await refusal(client, "scan_gazette", SCAN_32)
        check = await refusal(client, "check_saved_searches", SINCE_91)

    assert "invalid_argument" in scan
    assert scan.endswith(SCAN_OFF.removesuffix(")") + LOCAL_HINT)
    assert check.endswith(SINCE_OFF.removesuffix(")") + LOCAL_HINT)


async def test_a_local_server_without_duckdb_names_store_settings(
    tmp_path: Path, no_duckdb: None, router: respx.MockRouter
) -> None:
    built = create_server(settings=local_settings(tmp_path / "store"))

    async with Client(built) as client:
        scan = await refusal(client, "scan_gazette", SCAN_32)
        check = await refusal(client, "check_saved_searches", SINCE_91)

    assert scan.endswith(SCAN_OFF.removesuffix(")") + LOCAL_HINT)
    assert check.endswith(SINCE_OFF.removesuffix(")") + LOCAL_HINT)


@pytest.mark.parametrize("store", ["off", None], ids=["store off", "duckdb missing"])
async def test_an_open_http_server_does_not_name_a_tool_it_lacks(
    tmp_path: Path,
    store: str | None,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
) -> None:
    if store is None:
        monkeypatch.setitem(sys.modules, "duckdb", None)
    built = create_server(settings=http_settings(tmp_path / "store", store=store))

    async with Client(built) as client:
        scan = await refusal(client, "scan_gazette", SCAN_32)

    assert scan.endswith(SCAN_OFF)
    assert "store_settings" not in scan


async def test_a_signed_in_server_does_not_name_a_tool_it_lacks(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    keys = auth.new_keys()
    settings = http_settings(tmp_path / "store", store="off", allowed_users=("alice",))
    built = create_server(settings=settings, auth=auth.verifier_for(keys))

    async with auth.session(built, settings, auth.token(keys, sub="1001", login="alice")) as client:
        scan = await refusal(client, "scan_gazette", SCAN_32)
        check = await refusal(client, "check_saved_searches", SINCE_91)

    assert scan.endswith(SCAN_OFF)
    assert check.endswith(SINCE_OFF)
    assert "store_settings" not in scan + check


async def test_a_local_server_served_over_http_does_not_name_the_hidden_tool(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    # Built as local, so ``store_settings`` is registered, but the request arrives over HTTP,
    # where the tool is hidden and refuses: the refusal must not point to it.
    store_dir = tmp_path / "store"
    built = create_server(settings=local_settings(store_dir, store="off"))

    async with auth.session(built, http_settings(store_dir, store="off")) as client:
        scan = await refusal(client, "scan_gazette", SCAN_32)

    assert scan.endswith(SCAN_OFF)
    assert "store_settings" not in scan


async def test_a_server_given_its_store_off_does_not_name_store_settings(
    router: respx.MockRouter, http: httpx.AsyncClient
) -> None:
    boe = BoeClient(cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http)

    async with Client(create_server(client=boe)) as client:
        scan = await refusal(client, "scan_gazette", SCAN_32)

    assert scan.endswith(SCAN_OFF)


# --- the store on: the longer limits --------------------------------------------------------------


async def test_with_the_store_on_the_tools_take_366_days_and_refuse_more(
    router: respx.MockRouter, http: httpx.AsyncClient, xml_response: Xml, load_fixture: Loader
) -> None:
    absent = xml_response(load_fixture("error_404_sumario_sunday_20261115.xml"), 404)
    route = router.get(url__startswith=SUMMARY_URL).mock(return_value=absent)
    boe = BoeClient(
        cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http, max_retries=0
    )
    searches = SavedSearchStore(None)
    await searches.add(
        SavedSearch(
            owner="local",
            name="vivienda",
            kind="gazette",
            words="vivienda",
            checked_through=TODAY,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    built = create_server(client=boe, data_store=MemoryGazetteStore(), store=searches)

    with frozen_clock(NOW):
        async with Client(built) as client:
            scanned = await client.call_tool(
                "scan_gazette",
                {"words": "ley", "from_date": "2025-11-21", "to_date": "2026-11-21"},
            )
            scan_requests = route.call_count
            checked = await client.call_tool(
                "check_saved_searches", {"since": (TODAY - timedelta(days=366)).isoformat()}
            )
            scan_refused = await refusal(
                client,
                "scan_gazette",
                {"words": "ley", "from_date": "2025-11-20", "to_date": "2026-11-21"},
            )
            since_refused = await refusal(client, "check_saved_searches", {"since": "2025-11-19"})
    await searches.close()

    assert isinstance(scanned.structured_content, dict)
    assert scanned.structured_content["complete"] is False
    assert scan_requests == 31
    assert isinstance(checked.structured_content, dict)
    assert checked.structured_content["complete"] is False
    assert scan_refused.endswith("the range may not exceed 366 days")
    assert since_refused.endswith("since may be at most 366 days back")
