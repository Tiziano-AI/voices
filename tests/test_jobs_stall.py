"""A queue whose store cannot record its progress pauses, says why, and carries on by itself once it can.

A full disk is the store refusing record writes (ENOSPC) until the test frees it. The queue must lose no job, run no
published stage again and publish nothing twice, and every job that waits must show why, in the runner, in its view
and in the Studio's service view.
"""

import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from fakes.clock import START, FakeClock
from fakes.engine import FakeEngine
from fakes.filling_store import FULL, FillingStore, TakeRefusingStore, fill_disk
from fakes.lane import FakeLane, interrupted_once
from fastapi.testclient import TestClient
from helpers import seed_voice
from job_scenarios import RENDER, drain
from studio_app import BASE_URL, finished, studio_app, submit

from voices.domain.errors import JobStoreUnwritableError
from voices.jobs.kind import StageContext
from voices.jobs.lane import Attempt
from voices.jobs.runner import JobRunner
from voices.store.output_store import list_output_artifacts


def until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


@pytest.fixture
def library(tmp_path: Path) -> Path:
    seed_voice(tmp_path / "library", "test_voice")
    return tmp_path / "library"


def filling_runner(tmp_path: Path, engine: FakeEngine, room: int, lane: FakeLane | None = None):
    store = FillingStore(tmp_path / "jobs", room)
    clock = FakeClock()
    context = StageContext(engine, tmp_path / "library", tmp_path / "outputs")
    return JobRunner(store, context, lane, clock, retry=0.01), store, clock


def test_a_store_full_after_publishing_pauses_the_queue_then_it_records_that_one_publication(tmp_path, library):
    lane = FakeLane()
    engine = FakeEngine()
    # Saves: the stage running (1), publishing (2); the third, recording it done, finds the disk full.
    jobs, store, clock = filling_runner(tmp_path, engine, room=2, lane=lane)
    job = jobs.submit(RENDER, client_key="render")
    jobs.start()
    try:
        until(lambda: jobs.stall is not None)
        stall = jobs.stall
        assert stall is not None and stall.since == START
        assert f"Voices cannot save its work in {tmp_path / 'jobs'} ({FULL})" in stall.text
        assert "Free some disk space or fix that folder, and it carries on by itself." in stall.text
        assert jobs.get(job.id).state == "publishing"
        assert lane.named("idle") == [("idle",)], "A paused queue lets the lane's worker go."
        refused = store.refused
        clock.advance(30)
        until(lambda: store.refused > refused + 1)
        assert jobs.stall is not None and jobs.stall.since == START, "Still paused since it began."

        store.free()
        assert jobs.wait(job.id, 10).state == "done"
        until(lambda: jobs.stall is None)
    finally:
        jobs.close()

    assert len(engine.arguments("speak")) == 1
    assert len(list_output_artifacts(tmp_path / "outputs", "test_voice")) == 1
    assert [event[0] for event in lane.events] == ["ensure", "call", "idle", "idle"]
    assert lane.stopped, "Closing the runner tells the lane its service stops."


def test_a_store_full_before_the_engine_call_runs_nothing_until_it_records_then_runs_the_stage_once(tmp_path, library):
    engine = FakeEngine()
    jobs, store, _clock = filling_runner(tmp_path, engine, room=0)
    job = jobs.submit(RENDER, client_key="render")
    jobs.start()
    try:
        until(lambda: store.refused >= 3)
        assert jobs.stall is not None
        assert engine.calls == [], "No engine call while the store cannot record."
        assert jobs.get(job.id).state == "queued"
        store.free()
        assert jobs.wait(job.id, 10).state == "done"
    finally:
        jobs.close()

    assert len(engine.arguments("speak")) == 1
    assert len(list_output_artifacts(tmp_path / "outputs", "test_voice")) == 1


