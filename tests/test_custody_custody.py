"""The living lane's custody facts (`voices.spark.custody.custody`): one grant at a time, the last look before each
slot command or exchange, the three drain urgencies and the handover over them, a cancel's halt for exactly its own
exchange, the quiet period, and admission closed until the notice is read cleanly and recently."""

import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from custody_lane_rig import hold as hold_on
from custody_tree import BOOT, Tree

from voices.spark.custody.custody import QUIET, RELEASED, UNREAD, Custody, Drain, DrainKind, Held, Phase, Times
from voices.spark.custody.launch import Launch
from voices.spark.grant import GrantRecord, new_grant
from voices.spark.lane_setup import CANCELLED_RUNNING

TIMES = Times(quiet=180.0, notice_stale=5.0, look=0.005)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def custody(clock: Clock) -> Custody:
    custody = Custody(TIMES, clock=clock)
    custody.noticed(None)  # The sentinel's first clean read.
    return custody


def hold(custody: Custody, tmp_path: Path, phase: Phase = "asking") -> Held:
    return hold_on(custody, Tree(tmp_path).kernel, phase)


def drain(kind: DrainKind) -> Drain:
    return Drain(kind, f"for {kind}")


@pytest.mark.parametrize(
    ("current", "latched", "stands"),
    [
        (None, "release", "release"),
        ("release", "step_aside", "step_aside"),
        ("step_aside", "memory", "memory"),
        ("release", "cancel", "cancel"),
        ("memory", "release", "memory"),
        ("step_aside", "release", "step_aside"),
        ("cancel", "failed", "cancel"),  # Equally urgent: what stands first keeps its reason.
        ("memory", "handover", "handover"),
        ("failed", "handover", "handover"),
        ("handover", "cancel", "handover"),
        ("handover", "release", "handover"),
    ],
)
def test_a_more_urgent_drain_replaces_a_less_urgent_one_and_a_handover_overrides_any(
    current: DrainKind | None, latched: DrainKind, stands: DrainKind
) -> None:
    assert drain(latched).over(None if current is None else drain(current)).kind == stands


def test_each_drain_kind_has_its_urgency_and_the_code_a_waiting_job_reads() -> None:
    urgencies = {kind: drain(kind).urgency for kind in ("release", "step_aside", "handover", "memory", "cancel")}
    assert urgencies == {
        "release": "when_idle",
        "step_aside": "after_exchange",
        "handover": "now",
        "memory": "now",
        "cancel": "now",
    }
    codes = [drain(kind).code for kind in ("step_aside", "handover", "memory", "release", "failed")]
    assert codes == ["stepping_aside", "dgx_handover", "memory_short", "grant_unsettled", "grant_unsettled"]


def test_one_grant_at_a_time_and_none_once_the_service_stops(custody: Custody, tmp_path: Path) -> None:
    held = hold(custody, tmp_path)
    other = GrantRecord(new_grant(), datetime(2026, 12, 10, tzinfo=UTC), BOOT, 4000)
    assert custody.begin(other, Launch(other.grant, Tree(tmp_path / "other").kernel)) is None
    custody.settled(held.grant)
    custody.stop()
    assert custody.begin(other, Launch(other.grant, Tree(tmp_path / "third").kernel)) is None


def test_latching_admits_nothing_new_for_the_grant_and_takes_its_launch_permission(
    custody: Custody, tmp_path: Path
) -> None:
    held = hold(custody, tmp_path, "admitted")
    assert custody.may(held.grant, "admitted")
    assert not custody.may(held.grant, "asking") and not custody.may(new_grant(), "admitted")
    assert custody.latch(held.grant, drain("release"))
    assert not custody.may(held.grant, "admitted")
    assert held.launch.drained and not held.launch.admit()
    assert not custody.latch(held.grant, drain("release"))  # Nothing changed what stands.
    assert not custody.enter(custody.ticket(), held.grant, "admitted")


def test_the_last_look_for_an_exchange_names_its_leader(custody: Custody, tmp_path: Path) -> None:
    held = hold(custody, tmp_path, "bound")
    assert not custody.may(held.grant, "bound", leader=4242)  # Nothing was launched for this grant.
    assert custody.may(held.grant, "bound")


def test_an_after_exchange_drain_ends_the_worker_only_once_the_exchange_under_way_is_over(
    custody: Custody, tmp_path: Path
) -> None:
    held = hold(custody, tmp_path, "open")
    ticket = custody.ticket()
    assert custody.enter(ticket, held.grant, "open")
    custody.latch(held.grant, Drain("step_aside", "local-image waits", "local-image"))
    assert custody.ending() is None and held.context.ended_for is None
    custody.leave(ticket)
    ending = custody.ending()
    assert ending is not None and held.context.ended_for == Drain("step_aside", "local-image waits", "local-image")


@pytest.mark.parametrize("kind", ["release", "handover", "memory", "cancel", "failed"])
def test_now_and_when_idle_drains_end_the_worker_at_once_even_under_an_exchange(
    custody: Custody, tmp_path: Path, kind: DrainKind
) -> None:
    held = hold(custody, tmp_path, "open")
    assert custody.enter(custody.ticket(), held.grant, "open")
    custody.latch(held.grant, drain(kind))
    assert custody.ending() is not None and held.context.ended_for == drain(kind)


