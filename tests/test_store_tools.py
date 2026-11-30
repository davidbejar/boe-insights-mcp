"""``most_amended_laws`` and ``explore_amendment_chain`` with a real DuckDB store.

Each tool runs on the same recorded responses without a store (``NullStore``) and with a
``DuckDBStore`` in ``tmp_path``, and the results must be equal field by field. A second session
with a new client (an empty HTTP cache: a new process) must then read every stored law from the
store and send no ``/analisis`` request for it. The clock is frozen so that two sessions can be
compared, HTTP is mocked with respx, and every test needs ``duckdb`` (the module skips without it).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client

from boe_insights_mcp import store as store_module
from boe_insights_mcp.cache import MemoryCache
from boe_insights_mcp.client import BASE_URL, BoeClient
from boe_insights_mcp.ratelimit import RateLimiter
from boe_insights_mcp.server import create_server
from boe_insights_mcp.store import DuckDBStore, NullStore, Store
from evals.replay import frozen_clock

duckdb = pytest.importorskip("duckdb")

SEARCH_URL = f"{BASE_URL}legislacion-consolidada"
NOW = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
PAST = {"from_date": "2010-01-01", "to_date": "2025-12-31"}
# The three candidates of ``title="ley"`` over PAST in the recorded sample, each answered with a
# different recorded analysis, so that a store handing back the wrong law's data changes the result.
CANDIDATES = {
    "BOE-A-2011-20659": "analisis_ley40_2015.json",
    "DOGC-f-2019-90528": "analisis_rdl8_2020_BOE-A-2020-3824.json",
    "BOJA-b-2025-90210": "analisis_ley14_2011_BOE-A-2011-9617.json",
}
RDL_8_2020 = "BOE-A-2020-3824"
AMENDED = {
    "BOE-A-2002-8628": "analisis_ley11_2002_BOE-A-2002-8628.json",
    "BOE-A-2003-13471": "analisis_ley19_2003_BOE-A-2003-13471.json",
    "BOE-A-2011-9617": "analisis_ley14_2011_BOE-A-2011-9617.json",
    "BOE-A-2015-2495": "analisis_orden_2015_BOE-A-2015-2495.json",
}
LOCKED = (
    'IO Error: Could not set lock on file "store.duckdb": Conflicting lock is held in python '
    "(PID 1) by user someone. See also https://duckdb.org/docs/current/connect/concurrency"
)

Loader = Callable[[str], bytes]
JsonResponse = Callable[..., httpx.Response]


@pytest.fixture(autouse=True)
def fresh_lane() -> Iterator[None]:
    """Give every test the store's worker line afresh, as ``test_store`` does."""
    store_module._LANE.reset()  # pyright: ignore[reportPrivateUsage]
    yield
    store_module._LANE.reset()  # pyright: ignore[reportPrivateUsage]


@pytest.fixture
def fresh_client(router: respx.MockRouter, http: httpx.AsyncClient) -> Callable[[], BoeClient]:
    """A new client with an empty cache on each call: a new process sharing only the store."""

    def build() -> BoeClient:
        return BoeClient(
            cache=MemoryCache(), limiter=RateLimiter(min_interval=0), http=http, max_retries=0
        )

    return build


async def call(client: BoeClient, store: Store, tool: str, **arguments: Any) -> dict[str, Any]:
    """One session of the server over ``client`` and ``store``; the tool's structured result.

    Leaving the session waits for the store's background writes (within their grace).
    """
    with frozen_clock(NOW):
        async with Client(create_server(client=client, data_store=store)) as mcp:
            result = await mcp.call_tool(tool, arguments)
    assert isinstance(result.structured_content, dict)
    return result.structured_content


def failing_store(directory: Path) -> DuckDBStore:
    """A store whose every open fails."""

    def connect(path: str, read_only: bool) -> Any:
        raise RuntimeError("the disk is on fire")

    return DuckDBStore(directory, connect=connect)


