"""The DGX Spark's lane in the living service: one grant, one worker, and the three threads that keep them honest.

:class:`CustodyLane` is what the job runner reaches (:class:`voices.jobs.lane.Lane`) and what the Spark's engine
sends its requests through (``request``, ``identity``, ``setup``). It holds one :class:`~.custody.Custody` and runs,
beside the runner's job thread, the custodian (the only thread that ends a worker, proves, releases and removes), the
sentinel (the handover notice and memory) and the observer (the host's status). A lane thread that ends or fails
while no stop was asked ends the service (exit 70): custody can no longer be told for certain, and systemd's
stop-time settle gives the GPU back. :meth:`CustodyLane.stop` admits nothing new and ends every wait; it ends and
releases nothing, since the process's death is the cut-off for work in flight.

The job thread brings a worker up one step at a time (:mod:`~.bring_up`) and sends each frame as one exchange
(:mod:`~.exchange`). A person's cancel reaches the exchange under way through the attempt's latch, whose halt latches a
``now`` drain for exactly that exchange. The quiet period and ``release_now`` latch ``when_idle``; a studio waiting
for the GPU latches ``after_exchange``; the host's handover, memory pressure, a cancel and a failed worker latch
``now``. :func:`guarded` is the runner DGX's slot command must run under: it ends the service when the command cannot
be started or is not seen to end.
"""

import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from typing import Final

from voices.jobs.lane import Attempt, LaneInterruption
from voices.jobs.latch import CANCELLED_BEFORE_CALL
from voices.spark import lane_setup as said
from voices.spark.custody import systemd
from voices.spark.custody.bring_up import BringUp
from voices.spark.custody.courtesy import Courtesy
from voices.spark.custody.custodian import Custodian, Notify
from voices.spark.custody.custody import Custody, Held, Times
from voices.spark.custody.exchange import Exchanges
from voices.spark.custody.grant_store import GrantStore
from voices.spark.custody.launch import Popen
from voices.spark.custody.seam import Exit, Kernel, die
from voices.spark.custody.sentinel import NoticeReader, Observer, Sentinel
from voices.spark.grant import SparkState
from voices.spark.lane_setup import WorkerIdentity, WorkerSetup
from voices.spark.memory import Memory
from voices.spark.slot_cli import CommandResult, Runner, SlotCli, run_command
from voices.spark_worker.protocol import Frame

END_WITHIN: Final = 5.0  # After its own timeout and kill, the longest a slot command may take to be seen ending.
NOT_STARTED: Final = "could not be started"  # How run_command says a slot command never ran.


