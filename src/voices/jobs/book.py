"""The runner's book of jobs: every job it keeps, in memory and in its store.

A change is saved to the job's record before the book shows it, so what any caller reads has already been recorded,
and every change bumps the job's ``revision`` and wakes whoever waits on it. A write the disk refuses is reported as
:class:`JobStoreUnwritableError` and changes nothing. Two exceptions. A change the caller asks the book to hold (a
cancel): while the store cannot record it, it is shown at once all the same, kept in memory only (``held``), and
recorded by :meth:`JobBook.record_held` once the store can. A restart before then forgets it. And a state that need
not outlive the process (why a job waits for its worker) is only shown (:meth:`JobBook.show`); the job's next
recorded change records it with that change.

Two kinds of lock keep reading apart from writing. ``lock`` guards what the book shows and is never held while the
disk is written or flushed, so reading or following jobs answers at once with the last recorded view while a record
is flushing. Each job has its own writer (:meth:`JobBook.writing`), held through a change and its save: a job's
records reach the disk in the order of its revisions, a decision made under the writer sees every change recorded
before it, and a change to one job never waits for another's flush. Take a writer before ``lock``, never inside it.
Submissions of one client key take turns (:meth:`JobBook.submitting`); other keys do not wait for them.

A revision never comes back with other content, across restarts too, so a follower that reconnects after one always
gets the job's current view. A shown or held state raises the revision in memory only, so a job is shown at most
``GAP - 1`` revisions past its last record (past that a show is skipped and a hold refused until it records again),
and loading raises every revision by ``GAP``: above any a previous process could have shown.

A new job whose store write raised may still have appeared on disk. Its client key's next submission settles it
before any other id is made (:meth:`JobBook.keyed`): the job that appeared is that submission's, once made durable.

The book also keeps what it found and could not act on at load: job folders whose record cannot be read, and second
copies of a client key's job, of which it runs only one (the furthest along, else the first submitted). Each is
reported (:meth:`JobBook.problems`) for as long as its folder is there.
"""

import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from voices.domain.errors import JobNotFoundError, JobRecordError, JobStoreUnwritableError
from voices.jobs.model import Job
from voices.jobs.store import JobStore, key_mark, unwritable

Clock = Callable[[], datetime]
GAP: Final = 1 << 20  # Revisions a job may be shown past its last record; loading skips them all.


def utc_clock() -> datetime:
    """The wall clock that stamps when jobs and stages change state."""
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class JobProblem:
    """Something kept that Voices does not act on as it is (a job folder, an interrupted save's record): where it is,
    and what a person can do, in plain words."""

    folder: Path
    text: str


