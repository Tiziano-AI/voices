"""The DGX Spark lane's job-thread side: from no grant to a ready worker, one step at a time, and each exchange.

Each :meth:`BringUp.step` looks at custody once and does one thing. With no grant: wait out the hold-off and the ask
cadence (:mod:`~voices.spark.custody.courtesy`), check the job fits in ``MemTotal``, make ``G`` and write its record,
flushed, before anything asks with it. ``asking``: ``reserve`` with the same ``G``; a ``wait`` or an unclear answer
keeps it. ``admitted``: check ``MemAvailable``, take the launch's permission, start the worker, see the kernel place
it, read its ``hello``, ``bind``. ``bound``: open its barrier. ``open``: load the next role the job needs. A drained
grant, or closed admission, is waited out. Every slot command runs under the slot mutex after the last look at
custody (:meth:`~voices.spark.custody.custody.Custody.may`).
The open and each load are exchanges (:mod:`~voices.spark.custody.exchange`): the open's last look asks for the same
grant, the same leader the host bound, and no drain.
"""

import os
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial

from voices.domain.engine_contracts import ROLES, Role
from voices.domain.errors import (
    EngineStoppedError,
    GenerationError,
    GrantUnsettledError,
    InsufficientMemoryError,
    SlotRefusedError,
    SparkStateError,
    VoicesError,
)
from voices.jobs.lane import Attempt, LaneInterruption
from voices.jobs.model import WaitCode
from voices.spark import lane_setup as said
from voices.spark.custody import worker_pipe
from voices.spark.custody.courtesy import Courtesy
from voices.spark.custody.custody import Custody, Drain, Held
from voices.spark.custody.exchange import Exchanges
from voices.spark.custody.grant_store import GrantStore, last_settle
from voices.spark.custody.launch import Exited, Launch, LaunchNotStarted, Leader, Popen
from voices.spark.custody.seam import Exit, Kernel, Unreadable
from voices.spark.custody.worker_pipe import PipeEnded, WorkerPipe, fatal
from voices.spark.grant import GrantRecord, SparkState, new_grant
from voices.spark.lane_setup import WorkerSetup, worker_identity
from voices.spark.memory import HOST_FLOOR, LOAD_PEAK, Memory, ask_need, start_need
from voices.spark.slot_cli import Admit, Refuse, SlotCli, SlotUncertain, Wait

ABANDONED = "The job its speech engine was started for no longer waits, so Voices gives the GPU back."
UNUSED = "Voices made a grant it could not ask with, so it gives it back."
NOT_FLUSHED = "The GPU grant's record could not be written whole, so Voices gives that grant back unused."
BIND_REFUSED = "The DGX host did not bind the speech engine to its GPU grant, so Voices stopped it."
PLACING = "stopped before Voices could see it confined"
UNBOUND = "stopped before it was bound to its GPU grant"
ASKING_AGAIN = "Waiting a moment before Voices asks the DGX host for its GPU again."


def holding_off(seconds: float) -> str:
    return (
        "Voices gave the GPU back and lets another program waiting for it go first; this job asks for it again once "
        f"that program has it, or within {seconds:.0f} s."
    )


def unsettled(why: str | None) -> str:
    text = "Waiting for Voices to give the GPU back before it asks for it again."
    return text if why is None else f"{text} {why}"


