"""One attempt at one stage: its worker, its engine call, keeping its take and publishing it.

The runner hands :class:`StageRunner` the next stage of the job at the head of the queue as an
:class:`~voices.jobs.lane.Attempt`. A stage that needs a model first proves the store still writes, then asks the
lane for a worker (the DGX Spark's; the Mac has no lane), is recorded ``running`` and makes one engine call through
an engine that asks the attempt's latch first (``voices.jobs.latch``), so a cancelled job's call is refused before
it starts: a failed call fails the stage, and a call the lane ended goes back to the queue. Its take is then written
to the job's folder and recorded, and a kind that publishes marks the stage ``publishing`` and publishes it as
``<job>.<stage>``; from that mark on the publication always finishes, and a published stage is never run again.
Once a stage has ended, the captured files no stage left to run reads are removed.

Only the engine's own failure fails a stage, or a take or a result past the room kept for takes (``voices.jobs.room``),
which ends its job before anything of it is kept, or a publication that, once settled, published nothing. That room
is reserved before the take is written and held until its record commits. A store that refuses a write (a full disk,
a folder made unwritable) raises out of :meth:`StageRunner.run`, so the queue pauses with every job as it last
recorded it; so do outputs or a library that refuse a publication's write, and a publication that began and cannot
be finished yet (committed, or its record cannot say): the stage stays ``publishing`` until it publishes, once, and is
never told failed meanwhile. An engine call's outcome the store would not keep or record is kept in memory: the
stage's next attempt records it without a worker or the engine. Any other stage found ``running`` was cut short by a
pause before its outcome was recorded: it goes back to ``pending`` and runs again, waiting for its worker as before.
"""

from collections.abc import Callable, Collection
from contextlib import AbstractContextManager, ExitStack, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial

from voices.domain.errors import (
    JobNotFoundError,
    JobQueueFullError,
    JobRecordError,
    JobStoreUnwritableError,
    PublicationConflictError,
    PublicationUnfinishedError,
    VoicesError,
)
from voices.jobs.book import JobBook
from voices.jobs.kind import Kind, StageContext, StageOutput
from voices.jobs.lane import Attempt, Lane, LaneInterruption
from voices.jobs.latch import PermittedEngine
from voices.jobs.model import (
    Job,
    JsonObject,
    Stage,
    StageError,
    after_stage,
    cancelled_from,
    failed_from,
    moved,
    waiting,
    with_stage,
)
from voices.jobs.stages import KINDS, publication_failure, published_result
from voices.jobs.store import encode, stage_output_name, unwritable
from voices.jobs.takes import FULL_AT_RESULT, FULL_AT_TAKE
from voices.store import publication

Change = Callable[[Job, datetime], Job]
Room = Callable[[str, int, Collection[str], str | None], AbstractContextManager[None]]  # TakeRoom.growing
RECORD_SLACK = 64  # What a record's revision and times may add between its room being reserved and its commit.


@dataclass(frozen=True, slots=True)
class _Unkept:
    """An engine call's outcome the store refused to keep or to record: the attempt that made it, its take or its
    failure, and the take's digest once written (a stage that makes no audio has none)."""

    job_id: str
    stage: int
    made_by: str
    outcome: StageOutput | StageError
    digest: str | None


