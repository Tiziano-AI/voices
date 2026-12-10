"""The kinds of job: what each captures when it is submitted, what one stage's engine call does, and where it goes.

- ``preview`` speaks one line in one or more saved voices (a compare is a preview of several). Each stage keeps its
  WAV and generation-time draft as its output; the job publishes nothing.
- ``render`` speaks one line in one voice and publishes the WAV and its sidecar to the outputs.
- ``design`` designs one or more voices from descriptions (a prompt pack is several rows) and publishes each.

Speech jobs snapshot every reference at submit, so they speak with what the caller saw even when the voice is
replaced or deleted before they run. A voice or row that cannot be captured becomes a failed stage while the others
run; a request that is invalid as a whole is refused at submit. Each publication is named ``<job>.<stage>`` and
keeps a receipt, so publishing a stage again after a crash returns the first result instead of a second copy.
"""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from voices.domain.contracts import (
    OutputDraft,
    VoiceRecord,
    require_non_empty_text,
    require_optional_supported_language,
    require_supported_language,
    require_voice_id,
)
from voices.domain.engine_contracts import Engine, Role
from voices.domain.errors import InvalidInputError, JobRecordError, VoicesError
from voices.domain.speech_contracts import SpeechModelIdentity, SpeechReferenceIdentity
from voices.jobs.model import JsonObject, StageError
from voices.store import publication
from voices.store.library_store import VoiceSnapshot, encode_wav, finalize_voice_record, require_voice_save
from voices.workflow.design_voice import prepare_designed_voice
from voices.workflow.synthesize_voice import SpeechCapture, capture_speech, speak_captured

KindName = Literal["preview", "render", "design"]
# (file name, digest) -> the job file's bytes, refused when they no longer match the digest.
BlobReader = Callable[[str, str], bytes]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PreviewJob(_Contract):
    """Speak one line in each of one or more saved voices and keep every take for the caller."""

    kind: Literal["preview"] = "preview"
    voice_ids: tuple[str, ...]
    text: str
    language: str | None = None
    expected_references: dict[str, SpeechReferenceIdentity] = Field(default_factory=dict)
    expected_model: SpeechModelIdentity | None = None
    expected_languages: dict[str, str] = Field(default_factory=dict)


class RenderJob(_Contract):
    """Speak one line in one saved voice and publish it to the outputs."""

    kind: Literal["render"] = "render"
    voice_id: str
    text: str
    language: str | None = None
    model_revision: str | None = None
    expected_reference: SpeechReferenceIdentity | None = None
    expected_model: SpeechModelIdentity | None = None


class DesignRow(_Contract):
    """One voice to design; a row without its own reference text has none to speak and fails."""

    voice_id: str
    name: str | None = None
    instruct: str
    text: str | None = None
    language: str


class DesignJob(_Contract):
    """Design and save one voice per row, replacing saved voices only with ``overwrite``."""

    kind: Literal["design"] = "design"
    rows: tuple[DesignRow, ...]
    overwrite: bool = False


JobRequest = PreviewJob | RenderJob | DesignJob


class SpeechStageInput(_Contract):
    """A speech stage as captured at submit: the reference record (its WAV is the file ``reference``)."""

    voice: VoiceRecord
    reference: str
    text: str
    language: str
    model_id: str
    revision: str


class SpeechStageOutput(_Contract):
    """A spoken take's generation-time draft; its WAV is the stage's output file."""

    draft: OutputDraft


class DesignStageInput(_Contract):
    """A design row as validated at submit."""

    voice_id: str
    name: str | None
    instruct: str
    text: str
    language: str
    overwrite: bool


class DesignStageOutput(_Contract):
    """A designed voice ready to save; its reference WAV is the stage's output file."""

    voice: VoiceRecord
    overwrite: bool


@dataclass(frozen=True, slots=True)
class StageContext:
    """What stages work against: the home's engine, its library and its outputs."""

    engine: Engine
    library: Path
    out_dir: Path


@dataclass(frozen=True, slots=True)
class CapturedStage:
    """One stage's captured input, or why it could not be captured."""

    input: JsonObject | None
    error: VoicesError | None = None


@dataclass(frozen=True, slots=True)
class Capture:
    """Every stage of a new job, and the files its inputs name."""

    stages: tuple[CapturedStage, ...]
    blobs: Mapping[str, bytes]


