"""Render publication: a WAV and its sidecar appear under names reserved for them, together, or not at all.

On disk, in ``<outputs>/<voice_id>/`` while the root's journal lock and the directory's ``.render.lock`` are held:
reserve ``<timestamp>__<slug>[-N].{wav,json}``; journal ``staging``; create ``.<id>.wav`` and ``.<id>.json`` empty
and journal ``staging`` again with their identities; write and sync their bytes; sync the directory and the outputs
root, so the folder the pair lands in is durable too; journal ``committing``; link the WAV, then the sidecar, to their
names (a link never replaces); sync; unlink the staged names; sync; close the entry. Readers list sidecars, so the
pair appears when the sidecar does.

Undoing a render removes a staged name only when it holds the file this publication recorded there, or, before
that identity was recorded, an empty file (removing it loses nothing); anything else is left alone and named.
"""

import fcntl
import json
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager

from voices.domain.contracts import OutputDraft, OutputRecord
from voices.domain.errors import InvalidInputError, PublicationConflictError, PublicationRecoveryError
from voices.store import durable
from voices.store.publication_journal import Identity, Journal, RenderEntry
from voices.util.slug import slugify
from voices.util.timestamps import utc_now_compact

RENDER_LOCK_NAME = ".render.lock"
OUTPUT_DIRECTORY_MODE = 0o777


def staged_names(publication_id: str) -> tuple[str, str]:
    """Name the hidden WAV and sidecar one publication stages beside their final names."""
    return f".{publication_id}.wav", f".{publication_id}.json"


@contextmanager
def render_directory(journal: Journal, voice_id: str) -> Iterator[int]:
    """Create the voice's output directory when missing and hold its render lock."""
    info = durable.entry(journal.root_fd, voice_id)
    if info is None:
        durable.make_directory(journal.root_fd, voice_id, OUTPUT_DIRECTORY_MODE)
    elif not durable.is_directory(info):
        raise InvalidInputError(f"output voice id '{voice_id}' path must be a directory")
    with ExitStack() as stack:
        yield _locked_directory(stack, journal, voice_id)


@contextmanager
def existing_render_directory(journal: Journal, voice_id: str) -> Iterator[int | None]:
    """Hold an existing output directory's render lock for recovery, or yield None when it is gone."""
    info = durable.entry(journal.root_fd, voice_id)
    if info is not None and not durable.is_directory(info):
        raise PublicationRecoveryError(f"{journal.root / voice_id} is no longer a directory; nothing was changed.")
    with ExitStack() as stack:
        yield None if info is None else _locked_directory(stack, journal, voice_id)


def _locked_directory(stack: ExitStack, journal: Journal, voice_id: str) -> int:
    """Open one output directory and take the per-voice lock older Voices versions also take."""
    directory_fd = durable.open_directory(voice_id, dir_fd=journal.root_fd)
    stack.callback(os.close, directory_fd)
    try:
        lock_fd = durable.open_lock(directory_fd, RENDER_LOCK_NAME)
    except OSError as exc:
        if durable.entry(directory_fd, RENDER_LOCK_NAME) is not None:
            raise InvalidInputError("Output lock file must not be a symlink.") from exc
        raise
    stack.callback(os.close, lock_fd)  # Closing the descriptor releases the lock.
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    return directory_fd


def _occupied(directory_fd: int, name: str) -> bool:
    """Return whether a public render name is taken, refusing a symlink there."""
    info = durable.entry(directory_fd, name)
    if info is not None and stat.S_ISLNK(info.st_mode):
        raise InvalidInputError("Output artifact path must not be a symlink.")
    return info is not None


def _reserve(directory_fd: int, text: str) -> tuple[str, str]:
    """Reserve the next free ``<timestamp>__<slug>[-N]`` pair; an orphan of either half is a collision."""
    slug = slugify(text, max_length=40)
    timestamp = utc_now_compact()
    base = f"{timestamp}__{slug}" if slug else timestamp
    stem, suffix = base, 1
    while _occupied(directory_fd, f"{stem}.wav") or _occupied(directory_fd, f"{stem}.json"):
        suffix += 1
        stem = f"{base}-{suffix}"
    return f"{stem}.wav", f"{stem}.json"


