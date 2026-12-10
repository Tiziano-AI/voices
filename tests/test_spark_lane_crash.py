"""Lane contract cases 1 to 7: a DGX Spark service dies at each point of a grant's life, and the next service, on the
same state folder and through its real start order, settles that grant before it listens, without ever adopting it
or signalling what it left, then serves a job under a new grant.

Case 3 also proves case 16: a worker whose pipe closes behind its barrier exits without importing its engines."""

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from spark_lane_rig import BOOT, Rig, alive, eventually
from spark_service_rig import Service, design, studio

from voices.spark.grant import Grants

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


def next_service_settles_then_serves(
    rig: Rig, grant: str, meanwhile: Callable[[Service], None] | None = None
) -> Service:
    """The next service gives the recorded grant back before it listens, then designs a voice under a new grant.
    ``meanwhile`` runs beside it, from its start."""
    at_listen: list[bool] = []
    jobs: list[dict[str, object]] = []

    def script(client: TestClient) -> None:
        at_listen.append(rig.recorded())
        jobs.append(design(client))

    service = Service(rig, studio(script))
    beside = None if meanwhile is None else threading.Thread(target=meanwhile, args=(service,))
    if beside is not None:
        beside.start()
    try:
        assert service.run() == 0
    finally:
        if beside is not None:
            beside.join()
    assert at_listen == [False]  # Nothing recorded once it listens: the old grant was settled first.
    assert service.stages.index("settling") < service.stages.index("serving")
    released = [call for call in rig.calls("release") if grant in call["args"]]
    assert released and json.loads(released[-1]["stdout"])["decision"] == "released"
    reserves = [call for call in rig.calls("reserve") if call["parent"] == os.getpid()]
    assert reserves and all(grant not in call["args"] for call in reserves)  # Never adopted.
    assert rig.host.calls().index(released[-1]) < rig.host.calls().index(reserves[0])
    assert jobs[0]["state"] == "done", jobs[0]
    return service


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

    next_service_settles_then_serves(rig, grant)
    eventually(lambda: not any(alive(pid) for pid in children))  # Its worker, if any, is gone (and reaped by init).


def test_an_old_worker_holding_the_lock_keeps_the_next_service_from_settling_or_starting(rig: Rig):
    lock = rig.take_lock()
    grant = Grants(rig.state, lock, rig.host.cli(), boot_id=lambda: BOOT).record().grant
    old_worker = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=(lock.fileno(),), process_group=0
    )
    lock.close()
    rig.lock = None
    while_waiting: list[tuple[list[str], list[str]]] = []

    def end_the_old_worker(service: Service) -> None:
        eventually(lambda: service.stages == ["waiting"])
        time.sleep(0.3)  # The lock is tried every 0.05 s meanwhile, and nothing else happens.
        while_waiting.append((list(service.stages), [call["operation"] for call in rig.host.calls()]))
        old_worker.kill()
        old_worker.wait()

    try:
        next_service_settles_then_serves(rig, grant, end_the_old_worker)
    finally:
        old_worker.kill()
        old_worker.wait()
    assert while_waiting == [(["waiting"], [])]  # Never signalled; no ask, release or worker while it lived.


def test_after_a_reboot_the_recorded_grant_is_released_before_any_new_one(rig: Rig):
    grant, _ = crash(rig, "after", "reserve")
    rig.host.reboot()
    next_service_settles_then_serves(rig, grant)
    assert [entry["outcome"] for entry in rig.host.released][0] == "returned"
