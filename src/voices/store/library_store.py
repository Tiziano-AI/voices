"""Canonical reader of saved voices; every write goes through ``voices.store.publication``."""

import hashlib
import io
import json
import os
import stat
import wave
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import numpy as np
from pydantic import TypeAdapter, ValidationError

from voices.domain.contracts import VoiceDraft, VoiceRecord, VoiceSaveOutcome, require_voice_id
from voices.domain.errors import (
    InvalidInputError,
    InvalidVoiceEntryError,
    LibraryIntegrityError,
    VoiceAlreadyExistsError,
    VoiceNotFoundError,
)

REFERENCE_AUDIO_NAME = "reference.wav"
REFERENCE_TEXT_NAME = "reference.txt"
VOICE_METADATA_NAME = "voice.json"
JSON_OBJECT_ADAPTER = TypeAdapter(dict[str, object])


@dataclass(frozen=True, slots=True)
class VoiceSnapshot:
    """One operation-owned, coherent reference captured before runtime admission."""

    record: VoiceRecord
    reference_audio: bytes

    @property
    def reference_text(self) -> str:
        """Return the validated transcript from this same capture."""
        return self.record.reference_text

    @property
    def reference_text_sha256(self) -> str:
        """Identify the transcript paired with these WAV bytes."""
        return self.record.reference_text_sha256


def encode_wav(audio_data: np.ndarray, sample_rate: int) -> bytes:
    """Encode mono float32 audio as 16-bit PCM WAV bytes."""
    clamped = np.clip(audio_data, -1.0, 1.0)
    pcm = (clamped * 32767).astype(np.int16)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm.tobytes())
    return buffer.getvalue()


def write_wav(path: Path, audio_data: np.ndarray, sample_rate: int) -> None:
    """Write mono float32 audio as 16-bit PCM WAV to a scratch path outside the library and outputs."""
    path.write_bytes(encode_wav(audio_data, sample_rate))


def _read_json(data: bytes, voice_id: str) -> dict[str, object]:
    """Load a JSON object from disk."""
    try:
        payload_object: object = json.loads(data)
    except json.JSONDecodeError as exc:
        raise InvalidVoiceEntryError(f"Voice '{voice_id}' contains malformed JSON: {exc}") from exc
    try:
        return JSON_OBJECT_ADAPTER.validate_python(payload_object)
    except ValidationError as exc:
        raise InvalidVoiceEntryError(f"Voice '{voice_id}' does not contain a JSON object.") from exc


def _directory_within_root(root: Path, voice_id: str, *, label: str) -> Path:
    """Resolve one validated voice-owned directory under a canonical root."""
    validated_voice_id = require_voice_id(voice_id)
    resolved_root = root.resolve(strict=False)
    candidate = resolved_root / validated_voice_id
    if candidate.parent != resolved_root:
        raise InvalidInputError(f"{label} '{voice_id}' resolves outside the root")
    if candidate.is_symlink():
        raise InvalidInputError(f"{label} '{voice_id}' must not be a symlink")
    return candidate


def voice_directory(library: Path, voice_id: str) -> Path:
    """Resolve the directory that owns one voice id, under the canonical library root."""
    return _directory_within_root(library, voice_id, label="voice id")


def finalize_voice_record(voice_draft: VoiceDraft, reference_wav: bytes) -> VoiceRecord:
    """Build the persisted record of a voice once its reference WAV bytes, and so their digest, are known."""
    return VoiceRecord(
        schema_version=2,
        id=voice_draft.id,
        name=voice_draft.name,
        created_at=voice_draft.created_at,
        language=voice_draft.language,
        base_model_id=voice_draft.base_model_id,
        reference_text=voice_draft.reference_text,
        reference_sha256=hashlib.sha256(reference_wav).hexdigest(),
        source=voice_draft.source,
    )


def voice_exists(library: Path, voice_id: str) -> bool:
    """Return whether the requested voice directory already exists."""
    directory = voice_directory(library, voice_id)
    if directory.exists() and not directory.is_dir():
        raise InvalidInputError(f"Voice '{voice_id}' path must be a directory.")
    return directory.is_dir()


def voice_save_outcome(library: Path, voice_id: str, *, overwrite: bool) -> VoiceSaveOutcome:
    """Say what saving this id would do now: create it, replace the saved voice, or be refused.

    This is the one rule every save applies before any generation, and every dry run reports.
    """
    if not voice_exists(library, voice_id):
        return "create"
    return "replace" if overwrite else "refuse"


def require_voice_save(library: Path, voice_id: str, *, overwrite: bool) -> None:
    """Refuse a save of an existing voice unless overwrite is set."""
    if voice_save_outcome(library, voice_id, overwrite=overwrite) == "refuse":
        raise VoiceAlreadyExistsError(voice_id)


