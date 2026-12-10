"""Holding the DGX Spark's GPU slot, and every way the lane gives it back.

:class:`LaneHold` is the part of :class:`~voices.spark.lane.SlotLane` that keeps the recorded grant and the worker
under it, and lets them go: a grant settled until the host confirms it, an idle worker after its quiet period or on
``release_now``, a worker the DGX host reclaims with a handover notice, and one another studio waits for. Two threads
act beside the job runner: the watchdog reads the handover notice every second and ends a reclaimed worker at once,
and the keeper acts whenever no job holds the turn. The turn, one mutex, lets one thread act on the grant and the
worker at a time; :class:`~voices.spark.handover.DispatchGate` orders dispatch with draining.
``docs/spark-lane.md`` owns this.
"""

import random
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Literal

from voices.domain.engine_contracts import Role
from voices.domain.errors import EngineStoppedError, VoicesError, WorkerExitAmbiguousError
from voices.jobs.lane import Attempt, LaneInterruption
from voices.jobs.model import WaitCode
from voices.runtime_identity import RuntimeIdentity
from voices.spark import lane_setup as said
from voices.spark.grant import GrantRecord, Grants
from voices.spark.handover import (
    RELEASE_MARGIN,
    DispatchGate,
    Drain,
    HoldOff,
    Notice,
    NoticeFault,
    NoticeFile,
    notice_left,
    waiting_studio,
)
from voices.spark.lane_setup import LaneClock, LaneSettings, MonotonicClock, WorkerSetup
from voices.spark.memory import Memory
from voices.spark.slot_cli import Released, SlotCli
from voices.spark.worker_process import WorkerProcess

Phase = Literal["idle", "asking", "bound", "settling"]


