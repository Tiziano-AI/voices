"""Lane contract cases 27 to 33 and the quiet period: while Voices holds the GPU it reads the host's status every 5 s
when its worker idles and after each worker call; for a studio waiting behind it, an idle worker goes at once and a
busy one after its current call, and no ask follows until that studio holds the GPU or 35 s pass. An ordinary
release holds nothing off; a status that does not say so changes nothing; no two ``gpu-slot`` calls ever overlap."""

import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import slot_host
from spark_lane_rig import SETTINGS, Reports, Rig, attempt, eventually, watch_releases, when

from voices.jobs.lane import LaneInterruption
from voices.spark import lane_setup as said
from voices.spark.lane import SlotLane
from voices.spark.lane_setup import LaneSettings
from voices.spark.slot_cli import CommandResult, SlotCli
from voices.spark.worker_engine import WorkerEngine

QUIET = replace(SETTINGS, quiet=180.0)


def design(engine: WorkerEngine) -> object:
    return engine.design(text="Hello.", instruct="Warm.", language="English")


def times_of(rig: Rig, operation: str) -> list[float]:
    """When, by the lane's clock, each call of ``operation`` reached the host."""
    seen: list[float] = []
    rig.on_call(lambda call: seen.append(rig.clock.now()) if call["operation"] == operation else None)
    return seen


def served(rig: Rig, settings: LaneSettings = QUIET) -> tuple[SlotLane, float]:
    """A lane whose worker has answered one call; the lane's time when it did."""
    lane = rig.lane(settings=settings)
    engine, job = WorkerEngine(lane), attempt("design")
    lane.ensure_worker(job)
    lane.call(job, lambda: design(engine))
    return lane, rig.clock.now()


def stepped_aside(rig: Rig) -> tuple[SlotLane, float]:
    """An idle worker let go for local-image; the lane's time of that release. The waiter then lapses."""
    released = times_of(rig, "release")
    lane, _ = served(rig)
    rig.host.stamp_waiter("local-image")
    lane.idle()
    eventually(lambda: lane.phase == "idle" and len(released) == 1)
    rig.host.stamp_waiter("local-image", age=60.0)  # Older than the host's 35 s: it waits no more.
    return lane, released[0]


def test_case_27_an_idle_worker_is_let_go_at_the_next_status_that_shows_a_studio_waiting(rig: Rig):
    releases, released, statuses = watch_releases(rig), times_of(rig, "release"), times_of(rig, "status")
    lane, called = served(rig)
    rig.host.stamp_waiter("local-image")

    lane.idle()

    eventually(lambda: lane.phase == "idle")
    assert statuses[-1] == released[0] == called + 5.0  # Not at the end of the 180 s quiet period.
    assert releases == [[]] and not rig.recorded()
    assert [entry["outcome"] for entry in rig.host.released] == ["passed_through"]


def test_case_28_a_busy_worker_ends_its_current_call_then_goes(rig: Rig):
    rig.plan(faults={"design": {"sleep": 0.3}})
    releases = watch_releases(rig)
    lane = rig.lane(settings=QUIET)
    engine, job = WorkerEngine(lane), attempt("design")
    lane.ensure_worker(job)
    first: list[object] = []
    when(lambda: any(entry["event"] == "design" for entry in rig.engine_events()), rig.host.stamp_waiter)

    with pytest.raises(LaneInterruption) as aside:
        lane.call(job, lambda: (first.append(design(engine)), design(engine)))

    assert len(first) == 1  # The call under way ended with its answer; the next was never sent.
    assert [entry["event"] for entry in rig.engine_events()].count("design") == 1
    text = said.stepping_aside("local-image")
    assert (aside.value.code, aside.value.text, aside.value.holder) == ("stepping_aside", text, "local-image")
    eventually(lambda: lane.phase == "idle")  # The queue still holds the job: no idle() was needed.
    assert releases == [[]] and [entry["outcome"] for entry in rig.host.released] == ["passed_through"]


def test_case_29_the_hold_off_ends_once_a_status_shows_that_studio_holding_the_gpu(rig: Rig):
    lane, released = stepped_aside(rig)
    statuses, reserves = times_of(rig, "status"), times_of(rig, "reserve")

    def claim_then_leave(call: dict[str, object]) -> None:
        if call["operation"] == "status" and len(statuses) == 1:
            rig.host.claim("local-image")  # The next status shows it holding the GPU.
        slot = rig.host.slot
        if call["operation"] == "reserve" and slot is not None and slot["owner"] == "local-image":
            rig.host.vacate()

    rig.on_call(claim_then_leave)
    reports = Reports()

    lane.ensure_worker(attempt("design", reports=reports))

    assert statuses[:2] == [released, released + 5.0] and reserves[0] == released + 5.0
    assert reports.seen[0] == ("stepping_aside", said.holding_off("local-image", 35.0), "local-image")
    assert lane.phase == "bound"


