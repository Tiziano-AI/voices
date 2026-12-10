"""The DGX Spark's lane: one GPU-slot grant at a time, one worker under it, and the grant given back.

:class:`SlotLane` records a grant, asks the host with it, starts a worker only once admitted, opens the worker's
barrier only once its bind is admitted, loads the job's roles and runs its calls. While the queue is idle a keeper
thread ends the worker and releases the grant until the host confirms; a grant found at start is settled, never
adopted. One mutex, the turn, keeps the runner and the keeper from acting at once. ``docs/spark-lane.md`` owns this.
"""

import random
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Literal

from voices.domain.engine_contracts import ROLES, Role
from voices.domain.errors import (
    EngineStoppedError,
    GenerationError,
    InsufficientMemoryError,
    SlotRefusedError,
    VoicesError,
    WorkerExitAmbiguousError,
    WorkerGoneError,
)
from voices.jobs.lane import Attempt, LaneInterruption
from voices.jobs.model import WaitCode
from voices.runtime_identity import RuntimeIdentity
from voices.spark import lane_setup as said
from voices.spark.grant import GrantRecord, Grants
from voices.spark.lane_setup import LaneClock, LaneSettings, MonotonicClock, WorkerSetup, worker_identity
from voices.spark.lane_watch import Watch
from voices.spark.memory import HOST_FLOOR, LOAD_PEAK, Memory, ask_need, start_need
from voices.spark.slot_cli import Admit, Refuse, Released, SlotCli, SlotStatus, SlotUncertain, Wait
from voices.spark.worker_process import WorkerProcess
from voices.spark_worker.protocol import Frame

Phase = Literal["idle", "asking", "bound", "settling"]


