"""How the living lane lets its worker go (`voices.spark.custody.lane`): ``when_idle`` for the quiet period and
``release_now``, ``after_exchange`` for a studio waiting for the GPU, ``now`` for the host's handover, memory, a cancel
and a failed worker, with the handover over the others; a cancel's halt ends exactly its own exchange; a stop ends and
releases nothing. The queue cases run through the real job runner on the real Spark engine and worker children."""

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from custody_lane_rig import LaneRig, alive, attempt, eventually, when
from fakes.slot_host import NOTICE_REASON, wait
from job_scenarios import DESIGN

from voices.domain.errors import EngineStoppedError, GenerationError
from voices.jobs.kind import StageContext
from voices.jobs.lane import Attempt, LaneInterruption
from voices.jobs.runner import JobRunner
from voices.jobs.store import JobStore
from voices.spark import lane_setup as said
from voices.spark.custody.custody import Drain
from voices.spark.custody.lane import CustodyLane
from voices.spark.worker_engine import WorkerEngine
from voices.store.library_store import list_voice_records

HANDED_OVER = said.handed_over(NOTICE_REASON)


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[LaneRig]:
    rig = LaneRig(tmp_path)
    yield rig
    rig.close()


def design(lane: CustodyLane) -> object:
    return WorkerEngine(lane).design(text="Hello.", instruct="Warm.", language="English")  # type: ignore[arg-type]


def calling(lane: CustodyLane, job: Attempt) -> tuple[threading.Thread, list[object]]:
    """Run one design call for ``job`` on a helper thread; its result or exception lands in the list."""
    outcome: list[object] = []

    def call() -> None:
        try:
            outcome.append(lane.call(job, lambda: design(lane)))
        except Exception as error:
            outcome.append(error)

    thread = threading.Thread(target=call)
    thread.start()
    return thread, outcome


def gated(rig: LaneRig, gate_from: int = 1) -> Path:
    gate = rig.root.parent / "gate"
    rig.plan(gate=str(gate), gate_from=gate_from)
    return gate


def test_release_now_while_a_job_runs_waits_for_the_idle_queue_then_goes_at_once(rig: LaneRig) -> None:
    lane = rig.lane()
    job = attempt("design")
    lane.ensure_worker(job)
    lane.release_now()
    lane.call(job, lambda: design(lane))
    time.sleep(0.1)
    assert rig.calls("release") == [] and alive(rig.spawned[0])
    lane.idle()
    eventually(lambda: lane.custody.held is None)
    assert rig.calls("release") == ["release"] and not alive(rig.spawned[0]) and rig.recorded() is None


def test_a_studio_waiting_for_the_gpu_lets_the_call_under_way_finish_then_the_worker_goes(rig: LaneRig) -> None:
    gate = gated(rig)
    lane = rig.lane()
    job = attempt("design")
    lane.ensure_worker(job)
    held = lane.custody.held
    assert held is not None
    thread, outcome = calling(lane, job)
    eventually(lambda: rig.requests().count("design") == 1)
    rig.host.stamp_waiter("local-image")
    eventually(lambda: lane.custody.held is not None and lane.custody.held.drain is not None)
    time.sleep(0.1)
    assert alive(rig.spawned[0]) and rig.calls("release") == []  # The exchange under way goes on.
    gate.touch()
    thread.join(10)
    assert outcome and not isinstance(outcome[0], Exception)  # Its answer stands.
    eventually(lambda: lane.custody.held is None)
    assert held.context.ended_for == Drain("step_aside", said.stepping_aside("local-image"), "local-image")
    assert not alive(rig.spawned[0]) and rig.calls("release") == ["release"]


def test_a_handover_ends_the_call_under_way_at_once_and_its_stage_goes_back_to_the_queue(rig: LaneRig) -> None:
    gated(rig)
    lane = rig.lane()
    job = attempt("design")
    lane.ensure_worker(job)
    held = lane.custody.held
    assert held is not None
    thread, outcome = calling(lane, job)
    eventually(lambda: rig.requests().count("design") == 1)
    rig.host.publish_notice(held.grant, age=3600.0)  # Older than the host's 30 s: still this grant's handover.
    thread.join(10)
    [interrupted] = outcome
    assert isinstance(interrupted, LaneInterruption)
    assert (interrupted.code, interrupted.text) == ("dgx_handover", HANDED_OVER)
    eventually(lambda: lane.custody.held is None)
    assert not alive(rig.spawned[0]) and not rig.host.notice.exists() and rig.recorded() is None


def test_a_handover_overrides_a_step_aside_waiting_for_the_exchange_and_ends_it_now(rig: LaneRig) -> None:
    gated(rig)
    lane = rig.lane()
    job = attempt("design")
    lane.ensure_worker(job)
    held = lane.custody.held
    assert held is not None
    thread, outcome = calling(lane, job)
    eventually(lambda: rig.requests().count("design") == 1)
    lane.custody.latch(held.grant, Drain("step_aside", said.stepping_aside("local-image"), "local-image"))
    time.sleep(0.1)
    assert alive(rig.spawned[0])
    lane.custody.latch(held.grant, Drain("handover", HANDED_OVER))
    thread.join(10)
    assert isinstance(outcome[0], LaneInterruption) and outcome[0].code == "dgx_handover"
    eventually(lambda: lane.custody.held is None)


