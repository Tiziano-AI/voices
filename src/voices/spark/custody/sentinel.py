"""What the living DGX Spark service watches beside its job: the host's handover notice, memory, and the host's status.

:class:`NoticeReader` reads ``~/.local/state/dgx/gpu-slot-handover.json`` as the host does. It opens the folder
without following a link and requires it to be this user's with mode 0700 (the host's own rule), opens the notice
from it without following a link or blocking, and keeps the file checks: a regular file of this user, private, with
one link and at most 64 KiB, holding one JSON line with exactly ``grant``, ``requested_by``, ``requested_at`` and
``reason``. ``requested_at`` must be a finite number (``1e999`` reads as infinity, and an integer too large for a
float overflows); the grant must be one the host accepts, never ``.`` or ``..``. A missing folder or file is no
notice; an unsafe folder or file, or a malformed notice, is a fault.

:class:`Sentinel` reads it every ``notice_every`` seconds. A notice naming the held grant latches the handover,
whatever its age: the host clears it by grant on release, and a recovered admission reuses an old one. Each completed
read tells custody whether the notice can be trusted; until the first clean read, after a faulty one, and once no
read has completed recently, nothing new is admitted. While an exchange with the worker is under way the sentinel also
reads memory, and latches a ``now`` drain on pressure since the exchange began.

:class:`Observer` reads the host's ``status`` outside the slot mutex every ``status_every`` seconds while a grant is
held or a hold-off may run: a studio waiting behind the held grant latches stepping aside after the exchange under
way, and every reading feeds the hold-off and names who holds the GPU for a waiting job.
"""

import errno
import math
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from voices.domain.errors import MemoryReadingError
from voices.spark.custody.courtesy import Courtesy
from voices.spark.custody.custody import Custody, Drain
from voices.spark.lane_setup import handed_over, pressured, stepping_aside
from voices.spark.memory import Memory, MemoryReading, pressure
from voices.spark.slot_cli import OWNER, SlotCli, SlotStatus, SlotUncertain, json_line

DGX_STATE: Final = Path("~/.local/state/dgx")
NOTICE: Final = "gpu-slot-handover.json"
MAX_NOTICE_BYTES: Final = 64 * 1024
NOTICE_KEYS: Final = frozenset(("grant", "requested_by", "requested_at", "reason"))
_FOLDER: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


@dataclass(frozen=True, slots=True)
class Notice:
    """A handover notice the host would accept. ``reason`` is the host's text, to show and never to parse."""

    grant: str
    requested_by: str
    requested_at: float
    reason: str


@dataclass(frozen=True, slots=True)
class NoticeFault:
    """A notice that cannot be trusted; ``why`` completes "The DGX Spark's handover notice <path> ..."."""

    why: str


class NoticeReader:
    """The host's handover notice ``name`` in its state folder ``folder``."""

    def __init__(self, folder: Path = DGX_STATE, name: str = NOTICE) -> None:
        self.folder = folder.expanduser()
        self.name = name

    @property
    def path(self) -> Path:
        return self.folder / self.name

    def read(self) -> Notice | NoticeFault | None:
        """The notice, None when there is none, or why it cannot be trusted; never through a link."""
        try:
            folder = os.open(self.folder, _FOLDER)
        except FileNotFoundError:
            return None
        except OSError as error:
            return NoticeFault(f"is in a folder that cannot be opened safely ({_said(error)})")
        try:
            info = os.fstat(folder)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                mode = stat.S_IMODE(info.st_mode)
                return NoticeFault(f"is in a folder that is not this user's private folder (mode {mode:04o})")
            return self._read(folder)
        finally:
            os.close(folder)

    def _read(self, folder: int) -> Notice | NoticeFault | None:
        try:
            fd = os.open(self.name, _FILE, dir_fd=folder)
        except FileNotFoundError:
            return None
        except OSError as error:
            return NoticeFault(
                "is a symbolic link" if error.errno == errno.ELOOP else f"cannot be opened ({_said(error)})"
            )
        try:
            unsafe = _unsafe(os.fstat(fd))
            if unsafe is not None:
                return NoticeFault(unsafe)
            data = b""
            while len(data) <= MAX_NOTICE_BYTES and (chunk := os.read(fd, MAX_NOTICE_BYTES + 1 - len(data))):
                data += chunk
        except OSError as error:
            return NoticeFault(f"cannot be read ({_said(error)})")
        finally:
            os.close(fd)
        return NoticeFault("is larger than 64 KiB") if len(data) > MAX_NOTICE_BYTES else _decode(data)


