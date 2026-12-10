"""The service's side of the DGX Spark worker, against real children: the real `main.py` on the fake engines.

`start_worker` spawns each worker as the service does, on the interpreter running the tests, with the service lock
of a private state folder; it is stopped and reaped when its test ends. Signals the module sends are recorded.
"""

import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from worker_child import FAKE_ENGINES, GRANT, SHIPPED_ENGINES, call_dir, design, engine_log, load

from voices.domain.errors import SparkStateError, WorkerExitAmbiguousError, WorkerGoneError
from voices.spark import worker_group
from voices.spark.grant import ServiceLock, SparkState
from voices.spark.worker_process import MAIN, spawn
from voices.spark.worker_root import worker_environment

# CoreFoundation adds this to the environment of every macOS process that loads it, the interpreter included.
ADDED_BY_THE_SYSTEM = {"__CF_USER_TEXT_ENCODING"} if sys.platform == "darwin" else set()


def bare(frame: dict[str, Any]) -> dict[str, Any]:
    """A request as the lane hands it over: the worker process numbers it."""
    return {key: value for key, value in frame.items() if key != "id"}


def plan(root: Path, **settings: Any) -> None:
    (root / "fake-engine.json").write_text(json.dumps(settings))


def until(condition: Any, within: float = 10.0) -> None:
    deadline = time.monotonic() + within
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.02)


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Every process-group signal the module sends, as (group, signal), still delivered."""
    sent: list[tuple[int, int]] = []
    real = os.killpg

    def record(group: int, number: int) -> None:
        sent.append((group, number))
        real(group, number)

    monkeypatch.setattr(worker_group, "_killpg", record)
    return sent


def test_spawn_returns_a_direct_child_leading_its_own_group_still_behind_its_barrier(start_worker, worker_root):
    worker = start_worker()
    assert worker.hello["pid"] == worker.hello["pgid"] == worker.pid
    assert os.getpgid(worker.pid) == worker.pid != os.getpgrp()
    time.sleep(0.2)
    assert worker.status is None
    assert engine_log(worker_root) == []  # Nothing has read the engines module.
    assert worker.open(GRANT)["grant"] == GRANT
    imported = engine_log(worker_root)[0]
    assert (imported["pid"], imported["pgid"], imported["ppid"]) == (worker.pid, worker.pid, os.getpid())


def test_the_worker_holds_the_service_lock_and_inherits_no_other_descriptor(start_worker, worker_root, service_lock):
    readable, leaked = os.pipe()  # Descriptors the service could leak, made inheritable on purpose.
    os.set_inheritable(leaked, True)
    other = os.open(worker_root.parent / "other.lock", os.O_RDWR | os.O_CREAT, 0o600)
    os.set_inheritable(other, True)
    worker = start_worker()
    worker.open(GRANT)
    os.close(leaked)
    assert select.select([readable], [], [], 5)[0] and os.read(readable, 1) == b""  # No copy of it lives on.
    lock, other_info = os.fstat(service_lock.fileno()), os.fstat(other)
    fds = {fd: (dev, ino) for fd, dev, ino in engine_log(worker_root)[0]["fds"]}
    assert fds[service_lock.fileno()] == (lock.st_dev, lock.st_ino)  # At the number the service holds it.
    assert (other_info.st_dev, other_info.st_ino) not in fds.values()
    os.close(readable)
    os.close(other)

    service_lock.close()  # The service's copy is gone; the worker's alone keeps the lock until it is reaped.
    state = SparkState(worker_root.parent / "state")
    assert ServiceLock.try_take(state) is None
    worker.stop(time.monotonic() + 5)
    retaken = ServiceLock.try_take(state)
    assert retaken is not None
    retaken.close()


def test_the_worker_sees_only_the_allow_listed_environment(start_worker, worker_root, monkeypatch):
    leaks = {"HF_TOKEN": "secret", "PYTHONPATH": "/elsewhere", "LD_PRELOAD": "/elsewhere/x.so", "PATH": "/elsewhere"}
    for key, value in {**leaks, "CUDA_VISIBLE_DEVICES": "3", "HF_HUB_OFFLINE": "0"}.items():
        monkeypatch.setenv(key, value)
    worker = start_worker()
    worker.open(GRANT)
    seen = engine_log(worker_root)[0]["environ"]
    assert (
        {key: value for key, value in seen.items() if key not in ADDED_BY_THE_SYSTEM}
        == {
            "HOME": str(worker_root / "home"),
            "XDG_CACHE_HOME": str(worker_root / "cache"),
            "NUMBA_CACHE_DIR": str(worker_root / "cache" / "numba"),
            "TMPDIR": str(worker_root / "tmp"),
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "LC_ALL": "C.UTF-8",
        }
        == worker_environment(worker_root)
    )
    assert engine_log(worker_root)[0]["umask"] == 0o077  # Whatever the engine creates is private too.
    for folder in ("home", "cache", "tmp", "calls", "refs"):
        assert (worker_root / folder).stat().st_mode & 0o777 == 0o700


SERVICE_THAT_DIES = """
import os, sys
from pathlib import Path
from voices.spark.grant import ServiceLock, SparkState
from voices.spark.worker_process import MAIN, spawn
state = SparkState(Path(sys.argv[1]))
state.prepare()
lock = ServiceLock.try_take(state)
worker = spawn(Path(sys.executable), MAIN, Path(sys.argv[2]), Path(sys.argv[3]), lock.fileno())
print(worker.pid, flush=True)
os._exit(0)
"""


def test_a_service_that_dies_at_the_barrier_leaves_a_worker_that_exits_without_the_engine(worker_root, tmp_path):
    state = SparkState(tmp_path / "state")
    command = [sys.executable, "-c", SERVICE_THAT_DIES, str(state.root), str(FAKE_ENGINES), str(worker_root)]
    with (tmp_path / "service-stderr.log").open("wb") as stderr:  # Not a pipe: the orphaned worker inherits it.
        started = subprocess.run(command, stdout=subprocess.PIPE, stderr=stderr, timeout=30, check=True)
    assert int(started.stdout) > 0

    def lock_free() -> bool:
        lock = ServiceLock.try_take(state)
        if lock is not None:
            lock.close()
        return lock is not None

    # Its pipe closed with the service: the orphaned worker ends by itself, and only then is the lock free.
    until(lock_free)
    assert engine_log(worker_root) == []


def test_stopping_a_worker_at_its_barrier_never_runs_the_engine(start_worker, worker_root, signals):
    worker = start_worker()
    assert worker.stop(time.monotonic() + 5) in (0, -signal.SIGTERM)
    assert signals == [(worker.pid, signal.SIGTERM)]
    assert engine_log(worker_root) == []
    with pytest.raises(WorkerGoneError) as gone:
        worker.open(GRANT)
    assert gone.value.ending == "stopped"


def test_stop_kills_a_worker_that_ignores_terminate_and_never_signals_it_once_reaped(
    start_worker, worker_root, signals
):
    plan(worker_root, ignore_term=True)
    worker = start_worker(grace=0.3)
    worker.open(GRANT)
    begun = time.monotonic()
    assert worker.stop(time.monotonic() + 5) == -signal.SIGKILL
    assert time.monotonic() - begun >= 0.3
    assert signals == [(worker.pid, signal.SIGTERM), (worker.pid, signal.SIGKILL)]
    assert worker.stop(time.monotonic() + 5) == -signal.SIGKILL
    with pytest.raises(WorkerGoneError):
        worker.request({"op": "load"}, 5)
    assert len(signals) == 2


def test_a_short_deadline_kills_at_once_to_leave_time_for_the_reap(start_worker, worker_root, signals):
    plan(worker_root, ignore_term=True)
    worker = start_worker(grace=10)
    worker.open(GRANT)
    begun = time.monotonic()
    assert worker.stop(time.monotonic() + 1) == -signal.SIGKILL
    assert time.monotonic() - begun < 1
    assert [number for _, number in signals] == [signal.SIGTERM, signal.SIGKILL]


def test_requests_are_numbered_here_and_a_refusal_keeps_the_worker_serving(start_worker, worker_root, tmp_path):
    worker = start_worker()
    with pytest.raises(RuntimeError):
        worker.request(bare(load(1, tmp_path, "design")), 5)  # Not before the barrier opens.
    worker.open(GRANT)
    with pytest.raises(RuntimeError):
        worker.open(GRANT)
    call_dir(worker_root, "first")
    refused = worker.request(bare(design(9, "first")), 5)
    assert (refused["id"], refused["ok"], refused["code"]) == (1, False, "not_loaded")
    for wrong in (load(1, tmp_path, "design"), {"op": "open", "grant": GRANT}, {"op": "load", "role": "x"}):
        with pytest.raises(ValueError):
            worker.request(wrong, 5)  # An id of its own, a second open or a malformed request: nothing is sent.
    assert worker.request(bare(load(1, tmp_path, "design")), 5)["id"] == 2
    spoken = worker.request(bare(design(1, "first")), 5)
    assert (spoken["id"], spoken["ok"], spoken["audio"]) == (3, True, "out.wav")
    assert worker.status is None


def test_a_crash_in_the_middle_of_a_call_is_a_reaped_worker_never_a_reply(start_worker, worker_root, tmp_path, signals):
    plan(worker_root, faults={"design": {"exit": 9}})
    worker = start_worker()
    worker.open(GRANT)
    worker.request(bare(load(1, tmp_path, "design")), 5)
    call_dir(worker_root, "speak")
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(bare(design(1, "speak")), 5)
    assert (gone.value.ending, gone.value.status, worker.status) == ("exited", 9, 9)
    assert str(gone.value) == "The speech engine stopped with exit status 9."
    assert signals == []  # It ended by itself and was reaped: nothing is signalled.


def test_a_signal_from_outside_during_a_call_is_a_reaped_worker(start_worker, worker_root, tmp_path):
    plan(worker_root, faults={"design": {"sleep": 30}})
    worker = start_worker()
    worker.open(GRANT)
    worker.request(bare(load(1, tmp_path, "design")), 5)
    call_dir(worker_root, "speak")

    def kill_when_calling() -> None:
        until(lambda: any(event["event"] == "design" for event in engine_log(worker_root)))
        os.kill(worker.pid, signal.SIGKILL)  # As the kernel's out-of-memory killer would.

    threading.Thread(target=kill_when_calling, daemon=True).start()
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(bare(design(1, "speak")), 20)
    assert (gone.value.ending, gone.value.status) == ("exited", -signal.SIGKILL)
    assert str(gone.value) == "Something outside Voices ended the speech engine (SIGKILL)."


def test_a_stop_from_another_thread_ends_the_call_in_progress(start_worker, worker_root, tmp_path):
    plan(worker_root, faults={"design": {"sleep": 30}})
    worker = start_worker()
    worker.open(GRANT)
    worker.request(bare(load(1, tmp_path, "design")), 5)
    call_dir(worker_root, "speak")
    stopped: list[int] = []

    def stop_when_calling() -> None:
        until(lambda: any(event["event"] == "design" for event in engine_log(worker_root)))
        stopped.append(worker.stop(time.monotonic() + 5))

    threading.Thread(target=stop_when_calling, daemon=True).start()
    begun = time.monotonic()
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(bare(design(1, "speak")), 20)
    assert time.monotonic() - begun < 10
    assert (gone.value.ending, gone.value.status, str(gone.value)) == (
        "stopped",
        -signal.SIGTERM,
        "Voices stopped the speech engine.",
    )
    until(lambda: stopped == [-signal.SIGTERM])


def test_a_request_during_a_stop_waits_for_it_and_finds_the_worker_gone(start_worker, worker_root, tmp_path, signals):
    plan(worker_root, ignore_term=True)
    worker = start_worker(grace=1.0)
    worker.open(GRANT)
    stopper = threading.Thread(target=worker.stop, args=(time.monotonic() + 10,), daemon=True)
    stopper.start()
    until(lambda: signals != [])  # SIGTERM is out and ignored: the stop waits out its grace, then kills.
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(bare(load(1, tmp_path, "design")), 5)
    assert (gone.value.ending, gone.value.status) == ("stopped", -signal.SIGKILL)
    assert [event["event"] for event in engine_log(worker_root)] == ["imported", "opened"]  # Never sent.
    stopper.join(10)


@pytest.mark.parametrize(
    ("raised", "code", "status"), [("cuda_fatal", "cuda_fatal", 5), ("unexpected", "engine_failed", 6)]
)
def test_a_fatal_reply_ends_the_worker_with_its_code(start_worker, worker_root, tmp_path, raised, code, status):
    plan(worker_root, faults={"design": {"raise": raised}})
    worker = start_worker()
    worker.open(GRANT)
    worker.request(bare(load(1, tmp_path, "design")), 5)
    call_dir(worker_root, "speak")
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(bare(design(1, "speak")), 5)
    assert (gone.value.ending, gone.value.fatal_code, gone.value.status) == ("exited", code, status)
    assert gone.value.detail


def test_an_engine_that_cannot_open_ends_the_worker_at_open(start_worker):
    worker = start_worker(engines=SHIPPED_ENGINES)
    with pytest.raises(WorkerGoneError) as gone:
        worker.open(GRANT)
    assert (gone.value.ending, gone.value.fatal_code, gone.value.status) == ("exited", "engine_unavailable", 4)
    assert str(gone.value) == "The speech engine could not be opened on this machine."


def test_a_worker_that_died_while_idle_is_found_gone_before_a_request_is_sent(start_worker, worker_root, tmp_path):
    worker = start_worker()
    worker.open(GRANT)
    os.kill(worker.pid, signal.SIGKILL)
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(bare(load(1, tmp_path, "design")), 5)
    assert (gone.value.ending, gone.value.status) == ("exited", -signal.SIGKILL)
    assert [event["event"] for event in engine_log(worker_root)] == ["imported", "opened"]


def test_a_call_or_an_open_past_its_deadline_ends_the_worker(start_worker, worker_root, tmp_path):
    plan(worker_root, faults={"load": {"sleep": 30}})
    worker = start_worker()
    worker.open(GRANT)
    begun = time.monotonic()
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(bare(load(1, tmp_path, "design")), 0.5)
    assert time.monotonic() - begun < 5
    assert (gone.value.ending, gone.value.status) == ("overdue", -signal.SIGTERM)
    assert str(gone.value) == "The speech engine did not answer within 0.5 s, so Voices stopped it."

    plan(worker_root, open_sleep=30)
    worker = start_worker()
    with pytest.raises(WorkerGoneError) as gone:
        worker.open(GRANT, timeout=0.5)
    assert (gone.value.ending, gone.value.status) == ("overdue", -signal.SIGTERM)


def test_a_worker_that_is_never_seen_to_exit_is_ambiguous_until_a_later_stop_reaps_it(
    start_worker, monkeypatch, signals
):
    worker = start_worker(grace=0.1)
    monkeypatch.setattr(worker_group, "_waitid", lambda *_: None)
    with pytest.raises(WorkerExitAmbiguousError) as unsure:
        worker.stop(time.monotonic() + 0.5)
    assert worker.status is None and unsure.value.pid == worker.pid
    assert signals == [(worker.pid, signal.SIGTERM), (worker.pid, signal.SIGKILL)]
    with pytest.raises(WorkerExitAmbiguousError):
        worker.open(GRANT)
    monkeypatch.setattr(worker_group, "_waitid", os.waitid)
    assert unsure.value.stop(time.monotonic() + 5) in (-signal.SIGTERM, -signal.SIGKILL)
    assert all(group == worker.pid for group, _ in signals)


@pytest.mark.parametrize("seam", ["_waitid", "_waitpid"])
def test_a_worker_reaped_elsewhere_is_ambiguous_and_never_signalled_again(start_worker, monkeypatch, signals, seam):
    worker = start_worker()

    def reaped_elsewhere(*_: int) -> None:
        raise ChildProcessError

    monkeypatch.setattr(worker_group, seam, reaped_elsewhere)  # Seen as it exits, or as it is reaped.
    with pytest.raises(WorkerExitAmbiguousError):
        worker.stop(time.monotonic() + 5)
    with pytest.raises(WorkerExitAmbiguousError):
        worker.stop(time.monotonic() + 5)
    assert signals == [(worker.pid, signal.SIGTERM)]  # Its id may now be another process's: never again.
    os.waitpid(worker.pid, 0)  # The test reaps what it hid from the module.


def test_spawn_refuses_what_could_reach_another_process_or_folder(worker_root, service_lock, tmp_path):
    python, lock = Path(sys.executable), service_lock.fileno()
    with pytest.raises(ValueError):
        spawn(Path("python3"), MAIN, FAKE_ENGINES, worker_root, lock)
    inheritable = os.open(tmp_path / "loose.lock", os.O_RDWR | os.O_CREAT, 0o600)
    os.set_inheritable(inheritable, True)
    with pytest.raises(ValueError):
        spawn(python, MAIN, FAKE_ENGINES, worker_root, inheritable)
    os.close(inheritable)
    (tmp_path / "linked").symlink_to(worker_root)
    with pytest.raises(SparkStateError):
        spawn(python, MAIN, FAKE_ENGINES, tmp_path / "linked", lock)
    worker_root.chmod(0o750)
    with pytest.raises(SparkStateError):
        spawn(python, MAIN, FAKE_ENGINES, worker_root, lock)
    worker_root.chmod(0o700)
    (worker_root / "tmp").symlink_to(tmp_path)
    with pytest.raises(SparkStateError):
        spawn(python, MAIN, FAKE_ENGINES, worker_root, lock)
    (worker_root / "tmp").unlink()
    with pytest.raises(WorkerGoneError) as gone:
        spawn(tmp_path / "no-python", MAIN, FAKE_ENGINES, worker_root, lock)
    assert (gone.value.ending, gone.value.status) == ("not_started", None)