class BringUp:
    """The job thread's steps and exchanges over ``custody``; it alone owns the worker's pipes."""

    def __init__(
        self,
        custody: Custody,
        courtesy: Courtesy,
        exchanges: Exchanges,
        kernel: Kernel,
        store: GrantStore,
        state: SparkState,
        cli: SlotCli,
        setup: WorkerSetup,
        memory: Memory,
        *,
        exit: Exit,
        popen: Popen,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._custody = custody
        self._courtesy = courtesy
        self._exchanges = exchanges
        self._kernel = kernel
        self._store = store
        self._state = state
        self._cli = cli
        self._setup = setup
        self._memory = memory
        self._exit = exit
        self._popen = popen
        self._now = now
        self._worker: tuple[str, WorkerPipe] | None = None  # A grant's worker pipes.
        self._answer: Wait | SlotUncertain | None = None  # The host's last answer that was not an admit.

    def ready_for(self, roles: frozenset[Role]) -> Held | None:
        """The held grant when its worker serves ``roles`` and may take an exchange now; otherwise None."""
        held, custody = self._custody.held, self._custody
        if held is None or held.phase != "open" or held.drain is not None or not roles <= held.loaded:
            return None
        return held if custody.closed() is None and not custody.stopping and self.pipe(held) is not None else None

    def pipe(self, held: Held) -> WorkerPipe | None:
        worker = self._worker
        return worker[1] if worker is not None and worker[0] == held.grant else None

    def step(self, attempt: Attempt) -> None:
        """One step towards a worker that serves ``attempt``; raise when the job ends or goes back to the queue."""
        custody = self._custody
        if custody.stopping:
            raise LaneInterruption("service_restarted", said.LEAVING)
        if attempt.cancelled.is_set():
            raise EngineStoppedError(said.CANCELLED_WAITING)
        held = self._drop_stale()
        now, closed = custody.clock(), custody.closed()
        if held is not None and (held.drain is not None or held.phase == "acknowledged"):
            drain = held.drain
            if drain is not None and drain.kind in ("handover", "step_aside", "memory"):
                attempt.wait(drain.code, drain.text, drain.holder)
            else:
                attempt.wait("grant_unsettled", unsettled(held.unsettled))
            custody.wait(now + custody.times.release_every, attempt.cancelled)
        elif closed is not None:
            attempt.wait("dgx_handover", said.notice_fault(self._exchanges.notice, closed))
            custody.wait(now + custody.times.notice_every, attempt.cancelled)
        elif held is None:
            self._before_grant(attempt, now)
        elif held.phase == "asking":
            self._ask(attempt, held, now)
        elif held.phase == "admitted":
            self._launch(attempt, held)
        elif held.phase == "bound":
            self._open(attempt, held)
        elif held.phase == "open" and attempt.roles - held.loaded and self.pipe(held) is not None:
            self._load(attempt, held, min(attempt.roles - held.loaded, key=ROLES.index))
        else:
            self._exit(f"custody holds grant {held.grant} in phase {held.phase} with no drain and no use")

    def abandon(self, attempt: Attempt) -> None:
        """The job left its steps without a ready worker: a worker started for it and not yet open goes now. A grant
        with no worker stays for the next job; an idle queue gives it back (:meth:`Custody.idle`)."""
        custody = self._custody
        held = custody.held
        if custody.stopping or held is None or held.drain is not None or held.launch.state == "none":
            return
        if held.phase in ("admitted", "bound"):
            custody.latch(held.grant, Drain("cancel" if attempt.cancelled.is_set() else "failed", ABANDONED))

    def holding_off(self) -> float | None:
        """When the hold-off after the last acknowledged release ends, or None. Transient unreadable evidence
        retains a short retry delay so a fresh lane never reserves inside an unreadable hold-off."""
        now = self._custody.clock()
        retry = now + self._custody.times.notice_every
        try:
            last = last_settle(self._state)
        except OSError:
            return retry
        except VoicesError as error:
            return retry if isinstance(error.__cause__, OSError) else None
        boot = self._kernel.boot_id()
        if isinstance(boot, Unreadable):
            return retry
        return None if last is None else self._courtesy.holding_off(last, boot, now)

    # The steps.

    def _before_grant(self, attempt: Attempt, now: float) -> None:
        custody, courtesy = self._custody, self._courtesy
        until = self.holding_off()
        if until is not None:
            attempt.wait("stepping_aside", holding_off(until - now))
            custody.wait(until, attempt.cancelled)
        elif now < courtesy.ask_due():
            attempt.wait(*self._waiting())
            custody.wait(courtesy.ask_due(), attempt.cancelled)
        else:
            self._record(attempt)

    def _record(self, attempt: Attempt) -> None:
        total, need = self._memory.read().total, ask_need(attempt.roles)
        if need + HOST_FLOOR > total:
            raise InsufficientMemoryError(said.too_little_memory(total, need))
        boot = self._kernel.boot_id()
        if isinstance(boot, Unreadable):
            raise SparkStateError(f"Voices cannot record a GPU grant: {boot.reason}.")
        record = GrantRecord(new_grant(), self._now(), boot, os.getpid())
        custody = self._custody
        if custody.begin(record, Launch(record.grant, self._kernel, exit=self._exit, popen=self._popen)) is None:
            return
        written = False
        try:
            with custody.mutex:
                if custody.may(record.grant, "recording"):
                    self._store.write(record)
                    written = True
        except GrantUnsettledError:
            self._exit("a grant record this service did not write is in place")
        except BaseException as error:  # RecordNotFlushed may have left it on disk: it is settled, never asked with.
            custody.latch(record.grant, Drain("failed", NOT_FLUSHED if isinstance(error, VoicesError) else UNUSED))
            raise
        if not written or not custody.advance(record.grant, "recording", "asking"):
            custody.latch(record.grant, Drain("failed", UNUSED))

    def _ask(self, attempt: Attempt, held: Held, now: float) -> None:
        custody = self._custody
        if now < self._courtesy.ask_due():
            attempt.wait(*self._waiting())
            custody.wait(self._courtesy.ask_due(), attempt.cancelled)
            return
        answer = None
        with custody.mutex:
            if custody.may(held.grant, "asking"):
                answer = self._cli.reserve(held.grant)
        if answer is None:
            return
        if isinstance(answer, Admit):
            custody.advance(held.grant, "asking", "admitted")
            return
        if isinstance(answer, Refuse):
            custody.latch(held.grant, Drain("failed", said.refused(answer.reason)))
            raise SlotRefusedError(said.refused(answer.reason))
        self._courtesy.waited(custody.clock())  # A wait or an unclear answer keeps G: the next ask repeats it.
        self._answer = answer

    def _launch(self, attempt: Attempt, held: Held) -> None:
        custody, launch, times = self._custody, held.launch, self._custody.times
        state, pipe = launch.state, self.pipe(held)
        if isinstance(state, Leader) and pipe is not None and pipe.introduced is not None:
            self._bind(attempt, held, state.pid)  # Started, then admission closed before its bind went.
            return
        if isinstance(state, Exited):
            raise self._exchanges.lost(attempt, held, UNBOUND)
        first = min(attempt.roles, key=ROLES.index)
        available, need = self._memory.read().available, start_need(first)
        if available < need + HOST_FLOOR:
            custody.latch(held.grant, Drain("memory", said.memory_short(available, need, said.STARTING_NEEDS)))
            self._courtesy.waited(custody.clock())
            return
        attempt.wait("loading_model", said.STARTING)
        if not custody.may(held.grant, "admitted") or not launch.admit():
            return
        try:
            pipe = worker_pipe.start(launch, self._setup)
        except LaunchNotStarted as error:
            custody.latch(held.grant, Drain("failed", str(error)))
            raise self._exchanges.lost(attempt, held, str(error)) from error
        self._worker = (held.grant, pipe)
        if not launch.placed(times.hello_within):
            raise self._exchanges.lost(attempt, held, PLACING)
        try:
            pipe.hello(times.hello_within)
        except PipeEnded as ended:
            raise self._exchanges.lost(attempt, held, ended.reason) from None
        self._bind(attempt, held, pipe.pid)

    def _bind(self, attempt: Attempt, held: Held, pid: int) -> None:
        custody, times = self._custody, self._custody.times
        began = custody.clock()
        while True:
            answer = None
            with custody.mutex:
                if custody.may(held.grant, "admitted", pid):
                    answer = self._cli.bind(held.grant, pid)
            if answer is None:
                return
            if isinstance(answer, Admit):
                custody.advance(held.grant, "admitted", "bound")
                return
            now = custody.clock()
            again = now + times.bind_every
            if isinstance(answer, Wait) and answer.code == "host_changing" and again <= began + times.bind_within:
                attempt.wait("slot_wait", said.slot_wait(answer, None))  # The worker stays behind its barrier.
                while custody.clock() < again and custody.may(held.grant, "admitted", pid):
                    custody.wait(again, attempt.cancelled)
                    if attempt.cancelled.is_set():
                        raise EngineStoppedError(said.CANCELLED_WAITING)
                continue
            custody.latch(held.grant, Drain("failed", BIND_REFUSED))
            self._courtesy.waited(now)
            if isinstance(answer, Refuse):
                raise SlotRefusedError(said.refused(answer.reason))
            self._answer = answer
            return

    def _open(self, attempt: Attempt, held: Held) -> None:
        pipe = self.pipe(held)
        if pipe is None or pipe.introduced is None:
            self._exit(f"grant {held.grant} is bound to a worker whose pipes this service no longer has")
        hello, send = pipe.introduced, partial(pipe.open, held.grant, self._custody.times.open_within)
        ready = self._exchanges.send(attempt, held, "bound", send, refused=said.CANCELLED_WAITING, leader=pipe.pid)
        if ready is None:
            return
        if fatal(ready):
            raise GenerationError(f"The speech engine could not be opened on this machine: {ready['message']}")
        self._custody.opened(held.grant, worker_identity(hello, ready))

    def _load(self, attempt: Attempt, held: Held, role: Role) -> None:
        custody = self._custody
        available, need = self._memory.read().available, LOAD_PEAK[role]
        if available < need + HOST_FLOOR:
            custody.latch(held.grant, Drain("memory", said.memory_short(available, need, said.model(role))))
            self._courtesy.waited(custody.clock())
            return
        pipe = self.pipe(held)
        assert pipe is not None
        attempt.wait("loading_model", said.loading(role))
        send = partial(pipe.request, self._setup.load(role), custody.times.load_within)
        reply = self._exchanges.send(attempt, held, "open", send, refused=said.CANCELLED_WAITING)
        if reply is None:
            return
        if reply["ok"] is not True:
            raise GenerationError(f"The speech engine could not load {said.model(role)}: {reply['message']}")
        custody.loaded(held.grant, role)

    def _drop_stale(self) -> Held | None:
        """Close the pipes of a worker whose grant is draining or gone; return the held grant."""
        held, worker = self._custody.held, self._worker
        if worker is not None and (held is None or held.grant != worker[0] or held.drain is not None):
            worker[1].close()
            self._worker = None
        return held

    def _waiting(self) -> tuple[WaitCode, str, str | None]:
        answer = self._answer
        if answer is None:
            return "slot_wait", ASKING_AGAIN, None
        holder = self._custody.holder if isinstance(answer, Wait) and answer.code == "gpu_in_use" else None
        return "slot_wait", said.slot_wait(answer, holder), holder
