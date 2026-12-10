"""What previews and reviews keep once they end, and the one publication each take may later make.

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

An intent is kept only within the room kept for takes (``voices.jobs.room``, whose bounds, ``JobLimits``, and words
live here), and a take is published under the room's lock, so it is never removed while it is published. Before a
job is removed to make room, each intent still waiting is settled against its journal (:func:`settle_intents`): what
it published is recorded in its place, or it is forgotten when nothing went out, so the key's receipt names what was
published once that publication's own receipt is dropped; while a journal cannot say, the job is not removed.
"""

import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

from pydantic import ValidationError

from voices.domain.errors import InputConflictError, InvalidInputError, JobNotFoundError, JobRecordError, VoicesError
from voices.jobs.book import JobBook
from voices.jobs.kind import Contract
from voices.jobs.model import Job, JsonObject, with_stage
from voices.jobs.stages import published_result
from voices.jobs.store import sha256, stage_output_name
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
FULL_AT_RESULT = (
    "Keeping this result would pass the room kept for takes and sent audio, so the job stopped before keeping it. "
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
RECEIPTS_HELD = (
    "Finished jobs that their callers may still ask for again hold the rest, and Voices keeps them until their time "
    "is up."
)
TOO_LARGE_TO_KEEP = (
    "Voices could not keep a record this large of a finished job, so it did not keep this. Ask for less at once "
    "(fewer voices, a shorter text or a shorter recording), then try again."
)


class RecordTooLargeError(InvalidInputError):
    """A kept job's record would pass what its key's receipt can hold (``voices.jobs.receipts``)."""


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
    """How many jobs may wait or run at once; how many takes, of how many bytes, previews and reviews keep; and how
    many receipts of jobs removed to make room are kept (``voices.jobs.receipts``)."""

    open_jobs: int = 64
    takes: int = 128
    take_bytes: int = 512 * 1024 * 1024
    receipts: int = 1024


class TakeShelf:
    """The kept takes of one job book, published under ``lock``, the lock its room (``voices.jobs.room``) also
    makes room and purges under, so a take is never removed while it is being published. ``grow`` makes room for a
    kept job to record an intent (the job, then, and the WAV it keeps beside it) while that lock is held, or refuses
    in the words given."""

    def __init__(self, book: JobBook, lock: threading.Lock, grow: Callable[[Job, Job, int, str], None]) -> None:
        self._book = book
        self._lock = lock
        self._grow = grow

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
        first when what it adds would pass the room kept for takes, or what its key's receipt can hold."""
        job = self._book.get(job_id)
        stage, digest = job.stages[index], sha256(intent.audio)
        separate = digest != stage.output_sha256
        name = f"{purpose.name}-{index}.wav" if separate else stage_output_name(index)
        pending = _Pending(request_sha256=request_sha256, intent=intent.record, audio=name, audio_sha256=digest)
        entry = pending.model_dump(mode="json")
        noted = _noted(job, index, purpose.name, entry, job.since)
        self._grow(job, noted, len(intent.audio) if separate else 0, FULL_AT_INTENT)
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
        _discard_audio(self._book, job_id, index, pending)
        with suppress(OSError, VoicesError):
            publication.forget(purpose.root, publication_id)
        return result

    def _drop(self, job_id: str, index: int, name: str, pending: _Pending) -> None:
        """Forget an intent whose publication never happened."""
        self._record(job_id, index, name, None)
        _discard_audio(self._book, job_id, index, pending)

    def _record(self, job_id: str, index: int, name: str, entry: JsonObject | None) -> None:
        self._book.change(job_id, lambda job, now: _noted(job, index, name, entry, now))


def settle_intents(book: JobBook, roots: Sequence[Path], job_id: str) -> bool:
    """Settle each intent a kept job still waits on against the journals of ``roots`` before the job is removed to
    make room: record what it published in its place, as :meth:`TakeShelf.publish` would have, or forget it when
    nothing of it was published; call it holding the room's lock. False, changing nothing, while a journal cannot
    say: the job is then kept, with its intents and their receipts, for a later attempt."""
    entries: dict[tuple[int, str], JsonObject | None] = {}
    intents: list[tuple[int, _Pending]] = []
    try:
        job = book.get(job_id)
        for stage in job.stages:
            for name, kept in (stage.result or {}).items():
                pending = _pending(kept, job_id)
                if pending is not None:
                    found = _published(roots, f"{job.publication_id(stage.index)}.{name}")
                    entries[stage.index, name] = None if found is None else _result(found, pending)
                    intents.append((stage.index, pending))
    except OSError, VoicesError:
        return False
    if entries:
        book.change(job_id, partial(_all_noted, entries))
    for index, pending in intents:
        _discard_audio(book, job_id, index, pending)
    return True


def _published(roots: Sequence[Path], publication_id: str) -> publication.Receipt | None:
    """The receipt of a publication that finished in one of ``roots`` (settling it first, as a repeat would), or
    None when none did; raise while a journal cannot say."""
    for root in roots:
        if publication.published(root, publication_id):
            found = publication.receipt(root, publication_id)
            if found is not None and found.state == "done":
                return found
    return None


def _result(found: publication.Receipt, pending: _Pending) -> JsonObject:
    """What a publication of ``pending`` returned, read back from its receipt: the outputs pair, or the voice saved,
    with that voice's record whole as the intent fixed it."""
    result, voice = published_result(found), pending.intent.get("voice")
    if found.kind == "voice" and voice is not None:
        result["voice"] = voice
    return {**result, "request_sha256": pending.request_sha256}


def _noted(job: Job, index: int, name: str, entry: JsonObject | None, now: datetime) -> Job:
    """A job whose stage records ``entry`` for one purpose, or nothing for it once ``entry`` is None."""
    kept = {key: value for key, value in (job.stages[index].result or {}).items() if key != name}
    return with_stage(job, index, now, result={**kept, name: entry} if entry is not None else kept or None)


def _all_noted(entries: Mapping[tuple[int, str], JsonObject | None], job: Job, now: datetime) -> Job:
    for (index, name), entry in entries.items():
        job = _noted(job, index, name, entry, now)
    return job


def _discard_audio(book: JobBook, job_id: str, index: int, pending: _Pending) -> None:
    """Remove an intent's own WAV once nothing reads it; the take itself stays."""
    if pending.audio != stage_output_name(index):
        with suppress(OSError, VoicesError):
            book.store.remove_blob(job_id, pending.audio)


def _pending(kept: object, job_id: str) -> _Pending | None:
    """Read a recorded intent; a published result is not one."""
    if not isinstance(kept, dict) or "intent" not in kept:
        return None
    try:
        return _Pending.model_validate(kept)
    except ValidationError as exc:
        raise JobRecordError(f"Job {job_id} recorded a take publication that no longer reads: {exc}") from exc
