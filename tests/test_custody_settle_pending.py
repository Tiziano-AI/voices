"""Release-pending persistence and read-only reconciliation by grant ID (`voices.spark.custody.settle`)."""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from custody_tree import BOOT, Tree
from fakes.slot_host import FakeSlotHost, hang

from voices.spark.custody.grant_store import GrantStore, LastSettle, last_settle
from voices.spark.custody.settle import Kept, Settled, settle_after_stop, settle_by_operator, stopped
from voices.spark.custody.systemd import UnitFacts
from voices.spark.grant import GrantRecord, ServiceLock, SparkState, new_grant, peek

ME = os.getpid()
INVOCATION = "0123456789abcdef0123456789abcdef"
ENVIRON = {"SYSTEMD_EXEC_PID": str(ME), "INVOCATION_ID": INVOCATION}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def state(tmp_path: Path) -> SparkState:
    found = SparkState(tmp_path / "state")
    found.prepare()
    return found


def _record(state: SparkState) -> GrantRecord:
    lock = ServiceLock.try_take(state)
    assert lock is not None
    mine = GrantRecord(new_grant(), datetime(2026, 12, 10, 13, tzinfo=UTC), BOOT, 4000)
    try:
        GrantStore(state, lock).write(mine)
    finally:
        lock.close()
    return mine


def _control(tree: Tree) -> dict[str, object]:
    tree.cgroup("service")
    tree.cgroup(".control", ME)
    tree.process("self", ".control")
    return {"environ": ENVIRON, "facts": lambda: UnitFacts(None, ME, INVOCATION)}