class StageRunner:
    """Run attempts at stages for one runner's book, context and lane; ``lane`` is None on the Mac. ``room`` reserves
    room for an outcome within the bounds on kept takes."""

    def __init__(self, book: JobBook, context: StageContext, lane: Lane | None, room: Room) -> None:
        self._book = book
        self._context = context
        self._lane = lane
        self._room = room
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
            self.tidy(self._book.change(job.id, lambda job, now: cancelled_from(job, attempt.stage, now)))
            return
        if stage.state == "running":
            if unkept is not None and (unkept.job_id, unkept.stage, unkept.made_by) == (
                job.id,
                stage.index,
                stage.attempt,
            ):
                self._settle(attempt, kind, unkept.outcome, unkept.made_by, unkept.digest)
                return
            self.discard_output(job.id, stage.index)  # A pause cut it short: it waits for its worker and runs again.
            self._book.change(
                job.id, lambda job, now: with_stage(job, attempt.stage, now, state="pending", attempt=None)
            )
        if self._lane is not None and attempt.roles:
            with self._book.recording():  # A store that cannot record pauses the queue before it holds a worker.
                self._book.store.probe()
            try:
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
            outcome: StageOutput | StageError = self._call(attempt, kind, stage)
        except LaneInterruption as interruption:
            self._interrupted(attempt, interruption)
            return
        except Exception as error:
            outcome = StageError.of(error)
        self._settle(attempt, kind, outcome, attempt.attempt_id, None)

    def publish(self, job_id: str, index: int) -> None:
        """Publish one stage as ``<job>.<index>``; a repeat after a crash returns the first publication.

        A folder that refuses the publication's write raises :class:`JobStoreUnwritableError`, and a publication that
        began and cannot be finished yet :class:`PublicationUnfinishedError`; either pauses the queue with the stage
        still ``publishing``, and the repeat finishes what was committed. Any other failure settles the stage's own
        publication and ends the stage as its receipt then shows: ``failed`` only when nothing of it was published
        (a save refused because its voice changed fails with that refusal, which every repeat of its id gets until
        the stage records it), ``done`` when it was."""
        job = self._book.get(job_id)
        stage, kind = job.stages[index], KINDS[job.kind]
        publication_id = job.publication_id(index)
        try:
            if kind.publish is None or kind.publication_root is None or stage.output is None or not stage.output_sha256:
                raise JobRecordError(f"Stage {index} of job {job_id} has nothing recorded to publish.")
            audio = self._book.store.read_blob(job_id, stage_output_name(index), stage.output_sha256)
            try:
                result = kind.publish(stage.output, audio, publication_id, self._context)
            except OSError as error:
                raise unwritable(kind.publication_root(self._context), error) from error
        except JobStoreUnwritableError, PublicationUnfinishedError:
            raise
        except Exception as error:
            reconciled = self._reconciled(kind, publication_id, error)
            if reconciled is None:
                failure = publication_failure(error)
                self._book.change(job_id, _close_stage(index, state="failed", error=failure))
                self.forget(kind, publication_id)  # A refused save's receipt goes once the stage records its refusal.
                return
            result = reconciled
        self._book.change(job_id, _close_stage(index, state="done", result=result))
        self.forget(kind, publication_id)

    def leftovers(self, job: Job) -> None:
        """Remove what a cancelled stage left in its job's folder: a take written before a pause cut its attempt
        short, which nothing reads again, and the captured files no stage left to run reads."""
        for stage in job.stages:
            if stage.state == "cancelled":
                self.discard_output(job.id, stage.index)
        self.tidy(job)

    def tidy(self, job: Job) -> None:
        """Remove the captured files no stage of ``job`` left to run reads. Unflushed: a crash may bring one back,
        and the next start removes it again."""
        unread = unread_inputs(job)
        if unread:
            with suppress(OSError, VoicesError):
                kept = self._book.store.sizes(job.id)
                for name in sorted(unread & kept.keys()):
                    self._book.store.remove_blob(job.id, name, flush=False)

    def _reconciled(self, kind: Kind, publication_id: str, error: Exception) -> JsonObject | None:
        """After a publication failed, settle it as recovery would and read its receipt: return what it published, or
        None when nothing of it was or will be published (it never began, or was undone). Raise
        :class:`PublicationUnfinishedError` while it is committed and cannot be finished yet, or its record cannot say:
        the queue then waits and settles it again."""
        if kind.publication_root is None or isinstance(error, PublicationConflictError):
            return None  # Another publication holds the id, or its own refusal undid it: this one never happens.
        root = kind.publication_root(self._context)
        try:
            found = publication.receipt(root, publication_id) if publication.published(root, publication_id) else None
        except OSError as cause:
            raise unwritable(root, cause) from error
        except VoicesError as cause:
            raise PublicationUnfinishedError(str(cause), root=root) from error
        if found is not None and found.state == "done":
            return published_result(found)
        return None

    def discard_output(self, job_id: str, index: int) -> None:
        with suppress(OSError, VoicesError):
            self._book.store.remove_blob(job_id, stage_output_name(index))

    def forget(self, kind: Kind, publication_id: str) -> None:
        """Drop a publication's receipt once its job records the result or refusal; one left over is retried at
        start."""
        if kind.publication_root is not None:
            with suppress(OSError, VoicesError):
                publication.forget(kind.publication_root(self._context), publication_id)

    def _call(self, attempt: Attempt, kind: Kind, stage: Stage) -> StageOutput:
        inputs = stage.input
        if inputs is None:
            raise JobRecordError(f"Stage {stage.index} of job {attempt.job_id} has no captured input.")
        read = partial(self._book.store.read_blob, attempt.job_id)
        context = replace(self._context, engine=PermittedEngine(self._context.engine, attempt))

        def call() -> StageOutput:
            return kind.run(inputs, read, context)

        return call() if self._lane is None or not attempt.roles else self._lane.call(attempt, call)

    def _started(self, attempt: Attempt) -> bool:
        """Mark the stage running, unless its job was cancelled while it waited for a worker."""
        with self._book.writing(attempt.job_id):
            job, now = self._book.get(attempt.job_id), self._book.clock()
            if job.cancel_requested:
                self.tidy(self._book.commit(cancelled_from(job, attempt.stage, now)))
                return False
            job = with_stage(job, attempt.stage, now, state="running", attempt=attempt.attempt_id)
            self._book.commit(moved(job, "running", now))
            return True

    def _settle(
        self, attempt: Attempt, kind: Kind, outcome: StageOutput | StageError, made_by: str, digest: str | None
    ) -> None:
        """Keep an engine call's outcome: write its take, record it, and publish it for a kind that publishes; or
        record its failure. One past the room kept for takes fails the stage instead, before anything is kept. A
        store that refuses a write keeps the outcome in memory for the next attempt and raises, pausing the queue."""
        try:
            with ExitStack() as held:
                if isinstance(outcome, StageOutput):
                    try:
                        held.enter_context(self._reserve(attempt, kind, outcome, digest))
                    except JobQueueFullError as full:
                        outcome = StageError.of(full)
                if isinstance(outcome, StageError):
                    held.enter_context(self._reserve(attempt, kind, outcome, digest))  # Never refused.
                elif outcome.audio is not None and digest is None:
                    with self._book.recording():
                        name = stage_output_name(attempt.stage)
                        digest = self._book.store.write_blob(attempt.job_id, name, outcome.audio)
                if isinstance(outcome, StageError):
                    self._end(attempt, _close_stage(attempt.stage, state="failed", error=outcome))
                    if digest is not None:  # A take kept before its room was refused on a later attempt.
                        self.discard_output(attempt.job_id, attempt.stage)
                    publishing = False
                else:
                    publishing = self._produced(attempt, kind, outcome, digest)
        except JobStoreUnwritableError:
            self._unkept = _Unkept(attempt.job_id, attempt.stage, made_by, outcome, digest)
            raise
        with suppress(JobNotFoundError):  # An ended kept job may already have made room for another.
            self.tidy(self._book.get(attempt.job_id))
        if publishing:
            self.publish(attempt.job_id, attempt.stage)

    def _reserve(
        self, attempt: Attempt, kind: Kind, outcome: StageOutput | StageError, digest: str | None
    ) -> AbstractContextManager[None]:
        """Reserve room for an outcome's take, unless written, and its record's growth, less the files it frees."""
        job, now = self._book.get(attempt.job_id), self._book.clock()
        if isinstance(outcome, StageError):
            after, audio, refusal = _close_stage(attempt.stage, state="failed", error=outcome)(job, now), 0, None
        else:
            after = _kept(job, attempt.stage, kind, outcome, "0" * 64, now)
            audio = len(outcome.audio) if outcome.audio is not None and digest is None else 0
            refusal = FULL_AT_RESULT if outcome.audio is None else FULL_AT_TAKE
        after = after.model_copy(update={"revision": job.revision + 1})
        grows = audio + max(0, len(encode(after)) - len(encode(job))) + RECORD_SLACK
        return self._room(job.id, grows, unread_inputs(after), refusal)

    def _produced(self, attempt: Attempt, kind: Kind, output: StageOutput, digest: str | None) -> bool:
        """Settle a finished call: discarded when cancelled, else returned, or marked for publishing (True)."""
        with self._book.writing(attempt.job_id):
            job, now = self._book.get(attempt.job_id), self._book.clock()
            if not job.cancel_requested:
                self._book.commit(_kept(job, attempt.stage, kind, output, digest, now))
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


def _kept(job: Job, index: int, kind: Kind, output: StageOutput, digest: str | None, now: datetime) -> Job:
    """A job once a stage's take is kept: the stage done, or publishing for a kind that publishes."""
    state = "done" if kind.publish is None else "publishing"
    job = with_stage(job, index, now, state=state, output=output.output, output_sha256=digest)
    return after_stage(job, now) if kind.publish is None else moved(job, "publishing", now)


def unread_inputs(job: Job) -> set[str]:
    """The captured files a job's stages read that no stage still waiting or running reads."""
    reads = KINDS[job.kind].reads
    named = [(stage, reads(stage.input or {})) for stage in job.stages]
    every = {name for _stage, names in named for name in names}
    live = {name for stage, names in named if stage.state in ("pending", "running") for name in names}
    return every - live


def _close_stage(index: int, **changes: object) -> Change:
    """A change that ends one stage as given, then moves its job on."""

    def closed(job: Job, now: datetime) -> Job:
        return after_stage(with_stage(job, index, now, **changes), now)

    return closed
