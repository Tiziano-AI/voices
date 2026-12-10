"""Voice synthesis workflows for preview and persisted renders."""

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from voices.adapter.dgx_compute import execute
from voices.compute import LOCAL_COMPUTE, ComputeSelection
from voices.domain.contracts import (
    OutputDraft,
    VoiceRecord,
    require_non_empty_text,
    require_optional_supported_language,
    require_voice_id,
)
from voices.domain.engine_contracts import Engine
from voices.domain.errors import InputConflictError
from voices.domain.revisions import require_model_revision
from voices.domain.speech_contracts import SpeechModelIdentity, SpeechReferenceIdentity
from voices.runtime_identity import RuntimeIdentity
from voices.store import publication
from voices.store.library_store import VoiceSnapshot, encode_wav, load_voice_snapshot
from voices.util.timestamps import utc_now


@dataclass(frozen=True, slots=True)
class PreparedSpeech:
    """Generation output bound to the model selection and runtime used for it."""

    audio: np.ndarray
    sample_rate: int
    voice: VoiceRecord
    output_draft: OutputDraft


@dataclass(frozen=True, slots=True)
class SpeechCapture:
    """Everything one performance is generated from, captured and checked before any engine work."""

    snapshot: VoiceSnapshot
    text: str
    language: str
    model_id: str
    revision: str


def capture_speech(
    *,
    voice_id: str,
    text: str,
    language: str | None,
    library: Path,
    model_revision: str | None = None,
    expected_reference: SpeechReferenceIdentity | None = None,
    expected_model: SpeechModelIdentity | None = None,
    expected_language: str | None = None,
    checkpoints: Engine | ComputeSelection,
) -> SpeechCapture:
    """Validate a speech request, take one coherent reference snapshot and check the caller's preconditions."""
    voice_id = require_voice_id(voice_id)
    text = require_non_empty_text("text", text)
    language = require_optional_supported_language(language)
    expected_language = require_optional_supported_language(expected_language)
    model_id, selected_revision = checkpoints.model("base", model_revision)
    revision = require_model_revision(selected_revision)
    assets = load_voice_snapshot(library, voice_id)
    reference = SpeechReferenceIdentity(
        reference_sha256=assets.record.reference_sha256, reference_text_sha256=assets.reference_text_sha256
    )
    model = SpeechModelIdentity(base_model_id=model_id, base_model_revision=revision)
    if expected_reference is not None and reference != expected_reference:
        raise InputConflictError("The reference changed. Refresh the voice library before retrying.")
    if expected_model is not None and model != expected_model:
        raise InputConflictError("The model changed. Refresh the model selection before retrying.")
    resolved_language = language or assets.record.language
    if expected_language is not None and resolved_language != expected_language:
        raise InputConflictError("The language changed. Refresh the voice library before retrying.")
    return SpeechCapture(assets, text, resolved_language, model_id, revision)


def speech_checkpoints(engine: Engine, compute: ComputeSelection) -> Engine | ComputeSelection:
    """Where speech takes its Base pins: the legacy SSH lane keeps its own; everything else is this home's engine."""
    return compute if compute.backend == "dgx" else engine


def speak_captured(capture: SpeechCapture, engine: Engine, compute: ComputeSelection = LOCAL_COMPUTE) -> PreparedSpeech:
    """Generate one performance from captured inputs; the library is not read again."""
    if compute.backend == "dgx":
        result = execute(
            compute,
            "base",
            text=capture.text,
            language=capture.language,
            audio=capture.snapshot.reference_audio,
            audio_format="wav",
            reference_text=capture.snapshot.reference_text,
            revision=capture.revision,
        )
        if result.audio is None or result.sample_rate is None:
            raise InputConflictError("DGX synthesis did not return complete audio.")
        return _prepared(capture, result.audio, result.sample_rate, result.runtime)
    generated = engine.speak(
        text=capture.text,
        language=capture.language,
        reference_audio=capture.snapshot.reference_audio,
        reference_text=capture.snapshot.reference_text,
        revision=capture.revision,
    )
    return _prepared(capture, generated.samples, generated.sample_rate, generated.runtime)


def _prepared(capture: SpeechCapture, audio: np.ndarray, sample_rate: int, runtime: RuntimeIdentity) -> PreparedSpeech:
    """Bind generated audio to the captured inputs and the runtime that generated it."""
    record = capture.snapshot.record
    output_draft = OutputDraft(
        voice_id=record.id,
        created_at=utc_now(),
        language=capture.language,
        base_model_id=capture.model_id,
        base_model_revision=capture.revision,
        runtime=runtime,
        text=capture.text,
        reference_voice_id=record.id,
        reference_sha256=record.reference_sha256,
        reference_text_sha256=capture.snapshot.reference_text_sha256,
    )
    return PreparedSpeech(audio, sample_rate, record, output_draft)


def prepare_speech(
    *,
    voice_id: str,
    text: str,
    language: str | None,
    library: Path,
    model_revision: str | None = None,
    expected_reference: SpeechReferenceIdentity | None = None,
    expected_model: SpeechModelIdentity | None = None,
    expected_language: str | None = None,
    engine: Engine,
    compute: ComputeSelection = LOCAL_COMPUTE,
) -> PreparedSpeech:
    """Capture the immutable generation inputs before calling the runtime."""
    capture = capture_speech(
        voice_id=voice_id,
        text=text,
        language=language,
        library=library,
        model_revision=model_revision,
        expected_reference=expected_reference,
        expected_model=expected_model,
        expected_language=expected_language,
        checkpoints=speech_checkpoints(engine, compute),
    )
    return speak_captured(capture, engine, compute)


def synthesize_to_memory(
    *,
    voice_id: str,
    text: str,
    language: str | None,
    library: Path,
    engine: Engine,
    compute: ComputeSelection = LOCAL_COMPUTE,
) -> tuple[np.ndarray, int, VoiceRecord]:
    """Return the immediate-playback projection over the same generation owner."""
    generated = prepare_speech(
        voice_id=voice_id, text=text, language=language, library=library, engine=engine, compute=compute
    )
    return generated.audio, generated.sample_rate, generated.voice


def render_speech(
    *,
    voice_id: str,
    text: str,
    language: str | None,
    library: Path,
    out_dir: Path,
    model_revision: str | None = None,
    expected_reference: SpeechReferenceIdentity | None = None,
    expected_model: SpeechModelIdentity | None = None,
    engine: Engine,
    compute: ComputeSelection = LOCAL_COMPUTE,
) -> Path:
    """Generate speech and persist the WAV plus schema v2 sidecar."""
    voice_id = require_voice_id(voice_id)
    language = require_optional_supported_language(language)
    generated = prepare_speech(
        voice_id=voice_id,
        text=text,
        language=language,
        library=library,
        model_revision=model_revision,
        expected_reference=expected_reference,
        expected_model=expected_model,
        engine=engine,
        compute=compute,
    )
    return publication.publish_render(
        out_dir,
        generated.output_draft,
        encode_wav(generated.audio, generated.sample_rate),
        publication_id=publication.new_publication_id(),
    ).wav_path