def test_a_cancel_ends_exactly_its_own_exchange_and_no_later_one(rig: LaneRig) -> None:
    gate = gated(rig)
    lane = rig.lane()
    first = attempt("design")
    lane.ensure_worker(first)
    thread, outcome = calling(lane, first)
    eventually(lambda: rig.requests().count("design") == 1)
    halt = first.cancel()
    halt()  # Run by the job book outside its locks: it only latches.
    thread.join(10)
    assert isinstance(outcome[0], EngineStoppedError) and str(outcome[0]) == said.CANCELLED_RUNNING
    eventually(lambda: lane.custody.held is None)
    assert not alive(rig.spawned[0])
    gate.touch()
    second = attempt("design")
    lane.ensure_worker(second)
    halt()  # The old halt again, while the next job's worker loads and calls: it ends nothing.
    assert lane.call(second, lambda: design(lane)) is not None
    held = lane.custody.held
    assert held is not None and held.drain is None and alive(rig.spawned[1])


def test_memory_pressure_during_a_call_ends_it_and_its_stage_goes_back_to_the_queue(rig: LaneRig) -> None:
    gated(rig)
    lane = rig.lane()
    job = attempt("design")
    lane.ensure_worker(job)
    thread, outcome = calling(lane, job)
    eventually(lambda: rig.requests().count("design") == 1)
    time.sleep(0.05)  # The sentinel's baseline for this exchange.
    rig.memory.oom_kills += 1
    thread.join(10)
    assert isinstance(outcome[0], LaneInterruption) and outcome[0].code == "memory_short"
    eventually(lambda: lane.custody.held is None)
    assert not alive(rig.spawned[0])


def test_a_worker_that_dies_during_a_call_fails_it_and_the_next_job_gets_a_new_grant(rig: LaneRig) -> None:
    rig.plan(call="exit")
    lane = rig.lane()
    job = attempt("design")
    lane.ensure_worker(job)
    with pytest.raises(GenerationError, match="The speech engine closed its connection, so Voices stopped it."):
        lane.call(job, lambda: design(lane))
    eventually(lambda: lane.custody.held is None)
    rig.plan()
    again = attempt("design")
    lane.ensure_worker(again)
    lane.call(again, lambda: design(lane))
    first, second = rig.grants("bind")
    assert first != second and rig.grants("release") == [first]


def test_a_fatal_reply_fails_the_call_and_its_worker_goes(rig: LaneRig) -> None:
    rig.plan(call="fatal")
    lane = rig.lane()
    job = attempt("design")
    lane.ensure_worker(job)
    with pytest.raises(GenerationError, match="refused the call: The stand-in's CUDA context died."):
        lane.call(job, lambda: design(lane))
    eventually(lambda: lane.custody.held is None)
    assert not alive(rig.spawned[0])


def test_a_stop_sends_the_waiting_stage_back_and_ends_or_releases_nothing(rig: LaneRig) -> None:
    rig.host.inject("reserve", wait("gpu_in_use", "GPU slot held by local-image grant local-image-1"))
    lane = rig.lane()
    job = attempt("design")
    when(lambda: rig.calls("reserve") != [], lane.stop)
    with pytest.raises(LaneInterruption) as stopped:
        lane.ensure_worker(job)
    assert (stopped.value.code, stopped.value.text) == ("service_restarted", said.LEAVING)
    time.sleep(0.1)
    assert rig.calls("release") == [] and rig.recorded() is not None  # The unit's stop-time settle gives it back.
    with pytest.raises(LaneInterruption):
        lane.ensure_worker(attempt("design"))


def runner(rig: LaneRig, lane: CustodyLane) -> JobRunner:
    base = rig.root.parent
    context = StageContext(WorkerEngine(lane), base / "library", base / "outputs")  # type: ignore[arg-type]
    return JobRunner(JobStore(base / "jobs"), context, lane)


def test_a_design_job_runs_through_the_queue_on_one_grant_and_one_worker(rig: LaneRig) -> None:
    lane = rig.lane()
    jobs = runner(rig, lane)
    job = jobs.submit(DESIGN, client_key="pack")
    while jobs.step():
        pass
    done = jobs.get(job.id)
    assert done.state == "done" and [stage.state for stage in done.stages] == ["done", "done"]
    assert sorted(record.id for record in list_voice_records(rig.root.parent / "library")) == [
        "bright_host",
        "warm_narrator",
    ]
    assert len(rig.host.acquired) == 1 and len(rig.spawned) == 1 and rig.requests().count("design") == 2


def test_a_handover_mid_call_requeues_only_the_stopped_row_which_runs_again_on_a_new_grant(rig: LaneRig) -> None:
    gate = gated(rig, gate_from=2)
    lane = rig.lane()
    jobs = runner(rig, lane)
    job = jobs.submit(DESIGN, client_key="pack")
    when(lambda: rig.requests().count("design") == 2, lambda: rig.host.publish_notice(rig.grants("bind")[0]))
    assert jobs.step() and jobs.step()  # The first row is published; the second is stopped mid-call.
    stopped = jobs.get(job.id)
    assert [stage.state for stage in stopped.stages] == ["done", "pending"] and stopped.reason is not None
    assert (stopped.state, stopped.reason.code, stopped.reason.text) == ("queued", "dgx_handover", HANDED_OVER)
    gate.touch()
    while jobs.step():
        pass
    assert jobs.get(job.id).state == "done"
    first, second = rig.grants("bind")
    assert first != second and rig.grants("release")[0] == first and len(rig.spawned) == 2


def test_a_cancel_from_the_queue_ends_the_call_under_way_and_its_worker(rig: LaneRig) -> None:
    gated(rig)
    lane = rig.lane()
    jobs = runner(rig, lane)
    job = jobs.submit(DESIGN, client_key="pack")
    when(lambda: rig.requests().count("design") == 1, lambda: jobs.cancel(job.id))
    while jobs.step():
        pass
    assert jobs.get(job.id).state == "cancelled"
    eventually(lambda: lane.custody.held is None)
    assert not alive(rig.spawned[0]) and rig.calls("release") == ["release"]
