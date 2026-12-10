"""The latch that orders a person's cancel with each dispatch of an attempt, and the engine that asks it first.

What the latch orders is permission to dispatch: after ``cancel`` returned no dispatch is permitted, a halt fires at
most once and only for the dispatch it was given with, and nothing but ``cancel`` sets the cancelled state.
"""

import dataclasses
import threading

import numpy as np
import pytest
from fakes.engine import FakeEngine

from voices.domain.errors import EngineStoppedError
from voices.jobs.lane import Attempt
from voices.jobs.latch import CANCELLED_BEFORE_CALL, DispatchLatch, PermittedEngine


def nothing_waits(*_args: object) -> None:
    """An attempt's wait report, unused here."""


def attempt() -> Attempt:
    return Attempt("job-1", 0, "attempt-1", frozenset(("base",)), nothing_waits)


def test_after_cancel_returned_no_dispatch_is_permitted():
    latch = DispatchLatch()
    dispatch = latch.admit()
    assert dispatch is not None and not latch.cancelled.is_set()
    latch.withdraw(dispatch)
    latch.cancel()()
    assert latch.cancelled.is_set() and latch.cancelled.wait(0)
    assert latch.admit() is None
    assert latch.admit(lambda: pytest.fail("a refused dispatch's halt never fires")) is None


def test_an_attempt_permits_one_dispatch_at_a_time():
    latch = DispatchLatch()
    first = latch.admit()
    assert first is not None
    with pytest.raises(RuntimeError):
        latch.admit()
    latch.withdraw(first)
    assert latch.admit() is not None


def test_a_cancel_returns_the_halt_of_the_dispatch_under_way_which_fires_once():
    latch = DispatchLatch()
    fired: list[str] = []
    dispatch = latch.admit(lambda: fired.append("worker ended"))
    assert dispatch is not None
    halt = latch.cancel()
    assert fired == [], "The halt runs only when the caller runs it, outside its own locks."
    halt()
    halt()
    latch.cancel()()
    assert fired == ["worker ended"]
    latch.withdraw(dispatch)


def test_a_halt_withdrawn_before_a_late_cancel_runs_it_never_fires():
    latch = DispatchLatch()
    fired: list[str] = []
    dispatch = latch.admit(lambda: fired.append("first"))
    assert dispatch is not None
    halt = latch.cancel()  # Delayed: it ran only after the dispatch had ended.
    latch.withdraw(dispatch)
    halt()
    assert fired == []


def test_a_halt_given_with_one_dispatch_never_fires_for_a_later_one():
    latch = DispatchLatch()
    fired: list[str] = []
    first = latch.admit(lambda: fired.append("first"))
    assert first is not None
    latch.withdraw(first)
    second = latch.admit(lambda: fired.append("second"))
    assert second is not None
    latch.cancel()()
    assert fired == ["second"]
    latch.withdraw(second)


def test_withdraw_waits_for_a_halt_already_firing():
    latch = DispatchLatch()
    firing, finish = threading.Event(), threading.Event()
    order: list[str] = []

    def halt() -> None:
        firing.set()
        assert finish.wait(5)
        order.append("halt done")

    dispatch = latch.admit(halt)
    assert dispatch is not None
    runner = threading.Thread(target=latch.cancel())
    runner.start()
    assert firing.wait(5)
    withdrawing = threading.Thread(target=lambda: (latch.withdraw(dispatch), order.append("withdrawn")))
    withdrawing.start()
    withdrawing.join(0.2)
    assert withdrawing.is_alive(), "Withdraw waits while the halt runs."
    finish.set()
    runner.join(5)
    withdrawing.join(5)
    assert order == ["halt done", "withdrawn"]


def test_only_cancel_sets_the_cancelled_state():
    job = attempt()
    signal = job.cancelled
    assert not hasattr(signal, "set") and not hasattr(signal, "clear")
    with pytest.raises(AttributeError):
        signal.set = lambda: None  # pyright: ignore[reportAttributeAccessIssue]
    assert "cancelled" not in {field.name for field in dataclasses.fields(Attempt) if field.init}
    with pytest.raises(TypeError):
        Attempt("job-1", 0, "attempt-1", frozenset(), threading.Event(), nothing_waits)  # pyright: ignore[reportCallIssue]
    with pytest.raises(dataclasses.FrozenInstanceError):
        job._latch = DispatchLatch()  # pyright: ignore[reportAttributeAccessIssue]
    assert not signal.is_set()
    job.cancel()()
    assert signal.is_set()


def test_each_attempt_starts_uncancelled_with_its_own_latch():
    first, second = attempt(), attempt()
    first.cancel()()
    assert first.cancelled.is_set() and not second.cancelled.is_set()
    assert second.admit() is not None


def generate(engine: PermittedEngine, operation: str) -> None:
    """Make one generation call of ``operation`` through ``engine``."""
    audio16k = np.zeros(1600, dtype=np.float32)
    if operation == "speak":
        engine.speak(text="Hello.", language="English", reference_audio=b"", reference_text="Hi.", revision="r")
    elif operation == "design":
        engine.design(text="Hello.", instruct="Warm.", language="English")
    elif operation == "recognize":
        engine.recognize(audio16k=audio16k, language="English", revision="r")
    else:
        engine.align(audio16k=audio16k, text="Hello.", language="English", revision="r")


@pytest.mark.parametrize("operation", ["speak", "design", "recognize", "align"])
def test_the_permitted_engine_refuses_every_generation_call_once_cancelled(operation):
    engine, job = FakeEngine(), attempt()
    generate(PermittedEngine(engine, job), operation)
    assert len(engine.calls) == 1, "Permitted before the cancel: the call goes through."
    assert job.admit() is not None, "Its permission ended as the call entered the engine."

    cancelled = attempt()
    cancelled.cancel()()
    with pytest.raises(EngineStoppedError, match=CANCELLED_BEFORE_CALL):
        generate(PermittedEngine(engine, cancelled), operation)
    assert len(engine.calls) == 1, "Refused before the engine saw it."


def test_the_permitted_engine_reads_its_catalogue_even_once_cancelled():
    engine, job = FakeEngine(), attempt()
    job.cancel()()
    permitted = PermittedEngine(engine, job)
    assert permitted.model("base") == engine.model("base")
    permitted.require_alignment("English")
    assert engine.calls == []
