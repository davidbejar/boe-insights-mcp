"""Async client for the BOE open data API.

All network access goes through :class:`BoeClient`, which centralises caching, rate limiting,
retries, error mapping and data normalisation. Responses are cached as raw bodies, and only
after they have parsed and validated.

Two wire formats share one request path: the JSON endpoints and the XML-only block endpoint
(api-notes 6).

Public names: ``BoeClient`` (the endpoint methods), the ``*_TTL`` cache lifetimes,
``ClientStats``, ``FetchedAnalysis``, ``FetchedSummary`` and ``SummaryReread``. Layering:
``legislation`` calls this module; this module composes ``cache`` (raw bodies), ``ratelimit``
(spacing and concurrency) and ``httpx``, parses into the ``models`` types, and takes the Madrid
day boundary from ``clock``. Response quirks that explain the code here
are written up in ``docs/api-notes.md`` (cited below as "api-notes").
"""

from __future__ import annotations

import asyncio
import html
import json
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Literal, Self, TypeVar, get_args
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter

from boe_insights_mcp import __version__
from boe_insights_mcp.cache import Cache, make_key
from boe_insights_mcp.clock import madrid_day_start
from boe_insights_mcp.errors import (
    BoeError,
    BoeNotFoundError,
    BoeQueryError,
    BoeResponseError,
    BoeUnavailableError,
)
from boe_insights_mcp.identifiers import LAW_ID
from boe_insights_mcp.models import (
    Block,
    DailySummary,
    IndexEntry,
    LawAnalysis,
    LawMetadata,
    LawSummary,
    StrippedText,
    as_list,
)
from boe_insights_mcp.ratelimit import RateLimiter
from boe_insights_mcp.summaries import parse_summary
from boe_insights_mcp.textparse import parse_block, parse_full_text

__all__ = [
    "ANALYSIS_FAILURE_TTL",
    "ANALYSIS_TTL",
    "AUXILIARY_TTL",
    "BASE_URL",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_USER_AGENT",
    "FIRST_SUMMARY_DAY",
    "FULL_TEXT_TTL",
    "INITIAL_NOTE_TTL",
    "METADATA_TTL",
    "SEARCH_TTL",
    "SUMMARY_ABSENCE_SETTLED_DAYS",
    "SUMMARY_PAST_TTL",
    "SUMMARY_RECENT_ABSENCE_TTL",
    "SUMMARY_TODAY_TTL",
    "TEXT_BLOCK_TTL",
    "TEXT_BLOCK_VERSIONED_TTL",
    "TEXT_INDEX_TTL",
    "AuxiliaryTable",
    "BoeClient",
    "ClientStats",
    "FetchedAnalysis",
    "FetchedSummary",
    "SummaryReread",
    "absence_is_settled",
]

BASE_URL = "https://www.boe.es/datosabiertos/api/"
DEFAULT_USER_AGENT = (
    f"boe-insights-mcp/{__version__} (+https://github.com/davidbejar/boe-insights-mcp)"
)

# Cache lifetimes in seconds, following the suggestions in api-notes "Implications for the
# client": code tables are static, search results move within the day. The API sends no
# validators (ETag, Last-Modified), so a client-side TTL is the only freshness control
# (api-notes 9).
AUXILIARY_TTL = 7 * 24 * 3600.0
SEARCH_TTL = 30 * 60.0
METADATA_TTL = 6 * 3600.0
ANALYSIS_TTL = 6 * 3600.0
# How long a permanently failing analysis (unknown law, unreadable body) is remembered. Shorter
# than ``ANALYSIS_TTL`` on purpose: a success is known good, whereas a failure may be an API
# problem that the BOE fixes within hours, so it is checked again sooner. An hour still saves
# the repeated requests that matter, such as ``most_amended_laws`` re-trying the same bad laws.
ANALYSIS_FAILURE_TTL = 3600.0
TEXT_INDEX_TTL = 6 * 3600.0
TEXT_BLOCK_TTL = 6 * 3600.0
# A block cannot change without its ``fecha_actualizacion`` in the index changing, and that date
# is part of the cache key, so a block fetched with it can be kept for a long time.
TEXT_BLOCK_VERSIONED_TTL = 30 * 24 * 3600.0
INITIAL_NOTE_TTL = 6 * 3600.0
# The whole-law text (up to 3 MB for the Código Civil) is what the table of contents is built
# from. Like the other per-law data it can change when the law is amended, so it gets the same
# six hours; there is no per-block revision date to key it on.
FULL_TEXT_TTL = 6 * 3600.0
# A daily summary of a past day never changes again, so it is kept for a month once the copy is
# known to be final (made after the day ended in Madrid, see ``_made_after``); today's summary, and
# a copy of a past day that may have been made while it was today, can still gain an issue or be
# corrected, so it only lives an hour. A remembered "no issue" is
# kept for a month only when the day is well in the past: a 404 for a recent day may be a
# transient failure of a real issue (api-notes 8 cannot tell a Sunday from an error), and must not
# hide it for a month.
SUMMARY_PAST_TTL = 30 * 24 * 3600.0
SUMMARY_TODAY_TTL = 3600.0
SUMMARY_RECENT_ABSENCE_TTL = 24 * 3600.0
# Days after which a remembered "no issue" is trusted for ``SUMMARY_PAST_TTL``.
SUMMARY_ABSENCE_SETTLED_DAYS = 7


def absence_is_settled(day: date, today: date) -> bool:
    """Whether ``day`` is old enough for a "no issue" (or a failed read) to be treated as final."""
    return (today - day).days > SUMMARY_ABSENCE_SETTLED_DAYS


# The first day the BOE summary endpoint answers; every earlier date is a 404 (api-notes, fourth
# probe, "Daily summaries").
FIRST_SUMMARY_DAY = date(1960, 9, 1)
# The largest response body accepted. The biggest real one seen is the 763 KB Código Civil index
# (api-notes 6.1); a whole-law ``/texto`` can reach several MB, so the limit is generous. It
# exists so that a hostile or broken server cannot make us hold an unbounded body in memory.
DEFAULT_MAX_RESPONSE_BYTES = 25 * 1024 * 1024

AuxiliaryTable = Literal[
    "materias",
    "ambitos",
    "estados-consolidacion",
    "departamentos",
    "rangos",
    "relaciones-anteriores",
    "relaciones-posteriores",
]

