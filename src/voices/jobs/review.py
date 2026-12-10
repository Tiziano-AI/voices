"""The ``review`` kind: one recorded or imported take turned into a transcript a person reviews before saving.

The Studio decodes an upload into the 24 kHz mono 16-bit WAV that review and save read, then submits it with the
request as the job's take (``take-<sha256>.wav``); nothing else of the upload reaches the job. The stage transcribes
the take with the home's ASR model, or keeps the transcript the caller supplied without engine work, and suggests a
free voice id. Its output keeps the review draft and the take, which stays playable and can be saved as a voice
once, on the person's word (see ``voices.jobs.takes``).
"""

import tempfile
from pathlib import Path
from typing import Literal

from voices.domain.contracts import require_supported_language
from voices.domain.create_contracts import CloneReviewRequest, TranscriptionDraft
from voices.domain.engine_contracts import Role
from voices.domain.errors import InvalidInputError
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
)
from voices.jobs.model import JsonObject
from voices.jobs.store import sha256
from voices.workflow.clone_voice import review_take

ReviewPolicy = Literal["import", "record_guided", "record_free"]


class ReviewJob(Contract):
    """Review one take: its digest names the WAV submitted with the request."""

    kind: Literal["review"] = "review"
    take_sha256: str
    duration_seconds: float
    language: str
    review_policy: ReviewPolicy = "import"
    transcript: str | None = None
    requested_name: str | None = None
    requested_voice_id: str | None = None
    fallback_name: str


class ReviewStageInput(Contract):
    """A review as captured at submit: the take's file and what the review was asked for."""

    take: str
    take_sha256: str
    duration_seconds: float
    request: CloneReviewRequest


class ReviewStageOutput(Contract):
    """A reviewed take: the transcript draft and the voice id suggested for it; its WAV is the stage's output."""

    draft: TranscriptionDraft
    suggested_voice_id: str


def capture_review(request: ReviewJob, take: bytes | None) -> Capture:
    """Check the take against its digest and capture the one stage that reviews it."""
    if take is None or sha256(take) != request.take_sha256:
        raise InvalidInputError("A review needs the take it names, submitted with it.")
    if request.duration_seconds <= 0:
        raise InvalidInputError("A review needs a take with audio in it.")
    name = f"take-{request.take_sha256}.wav"
    review = CloneReviewRequest(
        language=require_supported_language(request.language),
        review_policy=request.review_policy,
        transcript=request.transcript,
        requested_name=request.requested_name,
        requested_voice_id=request.requested_voice_id,
        fallback_name=request.fallback_name,
    )
    stage = ReviewStageInput(
        take=name, take_sha256=request.take_sha256, duration_seconds=request.duration_seconds, request=review
    )
    return Capture((CapturedStage(stage.model_dump(mode="json")),), {name: take})


def _roles(stage_input: JsonObject) -> frozenset[Role]:
    """A supplied transcript needs no model; otherwise the take is transcribed."""
    request = stage_input.get("request")
    supplied = isinstance(request, dict) and request.get("transcript") is not None
    return frozenset() if supplied else frozenset(("asr",))


def _run_review(stage_input: JsonObject, read: BlobReader, context: StageContext) -> StageOutput:
    review = parse_stage(ReviewStageInput, stage_input)
    take = read(review.take, review.take_sha256)
    with tempfile.TemporaryDirectory(prefix="voices-review-") as folder:
        path = Path(folder) / "take.wav"
        path.write_bytes(take)
        draft, suggested_voice_id = review_take(
            audio_path=path,
            duration_seconds=review.duration_seconds,
            library=context.library,
            request=review.request,
            engine=context.engine,
            compute=context.compute,
        )
    output = ReviewStageOutput(draft=draft, suggested_voice_id=suggested_voice_id)
    return StageOutput(output.model_dump(mode="json"), take)


REVIEW = Kind("review", _roles, _run_review, reads=reads("take"))
