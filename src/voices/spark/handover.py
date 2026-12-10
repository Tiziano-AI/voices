"""The DGX host's handover notice, a studio waiting behind Voices, and the gate that orders both with dispatch.

When a DGX start needs the GPU a studio holds, the host writes ``~/.local/state/dgx/gpu-slot-handover.json`` naming
that studio's grant, then waits up to 30 seconds for the GPU back. :class:`NoticeFile` reads it as the host does: a
regular file of this user, private, with one link and at most 64 KiB, holding exactly ``grant``, ``requested_by``,
``requested_at`` (seconds since the epoch) and ``reason``. A notice for the lane's grant at most 30 seconds old
(one dated ahead counts as new) drains the lane; one for another grant, or older, changes nothing; one that cannot be
validated stops new dispatch and ends nothing, and the lane shows why.

``gpu-slot status --owner voices`` names the studios waiting behind the holder. :func:`waiting_studio` reads one
behind Voices' own grant: the lane then lets its worker go after the current worker call, and :func:`holds` tells it
when that studio has the slot, ending the hold-off on its next ask.

:class:`DispatchGate` makes dispatch and draining one order: a dispatch either registers its exchange before a drain
begins, and the drain ends that exchange, or it sees the drain and sends nothing. ``docs/spark-lane.md`` owns this.
"""

import errno
import os
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol

from voices.spark.slot_cli import OWNER, Owner, SlotStatus, SlotUncertain, json_line

NOTICE: Final = Path("~/.local/state/dgx/gpu-slot-handover.json")
HANDOVER_WITHIN: Final = 30.0  # The host waits this long after its notice for the GPU back.
RELEASE_MARGIN: Final = 3.0  # Of that, what is kept for releasing once the worker is reaped.
MAX_NOTICE_BYTES: Final = 64 * 1024
NOTICE_KEYS: Final = frozenset(("grant", "requested_by", "requested_at", "reason"))
_READ: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

DrainCode = Literal["dgx_handover", "stepping_aside"]
HaltKind = Literal["cancelled", "memory", "handover"]


@dataclass(frozen=True, slots=True)
class Notice:
    """A handover notice the host would accept. ``reason`` is the host's text, to show and never to parse."""

    grant: str
    requested_by: str
    requested_at: float
    reason: str


@dataclass(frozen=True, slots=True)
class NoticeFault:
    """A notice that cannot be validated; ``why`` completes "The DGX host's handover notice <path> ..."."""

    why: str


class NoticeFile:
    """The host's handover notice at ``path``, judged by ``wall``, the clock the host dates it with."""

    def __init__(self, path: Path = NOTICE, *, wall: Callable[[], float] = time.time) -> None:
        self.path = path.expanduser()
        self.wall = wall

    def read(self) -> Notice | NoticeFault | None:
        """The notice, None when there is none, or why it cannot be validated; it never follows a link."""
        try:
            fd = os.open(self.path, _READ)
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno == errno.ELOOP:
                return NoticeFault("is a symbolic link")
            return NoticeFault(f"cannot be opened ({error.strerror or error})")
        try:
            info = os.fstat(fd)
            unsafe = _unsafe(info)
            if unsafe is not None:
                return NoticeFault(unsafe)
            data = b""
            while len(data) <= MAX_NOTICE_BYTES and (chunk := os.read(fd, MAX_NOTICE_BYTES + 1 - len(data))):
                data += chunk
        except OSError as error:
            return NoticeFault(f"cannot be read ({error.strerror or error})")
        finally:
            os.close(fd)
        return NoticeFault("is larger than 64 KiB") if len(data) > MAX_NOTICE_BYTES else _decode(data)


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
        not isinstance(grant, str)
        or not _grant_id(grant)
        or not isinstance(requested_by, str)
        or not requested_by.strip()
        or not isinstance(reason, str)
        or not reason.strip()
        or not isinstance(requested_at, int | float)
        or isinstance(requested_at, bool)
    ):
        return NoticeFault("holds a grant, requester, time or reason the DGX host would refuse")
    try:
        return Notice(grant, requested_by, float(requested_at), reason)
    except OverflowError:
        return NoticeFault("holds a time no clock can reach")


def _grant_id(value: str) -> bool:
    """A grant id the host accepts, of either studio: 1 to 128 characters, no path parts, controls or spaces."""
    if not 1 <= len(value) <= 128 or ".." in value:
        return False
    return not any(char in "/\\" or ord(char) < 32 or ord(char) == 127 or char.isspace() for char in value)


def notice_left(notice: Notice, grant: str, wall_now: float) -> float | None:
    """Seconds until the host stops waiting, when ``notice`` reclaims ``grant`` and is live: at most 30 seconds old,
    as the host counts it, with a notice dated ahead counted from now. None for another grant or an older notice."""
    age = wall_now - notice.requested_at
    if notice.grant != grant or age > HANDOVER_WITHIN:
        return None
    return HANDOVER_WITHIN - max(age, 0.0)


