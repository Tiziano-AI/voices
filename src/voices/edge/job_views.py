"""How a job looks over HTTP: its state, why it waits and for how long, and what each stage produced.

A view carries ``observed_at`` (the Studio's clock when it was read) beside each ``since``, so a client shows how
long a job has waited without trusting its own clock, and ``ahead``, the jobs submitted before it that have not
ended. ``reason`` says why a queued job waits; while the queue is paused because its store cannot record progress,
every job that has not ended shows that instead (``queue_stalled``), whatever state it last recorded.
``cancel_held`` says its cancel is honoured but not yet recorded, because the store cannot record it. A stage
shows what its kind produced once there is something to show: a preview's take (and the outputs pair it was
exported to), a render's outputs pair, a designed voice (its id and its record as saved), a review's draft (and the
voice its take was saved as), or a recognition's or an alignment's result document.

A view is projected from the job's record alone, never from the library or the outputs: an outputs pair is the
names its publication recorded with the sidecar its recorded draft made, and a designed voice the record its stage
saved. Shaping a view therefore reads no file, so it never stalls the event loop that answers it, and a finished
job keeps reporting what it made even once that pair or voice is moved, replaced or deleted.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue

from voices.domain.alignment_contracts import AlignmentResult
from voices.domain.contracts import OutputDraft, VoiceRecord
from voices.domain.errors import JobRecordError
from voices.domain.speech_contracts import SpeechInput
from voices.domain.transcription_contracts import TranscriptionResult
from voices.edge.contracts import CloneReviewDraft, PreviewClip, RenderArtifact
from voices.jobs.kind import parse_stage
from voices.jobs.loop import Stall
from voices.jobs.model import Job, JobState, JsonObject, Stage, StageState, WaitCode
from voices.jobs.review import ReviewStageOutput
from voices.jobs.stages import SpeechStageOutput, VoiceToSave

QUEUE_STALLED = "queue_stalled"


class _View(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class JobSubmission(BaseModel):
    """A JSON job submission: the client's key for it (a repeat returns the same job) and the kind's request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    client_key: str
    request: dict[str, object]


class WaitView(_View):
    """Why a job waits, who holds what it waits for when known, and since when."""

    code: WaitCode | Literal["queue_stalled"]
    text: str
    holder: str | None
    since: datetime


class StageErrorView(_View):
    """Why a stage failed: the product error's code and its message."""

    code: str
    message: str


class StageView(_View):
    """One stage of a job and, once it exists, what it produced for its kind."""

    index: int
    state: StageState
    since: datetime
    error: StageErrorView | None = None
    clip: PreviewClip | None = None
    artifact: RenderArtifact | None = None
    voice_id: str | None = None
    voice: VoiceRecord | None = None
    review: CloneReviewDraft | None = None
    transcription: TranscriptionResult | None = None
    alignment: AlignmentResult | None = None


class JobView(_View):
    """One job as the Studio shows it."""

    id: str
    kind: str
    state: JobState
    since: datetime
    submitted_at: datetime
    revision: int
    cancel_requested: bool
    cancel_held: bool
    reason: WaitView | None
    ahead: int
    observed_at: datetime
    stages: list[StageView]


def job_views(
    jobs: list[Job],
    selected: list[Job],
    now: datetime,
    stall: Stall | None = None,
    held: frozenset[str] = frozenset(),
) -> list[JobView]:
    """Project ``selected`` jobs; ``jobs`` is every kept job, in submit order, to count what is ahead of each.

    ``stall`` is why the queue is paused, if it is; ``held`` the jobs whose state is shown but not yet recorded.
    """
    open_sequences = [job.sequence for job in jobs if not job.ended]
    stalled = None if stall is None else WaitView(code=QUEUE_STALLED, text=stall.text, holder=None, since=stall.since)
    return [
        _job_view(job, sum(sequence < job.sequence for sequence in open_sequences), now, stalled, held)
        for job in selected
    ]


