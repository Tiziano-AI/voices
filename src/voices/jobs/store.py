"""Where a home keeps its jobs: one folder per job, written so that a crash never leaves half a record.

``<root>/<job_id>/job.json`` is a job's record. Beside it are the inputs captured at submit (``ref-<sha256>.wav``)
and each stage's output (``stage-<index>.wav``), each read back only when its bytes still match the digest the
record holds. A new job is written under a hidden name and appears in one rename; a record is replaced by renaming
a hidden temporary over it. A job is removed in two steps: its folder is hidden (``.gone-<id>``) and that rename
flushed before anything else acts on its being gone, then, once its owner has settled what the job left elsewhere,
its files go. A second copy of a client key's job is set aside under ``.copy-<id>``, which no start runs. Loading
clears a new job that never appeared, names each copy set aside and reports each record it cannot read, leaving those
folders as they are; a job hidden but not yet removed is left for its owner to finish (:meth:`JobStore.retiring`). A
job's id, its folder's name, begins with a mark of its client key, so a folder whose record cannot be read still
says which key it holds.

Both homes keep their jobs across restarts, so each step is flushed before the next, and both change the disk only
through ``voices.store.durable``'s effects: one code path. Two steps are not flushed on their own: a stage's take or
an intent's WAV is named durably by the flush of the record that names it, saved next in the same folder (until then
the stage reads as running, and recovery discards what it wrote); and an input a job no longer reads is removed
unflushed, so a crash may bring it back for recovery to remove again.
"""

import hashlib
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from voices.domain.errors import InvalidInputError, JobNotFoundError, JobRecordError, JobStoreUnwritableError
from voices.jobs.model import Job
from voices.store import durable

RECORD = "job.json"
RECORD_TEMPORARY = ".job.json.tmp"
PROBE = ".probe"
_JOB_ID = re.compile(r"[0-9a-f]{32}")
_NEW_JOB = re.compile(r"\.new-[0-9a-f]{32}")
_RETIRING = re.compile(r"\.gone-([0-9a-f]{32})")
_SET_ASIDE = re.compile(r"\.copy-[0-9a-f]{32}")
_BLOB_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*\.wav")
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


def stage_output_name(index: int) -> str:
    """Name the file holding one stage's output audio."""
    return f"stage-{index}.wav"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def new_job_id(client_key: str) -> str:
    """Name a new job: 16 hex digits of its client key's digest, then 16 random ones.

    The folder's name therefore still says which key made it when its record cannot be read (see ``key_mark``).
    """
    return key_mark(client_key) + uuid4().hex[:16]


def key_mark(client_key: str) -> str:
    """The part of a job's id its client key decides."""
    return sha256(client_key.encode("utf-8"))[:16]


def unwritable(root: Path, error: OSError) -> JobStoreUnwritableError:
    """Say, for a person, that the store refused a write so nothing changed, and what lets it write again."""
    cause = error.strerror or str(error) or type(error).__name__
    return JobStoreUnwritableError(
        f"Voices cannot save its work in {root} ({cause}), so nothing changed. "
        "Free some disk space or fix that folder, then try again.",
        cause=cause,
        root=root,
    )


@dataclass(frozen=True, slots=True)
class LoadedJobs:
    """Every job record found; by job id, why each job folder's record cannot be read, in a few plain words; and the
    folders of second copies set aside."""

    jobs: tuple[Job, ...]
    damaged: Mapping[str, str]
    set_aside: tuple[str, ...] = ()


