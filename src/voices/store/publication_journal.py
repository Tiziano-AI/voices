"""The journal that makes publications recoverable: one entry per unfinished publication, kept in the root it changes.

``<root>/.publications/`` holds a lock that serializes every publication in that root, plus one
``<publication_id>.json`` entry for each publication that has begun and not finished (or that finished and keeps a
receipt for its caller). Every reader skips hidden names, so neither the journal nor anything staged is visible.
"""

import fcntl
import os
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from voices.domain.contracts import VoiceRecord
from voices.domain.errors import InvalidInputError, PublicationRecoveryError
from voices.store import durable

JOURNAL_DIRECTORY = ".publications"
LOCK_NAME = ".lock"
ENTRY_SUFFIX = ".json"
TEMPORARY_SUFFIX = ".tmp"
MAX_PUBLICATION_ID_LENGTH = 120
_PUBLICATION_ID = re.compile(r"[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9_-]+)*")

# staging: names reserved, staged bytes not yet durable; undone by removing what was staged.
# committing: everything staged is durable; finished by linking or renaming into place.
# cleaning: published; only hidden leftovers (a replaced or deleted voice) remain to remove.
# done: published, kept as a receipt until its caller forgets it.
State = Literal["staging", "committing", "cleaning", "done"]


def require_publication_id(value: str) -> str:
    """Accept an id that can name hidden files: lowercase letters, digits, '-' and '_' in dot-separated parts."""
    if len(value) > MAX_PUBLICATION_ID_LENGTH or _PUBLICATION_ID.fullmatch(value) is None:
        raise InvalidInputError(
            f"Publication id '{value}' must be lowercase letters, digits, '-' or '_' in dot-separated parts, "
            f"at most {MAX_PUBLICATION_ID_LENGTH} characters."
        )
    return value


def new_publication_id() -> str:
    """Mint an id for a publication its caller will not repeat."""
    return uuid4().hex


class Identity(BaseModel):
    """The file-system object a name held, so recovery acts only on what its own publication made."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    device: int
    inode: int

    @classmethod
    def of(cls, info: os.stat_result) -> "Identity":
        """Identify the object an entry describes."""
        return cls(device=info.st_dev, inode=info.st_ino)


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    publication_id: str
    state: State
    keep_receipt: bool
    payload_sha256: str
    voice_id: str


class RenderEntry(_Entry):
    """A WAV and its sidecar linked into ``<outputs>/<voice_id>/`` under names reserved for this publication."""

    kind: Literal["render"] = "render"
    wav: str
    sidecar: str
    staged_wav: Identity | None = None
    staged_sidecar: Identity | None = None


class VoiceEntry(_Entry):
    """A voice installed at ``<library>/<voice_id>/``; ``replaced`` is the saved voice it overwrites, if any."""

    kind: Literal["voice"] = "voice"
    voice: VoiceRecord
    overwrite: bool
    replaced: Identity | None = None
    staged: Identity | None = None


class DeleteEntry(_Entry):
    """The saved voice at ``<library>/<voice_id>/`` removed: first renamed aside in one step, then cleared."""

    kind: Literal["delete"] = "delete"
    deleted: Identity


JournalEntry = RenderEntry | VoiceEntry | DeleteEntry
_ENTRY: TypeAdapter[JournalEntry] = TypeAdapter(
    Annotated[RenderEntry | VoiceEntry | DeleteEntry, Field(discriminator="kind")]
)


@dataclass(frozen=True, slots=True)
class Journal:
    """One root's journal, open and locked: no other publication changes this root while it is held."""

    root: Path
    root_fd: int
    fd: int

    def entry_path(self, publication_id: str) -> Path:
        """Name one entry's file for a person who has to look at it."""
        return self.root / JOURNAL_DIRECTORY / f"{publication_id}{ENTRY_SUFFIX}"

    def read(self, publication_id: str) -> JournalEntry | None:
        """Return one publication's entry, None when it has none; an unreadable entry fails closed."""
        name = f"{publication_id}{ENTRY_SUFFIX}"
        info = durable.entry(self.fd, name)
        if info is None:
            return None
        try:
            if not durable.is_regular_file(info):
                raise OSError(f"{name} is not a regular file")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=self.fd)
            with os.fdopen(fd, "rb") as handle:
                entry = _ENTRY.validate_json(handle.read())
        except (OSError, ValidationError) as exc:
            raise PublicationRecoveryError(
                f"Publication record {self.entry_path(publication_id)} cannot be read, so its work is left as it is: "
                f"{exc}"
            ) from exc
        if entry.publication_id != publication_id:
            raise PublicationRecoveryError(f"Publication record {self.entry_path(publication_id)} names another id.")
        return entry

    def write(self, entry: JournalEntry) -> None:
        """Replace one entry atomically and durably."""
        temporary = f".{entry.publication_id}{TEMPORARY_SUFFIX}"
        if durable.entry(self.fd, temporary) is not None:
            durable.unlink(self.fd, temporary)
        try:
            durable.write_file(self.fd, temporary, entry.model_dump_json(indent=2).encode("utf-8") + b"\n")
            durable.sync_file(self.fd, temporary)
            durable.rename(self.fd, temporary, f"{entry.publication_id}{ENTRY_SUFFIX}")
        except Exception:
            if durable.entry(self.fd, temporary) is not None:
                durable.unlink(self.fd, temporary)  # The entry it was replacing is still whole.
            raise
        durable.sync_directory(self.fd)

    def remove(self, publication_id: str) -> None:
        """Remove one entry durably."""
        durable.unlink(self.fd, f"{publication_id}{ENTRY_SUFFIX}")
        durable.sync_directory(self.fd)

    def complete(self, entry: JournalEntry) -> None:
        """Close a published entry: keep it as a receipt when its caller asked for one, otherwise remove it."""
        if entry.keep_receipt:
            self.write(entry.model_copy(update={"state": "done"}))
        else:
            self.remove(entry.publication_id)

    def publication_ids(self) -> list[str]:
        """List every publication with an entry, oldest name first; names that are not entries are left alone."""
        names = sorted(os.listdir(self.fd))
        return [name.removesuffix(ENTRY_SUFFIX) for name in names if _entry_name(name, ENTRY_SUFFIX, hidden=False)]

    def remove_temporaries(self) -> None:
        """Remove entry rewrites a crash interrupted; the entry they were replacing is still whole."""
        names = [name for name in sorted(os.listdir(self.fd)) if _entry_name(name, TEMPORARY_SUFFIX, hidden=True)]
        for name in names:
            if durable.is_regular_file(durable.entry(self.fd, name)):
                durable.unlink(self.fd, name)
        if names:
            durable.sync_directory(self.fd)