def test_case_30_without_that_studio_holding_the_gpu_the_hold_off_ends_after_35_seconds(rig: Rig):
    lane, released = stepped_aside(rig)
    statuses, reserves = times_of(rig, "status"), times_of(rig, "reserve")

    lane.ensure_worker(attempt("design"))

    assert statuses[:7] == [released + 5.0 * n for n in range(7)]
    assert reserves[0] == released + 35.0 and lane.phase == "bound"
    turn = [seconds for name, seconds in rig.clock.waits if name == threading.current_thread().name]
    assert max(turn) <= SETTINGS.notice_every  # The hold-off reads the notice as often as every wait on the turn.


@pytest.mark.parametrize("how", ["quiet_period", "release_now"])
def test_case_31_an_ordinary_release_holds_no_ask_off(rig: Rig, how: str):
    released, reserves = times_of(rig, "release"), times_of(rig, "reserve")
    rig.clock.real.add("voices-lane-keeper")
    lane, called = served(rig, SETTINGS if how == "quiet_period" else QUIET)
    lane.idle()
    if how == "release_now":
        eventually(lambda: ("voices-lane-keeper", 5.0) in rig.clock.waits)  # Kept, then let go at once.
        lane.release_now()
    eventually(lambda: lane.phase == "idle")
    after = len(rig.calls())

    lane.ensure_worker(attempt("design"))

    assert released == [called] and reserves[-1] == called
    assert [call["operation"] for call in rig.calls()[after:]] == ["reserve", "bind", "status"]


def test_case_32_no_two_gpu_slot_calls_ever_overlap(rig: Rig):
    spans: list[tuple[float, float]] = []

    def run(argv: list[str], timeout: float) -> CommandResult:
        began = time.monotonic()
        result = rig.host.run(argv, timeout)
        spans.append((began, time.monotonic()))
        return result

    cli = SlotCli(rig.host.serve_py, Path(sys.executable), run=run)
    lane = rig.lane(cli=cli, settings=QUIET)
    engine = WorkerEngine(lane)
    for _ in range(3):  # The keeper reads the status through each quiet period while the next job asks.
        job = attempt("design")
        lane.ensure_worker(job)
        lane.call(job, lambda: design(engine))
        lane.idle()
    eventually(lambda: lane.phase == "idle")

    assert len(spans) > 20 and rig.calls("status") and rig.calls("reserve")
    ordered = sorted(spans)
    assert all(later[0] >= earlier[1] for earlier, later in zip(ordered, ordered[1:], strict=False))
    assert not any(call["overlapped"] for call in rig.calls())


BAD_STATUS = {
    "four_keys": slot_host.four_key_status(),
    "exit_2": slot_host.error(2, "invalid_arguments", "bad --owner"),
    "lost": slot_host.hang(),
    "unresolved": None,
}


@pytest.mark.parametrize("bad", BAD_STATUS.values(), ids=BAD_STATUS.keys())
def test_case_33_a_status_that_does_not_say_who_waits_changes_nothing(rig: Rig, bad: slot_host.Fault | None):
    lane = rig.lane()
    engine, job = WorkerEngine(lane), attempt("design")
    lane.ensure_worker(job)
    rig.host.stamp_waiter("local-image")  # A status in the contract's shape would now say local-image waits.
    if bad is None:
        rig.host.change(unresolved=True)
    else:
        rig.host.inject("status", bad, bad)

    lane.call(job, lambda: design(engine))
    lane.call(job, lambda: design(engine))

    assert len(rig.calls("status")) == 3 and rig.calls("release") == []
    assert len(rig.worker_pids()) == 1 and lane.phase == "bound"
    rig.host.change(unresolved=False)


def test_an_idle_worker_is_kept_180_seconds_after_its_last_call_reading_the_status_every_5(rig: Rig):
    assert LaneSettings().quiet == 180.0
    released, statuses = times_of(rig, "release"), times_of(rig, "status")
    lane, called = served(rig)

    lane.idle()

    eventually(lambda: lane.phase == "idle")
    assert released == [called + 180.0]
    assert statuses[2:] == [called + 5.0 * n for n in range(1, 36)]  # After the load and the call, then idle.


def test_release_now_while_a_job_runs_lets_the_worker_go_once_the_queue_is_empty(rig: Rig):
    released = times_of(rig, "release")
    lane = rig.lane(settings=QUIET)
    engine, job = WorkerEngine(lane), attempt("design")
    lane.ensure_worker(job)

    lane.release_now()
    time.sleep(0.1)  # The keeper had its chance, and kept the worker for the job.
    assert rig.calls("release") == [] and lane.phase == "bound"
    lane.call(job, lambda: design(engine))
    called = rig.clock.now()
    lane.idle()

    eventually(lambda: lane.phase == "idle")
    assert released == [called] and len(rig.worker_pids()) == 1
