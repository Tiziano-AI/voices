"""The DGX Spark's lane: one GPU-slot grant at a time, one worker under it, and the grant given back.

:class:`SlotLane` records a grant, asks the host with it, starts a worker only once admitted, opens the worker's
barrier only once its bind is admitted, loads the job's roles and runs its calls. Each exchange with the worker passes
the dispatch gate, so a handover notice that lands as it starts still stops it; after each one the host's status says
whether another studio waits. Keeping and giving back the grant is :class:`~voices.spark.lane_hold.LaneHold`'s: the
quiet period, ``release_now``, the handover watchdog, stepping aside and settling. ``docs/spark-lane.md`` owns this.
"""

import signal
from collections.abc import Callable
from typing import Final

from voices.domain.engine_contracts import ROLES, Role
from voices.domain.errors import (
    EngineStoppedError,
    GenerationError,
    InsufficientMemoryError,
    SlotRefusedError,
    WorkerExitAmbiguousError,
    WorkerGoneError,
)
from voices.jobs.lane import Attempt, LaneInterruption
from voices.spark import lane_setup as said
from voices.spark.handover import DispatchClosed, Drain, HoldOff, NoticeFault, holds
from voices.spark.lane_hold import LaneHold
from voices.spark.lane_setup import worker_identity
from voices.spark.lane_watch import Watch
from voices.spark.memory import HOST_FLOOR, LOAD_PEAK, ask_need, start_need
from voices.spark.slot_cli import Admit, Refuse, SlotStatus, SlotUncertain, Wait
from voices.spark.worker_process import WorkerProcess
from voices.spark_worker.protocol import Frame

TERMINATED: Final = ("exited", -signal.SIGTERM)  # A worker that SIGTERM ended, which the service never sends it.


