"""Typed HTTP contracts for the local bundled voices studio."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from voices import config
from voices.domain.contracts import (
    DEFAULT_LANGUAGE_LABEL,
    SUPPORTED_LANGUAGE_LABELS,
    OutputRecord,
    VoiceRecord,
    VoiceSaveOutcome,
    require_non_empty_text,
    require_supported_language,
    require_voice_id,
    validate_output_artifact_name,
)
from voices.domain.create_contracts import GUIDED_RECORDING_SCRIPTS, TranscriptionSegment
from voices.domain.speech_contracts import SpeechInput
from voices.home import Home


def _require_non_empty(label: str, value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{label} must not be empty")
    return normalized


class UiConfigResponse(BaseModel):
    """Stable browser bootstrap payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    supported_languages: tuple[str, ...] = SUPPORTED_LANGUAGE_LABELS
    default_language: str = DEFAULT_LANGUAGE_LABEL
    home: Home
    base_model_id: str
    base_model_revision: str
    compute_backend: Literal["mlx", "dgx"] = "mlx"
    guided_record_target_seconds: float = config.GUIDED_RECORD_TARGET_SECONDS
    free_record_minimum_seconds: float = config.FREE_RECORD_MINIMUM_SECONDS
    guided_scripts: dict[str, str] = GUIDED_RECORDING_SCRIPTS


class VoiceSummary(BaseModel):
    """Compact voice projection for the playable rack; ``generation`` names this save of the voice, which a delete
    gives back so it never removes a voice saved again under the same id."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    language: str
    source_kind: str
    description: str
    created_at: str
    reference_sha256: str
    reference_text_sha256: str
    generation: str


class VoiceDetail(BaseModel):
    """Full voice detail projection for the inspector."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: VoiceSummary
    record: VoiceRecord
    reference_text: str
    reference_audio_url: str


class PreviewClip(BaseModel):
    """One take of a preview job, playable from the job store and exportable once as it was generated.

    ``id`` is ``<job>.<stage>``: the take's identity for as long as its job is kept.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    job_id: str
    stage: int
    voice_id: str
    kind: str
    language: str
    audio_url: str
    input: SpeechInput


class RenderArtifact(BaseModel):
    """Browser projection for one persisted render artifact."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    record: OutputRecord
    audio_url: str
    sidecar_url: str


class CloneReviewDraft(BaseModel):
    """A review job's draft, returned before the take is saved as a voice by naming that job."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str
    suggested_voice_id: str
    transcript: str
    language: str
    duration_seconds: float
    segments: list[TranscriptionSegment]
    audio_url: str


class CloneSaveRequest(BaseModel):
    """Persist one reviewed clone voice."""

    model_config = ConfigDict(extra="forbid")

    review_job_id: str
    voice_id: str
    name: str
    transcript: str
    overwrite: bool = False

    @field_validator("voice_id")
    @classmethod
    def validate_voice_id(cls, value: str) -> str:
        """Require the destination saved-voice id."""
        return require_voice_id(value)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """Require the destination display name."""
        return _require_non_empty("name", value)

    @field_validator("transcript")
    @classmethod
    def validate_transcript(cls, value: str) -> str:
        """Require the operator-approved transcript."""
        return _require_non_empty("transcript", value)


class PromptPackRow(BaseModel):
    """One parsed prompt-pack row: the voice it would design, with what, and what saving its id would do now.

    ``reference_text`` is the row's own line, else the shared text (``None`` when neither supplies one);
    ``language`` is the row's own, else the pack's; ``save`` applies the rule a design job applies at submit.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    voice_id: str
    name: str
    instruct: str
    reference_text: str | None
    language: str
    save: VoiceSaveOutcome


class PromptPackForm(BaseModel):
    """Validated multipart metadata for parsing a prompt pack."""

    model_config = ConfigDict(extra="forbid")

    language: str = DEFAULT_LANGUAGE_LABEL
    text: str | None = None
    overwrite: bool = False

    @field_validator("language")
    @classmethod
    def validate_language(cls, value: str) -> str:
        """Normalize the pack's default language."""
        return require_supported_language(value)

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str | None) -> str | None:
        """Normalize the optional shared reference line."""
        if value is None:
            return None
        return _require_non_empty("text", value)


