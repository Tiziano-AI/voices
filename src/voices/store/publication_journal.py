"""The journal that makes publications recoverable: one entry per unfinished publication, kept in the root it changes.

``<root>/.publications/`` holds a lock that serializes every publication in that root, plus one
``<publication_id>.json`` entry for each publication that has begun and not finished (or that finished, or was
refused, and keeps a receipt for its caller). Every reader skips hidden names, so neither the journal nor anything
staged is visible.

An entry is at most ``MAX_ENTRY_BYTES``; a publication whose entry could outgrow that in any later state is refused
before its first effect (:func:`require_entry_fits`). An entry is read back only whole and consistent: every name it
gives is one name in its root or folder (a voice id, a render's canonical pair), its fields agree with each other and
with its kind (a voice saved under its own id, the digest of what it publishes recomputed from what it records, the
identities its state needs), so recovery never acts on a name or object a damaged or changed entry points to. An
entry that fails is left as it is and named.
"""

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator, model_validator

from voices.domain.contracts import OUTPUT_ARTIFACT_NAME_PATTERN, VOICE_ID_PATTERN, OutputDraft, VoiceRecord
from voices.domain.errors import InvalidInputError, PublicationRecoveryError
from voices.store import durable

JOURNAL_DIRECTORY = ".publications"
LOCK_NAME = ".lock"
ENTRY_SUFFIX = ".json"
TEMPORARY_SUFFIX = ".tmp"
MAX_PUBLICATION_ID_LENGTH = 120
MAX_ENTRY_BYTES = 1024 * 1024
_PUBLICATION_ID = re.compile(r"[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9_-]+)*")
_SHA256 = re.compile(r"[0-9a-f]{64}")

# staging: names reserved, staged bytes not yet durable; undone by removing what was staged.
# committing: everything staged is durable; finished by linking or renaming into place.
# cleaning: published; only hidden leftovers (a replaced or deleted voice) remain to remove.
# done: published, kept as a receipt until its caller forgets it.
# refused: a save undone because the voice it was to replace changed: nothing of it was published, and its id answers
#   every repeat with that refusal and never begins again. Kept like done; only its staged voice may remain to remove.
State = Literal["staging", "committing", "cleaning", "done", "refused"]
SETTLED: frozenset[State] = frozenset(("done", "refused"))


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


