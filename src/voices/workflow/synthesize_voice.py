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
from voices.store import publication
from voices.store.library_store import encode_wav, load_voice_snapshot
from voices.util.timestamps import utc_now


@dataclass(frozen=True, slots=True)
class PreparedSpeech:
    """Generation output bound to the model selection and runtime used for it."""

    audio: np.ndarray
    sample_rate: int
    voice: VoiceRecord
    output_draft: OutputDraft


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
    voice_id = require_voice_id(voice_id)
    text = require_non_empty_text("text", text)
    language = require_optional_supported_language(language)
    expected_language = require_optional_supported_language(expected_language)
    # The legacy SSH lane keeps its own pins; everything else is this home's engine.
    checkpoints = compute if compute.backend == "dgx" else engine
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
    if compute.backend == "dgx":
        result = execute(
            compute,
            "base",
            text=text,
            language=resolved_language,
            audio=assets.reference_audio,
            audio_format="wav",
            reference_text=assets.reference_text,
            revision=revision,
        )
        if result.audio is None or result.sample_rate is None:
            raise InputConflictError("DGX synthesis did not return complete audio.")
        audio, sample_rate, runtime = result.audio, result.sample_rate, result.runtime
    else:
        generated = engine.speak(
            text=text,
            language=resolved_language,
            reference_audio=assets.reference_audio,
            reference_text=assets.reference_text,
            revision=revision,
        )
        audio, sample_rate, runtime = generated.samples, generated.sample_rate, generated.runtime
    output_draft = OutputDraft(
        voice_id=voice_id,
        created_at=utc_now(),
        language=resolved_language,
        base_model_id=model_id,
        base_model_revision=revision,
        runtime=runtime,
        text=text,
        reference_voice_id=voice_id,
        reference_sha256=assets.record.reference_sha256,
        reference_text_sha256=assets.reference_text_sha256,
    )
    return PreparedSpeech(audio, sample_rate, assets.record, output_draft)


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
