"""Use cases of the two gazette tools: one day's summary and a scan over a range of days.

Both tools read the BOE's daily summaries (everything printed that day, not just consolidated
laws), which ``client`` fetches and ``summaries`` parses into ``DailySummary`` models. This
module decides which items match the filters, how a day or a range is chosen, how much work one
call may do, and how results are presented as ``schemas``. Title word matching is the trend
tools' (``analytics.title_matcher``).

Layering: ``server`` calls these functions (one per tool) -> ``storework.GazetteLookup`` for
data (the HTTP cache, then the optional store, then the BOE through ``client``) -> ``schemas``
for the results. Like the other use-case modules, ``now`` and ``today`` exist so that tests can
fix the clock, and the scan's time budget takes an injected monotonic clock.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from boe_insights_mcp.analytics import canonical_department_code, title_matcher
from boe_insights_mcp.catalogue import ProgressCallback
from boe_insights_mcp.client import FIRST_SUMMARY_DAY
from boe_insights_mcp.clock import madrid_today, midnight_utc, utc_now
from boe_insights_mcp.errors import BoeError
from boe_insights_mcp.models import DailySummary, GazetteItem, strip_or_none
from boe_insights_mcp.schemas import (
    GAZETTE_NOTICE,
    DailySummaryResult,
    DayMatches,
    GazetteCount,
    GazetteEntry,
    GazetteIssueInfo,
    Provenance,
    ScanGazetteResult,
    ScannedEntry,
)
from boe_insights_mcp.storework import GazetteLookup, StoreHolder

__all__ = [
    "DEFAULT_LIMIT",
    "LOOKBACK_DAYS",
    "MAX_LIMIT",
    "MAX_REQUESTED_DAYS",
    "MAX_SCAN_DAYS",
    "MAX_STORE_SCAN_DAYS",
    "REREAD_KEPT_NOTE",
    "SCAN_TIME_LIMIT",
    "TODAY_MISSING_NOTE",
    "GazetteFilter",
    "SummaryClient",
    "daily_summary",
    "longer_with_the_store",
    "scan_gazette",
    "scanned_entry",
]

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_DEPARTMENTS = 15
# Titles of announcements can run to a thousand characters; a page of items would swamp the
# model, and the first 200 say what the item is.
MAX_TITLE = 200
# Without a date the tool shows the latest issue found within this many days before today.
LOOKBACK_DAYS = 7
MAX_SCAN_DAYS = 31
# With the store on, a scan may cover a year (and a leap day). The range alone does not bound the
# work: a day held by the HTTP cache or the store costs no request, and the requests one call may
# make are capped by ``MAX_REQUESTED_DAYS``, so a long range over an empty store is read over
# several calls, each one continuing where the last stopped because the days read are now free.
MAX_STORE_SCAN_DAYS = 366
MAX_REQUESTED_DAYS = 31
"""Days a scan or a saved-search check may request from the BOE in one call.

Days in the HTTP cache or the store do not count. 31 is the most a scan could request before
there was a store (``MAX_SCAN_DAYS``); at 1 to 2 s a day (api-notes, fourth probe) it is also
about what ``SCAN_TIME_LIMIT`` allows, so on a slow day the time limit stops a call first.
``saved_searches`` reads it at call time (``gazette.MAX_REQUESTED_DAYS``), so a test can lower
it.
"""
DEFAULT_SCAN_DAYS = 7
# The whole call is bounded like ``most_amended_laws`` (``trends.ANALYSIS_TIME_LIMIT``): the loop
# starts no fresh request when fewer than ``_TIME_MARGIN`` seconds remain, because a request
# that starts late can still take several seconds to answer.
SCAN_TIME_LIMIT = 40.0
_TIME_MARGIN = 5.0
# The sentence a scan adds when today's summary was not there; ``saved_searches`` repeats it.
TODAY_MISSING_NOTE = (
    "No issue for today when scanned: none is published on most Sundays, or it is not out yet."
)

# The sentence a forced re-read adds when the BOE answered 404 for a day held as issued.
REREAD_KEPT_NOTE = (
    "The re-read found no issue, which can be a temporary BOE failure; the copy read earlier was "
    "kept and is shown."
)


class SummaryClient(Protocol):
    """The two client methods the gazette tools need; ``BoeClient`` satisfies it."""

    async def get_daily_summary(self, day: date, *, today: date) -> DailySummary | None:
        """The summary of one day, or ``None`` when there was no issue."""
        ...

    async def has_cached_summary(self, day: date, *, today: date) -> bool:
        """Whether the day's summary (or remembered absence) is cached (no request)."""
        ...