def waiting_studio(status: SlotStatus | SlotUncertain, grant: str) -> Owner | None:
    """The studio a status names as waiting behind Voices, only when it says Voices holds the slot under ``grant``.

    An unclear status, a host before revision 3 (its four-key status is unclear), ``unresolved`` or any other state
    names none: nothing is done on a status that does not say so.
    """
    if not isinstance(status, SlotStatus) or status.state != "held" or status.grant != grant:
        return None
    return next((owner for owner in status.waiting_owners if owner != OWNER), None)


def holds(status: SlotStatus | SlotUncertain, studio: Owner) -> bool:
    """Whether a status shows ``studio`` holding the slot."""
    return isinstance(status, SlotStatus) and status.state == "busy" and status.owner == studio


@dataclass(frozen=True, slots=True)
class Drain:
    """Why the worker under ``grant`` takes nothing new and goes: the DGX host reclaims the GPU (``dgx_handover``)
    or another studio waits for it (``stepping_aside``, for ``holder``).

    ``deadline`` (on ``time.monotonic``) is when a reclaimed worker must be reaped by, leaving the release its 3
    seconds of the host's 30; until ``hurry_until`` (on the lane's clock) an unconfirmed release goes again in a
    quarter second.
    """

    grant: str
    code: DrainCode
    text: str
    holder: Owner | None
    deadline: float | None
    hurry_until: float


@dataclass(frozen=True, slots=True)
class HoldOff:
    """After stepping aside for ``studio``: no ask until a status shows it holding the slot, or ``until`` passes."""

    studio: Owner
    until: float


class Stoppable(Protocol):
    def stop(self, deadline: float) -> int: ...


class Halting(Protocol):
    def halt(self, kind: HaltKind, text: str, deadline: float | None = None) -> None: ...


class DispatchClosed(Exception):
    """Nothing new may reach the worker: ``why`` is the drain under way, or the notice that cannot be validated."""

    def __init__(self, why: Drain | NoticeFault) -> None:
        super().__init__(why)
        self.why = why


class DispatchGate:
    """What a handover can reach (the recorded grant, its worker, the exchange under way) and what closes dispatch.

    The lane changes the grant and worker on its turn; the watchdog begins a drain from its own thread. One lock
    orders those with every dispatch, so a drain either finds the exchange it must end or closes dispatch first.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._grant: str | None = None
        self._worker: Stoppable | None = None
        self._watch: Halting | None = None
        self._drain: Drain | None = None
        self._fault: NoticeFault | None = None

    @property
    def grant(self) -> str | None:
        with self._lock:
            return self._grant

    @property
    def drain(self) -> Drain | None:
        with self._lock:
            return self._drain

    @property
    def fault(self) -> NoticeFault | None:
        with self._lock:
            return self._fault

    def closed(self) -> Drain | NoticeFault | None:
        """Why nothing new may be dispatched, or None."""
        with self._lock:
            return self._drain or self._fault

    def hold(self, grant: str) -> None:
        """A grant is recorded: from now on a notice for it drains the lane."""
        with self._lock:
            self._grant, self._drain = grant, None

    def serve(self, worker: Stoppable | None) -> None:
        """The worker started under the grant, or None once it is reaped."""
        with self._lock:
            self._worker = worker

    def settled(self) -> Drain | None:
        """The grant is back: forget it, its worker and its drain, and return that drain."""
        with self._lock:
            drain, self._drain = self._drain, None
            self._grant = self._worker = None
            return drain

    def saw(self, fault: NoticeFault | None) -> None:
        """The last read of the notice: a fault closes dispatch until a read that is not one."""
        with self._lock:
            self._fault = fault

    def begin(self, drain: Drain) -> tuple[Halting | None, Stoppable | None] | None:
        """Begin ``drain`` while its grant is the one held; a handover overrides stepping aside, never the reverse.

        Return the exchange under way and the worker, for the caller to end, or None when nothing began.
        """
        with self._lock:
            current = self._drain
            if drain.grant != self._grant:
                return None
            if current is not None and (current.code == "dgx_handover" or drain.code == current.code):
                return None
            self._drain = drain
            return self._watch, self._worker

    @contextmanager
    def dispatch(self, watch: Halting) -> Iterator[None]:
        """Register ``watch``'s exchange for the drain to end, unless dispatch is closed (:class:`DispatchClosed`)."""
        with self._lock:
            why = self._drain or self._fault
            if why is None:
                self._watch = watch
        if why is not None:
            raise DispatchClosed(why)
        try:
            yield
        finally:
            with self._lock:
                self._watch = None