def test_the_reason_a_worker_was_ended_for_is_fixed_when_decided_and_a_later_handover_still_stands(
    custody: Custody, tmp_path: Path
) -> None:
    held = hold(custody, tmp_path, "open")
    custody.latch(held.grant, drain("release"))
    custody.ending()
    custody.latch(held.grant, drain("handover"))
    current = custody.held
    assert current is not None and current.drain == drain("handover")  # The release goes soon, for the host.
    assert held.context.ended_for == drain("release")  # What the exchange under way reads stays what ended it.


def test_a_cancel_halt_latches_only_while_its_own_exchange_is_under_way(custody: Custody, tmp_path: Path) -> None:
    held = hold(custody, tmp_path, "open")
    first = custody.ticket()
    assert custody.enter(first, held.grant, "open")
    custody.leave(first)
    second = custody.ticket()
    assert custody.enter(second, held.grant, "open")
    custody.halt(first)  # A cancel's halt for an exchange that is over ends nothing.
    assert custody.held is not None and custody.held.drain is None
    custody.halt(second)
    assert custody.held is not None and custody.held.drain == Drain("cancel", CANCELLED_RUNNING)


def test_an_idle_queue_keeps_an_open_worker_for_its_quiet_period_then_latches_its_release(
    custody: Custody, clock: Clock, tmp_path: Path
) -> None:
    held = hold(custody, tmp_path, "open")
    ticket = custody.ticket()
    custody.enter(ticket, held.grant, "open")
    clock.now += 30
    custody.leave(ticket)  # The worker last answered at 1030.
    custody.idle()
    assert custody.quiet() == 1210.0
    clock.now = 1209.9
    assert custody.quiet() == 1210.0 and custody.held is not None and custody.held.drain is None
    clock.now = 1210.0
    assert custody.quiet() is None
    assert custody.held is not None and custody.held.drain == Drain("release", QUIET)


def test_a_busy_queue_runs_no_quiet_period(custody: Custody, clock: Clock, tmp_path: Path) -> None:
    hold(custody, tmp_path, "open")
    custody.busy()
    clock.now += 1000
    assert custody.quiet() is None and custody.held is not None and custody.held.drain is None


@pytest.mark.parametrize("phase", ["asking", "admitted", "bound"])
def test_an_idle_queue_gives_back_at_once_a_grant_with_no_open_worker(
    custody: Custody, tmp_path: Path, phase: Phase
) -> None:
    held = hold(custody, tmp_path, phase)
    custody.idle()
    current = custody.held
    assert current is not None and current.grant == held.grant and current.drain == Drain("release", RELEASED)


def test_release_now_while_a_job_runs_waits_for_the_idle_queue(custody: Custody, tmp_path: Path) -> None:
    hold(custody, tmp_path, "open")
    custody.busy()
    custody.release_now()
    assert custody.held is not None and custody.held.drain is None
    custody.idle()
    assert custody.held is not None and custody.held.drain == Drain("release", RELEASED)


def test_release_now_while_idle_latches_at_once(custody: Custody, tmp_path: Path) -> None:
    hold(custody, tmp_path, "open")
    custody.idle()
    custody.release_now()
    assert custody.held is not None and custody.held.drain == Drain("release", RELEASED)


def test_admission_is_closed_before_the_first_clean_read_after_a_faulty_one_and_when_reads_stop(
    clock: Clock, tmp_path: Path
) -> None:
    custody = Custody(TIMES, clock=clock)
    held = hold(custody, tmp_path)
    assert custody.closed() == UNREAD and not custody.may(held.grant, "asking") and not custody.notice_fresh()
    custody.noticed(None)
    assert custody.closed() is None and custody.may(held.grant, "asking") and custody.notice_fresh()
    custody.noticed("is a symbolic link")
    assert custody.closed() == "is a symbolic link" and not custody.may(held.grant, "asking")
    assert custody.notice_fresh()  # A faulty read is still a completed read.
    custody.noticed(None)
    clock.now += 5.0
    assert custody.closed() is None
    clock.now += 0.1
    assert custody.closed() == "has not been read for over 5 s" and not custody.may(held.grant, "asking")
    assert not custody.notice_fresh()


def test_a_wait_ends_on_any_change_on_a_cancel_on_a_stop_or_at_its_time(custody: Custody, clock: Clock) -> None:
    def waits_until(end: object, cancelled: threading.Event | None = None) -> None:
        ended = threading.Event()
        thread = threading.Thread(target=lambda: (custody.wait(clock.now + 60, cancelled), ended.set()))
        thread.start()
        assert not ended.wait(0.05)
        end()  # type: ignore[operator]
        assert ended.wait(5)
        thread.join()

    waits_until(lambda: custody.observed("local-image"))
    cancelled = threading.Event()
    waits_until(cancelled.set, cancelled)
    waits_until(custody.stop)
    clock.now += 1
    Custody(TIMES, clock=clock).wait(clock.now - 1)  # Its time is already over: it returns at once.
