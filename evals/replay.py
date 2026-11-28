"""Record BOE API responses once and replay them later, so evaluation runs never touch the BOE.

An evaluation runs a language model against the server in process. To keep runs deterministic and
free of BOE traffic, the HTTP responses a question needs are recorded once into a *cassette* and
served from it afterwards.

Cassette format: a directory holding ``cassette.json`` (a list of :class:`CassetteEntry`) and one
body file per entry, named from a hash of the canonical request. Bodies are stored byte for byte.
An entry matches on method, canonical URL (query parameters sorted) and the request ``Accept``
header: the BOE selects the format by ``Accept`` (api-notes 9), so the same URL asked for JSON and
for XML are different recordings.

Two ``httpx`` transports plug into the project's own :class:`~boe_insights_mcp.client.BoeClient`:
:class:`ReplayTransport` answers from the cassette and can never reach the network;
:class:`RecordingTransport` wraps a real transport and refuses anything the project must not fetch.
:func:`build_replay_client` and :func:`build_recording_client` assemble the client around them.
``evals.record`` is the command-line front end of the recorder.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode

import httpx
from pydantic import BaseModel, TypeAdapter

from boe_insights_mcp.cache import MemoryCache
from boe_insights_mcp.client import BASE_URL, BoeClient
from boe_insights_mcp.ratelimit import RateLimiter
from boe_insights_mcp.settings import Settings

__all__ = [
    "CASSETTE_INDEX",
    "DEFAULT_CASSETTE_DIR",
    "Cassette",
    "CassetteEntry",
    "RecordingTransport",
    "RefusedRequest",
    "ReplayTransport",
    "RequestLimitReached",
    "UnrecordedRequest",
    "build_recording_client",
    "build_replay_client",
    "canonical_url",
    "refusal_reason",
]

CASSETTE_INDEX = "cassette.json"
DEFAULT_CASSETTE_DIR = Path(__file__).parent / "fixtures"

_API_PATH_PREFIX = "/datosabiertos/api/"
_SEARCH_PATH = f"{_API_PATH_PREFIX}legislacion-consolidada"
# A search page at or above this size without a text or code filter is a bulk download, not a
# lookup (api-notes 1 and "Bulk download": limit=100 is the interactive page, 1000 the bulk one).
_BULK_PAGE = 1000
# The largest page the project's own client ever asks for (``client._MAX_LIMIT``); the BOE would
# honour up to 10 000, and ``limit=-1`` means 10 000 (api-notes 1), 13 MB in 20 s.
_MAX_PAGE = 5000
# Status codes that describe the moment, not the resource: recording one would replay an outage.
_TRANSIENT_STATUSES = frozenset({429, 502, 503, 504})
# Headers that describe how the original body travelled; the replayed body is already decoded.
_BODY_HEADERS = frozenset({"content-encoding", "content-length", "transfer-encoding"})

_ENTRIES = TypeAdapter(list["CassetteEntry"])


class UnrecordedRequest(Exception):
    """A replayed request has no recording; the message names the method and URL.

    Deliberately not an ``httpx.TransportError``: the client would turn that into a retried
    "BOE unavailable" error and hide the missing recording.
    """


class RefusedRequest(Exception):
    """The recorder refused a request before sending it (forbidden URL or whole-collection)."""


class RequestLimitReached(Exception):
    """The recorder's request budget is spent; nothing further is sent."""


class CassetteEntry(BaseModel):
    """One recorded exchange: the request key and where its response body is stored."""

    method: str
    url: str
    """Canonical URL (see :func:`canonical_url`)."""
    accept: str
    """The request ``Accept`` header, ``""`` when absent."""
    status: int
    content_type: str
    """The response ``Content-Type``, ``""`` when absent."""
    body_file: str
    """File name of the body inside the cassette directory."""
    recorded_at: datetime


