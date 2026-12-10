"""The living lane's grant lifecycle (`voices.spark.custody.lane`): a flushed record before the first ask, then
reserve, start, bind, open, load and call on a real worker child; every slot command under the slot mutex after the
last look at custody, never under the custody lock; one grant at a time, kept through an unclear answer and never
asked with when its record may not be on disk; and the hold-off a restarted service reads from the settle note."""

import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from custody_lane_rig import LaneRig, Reports, alive, attempt, eventually, when
from custody_tree import BOOT
from fakes.slot_host import hang

from voices.domain.errors import EngineStoppedError, GenerationError, GrantRecordError, InsufficientMemoryError
from voices.jobs.lane import LaneInterruption
from voices.spark import lane_setup as said
from voices.spark.custody.custody import Drain
from voices.spark.custody.grant_store import GrantStore, LastSettle, RecordNotFlushed, last_settle
from voices.spark.custody.launch import Exited, SlotMutex
from voices.spark.grant import GrantRecord, new_grant
from voices.spark.memory import GIB
from voices.spark.slot_cli import CommandResult
from voices.spark.worker_engine import WorkerEngine


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[LaneRig]:
    rig = LaneRig(tmp_path)
    yield rig
    rig.close()


def design(lane: object) -> object:
    return WorkerEngine(lane).design(text="Hello.", instruct="Warm.", language="English")  # type: ignore[arg-type]


def test_a_job_gets_a_worker_under_a_flushed_record_and_the_quiet_period_gives_it_back(rig: LaneRig) -> None:
    seen: list[str] = []
    rig.host.after_call = lambda call: seen.append(f"{call['operation']} recorded={rig.recorded() is not None}")
    lane = rig.lane()
    job = attempt("design", "asr")
    lane.ensure_worker(job)
    held = lane.custody.held
    assert held is not None and held.phase == "open" and held.loaded == {"design", "asr"}
    pid = rig.spawned[0]
    assert [line for line in seen if not line.startswith("status")] == ["reserve recorded=True", "bind recorded=True"]
    bind = next(call for call in rig.host.calls() if call["operation"] == "bind")
    assert bind["args"][bind["args"].index("--worker-pid") + 1] == str(pid)
    assert rig.requests() == ["open", "load", "load"]  # Behind its barrier until bound, then loaded role by role.

    audio = lane.call(job, lambda: design(lane))

    assert audio.runtime.compute is not None and audio.runtime.compute.backend == "dgx"  # type: ignore[attr-defined]
    assert audio.runtime.packages == {"fake-torch": "0.0"} and held.context.identity is not None  # type: ignore[attr-defined]
    lane.idle()
    time.sleep(0.1)
    assert rig.calls("release") == [] and alive(pid)  # Kept for its quiet period.
    rig.host.after_call = lambda call: seen.append(f"{call['operation']} alive={alive(pid)}")
    rig.clock.skip(60.0)
    eventually(lambda: lane.custody.held is None)
    assert "release alive=False" in seen and rig.recorded() is None and not alive(pid)
    state = held.launch.state
    assert isinstance(state, Exited) and state.reaped
    assert held.context.ended_for is not None and held.context.ended_for.kind == "release"
    assert held.context.identity is not None  # Readable once the grant is settled.
    note = last_settle(rig.state)
    assert note is not None and note.grant == held.grant and note.released
    assert rig.host.slot is None and len(rig.host.acquired) == 1


class Gated(SlotMutex):
    """The slot mutex, stopping the job thread just before its ``nth`` entry until the test lets it go on."""

    def __init__(self, nth: int) -> None:
        super().__init__()
        self.nth = nth
        self.entries = 0
        self.waiting, self.go = threading.Event(), threading.Event()

    def __enter__(self) -> "Gated":
        if threading.current_thread().name == "job":
            self.entries += 1
            if self.entries == self.nth:
                self.waiting.set()
                assert self.go.wait(10)
        super().__enter__()
        return self


