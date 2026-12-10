"""The Studio's work that is not engine work: reading the library and the outputs, parsing a prompt pack, decoding
an upload into a take or into the audio a recognition reads, publishing a take once (a preview exported, a reviewed
recording saved as a voice), saving a reviewed take sent as a file, and deleting a voice.

Engine work is queued as jobs (``voices.jobs``); this module reaches it only through the runner it is given.
"""

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path

from fastapi import UploadFile
from pydantic import ValidationError

from voices import config
from voices.domain.contracts import VoiceRecord, require_non_empty_text
from voices.domain.errors import (
    InvalidInputError,
    InvalidPromptFileError,
    JobNotFoundError,
    JobRecordError,
)
from voices.edge.contracts import (
    CloneFileForm,
    CloneReviewForm,
    CloneSaveRequest,
    HeardForm,
    PromptPackForm,
    PromptPackRow,
    RenderArtifact,
    VoiceDetail,
    VoiceSummary,
)
from voices.edge.job_views import recorded_artifact
from voices.edge.storage import StudioSpool
from voices.jobs.kind import parse_stage
from voices.jobs.model import Job, JsonObject
from voices.jobs.recognition import AlignJob, TranscribeJob
from voices.jobs.review import ReviewJob, ReviewStageOutput
from voices.jobs.runner import KEEP_ENDED, JobRunner, require_client_key
from voices.jobs.stages import SpeechStageOutput, VoiceToSave, publish_speech, save_voice
from voices.jobs.store import sha256
from voices.jobs.takes import Purpose, TakeIntent
from voices.store import publication
from voices.store.library_store import (
    list_voice_records,
    load_voice_record,
    load_voice_snapshot,
    require_voice_save,
    voice_save_outcome,
)
from voices.store.output_store import list_output_artifacts, output_artifact_for_name
from voices.util.prompt_loader import load_prompts
from voices.util.slug import display_name_from_voice_id
from voices.workflow.clone_voice import clone_reference_voice, decode_upload_take, prepare_clone_voice
from voices.workflow.transcribe_speech import decode_upload_16k

MISSING_TXT_SHARED_TEXT = "A .txt prompt pack needs Shared text: every row uses it as its reference text."
EXPORTED_ELSEWHERE = "This take was already exported."
SAVED_DIFFERENTLY = "This take was already saved as a voice. Record or import it again to save it differently."
DELETE_STEM = "delete"  # A delete's publication id is ``delete.<32 hex of its client key's digest>``.


@dataclass(frozen=True, slots=True)
class StudioContext:
    """One Studio process: the job runner it owns (with its library and outputs) and its private temp folder."""

    runner: JobRunner
    spool: StudioSpool

    @property
    def library(self) -> Path:
        return self.runner.context.library

    @property
    def out_dir(self) -> Path:
        return self.runner.context.out_dir

    def close(self) -> None:
        """Close what building the app opened: stop the runner, then remove the temporary folder. A repeat does
        nothing more, so whoever built the app closes it even when its lifespan never ran, or ran and closed it."""
        try:
            self.runner.close()
        finally:
            self.spool.close()


def summary_from_record(record: VoiceRecord) -> VoiceSummary:
    """Project one persisted voice into the rack summary contract."""
    return VoiceSummary(
        id=record.id,
        name=record.name,
        language=record.language,
        source_kind=record.source_kind(),
        description=record.description(),
        created_at=record.created_at,
        reference_sha256=record.reference_sha256,
        reference_text_sha256=record.reference_text_sha256,
        generation=record.generation,
    )


def detail_from_record(record: VoiceRecord) -> VoiceDetail:
    """Project one persisted voice into the inspector detail contract."""
    return VoiceDetail(
        summary=summary_from_record(record),
        record=record,
        reference_text=record.reference_text,
        reference_audio_url=f"/api/voices/{record.id}/reference-audio",
    )


def list_voice_summaries(library: Path) -> list[VoiceSummary]:
    """Return the full playable rack projection."""
    return [summary_from_record(record) for record in list_voice_records(library)]


def load_voice_detail(library: Path, voice_id: str) -> VoiceDetail:
    """Return one inspector detail payload."""
    return detail_from_record(load_voice_record(library, voice_id))


def _write_upload(upload: UploadFile, destination: Path) -> str:
    """Copy one parsed upload into its attempt folder, refusing more than the upload cap; return its digest."""
    upload.file.seek(0)
    total_bytes = 0
    digest = hashlib.sha256()
    with destination.open("wb") as output_file:
        while chunk := upload.file.read(1_048_576):
            total_bytes += len(chunk)
            if total_bytes > config.MAX_UPLOAD_BYTES:
                max_upload_mib = config.MAX_UPLOAD_BYTES // (1024 * 1024)
                raise InvalidInputError(f"Upload exceeds the {max_upload_mib} MiB local limit.")
            output_file.write(chunk)
            digest.update(chunk)
    return digest.hexdigest()