def payload_digest(kind: str, **parts: object) -> str:
    """Digest what a publication publishes, so a repeated id is recognized as the same publication or refused."""
    document = json.dumps({"kind": kind, **parts}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


class Identity(BaseModel):
    """The file-system object a name held, so recovery acts only on what its own publication made."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    device: int = Field(ge=0)
    inode: int = Field(ge=0)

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

    @field_validator("publication_id")
    @classmethod
    def _one_publication_id(cls, value: str) -> str:
        if len(value) > MAX_PUBLICATION_ID_LENGTH or _PUBLICATION_ID.fullmatch(value) is None:
            raise ValueError("is not a publication id")
        return value

    @field_validator("payload_sha256")
    @classmethod
    def _one_digest(cls, value: str) -> str:
        if _SHA256.fullmatch(value) is None:
            raise ValueError("is not a SHA-256 digest")
        return value

    @field_validator("voice_id")
    @classmethod
    def _one_voice_id(cls, value: str) -> str:
        if VOICE_ID_PATTERN.fullmatch(value) is None:
            raise ValueError("is not one voice id")
        return value


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


class RenderEntry(_Entry):
    """A WAV and its sidecar linked into ``<outputs>/<voice_id>/`` under names reserved for this publication.

    ``draft`` and ``wav_sha256`` are what it publishes; the staged identities are recorded once the staged files
    exist, before any byte is written into them.
    """

    kind: Literal["render"] = "render"
    draft: OutputDraft
    wav_sha256: str
    wav: str
    sidecar: str
    staged_wav: Identity | None = None
    staged_sidecar: Identity | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        stem = self.wav.removesuffix(".wav")
        _require(OUTPUT_ARTIFACT_NAME_PATTERN.fullmatch(self.wav) is not None, "wav is not a render's WAV name")
        _require(self.wav.endswith(".wav") and self.sidecar == f"{stem}.json", "sidecar does not pair with wav")
        _require(self.draft.voice_id == self.voice_id, "voice_id is not the voice its draft speaks")
        _require(_SHA256.fullmatch(self.wav_sha256) is not None, "wav_sha256 is not a SHA-256 digest")
        payload = payload_digest("render", draft=self.draft.model_dump(mode="json"), wav_sha256=self.wav_sha256)
        _require(payload == self.payload_sha256, "payload_sha256 does not match what it publishes")
        _require(self.state not in ("cleaning", "refused"), "a render is never cleaning or refused")
        staged = (self.staged_wav, self.staged_sidecar)
        _require(staged.count(None) in ((0, 2) if self.state == "staging" else (0,)), "staged identities missing")
        _require(self.staged_wav is None or self.staged_wav != self.staged_sidecar, "staged files are one file")
        return self


class VoiceEntry(_Entry):
    """A voice installed at ``<library>/<voice_id>/``; ``replaced`` is the saved voice it overwrites, if any.

    ``staged`` is recorded once the staged folder exists, before anything is written into it.
    """

    kind: Literal["voice"] = "voice"
    voice: VoiceRecord
    overwrite: bool
    replaced: Identity | None = None
    staged: Identity | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _require(self.voice.id == self.voice_id, "voice_id is not the id of the voice it saves")
        payload = payload_digest(
            "voice",
            voice=self.voice.model_dump(mode="json"),
            wav_sha256=self.voice.reference_sha256,
            overwrite=self.overwrite,
        )
        _require(payload == self.payload_sha256, "payload_sha256 does not match what it publishes")
        _require(self.overwrite or self.replaced is None, "a save that does not overwrite replaces nothing")
        _require(self.state == "staging" or self.staged is not None, "the staged voice's identity is missing")
        _require(self.staged is None or self.staged != self.replaced, "the staged voice is the one it replaces")
        return self


class DeleteEntry(_Entry):
    """The saved voice at ``<library>/<voice_id>/`` removed: first renamed aside in one step, then cleared.

    ``generation`` is the saved voice it was asked to delete (``VoiceRecord.generation``), the one ``deleted`` held.
    """

    kind: Literal["delete"] = "delete"
    generation: str
    deleted: Identity

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _require(self.state not in ("staging", "refused"), "a delete never stages and is never refused")
        _require(_SHA256.fullmatch(self.generation) is not None, "generation is not a SHA-256 digest")
        payload = payload_digest("delete", voice_id=self.voice_id, generation=self.generation)
        _require(payload == self.payload_sha256, "payload_sha256 mismatch")
        return self


JournalEntry = RenderEntry | VoiceEntry | DeleteEntry
_ENTRY: TypeAdapter[JournalEntry] = TypeAdapter(
    Annotated[RenderEntry | VoiceEntry | DeleteEntry, Field(discriminator="kind")]
)
_WIDEST_IDENTITY = Identity(device=2**64 - 1, inode=2**64 - 1)
_OTHER_WIDEST_IDENTITY = Identity(device=2**64 - 1, inode=2**64 - 2)
# The longest name a render reserves: a timestamp, the longest slug and a collision suffix no folder reaches.
WIDEST_RENDER_STEM = f"20000101T000000Z__{'a' * 40}-{'9' * 19}"
TOO_LARGE = (
    "This save is too large for Voices to keep a record of it: that record would take {size:,} bytes, past the "
    "{limit:,} Voices reads back. Shorten its name or its text, then try again. Nothing was saved."
)


def encode_entry(entry: JournalEntry) -> bytes:
    """One entry exactly as the journal writes it."""
    return entry.model_dump_json(indent=2).encode("utf-8") + b"\n"


def require_entry_fits(entry: JournalEntry) -> None:
    """Refuse, with :class:`InvalidInputError` and before anything is written, a publication whose record could
    outgrow what :meth:`Journal.read` reads back: measured in its widest form, in its longest state with every
    identity its later states record at its widest, so no later write can make it unreadable."""
    widest: dict[str, object] = {"state": "committing"}
    if isinstance(entry, RenderEntry):
        widest |= {"staged_wav": _WIDEST_IDENTITY, "staged_sidecar": _OTHER_WIDEST_IDENTITY}
    elif isinstance(entry, VoiceEntry):
        widest |= {"staged": _WIDEST_IDENTITY, "replaced": _OTHER_WIDEST_IDENTITY if entry.overwrite else None}
    _require_size(len(encode_entry(entry.model_copy(update=widest))))


def _require_size(size: int) -> None:
    if size > MAX_ENTRY_BYTES:
        raise InvalidInputError(TOO_LARGE.format(size=size, limit=MAX_ENTRY_BYTES))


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
        """Return one publication's entry, None when it has none; an unreadable or inconsistent entry fails closed."""
        name = f"{publication_id}{ENTRY_SUFFIX}"
        info = durable.entry(self.fd, name)
        if info is None:
            return None
        try:
            if not durable.is_regular_file(info):
                raise OSError(f"{name} is not a regular file")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=self.fd)
            with os.fdopen(fd, "rb") as handle:
                data = handle.read(MAX_ENTRY_BYTES + 1)
            if len(data) > MAX_ENTRY_BYTES:
                raise OSError(f"{name} is larger than any record Voices writes")
            entry = _ENTRY.validate_json(data)
            if entry.publication_id != publication_id:
                raise OSError(f"{name} names another publication")
        except (OSError, ValidationError) as exc:
            raise PublicationRecoveryError(
                f"Voices cannot use {self.entry_path(publication_id)}, the record of an unfinished save, so it left "
                f"that save as it is ({_reason(exc)}). Look at that record; saves there carry on once it reads "
                "whole or is gone."
            ) from exc
        return entry

    def write(self, entry: JournalEntry) -> None:
        """Replace one entry atomically and durably."""
        data = encode_entry(entry)
        _require_size(len(data))  # Never write an entry this journal would refuse to read back.
        temporary = f".{entry.publication_id}{TEMPORARY_SUFFIX}"
        if durable.entry(self.fd, temporary) is not None:
            durable.unlink(self.fd, temporary)
        try:
            durable.write_file(self.fd, temporary, data)
            durable.sync_file(self.fd, temporary)
            durable.rename(self.fd, temporary, f"{entry.publication_id}{ENTRY_SUFFIX}")
        except Exception:
            if durable.entry(self.fd, temporary) is not None:
                durable.unlink(self.fd, temporary)  # The entry it was replacing is still whole.
            raise
        durable.sync_directory(self.fd)

    def written(self, publication_id: str) -> float:
        """When one entry was last written, in seconds since the epoch; 0.0 when it has none."""
        info = durable.entry(self.fd, f"{publication_id}{ENTRY_SUFFIX}")
        return 0.0 if info is None else info.st_mtime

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


def _reason(error: OSError | ValidationError) -> str:
    """Say in a few words why an entry cannot be used: the first field it fails on, or the disk's own reason."""
    if isinstance(error, ValidationError):
        first = error.errors(include_url=False)[0]
        where = ".".join(str(part) for part in first["loc"]) or "the record"
        return f"{where}: {first['msg']}"
    return error.strerror or str(error)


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
