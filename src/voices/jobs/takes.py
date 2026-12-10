"""What previews and reviews keep once they end, the one publication each take may later make, and their bounds.

A preview's takes and a review's recording stay in the job store after their job ends, so the Studio can play them
and publish one on a person's word: a preview take exported to the outputs, a reviewed recording saved as a voice.
Such a publication is named ``<job>.<stage>.<purpose>`` and recorded in the stage's ``result`` under its purpose
before its receipt is dropped, so a repeat returns what the first one published instead of a second copy, across
restarts too. A repeat asking for something else is refused.

Kept takes are bounded in count and bytes: a new preview or review first removes the oldest ended ones beyond the
bounds, and is refused when jobs that have not ended already fill them. Every kind is refused past a bound on the
jobs that have not ended. Removing, purging and publishing takes run under one lock, so a take is never removed
while it is being published.
"""

import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from voices.domain.errors import InputConflictError, InvalidInputError, JobNotFoundError, JobQueueFullError, VoicesError
from voices.jobs.book import JobBook
from voices.jobs.model import Job, JsonObject, with_stage
from voices.jobs.store import stage_output_name
from voices.store import publication

TAKE_KINDS = frozenset(("preview", "review"))
# (stage output, stage audio, publication id) -> what was published, as the stage records it.
Publish = Callable[[JsonObject, bytes, str], JsonObject]


@dataclass(frozen=True, slots=True)
class JobLimits:
    """How many jobs may wait or run at once, and how many takes, of how many bytes, previews and reviews keep."""

    open_jobs: int = 64
    takes: int = 128
    take_bytes: int = 512 * 1024 * 1024


class TakeShelf:
    """The kept takes of one job book, and the lock under which they are removed, purged and published."""

    def __init__(self, book: JobBook, limits: JobLimits) -> None:
        self._book = book
        self._limits = limits
        self._lock = threading.Lock()

    def admit(self, kind: str, incoming: int) -> None:
        """Make room for a new job of ``kind`` bringing ``incoming`` bytes, or refuse it."""
        if sum(not job.ended for job in self._book.jobs()) >= self._limits.open_jobs:
            raise JobQueueFullError(
                f"{self._limits.open_jobs} jobs are already waiting or running. Wait for some to finish or cancel one."
            )
        if kind not in TAKE_KINDS:
            return
        with self._lock:
            takes = [job for job in self._book.jobs() if job.kind in TAKE_KINDS]
            sizes = {job.id: self._book.store.size(job.id) for job in takes}
            count, total = len(takes), sum(sizes.values()) + incoming
            for job in takes:  # Oldest first.
                if count < self._limits.takes and total <= self._limits.take_bytes:
                    break
                if job.ended:
                    self._book.remove(job.id)
                    count, total = count - 1, total - sizes[job.id]
            if count >= self._limits.takes or total > self._limits.take_bytes:
                raise JobQueueFullError(
                    "Previews and reviews that are still waiting or running fill the room kept for takes. "
                    "Wait for them to finish or cancel one."
                )

    def purge(self, keep: timedelta) -> None:
        """Remove jobs that ended longer ago than they are kept, never while a take is being published."""
        with self._lock:
            self._book.purge(keep)

    def publish(
        self, job_id: str, index: int, purpose: str, request_sha256: str, publish: Publish, root: Path, spent: str
    ) -> JsonObject:
        """Publish one take once for ``purpose``; a repeat of the same request returns the first publication.

        ``request_sha256`` identifies what was asked; a repeat asking for something else is refused with
        ``spent``. ``root`` is where the publication's receipt lives until the stage records its result.
        """
        with self._lock:
            job = self._book.get(job_id)
            stage = job.stages[index] if job.kind in TAKE_KINDS and 0 <= index < len(job.stages) else None
            if stage is None or stage.output is None or stage.output_sha256 is None:
                raise JobNotFoundError(f"Job {job_id} has no finished take at stage {index}.")
            done = (stage.result or {}).get(purpose)
            if isinstance(done, dict):
                if done.get("request_sha256") != request_sha256:
                    raise InputConflictError(spent)
                return done
            if job.cancel_requested:
                raise InvalidInputError("This take was cancelled, so it is not published.")
            audio = self._book.store.read_blob(job_id, stage_output_name(index), stage.output_sha256)
            publication_id = f"{job.publication_id(index)}.{purpose}"
            result: JsonObject = {**publish(stage.output, audio, publication_id), "request_sha256": request_sha256}

            def recorded(job: Job, now: datetime) -> Job:
                kept = job.stages[index].result or {}
                return with_stage(job, index, now, result={**kept, purpose: result})

            self._book.change(job_id, recorded)
            with suppress(OSError, VoicesError):
                publication.forget(root, publication_id)
            return result
