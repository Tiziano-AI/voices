"""The DGX host's handover notice read as the host reads it, a studio waiting behind Voices read from its status, and
the gate that orders dispatch with draining: what each says for every variant the host and the lane tell apart."""

import json
import os
from pathlib import Path

import pytest
from fakes.slot_host import FakeSlotHost

from voices.spark.handover import (
    DispatchClosed,
    DispatchGate,
    Drain,
    DrainCode,
    Notice,
    NoticeFault,
    NoticeFile,
    holds,
    notice_left,
    waiting_studio,
)
from voices.spark.slot_cli import Owner, SlotState, SlotStatus, SlotUncertain

GRANT = "voices-0b6f8c2e-3d4a-4b5c-9d6e-7f8091a2b3c4"
OTHER = "voices-11111111-2222-4333-8444-555555555555"


@pytest.fixture
def host(tmp_path: Path) -> FakeSlotHost:
    return FakeSlotHost(tmp_path / "home")


def read(host: FakeSlotHost) -> Notice | NoticeFault | None:
    return NoticeFile(host.notice, wall=lambda: host.now).read()


def test_no_notice_is_none_and_a_valid_one_reads_as_the_host_wrote_it(host: FakeSlotHost):
    assert read(host) is None
    host.publish_notice(GRANT, age=4.5)
    assert read(host) == Notice(
        GRANT, "pair-op-17", host.now - 4.5, "Release the GPU after this job for flash-next-tp2."
    )


def test_the_default_path_is_the_hosts_under_this_users_home():
    assert NoticeFile().path == Path.home() / ".local/state/dgx/gpu-slot-handover.json"


def doc(**changes: object) -> bytes:
    notice = {"grant": GRANT, "requested_by": "pair-op-17", "requested_at": 1_765_368_000.0, "reason": "Needed."}
    return json.dumps({**notice, **changes}).encode()


SHAPES = {
    "not_json": (b"{grant", "is not one JSON object"),
    "a_list": (b"[1]", "is not one JSON object"),
    "two_lines": (doc() + b"\n" + doc(), "is not one JSON object"),
    "repeated_key": (b'{"grant":"a","grant":"b"}', "is not one JSON object"),
    "missing_key": (json.dumps({"grant": GRANT}).encode(), "does not hold exactly"),
    "extra_key": (doc(extra=1), "does not hold exactly"),
    "time_as_text": (doc(requested_at="now"), "would refuse"),
    "time_as_bool": (doc(requested_at=True), "would refuse"),
    "grant_with_a_path": (doc(grant="voices/../x"), "would refuse"),
    "grant_with_a_space": (doc(grant="voices x"), "would refuse"),
    "empty_reason": (doc(reason=" "), "would refuse"),
    "empty_requester": (doc(requested_by=""), "would refuse"),
    "time_past_any_clock": (doc(requested_at=10**400), "no clock can reach"),
}


@pytest.mark.parametrize("raw, why", SHAPES.values(), ids=SHAPES.keys())
def test_a_notice_of_the_wrong_shape_is_a_fault(host: FakeSlotHost, raw: bytes, why: str):
    host.publish_notice(GRANT, raw=raw)
    fault = read(host)
    assert isinstance(fault, NoticeFault) and why in fault.why


def test_an_integer_time_is_a_time(host: FakeSlotHost):
    host.publish_notice(GRANT, raw=doc(requested_at=1_765_368_000))
    notice = read(host)
    assert isinstance(notice, Notice) and notice.requested_at == 1_765_368_000.0


def test_a_notice_the_host_would_not_trust_as_a_file_is_a_fault(host: FakeSlotHost, tmp_path: Path):
    host.publish_notice(GRANT, symlink=True)
    assert read(host) == NoticeFault("is a symbolic link")
    host.withdraw_notice()
    host.publish_notice(GRANT, mode=0o640)
    assert read(host) == NoticeFault("can be read or changed by other users")
    host.withdraw_notice()
    host.publish_notice(GRANT)
    os.link(host.notice, tmp_path / "second-name.json")
    assert read(host) == NoticeFault("has a second name (a hard link)")
    host.withdraw_notice()
    host.publish_notice(GRANT, reason="x" * (64 * 1024))
    assert read(host) == NoticeFault("is larger than 64 KiB")
    host.withdraw_notice()
    host.notice.mkdir()
    assert read(host) == NoticeFault("is not a plain file")


