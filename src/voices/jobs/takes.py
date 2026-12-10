"""What previews and reviews keep once they end, the one publication each take may later make, and their bounds.

A preview's takes and a review's recording stay in the job store after their job ends, so the Studio can play them
and publish one on a person's word: a preview take exported to the outputs, a reviewed recording saved as a voice.
Such a publication is named ``<job>.<stage>.<purpose>``. Before it runs, what it will publish (its intent: a record
such as the voice with its creation time, and the WAV that record describes) is recorded in the stage's ``result``
under its purpose; once published, the result replaces the intent there before the receipt is dropped. A repeat of
the same request therefore publishes exactly the same content again, which the publication answers from its
receipt, so a crash between publishing and recording never turns into a second voice or a refusal. A different
request is refused once the take is published; while an intent waits, it is refused only when the publication
proves to have happened, and otherwise replaces the intent. A save its publication refused (the voice it was to
replace changed after it committed) keeps that refusal in its receipt until the job goes: the same request gets it
again and changes nothing, and any other request for that take is refused in plain words.

Kept takes are bounded in count and bytes, together with the jobs of recognitions and alignments, counting
everything such a job holds: its captured files, its record, its takes and the WAV of a publication's intent. A new
job of these kinds, a take about to be kept and an intent about to be recorded each first remove the oldest ended
ones beyond the bounds; past them a new job is refused, a take ends its job ``failed`` before it is kept, and an
intent is refused, in plain words. The captured files a job no longer reads count as gone once it frees them. Every
kind is refused past a bound on the jobs that have not ended; jobs admitted but still being written count against
both bounds. Removing, purging, making room and publishing takes run under one lock, so a take is never removed
while it is being published.

A job is removed only after every publication receipt it may have left (``<job>.…`` in the library's and the
outputs' journals) is settled and dropped, so no receipt outlives its job, whether its result was recorded or a crash
came between publishing and recording. A job whose receipts cannot be settled yet is kept for a later purge.
"""

import threading
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from voices.domain.errors import (
    InputConflictError,
    InvalidInputError,
    JobNotFoundError,
    JobQueueFullError,
    JobRecordError,
    VoicesError,
)
from voices.jobs.book import JobBook
from voices.jobs.kind import Contract
from voices.jobs.model import Job, JsonObject, with_stage
from voices.jobs.store import encode, sha256, stage_output_name
from voices.store import publication

TAKE_KINDS = frozenset(("preview", "review"))
# Kinds whose jobs keep audio of their own after they end, within the bounds on takes: kept takes, and the decoded
# audio a recognition or an alignment was sent.
KEEPING_KINDS = TAKE_KINDS | {"transcribe", "align"}
FULL_AT_SUBMIT = (
    "Previews, reviews and recognitions that are still waiting or running fill the room kept for takes and sent "
    "audio. Wait for them to finish or cancel one."
)
FULL_AT_TAKE = (
    "Keeping this take would pass the room kept for takes and sent audio, so the job stopped before keeping it. "
    "Wait for other previews, reviews and recognitions to finish or cancel one, then submit it again."
)
FULL_AT_INTENT = (
    "Saving this take would pass the room kept for takes and sent audio. Wait for other previews, reviews and "
    "recognitions to finish or cancel one, then try again."
)
REFUSED_TAKE = (
    "Saving this take as voice '{voice_id}' was refused because that voice changed while it was being saved, so this "
    "take is not saved again. Record or import it again to save it."
)


@dataclass(frozen=True, slots=True)
class TakeIntent:
    """Exactly what one take publication publishes: a record and the WAV it describes."""

    record: JsonObject
    audio: bytes


@dataclass(frozen=True, slots=True)
class Purpose:
    """One way to publish a kept take.

    ``prepare`` turns the stage's output and WAV into the intent, refusing before anything is kept; ``publish``
    publishes an intent under the publication id and returns what it published, as the stage records it. ``root``
    is the library or outputs folder whose journal keeps the publication's receipt; ``spent`` answers a different
    request once the take was published.
    """

    name: str
    root: Path
    prepare: Callable[[JsonObject, bytes], TakeIntent]
    publish: Callable[[TakeIntent, str], JsonObject]
    spent: str


class _Pending(Contract):
    """An intent recorded before its publication: the request it answers, its record, and where its WAV is kept."""

    request_sha256: str
    intent: JsonObject
    audio: str
    audio_sha256: str