def canonical_url(url: httpx.URL | str) -> str:
    """The URL with its query parameters sorted, so parameter order never changes a match."""
    parsed = httpx.URL(str(url))
    pairs = sorted(parse_qsl(parsed.query.decode("ascii"), keep_blank_values=True))
    base = f"{parsed.scheme}://{parsed.netloc.decode('ascii')}{parsed.raw_path.decode('ascii').split('?')[0]}"
    return f"{base}?{urlencode(pairs, quote_via=quote)}" if pairs else base


def _key(method: str, url: str, accept: str) -> tuple[str, str, str]:
    """The identity of a request in a cassette."""
    return method.upper(), canonical_url(url), accept.strip()


def _body_file(key: tuple[str, str, str]) -> str:
    """The body file name for ``key``: a hash, so it is stable and never needs escaping."""
    digest = hashlib.sha256("\n".join(key).encode("utf-8")).hexdigest()
    return f"{digest[:24]}.body"


class Cassette:
    """The recordings in one directory: the index in memory, the bodies on disk."""

    def __init__(self, directory: Path, entries: list[CassetteEntry]) -> None:
        """Wrap ``entries`` already read from ``directory``; use :meth:`load` to read them."""
        self.directory = directory
        self.entries = entries
        self._by_key = {_key(entry.method, entry.url, entry.accept): entry for entry in entries}

    @classmethod
    def load(cls, directory: Path) -> Cassette:
        """Read the index of ``directory``; a missing directory or index is an empty cassette."""
        index = directory / CASSETTE_INDEX
        if not index.is_file():
            return cls(directory, [])
        return cls(directory, _ENTRIES.validate_json(index.read_bytes()))

    def find(self, method: str, url: str, accept: str) -> CassetteEntry | None:
        """The entry recorded for this request, or ``None``."""
        return self._by_key.get(_key(method, url, accept))

    def read_body(self, entry: CassetteEntry) -> bytes:
        """The stored bytes of ``entry``'s response body."""
        return (self.directory / entry.body_file).read_bytes()

    def add(
        self,
        *,
        method: str,
        url: str,
        accept: str,
        status: int,
        content_type: str,
        body: bytes,
    ) -> bool:
        """Store a response unless the request is already recorded; return whether it was new.

        The first recording of a request wins: a later response for the same key is dropped, so a
        cassette never changes under a replay that depends on it.
        """
        key = _key(method, url, accept)
        if key in self._by_key:
            return False
        entry = CassetteEntry(
            method=key[0],
            url=key[1],
            accept=key[2],
            status=status,
            content_type=content_type,
            body_file=_body_file(key),
            recorded_at=datetime.now(UTC),
        )
        self.directory.mkdir(parents=True, exist_ok=True)
        # Body first, index second, index through a rename: an interrupted run leaves either the
        # old index or the new one, never an index entry whose body is missing.
        (self.directory / entry.body_file).write_bytes(body)
        self.entries.append(entry)
        self._by_key[key] = entry
        scratch = self.directory / f"{CASSETTE_INDEX}.tmp"
        scratch.write_bytes(_ENTRIES.dump_json(self.entries, indent=2))
        scratch.replace(self.directory / CASSETTE_INDEX)
        return True


def _accept(request: httpx.Request) -> str:
    """The request's ``Accept`` header, ``""`` when it has none."""
    return request.headers.get("accept", "").strip()


