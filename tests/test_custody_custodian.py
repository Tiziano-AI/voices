"""The living lane's custodian (`voices.spark.custody.custodian`): the one thread that ends a worker, proves, releases,
notes, reaps and removes, in that order; the deliberate exits; and the watchdog, which goes silent while the custodian
is stuck or the sentinel stale. Each pass is driven here by hand (`Custodian.tend`) unless the watchdog is the point.

Leaders are real short-lived children started by the grant's own launch; the kernel's records of where they are come
from the made-up tree (`custody_tree.Tree`), and the host is the stand-in DGX host, both through `custody_lane_rig`.
"""

import os
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from custody_lane_rig import FAST, Died, LaneRig, alive, attempt, eventually
from fakes.slot_host import wait

from voices.domain.errors import GrantRecordError
from voices.spark.custody.custodian import EXITED, Custodian
from voices.spark.custody.custody import Custody, Drain, Held, Times
from voices.spark.custody.grant_store import GrantStore, LastSettle, last_settle
from voices.spark.custody.lane import guarded
from voices.spark.custody.launch import Exited, Launch
from voices.spark.custody.seam import worker_branch
from voices.spark.grant import GrantRecord, new_grant
from voices.spark.slot_cli import CommandResult, SlotCli

STALLS = "import time\ntime.sleep(60)\n"
EXITS = "raise SystemExit(3)\n"


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[LaneRig]:
    rig = LaneRig(tmp_path)
    yield rig
    rig.close()


class Store(GrantStore):
    """The real store, with its next removals failing as a test says."""

    def __init__(self, rig: LaneRig) -> None:
        super().__init__(rig.state, rig.lock)
        self.failures: list[Exception] = []

    def remove(self, record: GrantRecord) -> None:
        if self.failures:
            raise self.failures.pop(0)
        super().remove(record)


def custodian(rig: LaneRig, times: Times = FAST, store: GrantStore | None = None) -> tuple[Custody, Custodian]:
    custody = Custody(times, clock=rig.clock)
    custody.noticed(None)
    cli = SlotCli(rig.host.serve_py, Path(sys.executable), run=rig.run)
    store = store or rig.store
    keeper = Custodian(custody, store, cli, rig.tree.kernel, notify=rig.notify, exit=rig.exit)
    return custody, keeper


def granted(rig: LaneRig, custody: Custody) -> Held:
    """A grant recorded, admitted by the host and held, with a launch that has not started."""
    record = GrantRecord(new_grant(), datetime(2026, 12, 10, tzinfo=UTC), "6f1c2a4e-8b3d-4e5f-9a7b-0c1d2e3f4a5b", 1)
    with custody.mutex:
        rig.store.write(record)
    assert custody.begin(record, Launch(record.grant, rig.tree.kernel, exit=rig.exit, popen=rig.popen)) is not None
    assert custody.advance(record.grant, "recording", "asking")
    assert type(rig.host.cli().reserve(record.grant)).__name__ == "Admit"
    assert custody.advance(record.grant, "asking", "admitted")
    held = custody.held
    assert held is not None
    return held


def start(rig: LaneRig, held: Held, script: str) -> int:
    """Start ``held``'s leader running ``script``; the pipes' far ends are closed at once."""
    path = rig.root.parent / "leader.py"
    path.write_text(script)
    requests, frames = os.pipe(), os.pipe()
    assert held.launch.admit()
    pid = held.launch.start(Path(sys.executable), path, cwd=path.parent, env={}, stdin=requests[0], stdout=frames[1])
    os.close(requests[1])
    os.close(frames[0])
    return pid


def log(rig: LaneRig) -> list[str]:
    """What happened, in order: the kernel's reads and kills, and the host's calls with what was on disk then."""
    events: list[str] = []

    def record(call: dict[str, object]) -> None:
        note = last_settle(rig.state)
        events.append(
            f"{call['operation']} recorded={rig.recorded() is not None} "
            f"pending={note is not None and note.pending} released={note is not None and note.released}"
        )

    rig.host.after_call = record
    return events


def test_a_workerless_grant_is_released_by_the_none_case_of_the_proof_then_noted_then_removed(rig: LaneRig) -> None:
    custody, keeper = custodian(rig)
    held = granted(rig, custody)
    events = log(rig)
    keeper.tend()  # No drain: nothing is ended or released.
    assert rig.calls("release") == [] and custody.held is not None
    custody.latch(held.grant, Drain("release", "The queue is empty."))
    rig.tree.kernel.events.clear()
    keeper.tend()
    assert events == ["release recorded=True pending=True released=False"]  # Pending noted before release.
    assert ("populated", worker_branch(held.grant)) in rig.tree.kernel.events  # The proof read C/worker-G.
    assert custody.held is None and rig.recorded() is None
    note = last_settle(rig.state)
    assert note is not None and (note.grant, note.released, note.reason) == (held.grant, True, None)
    assert abs(note.at - rig.clock()) < 5.0  # On custody's boot-time clock: the hold-off's anchor.
    assert len(rig.host.released) == 1 and rig.host.slot is None


