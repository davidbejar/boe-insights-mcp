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
for this process at once and remembers the wish for later processes, or previews and deletes the
stored gazette days that no tool has read since a date (``store.Store.delete_gazette_days``;
only gazette days, never the catalogue or the analyses).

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
import re
import secrets
import stat
import threading
import time
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path

from boe_insights_mcp.clock import madrid_day_start, madrid_today, utc_now
from boe_insights_mcp.schemas import (
    GazetteDeletionReport,
    Provenance,
    StoredGazette,
    StoreSettingsResult,
    StoreSkips,
    StoreSwitchValue,
)
from boe_insights_mcp.settings import Settings
from boe_insights_mcp.store import (
    STORE_FILE_NAME,
    DuckDBStore,
    GazetteDeletion,
    NullStore,
    StoreStatus,
    create_store,
    duckdb_installed,
    make_private_directories,
    resolve_store,
)
from boe_insights_mcp.storework import StoreHolder

__all__ = [
    "CHOICE_FILE_NAME",
    "CHOICE_FORMAT",
    "FLUSH_LIMIT",
    "INSTALL_COMMAND",
    "MAX_CHOICE_BYTES",
    "STALE_TEMPORARY_AGE",
    "StoreSwitch",
    "forget_warnings",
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

FLUSH_LIMIT = 2.0
"""Seconds ``store_settings`` waits for this process's queued store writes before it previews or
deletes gazette days.

The same bound as ``storework.SHUTDOWN_GRACE``, for the same reason: one write takes about 16 ms
and a catalogue replacement about 0.3 s (api-notes, "DuckDB file locking"), so a normal backlog
lands well inside it, and a user waiting for an answer is not kept long by a file that is stuck.
"""

_SWITCHED_ON = "switched on with store_settings"
_SWITCHED_OFF = "switched off with store_settings"
_ENVIRONMENT_VARIABLE = "BOE_INSIGHTS_STORE"

# What may be opened, and how. The preference file sits beside the store's DuckDB file, whose lock
# is a POSIX lock: closing ANY descriptor of that file in this process drops it (api-notes, "Lock
# lost by an unrelated open"), and the store's thread may hold a connection at that moment. A
# symbolic or hard link named ``store-choice.json`` that leads to ``store.duckdb`` or its WAL would
# make an ordinary open-and-close of the preference do exactly that. So:
#   - the name is first examined with ``lstat`` (no link followed, nothing opened): only a regular
#     file with one name (``st_nlink == 1``) owned by this user goes further. A hard link IS the
#     store's file, so the harm would be done by opening it at all; no check after the open could
#     undo it, which is why this check comes before the open and not only after it;
#   - it is then opened with ``O_NOFOLLOW`` (a symlink swapped in meanwhile fails with ``ELOOP``)
#     and ``O_NONBLOCK`` (a named pipe swapped in does not wait for a writer, which would hang the
#     server's start), and ``fstat`` on the descriptor must show a regular, single-named, own file
#     too. What is left is a hard link swapped in between the ``lstat`` and the open, which needs
#     write access to the user's own private directory.
# The store's counts in a report come from the store object, which opens its file the way it must.
_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)
# ``O_EXCL`` refuses any existing name, a dangling symlink included, so a new temporary file is
# never reached through a link; ``O_NOFOLLOW`` says the same where it exists.
_CREATE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)
_TEMPORARY = re.compile(r"\.store-choice-[A-Za-z0-9_]+\.tmp")
_TEMPORARY_TRIES = 100

_TWO_NAMES = "it has other names (hard links)"
_LINK_TRIES = 5
_LINK_PAUSE = 0.002

STALE_TEMPORARY_AGE = 60.0
"""Seconds after which a leftover temporary file is a killed writer's and is removed.

A write takes milliseconds from creating its temporary file to renaming it, so a younger one may
belong to another process writing right now; removing it would make that write fail.
"""

# Problems already logged, as (path, problem): each is a warning once per process, not once per
# read (a report reads the file once or twice). Reads run on worker threads, hence the lock.
_WARNED: set[tuple[str, str]] = set()
_WARNED_LOCK = threading.Lock()


def forget_warnings() -> None:
    """Forget which problems were logged (tests)."""
    with _WARNED_LOCK:
        _WARNED.clear()


def _warn_once(path: Path, problem: str) -> None:
    """Log that the choice in ``path`` is ignored because of ``problem``, once per process."""
    key = (str(path), problem)
    with _WARNED_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    _LOG.warning("ignoring the remembered store choice in %s: %s", path, problem)


def _choice_text(on: bool) -> str:
    """The file's whole content for ``on``."""
    return json.dumps({"format": CHOICE_FORMAT, "store": "on" if on else "off"}) + "\n"


