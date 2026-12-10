"""A `Lane` for tests: no slot, worker or GPU, and every request the runner makes on the record.

``before_worker`` runs inside ``ensure_worker`` and ``during_call`` inside ``call`` before the engine call; either
can report waits through the attempt, block, or raise, as the DGX Spark's lane would while it waits for the GPU slot,
loads a model, or ends its worker. Without them the worker is always ready and calls go straight through, once the
attempt's latch permits them, as the DGX Spark's lane asks before it sends anything to its worker.

:func:`at_permission` is the hook on either side of that permission, wherever it is asked (the lane, or the engine
every stage is handed): to pause there, or cancel just before or just after it.
"""

from collections.abc import Callable

import pytest

from voices.domain.errors import EngineStoppedError
from voices.jobs.lane import Attempt, LaneInterruption
from voices.jobs.latch import CANCELLED_BEFORE_CALL, Dispatch, DispatchLatch, Halt
from voices.jobs.model import WaitCode

Behaviour = Callable[[Attempt], None]


def at_permission(
    monkeypatch: pytest.MonkeyPatch,
    *,
    before: Callable[[], None] | None = None,
    after: Callable[[Dispatch | None], None] | None = None,
) -> None:
    """Run ``before`` as each dispatch asks its attempt's permission, and ``after`` once it is answered (with the
    dispatch permitted, or None when refused), for the rest of the test."""
    admit = DispatchLatch.admit

    def asked(latch: DispatchLatch, halt: Halt | None = None) -> Dispatch | None:
        if before is not None:
            before()
        dispatch = admit(latch, halt)
        if after is not None:
            after(dispatch)
        return dispatch

    monkeypatch.setattr(DispatchLatch, "admit", asked)


def stopped_when_cancelled(attempt: Attempt) -> None:
    """Hold until the job is cancelled, then end the attempt the way ending the worker's process group does."""
    if not attempt.cancelled.wait(timeout=10):
        raise AssertionError("the job was never cancelled")
    raise EngineStoppedError("The worker was ended before its call returned.")


def interrupted_once(code: WaitCode, text: str, holder: str | None = None) -> Behaviour:
    """End only the first attempt it sees, as a GPU handover would; later attempts go through."""
    seen: list[str] = []

    def interrupt(attempt: Attempt) -> None:
        seen.append(attempt.attempt_id)
        if len(seen) == 1:
            raise LaneInterruption(code, text, holder)

    return interrupt


class FakeLane:
    """Record ``ensure``, ``call``, ``idle`` and ``release_now`` in order, with each attempt's job and stage."""

    def __init__(self, *, before_worker: Behaviour | None = None, during_call: Behaviour | None = None) -> None:
        self.events: list[tuple[object, ...]] = []
        self.attempts: list[Attempt] = []
        self.before_worker = before_worker
        self.during_call = during_call
        self.stopped = False  # Set once the runner closes.

    def ensure_worker(self, attempt: Attempt) -> None:
        self.attempts.append(attempt)
        self.events.append(("ensure", attempt.job_id, attempt.stage, tuple(sorted(attempt.roles))))
        if self.before_worker is not None:
            self.before_worker(attempt)

    def call[T](self, attempt: Attempt, fn: Callable[[], T]) -> T:
        self.events.append(("call", attempt.job_id, attempt.stage))
        if self.during_call is not None:
            self.during_call(attempt)
        dispatch = attempt.admit()  # Nothing goes to the worker once the job is cancelled.
        if dispatch is None:
            raise EngineStoppedError(CANCELLED_BEFORE_CALL)
        attempt.withdraw(dispatch)
        return fn()

    def idle(self) -> None:
        self.events.append(("idle",))

    def release_now(self) -> None:
        self.events.append(("release_now",))

    def stop(self) -> None:
        self.stopped = True

    def named(self, name: str) -> list[tuple[object, ...]]:
        """Return the events of one kind, in order."""
        return [event for event in self.events if event[0] == name]
