"""Lane contract cases 34 to 37, through the DGX Spark service's real start order: a host from before revision 3,
the state folder the host's legacy check reads, how the service runs the host's command and its worker, and the
processes an earlier service left, which it never signals."""

import json
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from custody_lane_rig import LaneRig, alive
from custody_tree import BOOT
from fakes import fake_gpu_slot
from fastapi.testclient import TestClient
from spark_service_rig import Service, design, record_grant, service_rig, studio

from voices.domain.errors import EXIT_RETRY, SparkStateUnavailableError
from voices.spark.grant import new_grant
from voices.spark.slot_cli import run_command


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[LaneRig]:
    built = service_rig(tmp_path)
    yield built
    built.close()


def test_34_a_host_before_revision_3_fails_jobs_with_its_words_and_keeps_the_grant_it_cannot_settle(rig: LaneRig):
    rig.host.change(revision=2)
    jobs: list[dict[str, object]] = []
    service = Service(rig, studio(lambda client: jobs.append(design(client))))

    assert service.run() == 0

    (job,) = jobs
    assert job["state"] == "failed"
    assert fake_gpu_slot.OLDER_HOST in json.dumps(job)
    assert rig.recorded()  # Its release cannot be confirmed by this host, so the record stays for an operator.
    assert rig.spawned == []  # No worker was ever started.


def test_34_a_grant_recorded_before_a_host_went_back_to_revision_2_is_kept_and_the_start_exits_75_never_listening(
    rig: LaneRig,
):
    record_grant(rig)
    rig.host.change(revision=2)
    listened: list[str] = []
    service = Service(rig, studio(lambda _client: None, listened))

    with pytest.raises(SparkStateUnavailableError) as kept:
        service.run(settle_within=6.0)  # Room for one ask of the host and its answer.

    assert kept.value.exit_code == EXIT_RETRY
    assert listened == [] and rig.recorded()
    assert service.stages == ["settling", "stopping"]
    assert fake_gpu_slot.OLDER_HOST in service.said[-1][1]  # It says why, in the host's words.
    assert rig.calls("release") == ["release"] and set(rig.calls()[1:]) <= {"release", "status"}


def test_35_nothing_is_kept_beside_spark_and_both_folders_stay_private(rig: LaneRig):
    jobs: list[dict[str, object]] = []
    assert Service(rig, studio(lambda client: jobs.append(design(client)))).run() == 0

    assert jobs[0]["state"] == "done"
    root = rig.state.root
    assert os.listdir(root) == ["spark"]  # Never `compute/`, which the host's legacy check reads.
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "spark").stat().st_mode) == 0o700
    assert sorted(os.listdir(root / "spark")) == ["grant.json", "jobs", "model.lock", "worker"]


def test_36_the_host_command_runs_with_no_shell_and_the_worker_is_the_services_own_child(rig: LaneRig):
    lineage: list[tuple[int, int]] = []

    def script(client: TestClient) -> None:
        job = design(client)
        assert job["state"] == "done", job
        (worker,) = rig.spawned
        lineage.append((worker, os.getpid()))

    assert Service(rig, studio(script)).run(run=run_command) == 0

    calls = rig.host.calls()
    operations = [call["operation"] for call in calls]
    assert operations.index("reserve") < operations.index("bind")
    for call in calls:  # The host's own check: `python3 -B serve.py`, called by the service itself, no shell.
        assert call["options"] == ["-B"] and call["parent"] == os.getpid() and call["args"][0] == "gpu-slot"
    bind = next(call for call in calls if call["operation"] == "bind")
    assert json.loads(bind["stdout"])["decision"] == "admit"  # The host verified a direct child leading its group.
    (worker, service) = lineage[0]
    assert str(worker) in bind["args"] and str(service) in bind["args"]


def test_37_the_process_an_old_record_names_is_never_signalled(rig: LaneRig):
    log = rig.plan_path.parent / "signals.log"
    catcher = (
        "import signal, sys, time\n"
        "def caught(number, _frame):\n"
        f"    open({str(log)!r}, 'a').write(f'{{number}}\\n')\n"
        "for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGUSR1, signal.SIGUSR2):\n"
        "    signal.signal(number, caught)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    old = subprocess.Popen([sys.executable, "-c", catcher], stdout=subprocess.PIPE, process_group=0)
    try:
        assert old.stdout is not None and old.stdout.readline() == b"ready\n"
        record = {"schema": 1, "grant": new_grant(), "recorded_at": datetime.now(UTC).isoformat(),
                  "boot_id": BOOT, "service_pid": old.pid}  # fmt: skip
        written = rig.state.spark / "grant.json"
        written.write_text(json.dumps(record) + "\n")
        written.chmod(0o600)
        jobs: list[dict[str, object]] = []

        assert Service(rig, studio(lambda client: jobs.append(design(client)))).run() == 0

        assert jobs[0]["state"] == "done"
        time.sleep(0.2)
        assert alive(old.pid) and old.poll() is None
        assert not log.exists()  # Neither the process nor its group heard anything.
    finally:
        old.send_signal(signal.SIGKILL)
        old.wait()
