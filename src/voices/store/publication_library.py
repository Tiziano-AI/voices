"""Library publication: a saved voice appears, is replaced or disappears in one rename, or not at all.

On disk, in the library root while its journal lock is held:

- Save: journal ``staging``; make ``.<id>.voice/`` and journal ``staging`` again with its identity; write and sync
  ``reference.wav``, ``reference.txt`` and ``voice.json`` in it; sync it and the root; journal ``committing``; when
  overwriting, rename the saved ``<voice_id>/`` to ``.<id>.retired``; rename ``.<id>.voice`` to ``<voice_id>``; sync;
  when a voice was replaced, journal ``cleaning``, remove ``.<id>.retired`` and sync; close the entry.
- Delete: read the voice at ``<voice_id>/`` through one descriptor and refuse unless it is the generation asked for;
  journal ``committing`` with that folder's identity; rename ``<voice_id>/`` to ``.<id>.deleted``; sync; journal
  ``cleaning``; remove ``.<id>.deleted``; sync; close the entry.

Between the two renames of an overwrite the id is briefly absent; a crash there is finished by recovery. A rename
that recovery finds already made is flushed again before the entry moves on, so an entry never says more than the
disk holds durably. Undoing a save removes its staged folder only when it is the folder this publication recorded,
holding nothing but the files a save writes, or, before that identity was recorded, an empty folder; anything else
is left alone and named.

A committed save whose ``<voice_id>`` holds another voice than the one it was told to replace (for a new voice, any
voice) is refused: journal ``refused`` first, so the refusal stands whatever happens next; remove ``.<id>.voice``;
sync; then the entry stays as the refusal's receipt, or goes when its caller asked for none. A refused entry is
never acted on again: every later attempt only removes a staged folder a stop left, and returns the same refusal.
"""

import errno
import json
import os
import stat

from voices.domain.contracts import VoiceRecord
from voices.domain.errors import (
    InvalidInputError,
    PublicationConflictError,
    PublicationRecoveryError,
    VoiceAlreadyExistsError,
    VoiceNotFoundError,
    VoicesError,
)
from voices.store import durable
from voices.store.library_store import REFERENCE_AUDIO_NAME, REFERENCE_TEXT_NAME, VOICE_METADATA_NAME, saved_record
from voices.store.publication_journal import DeleteEntry, Identity, Journal, JournalEntry, VoiceEntry

VOICE_DIRECTORY_MODE = 0o700
VOICE_ASSETS = frozenset((REFERENCE_AUDIO_NAME, REFERENCE_TEXT_NAME, VOICE_METADATA_NAME))


def staged_name(publication_id: str) -> str:
    """Name the hidden directory a save assembles its voice in."""
    return f".{publication_id}.voice"


def retired_name(publication_id: str) -> str:
    """Name the hidden directory an overwrite moves the replaced voice to."""
    return f".{publication_id}.retired"


def deleted_name(publication_id: str) -> str:
    """Name the hidden directory a delete moves the voice to before removing it."""
    return f".{publication_id}.deleted"