@dataclass(frozen=True, slots=True)
class StageOutput:
    """What one engine call produced: a record and the WAV it describes."""

    output: JsonObject
    audio: bytes


@dataclass(frozen=True, slots=True)
class Kind:
    """One kind of job: the model role its stages use, how a stage runs and, for kinds that publish, where."""

    name: KindName
    role: Role
    run: Callable[[JsonObject, BlobReader, StageContext], StageOutput]
    publish: Callable[[JsonObject, bytes, str, StageContext], JsonObject] | None = None
    publication_root: Callable[[StageContext], Path] | None = None


def request_digest(request: JobRequest) -> str:
    """Identify a request by its content, so a repeated submission is recognized whatever its key order."""
    document = json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def capture(request: JobRequest, context: StageContext) -> Capture:
    """Validate a request and capture every stage's input now; refuse a request that is invalid as a whole."""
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
            checkpoints=context.engine,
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
        voice_id = require_voice_id(row.voice_id)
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


def _parse[M: BaseModel](model: type[M], data: JsonObject) -> M:
    """Read a stage record back; a record that no longer fits its kind is damaged, not a bug to retry."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise JobRecordError(f"A stage record no longer reads as a {model.__name__}: {exc}") from exc


def _run_speech(stage_input: JsonObject, read: BlobReader, context: StageContext) -> StageOutput:
    spoken = _parse(SpeechStageInput, stage_input)
    snapshot = VoiceSnapshot(spoken.voice, read(spoken.reference, spoken.voice.reference_sha256))
    capture = SpeechCapture(snapshot, spoken.text, spoken.language, spoken.model_id, spoken.revision)
    prepared = speak_captured(capture, context.engine)
    output = SpeechStageOutput(draft=prepared.output_draft)
    return StageOutput(output.model_dump(mode="json"), encode_wav(prepared.audio, prepared.sample_rate))


def _publish_render(output: JsonObject, audio: bytes, publication_id: str, context: StageContext) -> JsonObject:
    draft = _parse(SpeechStageOutput, output).draft
    published = publication.publish_render(
        context.out_dir, draft, audio, publication_id=publication_id, keep_receipt=True
    )
    return {"voice_id": draft.voice_id, "wav": published.wav_path.name, "sidecar": published.sidecar_path.name}


def _run_design(stage_input: JsonObject, _read: BlobReader, context: StageContext) -> StageOutput:
    row = _parse(DesignStageInput, stage_input)
    prepared = prepare_designed_voice(
        voice_id=row.voice_id,
        name=row.name,
        instruct=row.instruct,
        text=row.text,
        language=row.language,
        library=context.library,
        overwrite=row.overwrite,
        engine=context.engine,
    )
    wav = encode_wav(prepared.audio_data, prepared.sample_rate)
    output = DesignStageOutput(voice=finalize_voice_record(prepared.voice_draft, wav), overwrite=row.overwrite)
    return StageOutput(output.model_dump(mode="json"), wav)


def _publish_design(output: JsonObject, audio: bytes, publication_id: str, context: StageContext) -> JsonObject:
    designed = _parse(DesignStageOutput, output)
    publication.publish_voice(
        context.library,
        designed.voice,
        audio,
        overwrite=designed.overwrite,
        publication_id=publication_id,
        keep_receipt=True,
    )
    return {"voice_id": designed.voice.id}


def publication_failure(error: Exception, publication_id: str, kind: Kind, context: StageContext) -> StageError:
    """Word a failed publication so a person knows whether anything may have been published and where to look."""
    root = None if kind.publication_root is None else kind.publication_root(context)
    if isinstance(error, JobRecordError):
        note = f"Whether publication '{publication_id}' already happened is unknown: look in {root} before retrying."
        return StageError.of(error, note)
    if isinstance(error, VoicesError):
        return StageError.of(error)
    note = f"Publication '{publication_id}' may be left unfinished; the next save in {root} finishes or undoes it."
    return StageError.of(error, note)


def _outputs(context: StageContext) -> Path:
    return context.out_dir


def _library(context: StageContext) -> Path:
    return context.library


KINDS: Mapping[str, Kind] = MappingProxyType(
    {
        "preview": Kind("preview", "base", _run_speech),
        "render": Kind("render", "base", _run_speech, _publish_render, _outputs),
        "design": Kind("design", "design", _run_design, _publish_design, _library),
    }
)
