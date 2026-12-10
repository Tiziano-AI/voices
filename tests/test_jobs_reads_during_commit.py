"""The Studio keeps answering while a job's record is being flushed to the drive.

Reading or following jobs returns the last recorded view at once, and a new submission waits only for its own
record, never for another job's flush. The flush is held open here by a record save that blocks until the test lets
it go; a guard lets it go after a few seconds, so a Studio that waits on it fails by taking too long, not by hanging.
"""

import threading
import time
from collections.abc import Iterator

import pytest
from fakes.engine import FakeEngine
from fastapi.testclient import TestClient
from helpers import seed_voice
from studio_app import BASE_URL, finished, studio_app, submit

from voices.jobs.model import Job
from voices.jobs.store import JobStore

LINE = {"voice_id": "test_voice", "text": "Hold the drive."}
PROMPT = 2.0  # Seconds: well past an answer from memory, well short of the guard below.
GUARD = 6.0


@pytest.fixture
def flushing(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[threading.Event, threading.Event]]:
    """Hold the first save of a job marked running until released: (entered, release)."""
    entered, release = threading.Event(), threading.Event()
    save = JobStore.save

    def slow(store: JobStore, job: Job) -> None:
        if job.state == "running" and not entered.is_set():
            entered.set()
            assert release.wait(GUARD + 4)
        save(store, job)

    monkeypatch.setattr(JobStore, "save", slow)
    guard = threading.Timer(GUARD, release.set)
    guard.start()
    yield entered, release
    release.set()
    guard.cancel()


def timed(call) -> tuple[float, object]:
    began = time.monotonic()
    answer = call()
    return time.monotonic() - began, answer


def test_reading_and_following_jobs_answers_at_once_while_a_record_flushes(tmp_path, flushing):
    entered, release = flushing
    seed_voice(tmp_path / "voices")
    with TestClient(studio_app(tmp_path, FakeEngine()), base_url=BASE_URL) as client:
        queued = submit(client, "render", LINE, key="flushing")
        assert entered.wait(5)

        took, listed = timed(lambda: client.get("/api/jobs"))
        watch = f"{queued['id']}:{queued['revision']}"
        took_watch, watched = timed(lambda: client.get("/api/jobs", params={"watch": watch, "wait": 0}))
        took_one, one = timed(lambda: client.get(f"/api/jobs/{queued['id']}"))
        took_service, service = timed(lambda: client.get("/api/service"))
        still_flushing = not release.is_set()
        release.set()
        done = finished(client, queued)

    assert still_flushing, "Every answer came while the record was still flushing."
    assert max(took, took_watch, took_one, took_service) < PROMPT
    assert [response.status_code for response in (listed, watched, one, service)] == [200] * 4
    assert one.json()["state"] == "queued", "The last recorded view: running is not recorded until its flush ends."
    assert done["state"] == "done"


def test_a_second_submission_waits_only_for_its_own_record_not_another_jobs_flush(tmp_path, flushing):
    entered, release = flushing
    seed_voice(tmp_path / "voices")
    with TestClient(studio_app(tmp_path, FakeEngine()), base_url=BASE_URL) as client:
        first = submit(client, "render", LINE, key="first")
        assert entered.wait(5)

        took, second = timed(lambda: submit(client, "render", {**LINE, "text": "Next."}, key="second"))
        took_again, again = timed(lambda: submit(client, "render", {**LINE, "text": "Next."}, key="second"))
        still_flushing = not release.is_set()
        release.set()
        ended = [finished(client, view)["state"] for view in (first, second)]

    assert still_flushing
    assert max(took, took_again) < PROMPT
    assert second["state"] == "queued" and again["id"] == second["id"]
    assert ended == ["done", "done"]
