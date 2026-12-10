"""The room kept for takes and sent audio, and the bound on jobs waiting or running.

Kept takes are bounded in count and bytes (``JobLimits``), together with the jobs of recognitions and alignments,
counting everything such a job holds: its captured files, its record, its takes, its results and the WAV of a
publication's intent. A new job of these kinds, a stage's outcome about to be recorded (a take, a recognition's or
an alignment's result, a failure) and an intent each first remove the oldest ended ones beyond the bounds; past them
a new job is refused, a take or a result ends its job ``failed`` before anything of it is kept, and an intent is
refused, in plain words; a failure is always recorded. The captured files a job no longer reads count as gone once
it frees them. Every kind is refused past a bound on the jobs that have not ended.

What is reserved and not yet on the disk counts against both bounds, read before the jobs shown in the same
snapshot: a job admitted while it is written, and a stage's outcome from its room being made until its record
commits, so a submission and a finishing stage never both take the same room. A job hidden for removal and not yet
gone still counts. Making room, purging and publishing takes (``voices.jobs.takes``) run under one lock, so a take
is never removed while it is being published. A job is removed as ``voices.jobs.retire`` says: one removed to make
room before its time leaves its key's receipt.
"""

import threading
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from voices.domain.errors import JobQueueFullError
from voices.jobs.book import JobBook
from voices.jobs.model import Job
from voices.jobs.retire import resume, retire
from voices.jobs.store import encode
from voices.jobs.takes import FULL_AT_SUBMIT, KEEPING_KINDS, JobLimits


class TakeRoom:
    """The bounds on one job book's kept jobs; ``roots`` are the library and outputs folders whose journals may keep
    receipts of its publications. ``lock`` is held to make room, to purge and to publish a take."""

    def __init__(self, book: JobBook, limits: JobLimits, roots: Sequence[Path]) -> None:
        self._book = book
        self._limits = limits
        self._roots = tuple(dict.fromkeys(roots))
        self.lock = threading.Lock()
        self._budget = threading.Lock()  # Guards what is reserved; taken inside ``lock``, never around it.
        self._admitted: dict[str, int] = {}  # Jobs admitted and still being written -> bytes they bring.
        self._growing: dict[str, tuple[int, int]] = {}  # Kept jobs growing -> (their bytes then, bytes they add).

    @contextmanager
    def admitting(self, job: Job, blobs: Mapping[str, bytes]) -> Iterator[None]:
        """Make room for a new job and its captured files, or refuse it; while the caller writes it, it counts."""
        incoming = sum(len(blob) for blob in blobs.values()) + len(encode(job))
        with self.lock:
            with self._budget:
                admitted = set(self._admitted)
            shown = self._book.jobs()
            open_jobs = sum(not known.ended for known in shown) + len(admitted - {known.id for known in shown})
            if open_jobs >= self._limits.open_jobs:
                raise JobQueueFullError(
                    f"{self._limits.open_jobs} jobs are already waiting or running. "
                    "Wait for some to finish or cancel one."
                )
            if job.kind in KEEPING_KINDS:
                self._fit(incoming, new=True, keep=None, refusal=FULL_AT_SUBMIT)
            with self._budget:
                self._admitted[job.id] = incoming if job.kind in KEEPING_KINDS else 0
        try:
            yield
        finally:
            with self._budget:
                del self._admitted[job.id]

    @contextmanager
    def growing(self, job_id: str, grows: int, frees: Collection[str], refusal: str | None) -> Iterator[None]:
        """Reserve room for a kept job to grow by ``grows`` bytes, its files named in ``frees`` counted as gone,
        until the caller has recorded what it grew by; every other admission or growth counts it meanwhile. Past the
        room, ``refusal`` refuses it with :class:`JobQueueFullError`; without one, it only makes what room it can.
        Other kinds are not bounded."""
        with self.lock:
            reserved = self._book.get(job_id).kind in KEEPING_KINDS
            if reserved:
                with self._book.recording():
                    kept = self._book.store.sizes(job_id)
                net = grows - sum(kept.get(name, 0) for name in set(frees))
                self._fit(net, new=False, keep=job_id, refusal=refusal)
                with self._budget:
                    self._growing[job_id] = (sum(kept.values()), net)
        try:
            yield
        finally:
            if reserved:
                with self._budget:
                    del self._growing[job_id]

    def grow(self, job_id: str, grows: int, refusal: str) -> None:
        """Make room for a kept job to grow by ``grows`` bytes, or refuse; call it holding ``lock`` until the growth
        is recorded."""
        self._fit(grows, new=False, keep=job_id, refusal=refusal)

    def purge(self, keep: timedelta) -> None:
        """Remove jobs that ended longer ago than they are kept, and the receipts kept as long, never while a take
        is being published; finish the removals a stop or a refusal left hidden."""
        with self.lock:
            for job in self._book.expired(keep):
                retire(self._book, self._roots, job.id, receipt=False)
            resume(self._book, self._roots)
            now = self._book.clock()
            for receipt in self._book.kept_receipts():
                if receipt.since + keep <= now:
                    self._book.drop_receipt(receipt)

    def _fit(self, incoming: int, *, new: bool, keep: str | None, refusal: str | None) -> None:
        """Remove the oldest ended kept jobs (never ``keep`` nor one growing) until ``incoming`` more bytes, and a
        new job when ``new``, fit the bounds; refuse with ``refusal``, if given, when they cannot. Call it holding
        ``lock``. What is reserved is read before the jobs shown: a job leaves ``_admitted`` only once shown."""
        lingering = resume(self._book, self._roots)  # Hidden for removal and not gone yet: still on the disk.
        with self._budget:
            admitted, growing = dict(self._admitted), dict(self._growing)
        takes = [job for job in self._book.jobs() if job.kind in KEEPING_KINDS]
        with self._book.recording():
            sizes = {job.id: self._book.store.size(job.id) for job in takes}
        for job_id, (before, grows) in growing.items():
            if job_id in sizes:
                sizes[job_id] = max(sizes[job_id], before + grows)
        arriving = [size for job_id, size in admitted.items() if job_id not in sizes]
        count = len(takes) + len(arriving) + len(lingering) + new
        total = sum(sizes.values()) + sum(arriving) + sum(lingering.values()) + incoming
        for job in takes:  # Oldest first.
            if count <= self._limits.takes and total <= self._limits.take_bytes:
                break
            if job.ended and job.id != keep and job.id not in growing and self._evict(job.id):
                count, total = count - 1, total - sizes[job.id]
        if refusal is not None and (count > self._limits.takes or total > self._limits.take_bytes):
            raise JobQueueFullError(refusal)

    def _evict(self, job_id: str) -> bool:
        """Remove an ended kept job before its time, leaving its key's receipt within the bound on receipts."""
        receipts = self._book.kept_receipts()
        for receipt in receipts[: max(0, len(receipts) - self._limits.receipts + 1)]:
            self._book.drop_receipt(receipt)
        return retire(self._book, self._roots, job_id, receipt=True)
