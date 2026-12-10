"""The DGX Spark service's state folders, its lock and its grant record as ``voices.spark.grant`` keeps them: private,
outside ``compute/``, the record durable before it is returned, whole or refused, and read without the lock.

The record's effects go through ``voices.store.durable``, so ``CrashingDisk`` stops the process at each of them.
Writing and removing it under the lock is the living lane's store (``test_custody_grant_store.py``); settling it,
custody's settle (``test_custody_settle.py``).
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
from fakes.crashing_disk import Crash, CrashingDisk

from voices.domain.errors import GrantRecordError, GrantUnsettledError, SparkStateError
from voices.spark.custody.grant_store import GrantStore
from voices.spark.grant import RECORD, GrantRecord, ServiceLock, SparkState, new_grant, peek
from voices.spark.slot_cli import GRANT

BOOT = "6c1e0f3a-9b2d-4e5f-8a7b-0c1d2e3f4a5b"
RECORDED_AT = datetime(2026, 12, 10, 12, 0, 1, 250000, tzinfo=UTC)
OTHER = "voices-11111111-2222-4333-8444-555555555555"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home"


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


def mine(grant: str | None = None) -> GrantRecord:
    return GrantRecord(grant or new_grant(), RECORDED_AT, BOOT, os.getpid())


def test_state_folders_are_made_private_and_compute_is_never_touched(home):
    root = home / ".local/state/voices"
    (root / "compute").mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    (root / "compute" / "admission.lock").touch(mode=0o600)
    before = {path.name: path.lstat() for path in (root / "compute").iterdir()} | {"": (root / "compute").lstat()}
    state = SparkState(root)
    state.prepare()
    lock = ServiceLock.try_take(state)
    assert lock is not None
    store, record = GrantStore(state, lock), mine()
    store.write(record)
    store.remove(record)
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


def test_a_grant_is_recorded_whole_private_and_flushed_before_it_is_returned(state, lock):
    record = mine()
    with pytest.MonkeyPatch.context() as patch:
        disk = CrashingDisk(patch)
        GrantStore(state, lock).write(record)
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
    assert peek(state) == record  # Read whole, without the lock.


@pytest.mark.parametrize("crash_at", range(1, 6))
def test_a_crash_at_any_step_of_recording_leaves_no_record_or_a_whole_one(state, lock, crash_at):
    record = mine()
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Crash):
        disk = CrashingDisk(patch, crash_at)
        GrantStore(state, lock).write(record)
    store = GrantStore(state, lock)
    found = peek(state)
    if found is None:
        assert crash_at <= 3  # Not yet linked into place.
        store.write(record)  # Clears what the crash left and records afresh.
        found = record
    assert found == record
    assert sorted(path.name for path in state.spark.iterdir()) in (
        ["grant.json", "model.lock"],
        [".grant.json.new", "grant.json", "model.lock"],
    )
    store.remove(found)
    assert peek(state) is None
    assert len(disk.trace) == crash_at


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
def test_a_record_that_does_not_read_whole_is_refused_and_left_as_it_is(state, lock, content):
    good = {"G": OTHER, "T": "2026-12-10T12:00:00+00:00", "B": BOOT}
    for placeholder, value in good.items():
        content = content.replace(f'"{placeholder}"'.encode(), json.dumps(value).encode())
    (state.spark / RECORD).write_bytes(content)
    with pytest.raises(GrantRecordError):
        peek(state)
    with pytest.raises(GrantUnsettledError):
        GrantStore(state, lock).write(mine())
    assert (state.spark / RECORD).read_bytes() == content


def test_a_record_that_is_a_link_a_folder_or_a_fifo_is_refused(state, tmp_path):
    path = state.spark / RECORD
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"schema": 1, "grant": OTHER}))
    for make in (lambda: path.symlink_to(target), lambda: path.mkdir(), lambda: os.mkfifo(path)):
        make()
        with pytest.raises(GrantRecordError):
            peek(state)
        path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()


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


def test_new_grants_are_fresh_voices_uuid4_ids():
    made = {new_grant() for _ in range(1000)}
    assert len(made) == 1000 and all(GRANT.fullmatch(grant) for grant in made)
