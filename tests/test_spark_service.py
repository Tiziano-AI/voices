"""The DGX Spark service's start order, its refusals and their exit status, how it stops, and what it tells systemd.

Each service runs its real start order on the living lane's rig: the made-up tree it must be alone in, the stand-in
host, a private state folder, stand-in worker children and scripted memory (``spark_service_rig.py``).
"""

import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from custody_lane_rig import LaneRig, alive, eventually
from fakes import slot_host
from fastapi.testclient import TestClient
from spark_service_rig import (
    DESIGN_ROW,
    Service,
    design,
    places,
    record_grant,
    service_rig,
    settle_after_the_stop,
    studio,
)
from studio_app import finished, submit

from voices.catalog import SPARK
from voices.checkpoints import snapshot_folder
from voices.domain.errors import EXIT_REFUSED, EXIT_RETRY, ServiceRefusedError, SparkStateUnavailableError
from voices.spark.custody.settle import Settled
from voices.spark.custody.systemd import take_notify
from voices.spark.engine_env import INSTALLING, RECEIPT, SITE_PACKAGES, InstallingMarker, shipped_lock
from voices.spark.grant import ServiceLock
from voices.spark.service import LISTENER_ENDED, SystemdStatus

HOST_WAITS = "The shared LLM is restoring."


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[LaneRig]:
    built = service_rig(tmp_path)
    yield built
    built.close()


def test_the_service_settles_an_old_grant_first_then_serves_and_only_then_tells_systemd_it_is_ready(rig: LaneRig):
    where, old = places(rig), record_grant(rig)
    rig.host.inject("release", slot_host.wait("host_changing", HOST_WAITS), slot_host.wait("gpu_in_use", HOST_WAITS))
    at_listen: list[tuple[list[str], list[str]]] = []
    jobs: list[dict[str, object]] = []

    def script(client: TestClient) -> None:
        at_listen.append(([call["operation"] for call in rig.host.calls()], list(rig.notified)))
        jobs.append(design(client))
        eventually(lambda: "WATCHDOG=1" in rig.notified)  # Its lane tells the watchdog it is alive.

    service = Service(rig, studio(script))
    assert service.run() == 0

    ((calls, notified),) = at_listen
    assert calls == ["reserve", "release", "release", "release"]  # The old grant, then two waits retried in turn.
    assert notified[:1] == ["READY=1"] and set(notified) <= {"READY=1", "WATCHDOG=1"}
    assert service.stages == ["settling", "starting", "serving", "stopping"]
    (job,) = jobs
    assert job["state"] == "done", job
    assert old not in rig.grants("reserve")[1:]  # Settled, never adopted.
    assert (where.library / "spark_voice").is_dir()
    # The stop ended nothing and gave nothing back: the unit's stop-time settle does.
    assert rig.recorded() is not None and alive(rig.spawned[-1])


@pytest.mark.parametrize(
    ("missing", "words"),
    [
        ("ffmpeg", "FFmpeg is not on this service's PATH"),
        ("engine", "The speech engine is not installed: "),
        ("unfinished engine", "is unfinished: an install stopped part way. `voices engine install --wheelhouse"),
        ("damaged engine", "does not match its lock: 1 locked package not installed (numpy=="),
        ("worker", "lacks the worker's file"),
        ("checkpoint", "The speech recognition checkpoint Qwen/Qwen3-ASR-1.7B-hf"),
        ("studio", "lacks the Studio's pages"),
    ],
)
def test_what_this_machine_lacks_is_refused_with_78_after_settling_and_before_any_listener(
    rig: LaneRig, missing, words
):
    record_grant(rig)
    where, changes = places(rig), {}
    if missing == "ffmpeg":
        changes["which"] = lambda _name: None
    elif missing == "engine":
        shutil.rmtree(where.engine)
    elif missing == "unfinished engine":
        (where.engine / RECEIPT).unlink()
        info = where.engine.stat()
        marker = InstallingMarker(shipped_lock().sha256, info.st_dev, info.st_ino)
        (where.engine / INSTALLING).write_bytes(marker.data())
    elif missing == "damaged engine":
        (numpy,) = (where.engine / SITE_PACKAGES).glob("numpy-*.dist-info")
        shutil.rmtree(numpy)
    elif missing == "worker":
        where = replace(where, worker_engines=where.hub.parent / "gone.py")
    elif missing == "checkpoint":
        (snapshot_folder(where.hub, SPARK.pins["asr"]) / "model-00002-of-00002.safetensors").unlink()  # Cut short.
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
    assert rig.calls() == ["reserve", "release"]


def test_a_start_that_is_not_the_units_main_process_alone_in_its_place_is_refused_before_the_lock(rig: LaneRig):
    record_grant(rig)
    rig.tree.cgroup("service", os.getpid(), 4100)  # A process beside it, as a terminal's `voices serve` would be.
    service = Service(rig, studio(lambda _client: None))

    with pytest.raises(ServiceRefusedError) as refused:
        service.run()

    assert refused.value.exit_code == EXIT_REFUSED
    assert "Start the service with `voices service start`" in str(refused.value)
    assert service.stages == ["settling", "refused"]
    assert rig.calls() == ["reserve"] and rig.recorded() is not None
    lock = ServiceLock.try_take(rig.state)  # Never taken.
    assert lock is not None
    lock.close()


@pytest.mark.parametrize("unsafe", ["mode", "link"])
def test_an_unsafe_state_folder_is_refused_with_78_and_never_repaired(rig: LaneRig, unsafe):
    spark = rig.state.spark
    if unsafe == "mode":
        rig.state.root.chmod(0o755)
    else:
        spark.rename(rig.state.root.parent / "elsewhere")
        spark.symlink_to(rig.state.root.parent / "elsewhere")
    service = Service(rig, studio(lambda _client: None))

    with pytest.raises(ServiceRefusedError) as refused:
        service.run()

    assert refused.value.exit_code == EXIT_REFUSED
    assert service.stages == ["settling", "refused"]
    assert rig.calls() == []
    if unsafe == "mode":
        assert stat.S_IMODE(rig.state.root.stat().st_mode) == 0o755
    else:
        assert spark.is_symlink()


