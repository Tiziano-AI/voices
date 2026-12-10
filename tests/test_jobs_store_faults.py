"""What the queue does while its store cannot record, and what it cannot read.

A full disk refuses a new job or an export in plain words, with a status and code a client acts on, and changes
nothing. A cancel the disk refuses is held: the job is cancelled at once and never asks for a worker or runs its
engine call while the process lives, the cancel is recorded before anything else runs once the disk has room, and a
restart before then forgets it. A kept job folder whose record cannot be read is named where people look, while the
rest of the work carries on.
"""

import shutil
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
from fakes.clock import FakeClock
from fakes.engine import FakeEngine
from fakes.filling_store import FULL, FillingStore, fill_disk
from fakes.lane import FakeLane
from helpers import seed_voice
from job_scenarios import RENDER, drain
from studio_app import finished, preview, studio_client, submit

from voices.domain.errors import JobStoreUnwritableError
from voices.jobs.kind import StageContext
from voices.jobs.runner import JobRunner
from voices.jobs.store import JobStore
from voices.store.output_store import list_output_artifacts

LINE = {"voice_ids": ["test_voice"], "text": "Say it once."}


def refused(jobs: Path) -> dict[str, str]:
    detail = (
        f"Voices cannot save its work in {jobs} ({FULL}), so nothing changed. "
        "Free some disk space or fix that folder, then try again."
    )
    return {"error_code": "JobStoreUnwritableError", "detail": detail}


@pytest.fixture
def library(tmp_path: Path) -> Path:
    seed_voice(tmp_path / "library", "test_voice")
    return tmp_path / "library"


def filling(tmp_path: Path, engine: FakeEngine, lane: FakeLane | None = None) -> tuple[JobRunner, FillingStore]:
    store = FillingStore(tmp_path / "jobs", room=10_000)
    context = StageContext(engine, tmp_path / "library", tmp_path / "outputs")
    return JobRunner(store, context, lane, FakeClock()), store


def until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def recorded(tmp_path: Path, job_id: str) -> tuple[str, bool]:
    """A job's state and cancel as its record on disk has them."""
    (job,) = [job for job in JobStore(tmp_path / "jobs").load().jobs if job.id == job_id]
    return job.state, job.cancel_requested


def test_a_submit_or_export_the_disk_refuses_answers_in_plain_words_and_changes_nothing(tmp_path, monkeypatch):
    seed_voice(tmp_path / "voices")
    full = threading.Event()
    fill_disk(monkeypatch, full)
    with studio_client(tmp_path) as client:
        clip = preview(client)
        full.set()
        submitted = client.post("/api/jobs/preview", json={"client_key": "later", "request": LINE})
        exported = client.post(f"/api/jobs/{clip['job_id']}/stages/{clip['stage']}/export")
        kept = client.get("/api/jobs").json()
        full.clear()
        accepted = client.post("/api/jobs/preview", json={"client_key": "later", "request": LINE})

    assert (submitted.status_code, submitted.json()) == (503, refused(tmp_path / "jobs"))
    assert (exported.status_code, exported.json()) == (503, refused(tmp_path / "jobs"))
    assert [view["id"] for view in kept] == [clip["job_id"]], "The refused submit queued nothing."
    assert kept[0]["stages"][0]["artifact"] is None, "The refused export recorded nothing."
    assert accepted.status_code == 202, "The same request is accepted once the disk has room."
    assert list_output_artifacts(tmp_path / "outputs", "test_voice") == []


