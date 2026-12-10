"""Domain-specific exceptions and CLI exit codes for the voices product."""

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_MISSING = 3
EXIT_GENERATION = 4
EXIT_INTERNAL = 5


class VoicesError(Exception):
    """Base product error carrying the CLI exit code."""

    code = "voices_error"
    exit_code: int = EXIT_INTERNAL

    def __init__(self, message: str, exit_code: int | None = None) -> None:
        """Create a product error with an optional explicit exit code."""
        super().__init__(message)
        if exit_code is not None:
            self.exit_code = exit_code


class VoiceAlreadyExistsError(VoicesError):
    """The target voice id already exists in the library.

    The message only states the fact; each surface adds its own way to replace the voice.
    """

    code = "voice_already_exists"
    exit_code = EXIT_INPUT

    def __init__(self, voice_id: str) -> None:
        """Create the error for one occupied voice id."""
        super().__init__(f"Voice '{voice_id}' already exists.")
        self.voice_id = voice_id


class VoiceNotFoundError(VoicesError):
    """The requested voice id is absent from the library."""

    code = "voice_not_found"
    exit_code = EXIT_MISSING


class InvalidPromptFileError(VoicesError):
    """The batch prompt input file is malformed or unsupported."""

    code = "invalid_prompt_file"
    exit_code = EXIT_INPUT


class InvalidInputError(VoicesError):
    """One CLI, API, or store input violates a public product contract."""

    code = "invalid_input"
    exit_code = EXIT_INPUT


class OperationCancelledError(VoicesError):
    """A browser-scoped operation was canceled before its durable mutation."""

    code = "operation_cancelled"
    exit_code = EXIT_INPUT


class InputConflictError(VoicesError):
    """A caller's selected synthesis inputs changed before generation."""

    code = "input_conflict"
    exit_code = EXIT_INPUT


class InvalidVoiceEntryError(VoicesError):
    """A persisted voice entry is missing assets or fails schema validation."""

    code = "invalid_voice_entry"
    exit_code = EXIT_INTERNAL


class InvalidOutputEntryError(VoicesError):
    """A persisted render output entry is missing assets or fails schema validation."""

    code = "invalid_output_entry"
    exit_code = EXIT_INTERNAL


class LibraryIntegrityError(VoicesError):
    """The voice library contains one or more invalid entries."""

    code = "library_integrity"
    exit_code = EXIT_INTERNAL


class PublicationConflictError(VoicesError):
    """A publication did not happen: its id was reused for other content, or its target changed under it."""

    code = "publication_conflict"
    exit_code = EXIT_INPUT


class PublicationRecoveryError(VoicesError):
    """An unfinished publication cannot be finished or undone without touching what it did not write."""

    code = "publication_unrecoverable"
    exit_code = EXIT_INTERNAL


class JobNotFoundError(VoicesError):
    """No job has this id in this home's job store; ended jobs are removed after they have been kept a while."""

    code = "job_not_found"
    exit_code = EXIT_MISSING


class JobKeyConflictError(VoicesError):
    """A submission reused a client key for a different request; nothing was submitted."""

    code = "job_key_conflict"
    exit_code = EXIT_INPUT


class JobRecordError(VoicesError):
    """A job's files cannot be read or no longer match what was recorded, so its work is not resumed."""

    code = "job_record_damaged"
    exit_code = EXIT_INTERNAL


class SparkStateError(VoicesError):
    """The DGX Spark service's state folder is not a private directory of this user, so nothing is kept there."""

    code = "spark_state_unsafe"
    exit_code = EXIT_INTERNAL


class GrantRecordError(VoicesError):
    """The DGX Spark service's grant record cannot be read, so nobody can settle its grant; it is left as it is."""

    code = "grant_record_damaged"
    exit_code = EXIT_INTERNAL


class GrantUnsettledError(VoicesError):
    """A GPU-slot grant is still recorded; it must be settled before another is recorded or a worker starts."""

    code = "grant_unsettled"
    exit_code = EXIT_INTERNAL


class GenerationError(VoicesError):
    """Voice generation failed after entering the MLX runtime boundary."""

    code = "generation"
    exit_code = EXIT_GENERATION


class EngineStoppedError(VoicesError):
    """An engine call was ended before it completed and returned no result."""

    code = "engine_stopped"
    exit_code = EXIT_GENERATION


class PreviewStorageError(VoicesError):
    """Generated preview audio could not be written to the process-local store."""

    code = "preview_storage"
    exit_code = EXIT_INTERNAL


class MissingDependencyError(VoicesError):
    """A required local executable dependency is not available."""

    code = "missing_dependency"
    exit_code = EXIT_INTERNAL


class UnsupportedHomeError(VoicesError):
    """This machine is neither of Voices' homes: an Apple Silicon Mac or a DGX Spark."""

    code = "unsupported_home"
    exit_code = EXIT_INTERNAL


class AudioConversionError(VoicesError):
    """Audio conversion failed before reference assets could be saved."""

    code = "audio_conversion"
    exit_code = EXIT_INTERNAL


class RecordingError(VoicesError):
    """Local microphone capture failed."""

    code = "recording"
    exit_code = EXIT_INTERNAL


class PlaybackError(VoicesError):
    """Local audio playback failed."""

    code = "playback"
    exit_code = EXIT_INTERNAL
