"""How a DGX Spark command waits for its job: why it waits goes to a person on stderr and never into a script's
document, a lost connection is asked again under the same client key and never queues a second job, a restarted
service runs the job again and the command follows it there; ``voices jobs`` reads, waits for and cancels a job of
the service or of a Mac's Studio.
"""

import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes.lane import FakeLane
from helpers import seed_voice
from spark_client_rig import ServiceRig, as_mac, as_spark, invoke

from voices import cli_spark
from voices.jobs.lane import Attempt, LaneInterruption
from voices.jobs.model import RESTARTED_TEXT
from voices.spark import follow, remote
from voices.spark.client import ServiceClient

GPU_BUSY = "Waiting for the GPU, which ComfyUI is using. The DGX host says: busy"


def held_until_cancelled(lane: FakeLane, entered: threading.Event) -> None:
    """Hold each job in the lane, as one waiting for the GPU, until it is cancelled; the lane ends it then."""

    def hold(attempt: Attempt) -> None:
        attempt.wait("slot_wait", GPU_BUSY, "ComfyUI")
        entered.set()
        if not attempt.cancelled.wait(timeout=20):
            raise AssertionError("the job was never cancelled")
        raise LaneInterruption("slot_wait", GPU_BUSY)

    lane.before_worker = hold


def submitted(rig: ServiceRig, key: str = "held-render") -> dict[str, Any]:
    """Queue a render as another client would, and return its view."""
    request = {"client_key": key, "request": {"kind": "render", "voice_id": "test_voice", "text": "Hello."}}
    with httpx.Client(base_url=f"http://127.0.0.1:{rig.port}", trust_env=False, timeout=10) as client:
        response = client.post("/api/jobs/render", json=request)
    assert response.status_code == 202, response.text
    return response.json()


def test_a_person_is_told_why_the_job_waits_on_stderr_and_a_script_gets_only_its_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    lane, told = FakeLane(), threading.Event()

    def busy_gpu(attempt: Attempt) -> None:
        attempt.wait("slot_wait", GPU_BUSY, "ComfyUI")
        told.wait(timeout=10)  # Goes on once a person was told; by the script's turn, they were.

    lane.before_worker = busy_gpu
    rig = ServiceRig(tmp_path, lane=lane)
    rig.start()
    seed_voice(rig.library)
    as_spark(monkeypatch, rig)
    tell = cli_spark.progress

    def spied(line: str) -> None:
        tell(line)
        if line == GPU_BUSY:
            told.set()

    monkeypatch.setattr(cli_spark, "progress", spied)
    try:
        person = invoke("render", "test_voice", "Hello.", json_mode=False)
        script = invoke("render", "test_voice", "Hello again.")
    finally:
        rig.stop()

    assert person[0] == 0 and person[1].startswith("Output: ") and GPU_BUSY not in person[1]
    assert GPU_BUSY in person[2].splitlines()
    assert script[0] == 0 and set(script[1]) == {"artifact", "paths"} and script[2] == ""


class Dropping(httpx.BaseTransport):
    """Reach the real service, but lose the answer to the first ``drops`` requests each matching rule names."""

    def __init__(self, drops: dict[tuple[str, str], int]) -> None:
        self.inner = httpx.HTTPTransport()
        self.drops = dict(drops)
        self.seen: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.handle_request(request)
        self.seen.append(f"{request.method} {request.url.path}")
        for (method, prefix), left in self.drops.items():
            if left and request.method == method and request.url.path.startswith(prefix):
                self.drops[(method, prefix)] = left - 1
                response.read()
                response.close()
                raise httpx.ReadError("The connection was lost before the answer came.", request=request)
        return response


def test_a_lost_answer_is_asked_again_under_the_same_key_and_never_queues_a_second_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    rig = ServiceRig(tmp_path)
    rig.start()
    seed_voice(rig.library)
    as_spark(monkeypatch, rig)
    transport = Dropping({("POST", "/api/jobs/render"): 2, ("GET", "/api/jobs/"): 1})
    monkeypatch.setattr(remote, "ServiceClient", lambda: ServiceClient(transport=transport))
    monkeypatch.setattr(follow, "RECONNECT_PAUSE", 0.01)
    try:
        status, out, err = invoke("render", "test_voice", "Hello.", json_mode=False)
        kept = rig.kept_jobs()
    finally:
        rig.stop()

    assert status == 0 and out.startswith("Output: ")
    assert transport.seen.count("POST /api/jobs/render") == 3  # Sent three times under one key ...
    assert len(kept) == 1 and kept[0]["state"] == "done"  # ... it made one job, which spoke once.
    assert [call.operation for call in rig.engine.calls] == ["speak"]
    assert "did not answer" in err and "Trying again" in err and "answers again" in err