@pytest.mark.parametrize(
    ("command", "nth", "phase", "before"),
    [("write", 1, "recording", []), ("reserve", 2, "asking", []), ("bind", 3, "admitted", ["reserve"])],
)
def test_a_slot_command_that_finds_a_drain_once_it_holds_the_slot_mutex_is_not_sent(
    rig: LaneRig, monkeypatch: pytest.MonkeyPatch, command: str, nth: int, phase: str, before: list[str]
) -> None:
    lane = rig.lane(holds=(60.0, 60.0))  # Once the grant is given back, the job holds off and asks nothing new.
    mutex = Gated(nth)  # Entries of the job thread: the record's write, the reserve, the bind.
    lane.custody.mutex = mutex
    writes: list[str] = []
    write = rig.store.write
    monkeypatch.setattr(rig.store, "write", lambda record: (writes.append(record.grant), write(record))[1])
    reports = Reports()
    job = attempt("design", reports=reports)
    worker = threading.Thread(target=lambda: pytest.raises(EngineStoppedError, lane.ensure_worker, job), name="job")
    worker.start()
    assert mutex.waiting.wait(5)
    held = lane.custody.held
    assert held is not None and held.phase == phase
    lane.custody.latch(held.grant, Drain("handover", "The host wants its GPU."))
    mutex.go.set()
    eventually(lambda: "stepping_aside" in reports.codes)
    job.cancel()()
    worker.join(5)
    assert rig.calls("reserve", "bind", "release") == [*before, "release"] and rig.grants("release") == [held.grant]
    assert writes == ([] if command == "write" else [held.grant])  # An old writer never recreates a removed record.
    assert rig.recorded() is None and rig.requests() == [] and not any(alive(pid) for pid in rig.spawned)


def test_a_bind_admitted_just_after_a_drain_opens_nothing(rig: LaneRig) -> None:
    lane = rig.lane(holds=(60.0, 60.0))

    def drained(call: dict[str, object]) -> None:
        held = lane.custody.held
        if call["operation"] == "bind" and held is not None:
            lane.custody.latch(held.grant, Drain("handover", "The host wants its GPU."))

    rig.host.after_call = drained
    reports = Reports()
    job = attempt("design", reports=reports)
    when(lambda: "stepping_aside" in reports.codes, lambda: job.cancel()())
    with pytest.raises(EngineStoppedError):
        lane.ensure_worker(job)
    assert lane.custody.held is None and rig.calls("bind", "release") == ["bind", "release"]
    assert rig.requests() == [] and not alive(rig.spawned[0])  # The barrier never opened.


def test_an_unclear_reserve_keeps_its_grant_and_the_next_ask_repeats_it(rig: LaneRig) -> None:
    rig.host.inject("reserve", hang(after_effect=True), hang())  # The host acted; its answer was lost. Then nothing.
    lane = rig.lane()
    reports = Reports()
    lane.ensure_worker(attempt("design", reports=reports))
    grants = rig.grants("reserve")
    assert len(grants) == 3 and len(set(grants)) == 1  # One grant, asked again until admitted.
    assert len(rig.host.acquired) == 1 and rig.calls("release") == []
    assert "slot_wait" in reports.codes


def test_a_record_that_may_not_be_on_disk_is_never_asked_with_and_its_grant_is_settled(rig: LaneRig) -> None:
    class Unflushed(GrantStore):
        def write(self, record: GrantRecord) -> None:
            super().write(record)
            raise RecordNotFlushed(record.grant, "Input/output error")

    rig.store = Unflushed(rig.state, rig.lock)
    lane = rig.lane()
    with pytest.raises(GrantRecordError):
        lane.ensure_worker(attempt("design"))
    eventually(lambda: lane.custody.held is None)
    assert rig.calls("reserve", "bind", "release") == ["release"] and rig.recorded() is None