# --- shared helpers ----------------------------------------------------------------------------


def longer_with_the_store(longer: int, *, store_tool: bool) -> str:
    """The end of a refusal made with the store off: what the store on would allow.

    ``" (366 with the store on)"``. ``store_tool`` says whether the caller has the
    ``store_settings`` tool; only then is it named, because over HTTP it is not registered and a
    message must not point to a tool the caller cannot call. ``saved_searches`` uses it too.
    """
    hint = "; see store_settings" if store_tool else ""
    return f" ({longer} with the store on{hint})"


def _check_paging(offset: int, limit: int) -> None:
    """Raise ``ValueError`` for a negative offset or a limit outside 1..``MAX_LIMIT``."""
    if offset < 0:
        raise ValueError("offset must not be negative")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")


class GazetteFilter:
    """The three item filters of both tools; every one that is given must match (AND).

    Public because ``saved_searches`` stores the same three filters and must not duplicate
    their matching rules.
    """

    def __init__(self, words: str | None, section: str | None, department_code: str | None) -> None:
        """Normalise the raw arguments: blank values mean "absent".

        Raises ``ValueError`` for ``words`` that are not blank but hold no letter or digit: such
        a filter would silently match everything.
        """
        self._words = title_matcher(words)
        if self._words is None and (words or "").strip():
            raise ValueError("words must contain letters or digits")
        section = strip_or_none(section)
        # Section codes are letters and digits whose case carries no meaning ("2a" is "2A").
        self._section = section.upper() if section else None
        department = strip_or_none(department_code)
        # Compared by canonical code: the summaries of some eras carry codes the departments table
        # writes differently (leading zeros, the recoded Madrid code of api-notes 8).
        self._department = canonical_department_code(department) if department else None

    @property
    def is_empty(self) -> bool:
        """True when no filter was given."""
        return self._words is None and self._section is None and self._department is None

    def matches(self, item: GazetteItem) -> bool:
        """Whether ``item`` satisfies every given filter."""
        if self._section is not None and item.section_code.upper() != self._section:
            return False
        if self._department is not None and (
            item.department_code is None
            or canonical_department_code(item.department_code) != self._department
        ):
            return False
        return self._words is None or self._words(item.title)


def _shorten(title: str) -> str:
    """Cut a title longer than ``MAX_TITLE`` at a word boundary and add "…" (not counted)."""
    if len(title) <= MAX_TITLE:
        return title
    # Titles have single spaces (``GazetteItem.title``), so a space is the word boundary. When
    # the character just after the window is a space the window ends exactly between words and
    # is kept whole; otherwise the last word is cut, so the window goes back to the last space.
    # A title with no space in the window (one very long token) is cut hard instead.
    cut = MAX_TITLE if title[MAX_TITLE] == " " else title.rfind(" ", 0, MAX_TITLE)
    if cut <= 0:
        cut = MAX_TITLE
    return title[:cut].rstrip() + "…"


def _compact_fields(item: GazetteItem, *, several_issues: bool) -> dict[str, Any]:
    """The fields shared by the compact entries of both tools.

    ``several_issues`` says whether the item's day has more than one issue; only then is the
    issue number worth giving (it is the one thing that tells an extraordinary issue apart).
    """
    return {
        "identifier": item.identifier,
        "title": _shorten(item.title),
        "section": item.section_code,
        "department": item.department_name,
        "heading": item.heading,
        "issue": item.issue_number if several_issues else None,
        # The page of the text on boe.es is the better link; the PDF is the fallback for the
        # announcements that have no HTML version (api-notes, fourth probe).
        "url": item.html_url or item.pdf_url,
    }