def load_voice_record(library: Path, voice_id: str) -> VoiceRecord:
    """Load and fully validate one saved voice."""
    return load_voice_snapshot(library, voice_id).record


def _open_voice_asset(directory_fd: int, name: str, voice_id: str) -> BinaryIO:
    """Open a regular asset relative to the captured directory, never following links."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except OSError as exc:
        raise InvalidVoiceEntryError(
            f"Voice '{voice_id}' {name} must be a readable regular file, not a symlink; "
            "the reference may have changed during capture."
        ) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise InvalidVoiceEntryError(f"Voice '{voice_id}' {name} must be a regular file.")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def saved_record(directory_fd: int, voice_id: str) -> VoiceRecord:
    """Read the record of the saved voice whose directory ``directory_fd`` holds open, never following links."""
    try:
        with _open_voice_asset(directory_fd, VOICE_METADATA_NAME, voice_id) as handle:
            metadata = handle.read()
    except OSError as exc:
        raise InvalidVoiceEntryError(f"Voice '{voice_id}' {VOICE_METADATA_NAME} could not be read: {exc}") from exc
    try:
        record = VoiceRecord.model_validate(_read_json(metadata, voice_id))
    except ValidationError as exc:
        raise InvalidVoiceEntryError(f"Voice '{voice_id}' failed schema validation: {exc}") from exc
    if record.id != voice_id:
        raise InvalidVoiceEntryError(f"Voice '{voice_id}' metadata id does not match its directory name.")
    return record


def load_voice_snapshot(library: Path, voice_id: str) -> VoiceSnapshot:
    """Read one anchored asset set, or fail before synthesis if an overwrite retires it."""
    try:
        directory = voice_directory(library, voice_id)
        with ExitStack() as stack:
            try:
                directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError, NotADirectoryError:
                raise VoiceNotFoundError(f"Voice '{voice_id}' not found.") from None
            stack.callback(os.close, directory_fd)
            # Open every asset before reading: replacement may unlink the old directory,
            # but these descriptors continue to own the same complete reference.
            handles = [
                stack.enter_context(_open_voice_asset(directory_fd, name, voice_id))
                for name in (VOICE_METADATA_NAME, REFERENCE_AUDIO_NAME, REFERENCE_TEXT_NAME)
            ]
            metadata, audio, transcript = (handle.read() for handle in handles)
    except OSError as exc:
        raise InvalidVoiceEntryError(
            f"Voice '{voice_id}' reference could not be read: {exc.strerror or str(exc)}. "
            "Check its files, permissions and storage before retrying."
        ) from exc
    try:
        record = VoiceRecord.model_validate(_read_json(metadata, voice_id))
        reference_text = transcript.decode("utf-8").rstrip()
    except (ValidationError, UnicodeError) as exc:
        raise InvalidVoiceEntryError(f"Voice '{voice_id}' failed schema validation: {exc}") from exc
    if record.id != voice_id:
        raise InvalidVoiceEntryError(f"Voice '{voice_id}' metadata id does not match its directory name.")
    if record.reference_text != reference_text:
        raise InvalidVoiceEntryError(f"Voice '{voice_id}' metadata and reference transcript disagree.")
    if record.reference_sha256 != hashlib.sha256(audio).hexdigest():
        raise InvalidVoiceEntryError(f"Voice '{voice_id}' metadata and reference audio digest disagree.")
    return VoiceSnapshot(record=record, reference_audio=audio)


def list_voice_records(library: Path) -> list[VoiceRecord]:
    """Return the complete validated voice library or fail closed on corruption."""
    if not library.is_dir():
        return []
    records: list[tuple[VoiceRecord, int]] = []
    issues: list[str] = []
    for child in sorted(library.iterdir()):
        if child.name.startswith("."):
            continue
        if child.is_symlink():
            issues.append(f"Voice '{child.name}' directory must not be a symlink.")
            continue
        if not child.is_dir():
            issues.append(f"Voice '{child.name}' entry must be a directory.")
            continue
        try:
            record = load_voice_record(library, child.name)
            records.append((record, (child / VOICE_METADATA_NAME).stat().st_mtime_ns))
        except (InvalidInputError, InvalidVoiceEntryError) as exc:
            issues.append(str(exc))
        except OSError as exc:
            issues.append(f"Voice '{child.name}' metadata cannot be inspected: {exc}")
    if issues:
        issue_list = "\n".join(f"- {issue}" for issue in issues)
        raise LibraryIntegrityError(f"Voice library '{library}' contains invalid entries:\n{issue_list}")
    records.sort(key=lambda item: (item[0].created_at, item[1], item[0].id))
    return [record for record, _metadata_mtime in records]
