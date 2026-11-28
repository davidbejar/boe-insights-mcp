"""Tests of the cassette, the replay transport and the recording transport.

The "real" network is always an ``httpx.MockTransport`` here, so nothing leaves the machine.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from boe_insights_mcp.client import BASE_URL
from evals.replay import (
    CASSETTE_INDEX,
    Cassette,
    RecordingTransport,
    RefusedRequest,
    ReplayTransport,
    RequestLimitReached,
    UnrecordedRequest,
    canonical_url,
    refusal_reason,
)

SEARCH = f"{BASE_URL}legislacion-consolidada"
JSON = "application/json"
XML = "application/xml"


class Upstream:
    """A fake BOE: answers from a table and remembers every request that reached it."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.body = b'{"status":{"code":"200"},"data":"\xc3\xa1\xff\x00"}'

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(
            200, content=self.body, headers={"Content-Type": "application/json;charset=UTF-8"}
        )


def get(url: str, accept: str = JSON) -> httpx.Request:
    """A GET request with an Accept header."""
    return httpx.Request("GET", url, headers={"Accept": accept})


async def send(transport: httpx.AsyncBaseTransport, request: httpx.Request) -> httpx.Response:
    """Send ``request`` through ``transport`` and read the whole body."""
    response = await transport.handle_async_request(request)
    await response.aread()
    return response


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def recorder(tmp_path: Path, upstream: Upstream) -> RecordingTransport:
    return RecordingTransport(httpx.MockTransport(upstream), tmp_path)


def replayer(tmp_path: Path) -> ReplayTransport:
    return ReplayTransport(tmp_path)


async def test_round_trip_gives_identical_bytes_status_and_content_type(
    tmp_path: Path, recorder: RecordingTransport, upstream: Upstream
) -> None:
    request = get(f"{SEARCH}?limit=5")
    original = await send(recorder, request)

    replayed = await send(replayer(tmp_path), request)

    assert replayed.content == original.content == upstream.body  # includes non-UTF-8 bytes
    assert replayed.status_code == 200
    assert replayed.headers["content-type"] == "application/json;charset=UTF-8"


async def test_error_statuses_are_recorded_and_replayed(tmp_path: Path) -> None:
    def not_found(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"<status/>", headers={"Content-Type": XML})

    transport = RecordingTransport(httpx.MockTransport(not_found), tmp_path)
    request = get(f"{SEARCH}/id/BOE-A-1900-99999/metadatos")
    await send(transport, request)

    replayed = await send(replayer(tmp_path), request)

    assert (replayed.status_code, replayed.content) == (404, b"<status/>")
    assert replayed.headers["content-type"] == XML


async def test_transient_failures_are_not_recorded(tmp_path: Path) -> None:
    def busy(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"busy")

    transport = RecordingTransport(httpx.MockTransport(busy), tmp_path)
    response = await send(transport, get(f"{SEARCH}?limit=1"))

    assert response.status_code == 503  # still passed to the client, which may retry
    assert Cassette.load(tmp_path).entries == []


async def test_query_parameter_order_does_not_matter(
    tmp_path: Path, recorder: RecordingTransport
) -> None:
    await send(recorder, get(f"{SEARCH}?offset=0&limit=5&query=%7B%7D"))

    replayed = await send(replayer(tmp_path), get(f"{SEARCH}?query=%7B%7D&limit=5&offset=0"))

    assert replayed.status_code == 200


def test_canonical_url_sorts_parameters_and_normalises_encoding() -> None:
    assert canonical_url(f"{SEARCH}?b=2&a=x+y&a=%20") == f"{SEARCH}?a=%20&a=x%20y&b=2"
    assert canonical_url(SEARCH) == SEARCH


async def test_a_different_accept_header_is_a_different_entry(
    tmp_path: Path, recorder: RecordingTransport, upstream: Upstream
) -> None:
    url = f"{SEARCH}/id/BOE-A-2015-10566/texto/bloque/a1"
    await send(recorder, get(url, XML))

    with pytest.raises(UnrecordedRequest):
        await send(replayer(tmp_path), get(url, JSON))
    await send(recorder, get(url, JSON))
    assert len(Cassette.load(tmp_path).entries) == 2
    assert len(upstream.seen) == 2


