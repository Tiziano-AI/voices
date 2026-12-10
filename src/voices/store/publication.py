"""The single crash-safe publication path for library and output mutations (see ``docs/publication.md``).

A mutation whose journal record could outgrow what recovery reads back is refused before its first effect. Each
mutation stages under hidden names derived from ``publication_id``, flushes, marks ``committing`` in
``<root>/.publications/``, then links or renames into place. Every publication and Studio/service start runs recovery
first, acting only on whole, validated records. Repeating an id with ``keep_receipt`` returns the recorded outcome
until :func:`forget` or :func:`release` drops it; a committed save whose target changed turns ``refused`` first so
every repeat gets that refusal and never replaces the newer voice.
"""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from voices.domain.contracts import OutputDraft, VoiceRecord, require_voice_id
from voices.domain.errors import (
    InvalidInputError,
    PublicationConflictError,
    PublicationRecoveryError,
    VoiceNotFoundError,
    VoicesError,
)
from voices.store import publication_library as library_steps
from voices.store import publication_render as render_steps
from voices.store.library_store import voice_directory
from voices.store.output_store import output_directory
from voices.store.publication_journal import (
    SETTLED,
    WIDEST_RENDER_STEM,
    Journal,
    JournalEntry,
    RenderEntry,
    State,
    VoiceEntry,
    existing_journal,
    locked_journal,
    new_publication_id,
    payload_digest,
    require_entry_fits,
    require_publication_id,
)

_GENERATION = re.compile(r"[0-9a-f]{64}")
Outcome = Literal["finished", "rolled_back", "refused"]

__all__ = [
    "Receipt",
    "RecoveredPublication",
    "RenderPublication",
    "Unfinished",
    "delete_voice",
    "forget",
    "forget_older",
    "new_publication_id",
    "publish_render",
    "publish_voice",
    "published",
    "receipt",
    "recover",
    "recover_each",
    "release",
]


@dataclass(frozen=True, slots=True)
class RenderPublication:
    """The published pair of one render."""

    wav_path: Path
    sidecar_path: Path


@dataclass(frozen=True, slots=True)
class RecoveredPublication:
    """What recovery did with one unfinished publication: finished it, undid it before it committed, or refused it
    (a save whose voice changed after it committed)."""

    publication_id: str
    kind: str
    outcome: Outcome


@dataclass(frozen=True, slots=True)
class Unfinished:
    """An unfinished publication recovery had to leave as it is: its record, and why, in words for a person."""

    record: Path
    text: str


@dataclass(frozen=True, slots=True)
class Receipt:
    """Where one publication stands in its root's journal, read without acting on it; a render names its pair."""

    state: State
    kind: str
    voice_id: str
    wav: str | None = None
    sidecar: str | None = None


@dataclass(frozen=True, slots=True)
class _Resolution:
    finished: bool
    refusal: VoicesError | None = None

    @property
    def outcome(self) -> Outcome:
        if self.finished:
            return "finished"
        return "rolled_back" if self.refusal is None else "refused"


