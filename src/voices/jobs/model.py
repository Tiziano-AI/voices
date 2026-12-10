"""What a job records: its state, why it waits, and each of its stages, and the pure moves between those states.

A job is one request for engine work: a preview of one or more voices, a render, one or more designed voices. It
runs as ordered stages, one engine call each, and a job leaves the queue only when every stage has ended.

Job states: ``queued`` (with a reason and the time it started waiting for it) until a stage's engine call starts,
``running`` while one does, ``publishing`` while its output is published, then ``done``, ``failed`` or
``cancelled``. A stage is ``pending``, ``running`` (one attempt at its engine call), ``publishing``, then ``done``,
``failed`` or ``cancelled``. Once a stage is ``publishing`` it is finished even if the job is cancelled meanwhile.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, JsonValue, field_validator

from voices.domain.errors import EXIT_INTERNAL, JobInterruptedError, VoicesError

JobState = Literal["queued", "running", "publishing", "done", "failed", "cancelled"]
StageState = Literal["pending", "running", "publishing", "done", "failed", "cancelled"]
# Why a queued job waits. The runner sets behind_job at submit and service_restarted after a restart; a lane
# reports the others while it gets a worker ready, and dgx_handover or memory_short when it ends an attempt.
WaitCode = Literal[
    "behind_job",
    "slot_wait",
    "memory_short",
    "stepping_aside",
    "grant_unsettled",
    "dgx_handover",
    "service_restarted",
    "loading_model",
]
ENDED: frozenset[str] = frozenset(("done", "failed", "cancelled"))
JsonObject = dict[str, JsonValue]

BEHIND_JOB_TEXT = "Waiting for the jobs submitted before it."
RESTARTED_TEXT = "Voices restarted; the job waits to run again."
STAGE_ERROR_MAX_CHARS: Final = 2_000  # A failure's message is cut to this many characters, ending in an ellipsis.
# The most a job's record grows by when one of its stages fails: the longest message with every character escaped
# as JSON's six-byte \u0000, its code and indentation, and what the stage's and the job's other fields change by.
FAILURE_RECORD_BYTES: Final = 6 * STAGE_ERROR_MAX_CHARS + 1_024


class WaitReason(BaseModel):
    """Why a queued job waits, who holds what it waits for when known, and since when it has waited for it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: WaitCode
    text: str
    holder: str | None = None
    since: datetime


class StageError(BaseModel):
    """Why a stage failed, as a product error's code, message and CLI exit code. The message is bounded
    (``STAGE_ERROR_MAX_CHARS``), so a failure always fits the room its job holds for it, however long the diagnostic
    an engine gave; text that is not valid Unicode is replaced, so the record always writes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    exit_code: int

    @field_validator("message")
    @classmethod
    def _bounded(cls, message: str) -> str:
        message = message.encode("utf-8", "replace").decode("utf-8")
        if len(message) <= STAGE_ERROR_MAX_CHARS:
            return message
        return message[: STAGE_ERROR_MAX_CHARS - 1] + "\u2026"

    @classmethod
    def of(cls, error: Exception, note: str | None = None) -> "StageError":
        """Describe an exception; one that is not a product error is a fault in Voices itself."""
        message = str(error) if note is None else f"{error} {note}"
        if isinstance(error, VoicesError):
            return cls(code=error.code, message=message, exit_code=error.exit_code)
        return cls(code="internal", message=f"{type(error).__name__}: {message}", exit_code=EXIT_INTERNAL)


INTERRUPTED_TWICE = StageError.of(
    JobInterruptedError(
        "Voices stopped twice while this job was running, so it did not run it a third time. "
        "Submit it again to try once more."
    )
)


class Stage(BaseModel):
    """One engine call of a job: its captured input, the output it produced and what publishing it made.

    ``output`` is what the engine produced (its audio is the job's ``stage-<index>.wav``, digest
    ``output_sha256``); a kind that publishes records the published names in ``result``, other kinds return the
    output itself. A stage whose input could not be captured starts ``failed`` with no input.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    index: int
    state: StageState
    since: datetime
    attempt: str | None = None
    input: JsonObject | None = None
    output: JsonObject | None = None
    output_sha256: str | None = None
    result: JsonObject | None = None
    error: StageError | None = None

    @property
    def ended(self) -> bool:
        return self.state in ENDED


