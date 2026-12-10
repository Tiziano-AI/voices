"""A DGX Spark worker counts as reaped only once its whole process group has ended (`voices.spark.worker_group`).

The rogue worker (`fakes/rogue_worker.py`) starts a child that stays in its group, ignores SIGTERM and holds
`rogue-child.lock` while it lives, keeping the worker's pipes open or not. However the worker ends, the child must be
gone when the error or `stop` returns, and no signal may follow the reap. This Mac has no `/proc`, so Linux's
reading of it is checked on a made-up tree.
"""

import fcntl
import json
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from worker_child import GRANT

from voices.domain.errors import WorkerExitAmbiguousError, WorkerGoneError
from voices.spark import worker_group, worker_process
from voices.spark.worker_group import members_alive

ROGUE = Path(__file__).parent / "fakes" / "rogue_worker.py"
LOAD = {"op": "load", "role": "asr", "model_id": "Qwen/Qwen3-ASR-1.7B-hf", "revision": "a" * 40, "loop": None}
CHILDREN = ["keeps_pipes", "closes_pipes"]
GROUP = 4242


@pytest.fixture
def rogue(start_worker, worker_root):
    def start(plan: dict[str, Any], **options: Any):
        (worker_root / "rogue-worker.json").write_text(json.dumps(plan))
        return start_worker(main=ROGUE, **options)

    return start


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int]]:
    """Every signal the service sends to a group and every reap, in the order they happen."""
    seen: list[tuple[str, int, int]] = []

    def killpg(group: int, number: int) -> None:
        seen.append(("signal", group, number))
        os.killpg(group, number)

    def waitpid(pid: int, options: int) -> tuple[int, int]:
        reaped = os.waitpid(pid, options)
        if reaped[0] == pid:
            seen.append(("reaped", pid, 0))
        return reaped

    monkeypatch.setattr(worker_group, "_killpg", killpg)
    monkeypatch.setattr(worker_group, "_waitpid", waitpid)
    return seen


def load(worker_root: Path) -> dict[str, Any]:
    return {**LOAD, "snapshot": str(worker_root.parent / "hub" / LOAD["revision"])}


def requests_seen(worker_root: Path) -> list[dict[str, Any]]:
    log = worker_root / "rogue-requests.log"
    return [json.loads(line) for line in log.read_bytes().splitlines()] if log.exists() else []


def until(condition: Any, within: float = 10.0) -> None:
    deadline = time.monotonic() + within
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.01)


def exited_unreaped(pid: int) -> bool:
    """Whether the child has exited, seen without reaping it."""
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def signals_sent(events: list[tuple[str, int, int]]) -> list[int]:
    return [number for kind, _, number in events if kind == "signal"]


def assert_whole_group_ended(worker: Any, root: Path, events: list[tuple[str, int, int]]) -> None:
    """The child has let go of its lock, nothing in the group is alive, and nothing was signalled after the reap."""
    child = json.loads((root / "rogue-child.json").read_text())
    assert child["pgid"] == worker.pid != child["pid"]
    lock = os.open(root / "rogue-child.lock", os.O_RDWR)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # BlockingIOError while the child lives.
    finally:
        os.close(lock)
    with pytest.raises((ProcessLookupError, PermissionError)):
        os.killpg(worker.pid, 0)  # No such group, or (EPERM on macOS) only zombies are left in it.
    assert [kind for kind, *_ in events].count("reaped") == 1
    assert events[-1] == ("reaped", worker.pid, 0)
    assert {group for _, group, _ in events} == {worker.pid}


@pytest.mark.parametrize("child", CHILDREN)
@pytest.mark.parametrize("ended_by", ["request", "stop"])
def test_a_worker_that_exits_while_idle_leaves_nothing_of_its_group(rogue, worker_root, events, child, ended_by):
    worker = rogue({"child": child, "replies": ["ok_then_exit"]})
    worker.open(GRANT)
    worker.request(load(worker_root), 5)
    until(lambda: exited_unreaped(worker.pid))
    if ended_by == "request":
        with pytest.raises(WorkerGoneError) as gone:
            worker.request(load(worker_root), 5)
        assert (gone.value.ending, gone.value.status, str(gone.value)) == ("exited", 0, "The speech engine ended.")
        assert [request["id"] for request in requests_seen(worker_root)] == [1]  # No worker took a second.
    else:
        assert worker.stop(time.monotonic() + 5) == 0
    assert_whole_group_ended(worker, worker_root, events)