def sidecar_bytes(draft: OutputDraft, wav_name: str) -> bytes:
    """Serialize the schema-v2 sidecar that names its WAV, byte for byte as Voices has always written it."""
    record = OutputRecord(
        schema_version=2,
        voice_id=draft.voice_id,
        created_at=draft.created_at,
        language=draft.language,
        base_model_id=draft.base_model_id,
        base_model_revision=draft.base_model_revision,
        runtime=draft.runtime,
        text=draft.text,
        output_audio=wav_name,
        reference_voice_id=draft.reference_voice_id,
        reference_sha256=draft.reference_sha256,
        reference_text_sha256=draft.reference_text_sha256,
    )
    return (json.dumps(record.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def begin(
    journal: Journal,
    directory_fd: int,
    draft: OutputDraft,
    wav: bytes,
    *,
    wav_sha256: str,
    publication_id: str,
    payload_sha256: str,
    keep_receipt: bool,
) -> RenderEntry:
    """Reserve names, stage both files durably and record the publication as committing."""
    wav_name, sidecar_name = _reserve(directory_fd, draft.text)
    staged_wav, staged_sidecar = staged_names(publication_id)
    if any(durable.entry(directory_fd, name) is not None for name in (staged_wav, staged_sidecar)):
        raise PublicationConflictError(f"Publication '{publication_id}' has leftover staged files; nothing was saved.")
    entry = RenderEntry(
        publication_id=publication_id,
        state="staging",
        keep_receipt=keep_receipt,
        payload_sha256=payload_sha256,
        voice_id=draft.voice_id,
        draft=draft,
        wav_sha256=wav_sha256,
        wav=wav_name,
        sidecar=sidecar_name,
    )
    journal.write(entry)
    for name in (staged_wav, staged_sidecar):
        durable.write_file(directory_fd, name, b"")
    wav_info, sidecar_info = (durable.entry(directory_fd, name) for name in (staged_wav, staged_sidecar))
    if wav_info is None or sidecar_info is None:
        raise PublicationRecoveryError(f"Publication '{publication_id}' lost its staged files while staging them.")
    wav_identity, sidecar_identity = Identity.of(wav_info), Identity.of(sidecar_info)
    entry = entry.model_copy(update={"staged_wav": wav_identity, "staged_sidecar": sidecar_identity})
    journal.write(entry)  # From here undoing it knows its own files, whatever their bytes.
    for name, data, identity in (
        (staged_wav, wav, wav_identity),
        (staged_sidecar, sidecar_bytes(draft, wav_name), sidecar_identity),
    ):
        durable.fill_file(directory_fd, name, data, device=identity.device, inode=identity.inode)
        durable.sync_file(directory_fd, name)
    durable.sync_directory(directory_fd)
    durable.sync_directory(journal.root_fd)  # The voice's folder, made now or by an attempt whose flush failed.
    entry = entry.model_copy(update={"state": "committing"})
    journal.write(entry)
    return entry


def finish(journal: Journal, directory_fd: int | None, entry: RenderEntry) -> None:
    """Link the staged pair into place (or confirm it already is), then remove the staged names."""
    if directory_fd is None or entry.staged_wav is None or entry.staged_sidecar is None:
        raise _unrecoverable(journal, entry, f"its output folder {journal.root / entry.voice_id} is missing")
    staged_wav, staged_sidecar = staged_names(entry.publication_id)
    pairs = ((staged_wav, entry.wav, entry.staged_wav), (staged_sidecar, entry.sidecar, entry.staged_sidecar))
    for staged, final, identity in pairs:
        final_info = durable.entry(directory_fd, final)
        if final_info is not None:
            if durable.is_regular_file(final_info) and Identity.of(final_info) == identity:
                continue
            raise _unrecoverable(journal, entry, f"{final} is taken by a file this publication did not write")
        staged_info = durable.entry(directory_fd, staged)
        if staged_info is None or not durable.is_regular_file(staged_info) or Identity.of(staged_info) != identity:
            raise _unrecoverable(journal, entry, f"its staged copy {staged} of {final} is missing")
        durable.link(directory_fd, staged, final)
    durable.sync_directory(directory_fd)
    leftovers = [staged for staged, _final, identity in pairs if _holds(directory_fd, staged, identity)]
    for staged in leftovers:
        durable.unlink(directory_fd, staged)
    if leftovers:
        durable.sync_directory(directory_fd)
    journal.complete(entry)


def roll_back(journal: Journal, directory_fd: int | None, entry: RenderEntry) -> None:
    """Remove what an uncommitted render staged; its final names were never linked."""
    if directory_fd is not None:
        names = staged_names(entry.publication_id)
        present = [
            (name, info, identity)
            for name, identity in zip(names, (entry.staged_wav, entry.staged_sidecar), strict=True)
            if (info := durable.entry(directory_fd, name)) is not None
        ]
        for name, info, identity in present:
            if not _staged_by_it(info, identity):
                raise _unrecoverable(journal, entry, f"its staged name {name} holds something it did not write")
        for name, _info, _identity in present:
            durable.unlink(directory_fd, name)
        if present:
            durable.sync_directory(directory_fd)
    journal.remove(entry.publication_id)


def _staged_by_it(info: os.stat_result, identity: Identity | None) -> bool:
    """Whether a staged name holds this publication's file: the one it recorded, or, before it recorded one, an
    empty file, which it creates before recording and fills only after."""
    if not durable.is_regular_file(info):
        return False
    return Identity.of(info) == identity if identity is not None else info.st_size == 0


def _holds(directory_fd: int, name: str, identity: Identity) -> bool:
    """Return whether a name still holds the file this publication staged there."""
    info = durable.entry(directory_fd, name)
    return info is not None and Identity.of(info) == identity


def _unrecoverable(journal: Journal, entry: RenderEntry, reason: str) -> PublicationRecoveryError:
    """Describe a render that cannot be finished without touching what it did not write."""
    return PublicationRecoveryError(
        f"Unfinished render '{entry.publication_id}' for voice '{entry.voice_id}' cannot be finished: {reason}. "
        "Nothing was changed. Once that is resolved, the next save in that folder or the next start finishes it; "
        f"its record is {journal.entry_path(entry.publication_id)}."
    )