class SlotLane(LaneHold):
    """The DGX Spark service's lane over the host's ``gpu-slot`` command, its grant record and one worker.

    ``phase`` is ``idle`` (no grant), ``asking`` (a grant recorded and asked for, kept across the host's waits),
    ``bound`` (a worker bound to the grant and open) or ``settling`` (a grant to give back once any worker is reaped).
    """

    # The runner's side.

    def ensure_worker(self, attempt: Attempt) -> None:
        self._idle = False
        self._start()
        with self._in_hand_until_leaving(attempt), self._turn(attempt):
            try:
                while not self._ready_for(attempt.roles):
                    self._step(attempt)
            finally:
                if self._phase == "asking":  # A job that stops waiting gives its grant back: settled, never kept.
                    self._phase = "settling"

    def call[T](self, attempt: Attempt, fn: Callable[[], T]) -> T:
        with self._in_hand_until_leaving(attempt), self._turn(attempt):
            self._look()
            if not self._ready_for(attempt.roles):
                if self._gate.drain is not None:
                    self._drop_worker()
                raise self._requeue()  # The worker went, or may take nothing new, since ensure_worker.
            self._serving = attempt
            try:
                return fn()
            finally:
                self._serving = None
                if self._gate.drain is not None:
                    self._drop_worker()  # Reclaimed or stepping aside: the call under way was the last.

    def request(self, frame: Frame) -> Frame:
        """Send one request to the worker for the lane call under way, ending it on cancel, memory pressure or a
        handover; then read whether another studio waits for the GPU."""
        attempt, worker = self._serving, self._worker
        if attempt is None or not self._mutex.locked():
            raise RuntimeError("Worker requests run only inside a lane call.")
        if worker is None or self._phase != "bound":
            raise self._requeue()
        reply = self._exchange(attempt, lambda: worker.request(frame, self._settings.call_within))
        self._check_waiters()
        return reply

    # One step towards a worker that serves the attempt.

    def _step(self, attempt: Attempt) -> None:
        if attempt.cancelled.is_set():
            raise EngineStoppedError(said.CANCELLED_WAITING)
        self._look()
        if self._gate.drain is not None and self._phase in ("asking", "bound"):
            self._drop_worker()
        now, fault = self._clock.now(), self._gate.fault
        if self._phase == "settling":
            due = self._release_due()
            if now < due:  # Looked at again within notice_every: a handover hurries the next release.
                attempt.wait(*self._settling())
                self._pause(attempt, min(due - now, self._settings.notice_every))
            else:
                self._settle()
        elif fault is not None:  # Nothing new is asked, started or loaded until the notice can be read.
            attempt.wait("dgx_handover", said.notice_fault(self._notices.path, fault.why))
            self._pause(attempt, self._settings.notice_every)
        elif self._phase == "bound":
            missing = attempt.roles - self._loaded
            if missing:  # With none missing, the worker is ready once this step's look found the gate open.
                self._load(attempt, min(missing, key=ROLES.index))
        elif self._hold is not None:
            self._holding_off(attempt, self._hold)
        elif now < self._next_ask:
            attempt.wait(*self._waiting)
            self._pause(attempt, self._next_ask - now)
        else:
            self._ask(attempt)

    def _ask(self, attempt: Attempt) -> None:
        if self._phase == "idle":
            total = self._memory.read().total
            need = ask_need(attempt.roles)
            if need + HOST_FLOOR > total:
                raise InsufficientMemoryError(said.too_little_memory(total, need))
            self._record = self._grants.record()  # Durable before the host first hears of it.
            self._gate.hold(self._record.grant)
            self._phase = "asking"
        grant = self._grant()
        answer = self._cli.reserve(grant)
        if isinstance(answer, Admit):
            self._admitted(attempt)
        elif isinstance(answer, Refuse):
            self._phase = "settling"
            self._cadence("slot_wait", said.refused(answer.reason), None)
            raise SlotRefusedError(said.refused(answer.reason))
        else:
            holder = self._holder(answer)
            self._cadence("slot_wait", said.slot_wait(answer, holder), holder)

    def _admitted(self, attempt: Attempt) -> None:
        """The host admitted the grant: check the notice and memory, start the worker behind its barrier, bind it."""
        self._look()
        closed = self._gate.closed()
        if isinstance(closed, Drain):
            self._phase = "settling"  # Reclaimed as soon as admitted: no worker starts.
            self._settle()
            return
        if closed is not None:
            return  # The notice cannot be read: no worker starts, and the same grant asks again once it can.
        first = min(attempt.roles, key=ROLES.index)
        try:
            available, need = self._memory.read().available, start_need(first)
            if available < need + HOST_FLOOR:
                self._phase = "settling"  # No worker started: the release keeps whatever the host yielded.
                self._cadence("memory_short", said.memory_short(available, need, said.STARTING_NEEDS), None)
                self._settle()
                return
            attempt.wait("loading_model", said.STARTING)
            self._serve(self._setup.start())
            assert self._worker is not None
            self._bind(attempt, self._worker)
        except BaseException:
            self._drop_worker()
            raise

    def _bind(self, attempt: Attempt, worker: WorkerProcess) -> None:
        grant, began = self._grant(), self._clock.now()
        while True:
            answer = self._cli.bind(grant, worker.pid)
            if isinstance(answer, Admit):
                break
            self._look()
            if (
                isinstance(answer, Wait)
                and answer.code == "host_changing"
                and self._gate.closed() is None
                and self._clock.now() + self._settings.bind_every <= began + self._settings.bind_within
            ):  # The host is changing hands, not reclaiming this grant: the bind goes again, the barrier stays shut.
                attempt.wait("slot_wait", said.slot_wait(answer, None))
                if not self._clock.wait(attempt.cancelled, self._settings.bind_every):
                    continue
            self._drop_worker()  # Killed and reaped, still behind its barrier, before anything is released.
            self._end_worker()
            if attempt.cancelled.is_set():
                raise EngineStoppedError(said.CANCELLED_WAITING)
            if isinstance(answer, Refuse):
                self._cadence("slot_wait", said.refused(answer.reason), None)
                raise SlotRefusedError(said.refused(answer.reason))
            self._cadence("slot_wait", said.slot_wait(answer, None), None)
            self._settle()
            return
        while isinstance(fault := self._gate.closed(), NoticeFault):  # Bound, behind its barrier, until readable.
            attempt.wait("dgx_handover", said.notice_fault(self._notices.path, fault.why))
            self._pause(attempt, self._settings.notice_every)
            self._look()
        ready = self._exchange(attempt, lambda: worker.open(grant, self._settings.open_within))
        self._runtime = worker_identity(worker.hello, ready)
        self._phase = "bound"

    def _load(self, attempt: Attempt, role: Role) -> None:
        worker = self._worker
        assert worker is not None
        available, need = self._memory.read().available, LOAD_PEAK[role]
        if available < need + HOST_FLOOR:
            self._drop_worker()
            self._end_worker()
            self._cadence("memory_short", said.memory_short(available, need, said.model(role)), None)
            self._settle()
            return
        attempt.wait("loading_model", said.loading(role))
        reply = self._exchange(attempt, lambda: worker.request(self._setup.load(role), self._settings.load_within))
        if reply["ok"] is not True:
            raise GenerationError(f"The speech engine could not load {said.model(role)}: {reply['message']}")
        self._loaded.add(role)
        self._check_waiters()

    def _holding_off(self, attempt: Attempt, hold: HoldOff) -> None:
        """After stepping aside: no ask until a status shows that studio holding the slot, or the hold-off ends."""
        now = self._clock.now()
        if hold.until > now >= self._next_status:
            self._next_status = now + self._settings.status_every
            if holds(self._cli.status(), hold.studio):
                self._hold = None
                return
        if now >= hold.until:
            self._hold = None
            return
        attempt.wait("stepping_aside", said.holding_off(hold.studio, self._settings.hold_off), hold.studio)
        self._pause(attempt, min(hold.until, self._next_status) - now)

    def _holder(self, answer: Wait | SlotUncertain) -> str | None:
        """Who holds the GPU, read once after the host said it is in use; never beside a reserve."""
        if not isinstance(answer, Wait) or answer.code != "gpu_in_use":
            return None
        status = self._cli.status()
        return status.owner if isinstance(status, SlotStatus) and status.state == "busy" else None

    # One exchange with the worker, watched.

    def _exchange[T](self, attempt: Attempt, send: Callable[[], T]) -> T:
        """Send one exchange through the dispatch gate, watched; raise :class:`LaneInterruption` when the gate is
        closed, or the watch ended the worker for a reason outside the job."""
        worker = self._worker
        assert worker is not None
        self._look()
        watch = Watch(attempt, worker, self._memory, self._settings)
        try:
            with self._gate.dispatch(watch):
                result = watch.run(send)
        except DispatchClosed as closed:
            if isinstance(closed.why, Drain):
                self._drop_worker()
            raise self._interruption(closed.why) from None
        except (WorkerGoneError, WorkerExitAmbiguousError) as error:
            self._drop_worker()
            ending = self._ending(attempt, watch, error)
            if ending is None:
                raise
            raise ending from error
        if watch.halted is not None:
            self._drop_worker()  # The answer came before the stop took the worker: it stands.
        self._last_used = self._clock.now()
        return result

    def _ending(
        self, attempt: Attempt, watch: Watch, error: WorkerGoneError | WorkerExitAmbiguousError
    ) -> Exception | None:
        """What a worker that ended mid-request means for the job, when it is more than the worker's own ending.

        A SIGTERM from outside the service is a stop of the service's unit, which systemd sends to the worker and
        the service at once: the job goes back to the queue as it would at the restart that follows."""
        halted = watch.halted
        if attempt.cancelled.is_set() or (halted is not None and halted[0] == "cancelled"):
            return EngineStoppedError(said.CANCELLED_RUNNING)
        if halted is not None and halted[0] == "handover":
            return LaneInterruption("dgx_handover", halted[1])
        if halted is None and isinstance(error, WorkerGoneError) and (error.ending, error.status) == TERMINATED:
            return LaneInterruption("service_restarted", said.TERMINATED)
        if halted is not None:
            text = halted[1]
        else:
            why = watch.pressure()  # The kernel may have ended it for memory.
            if why is None:
                return None
            text = said.pressured(why)
        self._cadence("memory_short", text, None)
        return LaneInterruption("memory_short", text)
