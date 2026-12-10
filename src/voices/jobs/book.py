"""The runner's book of jobs: every job it keeps, in memory and in its store, changed under one lock.

A change is saved to the job's record before the book shows it, so what any caller reads has already been recorded,
and every change bumps the job's ``revision`` and wakes whoever waits on it. A write the disk refuses is reported as
:class:`JobStoreUnwritableError` and changes nothing. Two exceptions. A change the caller asks the book to hold (a
cancel): while the store cannot record it, it is shown at once all the same, kept in memory only (``held``), and
recorded by :meth:`JobBook.record_held` once the store can. A restart before then forgets it. And a state that need
not outlive the process (why a job waits for its worker) is only shown (:meth:`JobBook.show`); the job's next
recorded change records it with that change.

A revision never comes back with other content, across restarts too, so a follower that reconnects after one always
gets the job's current view. A shown or held state raises the revision in memory only, so a job is shown at most
``GAP - 1`` revisions past its last record (past that a show is skipped and a hold refused until it records again),
and loading raises every revision by ``GAP``: above any a previous process could have shown.

The book also keeps what it found and could not act on at load: job folders whose record cannot be read, and jobs
that repeat another's client key. Each is reported (:meth:`JobBook.problems`) for as long as its folder is there.
"""

import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from voices.domain.errors import JobNotFoundError, JobStoreUnwritableError
from voices.jobs.model import Job
from voices.jobs.store import JobStore, key_mark, unwritable

Clock = Callable[[], datetime]
GAP: Final = 1 << 20  # Revisions a job may be shown past its last record; loading skips them all.


def utc_clock() -> datetime:
    """The wall clock that stamps when jobs and stages change state."""
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class JobProblem:
    """A kept job folder Voices does not act on as it is: where it is, and what a person can do, in plain words."""

    folder: Path
    text: str


