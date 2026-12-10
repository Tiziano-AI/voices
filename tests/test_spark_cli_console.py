"""The DGX Spark's commands through the real console entry point, where exit statuses and stdout are the contract:
a child Python made a DGX Spark (as ``test_spark_imports`` makes one) runs ``voices`` against a real service app on
the fakes served from this test. Ctrl-C cancels the command's job, says so and exits 130.
"""

import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fakes.lane import FakeLane
from helpers import seed_voice
from spark_client_rig import ServiceRig, as_spark

from voices.jobs.lane import Attempt, LaneInterruption

SPARK_CLIENT = """
import sys
from types import SimpleNamespace
from voices import home
home.sys = SimpleNamespace(platform="linux")
home.platform = SimpleNamespace(machine=lambda: "aarch64")
import voices
from voices.spark import places
places.PORT = int(sys.argv[1])
if sys.argv[2] != "-":
    voices.__version__ = sys.argv[2]
from voices.cli_entrypoint import main
sys.argv = ["voices", *sys.argv[3:]]
main()
"""
GPU_BUSY = "Waiting for the GPU, which ComfyUI is using. The DGX host says: busy"


def voices_on_spark(rig: ServiceRig, *arguments: str, version: str = "-") -> subprocess.Popen[str]:
    """Start ``voices`` as on this DGX Spark, its service the rig's, in a home of its own."""
    home = rig.tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {**os.environ, "HOME": str(home), "VOICES_LIBRARY": str(rig.library), "COLUMNS": "200"}
    command = [sys.executable, "-c", SPARK_CLIENT, str(rig.port), version, *arguments]
    return subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


@pytest.mark.parametrize(
    ("arguments", "version", "status", "code"),
    [
        (["--json", "list"], "-", 3, "service_not_running"),
        (["--json", "say", "Hello."], "-", 2, "device_unavailable"),
        (["--json", "record", "plan"], "-", 2, "device_unavailable"),
        (["--json", "show", "test_voice"], "9.9.9", 3, "service_version_mismatch"),
    ],
)
def test_the_console_exits_with_each_refusals_status_and_one_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str], version: str, status: int, code: str
):
    rig = ServiceRig(tmp_path)
    if code == "service_version_mismatch":
        as_spark(monkeypatch, rig)
        rig.start()
    try:
        out, err = voices_on_spark(rig, *arguments, version=version).communicate(timeout=60)
    finally:
        rig.stop()
    lines = out.splitlines()
    assert len(lines) == 1 and err == ""
    document = json.loads(lines[0])
    assert (document["error"]["code"], document["error"]["exit_code"]) == (code, status)


@pytest.mark.parametrize("json_mode", [True, False])
def test_ctrl_c_cancels_the_commands_job_says_so_and_exits_130(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, json_mode: bool
):
    lane, entered = FakeLane(), threading.Event()

    def held(attempt: Attempt) -> None:
        attempt.wait("slot_wait", GPU_BUSY, "ComfyUI")
        entered.set()
        if not attempt.cancelled.wait(timeout=30):
            raise AssertionError("the job was never cancelled")
        raise LaneInterruption("slot_wait", GPU_BUSY)

    lane.before_worker = held
    rig = ServiceRig(tmp_path, lane=lane)
    rig.start()
    seed_voice(rig.library)
    as_spark(monkeypatch, rig)  # This process's service says it serves a DGX Spark.
    try:
        child = voices_on_spark(rig, *(["--json"] if json_mode else []), "render", "test_voice", "Hello.")
        assert entered.wait(30), child.stderr.read() if child.poll() is not None and child.stderr else "not queued"
        child.send_signal(signal.SIGINT)
        out, err = child.communicate(timeout=60)
        kept = rig.kept_jobs()
    finally:
        rig.stop()

    assert child.returncode == 130, err
    assert len(kept) == 1 and kept[0]["state"] == "cancelled"
    job = kept[0]["id"]
    if json_mode:
        document = json.loads(out)
        assert (document["error"]["code"], document["error"]["exit_code"]) == ("job_cancelled", 130)
        assert document["error"]["message"] == f"Cancelled job {job}."
        assert err == ""
    else:
        assert out == ""
        assert GPU_BUSY in err and f"Cancelling job {job}." in err and f"Cancelled job {job}." in err
        assert "Traceback" not in err and "Aborted" not in err
