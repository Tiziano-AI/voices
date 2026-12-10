"""One grant's worker launch: its states, the placed direct child, the exit seen before it is reaped, the direct
signal that ends a leader before it placed itself, the deliberate exits, and the live proof (`custody.launch`).

The leaders are real short-lived children of this test; this Mac has no cgroups, so the kernel's records of where
they are come from a made-up tree (`custody_tree.Tree`), written as the kernel would.
"""

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NoReturn

import pytest
from custody_tree import Tree

from voices.spark.custody import launch as launch_module
from voices.spark.custody.launch import (
    Exited,
    Launch,
    LaunchNotStarted,
    Leader,
    NotProved,
    Proved,
    SlotMutex,
)
from voices.spark.custody.seam import worker_branch
from voices.spark.grant import new_grant

GRANT = new_grant()
BRANCH = worker_branch(GRANT)
PLACES = "import os, sys, time\nos.write(int(sys.argv[-2]), str(os.getpid()).encode())\ntime.sleep(60)\n"
CLAIMS = "import os, sys, time\nos.write(int(sys.argv[-2]), b'1')\nprint('placed', flush=True)\ntime.sleep(60)\n"
STALLS = "import time\ntime.sleep(60)\n"
EXITS = "raise SystemExit(3)\n"


class Died(SystemExit):
    """The service died on purpose; a SystemExit, so a timer thread that dies ends quietly."""


class Exits:
    """The deliberate-exit seam: records each reason, then ends the calling thread."""

    def __init__(self) -> None:
        self.reasons: list[str] = []
        self.threads: list[threading.Thread] = []
        self.called = threading.Event()

    def __call__(self, reason: str) -> NoReturn:
        self.reasons.append(reason)
        self.threads.append(threading.current_thread())
        self.called.set()
        raise Died(reason)


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path)


@pytest.fixture
def exits() -> Exits:
    return Exits()


@pytest.fixture
def launches(tree: Tree, exits: Exits) -> Iterator[Callable[..., Launch]]:
    """Make launches of ``GRANT``; any leader still unreaped when the test ends is killed and collected."""
    made: list[Launch] = []

    def make(**options: Any) -> Launch:
        made.append(Launch(GRANT, tree.kernel, exit=exits, **options))
        return made[-1]

    yield make
    for launch in made:
        state = launch.state
        if isinstance(state, Leader | Exited) and not (isinstance(state, Exited) and state.reaped):
            try:
                os.kill(state.pid, signal.SIGKILL)
                os.waitpid(state.pid, 0)
            except ProcessLookupError, ChildProcessError:
                pass


def start(launch: Launch, tmp_path: Path, body: str, **options: Any) -> int:
    script = tmp_path / "leader.py"
    script.write_text(body)
    assert launch.admit()
    return launch.start(Path(sys.executable), script, cwd=tmp_path, env={}, **nulls(), **options)


def nulls() -> dict[str, int]:
    """Fresh child ends for one start, which closes them."""
    return {"stdin": os.open(os.devnull, os.O_RDONLY), "stdout": os.open(os.devnull, os.O_WRONLY)}


def until(condition: Callable[[], bool], within: float = 5.0) -> None:
    deadline = time.monotonic() + within
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.01)


def test_the_launch_states_move_one_way(launches: Callable[..., Launch], tmp_path: Path) -> None:
    launch, python, script = launches(), Path(sys.executable), tmp_path / "leader.py"
    assert launch.state == "none"
    with pytest.raises(RuntimeError):
        launch.start(python, script, cwd=tmp_path, env={}, **nulls())  # Not admitted.
    assert launch.admit() and launch.state == "launching"
    assert not launch.admit()  # One launch per grant.
    with pytest.raises(RuntimeError):
        launch.reap()
    launch.drain()
    mutex = SlotMutex()
    with mutex:
        assert launch.proved(mutex) == NotProved("its speech engine is being started")
    with pytest.raises(LaunchNotStarted):
        launch.start(python, script, cwd=tmp_path, env={}, **nulls())
    assert launch.state == "none" and launch.drained and not launch.admit()
    drained_first = launches()
    drained_first.drain()
    assert not drained_first.admit()


def test_a_workerless_grant_is_proved_once_drained_and_only_under_the_mutex(launches: Callable[..., Launch]) -> None:
    launch, mutex = launches(), SlotMutex()
    with mutex:
        assert launch.proved(mutex) == NotProved("admission for this grant is still open")
        launch.drain()
        assert launch.proved(mutex) == Proved()
    assert isinstance(launch.proved(mutex), NotProved)


