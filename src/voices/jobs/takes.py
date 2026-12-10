"""What previews and reviews keep once they end, the one publication each take may later make, and their bounds.

A preview's takes and a review's recording stay in the job store after their job ends, so the Studio can play them
and publish one on a person's word: a preview take exported to the outputs, a reviewed recording saved as a voice.
Such a publication is named ``<job>.<stage>.<purpose>``. Before it runs, what it will publish (its intent: a record
such as the voice with its creation time, and the WAV that record describes) is recorded in the stage's ``result``
under its purpose; once published, the result replaces the intent there before the receipt is dropped. A repeat of
the same request therefore publishes exactly the same content again, which the publication answers from its
receipt, so a crash between publishing and recording never turns into a second voice or a refusal. A different
request is refused once the take is published; while an intent waits, it is refused only when the publication
proves to have happened, and otherwise replaces the intent.

Kept takes are bounded in count and bytes, together with the audio recognitions and alignments were sent: a new job
of these kinds first removes the oldest ended ones beyond the bounds, and is refused when jobs that have not ended
already fill them. Every kind is refused past a bound on the
jobs that have not ended. Removing, purging and publishing takes run under one lock, so a take is never removed
while it is being published.

A job is removed only after every publication receipt it may have left (``<job>.…`` in the library's and the
outputs' journals) is settled and dropped, so no receipt outlives its job, whether its result was recorded or a crash
came between publishing and recording. A job whose receipts cannot be settled yet is kept for a later purge.
"""

import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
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
from voices.jobs.store import sha256, stage_output_name
from voices.store import publication

TAKE_KINDS = frozenset(("preview", "review"))
# Kinds whose jobs keep audio of their own after they end, within the bounds on takes: kept takes, and the decoded
# audio a recognition or an alignment was sent.
KEEPING_KINDS = TAKE_KINDS | {"transcribe", "align"}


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

    def admit(self, kind: str, incoming: int) -> None:
        """Make room for a new job of ``kind`` bringing ``incoming`` bytes, or refuse it."""
        if sum(not job.ended for job in self._book.jobs()) >= self._limits.open_jobs:
            raise JobQueueFullError(
                f"{self._limits.open_jobs} jobs are already waiting or running. Wait for some to finish or cancel one."
            )
        if kind not in KEEPING_KINDS:
            return
        with self._lock:
            takes = [job for job in self._book.jobs() if job.kind in KEEPING_KINDS]
            sizes = {job.id: self._book.store.size(job.id) for job in takes}
            count, total = len(takes), sum(sizes.values()) + incoming
            for job in takes:  # Oldest first.
                if count < self._limits.takes and total <= self._limits.take_bytes:
                    break
                if job.ended and self._remove(job.id):
                    count, total = count - 1, total - sizes[job.id]
            if count >= self._limits.takes or total > self._limits.take_bytes:
                raise JobQueueFullError(
                    "Previews, reviews and recognitions that are still waiting or running fill the room kept for takes "
                    "and sent audio. Wait for them to finish or cancel one."
                )

    def purge(self, keep: timedelta) -> None:
        """Remove jobs that ended longer ago than they are kept, never while a take is being published."""
        with self._lock:
            for job in self._book.expired(keep):
                self._remove(job.id)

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
        ``purpose.spent`` once the take is published.
        """
        with self._lock:
            job = self._book.get(job_id)
            stage = job.stages[index] if job.kind in TAKE_KINDS and 0 <= index < len(job.stages) else None
            if stage is None or stage.output is None or stage.output_sha256 is None:
                raise JobNotFoundError(f"Job {job_id} has no finished take at stage {index}.")
            publication_id = f"{job.publication_id(index)}.{purpose.name}"
            kept = (stage.result or {}).get(purpose.name)
            pending = _pending(kept, job_id)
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
        """Record an intent, and its WAV when that is not the take itself, before anything is published."""
        digest = sha256(intent.audio)
        stage = self._book.get(job_id).stages[index]
        name = stage_output_name(index) if digest == stage.output_sha256 else f"{purpose.name}-{index}.wav"
        if name != stage_output_name(index):
            with self._book.recording():
                self._book.store.write_blob(job_id, name, intent.audio)
        pending = _Pending(request_sha256=request_sha256, intent=intent.record, audio=name, audio_sha256=digest)
        self._record(job_id, index, purpose.name, pending.model_dump(mode="json"))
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