def test_nothing_is_released_until_the_leader_is_seen_to_exit_and_its_cgroup_reads_empty(rig: LaneRig) -> None:
    custody, keeper = custodian(rig)
    held = granted(rig, custody)
    pid = start(rig, held, STALLS)
    branch = worker_branch(held.grant)
    rig.tree.mortal.discard(branch)  # Its kill leaves the cgroup populated: an escapee the kernel still counts.
    custody.latch(held.grant, Drain("handover", "The host needs its GPU."))
    eventually(lambda: (keeper.tend(), isinstance(held.launch.state, Exited))[1])
    assert not alive(pid) and rig.calls("release") == []
    current = custody.held
    assert current is not None and current.unsettled is not None and "still holds processes" in current.unsettled
    assert held.context.ended_for == Drain("handover", "The host needs its GPU.")
    rig.tree.cgroup(branch)  # The escapee is gone too.
    keeper.tend()
    assert rig.calls("release") == ["release"] and custody.held is None
    state = held.launch.state
    assert isinstance(state, Exited) and state.reaped and state.status == -9  # Reaped by the custodian alone.


def test_a_leader_that_exits_by_itself_gets_a_now_drain_and_its_grant_goes(rig: LaneRig) -> None:
    custody, keeper = custodian(rig)
    held = granted(rig, custody)
    start(rig, held, EXITS)
    eventually(lambda: (keeper.tend(), custody.held is not None and custody.held.drain is not None)[1])
    assert custody.held is not None and custody.held.drain == Drain("failed", EXITED)
    eventually(lambda: (keeper.tend(), custody.held is None)[1])
    state = held.launch.state
    assert rig.calls("release") == ["release"] and isinstance(state, Exited) and state.status == 3 and state.reaped


@pytest.mark.parametrize(
    ("kind", "soon"), [("release", False), ("memory", False), ("handover", True), ("step_aside", True)]
)
def test_a_release_answered_wait_keeps_the_grant_and_goes_again_soon_only_for_a_waiting_claimant(
    rig: LaneRig, kind: str, soon: bool
) -> None:
    custody, keeper = custodian(rig, replace(FAST, release_every=30.0, release_soon=0.5))
    held = granted(rig, custody)
    rig.host.inject("release", wait("gpu_in_use", "A probe still runs"))
    custody.latch(held.grant, Drain(kind, "Going.", "local-image" if kind == "step_aside" else None))  # type: ignore[arg-type]
    keeper.tend()
    current = custody.held
    assert current is not None and current.unsettled == "The DGX host answered wait: A probe still runs"
    keeper.tend()
    assert rig.calls("release") == ["release"]  # Not again before its interval.
    rig.clock.skip(0.6)
    keeper.tend()
    assert rig.calls("release") == (["release", "release"] if soon else ["release"])
    rig.clock.skip(30.0)
    keeper.tend()
    assert custody.held is None and rig.grants("release") == [held.grant, held.grant]


def test_after_the_acknowledgement_only_local_clean_up_is_retried(rig: LaneRig) -> None:
    store = Store(rig)
    custody, keeper = custodian(rig, store=store)
    held = granted(rig, custody)
    store.failures.append(OSError(5, "Input/output error"))
    custody.latch(held.grant, Drain("release", "The queue is empty."))
    keeper.tend()
    current = custody.held
    assert current is not None and current.phase == "acknowledged" and rig.recorded() is not None
    assert current.unsettled is not None and "could not yet tidy up" in current.unsettled
    assert custody.closed() is None and not custody.may(held.grant, "acknowledged")
    rig.clock.skip(FAST.release_every)
    keeper.tend()
    assert custody.held is None and rig.recorded() is None
    assert rig.calls("release") == ["release"]  # Never released again.


def test_a_record_naming_another_grant_at_removal_ends_the_service(rig: LaneRig) -> None:
    store = Store(rig)
    custody, keeper = custodian(rig, store=store)
    held = granted(rig, custody)
    store.failures.append(GrantRecordError("grant.json no longer holds it"))
    custody.latch(held.grant, Drain("release", "The queue is empty."))
    with pytest.raises(Died):
        keeper.tend()
    assert rig.exits == ["the grant record no longer holds the grant Voices released (grant.json no longer holds it)"]


def test_the_watchdog_is_pinged_after_each_pass_once_ready_while_the_notice_is_read(rig: LaneRig) -> None:
    custody, keeper = custodian(rig, replace(FAST, notice_stale=0.3))
    reading = threading.Event()
    reading.set()

    def sentinel() -> None:
        while not custody.stopping:
            if reading.is_set():
                custody.noticed(None)
            time.sleep(0.01)

    threading.Thread(target=sentinel, daemon=True).start()
    thread = threading.Thread(target=keeper.run, daemon=True)
    thread.start()
    time.sleep(0.1)
    assert rig.notified == []  # Not before the service said it is ready.
    keeper.ready()
    eventually(lambda: len(rig.notified) >= 3)
    assert set(rig.notified) == {"WATCHDOG=1"}
    reading.clear()  # The sentinel stops completing reads.
    eventually(lambda: not custody.notice_fresh())
    time.sleep(0.05)
    silent = len(rig.notified)
    time.sleep(0.2)
    assert len(rig.notified) == silent
    reading.set()
    eventually(lambda: len(rig.notified) > silent)
    custody.stop()
    thread.join(5)


