"""Clone voice workflows for imported and recorded reference audio.

The command line's own files are converted by FFmpeg (:func:`prepare_clone_voice`). An upload is decoded once, in
the bounded CPU child, into the 24 kHz mono 16-bit take that review and save read (:func:`decode_upload_take`);
saving that take reads its samples in process (:func:`prepare_clone_take`), so it is never decoded a second time.
"""

import io
import wave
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


def _require_minimum_duration(review_policy: str, duration_seconds: float) -> None:
    """Refuse a free recording shorter than the product minimum before any transcript review."""
    minimum = config.FREE_RECORD_MINIMUM_SECONDS if review_policy == "record_free" else None
    if minimum is not None and duration_seconds < minimum:
        raise InvalidInputError(f"Recorded take must be at least {minimum:.0f}s before transcript review.")


def _require_decoded_audio(audio: np.ndarray) -> np.ndarray:
    """Reject normalized clone audio that contains no samples."""
    if audio.size == 0:
        raise AudioConversionError("Reference audio contains no decodable samples.")
    return audio


@dataclass(frozen=True, slots=True)
class PreparedVoice:
    """A clone voice ready to save: its record, stamped when it was prepared, and the reference WAV it describes."""

    record: VoiceRecord
    reference_wav: bytes


def _publish(library: Path, prepared: PreparedVoice, overwrite: bool) -> VoiceRecord:
    """Save a prepared clone voice under a publication of its own."""
    return publication.publish_voice(
        library,
        prepared.record,
        prepared.reference_wav,
        overwrite=overwrite,
        publication_id=publication.new_publication_id(),
    )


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
    prepared = prepare_clone_voice(
        voice_id=voice_id,
        name=name,
        audio_path=audio_path,
        transcript=transcript,
        language=language,
        library=library,
        overwrite=overwrite,
        engine=engine,
    )
    return _publish(library, prepared, overwrite)


def clone_take_voice(
    *,
    voice_id: str,
    name: str | None,
    take: bytes,
    transcript: str,
    language: str,
    library: Path,
    overwrite: bool,
    engine: Engine,
) -> VoiceRecord:
    """Create and persist one cloned voice from a decoded upload's take (:func:`decode_upload_take`)."""
    prepared = prepare_clone_take(
        voice_id=voice_id,
        name=name,
        take=take,
        transcript=transcript,
        language=language,
        library=library,
        overwrite=overwrite,
        engine=engine,
    )
    return _publish(library, prepared, overwrite)


def prepare_clone_voice(
    *,
    voice_id: str,
    name: str | None,
    audio_path: Path,
    transcript: str,
    language: str,
    library: Path,
    overwrite: bool,
    engine: Engine,
) -> PreparedVoice:
    """Build, without saving it, one cloned reference voice from imported or recorded audio for this home's Base.

    An id the library would refuse is refused before any audio is converted. A caller that may have to repeat the
    save keeps what this returns and publishes exactly that again, so a repeat never makes a different voice.
    """
    draft = _clone_draft(voice_id, name, transcript, language, library, overwrite, engine)
    return _prepared(draft, convert_to_reference_audio(audio_path, config.FALLBACK_SAMPLE_RATE))


def prepare_clone_take(
    *,
    voice_id: str,
    name: str | None,
    take: bytes,
    transcript: str,
    language: str,
    library: Path,
    overwrite: bool,
    engine: Engine,
) -> PreparedVoice:
    """Build, as :func:`prepare_clone_voice` does, one cloned voice from a decoded upload's take: its samples are
    read in process, never decoded again, and give the reference WAV FFmpeg's conversion of that take would."""
    draft = _clone_draft(voice_id, name, transcript, language, library, overwrite, engine)
    return _prepared(draft, take_samples(take))