def test_a_cancel_the_disk_refuses_is_held_so_the_job_never_runs_and_is_recorded_first_once_it_can(tmp_path, library):
    engine = FakeEngine()
    jobs, store = filling(tmp_path, engine)
    first = jobs.submit(RENDER, client_key="first")
    second = jobs.submit(RENDER.model_copy(update={"text": "Never said."}), client_key="second")
    store.fill()

    shown = jobs.cancel(second.id)
    assert (shown.state, shown.cancel_requested, jobs.held) == ("cancelled", True, {second.id})
    assert recorded(tmp_path, second.id) == ("queued", False), "Held in memory only."
    with pytest.raises(JobStoreUnwritableError):
        jobs.step()  # Nothing runs before the held cancel is recorded.
    assert engine.calls == []

    store.free()
    drain(jobs)
    assert jobs.held == frozenset()
    assert recorded(tmp_path, second.id) == ("cancelled", True)
    assert recorded(tmp_path, first.id) == ("done", False)
    assert [arguments["text"] for arguments in engine.arguments("speak")] == [RENDER.text]


def test_cancelling_the_running_job_on_a_full_disk_asks_for_no_worker_again_and_publishes_nothing(tmp_path, library):
    def fill_then_cancel(attempt) -> None:
        store.fill()
        jobs.cancel(attempt.job_id)

    lane = FakeLane(during_call=fill_then_cancel)
    engine = FakeEngine()
    jobs, store = filling(tmp_path, engine, lane)
    job = jobs.submit(RENDER, client_key="render")
    with pytest.raises(JobStoreUnwritableError):
        jobs.step()  # The cancelled job's engine call is refused, and the disk refuses to record its end.
    assert jobs.held == {job.id}

    store.free()
    drain(jobs)
    assert recorded(tmp_path, job.id) == ("cancelled", True)
    assert [event[0] for event in lane.events] == ["ensure", "call", "idle"], "No second worker or call."
    assert engine.arguments("speak") == [], "Cancelled before its engine call was permitted: none ran."
    assert list_output_artifacts(tmp_path / "outputs", "test_voice") == []
    assert sorted(path.name for path in (tmp_path / "jobs" / job.id).glob("stage-*")) == []


def test_a_cancel_held_as_the_queue_goes_idle_is_still_recorded_once_the_disk_has_room(tmp_path, library):
    class CancelOnIdle(FakeLane):
        """As the queue empties, a job arrives and is cancelled on a full disk before the queue sleeps."""

        def idle(self) -> None:
            super().idle()
            if not late:
                late.append(jobs.submit(RENDER.model_copy(update={"text": "Never said."}), client_key="late"))
                store.fill()
                jobs.cancel(late[0].id)

    late: list = []
    engine = FakeEngine()
    store = FillingStore(tmp_path / "jobs", room=10_000)
    context = StageContext(engine, tmp_path / "library", tmp_path / "outputs")
    jobs = JobRunner(store, context, CancelOnIdle(), FakeClock(), retry=0.01)
    jobs.submit(RENDER, client_key="first")
    jobs.start()
    try:
        until(
            lambda: jobs.stall is not None
        )  # It did not sleep on a cancel it holds: recording it found the disk full.
        store.free()
        until(lambda: jobs.held == frozenset())
    finally:
        jobs.close()

    assert recorded(tmp_path, late[0].id) == ("cancelled", True)
    assert [arguments["text"] for arguments in engine.arguments("speak")] == [RENDER.text]


@pytest.mark.parametrize("disk", ["has room again", "is still full"])
def test_a_take_left_by_a_pause_goes_once_the_cancel_of_its_job_is_recorded(tmp_path, library, disk):
    engine = FakeEngine()
    jobs, store = filling(tmp_path, engine)
    job = jobs.submit(RENDER, client_key="render")
    store.room = 1  # Room to record the stage running; recording its take's result finds the disk full.
    with pytest.raises(JobStoreUnwritableError):
        jobs.step()
    take = tmp_path / "jobs" / job.id / "stage-0.wav"
    assert take.exists()

    if disk == "has room again":
        store.free()
        assert jobs.cancel(job.id).state == "cancelled"
    else:
        assert jobs.cancel(job.id).state == "cancelled"
        assert take.exists(), "Kept until the cancel is recorded."
        store.free()
        drain(jobs)
    assert recorded(tmp_path, job.id) == ("cancelled", True)
    assert not take.exists()
    assert len(engine.arguments("speak")) == 1
    assert list_output_artifacts(tmp_path / "outputs", "test_voice") == []


