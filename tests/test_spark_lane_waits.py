"""Every wait the DGX Spark lane makes on its turn reads the handover notice at least once a notice interval, so a
notice that lands while it waits for its next release, its next ask or its next bind gets the GPU back within that
interval, inside the host's 30 s. And a job whose wait cannot be shown leaves the lane as it can go on from, at each
point the lane shows one: a grant being asked for is settled, a worker not yet bound is ended and reaped before the
release, a bound worker stays for the next job, and the next job gets a worker."""

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace

import pytest
from fakes import slot_host
from fakes.slot_host import WAIT_REASONS
from spark_lane_rig import BOOT, SETTINGS, Reports, Rig, alive, attempt, eventually, watch_releases

from voices.jobs.lane import Attempt
from voices.jobs.model import WaitCode
from voices.spark.grant import Grants
from voices.spark.lane import SlotLane
from voices.spark.worker_engine import WorkerEngine

OTHER_GRANT = "voices-00000000-0000-4000-8000-000000000000"
QUIET = replace(SETTINGS, quiet=180.0)


def times_of(rig: Rig, operation: str) -> list[float]:
    """When, by the lane's clock, each call of ``operation`` reached the host."""
    seen: list[float] = []
    rig.on_call(lambda call: seen.append(rig.clock.now()) if call["operation"] == operation else None)
    return seen


def reclaimed_after(rig: Rig, operation: str, seconds: float) -> list[float]:
    """Publish a handover notice for the recorded grant ``seconds`` after the first ``operation``; return when."""
    noticed: list[float] = []

    def reclaim(call: dict[str, object]) -> None:
        if call["operation"] == operation and not noticed:
            noticed.append(rig.clock.now() + seconds)
            rig.clock.at(noticed[0], lambda: rig.host.publish_notice(rig.grant()))

    rig.on_call(reclaim)
    return noticed


def turn_waits(rig: Rig) -> list[float]:
    """Every wait this test's thread made on the lane's clock, each one on the lane's turn."""
    return [seconds for name, seconds in rig.clock.waits if name == threading.current_thread().name]


def test_the_settle_at_service_start_releases_within_a_notice_interval_of_a_handover(rig: Rig):
    Grants(rig.state, rig.take_lock(), rig.host.cli(), boot_id=lambda: BOOT).record()
    rig.host.inject("release", *[slot_host.wait(*WAIT_REASONS["custody"])] * 3)
    released = times_of(rig, "release")
    lane = rig.lane()
    noticed = rig.clock.now() + 3.0  # Three seconds into the ten before the next release.
    rig.clock.at(noticed, lambda: rig.host.publish_notice(rig.grant()))

    assert lane.settle(threading.Event()) is True

    assert released[0] == noticed - 3.0 and noticed <= released[1] <= noticed + SETTINGS.notice_every
    assert [later - earlier for earlier, later in zip(released[1:], released[2:], strict=False)] == pytest.approx(
        [SETTINGS.release_soon] * 2
    )
    assert max(turn_waits(rig)) <= SETTINGS.notice_every and not rig.recorded()


def test_a_notice_for_a_grant_admitted_without_a_clear_answer_ends_the_wait_for_the_next_ask(rig: Rig):
    rig.host.inject("reserve", slot_host.hang(after_effect=True))  # The host admits the grant; its answer is lost.
    released, reserves = times_of(rig, "release"), times_of(rig, "reserve")
    noticed = reclaimed_after(rig, "reserve", 4.0)
    lane = rig.lane()

    lane.ensure_worker(attempt("design"))

    assert noticed[0] <= released[0] <= noticed[0] + SETTINGS.notice_every
    assert [entry["outcome"] for entry in rig.host.released] == ["returned"]
    first, second = (call["args"][call["args"].index("--grant") + 1] for call in rig.calls("reserve"))
    assert first != second and reserves[1] == reserves[0] + 13.0  # The next ask still keeps its cadence.
    assert max(turn_waits(rig)) <= SETTINGS.notice_every and lane.phase == "bound"


def test_a_notice_between_two_binds_sends_no_other_bind_and_releases_within_a_notice_interval(rig: Rig):
    rig.host.inject("bind", slot_host.wait(*WAIT_REASONS["yielding"]))
    releases = watch_releases(rig)
    released = times_of(rig, "release")
    noticed = reclaimed_after(rig, "bind", 1.0)  # Within the 2 s before the bind would go again.
    lane = rig.lane()

    lane.ensure_worker(attempt("design"))  # The next ask gets a new grant and worker.

    first, second = rig.worker_pids()
    assert first != second and releases[0] == [] and not alive(first)
    assert noticed[0] <= released[0] <= noticed[0] + SETTINGS.notice_every
    assert [call["operation"] for call in rig.calls()] == ["reserve", "bind", "release", "reserve", "bind", "status"]
    assert max(turn_waits(rig)) <= SETTINGS.notice_every and lane.phase == "bound"


