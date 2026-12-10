"""The living DGX Spark service's custody of its one GPU grant: the facts every lane thread decides by.

:class:`Custody` holds one grant at a time (:class:`Held`), from the moment its key is made until its record is
removed: its phase, its drain, the exchange under way with its worker, whether the queue is idle, and whether the
handover notice was read recently and cleanly. Its lock guards those facts alone: no I/O, slot command, wait or
callback runs under it. Everything that changes the slot or its record runs under the one
:class:`~voices.spark.custody.launch.SlotMutex`, ``mutex``: the caller takes it, then asks :meth:`Custody.may` (the
last look at custody), and holds it to the command's observed end.

A **drain** has an urgency. ``when_idle`` (the quiet period, the operator's ``release``) is latched only while the
queue is idle; ``after_exchange`` (stepping aside for a waiting studio) lets the exchange under way finish; ``now``
(the host's handover notice, memory, a cancel of the exchange under way, a failed start or worker) ends the worker at
once. A handover overrides the others; otherwise a more urgent drain replaces a less urgent one. Latching admits
nothing new for the grant and wakes the custodian, which alone ends a worker; latching never kills, so a cancel's
halt, run under the job book's lock, writes no ``cgroup.kill``.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Final, Literal

from voices.domain.engine_contracts import Role
from voices.jobs.latch import CancelSignal
from voices.jobs.model import WaitCode
from voices.spark.custody.launch import KILL_EVERY, Launch, Leader, SlotMutex
from voices.spark.custody.seam import boottime
from voices.spark.grant import GrantRecord
from voices.spark.lane_setup import CANCELLED_RUNNING, WorkerIdentity

Urgency = Literal["when_idle", "after_exchange", "now"]
DrainKind = Literal["release", "step_aside", "handover", "memory", "cancel", "failed"]
Phase = Literal["recording", "asking", "admitted", "bound", "open", "acknowledged"]
Clock = Callable[[], float]

_URGENCY: Final[dict[DrainKind, Urgency]] = {
    "release": "when_idle",
    "step_aside": "after_exchange",
    "handover": "now",
    "memory": "now",
    "cancel": "now",
    "failed": "now",
}
_RANK: Final[dict[Urgency, int]] = {"when_idle": 0, "after_exchange": 1, "now": 2}
_CODES: Final[dict[DrainKind, WaitCode]] = {
    "step_aside": "stepping_aside",
    "handover": "dgx_handover",
    "memory": "memory_short",
}
_NEVER: Final = float("-inf")
QUIET = "The GPU was idle for its quiet period, so Voices gave it back."
RELEASED = "Voices gave the GPU back because the queue is empty."
UNREAD = "has not been read yet"


@dataclass(frozen=True, slots=True)
class Times:
    """The living service's cadences and bounds, in seconds of the custody clock."""

    kill_every: float = KILL_EVERY  # The custodian ends a draining worker again this often until the proof holds.
    release_every: float = 10.0  # An unacknowledged release, or unfinished clean-up, goes again this often...
    release_soon: float = KILL_EVERY  # ...or this often while the host reclaims the GPU or a studio waits for it.
    notice_every: float = 1.0  # The sentinel reads the notice and memory this often; the custodian passes as often.
    notice_stale: float = 5.0  # No notice read completed for this long closes admission and stops watchdog pings.
    status_every: float = 5.0  # The observer reads the host's status this often while it has a reason to.
    quiet: float = 180.0  # A grant is kept this long after the queue went idle or its worker last answered.
    hello_within: float = 10.0
    open_within: float = 120.0  # Opening imports Torch and starts CUDA.
    load_within: float = 300.0
    call_within: float = 600.0
    bind_every: float = 2.0  # A bind answered host_changing goes again this often...
    bind_within: float = 10.0  # ...while the next would go within this long of the first.
    look: float = 0.1  # The longest a wait goes without looking at a cancel, a stop or the clock.


@dataclass(frozen=True, slots=True)
class Drain:
    """Why a grant admits nothing new and goes, and what a job waiting meanwhile reads: ``text``, and the studio
    ``holder`` it steps aside for."""

    kind: DrainKind
    text: str
    holder: str | None = None

    @property
    def urgency(self) -> Urgency:
        return _URGENCY[self.kind]

    @property
    def code(self) -> WaitCode:
        return _CODES.get(self.kind, "grant_unsettled")

    def over(self, current: "Drain | None") -> "Drain":
        """What stands once this drain is latched over ``current``."""
        if current is None or (self.kind == "handover" and current.kind != "handover"):
            return self
        if current.kind == "handover" or _RANK[self.urgency] <= _RANK[current.urgency]:
            return current
        return self


@dataclass(slots=True, eq=False)
class Context:
    """One grant's account, kept by each of its exchanges and readable after the grant is settled: the drain its
    worker was ended for, fixed when the custodian decided to end it, and the worker's runtime identity."""

    grant: str
    ended_for: Drain | None = None
    identity: WorkerIdentity | None = None


