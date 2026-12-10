"""The engine seam: what each home's speech engine gives the workflows, and nothing about how it runs.

The Mac's engine is MLX in the CLI or Studio process. The DGX Spark's runs in one worker process that the service
starts under a GPU-slot grant. Workflows own validation, inputs, provenance and publishing on both homes; they reach
models only through `Engine`, so neither home's engine leaks into them.
"""

from dataclasses import dataclass
from typing import Literal, NamedTuple, Protocol

import numpy as np

from voices.domain.alignment_contracts import AlignmentWord
from voices.domain.create_contracts import TranscriptionDraft
from voices.runtime_identity import RuntimeIdentity

Role = Literal["design", "base", "asr", "align"]
ROLES: tuple[Role, ...] = ("design", "base", "asr", "align")


class ModelPin(NamedTuple):
    """One checkpoint at one immutable commit."""

    model_id: str
    revision: str


@dataclass(frozen=True, slots=True)
class EngineAudio:
    """Complete mono float32 audio from one call, with the runtime that generated it."""

    samples: np.ndarray
    sample_rate: int
    runtime: RuntimeIdentity


@dataclass(frozen=True, slots=True)
class EngineTranscript:
    """Speech recognized from audio alone, never checked against a supplied text."""

    draft: TranscriptionDraft
    runtime: RuntimeIdentity


@dataclass(frozen=True, slots=True)
class EngineAlignment:
    """Estimated times of supplied words; this does not verify that they were spoken."""

    words: tuple[AlignmentWord, ...]
    runtime: RuntimeIdentity


class Engine(Protocol):
    """One home's speech models behind four complete-result calls.

    Every call returns its whole result or raises a product error; none streams, retries or falls back to another
    engine. `model` names the checkpoint a call would use, so callers record and check it before generation. A
    call ended before it completes (on the Spark: cancellation, a GPU handover or memory pressure ends its worker)
    raises `EngineStoppedError` and leaves no result.
    """

    def model(self, role: Role, revision: str | None = None) -> ModelPin:
        """Return this home's checkpoint for a role, at its pin or at a caller's full commit where allowed."""
        ...

    def require_alignment(self, language: str) -> None:
        """Refuse with `MissingDependencyError` a language this home's aligner cannot split into words, before any
        model loads; callers ask at submit, and `align` asks again."""
        ...

    def design(self, *, text: str, instruct: str, language: str) -> EngineAudio:
        """Speak `text` in a new voice that `instruct` describes, with the pinned VoiceDesign checkpoint."""
        ...

    def speak(
        self, *, text: str, language: str, reference_audio: bytes, reference_text: str, revision: str
    ) -> EngineAudio:
        """Speak `text` in the voice of a reference WAV and its transcript, with the Base checkpoint at `revision`."""
        ...

    def recognize(self, *, audio16k: np.ndarray, language: str, revision: str) -> EngineTranscript:
        """Recognize mono float32 16 kHz audio with the ASR checkpoint at `revision`."""
        ...

    def align(self, *, audio16k: np.ndarray, text: str, language: str, revision: str) -> EngineAlignment:
        """Estimate where each supplied word falls in mono float32 16 kHz audio, with the aligner at `revision`."""
        ...