def test_a_restart_before_a_held_cancel_is_recorded_forgets_it_and_the_job_waits_its_turn_again(tmp_path, library):
    jobs, store = filling(tmp_path, FakeEngine())
    job = jobs.submit(RENDER, client_key="render")
    store.fill()
    assert jobs.cancel(job.id).state == "cancelled"

    context = StageContext(FakeEngine(), tmp_path / "library", tmp_path / "outputs")
    again = JobRunner(JobStore(tmp_path / "jobs"), context, None, FakeClock())
    resumed = again.get(job.id)
    assert (resumed.state, resumed.cancel_requested, again.held) == ("queued", False, frozenset())
    assert resumed.reason is not None and resumed.reason.code == "service_restarted"


def test_a_cancel_while_the_queue_is_paused_shows_held_then_recorded_and_the_job_never_speaks(tmp_path, monkeypatch):
    monkeypatch.setattr("voices.edge.app.JobRunner", partial(JobRunner, retry=0.02))
    seed_voice(tmp_path / "voices")
    full, started, release = threading.Event(), threading.Event(), threading.Event()
    fill_disk(monkeypatch, full)

    def speak(**arguments):
        if arguments["text"] == "Speak while the disk fills." and not started.is_set():
            started.set()
            assert release.wait(10)
        return engine.audio()

    engine = FakeEngine(speak=speak)
    with studio_client(tmp_path, engine) as client:
        running = submit(client, "preview", {**LINE, "text": "Speak while the disk fills."})
        assert started.wait(10)
        behind = submit(client, "preview", {**LINE, "text": "Never said."})
        full.set()
        release.set()  # Recording the take finds the disk full: the queue pauses.
        until(lambda: client.get("/api/service").json()["queue"]["stalled"] is not None)
        held = client.post(f"/api/jobs/{behind['id']}/cancel")
        paused = client.get("/api/service").json()["queue"]
        full.clear()
        done = finished(client, running)
        cancelled = client.get(f"/api/jobs/{behind['id']}").json()
        resumed = client.get("/api/service").json()["queue"]

    assert held.status_code == 200, held.text
    assert (held.json()["state"], held.json()["cancel_held"]) == ("cancelled", True)
    assert paused["cancels_held"] == 1
    assert (cancelled["state"], cancelled["cancel_held"]) == ("cancelled", False)
    assert cancelled["revision"] > held.json()["revision"], "Recording the cancel showed as a change."
    assert (done["state"], resumed["cancels_held"], resumed["stalled"]) == ("done", 0, None)
    assert "Never said." not in [arguments["text"] for arguments in engine.arguments("speak")]


def test_an_unreadable_job_record_is_named_in_the_service_view_while_other_work_runs(tmp_path):
    seed_voice(tmp_path / "voices")
    with studio_client(tmp_path) as client:
        damaged = finished(client, submit(client, "preview", LINE, key="damaged"))
    folder = tmp_path / "jobs" / damaged["id"]
    (folder / "job.json").write_bytes(b"{not json")

    with studio_client(tmp_path) as client:
        (problem,) = client.get("/api/service").json()["queue"]["problems"]
        other = preview(client, text="Other work carries on.")
        shutil.rmtree(folder)
        after = client.get("/api/service").json()["queue"]["problems"]

    assert problem["folder"] == str(folder)
    assert problem["text"] == (
        f"Voices cannot read the job kept in {folder} (its job.json is not a whole job record), so it did not "
        "resume that job. Look at that folder, then remove it. Other work carries on."
    )
    assert other["job_id"] != damaged["id"]
    assert after == [], "Once its folder is removed the problem is gone."
