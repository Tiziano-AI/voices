"""The job runner: a home's one queue of engine work, first in first out, one stage at a time.

A job keeps its place by submit order and runs all its stages before the next job starts. Each stage is one engine
call: on the Mac straight on the in-process engine, on the DGX Spark through the lane that holds the GPU for the
service's worker. A stage's output is written to its job's folder before anything is decided about it; a kind that
publishes then marks the stage ``publishing`` and publishes it as ``<job>.<stage>``. From that mark on the
publication always finishes, and a published stage is never run again.

Cancelling a job that waits for its turn ends it at once. Cancelling the running job asks the lane to end its
attempt (the Mac cannot stop an MLX call, so its result is discarded when the call returns); nothing it produced is
published. A cancel that arrives while a stage publishes lets that publication finish and cancels what follows.

Constructing a runner recovers its store: a publication a crash interrupted is finished; a stage that was running
never reached ``publishing``, so it is proven unpublished and goes back to the queue unless its job was cancelled;
a record that cannot be read is reported in ``problems`` and left as it is.
"""

import re
import threading
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

from voices.domain.engine_contracts import Engine
from voices.domain.errors import InvalidInputError, JobKeyConflictError, JobNotFoundError, JobRecordError, VoicesError
from voices.jobs.book import Clock, JobBook, utc_clock
from voices.jobs.lane import Attempt, Lane, LaneInterruption
from voices.jobs.model import (
    BEHIND_JOB_TEXT,
    RESTARTED_TEXT,
    Job,
    Stage,
    StageError,
    WaitCode,
    WaitReason,
    after_stage,
    cancelled_from,
    failed_from,
    moved,
    settled,
    waiting,
    with_stage,
)
from voices.jobs.stages import (
    KINDS,
    Capture,
    JobRequest,
    Kind,
    StageContext,
    StageOutput,
    capture,
    publication_failure,
    request_digest,
)
from voices.jobs.store import JobStore, stage_output_name
from voices.store import publication

KEEP_ENDED = timedelta(hours=24)
_CLIENT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
Change = Callable[[Job, datetime], Job]


class JobRunner:
    """Queue, run and recover one home's jobs; ``lane`` is None on the Mac, whose engine runs in this process."""

    def __init__(
        self,
        store: JobStore,
        engine: Engine,
        lane: Lane | None,
        clock: Clock = utc_clock,
        *,
        library: Path,
        out_dir: Path,
        keep: timedelta = KEEP_ENDED,
    ) -> None:
        self._book = JobBook(store, clock)
        self._lane = lane
        self._context = StageContext(engine, library, out_dir)
        self._keep = keep
        self._submitting = threading.Lock()
        self._active: Attempt | None = None
        self._idle = True
        self._stopping = False
        self._thread: threading.Thread | None = None
        self.fault: Exception | None = None
        self.problems = self._book.load()
        self._recover()

    def submit(self, request: JobRequest, *, client_key: str) -> Job:
        """Queue a request once per client key: the same key and request return the job it already made."""
        if _CLIENT_KEY.fullmatch(client_key) is None:
            raise InvalidInputError("A client key is 1 to 128 letters, digits, '_', '.', ':' or '-'.")
        digest = request_digest(request)
        with self._submitting:
            known = self._book.keyed(client_key)
            if known is not None:
                if known.request_sha256 != digest:
                    raise JobKeyConflictError(f"Client key '{client_key}' already submitted a different request.")
                return known
            captured = capture(request, self._context)
            return self._book.add(self._new_job(request.kind, client_key, digest, captured), captured.blobs)

    def cancel(self, job_id: str) -> Job:
        """End a waiting job at once; ask the running one to stop; let a publishing stage finish."""
        with self._book.lock:
            job = self._book.get(job_id)
            if job.ended or job.cancel_requested:
                return job
            job = job.model_copy(update={"cancel_requested": True})
            attempt = self._active if self._active is not None and self._active.job_id == job_id else None
            if attempt is None:
                return self._book.commit(cancelled_from(job, 0, self._book.clock()))
            job = self._book.commit(job)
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
        with self._book.lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._loop, name="voices-jobs", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop the background thread once its current stage has ended."""
        with self._book.lock:
            self._stopping = True
            self._book.changed.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join()

    def step(self) -> bool:
        """Run the next stage of the oldest job that has not ended; False when no job waits."""
        with self._book.lock:
            job = self._book.head()
            stage = None if job is None else job.next_stage()
            if job is not None and stage is None:
                self._book.commit(settled(job, self._book.clock()))  # Only a damaged record has nothing left to run.
                return True
            newly_idle, self._idle = job is None and not self._idle, job is None
            attempt = None
            if job is not None and stage is not None:
                roles = frozenset((KINDS[job.kind].role,))
                attempt = Attempt(job.id, stage.index, uuid4().hex, roles, threading.Event(), self._report)
            self._active = attempt
        if attempt is None:
            if newly_idle:
                self._book.purge(self._keep)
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

    def _loop(self) -> None:
        while True:
            with self._book.lock:
                if self._stopping:
                    return
            try:
                worked = self.step()
            except Exception as fault:  # The store cannot record progress: stop rather than guess.
                with self._book.lock:
                    self.fault = fault
                    self._book.changed.notify_all()
                return
            if not worked:  # Idle, and the lane was told: sleep until a submit or close.
                with self._book.lock:
                    while not self._stopping and self._book.head() is None:
                        self._book.changed.wait()

    def _run(self, attempt: Attempt) -> None:
        job = self._book.get(attempt.job_id)
        stage, kind = job.stages[attempt.stage], KINDS[job.kind]
        if stage.state == "publishing":
            self._publish(job.id, stage.index)
            return
        try:
            if self._lane is not None:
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
            return kind.run(inputs, read, self._context)

        return call() if self._lane is None else self._lane.call(attempt, call)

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
            result = kind.publish(stage.output, audio, publication_id, self._context)
        except Exception as error:
            failure = publication_failure(error, publication_id, kind, self._context)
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

    def _new_job(self, kind: str, client_key: str, digest: str, captured: Capture) -> Job:
        now = self._book.clock()
        stages = tuple(
            Stage(index=index, state="pending", since=now, input=stage.input)
            if stage.error is None
            else Stage(index=index, state="failed", since=now, error=StageError.of(stage.error))
            for index, stage in enumerate(captured.stages)
        )
        job = Job(
            id=uuid4().hex,
            kind=kind,
            client_key=client_key,
            request_sha256=digest,
            sequence=self._book.next_sequence(),
            submitted_at=now,
            state="queued",
            since=now,
            reason=WaitReason(code="behind_job", text=BEHIND_JOB_TEXT, since=now),
            stages=stages,
        )
        return settled(job, now)

    def _discard_output(self, job_id: str, index: int) -> None:
        with suppress(OSError, VoicesError):
            self._book.store.remove_blob(job_id, stage_output_name(index))

    def _forget(self, kind: Kind, publication_id: str) -> None:
        """Drop a publication's receipt once its job records the result; a receipt left over is retried at start."""
        if kind.publication_root is not None:
            with suppress(OSError, VoicesError):
                publication.forget(kind.publication_root(self._context), publication_id)

    def _recover(self) -> None:
        """Bring every job found to a state the queue can act on, before anything else can reach it."""
        for job in self._book.jobs():
            if not job.ended:
                self._resume(job)
            for stage in self._book.get(job.id).stages:
                if stage.state == "done":
                    self._forget(KINDS[job.kind], job.publication_id(stage.index))
        self._book.purge(self._keep)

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