def test_a_release_never_overlaps_a_reserve_or_a_bind(rig: LaneRig) -> None:
    real = rig.run

    def slow(argv: list[str], timeout: float) -> CommandResult:
        if "status" not in argv:
            time.sleep(0.03)
        return real(argv, timeout)

    rig.run = slow  # type: ignore[method-assign]
    lane = rig.lane()
    done = threading.Event()

    def hand_over() -> None:  # A handover may land at any moment, under any command.
        while not done.is_set():
            held = lane.custody.held
            if held is not None and held.phase in ("asking", "admitted", "bound"):
                lane.custody.latch(held.grant, Drain("handover", "The host wants its GPU."))
            time.sleep(0.01)

    threading.Thread(target=hand_over, daemon=True).start()
    while len(rig.grants("release")) < 4:
        job = attempt("design")
        when(lambda: len(rig.grants("release")) >= 4, lambda job=job: job.cancel()())
        with pytest.raises((EngineStoppedError, LaneInterruption, GenerationError)):
            lane.ensure_worker(job)
    done.set()
    spans = {op: [(a, b) for kind, a, b in rig.commands if kind == op] for op in ("reserve", "bind", "release")}
    assert spans["reserve"] and len(spans["release"]) >= 4
    for start, end in spans["release"]:
        assert all(end <= a or b <= start for a, b in spans["reserve"] + spans["bind"])


def test_the_custody_lock_is_free_while_a_slot_command_blocks(rig: LaneRig) -> None:
    entered, free = threading.Event(), threading.Event()
    real = rig.run

    def blocking(argv: list[str], timeout: float) -> CommandResult:
        if "reserve" in argv:
            entered.set()
            free.wait(10)
        return real(argv, timeout)

    rig.run = blocking  # type: ignore[method-assign]
    lane = rig.lane()
    job = attempt("design")
    worker = threading.Thread(target=lane.ensure_worker, args=(job,))
    worker.start()
    assert entered.wait(5)
    answered = threading.Event()

    def look() -> None:
        held = lane.custody.held
        assert held is not None and lane.custody.closed() is None
        lane.custody.observed("local-image")
        answered.set()

    threading.Thread(target=look).start()
    assert answered.wait(1)
    free.set()
    worker.join(10)
    assert lane.custody.held is not None and lane.custody.held.phase == "open"


def test_a_worker_that_cannot_open_fails_the_job_and_the_next_job_gets_a_new_grant(rig: LaneRig) -> None:
    rig.plan(open="fatal")
    lane = rig.lane()
    with pytest.raises(GenerationError, match="could not be opened on this machine: No engine on this stand-in"):
        lane.ensure_worker(attempt("design"))
    eventually(lambda: lane.custody.held is None)
    rig.plan()
    lane.ensure_worker(attempt("design"))
    first, second = rig.grants("bind")
    assert first != second and rig.grants("release") == [first] and len(rig.spawned) == 2


def test_admission_closed_by_a_notice_that_cannot_be_trusted_asks_nothing_and_says_why(rig: LaneRig) -> None:
    rig.host.publish_notice("voices-other", mode=0o644)
    lane = rig.lane(start=False)
    assert lane.custody.closed() == "has not been read yet"
    lane.start()
    eventually(lambda: lane.custody.closed() == "can be read or changed by other users")
    reports = Reports()
    job = attempt("design", reports=reports)
    when(lambda: reports.codes != [], lambda: job.cancel()())
    with pytest.raises(EngineStoppedError):
        lane.ensure_worker(job)
    why = said.notice_fault(rig.host.notice, "can be read or changed by other users")
    assert reports.seen[0] == ("dgx_handover", why, None)
    assert rig.calls("reserve") == [] and rig.recorded() is None


def test_a_job_too_large_for_this_machine_asks_nothing(rig: LaneRig) -> None:
    rig.memory.total = 20 * GIB
    lane = rig.lane()
    with pytest.raises(InsufficientMemoryError):
        lane.ensure_worker(attempt("design", "base"))
    assert lane.custody.held is None and rig.calls("reserve") == [] and rig.recorded() is None


def test_too_little_free_memory_to_start_gives_the_grant_back_and_asks_again_later(rig: LaneRig) -> None:
    rig.memory.available = 10 * GIB
    lane = rig.lane()
    reports = Reports()
    job = attempt("design", reports=reports)
    when(lambda: len(rig.grants("release")) >= 1, lambda: setattr(rig.memory, "available", 100 * GIB))
    lane.ensure_worker(job)
    assert "memory_short" in reports.codes and len(set(rig.grants("reserve"))) == 2
    assert rig.grants("release")[0] == rig.grants("reserve")[0] and len(rig.spawned) == 1


