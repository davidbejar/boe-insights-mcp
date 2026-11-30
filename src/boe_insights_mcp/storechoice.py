"""The remembered on/off choice of the optional store, and the use case of ``store_settings``.

The choice lives in a tiny JSON file beside the store's DuckDB file (``Settings.store_dir``):
:func:`read_remembered` reads it once when a local server starts, and ``server`` hands the result
to ``store.create_store`` as ``remembered``; :func:`remember` writes it when the user switches the
store. Like the store itself, the file never makes anything fail: a missing, unreadable, corrupt
or newer file reads as "no remembered choice", and a write that cannot happen is reported, not
raised.

:class:`StoreSwitch` is what the ``store_settings`` tool works on: the settings, the
``storework.StoreHolder`` whose ``current`` store it replaces at run time, and the reason the
current store is on. :func:`store_settings` reports the state and, when asked, switches the store
for this process at once and remembers the wish for later processes.

Layering: ``server`` (lifespan and tool) -> this module -> ``store`` (resolution, factory, the
directory helper) and ``storework`` (the holder) -> ``schemas`` for the result. Only a local
(stdio) server that builds its own store uses this module; see ``server._Mode``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import stat
import tempfile
from datetime import datetime
from pathlib import Path

from boe_insights_mcp.clock import utc_now
from boe_insights_mcp.schemas import Provenance, StoreSettingsResult, StoreSkips, StoreSwitchValue
from boe_insights_mcp.settings import Settings
from boe_insights_mcp.store import (
    STORE_FILE_NAME,
    DuckDBStore,
    NullStore,
    create_store,
    duckdb_installed,
    make_private_directories,
    resolve_store,
)
from boe_insights_mcp.storework import StoreHolder

__all__ = [
    "CHOICE_FILE_NAME",
    "CHOICE_FORMAT",
    "INSTALL_COMMAND",
    "MAX_CHOICE_BYTES",
    "StoreSwitch",
    "read_remembered",
    "remember",
    "store_settings",
]

_LOG = logging.getLogger(__name__)

CHOICE_FILE_NAME = "store-choice.json"
"""The preference file's name inside ``Settings.store_dir``."""

CHOICE_FORMAT = 1
"""The format this code writes, recorded in the file as ``"format"``.

The whole file is ``{"format": 1, "store": "on"}`` (or ``"off"``) and a newline. A file whose
format is anything else, a later one included, reads as "no remembered choice": an older program
must not act on a preference whose meaning it does not know.
"""

MAX_CHOICE_BYTES = 1024
"""Bytes read at most; a longer file is not one this program wrote, and reads as no choice."""

INSTALL_COMMAND = 'pip install "boe-insights-mcp[duckdb]"'
"""What the user runs to get the optional extra (with ``uv``: ``uv pip install`` the same)."""

_SWITCHED_ON = "switched on with store_settings"
_SWITCHED_OFF = "switched off with store_settings"
_ENVIRONMENT_VARIABLE = "BOE_INSIGHTS_STORE"

# The preference file is a different file from the store's DuckDB file, so opening and closing it
# never touches DuckDB's POSIX lock, which is per file (api-notes, "Lock lost by an unrelated
# open", is about descriptors of the same file). Nothing here opens ``store.duckdb`` or its WAL:
# the counts in a report come from the store object, which opens the file the way it must.


def _choice_text(on: bool) -> str:
    """The file's whole content for ``on``."""
    return json.dumps({"format": CHOICE_FORMAT, "store": "on" if on else "off"}) + "\n"