_JSON = "application/json"
# The block endpoint answers HTTP 400 to a JSON ``Accept`` (api-notes 6).
_XML = "application/xml"
# Key of the one entry that is not a response body: when the catalogue pages were downloaded.
_CATALOGUE_STAMP_KEY = "boe-insights-mcp:catalogue-downloaded-at"
# Real block ids contain dots (``a51ter.``, ``arts.1863bisa1873bis.``; api-notes 6.1) so dots are
# allowed, but only these characters: nothing that could end the path segment, start a query or
# fragment, or be decoded into something else. ``.`` and ``..`` alone are refused separately
# because URL normalisation would treat them as path navigation.
_BLOCK_ID = re.compile(r"[A-Za-z0-9_.-]{1,60}")
# The initial note of a law is the block with this id (api-notes, "Initial note").
_NOTE_BLOCK_ID = "no"
# Cached in place of a body to remember that a law has no initial note. It is not XML, so a
# reader that mistook it for a block would fail to parse it and drop it (the stale-body path).
_NO_NOTE = b"boe-insights-mcp: no initial note"
# Cached in place of an analysis that failed permanently, one marker per kind of error so that
# the same kind is raised again. Not JSON, so a reader that mistook one for an analysis would
# fail to parse it and drop it.
_ANALYSIS_NOT_FOUND = b"boe-insights-mcp: analysis not found"
_ANALYSIS_UNREADABLE = b"boe-insights-mcp: analysis unreadable"
# Cached in place of a daily summary to remember that the API answered 404 for a past day (no
# issue was printed: a Sunday, or a date outside the archive). Not XML, so a reader that mistook
# it for a summary would fail to parse it and drop it.
_NO_SUMMARY = b"boe-insights-mcp: no summary that day"
# Retry-After is honoured but capped; the total time budget of one call (``total_timeout``) can
# still cut it short.
_MAX_RETRY_AFTER = 60.0
_JITTER_FRACTION = 0.25
# The largest page ``search_laws`` accepts. The API honours up to 10 000 (api-notes, third probe,
# "Bulk download"), but a 5000-record page is 6.7 MB, a quarter of the response cap, which keeps
# the catalogue crawl well inside it.
_MAX_LIMIT = 5000
_RETRY_AFTER_SECONDS = re.compile(r"[0-9]+")
# A whole number of seconds in ASCII digits, as the ``Age`` header must be.
_DIGITS = re.compile(r"[0-9]+")
# Only the shape ``<status>...<text>MESSAGE</text>`` is read from error bodies (api-notes 2, 9).
_ERROR_TEXT = re.compile(r"<status>.*?<text>([^<]*)</text>", re.DOTALL)
_SERVER_ERROR_CODE = re.compile(r"Code:\s*([0-9]+)")
# "Server error" codes the API uses for a query it cannot parse (bad syntax, unknown field,
# not JSON); the HTTP status is 500 but retrying cannot help.
_QUERY_ERROR_CODES = frozenset({"101", "109"})
_TABLE = TypeAdapter(dict[str, StrippedText])

_T = TypeVar("_T")
# Where a fetched body is cached: its key, its lifetime, and whether it is a final summary.
_Placement = tuple[str, float, bool]


@dataclass(frozen=True)
class ClientStats:
    """Counters of a client's activity."""

    requests_sent: int
    """HTTP requests actually sent, including retries."""
    cache_hits: int
    """Calls answered from the cache."""


@dataclass(frozen=True)
class FetchedAnalysis:
    """A law's analysis and which BOE request produced it (see ``BoeClient.fetch_law_analysis``)."""

    analysis: LawAnalysis
    fetch_number: int | None
    """The number of the request that produced it, comparable with ``fetches_started``;
    ``None`` when the cache served it (a cache entry records no time)."""
    age: str | None = None
    """The response's ``Age`` header as sent; ``None`` when absent or when the cache served it."""

    @property
    def front_cached(self) -> bool:
        """Whether a cache in front of the BOE says it held the response (``Age`` above 0).

        An ``Age`` that is not a whole number of seconds counts as held: nothing proves it fresh.
        """
        return _age_seconds(self.age) != 0


@dataclass(frozen=True)
class FetchedSummary:
    """A day's summary and whether it is final (see ``BoeClient.fetch_daily_summary``)."""

    summary: DailySummary | None
    """The day's summary, or ``None`` when the BOE printed no issue (a 404)."""
    final: bool
    """Whether a summary is the day's final copy: a past day's, made after the day ended in
    Madrid. Only such a copy may be kept for good. Says nothing about a ``None``."""


@dataclass(frozen=True)
class SummaryReread:
    """What a forced re-read of a day found (see ``BoeClient.reread_daily_summary``)."""

    summary: DailySummary | None
    """What the BOE answered now: the day's summary, or ``None`` for a 404."""
    held: DailySummary | None = None
    """After a 404 only: the issue the cache held for the day, which was left in place."""
    final: bool = True
    """Whether ``summary`` is the day's final copy, as in ``FetchedSummary.final``; one that is
    not was cached as provisional only and must not replace a copy kept for good."""


@dataclass(frozen=True)
class _Download:
    """A body as the BOE sent it, with the response's ``Age`` and ``Date`` headers.

    ``final`` is set only for a daily summary: whether the fetch placed it as the day's final copy
    (see ``BoeClient._summary_place``). Each header is ``None`` when absent.
    """

    body: bytes
    age: str | None
    date: str | None = None
    final: bool = False


@dataclass(frozen=True)
class _Origin:
    """Which fetch produced a body: its number, its ``Age`` header and its summary finality."""

    number: int
    age: str | None
    final: bool = False


def _age_seconds(age: str | None) -> int | None:
    """The ``Age`` header in seconds: 0 when absent, ``None`` when not a whole number of seconds."""
    if age is None:
        return 0
    text = age.strip()
    # ASCII digits only: ``str.isdigit`` also accepts "²", which ``int`` refuses, and httpx
    # decodes a header that is not UTF-8 as latin-1, so such a character can arrive.
    return int(text) if _DIGITS.fullmatch(text) else None


def _received_at(date_header: str | None, today: date) -> datetime:
    """When the response was sent, by its ``Date``; the start of ``today`` when that is unreadable.

    ``today`` is the caller's Madrid date, read before the request was sent, so its start in
    Madrid is a moment the response cannot predate: a lower bound that needs no clock.
    """
    if date_header is not None:
        try:
            sent = parsedate_to_datetime(date_header)
        except (TypeError, ValueError, IndexError, OverflowError):
            pass
        else:
            # ``-0000`` gives a naive time; RFC 5322 defines it as UTC with no local zone known.
            return sent if sent.tzinfo is not None else sent.replace(tzinfo=UTC)
    return madrid_day_start(today)