class JobStore:
    """One home's job folders under ``root``, every step flushed before the next."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve(strict=False)

    def load(self) -> LoadedJobs:
        """Read every job, creating the root when missing; clear a new job that never appeared."""
        durable.make_directories(self.root, 0o700)
        jobs: list[Job] = []
        damaged: dict[str, str] = {}
        set_aside: list[str] = []
        with self._root() as root_fd:
            for name in sorted(os.listdir(root_fd)):
                folder = durable.is_directory(durable.entry(root_fd, name))
                if folder and _NEW_JOB.fullmatch(name):
                    durable.remove_tree(root_fd, name)
                    self._flush_directory(root_fd)
                elif folder and _SET_ASIDE.fullmatch(name):
                    set_aside.append(name)
                elif _JOB_ID.fullmatch(name):
                    try:
                        jobs.append(self._load(root_fd, name))
                    except JobRecordError as exc:
                        damaged[name] = str(exc)
        return LoadedJobs(tuple(jobs), damaged, tuple(set_aside))

    def exists(self, job_id: str) -> bool:
        """Whether a job's folder is still there, readable or not."""
        with self._root() as root_fd:
            return durable.entry(root_fd, job_id) is not None

    def probe(self) -> None:
        """Prove the store can record again: write, flush and remove one small hidden file in its root."""
        with self._root() as root_fd:
            if durable.entry(root_fd, PROBE) is not None:
                durable.unlink(root_fd, PROBE)
            self._write(root_fd, PROBE, b"voices\n")
            durable.unlink(root_fd, PROBE)
            self._flush_directory(root_fd)

    def create(self, job: Job, blobs: Mapping[str, bytes]) -> None:
        """Write a new job with its captured input files; it appears whole or not at all."""
        hidden = f".new-{job.id}"
        with self._root() as root_fd:
            durable.make_directory(root_fd, hidden, 0o700)
            try:
                with _directory(root_fd, hidden, self.root / job.id) as job_fd:
                    for name, data in blobs.items():
                        self._write(job_fd, _blob_name(name), data)
                    self._write(job_fd, RECORD, encode(job))
                    self._flush_directory(job_fd)
                durable.rename(root_fd, hidden, job.id)
            except Exception:
                with suppress(OSError):
                    durable.remove_tree(root_fd, hidden)  # Otherwise the next load clears it.
                raise
            self._flush_directory(root_fd)

    def settle_new(self, job_id: str) -> Job | None:
        """Finish a :meth:`create` that raised: return its job once its folder is there and flushed into the root,
        or None when it never appeared (what it left hidden is cleared). Refuse a record that cannot be read."""
        with self._root() as root_fd:
            if durable.entry(root_fd, job_id) is None:
                hidden = f".new-{job_id}"
                if durable.is_directory(durable.entry(root_fd, hidden)):
                    durable.remove_tree(root_fd, hidden)
                return None
            job = self._load(root_fd, job_id)
            self._flush_directory(root_fd)
            return job

    def save(self, job: Job) -> None:
        """Replace a job's record in one rename."""
        with self._job(job.id) as job_fd:
            if durable.entry(job_fd, RECORD_TEMPORARY) is not None:
                durable.unlink(job_fd, RECORD_TEMPORARY)
            self._write(job_fd, RECORD_TEMPORARY, encode(job))
            durable.rename(job_fd, RECORD_TEMPORARY, RECORD)
            self._flush_directory(job_fd)

    def write_blob(self, job_id: str, name: str, data: bytes) -> str:
        """Write one file of a job, replacing an earlier attempt's, and flush its bytes; return its digest for the
        record, whose save in this folder next makes its name durable. A write the disk refuses leaves no part of the
        file to hold its space."""
        name = _blob_name(name)
        with self._job(job_id) as job_fd:
            if durable.entry(job_fd, name) is not None:
                durable.unlink(job_fd, name)
            try:
                self._write(job_fd, name, data)
            except OSError:
                with suppress(OSError):
                    durable.unlink(job_fd, name)
                raise
        return sha256(data)

    def read_blob(self, job_id: str, name: str, digest: str) -> bytes:
        """Read one file of a job; it must still be the bytes its record describes."""
        name = _blob_name(name)
        path = self.root / job_id / name
        try:
            with self._job(job_id) as job_fd:
                fd = os.open(name, _READ_FLAGS, dir_fd=job_fd)
                with os.fdopen(fd, "rb") as handle:
                    if not durable.is_regular_file(os.fstat(handle.fileno())):
                        raise OSError(f"{name} is not a regular file")
                    data = handle.read()
        except (OSError, JobNotFoundError) as exc:
            raise JobRecordError(f"Job file {path} cannot be read: {exc}") from exc
        if sha256(data) != digest:
            raise JobRecordError(f"Job file {path} no longer holds the bytes its job recorded.")
        return data

    def remove_blob(self, job_id: str, name: str, *, flush: bool = True) -> None:
        """Remove one file of a job when it exists, such as the output of an attempt that was discarded; without
        ``flush``, a crash may bring it back."""
        name = _blob_name(name)
        with self._job(job_id) as job_fd:
            if durable.entry(job_fd, name) is not None:
                durable.unlink(job_fd, name)
                if flush:
                    self._flush_directory(job_fd)

    def sizes(self, job_id: str) -> dict[str, int]:
        """The bytes of each of a job's regular files, by name."""
        with self._job(job_id) as job_fd:
            return _file_sizes(job_fd)

    def size(self, job_id: str) -> int:
        """Count the bytes of a job's regular files."""
        return sum(self.sizes(job_id).values())

    def hide(self, job_id: str) -> None:
        """Take a job out of sight in one rename, to ``.gone-<id>``; :meth:`flush` makes that durable."""
        with self._root() as root_fd:
            durable.rename(root_fd, job_id, f".gone-{job_id}")

    def set_aside(self, job_id: str) -> str:
        """Rename a second copy of a job to ``.copy-<id>``, which no start runs, and return that name; :meth:`flush`
        makes it durable."""
        name = f".copy-{job_id}"
        with self._root() as root_fd:
            durable.rename(root_fd, job_id, name)
        return name

    def flush(self) -> None:
        """Make the root's names durable: the jobs that appeared, were hidden or were set aside."""
        with self._root() as root_fd:
            self._flush_directory(root_fd)

    def retiring(self) -> dict[str, int]:
        """Each job hidden for removal whose files are still there, with their bytes."""
        found: dict[str, int] = {}
        with self._root() as root_fd:
            for name in sorted(os.listdir(root_fd)):
                hidden = _RETIRING.fullmatch(name)
                if hidden and durable.is_directory(durable.entry(root_fd, name)):
                    with _directory(root_fd, name, self.root / name) as job_fd:
                        found[hidden[1]] = sum(_file_sizes(job_fd).values())
        return found

    def discard(self, job_id: str) -> None:
        """Remove the files of a job :meth:`hide` hid, then flush the root."""
        with self._root() as root_fd:
            if durable.entry(root_fd, f".gone-{job_id}") is not None:
                durable.remove_tree(root_fd, f".gone-{job_id}")
                self._flush_directory(root_fd)

    def _load(self, root_fd: int, job_id: str) -> Job:
        """Read one job's record; refuse it, saying why in a few plain words, when it is not that job's whole record."""
        try:
            with _directory(root_fd, job_id, self.root / job_id) as job_fd:
                if durable.is_regular_file(durable.entry(job_fd, RECORD_TEMPORARY)):
                    durable.unlink(job_fd, RECORD_TEMPORARY)  # A rewrite cut short; the record it replaced is whole.
                    self._flush_directory(job_fd)
                fd = os.open(RECORD, _READ_FLAGS, dir_fd=job_fd)
                with os.fdopen(fd, "rb") as handle:
                    job = Job.model_validate_json(handle.read())
        except OSError as exc:
            raise JobRecordError(f"its {RECORD} cannot be opened: {exc.strerror or exc}") from exc
        except ValidationError as exc:
            raise JobRecordError(f"its {RECORD} is not a whole job record") from exc
        except JobNotFoundError as exc:
            raise JobRecordError("it went away while Voices read it") from exc
        if job.id != job_id:
            raise JobRecordError(f"its {RECORD} names another job")
        return job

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

    @contextmanager
    def _job(self, job_id: str) -> Iterator[int]:
        with self._root() as root_fd, _directory(root_fd, job_id, self.root / job_id) as job_fd:
            yield job_fd

    def _write(self, dir_fd: int, name: str, data: bytes) -> None:
        durable.write_file(dir_fd, name, data)
        durable.sync_file(dir_fd, name)

    def _flush_directory(self, dir_fd: int) -> None:
        durable.sync_directory(dir_fd)


@contextmanager
def _directory(parent_fd: int, name: str, path: Path) -> Iterator[int]:
    """Open one job's folder, never through a symlink."""
    try:
        fd = durable.open_directory(name, dir_fd=parent_fd)
    except FileNotFoundError:
        raise JobNotFoundError(f"Job folder {path} does not exist.") from None
    try:
        yield fd
    finally:
        os.close(fd)


def _file_sizes(folder_fd: int) -> dict[str, int]:
    entries = {name: durable.entry(folder_fd, name) for name in os.listdir(folder_fd)}
    return {
        name: entry.st_size for name, entry in entries.items() if entry is not None and durable.is_regular_file(entry)
    }


def _blob_name(name: str) -> str:
    """Accept only the plain file names a job writes, so a damaged record cannot name a path elsewhere."""
    if _BLOB_NAME.fullmatch(name) is None:
        raise JobRecordError(f"'{name}' is not the name of a job file.")
    return name


def encode(job: Job) -> bytes:
    """A job's record, exactly as the store writes it."""
    return job.model_dump_json(indent=2).encode("utf-8") + b"\n"