def scanned_entry(day: date, item: GazetteItem, *, several_issues: bool) -> ScannedEntry:
    """The compact entry of an item together with its day (the shape ``scan_gazette`` returns)."""
    return ScannedEntry(date=day, **_compact_fields(item, several_issues=several_issues))


def _entry(item: GazetteItem, *, several_issues: bool) -> GazetteEntry:
    """The compact entry of an item."""
    return GazetteEntry(**_compact_fields(item, several_issues=several_issues))


def _page(total: int, offset: int, limit: int) -> tuple[int, bool, int | None]:
    """The end of a page and the paging flags: ``(end, has_more, next_offset)``."""
    end = min(offset + limit, total)
    has_more = end < total
    return end, has_more, end if has_more else None


def _day_count(count: int) -> str:
    """``"1 day"`` or ``"3 days"``."""
    return f"{count} day" if count == 1 else f"{count} days"


def _provenance(
    moment: datetime, newest_issue: date | None = None, *, notice: str = GAZETTE_NOTICE
) -> Provenance:
    """The provenance block, stamped at assembly time.

    Summaries carry no update stamp of their own, so the data's date is that of the newest issue
    read (midnight UTC), or ``None`` when no issue was read. The notice is the gazette's by
    default: a summary lists what was published, not consolidated texts, so the
    consolidated-text notice of ``Provenance`` would be wrong for it.
    """
    return Provenance(
        generated_at=moment, data_updated_at=midnight_utc(newest_issue), notice=notice
    )


# --- get_daily_summary -------------------------------------------------------------------------


def _counts(
    items: Iterable[GazetteItem], *, by_section: bool, top: int | None
) -> list[GazetteCount]:
    """Items per section (in order of first appearance) or per department (largest first)."""
    counter: Counter[str | None] = Counter()
    names: dict[str | None, str | None] = {}
    for item in items:
        code = item.section_code if by_section else item.department_code
        counter[code] += 1
        names.setdefault(code, item.section_name if by_section else item.department_name)
    # ``Counter`` and ``dict`` keep first-appearance order and ``sorted`` is stable, so equal
    # counts stay in the order the department first appears in the day's summary.
    codes = list(counter) if by_section else sorted(counter, key=lambda code: -counter[code])
    return [GazetteCount(code=code, name=names[code], items=counter[code]) for code in codes[:top]]


