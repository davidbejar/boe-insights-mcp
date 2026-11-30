"""Tests of how the server wires the optional store (``store``, through ``storework``).

The lifespan picks the store (a ``NullStore`` for an injected client unless a test injects one),
and every catalogue download is handed to it in the background. The tools must answer exactly as
without a store, whether the store works, fails or hangs. HTTP is mocked with respx; the clock is
frozen so that two runs can be compared field by field. Tests that need ``duckdb`` skip without it.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import platformdirs
import pytest
import respx
from fastmcp import Client, FastMCP

from boe_insights_mcp import storework
from boe_insights_mcp.cache import MemoryCache
from boe_insights_mcp.client import BASE_URL, BoeClient
from boe_insights_mcp.models import LawSummary
from boe_insights_mcp.ratelimit import RateLimiter
from boe_insights_mcp.server import _lifespan, create_server  # pyright: ignore[reportPrivateUsage]
from boe_insights_mcp.settings import Settings
from boe_insights_mcp.store import NullStore, Store
from evals.replay import frozen_clock
from tests.test_storework import RecordingStore

SEARCH_URL = f"{BASE_URL}legislacion-consolidada"
NOW = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
PAST = {"from_date": "2010-01-01", "to_date": "2025-12-31"}
# The 8 distinct laws of the recorded sample, in API order (one is listed twice).
SAMPLE_IDS = (
    "DOGC-f-2019-90528",
    "BOJA-b-2025-90210",
    "BOE-A-1934-7924",
    "BOE-A-2026-23892",
    "BOE-A-2026-23272",
    "BOE-A-2011-20659",
    "BOE-A-2026-20822",
    "BOE-A-2026-22008",
)
# The lifespan never looks at the server it is given.
NO_SERVER = cast(FastMCP[Any], None)

Loader = Callable[[str], bytes]
JsonResponse = Callable[..., httpx.Response]


class HangingStore(RecordingStore):
    """Every write waits forever (a hung file system); reads find nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()


class ExplodingStore(RecordingStore):
    """Every operation raises, against the store's own promise."""

    async def replace_catalogue(self, laws: Sequence[LawSummary]) -> bool:
        raise RuntimeError("boom")


@pytest.fixture
def catalogue_route(
    router: respx.MockRouter, json_response: JsonResponse, load_fixture: Loader
) -> respx.Route:
    """Answer every search with the recorded sample, and nothing past its end."""
    sample = json.loads(load_fixture("search_bulk_sample_selected.json"))

    def handler(request: httpx.Request) -> httpx.Response:
        body = {**sample, "data": []} if request.url.params.get("limit") == "1" else sample
        return json_response(json.dumps(body).encode())

    return router.get(SEARCH_URL).mock(side_effect=handler)


@pytest.fixture
def fresh_client(router: respx.MockRouter, http: httpx.AsyncClient) -> Callable[[], BoeClient]:
    """A new client with an empty cache on each call: a new process sharing only the store."""

    def build() -> BoeClient:
        return BoeClient(
            cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http, max_retries=0
        )

    return build


async def run_trend_tools(client: BoeClient, store: Store | None) -> list[dict[str, Any]]:
    """Call two catalogue tools in one session and return their structured results."""
    with frozen_clock(NOW):
        async with Client(create_server(client=client, data_store=store)) as mcp:
            results = []
            for tool, arguments in (
                ("legislation_over_time", PAST),
                ("top_departments", PAST),
            ):
                result = await mcp.call_tool(tool, arguments)
                assert isinstance(result.structured_content, dict)
                results.append(result.structured_content)
    return results


# --- which store the lifespan builds -------------------------------------------------------------


async def test_an_injected_client_gets_the_null_store(
    fresh_client: Callable[[], BoeClient],
) -> None:
    # This is what keeps the evals, which inject their replaying client, off the user's store.
    async with _lifespan(fresh_client(), None, None, False)(NO_SERVER) as context:
        holder = context["data_store"]

        assert isinstance(holder, storework.StoreHolder)
        assert isinstance(holder.current, NullStore)


async def test_an_injected_store_is_used_as_it_is(fresh_client: Callable[[], BoeClient]) -> None:
    store = RecordingStore()

    async with _lifespan(fresh_client(), None, None, False, store)(NO_SERVER) as context:
        assert context["data_store"].current is store