def parse_prompt_pack(context: StudioContext, upload: UploadFile, form: PromptPackForm) -> list[PromptPackRow]:
    """Parse one uploaded prompt pack into the voices it would design; nothing is designed or saved."""
    suffix = Path(upload.filename or "prompts").suffix
    if suffix not in {".jsonl", ".txt"}:
        raise InvalidPromptFileError("Unsupported prompt file format. Use .jsonl or .txt.")
    if suffix == ".txt" and form.text is None:
        raise InvalidPromptFileError(MISSING_TXT_SHARED_TEXT)
    with context.spool.attempt() as attempt:
        prompt_path = attempt / f"upload{suffix}"
        _write_upload(upload, prompt_path)
        prompts = load_prompts(prompt_path, default_text=form.text, default_language=form.language)
    return [
        PromptPackRow(
            voice_id=prompt.id,
            name=prompt.name or display_name_from_voice_id(prompt.id),
            instruct=prompt.instruct,
            reference_text=prompt.text or form.text,
            language=prompt.language or form.language,
            save=voice_save_outcome(context.library, prompt.id, overwrite=form.overwrite),
        )
        for prompt in prompts
    ]


def decode_review_upload(context: StudioContext, upload: UploadFile, form: CloneReviewForm) -> tuple[ReviewJob, bytes]:
    """Decode one uploaded or browser-recorded clip into the take a review job keeps, and the job's request.

    The upload lives only in its attempt folder for this request; review and save read only the decoded WAV.
    """
    fallback_name = Path(upload.filename or "voice").stem.replace("_", " ").replace("-", " ").strip() or "Voice"
    with context.spool.attempt() as attempt:
        source = attempt / "upload"
        _write_upload(upload, source)
        take = decode_upload_take(upload=source, workdir=attempt, review_policy=form.review_policy)
    request = ReviewJob(
        take_sha256=sha256(take.wav),
        duration_seconds=take.duration_seconds,
        language=form.language,
        review_policy=form.review_policy,
        transcript=form.transcript,
        requested_name=form.name,
        requested_voice_id=form.voice_id,
        fallback_name=fallback_name,
    )
    return request, take.wav


def decode_heard_upload(
    context: StudioContext, upload: UploadFile, form: HeardForm, kind: str
) -> tuple[TranscribeJob | AlignJob, bytes]:
    """Decode one uploaded clip into the 16 kHz WAV a ``transcribe`` or ``align`` job reads, and the job's request.

    The model pin and the text are checked first, so a request the job would refuse decodes nothing. The upload
    lives only in its attempt folder for this request; the job keeps its name, its digest and the decoded WAV.
    """
    revision = form.model_revision
    if kind == "transcribe" and revision is None:
        raise InvalidInputError("Transcription requires an explicit ASR model revision.")
    context.runner.context.engine.model("asr" if kind == "transcribe" else "align", revision)
    if kind == "align":
        require_non_empty_text("Text", form.text or "")
    name = Path(upload.filename or "audio").name
    with context.spool.attempt() as attempt:
        source = attempt / "upload"
        digest = _write_upload(upload, source)
        wav = decode_upload_16k(upload=source, workdir=attempt)
    decoded, language, text = sha256(wav), form.language, form.text or ""
    if kind == "transcribe" and revision is not None:
        heard = TranscribeJob(
            audio_name=name, audio_sha256=digest, input_sha256=decoded, language=language, model_revision=revision
        )
        return heard, wav
    aligned = AlignJob(
        audio_name=name,
        audio_sha256=digest,
        input_sha256=decoded,
        language=language,
        text=text,
        model_revision=revision,
    )
    return aligned, wav


def save_clone_file(context: StudioContext, upload: UploadFile, form: CloneFileForm) -> VoiceDetail:
    """Save a reviewed take, sent as a file, as a clone voice for this home's Base, as ``voices clone save`` does.

    An id the library would refuse is refused before the take is decoded, in the bounded CPU child, as any upload.
    """
    require_voice_save(context.library, form.voice_id, overwrite=form.overwrite)
    with context.spool.attempt() as attempt:
        source = attempt / "upload"
        _write_upload(upload, source)
        take = attempt / "take.wav"
        take.write_bytes(decode_upload_take(upload=source, workdir=attempt, review_policy="import").wav)
        record = clone_reference_voice(
            voice_id=form.voice_id,
            name=form.name,
            audio_path=take,
            transcript=form.transcript,
            language=form.language,
            library=context.library,
            overwrite=form.overwrite,
            engine=context.runner.context.engine,
        )
    return detail_from_record(record)