def test_a_cgroup_another_process_made_proves_the_launch_not_started_and_keeps_the_grant(
    tree: Tree, launches: Callable[..., Launch], tmp_path: Path
) -> None:
    tree.cgroup(BRANCH, 4999)
    launch, mutex = launches(), SlotMutex()
    with pytest.raises(LaunchNotStarted):
        start(launch, tmp_path, STALLS)
    assert launch.state == "none" and launch.drained
    with mutex:
        assert isinstance(launch.proved(mutex), NotProved)


def test_the_worker_starts_placed_with_its_own_group_and_only_its_descriptors(
    tree: Tree, launches: Callable[..., Launch], tmp_path: Path
) -> None:
    seen: dict[str, Any] = {}

    def popen(argv: list[str], **options: Any) -> subprocess.Popen[bytes]:
        seen.update(argv=argv, **options)
        return subprocess.Popen(argv, **options)

    launch = launches(popen=popen)
    pid = start(launch, tmp_path, STALLS, pass_fds=())
    procs = seen["pass_fds"][-1]
    assert seen["argv"] == [
        sys.executable, "-I", "-B", "-S", str(tmp_path / "leader.py"), str(procs), tree.kernel.path(BRANCH)
    ]  # fmt: skip
    assert seen["process_group"] == 0 and seen["close_fds"] is True and seen["env"] == {}
    assert seen["umask"] == 0o077
    for fd in (procs, seen["stdin"], seen["stdout"]):
        with pytest.raises(OSError):
            os.fstat(fd)  # The parent keeps none of the child's descriptors.
    assert launch.state == Leader(pid)
    assert os.getpgid(pid) == pid


def test_a_leader_is_believed_placed_only_from_the_kernels_records(
    tree: Tree, launches: Callable[..., Launch], tmp_path: Path
) -> None:
    launch = launches()
    pid = start(launch, tmp_path, PLACES)
    procs = tree.path(BRANCH) / "cgroup.procs"
    until(lambda: procs.read_text() == str(pid))  # The child wrote itself in, as a worker does.
    tree.process(pid, BRANCH)
    assert launch.placed(within=2.0) is True


def test_a_worker_that_claims_its_place_without_it_ends_the_service(
    tree: Tree, launches: Callable[..., Launch], exits: Exits, tmp_path: Path
) -> None:
    launch = launches()
    pid = start(launch, tmp_path, CLAIMS)
    tree.process(pid, "service")  # The kernel still has it where it started.
    with pytest.raises(Died):
        launch.placed(within=0.2)
    assert "was not in" in exits.reasons[0]


def test_a_placed_worker_without_no_new_privs_ends_the_service(
    tree: Tree, launches: Callable[..., Launch], exits: Exits, tmp_path: Path
) -> None:
    launch = launches()
    pid = start(launch, tmp_path, PLACES)
    tree.process(pid, BRANCH, no_new_privs=False)
    with pytest.raises(Died):
        launch.placed(within=0.2)
    assert exits.reasons


def test_a_leader_that_exits_before_placing_is_not_placed_and_its_exit_is_saved(
    launches: Callable[..., Launch], exits: Exits, tmp_path: Path
) -> None:
    launch = launches()
    pid = start(launch, tmp_path, EXITS)
    assert launch.placed(within=5.0) is False
    assert launch.state == Exited(pid, 3) and exits.reasons == []


