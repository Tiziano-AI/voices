"""A DGX Spark service that crashes: it runs one lane over the stand-in host's real script, then dies at one point.

Run as ``python spark_lane_child.py <plan.json>``. The plan names the state, worker and hub folders, the host's
``serve.py``, and the crash: ``when`` (``before`` or ``after``) one ``gpu-slot`` operation (``reserve``, ``bind`` or
``release``) runs. At that point the process writes the ids of its living children to ``crash.json`` beside the plan
and ends with ``os._exit(9)``, as a SIGKILL would end it: nothing is released, reaped or cleaned up. A worker it
started is left behind its barrier, or wherever it was.
"""

import json
import os
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path

from spark_lane_rig import BOOT, SETTINGS, FakeMemory, attempt
from worker_child import FAKE_ENGINES

from voices.spark.grant import Grants, ServiceLock, SparkState
from voices.spark.handover import NoticeFile
from voices.spark.lane import SlotLane
from voices.spark.lane_setup import WorkerSetup
from voices.spark.slot_cli import CommandResult, SlotCli, run_command

CRASHED = 9


def main() -> None:
    plan_path = Path(sys.argv[1])
    plan = json.loads(plan_path.read_text())

    def crash() -> None:
        children = subprocess.run(["pgrep", "-P", str(os.getpid())], capture_output=True, text=True).stdout.split()
        (plan_path.parent / "crash.json").write_text(json.dumps({"children": [int(pid) for pid in children]}))
        os._exit(CRASHED)

    def run(argv: Sequence[str], timeout: float) -> CommandResult:
        words = list(argv)
        operation = "bind" if "--worker-pid" in words else words[words.index("gpu-slot") + 1]
        if operation == plan["operation"] and plan["when"] == "before":
            crash()
        result = run_command(argv, timeout)
        if operation == plan["operation"] and plan["when"] == "after":
            crash()
        return result

    state = SparkState(Path(plan["state"]))
    state.prepare()
    lock = ServiceLock.try_take(state)
    assert lock is not None
    cli = SlotCli(Path(plan["serve_py"]), Path(sys.executable), run=run)
    grants = Grants(state, lock, cli, boot_id=lambda: BOOT)
    setup = WorkerSetup(
        Path(sys.executable), Path(plan["root"]), Path(plan["hub"]), lock.fileno(), engines=FAKE_ENGINES, grace=0.3
    )
    notice = Path(plan["serve_py"]).parents[3] / "state/dgx/gpu-slot-handover.json"  # The stand-in host's.
    lane = SlotLane(cli, grants, setup, FakeMemory(), settings=SETTINGS, jitter=lambda low, _high: low,
                    notices=NoticeFile(notice))  # fmt: skip
    job = attempt("design")
    threading.Timer(60, lambda: job.cancel()()).start()  # Never wait forever, whatever the host says.
    lane.ensure_worker(job)
    os._exit(1)  # The plan's crash never came.


if __name__ == "__main__":
    main()
