"""Lane contract cases 1 to 7: a DGX Spark service dies at each point of a grant's life, and the next one, on the same
state folder, settles that grant before anything else, without ever adopting it or signalling what it left.

Case 3 also proves case 16: a worker whose pipe closes behind its barrier exits without importing its engines."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from spark_lane_rig import BOOT, Rig, alive, attempt, eventually

from voices.spark.grant import Grants, ServiceLock

CHILD = Path(__file__).parent / "spark_lane_child.py"
CRASHED = 9


def crash(rig: Rig, when: str, operation: str) -> tuple[str, list[int]]:
    """Run a service that dies ``when`` it sends ``operation``; return its recorded grant and its living children."""
    plan = {
        "state": str(rig.state.root), "root": str(rig.root), "hub": str(rig.hub),
        "serve_py": str(rig.host.serve_py), "when": when, "operation": operation,
    }  # fmt: skip
    path = rig.tmp_path / "crash-plan.json"
    path.write_text(json.dumps(plan))
    with (rig.tmp_path / "crash-child.log").open("wb") as log:
        done = subprocess.run([sys.executable, str(CHILD), str(path)], stdout=log, stderr=log, timeout=120)
    assert done.returncode == CRASHED, (rig.tmp_path / "crash-child.log").read_text()
    grant = json.loads((rig.state.spark / "grant.json").read_text())["grant"]
    return grant, json.loads((rig.tmp_path / "crash.json").read_text())["children"]


def restart(rig: Rig) -> ServiceLock:
    """Take the service lock as a new service does: once everything of the old one is gone."""
    stop = threading.Event()
    timer = threading.Timer(30, stop.set)
    timer.start()
    try:
        lock = ServiceLock.take(rig.state, stop, every=0.05)
    finally:
        timer.cancel()
    assert lock is not None, "the old service's processes never let the lock go"
    rig.lock = lock
    return lock


def settle_then_serve(rig: Rig, grant: str) -> None:
    """The new service settles the recorded grant first, then serves a job under a new one."""
    lane = rig.lane()
    assert lane.phase == "settling"
    assert lane.settle(threading.Event())
    assert not rig.recorded()
    released = [call for call in rig.calls("release") if grant in call["args"]]
    assert released and json.loads(released[-1]["stdout"])["decision"] == "released"
    lane.ensure_worker(attempt("design"))
    reserves = [call for call in rig.calls("reserve") if call["parent"] == os.getpid()]
    assert grant not in reserves[0]["args"]
    assert rig.host.calls().index(released[-1]) < rig.host.calls().index(reserves[0])


@pytest.mark.parametrize(
    ("case", "when", "operation"),
    [
        (1, "before", "reserve"),
        (2, "after", "reserve"),
        (3, "before", "bind"),
        (4, "after", "bind"),
        (5, "before", "release"),
    ],
)
def test_a_crash_leaves_a_grant_the_next_service_settles_before_anything_else(rig: Rig, case, when, operation):
    if case == 5:
        rig.host.inject("bind", {"kind": "wait", "code": "gpu_in_use", "reason": "Foreign GPU compute processes"})
    grant, children = crash(rig, when, operation)
    lock = restart(rig)
    eventually(lambda: not any(alive(pid) for pid in children))  # Its worker, if any, is gone (and reaped by init).

    before = rig.host.calls()
    child_ops = [call["operation"] for call in before]
    if case == 1:
        assert child_ops == [] and rig.host.acquired == []
    else:
        assert rig.host.acquired[0]["grant"] == grant and len(rig.host.acquired) == 1
    if case == 3:
        assert child_ops == ["reserve"]
    assert bool(children) == (case in (3, 4))  # Only there was a worker left, behind its barrier.
    if case in (4, 5):
        assert child_ops == ["reserve", "bind"]
    if case == 4:
        assert rig.host.slot is not None and rig.host.slot["bound"] is True
    assert not any(event["event"] in ("imported", "opened") for event in rig.engine_events())  # Barrier never passed.

    settle_then_serve(rig, grant)
    assert lock.held


def test_an_old_worker_holding_the_lock_keeps_the_next_service_from_settling_or_starting(rig: Rig):
    lock = rig.take_lock()
    Grants(rig.state, lock, rig.host.cli(), boot_id=lambda: BOOT).record()
    old_worker = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=(lock.fileno(),), process_group=0
    )
    lock.close()
    rig.lock = None
    taken: list[ServiceLock | None] = []
    stop = threading.Event()
    waiting = threading.Thread(target=lambda: taken.append(ServiceLock.take(rig.state, stop, every=0.05)))
    waiting.start()
    try:
        time.sleep(0.5)
        assert taken == [] and rig.host.calls() == [] and rig.recorded()
        old_worker.kill()
        old_worker.wait()
        waiting.join(timeout=10)
    finally:
        stop.set()
        waiting.join()
    assert taken and taken[0] is not None
    rig.lock = taken[0]
    settle_then_serve(rig, json.loads((rig.state.spark / "grant.json").read_text())["grant"])


def test_after_a_reboot_the_recorded_grant_is_released_before_any_new_one(rig: Rig):
    grant, _ = crash(rig, "after", "reserve")
    rig.host.reboot()
    restart(rig)
    settle_then_serve(rig, grant)
    assert [entry["outcome"] for entry in rig.host.released] == ["returned"]