def _made_after(day: date, today: date, download: _Download) -> bool:
    """Whether the copy in ``download`` was provably made after ``day`` ended in Madrid.

    The copy was made at its ``Date`` minus its ``Age`` (an absent ``Age`` is 0); an ``Age`` that
    is not a whole number of seconds proves nothing, so such a copy is never final.
    """
    # Why this test (api-notes, "Daily summaries"): a cache in front of the BOE answers with a
    # copy it made earlier (``Age`` up to 107 s seen), so yesterday's summary asked for just after
    # midnight can be a copy made while that day was still today, before the BOE had finished it.
    # Why ``Date`` minus ``Age``: the front cache seen keeps the origin's ``Date`` (``Date`` plus
    # ``Age`` fell inside the probe's window, api-notes probe of 2026-12-05, headers), so ``Date``
    # alone is already when the copy was made and subtracting ``Age`` again errs early by at most
    # ``Age``. That is deliberate: it costs one more read of a copy made in the first minutes
    # after midnight, and stays right for a cache that would rewrite ``Date`` to the serving time.
    # Why no clock: the client never reads it (see ``get_daily_summary``); ``Date`` is the
    # server's, and ``_received_at`` falls back on ``today``.
    seconds = _age_seconds(download.age)
    if seconds is None or day >= today:
        return False
    # Compared in seconds rather than by subtracting a ``timedelta`` of ``Age``: an absurd ``Age``
    # would overflow one, and must simply fail the test.
    after_end = _received_at(download.date, today) - madrid_day_start(day + timedelta(days=1))
    return after_end.total_seconds() >= seconds


@dataclass
class _Flight:
    """One in-flight network fetch shared by every concurrent caller of the same cache key.

    ``waiters`` counts the callers currently awaiting ``task``; it decides when the task may be
    cancelled (see ``BoeClient._fetch_shared``). ``number`` is the fetch's place in the order in
    which this client started fetches (see ``BoeClient.fetches_started``).
    """

    task: asyncio.Task[_Download]
    number: int
    waiters: int = 0


def _unwrap_envelope(body: bytes) -> object:
    """Return the ``data`` of a ``{"status": ..., "data": ...}`` response body.

    Raises ``ValueError`` (which includes JSON decoding errors) if the envelope is missing.
    """
    envelope = json.loads(body)
    if not isinstance(envelope, dict) or "status" not in envelope or "data" not in envelope:
        raise ValueError("response lacks the status/data envelope")
    return envelope["data"]


def _first_record(data: object) -> object:
    """Return the single record of a ``data`` that is a one-element list or a bare object."""
    records = as_list(data)
    if not records:
        raise ValueError("response contains no record")
    return records[0]


def _from_envelope(build: Callable[[object], _T]) -> Callable[[bytes], _T]:
    """Adapt a builder of ``data`` into a builder of a JSON response body."""
    return lambda body: build(_unwrap_envelope(body))


def _parse(body: bytes, build: Callable[[bytes], _T]) -> _T:
    """Build a result from ``body``; any failure becomes a ``BoeResponseError``."""
    try:
        return build(body)
    except ValueError as error:  # includes JSON, XML and pydantic validation errors
        raise BoeResponseError(
            f"BOE returned a response that could not be parsed ({type(error).__name__})",
            status=200,
        ) from error


def _build_summaries(data: object) -> list[LawSummary]:
    """Build the search hits; ``as_list`` turns the API's ``""`` (no hits) into ``[]``."""
    return [LawSummary.model_validate(hit) for hit in as_list(data)]


def _build_metadata(data: object) -> LawMetadata:
    """Build the metadata of one law from the one-record ``data``."""
    return LawMetadata.model_validate(_first_record(data))


def _build_analysis(data: object) -> LawAnalysis:
    """Build the analysis of one law from the one-record ``data``."""
    return LawAnalysis.model_validate(_first_record(data))


def _build_table(data: object) -> dict[str, str]:
    """Validate an auxiliary table: an object mapping code to text (api-notes 7)."""
    return _TABLE.validate_python(data)


def _build_index(data: object) -> list[IndexEntry]:
    """Build the block index from ``data``, which holds the block list in any collapsed shape."""
    # ``data`` is ``[{"bloque": [...]}]``, but a one-element list collapses to an object and a
    # one-block index to a bare entry, so each layer goes through ``as_list`` (api-notes 6).
    entries: list[IndexEntry] = []
    for holder in as_list(data):
        if not isinstance(holder, dict):
            raise ValueError("index record is not an object")
        entries.extend(IndexEntry.model_validate(entry) for entry in as_list(holder.get("bloque")))
    return entries


def _api_message(body: bytes) -> str | None:
    """Extract the ``<text>`` of the XML error envelope the API sends even for JSON requests.

    Only that one field is read, with a regular expression rather than an XML parser, so a
    hostile or malformed body (entity declarations, deep nesting) is never interpreted.
    Returns ``None`` when there is no text.
    """
    # The body comes from a remote server we do not control, and the envelope is always the same
    # small shape (api-notes 2, "Errors"), so a regex is enough and avoids parser attack
    # surface such as entity expansion. ``errors="replace"`` keeps a bad byte from raising while
    # we are already handling a failure.
    match = _ERROR_TEXT.search(body.decode("utf-8", errors="replace"))
    if match is None:
        return None
    return html.unescape(match.group(1)).strip() or None


def _is_query_error(message: str | None) -> bool:
    """Whether an HTTP 500 message carries one of the codes that mean an invalid query."""
    # The API answers a malformed query with HTTP 500 ``Server error - Code: 101`` (or 109 for a
    # non-JSON ``query``) instead of a 4xx (api-notes 2). The status alone cannot tell that from
    # a real outage, so the code is parsed out of the message text. Retrying cannot fix it.
    match = _SERVER_ERROR_CODE.search(message or "")
    return match is not None and match.group(1) in _QUERY_ERROR_CODES