def locked_store(directory: Path) -> DuckDBStore:
    """A store whose file another process keeps locked: every operation runs out of time."""

    def connect(path: str, read_only: bool) -> Any:
        raise duckdb.IOException(LOCKED)

    return DuckDBStore(
        directory, connect=connect, read_max_wait=0.01, write_max_wait=0.01, stuck_margin=0.05
    )


# --- most_amended_laws ----------------------------------------------------------------------------


class Sample:
    """The recorded catalogue, with stamps that a test can move, and one route per analysis."""

    def __init__(
        self, router: respx.MockRouter, json_response: JsonResponse, load_fixture: Loader
    ) -> None:
        self.page = json.loads(load_fixture("search_bulk_sample_selected.json"))
        self.stamps: dict[str, str] = {}
        self.headers: dict[str, str] = {}  # extra response headers of every /analisis answer

        def search(request: httpx.Request) -> httpx.Response:
            records = [
                {**record, "fecha_actualizacion": self.stamps.get(record["identificador"])}
                if record["identificador"] in self.stamps
                else record
                for record in self.page["data"]
            ]
            data = [] if request.url.params.get("limit") == "1" else records
            return json_response(json.dumps({**self.page, "data": data}).encode())

        router.get(SEARCH_URL).mock(side_effect=search)

        def analysis(name: str) -> Callable[[httpx.Request], httpx.Response]:
            return lambda request: json_response(load_fixture(name), headers=self.headers)

        self.routes = {
            law_id: router.get(f"{SEARCH_URL}/id/{law_id}/analisis").mock(
                side_effect=analysis(name)
            )
            for law_id, name in CANDIDATES.items()
        }

    def requests(self) -> dict[str, int]:
        """``/analisis`` requests per candidate so far."""
        return {law_id: route.call_count for law_id, route in self.routes.items()}

    def total(self) -> int:
        """``/analisis`` requests so far."""
        return sum(self.requests().values())


@pytest.fixture
def sample(router: respx.MockRouter, json_response: JsonResponse, load_fixture: Loader) -> Sample:
    return Sample(router, json_response, load_fixture)


async def test_most_amended_laws_is_the_same_with_the_store_and_a_new_process_reads_it(
    fresh_client: Callable[[], BoeClient], sample: Sample, tmp_path: Path
) -> None:
    store = DuckDBStore(tmp_path)

    without = await call(fresh_client(), NullStore(), "most_amended_laws", title="ley", **PAST)
    assert sample.total() == 3
    filling = await call(fresh_client(), store, "most_amended_laws", title="ley", **PAST)
    assert sample.total() == 6
    reading = await call(fresh_client(), store, "most_amended_laws", title="ley", **PAST)

    assert filling == without
    assert reading == without
    assert sample.total() == 6  # the new process sent no /analisis request at all
    assert without["complete"] is True and without["examined"] == 3
    assert len({item["amendments"] for item in without["laws"]}) == 3  # three different counts
    assert (await store.status()).laws_with_analysis == 3


async def test_stored_laws_do_not_count_toward_max_laws(
    fresh_client: Callable[[], BoeClient], sample: Sample, tmp_path: Path
) -> None:
    store = DuckDBStore(tmp_path)
    await call(fresh_client(), store, "most_amended_laws", title="ley", **PAST)
    complete = await call(fresh_client(), NullStore(), "most_amended_laws", title="ley", **PAST)
    before = sample.total()

    without = await call(
        fresh_client(), NullStore(), "most_amended_laws", title="ley", max_laws=1, **PAST
    )
    after_null = sample.total()
    with_store = await call(
        fresh_client(), store, "most_amended_laws", title="ley", max_laws=1, **PAST
    )

    # Without the store one request is the whole budget; with it, every law fits in one call.
    assert after_null - before == 1
    assert (without["examined"], without["complete"]) == (1, False)
    assert sample.total() == after_null
    assert with_store == complete


