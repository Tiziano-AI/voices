"""The service tells systemd what it does over a real datagram socket, and serves or kills only where the kernel, its
environment and the user manager together put it (`voices.spark.custody.systemd`)."""

import os
import shutil
import socket
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

import pytest
from custody_tree import Tree

from voices.spark.custody.seam import Unreadable
from voices.spark.custody.systemd import (
    UnitFacts,
    check_service_place,
    check_stop_post_place,
    notify,
    notify_address,
    unit_facts,
)
from voices.spark.systemctl import Ran, Systemctl

PID = 4100
INVOCATION = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path)


@pytest.fixture
def notify_socket() -> Iterator[tuple[socket.socket, str]]:
    """A real Unix datagram socket bound where systemd's would be; macOS allows only short socket paths."""
    folder = tempfile.mkdtemp(prefix="vn-", dir="/tmp")
    path = os.path.join(folder, "notify")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    server.bind(path)
    server.settimeout(2.0)
    try:
        yield server, path
    finally:
        server.close()
        shutil.rmtree(folder)


def test_notify_sends_each_state_as_one_datagram(notify_socket: tuple[socket.socket, str]) -> None:
    server, path = notify_socket
    assert notify("READY=1", {"NOTIFY_SOCKET": path}) is True
    assert notify("WATCHDOG=1", {"NOTIFY_SOCKET": path}) is True
    assert server.recv(1024) == b"READY=1"
    assert server.recv(1024) == b"WATCHDOG=1"


def test_notify_outside_systemd_sends_nothing_and_a_bad_address_is_refused() -> None:
    assert notify("READY=1", {}) is False
    assert notify_address("@/org/freedesktop/systemd1/notify") == "\0/org/freedesktop/systemd1/notify"
    assert notify_address("/run/user/1001/systemd/notify") == "/run/user/1001/systemd/notify"
    for bad in ("relative/notify", "@"):
        with pytest.raises(ValueError):
            notify_address(bad)
    with pytest.raises(OSError):
        notify("READY=1", {"NOTIFY_SOCKET": "/tmp/voices-no-such-notify-socket"})


def _run(out: str, status: int = 0) -> Systemctl:
    def run(arguments: Sequence[str]) -> Ran:
        assert list(arguments) == ["show", "voices.service", "--property=MainPID,ControlPID,InvocationID"]
        return Ran(status, out, "" if status == 0 else "Failed to connect to bus")

    return run


def test_unit_facts_read_the_managers_answer_strictly() -> None:
    shown = f"MainPID={PID}\nControlPID=0\nInvocationID={INVOCATION}\n"
    assert unit_facts(_run(shown)) == UnitFacts(PID, None, INVOCATION)
    assert isinstance(unit_facts(_run("", 1)), Unreadable)
    assert isinstance(unit_facts(_run("MainPID=x\nControlPID=0\nInvocationID=\n")), Unreadable)
    assert isinstance(unit_facts(_run("MainPID=1\n")), Unreadable)


def _environ(pid: int = PID, invocation: str = INVOCATION) -> Mapping[str, str]:
    return {"SYSTEMD_EXEC_PID": str(pid), "INVOCATION_ID": invocation, "NOTIFY_SOCKET": "/run/user/1001/notify"}


class Manager:
    """The user manager's answer about the unit, counting how often it was asked."""

    def __init__(self, main: int | None = PID, control: int | None = None, invocation: str = INVOCATION) -> None:
        self.facts = UnitFacts(main, control, invocation)
        self.asked = 0

    def __call__(self) -> UnitFacts:
        self.asked += 1
        return self.facts


def test_the_service_serves_as_the_units_main_process_alone_in_its_branch(tree: Tree) -> None:
    tree.cgroup("service", PID)
    tree.process("self", "service")
    assert check_service_place(tree.kernel, environ=_environ(), facts=Manager(), pid=PID) is None


@pytest.mark.parametrize(
    "where",
    [
        "/user.slice/user-1001.slice/session-3.scope",  # A terminal.
        "/user.slice/user-1001.slice/user@1001.service/app.slice/voices-test.service/service",  # Another unit name.
        "/user.slice/user-1001.slice/user@1001.service/background.slice/voices.service/service",  # Another slice.
        "/user.slice/user-1001.slice/user@1001.service/app.slice/voices.service/worker-x",
    ],
)
def test_serving_anywhere_else_is_refused_with_how_to_start_it_and_no_helper_is_started(tree: Tree, where: str) -> None:
    tree.cgroup("service", PID)
    tree.process("self", where)
    manager = Manager()
    refusal = check_service_place(tree.kernel, environ=_environ(), facts=manager, pid=PID)
    assert refusal is not None and where in refusal and "`voices service start`" in refusal
    assert manager.asked == 0


def test_a_second_process_beside_the_service_is_refused_before_systemctl_runs(tree: Tree) -> None:
    tree.cgroup("service", PID, 4999)
    tree.process("self", "service")
    manager = Manager()
    refusal = check_service_place(tree.kernel, environ=_environ(), facts=manager, pid=PID)
    assert refusal is not None and "4999" in refusal
    assert manager.asked == 0


@pytest.mark.parametrize(
    ("environ", "manager"),
    [
        (_environ(pid=PID + 1), Manager()),  # Another process's exec id.
        ({"SYSTEMD_EXEC_PID": str(PID)}, Manager()),  # No invocation id.
        (_environ(), Manager(main=PID + 1)),  # The manager names another main process.
        (_environ(), Manager(invocation="f" * 32)),  # Of another invocation.
    ],
)
def test_the_environment_and_the_manager_must_both_name_it(
    tree: Tree, environ: Mapping[str, str], manager: Manager
) -> None:
    tree.cgroup("service", PID)
    tree.process("self", "service")
    assert check_service_place(tree.kernel, environ=environ, facts=manager, pid=PID) is not None


def test_an_unanswering_manager_or_another_mount_view_refuses(tree: Tree) -> None:
    tree.cgroup("service", PID)
    tree.process("self", "service")
    silent = lambda: Unreadable("systemd cannot be asked about voices.service: Failed to connect to bus")  # noqa: E731
    answer = check_service_place(tree.kernel, environ=_environ(), facts=silent, pid=PID)
    assert isinstance(answer, Unreadable) and "Failed to connect" in answer.reason
    tree.mount(view="/user.slice")
    mount_refusal = check_service_place(tree.kernel, environ=_environ(), facts=Manager(), pid=PID)
    assert isinstance(mount_refusal, str)


def test_the_stop_time_command_acts_only_as_the_units_control_process(tree: Tree) -> None:
    tree.cgroup(".control", PID)
    tree.process("self", ".control")
    control = Manager(main=None, control=PID)
    assert check_stop_post_place(tree.kernel, environ=_environ(), facts=control, pid=PID) is None
    other = Manager(main=None, control=PID + 1)
    refusal = check_stop_post_place(tree.kernel, environ=_environ(), facts=other, pid=PID)
    assert refusal is not None and "`voices service settle`" in refusal
    forged = _environ(pid=PID + 1)
    assert check_stop_post_place(tree.kernel, environ=forged, facts=control, pid=PID) is not None
    tree.process("self", "/user.slice/user-1001.slice/session-3.scope")
    assert check_stop_post_place(tree.kernel, environ=_environ(), facts=control, pid=PID) is not None