def read_remembered(directory: Path) -> bool | None:
    """The remembered choice in ``directory``: ``True`` on, ``False`` off, ``None`` for none.

    Never raises and creates nothing. Anything but a regular file this program could have written
    (missing, unreadable, too long, not JSON, an unknown format or value) is ``None``.
    """
    path = directory / CHOICE_FILE_NAME
    try:
        # ``stat`` first, by path: opening a named pipe for reading would block until a writer
        # came, and the server reads this file while it starts.
        if not stat.S_ISREG(path.stat().st_mode):
            _LOG.warning("ignoring %s: not a regular file", path)
            return None
        with path.open("rb") as handle:
            raw = handle.read(MAX_CHOICE_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError:
        _LOG.warning("ignoring the remembered store choice: %s cannot be read", path, exc_info=True)
        return None
    choice = _parse(raw)
    if choice is None:
        _LOG.warning(
            "ignoring the remembered store choice in %s: not a choice this version wrote", path
        )
    return choice


def _parse(raw: bytes) -> bool | None:
    """The choice ``raw`` holds, or ``None`` when it is not exactly a file of this format."""
    if len(raw) > MAX_CHOICE_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        # ``UnicodeDecodeError`` and ``JSONDecodeError`` are both ``ValueError``.
        return None
    if not isinstance(data, dict):
        return None
    version = data.get("format")
    # ``type(...) is int``: JSON ``true`` is a Python ``bool``, which ``isinstance`` takes for 1.
    if type(version) is not int or version != CHOICE_FORMAT:
        return None
    store = data.get("store")
    return True if store == "on" else False if store == "off" else None


def remember(directory: Path, on: bool) -> bool:
    """Write the choice ``on`` to ``directory``; ``True`` when it was written. Never raises.

    Missing directories are created with mode 0o700 (an existing one is left as it is) and the
    file has mode 0o600. The file is replaced atomically: a reader in another process sees the
    old choice or the new one, never part of a file.
    """
    target = directory / CHOICE_FILE_NAME
    try:
        make_private_directories(directory)
        # ``mkstemp`` creates the file with mode 0o600 whatever the umask, in the same directory,
        # so ``os.replace`` below is a rename within one file system, which POSIX makes atomic.
        descriptor, staged = tempfile.mkstemp(prefix=".store-choice-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(_choice_text(on))
                handle.flush()
                # On disk before the rename, so a crash cannot leave the new name on empty data.
                os.fsync(handle.fileno())
            os.replace(staged, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(staged)
            raise
    except Exception:
        _LOG.warning("could not remember the store choice in %s", directory, exc_info=True)
        return False
    return True


def _word(on: bool | None) -> StoreSwitchValue | None:
    """``"on"``, ``"off"`` or ``None``."""
    return None if on is None else ("on" if on else "off")


class StoreSwitch:
    """The store a local server built from ``settings``, and the way to switch it at run time.

    Built by the server lifespan with the ``remembered`` choice it read at start, which together
    with ``settings`` explains why the first store is on or off.
    """

    def __init__(self, settings: Settings, holder: StoreHolder, *, remembered: bool | None) -> None:
        """Remember what the store was built from; nothing is read or written here."""
        self._settings = settings
        self._holder = holder
        # The reason the current store is on (``StoreStatus.reason`` is set only when it is off).
        self._on_reason = resolve_store(
            settings.store, remembered, installed=duckdb_installed()
        ).reason
        # One switch at a time: each call reads the state, decides, writes the file and swaps the
        # store, and a second call must see what the first one left.
        self._lock = asyncio.Lock()

    @property
    def settings(self) -> Settings:
        """The settings the store was built from."""
        return self._settings

    @property
    def holder(self) -> StoreHolder:
        """The holder whose ``current`` store this switch replaces."""
        return self._holder

    @property
    def on_reason(self) -> str:
        """Why the current store is on, when it is."""
        return self._on_reason

    def turn_on(self) -> None:
        """Replace the current store by a new one built as at startup with the choice "on"."""
        # A new object, not the old one revived: a store that switched itself off after errors
        # (an unusable file, repeated failures) stays off for good, so an explicit "on" from the
        # user is the way to try the file again, with fresh counters. ``create_store`` applies
        # the same rule as startup, so without ``duckdb`` this is a ``NullStore`` with the reason.
        store = create_store(self._settings, remembered=True)
        self._holder.current = store
        if store.active:
            self._on_reason = _SWITCHED_ON

    def turn_off(self) -> None:
        """Replace the current store by the do-nothing one; the file is left as it is."""
        # Writes still queued in the holder resolve ``holder.current`` when they run, so they go
        # to the ``NullStore`` and are dropped; one already running inside the DuckDB store
        # finishes its transaction on the store's own thread (whole, never half). A tool call in
        # progress keeps reading from the store it started with (``storework.AnalysisLookup``),
        # whose waits are bounded; only later calls see the switch.
        self._holder.current = NullStore(
            path=self._settings.store_dir / STORE_FILE_NAME, reason=_SWITCHED_OFF
        )

    @property
    def lock(self) -> asyncio.Lock:
        """The lock that serialises switches."""
        return self._lock


async def store_settings(
    switch: StoreSwitch, wanted: StoreSwitchValue | None, *, now: datetime | None = None
) -> StoreSettingsResult:
    """Report the store and, when ``wanted`` is given, switch it and remember the wish.

    An explicit ``BOE_INSIGHTS_STORE`` that disagrees with ``wanted`` wins: nothing changes. The
    file is never deleted. Never raises for a store or file problem; they are in the result.
    """
    async with switch.lock:
        notes: list[str] = []
        changed = False
        directory = switch.settings.store_dir
        explicit = switch.settings.store
        if wanted is not None:
            on = wanted == "on"
            if explicit is not None and explicit != wanted:
                notes.append(
                    f"{_ENVIRONMENT_VARIABLE}={explicit} is set by whoever started the server and "
                    "overrides this tool, so nothing was changed. Remove that setting and restart "
                    "the server to choose here."
                )
            else:
                changed = await _apply(switch, on, notes)
                if explicit is None:
                    await _remember(directory, on, notes)
                if changed:
                    notes.append(
                        "Other server processes already running keep their own setting until "
                        "they restart."
                    )
        return await _report(switch, changed, notes, now)


async def _apply(switch: StoreSwitch, on: bool, notes: list[str]) -> bool:
    """Switch this process's store to ``on``; whether it changed. Adds what to say to ``notes``."""
    current = switch.holder.current
    if not on:
        if not current.active:
            notes.append("The store was already off.")
            return False
        switch.turn_off()
        notes.append("Switched off. The store's file is kept; nothing was deleted.")
        return True
    if current.active:
        notes.append("The store was already on.")
        return False
    switch.turn_on()
    if switch.holder.current.active:
        notes.append("Switched on.")
        return True
    # Without ``duckdb`` the new store is a ``NullStore`` again: nothing switched, nothing broke.
    return False


async def _remember(directory: Path, on: bool, notes: list[str]) -> None:
    """Write the wish for later starts unless it is already the remembered one."""
    # Remembered even when ``duckdb`` is missing and the store stays off now. Without a file the
    # default after installing the extra is already "on", so the file matters exactly when an
    # earlier "off" is remembered: the user's latest wish must replace it, or installing the extra
    # would bring the store up off although they last asked for it on. The same goes for "off".
    if await asyncio.to_thread(read_remembered, directory) is on:
        return
    if not await asyncio.to_thread(remember, directory, on):
        notes.append(
            f"The choice could not be remembered ({directory} is not writable), so it lasts only "
            "until this server stops."
        )


async def _report(
    switch: StoreSwitch, changed: bool, notes: list[str], now: datetime | None
) -> StoreSettingsResult:
    """The result: the current store's state, the preference and the notes."""
    current = switch.holder.current
    settings = switch.settings
    installed = duckdb_installed()
    remembered = await asyncio.to_thread(read_remembered, settings.store_dir)
    # ``status`` opens the file (read-only, bounded) only while the store is on: a ``NullStore``
    # and a store that switched itself off answer without touching it. The read itself may find
    # the file unusable and switch the store off, so the state is taken from what it returns.
    status = await current.status()
    if status.active:
        reason = switch.on_reason
    elif isinstance(current, DuckDBStore):
        reason = f"switched itself off after a problem: {status.reason}"
    else:
        reason = status.reason or "off"
    if not installed:
        notes.append(
            f"The duckdb extra is not installed, so the store stays off. Install it with "
            f"{INSTALL_COMMAND} and restart the server."
        )
    # Counts only from a store that is on; the others hold none.
    held = status if status.active else None
    counters = None if held is None else held.counters
    return StoreSettingsResult(
        active=held is not None,
        reason=reason,
        changed=changed,
        environment=settings.store,
        remembered=_word(remembered),
        duckdb_installed=installed,
        path=str(settings.store_dir / STORE_FILE_NAME),
        laws_with_amendment_data=None if held is None else held.laws_with_analysis,
        catalogue_rows=None if held is None else held.catalogue_rows,
        catalogue_replaced_at=None if held is None else held.catalogue_replaced_at,
        skipped=None
        if counters is None
        else StoreSkips(
            reads_skipped=counters.reads_skipped,
            writes_dropped=counters.writes_dropped,
            queue_full=counters.queue_full,
            timed_out=counters.timed_out,
            failed=counters.failed,
        ),
        note=" ".join(notes) or None,
        # No BOE data and no update stamp of the BOE in this result; the provenance is the same
        # as the saved-search management tools give, so every result carries the attribution.
        provenance=Provenance(generated_at=utc_now(now)),
    )