def test_a_take_the_disk_refuses_pauses_the_queue_and_is_stored_once_it_can_without_speaking_again(tmp_path, library):
    lane = FakeLane()
    engine = FakeEngine()
    store = TakeRefusingStore(tmp_path / "jobs")
    context = StageContext(engine, tmp_path / "library", tmp_path / "outputs")
    jobs = JobRunner(store, context, lane, FakeClock(), retry=0.01)
    first = jobs.submit(RENDER, client_key="first")
    second = jobs.submit(RENDER.model_copy(update={"text": "Behind the full disk."}), client_key="second")
    store.full = True
    jobs.start()
    try:
        until(lambda: store.refused >= 3)  # The queue tried again and again: its probe fits, the take does not.
        assert jobs.stall is not None
        assert f"Voices cannot save its work in {tmp_path / 'jobs'} ({FULL})" in jobs.stall.text
        assert [jobs.get(job.id).state for job in (first, second)] == ["running", "queued"], "Nothing failed."
        assert len(engine.arguments("speak")) == 1, "The take waits in memory: the engine never speaks it again."
        assert [event[0] for event in lane.events] == ["ensure", "call", "idle"]
        assert not (tmp_path / "jobs" / first.id / "stage-0.wav").exists(), "No part of the take holds the disk."

        store.full = False
        assert [jobs.wait(job.id, 10).state for job in (first, second)] == ["done", "done"]
        until(lambda: len(lane.named("idle")) == 2)
    finally:
        jobs.close()

    assert [arguments["text"] for arguments in engine.arguments("speak")] == [RENDER.text, "Behind the full disk."]
    assert len(list_output_artifacts(tmp_path / "outputs", "test_voice")) == 2
    assert [event[0] for event in lane.events] == ["ensure", "call", "idle", "ensure", "call", "idle"]


def test_a_wait_is_shown_without_a_write_so_a_full_disk_cannot_end_the_lane_or_fail_the_job(tmp_path, library):
    shown = []

    def waits_on_a_full_disk(attempt: Attempt) -> None:
        store.fill()
        try:
            attempt.wait("slot_wait", "Another studio holds the GPU.", "studio-b")
        finally:
            store.free()  # Room again before the job records its next step.
        shown.append(jobs.get(attempt.job_id))

    lane = FakeLane(before_worker=waits_on_a_full_disk)
    engine = FakeEngine()
    jobs, store, _clock = filling_runner(tmp_path, engine, room=10_000, lane=lane)
    job = jobs.submit(RENDER, client_key="render")
    drain(jobs)

    assert jobs.get(job.id).state == "done", "The lane got its worker and the job ran."
    assert len(engine.arguments("speak")) == 1
    (waiting,) = shown
    assert waiting.state == "queued"
    assert waiting.reason is not None and (waiting.reason.code, waiting.reason.holder) == ("slot_wait", "studio-b")
    assert store.refused == 0, "Showing the wait wrote nothing."


def test_a_full_disk_while_the_lane_gets_a_worker_pauses_the_queue_once_the_stage_would_start(tmp_path, library):
    def waits(attempt: Attempt) -> None:
        attempt.wait("loading_model", "Loading the speech model.")

    lane = FakeLane(before_worker=waits)
    engine = FakeEngine()
    jobs, store, _clock = filling_runner(tmp_path, engine, room=0, lane=lane)
    job = jobs.submit(RENDER, client_key="render")
    jobs.start()
    try:
        until(lambda: jobs.stall is not None)
        shown = jobs.get(job.id)
        assert shown.reason is not None and shown.reason.code == "loading_model", "The wait shows in the job."
        assert [event[0] for event in lane.events] == ["ensure", "idle"], "The worker is ready; the pause idles it."
        store.free()
        assert jobs.wait(job.id, 10).state == "done"
        until(lambda: len(lane.named("idle")) == 2)
    finally:
        jobs.close()

    assert [event[0] for event in lane.events] == ["ensure", "idle", "ensure", "call", "idle"]
    assert len(engine.arguments("speak")) == 1


