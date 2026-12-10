"""The job runner: a home's one queue of engine work, first in first out, one stage at a time.

A job keeps its place by submit order and runs all its stages before the next job starts. Each stage is one engine
call: on the Mac straight on the in-process engine, on the DGX Spark through the lane that holds the GPU for the
service's worker; a stage that needs no model runs in place. ``voices.jobs.stage_runner`` runs one attempt at a stage,
keeps its take and publishes it. While the lane gets a worker ready the job shows why it waits. That wait is shown,
not recorded: a restart replaces it with ``service_restarted`` anyway, and a disk that cannot record must not end
the lane's attempt halfway to the GPU.

Cancelling a job that waits for its turn ends it at once. Cancelling the running job cancels its attempt's latch
(``voices.jobs.latch``): no engine call is permitted from then on, and a call already under way is ended by the lane
(the Mac cannot stop an MLX call, so its result is discarded when the call returns); nothing it produced is
published. A cancel that arrives while a stage publishes lets that publication finish and cancels what follows. A
cancel the store cannot record is held in memory (``held``) and honoured all the same while this runner lives; a
restart before it is recorded forgets it.

Submissions of one client key take turns, and the first settles a submission of that key whose write raised before
it makes any other job (``voices.jobs.book``), so one key makes one job whatever the disk did.

Constructing a runner first finishes or undoes every publication a crash left in its library and outputs, under the lock
its Studio or service holds, before anything can submit; one it must leave as it is, or a folder it cannot use, is
listed in ``problems`` and fails nothing else. It then recovers its store: a job's publication a crash interrupted is
finished, or, when it cannot be finished yet, left ``publishing`` for the queue to finish once it can; a save its
recovery refused (the voice it was to replace changed) fails its stage with that refusal; a stage that was
running never reached ``publishing``, so it is proven unpublished and goes back to the queue unless its job was
cancelled, and the job counts that interruption: the second fails it rather than run it a third time. A record that
cannot be read, or a second copy of a client key's job, is reported in ``problems`` and left as it is; an unreadable
one's client key submits nothing until that folder is gone. ``voices.jobs.loop`` runs the queue in the background and
pauses it (``stall``) while the store cannot record progress. A take a cancelled stage left in its job's folder goes
once the cancel is recorded.
"""

import os
import re
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

from voices.domain.errors import (
    InvalidInputError,
    JobKeyConflictError,
    JobNotFoundError,
    JobRecordError,
    JobStoreUnwritableError,
    PublicationUnfinishedError,
    VoicesError,
)
from voices.jobs.book import Clock, JobBook, JobProblem, utc_clock
from voices.jobs.kind import StageContext
from voices.jobs.lane import Attempt, Lane
from voices.jobs.latch import Halt
from voices.jobs.loop import STALL_RETRY_SECONDS, QueueLoop, Stall
from voices.jobs.model import (
    INTERRUPTED_TWICE,
    RESTARTED_TEXT,
    Job,
    StageError,
    WaitCode,
    cancelled_from,
    failed_from,
    new_job,
    settled,
    waiting,
    with_stage,
)
from voices.jobs.stage_runner import StageRunner
from voices.jobs.stages import KINDS, JobRequest, capture, request_digest
from voices.jobs.store import JobStore, new_job_id, stage_output_name
from voices.jobs.takes import JobLimits, TakeShelf
from voices.store import publication
from voices.store.publication_journal import ENTRY_SUFFIX, JOURNAL_DIRECTORY