def metadata_bytes(record: VoiceRecord) -> bytes:
    """Serialize ``voice.json`` byte for byte as Voices has always written it."""
    return (json.dumps(record.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _require_saved_voice(info: os.stat_result | None, voice_id: str) -> None:
    """Refuse a voice path that is a symlink or not a directory."""
    if info is not None and stat.S_ISLNK(info.st_mode):
        raise InvalidInputError(f"Voice '{voice_id}' must not be a symlink.")
    if info is not None and not durable.is_directory(info):
        raise InvalidInputError(f"Voice '{voice_id}' path must be a directory.")


def _require_free(journal: Journal, publication_id: str, *names: str) -> None:
    """Refuse to begin when a name this publication would create is already taken."""
    if any(durable.entry(journal.root_fd, name) is not None for name in names):
        raise PublicationConflictError(f"Publication '{publication_id}' has leftover files; nothing was changed.")


def begin_save(
    journal: Journal,
    record: VoiceRecord,
    reference_wav: bytes,
    *,
    overwrite: bool,
    publication_id: str,
    payload_sha256: str,
    keep_receipt: bool,
) -> VoiceEntry:
    """Stage a complete voice durably and record the save as committing."""
    root = journal.root_fd
    current = durable.entry(root, record.id)
    _require_saved_voice(current, record.id)
    if current is not None and not overwrite:
        raise VoiceAlreadyExistsError(record.id)
    staged = staged_name(publication_id)
    _require_free(journal, publication_id, staged, retired_name(publication_id))
    entry = VoiceEntry(
        publication_id=publication_id,
        state="staging",
        keep_receipt=keep_receipt,
        payload_sha256=payload_sha256,
        voice_id=record.id,
        voice=record,
        overwrite=overwrite,
        replaced=None if current is None else Identity.of(current),
    )
    journal.write(entry)
    durable.make_directory(root, staged, VOICE_DIRECTORY_MODE)
    staged_info = durable.entry(root, staged)
    if staged_info is None:
        raise PublicationRecoveryError(f"Publication '{publication_id}' lost its staged voice while staging it.")
    entry = entry.model_copy(update={"staged": Identity.of(staged_info)})
    journal.write(entry)  # From here undoing it knows its own folder, whatever it holds.
    staged_fd = durable.open_directory(staged, dir_fd=root)
    try:
        if Identity.of(os.fstat(staged_fd)) != entry.staged:
            raise PublicationRecoveryError(f"Publication '{publication_id}' lost its staged voice while staging it.")
        assets = (
            (REFERENCE_AUDIO_NAME, reference_wav),
            (REFERENCE_TEXT_NAME, record.reference_text.encode("utf-8")),
            (VOICE_METADATA_NAME, metadata_bytes(record)),
        )
        for name, data in assets:
            durable.write_file(staged_fd, name, data)
            durable.sync_file(staged_fd, name)
        durable.sync_directory(staged_fd)
    finally:
        os.close(staged_fd)
    durable.sync_directory(root)
    entry = entry.model_copy(update={"state": "committing"})
    journal.write(entry)
    return entry


def finish_save(journal: Journal, entry: VoiceEntry) -> VoicesError | None:
    """Install the staged voice, or refuse the save when its target is no longer what it was told to replace.

    Returns the refusal when the save is refused, now or by an earlier attempt, and None once the voice is in place.
    """
    root, staged, retired = journal.root_fd, staged_name(entry.publication_id), retired_name(entry.publication_id)
    if entry.state == "refused":
        return _refused(journal, entry)
    if entry.state == "committing":
        staged_info = durable.entry(root, staged)
        if staged_info is not None:
            if not _is(staged_info, entry.staged):
                raise _unrecoverable(journal, entry, f"{staged} is not the voice it staged")
            target = durable.entry(root, entry.voice_id)
            replaced_held = target is not None and _is(target, entry.replaced)
            if target is not None and not replaced_held:
                if durable.entry(root, retired) is not None:
                    raise _unrecoverable(
                        journal,
                        entry,
                        f"{entry.voice_id} holds another entry while the voice it replaced waits in {retired} "
                        f"and its replacement in {staged}",
                    )
                _remove_staged(journal, entry, remove=False)  # Anything else in it is named before a change.
                entry = entry.model_copy(update={"state": "refused"})
                journal.write(entry)  # From here this id never replaces anything, whatever the disk does next.
                return _refused(journal, entry)
            if replaced_held:
                if durable.entry(root, retired) is not None:
                    raise _unrecoverable(journal, entry, f"{retired} is taken")
                durable.rename(root, entry.voice_id, retired)
            durable.rename(root, staged, entry.voice_id)
        elif not _is(durable.entry(root, entry.voice_id), entry.staged):
            raise _unrecoverable(journal, entry, f"neither {staged} nor {entry.voice_id} holds the voice it staged")
        durable.sync_directory(root)  # Also when an earlier attempt made the renames and its flush failed.
        if durable.entry(root, retired) is None:
            journal.complete(entry)
            return None
        entry = entry.model_copy(update={"state": "cleaning"})
        journal.write(entry)
    _clear(journal, entry, retired, entry.replaced)
    journal.complete(entry)
    return None


def _refused(journal: Journal, entry: VoiceEntry) -> VoicesError:
    """Remove a refused save's staged voice when it is still there, and drop its entry when its caller keeps no
    receipt; return its refusal. Nothing of it was published."""
    staged = staged_name(entry.publication_id)
    info = durable.entry(journal.root_fd, staged)
    if info is not None:
        if not _is(info, entry.staged):
            raise _unrecoverable(journal, entry, f"{staged} holds something it did not write")
        _remove_staged(journal, entry)
    if info is not None or not entry.keep_receipt:
        durable.sync_directory(journal.root_fd)  # Before its entry goes, also when an earlier flush failed.
    if not entry.keep_receipt:
        journal.remove(entry.publication_id)
    return _refusal(entry)


def _refusal(entry: VoiceEntry) -> VoicesError:
    """The refusal of a save whose target changed after it committed: a new voice's id was taken, or the voice an
    overwrite was told to replace was replaced or removed."""
    if not entry.overwrite:
        return VoiceAlreadyExistsError(entry.voice_id)
    return PublicationConflictError(
        f"Voice '{entry.voice_id}' changed while it was being saved, so nothing was saved, and this save will not be "
        "tried again. Check that voice before saving over it."
    )


def roll_back_save(journal: Journal, entry: VoiceEntry) -> None:
    """Remove what an uncommitted save staged; the library itself was never changed."""
    staged = staged_name(entry.publication_id)
    info = durable.entry(journal.root_fd, staged)
    if info is not None:
        if entry.staged is not None:
            if not _is(info, entry.staged):
                raise _unrecoverable(journal, entry, f"{staged} holds something it did not write")
            _remove_staged(journal, entry)
        else:  # Made before its identity was recorded: it is this save's only while it is still empty.
            if not durable.is_directory(info):
                raise _unrecoverable(journal, entry, f"{staged} holds something it did not write")
            try:
                durable.remove_directory(journal.root_fd, staged)
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
                raise _unrecoverable(journal, entry, f"{staged} holds something it did not write") from exc
        durable.sync_directory(journal.root_fd)
    journal.remove(entry.publication_id)


def _remove_staged(journal: Journal, entry: VoiceEntry, *, remove: bool = True) -> None:
    """Remove the staged folder this save recorded, which holds nothing but the files a save writes; refuse, naming
    it, when it is anything else. With ``remove`` False, only refuse."""
    staged = staged_name(entry.publication_id)
    fd = durable.open_directory(staged, dir_fd=journal.root_fd)
    try:
        children = sorted(os.listdir(fd))
        ours = all(name in VOICE_ASSETS and durable.is_regular_file(durable.entry(fd, name)) for name in children)
        if Identity.of(os.fstat(fd)) != entry.staged or not ours:
            raise _unrecoverable(journal, entry, f"{staged} holds something it did not write")
        if not remove:
            return
        for name in children:
            durable.unlink(fd, name)
    finally:
        os.close(fd)
    durable.remove_directory(journal.root_fd, staged)


def begin_delete(
    journal: Journal, voice_id: str, *, generation: str, publication_id: str, payload_sha256: str, keep_receipt: bool
) -> DeleteEntry:
    """Record the delete of the saved voice now at ``voice_id`` as committing, only while it is ``generation``: a
    voice saved again under that id since its caller read it is refused untouched."""
    current = durable.entry(journal.root_fd, voice_id)
    if current is not None and stat.S_ISLNK(current.st_mode):
        raise InvalidInputError(f"voice id '{voice_id}' must not be a symlink")
    if current is None or not durable.is_directory(current):
        raise VoiceNotFoundError(f"Voice '{voice_id}' not found.")
    _require_free(journal, publication_id, deleted_name(publication_id))
    held, found = _saved_generation(journal, voice_id)
    if found != generation:
        raise PublicationConflictError(
            f"Voice '{voice_id}' was saved again after it was read, so nothing was deleted. "
            "Look at it again before deleting it."
        )
    entry = DeleteEntry(
        publication_id=publication_id,
        state="committing",
        keep_receipt=keep_receipt,
        payload_sha256=payload_sha256,
        voice_id=voice_id,
        generation=generation,
        deleted=held,
    )
    journal.write(entry)
    return entry


def _saved_generation(journal: Journal, voice_id: str) -> tuple[Identity, str]:
    """The folder at ``voice_id`` and the generation of the voice it holds, both read through one descriptor."""
    try:
        fd = durable.open_directory(voice_id, dir_fd=journal.root_fd)
    except FileNotFoundError, NotADirectoryError:
        raise VoiceNotFoundError(f"Voice '{voice_id}' not found.") from None
    try:
        return Identity.of(os.fstat(fd)), saved_record(fd, voice_id).generation
    finally:
        os.close(fd)


def finish_delete(journal: Journal, entry: DeleteEntry) -> None:
    """Move the voice aside in one rename, then remove it; a voice that is not the one recorded is never touched."""
    root, deleted = journal.root_fd, deleted_name(entry.publication_id)
    if entry.state == "committing":
        if durable.entry(root, deleted) is None:
            if not _is(durable.entry(root, entry.voice_id), entry.deleted):
                journal.complete(entry)  # The voice it was asked to delete no longer holds that name.
                return
            durable.rename(root, entry.voice_id, deleted)
        durable.sync_directory(root)  # Also when an earlier attempt made the rename and its flush failed.
        entry = entry.model_copy(update={"state": "cleaning"})
        journal.write(entry)
    _clear(journal, entry, deleted, entry.deleted)
    journal.complete(entry)


def _clear(journal: Journal, entry: JournalEntry, name: str, identity: Identity | None) -> None:
    """Remove a hidden directory this publication moved aside, after checking it is that directory; one found gone
    already is flushed gone again, as its earlier removal's flush may have failed."""
    info = durable.entry(journal.root_fd, name)
    if info is not None:
        if not _is(info, identity):
            raise _unrecoverable(journal, entry, f"{name} is not the voice it moved aside")
        durable.remove_tree(journal.root_fd, name)
    durable.sync_directory(journal.root_fd)


def _is(info: os.stat_result | None, identity: Identity | None) -> bool:
    """Return whether an entry is the directory with this identity."""
    return durable.is_directory(info) and info is not None and identity == Identity.of(info)


def _unrecoverable(journal: Journal, entry: JournalEntry, reason: str) -> PublicationRecoveryError:
    """Describe library work that cannot be finished without touching what it did not write."""
    return PublicationRecoveryError(
        f"Unfinished {entry.kind} '{entry.publication_id}' of voice '{entry.voice_id}' in {journal.root} cannot be "
        f"finished: {reason}. Nothing was changed. Once that is resolved, the next save there or the next start "
        f"finishes it; its record is {journal.entry_path(entry.publication_id)}."
    )
