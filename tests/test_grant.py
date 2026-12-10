"""The grant record is durable before the first ask, never overwritten, private, outside ``compute/``, and removed
only when the host answers ``released`` for its grant; settling repeats release within its time and no longer.

The record's effects go through ``voices.store.durable``, so ``CrashingDisk`` stops the process at each of them.
"""

import fcntl
import json
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fakes import slot_host
from fakes.crashing_disk import Crash, CrashingDisk
from fakes.slot_host import FakeSlotHost

from voices.domain.errors import GrantRecordError, GrantUnsettledError, SparkStateError
from voices.spark.grant import RECORD, GrantRecord, Grants, ServiceLock, SparkState, new_grant
from voices.spark.slot_cli import GRANT, Released, SlotCli, SlotUncertain, Wait

BOOT = "6c1e0f3a-9b2d-4e5f-8a7b-0c1d2e3f4a5b"
RECORDED_AT = datetime(2026, 12, 10, 12, 0, 1, 250000, tzinfo=UTC)
OTHER = "voices-11111111-2222-4333-8444-555555555555"


class Clock:
    """Monotonic time that moves only when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home"


@pytest.fixture
def host(home: Path) -> FakeSlotHost:
    return FakeSlotHost(home)


@pytest.fixture
def state(home: Path) -> SparkState:
    state = SparkState(home / ".local/state/voices")
    state.prepare()
    return state


@pytest.fixture
def lock(state: SparkState):
    taken = ServiceLock.try_take(state)
    assert taken is not None
    yield taken
    taken.close()


def grants(state: SparkState, lock: ServiceLock, cli: SlotCli, clock: Clock | None = None) -> Grants:
    clock = clock or Clock()
    return Grants(state, lock, cli, now=lambda: RECORDED_AT, boot_id=lambda: BOOT, clock=clock, sleep=clock.sleep)


def test_state_folders_are_made_private_and_compute_is_never_touched(home, host):
    root = home / ".local/state/voices"
    (root / "compute").mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    (root / "compute" / "admission.lock").touch(mode=0o600)
    before = {path.name: path.lstat() for path in (root / "compute").iterdir()} | {"": (root / "compute").lstat()}
    state = SparkState(root)
    state.prepare()
    lock = ServiceLock.try_take(state)
    assert lock is not None
    book = grants(state, lock, host.cli())
    record = book.record()
    assert book.settle(record, 1.0) == Released(record.grant)
    assert sorted(path.name for path in root.iterdir()) == ["compute", "spark"]
    assert sorted(path.name for path in (root / "spark").iterdir()) == ["model.lock"]
    after = {path.name: path.lstat() for path in (root / "compute").iterdir()} | {"": (root / "compute").lstat()}
    assert {name: (info.st_mtime_ns, info.st_mode) for name, info in after.items()} == {
        name: (info.st_mtime_ns, info.st_mode) for name, info in before.items()
    }
    for folder in (root, root / "spark"):
        assert stat.S_IMODE(folder.lstat().st_mode) == 0o700
    lock.close()


def test_missing_state_folders_are_created_with_mode_exactly_0700_whatever_the_umask(home):
    (home / ".local/state").mkdir(parents=True)
    previous = os.umask(0o177)  # Would leave a new folder without its owner's execute bit.
    try:
        state = SparkState(home / ".local/state/voices")
        state.prepare()
    finally:
        os.umask(previous)
    for folder in (state.root, state.spark):
        assert stat.S_IMODE(folder.lstat().st_mode) == 0o700 and stat.S_ISDIR(folder.lstat().st_mode)
    assert not (state.root / "compute").exists()


@pytest.mark.parametrize("damage", ["root_mode", "spark_mode", "root_link", "spark_file", "spark_link"])
def test_state_folders_that_are_not_private_directories_are_refused_not_repaired(home, damage):
    root = home / ".local/state/voices"
    elsewhere = home / "elsewhere"
    elsewhere.mkdir(parents=True, mode=0o700)
    elsewhere.chmod(0o700)
    if damage == "root_link":
        root.parent.mkdir(parents=True)
        root.symlink_to(elsewhere)
    else:
        root.mkdir(parents=True, mode=0o700)
        root.chmod(0o755 if damage == "root_mode" else 0o700)
        if damage == "spark_mode":
            (root / "spark").mkdir(mode=0o750)
            (root / "spark").chmod(0o750)
        elif damage == "spark_file":
            (root / "spark").touch()
        elif damage == "spark_link":
            (root / "spark").symlink_to(elsewhere)
    with pytest.raises(SparkStateError):
        SparkState(root).prepare()
    assert list(elsewhere.iterdir()) == []
    if damage == "root_mode":
        assert stat.S_IMODE(root.lstat().st_mode) == 0o755
        assert not (root / "spark").exists()


def test_a_grant_is_recorded_whole_private_and_flushed_before_it_is_returned(state, lock, host):
    with pytest.MonkeyPatch.context() as patch:
        disk = CrashingDisk(patch)
        record = grants(state, lock, host.cli()).record()
    assert disk.trace == [
        ("write_file", "spark", ".grant.json.new"),
        ("sync_file", "spark", ".grant.json.new"),
        ("link", "spark", ".grant.json.new", "grant.json"),
        ("unlink", "spark", ".grant.json.new"),
        ("sync_directory", "spark"),
    ]
    path = state.spark / RECORD
    assert stat.S_IMODE(path.lstat().st_mode) & 0o077 == 0
    assert json.loads(path.read_text()) == {
        "schema": 1,
        "grant": record.grant,
        "recorded_at": "2026-12-10T12:00:01.250000+00:00",
        "boot_id": BOOT,
        "service_pid": os.getpid(),
    }
    assert record == GrantRecord(record.grant, RECORDED_AT, BOOT, os.getpid())
    assert GRANT.fullmatch(record.grant)
    assert grants(state, lock, host.cli()).recorded() == record
    assert host.calls() == []  # Recording asks nothing of the host.


@pytest.mark.parametrize("crash_at", range(1, 6))
def test_a_crash_at_any_step_of_recording_leaves_no_record_or_a_whole_one(state, lock, host, crash_at):
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Crash):
        disk = CrashingDisk(patch, crash_at)
        grants(state, lock, host.cli()).record()
    book = grants(state, lock, host.cli())
    found = book.recorded()
    if found is None:
        assert crash_at <= 3  # Not yet linked into place.
        found = book.record()  # Clears what the crash left and records afresh.
    assert sorted(path.name for path in state.spark.iterdir()) in (
        ["grant.json", "model.lock"],
        [".grant.json.new", "grant.json", "model.lock"],
    )
    assert book.settle(found, 1.0) == Released(found.grant)
    assert book.recorded() is None
    assert len(disk.trace) == crash_at


def test_a_recorded_grant_is_never_overwritten(state, lock, host):
    book = grants(state, lock, host.cli())
    first = book.record()
    data = (state.spark / RECORD).read_bytes()
    with pytest.raises(GrantUnsettledError):
        book.record()
    assert (state.spark / RECORD).read_bytes() == data
    assert book.recorded() == first


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json\n",
        b"[]\n",
        b'{"schema": 1}\n',
        b'{"schema": 2, "grant": "G", "recorded_at": "T", "boot_id": "B", "service_pid": 1}\n',
        b'{"schema": true, "grant": "G", "recorded_at": "T", "boot_id": "B", "service_pid": 1}\n',
        b'{"schema": 1, "grant": "local-image-1", "recorded_at": "T", "boot_id": "B", "service_pid": 1}\n',
        b'{"schema": 1, "grant": "G", "recorded_at": "2026-12-10T12:00:00", "boot_id": "B", "service_pid": 1}\n',
        b'{"schema": 1, "grant": "G", "recorded_at": "yesterday", "boot_id": "B", "service_pid": 1}\n',
        b'{"schema": 1, "grant": "G", "recorded_at": "T", "boot_id": "", "service_pid": 1}\n',
        b'{"schema": 1, "grant": "G", "recorded_at": "T", "boot_id": "B", "service_pid": 0}\n',
        b'{"schema": 1, "grant": "G", "recorded_at": "T", "boot_id": "B", "service_pid": "1"}\n',
        b'{"schema": 1, "grant": "G", "recorded_at": "T", "boot_id": "B", "service_pid": 1, "worker_pid": 2}\n',
        b'{"schema": 1, "grant": "G", "grant": "G", "recorded_at": "T", "boot_id": "B", "service_pid": 1}\n',
        b'{"schema": 1, "grant": "G", "recorded_at": "T", "boot_id": "B", "service_pid": 1}\n' + b" " * 5000,
    ],
)
def test_a_record_that_does_not_read_whole_is_refused_and_left_as_it_is(state, lock, host, content):
    good = {"G": OTHER, "T": "2026-12-10T12:00:00+00:00", "B": BOOT}
    for placeholder, value in good.items():
        content = content.replace(f'"{placeholder}"'.encode(), json.dumps(value).encode())
    (state.spark / RECORD).write_bytes(content)
    book = grants(state, lock, host.cli())
    with pytest.raises(GrantRecordError):
        book.recorded()
    with pytest.raises(GrantUnsettledError):
        book.record()
    assert (state.spark / RECORD).read_bytes() == content
    assert host.calls() == []


def test_a_record_that_is_a_link_a_folder_or_a_fifo_is_refused(state, lock, host, tmp_path):
    book = grants(state, lock, host.cli())
    path = state.spark / RECORD
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"schema": 1, "grant": OTHER}))
    for make in (lambda: path.symlink_to(target), lambda: path.mkdir(), lambda: os.mkfifo(path)):
        make()
        with pytest.raises(GrantRecordError):
            book.recorded()
        path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()


def test_settle_repeats_release_until_released_then_removes_the_record(state, lock, host):
    clock = Clock()
    book = grants(state, lock, host.cli(timeout=1.0), clock)
    record = book.record()
    assert host.cli().reserve(record.grant).__class__.__name__ == "Admit"
    host.inject(
        "release",
        slot_host.wait("host_changing", "DGX serving/product lane lease is busy"),
        slot_host.hang(),
        slot_host.output(b"garbage\n"),
        slot_host.error(1, "dgx_lane_error", "disk busy"),
    )
    assert book.settle(record, 10.0) == Released(record.grant)
    assert clock.sleeps == [0.25] * 4
    assert book.recorded() is None
    assert [call["operation"] for call in host.calls()] == ["reserve", *["release"] * 5]
    assert [entry["outcome"] for entry in host.released] == ["returned"]


def test_settle_stops_when_its_time_is_up_and_keeps_the_record(state, lock, host):
    clock = Clock()
    book = grants(state, lock, host.cli(timeout=1.0), clock)
    record = book.record()
    data = (state.spark / RECORD).read_bytes()
    host.inject("release", *[slot_host.wait("dgx_custody_unresolved", "Recorded worker 7 is still running")] * 5)
    answer = book.settle(record, 3.0, interval=0.5)
    assert answer == Wait(record.grant, "dgx_custody_unresolved", "Recorded worker 7 is still running")
    assert clock.sleeps == [0.5] * 4  # A fifth try at 2.0 s could end, at the 1 s timeout, by 3.0 s; a sixth not.
    assert clock.now - 100.0 + 1.0 <= 3.0
    assert (state.spark / RECORD).read_bytes() == data
    host.inject("release", slot_host.hang(after_effect=True))
    assert isinstance(book.settle(record, 0.0), SlotUncertain)  # One try, no time for another.
    assert book.recorded() == record


def test_a_lost_release_reply_keeps_the_record_until_a_repeat_confirms(state, lock, host):
    cli = host.cli(subprocess=True, timeout=1.0)
    book = grants(state, lock, cli)
    record = book.record()
    assert cli.reserve(record.grant).__class__.__name__ == "Admit"
    host.inject("release", slot_host.hang(after_effect=True))
    assert isinstance(book.settle(record, 0.0), SlotUncertain)
    assert host.slot is None and book.recorded() == record
    assert book.settle(record, 0.0) == Released(record.grant)
    assert book.recorded() is None
    assert [entry["outcome"] for entry in host.released] == ["returned", "acknowledged"]


def test_a_host_before_revision_3_never_settles_a_recorded_grant(state, lock, host):
    host.change(revision=2)
    book = grants(state, lock, host.cli())
    record = book.record()
    answer = book.settle(record, 1.0)
    assert isinstance(answer, SlotUncertain) and answer.exit_status == 2
    assert book.recorded() == record


def test_the_service_lock_is_exclusive_close_on_exec_and_free_once_given_up(state):
    first = ServiceLock.try_take(state)
    assert first is not None
    assert ServiceLock.try_take(state) is None
    assert fcntl.fcntl(first.fileno(), fcntl.F_GETFD) & fcntl.FD_CLOEXEC
    probe = (
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_RDWR)\n"
        "try:\n    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\nexcept BlockingIOError:\n    sys.exit(3)\n"
    )
    held = subprocess.run([sys.executable, "-c", probe, str(state.spark / "model.lock")], check=False)
    assert held.returncode == 3
    first.close()
    first.close()
    assert not first.held
    with pytest.raises(ValueError):
        first.fileno()
    second = ServiceLock.try_take(state)
    assert second is not None
    second.close()


def test_grants_are_used_only_while_the_lock_is_held(state, host):
    lock = ServiceLock.try_take(state)
    assert lock is not None
    book = grants(state, lock, host.cli())
    record = book.record()
    lock.close()
    for use in (book.recorded, book.record, lambda: book.settle(record, 0.0)):
        with pytest.raises(RuntimeError):
            use()
    assert host.calls() == []


def test_new_grants_are_fresh_voices_uuid4_ids():
    made = {new_grant() for _ in range(1000)}
    assert len(made) == 1000 and all(GRANT.fullmatch(grant) for grant in made)
