"""The latch that orders a person's cancel with each dispatch of one attempt at a stage.

What it orders is permission to dispatch, nothing more physical than that. After :meth:`DispatchLatch.cancel` has
returned, no new dispatch is permitted for that attempt. A dispatch permitted just before the cancel may still enter
the engine just after it: that is a call under way, and on the Mac it finishes and its take is discarded.

:meth:`DispatchLatch.admit` asks permission for one dispatch and returns the :class:`Dispatch` it permits, or None
once the attempt is cancelled; :meth:`DispatchLatch.withdraw` ends that dispatch. One dispatch at a time per attempt.
A dispatch may name a halt, what ends it from outside (on the DGX Spark, ending the worker that runs it). ``cancel``
marks the attempt cancelled and returns that halt for the caller to run once it holds no lock of its own; a halt
runs at most once, never after its dispatch was withdrawn, and ``withdraw`` waits for one already running, so a halt
can never fire for a later dispatch. The latch's own lock is never held while it calls anything.

The attempt's cancelled state lives here alone: :attr:`DispatchLatch.cancelled` lets anyone wait on it or read it,
and only ``cancel`` sets it.

:class:`PermittedEngine` is the engine every stage is handed: each generation call asks its attempt's permission as
it enters the engine, after the stage has read and checked its inputs, and is refused once the job is cancelled.
"""

import threading
from collections.abc import Callable
from typing import Protocol

import numpy as np

from voices.domain.engine_contracts import Engine, EngineAlignment, EngineAudio, EngineTranscript, ModelPin, Role
from voices.domain.errors import EngineStoppedError

Halt = Callable[[], None]
CANCELLED_BEFORE_CALL = "The job was cancelled, so its speech engine was not started."


def _nothing() -> None:
    """The halt of a cancel that found no dispatch to end."""


class CancelSignal:
    """Whether an attempt was cancelled, for those who read or wait on it; only its latch can set it."""

    __slots__ = ("_event",)

    def __init__(self, event: threading.Event) -> None:
        self._event = event

    def is_set(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        """Wait up to ``timeout`` seconds (forever when None); True once the attempt is cancelled."""
        return self._event.wait(timeout)


class Dispatch:
    """One permitted dispatch: what ``admit`` returned, which only ``withdraw`` ends."""

    __slots__ = ("fired", "firing", "halt", "withdrawn")

    def __init__(self, halt: Halt | None) -> None:
        self.halt = halt
        self.withdrawn = False
        self.fired = False
        self.firing = False


class DispatchLatch:
    """One attempt's cancel and its dispatches, ordered under one small lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._halted = threading.Condition(self._lock)
        self._event = threading.Event()
        self._cancelled = False
        self._current: Dispatch | None = None
        self.cancelled = CancelSignal(self._event)

    def admit(self, halt: Halt | None = None) -> Dispatch | None:
        """Permit one dispatch, or refuse it (None) once the attempt is cancelled; ``halt`` ends it from outside."""
        with self._lock:
            if self._cancelled:
                return None
            if self._current is not None:
                raise RuntimeError("An attempt permits one dispatch at a time; withdraw the last one first.")
            self._current = Dispatch(halt)
            return self._current

    def withdraw(self, dispatch: Dispatch) -> None:
        """End a dispatch: its halt never fires from now on; one already firing is waited for."""
        with self._lock:
            dispatch.withdrawn = True
            if self._current is dispatch:
                self._current = None
            while dispatch.firing:
                self._halted.wait()

    def cancel(self) -> Halt:
        """Refuse every dispatch from now on and return what ends the one under way, to run once outside the
        caller's own locks (a no-op when no dispatch with a halt is under way, or the attempt was cancelled before)."""
        with self._lock:
            if self._cancelled:
                return _nothing
            self._cancelled = True
            dispatch = self._current
        self._event.set()
        if dispatch is None or dispatch.halt is None:
            return _nothing
        return lambda: self._fire(dispatch)

    def _fire(self, dispatch: Dispatch) -> None:
        with self._lock:
            if dispatch.withdrawn or dispatch.fired:
                return
            dispatch.fired = dispatch.firing = True
        try:
            if dispatch.halt is not None:
                dispatch.halt()
        finally:
            with self._lock:
                dispatch.firing = False
                self._halted.notify_all()


class Admits(Protocol):
    """Whatever grants an attempt's dispatches: its latch, or the attempt itself."""

    def admit(self, halt: Halt | None = None) -> Dispatch | None: ...

    def withdraw(self, dispatch: Dispatch) -> None: ...


class PermittedEngine:
    """An engine whose generation calls each ask ``permits`` first and are refused once the job is cancelled.

    The ask is made as the call enters the engine and ends before the engine runs, so on the DGX Spark the lane can
    ask again for each frame it sends. ``model`` and ``require_alignment`` read the catalogue and pass through.
    """

    def __init__(self, engine: Engine, permits: Admits) -> None:
        self._engine = engine
        self._permits = permits

    def model(self, role: Role, revision: str | None = None) -> ModelPin:
        return self._engine.model(role, revision)

    def require_alignment(self, language: str) -> None:
        self._engine.require_alignment(language)

    def design(self, *, text: str, instruct: str, language: str) -> EngineAudio:
        self._ask()
        return self._engine.design(text=text, instruct=instruct, language=language)

    def speak(
        self, *, text: str, language: str, reference_audio: bytes, reference_text: str, revision: str
    ) -> EngineAudio:
        self._ask()
        return self._engine.speak(
            text=text,
            language=language,
            reference_audio=reference_audio,
            reference_text=reference_text,
            revision=revision,
        )

    def recognize(self, *, audio16k: np.ndarray, language: str, revision: str) -> EngineTranscript:
        self._ask()
        return self._engine.recognize(audio16k=audio16k, language=language, revision=revision)

    def align(self, *, audio16k: np.ndarray, text: str, language: str, revision: str) -> EngineAlignment:
        self._ask()
        return self._engine.align(audio16k=audio16k, text=text, language=language, revision=revision)

    def _ask(self) -> None:
        """Ask permission as the call enters the engine; refused with the cancelled job's outcome."""
        dispatch = self._permits.admit()
        if dispatch is None:
            raise EngineStoppedError(CANCELLED_BEFORE_CALL)
        self._permits.withdraw(dispatch)
