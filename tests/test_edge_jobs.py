"""The Studio's job routes: a waiting job says why and since when, cancels at once, and outlives a restart."""

import threading
from datetime import datetime
from pathlib import Path

import pytest
from fakes.engine import FakeEngine
from fastapi.testclient import TestClient
from helpers import seed_voice
from studio_app import BASE_URL, finished, run, studio_app, submit

from voices.domain.errors import StudioInUseError
from voices.edge.studio_jobs import hold_studio_jobs, studio_state_folder
from voices.home import current_home
from voices.jobs.takes import JobLimits

LINE = {"voice_ids": ["test_voice"], "text": "Hold the line."}


def held_engine() -> tuple[FakeEngine, threading.Event, threading.Event]:
    """An engine whose speech waits until released, telling when a call has started."""
    started, release = threading.Event(), threading.Event()

    def speak(**_arguments):
        started.set()
        assert release.wait(10)
        return engine.audio()

    engine = FakeEngine(speak=speak)
    return engine, started, release


def test_a_job_behind_another_says_why_and_since_when_and_cancels_at_once(tmp_path: Path):
    seed_voice(tmp_path / "voices")
    engine, started, release = held_engine()
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        running = submit(client, "preview", LINE)
        assert started.wait(5)
        waiting = submit(client, "render", {"voice_id": "test_voice", "text": "Wait your turn."})
        cancelled = client.post(f"/api/jobs/{waiting['id']}/cancel").json()
        release.set()
        done = finished(client, running)

    assert waiting["state"] == "queued"
    assert waiting["reason"]["code"] == "behind_job"
    assert waiting["reason"]["text"] == "Waiting for the jobs submitted before it."
    assert waiting["ahead"] == 1
    assert datetime.fromisoformat(waiting["observed_at"]) >= datetime.fromisoformat(waiting["reason"]["since"])
    assert cancelled["state"] == "cancelled" and cancelled["reason"] is None
    assert [stage["state"] for stage in cancelled["stages"]] == ["cancelled"]
    assert done["state"] == "done"
    assert len(engine.arguments("speak")) == 1
    assert not (tmp_path / "outputs").exists()


def test_cancelling_a_running_design_saves_nothing(tmp_path: Path):
    started, release = threading.Event(), threading.Event()

    def design(**_arguments):
        started.set()
        assert release.wait(10)
        return engine.audio()

    engine = FakeEngine(design=design)
    row = {"voice_id": "late_voice", "instruct": "A calm guide.", "text": "Hello.", "language": "English"}
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        job = submit(client, "design", {"rows": [row]})
        assert started.wait(5)
        asked = client.post(f"/api/jobs/{job['id']}/cancel").json()
        release.set()
        ended = finished(client, asked)

    assert asked["cancel_requested"] is True
    assert ended["state"] == "cancelled"
    assert not (tmp_path / "voices" / "late_voice").exists()


def test_one_request_watches_many_jobs_and_answers_when_one_changes(tmp_path: Path):
    seed_voice(tmp_path / "voices")
    engine, started, release = held_engine()
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        first = submit(client, "preview", LINE)
        second = submit(client, "preview", {**LINE, "text": "Second."})
        assert started.wait(5)
        current = {view["id"]: view for view in client.get("/api/jobs", params={"active": True}).json()}
        watch = ",".join(f"{job_id}:{view['revision']}" for job_id, view in current.items())
        unchanged = client.get("/api/jobs", params={"watch": watch, "wait": 0.2}).json()
        release.set()
        changed = client.get("/api/jobs", params={"watch": watch, "wait": 5}).json()
        gone = client.get("/api/jobs", params={"watch": "f" * 32 + ":0", "wait": 5}).json()
        refused = client.get("/api/jobs", params={"watch": "not-a-job", "wait": 1})
        finished(client, second)

    assert set(current) == {first["id"], second["id"]}
    assert [view["revision"] for view in unchanged] == [current[view["id"]]["revision"] for view in unchanged]
    assert any(view["revision"] != current[view["id"]]["revision"] for view in changed)
    assert gone == []
    assert refused.status_code == 400


