"""What a client key made, kept after its job was removed to make room, so the key never runs a second time while
its caller may still be retrying it.

A kept job the room for takes removes before it would have gone anyway (``voices.jobs.room``) leaves a receipt in
its store's root, ``.receipt-<job_id>.json``: its record as it ended, without the captured inputs no one reads again.
The receipt is written and flushed before the job's folder is hidden, so whatever the disk does next, the key finds
either its job or its receipt. A submission of that key with the same request gets the job as it ended, without
running it again; another request is refused as a key reused. Its audio is gone. A receipt is kept until its job
would have gone anyway (``KEEP_ENDED`` after it ended); none is dropped before then, so at most
``JobLimits.receipts`` are kept and, while that many are, no job is removed before its time. A receipt that cannot be
read is reported and left as it is, and its key submits nothing until it is gone.

Writing and reading share one bound, ``MAX_RECEIPT_BYTES`` of the receipt as written: the writer refuses, before
anything changes, what the reader would refuse. The room keeps every kept job's receipt within it from its submit on
(``voices.jobs.room``), so a job is never removed to make room with a receipt no start could read back.
"""

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from voices.domain.errors import InvalidInputError, JobRecordError
from voices.jobs.model import Job
from voices.jobs.store import encode
from voices.store import durable

RECEIPT = re.compile(r"\.receipt-([0-9a-f]{32})\.json")
MAX_RECEIPT_BYTES = 8 * 1024 * 1024  # The most a receipt holds, written or read: its record as encoded.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


def receipt_name(job_id: str) -> str:
    """Name the file that keeps one removed job's receipt."""
    return f".receipt-{job_id}.json"


def compacted(job: Job) -> Job:
    """A job's record as its receipt keeps it: as it ended, without the captured inputs its stages read."""
    return job.model_copy(update={"stages": tuple(stage.model_copy(update={"input": None}) for stage in job.stages)})


def receipt_bytes(job: Job) -> int:
    """How many bytes a job's receipt would hold, were it removed to make room now."""
    return len(encode(compacted(job)))


@dataclass(frozen=True, slots=True)
class LoadedReceipts:
    """Every receipt read, and, by file name, why each one that cannot be read was not, in a few plain words."""

    receipts: tuple[Job, ...]
    damaged: dict[str, str]


class Receipts:
    """The receipts kept in one job store's root, each written whole or not at all and flushed before it counts."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def load(self) -> LoadedReceipts:
        """Read every receipt; clear a rewrite a crash cut short (the receipt it was replacing is whole)."""
        receipts: list[Job] = []
        damaged: dict[str, str] = {}
        with self._root() as root_fd:
            for name in sorted(os.listdir(root_fd)):
                if name.endswith(".tmp") and RECEIPT.fullmatch(name.removesuffix(".tmp")):
                    durable.unlink(root_fd, name)
                    durable.sync_directory(root_fd)
                elif found := RECEIPT.fullmatch(name):
                    try:
                        receipts.append(_read(root_fd, name, found[1]))
                    except JobRecordError as exc:
                        damaged[name] = str(exc)
        return LoadedReceipts(tuple(receipts), damaged)

    def write(self, job: Job) -> None:
        """Keep a removed job's receipt: written beside its final name, flushed, renamed over it, then flushed. One
        larger than ``MAX_RECEIPT_BYTES`` is refused with :class:`JobRecordError` before anything is written."""
        name, data = receipt_name(job.id), encode(job)
        if len(data) > MAX_RECEIPT_BYTES:
            raise JobRecordError(f"The receipt of job {job.id} would be larger than any receipt Voices reads back.")
        with self._root() as root_fd:
            if durable.entry(root_fd, f"{name}.tmp") is not None:
                durable.unlink(root_fd, f"{name}.tmp")
            durable.write_file(root_fd, f"{name}.tmp", data)
            durable.sync_file(root_fd, f"{name}.tmp")
            durable.rename(root_fd, f"{name}.tmp", name)
            durable.sync_directory(root_fd)

    def names(self) -> set[str]:
        """Every receipt file name currently present in the store root, readable or not."""
        with self._root() as root_fd:
            return {name for name in os.listdir(root_fd) if RECEIPT.fullmatch(name) is not None}

    def read_one(self, name: str) -> Job:
        """Read one receipt file by name; raise :class:`JobRecordError` if absent or unreadable."""
        found = RECEIPT.fullmatch(name)
        if found is None:
            raise JobRecordError(f"{name} is not a receipt file name")
        with self._root() as root_fd:
            return _read(root_fd, name, found[1])

    def remove(self, job_id: str) -> None:
        """Drop one receipt when it is there, durably; its key may then submit anew."""
        with self._root() as root_fd:
            if durable.entry(root_fd, receipt_name(job_id)) is not None:
                durable.unlink(root_fd, receipt_name(job_id))
                durable.sync_directory(root_fd)

    @contextmanager
    def _root(self) -> Iterator[int]:
        try:
            fd = durable.open_directory(self.root)
        except OSError as exc:
            raise InvalidInputError(f"Job folder {self.root} must be a real directory, not a symlink.") from exc
        try:
            yield fd
        finally:
            os.close(fd)


def _read(root_fd: int, name: str, job_id: str) -> Job:
    """Read one receipt; refuse it, saying why in a few plain words, when it is not that job's whole record."""
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=root_fd)
        with os.fdopen(fd, "rb") as handle:
            if not durable.is_regular_file(os.fstat(handle.fileno())):
                raise OSError(f"{name} is not a regular file")
            data = handle.read(MAX_RECEIPT_BYTES + 1)
        if len(data) > MAX_RECEIPT_BYTES:
            raise OSError(f"{name} is larger than any receipt Voices writes")
        job = Job.model_validate_json(data)
    except OSError as exc:
        raise JobRecordError(f"it cannot be opened: {exc.strerror or exc}") from exc
    except ValidationError as exc:
        raise JobRecordError("it is not a whole job record") from exc
    if job.id != job_id or not job.ended:
        raise JobRecordError("it names another job, or one that has not ended")
    return job
