"""The lane: how the job runner reaches an accelerator that something outside its own process controls.

The Mac has no lane: its engine runs in the Studio's process, which calls it directly. On the DGX Spark the
service's lane holds the host's GPU slot for one worker at a time: it asks for a grant, starts and binds that worker,
loads the roles a stage needs, and gives the GPU back when the queue is quiet, another studio waits or the host
reclaims it. The runner hands the lane one :class:`Attempt` per attempt at a stage and never sees grants, workers
or slot replies; the lane never sees jobs beyond that attempt.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from voices.domain.engine_contracts import Role
from voices.jobs.latch import CancelSignal, Dispatch, DispatchLatch, Halt
from voices.jobs.model import WaitCode


@dataclass(frozen=True, slots=True)
class Attempt:
    """One attempt at one stage, and the latch that orders its job's cancel with each of its dispatches.

    Each dispatch asks :meth:`admit` first and is refused once :meth:`cancel` has returned; ``cancelled`` is that one
    cancellation truth, for whoever reads or waits on it. ``voices.jobs.latch`` owns the contract.
    """

    job_id: str
    stage: int
    attempt_id: str
    roles: frozenset[Role]
    report: Callable[["Attempt", WaitCode, str, str | None], None]
    _latch: DispatchLatch = field(init=False, default_factory=DispatchLatch, repr=False, compare=False)

    @property
    def cancelled(self) -> CancelSignal:
        return self._latch.cancelled

    def admit(self, halt: Halt | None = None) -> Dispatch | None:
        """Ask permission for one dispatch (None once cancelled); ``halt`` ends it from outside."""
        return self._latch.admit(halt)

    def withdraw(self, dispatch: Dispatch) -> None:
        """End a dispatch :meth:`admit` permitted; its halt never fires from now on."""
        self._latch.withdraw(dispatch)

    def cancel(self) -> Halt:
        """Permit no dispatch from now on, and return what ends the one under way: run it once outside your locks."""
        return self._latch.cancel()

    def wait(self, code: WaitCode, text: str, holder: str | None = None) -> None:
        """Show the job queued for this reason (``holder`` names who holds the GPU slot, when known).

        Only effective before the stage's engine call starts; a repeat of the same code keeps the time the wait
        began, so the job shows how long it has waited for that reason.
        """
        self.report(self, code, text, holder)


class LaneInterruption(Exception):
    """The lane ended an attempt for a reason outside its job, before any of its output existed.

    A GPU handover, memory pressure or stepping aside ends the worker mid-call or before the call starts. The
    stage's output was never published, so unless the job was cancelled the runner puts the stage back in the queue
    with this reason, and its next attempt runs the engine call again.
    """

    def __init__(self, code: WaitCode, text: str, holder: str | None = None) -> None:
        super().__init__(text)
        self.code: WaitCode = code
        self.text = text
        self.holder = holder


class Lane(Protocol):
    """What the runner asks of a home's lane.

    The runner calls ``ensure_worker``, ``call`` and ``idle`` from its one thread; ``release_now`` comes from
    whoever asks for the GPU back (the ``release`` command or the Studio), and ``stop`` from the runner's ``close``.
    Only ``ensure_worker`` and ``call`` block.

    A person's cancel reaches the lane through the attempt's latch alone. What it orders is permission to dispatch:
    after ``attempt.cancel()`` has returned, no new dispatch is permitted for that attempt, so a lane asks
    ``attempt.admit()`` before each thing it sends towards the engine and sends nothing once refused. A dispatch
    permitted just before the cancel may still enter the engine just after it: that is a call under way, which the
    lane ends (on the Mac, with no lane, it finishes and its take is discarded).
    """

    def ensure_worker(self, attempt: Attempt) -> None:
        """Return once a worker that serves ``attempt.roles`` is ready, reporting each wait through
        ``attempt.wait``. Raise once ``attempt.cancelled`` is set (any exception; the runner records the cancel),
        :class:`LaneInterruption` to requeue, or a product error when no worker can be had for this job."""
        ...

    def call[T](self, attempt: Attempt, fn: Callable[[], T]) -> T:
        """Run ``fn``, which makes one engine call, on the ready worker and return its result. If ``attempt.cancelled``
        is set meanwhile, end the call and raise; raise :class:`LaneInterruption` if the lane ended it for another
        reason. Product errors from the engine call pass through."""
        ...

    def idle(self) -> None:
        """The queue has emptied: start the quiet period after which an idle worker is let go."""
        ...

    def release_now(self) -> None:
        """Let an idle worker go at once; while a job runs, as soon as the queue empties."""
        ...

    def stop(self) -> None:
        """The runner is closing because its service stops: end the attempt in hand with :class:`LaneInterruption`
        (``service_restarted``), so its stage goes back to the queue for the next start, and take no new one. The
        attempt's job is not cancelled: a stop is not a person's cancel."""
        ...
