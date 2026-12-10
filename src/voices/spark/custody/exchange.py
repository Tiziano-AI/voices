"""One exchange with the living DGX Spark service's worker, and what a job hears when the worker ends under it.

:meth:`Exchanges.send` asks the attempt's latch first, with a halt that latches a ``now`` drain for exactly that
exchange (the halt runs under the job book's lock, so it only latches; the custodian ends the worker). Then custody's
last look, which registers the exchange: the grant held in the expected phase, no drain, admission open, and for the
open the same leader the host bound. A cancel that fired before the registration is seen once, after it.

When the worker's pipe ends or breaks under an exchange, :meth:`Exchanges.lost` reads why from the grant's context:
the drain its worker was ended for, fixed when the custodian decided it, else the drain standing now. A cancel ends
the job; a stop, a handover, memory or stepping aside puts the stage back in the queue; a worker that failed by itself
(a ``now`` drain is latched for it then) fails the job with what it said.
"""

from collections.abc import Callable
from pathlib import Path

from voices.domain.errors import EngineStoppedError, GenerationError
from voices.jobs.lane import Attempt, LaneInterruption
from voices.spark import lane_setup as said
from voices.spark.custody.courtesy import Courtesy
from voices.spark.custody.custody import Custody, Drain, Held, Phase
from voices.spark.custody.worker_pipe import PipeEnded, fatal
from voices.spark_worker.protocol import Frame


class Exchanges:
    """Exchanges on the worker of ``custody``'s grant; ``notice`` is the host's handover notice, for what a job
    reads while admission is closed."""

    def __init__(self, custody: Custody, courtesy: Courtesy, notice: Path) -> None:
        self._custody = custody
        self._courtesy = courtesy
        self.notice = notice

    def send(
        self, attempt: Attempt, held: Held, phase: Phase, send: Callable[[], Frame], *, refused: str, leader: int = 0
    ) -> Frame | None:
        """Send one exchange on ``held``'s worker in ``phase`` and return its answer; None when custody's last look
        refused it. ``refused`` is what a cancel before the exchange says."""
        custody = self._custody
        ticket = custody.ticket()
        dispatch = attempt.admit(lambda: custody.halt(ticket))
        if dispatch is None:
            raise EngineStoppedError(refused)
        try:
            if not custody.enter(ticket, held.grant, phase, leader or None):
                return None
            try:
                if attempt.cancelled.is_set():  # Its halt fired before the exchange was registered.
                    raise EngineStoppedError(refused)
                answer = send()
            except PipeEnded as ended:
                raise self.lost(attempt, held, ended.reason) from None
            finally:
                custody.leave(ticket)
        finally:
            attempt.withdraw(dispatch)
        if fatal(answer):
            custody.latch(held.grant, Drain("failed", f"The speech engine stopped: {answer['message']}"))
        return answer

    def lost(self, attempt: Attempt, held: Held, why: str) -> Exception:
        """What the job hears when ``held``'s worker ended or broke under it; ``why`` completes "The speech engine
        ..." when the worker failed by itself."""
        custody = self._custody
        current = custody.held
        standing = current.drain if current is not None and current.grant == held.grant else None
        drain = held.context.ended_for or standing
        if drain is None:
            drain = Drain("failed", f"The speech engine {why}, so Voices stopped it.")
            custody.latch(held.grant, drain)
        if attempt.cancelled.is_set() or drain.kind == "cancel":
            return EngineStoppedError(said.CANCELLED_RUNNING)
        if custody.stopping:
            return LaneInterruption("service_restarted", said.LEAVING)
        if drain.kind == "failed":
            return GenerationError(drain.text)
        if drain.kind == "memory":
            self._courtesy.waited(custody.clock())
        return LaneInterruption(drain.code, drain.text, drain.holder)

    def requeue(self) -> LaneInterruption:
        """Why an attempt goes back to the queue before its call: a stop, a drain, closed admission, or its worker
        went since it was ready."""
        custody = self._custody
        held, closed = custody.held, custody.closed()
        if custody.stopping:
            return LaneInterruption("service_restarted", said.LEAVING)
        if held is not None and held.drain is not None:
            return LaneInterruption(held.drain.code, held.drain.text, held.drain.holder)
        if closed is not None:
            return LaneInterruption("dgx_handover", said.notice_fault(self.notice, closed))
        return LaneInterruption("slot_wait", said.REQUEUED)