def publish_render(
    out_dir: Path, draft: OutputDraft, wav: bytes, *, publication_id: str, keep_receipt: bool = False
) -> RenderPublication:
    """Publish one WAV and its schema-v2 sidecar under the next free name in ``<out_dir>/<voice_id>/``."""
    publication_id = require_publication_id(publication_id)
    directory = output_directory(out_dir, draft.voice_id)
    wav_sha256 = _sha256(wav)
    payload = payload_digest("render", draft=draft.model_dump(mode="json"), wav_sha256=wav_sha256)
    require_entry_fits(
        RenderEntry(
            publication_id=publication_id,
            state="staging",
            keep_receipt=keep_receipt,
            payload_sha256=payload,
            voice_id=draft.voice_id,
            draft=draft,
            wav_sha256=wav_sha256,
            wav=f"{WIDEST_RENDER_STEM}.wav",
            sidecar=f"{WIDEST_RENDER_STEM}.json",
        )
    )
    with locked_journal(directory.parent) as journal:
        entry = _settled(journal, publication_id, "render", payload)
        if entry is None:
            with render_steps.render_directory(journal, draft.voice_id) as directory_fd:
                entry = _run(
                    journal,
                    publication_id,
                    lambda: render_steps.begin(
                        journal,
                        directory_fd,
                        draft,
                        wav,
                        wav_sha256=wav_sha256,
                        publication_id=publication_id,
                        payload_sha256=payload,
                        keep_receipt=keep_receipt,
                    ),
                    lambda current: _resolve_render(journal, directory_fd, current),
                )
    if not isinstance(entry, RenderEntry):
        raise PublicationConflictError(f"Publication '{publication_id}' is not a render.")
    return RenderPublication(wav_path=directory / entry.wav, sidecar_path=directory / entry.sidecar)


def publish_voice(
    library: Path,
    record: VoiceRecord,
    reference_wav: bytes,
    *,
    overwrite: bool,
    publication_id: str,
    keep_receipt: bool = False,
) -> VoiceRecord:
    """Save one voice at ``<library>/<voice_id>/``: create it, or replace the saved one when ``overwrite`` is set."""
    voice_id = require_voice_id(record.id)
    publication_id = require_publication_id(publication_id)
    root = voice_directory(library, voice_id).parent
    wav_sha256 = _sha256(reference_wav)
    if record.reference_sha256 != wav_sha256:
        raise InvalidInputError(f"Voice '{voice_id}' record does not describe the reference audio it is saved with.")
    payload = payload_digest("voice", voice=record.model_dump(mode="json"), wav_sha256=wav_sha256, overwrite=overwrite)
    require_entry_fits(
        VoiceEntry(
            publication_id=publication_id,
            state="staging",
            keep_receipt=keep_receipt,
            payload_sha256=payload,
            voice_id=voice_id,
            voice=record,
            overwrite=overwrite,
        )
    )
    with locked_journal(root) as journal:
        if _settled(journal, publication_id, "voice", payload) is None:
            _run(
                journal,
                publication_id,
                lambda: library_steps.begin_save(
                    journal,
                    record,
                    reference_wav,
                    overwrite=overwrite,
                    publication_id=publication_id,
                    payload_sha256=payload,
                    keep_receipt=keep_receipt,
                ),
                lambda current: _recover_entry(journal, current),
            )
    return record


def delete_voice(
    library: Path, voice_id: str, *, generation: str, publication_id: str, keep_receipt: bool = False
) -> None:
    """Delete ``voice_id`` when its current generation matches ``generation``; raise on mismatch."""
    publication_id = require_publication_id(publication_id)
    directory = voice_directory(library, voice_id)
    if _GENERATION.fullmatch(generation) is None:
        raise InvalidInputError("A voice's generation is the 64 hexadecimal digits of its record's digest.")
    payload = payload_digest("delete", voice_id=voice_id, generation=generation)
    if not directory.parent.is_dir():
        raise VoiceNotFoundError(f"Voice '{voice_id}' not found.")
    with locked_journal(directory.parent) as journal:
        if _settled(journal, publication_id, "delete", payload) is None:
            _run(
                journal,
                publication_id,
                lambda: library_steps.begin_delete(
                    journal,
                    voice_id,
                    generation=generation,
                    publication_id=publication_id,
                    payload_sha256=payload,
                    keep_receipt=keep_receipt,
                ),
                lambda current: _recover_entry(journal, current),
            )


def recover(root: Path) -> list[RecoveredPublication]:
    """Finish or undo every unfinished publication in a library or output root; creates nothing.

    Raises :class:`PublicationRecoveryError` naming every publication it had to leave as it is.
    """
    recovered, left = recover_each(root)
    _refuse(left)
    return recovered


