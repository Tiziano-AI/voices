"""A job's revision never comes back with other content, across a restart too, so a follower always catches up.

A wait shown to the page and a cancel held while the disk was full raise the revision in memory only. A restart reads
the record, which never saw them; the revision it starts from must still be above every one shown before, or a
follower that saw one would keep waiting on a job that changed under the same number.
"""

import threading
import time
from pathlib import Path

import pytest
from fakes.clock import FakeClock
from fakes.engine import FakeEngine
from fakes.filling_store import fill_disk
from fastapi.testclient import TestClient
from helpers import seed_voice
from job_scenarios import RENDER, runner
from studio_app import BASE_URL, studio_app

from voices.domain.errors import JobStoreUnwritableError
from voices.jobs import book
from voices.jobs.book import JobBook
from voices.jobs.model import RESTARTED_TEXT, Job, waiting
from voices.jobs.store import JobStore

BUSY = "The DGX host's GPU is busy with another service."


def submitted(tmp_path: Path) -> str:
    """A job recorded by a Studio that then stops, waiting for its turn."""
    seed_voice(tmp_path / "library", "test_voice")
    first = runner(tmp_path, FakeEngine())
    job = first.submit(RENDER, client_key="render")
    first.close()
    return job.id


def loaded(tmp_path: Path) -> JobBook:
    found = JobBook(JobStore(tmp_path / "jobs"), FakeClock())
    found.load()
    return found


def resumed(tmp_path: Path) -> JobBook:
    """A Studio's book once it started on the store: loaded, then every open job recorded as waiting, as recovery
    does."""
    found = loaded(tmp_path)
    for job in found.jobs():
        found.change(job.id, lambda job, now: waiting(job, "service_restarted", RESTARTED_TEXT, None, now))
    return found


def wait_shown(life: JobBook, job_id: str) -> Job:
    return life.show(waiting(life.get(job_id), "slot_wait", BUSY, "llm", life.clock()))


def test_a_revision_shown_or_held_but_never_recorded_never_comes_back_with_other_content(tmp_path, monkeypatch):
    job_id = submitted(tmp_path)
    life = resumed(tmp_path)
    seen = {life.get(job_id).revision: life.get(job_id)}
    shown = wait_shown(life, job_id)
    seen[shown.revision] = shown
    full = threading.Event()
    fill_disk(monkeypatch, full)
    full.set()
    held = life.commit(shown.model_copy(update={"cancel_requested": True}), hold=True)
    assert life.held() == {job_id}
    seen[held.revision] = held
    full.clear()  # The service stops before it records the cancel, which the restart forgets.

    again = runner(tmp_path, FakeEngine())  # Loads, and records every open job as waiting after the restart.

    current = again.get(job_id)
    assert current.reason is not None and current.reason.code == "service_restarted"
    assert current.revision > max(seen)


def test_a_job_is_shown_unrecorded_only_up_to_the_gap_and_a_hold_past_it_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(book, "GAP", 3)
    job_id = submitted(tmp_path)
    life = loaded(tmp_path)
    start = life.get(job_id).revision
    assert wait_shown(life, job_id).revision == start  # Loaded at the gap: nothing more until it records.

    recorded = life.change(job_id, lambda job, now: waiting(job, "service_restarted", "Restarted.", None, now))
    assert recorded.revision == start + 1
    assert [wait_shown(life, job_id).revision for _ in range(3)] == [start + 2, start + 3, start + 3]
    full = threading.Event()
    fill_disk(monkeypatch, full)
    full.set()
    with pytest.raises(JobStoreUnwritableError):
        life.commit(life.get(job_id).model_copy(update={"cancel_requested": True}), hold=True)
    assert life.held() == frozenset() and not life.get(job_id).cancel_requested


@pytest.mark.parametrize("path", ["/api/jobs", "/api/jobs/{id}"])
def test_a_follower_that_reconnects_after_a_restart_gets_the_jobs_current_view_at_once(tmp_path, path):
    job_id = submitted(tmp_path)
    seen = wait_shown(resumed(tmp_path), job_id).revision  # What the page last saw before the Studio stopped.
    app = studio_app(tmp_path, library=tmp_path / "library", spool_parent=tmp_path / "spool")
    query = {"watch": f"{job_id}:{seen}"} if path == "/api/jobs" else {"revision": str(seen)}

    began = time.monotonic()
    try:  # The client is not entered, so the restarted Studio runs no job and the job stays as it recovered.
        response = TestClient(app, base_url=BASE_URL).get(path.format(id=job_id), params={**query, "wait": "5"})
    finally:
        app.state.context.close()

    assert response.status_code == 200, response.text
    body = response.json()
    view = body[0] if isinstance(body, list) else body
    assert time.monotonic() - began < 2, "the follower was kept waiting on a revision this Studio never showed"
    assert view["revision"] > seen and view["reason"]["code"] == "service_restarted"
