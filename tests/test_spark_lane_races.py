"""The lane's worker never outlives what the lane knows of it, against real worker children.

A worker that cannot be reaped as it starts (it exits before its hello, and its group is not shown empty) is held
until a stop reaps it: nothing is released and no other worker starts, which would clear ``calls/`` under it. An
open or a load whose answer arrives just as the lane's watch stops the worker (a cancel, memory pressure, a handover)
ends the attempt as the stop says, and promises nothing to the next worker: the lane is not left bound to a worker
that is gone, and a role is not counted loaded in a worker that never loaded it. A call's answer in that moment
stands, and the stop still counts.
"""

import json
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fakes.slot_host import NOTICE_REASON
from spark_lane_rig import SETTINGS, Rig, alive, attempt, eventually, watch_releases

from voices.domain.engine_contracts import EngineAudio
from voices.domain.errors import EngineStoppedError, WorkerExitAmbiguousError
from voices.jobs.lane import Attempt, LaneInterruption
from voices.jobs.model import WaitCode
from voices.spark import lane_setup as said
from voices.spark import worker_group, worker_process
from voices.spark.lane import SlotLane
from voices.spark.worker_engine import WorkerEngine
from voices.spark.worker_group import members_alive
from voices.spark.worker_process import OPEN_WITHIN, WorkerProcess
from voices.spark_worker.protocol import Frame

ROGUE = Path(__file__).parent / "fakes" / "rogue_worker.py"
HALTS = ("cancelled", "memory", "handover")


def test_a_worker_that_cannot_be_reaped_as_it_starts_is_held_until_a_stop_reaps_it(rig: Rig, monkeypatch):
    monkeypatch.setattr(worker_process, "KILL_WAIT", 0.2)
    reapable = threading.Event()

    def group_alive(group: int, **options: Any) -> bool:
        return not reapable.is_set() or members_alive(group, **options)

    monkeypatch.setattr(worker_group, "members_alive", group_alive)
    rig.root.mkdir(mode=0o700, exist_ok=True)
    (rig.root / "rogue-worker.json").write_text(json.dumps({"hello": 9}))  # Exits 9 before its hello.
    lane = rig.lane(settings=replace(SETTINGS, stop_within=0.3), main=ROGUE)

    with pytest.raises(WorkerExitAmbiguousError) as unsure:
        lane.ensure_worker(attempt("design"))

    stray, left = unsure.value.pid, rig.root / "calls" / "left-for-the-stray"
    left.write_text("")
    at_release: list[tuple[bool, bool]] = []

    def released(call: dict[str, object]) -> None:
        if call["operation"] == "release":
            at_release.append((alive(stray), left.exists()))

    rig.on_call(released)
    time.sleep(1.0)  # The keeper tries again and again to end it, 0.3 s each.
    assert rig.calls("release") == [] and rig.recorded() and lane.phase == "settling"
    assert alive(stray)  # An unreaped zombie still, so its group stays its own.

    shown: list[tuple[WaitCode, str]] = []

    def reap_once_shown(_job: Attempt, code: WaitCode, text: str, _holder: str | None) -> None:
        shown.append((code, text))
        reapable.set()

    job = Attempt("job-2", 0, "a2", frozenset(("design",)), threading.Event(), reap_once_shown)
    rig.on_call(lambda call: job.cancelled.set() if call["operation"] == "release" else None)
    with pytest.raises(EngineStoppedError):
        lane.ensure_worker(job)  # It waits, and stops waiting once the grant is back.

    assert at_release == [(False, True)]  # Reaped before the one release, and nothing started meanwhile.
    assert shown[0] == ("grant_unsettled", said.unsettled(unsure.value))
    assert [call["operation"] for call in rig.calls()] == ["reserve", "release"]
    assert lane.phase == "idle" and not rig.recorded()


