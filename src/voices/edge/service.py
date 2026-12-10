"""The Studio's work that is not engine work: reading the library, parsing a prompt pack, decoding an upload into
a take, publishing a take once (a preview exported, a reviewed recording saved as a voice) and deleting a voice.

Engine work is queued as jobs (``voices.jobs``); this module reaches it only through the runner it is given.
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from fastapi import UploadFile

from voices import config
from voices.domain.contracts import VoiceRecord
from voices.domain.errors import (
    InvalidInputError,
    InvalidOutputEntryError,
    InvalidPromptFileError,
    JobNotFoundError,
)
from voices.edge.contracts import (
    CloneReviewForm,
    CloneSaveRequest,
    PromptPackForm,
    PromptPackRow,
    RenderArtifact,
    VoiceDetail,
    VoiceSummary,
)
from voices.edge.job_views import output_artifact
from voices.edge.storage import StudioSpool
from voices.jobs.kind import parse_stage
from voices.jobs.model import Job, JsonObject
from voices.jobs.review import ReviewJob, ReviewStageOutput
from voices.jobs.runner import JobRunner
from voices.jobs.stages import publish_speech
from voices.jobs.store import sha256
from voices.store import publication
from voices.store.library_store import list_voice_records, load_voice_record, load_voice_snapshot, voice_save_outcome
from voices.util.prompt_loader import load_prompts
from voices.util.slug import display_name_from_voice_id
from voices.workflow.clone_voice import clone_reference_voice, decode_upload_take

MISSING_TXT_SHARED_TEXT = "A .txt prompt pack needs Shared text: every row uses it as its reference text."
EXPORTED_ELSEWHERE = "This take was already exported."
SAVED_DIFFERENTLY = "This take was already saved as a voice. Record or import it again to save it differently."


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


def _write_upload(upload: UploadFile, destination: Path) -> None:
    """Copy one parsed upload into its attempt folder, refusing more than the upload cap."""
    upload.file.seek(0)
    total_bytes = 0
    with destination.open("wb") as output_file:
        while chunk := upload.file.read(1_048_576):
            total_bytes += len(chunk)
            if total_bytes > config.MAX_UPLOAD_BYTES:
                max_upload_mib = config.MAX_UPLOAD_BYTES // (1024 * 1024)
                raise InvalidInputError(f"Upload exceeds the {max_upload_mib} MiB local limit.")
            output_file.write(chunk)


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


def export_preview_take(context: StudioContext, job_id: str, index: int) -> RenderArtifact:
    """Save one preview take to the outputs exactly as it was generated, once; a repeat returns that pair."""
    if context.runner.get(job_id).kind != "preview":
        raise JobNotFoundError(f"Job {job_id} is not a preview, so it has no take to export.")

    def publish(output: JsonObject, audio: bytes, publication_id: str) -> JsonObject:
        return publish_speech(output, audio, publication_id, context.runner.context)

    published = context.runner.takes.publish(
        job_id, index, "export", "export", publish, context.out_dir, EXPORTED_ELSEWHERE
    )
    artifact = output_artifact(context.out_dir, published)
    if artifact is None:
        raise InvalidOutputEntryError("The exported take is no longer in the outputs folder.")
    return artifact


def save_reviewed_take(context: StudioContext, request: CloneSaveRequest) -> VoiceDetail:
    """Save a reviewed take as a clone voice, once; repeating the same save returns that voice."""
    job = _finished_review(context.runner.get(request.review_job_id))
    asked = json.dumps(request.model_dump(mode="json", exclude={"review_job_id"}), sort_keys=True)

    def publish(output: JsonObject, audio: bytes, publication_id: str) -> JsonObject:
        reviewed = parse_stage(ReviewStageOutput, output)
        with context.spool.attempt() as attempt:
            take = attempt / "take.wav"
            take.write_bytes(audio)
            record = clone_reference_voice(
                voice_id=request.voice_id,
                name=request.name,
                audio_path=take,
                transcript=request.transcript,
                language=reviewed.draft.language,
                library=context.library,
                overwrite=request.overwrite,
                engine=context.runner.context.engine,
                publication_id=publication_id,
                keep_receipt=True,
            )
        return {"voice_id": record.id}

    saved = context.runner.takes.publish(
        job.id, 0, "save", hashlib.sha256(asked.encode()).hexdigest(), publish, context.library, SAVED_DIFFERENTLY
    )
    return load_voice_detail(context.library, str(saved["voice_id"]))


def _finished_review(job: Job) -> Job:
    if job.kind != "review":
        raise JobNotFoundError(f"Job {job.id} is not a review, so it has no take to save.")
    if job.state != "done":
        raise InvalidInputError("This take's review has not finished, so it cannot be saved yet.")
    return job


def delete_voice(context: StudioContext, voice_id: str) -> None:
    """Delete one saved voice from the library."""
    publication.delete_voice(context.library, voice_id, publication_id=publication.new_publication_id())


def reference_audio_bytes(library: Path, voice_id: str) -> bytes:
    """Return the WAV from one fully validated, coherent reference capture."""
    return load_voice_snapshot(library, voice_id).reference_audio