class ReplayTransport(httpx.AsyncBaseTransport):
    """Serves requests from a cassette and never from the network."""

    def __init__(self, cassette_dir: Path) -> None:
        """Load the cassette in ``cassette_dir`` (a missing one is empty)."""
        self._cassette = Cassette.load(cassette_dir)
        self.hits: dict[str, int] = {}
        """Number of times each entry was served, by body file name."""
        self.misses: list[str] = []
        """``"METHOD url"`` of every unrecorded request, in order. The server masks the error
        raised for it, so this is where a runner finds out what was missing."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Return the recorded response, or raise :class:`UnrecordedRequest`."""
        entry = self._cassette.find(request.method, str(request.url), _accept(request))
        if entry is None:
            described = f"{request.method} {canonical_url(request.url)}"
            self.misses.append(described)
            raise UnrecordedRequest(
                f"No recording for {described} (Accept: {_accept(request) or 'none'}). "
                "Record it with `python -m evals.record`."
            )
        self.hits[entry.body_file] = self.hits.get(entry.body_file, 0) + 1
        headers = {"Content-Type": entry.content_type} if entry.content_type else {}
        return httpx.Response(
            entry.status, content=self._cassette.read_body(entry), headers=headers
        )

    def unused(self) -> list[CassetteEntry]:
        """The recordings no request has used so far."""
        return [entry for entry in self._cassette.entries if entry.body_file not in self.hits]


def refusal_reason(request: httpx.Request) -> str | None:
    """Why the recorder must not send ``request``, or ``None`` when it may.

    Refused:

    * any method but GET;
    * anything that is not exactly ``https://www.boe.es/datosabiertos/api/...`` (other hosts,
      ``http``, other ports, paths that climb out with ``..``);
    * the pages the owner's standing rule and ``robots.txt`` exclude (api-notes 10): the
      ``xml.php`` item links (``/diario_boe/xml.php``, ``/diario_borme/xml.php``), every
      ``/buscar/`` page, ``/datos/pdfs/`` and any ``.pdf``. The project client has no such guard
      of its own (it only ever builds API URLs), so this mirrors the documented rule;
    * the whole-collection download of the trend tools. They page the catalogue with
      ``limit=5000`` and no filter (api-notes "Bulk download": 3 requests, 16 MB, about 30 s),
      so a search page of 1000 or more without a ``query_string`` filter is refused, as is any
      ``limit`` above 5000, below 1 (``-1`` means 10 000 records, 13 MB) or not a number. A
      selective search (text or subject code) with ``limit=5000`` is a single small page and is
      allowed. Under replay such a tool call fails with :class:`UnrecordedRequest`.
    """
    if request.method != "GET":
        return f"{request.method} is not allowed: the recorder only sends GET"
    url = request.url
    path = unquote(url.path)
    lowered = path.lower()
    if (
        "/xml.php" in lowered
        or "/buscar/" in lowered
        or "/datos/pdfs/" in lowered
        or "/diario_boe/" in lowered
        or "/diario_borme/" in lowered
        or ".pdf" in lowered
    ):
        return (
            "this page is excluded by the standing rule (xml.php item links, /buscar/ pages and "
            "PDFs; robots.txt, api-notes 10)"
        )
    if (
        url.scheme != "https"
        or url.host != "www.boe.es"
        or url.port is not None
        or ".." in path.split("/")
        or not (posixpath.normpath(path) + "/").startswith(_API_PATH_PREFIX)
    ):
        return f"only {BASE_URL} is allowed"
    if posixpath.normpath(path) == _SEARCH_PATH:
        return _whole_collection_reason(url)
    return None


def _whole_collection_reason(url: httpx.URL) -> str | None:
    """Why a search request is a whole-collection download, or ``None`` (see ``refusal_reason``)."""
    params = dict(url.params.multi_items())
    raw_limit = params.get("limit")
    if raw_limit is None:
        return None  # the API's default page of 50
    try:
        limit = int(raw_limit)
    except ValueError:
        return f"limit={raw_limit!r} is not a number, so it could be a whole-collection download"
    if limit < 1 or limit > _MAX_PAGE:
        return f"limit={limit} is a whole-collection download (api-notes 1, 'Bulk download')"
    if limit >= _BULK_PAGE and not _has_filter(params.get("query")):
        return (
            f"limit={limit} without a filter is a whole-collection download "
            "(api-notes 'Bulk download')"
        )
    return None


def _has_filter(raw_query: str | None) -> bool:
    """Whether the ``query`` parameter narrows the search with a ``query_string`` clause."""
    if not raw_query:
        return False
    try:
        document = json.loads(raw_query)
    except ValueError:
        return False
    inner = document.get("query") if isinstance(document, dict) else None
    return isinstance(inner, dict) and "query_string" in inner