def test_the_exit_is_seen_without_reaping_and_only_the_custodian_collects_it(
    launches: Callable[..., Launch], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real_waitid, real_waitpid = os.waitid, os.waitpid

    def waitid(*arguments: Any) -> Any:
        calls.append("waitid")
        assert arguments[2] & os.WNOWAIT
        return real_waitid(*arguments)

    def waitpid(*arguments: Any) -> Any:
        calls.append("waitpid")
        return real_waitpid(*arguments)

    monkeypatch.setattr(launch_module, "_waitid", waitid)
    monkeypatch.setattr(launch_module, "_waitpid", waitpid)
    launch = launches()
    pid = start(launch, tmp_path, EXITS)
    until(launch.observe)
    assert launch.state == Exited(pid, 3)
    os.kill(pid, 0)  # Still an unreaped zombie: its id is pinned.
    assert launch.reap() == 3
    assert calls[-1] == "waitpid" and "waitpid" not in calls[:-1]
    assert launch.state == Exited(pid, 3, reaped=True)
    with pytest.raises(RuntimeError):
        launch.reap()


def test_a_leader_collected_elsewhere_ends_the_service(
    launches: Callable[..., Launch], exits: Exits, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = launches()
    start(launch, tmp_path, STALLS)

    def lost(*_arguments: Any) -> NoReturn:
        raise ChildProcessError(10, "No child processes")

    monkeypatch.setattr(launch_module, "_waitid", lost)
    with pytest.raises(Died):
        launch.observe()
    assert "collected by something other than its custodian" in exits.reasons[0]


def test_a_leader_stalled_before_placing_is_ended_by_its_direct_signal(
    tree: Tree, launches: Callable[..., Launch], tmp_path: Path
) -> None:
    launch, mutex = launches(), SlotMutex()
    pid = start(launch, tmp_path, STALLS)
    launch.drain()
    with mutex:
        assert launch.proved(mutex) == NotProved(f"its speech engine (process {pid}) has not been seen to exit")
    assert launch.end() is None  # cgroup.kill written into its own (empty) branch as well.
    assert tree.kernel.events[-1] == ("kill", BRANCH)
    until(launch.observe)
    assert launch.state == Exited(pid, -signal.SIGKILL)
    with mutex:
        assert launch.proved(mutex) == Proved()
    assert launch.reap() == -signal.SIGKILL
    launch.retire()
    assert not tree.path(BRANCH).exists()


def test_the_proof_waits_for_the_branch_read_after_the_exit(
    tree: Tree, launches: Callable[..., Launch], tmp_path: Path
) -> None:
    launch, mutex = launches(), SlotMutex()
    pid = start(launch, tmp_path, EXITS)
    launch.drain()
    until(lambda: os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None)
    with mutex:
        assert isinstance(launch.proved(mutex), NotProved)  # It exited, but no one saw it for custody.
    until(launch.observe)
    tree.cgroup(f"{BRANCH}/helper", 4700)  # Something it started lives on below its branch.
    with mutex:
        assert launch.proved(mutex) == NotProved(f"{tree.kernel.path(BRANCH)} still holds processes")
    tree.cgroup(f"{BRANCH}/helper")
    tree.link(BRANCH, "cgroup.events")
    with mutex:
        assert isinstance(launch.proved(mutex), NotProved)
    (tree.path(BRANCH) / "cgroup.events").unlink()
    (tree.path(BRANCH) / "cgroup.events.real").rename(tree.path(BRANCH) / "cgroup.events")
    with mutex:
        assert launch.proved(mutex) == Proved()


def test_popen_raising_ends_the_service(launches: Callable[..., Launch], exits: Exits, tmp_path: Path) -> None:
    def popen(_argv: list[str], **_options: Any) -> NoReturn:
        raise OSError(8, "Exec format error")

    launch = launches(popen=popen)
    with pytest.raises(Died):
        start(launch, tmp_path, STALLS)
    assert "failed after its launch was admitted" in exits.reasons[0]
    assert launch.state == "launching"  # Never releasable: the process dies here.


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # The timer thread's exit.
def test_popen_not_returning_ends_the_service(launches: Callable[..., Launch], exits: Exits, tmp_path: Path) -> None:
    def popen(_argv: list[str], **_options: Any) -> NoReturn:
        exits.called.wait(5.0)  # Stuck until the timer has ended the service.
        raise OSError(4, "Interrupted system call")

    launch = launches(popen=popen)
    with pytest.raises(Died):
        start(launch, tmp_path, STALLS, within=0.05)
    assert "did not return within 0.05 s" in exits.reasons[0]
    assert exits.threads[0] is not threading.main_thread()
    exits.threads[0].join(5.0)


def test_observe_after_concurrent_custodian_reap_does_not_kill_service(
    launches: Callable[..., Launch], exits: Exits, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = launches()
    start(launch, tmp_path, EXITS)
    real_waitid = launch_module._waitid
    raced = False

    def racing_waitid(idtype: int, pid: int, options: int) -> Any:
        nonlocal raced
        if not raced:
            raced = True
            # While the first observer is past its state snapshot, another thread observes and reaps the leader.
            monkeypatch.setattr(launch_module, "_waitid", real_waitid)
            until(launch.observe)
            launch.reap()
            raise ChildProcessError()
        return real_waitid(idtype, pid, options)

    monkeypatch.setattr(launch_module, "_waitid", racing_waitid)
    assert launch.observe() is True
    assert raced and exits.reasons == []