class CloneReviewForm(BaseModel):
    """Validated multipart metadata for clone review uploads."""

    model_config = ConfigDict(extra="forbid")

    client_key: str
    language: str = DEFAULT_LANGUAGE_LABEL
    review_policy: Literal["import", "record_guided", "record_free"] = "import"
    transcript: str | None = None
    name: str | None = None
    voice_id: str | None = None

    @field_validator("language")
    @classmethod
    def validate_language(cls, value: str) -> str:
        """Normalize the clone-review language."""
        return require_supported_language(value)

    @field_validator("transcript")
    @classmethod
    def validate_transcript(cls, value: str | None) -> str | None:
        """Normalize optional imported transcript text."""
        if value is None:
            return None
        return _require_non_empty("transcript", value)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        """Normalize the optional suggested clone name."""
        if value is None:
            return None
        return _require_non_empty("name", value)

    @field_validator("voice_id")
    @classmethod
    def validate_voice_id(cls, value: str | None) -> str | None:
        """Normalize the optional suggested clone id."""
        if value is None:
            return None
        return require_voice_id(value)


class HeardForm(BaseModel):
    """Validated multipart metadata for recognizing, or aligning supplied text to, one uploaded clip."""

    model_config = ConfigDict(extra="forbid")

    client_key: str
    language: str
    model_revision: str | None = None
    text: str | None = None

    @field_validator("language")
    @classmethod
    def validate_language(cls, value: str) -> str:
        """Normalize the clip's language."""
        return require_supported_language(value)


class CloneFileForm(BaseModel):
    """Validated multipart metadata for saving one reviewed take, sent as a file, as a clone voice."""

    model_config = ConfigDict(extra="forbid")

    voice_id: str
    name: str
    transcript: str
    language: str
    overwrite: bool = False

    @field_validator("voice_id")
    @classmethod
    def validate_voice_id(cls, value: str) -> str:
        return require_voice_id(value)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return require_non_empty_text("voice name", value)

    @field_validator("transcript")
    @classmethod
    def validate_transcript(cls, value: str) -> str:
        return require_non_empty_text("reference text", value)

    @field_validator("language")
    @classmethod
    def validate_language(cls, value: str) -> str:
        return require_supported_language(value)


class OutputDownloadTarget(BaseModel):
    """Safe output file projection for file download routes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    voice_id: str
    filename: str

    @field_validator("voice_id")
    @classmethod
    def validate_voice_id(cls, value: str) -> str:
        """Require a valid output directory voice id."""
        return require_voice_id(value)

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, value: str) -> str:
        """Require a canonical render artifact basename."""
        return validate_output_artifact_name(value)


class QueueStallView(BaseModel):
    """Why the queue is paused (its job store cannot record progress), since when, and what makes it run again."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    since: datetime
    text: str


class JobProblemView(BaseModel):
    """What Voices found and left as it is: a job folder whose record cannot be read, or a save a stop interrupted
    that it could not finish (its record), and what to do, in plain words."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    folder: str
    text: str


class QueueView(BaseModel):
    """How many of this home's kept jobs wait, run or have ended, and why the queue is paused, if it is.

    ``cancels_held`` counts cancels honoured but not yet recorded, because the store cannot record them: a restart
    before it can forgets them. ``problems`` lists the job folders and interrupted saves it leaves as they are.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    waiting: int
    running: int
    ended: int
    stalled: QueueStallView | None
    cancels_held: int
    problems: list[JobProblemView]


class ServiceView(BaseModel):
    """What serves this Studio: its home, the source it loaded, the library and outputs it uses and its queue.

    ``public_origin`` is the one https:// origin its listener admits besides 127.0.0.1 and localhost, if any.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    home: Home
    version: str
    source_sha256: str
    library: str
    outputs: str
    queue: QueueView
    public_origin: str | None = None
