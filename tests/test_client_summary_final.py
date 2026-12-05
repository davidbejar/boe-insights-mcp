"""Tests of when a summary read for a past day counts as final, with respx ``Date``/``Age`` headers.

A cache in front of the BOE can answer with a copy it made a little earlier (api-notes, "Do past
daily summaries change?", headers). A copy of yesterday made before Madrid midnight was made
while that day was still today, so the client must treat it as a copy read as today: kept under
the provisional key for an hour, never as the final copy. The moment the copy was made is the
response's ``Date`` minus its ``Age``; without a readable ``Date`` the start of the caller's
``today`` stands in for it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

import httpx
import pytest
import respx

from boe_insights_mcp.client import (
    BASE_URL,
    SUMMARY_PAST_TTL,
    SUMMARY_TODAY_TTL,
    BoeClient,
)
from boe_insights_mcp.ratelimit import RateLimiter
from tests.conftest import RecordingCache

Loader = Callable[[str], bytes]
Xml = Callable[..., httpx.Response]

# Winter time: Madrid midnight between 20 and 21 November 2026 is 23:00 UTC on the 20th.
WINTER_DAY = date(2026, 11, 20)
WINTER_TODAY = date(2026, 11, 21)
# Summer time: Madrid midnight between 9 and 10 July 2026 is 22:00 UTC on the 9th.
SUMMER_DAY = date(2026, 7, 9)
SUMMER_TODAY = date(2026, 7, 10)


@pytest.fixture
def client(cache: RecordingCache, limiter: RateLimiter, http: httpx.AsyncClient) -> BoeClient:
    return BoeClient(cache=cache, limiter=limiter, http=http, max_retries=0)


@pytest.fixture
def body(load_fixture: Loader) -> bytes:
    return load_fixture("sumario_boe_20261120_trimmed.xml")


def url(day: date) -> str:
    """The summary URL of ``day``."""
    return f"{BASE_URL}boe/sumario/{day:%Y%m%d}"


def headers(when: str | None, age: str | None = None) -> dict[str, str]:
    """Response headers with ``Date`` (an HTTP date, UTC) and ``Age`` when given."""
    found: dict[str, str] = {}
    if when is not None:
        found["Date"] = when
    if age is not None:
        found["Age"] = age
    return found


async def assert_not_final(
    client: BoeClient,
    cache: RecordingCache,
    route: respx.Route,
    day: date,
    today: date,
) -> None:
    """The copy just read is provisional: an hour, not the final key, asked again next time."""
    assert [ttl for _, ttl in cache.sets] == [SUMMARY_TODAY_TTL]
    assert not await client.has_cached_summary(day, today=today)
    # It is the provisional entry, the one a caller for whom the day is still today would read.
    assert await client.has_cached_summary(day, today=day)
    calls = route.call_count
    await client.get_daily_summary(day, today=today)
    assert route.call_count == calls + 1


async def assert_final(
    client: BoeClient,
    cache: RecordingCache,
    route: respx.Route,
    day: date,
    today: date,
) -> None:
    """The copy just read is final: a month under the final key, served without a request."""
    assert [ttl for _, ttl in cache.sets] == [SUMMARY_PAST_TTL]
    assert await client.has_cached_summary(day, today=today)
    calls = route.call_count
    await client.get_daily_summary(day, today=today)
    assert route.call_count == calls


@pytest.mark.parametrize(
    ("day", "today", "when", "age"),
    [
        # 23:59:30 in Madrid, winter time; nothing says it is a cached copy.
        (WINTER_DAY, WINTER_TODAY, "Fri, 20 Nov 2026 22:59:30 GMT", None),
        (WINTER_DAY, WINTER_TODAY, "Fri, 20 Nov 2026 22:59:30 GMT", "0"),
        # Sent 30 s after midnight, but held 60 s by the front cache: made before midnight.
        (WINTER_DAY, WINTER_TODAY, "Fri, 20 Nov 2026 23:00:30 GMT", "60"),
        # 23:59 in Madrid, summer time.
        (SUMMER_DAY, SUMMER_TODAY, "Thu, 09 Jul 2026 21:59:00 GMT", None),
        # 22:30 UTC is 23:30 in Madrid in winter (the summer case below shows it is final then).
        (WINTER_DAY, WINTER_TODAY, "Fri, 20 Nov 2026 22:30:00 GMT", None),
        # ``-0000`` is UTC with no local zone (RFC 5322): read as UTC, not as unreadable.
        (WINTER_DAY, WINTER_TODAY, "Fri, 20 Nov 2026 22:30:00 -0000", None),
    ],
)
async def test_a_copy_made_before_madrid_midnight_is_not_final(
    router: respx.MockRouter,
    client: BoeClient,
    cache: RecordingCache,
    xml_response: Xml,
    body: bytes,
    day: date,
    today: date,
    when: str,
    age: str | None,
) -> None:
    route = router.get(url(day)).mock(return_value=xml_response(body, 200, headers(when, age)))

    fetched = await client.fetch_daily_summary(day, today=today)

    assert fetched.summary is not None
    assert fetched.final is False
    await assert_not_final(client, cache, route, day, today)


@pytest.mark.parametrize(
    ("day", "today", "when", "age"),
    [
        # Exactly Madrid midnight, winter and summer.
        (WINTER_DAY, WINTER_TODAY, "Fri, 20 Nov 2026 23:00:00 GMT", None),
        (SUMMER_DAY, SUMMER_TODAY, "Thu, 09 Jul 2026 22:00:00 GMT", None),
        # Held 30 s by the front cache, made 30 s after midnight.
        (WINTER_DAY, WINTER_TODAY, "Fri, 20 Nov 2026 23:01:00 GMT", "30"),
        # 22:30 UTC is already 00:30 in Madrid in summer.
        (SUMMER_DAY, SUMMER_TODAY, "Thu, 09 Jul 2026 22:30:00 GMT", "0"),
    ],
)
async def test_a_copy_made_after_madrid_midnight_is_final(
    router: respx.MockRouter,
    client: BoeClient,
    cache: RecordingCache,
    xml_response: Xml,
    body: bytes,
    day: date,
    today: date,
    when: str,
    age: str | None,
) -> None:
    route = router.get(url(day)).mock(return_value=xml_response(body, 200, headers(when, age)))

    fetched = await client.fetch_daily_summary(day, today=today)

    assert fetched.summary is not None
    assert fetched.final is True
    await assert_final(client, cache, route, day, today)


# b"\xb2" reaches us as "²" (httpx falls back on latin-1), which passes ``str.isdigit`` but not
# ``int``; the huge one is a number, but would overflow a ``timedelta``.
@pytest.mark.parametrize("age", ["abc", "-5", "1.5", "", b"\xb2", "99999999999999"])
@pytest.mark.parametrize("day", [WINTER_DAY, date(2026, 10, 1)])
async def test_an_unreadable_age_is_never_final(
    router: respx.MockRouter,
    client: BoeClient,
    cache: RecordingCache,
    xml_response: Xml,
    body: bytes,
    age: str | bytes,
    day: date,
) -> None:
    # Nothing proves such a copy fresh, however old the day: the rule is one comparison.
    route = router.get(url(day)).mock(
        return_value=xml_response(body, 200, {"Date": "Sat, 21 Nov 2026 09:00:00 GMT", "Age": age})
    )

    fetched = await client.fetch_daily_summary(day, today=WINTER_TODAY)

    assert fetched.final is False
    await assert_not_final(client, cache, route, day, WINTER_TODAY)


@pytest.mark.parametrize("when", [None, "not a date"])
async def test_without_a_readable_date_a_fresh_copy_of_yesterday_is_final(
    router: respx.MockRouter,
    client: BoeClient,
    cache: RecordingCache,
    xml_response: Xml,
    body: bytes,
    when: str | None,
) -> None:
    # The caller read ``today`` before the request, so the answer came after today began.
    route = router.get(url(WINTER_DAY)).mock(
        return_value=xml_response(body, 200, headers(when, None))
    )

    fetched = await client.fetch_daily_summary(WINTER_DAY, today=WINTER_TODAY)

    assert fetched.final is True
    await assert_final(client, cache, route, WINTER_DAY, WINTER_TODAY)


@pytest.mark.parametrize("when", [None, "not a date"])
async def test_without_a_readable_date_a_held_copy_of_yesterday_is_not_final(
    router: respx.MockRouter,
    client: BoeClient,
    cache: RecordingCache,
    xml_response: Xml,
    body: bytes,
    when: str | None,
) -> None:
    # Received no earlier than today's start, but held 30 s: it may predate midnight.
    route = router.get(url(WINTER_DAY)).mock(
        return_value=xml_response(body, 200, headers(when, "30"))
    )

    fetched = await client.fetch_daily_summary(WINTER_DAY, today=WINTER_TODAY)

    assert fetched.final is False
    await assert_not_final(client, cache, route, WINTER_DAY, WINTER_TODAY)


async def test_without_a_date_a_held_copy_of_an_older_day_is_final(
    router: respx.MockRouter,
    client: BoeClient,
    cache: RecordingCache,
    xml_response: Xml,
    body: bytes,
) -> None:
    older = date(2026, 11, 19)  # two days before WINTER_TODAY
    route = router.get(url(older)).mock(return_value=xml_response(body, 200, headers(None, "107")))

    fetched = await client.fetch_daily_summary(older, today=WINTER_TODAY)

    assert fetched.final is True
    await assert_final(client, cache, route, older, WINTER_TODAY)


async def test_get_daily_summary_returns_a_copy_that_is_not_final_all_the_same(
    router: respx.MockRouter, client: BoeClient, xml_response: Xml, body: bytes
) -> None:
    router.get(url(WINTER_DAY)).mock(
        return_value=xml_response(body, 200, headers("Fri, 20 Nov 2026 22:59:30 GMT"))
    )

    found = await client.get_daily_summary(WINTER_DAY, today=WINTER_TODAY)

    assert found is not None and found.issues[0].identifier == "BOE-S-2026-289"


async def test_a_copy_served_from_the_final_key_is_final(
    router: respx.MockRouter, client: BoeClient, xml_response: Xml, body: bytes
) -> None:
    route = router.get(url(WINTER_DAY)).mock(
        return_value=xml_response(body, 200, headers("Sat, 21 Nov 2026 08:00:00 GMT", "0"))
    )
    await client.get_daily_summary(WINTER_DAY, today=WINTER_TODAY)

    fetched = await client.fetch_daily_summary(WINTER_DAY, today=WINTER_TODAY)

    assert fetched.final is True
    assert route.call_count == 1


async def test_today_is_provisional_whatever_the_headers_say(
    router: respx.MockRouter,
    client: BoeClient,
    cache: RecordingCache,
    xml_response: Xml,
    body: bytes,
) -> None:
    router.get(url(WINTER_TODAY)).mock(
        return_value=xml_response(body, 200, headers("Sat, 21 Nov 2026 09:00:00 GMT", "0"))
    )

    fetched = await client.fetch_daily_summary(WINTER_TODAY, today=WINTER_TODAY)

    assert fetched.summary is not None
    assert fetched.final is False
    assert [ttl for _, ttl in cache.sets] == [SUMMARY_TODAY_TTL]
    assert await client.has_cached_summary(WINTER_TODAY, today=WINTER_TODAY)
    assert not await client.has_cached_summary(WINTER_TODAY, today=date(2026, 11, 22))


def renumbered(body: bytes) -> bytes:
    """The same day as a different body: the issue identifier changed, as a correction would."""
    newer = body.replace(b"BOE-S-2026-289", b"BOE-S-2026-299")
    assert newer != body
    return newer


async def test_a_reread_answered_by_a_copy_made_before_midnight_leaves_the_final_entry(
    router: respx.MockRouter,
    client: BoeClient,
    cache: RecordingCache,
    xml_response: Xml,
    body: bytes,
) -> None:
    route = router.get(url(WINTER_DAY)).mock(
        side_effect=[
            xml_response(body, 200, headers("Sat, 21 Nov 2026 08:00:00 GMT")),
            xml_response(renumbered(body), 200, headers("Fri, 20 Nov 2026 22:59:00 GMT", "90")),
        ]
    )
    first = await client.get_daily_summary(WINTER_DAY, today=WINTER_TODAY)
    cache.sets.clear()

    reread = await client.reread_daily_summary(WINTER_DAY, today=WINTER_TODAY)

    # The fresh answer is handed back, but not as final: only the provisional entry is written.
    assert reread.summary is not None
    assert reread.summary.issues[0].identifier == "BOE-S-2026-299"
    assert reread.final is False
    assert reread.held is None
    assert [ttl for _, ttl in cache.sets] == [SUMMARY_TODAY_TTL]
    assert await client.get_daily_summary(WINTER_DAY, today=WINTER_TODAY) == first
    assert route.call_count == 2


async def test_a_reread_answered_by_a_copy_made_after_midnight_is_final(
    router: respx.MockRouter,
    client: BoeClient,
    cache: RecordingCache,
    xml_response: Xml,
    body: bytes,
) -> None:
    router.get(url(WINTER_DAY)).mock(
        return_value=xml_response(body, 200, headers("Sat, 21 Nov 2026 08:00:00 GMT", "40"))
    )

    reread = await client.reread_daily_summary(WINTER_DAY, today=WINTER_TODAY)

    assert reread.final is True
    assert [ttl for _, ttl in cache.sets] == [SUMMARY_PAST_TTL]
    assert await client.has_cached_summary(WINTER_DAY, today=WINTER_TODAY)


async def test_a_reread_of_today_is_not_final(
    router: respx.MockRouter, client: BoeClient, xml_response: Xml, body: bytes
) -> None:
    router.get(url(WINTER_TODAY)).mock(return_value=xml_response(body, 200))

    reread = await client.reread_daily_summary(WINTER_TODAY, today=WINTER_TODAY)

    assert reread.summary is not None
    assert reread.final is False