def test_a_restarted_studio_runs_what_was_queued_and_never_reruns_what_was_published(tmp_path: Path):
    seed_voice(tmp_path / "voices")
    engine = FakeEngine()
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        rendered = run(client, "render", {"voice_id": "test_voice", "text": "Published once."})
    stopped = TestClient(studio_app(tmp_path, engine), base_url=BASE_URL)  # Not entered: it never runs a job.
    waiting = submit(stopped, "render", {"voice_id": "test_voice", "text": "Queued before the restart."})

    restarted = studio_app(tmp_path, engine)
    resumed = TestClient(restarted, base_url=BASE_URL).get(f"/api/jobs/{waiting['id']}").json()
    with TestClient(restarted, base_url=BASE_URL) as client:
        ended = finished(client, resumed)
        kept = client.get(f"/api/jobs/{rendered['id']}").json()

    assert resumed["state"] == "queued"
    assert resumed["reason"]["code"] == "service_restarted"
    assert resumed["reason"]["text"] == "Voices restarted; the job waits to run again."
    assert ended["state"] == "done"
    assert kept["stages"][0]["artifact"] == rendered["stages"][0]["artifact"]
    assert len(engine.arguments("speak")) == 2
    assert len(list((tmp_path / "outputs").rglob("*.wav"))) == 2


def test_a_full_queue_is_refused_in_plain_words(tmp_path: Path):
    seed_voice(tmp_path / "voices")
    app = studio_app(tmp_path, limits=JobLimits(open_jobs=1))
    client = TestClient(app, base_url=BASE_URL)  # Not entered: nothing runs, so the first job stays open.
    submit(client, "preview", LINE)

    refused = client.post("/api/jobs/preview", json={"client_key": "second", "request": {**LINE, "text": "Two."}})

    assert refused.status_code == 429
    assert refused.json() == {
        "error_code": "JobQueueFullError",
        "detail": "1 jobs are already waiting or running. Wait for some to finish or cancel one.",
    }


def test_a_repeated_submission_returns_its_job_and_a_reused_key_is_refused(tmp_path: Path):
    seed_voice(tmp_path / "voices")
    client = TestClient(studio_app(tmp_path), base_url=BASE_URL)

    first = submit(client, "preview", LINE, key="same")
    again = submit(client, "preview", LINE, key="same")
    other = client.post("/api/jobs/preview", json={"client_key": "same", "request": {**LINE, "text": "Other."}})

    assert again["id"] == first["id"]
    assert other.status_code == 409 and other.json()["error_code"] == "JobKeyConflictError"


def test_a_take_plays_whole_or_by_the_range_a_media_element_asks_for(tmp_path: Path):
    seed_voice(tmp_path / "voices")
    with TestClient(studio_app(tmp_path), base_url=BASE_URL) as client:
        url = run(client, "preview", LINE)["stages"][0]["clip"]["audio_url"]
        whole = client.get(url)
        head = client.get(url, headers={"Range": "bytes=0-9"})
        tail = client.get(url, headers={"Range": "bytes=-4"})
        beyond = client.get(url, headers={"Range": f"bytes={len(whole.content)}-"})

    assert whole.status_code == 200 and whole.headers["accept-ranges"] == "bytes"
    assert (head.status_code, head.content) == (206, whole.content[:10])
    assert head.headers["content-range"] == f"bytes 0-9/{len(whole.content)}"
    assert (tail.status_code, tail.content) == (206, whole.content[-4:])
    assert beyond.status_code == 416


def test_the_service_view_names_the_home_its_source_and_its_queue(tmp_path: Path):
    seed_voice(tmp_path / "voices")
    with TestClient(studio_app(tmp_path), base_url=BASE_URL) as client:
        run(client, "preview", LINE)
        service = client.get("/api/service").json()
        released = client.post("/api/service/release")

    assert service["home"] == current_home()
    assert len(service["source_sha256"]) == 64
    assert (service["library"], service["outputs"]) == (str(tmp_path / "voices"), str(tmp_path / "outputs"))
    assert service["queue"] == {
        "waiting": 0,
        "running": 0,
        "ended": 1,
        "stalled": None,
        "cancels_held": 0,
        "problems": [],
    }
    assert released.status_code == 200


def test_one_studio_holds_a_library_and_outputs_pair(tmp_path: Path):
    state = tmp_path / "state"
    library, outputs = tmp_path / "voices", tmp_path / "outputs"

    with hold_studio_jobs(library, outputs, state) as job_root:
        with pytest.raises(StudioInUseError, match="Another Voices Studio already serves"):
            with hold_studio_jobs(library, outputs, state):
                pass
        with hold_studio_jobs(library, tmp_path / "other-outputs", state) as other_root:
            assert other_root != job_root
    with hold_studio_jobs(library, outputs, state) as again:
        assert again == job_root == studio_state_folder(library, outputs, state) / "jobs"
    assert job_root.parent.stat().st_mode & 0o077 == 0
