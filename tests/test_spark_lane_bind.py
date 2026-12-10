"""Lane contract cases 13 to 16: the barrier opens only on a validated bind ``admit``; any other answer, or a host
still changing hands after 10 s, ends and reaps the worker behind its barrier before the grant is released."""

import pytest
from fakes import slot_host
from fakes.slot_host import WAIT_REASONS
from spark_lane_rig import Reports, Rig, attempt, eventually, watch_releases

from voices.domain.errors import SlotRefusedError


def worker_pids(rig: Rig) -> list[int]:
    return [int(call["args"][-2]) for call in rig.calls("bind")]


def opened_by(rig: Rig) -> list[int]:
    """The worker processes that passed their barrier and imported the engines module."""
    return [event["pid"] for event in rig.engine_events() if event["event"] == "imported"]


def test_a_bind_answered_host_changing_once_is_sent_again_and_the_barrier_opens_once(rig: Rig):
    rig.host.inject("bind", slot_host.wait(*WAIT_REASONS["yielding"]))
    bound: list[float] = []
    rig.on_call(lambda call: bound.append(rig.clock.now()) if call["operation"] == "bind" else None)
    reports = Reports()
    lane = rig.lane()

    lane.ensure_worker(attempt("design", reports=reports))

    binds = rig.calls("bind")
    assert len(binds) == 2 and len(set(worker_pids(rig))) == 1
    assert bound[1] - bound[0] == 2.0
    assert opened_by(rig) == worker_pids(rig)[:1]
    assert [event["event"] for event in rig.engine_events()].count("opened") == 1
    said = f"Waiting while the DGX Spark gets its GPU ready. The DGX host says: {WAIT_REASONS['yielding'][1]}"
    assert ("slot_wait", said, None) in reports.seen
    assert rig.calls("release") == [] and lane.phase == "bound"


def test_a_host_still_changing_after_ten_seconds_gets_its_worker_killed_and_reaped_before_the_release(rig: Rig):
    rig.host.inject("bind", *[slot_host.wait(*WAIT_REASONS["start_intent"])] * 6)
    releases = watch_releases(rig)
    lane = rig.lane()

    lane.ensure_worker(attempt("design"))

    first, second = worker_pids(rig)[0], worker_pids(rig)[-1]
    assert worker_pids(rig).count(first) == 6  # At 0, 2, 4, 6, 8 and 10 s, then no more.
    assert releases[0] == []
    assert opened_by(rig) == [second] and first != second
    operations = [call["operation"] for call in rig.calls()]
    assert operations == ["reserve"] + ["bind"] * 6 + ["release", "reserve", "bind", "status"]
    assert rig.asks_after == [(10.0, 20.0)]


ENDINGS = {
    "gpu_in_use": slot_host.wait(*WAIT_REASONS["foreign_gpu"]),
    "custody": slot_host.wait(*WAIT_REASONS["custody"]),
    "gpu_context": slot_host.wait(*WAIT_REASONS["gpu_context"]),
    "exit_1": slot_host.error(1, "dgx_lane_error", "GPU slot probe failed"),
    "exit_2": slot_host.error(2, "invalid_arguments", "unrecognized arguments"),
    "lost": slot_host.hang(after_effect=True),
    "other_grant": slot_host.output(
        '{"decision":"admit","owner":"voices","grant":"voices-00000000-0000-4000-8000-000000000000"}\n'
    ),
    "not_json": slot_host.output("admit\n"),
}


@pytest.mark.parametrize("answer", sorted(ENDINGS))
def test_any_other_bind_answer_ends_the_worker_behind_its_barrier_before_the_release(rig: Rig, answer: str):
    rig.host.inject("bind", ENDINGS[answer])
    releases = watch_releases(rig)
    lane = rig.lane()

    lane.ensure_worker(attempt("design"))

    first, second = worker_pids(rig)
    assert first != second and opened_by(rig) == [second]
    assert releases[0] == []
    assert [call["operation"] for call in rig.calls()] == ["reserve", "bind", "release", "reserve", "bind", "status"]
    assert rig.asks_after == [(10.0, 20.0)]


def test_a_refused_bind_fails_the_job_after_the_worker_is_reaped_and_settles_the_grant(rig: Rig):
    rig.host.inject("bind", slot_host.refuse("Unsupported request"))
    releases = watch_releases(rig)
    lane = rig.lane()

    with pytest.raises(SlotRefusedError, match="refuses"):
        lane.ensure_worker(attempt("design"))

    assert opened_by(rig) == []
    eventually(lambda: lane.phase == "idle")
    assert releases == [[]] and not rig.recorded()
