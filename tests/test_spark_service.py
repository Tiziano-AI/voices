"""The DGX Spark service's start order, its refusals and their exit status, how it stops, and what it tells systemd.

Each service runs its real start order on a lane rig: the stand-in host, a private state folder, real worker
children on the fake engines, scripted memory and the rig's clock (``spark_service_rig.py``).
"""

import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fakes import slot_host
from fastapi import FastAPI
from fastapi.testclient import TestClient
from spark_lane_rig import SETTINGS, Rig, eventually
from spark_service_rig import DESIGN_ROW, Service, design, places, record_grant, studio
from studio_app import finished, submit

from voices.catalog import SPARK
from voices.domain.errors import EXIT_REFUSED, ServiceControlError, ServiceRefusedError
from voices.spark.lane_setup import snapshot_folder
from voices.spark.service import LISTENER_ENDED, SystemdStatus, listen_on_loopback

HOST_WAITS = "The shared LLM is restoring."


def test_the_service_settles_an_old_grant_first_retrying_each_wait_in_process_and_only_then_listens(rig: Rig):
    old = record_grant(rig)
    rig.host.inject("release", slot_host.wait("host_changing", HOST_WAITS), slot_host.wait("gpu_in_use", HOST_WAITS))
    released: list[float] = []
    rig.on_call(lambda call: released.append(rig.clock.now()) if call["operation"] == "release" else None)
    at_listen: list[list[str]] = []
    jobs: list[dict[str, object]] = []

    def script(client: TestClient) -> None:
        at_listen.append([call["operation"] for call in rig.calls()])
        jobs.append(design(client))

    service = Service(rig, studio(script))
    assert service.run() == 0

    assert at_listen == [["release", "release", "release"]]  # Two waits retried in process, then released.
    assert service.stages[:4] == ["settling", "settling", "settling", "starting"]
    assert service.stages[4:] == ["serving", "stopping"]
    assert HOST_WAITS in service.said[1][1]
    every = SETTINGS.release_every  # Each wait was retried at the release cadence, not an exit.
    assert released[:3] == [released[0], released[0] + every, released[0] + 2 * every]
    (job,) = jobs
    assert job["state"] == "done", job
    assert [event["event"] for event in rig.engine_events()][:3] == ["imported", "opened", "load"]
    reserves = rig.calls("reserve")
    assert reserves and all(old not in call["args"] for call in reserves)  # Settled, never adopted.
    assert (Path(rig.tmp_path) / "library" / "spark_voice").is_dir()
    assert not rig.recorded()  # The quiet period let the worker go, and the grant went back.


@pytest.mark.parametrize(
    ("missing", "words"),
    [
        ("ffmpeg", "FFmpeg is not on this service's PATH"),
        ("engine", "The speech engine's environment is not installed"),
        ("worker", "lacks the worker's file"),
        ("checkpoint", "The speech recognition checkpoint Qwen/Qwen3-ASR-1.7B-hf"),
        ("studio", "lacks the Studio's pages"),
    ],
)
def test_what_this_machine_lacks_is_refused_with_78_after_settling_and_before_any_listener(rig: Rig, missing, words):
    record_grant(rig)
    where, changes = places(rig), {}
    if missing == "ffmpeg":
        changes["which"] = lambda _name: None
    elif missing == "engine":
        (where.engine / "bin" / "python").unlink()
    elif missing == "worker":
        where = replace(where, worker_engines=rig.tmp_path / "gone.py")
    elif missing == "checkpoint":
        (snapshot_folder(rig.hub, SPARK.pins["asr"]) / "config.json").unlink()
    else:
        (where.web_dist / "index.html").unlink()
    listened: list[str] = []
    service = Service(rig, studio(lambda _client: None, listened))

    with pytest.raises(ServiceRefusedError) as refused:
        service.run(where=where, **changes)

    assert refused.value.exit_code == EXIT_REFUSED == 78
    assert words in str(refused.value)
    assert listened == []
    assert service.stages == ["settling", "starting", "refused"]
    assert not rig.recorded()  # The grant went back before the check refused.
    assert [call["operation"] for call in rig.calls()] == ["release"]


@pytest.mark.parametrize("unsafe", ["mode", "link"])
def test_an_unsafe_state_folder_is_refused_with_78_and_never_repaired(rig: Rig, unsafe):
    spark = rig.state.spark
    if unsafe == "mode":
        rig.state.root.chmod(0o755)
    else:
        spark.rename(rig.tmp_path / "elsewhere")
        spark.symlink_to(rig.tmp_path / "elsewhere")
    service = Service(rig, studio(lambda _client: None))

    with pytest.raises(ServiceRefusedError) as refused:
        service.run()

    assert refused.value.exit_code == EXIT_REFUSED
    assert service.stages == ["refused"]
    assert rig.calls() == []
    if unsafe == "mode":
        assert stat.S_IMODE(rig.state.root.stat().st_mode) == 0o755
    else:
        assert spark.is_symlink()


def test_a_grant_record_that_does_not_read_whole_is_refused_with_78_and_kept(rig: Rig):
    record = rig.state.spark / "grant.json"
    record.write_text('{"schema": 1, "grant": ')
    record.chmod(0o600)
    service = Service(rig, studio(lambda _client: None))

    with pytest.raises(ServiceRefusedError) as refused:
        service.run()

    assert refused.value.exit_code == EXIT_REFUSED
    assert "does not read whole" in str(refused.value)
    assert record.read_text() == '{"schema": 1, "grant": '
    assert rig.calls() == []