class JobBook:
    """One store's jobs under one re-entrant lock; ``changed`` is notified after every change it shows."""

    def __init__(self, store: JobStore, clock: Clock) -> None:
        self.store = store
        self.clock = clock
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self._jobs: dict[str, Job] = {}
        self._keys: dict[str, str] = {}
        self._damaged: dict[str, str] = {}
        self._repeats: dict[str, str] = {}
        self._held: set[str] = set()
        self._recorded: dict[str, int] = {}  # Each job's revision in its record.
        self._sequence = 0

    def load(self) -> None:
        """Read every job from the store, noting each record that cannot be read and each repeated client key."""
        loaded = self.store.load()
        with self.lock:
            self._damaged = dict(loaded.damaged)
            for job in sorted(loaded.jobs, key=lambda job: job.sequence):
                if job.client_key in self._keys:
                    self._repeats[job.id] = self._keys[job.client_key]
                self._recorded[job.id] = job.revision
                self._jobs[job.id] = job.model_copy(update={"revision": job.revision + GAP})
                self._keys.setdefault(job.client_key, job.id)
                self._sequence = max(self._sequence, job.sequence)

    def problems(self) -> list[JobProblem]:
        """Each kept folder Voices does not act on as it is, while that folder is there, in plain words naming it."""
        with self.lock:
            found = [
                JobProblem(
                    folder,
                    f"Voices cannot read the job kept in {folder} ({cause}), so it did not resume that job. "
                    "Look at that folder, then remove it. Other work carries on.",
                )
                for folder, cause in self._unreadable().items()
            ]
            for job_id, first in self._repeats.items():
                if job_id in self._jobs and first in self._jobs:
                    folder, other = self.store.root / job_id, self.store.root / first
                    text = f"The job kept in {folder} repeats the request of the job in {other}. Both are kept."
                    found.append(JobProblem(folder, text))
            return found

    def get(self, job_id: str) -> Job:
        with self.lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFoundError(f"No job '{job_id}' is kept here; ended jobs are removed after a while.")
        return job

    def keyed(self, client_key: str) -> Job | None:
        """Return the job a client key submitted, if it is still kept."""
        with self.lock:
            return self._jobs.get(self._keys.get(client_key, ""))

    def damaged(self, client_key: str) -> str | None:
        """Name the folder of a job this key may have made whose record could not be read, while it is still there."""
        mark = key_mark(client_key)
        with self.lock:
            return next((str(folder) for folder in self._unreadable() if folder.name.startswith(mark)), None)

    def jobs(self) -> list[Job]:
        """Every kept job, in submit order."""
        with self.lock:
            return sorted(self._jobs.values(), key=lambda job: job.sequence)

    def head(self) -> Job | None:
        """The earliest submitted job that has not ended: the one the queue runs."""
        with self.lock:
            open_jobs = (job for job in self._jobs.values() if not job.ended)
            return min(open_jobs, key=lambda job: job.sequence, default=None)

    def next_sequence(self) -> int:
        with self.lock:
            return self._sequence + 1

    def add(self, job: Job, blobs: Mapping[str, bytes]) -> Job:
        """Write a new job with its captured files, then show it."""
        with self.recording():
            self.store.create(job, blobs)
        with self.lock:
            self._jobs[job.id] = job
            self._recorded[job.id] = job.revision
            self._keys[job.client_key] = job.id
            self._sequence = max(self._sequence, job.sequence)
            self.changed.notify_all()
        return job

    def commit(self, job: Job, *, hold: bool = False) -> Job:
        """Record a job's new state, then show it and wake its waiters.

        With ``hold``, a state the store cannot record is shown all the same and held until :meth:`record_held`,
        unless the job is already shown ``GAP - 1`` revisions past its record.
        """
        with self.lock:
            job = job.model_copy(update={"revision": self._jobs[job.id].revision + 1})
            try:
                with self.recording():
                    self.store.save(job)
            except JobStoreUnwritableError:
                if not hold or not self._may_show(job):
                    raise
                self._held.add(job.id)
            else:
                self._held.discard(job.id)
                self._recorded[job.id] = job.revision
            self._jobs[job.id] = job
            self.changed.notify_all()
            return job

    def show(self, job: Job) -> Job:
        """Show a job's new state and wake its waiters without recording it: for a state a restart replaces anyway,
        so it never waits on, or fails for, the disk. Skipped, returning the job as it is, once the job is shown
        ``GAP - 1`` revisions past its record."""
        with self.lock:
            job = job.model_copy(update={"revision": self._jobs[job.id].revision + 1})
            if not self._may_show(job):
                return self._jobs[job.id]
            self._jobs[job.id] = job
            self.changed.notify_all()
            return job

    def held(self) -> frozenset[str]:
        """The jobs whose current state is shown but not yet recorded, because the store could not record it."""
        with self.lock:
            return frozenset(self._held)

    def record_held(self) -> list[Job]:
        """Record every held state, in submit order, and return those jobs; raise :class:`JobStoreUnwritableError`
        while the store cannot."""
        with self.lock:
            return [self.commit(job) for job in self.jobs() if job.id in self._held]

    def change(self, job_id: str, change: Callable[[Job, datetime], Job]) -> Job:
        """Apply one change to a job's current state at the clock's present time, and record it."""
        with self.lock:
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
        with self.lock:
            job = self.get(job_id)
            with self.recording():
                self.store.remove(job.id)
            del self._jobs[job.id]
            del self._recorded[job.id]
            self._held.discard(job.id)
            if self._keys.get(job.client_key) == job.id:
                del self._keys[job.client_key]

    @contextmanager
    def recording(self) -> Iterator[None]:
        """Report a write the disk refuses (a full disk, a folder made unwritable) as the store being unwritable."""
        try:
            yield
        except OSError as exc:
            raise unwritable(self.store.root, exc) from exc

    def _may_show(self, job: Job) -> bool:
        """Whether ``job`` may be shown unrecorded: below the revision a process loading its record starts at."""
        return job.revision < self._recorded[job.id] + GAP

    def _unreadable(self) -> dict[Path, str]:
        """Each unreadable job folder still there, with why it cannot be read; a folder removed since is forgotten."""
        for job_id in [job_id for job_id in self._damaged if not self.store.exists(job_id)]:
            del self._damaged[job_id]  # Removed, as its problem asked: its client key is free again.
        return {self.store.root / job_id: cause for job_id, cause in self._damaged.items()}
