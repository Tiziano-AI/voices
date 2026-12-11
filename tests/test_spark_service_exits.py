"""Each row of `docs/spark-service.md#exit-statuses`: a start that cannot go on exits by its cause.

A cause no restart can cure (state or lock that is a link, not a directory or regular file, or not this user's; no
permission; a grant record that does not read whole; the wrong machine; a refused public origin; a missing
prerequisite) is refused with 78, which systemd does not retry. A cause a later start may not meet (an I/O error, a
full disk, a lock the kernel cannot give) exits 75 and systemd starts the service again. Faults are injected only
into the module that meets them; every other part is the real service on the lane rig.
"""

import errno
import fcntl as real_fcntl
import os
import stat
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from custody_lane_rig import LaneRig
from spark_cli_rig import said
from spark_service_rig import Service, places, record_grant, service_rig, studio

from voices import cli_service
from voices.domain.errors import EXIT_REFUSED, EXIT_RETRY, ServiceRefusedError, SparkStateUnavailableError
from voices.spark import grant
from voices.store import durable


class FaultyOs:
    """``os`` as ``voices.spark.grant`` alone sees it: ``open`` failing for one name, another user's id, or every
    regular file another user's."""

    def __init__(self, fail: dict[str, int] | None = None, uid: int | None = None, owner_of_files: int | None = None):
        self._fail, self._uid, self._owner = fail or {}, uid, owner_of_files

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def getuid(self) -> int:
        return os.getuid() if self._uid is None else self._uid

    def open(self, path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if str(path) in self._fail:
            raise OSError(self._fail[str(path)], os.strerror(self._fail[str(path)]))
        return os.open(path, flags, mode, dir_fd=dir_fd)

    def fstat(self, fd: int) -> os.stat_result:
        found = os.fstat(fd)
        if self._owner is None or not stat.S_ISREG(found.st_mode):
            return found
        return os.stat_result((found.st_mode, found.st_ino, found.st_dev, found.st_nlink, self._owner,
                               found.st_gid, found.st_size, 0, 0, 0))  # fmt: skip


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[LaneRig]:
    built = service_rig(tmp_path)
    yield built
    built.close()


def refused(service: Service, **changes: Any) -> str:
    with pytest.raises(ServiceRefusedError) as raised:
        service.run(**changes)
    assert raised.value.exit_code == EXIT_REFUSED == 78
    assert service.stages[-1] == "refused"
    return str(raised.value)


def again(service: Service, **changes: Any) -> str:
    with pytest.raises(SparkStateUnavailableError) as raised:
        service.run(**changes)
    assert raised.value.exit_code == EXIT_RETRY == 75
    assert service.said[-1][0] == "stopping" and "systemd starts it again" in service.said[-1][1]
    return str(raised.value)


def test_a_state_root_the_service_has_no_permission_to_make_is_refused(rig: LaneRig):
    parent = rig.plan_path.parent / "locked"
    parent.mkdir(mode=0o500)
    try:
        words = refused(Service(rig, studio(lambda _client: None)), where=replace(places(rig), state=parent / "s"))
    finally:
        parent.chmod(0o700)
    assert "Permission denied" in words and not (parent / "s").exists()


def test_a_state_folder_of_another_user_is_refused(rig: LaneRig, monkeypatch):
    monkeypatch.setattr(grant, "os", FaultyOs(uid=os.getuid() + 1))  # Every folder is now someone else's.
    assert "must be this user's private directory" in refused(Service(rig, studio(lambda _client: None)))


@pytest.mark.parametrize("planted", ["link", "directory", "fifo", "another user's"])
def test_a_service_lock_that_is_not_this_users_regular_file_is_refused_and_left(rig: LaneRig, monkeypatch, planted):
    lock = rig.state.spark / grant.LOCK
    lock.unlink()  # The rig's, made before the test planted its own.
    if planted == "link":
        lock.symlink_to(rig.plan_path.parent / "elsewhere.lock")
    elif planted == "directory":
        lock.mkdir()
    elif planted == "fifo":
        os.mkfifo(lock)
    else:
        lock.touch()
        monkeypatch.setattr(grant, "os", FaultyOs(owner_of_files=os.getuid() + 1))
    words = refused(Service(rig, studio(lambda _client: None)))
    assert str(lock) in words and rig.calls() == []
    if planted == "link":
        assert lock.is_symlink() and not (rig.plan_path.parent / "elsewhere.lock").exists()


def test_a_full_disk_while_the_state_folder_is_made_exits_75(rig: LaneRig, monkeypatch):
    def full(_dir_fd: int, _name: str, _mode: int) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    where = replace(places(rig), state=rig.plan_path.parent / "new-state")
    monkeypatch.setattr(durable, "make_directory", full)
    words = again(Service(rig, studio(lambda _client: None)), where=where)
    assert "No space left on device" in words and rig.calls() == []


def test_an_io_error_opening_the_state_folder_exits_75(rig: LaneRig, monkeypatch):
    real = durable.open_directory

    def open_directory(name: Any, *, dir_fd: int | None = None) -> int:
        if name == grant.SPARK:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real(name, dir_fd=dir_fd)

    monkeypatch.setattr(durable, "open_directory", open_directory)
    assert "Input/output error" in again(Service(rig, studio(lambda _client: None)))


@pytest.mark.parametrize(("where", "code"), [("open", errno.EIO), ("flock", errno.ENOLCK)])
def test_a_lock_the_kernel_cannot_give_for_now_exits_75(rig: LaneRig, monkeypatch, where, code):
    if where == "open":

        def open_lock(_dir_fd: int, _name: str) -> int:
            raise OSError(code, os.strerror(code))

        monkeypatch.setattr(durable, "open_lock", open_lock)
    else:

        def flock(_fd: int, _operation: int) -> None:
            raise OSError(code, os.strerror(code))

        monkeypatch.setattr(grant, "fcntl", SimpleNamespace(flock=flock, LOCK_EX=real_fcntl.LOCK_EX,
                                                            LOCK_NB=real_fcntl.LOCK_NB))  # fmt: skip
    assert os.strerror(code) in again(Service(rig, studio(lambda _client: None)))


def test_a_grant_record_an_io_error_keeps_from_being_read_exits_75_and_is_kept(rig: LaneRig, monkeypatch):
    old = record_grant(rig)
    monkeypatch.setattr(grant, "os", FaultyOs(fail={grant.RECORD: errno.EIO}))
    assert "cannot be opened: Input/output error" in again(Service(rig, studio(lambda _client: None)))
    monkeypatch.undo()
    assert old in (rig.state.spark / grant.RECORD).read_text() and rig.calls() == ["reserve"]


@pytest.mark.parametrize("record", ["link", "no permission"])
def test_a_grant_record_that_is_a_link_or_unreadable_is_refused(rig: LaneRig, record):
    path = rig.state.spark / grant.RECORD
    if record == "link":
        path.symlink_to(rig.plan_path.parent / "elsewhere.json")
    else:
        record_grant(rig)
        path.chmod(0o000)
    try:
        assert "cannot be opened" in refused(Service(rig, studio(lambda _client: None)))
    finally:
        if record != "link":
            path.chmod(0o600)


@pytest.mark.parametrize("home", ["mac", "unsupported"])
def test_serve_on_a_machine_that_is_no_spark_is_refused_with_78(monkeypatch, home):
    def unsupported() -> str:
        raise cli_service.UnsupportedHomeError("Voices runs on an Apple Silicon Mac or a DGX Spark, not here.")

    monkeypatch.setattr(cli_service, "current_home", (lambda: "mac") if home == "mac" else unsupported)
    status, lines = said("serve")
    assert status == EXIT_REFUSED, lines


def test_unix_socket_at_service_lock_is_refused_with_78(rig: LaneRig, monkeypatch):
    import socket

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        (rig.state.spark / grant.LOCK).unlink()
        with monkeypatch.context() as mp:
            mp.chdir(rig.state.spark)
            sock.bind(grant.LOCK)
        assert "regular file" in refused(Service(rig, studio(lambda _client: None)))
    finally:
        sock.close()


def test_grant_record_read_io_error_exits_75(rig: LaneRig, monkeypatch):
    record_grant(rig)
    record_ino = (rig.state.spark / grant.RECORD).stat().st_ino
    real_read = os.read

    def failing_read(fd: int, n: int) -> bytes:
        if os.fstat(fd).st_ino == record_ino:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_read(fd, n)

    monkeypatch.setattr(grant.os, "read", failing_read)
    assert "cannot be read: Input/output error" in again(Service(rig, studio(lambda _client: None)))


def test_checkpoint_stat_io_error_exits_75(rig: LaneRig, monkeypatch):
    from voices import checkpoints

    real_stat = os.stat

    def failing_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if str(path).endswith("config.json"):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(checkpoints.os, "stat", failing_stat)
    assert "Input/output error" in again(Service(rig, studio(lambda _client: None)))


def test_tree_cache_read_io_error_exits_75(rig: LaneRig, monkeypatch):
    real_read_bytes = Path.read_bytes

    def failing_read_bytes(self: Path) -> bytes:
        if self.parent.name == "trees" and self.suffix == ".json":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", failing_read_bytes)
    assert "Input/output error" in again(Service(rig, studio(lambda _client: None)))


def test_lock_entry_inspection_io_error_exits_75(rig: LaneRig, monkeypatch):
    real_entry = grant.durable.entry

    def failing_entry(folder: int, name: str):
        if name == grant.LOCK:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_entry(folder, name)

    monkeypatch.setattr(grant.durable, "entry", failing_entry)
    assert "Input/output error" in again(Service(rig, studio(lambda _client: None)))


def test_missing_worker_confine_is_refused_with_78(rig: LaneRig):
    missing = rig.plan_path.parent / "missing-confine.py"
    words = refused(Service(rig, studio(lambda _client: None)), where=replace(places(rig), worker_confine=missing))
    assert str(missing) in words


def test_transient_manager_unavailability_exits_75_without_slot_calls(rig: LaneRig):
    from voices.spark.custody.seam import Unreadable

    words = again(
        Service(rig, studio(lambda _client: None)),
        facts=lambda: Unreadable("systemd cannot be asked about voices.service: Failed to connect to bus"),
    )
    assert "Failed to connect to bus" in words and rig.calls() == []


def test_corrupt_settle_note_without_grant_is_refused_with_78(rig: LaneRig):
    from voices.spark.custody.grant_store import SETTLE

    (rig.state.spark / SETTLE).write_text("{", encoding="utf-8")
    words = refused(Service(rig, studio(lambda _client: None)))
    assert "settle" in words.lower() and rig.calls() == [] and rig.notified == []


def test_transient_cgroup_procs_io_error_exits_75_without_slot_calls(rig: LaneRig, monkeypatch: pytest.MonkeyPatch):
    from voices.spark.custody import seam

    svc = Service(rig, studio(lambda _client: None))
    procs = rig.tree.kernel.root / rig.tree.kernel.place / "service" / "cgroup.procs"
    procs_ino = procs.stat().st_ino
    real_read = seam.os.read

    def fail_procs(fd: int, n: int) -> bytes:
        if os.fstat(fd).st_ino == procs_ino:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_read(fd, n)

    monkeypatch.setattr(seam.os, "read", fail_procs)
    words = again(svc)
    assert "Input/output error" in words and rig.calls() == []


@pytest.mark.parametrize("fault", [errno.EIO, errno.ENOMEM, errno.EACCES, "wrong mount"])
def test_fdinfo_proof_keeps_the_grant_and_distinguishes_io_from_wrong_mount(rig, monkeypatch, fault):
    old = record_grant(rig)
    read_text = Path.read_text

    def read(path, *args, **kwargs):
        if path.parent == rig.tree.proc / "self/fdinfo":
            if isinstance(fault, int):
                raise OSError(fault, os.strerror(fault))
            return "mnt_id:\t99\n"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    service = Service(rig, studio(lambda _client: pytest.fail("served without custody proof")))
    if fault in (errno.EIO, errno.ENOMEM):
        assert os.strerror(fault) in again(service)
    else:
        words = refused(service)
        assert (os.strerror(fault) if isinstance(fault, int) else "mount id 99") in words
    assert old in (rig.state.spark / grant.RECORD).read_text() and rig.calls() == ["reserve"]


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_serve_exits_zero_immediately_on_stop_signal_during_blocked_startup(sig: str):
    import signal
    import subprocess
    import sys
    import time

    script = (
        "import time, voices.spark.service as svc\n"
        "def block(*_a, **_k):\n"
        "    print('READY', flush=True)\n"
        "    time.sleep(10)\n"
        "svc.settle_at_start = block\n"
        "svc.serve()\n"
    )
    child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "READY"
        started = time.monotonic()
        child.send_signal(getattr(signal, sig))
        assert child.wait(timeout=2.0) == 0
        assert time.monotonic() - started < 1.5
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=2.0)
