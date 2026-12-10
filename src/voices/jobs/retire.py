"""Removing a kept job for good, so that nothing it published is ever published again and no receipt outlives it.

A job goes in steps (:func:`retire`): a job removed to make room first leaves its key's receipt
(``voices.jobs.receipts``); its folder is hidden in one rename and the book forgets it (``JobBook.retire``), that
rename flushed; only then is every publication receipt it may have left (``<job>`` and ``<job>.…`` in the library's
and the outputs' journals) settled and dropped; then its files go. So no caller can reach a job, or repeat one of
its take's publications, once that publication's receipt may be gone.

A stop or a refusal anywhere leaves it resumable from either name. Before the rename is durable the job may come
back under its own name, as it was, its receipts untouched, and is removed again later; once the folder is hidden,
the next purge or start finishes it (:func:`resume`). A journal that refuses to settle its receipts keeps the hidden
folder, and its bytes, for a later attempt.
"""

from collections.abc import Sequence
from pathlib import Path

from voices.domain.errors import VoicesError
from voices.jobs.book import JobBook
from voices.store import publication


def retire(book: JobBook, roots: Sequence[Path], job_id: str, *, receipt: bool) -> bool:
    """Remove one kept job, leaving its key's receipt with ``receipt``; True once its files are gone, False when a
    journal refused and its hidden folder waits for :func:`resume`. A store that refuses raises
    :class:`JobStoreUnwritableError`."""
    book.retire(job_id, receipt=receipt)
    return _finish(book, roots, job_id)


def resume(book: JobBook, roots: Sequence[Path]) -> dict[str, int]:
    """Finish every job hidden for removal; return each one still waiting for its journals, with its bytes."""
    with book.recording():
        hidden = book.store.retiring()
        if hidden:
            book.store.flush()  # A hide a stop cut short is made durable before any of its receipts goes.
    return {job_id: size for job_id, size in hidden.items() if not _finish(book, roots, job_id)}


def _finish(book: JobBook, roots: Sequence[Path], job_id: str) -> bool:
    """Settle and drop a hidden job's publication receipts, then remove its files."""
    try:
        for root in roots:
            publication.release(root, job_id)
    except OSError, VoicesError:
        return False
    with book.recording():
        book.store.discard(job_id)
    return True
