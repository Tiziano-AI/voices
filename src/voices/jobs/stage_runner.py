"""One attempt at one stage: its worker, its engine call, keeping its take and publishing it.

The runner hands :class:`StageRunner` the next stage of the job at the head of the queue as an
:class:`~voices.jobs.lane.Attempt`. A stage that needs a model first asks the lane for a worker (the DGX Spark's;
the Mac has no lane), is recorded ``running`` and makes one engine call: a failed call fails the stage, and a call
the lane ended goes back to the queue. Its take is then written to the job's folder and recorded, and a kind that
publishes marks the stage ``publishing`` and publishes it as ``<job>.<stage>``; from that mark on the publication
always finishes, and a published stage is never run again.

Only the engine's own failure fails a stage. A store that refuses a write (a full disk, a folder made unwritable)
raises out of :meth:`StageRunner.run`, so the queue pauses with every job as it last recorded it; so do outputs or a
library that refuse a publication's write, and the stage stays ``publishing`` until it publishes, once. A take the store
would not keep, or whose result it would not record, is kept in memory meanwhile: the stage's next attempt stores and
records it without asking for a worker or running the engine again. Any other stage found ``running`` was cut short by
a pause before its result was recorded: it goes back to ``pending`` and runs again, waiting for its worker as before.
"""

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from voices.domain.errors import JobRecordError, JobStoreUnwritableError, VoicesError
from voices.jobs.book import JobBook
from voices.jobs.kind import Kind, StageContext, StageOutput
from voices.jobs.lane import Attempt, Lane, LaneInterruption
from voices.jobs.model import (
    Job,
    Stage,
    StageError,
    after_stage,
    cancelled_from,
    failed_from,
    moved,
    waiting,
    with_stage,
)
from voices.jobs.stages import KINDS, publication_failure
from voices.jobs.store import stage_output_name, unwritable
from voices.store import publication

Change = Callable[[Job, datetime], Job]


@dataclass(frozen=True, slots=True)
class _Unkept:
    """A take the store refused to keep or to record: the attempt that made it, and its digest once written (a stage
    that makes no audio has none)."""

    job_id: str
    stage: int
    made_by: str
    output: StageOutput
    digest: str | None