@pytest.mark.parametrize("child", CHILDREN)
def test_a_worker_that_crashes_in_a_call_leaves_nothing_of_its_group(rogue, worker_root, events, child):
    worker = rogue({"child": child, "replies": [9]})
    worker.open(GRANT)
    begun = time.monotonic()
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(load(worker_root), 30)
    assert time.monotonic() - begun < 10  # Seen as the worker exits, not at the call's deadline.
    assert (gone.value.ending, gone.value.status) == ("exited", 9)
    assert str(gone.value) == "The speech engine stopped with exit status 9."
    assert_whole_group_ended(worker, worker_root, events)


@pytest.mark.parametrize("child", CHILDREN)
def test_a_stop_ends_a_child_that_ignores_terminate_once_the_worker_has_obeyed(rogue, worker_root, events, child):
    worker = rogue({"child": child})
    worker.open(GRANT)
    assert worker.stop(time.monotonic() + 5) == -signal.SIGTERM
    sent = signals_sent(events)
    assert sent[0] == signal.SIGTERM and set(sent[1:]) == {signal.SIGKILL}
    assert_whole_group_ended(worker, worker_root, events)


@pytest.mark.parametrize("child", CHILDREN)
def test_a_worker_that_answers_fatal_and_exits_leaves_nothing_of_its_group(rogue, worker_root, events, child):
    worker = rogue({"child": child, "replies": ["fatal_exit"]})
    worker.open(GRANT)
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(load(worker_root), 5)
    assert (gone.value.ending, gone.value.fatal_code, gone.value.status) == ("exited", "cuda_fatal", 5)
    assert str(gone.value) == "The speech engine hit a GPU error and stopped."
    assert_whole_group_ended(worker, worker_root, events)


def test_an_answer_written_just_before_the_exit_is_read_not_lost_to_it(rogue, worker_root, events, monkeypatch):
    real_ended = worker_group.WorkerGroup.ended

    def ended_once_exited(group: worker_group.WorkerGroup) -> bool:
        until(lambda: exited_unreaped(group.pid))  # By now the answer the worker wrote before exiting is waiting.
        return real_ended(group)

    worker = rogue({"child": "keeps_pipes", "replies": ["fatal_exit"]})
    worker.open(GRANT)
    monkeypatch.setattr(worker_process, "WATCH", 0.0)  # The first look at the pipe comes before the answer.
    monkeypatch.setattr(worker_group.WorkerGroup, "ended", ended_once_exited)
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(load(worker_root), 5)
    assert (gone.value.ending, gone.value.fatal_code, gone.value.status) == ("exited", "cuda_fatal", 5)
    assert_whole_group_ended(worker, worker_root, events)


@pytest.mark.parametrize("child", CHILDREN)
def test_a_worker_killed_from_outside_leaves_nothing_of_its_group(rogue, worker_root, events, child):
    worker = rogue({"child": child, "replies": ["silent"]})
    worker.open(GRANT)

    def kill_when_asked() -> None:
        until(lambda: requests_seen(worker_root) != [])
        os.kill(worker.pid, signal.SIGKILL)  # The worker alone, as the kernel's out-of-memory killer would.

    threading.Thread(target=kill_when_asked, daemon=True).start()
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(load(worker_root), 30)
    assert (gone.value.ending, gone.value.status) == ("exited", -signal.SIGKILL)
    assert str(gone.value) == "Something outside Voices ended the speech engine (SIGKILL)."
    assert_whole_group_ended(worker, worker_root, events)


