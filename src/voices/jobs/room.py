"""The room kept for takes and sent audio, and the bound on jobs waiting or running.

Kept takes are bounded in count and bytes (``JobLimits``), together with the jobs of recognitions and alignments,
counting everything such a job holds on the disk: its captured files, its record, its takes, its results and the WAV
of a publication's intent; a file counts until it is gone, so a captured file a stage no longer reads counts until it
is removed. Each of its stages that has not ended also holds the most its failure can add to its record
(``FAILURE_RECORD_BYTES``) from its submit on, so a failure is always recorded within the bounds. A new job of these
kinds, a stage's take or result about to be recorded and an intent each first remove the oldest ended ones beyond the
bounds; past them a new job is refused, a take or a result ends its job ``failed`` before anything of it is kept, and
an intent is refused, in plain words. Every kind is refused past a bound on the jobs that have not ended.

A kept job's record also stays within what its key's receipt can hold (``MAX_RECEIPT_BYTES``, its stages' failures
to come counted the same way): a new job, a take, a result or an intent that would pass it is refused the same way
(:class:`~voices.jobs.takes.RecordTooLargeError`), so no job is removed with a receipt no start could read back.

What is reserved and not yet shown counts against both bounds, read before the jobs shown in the same snapshot: a job
admitted while it is written, one whose write raised (it may be on the disk) until its client key settles it, and a
stage's outcome from its room being made until its record commits, so a submission and a finishing stage never both
take the same room. A job hidden for removal and not yet gone still counts. Making room, purging and publishing takes
(``voices.jobs.takes``) run under one lock, so a take is never removed while it is being published. A job is removed
as ``voices.jobs.retire`` says: one removed to make room before its time (``KEEP_ENDED`` after it ended) leaves its
key's receipt. No receipt is dropped before its own time, so while ``JobLimits.receipts`` are kept, only jobs whose
time is up make room, and past the bounds new work is refused instead.
"""

import os
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from voices.domain.errors import JobNotFoundError, JobQueueFullError, JobRecordError
from voices.jobs.book import JobBook
from voices.jobs.model import FAILURE_RECORD_BYTES, Job
from voices.jobs.receipts import MAX_RECEIPT_BYTES, receipt_bytes, receipt_name
from voices.jobs.retire import resume, retire
from voices.jobs.store import encode
from voices.jobs.takes import (
    FULL_AT_SUBMIT,
    KEEPING_KINDS,
    RECEIPTS_HELD,
    TOO_LARGE_TO_KEEP,
    JobLimits,
    RecordTooLargeError,
)
from voices.store import durable

KEEP_ENDED = timedelta(hours=24)  # How long an ended job, and its key's receipt, is kept after it ended.
RECORD_SLACK = 64  # What a record's revision and times may add between its room being reserved and its commit.


@dataclass(frozen=True, slots=True)
class _Arriving:
    """A job admitted and not yet shown: the bytes it brings, for a kept kind (else None), and whether it waits."""

    size: int | None
    open: bool


