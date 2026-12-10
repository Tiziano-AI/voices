"""The kinds of job: what each captures when it is submitted, what one stage's engine call does, and where it goes.

- ``preview`` speaks one line in one or more saved voices (a compare is a preview of several). Each stage keeps its
  WAV and generation-time draft as its output; the job publishes nothing.
- ``render`` speaks one line in one voice and publishes the WAV and its sidecar to the outputs.
- ``design`` designs one or more voices from descriptions (a prompt pack is several rows) and publishes each.
- ``review`` transcribes one recorded or imported take for a person to review (``voices.jobs.review``).
- ``transcribe`` and ``align`` recognize or align audio a caller sent (``voices.jobs.recognition``).

Speech jobs snapshot every reference at submit, so they speak with what the caller saw even when the voice is
replaced or deleted before they run. A voice or row that cannot be captured becomes a failed stage while the others
run; a request that is invalid as a whole is refused at submit. Each publication is named ``<job>.<stage>`` and
keeps a receipt, so publishing a stage again after a crash returns the first result instead of a second copy.
"""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from pydantic import Field

from voices.domain.contracts import (
    OutputDraft,
    VoiceRecord,
    require_non_empty_text,
    require_optional_supported_language,
    require_supported_language,
    require_voice_id,
)
from voices.domain.errors import InvalidInputError, JobRecordError, VoicesError
from voices.domain.speech_contracts import SpeechModelIdentity, SpeechReferenceIdentity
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
from voices.jobs.model import JsonObject, StageError
from voices.jobs.recognition import ALIGN, TRANSCRIBE, AlignJob, TranscribeJob, capture_heard
from voices.jobs.review import REVIEW, ReviewJob, capture_review
from voices.store import publication
from voices.store.library_store import VoiceSnapshot, encode_wav, finalize_voice_record, require_voice_save
from voices.workflow.clone_voice import suggest_voice_id
from voices.workflow.design_voice import prepare_designed_voice
from voices.workflow.synthesize_voice import SpeechCapture, capture_speech, speak_captured, speech_checkpoints


class PreviewJob(Contract):
    """Speak one line in each of one or more saved voices and keep every take for the caller."""

    kind: Literal["preview"] = "preview"
    voice_ids: tuple[str, ...]
    text: str
    language: str | None = None
    expected_references: dict[str, SpeechReferenceIdentity] = Field(default_factory=dict)
    expected_model: SpeechModelIdentity | None = None
    expected_languages: dict[str, str] = Field(default_factory=dict)


class RenderJob(Contract):
    """Speak one line in one saved voice and publish it to the outputs."""

    kind: Literal["render"] = "render"
    voice_id: str
    text: str
    language: str | None = None
    model_revision: str | None = None
    expected_reference: SpeechReferenceIdentity | None = None
    expected_model: SpeechModelIdentity | None = None


class DesignRow(Contract):
    """One voice to design; a row without its own reference text has none to speak and fails.

    A row without an id is saved under the first free id its name suggests, chosen at submit.
    """

    voice_id: str | None = None
    name: str | None = None
    instruct: str
    text: str | None = None
    language: str


class DesignJob(Contract):
    """Design and save one voice per row, replacing saved voices only with ``overwrite``."""

    kind: Literal["design"] = "design"
    rows: tuple[DesignRow, ...]
    overwrite: bool = False


JobRequest = PreviewJob | RenderJob | DesignJob | ReviewJob | TranscribeJob | AlignJob


class SpeechStageInput(Contract):
    """A speech stage as captured at submit: the reference record (its WAV is the file ``reference``)."""

    voice: VoiceRecord
    reference: str
    text: str
    language: str
    model_id: str
    revision: str


class SpeechStageOutput(Contract):
    """A spoken take's generation-time draft; its WAV is the stage's output file."""

    draft: OutputDraft


class DesignStageInput(Contract):
    """A design row as validated at submit."""

    voice_id: str
    name: str | None
    instruct: str
    text: str
    language: str
    overwrite: bool


