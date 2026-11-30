"""Whether, and since when, a whole law is repealed: one answer shared by the use cases.

Two BOE signals say that a law is repealed as a whole, and neither is complete alone (api-notes,
"Initial note"): the ``/metadatos`` flag and date, and the "Norma derogada" initial note (block
``no``). A repealed law leaves no marker in its articles, so the article tools in ``articles``
must ask this module, and ``legislation.get_law_overview`` uses the same rules for its status.

The module has a pure half (:func:`whole_law_repeal`, :func:`assess_repeal`), built on
``versions`` (which reads the note), and one small I/O function (:func:`fetch_repeal_inputs`)
that gets the two signals from the ``client`` concurrently and degrades instead of failing.
When the two signals give different dates, the earlier one decides and the later one is carried
along; :func:`signal_name` and :func:`kept_in_force` are the wording that the overview and the
article tools share to describe it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
from typing import Literal

from boe_insights_mcp.client import BoeClient
from boe_insights_mcp.errors import BoeError, BoeNotFoundError
from boe_insights_mcp.models import Block, BlockVersion, LawMetadata
from boe_insights_mcp.versions import RepealDate, repeal_date, repeal_note

__all__ = [
    "LawRepeal",
    "RepealInputs",
    "RepealSignal",
    "WholeLawRepeal",
    "assess_repeal",
    "fetch_repeal_inputs",
    "kept_in_force",
    "signal_name",
    "whole_law_repeal",
]


RepealSignal = Literal["flag", "note"]
"""Where a repeal date comes from: the ``/metadatos`` flag's date or the initial note's."""


@dataclass(frozen=True)
class WholeLawRepeal:
    """What the signals say about a law's repeal as a whole, as of a day."""

    signalled: bool
    """The BOE flag or the initial note says the whole law is repealed."""
    on: date | None
    """The repeal date: the earlier of the two signals' dates; ``None`` when none is known."""
    announced: bool
    """Signalled, but dated after the day asked about: not in effect yet."""
    later_on: date | None = None
    """The other signal's date when both are real signals with dates and it is later than
    ``on``; else ``None`` (see :func:`whole_law_repeal`)."""
    later_from: RepealSignal | None = None
    """Which signal gives ``later_on``."""
    later_announced: bool = False
    """``later_on`` is after the day asked about."""

    @property
    def in_effect(self) -> bool:
        """Whether the whole law is repealed on that day (signalled and not announced)."""
        return self.signalled and not self.announced


def whole_law_repeal(
    *,
    flagged: bool,
    flag_on: date | None,
    note_version: BlockVersion | None,
    note_on: RepealDate | None,
    today: date,
) -> WholeLawRepeal:
    """Combine the metadata flag (and its date) with the repeal note into one verdict.

    ``note_version`` is the initial-note version that announces a repeal (``None`` for no such
    note) and ``note_on`` the date it gives, with its origin. Either signal is enough
    (api-notes, "Initial note"). When both give a date the earlier one is used: for Ley 30/1992
    the note says the repeal took effect on 2016-10-02 while the metadata date, 2021-04-02, is
    when the last transitional provisions ended, and the earlier date is the one that matters
    for almost every article. The later date is kept as ``later_on`` (with its source) so that
    the tools can report it, but only when both dates are real signals: the metadata date with
    the flag set, and the note date read from the note's wording. A note date that is only the
    version's start date is used when no metadata date exists, and never paired; when a metadata
    date exists it wins over such a start date. That start date is a stand-in, and the one seen
    to be wrong is the publication-date fallback of a note version with an empty
    ``fecha_vigencia`` (Ley 30/1992: 2015-10-02, a year before the repeal took effect). Among
    the notes that gave no worded date (the 5 with none in words, plus Ley 6/1997 before its
    "con efectos desde el" was read), the version's start date equalled the metadata date in 6
    of 6 laws (api-notes, "Initial note"), so the rule costs nothing there. A repeal dated after
    ``today`` is announced, not in effect.
    """
    signalled = flagged or note_version is not None
    # A note date without a repeal note is not a signal (the caller may pass the date of a note
    # that is a rename or a correction), so it is dropped from both dates.
    note_date = note_on if note_version is not None else None
    # ``on``: the earliest date given, as before two dates were reported, except that a note
    # date that is only the version's start date (``worded`` false) gives way to a metadata date.
    # Evidence (api-notes, "Initial note", probe of 2026-11-30): the start date is not wrong in
    # general. Of the 6 laws whose note gave no date the parser then read, all 6 have a start date
    # equal to the metadata date. The stand-in seen to be wrong is the fallback of a version with
    # an empty ``fecha_vigencia``: that is its publication date, so for Ley 30/1992 without the
    # wording it would be 2015-10-02 (the repealing law's publication) against the metadata's
    # 2021-04-02. The metadata date wins in every case because it is the BOE's explicit repeal
    # date; where the two were seen to differ the note was worded (Ley 11/2007) and is not a
    # stand-in. This is a deliberate rule, not a finding that start dates are unreliable. An
    # unflagged metadata date still takes part here, as it always has; only the pairing below
    # requires the flag.
    candidates = [d for d in (flag_on, note_date.on if note_date else None) if d is not None]
    if note_date is not None and not note_date.worded and flag_on is not None:
        candidates = [flag_on]
    on = min(candidates, default=None)
    # The second date is reported only when two real signals disagree: the flag set with its
    # date, and a note date read from its wording. An unflagged metadata date or a stand-in note
    # date is not the BOE stating a repeal date, so it must not create a two-date claim.
    paired: list[tuple[date, RepealSignal]] = []
    if flagged and flag_on is not None and note_date is not None and note_date.worded:
        paired = [(flag_on, "flag"), (note_date.on, "note")]
    # Only two signals exist, so a later date is the one of the pair that is not ``on``. Equal
    # dates are one date: nothing to report.
    later: tuple[date, RepealSignal] | None = next(
        ((d, s) for d, s in paired if on is not None and d > on), None
    )
    return WholeLawRepeal(
        signalled=signalled,
        on=on,
        announced=signalled and on is not None and on > today,
        later_on=later[0] if later else None,
        later_from=later[1] if later else None,
        later_announced=later is not None and later[0] > today,
    )