def test_the_watchdog_goes_silent_while_the_custodian_is_stuck_in_a_slot_command(rig: LaneRig) -> None:
    custody, keeper = custodian(rig)
    held = granted(rig, custody)
    stuck, free = threading.Event(), threading.Event()

    def blocking(argv: list[str], timeout: float) -> CommandResult:
        if "release" in argv:
            stuck.set()
            free.wait(10)
        return rig.run(argv, timeout)

    keeper._cli = SlotCli(rig.host.serve_py, Path(sys.executable), run=blocking)  # pyright: ignore[reportPrivateUsage]
    keeper.ready()
    thread = threading.Thread(target=keeper.run, daemon=True)
    thread.start()
    eventually(lambda: len(rig.notified) >= 2)
    custody.latch(held.grant, Drain("release", "The queue is empty."))
    assert stuck.wait(5)
    time.sleep(0.05)
    pinged = len(rig.notified)
    seen = custody.held  # The custody lock is free while the command blocks under the slot mutex.
    assert seen is not None and seen.unsettled is None and not custody.mutex.held()
    time.sleep(0.2)
    assert len(rig.notified) == pinged
    free.set()
    eventually(lambda: custody.held is None and len(rig.notified) > pinged)
    custody.stop()
    thread.join(5)


def test_a_slot_command_that_cannot_start_or_is_not_seen_to_end_ends_the_service() -> None:
    reasons: list[str] = []

    def exit(reason: str) -> None:
        reasons.append(reason)

    fine = guarded(lambda _argv, _timeout: CommandResult(0, b"{}"), exit=exit)  # type: ignore[arg-type]
    assert fine(["serve.py"], 5.0) == CommandResult(0, b"{}") and reasons == []
    missing = CommandResult(None, b"", "could not be started (No such file or directory)")
    guarded(lambda _argv, _timeout: missing, exit=exit)(["serve.py"], 5.0)  # type: ignore[arg-type]
    assert reasons == ["DGX's gpu-slot command could not be started (No such file or directory)"]
    timed_out = CommandResult(None, b"", "did not exit within 5 s")
    guarded(lambda _argv, _timeout: timed_out, exit=exit)(["serve.py"], 5.0)  # type: ignore[arg-type]
    assert len(reasons) == 1  # Killed and seen to end: an unclear answer, not a lost command.

    def stuck(_argv: object, _timeout: float) -> CommandResult:
        time.sleep(0.3)
        return CommandResult(0, b"{}")

    guarded(stuck, exit=exit, end_within=0.05)(["serve.py"], 0.05)  # type: ignore[arg-type]
    assert reasons[1:] == ["DGX's gpu-slot command did not end within 0.1 s"]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_lane_thread_that_dies_while_no_stop_was_asked_ends_the_service(rig: LaneRig) -> None:
    broken = threading.Event()
    real = rig.run

    def run(argv: list[str], timeout: float) -> CommandResult:
        if broken.is_set() and "status" in argv:
            raise RuntimeError("the observer broke")
        return real(argv, timeout)

    rig.run = run  # type: ignore[method-assign]
    lane = rig.lane()
    lane.ensure_worker(attempt("design"))
    broken.set()
    eventually(lambda: rig.exits != [])
    assert rig.exits == ["the lane's observer thread failed (RuntimeError('the observer broke'))"]
    assert lane.custody.stopping  # The process's death, in this test: nothing more is admitted or released.
    assert rig.recorded() is not None
    for thread in threading.enumerate():
        if thread.name == "voices-lane-observer":
            thread.join(5)


def test_a_lane_thread_ending_after_a_stop_ends_nothing(rig: LaneRig) -> None:
    lane = rig.lane()
    lane.stop()
    time.sleep(0.2)
    assert rig.exits == [] and [t.name for t in threading.enumerate() if t.name.startswith("voices-lane-")] == []


def test_the_settle_note_uses_the_clock_custody_runs_on(rig: LaneRig) -> None:
    custody, keeper = custodian(rig)
    held = granted(rig, custody)
    rig.clock.skip(500.0)
    custody.latch(held.grant, Drain("release", "The queue is empty."))
    keeper.tend()
    note = last_settle(rig.state)
    assert isinstance(note, LastSettle) and note.at >= 1500.0 and note.since(note.boot_id, rig.clock()) is not None


def test_uncertain_custodian_release_reconciles_via_status_without_replaying_release(rig: LaneRig) -> None:
    from fakes.slot_host import hang

    custody, keeper = custodian(rig)
    held = granted(rig, custody)
    rig.host.inject("release", hang(after_effect=True))
    custody.latch(held.grant, Drain("release", "The queue is empty."))
    keeper.tend()
    assert custody.held is not None and rig.calls("release") == ["release"] and rig.host.slot is None
    rig.clock.skip(FAST.release_every)
    keeper.tend()
    assert custody.held is None and rig.recorded() is None
    assert rig.calls("release") == ["release"] and rig.calls("status") == ["status"]