@dataclass(slots=True)
class _Turns:
    """One client key's submissions taking turns, and how many wait for or hold the turn."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0


class JobBook:
    """One store's jobs; ``changed`` is notified after every change it shows."""

    def __init__(self, store: JobStore, clock: Clock) -> None:
        self.store = store
        self.clock = clock
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self._jobs: dict[str, Job] = {}
        self._keys: dict[str, str] = {}
        self._writers: dict[str, threading.RLock] = {}
        self._turns: dict[str, _Turns] = {}
        self._unsure: dict[str, str] = {}  # Client key -> a new job whose write raised: it may have appeared.
        self._damaged: dict[str, str] = {}
        self._repeats: dict[str, str] = {}  # A second copy's job id -> the id of the job run for its key.
        self._held: set[str] = set()
        self._recorded: dict[str, int] = {}  # Each job's revision in its record.
        self._sequence = 0

    def load(self) -> None:
        """Read every job from the store, noting each record that cannot be read and each second copy of a job."""
        loaded = self.store.load()
        copies: dict[str, list[Job]] = {}
        for job in loaded.jobs:
            copies.setdefault(job.client_key, []).append(job)
        with self.lock:
            self._damaged = dict(loaded.damaged)
            for records in copies.values():
                kept, *repeats = sorted(records, key=_precedence)
                self._show_new(kept.model_copy(update={"revision": kept.revision + GAP}), kept.revision)
                for repeat in repeats:
                    self._repeats[repeat.id] = kept.id
                    self._sequence = max(self._sequence, repeat.sequence)

    def problems(self) -> list[JobProblem]:
        """Each kept folder Voices does not act on as it is, while that folder is there, in plain words naming it."""
        damaged, repeats = self._set_aside()
        root = self.store.root
        found = [
            JobProblem(
                root / job_id,
                f"Voices cannot read the job kept in {root / job_id} ({cause}), so it did not resume that job. "
                "Look at that folder, then remove it. Other work carries on.",
            )
            for job_id, cause in damaged.items()
        ]
        for job_id, kept in repeats.items():
            text = (
                f"The job kept in {root / job_id} is a second copy of the job in {root / kept}, so Voices did not "
                "run it. Remove that folder. Other work carries on."
            )
            found.append(JobProblem(root / job_id, text))
        return found

    def get(self, job_id: str) -> Job:
        with self.lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFoundError(f"No job '{job_id}' is kept here; ended jobs are removed after a while.")
        return job

    @contextmanager
    def submitting(self, client_key: str) -> Iterator[None]:
        """Take one client key's turn to submit; submissions of other keys go on meanwhile."""
        with self.lock:
            turns = self._turns.setdefault(client_key, _Turns())
            turns.users += 1
        try:
            with turns.lock:
                yield
        finally:
            with self.lock:
                turns.users -= 1
                if turns.users == 0:
                    del self._turns[client_key]

    def keyed(self, client_key: str) -> Job | None:
        """Return the job a client key submitted, if it is still kept. Holding that key's turn, settle first a
        submission of it whose write raised: the job it made is returned once durable, or None if none appeared."""
        with self.lock:
            job = self._jobs.get(self._keys.get(client_key, ""))
            unsure = None if job is not None else self._unsure.get(client_key)
        if unsure is None:
            return job
        try:
            with self.recording():
                found = self.store.settle_new(unsure)
        except JobRecordError as exc:
            found, cause = None, str(exc)
            with self.lock:
                self._damaged[unsure] = cause  # Its key then submits nothing until the folder is gone.
        with self.lock:
            del self._unsure[client_key]
            if found is not None:
                self._show_new(found, found.revision)
        return found

    def damaged(self, client_key: str) -> str | None:
        """Name the folder of a job this key may have made whose record could not be read, while it is still there."""
        mark = key_mark(client_key)
        damaged, _repeats = self._set_aside()
        return next((str(self.store.root / job_id) for job_id in damaged if job_id.startswith(mark)), None)

    def jobs(self) -> list[Job]:
        """Every kept job, in submit order."""
        with self.lock:
            return sorted(self._jobs.values(), key=lambda job: job.sequence)

    def head(self, prefer: str | None = None) -> Job | None:
        """The job the queue runs: ``prefer`` (the one it was running) until it ends, else the earliest submitted
        job that has not ended."""
        with self.lock:
            current = self._jobs.get(prefer or "")
            if current is not None and not current.ended:
                return current
            open_jobs = (job for job in self._jobs.values() if not job.ended)
            return min(open_jobs, key=lambda job: job.sequence, default=None)

    def next_sequence(self) -> int:
        """Reserve the next place in the queue for a new job."""
        with self.lock:
            self._sequence += 1
            return self._sequence

    def add(self, job: Job, blobs: Mapping[str, bytes]) -> Job:
        """Write a new job with its captured files, then show it. A write that raised may still have made its
        folder appear: the next submission of its client key settles that before it makes another."""
        try:
            with self.recording():
                self.store.create(job, blobs)
        except BaseException:
            with self.lock:
                self._unsure[job.client_key] = job.id
            raise
        with self.lock:
            self._show_new(job, job.revision)
        return job

    @contextmanager
    def writing(self, job_id: str) -> Iterator[None]:
        """Hold one job's writer: its changes and their saves take turns, and others' do not wait for them."""
        with self.lock:
            if job_id not in self._jobs:
                raise JobNotFoundError(f"No job '{job_id}' is kept here; ended jobs are removed after a while.")
            writer = self._writers.setdefault(job_id, threading.RLock())
        with writer:
            yield

    def commit(self, job: Job, *, hold: bool = False) -> Job:
        """Record a job's new state, then show it and wake its waiters.

        With ``hold``, a state the store cannot record is shown all the same and held until :meth:`record_held`,
        unless the job is already shown ``GAP - 1`` revisions past its record.
        """
        with self.writing(job.id):
            with self.lock:
                job = job.model_copy(update={"revision": self._jobs[job.id].revision + 1})
            try:
                with self.recording():
                    self.store.save(job)
            except JobStoreUnwritableError:
                with self.lock:
                    if not hold or not self._may_show(job):
                        raise
                    self._held.add(job.id)
                    return self._install(job)
            with self.lock:
                self._held.discard(job.id)
                self._recorded[job.id] = job.revision
                return self._install(job)

    def show(self, job: Job) -> Job:
        """Show a job's new state and wake its waiters without recording it: for a state a restart replaces anyway,
        so it never waits on, or fails for, the disk. Skipped, returning the job as it is, once the job is shown
        ``GAP - 1`` revisions past its record."""
        with self.writing(job.id), self.lock:
            job = job.model_copy(update={"revision": self._jobs[job.id].revision + 1})
            return self._install(job) if self._may_show(job) else self._jobs[job.id]

    def held(self) -> frozenset[str]:
        """The jobs whose current state is shown but not yet recorded, because the store could not record it."""
        with self.lock:
            return frozenset(self._held)

    def record_held(self) -> list[Job]:
        """Record every held state, in submit order, and return those jobs; raise :class:`JobStoreUnwritableError`
        while the store cannot."""
        with self.lock:
            held = [job.id for job in self.jobs() if job.id in self._held]
        recorded: list[Job] = []
        for job_id in held:
            with suppress(JobNotFoundError), self.writing(job_id):
                with self.lock:
                    job = self._jobs[job_id] if job_id in self._held else None
                if job is not None:
                    recorded.append(self.commit(job))
        return recorded

    def change(self, job_id: str, change: Callable[[Job, datetime], Job]) -> Job:
        """Apply one change to a job's current state at the clock's present time, and record it."""
        with self.writing(job_id):
            return self.commit(change(self.get(job_id), self.clock()))

    def wait(self, job_id: str, timeout: float, revision: int | None) -> Job:
        """Return once the job ends, or once its record changes from ``revision`` when given, or at the timeout."""
        deadline = time.monotonic() + max(timeout, 0.0)
        with self.lock:
            while True:
                job = self.get(job_id)
                remaining = deadline - time.monotonic()
                if job.ended or (revision is not None and job.revision != revision) or remaining <= 0:
                    return job
                self.changed.wait(remaining)

    def expired(self, keep: timedelta) -> list[Job]:
        """The jobs that ended longer ago than they are kept, oldest first."""
        now = self.clock()
        return [job for job in self.jobs() if job.ended and job.since + keep <= now]

    def remove(self, job_id: str) -> None:
        """Remove one job and its files; the client key that made it may then submit anew."""
        with self.writing(job_id):
            with self.recording():
                self.store.remove(job_id)
            with self.lock:
                job = self._jobs.pop(job_id)
                del self._recorded[job_id]
                self._held.discard(job_id)
                self._writers.pop(job_id, None)
                if self._keys.get(job.client_key) == job_id:
                    del self._keys[job.client_key]

    @contextmanager
    def recording(self) -> Iterator[None]:
        """Report a write the disk refuses (a full disk, a folder made unwritable) as the store being unwritable."""
        try:
            yield
        except OSError as exc:
            raise unwritable(self.store.root, exc) from exc

    def _show_new(self, job: Job, recorded: int) -> None:
        """Show a job read or written whole; call it holding ``lock``."""
        self._recorded[job.id] = recorded
        self._keys[job.client_key] = job.id
        self._sequence = max(self._sequence, job.sequence)
        self._install(job)

    def _install(self, job: Job) -> Job:
        self._jobs[job.id] = job
        self.changed.notify_all()
        return job

    def _may_show(self, job: Job) -> bool:
        """Whether ``job`` may be shown unrecorded: below the revision a process loading its record starts at."""
        return job.revision < self._recorded[job.id] + GAP

    def _set_aside(self) -> tuple[dict[str, str], dict[str, str]]:
        """The unreadable folders (with why) and second copies (with the job run instead) still there; a folder
        removed since is forgotten, and its client key is free again. The disk is read outside ``lock``."""
        with self.lock:
            damaged, repeats = dict(self._damaged), dict(self._repeats)
        gone = [job_id for job_id in _ids(damaged, repeats) if not self.store.exists(job_id)]
        with self.lock:
            for job_id in gone:
                self._damaged.pop(job_id, None)
                self._repeats.pop(job_id, None)
        return (
            {job_id: cause for job_id, cause in damaged.items() if job_id not in gone},
            {job_id: kept for job_id, kept in repeats.items() if job_id not in gone},
        )


def _ids(*maps: Mapping[str, str]) -> Iterable[str]:
    return {job_id for mapping in maps for job_id in mapping}


def _precedence(job: Job) -> tuple[bool, int, int, str]:
    """Which of a client key's records runs: the furthest along (ended, then most stages begun), else the first."""
    begun = sum(stage.state != "pending" for stage in job.stages)
    return (not job.ended, -begun, job.sequence, job.id)