async def test_unrecorded_request_raises_and_never_reaches_the_network(
    tmp_path: Path, upstream: Upstream
) -> None:
    transport = replayer(tmp_path)

    with pytest.raises(UnrecordedRequest) as error:
        await send(transport, get(f"{SEARCH}?limit=7"))

    assert "GET" in str(error.value)
    assert f"{SEARCH}?limit=7" in str(error.value)
    assert upstream.seen == []
    assert transport.misses == [f"GET {SEARCH}?limit=7"]


async def test_replay_counts_hits_and_reports_unused_entries(
    tmp_path: Path, recorder: RecordingTransport
) -> None:
    await send(recorder, get(f"{SEARCH}?limit=1"))
    await send(recorder, get(f"{SEARCH}?limit=2"))
    transport = replayer(tmp_path)

    await send(transport, get(f"{SEARCH}?limit=1"))
    await send(transport, get(f"{SEARCH}?limit=1"))

    used, spare = sorted(Cassette.load(tmp_path).entries, key=lambda entry: entry.url)
    assert transport.hits == {used.body_file: 2}
    assert transport.unused() == [spare]


async def test_duplicate_requests_are_stored_once(
    tmp_path: Path, recorder: RecordingTransport
) -> None:
    for _ in range(3):
        await send(recorder, get(f"{SEARCH}?limit=5&offset=0"))
        await send(recorder, get(f"{SEARCH}?offset=0&limit=5"))

    assert len(Cassette.load(tmp_path).entries) == 1
    assert len(list(tmp_path.glob("*.body"))) == 1
    assert recorder.new_recordings == 1


async def test_index_format_and_body_file_names(
    tmp_path: Path, recorder: RecordingTransport, upstream: Upstream
) -> None:
    await send(recorder, get(f"{SEARCH}?limit=5"))

    index = json.loads((tmp_path / CASSETTE_INDEX).read_text("utf-8"))

    assert set(index) == {"recorded_on", "entries"}
    [entry] = index["entries"]
    assert set(entry) == {
        "method",
        "url",
        "accept",
        "status",
        "content_type",
        "body_file",
        "recorded_at",
    }
    assert (entry["method"], entry["accept"], entry["status"]) == ("GET", JSON, 200)
    assert (tmp_path / entry["body_file"]).read_bytes() == upstream.body


@pytest.mark.parametrize(
    "url",
    [
        "https://www.boe.es/diario_boe/xml.php?id=BOE-A-2015-10566",
        "https://www.boe.es/diario_borme/xml.php?id=BORME-A-2026-223-01",
        "https://www.boe.es/buscar/act.php?id=BOE-A-2015-10566",
        "https://www.boe.es/buscar/legislacion.php?campo%5B0%5D=ID",
        "https://www.boe.es/datos/pdfs/BOE/2015/239/BOE-A-2015-10566.pdf",
        f"{BASE_URL}legislacion-consolidada/id/BOE-A-2015-10566.pdf",
        f"{BASE_URL}../../buscar/act.php?id=BOE-A-2015-10566",
        f"{BASE_URL}%2e%2e/%2e%2e/diario_boe/xml.php?id=x",
        "https://www.boe.es/robots.txt",
        "https://www.boe.es/datosabiertos/apix/legislacion-consolidada",
        "http://www.boe.es/datosabiertos/api/legislacion-consolidada",
        "https://boe.es/datosabiertos/api/legislacion-consolidada",
        "https://www.boe.es.evil.example/datosabiertos/api/legislacion-consolidada",
        "https://example.com/datosabiertos/api/legislacion-consolidada",
        "https://www.boe.es:8443/datosabiertos/api/legislacion-consolidada",
    ],
)
async def test_forbidden_urls_are_refused_before_sending(
    recorder: RecordingTransport, upstream: Upstream, url: str
) -> None:
    with pytest.raises(RefusedRequest):
        await send(recorder, get(url))

    assert upstream.seen == []
    assert recorder.requests_sent == 0


async def test_only_get_is_allowed(recorder: RecordingTransport, upstream: Upstream) -> None:
    with pytest.raises(RefusedRequest):
        await send(recorder, httpx.Request("POST", SEARCH, headers={"Accept": JSON}))

    assert upstream.seen == []