class Unshown(RuntimeError):
    """What a job's report raised."""


@dataclass
class ShowingFails(Reports):
    """Reports that raise at the ``nth`` report of ``code``."""

    code: WaitCode = "slot_wait"
    nth: int = 1

    def __call__(self, attempt: Attempt, code: WaitCode, text: str, holder: str | None) -> None:
        super().__call__(attempt, code, text, holder)
        if code == self.code and self.codes.count(code) == self.nth:
            raise Unshown(f"The job could not be shown waiting ({code}).")


def plain(rig: Rig) -> tuple[SlotLane, Callable[[], None]]:
    return rig.lane(), lambda: None


def settling(rig: Rig) -> tuple[SlotLane, Callable[[], None]]:
    Grants(rig.state, rig.take_lock(), rig.host.cli(), boot_id=lambda: BOOT).record()
    rig.host.inject("release", slot_host.wait(*WAIT_REASONS["custody"]))
    return rig.lane(), lambda: None


def notice_fault(rig: Rig) -> tuple[SlotLane, Callable[[], None]]:
    rig.host.publish_notice(OTHER_GRANT, raw=b"[]")
    return rig.lane(), rig.host.withdraw_notice


def held_by_another(rig: Rig) -> tuple[SlotLane, Callable[[], None]]:
    rig.host.claim("local-image")
    return rig.lane(), rig.host.vacate


def changing_hands(rig: Rig) -> tuple[SlotLane, Callable[[], None]]:
    rig.host.inject("bind", slot_host.wait(*WAIT_REASONS["yielding"]))
    return rig.lane(), lambda: None


def fault_once_bound(rig: Rig) -> tuple[SlotLane, Callable[[], None]]:
    def unreadable(call: dict[str, object]) -> None:
        if call["operation"] == "bind" and len(rig.calls("bind")) == 1:
            rig.host.publish_notice(OTHER_GRANT, raw=b"[]")

    rig.on_call(unreadable)
    return rig.lane(), rig.host.withdraw_notice


def stepped_aside(rig: Rig) -> tuple[SlotLane, Callable[[], None]]:
    """An idle worker let go for local-image, which then stops waiting: the next ask is held off."""
    lane, job = rig.lane(settings=QUIET), attempt("design")
    engine = WorkerEngine(lane)
    lane.ensure_worker(job)
    lane.call(job, lambda: engine.design(text="Hello.", instruct="Warm.", language="English"))
    rig.host.stamp_waiter("local-image")
    lane.idle()
    eventually(lambda: lane.phase == "idle" and len(rig.calls("release")) == 1)
    rig.host.stamp_waiter("local-image", age=60.0)
    return lane, lambda: None


POINTS = {  # Where the lane shows a wait: the code shown, which of its reports raises, and how the test gets there.
    "settling": ("grant_unsettled", 1, settling),
    "notice_fault": ("dgx_handover", 1, notice_fault),
    "next_ask": ("slot_wait", 1, held_by_another),
    "starting": ("loading_model", 1, plain),
    "bind_again": ("slot_wait", 1, changing_hands),
    "bound_notice_fault": ("dgx_handover", 1, fault_once_bound),
    "loading": ("loading_model", 2, plain),
    "holding_off": ("stepping_aside", 1, stepped_aside),
}


@pytest.mark.parametrize(("code", "nth", "prepare"), POINTS.values(), ids=POINTS.keys())
def test_a_wait_that_cannot_be_shown_leaves_the_lane_as_it_can_go_on_from(rig: Rig, code, nth, prepare):
    releases = watch_releases(rig)
    lane, undo = prepare(rig)

    with pytest.raises(Unshown):
        lane.ensure_worker(attempt("design", reports=ShowingFails(code=code, nth=nth)))

    undo()  # The host gives nothing back while its own notice is malformed.
    if lane.phase == "bound":  # Only a worker bound and open stays, for the next job.
        assert code == "loading_model" and alive(rig.worker_pids()[-1])
    else:
        eventually(lambda: lane.phase == "idle")
        assert not rig.recorded()
    job, engine = attempt("design"), WorkerEngine(lane)
    lane.ensure_worker(job)
    audio = lane.call(job, lambda: engine.design(text="Hello.", instruct="Warm.", language="English"))
    assert len(audio.samples) == 2_400
    lane.idle()
    eventually(lambda: lane.phase == "idle")
    assert all(living == [] for living in releases) and not rig.recorded()
    assert not any(alive(pid) for pid in rig.worker_pids())