async def daily_summary(
    client: SummaryClient,
    *,
    day: date | None,
    section: str | None = None,
    department_code: str | None = None,
    words: str | None = None,
    offset: int = 0,
    limit: int = DEFAULT_LIMIT,
    now: datetime | None = None,
    today: date | None = None,
    refresh: bool = False,
    data_store: StoreHolder | None = None,
) -> DailySummaryResult:
    """Summarise one day's gazette, with the items that match the filters paged.

    Without ``day`` it gives the latest issue found within ``LOOKBACK_DAYS`` days before today
    (Madrid) and says which day was asked when it had to fall back. Days come from the HTTP
    cache, then the store held by ``data_store`` (if any), then the BOE. ``refresh`` reads
    ``day`` again from the BOE whatever either holds (``GazetteLookup.reread``). Raises
    ``ValueError`` for paging outside its bounds, a date outside 1960-09-01..today or
    ``refresh`` without ``day``; client errors propagate.
    """
    _check_paging(offset, limit)
    if refresh and day is None:
        raise ValueError("refresh needs a date")
    moment = utc_now(now)
    # ``today`` is computed here, once, and handed to the client: the cache lifetime of a summary
    # depends on whether its day is today, and one call must not straddle midnight in the middle.
    current = madrid_today(moment, today)
    lookup = GazetteLookup(client, data_store, today=current, fetched_at=moment)
    try:
        shown, found, note = await _find_day(lookup, day, current, refresh=refresh)
    finally:
        lookup.finish()
    if found is None:
        return DailySummaryResult(
            date=shown,
            published=False,
            issues=[],
            total_items=0,
            sections=[],
            departments=[],
            matched=0,
            items=[],
            returned=0,
            has_more=False,
            next_offset=None,
            note=note,
            provenance=_provenance(moment),
        )
    wanted = GazetteFilter(words, section, department_code)
    matching = [item for item in found.items if wanted.matches(item)]
    end, has_more, next_offset = _page(len(matching), offset, limit)
    page = matching[offset:end]
    if (asked := strip_or_none(section)) is not None and not any(
        item.section_code.upper() == asked.upper() for item in found.items
    ):
        # A wrong section code (the model writes "III" or "I") otherwise looks like an empty day.
        present = ", ".join(dict.fromkeys(item.section_code for item in found.items))
        note = " ".join(
            filter(
                None, [note, f"No item of section '{asked}' that day; sections present: {present}."]
            )
        )
    return DailySummaryResult(
        date=shown,
        published=True,
        issues=[GazetteIssueInfo(number=i.number, identifier=i.identifier) for i in found.issues],
        total_items=len(found.items),
        # The sections describe the whole day, so the reader sees what else there is; the
        # departments describe the matches, so they answer "who published what I asked for".
        sections=_counts(found.items, by_section=True, top=None),
        departments=_counts(matching, by_section=False, top=MAX_DEPARTMENTS),
        matched=len(matching),
        items=[_entry(item, several_issues=len(found.issues) > 1) for item in page],
        returned=len(page),
        has_more=has_more,
        next_offset=next_offset,
        note=note,
        provenance=_provenance(moment, shown),
    )


async def _find_day(
    lookup: GazetteLookup, day: date | None, current: date, *, refresh: bool
) -> tuple[date, DailySummary | None, str | None]:
    """The day to show, its summary (``None``: no issue) and the note that goes with it."""
    if day is not None:
        if refresh:
            reread = await lookup.reread(day)
            if reread.kept:
                return day, reread.summary, REREAD_KEPT_NOTE
            found = reread.summary
        else:
            await lookup.prepare([day])
            found = await lookup.get_daily_summary(day, today=current)
        if found is None:
            absent = (
                f"No BOE issue on {day.isoformat()}: no publication that day, or not yet published."
            )
            return day, None, absent
        return day, found, None
    candidates = [current - timedelta(days=back) for back in range(LOOKBACK_DAYS + 1)]
    # One presence check for the whole lookback, in the order the days are tried.
    await lookup.prepare(candidates)
    # Newest first: the first day that has an issue wins. Today's 404 is not cached by the
    # client, so on a Monday morning before publication this re-asks for today every call.
    for candidate in candidates:
        found = await lookup.get_daily_summary(candidate, today=current)
        if found is not None:
            if candidate == current:
                return candidate, found, None
            return (
                candidate,
                found,
                f"No BOE issue on {current.isoformat()} (no publication that day, or not yet "
                f"published): showing the latest issue, {candidate.isoformat()}.",
            )
    earliest = candidates[-1].isoformat()
    return current, None, f"No BOE issue found from {earliest} to {current.isoformat()}."


# --- scan_gazette ------------------------------------------------------------------------------