def unfiltered(limit: int, offset: int = 0) -> str:
    """The catalogue crawl's request: sorted, no filter, a big page."""
    query = '{"sort":[{"fecha_publicacion":"desc"}]}'
    return str(httpx.URL(SEARCH, params={"limit": limit, "offset": offset, "query": query}))


@pytest.mark.parametrize(
    "url",
    [
        unfiltered(5000),
        unfiltered(5000, offset=5000),
        unfiltered(1000),
        f"{SEARCH}?limit=-1",
        f"{SEARCH}?limit=10000",
        f"{SEARCH}?limit=0",
        f"{SEARCH}?limit=abc",
        f"{SEARCH}?limit=5000",
        f"{SEARCH}?limit=5000&from=20260101&to=20260131",
    ],
)
async def test_the_whole_collection_download_is_refused(
    recorder: RecordingTransport, upstream: Upstream, url: str
) -> None:
    with pytest.raises(RefusedRequest) as error:
        await send(recorder, get(url))

    assert "collection" in str(error.value)
    assert upstream.seen == []


@pytest.mark.parametrize(
    "url",
    [
        SEARCH,
        f"{SEARCH}?limit=100&offset=100",
        # The catalogue's end check and a normal topic selection are small.
        unfiltered(1, offset=12477),
        f"{SEARCH}?limit=5000&query=%7B%22query%22%3A%7B%22query_string%22%3A%7B%22query%22%3A%22materia%40codigo%3A6819%22%7D%7D%7D",
        f"{BASE_URL}datos-auxiliares/materias",
        f"{BASE_URL}boe/sumario/20261120",
        f"{BASE_URL}legislacion-consolidada/id/BOE-A-2015-10566/texto",
    ],
)
def test_ordinary_requests_are_allowed(url: str) -> None:
    assert refusal_reason(get(url)) is None


async def test_the_request_limit_stops_further_requests(tmp_path: Path, upstream: Upstream) -> None:
    transport = RecordingTransport(httpx.MockTransport(upstream), tmp_path, max_requests=2)

    await send(transport, get(f"{SEARCH}?limit=1"))
    await send(transport, get(f"{SEARCH}?limit=2"))
    with pytest.raises(RequestLimitReached):
        await send(transport, get(f"{SEARCH}?limit=3"))

    assert len(upstream.seen) == 2
    assert transport.requests_sent == 2


async def test_refused_requests_do_not_count_towards_the_limit(
    tmp_path: Path, upstream: Upstream
) -> None:
    transport = RecordingTransport(httpx.MockTransport(upstream), tmp_path, max_requests=1)

    with pytest.raises(RefusedRequest):
        await send(transport, get("https://www.boe.es/buscar/act.php?id=x"))
    await send(transport, get(f"{SEARCH}?limit=1"))

    assert transport.requests_sent == 1


async def test_a_repeated_request_still_counts_as_a_request(
    tmp_path: Path, upstream: Upstream
) -> None:
    # The limit protects the BOE, and a repeat is a real request; only the storage dedups.
    transport = RecordingTransport(httpx.MockTransport(upstream), tmp_path, max_requests=2)

    await send(transport, get(f"{SEARCH}?limit=1"))
    await send(transport, get(f"{SEARCH}?limit=1"))
    with pytest.raises(RequestLimitReached):
        await send(transport, get(f"{SEARCH}?limit=1"))


async def test_a_recording_run_extends_an_existing_cassette(
    tmp_path: Path, upstream: Upstream
) -> None:
    first = RecordingTransport(httpx.MockTransport(upstream), tmp_path)
    await send(first, get(f"{SEARCH}?limit=1"))
    second = RecordingTransport(httpx.MockTransport(upstream), tmp_path)
    await send(second, get(f"{SEARCH}?limit=2"))

    assert len(Cassette.load(tmp_path).entries) == 2


def test_refusal_reason_names_the_rule() -> None:
    reason = refusal_reason(get("https://www.boe.es/diario_boe/xml.php?id=x"))

    assert reason is not None
    assert "api-notes" in reason


def test_a_missing_cassette_directory_is_an_empty_cassette(tmp_path: Path) -> None:
    assert ReplayTransport(tmp_path / "nowhere").unused() == []