class CustodyLane:
    """The living service's lane over DGX's GPU slot; see the module text. ``kernel``'s clock is custody's."""

    def __init__(
        self,
        cli: SlotCli,
        store: GrantStore,
        state: SparkState,
        setup: WorkerSetup,
        memory: Memory,
        kernel: Kernel,
        *,
        times: Times = Times(),
        notices: NoticeReader | None = None,
        courtesy: Courtesy | None = None,
        notify: Notify = systemd.notify,
        exit: Exit = die,
        popen: Popen = subprocess.Popen,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        notices = notices or NoticeReader()
        self._setup = setup
        self._exit = exit
        self._custody = custody = Custody(times, clock=kernel.boottime)
        courtesy = courtesy or Courtesy()
        self._exchanges = Exchanges(custody, courtesy, notices.path)
        self._bring_up = BringUp(
            custody, courtesy, self._exchanges, kernel, store, state, cli, setup, memory,
            exit=exit, popen=popen, now=now,
        )  # fmt: skip
        self._custodian = Custodian(custody, store, cli, kernel, notify=notify, exit=exit)
        self._threads = {
            "custodian": self._custodian.run,
            "sentinel": Sentinel(custody, notices, memory).run,
            "observer": Observer(custody, cli, courtesy, self._bring_up.holding_off).run,
        }
        self._serving: tuple[Attempt, Held] | None = None  # The lane call under way and the grant it runs on.

    @property
    def custody(self) -> Custody:
        return self._custody

    @property
    def setup(self) -> WorkerSetup:
        return self._setup

    @property
    def identity(self) -> WorkerIdentity:
        """The runtime identity of the worker that answers the lane call under way; it stands once that worker is
        gone, since the grant's context keeps it."""
        serving = self._serving
        identity = None if serving is None else serving[1].context.identity
        if identity is None:
            raise RuntimeError("The lane has no open worker for a call.")
        return identity

    def start(self) -> None:
        """Start the custodian, the sentinel and the observer."""
        for name, run in self._threads.items():
            threading.Thread(target=self._keep, args=(name, run), name=f"voices-lane-{name}", daemon=True).start()

    def ready(self) -> None:
        """The service told systemd it is ready: from now on the custodian pings the watchdog."""
        self._custodian.ready()

    def ensure_worker(self, attempt: Attempt) -> None:
        self._custody.busy()
        with self._in_hand():
            try:
                while self._bring_up.ready_for(attempt.roles) is None:
                    self._bring_up.step(attempt)
            except BaseException:
                self._bring_up.abandon(attempt)
                raise

    def call[T](self, attempt: Attempt, fn: Callable[[], T]) -> T:
        with self._in_hand():
            held = self._bring_up.ready_for(attempt.roles)
            if held is None:
                raise self._exchanges.requeue()  # The worker went, or may take nothing new, since it was ready.
            self._serving = (attempt, held)
            try:
                return fn()
            finally:
                self._serving = None

    def request(self, frame: Frame) -> Frame:
        """Send one request to the worker for the lane call under way and return its reply."""
        serving = self._serving
        if serving is None:
            raise RuntimeError("Worker requests run only inside a lane call.")
        attempt, held = serving
        pipe = self._bring_up.pipe(held)
        if pipe is None:
            raise self._exchanges.requeue()
        send = partial(pipe.request, frame, self._custody.times.call_within)
        reply = self._exchanges.send(attempt, held, "open", send, refused=CANCELLED_BEFORE_CALL)
        if reply is None:
            raise self._exchanges.requeue()
        return reply

    def idle(self) -> None:
        self._custody.idle()

    def release_now(self) -> None:
        self._custody.release_now()

    def stop(self) -> None:
        self._custody.stop()

    @contextmanager
    def _in_hand(self) -> Iterator[None]:
        """Whatever ends an attempt once the service stops sends its stage back to the queue."""
        if self._custody.stopping:
            raise LaneInterruption("service_restarted", said.LEAVING)
        try:
            yield
        except LaneInterruption:
            raise
        except Exception as error:
            if not self._custody.stopping:
                raise
            raise LaneInterruption("service_restarted", said.LEAVING) from error

    def _keep(self, name: str, run: Callable[[], None]) -> None:
        try:
            run()
        except BaseException as error:
            if not self._custody.stopping:
                self._exit(f"the lane's {name} thread failed ({error!r})")
            return
        if not self._custody.stopping:
            self._exit(f"the lane's {name} thread ended while no stop was asked")


def guarded(run: Runner = run_command, *, exit: Exit = die, end_within: float = END_WITHIN) -> Runner:
    """``run`` for DGX's slot command, ending the service when the command cannot be started, or is not seen to end
    within its timeout plus ``end_within`` (its kill included): either leaves custody of the slot unknowable."""

    def guarded_run(argv: Sequence[str], timeout: float) -> CommandResult:
        bound = timeout + end_within
        timer = threading.Timer(bound, exit, (f"DGX's gpu-slot command did not end within {bound:g} s",))
        timer.daemon = True
        timer.start()
        try:
            result = run(argv, timeout)
        finally:
            timer.cancel()
        if result.exit_status is None and (result.failure or "").startswith(NOT_STARTED):
            exit(f"DGX's gpu-slot command {result.failure}")
        return result

    return guarded_run
