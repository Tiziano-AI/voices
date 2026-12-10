"""One whole cycle of the DGX Spark lane against the stand-in host's script run as the real ``python -B serve.py``
child: a wait, the same grant admitted, a bind, a load, a call and a warm second call, then a handover notice that
ends the worker and gets the GPU back. The host counts one acquisition, and every call came from this process."""

import os

from fakes import slot_host
from fakes.slot_host import WAIT_REASONS
from spark_lane_rig import Rig, alive, attempt, eventually

from voices.spark.worker_engine import WorkerEngine


def test_a_full_cycle_through_the_real_script_acquires_the_gpu_once(rig: Rig):
    rig.host.inject("reserve", slot_host.wait(*WAIT_REASONS["restoring"]))
    in_process: list[dict[str, object]] = []
    rig.host.after_call = in_process.append  # Runs only for calls answered inside this process.
    lane = rig.lane(cli=rig.host.cli(subprocess=True))
    engine, job = WorkerEngine(lane), attempt("design")

    lane.ensure_worker(job)
    first = lane.call(job, lambda: engine.design(text="One.", instruct="Warm.", language="English"))
    second = lane.call(job, lambda: engine.design(text="Two.", instruct="Warm.", language="English"))
    assert len(first.samples) == len(second.samples) == 2_400
    grant, worker = rig.grant(), rig.worker_pids()[0]

    rig.host.publish_notice(grant)
    eventually(lambda: lane.phase == "idle")

    calls = rig.calls()
    assert [call["operation"] for call in calls] == [
        "reserve", "reserve", "bind", "status", "status", "status", "release",
    ]  # fmt: skip
    assert in_process == [] and all(call["options"] == ["-B"] and call["parent"] == os.getpid() for call in calls)
    assert {call["args"][call["args"].index("--grant") + 1] for call in calls if "--grant" in call["args"]} == {grant}
    assert rig.host.acquired == [{"owner": "voices", "grant": grant, "at": rig.host.now}]
    # One release, accepted at once: the host refuses one while the bound worker lives.
    assert [entry["outcome"] for entry in rig.host.released] == ["returned"]
    assert not alive(worker) and not rig.recorded() and not rig.host.notice.exists()
    assert [event["event"] for event in rig.engine_events()].count("opened") == 1