def list_outputs(out_dir: Path, voice_id: str, name: str | None) -> list[RenderArtifact]:
    """One voice's outputs pairs, newest first, as ``voices outputs list`` reads them; with ``name`` (a WAV or
    sidecar file name) only that pair, as ``voices outputs show`` reads it."""
    if name is None:
        found = list_output_artifacts(out_dir, voice_id)
    else:
        found = [output_artifact_for_name(out_dir, voice_id, name)]
    return [
        RenderArtifact(
            record=artifact.record,
            audio_url=f"/api/outputs/{voice_id}/{artifact.wav_path.name}",
            sidecar_url=f"/api/outputs/{voice_id}/{artifact.sidecar_path.name}",
        )
        for artifact in found
    ]


def export_preview_take(context: StudioContext, job_id: str, index: int) -> RenderArtifact:
    """Save one preview take to the outputs exactly as it was generated, once; a repeat returns the pair the first
    export published, as recorded, even once that pair has been moved or removed."""
    job = context.runner.get(job_id)
    if job.kind != "preview":
        raise JobNotFoundError(f"Job {job_id} is not a preview, so it has no take to export.")
    stages = context.runner.context
    export = Purpose(
        name="export",
        root=context.out_dir,
        prepare=TakeIntent,  # The take and its generation-time draft are already fixed.
        publish=lambda intent, publication_id: publish_speech(intent.record, intent.audio, publication_id, stages),
        spent=EXPORTED_ELSEWHERE,
    )
    published = context.runner.takes.publish(job_id, index, "export", export)
    return recorded_artifact(parse_stage(SpeechStageOutput, job.stages[index].output or {}).draft, published)


def save_reviewed_take(context: StudioContext, request: CloneSaveRequest) -> VoiceDetail:
    """Save a reviewed take as a clone voice, once; repeating the same save returns that voice.

    The voice (its record with its creation time, and its reference WAV) is fixed and kept with the take before it
    is saved, so a save repeated after a crash saves that same voice again rather than a new one.
    """
    job = _finished_review(context.runner.get(request.review_job_id))
    asked = json.dumps(request.model_dump(mode="json", exclude={"review_job_id"}), sort_keys=True)
    stages = context.runner.context

    def prepare(output: JsonObject, audio: bytes) -> TakeIntent:
        reviewed = parse_stage(ReviewStageOutput, output)
        with context.spool.attempt() as attempt:
            take = attempt / "take.wav"
            take.write_bytes(audio)
            voice = prepare_clone_voice(
                voice_id=request.voice_id,
                name=request.name,
                audio_path=take,
                transcript=request.transcript,
                language=reviewed.draft.language,
                library=context.library,
                overwrite=request.overwrite,
                engine=stages.engine,
            )
        saving = VoiceToSave(voice=voice.record, overwrite=request.overwrite)
        return TakeIntent(saving.model_dump(mode="json"), voice.reference_wav)

    def publish(intent: TakeIntent, publication_id: str) -> JsonObject:
        """Save the voice, recording it whole: a repeat answers with this voice, whatever holds its id by then."""
        return {**save_voice(intent.record, intent.audio, publication_id, stages), "voice": intent.record["voice"]}

    save = Purpose(name="save", root=context.library, prepare=prepare, publish=publish, spent=SAVED_DIFFERENTLY)
    saved = context.runner.takes.publish(job.id, 0, hashlib.sha256(asked.encode()).hexdigest(), save)
    try:
        return detail_from_record(VoiceRecord.model_validate(saved.get("voice")))
    except ValidationError as exc:
        raise JobRecordError(f"Job {job.id} recorded a saved voice this Studio cannot read: {exc}") from exc


def _finished_review(job: Job) -> Job:
    if job.kind != "review":
        raise JobNotFoundError(f"Job {job.id} is not a review, so it has no take to save.")
    if job.state != "done":
        raise InvalidInputError("This take's review has not finished, so it cannot be saved yet.")
    return job


def delete_voice(
    context: StudioContext, voice_id: str, *, generation: str, client_key: str, now: float | None = None
) -> None:
    """Delete the saved voice its caller read as ``generation``, once per ``client_key``.

    A repeat of the key (its answer was lost) is answered from the first delete's receipt, so it never deletes a
    voice saved again under that id since; a new key for a voice saved again is refused. Receipts go once they are
    as old as an ended job (``now``, seconds since the epoch, is the clock).
    """
    key = hashlib.sha256(require_client_key(client_key).encode("utf-8")).hexdigest()[:32]
    kept_since = (time.time() if now is None else now) - KEEP_ENDED.total_seconds()
    publication.forget_older(context.library, DELETE_STEM, before=kept_since)
    publication.delete_voice(
        context.library, voice_id, generation=generation, publication_id=f"{DELETE_STEM}.{key}", keep_receipt=True
    )


def reference_audio_bytes(library: Path, voice_id: str) -> bytes:
    """Return the WAV from one fully validated, coherent reference capture."""
    return load_voice_snapshot(library, voice_id).reference_audio