class StageRunner:
    """Run attempts at stages for one runner's book, context and lane; ``lane`` is None on the Mac."""

    def __init__(self, book: JobBook, context: StageContext, lane: Lane | None) -> None:
        self._book = book
        self._context = context
        self._lane = lane
        self._unkept: _Unkept | None = None

    def run(self, attempt: Attempt) -> None:
        """Run one attempt at a stage; raise when the store cannot record its progress, which pauses the queue."""
        job = self._book.get(attempt.job_id)
        stage, kind = job.stages[attempt.stage], KINDS[job.kind]
        unkept, self._unkept = self._unkept, None
        if stage.state == "publishing":
            self.publish(job.id, stage.index)
            return
        if job.cancel_requested:  # Cancelled while the queue was paused: it asks for no worker and runs nothing.
            self.discard_output(job.id, stage.index)
            self._book.change(job.id, lambda job, now: cancelled_from(job, attempt.stage, now))
            return
        if stage.state == "running":
            if unkept is not None and (unkept.job_id, unkept.stage, unkept.made_by) == (
                job.id,
                stage.index,
                stage.attempt,
            ):
                self._keep(attempt, kind, unkept.output, unkept.made_by, unkept.digest)
                return
            self.discard_output(job.id, stage.index)  # A pause cut it short: it waits for its worker and runs again.
            self._book.change(
                job.id, lambda job, now: with_stage(job, attempt.stage, now, state="pending", attempt=None)
            )
        try:
            if self._lane is not None and attempt.roles:
                self._lane.ensure_worker(attempt)
        except LaneInterruption as interruption:
            self._interrupted(attempt, interruption)
            return
        except Exception as error:
            no_worker = StageError.of(error)
            self._end(attempt, lambda job, now: failed_from(job, attempt.stage, no_worker, now))
            return
        if not self._started(attempt):
            return
        try:
            output = self._call(attempt, kind, stage)
        except LaneInterruption as interruption:
            self._interrupted(attempt, interruption)
            return
        except Exception as error:
            self._end(attempt, _close_stage(attempt.stage, state="failed", error=StageError.of(error)))
            return
        self._keep(attempt, kind, output, attempt.attempt_id, None)

    def publish(self, job_id: str, index: int) -> None:
        """Publish one stage as ``<job>.<index>``; a repeat after a crash returns the first publication. A folder that
        refuses the publication's write raises :class:`JobStoreUnwritableError`, which pauses the queue: the
        publication undid what it staged, or finishes what it committed when it is repeated."""
        job = self._book.get(job_id)
        stage, kind = job.stages[index], KINDS[job.kind]
        publication_id = job.publication_id(index)
        try:
            if kind.publish is None or stage.output is None or stage.output_sha256 is None:
                raise JobRecordError(f"Stage {index} of job {job_id} has nothing recorded to publish.")
            audio = self._book.store.read_blob(job_id, stage_output_name(index), stage.output_sha256)
            try:
                result = kind.publish(stage.output, audio, publication_id, self._context)
            except OSError as error:
                if kind.publication_root is None:
                    raise
                raise unwritable(kind.publication_root(self._context), error) from error
        except JobStoreUnwritableError:
            raise
        except Exception as error:
            failure = publication_failure(error, publication_id, kind, self._context)
            self._book.change(job_id, _close_stage(index, state="failed", error=failure))
            return
        self._book.change(job_id, _close_stage(index, state="done", result=result))
        self.forget(kind, publication_id)

    def leftovers(self, job: Job) -> None:
        """Remove what a cancelled stage left in its job's folder: a take written before a pause cut its attempt
        short, which nothing reads again."""
        for stage in job.stages:
            if stage.state == "cancelled":
                self.discard_output(job.id, stage.index)

    def discard_output(self, job_id: str, index: int) -> None:
        with suppress(OSError, VoicesError):
            self._book.store.remove_blob(job_id, stage_output_name(index))

    def forget(self, kind: Kind, publication_id: str) -> None:
        """Drop a publication's receipt once its job records the result; a receipt left over is retried at start."""
        if kind.publication_root is not None:
            with suppress(OSError, VoicesError):
                publication.forget(kind.publication_root(self._context), publication_id)

    def _call(self, attempt: Attempt, kind: Kind, stage: Stage) -> StageOutput:
        inputs = stage.input
        if inputs is None:
            raise JobRecordError(f"Stage {stage.index} of job {attempt.job_id} has no captured input.")
        read = partial(self._book.store.read_blob, attempt.job_id)

        def call() -> StageOutput:
            return kind.run(inputs, read, self._context)

        return call() if self._lane is None or not attempt.roles else self._lane.call(attempt, call)

    def _started(self, attempt: Attempt) -> bool:
        """Mark the stage running, unless its job was cancelled while it waited for a worker."""
        with self._book.lock:
            job, now = self._book.get(attempt.job_id), self._book.clock()
            if job.cancel_requested:
                self._book.commit(cancelled_from(job, attempt.stage, now))
                return False
            job = with_stage(job, attempt.stage, now, state="running", attempt=attempt.attempt_id)
            self._book.commit(moved(job, "running", now))
            return True

    def _keep(self, attempt: Attempt, kind: Kind, output: StageOutput, made_by: str, digest: str | None) -> None:
        """Write the take, record it, and publish it for a kind that publishes. A store that refuses either keeps
        the take in memory for the stage's next attempt and raises, which pauses the queue."""
        try:
            if digest is None and output.audio is not None:
                with self._book.recording():
                    digest = self._book.store.write_blob(attempt.job_id, stage_output_name(attempt.stage), output.audio)
            publishing = self._produced(attempt, kind, output, digest)
        except JobStoreUnwritableError:
            self._unkept = _Unkept(attempt.job_id, attempt.stage, made_by, output, digest)
            raise
        if publishing:
            self.publish(attempt.job_id, attempt.stage)

    def _produced(self, attempt: Attempt, kind: Kind, output: StageOutput, digest: str | None) -> bool:
        """Settle a finished call: discarded when cancelled, else returned, or marked for publishing (True)."""
        with self._book.lock:
            job, now = self._book.get(attempt.job_id), self._book.clock()
            if not job.cancel_requested:
                state = "done" if kind.publish is None else "publishing"
                job = with_stage(job, attempt.stage, now, state=state, output=output.output, output_sha256=digest)
                self._book.commit(after_stage(job, now) if kind.publish is None else moved(job, "publishing", now))
                return kind.publish is not None
            self._book.commit(cancelled_from(job, attempt.stage, now))
        self.discard_output(attempt.job_id, attempt.stage)
        return False

    def _interrupted(self, attempt: Attempt, interruption: LaneInterruption) -> None:
        """Requeue a stage the lane ended before it produced anything, unless its job was cancelled."""

        def requeued(job: Job, now: datetime) -> Job:
            job = with_stage(job, attempt.stage, now, state="pending", attempt=None)
            return waiting(job, interruption.code, interruption.text, interruption.holder, now)

        self._end(attempt, requeued)

    def _end(self, attempt: Attempt, change: Change) -> None:
        """Record how an attempt ended; a cancelled job's unpublished stages are cancelled whatever happened."""

        def ended(job: Job, now: datetime) -> Job:
            return cancelled_from(job, attempt.stage, now) if job.cancel_requested else change(job, now)

        self._book.change(attempt.job_id, ended)


def _close_stage(index: int, **changes: object) -> Change:
    """A change that ends one stage as given, then moves its job on."""

    def closed(job: Job, now: datetime) -> Job:
        return after_stage(with_stage(job, index, now, **changes), now)

    return closed
