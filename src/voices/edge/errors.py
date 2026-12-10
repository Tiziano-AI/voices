"""HTTP-safe error payloads and mappings for the local voices edge."""

from fastapi import status
from pydantic import BaseModel, ConfigDict

from voices.domain.errors import (
    AudioConversionError,
    EngineStoppedError,
    GenerationError,
    InputConflictError,
    InvalidInputError,
    InvalidPromptFileError,
    InvalidVoiceEntryError,
    JobKeyConflictError,
    JobNotFoundError,
    JobQueueFullError,
    JobRecordError,
    JobStoreUnwritableError,
    LibraryIntegrityError,
    MissingDependencyError,
    PreviewStorageError,
    PublicationConflictError,
    PublicationRecoveryError,
    ReportedError,
    VoiceAlreadyExistsError,
    VoiceNotFoundError,
    VoicesError,
    error_class,
)


class EdgeErrorPayload(BaseModel):
    """Stable browser-facing error envelope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error_code: str
    detail: str


def edge_status_for_error(error: VoicesError) -> int:
    """Map one domain error into the local HTTP surface."""
    if isinstance(error, (InvalidInputError, InvalidPromptFileError, VoiceAlreadyExistsError)):
        return status.HTTP_400_BAD_REQUEST
    if isinstance(error, (VoiceNotFoundError, JobNotFoundError)):
        return status.HTTP_404_NOT_FOUND
    if isinstance(error, JobQueueFullError):
        return status.HTTP_429_TOO_MANY_REQUESTS
    if isinstance(
        error,
        (
            InputConflictError,
            JobKeyConflictError,
            JobRecordError,
            LibraryIntegrityError,
            InvalidVoiceEntryError,
            PublicationConflictError,
            PublicationRecoveryError,
        ),
    ):
        return status.HTTP_409_CONFLICT
    if isinstance(
        error,
        (
            MissingDependencyError,
            AudioConversionError,
            GenerationError,
            EngineStoppedError,
            PreviewStorageError,
            JobStoreUnwritableError,
        ),
    ):
        return status.HTTP_503_SERVICE_UNAVAILABLE
    return status.HTTP_500_INTERNAL_SERVER_ERROR


# The Studio's checkbox that allows a clone save to replace a saved voice. Job failures carry the product error;
# the page adds its own form's way out to them.
OVERWRITE_EXISTING_VOICE = "Overwrite existing voice"


_OVERWRITE_WAY_OUT = f' Tick "{OVERWRITE_EXISTING_VOICE}" to replace it.'


def studio_error_message(error: VoicesError) -> str:
    """Return the error's message plus the studio's own way out, where it has one."""
    if isinstance(error, VoiceAlreadyExistsError):
        return f"{error}{_OVERWRITE_WAY_OUT}"
    return str(error)


def reported_error(payload: EdgeErrorPayload) -> ReportedError:
    """The product error behind one error envelope, as the command line words it: its code, its own message without
    the studio's way out, and its exit status. A refusal that is not a product error (the listener's or the request
    parser's) is the caller's input."""
    found = error_class(name=payload.error_code) or InvalidInputError
    message = payload.detail.removesuffix(_OVERWRITE_WAY_OUT) if found is VoiceAlreadyExistsError else payload.detail
    return ReportedError(found.code, message, found.exit_code)


def edge_payload_for_error(error: VoicesError) -> EdgeErrorPayload:
    """Project one domain error into the browser payload."""
    return EdgeErrorPayload(error_code=type(error).__name__, detail=studio_error_message(error))