def _resolve_range(
    from_date: date | None,
    to_date: date | None,
    today: date,
    *,
    store_on: bool,
    store_tool: bool,
) -> tuple[date, date]:
    """The inclusive range to scan, validated; raises ``ValueError`` when it cannot be scanned.

    The range may be ``MAX_STORE_SCAN_DAYS`` long with ``store_on``, else ``MAX_SCAN_DAYS``; a
    refusal with the store off says what the store would allow (``longer_with_the_store``).
    """
    end = to_date if to_date is not None else today
    # A date after today cannot have a summary yet, and asking for "this month" is natural, so
    # the end is cut back to today instead of refused (the result shows the range really used).
    end = min(end, today)
    start = from_date if from_date is not None else end - timedelta(days=DEFAULT_SCAN_DAYS - 1)
    if from_date is not None and from_date > today:
        raise ValueError("from_date is in the future: there are no BOE issues after today")
    if end < FIRST_SUMMARY_DAY:
        raise ValueError(f"The BOE daily summaries start on {FIRST_SUMMARY_DAY.isoformat()}.")
    # A start before the first summary is moved up to it.
    start = max(start, FIRST_SUMMARY_DAY)
    if start > end:
        raise ValueError("from_date must not be after to_date")
    longest = MAX_STORE_SCAN_DAYS if store_on else MAX_SCAN_DAYS
    if (end - start).days + 1 > longest:
        longer = (
            "" if store_on else longer_with_the_store(MAX_STORE_SCAN_DAYS, store_tool=store_tool)
        )
        raise ValueError(f"the range may not exceed {longest} days{longer}")
    return start, end


def _scan_note(
    scanned: int, total: int, pending: int, failed: int, unavailable: int, today_missing: bool
) -> str | None:
    """What to tell the caller about an incomplete scan or skipped days; ``None`` when nothing."""
    parts: list[str] = []
    if today_missing:
        parts.append(TODAY_MISSING_NOTE)
    if pending:
        parts.append(
            f"Scanned {scanned} of {total} days. Call again with the same arguments to continue "
            "(days already read are cached)."
        )
    if unavailable:
        parts.append(f"{_day_count(unavailable)} could not be read and will be retried.")
    if failed:
        verb = "was" if failed == 1 else "were"
        parts.append(f"{_day_count(failed)} could not be read and {verb} skipped.")
    return " ".join(parts) or None


async def scan_gazette(
    client: SummaryClient,
    *,
    words: str | None = None,
    section: str | None = None,
    department_code: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    offset: int = 0,
    limit: int = DEFAULT_LIMIT,
    progress: ProgressCallback | None = None,
    now: datetime | None = None,
    today: date | None = None,
    clock: Callable[[], float] = time.monotonic,
    time_limit: float = SCAN_TIME_LIMIT,
    data_store: StoreHolder | None = None,
    store_tool: bool = False,
) -> ScanGazetteResult:
    """Find the items matching the filters over a range of days, newest day first.

    The range may be ``MAX_STORE_SCAN_DAYS`` long when the store of ``data_store`` is on at the
    start of the call, else ``MAX_SCAN_DAYS``; ``store_tool`` says whether the caller has
    ``store_settings``, for the refusal of a longer range. One request per day neither cached nor
    stored, and at most ``MAX_REQUESTED_DAYS`` of them; no fresh request starts either once
    ``time_limit`` seconds minus a 5 s margin have passed since the call began. Either limit
    leaves the older days pending (calling again continues, because read days are cached or
    stored). A day that fails with a retryable error stays pending; one that fails for good is
    counted in ``days_failed``. Raises ``ValueError`` when no filter is given or the range is
    invalid.
    """
    # The clock starts before anything else for the same reason as in ``most_amended_laws``:
    # the client bounds the whole call, so time spent before the loop is time not available to it.
    deadline = clock() + time_limit - _TIME_MARGIN
    _check_paging(offset, limit)
    wanted = GazetteFilter(words, section, department_code)
    if wanted.is_empty:
        raise ValueError("give at least one of words, section or department_code")
    moment = utc_now(now)
    current = madrid_today(moment, today)
    # Built before the range is checked, because whether its store is on decides how long the
    # range may be: the call is then judged and read with the same store, even if the store is
    # switched (or fails) while it runs. Building it reads and holds nothing yet.
    lookup = GazetteLookup(client, data_store, today=current, fetched_at=moment)
    try:
        start, end = _resolve_range(
            from_date, to_date, current, store_on=lookup.reads, store_tool=store_tool
        )
        return await _scan(
            lookup, wanted, start, end, current, moment, offset, limit, progress, clock, deadline
        )
    finally:
        # Also on cancellation: the stamps of the stored days read so far are queued, not lost.
        lookup.finish()