class TakeRoom:
    """The bounds on one job book's kept jobs; ``roots`` are the library and outputs folders whose journals may keep
    receipts of its publications, and ``keep`` how long an ended job is kept. ``lock`` is held to make room, to
    purge and to publish a take."""

    def __init__(self, book: JobBook, limits: JobLimits, roots: Sequence[Path], keep: timedelta = KEEP_ENDED) -> None:
        self._book = book
        self._limits = limits
        self._roots = tuple(dict.fromkeys(roots))
        self._keep = keep
        self.lock = threading.Lock()
        self._budget = threading.Lock()  # Guards what is reserved; taken inside ``lock``, the book's lock inside it.
        self._admitted: dict[str, _Arriving] = {}  # Jobs admitted and still being written.
        self._unsure: dict[str, _Arriving] = {}  # Jobs whose write raised, until their client key settles them.
        self._growing: dict[str, tuple[int, int, int]] = {}  # Kept jobs -> (disk bytes, disk growth, receipt growth).

    @contextmanager
    def admitting(self, job: Job, blobs: Mapping[str, bytes]) -> Iterator[None]:
        """Make room for a new job and its captured files, or refuse it; it counts while the caller writes it, and
        after a write that raised until its client key settles it."""
        keeping, record = job.kind in KEEPING_KINDS, len(encode(job))
        if keeping:
            _require_receipt(record, job)  # Its record with its inputs: more than its receipt will keep.
        incoming = sum(len(blob) for blob in blobs.values()) + record + _failures(job)
        with self.lock:
            reserved, _growing = self._reserved()
            shown = self._book.jobs()
            seen = {known.id for known in shown}
            unreadable = self._book.unreadable_jobs() - seen - reserved.keys()
            waiting = sum(arriving.open for job_id, arriving in reserved.items() if job_id not in seen) + len(
                unreadable
            )
            if sum(not known.ended for known in shown) + waiting >= self._limits.open_jobs:
                raise JobQueueFullError(
                    f"{self._limits.open_jobs} jobs are already waiting or running. "
                    "Wait for some to finish or cancel one."
                )
            if keeping:
                self._fit(incoming, new=True, spare=None, refusal=FULL_AT_SUBMIT)
            with self._budget:
                self._admitted[job.id] = _Arriving(incoming if keeping else None, not job.ended)
        try:
            yield
        finally:
            with self._budget:
                arriving = self._admitted.pop(job.id)
                if job.id in self._book.unsure_ids():  # It may be on the disk: it counts until its key settles it.
                    self._unsure[job.id] = arriving

    @contextmanager
    def growing(self, job_id: str, project: Callable[[Job], Job], audio: int, refusal: str) -> Iterator[None]:
        """Reserve disk and receipt room for ``job_id``'s next state ``project(current)`` under ``lock``, holding the
        reservation until the caller commits; every concurrent export or admission sees the reserved bytes."""
        reserved = False
        with self.lock:
            before = self._book.get(job_id)
            reserved = before.kind in KEEPING_KINDS
            if reserved:
                after = project(before)
                _require_receipt(receipt_bytes(after), after)
                receipt_growth = max(0, receipt_bytes(after) - receipt_bytes(before)) + RECORD_SLACK
                grows = audio + max(0, len(encode(after)) - len(encode(before))) + RECORD_SLACK
                with self._book.recording():
                    kept = self._book.store.size(before.id)
                self._fit(grows, new=False, spare=before.id, refusal=refusal)
                with self._budget:
                    self._growing[before.id] = (kept, grows, receipt_growth)
        try:
            yield
        finally:
            if reserved:
                with self._budget:
                    self._growing.pop(job_id, None)

    def grow(self, before: Job, noted: Job, audio: int, refusal: str) -> None:
        """Make room for a kept job to record an intent (``noted``), then the result in its place, and ``audio`` bytes
        of the intent's own WAV, counting any in-flight stage receipt growth; call it holding ``lock``."""
        if before.kind in KEEPING_KINDS:
            growth = max(0, len(encode(noted)) - len(encode(before)))  # Again once the result replaces the intent.
            with self._budget:
                pending_receipt = self._growing.get(before.id, (0, 0, 0))[2]
            _require_receipt(receipt_bytes(noted) + growth + pending_receipt, noted)
            self._fit(2 * growth + audio, new=False, spare=before.id, refusal=refusal)

    def purge(self) -> None:
        """Remove jobs that ended longer ago than they are kept, and the receipts kept as long, never while a take
        is being published; finish the removals a stop or a refusal left hidden."""
        with self.lock:
            for job in self._book.expired(self._keep):
                retire(self._book, self._roots, job.id, receipt=False)
            resume(self._book, self._roots)
            self._receipts_kept(self._book.clock())

    def _fit(self, incoming: int, *, new: bool, spare: str | None, refusal: str | None) -> None:
        """Remove the oldest ended kept jobs (never ``spare`` nor one growing) until ``incoming`` more bytes, and a
        new job when ``new``, fit the bounds; refuse with ``refusal``, if given, when they cannot. Call it holding
        ``lock``. What is reserved is read before the jobs shown: a job stops counting as reserved only once shown,
        or once its key settled that it was never made."""
        lingering = resume(self._book, self._roots)  # Hidden for removal and not gone yet: still on the disk.
        reserved, growing = self._reserved()
        takes = [job for job in self._book.jobs() if job.kind in KEEPING_KINDS]
        with self._book.recording():
            sizes = {job.id: self._book.store.size(job.id) for job in takes}
        for job in takes:
            before, grows, _receipt = growing.get(job.id, (0, 0, 0))
            sizes[job.id] = max(sizes[job.id], before + grows) + _failures(job)
        arriving = [found.size for job_id, found in reserved.items() if found.size is not None and job_id not in sizes]
        unreadable_sizes = self._unreadable_sizes(sizes.keys() | reserved.keys() | lingering.keys())
        count = len(takes) + len(arriving) + len(lingering) + len(unreadable_sizes) + new
        total = (
            sum(sizes.values()) + sum(arriving) + sum(lingering.values()) + sum(unreadable_sizes.values()) + incoming
        )
        now, receipts_full = self._book.clock(), False
        for job in takes:  # Oldest first.
            if count <= self._limits.takes and total <= self._limits.take_bytes:
                break
            if not job.ended or job.id == spare or job.id in growing:
                continue
            due = job.since + self._keep <= now  # Its time is up: it goes as a purge would, leaving no receipt.
            if not due and self._receipts_kept(now) >= self._limits.receipts:
                receipts_full = True  # Each receipt kept may still be asked for: none is dropped for this one.
                continue
            if retire(self._book, self._roots, job.id, receipt=not due):
                count, total = count - 1, total - sizes[job.id]
        if refusal is not None and (count > self._limits.takes or total > self._limits.take_bytes):
            raise JobQueueFullError(f"{refusal} {RECEIPTS_HELD}" if receipts_full else refusal)

    def _unreadable_sizes(self, counted: set[str] | frozenset[str]) -> dict[str, int]:
        """Charge unreadable jobs their bytes plus receipt headroom, without following a damaged entry's links."""
        names = self._book.unreadable_jobs() - counted
        if not names:
            return {}
        store = self._book.store
        found: dict[str, int] = {}
        with self._book.recording():
            root = durable.open_directory(store.root)
            try:
                for name in sorted(names):
                    entry = durable.entry(root, name)
                    if entry is None:
                        continue
                    try:
                        size = store.size(name) if durable.is_directory(entry) else entry.st_size
                    except JobNotFoundError:
                        continue
                    found[name] = size + MAX_RECEIPT_BYTES
            finally:
                os.close(root)
        return found

    def _reserved(self) -> tuple[dict[str, _Arriving], dict[str, tuple[int, int, int]]]:
        """The jobs admitted and not yet shown, the ones whose write raised among them while their key has not
        settled them, and the kept jobs growing."""
        with self._budget:
            unsure = self._book.unsure_ids()
            for job_id in self._unsure.keys() - unsure:
                del self._unsure[job_id]  # Settled: shown at once when it was made, else never on the disk.
            return {**self._unsure, **self._admitted}, dict(self._growing)

    def _receipts_kept(self, now: datetime) -> int:
        """Drop every expired receipt durably; count all remaining receipt files on disk, including unreadable ones,
        reclaiming an unindexed file only after reading it establishes expiry."""
        for receipt in self._book.kept_receipts():
            if receipt.since + self._keep <= now:
                self._book.drop_receipt(receipt)
        indexed = {receipt_name(receipt.id) for receipt in self._book.kept_receipts()}
        with self._book.recording():
            on_disk = self._book.receipts.names()
        for name in sorted(on_disk - indexed):
            try:
                found = self._book.receipts.read_one(name)
            except JobRecordError:
                continue
            if (
                found.since + self._keep <= now
                and not self._book.has_job(found.id)
                and not self._book.has_open(found.client_key)
            ):
                with self._book.recording():
                    self._book.receipts.remove(found.id)
                self._book.aside.clear_unreadable(name)
                on_disk.discard(name)
        return len(indexed | on_disk)


def fits_receipt(job: Job) -> bool:
    """Whether ``job``'s receipt plus remaining per-stage failure headroom stays within ``MAX_RECEIPT_BYTES``."""
    return receipt_bytes(job) + _failures(job) <= MAX_RECEIPT_BYTES


def _failures(job: Job) -> int:
    """The most the failures of a job's stages that have not ended can add to its record."""
    return FAILURE_RECORD_BYTES * sum(not stage.ended for stage in job.stages)


def _require_receipt(size: int, job: Job) -> None:
    """Refuse a kept job's record of ``size`` bytes when, with what its commit's times may add and its stages'
    failures to come, it would pass what its key's receipt can hold."""
    if size + RECORD_SLACK + _failures(job) > MAX_RECEIPT_BYTES:
        raise RecordTooLargeError(TOO_LARGE_TO_KEEP)