# The body file name comes from the index, which is a file on disk: it must never leave the folder.


def write_index(directory: Path, body_file: str) -> None:
    """Write a one-entry index naming ``body_file``."""
    entry = {
        "method": "GET",
        "url": f"{SEARCH}?limit=5",
        "accept": JSON,
        "status": 200,
        "content_type": JSON,
        "body_file": body_file,
        "recorded_at": "2026-01-01T00:00:00Z",
    }
    index = {"recorded_on": "2026-01-01", "entries": [entry]}
    (directory / CASSETTE_INDEX).write_text(json.dumps(index), encoding="utf-8")


@pytest.mark.parametrize(
    "name",
    [
        "../outside.txt",
        "../" + "a" * 24 + ".body",
        "/etc/passwd",
        "sub/" + "a" * 24 + ".body",
        "a" * 24 + ".txt",
        "A" * 24 + ".body",
        "abc.body",
        "",
    ],
)
def test_a_body_file_that_is_not_a_recorder_name_is_rejected_on_load(
    tmp_path: Path, name: str
) -> None:
    (tmp_path.parent / "outside.txt").write_text("secret")
    write_index(tmp_path, name)

    with pytest.raises(ValidationError):
        Cassette.load(tmp_path)


async def test_a_replay_never_serves_a_file_outside_the_cassette_directory(
    tmp_path: Path,
) -> None:
    cassette_dir = tmp_path / "cassette"
    cassette_dir.mkdir()
    secret = tmp_path / ("a" * 24 + ".body")
    secret.write_text("secret")
    # A symlink with a valid name that points out of the folder passes the name pattern, so only
    # the resolved-path check can stop it.
    (cassette_dir / ("a" * 24 + ".body")).symlink_to(secret)
    write_index(cassette_dir, "a" * 24 + ".body")

    with pytest.raises(ValueError, match="outside"):
        await send(ReplayTransport(cassette_dir), get(f"{SEARCH}?limit=5"))


def test_the_names_the_recorder_generates_match_the_pattern(tmp_path: Path) -> None:
    from evals.replay import BODY_FILE_PATTERN

    cassette = Cassette(tmp_path, [])
    cassette.add(
        method="GET", url=f"{SEARCH}?limit=5", accept=JSON, status=200, content_type="", body=b"x"
    )

    assert re.fullmatch(BODY_FILE_PATTERN, cassette.entries[0].body_file)


# One date for the whole cassette: the clock of a replay.


async def test_the_first_recording_sets_recorded_on_and_later_ones_keep_it(
    tmp_path: Path, recorder: RecordingTransport
) -> None:
    await send(recorder, get(f"{SEARCH}?limit=5"))
    first = Cassette.load(tmp_path).recorded_on
    index = json.loads((tmp_path / CASSETTE_INDEX).read_text("utf-8"))
    index["recorded_on"] = "2020-06-15"
    (tmp_path / CASSETTE_INDEX).write_text(json.dumps(index), encoding="utf-8")

    await send(
        RecordingTransport(httpx.MockTransport(Upstream()), tmp_path), get(f"{SEARCH}?limit=6")
    )

    assert isinstance(first, date)
    assert Cassette.load(tmp_path).recorded_on == date(2020, 6, 15)


def test_a_cassette_without_an_index_has_no_recorded_on(tmp_path: Path) -> None:
    assert Cassette.load(tmp_path).recorded_on is None


def test_the_cassette_fingerprint_depends_on_the_set_of_body_files_not_their_order(
    tmp_path: Path,
) -> None:
    from evals.replay import Cassette, cassette_fingerprint

    one = Cassette(tmp_path, [])
    for name in ("a", "b"):
        one.add(
            method="GET", url=f"https://x/{name}", accept="", status=200, content_type="", body=b"1"
        )
    reversed_order = Cassette(tmp_path, list(reversed(one.entries)))
    fewer = Cassette(tmp_path, one.entries[:1])

    assert cassette_fingerprint(one) == cassette_fingerprint(reversed_order)
    assert cassette_fingerprint(one) != cassette_fingerprint(fewer)
    assert len(cassette_fingerprint(one)) == 64
    assert cassette_fingerprint(Cassette(tmp_path, [])) == cassette_fingerprint(
        Cassette(tmp_path, [])
    )
