"""Clone voice workflows for imported and recorded reference audio."""

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from voices import config
from voices.adapter.dgx_compute import execute
from voices.adapter.ffmpeg_audio import convert_to_reference_audio, normalize_upload_audio, normalized_upload_max_bytes
from voices.compute import LOCAL_COMPUTE, ComputeSelection
from voices.domain.contracts import (
    ClonedVoiceSource,
    VoiceDraft,
    VoiceRecord,
    require_non_empty_text,
    require_supported_language,
    require_voice_id,
)
from voices.domain.create_contracts import CloneReviewRequest, TranscriptionDraft, TranscriptionSegment
from voices.domain.engine_contracts import Engine
from voices.domain.errors import AudioConversionError, InvalidInputError
from voices.store import publication
from voices.store.library_store import encode_wav, finalize_voice_record, require_voice_save, voice_exists
from voices.util.slug import display_name_from_voice_id, voice_id_from_name
from voices.util.timestamps import utc_now


@dataclass(frozen=True, slots=True)
class PreparedCloneReview:
    """Canonical post-capture review payload shared by clone and record paths."""

    draft: TranscriptionDraft
    normalized_audio: np.ndarray
    suggested_voice_id: str


def _review_draft_from_transcript(transcript: str, language: str, duration_seconds: float) -> TranscriptionDraft:
    """Build one review draft when the transcript is already approved."""
    return TranscriptionDraft(
        transcript=transcript,
        language=language,
        duration_seconds=duration_seconds,
        segments=[
            TranscriptionSegment(
                text=transcript,
                language=language,
                start=0.0,
                end=duration_seconds,
            )
        ],
    )


def _minimum_duration_seconds(review_policy: str) -> float | None:
    """Resolve the product minimum duration for one review policy."""
    if review_policy == "record_free":
        return config.FREE_RECORD_MINIMUM_SECONDS
    return None


def _require_decoded_audio(audio: np.ndarray) -> np.ndarray:
    """Reject normalized clone audio that contains no samples."""
    if audio.size == 0:
        raise AudioConversionError("Reference audio contains no decodable samples.")
    return audio


def clone_reference_voice(
    *,
    voice_id: str,
    name: str | None,
    audio_path: Path,
    transcript: str,
    language: str,
    library: Path,
    overwrite: bool,
    engine: Engine,
) -> VoiceRecord:
    """Create and persist one cloned reference voice from imported or recorded audio, for this home's Base."""
    voice_id = require_voice_id(voice_id)
    language = require_supported_language(language)
    transcript = require_non_empty_text("reference text", transcript)
    require_voice_save(library, voice_id, overwrite=overwrite)
    voice_draft = VoiceDraft(
        id=voice_id,
        name=name or display_name_from_voice_id(voice_id),
        created_at=utc_now(),
        language=language,
        base_model_id=engine.model("base").model_id,
        reference_text=transcript,
        source=ClonedVoiceSource(kind="clone"),
    )
    audio = _require_decoded_audio(convert_to_reference_audio(audio_path, config.FALLBACK_SAMPLE_RATE))
    reference_wav = encode_wav(audio, config.FALLBACK_SAMPLE_RATE)
    return publication.publish_voice(
        library,
        finalize_voice_record(voice_draft, reference_wav),
        reference_wav,
        overwrite=overwrite,
        publication_id=publication.new_publication_id(),
    )


def transcribe_clone_audio(
    *,
    audio_path: Path,
    language: str,
    engine: Engine,
    compute: ComputeSelection = LOCAL_COMPUTE,
) -> TranscriptionDraft:
    """Transcribe one clone reference candidate with the pinned ASR checkpoint."""
    resolved_language = require_supported_language(language)
    normalized_audio = _require_decoded_audio(convert_to_reference_audio(audio_path, config.STT_SAMPLE_RATE))
    if compute.backend == "dgx":
        result = execute(
            compute,
            "asr",
            language=resolved_language,
            audio=normalized_audio.astype("<f4").tobytes(),
            audio_format="f32le-16000",
        )
        duration = float(normalized_audio.size) / config.STT_SAMPLE_RATE
        return _review_draft_from_transcript(result.payload["transcript"], resolved_language, duration)
    asr = engine.model("asr")
    return engine.recognize(audio16k=normalized_audio, language=resolved_language, revision=asr.revision).draft


def measure_clone_audio_duration(audio_path: Path) -> float:
    """Return the normalized duration for one imported or recorded clone candidate."""
    normalized_audio = _require_decoded_audio(convert_to_reference_audio(audio_path, config.STT_SAMPLE_RATE))
    return float(normalized_audio.shape[0]) / float(config.STT_SAMPLE_RATE)


def suggest_voice_id(library: Path, name: str) -> str:
    """Return the first available strict voice id derived from a display name."""
    base_id = voice_id_from_name(name)
    candidate = base_id
    suffix = 2
    while voice_exists(library, candidate):
        candidate = f"{base_id}-{suffix}"
        suffix += 1
    return candidate


def prepare_clone_review(
    *,
    audio_path: Path,
    library: Path,
    request: CloneReviewRequest,
    engine: Engine,
    compute: ComputeSelection = LOCAL_COMPUTE,
) -> PreparedCloneReview:
    """Normalize one imported or recorded clip and project the canonical review payload."""
    normalized_audio = _require_decoded_audio(convert_to_reference_audio(audio_path, config.FALLBACK_SAMPLE_RATE))
    duration_seconds = float(normalized_audio.shape[0]) / float(config.FALLBACK_SAMPLE_RATE)
    minimum_duration_seconds = _minimum_duration_seconds(request.review_policy)
    if minimum_duration_seconds is not None and duration_seconds < minimum_duration_seconds:
        raise InvalidInputError(
            f"Recorded take must be at least {minimum_duration_seconds:.0f}s before transcript review."
        )
    if request.transcript is None:
        draft = transcribe_clone_audio(audio_path=audio_path, language=request.language, engine=engine, compute=compute)
    else:
        draft = _review_draft_from_transcript(request.transcript, request.language, duration_seconds)
    requested_name = request.requested_name or request.fallback_name
    suggested_voice_id = request.requested_voice_id or suggest_voice_id(library, requested_name)
    return PreparedCloneReview(
        draft=draft,
        normalized_audio=normalized_audio,
        suggested_voice_id=suggested_voice_id,
    )


def upload_decoded_max_bytes() -> int:
    """Largest normalized WAV one uploaded take can decode to, which the studio reserves in its spool budget."""
    return normalized_upload_max_bytes(config.FALLBACK_SAMPLE_RATE, config.MAX_UPLOAD_AUDIO_SECONDS)


def prepare_upload_clone_review(
    *,
    upload: Path,
    workdir: Path,
    library: Path,
    request: CloneReviewRequest,
    engine: Engine,
    compute: ComputeSelection = LOCAL_COMPUTE,
) -> PreparedCloneReview:
    """Review one untrusted upload: decode it in the bounded CPU child into ``workdir``, then read only that WAV.

    The CLI's ``clone review --audio`` reads the operator's own file through :func:`prepare_clone_review` instead.
    """
    normalized = workdir / "normalized.wav"
    normalize_upload_audio(
        upload,
        normalized,
        sample_rate=config.FALLBACK_SAMPLE_RATE,
        max_seconds=config.MAX_UPLOAD_AUDIO_SECONDS,
        timeout_seconds=config.UPLOAD_DECODE_TIMEOUT_SECONDS,
    )
    return prepare_clone_review(audio_path=normalized, library=library, request=request, engine=engine, compute=compute)
