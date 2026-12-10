"""Domain-specific exceptions and CLI exit codes for the voices product."""

from collections.abc import Callable
from pathlib import Path
from typing import Literal

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_MISSING = 3
EXIT_GENERATION = 4
EXIT_INTERNAL = 5
EXIT_RETRY = 75  # The DGX Spark service cannot start for now; a later start may succeed (EX_TEMPFAIL).
EXIT_REFUSED = 78  # The DGX Spark service refuses to start for a reason no restart can cure (EX_CONFIG).
EXIT_INTERRUPTED = 130  # A person pressed Ctrl-C (128 + SIGINT).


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


class JobQueueFullError(VoicesError):
    """A job was refused because the jobs not yet ended, or the takes kept for previews and reviews, fill their room."""

    code = "job_queue_full"
    exit_code = EXIT_INPUT


class StudioInUseError(VoicesError):
    """Another Studio already runs the jobs of this library and outputs folder."""

    code = "studio_in_use"
    exit_code = EXIT_INPUT


class JobRecordError(VoicesError):
    """A job's files cannot be read or no longer match what was recorded, so its work is not resumed."""

    code = "job_record_damaged"
    exit_code = EXIT_INTERNAL


class JobStoreUnwritableError(VoicesError):
    """The job store, or the outputs or library a stage publishes into, cannot be written now (a full disk, a folder
    made unwritable), so nothing was changed.

    ``root`` is that folder and ``cause`` the disk's own reason, such as "No space left on device". Trying again once
    it can write is safe.
    """

    code = "job_store_unwritable"
    exit_code = EXIT_INTERNAL

    def __init__(self, message: str, *, cause: str, root: Path) -> None:
        super().__init__(message)
        self.cause = cause
        self.root = root


class PublicationUnfinishedError(VoicesError):
    """A stage's publication began and cannot be finished yet: it committed, or its record cannot say whether it
    did. Its job stays publishing, never failed, and the queue waits until the publication can be finished.

    ``root`` is the library or outputs folder it publishes into; the message says why, in plain words.
    """

    code = "publication_unfinished"
    exit_code = EXIT_INTERNAL

    def __init__(self, message: str, *, root: Path) -> None:
        super().__init__(message)
        self.root = root


class SparkStateError(VoicesError):
    """The DGX Spark service's state folder or lock is not this user's private directory or file, so nothing is kept
    there; no later try cures it."""

    code = "spark_state_unsafe"
    exit_code = EXIT_INTERNAL


class SparkStateUnavailableError(VoicesError):
    """The DGX Spark service's state folder, lock or grant record could not be used just now (an I/O error, a full
    disk, a resource the kernel could not give), though nothing shows it unsafe: a later try may succeed."""

    code = "spark_state_unavailable"
    exit_code = EXIT_RETRY


class GrantRecordError(VoicesError):
    """The DGX Spark service's grant record cannot be read, so nobody can settle its grant; it is left as it is."""

    code = "grant_record_damaged"
    exit_code = EXIT_INTERNAL


class GrantUnsettledError(VoicesError):
    """A GPU-slot grant is still recorded; it must be settled before another is recorded or a worker starts."""

    code = "grant_unsettled"
    exit_code = EXIT_INTERNAL


class ServiceRefusedError(VoicesError):
    """The DGX Spark service will not start: something it needs is missing or unsafe, and a restart cannot fix it.

    Its exit status is the one the service's unit names in ``RestartPreventExitStatus``, so systemd does not retry.
    """

    code = "service_refused"
    exit_code = EXIT_REFUSED


class ServiceRunningError(VoicesError):
    """The DGX Spark service, or a speech engine it left, still runs, so only it may act on its grant."""

    code = "service_running"
    exit_code = EXIT_INPUT


class ServiceNotRunningError(VoicesError):
    """No Voices service answers on this DGX Spark's 127.0.0.1:8765."""

    code = "service_not_running"
    exit_code = EXIT_MISSING


class ServiceControlError(VoicesError):
    """systemd could not install, start, stop or describe the DGX Spark service, or the service failed to start."""

    code = "service_control"
    exit_code = EXIT_INTERNAL


class ServiceVersionMismatchError(VoicesError):
    """The Voices service or Studio that answers runs other Voices source than this command, so they may not agree."""

    code = "service_version_mismatch"
    exit_code = EXIT_MISSING


class EngineInstallError(VoicesError):
    """The DGX Spark's speech engine environment was not installed, or what is there is not what its lock names."""

    code = "engine_install_failed"
    exit_code = EXIT_INTERNAL