class VoiceToSave(Contract):
    """A voice ready to save, designed or cloned; its reference WAV travels beside it (a design stage's output)."""

    voice: VoiceRecord
    overwrite: bool


def request_digest(request: JobRequest) -> str:
    """Identify a request by its content, so a repeated submission is recognized whatever its key order."""
    document = json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def capture(request: JobRequest, context: StageContext, attachment: bytes | None = None) -> Capture:
    """Validate a request and capture every stage's input now; refuse a request that is invalid as a whole.

    ``attachment`` is the one file a request may carry: a review's take, or the decoded audio a recognition or an
    alignment reads. Other kinds refuse one.
    """
    if isinstance(request, ReviewJob):
        return capture_review(request, attachment)
    if isinstance(request, (TranscribeJob, AlignJob)):
        return capture_heard(request, attachment, context)
    if attachment is not None:
        raise InvalidInputError(f"A {request.kind} job takes no attached file.")
    blobs: dict[str, bytes] = {}
    if isinstance(request, DesignJob):
        if not request.rows:
            raise InvalidInputError("A design job needs at least one voice to design.")
        stages = tuple(_capture_design(row, request.overwrite, context) for row in request.rows)
        return Capture(stages, blobs)
    text = require_non_empty_text("text", request.text)
    language = require_optional_supported_language(request.language)
    if isinstance(request, RenderJob):
        stage = _capture_speech(
            blobs,
            context,
            voice_id=request.voice_id,
            text=text,
            language=language,
            model_revision=request.model_revision,
            expected_reference=request.expected_reference,
            expected_model=request.expected_model,
        )
        return Capture((stage,), blobs)
    if not request.voice_ids:
        raise InvalidInputError("A preview needs at least one voice.")
    stages = tuple(
        _capture_speech(
            blobs,
            context,
            voice_id=voice_id,
            text=text,
            language=language,
            expected_reference=request.expected_references.get(voice_id),
            expected_model=request.expected_model,
            expected_language=request.expected_languages.get(voice_id),
        )
        for voice_id in request.voice_ids
    )
    return Capture(stages, blobs)


def _capture_speech(
    blobs: dict[str, bytes],
    context: StageContext,
    *,
    voice_id: str,
    text: str,
    language: str | None,
    model_revision: str | None = None,
    expected_reference: SpeechReferenceIdentity | None = None,
    expected_model: SpeechModelIdentity | None = None,
    expected_language: str | None = None,
) -> CapturedStage:
    try:
        captured = capture_speech(
            voice_id=voice_id,
            text=text,
            language=language,
            library=context.library,
            model_revision=model_revision,
            expected_reference=expected_reference,
            expected_model=expected_model,
            expected_language=expected_language,
            checkpoints=speech_checkpoints(context.engine, context.compute),
        )
    except VoicesError as exc:
        return CapturedStage(None, exc)
    record = captured.snapshot.record
    name = f"ref-{record.reference_sha256}.wav"
    blobs[name] = captured.snapshot.reference_audio
    stage = SpeechStageInput(
        voice=record,
        reference=name,
        text=captured.text,
        language=captured.language,
        model_id=captured.model_id,
        revision=captured.revision,
    )
    return CapturedStage(stage.model_dump(mode="json"))


def _capture_design(row: DesignRow, overwrite: bool, context: StageContext) -> CapturedStage:
    try:
        if row.voice_id is None and not (row.name or "").strip():
            raise InvalidInputError("A voice to design needs an id or a name.")
        voice_id = require_voice_id(row.voice_id or suggest_voice_id(context.library, row.name or ""))
        language = require_supported_language(row.language)
        instruct = require_non_empty_text("voice design prompt", row.instruct)
        if row.text is None:
            raise InvalidInputError("No reference text: give this voice its own line or a shared one.")
        text = require_non_empty_text("reference text", row.text)
        require_voice_save(context.library, voice_id, overwrite=overwrite)
    except VoicesError as exc:
        return CapturedStage(None, exc)
    stage = DesignStageInput(
        voice_id=voice_id, name=row.name, instruct=instruct, text=text, language=language, overwrite=overwrite
    )
    return CapturedStage(stage.model_dump(mode="json"))


