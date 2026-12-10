"""Settling a dead instance's grant from each of the three callers, in each one's order, and the two stopped states
(`voices.spark.custody.settle`).

`C` is a made-up tree (`custody_tree.Tree`) whose kills empty the branches a test marks mortal; the host is the
stand-in DGX host (`fakes/slot_host.FakeSlotHost`). Every kill, read, lock attempt and host call lands in one log, so
each test can check what happened before what.
"""

import fcntl
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from custody_tree import BOOT, EARLIER_BOOT, Tree
from fakes.slot_host import FakeSlotHost, wait

from voices.spark.custody import settle as settle_module
from voices.spark.custody.grant_store import GrantStore, LastSettle, last_settle
from voices.spark.custody.settle import (
    Kept,
    Refused,
    Settled,
    Started,
    settle_after_stop,
    settle_at_start,
    settle_by_operator,
    stopped,
)
from voices.spark.custody.systemd import UnitFacts
from voices.spark.grant import LOCK, GrantRecord, ServiceLock, SparkState, new_grant, peek

ME = os.getpid()
INVOCATION = "0123456789abcdef0123456789abcdef"
ENVIRON = {"SYSTEMD_EXEC_PID": str(ME), "INVOCATION_ID": INVOCATION}
WORKER = "worker-voices-2b7e0c7a-1d2f-4b8e-9a51-6f0c3d4e5a6b"