class SlotLane:
    """The DGX Spark service's lane over the host's ``gpu-slot`` command, its grant record and one worker.

    ``phase`` is ``idle`` (no grant), ``asking`` (a grant recorded and asked for, kept across the host's waits),
    ``bound`` (a worker bound to the grant and open) or ``settling`` (a grant to give back once any worker is reaped).
    """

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
    ) -> None:
        self._cli = cli
        self._grants = grants
        self._setup = setup
        self._memory = memory
        self._clock = clock if clock is not None else MonotonicClock()
        self._settings = settings if settings is not None else LaneSettings()
        self._jitter = jitter
        self._record: GrantRecord | None = grants.recorded()
        self._phase: Phase = "settling" if self._record is not None else "idle"
        self._worker: WorkerProcess | None = None
        self._loaded: set[Role] = set()
        self._runtime: RuntimeIdentity | None = None
        self._next_ask = float("-inf")
        self._next_release = float("-inf")
        self._waiting: tuple[WaitCode, str, str | None] = ("slot_wait", "", None)
        self._unsettled = said.unsettled(None)
        self._serving: Attempt | None = None
        self._watch: Watch | None = None  # The exchange under way: its halt() is the seam a DGX handover drains by.
        self._mutex = threading.Lock()  # The turn: whoever holds it alone acts on the grant and the worker.
        self._idle = True
        self._closed = False
        self._wake = threading.Event()
        self._keeper: threading.Thread | None = None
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

    # The runner's side.

    def ensure_worker(self, attempt: Attempt) -> None:
        self._idle = False
        with self._turn(attempt):
            try:
                while not self._ready_for(attempt.roles):
                    self._step(attempt)
            finally:
                if self._phase == "asking":  # A job that stops waiting gives its grant back: settled, never kept.
                    self._phase = "settling"

    def call[T](self, attempt: Attempt, fn: Callable[[], T]) -> T:
        with self._turn(attempt):
            if not self._ready_for(attempt.roles) or self._dispatch_closed():
                raise self._requeue()  # The worker went, or may take nothing new, since ensure_worker.
            self._serving = attempt
            try:
                return fn()
            finally:
                self._serving = None

    def request(self, frame: Frame) -> Frame:
        """Send one request to the worker for the lane call under way, ending it on cancel or memory pressure."""
        attempt, worker = self._serving, self._worker
        if attempt is None or not self._mutex.locked():
            raise RuntimeError("Worker requests run only inside a lane call.")
        if worker is None or self._phase != "bound" or self._dispatch_closed():
            raise self._requeue()
        return self._exchange(attempt, lambda: worker.request(frame, self._settings.call_within))

    def idle(self) -> None:
        self._idle = True
        self._kick()

    def release_now(self) -> None:
        self._kick()

    def settle(self, stop: threading.Event) -> bool:
        """Give back a grant an earlier service recorded, before this one serves: release it every
        ``release_every`` seconds until the host confirms, however long it answers ``wait``. False once ``stop``."""
        with self._mutex:
            while not self._settle():
                if self._clock.wait(stop, self._settings.release_every):
                    return False
            return True

    def close(self) -> None:
        """Stop the keeper, end the worker and try once to give the grant back; a record the host has not
        confirmed stays for the next start. Call it after the runner has stopped."""
        self._closed = True
        self._wake.set()
        if self._keeper is not None:
            self._keeper.join()
        with self._mutex:
            self._drop_worker()
            with suppress(VoicesError):
                self._settle()

    # One step towards a worker that serves the attempt.

    def _step(self, attempt: Attempt) -> None:
        if attempt.cancelled.is_set():
            raise EngineStoppedError(said.CANCELLED_WAITING)
        now = self._clock.now()
        if self._phase == "settling":
            if now < self._next_release:
                attempt.wait("grant_unsettled", self._unsettled)
                self._pause(attempt, self._next_release - now)
            else:
                self._settle()
        elif self._phase == "bound":
            self._load(attempt, min(attempt.roles - self._loaded, key=ROLES.index))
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
        """The host admitted the grant: check memory, start the worker behind its barrier, bind it."""
        first = min(attempt.roles, key=ROLES.index)
        try:
            available, need = self._memory.read().available, start_need(first)
            if available < need + HOST_FLOOR:
                self._phase = "settling"  # No worker started: the release keeps whatever the host yielded.
                self._cadence("memory_short", said.memory_short(available, need, said.STARTING_NEEDS), None)
                self._settle()
                return
            attempt.wait("loading_model", said.STARTING)
            self._worker = self._setup.start()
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
            if (
                isinstance(answer, Wait)
                and answer.code == "host_changing"
                and not self._dispatch_closed()
                and self._clock.now() + self._settings.bind_every <= began + self._settings.bind_within
            ):  # The host is changing hands: the bind is sent again with the worker still behind its barrier.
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

    def _holder(self, answer: Wait | SlotUncertain) -> str | None:
        """Who holds the GPU, read once after the host said it is in use; never beside a reserve."""
        if not isinstance(answer, Wait) or answer.code != "gpu_in_use":
            return None
        status = self._cli.status()
        return status.owner if isinstance(status, SlotStatus) and status.state == "busy" else None

    # Ending the worker and giving the grant back.

    def _settle(self) -> bool:
        """One try: end a worker not yet reaped, then release the grant once. True once nothing is recorded;
        otherwise the next try is due ``release_every`` seconds from now."""
        try:
            self._end_worker()
            record = self._record
            answer = self._grants.settle(record, 0.0) if record is not None else None
        except WorkerExitAmbiguousError as error:
            answer = error
        if answer is None or isinstance(answer, Released):
            self._record = None
            self._phase = "idle"
            return True
        self._unsettled = said.unsettled(answer)
        self._next_release = self._clock.now() + self._settings.release_every
        return False

    def _end_worker(self) -> None:
        """End and reap the worker; raise :class:`WorkerExitAmbiguousError`, keeping it, if it cannot be reaped."""
        worker = self._worker
        if worker is not None:
            worker.stop(time.monotonic() + self._settings.stop_within)
            self._worker = None

    def _drop_worker(self) -> None:
        """Dispatch nothing more to the worker; its grant is settled once it is reaped."""
        if self._phase != "idle":
            self._phase = "settling"
        self._loaded.clear()
        if self._worker is not None and self._worker.status is not None:
            self._worker = None

    def _cadence(self, code: WaitCode, text: str, holder: str | None) -> None:
        """After any wait or memory release the next ask comes 10 to 20 s later, never sooner and never growing."""
        low, high = self._settings.ask_after
        self._waiting = (code, text, holder)
        self._next_ask = self._clock.now() + self._jitter(low, high)

    def _dispatch_closed(self) -> bool:
        """Whether nothing new may reach the worker: the seam the DGX handover notice closes."""
        return False

    # One exchange with the worker, watched.

    def _exchange[T](self, attempt: Attempt, send: Callable[[], T]) -> T:
        worker = self._worker
        assert worker is not None
        watch = self._watch = Watch(attempt, worker, self._memory, self._settings)
        try:
            result = watch.run(send)
        except (WorkerGoneError, WorkerExitAmbiguousError) as error:
            self._drop_worker()
            ending = self._ending(attempt, watch)
            if ending is None:
                raise
            raise ending from error
        finally:
            self._watch = None
        if watch.halted is not None:
            self._drop_worker()  # The answer came before the stop took the worker: it stands.
        return result

    def _ending(self, attempt: Attempt, watch: Watch) -> Exception | None:
        """What a worker that ended mid-request means for the job, when it is more than the worker's own ending."""
        if attempt.cancelled.is_set() or (watch.halted is not None and watch.halted[0] == "cancelled"):
            return EngineStoppedError(said.CANCELLED_RUNNING)
        if watch.halted is not None:
            text = watch.halted[1]
        else:
            why = watch.pressure()  # The kernel may have ended it for memory.
            if why is None:
                return None
            text = said.pressured(why)
        self._cadence("memory_short", text, None)
        return LaneInterruption("memory_short", text)

    # The turn and the keeper.

    @contextmanager
    def _turn(self, attempt: Attempt) -> Iterator[None]:
        while not self._mutex.acquire(timeout=self._settings.watch_every):
            if attempt.cancelled.is_set():
                raise EngineStoppedError(said.CANCELLED_WAITING)
        try:
            yield
        finally:
            self._mutex.release()
            if self._phase == "settling":
                self._kick()  # After the turn is free, so the keeper can take it.

    def _pause(self, attempt: Attempt, seconds: float) -> None:
        if self._clock.wait(attempt.cancelled, seconds):
            raise EngineStoppedError(said.CANCELLED_WAITING)

    def _ready_for(self, roles: frozenset[Role]) -> bool:
        return self._phase == "bound" and roles <= self._loaded

    def _requeue(self) -> LaneInterruption:
        code, text, holder = self._waiting
        return LaneInterruption(code, text or said.REQUEUED, holder)

    def _grant(self) -> str:
        assert self._record is not None
        return self._record.grant

    def _kick(self) -> None:
        with self._kick_lock:
            if self._keeper is None and not self._closed:
                self._keeper = threading.Thread(target=self._keep, name="voices-lane-keeper", daemon=True)
                self._keeper.start()
        self._wake.set()

    def _keep(self) -> None:
        """While the queue is idle: let the worker go, then give the grant back every ``release_every`` seconds."""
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
            if self._phase == "bound" and self._idle:
                self._drop_worker()  # At once: no quiet period keeps an idle worker warm yet.
            if self._phase != "settling":
                return None
            now = self._clock.now()
            if now >= self._next_release and self._settle():
                return None
            return self._next_release - now
        finally:
            self._mutex.release()