class RecordingTransport(httpx.AsyncBaseTransport):
    """Passes allowed requests to a real transport and stores each response in the cassette.

    Refuses (raising :class:`RefusedRequest` before anything is sent) what ``refusal_reason``
    names, and raises :class:`RequestLimitReached` once ``max_requests`` have been sent. A
    repeated request counts towards the limit (it is a real request) but is stored once.
    """

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        cassette_dir: Path,
        *,
        max_requests: int | None = None,
    ) -> None:
        """Wrap ``inner``; ``max_requests`` of ``None`` means no limit."""
        self._inner = inner
        self._cassette = Cassette.load(cassette_dir)
        self._max_requests = max_requests
        self.requests_sent = 0
        """Requests passed to the wrapped transport."""
        self.new_recordings = 0
        """Entries added to the cassette by this transport."""

    @property
    def directory(self) -> Path:
        """The cassette directory."""
        return self._cassette.directory

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Send ``request`` through the wrapped transport and record the response."""
        reason = refusal_reason(request)
        if reason is not None:
            raise RefusedRequest(f"Refused {request.method} {request.url}: {reason}")
        if self._max_requests is not None and self.requests_sent >= self._max_requests:
            raise RequestLimitReached(
                f"Request limit of {self._max_requests} reached; not sending {request.url}"
            )
        self.requests_sent += 1
        response = await self._inner.handle_async_request(request)
        # The body is read here, in full, because it has to be stored; the client then gets an
        # equivalent response built from those bytes.
        body = await response.aread()
        await response.aclose()
        content_type = response.headers.get("content-type", "")
        if response.status_code not in _TRANSIENT_STATUSES and self._cassette.add(
            method=request.method,
            url=str(request.url),
            accept=_accept(request),
            status=response.status_code,
            content_type=content_type,
            body=body,
        ):
            self.new_recordings += 1
        headers = [(k, v) for k, v in response.headers.items() if k.lower() not in _BODY_HEADERS]
        return httpx.Response(response.status_code, headers=headers, content=body)


@asynccontextmanager
async def build_replay_client(
    cassette_dir: Path, *, transport: ReplayTransport | None = None
) -> AsyncIterator[BoeClient]:
    """A :class:`BoeClient` that answers from the cassette in ``cassette_dir`` only.

    Pass ``transport`` to keep a handle on its ``hits`` and ``misses``. The client has an
    in-memory cache and no retries; its HTTP client is closed on exit.
    """
    replay = transport if transport is not None else ReplayTransport(cassette_dir)
    async with httpx.AsyncClient(transport=replay) as http:
        yield BoeClient(
            cache=MemoryCache(),
            # No politeness delay: nothing is sent to the BOE, so there is nobody to be polite to.
            limiter=RateLimiter(min_interval=0),
            http=http,
            max_retries=0,
        )


@asynccontextmanager
async def build_recording_client(
    cassette_dir: Path, *, transport: RecordingTransport | None = None
) -> AsyncIterator[BoeClient]:
    """A :class:`BoeClient` that records what it fetches from the real BOE into the cassette.

    It keeps the project's normal rate limiting (the default ``Settings`` interval and
    concurrency, never the environment's), its identifying User-Agent and retries. The cache is
    in memory, so nothing is written to the user's cache or data directories. Pass ``transport``
    to set a request limit or to read its counters; the default wraps a real transport.
    """
    recorder = (
        transport
        if transport is not None
        else RecordingTransport(httpx.AsyncHTTPTransport(), cassette_dir)
    )
    defaults = Settings(cache_backend="memory")
    async with httpx.AsyncClient(transport=recorder) as http:
        yield BoeClient(
            cache=MemoryCache(),
            limiter=RateLimiter(defaults.min_interval, defaults.max_concurrency),
            http=http,
        )
