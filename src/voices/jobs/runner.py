"""The job runner: a home's one queue of engine work, first in first out, one stage at a time.

A job keeps its place by submit order and runs all its stages before the next job starts. Each stage is one engine
call: on the Mac straight on the in-process engine, on the DGX Spark through the lane that holds the GPU for the
service's worker; a stage that needs no model runs in place. A stage's output is written to its job's folder before
anything is decided about it; a kind that publishes then marks the stage ``publishing`` and publishes it as
``<job>.<stage>``. From that mark on the publication always finishes, and a published stage is never run again.

Cancelling a job that waits for its turn ends it at once. Cancelling the running job asks the lane to end its
attempt (the Mac cannot stop an MLX call, so its result is discarded when the call returns); nothing it produced is
published. A cancel that arrives while a stage publishes lets that publication finish and cancels what follows. A
cancel the store cannot record is held in memory (``held``) and honoured all the same while this runner lives.

Constructing a runner recovers its store: a publication a crash interrupted is finished; a stage that was running
never reached ``publishing``, so it is proven unpublished and goes back to the queue unless its job was cancelled;
a record that cannot be read is reported in ``problems`` and left as it is, and its client key submits nothing
until that folder is gone. ``voices.jobs.loop`` runs the queue in the background and pauses it (``stall``) while
the store cannot record progress.
"""

import re
import threading
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial
from uuid import uuid4

from voices.domain.errors import InvalidInputError, JobKeyConflictError, JobNotFoundError, JobRecordError, VoicesError
from voices.jobs.book import Clock, JobBook, JobProblem, utc_clock
from voices.jobs.kind import Kind, StageContext, StageOutput
from voices.jobs.lane import Attempt, Lane, LaneInterruption
from voices.jobs.loop import STALL_RETRY_SECONDS, QueueLoop, Stall
from voices.jobs.model import (
    RESTARTED_TEXT,
    Job,
    Stage,
    StageError,
    WaitCode,
    after_stage,
    cancelled_from,
    failed_from,
    moved,
    new_job,
    settled,
    waiting,
    with_stage,
)
from voices.jobs.stages import KINDS, JobRequest, capture, publication_failure, request_digest
from voices.jobs.store import JobStore, new_job_id, stage_output_name
from voices.jobs.takes import JobLimits, TakeShelf
from voices.store import publication

KEEP_ENDED = timedelta(hours=24)
_CLIENT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
Change = Callable[[Job, datetime], Job]


