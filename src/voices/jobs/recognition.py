"""The ``transcribe`` and ``align`` kinds: recognize words in audio a caller sent, or place supplied words in it.

The listener decodes the upload in its bounded CPU child into the 16 kHz mono 16-bit WAV that recognition and
alignment read, and submits it with the request (``audio-<sha256>.wav``): the caller's file never reaches the job,
only that WAV, the file's name and the digest of its bytes. The stage reads the samples as the Mac reads FFmpeg's
output of its own file, asks the home's ASR model or aligner, and keeps the result document (the same one a Mac's
``voices --json transcribe`` or ``align`` writes, the source named by its file name) as its output. It publishes
nothing and makes no audio.
"""

import io
import wave
from typing import Literal

import numpy as np

from voices import config
from voices.domain.audio_contracts import normalized_audio_identity
from voices.domain.contracts import require_non_empty_text, require_supported_language
from voices.domain.engine_contracts import Role
from voices.domain.errors import InvalidInputError, JobRecordError
from voices.domain.revisions import require_model_revision
from voices.jobs.kind import (
    BlobReader,
    Capture,
    CapturedStage,
    Contract,
    Kind,
    StageContext,
    StageOutput,
    parse_stage,
    reads,
    uses,
)
from voices.jobs.model import JsonObject
from voices.jobs.store import sha256
from voices.workflow.align_speech import alignment_result
from voices.workflow.transcribe_speech import transcription_result

_RATE = config.STT_SAMPLE_RATE


class TranscribeJob(Contract):
    """Recognize the words in one clip, without supplied text: ``input_sha256`` names the decoded WAV submitted with
    the request; ``audio_name`` and ``audio_sha256`` the caller's file and its bytes."""

    kind: Literal["transcribe"] = "transcribe"
    audio_name: str
    audio_sha256: str
    input_sha256: str
    language: str
    model_revision: str


class AlignJob(Contract):
    """Estimate when each supplied word is said in one clip; this does not verify what was said."""

    kind: Literal["align"] = "align"
    audio_name: str
    audio_sha256: str
    input_sha256: str
    language: str
    text: str
    model_revision: str | None = None


class HeardStageInput(Contract):
    """A recognition or alignment as captured at submit: the decoded WAV's file, its model and what is asked."""

    audio: str
    input_sha256: str
    audio_name: str
    audio_sha256: str
    language: str
    model_id: str
    revision: str
    text: str | None = None


def capture_heard(request: TranscribeJob | AlignJob, audio: bytes | None, context: StageContext) -> Capture:
    """Check the decoded WAV against its digest, the model pin and the language (for alignment, that this home can
    align it), and capture the one stage."""
    if audio is None or sha256(audio) != request.input_sha256:
        raise InvalidInputError(f"A {request.kind} job needs the decoded audio it names, submitted with it.")
    role: Role = "asr" if isinstance(request, TranscribeJob) else "align"
    model_id, revision = context.engine.model(role, request.model_revision)
    language = require_supported_language(request.language)
    text = None
    if isinstance(request, AlignJob):
        require_non_empty_text("Text", request.text)
        context.engine.require_alignment(language)  # Refused now, before a worker or model is ever asked for.
        text = request.text  # Kept as sent: the result names the text exactly as the caller supplied it.
    name = f"audio-{request.input_sha256}.wav"
    stage = HeardStageInput(
        audio=name,
        input_sha256=request.input_sha256,
        audio_name=request.audio_name,
        audio_sha256=request.audio_sha256,
        language=language,
        model_id=model_id,
        revision=require_model_revision(revision),
        text=text,
    )
    return Capture((CapturedStage(stage.model_dump(mode="json")),), {name: audio})


def pcm16_samples(wav: bytes) -> np.ndarray:
    """The float32 samples of a mono 16 kHz 16-bit WAV, scaled as :func:`convert_to_reference_audio` scales them."""
    try:
        with wave.open(io.BytesIO(wav), "rb") as decoded:
            shape = (decoded.getnchannels(), decoded.getsampwidth(), decoded.getframerate())
            frames = decoded.readframes(decoded.getnframes())
    except (EOFError, wave.Error) as exc:
        raise JobRecordError(f"The job's decoded audio no longer reads as a WAV: {exc}") from exc
    if shape != (1, 2, _RATE) or not frames:
        raise JobRecordError(f"The job's decoded audio is {shape}, not mono 16-bit {_RATE} Hz audio.")
    pcm = np.frombuffer(frames, dtype="<i2")
    return np.ascontiguousarray(pcm.astype(np.float32) / 32767.0, dtype="<f4")


def _run_heard(stage_input: JsonObject, read: BlobReader, context: StageContext) -> StageOutput:
    heard = parse_stage(HeardStageInput, stage_input)
    samples = pcm16_samples(read(heard.audio, heard.input_sha256))
    identity = normalized_audio_identity(heard.audio_name, heard.audio_sha256, samples, _RATE)
    engine, language, revision = context.engine, heard.language, heard.revision
    if heard.text is None:
        recognized = engine.recognize(audio16k=samples, language=language, revision=revision)
        transcript = recognized.draft.transcript
        result = transcription_result(transcript, language, heard.model_id, revision, recognized.runtime, identity)
    else:
        aligned = engine.align(audio16k=samples, text=heard.text, language=language, revision=revision)
        words = list(aligned.words)
        result = alignment_result(words, heard.text, language, heard.model_id, revision, aligned.runtime, identity)
    return StageOutput(result.model_dump(mode="json"), None)


TRANSCRIBE = Kind("transcribe", uses("asr"), _run_heard, reads=reads("audio"))
ALIGN = Kind("align", uses("align"), _run_heard, reads=reads("audio"))