def test_a_listener_that_ends_by_itself_exits_otherwise_so_systemd_restarts_the_service(rig: Rig):
    service = Service(rig, lambda _app, _port, _stop, _stopping: False)

    status = service.run()

    assert status not in (0, EXIT_REFUSED)
    assert service.said[-1] == ("stopping", LISTENER_ENDED)


def test_a_port_already_taken_is_a_failure_systemd_retries_not_a_refusal():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        with pytest.raises(ServiceControlError) as failed:
            listen_on_loopback(FastAPI(), port, threading.Event(), lambda: None)
    assert failed.value.exit_code not in (0, EXIT_REFUSED)
    assert f"127.0.0.1:{port}" in str(failed.value)


def test_the_loopback_listener_serves_until_stopped_and_lets_the_runner_stop_first():
    app = FastAPI()
    order: list[str] = []

    @app.get("/ping")
    def ping() -> dict[str, str]:
        return {"pong": "yes"}

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    stop, outcome = threading.Event(), []
    thread = threading.Thread(
        target=lambda: outcome.append(listen_on_loopback(app, port, stop, lambda: order.append("runner")))
    )
    thread.start()
    deadline = time.monotonic() + 10
    with httpx.Client(trust_env=False) as client:
        while True:
            try:
                reply = client.get(f"http://127.0.0.1:{port}/ping").json()
                break
            except httpx.TransportError:
                assert time.monotonic() < deadline, "the listener never answered"
                time.sleep(0.05)
    stop.set()
    thread.join(20)

    assert reply == {"pong": "yes"}
    assert outcome == [True] and order == ["runner"]
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


def test_a_stop_while_it_settles_exits_0_without_listening_and_keeps_the_grant(rig: Rig):
    record_grant(rig)
    rig.host.inject("release", *[slot_host.wait("gpu_in_use", HOST_WAITS)] * 50)
    listened: list[str] = []
    service = Service(rig, studio(lambda _client: None, listened))
    rig.clock.real.add("voices-service")  # Its settle cadence waits in real time, so a stop ends it.
    service.start()
    eventually(lambda: service.stages.count("settling") >= 2)

    service.stop.set()

    assert service.join() == 0
    assert listened == [] and rig.recorded()
    assert "starting" not in service.stages


def test_a_stop_while_an_earlier_worker_holds_the_lock_exits_0_having_asked_the_host_nothing(rig: Rig):
    lock = rig.take_lock()
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=(lock.fileno(),))
    lock.close()
    rig.lock = None
    try:
        service = Service(rig, studio(lambda _client: None))
        service.start()
        eventually(lambda: service.stages == ["waiting"])
        time.sleep(0.2)
        service.stop.set()
        assert service.join() == 0
    finally:
        holder.kill()
        holder.wait()
    assert rig.calls() == []


def running(client: TestClient, job: dict[str, object]) -> dict[str, object]:
    """Wait until the job's stage runs on the worker."""
    deadline = time.monotonic() + 30
    while job["state"] != "running":
        assert time.monotonic() < deadline, job
        job = client.get(f"/api/jobs/{job['id']}", params={"wait": 1, "revision": job["revision"]}).json()
    return job


def test_a_stop_puts_the_running_job_back_in_the_queue_and_the_next_start_runs_it(rig: Rig):
    places(rig)
    rig.plan(faults={"design": {"sleep": 60}})
    first: list[dict[str, object]] = []

    def stop_mid_call(client: TestClient) -> None:
        first.append(running(client, submit(client, "design", {"rows": [DESIGN_ROW]})))

    began = time.monotonic()
    assert Service(rig, studio(stop_mid_call)).run() == 0
    assert time.monotonic() - began < 20  # The design call under way was ended, not awaited.
    (job,) = first
    stored = json.loads((places(rig).jobs / str(job["id"]) / "job.json").read_text())
    assert stored["state"] == "queued" and stored["reason"]["code"] == "service_restarted"
    assert not rig.recorded()  # The worker was ended and the grant given back on the way out.

    rig.plan()
    again: list[dict[str, object]] = []
    assert (
        Service(
            rig,
            studio(
                lambda client: again.append(finished(client, client.get(f"/api/jobs/{job['id']}").json(), timeout=30))
            ),
        ).run()
        == 0
    )
    assert again[0]["state"] == "done"
    assert (rig.tmp_path / "library" / "spark_voice").is_dir()


def test_a_worker_systemd_ends_with_sigterm_puts_its_job_back_rather_than_failing_it(rig: Rig):
    places(rig)
    rig.plan(faults={"design": {"sleep": 60}})
    ended: list[dict[str, object]] = []

    def terminate_mid_call(client: TestClient) -> None:
        job = running(client, submit(client, "design", {"rows": [DESIGN_ROW]}))
        rig.plan()  # The next worker designs at once.
        os.kill(rig.worker_pids()[-1], signal.SIGTERM)  # What a stop of the unit sends every process in it.
        ended.append(finished(client, job, timeout=30))

    assert Service(rig, studio(terminate_mid_call)).run() == 0
    assert ended[0]["state"] == "done", ended[0]
    assert len(rig.worker_pids()) == 2


def test_systemd_hears_each_stage_on_its_socket_and_no_child_inherits_the_socket():
    with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as systemd:
        address = os.path.join(folder, "notify")
        systemd.bind(address)
        environ = {"NOTIFY_SOCKET": address, "HOME": "/home/voices"}
        say = SystemdStatus.take(environ)
        say("settling", "Giving back the GPU.\nThe DGX host says: busy.")
        assert systemd.recv(4096) == b"STATUS=settling: Giving back the GPU. The DGX host says: busy."
    assert environ == {"HOME": "/home/voices"}
    SystemdStatus.take({})("serving", "Serving.")  # Outside a unit it only writes the journal line.
