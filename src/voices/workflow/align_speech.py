"""Read-only supplied-text alignment with original and normalized audio identity."""

import hashlib
from pathlib import Path

import numpy as np
from pydantic import ValidationError

from voices import config
from voices.adapter.dgx_compute import execute
from voices.adapter.ffmpeg_audio import convert_to_reference_audio
from voices.compute import LOCAL_COMPUTE, ComputeSelection
from voices.domain.alignment_contracts import AlignmentResult, AlignmentWord
from voices.domain.audio_contracts import AudioIdentity
from voices.domain.contracts import require_non_empty_text, require_supported_language
from voices.domain.engine_contracts import Engine
from voices.domain.errors import AudioConversionError, GenerationError, InvalidInputError
from voices.domain.revisions import require_model_revision


def _read_file(path: Path, label: str) -> bytes:
    try:
        if not path.is_file():
            raise InvalidInputError(f"{label} must be an existing file: {path}")
        return path.read_bytes()
    except OSError as exc:
        raise InvalidInputError(f"Cannot read {label.lower()} '{path}': {exc}") from exc


def align_speech(
    *,
    audio: Path,
    text_file: Path,
    language: str,
    model_revision: str | None = None,
    engine: Engine,
    compute: ComputeSelection = LOCAL_COMPUTE,
) -> AlignmentResult:
    """Validate ingress before loading a model; leave all source files untouched."""
    # The legacy SSH lane keeps its own pins; everything else is this home's engine.
    checkpoints = compute if compute.backend == "dgx" else engine
    model_id, selected_revision = checkpoints.model("align", model_revision)
    revision = require_model_revision(selected_revision)
    language = require_supported_language(language)
    try:
        text = _read_file(text_file, "Text file").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidInputError("Text file must contain UTF-8 text.") from exc
    require_non_empty_text("Text", text)
    source = audio.expanduser().resolve()
    source_hash = hashlib.sha256(_read_file(source, "Audio")).hexdigest()
    normalized = np.ascontiguousarray(
        convert_to_reference_audio(source, sample_rate=config.ALIGNER_SAMPLE_RATE), dtype="<f4"
    )
    if normalized.ndim != 1 or not normalized.size or not bool(np.isfinite(normalized).all()):
        raise AudioConversionError("Alignment requires nonempty, finite, normalized mono audio.")
    if hashlib.sha256(_read_file(source, "Audio")).hexdigest() != source_hash:
        raise InvalidInputError("Audio source changed during normalization; retry with a stable file.")
    audio_identity = AudioIdentity(
        path=str(source),
        sha256=source_hash,
        normalized_sha256=hashlib.sha256(normalized.tobytes(order="C")).hexdigest(),
        duration_seconds=normalized.size / config.ALIGNER_SAMPLE_RATE,
    )
    if compute.backend == "dgx":
        result = execute(
            compute,
            "align",
            language=language,
            text=text,
            audio=normalized.tobytes(),
            audio_format="f32le-16000",
            revision=revision,
        )
        runtime = result.runtime
        words = [AlignmentWord.model_validate(value) for value in result.payload["words"]]
    else:
        aligned = engine.align(audio16k=normalized, text=text, language=language, revision=revision)
        runtime, words = aligned.runtime, list(aligned.words)
    try:
        return AlignmentResult(
            model_id=model_id,
            model_revision=revision,
            runtime=runtime,
            audio=audio_identity,
            text=text,
            language=language,
            words=words,
        )
    except ValidationError as exc:
        raise GenerationError(f"Forced alignment returned an invalid timeline: {exc}") from exc