def _clone_draft(
    voice_id: str, name: str | None, transcript: str, language: str, library: Path, overwrite: bool, engine: Engine
) -> VoiceDraft:
    """Validate what a clone voice is saved as, refusing an id the library would refuse, before any audio is read."""
    voice_id = require_voice_id(voice_id)
    language = require_supported_language(language)
    transcript = require_non_empty_text("reference text", transcript)
    require_voice_save(library, voice_id, overwrite=overwrite)
    return VoiceDraft(
        id=voice_id,
        name=name or display_name_from_voice_id(voice_id),
        created_at=utc_now(),
        language=language,
        base_model_id=engine.model("base").model_id,
        reference_text=transcript,
        source=ClonedVoiceSource(kind="clone"),
    )


def _prepared(draft: VoiceDraft, samples: np.ndarray) -> PreparedVoice:
    reference_wav = encode_wav(_require_decoded_audio(samples), config.FALLBACK_SAMPLE_RATE)
    return PreparedVoice(finalize_voice_record(draft, reference_wav), reference_wav)


def take_samples(take: bytes) -> np.ndarray:
    """The float32 samples of a decoded take, a 24 kHz mono 16-bit WAV, scaled as :func:`convert_to_reference_audio`
    scales FFmpeg's output; anything else is refused."""
    rate = config.FALLBACK_SAMPLE_RATE
    try:
        with wave.open(io.BytesIO(take), "rb") as decoded:
            shape = (decoded.getnchannels(), decoded.getsampwidth(), decoded.getframerate())
            frames = decoded.readframes(decoded.getnframes())
    except (EOFError, wave.Error) as exc:
        raise AudioConversionError(f"The take is not a readable WAV: {exc}") from exc
    if shape != (1, 2, rate):
        raise AudioConversionError(f"The take is {shape}, not the mono 16-bit {rate} Hz audio a decoded upload is.")
    if not frames:
        raise AudioConversionError("The take holds no audio.")
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32767.0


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


def review_take(
    *,
    audio_path: Path,
    duration_seconds: float,
    library: Path,
    request: CloneReviewRequest,
    engine: Engine,
    compute: ComputeSelection = LOCAL_COMPUTE,
) -> tuple[TranscriptionDraft, str]:
    """Transcribe a decoded take, or keep the transcript supplied, and suggest a free voice id for it."""
    if request.transcript is None:
        draft = transcribe_clone_audio(audio_path=audio_path, language=request.language, engine=engine, compute=compute)
    else:
        draft = _review_draft_from_transcript(request.transcript, request.language, duration_seconds)
    requested_name = request.requested_name or request.fallback_name
    return draft, request.requested_voice_id or suggest_voice_id(library, requested_name)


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
    _require_minimum_duration(request.review_policy, duration_seconds)
    draft, suggested_voice_id = review_take(
        audio_path=audio_path,
        duration_seconds=duration_seconds,
        library=library,
        request=request,
        engine=engine,
        compute=compute,
    )
    return PreparedCloneReview(draft=draft, normalized_audio=normalized_audio, suggested_voice_id=suggested_voice_id)


def upload_decoded_max_bytes() -> int:
    """Largest normalized WAV one uploaded take can decode to, which the studio reserves in its spool budget."""
    return normalized_upload_max_bytes(config.FALLBACK_SAMPLE_RATE, config.MAX_UPLOAD_AUDIO_SECONDS)


@dataclass(frozen=True, slots=True)
class UploadedTake:
    """An untrusted upload decoded to the 24 kHz mono 16-bit WAV that review and save read."""

    wav: bytes
    duration_seconds: float


def decode_upload_take(*, upload: Path, workdir: Path, review_policy: str) -> UploadedTake:
    """Decode one untrusted upload in the bounded CPU child into ``workdir`` and keep only that WAV.

    A free recording shorter than the product minimum is refused here, before any review is queued. The CLI's
    ``clone review --audio`` reads the operator's own file through :func:`prepare_clone_review` instead.
    """
    normalized = workdir / "normalized.wav"
    duration_seconds = normalize_upload_audio(
        upload,
        normalized,
        sample_rate=config.FALLBACK_SAMPLE_RATE,
        max_seconds=config.MAX_UPLOAD_AUDIO_SECONDS,
        timeout_seconds=config.UPLOAD_DECODE_TIMEOUT_SECONDS,
    )
    _require_minimum_duration(review_policy, duration_seconds)
    return UploadedTake(normalized.read_bytes(), duration_seconds)
