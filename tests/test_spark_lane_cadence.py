"""Lane contract cases 21 to 26: the next ask comes 10 to 20 s after any wait or memory release, never sooner and
never growing; memory is checked against MemTotal before the ask and MemAvailable after admission and before each
load; a grant is released every 10 s until confirmed, and nothing new starts while one stays recorded."""

import threading

import pytest
from fakes import slot_host
from fakes.slot_host import WAIT_REASONS
from spark_lane_rig import BOOT, FakeMemory, Reports, Rig, attempt, eventually, watch_releases

from voices.domain.errors import EngineStoppedError, InsufficientMemoryError, SlotRefusedError
from voices.jobs.lane import Attempt
from voices.jobs.model import WaitCode
from voices.spark.grant import Grants, settle_after_stop
from voices.spark.memory import GIB, MemoryReading
from voices.spark.slot_cli import Released, Wait


def times_of(rig: Rig, operation: str) -> list[float]:
    """Record by the lane's clock when each call of ``operation`` reached the host."""
    seen: list[float] = []
    previous = rig.host.after_call

    def after(call: dict[str, object]) -> None:
        if call["operation"] == operation:
            seen.append(rig.clock.now())
        if previous is not None:
            previous(call)

    rig.host.after_call = after
    return seen


def test_after_each_wait_the_next_ask_comes_a_fresh_10_to_20_seconds_later_with_the_hosts_reason(rig: Rig):
    rig.host.inject("reserve", *[slot_host.wait(*WAIT_REASONS["restoring"])] * 3)
    asked = times_of(rig, "reserve")
    reports = Reports()
    lane = rig.lane(ask_after=17.5)

    lane.ensure_worker(attempt("design", reports=reports))

    assert [later - earlier for earlier, later in zip(asked, asked[1:], strict=False)] == [17.5, 17.5, 17.5]
    assert rig.asks_after == [(10.0, 20.0)] * 3
    said = f"Waiting while the DGX Spark gets its GPU ready. The DGX host says: {WAIT_REASONS['restoring'][1]}"
    assert reports.seen[:3] == [("slot_wait", said, None)] * 3


def test_a_refused_reserve_fails_the_job_and_its_grant_is_settled(rig: Rig):
    rig.host.inject("reserve", slot_host.refuse())
    lane = rig.lane()

    with pytest.raises(SlotRefusedError):
        lane.ensure_worker(attempt("design"))

    eventually(lambda: lane.phase == "idle")
    assert not rig.recorded() and rig.calls("bind") == []


def test_too_little_free_memory_after_admission_releases_with_no_worker_and_waits_the_cadence(rig: Rig):
    rig.host.change(posture="standing")
    rig.memory.available = 20 * GIB

    def freed(call: dict[str, object]) -> None:
        if call["operation"] == "release":
            rig.memory.available = 100 * GIB

    rig.host.after_call = freed
    asked, released = times_of(rig, "reserve"), times_of(rig, "release")
    reports = Reports()
    lane = rig.lane()

    lane.ensure_worker(attempt("design", reports=reports))

    assert [call["operation"] for call in rig.calls()] == ["reserve", "release", "reserve", "bind", "status"]
    assert [entry["outcome"] for entry in rig.host.released] == ["kept_yielded"]  # No worker was ever started.
    assert asked[1] - released[0] >= 10.0 and rig.asks_after == [(10.0, 20.0)]
    code, text, _ = reports.seen[0]
    assert code == "memory_short"
    assert text == (
        "Waiting for memory: 20.0 GiB is free, and starting the speech engine with its first model needs 8.2 GiB "
        "besides the 16.0 GiB the host keeps free."
    )


class LoadsShrinkMemory(FakeMemory):
    """Plenty of memory until the worker has loaded one model, then too little for the next."""

    def __init__(self, rig: Rig) -> None:
        super().__init__()
        self._rig = rig

    def read(self) -> MemoryReading:
        loads = sum(event["event"] == "load" for event in self._rig.engine_events())
        self.available = 100 * GIB if loads == 0 else 20 * GIB
        return super().read()


def test_too_little_free_memory_before_a_later_load_ends_the_worker_before_the_release(rig: Rig):
    rig.memory = LoadsShrinkMemory(rig)
    releases = watch_releases(rig)

    def cancel_on_memory(job: Attempt, code: WaitCode, _text: str, _holder: str | None) -> None:
        if code == "memory_short":
            job.cancelled.set()

    job = Attempt("job-1", 0, "a1", frozenset(("design", "asr")), threading.Event(), cancel_on_memory)
    lane = rig.lane()

    with pytest.raises(EngineStoppedError):
        lane.ensure_worker(job)

    assert [event["role"] for event in rig.engine_events() if event["event"] == "load"] == ["design"]
    assert releases == [[]] and rig.asks_after == [(10.0, 20.0)]
    assert lane.phase == "idle" and not rig.recorded()