def test_a_reap_under_way_and_a_stop_reap_once_and_signal_nothing_after(rogue, worker_root, events, monkeypatch):
    real, released, callers = members_alive, threading.Event(), set[str]()

    def alive_until_released(group: int, **options: Any) -> bool:
        callers.add(threading.current_thread().name)
        return not released.is_set() or real(group, **options)

    monkeypatch.setattr(worker_group, "members_alive", alive_until_released)
    worker = rogue({"child": "closes_pipes", "replies": [9]})
    worker.open(GRANT)
    outcome: dict[str, Any] = {}

    def ask() -> None:
        with pytest.raises(WorkerGoneError) as gone:
            worker.request(load(worker_root), 30)
        outcome["ask"] = gone.value.status

    def stop() -> None:
        outcome["stop"] = worker.stop(time.monotonic() + 10)

    threads = [threading.Thread(target=ask, name="ask"), threading.Thread(target=stop, name="stop")]
    threads[0].start()
    until(lambda: "ask" in callers)  # The crash is seen and the group is being ended...
    threads[1].start()
    until(lambda: "stop" in callers)  # ...when a stop starts ending it too.
    released.set()
    for thread in threads:
        thread.join(10)
    assert outcome == {"ask": 9, "stop": 9}
    assert_whole_group_ended(worker, worker_root, events)


def test_a_group_not_shown_empty_is_ambiguous_until_a_later_stop_empties_it(rogue, worker_root, events, monkeypatch):
    monkeypatch.setattr(worker_process, "KILL_WAIT", 0.3)
    monkeypatch.setattr(worker_group, "members_alive", lambda _group, **_: True)
    worker = rogue({"child": "closes_pipes", "replies": [9]})
    worker.open(GRANT)
    with pytest.raises(WorkerExitAmbiguousError) as unsure:
        worker.request(load(worker_root), 30)
    assert worker.status is None and exited_unreaped(worker.pid)  # A zombie still: its group stays its own.
    with pytest.raises(WorkerExitAmbiguousError):
        worker.request(load(worker_root), 5)
    monkeypatch.setattr(worker_group, "members_alive", members_alive)
    assert unsure.value.stop(time.monotonic() + 5) == 9
    assert_whole_group_ended(worker, worker_root, events)


def stat_line(pid: int, *, group: int, state: str = "S", threads: int = 1, comm: str = "python3") -> bytes:
    """A `/proc/<pid>/stat` line: state, parent, group, session, tty, foreground group, flags, ten counters, threads."""
    fields = [state, "1", str(group), str(group), "0", "-1", "4194560", *["0"] * 10, str(threads), "0", "77", "0"]
    return f"{pid} ({comm}) {' '.join(fields)}\n".encode()


@pytest.mark.parametrize(
    ("entries", "alive"),
    [
        ({"4242": stat_line(4242, group=GROUP, state="Z")}, False),  # The exited leader alone.
        ({"4242": stat_line(4242, group=GROUP, state="Z"), "4243": stat_line(4243, group=GROUP)}, True),
        ({"4243": stat_line(4243, group=GROUP, state="R")}, True),
        ({"4243": stat_line(4243, group=GROUP, state="D")}, True),
        ({"4243": stat_line(4243, group=GROUP, state="Z")}, False),  # Exited, its new parent yet to collect it.
        ({"4243": stat_line(4243, group=GROUP, state="X")}, False),
        ({"4243": stat_line(4243, group=GROUP, state="Z", threads=3)}, True),  # A zombie main thread, others run.
        ({"4243": stat_line(4243, group=4243), "4244": stat_line(4244, group=1)}, False),  # Other groups.
        ({"4243": stat_line(4243, group=GROUP, comm="a) Z 1 1 (b")}, True),  # Read after the last parenthesis.
        ({"4243": None, "self": None, "sys": None}, False),  # Gone since the listing; not processes.
    ],
)
def test_linux_counts_the_members_that_have_not_exited_from_proc(tmp_path, entries, alive):
    proc = tmp_path / "proc"
    for name, line in entries.items():
        (proc / name).mkdir(parents=True)
        if line is not None:
            (proc / name / "stat").write_bytes(line)
    assert members_alive(GROUP, platform="linux", proc=proc) is alive


def test_a_group_that_cannot_be_read_counts_as_members_left(tmp_path):
    assert members_alive(GROUP, platform="linux", proc=tmp_path / "no-proc") is True
    (tmp_path / "proc" / "4243").mkdir(parents=True)
    (tmp_path / "proc" / "4243" / "stat").write_bytes(b"4243 (cut")
    assert members_alive(GROUP, platform="linux", proc=tmp_path / "proc") is True
    assert members_alive(GROUP, platform="freebsd") is True  # No answer this module has established.
