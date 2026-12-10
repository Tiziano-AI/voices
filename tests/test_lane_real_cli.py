"""One whole cycle of the living DGX Spark lane against the stand-in host's script run as the real ``python -B
serve.py`` child: a wait, the same grant admitted, a bind, a load, a call and a warm second call, then a handover
notice that ends the worker and gets the GPU back. The host counts one acquisition, and every call came from this
process."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from custody_lane_rig import LaneRig, alive, attempt, eventually
from fakes import slot_host
from fakes.slot_host import WAIT_REASONS

from voices.spark.slot_cli import run_command
from voices.spark.worker_engine import WorkerEngine


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[LaneRig]:
    built = LaneRig(tmp_path)
    yield built
    built.close()


def test_a_full_cycle_through_the_real_script_acquires_the_gpu_once(rig: LaneRig):
    rig.host.inject("reserve", slot_host.wait(*WAIT_REASONS["restoring"]))
    in_process: list[dict[str, object]] = []
    rig.host.after_call = in_process.append  # Runs only for calls answered inside this process.
    lane = rig.lane(run=run_command)
    engine, job = WorkerEngine(lane), attempt("design")

    lane.ensure_worker(job)
    first = lane.call(job, lambda: engine.design(text="One.", instruct="Warm.", language="English"))
    second = lane.call(job, lambda: engine.design(text="Two.", instruct="Warm.", language="English"))
    assert len(first.samples) == len(second.samples) == 2_400
    recorded = rig.recorded()
    assert recorded is not None
    grant, (worker,) = recorded.grant, rig.spawned

    rig.host.publish_notice(grant)
    eventually(lambda: rig.recorded() is None)

    calls = rig.host.calls()
    operations = [call["operation"] for call in calls]
    assert (operations.count("reserve"), operations.count("bind"), operations.count("release")) == (2, 1, 1)
    assert in_process == [] and all(call["options"] == ["-B"] and call["parent"] == os.getpid() for call in calls)
    assert {call["args"][call["args"].index("--grant") + 1] for call in calls if "--grant" in call["args"]} == {grant}
    assert rig.host.acquired == [{"owner": "voices", "grant": grant, "at": rig.host.now}]
    # One release, accepted at once: the custodian proved the worker's cgroup empty first.
    assert [entry["outcome"] for entry in rig.host.released] == ["returned"]
    assert not alive(worker) and not rig.host.notice.exists()
    assert rig.requests(worker).count("open") == 1