@pytest.mark.parametrize(
    ("total", "roles", "allowed"),
    [(20, ("design",), False), (25, ("design",), True), (40, ("design", "base", "asr", "align"), False)],
)
def test_memtotal_is_checked_before_any_grant_is_recorded(rig: Rig, total: int, roles, allowed: bool):
    rig.memory.total = total * GIB
    lane = rig.lane()
    if allowed:
        lane.ensure_worker(attempt(*roles))
        return
    with pytest.raises(InsufficientMemoryError, match="cannot run it here"):
        lane.ensure_worker(attempt(*roles))
    assert rig.calls() == [] and not rig.recorded()


def test_an_unconfirmed_release_is_sent_again_every_10_seconds_without_end(rig: Rig):
    rig.host.inject("release", *[slot_host.wait(*WAIT_REASONS["custody"])] * 4)
    released = times_of(rig, "release")
    lane = rig.lane()
    lane.ensure_worker(attempt("design"))

    lane.idle()
    eventually(lambda: lane.phase == "idle")

    assert [later - earlier for earlier, later in zip(released, released[1:], strict=False)] == [10.0] * 4
    assert not rig.recorded()


def test_the_settle_after_a_stop_does_nothing_while_the_service_or_its_worker_holds_the_lock(rig: Rig):
    rig.grants().record()
    assert settle_after_stop(rig.state, rig.host.cli(), 25.0) == ("lock_held", None)
    assert rig.calls() == [] and rig.recorded()


def test_the_settle_after_a_stop_retries_every_quarter_second_and_keeps_the_record_at_its_bound(rig: Rig):
    rig.grants().record()
    assert rig.lock is not None
    rig.lock.close()
    rig.lock = None
    rig.host.inject("release", *[slot_host.wait(*WAIT_REASONS["custody"])] * 100)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    outcome, answer = settle_after_stop(rig.state, rig.host.cli(), 25.0, clock=lambda: now[0], sleep=sleep)

    assert outcome == "kept" and isinstance(answer, Wait) and rig.recorded()
    assert len(rig.calls("release")) == 81 and now[0] == 20.0  # The last, sent at 20 s, can still end by 25 s.


def test_the_settle_after_a_stop_removes_a_confirmed_grant(rig: Rig):
    rig.grants().record()
    assert rig.lock is not None
    rig.lock.close()
    rig.lock = None
    outcome, answer = settle_after_stop(rig.state, rig.host.cli(), 25.0)
    assert outcome == "released" and isinstance(answer, Released) and not rig.recorded()
    assert settle_after_stop(rig.state, rig.host.cli(), 25.0) == ("nothing_recorded", None)


def test_nothing_is_asked_or_started_while_a_grant_from_an_earlier_service_is_unsettled(rig: Rig):
    old = Grants(rig.state, rig.take_lock(), rig.host.cli(), boot_id=lambda: BOOT).record()
    rig.host.inject("release", *[slot_host.wait(*WAIT_REASONS["custody"])] * 2)
    reports = Reports()
    lane = rig.lane()
    assert lane.phase == "settling"

    lane.ensure_worker(attempt("design", reports=reports))

    operations = [call["operation"] for call in rig.calls()]
    assert operations == ["release", "release", "release", "reserve", "bind", "status"]
    assert old.grant in rig.calls("release")[0]["args"]
    unsettled = [text for code, text, _ in reports.seen if code == "grant_unsettled"]
    assert unsettled and unsettled[0].endswith(f"The DGX host says: {WAIT_REASONS['custody'][1]}")


def test_the_start_of_service_settle_waits_without_end_and_stops_only_when_asked(rig: Rig):
    Grants(rig.state, rig.take_lock(), rig.host.cli(), boot_id=lambda: BOOT).record()
    rig.host.inject("release", *[slot_host.wait(*WAIT_REASONS["custody"])] * 3)
    lane = rig.lane()
    stop = threading.Event()
    released = times_of(rig, "release")

    def stop_after_two(call: dict[str, object]) -> None:
        if call["operation"] == "release" and len(rig.calls("release")) == 2:
            stop.set()

    rig.on_call(stop_after_two)
    assert lane.settle(stop) is False
    assert rig.recorded() and rig.calls("reserve") == []
    assert lane.settle(threading.Event()) is True
    assert not rig.recorded() and len(rig.calls("release")) == 4
    start = released[0]  # The second settle tries at once, then every 10 s.
    assert released == [start, start + 10.0, start + 10.0, start + 20.0]
