"""Outputs or a library that refuse a publication's write pause the queue, as a job store that cannot record does.

The disk under that one folder is full (``fakes/full_folder.py``) until the test frees it; the job store elsewhere
still records. The stage stays ``publishing`` and its job fails nothing: once there is room the queue publishes it
under its one id, exactly once, whether the disk refused before the publication committed or after.
"""

import time
from collections.abc import Callable
from pathlib import Path

import pytest
from fakes.clock import FakeClock
from fakes.engine import FakeEngine
from fakes.full_folder import FULL, STEPS, FullFolder
from fakes.lane import FakeLane
from helpers import seed_voice
from job_scenarios import DESIGN, RENDER, drain

from voices.domain.errors import JobStoreUnwritableError
from voices.jobs.kind import StageContext
from voices.jobs.runner import JobRunner
from voices.jobs.store import JobStore
from voices.store.library_store import list_voice_records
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


def queue(tmp_path: Path, engine: FakeEngine, lane: FakeLane | None = None) -> JobRunner:
    context = StageContext(engine, tmp_path / "library", tmp_path / "outputs")
    return JobRunner(JobStore(tmp_path / "jobs"), context, lane, FakeClock(), retry=0.01)


def paused_on(jobs: JobRunner, folder: Path, disk: FullFolder) -> None:
    """The queue pauses naming ``folder`` and the disk's reason, and keeps trying the same publication."""
    until(lambda: jobs.stall is not None)
    stall = jobs.stall
    assert stall is not None
    assert stall.text.startswith(f"The queue is paused because Voices cannot save its work in {folder} ({FULL}).")
    tried = len(disk.refused)
    until(lambda: len(disk.refused) > tried)


@pytest.mark.parametrize("steps", [STEPS, ("link",)], ids=["before_it_commits", "after_it_commits"])
def test_a_render_the_full_outputs_disk_refuses_pauses_the_queue_then_publishes_once(
    tmp_path, library, monkeypatch, steps
):
    disk = FullFolder(monkeypatch, tmp_path / "outputs", steps)
    lane, engine = FakeLane(), FakeEngine()
    jobs = queue(tmp_path, engine, lane)
    job = jobs.submit(RENDER, client_key="render")
    jobs.start()
    try:
        paused_on(jobs, tmp_path / "outputs", disk)
        held = jobs.get(job.id)
        assert (held.state, held.stages[0].state) == ("publishing", "publishing")
        assert lane.named("idle") == [("idle",)], "A paused queue lets the lane's worker go."

        disk.free()
        done = jobs.wait(job.id, 10)
        until(lambda: jobs.stall is None)
    finally:
        jobs.close()

    assert done.state == "done" and done.stages[0].state == "done"
    assert len(engine.arguments("speak")) == 1
    (pair,) = list_output_artifacts(tmp_path / "outputs", "test_voice")
    assert done.stages[0].result is not None and done.stages[0].result["wav"] == pair.wav_path.name
    assert sorted(path.name for path in pair.wav_path.parent.iterdir() if not path.name.startswith(".")) == sorted(
        [pair.wav_path.name, pair.sidecar_path.name]
    )


def test_a_design_the_full_library_disk_refuses_pauses_the_queue_then_saves_each_voice_once(
    tmp_path, library, monkeypatch
):
    disk = FullFolder(monkeypatch, library)
    engine = FakeEngine()
    jobs = queue(tmp_path, engine)
    job = jobs.submit(DESIGN, client_key="pack")
    jobs.start()
    try:
        paused_on(jobs, library, disk)
        assert [stage.state for stage in jobs.get(job.id).stages] == ["publishing", "pending"]

        disk.free()
        done = jobs.wait(job.id, 10)
    finally:
        jobs.close()

    assert done.state == "done" and [stage.state for stage in done.stages] == ["done", "done"]
    assert len(engine.arguments("design")) == 2
    assert sorted(record.id for record in list_voice_records(library)) == ["bright_host", "test_voice", "warm_narrator"]


def test_a_publication_found_at_restart_on_a_full_outputs_disk_waits_for_room_then_publishes_once(
    tmp_path, library, monkeypatch
):
    disk = FullFolder(monkeypatch, tmp_path / "outputs")
    first = queue(tmp_path, FakeEngine())
    job = first.submit(RENDER, client_key="render")
    with pytest.raises(JobStoreUnwritableError):
        drain(first)  # The queue would pause here; the service stops instead.
    first.close()

    engine = FakeEngine()
    again = queue(tmp_path, engine)  # Recovery cannot publish it yet, and neither starts nor fails anything.
    found = again.get(job.id)
    assert found.reason is not None and found.reason.code == "service_restarted"
    assert found.stages[0].state == "publishing"
    again.start()
    try:
        paused_on(again, tmp_path / "outputs", disk)
        disk.free()
        assert again.wait(job.id, 10).state == "done"
    finally:
        again.close()

    assert engine.calls == []
    assert len(list_output_artifacts(tmp_path / "outputs", "test_voice")) == 1