async def test_a_moved_stamp_refetches_and_restores_exactly_that_law(
    fresh_client: Callable[[], BoeClient], sample: Sample, tmp_path: Path
) -> None:
    store = DuckDBStore(tmp_path)
    await call(fresh_client(), store, "most_amended_laws", title="ley", **PAST)
    before = sample.requests()
    moved = "DOGC-f-2019-90528"
    sample.stamps[moved] = "20261130T104119Z"

    without = await call(fresh_client(), NullStore(), "most_amended_laws", title="ley", **PAST)
    after_null = sample.requests()
    with_store = await call(fresh_client(), store, "most_amended_laws", title="ley", **PAST)

    assert with_store == without
    added = {law_id: sample.requests()[law_id] - after_null[law_id] for law_id in CANDIDATES}
    assert added == {law_id: int(law_id == moved) for law_id in CANDIDATES}
    assert after_null != before  # sanity: the run without the store asked for all three
    new_stamp = datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC)
    old_stamp = datetime(2026, 11, 17, 8, 13, 2, tzinfo=UTC)
    assert await store.read_analysis(moved, new_stamp) is not None
    assert await store.read_analysis(moved, old_stamp) is None


async def test_an_analysis_from_the_http_cache_is_not_stored(
    fresh_client: Callable[[], BoeClient], sample: Sample, tmp_path: Path
) -> None:
    store = DuckDBStore(tmp_path)
    client = fresh_client()
    await call(client, NullStore(), "most_amended_laws", title="ley", **PAST)

    # Same client: every analysis comes from its cache, whose entries carry no fetch time.
    again = await call(client, store, "most_amended_laws", title="ley", **PAST)

    assert again["examined"] == 3
    assert sample.total() == 3
    assert (await store.status()).laws_with_analysis == 0


async def test_an_analysis_a_front_cache_held_is_used_but_not_stored(
    fresh_client: Callable[[], BoeClient], sample: Sample, tmp_path: Path
) -> None:
    store = DuckDBStore(tmp_path)
    without = await call(fresh_client(), NullStore(), "most_amended_laws", title="ley", **PAST)
    sample.headers["Age"] = "52"

    aged = await call(fresh_client(), store, "most_amended_laws", title="ley", **PAST)

    assert aged == without
    assert (await store.status()).laws_with_analysis == 0


@pytest.mark.parametrize("broken", [failing_store, locked_store])
async def test_a_store_that_fails_or_times_out_changes_nothing(
    fresh_client: Callable[[], BoeClient],
    sample: Sample,
    tmp_path: Path,
    broken: Callable[[Path], DuckDBStore],
) -> None:
    # A filled file, so that reads have something to fail on (a missing file is read as empty).
    await call(fresh_client(), DuckDBStore(tmp_path), "most_amended_laws", title="ley", **PAST)
    without = await call(fresh_client(), NullStore(), "most_amended_laws", title="ley", **PAST)
    before = sample.total()

    with_broken = await call(
        fresh_client(), broken(tmp_path), "most_amended_laws", title="ley", **PAST
    )

    assert with_broken == without
    assert sample.total() - before == 3  # nothing came from the store: all three were asked


# --- explore_amendment_chain ---------------------------------------------------------------------


class Chain:
    """RDL 8/2020 and four laws it amended, with a catalogue that may include RDL 8/2020."""

    def __init__(
        self,
        router: respx.MockRouter,
        json_response: JsonResponse,
        xml_response: JsonResponse,
        load_fixture: Loader,
        *,
        root_in_catalogue: bool,
    ) -> None:
        template = json.loads(load_fixture("search_bulk_sample_selected.json"))
        ids = [*AMENDED, *([RDL_8_2020] if root_in_catalogue else [])]
        records = [
            dict(template["data"][0], identificador=law_id, titulo=f"Ley de prueba {n}")
            for n, law_id in enumerate(ids, start=1)
        ]
        page = json.dumps({**template, "data": records}).encode()
        empty = json.dumps({**template, "data": []}).encode()

        def search(request: httpx.Request) -> httpx.Response:
            return json_response(empty if request.url.params.get("limit") == "1" else page)

        router.get(SEARCH_URL).mock(side_effect=search)
        self.routes = {
            law_id: router.get(f"{SEARCH_URL}/id/{law_id}/analisis").mock(
                return_value=json_response(load_fixture(name))
            )
            for law_id, name in {
                RDL_8_2020: "analisis_rdl8_2020_BOE-A-2020-3824.json",
                **AMENDED,
            }.items()
        }
        router.get(url__regex=rf"{SEARCH_URL}/id/[^/]+/analisis").mock(
            return_value=xml_response(load_fixture("error_404_unknown_id.xml"), 404)
        )

    def requests(self) -> dict[str, int]:
        """``/analisis`` requests per law so far."""
        return {law_id: route.call_count for law_id, route in self.routes.items()}