def test_a_stage_a_pause_cut_short_shows_why_it_waits_for_the_gpu_again(tmp_path, library):
    seen = []

    def waits_again(attempt: Attempt) -> None:
        if len(lane.attempts) == 2:
            attempt.wait("slot_wait", "Another studio holds the GPU.", "studio-b")
            seen.append(jobs.get(attempt.job_id))

    lane = FakeLane(before_worker=waits_again, during_call=interrupted_once("memory_short", "Memory ran short."))
    engine = FakeEngine()
    # Room to record the stage running (1), not the requeue after the lane ended its call (2).
    jobs, store, _clock = filling_runner(tmp_path, engine, room=1, lane=lane)
    job = jobs.submit(RENDER, client_key="render")
    with pytest.raises(JobStoreUnwritableError):
        jobs.step()
    assert jobs.get(job.id).stages[0].state == "running"

    store.free()
    drain(jobs)
    (again,) = seen
    assert again.state == "queued"
    assert again.reason is not None and (again.reason.code, again.reason.holder) == ("slot_wait", "studio-b")
    assert again.stages[0].state == "pending"
    assert jobs.get(job.id).state == "done"
    assert len(engine.arguments("speak")) == 1


def test_a_paused_queue_shows_on_every_job_still_waiting_in_the_watch_and_in_the_service_view(tmp_path, monkeypatch):
    seed_voice(tmp_path / "voices")
    full, hold = threading.Event(), threading.Event()
    started, release = threading.Event(), threading.Event()
    fill_disk(monkeypatch, full)

    def speak(**_arguments):
        if hold.is_set():
            started.set()
            assert release.wait(10)
        return engine.audio()

    engine = FakeEngine(speak=speak)
    line = {"voice_ids": ["test_voice"], "text": "Hold the line."}
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        done = finished(client, submit(client, "preview", line))
        hold.set()
        running = submit(client, "preview", {**line, "text": "Speak while the disk fills."})
        assert started.wait(10)
        behind = submit(client, "preview", {**line, "text": "Wait behind it."})
        current = client.get(f"/api/jobs/{running['id']}").json()
        watch = f"{running['id']}:{current['revision']},{behind['id']}:{behind['revision']}"
        full.set()
        with ThreadedGet(client, f"/api/jobs?watch={watch}&wait=10&stalled=false") as woken:
            release.set()  # The engine call returns; recording its take finds the disk full.
        views = {view["id"]: view for view in woken.response.json()}
        unchanged = client.get(f"/api/jobs?watch={watch}&wait=0.2&stalled=true").json()
        service = client.get("/api/service").json()
        ended = client.get(f"/api/jobs/{done['id']}").json()

    for view in (views[running["id"]], views[behind["id"]]):
        assert view["reason"]["code"] == "queue_stalled"
        assert f"Voices cannot save its work in {tmp_path / 'jobs'} ({FULL})" in view["reason"]["text"]
    assert views[running["id"]]["revision"] == current["revision"], "The pause woke the watch, not a record."
    assert woken.seconds < 5, "The watch answered when the pause began, not at its 10 s timeout."
    assert [view["reason"]["code"] for view in unchanged] == ["queue_stalled", "queue_stalled"]
    assert service["queue"]["stalled"]["text"] == views[behind["id"]]["reason"]["text"]
    assert service["queue"]["stalled"]["since"] == views[behind["id"]]["reason"]["since"]
    assert (done["state"], ended["reason"]) == ("done", None)


class ThreadedGet:
    """Send one GET on another thread while the block runs; ``response`` is its answer once the block ends."""

    def __init__(self, client: TestClient, url: str) -> None:
        self._thread = threading.Thread(target=self._get, args=(client, url))
        self.response = None
        self.seconds = 0.0

    def _get(self, client: TestClient, url: str) -> None:
        began = time.monotonic()
        self.response = client.get(url)
        self.seconds = time.monotonic() - began

    def __enter__(self) -> "ThreadedGet":
        self._thread.start()
        time.sleep(0.2)  # Let the watch begin waiting before the block changes anything.
        return self

    def __exit__(self, *_exc: object) -> None:
        self._thread.join(10)
        assert self.response is not None and self.response.status_code == 200