async def test_settings_with_the_store_off_build_the_null_store(tmp_path: Path) -> None:
    settings = Settings(cache_backend="memory", store="off", store_dir=tmp_path / "store")

    async with _lifespan(None, settings, None, False)(NO_SERVER) as context:
        assert isinstance(context["data_store"].current, NullStore)

    assert not (tmp_path / "store").exists()


async def test_settings_with_the_store_on_build_the_duckdb_store_and_create_nothing(
    tmp_path: Path,
) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp.store import DuckDBStore

    settings = Settings(cache_backend="memory", store="on", store_dir=tmp_path / "store")

    async with _lifespan(None, settings, None, False)(NO_SERVER) as context:
        current = context["data_store"].current
        assert isinstance(current, DuckDBStore)
        assert current.path == tmp_path / "store" / "store.duckdb"

    assert not (tmp_path / "store").exists()  # nothing was written, so nothing was created


def test_the_developers_shell_does_not_reach_the_tests() -> None:
    # ``tests/conftest.py`` clears these, and redirects the platform cache folder too.
    for variable in ("BOE_INSIGHTS_STORE", "BOE_INSIGHTS_STORE_DIR", "BOE_INSIGHTS_CACHE_DIR"):
        assert variable not in os.environ
    real_cache = Path(platformdirs.user_cache_dir("boe-insights-mcp"))
    assert Settings().cache_dir != real_cache
    assert Settings.from_env({}).cache_dir != real_cache


def test_tests_never_point_at_the_real_store_directory() -> None:
    # ``tests/conftest.py`` redirects the default; this checks the redirection holds.
    real = Path(platformdirs.user_data_dir("boe-insights-mcp-store"))

    assert Settings().store_dir != real
    assert Settings.from_env({}).store_dir != real


# --- the catalogue table -------------------------------------------------------------------------


async def test_a_catalogue_download_is_handed_to_the_store_once(
    fresh_client: Callable[[], BoeClient], catalogue_route: respx.Route
) -> None:
    store = RecordingStore()

    await run_trend_tools(fresh_client(), store)

    # Two tools, one download, one replacement, in the order of the listing.
    assert store.catalogues == [SAMPLE_IDS]


@pytest.mark.parametrize("store_kind", ["recording", "hanging", "exploding"])
async def test_the_trend_tools_answer_the_same_whatever_the_store_does(
    fresh_client: Callable[[], BoeClient],
    catalogue_route: respx.Route,
    monkeypatch: pytest.MonkeyPatch,
    store_kind: str,
) -> None:
    monkeypatch.setattr(storework, "SHUTDOWN_GRACE", 0.05)
    store = {"recording": RecordingStore, "hanging": HangingStore, "exploding": ExplodingStore}[
        store_kind
    ]()

    without = await run_trend_tools(fresh_client(), None)
    with_store = await asyncio.wait_for(run_trend_tools(fresh_client(), store), timeout=10)

    assert with_store == without


async def test_with_a_real_store_the_catalogue_lands_in_its_table(
    fresh_client: Callable[[], BoeClient], catalogue_route: respx.Route, tmp_path: Path
) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp.store import DuckDBStore

    store = DuckDBStore(tmp_path)

    await run_trend_tools(fresh_client(), store)

    # Closing the session waited for the background write.
    status = await store.status()
    assert status.catalogue_rows == len(SAMPLE_IDS)
    assert status.catalogue_replaced_at == NOW


async def test_a_server_built_from_settings_fills_the_store_in_its_directory(
    catalogue_route: respx.Route, tmp_path: Path
) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp.store import DuckDBStore

    settings = Settings(
        cache_backend="memory", store="on", store_dir=tmp_path / "store", min_interval=0
    )

    with frozen_clock(NOW):
        async with Client(create_server(settings=settings)) as mcp:
            await mcp.call_tool("legislation_over_time", PAST)

    status = await DuckDBStore(tmp_path / "store").status()
    assert status.catalogue_rows == len(SAMPLE_IDS)


# --- what the model is told ----------------------------------------------------------------------


async def test_max_laws_says_it_limits_boe_requests_not_laws_examined(
    fresh_client: Callable[[], BoeClient],
) -> None:
    # Laws from the HTTP cache or the store do not count, so "laws to examine" would be untrue.
    async with Client(create_server(client=fresh_client())) as mcp:
        tools = {tool.name: tool for tool in await mcp.list_tools()}

    for name in ("most_amended_laws", "explore_amendment_chain"):
        description = tools[name].input_schema["properties"]["max_laws"]["description"]
        assert description == "Most laws to fetch from the BOE in this call (one request each)."