def published_artifact(draft: OutputDraft, published: JsonValue) -> RenderArtifact | None:
    """The outputs pair a publication recorded, with the sidecar its draft made, read from no folder: what was
    published then, wherever that pair is now; None while it recorded none (nothing published, or an intent)."""
    if not isinstance(published, dict):
        return None
    wav, sidecar = published.get("wav"), published.get("sidecar")
    if not (isinstance(wav, str) and isinstance(sidecar, str)):
        return None
    return RenderArtifact(
        record=draft.record(wav),
        audio_url=f"/api/outputs/{draft.voice_id}/{wav}",
        sidecar_url=f"/api/outputs/{draft.voice_id}/{sidecar}",
    )


def recorded_artifact(draft: OutputDraft, published: JsonObject) -> RenderArtifact:
    """The outputs pair a take's publication recorded (:func:`published_artifact`), which it must have recorded."""
    artifact = published_artifact(draft, published)
    if artifact is None:
        raise JobRecordError(f"A publication of {draft.voice_id}'s take recorded no outputs pair it can name.")
    return artifact


def _job_view(job: Job, ahead: int, now: datetime, stalled: WaitView | None, held: frozenset[str]) -> JobView:
    reason = None if job.reason is None or job.state != "queued" else WaitView(**job.reason.model_dump())
    return JobView(
        id=job.id,
        kind=job.kind,
        state=job.state,
        since=job.since,
        submitted_at=job.submitted_at,
        revision=job.revision,
        cancel_requested=job.cancel_requested,
        cancel_held=job.cancel_requested and job.id in held,
        reason=reason if stalled is None or job.ended else stalled,
        ahead=ahead if job.state == "queued" else 0,
        observed_at=now,
        stages=[_stage_view(job, stage) for stage in job.stages],
    )


def _stage_view(job: Job, stage: Stage) -> StageView:
    error = None if stage.error is None else StageErrorView(code=stage.error.code, message=stage.error.message)
    view = StageView(index=stage.index, state=stage.state, since=stage.since, error=error)
    if stage.state != "done" or stage.output is None:
        return view
    result: JsonObject = stage.result or {}
    if job.kind == "render":
        draft = parse_stage(SpeechStageOutput, stage.output).draft
        return view.model_copy(update={"artifact": published_artifact(draft, result)})
    if job.kind == "design":
        voice_id = result.get("voice_id")
        saved = parse_stage(VoiceToSave, stage.output).voice  # Exactly what its publication saved.
        return view.model_copy(update={"voice_id": voice_id if isinstance(voice_id, str) else None, "voice": saved})
    if job.kind == "transcribe":
        return view.model_copy(update={"transcription": parse_stage(TranscriptionResult, stage.output)})
    if job.kind == "align":
        return view.model_copy(update={"alignment": parse_stage(AlignmentResult, stage.output)})
    audio_url = f"/api/jobs/{job.id}/stages/{stage.index}/audio"
    if job.kind == "preview":
        draft = parse_stage(SpeechStageOutput, stage.output).draft
        clip = PreviewClip(
            id=f"{job.id}.{stage.index}",
            job_id=job.id,
            stage=stage.index,
            voice_id=draft.voice_id,
            kind="generated",
            language=draft.language,
            audio_url=audio_url,
            input=SpeechInput(
                voice_id=draft.voice_id,
                text=draft.text,
                language=draft.language,
                base_model_id=draft.base_model_id,
                base_model_revision=draft.base_model_revision,
                reference_sha256=draft.reference_sha256,
                reference_text_sha256=draft.reference_text_sha256,
            ),
        )
        return view.model_copy(update={"clip": clip, "artifact": published_artifact(draft, result.get("export"))})
    reviewed = parse_stage(ReviewStageOutput, stage.output)
    saved = result.get("save")
    review = CloneReviewDraft(
        job_id=job.id,
        suggested_voice_id=reviewed.suggested_voice_id,
        transcript=reviewed.draft.transcript,
        language=reviewed.draft.language,
        duration_seconds=reviewed.draft.duration_seconds,
        segments=reviewed.draft.segments,
        audio_url=audio_url,
    )
    voice_id = saved.get("voice_id") if isinstance(saved, dict) else None
    return view.model_copy(update={"review": review, "voice_id": voice_id if isinstance(voice_id, str) else None})
