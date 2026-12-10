"""Transcribe an existing WAV without recording, playback or library mutation."""

import hashlib
from pathlib import Path

import numpy as np
from pydantic import ValidationError

from voices import config
from voices.adapter.dgx_compute import execute
from voices.adapter.ffmpeg_audio import (
    convert_to_reference_audio,
    normalize_upload_audio,
    normalized_upload_max_bytes,
)
from voices.compute import LOCAL_COMPUTE, ComputeSelection
from voices.domain.audio_contracts import AudioIdentity, normalized_audio_identity
from voices.domain.contracts import require_supported_language
from voices.domain.engine_contracts import Engine
from voices.domain.errors import AudioConversionError, GenerationError, InvalidInputError
from voices.domain.revisions import require_model_revision
from voices.domain.transcription_contracts import TranscriptionResult
from voices.runtime_identity import RuntimeIdentity


def read_wav_source(path: Path) -> bytes:
    """Check the actual WAV container before any model work, not its filename."""
    try:
        if not path.is_file():
            raise InvalidInputError(f"Audio must be an existing WAV file: {path}")
        content = path.read_bytes()
    except OSError as exc:
        raise InvalidInputError(f"Cannot read audio '{path}': {exc}") from exc
    if content[:4] not in (b"RIFF", b"RIFX", b"RF64") or content[8:12] != b"WAVE":
        raise InvalidInputError(f"Audio must be a WAV container: {path}")
    return content


def resolve_audio_source(audio: Path) -> Path:
    """The absolute path a result names its source by."""
    try:
        return audio.expanduser().resolve()
    except OSError as exc:
        raise InvalidInputError(f"Cannot resolve audio '{audio}': {exc}") from exc


def transcribe_speech(
    *, audio: Path, language: str, model_revision: str, engine: Engine, compute: ComputeSelection = LOCAL_COMPUTE
) -> TranscriptionResult:
    """Recognize audio only; return provenance and leave source files untouched."""
    # The legacy SSH lane keeps its own pins; everything else is this home's engine.
    checkpoints = compute if compute.backend == "dgx" else engine
    model_id, selected_revision = checkpoints.model("asr", model_revision)
    revision = require_model_revision(selected_revision)
    language = require_supported_language(language)
    source = resolve_audio_source(audio)
    source_hash = hashlib.sha256(read_wav_source(source)).hexdigest()
    normalized = np.ascontiguousarray(
        convert_to_reference_audio(source, sample_rate=config.STT_SAMPLE_RATE), dtype="<f4"
    )
    if normalized.ndim != 1 or not normalized.size or not bool(np.isfinite(normalized).all()):
        raise AudioConversionError("Transcription requires nonempty, finite, normalized mono audio.")
    if hashlib.sha256(read_wav_source(source)).hexdigest() != source_hash:
        raise InvalidInputError("Audio source changed during normalization; retry with a stable file.")
    audio_identity = normalized_audio_identity(str(source), source_hash, normalized, config.STT_SAMPLE_RATE)
    if compute.backend == "dgx":
        result = execute(
            compute, "asr", language=language, audio=normalized.tobytes(), audio_format="f32le-16000", revision=revision
        )
        runtime, transcript = result.runtime, result.payload["transcript"]
    else:
        recognized = engine.recognize(audio16k=normalized, language=language, revision=revision)
        runtime, transcript = recognized.runtime, recognized.draft.transcript
    return transcription_result(transcript, language, model_id, revision, runtime, audio_identity)


def transcription_result(
    transcript: str, language: str, model_id: str, revision: str, runtime: RuntimeIdentity, audio: AudioIdentity
) -> TranscriptionResult:
    """Bind a recognized transcript to its audio and model, refusing what a model should never return."""
    try:
        return TranscriptionResult(
            transcript=transcript,
            language=language,
            model_id=model_id,
            model_revision=revision,
            runtime=runtime,
            audio=audio,
        )
    except ValidationError as exc:
        raise GenerationError(f"Speech-to-text returned an invalid transcript: {exc}") from exc


def upload_16k_max_bytes() -> int:
    """Largest normalized WAV one uploaded clip decodes to at 16 kHz, which the listener reserves in its spool."""
    return normalized_upload_max_bytes(config.STT_SAMPLE_RATE, config.MAX_UPLOAD_AUDIO_SECONDS)


def decode_upload_16k(*, upload: Path, workdir: Path) -> bytes:
    """Decode one untrusted upload in the bounded CPU child into the 16 kHz mono 16-bit WAV recognition and alignment
    read, as :func:`convert_to_reference_audio` reads the Mac's own file."""
    normalized = workdir / "normalized-16k.wav"
    normalize_upload_audio(
        upload,
        normalized,
        sample_rate=config.STT_SAMPLE_RATE,
        max_seconds=config.MAX_UPLOAD_AUDIO_SECONDS,
        timeout_seconds=config.UPLOAD_DECODE_TIMEOUT_SECONDS,
    )
    return normalized.read_bytes()
