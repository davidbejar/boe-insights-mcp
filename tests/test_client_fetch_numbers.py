"""Tests of the fetch numbers of ``BoeClient``: which BOE request produced an analysis.

The optional store may keep an analysis only under a law stamp that was seen before the analysis
was requested (api-notes, "Verified after the probe of 2026-11-30"). Wall-clock times would need
the client to read the clock; instead every request the client starts gets the next number, and
an analysis says which request produced it (or that the cache served it). A caller that reads
``fetches_started`` after it has its stamps then knows that a higher number was requested after
them. HTTP is mocked with respx; nothing sleeps.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest
import respx

from boe_insights_mcp.cache import MemoryCache
from boe_insights_mcp.client import BASE_URL, BoeClient, FetchedAnalysis
from boe_insights_mcp.errors import BoeNotFoundError
from boe_insights_mcp.ratelimit import RateLimiter

LAW_ID = "BOE-A-2015-10566"
ANALYSIS_URL = f"{BASE_URL}legislacion-consolidada/id/{LAW_ID}/analisis"

Loader = Callable[[str], bytes]
JsonResponse = Callable[..., httpx.Response]


@pytest.fixture
def cache() -> MemoryCache:
    return MemoryCache()


@pytest.fixture
def client(router: respx.MockRouter, http: httpx.AsyncClient, cache: MemoryCache) -> BoeClient:
    return BoeClient(cache=cache, limiter=RateLimiter(min_interval=0), http=http, max_retries=0)


@pytest.fixture
def analysis_body(load_fixture: Loader) -> bytes:
    return load_fixture("analisis_ley40_2015.json")


async def test_a_new_client_has_started_no_fetch(client: BoeClient) -> None:
    assert client.fetches_started == 0


async def test_a_fresh_analysis_carries_the_number_of_its_request(
    router: respx.MockRouter, client: BoeClient, analysis_body: bytes, json_response: JsonResponse
) -> None:
    router.get(ANALYSIS_URL).mock(return_value=json_response(analysis_body))
    mark = client.fetches_started

    fetched = await client.fetch_law_analysis(LAW_ID)

    assert isinstance(fetched, FetchedAnalysis)
    assert fetched.fetch_number is not None and fetched.fetch_number > mark
    assert client.fetches_started == fetched.fetch_number
    assert len(fetched.analysis.later) == 24


async def test_an_analysis_served_from_the_cache_has_no_number(
    router: respx.MockRouter, client: BoeClient, analysis_body: bytes, json_response: JsonResponse
) -> None:
    route = router.get(ANALYSIS_URL).mock(return_value=json_response(analysis_body))
    first = await client.fetch_law_analysis(LAW_ID)

    again = await client.fetch_law_analysis(LAW_ID)

    # The cache records no time, so nothing says when that copy was requested.
    assert again.fetch_number is None
    assert again.analysis == first.analysis
    assert route.call_count == 1


async def test_get_law_analysis_is_the_same_analysis(
    router: respx.MockRouter, client: BoeClient, analysis_body: bytes, json_response: JsonResponse
) -> None:
    router.get(ANALYSIS_URL).mock(return_value=json_response(analysis_body))

    fetched = await client.fetch_law_analysis(LAW_ID)

    assert await client.get_law_analysis(LAW_ID) == fetched.analysis


async def test_every_request_of_any_kind_takes_a_number(
    router: respx.MockRouter,
    client: BoeClient,
    analysis_body: bytes,
    json_response: JsonResponse,
    load_fixture: Loader,
) -> None:
    router.get(f"{BASE_URL}legislacion-consolidada").mock(
        return_value=json_response(load_fixture("search_empty.json"))
    )
    router.get(ANALYSIS_URL).mock(return_value=json_response(analysis_body))

    await client.search_laws("x")
    fetched = await client.fetch_law_analysis(LAW_ID)

    assert fetched.fetch_number == 2
    assert client.fetches_started == 2


async def test_callers_sharing_one_request_get_its_number_even_if_they_joined_later(
    router: respx.MockRouter, client: BoeClient, analysis_body: bytes, json_response: JsonResponse
) -> None:
    gate = asyncio.Event()
    started = asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        started.set()
        await gate.wait()
        return json_response(analysis_body)

    route = router.get(ANALYSIS_URL).mock(side_effect=slow)
    first = asyncio.create_task(client.fetch_law_analysis(LAW_ID))
    await started.wait()
    # A caller that reads the mark now and then joins the request in flight must learn that
    # the request is older than its mark: what it gets may predate whatever it saw before.
    mark = client.fetches_started
    second = asyncio.create_task(client.fetch_law_analysis(LAW_ID))
    await asyncio.sleep(0)
    gate.set()

    one, two = await asyncio.gather(first, second)

    assert route.call_count == 1
    assert one.fetch_number == two.fetch_number == mark
    assert two.fetch_number is not None and not two.fetch_number > mark


async def test_a_cached_body_that_no_longer_parses_is_fetched_again_with_a_number(
    router: respx.MockRouter,
    client: BoeClient,
    cache: MemoryCache,
    analysis_body: bytes,
    json_response: JsonResponse,
) -> None:
    router.get(ANALYSIS_URL).mock(return_value=json_response(analysis_body))
    await client.fetch_law_analysis(LAW_ID)
    for key in list(cache._entries):  # pyright: ignore[reportPrivateUsage]
        await cache.set(key, b"{not json", 60)

    fetched = await client.fetch_law_analysis(LAW_ID)

    assert fetched.fetch_number == 2


async def test_a_remembered_failure_is_raised_again_without_a_request(
    router: respx.MockRouter,
    client: BoeClient,
    json_response: JsonResponse,
    xml_response: JsonResponse,
    load_fixture: Loader,
) -> None:
    route = router.get(ANALYSIS_URL).mock(
        return_value=xml_response(load_fixture("error_404_unknown_id.xml"), 404)
    )

    with pytest.raises(BoeNotFoundError):
        await client.fetch_law_analysis(LAW_ID)
    with pytest.raises(BoeNotFoundError):
        await client.fetch_law_analysis(LAW_ID)

    assert route.call_count == 1


# --- the front cache's ``Age`` (api-notes 9) -----------------------------------------------------


@pytest.mark.parametrize(
    ("headers", "age", "front_cached"),
    [
        ({}, None, False),
        ({"Age": "0"}, "0", False),
        ({"Age": "107"}, "107", True),
        ({"Age": "a while"}, "a while", True),
        # Not UTF-8, so httpx reads it as latin-1 "²": not a number of seconds, and no crash.
        ({"Age": b"\xb2"}, "\u00b2", True),
    ],
)
async def test_a_fresh_analysis_carries_the_age_of_its_response(
    router: respx.MockRouter,
    client: BoeClient,
    analysis_body: bytes,
    json_response: JsonResponse,
    headers: dict[str, str | bytes],
    age: str | None,
    front_cached: bool,
) -> None:
    router.get(ANALYSIS_URL).mock(return_value=json_response(analysis_body, headers=headers))

    fetched = await client.fetch_law_analysis(LAW_ID)

    assert (fetched.age, fetched.front_cached) == (age, front_cached)


async def test_the_cache_keeps_only_the_body_whatever_the_age(
    router: respx.MockRouter, client: BoeClient, analysis_body: bytes, json_response: JsonResponse
) -> None:
    router.get(ANALYSIS_URL).mock(return_value=json_response(analysis_body, headers={"Age": "9"}))
    first = await client.fetch_law_analysis(LAW_ID)

    again = await client.fetch_law_analysis(LAW_ID)

    assert again.analysis == first.analysis
    assert (again.fetch_number, again.age) == (None, None)
