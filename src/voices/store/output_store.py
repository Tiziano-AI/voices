"""Reader and path owner for render output artifacts; every write goes through ``voices.store.publication``."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from voices.domain.contracts import OutputRecord, require_voice_id, validate_output_artifact_name
from voices.domain.errors import InvalidInputError, InvalidOutputEntryError, VoiceNotFoundError, VoicesError

_NO_LINK = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True, slots=True)
class OutputArtifact:
    """Resolved persisted files for one rendered output sidecar."""

    record: OutputRecord
    wav_path: Path
    sidecar_path: Path


def _output_root(out_dir: Path) -> Path:
    """Resolve the canonical output root and reject symlinked roots."""
    if out_dir.is_symlink():
        raise InvalidInputError("Output root must not be a symlink.")
    if out_dir.exists() and not out_dir.is_dir():
        raise InvalidInputError("Output root must be a directory.")
    return out_dir.expanduser().resolve(strict=False)


def output_directory(out_dir: Path, voice_id: str) -> Path:
    """Resolve the output directory that owns one voice id."""
    validated_voice_id = require_voice_id(voice_id)
    resolved_root = _output_root(out_dir)
    candidate = resolved_root / validated_voice_id
    if candidate.parent != resolved_root:
        raise InvalidInputError(f"output voice id '{voice_id}' resolves outside the root")
    if candidate.is_symlink():
        raise InvalidInputError(f"output voice id '{voice_id}' must not be a symlink")
    if candidate.exists() and not candidate.is_dir():
        raise InvalidInputError(f"output voice id '{voice_id}' path must be a directory")
    return candidate


def _validated_artifact_name(filename_or_path: str) -> str:
    """Return the canonical artifact basename from a CLI/path input or fail closed."""
    requested_name = Path(filename_or_path).name
    try:
        return validate_output_artifact_name(requested_name)
    except ValueError as exc:
        raise InvalidInputError(str(exc)) from exc


def resolve_output_path(out_dir: Path, voice_id: str, filename: str) -> Path:
    """Resolve one persisted render artifact or fail closed."""
    target_directory = output_directory(out_dir, voice_id)
    artifact_name = _validated_artifact_name(filename)
    raw_candidate = target_directory / artifact_name
    if raw_candidate.is_symlink():
        raise InvalidInputError("Output file must not be a symlink")
    candidate = raw_candidate.resolve(strict=False)
    if candidate.parent != target_directory:
        raise InvalidInputError("Output file resolves outside the output directory")
    if not candidate.is_file():
        raise VoiceNotFoundError(f"Output '{filename}' for voice '{voice_id}' not found.")
    return candidate


def open_output_file(out_dir: Path, voice_id: str, filename: str) -> tuple[int, int]:
    """Open one persisted render artifact for reading and return its descriptor and size, its folder and file each
    opened without following a symlink; whoever serves it reads that descriptor, never the name again, so a name
    swapped after this check cannot change what is served. The caller closes the descriptor."""
    target_directory = output_directory(out_dir, voice_id)
    artifact_name = _validated_artifact_name(filename)
    missing = VoiceNotFoundError(f"Output '{filename}' for voice '{voice_id}' not found.")
    try:
        root_fd = os.open(target_directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        raise missing from None
    try:
        directory_fd = os.open(voice_id, _NO_LINK | os.O_DIRECTORY, dir_fd=root_fd)
    except FileNotFoundError:
        raise missing from None
    except OSError as exc:
        raise InvalidInputError(f"output voice id '{voice_id}' must be a real directory") from exc
    finally:
        os.close(root_fd)
    try:
        fd = os.open(artifact_name, _NO_LINK | os.O_NONBLOCK, dir_fd=directory_fd)
    except FileNotFoundError:
        raise missing from None
    except OSError as exc:
        raise InvalidInputError("Output file must not be a symlink") from exc
    finally:
        os.close(directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise missing
    except BaseException:
        os.close(fd)
        raise
    return fd, info.st_size


def _load_output_record(sidecar_path: Path) -> OutputRecord:
    """Load one output sidecar and validate its persisted schema."""
    try:
        return OutputRecord.model_validate_json(sidecar_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise InvalidOutputEntryError(f"Output sidecar '{sidecar_path.name}' cannot be read: {exc}") from exc
    except ValidationError as exc:
        message = f"Output sidecar '{sidecar_path.name}' is not a schema v2 output record."
        raise InvalidOutputEntryError(message) from exc


def output_artifact_for_sidecar(out_dir: Path, voice_id: str, sidecar_name: str) -> OutputArtifact:
    """Load one output artifact from its sidecar filename."""
    sidecar_path = resolve_output_path(out_dir, voice_id, sidecar_name)
    if sidecar_path.suffix != ".json":
        raise InvalidInputError("Output sidecar lookup requires a .json filename.")
    record = _load_output_record(sidecar_path)
    if record.voice_id != voice_id:
        raise InvalidOutputEntryError(f"Output sidecar '{sidecar_path.name}' voice id does not match its directory.")
    expected_sidecar_name = Path(record.output_audio).with_suffix(".json").name
    if sidecar_path.name != expected_sidecar_name:
        raise InvalidOutputEntryError(f"Output sidecar '{sidecar_path.name}' does not match output_audio.")
    wav_path = resolve_output_path(out_dir, voice_id, record.output_audio)
    return OutputArtifact(record=record, wav_path=wav_path, sidecar_path=sidecar_path)


def output_artifact_for_name(out_dir: Path, voice_id: str, filename_or_path: str) -> OutputArtifact:
    """Load one output artifact from a WAV or sidecar filename."""
    requested_path = Path(filename_or_path)
    if requested_path.suffix == ".wav":
        sidecar_name = f"{requested_path.stem}.json"
    elif requested_path.suffix == ".json":
        sidecar_name = requested_path.name
    else:
        raise InvalidInputError("Output lookup requires a .wav or .json filename.")
    return output_artifact_for_sidecar(out_dir, voice_id, sidecar_name)


def list_output_artifacts(out_dir: Path, voice_id: str) -> list[OutputArtifact]:
    """Return persisted render artifacts for one voice, newest first."""
    target_directory = output_directory(out_dir, voice_id)
    if not target_directory.is_dir():
        return []
    artifacts: list[OutputArtifact] = []
    issues: list[str] = []
    for sidecar_path in sorted(target_directory.glob("*.json")):
        if sidecar_path.name.startswith("."):
            continue
        try:
            artifacts.append(output_artifact_for_sidecar(out_dir, voice_id, sidecar_path.name))
        except VoicesError as exc:
            issues.append(str(exc))
    if issues:
        issue_list = "\n".join(f"- {issue}" for issue in issues)
        raise InvalidOutputEntryError(f"Output directory '{target_directory}' contains invalid entries:\n{issue_list}")
    artifacts.sort(key=lambda artifact: (artifact.record.created_at, artifact.sidecar_path.name), reverse=True)
    return artifacts