def stopped_as_it_answers(monkeypatch: pytest.MonkeyPatch, op: str, stop: Callable[[], None]) -> None:
    """The first exchange of ``op`` (``open``, or a request's op) gets its answer; then ``stop`` makes the lane's watch
    end the worker, and only once the worker is reaped does the exchange return that answer."""
    real_open, real_request = WorkerProcess.open, WorkerProcess.request
    done = threading.Event()

    def answered(worker: WorkerProcess, answer: Frame) -> Frame:
        if not done.is_set():
            done.set()
            stop()
            eventually(lambda: worker.status is not None)
        return answer

    def opened(worker: WorkerProcess, grant: str, timeout: float = OPEN_WITHIN) -> Frame:
        answer = real_open(worker, grant, timeout)
        return answered(worker, answer) if op == "open" else answer

    def requested(worker: WorkerProcess, frame: Frame, timeout: float) -> Frame:
        answer = real_request(worker, frame, timeout)
        return answered(worker, answer) if op == frame["op"] else answer

    monkeypatch.setattr(WorkerProcess, "open", opened)
    monkeypatch.setattr(WorkerProcess, "request", requested)


def stopper(rig: Rig, job: Attempt, halt: str) -> Callable[[], None]:
    """What makes the lane's watch stop the worker: the job's cancel, pages swapped out, or a handover notice."""

    def swapped() -> None:
        rig.memory.swapped_out += 1

    def reclaimed() -> None:
        rig.host.publish_notice(rig.grant())

    return {"cancelled": job.cancelled.set, "memory": swapped, "handover": reclaimed}[halt]


def design(engine: WorkerEngine) -> EngineAudio:
    return engine.design(text="Hello.", instruct="Warm.", language="English")


def served_afresh(rig: Rig, lane: SlotLane, first: int) -> None:
    """Once the grant is back, the next attempt gets a new worker, which loads its role before the call."""
    eventually(lambda: lane.phase == "idle")
    retry, engine = attempt("design"), WorkerEngine(lane)
    lane.ensure_worker(retry)
    lane.call(retry, lambda: design(engine))
    second, events = rig.worker_pids()[-1], rig.engine_events()
    last = max(index for index, entry in enumerate(events) if entry["event"] == "imported")
    assert second != first and not alive(first) and events[last]["pid"] == second
    assert [entry["event"] for entry in events[last + 1 :]] == ["opened", "load", "design"]


@pytest.mark.parametrize("halt", HALTS)
@pytest.mark.parametrize("op", ["open", "load"])
def test_an_open_or_load_answered_as_its_worker_is_stopped_promises_nothing_to_the_next(
    rig: Rig, monkeypatch, op, halt
):
    releases = watch_releases(rig)
    lane, job = rig.lane(), attempt("design")
    stopped_as_it_answers(monkeypatch, op, stopper(rig, job, halt))

    with pytest.raises((EngineStoppedError, LaneInterruption)) as ended:
        lane.ensure_worker(job)

    first = rig.worker_pids()[0]
    if halt == "cancelled":
        assert isinstance(ended.value, EngineStoppedError) and str(ended.value) == said.CANCELLED_RUNNING
    elif halt == "memory":
        assert isinstance(ended.value, LaneInterruption) and ended.value.code == "memory_short"
        assert "swapping" in ended.value.text
    else:
        assert isinstance(ended.value, LaneInterruption)
        assert (ended.value.code, ended.value.text) == ("dgx_handover", said.handed_over(NOTICE_REASON))
    assert lane.phase != "bound" and not alive(first)
    assert rig.asks_after == ([(10.0, 20.0)] if halt == "memory" else [])  # A memory stop counts as a wait.
    served_afresh(rig, lane, first)
    assert all(living == [] for living in releases)


@pytest.mark.parametrize("halt", HALTS)
def test_a_calls_answer_that_arrives_as_its_worker_is_stopped_stands_and_the_stop_still_counts(
    rig: Rig, monkeypatch, halt
):
    releases = watch_releases(rig)
    lane, job = rig.lane(), attempt("design")
    engine = WorkerEngine(lane)
    lane.ensure_worker(job)
    stopped_as_it_answers(monkeypatch, "design", stopper(rig, job, halt))

    audio = lane.call(job, lambda: design(engine))

    first = rig.worker_pids()[0]
    assert len(audio.samples) == 2_400 and audio.runtime.source_scope == "dgx-worker-source-at-execution"
    assert lane.phase != "bound" and not alive(first)
    assert rig.asks_after == ([(10.0, 20.0)] if halt == "memory" else [])  # A memory stop counts as a wait.
    served_afresh(rig, lane, first)
    assert all(living == [] for living in releases)