def _unsafe(status: os.stat_result, *, open_already: bool = False) -> str | None:
    """Why a file with ``status`` must not be read as the choice, or ``None`` when it may.

    ``open_already``: ``status`` is from ``fstat`` on an open descriptor.
    """
    if not stat.S_ISREG(status.st_mode):
        return "not a regular file"
    # An open file may have lost its only name since (no names: ``remember`` in another process
    # renamed a newer choice over it), which is still the old choice and nobody else's file.
    names_allowed = (0, 1) if open_already else (1,)
    if status.st_nlink not in names_allowed:
        return _TWO_NAMES
    if hasattr(os, "geteuid") and status.st_uid != os.geteuid():
        return "owned by another user"
    return None


def read_remembered(directory: Path) -> bool | None:
    """The remembered choice in ``directory``: ``True`` on, ``False`` off, ``None`` for none.

    Never raises, never blocks for long and creates nothing. Anything but a regular file with one
    name, owned by this user, that this program could have written (missing, a link, a pipe,
    unreadable, too long, not JSON, an unknown format or value) is ``None``.
    """
    path = directory / CHOICE_FILE_NAME
    outcome: bool | str | None = None
    for attempt in range(_LINK_TRIES):
        if attempt:
            time.sleep(_LINK_PAUSE)
        outcome = _read_once(path)
        # Two names can be a rename by ``remember`` in another thread or process caught in the
        # middle: on APFS (observed while building this, a reader racing a writer saw
        # ``st_nlink == 2`` about once in a hundred reads) the file briefly counts both its
        # temporary name and the target's. That settles at once; a real hard link does not, and
        # after the last try (about 8 ms in all) it is refused like any other problem.
        if outcome != _TWO_NAMES:
            break
    if isinstance(outcome, str):
        _warn_once(path, outcome)
        return None
    return outcome


def _read_once(path: Path) -> bool | str | None:
    """One try at reading the choice in ``path``: the choice, ``None`` (no file) or a problem."""
    try:
        seen = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        return f"cannot be examined ({error.strerror})"
    problem = _unsafe(seen)
    if problem is not None:
        return problem
    try:
        descriptor = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as error:
        # ``ELOOP`` among them: a symlink put there since the ``lstat``.
        return f"cannot be opened ({error.strerror})"
    try:
        opened = os.fstat(descriptor)
        # Checked again on what was actually opened. It may be another file than the ``lstat``
        # saw (``remember`` in another process renames a new file over the name at any moment);
        # that is fine as long as it passes the same test.
        problem = _unsafe(opened, open_already=True)
        if problem is not None:
            return problem
        raw = _read_at_most(descriptor, MAX_CHOICE_BYTES + 1)
    except OSError as error:
        return f"cannot be read ({error.strerror})"
    finally:
        os.close(descriptor)
    return _parse(raw)


def _read_at_most(descriptor: int, limit: int) -> bytes:
    """Up to ``limit`` bytes from ``descriptor``, stopping at the end of the file."""
    chunks: list[bytes] = []
    size = 0
    while size < limit:
        chunk = os.read(descriptor, limit - size)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def _parse(raw: bytes) -> bool | str:
    """The choice ``raw`` holds, or why it is not exactly a file of this format (a ``str``)."""
    if len(raw) > MAX_CHOICE_BYTES:
        return "longer than this program writes"
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        # ``UnicodeDecodeError`` and ``JSONDecodeError`` are both ``ValueError``.
        return "not JSON"
    if not isinstance(data, dict):
        return "not a JSON object"
    version = data.get("format")
    # ``type(...) is int``: JSON ``true`` is a Python ``bool``, which ``isinstance`` takes for 1.
    if type(version) is not int or version != CHOICE_FORMAT:
        return "a format this version does not know"
    store = data.get("store")
    if store == "on":
        return True
    if store == "off":
        return False
    return "neither on nor off"


