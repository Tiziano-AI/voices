"""An `Engine` for tests: no MLX, Torch, model, network or audio device, and every call on the record.

Each call is appended to `calls` before its handler runs, so a test sees calls that then raised. A handler given
for an operation (at construction, or later in `handlers`) replaces the default result and receives the call's
keyword arguments: it can return a result, raise (a `GenerationError`, `EngineStoppedError`, ...), or block on an
event to hold a call open. Defaults are a short silent WAV, a one-segment transcript and one word per supplied
word, all with `FAKE_RUNTIME`.
"""

from collections.abc import Callable
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import numpy as np

from voices.catalog import MAC, Catalogue
from voices.domain.alignment_contracts import AlignmentWord
from voices.domain.create_contracts import TranscriptionDraft, TranscriptionSegment
from voices.domain.engine_contracts import EngineAlignment, EngineAudio, EngineTranscript, ModelPin, Role
from voices.runtime_identity import RuntimeIdentity

FAKE_SAMPLE_RATE = 24_000
FAKE_SAMPLES = np.zeros(2400, dtype=np.float32)
FAKE_TRANSCRIPT = "Fake recognized words."
FAKE_RUNTIME = RuntimeIdentity(
    python="fake-python",
    executable="/fake/engine/python",
    platform="fake-platform",
    voices_version="fake-version",
    source_sha256="f" * 64,
    packages={"fake-engine": "1"},
)

Handler = Callable[..., Any]


def repinned(
    role: Role, *, model_id: str | None = None, revision: str | None = None, base: Catalogue = MAC
) -> Catalogue:
    """Return a copy of a catalogue whose one role names another checkpoint or commit."""
    pin = base.pins[role]
    pins = {**base.pins, role: ModelPin(model_id or pin.model_id, revision or pin.revision)}
    return Catalogue(pins=MappingProxyType(pins), other_revisions=base.other_revisions)


@dataclass(frozen=True, slots=True)
class EngineCall:
    """One call as the engine received it."""

    operation: str
    arguments: dict[str, Any]


class FakeEngine:
    """Answer from a catalogue (the Mac's unless given) and record every generation call in order."""

    def __init__(
        self,
        catalogue: Catalogue = MAC,
        *,
        runtime: RuntimeIdentity = FAKE_RUNTIME,
        design: Handler | None = None,
        speak: Handler | None = None,
        recognize: Handler | None = None,
        align: Handler | None = None,
    ) -> None:
        self.catalogue = catalogue
        self.runtime = runtime
        self.calls: list[EngineCall] = []
        self.handlers: dict[str, Handler | None] = {
            "design": design,
            "speak": speak,
            "recognize": recognize,
            "align": align,
        }

    @classmethod
    def refusing(cls, reason: str) -> "FakeEngine":
        """An engine that fails the test if any generation call reaches it."""

        def refuse(**_arguments: object) -> None:
            raise AssertionError(reason)

        return cls(design=refuse, speak=refuse, recognize=refuse, align=refuse)

    def audio(self, samples: np.ndarray = FAKE_SAMPLES, sample_rate: int = FAKE_SAMPLE_RATE) -> EngineAudio:
        """Build an audio result carrying this engine's runtime, for handlers."""
        return EngineAudio(samples, sample_rate, self.runtime)

    def arguments(self, operation: str) -> list[dict[str, Any]]:
        """Return the arguments of every call of one operation, in order."""
        return [call.arguments for call in self.calls if call.operation == operation]

    def model(self, role: Role, revision: str | None = None) -> ModelPin:
        return self.catalogue.model(role, revision)

    def require_alignment(self, language: str) -> None:
        """Every language aligns here."""

    def design(self, *, text: str, instruct: str, language: str) -> EngineAudio:
        return self._call("design", lambda **_: self.audio(), text=text, instruct=instruct, language=language)

    def speak(
        self, *, text: str, language: str, reference_audio: bytes, reference_text: str, revision: str
    ) -> EngineAudio:
        return self._call(
            "speak",
            lambda **_: self.audio(),
            text=text,
            language=language,
            reference_audio=reference_audio,
            reference_text=reference_text,
            revision=revision,
        )

    def recognize(self, *, audio16k: np.ndarray, language: str, revision: str) -> EngineTranscript:
        return self._call("recognize", self._transcript, audio16k=audio16k, language=language, revision=revision)

    def align(self, *, audio16k: np.ndarray, text: str, language: str, revision: str) -> EngineAlignment:
        return self._call("align", self._words, audio16k=audio16k, text=text, language=language, revision=revision)

    def _call(self, operation: str, default: Handler, **arguments: Any) -> Any:
        self.calls.append(EngineCall(operation, arguments))
        handler = self.handlers[operation] or default
        return handler(**arguments)

    def _transcript(self, *, audio16k: np.ndarray, language: str, **_: object) -> EngineTranscript:
        duration = float(audio16k.shape[0]) / 16_000
        segment = TranscriptionSegment(text=FAKE_TRANSCRIPT, language=language, start=0.0, end=duration)
        draft = TranscriptionDraft(
            transcript=FAKE_TRANSCRIPT, language=language, duration_seconds=duration, segments=[segment]
        )
        return EngineTranscript(draft, self.runtime)

    def _words(self, *, audio16k: np.ndarray, text: str, **_: object) -> EngineAlignment:
        tokens = text.split()
        step = float(audio16k.shape[0]) / 16_000 / max(len(tokens), 1)
        words = tuple(
            AlignmentWord(text=token, start=round(index * step, 3), end=round((index + 1) * step, 3))
            for index, token in enumerate(tokens)
        )
        return EngineAlignment(words, self.runtime)