def _error_for(response: httpx.Response, body: bytes) -> BoeError:
    """Map a non-200 response and its body to the error describing it (check ``retryable``)."""
    # 429 is mapped defensively: it was never seen (api-notes 9), but it plainly means "slow
    # down" and so is retryable like a 5xx. Anything else (3xx, other 4xx) is not retried.
    status = response.status_code
    message = _api_message(body)
    error_class: type[BoeError]
    if status == 404:
        error_class, summary = BoeNotFoundError, "BOE resource not found"
    elif status == 400 or (status == 500 and _is_query_error(message)):
        error_class, summary = BoeQueryError, "BOE rejected the query"
    elif status == 429 or status >= 500:
        error_class, summary = BoeUnavailableError, "BOE is unavailable"
    else:
        error_class, summary = BoeResponseError, "Unexpected response from BOE"
    detail = f": {message}" if message else ""
    return error_class(f"{summary} (HTTP {status}){detail}", status=status, api_message=message)


def _retry_after(response: httpx.Response) -> float | None:
    """Return a numeric ``Retry-After`` in seconds, capped; ``None`` if absent or not a number.

    The HTTP-date form of the header is deliberately not parsed; it is treated as absent.
    """
    value = response.headers.get("Retry-After", "").strip()
    if not _RETRY_AFTER_SECONDS.fullmatch(value):
        return None
    return min(float(value), _MAX_RETRY_AFTER)


def _checked_block_id(block_id: str) -> str:
    """Return ``block_id`` if it is a safe single path segment, else raise ``ValueError``."""
    if not _BLOCK_ID.fullmatch(block_id) or block_id in {".", ".."}:
        raise ValueError(f"invalid block identifier: {block_id!r}")
    return block_id


def _checked_law_id(law_id: str) -> str:
    """Return ``law_id`` if it is well formed; this also keeps it from altering the URL path."""
    if not LAW_ID.fullmatch(law_id):
        raise ValueError(f"invalid law identifier: {law_id!r}")
    return law_id