class Job(BaseModel):
    """One submitted request and everything its stages have done, as the job store keeps it.

    ``interruptions`` counts the starts that found one of its stages running, its engine call cut short by the
    process ending; the second ends the job ``failed`` (``INTERRUPTED_TWICE``) rather than run that call a third time.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    id: str
    kind: str
    client_key: str
    request_sha256: str
    sequence: int
    submitted_at: datetime
    state: JobState
    since: datetime
    reason: WaitReason | None = None
    cancel_requested: bool = False
    revision: int = 0
    interruptions: int = 0
    stages: tuple[Stage, ...]

    @property
    def ended(self) -> bool:
        return self.state in ENDED

    def next_stage(self) -> Stage | None:
        """Return the first stage that has not ended."""
        return next((stage for stage in self.stages if not stage.ended), None)

    def publication_id(self, index: int) -> str:
        """Name a stage's publication: a repeat with the same id publishes nothing twice."""
        return f"{self.id}.{index}"


def with_stage(job: Job, index: int, now: datetime, **changes: object) -> Job:
    """Replace one stage, stamping when it entered a new state."""
    stage = job.stages[index]
    if "state" in changes and changes["state"] != stage.state:
        changes["since"] = now
    stages = list(job.stages)
    stages[index] = stage.model_copy(update=changes)
    return job.model_copy(update={"stages": tuple(stages)})


def moved(job: Job, state: JobState, now: datetime, reason: WaitReason | None = None) -> Job:
    """Put a job in a state; its ``since`` moves only when the state changes."""
    since = job.since if state == job.state else now
    return job.model_copy(update={"state": state, "since": since, "reason": reason})


def waiting(job: Job, code: WaitCode, text: str, holder: str | None, now: datetime) -> Job:
    """Queue a job for a reason; waiting longer for the same reason keeps the time it began."""
    current = job.reason if job.state == "queued" else None
    since = current.since if current is not None and current.code == code else now
    return moved(job, "queued", now, WaitReason(code=code, text=text, holder=holder, since=since))


def settled(job: Job, now: datetime) -> Job:
    """End a job whose stages have all ended: cancelled if any was, failed if any failed, otherwise done."""
    states = {stage.state for stage in job.stages}
    if not states <= ENDED:
        return job
    state: JobState = "cancelled" if "cancelled" in states else "failed" if "failed" in states else "done"
    return moved(job, state, now)


def cancelled_from(job: Job, index: int, now: datetime) -> Job:
    """Cancel every stage from ``index`` on that has not ended or begun publishing, then end the job if it can."""
    for stage in job.stages[index:]:
        if stage.state in ("pending", "running"):
            job = with_stage(job, stage.index, now, state="cancelled", attempt=None)
    return settled(job, now)


def after_stage(job: Job, now: datetime) -> Job:
    """Once a stage ends: end the job after its last stage or a cancel (cancelling the rest), else run on."""
    if job.cancel_requested:
        return cancelled_from(job, 0, now)
    ended = settled(job, now)
    return ended if ended.ended else moved(job, "running", now)


def failed_from(job: Job, index: int, error: StageError, now: datetime) -> Job:
    """Fail every stage from ``index`` on that has not ended, as when no worker can be had for the job."""
    for stage in job.stages[index:]:
        if not stage.ended:
            job = with_stage(job, stage.index, now, state="failed", attempt=None, error=error)
    return settled(job, now)


def new_job(
    *,
    job_id: str,
    kind: str,
    client_key: str,
    request_sha256: str,
    sequence: int,
    stages: Sequence[JsonObject | StageError],
    now: datetime,
) -> Job:
    """A job just submitted: each stage waits with its captured input, or has already failed to capture one."""
    job = Job(
        id=job_id,
        kind=kind,
        client_key=client_key,
        request_sha256=request_sha256,
        sequence=sequence,
        submitted_at=now,
        state="queued",
        since=now,
        reason=WaitReason(code="behind_job", text=BEHIND_JOB_TEXT, since=now),
        stages=tuple(
            Stage(index=index, state="failed", since=now, error=stage)
            if isinstance(stage, StageError)
            else Stage(index=index, state="pending", since=now, input=stage)
            for index, stage in enumerate(stages)
        ),
    )
    return settled(job, now)