def _entry_name(name: str, suffix: str, *, hidden: bool) -> bool:
    """Return whether a journal file name is one this journal writes."""
    if not name.endswith(suffix) or name.startswith(".") != hidden:
        return False
    publication_id = name.removeprefix(".").removesuffix(suffix) if hidden else name.removesuffix(suffix)
    return len(publication_id) <= MAX_PUBLICATION_ID_LENGTH and _PUBLICATION_ID.fullmatch(publication_id) is not None


@contextmanager
def locked_journal(root: Path) -> Iterator[Journal]:
    """Create the root and its journal when missing, then hold the journal's lock."""
    durable.make_directories(root)
    with ExitStack() as stack:
        journal = _open(stack, root, create=True)
        if journal is None:
            raise PublicationRecoveryError(f"Publication journal in {root} could not be created.")
        yield journal


@contextmanager
def existing_journal(root: Path) -> Iterator[Journal | None]:
    """Hold an existing root's journal lock, or yield None when the root has no journal; creates nothing."""
    with ExitStack() as stack:
        yield _open(stack, root, create=False)


def _open(stack: ExitStack, root: Path, *, create: bool) -> Journal | None:
    """Open the root and its journal and take the lock, closing everything when ``stack`` closes."""
    try:
        root_fd = durable.open_directory(root)
    except FileNotFoundError:
        if create:
            raise
        return None
    except OSError as exc:
        raise InvalidInputError(f"{root} must be a real directory, not a symlink or a file.") from exc
    stack.callback(os.close, root_fd)
    info = durable.entry(root_fd, JOURNAL_DIRECTORY)
    if info is None:
        if not create:
            return None
        try:
            durable.make_directory(root_fd, JOURNAL_DIRECTORY, 0o700)
            durable.sync_directory(root_fd)
        except FileExistsError:
            pass  # Another writer made it at the same moment; it is checked like any existing one below.
    elif not durable.is_directory(info):
        raise PublicationRecoveryError(f"{root / JOURNAL_DIRECTORY} must be the directory Voices keeps its journal in.")
    journal_fd = durable.open_directory(JOURNAL_DIRECTORY, dir_fd=root_fd)
    stack.callback(os.close, journal_fd)
    lock_fd = durable.open_lock(journal_fd, LOCK_NAME)
    stack.callback(os.close, lock_fd)  # Closing the descriptor releases the lock.
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    return Journal(root=root, root_fd=root_fd, fd=journal_fd)