def recover_each(root: Path) -> tuple[list[RecoveredPublication], list[Unfinished]]:
    """Recover unfinished publications in ``root``, returning both resolved entries and ones left untouched."""
    with existing_journal(root.expanduser().resolve(strict=False)) as journal:
        return ([], []) if journal is None else _recover_all(journal)


def receipt(root: Path, publication_id: str) -> Receipt | None:
    """Read one publication's journal state without acting, or None when no entry exists."""
    publication_id = require_publication_id(publication_id)
    with existing_journal(root.expanduser().resolve(strict=False)) as journal:
        entry = None if journal is None else journal.read(publication_id)
    if entry is None:
        return None
    if isinstance(entry, RenderEntry):
        return Receipt(entry.state, entry.kind, entry.voice_id, wav=entry.wav, sidecar=entry.sidecar)
    return Receipt(entry.state, entry.kind, entry.voice_id)


def published(root: Path, publication_id: str) -> bool:
    """Settle ``publication_id`` if unfinished and return True only when it finished in place."""
    publication_id = require_publication_id(publication_id)
    with existing_journal(root.expanduser().resolve(strict=False)) as journal:
        entry = None if journal is None else journal.read(publication_id)
        return journal is not None and entry is not None and _recover_entry(journal, entry).finished


def forget(root: Path, publication_id: str) -> None:
    """Drop the receipt of a finished or refused publication once its caller has recorded the result or refusal."""
    publication_id = require_publication_id(publication_id)
    with existing_journal(root.expanduser().resolve(strict=False)) as journal:
        entry = None if journal is None else journal.read(publication_id)
        if journal is None or entry is None:
            return
        if entry.state not in SETTLED:
            raise PublicationRecoveryError(f"Publication '{publication_id}' is unfinished; recover it first.")
        _drop(journal, entry)


def forget_older(root: Path, stem: str, *, before: float) -> None:
    """Drop settled receipts under ``<stem>.…`` last written before ``before`` (epoch seconds)."""
    stem = require_publication_id(stem)
    with existing_journal(root.expanduser().resolve(strict=False)) as journal:
        if journal is None:
            return
        for publication_id in journal.publication_ids():
            if not publication_id.startswith(f"{stem}."):
                continue
            entry = journal.read(publication_id)
            if entry is not None and entry.state in SETTLED and journal.written(publication_id) < before:
                _drop(journal, entry)


def release(root: Path, stem: str) -> None:
    """Settle and drop every entry matching ``stem`` or ``<stem>.…`` when their owner goes."""
    stem = require_publication_id(stem)
    with existing_journal(root.expanduser().resolve(strict=False)) as journal:
        if journal is None:
            return
        for publication_id in journal.publication_ids():
            if publication_id != stem and not publication_id.startswith(f"{stem}."):
                continue
            entry = journal.read(publication_id)
            if entry is not None and entry.state not in SETTLED:
                _recover_entry(journal, entry)  # Finished as a done receipt, refused, or undone and gone.
            entry = journal.read(publication_id)
            if entry is not None:
                _drop(journal, entry)


def _drop(journal: Journal, entry: JournalEntry) -> None:
    """Remove a settled entry; a refused save's first removes the staged voice a stop may have left beside it."""
    if entry.state == "refused":
        _recover_entry(journal, entry)
    if journal.read(entry.publication_id) is not None:
        journal.remove(entry.publication_id)


def _settled(journal: Journal, publication_id: str, kind: str, payload_sha256: str) -> JournalEntry | None:
    """Return this publication when it already happened; raise its refusal when it was refused (its target changed
    after it committed), for as long as its record keeps it; otherwise clear the root's unfinished work first."""
    entry = journal.read(publication_id)
    if entry is not None:
        if entry.kind != kind or entry.payload_sha256 != payload_sha256:
            raise PublicationConflictError(
                f"Publication '{publication_id}' was already used for different content; nothing was changed."
            )
        resolution = _recover_entry(journal, entry)
        if resolution.finished:
            return entry
        if resolution.refusal is not None:
            raise resolution.refusal
    _recovered, left = _recover_all(journal)
    _refuse(left)
    return None