@dataclass(frozen=True, slots=True)
class Held:
    """The one grant custody holds. ``unsettled`` says why it is not released yet: what was not proved, or what the
    host answered. ``drained_at`` is when its first drain was latched."""

    record: GrantRecord
    launch: Launch
    context: Context
    phase: Phase = "recording"
    drain: Drain | None = None
    drained_at: float | None = None
    loaded: frozenset[Role] = frozenset()
    unsettled: str | None = None

    @property
    def grant(self) -> str:
        return self.record.grant


class Custody:
    """The facts of the one grant the living service holds; see the module text."""

    def __init__(self, times: Times = Times(), *, clock: Clock = boottime) -> None:
        self.times = times
        self.clock = clock
        self.mutex = SlotMutex()
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._version = 0
        self._held: Held | None = None
        self._exchange: tuple[int, str] | None = None  # The ticket and grant of the exchange under way.
        self._tickets = 0
        self._idle_since: float | None = clock()
        self._last_used = _NEVER
        self._release_asked = False
        self._stopping = False
        self._notice_fault: str | None = UNREAD
        self._notice_read = _NEVER
        self._holder: str | None = None

    @property
    def held(self) -> Held | None:
        with self._lock:
            return self._held

    @property
    def stopping(self) -> bool:
        with self._lock:
            return self._stopping

    @property
    def holder(self) -> str | None:
        """The studio the last status named holding the GPU, for a job waiting for it."""
        with self._lock:
            return self._holder

    def exchange(self) -> tuple[int, str] | None:
        with self._lock:
            return self._exchange

    # The handover notice, as the sentinel last read it.

    def noticed(self, fault: str | None, *, handover: tuple[str, Drain] | None = None) -> None:
        """The sentinel completed one read of the notice; ``fault`` says why it cannot be trusted, or None.
        When ``handover`` is given, it is latched under the same lock before any waiter wakes."""
        with self._lock:
            was = self._closed()
            self._notice_fault, self._notice_read = fault, self.clock()
            latched = handover is not None and self._latch(handover[0], handover[1])
            if not latched and self._closed() != was:
                self._notify()

    def closed(self) -> str | None:
        """Why admission is closed, completing "the DGX host's handover notice ...", or None: it was never read
        cleanly, its last read was faulty, or no read completed recently (a stale sentinel closes it by itself)."""
        with self._lock:
            return self._closed()

    def notice_fresh(self) -> bool:
        """Whether the sentinel's last completed read of the notice is recent."""
        with self._lock:
            return self.clock() - self._notice_read <= self.times.notice_stale

    def observed(self, holder: str | None) -> None:
        with self._lock:
            if holder != self._holder:
                self._holder = holder
                self._notify()

    # One grant's life.

    def begin(self, record: GrantRecord, launch: Launch) -> Held | None:
        """Hold a new grant whose key the caller made; None while one is held or the service stops."""
        with self._lock:
            if self._held is not None or self._stopping:
                return None
            self._held = Held(record, launch, Context(record.grant))
            self._last_used = self.clock()
            self._notify()
            return self._held

    def may(self, grant: str, phase: Phase, leader: int | None = None) -> bool:
        """The last look before a slot command or an exchange for ``grant``: it is held in ``phase`` (with
        ``leader`` its launched leader, when given), no drain is latched, admission is open, no stop was asked."""
        with self._lock:
            return self._may(grant, phase, leader)

    def advance(self, grant: str, before: Phase, after: Phase) -> bool:
        with self._lock:
            held = self._held
            if held is None or held.grant != grant or held.phase != before:
                return False
            self._held = replace(held, phase=after)
            self._notify()
            return True

    def opened(self, grant: str, identity: WorkerIdentity) -> bool:
        """The worker's barrier opened: its identity stands for every reply under this grant."""
        with self._lock:
            held = self._held
            if held is None or held.grant != grant or held.phase != "bound":
                return False
            held.context.identity = identity
            self._held = replace(held, phase="open")
            self._notify()
            return True

    def loaded(self, grant: str, role: Role) -> None:
        with self._lock:
            held = self._held
            if held is not None and held.grant == grant:
                self._held = replace(held, loaded=held.loaded | {role})

    def latch(self, grant: str, drain: Drain) -> bool:
        """Latch ``drain`` on ``grant`` while it is held and not acknowledged released; True when it changed what
        stands. Admission for ``grant`` closes, and the custodian wakes."""
        with self._lock:
            return self._latch(grant, drain)

    def halt(self, ticket: int) -> None:
        """A person cancelled the job whose exchange ``ticket`` is: latch a ``now`` drain on its grant, only while
        that exact exchange is under way. Runs under the job book's lock, so it ends nothing itself."""
        with self._lock:
            if self._exchange is not None and self._exchange[0] == ticket:
                self._latch(self._exchange[1], Drain("cancel", CANCELLED_RUNNING))

    def ending(self) -> Held | None:
        """The held grant whose worker the custodian ends now, with the reason fixed in its context when not yet:
        under a ``now`` or ``when_idle`` drain at once, under ``after_exchange`` once no exchange is under way."""
        with self._lock:
            held = self._held
            if held is None or held.drain is None or held.phase == "acknowledged":
                return None
            if held.drain.urgency == "after_exchange" and self._exchange is not None:
                return None
            if held.context.ended_for is None:
                held.context.ended_for = held.drain
            return held

    def acknowledged(self, grant: str) -> None:
        """The host acknowledged the release of ``grant``: only local clean-up remains."""
        with self._lock:
            held = self._held
            if held is not None and held.grant == grant:
                self._held = replace(held, phase="acknowledged", unsettled=None)
                self._notify()

    def unsettled(self, grant: str, why: str) -> None:
        with self._lock:
            held = self._held
            if held is not None and held.grant == grant and held.unsettled != why:
                self._held = replace(held, unsettled=why)
                self._notify()

    def settled(self, grant: str) -> None:
        """The grant's record is gone: nothing is held, and a new grant may follow."""
        with self._lock:
            if self._held is not None and self._held.grant == grant:
                self._held = None
                self._notify()

    # Exchanges with the worker.

    def ticket(self) -> int:
        """A number for the next exchange, before its dispatch is permitted, so its halt can name it."""
        with self._lock:
            self._tickets += 1
            return self._tickets

    def enter(self, ticket: int, grant: str, phase: Phase, leader: int | None = None) -> bool:
        """Register exchange ``ticket`` on ``grant``'s worker, as :meth:`may` allows; False otherwise."""
        with self._lock:
            if self._exchange is not None or not self._may(grant, phase, leader):
                return False
            self._exchange = (ticket, grant)
            return True

    def leave(self, ticket: int) -> None:
        with self._lock:
            if self._exchange is not None and self._exchange[0] == ticket:
                self._exchange = None
                self._last_used = self.clock()
                self._notify()

    # The queue.

    def busy(self) -> None:
        with self._lock:
            self._idle_since = None

    def idle(self) -> None:
        """The queue is empty: a ``release_now`` asked meanwhile, or a grant with no open worker, goes now."""
        with self._lock:
            self._idle_since = self.clock()
            asked, self._release_asked = self._release_asked, False
            held = self._held
            if held is not None and (asked or held.phase != "open"):
                self._latch(held.grant, Drain("release", RELEASED))
            self._notify()

    def release_now(self) -> None:
        """Give the grant back at once while the queue is idle, or as soon as it is."""
        with self._lock:
            if self._idle_since is None:
                self._release_asked = True
            elif self._held is not None:
                self._latch(self._held.grant, Drain("release", RELEASED))

    def quiet(self) -> float | None:
        """Latch the quiet period's drain once it is over; return when it ends, or None when it is not running."""
        with self._lock:
            held = self._held
            if held is None or held.drain is not None or self._idle_since is None or held.phase == "acknowledged":
                return None
            ends = max(self._last_used, self._idle_since) + self.times.quiet
            if self.clock() < ends:
                return ends
            self._latch(held.grant, Drain("release", QUIET))
            return None

    def stop(self) -> None:
        """The service stops: nothing new is admitted, and every wait ends. Nothing is ended or released: the
        process's death is the cut-off, and the unit's stop-time settle gives the GPU back."""
        with self._lock:
            self._stopping = True
            self._notify()

    def wait(self, until: float, cancelled: CancelSignal | None = None) -> None:
        """Wait until ``until`` on the custody clock, until any fact changes or a stop, or until ``cancelled`` is set,
        looked at every ``look`` seconds."""
        with self._changed:
            version = self._version
            while self._version == version and not self._stopping:
                left = until - self.clock()
                if left <= 0 or (cancelled is not None and cancelled.is_set()):
                    return
                self._changed.wait(min(left, self.times.look))

    def _may(self, grant: str, phase: Phase, leader: int | None) -> bool:
        held = self._held
        return (
            held is not None
            and held.grant == grant
            and held.phase == phase
            and held.drain is None
            and not self._stopping
            and self._closed() is None
            and (leader is None or held.launch.state == Leader(leader))
        )

    def _latch(self, grant: str, drain: Drain) -> bool:
        held = self._held
        if held is None or held.grant != grant or held.phase == "acknowledged":
            return False
        stands = drain.over(held.drain)
        if stands is held.drain:
            return False
        held.launch.drain()  # No launch is admitted for this grant from now on.
        at = held.drained_at if held.drained_at is not None else self.clock()
        self._held = replace(held, drain=stands, drained_at=at)
        self._notify()
        return True

    def _closed(self) -> str | None:
        if self._notice_fault is not None:
            return self._notice_fault
        if self.clock() - self._notice_read > self.times.notice_stale:
            return f"has not been read for over {self.times.notice_stale:g} s"
        return None

    def _notify(self) -> None:
        self._version += 1
        self._changed.notify_all()