def test_a_restarted_service_runs_the_job_again_and_the_command_follows_it_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The lane ends the job's attempt as the service stops, as a restart does; the next service recovers it from
    the same job folder and runs it. The command waits through the gap and follows the same job to its end."""
    lane, entered = FakeLane(), threading.Event()

    def until_stopped(_attempt: Attempt) -> None:
        entered.set()
        deadline = time.monotonic() + 20
        while not lane.stopped and time.monotonic() < deadline:
            time.sleep(0.01)
        raise LaneInterruption("service_restarted", RESTARTED_TEXT)

    lane.before_worker = until_stopped
    rig = ServiceRig(tmp_path, lane=lane)
    rig.start()
    as_spark(monkeypatch, rig)
    monkeypatch.setattr(follow, "RECONNECT_PAUSE", 0.05)
    outcome: list[tuple[int, Any, str]] = []
    command = threading.Thread(
        target=lambda: outcome.append(invoke("design", "--id", "calm", "--instruct", "Calm.", "--text", "Hi.")),
        daemon=True,
    )
    command.start()
    try:
        assert entered.wait(20)
        rig.restart()
        command.join(60)
        kept = rig.kept_jobs()
    finally:
        rig.stop()

    status, doc, err = outcome[0]
    assert status == 0 and doc["voice"]["id"] == "calm" and err == ""
    assert len(kept) == 1 and kept[0]["state"] == "done"  # Followed again, never sent again.
    assert [call.operation for call in rig.engine.calls] == ["design"]
    assert (rig.library / "calm" / "voice.json").is_file()


def test_jobs_show_wait_and_cancel_a_job_of_the_spark_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    lane, entered = FakeLane(), threading.Event()
    held_until_cancelled(lane, entered)
    rig = ServiceRig(tmp_path, lane=lane)
    rig.start()
    seed_voice(rig.library)
    as_spark(monkeypatch, rig)
    try:
        job = submitted(rig)["id"]
        assert entered.wait(20)
        shown = invoke("jobs", "show", job)
        shown_to_a_person = invoke("jobs", "show", job, json_mode=False)
        cancelled = invoke("jobs", "cancel", job, json_mode=False)
        waited = invoke("jobs", "wait", job)
        again = invoke("jobs", "cancel", job, json_mode=False)
        unknown = invoke("jobs", "show", "0" * 32)
        not_an_id = invoke("jobs", "wait", "../voices")
    finally:
        rig.stop()

    assert shown[0] == 0 and shown[1]["id"] == job and shown[1]["state"] == "queued"
    assert shown[1]["reason"]["text"] == GPU_BUSY
    assert GPU_BUSY in shown_to_a_person[1]
    assert cancelled[0] == 0 and job in cancelled[1]
    assert waited[0] == 0 and waited[1]["state"] == "cancelled"
    assert again[0] == 0 and f"Cancelled job {job}." in again[1]
    assert (unknown[0], unknown[1]["error"]["code"]) == (3, "job_not_found")
    assert (not_an_id[0], not_an_id[1]["error"]["code"]) == (2, "invalid_input")


def test_jobs_show_and_wait_a_job_of_a_macs_studio_on_its_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    as_mac(monkeypatch)
    rig = ServiceRig(tmp_path, mac=True)
    rig.start()
    seed_voice(rig.library)
    try:
        job = submitted(rig)["id"]
        waited = invoke("jobs", "wait", job, "--port", str(rig.port))
        shown = invoke("jobs", "show", job, "--port", str(rig.port), json_mode=False)
        elsewhere = invoke("jobs", "show", job, "--port", str(rig.port + 1 if rig.port < 65535 else rig.port - 1))
    finally:
        rig.stop()

    assert waited[0] == 0 and waited[1]["state"] == "done" and waited[1]["kind"] == "render"
    assert shown[0] == 0 and "done" in shown[1]
    assert (elsewhere[0], elsewhere[1]["error"]["code"]) == (3, "service_not_running")
    assert "`voices ui`" in elsewhere[1]["error"]["message"]