def _run(
    journal: Journal,
    publication_id: str,
    begin: Callable[[], JournalEntry],
    resolve: Callable[[JournalEntry], _Resolution],
) -> JournalEntry:
    """Stage and commit one publication, then finish it; a failure leaves the root exactly before or after."""
    try:
        entry = begin()
        resolution = resolve(entry)
    except PublicationRecoveryError:
        raise
    except Exception as error:
        return _salvage(journal, publication_id, resolve, error)
    if resolution.refusal is not None:
        raise resolution.refusal
    return entry


def _salvage(
    journal: Journal, publication_id: str, resolve: Callable[[JournalEntry], _Resolution], error: Exception
) -> JournalEntry:
    """Finish a publication that failed after committing, or undo one that failed before; then report the failure."""
    try:
        entry = journal.read(publication_id)
        resolution = None if entry is None else resolve(entry)
    except Exception as salvage_error:
        error.add_note(f"Publication '{publication_id}' stays recorded for recovery: {salvage_error}")
        raise error from None
    if resolution is not None and resolution.refusal is not None:
        raise resolution.refusal from error
    if entry is None or resolution is None or not resolution.finished:
        raise error
    return entry


def _recover_all(journal: Journal) -> tuple[list[RecoveredPublication], list[Unfinished]]:
    """Resolve every unfinished entry and clear what a stop left beside a refused one; return what it resolved and
    each entry it must leave as it is."""
    journal.remove_temporaries()
    recovered: list[RecoveredPublication] = []
    left: list[Unfinished] = []
    for publication_id in journal.publication_ids():
        try:
            entry = journal.read(publication_id)
            if entry is None or entry.state == "done":
                continue
            resolution = _recover_entry(journal, entry)
        except PublicationRecoveryError as exc:
            left.append(Unfinished(journal.entry_path(publication_id), str(exc)))
            continue
        if entry.state == "refused":
            continue  # Refused before: settled already, only a staged voice a stop left beside it was removed.
        recovered.append(RecoveredPublication(publication_id, entry.kind, resolution.outcome))
    return recovered, left


def _refuse(left: list[Unfinished]) -> None:
    """Refuse to go on past publications recovery left as they are, naming every one."""
    if left:
        raise PublicationRecoveryError("\n".join(item.text for item in left))


def _recover_entry(journal: Journal, entry: JournalEntry) -> _Resolution:
    """Finish a committed entry or undo an uncommitted one; a refused save gives its refusal again."""
    if entry.state == "done":
        return _Resolution(finished=True)
    if isinstance(entry, RenderEntry):
        with render_steps.existing_render_directory(journal, entry.voice_id) as directory_fd:
            return _resolve_render(journal, directory_fd, entry)
    if isinstance(entry, VoiceEntry):
        if entry.state == "staging":
            library_steps.roll_back_save(journal, entry)
            return _Resolution(finished=False)
        refusal = library_steps.finish_save(journal, entry)
        return _Resolution(finished=refusal is None, refusal=refusal)
    library_steps.finish_delete(journal, entry)  # A delete has no staging: it begins committed.
    return _Resolution(finished=True)


def _resolve_render(journal: Journal, directory_fd: int | None, entry: JournalEntry) -> _Resolution:
    """Finish or undo one render while its output directory's lock is held."""
    if not isinstance(entry, RenderEntry):
        raise PublicationConflictError(f"Publication '{entry.publication_id}' is not a render.")
    if entry.state == "staging":
        render_steps.roll_back(journal, directory_fd, entry)
        return _Resolution(finished=False)
    if entry.state == "committing":
        render_steps.finish(journal, directory_fd, entry)
    return _Resolution(finished=True)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