class JobRunner:
    """Queue, run and recover one home's jobs; ``lane`` is None on the Mac, whose engine runs in this process.

    ``takes`` keeps what previews and reviews leave for their caller and publishes each take once.
    """

    def __init__(
        self,
        store: JobStore,
        context: StageContext,
        lane: Lane | None,
        clock: Clock = utc_clock,
        *,
        keep: timedelta = KEEP_ENDED,
        limits: JobLimits = JobLimits(),
        retry: float = STALL_RETRY_SECONDS,
    ) -> None:
        self._book = JobBook(store, clock)
        self._lane = lane
        self.context = context
        self.takes = TakeShelf(self._book, limits, (context.library, context.out_dir))
        self._keep = keep
        self._submitting = threading.Lock()
        self._active: Attempt | None = None
        self._idle = True
        self._queue = QueueLoop(self._book, self.step, lane, retry)
        self._book.load()
        self._recover()

    @property
    def stall(self) -> Stall | None:
        """Why the background queue is paused, and since when; None while it runs or rests idle."""
        return self._queue.stall

    @property
    def problems(self) -> list[JobProblem]:
        """Each kept job folder this runner does not act on (an unreadable record), while that folder is there."""
        return self._book.problems()

    @property
    def held(self) -> frozenset[str]:
        """The jobs whose cancel is honoured but not yet recorded, because the store could not record it."""
        return self._book.held()

    def submit(self, request: JobRequest, *, client_key: str, attachment: bytes | None = None) -> Job:
        """Queue a request once per client key: the same key and request return the job it already made.

        ``attachment`` is the file a request carries with it (a review's take), named in the request by digest.
        """
        if _CLIENT_KEY.fullmatch(client_key) is None:
            raise InvalidInputError("A client key is 1 to 128 letters, digits, '_', '.', ':' or '-'.")
        digest = request_digest(request)
        with self._submitting:
            known = self._book.keyed(client_key)
            if known is not None:
                if known.request_sha256 != digest:
                    raise JobKeyConflictError(f"Client key '{client_key}' already submitted a different request.")
                return known
            damaged = self._book.damaged(client_key)
            if damaged is not None:
                raise JobRecordError(
                    f"Client key '{client_key}' already made the job in {damaged}, whose record cannot be read, so "
                    "Voices cannot tell whether this request already ran. Look at that folder, then remove it."
                )
            captured = capture(request, self.context, attachment)
            self.takes.admit(request.kind, sum(len(blob) for blob in captured.blobs.values()))
            stages = [StageError.of(stage.error) if stage.error else stage.input or {} for stage in captured.stages]
            job = new_job(
                job_id=new_job_id(client_key),
                kind=request.kind,
                client_key=client_key,
                request_sha256=digest,
                sequence=self._book.next_sequence(),
                stages=stages,
                now=self._book.clock(),
            )
            return self._book.add(job, captured.blobs)

    def cancel(self, job_id: str) -> Job:
        """End a waiting job at once; ask the running one to stop; let a publishing stage finish.

        A cancel the store cannot record is held: shown and acted on at once, recorded before the queue runs again.
        """
        with self._book.lock:
            job = self._book.get(job_id)
            if job.ended or job.cancel_requested:
                return job
            job = job.model_copy(update={"cancel_requested": True})
            attempt = self._active if self._active is not None and self._active.job_id == job_id else None
            if attempt is None:
                return self._book.commit(cancelled_from(job, 0, self._book.clock()), hold=True)
            job = self._book.commit(job, hold=True)
            if job.stages[attempt.stage].state != "publishing":
                attempt.cancelled.set()
            return job

    def get(self, job_id: str) -> Job:
        return self._book.get(job_id)

    def jobs(self, *, active: bool = False) -> list[Job]:
        """Every job kept, in submit order; with ``active`` only those that have not ended."""
        return [job for job in self._book.jobs() if not (active and job.ended)]

    def wait(self, job_id: str, timeout: float, *, revision: int | None = None) -> Job:
        """Return once the job ends, or once its record changes from ``revision`` when given, or at the timeout."""
        return self._book.wait(job_id, timeout, revision)

    def stage_audio(self, job_id: str, index: int) -> bytes:
        """Return one stage's output WAV, exactly as its engine call produced it."""
        stages = self._book.get(job_id).stages
        digest = stages[index].output_sha256 if 0 <= index < len(stages) else None
        if digest is None:
            raise JobNotFoundError(f"Job {job_id} has no audio for stage {index}.")
        return self._book.store.read_blob(job_id, stage_output_name(index), digest)

    def release_now(self) -> None:
        """Ask the lane to give its accelerator back once idle; the Mac has nothing to give back."""
        if self._lane is not None:
            self._lane.release_now()

    def start(self) -> None:
        """Run the queue on a background thread until :meth:`close`."""
        self._queue.start()

    def close(self) -> None:
        """Stop the background thread once its current stage has ended."""
        self._queue.close()

    def step(self) -> bool:
        """Run the next stage of the oldest job that has not ended; False when no job waits.

        Cancels held while the store could not record them are recorded first; until then nothing runs.
        """
        self._book.record_held()
        with self._book.lock:
            job = self._book.head()
            stage = None if job is None else job.next_stage()
            if job is not None and stage is None:
                self._book.commit(settled(job, self._book.clock()))  # Only a damaged record has nothing left to run.
                return True
            newly_idle, self._idle = job is None and not self._idle, job is None
            attempt = None
            if job is not None and stage is not None:
                roles = KINDS[job.kind].roles(stage.input or {})
                attempt = Attempt(job.id, stage.index, uuid4().hex, roles, threading.Event(), self._report)
            self._active = attempt
        if attempt is None:
            if newly_idle:
                self.takes.purge(self._keep)
                if self._lane is not None:
                    self._lane.idle()
            return False
        try:
            self._run(attempt)
        finally:
            with self._book.lock:
                self._active = None
                self._book.changed.notify_all()
        return True

    def _run(self, attempt: Attempt) -> None:
        job = self._book.get(attempt.job_id)
        stage, kind = job.stages[attempt.stage], KINDS[job.kind]
        if stage.state == "publishing":
            self._publish(job.id, stage.index)
            return
        if job.cancel_requested:  # Cancelled while the queue was paused: it asks for no worker and runs nothing.
            self._discard_output(job.id, stage.index)
            self._book.change(job.id, lambda job, now: cancelled_from(job, attempt.stage, now))
            return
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
            digest = self._book.store.write_blob(job.id, stage_output_name(stage.index), output.audio)
        except LaneInterruption as interruption:
            self._interrupted(attempt, interruption)
            return
        except Exception as error:
            self._discard_output(job.id, stage.index)
            self._end(attempt, _close_stage(attempt.stage, state="failed", error=StageError.of(error)))
            return
        if self._produced(attempt, kind, output, digest):
            self._publish(job.id, stage.index)

    def _call(self, attempt: Attempt, kind: Kind, stage: Stage) -> StageOutput:
        inputs = stage.input
        if inputs is None:
            raise JobRecordError(f"Stage {stage.index} of job {attempt.job_id} has no captured input.")
        read = partial(self._book.store.read_blob, attempt.job_id)

        def call() -> StageOutput:
            return kind.run(inputs, read, self.context)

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

    def _produced(self, attempt: Attempt, kind: Kind, output: StageOutput, digest: str) -> bool:
        """Settle a finished call: discarded when cancelled, else returned, or marked for publishing (True)."""
        with self._book.lock:
            job, now = self._book.get(attempt.job_id), self._book.clock()
            if not job.cancel_requested:
                state = "done" if kind.publish is None else "publishing"
                job = with_stage(job, attempt.stage, now, state=state, output=output.output, output_sha256=digest)
                self._book.commit(after_stage(job, now) if kind.publish is None else moved(job, "publishing", now))
                return kind.publish is not None
            self._book.commit(cancelled_from(job, attempt.stage, now))
        self._discard_output(attempt.job_id, attempt.stage)
        return False

    def _publish(self, job_id: str, index: int) -> None:
        """Publish one stage as ``<job>.<index>``; a repeat after a crash returns the first publication."""
        job = self._book.get(job_id)
        stage, kind = job.stages[index], KINDS[job.kind]
        publication_id = job.publication_id(index)
        try:
            if kind.publish is None or stage.output is None or stage.output_sha256 is None:
                raise JobRecordError(f"Stage {index} of job {job_id} has nothing recorded to publish.")
            audio = self._book.store.read_blob(job_id, stage_output_name(index), stage.output_sha256)
            result = kind.publish(stage.output, audio, publication_id, self.context)
        except Exception as error:
            failure = publication_failure(error, publication_id, kind, self.context)
            self._book.change(job_id, _close_stage(index, state="failed", error=failure))
            return
        self._book.change(job_id, _close_stage(index, state="done", result=result))
        self._forget(kind, publication_id)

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

    def _report(self, attempt: Attempt, code: WaitCode, text: str, holder: str | None) -> None:
        """Show why the active job waits for its worker; ignored once its engine call has started."""
        with self._book.lock:
            if self._active is not attempt:
                return
            job = self._book.get(attempt.job_id)
            if job.cancel_requested or job.ended or job.stages[attempt.stage].state != "pending":
                return
            updated = waiting(job, code, text, holder, self._book.clock())
            if (updated.state, updated.reason) != (job.state, job.reason):
                self._book.commit(updated)

    def _discard_output(self, job_id: str, index: int) -> None:
        with suppress(OSError, VoicesError):
            self._book.store.remove_blob(job_id, stage_output_name(index))

    def _forget(self, kind: Kind, publication_id: str) -> None:
        """Drop a publication's receipt once its job records the result; a receipt left over is retried at start."""
        if kind.publication_root is not None:
            with suppress(OSError, VoicesError):
                publication.forget(kind.publication_root(self.context), publication_id)

    def _recover(self) -> None:
        """Bring every job found to a state the queue can act on, before anything else can reach it."""
        for job in self._book.jobs():
            if not job.ended:
                self._resume(job)
            for stage in self._book.get(job.id).stages:
                if stage.state == "done":
                    self._forget(KINDS[job.kind], job.publication_id(stage.index))
        self.takes.purge(self._keep)

    def _resume(self, job: Job) -> None:
        """Finish an interrupted publication; requeue a stage proven unpublished unless the job was cancelled."""
        interrupted = next((stage for stage in job.stages if stage.state in ("running", "publishing")), None)
        if interrupted is not None and interrupted.state == "publishing":
            self._publish(job.id, interrupted.index)
        elif interrupted is not None:
            self._discard_output(job.id, interrupted.index)

        def resumed(job: Job, now: datetime) -> Job:
            if interrupted is not None and interrupted.state == "running":
                job = with_stage(job, interrupted.index, now, state="pending", attempt=None)
            if job.ended or job.cancel_requested:
                return cancelled_from(job, 0, now)
            return settled(waiting(job, "service_restarted", RESTARTED_TEXT, None, now), now)

        self._book.change(job.id, resumed)


def _close_stage(index: int, **changes: object) -> Change:
    """A change that ends one stage as given, then moves its job on."""

    def closed(job: Job, now: datetime) -> Job:
        return after_stage(with_stage(job, index, now, **changes), now)

    return closed