class Clock:
    """Time that moves only when the settle sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path)


@pytest.fixture
def state(tmp_path: Path) -> SparkState:
    state = SparkState(tmp_path / "state")
    state.prepare()
    return state


@pytest.fixture
def host(tmp_path: Path, tree: Tree) -> FakeSlotHost:
    host = FakeSlotHost(tmp_path / "home")
    host.after_call = lambda entry: tree.kernel.events.append(("host", entry["operation"]))
    return host


@pytest.fixture(autouse=True)
def lock_log(tree: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    """Log every attempt at the service lock, and whether it was taken."""
    real = ServiceLock.try_take

    def try_take(cls: type[ServiceLock], state: SparkState) -> ServiceLock | None:
        lock = real(state)
        tree.kernel.events.append(("lock", "taken" if lock is not None else "held"))
        return lock

    monkeypatch.setattr(ServiceLock, "try_take", classmethod(try_take))


def record(state: SparkState, boot: str = BOOT) -> GrantRecord:
    """Record a grant as the dead instance did."""
    lock = ServiceLock.try_take(state)
    assert lock is not None
    mine = GrantRecord(new_grant(), datetime(2026, 12, 10, 13, tzinfo=UTC), boot, 4000)
    try:
        GrantStore(state, lock).write(mine)
    finally:
        lock.close()
    return mine


def held_lock(state: SparkState) -> Callable[[], None]:
    """Hold the service lock as a live worker of the dead instance does; return what lets it go."""
    fd = os.open(state.spark / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return lambda: os.close(fd)


def control(tree: Tree) -> dict[str, object]:
    """The stop-time command as systemd runs it: in `.control`, named by its environment and its manager."""
    tree.cgroup(".control", ME)
    tree.process("self", ".control")
    return {"environ": ENVIRON, "facts": lambda: UnitFacts(None, ME, INVOCATION)}


def after_stop(tree: Tree, state: SparkState, host: FakeSlotHost, clock: Clock | None = None, **who: object):
    clock = clock or Clock()
    tree.kernel.events.clear()  # Only what the settle itself does.
    return settle_after_stop(tree.kernel, state, host.cli(), within=5.0, clock=clock, sleep=clock.sleep, **who)


def kinds(tree: Tree, kind: str) -> list[int]:
    return [index for index, event in enumerate(tree.kernel.events) if event[0] == kind]


def test_the_stop_time_settle_kills_then_locks_then_proves_then_releases(
    tree: Tree, state: SparkState, host: FakeSlotHost
) -> None:
    mine = record(state)
    host.claim("voices", mine.grant)
    tree.cgroup("service", 4000)
    tree.cgroup(WORKER, 4200, 4201)
    tree.mortal |= {"service", WORKER}
    let_go = held_lock(state)
    tree.on_kill = lambda branch: let_go() if branch == WORKER else None
    who = control(tree)
    answer = after_stop(tree, state, host, **who)
    assert answer == Settled(mine.grant)
    events = tree.kernel.events
    assert events[0] == ("kill", "service")  # The old launcher first, then every other branch.
    assert ("kill", ".control") not in events
    first_lock = events.index(("lock", "taken"))
    assert all(index < first_lock for index in kinds(tree, "kill"))
    census_reads = [i for i, (kind, _) in enumerate(events) if kind in ("members", "populated") and i > first_lock]
    assert census_reads and max(census_reads) < events.index(("host", "release"))
    assert host.released[-1]["grant"] == mine.grant and host.slot is None
    assert peek(state) is None
    note = last_settle(state)
    assert note is not None and note.released and note.grant == mine.grant and note.boot_id == BOOT


def test_a_unit_systemd_already_emptied_settles_the_same_way(tree: Tree, state: SparkState, host: FakeSlotHost) -> None:
    mine = record(state)
    tree.cgroup("service")
    assert after_stop(tree, state, host, **control(tree)) == Settled(mine.grant)


@pytest.mark.parametrize(
    "case",
    ["terminal", "forged_environment", "other_control_process", "another_invocation", "flag_alone"],
)
def test_the_stop_time_settle_needs_all_three_witnesses_before_it_kills(
    tree: Tree, state: SparkState, host: FakeSlotHost, case: str
) -> None:
    mine = record(state)
    tree.cgroup("service", 4000)
    who = control(tree)
    if case == "terminal":
        tree.process("self", "/user.slice/user-1001.slice/session-3.scope")
    elif case == "forged_environment":
        who["environ"] = {"SYSTEMD_EXEC_PID": str(ME + 1), "INVOCATION_ID": INVOCATION}
    elif case == "other_control_process":
        who["facts"] = lambda: UnitFacts(None, ME + 1, INVOCATION)
    elif case == "another_invocation":
        who["facts"] = lambda: UnitFacts(None, ME, "f" * 32)
    else:
        who["environ"] = {}
    answer = after_stop(tree, state, host, **who)
    assert isinstance(answer, Refused)
    assert [event for event in tree.kernel.events if event[0] in ("kill", "lock", "host")] == []
    assert peek(state) == mine


def test_a_survivor_in_an_unexpected_branch_keeps_the_grant(tree: Tree, state: SparkState, host: FakeSlotHost) -> None:
    mine = record(state)
    tree.cgroup("service")
    tree.cgroup("strays", 4300)  # Killed every quarter second, and never gone.
    clock = Clock()
    answer = after_stop(tree, state, host, clock, **control(tree))
    assert isinstance(answer, Kept) and answer.grant == mine.grant and "C/strays" in answer.reason
    assert kinds(tree, "host") == [] and peek(state) == mine
    assert len([event for event in tree.kernel.events if event == ("kill", "strays")]) > 1
    assert clock.now <= 5.0
    note = last_settle(state)
    assert note is not None and not note.released and note.reason == answer.reason


def test_an_unreadable_branch_keeps_the_grant(tree: Tree, state: SparkState, host: FakeSlotHost) -> None:
    mine = record(state)
    tree.cgroup("service")
    tree.cgroup(WORKER)
    tree.write(WORKER, "cgroup.events", b"populated 0\nfro")
    answer = after_stop(tree, state, host, **control(tree))
    assert isinstance(answer, Kept) and answer.grant == mine.grant
    assert kinds(tree, "host") == [] and peek(state) == mine


def test_a_lock_that_outlives_every_kill_keeps_the_grant(tree: Tree, state: SparkState, host: FakeSlotHost) -> None:
    mine = record(state)
    tree.cgroup("service")
    let_go = held_lock(state)
    try:
        answer = after_stop(tree, state, host, **control(tree))
    finally:
        let_go()
    assert answer == Kept(mine.grant, answer.reason) and "still holds its lock" in answer.reason
    assert kinds(tree, "host") == [] and peek(state) == mine


def test_a_host_that_keeps_waiting_keeps_the_grant_and_says_why(
    tree: Tree, state: SparkState, host: FakeSlotHost
) -> None:
    mine = record(state)
    tree.cgroup("service")
    host.inject("release", *[wait("host_changing", "Spark B is restoring the shared LLM")] * 40)
    answer = after_stop(tree, state, host, **control(tree))
    assert isinstance(answer, Kept) and "host_changing" in answer.reason and "restoring" in answer.reason
    assert peek(state) == mine
    shown = stopped(peek(state), last_settle(state))
    assert shown.describe() == (
        f"stopped, grant kept: {mine.grant}, because {answer.reason}. "
        "Recover it with `voices service settle`, or a start of the service."
    )


def test_a_record_from_an_earlier_boot_skips_the_census(tree: Tree, state: SparkState, host: FakeSlotHost) -> None:
    mine = record(state, boot=EARLIER_BOOT)
    tree.cgroup("service")
    tree.cgroup("strays", 4300)  # Would keep a same-boot grant.
    assert after_stop(tree, state, host, **control(tree)) == Settled(mine.grant)
    assert peek(state) is None


def test_the_stop_time_settle_never_raises(tree: Tree, state: SparkState, host: FakeSlotHost) -> None:
    mine = record(state)
    who = control(tree)

    def broken() -> UnitFacts:
        raise RuntimeError("the manager's answer could not be parsed")

    answer = after_stop(tree, state, host, facts=broken, environ=who["environ"])
    assert answer == Kept(mine.grant, "the settle after the stop failed: the manager's answer could not be parsed")


@pytest.fixture
def started(tree: Tree) -> dict[str, object]:
    """The next start as systemd runs it: alone in `service`, its main process."""
    tree.cgroup("service", ME)
    tree.process("self", "service")
    return {"environ": ENVIRON, "facts": lambda: UnitFacts(ME, None, INVOCATION)}


def at_start(tree: Tree, state: SparkState, host: FakeSlotHost, who: dict[str, object]):
    clock = Clock()
    tree.kernel.events.clear()
    return settle_at_start(tree.kernel, state, host.cli(), within=5.0, clock=clock, sleep=clock.sleep, **who)


def test_the_next_start_settles_and_keeps_the_lock_to_serve(
    tree: Tree, state: SparkState, host: FakeSlotHost, started: dict[str, object]
) -> None:
    mine = record(state)
    tree.cgroup(WORKER)
    answer = at_start(tree, state, host, started)
    assert isinstance(answer, Started) and answer.settled == Settled(mine.grant)
    try:
        assert answer.lock.held and ServiceLock.try_take(state) is None
    finally:
        answer.lock.close()
    assert kinds(tree, "kill") == []


def test_the_next_start_refuses_to_serve_beside_a_survivor_and_never_kills(
    tree: Tree, state: SparkState, host: FakeSlotHost, started: dict[str, object]
) -> None:
    mine = record(state)
    tree.cgroup(WORKER, 4200)
    answer = at_start(tree, state, host, started)
    assert isinstance(answer, Kept) and answer.grant == mine.grant and WORKER in answer.reason
    assert kinds(tree, "kill") == [] and kinds(tree, "host") == []
    lock = ServiceLock.try_take(state)  # Given up again: the stop-time settle can take it.
    assert lock is not None
    lock.close()


def test_the_next_start_refuses_outside_its_place(
    tree: Tree, state: SparkState, host: FakeSlotHost, started: dict[str, object]
) -> None:
    record(state)
    tree.cgroup("service", ME, 4100)  # An old helper beside it.
    answer = at_start(tree, state, host, started)
    assert isinstance(answer, Refused) and "`voices service start`" in answer.reason
    assert kinds(tree, "lock") == []


def by_operator(tree: Tree, state: SparkState, host: FakeSlotHost) -> Settled | Kept | Refused:
    clock = Clock()
    tree.kernel.events.clear()
    return settle_by_operator(tree.kernel, state, host.cli(), within=5.0, clock=clock, sleep=clock.sleep)


def test_the_operators_settle_is_refused_while_the_service_holds_its_lock(
    tree: Tree, state: SparkState, host: FakeSlotHost
) -> None:
    mine = record(state)
    let_go = held_lock(state)
    try:
        answer = by_operator(tree, state, host)
    finally:
        let_go()
    assert isinstance(answer, Refused) and "`voices service stop`" in answer.reason
    assert peek(state) == mine and kinds(tree, "host") == []


def test_the_operators_settle_reads_c_from_outside_and_never_kills(
    tree: Tree, state: SparkState, host: FakeSlotHost
) -> None:
    mine = record(state)
    tree.cgroup(WORKER, 4200)
    kept = by_operator(tree, state, host)
    assert isinstance(kept, Kept) and WORKER in kept.reason
    tree.cgroup(WORKER)
    assert by_operator(tree, state, host) == Settled(mine.grant)
    assert kinds(tree, "kill") == []


def test_nothing_recorded_or_no_state_is_settled_without_asking_the_host(
    tmp_path: Path, tree: Tree, state: SparkState, host: FakeSlotHost
) -> None:
    assert by_operator(tree, state, host) == Settled(None)
    assert by_operator(tree, SparkState(tmp_path / "never"), host) == Settled(None)
    assert kinds(tree, "host") == []


def test_a_stopped_service_is_in_one_of_two_states() -> None:
    grant = new_grant()
    mine = GrantRecord(grant, datetime(2026, 12, 10, 13, tzinfo=UTC), BOOT, 4000)
    assert stopped(None, None).describe() == "stopped, GPU given back"
    assert stopped(mine, None).describe() == (
        f"stopped, grant kept: {grant}, because no settle has said why yet. "
        "Recover it with `voices service settle`, or a start of the service."
    )
    released = LastSettle(grant, True, None, BOOT, 10.0)
    assert stopped(mine, released).given_back
    assert "removes it" in stopped(mine, released).describe()
    other = LastSettle(new_grant(), False, "an older grant's reason", BOOT, 10.0)
    assert stopped(mine, other).reason is None


def test_the_host_is_asked_only_while_its_answer_can_arrive_within_the_budget(
    tree: Tree, state: SparkState, host: FakeSlotHost
) -> None:
    mine = record(state)
    tree.cgroup("service")
    host.inject("release", *[wait("gpu_in_use", "Recorded worker PID 4200 is still running")] * 40)
    clock = Clock()
    asked: list[float] = []
    host.after_call = lambda entry: asked.append(clock.now)
    who = control(tree)
    answer = settle_after_stop(
        tree.kernel, state, host.cli(timeout=1.0), within=5.0, clock=clock, sleep=clock.sleep, **who
    )
    assert isinstance(answer, Kept) and "gpu_in_use" in answer.reason
    assert asked == [index * settle_module.SETTLE_EVERY for index in range(17)]  # The last can answer by 5 s.
    assert clock.now == 4.0
    asked.clear()
    answer = settle_after_stop(
        tree.kernel, state, host.cli(timeout=1.0), within=0.5, clock=Clock(), sleep=clock.sleep, **who
    )
    assert answer == Kept(mine.grant, "too little of the settle's time was left to ask the DGX host")
    assert asked == [] and peek(state) == mine


def test_the_next_start_runs_census_even_without_a_grant_record(
    tree: Tree, state: SparkState, host: FakeSlotHost, started: dict[str, object]
) -> None:
    tree.cgroup(WORKER, 4200)
    answer = at_start(tree, state, host, started)
    assert isinstance(answer, Kept) and answer.grant is None and WORKER in answer.reason and kinds(tree, "host") == []


def test_release_note_persists_before_removal_and_retry_skips_second_host_release(
    tree: Tree, state: SparkState, host: FakeSlotHost, started: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = record(state)
    host.claim("voices", mine.grant)
    tree.cgroup("service")
    tree.cgroup(WORKER)
    who = control(tree)
    eio = lambda *_a, **_k: (_ for _ in ()).throw(OSError(5, "Input/output error"))  # noqa: E731

    real_note, real_remove = GrantStore.note, GrantStore.remove

    def fail_released(self: GrantStore, settle: LastSettle) -> None:
        if settle.released:
            raise OSError(5, "Input/output error")
        real_note(self, settle)

    monkeypatch.setattr(GrantStore, "note", fail_released)
    first = after_stop(tree, state, host, **who)
    assert isinstance(first, Settled) and first.cleanup is not None and peek(state) == mine and len(host.released) == 1

    monkeypatch.setattr(GrantStore, "note", real_note)
    monkeypatch.setattr(GrantStore, "remove", eio)
    second = after_stop(tree, state, host, **who)
    assert isinstance(second, Settled) and second.cleanup is not None and peek(state) == mine
    note = last_settle(state)
    assert note is not None and note.released and not note.pending and note.grant == mine.grant
    assert len(host.released) == 1

    tree.cgroup(".control")
    tree.cgroup("service", ME)
    tree.process("self", "service")
    assert isinstance(at_start(tree, state, host, started), Kept) and len(host.released) == 1

    monkeypatch.setattr(GrantStore, "remove", real_remove)
    done = at_start(tree, state, host, started)
    assert isinstance(done, Started) and done.settled == Settled(mine.grant)
    done.lock.close()
    assert len(host.released) == 1 and peek(state) is None


def test_unreadable_settle_note_does_not_replay_host_release(
    tree: Tree, state: SparkState, host: FakeSlotHost, started: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = record(state)
    host.claim("voices", mine.grant)
    tree.cgroup("service")
    tree.cgroup(WORKER)
    eio = lambda *_a, **_k: (_ for _ in ()).throw(OSError(5, "Input/output error"))  # noqa: E731

    monkeypatch.setattr(GrantStore, "remove", eio)
    assert isinstance(after_stop(tree, state, host, **control(tree)), Settled)
    releases = len(host.released)

    tree.cgroup(".control")
    tree.cgroup("service", ME)
    tree.process("self", "service")
    monkeypatch.setattr(settle_module, "last_settle", eio)
    retry = at_start(tree, state, host, started)
    assert isinstance(retry, Kept) and retry.grant == mine.grant and len(host.released) == releases


def test_operator_settle_refuses_dangling_state_root_symlink(tree: Tree, tmp_path: Path, host: FakeSlotHost) -> None:
    dangling = tmp_path / "dangling-state"
    dangling.symlink_to(tmp_path / "missing-target")
    answer = by_operator(tree, SparkState(dangling), host)
    assert isinstance(answer, Kept) and answer.grant is None and "Cannot inspect" in answer.reason
