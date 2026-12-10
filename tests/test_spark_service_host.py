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
from datetime import UTC, datetime

from fakes import fake_gpu_slot
from fastapi.testclient import TestClient
from spark_lane_rig import BOOT, Rig, alive, eventually
from spark_service_rig import Service, design, record_grant, studio

from voices.spark.grant import new_grant
from voices.spark.slot_cli import run_command


def test_34_a_host_before_revision_3_fails_jobs_with_its_words_and_keeps_the_grant_it_cannot_settle(rig: Rig):
    rig.host.change(revision=2)
    jobs: list[dict[str, object]] = []
    service = Service(rig, studio(lambda client: jobs.append(design(client))))

    assert service.run() == 0

    (job,) = jobs
    assert job["state"] == "failed"
    assert fake_gpu_slot.OLDER_HOST in json.dumps(job)
    assert rig.recorded()  # Its release cannot be confirmed by this host, so the record stays for an operator.
    assert rig.engine_events() == []  # No worker was ever started.


def test_34_a_grant_recorded_before_a_host_went_back_to_revision_2_keeps_the_service_settling_never_listening(
    rig: Rig,
):
    record_grant(rig)
    rig.host.change(revision=2)
    listened: list[str] = []
    service = Service(rig, studio(lambda _client: None, listened))
    rig.clock.real.add("voices-service")  # Its release cadence waits in real time, so the stop ends it.
    service.start()
    eventually(lambda: service.stages.count("settling") >= 2)

    service.stop.set()

    assert service.join() == 0
    assert listened == [] and rig.recorded()
    assert fake_gpu_slot.OLDER_HOST in service.said[1][1]  # Each try says why, in the host's words.
    assert {call["operation"] for call in rig.calls()} == {"release"}


def test_35_nothing_is_kept_beside_spark_and_both_folders_stay_private(rig: Rig):
    jobs: list[dict[str, object]] = []
    assert Service(rig, studio(lambda client: jobs.append(design(client)))).run() == 0

    assert jobs[0]["state"] == "done"
    root = rig.state.root
    assert os.listdir(root) == ["spark"]  # Never `compute/`, which the host's legacy check reads.
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "spark").stat().st_mode) == 0o700
    assert sorted(os.listdir(root / "spark")) == ["jobs", "model.lock", "worker"]


def test_36_the_host_command_runs_with_no_shell_and_the_worker_is_the_services_own_child(rig: Rig):
    lineage: list[tuple[int, int]] = []

    def script(client: TestClient) -> None:
        job = design(client)
        assert job["state"] == "done", job
        (worker,) = rig.worker_pids()
        lineage.append((worker, os.getpid()))

    assert Service(rig, studio(script)).run(run=run_command) == 0

    calls = rig.calls()
    assert [call["operation"] for call in calls][:2] == ["reserve", "bind"]
    for call in calls:  # The host's own check: `python3 -B serve.py`, called by the service itself, no shell.
        assert call["options"] == ["-B"] and call["parent"] == os.getpid() and call["args"][0] == "gpu-slot"
    bind = next(call for call in calls if call["operation"] == "bind")
    assert json.loads(bind["stdout"])["decision"] == "admit"  # The host verified a direct child leading its group.
    (worker, service) = lineage[0]
    assert str(worker) in bind["args"] and str(service) in bind["args"]


def test_37_the_process_an_old_record_names_is_never_signalled(rig: Rig):
    log = rig.tmp_path / "signals.log"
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