def test_presend_pending_note_io_error_sends_zero_host_releases(
    tmp_path: Path, state: SparkState, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree, host = Tree(tmp_path), FakeSlotHost(tmp_path / "home")
    mine = _record(state)
    host.claim("voices", mine.grant)
    who = _control(tree)

    def fail_note(self: GrantStore, settle: LastSettle) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(GrantStore, "note", fail_note)
    clock = Clock()
    outcome = settle_after_stop(tree.kernel, state, host.cli(), within=5.0, clock=clock, sleep=clock.sleep, **who)
    assert isinstance(outcome, Kept) and outcome.grant == mine.grant
    assert [c["operation"] for c in host.calls()] == [] and peek(state) == mine


def test_post_ack_note_failure_reconciles_read_only_and_retains_when_host_unresolved(
    tmp_path: Path, state: SparkState, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree, host = Tree(tmp_path), FakeSlotHost(tmp_path / "home")
    mine = _record(state)
    host.claim("voices", mine.grant)
    who = _control(tree)
    real_note = GrantStore.note

    def fail_on_released(self: GrantStore, settle: LastSettle) -> None:
        if settle.released:
            raise OSError(5, "Input/output error")
        real_note(self, settle)

    monkeypatch.setattr(GrantStore, "note", fail_on_released)
    clock = Clock()
    first = settle_after_stop(tree.kernel, state, host.cli(), within=5.0, clock=clock, sleep=clock.sleep, **who)
    assert isinstance(first, Settled) and first.cleanup is not None and peek(state) == mine
    note = last_settle(state)
    assert note is not None and note.pending and not note.released and not stopped(mine, note).given_back
    assert [c["operation"] for c in host.calls()] == ["release"]

    monkeypatch.setattr(GrantStore, "note", real_note)
    host.change(unresolved=True)
    clock2 = Clock()
    unresolved = settle_by_operator(tree.kernel, state, host.cli(), within=5.0, clock=clock2, sleep=clock2.sleep)
    assert isinstance(unresolved, Kept) and unresolved.grant == mine.grant and peek(state) == mine
    assert [c["operation"] for c in host.calls() if c["operation"] == "release"] == ["release"]

    host.change(unresolved=False)
    clock3 = Clock()
    reconciled = settle_by_operator(tree.kernel, state, host.cli(), within=5.0, clock=clock3, sleep=clock3.sleep)
    assert reconciled == Settled(mine.grant) and peek(state) is None
    assert [c["operation"] for c in host.calls() if c["operation"] == "release"] == ["release"]


def test_pending_note_with_grant_still_held_on_host_finishes_release(tmp_path: Path, state: SparkState) -> None:
    tree, host = Tree(tmp_path), FakeSlotHost(tmp_path / "home")
    mine = _record(state)
    host.claim("voices", mine.grant)
    lock = ServiceLock.try_take(state)
    assert lock is not None
    try:
        GrantStore(state, lock).note(LastSettle(mine.grant, False, "interrupted before send", BOOT, 1.0, pending=True))
    finally:
        lock.close()
    tree.cgroup("service")
    clock = Clock()
    done = settle_by_operator(tree.kernel, state, host.cli(), within=5.0, clock=clock, sleep=clock.sleep)
    assert done == Settled(mine.grant) and peek(state) is None and host.slot is None
    assert [c["operation"] for c in host.calls()] == ["status", "release"]


def test_lost_release_reply_reconciles_via_status_in_same_settle(tmp_path: Path, state: SparkState) -> None:
    tree, host = Tree(tmp_path), FakeSlotHost(tmp_path / "home")
    mine = _record(state)
    host.claim("voices", mine.grant)
    host.inject("release", hang(after_effect=True))
    who = _control(tree)
    clock = Clock()
    done = settle_after_stop(
        tree.kernel, state, host.cli(timeout=1.0), within=5.0, clock=clock, sleep=clock.sleep, **who
    )
    assert done == Settled(mine.grant) and peek(state) is None
    assert [c["operation"] for c in host.calls()] == ["release", "status"]


def test_pending_note_dir_flush_failure_never_sends_release_on_retry(
    tmp_path: Path, state: SparkState, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voices.store import durable

    tree, host = Tree(tmp_path), FakeSlotHost(tmp_path / "home")
    mine = _record(state)
    host.claim("voices", mine.grant)
    who = _control(tree)
    real_sync = durable.sync_directory

    def fail_sync(_fd: int) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(durable, "sync_directory", fail_sync)
    first = settle_after_stop(tree.kernel, state, host.cli(), within=5.0, clock=Clock(), sleep=Clock().sleep, **who)
    assert isinstance(first, Kept) and first.grant == mine.grant
    note = last_settle(state)
    assert note is not None and note.pending and not note.released
    assert [c["operation"] for c in host.calls()] == []

    # Second settle with flush fault still active sees pending=True, checks status (held G), but sends zero release.
    tree.cgroup(".control")
    second = settle_by_operator(tree.kernel, state, host.cli(), within=5.0, clock=Clock(), sleep=Clock().sleep)
    assert isinstance(second, Kept) and second.grant == mine.grant
    assert [c["operation"] for c in host.calls()] == ["status"] and peek(state) == mine

    # Once directory flush succeeds, release goes through and settles cleanly.
    monkeypatch.setattr(durable, "sync_directory", real_sync)
    done = settle_by_operator(tree.kernel, state, host.cli(), within=5.0, clock=Clock(), sleep=Clock().sleep)
    assert done == Settled(mine.grant) and peek(state) is None
    assert [c["operation"] for c in host.calls()] == ["status", "status", "release"]


def test_stop_time_settle_bounds_manager_lookup_and_counts_it_against_budget(
    tmp_path: Path, state: SparkState, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voices.spark import systemctl
    from voices.spark.custody.systemd import unit_facts

    tree, host = Tree(tmp_path), FakeSlotHost(tmp_path / "home")
    mine = _record(state)
    host.claim("voices", mine.grant)
    tree.cgroup("service")
    tree.cgroup(".control", ME)
    tree.process("self", ".control")
    clock = Clock()

    def slow_facts() -> UnitFacts:
        clock.now += 31.0  # Exceeds the 25 s settlement budget during manager lookup.
        return UnitFacts(None, ME, INVOCATION)

    outcome = settle_after_stop(
        tree.kernel, state, host.cli(), within=25.0, environ=ENVIRON, facts=slow_facts, clock=clock, sleep=clock.sleep
    )
    assert isinstance(outcome, Kept) and outcome.grant == mine.grant
    assert host.calls() == [] and not any(event[0] == "kill" for event in tree.kernel.events)

    seen_timeouts: list[float] = []
    monkeypatch.setattr(
        systemctl,
        "run_within",
        lambda args, timeout: (seen_timeouts.append(timeout), systemctl.Ran(1, "", "timed out"))[1],
    )
    clock2 = Clock()
    clock2.now = 10.0
    expired = settle_after_stop(
        tree.kernel, state, host.cli(), within=25.0, environ=ENVIRON, clock=clock2, sleep=clock2.sleep
    )
    assert isinstance(expired, Kept) and seen_timeouts == [25.0]
    assert systemctl.run_systemctl(["show", "voices.service"], timeout=0.0).status is None
    assert unit_facts(timeout=0.0).reason.startswith("systemd cannot be asked")


def test_delayed_retry_wake_past_budget_sends_no_late_release(tmp_path: Path, state: SparkState) -> None:
    from fakes.slot_host import wait

    tree, host = Tree(tmp_path), FakeSlotHost(tmp_path / "home")
    mine = _record(state)
    host.claim("voices", mine.grant)
    host.inject("release", wait("host_changing", "restoring"))
    who = _control(tree)
    clock = Clock()

    def oversleep(_seconds: float) -> None:
        clock.now += 26.0  # Wake past the 25 s deadline after a host wait.

    outcome = settle_after_stop(
        tree.kernel, state, host.cli(timeout=1.0), within=25.0, clock=clock, sleep=oversleep, **who
    )
    assert isinstance(outcome, Kept) and outcome.grant == mine.grant
    assert [c["operation"] for c in host.calls()] == ["release"]  # Only the t=0 attempt; never a t=26 s release.
    note = last_settle(state)
    assert note is not None and note.pending and not note.released and peek(state) == mine
