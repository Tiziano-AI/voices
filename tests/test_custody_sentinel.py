"""What the living lane watches beside its job (`voices.spark.custody.sentinel`): the host's handover notice read as
the host reads it (lane-design §7.1), a notice for the held grant latching the handover whatever its age, admission
closed by a faulty read, memory pressure under an exchange, and the host's status: a studio waiting behind the held
grant latches stepping aside after the exchange under way."""

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from custody_lane_rig import FakeMemory, courtesy, hold
from custody_tree import Tree
from fakes.slot_host import NOTICE_REASON, FakeSlotHost, hang

from voices.domain.errors import MemoryReadingError
from voices.spark.custody.custody import Custody, Drain, Times
from voices.spark.custody.sentinel import Notice, NoticeFault, NoticeReader, Observer, Sentinel, valid_grant
from voices.spark.grant import new_grant
from voices.spark.lane_setup import handed_over, pressured, stepping_aside
from voices.spark.memory import MemoryReading

GRANT = new_grant()


@pytest.fixture
def host(tmp_path: Path) -> FakeSlotHost:
    return FakeSlotHost(tmp_path / "home")


@pytest.fixture
def reader(host: FakeSlotHost) -> NoticeReader:
    return NoticeReader(host.directory)


@pytest.fixture
def custody() -> Custody:
    return Custody(Times(look=0.005))


def notice_doc(**fields: object) -> bytes:
    doc = {"grant": GRANT, "requested_by": "pair-op-17", "requested_at": 1765368000.5, "reason": NOTICE_REASON}
    return json.dumps({**doc, **fields}).encode()


def test_no_folder_or_no_file_is_no_notice(tmp_path: Path, reader: NoticeReader) -> None:
    assert NoticeReader(tmp_path / "absent").read() is None
    assert reader.read() is None


def test_a_valid_notice_is_read_with_its_time_and_the_hosts_own_words(host: FakeSlotHost, reader: NoticeReader) -> None:
    host.publish_notice(GRANT, age=3600.0)
    assert reader.read() == Notice(GRANT, "pair-op-17", host.now - 3600.0, NOTICE_REASON)
    assert reader.path == host.notice


def test_a_folder_others_may_read_or_a_linked_folder_is_a_fault(
    tmp_path: Path, host: FakeSlotHost, reader: NoticeReader
) -> None:
    host.publish_notice(GRANT)
    host.directory.chmod(0o750)
    assert reader.read() == NoticeFault("is in a folder that is not this user's private folder (mode 0750)")
    host.directory.chmod(0o700)
    link = tmp_path / "linked-state"
    link.symlink_to(host.directory)
    fault = NoticeReader(link).read()
    assert isinstance(fault, NoticeFault) and fault.why.startswith("is in a folder that cannot be opened safely")


@pytest.mark.parametrize(
    ("make", "why"),
    [
        (lambda host: host.publish_notice(GRANT, symlink=True), "is a symbolic link"),
        (lambda host: host.publish_notice(GRANT, mode=0o640), "can be read or changed by other users"),
        (lambda host: host.publish_notice(GRANT, reason="x" * (64 * 1024)), "is larger than 64 KiB"),
        (lambda host: os.mkfifo(host.notice, 0o600), "is not a plain file"),
        (lambda host: (host.publish_notice(GRANT), os.link(host.notice, host.directory / "second")),
         "has a second name (a hard link)"),
    ],
    ids=["symlink", "group-readable", "too-large", "fifo", "hard-link"],
)  # fmt: skip
def test_a_notice_file_the_host_would_not_trust_is_a_fault(
    host: FakeSlotHost, reader: NoticeReader, make: Callable[[FakeSlotHost], object], why: str
) -> None:
    make(host)
    assert reader.read() == NoticeFault(why)