def test_a_notice_reclaims_its_grant_for_30_seconds_counted_as_the_host_counts_them():
    notice = Notice(GRANT, "pair-op-17", 1000.0, "Needed.")
    assert notice_left(notice, GRANT, 1000.0) == 30.0
    assert notice_left(notice, GRANT, 1026.0) == 4.0
    assert notice_left(notice, GRANT, 1030.0) == 0.0  # The host's own rule: at most 30 s old is live.
    assert notice_left(notice, GRANT, 1030.001) is None
    assert notice_left(notice, GRANT, 990.0) == 30.0  # Dated ahead: the host sets no lower bound.
    assert notice_left(notice, OTHER, 1000.0) is None


def status(state: SlotState, grant: str | None, owner: Owner | None, *waiting: Owner) -> SlotStatus:
    return SlotStatus(state, grant, owner, waiting, "Says.")


def test_only_a_status_showing_voices_holding_its_grant_names_a_studio_waiting_behind_it():
    assert waiting_studio(status("held", GRANT, "voices", "local-image"), GRANT) == "local-image"
    assert waiting_studio(status("held", GRANT, "voices", "voices"), GRANT) is None
    assert waiting_studio(status("held", GRANT, "voices"), GRANT) is None
    assert waiting_studio(status("held", OTHER, "voices", "local-image"), GRANT) is None
    assert waiting_studio(status("busy", None, "local-image", "voices"), GRANT) is None
    assert waiting_studio(status("unresolved", None, None, "local-image"), GRANT) is None
    assert waiting_studio(SlotUncertain("status", None, "four keys"), GRANT) is None


def test_the_hold_off_ends_only_on_a_status_showing_that_studio_holding_the_slot():
    assert holds(status("busy", None, "local-image"), "local-image")
    assert not holds(status("busy", None, None), "local-image")  # Released, restoring: nobody claimed it yet.
    assert not holds(status("vacant", None, None), "local-image")
    assert not holds(SlotUncertain("status", None, "lost"), "local-image")


class Halt:
    def __init__(self) -> None:
        self.halted: list[tuple[str, str, float | None]] = []

    def halt(self, kind: str, text: str, deadline: float | None = None) -> None:
        self.halted.append((kind, text, deadline))


def drain(code: DrainCode = "dgx_handover", grant: str = GRANT) -> Drain:
    holder: Owner | None = "local-image" if code == "stepping_aside" else None
    return Drain(grant, code, code, holder, 5.0 if holder is None else None, 9.0)


def test_a_drain_begun_during_a_dispatch_reaches_that_exchange_and_closes_the_next():
    gate, watch = DispatchGate(), Halt()
    gate.hold(GRANT)
    with gate.dispatch(watch):
        begun = gate.begin(drain())
    assert begun == (watch, None)
    with pytest.raises(DispatchClosed) as closed, gate.dispatch(Halt()):
        pass
    assert closed.value.why == drain()
    assert gate.begin(drain()) is None  # Begun once.
    assert gate.settled() == drain() and gate.grant is None and gate.closed() is None


def test_a_handover_overrides_stepping_aside_and_never_the_reverse():
    gate = DispatchGate()
    gate.hold(GRANT)
    assert gate.begin(drain("stepping_aside")) == (None, None)
    assert gate.begin(drain()) == (None, None)
    assert gate.begin(drain("stepping_aside")) is None
    assert gate.drain == drain()


def test_a_drain_for_another_grant_or_none_held_begins_nothing():
    gate = DispatchGate()
    assert gate.begin(drain()) is None
    gate.hold(GRANT)
    assert gate.begin(drain(grant=OTHER)) is None
    assert gate.closed() is None


def test_a_fault_closes_dispatch_until_a_read_that_is_not_one():
    gate = DispatchGate()
    gate.saw(NoticeFault("is a symbolic link"))
    with pytest.raises(DispatchClosed), gate.dispatch(Halt()):
        pass
    gate.saw(None)
    with gate.dispatch(Halt()):
        pass