class ModelFetchError(VoicesError):
    """A pinned checkpoint could not be fetched, or did not arrive as exactly its pinned snapshot."""

    code = "model_fetch_failed"
    exit_code = EXIT_INTERNAL


class WrongHomeError(VoicesError):
    """The command belongs to Voices' other home: the Mac runs its Studio itself, the DGX Spark through a service."""

    code = "wrong_home"
    exit_code = EXIT_INPUT


class DeviceUnavailableError(VoicesError):
    """The command needs speakers or a microphone this home does not give the command line: a DGX Spark has none."""

    code = "device_unavailable"
    exit_code = EXIT_INPUT


class JobCancelledError(VoicesError):
    """The job a command waited for was cancelled, by Ctrl-C (exit 130) or from elsewhere; nothing more of it ran."""

    code = "job_cancelled"
    exit_code = EXIT_GENERATION


class JobInterruptedError(VoicesError):
    """A job was ended unfinished because Voices stopped twice while it ran; it can be submitted again."""

    code = "job_interrupted"
    exit_code = EXIT_GENERATION


class CommandInterruptedError(VoicesError):
    """A person pressed Ctrl-C and the command stopped before it knew how its job ended; the job is the service's."""

    code = "interrupted"
    exit_code = EXIT_INTERRUPTED


class ReportedError(VoicesError):
    """A product error the Voices service or Studio reported for a request, with its own code, words and exit status."""

    def __init__(self, code: str, message: str, exit_code: int) -> None:
        super().__init__(message, exit_code)
        self.code = code


def error_class(*, code: str | None = None, name: str | None = None) -> type[VoicesError] | None:
    """The product error with this code, or this class name, as a listener reports it; None when there is none."""
    found = [VoicesError]
    for known in found:
        found.extend(known.__subclasses__())
    return next((known for known in found if code in (None, known.code) and name in (None, known.__name__)), None)


class SlotRefusedError(VoicesError):
    """The DGX host refuses Voices its GPU slot outright; asking again does not change that."""

    code = "slot_refused"
    exit_code = EXIT_GENERATION


class InsufficientMemoryError(VoicesError):
    """This DGX Spark has too little memory in all for the models a job needs, beside what the host keeps free."""

    code = "memory_insufficient"
    exit_code = EXIT_GENERATION


class MemoryReadingError(VoicesError):
    """The kernel's memory figures cannot be read, so the GPU worker is not started without them."""

    code = "memory_unreadable"
    exit_code = EXIT_INTERNAL


WorkerEnding = Literal["not_started", "exited", "stopped", "broke_protocol", "overdue"]


class WorkerGoneError(VoicesError):
    """The DGX Spark's GPU worker has ended and the service reaped it: it holds no GPU memory and serves nothing more.

    ``ending`` says how: it never started, it ``exited`` by itself (``status`` is its exit status, or minus the
    signal that ended it), the service ``stopped`` it, or the service ended it because it ``broke_protocol`` or was
    ``overdue``. ``fatal_code`` is the protocol code it gave on its way out, if any; ``detail`` its own words.
    """

    code = "worker_gone"
    exit_code = EXIT_GENERATION

    def __init__(
        self,
        message: str,
        *,
        ending: WorkerEnding,
        status: int | None,
        fatal_code: str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.ending: WorkerEnding = ending
        self.status = status
        self.fatal_code = fatal_code
        self.detail = detail


class WorkerExitAmbiguousError(VoicesError):
    """The service could not confirm that its GPU worker ended, so the worker may still hold GPU memory.

    Its grant stays unsettled and no other worker starts until ``stop`` (that worker's own) reaps it, or until a
    restart after every process of this service is gone.
    """

    code = "worker_exit_ambiguous"
    exit_code = EXIT_INTERNAL

    def __init__(self, message: str, *, pid: int, stop: Callable[[float], int]) -> None:
        super().__init__(message)
        self.pid = pid
        self.stop = stop


class GenerationError(VoicesError):
    """Voice generation failed after entering the MLX runtime boundary."""

    code = "generation"
    exit_code = EXIT_GENERATION


class EngineStoppedError(VoicesError):
    """An engine call was ended before it completed and returned no result."""

    code = "engine_stopped"
    exit_code = EXIT_GENERATION


class PreviewStorageError(VoicesError):
    """The Studio's private temporary folder, where uploads live for their request, is unsafe or unusable."""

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