def test_a_restarted_service_holds_off_after_the_release_the_one_before_it_noted(rig: LaneRig) -> None:
    released = rig.clock()
    rig.store.note(LastSettle(new_grant(), True, None, BOOT, released))
    asked: list[float] = []
    rig.host.after_call = lambda call: asked.append(rig.clock()) if call["operation"] == "reserve" else None
    lane = rig.lane(holds=(0.3, 0.6))
    reports = Reports()
    lane.ensure_worker(attempt("design", reports=reports))
    assert reports.codes[0] == "stepping_aside"
    assert asked and asked[0] >= released + 0.3  # A status read vacant since: the short hold-off.
    assert os.getpid() == rig.host.slot["server"]  # type: ignore[index]


def test_pre_spawn_worker_root_failure_releases_grant_instead_of_stranding_launching(rig: LaneRig) -> None:
    rig.root.write_text("not a directory")
    lane = rig.lane()
    with pytest.raises(GenerationError, match="The speech engine was not started"):
        lane.ensure_worker(attempt("design"))
    eventually(lambda: lane.custody.held is None)
    assert rig.spawned == [] and len(rig.grants("reserve")) == 1 and rig.grants("release") == rig.grants("reserve")
    assert rig.recorded() is None


def test_timer_start_failure_before_popen_releases_grant(rig: LaneRig, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    real_start = threading.Timer.start

    def fail_worker_timer(self: threading.Timer) -> None:
        if self.args and str(self.args[0]).startswith("starting the speech engine"):
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Timer, "start", fail_worker_timer)
    lane = rig.lane()
    with pytest.raises(GenerationError, match="The speech engine was not started"):
        lane.ensure_worker(attempt("design"))
    eventually(lambda: lane.custody.held is None)
    assert rig.spawned == [] and len(rig.grants("reserve")) == 1 and rig.grants("release") == rig.grants("reserve")
    assert rig.recorded() is None


def test_unreadable_settle_note_and_prerelease_vacant_do_not_bypass_holdoff(
    rig: LaneRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voices.domain.errors import GrantRecordError
    from voices.spark.custody import bring_up
    from voices.spark.custody.courtesy import HOLD_LONG, Courtesy
    from voices.spark.custody.sentinel import Observer

    released = rig.clock()
    rig.store.note(LastSettle(new_grant(), True, None, BOOT, released))
    real_last = bring_up.last_settle
    fail_read = [True]

    def maybe_eio(state: object):
        if fail_read[0]:
            raise GrantRecordError("cannot be read") from OSError(5, "Input/output error")
        return real_last(state)  # type: ignore[arg-type]

    monkeypatch.setattr(bring_up, "last_settle", maybe_eio)
    lane = rig.lane(holds=(0.3, 0.6))
    reports = Reports()
    job = attempt("design", reports=reports)
    when(lambda: len(reports.seen) >= 2, lambda: job.cancel()())
    with pytest.raises(EngineStoppedError):
        lane.ensure_worker(job)
    assert rig.calls("reserve") == []  # Unreadable settle note never falls through to reserve.

    # A vacant status that began before release but returned afterward must not shorten 169 s to 35 s.
    monkeypatch.setattr(bring_up, "last_settle", real_last)
    t = [100.0]
    from voices.spark.custody.custody import Custody

    c = Custody(clock=lambda: t[0])
    court = Courtesy()
    real_cli = rig.host.cli()

    class SlowStatusCli:
        def status(self):
            t[0] = 105.0  # Release happens at 102.0 while status is in flight.
            return real_cli.status()

    Observer(c, SlowStatusCli(), court, lambda: None).look()  # type: ignore[arg-type]
    assert court.holding_off(LastSettle(new_grant(), True, None, BOOT, 102.0), BOOT, 106.0) == 102.0 + HOLD_LONG