@pytest.fixture
def chain_factory(
    router: respx.MockRouter,
    json_response: JsonResponse,
    xml_response: JsonResponse,
    load_fixture: Loader,
) -> Callable[[bool], Chain]:
    def build(root_in_catalogue: bool) -> Chain:
        return Chain(
            router,
            json_response,
            xml_response,
            load_fixture,
            root_in_catalogue=root_in_catalogue,
        )

    return build


CHAIN = {"law_id": RDL_8_2020, "direction": "amends", "depth": 2}


@pytest.mark.parametrize("root_in_catalogue", [True, False])
async def test_a_chain_is_the_same_with_the_store_and_a_new_process_reads_it(
    fresh_client: Callable[[], BoeClient],
    chain_factory: Callable[[bool], Chain],
    tmp_path: Path,
    root_in_catalogue: bool,
) -> None:
    chain = chain_factory(root_in_catalogue)
    store = DuckDBStore(tmp_path)

    without = await call(fresh_client(), NullStore(), "explore_amendment_chain", **CHAIN)
    filling = await call(fresh_client(), store, "explore_amendment_chain", **CHAIN)
    before = chain.requests()
    reading = await call(fresh_client(), store, "explore_amendment_chain", **CHAIN)

    assert filling == without
    assert reading == without
    assert without["complete"] is True and without["examined"] == 5
    added = {law_id: chain.requests()[law_id] - before[law_id] for law_id in before}
    # A law outside the catalogue has no stamp, so it is neither stored nor read: the root is
    # asked for again when it is not in the catalogue, and nothing else is.
    assert added == {RDL_8_2020: 0 if root_in_catalogue else 1, **{law_id: 0 for law_id in AMENDED}}
    stored = (await store.status()).laws_with_analysis
    assert stored == len(AMENDED) + (1 if root_in_catalogue else 0)


async def test_a_stored_chain_fits_in_one_call_whatever_max_laws(
    fresh_client: Callable[[], BoeClient], chain_factory: Callable[[bool], Chain], tmp_path: Path
) -> None:
    chain_factory(True)
    store = DuckDBStore(tmp_path)
    complete = await call(fresh_client(), store, "explore_amendment_chain", **CHAIN)

    cut = await call(fresh_client(), NullStore(), "explore_amendment_chain", max_laws=2, **CHAIN)
    whole = await call(fresh_client(), store, "explore_amendment_chain", max_laws=2, **CHAIN)

    assert (cut["complete"], cut["examined"]) == (False, 2)
    assert whole == complete


@pytest.mark.parametrize("broken", [failing_store, locked_store])
async def test_a_chain_with_a_store_that_fails_or_times_out_is_unchanged(
    fresh_client: Callable[[], BoeClient],
    chain_factory: Callable[[bool], Chain],
    tmp_path: Path,
    broken: Callable[[Path], DuckDBStore],
) -> None:
    chain = chain_factory(True)
    await call(fresh_client(), DuckDBStore(tmp_path), "explore_amendment_chain", **CHAIN)
    without = await call(fresh_client(), NullStore(), "explore_amendment_chain", **CHAIN)
    before = sum(chain.requests().values())

    with_broken = await call(fresh_client(), broken(tmp_path), "explore_amendment_chain", **CHAIN)

    assert with_broken == without
    assert sum(chain.requests().values()) - before == 5