BAD_TIME = "holds a time no clock can reach"
REFUSED = "holds a grant, requester, time or reason the DGX host would refuse"


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        (notice_doc().replace(b"1765368000.5", b"1e999"), BAD_TIME),
        (notice_doc().replace(b"1765368000.5", b"1" + b"0" * 400), BAD_TIME),
        (notice_doc(grant="."), REFUSED),
        (notice_doc(grant=".."), REFUSED),
        (notice_doc(grant="voices-a/../b"), REFUSED),
        (notice_doc(grant="has space"), REFUSED),
        (notice_doc(requested_at=True), REFUSED),
        (notice_doc(requested_at="1765368000"), REFUSED),
        (notice_doc(reason="  "), REFUSED),
        (notice_doc(extra=1), "does not hold exactly a grant, a requester, a time and a reason"),
        (b'{"grant": "' + GRANT.encode() + b'"}', "does not hold exactly a grant, a requester, a time and a reason"),
        (notice_doc().replace(b"1765368000.5", b"NaN"), "is not one JSON object"),
        (notice_doc() + b"\n" + notice_doc(), "is not one JSON object"),
        (b"[]", "is not one JSON object"),
    ],
    ids=[
        "1e999", "huge-integer", "dot", "dot-dot", "path", "space", "bool-time", "text-time", "blank-reason",
        "extra-key", "missing-keys", "nan", "two-lines", "not-an-object",
    ],
)  # fmt: skip
def test_a_notice_the_host_would_refuse_is_a_fault(
    host: FakeSlotHost, reader: NoticeReader, raw: bytes, why: str
) -> None:
    host.publish_notice(GRANT, raw=raw)
    assert reader.read() == NoticeFault(why)


def test_grant_ids_follow_the_hosts_rule() -> None:
    assert valid_grant(GRANT) and valid_grant("local-image-1") and valid_grant("x" * 128)
    assert not any(valid_grant(bad) for bad in ("", ".", "..", "a..b", "x" * 129, "a\tb", "a\\b", "a\x7fb", 7))


@pytest.mark.parametrize("age", [0.0, 31.0, 86_400.0, -5.0])
def test_a_notice_for_the_held_grant_latches_the_handover_whatever_its_age(
    tmp_path: Path, host: FakeSlotHost, reader: NoticeReader, custody: Custody, age: float
) -> None:
    held = hold(custody, Tree(tmp_path).kernel, "open")
    sentinel = Sentinel(custody, reader, FakeMemory())
    host.publish_notice(new_grant())  # Another grant's notice changes nothing.
    sentinel.look()
    assert custody.held is not None and custody.held.drain is None and custody.closed() is None
    host.publish_notice(held.grant, age=age)
    sentinel.look()
    assert custody.held is not None and custody.held.drain == Drain("handover", handed_over(NOTICE_REASON))


def test_admission_closes_on_a_faulty_read_and_opens_on_the_next_clean_one(
    host: FakeSlotHost, reader: NoticeReader, custody: Custody
) -> None:
    sentinel = Sentinel(custody, reader, FakeMemory())
    assert custody.closed() == "has not been read yet"
    sentinel.look()
    assert custody.closed() is None
    host.publish_notice(GRANT, mode=0o644)
    sentinel.look()
    assert custody.closed() == "can be read or changed by other users"
    host.withdraw_notice()
    sentinel.look()
    assert custody.closed() is None


def test_memory_pressure_under_an_exchange_latches_a_now_drain_and_none_is_read_outside_one(
    tmp_path: Path, reader: NoticeReader, custody: Custody
) -> None:
    memory = FakeMemory()
    sentinel = Sentinel(custody, reader, memory)
    held = hold(custody, Tree(tmp_path).kernel, "open")
    memory.oom_kills = 3  # Before any exchange: only what changes under one counts.
    sentinel.look()
    ticket = custody.ticket()
    assert custody.enter(ticket, held.grant, "open")
    sentinel.look()  # The exchange's baseline.
    assert custody.held is not None and custody.held.drain is None
    memory.oom_kills = 4
    sentinel.look()
    current = custody.held
    assert current is not None and current.drain is not None and current.drain.kind == "memory"
    assert current.drain.urgency == "now" and current.drain.text.startswith(pressured("")[:30])