class BoeClient:
    """Cached, rate-limited, retrying client for the BOE consolidated legislation API."""

    def __init__(
        self,
        *,
        cache: Cache,
        limiter: RateLimiter,
        http: httpx.AsyncClient | None = None,
        base_url: str = BASE_URL,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 20.0,
        total_timeout: float = 45.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.monotonic,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        """Create a client.

        ``cache`` and ``limiter`` are shared, caller-owned objects. The remaining keyword
        arguments exist mostly so tests can inject fake time (``sleep``, ``jitter``, ``clock``).

        An injected ``http`` client is left open by :meth:`aclose`; otherwise the client owns
        one. A failed request is retried up to ``max_retries`` times, waiting
        ``backoff_base * 2**attempt`` seconds plus up to a quarter of ``backoff_base`` of
        jitter, or the server's ``Retry-After`` when it gives one. ``timeout`` limits one
        attempt; ``total_timeout`` limits the whole call, retries and waits included, measured
        with the monotonic ``clock``: no attempt or wait that cannot finish inside it is
        started, and the call then fails with ``BoeUnavailableError``. A response body larger than
        ``max_response_bytes`` fails with ``BoeResponseError`` (not retried, not cached).
        """
        self._cache = cache
        self._limiter = limiter
        self._owns_http = http is None
        self._http = http if http is not None else httpx.AsyncClient()
        self._base_url = base_url if base_url.endswith("/") else f"{base_url}/"
        self._user_agent = user_agent
        self._timeout = timeout
        self._total_timeout = total_timeout
        self._clock = clock
        self._max_response_bytes = max_response_bytes
        # cache key -> fetch currently in flight; entries exist only while the fetch runs.
        self._flights: dict[str, _Flight] = {}
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._sleep = sleep
        self._jitter = jitter
        self._requests_sent = 0
        self._cache_hits = 0
        self._fetches_started = 0

    async def search_laws(
        self,
        query: str | None = None,
        *,
        offset: int = 0,
        limit: int = 50,
        ttl: float | None = None,
    ) -> list[LawSummary]:
        """Search consolidated legislation; ``query`` comes from ``build_search_query``.

        ``ttl`` overrides how long the response stays cached (default ``SEARCH_TTL``); the
        catalogue download uses it to keep its large pages for a day.
        """
        if not 1 <= limit <= _MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {_MAX_LIMIT}")
        if offset < 0:
            raise ValueError("offset must not be negative")
        params: dict[str, str | int] = {"limit": limit, "offset": offset}
        if query is not None:
            params["query"] = query
        return await self._get(
            "legislacion-consolidada",
            params,
            SEARCH_TTL if ttl is None else ttl,
            _from_envelope(_build_summaries),
        )

    async def get_law_metadata(self, law_id: str) -> LawMetadata:
        """Return the metadata of one law, e.g. ``BOE-A-2015-10566``."""
        path = f"legislacion-consolidada/id/{_checked_law_id(law_id)}/metadatos"
        return await self._get(path, None, METADATA_TTL, _from_envelope(_build_metadata))

    async def get_law_analysis(self, law_id: str) -> LawAnalysis:
        """Return the subjects and amendment references of one law.

        A permanent failure (``BoeNotFoundError``, ``BoeResponseError``) is remembered for
        ``ANALYSIS_FAILURE_TTL`` and raised again without a request.
        """
        return (await self.fetch_law_analysis(law_id)).analysis

    async def fetch_law_analysis(self, law_id: str) -> FetchedAnalysis:
        """:meth:`get_law_analysis`, saying which request produced the analysis.

        The number is that of the request, which may have been started by another caller
        before this one joined it; ``None`` when the cache answered. Raises as
        :meth:`get_law_analysis`.
        """
        # Why the number: the optional store keeps an analysis under a law stamp, and may only
        # use a stamp seen before the analysis was requested (api-notes, "Verified after the
        # probe of 2026-11-30", "Design reading"). A caller that reads ``fetches_started`` after
        # it has its stamps knows that a higher number was requested after them. A count rather
        # than a time, because the client never reads the wall clock (the use cases own it).
        path = f"legislacion-consolidada/id/{_checked_law_id(law_id)}/analisis"
        key = self._cache_key(path, None, _JSON, None)
        cached = await self._cache.get(key)
        # The marker lives under the key the analysis itself would use, like ``_NO_NOTE``.
        if cached == _ANALYSIS_NOT_FOUND:
            self._cache_hits += 1
            raise BoeNotFoundError("The law has no analysis (remembered from an earlier request)")
        if cached == _ANALYSIS_UNREADABLE:
            self._cache_hits += 1
            raise BoeResponseError(
                "The analysis could not be read (remembered from an earlier request)"
            )
        try:
            analysis, origin = await self._resolve_numbered(
                cached,
                key,
                f"{self._base_url}{path}",
                None,
                ANALYSIS_TTL,
                _from_envelope(_build_analysis),
                _JSON,
            )
        except (BoeNotFoundError, BoeResponseError) as error:
            # Only permanent failures: they would come out the same on the next call, so asking
            # again just spends the request budget (``most_amended_laws`` would retry every bad
            # law on every call). A retryable failure (``BoeUnavailableError``) says nothing
            # about the law and must be tried again at once, so it is not stored.
            marker = (
                _ANALYSIS_NOT_FOUND if isinstance(error, BoeNotFoundError) else _ANALYSIS_UNREADABLE
            )
            await self._cache.set(key, marker, ANALYSIS_FAILURE_TTL)
            raise
        if origin is None:
            return FetchedAnalysis(analysis=analysis, fetch_number=None)
        return FetchedAnalysis(analysis=analysis, fetch_number=origin.number, age=origin.age)

    async def read_catalogue_stamp(self) -> datetime | None:
        """When the cached catalogue pages were downloaded, or ``None`` when no stamp is cached.

        The catalogue store writes the stamp with :meth:`write_catalogue_stamp` after a
        download, so that a restarted process can tell cached pages from fresh ones.
        """
        raw = await self._cache.get(_CATALOGUE_STAMP_KEY)
        if raw is None:
            return None
        try:
            stamp = datetime.fromisoformat(raw.decode("ascii"))
        except (UnicodeDecodeError, ValueError):
            return None  # a damaged entry is the same as no entry
        return stamp if stamp.tzinfo is not None else None

    async def write_catalogue_stamp(self, when: datetime, ttl: float) -> None:
        """Cache the time of a catalogue download for ``ttl`` seconds."""
        await self._cache.set(_CATALOGUE_STAMP_KEY, when.isoformat().encode("ascii"), ttl)

    async def has_cached_analysis(self, law_id: str) -> bool:
        """Whether the analysis of ``law_id`` is in the cache right now; sends no request.

        ``most_amended_laws`` uses it to let already-cached analyses through for free. A
        remembered permanent failure counts as cached: the answer is known without a request.
        """
        # Only presence is checked, not that the body still parses: if a stale body is found
        # later, ``get_law_analysis`` drops it and refetches, which is a rare, harmless miss.
        path = f"legislacion-consolidada/id/{_checked_law_id(law_id)}/analisis"
        return await self._cache.get(self._cache_key(path, None, _JSON, None)) is not None

    async def has_cached_metadata(self, law_id: str) -> bool:
        """Whether the metadata of ``law_id`` is in the cache right now; sends no request.

        ``saved_searches`` uses it to read an already-cached stamp after its time budget is
        spent, as ``has_cached_analysis`` does for analyses. Only presence is checked.
        """
        path = f"legislacion-consolidada/id/{_checked_law_id(law_id)}/metadatos"
        return await self._cache.get(self._cache_key(path, None, _JSON, None)) is not None

    async def get_text_index(self, law_id: str) -> list[IndexEntry]:
        """Return the block index of one law's text, in document order."""
        path = f"legislacion-consolidada/id/{_checked_law_id(law_id)}/texto/indice"
        return await self._get(path, None, TEXT_INDEX_TTL, _from_envelope(_build_index))

    async def get_text_block(
        self, law_id: str, block_id: str, *, updated_on: date | None = None
    ) -> Block:
        """Return one block of a law's text with all its versions.

        ``updated_on`` is the block's ``fecha_actualizacion`` from the index. It never goes to
        the API; it only makes the cache entry specific to that revision and long-lived.
        """
        path = self._block_path(law_id, block_id)
        return await self._get(
            path,
            None,
            TEXT_BLOCK_TTL if updated_on is None else TEXT_BLOCK_VERSIONED_TTL,
            parse_block,
            accept=_XML,
            revision=updated_on,
        )

    async def get_full_text(self, law_id: str) -> list[Block]:
        """Return every block of a law's text with all its versions, in document order.

        One request for the whole law (``/texto``), which is the only place that carries the
        heading texts (api-notes, third probe, "Text structure"). The response can be several
        MB, so it counts against the response size cap like every other call.
        """
        path = f"legislacion-consolidada/id/{_checked_law_id(law_id)}/texto"
        return await self._get(path, None, FULL_TEXT_TTL, parse_full_text, accept=_XML)

    async def get_daily_summary(self, day: date, *, today: date) -> DailySummary | None:
        """Return everything the BOE printed on ``day``, or ``None`` when it printed no issue.

        ``today`` is the current Madrid date, passed in by the caller. ``None`` means the API
        answered 404: no issue that day (most Sundays), or not yet published. Raises
        ``ValueError`` before any request when ``day`` is before ``FIRST_SUMMARY_DAY`` or after
        ``today``; other errors are the usual ``BoeError`` subclasses.
        """
        return (await self.fetch_daily_summary(day, today=today)).summary

    async def fetch_daily_summary(self, day: date, *, today: date) -> FetchedSummary:
        """:meth:`get_daily_summary`, saying whether the summary is the day's final copy.

        A summary served from the cache for a past day is final (only a final copy is cached
        under that key); a fetched one is final when it was made after the day ended in Madrid.
        Today's never is. Raises as :meth:`get_daily_summary`.
        """
        self._check_summary_day(day, today)
        # Why ``today`` is a parameter: the client never reads the clock (the use cases own it,
        # which is how tests fix time), and the cache lifetime below depends on the answer.
        path = f"boe/sumario/{day:%Y%m%d}"
        key = self._summary_key(day, today)
        cached = await self._cache.get(key)
        if cached == _NO_SUMMARY:
            self._cache_hits += 1
            return FetchedSummary(None, final=False)
        # Why the two lifetimes: a day before today is final, so both the summary and the
        # remembered 404 can live a month. Today's issue is still being completed and may appear
        # after our first look, so its summary lives an hour and its 404 is not remembered at all.
        # Why a provisional key for today: a copy read at 23:30 would otherwise still be cached at
        # 00:15, when the day is past, and be taken as the final one, losing whatever the BOE
        # added in between (api-notes, summaries). A past day is never served a provisional entry,
        # and a copy of a past day that the front cache made before midnight is put under the
        # provisional key for the same reason (``_summary_place``).
        try:
            summary, origin = await self._resolve_numbered(
                cached,
                key,
                f"{self._base_url}{path}",
                None,
                SUMMARY_PAST_TTL if day < today else SUMMARY_TODAY_TTL,
                lambda body: parse_summary(body, day),
                _XML,
                place=self._summary_place(day, today),
            )
        except BoeNotFoundError:
            await self._remember_absence(key, day, today)
            return FetchedSummary(None, final=False)
        if origin is None:
            return FetchedSummary(summary, final=day < today)
        return FetchedSummary(summary, final=origin.final)

    async def reread_daily_summary(self, day: date, *, today: date) -> SummaryReread:
        """Ask the BOE for ``day``'s summary again, whatever the cache holds: one fetch.

        A summary that comes back replaces the cache entry, under the same key and lifetime as
        :meth:`get_daily_summary` would use (today's provisional hour included); a past day's copy
        that is not final is only put under the provisional key and comes back with ``final``
        false, leaving the final entry as it was. A 404 writes
        nothing: the issue the cache held, if any, stays and is handed back as ``held``, and
        whether to remember the absence is the caller's decision (:meth:`remember_no_summary`).
        Raises ``ValueError`` before any request for a day out of range, and the usual
        ``BoeError`` subclasses otherwise, leaving the cache as it was.
        """
        # Why the caller decides about the absence: it may hold the day as issued somewhere the
        # client cannot see (the optional store). Remembering "no issue" here would then put a
        # marker in front of that issue, and a 404 cannot be told from a temporary failure
        # (api-notes, fourth probe), so nothing read as issued is ever overwritten by one.
        self._check_summary_day(day, today)
        key = self._summary_key(day, today)

        def build(body: bytes) -> DailySummary:
            """``day``'s summary from a body (raises ``ValueError`` when it is not one)."""
            return parse_summary(body, day)

        try:
            # Shared with a fetch of the same key already in flight: that one is a request to
            # the BOE made now too, so joining it spends no second request on the same answer.
            # ``_fetch`` caches the body only after it parsed, so a failure leaves the entry.
            body, origin = await self._fetch_shared(
                key,
                f"{self._base_url}boe/sumario/{day:%Y%m%d}",
                None,
                SUMMARY_PAST_TTL if day < today else SUMMARY_TODAY_TTL,
                build,
                _XML,
                place=self._summary_place(day, today),
            )
        except BoeNotFoundError:
            cached = await self._cache.get(key)
            held: DailySummary | None = None
            if cached is not None and cached != _NO_SUMMARY:
                try:
                    held = _parse(cached, build)
                except BoeResponseError:
                    held = None  # an unreadable entry holds nothing worth keeping
            return SummaryReread(None, held=held)
        return SummaryReread(_parse(body, build), final=origin.final)

    async def remember_no_summary(self, day: date, *, today: date) -> None:
        """Remember that the BOE answered 404 for ``day``, as :meth:`get_daily_summary` does.

        Today's absence is never remembered; a past day's is, for a day while the day is
        recent and for ``SUMMARY_PAST_TTL`` once it is settled. Sends no request.
        """
        self._check_summary_day(day, today)
        await self._remember_absence(self._summary_key(day, today), day, today)

    async def _remember_absence(self, key: str, day: date, today: date) -> None:
        """Cache the "no issue" marker under ``key`` when ``day`` is past (see the TTLs)."""
        # Sunday, holiday and future date all answer 404 and cannot be told apart (api-notes,
        # fourth probe). Only a past day's absence is remembered, for a day when the day is
        # recent and for a month once it is settled.
        # Why a 404 gets no ``_made_after`` test: a recent day's 404 already lives one day only,
        # as if it could be wrong, and the store keeps an absence only once the day is more than
        # a week old, long after that entry expired; so a 404 the front cache made before
        # midnight is read again within a day and never kept for good.
        if day < today:
            await self._cache.set(
                key,
                _NO_SUMMARY,
                SUMMARY_PAST_TTL if absence_is_settled(day, today) else SUMMARY_RECENT_ABSENCE_TTL,
            )

    @staticmethod
    def _check_summary_day(day: date, today: date) -> None:
        """Raise ``ValueError`` for a day before ``FIRST_SUMMARY_DAY`` or after ``today``."""
        if day < FIRST_SUMMARY_DAY or day > today:
            raise ValueError(
                f"date must be between {FIRST_SUMMARY_DAY.isoformat()} and "
                f"{today.isoformat()}, got {day.isoformat()}"
            )

    async def has_cached_summary(self, day: date, *, today: date) -> bool:
        """Whether ``get_daily_summary(day, today=today)`` would be served from the cache.

        Sends no request. ``gazette.scan_gazette`` uses it to read already-cached days without
        spending its time budget. Only presence is checked, like ``has_cached_analysis``; a
        provisional copy of a day that is now past does not count.
        """
        return await self._cache.get(self._summary_key(day, today)) is not None

    def _summary_key(self, day: date, today: date) -> str:
        """The cache key of a day's summary: a distinct, provisional one while the day is today."""
        path = f"boe/sumario/{day:%Y%m%d}"
        if day < today:
            return self._cache_key(path, None, _XML, None)
        # Key-only pseudo parameter, like ``revision``: the request itself is unchanged.
        return make_key(f"{self._base_url}{path}", {"provisional": "today"}, _XML)

    def _summary_place(self, day: date, today: date) -> Callable[[_Download], _Placement]:
        """Where a fetched summary of ``day`` is cached: final key and a month, or provisional.

        The placement also marks the download ``final`` or not, so that the cache entry and what
        the caller is told can never disagree.
        """

        def place(download: _Download) -> _Placement:
            """The final key for a copy made after ``day`` ended, else the provisional hour."""
            if _made_after(day, today, download):
                return self._summary_key(day, today), SUMMARY_PAST_TTL, True
            # A copy that may predate the day's end is one read while the day was today: it goes
            # where such a copy goes (the key ``day`` has while it is today), for the same hour,
            # and is never served for the day once it is past.
            return self._summary_key(day, day), SUMMARY_TODAY_TTL, False

        return place

    async def get_initial_note(self, law_id: str) -> Block | None:
        """Return the law's initial note (block ``no``), or ``None`` when it has none.

        A 404 is read as "no note", so the caller must already know the law exists; an unknown
        law looks the same here. Other errors propagate and are never taken for absence.
        """
        path = self._block_path(law_id, _NOTE_BLOCK_ID)
        # Absence is stored under the very key the note itself would use, as ``_NO_NOTE``. Only a
        # 200 is cached by ``_get``, and without this a note-less law (most of them) would cost a
        # request on every overview. Exactly one entry is written, with the note's lifetime.
        key = self._cache_key(path, None, _XML, None)
        # One cache read serves both questions ("is it the no-note marker?" and "is it a note?").
        cached = await self._cache.get(key)
        if cached == _NO_NOTE:
            self._cache_hits += 1
            return None
        try:
            return await self._resolve(
                cached, key, f"{self._base_url}{path}", None, INITIAL_NOTE_TTL, parse_block, _XML
            )
        except BoeNotFoundError:
            await self._cache.set(key, _NO_NOTE, INITIAL_NOTE_TTL)
            return None

    async def get_auxiliary_table(self, name: AuxiliaryTable) -> dict[str, str]:
        """Return an auxiliary code table as a ``{code: text}`` mapping."""
        if name not in get_args(AuxiliaryTable):
            raise ValueError(f"unknown auxiliary table: {name!r}")
        return await self._get(
            f"datos-auxiliares/{name}", None, AUXILIARY_TTL, _from_envelope(_build_table)
        )

    async def aclose(self) -> None:
        """Close the HTTP client if this instance created it. Safe to call repeatedly."""
        if self._owns_http and not self._http.is_closed:
            await self._http.aclose()

    async def __aenter__(self) -> Self:
        """Return the client; ``async with`` guarantees :meth:`aclose` runs on exit."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the client (see :meth:`aclose`); never suppresses exceptions."""
        await self.aclose()

    @property
    def fetches_started(self) -> int:
        """How many fetches (requests to the BOE, retries aside) this client has started.

        Fetches are numbered from 1 in the order they start; one with a number above a value
        read here started after the read.
        """
        return self._fetches_started

    @property
    def stats(self) -> ClientStats:
        """Current request and cache-hit counters."""
        return ClientStats(requests_sent=self._requests_sent, cache_hits=self._cache_hits)

    def _block_path(self, law_id: str, block_id: str) -> str:
        """The path of a block, validating both ids; the block id stays one path segment."""
        # ``safe=""`` percent-encodes anything but unreserved characters (dots are unreserved).
        # The pattern already excludes them; this is a second line of defence for the URL.
        segment = quote(_checked_block_id(block_id), safe="")
        return f"legislacion-consolidada/id/{_checked_law_id(law_id)}/texto/bloque/{segment}"

    def _cache_key(
        self,
        path: str,
        params: Mapping[str, str | int] | None,
        accept: str,
        revision: date | None,
    ) -> str:
        """The cache key of a request; ``revision`` separates entries without being requested."""
        # Why ``revision`` is in the key but not in the request: the index date says which
        # revision of a block we hold, so a changed date must miss the cache, yet the API has no
        # such parameter and would not understand it. It is added as a key-only pseudo parameter.
        extra = None if revision is None else {"updated_on": revision.isoformat()}
        return make_key(f"{self._base_url}{path}", {**(params or {}), **(extra or {})}, accept)

    async def _get(
        self,
        path: str,
        params: Mapping[str, str | int] | None,
        ttl: float,
        build: Callable[[bytes], _T],
        *,
        accept: str = _JSON,
        revision: date | None = None,
    ) -> _T:
        """Answer from the cache or the API; a body is cached only once it has been parsed.

        ``build`` turns a raw body into the result and raises ``ValueError`` when it cannot;
        ``accept`` is the wire format asked for (JSON by default, XML for blocks).

        A cached body that no longer parses (say, after an upgrade tightened a model) is
        deleted and fetched again once. Concurrent calls for the same key share one request.
        """
        # Flow: cache -> (single-flight) network -> parse. The cache stores raw bodies and each
        # call parses its own copy, so a model change takes effect without clearing the cache.
        url = f"{self._base_url}{path}"
        key = self._cache_key(path, params, accept, revision)
        cached = await self._cache.get(key)
        return await self._resolve(cached, key, url, params, ttl, build, accept)

    async def _resolve(
        self,
        cached: bytes | None,
        key: str,
        url: str,
        params: Mapping[str, str | int] | None,
        ttl: float,
        build: Callable[[bytes], _T],
        accept: str,
    ) -> _T:
        """Parse ``cached`` (what the cache held under ``key``) or fetch the body from the API."""
        result, _ = await self._resolve_numbered(cached, key, url, params, ttl, build, accept)
        return result

    async def _resolve_numbered(
        self,
        cached: bytes | None,
        key: str,
        url: str,
        params: Mapping[str, str | int] | None,
        ttl: float,
        build: Callable[[bytes], _T],
        accept: str,
        *,
        place: Callable[[_Download], _Placement] | None = None,
    ) -> tuple[_T, _Origin | None]:
        """:meth:`_resolve`, and the fetch behind the body (``None``: the cache served it).

        ``place`` is passed on to :meth:`_fetch`.
        """
        if cached is not None:
            try:
                result = _parse(cached, build)
            except BoeResponseError:
                # A body we cannot parse would fail the same way on every future hit until its
                # TTL ran out, so drop it and go to the network. This is not
                # counted as a cache hit. If the fresh body is bad too, ``_fetch`` raises
                # before caching and the error reaches the caller.
                await self._cache.delete(key)
            else:
                self._cache_hits += 1
                return result, None
        body, origin = await self._fetch_shared(key, url, params, ttl, build, accept, place=place)
        return _parse(body, build), origin

    async def _fetch_shared(
        self,
        key: str,
        url: str,
        params: Mapping[str, str | int] | None,
        ttl: float,
        build: Callable[[bytes], _T],
        accept: str,
        *,
        place: Callable[[_Download], _Placement] | None = None,
    ) -> tuple[bytes, _Origin]:
        """Fetch and cache a body once for all concurrent callers of ``key`` (single flight).

        Returns the body and its origin: the fetch's number (see :attr:`fetches_started`), the
        response's ``Age`` header and, for a summary, whether ``place`` judged it final. ``key``
        names the flight; ``place`` (see :meth:`_fetch`) may cache the body under another key.

        The fetch runs in its own task, so cancelling one caller leaves the others unharmed; it
        is cancelled only when no caller is left waiting. The entry is removed when it ends.
        """
        # Why single flight: identical requests can arrive at the same time (a client may issue
        # parallel tool calls), and the cache only helps once the first answer has landed. Each
        # duplicate would cost a slot of the polite request budget, so all callers of one key
        # await the same task.
        # Ownership: the task belongs to the flight, not to the caller that happened to start it.
        # That is why it is created with ``create_task`` and awaited through ``shield``:
        # cancelling the first caller then cancels only its own wait, and the other waiters
        # still get the result.
        flight = self._flights.get(key)
        if flight is None:
            task = asyncio.create_task(
                self._fetch(key, url, params, ttl, build, accept, place=place)
            )
            self._fetches_started += 1
            flight = _Flight(task, number=self._fetches_started)
            self._flights[key] = flight
            # ``flight=flight`` binds the current value, not a late-bound loop variable.
            task.add_done_callback(lambda done, flight=flight: self._land(key, flight, done))
        flight.waiters += 1
        try:
            download = await asyncio.shield(flight.task)
            return download.body, _Origin(flight.number, download.age, final=download.final)
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                # Nobody wants the answer any more, so stop spending requests on it. The flight
                # is forgotten at once (``task.cancel`` only *requests* cancellation) so that a
                # new caller starts a fresh fetch instead of joining one that is about to die.
                flight.task.cancel()
                self._forget(key, flight)

    def _forget(self, key: str, flight: _Flight) -> None:
        """Remove ``flight`` from the registry, unless a newer flight already replaced it."""
        # The identity check matters: this can run late (from the done callback), by which time
        # another caller may have registered a new flight under the same key.
        if self._flights.get(key) is flight:
            del self._flights[key]

    def _land(self, key: str, flight: _Flight, task: asyncio.Task[_Download]) -> None:
        """Done callback: drop the flight and mark its error as seen (waiters re-raise it)."""
        self._forget(key, flight)
        if not task.cancelled():
            # Fetching the exception marks it as retrieved. If every waiter was cancelled, nobody
            # would otherwise read it and asyncio would log "exception was never retrieved".
            task.exception()

    async def _fetch(
        self,
        key: str,
        url: str,
        params: Mapping[str, str | int] | None,
        ttl: float,
        build: Callable[[bytes], _T],
        accept: str,
        *,
        place: Callable[[_Download], _Placement] | None = None,
    ) -> _Download:
        """Download the body, check that it parses, cache it and return it with its ``Age``.

        Without ``place`` the body is cached under ``key`` for ``ttl``; with it, under the key and
        for the lifetime ``place`` picks from the response, which also says whether it is final.
        """
        download = await self._request(url, params, accept)
        _parse(download.body, build)  # validate before caching
        # Why the placement is decided here and not by the caller: this runs in the flight's own
        # task, so the body lands under the right key even when every caller was cancelled.
        if place is not None:
            key, ttl, final = place(download)
            download = replace(download, final=final)
        # Only the body is cached, as before: the ``Age`` matters to the caller of this fetch
        # (the optional store, api-notes 9), and a body served from our cache has none to give.
        await self._cache.set(key, download.body, ttl)
        return download

    async def _request(
        self, url: str, params: Mapping[str, str | int] | None, accept: str
    ) -> _Download:
        """GET ``url`` and return the body, retrying transient failures within the budget."""
        # ``total_timeout`` bounds the whole call, so a caller (and the model behind it) is never
        # left waiting minutes on retries. The deadline is checked before each attempt, caps each
        # attempt's own timeout, and decides whether a backoff wait is worth starting.
        deadline = self._clock() + self._total_timeout
        attempt = 0
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise self._out_of_time(None)
            delay: float | None = None
            # The limiter is held for one attempt only. The backoff sleep below happens outside
            # it, so a waiting retry does not occupy a concurrency slot.
            async with self._limiter:
                self._requests_sent += 1
                try:
                    async with self._http.stream(
                        "GET",
                        url,
                        params=params,
                        headers={"Accept": accept, "User-Agent": self._user_agent},
                        timeout=min(self._timeout, remaining),
                    ) as response:
                        body = await self._read_limited(response)
                except (httpx.TimeoutException, httpx.TransportError) as error:
                    failure: BoeError = BoeUnavailableError(
                        f"Could not reach BOE ({type(error).__name__})"
                    )
                else:
                    if response.status_code == 200:
                        return _Download(
                            body, response.headers.get("Age"), response.headers.get("Date")
                        )
                    failure = _error_for(response, body)
                    delay = _retry_after(response)
            if not failure.retryable or attempt == self._max_retries:
                raise failure
            # A server-supplied Retry-After wins over our own backoff.
            wait = self._backoff(attempt) if delay is None else delay
            if self._clock() + wait >= deadline:
                # Sleeping would leave no time for another attempt, so fail now with the details
                # of the last failure instead of waiting only to give up.
                raise self._out_of_time(failure)
            await self._sleep(wait)
            attempt += 1

    async def _read_limited(self, response: httpx.Response) -> bytes:
        """Read the body of a streamed response, stopping at ``max_response_bytes``.

        Raises ``BoeResponseError`` as soon as the declared ``Content-Length`` or the bytes
        received exceed the limit, so an oversized body is never held in memory in full.
        """
        # Both checks matter: Content-Length lets us refuse before reading anything, but a
        # chunked response has none and a server can lie about it, so the received length is
        # counted too. The error is not retryable: asking again would fetch the same body.
        too_large = BoeResponseError(
            f"BOE response is too large (over {self._max_response_bytes} bytes)",
            status=response.status_code,
        )
        declared = response.headers.get("Content-Length", "")
        if declared.isdigit() and int(declared) > self._max_response_bytes:
            raise too_large
        received = bytearray()
        async for chunk in response.aiter_bytes():
            received += chunk
            if len(received) > self._max_response_bytes:
                raise too_large
        return bytes(received)

    def _out_of_time(self, last: BoeError | None) -> BoeUnavailableError:
        """The error for an exhausted ``total_timeout``, keeping the last failure's details."""
        error = BoeUnavailableError(
            f"BOE did not answer within {self._total_timeout:g} seconds",
            status=last.status if last else None,
            api_message=last.api_message if last else None,
        )
        if last is not None:
            error.__cause__ = last
        return error

    def _backoff(self, attempt: int) -> float:
        """Exponential delay for retry number ``attempt`` (from 0), with jitter."""
        return self._backoff_base * (2**attempt + self._jitter() * _JITTER_FRACTION)