KEEP_ENDED = timedelta(hours=24)
_CLIENT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def require_client_key(client_key: str) -> str:
    """Accept a caller's key for one request: 1 to 128 letters, digits, '_', '.', ':' or '-'."""
    if _CLIENT_KEY.fullmatch(client_key) is None:
        raise InvalidInputError("A client key is 1 to 128 letters, digits, '_', '.', ':' or '-'.")
    return client_key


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
        self._stages = StageRunner(self._book, context, lane, self.takes.room)
        self._keep = keep
        self._active: Attempt | None = None
        self._current: str | None = None  # The job whose stages the queue runs until it ends.
        self._idle = True
        self._queue = QueueLoop(self._book, self.step, lane, retry)
        self._unfinished: list[tuple[JobProblem, Callable[[], bool]]] = []
        self._book.load()
        self._recover()

    @property
    def stall(self) -> Stall | None:
        """Why the background queue is paused, and since when; None while it runs or rests idle."""
        return self._queue.stall

    @property
    def problems(self) -> list[JobProblem]:
        """Each kept job folder this runner does not act on (an unreadable record), while that folder is there, then
        each publication its start had to leave as it is, for as long as it is still left."""
        return [*self._book.problems(), *(problem for problem, left in self._unfinished if left())]

    @property
    def held(self) -> frozenset[str]:
        """The jobs whose cancel is honoured but not yet recorded, because the store could not record it."""
        return self._book.held()

    def submit(
        self,
        request: JobRequest,
        *,
        client_key: str,
        attachment: bytes | None = None,
        waiting: Callable[[], bool] | None = None,
    ) -> Job:
        """Queue a request once per client key: the same key and request return the job it already made.

        ``attachment`` is the file a request carries with it (a review's take), named in the request by digest.
        ``waiting`` says whether the caller still waits for the answer; asked in the key's turn just before a new job
        is made, it orders a caller that left against a lookup of its key (:meth:`keyed`): the lookup either finds
        the job or this submit makes none.
        """
        digest = request_digest(request)
        with self._book.submitting(require_client_key(client_key)):
            known = self._known(client_key)
            if known is not None:
                if known.request_sha256 != digest:
                    raise JobKeyConflictError(f"Client key '{client_key}' already submitted a different request.")
                return known
            if waiting is not None and not waiting():
                raise InvalidInputError("Nothing was queued: the caller had gone, or could not be reached in time.")
            captured = capture(request, self.context, attachment)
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
            with self.takes.admitting(job, captured.blobs):
                return self._book.add(job, captured.blobs)

    def keyed(self, client_key: str) -> Job | None:
        """The job a client key made, if it is kept, and None if it made none; makes no job. A submission of the key
        under way finishes first, and one whose write raised is settled."""
        with self._book.submitting(require_client_key(client_key)):
            return self._known(client_key)

    def _known(self, client_key: str) -> Job | None:
        """The key's job, holding its turn; refused while a job it may have made cannot be read."""
        known = self._book.keyed(client_key)
        damaged = None if known is not None else self._book.damaged(client_key)
        if damaged is not None:
            raise JobRecordError(
                f"Client key '{client_key}' already made the job in {damaged}, whose record cannot be read, so "
                "Voices cannot tell whether this request already ran. Look at that folder, then remove it."
            )
        return known

    def cancel(self, job_id: str) -> Job:
        """End a waiting job at once; cancel the running one's attempt; let a publishing stage finish.

        A cancel the store cannot record is held: shown and acted on at once, recorded before the queue runs again.
        """
        halt: Halt | None = None
        with self._book.writing(job_id):
            job = self._book.get(job_id)
            if job.ended or job.cancel_requested:
                return job
            job = job.model_copy(update={"cancel_requested": True})
            attempt = self._active if self._active is not None and self._active.job_id == job_id else None
            if attempt is None:
                job = self._book.commit(cancelled_from(job, 0, self._book.clock()), hold=True)
            else:
                job = self._book.commit(job, hold=True)
                if job.stages[attempt.stage].state != "publishing":
                    halt = attempt.cancel()
        if halt is not None:
            halt()  # Only once the job's writer is left: a halt may take as long as ending a worker does.
        if attempt is None and job.id not in self._book.held():
            self._stages.leftovers(job)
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
        for recorded in self._book.record_held():
            self._stages.leftovers(recorded)
        job = self._book.head(prefer=self._current)
        stage = None if job is None else job.next_stage()
        if job is not None and stage is None:  # Only a damaged record has nothing left to run.
            self._book.change(job.id, settled)
            return True
        newly_idle, self._idle = job is None and not self._idle, job is None
        attempt = None
        if job is not None and stage is not None:
            roles = KINDS[job.kind].roles(stage.input or {})
            attempt = Attempt(job.id, stage.index, uuid4().hex, roles, self._report)
            self._current = job.id
        self._active = attempt
        if attempt is None:
            if newly_idle:
                self.takes.purge(self._keep)
                if self._lane is not None:
                    self._lane.idle()
            return False
        try:
            self._stages.run(attempt)
        finally:
            self._active = None
            with self._book.lock:
                self._book.changed.notify_all()
        return True

    def _report(self, attempt: Attempt, code: WaitCode, text: str, holder: str | None) -> None:
        """Show why the active job waits for its worker; ignored once its engine call has started.

        Shown, never recorded: a restart queues every job anew with ``service_restarted``, so a recorded wait would
        never be read back, and a disk that cannot record cannot unwind the lane in the middle of getting the GPU.
        """
        with suppress(JobNotFoundError), self._book.writing(attempt.job_id):
            if self._active is not attempt:
                return
            job = self._book.get(attempt.job_id)
            if job.cancel_requested or job.ended or job.stages[attempt.stage].state != "pending":
                return
            updated = waiting(job, code, text, holder, self._book.clock())
            if (updated.state, updated.reason) != (job.state, job.reason):
                self._book.show(updated)

    def _recover(self) -> None:
        """Bring every publication and job found to a state the queue can act on, before anything else can reach it."""
        roots = dict.fromkeys((self.context.library, self.context.out_dir))
        self._unfinished = [problem for root in roots for problem in _recover_publications(root)]
        for job in self._book.jobs():
            if not job.ended:
                self._resume(job)
            job = self._book.get(job.id)
            for stage in job.stages:
                if stage.state in ("done", "failed"):  # Its result or a save's refusal is recorded.
                    self._stages.forget(KINDS[job.kind], job.publication_id(stage.index))
            self._stages.tidy(job)  # A crash may have brought back an input removed without a flush.
        self.takes.purge(self._keep)

    def _resume(self, job: Job) -> None:
        """Finish an interrupted publication; requeue a stage proven unpublished unless the job was cancelled, or
        fail it when this is the second start to find it running."""
        interrupted = next((stage for stage in job.stages if stage.state in ("running", "publishing")), None)
        if interrupted is not None and interrupted.state == "publishing":
            with suppress(JobStoreUnwritableError, PublicationUnfinishedError):  # The queue publishes it once it can.
                self._stages.publish(job.id, interrupted.index)
        elif interrupted is not None:
            self._stages.discard_output(job.id, interrupted.index)

        def resumed(job: Job, now: datetime) -> Job:
            if interrupted is not None and interrupted.state == "running":
                job = with_stage(job, interrupted.index, now, state="pending", attempt=None)
                if not job.cancel_requested:
                    job = job.model_copy(update={"interruptions": job.interruptions + 1})
                    if job.interruptions >= 2:
                        return failed_from(job, interrupted.index, INTERRUPTED_TWICE, now)
            if job.ended or job.cancel_requested:
                return cancelled_from(job, 0, now)
            return settled(waiting(job, "service_restarted", RESTARTED_TEXT, None, now), now)

        self._book.change(job.id, resumed)


def _recover_publications(root: Path) -> list[tuple[JobProblem, Callable[[], bool]]]:
    """Finish or undo what a crash left in one library or outputs folder. Name, in plain words, each publication left
    as it is (shown while its record is there), or the folder when recovery cannot use it at all (shown while its
    journal holds any record). Never raises: reading the library goes on."""
    try:
        _recovered, left = publication.recover_each(root)
    except (OSError, VoicesError) as error:
        cause = error.strerror if isinstance(error, OSError) and error.strerror else str(error)
        text = (
            f"When this Studio started, Voices could not finish the saves a stop interrupted in {root} ({cause}). "
            "The next save there tries again."
        )
        return [(JobProblem(root, text), partial(_holds_records, root / JOURNAL_DIRECTORY))]
    return [(JobProblem(item.record, item.text), partial(os.path.lexists, item.record)) for item in left]


def _holds_records(journal: Path) -> bool:
    """Whether a journal folder still holds any publication's record; one that cannot be read may."""
    try:
        return any(name.endswith(ENTRY_SUFFIX) and not name.startswith(".") for name in os.listdir(journal))
    except FileNotFoundError:
        return False
    except OSError:
        return True