async def _scan(
    lookup: GazetteLookup,
    wanted: GazetteFilter,
    start: date,
    end: date,
    current: date,
    moment: datetime,
    offset: int,
    limit: int,
    progress: ProgressCallback | None,
    clock: Callable[[], float],
    deadline: float,
) -> ScanGazetteResult:
    """The loop of :func:`scan_gazette` over ``start..end``, newest first, and its result."""
    total_days = (end - start).days + 1
    days = [end - timedelta(days=step) for step in range(total_days)]
    # One presence check for the range, in reading order; the stored days are then read a
    # chunk at a time as the loop reaches them.
    await lookup.prepare(days)
    # Only the entries of the requested page are built and kept; every other match is counted.
    # A filter that matches nearly everything over a year of days otherwise held some 85 000
    # entries (183 MB measured) to return 25 of them.
    page: list[ScannedEntry] = []
    matched = 0
    by_day: list[DayMatches] = []
    scanned = with_issue = failed = unavailable = requested = 0
    today_missing = False
    newest_issue: date | None = None
    for step, day in enumerate(days):
        cached = await lookup.has_cached_summary(day, today=current)
        # A cached or stored day costs nothing, so it never counts against either limit. The
        # first day that needs a request after the deadline, or once ``MAX_REQUESTED_DAYS`` were
        # requested, ends the loop and every older day waits. Ending (not skipping to the next
        # free day) keeps the days read one run from the newest, as before there was a cap.
        if not cached:
            if clock() >= deadline or requested >= MAX_REQUESTED_DAYS:
                break
            # Counted before the request: a day that fails has cost a request all the same.
            requested += 1
        found: DailySummary | None
        try:
            found = await lookup.get_daily_summary(day, today=current)
        except BoeError as error:
            # One bad day must not sink the scan. A retryable failure says nothing about the
            # day, so it stays pending and is asked again next call; a permanent one (the body
            # is unreadable, the request is rejected) would fail the same way again, so it is
            # counted as failed and no longer pending. Programming errors are not ``BoeError``
            # and still propagate.
            if error.retryable:
                unavailable += 1
            else:
                failed += 1
        else:
            scanned += 1
            if found is None and day == current:
                # Today's 404 is not remembered and says "not yet published" as often as "no
                # issue" (api-notes 8), so a scan ending today must not read as complete.
                today_missing = True
            if found is not None:
                with_issue += 1
                if newest_issue is None:
                    newest_issue = day  # days run newest first
                several_issues = len(found.issues) > 1
                day_matched = 0
                for item in found.items:
                    if not wanted.matches(item):
                        continue
                    if offset <= matched < offset + limit:
                        page.append(scanned_entry(day, item, several_issues=several_issues))
                    matched += 1
                    day_matched += 1
                if day_matched:
                    by_day.append(DayMatches(date=day, matches=day_matched))
        if progress is not None:
            # Every day gives one report, so the value strictly increases as MCP requires.
            done = step + 1
            await progress(
                done, total_days, f"Read {day.isoformat()} ({done} of {total_days} days)"
            )
        # Once a day, let the event loop run other work. Days served from memory (the HTTP
        # cache's memory backend, a chunk of stored days already read) never suspend, and the
        # title matching of one day takes about 9 ms (270 ms a month of 232-item days, measured):
        # without this a year of such days held the loop for seconds, and other requests and a
        # cancellation waited for the whole scan.
        await asyncio.sleep(0)
    pending = total_days - scanned - failed
    _, has_more, next_offset = _page(matched, offset, limit)
    return ScanGazetteResult(
        from_date=start,
        to_date=end,
        days_scanned=scanned,
        days_with_issue=with_issue,
        days_pending=pending,
        days_failed=failed,
        complete=pending == 0,
        matched=matched,
        items=page,
        returned=len(page),
        has_more=has_more,
        next_offset=next_offset,
        by_day=by_day,
        note=_scan_note(scanned, total_days, pending, failed, unavailable, today_missing),
        provenance=_provenance(moment, newest_issue),
    )
