"""What a job store keeps that its runner does not act on as it is, reported for as long as it is there.

Two things: a job record or a key's receipt (``voices.jobs.receipts``) that cannot be read, which its client key's
next submission is refused over, since it cannot tell whether that request already ran; and a second copy of a
client key's job, or a job of a key whose receipt shows it already ended, which a start sets aside under
``.copy-<id>`` before anything runs, so no start ever runs it.
Each is named, with what a person can do, until it is removed. So is each publication a start had to leave as it is
in its library or outputs (:func:`recover_publications`).
"""

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from voices.domain.errors import VoicesError
from voices.jobs.receipts import RECEIPT
from voices.store import publication
from voices.store.publication_journal import ENTRY_SUFFIX, JOURNAL_DIRECTORY


@dataclass(frozen=True, slots=True)
class JobProblem:
    """Something kept that Voices does not act on as it is (a job folder, an interrupted save's record): where it is,
    and what a person can do, in plain words."""

    folder: Path
    text: str


class SetAside:
    """One store's unreadable records and set-aside copies, by their name in its root; ``exists`` says whether a
    name is still there, read outside the lock."""

    def __init__(self, root: Path, exists: Callable[[str], bool]) -> None:
        self._root = root
        self._exists = exists
        self._lock = threading.Lock()
        self._damaged: dict[str, str] = {}  # Name -> why it cannot be read.
        self._copies: dict[str, str | None] = {}  # Set-aside folder -> the job or receipt kept for its key.

    def unreadable(self, name: str, cause: str) -> None:
        """Note a job folder or a receipt whose record cannot be read."""
        with self._lock:
            self._damaged[name] = cause

    def clear_unreadable(self, name: str) -> None:
        """Forget an unreadable mark once the record read whole or was proved gone."""
        with self._lock:
            self._damaged.pop(name, None)

    def copy(self, name: str, kept: str | None) -> None:
        """Note a second copy set aside, and the job or receipt kept for its key when known."""
        with self._lock:
            self._copies[name] = kept

    def damaged(self, mark: str) -> str | None:
        """Name a record whose job id begins with ``mark`` (a client key's) that cannot be read, while it is there."""
        with self._lock:
            if not self._damaged:
                return None
        damaged, _copies = self._present()
        return next((str(self._root / name) for name in damaged if _job_id(name).startswith(mark)), None)

    def unreadable_jobs(self) -> frozenset[str]:
        """Job folder names whose records could not be read and that are still on disk."""
        with self._lock:
            if not self._damaged:
                return frozenset()
        damaged, _copies = self._present()
        return frozenset(name for name in damaged if RECEIPT.fullmatch(name) is None)

    def problems(self) -> list[JobProblem]:
        """Each record that cannot be read and each copy set aside, while it is there, in plain words naming it."""
        damaged, copies = self._present()
        found = [
            JobProblem(self._root / name, _unreadable(self._root / name, cause)) for name, cause in damaged.items()
        ]
        for name, kept in copies.items():
            other = "a job Voices kept for the same request" if kept is None else f"the job in {self._root / kept}"
            if kept is not None and RECEIPT.fullmatch(kept):
                other = f"a job that already ended, whose receipt is kept in {self._root / kept}"
            text = (
                f"The job kept in {self._root / name} is a second copy of {other}, so Voices set it aside and never "
                "runs it. Remove that folder. Other work carries on."
            )
            found.append(JobProblem(self._root / name, text))
        return found

    def _present(self) -> tuple[dict[str, str], dict[str, str | None]]:
        """What is still there; a name removed since is forgotten, and its client key is free again."""
        with self._lock:
            damaged, copies = dict(self._damaged), dict(self._copies)
        gone = {name for name in (*damaged, *copies) if not self._exists(name)}
        with self._lock:
            for name in gone:
                self._damaged.pop(name, None)
                self._copies.pop(name, None)
        return (
            {name: cause for name, cause in damaged.items() if name not in gone},
            {name: kept for name, kept in copies.items() if name not in gone},
        )


def recover_publications(root: Path) -> list[tuple[JobProblem, Callable[[], bool]]]:
    """Finish or undo what a crash left in one library or outputs folder. Name, in plain words, each publication left
    as it is (shown while its record is there), or the folder when recovery cannot use it at all (shown while its
    journal holds any record). Never raises: reading the library goes on."""
    try:
        _recovered, left = publication.recover_each(root)
    except (OSError, VoicesError) as error:
        cause = error.strerror if isinstance(error, OSError) and error.strerror else str(error)
        text = (
            f"When this Studio started, Voices could not finish the saves a stop interrupted in {root} ({cause}). "
            "The next save there tries again."
        )
        return [(JobProblem(root, text), partial(_holds_records, root / JOURNAL_DIRECTORY))]
    return [(JobProblem(item.record, item.text), partial(os.path.lexists, item.record)) for item in left]


def _holds_records(journal: Path) -> bool:
    """Whether a journal folder still holds any publication's record; one that cannot be read may."""
    try:
        return any(name.endswith(ENTRY_SUFFIX) and not name.startswith(".") for name in os.listdir(journal))
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _job_id(name: str) -> str:
    receipt = RECEIPT.fullmatch(name)
    return name if receipt is None else receipt[1]


def _unreadable(path: Path, cause: str) -> str:
    if RECEIPT.fullmatch(path.name) is not None:
        return (
            f"Voices cannot read the receipt kept in {path} ({cause}) of a job it removed to make room, so that job's "
            "client key submits nothing. Look at that file, then remove it. Other work carries on."
        )
    return (
        f"Voices cannot read the job kept in {path} ({cause}), so it did not resume that job. "
        "Look at that folder, then remove it. Other work carries on."
    )