def signal_name(signal: RepealSignal) -> str:
    """How the tools name a signal in English: "the BOE's metadata" or "the BOE's initial note"."""
    return "the BOE's metadata" if signal == "flag" else "the BOE's initial note"


def kept_in_force(*, future: bool) -> str:
    """What a later metadata date may mean, in the tense ``future`` asks for.

    Shared by the overview's status note and the article tools' caveat so that both say the
    same, and no more than the data does. A later metadata date was, for Ley 30/1992, the end of
    the provisions the note says were kept in force (api-notes, "Initial note"); that is one law,
    so it is put as "may". A later note date (never seen) gets no such reading: the tools only
    report it with its source.
    """
    return (
        "some provisions may remain in force until then"
        if future
        else "some provisions may have stayed in force until then"
    )


@dataclass(frozen=True)
class RepealInputs:
    """The raw signals fetched for a law; either may be missing after a failed request."""

    metadata: LawMetadata | None
    """``None`` when the metadata could not be fetched."""
    note: Block | None
    """The initial note; ``None`` when absent, not asked for, or not fetched."""
    note_checked: bool
    """False only when the note was asked for and could not be fetched."""


@dataclass(frozen=True)
class LawRepeal:
    """The outcome of checking a law for a whole-law repeal, for the article tools."""

    repealed: bool | None
    """True: repealed and in effect. False: not repealed (or only announced). ``None``: a signal
    that could have said so could not be checked."""
    on: date | None
    """The repeal date when known, in the future for an announced repeal."""
    announced: bool
    """A repeal is announced for a date after today."""
    unchecked: tuple[str, ...]
    """What could not be fetched: ``"metadata"`` and/or ``"initial note"``."""
    later_on: date | None = None
    """A later repeal date given by the other signal (see ``WholeLawRepeal.later_on``)."""
    later_from: RepealSignal | None = None
    """Which signal gives ``later_on``."""
    later_announced: bool = False
    """``later_on`` is after today."""


async def fetch_repeal_inputs(client: BoeClient, law_id: str, *, with_note: bool) -> RepealInputs:
    """Fetch the metadata, and the initial note when ``with_note``, concurrently.

    A failure of either request (anything but an unknown law) is not raised: the missing input
    comes back as ``None``/unchecked, so the caller can degrade. ``BoeNotFoundError`` from the
    metadata means the law does not exist and propagates, as in every other tool.
    """

    async def metadata() -> LawMetadata | None:
        """The metadata; ``None`` after a BOE failure other than "not found"."""
        try:
            return await client.get_law_metadata(law_id)
        except BoeNotFoundError:
            raise
        except BoeError:
            return None

    async def note() -> tuple[Block | None, bool]:
        """The initial note and whether it could be checked (a 404 is "no note", checked)."""
        if not with_note:
            return None, True
        try:
            return await client.get_initial_note(law_id), True
        except BoeError:
            return None, False

    # A TaskGroup, like ``legislation._fetch_law``: when the law is unknown the other request is
    # cancelled instead of left running, and the failure is re-raised as itself, not as the
    # ``ExceptionGroup`` the group wraps it in (callers catch ``BoeError`` by type).
    try:
        async with asyncio.TaskGroup() as group:
            metadata_task = group.create_task(metadata())
            note_task = group.create_task(note())
    except ExceptionGroup as failures:
        raise failures.exceptions[0] from None
    return RepealInputs(metadata_task.result(), *note_task.result())


def assess_repeal(inputs: RepealInputs, *, today: date) -> LawRepeal:
    """Decide from the fetched signals whether the whole law is repealed, and since when."""
    metadata = inputs.metadata
    # The note's date comes from its earliest repeal version (``repeal_date``), while the version
    # kept for quoting is the latest: the repeal took effect when the first note said so.
    verdict = whole_law_repeal(
        flagged=metadata.repealed if metadata is not None else False,
        flag_on=metadata.repealed_on if metadata is not None else None,
        note_version=repeal_note(inputs.note),
        note_on=repeal_date(inputs.note),
        today=today,
    )
    unchecked = tuple(
        name
        for name, missing in (
            ("metadata", metadata is None),
            ("initial note", not inputs.note_checked),
        )
        if missing
    )
    if verdict.signalled:
        repealed: bool | None = not verdict.announced
    else:
        # Nothing says repealed: that is only "not repealed" when every signal was checked.
        repealed = None if unchecked else False
    return LawRepeal(
        repealed,
        verdict.on,
        verdict.announced,
        unchecked,
        later_on=verdict.later_on,
        later_from=verdict.later_from,
        later_announced=verdict.later_announced,
    )