class LaneHold:
    """The grant, its worker, and their release. ``notices`` is the host's handover notice (its usual path and
    ``time.time`` when None)."""

    def __init__(
        self,
        cli: SlotCli,
        grants: Grants,
        setup: WorkerSetup,
        memory: Memory,
        *,
        clock: LaneClock | None = None,
        settings: LaneSettings | None = None,
        jitter: Callable[[float, float], float] = random.uniform,
        notices: NoticeFile | None = None,
    ) -> None:
        self._cli = cli
        self._grants = grants
        self._setup = setup
        self._memory = memory
        self._clock = clock if clock is not None else MonotonicClock()
        self._settings = settings if settings is not None else LaneSettings()
        self._jitter = jitter
        self._notices = notices if notices is not None else NoticeFile()
        self._gate = DispatchGate()
        self._record: GrantRecord | None = grants.recorded()
        self._phase: Phase = "settling" if self._record is not None else "idle"
        if self._record is not None:
            self._gate.hold(self._record.grant)  # An earlier service's: a notice for it hurries its release.
        self._worker: WorkerProcess | None = None
        self._loaded: set[Role] = set()
        self._runtime: RuntimeIdentity | None = None
        self._next_ask = float("-inf")
        self._tried = float("-inf")  # When the last release went, or the last stop that could not reap.
        self._next_status = float("-inf")
        self._last_used = float("-inf")  # When the worker last answered an exchange: the quiet period runs from it.
        self._waiting: tuple[WaitCode, str, str | None] = ("slot_wait", "", None)
        self._unsettled = said.unsettled(None)
        self._hold: HoldOff | None = None
        self._serving: Attempt | None = None
        self._in_hand: Attempt | None = None  # The attempt ensure_worker or call holds, which stop ends.
        self._leaving = threading.Event()  # The service stops: every attempt goes back to the queue.
        self._mutex = threading.Lock()  # The turn: whoever holds it alone acts on the grant and the worker.
        self._idle = True
        self._release_asked = False
        self._closed = False
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._keeper: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None
        self._kick_lock = threading.Lock()

    @property
    def phase(self) -> Phase:
        return self._phase

    @property
    def runtime(self) -> RuntimeIdentity:
        """The identity of the worker opened last: the one whose answer the call under way reads."""
        if self._runtime is None:
            raise RuntimeError("The lane has no open worker.")
        return self._runtime

    @property
    def setup(self) -> WorkerSetup:
        return self._setup

    def idle(self) -> None:
        """The queue is empty: an idle worker is let go once its quiet period after its last call is over."""
        self._idle = True
        self._kick()

    def release_now(self) -> None:
        """Let an idle worker go at once; one serving the queue goes as soon as the queue is empty."""
        self._release_asked = True
        self._kick()

    def settle(self, stop: threading.Event, report: Callable[[str], None] | None = None) -> bool:
        """Give back a grant an earlier service recorded, before this one serves: release it until the host
        confirms, however long it answers ``wait``, every ``release_every`` seconds (every ``release_soon`` while a
        handover notice for it is live), telling ``report`` why after each try that did not settle it. False once
        ``stop`` is set."""
        self._start()
        with self._mutex:
            while not self._settle():
                if report is not None:
                    report(self._unsettled)
                if self._clock.wait(stop, self._release_due() - self._clock.now()):
                    return False
            return True

    def stop(self) -> None:
        """The service stops: end the attempt in hand through its cancel event, as a restart, and take no new one;
        either goes back to the queue (``service_restarted``). :meth:`close` follows once the runner has stopped."""
        self._leaving.set()
        attempt = self._in_hand
        if attempt is not None:
            attempt.cancelled.set()

    def close(self) -> None:
        """Stop the keeper and the watchdog, end the worker and try once to give the grant back; a record the host
        has not confirmed stays for the next start. Call it after the runner has stopped."""
        self._closed = True
        self._stopping.set()
        self._wake.set()
        for thread in (self._keeper, self._watchdog):
            if thread is not None:
                thread.join()
        with self._mutex:
            self._drop_worker()
            with suppress(VoicesError):
                self._settle()

    # What the host says: its handover notice, and who waits behind Voices.

    def _look(self) -> None:
        """Read the handover notice now. A live one for the recorded grant ends its worker at once, reaped within
        the host's 30 s less the 3 s its release keeps; one that cannot be validated only closes dispatch."""
        seen = self._notices.read()
        self._gate.saw(seen if isinstance(seen, NoticeFault) else None)
        grant = self._gate.grant
        if not isinstance(seen, Notice) or grant is None:
            return
        left = notice_left(seen, grant, self._notices.wall())
        if left is None:
            return
        deadline = time.monotonic() + max(0.0, left - RELEASE_MARGIN)
        drain = Drain(grant, "dgx_handover", said.handed_over(seen.reason), None, deadline, self._clock.now() + left)
        begun = self._gate.begin(drain)
        if begun is None:
            return
        watch, worker = begun
        if watch is not None:
            watch.halt("handover", drain.text, deadline)  # The exchange under way ends, and says why.
        elif worker is not None:
            with suppress(VoicesError):
                worker.stop(deadline)
        self._kick()

    def _check_waiters(self) -> None:
        """At a worker-call boundary or while the worker idles, on the turn and so never beside a reserve: read the
        host's status, and when another studio waits behind Voices' grant, step aside for it. The worker then takes
        nothing new and goes once the call under way is over."""
        grant = self._gate.grant
        if grant is None or self._phase != "bound":
            return
        now = self._clock.now()
        self._next_status = now + self._settings.status_every
        studio = waiting_studio(self._cli.status(), grant)
        if studio is not None:
            hurry = now + self._settings.hold_off
            self._gate.begin(Drain(grant, "stepping_aside", said.stepping_aside(studio), studio, None, hurry))

    # Ending the worker and giving the grant back.

    def _settle(self) -> bool:
        """One try: end a worker not yet reaped, then release the grant once. True once nothing is recorded (after
        stepping aside, the next ask is then held off); otherwise the next try is due at :meth:`_release_due`."""
        record = self._record
        try:
            self._end_worker()
            answer = self._grants.settle(record, 0.0) if record is not None else None
        except WorkerExitAmbiguousError as error:
            answer = error
        now = self._clock.now()
        if answer is None or isinstance(answer, Released):
            drain = self._gate.settled()
            if drain is not None and drain.holder is not None:
                self._hold, self._next_status = HoldOff(drain.holder, now + self._settings.hold_off), now
            self._record, self._phase, self._tried = None, "idle", float("-inf")
            return True
        self._unsettled = said.unsettled(answer)
        self._tried = now
        return False

    def _release_due(self) -> float:
        """When the next try goes: ``release_every`` after the last, or ``release_soon`` while the host reclaims the
        grant or a studio waits for it."""
        drain = self._gate.drain
        soon = drain is not None and self._clock.now() < drain.hurry_until
        return self._tried + (self._settings.release_soon if soon else self._settings.release_every)

    def _end_worker(self) -> None:
        """End and reap the worker, by a handover's deadline while it lies ahead; raise
        :class:`WorkerExitAmbiguousError`, keeping it, if it cannot be reaped."""
        worker = self._worker
        if worker is not None:
            drain, now = self._gate.drain, time.monotonic()
            deadline = None if drain is None else drain.deadline
            worker.stop(deadline if deadline is not None and deadline > now else now + self._settings.stop_within)
            self._serve(None)

    def _drop_worker(self) -> None:
        """Dispatch nothing more to the worker; its grant is settled once it is reaped."""
        if self._phase != "idle":
            self._phase = "settling"
        self._loaded.clear()
        if self._worker is not None and self._worker.status is not None:
            self._serve(None)

    def _serve(self, worker: WorkerProcess | None) -> None:
        self._worker = worker
        self._gate.serve(worker)

    def _cadence(self, code: WaitCode, text: str, holder: str | None) -> None:
        """After any wait or memory release the next ask comes 10 to 20 s later, never sooner and never growing."""
        low, high = self._settings.ask_after
        self._waiting = (code, text, holder)
        self._next_ask = self._clock.now() + self._jitter(low, high)

    def _settling(self) -> tuple[WaitCode, str, str | None]:
        """What a job waiting on a release reads: the handover or the step aside under way, else the host's words."""
        drain = self._gate.drain
        if drain is None:
            return "grant_unsettled", self._unsettled, None
        return drain.code, drain.text, drain.holder

    def _requeue(self) -> LaneInterruption:
        """Why an attempt goes back to the queue before its call: a drain or notice fault, else the last wait."""
        why = self._gate.closed()
        if why is not None:
            return self._interruption(why)
        code, text, holder = self._waiting
        return LaneInterruption(code, text or said.REQUEUED, holder)

    def _interruption(self, why: Drain | NoticeFault) -> LaneInterruption:
        if isinstance(why, Drain):
            return LaneInterruption(why.code, why.text, why.holder)
        return LaneInterruption("dgx_handover", said.notice_fault(self._notices.path, why.why))

    def _ready_for(self, roles: frozenset[Role]) -> bool:
        return self._phase == "bound" and roles <= self._loaded and self._gate.closed() is None

    def _grant(self) -> str:
        assert self._record is not None
        return self._record.grant

    # The turn, the keeper and the watchdog.

    @contextmanager
    def _in_hand_until_leaving(self, attempt: Attempt) -> Iterator[None]:
        """Hold ``attempt`` as the one :meth:`stop` ends; once the service stops, however it ended, it goes back."""
        self._in_hand = attempt
        try:
            if self._leaving.is_set():
                raise LaneInterruption("service_restarted", said.LEAVING)
            yield
        except LaneInterruption:
            raise
        except Exception as error:
            if not self._leaving.is_set():
                raise
            raise LaneInterruption("service_restarted", said.LEAVING) from error
        finally:
            self._in_hand = None

    @contextmanager
    def _turn(self, attempt: Attempt) -> Iterator[None]:
        while not self._mutex.acquire(timeout=self._settings.watch_every):
            if attempt.cancelled.is_set():
                raise EngineStoppedError(said.CANCELLED_WAITING)
        try:
            yield
        finally:
            self._mutex.release()
            if self._phase == "settling" or self._gate.drain is not None:
                self._kick()  # After the turn is free, so the keeper can take it.

    def _pause(self, attempt: Attempt, seconds: float) -> None:
        if self._clock.wait(attempt.cancelled, seconds):
            raise EngineStoppedError(said.CANCELLED_WAITING)

    def _start(self) -> None:
        """Start the watchdog once: until ``close`` it reads the handover notice every ``notice_every`` seconds."""
        with self._kick_lock:
            if self._watchdog is None and not self._closed:
                self._watchdog = threading.Thread(target=self._watch_notice, name="voices-lane-watchdog", daemon=True)
                self._watchdog.start()

    def _watch_notice(self) -> None:
        while not self._stopping.wait(self._settings.notice_every):
            with suppress(VoicesError):
                self._look()

    def _kick(self) -> None:
        with self._kick_lock:
            if self._keeper is None and not self._closed:
                self._keeper = threading.Thread(target=self._keep, name="voices-lane-keeper", daemon=True)
                self._keeper.start()
        self._wake.set()

    def _keep(self) -> None:
        """While no job holds the turn: let a worker go when its time comes, then give the grant back."""
        while not self._closed:
            self._wake.clear()
            try:
                due = self._housekeep()
            except VoicesError:  # A damaged record or state folder: the next job reports it; try again later.
                due = self._settings.release_every
            if due is None:
                self._wake.wait()
            else:
                self._clock.wait(self._wake, due)

    def _housekeep(self) -> float | None:
        """Seconds until the keeper has something to do again, or None until it is woken."""
        if self._closed or not self._mutex.acquire(blocking=False):
            return None  # Whoever holds the turn settles what it leaves, or wakes the keeper.
        try:
            if self._gate.drain is not None and self._phase in ("asking", "bound"):
                self._drop_worker()  # Reclaimed by the host, or a studio waits: the grant goes back now.
            if self._phase == "bound" and self._idle:
                due = self._quiet(self._clock.now())
                if due is not None:
                    return due
            elif self._idle:
                self._release_asked = False  # No worker to let go.
            if self._phase != "settling":
                return None
            if self._clock.now() >= self._release_due() and self._settle():
                return None
            return self._release_due() - self._clock.now()
        finally:
            self._mutex.release()

    def _quiet(self, now: float) -> float | None:
        """For an idle worker: seconds until it is next looked at, or None once it is let go, at the end of its
        quiet period, on ``release_now`` or for a studio a status shows waiting (read every ``status_every``)."""
        ends = self._last_used + self._settings.quiet
        if not self._release_asked and now < ends:
            if now >= self._next_status:
                self._check_waiters()
            if self._gate.drain is None:
                return min(ends, self._next_status) - now
        self._release_asked = False
        self._drop_worker()
        return None