class Sentinel:
    """The handover notice and memory, read every ``notice_every`` seconds."""

    def __init__(self, custody: Custody, reader: NoticeReader, memory: Memory) -> None:
        self._custody = custody
        self._reader = reader
        self._memory = memory
        self._baseline: tuple[int, MemoryReading] | None = None  # The memory figures as an exchange began.

    def look(self) -> None:
        """One completed attempt: read the notice, then memory while an exchange is under way."""
        seen = self._reader.read()
        self._custody.noticed(seen.why if isinstance(seen, NoticeFault) else None)
        held = self._custody.held
        if isinstance(seen, Notice) and held is not None and seen.grant == held.grant:
            self._custody.latch(held.grant, Drain("handover", handed_over(seen.reason)))
        self._watch_memory()

    def run(self) -> None:
        custody = self._custody
        while not custody.stopping:
            self.look()
            _rest(custody, custody.clock() + custody.times.notice_every)

    def _watch_memory(self) -> None:
        exchange = self._custody.exchange()
        if exchange is None:
            self._baseline = None
            return
        ticket, grant = exchange
        try:
            now = self._memory.read()
        except MemoryReadingError:
            why = "Voices can no longer read this machine's memory figures"
        else:
            if self._baseline is None or self._baseline[0] != ticket:
                self._baseline = (ticket, now)
            why = pressure(self._baseline[1], now)
        if why is not None:
            self._custody.latch(grant, Drain("memory", pressured(why)))


class Observer:
    """The host's status, read outside the slot mutex. ``holding_off`` says when a hold-off ends, or None."""

    def __init__(
        self, custody: Custody, cli: SlotCli, courtesy: Courtesy, holding_off: Callable[[], float | None]
    ) -> None:
        self._custody = custody
        self._cli = cli
        self._courtesy = courtesy
        self._holding_off = holding_off

    def wanted(self) -> bool:
        """Whether a status is worth reading now: a grant is held and not yet given back, or a hold-off may run."""
        held = self._custody.held
        return (held is not None and held.phase != "acknowledged") or self._holding_off() is not None

    def look(self) -> None:
        """Read one status; step aside for a studio waiting behind the held grant."""
        status = self._cli.status()
        custody = self._custody
        self._courtesy.saw(status, custody.clock())
        busy = isinstance(status, SlotStatus) and status.state == "busy"
        custody.observed(status.owner if busy and isinstance(status, SlotStatus) else None)
        held = custody.held
        studio = None if held is None else waiting_studio(status, held.grant)
        if held is not None and studio is not None:
            custody.latch(held.grant, Drain("step_aside", stepping_aside(studio), studio))

    def run(self) -> None:
        custody = self._custody
        while not custody.stopping:
            if self.wanted():
                self.look()
                _rest(custody, custody.clock() + custody.times.status_every)
            else:
                custody.wait(custody.clock() + custody.times.status_every)  # A new grant wakes it.


def waiting_studio(status: SlotStatus | SlotUncertain, grant: str) -> str | None:
    """The studio a status names waiting behind Voices, only when it says Voices holds the slot under ``grant``; an
    unclear status, a host before revision 3, ``unresolved`` or any other state names none."""
    if not isinstance(status, SlotStatus) or status.state != "held" or status.grant != grant:
        return None
    return next((owner for owner in status.waiting_owners if owner != OWNER), None)


def valid_grant(value: object) -> bool:
    """A grant id the host accepts, of either studio: 1 to 128 characters, no ``..``, path parts, controls or
    spaces."""
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or value in (".", "..") or ".." in value:
        return False
    return not any(char in "/\\" or ord(char) < 32 or ord(char) == 127 or char.isspace() for char in value)


def _rest(custody: Custody, until: float) -> None:
    """Wait until ``until`` whatever changes meanwhile; a stop ends it."""
    while custody.clock() < until and not custody.stopping:
        custody.wait(until)


def _unsafe(info: os.stat_result) -> str | None:
    if not stat.S_ISREG(info.st_mode):
        return "is not a plain file"
    if info.st_uid != os.getuid():
        return "belongs to another user"
    if info.st_mode & 0o077:
        return "can be read or changed by other users"
    if info.st_nlink != 1:
        return "has a second name (a hard link)"
    if info.st_size > MAX_NOTICE_BYTES:
        return "is larger than 64 KiB"
    return None


def _decode(data: bytes) -> Notice | NoticeFault:
    doc = json_line(data)
    if isinstance(doc, str):
        return NoticeFault("is not one JSON object")
    if set(doc) != NOTICE_KEYS:
        return NoticeFault("does not hold exactly a grant, a requester, a time and a reason")
    grant, requested_by, requested_at, reason = doc["grant"], doc["requested_by"], doc["requested_at"], doc["reason"]
    if (
        not valid_grant(grant)
        or not isinstance(requested_by, str)
        or not requested_by.strip()
        or not isinstance(reason, str)
        or not reason.strip()
        or not isinstance(requested_at, int | float)
        or isinstance(requested_at, bool)
    ):
        return NoticeFault("holds a grant, requester, time or reason the DGX host would refuse")
    try:
        when = float(requested_at)
    except OverflowError:
        when = math.inf
    if not math.isfinite(when):
        return NoticeFault("holds a time no clock can reach")
    assert isinstance(grant, str)
    return Notice(grant, requested_by, when, reason)


def _said(error: OSError) -> str:
    return error.strerror or str(error)