def test_memory_that_cannot_be_read_under_an_exchange_ends_the_worker(
    tmp_path: Path, reader: NoticeReader, custody: Custody
) -> None:
    class Unreadable(FakeMemory):
        def read(self) -> MemoryReading:
            raise MemoryReadingError("/proc/meminfo is unreadable")

    held = hold(custody, Tree(tmp_path).kernel, "open")
    custody.noticed(None)
    assert custody.enter(custody.ticket(), held.grant, "open")
    Sentinel(custody, reader, Unreadable()).look()
    expected = Drain("memory", pressured("Voices can no longer read this machine's memory figures"))
    assert custody.held is not None and custody.held.drain == expected


def test_a_studio_waiting_behind_the_held_grant_latches_stepping_aside_after_the_exchange(
    tmp_path: Path, host: FakeSlotHost, custody: Custody
) -> None:
    held = hold(custody, Tree(tmp_path).kernel, "open")
    observer = Observer(custody, host.cli(), courtesy(), lambda: None)
    host.claim("voices", held.grant)
    observer.look()
    assert custody.held is not None and custody.held.drain is None
    host.stamp_waiter("local-image")
    observer.look()
    step_aside = Drain("step_aside", stepping_aside("local-image"), "local-image")
    assert custody.held is not None and custody.held.drain == step_aside and step_aside.urgency == "after_exchange"


def test_the_holder_another_studio_is_and_an_unclear_status_latch_nothing(
    tmp_path: Path, host: FakeSlotHost, custody: Custody
) -> None:
    hold(custody, Tree(tmp_path).kernel, "asking")
    observer = Observer(custody, host.cli(), courtesy(), lambda: None)
    host.claim("local-image")
    host.stamp_waiter("voices")
    observer.look()
    assert custody.holder == "local-image" and custody.held is not None and custody.held.drain is None
    host.inject("status", hang())
    observer.look()
    assert custody.holder is None and custody.held is not None and custody.held.drain is None


def test_the_observer_reads_the_status_only_while_a_grant_is_held_or_a_hold_off_may_run(
    tmp_path: Path, host: FakeSlotHost, custody: Custody
) -> None:
    holding: list[float | None] = [None]
    observer = Observer(custody, host.cli(), courtesy(), lambda: holding[0])
    assert not observer.wanted()
    holding[0] = 1234.0
    assert observer.wanted()
    holding[0] = None
    hold(custody, Tree(tmp_path).kernel)
    assert observer.wanted()


def test_handover_after_notice_fault_never_reopens_admission_before_latching(
    tmp_path: Path, host: FakeSlotHost, reader: NoticeReader, custody: Custody
) -> None:
    held = hold(custody, Tree(tmp_path).kernel, "open")
    sentinel = Sentinel(custody, reader, FakeMemory())
    host.publish_notice(held.grant, mode=0o644)
    sentinel.look()
    assert custody.closed() == "can be read or changed by other users"

    admitted_on_wake: list[bool] = []
    real_notify = custody._notify

    def check_on_notify() -> None:
        # At the instant waiters wake, the handover drain must already be latched (never open without drain).
        admitted_on_wake.append(custody._may(held.grant, "open", None))
        real_notify()

    custody._notify = check_on_notify  # type: ignore[method-assign]
    host.publish_notice(held.grant)
    sentinel.look()
    assert custody.closed() is None and custody.held is not None and custody.held.drain is not None
    assert custody.held.drain.kind == "handover"
    assert admitted_on_wake and all(not ok for ok in admitted_on_wake)
    assert not custody.enter(custody.ticket(), held.grant, "open")