@dataclass(frozen=True, slots=True)
class JobLimits:
    """How many jobs may wait or run at once, and how many takes, of how many bytes, previews and reviews keep."""

    open_jobs: int = 64
    takes: int = 128
    take_bytes: int = 512 * 1024 * 1024


class TakeShelf:
    """The kept takes of one job book, and the lock under which they are removed, purged and published.

    ``roots`` are the library and outputs folders whose journals may keep receipts of this book's publications.
    """

    def __init__(self, book: JobBook, limits: JobLimits, roots: Sequence[Path]) -> None:
        self._book = book
        self._limits = limits
        self._roots = tuple(dict.fromkeys(roots))
        self._lock = threading.Lock()
        self._budget = threading.Lock()  # Guards ``_admitted`` alone; taken inside ``_lock``, never around it.
        self._admitted: dict[str, int] = {}  # Jobs admitted and still being written -> bytes they bring.

    @contextmanager
    def admitting(self, job: Job, blobs: Mapping[str, bytes]) -> Iterator[None]:
        """Make room for a new job and its captured files, or refuse it; while the caller writes it, it counts."""
        incoming = sum(len(blob) for blob in blobs.values()) + len(encode(job))
        with self._lock:
            open_jobs = sum(not known.ended for known in self._book.jobs()) + len(self._incoming())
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

    def room(self, job_id: str, grows: int, frees: Collection[str]) -> None:
        """Make room for a kept job to grow by ``grows`` bytes, its files named in ``frees`` counted as gone, or
        raise :class:`JobQueueFullError`. Other kinds are not bounded."""
        with self._lock:
            if self._book.get(job_id).kind in KEEPING_KINDS:
                self._grow(job_id, grows, frees, FULL_AT_TAKE)

    def purge(self, keep: timedelta) -> None:
        """Remove jobs that ended longer ago than they are kept, never while a take is being published."""
        with self._lock:
            for job in self._book.expired(keep):
                self._remove(job.id)

    def _incoming(self) -> dict[str, int]:
        """The jobs admitted that the book does not show yet, with the bytes each brings."""
        shown = {job.id for job in self._book.jobs()}
        with self._budget:
            return {job_id: size for job_id, size in self._admitted.items() if job_id not in shown}

    def _grow(self, job_id: str, grows: int, frees: Collection[str], refusal: str) -> None:
        """Make room for one kept job to grow; call it holding ``_lock``."""
        with self._book.recording():
            kept = self._book.store.sizes(job_id)
        self._fit(grows - sum(kept.get(name, 0) for name in set(frees)), new=False, keep=job_id, refusal=refusal)

    def _fit(self, incoming: int, *, new: bool, keep: str | None, refusal: str) -> None:
        """Remove the oldest ended kept jobs (never ``keep``) until ``incoming`` more bytes, and a new job when
        ``new``, fit the bounds; refuse with ``refusal`` when they cannot. Call it holding ``_lock``."""
        takes = [job for job in self._book.jobs() if job.kind in KEEPING_KINDS]
        with self._book.recording():
            sizes = {job.id: self._book.store.size(job.id) for job in takes}
        arriving = [size for job_id, size in self._incoming().items() if job_id not in sizes]
        count = len(takes) + len(arriving) + new
        total = sum(sizes.values()) + sum(arriving) + incoming
        for job in takes:  # Oldest first.
            if count <= self._limits.takes and total <= self._limits.take_bytes:
                break
            if job.ended and job.id != keep and self._remove(job.id):
                count, total = count - 1, total - sizes[job.id]
        if count > self._limits.takes or total > self._limits.take_bytes:
            raise JobQueueFullError(refusal)

    def _remove(self, job_id: str) -> bool:
        """Settle and drop every receipt an ended job left, then remove it; False keeps it when a journal refuses."""
        try:
            for root in self._roots:
                publication.release(root, job_id)
        except OSError, VoicesError:
            return False  # Its receipts stay settleable while the job that names them is kept.
        self._book.remove(job_id)
        return True

    def publish(self, job_id: str, index: int, request_sha256: str, purpose: Purpose) -> JsonObject:
        """Publish one take once for ``purpose``; a repeat of the same request returns the first publication.

        ``request_sha256`` identifies what was asked; a request for something else is refused with
        ``purpose.spent`` once the take is published, and with :data:`REFUSED_TAKE` once its publication was refused.
        """
        with self._lock:
            job = self._book.get(job_id)
            stage = job.stages[index] if job.kind in TAKE_KINDS and 0 <= index < len(job.stages) else None
            if stage is None or stage.output is None or stage.output_sha256 is None:
                raise JobNotFoundError(f"Job {job_id} has no finished take at stage {index}.")
            publication_id = f"{job.publication_id(index)}.{purpose.name}"
            kept = (stage.result or {}).get(purpose.name)
            pending = _pending(kept, job_id)
            found = publication.receipt(purpose.root, publication_id)
            if found is not None and found.state == "refused":  # Its id never publishes again.
                if pending is None or pending.request_sha256 != request_sha256:
                    raise InputConflictError(REFUSED_TAKE.format(voice_id=found.voice_id))
                # The same request publishes its intent again below and gets the same refusal, changing nothing.
            if pending is not None:
                same = pending.request_sha256 == request_sha256 and not job.cancel_requested
                if same or publication.published(purpose.root, publication_id):
                    kept = self._finish(job_id, index, purpose, pending, publication_id)
                else:  # Nothing of it was published, so the take is free for this request.
                    self._drop(job_id, index, purpose.name, pending)
                    kept = None
            if isinstance(kept, dict):
                if kept.get("request_sha256") != request_sha256:
                    raise InputConflictError(purpose.spent)
                return kept
            if job.cancel_requested:
                raise InvalidInputError("This take was cancelled, so it is not published.")
            audio = self._book.store.read_blob(job_id, stage_output_name(index), stage.output_sha256)
            pending = self._intend(job_id, index, purpose, request_sha256, purpose.prepare(stage.output, audio))
            return self._finish(job_id, index, purpose, pending, publication_id)

    def _intend(self, job_id: str, index: int, purpose: Purpose, request_sha256: str, intent: TakeIntent) -> _Pending:
        """Record an intent, and its WAV when that is not the take itself, before anything is published; refuse it
        first when what it adds would pass the room kept for takes."""
        job = self._book.get(job_id)
        stage, digest = job.stages[index], sha256(intent.audio)
        separate = digest != stage.output_sha256
        name = f"{purpose.name}-{index}.wav" if separate else stage_output_name(index)
        pending = _Pending(request_sha256=request_sha256, intent=intent.record, audio=name, audio_sha256=digest)
        entry = pending.model_dump(mode="json")
        if job.kind in KEEPING_KINDS:
            noted = with_stage(job, index, job.since, result={**(stage.result or {}), purpose.name: entry})
            # The record grows twice over: by the intent now, and by the result recorded in its place once published.
            grows = 2 * max(0, len(encode(noted)) - len(encode(job))) + (len(intent.audio) if separate else 0)
            self._grow(job_id, grows, (), FULL_AT_INTENT)
        if separate:
            with self._book.recording():
                self._book.store.write_blob(job_id, name, intent.audio)
        self._record(job_id, index, purpose.name, entry)
        return pending

    def _finish(self, job_id: str, index: int, purpose: Purpose, pending: _Pending, publication_id: str) -> JsonObject:
        """Publish a recorded intent, then record what it published in its place and drop its receipt."""
        audio = self._book.store.read_blob(job_id, pending.audio, pending.audio_sha256)
        published = purpose.publish(TakeIntent(pending.intent, audio), publication_id)
        result: JsonObject = {**published, "request_sha256": pending.request_sha256}
        self._record(job_id, index, purpose.name, result)
        self._discard_audio(job_id, index, pending)
        with suppress(OSError, VoicesError):
            publication.forget(purpose.root, publication_id)
        return result

    def _drop(self, job_id: str, index: int, name: str, pending: _Pending) -> None:
        """Forget an intent whose publication never happened."""
        self._record(job_id, index, name, None)
        self._discard_audio(job_id, index, pending)

    def _record(self, job_id: str, index: int, name: str, entry: JsonObject | None) -> None:
        def recorded(job: Job, now: datetime) -> Job:
            kept = {key: value for key, value in (job.stages[index].result or {}).items() if key != name}
            return with_stage(job, index, now, result={**kept, name: entry} if entry is not None else kept or None)

        self._book.change(job_id, recorded)

    def _discard_audio(self, job_id: str, index: int, pending: _Pending) -> None:
        if pending.audio != stage_output_name(index):
            with suppress(OSError, VoicesError):
                self._book.store.remove_blob(job_id, pending.audio)


def _pending(kept: object, job_id: str) -> _Pending | None:
    """Read a recorded intent; a published result is not one."""
    if not isinstance(kept, dict) or "intent" not in kept:
        return None
    try:
        return _Pending.model_validate(kept)
    except ValidationError as exc:
        raise JobRecordError(f"Job {job_id} recorded a take publication that no longer reads: {exc}") from exc
