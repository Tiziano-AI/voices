"""When the living lane may ask the host again (`voices.spark.custody.courtesy`): one draw of 10 to 20 seconds after
each wait, and a hold-off after a release of 35 s once a status since read ``vacant`` and none read otherwise, else
169 s, ended early by another studio seen holding the GPU. The release's time comes from the settle note beside the
grant record, so a restarted service holds off as the one before it would have."""

import random
from pathlib import Path

import pytest
from custody_tree import BOOT, EARLIER_BOOT

from voices.spark.custody.courtesy import ASK_AFTER, HOLD_LONG, HOLD_SHORT, Courtesy
from voices.spark.custody.grant_store import GrantStore, LastSettle, last_settle
from voices.spark.grant import ServiceLock, SparkState, new_grant
from voices.spark.slot_cli import SlotStatus, SlotUncertain

RELEASED = 1000.0
GRANT = new_grant()
SETTLED = LastSettle(GRANT, True, None, BOOT, RELEASED)


def status(state: str, owner: str | None = None, waiting: tuple[str, ...] = ()) -> SlotStatus:
    return SlotStatus(state, GRANT if state == "held" else None, owner, waiting, "")  # type: ignore[arg-type]


def test_the_next_ask_is_due_one_draw_of_10_to_20_seconds_after_the_wait_was_received() -> None:
    asked: list[tuple[float, float]] = []

    def draw(low: float, high: float) -> float:
        asked.append((low, high))
        return 13.5

    courtesy = Courtesy(draw=draw)
    assert courtesy.ask_due() == float("-inf")  # Nothing waited yet: the first ask may go at once.
    courtesy.waited(500.0)
    courtesy.waited(520.0)
    assert asked == [(10.0, 20.0), (10.0, 20.0)] == [ASK_AFTER] * 2
    assert courtesy.ask_due() == 533.5  # From the latest receipt, never growing.


def test_the_real_draw_stays_within_10_and_20_seconds() -> None:
    courtesy = Courtesy(draw=random.Random(7).uniform)
    gaps = []
    for at in range(200):
        courtesy.waited(float(at))
        gaps.append(courtesy.ask_due() - at)
    assert all(10.0 <= gap <= 20.0 for gap in gaps) and max(gaps) - min(gaps) > 5.0


def test_after_a_release_the_hold_off_is_169_s_until_a_status_since_reads_vacant_then_35_s() -> None:
    courtesy = Courtesy()
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED + 10) == RELEASED + HOLD_LONG == 1169.0
    courtesy.saw(status("vacant"), RELEASED + 5)
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED + 10) == RELEASED + HOLD_SHORT == 1035.0
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED + 35) is None


@pytest.mark.parametrize(
    "other",
    [
        status("held"),
        status("busy", None),
        status("unresolved"),
        SlotUncertain("status", None, "gave no answer within 5 s"),
    ],
    ids=["held", "busy-by-unknown", "unresolved", "unclear"],
)
def test_any_other_status_since_the_release_keeps_the_long_hold_off(other: SlotStatus | SlotUncertain) -> None:
    courtesy = Courtesy()
    courtesy.saw(status("vacant"), RELEASED + 2)
    courtesy.saw(other, RELEASED + 3)
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED + 10) == 1169.0


def test_statuses_read_before_the_release_count_for_nothing() -> None:
    courtesy = Courtesy()
    courtesy.saw(status("vacant"), RELEASED - 1)
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED + 1) == 1169.0
    courtesy.saw(status("busy", "local-image"), RELEASED - 1)
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED + 1) == 1169.0


def test_another_studio_seen_holding_the_gpu_ends_the_hold_off_early() -> None:
    courtesy = Courtesy()
    courtesy.saw(status("busy", "local-image"), RELEASED + 4)
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED + 5) is None
    courtesy.saw(status("vacant"), RELEASED + 6)  # It has had the GPU: nothing holds Voices off any more.
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED + 7) is None


def test_no_hold_off_runs_without_a_release_acknowledged_on_this_boot() -> None:
    courtesy = Courtesy()
    assert courtesy.holding_off(None, BOOT, RELEASED) is None
    assert courtesy.holding_off(LastSettle(GRANT, True, None, EARLIER_BOOT, RELEASED), BOOT, RELEASED + 1) is None
    kept = LastSettle(GRANT, False, "the worker could not be proved gone", BOOT, RELEASED)
    assert courtesy.holding_off(kept, BOOT, RELEASED + 1) is None


def test_a_restarted_service_holds_off_from_the_settle_note_the_one_before_it_wrote(tmp_path: Path) -> None:
    state = SparkState(tmp_path / "state")
    state.prepare()
    lock = ServiceLock.try_take(state)
    assert lock is not None
    try:
        GrantStore(state, lock).note(SETTLED)  # The service before this one released at 1000.0 and died.
    finally:
        lock.close()
    restarted = Courtesy()  # No status read yet: the long way.
    assert restarted.holding_off(last_settle(state), BOOT, RELEASED + 100) == 1169.0
    restarted.saw(status("vacant"), RELEASED + 101)
    assert restarted.holding_off(last_settle(state), BOOT, RELEASED + 101) is None  # 35 s were over long ago.


def test_the_hold_offs_can_be_set_for_a_test_lane() -> None:
    courtesy = Courtesy(holds=(0.5, 2.0))
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED) == RELEASED + 2.0
    courtesy.saw(status("vacant"), RELEASED)
    assert courtesy.holding_off(SETTLED, BOOT, RELEASED) == RELEASED + 0.5