def _run_speech(stage_input: JsonObject, read: BlobReader, context: StageContext) -> StageOutput:
    spoken = parse_stage(SpeechStageInput, stage_input)
    snapshot = VoiceSnapshot(spoken.voice, read(spoken.reference, spoken.voice.reference_sha256))
    capture = SpeechCapture(snapshot, spoken.text, spoken.language, spoken.model_id, spoken.revision)
    prepared = speak_captured(capture, context.engine, context.compute)
    output = SpeechStageOutput(draft=prepared.output_draft)
    return StageOutput(output.model_dump(mode="json"), encode_wav(prepared.audio, prepared.sample_rate))


def publish_speech(output: JsonObject, audio: bytes, publication_id: str, context: StageContext) -> JsonObject:
    """Publish a spoken take and its sidecar to the outputs, as a render or as an exported preview take."""
    draft = parse_stage(SpeechStageOutput, output).draft
    published = publication.publish_render(
        context.out_dir, draft, audio, publication_id=publication_id, keep_receipt=True
    )
    return {"voice_id": draft.voice_id, "wav": published.wav_path.name, "sidecar": published.sidecar_path.name}


def _run_design(stage_input: JsonObject, _read: BlobReader, context: StageContext) -> StageOutput:
    row = parse_stage(DesignStageInput, stage_input)
    prepared = prepare_designed_voice(
        voice_id=row.voice_id,
        name=row.name,
        instruct=row.instruct,
        text=row.text,
        language=row.language,
        library=context.library,
        overwrite=row.overwrite,
        engine=context.engine,
        compute=context.compute,
    )
    wav = encode_wav(prepared.audio_data, prepared.sample_rate)
    output = VoiceToSave(voice=finalize_voice_record(prepared.voice_draft, wav), overwrite=row.overwrite)
    return StageOutput(output.model_dump(mode="json"), wav)


def save_voice(output: JsonObject, audio: bytes, publication_id: str, context: StageContext) -> JsonObject:
    """Save a voice to the library, as a designed voice or as a reviewed take saved as a clone."""
    saving = parse_stage(VoiceToSave, output)
    publication.publish_voice(
        context.library,
        saving.voice,
        audio,
        overwrite=saving.overwrite,
        publication_id=publication_id,
        keep_receipt=True,
    )
    return {"voice_id": saving.voice.id}


def publication_failure(error: Exception) -> StageError:
    """Word a publication that failed, recorded only once settling it showed nothing of it was published: a product
    refusal says so itself; anything else is told that nothing was published."""
    if isinstance(error, VoicesError) and not isinstance(error, JobRecordError):
        return StageError.of(error)
    return StageError.of(error, "Nothing of it was published.")


def published_result(found: publication.Receipt) -> JsonObject:
    """What a stage records for a publication an earlier attempt finished, read back from its receipt: the same
    result :func:`publish_speech` or :func:`save_voice` returns."""
    if found.kind == "render":
        return {"voice_id": found.voice_id, "wav": found.wav, "sidecar": found.sidecar}
    return {"voice_id": found.voice_id}


def _outputs(context: StageContext) -> Path:
    return context.out_dir


def _library(context: StageContext) -> Path:
    return context.library


KINDS: Mapping[str, Kind] = MappingProxyType(
    {
        "preview": Kind("preview", uses("base"), _run_speech, reads=reads("reference")),
        "render": Kind("render", uses("base"), _run_speech, publish_speech, _outputs, reads=reads("reference")),
        "design": Kind("design", uses("design"), _run_design, save_voice, _library),
        "review": REVIEW,
        "transcribe": TRANSCRIBE,
        "align": ALIGN,
    }
)