def test_a_grant_record_that_does_not_read_whole_is_refused_with_78_and_kept(rig: LaneRig):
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


def test_a_start_while_a_process_of_an_earlier_one_holds_the_lock_exits_75_having_asked_the_host_nothing(
    rig: LaneRig,
):
    lock = ServiceLock.try_take(rig.state)
    assert lock is not None
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=(lock.fileno(),))
    lock.close()
    try:
        service = Service(rig, studio(lambda _client: None))
        with pytest.raises(SparkStateUnavailableError) as kept:
            service.run()
    finally:
        holder.kill()
        holder.wait()
    assert kept.value.exit_code == EXIT_RETRY == 75
    assert service.stages == ["settling", "stopping"] and rig.calls() == []


def test_a_save_it_cannot_finish_is_shown_while_it_serves_rather_than_refused(rig: LaneRig):
    record = places(rig).outputs / ".publications" / "job-7.0.json"
    record.parent.mkdir(parents=True)
    record.write_bytes(b"{not a record")
    seen: list[tuple[list[dict[str, str]], int]] = []

    def look(client: TestClient) -> None:
        shown = client.get("/api/service").json()["queue"]["problems"]
        seen.append((shown, client.get("/api/voices").status_code))

    assert Service(rig, studio(look)).run() == 0

    ((shown, voices),) = seen
    assert [problem["folder"] for problem in shown] == [str(record)] and voices == 200
    assert "the record of an unfinished save" in shown[0]["text"]
    assert record.read_bytes() == b"{not a record"


def test_a_listener_that_ends_by_itself_exits_otherwise_so_systemd_restarts_the_service(rig: LaneRig):
    service = Service(rig, lambda _app, _port, _stop, _serving, _stopping: False)

    status = service.run()

    assert status not in (0, EXIT_REFUSED)
    assert service.said[-1] == ("stopping", LISTENER_ENDED)


def test_a_stop_before_it_serves_exits_0_without_listening_or_asking_for_the_gpu(rig: LaneRig):
    listened: list[str] = []
    service = Service(rig, studio(lambda _client: None, listened))
    service.stop.set()

    assert service.run() == 0

    assert listened == [] and service.stages == ["settling", "starting", "stopping"]
    assert rig.calls() == [] and rig.notified == []


def running(client: TestClient, job: dict[str, object]) -> dict[str, object]:
    """Wait until the job's stage runs on the worker."""
    deadline = time.monotonic() + 30
    while job["state"] != "running":
        assert time.monotonic() < deadline, job
        job = client.get(f"/api/jobs/{job['id']}", params={"wait": 1, "revision": job["revision"]}).json()
    return job


def test_a_stop_mid_call_ends_nothing_itself_and_the_stop_time_settle_gives_the_gpu_back_for_the_next_start(
    rig: LaneRig,
):
    where = places(rig)
    rig.plan(call="hang")
    first: list[dict[str, object]] = []

    def stop_mid_call(app, port, stop, serving, stopping) -> bool:
        def script(client: TestClient) -> None:
            first.append(running(client, submit(client, "design", {"rows": [DESIGN_ROW]})))
            stopping()  # SIGTERM: the service admits nothing new and exits at once.
            time.sleep(0.2)
            assert rig.calls("release") == [] and alive(rig.spawned[-1])  # It ends and gives back nothing itself.
            os.kill(rig.spawned[-1], signal.SIGKILL)  # The process's end cuts the call: systemd kills what is left.

        return studio(script)(app, port, stop, serving, stopping)

    began = time.monotonic()
    assert Service(rig, stop_mid_call).run() == 0
    assert time.monotonic() - began < 20  # The design call under way was cut, not awaited.
    (job,) = first
    assert rig.recorded() is not None

    outcome = settle_after_the_stop(rig)  # systemd's ExecStopPost, once the service is gone.

    assert isinstance(outcome, Settled) and outcome.grant is not None and outcome.cleanup is None
    assert rig.calls("release") == ["release"] and not rig.recorded()
    stored = json.loads((where.jobs / str(job["id"]) / "job.json").read_text())
    assert stored["state"] == "queued" and stored["reason"]["code"] == "service_restarted"
    rig.plan()
    again: list[dict[str, object]] = []

    def finish(client: TestClient) -> None:
        again.append(finished(client, client.get(f"/api/jobs/{job['id']}").json(), timeout=30))

    assert Service(rig, studio(finish)).run() == 0
    assert again[0]["state"] == "done"
    assert (where.library / "spark_voice").is_dir()


def test_systemd_hears_each_stage_on_its_socket_and_no_child_inherits_the_socket():
    with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as systemd:
        address = os.path.join(folder, "notify")
        systemd.bind(address)
        environ = {"NOTIFY_SOCKET": address, "HOME": "/home/voices"}
        notify = take_notify(environ)
        assert environ == {"HOME": "/home/voices"}  # Taken before any helper or worker starts.
        SystemdStatus(notify)("settling", "Giving back the GPU.\nThe DGX host says: busy.")
        assert systemd.recv(4096) == b"STATUS=settling: Giving back the GPU. The DGX host says: busy."
        assert notify("READY=1") is True and systemd.recv(4096) == b"READY=1"
    assert take_notify({})("READY=1") is False
    SystemdStatus(take_notify({}))("serving", "Serving.")  # Outside a unit it only writes the journal line.