def remember(directory: Path, on: bool) -> bool:
    """Write the choice ``on`` to ``directory``; ``True`` when it was written. Never raises.

    Missing directories are created with mode 0o700 (an existing one is left as it is) and the
    file has mode 0o600. The file is replaced atomically: a reader in another process sees the
    old choice or the new one, never part of a file. A link at the file's name is replaced, never
    written through. Temporary files that a killed writer left are removed first.
    """
    target = directory / CHOICE_FILE_NAME
    try:
        make_private_directories(directory)
        _remove_stale_temporaries(directory)
        descriptor, staged = _create_temporary(directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(_choice_text(on))
                handle.flush()
                # On disk before the rename, so a crash cannot leave the new name on empty data.
                os.fsync(handle.fileno())
            # A rename within one directory, which POSIX makes atomic. It acts on the name: a
            # symlink there is replaced by the new file and whatever it pointed to is untouched.
            os.replace(staged, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(staged)
            raise
    except Exception:
        _LOG.warning("could not remember the store choice in %s", directory, exc_info=True)
        return False
    return True


def _temporary_names() -> Iterator[str]:
    """Random names for temporary files, without end (tests replace it)."""
    while True:
        yield secrets.token_hex(8)


def _create_temporary(directory: Path) -> tuple[int, Path]:
    """Create a new temporary file in ``directory`` (mode 0o600) and return it, open for writing.

    Raises ``FileExistsError`` when every name tried was taken, ``OSError`` for anything else.
    """
    # Not ``tempfile.mkstemp``, which does the same, so that the flags are stated here, where the
    # reasoning about links is, and the temporary names follow the pattern the clean-up removes.
    # The mode is 0o600 from the first byte; a umask can only narrow it.
    for name, _ in zip(_temporary_names(), range(_TEMPORARY_TRIES), strict=False):
        candidate = directory / f".store-choice-{name}.tmp"
        try:
            return os.open(candidate, _CREATE_FLAGS, 0o600), candidate
        except FileExistsError:
            continue
    raise FileExistsError(f"no free temporary name in {directory}")


def _remove_stale_temporaries(directory: Path) -> None:
    """Remove this program's leftover temporary files from ``directory``; best effort.

    Only names of the temporary pattern, only regular files (a link or folder of that name is
    left), only this user's, only older than ``STALE_TEMPORARY_AGE``. Each is examined with
    ``lstat`` and removed with ``unlink``, by path: nothing is opened.
    """
    now = time.time()
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        if not _TEMPORARY.fullmatch(entry.name):
            continue
        try:
            status = entry.stat(follow_symlinks=False)
            if (
                stat.S_ISREG(status.st_mode)
                and (not hasattr(os, "geteuid") or status.st_uid == os.geteuid())
                and now - status.st_mtime > STALE_TEMPORARY_AGE
            ):
                os.unlink(entry.path)
        except OSError:
            _LOG.debug("could not remove %s", entry.path, exc_info=True)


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
    switch: StoreSwitch,
    wanted: StoreSwitchValue | None,
    *,
    delete_gazette_read_before: date | None = None,
    confirm: bool = False,
    now: datetime | None = None,
) -> StoreSettingsResult:
    """Report the store and, when asked, switch it or preview and delete gazette days.

    ``wanted`` switches the store and remembers the wish; an explicit ``BOE_INSIGHTS_STORE`` that
    disagrees with it wins, and nothing changes. ``delete_gazette_read_before`` previews the
    stored gazette days whose last-read stamp is before the start of that day in Madrid, and
    with ``confirm`` deletes them. The store's file itself is never deleted. Raises
    ``ValueError`` for ``confirm`` without a date and for a date together with ``wanted``, before
    anything is read or changed; never raises for a store or file problem (they are in the
    result).
    """
    _check_request(wanted, delete_gazette_read_before, confirm)
    # Everything under the lock, the deletion included: a switch in the middle could replace the
    # store between the flush and the deletion, or between the deletion and the report.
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
        deletion = None
        if delete_gazette_read_before is not None:
            deletion = await _delete_gazette_days(
                switch, delete_gazette_read_before, confirm, notes, utc_now(now)
            )
        return await _report(switch, changed, notes, now, deletion)


def _check_request(wanted: StoreSwitchValue | None, day: date | None, confirm: bool) -> None:
    """Raise ``ValueError`` for a combination of arguments that would have to be guessed at."""
    if confirm and day is None:
        raise ValueError(
            "confirm needs delete_gazette_read_before; call first without confirm to preview "
            "what would be deleted."
        )
    if day is not None and wanted is not None:
        # Which first, and whether to delete from the store being switched off or the one being
        # switched on, would be a guess; two calls leave no doubt.
        raise ValueError("switch the store and delete gazette days in separate calls.")


async def _delete_gazette_days(
    switch: StoreSwitch, day: date, confirm: bool, notes: list[str], now: datetime
) -> GazetteDeletionReport | None:
    """Preview, or with ``confirm`` delete, the gazette days not read since ``day`` began.

    ``None`` when the store could not answer, with the reason in ``notes``: never zeros that
    would read as "nothing to delete".
    """
    holder = switch.holder
    store = holder.current
    if not store.active:
        notes.append("The store is off, so no gazette days could be previewed or deleted.")
        return None
    # The start of the day in Madrid, the calendar of every gazette date in this server: "not
    # read since 1 December" keeps a day read at any time on 1 December, Madrid time.
    read_before = madrid_day_start(day)
    # The last-read stamps of calls that finished a moment ago may still be queued in the holder;
    # deciding before they land would take a day the user has just read for one never read. A
    # call still running has not queued its stamps yet (``GazetteLookup.finish`` does that), so
    # no flush covers it; its days are simply stored again the next time they are read.
    settled = await holder.flush_within(FLUSH_LIMIT)
    if confirm and not settled:
        notes.append(
            "Nothing was deleted: store writes, last-read times among them, were still waiting. "
            "Try again in a moment."
        )
        return None
    taken: GazetteDeletion | None = None
    try:
        if confirm:
            taken = await store.delete_gazette_days(read_before)
        else:
            taken = await store.preview_gazette_deletion(read_before)
    except Exception:
        # ``Store`` promises never to raise; one that does is read as "could not tell".
        _LOG.warning("store gazette deletion failed", exc_info=True)
    finally:
        if confirm:
            # Whatever it returned: a deletion the store stopped waiting for may still complete
            # (``Store.delete_gazette_days``), so any day the memo holds may be gone.
            holder.forget_reads()
    if taken is None:
        if confirm:
            notes.append(
                "The deletion could not be confirmed (the store is busy or failing); it may still "
                "complete. Call store_settings again to see what is stored."
            )
        else:
            notes.append(
                "The store is busy or failing, so the deletion could not be previewed; nothing "
                "was deleted."
            )
        return None
    if not settled:
        notes.append(
            "Some store writes had not landed yet, so this preview may count days read moments ago."
        )
    if day > madrid_today(now):
        notes.append(
            "That date is after today, so it covers every stored gazette day, those read today "
            "included."
        )
    notes.append(_deletion_note(taken, confirm))
    return GazetteDeletionReport(
        read_before=day,
        deleted=confirm,
        days=taken.days,
        items=taken.items,
        first_day=taken.first_day,
        last_day=taken.last_day,
    )


def _deletion_note(taken: GazetteDeletion, confirm: bool) -> str:
    """What to say about a preview or a deletion that answered."""
    if not taken.days:
        done = "nothing was deleted" if confirm else "nothing would be deleted"
        return f"No stored gazette day was last read before that date, so {done}."
    if confirm:
        days = "1 gazette day" if taken.days == 1 else f"{taken.days} gazette days"
        items = "1 item" if taken.items == 1 else f"{taken.items} items"
        # Nothing about space: deleting part of the days did not shrink the file when measured
        # (``store._delete_gazette_days``), so the result gives the size now and no more.
        return (
            f"Deleted {days} and their {items}. The catalogue and the amendment data were not "
            "touched."
        )
    return (
        "Nothing was deleted. To delete these days, call again with the same date and confirm "
        "true, once the user agrees."
    )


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
    switch: StoreSwitch,
    changed: bool,
    notes: list[str],
    now: datetime | None,
    deletion: GazetteDeletionReport | None = None,
) -> StoreSettingsResult:
    """The result: the current store's state, the preference, the deletion and the notes."""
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
    # A file of an older version reads as empty until a write upgrades it, although its law
    # data is all there: zeros would read as "lost", so there are no counts, and a note says why.
    counted = None if held is None or held.older_version else held
    if held is not None and held.older_version:
        notes.append(
            "The store's file was written by an earlier version of this server: its data is "
            "kept, and is counted once the next write upgrades the file."
        )
    return StoreSettingsResult(
        active=held is not None,
        reason=reason,
        changed=changed,
        environment=settings.store,
        remembered=_word(remembered),
        duckdb_installed=installed,
        path=str(settings.store_dir / STORE_FILE_NAME),
        laws_with_amendment_data=None if counted is None else counted.laws_with_analysis,
        catalogue_rows=None if counted is None else counted.catalogue_rows,
        catalogue_replaced_at=None if counted is None else counted.catalogue_replaced_at,
        gazette=_stored_gazette(counted),
        file_bytes=None if held is None else held.file_bytes,
        gazette_deletion=deletion,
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


def _stored_gazette(status: StoreStatus | None) -> StoredGazette | None:
    """The gazette part of the report, or ``None`` when the counts are not known."""
    if status is None or status.gazette_days is None or status.gazette_items is None:
        return None
    oldest = status.gazette_oldest_read_at
    return StoredGazette(
        days=status.gazette_days,
        items=status.gazette_items,
        first_day=status.gazette_first_day,
        last_day=status.gazette_last_day,
        # A Madrid date, like the cut-off it helps to choose.
        oldest_read_on=None if oldest is None else madrid_today(oldest),
    )
