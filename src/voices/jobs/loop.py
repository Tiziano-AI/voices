"""The queue's background thread, and what it does when the job store cannot record its progress.

The thread takes the next stage while any job waits and sleeps until a submit or :meth:`QueueLoop.close` otherwise.
A step that raises means the store cannot record progress (a full disk, a folder made unwritable), the outputs or
library a stage publishes into cannot be written, or a publication that began there cannot be finished yet (its job
stays publishing, never failed, until it can: ``voices.jobs.stage_runner``). Nothing is lost, because every job still
holds the last state it recorded, but nothing may run until the store records again. The queue then stalls: it keeps
why and since when (``stall``), naming the folder that refused, which waiting jobs and the service view show; tells
the lane the queue is idle so a worker does not hold the GPU meanwhile; and every ``retry`` seconds proves the store
can write before it steps again. It carries on by itself, from the recorded state, as a restart would: a stage
recorded as publishing publishes again under its id, which returns the first publication or finishes the one that
began, and a stage whose result was never recorded runs its engine call again. A published stage never runs twice.
A cancel made meanwhile is held in memory (``voices.jobs.book``); each step records the held ones first, so a
cancelled job never runs again.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from voices.domain.errors import JobStoreUnwritableError, PublicationUnfinishedError
from voices.jobs.book import JobBook
from voices.jobs.lane import Lane

STALL_RETRY_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class Stall:
    """The queue is paused because its store cannot record progress: since when, and what a person can do."""

    since: datetime
    text: str


def stall_text(root: Path, fault: Exception) -> str:
    """Say, for the person at the Studio, why nothing runs and what makes it run again: the folder that refused a
    write when the fault names one, the job store's ``root`` otherwise, or the save that cannot be finished yet."""
    if isinstance(fault, PublicationUnfinishedError):
        return (
            f"The queue is paused because a save it began in {fault.root} cannot be finished yet. {fault} "
            "That job keeps waiting rather than failing, and the queue tries again by itself every few seconds."
        )
    if isinstance(fault, JobStoreUnwritableError):
        root, cause = fault.root, fault.cause
    else:
        cause = fault.strerror if isinstance(fault, OSError) and fault.strerror else str(fault) or type(fault).__name__
    return (
        f"The queue is paused because Voices cannot save its work in {root} ({cause}). "
        "Free some disk space or fix that folder, and it carries on by itself."
    )


class QueueLoop:
    """Run ``step`` on one background thread until :meth:`close`, pausing while the store cannot record."""

    def __init__(self, book: JobBook, step: Callable[[], bool], lane: Lane | None, retry: float) -> None:
        self._book = book
        self._step = step
        self._lane = lane
        self._retry = retry
        self._stopping = False
        self._thread: threading.Thread | None = None
        self.stall: Stall | None = None

    def start(self) -> None:
        with self._book.lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._run, name="voices-jobs", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop the thread once its current stage, which the lane ends as a restart would, or its current rest
        after a stall, has ended."""
        with self._book.lock:
            self._stopping = True
            self._book.changed.notify_all()
            thread = self._thread
        if self._lane is not None:
            self._lane.stop()
        if thread is not None:
            thread.join()

    def _run(self) -> None:
        while not self._stopped():
            try:
                if self.stall is not None:
                    self._book.store.probe()  # Before any lane or engine work, prove the store writes again.
                worked = self._step()
            except Exception as fault:  # The store cannot record progress: pause rather than guess.
                self._stalled(fault)
                continue
            self._resumed()
            if not worked:  # Idle, and the lane was told: sleep until a submit, a held cancel or close.
                with self._book.lock:
                    while not self._stopping and self._book.head() is None and not self._book.held():
                        self._book.changed.wait()

    def _stopped(self) -> bool:
        with self._book.lock:
            return self._stopping

    def _stalled(self, fault: Exception) -> None:
        """Show why the queue is paused, keeping when it began; let the lane's worker go; rest before trying again."""
        with self._book.lock:
            began = self.stall is None
            since = self._book.clock() if self.stall is None else self.stall.since
            self.stall = Stall(since, stall_text(self._book.store.root, fault))
            self._book.changed.notify_all()
        if began and self._lane is not None:
            self._lane.idle()
        with self._book.lock:
            self._book.changed.wait_for(lambda: self._stopping, timeout=self._retry)

    def _resumed(self) -> None:
        with self._book.lock:
            if self.stall is not None:
                self.stall = None
                self._book.changed.notify_all()
