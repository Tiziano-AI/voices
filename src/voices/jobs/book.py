"""The runner's book of jobs: every job it keeps, in memory and in its store, changed under one lock.

A change is saved to the job's record before the book shows it, so what any caller reads has already been recorded,
and every change bumps the job's ``revision`` and wakes whoever waits on it.
"""

import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta

from voices.domain.errors import JobNotFoundError
from voices.jobs.model import Job
from voices.jobs.store import JobStore, key_mark

Clock = Callable[[], datetime]


def utc_clock() -> datetime:
    """The wall clock that stamps when jobs and stages change state."""
    return datetime.now(UTC)


class JobBook:
    """One store's jobs under one re-entrant lock; ``changed`` is notified after every recorded change."""

    def __init__(self, store: JobStore, clock: Clock) -> None:
        self.store = store
        self.clock = clock
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self._jobs: dict[str, Job] = {}
        self._keys: dict[str, str] = {}
        self._damaged: dict[str, str] = {}
        self._sequence = 0

    def load(self) -> tuple[str, ...]:
        """Read every job from the store; return a sentence for each record that cannot be read or is a duplicate."""
        loaded = self.store.load()
        problems = list(loaded.damaged.values())
        with self.lock:
            self._damaged = dict(loaded.damaged)
            for job in sorted(loaded.jobs, key=lambda job: job.sequence):
                if job.client_key in self._keys:
                    problems.append(f"Job {job.id} repeats the client key of job {self._keys[job.client_key]}.")
                self._jobs[job.id] = job
                self._keys.setdefault(job.client_key, job.id)
                self._sequence = max(self._sequence, job.sequence)
        return tuple(problems)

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
            for job_id in [job_id for job_id in self._damaged if job_id.startswith(mark)]:
                if self.store.exists(job_id):
                    return str(self.store.root / job_id)
                del self._damaged[job_id]  # Removed since, as its problem asked: the key is free again.
        return None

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
        self.store.create(job, blobs)
        with self.lock:
            self._jobs[job.id] = job
            self._keys[job.client_key] = job.id
            self._sequence = max(self._sequence, job.sequence)
            self.changed.notify_all()
        return job

    def commit(self, job: Job) -> Job:
        """Record a job's new state, then show it and wake its waiters."""
        with self.lock:
            job = job.model_copy(update={"revision": self._jobs[job.id].revision + 1})
            self.store.save(job)
            self._jobs[job.id] = job
            self.changed.notify_all()
            return job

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

    def purge(self, keep: timedelta) -> None:
        """Remove jobs that ended longer ago than they are kept."""
        with self.lock:
            now = self.clock()
            for job in [job for job in self._jobs.values() if job.ended and job.since + keep <= now]:
                self.remove(job.id)

    def remove(self, job_id: str) -> None:
        """Remove one job and its files; the client key that made it may then submit anew."""
        with self.lock:
            job = self.get(job_id)
            self.store.remove(job.id)
            del self._jobs[job.id]
            if self._keys.get(job.client_key) == job.id:
                del self._keys[job.client_key]
