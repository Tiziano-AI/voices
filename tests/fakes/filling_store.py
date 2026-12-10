"""A job store on a disk that fills up: writes are refused while it is full, until the test frees it.

:class:`FillingStore` fills after a number of record saves; :class:`TakeRefusingStore` refuses only a stage's take;
:func:`fill_disk` makes every job store refuse its writes while an event is set, as a full disk does.
"""

import errno
import threading
from pathlib import Path

import pytest

from voices.jobs.model import Job
from voices.jobs.store import JobStore

FULL = "No space left on device"


class FillingStore(JobStore):
    """A job store whose disk is full after ``room`` record saves, until :meth:`free`; it counts its refusals.

    Only record saves and the queue's probe find the disk full: new jobs and their files are still written.
    """

    def __init__(self, root: Path, room: int) -> None:
        super().__init__(root)
        self.room = room
        self.refused = 0

    def save(self, job: Job) -> None:
        self._has_room()
        self.room -= 1
        super().save(job)

    def probe(self) -> None:
        self._has_room()
        super().probe()

    def fill(self) -> None:
        self.room = 0

    def free(self) -> None:
        self.room = 10_000

    def _has_room(self) -> None:
        if self.room <= 0:
            self.refused += 1
            raise OSError(errno.ENOSPC, FULL)


class TakeRefusingStore(JobStore):
    """A disk with room for job records and the queue's probe but not for a stage's take while ``full``."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.full = False
        self.refused = 0

    def write_blob(self, job_id: str, name: str, data: bytes) -> str:
        if self.full and name.startswith("stage-"):
            self.refused += 1
            raise OSError(errno.ENOSPC, FULL)
        return super().write_blob(job_id, name, data)


def fill_disk(monkeypatch: pytest.MonkeyPatch, full: threading.Event) -> None:
    """Refuse every job store write (new jobs, records, files, the queue's probe) while ``full`` is set."""

    def refusing(real):
        def write(self, *arguments):
            if full.is_set():
                raise OSError(errno.ENOSPC, FULL)
            return real(self, *arguments)

        return write

    for name in ("create", "save", "write_blob", "probe"):
        monkeypatch.setattr(JobStore, name, refusing(getattr(JobStore, name)))
